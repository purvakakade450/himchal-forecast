from __future__ import annotations

from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
import json
import re

try:
    import h5py
    import numpy as np
    HAS_H5PY = True
except ImportError:
    HAS_H5PY = False
    import numpy as np

from fastapi import APIRouter, HTTPException, Query

from backend.config import DATA_DIR
from backend.climatology import classify_against_climatology, nearest_climatology

router = APIRouter()

NC_CANDIDATES = [
    DATA_DIR / "2026_forecast_gfs_bbox_apcp.nc",
    DATA_DIR / "2026_forecast_gfs_bbox_apcp (1).nc",
    Path.home() / "Downloads" / "2026_forecast_gfs_bbox_apcp.nc",
]

STATIC_GRID_PATH = DATA_DIR.parent / "frontend" / "precip_grid.json"

# New-style forecast bundle: data/gfs/<issue_yyyymmdd>/<run_hour>/<valid_date>/
# downscaled_rainfall_<valid_date>.nc — one file per forecast day, each
# already a daily total (not cumulative), at higher resolution than the
# old single multi-day file. This is preferred whenever present since it's
# the freshest, most granular source.
GFS_DIR = DATA_DIR / "gfs"


def _latest_gfs_run_dir() -> Path | None:
    """Find the most recently issued GFS run folder: data/gfs/<issue_date>/<run_hour>/."""
    if not GFS_DIR.exists():
        return None
    issue_dirs = sorted([d for d in GFS_DIR.iterdir() if d.is_dir()], reverse=True)
    for issue_dir in issue_dirs:
        run_dirs = sorted([d for d in issue_dir.iterdir() if d.is_dir()], reverse=True)
        for run_dir in run_dirs:
            if any(run_dir.iterdir()):
                return run_dir
    return None


def _load_gfs_bundle() -> dict:
    """
    Build the same {lat, lon, time, dates, tp} shape as _load_nc() from the
    new per-day GFS bundle (data/gfs/<issue>/<run>/<date>/downscaled_rainfall_<date>.nc).

    Each daily file holds an actual daily mm value under "rainfall_mm_day"
    (not cumulative), so tp is built as a running cumulative sum across the
    sorted valid dates — matching what _day_precip()'s diff logic expects.
    """
    run_dir = _latest_gfs_run_dir()
    if run_dir is None:
        raise FileNotFoundError("No GFS forecast bundle found under data/gfs/.")

    day_dirs = sorted([d for d in run_dir.iterdir() if d.is_dir()], key=lambda d: d.name)
    if not day_dirs:
        raise FileNotFoundError(f"GFS run folder {run_dir} has no day subfolders.")

    lat = lon = None
    dates: list[str] = []
    daily_layers: list[np.ndarray] = []

    for day_dir in day_dirs:
        valid_date = day_dir.name  # e.g. "2026-06-17"
        nc_path = day_dir / f"downscaled_rainfall_{valid_date}.nc"
        if not nc_path.exists():
            continue
        with h5py.File(nc_path, "r") as ds:
            day_lat = np.array(ds["lat"][:], dtype=float)
            day_lon = np.array(ds["lon"][:], dtype=float)
            rain = np.array(ds["rainfall_mm_day"][:], dtype=float)
            fill = ds["rainfall_mm_day"].attrs.get("_FillValue")
            if fill is not None:
                rain = np.where(rain == float(np.array(fill).ravel()[0]), np.nan, rain)
        if lat is None:
            lat, lon = day_lat, day_lon
        dates.append(valid_date)
        daily_layers.append(rain)

    if not daily_layers:
        raise FileNotFoundError(f"No readable downscaled_rainfall_*.nc files in {run_dir}.")

    n_t = len(daily_layers)
    tp = np.zeros((n_t,) + daily_layers[0].shape, dtype=float)
    running = np.zeros(daily_layers[0].shape, dtype=float)
    for t, layer in enumerate(daily_layers):
        safe_layer = np.where(np.isfinite(layer), np.maximum(layer, 0), 0)
        running = running + safe_layer
        tp[t] = running

    return {
        "path": str(run_dir),
        "lat": lat,
        "lon": lon,
        "time": np.arange(n_t, dtype=float),
        "dates": dates,
        "tp": tp,
    }


def _nc_path() -> Path:
    for path in NC_CANDIDATES:
        if path.exists():
            return path
    raise FileNotFoundError("NetCDF precipitation file not found.")


def _load_static_grid() -> dict:
    """Load fallback precip_grid.json when h5py/NetCDF unavailable."""
    if not STATIC_GRID_PATH.exists():
        raise FileNotFoundError(f"Static grid not found at {STATIC_GRID_PATH}")
    return json.loads(STATIC_GRID_PATH.read_text())


def _static_to_nc_format(grid: dict) -> dict:
    """Convert precip_grid.json format to the same shape as _load_nc()."""
    days = grid.get("days", [])
    if not days:
        raise ValueError("precip_grid.json has no days")
    # Build lat/lon arrays from cells of first day
    cells0 = days[0]["cells"]
    lat = sorted(set(round(c[0], 3) for c in cells0))
    lon = sorted(set(round(c[1], 3) for c in cells0))
    lat = np.array(lat)
    lon = np.array(lon)
    dates = [d["date"] for d in days]
    # Build tp array (n_time, n_lat, n_lon) as cumulative (each day is daily amount)
    n_t, n_lat, n_lon = len(days), len(lat), len(lon)
    lat_idx = {v: i for i, v in enumerate(lat)}
    lon_idx = {v: j for j, v in enumerate(lon)}
    tp = np.zeros((n_t, n_lat, n_lon), dtype=float)
    for t, day in enumerate(days):
        for c in day["cells"]:
            la, lo, mm = round(c[0], 3), round(c[1], 3), float(c[2])
            i = lat_idx.get(la)
            j = lon_idx.get(lo)
            if i is not None and j is not None:
                # Store as cumulative (sum up to this day) so _day_precip diff works
                tp[t, i, j] = mm + (tp[t-1, i, j] if t > 0 else 0)
    return {
        "path": str(STATIC_GRID_PATH),
        "lat": lat,
        "lon": lon,
        "time": np.arange(n_t, dtype=float),
        "dates": dates,
        "tp": tp,
    }


def _decode(value) -> str:
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="ignore")
    if hasattr(value, "item"):
        return _decode(value.item())
    return str(value)


def _time_origin(units: str) -> datetime:
    match = re.search(r"since\s+(\d{4}-\d{2}-\d{2})(?:\s+(\d{2}:\d{2}:\d{2}))?", units)
    if not match:
        return datetime(1970, 1, 1)
    text = match.group(1) + " " + (match.group(2) or "00:00:00")
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S")


@lru_cache(maxsize=1)
def _load_nc():
    # 1. Prefer the new per-day GFS bundle (data/gfs/...) — freshest, most
    #    granular, and the one with the right date coverage for "today".
    if HAS_H5PY:
        try:
            return _load_gfs_bundle()
        except Exception:
            pass  # fall through to legacy single-file source

    # 2. Legacy single multi-day NetCDF file
    if HAS_H5PY:
        try:
            path = _nc_path()
            with h5py.File(path, "r") as ds:
                lat  = np.array(ds["latitude"][:],  dtype=float)
                lon  = np.array(ds["longitude"][:], dtype=float)
                time = np.array(ds["time"][:],      dtype=float)
                tp   = np.array(ds["tp"][:],        dtype=float)
                fill = ds["tp"].attrs.get("_FillValue")
                if fill is not None:
                    tp = np.where(tp == float(np.array(fill).ravel()[0]), np.nan, tp)
                units = _decode(ds["time"].attrs.get("units", "days since 1970-01-01 00:00:00"))
            origin = _time_origin(units)
            dates = [(origin + timedelta(days=float(t))).date().isoformat() for t in time]
            return {"path": str(path), "lat": lat, "lon": lon, "time": time, "dates": dates, "tp": tp}
        except Exception:
            pass  # fall through to static grid

    # 3. Fallback: use the pre-extracted precip_grid.json
    grid = _load_static_grid()
    return _static_to_nc_format(grid)


def _day_precip(tp: np.ndarray, idx: int) -> np.ndarray:
    idx = max(0, min(idx, tp.shape[0] - 1))
    if idx == 0:
        daily = tp[idx]
    else:
        daily = tp[idx] - tp[idx - 1]
    return np.where(np.isfinite(daily), np.maximum(daily, 0), np.nan)

@lru_cache(maxsize=4096)
def _climatology_for(lat_r: float, lon_r: float):
    """Cached climatology lookup, rounded to ~0.01 deg to limit cache size."""
    return nearest_climatology(lat_r, lon_r)


def _classified(value_mm: float, lat: float, lon: float) -> dict:
    clim = _climatology_for(round(lat, 2), round(lon, 2))
    return classify_against_climatology(value_mm, clim)


def _nearest_cell(nc: dict, lat: float, lon: float) -> tuple[int, int]:
    i = int(np.argmin(np.abs(nc["lat"] - lat)))
    j = int(np.argmin(np.abs(nc["lon"] - lon)))
    return i, j


def netcdf_point_day(lat: float, lon: float, day_index: int = 0) -> dict:
    """Return daily precipitation from the NetCDF file for the nearest grid cell."""
    nc = _load_nc()
    idx, is_stale = _resolve_day_index(nc, day_index)
    i, j = _nearest_cell(nc, lat, lon)
    daily = _day_precip(nc["tp"], idx)
    value = float(daily[i, j])
    if not np.isfinite(value):
        value = 0.0
    cell_lat = float(nc["lat"][i])
    cell_lon = float(nc["lon"][j])
    classification = _classified(value, cell_lat, cell_lon)
    return {
        "source": Path(nc["path"]).name,
        "date": nc["dates"][idx],
        "day_index": idx,
        "is_stale_forecast": is_stale,
        "grid_lat": round(cell_lat, 5),
        "grid_lon": round(cell_lon, 5),
        "precip_mm": round(max(value, 0.0), 2),
        "category": classification["category"],
        "label": classification["label"],
    }


def netcdf_point_outlook(lat: float, lon: float, start_day_index: int = 0, days: int = 7) -> list[dict]:
    return [netcdf_point_day(lat, lon, idx) for idx in range(start_day_index, start_day_index + days)]


def _resolve_day_index(nc: dict, day_index: int) -> tuple[int, bool]:
    """
    Map a UI day_index (0 = "Today" by real calendar date, 1 = tomorrow, ...)
    to the matching index into nc["dates"].

    The forecast NetCDF is a fixed-length array of dates (e.g. a 9-day GFS
    run issued on a particular day) — index 0 in that array is NOT always
    "today", it's whatever date the file happens to start on. Previously
    day_index was used directly as the array index, so once the file's
    start date fell more than a few days in the past, clicking "Today"
    silently showed week-old data with no error.

    Returns (resolved_index, is_stale) where is_stale is True if the
    requested real-world date falls outside the NetCDF's date range
    entirely (forecast file needs refreshing) and we've clamped to the
    nearest available day instead.
    """
    today = datetime.now().date()
    target = today + timedelta(days=day_index)
    target_str = target.isoformat()

    dates = nc["dates"]
    if target_str in dates:
        return dates.index(target_str), False

    # Target date isn't in the file at all — the forecast run is stale
    # relative to the real calendar. Clamp to the closest available date
    # rather than wrapping to an arbitrary array offset.
    target_ord = target.toordinal()
    date_ords = [datetime.strptime(d, "%Y-%m-%d").date().toordinal() for d in dates]
    closest_idx = min(range(len(date_ords)), key=lambda k: abs(date_ords[k] - target_ord))
    return closest_idx, True


@router.get("/precipitation/grid")
def precipitation_grid(
    day_index: int = Query(0, ge=0, le=8),
    min_lat: float = Query(28.5),
    max_lat: float = Query(33.5),
    min_lon: float = Query(75.5),
    max_lon: float = Query(81.0),
    stride: int = Query(1, ge=1, le=4),
):
    try:
        nc = _load_nc()
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc

    lat = nc["lat"]
    lon = nc["lon"]
    idx, is_stale = _resolve_day_index(nc, day_index)
    daily = _day_precip(nc["tp"], idx)

    lat_mask = (lat >= min_lat) & (lat <= max_lat)
    lon_mask = (lon >= min_lon) & (lon <= max_lon)
    lat_idx = np.where(lat_mask)[0][::stride]
    lon_idx = np.where(lon_mask)[0][::stride]
    if not len(lat_idx) or not len(lon_idx):
        raise HTTPException(404, "No NetCDF cells found for this map area.")

    lat_step = float(abs(np.nanmedian(np.diff(lat)))) if len(lat) > 1 else 0.25
    lon_step = float(abs(np.nanmedian(np.diff(lon)))) if len(lon) > 1 else 0.25
    cells = []
    for i in lat_idx:
        for j in lon_idx:
            value = daily[i, j]
            if not np.isfinite(value):
                continue
            cell_lat = float(lat[i])
            cell_lon = float(lon[j])
            classification = _classified(value, cell_lat, cell_lon)
            cells.append({
                "lat": round(cell_lat, 5),
                "lon": round(cell_lon, 5),
                "lat_min": round(float(lat[i] - lat_step / 2), 5),
                "lat_max": round(float(lat[i] + lat_step / 2), 5),
                "lon_min": round(float(lon[j] - lon_step / 2), 5),
                "lon_max": round(float(lon[j] + lon_step / 2), 5),
                "precip_mm": round(float(value), 2),
                "climatology_category": classification["category"],
                "climatology_label": classification["label"],
            })

    values = [c["precip_mm"] for c in cells]
    return {
        "source": Path(nc["path"]).name,
        "date": nc["dates"][idx],
        "day_index": idx,
        "requested_day_index": day_index,
        "is_stale_forecast": is_stale,
        "available_dates": nc["dates"],
        "units": "mm",
        "lat_step": round(lat_step, 6),
        "lon_step": round(lon_step, 6),
        "cell_count": len(cells),
        "min_precip_mm": round(min(values), 2) if values else 0,
        "max_precip_mm": round(max(values), 2) if values else 0,
        "cells": cells,
    }


@router.get("/precipitation/outlook")
def precipitation_outlook(
    lat: float = Query(..., description="Latitude of the point of interest"),
    lon: float = Query(..., description="Longitude of the point of interest"),
    start_day_index: int = Query(0, ge=0, le=30),
    days: int = Query(6, ge=1, le=10),
):
    """6-day rainfall outlook for the nearest forecast grid cell to (lat, lon),
    each day classified against the 2015-2025 monsoon-season climatology so the
    forecast can be read in its historical context (normal / above-normal /
    heavy / extreme for *that* location), rather than as a bare GFS number.
    """
    try:
        nc = _load_nc()
    except FileNotFoundError as exc:
        raise HTTPException(404, str(exc)) from exc

    i, j = _nearest_cell(nc, lat, lon)
    cell_lat = float(nc["lat"][i])
    cell_lon = float(nc["lon"][j])
    clim = _climatology_for(round(cell_lat, 2), round(cell_lon, 2))

    # Resolve the real-world start date (today + start_day_index) to its
    # matching NetCDF array index, then walk forward `days` consecutive
    # array entries from there — same alignment fix as precipitation_grid.
    start_idx, is_stale = _resolve_day_index(nc, start_day_index)
    n_avail = len(nc["dates"])
    end_idx = min(start_idx + days, n_avail)

    daily_series = []
    for idx in range(start_idx, end_idx):
        daily = _day_precip(nc["tp"], idx)
        value = float(daily[i, j])
        if not np.isfinite(value):
            value = 0.0
        classification = classify_against_climatology(value, clim)
        daily_series.append({
            "date": nc["dates"][idx],
            "day_index": idx,
            "precip_mm": round(value, 2),
            "category": classification["category"],
            "label": classification["label"],
        })

    return {
        "source": Path(nc["path"]).name,
        "is_stale_forecast": is_stale,
        "grid_lat": round(cell_lat, 5),
        "grid_lon": round(cell_lon, 5),
        "requested_lat": lat,
        "requested_lon": lon,
        "units": "mm",
        "climatology": clim,
        "days": daily_series,
    }
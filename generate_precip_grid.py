"""
Run from the project root:
  python generate_precip_grid.py

Reads downscaled GFS NetCDF files (data/gfs/<issue>/<run>/<date>/
downscaled_rainfall_<date>.nc) and writes frontend/precip_grid.json.

Falls back to the old single-file GFS NetCDF if the gfs/ folder is absent.

Install dependencies first:
  pip install h5py numpy
"""
import json, re, sys
from datetime import datetime, timedelta
from pathlib import Path
import numpy as np

ROOT         = Path(__file__).resolve().parent
DATA_DIR     = ROOT / "data"
GFS_DIR      = DATA_DIR / "gfs"
FRONTEND_DIR = ROOT / "frontend"
OUT          = FRONTEND_DIR / "precip_grid.json"

LAT_MIN, LAT_MAX = 28.5, 33.5
LON_MIN, LON_MAX = 75.5, 81.0

# ── helpers ────────────────────────────────────────────────────────────────

def require_h5py():
    try:
        import h5py
        return h5py
    except ImportError:
        sys.exit("Run: pip install h5py")

def bbox_mask(lat, lon):
    lat_idx = np.where((lat >= LAT_MIN) & (lat <= LAT_MAX))[0]
    lon_idx = np.where((lon >= LON_MIN) & (lon <= LON_MAX))[0]
    return lat_idx, lon_idx

def time_origin(units):
    m = re.search(r"since\s+(\d{4}-\d{2}-\d{2})(?:\s+(\d{2}:\d{2}:\d{2}))?", units)
    if not m:
        return datetime(1970, 1, 1)
    return datetime.strptime(m.group(1) + " " + (m.group(2) or "00:00:00"),
                             "%Y-%m-%d %H:%M:%S")

# ── source 1: new per-day downscaled bundle ─────────────────────────────────

def find_latest_run_dir():
    """Return the most recent data/gfs/<issue>/<run>/ folder, or None."""
    if not GFS_DIR.exists():
        return None
    issue_dirs = sorted([d for d in GFS_DIR.iterdir() if d.is_dir()], reverse=True)
    for issue_dir in issue_dirs:
        run_dirs = sorted([d for d in issue_dir.iterdir() if d.is_dir()], reverse=True)
        for run_dir in run_dirs:
            day_dirs = [d for d in run_dir.iterdir() if d.is_dir()]
            if day_dirs:
                return run_dir
    return None


def load_from_gfs_bundle(h5py):
    """
    Read per-day downscaled_rainfall_<date>.nc files.
    Each file holds variable 'rainfall_mm_day' (daily total, not cumulative).
    Returns list of (date_str, cells) where cells = [[lat, lon, mm], ...].
    """
    run_dir = find_latest_run_dir()
    if run_dir is None:
        return None

    day_dirs = sorted([d for d in run_dir.iterdir() if d.is_dir()],
                      key=lambda d: d.name)

    days_out = []
    lat_step = lon_step = None

    for day_dir in day_dirs:
        valid_date = day_dir.name          # e.g. "2026-06-18"
        nc_path = day_dir / f"downscaled_rainfall_{valid_date}.nc"
        if not nc_path.exists():
            print(f"  [skip] {nc_path.name} not found")
            continue

        with h5py.File(str(nc_path), "r") as ds:
            lat  = np.array(ds["lat"][:],              dtype=float)
            lon  = np.array(ds["lon"][:],              dtype=float)
            rain = np.array(ds["rainfall_mm_day"][:],  dtype=float)
            fill = ds["rainfall_mm_day"].attrs.get("_FillValue")
            if fill is not None:
                rain = np.where(rain == float(np.array(fill).ravel()[0]), np.nan, rain)

        rain = np.where(np.isfinite(rain), np.maximum(rain, 0.0), 0.0)

        if lat_step is None and len(lat) > 1:
            lat_step = float(abs(np.median(np.diff(lat))))
            lon_step = float(abs(np.median(np.diff(lon))))

        lat_idx, lon_idx = bbox_mask(lat, lon)
        cells = [
            [round(float(lat[i]), 4), round(float(lon[j]), 4),
             round(float(rain[i, j]), 2)]
            for i in lat_idx for j in lon_idx
        ]
        nz = sum(1 for c in cells if c[2] > 0)
        mx = max((c[2] for c in cells), default=0)
        days_out.append({"date": valid_date, "cells": cells})
        print(f"  {valid_date}  cells={len(cells)}  nonzero={nz}  max={mx:.1f} mm")

    if not days_out:
        return None

    return {
        "lat_step": round(lat_step or 0.035, 4),
        "lon_step": round(lon_step or 0.035, 4),
        "days": days_out,
        "source": f"downscaled GFS bundle ({run_dir})",
    }

# ── source 2: legacy single-file GFS NetCDF ─────────────────────────────────

def find_old_nc():
    for name in ["2026_forecast_gfs_bbox_apcp.nc",
                 "2026_forecast_gfs_bbox_apcp (1).nc"]:
        p = DATA_DIR / name
        if p.exists():
            return p
    return None


def load_from_old_nc(h5py):
    nc_path = find_old_nc()
    if nc_path is None:
        return None

    print(f"  Reading legacy file: {nc_path.name}")
    with h5py.File(str(nc_path), "r") as ds:
        lat   = np.array(ds["latitude"][:],  dtype=float)
        lon   = np.array(ds["longitude"][:], dtype=float)
        time  = np.array(ds["time"][:],      dtype=float)
        tp    = np.array(ds["tp"][:],        dtype=float)
        fill  = ds["tp"].attrs.get("_FillValue")
        if fill is not None:
            tp = np.where(tp == float(np.array(fill).ravel()[0]), np.nan, tp)
        units_raw = ds["time"].attrs.get("units", b"days since 1970-01-01")
        units = units_raw.decode() if isinstance(units_raw, bytes) else str(units_raw)

    origin = time_origin(units)
    dates  = [(origin + timedelta(days=float(t))).date().isoformat() for t in time]

    lat_step = float(abs(np.median(np.diff(lat)))) if len(lat) > 1 else 0.25
    lon_step = float(abs(np.median(np.diff(lon)))) if len(lon) > 1 else 0.25
    lat_idx, lon_idx = bbox_mask(lat, lon)

    days_out = []
    for d in range(len(dates)):
        daily = tp[d] if d == 0 else tp[d] - tp[d - 1]
        daily = np.where(np.isfinite(daily), np.maximum(daily, 0.0), 0.0)
        cells = [
            [round(float(lat[i]), 4), round(float(lon[j]), 4),
             round(float(daily[i, j]), 2)]
            for i in lat_idx for j in lon_idx
        ]
        nz = sum(1 for c in cells if c[2] > 0)
        mx = max((c[2] for c in cells), default=0)
        days_out.append({"date": dates[d], "cells": cells})
        print(f"  {dates[d]}  cells={len(cells)}  nonzero={nz}  max={mx:.1f} mm")

    return {
        "lat_step": round(lat_step, 4),
        "lon_step": round(lon_step, 4),
        "days": days_out,
        "source": nc_path.name,
    }

# ── main ────────────────────────────────────────────────────────────────────

def main():
    h5py = require_h5py()

    # Prefer the new high-res per-day bundle; fall back to old single file.
    print("Looking for downscaled GFS bundle in data/gfs/ ...")
    result = load_from_gfs_bundle(h5py)

    if result is None:
        print("  Not found — falling back to legacy GFS NetCDF ...")
        result = load_from_old_nc(h5py)

    if result is None:
        sys.exit("No NetCDF data found. Place files in data/gfs/ or data/.")

    source  = result.pop("source", "unknown")
    n_days  = len(result["days"])
    n_cells = len(result["days"][0]["cells"]) if result["days"] else 0
    res_deg = result["lat_step"]

    FRONTEND_DIR.mkdir(exist_ok=True)
    OUT.write_text(json.dumps(result, separators=(",", ":")), encoding="utf-8")

    print(f"\nSource  : {source}")
    print(f"Days    : {n_days}")
    print(f"Cells/d : {n_cells}  (resolution ~{res_deg}°)")
    print(f"Written : {OUT}")


if __name__ == "__main__":
    main()
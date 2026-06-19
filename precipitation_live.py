"""
Live precipitation grid router
-------------------------------
Provides a precipitation grid for the HP+Uttarakhand map overlay using
LIVE Open-Meteo data — the same source used by /api/forecast/{village_id}.

This replaces the stale static NetCDF grid (frontend/precip_grid.json,
which has fixed dates 2026-06-01..09) for the map overlay, so the map
colours always match what each village's "View Forecast" popup shows.

Open-Meteo supports batched requests via comma-separated lat/lon lists,
so the whole HP+UK grid (~0.25° resolution, ~575 points) is fetched in a
single HTTP call and cached for a few minutes.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request

from fastapi import APIRouter, HTTPException, Query

from backend.climatology import classify_against_climatology, nearest_climatology

router = APIRouter()

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
TIMEOUT_S = 25

# HP + Uttarakhand bounding box, 0.25° grid (575 points -> still 1 batch call).
#
# Bounds widened to 28.25-33.75 / 75.25-81.25 so the FULL extent of both
# states is covered, including southern Uttarakhand's Terai belt (down to
# ~28.4N, e.g. Udham Singh Nagar) and easternmost Pithoragarh (~81.0E) —
# the old 28.5-33.5/75.5-81.0 box clipped both of those, so villages there
# fell back to a distant/extrapolated nearest cell instead of real data.
#
# Step tightened from 0.5° (~55km cells -> dozens of villages sharing one
# identical number) to 0.25° (~27km cells). Open-Meteo's batch endpoint
# supports up to 1000 locations per call (https://open-meteo.com), and this
# grid is 575 points, so it's still a single request, comfortably under
# both that cap and the free-tier rate limits (10k/day, 5k/hour) even with
# the 10-minute cache producing at most ~6 upstream calls/hour.
GRID_LAT_MIN, GRID_LAT_MAX = 28.25, 33.75
GRID_LON_MIN, GRID_LON_MAX = 75.25, 81.25
GRID_STEP = 0.25

CACHE_TTL_S = 600  # 10 minutes
_cache: dict[str, tuple[float, dict]] = {}


def _build_grid() -> list[tuple[float, float]]:
    points = []
    lat = GRID_LAT_MIN
    while lat <= GRID_LAT_MAX + 1e-9:
        lon = GRID_LON_MIN
        while lon <= GRID_LON_MAX + 1e-9:
            points.append((round(lat, 2), round(lon, 2)))
            lon += GRID_STEP
        lat += GRID_STEP
    return points


def _fetch_batch(points: list[tuple[float, float]]) -> list[dict]:
    lats = ",".join(str(p[0]) for p in points)
    lons = ",".join(str(p[1]) for p in points)
    params = {
        "latitude": lats,
        "longitude": lons,
        "daily": "precipitation_sum",
        "timezone": "Asia/Kolkata",
        "forecast_days": 7,
    }
    url = f"{OPEN_METEO_URL}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"User-Agent": "hp-monsoon-portal/1.0"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise HTTPException(502, f"Open-Meteo API error: {e.code} {e.reason}")
    except urllib.error.URLError as e:
        raise HTTPException(504, f"Could not reach Open-Meteo: {e}")
    except Exception as e:
        raise HTTPException(502, f"Invalid response from Open-Meteo: {e}")

    # Batched requests return a list of per-location objects in the same order
    if isinstance(data, dict):
        data = [data]
    return data


@router.get("/precipitation/live-grid")
def live_precipitation_grid(day_index: int = Query(0, ge=0, le=6)):
    """
    Return a precipitation grid for HP+Uttarakhand using LIVE Open-Meteo
    daily forecasts — consistent with /api/forecast/{village_id}.

    Response shape mirrors the static precip_grid.json so the frontend
    can swap data sources with minimal change:
      { "lat_step": 0.5, "lon_step": 0.5,
        "days": [ { "date": "...", "cells": [[lat, lon, mm], ...] }, ... ] }
    """
    cache_key = "hp_uk_live_grid"
    now = time.time()
    cached = _cache.get(cache_key)
    if cached and (now - cached[0]) < CACHE_TTL_S:
        payload = cached[1]
    else:
        points = _build_grid()
        results = _fetch_batch(points)

        # Determine number of days available (Open-Meteo returns same dates for all points)
        first_daily = (results[0] or {}).get("daily", {})
        dates = first_daily.get("time", [])
        n_days = len(dates)

        days = [{"date": d, "cells": []} for d in dates]

        for (lat, lon), loc_data in zip(points, results):
            daily = (loc_data or {}).get("daily", {})
            precs = daily.get("precipitation_sum", [])
            for i in range(min(n_days, len(precs))):
                mm = precs[i]
                mm = round(float(mm), 2) if mm is not None else 0.0
                days[i]["cells"].append([lat, lon, mm])

        payload = {
            "lat_step": GRID_STEP,
            "lon_step": GRID_STEP,
            "source": "Open-Meteo (live)",
            "generated_at": now,
            "days": days,
        }
        _cache[cache_key] = (now, payload)

    idx = min(day_index, len(payload["days"]) - 1) if payload["days"] else 0
    day = payload["days"][idx] if payload["days"] else {"date": None, "cells": []}

    # Add climatology classification per cell for consistency with the
    # village-level dashboard's "climatology" badges.
    cells_with_clim = []
    for lat, lon, mm in day["cells"]:
        clim = nearest_climatology(round(lat, 2), round(lon, 2))
        classification = classify_against_climatology(mm, clim) if clim else None
        cells_with_clim.append({
            "lat": lat, "lon": lon, "precip_mm": mm,
            "climatology_category": classification["category"] if classification else None,
            "climatology_label": classification["label"] if classification else None,
        })

    return {
        "source": payload["source"],
        "lat_step": payload["lat_step"],
        "lon_step": payload["lon_step"],
        "date": day["date"],
        "day_index": idx,
        "requested_day_index": day_index,
        "available_dates": [d["date"] for d in payload["days"]],
        "units": "mm",
        "cell_count": len(cells_with_clim),
        "cells": cells_with_clim,
    }

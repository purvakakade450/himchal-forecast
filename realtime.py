"""
Real-time forecast source: Open-Meteo Forecast API -> 15-min village series.

Open-Meteo (https://open-meteo.com) is a free, no-API-key weather service. We
fetch live hourly ``temperature_2m`` and ``precipitation`` for each village by
its latitude/longitude and convert the hourly values into the 96 x 15-min
arrays the existing ETL aggregation pipeline expects:

- Temperature is linearly interpolated from hourly to 15-min steps.
- Precipitation (mm per hour) is split evenly across its four 15-min slices so
  daily totals are preserved.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from datetime import date

import numpy as np
import pandas as pd

OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
STEPS_PER_DAY = 96  # 24 hours x 4 (15-min)
BATCH_SIZE = 50  # villages per Open-Meteo request
REQUEST_TIMEOUT_S = 60


class RealtimeFetchError(RuntimeError):
    """Raised when live forecast data cannot be retrieved."""


def _hourly_to_15min_temp(hourly_temp: np.ndarray) -> np.ndarray:
    """Linearly interpolate hourly temperature to 15-min resolution (96 steps)."""
    n_hours = len(hourly_temp)
    hour_positions = np.arange(n_hours)
    target = np.arange(STEPS_PER_DAY) * 0.25
    target = np.clip(target, 0, n_hours - 1)
    return np.interp(target, hour_positions, hourly_temp)


def _hourly_to_15min_precip(hourly_precip: np.ndarray) -> np.ndarray:
    """Spread hourly precipitation (mm) evenly over four 15-min slices each."""
    per_slice = np.repeat(hourly_precip, 4) / 4.0
    out = np.zeros(STEPS_PER_DAY, dtype=float)
    n = min(STEPS_PER_DAY, len(per_slice))
    out[:n] = per_slice[:n]
    return out


def _request_batch(
    lats: list[float], lons: list[float], forecast_days: int
) -> list[dict]:
    params = {
        "latitude": ",".join(f"{v:.4f}" for v in lats),
        "longitude": ",".join(f"{v:.4f}" for v in lons),
        "hourly": "temperature_2m,precipitation",
        "forecast_days": forecast_days,
        "timezone": "UTC",
    }
    url = f"{OPEN_METEO_URL}?{urllib.parse.urlencode(params)}"
    try:
        with urllib.request.urlopen(url, timeout=REQUEST_TIMEOUT_S) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        raise RealtimeFetchError(f"Open-Meteo request failed: {exc}") from exc

    # A single coordinate returns a dict; multiple coordinates return a list.
    if isinstance(payload, dict):
        return [payload]
    return payload


def _series_by_day(
    location: dict, forecast_days: int
) -> dict[int, tuple[np.ndarray, np.ndarray]]:
    """Split one location's hourly response into per-day 15-min arrays."""
    hourly = location.get("hourly") or {}
    times = hourly.get("time") or []
    temps = hourly.get("temperature_2m") or []
    precs = hourly.get("precipitation") or []
    if not times:
        raise RealtimeFetchError("Open-Meteo response missing hourly data")

    df = pd.DataFrame(
        {
            "time": pd.to_datetime(times),
            "temp": pd.to_numeric(temps, errors="coerce"),
            "precip": pd.to_numeric(precs, errors="coerce"),
        }
    )
    df["temp"] = df["temp"].ffill().bfill().fillna(0.0)
    df["precip"] = df["precip"].fillna(0.0).clip(lower=0.0)
    df["day"] = df["time"].dt.date

    by_offset: dict[int, tuple[np.ndarray, np.ndarray]] = {}
    for day, group in df.groupby("day"):
        group = group.sort_values("time")
        temp_15 = _hourly_to_15min_temp(group["temp"].to_numpy(dtype=float))
        precip_15 = _hourly_to_15min_precip(group["precip"].to_numpy(dtype=float))
        by_offset[day] = (precip_15, temp_15)
    return by_offset


def fetch_village_series(
    villages: pd.DataFrame, forecast_days: int, start: date
) -> dict[tuple[int, int], tuple[np.ndarray, np.ndarray]]:
    """Fetch live series for every village.

    Returns a mapping of ``(village_id, day_offset) -> (precip_15, temp_15)``.
    Raises :class:`RealtimeFetchError` if no location could be retrieved.
    """
    rows = list(villages.itertuples())
    result: dict[tuple[int, int], tuple[np.ndarray, np.ndarray]] = {}

    for batch_start in range(0, len(rows), BATCH_SIZE):
        batch = rows[batch_start : batch_start + BATCH_SIZE]
        lats = [r.latitude for r in batch]
        lons = [r.longitude for r in batch]
        locations = _request_batch(lats, lons, forecast_days)
        if len(locations) != len(batch):
            raise RealtimeFetchError(
                f"Open-Meteo returned {len(locations)} locations for {len(batch)} villages"
            )

        for village, location in zip(batch, locations):
            by_day = _series_by_day(location, forecast_days)
            ordered = sorted(by_day)
            for offset in range(forecast_days):
                if offset < len(ordered):
                    result[(village.id, offset)] = by_day[ordered[offset]]

    if not result:
        raise RealtimeFetchError("No live forecast data retrieved")
    return result

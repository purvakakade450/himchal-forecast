"""
ETL: model output -> DuckDB village-level forecasts.

Usage:
  python -m etl.process_forecast                    # live data (Open-Meteo)
  python -m etl.process_forecast --nc path/to.nc    # ingest real NetCDF
  python -m etl.process_forecast --sample           # synthetic demo data (offline)

By default the ETL pulls real-time hourly forecasts from the free Open-Meteo
API for every village. If the live source is unavailable it falls back to
synthetic sample data so the database can still be built offline.
"""

from __future__ import annotations

import argparse
import math
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from etl.config import (
    DATA_DIR,
    DB_PATH,
    GRID_LAT_MAX,
    GRID_LAT_MIN,
    GRID_LON_MAX,
    GRID_LON_MIN,
    GRID_STEP_LAT,
    GRID_STEP_LON,
    PRECIP_ALERT_3H_MM,
    PRECIP_ALERT_DAILY_MM,
    PRECIP_BLOCK_HOURS,
    VILLAGES_CSV,
)
from etl.realtime import RealtimeFetchError, fetch_village_series


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlon / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def lat_lon_to_grid(lat: float, lon: float) -> tuple[int, int]:
    gi = int(round((lat - GRID_LAT_MIN) / GRID_STEP_LAT))
    gj = int(round((lon - GRID_LON_MIN) / GRID_STEP_LON))
    return max(0, gi), max(0, gj)


def bind_villages_to_grid(villages: pd.DataFrame) -> pd.DataFrame:
    villages = villages.copy()
    gi, gj = zip(*[lat_lon_to_grid(r.latitude, r.longitude) for r in villages.itertuples()])
    villages["grid_i"] = gi
    villages["grid_j"] = gj
    return villages


def init_schema(conn: duckdb.DuckDBPyConnection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS villages (
            id INTEGER PRIMARY KEY,
            name VARCHAR,
            block VARCHAR,
            district VARCHAR,
            state VARCHAR,
            latitude DOUBLE,
            longitude DOUBLE,
            grid_i INTEGER,
            grid_j INTEGER
        );
        CREATE TABLE IF NOT EXISTS forecast_daily (
            village_id INTEGER,
            forecast_date DATE,
            temp_min DOUBLE,
            temp_max DOUBLE,
            precip_total_mm DOUBLE,
            trend VARCHAR,
            alert_level VARCHAR,
            updated_at TIMESTAMP,
            PRIMARY KEY (village_id, forecast_date)
        );
        CREATE TABLE IF NOT EXISTS forecast_precip_blocks (
            village_id INTEGER,
            forecast_date DATE,
            block_index INTEGER,
            block_start_hour INTEGER,
            precip_mm DOUBLE,
            PRIMARY KEY (village_id, forecast_date, block_index)
        );
        CREATE TABLE IF NOT EXISTS forecast_temp_hourly (
            village_id INTEGER,
            forecast_date DATE,
            hour INTEGER,
            temp_c DOUBLE,
            PRIMARY KEY (village_id, forecast_date, hour)
        );
        CREATE TABLE IF NOT EXISTS feedback (
            id BIGINT PRIMARY KEY,
            village_id INTEGER,
            rating VARCHAR,
            created_at TIMESTAMP,
            client_lat DOUBLE,
            client_lon DOUBLE
        );
        CREATE TABLE IF NOT EXISTS flood_reports (
            id INTEGER PRIMARY KEY,
            report_type VARCHAR,
            severity VARCHAR,
            village_id INTEGER,
            latitude DOUBLE,
            longitude DOUBLE,
            note VARCHAR,
            created_at TIMESTAMP
        );
        CREATE SEQUENCE IF NOT EXISTS feedback_id_seq START 1;
        """
    )


def seed_demo_flood_reports(conn: duckdb.DuckDBPyConnection) -> None:
    """Sample community reports (like Mumbai Flood map demos)."""
    count = conn.execute("SELECT count(*) FROM flood_reports").fetchone()[0]
    if count > 0:
        return
    demos = [
        (1, "waterlogging", "moderate", 1, 32.243, 77.189, "Road near market flooded", 0),
        (2, "landslide", "high", 3, 31.105, 77.173, "Debris on NH-5 stretch", 2),
        (3, "flood", "high", 16, 31.957, 77.109, "Beas river level rising", 5),
        (4, "road_blocked", "moderate", 6, 32.219, 76.323, "Fallen tree on link road", 8),
        (5, "cloudburst", "high", 8, 32.571, 77.028, "Heavy burst reported upstream", 1),
    ]
    now = datetime.now(UTC).replace(tzinfo=None)
    for rid, rtype, sev, vid, lat, lon, note, hours_ago in demos:
        ts = now - timedelta(hours=hours_ago)
        conn.execute(
            """
            INSERT INTO flood_reports
            (id, report_type, severity, village_id, latitude, longitude, note, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [rid, rtype, sev, vid, lat, lon, note, ts],
        )


def purge_old_forecasts(conn: duckdb.DuckDBPyConnection, keep_from: date) -> None:
    conn.execute("DELETE FROM forecast_daily WHERE forecast_date < ?", [keep_from])
    conn.execute("DELETE FROM forecast_precip_blocks WHERE forecast_date < ?", [keep_from])
    conn.execute("DELETE FROM forecast_temp_hourly WHERE forecast_date < ?", [keep_from])


def aggregate_15min_precip(precip_15min: np.ndarray, block_hours: int = 3) -> np.ndarray:
    """Sum 15-min steps into block_hours accumulation blocks."""
    steps_per_block = (block_hours * 60) // 15
    n_blocks = len(precip_15min) // steps_per_block
    trimmed = precip_15min[: n_blocks * steps_per_block]
    return trimmed.reshape(n_blocks, steps_per_block).sum(axis=1)


def aggregate_15min_temp(temp_15min: np.ndarray) -> tuple[float, float, np.ndarray]:
    """Rolling max/min for day; hourly means for chart."""
    temp_min = float(np.min(temp_15min))
    temp_max = float(np.max(temp_15min))
    hourly = []
    for h in range(24):
        start, end = h * 4, (h + 1) * 4
        if end <= len(temp_15min):
            hourly.append(float(np.mean(temp_15min[start:end])))
        else:
            hourly.append(float(temp_15min[-1]))
    return temp_min, temp_max, np.array(hourly)


def compute_trend_and_alert(
    precip_blocks: np.ndarray, precip_daily: float, temp_min: float, temp_max: float
) -> tuple[str, str]:
    alert = "none"
    if precip_daily >= PRECIP_ALERT_DAILY_MM or np.any(precip_blocks >= PRECIP_ALERT_3H_MM):
        alert = "extreme_rain"
    elif precip_daily >= PRECIP_ALERT_DAILY_MM * 0.6:
        alert = "heavy_rain"

    if precip_daily > 15:
        trend = "rainy"
    elif precip_daily > 3:
        trend = "showers"
    elif temp_max - temp_min > 12:
        trend = "variable"
    else:
        trend = "clear"
    return trend, alert


def load_netcdf_series(nc_path: Path, grid_i: int, grid_j: int) -> tuple[np.ndarray, np.ndarray]:
    try:
        import xarray as xr
    except ImportError as exc:
        raise ImportError("Install xarray and netCDF4 for --nc ingestion") from exc

    ds = xr.open_dataset(nc_path)
    # Expect variables: precip, temp (15-min), lat, lon dims or flat grid index
    lat_name = next((n for n in ("lat", "latitude", "y") if n in ds.coords or n in ds.dims), None)
    lon_name = next((n for n in ("lon", "longitude", "x") if n in ds.coords or n in ds.dims), None)
    if lat_name and lon_name:
        lats = ds[lat_name].values
        lons = ds[lon_name].values
        lat_idx = int(np.argmin(np.abs(lats - (GRID_LAT_MIN + grid_i * GRID_STEP_LAT))))
        lon_idx = int(np.argmin(np.abs(lons - (GRID_LON_MIN + grid_j * GRID_STEP_LON))))
        precip = ds["precip"].isel({lat_name: lat_idx, lon_name: lon_idx}).values.squeeze()
        temp = ds["temp"].isel({lat_name: lat_idx, lon_name: lon_idx}).values.squeeze()
    else:
        precip = ds["precip"].isel(grid_cell=grid_i * 1000 + grid_j).values.squeeze()
        temp = ds["temp"].isel(grid_cell=grid_i * 1000 + grid_j).values.squeeze()
    ds.close()
    return np.asarray(precip, dtype=float), np.asarray(temp, dtype=float)


def generate_sample_series(village_id: int, day_offset: int) -> tuple[np.ndarray, np.ndarray]:
    """96 x 15-min slices for one day (demo when no NetCDF)."""
    rng = np.random.default_rng(village_id * 1000 + day_offset)
    base_temp = 18 + (village_id % 7) + day_offset * 0.5
    hours = np.arange(96) * 0.25
    diurnal = 6 * np.sin((hours - 6) / 24 * 2 * np.pi)
    temp = base_temp + diurnal + rng.normal(0, 0.8, 96)
    precip = np.maximum(0, rng.exponential(0.15, 96))
    if day_offset == 0 and village_id % 5 == 0:
        precip[40:52] += rng.uniform(8, 14, 12)  # simulated cloudburst window
    return precip, temp


def ingest_village_day(
    village_id: int,
    forecast_date: date,
    precip_15: np.ndarray,
    temp_15: np.ndarray,
    conn: duckdb.DuckDBPyConnection,
    updated_at: datetime,
) -> None:
    precip_blocks = aggregate_15min_precip(precip_15, PRECIP_BLOCK_HOURS)
    temp_min, temp_max, hourly = aggregate_15min_temp(temp_15)
    precip_daily = float(np.sum(precip_15))
    trend, alert = compute_trend_and_alert(precip_blocks, precip_daily, temp_min, temp_max)

    conn.execute(
        """
        INSERT OR REPLACE INTO forecast_daily
        (village_id, forecast_date, temp_min, temp_max, precip_total_mm, trend, alert_level, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [village_id, forecast_date, temp_min, temp_max, precip_daily, trend, alert, updated_at],
    )
    for idx, mm in enumerate(precip_blocks):
        conn.execute(
            """
            INSERT OR REPLACE INTO forecast_precip_blocks
            (village_id, forecast_date, block_index, block_start_hour, precip_mm)
            VALUES (?, ?, ?, ?, ?)
            """,
            [village_id, forecast_date, idx, idx * PRECIP_BLOCK_HOURS, float(mm)],
        )
    for hour, t in enumerate(hourly):
        conn.execute(
            """
            INSERT OR REPLACE INTO forecast_temp_hourly
            (village_id, forecast_date, hour, temp_c)
            VALUES (?, ?, ?, ?)
            """,
            [village_id, forecast_date, hour, float(t)],
        )


def run_etl(
    nc_path: Path | None = None, forecast_days: int = 5, use_sample: bool = False
) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    villages = pd.read_csv(VILLAGES_CSV)
    villages = bind_villages_to_grid(villages)

    conn = duckdb.connect(str(DB_PATH))
    init_schema(conn)

    conn.execute("DELETE FROM villages")
    conn.register("v_df", villages)
    conn.execute("INSERT INTO villages SELECT * FROM v_df")

    today = date.today()
    purge_old_forecasts(conn, today - timedelta(days=2))
    updated_at = datetime.now(UTC).replace(tzinfo=None)

    # Default source priority: explicit NetCDF, then live Open-Meteo, then sample.
    realtime_series: dict[tuple[int, int], tuple[np.ndarray, np.ndarray]] | None = None
    source = "sample"
    if nc_path and nc_path.exists():
        source = "netcdf"
    elif not use_sample:
        try:
            realtime_series = fetch_village_series(villages, forecast_days, today)
            source = "open-meteo"
        except RealtimeFetchError as exc:
            print(f"[WARN] Live forecast unavailable ({exc}); using sample data.")
            source = "sample"

    for day_offset in range(forecast_days):
        fdate = today + timedelta(days=day_offset)
        for row in villages.itertuples():
            if source == "netcdf":
                try:
                    precip_15, temp_15 = load_netcdf_series(nc_path, row.grid_i, row.grid_j)
                except Exception:
                    precip_15, temp_15 = generate_sample_series(row.id, day_offset)
            elif source == "open-meteo" and realtime_series is not None:
                series = realtime_series.get((row.id, day_offset))
                if series is not None:
                    precip_15, temp_15 = series
                else:
                    precip_15, temp_15 = generate_sample_series(row.id, day_offset)
            else:
                precip_15, temp_15 = generate_sample_series(row.id, day_offset)
            ingest_village_day(row.id, fdate, precip_15, temp_15, conn, updated_at)

    seed_demo_flood_reports(conn)
    conn.close()
    print(
        f"ETL complete -> {DB_PATH} "
        f"({len(villages)} villages, {forecast_days} days, source={source})"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Monsoon forecast ETL")
    parser.add_argument("--nc", type=Path, help="Path to NetCDF4 model output")
    parser.add_argument("--days", type=int, default=5, help="Forecast horizon in days")
    parser.add_argument(
        "--sample",
        action="store_true",
        help="Use synthetic sample data instead of live Open-Meteo data",
    )
    args = parser.parse_args()
    run_etl(nc_path=args.nc, forecast_days=args.days, use_sample=args.sample)


if __name__ == "__main__":
    main()

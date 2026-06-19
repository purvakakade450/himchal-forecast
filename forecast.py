"""Forecast router.

Both precipitation AND dates/outlook structure come entirely from the
NetCDF forecast file — no external API (Open-Meteo or otherwise) is
called anywhere in this file. Temperature isn't available in the NetCDF
data, so temp_min/temp_max/temp_hourly are left at 0.0/empty rather than
being fetched live; this is intentional, not a bug.
"""
from __future__ import annotations

from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException

from backend.village_registry import get_village, load_registry
from backend.climatology import classify_against_climatology, nearest_climatology
from backend.routers.precipitation import netcdf_point_outlook
from backend.models import (
    ClimatologyInfo,
    DayForecast,
    ForecastResponse,
    PrecipBlock,
    TempHourly,
    VillageSummary,
)

router = APIRouter()


def _alert_level(precip_mm: float) -> str:
    if precip_mm >= 64.5:
        return "extreme_rain"
    if precip_mm >= 35.5:
        return "heavy_rain"
    return "none"


def _trend_for(precip_mm: float) -> str:
    """GFS has no weather code, so trend is derived directly from the
    day's NetCDF precipitation total."""
    if precip_mm >= 35.5:
        return "rainy"
    if precip_mm >= 2.5:
        return "showers"
    return "clear"


def _netcdf_blocks(total_mm: float) -> list[PrecipBlock]:
    # NetCDF provides daily accumulated precipitation only. Split the daily
    # total evenly into 3-hour bins so charts use NetCDF-only values.
    per_block = round(total_mm / 8, 2)
    return [
        PrecipBlock(block_index=i, block_start_hour=i * 3, precip_mm=per_block)
        for i in range(8)
    ]


def _climatology_for_day(lat: float, lon: float, precip_mm: float) -> ClimatologyInfo | None:
    """Ground a forecast day's precipitation in the 2015-2025 IMERG monsoon
    climatology for this village's location, so the displayed value can be
    read in its real-world historical context rather than as a bare number."""
    clim = nearest_climatology(lat, lon)
    if not clim:
        return None
    result = classify_against_climatology(precip_mm, clim)
    return ClimatologyInfo(
        category=result["category"],
        label=result["label"],
        threshold_mm=result.get("threshold_mm"),
        threshold_key=result.get("threshold_key"),
        p50=clim.get("p50"),
        p90=clim.get("p90"),
        p99=clim.get("p99"),
    )


def _day_from_netcdf(nc_day: dict, lat: float, lon: float) -> DayForecast:
    """Build one DayForecast entirely from a netcdf_point_day()-shaped dict.
    Temperature fields are not available from this data source and are
    left at 0.0 / empty — precipitation is the only live value here."""
    mm = round(float(nc_day["precip_mm"]), 1)
    return DayForecast(
        date=nc_day["date"],
        temp_min=0.0,
        temp_max=0.0,
        precip_total_mm=mm,
        trend=_trend_for(mm),
        alert_level=_alert_level(mm),
        precip_blocks=_netcdf_blocks(mm),
        temp_hourly=[],
        climatology=_climatology_for_day(lat, lon, mm),
    )


@router.get("/forecast/bulk")
def get_bulk_forecast(day_index: int = 0):
    """
    Return precipitation (mm) for ALL registered villages for a given
    day_index from the NetCDF file.

    Used by the map overlay to colour every village polygon with the same
    live data that individual /api/forecast/{id} calls would return.

    Response: { "day_index": N, "date": "YYYY-MM-DD",
                "villages": [ { "id", "lat", "lon", "precip_mm" }, ... ] }
    """
    villages_all = [v for v in load_registry() if v.get("state") == "Himachal Pradesh"]
    rows = [(v["id"], v["latitude"], v["longitude"]) for v in villages_all]
    rows.sort(key=lambda r: r[0])

    if not rows:
        return {"day_index": day_index, "date": None, "villages": []}

    villages_out = []
    target_date = None
    for row in rows:
        nc_day = netcdf_point_outlook(row[1], row[2], start_day_index=day_index, days=1)[0]
        target_date = nc_day["date"]
        mm = nc_day["precip_mm"]
        villages_out.append({"id": row[0], "lat": row[1], "lon": row[2], "precip_mm": mm})

    return {"day_index": day_index, "date": target_date, "villages": villages_out}


@router.get("/forecast/{village_id}", response_model=ForecastResponse)
def get_forecast(village_id: int):
    vrow = get_village(village_id)
    if not vrow:
        raise HTTPException(404, "Village not found")

    village = VillageSummary(
        id=vrow["id"], name=vrow["name"], block=vrow["block"],
        district=vrow["district"], state=vrow["state"],
        latitude=vrow["latitude"], longitude=vrow["longitude"],
    )

    # Today + next 6 days, all read directly from the NetCDF forecast file.
    # No external API (Open-Meteo or otherwise) is called anywhere here.
    nc_days = netcdf_point_outlook(village.latitude, village.longitude, start_day_index=0, days=7)
    if not nc_days:
        raise HTTPException(503, "Forecast data unavailable from NetCDF file. Try again.")

    today_fc = _day_from_netcdf(nc_days[0], village.latitude, village.longitude)
    outlook = [_day_from_netcdf(d, village.latitude, village.longitude) for d in nc_days[1:]]

    return ForecastResponse(
        village=village,
        updated_at=datetime.now(timezone.utc).isoformat(),
        today=today_fc,
        outlook=outlook,
    )
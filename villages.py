"""
Villages API — backed entirely by backend.village_registry (built from the
HP + UK village-boundary GeoJSON files), NOT the old CSV-seeded DuckDB
`villages` table. This is what makes every HP and UK village (not just the
148 originally hand-curated into villages.csv) searchable, mappable, and
forecastable.
"""
import math

from fastapi import APIRouter, HTTPException, Query

from backend.models import VillageSummary
from backend.village_registry import (
    get_village,
    load_registry,
    nearest_village as reg_nearest_village,
    search_villages as reg_search_villages,
)

router = APIRouter()


def _to_summary(v: dict) -> VillageSummary:
    return VillageSummary(
        id=v["id"], name=v["name"], block=v["block"],
        district=v["district"], state=v["state"],
        latitude=v["latitude"], longitude=v["longitude"],
    )


@router.get("/villages/search", response_model=list[VillageSummary])
def search_villages(
    q: str = Query("", min_length=0, max_length=80),
    state: str | None = Query(None, max_length=40),
):
    limit = 20 if q.strip() else 15
    results = reg_search_villages(q, state=state, limit=limit)
    return [_to_summary(v) for v in results]


@router.get("/villages/all", response_model=list[VillageSummary])
def all_villages(state: str | None = Query(None, max_length=40)):
    """Return all villages for map overlay — no search filter."""
    villages = load_registry()
    if state:
        villages = [v for v in villages if v["state"] == state]
    villages = sorted(villages, key=lambda v: v["name"])
    return [_to_summary(v) for v in villages]


@router.get("/villages/nearest", response_model=VillageSummary)
def nearest_village(
    lat: float = Query(..., ge=6.0, le=37.5),
    lon: float = Query(..., ge=68.0, le=97.5),
):
    HP_UK_LAT_MIN, HP_UK_LAT_MAX = 28.5, 33.5
    HP_UK_LON_MIN, HP_UK_LON_MAX = 75.0, 81.5
    if not (HP_UK_LAT_MIN <= lat <= HP_UK_LAT_MAX and HP_UK_LON_MIN <= lon <= HP_UK_LON_MAX):
        raise HTTPException(
            404,
            "📍 Your location is outside the coverage area. "
            "This portal covers Himachal Pradesh and Uttarakhand only. "
            "Please search for a village manually.",
        )
    v = reg_nearest_village(lat, lon, max_km=80.0)
    if not v:
        raise HTTPException(404, "No village found within 80 km of your location.")
    return _to_summary(v)


@router.get("/villages/{village_id}", response_model=VillageSummary)
def get_village_by_id(village_id: int):
    v = get_village(village_id)
    if not v:
        raise HTTPException(404, "Village not found")
    return _to_summary(v)


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dlat = math.radians(lat2 - lat1)
    dlon = math.radians(lon2 - lon1)
    a = math.sin(dlat / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlon / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))
"""
In-memory registry of every Himachal Pradesh + Uttarakhand village,
built directly from the bundled village-boundary GeoJSON files.

This replaces the old villages.csv / DuckDB `villages` table as the
source of truth for the village list, so the portal covers ALL HP + UK
villages (not just the ~148 villages that were hand-curated into the CSV).

Precipitation and forecast data remain fully real-time (Open-Meteo /
GFS grid) — only the village *list* (id, name, district, block, lat/lon)
comes from this module.
"""
from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from backend.config import FRONTEND_DIR

HP_GEOJSON = FRONTEND_DIR / "hp_villages.geojson"
UK_GEOJSON = FRONTEND_DIR / "uk_villages.geojson"

# The HP village geojson stores names with a lossy transliteration where
# certain diacritics were dropped during conversion. Map the surviving
# placeholder characters back to plausible Roman letters so names are at
# least readable (e.g. "Ham|Rpur" -> "Hamuapur", "@Tpur" -> "Atpur").
_CHAR_FIXUP = {"@": "A", ">": "a", "|": "u", "<": "i"}


def _clean_name(raw: str | None) -> str:
    if not raw:
        return "Unknown"
    out = raw
    for bad, good in _CHAR_FIXUP.items():
        out = out.replace(bad, good)
    return out.strip()


def _polygon_centroid(coords) -> tuple[float, float]:
    """Average of the outer-ring vertices (simple centroid approximation,
    good enough for village-sized polygons)."""
    ring = coords[0] if isinstance(coords[0][0], (list, tuple)) else coords
    if isinstance(ring[0][0], (list, tuple)):
        ring = ring[0]
    xs = [p[0] for p in ring]
    ys = [p[1] for p in ring]
    return sum(ys) / len(ys), sum(xs) / len(xs)  # (lat, lon)


def _feature_centroid(feature: dict) -> tuple[float, float] | None:
    geom = feature.get("geometry") or {}
    coords = geom.get("coordinates")
    gtype = geom.get("type")
    if not coords:
        return None
    try:
        if gtype == "Polygon":
            return _polygon_centroid(coords)
        if gtype == "MultiPolygon":
            # Use the largest ring by vertex count as representative
            largest = max(coords, key=lambda poly: len(poly[0]))
            return _polygon_centroid(largest)
    except (IndexError, TypeError, ZeroDivisionError):
        return None
    return None


@lru_cache(maxsize=1)
def load_registry() -> list[dict]:
    """Return every HP + UK village as a dict:
    {id, name, block, district, state, latitude, longitude}
    """
    villages: list[dict] = []

    # --- Himachal Pradesh: no stable ids in source geojson, assign sequential ---
    if HP_GEOJSON.exists():
        gj = json.loads(HP_GEOJSON.read_text(encoding="utf-8"))
        for i, feat in enumerate(gj.get("features", []), start=1):
            props = feat.get("properties", {})
            centroid = _feature_centroid(feat)
            if not centroid:
                continue
            lat, lon = centroid
            villages.append({
                "id": i,
                "name": _clean_name(props.get("village")),
                "block": _clean_name(props.get("tehsil")) or _clean_name(props.get("district")),
                "district": _clean_name(props.get("district")),
                "state": "Himachal Pradesh",
                "latitude": round(lat, 5),
                "longitude": round(lon, 5),
            })

    # --- Uttarakhand: source geojson already has stable ids (>=1000) ---
    if UK_GEOJSON.exists():
        gj = json.loads(UK_GEOJSON.read_text(encoding="utf-8"))
        for feat in gj.get("features", []):
            props = feat.get("properties", {})
            centroid = _feature_centroid(feat)
            if not centroid:
                continue
            lat, lon = centroid
            villages.append({
                "id": int(props.get("id")),
                "name": _clean_name(props.get("village")),
                "block": _clean_name(props.get("tehsil")) or _clean_name(props.get("district")),
                "district": _clean_name(props.get("district")),
                "state": props.get("state") or "Uttarakhand",
                "latitude": round(lat, 5),
                "longitude": round(lon, 5),
            })

    return villages


@lru_cache(maxsize=1)
def _by_id() -> dict[int, dict]:
    return {v["id"]: v for v in load_registry()}


def get_village(village_id: int) -> dict | None:
    return _by_id().get(village_id)


def search_villages(q: str = "", state: str | None = None, limit: int = 20) -> list[dict]:
    villages = load_registry()
    if state:
        villages = [v for v in villages if v["state"] == state]
    q = q.strip().lower()
    if not q:
        return sorted(villages, key=lambda v: v["name"])[:limit]

    def matches(v: dict) -> bool:
        return (
            q in v["name"].lower()
            or q in v["block"].lower()
            or q in v["district"].lower()
            or q in v["state"].lower()
        )

    def rank(v: dict) -> tuple:
        name = v["name"].lower()
        if name == q:
            return (0, name)
        if name.startswith(q):
            return (1, name)
        if v["block"].lower().startswith(q):
            return (2, name)
        return (3, name)

    found = [v for v in villages if matches(v)]
    found.sort(key=rank)
    return found[:limit]


def nearest_village(lat: float, lon: float, max_km: float = 80.0) -> dict | None:
    import math

    villages = load_registry()
    if not villages:
        return None

    def haversine_km(lat1, lon1, lat2, lon2):
        r = 6371.0
        p1, p2 = math.radians(lat1), math.radians(lat2)
        dlat = math.radians(lat2 - lat1)
        dlon = math.radians(lon2 - lon1)
        a = math.sin(dlat / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dlon / 2) ** 2
        return 2 * r * math.asin(math.sqrt(a))

    best = min(villages, key=lambda v: (v["latitude"] - lat) ** 2 + (v["longitude"] - lon) ** 2)
    if haversine_km(lat, lon, best["latitude"], best["longitude"]) > max_km:
        return None
    return best
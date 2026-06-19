from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException, Query

from backend.database import read_connection, write_connection
from backend.models import FloodReportCreate, FloodReportOut
from backend.village_registry import get_village

router = APIRouter()

PERIOD_SQL = {
    "today": "CAST(created_at AS DATE) >= current_date",
    "7d": "created_at >= current_timestamp - INTERVAL '7' DAY",
    "all": "1=1",
}

# Himachal Pradesh + Uttarakhand combined bounding box, used both to
# validate new report coordinates and to filter reports-without-a-village
# (e.g. a map click with no nearby village) by rough state.
HP_UK_LAT_MIN, HP_UK_LAT_MAX = 28.5, 33.5
HP_UK_LON_MIN, HP_UK_LON_MAX = 75.0, 81.5
HP_LON_MAX_FOR_SPLIT = 79.0  # rough HP/UK longitude split for un-villaged reports


def _infer_state_for_point(lat: float, lon: float) -> str:
    """Used only when a report has no village_id, to bucket it for the
    state-filtered list view. Not exact — HP and UK overlap a little near
    the border — but good enough for a coarse map-period filter."""
    return "Uttarakhand" if lon > HP_LON_MAX_FOR_SPLIT else "Himachal Pradesh"


@router.get("/flood-reports", response_model=list[FloodReportOut])
def list_flood_reports(
    period: str = Query("today", pattern="^(today|7d|all)$"),
    state: str = Query("Himachal Pradesh", max_length=40),
):
    """
    Village metadata (name/district/state) is resolved from the live
    village_registry (HP + UK GeoJSON), not a DB join — so reports against
    any HP or UK village (not just the legacy 148 CSV rows) resolve
    correctly.
    """
    where_time = PERIOD_SQL.get(period, PERIOD_SQL["today"])
    with read_connection() as conn:
        rows = conn.execute(
            f"""
            SELECT id, report_type, severity, village_id,
                   latitude, longitude, note, created_at
            FROM flood_reports
            WHERE {where_time}
            ORDER BY created_at DESC
            LIMIT 1000
            """
        ).fetchall()

    out = []
    for r in rows:
        rid, rtype, severity, village_id, lat, lon, note, created_at = r
        village_name = district = None
        row_state = None
        if village_id:
            v = get_village(village_id)
            if v:
                village_name, district, row_state = v["name"], v["district"], v["state"]
        if row_state is None:
            row_state = _infer_state_for_point(lat, lon)
        if row_state != state:
            continue
        out.append(FloodReportOut(
            id=rid, report_type=rtype, severity=severity, village_id=village_id,
            village_name=village_name, district=district,
            latitude=lat, longitude=lon, note=note, created_at=str(created_at),
        ))
        if len(out) >= 500:
            break
    return out


@router.post("/flood-reports", response_model=FloodReportOut)
def create_flood_report(body: FloodReportCreate):
    if not (HP_UK_LAT_MIN <= body.lat <= HP_UK_LAT_MAX and HP_UK_LON_MIN <= body.lon <= HP_UK_LON_MAX):
        raise HTTPException(400, "Location must be within Himachal Pradesh or Uttarakhand.")

    village_name = district = None
    if body.village_id:
        v = get_village(body.village_id)
        if not v:
            raise HTTPException(404, "Village not found")
        village_name, district = v["name"], v["district"]

    with write_connection() as conn:
        next_id = conn.execute(
            "SELECT COALESCE(MAX(id), 0) + 1 FROM flood_reports"
        ).fetchone()[0]
        created = datetime.now(UTC).replace(tzinfo=None)

        conn.execute(
            """
            INSERT INTO flood_reports
            (id, report_type, severity, village_id, latitude, longitude, note, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            [next_id, body.report_type, body.severity, body.village_id,
             body.lat, body.lon, body.note, created],
        )

    return FloodReportOut(
        id=next_id, report_type=body.report_type, severity=body.severity,
        village_id=body.village_id, village_name=village_name, district=district,
        latitude=body.lat, longitude=body.lon, note=body.note, created_at=str(created),
    )
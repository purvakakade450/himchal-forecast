from fastapi import APIRouter, HTTPException

from backend.config import DB_PATH
from backend.database import db_exists, read_connection
from backend.village_registry import load_registry

router = APIRouter()


@router.get("/meta")
def get_meta():
    if not db_exists():
        raise HTTPException(
            503,
            "Forecast database not ready. Administrator must run the ETL pipeline.",
        )
    with read_connection() as conn:
        row = conn.execute(
            "SELECT max(updated_at), count(*) FROM forecast_daily"
        ).fetchone()
    village_count = len(load_registry())
    return {
        "ready": True,
        "last_updated": str(row[0]) if row[0] else None,
        "forecast_rows": row[1],
        "village_count": village_count,
        "db_path": str(DB_PATH.name),
        "villages_source": "hp_villages.geojson + uk_villages.geojson",
    }
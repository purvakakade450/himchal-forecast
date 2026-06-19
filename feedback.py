from datetime import UTC, datetime

from fastapi import APIRouter, HTTPException

from backend.database import db_exists, write_connection
from backend.models import FeedbackRequest
from backend.village_registry import get_village

router = APIRouter()


@router.post("/feedback")
def submit_feedback(body: FeedbackRequest):
    if not db_exists():
        raise HTTPException(503, "Database unavailable")

    # Validate village_id against the live HP+UK registry (GeoJSON-backed),
    # not the legacy CSV-seeded DuckDB table — so feedback works for every
    # HP and UK village, not just the original 148.
    if not get_village(body.village_id):
        raise HTTPException(404, "Unknown village_id")

    with write_connection() as conn:
        next_id = conn.execute(
            "SELECT COALESCE(MAX(id), 0) + 1 FROM feedback"
        ).fetchone()[0]

        conn.execute(
            """
            INSERT INTO feedback (id, village_id, rating, created_at, client_lat, client_lon)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            [
                next_id,
                body.village_id,
                body.rating,
                datetime.now(UTC).replace(tzinfo=None),
                body.client_lat,
                body.client_lon,
            ],
        )
    return {"ok": True, "message": "Thank you — your report helps improve forecasts."}
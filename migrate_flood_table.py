"""Add flood_reports table to an existing database without full ETL."""

import sys
from pathlib import Path

import duckdb

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from etl.config import DB_PATH
from etl.process_forecast import init_schema, seed_demo_flood_reports

if __name__ == "__main__":
    conn = duckdb.connect(str(DB_PATH))
    init_schema(conn)
    seed_demo_flood_reports(conn)
    conn.close()
    print("flood_reports table ready")

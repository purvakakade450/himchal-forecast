from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
VILLAGES_CSV = DATA_DIR / "villages.csv"
DB_PATH = DATA_DIR / "forecasts.duckdb"

GRID_LAT_MIN = 28.5
GRID_LAT_MAX = 33.5
GRID_LON_MIN = 76.0
GRID_LON_MAX = 81.5
GRID_STEP_LAT = 0.009
GRID_STEP_LON = 0.009

PRECIP_ALERT_3H_MM = 45.0
PRECIP_ALERT_DAILY_MM = 80.0
PRECIP_BLOCK_HOURS = 3

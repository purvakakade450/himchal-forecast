"""
Import a large Himachal Pradesh village CSV into data/villages.csv

CSV columns (header required):
  name, block, district, latitude, longitude
  (state defaults to Himachal Pradesh; id auto-assigned)

Usage:
  python -m etl.import_villages --input path/to/hp_villages.csv
  python -m etl.import_villages --input hp.csv --merge   # keep existing UK rows
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from etl.config import VILLAGES_CSV


def load_input(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path)
    required = {"name", "block", "district", "latitude", "longitude"}
    missing = required - set(df.columns.str.lower())
    if missing:
        raise SystemExit(f"Missing columns: {missing}")
    df.columns = [c.lower() for c in df.columns]
    if "state" not in df.columns:
        df["state"] = "Himachal Pradesh"
    return df


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--input", type=Path, required=True)
    parser.add_argument("--merge", action="store_true", help="Keep non-HP rows from existing file")
    args = parser.parse_args()

    incoming = load_input(args.input)
    if args.merge and VILLAGES_CSV.exists():
        existing = pd.read_csv(VILLAGES_CSV)
        keep = existing[existing["state"] != "Himachal Pradesh"]
        start_id = int(existing["id"].max()) + 1
    else:
        keep = pd.DataFrame()
        start_id = 1

    incoming = incoming.drop_duplicates(subset=["name", "district"])
    incoming.insert(0, "id", range(start_id, start_id + len(incoming)))

    out = pd.concat([keep, incoming[["id", "name", "block", "district", "state", "latitude", "longitude"]]], ignore_index=True)
    out.to_csv(VILLAGES_CSV, index=False)
    print(f"Wrote {len(out)} villages to {VILLAGES_CSV}")
    print("Run: python -m etl.process_forecast")


if __name__ == "__main__":
    main()

"""Run a query through the Sumo Logic API and save the result as CSV (same columns as a UI Aggregates export).

  python -m log_anomaly.run_query app_errors --env dev --hours 48            # -> data/api/dev/app_errors.csv
  python -m log_anomaly.run_query log_sources --env prod --hours 24 --show 30
  python -m log_anomaly.run_query --text '_sourceCategory=dev/* | count by _sourceCategory' --hours 1 --show 50

Needs SUMO_ACCESS_ID / SUMO_ACCESS_KEY in .env. Aggregate queries only (count/sum/... by ...).
"""
import argparse
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pandas as pd

from log_anomaly.extract import ROOT, load_env, load_query, load_settings
from log_anomaly.query import env_prefix
from log_anomaly.sumo import SumoClient

LOCAL_TZ = "America/New_York"


def client():
    load_env()
    if not os.environ.get("SUMO_ACCESS_ID") or not os.environ.get("SUMO_ACCESS_KEY"):
        sys.exit("Missing SUMO_ACCESS_ID / SUMO_ACCESS_KEY in .env")
    s = load_settings()["sumo"]
    endpoint = os.environ.get("SUMO_API_ENDPOINT") or s["api_endpoint"]
    return SumoClient(endpoint, os.environ["SUMO_ACCESS_ID"], os.environ["SUMO_ACCESS_KEY"],
                      poll_seconds=3, job_timeout_minutes=s.get("job_timeout_minutes", 60))


def run(text, start, end, time_zone=LOCAL_TZ):
    """Aggregate results as a DataFrame; _timeslice converted to the UI export format so the CSVs are interchangeable."""
    df = client().run_aggregate(text, start, end, time_zone=time_zone)
    if "_timeslice" in df and len(df):
        t = pd.to_datetime(df["_timeslice"], utc=True).dt.tz_convert(time_zone)
        df["_timeslice"] = t.dt.strftime("%m/%d/%Y %H:%M:%S.000 %z")
    return df


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("name", nargs="?", help="query file in queries/ without .sumo")
    ap.add_argument("--text", help="run this query text instead of a file")
    ap.add_argument("--env", default="prod")
    ap.add_argument("--hours", type=float, default=48)
    ap.add_argument("--out", help="CSV path (default data/api/<env>/<name>.csv)")
    ap.add_argument("--show", type=int, default=0, help="print the first N rows")
    a = ap.parse_args()
    if not a.name and not a.text:
        ap.error("give a query name or --text")
    text = a.text or load_query(f"queries/{a.name}.sumo", env_prefix(a.env))
    end = datetime.now(timezone.utc)
    start = end - timedelta(hours=a.hours)
    df = run(text, start, end)
    out = Path(a.out) if a.out else ROOT / "data" / "api" / a.env / f"{a.name or 'query'}.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    df.to_csv(out, index=False)
    print(f"{len(df):,} rows -> {out}")
    if a.show:
        with pd.option_context("display.width", 250, "display.max_colwidth", 120):
            print(df.head(a.show).to_string())


if __name__ == "__main__":
    main()

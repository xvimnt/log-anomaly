"""Download Sumo Logic history, one day and one query at a time.

Incremental: only fetches days missing from data/raw/, so monthly retraining
only adds the latest month instead of re-scanning 6 months.

Usage:
  python -m log_anomaly.extract                       # last lookback_days (180) up to yesterday
  python -m log_anomaly.extract --days 7              # last 7 days
  python -m log_anomaly.extract --start 2026-06-01 --end 2026-06-30 --only http_counts
  python -m log_anomaly.extract --dry-run             # show what would be downloaded without calling Sumo

Credentials via environment variables (or .env file): SUMO_ACCESS_ID, SUMO_ACCESS_KEY
"""
import argparse
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import yaml

from log_anomaly.sumo import SumoClient

ROOT = Path(__file__).resolve().parents[2]


def load_settings():
    return yaml.safe_load((ROOT / "config" / "settings.yaml").read_text())


def load_query(path, env="prod"):
    """Strip comment lines (//) and fill in the environment ({{env}} -> prod / dev) before sending to Sumo."""
    lines = (ROOT / path).read_text().splitlines()
    return "\n".join(l for l in lines if not l.lstrip().startswith("//")).strip().replace("{{env}}", env)


def load_env():
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


def out_path(name, day):
    return ROOT / "data" / "raw" / name / f"{day.isoformat()}.parquet"


def fetch_day(client, name, spec, day, tz):
    start = datetime.combine(day, datetime.min.time())
    df = client.run_aggregate(load_query(spec["file"]), start, start + timedelta(days=1), tz)
    keys = [k.lower() for k in spec["keys"]]
    for c in df.columns:
        if c not in keys:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    p = out_path(name, day)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    df.to_parquet(tmp, index=False)
    tmp.rename(p)  # atomic write: an existing file is always complete
    return name, day, len(df)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int)
    ap.add_argument("--start", type=date.fromisoformat)
    ap.add_argument("--end", type=date.fromisoformat)
    ap.add_argument("--only", action="append", help="query name (can be repeated)")
    ap.add_argument("--force", action="store_true", help="re-download days that already exist")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    cfg = load_settings()
    today = datetime.now(timezone.utc).date()
    end = a.end or today - timedelta(days=1)                  # never the current day (incomplete)
    start = a.start or end - timedelta(days=(a.days or cfg["training"]["lookback_days"]) - 1)
    queries = {k: v for k, v in cfg["queries"].items() if not a.only or k in a.only}

    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    todo = [(n, s, d) for n, s in queries.items() for d in days
            if a.force or not out_path(n, d).exists()]
    print(f"{start} -> {end}: {len(days)} days x {len(queries)} queries, {len(todo)} jobs remaining")
    if a.dry_run or not todo:
        for n, _, d in todo[:20]:
            print("  ", n, d)
        return

    load_env()
    if not os.environ.get("SUMO_ACCESS_ID") or not os.environ.get("SUMO_ACCESS_KEY"):
        sys.exit("Missing SUMO_ACCESS_ID / SUMO_ACCESS_KEY (environment variables or .env)")
    s = cfg["sumo"]
    client = SumoClient(s["api_endpoint"], os.environ["SUMO_ACCESS_ID"], os.environ["SUMO_ACCESS_KEY"],
                        s["poll_seconds"], s["job_timeout_minutes"])

    failed = []
    with ThreadPoolExecutor(max_workers=s["max_parallel_jobs"]) as pool:
        futs = {pool.submit(fetch_day, client, n, spec, d, s["time_zone"]): (n, d) for n, spec, d in todo}
        for i, f in enumerate(as_completed(futs), 1):
            n, d = futs[f]
            try:
                _, _, rows = f.result()
                print(f"[{i}/{len(todo)}] {n} {d}: {rows} rows")
            except Exception as e:  # a failed day does not stop the rest; retried on the next run
                failed.append((n, d))
                print(f"[{i}/{len(todo)}] {n} {d}: ERROR {e}")
    if failed:
        sys.exit(f"{len(failed)} jobs failed; re-run the command to retry them")


if __name__ == "__main__":
    main()

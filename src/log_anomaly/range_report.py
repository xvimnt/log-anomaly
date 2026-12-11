"""Report of a date range: the same page as the live view, for [start, end) in New York time.

  python -m log_anomaly.range_report --env prod --start 2026-12-10T00:00 --end 2026-12-11T00:00 --out report.json

Errors are compared with the 7 days before each moment, so the data needed is [start - 7 days, end + 1 hour]
(the extra hour lets a deploy near the end be judged). When the live folder (data/live/<env>/, kept by the web page)
holds all of it, it is read as is, without calling Sumo; otherwise the range is downloaded once into
data/reports/<env>/ (one search per query and day, one at a time) and reused by later reports.

Runs as its own process from the web server so a long download does not hold the live checks or mix their logs.
"""
import argparse
import json
import sys
from pathlib import Path

import pandas as pd

from log_anomaly import deploy_check as dc
from log_anomaly import monitor
from log_anomaly.extract import ROOT, load_settings

MAX_DAYS = 7          # each 15-min slice is compared with its 7 days before: ~40 s per day of range


def needed(start, end):
    return start - dc.HISTORY, end + dc.AFTER


def build(env, start, end, out):
    cfg = load_settings()["monitor"]
    start, end = pd.Timestamp(start).floor(monitor.SLICE), pd.Timestamp(end).ceil(monitor.SLICE)
    if end <= start:
        sys.exit("the end of the range must be after its start")
    if end - start > pd.Timedelta(days=MAX_DAYS):
        sys.exit(f"ranges of up to {MAX_DAYS} days")
    now = pd.Timestamp.now(tz=monitor.LOCAL_TZ).tz_localize(None)
    if start >= now:
        sys.exit("the range starts in the future")
    end = min(end, now.ceil(monitor.SLICE))
    lo, hi = needed(start, end)
    live = ROOT / "data" / "live" / env
    cov = monitor.coverage(live)
    # the live folder is enough if it starts early enough and reaches the end (a check of the last 5 min counts)
    if cov and cov[0] <= lo and min(hi, now) <= cov[1] + pd.Timedelta("5min"):
        folder = live
        print(f"» using the live data ({cov[0]:%b %d %H:%M} -> {cov[1]:%b %d %H:%M}), no Sumo search needed")
    else:
        folder = ROOT / "data" / "reports" / env
        print(f"» downloading {lo:%b %d %H:%M} -> {min(hi, now):%b %d %H:%M} from Sumo into {folder} "
              "(days already there are reused)")
        monitor.fetch_range(env, folder, lo, min(hi, now), cfg)
    print(f"» comparing every 15 minutes with the 7 days before (about 40 s per day of range)", flush=True)
    data = monitor.run(folder, env, since=str(lo), until=str(end), scan_from=str(start), as_data=True)
    data["meta"]["range"] = {"start": f"{start:%Y-%m-%dT%H:%M}", "end": f"{end:%Y-%m-%dT%H:%M}"}
    Path(out).write_text(json.dumps(data, default=str))
    print(f"report ready: {out}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", default="prod")
    ap.add_argument("--start", required=True, help="New York time, e.g. 2026-12-10T00:00")
    ap.add_argument("--end", required=True)
    ap.add_argument("--out", required=True, help="JSON file for the web page")
    a = ap.parse_args()
    if a.env not in load_settings()["monitor"]["environments"]:
        ap.error(f"unknown env {a.env}")
    build(a.env, a.start, a.end, a.out)


if __name__ == "__main__":
    main()

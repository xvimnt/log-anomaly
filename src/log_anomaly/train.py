"""Train the traffic model on exports of the general queries and save it for `score`.

  python -m log_anomaly.query http_counts --env dev             # paste in Sumo, export 1 week per file
  python -m log_anomaly.train --env dev --data data/train/dev   # -> models/dev/model.joblib
  python -m log_anomaly.score --model models/dev/model.joblib --http-counts export.csv --report

--data is a folder with the CSV exports, named after their query: http_counts*.csv, http_latency*.csv,
ci_levels*.csv (each optional; several files per query are merged, overlaps dropped). The model learns each host's
normal range by time of day and day of week, so it needs at least a week of history, ideally 3-4 weeks.
Train one model per environment: dev, qa and prod have very different traffic.
"""
import argparse
from pathlib import Path

import pandas as pd

from log_anomaly.data import load_all
from log_anomaly.model import AnomalyModel

ROOT = Path(__file__).resolve().parents[2]
QUERIES = ("http_counts", "http_latency", "ci_levels")
MIN_DAYS = 7
UI_EXPORT_LIMIT = 100_000


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", default="dev", help="model folder name: models/<env>/ (default dev)")
    ap.add_argument("--data", help="folder with the exports (default data/train/<env>)")
    ap.add_argument("--out", help="model file (default models/<env>/model.joblib)")
    a = ap.parse_args()

    data = Path(a.data) if a.data else ROOT / "data" / "train" / a.env
    inputs = {q: sorted(data.glob(f"{q}*.csv")) for q in QUERIES}
    inputs = {q: f for q, f in inputs.items() if f}
    if not inputs:
        raise SystemExit(f"no http_counts*.csv / http_latency*.csv / ci_levels*.csv in {data}")
    for f in (f for fs in inputs.values() for f in fs):
        if sum(1 for _ in open(f)) - 1 >= UI_EXPORT_LIMIT:
            raise SystemExit(f"{f.name} has 100,000 rows: the Sumo export was cut. Export shorter ranges (e.g. 2-3 days).")

    df = load_all(**inputs)
    days = (df["t"].max() - df["t"].min()).total_seconds() / 86400
    print(f"{len(df):,} rows, {df['project'].nunique()} projects, {df['host'].nunique()} hosts, {days:.1f} days "
          f"({df['t'].min():%b %d} -> {df['t'].max():%b %d})")
    slices = df["t"].drop_duplicates().sort_values()
    gaps = slices.diff()[slices.diff() > pd.Timedelta("2h")]
    if len(gaps):
        print(f"warning: {len(gaps)} gaps over 2 h (missing exports?), largest {gaps.max()}")
    if days < MIN_DAYS:
        raise SystemExit(f"only {days:.1f} days: the model needs at least {MIN_DAYS} (it learns each weekday and hour).")

    model = AnomalyModel().fit(df)
    out = Path(a.out) if a.out else ROOT / "models" / a.env / "model.joblib"
    model.save(out)
    print(f"model: {out} ({sum(len(v) for v in model.series_codes.values())} series)")


if __name__ == "__main__":
    main()

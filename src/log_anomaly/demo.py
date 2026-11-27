"""End-to-end demo: train on the first part of the month, score the last week, measure, report, alert.

  python -m log_anomaly.demo                 # writes reports/demo.html and reports/teams_card.json
  python -m log_anomaly.demo --send-teams    # also posts the alert to TEAMS_WEBHOOK_URL (from .env)
"""
import argparse
import json
import time
from pathlib import Path

import pandas as pd

from log_anomaly import report
from log_anomaly.data import load_all
from log_anomaly.evaluate import inject, match
from log_anomaly.extract import load_env
from log_anomaly.incidents import build_incidents, send_to_teams, teams_card, to_alerts
from log_anomaly.model import AnomalyModel

ROOT = Path(__file__).resolve().parents[2]
SAMPLE = ROOT / "data" / "sample"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--test-days", type=int, default=7)
    ap.add_argument("--send-teams", action="store_true")
    a = ap.parse_args()

    df = load_all(SAMPLE / "http_counts_oct.csv", SAMPLE / "http_latency_oct.csv", SAMPLE / "ci_levels_oct.csv")
    # split at local midnight so the test period is whole days
    last = df["t"].max().tz_convert("America/New_York").normalize() + pd.Timedelta(days=1)
    cut = (last - pd.Timedelta(days=a.test_days)).tz_convert("UTC")
    train, test = df[df["t"] < cut], df[df["t"] >= cut]
    print(f"train {train['t'].min():%b %d} -> {train['t'].max():%b %d} ({len(train):,} rows) | "
          f"test {test['t'].min():%b %d} -> {test['t'].max():%b %d} ({len(test):,} rows)")

    t0 = time.time()
    model = AnomalyModel().fit(train)
    train_s = time.time() - t0
    model.save(ROOT / "models" / "demo" / "model.joblib")
    print(f"trained in {train_s:.0f}s")

    # 1) real test week
    scored = model.score(test)
    incidents = build_incidents(scored)
    # 2) same week with planted failures -> how many do we catch?
    planted_test, planted = inject(test, per_scenario=50)   # 200 planted failures
    planted, recall_by = match(planted, build_incidents(model.score(planted_test)))

    alerts = to_alerts(incidents)
    high = alerts[alerts["severity"] == "high"]
    days = (test["t"].max() - test["t"].min()).total_seconds() / 86400
    summary = dict(
        projects=df["project"].nunique(), series=sum(len(v) for v in model.series_codes.values()),
        recall=planted["detected"].mean(), planted=len(planted), alerts_per_day=len(high) / days,
        train_seconds=train_s,
        train_range=f"{train['t'].min():%b %d}–{train['t'].max():%b %d}, {train['t'].max():%Y}",
        test_range=f"{test['t'].min():%b %d}–{test['t'].max():%b %d}",
        by_sev=", ".join(f"{v} {k}" for k, v in alerts["severity"].value_counts().items()),
    )
    card = teams_card((high if len(high) else alerts).drop_duplicates("series"))
    out = ROOT / "reports"
    out.mkdir(exist_ok=True)
    (out / "teams_card.json").write_text(json.dumps(card, indent=2, ensure_ascii=False))
    alerts.to_csv(out / "alerts.csv", index=False)
    report.build(out / "demo.html", summary=summary, recall_by=recall_by, incidents=incidents, alerts=alerts,
                 scored=scored, card=card)

    print(f"\nsimulated failures caught: {summary['recall']:.0%} of {len(planted)}")
    print(recall_by.to_string())
    print(f"\nreal test week: {len(incidents)} bursts -> {len(alerts)} alerts ({summary['by_sev']}) -> "
          f"{summary['alerts_per_day']:.1f} Teams alerts/day")
    print(f"report: {out / 'demo.html'}")

    if a.send_teams:
        load_env()
        print("Teams:", send_to_teams(card))


if __name__ == "__main__":
    main()

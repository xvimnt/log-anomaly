"""Score new Sumo exports with a trained model and list what it flags.

  python -m log_anomaly.score --http-counts data/experiment/prueba1.csv
  python -m log_anomaly.score --http-counts a.csv --http-latency b.csv --ci-levels c.csv --model models/demo/model.joblib

Inputs are Aggregates-tab exports of the queries in queries/ (any time range; render them for an environment
with `python -m log_anomaly.query http_counts --env dev`). Use a model trained on the same environment
(models/demo = prod; others with `python -m log_anomaly.train`).
Prints every flagged incident and the alerts that would go to Teams; writes reports/score_alerts.csv.
"""
import argparse
from pathlib import Path

import pandas as pd

from log_anomaly.data import load_all
from log_anomaly import report
from log_anomaly.incidents import build_incidents, describe, teams_card, to_alerts
from log_anomaly.model import AnomalyModel

ROOT = Path(__file__).resolve().parents[2]
LOCAL_TZ = "America/New_York"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--http-counts")
    ap.add_argument("--http-latency")
    ap.add_argument("--ci-levels")
    ap.add_argument("--model", default=str(ROOT / "models" / "demo" / "model.joblib"))
    ap.add_argument("--project", help="only show this project")
    ap.add_argument("--report", nargs="?", const="auto",
                    help="write an HTML report (default name: reports/report_<first input file>.html)")
    ap.add_argument("--keep-last", action="store_true",
                    help="also score the last 5-min slice (normally incomplete when the export runs mid-slice)")
    a = ap.parse_args()

    model = AnomalyModel.load(a.model)
    df = load_all(a.http_counts, a.http_latency, a.ci_levels)
    if not a.keep_last:
        # an export taken at 08:52 contains a half-filled 08:50 slice: every service looks like it lost
        # most of its traffic. Production scoring must likewise only use slices that are complete.
        last = df["t"].max()
        print(f"dropping last slice {last.tz_convert(LOCAL_TZ):%H:%M} (incomplete); use --keep-last to score it")
        df = df[df["t"] < last]
    if a.project:
        df = df[df["project"] == a.project]
    scored = model.score(df)
    unknown = sorted(set(df["series"]) - set(scored["series"]))

    print(f"model trained on {model.trained_on[0][:10]} -> {model.trained_on[1][:10]}")
    print(f"scored {len(scored):,} of {len(df):,} rows | "
          f"{df['t'].min().tz_convert(LOCAL_TZ):%b %d %H:%M} -> {df['t'].max().tz_convert(LOCAL_TZ):%H:%M} local")
    if unknown:
        print(f"{len(unknown)} series not seen in training (not scored), e.g. {unknown[:3]}")

    inc = build_incidents(scored)
    alerts = to_alerts(inc) if len(inc) else inc
    print(f"\n{len(inc)} incidents -> {len(alerts)} alerts")
    for _, r in alerts.iterrows():
        print(f"  [{r['severity']:6s}] {r['project']} · {r['group']} ({r['source']}) "
              f"{r['start'].tz_convert(LOCAL_TZ):%H:%M}-{r['end'].tz_convert(LOCAL_TZ):%H:%M} | {describe(r)} | hosts: {r['host_list']}")

    # anomalous rows that did not (yet) form an incident: useful when the window is short
    lone = scored[scored["is_anomaly"]]
    if len(lone):
        print(f"\n{len(lone)} anomalous 5-min rows in total:")
        for _, r in lone.sort_values("t").iterrows():
            print(f"  {r['t'].tz_convert(LOCAL_TZ):%H:%M} {r['host']:28s} {r['metric']:9s} "
                  f"value {r['value']:.3f} expected {r['expected']:.3f} (hi {r['expected_hi']:.3f}) score {r['score']:.1f}")
    out = ROOT / "reports"
    out.mkdir(exist_ok=True)
    alerts.to_csv(out / "score_alerts.csv", index=False)

    if a.report:
        inputs = [f for f in (a.http_counts, a.http_latency, a.ci_levels) if f]
        path = Path(a.report) if a.report != "auto" else out / f"report_{Path(inputs[0]).stem}.html"
        t0, t1 = df["t"].min().tz_convert(LOCAL_TZ), df["t"].max().tz_convert(LOCAL_TZ) + pd.Timedelta("5min")
        period = f"{t0:%b %d %H:%M}–{t1:%H:%M}" if t0.date() == t1.date() else f"{t0:%b %d}–{t1:%b %d}"
        notes = []
        if not a.keep_last:
            notes.append("The last 5-minute slice of the export was excluded because it is usually incomplete.")
        if unknown:
            notes.append(f"{len(unknown)} series were not in the training data and were not scored: " + ", ".join(unknown[:5]))
        meta = dict(period=period, rows=len(scored), projects=df["project"].nunique(), hosts=df["host"].nunique(),
                    model_period=f"{model.trained_on[0][5:10]} → {model.trained_on[1][5:10]}",
                    source="Inputs: " + ", ".join(Path(f).name for f in inputs), notes=notes)
        high = alerts[alerts["severity"] == "high"] if len(alerts) else alerts
        card = teams_card((high if len(high) else alerts).drop_duplicates("series")) if len(alerts) else None
        report.build_score(path, meta=meta, alerts=alerts, scored=scored, card=card)
        print(f"\nreport: {path}")


if __name__ == "__main__":
    main()

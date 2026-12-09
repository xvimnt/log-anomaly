"""Post-deploy check: did a deploy introduce new errors or make existing ones much worse?

  python -m log_anomaly.deploy_check --deploys data/experiment/deploys_detected.csv \
      --errors data/experiment/ci_errors.csv data/experiment/app_errors.csv

Inputs
  deploys: output of the deploy detection (time, project, apps, builds)
  errors:  exports of queries/ci_errors.sumo (PHP) and queries/app_errors.sumo (Python), 15-min slices:
           slice, project, firma, linea, veces, hosts

For every deploy, the hour after it is compared with the history of the same project before it:
  new      a signature (message + code line) never seen in the history, now occurring
  spike    a known signature occurring far more often than usual
  gone     a signature that was frequent before and stopped (likely fixed by the deploy)
Errors that already existed at the same level are ignored: they are not caused by the deploy.
"""
import argparse
from pathlib import Path

import pandas as pd

SLICE = pd.Timedelta("15min")
AFTER = pd.Timedelta("60min")      # window judged after the deploy
HISTORY = pd.Timedelta("7D")       # what counts as "seen before"
MIN_HISTORY = pd.Timedelta("24h")  # less than this and "new" is unreliable (daily crons look new)
NEW_MIN = 5                        # a new signature must occur this many times to fail the deploy
SPIKE_RATIO, SPIKE_MIN = 4.0, 30   # known signature: >= 4x its usual hourly count and +30 occurrences
GONE_MIN = 20                      # usual hourly count for "stopped after the deploy" to be worth saying


def load_errors(paths):
    e = pd.concat([pd.read_csv(p, dtype={"linea": str}) for p in paths], ignore_index=True)
    e["t"] = pd.to_datetime(e["slice"])
    e["linea"] = e["linea"].fillna("")
    e["sig"] = e["firma"] + "|" + e["linea"]
    return e


def check(deploy, errors):
    p, t = deploy["project"], deploy["time"]
    e = errors[errors["project"] == p]
    start = t.floor(SLICE) + SLICE                  # first slice fully after the deploy
    hist = e[(e["t"] >= t - HISTORY) & (e["t"] < t.floor(SLICE))]
    after = e[(e["t"] >= start) & (e["t"] < start + AFTER)]
    # each project's data can cover a different range (separate exports / queries)
    hist_span = t.floor(SLICE) - max(t - HISTORY, e["t"].min())
    if hist_span < MIN_HISTORY or start + AFTER > e["t"].max() + SLICE:
        return dict(verdict="skip", reason="menos de 24 h de historial antes del deploy")

    hours = hist_span / pd.Timedelta("1h")
    usual = hist.groupby("sig")["veces"].sum() / hours          # average per hour
    # usual level at this time of day (yesterday's same hour), so daily jobs aren't "spikes"
    same_hour = hist[(hist["t"] >= start - pd.Timedelta("1D")) & (hist["t"] < start - pd.Timedelta("1D") + AFTER)]
    usual = usual.combine(same_hour.groupby("sig")["veces"].sum(), max, fill_value=0)

    now = after.groupby("sig").agg(veces=("veces", "sum"), hosts=("hosts", "max"),
                                   firma=("firma", "first"), linea=("linea", "first"))
    now["usual"] = now.index.map(usual).fillna(0)
    new = now[(now["usual"] == 0) & (now["veces"] >= NEW_MIN)].sort_values("veces", ascending=False)
    spike = now[(now["usual"] > 0) & (now["veces"] >= SPIKE_RATIO * now["usual"])
                & (now["veces"] - now["usual"] >= SPIKE_MIN)].sort_values("veces", ascending=False)
    gone_sigs = usual[(usual >= GONE_MIN) & ~usual.index.isin(now.index)]
    gone = hist[hist["sig"].isin(gone_sigs.index)].groupby("sig").agg(firma=("firma", "first"), linea=("linea", "first"))
    gone["usual"] = gone_sigs

    verdict = "fail" if len(new) or len(spike) else "ok"
    return dict(verdict=verdict, new=new, spike=spike, gone=gone,
                total_after=int(after["veces"].sum()), total_usual=float(usual.sum()))


def short(firma, linea, n=150):
    s = firma.replace("Severity: ", "")
    s = s if len(s) <= n else s[:n] + "…"
    return f"{s} (línea {linea})" if linea else s


def message(d, r):
    head = f"{d['project']} · deploy {d['builds']} · {d['time']:%a %b %d %H:%M}"
    if r["verdict"] == "skip":
        return f"⏭️ {head}\n   sin datos suficientes: {r['reason']}"
    icon = "❌" if r["verdict"] == "fail" else "✅"
    lines = [f"{icon} {head}",
             f"   errores en la hora siguiente: {r['total_after']:,} (normal ≈ {r['total_usual']:,.0f}/h)"]
    for _, x in r["new"].head(5).iterrows():
        lines.append(f"   NUEVO  x{x['veces']:<5} en {x['hosts']} servidor(es): {short(x['firma'], x['linea'])}")
    for _, x in r["spike"].head(5).iterrows():
        u = "casi nunca" if x["usual"] < 0.5 else f"normal ≈ {x['usual']:.0f}/h"
        lines.append(f"   SUBIÓ  x{x['veces']:<5} ({u}): {short(x['firma'], x['linea'])}")
    for _, x in r["gone"].head(3).iterrows():
        lines.append(f"   YA NO OCURRE (antes ≈ {x['usual']:.0f}/h): {short(x['firma'], x['linea'], 100)}")
    if r["verdict"] == "ok" and not len(r["gone"]):
        lines.append("   sin errores nuevos ni aumentos")
    return "\n".join(lines)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--deploys", required=True)
    ap.add_argument("--errors", required=True, nargs="+")
    a = ap.parse_args()

    errors = load_errors(a.errors)
    deploys = pd.read_csv(a.deploys, parse_dates=["time"])
    # host-name builds (e.g. ALERTMESSAGE-API-Build198) only show up at 00:00 / 19:01, not the real deploy time
    deploys = deploys[~deploys["time"].dt.strftime("%H:%M").isin(["00:00", "19:01"])]
    deploys = deploys[deploys["project"].isin(errors["project"].unique())]
    rng = errors.groupby("project")["t"].agg(["min", "max"])
    deploys = deploys[deploys.apply(lambda d: rng.loc[d["project"], "min"] <= d["time"] <= rng.loc[d["project"], "max"], axis=1)]
    for p, r in rng.iterrows():
        print(f"  {p:22s} errors {r['min']:%b %d %H:%M} -> {r['max']:%b %d %H:%M}")
    print(f"{len(deploys)} deploys within those ranges\n")

    rows = []
    for _, d in deploys.sort_values("time").iterrows():
        r = check(d, errors)
        print(message(d, r) + "\n")
        rows.append(dict(time=d["time"], project=d["project"], builds=d["builds"], verdict=r["verdict"],
                         new=len(r.get("new", [])), spike=len(r.get("spike", [])), gone=len(r.get("gone", []))))
    out = Path(__file__).resolve().parents[2] / "reports" / "deploy_check.csv"
    pd.DataFrame(rows).to_csv(out, index=False)
    print(f"summary: {out}")


if __name__ == "__main__":
    main()

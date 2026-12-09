"""Post-deploy check: did a deploy introduce new errors or make existing ones much worse?

  python -m log_anomaly.deploy_check --deploys data/experiment/deploys_detected.csv \
      --errors data/experiment          # every *_errors*.csv in the folder (or list the files)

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
import json
import re
from pathlib import Path

import pandas as pd

from log_anomaly.extract import load_env
from log_anomaly.incidents import send_to_teams

SLICE = pd.Timedelta("15min")
AFTER = pd.Timedelta("60min")      # window judged after the deploy
HISTORY = pd.Timedelta("7D")       # what counts as "seen before"
MIN_HISTORY = pd.Timedelta("24h")  # less than this and "new" is unreliable (daily crons look new)
NEW_MIN = 5                        # a new signature must occur this many times to fail the deploy
SPIKE_RATIO, SPIKE_MIN = 4.0, 30   # known signature: >= 4x its usual hourly count and +30 occurrences
# messages every deploy produces by itself (not caused by the new code): gunicorn stopping the old workers
IGNORE = [r"was sent SIGTERM"]
GONE_MIN = 20                      # usual hourly count for "stopped after the deploy" to be worth saying


def load_errors(paths):
    """Files, or folders: a folder means every *_errors*.csv in it (ci_errors.csv, app_errors_1.csv, ...)."""
    files = [f for p in map(Path, paths) for f in (sorted(p.glob("*_errors*.csv")) if p.is_dir() else [p])]
    print("errors from: " + ", ".join(f.name for f in files))
    e = pd.concat([pd.read_csv(f, dtype={"linea": str}).assign(file=f.name) for f in files], ignore_index=True)
    e["t"] = pd.to_datetime(e["slice"])
    # time covered by each export, per project: files can leave gaps between them (Nov 15-17 and Dec 1-3)
    span = e.groupby("file")["t"].agg(["min", "max"])
    e.attrs["coverage"] = {p: [(span.loc[f, "min"], span.loc[f, "max"] + SLICE) for f in g["file"].unique()]
                           for p, g in e.groupby("project")}
    e["linea"] = e["linea"].fillna("")
    e["sig"] = e["firma"] + "|" + e["linea"]
    cov = e.attrs["coverage"]
    e = e[~e["firma"].str.contains("|".join(IGNORE), regex=True)].copy()
    e.attrs["coverage"] = cov
    return e


def check(deploy, errors):
    p, t = deploy["project"], deploy["time"]
    e = errors[errors["project"] == p]
    start = t.floor(SLICE) + SLICE                  # first slice fully after the deploy
    hist = e[(e["t"] >= t - HISTORY) & (e["t"] < t.floor(SLICE))]
    after = e[(e["t"] >= start) & (e["t"] < start + AFTER)]
    # only time actually covered by the exports counts (each project/query can have its own ranges and gaps)
    cov = errors.attrs.get("coverage", {}).get(p) or [(e["t"].min(), e["t"].max() + SLICE)]
    hist_span = sum((max(pd.Timedelta(0), min(b, t.floor(SLICE)) - max(a, t - HISTORY)) for a, b in cov), pd.Timedelta(0))
    if not any(a <= start and start + AFTER <= b for a, b in cov):
        return dict(verdict="skip", reason="los datos no cubren la hora después del deploy")
    if hist_span < MIN_HISTORY:
        return dict(verdict="skip", reason="menos de 24 h de historial antes del deploy")

    hours = hist_span / pd.Timedelta("1h")
    usual = hist.groupby("sig")["veces"].sum() / hours          # average per hour
    # usual level at this time of day (yesterday's same hour), so daily jobs aren't "spikes"
    same_hour = hist[(hist["t"] >= start - pd.Timedelta("1D")) & (hist["t"] < start - pd.Timedelta("1D") + AFTER)]
    usual = usual.combine(same_hour.groupby("sig")["veces"].sum(), max, fill_value=0)

    now = after.groupby("sig").agg(veces=("veces", "sum"), hosts=("hosts", "max"),
                                   firma=("firma", "first"), linea=("linea", "first"))
    now["usual"] = pd.Series(now.index.map(usual), index=now.index, dtype=float).fillna(0)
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
    # cron results are logged as JSON: show "cron <name>: <message>" instead of the whole object
    m = re.search(r'"MESSAGE":"((?:[^"\\]|\\.)*)"', s)
    if m:
        cron = re.search(r'"CRONNAME":"([^"]*)"', s)
        s = (f"cron {cron.group(1)}: " if cron else "") + m.group(1).replace("\\/", "/").replace("\\n", " ")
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


def teams_card(d, r) -> dict:
    """Adaptive Card for one deploy (Teams Workflows webhook), with the same evidence as message()."""
    ok = r["verdict"] == "ok"
    body = [{"type": "TextBlock", "size": "Large", "weight": "Bolder", "wrap": True,
             "text": f"{'✅' if ok else '❌'} {d['project']} · deploy {d['builds']}"},
            {"type": "TextBlock", "isSubtle": True, "spacing": "None", "wrap": True,
             "text": f"{d['time']:%a %b %d %H:%M} · errores en la hora siguiente: {r['total_after']:,} "
                     f"(normal ≈ {r['total_usual']:,.0f}/h)"}]

    def section(title, df, value):
        if len(df):
            body.append({"type": "TextBlock", "weight": "Bolder", "text": title, "separator": True})
            body.append({"type": "FactSet", "facts": [{"title": value(x), "value": short(x["firma"], x["linea"], 200)}
                                                      for _, x in df.head(5).iterrows()]})

    section("Errores nuevos", r["new"], lambda x: f"x{x['veces']} · {x['hosts']} servidor(es)")
    section("Errores que subieron", r["spike"],
            lambda x: f"x{x['veces']} (" + ("casi nunca" if x["usual"] < 0.5 else f"normal ≈ {x['usual']:.0f}/h") + ")")
    section("Ya no ocurren (probablemente corregidos)", r["gone"], lambda x: f"antes ≈ {x['usual']:.0f}/h")
    if ok and not len(r["gone"]):
        body.append({"type": "TextBlock", "text": "Sin errores nuevos ni aumentos.", "wrap": True})
    card = {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "version": "1.4", "body": body,
            "actions": [{"type": "Action.OpenUrl", "title": "Open in Sumo Logic", "url": "https://service.sumologic.com/"}]}
    return {"type": "message", "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive", "content": card}]}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--deploys", required=True)
    ap.add_argument("--errors", required=True, nargs="+", help="error exports, or a folder with *_errors*.csv")
    ap.add_argument("--send-teams", action="store_true", help="post failed deploys to TEAMS_WEBHOOK_URL (.env)")
    ap.add_argument("--teams-all", action="store_true", help="with --send-teams: also post the OK deploys")
    a = ap.parse_args()

    errors = load_errors(a.errors)
    deploys = pd.read_csv(a.deploys, parse_dates=["time"])
    deploys = deploys[deploys["project"].isin(errors["project"].unique())]
    rng = errors.groupby("project")["t"].agg(["min", "max"])
    if len(deploys):
        cov = errors.attrs["coverage"]   # only deploys inside the exported time ranges (not in gaps between files)
        deploys = deploys[[any(a <= t <= b for a, b in cov[p]) for p, t in zip(deploys["project"], deploys["time"])]]
    for p, r in rng.iterrows():
        print(f"  {p:22s} errors {r['min']:%b %d %H:%M} -> {r['max']:%b %d %H:%M}")
    print(f"{len(deploys)} deploys within those ranges\n")

    out = Path(__file__).resolve().parents[2] / "reports"
    out.mkdir(exist_ok=True)
    cards, rows = [], []
    for _, d in deploys.sort_values("time").iterrows():
        r = check(d, errors)
        print(message(d, r) + "\n")
        if r["verdict"] == "fail" or (r["verdict"] == "ok" and a.teams_all):
            cards.append(teams_card(d, r))
        rows.append(dict(time=d["time"], project=d["project"], builds=d["builds"], verdict=r["verdict"],
                         new=len(r.get("new", [])), spike=len(r.get("spike", [])), gone=len(r.get("gone", []))))
    pd.DataFrame(rows).to_csv(out / "deploy_check.csv", index=False)
    (out / "deploy_check_teams.json").write_text(json.dumps(cards, ensure_ascii=False, indent=1, default=str))
    print(f"summary: {out / 'deploy_check.csv'} | Teams cards ({len(cards)}): {out / 'deploy_check_teams.json'}")
    if a.send_teams:
        load_env()
        for c in cards:
            print("Teams:", send_to_teams(c))


if __name__ == "__main__":
    main()

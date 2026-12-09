"""Post-deploy check: did a deploy introduce new errors or make existing ones much worse?

  python -m log_anomaly.deploy_check --deploys data/experiment/deploys_detected.csv \
      --errors data/experiment          # every *_errors*.csv in the folder (or list the files)

Inputs
  deploys: output of the deploy detection (time, project, apps, builds)
  errors:  exports of queries/ci_errors.sumo (PHP) and queries/app_errors.sumo (Python), 15-min slices:
           slice, project, signature, line, hits, hosts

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

from log_anomaly.extract import load_env, load_settings
from log_anomaly.incidents import describe, send_to_teams

SLICE = pd.Timedelta("15min")
AFTER = pd.Timedelta("60min")      # window judged after the deploy
HISTORY = pd.Timedelta("7D")       # what counts as "seen before"
MIN_HISTORY = pd.Timedelta("24h")  # less than this and "new" is unreliable (daily crons look new)
RARE = 0.2                         # seen less than once every 5 windows before: treated like a new error
NEW_MIN = 5                        # a new signature must occur this many times to fail the deploy
SPIKE_RATIO, SPIKE_MIN = 4.0, 30   # known signature: >= 4x its usual hourly count and +30 occurrences
# messages every deploy produces by itself (not caused by the new code): gunicorn stopping the old workers
IGNORE = [r"was sent SIGTERM"]
GONE_MIN = 20                      # usual hourly count for "stopped after the deploy" to be worth saying


OLD_COLUMNS = {"firma": "signature", "linea": "line", "veces": "hits"}   # exports made before the queries were translated


def merge(intervals):
    """Overlapping (start, end) ranges -> disjoint ones, so time covered by several files is counted once."""
    out = []
    for a, b in sorted(intervals):
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def export_range(f, first, last, days=None):
    """Time range an export was run for, which the CSV does not record. End = when the file was saved (exports
    use a relative range such as "Last 2 days"), start = end - monitor.export_days. Never shorter than the rows."""
    days = days if days is not None else load_settings()["monitor"].get("export_days", 2)
    # slices are in the Sumo account's time zone (-0500, New York), not necessarily this machine's
    end = pd.Timestamp(Path(f).stat().st_mtime, unit="s", tz="UTC").tz_convert("America/New_York").tz_localize(None).floor(SLICE)
    end = max(end, last + SLICE)
    return min(end - pd.Timedelta(days=days), first), end


def load_errors(paths, since=None, until=None):
    """Files, or folders: a folder means every *_errors*.csv in it (ci_errors.csv, app_errors_1.csv, ...).
    since/until: the time range the exports were run for. By default each file's range comes from export_range();
    the first/last rows alone are too short where errors are rare (dev: the first error can come hours later)."""
    files = [f for p in map(Path, paths) for f in (sorted(p.glob("*_errors*.csv")) if p.is_dir() else [p])]
    print("errors from: " + ", ".join(f.name for f in files))
    e = pd.concat([pd.read_csv(f, dtype={"line": str, "linea": str}).rename(columns=OLD_COLUMNS).assign(file=f.name)
                   for f in files], ignore_index=True)
    e["t"] = pd.to_datetime(e["slice"])
    # time covered by each export, per project: files can leave gaps between them (Nov 15-17 and Dec 1-3)
    span = e.groupby("file")["t"].agg(["min", "max"])
    rng, warnings = {}, []
    for f in files:
        if f.name not in span.index:
            continue
        lo, hi = span.loc[f.name, "min"], span.loc[f.name, "max"]
        if since or until:
            lo = min(lo, pd.Timestamp(since)) if since else lo
            hi = max(hi + SLICE, pd.Timestamp(until)) if until else hi + SLICE
        else:
            first = lo
            lo, hi = export_range(f, lo, hi)
            if first - lo > (hi - lo) * 0.75:
                # rows only in the last quarter of the assumed range: often the search ran for a shorter range,
                # and then every steady error looks new
                warnings.append(f"{f.name}: rows only from {first:%b %d %H:%M}. If the Sumo search covered less than "
                                f"{(hi - lo).days} days, errors that were already there will be flagged as new: "
                                f"export it again with \"Last {(hi - lo).days} days\".")
        rng[f.name] = (lo, hi)
        print(f"  {f.name}: covers {lo:%b %d %H:%M} -> {hi:%b %d %H:%M}")
    e.attrs["coverage"] = {p: [rng[f] for f in g["file"].unique()] for p, g in e.groupby("project")}
    e.attrs["range"] = (min(r[0] for r in rng.values()), max(r[1] for r in rng.values()))
    e.attrs["warnings"] = warnings
    for w in warnings:
        print("  WARNING " + w)
    e["line"] = e["line"].fillna("") if "line" in e else ""   # http_errors has no code line
    e["sig"] = e["signature"] + "|" + e["line"]
    attrs = dict(e.attrs)
    e = e[~e["signature"].str.contains("|".join(IGNORE), regex=True)].copy()
    e.attrs.update(attrs)
    return e


def check(deploy, errors, after_window=AFTER):
    p, t = deploy["project"], deploy["time"]
    e = errors[errors["project"] == p]
    start = t.floor(SLICE) + SLICE                  # first slice fully after the deploy
    hist = e[(e["t"] >= t - HISTORY) & (e["t"] < t.floor(SLICE))]
    after = e[(e["t"] >= start) & (e["t"] < start + after_window)]
    # only time actually covered by the exports counts (each project/query can have its own ranges and gaps)
    cov = merge(errors.attrs.get("coverage", {}).get(p) or [(e["t"].min(), e["t"].max() + SLICE)])
    hist_span = sum((max(pd.Timedelta(0), min(b, t.floor(SLICE)) - max(a, t - HISTORY)) for a, b in cov), pd.Timedelta(0))
    if not any(a <= start and start + after_window <= b for a, b in cov):
        return dict(verdict="skip", reason="the data does not cover the hour after the deploy")
    if hist_span < MIN_HISTORY:
        return dict(verdict="skip", reason="less than 24 h of history before the deploy")

    hours = hist_span / after_window
    usual = hist.groupby("sig")["hits"].sum() / hours          # average per window (per hour by default)
    # usual level at this time of day (yesterday's same hour), so daily jobs aren't "spikes"
    same_hour = hist[(hist["t"] >= start - pd.Timedelta("1D")) & (hist["t"] < start - pd.Timedelta("1D") + after_window)]
    usual = usual.combine(same_hour.groupby("sig")["hits"].sum(), max, fill_value=0)

    now = after.groupby("sig").agg(hits=("hits", "sum"), hosts=("hosts", "max"),
                                   signature=("signature", "first"), line=("line", "first"))
    now["usual"] = pd.Series(now.index.map(usual), index=now.index, dtype=float).fillna(0)
    new = now[(now["usual"] < RARE) & (now["hits"] >= NEW_MIN)].sort_values("hits", ascending=False)
    scale = after_window / AFTER                     # SPIKE_MIN / GONE_MIN are per hour
    spike = now[(now["usual"] >= RARE) & (now["hits"] >= SPIKE_RATIO * now["usual"])
                & (now["hits"] - now["usual"] >= SPIKE_MIN * scale)].sort_values("hits", ascending=False)
    gone_sigs = usual[(usual >= GONE_MIN * scale) & ~usual.index.isin(now.index)]
    gone = hist[hist["sig"].isin(gone_sigs.index)].groupby("sig").agg(signature=("signature", "first"), line=("line", "first"))
    gone["usual"] = gone_sigs

    verdict = "fail" if len(new) or len(spike) else "ok"
    return dict(verdict=verdict, new=new, spike=spike, gone=gone, window=after_window,
                total_after=int(after["hits"].sum()), total_usual=float(usual.sum()))


def short(signature, line, n=150):
    s = signature.replace("Severity: ", "")
    # cron results are logged as JSON: show "cron <name>: <message>" instead of the whole object
    m = re.search(r'"MESSAGE":"((?:[^"\\]|\\.)*)"', s)
    if m:
        cron = re.search(r'"CRONNAME":"([^"]*)"', s)
        s = (f"cron {cron.group(1)}: " if cron else "") + m.group(1).replace("\\/", "/").replace("\\n", " ")
    s = s if len(s) <= n else s[:n] + "…"
    return f"{s} (line {line})" if line else s


def per(r):
    m = int(r["window"] / pd.Timedelta("1min"))
    return ("the next hour", "/h") if m == 60 else (f"the next {m} min", f"/{m} min")


def message(d, r):
    what = d["builds"] if str(d["builds"]).startswith(("errors outside", "manual check")) else f"deploy {d['builds']}"
    head = f"{d['project']} · {what} · {d['time']:%a %b %d %H:%M}"
    if r["verdict"] == "skip":
        return f"⏭️ {head}\n   not enough data: {r['reason']}"
    icon = "❌" if r["verdict"] == "fail" else "✅"
    when, unit = per(r)
    lines = [f"{icon} {head}",
             f"   errors in {when}: {r['total_after']:,} (normal ≈ {r['total_usual']:,.0f}{unit})"]
    for _, x in r["new"].head(5).iterrows():
        seen = " (almost never before)" if x["usual"] > 0 else ""
        lines.append(f"   NEW    x{x['hits']:<5} on {x['hosts']} host(s){seen}: {short(x['signature'], x['line'])}")
    for _, x in r["spike"].head(5).iterrows():
        u = "almost never" if x["usual"] < 0.5 else f"normal ≈ {x['usual']:.0f}{unit}"
        lines.append(f"   UP     x{x['hits']:<5} ({u}): {short(x['signature'], x['line'])}")
    for _, x in r.get("traffic", pd.DataFrame()).head(5).iterrows():
        lines.append(f"   TRAFFIC {x['group']} ({x['source']}): {describe(x)}")
    for _, x in r["gone"].head(3).iterrows():
        lines.append(f"   GONE   (before ≈ {x['usual']:.0f}{unit}): {short(x['signature'], x['line'], 100)}")
    if r["verdict"] == "ok" and not len(r["gone"]):
        lines.append("   no new or increased errors")
    return "\n".join(lines)


def teams_card(d, r) -> dict:
    """Adaptive Card for one deploy (Teams Workflows webhook), with the same evidence as message()."""
    ok = r["verdict"] == "ok"
    when, unit = per(r)
    body = [{"type": "TextBlock", "size": "Large", "weight": "Bolder", "wrap": True,
             "text": f"{'✅' if ok else '❌'} {d['project']} · deploy {d['builds']}"},
            {"type": "TextBlock", "isSubtle": True, "spacing": "None", "wrap": True,
             "text": f"{d['time']:%a %b %d %H:%M} · errors in {when}: {r['total_after']:,} "
                     f"(normal ≈ {r['total_usual']:,.0f}{unit})"}]

    def section(title, df, value):
        if len(df):
            body.append({"type": "TextBlock", "weight": "Bolder", "text": title, "separator": True})
            body.append({"type": "FactSet", "facts": [{"title": value(x), "value": short(x["signature"], x["line"], 200)}
                                                      for _, x in df.head(5).iterrows()]})

    section("New errors", r["new"], lambda x: f"x{x['hits']} · {x['hosts']} host(s)")
    section("Increased errors", r["spike"],
            lambda x: f"x{x['hits']} (" + ("almost never" if x["usual"] < 0.5 else f"normal ≈ {x['usual']:.0f}{unit}") + ")")
    traffic = r.get("traffic", pd.DataFrame())
    if len(traffic):
        body.append({"type": "TextBlock", "weight": "Bolder", "text": "Abnormal traffic", "separator": True})
        body.append({"type": "FactSet", "facts": [{"title": f"{x['group']} ({x['source']})", "value": describe(x)}
                                                  for _, x in traffic.head(5).iterrows()]})
    section("Gone (probably fixed)", r["gone"], lambda x: f"before ≈ {x['usual']:.0f}{unit}")
    if ok and not len(r["gone"]):
        body.append({"type": "TextBlock", "text": "No new or increased errors.", "wrap": True})
    card = {"type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "version": "1.4", "body": body,
            "actions": [{"type": "Action.OpenUrl", "title": "Open in Sumo Logic", "url": "https://service.sumologic.com/"}]}
    return {"type": "message", "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive", "content": card}]}


SCAN_COOLDOWN = pd.Timedelta("2h")   # the same error is reported once, not in every following window


def find(errors, projects=None, window=SLICE, start=None):
    """Check every 15-min slice that has errors as if a deploy had just happened; return the first time an error
    is new (or rare before) or jumps: [(project, time, result)]. For errors outside deploys, and to find when
    something started."""
    out = []
    for p, e in errors.groupby("project"):
        if projects and p not in projects:
            continue
        last = {}                                     # signature -> last time reported
        for t in sorted(e["t"].unique()):
            if start is not None and t < start:       # live runs only look at the newest slices
                continue
            r = check({"project": p, "time": t - pd.Timedelta("1min")}, errors, window)
            if r["verdict"] != "fail":
                continue
            fresh = lambda df: df.loc[[not (s in last and t - last[s] < SCAN_COOLDOWN) for s in df.index]]
            r["new"], r["spike"], r["gone"] = fresh(r["new"]), fresh(r["spike"]), r["gone"].iloc[0:0]
            if not (len(r["new"]) or len(r["spike"])):
                continue
            for s in list(r["new"].index) + list(r["spike"].index):
                last[s] = t
            out.append((p, t, r))
    return out


def scan(errors, projects=None, window=SLICE):
    found = find(errors, projects, window)
    for p, t, r in found:
        print(message({"project": p, "time": t, "builds": "errors outside a deploy"}, r) + "\n")
    print(f"{len(found)} moment(s) with new or increased errors")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--deploys", help="output of log_anomaly.deploys")
    ap.add_argument("--at", help='check this moment instead of detected deploys, e.g. "2026-12-09 07:40" (needs --project)')
    ap.add_argument("--scan", action="store_true",
                    help="no deploy needed: check every 15-min slice and report when new or increased errors appear")
    ap.add_argument("--project", action="append", help="with --at (required) or --scan: project(s) to check")
    ap.add_argument("--window", type=int, help="minutes after the deploy to judge (default 60; 15 with --scan)")
    ap.add_argument("--since", help='start of the range the exports were run for (default: file save time - monitor.export_days)')
    ap.add_argument("--until", help="end of that range (default: when the file was saved)")
    ap.add_argument("--errors", required=True, nargs="+", help="error exports, or a folder with *_errors*.csv")
    ap.add_argument("--send-teams", action="store_true", help="post failed deploys to TEAMS_WEBHOOK_URL (.env)")
    ap.add_argument("--teams-all", action="store_true", help="with --send-teams: also post the OK deploys")
    a = ap.parse_args()
    if sum(map(bool, (a.deploys, a.at, a.scan))) != 1 or (a.at and not a.project):
        ap.error("give one of --deploys, --at (with --project) or --scan")
    window = pd.Timedelta(minutes=a.window or (15 if a.scan else 60))

    errors = load_errors(a.errors, a.since, a.until)
    if a.scan:
        return scan(errors, a.project, window)
    if a.at:
        deploys = pd.DataFrame({"project": a.project, "time": pd.Timestamp(a.at), "builds": "manual check"})
    else:
        deploys = pd.read_csv(a.deploys, parse_dates=["time"])
    deploys = deploys[deploys["project"].isin(errors["project"].unique())]
    rng = errors.groupby("project")["t"].agg(["min", "max"])
    if len(deploys):
        cov = errors.attrs["coverage"]   # only deploys inside the exported time ranges (not in gaps between files)
        deploys = deploys[[any(lo <= t <= hi for lo, hi in cov[p]) for p, t in zip(deploys["project"], deploys["time"])]]
    for p, r in rng.iterrows():
        print(f"  {p:22s} errors {r['min']:%b %d %H:%M} -> {r['max']:%b %d %H:%M}")
    print(f"{len(deploys)} deploys within those ranges\n")

    out = Path(__file__).resolve().parents[2] / "reports"
    out.mkdir(exist_ok=True)
    cards, rows = [], []
    for _, d in deploys.sort_values("time").iterrows():
        r = check(d, errors, window)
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

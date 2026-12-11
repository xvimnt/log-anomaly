"""Monitor: everything the team checks by hand after a deploy, every 15 minutes, for one environment.

  1. detect deploys (new build in code paths, new host group, all workers restarted)       -> deploys.py
  2. check each deploy: errors in the hour after vs. the previous 7 days, plus traffic      -> deploy_check.py
  3. new errors outside deploys (scan of every 15-min slice)                               -> deploy_check.find
  4. traffic anomalies (5xx/4xx rate, volume) with the trained model, prod only            -> model.py
  5. Teams messages for what is new since the last run (the web page, frontend/, shows the same as a report)

From files (manual UI exports of the queries; names as in config/settings.yaml monitor.queries):
  python -m log_anomaly.monitor --data data/experiment --env prod
  (the range each export covers is taken from when the file was saved and monitor.export_days; --since/--until
  override it)

Live, every 15 minutes (needs SUMO_ACCESS_ID / SUMO_ACCESS_KEY; downloads what is missing into data/live/<env>/,
keeps history_days of history, and only sends to Teams what was not sent before):
  python -m log_anomaly.monitor --fetch --env prod --send-teams
"""
import argparse
import json
import os
import sys
from pathlib import Path

import pandas as pd

from log_anomaly import deploy_check as dc
from log_anomaly import payload, report
from log_anomaly.data import load_all
from log_anomaly.deploys import detect
from log_anomaly.extract import ROOT, load_env, load_query, load_settings
from log_anomaly.incidents import build_incidents, send_to_teams, teams_card, to_alerts
from log_anomaly.model import AnomalyModel
from log_anomaly.query import env_prefix

LOCAL_TZ = "America/New_York"
SLICE = pd.Timedelta("15min")


def _files(folder, pattern):
    return sorted(p for p in Path(folder).glob(pattern) if p.stat().st_size > 0)


def _read(paths):
    return pd.concat([pd.read_csv(p) for p in paths], ignore_index=True) if paths else None


# --- live download ---------------------------------------------------------------------------------------------

MINUTE_QUERIES = ("ci_errors", "app_errors", "http_errors")   # also fetched per minute for the live chart


def sumo_client(poll_seconds=None):
    from log_anomaly.sumo import SumoClient
    load_env()
    if not os.environ.get("SUMO_ACCESS_ID") or not os.environ.get("SUMO_ACCESS_KEY"):
        sys.exit("Missing SUMO_ACCESS_ID / SUMO_ACCESS_KEY (environment variables or .env)")
    s = load_settings()["sumo"]
    return SumoClient(os.environ.get("SUMO_API_ENDPOINT") or s["api_endpoint"], os.environ["SUMO_ACCESS_ID"],
                      os.environ["SUMO_ACCESS_KEY"], poll_seconds or s["poll_seconds"], s["job_timeout_minutes"])


def _write(df, path):
    """Write a CSV atomically (another process may be reading the folder); empty = checked, nothing found."""
    tmp = path.with_name(path.name + ".tmp")
    if len(df):
        df.to_csv(tmp, index=False)
    else:
        tmp.write_text("")
    tmp.replace(path)


def _to_slices(df, start):
    """Per-minute error rows -> the 15-min rows the analysis reads, from start on. hosts is the max of the minutes
    (count_distinct cannot be added up; a lower bound of the real value)."""
    df = df[df["_timeslice"] >= start].copy()
    if not len(df):
        return df
    df["hits"] = pd.to_numeric(df["hits"])
    df["hosts"] = pd.to_numeric(df["hosts"])
    df["_timeslice"] = df["_timeslice"].dt.floor("15min")
    keys = [c for c in df.columns if c not in ("hits", "hosts", "slice")]
    df = df.fillna({k: "" for k in keys}).groupby(keys, as_index=False).agg(hits=("hits", "sum"), hosts=("hosts", "max"))
    df["slice"] = df["_timeslice"].dt.tz_convert(LOCAL_TZ).dt.strftime("%Y-%m-%d %H:%M")
    return df


def fetch(env, folder, cfg, client=None, recent=None, minute_minutes=0):
    """Download what is new for each query (first run: history_days) into <query>_<start>.csv files, plus the slices
    that are still changing into <query>_recent.csv:
      settled  15-min slices that ended at least 15 min ago are downloaded once (logs reach Sumo a few minutes late,
               so the slice that just ended is downloaded again as part of the recent file)
      recent   from there to now, including the slice in progress, so a report of the last 15 minutes sees errors
               that happened a minute ago (its counts grow on the next runs)
    recent: names of the queries whose recent file is refreshed (None = all). The others keep theirs unless new
            settled slices were downloaded for them (then the old recent file would overlap and is refreshed too).
    minute_minutes: > 0 = the error queries run per minute over that many minutes for the live chart
            (minute/<query>.csv); their recent file is built from the same rows, so it costs no extra search.
    Returns (since, until, previous run's end) as local times; until is the end of the slice in progress."""
    client = client or sumo_client()
    folder.mkdir(parents=True, exist_ok=True)
    state_f = folder / "state.json"
    state = json.loads(state_f.read_text()) if state_f.exists() else {}
    previous = state.get("scanned_until")   # slices from here on were not complete in the previous run
    now = pd.Timestamp.now(tz="UTC").floor("1min")
    settled = now.floor("15min") - pd.Timedelta("15min")
    first = settled - pd.Timedelta(days=cfg["history_days"])

    def get(text, a, b, local=True):
        df = client.run_aggregate(text, a.to_pydatetime(), b.to_pydatetime(), "UTC")
        if local:
            df = _local_slices(df)
        return df

    for name, q in cfg["queries"].items():
        text = load_query(q["file"], env_prefix(env))
        cur = max(pd.Timestamp(state[name]) if name in state else first, first)
        stem = q["pattern"].replace("*.csv", "")
        downloaded = cur < settled
        while cur < settled:
            nxt = min(cur + pd.Timedelta("1D"), settled)     # first run: one day per search job
            df = get(text, cur, nxt)
            if len(df):
                _write(df, folder / f"{stem}_{cur:%Y%m%d%H%M}.csv")
            print(f"  {name} {cur:%m-%d %H:%M} -> {nxt:%m-%d %H:%M} UTC: {len(df)} rows")
            cur = nxt
            state[name] = str(cur)
            state_f.write_text(json.dumps(state, indent=1))
        recent_f = folder / f"{stem}_recent.csv"
        if name == "http_counts":   # the traffic model needs complete 5-min slices: a slice in progress looks like a drop
            recent_f.unlink(missing_ok=True)
        elif minute_minutes and name in MINUTE_QUERIES:
            lo = min(cur, (now - pd.Timedelta(minutes=minute_minutes)).floor("15min"))
            df = get(text.replace("timeslice 15m", "timeslice 1m"), lo, now, local=False)
            (folder / "minute").mkdir(exist_ok=True)
            _write(df, folder / "minute" / f"{name}.csv")
            df = _local_slices(_to_slices(df, cur)) if len(df) else df
            _write(df, recent_f)
            print(f"  {name} {lo:%H:%M} -> {now:%H:%M} UTC (per minute): {len(df)} rows from {cur:%H:%M}")
        elif recent is None or name in recent or downloaded or not recent_f.exists():
            df = get(text, cur, now)
            _write(df, recent_f)
            print(f"  {name} {cur:%m-%d %H:%M} -> {now:%m-%d %H:%M} UTC (recent): {len(df)} rows")
        for f in folder.glob(f"{stem}_2*.csv"):          # drop what is older than the history kept
            if pd.Timestamp(f.stem.rsplit("_", 1)[1], tz="UTC") < first - pd.Timedelta("1D"):
                f.unlink()
    local = lambda t: str(t.tz_convert(LOCAL_TZ).tz_localize(None))
    state["since"] = local(first)
    state["until"] = local(now.ceil("15min") if now != now.floor("15min") else now)
    state["scanned_until"] = local(now.floor("15min"))   # the slice in progress is scanned again next time
    state["fetched_at"] = local(now)
    state_f.write_text(json.dumps(state, indent=1))
    return state["since"], state["until"], previous


def coverage(folder):
    """(since, until) local naive times the live folder holds complete data for, or None."""
    f = Path(folder) / "state.json"
    if not f.exists():
        return None
    st = json.loads(f.read_text())
    if "since" not in st or "fetched_at" not in st:
        return None
    return pd.Timestamp(st["since"]), pd.Timestamp(st["fetched_at"])


def fetch_range(env, folder, start, end, cfg, client=None):
    """Download every monitor query for [start, end) (local naive times) into folder, one search per query and
    whole UTC day: <query>_<YYYYMMDD>.csv. Complete days are kept and reused by later reports; today is saved as
    <query>_<YYYYMMDD>_partial.csv and downloaded again each time (whole days only, so files never overlap)."""
    client = client or sumo_client()
    folder.mkdir(parents=True, exist_ok=True)
    now = pd.Timestamp.now(tz="UTC").floor("1min")
    a = pd.Timestamp(start).tz_localize(LOCAL_TZ).tz_convert("UTC").floor("1D")
    b = min(pd.Timestamp(end).tz_localize(LOCAL_TZ).tz_convert("UTC"), now)
    days = list(pd.date_range(a, b, freq="1D", inclusive="left")) or [a]
    total, n = len(days) * len(cfg["queries"]), 0
    for name, q in cfg["queries"].items():
        text = load_query(q["file"], env_prefix(env))
        stem = q["pattern"].replace("*.csv", "")
        for day in days:
            n += 1
            full, partial = folder / f"{stem}_{day:%Y%m%d}.csv", folder / f"{stem}_{day:%Y%m%d}_partial.csv"
            stop = min(day + pd.Timedelta("1D"), now)
            done = full.exists()
            if not done:
                df = _local_slices(client.run_aggregate(text, day.to_pydatetime(), stop.to_pydatetime(), "UTC"))
                if stop == day + pd.Timedelta("1D"):
                    _write(df, full)
                    partial.unlink(missing_ok=True)
                else:
                    _write(df, partial)
            print(f"  [{n}/{total}] {name} {day:%b %d} UTC" + (" (already downloaded)" if done else ""))


def _local_slices(df):
    """API rows -> same _timeslice format as the UI exports, so files from both sources are read the same way."""
    if len(df) and "_timeslice" in df and pd.api.types.is_datetime64_any_dtype(df["_timeslice"]):
        df = df.copy()
        df["_timeslice"] = df["_timeslice"].dt.tz_convert(LOCAL_TZ).dt.strftime("%m/%d/%Y %H:%M:%S.000 %z")
    return df


def minute_errors(folder):
    """Errors per minute and project from the live per-minute files -> DataFrame t (local, naive), project, hits."""
    parts = []
    for name in MINUTE_QUERIES:
        f = Path(folder) / "minute" / f"{name}.csv"
        if f.exists() and f.stat().st_size > 1:
            d = pd.read_csv(f)
            if len(d):
                parts.append(d[["_timeslice", "project", "hits"]])
    if not parts:
        return pd.DataFrame(columns=["t", "project", "hits"])
    d = pd.concat(parts, ignore_index=True)
    d["t"] = pd.to_datetime(d["_timeslice"], utc=True).dt.tz_convert(LOCAL_TZ).dt.tz_localize(None)
    return d.groupby(["t", "project"], as_index=False)["hits"].sum()


# --- analysis --------------------------------------------------------------------------------------------------

def traffic(paths, model_path, drop_last):
    """Score http_counts with the trained model -> (scored rows, incidents, alerts)."""
    df = pd.concat([load_all(http_counts=str(p)) for p in paths], ignore_index=True)
    df = df.drop_duplicates(["series", "host", "t"], keep="last")
    if drop_last:   # a UI export taken mid-slice has an incomplete last 5-min slice
        df = df[df["t"] < df["t"].max()]
    model = AnomalyModel.load(model_path)
    scored = model.score(df)
    inc = build_incidents(scored)
    return scored, inc, (to_alerts(inc) if len(inc) else inc), model


def _complete(r, window):
    """A result usable by the message/report even if errors were not checked (traffic-only evidence)."""
    for k in ("new", "spike", "gone"):
        r.setdefault(k, pd.DataFrame(columns=["hits", "hosts", "signature", "line", "usual"]))
    r.setdefault("total_after", 0)
    r.setdefault("total_usual", 0.0)
    r.setdefault("window", window)
    return r


def check_deploys(deploys, errors, inc):
    out = []
    cov = errors.attrs["coverage"] if errors is not None else {}
    for _, d in deploys.sort_values("time").iterrows():
        p, t = d["project"], d["time"]
        window = dc.AFTER
        if p in cov:
            # deploys of the last hour are checked with the data there is (at least one 15-min slice)
            end = max(b for _, b in cov[p] if b >= t) if any(b >= t for _, b in cov[p]) else t
            window = min(dc.AFTER, (end - (t.floor(SLICE) + SLICE)).floor(SLICE))
            r = (dc.check(d, errors, window) if window >= SLICE
                 else dict(verdict="pending", reason="deploy in progress: less than 15 min of data"))
        else:
            r = dict(verdict="skip", reason="no error logs for this project")
        if inc is not None and len(inc):
            t0 = pd.Timestamp(t).tz_localize(LOCAL_TZ)
            tr = inc[(inc["project"] == p) & (inc["end"] > t0) & (inc["start"] < t0 + max(window, SLICE))]
            if len(tr):
                r = _complete(r, max(window, SLICE))
                r["traffic"], r["verdict"] = tr, "fail"
                r.pop("reason", None)
        out.append((d, r))
    return out


def run(folder, env, since=None, until=None, send=False, live=False, scan_from=None, lookback=None, as_data=False):
    """Report what happened in a window at the end of the data; everything before it is only the baseline.
    lookback: hours (0.25 = the last complete 15-min slice, 1 = the last hour, ...), counted back from the end of the
    data, not from now (the newest slice is only complete at the end of its 15 minutes).
    scan_from: start of the window when no lookback is given (live: the end of the previous run)."""
    cfg = load_settings()["monitor"]
    q = cfg["queries"]
    files = {k: _files(folder, v["pattern"]) for k, v in q.items()}
    print(f"{env} · {folder}: " + ", ".join(f"{k} {len(v)}" for k, v in files.items()))

    deploys = detect(_read(files["deploy_builds"]), _read(files["host_starts"]), _read(files["app_restarts"]))
    err_files = files["ci_errors"] + files["app_errors"] + files.get("http_errors", [])
    errors = dc.load_errors(err_files, since, until) if err_files else None

    scored = inc = None
    alerts = pd.DataFrame()
    notes = list(errors.attrs.get("warnings", [])) if errors is not None else []
    if env in cfg["traffic_envs"] and files["http_counts"]:
        scored, inc, alerts, model = traffic(files["http_counts"], ROOT / cfg["traffic_model"], drop_last=not live)
        traffic_note = f"model trained {model.trained_on[0][:10]} → {model.trained_on[1][:10]}"
    elif env not in cfg["traffic_envs"]:
        traffic_note = f"not used in {env}: the model learned production traffic"
    else:
        traffic_note = "no http_counts export"

    # period = what the inputs cover
    times = (list(errors.attrs["range"]) if errors is not None else []) + \
            ([report._local(scored["t"].min()), report._local(scored["t"].max())] if scored is not None and len(scored) else [])
    start = pd.Timestamp(since) if since else min(times) if times else None
    end = pd.Timestamp(until) if until else max(times) if times else None
    if start is None:
        sys.exit("no error or traffic data found")
    # live: the last slice is still in progress, so the window also takes the slice before it
    # (at 12:01 "the last 15 minutes" = 11:45-12:01, not just the minute of the 12:00 slice)
    span = pd.Timedelta(hours=lookback) + (SLICE if live else pd.Timedelta(0)) if lookback else None
    window = (end - span).floor(SLICE) if lookback else (pd.Timestamp(scan_from) if scan_from else None)
    if window is not None:
        window = max(window, start)
    # deploys in the window, plus those whose check hour still reaches into it (verdict may have changed)
    first_deploy = window - dc.AFTER if window is not None else start
    deploys = deploys[(deploys["time"] >= max(start, first_deploy)) & (deploys["time"] <= end)] if len(deploys) else deploys
    checked = check_deploys(deploys, errors, inc)

    # new errors outside deploys: drop what a deploy check already explains (deploy in the hour before)
    # live: only slices after the previous run are new (earlier ones were reported then)
    findings = dc.find(errors, start=window) if errors is not None else []
    near = lambda p, t: any(d["project"] == p and pd.Timedelta(0) <= t - d["time"] <= dc.AFTER + SLICE for d, _ in checked)
    findings = [f for f in findings if not near(f[0], f[1]) and f[1] < end]
    # traffic alerts that are not part of a deploy check
    if len(alerts):
        in_deploy = lambda a: any(d["project"] == a["project"] and
                                  pd.Timestamp(d["time"]).tz_localize(LOCAL_TZ) <= a["start"] <= pd.Timestamp(d["time"]).tz_localize(LOCAL_TZ) + dc.AFTER
                                  for d, _ in checked)
        alerts = alerts[[not in_deploy(a) for _, a in alerts.iterrows()]]
        if window is not None and len(alerts):
            alerts = alerts[alerts["end"] >= pd.Timestamp(window).tz_localize(LOCAL_TZ)]
        if len(alerts):
            alerts = alerts[alerts["start"] < pd.Timestamp(end).tz_localize(LOCAL_TZ)]

    n_fail = sum(r["verdict"] == "fail" for _, r in checked)
    shown = window if window is not None else start
    print(f"{shown:%b %d %H:%M} -> {end:%b %d %H:%M}: {len(checked)} deploys ({n_fail} with problems), "
          f"{len(findings)} moments with new errors outside deploys, {len(alerts)} traffic alerts")
    for d, r in checked:
        if r["verdict"] == "fail":
            print("\n" + dc.message(d, r))
    for p, t, r in findings:
        print("\n" + dc.message({"project": p, "time": t, "builds": "errors outside a deploy"}, r))

    result = None
    if as_data:
        if not any(r["verdict"] in ("ok", "fail") for _, r in checked) and len(checked):
            notes.append("No deploy had enough error data around it (24 h before and 15 min after).")
        if errors is None:
            notes.append("No error exports (app_errors / ci_errors / http_errors).")
        per = (f"{shown:%b %d %H:%M} – {end:%H:%M}" if shown.date() == end.date() else f"{shown:%b %d %H:%M} – {end:%b %d %H:%M}")
        meta = dict(env=env, start=shown, end=end, period=per,
                    source=(f"Compared with the history since {start:%b %d %H:%M}. " if window is not None else "") + "Inputs: " + ", ".join(sorted({f.name for v in files.values() for f in v})[:12])
                           + (" …" if sum(map(len, files.values())) > 12 else ""),
                    traffic_note=traffic_note, notes=notes)
        parts = dict(meta=meta, deploys=checked, findings=findings, traffic_alerts=alerts,
                     scored=scored, errors=errors, errors_short=dc.short)
        result = payload.build(**parts)

    if send:
        sent_f = Path(folder) / "sent.json"            # only what was not sent in a previous run
        sent = set(json.loads(sent_f.read_text())) if sent_f.exists() else set()
        cards = []
        for d, r in checked:
            key = f"deploy|{d['project']}|{d['time']}"
            if r["verdict"] == "fail" and key not in sent:
                cards.append((key, dc.teams_card(d, r)))
        for p, t, r in findings:
            key = f"scan|{p}|{t}"
            if key not in sent:
                cards.append((key, dc.teams_card({"project": p, "time": t, "builds": "errors outside a deploy"}, r)))
        new_alerts = alerts[[f"traffic|{a['series']}|{a['start']}" not in sent for _, a in alerts.iterrows()]] if len(alerts) else alerts
        if len(new_alerts):
            cards.append(([f"traffic|{a['series']}|{a['start']}" for _, a in new_alerts.iterrows()], teams_card(new_alerts)))
        load_env()
        for key, card in cards:
            print("Teams:", send_to_teams(card))
            sent.update(key if isinstance(key, list) else [key])
        sent_f.write_text(json.dumps(sorted(sent)))
    return result


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", default="prod", help="prod (default), qa, dev")
    ap.add_argument("--data", help="folder with the exports (manual mode)")
    ap.add_argument("--fetch", action="store_true", help="download the latest data from the Sumo API into data/live/<env>/")
    ap.add_argument("--since", help="start of the range the exports cover (manual mode)")
    ap.add_argument("--until", help="end of that range (manual mode)")
    ap.add_argument("--send-teams", action="store_true", help="post what is new to TEAMS_WEBHOOK_URL (.env)")
    ap.add_argument("--lookback", type=float,
                    help="report the last N hours of data: 0.25 = last 15 min, 1 = last hour, 24 = last day "
                         "(default: since the previous --fetch run; the whole period in manual mode)")
    a = ap.parse_args()
    if bool(a.data) == bool(a.fetch):
        ap.error("give --data FOLDER or --fetch")
    cfg = load_settings()["monitor"]
    if a.env not in cfg["environments"]:
        ap.error(f"unknown env {a.env}; add it to config/settings.yaml monitor.environments")
    folder = Path(a.data) if a.data else ROOT / "data" / "live" / a.env
    since, until, scan_from = a.since, a.until, None
    if a.fetch:
        since, until, scan_from = fetch(a.env, folder, cfg)
    run(folder, a.env, since, until, a.send_teams, live=a.fetch, scan_from=scan_from, lookback=a.lookback)


if __name__ == "__main__":
    main()

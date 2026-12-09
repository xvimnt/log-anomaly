"""Detect deploys from the logs. Three signals, one per way projects are deployed:

  builds    queries/deploy_builds.sumo  a new build id in code paths replaces the previous one on the same hosts
                                        (integration-api live-1337 -> live-1338, portal build-portal-703 -> 704)
  hosts     queries/host_starts.sumo    a new group of hosts with a higher build number in its name starts working
                                        (blue/green: ALERTMESSAGE-API-Build197-* -> Build198-*)
  restarts  queries/app_restarts.sumo   all hosts of a project restart all their workers within minutes
                                        (mmint, which has no build id anywhere)

  python -m log_anomaly.deploys --builds data/experiment/deploy_builds.csv \
      [--hosts data/experiment/host_starts.csv] [--restarts data/experiment/app_restarts.csv]

Writes data/experiment/deploys_detected.csv: time, project, apps, builds, signal.
"""
import argparse
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
MIN_LINES = 200                    # build ids seen in fewer lines are paths of other apps, not this app's code
BASELINE = pd.Timedelta("2h")      # what is already running when the export starts is the baseline, not a deploy
REPLACE_BEFORE, REPLACE_AFTER = pd.Timedelta("2h"), pd.Timedelta("30min")  # new build vs. last sighting of the old one
SAME_DEPLOY = pd.Timedelta("90min")      # signals of the same release (per app, per signal) arrive within this
RESTART_WINDOW = pd.Timedelta("10min")   # short: a deploy and its revert 15 min later are two events
RESTART_SHARE = 0.75               # (almost) all hosts of the project restart together ...
RESTART_WORKERS = 0.5              # ... and at least half of their workers on average: a deploy restarts every worker
                                   # (~9 per mmint prod host); a worker recycled on its own (out of memory, daily 07:00)
                                   # is 1-2 starts. Workers per host = the most starts one host logged in a 5-min slice,
                                   # so it also works in dev with fewer workers.
RESTART_MIN = 2                    # never less than this per host


def app_of(host: pd.Series) -> pd.Series:
    return host.str.replace(r"(-Build\d+)?[-_]?\d+$", "", regex=True)


def from_builds(builds: pd.DataFrame) -> pd.DataFrame:
    d = builds.copy()
    d.columns = [c.lower() for c in d.columns]
    d["first_seen"] = pd.to_datetime(d["first_seen"])
    # host-name build ids are handled by from_hosts (their first_seen here is not the real start time)
    d = d[~d.apply(lambda r: f"-{r['build']}-".lower() in f"{r['_sourcehost']}-".lower(), axis=1)]
    t0 = d["first_seen"].min()
    d["family"] = d["build"].str.replace(r"\d+$", "", regex=True)
    d["num"] = d["build"].str.extract(r"(\d+)$")[0].astype(int)
    d["app"] = app_of(d["_sourcehost"])
    d["last_seen"] = pd.to_datetime(d["last_seen"])
    b = (d.groupby(["project", "app", "family", "build"])
           .agg(time=("first_seen", "min"), last=("last_seen", "max"), lines=("lines", "sum")).reset_index())
    b = b[b["lines"] >= MIN_LINES]
    # A deploy = a build that REPLACES the previous one: it appears when the previous one stops being seen
    # (live-1337 last seen 10:17 -> live-1338 first seen 10:17). Paths of old builds left on the hosts
    # (portal: build-portal-352/377/424 on 30 hosts for weeks) appear without replacing anything.
    out = []
    for _, g in b.groupby(["project", "app", "family"]):
        for _, a in g.iterrows():
            cand = g[(g["time"] > a["time"]) & (g["time"] >= a["last"] - REPLACE_BEFORE)
                     & (g["time"] <= a["last"] + REPLACE_AFTER)]
            if len(cand):
                out.append(cand.loc[(cand["time"] - a["last"]).abs().idxmin()])
    ev = pd.DataFrame(out, columns=b.columns).drop_duplicates("build")
    return ev[ev["time"] > t0 + BASELINE][["project", "app", "build", "time"]].assign(signal="build")


def from_hosts(hosts: pd.DataFrame) -> pd.DataFrame:
    h = hosts.copy()
    h.columns = [c.lower() for c in h.columns]
    h["first_active"] = pd.to_datetime(h["first_active"])
    t0 = h["first_active"].min()
    h["build"] = h["_sourcehost"].str.extract(r"(?i)-(Build\d+)")[0]
    h["num"] = h["build"].str.extract(r"(\d+)$")[0].astype(float)
    h["app"] = app_of(h["_sourcehost"])
    g = h.dropna(subset=["build"]).groupby(["project", "app", "build", "num"])["first_active"].min().reset_index()
    g = g.sort_values(["project", "app", "num"])
    g["prev"] = g.groupby(["project", "app"])["build"].shift()
    g = g[g["prev"].notna() & (g["first_active"] > t0 + BASELINE)]
    return g.rename(columns={"first_active": "time"})[["project", "app", "build", "time"]].assign(signal="hosts")


def from_restarts(restarts: pd.DataFrame) -> pd.DataFrame:
    r = restarts.copy()
    r.columns = [c.lower() for c in r.columns]
    r["t"] = pd.to_datetime(r["slice"])
    t0 = r["t"].min()
    n_hosts = r.groupby("project")["_sourcehost"].nunique()
    workers = r.groupby(["project", "_sourcehost", "t"])["starts"].sum().groupby("project").max()
    out = []
    for p, g in r.sort_values("t").groupby("project"):
        wave = (g["t"].diff() > RESTART_WINDOW).cumsum()   # restarts close together = one wave
        for _, w in g.groupby(wave):
            hosts = w["_sourcehost"].nunique()
            per_host = max(RESTART_MIN, RESTART_WORKERS * workers[p])
            if (hosts >= max(1, RESTART_SHARE * n_hosts[p]) and w["starts"].sum() >= per_host * hosts
                    and w["t"].min() > t0 + BASELINE):
                out.append(dict(project=p, app=", ".join(sorted(set(app_of(w["_sourcehost"])))),
                                build=f"restart ({hosts}/{n_hosts[p]} hosts, {w['starts'].sum()} workers)",
                                time=w["t"].min(), signal="restart"))
    return pd.DataFrame(out, columns=["project", "app", "build", "time", "signal"])


def combine(events: pd.DataFrame) -> pd.DataFrame:
    """The same release shows up per app and per signal (build path, new hosts) within minutes: one deploy per
    project. Two events of the same app and signal are always two deploys (e.g. a deploy and its revert 15 min later)."""
    ev = events.sort_values(["project", "time"]).reset_index(drop=True)
    kind = ev["app"] + "|" + ev["signal"] + "|" + ev["build"].str.replace(r"[\d ].*$", "", regex=True)
    ids, n, cur = [], 0, None
    for i, r in ev.iterrows():
        if cur and r["project"] == cur["project"] and r["time"] - cur["start"] <= SAME_DEPLOY and kind[i] not in cur["kinds"]:
            cur["kinds"].add(kind[i])
        else:
            n += 1
            cur = dict(project=r["project"], start=r["time"], kinds={kind[i]})
        ids.append(n)
    ev["deploy"] = ids
    return (ev.groupby("deploy")
              .agg(project=("project", "first"), time=("time", "min"),
                   apps=("app", lambda s: ", ".join(sorted(set(s)))),
                   builds=("build", lambda s: ", ".join(sorted(set(s)))),
                   signal=("signal", lambda s: "+".join(sorted(set(s)))))
              .sort_values("time").reset_index(drop=True))


def detect(builds=None, hosts=None, restarts=None) -> pd.DataFrame:
    parts = [f(x) for f, x in ((from_builds, builds), (from_hosts, hosts), (from_restarts, restarts)) if x is not None]
    parts = [p for p in parts if len(p)]
    if not parts:
        return pd.DataFrame(columns=["project", "time", "apps", "builds", "signal"])
    return combine(pd.concat(parts, ignore_index=True))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--builds", help="export of queries/deploy_builds.sumo")
    ap.add_argument("--hosts", help="export of queries/host_starts.sumo")
    ap.add_argument("--restarts", help="export of queries/app_restarts.sumo")
    ap.add_argument("--out", default=str(ROOT / "data" / "experiment" / "deploys_detected.csv"))
    a = ap.parse_args()
    if not (a.builds or a.hosts or a.restarts):
        ap.error("give at least one of --builds, --hosts, --restarts")
    read = lambda f: pd.read_csv(f) if f else None
    dep = detect(read(a.builds), read(a.hosts), read(a.restarts))
    dep.to_csv(a.out, index=False)
    print(f"{len(dep)} deploys -> {a.out}")
    if len(dep):
        print(dep.groupby(["project", "signal"]).size().to_string())


if __name__ == "__main__":
    main()

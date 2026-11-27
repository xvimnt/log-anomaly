"""Generic anomaly detection across all projects.

Input: Sumo Aggregates exports (apache / nginx / ci queries, timeslice 5m).
Usage: python -I detect.py --apache apache.csv --nginx nginx.csv --ci ci.csv [--out output_all]

Everything is normalized into a common table and the same detectors run on each project:
  t | project | source | host | requests | err_4xx | err_5xx | p95_ms   (HTTP)
  t | project | source | host | requests(=lines) | errors | warnings     (CI)
"""
import argparse
import re
from pathlib import Path

import numpy as np
import pandas as pd

WINDOW = 24        # 5m blocks = 2 hours of history for the baseline
Z = 6.0            # how far from normal (in MADs)
MIN_REQ = 20       # minimum requests/lines in the block to evaluate rates


# ---------- loaders: one adapter per log type ----------

def _time(d):
    return pd.to_datetime(d["_timeslice"].str[:19], format="%m/%d/%Y %H:%M:%S")


def load_http(path, source, time_col, to_ms):
    d = pd.read_csv(path)
    return pd.DataFrame({
        "t": _time(d), "project": d["project"], "source": source, "host": d["_sourcehost"],
        "requests": d["requests"], "err_4xx": d["err_4xx"], "err_5xx": d["err_5xx"],
        # some projects do not log response time: only errors and volume are evaluated
        "p95_ms": d[time_col] * to_ms if time_col in d else np.nan,
    })


def load_ci(path):
    d = pd.read_csv(path)
    d["level"] = d["level"].fillna("OTHER")
    p = d.pivot_table(index=["_timeslice", "project", "_sourcehost"], columns="level",
                      values="_count", aggfunc="sum", fill_value=0).reset_index()
    for c in ("ERROR", "WARNING"):
        if c not in p:
            p[c] = 0
    lvl_cols = [c for c in p.columns if c not in ("_timeslice", "project", "_sourcehost")]
    return pd.DataFrame({
        "t": _time(p), "project": p["project"], "source": "ci", "host": p["_sourcehost"],
        "requests": p[lvl_cols].sum(axis=1), "errors": p["ERROR"], "warnings": p["WARNING"],
    })


def app_group(host):
    """'AppDev-SEEMYPortal-Build82-3' -> 'AppDev-SEEMYPortal'; 'UNJ-APP-INTPROD3' -> 'UNJ-APP-INTPROD'.
    Hosts in the same group run the same app and can be compared against each other."""
    return re.sub(r"(-Build\d+)?[-_]?\d+$", "", str(host))


# ---------- detectors ----------

def robust_z(x, window=WINDOW):
    past = x.shift(1)
    med = past.rolling(window, min_periods=window // 2).median()
    mad = (past - med).abs().rolling(window, min_periods=window // 2).median()
    return (x - med) / (1.4826 * mad.clip(lower=1e-9)), med


def series_for(g, full_index):
    """Aggregate hosts of a project/source into one series per 5m block."""
    g = g.assign(p95w=g.get("p95_ms", 0) * g["requests"])
    cols = {c: "sum" for c in ("requests", "err_4xx", "err_5xx", "errors", "warnings", "p95w") if c in g}
    s = g.groupby("t").agg(cols).reindex(full_index)
    s["requests"] = s["requests"].fillna(0)
    if "p95_ms" in g:
        s["p95_ms"] = s["p95w"] / s["requests"].replace(0, np.nan)
    return s


METRICS = {
    # name: (series extractor, minimum change floor, up_only)
    "latency_p95_ms": (lambda s: s.get("p95_ms"), 50.0, True),
    "rate_5xx": (lambda s: s["err_5xx"] / s["requests"] if "err_5xx" in s else None, 0.01, True),
    "rate_4xx": (lambda s: s["err_4xx"] / s["requests"] if "err_4xx" in s else None, 0.03, True),
    "rate_error_log": (lambda s: s["errors"] / s["requests"] if "errors" in s else None, 0.03, True),
    "volume": (lambda s: s["requests"], None, False),
}


def detector_trend(df):
    """A) Each project against its last 2 hours."""
    full = pd.date_range(df["t"].min(), df["t"].max(), freq="5min")
    out = []
    for (proj, group, source), g in df.groupby(["project", "group", "source"]):
        s = series_for(g, full)
        enough = s["requests"] >= MIN_REQ
        for name, (fn, floor, up_only) in METRICS.items():
            x = fn(s)
            if x is None or x.isna().all():
                continue
            if name != "volume":
                x = x.where(enough)
            z, med = robust_z(x.ffill() if name != "volume" else x)
            if name == "volume":
                floor_v = np.maximum(0.5 * med, MIN_REQ)   # volume: at least 50% change
                hit = (z.abs() > Z) & ((x - med).abs() > floor_v) & (med >= MIN_REQ)
            else:
                hit = (z > Z) & ((x - med) > floor) & x.notna()
            hit = hit & (hit.shift(1, fill_value=False) | hit.shift(-1, fill_value=False))  # 2 consecutive blocks
            for t in s.index[hit]:
                out.append(dict(t=t, project=proj, group=group, source=source, metric=name,
                                value=x[t], normal=med[t], z=z[t]))
    return pd.DataFrame(out)


def detector_host(df):
    """B) One host much worse than its peers in the same project during the same block."""
    out = []
    d = df[df["requests"] >= MIN_REQ].copy()
    if "errors" in d:
        d["rate_error_log"] = d["errors"] / d["requests"]
    if "err_5xx" in d:
        d["rate_5xx"] = d["err_5xx"] / d["requests"]
    checks = [("p95_ms", lambda v, b: v > 4 * b and v - b > 200),
              ("rate_5xx", lambda v, b: v > 0.02 and v > 5 * b),
              ("rate_error_log", lambda v, b: v > 0.05 and v > 5 * b)]
    for (proj, group, source, t), g in d.groupby(["project", "group", "source", "t"]):
        if len(g) < 3:
            continue
        for col, rule in checks:
            if col not in g or g[col].isna().all():
                continue
            for _, r in g.iterrows():
                base = g.loc[g["host"] != r["host"], col].median()
                if pd.notna(r[col]) and pd.notna(base) and rule(r[col], base):
                    out.append(dict(t=t, project=proj, source=source, host=r["host"],
                                    metric=col, value=r[col], peers=base))
    return pd.DataFrame(out)


def detector_silent_host(df):
    """C) A host that stops sending logs while its peers continue."""
    out = []
    full = pd.date_range(df["t"].min(), df["t"].max(), freq="5min")
    for (proj, group, source), g in df.groupby(["project", "group", "source"]):
        piv = g.pivot_table(index="t", columns="host", values="requests", aggfunc="sum").reindex(full).fillna(0)
        if piv.shape[1] < 2:
            continue
        for h in piv.columns:
            active = piv[h] > 0
            # only between its first and last active block (new build hosts appear/disappear)
            # ignore hosts that normally barely log (being silent is normal for them)
            if active.sum() == 0 or piv.loc[active, h].median() < MIN_REQ:
                continue
            span = piv.index[(piv.index >= active.idxmax()) & (piv.index <= active[::-1].idxmax())]
            others = piv.drop(columns=h).sum(axis=1)
            silent = (piv.loc[span, h] == 0) & (others.loc[span] > MIN_REQ)
            for t in span[silent.values]:
                out.append(dict(t=t, project=proj, source=source, host=h,
                                metric="silent_host", value=0, peers=others[t]))
    return pd.DataFrame(out)


def daily_health(df):
    """C) Full-day error rates per project. Chronic issues are not an anomaly,
    but need visibility: a project failing all day never triggers detector A."""
    agg = {c: "sum" for c in ("requests", "err_4xx", "err_5xx", "errors") if c in df}
    g = df.groupby(["project", "source"]).agg(agg)
    r = pd.DataFrame({"requests": g["requests"]})
    if "err_5xx" in g:
        r["%5xx"] = 100 * g["err_5xx"] / g["requests"]
    if "err_4xx" in g:
        r["%4xx"] = 100 * g["err_4xx"] / g["requests"]
    if "errors" in g:
        r["%ERROR_log"] = 100 * g["errors"] / g["requests"]
    r["review"] = (r.get("%5xx", 0).fillna(0) > 1) | (r.get("%4xx", 0).fillna(0) > 20) | \
                  (r.get("%ERROR_log", 0).fillna(0) > 5)
    return r.sort_values(["review", "requests"], ascending=[False, False])


def collapse(a, keys, gap="10min"):
    """Merge consecutive blocks into a single incident."""
    if a.empty:
        return a
    a = a.sort_values(keys + ["t"]).copy()
    new = a.groupby(keys)["t"].diff().gt(pd.Timedelta(gap)) | a.groupby(keys).cumcount().eq(0)
    a["inc"] = new.cumsum()
    base = "normal" if "normal" in a else "peers"
    r = a.groupby(keys + ["inc"]).agg(start=("t", "min"), end=("t", "max"), blocks=("t", "count"),
                                      worst=("value", "max"), normal=(base, "median")).reset_index()
    r["end"] = r["end"] + pd.Timedelta("5min")
    return r.drop(columns="inc").sort_values("start")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apache", action="append", default=[])
    ap.add_argument("--nginx", action="append", default=[])   # can be repeated (with and without timing)
    ap.add_argument("--ci", action="append", default=[])
    ap.add_argument("--out", default="output_all")
    a = ap.parse_args()
    parts = []
    parts += [load_http(f, "apache", "_time_us_pct_95", 1 / 1000) for f in a.apache]
    parts += [load_http(f, "nginx", "_time_s_pct_95", 1000) for f in a.nginx]
    parts += [load_ci(f) for f in a.ci]
    df = pd.concat(parts, ignore_index=True)
    df["group"] = df["host"].map(app_group)
    out = Path(a.out); out.mkdir(exist_ok=True)

    tend = collapse(detector_trend(df), ["project", "group", "source", "metric"])
    host = collapse(pd.concat([detector_host(df), detector_silent_host(df)], ignore_index=True),
                    ["project", "source", "host", "metric"])
    if not host.empty:
        host = host[host["blocks"] >= 2]   # a single 5m block is usually noise
    tend.to_csv(out / "A_trend.csv", index=False)
    host.to_csv(out / "B_hosts.csv", index=False)

    pd.set_option("display.width", 250, "display.max_rows", 200)
    print(f"Data: {df['t'].min()} -> {df['t'].max()} | {df['project'].nunique()} projects | "
          f"{df['host'].nunique()} hosts\n")
    print(f"A) {len(tend)} incidents (project vs its last 2h)")
    print(tend.to_string(index=False, float_format=lambda v: f"{v:.3f}"), "\n")
    print(f"B) {len(host)} host incidents (slower / more errors / no logs)")
    print(host.sort_values("blocks", ascending=False).head(30).to_string(index=False, float_format=lambda v: f"{v:.3f}"))
    health = daily_health(df)
    health.to_csv(out / "C_daily_health.csv")
    print("\nC) Daily health (constant issues that A misses because they are already 'normal'):")
    print(health.to_string(float_format=lambda v: f"{v:.2f}"))
    print("\nSummary by project:")
    s = pd.concat([tend.assign(type="A"), host.assign(type="B")]).groupby(["project", "type"]).size().unstack(fill_value=0)
    print(s.to_string())


if __name__ == "__main__":
    main()

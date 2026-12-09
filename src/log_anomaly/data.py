"""Load aggregated Sumo exports into one long table the model understands.

Every input row (5-min slice x host) becomes one row per metric:
    t (UTC) | project | group | source | host | metric | value
`group` = host name without its number/build suffix, so hosts running the same app share a model series
('AppDev-SEEMYPortal-Build82-3' -> 'AppDev-SEEMYPortal').
"""
import re
from pathlib import Path

import numpy as np
import pandas as pd

LOCAL_TZ = "America/New_York"   # calendar features use local time (traffic follows business hours)
MIN_REQ_RATE = 20               # error rates are only meaningful with enough requests
MIN_REQ_LATENCY = 10

# Spanish column names from early exports
RENAME = {"proyecto": "project", "fuente": "source", "nivel": "level", "lineas": "lines"}

# metric -> how to judge it
#   log:        model log1p(value) (counts and latencies are multiplicative)
#   direction:  "up" = only increases are bad; "both" = drops are bad too
#   min_ratio / min_delta: an anomaly must also be a meaningful change in real units
METRICS = {
    "volume":      dict(log=True,  direction="both", min_ratio=3.0, min_delta=50,  unit="req/5min"),
    "rate_4xx":    dict(log=False, direction="up",   min_ratio=None, min_delta=0.10, unit="share"),
    # max_normal: never learn a "normal" above this. A job that fails 90% every morning is a recurring
    # problem, not normal behavior, so the model must not absorb it (found with apps-py at 08:15 daily).
    "rate_5xx":    dict(log=False, direction="up",   min_ratio=None, min_delta=0.03, unit="share", max_normal=0.10),
    "p95_ms":      dict(log=True,  direction="up",   min_ratio=2.5, min_delta=300, unit="ms"),
    "error_lines": dict(log=True,  direction="up",   min_ratio=3.0, min_delta=50,  unit="lines/5min"),
}


def app_group(host: str) -> str:
    return re.sub(r"(-Build\d+)?[-_]?\d+$", "", str(host))


def node_number(host: str) -> int:
    """Trailing node number ('...-Build721-3' -> 3, 'UNJ-APP-INTPROD4' -> 4). Stays the same across redeploys,
    and load balancers often give nodes different weights, so each node gets its own normal range."""
    m = re.search(r"(\d+)$", str(host))
    return int(m.group(1)) if m else 0


def _read(path):
    """One or more Sumo UI exports (CSV) of a query in queries/ (per host). Several files (e.g. one per week for
    training) are merged and rows repeated by overlapping exports are dropped."""
    paths = [Path(p) for p in (path if isinstance(path, (list, tuple)) else [path])]
    d = pd.concat([pd.read_csv(p) for p in paths], ignore_index=True).rename(columns=RENAME).drop_duplicates()
    if "_sourcehost" not in d:
        raise SystemExit(f"{paths[0]}: no _sourcehost column. Export the query from queries/ "
                         "(python -m log_anomaly.query http_counts --env dev); the model compares each host with its own range.")
    d["t"] = pd.to_datetime(d["_timeslice"], format="%m/%d/%Y %H:%M:%S.%f %z", utc=True)
    d["host"] = d["_sourcehost"]
    d["group"] = d["host"].map(app_group)
    d["node"] = d["host"].map(node_number)
    return d


def _long(d, metric, value, mask, source):
    out = d.loc[mask, ["t", "project", "group", "host", "node"]].copy()
    out["source"] = source if isinstance(source, str) else d.loc[mask, "source"].values
    out["metric"] = metric
    out["value"] = value[mask].astype(float).values
    return out


def load_http_counts(path):
    d = _read(path)
    ok = d["requests"] >= MIN_REQ_RATE
    return pd.concat([
        _long(d, "volume", d["requests"], d["requests"] > 0, d),
        _long(d, "rate_4xx", d["err_4xx"] / d["requests"], ok, d),
        _long(d, "rate_5xx", d["err_5xx"] / d["requests"], ok, d),
    ])


def load_http_latency(path):
    d = _read(path)
    return _long(d, "p95_ms", d["p95_ms"], d["timed_requests"] >= MIN_REQ_LATENCY, d)


def load_ci_levels(path):
    # Rows are per level, and the export dropped rows at random, so a host's ERROR row may be present
    # while its NOTICE row is missing. We therefore model ERROR line counts directly instead of a rate.
    d = _read(path)
    return _long(d, "error_lines", d["lines"], d["level"] == "ERROR", "ci")


def load_all(http_counts=None, http_latency=None, ci_levels=None):
    parts = []
    if http_counts:
        parts.append(load_http_counts(http_counts))
    if http_latency:
        parts.append(load_http_latency(http_latency))
    if ci_levels:
        parts.append(load_ci_levels(ci_levels))
    df = pd.concat(parts, ignore_index=True)
    df["series"] = df["project"] + " | " + df["group"] + " | " + df["source"] + " | " + df["metric"]
    return add_calendar(df).sort_values(["series", "t"]).reset_index(drop=True)


def add_calendar(df):
    local = df["t"].dt.tz_convert(LOCAL_TZ)
    df["hour"] = local.dt.hour + local.dt.minute / 60.0
    df["dow"] = local.dt.dayofweek
    df["weekend"] = (df["dow"] >= 5).astype(int)
    return df


def to_model_space(metric, value):
    return np.log1p(value) if METRICS[metric]["log"] else value


def from_model_space(metric, value):
    return np.expm1(value) if METRICS[metric]["log"] else value

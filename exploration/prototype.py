"""Anomaly detection prototype on aggregated Sumo Logic HTTP metrics.

Input: CSV from the Aggregates tab (query 1), one row per minute x host x endpoint.
Usage: python -I prototype.py <Sumo1Agg.csv> [output_dir]
"""
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import IsolationForest

MIN_REQ = 5          # minimum requests per minute to evaluate an endpoint
WINDOW = 60          # minutes of history for the rolling baseline
Z_THRESHOLD = 6.0    # how far from normal (in MADs) to flag


def load(path):
    d = pd.read_csv(path)
    d["t"] = pd.to_datetime(d["_timeslice"].str[:19], format="%m/%d/%Y %H:%M:%S")
    d["endpoint"] = d["method"] + " " + d["url_rule"]
    d = d.rename(columns={"_duration_ms_pct_95": "p95", "_duration_ms_pct_50": "p50"})
    return d


def per_endpoint_minute(d):
    """Aggregate across hosts: sum requests and errors, approximate p95 weighted by requests."""
    d = d.assign(p95w=d["p95"] * d["requests"])
    g = d.groupby(["endpoint", "t"]).agg(
        requests=("requests", "sum"), err_4xx=("err_4xx", "sum"),
        err_5xx=("err_5xx", "sum"), p95w=("p95w", "sum"), max_ms=("max_ms", "max"))
    g["p95"] = g["p95w"] / g["requests"]
    g["rate_4xx"] = g["err_4xx"] / g["requests"]
    # fill minutes with no traffic so the rolling baseline sees real wall-clock time
    full = pd.date_range(d["t"].min(), d["t"].max(), freq="min")
    out = []
    for ep, s in g.drop(columns="p95w").groupby(level=0):
        s = s.droplevel(0).reindex(full)
        s["requests"] = s["requests"].fillna(0)
        s["endpoint"] = ep
        out.append(s)
    return pd.concat(out).rename_axis("t").reset_index()


def robust_z(series, window=WINDOW):
    """z-score using median and MAD of the last `window` minutes (excluding current)."""
    past = series.shift(1).rolling(window, min_periods=window // 2)
    med = past.median()
    mad = (series.shift(1) - med).abs().rolling(window, min_periods=window // 2).median()
    return (series - med) / (1.4826 * mad.clip(lower=1e-9)), med


def detector_rolling(m):
    """A) Per endpoint: p95 latency, 4xx rate, and volume against its last hour."""
    alerts = []
    for ep, s in m.groupby("endpoint"):
        s = s.set_index("t")
        ok = s["requests"] >= MIN_REQ
        checks = {
            "latency_p95": (s["p95"].where(ok), 5.0),        # floor: ignore jumps < 5 ms
            "rate_4xx": (s["rate_4xx"].where(ok), 0.05),      # floor: ignore changes < 5 pts
            "volume": (s["requests"], 10.0),                  # floor: ignore changes < 10 req/min
        }
        for metric, (x, floor) in checks.items():
            z, med = robust_z(x.ffill() if metric != "volume" else x)
            if metric == "volume":   # volume: goes up or down
                hit = (z.abs() > Z_THRESHOLD) & ((x - med).abs() > floor) & (med >= MIN_REQ)
            else:                     # latency and errors: only when they worsen
                hit = (z > Z_THRESHOLD) & ((x - med) > floor) & x.notna()
            # require 2 consecutive minutes (an isolated minute is usually noise)
            hit = hit & (hit.shift(1, fill_value=False) | hit.shift(-1, fill_value=False))
            for t in s.index[hit]:
                alerts.append(dict(t=t, endpoint=ep, metric=metric, value=x[t],
                                   normal=med[t], z=z[t], requests=s.at[t, "requests"]))
    return pd.DataFrame(alerts)


def detector_peers(d):
    """B) Per minute and endpoint: one host much slower than the rest."""
    d = d[d["requests"] >= MIN_REQ]
    alerts = []
    for (ep, t), g in d.groupby(["endpoint", "t"]):
        if len(g) < 3:
            continue
        for _, r in g.iterrows():
            others = g[g["_sourcehost"] != r["_sourcehost"]]["p95"]
            base = others.median()
            if r["p95"] > 5 * base and r["p95"] - base > 100:
                alerts.append(dict(t=t, endpoint=ep, host=r["_sourcehost"],
                                   p95=r["p95"], others_p95=base, requests=r["requests"]))
    return pd.DataFrame(alerts)


def detector_iforest(m, d):
    """C) Isolation Forest on the service 'state' in each minute."""
    top = m.groupby("endpoint")["requests"].sum().nlargest(15).index
    mm = m[m["endpoint"].isin(top)]
    lat = np.log1p(mm.pivot(index="t", columns="endpoint", values="p95")).ffill().fillna(0)
    vol = mm.pivot(index="t", columns="endpoint", values="requests").fillna(0)
    share = vol.div(vol.sum(axis=1).clip(lower=1), axis=0)  # traffic mix, not absolute volume
    tot = d.groupby("t").agg(req=("requests", "sum"), e4=("err_4xx", "sum"), e5=("err_5xx", "sum"))
    hosts = d.groupby(["t", "_sourcehost"])["requests"].sum().unstack(fill_value=0)
    host_share = hosts.div(hosts.sum(axis=1).clip(lower=1), axis=0)
    X = pd.concat([lat.add_prefix("lat|"), share.add_prefix("mix|"), host_share.add_prefix("host|"),
                   (tot["e4"] / tot["req"]).rename("rate_4xx"), tot["e5"].rename("n_5xx")], axis=1).fillna(0)
    X = (X - X.median()) / (X.quantile(0.75) - X.quantile(0.25)).replace(0, 1)
    model = IsolationForest(n_estimators=300, contamination=0.01, random_state=0).fit(X)
    score = -model.score_samples(X)
    res = pd.DataFrame({"score": score}, index=X.index)
    res["anomalous"] = model.predict(X) == -1
    # which features pushed each anomalous minute the most
    res["why"] = [", ".join(X.loc[t].abs().nlargest(3).index) for t in res.index]
    return res.sort_values("score", ascending=False)


def service_wide(alerts, min_endpoints=3):
    """D) Minutes where multiple endpoints worsen at once: almost always a shared issue (DB, network)."""
    if alerts.empty:
        return alerts
    lat = alerts[alerts["metric"] != "volume"]
    g = lat.groupby("t").agg(endpoints=("endpoint", "nunique"), list=("endpoint", lambda x: ", ".join(sorted(set(x)))[:150]))
    return g[g["endpoints"] >= min_endpoints].sort_values("endpoints", ascending=False)


def collapse(alerts, keys, gap="5min"):
    """Merge consecutive alerts for the same endpoint/metric into a single incident."""
    if alerts.empty:
        return alerts
    alerts = alerts.sort_values(keys + ["t"])
    new = alerts.groupby(keys)["t"].diff().gt(pd.Timedelta(gap)) | alerts.groupby(keys).cumcount().eq(0)
    alerts["incident"] = new.cumsum()
    agg = {"t": ["min", "max", "count"]}
    for c in ("value", "normal", "p95", "others_p95"):
        if c in alerts:
            agg[c] = "max" if c in ("value", "p95") else "median"
    out = alerts.groupby(keys + ["incident"]).agg(agg)
    out.columns = ["start", "end", "minutes"] + [c for c in agg if c != "t"]
    return out.reset_index().drop(columns="incident").sort_values("start")


def main():
    src = Path(sys.argv[1])
    outdir = Path(sys.argv[2] if len(sys.argv) > 2 else "output")
    outdir.mkdir(exist_ok=True)
    d = load(src)
    m = per_endpoint_minute(d)

    raw_a = detector_rolling(m)
    sw = service_wide(raw_a)
    a = collapse(raw_a, ["endpoint", "metric"])
    b = collapse(detector_peers(d), ["endpoint", "host"])
    c = detector_iforest(m, d)

    a.to_csv(outdir / "A_rolling.csv", index=False)
    b.to_csv(outdir / "B_slow_host.csv", index=False)
    c.to_csv(outdir / "C_iforest_minutes.csv")
    sw.to_csv(outdir / "D_service_wide.csv")

    pd.set_option("display.width", 250, "display.max_colwidth", 60)
    print(f"Data: {d['t'].min()} -> {d['t'].max()}, {d['endpoint'].nunique()} endpoints, "
          f"{d['_sourcehost'].nunique()} hosts, {int(d['requests'].sum())} requests\n")
    print(f"A) {len(a)} endpoint incidents (latency/4xx/volume vs last hour)")
    print(a.sort_values("minutes", ascending=False).head(20).to_string(index=False), "\n")
    print(f"B) {len(b)} slow-host incidents (one host slower than peers)")
    print(b.sort_values("minutes", ascending=False).head(10).to_string(index=False), "\n")
    print(f"D) {len(sw)} minutes where 3+ endpoints worsened together")
    print(sw.head(15).to_string(), "\n")
    print(f"C) {int(c['anomalous'].sum())} anomalous minutes (Isolation Forest), top 10:")
    print(c.head(10).to_string())


if __name__ == "__main__":
    main()

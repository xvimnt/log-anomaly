"""Prototipo de deteccion de anomalias sobre metricas HTTP agregadas de Sumo Logic.

Entrada: CSV de la pestana Aggregates (query 1), un renglon por minuto x host x endpoint.
Uso: python -I prototype.py <Sumo1Agg.csv> [salida_dir]
"""
import sys
from pathlib import Path

import numpy as np
import pandas as pd
from sklearn.ensemble import IsolationForest

MIN_REQ = 5          # minimo de requests en el minuto para evaluar un endpoint
WINDOW = 60          # minutos de historia para el baseline movil
Z_THRESHOLD = 6.0    # que tan lejos del normal (en MADs) para marcar


def load(path):
    d = pd.read_csv(path)
    d["t"] = pd.to_datetime(d["_timeslice"].str[:19], format="%m/%d/%Y %H:%M:%S")
    d["endpoint"] = d["method"] + " " + d["url_rule"]
    d = d.rename(columns={"_duration_ms_pct_95": "p95", "_duration_ms_pct_50": "p50"})
    return d


def per_endpoint_minute(d):
    """Junta los hosts: requests y errores se suman, p95 se aproxima ponderado por requests."""
    d = d.assign(p95w=d["p95"] * d["requests"])
    g = d.groupby(["endpoint", "t"]).agg(
        requests=("requests", "sum"), err_4xx=("err_4xx", "sum"),
        err_5xx=("err_5xx", "sum"), p95w=("p95w", "sum"), max_ms=("max_ms", "max"))
    g["p95"] = g["p95w"] / g["requests"]
    g["rate_4xx"] = g["err_4xx"] / g["requests"]
    # rellena minutos sin trafico para que el baseline movil vea el tiempo real
    full = pd.date_range(d["t"].min(), d["t"].max(), freq="min")
    out = []
    for ep, s in g.drop(columns="p95w").groupby(level=0):
        s = s.droplevel(0).reindex(full)
        s["requests"] = s["requests"].fillna(0)
        s["endpoint"] = ep
        out.append(s)
    return pd.concat(out).rename_axis("t").reset_index()


def robust_z(series, window=WINDOW):
    """z-score usando mediana y MAD de los ultimos `window` minutos (sin incluir el actual)."""
    past = series.shift(1).rolling(window, min_periods=window // 2)
    med = past.median()
    mad = (series.shift(1) - med).abs().rolling(window, min_periods=window // 2).median()
    return (series - med) / (1.4826 * mad.clip(lower=1e-9)), med


def detector_rolling(m):
    """A) Por endpoint: latencia p95, tasa de 4xx y volumen contra su ultima hora."""
    alerts = []
    for ep, s in m.groupby("endpoint"):
        s = s.set_index("t")
        ok = s["requests"] >= MIN_REQ
        checks = {
            "latencia_p95": (s["p95"].where(ok), 5.0),        # piso: ignora saltos < 5 ms
            "tasa_4xx": (s["rate_4xx"].where(ok), 0.05),      # piso: ignora cambios < 5 pts
            "volumen": (s["requests"], 10.0),                 # piso: ignora cambios < 10 req/min
        }
        for metric, (x, floor) in checks.items():
            z, med = robust_z(x.ffill() if metric != "volumen" else x)
            if metric == "volumen":   # volumen: sube o baja
                hit = (z.abs() > Z_THRESHOLD) & ((x - med).abs() > floor) & (med >= MIN_REQ)
            else:                     # latencia y errores: solo cuando empeoran
                hit = (z > Z_THRESHOLD) & ((x - med) > floor) & x.notna()
            # exige 2 minutos seguidos (un minuto aislado suele ser ruido)
            hit = hit & (hit.shift(1, fill_value=False) | hit.shift(-1, fill_value=False))
            for t in s.index[hit]:
                alerts.append(dict(t=t, endpoint=ep, metric=metric, value=x[t],
                                   normal=med[t], z=z[t], requests=s.at[t, "requests"]))
    return pd.DataFrame(alerts)


def detector_peers(d):
    """B) Por minuto y endpoint: un host mucho mas lento que los demas."""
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
    """C) Isolation Forest sobre el 'estado' del servicio en cada minuto."""
    top = m.groupby("endpoint")["requests"].sum().nlargest(15).index
    mm = m[m["endpoint"].isin(top)]
    lat = np.log1p(mm.pivot(index="t", columns="endpoint", values="p95")).ffill().fillna(0)
    vol = mm.pivot(index="t", columns="endpoint", values="requests").fillna(0)
    share = vol.div(vol.sum(axis=1).clip(lower=1), axis=0)  # mezcla de trafico, no volumen absoluto
    tot = d.groupby("t").agg(req=("requests", "sum"), e4=("err_4xx", "sum"), e5=("err_5xx", "sum"))
    hosts = d.groupby(["t", "_sourcehost"])["requests"].sum().unstack(fill_value=0)
    host_share = hosts.div(hosts.sum(axis=1).clip(lower=1), axis=0)
    X = pd.concat([lat.add_prefix("lat|"), share.add_prefix("mix|"), host_share.add_prefix("host|"),
                   (tot["e4"] / tot["req"]).rename("rate_4xx"), tot["e5"].rename("n_5xx")], axis=1).fillna(0)
    X = (X - X.median()) / (X.quantile(0.75) - X.quantile(0.25)).replace(0, 1)
    model = IsolationForest(n_estimators=300, contamination=0.01, random_state=0).fit(X)
    score = -model.score_samples(X)
    res = pd.DataFrame({"score": score}, index=X.index)
    res["anomalo"] = model.predict(X) == -1
    # que features empujaron mas cada minuto anomalo
    res["por_que"] = [", ".join(X.loc[t].abs().nlargest(3).index) for t in res.index]
    return res.sort_values("score", ascending=False)


def service_wide(alerts, min_endpoints=3):
    """D) Minutos donde varios endpoints empeoran a la vez: casi siempre es algo comun (DB, red)."""
    if alerts.empty:
        return alerts
    lat = alerts[alerts["metric"] != "volumen"]
    g = lat.groupby("t").agg(endpoints=("endpoint", "nunique"), lista=("endpoint", lambda x: ", ".join(sorted(set(x)))[:150]))
    return g[g["endpoints"] >= min_endpoints].sort_values("endpoints", ascending=False)


def collapse(alerts, keys, gap="5min"):
    """Junta alertas consecutivas del mismo endpoint/metrica en un solo incidente."""
    if alerts.empty:
        return alerts
    alerts = alerts.sort_values(keys + ["t"])
    new = alerts.groupby(keys)["t"].diff().gt(pd.Timedelta(gap)) | alerts.groupby(keys).cumcount().eq(0)
    alerts["incidente"] = new.cumsum()
    agg = {"t": ["min", "max", "count"]}
    for c in ("value", "normal", "p95", "others_p95"):
        if c in alerts:
            agg[c] = "max" if c in ("value", "p95") else "median"
    out = alerts.groupby(keys + ["incidente"]).agg(agg)
    out.columns = ["inicio", "fin", "minutos"] + [c for c in agg if c != "t"]
    return out.reset_index().drop(columns="incidente").sort_values("inicio")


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
    b.to_csv(outdir / "B_host_lento.csv", index=False)
    c.to_csv(outdir / "C_iforest_minutos.csv")
    sw.to_csv(outdir / "D_todo_el_servicio.csv")

    pd.set_option("display.width", 250, "display.max_colwidth", 60)
    print(f"Datos: {d['t'].min()} -> {d['t'].max()}, {d['endpoint'].nunique()} endpoints, "
          f"{d['_sourcehost'].nunique()} hosts, {int(d['requests'].sum())} requests\n")
    print(f"A) {len(a)} incidentes por endpoint (latencia/4xx/volumen vs ultima hora)")
    print(a.sort_values("minutos", ascending=False).head(20).to_string(index=False), "\n")
    print(f"B) {len(b)} incidentes de un host mas lento que los demas")
    print(b.sort_values("minutos", ascending=False).head(10).to_string(index=False), "\n")
    print(f"D) {len(sw)} minutos donde 3+ endpoints empeoraron juntos")
    print(sw.head(15).to_string(), "\n")
    print(f"C) {int(c['anomalo'].sum())} minutos raros (Isolation Forest), top 10:")
    print(c.head(10).to_string())


if __name__ == "__main__":
    main()

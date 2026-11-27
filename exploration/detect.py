"""Deteccion de anomalias generica para todos los proyectos.

Entrada: exports de Aggregates de Sumo (queries apache / nginx / ci, timeslice 5m).
Uso: python -I detect.py --apache apache.csv --nginx nginx.csv --ci ci.csv [--out output_all]

Todo se convierte a una tabla comun y los mismos detectores corren sobre cada proyecto:
  t | proyecto | fuente | host | requests | err_4xx | err_5xx | p95_ms   (HTTP)
  t | proyecto | fuente | host | requests(=lineas) | errores | warnings (CI)
"""
import argparse
import re
from pathlib import Path

import numpy as np
import pandas as pd

WINDOW = 24        # bloques de 5m = 2 horas de historia para el baseline
Z = 6.0            # que tan lejos del normal (en MADs)
MIN_REQ = 20       # minimo de requests/lineas en el bloque para evaluar tasas


# ---------- carga: un adaptador por tipo de log ----------

def _time(d):
    return pd.to_datetime(d["_timeslice"].str[:19], format="%m/%d/%Y %H:%M:%S")


def load_http(path, fuente, time_col, to_ms):
    d = pd.read_csv(path)
    return pd.DataFrame({
        "t": _time(d), "proyecto": d["proyecto"], "fuente": fuente, "host": d["_sourcehost"],
        "requests": d["requests"], "err_4xx": d["err_4xx"], "err_5xx": d["err_5xx"],
        # algunos proyectos no registran tiempo de respuesta: solo se evaluan errores y volumen
        "p95_ms": d[time_col] * to_ms if time_col in d else np.nan,
    })


def load_ci(path):
    d = pd.read_csv(path)
    d["nivel"] = d["nivel"].fillna("OTRO")
    p = d.pivot_table(index=["_timeslice", "proyecto", "_sourcehost"], columns="nivel",
                      values="_count", aggfunc="sum", fill_value=0).reset_index()
    for c in ("ERROR", "WARNING"):
        if c not in p:
            p[c] = 0
    lvl_cols = [c for c in p.columns if c not in ("_timeslice", "proyecto", "_sourcehost")]
    return pd.DataFrame({
        "t": _time(p), "proyecto": p["proyecto"], "fuente": "ci", "host": p["_sourcehost"],
        "requests": p[lvl_cols].sum(axis=1), "errores": p["ERROR"], "warnings": p["WARNING"],
    })


def app_group(host):
    """'AppDev-SEEMYPortal-Build82-3' -> 'AppDev-SEEMYPortal'; 'UNJ-APP-INTPROD3' -> 'UNJ-APP-INTPROD'.
    Hosts del mismo grupo corren la misma app y se pueden comparar entre si."""
    return re.sub(r"(-Build\d+)?[-_]?\d+$", "", str(host))


# ---------- detectores ----------

def robust_z(x, window=WINDOW):
    past = x.shift(1)
    med = past.rolling(window, min_periods=window // 2).median()
    mad = (past - med).abs().rolling(window, min_periods=window // 2).median()
    return (x - med) / (1.4826 * mad.clip(lower=1e-9)), med


def series_for(g, full_index):
    """Junta hosts de un proyecto/fuente en una serie por bloque de 5m."""
    g = g.assign(p95w=g.get("p95_ms", 0) * g["requests"])
    cols = {c: "sum" for c in ("requests", "err_4xx", "err_5xx", "errores", "warnings", "p95w") if c in g}
    s = g.groupby("t").agg(cols).reindex(full_index)
    s["requests"] = s["requests"].fillna(0)
    if "p95_ms" in g:
        s["p95_ms"] = s["p95w"] / s["requests"].replace(0, np.nan)
    return s


METRICS = {
    # nombre: (funcion que saca la serie, piso minimo de cambio, solo_subidas)
    "latencia_p95_ms": (lambda s: s.get("p95_ms"), 50.0, True),
    "tasa_5xx": (lambda s: s["err_5xx"] / s["requests"] if "err_5xx" in s else None, 0.01, True),
    "tasa_4xx": (lambda s: s["err_4xx"] / s["requests"] if "err_4xx" in s else None, 0.03, True),
    "tasa_error_log": (lambda s: s["errores"] / s["requests"] if "errores" in s else None, 0.03, True),
    "volumen": (lambda s: s["requests"], None, False),
}


def detector_tendencia(df):
    """A) Cada proyecto contra sus ultimas 2 horas."""
    full = pd.date_range(df["t"].min(), df["t"].max(), freq="5min")
    out = []
    for (proy, grupo, fuente), g in df.groupby(["proyecto", "grupo", "fuente"]):
        s = series_for(g, full)
        enough = s["requests"] >= MIN_REQ
        for name, (fn, floor, up_only) in METRICS.items():
            x = fn(s)
            if x is None or x.isna().all():
                continue
            if name != "volumen":
                x = x.where(enough)
            z, med = robust_z(x.ffill() if name != "volumen" else x)
            if name == "volumen":
                floor_v = np.maximum(0.5 * med, MIN_REQ)   # volumen: cambio de al menos 50%
                hit = (z.abs() > Z) & ((x - med).abs() > floor_v) & (med >= MIN_REQ)
            else:
                hit = (z > Z) & ((x - med) > floor) & x.notna()
            hit = hit & (hit.shift(1, fill_value=False) | hit.shift(-1, fill_value=False))  # 2 bloques seguidos
            for t in s.index[hit]:
                out.append(dict(t=t, proyecto=proy, grupo=grupo, fuente=fuente, metrica=name,
                                valor=x[t], normal=med[t], z=z[t]))
    return pd.DataFrame(out)


def detector_host(df):
    """B) Un host mucho peor que sus companeros del mismo proyecto en el mismo bloque."""
    out = []
    d = df[df["requests"] >= MIN_REQ].copy()
    if "errores" in d:
        d["tasa_error_log"] = d["errores"] / d["requests"]
    if "err_5xx" in d:
        d["tasa_5xx"] = d["err_5xx"] / d["requests"]
    checks = [("p95_ms", lambda v, b: v > 4 * b and v - b > 200),
              ("tasa_5xx", lambda v, b: v > 0.02 and v > 5 * b),
              ("tasa_error_log", lambda v, b: v > 0.05 and v > 5 * b)]
    for (proy, grupo, fuente, t), g in d.groupby(["proyecto", "grupo", "fuente", "t"]):
        if len(g) < 3:
            continue
        for col, rule in checks:
            if col not in g or g[col].isna().all():
                continue
            for _, r in g.iterrows():
                base = g.loc[g["host"] != r["host"], col].median()
                if pd.notna(r[col]) and pd.notna(base) and rule(r[col], base):
                    out.append(dict(t=t, proyecto=proy, fuente=fuente, host=r["host"],
                                    metrica=col, valor=r[col], companeros=base))
    return pd.DataFrame(out)


def detector_host_callado(df):
    """C) Un host que deja de mandar logs mientras sus companeros siguen."""
    out = []
    full = pd.date_range(df["t"].min(), df["t"].max(), freq="5min")
    for (proy, grupo, fuente), g in df.groupby(["proyecto", "grupo", "fuente"]):
        piv = g.pivot_table(index="t", columns="host", values="requests", aggfunc="sum").reindex(full).fillna(0)
        if piv.shape[1] < 2:
            continue
        for h in piv.columns:
            active = piv[h] > 0
            # solo entre su primer y ultimo bloque activo (los hosts de build nuevos aparecen/desaparecen)
            # ignora hosts que normalmente casi no loguean (callarse es normal para ellos)
            if active.sum() == 0 or piv.loc[active, h].median() < MIN_REQ:
                continue
            span = piv.index[(piv.index >= active.idxmax()) & (piv.index <= active[::-1].idxmax())]
            others = piv.drop(columns=h).sum(axis=1)
            silent = (piv.loc[span, h] == 0) & (others.loc[span] > MIN_REQ)
            for t in span[silent.values]:
                out.append(dict(t=t, proyecto=proy, fuente=fuente, host=h,
                                metrica="host_sin_logs", valor=0, companeros=others[t]))
    return pd.DataFrame(out)


def salud_del_dia(df):
    """C) Tasas de error del dia completo por proyecto. Lo cronico no es una anomalia,
    pero hay que verlo: un proyecto que falla todo el dia nunca dispara el detector A."""
    agg = {c: "sum" for c in ("requests", "err_4xx", "err_5xx", "errores") if c in df}
    g = df.groupby(["proyecto", "fuente"]).agg(agg)
    r = pd.DataFrame({"requests": g["requests"]})
    if "err_5xx" in g:
        r["%5xx"] = 100 * g["err_5xx"] / g["requests"]
    if "err_4xx" in g:
        r["%4xx"] = 100 * g["err_4xx"] / g["requests"]
    if "errores" in g:
        r["%ERROR_log"] = 100 * g["errores"] / g["requests"]
    r["revisar"] = (r.get("%5xx", 0).fillna(0) > 1) | (r.get("%4xx", 0).fillna(0) > 20) | \
                   (r.get("%ERROR_log", 0).fillna(0) > 5)
    return r.sort_values(["revisar", "requests"], ascending=[False, False])


def collapse(a, keys, gap="10min"):
    """Junta bloques consecutivos en un solo incidente."""
    if a.empty:
        return a
    a = a.sort_values(keys + ["t"]).copy()
    new = a.groupby(keys)["t"].diff().gt(pd.Timedelta(gap)) | a.groupby(keys).cumcount().eq(0)
    a["inc"] = new.cumsum()
    base = "normal" if "normal" in a else "companeros"
    r = a.groupby(keys + ["inc"]).agg(inicio=("t", "min"), fin=("t", "max"), bloques=("t", "count"),
                                      peor=("valor", "max"), normal=(base, "median")).reset_index()
    r["fin"] = r["fin"] + pd.Timedelta("5min")
    return r.drop(columns="inc").sort_values("inicio")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apache", action="append", default=[])
    ap.add_argument("--nginx", action="append", default=[])   # se puede repetir (con y sin tiempo)
    ap.add_argument("--ci", action="append", default=[])
    ap.add_argument("--out", default="output_all")
    a = ap.parse_args()
    parts = []
    parts += [load_http(f, "apache", "_time_us_pct_95", 1 / 1000) for f in a.apache]
    parts += [load_http(f, "nginx", "_time_s_pct_95", 1000) for f in a.nginx]
    parts += [load_ci(f) for f in a.ci]
    df = pd.concat(parts, ignore_index=True)
    df["grupo"] = df["host"].map(app_group)
    out = Path(a.out); out.mkdir(exist_ok=True)

    tend = collapse(detector_tendencia(df), ["proyecto", "grupo", "fuente", "metrica"])
    host = collapse(pd.concat([detector_host(df), detector_host_callado(df)], ignore_index=True),
                    ["proyecto", "fuente", "host", "metrica"])
    if not host.empty:
        host = host[host["bloques"] >= 2]   # un solo bloque de 5m suele ser ruido
    tend.to_csv(out / "A_tendencia.csv", index=False)
    host.to_csv(out / "B_hosts.csv", index=False)

    pd.set_option("display.width", 250, "display.max_rows", 200)
    print(f"Datos: {df['t'].min()} -> {df['t'].max()} | {df['proyecto'].nunique()} proyectos | "
          f"{df['host'].nunique()} hosts\n")
    print(f"A) {len(tend)} incidentes (proyecto vs sus ultimas 2h)")
    print(tend.to_string(index=False, float_format=lambda v: f"{v:.3f}"), "\n")
    print(f"B) {len(host)} incidentes de host (mas lento / mas errores / sin logs)")
    print(host.sort_values("bloques", ascending=False).head(30).to_string(index=False, float_format=lambda v: f"{v:.3f}"))
    salud = salud_del_dia(df)
    salud.to_csv(out / "C_salud_del_dia.csv")
    print("\nC) Salud del dia (problemas constantes que A no ve porque ya son 'normales'):")
    print(salud.to_string(float_format=lambda v: f"{v:.2f}"))
    print("\nResumen por proyecto:")
    s = pd.concat([tend.assign(tipo="A"), host.assign(tipo="B")]).groupby(["proyecto", "tipo"]).size().unstack(fill_value=0)
    print(s.to_string())


if __name__ == "__main__":
    main()

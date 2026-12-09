"""The monitor result as plain JSON for the web page (frontend/), which draws its own charts.

Times are local wall-clock strings ("2026-12-09T10:15") so the page shows the same hours as the HTML report
whatever the browser's time zone.
"""
import pandas as pd

from .incidents import METRIC_LABEL, describe
from .report import _local

MAX_CARDS = 12


def _t(ts):
    return None if ts is None or pd.isna(ts) else f"{_local(ts):%Y-%m-%dT%H:%M}"


def _num(v):
    return None if v is None or pd.isna(v) else (int(v) if float(v).is_integer() else round(float(v), 4))


def error_series(errors, project, mark, sigs=(), before="3h", after="75min"):
    """Errors per 15-min slice around a moment: flagged signatures vs all other errors of the project."""
    if errors is None or project not in set(errors["project"]):
        return None
    lo, hi = mark - pd.Timedelta(before), mark + pd.Timedelta(after)
    e = errors[(errors["project"] == project) & (errors["t"] >= lo.floor("15min")) & (errors["t"] < hi)]
    grid = pd.date_range(lo.floor("15min"), hi, freq="15min", inclusive="left")
    flagged = e[e["sig"].isin(sigs)].groupby("t")["hits"].sum().reindex(grid, fill_value=0)
    rest = e[~e["sig"].isin(sigs)].groupby("t")["hits"].sum().reindex(grid, fill_value=0)
    return {"t": [_t(t) for t in grid], "flagged": [int(v) for v in flagged], "other": [int(v) for v in rest],
            "mark": _t(mark)}


def traffic_series(scored, inc, hours=6):
    """Actual values per host and 5-min slice, against the learned normal band, around a traffic incident."""
    if scored is None or not len(scored):
        return None
    lo_t, hi_t = inc["start"] - pd.Timedelta(hours=hours), inc["end"] + pd.Timedelta(hours=hours)
    lo_t, hi_t = max(lo_t, scored["t"].min()), min(hi_t, scored["t"].max() + pd.Timedelta("5min"))
    d = scored[(scored["series"] == inc["series"]) & (scored["t"] >= lo_t) & (scored["t"] <= hi_t)]
    grid = pd.date_range(lo_t.floor("5min"), hi_t, freq="5min")
    band = d.groupby("t")[["expected_lo", "expected", "expected_hi"]].median().reindex(grid).interpolate(limit_direction="both")
    return {"metric": inc["metric"], "label": METRIC_LABEL[inc["metric"]], "rate": inc["metric"].startswith("rate"),
            "t": [_t(t) for t in grid], "lo": [_num(v) for v in band["expected_lo"]],
            "expected": [_num(v) for v in band["expected"]], "hi": [_num(v) for v in band["expected_hi"]],
            "points": [[_t(r["t"]), _num(r["value"]), str(r["host"])] for _, r in d.iterrows()],
            "start": _t(inc["start"]), "end": _t(inc["end"])}


def _sigs(df, short, n=6):
    out = []
    for _, x in df.head(n).iterrows():
        item = {"text": short(x["signature"], x.get("line", ""), 300), "hits": _num(x.get("hits")),
                "hosts": _num(x.get("hosts")), "usual": _num(x.get("usual"))}
        out.append(item)
    return out


def _evidence(r, short):
    tr = r.get("traffic", pd.DataFrame())
    return {"new": _sigs(r.get("new", pd.DataFrame()), short),
            "spike": _sigs(r.get("spike", pd.DataFrame()), short),
            "gone": _sigs(r.get("gone", pd.DataFrame()), short, 3),
            "traffic": [{"group": str(x["group"]), "source": str(x["source"]), "text": describe(x)}
                        for _, x in tr.head(4).iterrows()]}


def build(*, meta, deploys, findings, traffic_alerts, scored, errors, errors_short):
    """Same inputs as report.build_monitor -> dict ready for json.dumps."""
    short = errors_short
    n_fail = sum(r["verdict"] == "fail" for _, r in deploys)
    n_checked = sum(r["verdict"] in ("ok", "fail") for _, r in deploys)

    events = [dict(project=d["project"], time=_t(d["time"]), kind=f"deploy_{r['verdict']}", text=str(d["builds"]))
              for d, r in deploys if r["verdict"] in ("ok", "fail")]
    events += [dict(project=p, time=_t(t), kind="scan",
                    text=", ".join(short(x["signature"], x["line"], 60)
                                   for _, x in pd.concat([r["new"], r["spike"]]).head(2).iterrows()))
               for p, t, r in findings]
    events += [dict(project=a["project"], time=_t(a["start"]), kind="traffic", text=describe(a))
               for _, a in traffic_alerts.iterrows()]

    out_deploys = []
    for d, r in sorted(deploys, key=lambda x: x[0]["time"], reverse=True):
        n = lambda k: len(r.get(k, []))
        summary = ", ".join(s for s in (f"{n('new')} new" if n("new") else "", f"{n('spike')} increased" if n("spike") else "",
                                        "abnormal traffic" if n("traffic") else "", r.get("reason", "")) if s) or "no changes"
        item = dict(time=_t(d["time"]), project=d["project"], builds=str(d["builds"]), signal=str(d.get("signal", "")),
                    verdict=r["verdict"], reason=r.get("reason", ""), summary=summary)
        if r["verdict"] == "fail":
            sigs = list(r.get("new", pd.DataFrame()).index) + list(r.get("spike", pd.DataFrame()).index)
            tr = r.get("traffic", pd.DataFrame())
            item.update(evidence=_evidence(r, short), errors=error_series(errors, d["project"], d["time"], sigs),
                        traffic=traffic_series(scored, tr.iloc[0], hours=3) if len(tr) else None)
        out_deploys.append(item)

    weight = lambda f: int(f[2]["new"]["hits"].sum() + f[2]["spike"]["hits"].sum())
    ranked = sorted(findings, key=weight, reverse=True)
    out_findings = [dict(project=p, time=_t(t), hits=weight((p, t, r)), evidence=_evidence(r, short),
                         errors=error_series(errors, p, t, list(r["new"].index) + list(r["spike"].index)))
                    for p, t, r in ranked[:MAX_CARDS]]
    more = [dict(project=p, time=_t(t), hits=weight((p, t, r)),
                 text=short(*pd.concat([r["new"], r["spike"]]).iloc[0][["signature", "line"]], 140))
            for p, t, r in sorted(ranked[MAX_CARDS:], key=lambda f: f[1], reverse=True)]

    out_traffic = [dict(project=a["project"], group=str(a["group"]), source=str(a["source"]), severity=str(a["severity"]),
                        text=describe(a), start=_t(a["start"]), end=_t(a["end"]), hosts=str(a["host_list"]),
                        chart=traffic_series(scored, a))
                   for _, a in traffic_alerts.drop_duplicates("series").head(8).iterrows()] if len(traffic_alerts) else []

    return {
        "meta": dict(env=meta["env"], period=meta["period"], start=_t(meta["start"]), end=_t(meta["end"]),
                     source=meta["source"], traffic_note=meta.get("traffic_note", ""), notes=list(meta.get("notes", []))),
        "summary": dict(deploys=len(deploys), checked=n_checked, failed=n_fail, findings=len(findings),
                        traffic=len(traffic_alerts)),
        "events": events, "deploys": out_deploys, "findings": out_findings, "more_findings": more,
        "traffic": out_traffic,
    }

"""Self-contained HTML report for the demo (no external assets; open it in any browser)."""
import html
import json

import numpy as np
import pandas as pd

from log_anomaly.incidents import METRIC_LABEL, describe, fmt

LOCAL_TZ = "America/New_York"

CSS = """
.viz-root{color-scheme:light;--surface-1:#fcfcfb;--surface-2:#f4f3f0;--grid:#e6e5e1;--text-primary:#0b0b0b;
--text-secondary:#52514e;--text-muted:#6f6e69;--series-1:#2a78d6;--band:rgba(42,120,214,.12);--window:rgba(208,59,59,.07);
--critical:#d03b3b;--good:#0ca30c;--warning:#fab219;--serious:#ec835a;--card:#ffffff;--border:#e6e5e1}
@media (prefers-color-scheme:dark){:root:where(:not([data-theme="light"])) .viz-root{color-scheme:dark;--surface-1:#1a1a19;
--surface-2:#232321;--grid:#383835;--text-primary:#f0efec;--text-secondary:#c3c2b7;--text-muted:#a09f97;--series-1:#3987e5;
--band:rgba(57,135,229,.18);--window:rgba(208,59,59,.14);--card:#232321;--border:#383835}}
*{box-sizing:border-box}body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
.viz-root{background:var(--surface-1);color:var(--text-primary);padding:32px;max-width:1180px;margin:0 auto;line-height:1.45}
h1{font-size:28px;margin:0 0 4px}h2{font-size:19px;margin:36px 0 12px}h3{font-size:15px;margin:0}
.sub{color:var(--text-secondary);margin:0 0 20px}.muted{color:var(--text-muted);font-size:13px}
.tiles{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}
.tile{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:16px}
.tile .label{color:var(--text-secondary);font-size:13px}.tile .value{font-size:30px;font-weight:600;margin-top:4px}
.tile .note{color:var(--text-muted);font-size:12px;margin-top:2px}
.hero{font-size:52px;font-weight:600}
table{border-collapse:collapse;width:100%;font-size:14px}th,td{text-align:left;padding:7px 10px;border-bottom:1px solid var(--grid)}
th{color:var(--text-secondary);font-weight:500}td.num{text-align:right;font-variant-numeric:tabular-nums}
.bar{height:10px;border-radius:0 4px 4px 0;background:var(--series-1)}
.inc{background:var(--card);border:1px solid var(--border);border-radius:10px;padding:16px;margin-bottom:14px}
.inc .head{display:flex;justify-content:space-between;gap:12px;align-items:baseline;flex-wrap:wrap}
.badge{display:inline-flex;gap:5px;align-items:center;font-size:12px;font-weight:600;padding:2px 8px;border-radius:999px;
border:1px solid var(--border);color:var(--text-primary)}
.dot{width:8px;height:8px;border-radius:50%;display:inline-block}
svg text{fill:var(--text-muted);font-size:11px}
.legend{display:flex;gap:16px;font-size:12px;color:var(--text-secondary);margin-top:6px;flex-wrap:wrap}
.legend span{display:inline-flex;align-items:center;gap:6px}
.sw{width:14px;height:10px;border-radius:2px;display:inline-block}
#tip{position:fixed;pointer-events:none;background:var(--card);border:1px solid var(--border);border-radius:8px;
padding:8px 10px;font-size:12px;box-shadow:0 4px 14px rgba(0,0,0,.12);display:none;z-index:10;color:var(--text-primary)}
.teams{max-width:560px;background:var(--card);border:1px solid var(--border);border-left:4px solid #6264a7;border-radius:8px;padding:16px}
.teams .t{font-weight:700;font-size:17px;margin-bottom:8px}.teams .item{border-top:1px solid var(--grid);padding:8px 0}
.teams .facts{display:grid;grid-template-columns:80px 1fr;font-size:13px;color:var(--text-secondary);gap:2px 8px;margin-top:4px}
.teams .btn{display:inline-block;margin-top:10px;border:1px solid var(--border);border-radius:6px;padding:5px 12px;font-size:13px}
details pre{background:var(--surface-2);padding:12px;border-radius:8px;overflow:auto;font-size:12px}
ul{padding-left:20px}li{margin:4px 0}
"""

JS = """
const tip=document.getElementById('tip');
document.querySelectorAll('[data-tip]').forEach(el=>{
 el.addEventListener('mousemove',e=>{tip.innerHTML=el.dataset.tip;tip.style.display='block';
  tip.style.left=Math.min(e.clientX+14,window.innerWidth-260)+'px';tip.style.top=(e.clientY+14)+'px'});
 el.addEventListener('mouseleave',()=>tip.style.display='none');});
"""

SEV = {"high": ("var(--critical)", "▲ High"), "medium": ("var(--serious)", "● Medium"), "low": ("var(--warning)", "○ Low")}


def _esc(s):
    return html.escape(str(s))


def _nice_max(v):
    if v <= 0:
        return 1
    p = 10 ** np.floor(np.log10(v))
    for m in (1, 2, 2.5, 5, 10):
        if m * p >= v:
            return m * p
    return 10 * p


def incident_chart(scored, inc, hours=6, w=1080, h=230):
    """Actual values (dots, one per host and 5-min slice) against the learned normal range (band)."""
    lo_t, hi_t = inc["start"] - pd.Timedelta(hours=hours), inc["end"] + pd.Timedelta(hours=hours)
    # don't draw empty space beyond the data we have (short exports)
    lo_t, hi_t = max(lo_t, scored["t"].min()), min(hi_t, scored["t"].max() + pd.Timedelta("5min"))
    d = scored[(scored["series"] == inc["series"]) & (scored["t"] >= lo_t) & (scored["t"] <= hi_t)]
    band = d.groupby("t")[["expected_lo", "expected", "expected_hi"]].median()
    # fill the band on a regular grid so it is continuous even where the sampled export has gaps
    grid = pd.date_range(lo_t.floor("5min"), hi_t, freq="5min")
    band = band.reindex(grid).interpolate(limit_direction="both")
    metric = inc["metric"]
    ymax = _nice_max(max(d["value"].max(), band["expected_hi"].max()) * 1.08)
    if metric.startswith("rate"):
        ymax = min(ymax, 1.0)   # a rate never exceeds 100%
    L, R, T, B = 64, 12, 10, 26
    pw, ph = w - L - R, h - T - B
    span = (hi_t - lo_t).total_seconds()
    x = lambda t: L + (t - lo_t).total_seconds() / span * pw
    y = lambda v: T + ph - min(v, ymax) / ymax * ph
    parts = [f'<svg viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="{_esc(METRIC_LABEL[metric])} around the incident">']
    # incident window
    parts.append(f'<rect x="{x(inc["start"]):.1f}" y="{T}" width="{max(x(inc["end"]) - x(inc["start"]), 3):.1f}" '
                 f'height="{ph}" fill="var(--window)"/>')
    # gridlines + y ticks
    for i in range(5):
        v = ymax * i / 4
        yy = y(v)
        parts.append(f'<line x1="{L}" x2="{w - R}" y1="{yy:.1f}" y2="{yy:.1f}" stroke="var(--grid)" stroke-width="1"/>')
        parts.append(f'<text x="{L - 8}" y="{yy + 4:.1f}" text-anchor="end">{_esc(fmt(metric, v))}</text>')
    # x ticks every 2 hours (local time)
    step = next(s for s in ("10min", "15min", "30min", "1h", "2h", "6h")
                if span / pd.Timedelta(s).total_seconds() <= 8)
    t = lo_t.ceil(step)
    while t <= hi_t:
        if x(t) > w - R - 30:   # a label this close to the edge would be clipped
            break
        parts.append(f'<text x="{x(t):.1f}" y="{h - 6}" text-anchor="middle">'
                     f'{t.tz_convert(LOCAL_TZ).strftime("%a %H:%M")}</text>')
        t += pd.Timedelta(step)
    # expected band + median line
    top = " ".join(f"{x(t):.1f},{y(v):.1f}" for t, v in band["expected_hi"].items())
    bot = " ".join(f"{x(t):.1f},{y(v):.1f}" for t, v in band["expected_lo"][::-1].items())
    parts.append(f'<polygon points="{top} {bot}" fill="var(--band)"/>')
    med = " ".join(f"{x(t):.1f},{y(v):.1f}" for t, v in band["expected"].items())
    parts.append(f'<polyline points="{med}" fill="none" stroke="var(--series-1)" stroke-opacity=".55" stroke-width="1.5"/>')
    # actual values
    for _, r in d.sort_values("is_anomaly").iterrows():
        color = "var(--critical)" if r["is_anomaly"] else "var(--series-1)"
        tipt = (f"<b>{_esc(r['host'])}</b><br>{r['t'].tz_convert(LOCAL_TZ).strftime('%a %b %d %H:%M')}<br>"
                f"Actual: <b>{_esc(fmt(metric, r['value']))}</b><br>Normal: {_esc(fmt(metric, r['expected']))} "
                f"({_esc(fmt(metric, r['expected_lo']))}–{_esc(fmt(metric, r['expected_hi']))})"
                + ("<br><b>Anomalous</b>" if r["is_anomaly"] else ""))
        parts.append(f'<circle cx="{x(r["t"]):.1f}" cy="{y(r["value"]):.1f}" r="4.5" fill="{color}" '
                     f'stroke="var(--surface-1)" stroke-width="2" data-tip="{_esc(tipt)}"/>')
    parts.append("</svg>")
    legend = ('<div class="legend"><span><i class="sw" style="background:var(--band)"></i>Normal range learned by the model</span>'
              '<span><i class="dot" style="background:var(--series-1)"></i>Actual (one dot per host)</span>'
              '<span><i class="dot" style="background:var(--critical)"></i>Flagged as anomalous</span>'
              '<span><i class="sw" style="background:var(--window)"></i>Incident window</span></div>')
    return "".join(parts) + legend


def teams_preview(card):
    c = card["attachments"][0]["content"]["body"]
    out = [f'<div class="teams"><div class="t">{_esc(c[0]["text"])}</div>']
    i = 1
    if i < len(c) and c[i].get("isSubtle"):
        out.append(f'<div class="muted">{_esc(c[i]["text"])}</div>')
        i += 1
    while i < len(c):
        head, text, facts = c[i], c[i + 1], c[i + 2]
        f = "".join(f"<div>{_esc(x['title'])}</div><div>{_esc(x['value'])}</div>" for x in facts["facts"])
        out.append(f'<div class="item"><div>{head["text"].replace("**", "<b>", 1).replace("**", "</b>", 1)}</div>'
                   f'<div>{_esc(text["text"])}</div><div class="facts">{f}</div></div>')
        i += 3
    out.append('<span class="btn">Open in Sumo Logic</span></div>')
    return "".join(out)


def build(path, *, summary, recall_by, incidents, alerts, scored, card, top_n=6):
    s = summary
    per_series = alerts["series"].value_counts()
    tiles = [
        ("Projects monitored", s["projects"], f'{s["series"]} metric series learned'),
        ("Simulated failures caught", f'{s["recall"]:.0%}', f'{s["planted"]} planted in a week the model never saw'),
        ("Teams alerts per day", f'{s["alerts_per_day"]:.1f}', "high severity, repeats grouped; medium goes to a daily digest"),
        ("Training time", f'{s["train_seconds"]:.0f} s', "monthly retraining, no GPU"),
    ]
    tiles_html = "".join(f'<div class="tile"><div class="label">{_esc(a)}</div><div class="value">{_esc(b)}</div>'
                         f'<div class="note">{_esc(c)}</div></div>' for a, b, c in tiles)

    rows = "".join(
        f'<tr><td>{_esc(k)}</td><td class="num">{int(r["sum"])}/{int(r["count"])}</td>'
        f'<td style="width:45%"><div class="bar" style="width:{100 * r["recall"]:.0f}%" '
        f'data-tip="{_esc(k)}: {r["recall"]:.0%} detected"></div></td><td class="num">{r["recall"]:.0%}</td></tr>'
        for k, r in recall_by.sort_values("recall", ascending=False).iterrows())

    inc_html = []
    featured = alerts.drop_duplicates("series").head(top_n)
    for _, r in featured.iterrows():
        col, lab = SEV[str(r["severity"])]
        when = (f'{r["start"].tz_convert(LOCAL_TZ).strftime("%a %b %d, %H:%M")}–'
                f'{r["end"].tz_convert(LOCAL_TZ).strftime("%H:%M")}')
        inc_html.append(
            f'<div class="inc"><div class="head"><h3>{_esc(r["project"])} · {_esc(r["group"])} '
            f'<span class="muted">({_esc(r["source"])})</span></h3>'
            f'<span class="badge"><i class="dot" style="background:{col}"></i>{lab}</span></div>'
            f'<div>{_esc(describe(r))}</div><div class="muted">{when} · hosts: {_esc(r["host_list"])}'
            f'{" · " + str(r["occurrences"]) + " bursts in this alert" if r["occurrences"] > 1 else ""}'
            f'{" · " + str(per_series[r["series"]]) + " alerts this week" if per_series[r["series"]] > 1 else ""}</div>'
            f'{incident_chart(scored, r)}</div>')

    table = "".join(
        f'<tr><td>{_esc(SEV[str(r["severity"])][1])}</td><td>{_esc(r["project"])}</td>'
        f'<td>{_esc(METRIC_LABEL[r["metric"]])}</td>'
        f'<td>{r["start"].tz_convert(LOCAL_TZ).strftime("%a %b %d %H:%M")}</td>'
        f'<td class="num">{_esc(fmt(r["metric"], r["value"]))}</td>'
        f'<td class="num">{_esc(fmt(r["metric"], r["expected"]))}</td></tr>'
        for _, r in alerts.iterrows())

    doc = f"""<!doctype html><html><head><meta charset="utf-8"><title>Log anomaly detection – demo</title>
<style>{CSS}</style></head><body><div class="viz-root">
<h1>Log anomaly detection – demo</h1>
<p class="sub">Trained on {s["train_range"]} · tested on {s["test_range"]} (a week the model never saw) ·
Apache, Nginx and PHP application logs from Sumo Logic</p>
<div class="tiles">{tiles_html}</div>

<h2>How it works</h2>
<ul>
<li>Sumo Logic aggregates the logs every 5 minutes (requests, 4xx/5xx errors, latency, ERROR lines). No raw logs are moved.</li>
<li>The model learns the <b>normal range of every project, app and metric for each time of day and day of week</b>.
One model covers all projects; new projects are picked up at the next monthly retraining.</li>
<li>A value far outside that range, or several moderate excursions within 20 minutes, becomes an incident.
Incidents are ranked by severity and sent to Microsoft Teams.</li>
</ul>

<h2>Does it catch real failures?</h2>
<p class="muted">We planted {s["planted"]} realistic failures in the test week and checked how many the model flagged.</p>
<table><tr><th>Simulated failure</th><th class="num">Caught</th><th></th><th class="num">Rate</th></tr>{rows}</table>

<h2>What it found in the real test week</h2>
<p class="muted">{len(incidents)} anomalous bursts, grouped into {len(alerts)} alerts ({s["by_sev"]}).
The {len(featured)} most severe, one per service and metric:</p>
{"".join(inc_html)}

<h2>What the Teams alert looks like</h2>
{teams_preview(card)}
<details><summary class="muted">Adaptive Card JSON</summary><pre>{_esc(json.dumps(card, indent=2, ensure_ascii=False))}</pre></details>

<h2>All alerts in the test week</h2>
<table><tr><th>Severity</th><th>Project</th><th>Metric</th><th>Start</th><th class="num">Value</th><th class="num">Normal</th></tr>
{table}</table>

<h2>Limits of this demo and next steps</h2>
<ul>
<li><b>Sample data.</b> The Sumo UI export caps at 100,000 rows, so this demo uses about 6% of October's rows
(rows are missing at random). With the Sumo API key we get complete data, which should raise detection
(especially traffic drops) and add host-level checks.</li>
<li><b>One month of history.</b> Production will use 6 months, retrained every month.</li>
<li><b>Coverage.</b> 3 of 5 log types. The other two (application log levels and volume per source: rabbitmq,
windows apps, receivers...) need the API because they are too large to export by hand.</li>
<li><b>Feedback.</b> “Useful / false alarm” buttons in Teams will be used to tune severity per team.</li>
<li><b>Production.</b> AWS: scoring every 5 minutes, monthly retraining, models in S3, credentials in Secrets Manager.</li>
</ul>
<div id="tip"></div></div><script>{JS}</script></body></html>"""
    with open(path, "w") as f:
        f.write(doc)


def build_score(path, *, meta, alerts, scored, card, top_n=8):
    """Report for scoring any export with an already-trained model (no simulated failures)."""
    per_series = alerts["series"].value_counts() if len(alerts) else pd.Series(dtype=int)
    sev = alerts["severity"].astype(str).value_counts() if len(alerts) else pd.Series(dtype=int)
    tiles = [
        ("Period analyzed", meta["period"], f'{meta["rows"]:,} data points'),
        ("Projects", meta["projects"], f'{meta["hosts"]} hosts'),
        ("Alerts", len(alerts), ", ".join(f"{v} {k}" for k, v in sev.items()) or "nothing abnormal"),
        ("Model", meta["model_period"], "training period"),
    ]
    tiles_html = "".join(f'<div class="tile"><div class="label">{_esc(a)}</div><div class="value">{_esc(b)}</div>'
                         f'<div class="note">{_esc(c)}</div></div>' for a, b, c in tiles)
    cards = []
    for _, r in alerts.drop_duplicates("series").head(top_n).iterrows():
        col, lab = SEV[str(r["severity"])]
        when = (f'{r["start"].tz_convert(LOCAL_TZ).strftime("%a %b %d, %H:%M")}–'
                f'{r["end"].tz_convert(LOCAL_TZ).strftime("%H:%M")}')
        cards.append(
            f'<div class="inc"><div class="head"><h3>{_esc(r["project"])} · {_esc(r["group"])} '
            f'<span class="muted">({_esc(r["source"])})</span></h3>'
            f'<span class="badge"><i class="dot" style="background:{col}"></i>{lab}</span></div>'
            f'<div>{_esc(describe(r))}</div><div class="muted">{when} · hosts: {_esc(r["host_list"])}</div>'
            f'{incident_chart(scored, r)}</div>')
    table = "".join(
        f'<tr><td>{_esc(SEV[str(r["severity"])][1])}</td><td>{_esc(r["project"])}</td>'
        f'<td>{_esc(METRIC_LABEL[r["metric"]])}</td>'
        f'<td>{r["start"].tz_convert(LOCAL_TZ).strftime("%a %b %d %H:%M")}</td>'
        f'<td class="num">{_esc(fmt(r["metric"], r["value"]))}</td>'
        f'<td class="num">{_esc(fmt(r["metric"], r["expected"]))}</td></tr>'
        for _, r in alerts.iterrows())
    notes = "".join(f"<li>{_esc(n)}</li>" for n in meta.get("notes", []))
    body = (f'<p class="muted">Nothing abnormal in this period.</p>' if alerts.empty else
            "".join(cards) + "<h2>What the Teams alert looks like</h2>" + teams_preview(card)
            + "<h2>All alerts</h2><table><tr><th>Severity</th><th>Project</th><th>Metric</th><th>Start</th>"
              f'<th class="num">Value</th><th class="num">Normal</th></tr>{table}</table>')
    doc = f"""<!doctype html><html><head><meta charset="utf-8"><title>Log anomaly report – {_esc(meta["period"])}</title>
<style>{CSS}</style></head><body><div class="viz-root">
<h1>Log anomaly report</h1>
<p class="sub">{_esc(meta["source"])}</p>
<div class="tiles">{tiles_html}</div>
<h2>Alerts</h2>
{body}
{f'<h2>Notes</h2><ul>{notes}</ul>' if notes else ''}
<div id="tip"></div></div><script>{JS}</script></body></html>"""
    with open(path, "w") as f:
        f.write(doc)


# ---------------------------------------------------------------------------------------------------------------
# Monitor report (python -m log_anomaly.monitor): deploys checked, new errors outside deploys, traffic anomalies.
# Times of deploys and error slices are naive local time (America/New_York); traffic times are tz-aware UTC.

VERDICT = {"fail": ("var(--critical)", "✖ Problems"), "ok": ("var(--good)", "✔ OK"),
           "skip": ("var(--text-muted)", "– No data"), "pending": ("var(--warning)", "◷ In progress")}
MONITOR_CSS = """
.bars rect.hit{fill:transparent}.bars rect.hit:hover+rect{opacity:.8}
details.inc summary{cursor:pointer;list-style:none}details.inc summary::-webkit-details-marker{display:none}
.ev{font-size:14px;margin:4px 0}.ev b{font-variant-numeric:tabular-nums}
.tag{display:inline-block;font-size:11px;font-weight:600;padding:1px 6px;border-radius:4px;border:1px solid var(--border);
margin-right:6px;color:var(--text-primary)}
.badge{white-space:nowrap}
.warnbox{border:1px solid var(--warning);border-radius:10px;padding:12px 16px;margin:16px 0}.warnbox ul{margin:6px 0 0;padding-left:20px}
.sig{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-size:12px;color:var(--text-secondary);word-break:break-word}
"""


def _local(ts):
    """tz-aware -> naive local; naive stays as is."""
    ts = pd.Timestamp(ts)
    return ts.tz_convert(LOCAL_TZ).tz_localize(None) if ts.tzinfo else ts


def error_chart(errors, project, mark, sigs=(), before="3h", after="75min", w=1080, h=170):
    """Errors per 15-min slice around a moment (deploy or first sighting): all errors of the project (blue) and the
    flagged signatures (critical) stacked on top, with the moment marked."""
    lo, hi = mark - pd.Timedelta(before), mark + pd.Timedelta(after)
    e = errors[(errors["project"] == project) & (errors["t"] >= lo.floor("15min")) & (errors["t"] < hi)]
    grid = pd.date_range(lo.floor("15min"), hi, freq="15min", inclusive="left")
    flagged = e[e["sig"].isin(sigs)].groupby("t")["hits"].sum().reindex(grid, fill_value=0)
    rest = e[~e["sig"].isin(sigs)].groupby("t")["hits"].sum().reindex(grid, fill_value=0)
    ymax = _nice_max(max((flagged + rest).max(), 1) * 1.1)
    L, R, T, B = 64, 12, 10, 24
    pw, ph = w - L - R, h - T - B
    bw = pw / len(grid)
    y = lambda v: T + ph - v / ymax * ph
    p = [f'<svg viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="{_esc(project)} errors every 15 minutes">']
    for i in range(3):
        v = ymax * i / 2
        p.append(f'<line x1="{L}" x2="{w - R}" y1="{y(v):.1f}" y2="{y(v):.1f}" stroke="var(--grid)"/>'
                 f'<text x="{L - 8}" y="{y(v) + 4:.1f}" text-anchor="end">{v:,.0f}</text>')
    p.append('<g class="bars">')
    for i, t in enumerate(grid):
        x0, f, r = L + i * bw + 1, flagged[t], rest[t]
        tip = (f"<b>{t:%a %b %d %H:%M}</b><br>Errors: <b>{f + r:,}</b>"
               + (f"<br>Flagged: <b>{f:,}</b>" if f else ""))
        # stacked: blue (other errors) at the bottom, flagged on top, 2px surface gap between segments
        if r:
            p.append(f'<rect x="{x0:.1f}" y="{y(r):.1f}" width="{bw - 2:.1f}" height="{max(ph + T - y(r), 1):.1f}" '
                     f'rx="2" fill="var(--series-1)" fill-opacity=".55"/>')
        if f:
            top = y(r + f)
            p.append(f'<rect x="{x0:.1f}" y="{top:.1f}" width="{bw - 2:.1f}" height="{max(y(r) - top - (2 if r else 0), 1):.1f}" '
                     f'rx="2" fill="var(--critical)"/>')
        p.append(f'<rect class="hit" x="{x0 - 1:.1f}" y="{T}" width="{bw:.1f}" height="{ph}" data-tip="{_esc(tip)}"/>')
    p.append('</g>')
    mx = L + (mark - grid[0]).total_seconds() / (grid[-1] + pd.Timedelta("15min") - grid[0]).total_seconds() * pw
    p.append(f'<line x1="{mx:.1f}" x2="{mx:.1f}" y1="{T}" y2="{T + ph}" stroke="var(--text-primary)" stroke-width="2" '
             f'stroke-dasharray="4 3"/><text x="{mx + 4:.1f}" y="{T + 11}" style="fill:var(--text-primary)">{mark:%H:%M}</text>')
    for i, t in enumerate(grid):
        if t.minute == 0:
            p.append(f'<text x="{L + i * bw:.1f}" y="{h - 6}" text-anchor="middle">{t:%H:%M}</text>')
    p.append("</svg>")
    legend = ('<div class="legend"><span><i class="sw" style="background:var(--series-1);opacity:.55"></i>Other errors</span>'
              + ('<span><i class="sw" style="background:var(--critical)"></i>Flagged errors (new or increased)</span>' if len(sigs) else "")
              + '<span><i class="sw" style="background:none;border-top:2px dashed var(--text-primary);height:0"></i>Deploy / start</span></div>')
    return "".join(p) + legend


def timeline_chart(events, start, end, w=1080):
    """One row per project; one marker per event (deploy OK / deploy with problems / new errors / traffic)."""
    if events.empty:
        return '<p class="muted">No events in the period.</p>'
    kinds = {"deploy_ok": ("var(--good)", "circle", "Deploy OK"),
             "deploy_fail": ("var(--critical)", "diamond", "Deploy with problems"),
             "deploy_skip": ("var(--text-muted)", "circle", "Deploy without data to check"),
             "scan": ("var(--serious)", "triangle", "New errors outside a deploy"),
             "traffic": ("var(--warning)", "square", "Abnormal traffic")}
    projects = sorted(events["project"].unique())
    L, R, T, rh = 170, 16, 8, 28
    h = T + rh * len(projects) + 26
    span = max((end - start).total_seconds(), 1)
    x = lambda t: L + (t - start).total_seconds() / span * (w - L - R)
    p = [f'<svg viewBox="0 0 {w} {h}" width="100%" role="img" aria-label="Timeline of events per project">']
    for i, pr in enumerate(projects):
        yy = T + i * rh + rh / 2
        p.append(f'<line x1="{L}" x2="{w - R}" y1="{yy}" y2="{yy}" stroke="var(--grid)"/>'
                 f'<text x="{L - 10}" y="{yy + 4}" text-anchor="end" style="fill:var(--text-secondary);font-size:12px">{_esc(pr)}</text>')
    days = pd.date_range(start.normalize() + pd.Timedelta("1D"), end, freq="1D")
    step = max(1, len(days) // 10)
    for d in days[::step]:
        p.append(f'<line x1="{x(d):.1f}" x2="{x(d):.1f}" y1="{T}" y2="{h - 22}" stroke="var(--grid)"/>'
                 f'<text x="{x(d):.1f}" y="{h - 6}" text-anchor="middle">{d:%a %b %d}</text>')
    if len(days) == 0:
        for t in pd.date_range(start.ceil("1h"), end, freq="1h")[::max(1, int(span // 3600 // 8) or 1)]:
            p.append(f'<text x="{x(t):.1f}" y="{h - 6}" text-anchor="middle">{t:%H:%M}</text>')
    order = {"scan": 0, "traffic": 1, "deploy_skip": 2, "deploy_ok": 3, "deploy_fail": 4}   # deploys drawn on top
    for _, ev in events.assign(o=events["kind"].map(order)).sort_values("o").iterrows():
        col, shape, label = kinds[ev["kind"]]
        cx, cy = x(ev["time"]), T + projects.index(ev["project"]) * rh + rh / 2
        tip = f"<b>{_esc(ev['project'])}</b><br>{ev['time']:%a %b %d %H:%M}<br>{_esc(label)}<br>{_esc(ev['text'])}"
        a = 6
        if shape == "circle":
            m = f'<circle cx="{cx:.1f}" cy="{cy}" r="{a}"'
        elif shape == "square":
            m = f'<rect x="{cx - a:.1f}" y="{cy - a}" width="{2 * a}" height="{2 * a}" rx="2"'
        elif shape == "diamond":
            m = f'<polygon points="{cx:.1f},{cy - a - 1} {cx + a + 1:.1f},{cy} {cx:.1f},{cy + a + 1} {cx - a - 1:.1f},{cy}"'
        else:
            m = f'<polygon points="{cx:.1f},{cy - a - 1} {cx + a + 1:.1f},{cy + a} {cx - a - 1:.1f},{cy + a}"'
        p.append(f'{m} fill="{col}" stroke="var(--surface-1)" stroke-width="2" data-tip="{_esc(tip)}"/>')
    p.append("</svg>")
    used = [k for k in kinds if k in set(events["kind"])]
    shapes = {"circle": "border-radius:50%", "square": "border-radius:2px", "diamond": "transform:rotate(45deg)",
              "triangle": "clip-path:polygon(50% 0,100% 100%,0 100%)"}
    legend = '<div class="legend">' + "".join(
        f'<span><i class="sw" style="width:11px;height:11px;background:{kinds[k][0]};{shapes[kinds[k][1]]}"></i>{kinds[k][2]}</span>'
        for k in used) + "</div>"
    return "".join(p) + legend


def _evidence(r, errors_short):
    out = []
    for _, x in r.get("new", pd.DataFrame()).head(6).iterrows():
        out.append(f'<div class="ev"><span class="tag">NEW</span><b>x{x["hits"]:,}</b> on {x["hosts"]} host(s)'
                   f'<div class="sig">{_esc(errors_short(x["signature"], x["line"], 300))}</div></div>')
    for _, x in r.get("spike", pd.DataFrame()).head(6).iterrows():
        out.append(f'<div class="ev"><span class="tag">UP</span><b>x{x["hits"]:,}</b> (normal ≈ {x["usual"]:.0f})'
                   f'<div class="sig">{_esc(errors_short(x["signature"], x["line"], 300))}</div></div>')
    for _, x in r.get("traffic", pd.DataFrame()).head(4).iterrows():
        out.append(f'<div class="ev"><span class="tag">TRAFFIC</span>{_esc(x["group"])} ({_esc(x["source"])}): '
                   f'{_esc(describe(x))}</div>')
    for _, x in r.get("gone", pd.DataFrame()).head(3).iterrows():
        out.append(f'<div class="ev"><span class="tag">GONE</span>before ≈ {x["usual"]:.0f}'
                   f'<div class="sig">{_esc(errors_short(x["signature"], x["line"], 200))}</div></div>')
    return "".join(out)


MAX_CARDS = 12


def build_monitor(path, *, meta, deploys, findings, traffic_alerts, scored, errors, errors_short):
    """deploys: [(deploy row, result)], findings: [(project, time, result)] new errors outside deploys,
    traffic_alerts: alerts outside deploy windows (incidents.to_alerts), scored: model output or None,
    errors: loaded error slices or None, errors_short: deploy_check.short (signature -> readable text)."""
    n_fail = sum(r["verdict"] == "fail" for _, r in deploys)
    n_checked = sum(r["verdict"] in ("ok", "fail") for _, r in deploys)
    tiles = [("Period", meta["period"], meta["env"].upper()),
             ("Deploys checked", n_checked, (f"{n_fail} with problems" if n_fail else "none with problems")
              + (f" · {len(deploys) - n_checked} without data" if len(deploys) > n_checked else "")),
             ("New errors outside deploys", len(findings), "moments with new or increased errors"),
             ("Abnormal traffic", len(traffic_alerts), meta.get("traffic_note", "traffic model"))]
    tiles_html = "".join(f'<div class="tile"><div class="label">{_esc(a)}</div><div class="value">{_esc(b)}</div>'
                         f'<div class="note">{_esc(c)}</div></div>' for a, b, c in tiles)

    ev = [dict(project=d["project"], time=d["time"], kind=f"deploy_{r['verdict']}", text=str(d["builds"]))
          for d, r in deploys if r["verdict"] in ("ok", "fail")]
    ev += [dict(project=p, time=t, kind="scan", text=", ".join(errors_short(x["signature"], x["line"], 60)
                                                            for _, x in pd.concat([r["new"], r["spike"]]).head(2).iterrows()))
           for p, t, r in findings]
    ev += [dict(project=a["project"], time=_local(a["start"]), kind="traffic", text=describe(a))
           for _, a in traffic_alerts.iterrows()]
    timeline = timeline_chart(pd.DataFrame(ev, columns=["project", "time", "kind", "text"]), meta["start"], meta["end"])

    rows, skipped, cards = [], [], []
    for d, r in sorted(deploys, key=lambda x: x[0]["time"], reverse=True):
        if r["verdict"] in ("skip", "pending"):
            skipped.append(f'<tr><td>{d["time"]:%a %b %d %H:%M}</td><td>{_esc(d["project"])}</td>'
                           f'<td class="sig">{_esc(d["builds"])}</td><td>{_esc(r.get("reason", ""))}</td></tr>')
            continue
        col, lab = VERDICT[r["verdict"]]
        n = lambda k: len(r.get(k, []))
        summary = ", ".join(s for s in (f"{n('new')} new" if n("new") else "", f"{n('spike')} increased" if n("spike") else "",
                                        "abnormal traffic" if n("traffic") else "", r.get("reason", "")) if s) or "no changes"
        rows.append(f'<tr><td>{d["time"]:%a %b %d %H:%M}</td><td>{_esc(d["project"])}</td><td class="sig">{_esc(d["builds"])}</td>'
                    f'<td><span class="badge"><i class="dot" style="background:{col}"></i>{lab}</span></td><td>{_esc(summary)}</td></tr>')
        if r["verdict"] == "fail":
            sigs = list(r.get("new", pd.DataFrame()).index) + list(r.get("spike", pd.DataFrame()).index)
            chart = error_chart(errors, d["project"], d["time"], sigs) if errors is not None and d["project"] in set(errors["project"]) else ""
            tr = r.get("traffic", pd.DataFrame())
            tchart = incident_chart(scored, tr.iloc[0], hours=3) if scored is not None and len(tr) else ""
            cards.append(f'<div class="inc"><div class="head"><h3>{_esc(d["project"])} · deploy {_esc(d["builds"])}</h3>'
                         f'<span class="badge"><i class="dot" style="background:{col}"></i>{lab}</span></div>'
                         f'<div class="muted">{d["time"]:%a %b %d %H:%M} · signal: {_esc(d.get("signal", ""))}</div>'
                         f'{_evidence(r, errors_short)}{chart}{tchart}</div>')

    # the biggest first; the rest in a table (a long scan can find hundreds of moments)
    weight = lambda f: f[2]["new"]["hits"].sum() + f[2]["spike"]["hits"].sum()
    ranked = sorted(findings, key=weight, reverse=True)
    rest = "".join(
        f'<tr><td>{t:%a %b %d %H:%M}</td><td>{_esc(p)}</td><td class="num">{weight((p, t, r)):,}</td>'
        f'<td class="sig">{_esc(errors_short(*pd.concat([r["new"], r["spike"]]).iloc[0][["signature", "line"]], 140))}</td></tr>'
        for p, t, r in sorted(ranked[MAX_CARDS:], key=lambda f: f[1], reverse=True))
    scan_cards = []
    for p, t, r in ranked[:MAX_CARDS]:
        sigs = list(r["new"].index) + list(r["spike"].index)
        scan_cards.append(f'<div class="inc"><div class="head"><h3>{_esc(p)}</h3>'
                          f'<span class="badge"><i class="dot" style="background:var(--serious)"></i>▲ New errors</span></div>'
                          f'<div class="muted">since {t:%a %b %d %H:%M} · no deploy in the hour before</div>'
                          f'{_evidence(r, errors_short)}{error_chart(errors, p, t, sigs)}</div>')

    traffic_cards = []
    for _, a in traffic_alerts.drop_duplicates("series").head(8).iterrows():
        col, lab = SEV[str(a["severity"])]
        traffic_cards.append(f'<div class="inc"><div class="head"><h3>{_esc(a["project"])} · {_esc(a["group"])} '
                             f'<span class="muted">({_esc(a["source"])})</span></h3>'
                             f'<span class="badge"><i class="dot" style="background:{col}"></i>{lab}</span></div>'
                             f'<div>{_esc(describe(a))}</div><div class="muted">{_local(a["start"]):%a %b %d %H:%M}–'
                             f'{_local(a["end"]):%H:%M} · hosts: {_esc(a["host_list"])}</div>{incident_chart(scored, a)}</div>')

    notes = "".join(f"<li>{_esc(n)}</li>" for n in meta.get("notes", []))
    none = '<p class="muted">Nothing to report.</p>'
    doc = f"""<!doctype html><html lang="en"><head><meta charset="utf-8"><title>Log monitor – {_esc(meta["env"])} – {_esc(meta["period"])}</title>
<style>{CSS}{MONITOR_CSS}</style></head><body><div class="viz-root">
<h1>Log monitor · {_esc(meta["env"])}</h1>
<p class="sub">{_esc(meta["source"])}</p>
<div class="tiles">{tiles_html}</div>
{f'<div class="warnbox"><b>⚠ Check before reading</b><ul>{notes}</ul></div>' if notes else ''}
<h2>Timeline</h2>{timeline}
<h2>Deploys with problems</h2>{"".join(cards) or none}
<h2>New errors outside deploys</h2>{"".join(scan_cards) or none}
{f'<details><summary class="muted">{len(ranked) - MAX_CARDS} more (fewer occurrences)</summary><table><tr><th>Since</th><th>Project</th><th class="num">Hits</th><th>Main error</th></tr>{rest}</table></details>' if rest else ''}
<h2>Abnormal traffic (model)</h2>{"".join(traffic_cards) or '<p class="muted">' + _esc(meta.get("traffic_note", "Nothing to report.")) + '</p>'}
<h2>Deploys checked</h2>
{'<table><tr><th>Time</th><th>Project</th><th>Build</th><th>Result</th><th>Summary</th></tr>' + "".join(rows) + '</table>' if rows else none}
{f'<details><summary class="muted">{len(skipped)} deploys without enough data to check</summary><table><tr><th>Time</th><th>Project</th><th>Build</th><th>Reason</th></tr>{"".join(skipped)}</table></details>' if skipped else ''}
<div id="tip"></div></div><script>{JS}</script></body></html>"""
    with open(path, "w") as f:
        f.write(doc)

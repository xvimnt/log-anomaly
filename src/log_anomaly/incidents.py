"""Turn anomalous rows into incidents people can act on, and format them for Microsoft Teams."""
import json
import os
import urllib.request

import pandas as pd

GAP = pd.Timedelta("15min")   # anomalous rows closer than this belong to the same incident
STRONG_SCORE = 4.0            # a single 5-min slice is enough only if it is this far out

METRIC_LABEL = {
    "volume": "Traffic volume", "rate_4xx": "4xx error rate", "rate_5xx": "5xx error rate",
    "p95_ms": "Latency p95", "error_lines": "ERROR log lines",
}


def build_incidents(scored: pd.DataFrame) -> pd.DataFrame:
    a = scored[scored["is_anomaly"]].sort_values(["series", "t"])
    if a.empty:
        return pd.DataFrame()
    new = a.groupby("series")["t"].diff().gt(GAP) | a.groupby("series").cumcount().eq(0)
    a = a.assign(inc=new.cumsum())
    inc = a.groupby("inc").agg(
        series=("series", "first"), project=("project", "first"), group=("group", "first"),
        source=("source", "first"), metric=("metric", "first"), direction=("direction", "first"),
        start=("t", "min"), end=("t", "max"), slices=("t", "nunique"), hosts=("host", "nunique"),
        host_list=("host", lambda h: ", ".join(sorted(set(h)))),
        max_score=("score", "max"), worst_value=("value", "max"), min_value=("value", "min"),
        expected=("expected", "median"), expected_hi=("expected_hi", "median"),
        expected_lo=("expected_lo", "median"))
    inc["end"] = inc["end"] + pd.Timedelta("5min")
    # noise filter: one isolated slice must be very strong to count
    inc = inc[(inc["slices"] >= 2) | (inc["max_score"] >= STRONG_SCORE)]
    inc["value"] = inc["min_value"].where(inc["direction"] == "down", inc["worst_value"])
    inc["severity"] = pd.cut(inc["max_score"] * inc["slices"].clip(upper=6) ** 0.5,
                             [0, 4, 10, float("inf")], labels=["low", "medium", "high"])
    return inc.drop(columns=["worst_value", "min_value"]).sort_values("max_score", ascending=False).reset_index(drop=True)


COOLDOWN = pd.Timedelta("2h")   # same series again within this time -> same alert, counted


def to_alerts(incidents: pd.DataFrame) -> pd.DataFrame:
    """One alert per series per episode: repeats within COOLDOWN are folded in and counted,
    so a flapping service sends one Teams message, not one per 5-minute burst."""
    if incidents.empty:
        return incidents.assign(occurrences=[])
    inc = incidents.sort_values(["series", "start"]).copy()
    new = (inc.groupby("series")["start"].diff() > COOLDOWN) | inc.groupby("series").cumcount().eq(0)
    inc["episode"] = new.cumsum()
    sev_rank = {"low": 0, "medium": 1, "high": 2}
    inc["_rank"] = inc["severity"].astype(str).map(sev_rank)
    # keep the worst incident of each episode, extend its window to cover the episode
    worst = inc.sort_values(["_rank", "max_score"]).groupby("episode").tail(1).set_index("episode")
    agg = inc.groupby("episode").agg(ep_start=("start", "min"), ep_end=("end", "max"), occurrences=("start", "size"))
    a = worst.join(agg)
    a["start"], a["end"] = a["ep_start"], a["ep_end"]
    return (a.drop(columns=["ep_start", "ep_end"]).sort_values(["_rank", "max_score"], ascending=False)
             .drop(columns="_rank").reset_index(drop=True))


def fmt(metric, v):
    if metric.startswith("rate"):
        return f"{100 * v:.1f}%"
    if metric == "p95_ms":
        return f"{v / 1000:.1f} s" if v >= 1000 else f"{v:.0f} ms"
    return f"{v:,.0f}"


def describe(r) -> str:
    word = "dropped to" if r["direction"] == "down" else "rose to"
    return (f"{METRIC_LABEL[r['metric']]} {word} {fmt(r['metric'], r['value'])} "
            f"(normal for this time: {fmt(r['metric'], r['expected'])}, "
            f"range {fmt(r['metric'], r['expected_lo'])}–{fmt(r['metric'], r['expected_hi'])})")


def teams_card(incidents: pd.DataFrame, local_tz="America/New_York", max_items=5) -> dict:
    """Adaptive Card payload for a Teams Workflows webhook ('Post to a channel when a webhook request is received')."""
    items = []
    for _, r in incidents.head(max_items).iterrows():
        start = r["start"].tz_convert(local_tz).strftime("%b %d %H:%M")
        end = r["end"].tz_convert(local_tz).strftime("%H:%M")
        items += [
            {"type": "TextBlock", "text": f"**{r['project']}** · {r['group']} ({r['source']})",
             "wrap": True, "spacing": "Medium", "separator": True},
            {"type": "TextBlock", "text": describe(r), "wrap": True, "spacing": "None"},
            {"type": "FactSet", "spacing": "Small", "facts": [
                {"title": "When", "value": f"{start}–{end}" + (
                    f" ({r['occurrences']} bursts)" if r.get("occurrences", 1) > 1 else "")},
                {"title": "Severity", "value": str(r["severity"]).upper()},
                {"title": "Hosts", "value": r["host_list"][:120]},
            ]},
        ]
    card = {
        "type": "AdaptiveCard", "$schema": "http://adaptivecards.io/schemas/adaptive-card.json", "version": "1.4",
        "body": [{"type": "TextBlock", "size": "Large", "weight": "Bolder",
                  "text": f"⚠️ {len(incidents)} log anomal{'y' if len(incidents) == 1 else 'ies'} detected"},
                 *([{"type": "TextBlock", "isSubtle": True, "spacing": "None",
                     "text": f"Showing the {max_items} most severe"}] if len(incidents) > max_items else []),
                 *items],
        "actions": [{"type": "Action.OpenUrl", "title": "Open in Sumo Logic",
                     "url": "https://service.sumologic.com/"}],
    }
    return {"type": "message", "attachments": [
        {"contentType": "application/vnd.microsoft.card.adaptive", "content": card}]}


def send_to_teams(payload: dict, url: str = None):
    url = url or os.environ.get("TEAMS_WEBHOOK_URL")
    if not url:
        raise RuntimeError("TEAMS_WEBHOOK_URL is not set")
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.status

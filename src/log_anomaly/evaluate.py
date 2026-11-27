"""Measure detection with simulated incidents injected into held-out data.

We don't have labeled incidents yet, so we plant realistic failures in the test period and check whether
the model finds them: latency x6, 5xx errors +20 points, traffic drop to 10%, ERROR lines x10.
"""
import numpy as np
import pandas as pd

WINDOW = pd.Timedelta("30min")

SCENARIOS = {
    # name: (metric, transform in natural units, eligibility)
    "Latency x6":         ("p95_ms",      lambda v: v * 6,                         lambda s: s["value"].median() >= 50),
    "5xx errors +20 pts": ("rate_5xx",    lambda v: np.minimum(v + 0.20, 1.0),     lambda s: True),
    "Traffic drop to 10%": ("volume",     lambda v: v * 0.10,                      lambda s: s["value"].median() >= 200),
    "ERROR lines x10":    ("error_lines", lambda v: v * 10 + 100,                  lambda s: True),
}


def inject(test: pd.DataFrame, per_scenario=25, seed=7):
    """Returns (modified test data, list of planted incidents)."""
    rng = np.random.default_rng(seed)
    test = test.copy()
    planted = []
    t0, t1 = test["t"].min(), test["t"].max() - WINDOW
    for name, (metric, fn, eligible) in SCENARIOS.items():
        cands = [s for s, g in test[test["metric"] == metric].groupby("series") if eligible(g)]
        if not cands:
            continue
        n = 0
        tries = 0
        while n < per_scenario and tries < per_scenario * 20:
            tries += 1
            series = cands[rng.integers(len(cands))]
            start = t0 + pd.Timedelta(minutes=5 * int(rng.integers(int((t1 - t0) / pd.Timedelta("5min")))))
            m = (test["series"] == series) & (test["t"] >= start) & (test["t"] < start + WINDOW)
            if m.sum() == 0:      # no data for this series in that window (sampled export)
                continue
            test.loc[m, "value"] = fn(test.loc[m, "value"].to_numpy())
            planted.append(dict(scenario=name, series=series, start=start, end=start + WINDOW, rows=int(m.sum())))
            n += 1
    return test, pd.DataFrame(planted)


def match(planted: pd.DataFrame, incidents: pd.DataFrame):
    """A planted failure is detected if an incident on the same series overlaps its window."""
    hit = []
    for _, p in planted.iterrows():
        if incidents.empty:
            hit.append(False)
            continue
        c = incidents[(incidents["series"] == p["series"]) &
                      (incidents["start"] < p["end"] + pd.Timedelta("5min")) &
                      (incidents["end"] > p["start"] - pd.Timedelta("5min"))]
        hit.append(len(c) > 0)
    planted = planted.assign(detected=hit)
    by = planted.groupby("scenario")["detected"].agg(["sum", "count"])
    by["recall"] = by["sum"] / by["count"]
    return planted, by

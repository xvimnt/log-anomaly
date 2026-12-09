"""Quantile model: learns the normal range of every series by time of day and day of week.

One gradient-boosting model per metric and quantile (q05, q50, q95), shared by all projects. The series
(project | app group | source | metric) is a categorical feature, so the model scales to new projects
without one model per project. Retrain monthly on the latest window.

A row is anomalous when it falls outside the learned range by a wide margin AND the change is meaningful
in real units (see data.METRICS), so tiny absolute changes on quiet services don't page anyone.
"""
from dataclasses import dataclass, field
from pathlib import Path

import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor

from log_anomaly.data import METRICS, from_model_space, to_model_space

QUANTILES = (0.05, 0.5, 0.95)
FEATURES = ["series_code", "node", "hour", "dow", "weekend"]
NODE_METRICS = {"volume"}
SCORE_THRESHOLD = 1.5        # distance outside the band, in band-widths (one value is enough)
SUSTAINED_WINDOW = "20min"   # ... or several moderate excursions close together:
SUSTAINED_MIN_ROWS = 3       #     >= 3 out-of-range values (any host of the app) within 20 min
SUSTAINED_MIN_SLICES = 2     #     spread over >= 2 different 5-min slices
MIN_SPREAD = {True: 0.15, False: 0.01}   # floor on band width (log space / raw rates)
MIN_TRAIN_ROWS = 30          # series with less history are not scored (reported as "learning")


@dataclass
class AnomalyModel:
    models: dict = field(default_factory=dict)        # (metric, q) -> regressor
    series_codes: dict = field(default_factory=dict)  # metric -> {series: code}
    trained_on: tuple = None

    def fit(self, df: pd.DataFrame):
        self.trained_on = (str(df["t"].min()), str(df["t"].max()), len(df))
        for metric, g in df.groupby("metric"):
            counts = g["series"].value_counts()
            keep = counts[counts >= MIN_TRAIN_ROWS].index
            g = g[g["series"].isin(keep)]
            self.series_codes[metric] = {s: i for i, s in enumerate(sorted(keep))}
            X = self._X(g, metric)
            y = to_model_space(metric, g["value"].to_numpy())
            for q in QUANTILES:
                m = HistGradientBoostingRegressor(
                    loss="quantile", quantile=q, max_iter=300, learning_rate=0.08,
                    max_leaf_nodes=31, min_samples_leaf=40,
                    categorical_features=[0, 1], random_state=0)
                self.models[(metric, q)] = m.fit(X, y)
        return self

    def _X(self, g, metric):
        codes = g["series"].map(self.series_codes[metric])
        X = g[FEATURES[1:]].copy()
        if metric not in NODE_METRICS:
            X["node"] = 0   # per-node ranges only help where load balancing gives nodes different weights
        X.insert(0, "series_code", codes)
        return X.to_numpy(dtype=float)

    def score(self, df: pd.DataFrame) -> pd.DataFrame:
        """Adds expected range (natural units), score and is_anomaly to every scoreable row."""
        out = []
        for metric, g in df.groupby("metric"):
            if metric not in self.series_codes:
                continue
            g = g[g["series"].isin(self.series_codes[metric])].copy()
            if g.empty:
                continue
            X = self._X(g, metric)
            lo, med, hi = (self.models[(metric, q)].predict(X) for q in QUANTILES)
            lo, hi = np.minimum(lo, med), np.maximum(hi, med)   # quantile models can cross
            y = to_model_space(metric, g["value"].to_numpy())
            spec = METRICS[metric]
            if spec.get("max_normal") is not None:
                cap = to_model_space(metric, spec["max_normal"])
                med, hi = np.minimum(med, cap), np.minimum(hi, cap)
                lo = np.minimum(lo, med)
            floor = MIN_SPREAD[spec["log"]]
            up = (y - hi) / np.maximum(hi - med, floor)
            down = (lo - y) / np.maximum(med - lo, floor)
            g["expected_lo"] = from_model_space(metric, lo)
            g["expected"] = from_model_space(metric, med)
            g["expected_hi"] = from_model_space(metric, hi)
            v, e, ehi, elo = g["value"], g["expected"], g["expected_hi"], g["expected_lo"]

            # "meaningful" is judged against the typical value, not the top of the band
            big_up = (v - e >= spec["min_delta"])
            if spec["min_ratio"]:
                big_up &= v >= spec["min_ratio"] * np.maximum(e, 1e-9)
            flag_up = (up >= SCORE_THRESHOLD) & big_up
            if spec["direction"] == "both":
                big_down = (e - v >= spec["min_delta"]) & (v <= e / spec["min_ratio"])
                flag_down = (down >= SCORE_THRESHOLD) & big_down
            else:
                flag_down = pd.Series(False, index=g.index)
            # moderate excursions: outside the band and a meaningful change, but not extreme
            exc_up = (up > 0) & big_up
            exc_down = ((down > 0) & big_down) if spec["direction"] == "both" else pd.Series(False, index=g.index)
            sustained = self._sustained(g, exc_up) | self._sustained(g, exc_down)

            g["direction"] = np.where(flag_down | (exc_down & ~exc_up), "down", "up")
            g["score"] = np.where(g["direction"] == "down", down, np.maximum(up, 0))
            g["is_anomaly"] = flag_up | flag_down | (sustained & (exc_up | exc_down))
            out.append(g)
        if out:
            return pd.concat(out)
        # nothing scoreable (e.g. only series unseen in training): keep the output schema
        return df.iloc[0:0].assign(expected_lo=0.0, expected=0.0, expected_hi=0.0,
                                   direction="", score=0.0, is_anomaly=False)

    @staticmethod
    def _sustained(g, exc):
        """True for rows whose series had >= SUSTAINED_MIN_ROWS excursions within +/- SUSTAINED_WINDOW."""
        flag = pd.Series(False, index=g.index)
        if not exc.any():
            return flag
        w = pd.Timedelta(SUSTAINED_WINDOW)
        for _, e in g[exc].groupby("series"):
            per_slice = e.groupby("t").size().sort_index()
            times = per_slice.index
            for t in times:
                near = per_slice[(times >= t - w) & (times <= t + w)]
                if near.sum() >= SUSTAINED_MIN_ROWS and len(near) >= SUSTAINED_MIN_SLICES:
                    flag.loc[e.index[e["t"] == t]] = True
        return flag

    def save(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        joblib.dump(self, path)

    @staticmethod
    def load(path):
        return joblib.load(path)

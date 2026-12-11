"""Live mode helpers (offline)."""
import pandas as pd

from log_anomaly.monitor import _to_slices
from log_anomaly.payload import live_series


def test_minute_rows_fold_into_15min_slices():
    t = pd.to_datetime(["2026-12-11 15:00", "2026-12-11 15:07", "2026-12-11 15:16", "2026-12-11 14:59"], utc=True)
    df = pd.DataFrame({"_timeslice": t, "slice": "x", "project": "p", "signature": "boom", "line": ["1", "1", "1", "1"],
                       "hits": ["2", "3", "4", "9"], "hosts": ["1", "2", "1", "1"]})
    out = _to_slices(df, pd.Timestamp("2026-12-11 15:00", tz="UTC")).sort_values("_timeslice")
    assert list(out["hits"]) == [5, 4]            # 14:59 is before start: already in a settled file
    assert list(out["hosts"]) == [2, 1]           # max of the minutes (count_distinct cannot be added)
    assert list(out["slice"]) == ["2026-12-11 10:00", "2026-12-11 10:15"]   # local (New York) wall clock


def test_live_series_fills_missing_minutes():
    now = pd.Timestamp.now(tz="America/New_York").tz_localize(None).floor("1min")
    m = pd.DataFrame({"t": [now - pd.Timedelta("2min"), now], "project": ["a", "b"], "hits": [3, 1]})
    s = live_series(m, {"events": []}, window_minutes=10)
    assert len(s["t"]) == 10 and set(s["series"]) == {"a", "b"}
    assert s["series"]["a"][-3] == 3 and sum(s["series"]["a"]) == 3 and s["series"]["b"][-1] == 1


def test_volume_series_step_and_range():
    from log_anomaly.payload import volume_series
    e = pd.DataFrame({"t": pd.to_datetime(["2026-12-10 06:00", "2026-12-10 06:15", "2026-12-10 07:00", "2026-12-11 07:00"]),
                      "project": ["a", "a", "b", "a"], "hits": [1, 2, 5, 9]})
    v = volume_series(e, pd.Timestamp("2026-12-10 06:00"), pd.Timestamp("2026-12-10 08:00"),
                      [{"time": "2026-12-10T07:00", "kind": "scan"}, {"time": "2026-12-10T09:00", "kind": "scan"}])
    assert v["step_minutes"] == 15 and len(v["t"]) == 8
    assert sum(v["series"]["a"]) == 3 and sum(v["series"]["b"]) == 5      # the row after the end is left out
    assert len(v["events"]) == 1
    assert volume_series(e, pd.Timestamp("2026-12-01"), pd.Timestamp("2026-12-06"))["step_minutes"] == 60

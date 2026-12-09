"""Tests deploy detection (3 signals) and the before/after error comparison with synthetic exports."""
import pandas as pd

from log_anomaly.deploys import detect
from log_anomaly.deploy_check import check

# --- deploy detection -------------------------------------------------------------------------------------
builds = pd.DataFrame([
    # in-place deploy: live-10 -> live-11 at 10:15 on both hosts
    ("api", "APP-INT1", "live-10", 5000, "2026-12-01 00:00", "2026-12-03 10:14"),
    ("api", "APP-INT2", "live-10", 5000, "2026-12-01 00:01", "2026-12-03 10:16"),
    ("api", "APP-INT1", "live-11", 5000, "2026-12-03 10:15", "2026-12-05 00:00"),
    ("api", "APP-INT2", "live-11", 5000, "2026-12-03 10:17", "2026-12-05 00:00"),
    # path of another app seen in a few lines: not a deploy
    ("api", "APP-INT1", "wordpress-13", 7, "2026-12-04 07:41", "2026-12-04 07:43"),
    # host-name build id with the 00:00 artifact: must be ignored here (host_starts handles it)
    ("web", "WEB-Build5-1", "Build5", 9000, "2026-12-01 00:00", "2026-12-05 00:00"),
    ("web", "WEB-Build6-1", "Build6", 9000, "2026-12-04 00:00", "2026-12-05 00:00"),
], columns=["project", "_sourcehost", "build", "lines", "first_seen", "last_seen"])
hosts = pd.DataFrame([
    ("web", "WEB-Build5-1", "2026-12-01 00:00", "2026-12-04 15:00", 300),
    ("web", "WEB-Build6-1", "2026-12-04 14:30", "2026-12-05 00:00", 40),
    ("web", "WEB-Build6-2", "2026-12-04 14:45", "2026-12-05 00:00", 40),
], columns=["project", "_sourcehost", "first_active", "last_active", "active_slices"])
restarts = pd.DataFrame([
    ("2026-12-01 00:00", "mm", "MM-1", 1), ("2026-12-01 00:00", "mm", "MM-2", 1),
    ("2026-12-02 11:00", "mm", "MM-1", 9), ("2026-12-02 11:05", "mm", "MM-2", 9),
    ("2026-12-02 11:05", "mm", "MM-3", 8),                                          # all hosts, all workers: deploy
    ("2026-12-03 07:00", "mm", "MM-1", 1), ("2026-12-03 07:00", "mm", "MM-2", 2),
    ("2026-12-03 07:05", "mm", "MM-3", 1),                                          # all hosts, 1 worker each: routine
    ("2026-12-03 16:00", "mm", "MM-2", 9),                                          # 1 of 3 hosts: not a deploy
], columns=["slice", "project", "_sourcehost", "starts"])

dep = detect(builds, hosts, restarts)
got = {(r.project, r.time.strftime("%m-%d %H:%M"), r.signal) for r in dep.itertuples()}
assert ("api", "12-03 10:15", "build") in got, got
assert ("web", "12-04 14:30", "hosts") in got, got
assert ("mm", "12-02 11:00", "restart") in got, got
assert len(dep) == 3, dep          # routine worker recycling and a single-host restart are not deploys
assert not any(t.endswith("00:00") for _, t, _ in got), "00:00 artifact or baseline counted as a deploy"

# --- before/after comparison ------------------------------------------------------------------------------
t = pd.date_range("2026-12-01 00:00", "2026-12-03 12:00", freq="15min")
rows = [("api", t_, "known error", "10", 20) for t_ in t]                        # constant: ignored
rows += [("api", t_, "fixed error", "20", 30) for t_ in t if t_ < pd.Timestamp("2026-12-03 10:00")]
rows += [("api", t_, "new error", "30", 6) for t_ in t if t_ >= pd.Timestamp("2026-12-03 10:30")]
rows += [("api", t_, "rare error", "40", 1) for t_ in t[::48]]                     # every 12 h
rows += [("api", t_, "rare error", "40", 40) for t_ in t if t_ >= pd.Timestamp("2026-12-03 10:30")]
rows += [("api", t_, "steady error", "50", 1) for t_ in t if t_ < pd.Timestamp("2026-12-03 10:30")]   # 4/h
rows += [("api", t_, "steady error", "50", 40) for t_ in t if t_ >= pd.Timestamp("2026-12-03 10:30")]  # jumps
e = pd.DataFrame(rows, columns=["project", "t", "signature", "line", "hits"]).assign(hosts=1)
e["sig"] = e["signature"] + "|" + e["line"]

r = check({"project": "api", "time": pd.Timestamp("2026-12-03 10:17")}, e)
assert r["verdict"] == "fail", r["verdict"]
assert sorted(r["new"]["signature"]) == ["new error", "rare error"], r["new"]   # rare before = new
assert list(r["spike"]["signature"]) == ["steady error"], r["spike"]
assert list(r["gone"]["signature"]) == ["fixed error"], r["gone"]

ok = check({"project": "api", "time": pd.Timestamp("2026-12-03 06:02")}, e)
assert ok["verdict"] == "ok", (ok["new"], ok["spike"])
early = check({"project": "api", "time": pd.Timestamp("2026-12-01 10:00")}, e)
assert early["verdict"] == "skip"                                               # < 24 h of history
short = check({"project": "api", "time": pd.Timestamp("2026-12-03 10:17")}, e, pd.Timedelta("15min"))
assert "new error" in list(short["new"]["signature"]), short["new"]                 # 6 in the first 15 min >= NEW_MIN
print("ok:", len(dep), "deploys detected | fail/ok/skip verdicts as expected")

# overlapping coverage from several files counts once (8 files over the same 3 hours are still 3 hours of history)
from log_anomaly.deploy_check import merge
T = pd.Timestamp
assert merge([(T("2026-12-01 10:00"), T("2026-12-01 13:00"))] * 8) == [(T("2026-12-01 10:00"), T("2026-12-01 13:00"))]
assert len(merge([(T("2026-12-01 10:00"), T("2026-12-01 11:00")), (T("2026-12-01 12:00"), T("2026-12-01 13:00"))])) == 2
print("ok: overlapping coverage merged")

"""Tests the manual-export importer with synthetic CSVs (overlap, DST change, gap, truncated file)."""
import tempfile
from pathlib import Path

import pandas as pd

import log_anomaly.import_manual as im


def fake_export(start_local, periods, offset):
    t = pd.date_range(start_local, periods=periods, freq="5min")
    return pd.DataFrame({
        "_timeslice": [x.strftime("%m/%d/%Y %H:%M:%S.000 ") + offset for x in t],
        "proyecto": "mmint", "fuente": "nginx", "requests": 10, "err_4xx": 0.0, "err_5xx": 0.0})


with tempfile.TemporaryDirectory() as tmp:
    im.ROOT = Path(tmp)
    folder = Path(tmp) / "data" / "manual" / "http_counts_project"
    folder.mkdir(parents=True)
    # week 1: Oct 31 00:00 -0400 for 1 day + 1h (overlaps week 2 by 1h)
    fake_export("2026-10-31 00:00", 288 + 12, "-0400").to_csv(folder / "w1.csv", index=False)
    # week 2 after DST: Nov 1 00:00 -0500 ... wait: Oct 31 24:00 EDT = Nov 1 04:00 UTC = Nov 1 -0500 at 23:00 Oct 31.
    # start at Oct 31 23:00 -0500 (= Nov 1 04:00 UTC), 1 day, then skip 1h and continue 1h -> creates a gap
    w2 = fake_export("2026-10-31 23:00", 288, "-0500")
    w2b = fake_export("2026-11-02 00:00", 12, "-0500")
    pd.concat([w2, w2b]).to_csv(folder / "w2.csv", index=False)
    # truncated file must be rejected
    fake_export("2026-11-10 00:00", 100_000, "-0500").to_csv(folder / "big.csv", index=False)

    d, problems = im.load_folder("http_counts_project", im.QUERIES["http_counts_project"])
    assert any("export limit" in p for p in problems), problems
    assert d["_timeslice"].min() == pd.Timestamp("2026-10-31 04:00", tz="UTC")
    assert d["_timeslice"].is_unique, "overlap not de-duplicated"
    full, gaps = im.coverage(d)
    assert len(gaps) == 12, len(gaps)           # Nov 2 04:00-04:55 UTC missing
    assert gaps[0] == pd.Timestamp("2026-11-02 04:00", tz="UTC")
    assert "project" in d and "source" in d     # Spanish columns renamed
    print("ok: rows", len(d), "| gaps", len(gaps), "| first gap", gaps[0])

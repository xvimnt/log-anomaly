"""Import weekly CSVs exported by hand from the Sumo UI (until the API key arrives).

Put each export in data/manual/<query>/ (any file name), then run:
  python -m log_anomaly.import_manual

For each query it:
  - rejects files with exactly 100,000 rows (Sumo export limit = truncated data)
  - converts _timeslice from local time with offset (e.g. -0400 / -0500) to UTC
  - merges all weeks, drops duplicate rows from overlapping weeks
  - reports missing 5-min slices
  - writes data/raw/<query>/<YYYY-MM-DD>.parquet (one file per UTC day)
"""
import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
UI_EXPORT_LIMIT = 100_000

QUERIES = {
    "http_counts_project": ["_timeslice", "project", "source"],
    "http_latency_project": ["_timeslice", "project", "source"],
    "ci_levels_project": ["_timeslice", "project", "level"],
}

# exports made before the project was translated use Spanish column names
RENAME = {"proyecto": "project", "fuente": "source", "nivel": "level", "lineas": "lines"}


def parse_timeslice(s: pd.Series) -> pd.Series:
    """'10/04/2026 18:05:00.000 -0400' -> UTC timestamp."""
    return pd.to_datetime(s, format="%m/%d/%Y %H:%M:%S.%f %z", utc=True)


def load_folder(name, keys):
    files = sorted((ROOT / "data" / "manual" / name).glob("*.csv"))
    if not files:
        return None, []
    frames, problems = [], []
    for f in files:
        d = pd.read_csv(f)
        if len(d) >= UI_EXPORT_LIMIT:
            problems.append(f"{f.name}: {len(d)} rows = hit the export limit, data is truncated. "
                            f"Export a shorter range.")
            continue
        d = d.rename(columns=RENAME)
        missing = [k for k in keys if k not in d]
        if missing:
            problems.append(f"{f.name}: missing columns {missing} (wrong query?)")
            continue
        d["_timeslice"] = parse_timeslice(d["_timeslice"])
        frames.append(d)
    if not frames:
        return None, problems
    d = pd.concat(frames, ignore_index=True).drop_duplicates(subset=keys, keep="last")
    return d.sort_values(keys).reset_index(drop=True), problems


def coverage(d):
    """Missing 5-min slices across the whole range (any series present = slice present)."""
    full = pd.date_range(d["_timeslice"].min(), d["_timeslice"].max(), freq="5min")
    present = set(d["_timeslice"])
    gaps = [t for t in full if t not in present]
    return full, gaps


def main():
    ok = True
    for name, keys in QUERIES.items():
        d, problems = load_folder(name, keys)
        print(f"\n== {name}")
        for p in problems:
            ok = False
            print("   PROBLEM:", p)
        if d is None:
            print("   no usable files")
            continue
        full, gaps = coverage(d)
        print(f"   {d['_timeslice'].min()} -> {d['_timeslice'].max()} UTC | {len(d):,} rows | "
              f"{d['project'].nunique()} projects")
        if gaps:
            ok = False
            # group consecutive missing slices into ranges
            g = pd.Series(gaps)
            runs = (g.diff() != pd.Timedelta("5min")).cumsum()
            print(f"   GAPS: {len(gaps)} missing 5-min slices (missing week or export cut short):")
            for _, r in g.groupby(runs):
                print(f"      {r.iloc[0]} -> {r.iloc[-1]}")
        out = ROOT / "data" / "raw" / name
        out.mkdir(parents=True, exist_ok=True)
        for day, part in d.groupby(d["_timeslice"].dt.date):
            part.to_parquet(out / f"{day.isoformat()}.parquet", index=False)
        print(f"   wrote {d['_timeslice'].dt.date.nunique()} daily files to data/raw/{name}/")
    if not ok:
        sys.exit("\nSome files have problems (see above). Fix them and run again.")


if __name__ == "__main__":
    main()

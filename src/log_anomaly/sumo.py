"""Minimal client for the Sumo Logic Search Job API.

Flow: create job -> wait for completion -> read records (aggregated results) -> delete job.
Docs: https://help.sumologic.com/docs/api/search-job/
"""
import time
from datetime import datetime

import pandas as pd
import requests

DONE = "DONE GATHERING RESULTS"
FAILED = {"CANCELLED", "FORCE PAUSED"}
PAGE = 10_000  # maximum records per page allowed by the API


class SumoError(RuntimeError):
    pass


class SumoClient:
    def __init__(self, endpoint, access_id, access_key, poll_seconds=5, job_timeout_minutes=60):
        self.base = endpoint.rstrip("/") + "/v1/search/jobs"
        self.poll = poll_seconds
        self.timeout = job_timeout_minutes * 60
        # Sumo requires reusing session cookies across calls for the same job
        self.s = requests.Session()
        self.s.auth = (access_id, access_key)
        self.s.headers.update({"Accept": "application/json", "Content-Type": "application/json"})

    def _call(self, method, url, **kw):
        for attempt in range(8):
            r = self.s.request(method, url, timeout=120, **kw)
            if r.status_code == 429 or r.status_code >= 500:   # rate limit or transient error
                time.sleep(min(2 ** attempt, 60))
                continue
            if not r.ok:
                raise SumoError(f"{method} {url} -> {r.status_code}: {r.text[:500]}")
            return r.json() if r.content else {}
        raise SumoError(f"{method} {url} -> failed after retries ({r.status_code})")

    def create_job(self, query: str, start: datetime, end: datetime, time_zone="UTC") -> str:
        # Sumo reads from/to as wall-clock times in timeZone: convert aware datetimes to it first
        if start.tzinfo is not None:
            start, end = (pd.Timestamp(x).tz_convert(time_zone) for x in (start, end))
        body = {"query": query, "from": start.strftime("%Y-%m-%dT%H:%M:%S"),
                "to": end.strftime("%Y-%m-%dT%H:%M:%S"), "timeZone": time_zone}
        return self._call("POST", self.base, json=body)["id"]

    def wait(self, job_id: str) -> dict:
        t0 = time.time()
        while True:
            st = self._call("GET", f"{self.base}/{job_id}")
            if st.get("state") == DONE:
                return st
            if st.get("state") in FAILED:
                raise SumoError(f"job {job_id} ended in state {st.get('state')}: {st.get('pendingErrors')}")
            if time.time() - t0 > self.timeout:
                raise SumoError(f"job {job_id} exceeded {self.timeout}s")
            time.sleep(self.poll)

    def records(self, job_id: str, total: int) -> list[dict]:
        out = []
        for offset in range(0, total, PAGE):
            page = self._call("GET", f"{self.base}/{job_id}/records",
                              params={"offset": offset, "limit": PAGE})
            out += [r["map"] for r in page.get("records", [])]
        return out

    def delete(self, job_id: str):
        try:
            self._call("DELETE", f"{self.base}/{job_id}")
        except SumoError:
            pass  # Sumo deletes the job automatically after a period of inactivity

    def run_aggregate(self, query, start, end, time_zone="UTC") -> pd.DataFrame:
        job = self.create_job(query, start, end, time_zone)
        try:
            st = self.wait(job)
            rows = self.records(job, st.get("recordCount", 0))
        finally:
            self.delete(job)
        df = pd.DataFrame(rows)
        if df.empty:
            return df
        df.columns = [c.lower() for c in df.columns]  # API returns lowercase names; normalize
        if "_timeslice" in df:
            df["_timeslice"] = pd.to_datetime(pd.to_numeric(df["_timeslice"]), unit="ms", utc=True)
        return df

"""Cliente minimo de la Search Job API de Sumo Logic.

Flujo: crear job -> esperar a que termine -> leer records (resultados agregados) -> borrar job.
Docs: https://help.sumologic.com/docs/api/search-job/
"""
import time
from datetime import datetime

import pandas as pd
import requests

DONE = "DONE GATHERING RESULTS"
FAILED = {"CANCELLED", "FORCE PAUSED"}
PAGE = 10_000  # maximo de records por pagina que permite la API


class SumoError(RuntimeError):
    pass


class SumoClient:
    def __init__(self, endpoint, access_id, access_key, poll_seconds=5, job_timeout_minutes=60):
        self.base = endpoint.rstrip("/") + "/v1/search/jobs"
        self.poll = poll_seconds
        self.timeout = job_timeout_minutes * 60
        # Sumo pide reusar las cookies de la sesion entre llamadas del mismo job
        self.s = requests.Session()
        self.s.auth = (access_id, access_key)
        self.s.headers.update({"Accept": "application/json", "Content-Type": "application/json"})

    def _call(self, method, url, **kw):
        for attempt in range(8):
            r = self.s.request(method, url, timeout=120, **kw)
            if r.status_code == 429 or r.status_code >= 500:   # rate limit o error temporal
                time.sleep(min(2 ** attempt, 60))
                continue
            if not r.ok:
                raise SumoError(f"{method} {url} -> {r.status_code}: {r.text[:500]}")
            return r.json() if r.content else {}
        raise SumoError(f"{method} {url} -> sin exito tras reintentos ({r.status_code})")

    def create_job(self, query: str, start: datetime, end: datetime, time_zone="UTC") -> str:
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
                raise SumoError(f"job {job_id} termino en estado {st.get('state')}: {st.get('pendingErrors')}")
            if time.time() - t0 > self.timeout:
                raise SumoError(f"job {job_id} excedio {self.timeout}s")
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
            pass  # Sumo borra el job solo despues de un rato sin uso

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
        df.columns = [c.lower() for c in df.columns]  # la API devuelve nombres en minusculas; normalizamos
        if "_timeslice" in df:
            df["_timeslice"] = pd.to_datetime(pd.to_numeric(df["_timeslice"]), unit="ms", utc=True)
        return df

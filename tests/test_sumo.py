"""Prueba el cliente de Sumo contra respuestas simuladas (sin red)."""
from datetime import datetime
from unittest.mock import MagicMock

from log_anomaly.sumo import SumoClient


def resp(status, payload):
    r = MagicMock(status_code=status, ok=200 <= status < 300, content=b"x", text=str(payload))
    r.json.return_value = payload
    return r


def test_run_aggregate_flow():
    c = SumoClient("https://api.example/api", "id", "key", poll_seconds=0)
    calls = []
    recs = [{"map": {"_timeslice": "1795582800000", "proyecto": "mmint", "requests": "12"}}]
    seq = iter([
        resp(202, {"id": "J1"}),                                         # crear job
        resp(429, {}),                                                   # rate limit -> reintenta
        resp(200, {"state": "GATHERING RESULTS"}),                       # aun corriendo
        resp(200, {"state": "DONE GATHERING RESULTS", "recordCount": 1}),
        resp(200, {"fields": [], "records": recs}),                      # records
        resp(200, {}),                                                   # borrar job
    ])
    c.s.request = lambda m, u, **kw: (calls.append((m, u, kw)), next(seq))[1]
    import log_anomaly.sumo as s; s.time.sleep = lambda _: None
    df = c.run_aggregate("q", datetime(2026, 11, 25), datetime(2026, 11, 26))
    assert calls[0][2]["json"]["from"] == "2026-11-25T00:00:00"
    assert calls[-1][0] == "DELETE"
    assert df.loc[0, "proyecto"] == "mmint" and str(df.loc[0, "_timeslice"]).startswith("2026-11-25")
    print("ok", df.to_dict("records"))

test_run_aggregate_flow()

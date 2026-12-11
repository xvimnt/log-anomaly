"""Live log monitor page.

  .venv/bin/python frontend/server.py          # then open http://localhost:8765

While a page is open, a background thread checks the environment selected in it every live.every_seconds
(config/settings.yaml): downloads what is new from the Sumo Logic API (data/live/<env>/, needs SUMO_ACCESS_ID /
SUMO_ACCESS_KEY in .env), runs log_anomaly.monitor over the last live.window_minutes and keeps the result in memory.
The page asks this server for it every few seconds (no Sumo call) and redraws when it changes.

The Sumo API key is shared with the team, so: only environments some open page asked for in the last
live.viewer_timeout_seconds are checked, one search at a time, and after a failure (e.g. rate limit) the next
check waits twice as long. Several pages on the same environment share one check.

Standard library only.
"""
import base64
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import threading
import time
import traceback
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from log_anomaly import monitor, payload  # noqa: E402
from log_anomaly.extract import load_env, load_settings  # noqa: E402

HERE = Path(__file__).resolve().parent
REPORTS = ROOT / "reports"
PORT = int(os.environ.get("PORT", 8765))
DATE = re.compile(r"\d{4}-\d\d-\d\dT\d\d:\d\d")
LOCK = threading.Lock()   # one monitor run at a time (stdout is redirected per run)


class LiveLog(io.StringIO):
    """Run log that can be read while the run is still writing it (progress for the page)."""
    def last_line(self):
        lines = [l for l in self.getvalue().splitlines() if l.strip()]
        return lines[-1].strip() if lines else ""


class Live:
    """Checks the environments open pages ask for, each every live.every_seconds, one at a time."""

    def __init__(self):
        self.state = {}          # env -> dict(data, updated, fetched_at, error, log, next_at, seen, busy, ...)
        self.mu = threading.Lock()
        self.client = None
        threading.Thread(target=self._loop, daemon=True).start()

    def _cfg(self):
        s = load_settings()
        return s["monitor"], s.get("live", {})

    def view(self, env):
        """A page shows env: keep checking it; returns what there is for it now."""
        live = self._cfg()[1]
        every = live.get("every_seconds", 60)
        now = time.time()
        with self.mu:
            st = self.state.setdefault(env, dict(data=None, updated=None, error=None, log="", next_at=0, seen=0,
                                                 busy=False, deploy_at=0, fails=0, runlog=None))
            st["seen"] = now
            # data older than about two checks (e.g. the page went to another environment and came back) is not
            # shown: the page keeps the current environment with a loading state until a new check finishes
            fresh = st["updated"] is not None and now - st["updated"] < 2 * every + 30
            return {"env": env, "ready": bool(st["data"]) and fresh, "data": st["data"] if fresh else None,
                    "updated": st["updated"], "busy": st["busy"],
                    "progress": st["runlog"].last_line() if st["busy"] and st["runlog"] else "",
                    "first_run": not (ROOT / "data" / "live" / env / "state.json").exists(),
                    "next_in": None if st["busy"] else max(0, round(st["next_at"] - now)),
                    "every": every, "error": st["error"], "log": st["log"][-20000:]}

    def _loop(self):
        while True:
            time.sleep(1)
            try:
                mon, live = self._cfg()
                timeout = live.get("viewer_timeout_seconds", 30)
                now = time.time()
                with self.mu:
                    due = sorted((st["seen"], env) for env, st in self.state.items()
                                 if now - st["seen"] < timeout and now >= st["next_at"])
                if due:
                    self._tick(due[-1][1], mon, live)   # the one asked for most recently first
            except Exception:  # noqa: BLE001
                traceback.print_exc()

    def _tick(self, env, mon, live):
        every = live.get("every_seconds", 60)
        window = live.get("window_minutes", 60)
        st = self.state[env]
        log = LiveLog()
        with self.mu:
            st["busy"], st["runlog"] = True, log
        deploys_due = time.time() >= st["deploy_at"]
        folder = ROOT / "data" / "live" / env
        out = {}

        def work():
            if self.client is None:
                self.client = monitor.sumo_client(live.get("poll_seconds"))
            since, until, _ = monitor.fetch(env, folder, mon, self.client, recent=None if deploys_due else (),
                                            minute_minutes=window)
            data = monitor.run(folder, env, since, until, live=True, lookback=window / 60, as_data=True)
            data["live"] = payload.live_series(monitor.minute_errors(folder), data, window)
            out["data"] = data

        t0 = time.time()
        ok, text = _run_logged(work, log)
        ok = ok and out.get("data") is not None
        with self.mu:
            st["busy"], st["runlog"], st["log"] = False, None, text
            if ok:
                st.update(data=out["data"], updated=time.time(), error=None, fails=0)
                if deploys_due:
                    st["deploy_at"] = t0 + 60 * live.get("deploy_every_minutes", 5)
            else:
                st["fails"] += 1
                st["error"] = (text.strip().splitlines() or ["check failed"])[-1][:300]
            # every interval counts from the start of the check, but a slow check (first download, catching up)
            # still leaves half an interval of rest; after failures wait 2x, 4x... (max 10 min)
            st["next_at"] = max(t0 + every, time.time() + every / 2) if ok else time.time() + min(every * 2 ** st["fails"], 600)



class Reports:
    """Reports of a date range (log_anomaly.range_report), each in its own process; one at a time so a long download
    does not double the load on the shared Sumo key. Results stay in reports/range_<id>.json."""

    def __init__(self):
        self.jobs = {}       # id -> dict(env, start, end, proc, log, out, started)
        self.mu = threading.Lock()

    def start(self, env, start, end):
        key = f"{env}_{start}_{end}".replace(":", "").replace("-", "")
        with self.mu:
            job = self.jobs.get(key)
            if job and (job["proc"].poll() is None or job["proc"].returncode == 0):
                return key                                   # same report running or done: reuse it
            busy = [k for k, j in self.jobs.items() if j["proc"].poll() is None]
            if busy:
                raise ValueError("another report is being generated; try again when it finishes")
            REPORTS.mkdir(exist_ok=True)
            out = REPORTS / f"range_{key}.json"
            out.unlink(missing_ok=True)
            log = open(REPORTS / f"range_{key}.log", "w+")
            proc = subprocess.Popen([sys.executable, "-u", "-m", "log_anomaly.range_report", "--env", env, "--start", start,
                                     "--end", end, "--out", str(out)], cwd=ROOT, stdout=log, stderr=subprocess.STDOUT,
                                    env={**os.environ, "PYTHONPATH": str(ROOT / "src")})
            self.jobs[key] = dict(env=env, start=start, end=end, proc=proc, log=log, out=out, started=time.time())
            return key

    def status(self, key):
        job = self.jobs.get(key)
        if not job:
            out = REPORTS / f"range_{key}.json"      # generated before a restart
            if out.exists():
                return {"id": key, "done": True, "ok": True, "data": json.loads(out.read_text()), "log": ""}
            raise KeyError(key)
        code = job["proc"].poll()
        text = (REPORTS / f"range_{key}.log").read_text()
        lines = [l.strip() for l in text.splitlines() if l.strip()]
        res = {"id": key, "env": job["env"], "start": job["start"], "end": job["end"], "done": code is not None,
               "ok": code == 0, "elapsed": round(time.time() - job["started"]), "log": text[-20000:],
               "progress": next((l.lstrip("» ") for l in reversed(lines) if l.startswith(("»", "["))), "")}
        if code == 0:
            res["data"] = json.loads(job["out"].read_text())
        elif code is not None:
            res["error"] = next((l for l in reversed(lines) if l and not l.startswith(" ")), "failed")[:300]
        return res


class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *a, **kw):
        super().__init__(*a, directory=str(HERE / "static"), **kw)

    def log_message(self, fmt, *args):
        pass

    def _json(self, obj, status=200):
        body = json.dumps(obj, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _args(self):
        u = urlparse(self.path)
        return u.path, {k: v[0] for k, v in parse_qs(u.query).items()}

    def do_GET(self):
        path, q = self._args()
        try:
            if path == "/api/config":
                s = load_settings()
                cfg, live = s["monitor"], s.get("live", {})
                load_env()
                api = bool(os.environ.get("SUMO_ACCESS_ID") and os.environ.get("SUMO_ACCESS_KEY"))
                return self._json({"environments": list(cfg["environments"]), "api": api,
                                   "history_days": cfg["history_days"], "traffic_envs": cfg["traffic_envs"],
                                   "every_seconds": live.get("every_seconds", 60),
                                   "window_minutes": live.get("window_minutes", 60)})
            if path == "/api/live":
                env = q.get("env", "prod")
                if env not in load_settings()["monitor"]["environments"]:
                    return self._json({"error": f"unknown environment {env}"}, 400)
                load_env()
                if not (os.environ.get("SUMO_ACCESS_ID") and os.environ.get("SUMO_ACCESS_KEY")):
                    return self._json({"error": "Sumo Logic API keys missing: add SUMO_ACCESS_ID / SUMO_ACCESS_KEY to .env"}, 400)
                return self._json(LIVE.view(env))
            if path == "/api/report":
                return self._json(REPORTS_JOBS.status(q.get("id", "")))
            if path.startswith("/report/") and path.endswith(".html"):
                return self._report_file(Path(path).stem)
        except KeyError:
            return self._json({"error": "unknown report"}, 404)
        except Exception as e:  # noqa: BLE001
            return self._json({"error": str(e)}, 400)
        return super().do_GET()

    def do_POST(self):
        path, q = self._args()
        try:
            if path == "/api/report":
                env, start, end = q.get("env", "prod"), q.get("start", ""), q.get("end", "")
                if env not in load_settings()["monitor"]["environments"]:
                    return self._json({"error": f"unknown environment {env}"}, 400)
                if not (DATE.fullmatch(start) and DATE.fullmatch(end)):
                    return self._json({"error": "start and end must look like 2026-12-10T08:00"}, 400)
                return self._json({"id": REPORTS_JOBS.start(env, start, end)})
        except ValueError as e:
            return self._json({"error": str(e)}, 409)
        self.send_error(404)

    def _report_file(self, key):
        """The page itself with the report inside, to save or share: opens without this server."""
        st = REPORTS_JOBS.status(key)
        if not st.get("ok"):
            return self.send_error(404)
        page = (HERE / "static" / "index.html").read_text()
        logo = base64.b64encode((HERE / "static" / "affiliated-logo.svg").read_bytes()).decode()
        page = page.replace('src="affiliated-logo.svg"', f'src="data:image/svg+xml;base64,{logo}"')
        embed = json.dumps({"env": st["env"], "start": st["start"], "end": st["end"], "data": st["data"],
                            "generated": time.strftime("%Y-%m-%d %H:%M"),
                            "traffic_envs": load_settings()["monitor"]["traffic_envs"]}, default=str).replace("</", "<\\/")
        page = page.replace("<script>\nconst $ =", f"<script>window.EMBED = {embed};</script>\n<script>\nconst $ =", 1)
        body = page.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Disposition", f'attachment; filename="log-report_{key}.html"')
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)



def _run_logged(fn, log=None):
    log = log if log is not None else io.StringIO()
    with LOCK, contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
        try:
            fn()
            ok = True
        except SystemExit as e:
            print(f"stopped: {e}")
            ok = False
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            ok = False
    return ok, log.getvalue()


if __name__ == "__main__":
    try:   # HTTPS to the Sumo API needs a CA bundle on macOS Python builds
        import certifi
        os.environ.setdefault("SSL_CERT_FILE", certifi.where())
    except ImportError:
        pass
    os.chdir(ROOT)
    LIVE = Live()
    REPORTS_JOBS = Reports()
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Log monitor UI: http://localhost:{PORT}  (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass

"""Small web page to run the log monitor without the command line.

  .venv/bin/python frontend/server.py          # then open http://localhost:8765

Pick the environment and how far back to report, click Generate: downloads what is new from the Sumo Logic API
(data/live/<env>/, needs SUMO_ACCESS_ID / SUMO_ACCESS_KEY in .env), runs log_anomaly.monitor and the page draws the
result (JSON from log_anomaly.payload) with its own charts. The HTML report is still written to reports/ as a link.

Standard library only.
"""
import contextlib
import io
import json
import os
import sys
import threading
import traceback
import uuid
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from log_anomaly import monitor  # noqa: E402
from log_anomaly.extract import load_env, load_settings  # noqa: E402

HERE = Path(__file__).resolve().parent
REPORTS = ROOT / "reports"
PORT = int(os.environ.get("PORT", 8765))
LOCK = threading.Lock()   # one report at a time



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
                cfg = load_settings()["monitor"]
                load_env()
                api = bool(os.environ.get("SUMO_ACCESS_ID") and os.environ.get("SUMO_ACCESS_KEY"))
                return self._json({"environments": list(cfg["environments"]), "export_days": cfg.get("export_days", 2),
                                   "api": api, "history_days": cfg["history_days"],
                                   "traffic_envs": cfg["traffic_envs"]})
            if path.startswith("/reports/"):
                f = REPORTS / Path(path).name
                if not f.exists() or not f.name.startswith("ui_"):
                    return self.send_error(404)
                body = f.read_bytes()
                self.send_response(200)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                return self.wfile.write(body)
        except Exception as e:  # noqa: BLE001
            return self._json({"error": str(e)}, 400)
        return super().do_GET()

    def do_POST(self):
        path, q = self._args()
        try:
            if path == "/api/live":
                return self._live(q)
        except Exception as e:  # noqa: BLE001
            return self._json({"error": str(e)}, 400)
        self.send_error(404)

    def _live(self, q):
        """Download what is new from the Sumo API (data/live/<env>/, shared with scheduled runs) and build the report.
        The first run per environment downloads monitor.history_days of history and takes several minutes."""
        env = q.get("env", "prod")
        cfg = load_settings()["monitor"]
        if env not in cfg["environments"]:
            return self._json({"error": f"unknown environment {env}"}, 400)
        hours = float(q.get("hours", 24))
        folder = ROOT / "data" / "live" / env
        report = REPORTS / f"ui_live_{env}.html"
        REPORTS.mkdir(exist_ok=True)

        out = {}

        def work():
            since, until, _ = monitor.fetch(env, folder, cfg)
            out["data"] = monitor.run(folder, env, since, until, report_path=report, live=True, lookback=hours, as_data=True)

        ok, text = _run_logged(work)
        return self._result(ok and out.get("data") is not None, out.get("data"), report, text)

    def _result(self, ok, data, report, text):
        summary = next((l for l in text.splitlines() if " deploys (" in l), "")
        return self._json({"ok": ok, "data": data if ok else None,
                           "report": f"/reports/{report.name}?t={uuid.uuid4().hex[:6]}" if ok and report.exists() else None,
                           "summary": summary, "log": text[-20000:]})


def _run_logged(fn):
    log = io.StringIO()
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
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Log monitor UI: http://localhost:{PORT}  (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass

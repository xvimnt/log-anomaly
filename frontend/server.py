"""Small web page to run the log monitor without the command line.

  .venv/bin/python frontend/server.py          # then open http://localhost:8765

1. pick the environment and copy each Sumo Logic query (ready to paste, environment filled in)
2. drag and drop the CSV exports (any file name: each one is recognized by its columns)
3. click Generate: runs log_anomaly.monitor on those files and shows the HTML report

Standard library only. Uploads go to data/ui/<session>/; reports to reports/ui_<env>_<session>.html.
"""
import contextlib
import io
import json
import os
import re
import shutil
import sys
import threading
import traceback
import uuid
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from log_anomaly import monitor  # noqa: E402
from log_anomaly.extract import load_env, load_query, load_settings  # noqa: E402
from log_anomaly.query import env_prefix  # noqa: E402

HERE = Path(__file__).resolve().parent
UPLOADS = ROOT / "data" / "ui"
REPORTS = ROOT / "reports"
PORT = int(os.environ.get("PORT", 8765))
LOCK = threading.Lock()   # one report at a time

# what each query is for, shown on the page (order = order on the page)
PURPOSE = {
    "app_errors": ("Errors", True, "ERROR/CRITICAL/FATAL lines of every application log except PHP (integration-py, "
                   "rabbitmq, mmint, notify, ...), grouped by error signature every 15 min."),
    "ci_errors": ("Errors", True, "ERROR lines of the PHP/CodeIgniter apps, grouped by error signature every 15 min."),
    "http_errors": ("Errors", True, "HTTP 5xx responses per site and endpoint, from the Apache/Nginx access logs. "
                    "Catches broken endpoints of apps whose error log is not in Sumo (e.g. duchamp in dev)."),
    "deploy_builds": ("Deploys", False, "Build ids in code paths (live-N, build-portal-N): a new id means a deploy."),
    "host_starts": ("Deploys", False, "New blue/green host groups (-BuildN): a new group means a deploy."),
    "app_restarts": ("Deploys", False, "All workers of an app restarting together (mmint): a deploy."),
    "http_counts": ("Traffic", False, "Requests and 4xx/5xx per host every 5 min, for the traffic model (prod only)."),
}

# columns that identify each export (Sumo names downloads "search-results-....csv")
SIGNATURES = {
    "deploy_builds": {"build", "first_seen", "last_seen"},
    "host_starts": {"first_active", "last_active", "active_slices"},
    "app_restarts": {"slice", "starts"},
    "errors": {"slice", "signature", "hits"},
    "errors_old": {"slice", "firma", "veces"},
    "http_counts": {"requests", "err_4xx", "err_5xx", "_sourcehost"},
}


def identify(path, filename):
    """Which query an export comes from, by its columns. ci_errors and app_errors have the same columns:
    the file name decides, else the signatures (app_errors ones start with the log file name)."""
    try:
        head = pd.read_csv(path, nrows=200)
    except Exception:  # noqa: BLE001
        raise ValueError("not a CSV export from Sumo Logic") from None
    cols = set(head.columns)
    for kind, need in SIGNATURES.items():
        if need <= cols:
            if not kind.startswith("errors"):
                return kind, head
            name = filename.lower()
            for q in ("http_errors", "ci_errors", "app_errors"):
                if q in name:
                    return q, head
            sig = head["signature" if "signature" in cols else "firma"].astype(str)
            if "line" not in cols and "linea" not in cols or sig.str.contains(r" HTTP 5\d\d ", regex=True).mean() > 0.5:
                return "http_errors", head
            return ("app_errors" if sig.str.contains(r"^\S+\.log\b", regex=True).mean() > 0.5 else "ci_errors"), head
    if {"requests", "err_4xx"} <= cols:
        raise ValueError("this export has no _sourcehost column: use the http_counts query from this page")
    raise ValueError("not an export of one of the queries on this page (columns: " + ", ".join(sorted(cols)[:8]) + ")")


def describe(path, kind):
    d = pd.read_csv(path)
    out = {"rows": len(d), "truncated": len(d) >= 100_000}
    for c in ("slice", "_timeslice", "first_seen", "first_active"):
        if c in d and len(d):
            t = pd.to_datetime(d[c].astype(str).str.replace(r"\.\d+ [-+]\d{4}$", "", regex=True), errors="coerce")
            end = d["last_seen"] if "last_seen" in d else d["last_active"] if "last_active" in d else None
            t2 = pd.to_datetime(end, errors="coerce") if end is not None else t
            out["range"] = f"{t.min():%b %d %H:%M} → {t2.max():%b %d %H:%M}"
            break
    if "project" in d:
        out["projects"] = int(d["project"].nunique())
    return out


def session_dir(sid):
    if not re.fullmatch(r"[a-f0-9]{8,32}", sid or ""):
        raise ValueError("bad session")
    return UPLOADS / sid


def list_files(folder):
    out = []
    for f in sorted(folder.glob("*.csv")) if folder.exists() else []:
        meta = json.loads((folder / (f.name + ".json")).read_text()) if (folder / (f.name + ".json")).exists() else {}
        out.append({"file": f.name, **meta})
    return out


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
                                   "traffic_envs": cfg["traffic_envs"], "session": uuid.uuid4().hex[:16]})
            if path == "/api/queries":
                env = q.get("env", "prod")
                files = load_settings()["monitor"]["queries"]
                return self._json([{"name": n, "group": PURPOSE[n][0], "required": PURPOSE[n][1],
                                    "purpose": PURPOSE[n][2], "text": load_query(files[n]["file"], env_prefix(env))}
                                   for n in PURPOSE])
            if path == "/api/files":
                return self._json(list_files(session_dir(q.get("session"))))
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
            if path == "/api/upload":
                return self._upload(q)
            if path == "/api/delete":
                folder = session_dir(q.get("session"))
                for f in (folder / Path(q["file"]).name, folder / (Path(q["file"]).name + ".json")):
                    f.unlink(missing_ok=True)
                return self._json(list_files(folder))
            if path == "/api/generate":
                return self._generate(q)
            if path == "/api/live":
                return self._live(q)
        except Exception as e:  # noqa: BLE001
            return self._json({"error": str(e)}, 400)
        self.send_error(404)

    def _upload(self, q):
        folder = session_dir(q.get("session"))
        folder.mkdir(parents=True, exist_ok=True)
        data = self.rfile.read(int(self.headers["Content-Length"]))
        tmp = folder / f".upload_{uuid.uuid4().hex}.csv"
        tmp.write_bytes(data)
        try:
            kind, _ = identify(tmp, q.get("name", ""))
        except Exception as e:  # noqa: BLE001
            tmp.unlink()
            return self._json({"error": f"{q.get('name')}: {e}"}, 400)
        n = 1 + len(list(folder.glob(f"{kind}_*.csv")))
        dest = folder / f"{kind}_{n}.csv"
        tmp.rename(dest)
        # the export's time range is not in the CSV: the monitor takes its end from when the file was saved,
        # so keep the time the browser reports for the original file
        if q.get("mtime"):
            t = int(q["mtime"]) / 1000
            os.utime(dest, (t, t))
        meta = {"query": kind, "original": q.get("name", ""), **describe(dest, kind)}
        (folder / (dest.name + ".json")).write_text(json.dumps(meta))
        return self._json(list_files(folder))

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

        def work():
            since, until, _ = monitor.fetch(env, folder, cfg)
            monitor.run(folder, env, since, until, report_path=report, live=True, lookback=hours)

        ok, text = _run_logged(work)
        ok = ok and report.exists()
        summary = next((l for l in text.splitlines() if " deploys (" in l), "")
        return self._json({"ok": ok, "report": f"/reports/{report.name}?t={uuid.uuid4().hex[:6]}" if ok else None,
                           "summary": summary, "log": text[-20000:]})

    def _generate(self, q):
        env = q.get("env", "prod")
        folder = session_dir(q.get("session"))
        if env not in load_settings()["monitor"]["environments"]:
            return self._json({"error": f"unknown environment {env}"}, 400)
        report = REPORTS / f"ui_{env}_{q['session']}.html"
        REPORTS.mkdir(exist_ok=True)
        log = io.StringIO()
        with LOCK, contextlib.redirect_stdout(log), contextlib.redirect_stderr(log):
            try:
                monitor.run(folder, env, report_path=report)
                ok = report.exists()
            except SystemExit as e:
                print(f"stopped: {e}")
                ok = False
            except Exception:  # noqa: BLE001
                traceback.print_exc()
                ok = False
        text = log.getvalue()
        summary = next((l for l in text.splitlines() if " deploys (" in l), "")
        return self._json({"ok": ok, "report": f"/reports/{report.name}?t={uuid.uuid4().hex[:6]}" if ok else None, "summary": summary,
                           "log": text[-20000:]})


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


def cleanup(days=2):
    """Remove upload folders older than a couple of days."""
    if not UPLOADS.exists():
        return
    now = pd.Timestamp.now().timestamp()
    for d in UPLOADS.iterdir():
        if d.is_dir() and now - d.stat().st_mtime > days * 86400:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    try:   # HTTPS to the Sumo API needs a CA bundle on macOS Python builds
        import certifi
        os.environ.setdefault("SSL_CERT_FILE", certifi.where())
    except ImportError:
        pass
    cleanup()
    os.chdir(ROOT)
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    print(f"Log monitor UI: http://localhost:{PORT}  (Ctrl+C to stop)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass

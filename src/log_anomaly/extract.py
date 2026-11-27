"""Descarga la historia de Sumo Logic, un dia y una query a la vez.

Es incremental: solo baja los dias que faltan en data/raw/, asi el reentrenamiento mensual
solo agrega el ultimo mes en vez de volver a escanear 6 meses.

Uso:
  python -m log_anomaly.extract                       # ultimos lookback_days (180) hasta ayer
  python -m log_anomaly.extract --days 7              # ultimos 7 dias
  python -m log_anomaly.extract --start 2026-06-01 --end 2026-06-30 --only http_counts
  python -m log_anomaly.extract --dry-run             # muestra que bajaria, sin llamar a Sumo

Credenciales por variables de entorno (o archivo .env): SUMO_ACCESS_ID, SUMO_ACCESS_KEY
"""
import argparse
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import yaml

from log_anomaly.sumo import SumoClient

ROOT = Path(__file__).resolve().parents[2]


def load_settings():
    return yaml.safe_load((ROOT / "config" / "settings.yaml").read_text())


def load_query(path):
    """Quita las lineas de comentario (//) antes de mandarla a Sumo."""
    lines = (ROOT / path).read_text().splitlines()
    return "\n".join(l for l in lines if not l.lstrip().startswith("//")).strip()


def load_env():
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


def out_path(name, day):
    return ROOT / "data" / "raw" / name / f"{day.isoformat()}.parquet"


def fetch_day(client, name, spec, day, tz):
    start = datetime.combine(day, datetime.min.time())
    df = client.run_aggregate(load_query(spec["file"]), start, start + timedelta(days=1), tz)
    keys = [k.lower() for k in spec["keys"]]
    for c in df.columns:
        if c not in keys:
            df[c] = pd.to_numeric(df[c], errors="coerce")
    p = out_path(name, day)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    df.to_parquet(tmp, index=False)
    tmp.rename(p)  # escritura atomica: un archivo existente siempre esta completo
    return name, day, len(df)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int)
    ap.add_argument("--start", type=date.fromisoformat)
    ap.add_argument("--end", type=date.fromisoformat)
    ap.add_argument("--only", action="append", help="nombre de query (se puede repetir)")
    ap.add_argument("--force", action="store_true", help="vuelve a bajar dias que ya existen")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    cfg = load_settings()
    today = datetime.now(timezone.utc).date()
    end = a.end or today - timedelta(days=1)                  # nunca el dia en curso (esta incompleto)
    start = a.start or end - timedelta(days=(a.days or cfg["training"]["lookback_days"]) - 1)
    queries = {k: v for k, v in cfg["queries"].items() if not a.only or k in a.only}

    days = [start + timedelta(days=i) for i in range((end - start).days + 1)]
    todo = [(n, s, d) for n, s in queries.items() for d in days
            if a.force or not out_path(n, d).exists()]
    print(f"{start} -> {end}: {len(days)} dias x {len(queries)} queries, faltan {len(todo)} jobs")
    if a.dry_run or not todo:
        for n, _, d in todo[:20]:
            print("  ", n, d)
        return

    load_env()
    if not os.environ.get("SUMO_ACCESS_ID") or not os.environ.get("SUMO_ACCESS_KEY"):
        sys.exit("Faltan SUMO_ACCESS_ID / SUMO_ACCESS_KEY (variables de entorno o .env)")
    s = cfg["sumo"]
    client = SumoClient(s["api_endpoint"], os.environ["SUMO_ACCESS_ID"], os.environ["SUMO_ACCESS_KEY"],
                        s["poll_seconds"], s["job_timeout_minutes"])

    failed = []
    with ThreadPoolExecutor(max_workers=s["max_parallel_jobs"]) as pool:
        futs = {pool.submit(fetch_day, client, n, spec, d, s["time_zone"]): (n, d) for n, spec, d in todo}
        for i, f in enumerate(as_completed(futs), 1):
            n, d = futs[f]
            try:
                _, _, rows = f.result()
                print(f"[{i}/{len(todo)}] {n} {d}: {rows} filas")
            except Exception as e:  # un dia fallido no detiene el resto; se reintenta en la siguiente corrida
                failed.append((n, d))
                print(f"[{i}/{len(todo)}] {n} {d}: ERROR {e}")
    if failed:
        sys.exit(f"{len(failed)} jobs fallaron; vuelve a correr el comando para reintentarlos")


if __name__ == "__main__":
    main()

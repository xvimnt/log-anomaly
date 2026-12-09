"""Print or write queries ready to paste in the Sumo UI (comments removed, environment filled in).

  python -m log_anomaly.query app_errors --env qa          # print one query
  python -m log_anomaly.query --list
  python -m log_anomaly.query --write                      # regenerate queries/<env>/ for every non-prod environment

The source of truth is queries/*.sumo ({{env}} placeholder). queries/qa/ and queries/dev/ are generated:
edit the source and run --write again, never edit the generated files.
"""
import argparse

from log_anomaly.extract import ROOT, load_query, load_settings


def env_prefix(env):
    """Environment name -> _sourceCategory prefix (config/settings.yaml, monitor.environments)."""
    return load_settings()["monitor"]["environments"].get(env, env)


def write_all():
    cfg = load_settings()["monitor"]
    names = sorted(f.stem for f in (ROOT / "queries").glob("*.sumo"))
    for env in cfg["environments"]:
        if env == "prod":
            continue
        out = ROOT / "queries" / env
        out.mkdir(exist_ok=True)
        for old in out.glob("*.sumo"):
            old.unlink()
        for n in names:
            (out / f"{n}.sumo").write_text(
                f"// GENERATED from queries/{n}.sumo for {env} - do not edit; run: python -m log_anomaly.query --write\n"
                + load_query(f"queries/{n}.sumo", env_prefix(env)) + "\n")
        print(f"queries/{env}/: {len(names)} queries")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("name", nargs="?", help="file name in queries/ without .sumo (e.g. app_errors)")
    ap.add_argument("--env", default="prod", help="prod (default), qa, dev (prefixes in config/settings.yaml)")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--write", action="store_true", help="regenerate queries/<env>/ for qa, dev, ...")
    a = ap.parse_args()
    if a.write:
        return write_all()
    if a.list or not a.name:
        for f in sorted((ROOT / "queries").glob("*.sumo")):
            print(f.stem)
        return
    print(load_query(f"queries/{a.name}.sumo", env_prefix(a.env)))


if __name__ == "__main__":
    main()

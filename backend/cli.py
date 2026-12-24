# -*- coding: utf-8 -*-
"""
Command-line backup for the web page. Uses exactly the same engine.

    python backend/cli.py --schema <schema> file1.gz file2.gz file3.gz file4.gz file5.gz
Options: --resume, --backup, --stop-on-warning, --yes (skip the confirmation), --list-schemas
"""
import argparse
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

sys.path.insert(0, str(Path(__file__).resolve().parent))
import engine  # noqa: E402

load_dotenv(Path(__file__).resolve().parent.parent / ".env")


def show(ev):
    t = ev["type"]
    if t == "action":
        print(f"{ev['n']:>4} {ev['time']} [{ev['status']:<5}] {ev['action'][:90]}  ->  {ev['message']}  ({ev['duration']:.3f}s)")
    elif t == "status":
        print(f"-- {ev['status'].upper()}: {ev['message']}")
    elif t == "counts":
        print(f"-- COUNT {ev['label'].upper()}: " + ", ".join(f"{k}={v}" for k, v in ev["counts"].items()))
    elif t == "summary":
        for r in ev["rows"]:
            print(f"   {r['table']:<26} before={r['before']} after={r['after']} file={r['file']} "
                  f"{engine.NEW_COLUMN}={r['column']} {r['status']}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("files", nargs="*")
    ap.add_argument("--schema")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--backup", action="store_true")
    ap.add_argument("--stop-on-warning", action="store_true")
    ap.add_argument("--yes", action="store_true")
    ap.add_argument("--list-schemas", action="store_true")
    a = ap.parse_args()

    cfg = {"host": os.getenv("DB_HOST", ""), "port": int(os.getenv("DB_PORT", "3306")),
           "user": os.getenv("DB_USER", ""), "password": os.getenv("DB_PASSWORD", ""),
           "ssl": os.getenv("DB_SSL", "false").lower() in ("1", "true", "yes"),
           "ssl_ca": os.getenv("DB_SSL_CA") or None}
    if a.list_schemas:
        for s in engine.list_schemas(cfg)["schemas"]:
            print(f"'{s['name']}'  {s['n_present']}/5 tables present")
        return 0
    if not a.schema or len(a.files) != 5:
        print("Give --schema and exactly 5 files.")
        return 2
    try:
        scripts = [engine.scan_file(Path(f)) for f in a.files]
    except engine.Fatal as e:
        print("ERROR:", e)
        return 2
    names = [s.table for s in scripts]
    if sorted(names) != sorted(engine.ALLOWED_TABLES):
        print("The 5 files must be one per table:", ", ".join(engine.ALLOWED_TABLES))
        return 2
    scripts.sort(key=lambda s: s.path.stat().st_size)
    for s in scripts:
        print(f"{s.path.name}: {s.table}, {len(s.insert_rows)} INSERT lines, {s.total_rows} rows")
    if not a.yes and input(f"Type the schema name ({a.schema}) to continue: ").strip() != a.schema:
        print("Cancelled.")
        return 0
    last = {}
    def emit(ev):
        show(ev)
        if ev["type"] == "status":
            last["s"] = ev["status"]
    engine.Runner(cfg, a.schema, scripts, emit, resume=a.resume, backup=a.backup,
                  stop_on_warning=a.stop_on_warning).run()
    return 0 if last.get("s") == "done" else 1


if __name__ == "__main__":
    sys.exit(main())

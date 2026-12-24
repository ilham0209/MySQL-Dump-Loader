# -*- coding: utf-8 -*-
"""
Local web server for the MySQL Dump Loader.

- Listens on 127.0.0.1 only (nobody else on the wifi can open it).
- Every /api call needs a random token that is created each time the server starts
  and is only in the link that Start.bat opens (protects against other web pages
  trying to call the local API).
- The database password is read from .env and is never sent to the browser.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import math
import os
import re
import secrets
import shutil
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path

from dotenv import load_dotenv
from flask import Flask, abort, jsonify, request, send_from_directory

sys.path.insert(0, str(Path(__file__).resolve().parent))
import engine  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"
WORK = ROOT / "workspace"
UPLOADS = WORK / "uploads"
LOGS = ROOT / "logs"
HISTORY = WORK / "history.json"

load_dotenv(ROOT / ".env")        # real environment variables win over .env

TOKEN = secrets.token_urlsafe(18)
app = Flask(__name__, static_folder=str(FRONTEND), static_url_path="")


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------
class State:
    def __init__(self):
        self.files: dict = {}          # id -> {"id","name","path","size","sha256","script"}
        self.run: "Run | None" = None
        self.lock = threading.Lock()


STATE = State()


def get_cfg() -> dict:
    return {
        "host": os.getenv("DB_HOST", "").strip(),
        "port": int(os.getenv("DB_PORT", "3306") or 3306),
        "user": os.getenv("DB_USER", "").strip(),
        "password": os.getenv("DB_PASSWORD", ""),
        "ssl": os.getenv("DB_SSL", "false").strip().lower() in ("1", "true", "yes"),
        "ssl_ca": os.getenv("DB_SSL_CA", "").strip() or None,
    }


def cfg_ok(cfg) -> bool:
    return bool(cfg["host"] and cfg["user"] and cfg["password"])


def file_card(f: dict) -> dict:
    ts = f["script"]
    return {
        "id": f["id"], "name": f["name"], "size": f["size"], "sha256": f["sha256"],
        "table": ts.table, "insert_lines": len(ts.insert_rows), "rows": ts.total_rows,
        "batches": math.ceil(len(ts.insert_rows) / engine.BATCH_LINES),
        "dump_completed": ts.dump_completed.isoformat(sep=" ") if ts.dump_completed else None,
        "source_db": ts.source_db, "server_version": ts.server_version,
    }


def history_read() -> list:
    try:
        return json.loads(HISTORY.read_text(encoding="utf-8"))
    except Exception:
        return []


def history_add(entry: dict):
    h = history_read()
    h.append(entry)
    HISTORY.write_text(json.dumps(h[-500:], indent=1), encoding="utf-8")


# --------------------------------------------------------------------------
# A run (background thread + event list the page polls)
# --------------------------------------------------------------------------
class Run:
    def __init__(self, schema: str, resume: bool):
        self.schema, self.resume = schema, resume
        self.events: list = []
        self.lock = threading.Lock()
        self.status, self.message = "running", "Starting ..."
        self.stop = threading.Event()
        self.started = time.time()
        LOGS.mkdir(parents=True, exist_ok=True)
        safe = re.sub(r"[^A-Za-z0-9_.-]", "_", schema)
        self.log_path = LOGS / f"run_{safe}_{dt.datetime.now():%Y%m%d_%H%M%S}.log"
        self._log = open(self.log_path, "a", encoding="utf-8")
        self.sha_by_table = {f["script"].table: f for f in STATE.files.values()}

    def _write_log(self, ev: dict):
        t = ev["type"]
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        if t == "action":
            line = (f"{ev['n']:>4}  {ev['time']}  [{ev['status'].upper():<5}] {ev['action']}  ->  "
                    f"{ev['message']}  ({ev['duration']:.3f} sec)")
        elif t == "status":
            line = f"{ts}  STATUS {ev['status']}: {ev['message']}"
        elif t == "counts":
            line = f"{ts}  COUNT {ev['label'].upper()}: " + ", ".join(f"{k}={v}" for k, v in ev["counts"].items())
        elif t == "table_done":
            line = f"{ts}  TABLE {ev['table']}: ok={ev['ok']} db_rows={ev['db_rows']} file_rows={ev['file_rows']}"
        elif t == "summary":
            line = f"{ts}  SUMMARY " + json.dumps(ev["rows"])
        else:
            return
        self._log.write(line + "\n")
        self._log.flush()

    def emit(self, ev: dict):
        with self.lock:
            ev["i"] = len(self.events)
            self.events.append(ev)
        self._write_log(ev)
        if ev["type"] == "status":
            self.status, self.message = ev["status"], ev["message"]
        elif ev["type"] == "table_done" and ev["ok"]:
            f = self.sha_by_table.get(ev["table"])
            if f:
                history_add({"sha256": f["sha256"], "file": f["name"], "table": ev["table"],
                             "schema": self.schema, "rows": ev["file_rows"],
                             "loaded_at": dt.datetime.now().isoformat(timespec="seconds")})


# --------------------------------------------------------------------------
# Guards
# --------------------------------------------------------------------------
@app.before_request
def guard():
    host = request.host.split(":")[0]
    if host not in ("127.0.0.1", "localhost"):
        abort(403)
    if request.path.startswith("/api/") and request.headers.get("X-Token") != TOKEN:
        abort(401)


@app.after_request
def no_cache(resp):
    resp.headers["Cache-Control"] = "no-store"
    return resp


def err(msg, code=400):
    return jsonify({"error": msg}), code


def run_active() -> bool:
    r = STATE.run
    return r is not None and r.status == "running"


# --------------------------------------------------------------------------
# API
# --------------------------------------------------------------------------
@app.get("/")
def index():
    return send_from_directory(FRONTEND, "index.html")


@app.get("/api/config")
def api_config():
    c = get_cfg()
    return jsonify({"host": c["host"], "port": c["port"], "user": c["user"], "ssl": c["ssl"],
                    "configured": cfg_ok(c), "production_schemas": engine.PRODUCTION_SCHEMAS,
                    "allowed_tables": engine.ALLOWED_TABLES, "count_tables": engine.COUNT_TABLES,
                    "steps": engine.STEPS, "new_column": engine.NEW_COLUMN})


@app.post("/api/connect")
def api_connect():
    c = get_cfg()
    if not cfg_ok(c):
        return err("The .env file is incomplete. Fill DB_HOST, DB_USER and DB_PASSWORD, then restart.")
    try:
        return jsonify(engine.list_schemas(c))
    except Exception as e:
        return err(f"Could not connect: {engine.err_text(e)}", 502)


@app.get("/api/state")
def api_state():
    r = STATE.run
    return jsonify({
        "files": [file_card(f) for f in STATE.files.values()],
        "run": None if r is None else {"status": r.status, "message": r.message, "schema": r.schema,
                                       "resume": r.resume, "log": str(r.log_path)},
    })


@app.put("/api/upload")
def api_upload():
    if run_active():
        return err("A load is running. Wait for it to finish or stop it first.", 409)
    name = re.sub(r"[^A-Za-z0-9_.-]", "_", request.args.get("name", "upload"))
    if not name.lower().endswith((".sql", ".gz")):
        return err(f"{name}: only .sql or .gz files are accepted.", 422)
    UPLOADS.mkdir(parents=True, exist_ok=True)
    fid = secrets.token_hex(4)
    dest = UPLOADS / f"{fid}_{name}"
    h, size = hashlib.sha256(), 0
    with open(dest, "wb") as out:
        while True:
            chunk = request.stream.read(1 << 20)
            if not chunk:
                break
            out.write(chunk)
            h.update(chunk)
            size += len(chunk)
    try:
        ts = engine.scan_file(dest)
    except engine.Fatal as e:
        dest.unlink(missing_ok=True)
        return err(str(e), 422)
    with STATE.lock:
        for f in STATE.files.values():
            if f["script"].table == ts.table:
                dest.unlink(missing_ok=True)
                return err(f"Table `{ts.table}` is already provided by '{f['name']}'. Remove that file first.", 409)
        STATE.files[fid] = {"id": fid, "name": name, "path": dest, "size": size,
                            "sha256": h.hexdigest(), "script": ts}
    return jsonify(file_card(STATE.files[fid]))


@app.delete("/api/upload/<fid>")
def api_remove(fid):
    if run_active():
        return err("A load is running.", 409)
    with STATE.lock:
        f = STATE.files.pop(fid, None)
    if f:
        f["path"].unlink(missing_ok=True)
    return jsonify({"ok": True})


@app.post("/api/reset")
def api_reset():
    if run_active():
        return err("A load is running.", 409)
    with STATE.lock:
        STATE.files.clear()
        STATE.run = None
    shutil.rmtree(UPLOADS, ignore_errors=True)
    return jsonify({"ok": True})


def schema_valid(c, schema: str) -> bool:
    if not schema or engine.is_hidden_schema(schema):
        return False
    try:
        names = [s["name"] for s in engine.list_schemas(c)["schemas"]]
    except Exception:
        return False
    return schema in names


@app.post("/api/review")
def api_review():
    body = request.get_json(silent=True) or {}
    schema = body.get("schema", "")
    c = get_cfg()
    if run_active():
        return err("A load is running; counts are not read now because tables are locked.", 409)
    if not schema_valid(c, schema):
        return err("Choose a valid schema first.")
    files = list(STATE.files.values())
    db = engine.Db(c, schema)
    try:
        db.connect()
        counts = db.count_all()
    except Exception as e:
        return err(f"Could not read the schema: {engine.err_text(e)}", 502)
    finally:
        db.close()

    by_table = {f["script"].table: f for f in files}
    rows, warnings = [], []
    for t in engine.ALLOWED_TABLES:
        f = by_table.get(t)
        cur = counts.get(t)
        item = {"table": t, "current": cur, "file": file_card(f) if f else None}
        if f is None:
            warnings.append({"level": "error", "text": f"No file yet for table `{t}`."})
        elif cur and f["script"].total_rows < 0.9 * cur:
            warnings.append({"level": "warn", "text":
                             f"`{t}`: the file has {f['script'].total_rows} rows but the schema currently has {cur}. "
                             f"That is more than 10% fewer. Is this the right file?"})
        rows.append(item)

    hist = history_read()
    for f in files:
        for h in hist:
            if h["sha256"] == f["sha256"] and h["schema"] == schema:
                warnings.append({"level": "warn", "text":
                                 f"'{f['name']}' is identical to a file already loaded into `{schema}` on "
                                 f"{h['loaded_at'].replace('T', ' ')}. Is this last month's file?"})
                break

    dates = [f["script"].dump_completed for f in files if f["script"].dump_completed]
    if len(dates) >= 2 and (max(dates) - min(dates)) > dt.timedelta(hours=6):
        warnings.append({"level": "warn", "text":
                         f"The dump dates of the files are far apart ({min(dates):%Y-%m-%d %H:%M} to "
                         f"{max(dates):%Y-%m-%d %H:%M}). They may come from different exports."})
    if dates and (dt.datetime.now() - max(dates)) > dt.timedelta(days=7):
        warnings.append({"level": "warn", "text":
                         f"The newest dump is {(dt.datetime.now() - max(dates)).days} days old."})
    srcs = {f["script"].source_db for f in files if f["script"].source_db}
    if len(srcs) > 1:
        warnings.append({"level": "warn", "text": "The files come from different source databases: " + ", ".join(sorted(srcs))})

    ready = all(r["file"] for r in rows)
    return jsonify({"schema": schema, "counts": counts, "rows": rows, "warnings": warnings, "ready": ready})


@app.post("/api/run/start")
def api_start():
    body = request.get_json(silent=True) or {}
    schema = body.get("schema", "")
    c = get_cfg()
    if not cfg_ok(c):
        return err("The .env file is incomplete.")
    if run_active():
        return err("A load is already running.", 409)
    if not schema_valid(c, schema):
        return err("Choose a valid schema first.")
    by_table = {f["script"].table: f["script"] for f in STATE.files.values()}
    missing = [t for t in engine.ALLOWED_TABLES if t not in by_table]
    if missing:
        return err("Missing files for: " + ", ".join(missing))
    scripts = [by_table[t] for t in sorted(by_table, key=lambda t: by_table[t].path.stat().st_size)]

    run = Run(schema, bool(body.get("resume")))
    STATE.run = run
    runner = engine.Runner(c, schema, scripts, run.emit, resume=bool(body.get("resume")),
                           backup=bool(body.get("backup")), stop_on_warning=bool(body.get("stop_on_warning")),
                           stop=run.stop)
    threading.Thread(target=runner.run, daemon=True).start()
    return jsonify({"ok": True, "log": str(run.log_path)})


@app.get("/api/run/events")
def api_events():
    r = STATE.run
    if r is None:
        return jsonify({"status": "idle", "message": "", "events": [], "next": 0})
    after = int(request.args.get("after", 0))
    with r.lock:
        evs = r.events[after:]
        nxt = len(r.events)
    return jsonify({"status": r.status, "message": r.message, "events": evs, "next": nxt,
                    "log": str(r.log_path), "schema": r.schema})


@app.post("/api/run/stop")
def api_stop():
    r = STATE.run
    if r is None or r.status != "running":
        return err("Nothing is running.", 409)
    r.stop.set()
    return jsonify({"ok": True})


# --------------------------------------------------------------------------
def free_port(start=8765) -> int:
    for p in range(start, start + 30):
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", p)) != 0:
                return p
    raise RuntimeError("No free port found")


def main():
    shutil.rmtree(UPLOADS, ignore_errors=True)         # never reuse files from an earlier session
    UPLOADS.mkdir(parents=True, exist_ok=True)
    port = int(os.getenv("LOADER_PORT", "0") or 0) or free_port()
    url = f"http://127.0.0.1:{port}/?t={TOKEN}"
    print("\n  MySQL Dump Loader")
    print(f"  Open this link if the browser does not open by itself:\n  {url}\n")
    print("  Keep this window open while loading. Press Ctrl+C to quit.\n")
    if os.getenv("LOADER_NO_BROWSER") != "1":
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    app.run(host="127.0.0.1", port=port, threaded=True, debug=False)


if __name__ == "__main__":
    main()

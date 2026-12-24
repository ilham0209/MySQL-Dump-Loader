
"""
    1. DROP TABLE
    2. CREATE TABLE
    3. LOCK TABLES ... WRITE
    4. INSERT   (5 INSERT lines per batch)
    5. UNLOCK TABLES
    6. VERIFY   (COUNT(*) in the database must equal the rows in the file)
    7. ALTER TABLE ... ADD COLUMN <marker column> int(11)
"""
from __future__ import annotations

import datetime as dt
import gzip
import itertools
import math
import os
import re
import threading
import time
import warnings
from dataclasses import dataclass, field
from pathlib import Path

import pymysql
from dotenv import load_dotenv

warnings.filterwarnings("ignore", category=pymysql.err.Warning)

BATCH_LINES = 5            # INSERT lines per batch
MAX_RECONNECT = 3          # reconnect attempts if the connection drops

load_dotenv(Path(__file__).resolve().parent.parent / ".env")


def env_list(key):
    return [x.strip() for x in os.getenv(key, "").split(",") if x.strip()]


PRODUCTION_SCHEMAS = env_list("LOADER_PRODUCTION_SCHEMAS")
NEW_COLUMN = os.getenv("LOADER_MARKER_COLUMN", "is_migrated")
ALTER_TEMPLATE = "ALTER TABLE `{t}` ADD COLUMN " + NEW_COLUMN + " int(11)"
ALLOWED_TABLES = env_list("LOADER_TABLES")
COUNT_TABLES = ALLOWED_TABLES + env_list("LOADER_COUNT_ONLY_TABLES")
COUNT_SQL = "SELECT\n" + ",\n".join(
    f"  (SELECT COUNT(*) FROM {t}) AS {t}" for t in COUNT_TABLES) + ";"

SYSTEM_SCHEMAS = {"mysql", "sys", "information_schema", "performance_schema"}
CONN_ERRNOS = {1053, 1317, 1927, 2002, 2003, 2006, 2013, 2055}

DROP_RE = re.compile(r"^DROP TABLE IF EXISTS `([^`]+)`;$")
CREATE_RE = re.compile(r"^CREATE TABLE `([^`]+)` \($")
LOCK_RE = re.compile(r"^LOCK TABLES `([^`]+)` WRITE;$")
STR_RE = re.compile(r"'[^'\\]*(?:\\.[^'\\]*)*'", re.S)     # a MySQL string literal
DUMPED_RE = re.compile(r"^-- Dump completed on (\d{4})-(\d{2})-(\d{2})\s+(\d{1,2}):(\d{2}):(\d{2})")


class Fatal(Exception):
    """An error that must stop the run, with a clear message."""


class Stopped(Exception):
    """The user asked to stop."""


def is_hidden_schema(name: str) -> bool:
    n = name.lower()
    return n in SYSTEM_SCHEMAS or n.startswith("azure_")


# --------------------------------------------------------------------------
# File parser (streaming: never loads a 580 MB file into memory)
# --------------------------------------------------------------------------
def open_text(path: Path):
    if str(path).lower().endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8", newline="\n")
    return open(path, "r", encoding="utf-8", newline="\n")


@dataclass
class TableScript:
    path: Path
    table: str = ""
    header_sets: list = field(default_factory=list)
    create_sql: str = ""
    insert_rows: list = field(default_factory=list)     # rows in each INSERT line
    dump_completed: dt.datetime | None = None
    source_db: str = ""
    server_version: str = ""

    @property
    def total_rows(self) -> int:
        return sum(self.insert_rows)

    @property
    def insert_prefix(self) -> str:
        return f"INSERT INTO `{self.table}` VALUES ("

    @property
    def drop_sql(self) -> str:
        return f"DROP TABLE IF EXISTS `{self.table}`;"

    @property
    def lock_sql(self) -> str:
        return f"LOCK TABLES `{self.table}` WRITE;"

    @property
    def unlock_sql(self) -> str:
        return "UNLOCK TABLES;"

    def batches(self, size: int, start_line: int = 0) -> int:
        return math.ceil((len(self.insert_rows) - start_line) / size)

    def cumulative(self) -> dict:
        """{rows so far: number of INSERT lines that produce exactly that many rows}"""
        out, total = {0: 0}, 0
        for i, r in enumerate(self.insert_rows, 1):
            total += r
            out[total] = i
        return out


def _read_meta(ts: TableScript, s: str):
    m = DUMPED_RE.match(s)
    if m:
        try:
            ts.dump_completed = dt.datetime(*[int(x) for x in m.groups()])
        except ValueError:
            pass
    elif s.startswith("-- Host:"):
        m = re.search(r"Database:\s*(\S+)", s)       # the host name is deliberately not kept
        if m:
            ts.source_db = m.group(1)
    elif s.startswith("-- Server version"):
        parts = s.split()
        if len(parts) >= 4:
            ts.server_version = parts[-1]


def scan_file(path: Path) -> TableScript:
    ts = TableScript(path=path)
    state = "header"      # header -> after_drop -> create_body -> after_create -> data -> done
    create_buf: list = []

    def bad(n, why):
        raise Fatal(f"{path.name} line {n}: {why}")

    try:
        for n, raw in enumerate(open_text(path), 1):
            line = raw.rstrip("\r\n")

            if state == "create_body":
                create_buf.append(line)
                if line.startswith(")") and line.endswith(";"):
                    ts.create_sql = "\n".join(create_buf)
                    state = "after_create"
                continue

            s = line.strip()
            if not s:
                continue
            if s.startswith("--"):
                _read_meta(ts, s)
                continue
            if s.startswith("/*M!"):
                continue
            if s.startswith("/*!"):
                if state == "header" and " SET " in s and s.endswith(";"):
                    ts.header_sets.append(s)
                continue

            if state == "header":
                m = DROP_RE.match(s)
                if not m:
                    bad(n, f"expected DROP TABLE, found: {s[:80]}")
                ts.table = m.group(1)
                state = "after_drop"
            elif state == "after_drop":
                m = CREATE_RE.match(s)
                if not m or m.group(1) != ts.table:
                    bad(n, f"expected CREATE TABLE `{ts.table}`, found: {s[:80]}")
                create_buf = [line]
                state = "create_body"
            elif state == "after_create":
                m = LOCK_RE.match(s)
                if not m or m.group(1) != ts.table:
                    bad(n, f"expected LOCK TABLES `{ts.table}` WRITE, found: {s[:80]}")
                state = "data"
            elif state == "data":
                if line.startswith(ts.insert_prefix) and line.endswith(");"):
                    ts.insert_rows.append(STR_RE.sub("''", line).count("),(") + 1)
                elif s == "UNLOCK TABLES;":
                    state = "done"
                else:
                    bad(n, f"unrecognised line in the data section: {s[:80]}")
            else:
                bad(n, f"statement after UNLOCK TABLES: {s[:80]}")
    except (OSError, EOFError, UnicodeDecodeError) as e:
        raise Fatal(f"{path.name}: cannot read the file ({e}). Is it a valid .sql or .gz dump?")

    if state != "done":
        raise Fatal(f"{path.name}: incomplete file (stopped at '{state}'). Is it a complete mysqldump of one table?")
    if not ts.insert_rows:
        raise Fatal(f"{path.name}: no INSERT lines found")
    if ts.table not in ALLOWED_TABLES:
        raise Fatal(f"{path.name}: table `{ts.table}` is not one of the 5 allowed tables")
    return ts


def iter_insert_statements(ts: TableScript):
    prefix = ts.insert_prefix
    for line in open_text(ts.path):
        if line.startswith(prefix):
            yield line.rstrip("\r\n")


# --------------------------------------------------------------------------
# Database access
# --------------------------------------------------------------------------
def is_conn_error(e: BaseException) -> bool:
    if isinstance(e, (pymysql.err.InterfaceError, OSError, TimeoutError)):
        return True
    return (isinstance(e, pymysql.err.OperationalError) and bool(e.args)
            and e.args[0] in CONN_ERRNOS)


def err_text(e: BaseException) -> str:
    if isinstance(e, pymysql.MySQLError) and len(e.args) >= 2:
        return f"Error Code: {e.args[0]}. {e.args[1]}"
    return str(e)


@dataclass
class Res:
    affected: int
    info: str
    warnings: int
    secs: float


class Db:
    """One connection. If `schema` is None no schema is selected (used to list schemas)."""

    def __init__(self, cfg: dict, schema: str | None = None, header_sets=()):
        self.cfg, self.schema, self.header_sets = cfg, schema, list(header_sets)
        self.conn = None

    def connect(self):
        self.close()
        kw = dict(
            host=self.cfg["host"], port=self.cfg["port"],
            user=self.cfg["user"], password=self.cfg["password"],
            charset="utf8mb4", autocommit=True, connect_timeout=30,
            read_timeout=1800, write_timeout=1800,
            max_allowed_packet=64 * 1024 * 1024,
        )
        if self.schema is not None:
            kw["database"] = self.schema
        if self.cfg.get("ssl_ca"):
            kw["ssl_ca"] = self.cfg["ssl_ca"]
        elif self.cfg.get("ssl"):
            kw["ssl"] = {"fake_flag_to_enable_tls": True}      # TLS without certificate check (like Workbench default)
        self.conn = pymysql.connect(**kw)
        with self.conn.cursor() as c:
            if self.schema is not None:
                c.execute("SELECT DATABASE()")
                active = c.fetchone()[0]
                if active != self.schema:
                    raise Fatal(f"Active schema is '{active}', not '{self.schema}'. Stopped.")
                c.execute("SET SESSION lock_wait_timeout = 60")
                for s in self.header_sets:        # same session settings as the dump header
                    c.execute(s)

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
            self.conn = None

    def exec(self, sql: str) -> Res:
        t0 = time.time()
        with self.conn.cursor() as c:
            c.execute(sql)
            affected = c.rowcount
            r = self.conn._result
            info, wc = "", 0
            if r is not None:
                m = getattr(r, "message", None)
                if isinstance(m, bytes):
                    m = m.decode("utf-8", "replace")
                m = (m or "").strip()
                mm = re.search(r"Records:.*", m)          # drop the length-prefix byte the driver leaves in front
                info = mm.group(0) if mm else "".join(ch for ch in m if ch.isprintable()).strip()
                wc = getattr(r, "warning_count", 0) or 0
        return Res(affected, info, wc, time.time() - t0)

    def scalar(self, sql: str, args=None):
        with self.conn.cursor() as c:
            c.execute(sql, args)
            return c.fetchone()[0]

    def table_exists(self, table: str) -> bool:
        return self.scalar("SELECT COUNT(*) FROM information_schema.tables "
                           "WHERE table_schema = DATABASE() AND table_name = %s", (table,)) > 0

    def column_exists(self, table: str, column: str) -> bool:
        return self.scalar("SELECT COUNT(*) FROM information_schema.columns "
                           "WHERE table_schema = DATABASE() AND table_name = %s AND column_name = %s",
                           (table, column)) > 0

    def count_table(self, table: str) -> int:
        return self.scalar(f"SELECT COUNT(*) FROM `{table}`")

    def count_all(self) -> dict:
        try:
            with self.conn.cursor() as c:
                c.execute(COUNT_SQL)
                return dict(zip(COUNT_TABLES, c.fetchone()))
        except pymysql.err.ProgrammingError as e:
            if e.args[0] != 1146:
                raise
            return {t: (self.count_table(t) if self.table_exists(t) else None) for t in COUNT_TABLES}


def list_schemas(cfg: dict) -> dict:
    """Connect without a schema; return server version and every visible non-system schema."""
    db = Db(cfg)
    db.connect()
    try:
        with db.conn.cursor() as c:
            c.execute("SELECT VERSION()")
            version = c.fetchone()[0]
            c.execute("SHOW DATABASES")
            names = [r[0] for r in c.fetchall() if not is_hidden_schema(r[0])]
            present: dict = {n: [] for n in names}
            marks = ",".join(["%s"] * len(COUNT_TABLES))
            c.execute("SELECT table_schema, table_name FROM information_schema.tables "
                      f"WHERE table_name IN ({marks})", COUNT_TABLES)
            for schema, table in c.fetchall():
                if schema in present:
                    present[schema].append(table)
        out = [{"name": n, "present": sorted(present[n]),
                "n_present": len([t for t in present[n] if t in ALLOWED_TABLES]),
                "production": n in PRODUCTION_SCHEMAS} for n in sorted(names, key=str.lower)]
        return {"version": version, "schemas": out}
    finally:
        db.close()


# --------------------------------------------------------------------------
# The run
# --------------------------------------------------------------------------
STEPS = ["DROP", "CREATE", "LOCK", "INSERT", "UNLOCK", "VERIFY", "ALTER"]


def fmt_secs(s: float) -> str:
    s = int(s)
    h, r = divmod(s, 3600)
    m, sec = divmod(r, 60)
    return f"{h}h {m:02d}m {sec:02d}s" if h else (f"{m}m {sec:02d}s" if m else f"{sec}s")


def short(sql: str, n: int = 150) -> str:
    one = " ".join(sql.split())
    return one if len(one) <= n else one[:n] + " ..."


class Runner:
    def __init__(self, cfg, schema, scripts, emit, *, resume=False, backup=False,
                 stop_on_warning=False, batch=BATCH_LINES, stop: threading.Event | None = None):
        self.cfg, self.schema, self.emit = cfg, schema, emit
        self.scripts = scripts            # ordered list of TableScript
        self.resume, self.backup = resume, backup
        self.stop_on_warning, self.batch = stop_on_warning, batch
        self.stop = stop or threading.Event()
        self.n = 0
        self._cur = None                  # (table, step) currently running

    # ---------- small helpers ----------
    def _status(self, status, message=""):
        self.emit({"type": "status", "status": status, "message": message})

    def _action(self, text, message, secs, status="ok"):
        self.n += 1
        self.emit({"type": "action", "n": self.n, "time": time.strftime("%H:%M:%S"),
                   "action": text, "message": message, "duration": round(secs, 3), "status": status})

    def _phase(self, table, step, state):
        if state == "running":
            self._cur = (table, step)
        elif self._cur == (table, step):
            self._cur = None
        self.emit({"type": "phase", "table": table, "step": step, "state": state})

    def _check_stop(self):
        if self.stop.is_set():
            raise Stopped()

    @staticmethod
    def _msg(res: Res) -> str:
        m = f"{res.affected} row(s) affected"
        if res.info:
            m += f" {res.info}"
        elif res.warnings:
            m += f", {res.warnings} warning(s)"
        return m

    def _do(self, db, sql, display=None, kind=""):
        t0 = time.time()
        try:
            res = db.exec(sql)
        except Exception as e:
            self._action(display or short(sql), err_text(e), time.time() - t0, "error")
            raise
        warn = bool(res.warnings) and kind == "insert"
        self._action(display or short(sql), self._msg(res), res.secs, "warn" if warn else "ok")
        return res

    def _count_table(self, db, t):
        t0 = time.time()
        sql = f"SELECT COUNT(*) FROM `{t}`"
        try:
            cnt = db.count_table(t)
        except Exception as e:
            self._action(sql, err_text(e), time.time() - t0, "error")
            raise
        self._action(sql, "1 row(s) returned", time.time() - t0)
        return cnt

    def _count_all(self, db, label):
        t0 = time.time()
        counts = db.count_all()
        self._action(short(COUNT_SQL, 170), "1 row(s) returned", time.time() - t0)
        self.emit({"type": "counts", "label": label, "counts": counts})
        return counts

    # ---------- resume logic ----------
    def _decide(self, db, ts):
        t = ts.table
        if not db.table_exists(t):
            return "full", 0
        cnt = db.count_table(t)
        has_col = db.column_exists(t, NEW_COLUMN)
        if cnt == ts.total_rows:
            return ("done" if has_col else "alter"), len(ts.insert_rows)
        if cnt == 0:
            return "full", 0
        k = ts.cumulative().get(cnt)
        if k is None:
            raise Fatal(f"{t}: the database has {cnt} rows, which does not fall exactly at the end of any INSERT "
                        f"line in the file (file total {ts.total_rows}). This may not be the same file as the "
                        f"earlier run, so Resume is not safe. Start again without Resume.")
        return "resume", k

    # ---------- phase 4 ----------
    def _insert_phase(self, db, ts, start_line):
        total_lines = len(ts.insert_rows)
        total_batches = math.ceil(total_lines / self.batch)
        cum = [0]
        for r in ts.insert_rows:
            cum.append(cum[-1] + r)
        lookup = ts.cumulative()
        t = ts.table

        k = start_line
        stmts = itertools.islice(iter_insert_statements(ts), k, None)
        t0, k0, retries = time.time(), k, 0

        while k < total_lines:
            self._check_stop()
            group = list(itertools.islice(stmts, self.batch))
            if not group:
                raise Fatal(f"{ts.path.name}: fewer INSERT lines than expected (stopped at {k}).")
            try:
                for i, st in enumerate(group):
                    label = f"INSERT INTO `{t}` VALUES (...)  [line {k + i + 1}/{total_lines}]"
                    t1 = time.time()
                    try:
                        res = db.exec(st)
                    except Exception as e:
                        if is_conn_error(e):
                            raise
                        self._action(label, err_text(e), time.time() - t1, "error")
                        raise
                    expect = ts.insert_rows[k + i]
                    bad = res.affected != expect
                    warn = res.warnings > 0
                    self._action(label, self._msg(res) + (f"   (file expects {expect})" if bad else ""),
                                 res.secs, "error" if bad else ("warn" if warn else "ok"))
                    if bad:
                        raise Fatal(f"{t}: INSERT line {k + i + 1} inserted {res.affected} rows but the file has {expect}. Stopped.")
                    if warn and self.stop_on_warning:
                        raise Fatal(f"{t}: INSERT line {k + i + 1} reported {res.warnings} warning(s) and 'stop on warnings' is on.")
            except Fatal:
                raise
            except Exception as e:
                if not is_conn_error(e):
                    raise
                retries += 1
                self._action(f"CONNECTION LOST during {t}", err_text(e), 0, "warn")
                if retries > MAX_RECONNECT:
                    raise Fatal(f"Connection lost {MAX_RECONNECT} times in a row. Check the network/wifi, then use Resume.")
                self._status("running", f"Connection lost. Reconnecting ({retries}/{MAX_RECONNECT}) ...")
                time.sleep(5 * retries)
                self._check_stop()
                db.connect()
                self._do(db, ts.lock_sql)                    # the lock was lost with the connection
                cnt = self._count_table(db, t)
                if cnt not in lookup:
                    raise Fatal(f"{t}: after reconnecting the database has {cnt} rows, which does not match the end of any "
                                f"INSERT line. Stopped; please check manually.")
                k = lookup[cnt]
                stmts = itertools.islice(iter_insert_statements(ts), k, None)
                self._status("running", f"Reconnected. Continuing {t} from INSERT line {k + 1}.")
                continue

            retries = 0
            k += len(group)
            el = time.time() - t0
            rate = (cum[k] - cum[k0]) / el if el > 0 else 0
            eta = (ts.total_rows - cum[k]) / rate if rate > 0 else 0
            self.emit({"type": "progress", "table": t, "batch": math.ceil(k / self.batch),
                       "batches": total_batches, "line": k, "lines": total_lines,
                       "rows": cum[k], "rows_total": ts.total_rows,
                       "elapsed": fmt_secs(el), "eta": fmt_secs(eta)})

    # ---------- phases 1-7 for one table ----------
    def _load_table(self, db, ts, mode, start_line):
        t = ts.table
        ph = lambda step, state: self._phase(t, step, state)
        locked = False
        try:
            if mode == "alter":
                for s in (1, 2, 3, 4, 5):
                    ph(s, "skipped")
            elif mode == "resume":
                ph(1, "skipped")
                ph(2, "skipped")
            else:
                ph(1, "running")
                if self.backup and db.table_exists(t):
                    bak = f"{t}_bak_{dt.date.today():%Y%m%d}"
                    if db.table_exists(bak):
                        raise Fatal(f"Backup table `{bak}` already exists. Remove or rename it first.")
                    self._do(db, f"RENAME TABLE `{t}` TO `{bak}`")
                self._do(db, ts.drop_sql)
                ph(1, "ok")
                self._check_stop()
                ph(2, "running")
                first = " ".join(ts.create_sql.split("\n")[:2])
                self._do(db, ts.create_sql, display=short(first, 140) + " ...")
                ph(2, "ok")

            if mode in ("full", "resume"):
                self._check_stop()
                ph(3, "running")
                self._do(db, ts.lock_sql)
                locked = True
                ph(3, "ok")
                if mode == "resume":
                    # An earlier run may still be finishing a statement on the server; the LOCK waited for it.
                    cnt = self._count_table(db, t)
                    new_start = ts.cumulative().get(cnt)
                    if new_start is None:
                        raise Fatal(f"{t}: after LOCK the database has {cnt} rows, which does not match the end of any "
                                    f"INSERT line. Stopped; please check manually.")
                    start_line = new_start
                ph(4, "running")
                self._insert_phase(db, ts, start_line)
                ph(4, "ok")
                ph(5, "running")
                self._do(db, ts.unlock_sql)
                locked = False
                ph(5, "ok")

            ph(6, "running")
            cnt = self._count_table(db, t)
            if cnt != ts.total_rows:
                ph(6, "error")
                self.emit({"type": "table_done", "table": t, "ok": False, "db_rows": cnt, "file_rows": ts.total_rows})
                raise Fatal(f"{t}: the database has {cnt} rows but the file has {ts.total_rows}. Stopped before ALTER.")
            ph(6, "ok")

            self._check_stop()
            ph(7, "running")
            self._status("running", f"{t}: running ALTER TABLE ... ADD COLUMN {NEW_COLUMN}. "
                                    f"Tables with a FULLTEXT index are rebuilt, so a big table can take several minutes. Please wait.")
            if db.column_exists(t, NEW_COLUMN):
                self._action(f"ALTER TABLE `{t}` ADD COLUMN {NEW_COLUMN}", f"skipped: column {NEW_COLUMN} already exists", 0)
                ph(7, "skipped")
            else:
                self._do(db, ALTER_TEMPLATE.format(t=t), kind="alter")
                ph(7, "ok")
            self.emit({"type": "table_done", "table": t, "ok": True, "db_rows": cnt, "file_rows": ts.total_rows})
        finally:
            if locked:
                try:
                    if db.conn is not None:
                        db.exec(ts.unlock_sql)
                except Exception:
                    pass          # the lock is released by the server when the connection closes

    # ---------- the whole run ----------
    def run(self):
        db = None
        t_all = time.time()
        try:
            self._status("running", f"Connecting to schema `{self.schema}` ...")
            db = Db(self.cfg, self.schema, self.scripts[0].header_sets)
            t0 = time.time()
            db.connect()
            self._action(f"CONNECT schema `{self.schema}`", "Connected", time.time() - t0)

            before = self._count_all(db, "before")           # before the first DROP

            plan = {ts.table: ("full", 0) for ts in self.scripts}
            if self.resume:
                for ts in self.scripts:
                    plan[ts.table] = self._decide(db, ts)
                    mode, k = plan[ts.table]
                    msg = {"full": "no usable partial data: full load",
                           "done": "already complete: skipped",
                           "alter": "data complete, only the ALTER is missing",
                           "resume": f"continue from INSERT line {k + 1}"}[mode]
                    self._action(f"RESUME CHECK `{ts.table}`", msg, 0, "info")

            for i, ts in enumerate(self.scripts, 1):
                self._check_stop()
                mode, k = plan[ts.table]
                self._status("running", f"[{i}/{len(self.scripts)}] {ts.table}")
                if mode == "done":
                    for s in range(1, 8):
                        self._phase(ts.table, s, "skipped")
                    self.emit({"type": "table_done", "table": ts.table, "ok": True,
                               "db_rows": ts.total_rows, "file_rows": ts.total_rows})
                    continue
                self._load_table(db, ts, mode, k)

            after = self._count_all(db, "after")             # after all 5 tables
            expected = {ts.table: ts.total_rows for ts in self.scripts}
            rows, all_ok = [], True
            for t in COUNT_TABLES:
                if t in expected:
                    ok = after[t] == expected[t]
                    col = db.column_exists(t, NEW_COLUMN) if after[t] is not None else False
                    ok = ok and col
                    status = "OK" if ok else ("MISMATCH" if after[t] != expected[t] else f"{NEW_COLUMN} missing")
                else:
                    ok = before[t] == after[t]
                    col, status = None, ("not touched" if ok else "CHANGED?")
                all_ok &= ok
                rows.append({"table": t, "before": before[t], "after": after[t],
                             "file": expected.get(t), "column": col, "status": status, "ok": ok})
            self.emit({"type": "summary", "rows": rows})
            took = fmt_secs(time.time() - t_all)
            if all_ok:
                self._status("done", f"All 5 tables loaded and verified in {took}.")
            else:
                self._status("failed", f"Finished in {took}, but some tables do not match. See the summary.")

        except Stopped:
            self._mark_error("stopped")
            self._status("stopped", "Stopped. The table lock has been released. Use Resume to continue.")
        except Fatal as e:
            self._mark_error()
            self._status("failed", str(e))
        except pymysql.MySQLError as e:
            self._mark_error()
            self._status("failed", f"Database error: {err_text(e)}. Fix the cause, then use Resume.")
        except Exception as e:                                   # never leave the page waiting forever
            self._mark_error()
            self._status("failed", f"Unexpected error: {e!r}")
        finally:
            if db is not None:
                db.close()

    def _mark_error(self, state="error"):
        if self._cur:
            self.emit({"type": "phase", "table": self._cur[0], "step": self._cur[1], "state": state})

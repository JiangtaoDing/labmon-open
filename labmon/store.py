"""内置 SQLite（WAL）混合存储层（#511 唯一实现，零第三方依赖，仅用 Python 标准库 sqlite3）。

统一承接服务端 4 张高频追加 / 多维检索热表，其余配置、远端 worker 文件与物化快照保持纯文件：
- events   （原 overview/events.jsonl，保留 365 天）+ event_hosts 多主机倒排表
- hostlog  （原 overview/hostlog/<host>.jsonl，保留 30 天）
- usage    （原 overview/usage/<host>.jsonl，保留 30 天）
- history  （原 projects/<id>/out/.labmon/history.jsonl，保留 history_hours）

数据库路径：<state_root>/labmon.db（权限 0o600，WAL 模式）。
连接策略：
- 进程内按库写锁（RLock）+ BEGIN IMMEDIATE 串行化写入，busy_timeout = 5000ms；
- 读连接设 PRAGMA query_only = ON，与写入在 WAL 下并发执行不阻塞；
- 每次读写在 finally 立即关闭连接并释放文件句柄，确保 Windows 测试临时目录清理与 backup.restore 挪移目录零锁冲突；
- 存量旧 JSONL 在首次读写对应表时自动一次性无损导入，事务 COMMIT 成功后改名为 *.migrated（标明「可删」，登记于 docs/concepts.md）；
- 在线一致冷备与恢复统一走 sqlite3.backup()（backup_to / restore_from）。
"""
from __future__ import annotations

from collections import OrderedDict
import contextlib
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import threading
import time

from .state import file_sig, iter_rows, state_dir, state_root

SCHEMA_VERSION = 1
DB_NAME = "labmon.db"
MIGRATED_SUFFIX = ".migrated"
_BUSY_TIMEOUT_MS = 5000
_CACHE_KB = 8192                 # 单连接 SQLite 页缓存上限 8 MiB，防长驻 RSS 爬坡
_MIGRATE_BATCH = 1000
_INIT_CACHE_MAX = 32
_CLEAN_DIR_CACHE_MAX = 64
_TABLES = ("events", "hostlog", "usage", "history")
_MIN_SQLITE_VERSION = (3, 24, 0)  # WAL + UPSERT（ON CONFLICT ... DO UPDATE）最低 SQLite 版本


def _require_sqlite_version() -> None:
    """校验运行期 SQLite 版本是否满足 WAL 与 UPSERT 语法最低要求（>= 3.24.0）。"""
    if sqlite3.sqlite_version_info < _MIN_SQLITE_VERSION:
        need = ".".join(str(x) for x in _MIN_SQLITE_VERSION)
        raise RuntimeError(
            f"内置 SQLite 存储需要 SQLite >= {need}（支持 WAL 与 UPSERT），当前环境为 {sqlite3.sqlite_version}"
        )

_LOCKS_GUARD = threading.Lock()
_DB_LOCKS: dict[str, threading.RLock] = {}
# db_path_str -> st_ino（确认库已建表且未删换；只用于跳过重复 DDL/WAL 初始化）
_INITIALIZED: OrderedDict[str, int] = OrderedDict()
# dir_path_str -> file_sig(dir)（确认 legacy hostlog/ 或 usage/ 目录下无待迁 *.jsonl，目录 mtime 变了即重扫）
_CLEAN_LEGACY_DIRS: OrderedDict[str, tuple[int, int, int]] = OrderedDict()


def db_path(root: Path | None = None) -> Path:
    """SQLite 数据库文件路径：<state_root>/labmon.db。"""
    return (root or state_root()) / DB_NAME


def is_db_file(name: str) -> bool:
    """判断文件名是否属于 SQLite 主库或 WAL/SHM/Journal 附属文件（backup._skip 与迁移排除共用）。"""
    return name == DB_NAME or name.startswith(DB_NAME + "-")


def is_migrated_file(name: str) -> bool:
    """判断文件名是否为一次性历史 JSONL 迁移后保留的回退备份（*.migrated 或 *.migrated.<ts>）。"""
    return name.endswith(MIGRATED_SUFFIX) or (MIGRATED_SUFFIX + ".") in name


def _db_lock(path: Path) -> threading.RLock:
    key = str(path)
    with _LOCKS_GUARD:
        lk = _DB_LOCKS.get(key)
        if lk is None:
            lk = threading.RLock()
            _DB_LOCKS[key] = lk
        return lk


def close_all(path: Path | None = None) -> None:
    """清理进程内初始化与目录扫描缓存（本模块每次操作后均立即关闭连接，此处供 backup.restore 与测试复位调用）。"""
    with USAGE_INDEX_LOCK:
        _UIDX.clear()
    with _LOCKS_GUARD:
        if path is None:
            _INITIALIZED.clear()
            _CLEAN_LEGACY_DIRS.clear()
        else:
            key = str(path)
            _INITIALIZED.pop(key, None)
            _CLEAN_LEGACY_DIRS.clear()


def _cat_kind_filter(cat: str, col: str) -> tuple[str | None, list[str], bool]:
    """按当前 records.EVENT_KINDS 动态将分类 cat 翻译为 kind 的 SQL 过滤条件（唯一口径，避免写盘固化派生 cat 列）。
    返回 (sql_clause_or_none, params, possible)：possible=False 表示当前无任何 kind 归入该分类，可直接短路返回空。"""
    from .records import EVENT_KINDS
    if cat == "queue":
        non_queue = sorted(k for k, meta in EVENT_KINDS.items() if meta[2] != "queue")
        if not non_queue:
            return None, [], True
        qs = ",".join("?" for _ in non_queue)
        return f"{col} NOT IN ({qs})", non_queue, True
    kinds = sorted(k for k, meta in EVENT_KINDS.items() if meta[2] == cat)
    if not kinds:
        return None, [], False
    qs = ",".join("?" for _ in kinds)
    return f"{col} IN ({qs})", kinds, True


def _num_ts(val, default: float = 0.0) -> float:
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        return float(val)
    return default


def _json_dumps(obj: dict, *, sort_keys: bool = False) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), sort_keys=sort_keys)


def _chmod_private(path: Path) -> None:
    """收紧数据库文件权限为 0o600（POSIX 生效，Windows 无 chmod 语义时忽略）。"""
    if os.name == "nt":
        return
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _create_private_file(path: Path) -> None:
    """若文件不存在，先以 0o600 原子建空文件，避免 SQLite 默认 umask 落盘过宽权限。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        return
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
    except FileExistsError:
        pass


def _open_conn(path: Path, *, readonly: bool = False) -> sqlite3.Connection:
    _require_sqlite_version()
    conn = sqlite3.connect(str(path), timeout=_BUSY_TIMEOUT_MS / 1000.0, isolation_level=None)
    try:
        conn.execute(f"PRAGMA busy_timeout = {_BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA temp_store = MEMORY")
        conn.execute(f"PRAGMA cache_size = -{_CACHE_KB}")
        conn.execute("PRAGMA foreign_keys = ON")
        if readonly:
            conn.execute("PRAGMA query_only = ON")
        else:
            conn.execute("PRAGMA synchronous = NORMAL")
    except Exception:
        conn.close()
        raise
    return conn


_DDL = (
    """
    CREATE TABLE IF NOT EXISTS store_meta (
        key TEXT PRIMARY KEY,
        val TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        t REAL NOT NULL,
        kind TEXT NOT NULL DEFAULT '',
        host TEXT,
        has_hosts INTEGER NOT NULL DEFAULT 0,
        project TEXT,
        target TEXT,
        who TEXT,
        report_id TEXT,
        to_user TEXT,
        payload TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS event_hosts (
        host TEXT NOT NULL,
        t REAL NOT NULL,
        event_id INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
        PRIMARY KEY (host, event_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_events_t ON events(t DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_events_kind_t ON events(kind, t DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_events_project_t ON events(project, t DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_events_host_t ON events(host, t DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_events_who_t ON events(who, t DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_events_report_id ON events(report_id, id DESC) WHERE report_id IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_events_to_user ON events(kind, to_user, t DESC) WHERE to_user IS NOT NULL",
    "CREATE INDEX IF NOT EXISTS idx_events_global_ovr ON events(kind, target, t DESC) WHERE host IS NULL AND has_hosts = 0",
    "CREATE INDEX IF NOT EXISTS idx_event_hosts_host_t ON event_hosts(host, t DESC, event_id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_event_hosts_eid ON event_hosts(event_id)",
    """
    CREATE TABLE IF NOT EXISTS hostlog (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        host TEXT NOT NULL,
        t REAL NOT NULL,
        kind TEXT NOT NULL DEFAULT '',
        project TEXT,
        target TEXT,
        who TEXT,
        dedup TEXT NOT NULL,
        payload TEXT NOT NULL,
        UNIQUE (host, dedup)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_hostlog_t ON hostlog(t DESC, host DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_hostlog_host_t ON hostlog(host, t DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_hostlog_kind_t ON hostlog(kind, t DESC, host DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_hostlog_project_t ON hostlog(project, t DESC, id DESC)",
    """
    CREATE TABLE IF NOT EXISTS usage (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        host TEXT NOT NULL,
        s REAL NOT NULL,
        t REAL NOT NULL,
        n TEXT NOT NULL,
        p TEXT NOT NULL DEFAULT '',
        root TEXT NOT NULL DEFAULT '',
        queue TEXT NOT NULL DEFAULT '',
        st TEXT NOT NULL DEFAULT '',
        wait REAL,
        u REAL,
        ngpu INTEGER NOT NULL DEFAULT 0,
        accel TEXT NOT NULL DEFAULT '',
        timeout_inst TEXT NOT NULL DEFAULT '',
        payload TEXT NOT NULL,
        UNIQUE (host, s, n, root, queue)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_usage_t ON usage(t DESC)",
    "CREATE INDEX IF NOT EXISTS idx_usage_host_t ON usage(host, t DESC)",
    "CREATE INDEX IF NOT EXISTS idx_usage_host_s ON usage(host, s DESC)",
    "CREATE INDEX IF NOT EXISTS idx_usage_project_t ON usage(p, t DESC)",
    "CREATE INDEX IF NOT EXISTS idx_usage_project_host_t ON usage(p, host, t DESC)",
    "CREATE INDEX IF NOT EXISTS idx_usage_queue_t ON usage(queue, t DESC)",
    """
    CREATE TABLE IF NOT EXISTS history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        project TEXT NOT NULL,
        host TEXT NOT NULL DEFAULT '',
        t REAL NOT NULL,
        ok INTEGER NOT NULL DEFAULT 1,
        payload TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_history_project_t ON history(project, t ASC, id ASC)",
    "CREATE INDEX IF NOT EXISTS idx_history_project_host_t ON history(project, host, t DESC, id DESC)",
    "CREATE INDEX IF NOT EXISTS idx_history_t ON history(t DESC)",
)


def _is_initialized(path: Path) -> bool:
    key = str(path)
    with _LOCKS_GUARD:
        ino = _INITIALIZED.get(key)
    if ino is None:
        return False
    try:
        st = os.stat(path)
    except OSError:
        with _LOCKS_GUARD:
            _INITIALIZED.pop(key, None)
        return False
    return st.st_ino == ino and st.st_size > 0


def _ensure_db(path: Path) -> None:
    _require_sqlite_version()
    if _is_initialized(path):
        return
    with _db_lock(path):
        if _is_initialized(path):
            return
        _create_private_file(path)
        conn = _open_conn(path, readonly=False)
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("BEGIN IMMEDIATE")
            for stmt in _DDL:
                conn.execute(stmt)
            conn.execute(
                "INSERT OR IGNORE INTO store_meta(key, val) VALUES ('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
            for tb in _TABLES:
                conn.execute(
                    "INSERT OR IGNORE INTO store_meta(key, val) VALUES (?, '0')",
                    (f"gen_{tb}",),
                )
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()
        _chmod_private(path)
        try:
            ino = os.stat(path).st_ino
        except OSError:
            return
        with _LOCKS_GUARD:
            key = str(path)
            _INITIALIZED[key] = ino
            _INITIALIZED.move_to_end(key)
            while len(_INITIALIZED) > _INIT_CACHE_MAX:
                _INITIALIZED.popitem(last=False)


@contextlib.contextmanager
def _write_tx(path: Path):
    _ensure_db(path)
    with _db_lock(path):
        conn = _open_conn(path, readonly=False)
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()


@contextlib.contextmanager
def _read_conn(path: Path):
    _ensure_db(path)
    conn = _open_conn(path, readonly=True)
    try:
        yield conn
    finally:
        conn.close()


def _bump_gen(conn: sqlite3.Connection, table: str) -> None:
    key = f"gen_{table}"
    conn.execute(
        "INSERT INTO store_meta(key, val) VALUES (?, '1') "
        "ON CONFLICT(key) DO UPDATE SET val = CAST(CAST(val AS INTEGER) + 1 AS TEXT)",
        (key,),
    )


def _get_gens(conn: sqlite3.Connection, tables: tuple[str, ...]) -> tuple[int, ...]:
    keys = [f"gen_{t}" for t in tables]
    qs = ",".join("?" for _ in keys)
    rows = dict(conn.execute(f"SELECT key, val FROM store_meta WHERE key IN ({qs})", keys).fetchall())
    out = []
    for k in keys:
        try:
            out.append(int(rows.get(k, "0")))
        except ValueError:
            out.append(0)
    return tuple(out)


# ==============================================================================
# 可删（#511 一次性历史 JSONL 自动无损导入，2026-12-03 引入；确认全部生产节点已迁完并过冷备保留期 2027-01-15 后可删）
# ==============================================================================

def _rename_migrated(path: Path) -> None:
    """事务 COMMIT 成功后将旧 JSONL 原地改名为 *.migrated（保留回退副本，若已存在则附时间戳防覆盖首份备份）。"""
    dst = path.with_name(path.name + MIGRATED_SUFFIX)
    if dst.exists():
        dst = path.with_name(f"{path.name}{MIGRATED_SUFFIX}.{int(time.time())}")
    try:
        os.replace(path, dst)
    except OSError:
        pass


def _legacy_dir_has_jsonl(d: Path) -> list[Path]:
    """快速探测目录内是否存在未迁移的 *.jsonl；无待迁文件时按目录 file_sig 缓存跳过 scandir。"""
    sig = file_sig(d)
    if sig is None:
        return []
    key = str(d)
    with _LOCKS_GUARD:
        if _CLEAN_LEGACY_DIRS.get(key) == sig:
            return []
    try:
        files = sorted(p for p in d.glob("*.jsonl") if p.is_file())
    except OSError:
        return []
    if not files:
        with _LOCKS_GUARD:
            _CLEAN_LEGACY_DIRS[key] = sig
            _CLEAN_LEGACY_DIRS.move_to_end(key)
            while len(_CLEAN_LEGACY_DIRS) > _CLEAN_DIR_CACHE_MAX:
                _CLEAN_LEGACY_DIRS.popitem(last=False)
    return files


def _mark_clean_dir(d: Path) -> None:
    sig = file_sig(d)
    key = str(d)
    with _LOCKS_GUARD:
        if sig is None:
            _CLEAN_LEGACY_DIRS.pop(key, None)
        else:
            _CLEAN_LEGACY_DIRS[key] = sig
            _CLEAN_LEGACY_DIRS.move_to_end(key)
            while len(_CLEAN_LEGACY_DIRS) > _CLEAN_DIR_CACHE_MAX:
                _CLEAN_LEGACY_DIRS.popitem(last=False)


def _already_migrated_sig(conn: sqlite3.Connection, meta_key: str, sig: tuple[int, int, int]) -> bool:
    row = conn.execute("SELECT val FROM store_meta WHERE key = ?", (meta_key,)).fetchone()
    if not row:
        return False
    try:
        info = json.loads(row[0])
        return isinstance(info, dict) and info.get("sig") == list(sig)
    except ValueError:
        return False


def _save_migrated_meta(conn: sqlite3.Connection, meta_key: str, sig: tuple[int, int, int], count: int) -> None:
    conn.execute(
        "INSERT INTO store_meta(key, val) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET val = excluded.val",
        (meta_key, _json_dumps({"t": round(time.time()), "rows": count, "sig": list(sig)})),
    )


def _insert_event_row(conn: sqlite3.Connection, ev: dict) -> None:
    t_val = _num_ts(ev.get("t"))
    kind = str(ev.get("kind") or "")
    eh = ev.get("host")
    host = str(eh) if eh is not None and eh != "" else None
    ehs = ev.get("hosts")
    host_list = [str(x) for x in ehs if x is not None and x != ""] if isinstance(ehs, list) else []
    has_hosts = 1 if host_list else 0
    proj = ev.get("project")
    project = str(proj) if proj is not None and proj != "" else None
    tgt = ev.get("target")
    target = str(tgt) if tgt is not None and tgt != "" else None
    w = ev.get("who")
    who = str(w) if w is not None and w != "" else None
    rid = ev.get("report_id")
    report_id = str(rid) if rid is not None and rid != "" else None
    tu = ev.get("to") if kind == "session_notify" else None
    to_user = str(tu).lower() if tu is not None and tu != "" else None
    payload = _json_dumps(ev)
    cur = conn.execute(
        "INSERT INTO events(t, kind, host, has_hosts, project, target, who, report_id, to_user, payload) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (t_val, kind, host, has_hosts, project, target, who, report_id, to_user, payload),
    )
    eid = cur.lastrowid
    all_hosts = set(host_list)
    if host is not None:
        all_hosts.add(host)
    if all_hosts:
        conn.executemany(
            "INSERT OR IGNORE INTO event_hosts(host, t, event_id) VALUES (?, ?, ?)",
            [(h, t_val, eid) for h in all_hosts],
        )


def _hostlog_params(hid: str, ev: dict) -> tuple:
    canon = _json_dumps(ev, sort_keys=True)
    dedup = hashlib.sha256(canon.encode("utf-8")).hexdigest()
    t_val = _num_ts(ev.get("t"))
    kind = str(ev.get("kind") or "")
    proj = ev.get("project")
    project = str(proj) if proj is not None and proj != "" else None
    tgt = ev.get("target")
    target = str(tgt) if tgt is not None and tgt != "" else None
    w = ev.get("who")
    who = str(w) if w is not None and w != "" else None
    return (hid, t_val, kind, project, target, who, dedup, canon)


def _usage_params(hid: str, row: dict) -> tuple | None:
    s_raw = row.get("s") if row.get("s") is not None else row.get("t0")
    t_raw = row.get("t") if row.get("t") is not None else row.get("t1")
    if isinstance(s_raw, bool) or isinstance(t_raw, bool):
        return None
    if not isinstance(s_raw, (int, float)) or not isinstance(t_raw, (int, float)):
        return None
    n_raw = row.get("n") if row.get("n") is not None else row.get("name")
    n_val = "" if n_raw is None else str(n_raw)
    p_raw = row.get("p") if row.get("p") is not None else row.get("project")
    p_val = "" if p_raw is None else str(p_raw)
    root_raw = row.get("root")
    root_val = "" if root_raw is None else str(root_raw)
    queue_raw = row.get("queue")
    queue_val = "" if queue_raw is None else str(queue_raw)
    st_val = "" if row.get("st") is None else str(row.get("st"))
    w_raw = row.get("wait")
    wait_val = float(w_raw) if isinstance(w_raw, (int, float)) and not isinstance(w_raw, bool) else None
    u_raw = row.get("u")
    u_val = float(u_raw) if isinstance(u_raw, (int, float)) and not isinstance(u_raw, bool) else None
    ngpu_raw = row.get("ngpu")
    if isinstance(ngpu_raw, int) and not isinstance(ngpu_raw, bool) and ngpu_raw >= 0:
        ngpu_val = ngpu_raw
    else:
        g_raw = row.get("g")
        ngpu_val = len(g_raw) if isinstance(g_raw, list) else 0
    accel_val = str(row.get("accel") or "").strip()
    tinst_val = str(row.get("timeout_inst") or "")
    payload = _json_dumps(row)
    return (
        hid, float(s_raw), float(t_raw), n_val, p_val, root_val, queue_val,
        st_val, wait_val, u_val, ngpu_val, accel_val, tinst_val, payload,
    )


def migrate_events() -> int:
    """可删（#511 迁移，2027-01-15 后可删）：一次性无损导入旧 overview/events.jsonl。"""
    ev_path = state_dir() / "events.jsonl"
    sig = file_sig(ev_path)
    if sig is None:
        return 0
    path = db_path()
    meta_key = "migrated:overview/events.jsonl"
    imported = 0
    with _write_tx(path) as conn:
        sig = file_sig(ev_path)
        if sig is None:
            return 0
        if not _already_migrated_sig(conn, meta_key, sig):
            for row in iter_rows(ev_path):
                if not isinstance(row, dict):
                    continue
                _insert_event_row(conn, row)
                imported += 1
            _save_migrated_meta(conn, meta_key, sig, imported)
            _bump_gen(conn, "events")
    _rename_migrated(ev_path)
    return imported


def migrate_hostlogs() -> int:
    """可删（#511 迁移，2027-01-15 后可删）：一次性无损导入旧 overview/hostlog/*.jsonl。"""
    hl_dir = state_dir() / "hostlog"
    files = _legacy_dir_has_jsonl(hl_dir)
    if not files:
        return 0
    path = db_path()
    total = 0
    done_files: list[Path] = []
    with _write_tx(path) as conn:
        for f in files:
            sig = file_sig(f)
            if sig is None:
                continue
            hid = f.stem
            meta_key = f"migrated:overview/hostlog/{f.name}"
            if not _already_migrated_sig(conn, meta_key, sig):
                batch: list[tuple] = []
                cnt = 0
                for row in iter_rows(f):
                    if not isinstance(row, dict):
                        continue
                    batch.append(_hostlog_params(hid, row))
                    if len(batch) >= _MIGRATE_BATCH:
                        before_c = conn.total_changes
                        conn.executemany(
                            "INSERT OR IGNORE INTO hostlog(host, t, kind, project, target, who, dedup, payload) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            batch,
                        )
                        cnt += conn.total_changes - before_c
                        batch.clear()
                if batch:
                    before_c = conn.total_changes
                    conn.executemany(
                        "INSERT OR IGNORE INTO hostlog(host, t, kind, project, target, who, dedup, payload) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                        batch,
                    )
                    cnt += conn.total_changes - before_c
                _save_migrated_meta(conn, meta_key, sig, cnt)
                total += cnt
            done_files.append(f)
        if done_files:
            _bump_gen(conn, "hostlog")
    for f in done_files:
        _rename_migrated(f)
    _mark_clean_dir(hl_dir)
    return total


def migrate_usage() -> int:
    """可删（#511 迁移，2027-01-15 后可删）：一次性无损导入旧 overview/usage/*.jsonl。"""
    us_dir = state_dir() / "usage"
    files = _legacy_dir_has_jsonl(us_dir)
    if not files:
        return 0
    path = db_path()
    total = 0
    done_files: list[Path] = []
    with _write_tx(path) as conn:
        for f in files:
            sig = file_sig(f)
            if sig is None:
                continue
            hid = f.stem
            meta_key = f"migrated:overview/usage/{f.name}"
            if not _already_migrated_sig(conn, meta_key, sig):
                batch: list[tuple] = []
                cnt = 0
                for row in iter_rows(f):
                    if not isinstance(row, dict):
                        continue
                    params = _usage_params(hid, row)
                    if params is None:
                        continue
                    batch.append(params)
                    if len(batch) >= _MIGRATE_BATCH:
                        before_c = conn.total_changes
                        conn.executemany(
                            "INSERT OR IGNORE INTO usage(host, s, t, n, p, root, queue, st, wait, u, ngpu, accel, timeout_inst, payload) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                            batch,
                        )
                        cnt += conn.total_changes - before_c
                        batch.clear()
                if batch:
                    before_c = conn.total_changes
                    conn.executemany(
                        "INSERT OR IGNORE INTO usage(host, s, t, n, p, root, queue, st, wait, u, ngpu, accel, timeout_inst, payload) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        batch,
                    )
                    cnt += conn.total_changes - before_c
                _save_migrated_meta(conn, meta_key, sig, cnt)
                total += cnt
            done_files.append(f)
        if done_files:
            _bump_gen(conn, "usage")
    for f in done_files:
        _rename_migrated(f)
    _mark_clean_dir(us_dir)
    return total


def migrate_history(project: str, *, legacy_path: Path | None = None, drop_host: str | None = None) -> int:
    """可删（#511 迁移，2027-01-15 后可删）：一次性无损导入旧项目 .labmon/history.jsonl。"""
    hp = legacy_path if legacy_path is not None else (state_root() / "projects" / project / "out" / ".labmon" / "history.jsonl")
    sig = file_sig(hp)
    if sig is None:
        return 0
    path = db_path()
    meta_key = f"migrated:history:{project}:{hp.resolve()}"
    imported = 0
    with _write_tx(path) as conn:
        sig = file_sig(hp)
        if sig is None:
            return 0
        if not _already_migrated_sig(conn, meta_key, sig):
            batch: list[tuple] = []
            for row in iter_rows(hp):
                if not isinstance(row, dict):
                    continue
                if drop_host is not None and row.get("host") == drop_host:
                    continue
                rt = _num_ts(row.get("t"))
                h_val = "" if row.get("host") is None else str(row.get("host"))
                ok_val = 1 if row.get("ok") else 0
                batch.append((project, h_val, rt, ok_val, _json_dumps(row)))
                if len(batch) >= _MIGRATE_BATCH:
                    conn.executemany(
                        "INSERT INTO history(project, host, t, ok, payload) VALUES (?, ?, ?, ?, ?)",
                        batch,
                    )
                    imported += len(batch)
                    batch.clear()
            if batch:
                conn.executemany(
                    "INSERT INTO history(project, host, t, ok, payload) VALUES (?, ?, ?, ?, ?)",
                    batch,
                )
                imported += len(batch)
            _save_migrated_meta(conn, meta_key, sig, imported)
            _bump_gen(conn, "history")
    _rename_migrated(hp)
    return imported


def migrate_all() -> dict[str, int]:
    """可删（#511 迁移，2027-01-15 后可删）：扫描状态根目录，一次性无损导入全部旧 JSONL。"""
    out = {
        "events": migrate_events(),
        "hostlog": migrate_hostlogs(),
        "usage": migrate_usage(),
        "history": 0,
    }
    p_root = state_root() / "projects"
    if p_root.is_dir():
        for d in sorted(p_root.iterdir()):
            if not d.is_dir() or d.is_symlink():
                continue
            hp = d / "out" / ".labmon" / "history.jsonl"
            if hp.is_file():
                out["history"] += migrate_history(d.name, legacy_path=hp)
    return out


# ==============================================================================
# 版本签名（O(1) 替代整目录 file_sig 扫描，供 HTTP 响应缓存与 disk/colab 失效使用）
# ==============================================================================

def _table_gen(*tables: str) -> tuple:
    path = db_path()
    if not path.is_file():
        return (str(path),) + (0,) * len(tables)
    with _read_conn(path) as conn:
        return (str(path),) + _get_gens(conn, tables)


def records_sig() -> tuple:
    """events 与 hostlog 的轻量单调版本签名（唯一实现），供 /records.json 与 /p/<id>/events.json 缓存失效。"""
    migrate_events()
    migrate_hostlogs()
    return (str(state_dir()),) + _table_gen("events", "hostlog")


def usage_sig() -> tuple:
    """usage 的轻量单调版本签名（唯一实现），供 /p/<id>/events.json、disk._view_sig 与 ephemeral.colab_sig 缓存失效。"""
    migrate_usage()
    return (str(state_dir()),) + _table_gen("usage")


# ==============================================================================
# events 读写与检索
# ==============================================================================

def append_events(rows: list[dict], *, keep_s: float | None = None, t: float | None = None) -> int:
    """批量写入看板事件（events + event_hosts），并按保留期索引裁剪过期行。"""
    if not rows:
        return 0
    migrate_events()
    now = time.time() if t is None else float(t)
    path = db_path()
    with _write_tx(path) as conn:
        for ev in rows:
            _insert_event_row(conn, ev)
        if keep_s is not None:
            conn.execute("DELETE FROM events WHERE t < ?", (now - keep_s,))
        _bump_gen(conn, "events")
    return len(rows)


def find_report(report_id: str) -> dict | None:
    """按 report_id 索引定位最新一条 kind='report' 记录（triage_report 专用）。"""
    migrate_events()
    path = db_path()
    if not path.is_file():
        return None
    with _read_conn(path) as conn:
        row = conn.execute(
            "SELECT payload FROM events WHERE kind = 'report' AND report_id = ? ORDER BY id DESC LIMIT 1",
            (report_id,),
        ).fetchone()
    if not row:
        return None
    try:
        got = json.loads(row[0])
        return got if isinstance(got, dict) else None
    except ValueError:
        return None


def latest_report_triage() -> dict[str, dict]:
    """经 idx_events_kind_t 索引读取 report_triage，复用 records._collect_triage 唯一聚合每条 report_id 的最新回执。"""
    migrate_events()
    path = db_path()
    if not path.is_file():
        return {}
    with _read_conn(path) as conn:
        rows = conn.execute(
            "SELECT payload FROM events WHERE kind = 'report_triage' AND report_id IS NOT NULL ORDER BY id ASC"
        ).fetchall()
    evs: list[dict] = []
    for (raw,) in rows:
        try:
            e = json.loads(raw)
        except ValueError:
            continue
        if isinstance(e, dict):
            evs.append(e)
    from .records import _collect_triage
    return _collect_triage(evs)


def query_session_notify(to_user: str, since: float) -> list[dict]:
    """按 (kind='session_notify', to_user, t) 复合索引读取 24h 内已发出的会话推送事件。"""
    migrate_events()
    path = db_path()
    if not path.is_file():
        return []
    to_k = to_user.lower()
    with _read_conn(path) as conn:
        rows = conn.execute(
            "SELECT payload FROM events WHERE kind = 'session_notify' AND to_user = ? AND t >= ? ORDER BY id ASC",
            (to_k, since),
        ).fetchall()
    out: list[dict] = []
    for (raw,) in rows:
        try:
            e = json.loads(raw)
            if isinstance(e, dict):
                out.append(e)
        except ValueError:
            continue
    return out


def iter_records_merged(
    *,
    since: float = 0.0,
    before: float | None = None,
    host: str | None = None,
    cat: str | None = None,
    who: str | None = None,
    include_hostlog: bool = True,
    chunk_size: int = 256,
):
    """按严格倒序流式归并 hostlog 与 events（唯一实现，O(chunk) 内存，支持调用方命中 limit 后立即早停并关闭游标）。
    产出 (t, host_stem_or_none, event_dict)（hostlog 行第 2 项为非 None 主机名，events 行第 2 项为 None）：
    同秒排序与原实现逐条等价：hostlog（按 host DESC, id DESC）优先于 events（按 id DESC）。"""
    migrate_events()
    if include_hostlog:
        migrate_hostlogs()
    path = db_path()
    if not path.is_file():
        return

    ev_clauses = ["e.t > 0", "e.t >= ?"]
    ev_params: list = [since]
    if before is not None:
        ev_clauses.append("e.t < ?")
        ev_params.append(before)
    if cat:
        ev_cat_sql, ev_cat_params, possible = _cat_kind_filter(cat, "e.kind")
        if not possible:
            return
        if ev_cat_sql:
            ev_clauses.append(ev_cat_sql)
            ev_params.extend(ev_cat_params)
    if who:
        ev_clauses.append("(e.who = ? OR e.who IS NULL OR e.who = '')")
        ev_params.append(who)
    if host:
        ev_sql = (
            "SELECT e.t, e.id, e.payload FROM event_hosts eh "
            "JOIN events e ON e.id = eh.event_id "
            f"WHERE eh.host = ? AND {' AND '.join(ev_clauses)} "
            "ORDER BY e.t DESC, e.id DESC"
        )
        ev_params = [host] + ev_params
    else:
        ev_sql = (
            "SELECT e.t, e.id, e.payload FROM events e "
            f"WHERE {' AND '.join(ev_clauses)} "
            "ORDER BY e.t DESC, e.id DESC"
        )

    hl_sql = ""
    hl_params: list = []
    if include_hostlog:
        hl_clauses = ["t > 0", "t >= ?"]
        hl_params = [since]
        if before is not None:
            hl_clauses.append("t < ?")
            hl_params.append(before)
        if host:
            hl_clauses.append("host = ?")
            hl_params.append(host)
        if cat:
            hl_cat_sql, hl_cat_params, _ = _cat_kind_filter(cat, "kind")
            if hl_cat_sql:
                hl_clauses.append(hl_cat_sql)
                hl_params.extend(hl_cat_params)
        if who:
            hl_clauses.append("(who = ? OR who IS NULL OR who = '')")
            hl_params.append(who)
        hl_sql = (
            "SELECT t, host, id, payload FROM hostlog "
            f"WHERE {' AND '.join(hl_clauses)} "
            "ORDER BY t DESC, host DESC, id DESC"
        )

    def _chunk_iter(cur: sqlite3.Cursor):
        while True:
            batch = cur.fetchmany(chunk_size)
            if not batch:
                return
            for item in batch:
                yield item

    with _read_conn(path) as conn:
        ev_cur = conn.execute(ev_sql, ev_params)
        ev_it = _chunk_iter(ev_cur)
        hl_cur = conn.execute(hl_sql, hl_params) if include_hostlog else None
        hl_it = _chunk_iter(hl_cur) if hl_cur is not None else iter(())

        def _next_ev():
            for et, eid, raw in ev_it:
                try:
                    e = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(e, dict):
                    return (float(et), 0, "", int(eid), e)
            return None

        def _next_hl():
            for et, h, eid, raw in hl_it:
                try:
                    e = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(e, dict):
                    return (float(et), 1, str(h), int(eid), e)
            return None

        cur_ev = _next_ev()
        cur_hl = _next_hl()
        try:
            while cur_ev is not None or cur_hl is not None:
                if cur_hl is not None and (cur_ev is None or cur_hl[:4] >= cur_ev[:4]):
                    yield cur_hl[0], cur_hl[2], cur_hl[4]
                    cur_hl = _next_hl()
                else:
                    yield cur_ev[0], None, cur_ev[4]
                    cur_ev = _next_ev()
        finally:
            ev_cur.close()
            if hl_cur is not None:
                hl_cur.close()


def query_project_events(
    pid: str,
    hosts: list[str],
    since: float,
) -> tuple[dict[str, list[dict]], list[dict], dict[str, list[dict]]]:
    """按复合索引定向读取项目页时间线所需的 (events_by_host, global_overrides, hostlog_by_host)，绝不扫无关主机。"""
    migrate_events()
    migrate_hostlogs()
    uniq_hosts = list(dict.fromkeys(h for h in hosts if Path(h).name == h))
    ev_by_host: dict[str, list[dict]] = {h: [] for h in uniq_hosts}
    glob_rows: list[dict] = []
    hl_by_host: dict[str, list[dict]] = {h: [] for h in uniq_hosts}
    path = db_path()
    if not path.is_file():
        return ev_by_host, glob_rows, hl_by_host
    with _read_conn(path) as conn:
        if uniq_hosts:
            qs = ",".join("?" for _ in uniq_hosts)
            for h, raw in conn.execute(
                f"SELECT eh.host, e.payload FROM event_hosts eh JOIN events e ON e.id = eh.event_id "
                f"WHERE eh.host IN ({qs}) AND eh.t >= ? ORDER BY e.id ASC",
                [*uniq_hosts, since],
            ).fetchall():
                try:
                    e = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(e, dict) and h in ev_by_host:
                    ev_by_host[h].append(e)
            for h, raw in conn.execute(
                f"SELECT host, payload FROM hostlog "
                f"WHERE host IN ({qs}) AND t >= ? ORDER BY id ASC",
                [*uniq_hosts, since],
            ).fetchall():
                try:
                    e = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(e, dict) and h in hl_by_host:
                    hl_by_host[h].append(e)
        for (raw,) in conn.execute(
            "SELECT payload FROM events "
            "WHERE host IS NULL AND has_hosts = 0 AND kind = 'override' AND target = ? AND t >= ? "
            "ORDER BY id ASC",
            (pid, since),
        ).fetchall():
            try:
                e = json.loads(raw)
            except ValueError:
                continue
            if isinstance(e, dict):
                glob_rows.append(e)
    return ev_by_host, glob_rows, hl_by_host


# ==============================================================================
# hostlog 读写与检索
# ==============================================================================

def keep_hostlog(
    hid: str,
    events: list[dict],
    *,
    t: float,
    keep_s: float | None = None,
    skip_kinds: set[str] | frozenset[str] = frozenset(),
) -> int:
    """将 worker 事件去重写入 hostlog（UNIQUE(host, dedup)）并按保留期索引裁剪旧行（keep_s=None 时不裁剪）。"""
    if not events:
        return 0
    migrate_hostlogs()
    cutoff = None if keep_s is None else (t - keep_s)
    batch: list[tuple] = []
    seen_dedup: set[str] = set()
    for e in events:
        if not isinstance(e, dict):
            continue
        if e.get("kind") in skip_kinds or (cutoff is not None and _num_ts(e.get("t")) < cutoff):
            continue
        params = _hostlog_params(hid, e)
        dk = params[6]
        if dk in seen_dedup:
            continue
        seen_dedup.add(dk)
        batch.append(params)
    if not batch:
        return 0
    path = db_path()
    inserted = 0
    with _write_tx(path) as conn:
        before_changes = conn.total_changes
        conn.executemany(
            "INSERT OR IGNORE INTO hostlog(host, t, kind, project, target, who, dedup, payload) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            batch,
        )
        inserted = conn.total_changes - before_changes
        deleted = 0
        if cutoff is not None:
            del_cur = conn.execute("DELETE FROM hostlog WHERE host = ? AND t < ?", (hid, cutoff))
            deleted = max(0, del_cur.rowcount)
        if inserted > 0 or deleted > 0:
            _bump_gen(conn, "hostlog")
    return inserted


# ==============================================================================
# usage 读写、删除与复合索引检索
# ==============================================================================

def keep_usage(
    hid: str,
    rows: list[dict],
    *,
    t: float,
    keep_s: float | None = None,
    replace_keys: set[tuple[int, str, str, str]] | None = None,
) -> int:
    """将已格式化的用量行去重写入 usage（UNIQUE(host, s, n, root, queue)）并裁剪保留期前旧行（keep_s=None 时不裁剪）。
    replace_keys 非空时在同一事务内先删同 (round(s), n, root, queue) 旧行再写入，保证原子替换。"""
    if not rows and not replace_keys:
        return 0
    migrate_usage()
    cutoff = None if keep_s is None else (t - keep_s)
    batch: list[tuple] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        params = _usage_params(hid, r)
        if params is None or (cutoff is not None and params[2] < cutoff):
            continue
        batch.append(params)
    if not batch and not replace_keys:
        return 0
    path = db_path()
    changed = 0
    with _write_tx(path) as conn:
        if replace_keys:
            changed += _delete_usage_keys_in_tx(conn, hid, replace_keys)
        if batch:
            before_c = conn.total_changes
            conn.executemany(
                "INSERT OR IGNORE INTO usage(host, s, t, n, p, root, queue, st, wait, u, ngpu, accel, timeout_inst, payload) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                batch,
            )
            changed += conn.total_changes - before_c
        if cutoff is not None:
            del_cur = conn.execute("DELETE FROM usage WHERE host = ? AND t < ?", (hid, cutoff))
            changed += max(0, del_cur.rowcount)
        if changed > 0:
            _bump_gen(conn, "usage")
    return changed


def _delete_usage_keys_in_tx(
    conn: sqlite3.Connection,
    hid: str,
    keys: set[tuple[int, str, str, str]],
) -> int:
    deleted = 0
    for s_i, name, root, queue in keys:
        cands = conn.execute(
            "SELECT id, s FROM usage WHERE host = ? AND n = ? AND root = ? AND queue = ?",
            (hid, str(name or ""), str(root or ""), str(queue or "")),
        ).fetchall()
        ids = [row_id for row_id, row_s in cands if round(float(row_s)) == int(s_i)]
        if ids:
            qs = ",".join("?" for _ in ids)
            cur = conn.execute(f"DELETE FROM usage WHERE id IN ({qs})", ids)
            deleted += max(0, cur.rowcount)
    if deleted:
        _bump_gen(conn, "usage_del")      # 按键删了中间的行：usage_index 的增量索引要从头建（只按保留期删最旧的不算，见 usage_index）
    return deleted


def drop_usage_rows(hid: str, keys: set[tuple[int, str, str, str]]) -> int:
    """从 usage 表按 (round(s), n, root, queue) 原子移除指定主机的记录（供 ephemeral 超时重连修正）。"""
    if not keys:
        return 0
    migrate_usage()
    path = db_path()
    if not path.is_file():
        return 0
    with _write_tx(path) as conn:
        deleted = _delete_usage_keys_in_tx(conn, hid, keys)
        if deleted > 0:
            _bump_gen(conn, "usage")
    return deleted


def has_usage(hid: str) -> bool:
    """该主机在 usage 表中是否已有记录（替代 overview.fetch 对 usage/<hid>.jsonl.exists() 的检查）。"""
    migrate_usage()
    path = db_path()
    if not path.is_file():
        return False
    with _read_conn(path) as conn:
        row = conn.execute("SELECT 1 FROM usage WHERE host = ? LIMIT 1", (hid,)).fetchone()
    return row is not None


def query_usage(
    *,
    host: str | None = None,
    hosts: list[str] | set[str] | tuple[str, ...] | None = None,
    exclude_host: str | None = None,
    project: str | None = None,
    projects: list[str] | set[str] | tuple[str, ...] | None = None,
    exclude_project: str | None = None,
    since_t: float | None = None,
    since_s: float | None = None,
    queue: str | None = None,
    name: str | None = None,
    timeout_inst: str | None = None,
    require_root: bool = False,
    require_wait: bool = False,
    st_in: list[str] | set[str] | tuple[str, ...] | None = None,
    order_by: str = "id ASC",
) -> list[tuple[str, dict]]:
    """usage 表统一复合索引查询入口（occupancy / sched_view / gpu_mine / _attempts / _hist_payload / disk / waits / ephemeral / queuectl 共用）。"""
    migrate_usage()
    path = db_path()
    if not path.is_file():
        return []
    clauses: list[str] = []
    params: list = []
    if host is not None:
        clauses.append("host = ?")
        params.append(host)
    if hosts is not None:
        hlist = list(dict.fromkeys(hosts))
        if not hlist:
            return []
        qs = ",".join("?" for _ in hlist)
        clauses.append(f"host IN ({qs})")
        params.extend(hlist)
    if exclude_host is not None:
        clauses.append("host != ?")
        params.append(exclude_host)
    if project is not None:
        clauses.append("p = ?")
        params.append(project)
    if projects is not None:
        plist = list(dict.fromkeys(projects))
        if not plist:
            return []
        qs = ",".join("?" for _ in plist)
        clauses.append(f"p IN ({qs})")
        params.extend(plist)
    if exclude_project is not None:
        clauses.append("p != ?")
        params.append(exclude_project)
    if since_t is not None:
        clauses.append("t >= ?")
        params.append(since_t)
    if since_s is not None:
        clauses.append("s >= ?")
        params.append(since_s)
    if queue is not None:
        clauses.append("queue = ?")
        params.append(queue)
    if name is not None:
        clauses.append("n = ?")
        params.append(name)
    if timeout_inst is not None:
        clauses.append("timeout_inst = ?")
        params.append(timeout_inst)
    if require_root:
        clauses.append("root != ''")
    if require_wait:
        clauses.append("wait IS NOT NULL")
    if st_in is not None:
        slist = sorted({str(x) for x in st_in})
        if not slist:
            return []
        clauses.append(f"st IN ({','.join('?' for _ in slist)})")
        params.extend(slist)
    allowed_orders = {"id ASC", "id DESC", "t ASC, id ASC", "t DESC, id DESC", "s ASC, id ASC", "s DESC, id DESC"}
    ob = order_by if order_by in allowed_orders else "id ASC"
    where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
    sql = f"SELECT host, payload FROM usage{where} ORDER BY {ob}"
    with _read_conn(path) as conn:
        rows = conn.execute(sql, params).fetchall()
    out: list[tuple[str, dict]] = []
    for h, raw in rows:
        try:
            r = json.loads(raw)
        except ValueError:
            continue
        if isinstance(r, dict):
            out.append((str(h), r))
    return out


_UIDX: dict[str, tuple] = {}          # usage_index：索引名 → ((库路径, inode, usage_del 代号), 已读到的最大 id, 调用方的索引对象)
USAGE_INDEX_LOCK = threading.RLock()    # 读 usage_index 返回的索引对象时持着它：下一次增量会原地改同一个对象


def usage_index(name: str, new, add):
    """usage 表的增量索引（唯一实现，#609 的按文件索引搬到 SQLite 上）：按 name 缓存调用方自己的索引对象，只存定位（行 id）不存整行。
    表只插入时只把 id 比上次大的新行 [(id, 主机, 行)] 交给 add(idx, rows)（AUTOINCREMENT 的 id 单调，写事务串行，提交次序即 id 次序）；
    换了库（恢复、测试换状态目录）或按键删过中间的行（usage_del 代号变了：替换、重连修正）就 idx = new() 从头 add。
    按保留期删最旧的行不让索引失效：调用方挑行时自己按保留期截断，挑出的 id 取回时不在了（usage_rows_by_id 少了）就 usage_index_drop 后重挑。
    返回 idx，库还没建返回 None。"""
    migrate_usage()
    path = db_path()
    with USAGE_INDEX_LOCK:
        try:
            ino = os.stat(path).st_ino
        except OSError:
            _UIDX.pop(name, None)
            return None
        with _read_conn(path) as conn:
            ver = (str(path), ino) + _get_gens(conn, ("usage_del",))
            hit = _UIDX.get(name)
            if hit is not None and hit[0] == ver:
                last, idx = hit[1], hit[2]
            else:
                last, idx = 0, new()
            cur = conn.execute("SELECT id, host, payload FROM usage WHERE id > ? ORDER BY id", (last,))
            rows = []
            for rid, h, raw in cur:
                last = rid
                try:
                    r = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(r, dict):
                    rows.append((rid, str(h), r))
        if rows or hit is None or hit[2] is not idx:
            add(idx, rows)
        _UIDX[name] = (ver, last, idx)
        return idx


def usage_index_drop(name: str) -> None:
    """丢掉一个 usage_index（调用方按 id 取回时发现行不在了），下次从头建。"""
    with USAGE_INDEX_LOCK:
        _UIDX.pop(name, None)


def usage_rows_by_id(ids) -> dict[int, tuple[str, dict]]:
    """按行 id 取回用量行：{id: (主机, 行)}，已删掉的不在里面（usage_index 挑出的行只取回这几行）。"""
    ids = sorted({int(i) for i in ids})
    path = db_path()
    if not ids or not path.is_file():
        return {}
    out: dict[int, tuple[str, dict]] = {}
    with _read_conn(path) as conn:
        for i in range(0, len(ids), 500):
            part = ids[i:i + 500]
            qs = ",".join("?" for _ in part)
            for rid, h, raw in conn.execute(f"SELECT id, host, payload FROM usage WHERE id IN ({qs})", part):
                try:
                    r = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(r, dict):
                    out[int(rid)] = (str(h), r)
    return out


def colab_usage_projects(ephemeral_queue: str) -> set[str]:
    """经 idx_usage_queue_t 索引直接查出存在 Colab 临时用量历史的项目集合（替代 ephemeral._USAGE_COLAB_CACHE）。"""
    migrate_usage()
    path = db_path()
    if not path.is_file():
        return set()
    with _read_conn(path) as conn:
        rows = conn.execute(
            "SELECT DISTINCT p FROM usage "
            "WHERE queue = ? AND p != '' AND (LOWER(host) LIKE 'colab%' OR accel != '')",
            (ephemeral_queue,),
        ).fetchall()
    return {str(r[0]).strip() for r in rows if r[0] and str(r[0]).strip()}


# ==============================================================================
# history 读写、原子替换与清理
# ==============================================================================

def read_history(project: str, *, since: float = 0.0, legacy_path: Path | None = None) -> list[dict]:
    """按 (project, t ASC, id ASC) 复合索引读取项目采样历史（若存在旧 history.jsonl 则先自动一次性无损导入）。"""
    migrate_history(project, legacy_path=legacy_path)
    path = db_path()
    if not path.is_file():
        return []
    with _read_conn(path) as conn:
        rows = conn.execute(
            "SELECT payload FROM history WHERE project = ? AND t >= ? ORDER BY t ASC, id ASC",
            (project, since),
        ).fetchall()
    out: list[dict] = []
    for (raw,) in rows:
        try:
            r = json.loads(raw)
        except ValueError:
            continue
        if isinstance(r, dict):
            out.append(r)
    return out


def append_history(
    project: str,
    rows: list[dict],
    *,
    keep_s: float | None = None,
    t: float = 0.0,
    legacy_path: Path | None = None,
) -> int:
    """增量追加项目采样点到 history 表，并按保留期索引裁剪过期行（零全文件重写）。"""
    migrate_history(project, legacy_path=legacy_path)
    if not rows:
        return 0
    batch: list[tuple] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        rt = _num_ts(r.get("t"))
        h_val = "" if r.get("host") is None else str(r.get("host"))
        ok_val = 1 if r.get("ok") else 0
        batch.append((project, h_val, rt, ok_val, _json_dumps(r)))
    if not batch:
        return 0
    path = db_path()
    with _write_tx(path) as conn:
        conn.executemany(
            "INSERT INTO history(project, host, t, ok, payload) VALUES (?, ?, ?, ?, ?)",
            batch,
        )
        if keep_s is not None:
            conn.execute("DELETE FROM history WHERE project = ? AND t < ?", (project, t - keep_s))
        _bump_gen(conn, "history")
    return len(batch)


def replace_history(project: str, rows: list[dict]) -> int:
    """单事务原子替换指定项目的 history 行（供 collect._maybe_compact_history 保真压实使用）。"""
    batch: list[tuple] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        rt = _num_ts(r.get("t"))
        h_val = "" if r.get("host") is None else str(r.get("host"))
        ok_val = 1 if r.get("ok") else 0
        batch.append((project, h_val, rt, ok_val, _json_dumps(r)))
    path = db_path()
    with _write_tx(path) as conn:
        conn.execute("DELETE FROM history WHERE project = ?", (project,))
        if batch:
            conn.executemany(
                "INSERT INTO history(project, host, t, ok, payload) VALUES (?, ?, ?, ?, ?)",
                batch,
            )
        _bump_gen(conn, "history")
    return len(batch)


def delete_history(project: str, *, host: str | None = None) -> int:
    """删除指定项目（或该项目下指定主机）的 history 行（供 projects.delete 与 adopt 清理使用）。"""
    path = db_path()
    if not path.is_file():
        return 0
    with _write_tx(path) as conn:
        if host is None:
            cur = conn.execute("DELETE FROM history WHERE project = ?", (project,))
        else:
            cur = conn.execute("DELETE FROM history WHERE project = ? AND host = ?", (project, host))
        deleted = max(0, cur.rowcount)
        if deleted > 0:
            _bump_gen(conn, "history")
    return deleted


# ==============================================================================
# 在线一致冷备、校验恢复与诊断统计（sqlite3.backup）
# ==============================================================================

def backup_to(dest: Path, *, src: Path | None = None) -> bool:
    """使用 sqlite3.backup() 在线一致导出单文件冷备副本（源库在 WAL 下持续写入时仍保证事务完整一致）。
    导出副本转回 DELETE 日志模式保证单文件自包含（无需 -wal/-shm）；源库不存在返回 False，成功返回 True。"""
    source = src or db_path()
    if not source.is_file():
        return False
    _ensure_db(source)
    _create_private_file(dest)
    src_conn = _open_conn(source, readonly=True)
    dst_conn = sqlite3.connect(str(dest), timeout=_BUSY_TIMEOUT_MS / 1000.0)
    try:
        src_conn.backup(dst_conn)
        dst_conn.execute("PRAGMA journal_mode = DELETE")
        dst_conn.commit()
    finally:
        dst_conn.close()
        src_conn.close()
    _chmod_private(dest)
    return True


def check_db_file(path: Path) -> None:
    """校验 SQLite 备份文件完整性（PRAGMA quick_check），损坏时抛 ValueError。"""
    _require_sqlite_version()
    if not path.is_file() or path.stat().st_size == 0:
        raise ValueError("SQLite 数据库文件为空或缺失")
    conn = sqlite3.connect(str(path), timeout=_BUSY_TIMEOUT_MS / 1000.0, isolation_level=None)
    try:
        conn.execute("PRAGMA query_only = ON")
        res = conn.execute("PRAGMA quick_check").fetchall()
        if not res or any(str(r[0]).lower() != "ok" for r in res):
            raise ValueError(f"SQLite 完整性校验失败：{res[:3]}")
    except sqlite3.Error as e:
        raise ValueError(f"SQLite 数据库无法读取：{e}") from e
    finally:
        conn.close()


def restore_from(src: Path, dest: Path | None = None) -> None:
    """先校验源备份库，再经 sqlite3.backup() 一致恢复到全新目标路径并启用 WAL 与 0o600 权限。
    为防误覆盖正在使用的活库，目标文件若已存在直接抛 FileExistsError（调用方须先挪走旧状态目录）。"""
    _require_sqlite_version()
    check_db_file(src)
    target = dest or db_path()
    if target.exists():
        raise FileExistsError(f"目标 SQLite 数据库已存在，禁止直接覆盖活库：{target}")
    close_all(target)
    _create_private_file(target)
    # 清理目标旁可能残留的旧附属文件
    for suffix in ("-wal", "-shm", "-journal"):
        p_side = target.with_name(target.name + suffix)
        if p_side.exists():
            p_side.unlink(missing_ok=True)
    src_conn = sqlite3.connect(str(src), timeout=_BUSY_TIMEOUT_MS / 1000.0, isolation_level=None)
    dst_conn = sqlite3.connect(str(target), timeout=_BUSY_TIMEOUT_MS / 1000.0)
    try:
        src_conn.execute("PRAGMA query_only = ON")
        src_conn.backup(dst_conn)
        dst_conn.execute("PRAGMA journal_mode = WAL")
        dst_conn.execute("PRAGMA synchronous = NORMAL")
        dst_conn.commit()
    finally:
        dst_conn.close()
        src_conn.close()
    _chmod_private(target)
    _ensure_db(target)


def stats(root: Path | None = None) -> dict:
    """只读返回 SQLite 混合存储诊断摘要（供 deploy._diag_caches，绝不暴露任何业务正文或凭据）。"""
    path = db_path(root)
    if not path.is_file():
        return {"exists": False, "db_bytes": 0, "wal_bytes": 0, "journal_mode": None, "rows": {t: 0 for t in _TABLES}}
    try:
        db_b = path.stat().st_size
    except OSError:
        db_b = 0
    wal = path.with_name(path.name + "-wal")
    try:
        wal_b = wal.stat().st_size if wal.is_file() else 0
    except OSError:
        wal_b = 0
    mode = None
    counts = {t: 0 for t in _TABLES}
    try:
        conn = _open_conn(path, readonly=True)
        try:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            mode = str(row[0]).lower() if row and row[0] else None
            for tb in _TABLES:
                try:
                    c = conn.execute(f"SELECT COUNT(*) FROM {tb}").fetchone()
                    counts[tb] = int(c[0]) if c else 0
                except sqlite3.Error:
                    counts[tb] = 0
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    return {"exists": True, "db_bytes": db_b, "wal_bytes": wal_b, "journal_mode": mode, "rows": counts}

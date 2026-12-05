#!/usr/bin/env python3
"""labmon 出站 HTTPS Agent 客户端（Python 3.8+ 标准库，零第三方依赖，#402）。

免入站 SSH 接入常驻主机（个人电脑 macOS/Linux/Windows 与实验室固定服务器）：
- 主动出站连看板（直连不走代理，支持自定义 CA 与多看板地址主备切换）；
- 携带绑定单台 host_id 的受限主机令牌（lma_...），明文绝不打印或写日志；
- 仅执行硬编码白名单结构化控制动作（shell=False），绝不开放任意远程 shell；
- 自动拉取 main 上已提交的 worker_bundle 与 probe.py 热更新，休眠/断网指数退避重连；
- 内置 macOS launchd 与 Linux systemd --user 常驻安装/卸载命令。

用法：
    export LABMON_AGENT_TOKEN='lma_...'
    python3 labmon_agent.py run --url https://board.example.com --host mac-dev
    python3 labmon_agent.py install --url https://board.example.com --host mac-dev
    python3 labmon_agent.py uninstall --host mac-dev
"""
from __future__ import annotations

import argparse
import base64
import gzip
import http.client
import io
import json
import os
import plistlib
import random
import re
import shutil
import signal
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover — Windows 兼容回退
    fcntl = None  # type: ignore[assignment]

AGENT_VERSION = "1"
DEFAULT_DATA_ROOT = "~/.local/share/labmon/work"
DEFAULT_INTERVAL = 15
POLL_TIMEOUT_S = 25
START_CHECK_S = 3
START_WAIT_S = 20       # 有旧 worker 时最多等多久让它把 worker.pid 交给新 worker（#686；看板侧 agent.START_TIMEOUT_S 留出这段）
LS_PID_RE = re.compile(r"^worker：运行中 PID (\d+)")
ALIVE_CHECK_S = 60      # 状态过期时至多隔多久核实一次 worker 进程在不在（#599）
JOB_LOG_MAX_BYTES = 64 * 1024
SYNC_GZIP_THRESHOLD = 64 * 1024    # 请求体超过 64 KiB 时自动启用 gzip 压缩传输
SYNC_MIN_BATCH_BYTES = 16 * 1024   # 增量 JSONL 最小批次字节预算（16 KiB）

PAR_RE = re.compile(r"^[ \t]*#[ \t]*labmon:.*?(?<![\w-])par=(\d+)", re.M)
PAR_ASSIGN_RE = re.compile(r"(?<![\w-])par=\d+")
NAME_RE = re.compile(r"[^A-Za-z0-9_.-]")
PUT_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")

# 双向硬编码白名单：绝不接受任意 shell 命令或远端脚本代码
ALLOWED_OPS = frozenset({
    "ping",
    "probe_now",
    "worker_start",
    "worker_stop",
    "worker_cmd",
    "override",
    "reset_hist",
    "clear_stopped",
    "clear_overrides",
    "project_init",
    "queue_ls",
    "queue_add",
    "queue_rm",
    "queue_reorder",
    "queue_extract",
    "queue_par",
    "queue_read_env",
    "queue_new",
    "queue_rollback_new",
    "queue_kill",
    "queue_retry",
    "job_log",
    "project_worker_state",
    "sync_put",
})

ALLOWED_WORKER_SUBS = frozenset({"ls", "add", "rm", "limit", "fit", "clean"})
ALLOWED_OVERRIDE_ACTIONS = frozenset({"add", "rm"})
ALLOWED_OVERRIDE_KINDS = frozenset({"pause", "focus", "drain", "guest", "deadline"})


def _log(msg: str) -> None:
    err = sys.stderr
    if err is None:
        return
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    try:
        err.write("[labmon-agent %s] %s\n" % (ts, msg))
        err.flush()
    except OSError:
        pass


def _no_window_kwargs() -> dict:
    """Windows 下静默拉起子进程，防止桌面会话反复弹出控制台黑框（独立单文件薄辅助）。"""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def _expand(p: str) -> str:
    return os.path.abspath(os.path.expanduser(str(p)))


def _write_atomic(path: str, text: str, mode: Optional[int] = None) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = "%s.tmp.%d.%d" % (path, os.getpid(), threading.get_ident())
    if mode is not None:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        try:
            if hasattr(os, "fchmod"):
                os.fchmod(fd, mode)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(text)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass
            raise
    else:
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
    os.replace(tmp, path)


_OSUTIL_MOD_CACHE: Dict[str, Any] = {}


def _load_worker_osutil(worker_home: Optional[str] = None):
    """优先复用唯一共享模块 worker/osutil.py（已部署到 worker_home 或与本文件同目录），保证跨平台文件锁与 worker 同一实现。"""
    import importlib.util
    import types
    cands = []
    if worker_home:
        cands.append(os.path.join(worker_home, "worker"))
    cands.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "worker"))
    for wdir in cands:
        op = os.path.join(wdir, "osutil.py")
        pp = os.path.join(wdir, "pure.py")
        if not (os.path.isfile(op) and os.path.isfile(pp)):
            continue
        try:
            st_o, st_p = os.stat(op), os.stat(pp)
            key = "%s:%d:%d:%d:%d" % (wdir, st_o.st_mtime_ns, st_o.st_size, st_p.st_mtime_ns, st_p.st_size)
            cached = _OSUTIL_MOD_CACHE.get(key)
            if cached is not None:
                return cached
            pkg_name = "_labmon_agent_worker"
            pkg = types.ModuleType(pkg_name)
            pkg.__path__ = [wdir]
            sys.modules[pkg_name] = pkg
            sp_pure = importlib.util.spec_from_file_location(pkg_name + ".pure", pp)
            if not (sp_pure and sp_pure.loader):
                continue
            m_pure = importlib.util.module_from_spec(sp_pure)
            sys.modules[pkg_name + ".pure"] = m_pure
            sp_pure.loader.exec_module(m_pure)
            sp_os = importlib.util.spec_from_file_location(pkg_name + ".osutil", op)
            if not (sp_os and sp_os.loader):
                continue
            m_os = importlib.util.module_from_spec(sp_os)
            sys.modules[pkg_name + ".osutil"] = m_os
            sp_os.loader.exec_module(m_os)
            _OSUTIL_MOD_CACHE.clear()
            _OSUTIL_MOD_CACHE[key] = m_os
            return m_os
        except Exception:  # noqa: BLE001
            continue
    return None


class _FileLock:
    """跨进程文件锁：复用唯一 worker.osutil.lock_file/unlock_file（POSIX fcntl.flock、Windows Win32 LockFileEx），
    保证与独立 worker 进程（worker.common.flock）锁住同一个 .lock 文件且永不退化为假进程内锁。"""

    def __init__(self, path: str, worker_home: Optional[str] = None) -> None:
        self._path = path
        self._worker_home = worker_home
        self._fh = None
        self._osutil = None
        self._tok = None
        self._msvcrt = None

    def __enter__(self):
        parent = os.path.dirname(self._path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        # 与 worker/common.py 的 flock() 同口径使用 "a+"，避免截断或触发 Windows 并发写共享冲突
        self._fh = open(self._path, "a+")
        try:
            osutil = _load_worker_osutil(self._worker_home)
            if osutil is not None:
                self._osutil = osutil
                self._tok = osutil.lock_file(self._fh)
            elif fcntl is not None:
                fcntl.flock(self._fh, fcntl.LOCK_EX)
            else:
                try:
                    import msvcrt as _msvcrt
                except ImportError as e:
                    raise OSError("当前环境缺少 worker.osutil、fcntl 与 msvcrt 跨进程文件锁实现") from e
                self._fh.seek(0)
                _msvcrt.locking(self._fh.fileno(), getattr(_msvcrt, "LK_LOCK", 1), 1)
                self._msvcrt = _msvcrt
        except BaseException:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None
            raise
        return self

    def __exit__(self, *exc):
        if self._fh is not None:
            try:
                if self._osutil is not None and self._tok is not None:
                    self._osutil.unlock_file(self._tok)
                elif self._msvcrt is not None:
                    try:
                        self._fh.seek(0)
                        self._msvcrt.locking(self._fh.fileno(), getattr(self._msvcrt, "LK_UNLCK", 0), 1)
                    except OSError:
                        pass
            finally:
                try:
                    self._fh.close()
                except OSError:
                    pass
                self._fh = None
                self._osutil = None
                self._tok = None
                self._msvcrt = None


# ---------------- 队列纯 Python 逻辑（与 queuectl.py / worker/pure.py 同口径） ----------------
_PURE_MOD_CACHE: Dict[str, Any] = {}


def _load_worker_pure(worker_home: Optional[str] = None, *, require: Optional[str] = None):
    """优先复用唯一共享模块 worker/pure.py（已部署到 worker_home 或与本文件同目录）；若旧包缺 require 属性则顺延下一候选。"""
    import importlib.util
    cands = []
    if worker_home:
        cands.append(os.path.join(worker_home, "worker", "pure.py"))
    cands.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "worker", "pure.py"))
    for p in cands:
        if not os.path.isfile(p):
            continue
        try:
            st = os.stat(p)
            key = "%s:%d:%d" % (p, st.st_mtime_ns, st.st_size)
            mod = _PURE_MOD_CACHE.get(key)
            if mod is None:
                spec = importlib.util.spec_from_file_location("_labmon_agent_worker_pure", p)
                if not (spec and spec.loader):
                    continue
                mod = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(mod)
                if len(_PURE_MOD_CACHE) > 8:
                    _PURE_MOD_CACHE.clear()
                _PURE_MOD_CACHE[key] = mod
            if require and not hasattr(mod, require):
                continue
            return mod
        except Exception:  # noqa: BLE001
            continue
    return None


def _par_window_blocks_fallback(lanes, active, gangs=None):
    """未拉取 worker/pure.py 时的离线兜底：与 worker.pure.par_window_blocks 逐行同口径的不动点滑窗判定。"""
    act = set(active or ())
    gang_map = gangs or {}
    rems = [list(jobs) for _, jobs, _, _ in lanes]
    node_deps = {}
    node_lanes = {}
    for i, (proj, jobs, deps, _par) in enumerate(lanes):
        dmap = deps or {}
        for n in jobs:
            k = (proj, n)
            node_lanes.setdefault(k, []).append(i)
            ds = node_deps.setdefault(k, set())
            for dep in dmap.get(n) or ():
                dk = (dep[0], dep[1])
                if dk in act:
                    ds.add(dk)
    nodes = set(node_lanes)
    ok = set()
    changed = True
    while changed:
        changed = False
        in_win = []
        for i, (proj, _jobs, _deps, par) in enumerate(lanes):
            p_eff = par if par and par > 1 else 1
            in_win.append({(proj, n) for n in rems[i][:p_eff]})
        ready = set()
        for k in nodes - ok:
            if not node_deps.get(k, set()).issubset(ok):
                continue
            if all(k in in_win[i] for i in node_lanes[k]):
                ready.add(k)
        if not ready:
            break
        add = set()
        for k in ready:
            mates = gang_map.get(k)
            if mates:
                grp = (set(mates) | {k}) & nodes
                if grp.issubset(ready | ok):
                    add.add(k)
            else:
                add.add(k)
        if not add:
            break
        ok |= add
        changed = True
        for i, (proj, _jobs, _deps, _par) in enumerate(lanes):
            rems[i] = [n for n in rems[i] if (proj, n) not in ok]
    out = {}
    for i, (_proj, _jobs, _deps, par) in enumerate(lanes):
        p_eff = par if par and par > 1 else 1
        if p_eff > 1 and len(rems[i]) > p_eff:
            out[i] = (rems[i][:p_eff], rems[i][p_eff:])
    return out


def _par_window_blocks(lanes, todo_keys, worker_home: Optional[str] = None):
    """并行清单窗口死锁判定：直接复用唯一 worker.pure.par_window_blocks（离线未解包时回退同算法）。"""
    mod = _load_worker_pure(worker_home)
    fn = getattr(mod, "par_window_blocks", None) if mod is not None else None
    if callable(fn):
        return fn(lanes, todo_keys)
    return _par_window_blocks_fallback(lanes, todo_keys)


def _list_dep_marks(names, done, failed, running=(), worker_home: Optional[str] = None):
    """按清单正文筛选实盘标记：优先复用唯一 worker.pure.list_dep_marks。"""
    mod = _load_worker_pure(worker_home)
    fn = getattr(mod, "list_dep_marks", None) if mod is not None else None
    if callable(fn):
        return fn(names, done, failed, running)
    present = set(names or ())
    d_set = set(done or ())
    f_set = set(failed or ())
    r_set = set(running or ())
    m_done = {n for n in present if n in d_set}
    m_failed = {n for n in present if n not in d_set and n in f_set}
    m_pending = {n for n in present if n not in d_set and n not in f_set} | r_set
    return m_done, m_failed, m_pending


def _merge_dep_state(board_done, board_failed, board_pending, disk_done, disk_failed, disk_pending,
                     worker_home: Optional[str] = None):
    """合并看板快照与远端实盘依赖状态表：优先复用唯一 worker.pure.merge_dep_state。"""
    mod = _load_worker_pure(worker_home)
    fn = getattr(mod, "merge_dep_state", None) if mod is not None else None
    if callable(fn):
        return fn(board_done, board_failed, board_pending, disk_done, disk_failed, disk_pending)
    idx = {}
    for x in (board_done or ()):
        idx[(x[0], x[1])] = "done"
    for x in (board_failed or ()):
        idx[(x[0], x[1])] = "failed"
    for x in (board_pending or ()):
        idx[(x[0], x[1])] = "pending"
    for x in (disk_done or ()):
        idx[(x[0], x[1])] = "done"
    for x in (disk_failed or ()):
        idx[(x[0], x[1])] = "failed"
    for x in (disk_pending or ()):
        idx[(x[0], x[1])] = "pending"
    return idx


def _dep_keys_full(cmd: str, project: str) -> List[Tuple[str, str, bool]]:
    tail = cmd[len(re.split(r"\s#", cmd, 1)[0]):]
    out = []
    for k in ("after", "afterany"):
        for v in re.findall(r"(?<![\w-])%s=(\S+)" % k, tail):
            for a in v.split(","):
                if not a:
                    continue
                if "/" in a:
                    p, n = a.split("/", 1)
                else:
                    p, n = project, a
                out.append((p, n, k == "afterany"))
    return out


def _collect_disk_deps(project: str, root: str, jobs: str, parsed, cur: set, done: set, failed: set,
                       peer_queues, worker_home: Optional[str] = None):
    """与 queuectl._REMOTE_COMMON._collect_disk_deps 同口径收集本清单及同域其他已登记清单的实盘依赖状态。"""
    m_done, m_failed, m_pending = _list_dep_marks([nm for _, nm, _, _ in parsed], done, failed, cur, worker_home=worker_home)
    d_done = {(project, n) for n in m_done}
    d_failed = {(project, n) for n in m_failed}
    d_pending = {(project, n) for n in m_pending}
    for item in (peer_queues or ()):
        if not isinstance(item, (list, tuple)) or len(item) < 3:
            continue
        qp, pr, pj = item[0], item[1], item[2]
        p_cur, p_done, p_failed = _read_queue_state(_env_var(pr, pj, "QUEUE_STATE", "results/_queue", worker_home=worker_home))
        p_names = []
        pjp = _safe_join(pr, pj)
        if pjp and os.path.isfile(pjp):
            try:
                with open(pjp, "r", encoding="utf-8", errors="replace") as pfh:
                    p_names = [pnm for _, pnm, _, _ in _parse_queue_lines(pfh.read())]
            except OSError:
                p_names = []
        pm_done, pm_failed, pm_pending = _list_dep_marks(p_names, p_done, p_failed, p_cur, worker_home=worker_home)
        d_done |= {(qp, n) for n in pm_done}
        d_failed |= {(qp, n) for n in pm_failed}
        d_pending |= {(qp, n) for n in pm_pending}
    return d_done, d_failed, d_pending


def _env_path_for(root: str, jobs: str) -> str:
    return os.path.join(root, re.sub(r"\.txt$", ".env", jobs))


def _env_var(root: str, jobs: str, key: str, default: str, *, worker_home: Optional[str] = None) -> str:
    """读取清单同名 .env 中的变量（复用唯一 worker.osutil.parse_dotenv，兼容 export 与带空格引号路径）。"""
    envf = _env_path_for(root, jobs)
    txt = ""
    if os.path.isfile(envf):
        try:
            with open(envf, "r", encoding="utf-8", errors="replace") as fh:
                txt = fh.read()
        except OSError:
            txt = ""
    rel = ""
    if txt:
        osutil = _load_worker_osutil(worker_home)
        if osutil is not None and hasattr(osutil, "parse_dotenv"):
            parsed = osutil.parse_dotenv(txt)
            rel = str(parsed.get(key) or "").strip()
        else:
            # 未拉取 worker/osutil.py 时的最小同口径兜底：支持 export 前缀与单/双引号内空格
            pat = re.compile(r"^\s*(?:export\s+)?%s\s*=\s*(.*)$" % re.escape(key))
            for line in txt.lstrip("\ufeff").splitlines():
                s = line.strip()
                if not s or s.startswith("#"):
                    continue
                m = pat.match(s)
                if not m:
                    continue
                rhs = m.group(1).strip()
                if len(rhs) >= 2 and rhs[0] == "'" and "'" in rhs[1:]:
                    rel = rhs[1:rhs.find("'", 1)]
                elif len(rhs) >= 2 and rhs[0] == '"' and '"' in rhs[1:]:
                    rel = rhs[1:rhs.find('"', 1)]
                else:
                    rel = re.split(r"\s+#", rhs, 1)[0].strip()
    return os.path.join(root, os.path.expanduser(rel or default))


def _read_queue_state(st_dir: str) -> Tuple[set, set, set]:
    cur, done, failed = set(), set(), set()
    cf = os.path.join(st_dir, "current")
    if os.path.exists(cf):
        try:
            with open(cf, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    p = line.split()
                    if p:
                        cur.add(p[0])
        except OSError:
            pass
    try:
        for fn in os.listdir(st_dir):
            if fn.endswith(".done"):
                done.add(fn[:-5])
            elif fn.endswith(".failed"):
                failed.add(fn[:-7])
    except OSError:
        pass
    return cur, done, failed


def _parse_queue_lines(text: str) -> List[Tuple[int, str, str, str]]:
    rows = []
    for idx, line in enumerate((text or "").splitlines()):
        if line.strip() and not line.lstrip().startswith("#") and "|" in line:
            nm, cmd = line.split("|", 1)
            rows.append((idx, nm.strip(), cmd, line))
    return rows


def _dep_keys(cmd: str, project: str) -> List[Tuple[str, str]]:
    tail = cmd[len(re.split(r"\s#", cmd, 1)[0]):]
    out = []
    for k in ("after", "afterany"):
        for v in re.findall(r"(?<![\w-])%s=(\S+)" % k, tail):
            for a in v.split(","):
                if not a:
                    continue
                if "/" in a:
                    p, n = a.split("/", 1)
                else:
                    p, n = project, a
                out.append((p, n))
    return out


def _check_cycle(text: str, project: str, done: set, failed: set, running: set,
                 worker_home: Optional[str] = None) -> Optional[str]:
    m = PAR_RE.search(text or "")
    par = max(1, int(m.group(1))) if m else 1
    run_order, wait_order, cmds = [], [], {}
    for _, nm, cmd, _ in _parse_queue_lines(text):
        if nm in cmds or nm in done or nm in failed:
            continue
        cmds[nm] = cmd
        if nm in running:
            run_order.append(nm)
        else:
            wait_order.append(nm)
    order = run_order + wait_order
    active = set(order)
    adj = {n: [] for n in order}
    deps_map = {}
    for n in wait_order:
        for p, dn in _dep_keys(cmds[n], project):
            if p == project and dn == n:
                return "%s → %s（自依赖成环）" % (n, n)
            if p == project and dn in active and dn not in adj[n]:
                adj[n].append(dn)
                deps_map.setdefault(n, []).append((p, dn))
    if par <= 1:
        for i in range(1, len(order)):
            u, v = order[i], order[i - 1]
            if v not in adj[u]:
                adj[u].append(v)

    def find_cycle(graph):
        color, stack, pos = {}, [], {}

        def dfs(u):
            color[u] = 1
            pos[u] = len(stack)
            stack.append(u)
            for v in graph.get(u, ()):
                c = color.get(v, 0)
                if c == 1:
                    return " → ".join(stack[pos[v]:] + [v])
                if c == 0:
                    r = dfs(v)
                    if r:
                        return r
            stack.pop()
            pos.pop(u, None)
            color[u] = 2
            return None

        for n in order:
            if color.get(n, 0) == 0:
                r = dfs(n)
                if r:
                    return r
        return None

    direct = find_cycle(adj)
    if direct:
        return direct
    if par > 1:
        win_blk = _par_window_blocks([(project, order, deps_map, par)], {(project, n) for n in order}, worker_home=worker_home)
        if 0 in win_blk:
            win, outside = win_blk[0]
            w_adj = {n: list(vs) for n, vs in adj.items()}
            for o in outside:
                for w in win:
                    if w not in w_adj[o]:
                        w_adj[o].append(w)
            path = find_cycle(w_adj) or ("%s → %s → %s" % (win[0], outside[0], win[0]))
            return "%s（并行窗口 par=%d 被占满：窗口内任务 %s 均在等窗口外靠后的任务，请将上游行挪到前面）" % (
                path, par, "、".join(win)
            )
    return None


def _safe_join(root: str, rel: str) -> Optional[str]:
    if not isinstance(root, str) or not isinstance(rel, str):
        return None
    if any(c in root or c in rel for c in ("\x00", "\r", "\n")):
        return None
    if os.path.isabs(rel) or ".." in rel.replace("\\", "/").split("/"):
        return None
    rr = os.path.realpath(os.path.expanduser(root))
    target = os.path.realpath(os.path.join(rr, rel))
    try:
        if os.path.commonpath((rr, target)) != rr:
            return None
    except ValueError:
        return None
    return target


def _safe_inside_projects(data_root: str, root: str, user_root_prefix: Optional[str] = None, *,
                          worker_home: Optional[str] = None) -> bool:
    """复用唯一 worker/pure.py 的 standalone_root_inside(resolve=True)；未部署 worker 包时退回最简 projects/ 边界。"""
    mod = _load_worker_pure(worker_home, require="standalone_root_inside")
    if mod is not None:
        return bool(mod.standalone_root_inside(root, data_root, user_root_prefix=user_root_prefix, resolve=True))
    dr = os.path.expanduser(data_root)
    proj_base = os.path.realpath(os.path.join(dr, "projects"))
    real_root = os.path.realpath(os.path.expanduser(root))
    try:
        return real_root != proj_base and os.path.commonpath((proj_base, real_root)) == proj_base
    except ValueError:
        return False


def _sensitive_root_reason(path: str, *, worker_home: Optional[str] = None) -> Optional[str]:
    """独立主机清单目录安全底线校验：严格调用唯一实现 worker.pure.sensitive_root_reason（缺失时 fail-closed，绝不另写第二套黑名单）。"""
    mod = _load_worker_pure(worker_home, require="sensitive_root_reason")
    fn = getattr(mod, "sensitive_root_reason", None) if mod is not None else None
    if not callable(fn):
        return "尚未同步最新 worker 代码包（缺少 worker.pure.sensitive_root_reason），无法校验清单目录安全边界"
    return fn(path)


def _rewrite_queue_env(txt: str, st: str, lg: str, *, worker_home: Optional[str] = None) -> Tuple[str, str, str]:
    """重写清单 .env 的 QUEUE_STATE / QUEUE_LOGS：严格复用唯一实现 worker.pure.rewrite_queue_env。"""
    mod = _load_worker_pure(worker_home, require="rewrite_queue_env")
    fn = getattr(mod, "rewrite_queue_env", None) if mod is not None else None
    if not callable(fn):
        raise RuntimeError("尚未同步最新 worker 代码包（缺少 worker.pure.rewrite_queue_env）")
    return fn(txt, st, lg)


def _user_fence_inside(root: str, user_fence: str, require_child: bool = False, *,
                       worker_home: Optional[str] = None) -> bool:
    """复用唯一 worker/pure.py 的 user_fence_inside。"""
    mod = _load_worker_pure(worker_home, require="user_fence_inside")
    if mod is not None:
        return bool(mod.user_fence_inside(root, user_fence, require_child=require_child))
    rf = os.path.realpath(_expand(user_fence.strip()))
    rr_f = os.path.realpath(_expand(root))
    try:
        return os.path.commonpath((rf, rr_f)) == rf and (not require_child or rr_f != rf)
    except ValueError:
        return False


# ---------------- HTTP 客户端（直连不走代理，支持自定义 CA、TLS server_hostname 与多地址切换） ----------------
TLS_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9._:\[\]-]{1,253}$")


def _validate_tls_server_name(name: Optional[str]) -> Optional[str]:
    """校验可选 TLS server_hostname（主机名或 IP），拒绝空白、换行与非法字符。"""
    if name is None:
        return None
    raw = str(name)
    if any(ch in raw for ch in ("\r", "\n", "\x00")):
        raise ValueError("tls_server_name 不合法：禁止包含换行或控制字符")
    val = raw.strip()
    if not val:
        return None
    if not TLS_SERVER_NAME_RE.match(val):
        raise ValueError("tls_server_name 不合法：%s（仅允许主机名或 IP 字符）" % val)
    if val.startswith("[") and val.endswith("]"):
        val = val[1:-1]
    if not val or "[" in val or "]" in val:
        raise ValueError("tls_server_name 不合法：%s（仅允许主机名或 IP 字符）" % raw.strip())
    return val


class _ServerNameHTTPSConnection(http.client.HTTPSConnection):
    """覆盖 TLS 握手 server_hostname（SNI 与证书 SAN 校验名），严格保留 cafile 与 check_hostname=True。"""

    def __init__(self, host: str, port: Optional[int] = None, *, context: Optional[ssl.SSLContext] = None,
                 tls_server_name: Optional[str] = None, **kwargs: Any) -> None:
        super().__init__(host, port=port, context=context, **kwargs)
        self._tls_server_name = tls_server_name

    def connect(self) -> None:
        sock = self._create_connection(
            (self.host, self.port), self.timeout, self.source_address
        )
        if self._tunnel_host:
            self.sock = sock
            self._tunnel()
        server_hostname = self._tls_server_name or (self._tunnel_host or self.host)
        self.sock = self._context.wrap_socket(sock, server_hostname=server_hostname)


class _ServerNameHTTPSHandler(urllib.request.HTTPSHandler):
    """仅作用于 https:// 的自定义 HTTPSHandler，将 server_hostname 透传给 _ServerNameHTTPSConnection。"""

    def __init__(self, context: Optional[ssl.SSLContext] = None,
                 tls_server_name: Optional[str] = None, **kwargs: Any) -> None:
        super().__init__(context=context, **kwargs)
        self._tls_server_name = tls_server_name

    def https_open(self, req: urllib.request.Request):
        return self.do_open(self._make_connection, req, context=self._context)

    def _make_connection(self, host: str, **kwargs: Any) -> _ServerNameHTTPSConnection:
        return _ServerNameHTTPSConnection(host, tls_server_name=self._tls_server_name, **kwargs)


class _HttpClient:
    def __init__(self, urls: List[str], token: str, ca_path: Optional[str] = None,
                 token_file: Optional[str] = None, tls_server_name: Optional[str] = None) -> None:
        self.urls = [u.rstrip("/") for u in urls if u.strip()]
        if not self.urls:
            raise RuntimeError("至少需要一个看板地址（--url）")
        self._token = token
        self._token_file = _expand(token_file) if token_file else None
        self._tls_server_name = _validate_tls_server_name(tls_server_name)
        self._idx = 0
        self._lock = threading.Lock()
        self._tl = threading.local()   # 本线程最近一次拿到响应的入口（Sync 与 Poll 两个线程各记各的，#572 审查）
        self._gzip_disabled = False
        ctx: Optional[ssl.SSLContext] = None
        if ca_path:
            ctx = ssl.create_default_context(cafile=_expand(ca_path))
            if hasattr(ssl, "VERIFY_X509_PARTIAL_CHAIN"):
                ctx.verify_flags |= ssl.VERIFY_X509_PARTIAL_CHAIN
        elif self._tls_server_name:
            ctx = ssl.create_default_context()
        if ctx is not None:
            # 严格保持证书链与主机名/SAN 校验全开，绝不因自定义 tls_server_name 降级 TLS 校验
            ctx.check_hostname = True
            ctx.verify_mode = ssl.CERT_REQUIRED
        handlers: List[Any] = [urllib.request.ProxyHandler({})]
        if self._tls_server_name:
            handlers.append(_ServerNameHTTPSHandler(context=ctx, tls_server_name=self._tls_server_name))
        elif ctx is not None:
            handlers.append(urllib.request.HTTPSHandler(context=ctx))
        self._opener = urllib.request.build_opener(*handlers)

    def _reload_token(self) -> bool:
        """若配置了 token_file 且文件内容已更新为新令牌，则热更新内存中的令牌并返回 True。"""
        if not self._token_file or not os.path.isfile(self._token_file):
            return False
        try:
            with open(self._token_file, "r", encoding="utf-8") as fh:
                fresh = fh.read().strip()
        except OSError:
            return False
        with self._lock:
            if fresh and fresh != self._token:
                self._token = fresh
                return True
        return False

    def current_url(self) -> str:
        with self._lock:
            return self.urls[self._idx % len(self.urls)]

    def last_base(self) -> Optional[str]:
        """本线程最近一次拿到 HTTP 响应（含错误码）的入口；另一线程轮转入口不影响它。"""
        return getattr(self._tl, "base", None)

    def _rotate(self) -> None:
        with self._lock:
            if len(self.urls) > 1:
                self._idx = (self._idx + 1) % len(self.urls)

    def request(self, method: str, path: str, body: Optional[dict] = None, timeout: float = 30.0,
                base_url: Optional[str] = None) -> Tuple[int, dict]:
        """发送 JSON 请求；sync/ack 大载荷超过 SYNC_GZIP_THRESHOLD 时自动 gzip（遇旧服务端 400/415 自动禁用 gzip 并明文重试一次）；
        遇 409 standby 或网络错误且有多地址时自动轮转；遇 401 尝试从 token_file 热重载一次。
        base_url 给出时只发往这个入口、不轮转（增量 sync 只发给确认过基线的那个入口，#572）。"""
        tried = 0
        reloaded = False
        last_err: Optional[Exception] = None
        raw_bytes: Optional[bytes] = (
            json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        )
        can_gzip = method == "POST" and path in ("/api/agent/sync", "/api/agent/ack")
        n_urls = 1 if base_url else len(self.urls)
        while tried < n_urls:
            tried += 1
            base = base_url or self.current_url()
            url = base + path
            with self._lock:
                tok = self._token
                use_gzip = bool(
                    can_gzip
                    and raw_bytes is not None
                    and len(raw_bytes) > SYNC_GZIP_THRESHOLD
                    and not self._gzip_disabled
                )
            headers = {
                "Authorization": "Bearer " + tok,
                "Accept": "application/json",
            }
            data = None
            if raw_bytes is not None:
                headers["Content-Type"] = "application/json"
                if use_gzip:
                    data = gzip.compress(raw_bytes, compresslevel=6)
                    headers["Content-Encoding"] = "gzip"
                else:
                    data = raw_bytes
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                with self._opener.open(req, timeout=timeout) as resp:
                    raw = resp.read().decode("utf-8", "replace")
                    self._tl.base = base
                    return resp.status, (json.loads(raw) if raw.strip() else {})
            except urllib.error.HTTPError as e:
                self._tl.base = base
                raw = e.read().decode("utf-8", "replace") if e.fp else ""
                try:
                    j = json.loads(raw) if raw.strip() else {"error": str(e)}
                except ValueError:
                    j = {"error": raw[:300] or str(e)}
                if use_gzip and e.code in (400, 415):
                    with self._lock:
                        self._gzip_disabled = True
                    _log("服务端返回 HTTP %s，不支持 gzip 请求体，已自动回退明文传输" % e.code)
                    tried -= 1
                    continue
                if e.code == 401 and not reloaded and self._reload_token():
                    reloaded = True
                    tried -= 1
                    continue
                if e.code == 409 and j.get("standby") and not base_url and len(self.urls) > 1 and tried < len(self.urls):
                    self._rotate()
                    continue
                return e.code, j
            except (urllib.error.URLError, OSError, ValueError) as e:
                last_err = e
                if not base_url and len(self.urls) > 1 and tried < len(self.urls):
                    self._rotate()
                    continue
                raise
        if last_err is not None:
            raise last_err
        raise RuntimeError("所有看板地址均不可用")


# ---------------- Agent 主体 ----------------
class LabmonAgent:
    def __init__(
        self,
        urls: List[str],
        host_id: str,
        token: str,
        *,
        ca_path: Optional[str] = None,
        data_root: str = DEFAULT_DATA_ROOT,
        worker_home: Optional[str] = None,
        python_bin: Optional[str] = None,
        interval: int = DEFAULT_INTERVAL,
        poll_timeout: int = POLL_TIMEOUT_S,
        token_file: Optional[str] = None,
        tls_server_name: Optional[str] = None,
    ) -> None:
        self.host_id = host_id
        self.http = _HttpClient(
            urls, token, ca_path=ca_path, token_file=token_file, tls_server_name=tls_server_name
        )
        self.data_root = _expand(data_root)
        self.worker_home = _expand(worker_home) if worker_home else os.path.join(self.data_root, "labmon")
        self.python_bin = python_bin or sys.executable or "python3"
        self.interval = max(5, int(interval))
        self.poll_timeout = max(1, int(poll_timeout))

        self._stop = threading.Event()
        self._wake_sync = threading.Event()
        self._cfg_lock = threading.Lock()
        self._host_cfg: Dict[str, Any] = {}
        self._probe_spec: Optional[Dict[str, Any]] = None
        self._put_sig: str = ""
        self._poll_seen_put_sig: str = ""
        self._bundle_sha: Optional[str] = self._read_bundle_sha()
        self._ev_offset: int = 0
        self._usage_offset: int = 0
        self._log_offset: int = 0
        self._first_sync: bool = True
        self._batch_bytes: int = 512 * 1024  # 单类 JSONL 批次默认字节预算（512 KiB），遇 413 自动减半缩批
        self._skip_probe_once: bool = False   # 连续 413 且缩批见底后，下一轮跳过 probe 仅发核心心跳
        self._minimal_sync_once: bool = False  # 跳过 probe 后连 status 也超限时，下一轮发精简心跳保在线
        self._alive_chk: Optional[Tuple[float, bool]] = None   # 状态过期时最近一次核实 worker 进程在不在（时刻, 结果），至多 ALIVE_CHECK_S 一次（#599）
        # 服务端最近一次 200 响应确认的内容哈希基线（绑定确认入口 URL；旧服务端不返回哈希时保持 None，自动退化全量发送，#572）
        self._ack_url: Optional[str] = None
        self._ack_status_sha: Optional[str] = None
        self._ack_probe_sha: Optional[str] = None
        self._ack_probe_q_shas: Dict[str, str] = {}

    def _clear_sync_ack(self) -> None:
        self._ack_url = None
        self._ack_status_sha = None
        self._ack_probe_sha = None
        self._ack_probe_q_shas = {}

    def _host_dir(self, wh: Optional[str] = None) -> str:
        return os.path.join(wh or self.worker_home, "hosts", self.host_id)

    def _sha_file(self) -> str:
        return os.path.join(self.worker_home, ".agent_bundle_sha")

    def _read_bundle_sha(self) -> Optional[str]:
        try:
            with open(self._sha_file(), "r", encoding="utf-8") as fh:
                return fh.read().strip() or None
        except OSError:
            return None

    def _save_bundle_sha(self, sha: str) -> None:
        try:
            _write_atomic(self._sha_file(), sha + "\n")
        except OSError:
            pass
        self._bundle_sha = sha

    def _apply_host_cfg(self, hcfg: dict) -> bool:
        """应用服务端下发的主机配置；若 worker_home 发生变化，使旧目录的路径相关缓存失效并返回 True。"""
        if not isinstance(hcfg, dict):
            return False
        wh_changed = False
        with self._cfg_lock:
            old_wh = os.path.normpath(self.worker_home)
            self._host_cfg = dict(hcfg)
            if hcfg.get("data_root"):
                self.data_root = _expand(hcfg["data_root"])
            if hcfg.get("worker_home"):
                self.worker_home = _expand(hcfg["worker_home"])
            elif hcfg.get("data_root"):
                self.worker_home = os.path.join(self.data_root, "labmon")
            new_wh = os.path.normpath(self.worker_home)
            if new_wh != old_wh:
                wh_changed = True
        if wh_changed:
            # 目录切换：旧目录的 put 签名、bundle 版本、日志游标与增量哈希基线全部失效，确保新目录完整落盘配置与状态
            self._put_sig = ""
            self._poll_seen_put_sig = ""
            self._bundle_sha = self._read_bundle_sha()
            self._ev_offset = 0
            self._usage_offset = 0
            self._log_offset = 0
            self._first_sync = True
            self._clear_sync_ack()
            self._wake_sync.set()
        return wh_changed

    @staticmethod
    def _clean_child_env() -> Dict[str, str]:
        """构造供 worker、探针与系统子进程继承的干净环境，绝不透传 Agent 主机令牌。"""
        env = dict(os.environ)
        env.pop("LABMON_AGENT_TOKEN", None)
        return env

    def _build_worker_env(self, extra_env: Optional[Dict[str, str]] = None, *, worker_home: Optional[str] = None) -> Dict[str, str]:
        env = self._clean_child_env()
        with self._cfg_lock:
            hc = dict(self._host_cfg)
            eff_wh = _expand(worker_home or self.worker_home)
        # 显式同步 LABMON_HOME 为 Agent 本轮实际读写目录，避免继承外部安装环境变量（如 Windows 计划任务包装脚本）导致双目录分裂
        env["LABMON_HOME"] = eff_wh
        # 双向锁定 UTF-8 编码契约，防止非中文代码页 Windows（如 cp1252）下 worker 输出中文抛出 UnicodeEncodeError
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONUTF8"] = "1"
        if hc.get("data_root"):
            env["LABMON_DATA_ROOT"] = _expand(hc["data_root"])
        else:
            env.setdefault("LABMON_DATA_ROOT", self.data_root)
        if hc.get("local_dir"):
            env["LABMON_LOCAL"] = _expand(hc["local_dir"])
        if hc.get("standalone", True):
            env["LABMON_STANDALONE"] = "1"
            if hc.get("allow_outside_root"):
                env["LABMON_ALLOW_OUTSIDE_ROOT"] = "1"
            if hc.get("user_root_prefix"):
                env["LABMON_USER_ROOT_PREFIX"] = _expand(str(hc["user_root_prefix"]))
        if hc.get("allow_shared_gpu"):
            env["LABMON_ALLOW_SHARED_GPU"] = "1"
        if hc.get("member_auto"):
            env["LABMON_NO_KA"] = "1"
        if hc.get("restrict_projects") or hc.get("member_restrict"):
            env["LABMON_RESTRICT_PROJECTS"] = "1"
        if hc.get("cpu_quota") is not None:
            env["LABMON_CPU_QUOTA"] = str(hc["cpu_quota"])
        if hc.get("mem_quota_gb") is not None:
            env["LABMON_MEM_QUOTA_GB"] = str(hc["mem_quota_gb"])
        if hc.get("vram_quota_gb") is not None:
            env["LABMON_VRAM_QUOTA_GB"] = str(hc["vram_quota_gb"])
        if hc.get("mps_vram_gb") is not None:
            env["LABMON_MPS_VRAM_GB"] = str(hc["mps_vram_gb"])
        if hc.get("ka_bin") and not hc.get("member_auto"):
            env["KA_BIN"] = _expand(hc["ka_bin"])
        if extra_env:
            for k, v in extra_env.items():
                if k in ("LABMON_AGENT_TOKEN", "LABMON_HOME"):
                    continue
                if isinstance(k, str) and isinstance(v, str) and (k.startswith("LABMON_") or k == "KA_BIN"):
                    if k in ("LABMON_DATA_ROOT", "LABMON_LOCAL", "LABMON_USER_ROOT_PREFIX", "LABMON_USER_FENCE", "KA_BIN"):
                        env[k] = _expand(v)
                    else:
                        env[k] = v
        return env

    def _effective_python(self, requested: Optional[str] = None) -> str:
        cand = requested or (self._host_cfg.get("python") if isinstance(self._host_cfg, dict) else None)
        if cand and cand != "python3":
            if os.path.isabs(cand) and os.path.exists(cand):
                return cand
            found = shutil.which(cand)
            if found:
                return found
        return self.python_bin

    # ---------------- 拉取与安装 worker bundle ----------------
    def ensure_bundle(self, expected_sha: Optional[str] = None, force: bool = False) -> Tuple[bool, str]:
        wpath = os.path.join(self.worker_home, "labmon_worker.py")
        ppath = os.path.join(self.worker_home, "probe.py")
        if not force and os.path.isfile(wpath) and os.path.isfile(ppath):
            if not expected_sha or expected_sha == self._bundle_sha:
                return True, "已是最新"
        code, data = self.http.request("GET", "/api/agent/bundle", timeout=45.0)
        if code != 200 or not isinstance(data, dict) or not data.get("bundle_b64"):
            return False, "拉取 worker 代码包失败（HTTP %s：%s）" % (code, data.get("error") if isinstance(data, dict) else "")
        os.makedirs(self.worker_home, exist_ok=True)
        tmp_dir = tempfile.mkdtemp(prefix=".deploy.", dir=self.worker_home)
        try:
            raw = base64.b64decode(data["bundle_b64"])
            with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tf:
                for member in tf.getmembers():
                    if member.name.startswith("/") or ".." in member.name.replace("\\", "/").split("/"):
                        return False, "bundle 包含非法路径：%s" % member.name
                tf.extractall(tmp_dir)
            pkg_names = data.get("pkg_names") or []
            if pkg_names:
                wdir = os.path.join(self.worker_home, "worker")
                os.makedirs(wdir, exist_ok=True)
                src_wdir = os.path.join(tmp_dir, "worker")
                if os.path.isdir(src_wdir):
                    for fn in os.listdir(src_wdir):
                        if fn.endswith(".py"):
                            shutil.move(os.path.join(src_wdir, fn), os.path.join(wdir, fn))
                keep = set(pkg_names)
                for fn in os.listdir(wdir):
                    if fn.endswith(".py") and fn not in keep:
                        try:
                            os.unlink(os.path.join(wdir, fn))
                        except OSError:
                            pass
                shutil.rmtree(os.path.join(wdir, "__pycache__"), ignore_errors=True)
            for fname in ("ka.sh", "labmon_worker.py"):
                src = os.path.join(tmp_dir, fname)
                if os.path.isfile(src):
                    dst = os.path.join(self.worker_home, fname)
                    shutil.move(src, dst)
                    try:
                        os.chmod(dst, 0o755)
                    except OSError:
                        pass
            if isinstance(data.get("probe_py"), str) and data["probe_py"]:
                _write_atomic(ppath, data["probe_py"], mode=0o644)
            if data.get("sha256"):
                self._save_bundle_sha(str(data["sha256"]))
            return True, "已更新 worker 代码包"
        except Exception as e:  # noqa: BLE001
            return False, "解包 worker 代码失败：%s" % e
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    # ---------------- 采集与探针 ----------------
    def _read_tail_jsonl(self, path: str, offset_attr: str, max_rows: int, full: bool = False,
                         max_bytes: int = 512 * 1024) -> Tuple[List[dict], int, bool]:
        """按条数与字节预算双重约束分批读取增量 JSONL，返回 (行列表, 本批提交游标, 是否还有后续未读行)，绝不提前修改自身游标：
        - 首次启动 full=True：若文件大于 4 MiB 则从末尾 4 MiB 之后的下一个完整行起步，避免远古大文件拖慢，并同样受 max_bytes/max_rows 分批约束；
        - 常规增量与首次续传：从旧游标顺序逐行读取，既不超过 max_rows 条、也不超过 max_bytes 字节，游标仅推进到本批实际读完的完整行末尾，
          不截断跳过前段记录；末尾未写完的半行（无换行符）不推进游标，留待下一轮继续读取。"""
        cur_off = getattr(self, offset_attr, 0)
        if not os.path.isfile(path) or max_rows <= 0 or max_bytes <= 0:
            return [], cur_off if os.path.isfile(path) else 0, False
        try:
            sz = os.path.getsize(path)
            if full:
                # 首次同步大历史文件：最多回看末尾 4 MiB 完整行，然后逐批上送，绝不单次超 2 MiB 触发 413
                win = 4 * 1024 * 1024
                if sz > win:
                    with open(path, "rb") as fh:
                        fh.seek(sz - win)
                        fh.readline()
                        off = fh.tell()
                else:
                    off = 0
            else:
                off = cur_off
                if off > sz:
                    off = 0
            if off >= sz:
                return [], off, False
            rows: List[dict] = []
            used_bytes = 0
            new_off = off
            with open(path, "rb") as fh:
                if off > 0:
                    fh.seek(off)
                while len(rows) < max_rows:
                    pos_before = fh.tell()
                    bline = fh.readline()
                    if not bline:
                        break
                    is_complete = bline.endswith(b"\n")
                    line = bline.decode("utf-8", "replace").strip()
                    if not line:
                        if is_complete:
                            new_off = fh.tell()
                        else:
                            new_off = pos_before
                            break
                        continue
                    try:
                        d = json.loads(line)
                    except ValueError:
                        if is_complete:
                            # 完整行但本身损坏，跳过避免永久卡死游标
                            new_off = fh.tell()
                        else:
                            # 尚未写完的半行，不推进游标等下一轮补全
                            new_off = pos_before
                            break
                        continue
                    row_bytes = len(bline) + 4
                    if rows and used_bytes + row_bytes > max_bytes:
                        # 超出本批字节预算：回退本行，留给下一批继续发送
                        new_off = pos_before
                        break
                    if isinstance(d, dict):
                        rows.append(d)
                        used_bytes += row_bytes
                    new_off = fh.tell()
            has_more = new_off < sz
            return rows, new_off, has_more
        except OSError:
            return [], cur_off, False

    def _read_log_tail(self, path: str, max_lines: int = 80) -> List[str]:
        if not os.path.isfile(path):
            return []
        try:
            with open(path, "rb") as fh:
                fh.seek(0, 2)
                sz = fh.tell()
                fh.seek(max(0, sz - 32768))
                raw = fh.read().decode("utf-8", "replace")
            if sz > 32768 and "\n" in raw:
                raw = raw.split("\n", 1)[1]
            return [x for x in raw.splitlines() if x.strip()][-max_lines:]
        except OSError:
            return []

    def _read_local_regs(self, hdir: str) -> List[dict]:
        qd = os.path.join(hdir, "queues")
        if not os.path.isdir(qd):
            return []
        out = []
        for fn in sorted(os.listdir(qd)):
            if not fn.endswith(".json"):
                continue
            fp = os.path.join(qd, fn)
            try:
                st = os.stat(fp)
                with open(fp, "r", encoding="utf-8") as fh:
                    d = json.loads(fh.read())
                if isinstance(d, dict):
                    out.append({
                        "root": d.get("root"), "jobs": d.get("jobs"), "project": d.get("project"),
                        "stop": d.get("stop"), "gpus": d.get("gpus"), "pool": d.get("pool"),
                        "added": d.get("added"), "added_t": int(st.st_mtime),
                        "key": fn[:-5],
                    })
            except (OSError, ValueError):
                continue
        return out

    def _file_lock(self, path: str) -> _FileLock:
        """获取与本机 worker 共用的跨进程文件锁（复用 worker_home/worker/osutil.py）。"""
        if not os.path.isfile(os.path.join(self.worker_home, "worker", "osutil.py")):
            self.ensure_bundle()
        return _FileLock(path, worker_home=self.worker_home)

    def _env_var(self, root: str, jobs: str, key: str, default: str) -> str:
        """读取清单同名 .env 中的变量（确保已同步 worker/osutil.py 后复用唯一 parse_dotenv）。"""
        if not os.path.isfile(os.path.join(self.worker_home, "worker", "osutil.py")):
            self.ensure_bundle()
        return _env_var(root, jobs, key, default, worker_home=self.worker_home)

    def _run_probe_spec(self, spec: dict) -> Optional[dict]:
        """复用本机同步的 probe.py 执行只读探针采集（shell=False）。"""
        ppath = os.path.join(self.worker_home, "probe.py")
        if not os.path.isfile(ppath):
            ok, _ = self.ensure_bundle()
            if not ok or not os.path.isfile(ppath):
                return None
        # 展开 ~ 路径（probe.py 运行在独立机上）
        sp = dict(spec)
        if sp.get("worker_status"):
            sp["worker_status"] = _expand(sp["worker_status"])
        sp["mounts"] = [_expand(m) for m in (sp.get("mounts") or [])]
        arg = base64.b64encode(json.dumps(sp, ensure_ascii=False).encode("utf-8")).decode("ascii")
        penv = self._clean_child_env()
        penv["PYTHONIOENCODING"] = "utf-8"
        try:
            r = subprocess.run(
                [self._effective_python(), ppath, arg],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                env=penv, timeout=60, shell=False,
                **_no_window_kwargs(),
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if r.returncode != 0 or not r.stdout.strip():
            return None
        try:
            out = json.loads(r.stdout.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return None
        if isinstance(out, dict) and isinstance(out.get("queues"), dict):
            # 为每条队列打上 _key = root|jobs，便于服务端跨多项目按路径回映
            q_by_id = {q.get("id"): q for q in (spec.get("queues") or []) if isinstance(q, dict) and q.get("id")}
            for qid, qv in out["queues"].items():
                if isinstance(qv, dict) and qid in q_by_id:
                    qsrc = q_by_id[qid]
                    qv["_key"] = "%s|%s" % (qsrc.get("root"), qsrc.get("jobs"))
        return out if isinstance(out, dict) else None

    def _collect_meta(self, data_root: Optional[str] = None) -> dict:
        dr = _expand(data_root or self.data_root)
        try:
            os.makedirs(dr, exist_ok=True)
        except OSError:
            pass
        free_gb = None
        try:
            du = shutil.disk_usage(dr)
            free_gb = round(du.free / float(1 << 30), 1)
        except OSError:
            free_gb = None
        wr = os.access(dr, os.W_OK)
        if hasattr(os, "uname"):
            u = os.uname()
            sys_name, sys_rel, sys_arch = u.sysname, u.release, u.machine
        else:
            sys_name = "Windows" if os.name == "nt" else sys.platform
            sys_rel = ""
            sys_arch = os.environ.get("PROCESSOR_ARCHITECTURE") or ""
        rel = sys_rel.lower()
        is_wsl = ("microsoft" in rel) or ("wsl" in rel)
        gpus: List[str] = []
        nvs = shutil.which("nvidia-smi")
        try:
            if nvs:
                out = subprocess.check_output(
                    [nvs, "--query-gpu=name,memory.total", "--format=csv,noheader"],
                    text=True, env=self._clean_child_env(), timeout=6, shell=False,
                    **_no_window_kwargs(),
                )
                gpus = [x.strip() for x in out.splitlines() if x.strip()]
            elif sys.platform == "darwin" and sys_arch == "arm64":
                gpus = ["Apple Silicon (MPS)"]
        except Exception:  # noqa: BLE001
            pass
        return {
            "os": sys_name,
            "release": sys_rel,
            "arch": sys_arch,
            "is_wsl": is_wsl,
            "py": ".".join(map(str, sys.version_info[:3])),
            "gpus": gpus,
            "data_root": dr,
            "free_gb": free_gb,
            "writable": wr,
            "worker_sha": self._bundle_sha,
            "agent_ver": AGENT_VERSION,
        }

    def _write_put_files(self, files: Dict[str, Any]) -> None:
        hdir = self._host_dir()
        os.makedirs(hdir, exist_ok=True)
        for name, val in files.items():
            if not isinstance(name, str) or not PUT_NAME_RE.fullmatch(name):
                continue
            target = os.path.join(hdir, name)
            _write_atomic(target, json.dumps(val, ensure_ascii=False, separators=(",", ":")) + "\n")

    def sync_once(self, _retry_wh: bool = True) -> Tuple[bool, int]:
        """执行一轮 sync 上报并处理响应。返回 (是否成功, HTTP 状态码)。"""
        hdir = self._host_dir()
        status = None
        status_error = None
        st_path = os.path.join(hdir, "status.json")
        if os.path.isfile(st_path):
            try:
                with open(st_path, "r", encoding="utf-8") as fh:
                    raw = fh.read().strip()
                if raw:
                    status = json.loads(raw)
            except (OSError, ValueError):
                status_error = "status.json 解析不了"
        stopped = None
        sp_path = os.path.join(hdir, "stopped")
        if os.path.isfile(sp_path):
            try:
                with open(sp_path, "r", encoding="utf-8", errors="replace") as fh:
                    stopped = fh.read().strip() or None
            except OSError:
                stopped = None

        skip_probe = self._skip_probe_once
        minimal = self._minimal_sync_once
        if skip_probe or minimal:
            # 连续 413 降级保心跳：本轮不带 probe 与增量日志（不推进游标，恢复后再续传）
            events, next_ev_off, more_ev = [], self._ev_offset, False
            usage, next_usage_off, more_usage = [], self._usage_offset, False
            log_lines = []
            regs = [] if minimal else (self._read_local_regs(hdir) if status is None else [])
            probe = None
            if minimal and isinstance(status, dict):
                # 保留 overview._annotate/_host_entry/users.view 必需的骨架键，仅清空易膨胀的大明细
                trimmed: Dict[str, Any] = {
                    k: status[k]
                    for k in ("t", "host", "pid", "gpus", "info", "idle", "ver", "worker_ver", "gpu_busy", "ka", "standalone")
                    if k in status
                }
                raw_run = status.get("running")
                trimmed["running"] = [
                    {k: v for k, v in j.items() if k != "tail"} if isinstance(j, dict) else j
                    for j in raw_run
                ] if isinstance(raw_run, list) else []
                raw_ext = status.get("external")
                trimmed["external"] = list(raw_ext) if isinstance(raw_ext, list) else []
                trimmed["waiting"] = []
                trimmed["queues"] = []
                trimmed["todo"] = []
                trimmed["offers"] = {}
                trimmed["plan"] = {}
                trimmed["voided"] = []
                status = trimmed
        else:
            full = self._first_sync
            budget = max(SYNC_MIN_BATCH_BYTES, min(self._batch_bytes, 512 * 1024))
            ev_rows_lim = 200 if budget >= 64 * 1024 else max(1, budget // 512)
            usage_rows_lim = (400 if full else 120) if budget >= 64 * 1024 else max(1, budget // 1024)
            events, next_ev_off, more_ev = self._read_tail_jsonl(
                os.path.join(hdir, "events.jsonl"), "_ev_offset", ev_rows_lim, full=full, max_bytes=budget,
            )
            usage, next_usage_off, more_usage = self._read_tail_jsonl(
                os.path.join(hdir, "usage.jsonl"), "_usage_offset", usage_rows_lim, full=full, max_bytes=budget,
            )
            log_lines = self._read_log_tail(os.path.join(hdir, "worker.log"), 60 if budget >= 64 * 1024 else 10)
            regs = self._read_local_regs(hdir) if status is None else []

            with self._cfg_lock:
                pspec = dict(self._probe_spec) if isinstance(self._probe_spec, dict) else None
            probe = self._run_probe_spec(pspec) if pspec else None

        # 若本地 host 目录尚缺 sched.json（如目录新建/被清），强制清空 put_sig 请求完整下发
        send_put_sig = self._put_sig
        if send_put_sig and not os.path.isfile(os.path.join(hdir, "sched.json")):
            send_put_sig = ""
            self._put_sig = ""

        base_body: Dict[str, Any] = {
            "clock": int(time.time()),
            "status_error": status_error,
            "stopped": stopped,
            "worker_alive": self._stale_alive(status),
            "log_lines": log_lines,
            "events": events,
            "usage": usage,
            "regs": regs,
            "put_sig": send_put_sig,
            "meta": self._collect_meta(),
        }
        body: Dict[str, Any] = dict(base_body, status=status, probe=probe)
        is_inc_body = False
        # 413 降级保心跳轮次、服务端从没确认过哈希（旧服务端）或本机还没有 worker/pure.py 时都发全量；
        # 哈希只用 worker/pure.py 的唯一实现，不在本文件另留一份（#572 审查）
        wp = None if (skip_probe or minimal or not self._ack_url) else _load_worker_pure(self.worker_home, require="probe_hashes")
        if wp is not None:
            # Level 1：status 整份内容哈希不变跳过（含 t，保证 STALE_S 判定不漂移）
            if isinstance(status, dict) and self._ack_status_sha:
                st_sha = wp.sync_content_hash(status)
                if st_sha == self._ack_status_sha:
                    del body["status"]
                    body.update(status_unchanged=True, status_sha=st_sha)
                    is_inc_body = True
            # Level 1 整份 probe（不含顶层 t）跳过 / Level 2 清单级增量；每条清单只序列化一次
            if isinstance(probe, dict) and (self._ack_probe_sha or self._ack_probe_q_shas):
                pr_sha, q_shas = wp.probe_hashes(probe)
                if pr_sha == self._ack_probe_sha:
                    del body["probe"]
                    body.update(probe_unchanged=True, probe_sha=pr_sha)
                    if probe.get("t") is not None:
                        body["probe_t"] = probe.get("t")
                    is_inc_body = True
                else:
                    delta_probe, unchanged_qs, is_delta = wp.build_probe_delta(probe, self._ack_probe_q_shas, q_shas)
                    if is_delta:
                        body.update(probe_delta=True, probe=delta_probe, probe_unchanged_queues=unchanged_qs, probe_sha=pr_sha)
                        is_inc_body = True

        code, resp = 0, {}
        if is_inc_body:
            # 增量体只发给确认过这份基线的入口（不随 Poll 线程轮转）；那边没回 200（409 standby、网络错误等）就清掉基线、照常轮转发全量，
            # 免得部署交接或主备切换时把省略正文的增量体发给没确认过基线（或不认这些字段）的看板
            try:
                code, resp = self.http.request("POST", "/api/agent/sync", body=body, timeout=30.0, base_url=self._ack_url)
            except (urllib.error.URLError, OSError, ValueError):
                code = 0
            if code != 200:
                if (code == 0 or (code == 409 and resp.get("standby"))) and self.http.current_url() == self._ack_url:
                    self.http._rotate()   # 那个入口不可用：全量直接从下一个入口发起，不再先撞它一次
                self._clear_sync_ack()
        if code != 200:
            code, resp = self.http.request("POST", "/api/agent/sync", body=dict(base_body, status=status, probe=probe), timeout=30.0)
        if code != 200 or not isinstance(resp, dict):
            if code == 413:
                if self._batch_bytes > SYNC_MIN_BATCH_BYTES:
                    # 请求体超限：先减半增量批次预算并唤醒下一轮缩批重试
                    self._batch_bytes = max(SYNC_MIN_BATCH_BYTES, self._batch_bytes // 2)
                    self._wake_sync.set()
                elif not skip_probe:
                    # 批次已见底仍 413：下一轮临时跳过 probe 仅上报核心 status 维持心跳，防止永久假掉线
                    self._skip_probe_once = True
                    _log("sync 缩批至最小仍返回 413，下一轮临时跳过 probe 仅上报核心心跳")
                    self._wake_sync.set()
                elif not minimal:
                    # 跳过 probe 后连 status 也超限：进一步退化为精简心跳保在线
                    self._skip_probe_once = True
                    self._minimal_sync_once = True
                    _log("sync 跳过 probe 后仍返回 413，下一轮改发精简心跳维持在线")
                    self._wake_sync.set()
            return False, code
        # 仅在服务端确认 200 后才提交增量日志游标并清除一次性降级标志，失败时下次自动重发不丢记录
        self._skip_probe_once = False
        self._minimal_sync_once = False
        self._ev_offset = next_ev_off
        self._usage_offset = next_usage_off
        if not skip_probe and not minimal:
            self._first_sync = False
            if self._batch_bytes < 512 * 1024:
                self._batch_bytes = min(512 * 1024, self._batch_bytes * 2)
        if more_ev or more_usage:
            self._wake_sync.set()

        if isinstance(resp.get("sync_interval"), (int, float)) and resp["sync_interval"] >= 5:
            self.interval = int(resp["sync_interval"])
        wh_changed = False
        if isinstance(resp.get("host_cfg"), dict):
            wh_changed = self._apply_host_cfg(resp["host_cfg"])

        # 按服务端 200 响应更新两级哈希确认基线（413 降级轮或目录切换轮不缓存旧基线；服务端要求补发时立即清基线并唤醒）
        if skip_probe or minimal or wh_changed:
            self._clear_sync_ack()
        else:
            ack_url = self.http.last_base()   # 实际回这份响应的入口（本线程记的），不用会被 Poll 线程改的 current_url
            if resp.get("need_full_status"):
                self._ack_status_sha = None
                self._wake_sync.set()
            elif "status_sha" in resp:
                s_ack = resp.get("status_sha")
                self._ack_status_sha = str(s_ack) if isinstance(s_ack, str) and s_ack else None
            else:
                self._ack_status_sha = None

            if resp.get("need_full_probe"):
                self._ack_probe_sha = None
                self._ack_probe_q_shas = {}
                self._wake_sync.set()
            elif "probe_sha" in resp:
                p_ack = resp.get("probe_sha")
                self._ack_probe_sha = str(p_ack) if isinstance(p_ack, str) and p_ack else None
                q_ack = resp.get("probe_queue_shas")
                if isinstance(q_ack, dict):
                    self._ack_probe_q_shas = {
                        str(k): str(v)
                        for k, v in q_ack.items()
                        if isinstance(k, str) and isinstance(v, str) and v
                    }
                else:
                    self._ack_probe_q_shas = {}
            else:
                self._ack_probe_sha = None
                self._ack_probe_q_shas = {}

            if self._ack_status_sha or self._ack_probe_sha or self._ack_probe_q_shas:
                self._ack_url = ack_url
            else:
                self._ack_url = None
        if isinstance(resp.get("probe_spec"), dict):
            with self._cfg_lock:
                self._probe_spec = resp["probe_spec"]
        if isinstance(resp.get("put"), dict):
            self._write_put_files(resp["put"])
            self._put_sig = str(resp.get("put_sig") or "")
            self._poll_seen_put_sig = self._put_sig
        elif resp.get("put_sig") and not wh_changed:
            # 目录切换时绝不确认旧目录的 put_sig，等新目录拿到完整 put 后再记签名
            self._put_sig = str(resp["put_sig"])
            self._poll_seen_put_sig = self._put_sig

        # 按需拉取最新 worker/probe 代码包（仅在需要时）
        want_sha = resp.get("worker_bundle_sha")
        if want_sha and want_sha != self._bundle_sha:
            ok, msg = self.ensure_bundle(expected_sha=want_sha)
            if not ok:
                _log(msg)

        for cmd in resp.get("commands") or []:
            self._handle_and_ack(cmd)

        # 若本轮切换了 worker_home 且响应未携带 put，立即以空 put_sig 补发一轮，确保新目录立刻落盘 sched.json 等配置
        if wh_changed and not isinstance(resp.get("put"), dict) and _retry_wh:
            return self.sync_once(_retry_wh=False)
        return True, code

    # ---------------- 白名单结构化控制动作执行 ----------------
    def _handle_and_ack(self, cmd: dict) -> None:
        if not isinstance(cmd, dict):
            return
        cid = str(cmd.get("cmd_id") or "").strip()
        op = str(cmd.get("op") or "").strip()
        payload = cmd.get("payload") if isinstance(cmd.get("payload"), dict) else {}
        if not cid:
            return
        res = self.execute_op(op, payload)
        ack_body = {
            "cmd_id": cid,
            "ok": bool(res.get("ok")),
            "rc": int(res.get("rc", 0 if res.get("ok") else 1)),
            "out": str(res.get("out") or ""),
            "data": res.get("data"),
            "error": res.get("error"),
        }
        try:
            self.http.request("POST", "/api/agent/ack", body=ack_body, timeout=20.0)
        except Exception as e:  # noqa: BLE001
            _log("回报指令 %s(%s) 回执失败：%s" % (op, cid[:8], e))
        if op not in ("ping", "probe_now", "queue_ls", "queue_read_env", "job_log", "project_worker_state"):
            self._wake_sync.set()

    def execute_op(self, op: str, payload: dict) -> dict:
        """严格按 ALLOWED_OPS 分发结构化指令，绝不执行任意 shell 或远端代码。"""
        if op not in ALLOWED_OPS:
            return {"ok": False, "rc": 2, "error": "拒绝执行未授权指令：%s" % op}
        try:
            fn = getattr(self, "_op_" + op, None)
            if fn is None:
                return {"ok": False, "rc": 2, "error": "未实现指令：%s" % op}
            return fn(payload)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "rc": 1, "error": str(e)}

    def _op_ping(self, p: dict) -> dict:
        return {"ok": True, "rc": 0, "data": self._collect_meta(p.get("data_root"))}

    def _op_sync_put(self, p: dict) -> dict:
        files = p.get("files")
        if not isinstance(files, dict):
            return {"ok": False, "rc": 2, "error": "缺少 put files"}
        self._write_put_files(files)
        if p.get("put_sig"):
            self._put_sig = str(p["put_sig"])
        return {"ok": True, "rc": 0, "data": {"ok": True, "written": sorted(str(k) for k in files if isinstance(k, str) and PUT_NAME_RE.fullmatch(k))}}

    def _op_probe_now(self, p: dict) -> dict:
        spec = p.get("spec")
        if not isinstance(spec, dict):
            return {"ok": False, "rc": 2, "error": "缺少 probe spec"}
        out = self._run_probe_spec(spec)
        if out is None:
            return {"ok": False, "rc": 1, "error": "执行本地探针失败"}
        return {"ok": True, "rc": 0, "data": out}

    def _worker_script(self, p: dict) -> Tuple[str, str, Dict[str, str]]:
        wh = _expand(p.get("worker_home") or self.worker_home)
        py = self._effective_python(p.get("python"))
        env = self._build_worker_env(p.get("env") if isinstance(p.get("env"), dict) else None, worker_home=wh)
        return wh, py, env

    def _worker_running(self) -> bool:
        """worker 进程在不在：复用 labmon_worker.py ls 的「worker：运行中」（与 _op_worker_start 同一口径，跨平台由 worker 自己判 PID 与命令行）。"""
        wh, py, env = self._worker_script({})
        wpath = os.path.join(wh, "labmon_worker.py")
        if not os.path.isfile(wpath):
            return False
        try:
            r = subprocess.run([py, wpath, "ls", "--host", self.host_id], capture_output=True, text=True, encoding="utf-8", errors="replace",
                               env=env, timeout=15, shell=False, **_no_window_kwargs())
        except (OSError, subprocess.TimeoutExpired):
            return False
        return (r.stdout or "").strip().startswith("worker：运行中")

    def _stale_alive(self, status: Any) -> Optional[bool]:
        """状态已过看板下发的 worker_stale（探针规格里的 STALE_S）时核实 worker 进程在不在，带进 sync 让看板分清“慢”与“不在”（#599）；
        状态新鲜、没有状态文件或还没收到探针规格时不查（None）。至多 ALIVE_CHECK_S 秒查一次，免得 worker 真停着时每轮都起一个 Python。"""
        with self._cfg_lock:
            stale = (self._probe_spec or {}).get("worker_stale") if isinstance(self._probe_spec, dict) else None
        t_st = status.get("t") if isinstance(status, dict) else None
        if not isinstance(stale, (int, float)) or not isinstance(t_st, (int, float)):
            return None
        now = time.time()
        if now - t_st < stale:
            self._alive_chk = None
            return None
        if self._alive_chk is None or now - self._alive_chk[0] >= ALIVE_CHECK_S:
            self._alive_chk = (now, self._worker_running())
        return self._alive_chk[1]

    def _op_worker_start(self, p: dict) -> dict:
        wh, py, env = self._worker_script(p)
        hid = self.host_id
        deploy = p.get("deploy", True)
        wpath = os.path.join(wh, "labmon_worker.py")
        want_sha = p.get("bundle_sha")
        old_pid = ""
        if deploy == "if_missing":
            if not os.path.isfile(wpath):
                ok, msg = self.ensure_bundle(expected_sha=want_sha, force=True)
                if not ok:
                    return {"ok": False, "rc": 1, "out": msg, "error": msg}
            r_ls = subprocess.run([py, wpath, "ls", "--host", hid], capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=15, shell=False, **_no_window_kwargs())
            if (r_ls.stdout or "").strip().startswith("worker：运行中"):
                return {"ok": True, "rc": 0, "out": r_ls.stdout}
            cmd = [py, wpath, "run", "--host", hid, "--daemon"]
        else:
            ok, msg = self.ensure_bundle(expected_sha=want_sha, force=bool(want_sha and want_sha != self._bundle_sha) or not os.path.isfile(wpath))
            if not ok:
                return {"ok": False, "rc": 1, "out": msg, "error": msg}
            r_ls = subprocess.run([py, wpath, "ls", "--host", hid], capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=15, shell=False, **_no_window_kwargs())
            old = LS_PID_RE.match((r_ls.stdout or "").strip())     # 在跑的旧 worker：--replace 要等它交接（#686）
            old_pid = old.group(1) if old else ""
            cmd = [py, wpath, "run", "--host", hid, "--replace", "--daemon"]
        if p.get("standalone", True):
            cmd.append("--standalone")
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=20, shell=False, **_no_window_kwargs())
        if r.returncode != 0:
            return {"ok": False, "rc": r.returncode, "out": r.stdout + r.stderr, "error": (r.stderr or r.stdout).strip()}
        # 拉起核对（#686，与 workerctl.run_out("start") 的远端脚本同一口径）：新 worker 等旧的做完这一轮、退出后才写 worker.pid，
        # 其间 ls 报“未运行”；有旧 worker 就等 pid 文件换成别的 PID，最多 START_WAIT_S 秒，再隔 START_CHECK_S 秒看 ls，“运行中”且不是旧 PID 才算成了
        pidf = os.path.join(wh, "hosts", hid, "worker.pid")
        for _ in range(START_WAIT_S if old_pid else 0):
            try:
                with open(pidf, encoding="utf-8") as f:
                    now_pid = f.read().strip()
            except OSError:
                now_pid = ""
            if now_pid and now_pid != old_pid:
                break
            time.sleep(1)
        time.sleep(START_CHECK_S)
        r_chk = subprocess.run([py, wpath, "ls", "--host", hid], capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=15, shell=False, **_no_window_kwargs())
        out = (r_chk.stdout or "") + (r_chk.stderr or "")
        m = LS_PID_RE.match(out.strip())
        stuck = bool(old_pid and m and m.group(1) == old_pid)
        if out.strip().startswith("worker：运行中") and not stuck:
            return {"ok": True, "rc": 0, "out": out}
        tail = "\n".join(self._read_log_tail(os.path.join(wh, "hosts", hid, "worker.log"), 12))
        why = "旧 worker（PID %s）%d 秒内没交接给新 worker（新 worker 等它做完这一轮退出）" % (old_pid, START_WAIT_S) if stuck else "worker 拉起后未保持运行"
        return {"ok": False, "rc": 3, "out": out + ("\n---- worker.log 末尾\n" + tail if tail else "") + ("\n---- " + why if stuck else ""), "error": why}

    def _op_worker_stop(self, p: dict) -> dict:
        wh, py, env = self._worker_script(p)
        hid = self.host_id
        wpath = os.path.join(wh, "labmon_worker.py")
        reason = p.get("reason")
        if not os.path.isfile(wpath):
            hdir = os.path.join(wh, "hosts", hid)
            os.makedirs(hdir, exist_ok=True)
            tag = ("auto:%s %s" % (reason, time.strftime("%Y-%m-%d %H:%M:%S"))) if reason else ("manual:%s" % time.strftime("%Y-%m-%d %H:%M:%S"))
            _write_atomic(os.path.join(hdir, "stopped"), tag + "\n")
            return {"ok": True, "rc": 0, "out": "worker 未安装"}
        r = subprocess.run([py, wpath, "stop", "--host", hid], capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=20, shell=False, **_no_window_kwargs())
        if r.returncode == 0 or reason:
            hdir = os.path.join(wh, "hosts", hid)
            os.makedirs(hdir, exist_ok=True)
            tag = ("auto:%s %s" % (reason, time.strftime("%Y-%m-%d %H:%M:%S"))) if reason else ("manual:%s" % time.strftime("%Y-%m-%d %H:%M:%S"))
            _write_atomic(os.path.join(hdir, "stopped"), tag + "\n")
        return {"ok": r.returncode == 0, "rc": r.returncode, "out": r.stdout + r.stderr}

    def _op_worker_cmd(self, p: dict) -> dict:
        sub = str(p.get("sub") or "").strip()
        if sub not in ALLOWED_WORKER_SUBS:
            return {"ok": False, "rc": 2, "error": "不允许的 worker 子命令：%s" % sub}
        wh, py, env = self._worker_script(p)
        wpath = os.path.join(wh, "labmon_worker.py")
        if not os.path.isfile(wpath):
            ok, msg = self.ensure_bundle()
            if not ok or not os.path.isfile(wpath):
                return {"ok": False, "rc": 1, "out": msg, "error": msg}
        argv = [py, wpath, sub]
        for a in (p.get("args") or []):
            argv.append(str(a))
        if p.get("gpus"):
            argv.extend(["--gpus", str(p["gpus"])])
        opts = p.get("opts") if isinstance(p.get("opts"), dict) else {}
        bool_flags = {"idle": "--idle", "list": "--list", "json": "--json", "cache": "--cache",
                      "scratch": "--scratch", "dry_run": "--dry-run", "yes": "--yes"}
        val_flags = {"project": "--project", "stop": "--stop", "pool": "--pool",
                     "expect_project": "--expect-project", "hosts": "--hosts"}
        for k, flag in bool_flags.items():
            if opts.get(k):
                argv.append(flag)
        for k, flag in val_flags.items():
            if opts.get(k):
                argv.extend([flag, str(opts[k])])
        argv.extend(["--host", self.host_id])
        r = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=25, shell=False, **_no_window_kwargs())
        return {"ok": r.returncode == 0, "rc": r.returncode, "out": r.stdout + r.stderr}

    def _op_override(self, p: dict) -> dict:
        action = str(p.get("action") or "")
        kind = str(p.get("kind") or "")
        if action not in ALLOWED_OVERRIDE_ACTIONS or kind not in ALLOWED_OVERRIDE_KINDS:
            return {"ok": False, "rc": 2, "error": "非法临时指令参数"}
        wh, py, env = self._worker_script(p)
        wpath = os.path.join(wh, "labmon_worker.py")
        if not os.path.isfile(wpath):
            ok, msg = self.ensure_bundle()
            if not ok or not os.path.isfile(wpath):
                return {"ok": False, "rc": 1, "out": msg, "error": msg}
        argv = [py, wpath, "override", action, kind]
        if p.get("target"):
            argv.append(str(p["target"]))
        if p.get("until") is not None:
            argv.extend(["--until", str(p["until"])])
        if p.get("now"):
            argv.append("--now")
        if p.get("at") is not None:
            argv.extend(["--at", str(p["at"])])
        if p.get("keep"):
            argv.extend(["--keep", json.dumps(p["keep"], ensure_ascii=False)])
        if p.get("once"):
            argv.append("--once")
        if p.get("by"):
            argv.extend(["--by", str(p["by"])])
        if p.get("expect_by") is not None:
            argv.extend(["--expect-by", str(p["expect_by"])])
        argv.extend(["--host", self.host_id])
        r = subprocess.run(argv, capture_output=True, text=True, encoding="utf-8", errors="replace", env=env, timeout=20, shell=False, **_no_window_kwargs())
        return {"ok": r.returncode == 0, "rc": r.returncode, "out": r.stdout + r.stderr}

    def _op_reset_hist(self, p: dict) -> dict:
        wh = _expand(p.get("worker_home") or self.worker_home)
        os.makedirs(wh, exist_ok=True)
        fp = os.path.join(wh, "hist_reset.json")
        now = round(time.time(), 3)
        cutoff = now - 90 * 86400
        proj = str(p.get("project") or "").strip()
        tag = str(p["tag"]).strip() if isinstance(p.get("tag"), str) and p["tag"].strip() else None
        raw_name = str(p["name"]).strip() if isinstance(p.get("name"), str) and p["name"].strip() else None
        norm_name = re.sub(r"([_-](s|seed|rep)\d+)+$", "", raw_name) if raw_name else None
        if not proj:
            return {"ok": False, "rc": 2, "error": "缺少 project"}
        with self._file_lock(fp + ".lock"):
            rules = []
            if os.path.exists(fp):
                try:
                    with open(fp, "r", encoding="utf-8") as fh:
                        d = json.loads(fh.read() or "{}")
                    if isinstance(d, dict) and isinstance(d.get("rules"), list):
                        rules = d["rules"]
                except (OSError, ValueError):
                    rules = []
            best = {}
            for r in rules:
                if not isinstance(r, dict):
                    continue
                rp = r.get("project")
                if not isinstance(rp, str) or not rp.strip():
                    continue
                rtg = r.get("tag").strip() if isinstance(r.get("tag"), str) and r.get("tag").strip() else None
                rnm = re.sub(r"([_-](s|seed|rep)\d+)+$", "", r.get("name").strip()) if isinstance(r.get("name"), str) and r.get("name").strip() else None
                if not rtg and not rnm:
                    continue
                try:
                    rt = float(r.get("t"))
                except (TypeError, ValueError):
                    continue
                if rt < cutoff:
                    continue
                k = (rp.strip(), rtg, rnm)
                if k not in best or rt > best[k]:
                    best[k] = rt
            best[(proj, tag, norm_name)] = now
            out_rules = [
                {"project": k[0], "tag": k[1], "name": k[2], "t": best[k]}
                for k in sorted(best, key=lambda x: (x[0], x[1] or "", x[2] or ""))
            ]
            _write_atomic(fp, json.dumps({"rules": out_rules}, ensure_ascii=False))
        return {"ok": True, "rc": 0, "data": {"ok": True, "t": now, "name": norm_name, "count": len(out_rules)}, "out": "ok"}

    def _op_clear_stopped(self, p: dict) -> dict:
        wh = _expand(p.get("worker_home") or self.worker_home)
        sf = os.path.join(wh, "hosts", self.host_id, "stopped")
        try:
            if os.path.exists(sf):
                os.unlink(sf)
        except OSError as e:
            return {"ok": False, "rc": 1, "error": str(e)}
        return {"ok": True, "rc": 0, "out": "ok"}

    def _op_clear_overrides(self, p: dict) -> dict:
        wh = _expand(p.get("worker_home") or self.worker_home)
        hd = os.path.join(wh, "hosts", self.host_id)
        ovr = os.path.join(hd, "overrides.json")
        if p.get("borrow_only"):
            n = 0
            if os.path.exists(ovr):
                with self._file_lock(ovr + ".lock"):
                    try:
                        with open(ovr, "r", encoding="utf-8") as fh:
                            cur = json.loads(fh.read().strip() or "[]")
                    except (OSError, ValueError):
                        cur = []
                    keep = [o for o in cur if not (o.get("kind") == "guest" or (o.get("kind") == "deadline" and o.get("target") == "borrow"))]
                    n = len(cur) - len(keep)
                    if n:
                        _write_atomic(ovr, json.dumps(keep, ensure_ascii=False))
            msg = "已清 %d 条遗留借用指令" % n if n else "无遗留借用指令"
        else:
            if os.path.exists(ovr):
                os.unlink(ovr)
            msg = "已删 overrides.json"
        cq = p.get("clear_queues")
        if isinstance(cq, dict):
            qd = os.path.join(hd, "queues")
            if os.path.isdir(qd):
                with self._file_lock(os.path.join(wh, "reg.lock")):
                    keep_s = set(cq["keep"]) if cq.get("keep") is not None else None
                    drop_s = set(cq["drop"]) if cq.get("drop") else None
                    since = cq.get("since")
                    for fn in os.listdir(qd):
                        if not fn.endswith(".json"):
                            continue
                        fp = os.path.join(qd, fn)
                        rm = False
                        try:
                            with open(fp, "r", encoding="utf-8") as fh:
                                reg = json.loads(fh.read())
                            proj = reg.get("project") if isinstance(reg, dict) else None
                        except (OSError, ValueError):
                            proj = None
                            rm = True
                        if not rm:
                            if keep_s is not None:
                                rm = proj not in keep_s
                            elif drop_s is not None or since is not None:
                                if drop_s and proj in drop_s:
                                    rm = True
                                elif since is not None:
                                    try:
                                        rm = os.stat(fp).st_mtime >= float(since) - 5
                                    except OSError:
                                        rm = False
                            else:
                                rm = True
                        if rm:
                            try:
                                os.unlink(fp)
                            except OSError:
                                pass
            if cq.get("rm_sched", True):
                sp = os.path.join(hd, "sched.json")
                if os.path.exists(sp):
                    try:
                        os.unlink(sp)
                    except OSError:
                        pass
        return {"ok": True, "rc": 0, "out": msg}

    def _op_project_init(self, p: dict) -> dict:
        dr = _expand(p.get("data_root") or self.data_root)
        standalone = bool(p.get("standalone", True))
        name = p.get("name")
        if name and not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", str(name)):
            return {"ok": False, "rc": 2, "error": "非法项目名"}
        proj_rel = p.get("proj_rel")
        proj_base = p.get("proj_base")
        pbase = os.path.join(dr, "projects")
        custom_base = False
        if standalone and isinstance(proj_base, str) and proj_base.strip():
            raw_pb = proj_base.strip()
            if any(c in raw_pb for c in ("\x00", "\r", "\n")) or ".." in raw_pb.replace("\\", "/").split("/"):
                return {"ok": False, "rc": 2, "error": "非法项目根目录"}
            pbase = _expand(raw_pb)
            custom_base = True
        elif standalone and isinstance(proj_rel, str) and proj_rel.strip():
            raw_pr = proj_rel.strip()
            if any(c in raw_pr for c in ("\x00", "\r", "\n")) or os.path.isabs(raw_pr) or ".." in raw_pr.replace("\\", "/").split("/"):
                return {"ok": False, "rc": 2, "error": "非法项目相对目录"}
            pbase = os.path.join(dr, *raw_pr.replace("\\", "/").split("/"))
            custom_base = True
        os.makedirs(dr, exist_ok=True)
        dirs = ["envs", "datasets", "weights", "archive"]
        if standalone:
            dirs.extend(["labmon", ".tmp"])
        for d in dirs:
            os.makedirs(os.path.join(dr, d), exist_ok=True)
        if standalone:
            if name:
                for sub in ("code", "queues", "runs"):
                    os.makedirs(os.path.join(pbase, name, sub), exist_ok=True)
            else:
                os.makedirs(pbase, exist_ok=True)
        else:
            os.makedirs(os.path.join(pbase, name) if name else pbase, exist_ok=True)
        if isinstance(p.get("readme"), str) and p["readme"]:
            _write_atomic(os.path.join(dr, "README.md"), p["readme"])
        lines = []
        for sub in ("envs", "datasets", "weights"):
            sd = os.path.join(dr, sub)
            items = sorted(os.listdir(sd)) if os.path.isdir(sd) else []
            lines.append("%s/：%s" % (sub, " ".join(items)))
        pbase_disp = pbase.rstrip("/\\")
        if name:
            if standalone:
                lines.append("已建 %s/%s/（含 code/、queues/、runs/）" % (pbase_disp, name))
            else:
                lines.append("已建 %s/%s/" % (pbase_disp, name))
        elif custom_base:
            lines.append("个人项目目录：%s/" % pbase_disp)
        return {"ok": True, "rc": 0, "out": "\n".join(lines) + "\n"}

    def _op_project_worker_state(self, p: dict) -> dict:
        wh = _expand(p.get("worker_home") or self.worker_home)
        hdir = os.path.join(wh, "hosts", self.host_id)
        regs = self._read_local_regs(hdir)
        status = None
        overrides = []
        sp = os.path.join(hdir, "status.json")
        if os.path.isfile(sp):
            try:
                with open(sp, "r", encoding="utf-8") as fh:
                    status = json.loads(fh.read())
            except (OSError, ValueError):
                return {"ok": False, "rc": 1, "error": "status.json 读失败"}
        op_f = os.path.join(hdir, "overrides.json")
        if os.path.isfile(op_f):
            try:
                with open(op_f, "r", encoding="utf-8") as fh:
                    raw = json.loads(fh.read())
                if isinstance(raw, list):
                    overrides = raw
            except (OSError, ValueError):
                return {"ok": False, "rc": 1, "error": "overrides.json 读失败"}
        return {"ok": True, "rc": 0, "data": {"regs": regs, "status": status, "overrides": overrides}}

    # ---------------- 受控队列纯 Python 操作 ----------------
    def _op_queue_ls(self, p: dict) -> dict:
        out = []
        for item in p.get("items") or []:
            root, jobs = item.get("root", ""), item.get("jobs", "")
            jp = _safe_join(root, jobs)
            if not jp or not os.path.isfile(jp):
                out.append({"root": root, "jobs": jobs, "error": "清单文件不存在：%s" % (jp or jobs), "rows": [], "par": 1})
                continue
            try:
                with open(jp, "r", encoding="utf-8", errors="replace") as fh:
                    txt = fh.read()
            except OSError as e:
                out.append({"root": root, "jobs": jobs, "error": str(e), "rows": [], "par": 1})
                continue
            st_dir = self._env_var(root, jobs, "QUEUE_STATE", "results/_queue")
            cur, done, failed = _read_queue_state(st_dir)
            m = PAR_RE.search(txt or "")
            par = max(1, int(m.group(1))) if m else 1
            rows = []
            for _, nm, _, raw in _parse_queue_lines(txt):
                st = "running" if nm in cur else ("done" if nm in done else ("failed" if nm in failed else "pending"))
                rows.append({"name": nm, "status": st, "line": raw.strip()})
            out.append({"root": root, "jobs": jobs, "par": par, "rows": rows,
                        "done": sorted(done), "failed": sorted(failed), "running": sorted(cur)})
        return {"ok": True, "rc": 0, "data": {"ok": True, "items": out}}

    def _op_queue_add(self, p: dict) -> dict:
        root, jobs, project = p["root"], p["jobs"], p["project"]
        new_items = p.get("items") or []
        before = p.get("before")
        if p.get("restore"):
            # 写回剪下的行只用于算力池共享清单（#581），池里不能有出站 Agent 主机：不认的参数不静默当普通写入
            return {"ok": False, "rc": 2, "data": {"ok": False, "code": 400, "error": "Agent 主机上没有算力池共享清单，不支持 restore 写回"}}
        jp = _safe_join(root, jobs)
        if not jp or not os.path.isfile(jp):
            return {"ok": False, "rc": 2, "data": {"ok": False, "code": 404, "error": "清单文件不存在：%s" % (jp or jobs)}}
        with self._file_lock(jp + ".lock"):
            with open(jp, "r", encoding="utf-8", errors="replace") as fh:
                txt = fh.read()
            st_dir = self._env_var(root, jobs, "QUEUE_STATE", "results/_queue")
            cur, done, failed = _read_queue_state(st_dir)
            parsed = _parse_queue_lines(txt)
            existing = {nm for _, nm, _, _ in parsed} | cur
            # same_ok（queue move 写目标，#581）：同名且整行一字不差的已经在了，算已写过（already），可以原样再发；同名但内容不同照旧拒
            have = {}
            for _, nm, _, raw in parsed:
                have.setdefault(nm, raw.strip())
            already = [it["name"] for it in new_items if p.get("same_ok") and have.get(it["name"]) == it["line"].strip()]
            dup = [it["name"] for it in new_items if it["name"] in existing and it["name"] not in already]
            if dup:
                return {"ok": False, "rc": 2, "data": {"ok": False, "code": 409, "error": "清单中已存在同名任务：%s" % "、".join(dup)}}
            new_items = [it for it in new_items if it["name"] not in already]
            raw_lines = txt.splitlines()
            ins_lines = [it["line"] for it in new_items]
            if not new_items:
                merged_lines = raw_lines
            elif before:
                hit_idx = None
                for idx, nm, _, _ in parsed:
                    if nm == before:
                        hit_idx = idx
                        break
                if hit_idx is None:
                    return {"ok": False, "rc": 2, "data": {"ok": False, "code": 404, "error": "找不到插前目标任务：%s" % before}}
                if before in cur or before in done or before in failed:
                    return {"ok": False, "rc": 2, "data": {"ok": False, "code": 409, "error": "任务 %s 已在运行或已结束，不能插在它前面" % before}}
                merged_lines = raw_lines[:hit_idx] + ins_lines + raw_lines[hit_idx:]
            else:
                merged_lines = raw_lines + ins_lines
            merged_txt = "\n".join(merged_lines) + ("\n" if merged_lines else "")
            cyc = new_items and _check_cycle(merged_txt, project, done, failed, cur, worker_home=self.worker_home)
            if cyc:
                return {"ok": False, "rc": 2, "data": {"ok": False, "code": 400, "error": "写入后依赖成环，已拒绝落盘：%s" % cyc}}
            if new_items:
                _write_atomic(jp, merged_txt)
        return {"ok": True, "rc": 0, "data": {"ok": True, "added": [it["name"] for it in new_items], "already": already,
                                             "total": len(_parse_queue_lines(merged_txt)), "before": before}}

    def _op_queue_rm(self, p: dict) -> dict:
        root, jobs, names = p["root"], p["jobs"], p.get("names") or []
        want = set(names)
        jp = _safe_join(root, jobs)
        if not jp or not os.path.isfile(jp):
            return {"ok": False, "rc": 2, "data": {"ok": False, "code": 404, "error": "清单文件不存在：%s" % (jp or jobs)}}
        with self._file_lock(jp + ".lock"):
            with open(jp, "r", encoding="utf-8", errors="replace") as fh:
                txt = fh.read()
            st_dir = self._env_var(root, jobs, "QUEUE_STATE", "results/_queue")
            cur, _done, _failed = _read_queue_state(st_dir)
            busy = [n for n in names if n in cur]
            if busy:
                return {"ok": False, "rc": 2, "data": {"ok": False, "code": 409, "error": "任务正在运行中，禁止删除：%s" % "、".join(busy)}}
            parsed = _parse_queue_lines(txt)
            present = {nm for _, nm, _, _ in parsed}
            expect = p.get("expect")
            gone = []
            if expect is not None:
                # expect（queue move 删源，#581）：{任务: 整行}，只删一字不差的那几行；已经不在的算删过了（gone）；同名但内容变了的不删
                have = {}
                for _, nm, _, raw in parsed:
                    have.setdefault(nm, raw.strip())
                gone = [n for n in names if n not in present]
                changed = [n for n in names if n in present and have[n] != (expect.get(n) or "").strip()]
                if changed:
                    return {"ok": False, "rc": 2, "data": {"ok": False, "code": 409, "error": "源清单里这几行刚被改过，没有删：%s" % "、".join(changed)}}
                want = set(names) - set(gone)
            missing = [n for n in names if n not in present and n not in gone]
            if missing:
                return {"ok": False, "rc": 2, "data": {"ok": False, "code": 404, "error": "清单中找不到任务：%s" % "、".join(missing)}}
            drop_idx = {idx for idx, nm, _, _ in parsed if nm in want}
            kept = [l for i, l in enumerate(txt.splitlines()) if i not in drop_idx]
            new_txt = "\n".join(kept) + ("\n" if kept else "")
            _write_atomic(jp, new_txt)
        return {"ok": True, "rc": 0, "data": {"ok": True, "removed": [n for n in names if n not in gone], "gone": gone,
                                             "remaining": len(_parse_queue_lines(new_txt))}}

    def _op_queue_retry(self, p: dict) -> dict:
        root, jobs, project = p["root"], p["jobs"], p["project"]
        names = list(p.get("names") or [])
        all_failed = bool(p.get("all_failed"))
        jp = _safe_join(root, jobs)
        if not jp or not os.path.isfile(jp):
            return {"ok": False, "rc": 2, "data": {"ok": False, "code": 404, "error": "清单文件不存在：%s" % (jp or jobs)}}
        with self._file_lock(jp + ".lock"):
            with open(jp, "r", encoding="utf-8", errors="replace") as fh:
                txt = fh.read()
            st_dir = self._env_var(root, jobs, "QUEUE_STATE", "results/_queue")
            cur, done, failed = _read_queue_state(st_dir)
            parsed = _parse_queue_lines(txt)
            present_order = list(dict.fromkeys(nm for _, nm, _, _ in parsed))
            present = set(present_order)
            if all_failed:
                targets = [nm for nm in present_order if nm in failed and nm not in cur and nm not in done]
                if not targets:
                    return {"ok": True, "rc": 0, "data": {"ok": True, "retried": [], "all_failed": True}}
            else:
                missing = [n for n in names if n not in present]
                if missing:
                    return {"ok": False, "rc": 2, "data": {"ok": False, "code": 404, "error": "清单中找不到任务：%s" % "、".join(missing)}}
                busy = [n for n in names if n in cur]
                if busy:
                    return {"ok": False, "rc": 2, "data": {"ok": False, "code": 409, "error": "任务正在运行中，禁止重跑：%s" % "、".join(busy)}}
                already_done = [n for n in names if n in done]
                if already_done:
                    return {"ok": False, "rc": 2, "data": {"ok": False, "code": 409, "error": "任务已完成（.done），不能用 queue retry 重跑：%s" % "、".join(already_done)}}
                not_failed = [n for n in names if n not in failed]
                if not_failed:
                    return {"ok": False, "rc": 2, "data": {"ok": False, "code": 409, "error": "任务未处于失败状态（缺少 .failed）：%s" % "、".join(not_failed)}}
                targets = names
            new_failed = failed - set(targets)
            cyc = _check_cycle(txt, project, done, new_failed, cur, worker_home=self.worker_home)
            if cyc:
                return {"ok": False, "rc": 2, "data": {"ok": False, "code": 400, "error": "恢复待跑后依赖成环，已拒绝重跑：%s" % cyc}}
            for n in targets:
                # 先删除旧 .rc，最后删除 .failed，防止队列未休眠时 worker 抢先启动新实例并被误删新 .rc
                for ext in (".rc", ".failed"):
                    fp = os.path.join(st_dir, n + ext)
                    if os.path.exists(fp):
                        try:
                            os.remove(fp)
                        except FileNotFoundError:
                            pass
            st0 = os.stat(jp)
            os.utime(jp, None)
            if os.stat(jp).st_mtime_ns == st0.st_mtime_ns:
                os.utime(jp, ns=(st0.st_atime_ns, st0.st_mtime_ns + 1000000000))
        return {"ok": True, "rc": 0, "data": {"ok": True, "retried": targets, "all_failed": all_failed}}

    def _op_queue_reorder(self, p: dict) -> dict:
        root, jobs, project = p["root"], p["jobs"], p.get("project", "")
        names = list(p.get("names") or [])
        before = p.get("before")
        want = set(names)
        jp = _safe_join(root, jobs)
        if not jp or not os.path.isfile(jp):
            return {"ok": False, "rc": 2, "data": {"ok": False, "code": 404, "error": "清单文件不存在：%s" % (jp or jobs)}}
        with self._file_lock(jp + ".lock"):
            with open(jp, "r", encoding="utf-8", errors="replace") as fh:
                txt = fh.read()
            st_dir = self._env_var(root, jobs, "QUEUE_STATE", "results/_queue")
            cur, done, failed = _read_queue_state(st_dir)
            busy = [n for n in names if n in cur]
            if busy:
                return {"ok": False, "rc": 2, "data": {"ok": False, "code": 409, "error": "任务正在运行中，禁止重排：%s" % "、".join(busy)}}
            ended = [n for n in names if n in done or n in failed]
            if ended:
                return {"ok": False, "rc": 2, "data": {"ok": False, "code": 409, "error": "任务已结束（.done/.failed），不能重排：%s" % "、".join(ended)}}
            parsed = _parse_queue_lines(txt)
            first_row = {}
            for idx, nm, cmd, raw in parsed:
                first_row.setdefault(nm, (idx, cmd, raw))
            missing = [n for n in names if n not in first_row]
            if missing:
                return {"ok": False, "rc": 2, "data": {"ok": False, "code": 404, "error": "清单中找不到任务：%s" % "、".join(missing)}}
            if before:
                if before in want:
                    return {"ok": False, "rc": 2, "data": {"ok": False, "code": 400, "error": "插前目标 %s 不能与被重排任务同名" % before}}
                if before not in first_row:
                    return {"ok": False, "rc": 2, "data": {"ok": False, "code": 404, "error": "找不到插前目标任务：%s" % before}}
                if before in cur or before in done or before in failed:
                    return {"ok": False, "rc": 2, "data": {"ok": False, "code": 409, "error": "任务 %s 已在运行或已结束，不能插在它前面" % before}}
                # 与 queuectl._REMOTE_REORDER 同口径：复用唯一 list_dep_marks + merge_dep_state 拦截未完成依赖插前
                d_done, d_failed, d_pending = _collect_disk_deps(
                    project, root, jobs, parsed, cur, done, failed, p.get("peer_queues"), worker_home=self.worker_home,
                )
                dep_idx = _merge_dep_state(
                    p.get("board_done"), p.get("board_failed"), p.get("board_pending"),
                    d_done, d_failed, d_pending, worker_home=self.worker_home,
                )
                dep_blocked = []
                for n in names:
                    for dp, dn, anyok in _dep_keys_full(first_row[n][1], project):
                        st = dep_idx.get((dp, dn))
                        satisfied = (st == "done") or (anyok and st == "failed")
                        if not satisfied:
                            dep_blocked.append(n)
                            break
                if dep_blocked:
                    return {
                        "ok": False, "rc": 2,
                        "data": {
                            "ok": False, "code": 400,
                            "error": "被重排任务 %s 带有未完成的 after=/afterany= 依赖，禁止使用 --before 插到 %s 前面（防止逆序阻塞或成环）" % ("、".join(dep_blocked), before),
                        },
                    }
            drop_idx = {idx for idx, nm, _, _ in parsed if nm in want}
            moved_lines = [first_row[n][2] for n in names]
            raw_lines = txt.splitlines()
            if before:
                out_lines: List[str] = []
                inserted = False
                for i, l in enumerate(raw_lines):
                    if i in drop_idx:
                        continue
                    if not inserted and i == first_row[before][0]:
                        out_lines.extend(moved_lines)
                        inserted = True
                    out_lines.append(l)
                if not inserted:
                    out_lines.extend(moved_lines)
            else:
                out_lines = [l for i, l in enumerate(raw_lines) if i not in drop_idx] + moved_lines
            new_txt = "\n".join(out_lines) + ("\n" if out_lines else "")
            cyc = _check_cycle(new_txt, project, done, failed, cur, worker_home=self.worker_home)
            if cyc:
                return {"ok": False, "rc": 2, "data": {"ok": False, "code": 400, "error": "重排后依赖成环，已拒绝落盘：%s" % cyc}}
            changed = new_txt != txt
            if changed:
                _write_atomic(jp, new_txt)
        return {"ok": True, "rc": 0, "data": {"ok": True, "changed": changed, "total": len(_parse_queue_lines(new_txt))}}

    def _op_queue_extract(self, p: dict) -> dict:
        root, jobs, names = p["root"], p["jobs"], p.get("names") or []
        if p.get("cut"):
            # 锁内剪行只用于算力池共享清单（#581），池里不能有出站 Agent 主机：不认的参数不静默当只读预检
            return {"ok": False, "rc": 2, "data": {"ok": False, "code": 400, "error": "Agent 主机上没有算力池共享清单，不支持剪行"}}
        jp = _safe_join(root, jobs)
        if not jp or not os.path.isfile(jp):
            return {"ok": False, "rc": 2, "data": {"ok": False, "code": 404, "error": "源清单文件不存在：%s" % (jp or jobs)}}
        with self._file_lock(jp + ".lock"):
            with open(jp, "r", encoding="utf-8", errors="replace") as fh:
                txt = fh.read()
            st_dir = self._env_var(root, jobs, "QUEUE_STATE", "results/_queue")
            cur, done, failed = _read_queue_state(st_dir)
            busy = [n for n in names if n in cur]
            if busy:
                return {"ok": False, "rc": 2, "data": {"ok": False, "code": 409, "error": "源任务正在运行中，禁止挪行：%s" % "、".join(busy)}}
            ended = [n for n in names if n in done or n in failed]
            if ended:
                return {"ok": False, "rc": 2, "data": {"ok": False, "code": 409, "error": "源任务已结束（.done/.failed），不能挪行：%s" % "、".join(ended)}}
            parsed = _parse_queue_lines(txt)
            by_name = {}
            for _, nm, _, raw in parsed:
                by_name.setdefault(nm, raw.strip())
            missing = [n for n in names if n not in by_name]
            if missing:
                return {"ok": False, "rc": 2, "data": {"ok": False, "code": 404, "error": "源清单中找不到任务：%s" % "、".join(missing)}}
            lines = [by_name[n] for n in names]
            d_done, d_failed, d_pending = _collect_disk_deps(
                p.get("project") or "", root, jobs, parsed, cur, done, failed,
                p.get("peer_queues"), worker_home=self.worker_home,
            )
        return {
            "ok": True, "rc": 0,
            "data": {
                "ok": True, "lines": lines, "done": sorted(done), "failed": sorted(failed),
                "disk_done": [list(x) for x in d_done],
                "disk_failed": [list(x) for x in d_failed],
                "disk_pending": [list(x) for x in d_pending],
            },
        }

    def _op_queue_par(self, p: dict) -> dict:
        root, jobs, project, par = p["root"], p["jobs"], p["project"], int(p["par"])
        jp = _safe_join(root, jobs)
        if not jp or not os.path.isfile(jp):
            return {"ok": False, "rc": 2, "data": {"ok": False, "code": 404, "error": "清单文件不存在：%s" % (jp or jobs)}}
        with self._file_lock(jp + ".lock"):
            with open(jp, "r", encoding="utf-8", errors="replace") as fh:
                txt = fh.read()
            m = PAR_RE.search(txt or "")
            old_par = max(1, int(m.group(1))) if m else 1
            raw_lines = (txt or "").splitlines()
            replaced = False
            for i, line in enumerate(raw_lines):
                if PAR_RE.match(line):
                    raw_lines[i] = PAR_ASSIGN_RE.sub("par=%d" % par, line, count=1)
                    replaced = True
                    break
            if not replaced:
                raw_lines.insert(0, "# labmon: par=%d" % par)
            new_txt = "\n".join(raw_lines) + "\n"
            st_dir = self._env_var(root, jobs, "QUEUE_STATE", "results/_queue")
            cur, done, failed = _read_queue_state(st_dir)
            cyc = _check_cycle(new_txt, project, done, failed, cur, worker_home=self.worker_home)
            if cyc:
                return {"ok": False, "rc": 2, "data": {"ok": False, "code": 400, "error": "调整并行数后依赖成环或窗口死锁，已拒绝落盘：%s" % cyc}}
            _write_atomic(jp, new_txt)
        return {"ok": True, "rc": 0, "data": {"ok": True, "old_par": old_par, "par": par}}

    def _op_queue_read_env(self, p: dict) -> dict:
        root, jobs = p["root"], p["jobs"]
        env_rel = re.sub(r"\.txt$", ".env", jobs)
        ep = _safe_join(root, env_rel)
        if not ep or not os.path.isfile(ep):
            return {"ok": True, "rc": 0, "data": {"ok": True, "exists": False, "text": ""}}
        with open(ep, "r", encoding="utf-8", errors="replace") as fh:
            txt = fh.read()
        return {"ok": True, "rc": 0, "data": {"ok": True, "exists": True, "text": txt}}

    def _op_queue_new(self, p: dict) -> dict:
        root, jobs = p["root"], p["jobs"]
        jobs_text, env_text = p.get("jobs_text", ""), p.get("env_text", "")
        data_root = p.get("data_root")
        user_root_prefix = p.get("user_root_prefix")
        user_fence = p.get("user_fence")
        user_fence_child = bool(p.get("user_fence_child"))
        ext_runs = p.get("external_runs")
        if not os.path.isdir(root):
            return {"ok": False, "rc": 2, "data": {"ok": False, "code": 404, "error": "清单目录不存在：%s（请先确认项目目录已初始化）" % root}}
        real_root = os.path.realpath(os.path.expanduser(root))
        if not os.path.isfile(os.path.join(self.worker_home, "worker", "pure.py")):
            self.ensure_bundle()
        bad_root = _sensitive_root_reason(real_root, worker_home=self.worker_home)
        if bad_root:
            return {"ok": False, "rc": 2, "data": {"ok": False, "code": 400, "error": bad_root}}
        if isinstance(user_fence, str) and user_fence.strip():
            if not _user_fence_inside(root, user_fence, require_child=user_fence_child, worker_home=self.worker_home):
                rf = os.path.realpath(_expand(user_fence.strip()))
                return {"ok": False, "rc": 2, "data": {"ok": False, "code": 403, "error": "清单目录真实路径越出你的受控用户目录 %s（请检查是否存在指向他人目录的符号链接）" % rf}}
        if data_root and not _safe_inside_projects(data_root, root, user_root_prefix=user_root_prefix, worker_home=self.worker_home):
            dr_disp = _expand(data_root).rstrip("/\\")
            return {"ok": False, "rc": 2, "data": {"ok": False, "code": 400, "error": "独立主机须在 %s/projects/<项目>/（公共独立机普通用户在 %s/users/<账号>/projects/<项目>/）下创建清单，避免污染原代码仓库（如确需原地运行，可开启 allow_outside_root）" % (dr_disp, dr_disp)}}
        final_state, final_logs = None, None
        if isinstance(ext_runs, dict) and ext_runs.get("data_root"):
            if _safe_inside_projects(ext_runs["data_root"], root, user_root_prefix=user_root_prefix, worker_home=self.worker_home):
                env_text = ext_runs.get("fallback_env_text", env_text)
                final_state = ext_runs.get("fallback_state")
                final_logs = ext_runs.get("fallback_logs")
            else:
                dr_exp = _expand(ext_runs["data_root"])
                run_base = os.path.join(dr_exp, "runs", ext_runs["project"], ext_runs["slug"])
                try:
                    env_text, final_state, final_logs = _rewrite_queue_env(
                        env_text,
                        os.path.join(run_base, "state"),
                        os.path.join(run_base, "logs"),
                        worker_home=self.worker_home,
                    )
                except RuntimeError as e:
                    return {"ok": False, "rc": 2, "data": {"ok": False, "code": 400, "error": str(e)}}
        jp = _safe_join(root, jobs)
        ep = _safe_join(root, re.sub(r"\.txt$", ".env", jobs))
        if not jp or not ep:
            return {"ok": False, "rc": 2, "data": {"ok": False, "code": 400, "error": "清单路径非法"}}
        parent = os.path.dirname(jp)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with self._file_lock(jp + ".lock"):
            if os.path.exists(jp):
                return {"ok": False, "rc": 2, "data": {"ok": False, "code": 409, "error": "清单文件已存在，禁止覆盖：%s" % jp}}
            if os.path.exists(ep):
                return {"ok": False, "rc": 2, "data": {"ok": False, "code": 409, "error": "配套 .env 文件已存在，禁止覆盖：%s" % ep}}
            _write_atomic(ep, env_text)
            _write_atomic(jp, jobs_text)
        data: Dict[str, Any] = {"ok": True, "jobs_path": jp, "env_path": ep}
        if final_state:
            data["queue_state"] = final_state
        if final_logs:
            data["queue_logs"] = final_logs
        return {"ok": True, "rc": 0, "data": data}

    def _op_queue_rollback_new(self, p: dict) -> dict:
        root, jobs = p["root"], p["jobs"]
        for rel in (jobs, re.sub(r"\.txt$", ".env", jobs)):
            target = _safe_join(root, rel)
            if target and os.path.isfile(target):
                try:
                    os.unlink(target)
                except OSError:
                    pass
        return {"ok": True, "rc": 0, "data": {"ok": True}}

    def _op_queue_kill(self, p: dict) -> dict:
        wh = _expand(p.get("worker_home") or self.worker_home)
        req = p.get("req") if isinstance(p.get("req"), dict) else {}
        hdir = os.path.join(wh, "hosts", self.host_id)
        os.makedirs(hdir, exist_ok=True)
        kp = os.path.join(hdir, "kills.json")
        with self._file_lock(kp + ".lock"):
            cur = []
            if os.path.exists(kp):
                try:
                    with open(kp, "r", encoding="utf-8") as fh:
                        raw = json.loads(fh.read() or "[]")
                    if isinstance(raw, list):
                        cur = raw
                except (OSError, ValueError):
                    cur = []
            key = (req.get("project"), req.get("name"), req.get("pid"))
            dup = any(isinstance(x, dict) and (x.get("project"), x.get("name"), x.get("pid")) == key for x in cur)
            if not dup:
                cur.append(req)
                _write_atomic(kp, json.dumps(cur, ensure_ascii=False))
        return {"ok": True, "rc": 0, "data": {"ok": True, "dedup": dup, "path": kp}}

    def _op_job_log(self, p: dict) -> dict:
        root, jobs, job = p.get("root", ""), p.get("jobs", ""), str(p.get("job") or "").strip()
        if not job or job in (".", "..") or NAME_RE.search(job):
            return {"ok": False, "rc": 2, "data": {"ok": False, "code": 400, "error": "任务名非法"}}
        lines_n = max(1, min(int(p.get("lines") or 200), 1000))
        max_bytes = max(1024, min(int(p.get("max_bytes") or JOB_LOG_MAX_BYTES), JOB_LOG_MAX_BYTES))
        root_real = os.path.realpath(os.path.expanduser(root))
        jp = _safe_join(root_real, jobs)
        if not jp or not os.path.isfile(jp):
            return {"ok": False, "rc": 2, "data": {"ok": False, "code": 404, "error": "清单文件不存在：%s" % jobs}}
        # 强制核对 job 属于目标清单正文或该清单专属 QUEUE_STATE，防止同 root 共用 QUEUE_LOGS 时跨项目越权读日志
        allowed_jobs = set()
        try:
            with open(jp, "r", encoding="utf-8", errors="replace") as jfh:
                for _, nm, _, _ in _parse_queue_lines(jfh.read()):
                    allowed_jobs.add(nm)
        except OSError:
            pass
        eff_dr = p.get("data_root") or self.data_root
        ext_run_real = None
        ext_run_rel = p.get("ext_run_rel")
        if eff_dr and ext_run_rel:
            rel_parts = [x for x in str(ext_run_rel).replace("\\", "/").split("/") if x and x != "."]
            if rel_parts and ".." not in rel_parts and rel_parts[0] == "runs" and len(rel_parts) >= 3:
                runs_base = os.path.realpath(os.path.join(_expand(eff_dr), "runs"))
                cand_run = os.path.realpath(os.path.join(_expand(eff_dr), *rel_parts))
                try:
                    if cand_run != runs_base and os.path.commonpath((runs_base, cand_run)) == runs_base:
                        ext_run_real = cand_run
                except ValueError:
                    pass

        def _dir_allowed(d: str) -> bool:
            try:
                if os.path.commonpath((root_real, d)) == root_real:
                    return True
            except ValueError:
                pass
            if ext_run_real:
                try:
                    if d != ext_run_real and os.path.commonpath((ext_run_real, d)) == ext_run_real:
                        return True
                except ValueError:
                    pass
            return False

        st_dir = os.path.realpath(self._env_var(root_real, jobs, "QUEUE_STATE", "results/_queue"))
        if _dir_allowed(st_dir):
            cur_j, done_j, fail_j = _read_queue_state(st_dir)
            allowed_jobs |= cur_j | done_j | fail_j
        if job not in allowed_jobs:
            return {"ok": False, "rc": 2, "data": {"ok": False, "code": 403, "error": "任务 %s 不属于清单 %s，拒绝读取日志" % (job, jobs)}}
        logs_dir = os.path.realpath(self._env_var(root_real, jobs, "QUEUE_LOGS", "results/_logs"))
        if not _dir_allowed(logs_dir):
            return {"ok": False, "rc": 2, "data": {"ok": False, "code": 403, "error": "QUEUE_LOGS 越出队列目录边界"}}
        lf = os.path.realpath(os.path.join(logs_dir, job + ".log"))
        try:
            if os.path.commonpath((logs_dir, lf)) != logs_dir:
                return {"ok": False, "rc": 2, "data": {"ok": False, "code": 403, "error": "日志文件路径越界"}}
        except ValueError:
            return {"ok": False, "rc": 2, "data": {"ok": False, "code": 403, "error": "日志文件路径越界"}}
        if not os.path.isfile(lf):
            return {"ok": False, "rc": 2, "data": {"ok": False, "code": 404, "error": "任务日志不存在：%s.log" % job}}
        with open(lf, "rb") as fh:
            fh.seek(0, 2)
            sz = fh.tell()
            fh.seek(max(0, sz - max_bytes))
            raw = fh.read().decode("utf-8", "replace")
        if sz > max_bytes and "\n" in raw:
            raw = raw.split("\n", 1)[1]
        ls = raw.splitlines()[-lines_n:]
        return {"ok": True, "rc": 0, "data": {"ok": True, "path": lf, "size": sz, "truncated": sz > max_bytes, "lines": ls}}

    # ---------------- 主循环：双线程协作 + 退避重连 + 休眠唤醒检测 ----------------
    def _poll_loop(self) -> None:
        backoff = 2.0
        last_wall = time.time()
        while not self._stop.is_set():
            now_wall = time.time()
            if now_wall - last_wall > 60.0:
                backoff = 2.0   # 检测到系统休眠唤醒，立即重置退避快速恢复
            last_wall = now_wall
            try:
                poll_sig = self._poll_seen_put_sig or self._put_sig
                qs = urllib.parse.urlencode({"timeout": self.poll_timeout, "put_sig": poll_sig})
                code, resp = self.http.request("GET", "/api/agent/poll?" + qs, timeout=self.poll_timeout + 10)
                if code == 200 and isinstance(resp, dict):
                    backoff = 2.0
                    cmds = resp.get("commands") or []
                    for cmd in cmds:
                        self._handle_and_ack(cmd)
                    if resp.get("has_put"):
                        srv_sig = str(resp.get("put_sig") or "")
                        if srv_sig and srv_sig != self._poll_seen_put_sig:
                            # 单独记录长轮询已获知的配置签名，防止同步落盘前长轮询退化为高频紧密循环；
                            # 真正落盘确认仍由 sync_once() 使用 self._put_sig 完成
                            self._poll_seen_put_sig = srv_sig
                        elif not srv_sig:
                            self._stop.wait(1.0)
                        self._wake_sync.set()
                    continue
                if code == 401:
                    _log("长轮询认证失败（401）：令牌可能已被轮换或吊销，60 秒后重试")
                    self._stop.wait(60.0)
                    continue
                if code == 409 and isinstance(resp, dict) and resp.get("standby"):
                    self._stop.wait(5.0)
                    continue
                _log("长轮询返回 HTTP %s，%.1f 秒后重试" % (code, backoff))
            except Exception as e:  # noqa: BLE001
                _log("长轮询网络异常：%s，%.1f 秒后重试" % (e, backoff))
            jitter = random.uniform(0.0, min(2.0, backoff * 0.25))
            self._stop.wait(backoff + jitter)
            backoff = min(30.0, backoff * 2.0)

    def run_forever(self) -> int:
        """启动 Sync + Poll 双线程常驻运行，直到收到 SIGTERM/SIGINT。"""
        _log("启动出站 Agent：host=%s，url=%s，data_root=%s" % (self.host_id, self.http.current_url(), self.data_root))
        t_poll = threading.Thread(target=self._poll_loop, name="agent-poll", daemon=True)
        t_poll.start()
        backoff = 2.0
        last_wall = time.time()
        while not self._stop.is_set():
            now_wall = time.time()
            if now_wall - last_wall > 60.0:
                backoff = 2.0
            last_wall = now_wall
            ok = False
            code = 0
            try:
                ok, code = self.sync_once()
            except Exception as e:  # noqa: BLE001
                _log("同步异常：%s，%.1f 秒后重试" % (e, backoff))
            if ok:
                backoff = 2.0
                self._wake_sync.wait(self.interval)
                self._wake_sync.clear()
            else:
                if code == 401:
                    _log("同步认证失败（401）：令牌无效或已吊销，60 秒后重试")
                    self._wake_sync.wait(60.0)
                    self._wake_sync.clear()
                else:
                    jitter = random.uniform(0.0, min(2.0, backoff * 0.25))
                    self._wake_sync.wait(backoff + jitter)
                    self._wake_sync.clear()
                    backoff = min(30.0, backoff * 2.0)
        return 0

    def stop(self) -> None:
        self._stop.set()
        self._wake_sync.set()


# ---------------- 常驻安装/卸载（macOS launchd & Linux systemd --user） ----------------
def _token_file_path(host_id: str) -> str:
    return _expand(os.path.join("~/.config/labmon", "agent-%s.token" % host_id))


def _resolve_token(explicit: Optional[str], token_file: Optional[str], host_id: str) -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    env_tok = (os.environ.get("LABMON_AGENT_TOKEN") or "").strip()
    if env_tok:
        return env_tok
    cand = _expand(token_file) if token_file else _token_file_path(host_id)
    if os.path.isfile(cand):
        with open(cand, "r", encoding="utf-8") as fh:
            val = fh.read().strip()
        if val:
            return val
    raise RuntimeError("未找到 Agent 令牌：请设置 LABMON_AGENT_TOKEN 或提供 --token-file")


def _ensure_linux_linger() -> Optional[str]:
    """Linux：确保当前账号已开启 systemd linger（无人登录也能开机自启，参考 service.linger_hint）；失败返回温和提示。"""
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or (str(os.getuid()) if hasattr(os, "getuid") else "")
    if not user:
        return "未能识别当前用户名：若需无人登录时开机自启，请执行 sudo loginctl enable-linger <用户名>"
    try:
        r = subprocess.run(["loginctl", "show-user", user, "--property=Linger"], capture_output=True, text=True, timeout=10, shell=False)
        if r.returncode == 0 and r.stdout.strip() == "Linger=yes":
            return None
        r2 = subprocess.run(["loginctl", "enable-linger", user], capture_output=True, text=True, timeout=10, shell=False)
        if r2.returncode == 0:
            return None
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "未能自动开启 linger（无人登录时开机可能不会自启）；如需开机常驻，请管理员运行：sudo loginctl enable-linger %s" % user


def _install_service(args: argparse.Namespace) -> int:
    hid = args.host.strip()
    tok = _resolve_token(args.token, args.token_file, hid)
    tf = _token_file_path(hid)
    _write_atomic(tf, tok + "\n", mode=0o600)
    script = os.path.abspath(__file__)
    py = sys.executable or "python3"
    argv = [py, script, "run", "--url", args.url, "--host", hid, "--token-file", tf,
            "--data-root", _expand(args.data_root), "--interval", str(args.interval)]
    if args.ca:
        argv.extend(["--ca", _expand(args.ca)])
    tls_sni = _validate_tls_server_name(getattr(args, "tls_server_name", None))
    if tls_sni:
        argv.extend(["--tls-server-name", tls_sni])
    log_dir = _expand("~/.local/state/labmon")
    os.makedirs(log_dir, exist_ok=True)
    log_file = os.path.join(log_dir, "agent-%s.log" % hid)

    if sys.platform == "darwin":
        label = "com.labmon.agent.%s" % hid
        plist = _expand(os.path.join("~/Library/LaunchAgents", label + ".plist"))
        os.makedirs(os.path.dirname(plist), exist_ok=True)
        obj = {
            "Label": label,
            "ProgramArguments": argv,
            "RunAtLoad": True,
            "KeepAlive": True,
            "StandardOutPath": log_file,
            "StandardErrorPath": log_file,
        }
        with open(plist, "wb") as fh:
            plistlib.dump(obj, fh)
        uid = os.getuid()
        subprocess.run(["launchctl", "bootout", "gui/%d/%s" % (uid, label)], capture_output=True, shell=False)
        r = subprocess.run(["launchctl", "bootstrap", "gui/%d" % uid, plist], capture_output=True, text=True, shell=False)
        if r.returncode != 0:
            _log("launchctl bootstrap 失败：%s" % (r.stderr or r.stdout).strip())
            return 1
        print("[labmon-agent] 已安装并启动 macOS LaunchAgent：%s（日志：%s）" % (label, log_file))
        return 0

    if sys.platform.startswith("linux"):
        unit_name = "labmon-agent-%s.service" % hid
        unit_dir = _expand("~/.config/systemd/user")
        os.makedirs(unit_dir, exist_ok=True)
        unit_path = os.path.join(unit_dir, unit_name)
        exec_s = " ".join('"%s"' % a.replace('"', '\\"') for a in argv)
        unit = (
            "[Unit]\nDescription=labmon outbound HTTPS agent (%s)\nAfter=network-online.target\n\n"
            "[Service]\nType=simple\nExecStart=%s\nRestart=always\nRestartSec=5\n\n"
            "[Install]\nWantedBy=default.target\n"
        ) % (hid, exec_s)
        _write_atomic(unit_path, unit)
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, shell=False)
        r_en = subprocess.run(["systemctl", "--user", "enable", unit_name], capture_output=True, text=True, shell=False)
        if r_en.returncode != 0:
            _log("systemctl --user enable 失败：%s" % (r_en.stderr or r_en.stdout).strip())
            return 1
        # 使用 restart 而非 enable --now，确保已运行的 Agent 在令牌轮换重装后立即重载新令牌与配置
        r = subprocess.run(["systemctl", "--user", "restart", unit_name], capture_output=True, text=True, shell=False)
        if r.returncode != 0:
            _log("systemctl --user restart 失败：%s" % (r.stderr or r.stdout).strip())
            return 1
        print("[labmon-agent] 已安装并重启 systemd 用户服务：%s" % unit_name)
        hint = _ensure_linux_linger()
        if hint:
            print("[labmon-agent] 提示：%s" % hint)
        return 0

    print("[labmon-agent] 当前平台（%s）请使用对应平台任务计划运行：%s" % (sys.platform, " ".join(argv)))
    return 0


def _uninstall_service(args: argparse.Namespace) -> int:
    hid = args.host.strip()
    if sys.platform == "darwin":
        label = "com.labmon.agent.%s" % hid
        plist = _expand(os.path.join("~/Library/LaunchAgents", label + ".plist"))
        subprocess.run(["launchctl", "bootout", "gui/%d/%s" % (os.getuid(), label)], capture_output=True, shell=False)
        if os.path.isfile(plist):
            os.unlink(plist)
        print("[labmon-agent] 已卸载 macOS LaunchAgent：%s" % label)
    elif sys.platform.startswith("linux"):
        unit_name = "labmon-agent-%s.service" % hid
        unit_path = _expand(os.path.join("~/.config/systemd/user", unit_name))
        subprocess.run(["systemctl", "--user", "disable", "--now", unit_name], capture_output=True, shell=False)
        if os.path.isfile(unit_path):
            os.unlink(unit_path)
        subprocess.run(["systemctl", "--user", "daemon-reload"], capture_output=True, shell=False)
        print("[labmon-agent] 已卸载 systemd 用户服务：%s" % unit_name)
    tf = _token_file_path(hid)
    if os.path.isfile(tf):
        os.unlink(tf)
        print("[labmon-agent] 已删除令牌文件：%s" % tf)
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="labmon_agent", description="labmon 出站 HTTPS Agent 客户端（免入站 SSH）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    for name, desc in (("run", "前台或守护模式运行 Agent"), ("install", "安装为本机常驻服务（macOS launchd / Linux systemd）")):
        p = sub.add_parser(name, help=desc)
        p.add_argument("--url", "--server", dest="url", required=True, help="看板根地址（多个地址用逗号分隔，主备自动切换）")
        p.add_argument("--host", required=True, help="在看板注册的 host_id")
        p.add_argument("--token", help="主机 Agent 令牌（推荐改用环境变量 LABMON_AGENT_TOKEN 或 --token-file）")
        p.add_argument("--token-file", help="存放主机 Agent 令牌的 600 权限文件")
        p.add_argument("--ca", help="自定义服务端 CA 证书 PEM 路径")
        p.add_argument(
            "--tls-server-name",
            default=os.environ.get("LABMON_TLS_SERVER_NAME") or None,
            help="HTTPS 握手与证书 SAN 校验使用的目标主机名或 IP（缺省读 LABMON_TLS_SERVER_NAME）",
        )
        p.add_argument("--data-root", default=os.environ.get("LABMON_DATA_ROOT") or DEFAULT_DATA_ROOT, help="独立主机工作根目录")
        p.add_argument("--worker-home", default=os.environ.get("LABMON_HOME") or None, help="worker 目录（缺省 <data-root>/labmon）")
        p.add_argument("--python", help="启动 worker 与探针使用的 Python 路径")
        p.add_argument("--interval", type=int, default=DEFAULT_INTERVAL, help="状态同步间隔秒数（缺省 15）")
        if name == "run":
            p.add_argument("--once", action="store_true", help="仅同步一次并退出（用于连通测试）")

    p_un = sub.add_parser("uninstall", help="卸载本机常驻 Agent 服务并清理令牌文件")
    p_un.add_argument("--host", required=True, help="host_id")

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    # 兼容 Windows 计划任务脚本（tools/win/install-worker-task.ps1）省略 run 子命令直接传 --host/--server 的写法
    if raw_argv and raw_argv[0] not in ("run", "install", "uninstall", "-h", "--help"):
        raw_argv = ["run"] + raw_argv
    args = ap.parse_args(raw_argv)
    if args.cmd == "install":
        return _install_service(args)
    if args.cmd == "uninstall":
        return _uninstall_service(args)

    tok = _resolve_token(args.token, args.token_file, args.host)
    # 解析令牌后立即从本进程环境抹除，确保后续任何 worker/探针/实验子进程都不可能继承凭据
    os.environ.pop("LABMON_AGENT_TOKEN", None)
    tok_file = args.token_file or (_token_file_path(args.host) if os.path.isfile(_token_file_path(args.host)) else None)
    urls = [u.strip() for u in args.url.split(",") if u.strip()]
    agent = LabmonAgent(
        urls, args.host, tok,
        ca_path=args.ca,
        data_root=args.data_root,
        worker_home=args.worker_home,
        python_bin=args.python,
        interval=args.interval,
        token_file=tok_file,
        tls_server_name=args.tls_server_name,
    )
    if args.once:
        ok, code = agent.sync_once()
        return 0 if ok else (2 if code == 401 else 1)

    def _on_sig(_signum, _frame):
        agent.stop()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(sig, _on_sig)
        except (ValueError, OSError):
            pass
    return agent.run_forever()


if __name__ == "__main__":
    raise SystemExit(main())

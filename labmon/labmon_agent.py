#!/usr/bin/env python3
"""labmon 出站 HTTPS Agent 客户端（Python 3.8+ 标准库，零第三方依赖，#402）。

免入站 SSH 接入常驻主机（个人电脑 macOS/Linux/Windows 与实验室固定服务器）：
- 主动出站连看板（直连不走代理，支持自定义 CA 与多看板地址主备切换）；
- 携带绑定单台 host_id 的受限主机令牌（lma_...），明文绝不打印或写日志；
- 仅执行硬编码白名单结构化控制动作（shell=False），绝不开放任意远程 shell；
- 自动拉取 main 上已提交的 worker_bundle 与 probe.py 热更新，休眠/断网指数退避重连；
- 内置 macOS launchd、Linux systemd --user 与原生 Windows Task Scheduler 无弹窗常驻安装/卸载命令。

用法：
    export LABMON_AGENT_TOKEN='lma_...'
    python3 labmon_agent.py run --url https://board.example.com --host mac-dev
    python3 labmon_agent.py install --url https://board.example.com --host mac-dev
    python3 labmon_agent.py uninstall --host mac-dev
"""
from __future__ import annotations

import argparse
import base64
import csv
import gzip
import http.client
import io
import json
import locale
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
from typing import Any, Callable, Dict, List, Optional, Tuple
from xml.sax.saxutils import escape as _xml_escape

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
SYNC_GZIP_THRESHOLD = 64 * 1024    # 请求体超过 64 KiB 时自动启用 gzip 压缩传输
SYNC_MIN_BATCH_BYTES = 16 * 1024   # 增量 JSONL 最小批次字节预算（16 KiB）
PUT_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")

ONLINE_MARK = "LABMON_ONLINE"
DEFAULT_EPHEMERAL_TTL = 180
DEFAULT_HANDOVER_GRACE = 600.0
DEFAULT_STOP_GRACE = 15.0
MAX_RUN_S = 24 * 3600

# 队列编辑与受限日志操作统一委托唯一实现 worker/ops.py（#690 U6 / #725）
_QUEUE_OPS = frozenset({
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
})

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


_LOG_LOCK = threading.Lock()
_LOG_FILE: Optional[str] = None
_LOG_MAX_BYTES: int = 5 * 1024 * 1024  # 单份日志默认 5 MiB 上限，超限轮转保留 1 份 .1 备份


def _configure_log_file(path: Optional[str], max_bytes: int = 5 * 1024 * 1024) -> Optional[str]:
    """配置可选日志落盘文件（解决 Windows pythonw.exe 无窗启动 sys.stderr is None 丢日志问题）。"""
    global _LOG_FILE, _LOG_MAX_BYTES
    with _LOG_LOCK:
        if path and str(path).strip():
            norm = _expand(str(path).strip())
            parent = os.path.dirname(norm)
            if parent:
                os.makedirs(parent, exist_ok=True)
            _LOG_FILE = norm
            _LOG_MAX_BYTES = max(1024, int(max_bytes))
            return _LOG_FILE
        _LOG_FILE = None
        _LOG_MAX_BYTES = max(1024, int(max_bytes))
        return None


def _write_log_file(line: str) -> None:
    with _LOG_LOCK:
        path = _LOG_FILE
        limit = _LOG_MAX_BYTES
        if not path:
            return
        try:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            need = len(line.encode("utf-8"))
            if os.path.isfile(path) and (os.path.getsize(path) + need > limit):
                bak = path + ".1"
                try:
                    os.replace(path, bak)
                except OSError:
                    # Windows 并发读取旧日志时无法重命名，回退截断写入避免撑爆磁盘或中断 Agent
                    with open(path, "w", encoding="utf-8") as fh:
                        fh.write(line)
                    return
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(line)
        except OSError:
            pass


def _log(msg: str) -> None:
    ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime())
    line = "[labmon-agent %s] %s\n" % (ts, msg)
    err = sys.stderr
    if err is not None:
        try:
            err.write(line)
            err.flush()
        except OSError:
            pass
    if _LOG_FILE:
        _write_log_file(line)


def _prefer_console_python(exe: str) -> str:
    """Windows 下当 Agent 自身由 pythonw.exe 无窗承载时，为子进程 worker/probe 优先选用同目录 python.exe
    （子进程一律附带 CREATE_NO_WINDOW 不弹黑框，且保证标准管道与控制台信号完整）。"""
    if (os.name == "nt" or sys.platform == "win32") and exe:
        base = os.path.basename(exe).lower()
        if base == "pythonw.exe":
            cand = os.path.join(os.path.dirname(exe), "python.exe")
            if os.path.isfile(cand):
                return cand
    return exe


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
    """优先复用唯一共享模块 worker/pure.py（已部署到 worker_home、包内导入或与本文件同目录）；若旧包缺 require 属性则顺延下一候选。"""
    import importlib.util
    if __package__:
        try:
            from .worker import pure as _pkg_pure  # type: ignore[import-not-found]
            if not require or hasattr(_pkg_pure, require):
                return _pkg_pure
        except Exception:  # noqa: BLE001
            pass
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


_OPS_MOD_CACHE: Dict[str, Any] = {}


def _load_worker_ops(worker_home: Optional[str] = None):
    """加载唯一远端队列操作模块 worker/ops.py（同时绑定同目录 worker/pure.py 与 worker/osutil.py，#690 U6 / #725）。"""
    import importlib.util
    import types
    cands = []
    if worker_home:
        cands.append(os.path.join(worker_home, "worker"))
    cands.append(os.path.join(os.path.dirname(os.path.abspath(__file__)), "worker"))
    for wdir in cands:
        pp = os.path.join(wdir, "pure.py")
        op_os = os.path.join(wdir, "osutil.py")
        op_q = os.path.join(wdir, "ops.py")
        if not (os.path.isfile(pp) and os.path.isfile(op_os) and os.path.isfile(op_q)):
            continue
        try:
            st_p, st_o, st_q = os.stat(pp), os.stat(op_os), os.stat(op_q)
            key = "%s:%d:%d:%d:%d:%d:%d" % (
                wdir,
                st_p.st_mtime_ns, st_p.st_size,
                st_o.st_mtime_ns, st_o.st_size,
                st_q.st_mtime_ns, st_q.st_size,
            )
            cached = _OPS_MOD_CACHE.get(key)
            if cached is not None:
                return cached
            pkg_name = "_labmon_agent_worker"
            pkg = types.ModuleType(pkg_name)
            pkg.__path__ = [wdir]
            sys.modules[pkg_name] = pkg
            for nm, fp in (("pure", pp), ("osutil", op_os), ("ops", op_q)):
                sp = importlib.util.spec_from_file_location(pkg_name + "." + nm, fp)
                if not (sp and sp.loader):
                    raise RuntimeError("无法创建模块加载器：%s" % fp)
                mod = importlib.util.module_from_spec(sp)
                sys.modules[pkg_name + "." + nm] = mod
                sp.loader.exec_module(mod)
                setattr(pkg, nm, mod)
            m_ops = sys.modules[pkg_name + ".ops"]
            _OPS_MOD_CACHE.clear()
            _OPS_MOD_CACHE[key] = m_ops
            return m_ops
        except Exception:  # noqa: BLE001
            continue
    return None


# ---------------- HTTP 客户端（直连不走代理，支持自定义 CA、TLS server_hostname 与多地址切换） ----------------
TLS_SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9._:\[\]-]{1,253}$")
_ROTATE_HTTP_CODES = (404, 502, 503, 504)  # 多入口下表示网关/路由不可用的 HTTP 状态码，允许轮转其余入口（#863）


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

    def set_token(self, token: str) -> None:
        with self._lock:
            self._token = str(token).strip()

    def last_base(self) -> Optional[str]:
        """本线程最近一次拿到 HTTP 响应（含错误码）的入口；另一线程轮转入口不影响它。"""
        return getattr(self._tl, "base", None)

    def _rotate(self, failed_base: Optional[str] = None) -> None:
        """轮转至下一个入口；传入 failed_base 时仅当当前指针仍指向该失败入口才推进（避免 Sync/Poll 并发把指针拨回坏入口，#863）。"""
        with self._lock:
            if len(self.urls) > 1:
                if failed_base is None or self.urls[self._idx % len(self.urls)] == failed_base:
                    self._idx = (self._idx + 1) % len(self.urls)

    def request(self, method: str, path: str, body: Optional[dict] = None, timeout: float = 30.0,
                base_url: Optional[str] = None) -> Tuple[int, dict]:
        """发送 JSON 请求；sync/ack 大载荷超过 SYNC_GZIP_THRESHOLD 时自动 gzip（遇旧服务端 400/415 自动禁用 gzip 并明文重试一次）；
        遇 409 standby、网关/路由不可用类状态码（404/502/503/504）或网络错误且有多地址时自动轮转（#863）；遇 401 尝试从 token_file 热重载一次。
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
                can_rotate = (
                    not base_url
                    and len(self.urls) > 1
                    and (
                        e.code in _ROTATE_HTTP_CODES
                        or (e.code == 409 and j.get("standby"))
                    )
                )
                if can_rotate:
                    self._rotate(base)
                    if tried < n_urls:
                        continue
                return e.code, j
            except (urllib.error.URLError, OSError, ValueError) as e:
                last_err = e
                if not base_url and len(self.urls) > 1:
                    self._rotate(base)
                    if tried < n_urls:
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
        self.python_bin = python_bin or _prefer_console_python(sys.executable or "python3")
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
        self._last_sync_has_more: bool = False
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
        self._log_phase_cache: Dict[str, Dict[str, Any]] = {}
        self._auto_update_bundle: bool = True

    def _extra_sync_fields(self, *, status: Optional[dict] = None, probe: Optional[dict] = None) -> Dict[str, Any]:
        """子类扩展同步载荷（如临时 Agent 的 ephemeral_meta）；常驻 Agent 返回空字典。"""
        return {}

    def _on_sync_response(self, resp: dict) -> None:
        """子类处理 sync 响应扩展字段（如远程停止 action='stop'）。"""
        return None

    def _on_poll_response(self, resp: dict) -> bool:
        """子类处理 poll 响应扩展字段（如秒级远程停止 action='stop'）；返回 True 表示终止长轮询。"""
        return False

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
        """构造供 worker、探针与系统子进程继承的干净环境，绝不透传 Agent 主机令牌或用户项目令牌。"""
        env = dict(os.environ)
        env.pop("LABMON_AGENT_TOKEN", None)
        env.pop("LABMON_TOKEN", None)
        return env

    _ENV_PATH_KEYS = ("LABMON_DATA_ROOT", "LABMON_LOCAL", "LABMON_USER_ROOT_PREFIX", "LABMON_USER_FENCE", "KA_BIN")

    def _apply_env_overlay(self, env: Dict[str, str], src: Optional[Dict[str, str]]) -> None:
        if not isinstance(src, dict):
            return
        for k, v in src.items():
            if k in ("LABMON_AGENT_TOKEN", "LABMON_TOKEN", "LABMON_HOME"):
                continue
            if isinstance(k, str) and isinstance(v, str) and (k.startswith("LABMON_") or k == "KA_BIN"):
                env[k] = _expand(v) if k in self._ENV_PATH_KEYS else v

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
        # 服务端 _host_cfg_payload 经唯一实现 caps.host_env 下发 worker_env（#714）；
        # 首次 sync 尚未到达前仅以本机 data_root 与 LABMON_STANDALONE=1 兜底，随后按 extra_env 覆盖
        if isinstance(hc.get("worker_env"), dict):
            self._apply_env_overlay(env, hc["worker_env"])
        else:
            if hc.get("data_root"):
                env["LABMON_DATA_ROOT"] = _expand(hc["data_root"])
            if hc.get("standalone", True):
                env["LABMON_STANDALONE"] = "1"
        env.setdefault("LABMON_DATA_ROOT", self.data_root)
        self._apply_env_overlay(env, extra_env)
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
                    reg_at = d.get("added_t")
                    added_t = int(reg_at) if isinstance(reg_at, (int, float)) and not isinstance(reg_at, bool) else int(st.st_mtime)
                    out.append({
                        "root": d.get("root"), "jobs": d.get("jobs"), "project": d.get("project"),
                        "stop": d.get("stop"), "gpus": d.get("gpus"), "pool": d.get("pool"),
                        "added": d.get("added"), "added_t": added_t,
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
            self._enrich_probe_phases(out)
        return out if isinstance(out, dict) else None

    def _read_cached_log_phase(self, wp: Any, path: str) -> Optional[str]:
        """按文件签名缓存并增量解析任务日志 PHASE（避免每 15s 重复回扫未变日志，#786）。"""
        if hasattr(wp, "read_log_phase_cached"):
            ph, entry = wp.read_log_phase_cached(path, self._log_phase_cache.get(path))
            if entry is None:
                self._log_phase_cache.pop(path, None)
            else:
                if len(self._log_phase_cache) >= 128 and path not in self._log_phase_cache:
                    self._log_phase_cache.clear()
                self._log_phase_cache[path] = entry
            return ph
        return wp.read_log_phase(path) if hasattr(wp, "read_log_phase") else None

    def _enrich_probe_phases(self, probe: dict) -> None:
        """复用 worker/pure.py 的唯一 PHASE 日志解析函数（带文件签名缓存与增量追读），为 probe 里各在跑任务补齐 phase 字段（#786）。"""
        qs = probe.get("queues")
        if not isinstance(qs, dict):
            return
        wp = _load_worker_pure(self.worker_home, require="read_log_phase")
        if wp is None:
            return
        for qv in qs.values():
            if not isinstance(qv, dict):
                continue
            logs_dir = qv.get("logs_dir")
            if not isinstance(logs_dir, str) or not logs_dir:
                continue
            for cur in qv.get("current") or ():
                if not isinstance(cur, dict) or not cur.get("alive"):
                    continue
                name = cur.get("name")
                if not isinstance(name, str) or not name:
                    continue
                ph = self._read_cached_log_phase(wp, os.path.join(logs_dir, name + ".log"))
                if ph:
                    cur["phase"] = ph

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
        extra = self._extra_sync_fields(status=status, probe=probe)
        if extra:
            base_body.update(extra)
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
                if (
                    code == 0
                    or code in _ROTATE_HTTP_CODES
                    or (code == 409 and resp.get("standby"))
                ):
                    self.http._rotate(self._ack_url)   # 那个入口不可用：原子 CAS 推进，全量直接从下一个入口发起，不再先撞它一次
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
        self._last_sync_has_more = bool(more_ev or more_usage)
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

        # 按需拉取最新 worker/probe 代码包（仅在需要时；临时 zipapp 模式自带完整包时仅缺文件拉取）
        want_sha = resp.get("worker_bundle_sha")
        if self._auto_update_bundle and want_sha and want_sha != self._bundle_sha:
            ok, msg = self.ensure_bundle(expected_sha=want_sha)
            if not ok:
                _log(msg)

        for cmd in resp.get("commands") or []:
            self._handle_and_ack(cmd)

        self._on_sync_response(resp)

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

    def _exec_worker_op(self, op: str, payload: dict) -> dict:
        """经唯一实现 worker/ops.py 执行队列编辑与受限日志操作（#690 U6 / #725）；未同步最新包时 fail-closed。"""
        ops_mod = _load_worker_ops(self.worker_home)
        if ops_mod is None:
            self.ensure_bundle()
            ops_mod = _load_worker_ops(self.worker_home)
        if ops_mod is None:
            return {
                "ok": False,
                "rc": 2,
                "data": {
                    "ok": False,
                    "code": 400,
                    "error": "尚未同步最新 worker 代码包（缺少 worker.ops），无法执行队列操作 %s" % op,
                },
            }
        res = ops_mod.run_op(
            op,
            payload,
            allow_shared=False,
            default_host=self.host_id,
            default_worker_home=self.worker_home,
            default_data_root=self.data_root,
        )
        if res.get("ok"):
            return {"ok": True, "rc": 0, "data": res}
        return {"ok": False, "rc": 2, "data": res}

    def execute_op(self, op: str, payload: dict) -> dict:
        """严格按 ALLOWED_OPS 分发结构化指令，绝不执行任意 shell 或远端代码。"""
        if op not in ALLOWED_OPS:
            return {"ok": False, "rc": 2, "error": "拒绝执行未授权指令：%s" % op}
        try:
            if op in _QUEUE_OPS:
                return self._exec_worker_op(op, payload)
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
        bool_flags = {"idle": "--idle", "list": "--list", "cache": "--cache",
                      "scratch": "--scratch", "dry_run": "--dry-run", "yes": "--yes"}
        val_flags = {"project": "--project", "stop": "--stop",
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
        all_tags = p.get("all_tags") is True
        if not proj:
            return {"ok": False, "rc": 2, "error": "缺少 project"}
        if all_tags and (tag or norm_name):
            return {"ok": False, "rc": 2, "error": "all_tags 与 tag / name 互斥"}
        if not all_tags and not tag and not norm_name:
            return {"ok": False, "rc": 2, "error": "必须指定 tag、name 或 all_tags"}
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
                rat = r.get("all_tags") is True
                if rat:
                    if rtg or rnm:
                        continue
                elif not rtg and not rnm:
                    continue
                try:
                    rt = float(r.get("t"))
                except (TypeError, ValueError):
                    continue
                if rt < cutoff:
                    continue
                k = (rp.strip(), rtg, rnm, rat)
                if k not in best or rt > best[k]:
                    best[k] = rt
            best[(proj, tag, norm_name, all_tags)] = now
            out_rules = [
                {"project": k[0], "tag": k[1], "name": k[2], **({"all_tags": True} if k[3] else {}), "t": best[k]}
                for k in sorted(best, key=lambda x: (x[0], x[1] or "", x[2] or "", 1 if x[3] else 0))
            ]
            _write_atomic(fp, json.dumps({"rules": out_rules}, ensure_ascii=False))
        return {"ok": True, "rc": 0, "data": {"ok": True, "t": now, "name": norm_name, "all_tags": all_tags, "count": len(out_rules)}, "out": "ok"}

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
                    if self._on_poll_response(resp):
                        break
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

    def _wait_or_stop(self, timeout_s: float, stop_file: Optional[str], my_pid: int, started_at: float, guard_box: Optional[List[Optional[dict]]] = None, guard_t0: Optional[float] = None) -> bool:
        """等待唤醒或超时；在 Windows 无控制台窗口（pythonw.exe）下轮询 .stop 信号文件，并在测试守卫触发时优雅停机。"""
        rem = max(0.0, float(timeout_s))
        deadline = time.monotonic() + rem
        while not self._stop.is_set():
            if stop_file and _stop_file_matches(stop_file, my_pid, started_at):
                _log("收到停止信号文件，准备优雅退出")
                self.stop()
                return True
            guard_why = _poll_parent_guard(guard_box, self.worker_home, guard_t0) if guard_box is not None and guard_t0 is not None else None
            if guard_why:
                _log("Agent 守卫退出：%s" % guard_why)
                self.stop()
                return True
            left = deadline - time.monotonic()
            if left <= 0.0:
                break
            has_guard = bool(guard_box is not None and (guard_box[0] or _has_parent_guard_env()))
            step = min(left, 1.0) if (stop_file or has_guard) else left
            if self._wake_sync.wait(step):
                self._wake_sync.clear()
                return False
        return self._stop.is_set()

    def run_forever(self) -> int:
        """启动 Sync + Poll 双线程常驻运行，直到收到 SIGTERM/SIGINT 或停止信号文件。"""
        _log("启动出站 Agent：host=%s，url=%s，data_root=%s" % (self.host_id, self.http.current_url(), self.data_root))
        guard_t0 = time.monotonic()
        guard_box: List[Optional[dict]] = [_parent_guard_from_env(self.worker_home, now=guard_t0)]
        my_pid = os.getpid()
        started_at = time.time()
        pid_file = _pid_file_path(self.host_id)
        stop_file = _stop_file_path(self.host_id)
        proc_start = _win_proc_start(my_pid, self.worker_home) if (os.name == "nt" or sys.platform == "win32") else None
        pid_meta: Dict[str, Any] = {"pid": my_pid, "host": self.host_id, "t": started_at}
        if proc_start is not None:
            pid_meta["proc_start"] = proc_start
        try:
            _write_atomic(pid_file, json.dumps(pid_meta))
        except OSError:
            pass
        # 清理早于本次启动或其他旧 PID 残留的停止信号文件
        try:
            if os.path.isfile(stop_file) and not _stop_file_matches(stop_file, my_pid, started_at):
                os.unlink(stop_file)
        except OSError:
            pass
        try:
            t_poll = threading.Thread(target=self._poll_loop, name="agent-poll", daemon=True)
            t_poll.start()
            backoff = 2.0
            last_wall = time.time()
            while not self._stop.is_set():
                if _stop_file_matches(stop_file, my_pid, started_at):
                    _log("收到停止信号文件，准备优雅退出")
                    self.stop()
                    break
                guard_why = _poll_parent_guard(guard_box, self.worker_home, guard_t0)
                if guard_why:
                    _log("Agent 守卫退出：%s" % guard_why)
                    self.stop()
                    break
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
                    self._wait_or_stop(self.interval, stop_file, my_pid, started_at, guard_box=guard_box, guard_t0=guard_t0)
                else:
                    if code == 401:
                        _log("同步认证失败（401）：令牌无效或已吊销，60 秒后重试")
                        self._wait_or_stop(60.0, stop_file, my_pid, started_at, guard_box=guard_box, guard_t0=guard_t0)
                    else:
                        jitter = random.uniform(0.0, min(2.0, backoff * 0.25))
                        self._wait_or_stop(backoff + jitter, stop_file, my_pid, started_at, guard_box=guard_box, guard_t0=guard_t0)
                        backoff = min(30.0, backoff * 2.0)
            return 0
        finally:
            try:
                if _read_pid_file(pid_file) == my_pid:
                    os.unlink(pid_file)
            except OSError:
                pass
            try:
                if os.path.isfile(stop_file) and _stop_file_matches(stop_file, my_pid, started_at):
                    os.unlink(stop_file)
            except OSError:
                pass

    def stop(self) -> None:
        self._stop.set()
        self._wake_sync.set()


# ---------------- 临时实例（Colab 等）统一 worker Agent 生命周期编排（#690 C4 / #739） ----------------
def _unassign_colab_runtime() -> bool:
    """尝试调用 google.colab.runtime.unassign() 释放 Colab 计费运行时；非 Colab 环境静默返回 False。"""
    try:
        from google.colab import runtime as _colab_rt  # type: ignore[import-not-found]
        _colab_rt.unassign()
        return True
    except Exception:  # noqa: BLE001
        return False


def _statvfs_storage(drive_root: Optional[str] = None, local_path: str = "/tmp") -> List[Dict[str, Any]]:
    """只读 statvfs 收集容器本地盘与可选云盘余量（绝不遍历目录）。"""
    out: List[Dict[str, Any]] = []
    seen = set()
    items: List[Tuple[str, str, str]] = []
    if drive_root:
        items.append(("cloud", "Google Drive", _expand(drive_root)))
    lp = _expand(local_path)
    items.append(("local", "容器本地盘", lp if os.path.exists(lp) else "/tmp"))
    for kind, label, path in items:
        if path in seen or not os.path.exists(path):
            continue
        seen.add(path)
        try:
            st = os.statvfs(path)
            tot = (st.f_blocks * st.f_frsize) / float(1 << 30)
            av = (st.f_bavail * st.f_frsize) / float(1 << 30)
            if tot > 0:
                out.append({
                    "kind": kind,
                    "label": label,
                    "path": path,
                    "total_gb": round(tot, 2),
                    "avail_gb": round(av, 2),
                })
        except (OSError, AttributeError):
            continue
    return out


def _detect_local_gpus() -> Tuple[List[Dict[str, Any]], str]:
    """轻量探测容器 GPU 列表与默认规格名（仅调一次 nvidia-smi）。"""
    nvs = shutil.which("nvidia-smi")
    if not nvs:
        return [], "CPU"
    try:
        out = subprocess.check_output(
            [nvs, "--query-gpu=index,uuid,name,memory.total,memory.used,utilization.gpu", "--format=csv,noheader,nounits"],
            text=True, timeout=6, shell=False, **_no_window_kwargs(),
        )
    except Exception:  # noqa: BLE001
        return [], "CPU"
    gpus: List[Dict[str, Any]] = []
    for ln in out.splitlines():
        parts = [p.strip() for p in ln.split(",")]
        if len(parts) < 6:
            continue
        try:
            idx = int(parts[0])
            tot = float(parts[3])
            used = float(parts[4])
            util = float(parts[5])
        except ValueError:
            continue
        gpus.append({
            "index": idx,
            "uuid": parts[1],
            "name": parts[2],
            "mem_total": tot,
            "mem_used": used,
            "util": util,
        })
    if not gpus:
        return [], "CPU"
    name0 = gpus[0]["name"]
    accel = ("%dx%s" % (len(gpus), name0)) if len(gpus) > 1 else name0
    return gpus, accel


def _kill_pgrp(pid: int, grace_s: float = DEFAULT_STOP_GRACE) -> None:
    """优雅终止单个在跑任务进程组（SIGTERM → 宽限 → SIGKILL）。"""
    if pid <= 1 or os.name == "nt":
        return
    try:
        pgid = os.getpgid(pid)
    except OSError:
        return
    try:
        os.killpg(pgid, signal.SIGTERM)
    except OSError:
        return
    deadline = time.monotonic() + max(0.5, float(grace_s))
    while time.monotonic() < deadline:
        try:
            os.killpg(pgid, 0)
        except OSError:
            return
        time.sleep(0.25)
    try:
        os.killpg(pgid, signal.SIGKILL)
    except OSError:
        pass


class EphemeralAgent(LabmonAgent):
    """Colab 等临时实例统一 worker Agent 编排器（#690 C4 / #739）：
    - 状态目录、worker_home 与队列锁一律放容器本地盘（缺省 /tmp/labmon/<host_id>），不依赖 Drive FUSE 锁；
    - 启动用 project 令牌调 POST /api/ephemeral/register 换取绑定单台实例的临时 Agent 令牌，随即清除用户令牌；
    - 完整复用 LabmonAgent 的 sync/poll/ack/worker/ops 通道与统一 labmon_worker.py 调度器；
    - 保留 started_at（24h）、--unassign / --unassign-delay / --fail-grace / --keep-vm / 远程 stop 触发 unassign() 与 LABMON_ONLINE 上线核对。"""

    def __init__(
        self,
        urls: List[str],
        project: str,
        host_id: str,
        token: str,
        *,
        agent_token: Optional[str] = None,
        instance_id: Optional[str] = None,
        label: Optional[str] = None,
        ca_path: Optional[str] = None,
        worker_dir: Optional[str] = None,
        worker_home: Optional[str] = None,
        local_dir: Optional[str] = None,
        python_bin: Optional[str] = None,
        interval: int = DEFAULT_INTERVAL,
        poll_timeout: int = POLL_TIMEOUT_S,
        ttl_s: int = DEFAULT_EPHEMERAL_TTL,
        started_at: Optional[float] = None,
        accel: Optional[str] = None,
        cu_rate: Optional[float] = None,
        drive_root: Optional[str] = None,
        artifact_dir: Optional[str] = None,
        jobs_file: Optional[str] = None,
        root_dir: Optional[str] = None,
        par: Optional[int] = None,
        unassign: bool = False,
        unassign_delay: float = 0.0,
        fail_grace: float = 0.0,
        keep_vm: bool = False,
        handover_grace: float = DEFAULT_HANDOVER_GRACE,
        grace_s: float = DEFAULT_STOP_GRACE,
        worker_tick_s: Optional[float] = None,
        tls_server_name: Optional[str] = None,
        unassign_fn: Optional[Callable[[], bool]] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        base_dir = _expand(worker_dir or os.path.join("/tmp/labmon", host_id))
        wh = _expand(worker_home or os.path.join(base_dir, "labmon"))
        ld = _expand(local_dir or os.path.join(base_dir, "local"))
        super().__init__(
            urls=urls,
            host_id=host_id,
            token=agent_token or token,
            ca_path=ca_path,
            data_root=base_dir,
            worker_home=wh,
            python_bin=python_bin,
            interval=max(1, int(interval)),
            poll_timeout=poll_timeout,
            tls_server_name=tls_server_name,
        )
        self._auto_update_bundle = False
        self.project = str(project).strip()
        self.instance_id = (instance_id or ("inst-" + os.urandom(5).hex())).strip()
        self.label = (label or host_id).strip()
        self.local_dir = ld
        self.ttl_s = int(ttl_s)
        if started_at is not None:
            self.started_at = float(started_at)
        else:
            wp_st = _load_worker_pure(wh, require="detect_started_at")
            self.started_at = float(wp_st.detect_started_at(now=float(clock()))) if wp_st is not None else float(clock())
        self.accel = accel
        self.cu_rate = cu_rate
        self.drive_root = _expand(drive_root) if drive_root else None
        self.artifact_dir = artifact_dir
        self.jobs_file = jobs_file
        self.root_dir = _expand(root_dir) if root_dir else None
        self.par = par
        self.unassign_delay = max(0.0, float(unassign_delay or 0.0))
        self.fail_grace = max(0.0, float(fail_grace or 0.0))
        self.unassign = bool(unassign) or (self.unassign_delay > 0.0) or (self.fail_grace > 0.0)
        self.keep_vm = bool(keep_vm)
        self.handover_grace = max(1.0, float(handover_grace or DEFAULT_HANDOVER_GRACE))
        self.grace_s = max(1.0, float(grace_s or DEFAULT_STOP_GRACE))
        self.worker_tick_s = worker_tick_s
        self._reg_token: Optional[str] = None if agent_token else token
        self._registered: bool = bool(agent_token)
        self._unassign_fn = unassign_fn or _unassign_colab_runtime
        self._clock = clock

        self._remote_stop = threading.Event()
        self._online_printed = False
        self._saw_work = False
        self._phase: Optional[str] = "running"
        self._grace_until: Optional[float] = None
        self._handover_until: Optional[float] = None
        self._unassign_at: Optional[float] = None
        self._closing: bool = False
        self._released: Optional[bool] = None
        self._release_reason: Optional[str] = None
        self._finish_reason: Optional[str] = None
        self._want_unassign: bool = False
        self._unassigned: bool = False
        self._init_put: Dict[str, Any] = {}
        self._auto_exit: bool = bool(
            self.unassign or self.unassign_delay > 0.0 or self.fail_grace > 0.0 or self.keep_vm
        )

    def _apply_host_cfg(self, hc: dict) -> bool:
        """临时 Agent 锁定容器本地盘目录（防止预颁发令牌场景被服务端缺省路径覆写），仅同步其余配置项。"""
        if not isinstance(hc, dict):
            return False
        patched = dict(hc)
        patched["data_root"] = self.data_root
        patched["worker_home"] = self.worker_home
        patched["local_dir"] = self.local_dir
        patched["python"] = self.python_bin
        return super()._apply_host_cfg(patched)

    def _build_worker_env(self, extra_env: Optional[Dict[str, str]] = None, *, worker_home: Optional[str] = None) -> Dict[str, str]:
        env = super()._build_worker_env(extra_env=extra_env, worker_home=worker_home)
        env["LABMON_DATA_ROOT"] = self.data_root
        env["LABMON_LOCAL"] = self.local_dir
        env["LABMON_STANDALONE"] = "1"
        env["LABMON_NO_KA"] = "1"
        env["LABMON_RESTRICT_PROJECTS"] = "1"
        env["LABMON_ALLOW_OUTSIDE_ROOT"] = "1"
        if self.drive_root:
            env["LABMON_SHARED_ROOT"] = self.drive_root
        if self.worker_tick_s is not None and self.worker_tick_s > 0:
            env["LABMON_TICK"] = str(self.worker_tick_s)
        return env

    def _build_ephemeral_meta(self) -> Dict[str, Any]:
        meta: Dict[str, Any] = {
            "storage": _statvfs_storage(self.drive_root, self.data_root),
            "phase": self._phase,
            "grace_until": self._grace_until,
            "handover_until": self._handover_until,
            "started_at": self.started_at,
            "closing": self._closing,
            "worker_home": self.worker_home,
            "data_root": self.data_root,
            "local_dir": self.local_dir,
            "python": self.python_bin,
        }
        if self.accel:
            meta["accel"] = self.accel
        if self.cu_rate is not None:
            meta["cu_rate"] = self.cu_rate
        if self.artifact_dir:
            meta["artifact_dir"] = self.artifact_dir
        if self._released is not None:
            meta["released"] = self._released
        if self._release_reason:
            meta["release_reason"] = self._release_reason
        return meta

    def execute_op(self, op: str, payload: dict) -> dict:
        """临时 Agent 仅托管本实例唯一的 worker_home / data_root：将远端控制指令的目录与解释器字段对齐本实例实际目录，
        杜绝预颁发令牌场景两端路径漂移导致停止/暂停/队列终止落到旧目录（#739）。"""
        p = dict(payload) if isinstance(payload, dict) else {}
        if "worker_home" in p or op in (
            "worker_start", "worker_stop", "worker_cmd", "override",
            "clear_stopped", "clear_overrides", "reset_hist", "project_worker_state", "queue_kill",
        ):
            p["worker_home"] = self.worker_home
        if ("data_root" in p and p.get("data_root")) or op in ("ping", "project_init"):
            p["data_root"] = self.data_root
        if "python" in p:
            p["python"] = self.python_bin
        return super().execute_op(op, p)

    def _extra_sync_fields(self, *, status: Optional[dict] = None, probe: Optional[dict] = None) -> Dict[str, Any]:
        self._refresh_phase(status=status, probe=probe)
        return {"ephemeral_meta": self._build_ephemeral_meta()}

    def _resolve_job_logs_dir(self, root: str, jobs_rel: str) -> str:
        """从清单旁 .env 解析 QUEUE_LOGS（与 probe.py 同口径），供未跑 probe 时直接读取任务日志 PHASE。"""
        env_rel = re.sub(r"\.txt$", ".env", jobs_rel)
        ep = os.path.join(root, env_rel)
        env_txt = ""
        try:
            with open(ep, "r", encoding="utf-8", errors="replace") as fh:
                env_txt = fh.read()
        except OSError:
            pass
        m = re.search(r'^(?:export\s+)?QUEUE_LOGS=("[^"]*"|\'[^\']*\'|\S+)', env_txt, re.M)
        raw = (m.group(1) if m else "results/_logs").strip("\"'")
        return os.path.join(root, os.path.expanduser(raw))

    def _refresh_phase(self, *, status: Optional[dict] = None, probe: Optional[dict] = None) -> None:
        """从在跑任务日志汇总当前实例级 phase（#786）：
        - 保修期（_grace_until 有效）优先保持 grace；
        - 优先复用本轮 probe 已解析的在跑任务 phase；未跑 probe 时从 status.running 对应日志用 worker/pure.py 唯一实现读取；
        - 多路混排经 worker.pure.aggregate_phases 汇总，确保有任意 running 路时实例级绝不误豁免。"""
        if self._grace_until is not None:
            self._phase = "grace"
            return
        wp = _load_worker_pure(self.worker_home, require="aggregate_phases")
        if wp is None:
            return
        phases: List[Optional[str]] = []
        found_from_probe = False
        if isinstance(probe, dict) and isinstance(probe.get("queues"), dict):
            for qv in probe["queues"].values():
                if not isinstance(qv, dict):
                    continue
                for cur in qv.get("current") or ():
                    if isinstance(cur, dict) and cur.get("alive"):
                        found_from_probe = True
                        phases.append(cur.get("phase") or "running")
        if not found_from_probe and isinstance(status, dict):
            for r in status.get("running") or ():
                if not isinstance(r, dict):
                    continue
                name = r.get("name")
                root = r.get("root")
                qrel = r.get("queue")
                if not (isinstance(name, str) and name and isinstance(root, str) and root and isinstance(qrel, str) and qrel):
                    phases.append("running")
                    continue
                ldir = self._resolve_job_logs_dir(root, qrel)
                ph = self._read_cached_log_phase(wp, os.path.join(ldir, name + ".log"))
                phases.append(ph or "running")
        self._phase = wp.aggregate_phases(phases)

    def request_remote_stop(self) -> None:
        self._remote_stop.set()
        self._wake_sync.set()

    def _on_sync_response(self, resp: dict) -> None:
        if isinstance(resp, dict) and resp.get("action") == "stop":
            if not self._remote_stop.is_set():
                _log("收到看板远程停止指令（sync），准备优雅终止并释放实例")
            self.request_remote_stop()

    def _on_poll_response(self, resp: dict) -> bool:
        if isinstance(resp, dict) and resp.get("action") == "stop":
            if not self._remote_stop.is_set():
                _log("收到看板远程停止指令（poll），立即触发优雅终止并释放实例")
            self.request_remote_stop()
            return True
        return False

    def register(self) -> Dict[str, Any]:
        """向看板 POST /api/ephemeral/register 注册临时 Agent 实例并切换为临时受限 Agent 令牌。"""
        if self._registered:
            return {"ok": True, "host_id": self.host_id, "instance_id": self.instance_id}
        gpus, auto_accel = _detect_local_gpus()
        if not self.accel:
            self.accel = auto_accel
        body: Dict[str, Any] = {
            "project": self.project,
            "host_id": self.host_id,
            "instance_id": self.instance_id,
            "label": self.label,
            "worker_home": self.worker_home,
            "data_root": self.data_root,
            "local_dir": self.local_dir,
            "python": self.python_bin,
            "ttl_s": self.ttl_s,
            "started_at": self.started_at,
            "client_t": self._clock(),
            "accel": self.accel,
            "gpus": gpus,
            "storage": _statvfs_storage(self.drive_root, self.data_root),
        }
        if self.cu_rate is not None:
            body["cu_rate"] = self.cu_rate
        if self.artifact_dir:
            body["artifact_dir"] = self.artifact_dir
        code, resp = self.http.request("POST", "/api/ephemeral/register", body=body, timeout=30.0)
        if code != 200 or not isinstance(resp, dict) or not resp.get("agent_token"):
            err = resp.get("error") if isinstance(resp, dict) else ""
            raise RuntimeError("注册临时 Agent 主机失败（HTTP %s）：%s" % (code, err or "未知错误"))
        self.http.set_token(str(resp["agent_token"]))
        self._reg_token = None
        self._registered = True
        if isinstance(resp.get("init_put"), dict):
            self._init_put = dict(resp["init_put"])
        elif isinstance(resp.get("hist_shared"), dict):
            self._init_put = {"hist_shared.json": resp["hist_shared"]}
        os.environ.pop("LABMON_TOKEN", None)
        return resp

    def _ensure_local_sched(self) -> None:
        """启动 worker 前原子落盘服务端初始化 put 载荷（完整 sched.json 含项目 pause/focus/weight、hist_shared.json、deps_board.json 等），
        绝不在暂停配置生效前抢跑任务（#739）。"""
        hdir = self._host_dir()
        os.makedirs(hdir, exist_ok=True)
        wrote_sched = False
        for fname, content in (self._init_put or {}).items():
            if not isinstance(fname, str) or not re.fullmatch(r"[A-Za-z0-9._-]+", fname):
                continue
            if not isinstance(content, dict):
                continue
            _write_atomic(os.path.join(hdir, fname), json.dumps(content, ensure_ascii=False, separators=(",", ":")) + "\n")
            if fname == "sched.json":
                wrote_sched = True
        sf = os.path.join(hdir, "sched.json")
        local_dl = int(self.started_at + MAX_RUN_S)
        if not wrote_sched and not os.path.isfile(sf):
            sched = {
                "t": int(self._clock()),
                "standalone": True,
                "allowed_projects": [self.project],
                "lease_deadline": local_dl,
            }
            _write_atomic(sf, json.dumps(sched, ensure_ascii=False, separators=(",", ":")) + "\n")
        elif os.path.isfile(sf):
            # 预颁发令牌由本机预注册时，服务端初始 lease_deadline 可能按预注册时刻暂算；
            # 保留服务端下发的完整 pause/focus/weight/allowed_projects，仅在本地实测开机时刻更早时收紧 lease_deadline（#851）
            try:
                with open(sf, "r", encoding="utf-8") as fh:
                    cur = json.loads(fh.read())
                if isinstance(cur, dict):
                    cur_dl = cur.get("lease_deadline")
                    if not isinstance(cur_dl, (int, float)) or isinstance(cur_dl, bool) or cur_dl > local_dl:
                        cur["lease_deadline"] = local_dl
                        _write_atomic(sf, json.dumps(cur, ensure_ascii=False, separators=(",", ":")) + "\n")
            except (OSError, ValueError):
                pass

    def _prepare_initial_queue(self) -> Tuple[str, str]:
        """解析初始 --jobs 清单，保证 QUEUE_STATE 与队列锁落容器本地盘，绝不依赖 Drive FUSE 锁。"""
        assert self.jobs_file
        raw_j = self.jobs_file.strip()
        if self.root_dir:
            root = self.root_dir
            if os.path.isabs(raw_j):
                rel = os.path.relpath(_expand(raw_j), root)
            else:
                rel = raw_j
            jp = os.path.abspath(os.path.join(root, rel))
        else:
            jp = _expand(raw_j)
            root = os.path.dirname(jp)
            rel = os.path.basename(jp)
        if not os.path.isfile(jp):
            raise RuntimeError("找不到初始任务清单文件：%s" % jp)
        if self.par is not None:
            ops_mod = _load_worker_ops(self.worker_home)
            with open(jp, "r", encoding="utf-8", errors="replace") as fh:
                txt = fh.read()
            if ops_mod is not None:
                new_txt = ops_mod.rewrite_par_header(txt, int(self.par))
            else:
                new_txt = "# labmon: par=%d\n%s" % (int(self.par), txt)
            _write_atomic(jp, new_txt)
        # 若清单旁无 .env，或 .env 中的 QUEUE_STATE/QUEUE_LOGS 是旧实例自动生成的外置运行目录，
        # 统一复用 worker.pure.external_run_dirs + rewrite_queue_env 指向当前实例的容器本地盘目录，
        # 同时完整保留 .env 中用户自定义的其余环境变量（#739）
        env_rel = re.sub(r"\.txt$", ".env", rel)
        ep = os.path.join(root, env_rel)
        wp = _load_worker_pure(self.worker_home, require="external_run_dirs")
        if wp is None:
            raise RuntimeError("缺少 worker/pure.py（external_run_dirs），无法生成容器本地盘队列运行目录")
        st_dir, log_dir, _slug = wp.external_run_dirs(self.data_root, self.project, root, rel)
        auto_mark = "# labmon-auto-ext-runs"
        if not os.path.isfile(ep):
            os.makedirs(st_dir, exist_ok=True)
            os.makedirs(log_dir, exist_ok=True)
            env_body, _, _ = wp.rewrite_queue_env(auto_mark + "\n", st_dir, log_dir)
            _write_atomic(ep, env_body)
        else:
            try:
                with open(ep, "r", encoding="utf-8", errors="replace") as fh:
                    old_env = fh.read()
            except OSError:
                old_env = ""
            need_rewrite = auto_mark in old_env
            if not need_rewrite:
                # 已有自定义 .env 但缺少 QUEUE_STATE / QUEUE_LOGS 时同样补齐指向容器本地盘，
                # 防止默认落回 Drive FUSE 引发文件锁失败，同时完整保留用户自定义变量（#739）；
                # 以及兼容先前未带标记自动生成的外置运行目录
                runs_seg = "/runs/%s/" % self.project
                for key in ("QUEUE_STATE", "QUEUE_LOGS"):
                    m = re.search(r'^(?:export\s+)?%s=("[^"]*"|\'[^\']*\'|\S+)' % key, old_env, re.M)
                    if not m:
                        need_rewrite = True
                        break
                    val = m.group(1).strip().strip("\"'")
                    if wp.is_abs_path(val) and runs_seg in wp.norm_path(val) and not wp.path_under(val, root) and not wp.path_under(val, self.data_root):
                        need_rewrite = True
                        break
            if need_rewrite:
                os.makedirs(st_dir, exist_ok=True)
                os.makedirs(log_dir, exist_ok=True)
                base_txt = old_env if auto_mark in old_env else (auto_mark + "\n" + old_env)
                env_body, _, _ = wp.rewrite_queue_env(base_txt, st_dir, log_dir)
                _write_atomic(ep, env_body)
        return root, rel

    def start_local_worker(self) -> None:
        """在容器本地盘拉起统一 labmon_worker.py 并按需登记初始 --jobs 清单。"""
        os.makedirs(self.data_root, exist_ok=True)
        os.makedirs(self.worker_home, exist_ok=True)
        os.makedirs(self.local_dir, exist_ok=True)
        wpath = os.path.join(self.worker_home, "labmon_worker.py")
        if not os.path.isfile(wpath):
            ok, msg = self.ensure_bundle(force=True)
            if not ok or not os.path.isfile(wpath):
                raise RuntimeError("准备统一 worker 代码失败：%s" % msg)
        self._ensure_local_sched()
        env = self._build_worker_env()
        if self.jobs_file:
            root, rel = self._prepare_initial_queue()
            r_add = subprocess.run(
                [self.python_bin, wpath, "add", root, rel, "--project", self.project, "--host", self.host_id],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                env=env, timeout=25, shell=False, **_no_window_kwargs(),
            )
            if r_add.returncode != 0:
                raise RuntimeError("登记初始清单失败：%s" % (r_add.stderr or r_add.stdout).strip())
        res = self._op_worker_start({
            "deploy": "if_missing",
            "standalone": True,
            "worker_home": self.worker_home,
            "python": self.python_bin,
        })
        if not res.get("ok"):
            raise RuntimeError("启动统一 worker 失败：%s" % (res.get("error") or res.get("out") or ""))

    def _read_status_local(self) -> Optional[dict]:
        sp = os.path.join(self._host_dir(), "status.json")
        if not os.path.isfile(sp):
            return None
        try:
            with open(sp, "r", encoding="utf-8") as fh:
                raw = fh.read().strip()
            return json.loads(raw) if raw else None
        except (OSError, ValueError):
            return None

    def _inspect_live_queues(self, st: dict) -> Tuple[bool, bool]:
        """实时核对磁盘上全部已登记队列（合并 status.queues 与本地 queues/*.json），返回 (has_active, has_failed)：
        - has_active：存在任意 pending / running / verify 任务（消除 queue retry / queue add / worker add 后，
          磁盘标记已变但 worker 尚未刷新 status.json 的空窗期误释放，#739）；
        - has_failed：存在任意未清除的 .failed 失败任务。"""
        ops_mod = _load_worker_ops(self.worker_home)
        if ops_mod is None:
            return False, False
        seen = set()
        items: List[Dict[str, str]] = []
        for q in list(st.get("queues") or []) + list(self._read_local_regs(self._host_dir()) or []):
            if not isinstance(q, dict) or not q.get("root") or not q.get("jobs"):
                continue
            key = (str(q["root"]), str(q["jobs"]))
            if key in seen:
                continue
            seen.add(key)
            items.append({"root": key[0], "jobs": key[1]})
        if not items:
            return False, False
        res = ops_mod.run_op("queue_ls", {"items": items}, allow_shared=False)
        has_active = False
        has_failed = False
        for it in res.get("items") or []:
            if not isinstance(it, dict):
                continue
            if it.get("running"):
                has_active = True
            for row in it.get("rows") or []:
                if isinstance(row, dict) and row.get("status") in ("pending", "running", "verify"):
                    has_active = True
                    break
            if it.get("failed"):
                has_failed = True
        return has_active, has_failed

    def _check_lifecycle(self) -> bool:
        """检查临时实例生命周期状态机；返回 True 表示应退出主循环进入收尾释放。"""
        if self._remote_stop.is_set() or self._stop.is_set():
            return True
        if not self._auto_exit:
            return False
        st = self._read_status_local()
        if not isinstance(st, dict):
            return False
        running = st.get("running") or []
        waiting = st.get("waiting") or []
        queues = st.get("queues") or []
        if running or waiting or any(isinstance(q, dict) and not q.get("empty") for q in queues):
            self._saw_work = True
            changed = (self._grace_until is not None) or (self._handover_until is not None) or (self._unassign_at is not None)
            self._grace_until = None
            self._handover_until = None
            self._unassign_at = None
            if self._phase == "grace":
                self._phase = "running"
            if changed:
                self._wake_sync.set()
            return False
        # 检查是否已有完成的 usage 记录（极短任务在两次轮询间已完成）
        if not self._saw_work:
            uf = os.path.join(self._host_dir(), "usage.jsonl")
            if os.path.isfile(uf) and os.path.getsize(uf) > 0:
                self._saw_work = True
            elif self.jobs_file and queues and all(isinstance(q, dict) and q.get("empty") for q in queues):
                self._saw_work = True
        if not self._saw_work:
            return False
        if not queues or not all(isinstance(q, dict) and q.get("empty") for q in queues):
            return False

        now = self._clock()
        has_live_active, has_failed = self._inspect_live_queues(st)
        if has_live_active:
            # 实时磁盘队列已有 pending/running/verify 任务（如刚执行完 queue retry / queue add / worker add，
            # worker 尚未跑下一轮 tick 刷新 status.json）：取消保修/交棒/释放判定，等待 worker 接续执行（#739）
            changed = (self._grace_until is not None) or (self._handover_until is not None) or (self._unassign_at is not None)
            self._grace_until = None
            self._handover_until = None
            self._unassign_at = None
            if self._phase == "grace":
                self._phase = "running"
            if changed:
                self._wake_sync.set()
            return False
        if has_failed and self.fail_grace > 0.0:
            if self._grace_until is None:
                self._grace_until = now + self.fail_grace
                self._phase = "grace"
                _log("存在失败任务，进入 %.0f 秒失败热停保修期（可原地修复后 queue retry 或远程停止）" % self.fail_grace)
                self._wake_sync.set()
            if now >= self._grace_until:
                self._finish_reason = "任务失败，保修期满自动释放"
                self._want_unassign = True
                return True
            return False

        if self.keep_vm:
            if self._handover_until is None:
                self._handover_until = now + self.handover_grace
                _log("当前队列已跑完，开启 --keep-vm 进入 %.0f 秒交棒待命（可继续 queue add 或远程停止）" % self.handover_grace)
                self._wake_sync.set()
            if now >= self._handover_until:
                self._finish_reason = "交棒待命超时自动释放"
                self._want_unassign = True
                return True
            return False

        if self.unassign_delay > 0.0:
            if self._unassign_at is None:
                self._unassign_at = now + self.unassign_delay
                _log("全部任务已结束，将在 %.0f 秒后自动释放实例" % self.unassign_delay)
            if now >= self._unassign_at:
                self._finish_reason = "队列任务已全部完成，延迟宽限结束自动释放"
                self._want_unassign = True
                return True
            return False

        if self.unassign:
            self._want_unassign = True
        self._finish_reason = "队列任务已全部完成，自动释放" if self.unassign else "队列任务已全部完成"
        return True

    def _has_pending_tail(self) -> bool:
        """检查 events.jsonl / usage.jsonl 是否还有尚未确认送达服务端的尾部增量数据。"""
        hdir = self._host_dir()
        for fname, off in (("events.jsonl", self._ev_offset), ("usage.jsonl", self._usage_offset)):
            fp = os.path.join(hdir, fname)
            try:
                sz = os.path.getsize(fp)
            except OSError:
                continue
            if sz > 0 and (sz > off or sz < off):
                return True
        return False

    def _flush_pending_tails(self, *, budget_s: float = 15.0, max_rounds: int = 64) -> bool:
        """在发送 closing=True 吊销令牌前，先在非 closing 状态下排空全部增量 usage/events 尾部数据（#739）。"""
        deadline = time.monotonic() + max(1.0, float(budget_s))
        fails = 0
        for _ in range(max_rounds):
            if not self._has_pending_tail() and not self._last_sync_has_more:
                return True
            if time.monotonic() >= deadline:
                break
            prev_ev, prev_us = self._ev_offset, self._usage_offset
            try:
                ok, code = self.sync_once()
            except Exception as e:  # noqa: BLE001
                _log("收尾排空增量历史异常：%s" % e)
                ok, code = False, 0
            if ok:
                fails = 0
                if not self._has_pending_tail() and not self._last_sync_has_more:
                    return True
                if self._ev_offset == prev_ev and self._usage_offset == prev_us and not self._last_sync_has_more:
                    return True
                continue
            if code == 401:
                _log("收尾排空增量历史时令牌失效（401），停止续传")
                return False
            if code == 413:
                # sync_once 已缩批或切降级，不计入失败上限立即重试
                continue
            fails += 1
            if fails >= 3:
                _log("收尾排空增量历史连续失败 %d 次（最后 HTTP %s）" % (fails, code))
                return False
            time.sleep(min(1.0, 0.2 * fails))
        return (not self._has_pending_tail()) and (not self._last_sync_has_more)

    def _shutdown(self, *, remote_stop: bool = False, auth_failed: bool = False) -> None:
        """收尾流程：远程停止时先 drain + 优雅停在跑任务，再停 worker，先排空增量历史再发 closing sync，按需调用 unassign()。
        若因意外 401 退出（auth_failed=True），绝不强杀在跑实验或调用 runtime.unassign() 误释放计费实例。"""
        self._stop.set()
        if auth_failed and not remote_stop:
            _log("因鉴权失效（401）退出守护：保留容器内运行状态，不自动调用 runtime.unassign() 避免误释放仍在跑的实验")
            return
        st = self._read_status_local()
        if remote_stop and isinstance(st, dict):
            # 1. 先 drain 防止 worker 拉新任务，再按进程组优雅终止在跑任务
            try:
                self._op_override({"action": "add", "kind": "drain", "worker_home": self.worker_home})
            except Exception:  # noqa: BLE001
                pass
            killed_any = False
            for rj in st.get("running") or []:
                if isinstance(rj, dict) and isinstance(rj.get("pid"), int) and rj["pid"] > 1:
                    _kill_pgrp(int(rj["pid"]), grace_s=self.grace_s)
                    killed_any = True
            # 1b. 等本地 worker 在下一轮 tick 执行 finish() 结转被杀任务并落盘 usage.jsonl，
            # 避免提前停 worker 导致已跑时长与 CU 永久漏计（#739）
            if killed_any:
                tick_est = float(self.worker_tick_s) if (self.worker_tick_s and self.worker_tick_s > 0) else 10.0
                settle_deadline = time.monotonic() + min(15.0, max(3.0, tick_est * 1.5))
                while time.monotonic() < settle_deadline:
                    cur_st = self._read_status_local()
                    if isinstance(cur_st, dict) and not (cur_st.get("running") or []):
                        break
                    time.sleep(0.2)
        # 2. 停本地 worker，确保终态 usage.jsonl / events.jsonl 全部刷盘
        try:
            self._op_worker_stop({"worker_home": self.worker_home, "reason": "ephemeral_end"})
        except Exception:  # noqa: BLE001
            pass
        # 3a. 先在非 closing 状态下排空全部增量 events / usage，确认送达服务端后再触发吊销令牌
        self._closing = False
        self._grace_until = None
        self._handover_until = None
        self._flush_pending_tails(budget_s=15.0)
        # 3b. 发送终态 closing=True sync（仅在明确远程停止或生命周期状态机确认到达释放条件时才释放，
        # 运行中遇 SIGTERM/SIGINT/异常退出绝不误炸仍在跑实验的 Colab VM 且绝不谎报 released=True 吞掉 lost_jobs，#739）
        will_unassign = bool(remote_stop or self._want_unassign)
        self._closing = True
        self._released = will_unassign
        if remote_stop:
            self._release_reason = "看板远程停止实例"
        elif will_unassign:
            self._release_reason = self._finish_reason or "临时实例已正常释放"
        else:
            self._release_reason = self._finish_reason or "守护进程已退出（未释放计费实例）"
        closed_ok = False
        last_code = 0
        for attempt in range(3):
            try:
                ok, code = self.sync_once()
            except Exception as e:  # noqa: BLE001
                _log("发送终态释放 sync 异常（第 %d 次）：%s" % (attempt + 1, e))
                ok, code = False, 0
            last_code = code
            if ok:
                closed_ok = True
                break
            if code == 401:
                break
            if attempt < 2:
                time.sleep(0.3 * (attempt + 1))
        if not closed_ok:
            _log("终态释放 sync 未获服务端确认（HTTP %s）" % last_code)
        # 4. 按需释放 Colab 计费运行时（与上方 will_unassign 严格同源）
        if will_unassign:
            self._unassigned = bool(self._unassign_fn())
            if self._unassigned:
                _log("已调用 Colab runtime.unassign() 释放计费实例")

    def run_ephemeral(self) -> int:
        """完整临时 Agent 运行闭环：注册 →（预颁发令牌先同步一次拉取完整 sched.json，未成功前绝不拉起 worker）→ 启统一 worker → 首跳 sync（含网络异常重试与 try/finally 收尾保护）→ 双线程守护与生命周期收尾。"""
        guard_t0 = time.monotonic()
        guard_box: List[Optional[dict]] = [_parent_guard_from_env(self.worker_home, now=guard_t0)]
        pre_registered = self._registered
        self.register()
        if pre_registered:
            if not self.accel:
                _, auto_accel = _detect_local_gpus()
                if auto_accel:
                    self.accel = auto_accel
            if not self._init_put:
                # 预颁发 --agent-token（含本机自动预换与显式传入）跳过 register() 时，
                # 必须先完成首次同步拿到服务端完整 sched.json（含项目 pause 等设置），
                # 同步成功前绝不拉起本地 worker，防止网络超时或 5xx 绕过暂停约束抢跑任务（#739、#851）
                pre_backoff = 1.0
                while not self._stop.is_set() and not self._remote_stop.is_set():
                    guard_why = _poll_parent_guard(guard_box, self.worker_home, guard_t0)
                    if guard_why:
                        _log("临时 Agent 守卫退出：%s" % guard_why)
                        self.stop()
                        break
                    ok_pre, code_pre = False, 0
                    try:
                        ok_pre, code_pre = self.sync_once()
                    except Exception as e:  # noqa: BLE001
                        _log("预颁发令牌启动前同步调度配置异常（暂不启动 worker，%.0f 秒后重试）：%s" % (pre_backoff, e))
                    if code_pre == 401:
                        _log("预颁发临时 Agent 令牌已失效或已撤销（401），拒绝启动本地 worker")
                        return 2
                    if self._remote_stop.is_set() or self._stop.is_set():
                        _log("启动前已收到停止信号，跳过启动本地 worker 并收尾")
                        self._shutdown(remote_stop=self._remote_stop.is_set(), auth_failed=False)
                        return 0
                    if ok_pre:
                        break
                    if code_pre:
                        _log("预颁发令牌启动前同步调度配置未成功（HTTP %s），暂不启动 worker，%.0f 秒后重试" % (code_pre, pre_backoff))
                    has_guard = bool(guard_box[0] or _has_parent_guard_env())
                    if has_guard:
                        wait_end = time.monotonic() + pre_backoff
                        while not self._stop.is_set() and not self._remote_stop.is_set():
                            guard_why = _poll_parent_guard(guard_box, self.worker_home, guard_t0)
                            if guard_why:
                                _log("临时 Agent 守卫退出：%s" % guard_why)
                                self.stop()
                                break
                            rem_w = wait_end - time.monotonic()
                            if rem_w <= 0.0:
                                break
                            self._stop.wait(min(rem_w, 1.0))
                    else:
                        self._stop.wait(pre_backoff)
                    pre_backoff = min(15.0, pre_backoff * 2.0)
                if self._stop.is_set() or self._remote_stop.is_set():
                    _log("启动前已收到停止信号，跳过启动本地 worker 并收尾")
                    self._shutdown(remote_stop=self._remote_stop.is_set(), auth_failed=False)
                    return 0
        auth_failed = False
        try:
            # 将 start_local_worker() 纳入 try/finally：即使 --jobs 缺失、worker add/start 抛错，
            # 也必然经 _shutdown(remote_stop=False) 发 closing=True 主动下线并吊销令牌，不留幽灵在线主机（#851）
            self.start_local_worker()
            t_poll = threading.Thread(target=self._poll_loop, name="ephemeral-agent-poll", daemon=True)
            t_poll.start()
            backoff = 2.0
            try:
                ok, code = self.sync_once()
            except Exception as e:  # noqa: BLE001
                _log("首次状态同步网络异常（将在后台重试）：%s" % e)
                ok, code = False, 0
            if ok:
                print("%s host_id=%s instance_id=%s" % (ONLINE_MARK, self.host_id, self.instance_id), flush=True)
                self._online_printed = True
                self._next_sync_mono = time.monotonic() + float(self.interval)
            elif code == 401:
                _log("首次状态同步鉴权失效（401），结束运行")
                auth_failed = True
            else:
                self._next_sync_mono = time.monotonic() + backoff
                backoff = min(30.0, backoff * 2.0)
            while not auth_failed and not self._stop.is_set() and not self._remote_stop.is_set():
                guard_why = _poll_parent_guard(guard_box, self.worker_home, guard_t0)
                if guard_why:
                    _log("临时 Agent 守卫退出：%s" % guard_why)
                    self.stop()
                    break
                if self._check_lifecycle():
                    break
                has_guard = bool(guard_box[0] or _has_parent_guard_env())
                wait_s = min(float(self.interval), 1.0 if (self._auto_exit or has_guard) else float(self.interval))
                self._wake_sync.wait(wait_s)
                woke = self._wake_sync.is_set()
                self._wake_sync.clear()
                if self._stop.is_set() or self._remote_stop.is_set():
                    break
                guard_why = _poll_parent_guard(guard_box, self.worker_home, guard_t0)
                if guard_why:
                    _log("临时 Agent 守卫退出：%s" % guard_why)
                    self.stop()
                    break
                if self._check_lifecycle():
                    break
                if woke or not self._online_printed or (time.monotonic() >= getattr(self, "_next_sync_mono", 0.0)):
                    try:
                        ok, code = self.sync_once()
                    except Exception as e:  # noqa: BLE001
                        _log("临时 Agent 同步异常：%s" % e)
                        ok, code = False, 0
                    if ok:
                        backoff = 2.0
                        self._next_sync_mono = time.monotonic() + float(self.interval)
                        if not self._online_printed:
                            print("%s host_id=%s instance_id=%s" % (ONLINE_MARK, self.host_id, self.instance_id), flush=True)
                            self._online_printed = True
                    elif code == 401:
                        _log("临时 Agent 令牌已失效（401），结束运行")
                        auth_failed = True
                        break
                    else:
                        self._next_sync_mono = time.monotonic() + backoff
                        backoff = min(30.0, backoff * 2.0)
        finally:
            remote_stop = self._remote_stop.is_set()
            self._shutdown(remote_stop=remote_stop, auth_failed=auth_failed)
        return 0


def build_ephemeral_parser(ap: Optional[argparse.ArgumentParser] = None) -> argparse.ArgumentParser:
    """构造临时 Agent 统一 worker 模式参数解析器（labmon_agent ephemeral 与 labmon colab launch worker 共用，唯一定义）。"""
    p = ap if ap is not None else argparse.ArgumentParser(
        prog="labmon_agent ephemeral",
        description="在 Colab 等临时实例内以临时出站 Agent 模式运行统一 labmon/worker/",
        allow_abbrev=False,
    )
    p.add_argument("--url", "--server", dest="url", default=None, help="看板公网/边缘入口地址（多个地址逗号分隔；缺省读 LABMON_URL）")
    p.add_argument("--project", required=True, help="项目 id（与 monitor.toml 一致）")
    p.add_argument("--host-id", "--host", dest="host_id", required=True, help="临时主机标识（不能与 hosts.toml 重名）")
    p.add_argument("--token", default=None, help="project 令牌（缺省读 LABMON_TOKEN；注册换取临时 Agent 令牌后即刻抹除）")
    p.add_argument("--agent-token", default=None, help="可选：已预先颁发的临时 Agent 令牌（lma_...）")
    p.add_argument("--instance-id", default=None, help="本次实例唯一标识（缺省自动生成）")
    p.add_argument("--label", default=None, help="页面显示名")
    p.add_argument("--ca", default=None, help="自定义服务端 CA 证书路径（缺省读 LABMON_CA）")
    p.add_argument("--tls-server-name", default=os.environ.get("LABMON_TLS_SERVER_NAME") or None, help="可选 HTTPS SNI / 证书校验主机名")
    p.add_argument("--worker-dir", default=None, help="容器本地盘工作根目录（缺省 /tmp/labmon/<host-id>，绝不放 Drive FUSE）")
    p.add_argument("--worker-home", default=None, help="容器本地盘 worker 目录（缺省 <worker-dir>/labmon）")
    p.add_argument("--python", default=None, help="启动 worker 与探针使用的 Python 路径")
    p.add_argument("--interval", type=int, default=DEFAULT_INTERVAL, help="状态同步间隔秒数（默认 15）")
    p.add_argument("--ttl", type=int, default=DEFAULT_EPHEMERAL_TTL, help="服务端失联超时秒数（90–600，默认 180）")
    p.add_argument("--started-at", type=float, default=None, help="实例启动 Unix 时间戳（缺省自动取当前时刻）")
    p.add_argument("--accel", default=None, help="硬件规格标签（如 T4 / L4 / A100，缺省自动探测）")
    p.add_argument("--cu-rate", type=float, default=None, help="可选估算 CU/hr 消耗速率")
    p.add_argument("--drive-root", default=None, help="可选 Google Drive 根目录（仅只读 statvfs 上报余量）")
    p.add_argument("--artifact-dir", default=None, help="可选产物落盘目录（用于 S8 落盘位置与失联恢复提示）")
    p.add_argument("--jobs", default=None, help="可选初始任务清单路径（启动后自动经 worker add 登记，支持 par=/after=/gang=/vram= 全部语法）")
    p.add_argument("--root", default=None, help="可选项目工作目录（供 --jobs 相对路径与 $LABMON_PROJ 使用）")
    p.add_argument("--par", type=int, default=None, help="可选覆盖初始 --jobs 清单的并行度 par=N")
    p.add_argument("--unassign", action="store_true", help="队列任务全部跑完后自动调用 google.colab.runtime.unassign() 释放计费实例")
    p.add_argument("--unassign-delay", type=float, default=0.0, help="任务全部结束后延迟释放的宽限秒数（>0 隐含 --unassign；远程 stop 跳过延迟）")
    p.add_argument("--fail-grace", type=float, default=0.0, help="有任务失败时的热停保修秒数（>0 隐含超时自动释放；保修期内可 queue retry 续跑）")
    p.add_argument("--keep-vm", action="store_true", help="队列跑完后不立刻释放，进入交棒待命态等待新 queue add / worker add")
    p.add_argument("--handover-grace", type=float, default=DEFAULT_HANDOVER_GRACE, help="--keep-vm 交棒待命超时秒数（默认 600）")
    p.add_argument("--grace", type=float, default=DEFAULT_STOP_GRACE, help="收到远程停止指令后等待在跑任务优雅退出的宽限秒数（默认 15）")
    p.add_argument("--worker-tick", type=float, default=None, help="可选覆盖 worker tick 周期秒数（缺省 10）")
    return p


# ---------------- 常驻安装/卸载（macOS launchd / Linux systemd --user / Windows Task Scheduler） ----------------
HOST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_WIN_SID_RE = re.compile(r"^S-\d+(?:-\d+)+$")
# 与 labmon.dist.resolve_fixed 同一口径：解析 Windows 固定命令入口（labmon.exe / .labmon-target / 历史回退 labmon.cmd）
_LABMON_CMD_RE = re.compile(r'"([^"]+(?:labmon(?:\.exe)?))"', re.IGNORECASE)
_WIN_TARGET_MARK = ".labmon-target"


def _validate_host_id(host_id: str) -> str:
    hid = str(host_id or "").strip()
    if not HOST_ID_RE.match(hid):
        raise ValueError("主机 id 格式不合法：%r（仅允许字母、数字、_、.、-，且以字母或数字开头，长度 1–64）" % (host_id,))
    return hid


def _token_file_path(host_id: str) -> str:
    return _expand(os.path.join("~/.config/labmon", "agent-%s.token" % host_id))


def _agent_state_dir() -> str:
    return _expand("~/.local/state/labmon")


def _pid_file_path(host_id: str) -> str:
    return os.path.join(_agent_state_dir(), "agent-%s.pid" % host_id)


def _stop_file_path(host_id: str) -> str:
    return os.path.join(_agent_state_dir(), "agent-%s.stop" % host_id)


def _default_log_file_path(host_id: str) -> str:
    return os.path.join(_agent_state_dir(), "agent-%s.log" % host_id)


def _read_pid_info(path: str) -> Optional[Dict[str, Any]]:
    """读取 agent-<hid>.pid 元数据（兼容纯数字与 JSON，保留 host / t / proc_start 供防 PID 复用核验）。"""
    if not os.path.isfile(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = fh.read().strip()
    except OSError:
        return None
    if not raw:
        return None
    if raw.isdigit():
        val = int(raw)
        return {"pid": val, "host": None, "t": None, "proc_start": None} if val > 0 else None
    try:
        obj = json.loads(raw)
        if isinstance(obj, dict) and isinstance(obj.get("pid"), int) and obj["pid"] > 0:
            ps = obj.get("proc_start")
            ts = obj.get("t")
            return {
                "pid": int(obj["pid"]),
                "host": str(obj["host"]) if obj.get("host") else None,
                "t": float(ts) if isinstance(ts, (int, float)) else None,
                "proc_start": int(ps) if isinstance(ps, (int, float)) else None,
            }
    except ValueError:
        pass
    return None


def _read_pid_file(path: str) -> Optional[int]:
    info = _read_pid_info(path)
    return int(info["pid"]) if info else None


def _stop_file_matches(path: str, my_pid: int, started_at: float) -> bool:
    if not os.path.isfile(path):
        return False
    try:
        with open(path, "r", encoding="utf-8") as fh:
            raw = fh.read().strip()
    except OSError:
        return False
    if raw.isdigit():
        return int(raw) == my_pid
    if raw:
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                if isinstance(obj.get("pid"), int):
                    return int(obj["pid"]) == my_pid
                if isinstance(obj.get("t"), (int, float)):
                    return float(obj["t"]) >= started_at - 1.0
        except ValueError:
            pass
    try:
        return os.path.getmtime(path) >= started_at - 1.0
    except OSError:
        return False


def _has_parent_guard_env(env: Optional[Dict[str, str]] = None) -> bool:
    """快速判断是否设置了任意测试守卫环境变量（生产未设时零模块加载与零系统调用）。"""
    src = os.environ if env is None else env
    return bool((src.get("LABMON_PARENT_PID") or "").strip() or (src.get("LABMON_MAX_LIFE_S") or "").strip())


def _parent_guard_from_env(worker_home: Optional[str] = None, env: Optional[Dict[str, str]] = None, now: Optional[float] = None) -> Optional[dict]:
    """解析测试显式注入的父进程存活与最长存活守卫：严格委托唯一实现 worker.osutil.parent_guard_from_env，不维护第二份规则。"""
    osutil = _load_worker_osutil(worker_home)
    if osutil is not None and hasattr(osutil, "parent_guard_from_env"):
        try:
            return osutil.parent_guard_from_env(env=env, now=now)
        except Exception:  # noqa: BLE001
            return None
    return None


def _parent_guard_reason(guard: Optional[dict], worker_home: Optional[str] = None, now: Optional[float] = None) -> Optional[str]:
    """检测测试守卫是否触发退出：严格委托唯一实现 worker.osutil.parent_guard_reason，不维护第二份规则。"""
    if not guard:
        return None
    osutil = _load_worker_osutil(worker_home)
    if osutil is not None and hasattr(osutil, "parent_guard_reason"):
        try:
            return osutil.parent_guard_reason(guard, now=now)
        except Exception:  # noqa: BLE001
            return None
    return None


def _poll_parent_guard(guard_box: List[Optional[dict]], worker_home: Optional[str], start_mono: float) -> Optional[str]:
    """若共享 worker.osutil 在启动后（如 ensure_bundle 落盘）才就绪，则以最初启动单调时刻 start_mono 补建守卫并检查退出条件。"""
    g = guard_box[0]
    if g is None:
        if not _has_parent_guard_env():
            return None
        g = _parent_guard_from_env(worker_home, now=start_mono)
        if g is None:
            return None
        guard_box[0] = g
    return _parent_guard_reason(g, worker_home)


def _pid_alive(pid: int, worker_home: Optional[str] = None) -> bool:
    """检查单个 PID 是否存活：优先复用唯一实现 worker.osutil.is_pid_alive，仅独立单文件无共享模块时薄兜底。"""
    if not isinstance(pid, int) or pid <= 0:
        return False
    osutil = _load_worker_osutil(worker_home)
    if osutil is not None and hasattr(osutil, "is_pid_alive"):
        try:
            return bool(osutil.is_pid_alive(pid))
        except Exception:  # noqa: BLE001
            pass
    if os.name == "nt":
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(0x1000, False, int(pid))  # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return False
            try:
                code = ctypes.c_ulong(0)
                if k32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return code.value == 259  # STILL_ACTIVE
                return False
            finally:
                k32.CloseHandle(h)
        except Exception:  # noqa: BLE001
            return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _win_proc_start(pid: int, worker_home: Optional[str] = None) -> Optional[int]:
    """获取 Windows 进程创建时刻（整型 epoch 秒）：优先复用唯一实现 worker.osutil.win_proc_start，无共享模块时薄兜底。"""
    if not isinstance(pid, int) or pid <= 0:
        return None
    osutil = _load_worker_osutil(worker_home)
    if osutil is not None and hasattr(osutil, "win_proc_start"):
        try:
            return osutil.win_proc_start(pid)
        except Exception:  # noqa: BLE001
            pass
    if os.name != "nt":
        return None
    try:
        import ctypes

        class _FT(ctypes.Structure):
            _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]

        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, int(pid))
        if not h:
            return None
        try:
            ct, et, kt, ut = _FT(), _FT(), _FT(), _FT()
            if not k32.GetProcessTimes(ctypes.c_void_p(h), ctypes.byref(ct), ctypes.byref(et), ctypes.byref(kt), ctypes.byref(ut)):
                return None
            v = (int(ct.dwHighDateTime) << 32) | int(ct.dwLowDateTime)
            diff = 116444736000000000
            if v <= diff:
                return None
            return int((v - diff) // 10000000)
        finally:
            k32.CloseHandle(ctypes.c_void_p(h))
    except Exception:  # noqa: BLE001
        return None


def _win_proc_cmdline(pid: int, worker_home: Optional[str] = None) -> str:
    """获取 Windows 进程命令行或可执行路径：优先复用唯一实现 worker.osutil.win_cmdline，无共享模块时回退 QueryFullProcessImageNameW。"""
    if not isinstance(pid, int) or pid <= 0:
        return ""
    osutil = _load_worker_osutil(worker_home)
    if osutil is not None and hasattr(osutil, "win_cmdline"):
        try:
            return str(osutil.win_cmdline(pid) or "")
        except Exception:  # noqa: BLE001
            pass
    if os.name != "nt":
        return ""
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        h = k32.OpenProcess(0x1000, False, int(pid))
        if not h:
            return ""
        try:
            buf = ctypes.create_unicode_buffer(1024)
            sz = ctypes.c_uint32(len(buf))
            if k32.QueryFullProcessImageNameW(ctypes.c_void_p(h), 0, buf, ctypes.byref(sz)):
                return str(buf.value or "")
        finally:
            k32.CloseHandle(ctypes.c_void_p(h))
    except Exception:  # noqa: BLE001
        pass
    return ""


def _verify_win_agent_pid(info: Optional[Dict[str, Any]], host_id: str, worker_home: Optional[str] = None) -> bool:
    """强杀/停止前核实 PID 仍属于目标 host_id 的 Agent 实例（防崩溃/重启后 PID 复用误杀训练任务或其他程序，fail-closed）：
    1. host 字段（若存在）必须匹配；
    2. 进程必须存活；
    3. 进程创建时间（GetProcessTimes）必须与记录的 proc_start（误差 <=5s）或写入时刻 t 吻合；
    4. 进程命令行/映像名必须属于该 Agent 实例（完整命令行匹配 labmon_agent/agent-launcher-<hid> 与 host_id；
       回退为仅可执行路径时至少须为 python.exe / pythonw.exe）。"""
    if not isinstance(info, dict):
        return False
    pid = info.get("pid")
    if not isinstance(pid, int) or pid <= 0:
        return False
    if info.get("host") and str(info["host"]) != str(host_id):
        return False
    if not _pid_alive(pid, worker_home):
        return False
    cur_start = _win_proc_start(pid, worker_home)
    if cur_start is None:
        return False
    rec_start = info.get("proc_start")
    rec_t = info.get("t")
    if isinstance(rec_start, (int, float)):
        if abs(int(cur_start) - int(rec_start)) > 5:
            return False
    elif isinstance(rec_t, (int, float)):
        if cur_start > float(rec_t) + 15.0 or (float(rec_t) - cur_start) > 300.0:
            return False
    else:
        return False
    cmd = _win_proc_cmdline(pid, worker_home).strip()
    if not cmd:
        return False
    cmd_low = cmd.lower()
    hid_low = str(host_id).lower()
    launcher_tag = ("agent-launcher-%s" % hid_low)
    # 若因跨位宽仅回退拿到纯可执行文件路径（无任何命令行参数），须为单个 python.exe / pythonw.exe 映像路径
    stripped_path = cmd.strip('"')
    norm_low = stripped_path.replace("\\", "/").lower()
    is_plain_py_image = (
        '"' not in stripped_path
        and " -" not in stripped_path
        and " /" not in stripped_path
        and norm_low.count(".exe") == 1
        and os.path.basename(norm_low) in ("python.exe", "pythonw.exe")
    )
    if is_plain_py_image:
        return True
    has_agent_entry = ("labmon_agent" in cmd_low) or (launcher_tag in cmd_low)
    has_host = bool(re.search(r"(?:^|[\s=\"'\\/-])%s(?:$|[\s\"'.])" % re.escape(hid_low), cmd_low))
    return has_agent_entry and has_host


def _norm_python_arg(py_arg: str) -> str:
    """规范化用户显式传入的 --python 参数：路径/波浪号绝对化，纯命令名（如 python3.11）原样保留。"""
    raw = str(py_arg).strip()
    if not raw:
        return raw
    if raw.startswith("~") or os.path.sep in raw or (os.path.altsep and os.path.altsep in raw) or (len(raw) >= 2 and raw[1] == ":"):
        return _expand(raw)
    return raw


def _win_dist_root() -> str:
    """Windows 客户端安装根目录（与 labmon.dist._data_root 同口径）。"""
    if os.environ.get("XDG_DATA_HOME"):
        return _expand(os.path.join(os.environ["XDG_DATA_HOME"], "labmon"))
    base = os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), "AppData", "Local")
    return _expand(os.path.join(base, "labmon"))


def _win_launcher_path(host_id: str) -> str:
    return os.path.join(_win_dist_root(), "agent-launcher-%s.py" % host_id)


def _stable_agent_script_path() -> str:
    return _expand(os.path.join("~/.local/share/labmon", "labmon_agent.py"))


def _win_task_name(host_id: str) -> str:
    return "labmon-agent-%s" % host_id


def _is_in_dist_versions(script_path: str, dist_root: Optional[str] = None) -> bool:
    root = dist_root or _win_dist_root()
    ver_dir = os.path.abspath(os.path.join(root, "versions")).replace("\\", "/").rstrip("/").lower() + "/"
    scr = os.path.abspath(script_path).replace("\\", "/").lower()
    return scr.startswith(ver_dir)


def _agent_path_from_fixed_exe(exe_raw: str) -> Optional[str]:
    """从 versions/<commit>/{Scripts,bin}/labmon(.exe) 路径定位同版本 labmon_agent.py。"""
    raw = str(exe_raw or "").strip()
    if not raw:
        return None
    if "\\" in raw and "/" not in raw and os.name != "nt":
        # 兼容在 POSIX 离线测试中读取含反斜杠的模拟路径
        parts = [p for p in raw.rstrip("\\").split("\\")]
        venv_dir = "\\".join(parts[:-2]) if len(parts) > 2 else ""
    else:
        venv_dir = os.path.dirname(os.path.dirname(os.path.abspath(raw)))
    if not venv_dir:
        return None
    cand = os.path.join(venv_dir, "Lib", "site-packages", "labmon", "labmon_agent.py")
    if os.path.isfile(cand):
        return cand
    # 兼容非常规 POSIX 样式测试布局
    lib_dir = os.path.join(venv_dir, "lib")
    if os.path.isdir(lib_dir):
        try:
            for nm in sorted(os.listdir(lib_dir)):
                if nm.startswith("python"):
                    c2 = os.path.join(lib_dir, nm, "site-packages", "labmon", "labmon_agent.py")
                    if os.path.isfile(c2):
                        return c2
        except OSError:
            pass
    return None


def _resolve_agent_from_dist_bin(bin_dir: str) -> Optional[str]:
    """解析 Windows 客户端固定入口目录（bin/）指向的最新版本 labmon_agent.py（与 dist._win_fixed_entry / dist.resolve_fixed 同口径）：
    优先解析原生 labmon.exe（软链或同目录 .labmon-target），兼容历史/回退 labmon.cmd。"""
    exe_p = os.path.join(bin_dir, "labmon.exe")
    if os.path.islink(exe_p):
        got = _agent_path_from_fixed_exe(os.path.realpath(exe_p))
        if got:
            return got
    if os.path.isfile(exe_p):
        mark = os.path.join(bin_dir, _WIN_TARGET_MARK)
        if os.path.isfile(mark):
            try:
                with open(mark, "r", encoding="utf-8", errors="ignore") as fh:
                    raw = fh.read().strip()
                if raw:
                    got = _agent_path_from_fixed_exe(raw)
                    if got:
                        return got
            except OSError:
                pass
    cmd_p = os.path.join(bin_dir, "labmon.cmd")
    if os.path.isfile(cmd_p):
        try:
            with open(cmd_p, "r", encoding="utf-8", errors="ignore") as fh:
                text = fh.read()
            m = _LABMON_CMD_RE.search(text)
            if m:
                got = _agent_path_from_fixed_exe(m.group(1))
                if got:
                    return got
        except OSError:
            pass
    return None


def _win_service_python(in_dist_venv: bool) -> str:
    """为 Windows Task Scheduler 选取无窗 pythonw.exe（缺省回退 python.exe）：
    - 客户端 versions/<commit> venv 安装场景优先取 sys.base_prefix 基础 Python，避免被 labmon update 清理或锁住旧 venv；
    - 独立单文件场景优先取 sys.executable 同目录 pythonw.exe。"""
    def _pick_dir(d: Optional[str]) -> Optional[str]:
        if not d:
            return None
        for name in ("pythonw.exe", "python.exe"):
            cand = os.path.join(d, name)
            if os.path.isfile(cand):
                return cand
        return None

    exe = sys.executable or "python.exe"
    if in_dist_venv:
        bp = getattr(sys, "base_prefix", None)
        for cand_dir in (bp, os.path.join(bp, "Scripts") if bp else None):
            found = _pick_dir(cand_dir)
            if found:
                return found
        real_dir = os.path.dirname(os.path.realpath(exe))
        found = _pick_dir(real_dir)
        if found:
            return found
    exe_dir = os.path.dirname(os.path.abspath(exe)) if exe else ""
    pyw = os.path.join(exe_dir, "pythonw.exe") if exe_dir else ""
    if pyw and os.path.isfile(pyw):
        return pyw
    return exe


def _build_win_launcher_source(bin_dir: str, fallback_script: str) -> str:
    """生成极薄纯标准库 Windows 稳定启动器：启动时动态解析 bin/ 固定入口（labmon.exe / .labmon-target / labmon.cmd）指向的最新版本 labmon_agent.py 并原地执行。"""
    tmpl = (
        '# -*- coding: utf-8 -*-\n'
        '"""labmon Windows 出站 Agent 稳定入口（跨 labmon update 动态解析最新版本）。"""\n'
        'import os\n'
        'import re\n'
        'import runpy\n'
        'import sys\n'
        '\n'
        'LABMON_BIN_DIR = __LABMON_BIN_DIR__\n'
        'FALLBACK_AGENT = __FALLBACK_AGENT__\n'
        '_CMD_RE = re.compile(r\'"([^"]+(?:labmon(?:\\.exe)?))"\', re.IGNORECASE)\n'
        '\n'
        '\n'
        'def _agent_from_exe(exe_raw):\n'
        '    if not exe_raw:\n'
        '        return None\n'
        '    venv_dir = os.path.dirname(os.path.dirname(os.path.abspath(exe_raw)))\n'
        '    cand = os.path.join(venv_dir, "Lib", "site-packages", "labmon", "labmon_agent.py")\n'
        '    if os.path.isfile(cand):\n'
        '        return cand\n'
        '    lib_dir = os.path.join(venv_dir, "lib")\n'
        '    if os.path.isdir(lib_dir):\n'
        '        for nm in sorted(os.listdir(lib_dir)):\n'
        '            if nm.startswith("python"):\n'
        '                c2 = os.path.join(lib_dir, nm, "site-packages", "labmon", "labmon_agent.py")\n'
        '                if os.path.isfile(c2):\n'
        '                    return c2\n'
        '    return None\n'
        '\n'
        '\n'
        'def _resolve_agent_script():\n'
        '    exe_p = os.path.join(LABMON_BIN_DIR, "labmon.exe")\n'
        '    if os.path.islink(exe_p):\n'
        '        got = _agent_from_exe(os.path.realpath(exe_p))\n'
        '        if got:\n'
        '            return got\n'
        '    if os.path.isfile(exe_p):\n'
        '        mark = os.path.join(LABMON_BIN_DIR, ".labmon-target")\n'
        '        if os.path.isfile(mark):\n'
        '            try:\n'
        '                with open(mark, "r", encoding="utf-8", errors="ignore") as fh:\n'
        '                    raw = fh.read().strip()\n'
        '                got = _agent_from_exe(raw)\n'
        '                if got:\n'
        '                    return got\n'
        '            except OSError:\n'
        '                pass\n'
        '    cmd_p = os.path.join(LABMON_BIN_DIR, "labmon.cmd")\n'
        '    if os.path.isfile(cmd_p):\n'
        '        try:\n'
        '            with open(cmd_p, "r", encoding="utf-8", errors="ignore") as fh:\n'
        '                text = fh.read()\n'
        '            m = _CMD_RE.search(text)\n'
        '            if m:\n'
        '                got = _agent_from_exe(m.group(1))\n'
        '                if got:\n'
        '                    return got\n'
        '        except OSError:\n'
        '            pass\n'
        '    if os.path.isfile(FALLBACK_AGENT):\n'
        '        return FALLBACK_AGENT\n'
        '    return None\n'
        '\n'
        '\n'
        'def _main():\n'
        '    target = _resolve_agent_script()\n'
        '    if not target:\n'
        '        log_p = None\n'
        '        for i, a in enumerate(sys.argv[1:]):\n'
        '            if a == "--log-file" and i + 2 < len(sys.argv):\n'
        '                log_p = sys.argv[i + 2]\n'
        '                break\n'
        '        msg = "[labmon-agent] 无法定位最新版本 labmon_agent.py（未找到 %s 或 %s）\\n" % (LABMON_BIN_DIR, FALLBACK_AGENT)\n'
        '        if log_p:\n'
        '            try:\n'
        '                parent = os.path.dirname(log_p)\n'
        '                if parent:\n'
        '                    os.makedirs(parent, exist_ok=True)\n'
        '                with open(log_p, "a", encoding="utf-8") as fh:\n'
        '                    fh.write(msg)\n'
        '            except OSError:\n'
        '                pass\n'
        '        elif sys.stderr is not None:\n'
        '            sys.stderr.write(msg)\n'
        '        raise SystemExit(1)\n'
        '    sys.argv = [target] + sys.argv[1:]\n'
        '    runpy.run_path(target, run_name="__main__")\n'
        '\n'
        '\n'
        'if __name__ == "__main__":\n'
        '    _main()\n'
    )
    return (
        tmpl.replace("__LABMON_BIN_DIR__", json.dumps(bin_dir, ensure_ascii=False))
            .replace("__FALLBACK_AGENT__", json.dumps(fallback_script, ensure_ascii=False))
    )


def _decode_win_output(raw: Any) -> str:
    """解码 Windows 原生系统工具输出（不受 PYTHONUTF8 控制，兼容 UTF-8 / 系统代码页 / mbcs / gbk）。"""
    if raw is None:
        return ""
    if isinstance(raw, str):
        return raw
    if not isinstance(raw, (bytes, bytearray)):
        return str(raw)
    data = bytes(raw)
    tried: List[str] = []
    pref: Optional[str] = None
    try:
        pref = locale.getpreferredencoding(False)
    except Exception:  # noqa: BLE001
        pref = None
    for enc in ("utf-8", pref, "mbcs", "gbk"):
        if not enc:
            continue
        key = enc.lower()
        if key in tried:
            continue
        tried.append(key)
        try:
            return data.decode(enc)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("utf-8", errors="replace")


def _run_win_cmd(argv: List[str], *, timeout: int = 30) -> Tuple[int, str, str]:
    """统一执行 Windows 原生系统工具（whoami/icacls/schtasks/taskkill）并按系统代码页安全解码输出。"""
    r = subprocess.run(
        argv,
        capture_output=True,
        timeout=timeout,
        shell=False,
        **_no_window_kwargs(),
    )
    return r.returncode, _decode_win_output(r.stdout), _decode_win_output(r.stderr)


def _win_env_account() -> Optional[str]:
    """通过宽字符 Unicode 环境变量读取当前 Windows 账号名（无控制台代码页乱码风险）。"""
    uname = (os.environ.get("USERNAME") or "").strip()
    dom = (os.environ.get("USERDOMAIN") or os.environ.get("COMPUTERNAME") or "").strip()
    if uname:
        return "%s\\%s" % (dom, uname) if dom else uname
    return None


def _win_current_user() -> Tuple[Optional[str], Optional[str]]:
    """解析当前 Windows 账号名（DOMAIN\\User）与纯 ASCII SID；兼容中文用户名与非 UTF-8 代码页（绝不返回含 \\ufffd 的损坏账号名）。"""
    acct: Optional[str] = None
    sid: Optional[str] = None
    try:
        rc, out, _ = _run_win_cmd(["whoami", "/user", "/fo", "csv", "/nh"], timeout=10)
        if rc == 0 and out.strip():
            rows = list(csv.reader(io.StringIO(out.strip())))
            if rows and len(rows[0]) >= 2:
                cand_acct = rows[0][0].strip() or None
                cand_sid = rows[0][1].strip() or None
                if cand_sid and _WIN_SID_RE.match(cand_sid):
                    sid = cand_sid
                if cand_acct and "\ufffd" not in cand_acct:
                    acct = cand_acct
    except (OSError, subprocess.SubprocessError):
        pass
    if acct is None and sid is None:
        try:
            rc2, out2, _ = _run_win_cmd(["whoami"], timeout=10)
            if rc2 == 0 and out2.strip():
                cand = out2.strip().splitlines()[0].strip()
                if cand and "\ufffd" not in cand:
                    acct = cand
        except (OSError, subprocess.SubprocessError):
            pass
    if acct is None:
        acct = _win_env_account()
    return acct, sid


def _secure_win_file(path: str) -> None:
    """在 Windows 上用 icacls 收紧令牌文件 NTFS ACL：移除继承，仅允许当前用户访问（优先纯 ASCII SID）。"""
    acct, sid = _win_current_user()
    principal = ("*" + sid) if sid else acct
    if not principal:
        raise RuntimeError("无法识别当前 Windows 用户名，未能收紧令牌文件 NTFS 权限")
    rc, out, err = _run_win_cmd(["icacls", path, "/inheritance:r", "/grant:r", "%s:(F)" % principal], timeout=15)
    if rc != 0:
        raise RuntimeError(
            "收紧令牌文件 NTFS 权限失败（icacls 退出码 %d）：%s"
            % (rc, (err or out).strip())
        )


def _build_win_task_xml(
    host_id: str,
    python_exe: str,
    args: List[str],
    work_dir: str,
    *,
    user_id: Optional[str] = None,
    at_startup: bool = False,
) -> str:
    """构造 Windows Task Scheduler v1.2 XML（UTF-16 声明）：
    - 默认 AtLogOn（InteractiveToken / LeastPrivilege，免提权）；
    - 可选 at_startup（BootTrigger / S4U / HighestAvailable，当前用户无人登录开机自启，需提权）；
    - PT0S 永不超时、异常退出每 1 分钟重试最多 999 次、电池不中断、IgnoreNew 防重复实例；
    - 直接以 pythonw.exe（回退 python.exe）启动，无 .vbs / wscript.exe。"""
    args_str = subprocess.list2cmdline(args)
    if at_startup:
        trigger_xml = "    <BootTrigger>\n      <Enabled>true</Enabled>\n    </BootTrigger>"
        logon_type = "S4U"
        run_level = "HighestAvailable"
    else:
        uid_line = ("\n      <UserId>%s</UserId>" % _xml_escape(user_id)) if user_id else ""
        trigger_xml = "    <LogonTrigger>\n      <Enabled>true</Enabled>%s\n    </LogonTrigger>" % uid_line
        logon_type = "InteractiveToken"
        run_level = "LeastPrivilege"
    principal_uid = ("      <UserId>%s</UserId>\n" % _xml_escape(user_id)) if user_id else ""
    desc = "labmon 出站 HTTPS Agent（主机 %s）" % host_id
    return (
        '<?xml version="1.0" encoding="UTF-16"?>\n'
        '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
        '  <RegistrationInfo>\n'
        '    <Description>%s</Description>\n'
        '  </RegistrationInfo>\n'
        '  <Triggers>\n'
        '%s\n'
        '  </Triggers>\n'
        '  <Principals>\n'
        '    <Principal id="Author">\n'
        '%s'
        '      <LogonType>%s</LogonType>\n'
        '      <RunLevel>%s</RunLevel>\n'
        '    </Principal>\n'
        '  </Principals>\n'
        '  <Settings>\n'
        '    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>\n'
        '    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>\n'
        '    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>\n'
        '    <AllowHardTerminate>true</AllowHardTerminate>\n'
        '    <StartWhenAvailable>true</StartWhenAvailable>\n'
        '    <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>\n'
        '    <IdleSettings>\n'
        '      <StopOnIdleEnd>false</StopOnIdleEnd>\n'
        '      <RestartOnIdle>false</RestartOnIdle>\n'
        '    </IdleSettings>\n'
        '    <AllowStartOnDemand>true</AllowStartOnDemand>\n'
        '    <Enabled>true</Enabled>\n'
        '    <Hidden>false</Hidden>\n'
        '    <RunOnlyIfIdle>false</RunOnlyIfIdle>\n'
        '    <WakeToRun>false</WakeToRun>\n'
        '    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>\n'
        '    <Priority>7</Priority>\n'
        '    <RestartOnFailure>\n'
        '      <Interval>PT1M</Interval>\n'
        '      <Count>999</Count>\n'
        '    </RestartOnFailure>\n'
        '  </Settings>\n'
        '  <Actions Context="Author">\n'
        '    <Exec>\n'
        '      <Command>%s</Command>\n'
        '      <Arguments>%s</Arguments>\n'
        '      <WorkingDirectory>%s</WorkingDirectory>\n'
        '    </Exec>\n'
        '  </Actions>\n'
        '</Task>\n'
    ) % (
        _xml_escape(desc),
        trigger_xml,
        principal_uid,
        logon_type,
        run_level,
        _xml_escape(python_exe),
        _xml_escape(args_str),
        _xml_escape(work_dir),
    )


def _stop_win_agent(host_id: str, task_name: str, *, wait_s: float = 5.0, worker_home: Optional[str] = None) -> None:
    """优雅停止 Windows 上正在运行的 labmon-agent-<host_id> 进程（强杀前严格核验进程创建时间与身份，绝不误杀 PID 复用的无关进程或在跑任务）。"""
    pid_file = _pid_file_path(host_id)
    stop_file = _stop_file_path(host_id)
    info = _read_pid_info(pid_file)
    pid = int(info["pid"]) if info else None
    if info is not None and _verify_win_agent_pid(info, host_id, worker_home):
        try:
            _write_atomic(stop_file, json.dumps({"pid": pid, "t": time.time()}))
        except OSError:
            pass
        deadline = time.monotonic() + max(0.0, float(wait_s))
        while time.monotonic() < deadline:
            if not _verify_win_agent_pid(info, host_id, worker_home):
                break
            time.sleep(0.2)
    try:
        _run_win_cmd(["schtasks", "/End", "/TN", task_name], timeout=15)
    except (OSError, subprocess.SubprocessError):
        pass
    # 强杀前二次复核 PID 身份与创建时间，防止等待/schtasks /End 间隙 PID 复用或陈旧记录误杀其他进程
    if info is not None and _verify_win_agent_pid(info, host_id, worker_home):
        try:
            # 仅结束已核验的 Agent 自身 PID，严禁加 /T 避免误杀已独立进程组运行的 worker 与训练子进程
            _run_win_cmd(["taskkill", "/PID", str(pid), "/F"], timeout=15)
        except (OSError, subprocess.SubprocessError):
            pass
    for fp in (stop_file, pid_file):
        try:
            if os.path.isfile(fp):
                os.unlink(fp)
        except OSError:
            pass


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
    hid = _validate_host_id(args.host)
    tok = _resolve_token(args.token, args.token_file, hid)
    tf = _token_file_path(hid)
    _write_atomic(tf, tok + "\n", mode=0o600)
    if sys.platform == "win32":
        _secure_win_file(tf)
    script = os.path.abspath(__file__)
    py = sys.executable or "python3"
    data_root = _expand(args.data_root)
    run_args = [
        "run", "--url", args.url, "--host", hid, "--token-file", tf,
        "--data-root", data_root, "--interval", str(args.interval),
    ]
    worker_home = getattr(args, "worker_home", None)
    if worker_home and str(worker_home).strip():
        run_args.extend(["--worker-home", _expand(worker_home)])
    py_arg = getattr(args, "python", None)
    if py_arg and str(py_arg).strip():
        run_args.extend(["--python", _norm_python_arg(py_arg)])
    if args.ca:
        run_args.extend(["--ca", _expand(args.ca)])
    tls_sni = _validate_tls_server_name(getattr(args, "tls_server_name", None))
    if tls_sni:
        run_args.extend(["--tls-server-name", tls_sni])
    explicit_log = getattr(args, "log_file", None)
    log_dir = _agent_state_dir()
    os.makedirs(log_dir, exist_ok=True)
    log_file = _expand(explicit_log) if (explicit_log and str(explicit_log).strip()) else _default_log_file_path(hid)
    log_parent = os.path.dirname(log_file)
    if log_parent:
        os.makedirs(log_parent, exist_ok=True)
    argv = [py, script] + list(run_args)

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
        if explicit_log and str(explicit_log).strip():
            argv.extend(["--log-file", log_file])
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

    if sys.platform == "win32":
        task_name = _win_task_name(hid)
        at_startup = bool(getattr(args, "at_startup", False))
        dist_root = _win_dist_root()
        dist_bin = os.path.join(dist_root, "bin")
        stable_script = _stable_agent_script_path()
        in_dist = _is_in_dist_versions(script, dist_root)
        if in_dist:
            launcher = _win_launcher_path(hid)
            _write_atomic(launcher, _build_win_launcher_source(dist_bin, stable_script))
            entry_script = launcher
            py_exe = _win_service_python(True)
        else:
            if os.path.normcase(os.path.abspath(script)) != os.path.normcase(os.path.abspath(stable_script)):
                with open(script, "r", encoding="utf-8") as sfh:
                    _write_atomic(stable_script, sfh.read())
            entry_script = stable_script
            py_exe = _win_service_python(False)
        os.makedirs(data_root, exist_ok=True)
        win_run_args = [entry_script] + list(run_args) + ["--log-file", log_file]
        acct, sid = _win_current_user()
        # Task Scheduler XML <UserId> 优先写纯 ASCII SID（微软 Schema 官方支持且免疫中文用户名/非 UTF-8 代码页乱码）
        task_user = sid or acct
        xml_text = _build_win_task_xml(
            hid, py_exe, win_run_args, data_root,
            user_id=task_user, at_startup=at_startup,
        )
        # 重装前先停掉旧实例，防止 IgnoreNew 挡住新令牌与新配置生效
        eff_wh = _expand(worker_home) if (worker_home and str(worker_home).strip()) else os.path.join(data_root, "labmon")
        _stop_win_agent(hid, task_name, worker_home=eff_wh)
        tmp_xml = os.path.join(log_dir, ".task-%s.%d.xml" % (hid, os.getpid()))
        try:
            with open(tmp_xml, "w", encoding="utf-16") as xfh:
                xfh.write(xml_text)
            rc_cr, out_cr, err_cr = _run_win_cmd(["schtasks", "/Create", "/TN", task_name, "/XML", tmp_xml, "/F"], timeout=30)
            if rc_cr != 0:
                detail = (err_cr or out_cr).strip()
                if at_startup:
                    _log("schtasks 注册开机自启（--at-startup / S4U）任务失败，请以管理员身份运行终端后重试：%s" % detail)
                else:
                    _log("schtasks 注册计划任务失败：%s" % detail)
                return 1
        finally:
            try:
                if os.path.isfile(tmp_xml):
                    os.unlink(tmp_xml)
            except OSError:
                pass
        rc_run, out_run, err_run = _run_win_cmd(["schtasks", "/Run", "/TN", task_name], timeout=30)
        if rc_run != 0:
            _log("计划任务已注册但立即启动失败（%s）：%s" % (task_name, (err_run or out_run).strip()))
            return 1
        mode_desc = "开机自启（S4U）" if at_startup else "当前用户登录自启（免提权）"
        print("[labmon-agent] 已安装并启动 Windows 计划任务：%s（模式：%s，入口：%s，日志：%s）"
              % (task_name, mode_desc, entry_script, log_file))
        if not at_startup:
            print("[labmon-agent] 提示：默认仅在当前用户登录 Windows 后自启；如需无人登录开机自启，请以管理员身份运行并加 --at-startup。")
        return 0

    print("[labmon-agent] 当前平台（%s）请使用对应平台任务计划运行：%s" % (sys.platform, " ".join(argv)))
    return 0


def _uninstall_service(args: argparse.Namespace) -> int:
    hid = _validate_host_id(args.host)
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
    elif sys.platform == "win32":
        task_name = _win_task_name(hid)
        _stop_win_agent(hid, task_name)
        rc_del, _, _ = _run_win_cmd(["schtasks", "/Delete", "/TN", task_name, "/F"], timeout=30)
        if rc_del == 0:
            print("[labmon-agent] 已注销 Windows 计划任务：%s" % task_name)
        else:
            print("[labmon-agent] 未找到或已注销 Windows 计划任务：%s（跳过）" % task_name)
        launcher = _win_launcher_path(hid)
        if os.path.isfile(launcher):
            os.unlink(launcher)
            print("[labmon-agent] 已删除启动器：%s" % launcher)
    for fp in (_stop_file_path(hid), _pid_file_path(hid)):
        if os.path.isfile(fp):
            try:
                os.unlink(fp)
            except OSError:
                pass
    tf = _token_file_path(hid)
    if os.path.isfile(tf):
        os.unlink(tf)
        print("[labmon-agent] 已删除令牌文件：%s" % tf)
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="labmon_agent",
        description="labmon 出站 HTTPS Agent 客户端（免入站 SSH）",
        allow_abbrev=False,
    )
    sub = ap.add_subparsers(dest="cmd", required=True)

    for name, desc in (("run", "前台或守护模式运行 Agent"), ("install", "安装为本机常驻服务（macOS launchd / Linux systemd / Windows Task Scheduler）")):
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
        p.add_argument("--log-file", default=None, help="可选日志落盘文件路径（超 5 MiB 自动单份轮转，Windows 无窗模式自动启用）")
        if name == "run":
            p.add_argument("--once", action="store_true", help="仅同步一次并退出（用于连通测试）")
        elif name == "install":
            p.add_argument("--at-startup", action="store_true", help="仅 Windows：注册当前用户 S4U 开机自启任务（无人登录也可自启，需以管理员身份运行）")

    p_un = sub.add_parser("uninstall", help="卸载本机常驻 Agent 服务并清理令牌文件")
    p_un.add_argument("--host", required=True, help="host_id")

    p_eph = sub.add_parser(
        "ephemeral",
        help="在 Colab 等临时实例以临时出站 Agent 模式运行统一 labmon/worker/",
        allow_abbrev=False,
    )
    build_ephemeral_parser(p_eph)

    raw_argv = list(sys.argv[1:] if argv is None else argv)
    # 兼容 Windows 计划任务脚本（tools/win/install-worker-task.ps1）省略 run 子命令直接传 --host/--server 的写法
    if raw_argv and raw_argv[0] not in ("run", "install", "uninstall", "ephemeral", "-h", "--help"):
        raw_argv = ["run"] + raw_argv
    args = ap.parse_args(raw_argv)
    if args.cmd == "install":
        return _install_service(args)
    if args.cmd == "uninstall":
        return _uninstall_service(args)
    if args.cmd == "ephemeral":
        raw_url = (args.url or os.environ.get("LABMON_URL") or "").strip()
        if not raw_url:
            ap.error("缺少看板地址：请传 --url 或设置 LABMON_URL")
        urls = [u.strip() for u in raw_url.split(",") if u.strip()]
        ag_tok = (args.agent_token or os.environ.get("LABMON_AGENT_TOKEN") or "").strip() or None
        proj_tok = (args.token or os.environ.get("LABMON_TOKEN") or "").strip()
        if not ag_tok and not proj_tok:
            ap.error("缺少令牌：请传 --token / 设置 LABMON_TOKEN（或预颁发 --agent-token）")
        os.environ.pop("LABMON_AGENT_TOKEN", None)
        os.environ.pop("LABMON_TOKEN", None)
        eph_agent = EphemeralAgent(
            urls=urls,
            project=args.project,
            host_id=args.host_id,
            token=proj_tok,
            agent_token=ag_tok,
            instance_id=args.instance_id,
            label=args.label,
            ca_path=args.ca or os.environ.get("LABMON_CA") or None,
            worker_dir=args.worker_dir,
            worker_home=args.worker_home,
            python_bin=args.python,
            interval=args.interval,
            ttl_s=args.ttl,
            started_at=args.started_at,
            accel=args.accel,
            cu_rate=args.cu_rate,
            drive_root=args.drive_root,
            artifact_dir=args.artifact_dir,
            jobs_file=args.jobs,
            root_dir=args.root,
            par=args.par,
            unassign=bool(args.unassign),
            unassign_delay=args.unassign_delay,
            fail_grace=args.fail_grace,
            keep_vm=bool(args.keep_vm),
            handover_grace=args.handover_grace,
            grace_s=args.grace,
            worker_tick_s=args.worker_tick,
            tls_server_name=args.tls_server_name,
        )

        def _on_eph_sig(_signum, _frame):
            eph_agent.stop()

        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                signal.signal(sig, _on_eph_sig)
            except (ValueError, OSError):
                pass
        return eph_agent.run_ephemeral()

    prev_log_file, prev_log_max = _LOG_FILE, _LOG_MAX_BYTES
    if getattr(args, "log_file", None):
        _configure_log_file(args.log_file)
    try:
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
    except Exception as exc:
        if getattr(args, "log_file", None):
            _log("运行异常退出：%s" % exc)
        raise
    finally:
        if getattr(args, "log_file", None):
            _configure_log_file(prev_log_file, prev_log_max)


if __name__ == "__main__":
    raise SystemExit(main())

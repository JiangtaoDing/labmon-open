"""本机侧 Colab 中继上报 `labmon colab relay`（#577）：给只在内网、没有公网或边缘入口的看板用。

这里只做“本机拉取 + 经内网上报”这一层：
- 每轮在本机跑一次 `colab [--config P] exec [-s S] --timeout T`，经 stdin 把 labmon_ephemeral 里现成的函数
  （relay_probe 及其用到的采样、进程核对、日志增量读取）送进远端 kernel 跑一遍，取回一份 JSON；
- 取回的结果交给 labmon_ephemeral.EphemeralTracker：采样经注入的 _RemoteSampler，日志经 _LogTailer 按行解析，
  payload、滑窗与峰值、心跳重试、远程 stop、收尾与释放理由都只在 EphemeralTracker 一处；
- 上报经 client.call（本机 client.toml 与令牌、内网直连）；令牌不进 payload、不进 colab 命令行、不下发到远端；
- 远程 stop 时经 colab exec 调远端 relay_signal（与 attach 同一套核对与信号），释放实例改为本机 `colab stop`。
不做文件传输、代码同步或环境管理。
"""
from __future__ import annotations

import ast
import functools
import inspect
import json
import math
import os
import re
import signal
import subprocess
import sys
import threading
import time
import types
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from . import client
from . import ephemeral as EP
from . import labmon_ephemeral as LE
from .worker import pure as WP

_BEGIN_MARK = "__LABMON_RELAY_JSON_BEGIN__"
_END_MARK = "__LABMON_RELAY_JSON_END__"
_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")

DEFAULT_PROBE_TIMEOUT = 30.0
FIRST_PROBE_TIMEOUT_MIN = 45.0
FIRST_PROBE_RETRIES = 2
FIRST_PROBE_BACKOFF_S = (2.0, 4.0)
DEFAULT_MAX_PROBE_FAILS = 10
STOP_POLL_S = 1.0
MAX_LOG_CHUNK_BYTES = 64 * 1024
_RELAY_ENTRIES = ("relay_probe", "relay_signal")
_REMOTE_ENTRIES = _RELAY_ENTRIES + ("launch_detached", "launch_check")      # 后两个给 labmon colab launch / keepalive（#675，colab_launch.py）

Runner = Callable[[Sequence[str], float, Optional[str]], Tuple[int, str, str]]


class ProbeError(RuntimeError):
    """这一轮 colab exec 没拿到结果（连不上、超时、输出不全）。"""


def _code_names(code: types.CodeType) -> List[str]:
    out = list(code.co_names)
    for c in code.co_consts:
        if isinstance(c, types.CodeType):
            out.extend(_code_names(c))
    return out


def _default_names(src: str) -> List[str]:
    """参数缺省值里引用的名字（如 block=ATTACH_LOG_READ_CHUNK）：它们在定义时求值，不在函数体的 co_names 里。"""
    fn = ast.parse(src).body[0]
    assert isinstance(fn, ast.FunctionDef)
    exprs = list(fn.args.defaults) + [d for d in fn.args.kw_defaults if d is not None]
    return [n.id for e in exprs for n in ast.walk(e) if isinstance(n, ast.Name)]


def _strip_docstrings(src: str) -> str:
    """去掉文档字符串与注释，少送一半字节（每轮都要经 colab exec 送一遍）。"""
    tree = ast.parse(src)
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(node, (ast.FunctionDef, ast.ClassDef)) and body and isinstance(body[0], ast.Expr) \
                and isinstance(body[0].value, ast.Constant) and isinstance(body[0].value.value, str):
            node.body = body[1:] or [ast.Pass()]
    return ast.unparse(tree)


@functools.lru_cache(maxsize=None)
def remote_source(entries: Tuple[str, ...] = _RELAY_ENTRIES) -> str:
    """送到远端的源码：从 entries（缺省 relay_probe / relay_signal）出发，按引用自动收齐 labmon_ephemeral 里用到的函数、常量与模块。

    直接用 inspect.getsource 取现成实现，不另写一份；Python 3.8+ 标准库。
    """
    funcs: Dict[str, str] = {}
    consts: Dict[str, Any] = {}
    mods: set = set()

    def visit(name: str, *, prefer_mod: Any = None) -> None:
        if name in funcs or name in consts or name in mods:
            return
        if name in ("detect_started_at", "parse_phase"):
            obj = getattr(WP, name, None)
        elif prefer_mod is not None and hasattr(prefer_mod, name):
            obj = getattr(prefer_mod, name)
        else:
            obj = getattr(LE, name, None)
        if isinstance(obj, types.ModuleType):
            mods.add(name)
        elif inspect.isfunction(obj) and obj.__module__ in (LE.__name__, WP.__name__):
            raw = inspect.getsource(obj)
            funcs[name] = _strip_docstrings(raw)
            src_mod = WP if obj.__module__ == WP.__name__ else LE
            for n in _code_names(obj.__code__) + _default_names(raw):
                if src_mod is WP and isinstance(getattr(WP, n, None), types.ModuleType):
                    mods.add(n)
                else:
                    visit(n, prefer_mod=src_mod)
        elif isinstance(obj, (bool, int, float, str)) and name.isupper():
            consts[name] = obj
        elif isinstance(obj, re.Pattern) and name.isupper():      # 模块级预编译正则（如阶段行、进度行）按原样重编译
            consts[name] = obj
            mods.add("re")
        elif obj is not None and name not in ("Any", "Dict", "List", "Optional", "Sequence", "Tuple"):
            raise RuntimeError("远端源码不支持引用 {}（{}）".format(name, type(obj).__name__))

    for entry in entries:
        visit(entry)
    head = ["from __future__ import annotations"]
    head += ["import {}".format(m) for m in sorted(mods)]
    head += ["from typing import Any, Dict, List, Optional, Sequence, Tuple"]
    head += ["{} = re.compile({!r}, {})".format(k, v.pattern, int(v.flags)) if isinstance(v, re.Pattern) else "{} = {!r}".format(k, v)
             for k, v in sorted(consts.items())]
    return "\n".join(head) + "\n\n\n" + "\n\n".join(funcs[k] for k in sorted(funcs))


def build_remote_py_source(entry: str, args: Dict[str, Any]) -> str:
    """一次 colab exec 的 stdin：在私有命名空间里加载 entry 用到的那部分 remote_source 并调 entry(args)，结果夹在标记之间打印。

    全是 ASCII（非 ASCII 字符一律转义），不用 sys.argv，跑完删掉临时函数，不留在 kernel 的全局变量里。
    """
    if entry not in _REMOTE_ENTRIES:
        raise ValueError("未知的远端入口：{}".format(entry))
    return (
        "def _labmon_relay(src, entry, args):\n"
        "    import json\n"
        "    ns = {'__name__': '_labmon_relay'}\n"
        "    exec(compile(src, '<labmon-relay>', 'exec'), ns)\n"
        "    out = ns[entry](json.loads(args))\n"
        "    print(%r)\n"
        "    print(json.dumps(out, ensure_ascii=True))\n"
        "    print(%r)\n"
        "_labmon_relay(%s, %s, %s)\n"
        "del _labmon_relay\n"
    ) % (_BEGIN_MARK, _END_MARK, ascii(remote_source((entry,))), ascii(entry), ascii(json.dumps(args, ensure_ascii=True)))


def build_colab_argv(
    colab_bin: str,
    subcmd: str,
    *,
    colab_config: Optional[str] = None,
    server: Optional[str] = None,
    extra_args: Optional[Sequence[str]] = None,
) -> List[str]:
    """google-colab-cli 的参数：--config 是全局选项放子命令前，-s 是子命令选项放子命令后；不经 shell。"""
    argv = [colab_bin]
    if colab_config:
        argv.extend(["--config", colab_config])
    argv.append(subcmd)
    if server:
        argv.extend(["-s", server])
    if extra_args:
        argv.extend(extra_args)
    return argv


def parse_marked_json(text: str) -> Dict[str, Any]:
    """从 colab exec 输出里去掉 ANSI 与前后杂音，取标记之间的 JSON 对象。"""
    clean = _ANSI_RE.sub("", text or "")
    s_idx = clean.rfind(_BEGIN_MARK)
    if s_idx < 0:
        raise ProbeError("远端输出缺少结果标记：{}".format(clean.strip()[:240] or "（空输出）"))
    e_idx = clean.find(_END_MARK, s_idx + len(_BEGIN_MARK))
    if e_idx < 0:
        raise ProbeError("远端输出不完整（缺少结束标记）：{}".format(clean[s_idx:s_idx + 240]))
    try:
        obj = json.loads(clean[s_idx + len(_BEGIN_MARK):e_idx].strip())
    except ValueError as exc:
        raise ProbeError("远端 JSON 解析失败：{}".format(exc)) from exc
    if not isinstance(obj, dict):
        raise ProbeError("远端返回结果须为 JSON 对象")
    return obj


def _default_runner(argv: Sequence[str], timeout: float, stdin_text: Optional[str] = None) -> Tuple[int, str, str]:
    """在本机跑 colab CLI：去掉 LABMON_TOKEN / LABMON_AGENT_TOKEN 环境变量，代码走 stdin，UTF-8 读写。"""
    env = {k: v for k, v in os.environ.items() if k not in ("LABMON_TOKEN", "LABMON_AGENT_TOKEN")}
    env.setdefault("PYTHONIOENCODING", "utf-8")
    env.setdefault("PYTHONUTF8", "1")
    proc = subprocess.run(
        list(argv),
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=max(1.0, float(timeout)),
        env=env,
    )
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def exec_remote(
    runner: Runner,
    colab_bin: str,
    entry: str,
    args: Dict[str, Any],
    *,
    colab_config: Optional[str] = None,
    server: Optional[str] = None,
    timeout: float = DEFAULT_PROBE_TIMEOUT,
) -> Dict[str, Any]:
    """经一次短 `colab [--config P] exec [-s S] --timeout T` 在远端跑 labmon_ephemeral 的 entry(args)，取回 JSON（relay 与 launch 共用，#675）。"""
    argv = build_colab_argv(colab_bin, "exec", colab_config=colab_config, server=server, extra_args=["--timeout", "{:g}".format(timeout)])
    try:
        rc, out, err = runner(argv, timeout + 5.0, build_remote_py_source(entry, args))
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProbeError("colab exec 没跑成：{}".format(exc)) from exc
    combined = "\n".join(x for x in (out, err) if x)
    if rc != 0:
        raise ProbeError("colab exec 退出码 {}：{}".format(rc, _ANSI_RE.sub("", combined).strip()[:240] or "无输出"))
    return parse_marked_json(combined)


def post_via_client(url: str, token: str, payload: Dict[str, Any], timeout: float = LE.DEFAULT_PUSH_TIMEOUT) -> Tuple[int, Dict[str, Any]]:
    """EphemeralTracker 的 poster：经 client.call 内网直连 POST /api/ephemeral/push。

    url 是 tracker 轮到的那个 client.toml 入口（只发这一个，换入口与墙钟上限由 EphemeralTracker.heartbeat 管）；
    token 不用：私有 CA 与令牌由 client 从本机 client.toml / client.token 取。
    """
    try:
        return 200, client.call("POST", "/api/ephemeral/push", payload, timeout=max(0.5, float(timeout)), patience=0, only=url)
    except client.Failed as exc:
        return exc.code, exc.data if isinstance(exc.data, dict) else {"error": exc.msg}
    except client.Unreachable as exc:
        return 0, {"error": str(exc)}


class _RemoteSampler:
    """按 LocalSampler 的接口交出最近一次远端探测的结果；CPU 占用仍用 _CpuSampler 按远端单调时钟差分。"""

    def __init__(self, data: Dict[str, Any]) -> None:
        self._data: Dict[str, Any] = data
        self._cpu = LE._CpuSampler(raw=data.get("cpu") or {}, now_mono=data.get("mono"))
        self._cpu_pct: Optional[float] = None

    def update(self, data: Dict[str, Any]) -> None:
        self._data = data
        self._cpu_pct = self._cpu.sample(now_mono=data.get("mono"), raw=data.get("cpu") or {})

    def gpus(self) -> List[Dict[str, Any]]:
        return [dict(g) for g in self._data.get("gpus") or [] if isinstance(g, dict)]

    def cpu_pct(self) -> Optional[float]:
        return self._cpu_pct

    def cpu_count(self) -> Optional[float]:
        return self._data.get("cpu_count")

    def mem(self) -> Optional[Dict[str, float]]:
        m = self._data.get("mem")
        return dict(m) if isinstance(m, dict) else None

    def storage(self, drive_root: Optional[str], local_paths: Optional[List[str]]) -> List[Dict[str, Any]]:
        return [dict(s) for s in self._data.get("storage") or [] if isinstance(s, dict)]


def _log_result(data: Dict[str, Any]) -> Optional[Tuple[Tuple[int, int], int, bytes, bool]]:
    import base64
    raw = data.get("log")
    if not isinstance(raw, list) or len(raw) != 4:
        return None
    inode, off, b64, reset = raw
    return (int(inode[0]), int(inode[1])), int(off), base64.b64decode(b64 or ""), bool(reset)


def resolve_ttl_s(interval: float, probe_timeout: float, ttl_s: Optional[int] = None) -> int:
    """计算 relay 实际生效的 ttl_s（唯一实现）：显式传入时尊重用户值，缺省按 interval 与 probe_timeout 自动保底（上限 TTL_MAX）。"""
    if ttl_s is not None:
        return int(ttl_s)
    iv = max(5.0, float(interval))
    pt = max(1.0, float(probe_timeout))
    auto = int(math.ceil(3.0 * (iv + pt) + 30.0))
    return max(EP.TTL_DEFAULT, min(EP.TTL_MAX, auto))


class ColabRelay:
    """一台远端 Colab 的中继：每轮一次 colab exec 探测，结果交给 EphemeralTracker 上报。"""

    def __init__(
        self,
        *,
        colab_bin: str = "colab",
        colab_config: Optional[str] = None,
        server: Optional[str] = None,
        pid: Optional[int] = None,
        log_path: Optional[str] = None,
        drive_root: Optional[str] = None,
        interval: float = LE.DEFAULT_INTERVAL,
        grace_s: float = LE.DEFAULT_GRACE,
        probe_timeout: float = DEFAULT_PROBE_TIMEOUT,
        max_probe_fails: int = DEFAULT_MAX_PROBE_FAILS,
        runner: Optional[Runner] = None,
    ) -> None:
        if pid is not None and (isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0):
            raise ValueError("--pid 必须为正整数")
        if isinstance(max_probe_fails, bool) or not isinstance(max_probe_fails, int) or max_probe_fails < 0:
            raise ValueError("--max-probe-fails 必须为非负整数")
        self.colab_bin = colab_bin
        self.colab_config = colab_config
        self.server = server
        self.pid = pid
        self.log_path = log_path
        self.drive_root = drive_root
        self.interval = max(5.0, float(interval))
        self.grace_s = LE._validate_nonneg_seconds(grace_s, "grace")
        self.probe_timeout = max(1.0, float(probe_timeout))
        self.max_probe_fails = max_probe_fails
        self._runner: Runner = _default_runner if runner is None else runner
        self.starttime: Optional[int] = None
        self.tailer = LE._LogTailer(log_path) if log_path else None
        self.wake = threading.Event()
        self.local_sig = 0
        self.sync = EP.PeriodicSync(colab_bin)     # 中继不跑 keepalive，余额同样每 15 分钟顺带同步（#700）

    # ---- colab exec 一层 ----
    def call_remote(self, entry: str, args: Dict[str, Any], *, timeout: Optional[float] = None) -> Dict[str, Any]:
        eff = self.probe_timeout if timeout is None else max(1.0, float(timeout))
        return exec_remote(self._runner, self.colab_bin, entry, args, colab_config=self.colab_config, server=self.server,
                           timeout=eff)

    def probe(self, *, first: bool = False, pgid: Optional[int] = None) -> Dict[str, Any]:
        args: Dict[str, Any] = {"first": first, "drive_root": self.drive_root, "pid": self.pid,
                                "starttime": self.starttime, "pgid": pgid}
        if self.tailer is not None:
            args["log"] = self.log_path
            args.update(self.tailer.read_args(first=first))
            args["max_bytes"] = None if first else MAX_LOG_CHUNK_BYTES
        timeout = max(self.probe_timeout, FIRST_PROBE_TIMEOUT_MIN) if first else self.probe_timeout
        return self.call_remote("relay_probe", args, timeout=timeout)

    def release_vm(self) -> None:
        """释放远端实例：本机 colab [--config P] stop [-s S]（EphemeralTracker 的 releaser）。"""
        argv = build_colab_argv(self.colab_bin, "stop", colab_config=self.colab_config, server=self.server)
        try:
            rc, out, err = self._runner(argv, max(30.0, self.probe_timeout), None)
        except (OSError, subprocess.SubprocessError) as exc:
            print("[labmon-colab-relay] 本机执行 colab stop 失败：{}".format(exc), file=sys.stderr, flush=True)
            return
        if rc == 0:
            print("[labmon-colab-relay] 已经本机 colab stop 释放远端实例", file=sys.stderr, flush=True)
        else:
            msg = _ANSI_RE.sub("", "\n".join(x for x in (out, err) if x)).strip()[:200]
            print("[labmon-colab-relay] colab stop 返回 {}：{}".format(rc, msg or "无输出"), file=sys.stderr, flush=True)

    # ---- 主循环 ----
    def _wait(self, sec: float) -> None:
        self.wake.wait(timeout=sec)
        self.wake.clear()

    def _ingest(self, tracker: LE.EphemeralTracker, sampler: _RemoteSampler, data: Dict[str, Any]) -> bool:
        """吃进一轮探测：日志行交给 tracker；目标还在跑才采样（退出后的 0% 不进运行期均值）。返回目标是否还在。"""
        if self.tailer is not None:
            self.tailer.apply(_log_result(data), tracker)
        alive = self.pid is None or bool(data.get("alive"))
        if alive:
            sampler.update(data)
            tracker._sample_once()
        return alive

    def _pull_log(self, tracker: LE.EphemeralTracker, pgid: Optional[int] = None) -> None:
        """收尾前补拉一次远端日志增量再冲掉半行：停止期间（含 --grace 0）写出的进度与尾行不丢。"""
        if self.tailer is None:
            return
        try:
            self.tailer.apply(_log_result(self.probe(pgid=pgid)), tracker)
        except ProbeError as exc:
            print("[labmon-colab-relay] 收尾补拉日志失败：{}".format(exc), file=sys.stderr, flush=True)
        self.tailer.flush(tracker)

    def _stop_target(self, tracker: LE.EphemeralTracker) -> int:
        """看板远程 stop：与 attach 同序，先 SIGTERM，等 grace 秒，还在就 SIGKILL（对进程组只清残留），补拉日志后收尾释放。"""
        force = False
        pgid: Optional[int] = None
        if self.pid is not None:
            print("[labmon-colab-relay] 收到看板远程停止，向远端 PID {} 发 SIGTERM（宽限 {:g} 秒）".format(self.pid, self.grace_s),
                  file=sys.stderr, flush=True)
            try:
                pgid = self.call_remote("relay_signal", {"pid": self.pid, "starttime": self.starttime, "sig": "TERM"}).get("pgid")
            except ProbeError as exc:
                print("[labmon-colab-relay] 发 SIGTERM 失败：{}".format(exc), file=sys.stderr, flush=True)
            alive = True
            deadline = time.monotonic() + self.grace_s
            while time.monotonic() < deadline:
                self._wait(min(STOP_POLL_S, max(0.0, deadline - time.monotonic())))
                try:
                    data = self.probe(pgid=pgid)
                except ProbeError:
                    continue
                if self.tailer is not None:
                    self.tailer.apply(_log_result(data), tracker)
                alive = bool(data.get("alive"))
                if not alive:
                    break
            if alive:
                try:
                    self.call_remote("relay_signal", {"pid": self.pid, "starttime": self.starttime, "sig": "KILL", "pgid": pgid})
                    force = True
                except ProbeError as exc:
                    print("[labmon-colab-relay] 发 SIGKILL 失败：{}".format(exc), file=sys.stderr, flush=True)
        self._pull_log(tracker, pgid)
        rc = 137 if force else 143
        tracker.finish(ok=False, rc=rc)
        return rc

    def _detach(self) -> int:
        print("[labmon-colab-relay] 收到本机中断，已脱离中继（未停远端进程，也未释放实例）", file=sys.stderr, flush=True)
        return 128 + abs(self.local_sig)

    def run(self, **tracker_kw: Any) -> int:
        """首轮探测并建 tracker，之后每 interval 秒探测一次并上报，直到目标退出、远程 stop、本机中断或连续探测失败。

        本机 SIGINT/SIGTERM 只脱离：任何会停远端进程或释放实例的分支之前都先看一眼（同 attach，停止已发出后不再脱离）。
        """
        def _on_sig(signum: int, _frame: Any) -> None:
            self.local_sig = signum
            self.wake.set()

        is_main = threading.current_thread() is threading.main_thread()
        prev = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)) if is_main else None
        if is_main:
            signal.signal(signal.SIGTERM, _on_sig)
            signal.signal(signal.SIGINT, _on_sig)
        try:
            try:
                tracker, sampler, first = start(self, **tracker_kw)
            except ProbeError:
                if self.local_sig:
                    return self._detach()
                raise
            if self.local_sig:
                return self._detach()
            print("[labmon-colab-relay] 已启动（project={}，job={}，host_id={}，instance_id={}{}，ttl={}s；令牌只在本机）".format(
                tracker.project, tracker.job_id, tracker.host_id, tracker.instance_id,
                "，pid={}".format(self.pid) if self.pid else "", tracker.ttl_s),
                file=sys.stderr, flush=True)
            data, fails = first, 0
            while True:
                if not self._ingest(tracker, sampler, data):   # 首轮与后续轮次同一个“目标已退出”分支
                    if self.tailer is not None:
                        self.tailer.flush(tracker)
                    assert self.pid is not None
                    return LE._finish_attached_exit(tracker, self.pid, kind="远端进程", flag="--stop-vm")
                code, body = tracker.heartbeat()
                if self.local_sig:
                    return self._detach()
                if tracker._is_non_retryable_4xx(code, body):
                    return 3
                if tracker.stop_requested:
                    return self._stop_target(tracker)
                while True:
                    self._wait(self.interval)
                    if self.local_sig:
                        return self._detach()
                    try:
                        data = self.probe()
                        fails = 0
                        self.sync.tick()
                        break
                    except ProbeError as exc:
                        fails += 1
                        print("[labmon-colab-relay] 本轮远端探测失败（连续第 {} 次）：{}".format(fails, exc), file=sys.stderr, flush=True)
                        if self.max_probe_fails and fails >= self.max_probe_fails:
                            print("[labmon-colab-relay] 连续探测失败已达 {} 次，退出中继（不报终态，看板按 ttl_s 判断连）".format(fails),
                                  file=sys.stderr, flush=True)
                            return 3
                if self.local_sig:                              # 探测期间收到的中断：先脱离，不进收尾与释放
                    return self._detach()
        finally:
            if prev is not None:
                signal.signal(signal.SIGTERM, prev[0])
                signal.signal(signal.SIGINT, prev[1])


def start(relay: ColabRelay, **tracker_kw: Any) -> Tuple[LE.EphemeralTracker, _RemoteSampler, Dict[str, Any]]:
    """首轮探测（核对云盘挂载、目标进程，取实例启动时刻与硬件），再按远端结果建 EphemeralTracker。

    首轮遇到瞬时 ProbeError 按短退避重试（不重试远端明确返回的 error，如目标不存在/云盘未挂）。
    远端核对不过抛 RuntimeError（同 attach），colab exec 连续不通抛 ProbeError。
    """
    attempts = 1 + max(0, int(FIRST_PROBE_RETRIES))
    first: Optional[Dict[str, Any]] = None
    for idx in range(attempts):
        try:
            first = relay.probe(first=True)
            break
        except ProbeError as exc:
            if relay.local_sig or idx + 1 >= attempts:
                raise
            delay = FIRST_PROBE_BACKOFF_S[min(idx, len(FIRST_PROBE_BACKOFF_S) - 1)]
            print(
                "[labmon-colab-relay] 首轮远端探测失败（第 {}/{} 次），{:g} 秒后重试：{}".format(
                    idx + 1, attempts, delay, exc
                ),
                file=sys.stderr,
                flush=True,
            )
            relay._wait(delay)
            if relay.local_sig:
                raise
    assert first is not None
    if first.get("error"):
        raise RuntimeError(str(first["error"]))
    relay.starttime = first.get("starttime")
    offset = time.time() - float(first.get("now") or time.time())
    sampler = _RemoteSampler(first)
    accel = tracker_kw.pop("accel", None) or first.get("accel")
    explicit_iid = tracker_kw.get("instance_id")
    if isinstance(explicit_iid, str) and explicit_iid.strip():
        tracker_kw["instance_id"] = explicit_iid.strip()
    else:
        tracker_kw["instance_id"] = LE.boot_instance_id(
            first.get("boot_id"), pid=relay.pid, starttime=relay.starttime,
        )
    tracker_kw["ttl_s"] = resolve_ttl_s(relay.interval, relay.probe_timeout, tracker_kw.get("ttl_s"))
    tracker = LE.EphemeralTracker(
        sampler=sampler,
        releaser=relay.release_vm,
        drive_root=relay.drive_root,
        allow_unmounted=True,                       # 挂载已在远端首轮核对过
        interval=relay.interval,
        started_at=float(first["started_at"]) + offset if first.get("started_at") is not None else None,
        start_wait=0.0,
        accel=accel,
        **tracker_kw,
    )
    return tracker, sampler, first


def relay_cli(
    *,
    project: str,
    job: str,
    pid: Optional[int] = None,
    log_path: Optional[str] = None,
    host_id: Optional[str] = None,
    instance_id: Optional[str] = None,
    label: Optional[str] = None,
    est_min: Optional[float] = None,
    gpus: Optional[str] = None,
    interval: float = LE.DEFAULT_INTERVAL,
    ttl_s: Optional[int] = None,
    grace_s: float = LE.DEFAULT_GRACE,
    drive_root: Optional[str] = None,
    artifact_dir: Optional[str] = None,
    accel: Optional[str] = None,
    cu_rate: Optional[float] = None,
    phase: Optional[str] = None,
    colab_bin: Optional[str] = None,
    colab_config: Optional[str] = None,
    server: Optional[str] = None,
    stop_vm: bool = False,
    probe_timeout: float = DEFAULT_PROBE_TIMEOUT,
    max_probe_fails: int = DEFAULT_MAX_PROBE_FAILS,
    runner: Optional[Runner] = None,
) -> int:
    """`labmon colab relay` 入口。退出码：0 目标退出已收尾；143/137 远程停止；2 参数或远端核对不过；3 连不上远端或看板拒收；130/143 本机中断脱离。"""
    try:
        exe = EP.find_colab_bin(colab_bin)
    except FileNotFoundError as exc:
        print("[labmon] {}".format(exc), file=sys.stderr)
        return 3
    try:
        parsed_gpus = LE._parse_gpus(gpus)
        relay = ColabRelay(
            colab_bin=exe, colab_config=colab_config, server=server, pid=pid, log_path=log_path,
            drive_root=drive_root, interval=interval, grace_s=grace_s, probe_timeout=probe_timeout,
            max_probe_fails=max_probe_fails, runner=runner,
        )
        srvs = client.servers()
    except (ValueError, client.config.ConfigError) as exc:
        print("[labmon] 参数无效：{}".format(exc), file=sys.stderr)
        return 2
    try:
        return relay.run(
            url=[s["url"] for s in srvs], token="", poster=post_via_client, project=project, job=job,
            host_id=host_id, instance_id=instance_id, label=label, est_min=est_min, gpus=parsed_gpus,
            ttl_s=ttl_s, artifact_dir=artifact_dir, accel=accel, cu_rate=cu_rate, phase=phase, unassign=stop_vm,
        )
    except ProbeError as exc:
        print("[labmon] 首轮远端探测失败：{}".format(exc), file=sys.stderr)
        return 3
    except (RuntimeError, ValueError) as exc:
        print("[labmon] {}".format(exc), file=sys.stderr)
        return 2

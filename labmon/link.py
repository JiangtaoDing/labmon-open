"""统一主机传输适配层（唯一实现，#690 U6 / #725）。

收口所有按连通方式（ssh / agent / push）分叉的远端读取、下发与操作调度：
- 唯一分发入口 `link_for(h)` 消费 `caps.host_caps(h).link` 返回 `SSHLink` / `AgentLink` / `PushLink`；
- 统一抽象 `Link` 提供 `fetch`、`put`、`op(name, payload)`、`ops()`、`supports_op(name)` 与 `needs_lan`；
- 操作不在 `caps.ops` 时统一调用 `caps.supports(caps, f"queue_ops:{op}")` 返回自然中文不支持原因，
  不再在各调用处手写报错；
- SSH 与 Agent 两条通道的远端队列/日志操作严格走同一份 `labmon/worker/ops.py`：
  - SSH 端优先加载目标机已部署且摘要匹配的 `<worker_home>/worker/ops.py`，未部署或版本旧时
    以看板同源 `worker/{pure,osutil,ops}.py` 压缩包经 stdin 在远端内存加载执行（绝不手写第二份源码，不写远端临时文件）；
  - Agent 端经白名单结构化指令 `agent.dispatch` 转发给目标机 `labmon_agent.py`，后者经 `_load_worker_ops` 加载同一模块；
- 内网依赖归属收口到 `link.needs_lan` / `needs_lan(h)` / `ensure_lan(h)`：仅远程 SSH 主机需要内网，Agent 与 Push 不需要。
"""
from __future__ import annotations

import base64
import hashlib
import inspect
import json
import re
import shlex
import threading
import zlib
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any

from . import caps as CP
from . import lan as L
from . import lease as LS
from .worker import ops as WOPS
from .worker import osutil as WOS
from .worker import pure as WP

_PUT_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_READONLY_OPS = frozenset({"queue_ls", "queue_read_env", "job_log", "ping", "probe_now", "project_worker_state"})

# 远端单源 worker/ops.py 引导脚本（Python 3.8+ 纯标准库，绝不包含任何队列业务实现）
_SSH_OPS_BOOTSTRAP = (
    "import base64,hashlib,importlib.util,json,os,sys,types,zlib\n"
    "req=json.loads(sys.stdin.read())\n"
    "wh=os.path.expanduser(req.get('wh') or '')\n"
    "sha=req.get('sha') or ''\n"
    "ops=None\n"
    "if wh:\n"
    " wd=os.path.join(wh,'worker')\n"
    " fs=[os.path.join(wd,n+'.py') for n in ('pure','osutil','ops')]\n"
    " if all(os.path.isfile(p) for p in fs):\n"
    "  try:\n"
    "   h=hashlib.sha256()\n"
    "   for p in fs:\n"
    "    with open(p,'rb') as fh:h.update(fh.read())\n"
    "   if h.hexdigest()[:16]==sha:\n"
    "    pkg=types.ModuleType('_lm_ops_pkg');pkg.__path__=[wd];sys.modules['_lm_ops_pkg']=pkg\n"
    "    for nm,fp in zip(('pure','osutil','ops'),fs):\n"
    "     sp=importlib.util.spec_from_file_location('_lm_ops_pkg.'+nm,fp)\n"
    "     m=importlib.util.module_from_spec(sp);sys.modules['_lm_ops_pkg.'+nm]=m\n"
    "     sp.loader.exec_module(m);setattr(pkg,nm,m)\n"
    "    ops=sys.modules['_lm_ops_pkg.ops']\n"
    "  except Exception:ops=None\n"
    "if ops is None:\n"
    " srcs=json.loads(zlib.decompress(base64.b64decode(req['bundle'])).decode('utf-8'))\n"
    " pkg=types.ModuleType('_lm_ops_pkg');pkg.__path__=[];sys.modules['_lm_ops_pkg']=pkg\n"
    " for nm in ('pure','osutil','ops'):\n"
    "  m=types.ModuleType('_lm_ops_pkg.'+nm);m.__package__='_lm_ops_pkg'\n"
    "  sys.modules['_lm_ops_pkg.'+nm]=m\n"
    "  exec(compile(srcs[nm],'<labmon-worker-%s>'%nm,'exec'),m.__dict__)\n"
    "  setattr(pkg,nm,m)\n"
    " ops=sys.modules['_lm_ops_pkg.ops']\n"
    "res=ops.run_op(req['op'],req.get('spec') or {},allow_shared=bool(req.get('allow_shared',True)))\n"
    "print(json.dumps(res,ensure_ascii=False))\n"
    "sys.exit(0 if res.get('ok') else 2)\n"
)

_BUNDLE_LOCK = threading.Lock()
_BUNDLE_CACHE: tuple[Any, str, str] | None = None


def _mod_source_bytes(mod) -> bytes:
    fp = getattr(mod, "__file__", None)
    if fp and Path(fp).is_file():
        return Path(fp).read_bytes()
    return inspect.getsource(mod).encode("utf-8")


def _ops_source_bundle() -> tuple[str, str]:
    """按文件签名进程内缓存同源 worker/{pure,osutil,ops}.py 压缩载荷与 16 位 SHA-256 摘要。"""
    global _BUNDLE_CACHE
    mods = (WP, WOS, WOPS)
    sig = tuple(WP.file_sig(getattr(m, "__file__", "") or "") for m in mods)
    with _BUNDLE_LOCK:
        if _BUNDLE_CACHE is not None and _BUNDLE_CACHE[0] == sig:
            return _BUNDLE_CACHE[1], _BUNDLE_CACHE[2]
    raw_bytes = [_mod_source_bytes(m) for m in mods]
    h = hashlib.sha256()
    for b in raw_bytes:
        h.update(b)
    sha = h.hexdigest()[:16]
    srcs = {
        nm: b.decode("utf-8")
        for nm, b in zip(("pure", "osutil", "ops"), raw_bytes)
    }
    packed = base64.b64encode(
        zlib.compress(json.dumps(srcs, ensure_ascii=False).encode("utf-8"), 6)
    ).decode("ascii")
    with _BUNDLE_LOCK:
        _BUNDLE_CACHE = (sig, sha, packed)
    return sha, packed


def build_ssh_ops_invocation(
    host: dict,
    op: str,
    spec: dict | None = None,
    *,
    allow_shared: bool = True,
) -> tuple[str, str]:
    """构造单次 SSH 执行 worker/ops.py 的 (远端命令, stdin JSON 载荷)。"""
    sha, bundle = _ops_source_bundle()
    py = str(host.get("python") or "python3")
    cmd = f"{shlex.quote(py)} -c {shlex.quote(_SSH_OPS_BOOTSTRAP)}"
    payload = json.dumps(
        {
            "op": op,
            "spec": spec or {},
            "wh": host.get("worker_home") or "",
            "sha": sha,
            "bundle": bundle,
            "allow_shared": bool(allow_shared),
        },
        ensure_ascii=False,
    )
    return cmd, payload


class LinkError(Exception):
    """传输层统一操作失败异常：code 为 HTTP 风格状态码，msg 为自然中文原因。"""

    def __init__(self, code: int, msg: str, *, maybe: bool = False):
        super().__init__(msg)
        self.code = int(code)
        self.msg = str(msg)
        self.maybe = bool(maybe)


class UnsupportedOpError(LinkError):
    """主机当前连通方式不支持该操作（msg 严格来自 caps.supports(caps, f'queue_ops:{op}')）。"""

    def __init__(self, op: str, msg: str):
        super().__init__(400, msg)
        self.op = str(op)


class LinkTransportError(LinkError):
    """底层连通失败（SSH 255、Agent 离线或超时），供多候选代办主机故障转移使用。"""

    def __init__(self, msg: str):
        super().__init__(502, msg)


class Link(ABC):
    """主机传输适配抽象基类（fetch / put / op / ops / needs_lan）。"""

    def __init__(self, host: dict, caps: CP.HostCaps):
        self.host = host
        self.caps = caps

    @property
    def kind(self) -> str:
        return self.caps.link

    @property
    @abstractmethod
    def needs_lan(self) -> bool:
        """当前主机连接是否依赖本机在内网。"""

    def ops(self) -> frozenset[str]:
        """当前连通方式支持的全部操作集合（来自 HostCaps.ops）。"""
        return self.caps.ops

    def supports_op(self, name: str) -> tuple[bool, str]:
        """按唯一能力表校验操作是否受支持，返回 (是否支持, 不支持时的自然中文原因)。"""
        return CP.supports(self.caps, f"queue_ops:{name}")

    def _require_op(self, name: str) -> None:
        ok, why = self.supports_op(name)
        if not ok:
            raise UnsupportedOpError(name, why)

    @abstractmethod
    def fetch(self, **kw) -> tuple[Any, str | None]:
        """拉取或读取主机状态快照。"""

    @abstractmethod
    def put(self, files: dict[str, dict], **kw) -> tuple[bool, str]:
        """下发控制文件（如 sched.json / eta.json / returned.json）。"""

    @abstractmethod
    def op(self, name: str, payload: dict | None = None, **kw) -> dict:
        """执行一项结构化远端操作；操作不受支持时统一抛 UnsupportedOpError。"""


class SSHLink(Link):
    """SSH 长连接通道（及无 ssh 地址的本地测试桩）。"""

    @property
    def needs_lan(self) -> bool:
        if "ssh" in self.host or not isinstance(self.host.get("caps"), dict):
            return bool(self.host.get("ssh"))
        return True

    def fetch(self, *, timeout: int = 60, **_kw) -> tuple[str | None, str | None]:
        self._require_op("fetch")
        from . import overview as OV
        return OV.fetch(self.host, timeout=timeout)

    def put(self, files: dict[str, dict], *, now: bool = True, timeout: int = 20, ssh_fn=None, **_kw) -> tuple[bool, str]:
        self._require_op("put")
        LS.need("下发主机控制文件")
        from . import config as CF
        from . import workerctl as W
        clean = {
            k: v for k, v in (files or {}).items()
            if isinstance(k, str) and _PUT_NAME_RE.fullmatch(k) and isinstance(v, dict)
        }
        if not clean:
            return True, ""
        hid = str(self.host.get("id") or "")
        wh = str(self.host.get("worker_home") or "").rstrip("/")
        if not wh or not hid:
            return False, "缺少目标主机的 worker_home 或主机 id"
        d = CF.shell_path(f"{wh}/hosts/{hid}")
        stdin_data = "".join(
            f"{n}\t{json.dumps(v, ensure_ascii=False, separators=(',', ':'))}\n"
            for n, v in clean.items()
        )
        remote = (
            f"if [ -d {d} ]; then "
            f"while IFS='\t' read -r _pn _pv; do "
            f"[ -n \"$_pn\" ] || continue; "
            f"printf '%s\\n' \"$_pv\" > {d}/\"$_pn\".tmp && mv {d}/\"$_pn\".tmp {d}/\"$_pn\"; "
            f"done; else cat >/dev/null; exit 1; fi"
        )
        run = ssh_fn or W.ssh
        if ssh_fn is None:
            rc, out = run(self.host, remote, stdin=stdin_data, timeout=timeout)
        else:
            rc, out = run(self.host, remote, stdin=stdin_data)
        if rc == 0:
            return True, ""
        return False, (out or "").strip() or f"SSH 写入控制文件失败（退出码 {rc}）"

    def op(self, name: str, payload: dict | None = None, *, timeout: float | None = None, ssh_fn=None, **_kw) -> dict:
        self._require_op(name)
        spec = payload or {}
        if name in WOPS.OPS_NAMES:
            from . import workerctl as W
            cmd, stdin_data = build_ssh_ops_invocation(self.host, name, spec, allow_shared=True)
            run = ssh_fn or W.ssh
            if ssh_fn is None and timeout is not None:
                rc, out = run(self.host, cmd, stdin=stdin_data, timeout=timeout)
            else:
                rc, out = run(self.host, cmd, stdin=stdin_data)
            if rc == 255:
                raise LinkTransportError(f"{self.host.get('id')}：{(out or '').strip() or 'SSH 连接失败'}")
            parsed = None
            for ln in reversed((out or "").splitlines()):
                ln = ln.strip()
                if ln.startswith("{"):
                    try:
                        d = json.loads(ln)
                        if isinstance(d, dict) and ("ok" in d or "error" in d):
                            parsed = d
                            break
                    except ValueError:
                        pass
            if parsed is not None:
                if parsed.get("ok"):
                    return parsed
                code = int(parsed.get("code") or (400 if rc == 2 else 500))
                raise LinkError(code, str(parsed.get("error") or (out or "").strip() or f"远端执行失败（退出码 {rc}）"))
            raise LinkError(502, f"远端执行失败（{self.host.get('id')}，退出码 {rc}）：{(out or '').strip()[:300]}")

        from . import workerctl as W
        hid = str(self.host.get("id") or "")
        if name == "clear_stopped":
            ok, msg = W.clear_stopped(
                hid,
                home=spec.get("worker_home") or self.host.get("worker_home"),
                target=self.host,
                ssh_fn=ssh_fn,
            )
            return {"ok": ok, "rc": 0 if ok else 1, "out": msg, **({} if ok else {"error": msg})}
        if name == "clear_overrides":
            ok, msg = W.clear_overrides(
                hid,
                home=spec.get("worker_home") or self.host.get("worker_home"),
                borrow_only=bool(spec.get("borrow_only")),
                clear_queues=spec.get("clear_queues"),
                target=self.host,
                ssh_fn=ssh_fn,
            )
            return {"ok": ok, "rc": 0 if ok else 1, "out": msg, **({} if ok else {"error": msg})}
        if name == "reset_hist":
            rs = W.reset_hist(
                [self.host],
                str(spec.get("project") or ""),
                tag=spec.get("tag"),
                name=spec.get("name"),
                all_tags=bool(spec.get("all_tags")),
                ssh_fn=ssh_fn,
            )
            r0 = rs[0] if rs else {"rc": 1, "out": "重置失败"}
            return {"ok": r0.get("rc") == 0, "rc": int(r0.get("rc", 1)), "out": r0.get("out") or "", "data": r0}
        if name == "override":
            rs = W.override_each(
                str(spec.get("action") or ""),
                str(spec.get("kind") or ""),
                spec.get("target"),
                [hid],
                until=spec.get("until"),
                now=bool(spec.get("now")),
                at=spec.get("at"),
                keep=spec.get("keep"),
                once=bool(spec.get("once")),
                by=spec.get("by"),
                expect_by=spec.get("expect_by"),
            )
            r0 = rs[0] if rs else {"rc": 1, "out": "下发失败"}
            return {"ok": r0.get("rc") == 0, "rc": int(r0.get("rc", 1)), "out": r0.get("out") or ""}
        if name == "project_init":
            rc, out = W.project_init(hid, spec.get("name"), who=spec.get("who"))
            return {"ok": rc == 0, "rc": rc, "out": out}
        if name in ("worker_start", "worker_stop", "worker_cmd"):
            sub = "start" if name == "worker_start" else ("stop" if name == "worker_stop" else str(spec.get("sub") or "status"))
            opts = dict(spec.get("opts") or {})
            if name == "worker_start" and "deploy" in spec:
                opts["deploy"] = spec["deploy"]
            rc, out = W.run_out(sub, hid, list(spec.get("args") or []), gpus=spec.get("gpus"), **opts)
            return {"ok": rc == 0, "rc": rc, "out": out}
        raise UnsupportedOpError(name, f"SSHLink 尚未直接封装操作 {name}")


class AgentLink(Link):
    """出站 HTTPS Agent 通道（免入站 SSH，经白名单结构化指令通信）。"""

    @property
    def needs_lan(self) -> bool:
        return False

    def fetch(self, *, put: dict | None = None, t: float | None = None, **_kw) -> tuple[dict | None, str | None]:
        self._require_op("fetch")
        from . import agent as AG
        return AG.fetch_overview(self.host, put=put, t=t)

    def put(self, files: dict[str, dict], *, now: bool = False, timeout: float = 15.0, **_kw) -> tuple[bool, str]:
        self._require_op("put")
        LS.need("下发主机控制文件")
        from . import agent as AG
        if now:
            return AG.push_put_now(self.host, files, timeout=timeout)
        AG.set_put(str(self.host["id"]), files)
        return True, ""

    def op(self, name: str, payload: dict | None = None, *, timeout: float | None = None,
           need_primary: bool | None = None, **_kw) -> dict:
        self._require_op(name)
        if name == "stop" and self.caps.source == "ephemeral":
            from . import ephemeral as EP
            spec = payload or {}
            hid = str(self.host.get("id") or "")
            who = str(spec.get("who") or "system")
            try:
                return EP.request_stop(hid, who=who, t=spec.get("t"))
            except EP.EphemeralError as e:
                raise LinkError(e.code, e.msg) from e
        from . import agent as AG
        hid = str(self.host["id"])
        if name == "queue_rm":
            spec = payload or {}
            if spec.get("dry_run") or spec.get("cascade_after"):
                feat = "--dry-run 预览" if spec.get("dry_run") else "--cascade-after 级联移除"
                why = AG.require_current_bundle(hid, feat)
                if why:
                    raise LinkError(409, why)
        eff_timeout = float(timeout) if timeout is not None else (
            AG.START_TIMEOUT_S if name == "worker_start" else AG.CMD_TIMEOUT_S
        )
        need_p = (name not in _READONLY_OPS) if need_primary is None else bool(need_primary)
        res = AG.dispatch(hid, name, payload or {}, timeout=eff_timeout, need_primary=need_p)
        if name in WOPS.OPS_NAMES:
            if res.get("ok") and isinstance(res.get("data"), dict):
                return res["data"]
            data = res.get("data") if isinstance(res.get("data"), dict) else {}
            err = data.get("error") or res.get("error") or res.get("out") or f"Agent 主机 {hid} 执行 {name} 失败"
            if res.get("rc") == 255 and not data.get("code"):
                raise LinkTransportError(str(err))
            code = int(data.get("code") or (502 if res.get("rc") == 255 else 400))
            raise LinkError(code, str(err))
        return res


class PushLink(Link):
    """推模式临时实例通道（如 Colab，无入站 SSH 与常驻 worker，仅支持心跳上报与远程停止）。"""

    @property
    def needs_lan(self) -> bool:
        return False

    def fetch(self, **_kw) -> tuple[Any, str | None]:
        self._require_op("fetch")
        return None, None  # pragma: no cover

    def put(self, files: dict[str, dict], **_kw) -> tuple[bool, str]:
        self._require_op("put")
        return False, ""  # pragma: no cover

    def op(self, name: str, payload: dict | None = None, **_kw) -> dict:
        self._require_op(name)
        if name == "stop":
            from . import ephemeral as EP
            spec = payload or {}
            hid = str(self.host.get("id") or "")
            who = str(spec.get("who") or "system")
            try:
                return EP.request_stop(hid, who=who, t=spec.get("t"))
            except EP.EphemeralError as e:
                raise LinkError(e.code, e.msg) from e
        raise UnsupportedOpError(name, CP.supports(self.caps, f"queue_ops:{name}")[1])


_LINK_CLASSES: dict[str, type[Link]] = {
    "ssh": SSHLink,
    "agent": AgentLink,
    "push": PushLink,
}


def link_for(h: dict | None, *, caps: CP.HostCaps | None = None) -> Link:
    """主机配置/快照条目 → 唯一传输适配实例（消费 caps.host_caps(h).link）。"""
    host = h or {}
    if caps is None:
        c = CP.caps_of_entry(host) if isinstance(host.get("caps"), dict) else CP.host_caps(host)
    else:
        c = caps
    cls = _LINK_CLASSES.get(c.link)
    if cls is None:
        raise ValueError(f"未知主机连通方式：{c.link!r}")
    return cls(host, c)


def needs_lan(h: dict | None, *, caps: CP.HostCaps | None = None) -> bool:
    """判断访问该主机是否依赖本机在内网（唯一收口到 link_for(h).needs_lan）。"""
    return link_for(h, caps=caps).needs_lan


def ensure_lan(h: dict | None, *, t: float | None = None, force: bool = False,
               caps: CP.HostCaps | None = None) -> dict:
    """仅当主机链路依赖内网（link.needs_lan）时调用 lan.check；Agent / Push / 本地桩直接放行。"""
    if not needs_lan(h, caps=caps):
        return {"ok": True, "since": None}
    return L.check(t=t, force=force)

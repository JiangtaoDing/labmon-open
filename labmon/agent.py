"""出站 HTTPS Agent 主机接入通道（唯一实现，#402）：免入站 SSH 的常驻主机传输层与控制面。

安全与权限模型：
- 每台 transport = "agent" 主机绑定唯一受限主机令牌（前缀 lma_），仅在 <state_root>/agent_tokens.json（0600）
  中存 SHA-256 哈希，明文绝不落盘、不进日志；与 users.py 的账号会话/用户令牌彻底隔离；
- 双向硬编码控制动作白名单（ALLOWED_OPS），仅允许结构化队列/worker/受限日志操作，绝不开放任意远程 shell 或脚本执行；
- 所有写动作与同步路由严格遵守主备租约（lease.primary / lease.need），备用看板统一拒绝并提示切换主看板。

协议端点（由 serve.py 统一登记进 serve.ROUTES）：
- POST /api/agent/sync    周期上报 status.json、探针摘要、增量 worker.log/events.jsonl/usage.jsonl 与 queues/*.json，
                          响应下发 sched.json/eta.json/returned.json/hist_shared.json、probe_specs、主机配置与待执行指令；
- GET  /api/agent/poll    轻量长轮询，保证网页/CLI 队列与 worker 控制操作低延迟送达；
- POST /api/agent/ack     回报结构化控制指令执行结果，唤醒同步等待的上层调用方；
- GET  /api/agent/bundle  复用 workerctl.worker_bundle() 与 committed("probe.py") 下发 main 已提交代码供安全热更新。
"""
from __future__ import annotations

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]
import hashlib
import json
import re
import secrets
import subprocess
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from . import caps as CP
from . import lease as LS
from . import users as U
from .config import (
    STANDALONE_DATA_ROOT, STALE_S, active_hosts,
)
from .records import log_events
from .state import file_sig, load_json, save_json, state_dir, state_root, write_atomic
from .worker.pure import merge_probe_delta, probe_hashes, sync_content_hash

TOKEN_PREFIX = "lma_"
AGENT_STALE_S = 90                 # Agent 超过此时长未 sync 视为离线（进入 health.link_step）
SYNC_INTERVAL_S = 15               # 建议 Agent 周期 sync 间隔（秒）
HEARTBEAT_PERSIST_S = 45           # status/probe 与其他字段均不变时跳过重盘写入的最大间隔（秒，AGENT_STALE_S // 2）
POLL_MAX_S = 25                    # 长轮询单次阻塞上限（秒）
CMD_TIMEOUT_S = 30.0               # 普通结构化控制指令同步等待上限（秒）
START_TIMEOUT_S = 75.0             # worker_start 含解包、等旧 worker 交接（labmon_agent.START_WAIT_S，#686）与启动核对的等待上限（秒）
SYNC_MAX_BYTES = 16 * 1024 * 1024  # POST /api/agent/sync 请求体上限（16 MiB，同时作用于 gzip 解压前后）
ACK_MAX_BYTES = 512 * 1024         # POST /api/agent/ack 请求体上限（512 KiB）
TOUCH_S = 3600                     # 令牌 last_seen 落盘节流（1 小时）
LOG_MAX_LINES = 400                # sync 单次保留 worker.log 尾部行数上限
EVENTS_MAX_ROWS = 400              # sync 单次上报 events 行数上限
USAGE_MAX_ROWS = 3000              # sync 单次上报 usage 行数上限
HOST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")

# 双向硬编码白名单：绝不开放任意远程 shell 或脚本执行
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

ALLOWED_WORKER_SUBS = frozenset({"ls", "status", "add", "rm", "limit", "fit", "clean"})


@dataclass
class AgentIdent:
    """已通过鉴权的 Agent 身份（严格绑定单台 host_id，无法访问任何用户路由）。"""
    host_id: str
    token_hash: str
    created_by: str
    ephemeral: bool = False
    project: str | None = None
    instance_id: str | None = None


# ---------------- 令牌存储（0600 权限，只存 SHA-256 哈希） ----------------
_TOK_LOCK = threading.Lock()
_TOK_CACHE: list = [None, None, {"tokens": {}}]   # [path_str, file_sig, data]


def token_path() -> Path:
    return state_root() / "agent_tokens.json"


def _h(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _parse_tokens(text: str) -> dict:
    try:
        d = json.loads(text)
    except ValueError:
        return {"tokens": {}}
    toks = d.get("tokens") if isinstance(d, dict) and isinstance(d.get("tokens"), dict) else {}
    return {"tokens": toks}


def _read_tokens() -> dict:
    p = token_path()
    ps = str(p)
    try:
        sig = file_sig(p)
        c = _TOK_CACHE
        if c[0] != ps or c[1] != sig:
            c[:] = [ps, sig, _parse_tokens(p.read_text(encoding="utf-8"))]
        return c[2]
    except OSError:
        return {"tokens": {}}


@contextmanager
def _edit_tokens():
    with _TOK_LOCK:
        p = token_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p.with_suffix(".lock"), "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                d = _parse_tokens(p.read_text(encoding="utf-8"))
            except OSError:
                d = {"tokens": {}}
            yield d
            write_atomic(p, json.dumps(d, ensure_ascii=False, indent=1), mode=0o600)
            try:
                _TOK_CACHE[:] = [str(p), file_sig(p), d]
            except OSError:
                _TOK_CACHE[:] = [None, None, {"tokens": {}}]


def _tok_summary(hkey: str, rec: dict) -> dict:
    return {
        "id": hkey[:12],
        "host_id": rec.get("host_id"),
        "prefix": rec.get("prefix"),
        "created_by": rec.get("created_by"),
        "t": rec.get("t"),
        "seen": rec.get("seen"),
        "agent_ver": rec.get("agent_ver"),
        "os": rec.get("os"),
        "arch": rec.get("arch"),
    }


def issue_token(hid: str, by: str, *, rotate: bool = False, t: float | None = None) -> tuple[str, dict]:
    """为单台 host_id 颁发或轮换受限 Agent 令牌；每台主机仅保留 1 个有效令牌，旧令牌即时作废。
    返回 (明文令牌（仅此处返回一次）, 脱敏摘要)；文件只存 SHA-256 哈希。"""
    t = time.time() if t is None else t
    hid = str(hid).strip()
    if not HOST_ID_RE.fullmatch(hid):
        raise U.Denied(400, f"主机 id 格式不合法：{hid!r}")
    raw = TOKEN_PREFIX + secrets.token_urlsafe(32)
    hkey = _h(raw)
    rec = {
        "host_id": hid,
        "prefix": raw[:12],
        "created_by": by,
        "t": round(t),
        "seen": None,
        "agent_ver": None,
        "os": None,
        "arch": None,
    }
    with _edit_tokens() as d:
        old_n = 0
        keep = {}
        for k, v in d["tokens"].items():
            if isinstance(v, dict) and v.get("host_id") == hid:
                old_n += 1
            else:
                keep[k] = v
        keep[hkey] = rec
        d["tokens"] = keep
    verb = "轮换" if (rotate or old_n) else "颁发"
    log_events([{"kind": "account", "host": hid, "msg": f"{by} 为 Agent 主机 {hid} {verb}了主机令牌（{rec['prefix']}…）"}])
    return raw, _tok_summary(hkey, rec)


EPHEMERAL_TOKEN_TTL_S = 25 * 3600  # 临时 Agent 令牌硬过期上限（24h 运行上限 + 1h 收尾缓冲，释放即提前吊销）


def issue_ephemeral_token(
    hid: str,
    *,
    project: str,
    instance_id: str,
    by: str,
    ttl_s: float = EPHEMERAL_TOKEN_TTL_S,
    t: float | None = None,
) -> tuple[str, dict]:
    """为临时 Colab Agent 实例颁发绑定 (host_id, instance_id, project) 的受限临时 Agent 令牌（仅存 SHA-256 哈希）。"""
    t = time.time() if t is None else float(t)
    hid = str(hid).strip()
    if not HOST_ID_RE.fullmatch(hid):
        raise U.Denied(400, f"主机 id 格式不合法：{hid!r}")
    raw = TOKEN_PREFIX + secrets.token_urlsafe(32)
    hkey = _h(raw)
    exp = round(t + max(300.0, min(float(ttl_s), float(EPHEMERAL_TOKEN_TTL_S))))
    rec = {
        "host_id": hid,
        "prefix": raw[:12],
        "created_by": by,
        "t": round(t),
        "seen": round(t),
        "agent_ver": None,
        "os": None,
        "arch": None,
        "kind": "ephemeral",
        "project": str(project),
        "instance_id": str(instance_id),
        "expires_at": exp,
    }
    with _edit_tokens() as d:
        keep = {
            k: v for k, v in d["tokens"].items()
            if not (isinstance(v, dict) and v.get("host_id") == hid)
        }
        keep[hkey] = rec
        d["tokens"] = keep
    return raw, _tok_summary(hkey, rec)


def token_info(hid: str) -> dict | None:
    """读取主机当前有效 Agent 令牌的脱敏摘要（绝不含明文）。"""
    d = _read_tokens()
    for k, v in d["tokens"].items():
        if isinstance(v, dict) and v.get("host_id") == str(hid):
            return _tok_summary(k, v)
    return None


def revoke_token(hid: str, by: str = "", *, token_hash: str | None = None, instance_id: str | None = None) -> bool:
    """吊销主机 hid 的 Agent 令牌，下一次 sync/poll/ack 立即 401 拒绝。
    指定 token_hash 或 instance_id 时仅精准吊销对应令牌，防止并发关闭旧实例误删同名新实例刚颁发的令牌（#739）。"""
    removed = False
    with _edit_tokens() as d:
        keep = {}
        for k, v in d["tokens"].items():
            if isinstance(v, dict) and v.get("host_id") == str(hid):
                if token_hash is not None and k != token_hash:
                    keep[k] = v
                    continue
                if instance_id is not None and str(v.get("instance_id") or "") != str(instance_id):
                    keep[k] = v
                    continue
                removed = True
            else:
                keep[k] = v
        if removed:
            d["tokens"] = keep
    if removed and by:
        log_events([{"kind": "account", "host": hid, "msg": f"{by} 吊销了 Agent 主机 {hid} 的主机令牌"}])
    return removed


def _active_agent_host(hid: str, *, allow_offline_ephemeral: bool = False, instance_id: str | None = None) -> dict | None:
    """查找在用且连通方式为 agent 的主机配置（含常驻 Agent 主机与活跃临时 Agent 主机）；已归还、已释放或切回 ssh 返回 None。
    allow_offline_ephemeral=True 仅供 Agent 鉴权与同步协议端点复用：允许心跳超 TTL 但未释放、未被新实例替代且令牌未过期的临时实例重新同步。"""
    for h in active_hosts():
        if str(h.get("id")) == str(hid) and CP.host_caps(h).link == "agent":
            return h
    from . import ephemeral as EP
    if allow_offline_ephemeral:
        return EP.auth_agent_host(hid, instance_id=instance_id)
    return EP.active_agent_host(hid)


def auth(headers, *, t: float | None = None) -> AgentIdent:
    """校验 Agent 请求的 Authorization: Bearer lma_... 令牌并绑定单台在用 Agent 主机（含临时 Agent 主机）。"""
    t = time.time() if t is None else t
    raw_auth = (headers.get("Authorization") or "").strip()
    kind, _, raw = raw_auth.partition(" ")
    if kind.lower() != "bearer" or not raw.strip():
        raise U.Denied(401, "缺少 Agent 令牌（Authorization: Bearer <令牌>）")
    tok = raw.strip()
    if not tok.startswith(TOKEN_PREFIX):
        raise U.Denied(401, "Agent 通道仅接受主机专用 Agent 令牌")
    hkey = _h(tok)
    rec = _read_tokens()["tokens"].get(hkey)
    if not isinstance(rec, dict) or not rec.get("host_id"):
        raise U.Denied(401, "Agent 令牌无效或已吊销")
    hid = str(rec["host_id"])
    is_eph_tok = rec.get("kind") == "ephemeral"
    if is_eph_tok:
        exp = rec.get("expires_at")
        if isinstance(exp, (int, float)) and t > float(exp):
            raise U.Denied(401, f"临时主机 {hid} 的 Agent 令牌已过期")
    h = _active_agent_host(
        hid,
        allow_offline_ephemeral=is_eph_tok,
        instance_id=str(rec["instance_id"]) if is_eph_tok and rec.get("instance_id") else None,
    )
    if h is None:
        raise U.Denied(401, f"主机 {hid} 未启用 Agent 通道、已归还或已释放")
    if is_eph_tok:
        if CP.host_caps(h).source != "ephemeral":
            raise U.Denied(401, f"临时 Agent 令牌不能用于常驻主机 {hid}")
        if rec.get("instance_id") and h.get("instance_id") != rec.get("instance_id"):
            raise U.Denied(401, f"临时主机 {hid} 已被新实例接替，旧令牌已失效")
    elif CP.host_caps(h).source == "ephemeral":
        raise U.Denied(401, f"常驻 Agent 令牌不能用于临时主机 {hid}")
    if t - (rec.get("seen") or 0) >= TOUCH_S:
        with _edit_tokens() as d:
            cur = d["tokens"].get(hkey)
            if cur is not None and t - (cur.get("seen") or 0) >= TOUCH_S:
                cur["seen"] = round(t)
    return AgentIdent(
        host_id=hid,
        token_hash=hkey,
        created_by=str(rec.get("created_by") or ""),
        ephemeral=is_eph_tok,
        project=str(rec["project"]) if is_eph_tok and rec.get("project") else None,
        instance_id=str(rec["instance_id"]) if is_eph_tok and rec.get("instance_id") else None,
    )


def bootstrap_cmd(hid: str, *, token: str | None = None, base_url: str | None = None) -> str:
    """生成给用户复制的免 SSH Agent 启动/安装引导命令（不把令牌写死进常驻命令行参数）。"""
    url = (base_url or "https://<看板地址>").rstrip("/")
    tok_val = token or "<主机Agent令牌>"
    return (
        f"export LABMON_AGENT_TOKEN='{tok_val}' && "
        f"curl -fsSL '{url}/api/client/agent.py' -H \"Authorization: Bearer <你的read令牌>\" -o ~/.local/bin/labmon_agent.py || "
        f"python3 -m labmon.labmon_agent install --url '{url}' --host '{hid}'"
    )


def _sh_quote(val: str) -> str:
    return "'" + str(val).replace("'", "'\\''") + "'"


def _ps_quote(val: str) -> str:
    return "'" + str(val).replace("'", "''") + "'"


def start_guide(hid: str, *, token: str | None = None, base_url: str | None = None) -> dict:
    """返回结构化接入指引：前台测试命令与常驻安装命令（macOS launchd / Linux systemd / Windows Task Scheduler）。"""
    url = (base_url or "https://<看板地址>").rstrip("/")
    tok_placeholder = token or "<主机Agent令牌>"
    env_line = f"export LABMON_AGENT_TOKEN={_sh_quote(tok_placeholder)}"
    run_cmd = f"{env_line}\npython3 ~/.local/share/labmon/labmon_agent.py run --url {_sh_quote(url)} --host {_sh_quote(hid)}"
    install_cmd = f"{env_line}\npython3 ~/.local/share/labmon/labmon_agent.py install --url {_sh_quote(url)} --host {_sh_quote(hid)}"
    win_env_line = f"$env:LABMON_AGENT_TOKEN={_ps_quote(tok_placeholder)}"
    win_run_cmd = f'{win_env_line}\npython "$HOME\\.local\\share\\labmon\\labmon_agent.py" run --url {_ps_quote(url)} --host {_ps_quote(hid)}'
    win_install_cmd = f'{win_env_line}\npython "$HOME\\.local\\share\\labmon\\labmon_agent.py" install --url {_ps_quote(url)} --host {_ps_quote(hid)}'
    return {
        "run_cmd": run_cmd,
        "install_cmd": install_cmd,
        "win_run_cmd": win_run_cmd,
        "win_install_cmd": win_install_cmd,
        "download_path": "/api/client/agent.py",
    }


# ---------------- 磁盘状态与按 state_dir() 隔离的运行时通道 ----------------
def _agent_dir() -> Path:
    return state_dir() / "agent"


def _state_file(hid: str) -> Path:
    return _agent_dir() / f"{hid}.json"


def _put_file(hid: str) -> Path:
    return _agent_dir() / f"{hid}.put.json"


@dataclass
class _PendingCmd:
    cmd_id: str
    op: str
    payload: dict
    created: float
    done: threading.Event
    result: dict | None = None


class _HostChan:
    def __init__(self) -> None:
        self.cond = threading.Condition()
        self.sync_lock = threading.Lock()
        self.pending: list[dict] = []          # 待投递给 Agent 的控制指令
        self.inflight: dict[str, _PendingCmd] = {}
        self.pollers: int = 0
        self.put_ver: int = 0
        self.put_sig: str = ""
        self.probe_specs: dict[str, dict] = {}  # project_id -> probe_spec
        # 本进程内两级增量同步基线确认标记（服务端重启后初始为 False，强制下一轮全量校准）
        self.status_verified: bool = False
        self.probe_verified: bool = False
        # 本进程最近一次写下状态文件后的 file_sig：一致时才信任落盘里的 status_sha / probe_sha / probe_queue_shas，
        # 文件被外部改写、恢复备份或服务端重启后按正文重算（#572 审查）
        self.saved_sig: tuple | None = None
        # 纯心跳节流跳过重盘写入时的轻量叠加层（严格受磁盘 file_sig 守卫，文件被改或删除立即失效）
        self.hb_sig: tuple | None = None
        self.hb_last_sync: float = 0.0
        self.hb_clock: int = 0
        self.hb_probe_t: float | None = None
        self.stop_requested: bool = False  # 临时 Agent 远程停止标志（由 EP.request_stop 秒级唤醒长轮询，#739）
        self.instance_id: str | None = None  # 临时 Agent 当前活跃实例 ID（防旧实例 poll/ack 跨实例串通道，#739）
        self.closed: bool = False  # clear_host 清理后置 True，立刻唤醒并终止旧实例在途 poll/ack


_HUB_LOCK = threading.Lock()
_HUBS: dict[tuple[str, str], _HostChan] = {}
_STATE_IO_LOCK = threading.Lock()  # 纯叶锁：序列化 clear_host 删盘与 sync 写盘，内部绝不嵌套其他锁（防旧 sync 复活状态文件，#739）


def _chan(hid: str) -> _HostChan:
    key = (str(_agent_dir()), str(hid))
    with _HUB_LOCK:
        ch = _HUBS.get(key)
        if ch is None:
            ch = _HostChan()
            _HUBS[key] = ch
        return ch


def signal_ephemeral_stop(hid: str) -> None:
    """设置临时 Agent 主机远程停止标志并立即唤醒在途 /api/agent/poll 长轮询（秒级响应，#739）。"""
    ch = _chan(hid)
    with ch.cond:
        ch.stop_requested = True
        ch.cond.notify_all()


def clear_host(hid: str) -> None:
    """删机或切回 SSH 时清理服务端缓存状态、待下发文件与在途指令。"""
    key = (str(_agent_dir()), str(hid))
    with _HUB_LOCK:
        ch = _HUBS.pop(key, None)
    if ch is not None:
        with ch.cond:
            ch.closed = True
            ch.pending.clear()
            for pc in ch.inflight.values():
                pc.result = {"ok": False, "rc": 1, "error": f"主机 {hid} 已移除或退出 Agent 通道"}
                pc.done.set()
            ch.inflight.clear()
            ch.cond.notify_all()
    with _STATE_IO_LOCK:
        for p in (_state_file(hid), _put_file(hid)):
            try:
                if p.exists():
                    p.unlink()
            except OSError:
                pass


# ---------------- Worker / Probe 代码包缓存（复用 workerctl.worker_bundle） ----------------
_BUNDLE_LOCK = threading.Lock()
_BUNDLE_CACHE: dict = {}


def bundle() -> dict:
    """复用 workerctl.worker_bundle() 与 committed('probe.py') 打包 main 上已提交代码，带 SHA-256 摘要。"""
    from . import workerctl as W
    head = ""
    try:
        r = subprocess.run(["git", "-C", str(W.HERE), "rev-parse", W.DEPLOY_REF], capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            head = r.stdout.strip()
    except OSError:
        head = ""
    with _BUNDLE_LOCK:
        if head and _BUNDLE_CACHE.get("head") == head:
            return dict(_BUNDLE_CACHE["data"])
    b64, pkg_names = W.worker_bundle()
    probe_src = W.committed("probe.py")
    h = hashlib.sha256()
    h.update(b64.encode("ascii"))
    h.update(b"\n--probe--\n")
    h.update(probe_src.encode("utf-8"))
    sha = h.hexdigest()
    data = {
        "sha256": sha,
        "bundle_b64": b64,
        "pkg_names": pkg_names,
        "probe_py": probe_src,
    }
    with _BUNDLE_LOCK:
        if head:
            _BUNDLE_CACHE["head"] = head
            _BUNDLE_CACHE["data"] = data
    return dict(data)


def _bundle_sha() -> str | None:
    try:
        return bundle()["sha256"]
    except Exception:  # noqa: BLE001 — 测试无 git 仓库时降级跳过热更新提示
        return None


def require_current_bundle(hid: str, feature: str) -> str | None:
    """核对在线 Agent 当前同步的 worker_sha 是否与本看板当前 bundle 一致（不一致返回中文原因，#871）。

    防止将 --dry-run / --cascade-after 等依赖新版 worker/ops.py 的指令派发给旧版 Agent（旧端会忽略新参数直接真实删行）。
    """
    want = _bundle_sha()
    if not want:
        return None
    st = _load_state(hid) or {}
    meta = st.get("meta") if isinstance(st.get("meta"), dict) else {}
    got = meta.get("worker_sha")
    if got == want:
        return None
    return (
        f"Agent 主机 {hid} 的 worker 包尚未同步到当前版本，暂不支持 {feature}；"
        "请待 Agent 自动同步或重启 labmon_agent 后重试"
    )


# ---------------- 探针规格汇总、状态读取与 put 文件管理 ----------------
def _apply_hb_overlay(hid: str, sf: Path, raw: dict, *, copy_top: bool = False) -> dict:
    """将进程内受磁盘 file_sig 守卫的纯心跳时间戳叠加到状态字典；copy_top=True 时不改动入参顶层字典。"""
    ch = _chan(hid)
    with ch.cond:
        hb_sig = ch.hb_sig
        hb_last = ch.hb_last_sync
        hb_clock = ch.hb_clock
        hb_probe_t = ch.hb_probe_t
    if hb_sig is not None and file_sig(sf) == hb_sig and hb_last > float(raw.get("last_sync") or 0):
        out = dict(raw) if copy_top else raw
        out["last_sync"] = hb_last
        out["clock"] = hb_clock
        if hb_probe_t is not None and isinstance(out.get("probe"), dict):
            out["probe"] = dict(out["probe"], t=hb_probe_t)
        return out
    return dict(raw) if copy_top else raw


def _load_state(hid: str) -> dict | None:
    """统一读取 Agent 主机最近同步状态：每次独立 load_json 反序列化（彻底隔离外部读者如 overview._annotate 的原地嵌套改写），
    并叠加受磁盘 file_sig 守卫的纯心跳时间戳。"""
    sf = _state_file(hid)
    raw = load_json(sf, None)
    if not isinstance(raw, dict):
        return None
    return _apply_hb_overlay(hid, sf, raw)


def has_put_file(hid: str, name: str) -> bool:
    """判断 Agent 主机最近一次待下发/已下发 put 缓存中是否包含指定文件（用于重启后仍触发空 hist_shared 清空）。"""
    files, _ = _load_put(hid)
    return name in files


def set_put(hid: str, put_files: dict | None) -> bool:
    """更新待下发给 Agent 的文件集（sched.json/eta.json/returned.json/hist_shared.json），变更时唤醒长轮询。"""
    if not put_files:
        return False
    clean = {}
    for k, v in put_files.items():
        if isinstance(k, str) and re.fullmatch(r"[A-Za-z0-9._-]+", k):
            clean[k] = v
    if not clean:
        return False
    # 对比签名时忽略各文件里的易变时间戳 t（与 overview._sig 同一口径）
    norm = {k: ({fk: fv for fk, fv in v.items() if fk != "t"} if isinstance(v, dict) else v) for k, v in clean.items()}
    sig = sync_content_hash(norm)
    ch = _chan(hid)
    with ch.cond:
        if ch.put_sig == sig and _put_file(hid).is_file():
            return False
        ch.put_sig = sig
        ch.put_ver += 1
        _agent_dir().mkdir(parents=True, exist_ok=True)
        save_json(_put_file(hid), {"sig": sig, "ver": ch.put_ver, "files": clean})
        ch.cond.notify_all()
        return True


def _load_put(hid: str) -> tuple[dict, str]:
    raw = load_json(_put_file(hid), None)
    if not isinstance(raw, dict):
        return {}, ""
    files = raw.get("files") if isinstance(raw.get("files"), dict) else {}
    return files, str(raw.get("sig") or "")


def push_put_now(h: dict, files: dict[str, dict], *, timeout: float = 15.0) -> tuple[bool, str]:
    """将指定 put 文件（如更新后的 sched.json）原子写入待下发缓存，并同步经在线 Agent 落盘到目标机（#481）。"""
    hid = str(h["id"])
    clean = {k: v for k, v in (files or {}).items() if isinstance(k, str) and re.fullmatch(r"[A-Za-z0-9._-]+", k) and isinstance(v, dict)}
    if not clean:
        return True, ""
    cur, _ = _load_put(hid)
    merged = {**cur, **clean}
    set_put(hid, merged)
    _, sig = _load_put(hid)
    if not is_online(hid):
        return False, f"Agent 主机 {hid} 当前离线"
    res = dispatch(hid, "sync_put", {"files": clean, "put_sig": sig}, timeout=timeout)
    if res.get("ok"):
        return True, ""
    return False, str(res.get("error") or res.get("out") or f"Agent 主机 {hid} 同步写入配置失败")


def register_probe_spec(hid: str, project_id: str, spec: dict) -> None:
    """登记某项目需要此 Agent 主机本地采集的探针规格（由 collect.py 每轮更新）。"""
    ch = _chan(hid)
    with ch.cond:
        ch.probe_specs[str(project_id)] = spec


def unregister_project(project_id: str, keep_hids: set[str] | None = None) -> None:
    """项目归档、删除或移出主机时，从当前状态目录下不再包含该项目的 Agent 主机注销其探针规格。"""
    pid = str(project_id)
    keep = keep_hids or set()
    ad = str(_agent_dir())
    with _HUB_LOCK:
        items = list(_HUBS.items())
    for (adir, hid), ch in items:
        if adir != ad or hid in keep:
            continue
        with ch.cond:
            ch.probe_specs.pop(pid, None)


def _is_wildcard_queue(q: dict) -> bool:
    """队列规格是否为通配符自动发现（discover 或 root/jobs 含 glob 通配符）。"""
    if q.get("discover"):
        return True
    s = f"{q.get('root') or ''}{q.get('jobs') or ''}"
    return any(c in s for c in "*?[")


def _merged_queue_id(q: dict) -> str:
    """为跨项目合并后的探针队列生成基于路径的唯一 ID，杜绝不同项目同名队列（如 train 或 auto）互相覆盖。"""
    key = f"{q.get('type') or ''}|{q.get('root') or ''}|{q.get('jobs') or ''}|{bool(q.get('discover'))}"
    return "q:" + hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def _merged_check_id(c: dict) -> str:
    """为跨项目合并后的自定义检查生成基于完整命令规格的唯一 ID，杜绝不同项目同名检查互相覆盖。"""
    payload = json.dumps({
        "if": c.get("if"),
        "cmd": c.get("cmd"),
        "detail": list(c.get("detail") or []),
        "timeout": c.get("timeout", 20),
    }, sort_keys=True, ensure_ascii=False)
    return "c:" + hashlib.sha1(payload.encode("utf-8")).hexdigest()[:16]


def _probe_checks_map(probe: dict | None) -> dict[str, dict]:
    """将探针结果中的 checks 规整为 {id: check_dict} 映射（probe_for_project 与 sync_wakes 共用）。"""
    raw_cs = (probe.get("checks") or []) if isinstance(probe, dict) else []
    if isinstance(raw_cs, list):
        return {str(x["id"]): x for x in raw_cs if isinstance(x, dict) and x.get("id")}
    if isinstance(raw_cs, dict):
        return {str(k): v for k, v in raw_cs.items() if isinstance(v, dict)}
    return {}


def _find_probe_queue(p_qs: dict, q: dict) -> dict | None:
    """只按唯一探针 ID 或路径键匹配当前项目队列，绝不误拿其他项目同名 id 的结果（probe_for_project 与 sync_wakes 共用）。"""
    mid = _merged_queue_id(q)
    if mid in p_qs and isinstance(p_qs[mid], dict):
        return p_qs[mid]
    qk = f"{q.get('root')}|{q.get('jobs')}"
    for qv in p_qs.values():
        if isinstance(qv, dict) and qv.get("_key") == qk:
            return qv
    # 兼容单项目未合并探针（条目未打 _key 时按原 id 回退）
    qid = q.get("id")
    if qid and qid in p_qs and isinstance(p_qs[qid], dict) and not p_qs[qid].get("_key"):
        return p_qs[qid]
    return None


def _find_probe_wildcard_queues(p_qs: dict, q: dict) -> dict[str, dict]:
    """匹配通配符自动发现队列在合并探针中的展开条目，返回 {sub_name: entry}（probe_for_project 与 sync_wakes 共用）。"""
    mid = _merged_queue_id(q)
    prefix_merged = mid + ":"
    found: dict[str, dict] = {}
    for pk, pv in p_qs.items():
        if isinstance(pk, str) and pk.startswith(prefix_merged) and isinstance(pv, dict):
            found[pk[len(prefix_merged):]] = pv
    if found:
        return found
    qid = str(q.get("id") or "")
    if not qid:
        return {}
    prefix_raw = qid + ":"
    for pk, pv in p_qs.items():
        if isinstance(pk, str) and pk.startswith(prefix_raw) and isinstance(pv, dict) and not pv.get("_key"):
            found[pk[len(prefix_raw):]] = pv
    return found


def _find_probe_check(p_cs: dict, c: dict) -> dict | None:
    """只按完整检查规格生成的唯一探针键匹配，绝不误拿其他项目同名检查的结果（probe_for_project 与 sync_wakes 共用）。"""
    mcid = _merged_check_id(c)
    if mcid in p_cs and isinstance(p_cs[mcid], dict):
        return p_cs[mcid]
    # 兼容单项目未合并探针（p_cs 不含任何 c: 合并键时按原 id 回退）
    cid = str(c.get("id") or "")
    if cid and cid in p_cs and isinstance(p_cs[cid], dict) and not any(k.startswith("c:") for k in p_cs):
        return p_cs[cid]
    return None


def _status_running_sig(st: dict | None) -> set[tuple]:
    if not isinstance(st, dict):
        return set()
    return {
        (r.get("project"), r.get("root"), r.get("queue"), r.get("name"), r.get("t0"))
        for r in (st.get("running") or [])
        if isinstance(r, dict)
    }


def _status_queues_sig(st: dict | None) -> set[tuple]:
    if not isinstance(st, dict):
        return set()
    return {
        (
            q.get("project"),
            q.get("root"),
            q.get("jobs"),
            q.get("paused"),
            bool(q.get("empty")),
            bool(q.get("sleeping")),
        )
        for q in (st.get("queues") or [])
        if isinstance(q, dict)
    }


def _probe_queue_state_sig(qv: dict | None) -> tuple | None:
    """提取单条队列探针结果中的非指标离散状态签名（忽略进度行、日志尾部、活动时间戳与推演 plan/dur）。"""
    if not isinstance(qv, dict):
        return None
    cur = tuple(sorted(
        (str(c.get("name")), bool(c.get("alive")), bool(c.get("stopped")))
        for c in (qv.get("current") or [])
        if isinstance(c, dict) and c.get("name")
    ))
    marks = qv.get("marks") if isinstance(qv.get("marks"), dict) else {}
    done_keys = tuple(sorted(k for k in marks if isinstance(k, str) and k.endswith(".done")))
    failed_keys = tuple(sorted(k for k in marks if isinstance(k, str) and k.endswith(".failed")))
    jobs = tuple(
        str(j.get("name"))
        for j in (qv.get("jobs") or [])
        if isinstance(j, dict) and j.get("name") is not None
    )
    wk = qv.get("worker") if isinstance(qv.get("worker"), dict) else {}
    wk_sig = (
        wk.get("held"),
        wk.get("dep"),
        wk.get("head"),
        wk.get("stuck"),
        bool(wk.get("sleeping")),
    )
    return (
        cur,
        done_keys,
        failed_keys,
        jobs,
        qv.get("paused"),
        bool(qv.get("lock_alive")),
        bool(qv.get("sleeping")),
        bool(qv.get("jobs_err")),
        wk_sig,
    )


def _project_probe_sig(probe: dict | None, spec: dict) -> tuple:
    """提取单个项目在探针结果中关心的队列与检查非指标状态签名。"""
    if not isinstance(probe, dict) or not isinstance(spec, dict):
        return ((), ())
    p_qs = probe.get("queues") if isinstance(probe.get("queues"), dict) else {}
    p_cs = _probe_checks_map(probe)
    q_sigs: list[tuple] = []
    for q in spec.get("queues") or []:
        if not isinstance(q, dict):
            continue
        qid = str(q.get("id") or "")
        if _is_wildcard_queue(q):
            sub_map = _find_probe_wildcard_queues(p_qs, q)
            q_sigs.append((qid, "glob", tuple(sorted((sk, _probe_queue_state_sig(sv)) for sk, sv in sub_map.items()))))
        else:
            q_sigs.append((qid, "one", _probe_queue_state_sig(_find_probe_queue(p_qs, q))))
    c_sigs: list[tuple] = []
    for c in spec.get("checks") or []:
        if not isinstance(c, dict) or not c.get("id"):
            continue
        found_c = _find_probe_check(p_cs, c)
        c_sigs.append((str(c["id"]), found_c.get("state") if isinstance(found_c, dict) else None))
    return (tuple(q_sigs), tuple(c_sigs))


def sync_wakes(
    prev: dict | None,
    status: dict | None,
    probe: dict | None,
    events: list[dict],
    usage: list[dict],
    probe_specs: dict[str, dict],
    was_offline: bool,
    *,
    stopped: str | None = None,
) -> tuple[bool, set[str]]:
    """计算 POST /api/agent/sync 应唤醒的采集线程集合（唯一实现，#542）。
    返回 (wake_overview, wake_projects)：
    - 例行 15s 心跳仅 GPU/显存/温度/loadavg/cgroup/时间戳/日志行等高频指标变化时返回 (False, set())；
    - 仅在离线恢复、首次收到探针、events/usage 新增、worker status 运行/队列/停用态变化、
      或某项目关心的 probe 队列/检查非指标状态跃迁时精确唤醒 overview 与对应项目。"""
    proj_ids = set(probe_specs.keys())
    prev_dict = prev if isinstance(prev, dict) else None
    prev_st = prev_dict.get("status") if prev_dict is not None else None
    prev_probe = prev_dict.get("probe") if (prev_dict is not None and isinstance(prev_dict.get("probe"), dict)) else None

    wake_overview = was_offline or bool(events) or bool(usage)
    if not wake_overview and prev_dict is not None:
        if (prev_st is None) != (status is None) or prev_dict.get("stopped") != stopped:
            wake_overview = True

    run_diff = _status_running_sig(prev_st) ^ _status_running_sig(status)
    q_diff = _status_queues_sig(prev_st) ^ _status_queues_sig(status)
    if run_diff or q_diff:
        wake_overview = True

    if not proj_ids:
        return wake_overview, set()

    if was_offline or (prev_probe is None and probe is not None):
        return wake_overview, set(proj_ids)

    wake_projects: set[str] = set()
    for row in events:
        p = row.get("project") or row.get("p")
        if isinstance(p, str) and p in proj_ids:
            wake_projects.add(p)
    for row in usage:
        p = row.get("project") or row.get("p")
        if isinstance(p, str) and p in proj_ids:
            wake_projects.add(p)
    for item in run_diff:
        p = item[0]
        if isinstance(p, str) and p in proj_ids:
            wake_projects.add(p)
    for item in q_diff:
        p = item[0]
        if isinstance(p, str) and p in proj_ids:
            wake_projects.add(p)

    if prev_probe is not None and probe is not None:
        for pid in proj_ids - wake_projects:
            spec = probe_specs.get(pid) or {}
            if _project_probe_sig(prev_probe, spec) != _project_probe_sig(probe, spec):
                wake_projects.add(pid)

    return wake_overview, wake_projects


def _merged_probe_spec(hid: str, h: dict) -> dict:
    """合并该主机上所有活跃项目登记的 probe_spec，供 Agent 本地一次运行 probe 满足全部项目（自动过滤已归档/已删项目）。"""
    from . import projects as PJ
    gone = PJ.archived()
    ch = _chan(hid)
    with ch.cond:
        for pid in [k for k in ch.probe_specs if k in gone]:
            ch.probe_specs.pop(pid, None)
        if CP.host_caps(h).source == "ephemeral":
            bound_pid = str(h.get("project") or "")
            specs = [sp for pid, sp in ch.probe_specs.items() if pid == bound_pid]
        else:
            specs = list(ch.probe_specs.values())
    mounts: list[str] = []
    checks_by_id: dict[str, dict] = {}
    queues_by_key: dict[tuple, dict] = {}
    explicit_jobs: set[str] = set()
    for sp in specs:
        for m in sp.get("mounts") or []:
            if m not in mounts:
                mounts.append(m)
        for c in sp.get("checks") or []:
            if isinstance(c, dict) and c.get("id"):
                mcid = _merged_check_id(c)
                if mcid not in checks_by_id:
                    checks_by_id[mcid] = dict(c, id=mcid)
        for q in sp.get("queues") or []:
            if not isinstance(q, dict):
                continue
            qk = (q.get("type"), q.get("root"), q.get("jobs"), bool(q.get("discover")))
            # 同一条清单在多个规格中出现时保留完整配置（若某一方未开 sleep_skip 则不短路）
            # 普通队列与通配符发现队列均分配跨项目唯一的路径探针 ID，避免同名 id（如 train / auto）互覆盖
            q_copy = dict(q)
            q_copy["id"] = _merged_queue_id(q_copy)
            prev = queues_by_key.get(qk)
            if prev is None:
                queues_by_key[qk] = q_copy
            elif prev.get("sleep_skip") and not q_copy.get("sleep_skip"):
                queues_by_key[qk] = q_copy
        for ej in sp.get("explicit_jobs") or []:
            explicit_jobs.add(str(ej))
    wh = h["worker_home"].rstrip("/")
    return {
        "mounts": mounts,
        "checks": list(checks_by_id.values()),
        "queues": list(queues_by_key.values()),
        "explicit_jobs": sorted(explicit_jobs),
        "worker_status": f"{wh}/hosts/{hid}/status.json",
        "worker_stale": STALE_S,
        "host": hid,
    }


def _host_cfg_payload(h: dict) -> dict:
    """同步响应里发给 Agent 的主机配置摘要（仅本机所需路径与资源策略，绝不含其他主机或用户私密信息）。"""
    caps = CP.host_caps(h)
    wenv = CP.host_env(h, caps=caps)
    restrict_projects = "LABMON_RESTRICT_PROJECTS" in wenv
    return {
        "id": str(h["id"]),
        "data_root": h.get("data_root") or STANDALONE_DATA_ROOT,
        "worker_home": h["worker_home"],
        "local_dir": h.get("local_dir"),
        "python": h.get("python") or "python3",
        "standalone": caps.home[0] != "shared",
        "auto_worker": h.get("worker") == "auto",
        "allow_outside_root": bool(h.get("allow_outside_root")),
        "user_root_prefix": h.get("user_root_prefix"),
        "allow_shared_gpu": bool(h.get("allow_shared_gpu")),
        "cpu_quota": h.get("cpu_quota"),
        "mem_quota_gb": h.get("mem_quota_gb"),
        "vram_quota_gb": h.get("vram_quota_gb"),
        "mps_vram_gb": h.get("mps_vram_gb"),
        "disk_warn_gb": h.get("disk_warn_gb"),
        "disk_stop_gb": h.get("disk_stop_gb"),
        "disk_quota_gb": h.get("disk_quota_gb"),
        "ka_bin": h.get("ka_bin"),
        "member_restrict": restrict_projects,
        "restrict_projects": restrict_projects,
        "worker_env": wenv,
    }


# ---------------- 协议端点核心逻辑：sync / poll / ack ----------------
def _clean_rows(raw, limit: int) -> list[dict]:
    if not isinstance(raw, list):
        return []
    out = [r for r in raw[-limit:] if isinstance(r, dict)]
    return out


def _clean_lines(raw, limit: int) -> list[str]:
    if not isinstance(raw, list):
        return []
    return [str(x)[:1000] for x in raw[-limit:] if isinstance(x, str) and x.strip()]


def _validate_ephemeral_payload(
    hid: str,
    bound_pid: str,
    *,
    status: dict | None,
    events: list[dict],
    usage: list[dict],
    regs: list[dict],
) -> None:
    """校验临时 Agent 上报的所有项目归属字段严格限定在令牌绑定的单项目 bound_pid 内（#739）：
    防止仅持有 proj-a 临时令牌的普通用户通过伪造 usage/events/regs/status 污染其他项目的统计、状态或跨主机依赖。"""
    if not bound_pid:
        raise U.Denied(403, f"临时主机 {hid} 未绑定有效项目，拒绝同步")
    for row in usage:
        p_main = row.get("project")
        p_short = row.get("p")
        if p_main is None and p_short is None:
            raise U.Denied(403, f"临时主机 {hid} 的用量记录缺少所属项目 {bound_pid}")
        if p_main is not None and str(p_main).strip() != bound_pid:
            raise U.Denied(403, f"临时主机 {hid} 仅限上报所属项目 {bound_pid} 的用量记录")
        if p_short is not None and str(p_short).strip() != bound_pid:
            raise U.Denied(403, f"临时主机 {hid} 仅限上报所属项目 {bound_pid} 的用量记录")
    for row in events:
        for pk in ("project", "p"):
            p_val = row.get(pk)
            if p_val is not None and str(p_val).strip() not in ("", bound_pid):
                raise U.Denied(403, f"临时主机 {hid} 仅限上报所属项目 {bound_pid} 的事件记录")
        if row.get("kind") == "override" and row.get("okind") in ("pause", "focus"):
            t_val = row.get("target")
            if t_val is not None and str(t_val).strip() not in ("", bound_pid):
                raise U.Denied(403, f"临时主机 {hid} 的调度覆盖事件仅限作用于所属项目 {bound_pid}")
    for row in regs:
        p_val = row.get("project")
        if p_val is None or str(p_val).strip() != bound_pid:
            raise U.Denied(403, f"临时主机 {hid} 仅限上报所属项目 {bound_pid} 的队列登记")
    if isinstance(status, dict):
        for key in ("running", "waiting", "external", "queues", "todo", "voided", "missing_needs", "cpu_over"):
            items = status.get(key)
            if not isinstance(items, list):
                continue
            for item in items:
                if not isinstance(item, dict):
                    continue
                p_val = item.get("project")
                if p_val is not None and str(p_val).strip() not in ("", bound_pid):
                    raise U.Denied(403, f"临时主机 {hid} 的状态仅限包含所属项目 {bound_pid} 的条目")
        if isinstance(status.get("overrides"), list):
            for ov in status["overrides"]:
                if not isinstance(ov, dict):
                    continue
                if ov.get("kind") in ("pause", "focus"):
                    t_val = ov.get("target")
                    if t_val is not None and str(t_val).strip() not in ("", bound_pid):
                        raise U.Denied(403, f"临时主机 {hid} 的调度覆盖状态仅限作用于所属项目 {bound_pid}")
        plan = status.get("plan")
        if isinstance(plan, dict) and isinstance(plan.get("lanes"), list):
            for ln in plan["lanes"]:
                if not isinstance(ln, dict):
                    continue
                p_val = ln.get("project")
                if p_val is not None and str(p_val).strip() not in ("", bound_pid):
                    raise U.Denied(403, f"临时主机 {hid} 的推演计划仅限包含所属项目 {bound_pid} 的条目")
        storage = status.get("storage")
        if isinstance(storage, dict) and isinstance(storage.get("projects"), dict):
            for p_val in storage["projects"].values():
                if p_val is not None and str(p_val).strip() not in ("", bound_pid):
                    raise U.Denied(403, f"临时主机 {hid} 的存储映射仅限包含所属项目 {bound_pid}")


def sync(
    hid: str,
    body: dict,
    *,
    t: float | None = None,
    instance_id: str | None = None,
    token_hash: str | None = None,
) -> tuple[dict, bool, set[str]]:
    """处理 POST /api/agent/sync：支持两级内容哈希跳过与清单级增量合并（#572），保存 Agent 上报状态并返回待下发配置、put 文件、探针规格与指令。
    返回 (响应 JSON, 是否应唤醒 overview 采集, 应唤醒的项目 id 集合)。"""
    LS.need("Agent 状态同步")
    t = time.time() if t is None else t
    h = _active_agent_host(hid, allow_offline_ephemeral=True, instance_id=instance_id)
    if h is None:
        raise U.Denied(401, f"主机 {hid} 未启用 Agent 通道或已归还")
    if not isinstance(body, dict):
        raise U.Denied(400, "sync 请求体须为 JSON 对象")

    status_unchanged_req = body.get("status_unchanged") is True
    probe_unchanged_req = body.get("probe_unchanged") is True
    probe_delta_req = body.get("probe_delta") is True
    if probe_unchanged_req and probe_delta_req:
        raise U.Denied(400, "probe_unchanged 与 probe_delta 不能同时为真")
    if not status_unchanged_req:
        raw_status = body.get("status")
        if raw_status is not None and not isinstance(raw_status, dict):
            raise U.Denied(400, "status 须为对象或 null")
    else:
        raw_status = None

    client_status_sha = body.get("status_sha") if isinstance(body.get("status_sha"), str) and body.get("status_sha") else None
    client_probe_sha = body.get("probe_sha") if isinstance(body.get("probe_sha"), str) and body.get("probe_sha") else None
    status_error = str(body.get("status_error"))[:300] if body.get("status_error") else None
    clock_raw = body.get("clock")
    try:
        clock = int(clock_raw) if clock_raw is not None and not isinstance(clock_raw, bool) else round(t)
    except (TypeError, ValueError):
        clock = round(t)
    stopped = str(body.get("stopped")).strip()[:200] if body.get("stopped") else None
    worker_alive = body["worker_alive"] if isinstance(body.get("worker_alive"), bool) else None   # 状态过期时 Agent 核实的 worker 进程在不在（#599）
    log_lines = _clean_lines(body.get("log_lines"), LOG_MAX_LINES)
    events = _clean_rows(body.get("events"), EVENTS_MAX_ROWS)
    usage = _clean_rows(body.get("usage"), USAGE_MAX_ROWS)
    regs = _clean_rows(body.get("regs"), 500)
    meta = body.get("meta") if isinstance(body.get("meta"), dict) else {}
    clean_meta = {
        k: meta.get(k)
        for k in ("os", "release", "arch", "is_wsl", "py", "gpus", "data_root", "free_gb", "writable", "worker_sha", "agent_ver")
        if k in meta
    }

    ch = _chan(hid)
    with ch.sync_lock:
        sf = _state_file(hid)
        prev_disk = load_json(sf, None)
        if not isinstance(prev_disk, dict):
            prev_disk = None
        prev = _apply_hb_overlay(hid, sf, prev_disk, copy_top=True) if prev_disk is not None else None
        was_offline = not isinstance(prev, dict) or (t - float(prev.get("last_sync") or 0)) > AGENT_STALE_S
        disk_sig = file_sig(sf) if prev_disk is not None else None
        trusted = disk_sig is not None and disk_sig == ch.saved_sig   # 落盘是本进程写的：摘要字段可直接用

        # 1. status：整份内容哈希（含 t，防 STALE_S 误判）与上次落盘一致才复用；缺基线或失配保留旧落盘并要求下一轮全量
        prev_st = prev_disk.get("status") if (prev_disk is not None and isinstance(prev_disk.get("status"), dict)) else None
        status_reused = False
        if status_unchanged_req:
            base_st_sha = None
            if prev_st is not None:
                cached = prev_disk.get("status_sha") if trusted else None
                base_st_sha = cached if isinstance(cached, str) and cached else sync_content_hash(prev_st)
            status, status_sha = prev_st, base_st_sha
            if base_st_sha is not None and client_status_sha == base_st_sha:
                status_reused = True
                need_full_status = not ch.status_verified   # 服务端重启后首次：当轮复用落盘防闪烁，下一轮全量校准
            else:
                need_full_status = True
                ch.status_verified = False
        else:
            status = raw_status
            status_sha = sync_content_hash(status) if isinstance(status, dict) else None
            need_full_status = False
            ch.status_verified = True

        # 2. probe：Level 1 整份跳过 / Level 2 清单级增量合并 / 全量覆盖（兼容旧 Agent）；
        #    哈希经 probe_hashes 每条清单只序列化一次，复用落盘里已核对过的 probe_sha / probe_queue_shas，不重复整份重算（#572 审查）
        prev_pr = prev_disk.get("probe") if (prev_disk is not None and isinstance(prev_disk.get("probe"), dict)) else None
        if prev_pr is None:
            prev_pr_sha, prev_q_shas = None, {}
        elif trusted and isinstance(prev_disk.get("probe_sha"), str) and prev_disk.get("probe_sha") and isinstance(prev_disk.get("probe_queue_shas"), dict):
            prev_pr_sha, prev_q_shas = prev_disk["probe_sha"], prev_disk["probe_queue_shas"]
        else:
            prev_pr_sha, prev_q_shas = probe_hashes(prev_pr)
        probe_reused = probe_merged = False
        if probe_unchanged_req or probe_delta_req:
            probe, probe_sha, probe_queue_shas = prev_pr, prev_pr_sha, prev_q_shas
            ok = False
            if probe_unchanged_req:
                if prev_pr_sha is not None and client_probe_sha == prev_pr_sha:
                    pt = body.get("probe_t")
                    if isinstance(pt, (int, float)) and not isinstance(pt, bool):
                        probe = dict(prev_pr, t=pt)
                    elif isinstance(prev, dict) and isinstance(prev.get("probe"), dict) and prev["probe"].get("t") is not None:
                        probe = dict(prev_pr, t=prev["probe"]["t"])
                    probe_reused = ok = True
            elif client_probe_sha is not None:
                raw_unchanged_qs = body.get("probe_unchanged_queues")
                merged, m_sha, m_q_shas, merge_err = merge_probe_delta(
                    prev_pr, body.get("probe"), raw_unchanged_qs if isinstance(raw_unchanged_qs, dict) else {},
                    expected_probe_sha=client_probe_sha, prev_queue_shas=prev_q_shas,
                )
                if merge_err is None:
                    probe, probe_sha, probe_queue_shas = merged, m_sha, m_q_shas
                    probe_merged = ok = True
            if ok:
                need_full_probe = not ch.probe_verified   # 服务端重启后首次：本轮已核对可采纳，下一轮全量校准
            else:
                # 缺基线、清单缺失或哈希失配：拒收残缺增量，保留旧落盘并要求下一轮全量补发
                need_full_probe = True
                ch.probe_verified = False
        else:
            probe = body.get("probe") if isinstance(body.get("probe"), dict) else None
            probe_sha, probe_queue_shas = probe_hashes(probe)
            need_full_probe = False
            ch.probe_verified = True

        # 返回 200 确认客户端游标前，立即复用 overview 唯一历史落盘逻辑持久化全部增量 events / usage，
        # 避免连续补传速度超过 overview 采集速度时因内存/状态文件截断而丢历史（#402）
        is_eph = CP.host_caps(h).source == "ephemeral"
        ephemeral_meta = body.get("ephemeral_meta") if (is_eph and isinstance(body.get("ephemeral_meta"), dict)) else None
        eph_res: dict | None = None
        bound_pid = str(h.get("project") or "").strip() if is_eph else ""
        if is_eph:
            # 落盘任何临时实例状态、事件与用量前，先严格核对载荷全部归属令牌绑定项目，防止跨项目污染（#739）
            _validate_ephemeral_payload(
                hid, bound_pid, status=status, events=events, usage=usage, regs=regs,
            )
            # 再在 ephemeral 锁内按 instance_id 原子核对并更新临时实例状态：
            # 若同名主机已被新实例接替，直接 401 拒绝，绝不写入旧实例的 events/usage/state 或吊销新令牌（#739）
            from . import ephemeral as EP
            eph_res = EP.sync_agent_state(
                hid,
                status=status,
                meta=ephemeral_meta,
                usage=usage,
                client_clock=clock,
                instance_id=instance_id,
                t=t,
            )
            if not eph_res or eph_res.get("stale_instance"):
                raise U.Denied(401, f"临时主机 {hid} 已被新实例接替，忽略过期同步")
            if not eph_res.get("closing"):
                h = EP.active_agent_host(hid) or h
        saved_usage = usage
        if events or usage:
            from . import overview as OV
            sd = OV.state_dir()
            if events:
                OV._keep_log(sd, hid, events, t)
            if usage:
                st_idx = status if isinstance(status, dict) else (prev.get("status") if isinstance(prev, dict) else None)
                gpu_idx = {
                    g["uuid"]: g["i"]
                    for g in ((st_idx or {}).get("info") or {}).get("gpus") or []
                    if isinstance(g, dict) and g.get("uuid") is not None and g.get("i") is not None
                }
                if is_eph:
                    # 临时 Agent 主机补全规格与 CU 速率元数据，使 /api/ephemeral/usage 与 spec_cu_rates 透明兼容（#739）
                    accel_v = (ephemeral_meta or {}).get("accel") or h.get("accel")
                    if not accel_v:
                        gs_i = ((st_idx or {}).get("info") or {}).get("gpus") or []
                        if gs_i and isinstance(gs_i[0], dict):
                            accel_v = gs_i[0].get("name")
                    cu_v = (ephemeral_meta or {}).get("cu_rate") if (ephemeral_meta and ephemeral_meta.get("cu_rate") is not None) else h.get("cu_rate")
                    mem_info = ((st_idx or {}).get("info") or {}).get("mem")
                    mem_gb = mem_info.get("limit") if isinstance(mem_info, dict) else None
                    enriched_usage = []
                    for row in usage:
                        r2 = dict(row)
                        r2["project"] = bound_pid
                        r2["eph"] = 1
                        if accel_v and not r2.get("accel"):
                            r2["accel"] = accel_v
                        if cu_v is not None and r2.get("cu_rate") is None:
                            r2["cu_rate"] = cu_v
                        if isinstance(mem_gb, (int, float)) and mem_gb > 0 and r2.get("mem_gb") is None:
                            r2["mem_gb"] = round(float(mem_gb), 2)
                        enriched_usage.append(r2)
                    saved_usage = enriched_usage
                    OV._keep_usage(sd, hid, enriched_usage, t, gpu_idx)
                else:
                    OV._keep_usage(sd, hid, usage, t, gpu_idx)

        # 状态文件仅保留最近窗口供 overview._host_entry 展示 e["done"][-60:]，完整历史已安全落盘
        prev_events = prev_disk.get("events") if isinstance(prev_disk, dict) and isinstance(prev_disk.get("events"), list) else []
        prev_usage = prev_disk.get("usage") if isinstance(prev_disk, dict) and isinstance(prev_disk.get("usage"), list) else []
        recent_events = (prev_events + events)[-60:] if events else prev_events[-60:]
        recent_usage = (prev_usage + saved_usage)[-60:] if saved_usage else prev_usage[-60:]
        if not log_lines and isinstance(prev_disk, dict) and isinstance(prev_disk.get("log"), list):
            log_lines = prev_disk["log"][-LOG_MAX_LINES:]

        is_eph_closing = bool(is_eph and eph_res and eph_res.get("closing"))
        # 纯心跳零变化时在 HEARTBEAT_PERSIST_S 窗口内跳过重盘重写，仅更新受 file_sig 守卫的内存心跳叠加层；
        # 临时 Agent 终态 closing=True 时 events/usage 已直落 SQLite，不再重写 state 文件避免清理后复活（#739）
        disk_last = float(prev_disk.get("last_sync") or 0) if prev_disk is not None else 0.0
        skip_persist = (
            prev_disk is not None
            and disk_sig is not None
            and not was_offline
            and not need_full_status
            and not need_full_probe
            and (status_reused or (status is None and prev_disk.get("status") is None))
            and (probe_reused or (probe is None and prev_disk.get("probe") is None))
            and not events
            and not usage
            and status_error == prev_disk.get("status_error")
            and stopped == prev_disk.get("stopped")
            and worker_alive == prev_disk.get("worker_alive")
            and log_lines == (prev_disk.get("log") or [])
            and regs == (prev_disk.get("regs") or [])
            and clean_meta == (prev_disk.get("meta") or {})
            and prev_disk.get("status_sha") == status_sha
            and prev_disk.get("probe_sha") == probe_sha
            and 0.0 <= (t - disk_last) < HEARTBEAT_PERSIST_S
        )
        if is_eph_closing:
            pass
        elif skip_persist:
            with ch.cond:
                if ch.closed or (instance_id and ch.instance_id and ch.instance_id != instance_id):
                    raise U.Denied(401, f"临时主机 {hid} 通道已关闭或已被新实例接替")
                ch.hb_sig = disk_sig
                ch.hb_last_sync = round(t, 3)
                ch.hb_clock = clock
                ch.hb_probe_t = probe.get("t") if isinstance(probe, dict) else None
        else:
            rec = {
                "host_id": hid,
                "last_sync": round(t, 3),
                "clock": clock,
                "status": status,
                "status_sha": status_sha,
                "status_error": status_error,
                "stopped": stopped,
                "worker_alive": worker_alive,
                "log": log_lines,
                "events": recent_events,
                "usage": recent_usage,
                "regs": regs,
                "probe": probe,
                "probe_sha": probe_sha,
                "probe_queue_shas": probe_queue_shas,
                "meta": clean_meta,
            }
            raw = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))   # 同 save_json 的写法，序列化一次兼作总量核对
            if probe_merged and len(raw.encode("utf-8")) > SYNC_MAX_BYTES:
                # 合并后的记录也守单次 sync 上限：未变清单不随请求体计入 16 MiB，防止逐轮只增不删把落盘撑大（#572 审查）；
                # 拒收这次合并、保留旧 probe，要求全量（全量请求自身受请求体上限约束）
                probe, probe_sha, probe_queue_shas = prev_pr, prev_pr_sha, prev_q_shas
                need_full_probe = True
                ch.probe_verified = False
                rec.update(probe=probe, probe_sha=probe_sha, probe_queue_shas=probe_queue_shas)
                raw = json.dumps(rec, ensure_ascii=False, separators=(",", ":"))
            with _STATE_IO_LOCK:
                if ch.closed or (instance_id and ch.instance_id and ch.instance_id != instance_id):
                    raise U.Denied(401, f"临时主机 {hid} 通道已关闭或已被新实例接替")
                _agent_dir().mkdir(parents=True, exist_ok=True)
                write_atomic(sf, raw)
                ch.saved_sig = file_sig(sf)
            with ch.cond:
                ch.hb_sig = None

        # 同步更新令牌元数据中的 os / arch / agent_ver（仅变化时写盘；按 token_hash 精准更新避免误改新实例令牌）
        _update_token_meta(hid, clean_meta, token_hash=token_hash)

        merged_spec = _merged_probe_spec(hid, h)

        with ch.cond:
            cmds = list(ch.pending)
            ch.pending.clear()
            probe_specs = dict(ch.probe_specs)

        put_files, put_sig = _load_put(hid)
        client_put_sig = str(body.get("put_sig") or "")
        send_put = put_files if (put_files and put_sig != client_put_sig) else None

        wake_overview, wake_projects = sync_wakes(
            prev, status, probe, events, usage, probe_specs, was_offline, stopped=stopped,
        )

    eph_action: str | None = None
    if is_eph and eph_res:
        from . import ephemeral as EP
        if eph_res.get("wake"):
            wake_overview = True
            if eph_res.get("project"):
                wake_projects.add(str(eph_res["project"]))
        if eph_res.get("want_stop") and not eph_res.get("closing"):
            eph_action = "stop"
        if eph_res.get("closing"):
            EP.finalize_closed_agent(hid, instance_id=instance_id, token_hash=token_hash)

    resp = {
        "ok": True,
        "server_time": round(t, 3),
        "sync_interval": SYNC_INTERVAL_S,
        "host_cfg": _host_cfg_payload(h),
        "probe_spec": merged_spec,
        "put": send_put,
        "put_sig": put_sig,
        "worker_bundle_sha": _bundle_sha(),
        "commands": cmds,
        "status_sha": status_sha,
        "probe_sha": probe_sha,
        "probe_queue_shas": probe_queue_shas,
        "need_full_status": need_full_status,
        "need_full_probe": need_full_probe,
    }
    if eph_action:
        resp["action"] = eph_action
    return resp, wake_overview, wake_projects


def _update_token_meta(hid: str, meta: dict, *, token_hash: str | None = None) -> None:
    os_v = str(meta.get("os") or "")[:32] or None
    arch_v = str(meta.get("arch") or "")[:32] or None
    ver_v = str(meta.get("agent_ver") or "")[:40] or None
    if not (os_v or arch_v or ver_v):
        return
    if token_hash is not None:
        cur = _read_tokens()["tokens"].get(token_hash)
    else:
        cur = token_info(hid)
    if not isinstance(cur, dict) or (cur.get("os") == os_v and cur.get("arch") == arch_v and cur.get("agent_ver") == ver_v):
        return
    with _edit_tokens() as d:
        if token_hash is not None:
            v = d["tokens"].get(token_hash)
            targets = [v] if isinstance(v, dict) and v.get("host_id") == str(hid) else []
        else:
            targets = [v for v in d["tokens"].values() if isinstance(v, dict) and v.get("host_id") == str(hid)]
        for v in targets:
            if os_v:
                v["os"] = os_v
            if arch_v:
                v["arch"] = arch_v
            if ver_v:
                v["agent_ver"] = ver_v


def wake_pollers() -> None:
    """服务端停机/重启前唤醒所有在途 /api/agent/poll 长轮询（#526）。"""
    with _HUB_LOCK:
        chans = list(_HUBS.values())
    for ch in chans:
        with ch.cond:
            ch.cond.notify_all()


def poll(hid: str, timeout: float = POLL_MAX_S, *, since_put_sig: str = "",
         stop_ev: threading.Event | None = None, instance_id: str | None = None) -> dict:
    """处理 GET /api/agent/poll：轻量长轮询等待控制指令或 put 文件更新。
    临时 Agent 携带 instance_id：通道被关闭或已被同名新实例接替时立即抛 401，防止旧实例偷走新实例的 pending 指令（#739）。"""
    LS.need("Agent 长轮询")
    wait_s = max(0.0, min(float(timeout), float(POLL_MAX_S)))
    ch = _chan(hid)
    deadline = time.monotonic() + wait_s
    with ch.cond:
        if ch.closed or (instance_id and ch.instance_id and ch.instance_id != instance_id):
            raise U.Denied(401, f"临时主机 {hid} 通道已关闭或已被新实例接替")
        ch.pollers += 1
        try:
            while True:
                if ch.closed or (instance_id and ch.instance_id and ch.instance_id != instance_id):
                    raise U.Denied(401, f"临时主机 {hid} 通道已关闭或已被新实例接替")
                if stop_ev is not None and stop_ev.is_set():
                    return {"ok": True, "commands": [], "has_put": False, "put_sig": ch.put_sig,
                            "server_time": round(time.time(), 3), "shutting_down": True}
                if ch.stop_requested:
                    cmds = list(ch.pending)
                    ch.pending.clear()
                    return {"ok": True, "commands": cmds, "has_put": bool(ch.put_sig and ch.put_sig != since_put_sig),
                            "put_sig": ch.put_sig, "server_time": round(time.time(), 3), "action": "stop"}
                if ch.pending:
                    cmds = list(ch.pending)
                    ch.pending.clear()
                    return {"ok": True, "commands": cmds, "has_put": bool(ch.put_sig and ch.put_sig != since_put_sig),
                            "put_sig": ch.put_sig, "server_time": round(time.time(), 3)}
                if since_put_sig and ch.put_sig and ch.put_sig != since_put_sig:
                    return {"ok": True, "commands": [], "has_put": True, "put_sig": ch.put_sig,
                            "server_time": round(time.time(), 3)}
                rem = deadline - time.monotonic()
                if rem <= 0:
                    return {"ok": True, "commands": [], "has_put": False, "put_sig": ch.put_sig,
                            "server_time": round(time.time(), 3)}
                ch.cond.wait(timeout=rem)
        finally:
            ch.pollers = max(0, ch.pollers - 1)


def ack(hid: str, body: dict, *, instance_id: str | None = None) -> dict:
    """处理 POST /api/agent/ack：接收 Agent 指令执行结果并唤醒等待中的上层调用。"""
    LS.need("Agent 指令回执")
    if not isinstance(body, dict):
        raise U.Denied(400, "ack 请求体须为 JSON 对象")
    cid = str(body.get("cmd_id") or "").strip()
    if not cid:
        raise U.Denied(400, "缺少 cmd_id")
    res = {
        "ok": bool(body.get("ok")),
        "rc": int(body.get("rc")) if isinstance(body.get("rc"), int) and not isinstance(body.get("rc"), bool) else (0 if body.get("ok") else 1),
        "out": str(body.get("out") or ""),
        "data": body.get("data") if isinstance(body.get("data"), (dict, list)) else None,
        "error": str(body.get("error") or "") or None,
    }
    ch = _chan(hid)
    with ch.cond:
        if ch.closed or (instance_id and ch.instance_id and ch.instance_id != instance_id):
            raise U.Denied(401, f"临时主机 {hid} 通道已关闭或已被新实例接替")
        pc = ch.inflight.pop(cid, None)
        if pc is not None:
            pc.result = res
            pc.done.set()
            return {"ok": True, "matched": True}
    return {"ok": True, "matched": False}


# ---------------- 服务端同步派发控制指令 ----------------
def is_online(hid: str, t: float | None = None) -> bool:
    """Agent 此刻是否在线（最近 AGENT_STALE_S 秒内有 sync，或正挂着活跃长轮询连接）。"""
    t = time.time() if t is None else t
    ch = _chan(hid)
    with ch.cond:
        if ch.pollers > 0:
            return True
    st = _load_state(hid)
    if not isinstance(st, dict) or not st.get("last_sync"):
        return False
    return (t - float(st["last_sync"])) <= AGENT_STALE_S


def reported_data_root(hid: str) -> str | None:
    """返回 Agent 最近一次同步上报的已展开工作根目录绝对路径；未上报返回 None。"""
    st = _load_state(hid)
    if not isinstance(st, dict):
        return None
    meta = st.get("meta")
    if not isinstance(meta, dict):
        return None
    dr = meta.get("data_root")
    return str(dr).strip() if isinstance(dr, str) and dr.strip() else None


def host_runtime_view(hid: str, t: float | None = None) -> dict:
    """脱敏的 Agent 运行态摘要（供 /api/hosts 与外部机抽屉展示）。"""
    t = time.time() if t is None else t
    st = _load_state(hid) or {}
    ti = token_info(hid)
    last_sync = st.get("last_sync")
    online = is_online(hid, t)
    meta = st.get("meta") if isinstance(st.get("meta"), dict) else {}
    return {
        "online": online,
        "last_sync": last_sync,
        "token_prefix": ti.get("prefix") if ti else None,
        "token_set": ti is not None,
        "os": meta.get("os") or (ti.get("os") if ti else None),
        "arch": meta.get("arch") or (ti.get("arch") if ti else None),
        "agent_ver": meta.get("agent_ver") or (ti.get("agent_ver") if ti else None),
    }


def dispatch(hid: str, op: str, payload: dict | None = None, *, timeout: float = CMD_TIMEOUT_S,
             need_primary: bool = True) -> dict:
    """向在线 Agent 派发一条白名单结构化控制指令并同步等待回执。"""
    if need_primary:
        LS.need(f"Agent 控制指令 {op}")
    if op not in ALLOWED_OPS:
        raise ValueError(f"禁止派发未在白名单内的 Agent 动作：{op!r}")
    if _active_agent_host(hid) is None:
        return {"ok": False, "rc": 255, "out": "", "data": None, "error": f"主机 {hid} 未启用 Agent 通道或已归还"}
    if not is_online(hid):
        return {"ok": False, "rc": 255, "out": "", "data": None, "error": f"Agent 主机 {hid} 当前离线，请确认目标机上的 labmon_agent 正在运行"}
    cid = secrets.token_hex(12)
    msg = {"cmd_id": cid, "op": op, "payload": payload or {}, "t": round(time.time(), 3)}
    pc = _PendingCmd(cmd_id=cid, op=op, payload=payload or {}, created=time.time(), done=threading.Event())
    ch = _chan(hid)
    with ch.cond:
        ch.inflight[cid] = pc
        ch.pending.append(msg)
        ch.cond.notify_all()
    if not pc.done.wait(timeout=timeout):
        with ch.cond:
            ch.inflight.pop(cid, None)
            ch.pending[:] = [c for c in ch.pending if c.get("cmd_id") != cid]
        return {"ok": False, "rc": 255, "out": "", "data": None, "error": f"Agent 主机 {hid} 执行 {op} 超时（{int(timeout)} 秒）"}
    return pc.result or {"ok": False, "rc": 1, "out": "", "data": None, "error": "Agent 返回空回执"}


# ---------------- 上层模块统一传输适配器 ----------------
def fetch_overview(h: dict, put: dict | None = None, t: float | None = None) -> tuple[dict | None, str | None]:
    """供 overview.collect 调用：更新待下发 put 文件，并返回 Agent 最近同步的状态字典或离线错误。"""
    t = time.time() if t is None else t
    hid = str(h["id"])
    if put:
        set_put(hid, put)
    st = _load_state(hid)
    if not isinstance(st, dict) or not st.get("last_sync"):
        return None, "等待 Agent 首次连接"
    age = t - float(st["last_sync"])
    if age > AGENT_STALE_S:
        return None, f"Agent 心跳超时（{round(age)} 秒未同步）"
    return st, None


def probe_for_project(cfg: dict, host: dict, now: float | None = None) -> tuple[dict | None, str | None]:
    """供 collect.py 调用：登记本项目探针规格并取回 Agent 上报的探针结果（缺失目标队列且在线时触发即时探针）。"""
    from . import collect as C
    now = time.time() if now is None else now
    hid = str(host["id"])
    spec = C.probe_spec(cfg, host)
    register_probe_spec(hid, str(cfg["id"]), spec)

    st = _load_state(hid)
    if not isinstance(st, dict) or not st.get("last_sync"):
        return None, "等待 Agent 首次连接"
    age = now - float(st["last_sync"])
    if age > AGENT_STALE_S:
        return None, f"Agent 心跳超时（{round(age)} 秒未同步）"

    probe = st.get("probe") if isinstance(st.get("probe"), dict) else None
    want_qs = [q for q in spec.get("queues") or [] if not _is_wildcard_queue(q)]
    want_cs = [c for c in spec.get("checks") or [] if isinstance(c, dict) and c.get("id")]
    p_qs = (probe.get("queues") or {}) if probe else {}
    p_cs = _probe_checks_map(probe)

    # 若探针结果缺失本项目任一普通队列或自定义检查（例如刚 worker add 或首次采集），在线时同步触发一次 probe_now
    need_now = probe is None
    if not need_now and want_qs:
        for q in want_qs:
            if _find_probe_queue(p_qs, q) is None:
                need_now = True
                break
    if not need_now and want_cs:
        for c in want_cs:
            if _find_probe_check(p_cs, c) is None:
                need_now = True
                break
    if need_now:
        res = dispatch(hid, "probe_now", {"spec": spec}, timeout=20.0, need_primary=False)
        if res.get("ok") and isinstance(res.get("data"), dict):
            return res["data"], None
        if probe is None:
            return None, res.get("error") or "Agent 暂未上报探针数据"

    # 只回映当前项目 spec 声明的队列与检查，按本项目自己的 id 索引，不混入其他项目的结果
    out = dict(probe)
    mapped_q: dict = {}
    for q in spec.get("queues") or []:
        qid = q.get("id")
        if not qid:
            continue
        if _is_wildcard_queue(q):
            for sub_name, pv in _find_probe_wildcard_queues(p_qs, q).items():
                item = dict(pv)
                if isinstance(item.get("discovered"), dict):
                    item["discovered"] = dict(item["discovered"], **{"from": qid})
                mapped_q[f"{qid}:{sub_name}"] = item
            continue
        found = _find_probe_queue(p_qs, q)
        if found is not None:
            mapped_q[qid] = found
    out["queues"] = mapped_q
    mapped_c: list[dict] = []
    for c in want_cs:
        found_c = _find_probe_check(p_cs, c)
        if found_c is not None:
            mapped_c.append(dict(found_c, id=str(c["id"])))
    out["checks"] = mapped_c
    return out, None


def worker_run_out(h: dict, sub: str, args: list[str], gpus: str | None = None, **opts) -> tuple[int, str]:
    """供 workerctl.run_out 分发到 Agent 主机的统一实现。"""
    hid = str(h["id"])
    caps = CP.host_caps(h)
    user_fence = opts.pop("user_fence", None)
    user_fence_child = bool(opts.pop("user_fence_child", False))
    env = CP.host_env(
        h,
        user_fence=user_fence if sub in ("add", "fit") else None,
        user_fence_child=user_fence_child,
        caps=caps,
    )
    if sub == "start":
        deploy = opts.pop("deploy", True)
        payload = {
            "host": hid,
            "deploy": deploy,
            "standalone": caps.home[0] != "shared",
            "worker_home": h["worker_home"],
            "python": h.get("python") or "python3",
            "env": env,
            "bundle_sha": _bundle_sha(),
        }
        res = dispatch(hid, "worker_start", payload, timeout=START_TIMEOUT_S)
        return int(res.get("rc", 0 if res.get("ok") else 1)), (res.get("out") or res.get("error") or "")
    if sub == "stop":
        payload = {
            "host": hid,
            "worker_home": h["worker_home"],
            "python": h.get("python") or "python3",
            "env": env,
            "reason": None,
        }
        res = dispatch(hid, "worker_stop", payload, timeout=CMD_TIMEOUT_S)
        return int(res.get("rc", 0 if res.get("ok") else 1)), (res.get("out") or res.get("error") or "")
    if sub not in ALLOWED_WORKER_SUBS:
        return 2, f"不支持经 Agent 执行 worker {sub}"
    clean_opts = {k: v for k, v in opts.items() if v is not None and v is not False}
    payload = {
        "host": hid,
        "sub": "ls" if sub == "status" else sub,
        "args": list(args),
        "gpus": gpus,
        "opts": clean_opts,
        "worker_home": h["worker_home"],
        "python": h.get("python") or "python3",
        "env": env,
    }
    need_p = sub in ("add", "rm", "limit") or (sub == "clean" and bool(opts.get("yes")))
    res = dispatch(hid, "worker_cmd", payload, timeout=CMD_TIMEOUT_S, need_primary=need_p)
    return int(res.get("rc", 0 if res.get("ok") else 1)), (res.get("out") or res.get("error") or "")


def override_one(h: dict, action: str, kind: str, target: str | None = None, *,
                 until: float | None = None, now: bool = False, at: float | None = None,
                 keep: dict | None = None, once: bool = False, by: str | None = None,
                 expect_by: str | None = None) -> dict:
    """供 workerctl.override_each 分发到 Agent 主机。"""
    hid = str(h["id"])
    payload = {
        "host": hid, "action": action, "kind": kind, "target": target,
        "until": until, "now": bool(now), "at": at, "keep": keep,
        "once": bool(once), "by": by, "expect_by": expect_by,
        "worker_home": h["worker_home"], "python": h.get("python") or "python3",
        "env": CP.host_env(h),
    }
    res = dispatch(hid, "override", payload, timeout=CMD_TIMEOUT_S)
    return {"host": hid, "rc": int(res.get("rc", 0 if res.get("ok") else 1)),
            "out": res.get("out") or res.get("error") or ""}


def reset_hist(h: dict, project: str, *, tag: str | None = None, name: str | None = None, all_tags: bool = False) -> dict:
    """供 workerctl.reset_hist 分发到 Agent 主机。"""
    hid = str(h["id"])
    payload = {"worker_home": h["worker_home"], "project": project, "tag": tag, "name": name}
    if all_tags:
        payload["all_tags"] = True
    res = dispatch(hid, "reset_hist", payload, timeout=CMD_TIMEOUT_S)
    d = res.get("data") if isinstance(res.get("data"), dict) else {}
    return {
        "hosts": [hid], "via": hid, "home": h["worker_home"],
        "rc": int(res.get("rc", 0 if res.get("ok") else 1)),
        "t": d.get("t"), "name": d.get("name"),
        "out": res.get("out") or res.get("error") or "",
    }


def project_init(h: dict, name: str | None, *, proj_rel: str | None = None, proj_base: str | None = None) -> tuple[int, str]:
    """供 workerctl.project_init 分发到 Agent 主机。"""
    from . import workerctl as W
    hid = str(h["id"])
    if name and not re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", name):
        return 2, f"项目目录名含非法字符：{name!r}"
    is_local = CP.host_caps(h).home[0] != "shared"
    readme_name = "data_root_standalone_readme.md" if is_local else "data_root_readme.md"
    try:
        readme = W.committed(readme_name)
    except Exception:  # noqa: BLE001
        readme = (W.HERE / readme_name).read_text(encoding="utf-8")
    payload: dict = {
        "data_root": h.get("data_root") or STANDALONE_DATA_ROOT,
        "standalone": is_local,
        "name": name,
        "readme": readme,
    }
    if proj_rel:
        payload["proj_rel"] = proj_rel
    if proj_base:
        payload["proj_base"] = proj_base
    res = dispatch(hid, "project_init", payload, timeout=CMD_TIMEOUT_S)
    return int(res.get("rc", 0 if res.get("ok") else 1)), (res.get("out") or res.get("error") or "")


def clear_stopped(h: dict) -> tuple[bool, str]:
    hid = str(h["id"])
    res = dispatch(hid, "clear_stopped", {"host": hid, "worker_home": h["worker_home"]}, timeout=15.0)
    if res.get("ok"):
        return True, f"已清除 {hid} 的停用标记"
    return False, f"{hid}：{res.get('error') or res.get('out') or '清除失败'}"


def clear_overrides(h: dict, *, borrow_only: bool = False, clear_queues: dict | None = None) -> tuple[bool, str]:
    hid = str(h["id"])
    cq = None
    if clear_queues is not None:
        cq = {
            "keep": sorted(clear_queues["keep_projects"]) if clear_queues.get("keep_projects") is not None else None,
            "drop": sorted(clear_queues["drop_projects"]) if clear_queues.get("drop_projects") else None,
            "since": float(clear_queues["since"]) if clear_queues.get("since") is not None else None,
            "rm_sched": bool(clear_queues.get("rm_sched", True)),
        }
    res = dispatch(hid, "clear_overrides", {
        "host": hid, "worker_home": h["worker_home"], "borrow_only": bool(borrow_only), "clear_queues": cq,
    }, timeout=15.0)
    if res.get("ok"):
        return True, res.get("out") or "已清理 overrides.json"
    return False, f"{hid}：{res.get('error') or res.get('out') or '清理失败'}"


def stop_managed_worker(h: dict, reason: str) -> tuple[int, str]:
    hid = str(h["id"])
    res = dispatch(hid, "worker_stop", {
        "host": hid, "worker_home": h["worker_home"], "python": h.get("python") or "python3",
        "env": CP.host_env(h), "reason": reason,
    }, timeout=15.0)
    return int(res.get("rc", 0 if res.get("ok") else 1)), (res.get("out") or res.get("error") or "")


def project_worker_state(h: dict) -> tuple[dict | None, str | None]:
    """供 overview.check_project_idle 核验 Agent 主机的真实登记、status.json 与 overrides.json。"""
    hid = str(h["id"])
    res = dispatch(hid, "project_worker_state", {"host": hid, "worker_home": h["worker_home"]}, timeout=20.0, need_primary=False)
    if res.get("ok") and isinstance(res.get("data"), dict):
        return res["data"], None
    return None, res.get("error") or "读不到 Agent 主机 worker 目录"


def ping_host(h: dict) -> dict:
    """供 exthost.test_external 实时测试 Agent 连通性、OS/GPU、Python 与工作目录可写性。"""
    hid = str(h["id"])
    if not is_online(hid):
        st = _load_state(hid)
        last = st.get("last_sync") if isinstance(st, dict) else None
        err = f"Agent 离线（上次同步距今 {round(time.time() - last)} 秒）" if last else "Agent 尚未连接看板"
        return {
            "ok": False, "id": hid, "error": err,
            "hint": "请在目标机运行接入引导命令启动 labmon_agent.py，或检查目标机到看板的 HTTPS 连通性与令牌",
        }
    res = dispatch(hid, "ping", {
        "data_root": h.get("data_root") or STANDALONE_DATA_ROOT,
        "worker_home": h["worker_home"],
        "host": hid,
    }, timeout=15.0, need_primary=False)
    if not res.get("ok") or not isinstance(res.get("data"), dict):
        return {"ok": False, "id": hid, "error": res.get("error") or "Agent 探活失败",
                "hint": "检查目标机上 labmon_agent.py 日志与工作目录权限"}
    return {"ok": True, "id": hid, "info": res["data"]}

"""组内服务器的平台操作：看板服务里跑，只做本机页面上人点的操作（平台账号是全组共用的，见 docs/fleet.md）。

开机参数 boot.json（状态目录 overview/fleet/）：每台的作业名、资源池、镜像、端口映射、配置（CPU、内存、硬盘、GPU）、IP、
平台上的作业 id 与创建时间，以及平台“克隆”返回的整份配置（启动命令、挂载卷、规格 id 等，以后开机直接用它提交）。
来源有两个：与平台核对时读回的，或网页上作业详情里“Json 文件”复制下来导入的（labmon fleet import）。

与平台核对（sync）：登录（验证码人输）→ 读作业列表 → 逐台（含自用主机）核对作业名、资源池、端口 22→port → 补克隆配置 → 汇总。
汇总写进 platform.json：平台上运行中的作业、没登记的作业、对不上的地方（含公用池超全组上限；各池台数页面由 fleetview 按登记现算，不存）。

续租（renew，可一次选几台，只登录一次）：登录 → 探测并核对（先各探一次，在跑实验或有未识别进程而页面上没确认的就停；
平台上找到作业、克隆配置；有一台不对就哪台都不动）→ 逐台：停止旧作业 → 提交新作业、等运行 → 等 ssh、开保活。
作业已被平台停掉的跳过停止，克隆同池最近一个同名作业重开（公用池先看全组上限）。
开保活（ka）：不碰平台，只 ssh 上去经 fleet.ka_start 开保活（与保活守护同一个脚本：GPU 上有别的进程不开，开后盯着让路）；续租停在最后一步时用它补。
关机（off）、换人（swap）、开新的（open）走同一条流程（run_swap），开机参数按“人 × 池 × 端口”拼（见 fleetboot.py）：
先核对（探旧服务器、在平台上找到旧作业、拼好新作业的配置、挑端口、数配额、逐项核对规格、挂载卷、镜像），有一项不对就什么都不动；
停旧作业 → 停下就立即提交新作业（这段每几秒查一次，空档十几秒）→ 等运行 →
改主机清单（换人改 holder，开新的加一块；换给自己就把这台移成自用主机，自用主机换给别人就标成已归还）与开机参数
→ 等 ssh、开保活 → 给出连接信息。作业名缺省是使用人的名字，同名作业已在跑就加后缀（见 fleetboot.job_name）。
换人沿用原来那台的端口；开新的挑空闲端口，这人在这个池上次关掉的那台的端口优先。关机后从主机清单删掉这一台的登记（#632），
boot.json 里它的开机参数留着（池的模板作业、新的人默认）并记下 dropped（关机时刻、当时的使用人、端口、池：开新的沿用端口用）。
停旧作业、提交新作业这两步续租与换人、开机共用（stop_job、submit_job）：进度记在 op.json 这一台的 stop_sent / stopped / submit_sent / up，
平台明确没收提交的（Refused）把 submit_sent 清掉；出错时页面上这一台此刻的状态由 _note 按这几个标记写。
平台给的作业创建时间（createTime，"2026-11-05 10:00:00"）：比较按 config.parse_time 换成时刻，文案按 _created 写；
存进 boot.json、platform.json 的 created 照平台原文（页面上 fcr 自己截）。

平台会话：同一账号只保留一个登录，看板登录会把网页上的人顶下线，网页上有人登录也会让看板的令牌失效。
令牌存在钥匙串（与密码同一处），看板服务重启后接着用，48 小时到期；失效（-2）就删掉、停下，要求重新输验证码。不后台轮询。
"""
from __future__ import annotations

import json
import os
import random
import re
import secrets
import threading
import time

from . import config as C
from . import deploy as DP
from . import fleet as F
from . import fleetboot as FB
from . import lease as LS
from . import platform as P
from . import renew as R
from .config import active_hosts, fmt_time, parse_time
from .health import lease_end
from .records import log_events
from .service import log, notify
from .state import load_json, save_json, snapshot
from .users import person_of
from .workerctl import clear_overrides

LOCK = threading.Lock()
_POOL_REFRESH_LOCK = threading.Lock()   # 防止并发刷新穿透 60s 冷却并发打平台（#328）
CAPTCHA_GAP = 10                 # 换验证码至少隔这么多秒（像人点“换一张”）
POOL_REFRESH_COOL_S = 60         # 资源池余量只读刷新的冷却节流（秒，#328）
PROBE_INTERVAL_S = 5 * 3600      # 平台登录态低频探活间隔（4–6 小时，单次只读 pools()，失败即停不重试，#319）
SESSION_WARN_S = 12 * 3600       # JWT 距到期 ≤ 12 小时标为即将过期（expiring）
PRE_RENEW_PROBE_S = 6 * 3600     # 开启自动续租且主机将在 6 小时内进入续租窗口时提前探活一次
PRE_RENEW_MIN_GAP_S = 1800       # 提前预探距上次登录/探活至少隔 30 分钟
SESSION_NOTIFY_DUE_S = 24 * 3600 # 提醒附带的临期主机窗口（≤ 24h）；未开自动运维且已失效时仅在此窗口有主机才推送
LEASE_PERIOD_TOL_S = 600         # 同一租期期号 lease_end 的判定容差（秒，与 renew.py 的 kept 一致）
RECOVER_DOWN_TOL_S = 60          # 同一次掉线事件 down_since 的判定容差（秒，#321）
RECOVER_ERR_COOL_S = 300         # 核对平台遇临时网络/5xx 错误时的短冷却（秒），避免每分钟刷故障平台
_ACTIVE_COUNT_KEYS = ("waitingCount", "pendingCount", "queueCount", "startingCount", "creatingCount")
_ACTIVE_STATUS = frozenset({"0", "1", "6",
                            "running", "pending", "queued", "queueing", "waiting", "starting", "creating", "scheduling",
                            "运行中", "排队中", "等待中", "等待", "启动中", "调度中", "创建中"})
_FAILED_STATUS = frozenset({"failed", "fail", "error", "errored", "exception", "abnormal", "crashed", "aborted",
                            "terminated", "rejected", "killed",
                            "失败", "异常", "错误", "已失败", "运行失败", "启动失败", "创建失败", "调度失败", "已终止"})
_ROLE_STATUS_NAMES = {"0": "创建中", "1": "运行中", "2": "已结束", "3": "失败", "4": "暂停", "5": "已停止", "6": "等待中"}
_ROLE_FAIL_CODES = frozenset({"3"})
_ROLE_TERMINAL_CODES = frozenset({"2", "4", "5"})
_FAIL_DETAIL_KEYS = ("errorMsg", "failReason", "errMsg", "reason", "remark", "message", "msg", "statusMsg")
SESS: dict = {"cli": None, "at": None, "user": None, "pending": None, "captcha_at": 0.0, "tried": False}   # pending：(tok, 取了验证码的会话)；读写都在 LOCK 里
SYNC_STEPS = ["登录", "读作业列表", "核对各台", "补克隆配置", "读资源池与镜像", "汇总"]
RENEW_EACH = ["停止旧作业", "提交新作业、等运行", "等 ssh、开保活"]
TAIL_MINE = "等 ssh、拉起 worker"            # 自用主机续租的最后一步：保活由 worker 管
KINDS = ("sync", "renew", "ka", "off", "swap", "move", "open")  # 页面组内面板里的操作；借来用（borrow）与自动拉起（recover）同样走 op.json 串行锁
OP_NAMES = {"sync": "与平台核对", "renew": "续租", "ka": "开保活", "off": "关机", "swap": "换人", "move": "换节点", "open": "开机", "borrow": "借来用", "recover": "自动拉起"}


def boot() -> dict:
    return load_json(F.state_file("boot.json"), {})


def _alive(pid) -> bool:
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, TypeError, ValueError):
        return False


def _live(st: dict) -> bool:
    """这个操作还在做：记下的进程在；是本进程的话，那个线程（按名字 fleet-<kind> 找）也还在。
    线程在收尾里再出错退出了（没来得及把 active 清掉），不算在做，否则 op.json 永远“正在操作”。"""
    if not _alive(st.get("pid")):
        return False
    if int(st["pid"]) != os.getpid():
        return True
    return any(t.name == f"fleet-{st.get('kind')}" and t.is_alive() for t in threading.enumerate())


def op() -> dict:
    """当前（或上一次）操作的进度。做到一半看板服务重启了、或线程没了，就标成停在那一步。"""
    st = load_json(F.state_file("op.json"), {})
    if st.get("active") and not _live(st):
        why, cut = "看板服务中途重启（或操作线程出错退出），操作停在这一步；平台与服务器此刻的状态要到平台上看", []
        def f(d):
            if d.get("active") and not _live(d):
                for x in d.get("steps") or []:
                    if x["state"] == "run":
                        x.update(state="err", note=why)
                        cut.append(x["name"])
                d.update(active=False, error=why)
                cut.append(None)
            return d
        st = F.edit_state("op.json", f)
        if cut:
            _op_event("op_fail", st, f"停在「{cut[0] or '?'}」：{why}")
    return st


def op_view(kind: str, *, admin: bool = True) -> dict[str, str]:
    """在途平台操作状态的唯一展示/脱敏口径（#562）：
    - 管理员保留完整操作类型与文案（如 renew → 续租中、swap → 换人中、off → 关机中、recover → 自动拉起中）；
    - 普通用户仅保留通用状态（renew → 续租中，其余平台操作统一脱敏为 maint / 维护中），不泄露他人隐私或管理调度细节。"""
    k = str(kind or "").strip()
    if admin:
        return {"kind": k, "label": f"{OP_NAMES.get(k, k)}中" if k else "平台操作中"}
    if k == "renew":
        return {"kind": "renew", "label": "续租中"}
    return {"kind": "maint", "label": "维护中"}


def busy_ops() -> dict[str, dict[str, str]]:
    """正在做平台操作的服务器（含自用主机）：{id: {"kind": 操作, "label": "<操作名>中"}}，没在做就空（op() 已把线程没了的标成停下）。
    探测与保活守护（跳过它）、借用（不借）、掉线判定（工作台与项目采集共用，连不上是预期的）、自动预备续租（不预备）都问这一个。"""
    o = op()
    if not o.get("active"):
        return {}
    info = op_view(str(o.get("kind") or ""), admin=True)
    return {str(i): dict(info) for i in o.get("ids") or [] if i}


def busy() -> dict[str, str]:
    """正在做平台操作的服务器（含自用主机）：{id: 操作}；基于 busy_ops() 唯一实现。"""
    return {sid: info["kind"] for sid, info in busy_ops().items()}


def _created(j: dict) -> str:
    """平台作业的创建时间给人看：createTime 文字 → 时刻 → 与别处一致的 MM-DD HH:MM。"""
    return fmt_time(parse_time(j["createTime"]))


def _op_event(ev: str, st: dict, tail: str) -> None:
    """平台操作的开始、完成、停下记进记录：动到的服务器写进 host / hosts，使用人写进 who。"""
    if st.get("kind") == "borrow" and ev != "op_fail":   # 借来用的结果由 borrow.begin 记（kind borrow），这里只记停下
        return
    ids, what = st.get("ids") or [], st.get("what")
    name = OP_NAMES.get(st.get("kind"), st.get("kind"))
    msg = f"开始{name}{f'：{what}' if what else ''}" if ev == "op_start" else f"{name}{f'（{what}）' if what else ''}{tail}"
    log_events([{"kind": ev, "host": ids[0] if len(ids) == 1 else None, "hosts": ids if len(ids) > 1 else None,
                   "who": st.get("person"), "msg": msg}])


def platform_state() -> dict:
    return load_json(F.state_file("platform.json"), {})


def _restore() -> None:
    """看板服务刚起来：钥匙串里有还没到期的令牌就接着用（每个进程只试一次）。"""
    if SESS["cli"] is not None or SESS["tried"]:
        return
    SESS["tried"] = True
    try:
        url, user = platform_conf(F.conf() or {})
    except (P.PlatformError, C.ConfigError):
        return
    got = P.load_session(url, user)
    if got:
        SESS.update(cli=got[0], at=got[1], user=user)


def _probe_state() -> dict:
    return load_json(F.state_file("session_probe.json"), {})


def _mark_session_ok(at: float) -> None:
    def f(d):
        d.update(probe_t=round(at), probe_err=None, lost_at=None, lost_why=None)
        d.pop("notified", None)
    F.edit_state("session_probe.json", f)


def session(now: float | None = None) -> dict:
    """平台登录态唯一摘要（#319 扩展）：返回 logged_in、at、until、state（ok / expiring / expired / none）、probe_t、probe_err、lost_at、lost_why。"""
    _restore()
    now = time.time() if now is None else now
    ps = _probe_state()
    cli = SESS["cli"]
    until = P.token_exp(cli.token, SESS["at"]) if cli is not None else None
    if cli is not None:
        if until is not None and until - now <= 600:
            st = "expired"
        elif until is not None and until - now <= SESSION_WARN_S:
            st = "expiring"
        else:
            st = "ok"
    else:
        st = "expired" if ps.get("lost_at") else "none"
    return {"logged_in": cli is not None, "at": SESS["at"], "until": until, "state": st,
            "probe_t": ps.get("probe_t"), "probe_err": ps.get("probe_err"),
            "lost_at": ps.get("lost_at") if st == "expired" else None,
            "lost_why": ps.get("lost_why") if st == "expired" else None}


def adopt(cli: P.Client, user: str) -> None:
    """别处（自用主机续租）刚登录了平台：组内操作也用这个会话（同一账号只保留一个登录，旧令牌已被顶掉）。"""
    SESS.update(cli=cli, at=round(time.time()), user=user, tried=True)
    P.save_session(cli, user, SESS["at"])
    _mark_session_ok(SESS["at"])
    log_events([{"kind": "login", "msg": f"登录平台（{user}，自用主机续租时）"}])


# ---------- 网页上的 Json 文件 ----------
def parse_jobjson(text: str) -> dict:
    """作业详情“Json 文件”的文本 → dict。它不是合法 JSON：数组元素前带 "0": 序号，还有多余的逗号。"""
    out, stack, i, n = [], [], 0, len(text)
    while i < n:
        c = text[i]
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            k = j + 1
            while k < n and text[k] in " \t\r\n":
                k += 1
            if stack and stack[-1] == "[" and k < n and text[k] == ":":
                i = k + 1                                 # 数组里的 "0": 序号，去掉
                continue
            out.append(text[i:j + 1])
            i = j + 1
            continue
        if c in "[{":
            stack.append(c)
        elif c in "]}" and stack:
            stack.pop()
        out.append(c)
        i += 1
    return json.loads(re.sub(r",(\s*[}\]])", r"\1", "".join(out)))


def from_detail(d: dict) -> dict:
    """作业详情（Json 文件，或 getWorkTaskInfo 的返回）→ 开机参数里的字段。"""
    r = (d.get("workTaskRoleVOList") or [{}])[0]
    pm = r.get("portMap") or {}
    if isinstance(pm, str):
        try:
            pm = json.loads(pm)
        except ValueError:
            pm = {}
    out = {"image": r.get("imageName"), "ip": r.get("ipAddress"), "ports": {str(k): str(v) for k, v in pm.items()},
           "cpu": r.get("cpuCoreNumber"), "memory": r.get("memory"), "disk": r.get("hardDisk"), "gpu": r.get("gpuTotal"),
           "container": r.get("containerId"), "role_id": r.get("id"), "pool": d.get("poolName"), "created": d.get("createTime"),
           "env": d.get("envMap") or None, "gpu_uuids": d.get("uuidList") or None}
    return {k: v for k, v in out.items() if v not in (None, {}, [])}


def import_json(sid: str, text: str, cfg: dict | None = None, t: float | None = None) -> dict:
    """把网页上复制的 Json 文件存成这一台的开机参数（核对端口与资源池，对不上就不存）。"""
    cfg = cfg if cfg is not None else F.conf()
    s = next((x for x in (cfg or {}).get("servers", []) if x["id"] == sid), None)
    if s is None:
        raise P.PlatformError(f"组内服务器里没有 {sid}")
    d = from_detail(parse_jobjson(text))
    if d.get("ports", {}).get("22") != str(s["port"]):
        raise P.PlatformError(f"Json 里的端口映射是 {d.get('ports')}，不是 22→{s['port']}，不像这一台的")
    if d.get("pool") and d["pool"] != s["pool"]:
        raise P.PlatformError(f"Json 里的资源池是 {d['pool']}，主机清单写的是 {s['pool']}")
    t = time.time() if t is None else t

    def f(b):
        e = b.setdefault(sid, {})
        e.update(d, holder=s["holder"], job=s["holder"], src="网页 Json 文件", t=round(t))
        return e
    return F.edit_state("boot.json", f)


# ---------- 平台会话 ----------
def platform_conf(cfg: dict) -> tuple[str, str]:
    """平台网址与账号：[fleet] 的 platform、platform_user，没写就用自用主机的（在用的优先；自用主机都关了取已归还的，开回来要登录）。"""
    url, user = cfg.get("platform"), cfg.get("platform_user")
    for h in C.all_hosts():
        url, user = url or h.get("platform"), user or h.get("platform_user")
    if not url or not user:
        raise P.PlatformError("[fleet] 或自用主机里要写 platform 与 platform_user")
    return url, user


def captcha(cfg: dict, client=None) -> dict:
    """取一张验证码给页面显示：{"code": 验证码, "tok": 这张的标识}。会话留着，提交时用同一个（平台按 Cookie 认验证码）；
    提交时带回 tok，两个页面先后取过的，先取的那张已作废，不拿它去登录。"""
    if op().get("active"):
        raise P.PlatformError("正在操作平台，等它做完")
    with LOCK:
        if time.time() - SESS["captcha_at"] < CAPTCHA_GAP:
            raise P.PlatformError(f"换得太快了，隔 {CAPTCHA_GAP} 秒再换")
        SESS["captcha_at"] = time.time()
    cli = client or P.Client(platform_conf(cfg)[0])
    code, tok = cli.captcha(), secrets.token_hex(8)
    with LOCK:
        SESS["pending"] = (tok, cli)
    return {"code": code, "tok": tok}


def logout(why: str = "退出平台登录", *, mark_expired: bool = False, lost_why: str | None = None, t: float | None = None) -> None:
    user, was = SESS.get("user"), SESS.get("cli") is not None
    with LOCK:
        SESS.update(cli=None, at=None, pending=None, tried=True)
    if user:
        P.drop_session(user)
    if mark_expired:
        at = round(time.time() if t is None else t)
        F.edit_state("session_probe.json", lambda d: d.update(lost_at=at, lost_why=lost_why or why, probe_err=None))
    else:
        F.edit_state("session_probe.json", lambda d: d.update(lost_at=None, lost_why=None, probe_err=None))
    if was:
        log_events([{"kind": "login", "msg": why}])


def login_only(cfg: dict, code: str | None, tok: str | None = None, *, password=P.password, account: str | None = None, t: float | None = None) -> dict:
    """首页一键纯补登（#319）：仅用人工输入的验证码刷新平台 SESS 与 platform-token，不触发任何续租/关机操作。"""
    if not LS.primary():
        raise P.PlatformError(f"平台补登没做：{LS.text()}")
    if op().get("active"):
        raise P.PlatformError("正在操作平台，等它做完")
    code = str(code or "").strip()
    if not code:
        raise P.PlatformError("请输入验证码")
    with LOCK:
        pending = SESS.get("pending")
    if pending is None:
        raise P.PlatformError("先取验证码")
    if tok and tok != pending[0]:
        raise P.PlatformError("验证码在别的页面刷新过了，这张已作废：重新取一张")
    cli = pending[1]
    _, user = platform_conf(cfg)
    cli.login(user, password(user), code)
    at = round(time.time() if t is None else t)
    with LOCK:
        SESS.update(cli=cli, at=at, user=user, pending=None, tried=True)
    P.save_session(cli, user, at)
    _mark_session_ok(at)
    who = f"，{account}" if account else ""
    log_events([{"kind": "login", "who": account, "msg": f"补登平台（{user}{who}）"}])
    return view(cfg)


# ---------- 后台操作（一次只做一件） ----------
def steps_of(kind: str, cfg: dict, ids: list[str], person: str | None = None) -> list[str]:
    sl = {x["id"]: x for x in FB.slots(cfg)}
    names = {i: x["label"] if x.get("mine") else x["holder"] for i, x in sl.items()}     # 自用主机按主机名称叫
    tail = {i: TAIL_MINE if x.get("mine") or F.borrowed(x) else RENEW_EACH[-1] for i, x in sl.items()}
    if kind == "renew":
        return ["登录", "探测并核对"] + [f"{names[i]}：{n}" for i in ids for n in RENEW_EACH[:-1] + [tail[i]]]
    if kind == "recover":
        return ["登录", "校验克隆配置"] + [f"{names[i]}：{n}" for i in ids for n in (RENEW_EACH[1], tail[i])]
    if kind == "ka":
        return [f"{names[i]}：{tail[i]}" for i in ids]
    if kind == "borrow":
        from .borrow import BEGIN_STEPS           # borrow 在上层 import 本模块（busy、_probe），这里只能延迟 import
        return list(BEGIN_STEPS)
    if kind in ("off", "swap", "move", "open"):
        old, new = (names[ids[0]] if ids else None), person or (names[ids[0]] if ids else None)
        out = ["登录", "核对"]
        if kind != "open":
            out += [f"{old}：停止作业"]
        if kind != "off":
            out += [f"{new}：提交新作业、等运行", f"{new}：等 ssh、开保活"]
        return out
    return SYNC_STEPS


def _check_hosted_fleet(cfg: dict, ids, kind: str) -> None:
    """源自 [[fleet.servers]] 且已登记为常驻 [[hosts]] 的服务器，关机/换人/换节点前须先移出算力池并撤回常驻登记（#434）。"""
    if kind not in ("off", "swap", "move") or not ids:
        return
    hf = C.hosts_file()
    raw_hosts = [dict(h) for h in (C._read_toml(hf).get("hosts") or []) if isinstance(h, dict)] if hf.exists() else []
    hosted = [s["id"] for s in cfg.get("servers") or [] if s["id"] in ids and C.member_manage_state(s, raw_hosts).get("hosted")]
    if hosted:
        raise P.PlatformError(f"{'、'.join(hosted)} 已登记为常驻主机 [[hosts]]：请先在算力池管理中移出算力池并撤回常驻登记，再{OP_NAMES[kind]}")


def _check_start(kind: str, cfg: dict, ids: list[str], kw: dict) -> None:
    """开始前的本地检查（不连平台）：选的服务器、人、池、规格。续租、开保活、关机、换人、换节点也可以选自用主机。"""
    if kind == "sync":
        return
    if kind == "open" and ids:
        raise P.PlatformError(FB.OPEN_POOL_ONLY)
    known = {x["id"] for x in FB.slots(cfg)}
    if any(i not in known for i in ids) or (not ids and kind != "open"):
        raise P.PlatformError(f"要选组内服务器里有的服务器：{ids}")
    if kind not in ("borrow", "renew", "recover"):    # 借来在用的：关机、换人、换节点、开保活都会动到自己的 worker 与借用状态，先还；续租与自动拉起允许保持借用
        lent = [s["id"] for s in cfg["servers"] if s["id"] in ids and F.borrowed(s)]
        if lent:
            raise P.PlatformError(f"{'、'.join(lent)} 正借来在用：先在它的「借用」里还掉（若已被平台停掉连不上，先点「与平台核对」，确认作业不在运行后会自动归还），再{OP_NAMES[kind]}")
    _check_hosted_fleet(cfg, ids, kind)
    if kind in ("off", "swap", "move", "open", "recover") and len(ids) > 1:
        raise P.PlatformError("关机、换人、换节点、开机与自动拉起一次一台")
    if kind == "open" and kw.get("pool") not in FB.pool_names(cfg):
        raise P.PlatformError(f"要选看板认得的资源池：{kw.get('pool')}")
    if kind in ("swap", "move", "open"):
        kw["spec"] = str(kw.get("spec") or "").strip() or None
    if kind == "move":
        if not kw["spec"]:
            raise P.PlatformError("换节点要选目标规格")
        holder = next((x["holder"] for x in FB.slots(cfg) if x["id"] == ids[0]), None)
        p = str(kw.get("person") or "").strip() or None
        if p and holder and p != holder:
            raise P.PlatformError("换节点不换使用人：要同时换人请用「换人」")
        kw.pop("person", None)
    if kind in ("swap", "open"):
        kw["person"] = str(kw.get("person") or "").strip() or None
        if not kw["person"] and not ids:
            raise P.PlatformError("开新的要选人")
        if kw["person"] and not P.NAME_RE.match(kw["person"]):
            raise P.PlatformError(f"使用人的名字也是平台作业名：只能用字母、数字、_ ~ -，最多 32 个：{kw['person']}")


def start(kind: str, cfg: dict, code: str | None = None, ids: list[str] | None = None, tok: str | None = None, *, account: str | None = None, **kw) -> None:
    """开始一次操作。code：新输的验证码（要登录），tok 是取它时给的标识（页面带；不带的照旧用最近取的那张）；
    不给 code 就沿用已登录的会话。ids：要动的服务器（关机、换人、开机一次一台）。
    开保活不碰平台，不用登录。换人、开新的的 kw：person（使用人）、pool（开新的的池）。"""
    if kind not in (*KINDS, "borrow", "recover"):
        raise P.PlatformError(f"没有这种操作：{kind}")
    if not LS.primary():                          # 备用的看板服务不做平台操作、不登录平台（#163；同一账号只保留一个登录）
        raise P.PlatformError(f"{OP_NAMES.get(kind, kind)}没做：{LS.text()}")
    ids = list(dict.fromkeys(ids or []))
    _check_start(kind, cfg, ids, kw)
    _restore()
    cli = None
    if kind in ("ka", "borrow"):                  # 不碰平台，不用登录
        code = None
    elif code:
        with LOCK:
            pending = SESS.get("pending")
        if pending is None:
            raise P.PlatformError("先取验证码")
        if tok and tok != pending[0]:
            raise P.PlatformError("验证码在别的页面刷新过了，这张已作废：重新取一张")
        cli = pending[1]
    elif SESS["cli"] is not None:
        cli = SESS["cli"]
    else:
        raise P.PlatformError("看板还没登录平台：先输验证码")
    steps = steps_of(kind, cfg, ids, kw.get("person"))
    sl = {x["id"]: x for x in [*cfg["servers"], *FB.slots(cfg)]}
    what = "、".join(f"{sl[i]['holder']} {i}" if i in sl else i for i in ids) or kw.get("pool")
    spec_label = None
    if kind in ("swap", "open") and kw.get("person"):
        what = f"{what} → {kw['person']}"
    elif kind == "move" and kw.get("spec"):
        pl = sl[ids[0]]["pool"] if ids and ids[0] in sl else None
        spec_label = FB.spec_name(FB.pool_specs(pl), kw["spec"]) if pl else kw["spec"]
        what = f"{what} → {spec_label}"

    fn = {"sync": run_sync, "renew": run_renew, "ka": run_ka, "off": run_swap, "swap": run_swap, "move": run_swap, "open": run_swap, "borrow": run_borrow, "recover": run_recover}[kind]
    if kind != "sync":
        kw["ids"] = ids
    if fn is run_swap:
        kw.update(kind=kind, account=account)
    if fn is run_borrow:
        kw["account"] = account
    th = threading.Thread(target=fn, args=(cfg, cli, code), kwargs=kw, name=f"fleet-{kind}", daemon=True)
    who = kw.get("person") or (sl[ids[0]]["holder"] if kind == "move" and ids and ids[0] in sl else None)

    def init(st):
        if st.get("active") and _live(st):
            return "正在操作，等它做完"
        if DP.restarting():                           # 与部署后安排重启在同一把锁里判定（deploy._claim）：重启会把操作杀在半路
            return "看板服务马上要重启（刚部署了新代码），等它起来再做"
        st.clear()
        st.update(kind=kind, t0=round(time.time()), active=True, error=None, pid=os.getpid(), ids=ids, what=what,
                  person=who, pool=kw.get("pool"), spec=kw.get("spec"), spec_name=spec_label,
                  servers={i: {} for i in ids}, steps=[{"name": n, "state": "wait", "note": None} for n in steps])
        th.start()                                    # 写进 op.json 的同时拉起线程：op() 按线程判活，中间不留空档
        return ""
    if (why := F.edit_state("op.json", init)):
        raise P.PlatformError(why)
    _op_event("op_start", op(), "")
    if code:
        with LOCK:
            SESS["pending"] = None


def dismiss() -> None:
    """收起上一次操作的结果；线程已经没了的（op() 会先标成停下）也能收。"""
    op()
    F.edit_state("op.json", lambda st: st.clear() if not st.get("active") else None)


class _Run:
    """一次操作的进度：每步写进 op.json 供页面看；出错停在那一步，不自动重试。"""

    def __init__(self, pace: float):
        self.i = 0
        self.pace = pace

    def human(self):
        if self.pace:
            time.sleep(self.pace * (0.7 + random.random()))

    def mark(self, s: str, note: str | None = None, **flags):
        def f(st):
            if self.i < len(st["steps"]):
                st["steps"][self.i].update(state=s, note=note)
            st.update(flags)
        F.edit_state("op.json", f)

    def step(self, note: str | None = None, **flags):
        self.mark("ok", note, **flags)
        self.i += 1
        self.mark("run")

    def fail(self, x: Exception, server: str | None = None):
        """停在这一步；server 是这几台此刻状态的说明（写给人看，也进记录）。"""
        if isinstance(x, P.AuthError):
            logout(f"平台登录失效，已退出：{x}", mark_expired=True, lost_why=str(x))
        self.mark("err", str(x))
        st = F.edit_state("op.json", lambda st: st.update(active=False, error=str(x), server=server) or st)
        steps = st.get("steps") or []
        _op_event("op_fail", st, f"停在「{steps[self.i]['name'] if self.i < len(steps) else '?'}」：{x}{f'。{server}' if server else ''}")

    def done(self, note: str | None = None):
        self.mark("ok", note)
        _op_event("op_done", F.edit_state("op.json", lambda st: st.update(active=False, done=round(time.time())) or st), f"完成{f'：{note}' if note else ''}")


def login(r: _Run, cli: P.Client, code: str | None, user: str, password) -> None:
    r.mark("run")
    if code:
        cli.login(user, password(user), code)
        SESS.update(cli=cli, at=round(time.time()), user=user, tried=True)
        P.save_session(cli, user, SESS["at"])
        _mark_session_ok(SESS["at"])
        log_events([{"kind": "login", "msg": f"登录平台（{user}）"}])
        r.step(user)
    else:
        r.step(f"沿用 {fmt_time(SESS['at'], date=False)} 的登录")


def _running(j: dict) -> bool:
    return int(j.get("runningCount") or 0) >= 1


def _raw_status(d: dict) -> str:
    """提取作业行或角色对象的原始状态值（兼容整数 0，避免把 0 当 falsy 跳过）。"""
    for k in ("status", "taskStatus"):
        v = d.get(k)
        if v is not None and not isinstance(v, bool):
            s = str(v).strip()
            if s:
                return s
    return ""


def _job_active(j: dict) -> bool:
    """平台上该作业（或角色）是否仍处于运行中或排队/创建/等待中（用于异常停机二次核对与 submit_job 轮询，#321、#567）。"""
    if _running(j):
        return True
    for k in _ACTIVE_COUNT_KEYS:
        try:
            if int(j.get(k) or 0) >= 1:
                return True
        except (TypeError, ValueError):
            pass
    return _raw_status(j).lower() in _ACTIVE_STATUS


SYNC_GRACE_S = 300               # 平台核对时刻允许早于 link_step 首次连不上时刻这么多秒（作业刚停用户就点核对、看板随后首次探失败）


def job_stopped(sid: str, *, after: float | None = None, down_since: float | None = None, plat: dict | None = None) -> tuple[bool, float | None]:
    """最近一次与平台核对（platform.json）是否确认 sid 的作业不在运行（不含端口映射不对）。
    after：至少在这个时刻之后核对过（借用取 borrow_since）；down_since：本次掉线首次连不上的时刻（核对不早于它前 SYNC_GRACE_S 秒）。
    返回 (是否确认不在运行, 核对时刻)。"""
    plat = platform_state() if plat is None else plat
    pt = plat.get("t")
    if not pt or sid not in (plat.get("stopped") or ()):
        return False, None
    if after is not None and pt < after:
        return False, None
    if down_since is not None and pt < down_since - SYNC_GRACE_S:
        return False, None
    return True, pt


def _clear_stopped(sid: str) -> None:
    """这台新作业已起，或登记已删（_forget_id）：上次平台核对留下的这台的结论作废——从 stopped 里去掉，
    issues 里按“某人（id）：”写的这台的提示也去掉，免得旧核对残留误导（#640）。"""
    if not F.state_file("platform.json").exists():
        return
    tag = f"（{sid}）："

    def upd(d):
        if sid in (d.get("stopped") or ()):
            d["stopped"] = [x for x in d["stopped"] if x != sid]
        if any(tag in m for m in d.get("issues") or ()):
            d["issues"] = [m for m in d["issues"] if tag not in m]
    F.edit_state("platform.json", upd)


def _find_job(cli: P.Client, jobs: list[dict], s: dict, human) -> tuple[dict | None, list[dict], str | None, bool]:
    """平台上这一台运行中的作业：作业名（s["job"]）、资源池对、端口 22→port。返回 (作业, 角色, 对不上的原因, 作业是否确实不在运行)。
    第一页里没有就按名字查一次（像在网页上搜名字）。"""
    def cands(js):
        return [j for j in js if j.get("taskName") == s["job"] and j.get("poolName") == s["pool"] and _running(j)]
    cs = cands(jobs)
    if not cs:
        human()
        cs = cands(cli.jobs(s["job"]))
    if not cs:
        return None, [], f"平台上没有运行中的 {s['job']}（{s['pool']}）", True
    for j in cs:
        human()
        roles = cli.roles(j["id"])
        if P.roles_port_ok(roles, s["port"]):
            return j, roles, None, False
    return None, [], f"运行中的 {s['job']} 端口映射都不是 22→{s['port']}", False


def find_job(cli: P.Client, jobs: list[dict], s: dict, human) -> tuple[dict | None, list[dict], str | None]:
    """平台上这一台运行中的作业：作业名（s["job"]）、资源池对、端口 22→port。返回 (作业, 角色, 对不上的原因)。"""
    return _find_job(cli, jobs, s, human)[:3]


def reconcile(cfg: dict, sl: list[dict], running: list[dict], found: dict[str, tuple[dict, dict]], old: dict, own: dict) -> dict:
    """与平台核对的比对（纯函数，不连平台）。running：平台上运行中的作业；found：各台（sl 里的）找到的作业与详情 {id: (作业, from_detail 的字段)}；
    old：核对前本机的开机参数（boot.json）；own：自用主机的平台作业名 → 主机 id。
    返回 changes [(id, 规格变了的说明)]（镜像、CPU、内存、硬盘、IP 与上次存的不同）、rows（平台上运行中的作业，带登记到的 sid，
    自用主机写“自用 <id>”，没登记的 None）、pools（各池运行中台数）、public（公用池台数）、issues（没登记的作业、公用池超全组上限）。"""
    changes = []
    for s in sl:
        if s["id"] not in found:
            continue
        d, o = found[s["id"]][1], old.get(s["id"]) or {}
        for k, name in (("image", "镜像"), ("cpu", "CPU"), ("memory", "内存"), ("disk", "硬盘"), ("ip", "IP")):
            if o.get(k) is not None and d.get(k) is not None and o[k] != d[k]:
                changes.append((s["id"], f"{s['holder']}（{s['id']}）的{name}由 {o[k]} 变为 {d[k]}"))
    mine = {s["id"] for s in sl if s.get("mine")}
    by_id = {j.get("id"): (f"自用 {sid}" if sid in mine else sid) for sid, (j, _) in found.items()}
    rows, pools, issues = [], {}, []
    for j in running:
        sid = by_id.get(j.get("id")) or (f"自用 {own[j.get('taskName')]}" if j.get("taskName") in own else None)
        rows.append({"id": j.get("id"), "name": j.get("taskName"), "pool": j.get("poolName"), "created": j.get("createTime"),
                     "left": j.get("unusedTime"), "sid": sid})
        pools[j.get("poolName")] = pools.get(j.get("poolName"), 0) + 1
        if sid is None:
            issues.append(f"平台上运行中、看板没登记：{j.get('taskName')}（{j.get('poolName')}，{_created(j)} 创建）")
    pub = sum(n for p, n in pools.items() if p not in cfg["private_pools"])
    if cfg.get("public_max") is not None and pub > cfg["public_max"]:
        issues.append(f"公用池运行中 {pub} 个，超过全组上限 {cfg['public_max']}")
    return {"changes": changes, "rows": rows, "pools": pools, "public": pub, "issues": issues}


def run_sync(cfg: dict, cli: P.Client, code: str | None, password=P.password, pace: float = 3, t: float | None = None) -> None:
    r = _Run(pace)
    try:
        url, user = platform_conf(cfg)
        login(r, cli, code, user, password)
        r.human()
        jobs = cli.jobs()
        running = [j for j in jobs if _running(j)]
        r.step(f"第一页 {len(jobs)} 条，运行中 {len(running)} 个")
        t = time.time() if t is None else t
        issues, found, stopped = [], {}, []
        old, sl = boot(), FB.slots(cfg)                 # 组内服务器加自用主机（自用的克隆配置给“我”开新的时用）
        for s in sl:
            j, roles, why, is_stopped = _find_job(cli, jobs, s, r.human)
            if j is None:
                issues.append(f"{s['holder']}（{s['id']}）：{why}")
                if is_stopped:
                    stopped.append(s["id"])
                continue
            d = from_detail({"workTaskRoleVOList": roles, "poolName": j.get("poolName"), "createTime": j.get("createTime")})
            found[s["id"]] = (j, d)
            if j not in running:
                running.append(j)

            def upd(b, s=s, j=j, d=d):
                e = b.setdefault(s["id"], {})
                e.update(d, holder=s["holder"], job=j.get("taskName"), job_id=j.get("id"), src="平台核对", t=round(t))
            F.edit_state("boot.json", upd)
        r.step(f"对上 {len(found)} / {len(sl)} 台")
        cloned = 0
        for s in sl:
            j, e = (found.get(s["id"]) or (None,))[0], boot().get(s["id"]) or {}
            if j is None or (e.get("clone") and e.get("clone_job") == j.get("id")):
                continue
            r.human()
            c = cli.clone(j["id"])
            if (c or {}).get("taskName") != s["job"] or not P.clone_port_ok(c, s["port"]):
                issues.append(f"{s['holder']}（{s['id']}）：克隆出的配置对不上（作业名 {(c or {}).get('taskName')}，端口要 22→{s['port']}），没存")
                continue
            F.edit_state("boot.json", lambda b, s=s, c=c, j=j: b[s["id"]].update(clone=c, clone_job=j.get("id"), clone_t=round(t)))
            cloned += 1
        r.step(f"新存 {cloned} 份" if cloned else "都已有，没再克隆")
        try:
            info = FB.read_pools(cli, cfg, r.human, t)
            r.step(f"{len(info['pools'])} 个池、{len(info['volumes'])} 个存储卷、{sum(len(v) for v in info['images'].values())} 个镜像标签")
        except P.AuthError:
            raise
        except Exception as x:  # noqa: BLE001 — 只读的附带信息，没读成不耽误核对
            issues.append(f"读资源池与镜像没成功：{x}")
            r.step(f"没读成：{x}")
        own = {h.get("platform_job"): h["id"] for h in active_hosts() if h.get("platform_job")}
        rec = reconcile(cfg, sl, running, found, old, own)
        issues += rec["issues"]
        res = {"t": round(t), "running": rec["rows"], "stopped": stopped, "issues": issues, "changes": [m for _, m in rec["changes"]]}
        F.state_dir().mkdir(parents=True, exist_ok=True)
        save_json(F.state_file("platform.json"), res)
        for sid, m in rec["changes"]:
            F._event("boot", sid, m, t)
        r.done(f"{len(issues)} 处对不上" if issues else "都对得上")
    except Exception as x:  # noqa: BLE001 — 停在出错的那一步，页面显示原因
        r.fail(x)


# ---------- 续租、开保活 ----------
def _until(fn, what: str, wait_s: float, poll: float):
    t0 = time.time()
    while True:
        v = fn()
        if v:
            return v
        if time.time() - t0 >= wait_s:
            raise P.PlatformError(f"等了 {wait_s / 60:.0f} 分钟还没{what}")
        time.sleep(poll)


def _srv(sid: str, **flags) -> None:
    F.edit_state("op.json", lambda st: st.setdefault("servers", {}).setdefault(sid, {}).update(flags))


def _probe(sid: str, *, suppress_up: bool = False) -> tuple[str | None, str]:
    """现在探一次这一台（与看板共用状态与锁），返回 (状态, 在跑什么)；连不上算 down。
    suppress_up=True 供续租/自动拉起/重开善后探测使用：仅抑制当前主机的「恢复连接」推送（仍记 fleet_up 事件并清 down 状态），
    其余主机的租期提醒与保活守护异常均照常经 notify_tick 分发（#808）。"""
    groups: dict[str, list[str]] = {}
    per_user: dict[str, list[str]] = {}
    F.tick(force=sid, busy=busy(), groups=groups, per_user=per_user, suppress_up=suppress_up)
    F.notify_tick(groups, per_user)
    st = F._load_state().get(sid) or {}
    if st.get("fails"):
        return "down", st.get("error") or "连不上"
    smp = st.get("sample") or {}
    return smp.get("state"), F._brief_work(smp) if smp.get("work") else ""


def _probe_mine(hid: str, *, borrowed: bool = False) -> tuple[str | None, str]:
    """自用主机与借用中组内服务器此刻的状态：取看板最近一次采集（worker 的任务与 GPU 进程归属），不另外 ssh。
    快照里没有这台、或 worker 没状态：状态 None（没探到，与组内服务器从没探过一样，要勾「已说好」才动）。"""
    snap = snapshot()
    e = next((x for x in snap.get("hosts") or [] if x.get("id") == hid), None)
    if e is None:
        return None, "没探到"
    state, work = FB.worker_probe_state(e, borrowed=borrowed)
    return state, "、".join(w["label"] for w in work if w.get("label"))


def _lw(s: dict) -> dict | None:
    """这一台本地盘开机以来的新写入（fleet.local_writes，#149）：组内服务器取最近一次探测（_probe 刚探过）与扫出的路径，
    自用主机与借用中服务器取看板最近一次采集（与 _probe_mine 同一份快照，借用中快照无值时回退探测记录）。"""
    if s.get("mine"):
        return next((e.get("lw") for e in snapshot().get("hosts") or [] if e.get("id") == s["id"]), None)
    if F.borrowed(s):
        return next((e.get("lw") for e in snapshot().get("hosts") or [] if e.get("id") == s["id"]), None) or F.server_lw(F._load_state().get(s["id"]) or {})
    return F.server_lw(F._load_state().get(s["id"]) or {})


def _risk(s: dict, st: str | None, what: str, lw: dict | None = None, kind: str = "renew", *, ignore_lw: bool = False) -> str | None:
    """这一台此刻为什么不能直接动（续租、关机、换人要先勾「已说好」）；None 是可以动。
    自用主机上 worker 有任务在跑的那一支只有续租走到：关机、换人在 _need_ack 里先一步拒绝。
    lw：本地盘开机以来的新写入（local_writes）：labmon 之外写的到 LOCAL_ACK（risk）时同样要勾（续租、关机、换人都会清空本地盘，#149）。
    ignore_lw：仅在自用主机（s.get("mine")）温和自动续租且开启 auto_renew_ignore_mine_lw 时传 True，只跳过 lw 风险检查，
    绝不绕过在跑任务、外部 GPU 进程或未探到状态检查，且对借用机与组内他人机完全无效（#326）。"""
    worker_side = bool(s.get("mine") or F.borrowed(s))
    if st == "job":
        return f"worker 还有任务在跑（{what}）" if worker_side else f"在跑实验（{what}）"
    if st == "unknown":
        return f"有 labmon 之外的 GPU 进程（{what}）" if worker_side else f"有未识别的 GPU 进程（{what}）"
    if st is None:
        return "没探到这台此刻在跑什么"
    if ignore_lw and s.get("mine"):
        return None
    return F.lw_text(lw, OP_NAMES.get(kind, kind)) or None


def _need_ack(kind: str, s: dict, st: str | None, what: str, ack, tail: str, lw: dict | None = None, *, ignore_lw: bool = False) -> None:
    """续租、关机、换人开始前：这一台此刻能不能动。在跑实验、有未识别的 GPU 进程、没探到的、本地盘写了不少（lw 的 risk）的，要页面上勾过「已说好」（ack 里有它）。
    自用主机上 worker 还有任务在跑：续租勾「可以中断」就行；关机、换人不行，先在主机页暂停队列（不中断任务）。"""
    if kind != "renew" and s.get("mine") and st == "job":
        raise P.PlatformError(f"你的 {s['id']} 上 worker 还有任务在跑（{what}）：先在主机页暂停队列；{tail}")
    why = _risk(s, st, what, lw, kind, ignore_lw=ignore_lw)
    if why and s["id"] not in ack:
        raise P.PlatformError(f"{s['label'] if s.get('mine') else s['holder']}（{s['id']}）现在{why}，选的时候没确认；{tail}")


def find_old(cli: P.Client, s: dict, human) -> tuple[dict | None, str | None, bool]:
    """续租要换掉的作业，返回 (作业, 对不上的原因, 已被平台停掉)。按名字查一次：运行中的找端口 22→port 的那个；
    没有运行中的（平台到期停掉了）就取同池最近一个同名作业，克隆重开（端口在克隆配置上核对）。"""
    js = [j for j in cli.jobs(s["job"]) if j.get("taskName") == s["job"] and j.get("poolName") == s["pool"]]
    run = [j for j in js if _running(j)]
    if run:
        j, _, why = find_job(cli, run, s, human)
        return j, why, False
    if not js:
        return None, f"平台上没有 {s['job']}（{s['pool']}）的作业", False
    return max(js, key=lambda j: parse_time(j["createTime"])), None, True


def stop_job(r: _Run, cli: P.Client, key: str, j: dict, name: str, wait_s: float, poll: float) -> None:
    """停掉平台上的作业 j、等它停下（每 poll 秒按名字查一次列表，最多 wait_s 秒）。续租与换人、关机共用。
    进度记进 op.json 这一台（key）：stop_sent（停止请求已发）→ stopped（确认停下）。"""
    r.human()
    _srv(key, stop_sent=True)
    cli.stop(j["id"])
    _until(lambda: not any(x.get("id") == j["id"] and _running(x) for x in cli.jobs(name)), "停下", wait_s, poll)
    _srv(key, stopped=True)


def _fail_detail(d: dict, limit: int = 250) -> str:
    """提取作业行或角色的报错说明（截断至 limit 字保留核心报错）。"""
    for k in _FAIL_DETAIL_KEYS:
        v = d.get(k)
        if isinstance(v, str) and v.strip():
            s = v.strip()
            return s if len(s) <= limit else s[:limit] + "…"
    return ""


def _fmt_fail_msg(prefix: str, raw_st: str, detail: str, *, fallback_st: str = "异常") -> str:
    st_label = _ROLE_STATUS_NAMES.get(raw_st, raw_st) or fallback_st
    if detail:
        return f"{prefix}（{st_label}）：{detail}"
    return f"{prefix}（{st_label}），请到平台查看作业日志"


def _job_failed(j: dict, roles: list[dict] | None = None) -> str | None:
    """平台上该作业是否已进入明确失败或非运行终态（用于 submit_job 快速识别失败避免空等超时，#562、#567）。
    若列表行仍处于运行/排队/等待/创建等活跃态（_job_active），绝不判失败。
    同时支持列表行本身（failedCount/status/taskStatus）与角色详情 workTaskRoleVOList（status 0/1/6 活跃、3 失败、2/4/5 非运行终态及 remark）。"""
    if _job_active(j):
        return None
    try:
        failed_n = int(j.get("failedCount") or 0)
    except (TypeError, ValueError):
        failed_n = 0
    raw_st = _raw_status(j)
    st_low = raw_st.lower()
    if failed_n >= 1 or st_low in _FAILED_STATUS or st_low in _ROLE_FAIL_CODES:
        return _fmt_fail_msg("平台新作业进入失败终态", raw_st, _fail_detail(j), fallback_st="失败" if failed_n >= 1 else "异常")
    role_rows = [r for r in (roles or ()) if isinstance(r, dict)]
    if not role_rows:
        return None
    # 1) 任一角色明确失败（status=="3" 或命中 _FAILED_STATUS）：立即返回失败原因
    for role in role_rows:
        r_st = _raw_status(role)
        r_low = r_st.lower()
        if r_low in _ROLE_FAIL_CODES or r_low in _FAILED_STATUS:
            return _fmt_fail_msg("平台新作业进入失败终态", r_st, _fail_detail(role), fallback_st="失败")
    # 2) 无明确失败角色时，任一角色仍处于活跃态（0 创建中 / 1 运行中 / 6 等待中 等）则继续等
    if any(_job_active(role) for role in role_rows):
        return None
    # 3) 全部角色均已进入非运行终态（2 成功/已结束、4 暂停、5 停止）：判定为未进入运行态的终态失败
    if all(_raw_status(role).lower() in _ROLE_TERMINAL_CODES for role in role_rows):
        picked = next((role for role in role_rows if _fail_detail(role)), role_rows[0])
        return _fmt_fail_msg("平台新作业未进入运行态", _raw_status(picked), _fail_detail(picked), fallback_st="已终止")
    return None


def submit_job(r: _Run, cli: P.Client, key: str, c: dict, name: str, pool: str, wait_s: float, poll: float) -> dict:
    """提交克隆配置 c、等新作业运行：先记下平台上同名作业的 id，提交后每 poll 秒查一次，新出现的同名、同池、运行中的就是它。
    若新出现的同名同池作业非运行且非活跃（runningCount==0 且 not _job_active），先检查列表行，再按需查一次 cli.roles(id) 经 _job_failed 判定是否已失败或进入非运行终态，
    命中立即抛 PlatformError 停止等待（绝不自动重试；活跃/等待态不额外调 cli.roles）。
    续租与换人、开机共用。进度：submit_sent（已提交）→ up（已运行，带新作业 id）。
    平台明确没收的（Refused）把 submit_sent 清掉再抛：什么都没提交，再点一次会克隆重开。返回平台上新作业那一行。"""
    before = {x.get("id") for x in cli.jobs(name)}
    _srv(key, submit_sent=True)
    try:
        cli.submit(c)
    except P.Refused:
        _srv(key, submit_sent=False)
        raise

    def _poll_new() -> dict | None:
        cands = [x for x in cli.jobs(name) if x.get("id") not in before and x.get("taskName") == name and x.get("poolName") == pool]
        for x in cands:
            if _running(x):
                return x
        for x in cands:
            if _job_active(x):
                continue
            why = _job_failed(x)
            if why:
                raise P.PlatformError(why)
            jid = x.get("id")
            if jid and hasattr(cli, "roles"):
                why = _job_failed(x, cli.roles(jid))
                if why:
                    raise P.PlatformError(why)
        return None

    new = _until(_poll_new, "运行", wait_s, poll)
    _srv(key, up=True, job=new.get("id"))
    return new


def _note(kind: str, old: dict | None, name: str | None, x: dict) -> str:
    """出错时这一台此刻的状态（给页面与通知），按 op.json 里记的进度标记 x 写。kind：renew / off / swap / open；
    old：停掉的那台（续租里就是它自己；开新的没有）；name：新作业的使用人（自用主机按主机名称叫）。"""
    again = "续租" if kind == "renew" else "开机"
    if x.get("up"):
        if kind in ("renew", "recover") and old and old.get("mine"):
            what, fix = "worker", "点「继续」（只等 ssh、拉起 worker，不碰平台）"
        elif kind in ("renew", "recover") and old and F.borrowed(old):
            what, fix = "worker", "等能连上后看板下一轮采集会自动拉起 worker（或手动 labmon worker start）"
        else:
            what, fix = "保活", "等能连上后在它的详情页点「开保活」"
        return (f"{name} 的新作业已在平台上运行，只是 ssh 或 {what}没弄好：{fix}；不要再{again}，"
                + ("否则会把新作业又停掉。" if kind == "renew" else "免得重复开。"))
    if x.get("submit_sent"):
        return f"{name} 的新作业已提交，还没等到运行：到平台上看它的状态；不要再{again}，免得重复开。"
    if x.get("stopped"):
        if kind == "renew":
            return f"{name} 的旧作业已停、新作业没提交成，这台现在不可用：再点一次续租会克隆重开。"
        if old.get("mine"):
            return (f"你的自用主机 {old['id']} 的作业已停、已标成归还"
                    + (f"；{name} 的新作业还没提交：要接着开就在这个池点「+ 开新的」。" if kind in ("swap", "move") else "。"))
        return (f"{old['holder']} 的作业已停，这台从清单删掉登记（这次没删成的，看板下一轮自动再删）"
                + ("；新作业还没登记上：要接着开就在这个池点「+ 开新的」。" if kind in ("swap", "move") else "。"))
    if x.get("stop_sent"):
        return f"{old['label'] if old.get('mine') else old['holder']} 的停止请求已发出，还没确认停下：到平台上看它的状态。"
    return "平台上什么都没动。"


def public_running(cli: P.Client, cfg: dict) -> int:
    return sum(1 for j in cli.jobs() if _running(j) and j.get("poolName") not in cfg["private_pools"])


def keepalive(s: dict, cfg: dict, ssh_fn, poll: float, wait_s: float) -> str:
    """等这一台 ssh 连得上，开保活（fleet.ka_start：已在跑不重开，GPU 上还有别的进程不开，开了以后盯一阵、有实验上来就让出）。
    每次尝试只连一次：连不上隔 poll 秒再试；连上了但保活没开成就报错，不重试。"""
    if not F.ka_cmd(s, cfg):
        _until(lambda: ssh_fn(s, "true", timeout=60)[0] != 255, "连上", wait_s, poll)
        return "ssh 已连上；[fleet] 没写 keepalive_cmd，没开保活"
    res, note = _until(lambda: (r := F.ka_start(s, cfg, "看板", ssh_fn))[0] != "ssh" and r, "连上", wait_s, poll)
    if res == "busy":
        raise P.PlatformError(f"ssh 连上了，GPU 上还有 {note} 个进程，没开保活，免得和它抢 GPU")
    if res != "ok":
        raise P.PlatformError(f"ssh 连上了，{note or '保活没起来'}")
    return "ssh 已连上，保活已在跑" if note.startswith("already") else "ssh 已连上，保活已开"


def mine_up(s: dict, ssh_fn, poll: float, wait_s: float, start_worker=None, ovr=None, lease_days: int | None = None) -> str:
    """自用主机与借用中组内服务器续租后：等 ssh 连得上（每次只连一次，连不上隔 poll 秒再试），再交给 renew.after 挡住或放行、拉起 worker。"""
    _until(lambda: ssh_fn(s, "true", timeout=60)[0] != 255, "连上", wait_s, poll)
    h = next((x for x in active_hosts() if x["id"] == s["id"]), {})
    days = h.get("lease_days") if h.get("lease_days") is not None else lease_days
    end = lease_end(parse_time((boot().get(s["id"]) or {}).get("created")), days)   # 没存开机参数的没有租期
    label = s.get("label") or h.get("label") or (f"{s['holder']}（{s['id']}）" if s.get("holder") else s["id"])
    kw = {k: v for k, v in (("start_worker", start_worker), ("ovr", ovr)) if v}
    return R.after(s["id"], label, end, **kw)


def run_renew(cfg: dict, cli: P.Client, code: str | None, ids: list[str], ack=(), password=P.password,
              pace: float = 3, poll: float = 20, wait_s: float = 900, ssh_poll: float = 30, ssh_wait_s: float = 900,
              probe=_probe, probe_mine=_probe_mine, ssh_fn=None, forget_fn=None, start_worker=None, ovr=None, t: float | None = None,
              auto_mode: str | None = None, auto_end: int | None = None, auto_summary: str | None = None,
              ignore_lw: bool = False) -> None:
    """后台线程：批量续租，组内服务器与自用主机同一条流程。ack：页面上确认过“会中断在跑的实验”的服务器。
    auto_mode："gentle"（温和空闲自动续租）或 "force"（临期强续保卡），完成或失败后回写 auto_renew.json 按期熔断记录（绝不重试）。
    ignore_lw：仅对自用主机（s.get("mine")）跳过本地盘写入风险确认，仍严格拦截在跑任务与未识别占卡（#326）。
    自用主机与借用中组内服务器的最后一步是等 ssh、拉起 worker、解除预备（不开保活：保活归 worker 管，借用状态保持不归还）。出错停在那一步，不往下做，也不自动重试。"""
    ssh_fn = ssh_fn or F.ssh
    forget_fn = forget_fn or F.forget
    srv = {x["id"]: x for x in FB.slots(cfg)}
    r = _Run(pace)
    cur, done = None, []
    try:
        url, user = platform_conf(cfg)
        login(r, cli, code, user, password)
        plan, notes = [], []
        for sid in ids:
            s = srv[sid]
            use_worker = bool(s.get("mine") or F.borrowed(s))
            if use_worker:
                st, what = probe_mine(sid, borrowed=F.borrowed(s)) if probe_mine is _probe_mine else probe_mine(sid)
            else:
                st, what = probe(sid)
            _need_ack("renew", s, st, what, ack, "哪台都没动", _lw(s), ignore_lw=ignore_lw)
            r.human()
            j, why, stopped = find_old(cli, s, r.human)
            if j is None:
                raise P.PlatformError(f"{s['holder']}（{sid}）：{why}；哪台都没动")
            r.human()
            c = cli.clone(j["id"])
            if (c or {}).get("taskName") != s["job"] or not P.clone_port_ok(c, s["port"]):
                raise P.PlatformError(f"{s['holder']}（{sid}）克隆出的配置对不上（作业名 {(c or {}).get('taskName')}，"
                                      f"端口要 22→{s['port']}）；哪台都没动")
            plan.append((s, j, c, stopped))
            notes.append(f"{s['holder']}：" + ("已被平台停掉，克隆重开" if stopped else
                                                {"down": "连不上", None: "没探到"}.get(st, F.NAMES.get(st, st))))
        r.step("；".join(notes))
        for s, j, c, stopped in plan:
            cur, sid, name = s, s["id"], s["job"]
            if s.get("mine"):
                R.begin(sid)                         # 停旧作业前记下本地文件依赖，续租后据此决定放不放行
            if stopped:
                if s["pool"] not in cfg["private_pools"] and cfg.get("public_max") is not None:
                    r.human()
                    n = public_running(cli, cfg)
                    if n >= cfg["public_max"]:
                        raise P.PlatformError(f"公用池已开 {n} 台（全组上限 {cfg['public_max']}），再开 {name} 会超")
                _srv(sid, stopped=True)
                r.step("作业已被平台停掉，跳过")
            else:
                stop_job(r, cli, sid, j, name, wait_s, poll)
                r.step(f"{_created(j)} 创建的已停")
            r.human()
            new = submit_job(r, cli, sid, c, name, s["pool"], wait_s, poll)
            t1 = time.time() if t is None else t
            F.edit_state("boot.json", lambda b, s=s, new=new: b.setdefault(s["id"], {}).update(
                holder=s["holder"], job=s["job"], job_id=new.get("id"), created=new.get("createTime"), clone=c,
                clone_job=new.get("id"), src="续租", t=round(t1)))
            _clear_stopped(sid)
            F._event("fleet_renew", sid, f"{s['holder']}（{sid}）续租：新作业 {_created(new)} 创建", t1, s["holder"])
            r.step(f"{_created(new)} 创建")
            forget_fn(s)
            from . import overview as O
            if s.get("mine") or F.borrowed(s):
                note = mine_up(s, ssh_fn, ssh_poll, ssh_wait_s, start_worker, ovr, lease_days=cfg.get("lease_days"))
                O.clear_relaunch(sid)
            else:
                note = keepalive(s, cfg, ssh_fn, ssh_poll, ssh_wait_s)
                _probe(sid, suppress_up=True) if probe is _probe else probe(sid)
                O.clear_relaunch(sid)
            _srv(sid, ka=True)
            done.append(s["label"] if s.get("mine") else s["holder"])
            if auto_mode:
                _finish_auto_try(sid, auto_end, auto_mode, ok=True, err=None, t=t1)
                if auto_mode == "force" and not F.borrowed(s):
                    accts = _holder_notify_accounts(s)
                    if accts:
                        notify([f"{s['holder']}（{sid}）强续完成：{note}"], to=accts, cat="host_lease")
            if s is plan[-1][0]:
                r.done(note)
            else:
                r.step(note)
        cur = None
        prefix = "强续完成" if auto_mode == "force" else "自动续租完成" if auto_mode == "gentle" else "续租完成"
        notify([f"{prefix}：{'、'.join(done)}"], cat="fleet_ops")
    except Exception as x:  # noqa: BLE001 — 停在出错的那一步，页面写明这一台此刻的状态
        note = _note("renew", cur, (cur["label"] if cur.get("mine") else cur["holder"]) if cur else None,
                     op().get("servers", {}).get(cur["id"], {}) if cur else {})
        rest = [srv[i]["holder"] for i in ids if srv[i]["holder"] not in done and srv[i].get("label") not in done
                and (cur is None or i != cur["id"])]
        if done:
            note += f"已续完：{'、'.join(done)}。"
        if cur and rest:
            note += f"还没动：{'、'.join(rest)}。"
        if auto_mode:
            for sid in ids:
                if srv[sid]["holder"] not in done and srv[sid].get("label") not in done:
                    _finish_auto_try(sid, auto_end, auto_mode, ok=False, err=str(x))
        steps = op().get("steps") or []
        r.fail(x, note)
        step_name = steps[r.i]["name"] if r.i < len(steps) else "?"
        notify([f"续租失败（{step_name}）：{x}。{note}"], cat="fleet_ops")


def run_recover(cfg: dict, cli: P.Client, code: str | None, ids: list[str], password=P.password,
                pace: float = 3, poll: float = 20, wait_s: float = 900, ssh_poll: float = 30, ssh_wait_s: float = 900,
                probe=_probe, ssh_fn=None, forget_fn=None, start_worker=None, ovr=None, t: float | None = None,
                down_since: int | None = None) -> None:
    """后台线程：平台异常停机自动按 boot.json 克隆配置重新开机并善后（#321）。
    严格复用 submit_job、mine_up、keepalive 唯一实现；任一步失败即熔断并推送紧急告警转人工，绝不重试。"""
    ssh_fn = ssh_fn or F.ssh
    forget_fn = forget_fn or F.forget
    srv = {x["id"]: x for x in FB.slots(cfg)}
    sid = ids[0]
    s = srv[sid]
    label = s["label"] if s.get("mine") else f"{s['holder']}（{sid}）"
    r = _Run(pace)
    try:
        url, user = platform_conf(cfg)
        login(r, cli, code, user, password)
        c = (boot().get(sid) or {}).get("clone")
        if not c or (c.get("taskName") != s["job"]) or not P.clone_port_ok(c, s["port"]):
            raise P.PlatformError(f"{label} 的开机参数缺少有效克隆配置（作业名 {s['job']}，端口 22→{s['port']}）；什么都没动")
        if s["pool"] not in cfg["private_pools"] and cfg.get("public_max") is not None:
            r.human()
            n = public_running(cli, cfg)
            if n >= cfg["public_max"]:
                raise P.PlatformError(f"公用池已开 {n} 台（全组上限 {cfg['public_max']}），再开 {s['job']} 会超；什么都没动")
        r.step(f"{s['job']}（{s['pool']}，端口 22→{s['port']}）")
        if s.get("mine"):
            R.begin(sid)
        r.human()
        new = submit_job(r, cli, sid, c, s["job"], s["pool"], wait_s, poll)
        t1 = time.time() if t is None else t
        F.edit_state("boot.json", lambda b, s=s, new=new: b.setdefault(s["id"], {}).update(
            holder=s["holder"], job=s["job"], job_id=new.get("id"), created=new.get("createTime"), clone=c,
            clone_job=new.get("id"), src="自动拉起", t=round(t1)))
        _clear_stopped(sid)
        log_events([{"kind": "auto_recover", "host": sid, "who": s.get("holder"),
                     "msg": f"平台异常停机自动拉起：{label} 已重新提交，新作业 {_created(new)} 创建"}])
        r.step(f"{_created(new)} 创建")
        forget_fn(s)
        from . import overview as O
        if s.get("mine") or F.borrowed(s):
            note = mine_up(s, ssh_fn, ssh_poll, ssh_wait_s, start_worker, ovr, lease_days=cfg.get("lease_days"))
            O.clear_relaunch(sid)
        else:
            note = keepalive(s, cfg, ssh_fn, ssh_poll, ssh_wait_s)
            _probe(sid, suppress_up=True) if probe is _probe else probe(sid)
            O.clear_relaunch(sid)
        _srv(sid, ka=True)
        _finish_recover_try(sid, down_since, ok=True, err=None, t=t1)
        r.done(note)
        ok_msg = f"{label} 自动拉起完成：{note}"
        notify([ok_msg], cat="fleet_ops")
        accts = _holder_notify_accounts(s)
        if accts:
            notify([ok_msg], to=accts, cat="host_lease")
    except Exception as x:  # noqa: BLE001 — 失败即熔断转人工，绝不重试
        _finish_recover_try(sid, down_since, ok=False, err=str(x))
        note = _note("recover", s, s["label"] if s.get("mine") else s["holder"],
                     op().get("servers", {}).get(sid, {}))
        steps = op().get("steps") or []
        r.fail(x, note)
        step_name = steps[r.i]["name"] if r.i < len(steps) else "?"
        err_msg = f"{label} 自动拉起失败：停在「{step_name}」— {x}（需人工处理）。{note}"
        log_events([{"kind": "auto_recover", "host": sid, "who": s.get("holder"), "msg": err_msg}])
        notify([err_msg], cat="fleet_ops")
        accts = _holder_notify_accounts(s)
        if accts:
            holder_err = f"{label} 自动拉起失败：停在「{step_name}」— {x}（联系管理员处理）。{note}"
            notify([holder_err], to=accts, cat="host_lease")


def run_ka(cfg: dict, cli, code, ids: list[str], ssh_poll: float = 30, ssh_wait_s: float = 300,
           probe=_probe, ssh_fn=None, forget_fn=None, start_worker=None, ovr=None) -> None:
    """后台线程：给选的服务器开保活，不碰平台。上次探测报主机密钥变了的，先清掉旧密钥；先探一次，在跑实验或有未识别进程的不开。
    自用主机（续租停在最后一步时的「继续」）：等 ssh、拉起 worker、解除预备。"""
    ssh_fn = ssh_fn or F.ssh
    forget_fn = forget_fn or F.forget
    srv = {x["id"]: x for x in FB.slots(cfg)}
    sts = F._load_state()
    r = _Run(0)
    try:
        r.mark("run")
        for k, sid in enumerate(ids):
            s = srv[sid]
            if s.get("mine"):
                note = mine_up(s, ssh_fn, ssh_poll, ssh_wait_s, start_worker, ovr)
            else:
                if "主机密钥" in str((sts.get(sid) or {}).get("error")):
                    forget_fn(s)
                st, what = probe(sid)
                if st in ("job", "unknown"):
                    raise P.PlatformError(f"{s['holder']}（{sid}）现在{F.NAMES[st]}（{what}），不开保活，免得和它抢 GPU")
                note = keepalive(s, cfg, ssh_fn, ssh_poll, ssh_wait_s)
                probe(sid)
            _srv(sid, ka=True)
            if k == len(ids) - 1:
                r.done(note)
            else:
                r.step(note)
    except Exception as x:  # noqa: BLE001
        r.fail(x)


def run_borrow(cfg: dict, cli, code, ids: list[str], until: float | None = None, projects=None, begin=None, light: bool = False,
               away: bool = False, account: str | None = None) -> None:
    """后台线程：借来用（borrow.begin），每做完一步写进 op.json，页面上和别的操作一样显示进度；借不了就停在那一步。"""
    from . import borrow as B                     # borrow 在上层 import 本模块，这里只能延迟 import
    r = _Run(0)
    try:
        r.mark("run")
        r.done((begin or B.begin)(ids[0], until, projects, step=r.step, light=light, away=away, account=account))
    except Exception as x:  # noqa: BLE001
        r.fail(x)


def _quota(jobs: list[dict], cfg: dict, pool: str) -> tuple[int, int | None, bool]:
    """平台上与这个池同类（专用或公用）的运行中作业数、上限、是否专用。"""
    priv = FB.is_private(cfg, pool)
    n = sum(1 for j in jobs if _running(j) and FB.is_private(cfg, j.get("poolName") or "") == priv)
    return n, cfg.get("private_max") if priv else cfg.get("public_max"), priv


def _unlisted_ports(cli: P.Client, cfg: dict, jobs: list[dict], human, note=lambda m: None) -> list[tuple[str, int]]:
    """平台上运行中、看板没登记的作业占的端口（各取一次详情，每次隔几秒）：挑端口时避开。note(文字)：进度写给页面看。"""
    known = {e.get("job_id") for e in boot().values()}
    own = {h.get("platform_job") for h in active_hosts() if h.get("platform_job")}
    todo = [j for j in jobs if _running(j) and j.get("id") not in known and j.get("taskName") not in own]
    out = []
    for k, j in enumerate(todo, 1):
        note(f"读第 {k}/{len(todo)} 个未登记作业（{j.get('taskName')}）的端口")
        human()
        for role in cli.roles(j["id"]):
            d = from_detail({"workTaskRoleVOList": [role]})
            node = FB.ext_host(d.get("ip"), cfg)
            out += [(node, int(v)) for v in (d.get("ports") or {}).values() if node and str(v).isdigit()]
    return out


def _old_job(r: _Run, cli: P.Client, kind: str, old: dict, ack, probe, probe_mine) -> tuple[dict | None, list[dict], str | None]:
    """关机、换人：核对要停掉的那台。先探一次（按 _need_ack 的规则，在跑、未识别、没探到的要勾过确认），再在平台上找到它运行中的作业。
    返回 (作业, 角色, 探到的状态)。关机时连不上、平台上也没有它运行中的作业（多半已被平台停掉）：作业 None，只在看板上标关机。"""
    st, what = (probe_mine if old.get("mine") else probe)(old["id"])
    _need_ack(kind, old, st, what, ack, "什么都没动", _lw(old))
    r.human()
    run = [j for j in cli.jobs(old["job"]) if j.get("taskName") == old["job"] and j.get("poolName") == old["pool"] and _running(j)]
    if not run and kind == "off" and st == "down" and not old.get("mine"):
        return None, [], st
    if not run:
        raise P.PlatformError(f"平台上没有运行中的 {old['job']}（{old['pool']}）；什么都没动"
                              + ("：连不上的服务器先点「关机」（平台上已没有它的作业时直接删掉登记），再在这个池点「+ 开新的」" if st == "down" and kind in ("swap", "move") else ""))
    oj, roles, why = find_job(cli, run, old, r.human)
    if oj is None:
        raise P.PlatformError(f"{why}；什么都没动")
    return oj, roles, st


def _new_job(r: _Run, cli: P.Client, cfg: dict, old: dict | None, oj: dict | None, prev: dict | None, pool: str | None, name: str, tcp,
             *, kind: str = "swap", spec: str | None = None) -> dict:
    """换人、换节点、开机：拼好要提交的新作业并逐项核对（不提交）。模板：换人/换节点克隆旧作业，开机用这个池的模板作业；
    数配额、定作业名（同名在跑就加后缀）、挑端口（接替的那台的端口优先，没登记的运行中作业占的也避开）、核对规格、挂载卷、镜像。
    返回 {job 作业名, pool, port, c 克隆配置, nodes 池的节点, spec, spec_name, note 核对步骤的说明}；有一项不对就抛错，什么都没动。"""
    pl = prev["pool"] if prev else pool
    if old:
        r.human()
        base = cli.clone(oj["id"])
        if not base or not P.clone_port_ok(base, old["port"]):
            raise P.PlatformError(f"克隆出的配置端口不是 22→{old['port']}（作业 {oj['id']}）；什么都没动")
    else:
        base = FB.ref(pl)[1]                                      # 开新的：这个池最近一份克隆配置（含关机删了登记的那台留下的）
        if base is None:
            raise P.PlatformError(f"开机参数里没有 {pl} 的克隆配置做模板：先与平台核对；什么都没动")
    orig_spec = FB.summary(base)["spec"]
    spec = (spec or "").strip() or None
    if kind == "move":
        if not spec:
            raise P.PlatformError("换节点要选目标规格；什么都没动")
        if orig_spec and spec == orig_spec:
            raise P.PlatformError("目标规格与当前规格相同：原地重启请用「续租」；什么都没动")
    target_spec = spec or orig_spec
    pp = FB.people(cfg).get(name) or {}
    r.human()
    jobs = cli.jobs()
    n, lim, priv = _quota(jobs, cfg, pl)
    if lim is not None and n - (1 if old else 0) + 1 > lim:
        raise P.PlatformError(f"{'专用' if priv else '公用'}池运行中 {n} 台（上限 {lim}），再开会超；什么都没动")
    job = FB.job_name(name, FB.taken_jobs(cfg, old["job"] if old else None,
                                          [j.get("taskName") for j in jobs if _running(j) and (not oj or j.get("id") != oj.get("id"))]))
    nodes = FB.pool_nodes(cfg, pl)
    used = FB.used_ports(cfg, _unlisted_ports(cli, cfg, jobs, r.human, lambda m: r.mark("run", m)))
    port, why = FB.pick_port(cfg, nodes, used, int(prev["port"]) if prev else FB.back_port(cfg, pl, name), [(old["ssh"], old["port"])] if old else [], tcp,
                             what="原端口" if prev else "上次的端口")
    img, cmd, _ = FB.settings_of(pp)
    c = FB.compose(base, job, img, cmd, port, spec=target_spec)
    same_spec = bool(orig_spec and target_spec == orig_spec)
    checks = FB.check(cli, c, r.human, freed=bool(old and same_spec))
    bad = [x for x in checks if x["ok"] is False]
    if bad:
        raise P.PlatformError("；".join(f"{x['item']}：{x['note']}" for x in bad) + "；什么都没动")
    sp_chk = next((x for x in checks if x["item"] == "规格"), None)
    sp_note = sp_chk["note"] if sp_chk and sp_chk.get("ok") is True else None
    sp_label = sp_note.split("，", 1)[0] if sp_note and "，" in sp_note else FB.spec_name(FB.pool_specs(pl), target_spec)
    return {"job": job, "pool": pl, "port": port, "c": c, "nodes": nodes, "spec": target_spec, "spec_name": sp_label,
            "note": f"开 {name}" + (f"（作业名 {job}）" if job != name else "") + f"：{FB.summary(c)['image']}"
            + (f"，规格 {sp_label}" if sp_label else "") + f"，端口 {port}（{why}）"}


def _mark_off(hosts: dict, old: dict, oj: dict | None, t1: float, *, drop: bool = True) -> None:
    """旧作业已停（或平台上已没有它）：自用主机在主机清单里标成已归还（看板不再连它、不起 worker，之后可在别处开回来）；
    组内服务器关机（drop）时删掉登记（_drop，#632）；换人、换节点先留着登记（_adopt 要在原块上改 holder），新服务器没登记上就出错时 run_swap 再删。记 fleet_off。"""
    sid = old["id"]
    # 上次核对存的运行中作业里删掉它：预览（taken_jobs）不再当它的名字占着。停了的按作业 id；平台上已没有它（oj 为空）的，
    # _old_job 刚读的列表里这个池已没有这个名字在运行，存着的同名同池的行都是过时的
    gone = (lambda x: x.get("id") == oj.get("id")) if oj else (lambda x: x.get("name") == old["job"] and x.get("pool") == old["pool"])
    F.edit_state("platform.json", lambda d: d.get("running") is not None and d.update(running=[x for x in d["running"] if not gone(x)]))
    if old.get("mine"):
        hosts["return_mine"](sid)
    elif drop:
        _drop(hosts, old, {"t": round(t1), "holder": old["holder"]}, oj)
    F._event("fleet_off", sid, f"{old['holder']}（{sid}）关机：" + (f"{_created(oj)} 创建的作业已停" if oj else "平台上已没有它的作业")
             + ("，自用主机已标成归还" if old.get("mine") else "，已从清单删掉登记" if drop else ""), t1, old["holder"])


def _drop(hosts: dict, s: dict, rec: dict, oj: dict | None = None) -> None:
    """组内服务器关了机就删掉登记（#632，维护者 12-04 定：不收起、不留关机的卡）：boot.json 这一台记 dropped
    （rec 的关机时刻 t 与当时的使用人 holder，加端口、池与 ssh 目标：开新的时 fleetboot.back_port 沿用端口，fleetboot.ext_host 换算节点地址），
    开机参数留着当池的模板作业与新的人默认；再从主机清单删掉 [[fleet.servers]] 这一块（hosts["remove"]，即 config.remove_fleet_server）。
    先记 pending 再删、删成了才去掉：删块出错时这次报错，主看板下一轮 finish_drops 再删。"""
    F.edit_state("boot.json", lambda b: _mark_dropped(b, s, rec, oj, pending=True))
    hosts["remove"](s["id"])
    _forget_id(s["id"])
    F.edit_state("boot.json", lambda b: _unpend(b, s["id"]))


def _forget_id(sid: str) -> None:
    """这台从清单删掉了（关机删登记、换人换节点换了 id）：本机按它的 id 记的平台操作状态一并去掉——自动续租与自动拉起的豁免、熔断、提醒与冷却，
    预备续租的进度（renew.json），上次平台核对里这台的 stopped 与提示（_clear_stopped，#640）。之后同一个 id 开回来（可能是别人、新作业）从头算，不沿用上一台的「本期不续」「不自动拉起」「预备续租」（#632）。
    使用记录（hours、series）、事件与审计不动；共享盘上这台目录下的临时指令与队列在开回来时清（run_swap 按 conn["reused"]）。"""
    for name in ("auto_renew.json", "auto_recover.json"):
        if F.state_file(name).exists():
            F.edit_state(name, lambda d: [v.pop(sid, None) for v in d.values() if isinstance(v, dict)])
    if any(sid in v for v in R.state().values() if isinstance(v, dict)):
        R._update(lambda st: [v.pop(sid, None) for v in st.values() if isinstance(v, dict)])
    _clear_stopped(sid)


def _mark_dropped(b: dict, s: dict, rec: dict, oj: dict | None = None, *, pending: bool) -> None:
    e = b.setdefault(s["id"], {})
    e.pop("off", None)
    e.update(dropped={**rec, "port": int(s.get("port") or 0), "pool": s.get("pool"), "ssh": s.get("ssh"), **({"pending": True} if pending else {})},
             **({"job_id": oj.get("id"), "job": s["job"]} if oj else {}))


def _unpend(b: dict, sid: str) -> None:
    ((b.get(sid) or {}).get("dropped") or {}).pop("pending", None)


def drop_pending(e: dict | None) -> bool:
    """这一台在看板上关了机、登记还没删成（dropped.pending）：自动续租与自动拉起的候选（_active_slots）不算它，finish_drops 下一轮再删。"""
    return bool(((e or {}).get("dropped") or {}).get("pending"))


def finish_drops() -> list[str]:
    """关了机、登记还没删成的（_drop 删块那步出错，或 #632 迁移刚换上的），主看板每轮再删一次；删成了去掉 pending（#632）。
    只认 pending：之后手工重新登记同一个 id 的不动。有平台操作在做时这轮不动。返回给服务日志的话；删不成的照旧抛出，下一轮再试。"""
    if op().get("active"):
        return []
    todo = [sid for sid, e in boot().items() if drop_pending(e)]
    if not todo:
        return []
    reg = {x["id"]: x for x in (F.conf() or {"servers": []})["servers"]}
    out = []
    for sid in todo:
        if sid in reg:
            C.remove_fleet_server(sid)
            out.append(f"{reg[sid].get('holder')}（{sid}）已关机，从清单删掉登记")
        _forget_id(sid)
        F.edit_state("boot.json", lambda b, k=sid: _unpend(b, k))
    return out


def migrate_off(t: float | None = None) -> None:
    """可删（#632 迁移）：部署后主看板的组内探测线程跑过一轮就删，最晚 2026-12-18（连同 serve.Fleet.tick 里调它的那一行）。
    #632 之前关机只在 boot.json 记 off、登记留着：把 off 换成 dropped（端口、池、ssh 取登记，已不在清单里的取开机参数；还登记着的记 pending），
    删登记交给紧接着的 finish_drops（删不成下一轮再删）。只认旧键 off，换完不再触发；有平台操作在做时这轮不动。"""
    if op().get("active") or not any(isinstance(e.get("off"), dict) for e in boot().values()):
        return
    reg = {x["id"]: x for x in (F.conf() or {"servers": []})["servers"]}
    now = round(time.time() if t is None else t)

    def upd(b):
        for sid, e in b.items():
            if isinstance(o := e.get("off"), dict):
                s = reg.get(sid) or {"id": sid, "pool": e.get("pool"), "port": (e.get("ports") or {}).get("22") or 0}
                _mark_dropped(b, s, {"t": o.get("t") or now, "holder": o.get("holder") or e.get("holder")}, pending=sid in reg)
    F.edit_state("boot.json", upd)


def _adopt(cli: P.Client, cfg: dict, kind: str, prev: dict | None, roles: list[dict], plan: dict, nj: dict, name: str, hosts: dict, t1: float, to_me: bool) -> tuple[dict, dict]:
    """新作业已在运行：读它的详情定下 ssh 目标与端口、这台的 id，改主机清单（换人改 holder，开新的加一块；换给自己就把这台移成自用主机），
    写开机参数，记 fleet_boot，连接信息写进 op.json。返回 (新服务器, 连接信息)。"""
    pl = plan["pool"]
    d = from_detail({"workTaskRoleVOList": cli.roles(nj["id"]), "poolName": pl, "createTime": nj.get("createTime")})
    prev_ip = None                                 # 接替的那台原来的内网 IP：新作业在同一台上就照用它的 ssh 目标
    if prev:
        prev_ip = (roles[0].get("ipAddress") if roles else None) or (boot().get(prev["id"]) or {}).get("ip")
    node = FB.ext_host(d.get("ip"), cfg) or (prev["ssh"] if prev and d.get("ip") and d.get("ip") == prev_ip else None) \
        or (plan["nodes"][0] if len(plan["nodes"]) == 1 and (not d.get("ip") or not prev_ip or d.get("ip") == prev_ip) else None)
    if not node:
        raise P.PlatformError(f"新作业在 {d.get('ip')} 上，不知道本机怎么连它：在主机清单里登记这一台")
    nport = int((d.get("ports") or {}).get("22") or plan["port"])
    nsid = next((x["id"] for x in cfg["servers"] if x["ssh"] == node and int(x["port"]) == nport), None) or FB.sid_of(node, nport)
    fleet_ids, job = {x["id"] for x in cfg["servers"]}, plan["job"]
    if to_me:                                      # 换给自己 / 自用主机换节点：组内服务器里这台去掉，主机清单加一台自用主机
        if prev and not prev.get("mine") and prev["id"] in fleet_ids:
            hosts["remove"](prev["id"])
            _forget_id(prev["id"])
        if nsid in fleet_ids and (not prev or nsid != prev["id"]):
            hosts["remove"](nsid)
        nsid = hosts["add_mine"](nsid, job, node, nport, pl, f"{nsid}（自用）", name)
    elif prev and prev["id"] == nsid:
        if (prev["holder"], prev["job"]) != (name, job):
            hosts["holder"](nsid, name, job)
    else:
        if nsid in fleet_ids:
            hosts["holder"](nsid, name, job)
        else:
            hosts["add"](nsid, name, node, nport, pl, job)
        if prev and not prev.get("mine"):
            hosts["remove"](prev["id"])
            _forget_id(prev["id"])
    new = {"id": nsid, "holder": name, "job": job, "ssh": node, "port": nport, "pool": pl}

    reused = []                                    # 开新的落回关机删掉的那台的 ssh 与端口：同一个 id 重新登记（上一任可能是别人）

    def upd(b):
        if prev and prev["id"] != nsid:
            b.pop(prev["id"], None)
        x = b.setdefault(nsid, {})
        if d0 := x.pop("dropped", None):
            reused.append(d0.get("holder"))
        x.update(d, holder=name, job=job, job_id=nj.get("id"), created=nj.get("createTime"), clone=plan["c"], clone_job=nj.get("id"),
                 clone_t=round(t1), src={"swap": "换人", "move": "换节点", "open": "开机"}[kind], t=round(t1))
    F.edit_state("boot.json", upd)
    _clear_stopped(nsid)
    if kind == "move":
        was = f"，原节点 {prev['id']}" if prev and prev["id"] != nsid else ""
        msg = f"{name}（{nsid}）换节点：新作业 {_created(nj)} 创建{was}"
    else:
        was = f"，接替 {prev['holder']}（{prev['id']}）" if prev and (prev["holder"] != name or prev["id"] != nsid) else ""
        msg = f"{name}（{nsid}）开机：新作业 {_created(nj)} 创建{was}"
    F._event("fleet_boot", nsid, msg + (f"，作业名 {job}" if job != name else "") + ("，接成自用主机" if to_me else ""), t1, name)
    conn = {"sid": nsid, "holder": name, "cmd": f"ssh -p {nport} {node}", "image": FB.summary(plan["c"])["image"],
            "spec": plan.get("spec_name") or FB.summary(plan["c"])["spec"], "mine": to_me, "reused": bool(reused)}
    F.edit_state("op.json", lambda st: st.update(conn=conn))
    return new, conn


def _mine_host_spec(hid: str, tgt: dict) -> dict:
    """接成自用主机后的主机配置（含 worker_home 与 python）：优先从主机清单读，测试打桩未改清单时照模板补齐。"""
    found = next((h for h in C.active_hosts() if str(h["id"]) == hid), None)
    if found is not None:
        return found
    tpl = C._guest_tpl(C.all_hosts())
    return C.host_defaults({**{k: tpl[k] for k in ("python", "data_root", "worker_home", "ka_bin") if k in tpl}, **tgt})


def run_swap(cfg: dict, cli: P.Client, code: str | None, ids=(), kind: str = "swap", person: str | None = None,
             pool: str | None = None, spec: str | None = None, ack=(), password=P.password,
             pace: float = 3, poll: float = 20, fast: float = 6, wait_s: float = 900, ssh_poll: float = 30, ssh_wait_s: float = 900,
             probe=_probe, probe_mine=_probe_mine, ssh_fn=None, forget_fn=None, tcp=None, hosts=None, t: float | None = None,
             account: str | None = None, clear_ovr=None) -> None:
    """后台线程：关机（off）、换人（swap：同一个池，停旧作业后立刻开新的，沿用端口，可选换规格）、
    换节点（move：同人同池，停旧作业后立刻按新规格开新的，端口按现有规则挑）、开机（open：在一个池开新的，可选规格；关了机的已删掉登记，#632）。
    登录 → 核对（_old_job：探旧服务器、在平台上找到旧作业；_new_job：拼好新作业并逐项核对），有一项不对就什么都不动 →
    停旧作业（stop_job，停旧到提交新之间每 fast 秒查一次，空档只有十几秒；停下就记关机或归还，_mark_off）→ 关机到此为止（删掉登记）；
    提交新作业、等运行（submit_job）→ 登记新服务器（_adopt）→ 等 ssh、开保活 → 给出连接命令。出错停在那一步，不自动重试。
    旧服务器可以是自用主机：worker 有任务在跑就拒绝（先在主机页暂停队列），停了作业后标成已归还；
    新的使用人是自己时（或自用主机换节点），开好的服务器接成自用主机（也先开保活，worker 由看板下一轮采集拉起），并清掉同 id 遗留的借用指令（guest、target=borrow 的 deadline）。
    关机时连不上、平台上也没有它运行中的作业：直接删掉登记。换人、换节点停了旧作业、新服务器还没登记上就出错时，旧的那台也删掉登记（_drop）。
    hosts：改主机清单的函数（holder、add、remove 管组内服务器，add_mine、return_mine 管自用主机），测试替换用。"""
    ssh_fn, forget_fn, tcp = ssh_fn or F.ssh, forget_fn or F.forget, tcp or FB.tcp_open
    ovr_run = (lambda h, cmd: ssh_fn(h, cmd)[:2]) if ssh_fn is not F.ssh else None
    ovr_fn = clear_ovr or clear_overrides
    hosts = hosts or {"holder": C.set_fleet_holder, "add": C.add_fleet_server, "remove": C.remove_fleet_server,
                      "add_mine": lambda *a: C.add_mine_host(*a)[1],
                      "return_mine": lambda hid: C.set_returned(hid, fmt_time(time.time(), year=True))}
    srv = {x["id"]: x for x in FB.slots(cfg)}
    sid0 = ids[0] if ids else None
    old = srv[sid0] if sid0 and kind in ("off", "swap", "move") else None      # 要停掉的服务器
    prev = old                                                                 # 新作业接替的服务器（换人/换节点：旧服务器；开机开的是新的）
    key = sid0 or "new"                                                        # op.json 里这一台进度的键
    name = old["holder"] if kind == "move" and old else (person or (prev or {}).get("holder"))
    r = _Run(pace)
    stopped, touched = False, []                                               # 旧作业停了；_adopt 已改过主机清单（改 holder、加新的、删旧的）：出错时据此决定删不删旧登记

    def track(f):
        def g(*a):
            out = f(*a)
            touched.append(f)
            return out
        return g
    try:
        _check_hosted_fleet(cfg, ids, kind)
        url, user = platform_conf(cfg)
        login(r, cli, code, user, password)
        notes, oj, roles, plan = [], None, [], None
        if old:
            oj, roles, st = _old_job(r, cli, kind, old, ack, probe, probe_mine)
            if oj is None:
                r.step(f"连不上，平台上也没有运行中的 {old['job']}（{old['pool']}）")
                _mark_off(hosts, old, None, time.time() if t is None else t)
                r.done("平台上已没有它的作业，已从清单删掉登记")
                return
            notes.append(f"{old['holder']}：{_created(oj)} 创建，现在{F.NAMES.get(st, '没探到')}")
        to_me = False
        if kind != "off":
            if kind == "move":
                to_me = bool(old.get("mine"))
            else:
                actor, error = person_of(account)
                if error:
                    raise P.PlatformError(error)
                to_me = bool(name and actor and name.casefold() == actor.casefold())
                if to_me:
                    name = actor
            plan = _new_job(r, cli, cfg, old, oj, prev, pool, name, tcp, kind=kind, spec=spec)
            notes.append(plan["note"])
        r.step("；".join(notes))
        if old:
            stop_job(r, cli, key, oj, old["job"], wait_s, fast)
            stopped = True
            _mark_off(hosts, old, oj, time.time() if t is None else t, drop=kind == "off")
            if kind == "off":
                r.done("已停；自用主机已标成归还，看板不再连它" if old.get("mine") else "已停；已从清单删掉登记（开机参数、事件与用量留着）")
                notify([f"{old['holder']}（{sid0}）关机完成"], cat="fleet_ops")
                return
            r.step(f"{_created(oj)} 创建的已停")
        else:
            r.human()
        nj = submit_job(r, cli, key, plan["c"], plan["job"], plan["pool"], wait_s, poll)
        r.human()
        new, conn = _adopt(cli, cfg, kind, prev, roles, plan, nj, name, {**hosts, **{k: track(hosts[k]) for k in ("holder", "add", "add_mine", "remove")}},
                           time.time() if t is None else t, to_me)
        r.step(f"{_created(nj)} 创建，{new['id']}" + ("（自用主机）" if conn["mine"] else ""))
        # 接成自用主机的用 fleetboot.mine 里那一项（与续租同口径）：它带着拉起 worker 用的那份 known_hosts。
        # forget 删掉里面这个 host:port 的旧条目（同一 ssh 与端口开回来时旧容器的密钥还在，accept-new 会拒连），
        # 等 ssh 的那次连接把新密钥记回那份（#109：记进状态目录的话，worker 复用长连接不核对，实验会话裸 ssh 被拒）
        tgt = next((s for s in FB.mine(cfg) if s["id"] == new["id"]), new) if conn["mine"] else new
        ovr_cleared, ovr_msg, mine_h = False, "", None
        if conn["mine"]:
            mine_h = _mine_host_spec(new["id"], tgt)
            ovr_cleared, ovr_msg = ovr_fn(new["id"], home=mine_h["worker_home"], borrow_only=not conn.get("reused"), skip={new["id"]}, ssh_fn=ovr_run)
        forget_fn(tgt)
        note = keepalive(tgt, cfg, ssh_fn, ssh_poll, ssh_wait_s)
        _srv(key, ka=True)
        if conn["mine"]:
            if not ovr_cleared:
                ovr_cleared, ovr_msg = ovr_fn(new["id"], home=mine_h["worker_home"], borrow_only=not conn.get("reused"), target=mine_h, ssh_fn=ovr_run)
            if ovr_cleared and ovr_msg.startswith("已清"):
                note += f"；{ovr_msg}"
                log(f"接成自用主机 {new['id']}：{ovr_msg}")
            elif not ovr_cleared:
                log(f"接成自用主机 {new['id']}：未能清理遗留借用指令：{ovr_msg}")
            note += "；看板下一轮采集时拉起 worker"
        else:
            _probe(new["id"], suppress_up=True) if probe is _probe else probe(new["id"])
            from . import overview as O
            from .config import _member_account
            from .users import people_of
            if kind == "swap" or conn.get("reused"):    # 换人、开回关机删掉的同一个 id：前任留在这台目录下的队列与临时指令清掉，只留新使用人的
                acct = _member_account(new.get("holder"), people_of())
                q_pol = {"keep_projects": O._member_allowed_projects(acct) if acct else set(), "rm_sched": True}
                mine_h = _mine_host_spec(new["id"], new)
                ovr_fn(new["id"], home=mine_h["worker_home"], borrow_only=not conn.get("reused"), target=mine_h, ssh_fn=ovr_run, clear_queues=q_pol)
            O.clear_sent(new["id"])
            O.clear_relaunch(new["id"])
        r.done(note)
        notify([f"{name}（{new['id']}）{'换节点' if kind == 'move' else '开机'}完成：{conn['cmd']}"], cat="fleet_ops")
    except Exception as x:  # noqa: BLE001 — 停在出错的那一步，页面写明这一台此刻的状态
        if stopped and not touched and kind in ("swap", "move") and not old.get("mine"):
            try:                                     # 旧作业停了、主机清单还没被 _adopt 动过：旧的那台与关机一样删掉登记，要接着开就在池里「+ 开新的」（#632）
                _drop(hosts, old, {"t": round(time.time() if t is None else t), "holder": old["holder"]}, oj)
            except Exception as y:  # noqa: BLE001 — 删登记没成只记下，原来的错照常报
                log(f"{OP_NAMES[kind]} {sid0} 停下后没删成登记：{y!r}")
        note = _note(kind, old, name, op().get("servers", {}).get(key, {}))
        r.fail(x, note)
        notify([f"{name or key} {OP_NAMES[kind]}停下：{x}"], cat="fleet_ops")


# ---------- 平台登录态低频探活与两段式自动续租（#319） ----------
def _same_period(end1, end2) -> bool:
    return bool(end1 and end2 and abs(float(end1) - float(end2)) < LEASE_PERIOD_TOL_S)


def _holder_notify_accounts(s: dict) -> list[str]:
    """复用 fleet.holder_notify_accounts 唯一实现（#486/#489）。"""
    return F.holder_notify_accounts(s)


def _fleet_low_load(smp: dict, cfg: dict) -> bool:
    """组内他人机除保活外的 CPU / 内存是否处于低负载（复用 [fleet] share 阈值，避免误杀纯 CPU / 内存实验，#319）。"""
    if smp.get("share") is False:
        return False
    sh = cfg.get("share") or {"cpu": 0.3, "mem": 0.3}
    cr, cq = smp.get("cpu_real"), smp.get("cpu_quota")
    if cr is not None and cq and cr / cq >= sh.get("cpu", 0.3):
        return False
    mr = smp.get("mem_anon") if smp.get("mem_anon") is not None else smp.get("mem_real")
    mem = smp.get("mem")
    ml = (mem.get("limit") if isinstance(mem, dict) else None) or smp.get("mem_limit")
    if mr is not None and ml and mr / ml >= sh.get("mem", 0.3):
        return False
    return True


def _host_lease_and_state(s: dict, cfg: dict, hosts_by_id: dict[str, dict], fleet_sts: dict[str, dict]) -> tuple[float | None, bool, str, bool, str | None]:
    """一台主机（自用 / 借用 / 组内）的 (lease_end, 是否满足第一段空闲自动续租, 占用摘要, 是否 worker 侧, 温和段阻断原因)。
    is_idle 与温和段阻断原因在同一处计算，避免两套口径漂移（#326）。"""
    sid = s["id"]
    worker_side = bool(s.get("mine") or F.borrowed(s))
    ignore_lw = bool(cfg.get("auto_renew_ignore_mine_lw") and s.get("mine"))
    if worker_side:
        e = hosts_by_id.get(sid)
        end = (e or {}).get("lease_end")
        if not end and not s.get("mine"):
            end = F.lease_end(fleet_sts.get(sid) or {}, cfg)
        live = F.worker_fresh(e)
        if not live:
            return end, False, "worker 状态不可用", True, "worker 状态不可用"
        st, work = FB.worker_probe_state(e, borrowed=F.borrowed(s))
        lw = (e or {}).get("lw") or (F.server_lw(fleet_sts.get(sid) or {}) if F.borrowed(s) else None)
        what = "、".join(w["label"] for w in work if w.get("label"))
        summary = what or F.NAMES.get(st, str(st or "状态未知"))
        if st not in ("idle", "keepalive"):
            if st == "job":
                why = f"在跑任务（{what}）" if what else "在跑任务"
            elif st == "unknown":
                why = f"有外部 GPU 进程（{what}）" if what else "有外部 GPU 进程"
            else:
                why = F.NAMES.get(st, str(st or "状态未知"))
            return end, False, summary, True, why
        if lw and lw.get("risk") and not ignore_lw:
            gb = (lw.get("user") or 0) + (lw.get("shm") or 0)
            return end, False, summary, True, f"本地盘写入 {gb:.1f} GiB"
        return end, True, summary, True, None
    fst = fleet_sts.get(sid) or {}
    end = F.lease_end(fst, cfg)
    smp = fst.get("sample") or {}
    lw = F.server_lw(fst)
    low_load = _fleet_low_load(smp, cfg)
    summary = F._brief_work(smp) if smp.get("work") else F.NAMES.get("down" if fst.get("down") else smp.get("state"), "状态未知")
    if smp and not low_load and smp.get("state") in ("idle", "keepalive"):
        summary = f"{summary}（CPU/内存高负载）"
    if fst.get("down") or fst.get("fails"):
        return end, False, summary, False, "连不上"
    if not smp:
        return end, False, summary, False, "尚未探测到状态"
    st = smp.get("state")
    if st not in ("idle", "keepalive"):
        brief = F._brief_work(smp) if smp.get("work") else ""
        if st == "job":
            why = f"在跑实验（{brief}）" if brief else "在跑实验"
        elif st == "unknown":
            why = f"有未识别 GPU 进程（{brief}）" if brief else "有未识别 GPU 进程"
        else:
            why = F.NAMES.get(st, str(st or "状态未知"))
        return end, False, summary, False, why
    if not low_load:
        return end, False, summary, False, "CPU/内存高负载"
    if lw and lw.get("risk"):
        gb = (lw.get("user") or 0) + (lw.get("shm") or 0)
        return end, False, summary, False, f"本地盘写入 {gb:.1f} GiB"
    return end, True, summary, False, None


def _active_slots(cfg: dict, hosts: list[dict] | None = None) -> tuple[list[dict], dict[str, dict], dict[str, dict]]:
    """全部受管 SCM 主机（自用 + 组内；关了机的已从清单删掉，#632；还没删成的 drop_pending 也不算，自动续租、自动拉起都不碰它）、
    按 id 索引的快照 hosts 与组内探测 state。"""
    hosts_list = hosts if hosts is not None else (snapshot().get("hosts") or [])
    hosts_by_id = {e["id"]: e for e in hosts_list if e.get("id")}
    fleet_sts = F._load_state()
    b = boot()
    return [s for s in FB.slots(cfg) if not drop_pending(b.get(s["id"]))], hosts_by_id, fleet_sts


def auto_renew_state() -> dict:
    st = load_json(F.state_file("auto_renew.json"), {})
    return {"skip": dict(st.get("skip") or {}), "tried": dict(st.get("tried") or {}), "warned": dict(st.get("warned") or {})}


def _tried_mode(ar: dict, sid: str, end: float, mode: str) -> dict | None:
    """取同一主机同一期号在指定段（gentle / force）的尝试记录；换期自动返回 None。"""
    rec = (ar.get("tried") or {}).get(sid)
    if not isinstance(rec, dict) or not _same_period(rec.get("lease_end"), end):
        return None
    sub = rec.get(mode)
    return sub if isinstance(sub, dict) else None


def _mark_auto_try(sid: str, end: int, mode: str, now: float) -> None:
    ts = round(now)
    def f(d):
        tried = d.setdefault("tried", {})
        cur = tried.get(sid)
        if not isinstance(cur, dict) or not _same_period(cur.get("lease_end"), end):
            cur = {"lease_end": end}
        cur[mode] = {"t": ts, "ok": None, "err": None}
        tried[sid] = cur
    F.edit_state("auto_renew.json", f)


def _finish_auto_try(sid: str, end: int | None, mode: str, *, ok: bool, err: str | None, t: float | None = None) -> None:
    now = round(time.time() if t is None else t)
    def f(d):
        tried = d.setdefault("tried", {})
        cur = tried.get(sid)
        if not isinstance(cur, dict) or (end and not _same_period(cur.get("lease_end"), end)):
            cur = {"lease_end": end}
        prev = cur.get(mode) if isinstance(cur.get(mode), dict) else {}
        cur[mode] = {"t": prev.get("t") or now, "done_t": now, "ok": ok, "err": err}
        tried[sid] = cur
    F.edit_state("auto_renew.json", f)


def set_skip_renew(sid: str, skip: bool, *, cfg: dict | None = None, hosts: list[dict] | None = None,
                   account: str | None = None, t: float | None = None) -> dict:
    """单台按期切换「本期不续」豁免（绑定当前 lease_end 期号，换期自动失效，#319）。"""
    if not LS.primary():
        raise P.PlatformError(f"设置本期不续没做：{LS.text()}")
    cfg = cfg if cfg is not None else F.conf()
    if not cfg:
        raise P.PlatformError("主机清单里没有 [fleet] 段")
    slots, hosts_by_id, fleet_sts = _active_slots(cfg, hosts)
    s = next((x for x in slots if x["id"] == sid), None)
    if s is None:
        raise P.PlatformError(f"找不到在用的服务器 {sid}")
    end, _, _, _, _ = _host_lease_and_state(s, cfg, hosts_by_id, fleet_sts)
    if not end:
        raise P.PlatformError(f"{s['holder']}（{sid}）当前没有租期信息，无法设置「本期不续」")
    now = round(time.time() if t is None else t)
    def f(d):
        sk = d.setdefault("skip", {})
        if skip:
            sk[sid] = {"lease_end": round(end), "by": account, "t": now}
        else:
            sk.pop(sid, None)
    F.edit_state("auto_renew.json", f)
    label = s["label"] if s.get("mine") else f"{s['holder']}（{sid}）"
    msg = f"{label} {'已设「本期不续」（' + fmt_time(end) + ' 到期这一期不自动续租）' if skip else '已取消「本期不续」，恢复参与自动续租'}"
    log_events([{"kind": "auto_renew", "host": sid, "who": account or s.get("holder"), "msg": msg}])
    return view(cfg)


def probe_session(cfg: dict | None = None, *, hosts: list[dict] | None = None, t: float | None = None, client=None) -> dict:
    """平台登录态低频探活（#319）：
    - 仅主租约节点、已有登录态且无在途平台操作时执行；
    - 每 PROBE_INTERVAL_S（5h）调一次只读 pools()；若开启自动续租且有主机将在 6h 内进入续租窗口，可提前探一次；
    - 认证失效（AuthError）立刻 drop_session 标已掉线并停探；网络超时/5xx 仅记 probe_err 等下轮，绝不重试。"""
    if not LS.primary():
        return {"action": "skip", "reason": "standby"}
    cfg = cfg if cfg is not None else F.conf()
    if not cfg:
        return {"action": "skip", "reason": "no_cfg"}
    if op().get("active"):
        return {"action": "skip", "reason": "op_active"}
    _restore()
    cli = client or SESS.get("cli")
    if cli is None:
        return {"action": "skip", "reason": "no_session"}
    now = time.time() if t is None else t
    until = P.token_exp(cli.token, SESS.get("at"))
    if until is not None and until - now <= 600:
        logout("平台登录已到期，已退出", mark_expired=True, lost_why="登录令牌已到期", t=now)
        return {"action": "expired"}
    ps = _probe_state()
    last_t = max(SESS.get("at") or 0, ps.get("probe_t") or 0)
    regular_due = (now - last_t) >= PROBE_INTERVAL_S
    pre_targets: dict[str, int] = {}
    if cfg.get("auto_renew") and (now - last_t) >= PRE_RENEW_MIN_GAP_S:
        win_s = float(cfg.get("auto_renew_h", 24)) * 3600
        slots, hosts_by_id, fleet_sts = _active_slots(cfg, hosts)
        probed = ps.get("pre_probed") or {}
        for s in slots:
            end, _, _, _, _ = _host_lease_and_state(s, cfg, hosts_by_id, fleet_sts)
            if not end or end <= now:
                continue
            if end - win_s - now <= PRE_RENEW_PROBE_S and not _same_period(probed.get(s["id"]), end):
                pre_targets[s["id"]] = round(end)
    if not regular_due and not pre_targets:
        return {"action": "skip", "reason": "not_due"}
    try:
        rows = cli.pools()
    except P.AuthError as x:
        err = str(x)
        if SESS.get("cli") is cli:                    # 并发核对：探活期间若首页已补登成新会话，不误清它
            logout(f"平台登录探活失效，已退出：{err}", mark_expired=True, lost_why=err, t=now)
        return {"action": "auth_failed", "error": err}
    except (P.PlatformError, OSError) as x:
        err = str(x)
        F.edit_state("session_probe.json", lambda d, err=err: d.update(probe_t=round(now), probe_err=err))
        return {"action": "error", "error": err}
    if isinstance(rows, list):
        FB.merge_pool_rows(rows, now)                 # 零额外平台请求：顺手把探活拿回的池余量落盘（#328）
    def upd(d):
        d.update(probe_t=round(now), probe_err=None, lost_at=None, lost_why=None)
        if pre_targets:
            d.setdefault("pre_probed", {}).update(pre_targets)
    F.edit_state("session_probe.json", upd)
    return {"action": "ok", "pre": sorted(pre_targets)}


def session_notices(cfg: dict | None = None, hosts: list[dict] | None = None, *, t: float | None = None) -> list[str]:
    """平台登录态节制提醒（#319、#748）：
    - expiring（JWT 距到期 ≤ 12h）：无须存在临期主机，按 expiring:<until> 去重推送管理员提醒；
    - expired / none：开启 auto_renew 或 auto_recover 时无须临期主机即按既有周期推送；
      未开自动运维时，仅在 expired 且存在 ≤ 24h 临期主机时推送，避免打扰不启用自动化的部署。"""
    if not LS.primary():
        return []
    cfg = cfg if cfg is not None else F.conf()
    if not cfg:
        return []
    now = time.time() if t is None else t
    sess = session(now)
    st = sess["state"]
    auto_renew = bool(cfg.get("auto_renew"))
    auto_recover = bool(cfg.get("auto_recover"))
    auto_on = auto_renew or auto_recover
    if st not in ("expired", "expiring") and not (auto_on and st == "none"):
        return []
    slots, hosts_by_id, fleet_sts = _active_slots(cfg, hosts)
    due = []
    for s in slots:
        end, _, _, _, _ = _host_lease_and_state(s, cfg, hosts_by_id, fleet_sts)
        if end and 0 < end - now <= SESSION_NOTIFY_DUE_S:
            label = s["label"] if s.get("mine") else f"{s['holder']}（{s['id']}）"
            due.append((end, f"{label} 约剩 {max(0.1, (end - now) / 3600):.1f} 小时"))
    if not due and st != "expiring" and not auto_on:
        return []
    due.sort(key=lambda x: x[0])
    ps = _probe_state()
    if st == "expiring":
        nkey = f"expiring:{round(sess['until'] or 0)}"
    elif st == "expired":
        nkey = f"expired:{round(sess['lost_at'] or 0)}"
    else:
        nkey = f"none:{int(now // (6 * 3600))}"
    prev = ps.get("notified") or {}
    if prev.get("key") == nkey and now - (prev.get("t") or 0) < 12 * 3600:
        return []
    F.edit_state("session_probe.json", lambda d: d.update(notified={"key": nkey, "t": round(now)}))
    if due:
        names = "、".join(x[1] for x in due[:4]) + (f" 等 {len(due)} 台" if len(due) > 4 else "")
        if st == "expiring":
            left_h = max(0.1, ((sess["until"] or now) - now) / 3600)
            return [f"平台登录将于 {fmt_time(sess['until'])} 过期（约剩 {left_h:.1f} 小时），临期主机：{names}；请到看板首页点「续登」"]
        return [f"平台登录已失效（未登录），临期主机：{names}；请到看板首页点「立即登录」补登"]
    auto_label = (
        "自动续租与自动拉起" if (auto_renew and auto_recover)
        else ("自动拉起" if auto_recover else ("自动续租" if auto_renew else "平台操作"))
    )
    if st == "expiring":
        left_h = max(0.1, ((sess["until"] or now) - now) / 3600)
        return [f"平台登录将过期：{fmt_time(sess['until'])} 失效（剩 {left_h:.1f} 小时），去首页点「续登」免中断{auto_label}"]
    return [f"平台登录已失效：{auto_label}已暂停，去首页点「立即登录」"]


def auto_renew_tick(cfg: dict | None = None, hosts: list[dict] | None = None, *, t: float | None = None,
                    start_fn=None, notify_fn=None) -> list[str]:
    """两段式自动续租主调度（#319，默认关闭）：
    - 仅主租约节点、开启 [fleet] auto_renew、无在途平台操作、服务未准备重启时执行；
    - 候选按剩余租期最短排序，单轮最多触发 1 台（与人工平台操作共用 op.json 串行锁）；
    - 同一主机同一 lease_end 期号最多自动触发 1 次（失败即熔断不重试）；
    - 第一段：距到期 ≤ auto_renew_h 且主机空闲（无运行任务/外部占卡/高风险写入）→ 温和自动续租（ack=[]）；
    - 第二段：覆盖组内主机（支持单台按期「本期不续」豁免），到期前 force_warn_min 发预警，force_renew_min 仍未续则强续保卡（ack=[sid]，记 auto_force_renew 审计；登录失效绝不自动登录，立刻推紧急告警）。"""
    if not LS.primary():
        return []
    cfg = cfg if cfg is not None else F.conf()
    if not cfg or not cfg.get("auto_renew"):
        return []
    if op().get("active") or DP.restarting():
        return []
    now = time.time() if t is None else t
    win_s = float(cfg.get("auto_renew_h", 24)) * 3600
    warn_s = float(cfg.get("force_warn_min", 60)) * 60
    force_s = float(cfg.get("force_renew_min", 30)) * 60
    slots, hosts_by_id, fleet_sts = _active_slots(cfg, hosts)
    ar = auto_renew_state()
    sess = session(now)
    logged_in = bool(sess["logged_in"] and sess["state"] != "expired")
    cands = []
    for s in slots:
        end, is_idle, summary, worker_side, _ = _host_lease_and_state(s, cfg, hosts_by_id, fleet_sts)
        if not end or end <= now:
            continue
        cands.append((end - now, end, s, is_idle, summary, worker_side))
    cands.sort(key=lambda x: x[0])

    out: list[str] = []

    def _alert_holder_and_admin(s: dict, msg: str, holder_msg: str | None = None) -> None:
        out.append(msg)
        accts = _holder_notify_accounts(s)
        if accts:
            hmsg = holder_msg or msg
            if notify_fn is not None:
                notify_fn([hmsg], to=accts)
            else:
                notify([hmsg], to=accts, cat="host_lease")

    for left, end, s, is_idle, summary, worker_side in cands:
        sid = s["id"]
        label = s["label"] if s.get("mine") else f"{s['holder']}（{sid}）"
        if _same_period((ar["skip"].get(sid) or {}).get("lease_end"), end):
            continue
        gentle_rec = _tried_mode(ar, sid, end, "gentle")
        force_rec = _tried_mode(ar, sid, end, "force")
        if (gentle_rec and gentle_rec.get("ok") is True) or (force_rec and force_rec.get("ok") is True):
            continue
        warned = ar["warned"].get(sid) or {}
        same_warn = _same_period(warned.get("lease_end"), end)

        # 第二段：临期强续保卡（与第一段按段独立熔断：第一段温和续租失败或中止绝不吞掉本段强续）
        if force_s > 0 and left <= force_s:
            if force_rec is not None:
                continue
            if not logged_in:
                if not (same_warn and warned.get("kind") == "auth_lost"):
                    F.edit_state("auto_renew.json", lambda d, sid=sid, end=end: d.setdefault("warned", {}).__setitem__(
                        sid, {"lease_end": round(end), "kind": "auth_lost", "t": round(now)}))
                    left_m = max(1, round(left / 60))
                    msg = f"{label} 强续受阻：剩 {left_m} 分钟到期（{fmt_time(end)}），平台登录已失效，去首页补登或手动续租"
                    holder_msg = f"{label} 强续受阻：剩 {left_m} 分钟到期（{fmt_time(end)}），平台登录已失效，联系管理员续租"
                    log_events([{"kind": "lease", "host": sid, "who": s.get("holder"), "msg": msg}])
                    _alert_holder_and_admin(s, msg, holder_msg)
                continue
            _mark_auto_try(sid, round(end), "force", now)
            audit_msg = f"{label} 开始强续：剩 {max(1, round(left / 60))} 分钟到期（{fmt_time(end)}），当前{summary}"
            log_events([{"kind": "auto_force_renew", "host": sid, "who": s.get("holder"), "msg": audit_msg}])
            try:
                (start_fn or start)("renew", cfg, None, ids=[sid], ack=[sid],
                                    auto_mode="force", auto_end=round(end), auto_summary=summary)
            except Exception as x:  # noqa: BLE001 — 失败即熔断，绝不重试
                _finish_auto_try(sid, round(end), "force", ok=False, err=str(x), t=now)
                err_msg = f"{label} 强续启动失败：{x}（本期不再重试）"
                log_events([{"kind": "auto_force_renew", "host": sid, "who": s.get("holder"), "msg": err_msg}])
                _alert_holder_and_admin(s, err_msg)
                break
            _alert_holder_and_admin(s, audit_msg)
            break

        # 第二段前哨：到期前 force_warn_min 分钟预警（发完预警后不阻断落入第一段温和空闲续租，#326）
        if warn_s > 0 and left <= warn_s:
            if not (same_warn and warned.get("kind") in ("force_warn", "auth_lost")):
                F.edit_state("auto_renew.json", lambda d, sid=sid, end=end: d.setdefault("warned", {}).__setitem__(
                    sid, {"lease_end": round(end), "kind": "force_warn", "t": round(now)}))
                left_m = max(1, round(left / 60))
                fm = int(cfg.get("force_renew_min", 30))
                msg = f"{label} 即将强续：剩 {left_m} 分钟到期（{fmt_time(end)}，{summary}），到期前 {fm} 分钟自动强续；不续去看板标「本期不续」"
                holder_msg = f"{label} 即将强续：剩 {left_m} 分钟到期（{fmt_time(end)}，{summary}），到期前 {fm} 分钟自动强续；不续联系管理员"
                log_events([{"kind": "lease", "host": sid, "who": s.get("holder"), "msg": msg}])
                _alert_holder_and_admin(s, msg, holder_msg)

        # 第一段：温和空闲自动续租（同期本段最多 1 次，失败即熔断本段不重试）
        if win_s > 0 and left <= win_s and is_idle:
            if gentle_rec is not None or not logged_in:
                continue
            _mark_auto_try(sid, round(end), "gentle", now)
            msg = f"空闲自动续租：{label} 剩 {left / 3600:.1f} 小时到期（{fmt_time(end)}），当前空闲（{summary}）"
            log_events([{"kind": "auto_renew", "host": sid, "who": s.get("holder"), "msg": msg}])
            ignore_lw = bool(cfg.get("auto_renew_ignore_mine_lw") and s.get("mine"))
            try:
                (start_fn or start)("renew", cfg, None, ids=[sid], ack=[],
                                    auto_mode="gentle", auto_end=round(end), auto_summary=summary,
                                    ignore_lw=ignore_lw)
            except Exception as x:  # noqa: BLE001 — 失败即熔断，绝不重试
                _finish_auto_try(sid, round(end), "gentle", ok=False, err=str(x), t=now)
                out.append(f"{label} 自动续租失败：{x}（本期不再重试）")
            break
    return out


# ---------- 平台异常停机自动核对并重新开机保卡（#321） ----------
def auto_recover_state() -> dict:
    st = load_json(F.state_file("auto_recover.json"), {})
    return {"skip": dict(st.get("skip") or {}), "tried": dict(st.get("tried") or {}),
            "cooldown": dict(st.get("cooldown") or {}), "warned": dict(st.get("warned") or {})}


def _same_down(rec: dict | None, since: float | None) -> bool:
    return bool(isinstance(rec, dict) and rec.get("since") and since and abs(float(rec["since"]) - float(since)) < RECOVER_DOWN_TOL_S)


def _mark_recover_try(sid: str, since: int, now: float) -> None:
    ts = round(now)
    F.edit_state("auto_recover.json", lambda d: d.setdefault("tried", {}).__setitem__(
        sid, {"since": since, "t": ts, "ok": None, "err": None}))


def _finish_recover_try(sid: str, since: int | None, *, ok: bool, err: str | None, t: float | None = None) -> None:
    now = round(time.time() if t is None else t)
    def f(d):
        tried = d.setdefault("tried", {})
        prev = tried.get(sid) if isinstance(tried.get(sid), dict) else {}
        tried[sid] = {"since": since if since is not None else prev.get("since"),
                      "t": prev.get("t") or now, "done_t": now, "ok": ok, "err": err}
    F.edit_state("auto_recover.json", f)


def _clear_recover_host(sid: str) -> None:
    """主机重新上线后清除本次掉线事件的熔断、告警与冷却记录，使下一次新掉线可重新触发。"""
    def f(d):
        changed = False
        tr = (d.get("tried") or {}).get(sid)
        if isinstance(tr, dict) and tr.get("ok") is not None:
            d["tried"].pop(sid, None)
            changed = True
        for k in ("warned", "cooldown"):
            if sid in (d.get(k) or {}):
                d[k].pop(sid, None)
                changed = True
        return changed
    F.edit_state("auto_recover.json", f)


def set_skip_recover(sid: str, skip: bool, *, cfg: dict | None = None, hosts: list[dict] | None = None,
                     account: str | None = None, t: float | None = None) -> dict:
    """单台切换「不自动拉起」豁免（持久化在 auto_recover.json，直到人工恢复，#321）。"""
    if not LS.primary():
        raise P.PlatformError(f"设置不自动拉起没做：{LS.text()}")
    cfg = cfg if cfg is not None else F.conf()
    if not cfg:
        raise P.PlatformError("主机清单里没有 [fleet] 段")
    slots, _, _ = _active_slots(cfg, hosts)
    s = next((x for x in slots if x["id"] == sid), None)
    if s is None:
        raise P.PlatformError(f"找不到在用的服务器 {sid}")
    now = round(time.time() if t is None else t)
    def f(d):
        sk = d.setdefault("skip", {})
        if skip:
            sk[sid] = {"by": account, "t": now}
        else:
            sk.pop(sid, None)
    F.edit_state("auto_recover.json", f)
    label = s["label"] if s.get("mine") else f"{s['holder']}（{sid}）"
    msg = f"{label} {'已设「不自动拉起」（异常停机时不再自动重新开机）' if skip else '已取消「不自动拉起」，恢复参与异常停机自动拉起'}"
    log_events([{"kind": "auto_recover", "host": sid, "who": account or s.get("holder"), "msg": msg}])
    return view(cfg)


def _host_down_info(s: dict, hosts_by_id: dict[str, dict], fleet_sts: dict[str, dict]) -> tuple[bool, int, float | None]:
    """返回一台受管主机的 (是否在线, 连续失败次数 fails, 本次掉线首次失败时刻 since)。复用 health.link_step 写入的状态。"""
    sid = s["id"]
    worker_side = bool(s.get("mine") or F.borrowed(s))
    e = hosts_by_id.get(sid) if worker_side else None
    if e and isinstance(e.get("health"), dict):
        hl = e["health"]
        st = hl.get("state")
        if st in ("lan", "renew"):
            return False, 0, None
        if st == "ok":
            return True, 0, None
        return False, int(hl.get("fails") or 0), hl.get("since")
    if s.get("mine"):
        return False, 0, None
    fst = fleet_sts.get(sid) or {}
    fails = int(fst.get("fails") or 0)
    if fails == 0 and not fst.get("down") and (fst.get("sample") or fst.get("last")):
        return True, 0, None
    return False, fails, fst.get("since")


def auto_recover_tick(cfg: dict | None = None, hosts: list[dict] | None = None, *, t: float | None = None,
                      start_fn=None, notify_fn=None) -> list[str]:
    """平台异常停机自动核对并重新开机保卡（#321，默认关闭）：
    - 仅主租约节点、开启 [fleet] auto_recover、无在途平台操作、服务未准备重启时执行；
    - 仅对登记着的（关了机的已删掉登记）、未设单台「不自动拉起」豁免且 boot.json 存有有效克隆配置的主机生效；
    - 触发条件：SSH 连续失联满门槛（fails >= 2 且持续 >= auto_recover_min 分钟，排除单次瞬断）；
    - 登录态失效绝不尝试登录/不填验证码，按掉线事件去重推紧急告警附补登指引；
    - 登录态有效时只读查 1 次平台作业列表：仍在运行/排队中则加 30 分钟冷却不动平台；确认已停机则走唯一 submit_job 流程拉起；
    - 同一次掉线事件最多自动尝试开机 1 次，失败即熔断转人工绝不重试，主机恢复在线后自动解锁下一轮。"""
    if not LS.primary():
        return []
    cfg = cfg if cfg is not None else F.conf()
    if not cfg or not cfg.get("auto_recover"):
        return []
    if op().get("active") or DP.restarting():
        return []
    now = time.time() if t is None else t
    down_s = float(cfg.get("auto_recover_min", 3)) * 60
    cool_s = float(cfg.get("auto_recover_cool_min", 30)) * 60
    slots, hosts_by_id, fleet_sts = _active_slots(cfg, hosts)
    ar = auto_recover_state()
    boots = boot()
    sess = session(now)
    logged_in = bool(sess["logged_in"] and sess["state"] != "expired")
    cli = SESS.get("cli") if logged_in else None
    out: list[str] = []

    def _alert_holder_and_admin(s: dict, msg: str, holder_msg: str | None = None) -> None:
        out.append(msg)
        accts = _holder_notify_accounts(s)
        if accts:
            hmsg = holder_msg or msg
            if notify_fn is not None:
                notify_fn([hmsg], to=accts)
            else:
                notify([hmsg], to=accts, cat="host_lease")

    def _warn_auth_lost(s: dict, since: float, why: str | None = None) -> None:
        sid = s["id"]
        label = s["label"] if s.get("mine") else f"{s['holder']}（{sid}）"
        prev = ar["warned"].get(sid)
        if _same_down(prev, since) and (prev or {}).get("kind") == "auth_lost":
            return
        F.edit_state("auto_recover.json", lambda d, sid=sid, since=round(since): d.setdefault("warned", {}).__setitem__(
            sid, {"since": since, "kind": "auth_lost", "t": round(now)}))
        ar["warned"][sid] = {"since": round(since), "kind": "auth_lost", "t": round(now)}
        tail = f"（{why}）" if why else ""
        msg = f"{label} 失联待查：平台登录已失效无法自动拉起{tail}，去首页补登并检查"
        holder_msg = f"{label} 失联待查：平台登录已失效无法自动拉起{tail}，联系管理员处理"
        log_events([{"kind": "auto_recover", "host": sid, "who": s.get("holder"), "msg": msg}])
        _alert_holder_and_admin(s, msg, holder_msg)

    cands = []
    for s in slots:
        sid = s["id"]
        online, fails, since = _host_down_info(s, hosts_by_id, fleet_sts)
        if online:
            if sid in ar["tried"] or sid in ar["warned"] or sid in ar["cooldown"]:
                _clear_recover_host(sid)
            continue
        if fails < 2 or not since or (now - since) < down_s:
            continue
        if sid in ar["skip"]:
            continue
        cd = ar["cooldown"].get(sid)
        if isinstance(cd, dict) and now < float(cd.get("until") or 0):
            continue
        if _same_down(ar["tried"].get(sid), since):
            continue
        c = (boots.get(sid) or {}).get("clone")
        if not c or c.get("taskName") != s["job"] or not P.clone_port_ok(c, s["port"]):
            continue
        cands.append((since, s))
    cands.sort(key=lambda x: x[0])

    for since, s in cands:
        sid = s["id"]
        label = s["label"] if s.get("mine") else f"{s['holder']}（{sid}）"
        if not logged_in or cli is None:
            _warn_auth_lost(s, since)
            continue
        try:
            js = cli.jobs(s["job"])
        except P.AuthError as x:
            err = str(x)
            if SESS.get("cli") is cli:
                logout(f"自动拉起核对时平台登录失效，已退出：{err}", mark_expired=True, lost_why=err, t=now)
            _warn_auth_lost(s, since, err)
            break
        except (P.PlatformError, OSError) as x:
            err = str(x)
            F.edit_state("auto_recover.json", lambda d, sid=sid, err=err: d.setdefault("cooldown", {}).__setitem__(
                sid, {"until": round(now + RECOVER_ERR_COOL_S), "t": round(now), "reason": f"平台查询失败：{err}"}))
            log(f"自动拉起核对 {sid} 平台查询失败：{err}")
            break
        same = [j for j in js if j.get("taskName") == s["job"] and j.get("poolName") == s["pool"]]
        if any(_job_active(j) for j in same):
            F.edit_state("auto_recover.json", lambda d, sid=sid: d.setdefault("cooldown", {}).__setitem__(
                sid, {"until": round(now + cool_s), "t": round(now), "reason": "平台作业仍在运行/排队中"}))
            log_events([{"kind": "auto_recover", "host": sid, "who": s.get("holder"),
                         "msg": f"{label} 连续失联但平台核对作业仍在运行/排队中，判定为 SSH 抖动或限流，加 {int(cfg.get('auto_recover_cool_min', 30))} 分钟冷却不动平台"}])
            break
        _mark_recover_try(sid, round(since), now)
        audit_msg = f"{label} 自动拉起中：平台作业已停，正按克隆配置重开"
        log_events([{"kind": "auto_recover", "host": sid, "who": s.get("holder"), "msg": audit_msg}])
        try:
            (start_fn or start)("recover", cfg, None, ids=[sid], down_since=round(since))
        except Exception as x:  # noqa: BLE001 — 失败即熔断，绝不重试
            _finish_recover_try(sid, round(since), ok=False, err=str(x), t=now)
            err_msg = f"{label} 自动拉起失败：{x}（本次不再重试，需人工处理）"
            holder_err = f"{label} 自动拉起失败：{x}（本次不再重试，联系管理员处理）"
            log_events([{"kind": "auto_recover", "host": sid, "who": s.get("holder"), "msg": err_msg}])
            _alert_holder_and_admin(s, err_msg, holder_err)
            break
        _alert_holder_and_admin(s, audit_msg)
        break
    return out


def auto_tick(snap: dict | None = None, *, cfg: dict | None = None, t: float | None = None) -> list[str]:
    """主看板每轮全局采集后统一调一次：低频探活 → 临期登录态节制推送 → 两段式自动续租 → 异常停机自动拉起。"""
    if not LS.primary():
        return []
    if snap and not (snap.get("lan") or {}).get("ok", True):
        return []
    try:
        cfg = cfg if cfg is not None else F.conf()
    except C.ConfigError:
        return []
    if not cfg:
        return []
    now = time.time() if t is None else t
    hosts = (snap or {}).get("hosts")
    out: list[str] = []
    try:
        probe_session(cfg, hosts=hosts, t=now)
    except Exception as x:  # noqa: BLE001
        log(f"平台登录态探活出错：{x}")
    try:
        out += session_notices(cfg, hosts=hosts, t=now)
    except Exception as x:  # noqa: BLE001
        log(f"平台登录态提醒出错：{x}")
    try:
        out += auto_renew_tick(cfg, hosts=hosts, t=now)
    except Exception as x:  # noqa: BLE001
        log(f"自动续租调度出错：{x}")
    try:
        out += auto_recover_tick(cfg, hosts=hosts, t=now)
    except Exception as x:  # noqa: BLE001
        log(f"异常停机自动拉起调度出错：{x}")
    return out


def _auto_renew_blocked(cfg: dict | None, ar: dict, sess: dict, now: float,
                        *, hosts: list[dict] | None = None, cur_op: dict | None = None) -> dict[str, str]:
    """按主机汇总进入 auto_renew_h 温和窗口但暂未触发自动续租的阻断原因（唯一实现，#326）。
    仅对开启 auto_renew、未设「本期不续」、本期未完成续租、当前未在做平台操作且已进入温和窗口的在用主机计算；
    优先级：平台未登录/已失效 > 温和段已熔断 > 现场状态阻断（复用 _host_lease_and_state）。"""
    if not cfg or not cfg.get("auto_renew"):
        return {}
    win_s = float(cfg.get("auto_renew_h", 24)) * 3600
    if win_s <= 0:
        return {}
    logged_in = bool(sess.get("logged_in") and sess.get("state") != "expired")
    busy_ids = set(cur_op.get("ids") or []) if cur_op and cur_op.get("active") else set()
    slots, hosts_by_id, fleet_sts = _active_slots(cfg, hosts)
    out: dict[str, str] = {}
    for s in slots:
        sid = s["id"]
        if sid in busy_ids:
            continue
        end, is_idle, _, _, why = _host_lease_and_state(s, cfg, hosts_by_id, fleet_sts)
        if not end or end <= now or (end - now) > win_s:
            continue
        if _same_period((ar["skip"].get(sid) or {}).get("lease_end"), end):
            continue
        gentle_rec = _tried_mode(ar, sid, end, "gentle")
        force_rec = _tried_mode(ar, sid, end, "force")
        if (gentle_rec and gentle_rec.get("ok") is True) or (force_rec and force_rec.get("ok") is True):
            continue
        if (gentle_rec and gentle_rec.get("ok") is None) or (force_rec and force_rec.get("ok") is None):
            continue
        if not logged_in:
            out[sid] = "平台未登录" if sess.get("state") == "none" else "平台登录已失效"
        elif gentle_rec is not None:
            err = str(gentle_rec.get("err") or "").strip()
            out[sid] = f"温和段已熔断（{err}）" if err else "温和段已熔断"
        elif not is_idle:
            out[sid] = why or "主机未空闲"
    return out


# ---------- 给页面与命令行 ----------
def _pools_data(cfg: dict | None, info: dict | None = None) -> dict:
    """资源池展示结构唯一组装实现（view、pools_view、refresh_pools 共用，#328）。
    合并配置/开机参数里已知的池与 pools.json 中的全部平台资源池，并用 known 标出本组认得的池。"""
    info = FB.pools_info() if info is None else info
    raw_pools = info.get("pools") or {}
    known_list = FB.pool_names(cfg) if cfg else []
    known_set = set(known_list)
    names = list(dict.fromkeys(known_list + list(raw_pools.keys())))
    pools = {}
    for name in names:
        p = raw_pools.get(name) or {}
        _, base, rsid = FB.ref(name)
        pools[name] = {"id": p.get("id") or ((base or {}).get("poolId")),
                       "known": name in known_set,
                       "private": FB.is_private(cfg, name) if cfg else False,
                       "ref": rsid, "spec": FB.summary(base)["spec"] if base else None,
                       "hosts": p.get("hosts") or [], "specs": p.get("specs") or [],
                       "nodes": FB.pool_nodes(cfg, name) if cfg else []}
    return pools


def pools_view(cfg: dict | None = None, *, t: float | None = None) -> dict:
    """只读返回缓存的平台资源池余量、更新时间与平台会话状态（#328）。"""
    now = time.time() if t is None else t
    if cfg is None:
        try:
            cfg = F.conf()
        except C.ConfigError:
            cfg = None
    info = FB.pools_info()
    return {"t": info.get("t"), "pools": _pools_data(cfg, info), "session": session(now)}


def refresh_pools(cfg: dict | None = None, *, t: float | None = None, client=None, human=None) -> dict:
    """复用主看板现有热登录态只读刷新各资源池可用余量（#328）：
    - 仅主租约节点（LS.need()）；
    - 在途平台操作期间不并发碰平台，返回上次缓存；
    - 非阻塞互斥锁防止并发请求穿透冷却；
    - 冷却节流 POOL_REFRESH_COOL_S 秒；
    - 无会话或令牌距过期 ≤ 600s 绝不自动登录、绝不碰平台；
    - 遇 AuthError 并发核对后立即 logout(..., mark_expired=True) 绝不重试；网络/平台错返回错误与缓存绝不重试。"""
    LS.need("刷新资源池余量")
    now = time.time() if t is None else t
    if cfg is None:
        try:
            cfg = F.conf()
        except C.ConfigError:
            cfg = None
    info = FB.pools_info()

    def _ret(cached: bool, stale: bool, note: str | None, cur: dict, error: str | None = None) -> dict:
        out = {"t": cur.get("t"), "cached": cached, "stale": stale, "note": note,
               "pools": _pools_data(cfg, cur), "session": session(now)}
        if error is not None:
            out["error"] = error
        return out

    if op().get("active"):
        return _ret(True, False, "平台操作进行中，返回上次缓存", info)
    if not _POOL_REFRESH_LOCK.acquire(blocking=False):
        return _ret(True, False, "正在刷新资源池余量，返回上次缓存", info)
    try:
        info = FB.pools_info()
        last_t = info.get("t")
        if last_t is not None and (now - float(last_t)) < POOL_REFRESH_COOL_S:
            return _ret(True, False, f"距上次刷新不足 {POOL_REFRESH_COOL_S} 秒，返回上次缓存", info)
        _restore()
        cli = client or SESS.get("cli")
        if cli is None:
            return _ret(True, True, "平台未登录，请先在首页补登后再刷新", info)
        at = SESS.get("at") if cli is SESS.get("cli") else None
        until = P.token_exp(getattr(cli, "token", None), at)
        if until is not None and until - now <= 600:
            return _ret(True, True, "平台登录即将过期或已失效，请先在首页补登后再刷新", info)
        pace_fn = human if human is not None else (lambda: time.sleep(0.5))
        try:
            rows = cli.pools()
            row_ids = {r.get("poolName"): r.get("poolId") for r in rows or []
                       if isinstance(r, dict) and r.get("poolName") and r.get("poolId") not in (None, "")}
            extra_specs: dict[str, list[dict]] = {}
            extra_ids: dict[str, object] = {}
            for name in FB.pool_names(cfg) if cfg else []:
                pid = row_ids.get(name) or ((FB.ref(name)[1] or {}).get("poolId"))
                if pid and not FB.specs_from_pools(rows, pid):
                    extra_ids[name] = pid
                    pace_fn()
                    raw = cli.specs(pid)
                    if FB._has_spec_id(raw) or raw == []:
                        extra_specs[name] = raw
        except P.AuthError as x:
            err = str(x)
            if SESS.get("cli") is cli:
                logout(f"刷新资源池余量时平台登录失效，已退出：{err}", mark_expired=True, lost_why=err, t=now)
            return _ret(True, True, f"平台登录已失效：{err}", info, error=err)
        except (P.PlatformError, OSError) as x:
            err = str(x)
            return _ret(True, False, f"查询平台余量失败：{err}", info, error=err)
        info = FB.merge_pool_rows(rows, now, extra_specs=extra_specs or None, extra_ids=extra_ids or None)
        _mark_session_ok(now)
        return _ret(False, False, None, info)
    finally:
        _POOL_REFRESH_LOCK.release()


def view(cfg: dict | None = None, *, hosts: list[dict] | None = None, t: float | None = None) -> dict:
    """组内服务器页要的：开机参数（克隆配置只给摘要）、上次核对的结果、当前操作的进度、会话状态，
    以及开机向导要的人、池（模板作业、上次读回的规格与节点）与自动续租、自动拉起摘要。"""
    now = time.time() if t is None else t
    b = {}
    for sid, e in boot().items():
        c = e.get("clone") or {}
        role = (c.get("cloneTaskRoleVOList") or [{}])[0]
        b[sid] = {**{k: v for k, v in e.items() if k != "clone"}, "has_clone": bool(c), "spec": role.get("specificationId"),
                  "run_cmd": role.get("runCmd"), "volumes": [f"{v.get('storagePath')} → {v.get('mountPath')}（{v.get('perm')}）"
                                                             for v in c.get("cloneStorageVolumeVOList") or []]}
    try:
        cfg = cfg if cfg is not None else F.conf()
    except C.ConfigError:
        cfg = None
    info = FB.pools_info()
    pools = _pools_data(cfg, info)
    ar = auto_renew_state()
    sess = session(now)
    cur_op = op() or None
    blocked = _auto_renew_blocked(cfg, ar, sess, now, hosts=hosts, cur_op=cur_op)
    auto_renew = {"enabled": bool((cfg or {}).get("auto_renew")), "window_h": (cfg or {}).get("auto_renew_h", 24),
                  "force_warn_min": (cfg or {}).get("force_warn_min", 60), "force_renew_min": (cfg or {}).get("force_renew_min", 30),
                  "ignore_mine_lw": bool((cfg or {}).get("auto_renew_ignore_mine_lw")),
                  "skip": ar["skip"], "tried": ar["tried"], "blocked": blocked}
    rec = auto_recover_state()
    auto_recover = {"enabled": bool((cfg or {}).get("auto_recover")), "down_min": (cfg or {}).get("auto_recover_min", 3),
                    "cool_min": (cfg or {}).get("auto_recover_cool_min", 30),
                    "skip": rec["skip"], "tried": rec["tried"], "cooldown": rec["cooldown"]}
    return {"t": round(now, 1), "boot": b, "platform": platform_state() or None, "op": cur_op, "session": sess, "names": OP_NAMES,
            "guard": F.guard_conf(cfg), "auto_renew": auto_renew, "auto_recover": auto_recover,
            "people": FB.people(cfg) if cfg else {}, "defaults": FB.defaults(), "pools": pools, "pools_t": info.get("t"), "volumes": info.get("volumes"),
            "port_range": list((cfg or {}).get("port_range") or FB.PORT_RANGE)}


def show_boot(sid: str | None = None) -> int:
    b = boot()
    if not b:
        print("[labmon] 还没有开机参数：在看板组内服务器页点「与平台核对」，或 labmon fleet import <id> <Json 文件>")
        return 1
    for k, e in sorted(b.items()):
        if sid and k != sid:
            continue
        c = e.get("clone") or {}
        role = (c.get("cloneTaskRoleVOList") or [{}])[0]
        print(f"{e.get('holder', '?'):<5} {k:<12} {e.get('pool', '—')}  镜像 {e.get('image', '—')}  端口 {e.get('ports', {})}"
              f"  {e.get('cpu', '—')} 核 / {e.get('memory', '—')} GB / {e.get('disk', '—')} GB / {e.get('gpu', '—')} 卡"
              f"  作业 {fmt_time(parse_time(e['created'])) if e.get('created') else '—'} 创建  来源 {e.get('src')} {fmt_time(e.get('t', 0))}")
        if sid:
            print(json.dumps({k2: v for k2, v in e.items() if k2 != "clone"}, ensure_ascii=False, indent=2))
            if c:
                print("克隆配置（开机时提交用）：")
                print(json.dumps(c, ensure_ascii=False, indent=2))
        elif role.get("runCmd"):
            print(f"      启动命令 {role['runCmd']}")
    return 0

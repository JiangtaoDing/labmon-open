"""记录：看板与组内服务器的事件、平台操作、配置改动，以及各主机 worker 的事件（hostlog），
统一存在内置 SQLite WAL（labmon/store.py 的 events 表保留一年、hostlog 表保留 30 天；旧 JSONL 首次访问自动一次性无损导入）。
写入经 log_events，按条件读经 records；页面经 /records.json 取。
页面上的改动另经 tell 记一行给实验会话（tell.jsonl，保留 7 天），told 每轮并进全局快照的 wake（#121）。
"""
from __future__ import annotations

from collections import Counter
import json
import math
import re
import threading
import time
import uuid

from . import store as DB
from .state import (
    append_row,
    cached_rows as _cached_rows,
    state_dir,
)


def _copy_event(e: dict) -> dict:
    """浅拷贝事件字典（同时拷贝嵌套的 triage 字典与 hosts 列表），防止调用方原地修改。"""
    out = dict(e)
    if isinstance(out.get("triage"), dict):
        out["triage"] = dict(out["triage"])
    if isinstance(out.get("hosts"), list):
        out["hosts"] = list(out["hosts"])
    return out


EVENT_KEEP_S = 365 * 86400
NOTIFY_KEEP_S = 30 * 86400                                                # 推送审计记录保留 30 天（#812）
NOTIFY_KINDS = ("notify", "session_notify")
NOTIFY_RESULTS = frozenset({"sent", "suppressed", "failed"})
# 记录里每种事件的中文名、色调与分类（页面上的标签与筛选都按这张表）
EVENT_CATS = [("link", "连接"), ("op", "平台操作"), ("config", "配置改动"), ("lease", "租期"), ("borrow", "借用"), ("keepalive", "保活"), ("disk", "共享盘"),
              ("queue", "队列"), ("sched", "调度"), ("notify", "推送"), ("board", "看板"), ("report", "问题报告")]
EVENT_KINDS = {
    "report": ("问题报告", "mute", "report"),
    "host_down": ("掉线", "bad", "link"), "host_up": ("恢复", "ok", "link"), "container_new": ("新容器", "warn", "link"),
    "ephemeral_closed": ("已关机", "mute", "link"),
    "fleet_down": ("掉线", "bad", "link"), "fleet_up": ("恢复", "ok", "link"), "fleet_unknown": ("未识别", "warn", "link"),
    "missing": ("缺文件", "bad", "link"), "lan": ("内网", "mute", "link"),
    "op_start": ("开始", "mute", "op"), "op_done": ("完成", "ok", "op"), "op_fail": ("停下", "bad", "op"), "login": ("登录", "mute", "op"),
    "renew": ("续租", "warn", "op"), "fleet_renew": ("续租", "ok", "op"), "fleet_off": ("关机", "warn", "op"), "fleet_boot": ("开机", "ok", "op"),
    "auto_renew": ("自动续租", "ok", "op"), "auto_force_renew": ("临期强续", "warn", "op"),
    "auto_recover": ("自动拉起", "warn", "op"),
    "boot": ("开机参数", "mute", "op"),
    "config": ("改配置", "warn", "config"), "project": ("项目", "warn", "config"), "lease": ("租期", "warn", "lease"), "disk": ("共享盘", "bad", "disk"),
    "disk_gate": ("磁盘闸门", "bad", "disk"),                            # 独立主机本地盘低水位/软配额闸门开关（#114）
    "account": ("账号", "warn", "config"),                               # 看板账号的改动与锁定（users.py，#160）
    "io_suspect": ("读写拥塞嫌疑", "warn", "disk"),                       # worker 记的：任务比同类慢很多、共享盘又慢（只记录、不告警）
    "borrow": ("借用", "warn", "borrow"), "borrow_due": ("约定时间", "warn", "borrow"), "borrow_back": ("对方在用", "warn", "borrow"),
    "borrow_return": ("归还", "ok", "borrow"), "borrow_hit": ("挤到对方", "bad", "borrow"), "guest": ("对方超出预留", "warn", "borrow"),
    "owner_oom": ("挤到对方", "bad", "borrow"),
    "pool": ("算力池", "mute", "sched"),             # 共有型算力池事件（新建、修改池等，归入 sched 供池成员按项目查看，#212、#671）
    "guard_restart": ("重开保活", "ok", "keepalive"), "guard_delay": ("延后保活", "mute", "keepalive"),
    "guard_start": ("开保活", "ok", "keepalive"), "guard_adopt": ("登记保活", "ok", "keepalive"), "guard_yield": ("让出", "mute", "keepalive"), "guard_fail": ("没开成", "bad", "keepalive"),
    "ka_fight": ("保活被拉起", "warn", "keepalive"), "watchdog": ("看门狗", "warn", "keepalive"),
    "ka_stuck": ("保活停不下", "bad", "keepalive"),                       # worker 要卡时停保活一直没停成（#102）
    "start": ("开始", "mute", "queue"), "grant": ("放行", "mute", "queue"), "done": ("完成", "ok", "queue"), "end": ("结束", "mute", "queue"),
    "failed": ("失败", "bad", "queue"), "interrupt": ("中断", "warn", "queue"), "stop": ("暂停", "warn", "queue"), "gate": ("闸门", "bad", "queue"),
    "failcnt": ("撞上限", "bad", "queue"), "void": ("作废", "bad", "queue"), "squeeze": ("被挤掉", "warn", "queue"), "gang": ("成组", "warn", "queue"), "override": ("指令", "warn", "queue"), "worker": ("worker", "mute", "queue"),
    "relaunch": ("拉起", "warn", "queue"), "worker_slow": ("worker 慢", "warn", "queue"), "wait": ("等待", "mute", "queue"), "dep": ("依赖", "bad", "queue"), "qend": ("队列结束", "mute", "queue"),
    "queue_edit": ("改队列", "mute", "queue"),                             # 受控队列 API 增删挪行审计（queuectl.py，#304）
    "kill": ("人工终止", "warn", "queue"),                                 # 受控终止运行中任务（queuectl.py / worker，#340）
    "collect": ("采集", "bad", "board"), "hostcheck": ("看板服务", "warn", "board"),     # hostcheck：看板服务所在机的体检提醒（#166）
    "maint": ("计划维护", "mute", "board"),                               # labmon server maint 开关（maint.py，#165）
    "server": ("看板主备", "warn", "board"),                              # 服务租约：这台成为主、转为备用、改本机标记（lease.py，#163）
    "notify": ("系统推送", "mute", "notify"),                             # 系统与测试推送审计（sent/suppressed/failed，30 天保留，#812）
    "session_notify": ("会话推送", "mute", "notify"),                     # 实验会话主动推送审计（含发出、策略拦截、429 限流与失败，30 天保留，#370/#812）
    "report_triage": ("报告处置", "mute", "board"),                        # 管理员标定问题报告处置回执的审计（#379）
}


# 无项目归属、对这台主机的普通用户可见，但 detail 是 worker 原始输出的记录（拉起时 worker ls 列着各项目的清单路径与任务名、worker.log 末尾）：
# 普通用户只看正文、不给 detail（users.event_view，/records.json、项目页 events.json、labmon records 共用）；搜索也不搜它的 detail（免得按词试出内容），#599 审查
RAW_DETAIL_KINDS = frozenset({"relaunch"})


def log_events(evs: list[dict], t: float | None = None, *,
               kind_keep_s: tuple[tuple[tuple[str, ...], float], ...] | None = None) -> None:
    """记一条或几条记录（自用主机、组内服务器、平台操作、配置改动都记入 SQLite events 表，保留一年）。
    每条 {"kind", "msg"}，可带 "host"（主机或服务器 id）、"hosts"（一次动了几台）、"who"（与哪个人有关）、"detail"（细节，页面上写在正文下面）；
    kind 见 EVENT_KINDS。msg 是给人看的一句话，细节（改了哪几行等）放 detail。"""
    if not evs:
        return
    t = time.time() if t is None else t
    rows = [{"t": round(t), **{k: v for k, v in ev.items() if v not in (None, [], "")}} for ev in evs]
    DB.append_events(rows, keep_s=EVENT_KEEP_S, t=t, kind_keep_s=kind_keep_s)


REPORT_DAY = 30       # 普通账号 24 小时内最多交几份问题报告（#18）：长度另有上限（serve._report_text），连同保留一年，一个人撑不大 events 表
REPORT_KINDS = ("bug", "friction", "idea")
# 问题报告处置回执的状态（#379、#657，唯一定义）：键、页面文字、徽标色调，按生命周期排（页面下拉同序；common.js 的 REPORT_TRIAGE_META 由
# collect._read_pkg_js 从这里注入）。没有回执的报告算「待处理」（REPORT_PENDING_LABEL）。主线：已采纳（带公开单号）→ 已修复 → 已部署 → 已完成；
# 中途结束为重复、超出范围、暂不做、待补充。fixed、deployed 平时由 advance_reports 自动推进，管理员也能手工更正；closed 只由管理员标。
REPORT_TRIAGE = (
    ("accepted", "已采纳", "ok"),
    ("fixed", "已修复", "ok"),
    ("deployed", "已部署", "ok"),
    ("closed", "已完成", "mute"),
    ("duplicate", "重复", "mute"),
    ("out_of_scope", "超出范围", "mute"),
    ("wontfix", "暂不做", "mute"),
    ("need_info", "待补充", "warn"),
)
REPORT_PENDING_LABEL = "待处理"
REPORT_TRIAGE_STATUSES = tuple(k for k, _, _ in REPORT_TRIAGE)
REPORT_TRIAGE_LABELS = {k: lab for k, lab, _ in REPORT_TRIAGE}
REPORT_FIXED_FROM = ("accepted", "duplicate")   # 关联单号关闭后推进为已修复的来源状态（带单号的重复报告跟着原单走）
REPORT_STALE_S = 2 * 86400                      # 无回执超过这么久算积压（部署结论里报给总控）
REPORT_BATCH = 200                              # 一次最多标几份（labmon report triage 一次给多个编号）
_REPORT_LOCK = threading.Lock()


class ReportQuota(Exception):
    """这个账号 24 小时内交的问题报告已满 REPORT_DAY 份：接口回 429。"""


def report(name: str, title: str, evidence: str, project: str | None, host: str | None,
           occurred: float | None, *, capped: bool = False, report_kind: str | None = None) -> str:
    """由看板登记问题报告。记录时间由看板确定，现象与证据按文本保存。capped（普通账号）：24 小时内已交满 REPORT_DAY 份的抛 ReportQuota，
    数与写在同一把锁里（报告只由看板服务这一个进程写）。report_kind 可选（bug/friction/idea），缺省为空以兼容旧客户端与历史记录。"""
    if report_kind is not None and report_kind != "" and report_kind not in REPORT_KINDS:
        raise ValueError(f"问题分类只能是 {'、'.join(REPORT_KINDS)}")
    rk = report_kind or None
    with _REPORT_LOCK:
        t = time.time()
        if capped:
            mine = [e["t"] for e in records(cat="report", since=t - 86400) if e.get("kind") == "report" and e.get("reporter") == name]
            if len(mine) >= REPORT_DAY:
                raise ReportQuota(f"{name} 24 小时内已交了 {len(mine)} 份问题报告（上限 {REPORT_DAY} 份）："
                                  f"约 {max(1, round((min(mine) + 86400 - t) / 3600))} 小时后再交，急的直接找管理员")
        rid = "R-" + uuid.uuid4().hex
        log_events([{"kind": "report", "report_id": rid, "reporter": name, "report_kind": rk,
                     "project": project, "host": host, "occurred": occurred,
                     "msg": f"{rid} · {name}：{title}", "detail": evidence}], t)
    return rid


def _triage_event(rid: str, reporter, status: str, by: str, note: str | None, issue: int | None) -> dict:
    """一条 report_triage 审计事件（triage_report 与 advance_reports 共用）。"""
    parts = [f"{rid} · {by} 标为{REPORT_TRIAGE_LABELS[status]}"]
    if issue is not None:
        parts.append(f"（#{issue}）")
    if note:
        parts.append(f"：{note}")
    return {"kind": "report_triage", "report_id": rid, "reporter": reporter,
            "status": status, "note": note, "issue": issue, "by": by, "msg": "".join(parts)}


def triage_report(report_ids: str | list[str], status: str, *, by: str, note: str | None = None, issue: int | None = None) -> dict:
    """管理员标定问题报告的处置回执状态（#379；#657 起一次可标多份，最多 REPORT_BATCH）：仅主节点可写（lease.need），
    在 _REPORT_LOCK 内先核对每份报告都在（缺一份抛 LookupError、一份不写），再各追加一条 kind=report_triage 审计事件，返回最新回执对象。"""
    from . import lease as LS
    LS.need("标记问题报告处置状态")
    if status not in REPORT_TRIAGE_STATUSES:
        raise ValueError(f"处置状态只能是 {'、'.join(REPORT_TRIAGE_STATUSES)}")
    rids = list(dict.fromkeys([report_ids] if isinstance(report_ids, str) else report_ids))
    if not rids or len(rids) > REPORT_BATCH:
        raise ValueError(f"一次标 1 到 {REPORT_BATCH} 份报告")
    with _REPORT_LOCK:
        origs = {rid: DB.find_report(rid) for rid in rids}
        missing = [rid for rid, o in origs.items() if o is None]
        if missing:
            raise LookupError(f"找不到问题报告 {'、'.join(missing)}")
        t = time.time()
        log_events([_triage_event(rid, o.get("reporter"), status, by, note, issue) for rid, o in origs.items()], t)
    out: dict = {"status": status, "by": by, "t": round(t)}
    if note:
        out["note"] = note
    if issue is not None:
        out["issue"] = issue
    return out


def _report_title(e: dict) -> str:
    """报告的一句话现象（report 写的 msg 是「<编号> · <报告人>：<现象>」）。"""
    return (e.get("msg") or "").partition("：")[2].strip() or e.get("report_id") or ""


def advance_reports(to: str, *, by: str, issues=None, before: float | None = None, t: float | None = None) -> dict:
    """问题报告回执的自动推进（#657，唯一实现），只往前推、不回退，重复调用不重复写；仅主节点（lease.need）。
    - to="fixed"：最新回执在 REPORT_FIXED_FROM、关联单号在 issues（已关闭且为 completed 的公开单号）里的推进为已修复
      （总控等待经 POST /api/report/fixed；匹配只在看板里做，调用方拿不到报告编号）；
    - to="deployed"：最新回执是 fixed、且标为已修复的时刻不晚于 before（部署脚本拉代码前的服务端时刻）的推进为已部署，
      再告诉报告人：报告带的项目还登记着就经 tell 让实验会话的 labmon wait 报一次（每项目一条），并推给报告人本人（每人一条，project_alert 类别）。
    返回 {"advanced": [报告编号…], "pending": 无回执几份, "stale": 其中超过 REPORT_STALE_S 的几份}。"""
    from . import lease as LS
    if to not in ("fixed", "deployed"):
        raise ValueError("只能自动推进为 fixed 或 deployed")
    if to == "deployed" and before is None:
        raise ValueError("推进为已部署要给出部署拉代码的时刻")
    LS.need("推进问题报告处置状态")
    want = {int(n) for n in issues or ()}
    note = "关联公开单已关闭，修复已合并" if to == "fixed" else "修复已随部署上线"
    with _REPORT_LOCK:
        now = time.time() if t is None else t
        latest = DB.latest_report_triage()
        if to == "fixed":
            hit = [rid for rid, tr in latest.items() if tr["status"] in REPORT_FIXED_FROM and tr.get("issue") in want]
        else:
            hit = [rid for rid, tr in latest.items() if tr["status"] == "fixed" and (tr.get("t") or 0) <= before]
        origs = {rid: o for rid in hit if (o := DB.find_report(rid)) is not None}    # 报告本身过了保留期的不再推进
        log_events([_triage_event(rid, o.get("reporter"), to, by, note, latest[rid].get("issue")) for rid, o in origs.items()], now)
    if to == "deployed" and origs:
        _tell_deployed(origs, latest)
    pend = [h["t"] for h in report_headers() if h["report_id"] not in latest]
    return {"advanced": list(origs), "pending": len(pend), "stale": sum(now - x > REPORT_STALE_S for x in pend)}


def _tell_deployed(origs: dict[str, dict], latest: dict[str, dict]) -> None:
    """已部署的报告告诉报告人：项目还登记着的经 tell 给实验会话，报告人本人经个人推送（推送失败只记日志，不影响状态）。"""
    from . import projects as PJ
    from .service import notify
    active = set(PJ.project_ids())
    by_proj: dict[str, list[str]] = {}
    by_user: dict[str, list[str]] = {}
    for rid, o in origs.items():
        iss = latest[rid].get("issue")
        line = f"{rid}（{_report_title(o)[:40]}）" + (f"，#{iss}" if iss is not None else "")
        if o.get("project") in active:
            by_proj.setdefault(o["project"], []).append(line)
        if o.get("reporter"):
            by_user.setdefault(o["reporter"], []).append(line)
    for pid, lines in by_proj.items():
        tell(pid, "report", f"问题报告的修复已部署上线：{'；'.join(lines)}。照常使用，仍有问题再用 labmon report 报", src="部署")
    for name, lines in by_user.items():
        notify([f"问题报告已部署：{'；'.join(lines)}"], to=[name], cat="project_alert")


def _collect_triage(events) -> dict[str, dict]:
    """提取 events 中每条 report_id 最新的 report_triage 回执映射（唯一实现，供 store.latest_report_triage 复用）。"""
    latest: dict[str, dict] = {}
    for e in events:
        if e.get("kind") == "report_triage" and e.get("report_id") and e.get("status") in REPORT_TRIAGE_LABELS:
            tr: dict = {"status": e["status"], "by": e.get("by"), "t": e.get("t")}
            if e.get("note"):
                tr["note"] = e["note"]
            if e.get("issue") is not None:
                tr["issue"] = e["issue"]
            latest[e["report_id"]] = tr
    return latest


def report_headers() -> list[dict]:
    """等待只读报告编号、报告人、提交时间和无敏感信息的处置状态枚举（空串表示待处理）。原文与处置备注从记录页查看。"""
    out = []
    for e in records(cat="report", since=time.time() - EVENT_KEEP_S):
        if e.get("kind") == "report" and e.get("report_id") and e.get("reporter"):
            st = (e.get("triage") or {}).get("status")
            out.append({
                "report_id": e["report_id"],
                "reporter": e["reporter"],
                "t": e["t"],
                "status": st if st in REPORT_TRIAGE_STATUSES else "",
            })
    return out


NOTIFY_COOL_S = 600          # 同 (接收账号, 项目) 10 分钟冷却 1 条（#370）
NOTIFY_DAY_USER = 30         # 普通接收账号 24 小时上限 30 条（#370）
NOTIFY_DAY_ADMIN = 100       # 管理员接收账号 24 小时上限 100 条（#370）
_NOTIFY_LOCK = threading.Lock()
_NOTIFY_INFLIGHT: dict[str, tuple[str, str, float]] = {}


class NotifyQuota(Exception):
    """实验会话主动推送命中冷却或 24 小时配额上限：接口回 429。"""

    def __init__(self, msg: str, *, code: str = "quota"):
        super().__init__(msg)
        self.code = code


def notify_category(e: dict) -> str:
    """推送审计记录的规范类别 tag（唯一实现，#812）：兼容历史未写 category 的 session_notify 旧记录。"""
    c = e.get("category")
    if isinstance(c, str) and c:
        return c
    return "session_action" if e.get("kind") == "session_notify" else ""


def notify_result(e: dict) -> str:
    """推送审计记录的规范投递结果（sent / suppressed / failed，唯一实现，#812）：兼容历史未写 result 的旧记录。"""
    r = e.get("result")
    if r in NOTIFY_RESULTS:
        return r
    if e.get("sent") is True:
        return "sent"
    if e.get("suppressed") is True:
        return "suppressed"
    return "failed"


def _clean_notify_text(s: str | None, limit: int, *, single_line: bool = False) -> str:
    txt = str(s or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if single_line:
        txt = " ".join(txt.split())
    return txt[:limit]


def log_notify(to_user: str, category: str, *, result: str, channel: str | None = None,
               code: str | None = None, reason: str | None = None, error: str | None = None,
               title: str | None = None, text: str = "", project: str | None = None,
               now: float | None = None) -> None:
    """系统推送与测试推送统一轻量审计入库（唯一实现，#812，30 天保留）：
    强校验 category 合法性，绝不接受或落盘任何推送密钥、加密密码或访问令牌。"""
    from . import push as P  # 延迟导入：tools/issue_watch.py 在 Python 3.8 下顶层导入 records，push 依赖 3.11+ tomllib
    cat = P.require_cat(category, allow_extra=True)
    if result not in NOTIFY_RESULTS:
        raise ValueError(f"推送结果只能是 {'、'.join(sorted(NOTIFY_RESULTS))}：{result!r}")
    ch = channel if channel in P.KINDS else None
    t = time.time() if now is None else now
    clean_title = _clean_notify_text(title, 80, single_line=True)
    clean_detail = _clean_notify_text(text, 240)
    clean_reason = _clean_notify_text(reason, 200, single_line=True)
    clean_error = _clean_notify_text(error, 200, single_line=True)
    state_say = "已发送" if result == "sent" else ("静音跳过" if code == "muted" else "已拦截" if result == "suppressed" else "发送失败")
    cat_label = P.CAT_LABELS[cat]
    head = clean_title if (clean_title and clean_title != "labmon") else (clean_detail.splitlines()[0][:40] if clean_detail else "")
    suffix = f"：{head}" if head else (f"：{clean_reason or clean_error}" if (clean_reason or clean_error) else "")
    log_events([{
        "kind": "notify",
        "nid": uuid.uuid4().hex[:12],
        "category": cat,
        "channel": ch,
        "result": result,
        "sent": result == "sent",
        "suppressed": result == "suppressed",
        "code": code,
        "reason": clean_reason or None,
        "error": clean_error or None,
        "to": to_user,
        "project": project,
        "title": clean_title or None,
        "msg": f"{cat_label}推送{state_say}（{to_user}）{suffix}",
        "detail": clean_detail or None,
    }], t, kind_keep_s=((NOTIFY_KINDS, NOTIFY_KEEP_S),))


def _session_notify_window_ts(to_user: str, project: str | None = None, *, now: float | None = None) -> tuple[list[float], list[float], float]:
    """在 _NOTIFY_LOCK 内统计过去 24 小时已发出（sent=True）及在途会话推送时间戳，供限流预占与页面展示共用（#370、#811）。"""
    t = time.time() if now is None else now
    to_k = to_user.lower()
    since_day = t - 86400
    rows = DB.query_session_notify(to_k, since_day)
    day_ts: list[float] = []
    proj_ts: list[float] = []
    for e in rows:
        et = e.get("t")
        if not isinstance(et, (int, float)) or et < since_day or et > t + 300:
            continue
        if e.get("kind") != "session_notify" or e.get("sent") is not True:
            continue
        if str(e.get("to") or "").lower() != to_k:
            continue
        day_ts.append(float(et))
        if project is not None and e.get("project") == project:
            proj_ts.append(float(et))
    for tok, (u, p, it) in list(_NOTIFY_INFLIGHT.items()):
        if t - it > 120:
            _NOTIFY_INFLIGHT.pop(tok, None)
            continue
        if u == to_k and it >= since_day:
            day_ts.append(it)
            if project is not None and p == project:
                proj_ts.append(it)
    return day_ts, proj_ts, t


def session_notify_usage(to_user: str, *, admin: bool = False, now: float | None = None) -> dict:
    """返回该账号过去 24 小时实验会话主动推送已用量与上限（与 reserve_session_notify 同口径，#811）。"""
    with _NOTIFY_LOCK:
        day_ts, _, _ = _session_notify_window_ts(to_user, None, now=now)
        cap = NOTIFY_DAY_ADMIN if admin else NOTIFY_DAY_USER
        return {"used": len(day_ts), "limit": cap}


def reserve_session_notify(to_user: str, project: str, *, admin: bool = False, now: float | None = None) -> str:
    """锁内原子核验实验会话推送配额（同账号同项目 10 分钟冷却 + 24 小时 30/100 上限）并预占位，避免持锁等网络且无并发竞态。
    仅统计已发出（sent=True）与在途请求；策略拦截与发送失败绝不消耗配额。"""
    with _NOTIFY_LOCK:
        day_ts, proj_ts, t = _session_notify_window_ts(to_user, project, now=now)
        to_k = to_user.lower()
        if proj_ts:
            last_p = max(proj_ts)
            if t - last_p < NOTIFY_COOL_S:
                wait_m = max(1, math.ceil((last_p + NOTIFY_COOL_S - t) / 60))
                raise NotifyQuota(f"项目 {project} 刚向 {to_user} 发过推送（每项目 10 分钟最多 1 条）：约 {wait_m} 分钟后再试", code="cooldown")
        cap = NOTIFY_DAY_ADMIN if admin else NOTIFY_DAY_USER
        if len(day_ts) >= cap:
            wait_h = max(1, round((min(day_ts) + 86400 - t) / 3600))
            raise NotifyQuota(f"{to_user} 24 小时内已收到 {len(day_ts)} 条实验会话推送（上限 {cap} 条）：约 {wait_h} 小时后再试", code="quota_day")
        tok = uuid.uuid4().hex
        _NOTIFY_INFLIGHT[tok] = (to_k, project, t)
        return tok


def release_session_notify(token: str) -> None:
    """异常退出时释放预占位。"""
    with _NOTIFY_LOCK:
        _NOTIFY_INFLIGHT.pop(token, None)


def commit_session_notify(project: str, by_user: str, to_user: str, *, sent: bool, suppressed: bool = False,
                          code: str | None = None, reason: str | None = None, title: str | None = None,
                          text: str = "", error: str | None = None, channel: str | None = None,
                          token: str | None = None, now: float | None = None) -> None:
    """原子释放预占位并写入 session_notify 审计记录（30 天保留；强绑定 session_action，不含任何推送密钥）。"""
    with _NOTIFY_LOCK:
        from . import push as P  # 延迟导入：保持 records.py 顶层兼容 Python 3.8（tools/issue_watch.py）
        if token:
            _NOTIFY_INFLIGHT.pop(token, None)
        t = time.time() if now is None else now
        res = "sent" if sent else ("suppressed" if suppressed else "failed")
        ch = channel if channel in P.KINDS else None
        clean_title = _clean_notify_text(title, 80, single_line=True)
        clean_detail = _clean_notify_text(text, 240)
        clean_reason = _clean_notify_text(reason, 200, single_line=True)
        clean_error = _clean_notify_text(error, 200, single_line=True)
        state_say = "已发送" if sent else ("限流拦截" if code in ("cooldown", "quota_day") else "已拦截" if suppressed else "发送失败")
        suffix = f"：{clean_reason or clean_error}" if not sent and (clean_reason or clean_error) else (f"：{clean_title}" if clean_title else "")
        log_events([{
            "kind": "session_notify",
            "nid": uuid.uuid4().hex[:12],
            "category": "session_action",
            "channel": ch,
            "result": res,
            "project": project,
            "by": by_user,
            "to": to_user,
            "sent": bool(sent),
            "suppressed": bool(suppressed),
            "code": code,
            "reason": clean_reason or None,
            "error": clean_error or None,
            "title": clean_title or None,
            "msg": f"{project} 会话推送{state_say}（{by_user} → {to_user}）{suffix}",
            "detail": clean_detail or None,
        }], t, kind_keep_s=((NOTIFY_KINDS, NOTIFY_KEEP_S),))


def schedule_project(e: dict) -> str | None:
    """暂停与优先记录（含已落盘的全局指令）用 target 存项目 id。"""
    target = e.get("target")
    if e.get("kind") == "override" and e.get("okind") in ("pause", "focus") and isinstance(target, str):
        return target
    return None


def project_mine(e: dict, pid: str) -> bool:
    """项目 pid 所用主机上的一条记录算不算它的：问题报告与处置审计不算；带了别的项目的不算（同机别的项目的作废、被挤掉、对它的暂停与优先）；
    暂停与优先只认对 pid 下的。项目页时间线的事件（serve.proj_events）与 labmon records（project_rows）共用。"""
    if e.get("kind") in ("report", "report_triage") or (e.get("project") and e["project"] != pid):
        return False
    return schedule_project(e) in (None, pid)


def project_rows(pid: str, hosts, host: str | set[str] | list[str] | tuple[str, ...] | None = None, cat: str | None = None, q: str | None = None,
                 limit: int | None = None, see=None) -> list[dict]:
    """labmon records（#52）：项目 pid 的记录，新的在前。hosts 是它所用的主机（项目快照里的，含可用共有池入口）；给了 host 只看命中它的（不是它用的就没有）。
    取 hosts 上算它的（project_mine），加上对它下的项目级暂停与优先（记录里没有主机）。see 同 records。"""
    if isinstance(host, (set, list, tuple)):
        hs = {str(x) for x in host} & set(hosts)
    else:
        hs = {host} & set(hosts) if host else set(hosts)

    def keep(e):
        on = {e.get("host"), *(e.get("hosts") or [])} - {None}
        if not on:
            return not host and (schedule_project(e) == pid or (e.get("kind") == "session_notify" and e.get("project") == pid))
        return bool(on & hs) and project_mine(e, pid)
    out = [e for e in records(cat=cat, q=q, see=see) if keep(e)]
    return out[:limit] if limit else out


def cat_of(kind: str | None) -> str:
    """记录的分类（EVENT_CATS 里的键）；不认识的 kind 算队列（worker 新加的事件）。"""
    return EVENT_KINDS.get(kind, ("", "", "queue"))[2]


_CARRY_KINDS = frozenset({"host_down", "host_up", "ephemeral_closed", "override", "borrow_return", "borrow"})


def _carry_open_events(pre_events: list[dict], since: float) -> list[dict]:
    """从 [carry_since, since) 的状态事件中提取到 since 时刻仍未闭合/未过期的区间起点（#509、#816），
    确保按小窗口拉取 events.json 时 hostBands() 仍能正确绘制跨窗口的掉线、临时主机关机空窗、暂停、drain、约定归还与租期截止区间。"""
    down: dict | None = None
    closed: dict | None = None
    open_ovr: dict[tuple[str, str, bool], dict] = {}
    ret_asks: list[dict] = []
    for e in sorted(pre_events, key=lambda x: x["t"]):
        kind = e.get("kind")
        if kind == "host_down":
            if down is None:
                down = e
            closed = None
        elif kind == "ephemeral_closed":
            closed = e
            down = None
        elif kind == "host_up":
            down = None
            closed = None
        elif kind == "borrow_return":
            for k in [k for k in open_ovr if not k[2]]:
                del open_ovr[k]
        elif kind == "borrow" and e.get("act") == "return":
            ret_asks.append(e)
        elif kind == "override" and e.get("act"):
            okind = e.get("okind")
            if okind in ("focus", "guest") or not okind:
                continue
            key = (okind, e.get("target") or "", bool(e.get("glob")))
            if e.get("act") == "add":
                until = e.get("until")
                if until is None or until > since:
                    open_ovr[key] = e
                else:
                    open_ovr.pop(key, None)
            else:
                open_ovr.pop(key, None)
    out: list[dict] = []
    if down is not None:
        out.append(down)
    if closed is not None:
        out.append(closed)
    drains = [e for (okind, _, _), e in open_ovr.items() if okind == "drain"]
    for e in open_ovr.values():
        out.append(e)
    for d in drains:
        dt = d["t"]
        for ask in ret_asks:
            if dt - 5 <= ask["t"] <= dt + 120:
                out.append(ask)
                break
    return out


def project_host_events(pid: str, hosts: list[str], since: float, *, carry_since: float | None = None) -> dict[str, list[dict]]:
    """项目页时间线所需的各主机事件（serve.proj_events 唯一实现）：经 SQLite 复合索引定向查询
    event_hosts(host, t)、全局指令部分索引与 hostlog(host, t)，绝不扫描无关主机。
    收集本项目的全局暂停/优先（无 host/hosts，标 glob=True）与各主机上属于本项目的事件（project_mine），按 t 升序返回（同秒保序）。
    若给定 carry_since < since，额外保留 [carry_since, since) 内到 since 仍未闭合/未过期的掉线与临时指令起点。"""
    host_list = list(hosts)
    by_host: dict[str, list[dict]] = {h: [] for h in host_list}
    glob: list[dict] = []
    do_carry = carry_since is not None and carry_since < since
    scan_since = carry_since if do_carry else since
    pre_by_host: dict[str, list[dict]] = {h: [] for h in host_list} if do_carry else {}
    pre_glob: list[dict] = []
    ev_by_host, glob_raw, hl_by_host = DB.query_project_events(pid, host_list, since, carry_since=scan_since, carry_kinds=_CARRY_KINDS)
    for e in glob_raw:
        et = e.get("t")
        if not et or et < scan_since:
            continue
        is_pre = do_carry and et < since
        if is_pre and e.get("kind") not in _CARRY_KINDS:
            continue
        if cat_of(e.get("kind")) == "queue" and schedule_project(e) == pid:
            g = _copy_event(e)
            g["glob"] = True
            (pre_glob if is_pre else glob).append(g)
    for h in dict.fromkeys(host_list):
        for e in ev_by_host.get(h) or ():
            et = e.get("t")
            if not et or et < scan_since or not project_mine(e, pid):
                continue
            is_pre = do_carry and et < since
            if is_pre and e.get("kind") not in _CARRY_KINDS:
                continue
            (pre_by_host[h] if is_pre else by_host[h]).append(_copy_event(e))
        for e in hl_by_host.get(h) or ():
            et = e.get("t")
            if not et or et < scan_since or not project_mine(e, pid):
                continue
            is_pre = do_carry and et < since
            if is_pre and e.get("kind") not in _CARRY_KINDS:
                continue
            ev = _copy_event(e)
            ev["host"] = h
            (pre_by_host[h] if is_pre else by_host[h]).append(ev)
    out: dict[str, list[dict]] = {}
    for h in host_list:
        items = list(by_host[h])
        if glob:
            items.extend(_copy_event(g) for g in glob)
        if do_carry:
            pre_h = pre_by_host[h] + ([_copy_event(g) for g in pre_glob] if pre_glob else [])
            if pre_h:
                items = _carry_open_events(pre_h, since) + items
        out[h] = sorted(items, key=lambda e: e["t"])
    return out


def records_sig() -> tuple:
    """events 与 hostlog 的轻量单调版本签名（唯一实现），供 /records.json 与 events.json 缓存失效（#511）。"""
    return DB.records_sig()


class _CatAcc:
    """一组筛选条件（host、who、since、看的人读哪几个字段）下记录分类计数的增量累加（#639）：
    按表、按 UTC 日存 [这一天过了 SQL 预筛的行数, {投影: 条数}]，投影是看的人筛选要读的那几个字段（JSON 串）；
    total 是各天之和，proj 是投影解出来的字典。新行（id 比上次大）逐条加进它那天；某天的行数和库里对不上（保留期删了旧行等）就重算那一天。"""
    __slots__ = ("ident", "upto", "days", "total", "proj")

    def __init__(self, ident):
        self.ident = ident
        self.upto: dict[str, int] = {}
        self.days: dict[str, dict[int, list]] = {}
        self.total: dict[str, int] = {}
        self.proj: dict[str, dict] = {}

    def add(self, sigs: Counter, sign: int) -> None:
        for sig, n in sigs.items():
            left = self.total.get(sig, 0) + sign * n
            if left > 0:
                self.total[sig] = left
            else:
                self.total.pop(sig, None)
                self.proj.pop(sig, None)


_CAT_ACC: dict[tuple, _CatAcc] = {}
_CAT_ACC_MAX = 8
_CAT_LOCK = threading.Lock()


def _cat_counts(host: str | None, who: str | None, name, since: float, see) -> Counter:
    """records(out_cats=…) 不带 q 时的分类计数（#639）：结果与逐行扫一遍相同（rows 里 since/host/who/see 都满足的行按 cat_of 计数），
    但只解析上次之后的新行和行数变了的那几天，其余按投影计数、看的人的筛选每个不同投影只算一次。
    see 要声明它读哪些字段（see.fields，users.visible 声明），没声明的调用方走逐行的老路。"""
    keys = tuple(dict.fromkeys(("kind", *see.fields))) if see is not None else ("kind",)
    akey = (host, who, since, keys)
    out: Counter = Counter()
    with _CAT_LOCK:                                       # 取库里各天行数与更新累加在同一把锁里：两个请求不会拿新旧两份快照交叉改同一份累加
        ident, tabs = DB.record_days(since=since, host=host, who=who)
        acc = _CAT_ACC.pop(akey, None)
        if acc is None or acc.ident != ident:
            acc = _CatAcc(ident)
        _CAT_ACC[akey] = acc                              # 放到最后（最近用过），超了丢最早的
        while len(_CAT_ACC) > _CAT_ACC_MAX:
            _CAT_ACC.pop(next(iter(_CAT_ACC)))

        def scan(table: str, **kw) -> dict[int, list]:
            got: dict[int, list] = {}
            for d, stem, e in DB.record_rows(table, since=since, host=host, who=who, **kw):
                b = got.setdefault(d, [0, Counter()])
                b[0] += 1
                if e is None or (who and e.get("who") != who and (e.get("who") or not name.search(e.get("msg") or ""))):
                    continue
                ev = e if (stem is None or e.get("host") == stem) else {**e, "host": stem}
                pv = [ev.get(k) for k in keys]
                sig = json.dumps(pv, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
                if sig not in acc.proj:
                    acc.proj[sig] = {k: v for k, v in zip(keys, pv) if v is not None}
                b[1][sig] += 1
            return got

        for table, (top, day_n) in tabs.items():
            days = acc.days.setdefault(table, {})
            last = acc.upto.get(table, 0)
            if top > last:
                for d, (n, sigs) in scan(table, after=last, upto=top).items():
                    b = days.setdefault(d, [0, Counter()])
                    b[0] += n
                    b[1].update(sigs)
                    acc.add(sigs, 1)
                acc.upto[table] = top
            for d in [d for d in days if d not in day_n]:
                acc.add(days.pop(d)[1], -1)
            for d, n in day_n.items():
                b = days.get(d)
                if b is not None and b[0] == n:
                    continue
                if b is not None:
                    acc.add(b[1], -1)
                nb = scan(table, after=0, upto=top, day=d).get(d) or [0, Counter()]
                days[d] = nb
                acc.add(nb[1], 1)
        for sig, n in acc.total.items():
            e = acc.proj[sig]
            if see is None or see(e):
                out[cat_of(e.get("kind"))] += n
    return out


def records(host: str | None = None, who: str | None = None, cat: str | None = None, q: str | None = None,
            since: float = 0, before: float | None = None, limit: int | None = None, see=None,
            out_cats: Counter | None = None, *, to: str | None = None, ncat: str | None = None,
            nres: str | None = None) -> list[dict]:
    """记录：SQLite events 表与各主机 worker 的 hostlog 表（补上 host）按时间严格倒序流式归并，新的在前。
    host 按 host 或 hosts；who 按 who，老记录没有 who 的按正文里有没有这个名字；cat 见 EVENT_CATS；
    to / ncat / nres 为推送分类（cat=notify）可选子筛选（目标账号、推送类别 tag、发送结果 sent/suppressed/failed），不影响 out_cats 顶栏分类计数；
    q 按空格分词，每个词都要在正文、细节、项目或指令目标里出现（不分大小写；worker 的事件正文里常没有项目名，搜项目 id 靠后两项）；
    see：看的人能看哪些（users.visible 绑好看的人，#160），在截 limit 之前筛；
    out_cats：可选 Counter，提供时统计不限 cat / before / limit / 推送子筛选、相同 host/who/q/since/see 条件下的各分类条数（#518）：
    不带 q、see 声明了所读字段（users.visible）时由 _cat_counts 增量算，这里只取这一页；否则在同一遍扫描中顺带统计。"""
    name = who and re.compile(rf"(?<![0-9A-Za-z]){re.escape(who)}(?![0-9A-Za-z])")
    words = (q or "").lower().split()
    to_low = to.strip().lower() if isinstance(to, str) and to.strip() else None
    ncat_v = ncat.strip() if isinstance(ncat, str) and ncat.strip() else None
    nres_v = nres.strip() if isinstance(nres, str) and nres.strip() else None
    lim = limit if (limit and limit > 0) else 0
    latest_triage: dict[str, dict] | None = None

    def _triage_of(e: dict, stem: str | None) -> dict | None:
        nonlocal latest_triage
        if stem is None and e.get("kind") == "report":
            rid = e.get("report_id")
            if rid:
                if latest_triage is None:
                    latest_triage = DB.latest_report_triage()
                if rid in latest_triage:
                    return latest_triage[rid]
        tr = e.get("triage")
        return tr if isinstance(tr, dict) else None

    def _hay(e: dict, stem: str | None) -> str:
        tr = _triage_of(e, stem)
        extra = f" {tr.get('note') or ''} #{tr['issue']}" if isinstance(tr, dict) and tr.get("issue") is not None else (f" {tr.get('note') or ''}" if isinstance(tr, dict) else "")
        det = "" if e.get("kind") in RAW_DETAIL_KINDS else (e.get("detail") or "")
        n_extra = ""
        if e.get("kind") in NOTIFY_KINDS:
            from . import push as P  # 延迟导入：保持 records.py 顶层兼容 Python 3.8
            nc = notify_category(e)
            n_extra = f" {e.get('to') or ''} {nc} {P.CAT_LABELS.get(nc, '')} {e.get('channel') or ''} {e.get('reason') or ''} {e.get('error') or ''}"
        return f"{e.get('msg') or ''} {det} {e.get('project') or ''} {e.get('target') or ''}{extra}{n_extra}".lower()

    if out_cats is not None and not words and (see is None or getattr(see, "fields", None)):
        out_cats.update(_cat_counts(host, who, name, since, see))   # 分类计数增量算，下面只取这一页（#639）
        out_cats = None
    include_hl = not (cat in ("report", "notify") and out_cats is None)
    stream = DB.iter_records_merged(
        since=since,
        before=before if out_cats is None else None,
        host=host,
        cat=cat if out_cats is None else None,
        who=who,
        to=to_low if (out_cats is None and cat == "notify") else None,
        include_hostlog=include_hl,
    )
    out: list[dict] = []
    try:
        for et, stem, e in stream:
            if not et or et < since:
                continue
            if out_cats is None:
                if before is not None and et >= before:
                    continue
                if cat and cat_of(e.get("kind")) != cat:
                    continue
            if who and e.get("who") != who and (e.get("who") or not name.search(e.get("msg") or "")):
                continue
            if words:
                hay = _hay(e, stem)
                if not all(w in hay for w in words):
                    continue
            if see is not None:
                ev_chk = e if (stem is None or e.get("host") == stem) else {**e, "host": stem}
                if not see(ev_chk):
                    continue
            ev_cat = cat_of(e.get("kind"))
            if out_cats is not None:
                out_cats[ev_cat] += 1
                if before is not None and et >= before:
                    continue
                if cat and ev_cat != cat:
                    continue
            if to_low and str(e.get("to") or "").lower() != to_low:
                continue
            if ncat_v and (e.get("kind") not in NOTIFY_KINDS or notify_category(e) != ncat_v):
                continue
            if nres_v and (e.get("kind") not in NOTIFY_KINDS or notify_result(e) != nres_v):
                continue
            if lim and len(out) >= lim:
                if out_cats is None:
                    break
                continue
            ev = _copy_event(e)
            if stem is not None:
                ev["host"] = stem
            elif e.get("kind") == "report":
                tr = _triage_of(e, None)
                if tr is not None:
                    ev["triage"] = dict(tr)
            out.append(ev)
            if lim and out_cats is None and len(out) >= lim:
                break
    finally:
        stream.close()
    return out


TELL_KEEP_S = 7 * 86400


def _tell_file():
    return state_dir() / "tell.jsonl"


def tell(project: str, what: str, text: str, t: float | None = None, src: str = "看板页面上") -> str:
    """页面上的改动告诉这个项目的实验会话（#121）：记一行到状态目录的 tell.jsonl（保留 TELL_KEEP_S），told 每轮并进全局快照的 wake，
    labmon wait 报一次、labmon check 也列出。what 是改动的种类（move、rm、restore、pause、resume、config…，进 wake 的 key）；
    text 写做了什么、要接着用怎么办。返回落盘的那句（「<src> MM-DD HH:MM：text」；src 缺省「看板页面上」，看板升级时的迁移另写）。命令行做的一般不经这里（会话自己做的，或在终端里另有记录）；改借用约定例外（借不借由用户定、会话不知道，borrow._tell_retime 的 src 写命令行，#127）。"""
    from .config import fmt_time                  # config 在顶层 import 本模块（log_events），这里延迟 import 免得成环
    t = time.time() if t is None else t
    msg = f"{src} {fmt_time(t)}：{text}"
    append_row(_tell_file(), {"t": round(t, 3), "what": what, "project": project, "msg": msg}, TELL_KEEP_S, t)
    return msg


def told(t: float | None = None) -> list[dict]:
    """TELL_KEEP_S 内页面上的改动，给全局快照的 wake：{key "page:<what>:<项目>:<毫秒>", projects [项目], msg}。
    不带 host：搬走、移除后那台可能已不在项目快照里，按主机定向会漏掉。"""
    t = time.time() if t is None else t
    return [{"key": f"page:{r['what']}:{r['project']}:{int(r['t'] * 1000)}", "projects": [r["project"]], "msg": r["msg"]}
            for r in _cached_rows(_tell_file()) if r.get("t") and t - r["t"] <= TELL_KEEP_S and r.get("project") and r.get("what")]

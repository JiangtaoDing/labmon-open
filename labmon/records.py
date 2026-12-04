"""记录：看板与组内服务器的事件、平台操作、配置改动，写在状态目录的 events.jsonl（保留一年），
加上各主机 worker 的事件（overview._keep_log 存的 hostlog/<主机>.jsonl）。写入 log_events，按条件读 records；页面经 /records.json 取。
页面上的改动另经 tell 记一行给实验会话（tell.jsonl，保留 7 天），told 每轮并进全局快照的 wake（#121）。
"""
from __future__ import annotations

from collections import Counter, OrderedDict
import heapq
import math
from pathlib import Path
import re
import threading
import time
import uuid

from .state import (
    _ROWS_CACHE_LOCK,
    append_row,
    cached_rows as _cached_rows,
    cached_rows_state as _cached_rows_state,
    file_sig,
    state_dir,
)

_EVENTS_CACHE_MAX = 16
# path -> (sig, base_len, base_latest_triage, all_latest_triage)：仅增量维护轻量 report_id -> triage 映射，不复制整份 events.jsonl（#530）
_EVENTS_TRIAGE_CACHE: OrderedDict[str, tuple[tuple[int, int, int], int, dict[str, dict], dict[str, dict]]] = OrderedDict()


def _copy_event(e: dict) -> dict:
    """浅拷贝事件字典（同时拷贝嵌套的 triage 字典与 hosts 列表），防止调用方原地修改污染缓存。"""
    out = dict(e)
    if isinstance(out.get("triage"), dict):
        out["triage"] = dict(out["triage"])
    if isinstance(out.get("hosts"), list):
        out["hosts"] = list(out["hosts"])
    return out


def _cached_events_with_triage() -> tuple[tuple[dict, ...], dict[str, dict]]:
    """按 events.jsonl 的 file_sig 增量缓存轻量 latest_triage 映射，直接共享 _ROWS_CACHE 原始行不复制整表（#509/#530）。"""
    path = state_dir() / "events.jsonl"
    key = str(path)
    sig, base_rows, all_rows, stable = _cached_rows_state(path)
    if sig is None:
        with _ROWS_CACHE_LOCK:
            _EVENTS_TRIAGE_CACHE.pop(key, None)
        return (), {}
    if stable:
        with _ROWS_CACHE_LOCK:
            hit = _EVENTS_TRIAGE_CACHE.get(key)
            if hit is not None and hit[0] == sig:
                _EVENTS_TRIAGE_CACHE.move_to_end(key)
                return all_rows, hit[3]
    else:
        with _ROWS_CACHE_LOCK:
            hit = _EVENTS_TRIAGE_CACHE.get(key)

    tail_rows = all_rows[len(base_rows):]
    can_inc = (
        hit is not None
        and hit[0][0] == sig[0]
        and sig[2] > hit[0][2]
        and sig[1] >= hit[0][1]
        and len(base_rows) >= hit[1]
    )
    if can_inc:
        delta_base = base_rows[hit[1]:]
        if any(e.get("kind") == "report_triage" for e in delta_base):
            delta_tri = _collect_triage(delta_base)
            base_latest = {**hit[2], **delta_tri} if delta_tri else hit[2]
        else:
            base_latest = hit[2]
    else:
        base_latest = _collect_triage(base_rows)

    if tail_rows and any(e.get("kind") == "report_triage" for e in tail_rows):
        tail_tri = _collect_triage(tail_rows)
        all_latest = {**base_latest, **tail_tri} if tail_tri else base_latest
    else:
        all_latest = base_latest

    if stable and file_sig(path) == sig:
        with _ROWS_CACHE_LOCK:
            _EVENTS_TRIAGE_CACHE[key] = (sig, len(base_rows), base_latest, all_latest)
            _EVENTS_TRIAGE_CACHE.move_to_end(key)
            while len(_EVENTS_TRIAGE_CACHE) > _EVENTS_CACHE_MAX:
                _EVENTS_TRIAGE_CACHE.popitem(last=False)
    return all_rows, all_latest


def _cached_events() -> tuple[dict, ...]:
    """返回挂载最新 triage 回执的事件元组（按需生成，不在 _EVENTS_TRIAGE_CACHE 中保留整表副本，#530）。"""
    rows, latest = _cached_events_with_triage()
    return _apply_triage(rows, latest)

EVENT_KEEP_S = 365 * 86400
# 记录里每种事件的中文名、色调与分类（页面上的标签与筛选都按这张表）
EVENT_CATS = [("link", "连接"), ("op", "平台操作"), ("config", "配置改动"), ("lease", "租期"), ("borrow", "借用"), ("keepalive", "保活"), ("disk", "共享盘"),
              ("queue", "队列"), ("sched", "调度"), ("board", "看板"), ("report", "问题报告")]
EVENT_KINDS = {
    "report": ("问题报告", "mute", "report"),
    "host_down": ("掉线", "bad", "link"), "host_up": ("恢复", "ok", "link"), "container_new": ("新容器", "warn", "link"),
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
    "pool": ("算力池", "mute", "sched"),             # 共有型算力池落机、空闲窃取与撤离事件（归入 sched 供池成员按项目查看，#212）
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
    "session_notify": ("会话推送", "mute", "board"),                      # 实验会话主动推送审计（含发出与策略拦截，#370）
    "report_triage": ("报告处置", "mute", "board"),                        # 管理员标定问题报告处置回执的审计（#379）
}


# 无项目归属、对这台主机的普通用户可见，但 detail 是 worker 原始输出的记录（拉起时 worker ls 列着各项目的清单路径与任务名、worker.log 末尾）：
# 普通用户只看正文、不给 detail（users.event_view，/records.json、项目页 events.json、labmon records 共用）；搜索也不搜它的 detail（免得按词试出内容），#599 审查
RAW_DETAIL_KINDS = frozenset({"relaunch"})


def log_events(evs: list[dict], t: float | None = None) -> None:
    """记一条或几条记录（自用主机、组内服务器、平台操作、配置改动都记在这一个文件里，保留一年）。
    每条 {"kind", "msg"}，可带 "host"（主机或服务器 id）、"hosts"（一次动了几台）、"who"（与哪个人有关）、"detail"（细节，页面上写在正文下面）；
    kind 见 EVENT_KINDS。msg 是给人看的一句话，细节（改了哪几行等）放 detail。"""
    t = time.time() if t is None else t
    for ev in evs:
        append_row(state_dir() / "events.jsonl", {"t": round(t), **{k: v for k, v in ev.items() if v not in (None, [], "")}}, EVENT_KEEP_S, t)


REPORT_DAY = 30       # 普通账号 24 小时内最多交几份问题报告（#18）：长度另有上限（serve._report_text），连同保留一年，一个人撑不大 events.jsonl
REPORT_KINDS = ("bug", "friction", "idea")
REPORT_TRIAGE_STATUSES = ("accepted", "duplicate", "out_of_scope", "wontfix", "need_info")
REPORT_TRIAGE_LABELS = {
    "accepted": "已采纳",
    "duplicate": "重复",
    "out_of_scope": "超出范围",
    "wontfix": "暂不做",
    "need_info": "待补充",
}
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


def triage_report(report_id: str, status: str, *, by: str, note: str | None = None, issue: int | None = None) -> dict:
    """管理员标定问题报告的处置回执状态（#379）：仅主节点可写（lease.need），在 _REPORT_LOCK 内核对目标报告存在后，
    追加一条 kind=report_triage 审计事件并返回最新回执对象。"""
    from . import lease as LS
    LS.need("标记问题报告处置状态")
    if status not in REPORT_TRIAGE_STATUSES:
        raise ValueError(f"处置状态只能是 {'、'.join(REPORT_TRIAGE_STATUSES)}")
    with _REPORT_LOCK:
        events = _cached_rows(state_dir() / "events.jsonl")
        orig = next((e for e in reversed(events) if e.get("kind") == "report" and e.get("report_id") == report_id), None)
        if orig is None:
            raise LookupError(f"找不到问题报告 {report_id}")
        t = time.time()
        label = REPORT_TRIAGE_LABELS[status]
        parts = [f"{report_id} · {by} 标为{label}"]
        if issue is not None:
            parts.append(f"（#{issue}）")
        if note:
            parts.append(f"：{note}")
        log_events([{"kind": "report_triage", "report_id": report_id, "reporter": orig.get("reporter"),
                     "status": status, "note": note, "issue": issue, "by": by, "msg": "".join(parts)}], t)
    out: dict = {"status": status, "by": by, "t": round(t)}
    if note:
        out["note"] = note
    if issue is not None:
        out["issue"] = issue
    return out


def _collect_triage(events) -> dict[str, dict]:
    """提取 events 中每条 report_id 最新的 report_triage 回执映射。"""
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


def _apply_triage(events, latest: dict[str, dict]) -> tuple[dict, ...]:
    """将已知的 latest triage 映射挂载到 events 中的对应 report 记录。"""
    if not latest:
        return tuple(events)
    return tuple(
        {**e, "triage": latest[e["report_id"]]} if e.get("kind") == "report" and e.get("report_id") in latest else e
        for e in events
    )


def _attach_triage(events: list[dict]) -> list[dict]:
    """将 events.jsonl 中最新的 report_triage 聚合挂载到对应 report 记录的 triage 字段。"""
    latest = _collect_triage(events)
    return list(_apply_triage(events, latest)) if latest else events


def report_headers() -> list[dict]:
    """等待只读报告编号、报告人和提交时间。原文从记录页查看。"""
    return [{k: e[k] for k in ("report_id", "reporter", "t")}
            for e in records(cat="report", since=time.time() - EVENT_KEEP_S)
            if e.get("kind") == "report" and e.get("report_id") and e.get("reporter")]


NOTIFY_COOL_S = 600          # 同 (接收账号, 项目) 10 分钟冷却 1 条（#370）
NOTIFY_DAY_USER = 30         # 普通接收账号 24 小时上限 30 条（#370）
NOTIFY_DAY_ADMIN = 100       # 管理员接收账号 24 小时上限 100 条（#370）
_NOTIFY_LOCK = threading.Lock()
_NOTIFY_INFLIGHT: dict[str, tuple[str, str, float]] = {}


class NotifyQuota(Exception):
    """实验会话主动推送命中冷却或 24 小时配额上限：接口回 429。"""


def reserve_session_notify(to_user: str, project: str, *, admin: bool = False, now: float | None = None) -> str:
    """锁内原子核验实验会话推送配额（同账号同项目 10 分钟冷却 + 24 小时 30/100 上限）并预占位，避免持锁等网络且无并发竞态。
    仅统计已发出（sent=True）与在途请求；策略拦截与发送失败绝不消耗配额。"""
    with _NOTIFY_LOCK:
        t = time.time() if now is None else now
        to_k = to_user.lower()
        since_day = t - 86400
        rows = _cached_rows(state_dir() / "events.jsonl")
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
            if e.get("project") == project:
                proj_ts.append(float(et))
        for tok, (u, p, it) in list(_NOTIFY_INFLIGHT.items()):
            if t - it > 120:
                _NOTIFY_INFLIGHT.pop(tok, None)
                continue
            if u == to_k and it >= since_day:
                day_ts.append(it)
                if p == project:
                    proj_ts.append(it)
        if proj_ts:
            last_p = max(proj_ts)
            if t - last_p < NOTIFY_COOL_S:
                wait_m = max(1, math.ceil((last_p + NOTIFY_COOL_S - t) / 60))
                raise NotifyQuota(f"项目 {project} 刚向 {to_user} 发过推送（每项目 10 分钟最多 1 条）：约 {wait_m} 分钟后再试")
        cap = NOTIFY_DAY_ADMIN if admin else NOTIFY_DAY_USER
        if len(day_ts) >= cap:
            wait_h = max(1, round((min(day_ts) + 86400 - t) / 3600))
            raise NotifyQuota(f"{to_user} 24 小时内已收到 {len(day_ts)} 条实验会话推送（上限 {cap} 条）：约 {wait_h} 小时后再试")
        tok = uuid.uuid4().hex
        _NOTIFY_INFLIGHT[tok] = (to_k, project, t)
        return tok


def release_session_notify(token: str) -> None:
    """异常退出时释放预占位。"""
    with _NOTIFY_LOCK:
        _NOTIFY_INFLIGHT.pop(token, None)


def commit_session_notify(project: str, by_user: str, to_user: str, *, sent: bool, suppressed: bool = False,
                          code: str | None = None, reason: str | None = None, title: str | None = None,
                          text: str = "", error: str | None = None, token: str | None = None,
                          now: float | None = None) -> None:
    """原子释放预占位并写入 session_notify 审计记录（不含任何推送密钥、不写 who 字段以保持普通用户按项目隔离可见）。"""
    with _NOTIFY_LOCK:
        if token:
            _NOTIFY_INFLIGHT.pop(token, None)
        t = time.time() if now is None else now
        state_say = "已发送" if sent else ("已拦截" if suppressed else "发送失败")
        suffix = f"：{reason or error}" if not sent and (reason or error) else (f"：{title}" if title else "")
        detail = ((f"[{title}] " if title else "") + text).strip()[:240]
        log_events([{
            "kind": "session_notify",
            "project": project,
            "by": by_user,
            "to": to_user,
            "sent": bool(sent),
            "suppressed": bool(suppressed),
            "code": code,
            "msg": f"{project} 会话推送{state_say}（{by_user} → {to_user}）{suffix}",
            "detail": detail,
        }], t)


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


_CARRY_KINDS = frozenset({"host_down", "host_up", "override", "borrow_return", "borrow"})


def _carry_open_events(pre_events: list[dict], since: float) -> list[dict]:
    """从 [carry_since, since) 的状态事件中提取到 since 时刻仍未闭合/未过期的区间起点（#509），
    确保按小窗口拉取 events.json 时 hostBands() 仍能正确绘制跨窗口的掉线、暂停、drain、约定归还与租期截止区间。"""
    down: dict | None = None
    open_ovr: dict[tuple[str, str, bool], dict] = {}
    ret_asks: list[dict] = []
    for e in sorted(pre_events, key=lambda x: x["t"]):
        kind = e.get("kind")
        if kind == "host_down":
            if down is None:
                down = e
        elif kind == "host_up":
            down = None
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
    """项目页时间线所需的各主机事件（serve.proj_events 唯一实现）：单遍扫描 events.jsonl 与仅限于 hosts 集合的 hostlog/<h>.jsonl，
    收集本项目的全局暂停/优先（无 host/hosts，标 glob=True）与各主机上属于本项目的事件（project_mine），按 t 升序返回（同秒保序）。
    若给定 carry_since < since，额外保留 [carry_since, since) 内到 since 仍未闭合/未过期的掉线与临时指令起点。"""
    host_list = list(hosts)
    host_set = set(host_list)
    by_host: dict[str, list[dict]] = {h: [] for h in host_list}
    glob: list[dict] = []
    do_carry = carry_since is not None and carry_since < since
    scan_since = carry_since if do_carry else since
    pre_by_host: dict[str, list[dict]] = {h: [] for h in host_list} if do_carry else {}
    pre_glob: list[dict] = []
    for e in _cached_rows(state_dir() / "events.jsonl"):
        et = e.get("t")
        if not et or et < scan_since:
            continue
        is_pre = do_carry and et < since
        if is_pre and e.get("kind") not in _CARRY_KINDS:
            continue
        eh, ehs = e.get("host"), e.get("hosts")
        if not eh and not ehs:
            if cat_of(e.get("kind")) == "queue" and schedule_project(e) == pid:
                g = _copy_event(e)
                g["glob"] = True
                (pre_glob if is_pre else glob).append(g)
            continue
        if not host_set or not project_mine(e, pid):
            continue
        matched: set[str] = set()
        if eh in host_set:
            matched.add(eh)
        if ehs:
            for h in ehs:
                if h in host_set:
                    matched.add(h)
        target_map = pre_by_host if is_pre else by_host
        for h in matched:
            target_map[h].append(_copy_event(e))
    hostlog_dir = state_dir() / "hostlog"
    for h in dict.fromkeys(host_list):
        if Path(h).name != h:
            continue
        for e in _cached_rows(hostlog_dir / f"{h}.jsonl"):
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
    """记录底层文件（events.jsonl 与 hostlog/*.jsonl）的轻量签名（唯一实现），供 /records.json 与 events.json 缓存失效（#524）。"""
    sd = state_dir()
    ev_path = sd / "events.jsonl"
    hl_dir = sd / "hostlog"
    try:
        hl_files = sorted(hl_dir.glob("*.jsonl")) if hl_dir.is_dir() else []
    except OSError:
        hl_files = []
    return (str(sd), file_sig(ev_path), tuple((f.name, file_sig(f)) for f in hl_files))


def records(host: str | None = None, who: str | None = None, cat: str | None = None, q: str | None = None,
            since: float = 0, before: float | None = None, limit: int | None = None, see=None,
            out_cats: Counter | None = None) -> list[dict]:
    """记录：看板的 events.jsonl 加各主机 worker 的 hostlog（补上 host），新的在前。
    host 按 host 或 hosts；who 按 who，老记录没有 who 的按正文里有没有这个名字；cat 见 EVENT_CATS；
    q 按空格分词，每个词都要在正文、细节、项目或指令目标里出现（不分大小写；worker 的事件正文里常没有项目名，搜项目 id 靠后两项）；
    see：看的人能看哪些（users.visible 绑好看的人，#160），在截 limit 之前筛；
    out_cats：可选 Counter，提供时在同一遍扫描中顺带统计不限 cat / before / limit、相同 host/who/q/since/see 条件下的各分类条数（#518）。"""
    name = who and re.compile(rf"(?<![0-9A-Za-z]){re.escape(who)}(?![0-9A-Za-z])")
    words = (q or "").lower().split()
    use_heap = bool(limit and limit > 0)
    heap: list[tuple[float, int, dict, str | None]] = []
    matched: list[tuple[float, int, dict, str | None]] = []
    seq = 0

    ev_rows, latest_triage = _cached_events_with_triage()

    def _triage_of(e: dict, stem: str | None) -> dict | None:
        if stem is None and e.get("kind") == "report":
            rid = e.get("report_id")
            if rid and rid in latest_triage:
                return latest_triage[rid]
        tr = e.get("triage")
        return tr if isinstance(tr, dict) else None

    def _hay(e: dict, stem: str | None) -> str:
        tr = _triage_of(e, stem)
        extra = f" {tr.get('note') or ''} #{tr['issue']}" if isinstance(tr, dict) and tr.get("issue") is not None else (f" {tr.get('note') or ''}" if isinstance(tr, dict) else "")
        det = "" if e.get("kind") in RAW_DETAIL_KINDS else (e.get("detail") or "")
        return f"{e.get('msg') or ''} {det} {e.get('project') or ''} {e.get('target') or ''}{extra}".lower()

    def _push(et: float, order_neg: int, e: dict, stem: str | None) -> None:
        if use_heap:
            if len(heap) < limit:
                heapq.heappush(heap, (et, order_neg, e, stem))
            elif (et, order_neg) > (heap[0][0], heap[0][1]):
                heapq.heapreplace(heap, (et, order_neg, e, stem))
        else:
            matched.append((et, order_neg, e, stem))

    def _scan(rows, stem: str | None) -> None:
        nonlocal seq
        for e in reversed(rows):
            order_neg = -seq
            seq += 1
            et = e.get("t")
            if not et or et < since:
                continue
            if out_cats is None:
                if before is not None and et >= before:
                    continue
                if cat and cat_of(e.get("kind")) != cat:
                    continue
                if use_heap and len(heap) >= limit and (et, order_neg) <= (heap[0][0], heap[0][1]):
                    continue
            if stem is None and host and e.get("host") != host and host not in (e.get("hosts") or []):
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
            _push(et, order_neg, e, stem)

    # 与原 rows[::-1] 一致：先倒序扫 hostlog（按文件名倒序、各文件内倒序），再倒序扫 events.jsonl，保证同一秒按写入先后倒过来
    hostlogs = () if (cat == "report" and out_cats is None) else sorted((state_dir() / "hostlog").glob("*.jsonl"))
    for f in reversed(hostlogs):
        if host and f.stem != host:
            continue
        _scan(_cached_rows(f), f.stem)
    _scan(ev_rows, None)

    picked = heap if use_heap else matched
    picked.sort(key=lambda item: (-item[0], -item[1]))
    out: list[dict] = []
    for _, _, e, stem in picked:
        ev = _copy_event(e)
        if stem is not None:
            ev["host"] = stem
        elif e.get("kind") == "report":
            tr = _triage_of(e, None)
            if tr is not None:
                ev["triage"] = dict(tr)
        out.append(ev)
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

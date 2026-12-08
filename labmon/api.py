"""命令行那几条命令在看板服务这边的做法（#162）：命令行（__main__）经 client.call 发到这里的接口（serve 的 /api/…），这里做、回 {rc, out, err}；
客户端把 out、err 原样打到标准输出、标准错误，按 rc 退出：输出与退出码与以前在本机做的一样。回 usage 的是参数错（客户端照旧 ap.error，退出码 2）。
写主机清单（set_returned、set_sched_ovr、borrow.*）、ssh 到服务器（workerctl）从此只在看板服务这一个进程里做。
时刻由客户端解析成 epoch 秒传过来（相对写法“明天 9:00”按命令行那台机器的现在算，与以前一样）。
实验会话的只读命令（labmon status、disk、records，#52）也在这里排版：GET /api/project/<id>/…，回 {rc, out, err, data}，--json 打 data。
"""
from __future__ import annotations

import json
import time
from contextlib import nullcontext

from . import agent as AG
from . import borrow as B
from . import collect as C
from . import disk as DK
from . import ephemeral as EP
from . import fleet as F
from . import lease as LS
from . import platform as PF
from . import pool as P
from . import projects as PJ
from . import queuectl as QCTL
from . import users as U
from . import workerctl as W
from .caps import caps_of_entry, caps_to_dict, host_caps, host_runtime, host_tags, supports
from .config import DOMAIN_LABEL, GIB, HOSTS_LOCK, ConfigError, active_hosts, all_hosts, expand_pool_hosts, fmt_dur, fmt_time, home_peers, host_kind, host_owner, host_platform, host_pool, host_share, host_shared_users, host_ssh_key, host_transport, hosts_file, is_entry, is_other_private_host, is_personal_host, is_pool_id, own_hosts, pool_id_of, pools, resolve_pool, set_returned, set_sched_ovr, user_hosts, worker_on
from .health import lease_end as _lease_end
from .probe import par_dead_dep_stall
from .worker import base_name, cpu_line, format_status, ka_lines, unacct_lines
from .worker.pure import DOMAIN, is_wsl_mnt, other_load, other_load_text, wsl_mnt_warn
from .records import EVENT_KINDS, log_events, project_rows
from .state import load_json, snapshot

OVR = {"pause": ("add", "pause"), "resume": ("rm", "pause"), "focus": ("add", "focus"), "unfocus": ("rm", "focus"),
       "drain": ("add", "drain"), "undrain": ("rm", "drain")}
WORKER_ACTS = ("start", "stop", "status", "add", "rm", "limit", "fit", "clean", "reset-hist")


class Out:
    """一条命令的输出：p 打到标准输出、err 打到标准错误，done 收成回话。"""

    def __init__(self):
        self.o, self.e = [], []

    def p(self, s: str = "") -> None:
        self.o.append(s + "\n")

    def err(self, s: str) -> None:
        self.e.append(s + "\n")

    def done(self, rc: int, **kw) -> dict:
        return {"rc": rc, "out": "".join(self.o), "err": "".join(self.e), **kw}


def usage(msg: str) -> dict:
    """参数错：客户端照旧 ap.error（退出码 2）。"""
    return {"rc": 2, "out": "", "err": "", "usage": msg}


def borrow_text(b: dict | None) -> str:
    """借来的主机那一句（labmon host list、labmon borrow 列表、labmon status 的主机行共用）。"""
    if not b:
        return ""
    if b.get("swap"):
        head = "换给自己借来的"
    else:
        who = f"借 {b['holder']}" if b.get("holder") else "借用主机"
        head = f"{who}（{fmt_time(b['since'])} 起）" if b.get("since") else who
    return head + (f"，约定 {fmt_time(b['until'])} 还" if b.get("until") else "") \
        + (f"，只给 {'、'.join(b['for'])} 用" if b.get("for") else "")


def unknown_project(pid: str, *, require: bool = False) -> str | None:
    """项目 id 不是看板上的（worker 按字符串比，写错了指令静默不生效）：返回说明；旧的调度命令在看板没项目时也能用，登记要求目标存在。"""
    if pid in PJ.archived():
        return f"项目 {pid} 已归档：先 labmon project restore {pid}"
    ids = PJ.project_ids()
    if pid not in ids and (require or ids):
        known = f"（有：{'、'.join(ids)}）" if ids else ""
        return f"看板上没有项目 {pid}{known}：用 monitor.toml 里的 id"
    return None


def _clean_gpu_name(name: str) -> str:
    s = " ".join(str(name or "").split())
    for pfx in ("NVIDIA ", "Tesla ", "GeForce "):
        if s.startswith(pfx):
            s = s[len(pfx):]
    return s or "GPU"


def _gpus_summary(gpus: list[dict] | None, *, info: dict | None = None,
                  spec: str | None = None, accel: str | None = None) -> str:
    """统一单表「卡」列文字汇总（主机、算力池与在线临时实例共用）。"""
    if isinstance(gpus, list) and gpus:
        counts: dict[str, int] = {}
        for g in gpus:
            if not isinstance(g, dict):
                continue
            nm = _clean_gpu_name(str(g.get("name") or ""))
            counts[nm] = counts.get(nm, 0) + 1
        if counts:
            return "+".join(f"{cnt}×{nm}" for nm, cnt in counts.items())
    if spec:
        return str(spec).strip()
    if accel:
        return str(accel).strip()
    if isinstance(gpus, list) and not gpus and isinstance(info, dict) and info:
        return "纯 CPU"
    return "-"


def _host_state_text(raw: dict, se: dict | None) -> str:
    if raw.get("returned"):
        return f"已归还 {raw['returned']}"
    if not isinstance(se, dict):
        return "在用"
    op_label = str(se.get("op_label") or "").strip()
    op_kind = str(se.get("op_kind") or "").strip()
    h_state = (se.get("health") or {}).get("state") if isinstance(se.get("health"), dict) else None
    if op_label:
        return op_label if op_label.endswith("中") else f"{op_label}中"
    if op_kind:
        return f"{op_kind}中"
    if h_state == "renew":
        return "续租中"
    if se.get("error"):
        return "离线"
    if not worker_on(se):
        return "worker 未运行"
    st = se.get("status") if isinstance(se.get("status"), dict) else {}
    if any(isinstance(o, dict) and o.get("kind") == "drain" for o in (st.get("overrides") or ())):
        return "排空中"
    return "在线"


def _ephemeral_state_text(e: dict) -> str:
    if e.get("want_stop"):
        return "停止中"
    ec = caps_of_entry(e)
    if ec.runner == "worker":
        if not worker_on(e):
            return "在线 · worker 未运行"
        st = e.get("status") if isinstance(e.get("status"), dict) else {}
        if any(isinstance(o, dict) and o.get("kind") == "drain" for o in (st.get("overrides") or ())):
            return "在线 · 排空中"
    ph = str(e.get("phase") or "").strip().lower()
    if ph == "staging":
        return "在线 · 准备中"
    if ph == "grace":
        return "在线 · 保修期"
    if ph == "handover":
        return "在线 · 待交棒"
    return "在线"


def _ephemeral_host_rows(who: U.Ident | None, snap_raw: dict, project: str | None = None) -> list[dict]:
    """将当前用户可见的在线临时实例快照转为 GET /api/hosts 的 ephemeral_hosts 列表（不依赖 hosts.toml）。"""
    eph_out: list[dict] = []
    for e in U.visible_ephemeral(who, snap_raw, project=project):
        ec = caps_of_entry(e)
        ert = host_runtime(e)
        e_info = (e.get("status") or {}).get("info") if isinstance(e.get("status"), dict) else None
        e_gpus = e_info.get("gpus") if isinstance(e_info, dict) else None
        eph_out.append({
            "id": str(e["id"]),
            "label": e.get("label") or str(e["id"]),
            "project": e.get("project"),
            "spec": e.get("spec") or "",
            "accel": e.get("accel") or "",
            "phase": e.get("phase"),
            "ttl_end": e.get("ttl_end"),
            "cu_rate": e.get("cu_rate"),
            "caps": e["caps"] if isinstance(e.get("caps"), dict) else caps_to_dict(ec),
            "tags": list(e["tags"]) if isinstance(e.get("tags"), list) else host_tags(ec, runtime=ert),
            "state_text": _ephemeral_state_text(e),
            "gpus_text": _gpus_summary(e_gpus, info=e_info, spec=e.get("spec"), accel=e.get("accel")),
        })
    return eph_out


def hosts(who: U.Ident | None = None, project: str | None = None) -> dict:
    """GET /api/hosts：用户级主机清单里的主机（labmon host list、labmon borrow 不给参数时列）。没有清单时 missing 是它的路径。
    传了 project 时经唯一三层求值 projects.compute_scope(project, who=who) 过滤为该项目当前可用主机、共有算力池与借用机，并附 compute_scope 摘要（#357）。
    管理员（或 who=None）默认排除他人私有的 member_auto 主机及其 home_with 引用（#236）；普通用户交由 serve.py 按 access 筛选本人可用主机（含本人 member_auto）。
    worker_home 已补缺省值；home_with 是与它共用 worker_home 的别的在用主机（config.home_peers，#35 A；已归还或独立机为 []）。
    每台主机附带服务端唯一实现 caps / tags（caps.host_tags）与实时状态/卡汇总；顶层 ephemeral_hosts 列出当前用户可见的在线临时实例（不依赖 hosts.toml，#690 U9 / S4）。
    同时返回分类字段与托管公钥指纹（绝不返回私钥路径或原文）。"""
    snap_raw = snapshot() or {}
    eph_out = _ephemeral_host_rows(who, snap_raw, project=project)
    hf = hosts_file()
    if not hf.exists():
        res = {"missing": str(hf), "hosts": [], "pools": [], "ephemeral_hosts": eph_out}
        if project:
            res["project"] = project
            res["compute_scope"] = PJ.compute_view(project, who=who, hosts=[], pool_map={})
        return res
    keys = ("id", "returned", "ssh", "port", "label", "borrow", "owner", "lease_until", "python",
            "cpu_quota", "mem_quota_gb", "vram_quota_gb", "mps_vram_gb", "allow_shared_gpu", "allow_outside_root")
    filter_other = who is None or who.role == "admin"
    act_all = active_hosts()
    act = own_hosts(who, hosts=act_all) if filter_other else act_all
    full = {str(h["id"]): h for h in all_hosts()}
    try:
        pm = pools()
    except ConfigError:
        pm = {}
    scope = PJ.compute_scope(project, who=who, hosts=act_all, pool_map=pm) if project else None
    if scope is not None:
        act = [h for h in act if str(h.get("id")) in scope["hosts"]]
    snap_hosts = {str(e["id"]): e for e in snap_raw.get("hosts") or [] if isinstance(e, dict) and e.get("id")}
    from . import exthost as EH
    out = []
    for raw in user_hosts():
        if filter_other and is_other_private_host(raw, who):
            continue
        hid = str(raw.get("id"))
        if scope is not None and (raw.get("returned") or hid not in scope["hosts"]):
            continue
        h = full.get(hid) or raw
        tr = host_transport(h)
        sk = None if tr == "agent" else host_ssh_key(h)
        can_mgr = U.can_manage_host(who, h)
        fp = None
        if can_mgr and tr != "agent" and sk == "managed":
            try:
                info = PF.ssh_key_info(h.get("owner"), hid)
                fp = info.get("fingerprint") if info else None
            except PF.PlatformError:
                fp = None
        hp = host_pool(hid, pm)
        se = snap_hosts.get(hid)
        le = None if raw.get("returned") else ((se.get("lease_end") if se else None) or _lease_end(None, h.get("lease_days"), h.get("lease_until")))
        hc = host_caps(h, pool_map=pm)
        hrt = host_runtime(se)
        borrow_cfg = h.get("borrow") if isinstance(h.get("borrow"), dict) else None
        if raw.get("returned"):
            h_tags: list[dict] = []
        elif isinstance(se, dict) and isinstance(se.get("tags"), list):
            h_tags = list(se["tags"])
        else:
            h_tags = host_tags(
                hc,
                runtime=hrt,
                pool_label=(hp["label"] if hp else None),
                holder=(borrow_cfg.get("holder") if borrow_cfg else None),
            )
        se_info = ((se or {}).get("status") or {}).get("info") if isinstance(se, dict) else None
        se_gpus = se_info.get("gpus") if isinstance(se_info, dict) else None
        row = {
            **{k: raw.get(k) for k in keys},
            "transport": tr,
            "lease_end": le,
            "worker_home": h.get("worker_home"),
            "data_root": h.get("data_root"),
            "local_dir": h.get("local_dir"),
            "disk_warn_gb": h.get("disk_warn_gb"),
            "disk_stop_gb": h.get("disk_stop_gb"),
            "disk_quota_gb": h.get("disk_quota_gb"),
            "platform_kind": host_platform(h),
            "share": host_share(h),
            "standalone": hc.home[0] == "local",
            "host_kind": host_kind(h),
            "shared_count": len(host_shared_users(h)),
            "ssh_key_mode": sk,
            "ssh_key_fp": fp,
            "home_with": [x for x in home_peers(hid, act) if x != hid],
            "pool_id": hp["id"] if hp else None,
            "pool_host_id": hp["host_id"] if hp else None,
            "pool_exclusive": bool(hp["exclusive"]) if hp else False,
            "caps": caps_to_dict(hc),
            "tags": h_tags,
            "state_text": _host_state_text(raw, se),
            "gpus_text": "-" if raw.get("returned") else _gpus_summary(se_gpus, info=se_info),
        }
        if can_mgr:
            row["users"] = list(raw.get("users") or []) if isinstance(raw.get("users"), list) else []
            if hc.home[0] == "local":
                act_map = EH.host_user_activity(hid, snap=snap_raw)
                if act_map:
                    row["user_activity"] = act_map
        if who is not None and who.role != "admin" and isinstance(row.get("borrow"), dict):
            row["borrow"] = {k: row["borrow"][k] for k in U.SELF_BORROW_KEYS if k in row["borrow"]} or None
        if tr == "agent":
            row["agent"] = AG.host_runtime_view(hid)
        out.append(row)

    def _pool_data_root(p: dict) -> str | None:
        for hid in list(p.get("active_hosts") or []) + list(p.get("hosts") or []):
            hc_p = full.get(str(hid))
            if hc_p and hc_p.get("data_root"):
                return str(hc_p["data_root"])
        return None

    def _pool_row(p: dict) -> dict:
        act_ids = [str(x) for x in (p.get("active_hosts") or [])]
        online_cnt = 0
        all_gpus: list[dict] = []
        has_snap = False
        for pid_h in act_ids:
            se_p = snap_hosts.get(pid_h)
            if isinstance(se_p, dict):
                has_snap = True
                if not se_p.get("error") and worker_on(se_p):
                    online_cnt += 1
                    p_info = (se_p.get("status") or {}).get("info")
                    if isinstance(p_info, dict) and isinstance(p_info.get("gpus"), list):
                        all_gpus.extend(p_info["gpus"])
        if not act_ids:
            p_state = "暂无在用主机"
        elif has_snap:
            p_state = f"{online_cnt}/{len(act_ids)} 在线"
        else:
            p_state = f"{len(act_ids)} 台在用"
        p_tags = [{"k": "pool", "text": "共有池·独占" if p["exclusive"] else "共有池·开放"}]
        return {
            "id": p["id"], "host_id": p["host_id"], "label": p["label"], "hosts": p["hosts"],
            "active_hosts": p["active_hosts"], "exclusive": p["exclusive"], "worker_home": p["worker_home"],
            "data_root": _pool_data_root(p), "user_root": QCTL.user_root_prefix_for(who, pool_cfg=p)[0],
            "online_hosts": online_cnt,
            "state_text": p_state,
            "gpus_text": _gpus_summary(all_gpus) if all_gpus else "-",
            "tags": p_tags,
        }

    p_out = [_pool_row(p) for p in pm.values() if scope is None or p["id"] in scope["pools"]]

    res = {"missing": None, "hosts": out, "pools": p_out, "ephemeral_hosts": eph_out}
    if scope is not None:
        res["project"] = project
        res["compute_scope"] = PJ.compute_view(project, who=who, hosts=act_all, pool_map=pm)
    return res


def host(sub: str, target: str, at: float | None = None, now: bool = False, *, who: U.Ident | None = None) -> dict:
    """labmon host return|restore：标记已归还、恢复在用。归还后各项目的看板不再连接它，下一轮采集自动生效。
    直接借来的组内服务器（borrow.py）：return 是要还（不再放新任务，跑完自动归还），restore 是还掉之前撤销（已经还了的再借用 labmon borrow）。
    at：归还时刻（epoch 秒，客户端解析；缺省现在），清单里写带年份的绝对时刻。"""
    o = Out()
    if sub not in ("return", "restore") or not target:
        return usage("用法：labmon host list | labmon host return <id> [--at 时间 | --now] | labmon host restore <id>（借来的：撤销跑完就还）")
    h = next((x for x in user_hosts() if str(x.get("id")) == target), None)
    if who is not None and h is not None and not U.can_manage_host(who, h):
        raise U.Denied(403, f"主机 {target} 是他人的个人主机，仅归机主本人独占管理")
    try:
        if h and h.get("borrow") and not h["borrow"].get("swap"):
            if sub == "restore":                       # 借来的：撤销跑完就还（已经还了的要再借）
                o.p("[labmon] " + B.cancel_return(target))
                return o.done(0)
            e = next((x for x in snapshot().get("hosts", []) if x["id"] == target), {})
            o.p("[labmon] " + B.request_return(target, now, ((e.get("status") or {}).get("running"))))
            return o.done(0)
        when = fmt_time(at or time.time(), year=True) if sub == "return" else None
        p = set_returned(target, when)
    except ConfigError as e:
        o.err(f"[labmon] {e}")
        return o.done(3)
    o.p(f"[labmon] {p}：主机 {target} " + (f"标为已归还（{when}），不再连接" if when else "恢复在用"))
    return o.done(0)


def borrow(sid: str, until: float | None, projects: str | None, holder: str | None, away: bool, *, account: str | None = None) -> dict:
    """labmon borrow <id>：组内服务器直接借（拉起 worker），或换给自己借来的自用主机（只记约定时间）。"""
    o = Out()
    try:
        if any(s["id"] == sid for s in (F.conf() or {}).get("servers", [])):
            o.p("[labmon] " + B.begin(sid, until, projects, light=True, away=away, account=account, src="命令行 labmon borrow"))     # 命令行等于页面上缺省勾着「对方在轻用」
        elif any(str(h.get("id")) == sid and not h.get("returned") for h in user_hosts()):
            if away:
                raise ConfigError(f"{sid} 是自用主机（换给自己借来的）：--away 只用于直接借的组内服务器")
            o.p("[labmon] " + B.set_swap(sid, until, holder))
        else:
            raise ConfigError(f"组内服务器与在用主机里都没有 {sid}")
    except ConfigError as e:
        o.err(f"[labmon] {e}")
        return o.done(3)
    return o.done(0)


def _filter_override_out(text: str, target: str) -> str:
    """普通用户单机 override 回显脱敏兜底（#444）：仅保留当前 target 项目的生效指令，兼容未升级旧 worker。"""
    s = (text or "").strip()
    if not s.startswith("生效中："):
        return s
    body = s[len("生效中："):]
    if not body or body == "无":
        return "生效中：无"
    prefixes = (f"暂停 {target}，", f"优先 {target}，")
    kept = [part for part in body.split("；") if part.startswith(prefixes)]
    return "生效中：" + ("；".join(kept) or "无")


def _worker_status_text(hid: str, snap: dict | None, projects: set[str], now: float | None = None) -> str:
    """普通用户查看具体单机 `labmon worker status <主机>` 的脱敏视图（#444）：
    从全局快照取状态并复用唯一实现 `worker.cli.format_status(..., projects=projects)`。"""
    snap = snap or {}
    e = next((x for x in snap.get("hosts") or [] if str(x.get("id")) == str(hid) and caps_of_entry(x).runner == "worker"), None)
    if e is None:
        return f"worker：暂无快照状态（主机 {hid} 等待看板采集）\n"
    if e.get("error"):
        return f"worker：连不上（{e['error']}）\n"
    return format_status(e.get("status") or {}, up=worker_on(e), projects=projects, now=now)   # 慢的（#599）进程在：写运行中，状态时刻看得出旧


def controllable_hosts_for_project(who: U.Ident | None, project: str, *, may=None) -> list[dict]:
    """返回 who 可对项目 project 下发即时控制或历史水印的全部活跃主机（常驻 own_hosts + 该项目在线临时 Agent，唯一实现，#739）。"""
    from . import ephemeral as EP
    own_p = (U.admin_projects(who) if who.role == "admin" else U.access(who).projects) if who is not None else None
    seen: set[str] = set()
    out: list[dict] = []
    for h in list(own_hosts(who)) + EP.active_agent_hosts():
        hid = str(h.get("id") or "")
        if not hid or hid in seen:
            continue
        seen.add(hid)
        if may is not None:
            if not may(hid):
                continue
        elif who is not None and who.role != "admin" and not U.may_host(who, hid):
            continue
        if not U.can_host_project(who, h, project, own_projs=own_p):
            continue
        out.append(h)
    return out


def override(verb: str, target: str, host_ids: list[str] | None, until: float | None, now: bool, immediate_hosts: list[str] | None = None,
             by: str | None = None, check=None, own: bool = False, who: U.Ident | None = None) -> dict:
    """labmon pause|resume|focus|unfocus|drain|undrain：项目的不带 --host 记在主机清单（所有主机，含之后加入的，#96），带 --host 的、drain 与 --now
    经 workerctl.override_each 下给那几台。每台一行：worker 打印的“生效中：…”，或 ssh 连不上的原因。
    by：谁下的（项目级暂停记进主机清单 [sched.pause_by]，#16；带 --host 的暂停、优先记进那几台指令的 by，#27）。
    check(主机或 None)：暂停写之前核能不能动（users.need_pause，不行抛 users.Denied）：项目级的在主机清单的锁里核一次（None），带 --host 的逐台核，都过了才写。
    own：普通用户（#27）：带 --host 的暂停另带 expect_by，worker 在锁里再核一次那台的现状（看板按快照核，快照可能晚一轮）。"""
    o = Out()
    action, kind = OVR[verb]
    try:
        with HOSTS_LOCK if kind != "drain" else nullcontext():
            if kind == "drain":
                if host_ids:
                    return usage("drain / undrain 的主机写在位置参数上（labmon drain 29），不用 --host")
                if why := U.check_host_feature(target, "pause", who=who):
                    o.err(f"[labmon] {why}")
                    return o.done(2)
                if who is not None:
                    U.need_host_manage(who, target)
                hs, tgt = [target], None
            else:
                if host_ids:
                    for h in host_ids:
                        if not is_entry(h) and (why := U.check_host_feature(h, "pause", who=who)):
                            o.err(f"[labmon] {why}")
                            return o.done(2)
                exp_ids = expand_pool_hosts(host_ids, who=who) if host_ids else None
                if who is not None and exp_ids:
                    for h in exp_ids:
                        U.need_host(who, h)
                        U.need_host_project(who, h, target)
                if exp_ids:
                    hs = exp_ids
                else:
                    hs = [str(h["id"]) for h in controllable_hosts_for_project(who, target)]
                tgt = target
                if action == "add" and (bad := unknown_project(tgt, require=True)):
                    o.err(f"[labmon] {bad}")
                    return o.done(3)
            if kind != "drain" and not host_ids:      # 项目级设置随 sched.json 发给各主机
                if check is not None:
                    check(None)
                o.p("[labmon] " + set_sched_ovr(kind, tgt, action == "add", until if action == "add" else None, by=by))
                if not (now and kind == "pause" and action == "add"):
                    return o.done(0)
                imm = hs if immediate_hosts is None else ([x for x in immediate_hosts if x in set(hs)] if who is not None else immediate_hosts)
                rs = W.override_each("add", "pause", tgt, imm, None, True, once=True)
            else:
                if kind != "drain" and check is not None:
                    for h in hs:
                        check(h)
                rs = W.override_each(action, kind, tgt, hs, until, now, by=by if kind in ("pause", "focus") else None,
                                     expect_by=by if own and kind == "pause" else None)
    except ConfigError as e:
        o.err(f"[labmon] {e}")
        return o.done(3)
    host_by_id = {str(h["id"]): h for h in all_hosts()} if (who is not None and not own) else {}
    rc = 0
    for r in rs:
        text = r["out"].strip()
        if (own or U.is_non_owner_personal(who, host_by_id.get(str(r["host"])))) and r["rc"] == 0 and tgt:
            text = _filter_override_out(text, tgt)
        o.p(f"[{r['host']}] {text or ('完成' if r['rc'] == 0 else '退出码 %d' % r['rc'])}")
        rc |= r["rc"]
    return o.done(rc)


def worker(sub: str, hid: str, rest: list[str], gpus: str | None = None, project: str | None = None, stop: str | None = None, own: bool = False,
           lst: bool = False, may=None, who: U.Ident | None = None, *,
           par=None, cache: bool = False, scratch: bool = False, dry_run: bool = False, yes: bool = False) -> dict:
    """labmon worker start|stop|status|add|rm|limit|fit|clean：经 workerctl.run_out 一次 ssh；输出是 worker 打印的原文。
    status 成功时末尾补一行与这台共用 worker 目录的在用主机（home_text，#35 A）；may：普通用户能用哪台（None 不限），只列他能用的。
    hid 是共有池入口（pool 或 pool:<id>，#212）时支持 add、rm、status、fit --list、clean（单池时 pool 自动指向该池）；
    rm 在清单此刻登记的地方撤（pool.locate）；hid 是域 domain（#671 B4）时只支持 add、rm，都在项目的域盘上做（pool.domain_home：已有登记就是那块盘），
    rm 不带 --project 时按看板上这条登记的项目定；独占共有池（exclusive=true）内的单台常驻主机禁止直接 worker add。
    fit --list（lst）：看与这台共用 worker 目录的在用主机（config.home_peers；池入口展开池内在用主机），在这台上读它们的状态（#35 B）。
    clean（#114、#535）：仅清理 <LABMON_LOCAL>/{cache,jobs} 自管缓存与已结束单格临时，默认 --dry-run，显式 --yes 才删，绝不触碰 projects/ 产物；
    共有池入口按在线在用主机逐台执行并汇总输出，普通用户必须指定本人名下 --project。"""
    if sub not in WORKER_ACTS or not hid:
        return usage(f"不认识的 worker 动作 {sub}")
    par_val: int | None = None
    if par is not None:
        if sub != "add":
            return usage("--par 只用于 worker add")
        try:
            par_val = QCTL.validate_par(par)
        except QCTL.QueueError as e:
            return usage(e.msg)
    rm_home: str | None = None          # 经哪个 worker_home 代办（rm 已归还主机与池入口的登记、域的 add 与 rm）
    non_owner_personal = False
    try:
        if hid == DOMAIN:
            if sub not in ("add", "rm"):
                return usage(f"域 {DOMAIN} 只支持 worker add / rm（清单状态看 labmon queue ls {DOMAIN} --project <项目>）")
            if sub == "add" and not project:
                return usage(f"登记到域 {DOMAIN} 要带 --project <项目>：清单登记在这个项目所在的共享盘上，由它可用算力里那几台逐行认领")
            if len(rest) == 2:
                # 一个项目的域只在一块盘上（pool.domain_home）：add 新登记只落在那块盘，rm 撤那块盘上的；rm 没带 --project 按看板上这条域登记的项目定
                pj, sn = project, snapshot()
                if not pj:
                    ps = U.reg_projects(sn, rest[0], rest[1], DOMAIN) - {None, ""}
                    if len(ps) != 1:
                        raise ConfigError(f"域 {DOMAIN} 下" + (f"清单 {rest[0]}/{rest[1]} 登记在几个项目名下（{'、'.join(sorted(ps))}）" if ps
                                                               else f"看板上没有清单 {rest[0]}/{rest[1]} 的登记") + "：带上 --project <项目>")
                    pj = next(iter(ps))
                rm_home = P.domain_home(pj, new=sub == "add", root=rest[0], jobs=rest[1], snap=sn)
        elif is_entry(hid):
            if sub not in ("add", "rm", "status", "fit", "clean"):
                return usage(f"算力池入口只支持 worker add / rm / status / fit --list / clean（不支持 worker {sub}）")
            pcfg, res_err = None, None
            try:
                pcfg = resolve_pool(hid, who=who)
            except ConfigError as e:
                if sub != "rm":
                    raise
                res_err = e
            if pcfg is None:
                if sub == "rm" and len(rest) == 2:
                    pid = pool_id_of(hid)
                    target_h = P.locate(rest[0], rest[1], pid=pid)
                    rm_home = P.reg_home(target_h, rest[0], rest[1])
                    if res_err is not None and not rm_home and is_pool_id(target_h):
                        raise res_err
                    hid = target_h
                elif res_err is not None:
                    raise res_err
                elif who is not None and who.role != "admin":
                    return {"rc": 3, "out": "", "err": f"[labmon] 你没有使用算力池 {hid} 的权限或尚未配置可用算力池\n"}
                else:
                    return {"rc": 3, "out": "", "err": "[labmon] 主机清单（hosts.toml）尚未配置共有型算力池（[pools.<id>]）\n"}
            else:
                if sub == "status":
                    projs = (U.access(who).projects if own else U.admin_projects(who)) if who else None
                    return {"rc": 0, "out": P.status_text(pcfg, snapshot(), own=own, projects=projs), "err": ""}
                if sub == "clean":
                    if rest:
                        return usage("worker clean 不接受额外位置参数：labmon worker clean <主机|pool[:<池id>]> [--project <项目 id>] [--cache] [--scratch] [--yes]")
                    proj = (project or "").strip() or None
                    if own or (who is not None and who.role != "admin"):
                        if not proj:
                            raise U.Denied(403, "普通用户运行 worker clean 必须通过 --project 指定自己的项目")
                        if who is not None:
                            U.need_project(who, proj)
                    active = [str(x) for x in (pcfg.get("active_hosts") or []) if may is None or may(str(x))]
                    if not active:
                        return {"rc": 3, "out": "", "err": f"[labmon] 算力池「{pcfg['label']}」（{pcfg['host_id']}）目前没有可用的在用主机\n"}
                    yes_eff = bool(yes and not dry_run)
                    if yes_eff:
                        LS.need("worker clean")
                    snap_hosts = {str(e.get("id")): e for e in (snapshot() or {}).get("hosts") or []}
                    cands = sorted(
                        active,
                        key=lambda h: 0 if (snap_hosts.get(h) and not snap_hosts[h].get("error") and snap_hosts[h].get("worker_up")) else 1,
                    )
                    lines, fail_rcs, ok_cnt = [], [], 0
                    for via in cands:
                        h_rc, h_out = W.run_out(
                            "clean", via, [], project=proj,
                            cache=cache, scratch=scratch, dry_run=dry_run, yes=yes_eff,
                        )
                        body = (h_out or "").strip()
                        if h_rc == 0:
                            ok_cnt += 1
                            lines.append(f"[{via}] {body or '完成'}")
                        elif h_rc == 255:
                            fail_rcs.append(h_rc)
                            lines.append(f"[{via}] 不可达，已跳过（{body or '主机不可达'}）")
                        else:
                            fail_rcs.append(h_rc)
                            lines.append(f"[{via}] 清理失败（退出码 {h_rc}）：{body or f'退出码 {h_rc}'}")
                    non_unreach = [x for x in fail_rcs if x != 255]
                    rc = (fail_rcs[0] if fail_rcs else 3) if ok_cnt == 0 else (non_unreach[0] if non_unreach else 0)
                    return {"rc": rc, "out": ("\n".join(lines) + "\n") if lines else "", "err": ""}
                if sub == "fit":
                    if not lst:
                        return usage(f"算力池评估请用：labmon worker fit {pcfg['host_id']} ROOT JOBS --list --project <项目>")
                    if not pcfg["active_hosts"]:
                        return {"rc": 3, "out": "", "err": f"[labmon] 算力池「{pcfg['label']}」（{pcfg['host_id']}）目前没有在用主机\n"}
                    if project and (reason := unknown_project(project, require=False)):
                        return usage(reason)
                    # 优先选全局快照里在线且 worker 运行中的池主机；仅 SSH 不可达（rc == 255）时回退其余在用主机，业务错立即返回
                    snap_hosts = {e.get("id"): e for e in (snapshot() or {}).get("hosts") or []}
                    cands = sorted(
                        pcfg["active_hosts"],
                        key=lambda h: 0 if (snap_hosts.get(h) and not snap_hosts[h].get("error") and snap_hosts[h].get("worker_up")) else 1,
                    )
                    hosts_arg = ",".join(pcfg["active_hosts"])
                    fit_fence: dict = {}
                    if len(rest) == 2:
                        QCTL.check_queue_path(rest[0], rest[1])
                        QCTL.check_user_root_fence(who, rest[0], pcfg)
                        uf, _, uf_child = QCTL.user_root_prefix_for(who, pool_cfg=pcfg)
                        if uf:
                            fit_fence = {"user_fence": uf, "user_fence_child": uf_child}
                    rc, out = 3, ""
                    for via in cands:
                        rc, out = W.run_out("fit", via, rest, project=project, list=True, hosts=hosts_arg, **fit_fence)
                        if rc != 255:
                            break
                    return {"rc": rc, "out": out, "err": ""}
                if sub == "rm" and len(rest) == 2:
                    hid = P.locate(rest[0], rest[1], pid=pcfg["id"])
                    rm_home = P.reg_home(hid, rest[0], rest[1]) or (pcfg.get("worker_home") if hid == pcfg["host_id"] else None)
                else:
                    hid = pcfg["host_id"]
        else:
            feat = "worker_ctrl" if sub in ("start", "stop", "limit") else "queue"
            if why := U.check_host_feature(hid, feat, who=who):
                return {"rc": 2, "out": "", "err": f"[labmon] {why}\n"}
            hc_any = next((h for h in all_hosts() if str(h["id"]) == str(hid)), None)
            if who is not None and is_other_private_host(hc_any, who):
                return {"rc": 2, "out": "",
                        "err": f"[labmon] 主机 {hid} 是他人的个人私有主机，仅归机主本人独占使用\n"}
            non_owner_personal = U.is_non_owner_personal(who, hc_any)
            if sub in ("start", "stop", "limit") and who is not None and hc_any is not None and not U.can_manage_host(who, hc_any):
                return {"rc": 2, "out": "",
                        "err": f"[labmon] 主机 {hid} 是他人的个人主机，仅归机主本人独占管理\n"}
            if sub == "status" and (own or non_owner_personal):
                projs = (U.access(who).projects if own else U.admin_projects(who)) if who else set()
                out = _worker_status_text(hid, snapshot(), projs)
                extra = home_text(hid, may, who=who)
                if extra:
                    out = out.rstrip("\n") + "\n" + extra
                return {"rc": 0, "out": out, "err": ""}
            if sub == "add":
                if ep := P.exclusive_pool(hid):
                    return {"rc": 2, "out": "",
                            "err": f"[labmon] 主机 {hid} 属于独占共有算力池「{ep['label']}」（{ep['host_id']}），禁止直接登记到单台；"
                                   f"请改用：labmon worker add {ep['host_id']} ROOT JOBS --project <项目>"
                                   "（如需允许直投，在 hosts.toml 对应池下设 exclusive = false）\n"}
                hc = next((h for h in active_hosts() if str(h["id"]) == str(hid)), None)
                if hc and is_other_private_host(hc, who):
                    holder = hc.get("member_holder") or host_owner(hc) or "他人"
                    return {"rc": 2, "out": "",
                            "err": f"[labmon] 主机 {hid} 是 {holder} 的个人私有主机，不能给他人项目使用\n"}
                if hc and is_personal_host(hc) and project:
                    from . import overview as O
                    allowed = O._host_allowed_projects(hc)
                    if allowed is not None and project not in allowed:
                        return {"rc": 2, "out": "",
                                "err": f"[labmon] 主机 {hid} 仅限机主及已授权成员名下的项目使用，不能登记项目 {project}\n"}
        if sub == "add" and project:
            if err := PJ.check_compute_target(project, hid, who=who):
                return {"rc": 2, "out": "", "err": f"[labmon] {err}\n"}
        add_fence: dict = {}
        add_pool, add_host_cfg = None, None
        if (sub == "add" or (sub == "fit" and lst)) and len(rest) == 2:
            QCTL.check_queue_path(rest[0], rest[1])
            target_pool = QCTL.pool_for_target(hid, who=who)
            if sub == "add" and project:
                if hid == DOMAIN:
                    t_home, t_sa = rm_home, False
                elif target_pool and (is_entry(hid)):
                    add_pool = target_pool
                    t_home, t_sa = target_pool.get("worker_home"), False
                else:
                    add_host_cfg = next((h for h in all_hosts() if str(h.get("id")) == str(hid)), None) or EP.active_agent_host(str(hid))
                    t_home = add_host_cfg.get("worker_home") if add_host_cfg else None
                    t_sa = bool(add_host_cfg and host_caps(add_host_cfg).home[0] != "shared")
                QCTL.check_cross_project(rest[0], rest[1], project, snapshot(), home=t_home, host=hid, standalone=t_sa)
            QCTL.check_user_root_fence(who, rest[0], target_pool, hid=hid, project=project)
            uf, _, uf_child = QCTL.user_root_prefix_for(who, pool_cfg=target_pool, hid=hid, project=project)
            if uf:
                add_fence = {"user_fence": uf, "user_fence_child": uf_child}
        par_snap: dict | None = None
        with PJ._reg_locked() if sub == "add" else nullcontext():
            if project and sub not in ("rm", "clean") and (reason := unknown_project(project, require=sub == "add")):
                return usage(reason)
            peer_pool = [h for h in active_hosts() if str(h["id"]) == str(hid) or not is_other_private_host(h, who)] if (who is None or who.role == "admin") else None
            fl = {"list": True, "hosts": ",".join(h for h in home_peers(hid, peer_pool) if h == hid or may is None or may(h))} if lst and sub == "fit" else {}
            cl = {"cache": cache, "scratch": scratch, "dry_run": dry_run, "yes": yes} if sub == "clean" else {}
            rc, out = W.run_out(sub, hid, rest, gpus, project=project if sub != "rm" else None, stop=stop,
                                **({"who": who} if who is not None and (sub == "add" or (sub == "fit" and lst)) else {}),
                                **({"home": rm_home} if rm_home else {}),
                                **({"expect_project": project} if (own or non_owner_personal) and sub in ("add", "rm") and project else {}),
                                **fl, **cl, **add_fence)
            if sub == "add" and rc != 0:
                QCTL.raise_add_conflict(out)
            if sub == "add" and rc == 0 and len(rest) == 2 and project:
                dom = hid == DOMAIN
                want_pool = add_pool is not None or dom
                if par_val is not None:
                    sn0 = snapshot()
                    par_snap = {
                        **(sn0 if isinstance(sn0, dict) else {}),
                        "regs": [{**x, "queues": list(x.get("queues") or [])} if isinstance(x, dict) else x
                                 for x in (sn0 or {}).get("regs") or []],
                    }
                QCTL.record_reg(
                    par_snap,
                    host=hid,
                    root=rest[0],
                    jobs=rest[1],
                    project=project,
                    home=(rm_home if dom else add_pool.get("worker_home") if add_pool else (add_host_cfg.get("worker_home") if add_host_cfg else None)),
                    standalone=False if want_pool else bool(add_host_cfg and host_caps(add_host_cfg).home[0] != "shared"),
                    label=(DOMAIN_LABEL if dom else add_pool["label"] if add_pool else ((add_host_cfg.get("label") if add_host_cfg else None) or hid)),
                    is_pool=want_pool,
                    pool_id=(DOMAIN if dom else add_pool["id"] if add_pool else None),
                    platform_pool=(None if want_pool else (add_host_cfg.get("platform_pool") if add_host_cfg else None)),
                    stop=stop,
                )
        if sub == "add" and rc == 0 and len(rest) == 2 and project and par_val is not None:
            try:
                par_res = QCTL.set_par(who, project, hid, rest[1], par_val, root=rest[0], snap=par_snap)
            except QCTL.QueueError as e:
                return {
                    "rc": 2 if e.code == 400 else 3,
                    "out": out,
                    "err": f"[labmon] 清单已登记，但设置 --par {par_val} 失败（原清单未修改）：{e.msg}\n",
                }
            if par_res.get("out"):
                out = out.rstrip("\n") + "\n" + par_res["out"]
    except ConfigError as e:
        return {"rc": 3, "out": "", "err": f"[labmon] {e}\n"}
    extra = home_text(hid, may, who=who) if sub == "status" and rc == 0 else ""
    if extra:
        out = out.rstrip("\n") + "\n" + extra
    return {"rc": rc, "out": out, "err": ""}


def reset_hist(hid: str, project: str | None, tag: str | None = None, name: str | None = None, *,
               all_tags: bool = False, may=None, who: U.Ident | None = None) -> dict:
    """labmon worker reset-hist <主机|pool|pool:<id>|all> --project <项目> (--tag <tag> | --name <任务名或前缀> | --all-tags)（#300/#784）：
    向目标主机所在的 worker_home 写入轻量历史峰值水印（绝不删 usage.jsonl、不影响时间线与 share.use），
    同一共享盘只写一次，同步记入看板本机副本与操作日志并返回中文回执。"""
    o = Out()
    proj = (project or "").strip()
    tg = (tag or "").strip() or None
    nm = (name or "").strip() or None
    all_tags = bool(all_tags)
    if not hid or not proj:
        return usage("用法：labmon worker reset-hist <主机|pool|all> --project <项目 id> (--tag <tag> | --name <任务名或前缀> | --all-tags)")
    if all_tags and (tg or nm):
        return usage("worker reset-hist 的 --all-tags 与 --tag / --name 互斥，请勿同时指定")
    if not all_tags and not tg and not nm:
        return usage("worker reset-hist 需要指定 --tag、--name 或 --all-tags（防止误清全项目历史）")
    if bad := unknown_project(proj, require=True):
        o.err(f"[labmon] {bad}")
        return o.done(3)
    try:
        if hid == "all":
            cands = [h for h in own_hosts(who) if may is None or may(str(h["id"]))]
            targets = controllable_hosts_for_project(who, proj, may=may)
            if not targets:
                if cands:
                    raise U.Denied(403, "在他人共享的个人主机上只能操作你自己名下的项目")
                o.err("[labmon] 没有可用的在用主机可写入历史峰值水印")
                return o.done(3)
        elif is_entry(hid):
            pcfg = resolve_pool(hid, who=who)
            if pcfg is None:
                if who is not None and who.role != "admin":
                    o.err(f"[labmon] 你没有使用算力池 {hid} 的权限或尚未配置可用算力池")
                else:
                    o.err("[labmon] 主机清单（hosts.toml）尚未配置共有型算力池（[pools.<id>]）")
                return o.done(3)
            act = {str(h["id"]): h for h in active_hosts()}
            targets = [act[x] for x in pcfg["active_hosts"] if x in act and (may is None or may(x))]
            if not targets:
                o.err(f"[labmon] 算力池「{pcfg['label']}」（{pcfg['host_id']}）目前没有可用的在用主机")
                return o.done(3)
        else:
            if why := U.check_host_feature(hid, "queue", who=who):
                o.err(f"[labmon] {why}")
                return o.done(2)
            hc = W.host_conf(hid)
            if who is not None and is_other_private_host(hc, who):
                o.err(f"[labmon] 主机 {hid} 是他人的个人私有主机，仅归机主本人独占使用")
                return o.done(2)
            U.need_host_project(who, hid, proj, host_cfg=hc)
            targets = [hc]
        res = W.reset_hist(targets, proj, tag=tg, name=nm, all_tags=all_tags)
    except ConfigError as e:
        o.err(f"[labmon] {e}")
        return o.done(3)
    norm_name = base_name(nm) if nm else None
    scope = "全部 tag" if all_tags else "、".join(([f"tag={tg}"] if tg else []) + ([f"任务前缀={norm_name}"] if norm_name else []))
    ok_hosts, latest_t, rc = [], None, 0
    for r in res:
        hlist = "、".join(r["hosts"])
        if r["rc"] == 0:
            ok_hosts.extend(r["hosts"])
            if r.get("t") is not None:
                latest_t = max(latest_t, float(r["t"])) if latest_t is not None else float(r["t"])
            when = fmt_time(r["t"], year=True) if r.get("t") else "此刻"
            o.p(f"[labmon] 已为项目 {proj}（{scope}）写入历史峰值水印（{when}），覆盖主机：{hlist}（经 {r['via']} 写入 {r['home'].rstrip('/')}/hist_reset.json）")
        else:
            rc |= r["rc"] or 1
            detail = (r.get("out") or "").strip() or f"退出码 {r['rc']}"
            o.err(f"[labmon] 写入历史峰值水印失败（主机：{hlist}，经 {r['via']}）：{detail}")
    if ok_hosts:
        from . import overview as O
        wt = latest_t or time.time()
        O.save_board_hist_reset(proj, tg, norm_name, wt, all_tags=all_tags)
        who_s = f"（{who.name}）" if who and getattr(who, "name", None) else ""
        log_events([{
            "kind": "worker", "project": proj, "hosts": ok_hosts,
            "msg": f"重置历史峰值水印{who_s}：项目 {proj}（{scope}），覆盖 {'、'.join(ok_hosts)}",
        }])
        o.p("[labmon] 旧资源峰值（ram/vram/cores）与 OOM 下限将在 worker 下一轮 tick 失效；usage.jsonl、时间线、公平份额与时长统计不受影响。")
    return o.done(rc)


def home_text(hid: str, may=None, *, who: U.Ident | None = None) -> str:
    """worker status 末尾那一行：独立/临时主机注明独立；共享盘主机列出与它共用 worker 目录的在用主机（管理员默认排除他人 member_auto）；只有它自己时为空。may 同 worker。"""
    act = active_hosts()
    me = next((h for h in act if str(h["id"]) == hid), None)
    if me is None:
        me = EP.active_agent_host(hid)
    if me and host_caps(me).home[0] == "ephemeral":
        return f"  临时 Agent 主机（不共享集群盘；容器本地盘目录 {me['data_root']}）\n"
    if me and host_caps(me).home[0] == "local":
        return f"  独立主机（不共享集群盘；工作根目录 {me['data_root']}）\n"
    peer_pool = [h for h in act if str(h["id"]) == str(hid) or not is_other_private_host(h, who)] if (who is None or who.role == "admin") else act
    ids = [x for x in home_peers(hid, peer_pool) if x != hid and (may is None or may(x))]
    if not ids:
        return ""
    home = next(h["worker_home"] for h in act if str(h["id"]) == hid)
    return f"  与 {'、'.join(ids)} 共用 worker 目录 {home}（同一块共享盘：放在这块盘上的文件各台都读得到）\n"


def project_init(hid: str, name: str | None, *, who: U.Ident | None = None) -> dict:
    """labmon project init：按共享盘或独立主机目录规范建目录，列出可共用的环境、数据集与权重。"""
    if not is_entry(hid) and (why := U.check_host_feature(hid, "queue", who=who)):
        return {"rc": 2, "out": "", "err": f"[labmon] {why}\n"}
    try:
        rc, out = W.project_init(hid, name, who=who)
    except ConfigError as e:
        return {"rc": 3, "out": "", "err": f"[labmon] {e}\n"}
    return {"rc": rc, "out": out, "err": ""}


def check(pid: str, text: str, may=None, *, probe: bool = False) -> dict:
    """labmon check：按看板这边的用户级主机清单整套校验项目目录里那份（还没推上来的也行）。
    默认输出紧凑校验摘要（几台主机、几条清单通过校验）；probe=True（--probe）时打出各主机的完整探针规格 JSON（带上全局快照里本项目的登记）。
    may(主机 id)：看的人能不能用这台（普通用户经 users.may_host，#16）：不能用的只打一行，不打连接信息与探针规格（主机清单里有没有这台都一样）；None 全打。
    after 是同步状态那行（客户端打）之后的几行：不再生效的旧键、wait 还没报过的页面上的改动与归档（列了的 wait 不重报，waits.check_told）。
    校验不过抛 projects.Refused(400)：客户端打“配置错误：…”、退出 3。"""
    from . import waits
    cfg = PJ.check_config(pid, text, {})
    out = PJ.out_dir(pid)
    with PJ._reg_locked():
        told = waits.check_told(cfg, waits.state_file(out), remember=PJ.cfg_file(pid).is_file())
    ign = cfg["ignored"]
    cfg = C.lanes_cfg(cfg, snapshot(), out / ".labmon", time.time(), save=False, apply_scope=False)
    o, after = Out(), []
    if probe:
        for h in cfg["hosts"]:
            if may is not None and not may(h["id"]):
                o.p(f"# {h['id']}（没开给你用：不列连接信息与探针规格，要用找管理员开）")
                continue
            o.p(f"# {h['id']}（{h['ssh'] or '本机'}）")
            o.p(json.dumps(C.probe_spec(cfg, h), ensure_ascii=False, indent=2))
    else:
        ok_ids, denied, n_queues = [], [], 0
        for h in cfg["hosts"]:
            if may is not None and not may(h["id"]):
                denied.append(h["id"])
                continue
            ok_ids.append(h["id"])
            n_queues += len(C.probe_spec(cfg, h)["queues"])
        if not ok_ids and not denied:
            o.p(f"[labmon] 校验通过：{pid}（尚无已登记清单；可用主机与共有算力池将在 labmon queue new / worker add 登记后自动关联，查看可用资源请运行 labmon host list）")
        else:
            hosts_s = f"：{'、'.join(ok_ids)}" if ok_ids else ""
            o.p(f"[labmon] 校验通过：{pid}（{len(ok_ids)} 台主机{hosts_s}，{n_queues} 条清单）；加 --probe 看探针规格")
        for hid in denied:
            o.p(f"# {hid}（没开给你用：不列连接信息与探针规格，要用找管理员开）")
    if ign:
        why = ([f"输出目录固定在 {out}"] if "out_dir" in ign else []) + (["项目页「本机」一栏删了"] if "local" in ign else [])
        after.append(f"[labmon] monitor.toml 里的 {'、'.join('[local]' if k == 'local' else k for k in ign)} 不再生效（{'，'.join(why)}），不用改")
    # 静态核对无共享盘主机的 WSL 9p 路径与跨主机成组限制（读全局快照 todo，不新增 ssh 连接，#114、#731：跨主机 after= 已由看板 deps_board 中转支持）
    glob = snapshot() or {}
    sa_ids = {h["id"] for h in cfg["hosts"] if host_caps(h).home[0] == "local"}
    if sa_ids:
        by_id = {he.get("id"): he for he in glob.get("hosts") or []}
        for h in cfg["hosts"]:
            if h["id"] not in sa_ids or (may is not None and not may(h["id"])):
                continue
            dr = h.get("data_root")
            if is_wsl_mnt(dr):
                info = ((by_id.get(h["id"]) or {}).get("status") or {}).get("info") or {}
                if not info or info.get("wsl"):
                    after.append(f"[labmon] 警告：{wsl_mnt_warn(dr, h['id'])}")
        for he in glob.get("hosts") or []:
            hid = he.get("id")
            if hid not in sa_ids:
                continue
            loc_gang: dict[tuple, int] = {}
            for ln in (he.get("status") or {}).get("todo") or []:
                if ln.get("project") != pid:
                    continue
                for n, (g, gn) in (ln.get("gang") or {}).items():
                    loc_gang[(g, gn)] = loc_gang.get((g, gn), 0) + 1
            for (g, gn), cnt in loc_gang.items():
                if gn and cnt < gn:
                    _, gang_why = supports(caps_of_entry(he), "gang_cross_host")
                    after.append(f"[labmon] 警告：主机 {hid} 的成组 {g} 声明 {gn} 个成员但本机仅 {cnt} 个；{gang_why}")
    after += [f"[labmon] {m}" for m in told]
    return o.done(0, after=after)


# ---------- 只读：项目现状、存储、记录（#52：实验会话不看页面，要读的都经命令行） ----------
# GET /api/project/<id>/(status|disk|records)：回 {rc, out, err, data}，命令行原样打出 out；--json 打 data。
def _gib(b: float | None) -> str:
    return "—" if b is None else f"{C.gb(b)} GiB"


def _clip_line(s: str, limit: int = 100) -> str:
    """将日志尾行压成单行并限制长度（<= limit 字符），防超长堆栈/参数刷屏。"""
    line = " ".join(s.splitlines()).strip()
    return line if len(line) <= limit else line[:limit - 1] + "…"


def _delta(b: float | None) -> str:
    return "" if not b else f"{'+' if b > 0 else '−'}{C.gb(abs(b))} GiB"


def _card(g: dict) -> str:
    """一张卡的一句：利用率、显存（MiB 换 GiB）；MPS 逻辑卡标 (MPS) 不显示“?%”；其余探针读不到的（nvidia-smi 回 N/A，记 None）写“?”。"""
    def v(x, f):
        return "?" if x is None else format(x / 1024, f)
    if g.get("backend") == "mps":
        return f"卡 {g['index']} (MPS) {v(g.get('mem_used'), '.1f')}/{v(g.get('mem_total'), '.1f')} GiB"
    u = g.get("util")
    return f"卡 {g['index']} {'?' if u is None else f'{u:g}'}% {v(g.get('mem_used'), '.1f')}/{v(g.get('mem_total'), '.0f')} GiB"


def _lane_name(ln: dict) -> str:
    return f"{ln.get('label') or ln.get('id')}（{ln.get('host')}，{ln.get('queue') or ln.get('id')}）"


def _lane_state(ln: dict) -> str:
    """车道此刻为什么不跑或怎样跑：已归还、暂停中、被临时指令挡、依赖、推演排不上、在等，都没有为空。"""
    if ln.get("returned"):
        return f"主机已归还（{fmt_time(ln['returned'])}）" + (f"，经 {ln['read_via']} 代读" if ln.get("read_via") else "")
    stall = par_dead_dep_stall(ln)
    if stall:
        kind_s = "依赖死锁" if stall["dep"] == "cycle" else "不可自愈依赖"
        behind_s = f"，连带堵死后段 {stall['behind']} 行无法放行" if stall["behind"] else ""
        if stall["dep"] == "cycle":
            hint_s = "可先用 labmon queue rm --cascade-after --dry-run 预览并移除阻塞环（或用多个 --job 指定完整依赖闭包），或修改 after= 与任务顺序"
        elif stall["dep"] == "missing":
            hint_s = "请核对上游清单是否已登记、用 labmon queue rm --cascade-after --dry-run 预览并移除阻塞行或修改 after="
        else:
            hint_s = "可重跑上游（支持清单队列的主机用 labmon queue retry；推模式临时实例请重新拉起）、用 labmon queue rm --cascade-after --dry-run 预览并移除阻塞行或修改 after="
        dep = f"并行窗口已被 {stall['bad_n']} 行{kind_s}占满（0/{stall['par']} 停摆{behind_s}；{hint_s}）"
    else:
        dep = {"failed": "队首等的任务跑失败了", "missing": "队首等的任务找不到", "cycle": "队首的依赖成环"}.get(ln.get("dep") or "")
    parts = [f"暂停中：{ln['paused']}" if ln.get("paused") else "", f"被临时指令挡住（{ln['held']}）" if ln.get("held") and not ln.get("paused") else "",
             dep or "", f"推演排不上：{ln['stuck']}" if ln.get("stuck") else "",
             f"等待中：{ln['waiting']}" if ln.get("waiting") and not ln.get("paused") else "",
             "队列进程不在" if ln.get("started") and not ln.get("alive") and not ln.get("managed") and not ln.get("paused") else ""]
    return "；".join(p for p in parts if p)


def _colab_budget_lines(o: Out, b: dict, now: float) -> None:
    """labmon status 的「Colab 额度」段（#700）：余额、速率与续航一行，排队估计、过时、撑不到在跑任务结束与 Drive 各一行。"""
    o.p("Colab 额度：" + EP.colab_budget_text(b, now))
    unk = b["queued_unknown"]
    if b["queued_n"]:
        known = b["queued_n"] - len(unk)
        o.p(f"  本项目排队的 Colab 任务 {b['queued_n']} 条" + (f"，排得出的 {known} 条约要多花 {b['queued_cu']:g} CU（整台计费，并行不重复计）" if known else "")
            + (f"；{len(unk)} 条估不出（推演不出何时跑，或没观测到该规格的 CU/hr）：{'、'.join(unk[:5])}" + ("等" if len(unk) > 5 else "") if unk else ""))
    if b["sync_stale"]:
        why = "实例结束后还没同步" if b["sync_stale"].get("reason") == "ended" else f"已 {fmt_dur(b['sync_stale'].get('age_s') or 0)}没同步"
        o.p(f"  这份数字过时了（{why}）：本机跑 labmon colab sync 刷新")
    if b["short"]:
        o.p(f"  撑不到本项目在跑 Colab 任务的预计结束（{fmt_time(b['run_end'])}）")
    dt = EP.drive_text(b.get("drive"))
    if dt:
        o.p("  " + dt)


def status(pid: str, glob: dict | None = None, now: float | None = None, *, viewer: str | None = None) -> dict:
    """labmon status（#52）：项目快照（docs/schema.md）排成几段：各主机与卡、Colab 额度、各车道、运行中（进度、预计结束、此刻 CPU、日志最后一行）、
    排队的预计开始、最近失败、计划项、此刻的告警。glob：看的人能看的全局快照（users.view 过的），取本项目在跑任务的 CPU、各主机的保活与 CPU 配额（worker 状态，ka_lines、cpu_line）。
    viewer：看的人的账号；是项目主人本人时才写「Colab 额度」段（ephemeral.colab_budget，#700；与 my_colab 只本人可见同口径）。
    快照还没有：rc 0、一句话；已归档的另写那句（projects.archived_msg）。data 是项目快照原样（没有为 None）。"""
    now = time.time() if now is None else now
    o = Out()
    gone = PJ.archived_msg(pid)
    if gone:
        o.p(f"[labmon] {gone}")
    snap = load_json(PJ.out_dir(pid) / "snapshot.json", None)
    if not snap:
        o.p(f"[labmon] 项目 {pid} 的第一次采集还没完成，过一两分钟再看")
        return o.done(0, data=None)
    age = now - (snap.get("generated") or now)
    stale = (snap.get("thresholds") or {}).get("stale_s")
    head = f"[labmon] {snap.get('title') or pid}（{pid}）快照 {fmt_time(snap.get('generated') or now)}（{fmt_dur(age)}前）"
    if stale and age > stale:
        head += "：看板没在采集，告诉用户（会话不重启看板）"
    if snap.get("all_done_ts"):
        head += f"；预计全部跑完 {fmt_time(snap['all_done_ts'])}"
    elif any(ln.get("prep") and ln.get("unfinished") and not ln.get("paused") for ln in snap.get("lanes") or []):
        head += "；临时主机还在准备，全部跑完时刻暂不推演"   # #576：准备期完成时刻未知
    if snap.get("no_work_since"):
        head += f"；暂时没实验（{fmt_time(snap['no_work_since'])} 起）"
    o.p(head)
    if (snap.get("lan") or {}).get("ok") is False:
        o.p("  看板那台此刻不在内网：数据是离开前的")
    o.p("主机：")
    g_hosts = {e.get("id"): e for e in (glob or {}).get("hosts") or [] if e.get("id")}
    wst = {hid: e.get("status") for hid, e in g_hosts.items() if e.get("worker_up")}   # worker 不在时状态是旧的，不报保活
    eph_ended = []
    for h in snap.get("hosts") or []:
        name = h.get("label") or h["id"]
        if caps_of_entry(h).source == "ephemeral" and not h.get("ok"):  # 已结束的临时实例关掉就开不回来，不算主机，下面单列（#677）
            eph_ended.append(h)
            continue
        if h.get("returned"):
            o.p(f"  {name}：已归还（{fmt_time(h['returned'])}）")
            continue
        if h.get("pool"):                          # 算力池（#24）：合成主机，没有卡；连没连上看代读池车道的那台
            o.p(f"  {name}：交给池、还没放到哪台的清单在这里等" + ("" if h.get("ok") else f"；这一轮没读到池里的清单（{h.get('error') or '代读的主机连不上'}）"))
            continue
        if caps_of_entry(h).source == "ephemeral":                     # 临时主机（#213、#366、#570、#576、#739、#740）：标注 [临时] 并附云盘/本地盘余量，省略保活与借用
            gu = h.get("grace_until")
            hu = h.get("handover_until")
            now_t = snap.get("generated") or time.time()
            ph = EP.effective_phase(h.get("phase"), online=True, grace_until=gu)
            if gu is not None and float(gu) > now_t:
                st = f"在线（失败保修中，剩 {fmt_dur(float(gu) - now_t)}）"
            elif hu is not None and float(hu) > now_t:
                st = f"在线（待交棒，剩 {fmt_dur(float(hu) - now_t)}）"
            elif not EP.is_running_phase(ph):
                st = f"在线（{EP.phase_label(ph)}）"
            else:
                st = "在线"
            cards = "，".join(_card(g) for g in h.get("gpus") or [])
            mounts = "，".join(
                f"{m.get('label') or m['path']} 剩 {m['avail_gb']:.1f}"
                + (f"/{m['total_gb']:.1f}" if m.get("total_gb") else "") + " GiB"
                + (" [余量低]" if m.get("kind") == "cloud" and m.get("min_gb") is not None and m["avail_gb"] < m["min_gb"] else "")
                for m in h.get("mounts") or [] if m.get("avail_gb") is not None
            )
            o.p(f"  {name} [临时]：{st}" + (f"；{cards}" if cards else "") + (f"；{mounts}" if mounts else ""))
            continue
        st = "正常" if h.get("ok") else f"连不上：{h.get('error')}" + (f"（上次 {fmt_time(h['last_ok'])}）" if h.get("last_ok") else "")
        cards = "，".join(_card(g) for g in h.get("gpus") or [])
        hst = (wst.get(h["id"]) or {}) if h.get("ok") else {}
        other = other_load_text(other_load(hst, pid)) if hst else ""
        le = h.get("lease_end") or ((g_hosts.get(h["id"]) or {}).get("lease_end"))
        o.p(f"  {name}：{st}" + (f"；{cards}" if cards else "") + (f"；{other}" if other else "") + (f"；{borrow_text(h['borrow'])}" if h.get("borrow") else "") + (f"；租期到 {fmt_time(le)}" if le else ""))
        for ln in ka_lines(hst) + unacct_lines(hst) + [cpu_line(hst)] if hst else []:   # 这台的 GPU 保活（#61）、外部占卡（#114）与 CPU 配额、已记的核（#112）
            if ln:
                o.p(f"    {ln}")
    if eph_ended:
        o.p("已结束的临时实例（关掉的开不回来，再要卡重新抢；历史按规格记）：")
        for h in eph_ended:
            st = (f"已释放（{h['release_reason']}）" if h.get("release_reason") else "已释放") if h.get("released") \
                else f"意外离线：{h.get('error') or '离线'}"
            when = f"，{fmt_time(h['down_at'])} 结束" if h.get("down_at") else ""
            o.p(f"  {h.get('spec') or EP.spec_of(h.get('accel'))}（{h['id']}）：{st}{when}")
    cb = EP.colab_budget(pid, snap, now) if viewer and viewer == U.owner_of(pid) else None
    if cb:
        _colab_budget_lines(o, cb, now)
    lanes = {ln["id"]: ln for ln in snap.get("lanes") or []}
    o.p("车道：")
    active_lanes = [ln for ln in lanes.values() if not ln.get("done_lane")]
    done_lanes = [ln for ln in lanes.values() if ln.get("done_lane")]
    show_lanes = active_lanes + (done_lanes if not active_lanes and len(done_lanes) <= 3 else [])
    for ln in show_lanes:
        cnt = f"{ln.get('done', 0)}/{ln.get('total', 0)} 跑完" + (f"，失败 {ln['failed']}" if ln.get("failed") else "") \
            + (f"，并行 {ln.get('running_n') or 0}/{ln['par']} 在跑" if (ln.get("par") or 1) > 1 else "")     # 并行清单（#147）
        end = f"；预计 {fmt_time(ln['eta_ts'])} 跑完" if ln.get("eta_ts") and ln.get("unfinished") else ""
        why = _lane_state(ln)
        o.p(f"  {_lane_name(ln)}：{cnt}{end}" + (f"；{why}" if why else ""))
    if done_lanes and len(show_lanes) < len(lanes):
        o.p(f"  另有 {len(done_lanes)} 条已跑完的车道（共 {sum(ln.get('total', 0) for ln in done_lanes)} 个任务，不占车道编号）")
    jobs = snap.get("jobs") or []

    def where(j):
        ln = lanes.get(j.get("lane"))
        return f"{ln.get('label') or j['lane']}（{ln.get('host')}）" if ln else str(j.get("lane"))
    cores = {(e.get("id"), r.get("name")): u.get("cores")
             for e in (glob or {}).get("hosts") or []
             for r in (e.get("status") or {}).get("running") or [] if r.get("project") == pid for u in [r.get("use") or {}]}
    hosts_by_id = {h["id"]: h for h in snap.get("hosts") or [] if h.get("id")}

    def _art_line(j: dict) -> str:
        ad = j.get("artifact_dir")
        if not ad:
            return ""
        hid = j.get("host") or (lanes.get(j.get("lane")) or {}).get("host")
        h = hosts_by_id.get(hid) if hid else None
        if h is not None and caps_of_entry(h).home[0] == "ephemeral":
            return EP.artifact_vol_text(ad, h.get("mounts"))
        return str(ad)

    # 临时主机已完成任务的产物落盘提示（按主机汇总，#690 S8 / #726）
    eph_done_arts: dict[str, list[str]] = {}
    for j in jobs:
        if j.get("status") != "done" or not j.get("artifact_dir"):
            continue
        hid = j.get("host") or (lanes.get(j.get("lane")) or {}).get("host")
        h = hosts_by_id.get(hid) if hid else None
        if h is not None and caps_of_entry(h).home[0] == "ephemeral":
            t_art = EP.artifact_vol_text(j["artifact_dir"], h.get("mounts"))
            if t_art:
                eph_done_arts.setdefault(hid, [])
                if t_art not in eph_done_arts[hid]:
                    eph_done_arts[hid].append(t_art)

    run = [j for j in jobs if j.get("status") == "running"]
    if run:
        o.p("运行中：")
    for j in run:
        host = (lanes.get(j.get("lane")) or {}).get("host")
        in_prep = bool(j.get("phase") and not EP.is_running_phase(j.get("phase")))
        bits = [f"阶段：{EP.phase_label(j['phase'])}（暂不推演 ETA）" if in_prep else (f"进度 {j['progress'][0]}/{j['progress'][1]}" if j.get("progress") else "没有进度行"),
                f"已跑 {fmt_dur(j['elapsed_min'] * 60)}" if (not in_prep and j.get("elapsed_min") is not None) else "",
                f"预计 {fmt_time(j['eta_ts'])} 结束（{j.get('eta_source') or '—'}）" if j.get("eta_ts") else "",
                f"超估时 {fmt_dur(j['overrun_min'] * 60)}" if j.get("overrun_min") else "",
                "挂起中（SIGSTOP）" if j.get("suspended") else "",
                f"CPU {cores[(host, j['id'])]:.1f} 核" if cores.get((host, j["id"])) is not None else ""]
        o.p(f"  {j['id']}（{where(j)}）：" + "，".join(b for b in bits if b))
        if (art_s := _art_line(j)):
            o.p(f"      产物：{art_s}")
        if j.get("last_line") and (tail := _clip_line(str(j["last_line"]))):
            o.p("      日志" + (f" {fmt_dur(now - j['log_mtime'])}前" if j.get("log_mtime") else "") + f"：{tail}")
    if eph_done_arts:
        o.p("临时实例已完成产物：")
        for hid, arts in eph_done_arts.items():
            h = hosts_by_id.get(hid) or {}
            hlabel = h.get("label") or hid
            for a_txt in arts:
                o.p(f"  {hlabel}：{a_txt}")
    queued = [j for j in jobs if j.get("status") == "queued"]
    if queued:
        queued.sort(key=lambda j: (j.get("plan_start_ts") is None, j.get("plan_start_ts") or 0))
        o.p(f"排队（{len(queued)} 个" + ("，按预计开始列前 8 个" if len(queued) > 8 else "") + "）：")
        for j in queued[:8]:
            start = f"预计 {fmt_time(j['plan_start_ts'])} 开始" if j.get("plan_start_ts") else "推演不出何时开始"
            o.p(f"  {j['id']}（{where(j)}）：{start}" + (f"，{fmt_time(j['eta_ts'])} 结束" if j.get("eta_ts") else ""))
    failed = sorted((j for j in jobs if j.get("status") == "failed"), key=lambda j: -(j.get("end_ts") or 0))
    if failed:
        o.p(f"失败（{len(failed)} 个" + ("，列最近 5 个" if len(failed) > 5 else "") + "；修好后用 labmon queue retry <主机|pool> <清单> --job <任务名> 或 --all-failed 重跑）：")
        for j in failed[:5]:
            ln = lanes.get(j.get("lane")) or {}
            log = f"{ln['logs_dir']}/{j['id']}.log" if ln.get("logs_dir") else ""
            o.p(f"  {j['id']}（{where(j)}）" + (f" {fmt_time(j['end_ts'])}" if j.get("end_ts") else "") + (f"，退出码 {j['killed']}（被信号终止）" if j.get("killed") else "")
                + (f"：{j['last_line']}" if j.get("last_line") else "") + (f"；日志 {log}" if log else ""))
            if (art_s := _art_line(j)):
                o.p(f"      产物：{art_s}")
    groups = snap.get("groups") or []
    if groups:
        o.p("计划项：")
    for g in groups:
        ratio = "，".join(f"{r['cls']} 实际/估时 ×{r['k']:.2f}" for r in g.get("ratios") or [] if r.get("k") is not None)
        o.p(f"  {g.get('label') or g['id']}：{g.get('status')}，{g.get('done', 0)}/{g.get('total', 0)} 跑完"
            + (f"，{g['running']} 在跑" if g.get("running") else "") + (f"，{g['queued']} 排队" if g.get("queued") else "")
            + (f"，失败 {g['failed']}" if g.get("failed") else "") + (f"；预计 {fmt_time(g['eta_ts'])}" if g.get("eta_ts") and g.get("status") != "完成" else "")
            + (f"；{ratio}" if ratio else ""))
    alerts = snap.get("alerts") or []
    o.p(f"告警（{len(alerts)} 条）" + ("：" if alerts else ""))
    for a in alerts:
        o.p(f"  - [{a['key']}] {a['msg']}" + ("（用户也看得到）" if a.get("to") == "both" else "（要用户处理）" if a.get("to") == "user" else ""))
    return o.done(0, data=snap)


def disk(pid: str, psnap: dict | None = None) -> dict:
    """labmon disk（#52、#114）：区分「共享盘（集群主机共用）」与「独立主机本地工作盘（各机独立）」。
    数据是项目快照的 storage（disk.project_storage，#53；与项目页「本项目占用」同一份）。
    纯独立机项目不再输出“共享盘的总量与剩余还没读到”的误导文案。"""
    o = Out()
    psnap = psnap if psnap is not None else load_json(PJ.out_dir(pid) / "snapshot.json", None)
    if not psnap:
        o.p(f"[labmon] 看板上还没有 {pid} 的快照：第一次采集还没完成，过一两分钟再看")
        return o.done(0, data=None)
    s = psnap.get("storage") or {}
    sa = s.get("standalone") or {}
    free, total = s.get("free"), s.get("total")
    dirs = sorted(s.get("dirs") or [], key=lambda d: -(d.get("b") or 0))
    has_shared = bool(total or dirs or s.get("roots"))
    if total:
        eta = "，".join(f"按近 {w}的速度约 {d:g} 天满" for w, d in (("24 小时", s.get("eta")), ("7 天", s.get("eta7"))) if d is not None)
        o.p(f"[labmon] 共享盘剩 {_gib(free)} / 共 {_gib(total)}（{free / total:.0%}）" + (f"；{eta}" if eta else "；近来没在涨")
            + (f"；索引 {fmt_time(s['at'])}" if s.get("at") else ""))
    elif not sa:
        o.p("[labmon] 共享盘的总量与剩余还没读到")
    if dirs:
        grow = "，".join(f"近 {w} {_delta(x) or '没变'}" for w, x in (("24 小时", s.get("d24")), ("7 天", s.get("d7"))) if x is not None)
        o.p(f"本项目在共享盘上（{'、'.join(s.get('roots') or []) or '项目目录'}）：合计 {_gib(s.get('b'))}" + (f"（{grow}）" if grow else "")
            + ("；近 24 小时涨得快（disk: 告警）" if s.get("burst") else ""))
        if s.get("pending"):
            o.p(f"  还有 {s['pending']} 个目录没扫到，合计只算扫过的")
        for d in dirs:
            g = "，".join(f"近 {w} {_delta(d.get(k))}" for w, k in (("24 小时", "d24"), ("7 天", "d7")) if d.get(k))
            o.p(f"  {C.dir_name(d.get('name'))}  {_gib(d.get('b'))}" + (f"（{g}）" if g else "") + (f"  {d['n']} 个文件" if d.get("n") else "")
                + (f"  扫描 {fmt_time(d['t'])}" if d.get("t") else ""))
            for x in (d.get("top") or [])[:5]:
                o.p(f"      {x[0]}  {_gib(x[1])}")
        for g in s.get("gone") or []:
            if g.get("d7"):
                o.p(f"  {C.dir_name(g.get('name'))}（已删）  近 7 天 {_delta(g['d7'])}")
    elif has_shared or not sa:
        o.p("共享盘还没扫到本项目的目录（扫描轮流做，新目录要等一阵）")
    groups = C.write_groups(s.get("jobs") or [])
    if groups:
        o.p("近来结束的任务（跑的期间本项目目录的净增，同期本项目别的任务写的也在内）：")
    for _, js in groups:
        j = js[-1]
        o.p(f"  {C.write_text(js)}；{j.get('host')} 上 {fmt_time(j['t1'])} 结束" + ("；还在等重扫，数字会变" if any(x.get("wait") for x in js) else "")
            + ("；超过提醒线（bigwrite: 告警）" if j.get("big") else ""))
    if sa:
        o.p("独立主机本地工作盘（各机持久保存、无共享盘；labmon 绝不自动删 projects/ 产物）：")
        for hid, sw in sa.items():
            dg = sw.get("disk_gate") or {}
            fr, tot = sw.get("free"), sw.get("total")
            room = f"剩 {_gib(fr)} / 共 {_gib(tot)}" if tot else "余量未读到"
            thr = []
            if sw.get("quota_gb"):
                thr.append(f"配额 {sw['quota_gb']:g} GiB")
            if sw.get("stop_gb"):
                thr.append(f"停止线 {sw['stop_gb']:g} GiB")
            if sw.get("warn_gb"):
                thr.append(f"预警 {sw['warn_gb']:g} GiB")
            gate = "；磁盘闸门已开启（暂停放新任务）" if dg.get("on") else ""
            o.p(f"  {sw.get('label') or hid}（{sw.get('root') or ''}）：{room}" + (f"（{'，'.join(thr)}）" if thr else "") + gate)
            o.p(f"    本项目占 {_gib(sw.get('b') or 0)}，缓存 {_gib(sw.get('cache') or 0)}，单格临时 {_gib(sw.get('scratch') or 0)}"
                + (f"（还有 {sw['pending']} 个目录未扫）" if sw.get("pending") else ""))
            for sub in (sw.get("top") or [])[:5]:
                o.p(f"      {sub[0]}  {_gib(sub[1])}")
            for r in sw.get("reclaimable") or []:
                kind_zh = {"project": "闲置项目目录（删前先问用户）", "cache": "闲置缓存（可用 labmon worker clean）", "scratch": "闲置单格临时（可用 labmon worker clean）"}.get(r.get("kind"), "可回收")
                o.p(f"      [可回收] {r['path']}  {_gib(r['b'])}（闲置 {r['idle_days']} 天，{kind_zh}）")
            if (sw.get("cache") or 0) + (sw.get("scratch") or 0) > 0:
                o.p(f"    清理自管缓存预览：labmon worker clean {hid} --project {pid}")
    local = s.get("local") or {}
    hosts = {h["id"]: h for h in psnap.get("hosts") or [] if not h.get("returned") and not h.get("pool") and caps_of_entry(h).source != "ephemeral" and h["id"] not in sa}
    ids = [i for i in dict.fromkeys([*hosts, *local]) if i in hosts]
    if ids:
        o.p("各集群主机本地盘（续租、容器重启会清空；能重算的缓存放这里，用 needs= 声明）：")
    for hid in ids:
        loc, h = local.get(hid) or {}, hosts[hid]
        mine = f"本项目缓存 {_gib(loc.get('cache') or 0)}，单格临时 {_gib(loc.get('scratch') or 0)}" if loc else "本项目没有缓存"
        room = "，".join(f"{m.get('label') or m['path']} 剩 {m['avail_gb']:.1f} GiB" for m in h.get("mounts") or [] if m.get("avail_gb") is not None)
        o.p(f"  {h.get('label') or hid}：{mine}" + (f"；{room}" if room else ""))
    eph_hosts = [h for h in psnap.get("hosts") or [] if caps_of_entry(h).source == "ephemeral" and h.get("ok") and (h.get("mounts") or [])]
    if eph_hosts:
        o.p("临时主机存储（云盘与实例本地盘，不计入实验室共享盘）：")
        for h in eph_hosts:
            items = []
            for m in h.get("mounts") or []:
                if m.get("avail_gb") is None:
                    continue
                kind = "云盘" if m.get("kind") == "cloud" else "本地盘"
                tot = f"/{m['total_gb']:.1f}" if m.get("total_gb") else ""
                low = " [余量低]" if m.get("kind") == "cloud" and m.get("min_gb") is not None and m["avail_gb"] < m["min_gb"] else ""
                items.append(f"[{kind}] {m.get('label') or m['path']} 剩 {m['avail_gb']:.1f}{tot} GiB{low}")
            if items:
                o.p(f"  {h.get('label') or h['id']} [临时]：{'；'.join(items)}")
    return o.done(0, data=s)


def my_disk(who: U.Ident, snap: dict | None = None) -> dict:
    """GET /api/disk（#211、#549，labmon disk --me 及无 monitor.toml 回退）：复用 disk.person_storage 排版输出
    总盘剩余/预计满盘/告警 + 本人名下目录（含安全匹配的账号同名目录）占用、24h/7d 增量、90 天冷数据与各目录明细，不泄露他人目录。"""
    o = Out()
    person, _ = U.person_of(who.name)
    d = DK.person_storage(person, snap, user=who.name)
    if not d or not d.get("df"):
        o.p(f"[labmon] 共享盘数据读不了：{d['error']}" if d and d.get("error") else "[labmon] 共享盘的总量与剩余还没读到")
        return o.done(0, data=d)
    df = d["df"]
    free, total = df.get("free"), df.get("total")
    if total:
        eta = "，".join(f"按近 {w}的速度约 {x:g} 天满" for w, x in (("24 小时", d.get("eta")), ("7 天", d.get("eta7"))) if x is not None)
        o.p(f"[labmon] 共享盘剩 {_gib(free)} / 共 {_gib(total)}（{free / total:.0%}）" + (f"；{eta}" if eta else "；近来没在涨")
            + (f"；索引 {fmt_time(d['at'])}" if d.get("at") else ""))
    else:
        o.p("[labmon] 共享盘的总量与剩余还没读到")
    for a in d.get("alerts") or []:
        o.p(f"  告警：{a['msg']}")
    owners = d.get("owners") or []
    if not owners:
        if not person:
            o.p(f"共享盘上暂无与账号 {who.name} 匹配的目录（账号尚未关联组内人员）。")
        else:
            o.p(f"共享盘上暂无归属 {person} 的目录。")
        return o.done(0, data=d)
    me = owners[0]
    grow = "，".join(f"近 {w} {_delta(x) or '没变'}" for w, x in (("24 小时", me.get("d24")), ("7 天", me.get("d7"))) if x is not None)
    lim = f"；提醒线 {me['limit']:g} GiB" + ("（已超线）" if me.get("over") else "") if me.get("limit") else ""
    o.p(f"本人（{me['name']}）在共享盘上：合计 {_gib(me.get('b'))}" + (f"（{grow}）" if grow else "") + f"；90 天未改 {_gib(me.get('cold'))}{lim}")
    if me.get("pending"):
        o.p(f"  还有 {me['pending']} 个目录没扫到，合计只算扫过的")
    for u in me.get("units") or []:
        if u.get("b") is None:
            o.p(f"  {u.get('u')}  还没扫")
            continue
        g = "，".join(f"近 {w} {_delta(u.get(k))}" for w, k in (("24 小时", "d24"), ("7 天", "d7")) if u.get(k))
        cold = f"90 天未改 {_gib(u['cold'])}" if (u.get("cold") or 0) >= GIB / 20 else ""
        meta = "，".join(x for x in (g, cold) if x)
        o.p(f"  {u.get('u')}  {_gib(u.get('b'))}" + (f"（{meta}）" if meta else "") + (f"  {u['n']} 个文件" if u.get("n") else "")
            + (f"  扫描 {fmt_time(u['t'])}" if u.get("t") else ""))
        for x in (u.get("top") or [])[:5]:
            o.p(f"      {x[0]}  {_gib(x[1])}")
    return o.done(0, data=d)


def records(pid: str, host: str | None = None, cat: str | None = None, q: str | None = None, limit: int = 30, see=None, *, who: U.Ident | None = None) -> dict:
    """labmon records（#52）：本项目所用主机（含 compute_scope 可用共有池入口）上算它的记录（records.project_rows，与项目页时间线的事件同一规则），新的在前，最多 limit 条。
    see：看的人能看哪些（users.visible）。data 是记录行。"""
    o = Out()
    psnap = load_json(PJ.out_dir(pid) / "snapshot.json", None) or {}
    sc = PJ.compute_scope(pid, who=who)
    pool_hids = sorted(sc.get("pool_host_ids") or ())
    hosts = list(dict.fromkeys([*(h["id"] for h in psnap.get("hosts") or [] if h.get("id")), *pool_hids]))
    host_filter: str | set[str] | None = host
    if host:
        if is_entry(host):
            try:
                pcfg = resolve_pool(host, who=who)
            except ConfigError as e:
                o.err(f"[labmon] {e}")
                return o.done(3, data=[])
            cand = {host} | ({pcfg["host_id"], f"pool:{pcfg['id']}"} if pcfg else set())
            matched = cand & set(hosts)
            if not matched:
                o.err(f"[labmon] 主机 {host} 不在项目 {pid} 用的主机里（{'、'.join(hosts) or '还没有'}）")
                return o.done(3, data=[])
            host_filter = matched
        elif host not in hosts:
            o.err(f"[labmon] 主机 {host} 不在项目 {pid} 用的主机里（{'、'.join(hosts) or '还没有'}）")
            return o.done(3, data=[])
    ev_v = U.event_view(who)
    rows = [ev_v(e) for e in project_rows(pid, hosts, host_filter, cat, q, limit, see)]
    if not rows:
        o.p("[labmon] 没有符合的记录")
    for e in rows:
        name = EVENT_KINDS.get(e.get("kind"), (e.get("kind") or "",))[0]
        on = e.get("host") or "、".join(e.get("hosts") or []) or "全部主机"
        o.p(f"{fmt_time(e['t'])} [{on}] {name}：{e.get('msg') or ''}")
        if e.get("detail"):
            o.p("      " + str(e["detail"]).replace("\n", "\n      "))
    return o.done(0, data=rows)

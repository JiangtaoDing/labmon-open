"""一次采集：按配置在各主机上跑探针，汇成统一快照（snapshot.json），再渲染成数据内联的静态页（index.html）。

输出目录（看板上登记的项目目录里的 out/，projects.out_dir；#161 起 monitor.toml 的 out_dir 不再生效）：
    index.html      数据内联、定时自刷新，浏览器直接打开文件即可
    snapshot.json   本次快照（结构见 docs/schema.md），供其它程序读取
    .labmon/        历史曲线、进度采样等内部状态

快照只含统一结构：hosts / lanes / jobs / groups / alerts / history。页面与告警只读快照，不认识具体项目。
新增队列类型：在 probe.py 写采集函数，在这里的 QUEUE_PARSERS 登记同名解析函数，返回统一的 lane 与 jobs。
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import json
import math
import os
import posixpath
import re
import shlex
import statistics
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import agent as AG
from . import caps as CP
from . import disk as DK
from . import ephemeral as EP
from . import fleetops as FO
from . import lan as L
from . import lease as LS
from . import link as LK
from . import pool as PO
from . import projects as PJ
from . import store as DB
from . import users as U
from .caps import HostCaps, caps_of_entry, host_caps, supports
from .config import AUTO_GROUP_RE, GIB, POOL_LABEL, STALE_S, ConfigError, fmt_dur, fmt_time, home_key, host_pool, is_shared_host, parse_time, pick_color, pools, reg_key, stale_limit, user_hosts, with_queues, worker_on
from .fleet import worker_fresh
from .health import LEASE_WARN_H, lease_end, link_step
from .probe import aggregate_lane_waiting, par_dead_dep_stall
from .state import _lock as _state_lock, file_sig, load_json, save_json, snapshot, write_atomic
from .worker.pure import DEAD_DEPS, DOMAIN, IDLE_REG_S, OVER_FRAC, OVER_MIN_S, WAIT_STATE_MAP, consumes, is_hold, job_hints, job_key, list_path, overrun_left, same_list, wait_state, waiting_gpu_n  # noqa: F401 — 与 worker 共用唯一实现

HERE = Path(__file__).resolve().parent
SCHEMA = 2
PROG_KEEP = 6 * 3600           # 运行中任务的进度采样保留时长
RECENT = 30 * 60               # 按最近这么久的进度估速度
NOPROG_MIN_S = 30 * 60         # 一直没有有效进度更新（PROGRESS k/N，k>0）的任务（超估时）要已用这么久才报 noprogress（几分钟的短任务不打进度也无妨）
NOPROG_OVER_MULT = 2.0         # noprogress 触发长静默阶梯升级的最低估时倍数（已用 >= 2 倍预计时长，或超出预计满 NOPROG_OVER_CAP_S，#339）
NOPROG_OVER_CAP_S = 2 * 3600   # 长估时任务触发 noprogress 静默阶梯升级的超额兜底（超出预计满 2 小时即满足严重超估时，#339）
SILENT_TIERS = ((3600, "1h"), (2 * 3600, "2h"), (4 * 3600, "4h"), (8 * 3600, "8h"))  # 长静默阶梯升级档位（noprogress 与 log_silent 共用，8h 封顶防刷屏，#339）
IDLE_GRACE_S = 5 * 60         # 保活与任务都不在要连续这么久才报空闲关机风险（避开任务之间、拉起保活前的空档）
# 告警给谁看（#142，维护者 11-10 定：很多告警是给实验会话的，不都在看板上显眼列）：
# user 要用户处理（只有用户能做，或机器出了要人看的事）；agent 只给实验会话（会话自己能处理）；both 两边都要（page 给用户写人话，msg 给会话写操作）
AUDIENCE = ("user", "agent", "both")
REG_GONE_S = 2 * STALE_S      # 登记“暂时看不到”不算没了（#614）：在用主机的登记取自它的 worker 状态，比共享盘上的登记文件最多晚 STALE_S，全局快照再晚至多一轮
REG_KEEP_S = 24 * 3600        # 登记没了（worker rm、快照里这轮没有）的车道再按上次见到的主机留这么久（有活跃队列进程或在跑任务的防闪丢，monitor.toml 写的到期回原主机；无活跃进程与在跑任务的已摘登记（不见满 REG_GONE_S）收起并淘汰，#164、#431、#463）


# ---------------- 探针 ----------------
def probe_spec(cfg: dict, host: dict) -> dict:
    return {"mounts": [m["path"] for m in host["mounts"]],
            "checks": [{k: c[k] for k in ("id", "if", "cmd", "detail", "timeout") if k in c} for c in host["checks"]],
            # 本机的队列，以及已归还主机上由本机经共享盘代读的队列（readonly：只读文件，PID 属于别的机器，不查进程；已确认全跑完的带 done_sig 短路，#164）；
            # 算力池里的（pool，#78）同样代读，但清单是刚从别处搬回池里的：那边手上在跑的还在跑，current 里放行的主机不是这台的照 #95 按在跑算
            "queues": [{k: v for k, v in q.items() if k not in ("label", "host", "read_via", "reg", "reg_t", "reg_live", "reg_sleeping", "reg_stop", "reg_shared", "reg_home", "done_sig", "done_act")}
                       | ({"sleep_skip": True} if q.get("reg") else {})
                       | ({"readonly": True, **({"done_sig": q["done_sig"], "done_act": q.get("done_act")} if q.get("done_sig") else {})} if q["read_via"] else {})
                       | ({"pool": True} if is_shared_host(q["host"]) else {})
                       for q in cfg["queues"] if (q["read_via"] or q["host"]) == host["id"]],
            # 所有主机上显式登记的清单：共享盘上别的主机登记过的，自动发现时也要跳过
            "explicit_jobs": sorted({os.path.join(q["root"], q["jobs"]) for q in cfg["queues"] if not q["discover"]}),
            # worker 的状态：它在管、空着等资源的队列没有锁，不算掉了，显示它说的等待原因；被临时指令挡住的按暂停算
            "worker_status": host["worker_home"] + f"/hosts/{host['id']}/status.json", "worker_stale": STALE_S,
            "host": host["id"]}                  # current 里放行的主机不是这台时探针不查 PID（清单刚搬来、那台还在跑，#95）


def _reg_rank_ts(q: dict) -> float:
    """登记条目的可比时刻（epoch 秒，#843）：优先取 added_t，缺失时解析 added（兼容带时区偏移与旧版 naive），无有效时刻为 0。"""
    at = q.get("added_t")
    if isinstance(at, (int, float)) and not isinstance(at, bool):
        return float(at)
    ts = parse_time(q.get("added"))
    return float(ts) if ts is not None else 0.0


def reg_queues(cfg: dict, regs: list | None, mem: dict, t: float, slow: set | frozenset = frozenset()) -> tuple[list[dict], dict]:
    """项目的车道从哪来（#94）：monitor.toml 的 [[queues]] 加上本项目在各主机上的 worker 登记（全局快照的 regs，overview._regs 读的），返回 (队列, 新的 mem)。
    同一条清单（目录 + 清单）以登记为准：主机取登记所在的那台，id 与 label 沿用 monitor.toml 的；只在登记里有的成为新车道，
    id 是「目录末级名/清单」（撞了接目录的短哈希），排在 monitor.toml 的后面，按看板第一次见到的先后（同时见到的按清单路径）编号。
    同一清单登记在两台（#88）取在用的、再取登记晚的；主机清单里没有的主机（unlisted）、这轮没读到的（queues 为 None）不算。
    登记没了的再按上次见到的主机留 REG_KEEP_S，之后 monitor.toml 写了的回到它写的主机，没写的收起。
    登记“暂时看不到”不算没了（reg_live 仍为真，#614）：清单在搬（worker add 换主机或交给共享清单入口），目的地 worker 的状态还没跟上时
    regs 里哪儿都没有它：上次见到不满 REG_GONE_S，或同一共享域（config.home_key，独立主机各自一个）里有 worker 慢的主机（slow：工作台快照 worker_slow，它的登记取自旧状态）。
    通配符队列不动：登记过的清单进探针的 explicit_jobs，自动发现跳过它们。
    同一清单两台都登记时比的登记时刻各是那台容器的时钟（状态里的 added_t、登记文件的 added），差几分钟，只在两份登记相隔较久时分得准。
    只在登记里有的车道带 reg（跑完久了收起，_quiet）、reg_t（在用主机上的登记时刻）与 reg_live（这一轮登记还在，或暂时看不到）；monitor.toml 写的、登记改了主机的也带 reg_live；登记了的都带 reg_stop（登记的停法：
    算力池借过的主机还掉后，池的清单（pool._ours）看板搬回池里，别的照报 returned_unfinished）。
    mem：{清单路径: {id（只在登记里有的车道定下的 id，之后一直沿用）, host, root, jobs, first, seen, reg_t, reg_stop}}（项目状态目录的 reg_lanes.json，看板的时刻）。"""
    found: dict = {}
    for x in regs or []:
        if x.get("state") == "unlisted" or x.get("queues") is None:
            continue
        for q in x["queues"]:
            if q.get("project") != cfg["id"] or not q.get("root") or not q.get("jobs"):
                continue
            # 新旧：先比在不在用，同档内按 epoch 数值（优先 added_t，回退解析 added）比较，避免跨时区字符串字典序错排（#843）
            act = x.get("state") == "active"
            k, rank = list_path(q["root"], q["jobs"]), (act, _reg_rank_ts(q))
            if k not in found or rank > found[k][0]:
                found[k] = (rank, x["host"], x.get("state"), q, x.get("home"))
    new = {}
    for k, (_, hid, st, q, xhome) in found.items():
        om = mem.get(k) or {}
        # done_sig 仅对同一台仍处于已归还状态且同一份登记的清单有效；主机恢复使用（active）或重新登记后立即失效（#164）
        keep_done = st == "returned" and om.get("host") == hid and om.get("done_sig") is not None and om.get("reg_added") == q.get("added")
        new[k] = {"id": om.get("id"), "host": hid, "root": q["root"], "jobs": q["jobs"], "first": om.get("first", t), "seen": t,
                  "reg_t": q.get("added_t"), "reg_added": q.get("added"), "reg_stop": q.get("stop"),
                  "reg_shared": q.get("shared"),
                  **({"reg_home": xhome} if hid == DOMAIN else {}),   # 域每个 worker_home 一份（#671 B4）：config.with_queues 按它补域的合成主机
                  "sleeping": bool(q.get("sleeping")),
                  **({"done_sig": om["done_sig"], "done_act": om.get("done_act")} if keep_done else {})}
    new.update({k: m for k, m in mem.items() if k not in new and t - m.get("seen", 0) <= REG_KEEP_S})
    # 登记视图里一项按 config.reg_key 认（域每块盘一项）：同一个 host 的几项不互相顶
    unread = {reg_key(x.get("host"), x.get("home")) for x in regs or [] if x.get("queues") is None}
    home = {reg_key(x["host"], x["home"]): home_key({"id": x["host"], "worker_home": x["home"], "standalone": bool(x.get("standalone"))})
            for x in regs or [] if x.get("host") and x.get("home")}
    lag = {home[h] for h in slow if h in home}           # 有 worker 慢的主机的共享域（home_key：独立主机各自一个）：那台的登记取自旧状态，这里看不全
    # 项目的域盘按本轮看到的登记定（pool.domain_reg_homes，一个项目的域只在一块盘上，#699）：换盘后留在 REG_KEEP_S 里的旧车道不决定合成域主机在哪块盘
    dom_now = PO.domain_reg_homes(cfg["id"], {"regs": regs}) if regs is not None else {}
    dom_home = next(iter(dom_now.values())) if len(dom_now) == 1 else None

    def live_of(k: str, m: dict) -> bool:
        """这一轮登记还在，或暂时看不到（全局快照缺 regs、那台没读到、刚不见不满 REG_GONE_S、同一共享域有 worker 慢的主机）。"""
        rk = reg_key(m["host"], m.get("reg_home"))
        return (k in found or regs is None or rk in unread or t - (m.get("seen") or 0) < REG_GONE_S
                or home.get(rk) in lag)

    def rh(m: dict) -> dict:
        """车道带的 reg_home（只有域的车道带）：项目这一轮的域盘，没看到时沿用车道自己记的。"""
        h = (dom_home or m.get("reg_home")) if m["host"] == DOMAIN else None
        return {"reg_home": h} if h else {}
    out, used = [], set()
    for q in cfg["queues"]:
        k = None if q["discover"] else list_path(q.get("root"), q.get("jobs"))
        used.add(k)
        out.append(dict(q, host=new[k]["host"], reg_stop=new[k].get("reg_stop"), reg_shared=new[k].get("reg_shared"), **rh(new[k]),
                        reg_live=live_of(k, new[k])) if k in new else q)
    extra = sorted((k for k in new if k not in used), key=lambda k: (new[k]["first"], k))
    # 车道 id 定下来就记在 mem 里一直沿用（撞名的那条先没了，后一条也不改名：进度采样、挂起累计按 车道/任务 记）
    ids = {q["id"] for q in cfg["queues"]} | {new[k]["id"] for k in extra if new[k].get("id")}
    for k in extra:
        m = new[k]
        if not m.get("id") or m["id"] in {q["id"] for q in cfg["queues"]}:
            lid = os.path.basename(os.path.normpath(m["root"])) + "/" + m["jobs"]
            if lid in ids:
                lid += "@" + hashlib.sha1(os.path.normpath(m["root"]).encode()).hexdigest()[:6]
            ids.add(lid)
            new[k] = m = dict(m, id=lid)
        # reg：只在登记里有的车道，收起由 _quiet 判；reg_live：这一轮登记还在（登记没了、已 worker rm 满 REG_GONE_S 为 False，无活跃进程与在跑任务时收起并淘汰，#164、#431、#463；
        # 暂时看不到的不误标为已摘，live_of）；reg_sleeping：worker 已将该登记转休眠
        live = live_of(k, m)
        out.append({"id": m["id"], "host": m["host"], "root": m["root"], "jobs": m["jobs"], "reg": True, "reg_t": m.get("reg_t"), "reg_live": live,
                    "reg_sleeping": bool(m.get("sleeping")) if k in found else False, "reg_stop": m.get("reg_stop"), "reg_shared": m.get("reg_shared"), **rh(m),
                    **({"done_sig": m["done_sig"], "done_act": m.get("done_act")} if m.get("done_sig") else {})})
    return out, new


def reg_sig(regs: list | None) -> dict[str, frozenset]:
    """各项目的登记此刻在哪（全局快照的 regs，reg_queues 认的那几项）：{项目: {(主机, 清单路径)}}。看板每轮全局采集后比上一轮，
    变了的项目（搬了、登记了、撤了，含算力池放到某台，#78）当场叫醒它的采集线程（serve.Overview.once），车道不用再等一个项目采集间隔才跟过去。"""
    out: dict = {}
    for x in regs or []:
        if x.get("state") == "unlisted" or x.get("queues") is None:
            continue
        for q in x["queues"]:
            if q.get("project") and q.get("root") and q.get("jobs"):
                out.setdefault(q["project"], set()).add((x["host"], list_path(q["root"], q["jobs"])))
    return {k: frozenset(v) for k, v in out.items()}


def lanes_cfg(cfg: dict, glob_snap: dict, sd: Path, t: float, save: bool = True, apply_scope: bool = True) -> dict:
    """这一轮采集用的配置：按全局快照的登记拼好车道（reg_queues），并统一按项目级可用算力范围（projects.compute_scope，#417）收口主机列表（config.with_queues）。
    sd：项目状态目录（.labmon/，reg_lanes.json 在这里）；save=False 只看不记（labmon check）；apply_scope=False 保留 monitor.toml 原写主机供 labmon check 校验权限。"""
    f = sd / "reg_lanes.json"
    with _state_lock(f):
        slow = {str(e["id"]) for e in glob_snap.get("hosts") or [] if e.get("id") and e.get("worker_slow")}
        qs, mem = reg_queues(cfg, glob_snap.get("regs"), load_json(f, {}) or {}, t, slow)
        if save:
            save_json(f, mem)
    scope_hosts: list[str] | None = None
    running_hosts: set[str] | None = None
    pid = cfg.get("id")
    if apply_scope and pid and (PJ.compute(pid) is not None or user_hosts()):
        sc = PJ.compute_scope(pid)
        scope_hosts = list(dict.fromkeys([*sc["static_hosts"], *sc["pool_hosts"], *sc["borrowed_hosts"]]))
        # 登记已搬走但原主机上仍有本项目在跑的跨机任务时，将其纳入候选探测列表，交由 _prune_out_of_scope_hosts 按实际状态裁剪
        running_hosts = {
            str(e["id"]) for e in (glob_snap.get("hosts") or [])
            if e.get("id") and any(j.get("project") == pid for j in (e.get("status") or {}).get("running") or [])
        }
    return with_queues(cfg, qs, scope_hosts=scope_hosts, extra_hosts=running_hosts)


def run_probe(cfg: dict, host: dict) -> tuple[dict | None, str | None]:
    arg = base64.b64encode(json.dumps(probe_spec(cfg, host)).encode()).decode()
    if host["ssh"]:
        try:
            cmd = L.host_ssh_argv(host) + [f"{host['python']} - {arg}"]
        except ConfigError as e:
            return None, str(e)
    else:
        cmd = [host.get("python_local") or sys.executable, "-", arg]
    try:
        with open(HERE / "probe.py", encoding="utf-8") as src:
            r = (L.ssh_run if host["ssh"] else subprocess.run)(cmd, stdin=src, capture_output=True, text=True, timeout=120)
    except subprocess.TimeoutExpired:
        return None, "探针超时"
    except OSError as e:
        return None, str(e)
    if r.returncode != 0:
        return None, (r.stderr.strip().splitlines() or [f"退出码 {r.returncode}"])[-1][:200]
    try:
        return json.loads(r.stdout.strip().splitlines()[-1]), None
    except (ValueError, IndexError):
        return None, "探针输出不是 JSON：" + r.stdout[-200:]


# ---------------- 队列解析（每种类型一个函数）----------------
_QLOG_LINE_RE = re.compile(r"(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:[Zz]|[+-]\d\d:?\d\d)?) (开始|完成|失败) (\S+?)(?:（|\s|$)")


def _parse_queue_log(lines: list[str], tz_offset: int | float | None = None) -> dict:
    jobs: dict = {}
    for l in lines:
        m = _QLOG_LINE_RE.match(l)
        if not m:
            continue
        t = parse_time(m.group(1), tz_offset=tz_offset)
        if t is None:
            continue
        j = jobs.setdefault(m.group(3), {})
        if m.group(2) == "开始":
            j.update(start=t, end=None, rc=None)
        else:
            rc = re.search(r"退出码 (\d+)", l)
            j.update(end=t, rc=int(rc.group(1)) if rc else None)
    return jobs


def _cmd_deps(deps: list[str], deps_any: list[str], pid: str) -> list[list[str]]:
    """把 job_hints 解出的 deps/deps_any 经唯一 job_key 规范为与 plan['deps'] 一致的 [[项目, 任务(, 'any')]] 并去重保序。"""
    out, seen = [], set()
    for items, any_ok in ((deps, False), (deps_any, True)):
        for a in items:
            p, n = job_key(a, pid)
            k = (p, n, any_ok)
            if k not in seen:
                seen.add(k)
                out.append([p, n, "any"] if any_ok else [p, n])
    return out


def parse_gpu_queue(raw: dict, t: float, *, tz_offset: int | float | None = None) -> tuple[dict, list[dict]]:
    eff_tz = tz_offset if tz_offset is not None else raw.get("tz_offset")
    log = _parse_queue_log(raw.get("log_tail", []), tz_offset=eff_tz)
    marks = raw.get("marks", {})
    curs = {c["name"]: c for c in raw.get("current") or [] if c.get("alive")}   # 在跑的（并行清单有几个，#147）
    wk = raw.get("worker") or {}
    durs, plan = wk.get("dur") or {}, wk.get("plan") or {}   # worker 的 duration 算的预计时长、推演出的预计开始与结束（不归 worker 管的队列没有）
    jobs = []
    for j in raw.get("jobs", []):
        name = j["name"]
        lj = log.get(name, {})
        cmd = j.get("cmd")
        h = job_hints(cmd) if cmd is not None else None
        ngpu = j.get("ngpu")
        if ngpu is None and h is not None:
            ngpu = h["ngpu"]
        row = {"id": name, "est_min": j.get("est_min"), "dur": durs.get(name), "plan": plan.get(name), "ngpu": ngpu}
        if h and (h["deps"] or h["deps_any"]):
            row["_raw_deps"] = (h["deps"], h["deps_any"])
        if f"{name}.done" in marks or f"{name}.failed" in marks:
            row["status"] = "done" if f"{name}.done" in marks else "failed"
            row["end_ts"] = lj.get("end") or marks.get(f"{name}.done") or marks.get(f"{name}.failed")
            row["start_ts"] = lj.get("start") if lj.get("start") and lj["start"] <= row["end_ts"] else None
            if row["status"] == "failed" and lj.get("rc") in (130, 137, 143):
                row["killed"] = lj["rc"]                 # 被信号终止（Ctrl-C / kill -9 / kill），不是程序自己出错
        elif name in curs:
            cur = curs[name]
            row["status"] = "running"
            row["where"] = cur.get("host")               # current 里放行的主机（#95），_lane 定画到哪台
            # 运行中任务优先采用探针远端算好的可靠 epoch cur["t0"]，避免旧版 naive log_tail 跨时区错偏覆盖（#843）
            row["start_ts"] = cur.get("t0") or lj.get("start") or t
            m = re.search(r"(\d+)/(\d+)", cur.get("progress_line") or "")
            if m and int(m.group(2)) > 0:
                row["progress"] = [int(m.group(1)), int(m.group(2))]
            row["last_line"] = cur.get("last_line")
            row["log_mtime"] = cur.get("log_mtime")
            raw_ph = cur.get("phase")
            if isinstance(raw_ph, str):
                try:
                    norm_ph = EP.normalize_phase(raw_ph)
                except EP.EphemeralError:
                    norm_ph = None
                if norm_ph and norm_ph != "grace":
                    row["phase"] = norm_ph
            if cur.get("stopped"):
                row["suspended"] = True                  # 任务进程被 SIGSTOP 挂起（kill -CONT 恢复）
        else:
            row["status"] = "queued"
            if f"{name}.verify" in marks:              # 算力池共享队列里退出结果未知、等项目方核对后重试的行（#581）：还会跑，但不排、没有预计时刻
                row["verify"] = True
        jobs.append(row)
    lane = {"alive": bool(raw.get("lock_alive")), "pid": raw.get("lock_pid"), "state_dir": raw.get("state_dir"), "logs_dir": raw.get("logs_dir"),
            "paused": raw.get("paused") if not raw.get("lock_alive") else None,
            "managed": raw.get("worker") is not None, "waiting": wk.get("wait"), "held": wk.get("held"), "held_t": wk.get("held_t"), "dep": wk.get("dep"), "head": wk.get("head"), "bad": wk.get("bad") or {}, "stuck": wk.get("stuck"),
            **({"win_deadlock": True} if wk.get("win_deadlock") else {}),
            "cpu_wait": wk.get("cpu"),      # 队首一直因 CPU 被挡满 10 分钟（worker 定）后已挡的秒数
            "par": wk.get("par") or 1, "running_n": sum(j["status"] == "running" for j in jobs)}   # 清单声明的并行数与此刻在跑几行（#147）
    if wk.get("cycles"):
        lane["cycles"] = wk["cycles"]
    if wk.get("active_wait") and wk.get("dep") in DEAD_DEPS:
        lane["active_wait"] = True
    return lane, jobs


def parse_ephemeral_queue(raw: dict, t: float, *, tz_offset: int | float | None = None) -> tuple[dict, list[dict]]:
    """解析推模式临时主机上报的任务列表（ephemeral.as_probe，#213、#576、#740）。"""
    online = bool(raw.get("online"))
    phase = raw.get("phase") if online else None
    jobs = []
    for j in raw.get("jobs") or []:
        row: dict = {
            "id": j["id"], "status": j["status"], "est_min": j.get("est_min"),
            "dur": None, "plan": None,
            "start_ts": j.get("start_ts"), "end_ts": j.get("end_ts"),
            "last_line": j.get("last_line"), "log_mtime": j.get("log_mtime"),
        }
        if j.get("no_gpu"):
            row["ngpu"] = 0
            row["no_gpu"] = True
        elif j.get("gpus"):
            row["ngpu"] = len(j["gpus"])
        if j["status"] == "running" and phase:
            row["phase"] = EP.job_phase(j, phase)
        if j.get("progress"):
            row["progress"] = j["progress"]
        if j.get("artifact_dir"):
            row["artifact_dir"] = j["artifact_dir"]
        if j.get("fail_reason"):
            row["fail_reason"] = j["fail_reason"]
        if j["status"] == "failed" and j.get("rc") in (130, 137, 143):
            row["killed"] = j["rc"]
        jobs.append(row)
    lane = {
        "alive": online, "pid": None, "state_dir": None, "logs_dir": None,
        "paused": None, "managed": True, "waiting": None, "held": None, "held_t": None,
        "dep": None, "head": None, "bad": {}, "stuck": None, "cpu_wait": None,
        "par": 1, "running_n": sum(j["status"] == "running" for j in jobs),
        "ephemeral": True, "instance_id": raw.get("instance_id"),
        "phase": phase,
    }
    return lane, jobs


QUEUE_PARSERS = {"gpu_queue": parse_gpu_queue, "ephemeral": parse_ephemeral_queue}


# ---------------- 主体 ----------------
def _group_of(name: str, groups: list[dict], auto: bool = False) -> str | None:
    for g in groups:
        if ("prefix" in g and name.startswith(g["prefix"])) or ("match" in g and re.search(g["match"], name)):
            return g["id"]
    if auto:
        m = AUTO_GROUP_RE.match(name)
        if m:
            return m.group(0)                       # 自动分组的 id 即前缀本身（如 x5_），不会与配置里的 id 撞
    return None


def _last_act(q: dict, raw: dict) -> float:
    """车道最后一次活动（日志、锁、完成标记；没有为 0，0 任务未启动清单不取登记时刻，避免误触 no_work:）：收起判定与“暂时没实验”起点同一口径。"""
    return float(raw.get("activity") or max((raw.get("marks") or {}).values(), default=0) or 0)


def _sleeping_of(q: dict, raw: dict | None) -> bool:
    """这条队列此刻是不是已休眠（#164）：在用主机有探针现场结果时只认现场（raw.sleeping / raw.worker.sleeping），
    不因 worker 状态过期（raw.worker 为 None）误回退旧快照的 reg_sleeping；共享清单入口下的（池与域的共享队列）只看 raw.sleeping；其余才退回 reg_sleeping。"""
    if is_shared_host(q.get("host")):
        return bool(raw.get("sleeping")) if raw is not None else bool(q.get("reg_sleeping"))
    if raw is not None:
        return bool(raw.get("sleeping") or (raw.get("worker") or {}).get("sleeping"))
    return bool(q.get("reg_sleeping"))


def _quiet(q: dict, raw: dict | None, returned: bool, t: float) -> bool:
    """不是 monitor.toml 写明的车道（只在登记里有的、通配符自动发现的）收不收起（#117、#164、#431、#463）：
    - 这一轮没有这条清单的数据（刚登记、探针还没读到）：不收；
    - 探针已确认休眠短路（raw.sleeping）或已归还且确认全跑完短路（readonly_done）：立即收起；
    - 队列进程还在跑（已归还无代读除外）：不收；
    - 清单里还有在跑的任务：不收；
    - 已摘登记（worker rm，不见满 REG_GONE_S，reg_live 为 False）且无锁、无在跑任务（即便磁盘残留废弃清单仍有 queued/failed 行或目录已删导致 jobs_err）：立即收起；
    - 清单里还有排队的任务（现场读到的待办优先于任何旧休眠标记）：不收；
    - 其余情况下若已休眠（含算力池休眠）：立即收起；
    - 探针正文读取失败（jobs_err）：对在管清单与自动发现队列不误判为空清单或已跑完而收起；
    - 0 个任务的空清单：不出车道，立即收起；
    - 已归还主机上没有未完成也没有失败任务：立即收起；
    - 其余（在用主机上登记还在、有任务的，或有失败任务的，或自动发现的）：最后一次活动早于 hide_done_hours 的收起。"""
    if raw is None:
        return False
    if raw.get("sleeping") or raw.get("readonly_done"):
        return True
    if raw.get("lock_alive") and not (returned and not q.get("read_via")):
        return False
    jobs = QUEUE_PARSERS[q["type"]](raw, t)[1]
    if any(j["status"] == "running" for j in jobs):
        return False
    if q.get("reg") and not q.get("reg_live", True):
        return True
    if any(j["status"] == "queued" for j in jobs):
        return False
    if _sleeping_of(q, raw):
        return True
    if raw.get("jobs_err"):
        return False
    if "jobs" in raw and not jobs:
        return True
    if returned and "jobs" in raw and not any(j["status"] == "failed" for j in jobs):
        return True
    act = _last_act(q, raw)
    return not act or t - act > q["hide_done_hours"] * 3600


def _is_done_lane(q: dict, raw: dict | None, returned: bool, t: float) -> bool:
    """不是 monitor.toml 写明的车道是否已全成功跑完（无在跑、排队、失败，锁不在）：不占“车道 N”编号并在项目页折起（#164）。"""
    if not (q.get("reg") or q.get("discover")) or raw is None:
        return False
    if raw.get("lock_alive") and not (returned and not q.get("read_via")):
        return False
    jobs = QUEUE_PARSERS[q["type"]](raw, t)[1]
    return bool(jobs) and all(j["status"] == "done" for j in jobs)


def _lane_specs(cfg: dict, raw_by_host: dict, t: float) -> tuple[list[dict], float, list[dict]]:
    """配置里的队列 → 车道规格、收起的车道里最晚的一次活动（_no_work 用；没有收起的为 0）、收起的只在登记里有的车道 [{host, root, queue, last, sleeping}]
    （快照的 quiet：项目「管理」抽屉逐条清单里不列这些，#121、#164；last 是最后一次活动，没有为 0；sleeping：worker 已转休眠）。
    通配符队列按探针发现的清单展开；展开出的与只在登记里有的车道按 _quiet 收起，monitor.toml 写明的一直显示。
    车道是一台主机上的一条队列（一次一行；清单写了 `# labmon: par=N` 的同时跑至多 N 行，#147），不绑定实验（跑什么看任务归的计划项）。车道名在这里定：
    同一台主机上照配置顺序叫“车道 1”“车道 2”，写了 label（用途）的接在后面；收起的不占号，24 小时内全成功跑完的登记/自动发现车道标 done_lane 也不占号（叫“已跑完”）。页面、告警都用它。"""
    returned = {h["id"]: h["returned"] for h in cfg["hosts"]}
    out, last, hid = [], 0.0, []

    def keep(q: dict, raw: dict | None) -> None:
        nonlocal last
        ret = bool(returned[q["host"]])
        if _quiet(q, raw, ret, t):
            act = _last_act(q, raw) if raw else 0.0
            last = max(last, act)
            if q.get("reg"):
                hid.append({"host": q["host"], "root": q["root"], "queue": q["jobs"], "last": round(act), "sleeping": _sleeping_of(q, raw)})
        else:
            out.append((q, _is_done_lane(q, raw, ret, t)))
    for q in cfg["queues"]:
        found = ((raw_by_host.get(q.get("read_via") or q["host"]) or {}).get("queues") or {})
        if q.get("reg"):
            keep(q, found.get(q["id"]))
        elif not q["discover"]:
            out.append((q, False))
        else:
            for qid in sorted(k for k in found if k.startswith(q["id"] + ":")):
                keep(dict(q, id=qid), found[qid])
    n: dict = {}
    res = []
    for q, done_lane in out:
        if done_lane:
            res.append(dict(q, name="已跑完" + (f" {q['label']}" if q.get("label") else ""), done_lane=True))
        else:
            n[q["host"]] = n.get(q["host"], 0) + 1
            res.append(dict(q, name=f"车道 {n[q['host']]}" + (f" {q['label']}" if q.get("label") else "")))
    return res, last, hid


def _sync_returned_done(cfg: dict, raw_by_host: dict, sd: Path, t: float) -> None:
    """已归还主机经在用主机代读（read_via）的登记队列：全量读到后若确认无未完成无失败（立即收起），把清单 file_sig 与活动时刻记进 reg_lanes.json，
    后续探针只 stat 清单文件短路；若清单变动有了新行则清除 done_sig，及时报 returned_unfinished（#164）。"""
    f = sd / "reg_lanes.json"
    if not f.exists():
        return
    returned = {h["id"]: bool(h["returned"]) for h in cfg["hosts"]}
    with _state_lock(f):
        if not f.exists():
            return
        mem = load_json(f, {}) or {}
        changed = False
        for q in cfg["queues"]:
            if not (q.get("reg") and q.get("read_via") and returned.get(q["host"])):
                continue
            k = list_path(q.get("root"), q.get("jobs"))
            m = mem.get(k)
            if not isinstance(m, dict) or m.get("host") != q["host"]:
                continue
            raw = ((raw_by_host.get(q["read_via"]) or {}).get("queues") or {}).get(q["id"])
            if raw is None or raw.get("readonly_done") or raw.get("jobs_err"):
                continue
            sig = raw.get("jobs_sig")
            jobs = QUEUE_PARSERS[q["type"]](raw, t)[1]
            done = not any(j["status"] in ("running", "queued", "failed") for j in jobs)
            if done and sig:
                act = round(_last_act(q, raw))
                if m.get("done_sig") != sig or m.get("done_act") != act:
                    mem[k] = dict(m, done_sig=sig, done_act=act)
                    changed = True
            elif not done and "done_sig" in m:
                mem[k] = {kk: vv for kk, vv in m.items() if kk not in ("done_sig", "done_act")}
                changed = True
        if changed:
            save_json(f, mem)


def _prune_dead_reg_lanes(cfg: dict, probes: dict, sd: Path, t: float) -> None:
    """采集收尾及时淘汰 reg_lanes.json（#431）：对本轮已确认 reg=True、reg_live=False、
    本轮实时探针（probes[src][0]）读到结果且被 _quiet() 收起的条目直接移除，使其下一轮彻底退出 queues/explicit_jobs 与范围外主机探测。"""
    f = sd / "reg_lanes.json"
    if not f.exists():
        return
    returned = {h["id"]: bool(h["returned"]) for h in cfg["hosts"]}
    dead: dict[str, str] = {}
    for q in cfg["queues"]:
        if not (q.get("reg") and not q.get("reg_live", True)):
            continue
        src = q.get("read_via") or q["host"]
        p = (probes.get(src) or (None,))[0]
        raw = ((p or {}).get("queues") or {}).get(q["id"])
        if raw is None:
            continue
        if _quiet(q, raw, returned.get(q["host"], False), t):
            dead[list_path(q.get("root"), q.get("jobs"))] = q["host"]
    if not dead:
        return
    with _state_lock(f):
        if not f.exists():
            return
        mem = load_json(f, {}) or {}
        changed = False
        for k, hid in dead.items():
            m = mem.get(k)
            if isinstance(m, dict) and m.get("host") == hid:
                del mem[k]
                changed = True
        if changed:
            save_json(f, mem)


KEEP_LONG_S = 30 * 86400


def _long_term(state: dict, snap: dict, hist: list, cfg: dict, t: float) -> None:
    """时间线看长期要的几样（存 30 天）：采集在跑的区间（没采的时段页面标灰，不当成主机空闲），
    各主机每小时的平均 GPU 利用率（逐次采样只留 history_hours）：吃满程度，即逐次采样的 busy（worker 的近 10 分钟平均，只有保活时按 0，#51）
    再按小时平均；worker 不在、没有 busy 的那几次不记。11-17 之前的小时行是探针瞬时值、含保活，存满 30 天自然滚出。
    同时按小时平均 CPU 占用百分比（cpu_pct，#208）存 30 天供长窗口时间线叠画。"""
    gap = max(3 * cfg["interval"], 600)
    if "spans" not in state:                        # 第一次：用现有的逐次采样（history_hours 内）补出区间与每小时利用率
        state["spans"], state["util_h"], state["cpu_h"] = [], {}, {}
        for x in sorted((x for x in hist if x["t"] < t), key=lambda x: x["t"]):
            _add_util(state["util_h"], x.get("host"), x.get("busy"), x["t"])
            _add_hourly(state["cpu_h"], x.get("host"), x.get("cpu_pct"), x["t"])
            sp = state["spans"]
            if sp and x["t"] - sp[-1][1] <= gap:
                sp[-1][1] = round(x["t"])
            else:
                sp.append([round(x["t"]), round(x["t"])])
    elif "cpu_h" not in state:                      # #208 部署那次的迁移：旧 state.json 缺 cpu_h 时从已有 history 回填；各活跃项目采过一轮后（2026-12-27）可删
        state["cpu_h"] = {}
        for x in sorted((x for x in hist if x["t"] < t), key=lambda x: x["t"]):
            _add_hourly(state["cpu_h"], x.get("host"), x.get("cpu_pct"), x["t"])
    spans = state["spans"]
    if spans and t - spans[-1][1] <= gap:
        spans[-1][1] = round(t)
    else:
        spans.append([round(t), round(t)])
    state["spans"] = [s for s in spans if s[1] >= t - KEEP_LONG_S]
    snap["spans"] = state["spans"]
    uh, ch = state.setdefault("util_h", {}), state.setdefault("cpu_h", {})
    for h in snap["hosts"]:
        rec = next((x for x in reversed(hist) if x.get("host") == h["id"] and x["t"] == t), None)
        _add_util(uh, h["id"], (rec or {}).get("busy"), t)
        _add_hourly(ch, h["id"], (rec or {}).get("cpu_pct"), t)
    for k in uh:
        uh[k] = [r for r in uh[k] if r[0] >= t - KEEP_LONG_S]
    for k in ch:
        ch[k] = [r for r in ch[k] if r[0] >= t - KEEP_LONG_S]
    snap["util_hourly"] = {k: [[r[0], round(r[1] / r[2], 1)] for r in v] for k, v in uh.items()}
    snap["cpu_hourly"] = {k: [[r[0], round(r[1] / r[2], 1)] for r in v] for k, v in ch.items()}


def _add_hourly(store: dict, host: str | None, val: float | None, t: float) -> None:
    if not host or val is None:
        return
    rows = store.setdefault(host, [])
    hr = int(t // 3600 * 3600)
    if rows and rows[-1][0] == hr:
        rows[-1][1] += val
        rows[-1][2] += 1
    else:
        rows.append([hr, val, 1])


def _add_util(uh: dict, host: str | None, util: list | None, t: float) -> None:
    u = [v for v in util or [] if v is not None]
    if u:
        _add_hourly(uh, host, sum(u) / len(u), t)


def build(cfg: dict, probes: dict, out_dir: Path, lan: dict | None = None, glob_snap: dict | None = None) -> dict:
    """项目快照。probes：各主机的 (探针结果, 错误)；lan：lan.gather 给的内网状态，不在内网时远程主机这轮没探（沿用上次的数据，不计连不上）；
    glob_snap：工作台的全局快照（collect 读好的，不给就读一次）。
    步骤：主机（_hosts）→ 采样历史（_history）→ 队列到车道与任务（_lanes）→ 计划项（_groups）→ 主机级告警（_host_alerts）→ 暂时没实验（_no_work）。
    状态（进度采样、挂起、分段、自动归组的配色、各主机的连通状态）在 out_dir/.labmon/state.json，这里读一次、最后写一次。"""
    t = time.time()
    sd = out_dir / ".labmon"
    sd.mkdir(parents=True, exist_ok=True)
    state = load_json(sd / "state.json", {})
    hist_legacy = sd / "history.jsonl"
    hist = DB.read_history(cfg["id"], since=t - cfg["history_hours"] * 3600, legacy_path=hist_legacy)

    snap: dict = {"schema": SCHEMA, "id": cfg["id"], "title": cfg["title"], "generated": t, "refresh": cfg["refresh"], "interval": cfg["interval"], "hosts": [], "lanes": [], "jobs": [],
                  "groups": [], "alerts": [], "markers": cfg["markers"]}

    glob_snap = snapshot() if glob_snap is None else glob_snap   # 工作台的全局快照（上一轮的）：借来的主机现在怎样（borrow.check 算好的）、同机别的项目在 worker 上跑什么
    new_rows: list[dict] = []
    raw_by_host = _hosts(cfg, probes, lan is not None and not lan["ok"], glob_snap, snap, state, hist, sd, t, new_rows)
    _history(cfg, snap, state, hist, hist_legacy, t, new_rows)
    snap["gpu_mine"] = gpu_mine(cfg["id"], [h["id"] for h in snap["hosts"]], glob_snap, t)
    ratios, quiet = _lanes(cfg, snap, state, raw_by_host, t, glob_snap)
    _prune_out_of_scope_hosts(snap, cfg["id"], glob_snap)
    _sync_returned_done(cfg, raw_by_host, sd, t)
    _prune_dead_reg_lanes(cfg, probes, sd, t)
    _groups(cfg, snap, state, ratios)
    _host_alerts(cfg, snap, state, hist, glob_snap, t)
    _ephemeral_alerts(cfg, snap, raw_by_host, t)
    _no_work(cfg, snap, glob_snap, quiet, t)
    state.pop("idle_regs", None)                     # #164 已改由 worker 自动休眠，删除旧 idle_regs: 状态字段
    _storage(cfg, snap, glob_snap, t)
    _wait_gone(cfg, snap, out_dir, t)
    snap["thresholds"] = {"stale_s": stale_limit(cfg["interval"], cfg["alerts"]["stale_min"])}      # 页面据此标“数据过期”，与 labmon wait 同一门槛
    save_json(sd / "state.json", state)
    return snap


def _last_probe(path: Path) -> dict | None:
    """上一次存的探针结果（last_probe_*.json：掉线、已归还时沿用）。#147 之前存的队列 current 是单个对象（一条清单只有一个在跑的），
    读到就一次迁成列表、写回（已归还又没有代读的主机一直读这份，不迁会一直是旧形状）。#147 部署后各项目采过一轮就可删这段迁移。"""
    p = load_json(path, None)
    qs = [q for q in ((p or {}).get("queues") or {}).values() if isinstance(q, dict) and isinstance(q.get("current"), dict)]
    for q in qs:
        q["current"] = [q["current"]]
    if qs:
        save_json(path, p)
    return p


def _host_cpu(cg: dict, prev: dict | None, t: float, w_entry: dict | None) -> dict | None:
    """一台主机的 CPU 实时占用摘要（项目快照 hosts[].cpu，#208）：
    优先复用工作台全局快照里新鲜的 worker 状态（fleet.worker_fresh：内网、未掉线且 worker_up，读 info.cpu_used / cpu_quota / nproc / press.thr 与 throttle），
    没有 worker 或状态不新鲜时退回探针 cgroup 的 cpu_usage_ns 差分与 cpu_quota。
    占用百分比统一按 0–100% 封顶：有容器配额时 min(100, used / quota * 100)，无配额时按可用核数（nproc）换算。"""
    st = w_entry["status"] if worker_fresh(w_entry) else None
    info = (st or {}).get("info") or {}
    used = info.get("cpu_used")
    if used is None and prev and cg.get("cpu_usage_ns") and t > prev["t"]:
        used = max(0.0, (cg["cpu_usage_ns"] - prev["cpu_ns"]) / 1e9 / (t - prev["t"]))
    quota = info.get("cpu_quota") if st else cg.get("cpu_quota")
    cpus = info.get("nproc") if st else None
    denom = quota if quota and quota > 0 else (cpus if cpus and cpus > 0 else None)
    pct = round(min(100.0, max(0.0, float(used) / float(denom) * 100.0)), 1) if used is not None and denom else None
    thr = (info.get("press") or {}).get("thr") if st else None
    th = st.get("throttle") if st else None
    if used is None and quota is None and cpus is None and thr is None:
        return None
    out: dict = {"used": round(float(used), 2) if used is not None else None,
                 "quota": round(float(quota), 2) if quota is not None else None,
                 "cpus": int(cpus) if cpus else None,
                 "pct": pct}
    if thr is not None:
        out["thr"] = round(float(thr), 1)
    if th:
        out["throttled"] = True
        out["throttle_alert"] = bool(th.get("alert"))
        if th.get("for") is not None:
            out["throttle_for"] = th["for"]
    return out


def _owner_can_see_pool(pid: str, pool_id: str, pool_map: dict[str, dict]) -> bool:
    """项目主人是否有权查看共有池 pool_id：无主项目（归管理员）、管理员项目与该池成员可见，其余不透传池名（#251）。"""
    owner = U.owner_of(pid)
    if not owner:
        return True
    role = ((U._read()["users"].get(owner) or {}).get("role")) or "user"
    return PO.member(U.Ident(owner, role, frozenset(), "internal", ""), pool_id, pool_map=pool_map)


def _owner_is_admin(pid: str) -> bool:
    """项目主人是否为管理员（无主项目默认归管理员）。"""
    owner = U.owner_of(pid)
    if not owner:
        return True
    return ((U._read()["users"].get(owner) or {}).get("role") or "user") == "admin"


def _hosts(cfg: dict, probes: dict, lan_off: bool, glob_snap: dict, snap: dict, state: dict, hist: list, sd: Path, t: float, new_rows: list[dict] | None = None) -> dict:
    """各主机：探针结果到 snap["hosts"]（GPU、cgroup、挂载点、自定义检查），连不上的沿用上次存的 last_probe_*.json 并标过期，
    已归还的只留一张标注卡片；这一轮的采样追加到 hist；连通状态（link_step）与磁盘余量的告警。返回各主机的探针原始结果（车道按它读队列）。"""
    hstate, alerts = state.setdefault("hosts", {}), snap["alerts"]
    raw_by_host = {}
    w_hosts = {e["id"]: e for e in glob_snap.get("hosts", [])}
    lent = {e["id"]: e["borrow"] for e in glob_snap.get("hosts", []) if e.get("borrow")}   # 借来的主机：没有就用主机清单里记的
    busy = {e["id"]: e["busy"] for e in glob_snap.get("hosts", []) if e.get("busy")}       # 各卡的吃满程度（工作台那一轮 overview.gpu_busy 算好的，#51）
    busy_ops = FO.busy_ops()
    owner_admin = _owner_is_admin(cfg["id"])
    try:
        pm = pools()
    except ConfigError:
        pm = {}
    for h in cfg["hosts"]:
        p, err = probes[h["id"]]
        hs = hstate.setdefault(h["id"], {})           # 连通状态（health.link_step 记的 fails / since / down）与 idle_since
        last_path = sd / f"last_probe_{re.sub(r'[^A-Za-z0-9_.-]', '_', h['id'])}.json"
        if h.get("pool"):
            # 算力池（#24）：一张小卡，没有 GPU 与挂载点；连没连上看代读池车道的那台（q 的 read_via）
            rv = next((q["read_via"] for q in cfg["queues"] if q["host"] == h["id"] and q.get("read_via")), None)
            snap["hosts"].append({"id": h["id"], "label": h["label"], "pool": True, "ok": bool(rv) and probes.get(rv, (None,))[0] is not None,
                                  "error": None if rv else "没有在用的自用主机代读池里的清单"})
            raw_by_host[h["id"]] = None
            continue
        if h.get("reader_only"):
            # 只替算力池代读、不是本项目的主机：读到的只用来解析池车道，不进项目快照（主机卡、采样历史、告警都不要）
            if p is None:
                p = _last_probe(last_path)
            else:
                save_json(last_path, p)
            raw_by_host[h["id"]] = p
            continue
        hcaps = host_caps(h)
        if hcaps.link == "push":
            # 推模式临时主机（#213、#366）：数据来自服务端状态文件，不走 SSH/link_step，掉线与云盘统一归并到 host_down / disk_low（#715）
            online = bool(p and p.get("online"))
            released = (not online) and bool(p and p.get("released"))
            release_reason = p.get("release_reason") if released else None
            grace_until = p.get("grace_until") if (p and online) else None
            hd = {"id": h["id"], "label": h["label"], "ephemeral": True, "ok": online,
                  "released": released, "release_reason": release_reason,
                  "grace_until": grace_until,
                  "phase": EP.effective_phase(p.get("phase"), online=online, grace_until=grace_until) if p else None,
                  "handover_until": p.get("handover_until") if (p and online) else None,
                  "want_stop": bool(p.get("want_stop")) if (p and online) else False,
                  "error": None if (online or released) else (p.get("down_reason") or err or "已离线" if p else err),
                  "instance_id": p.get("instance_id") if p else None,
                  "started_at": p.get("started_at") if p else None,
                  "ttl_end": (p.get("ttl_end") if p.get("ttl_end") is not None else EP.ttl_end(p.get("started_at"))) if (p and online) else None,
                  "down_at": p.get("down_at") if (p and not online) else None,
                  "accel": p.get("accel") if p else None,
                  "spec": p.get("spec") if p else None,      # 规格（#677，ephemeral.spec_of）：页面经 common.js ephemeralSpec 分组
                  "cu_rate": p.get("cu_rate") if p else None}
            if p and p.get("running_n") is not None:
                hd["running_n"] = int(p["running_n"])
            if p and p.get("age") is not None:
                hd["age"] = p["age"]
            raw_by_host[h["id"]] = p
            rec = {"t": t, "host": h["id"], "ok": online}
            if p:
                gp = p.get("gpu") or []
                cg = p.get("cgroup") or {}
                hd.update(gpus=gp, gpu_procs=[], cgroup=cg, loadavg=None)
                bi = {b["i"]: b for b in busy.get(h["id"]) or []}
                if bi:
                    hd["busy"] = [bi.get(g.get("index"), {"i": g.get("index")}) for g in gp]
                if online:
                    if any(b.get("m10") is not None for b in bi.values()):
                        rec["busy"] = [bi.get(g.get("index"), {}).get("m10") for g in gp]
                    rec.update(util=[g.get("util") for g in gp],
                               mem=[g.get("mem_used") for g in gp], ram=cg.get("mem_rss"))
                    cpu_pct = p.get("cpu_pct")
                    cpu_cnt = p.get("cpu_count")
                    if cpu_pct is not None:
                        rec["cpu_pct"] = round(min(100.0, max(0.0, float(cpu_pct))), 1)
                        used_c = round(rec["cpu_pct"] / 100.0 * cpu_cnt, 2) if cpu_cnt else None
                        hd["cpu"] = {"used": used_c, "quota": float(cpu_cnt) if cpu_cnt else None,
                                     "cpus": (int(cpu_cnt) if cpu_cnt == int(cpu_cnt) else round(float(cpu_cnt), 4)) if cpu_cnt else None,
                                     "pct": rec["cpu_pct"]}
                        hd["cpu_pct"] = rec["cpu_pct"]
                hd["mounts"] = []
                for s in p.get("storage") or []:
                    tot_gb = float(s.get("total_gb") or 0.0)
                    av_gb = float(s.get("avail_gb") or 0.0)
                    kind = s.get("kind") or "local"
                    min_gb = EP.CLOUD_LOW_GB if kind == "cloud" else None
                    md = {"path": s["path"], "label": s.get("label") or s["path"], "kind": kind,
                          "total_gb": tot_gb, "avail_gb": av_gb,
                          "used_pct": max(0.0, min(100.0, (1.0 - av_gb / tot_gb) * 100.0)) if tot_gb > 0 else None,
                          "min_gb": min_gb}
                    hd["mounts"].append(md)
                    if online:
                        rec.setdefault("disk", {})[md["path"]] = round(av_gb, 2)
                        if kind == "cloud" and av_gb < EP.CLOUD_LOW_GB:
                            alerts.append(disk_low_alert(hcaps, h["id"], h["label"], md["path"], md["label"], av_gb, min_gb=EP.CLOUD_LOW_GB))
                hd["checks"] = []
            if online:
                if new_rows is not None and _should_persist_hist(
                    hist, rec, cfg["interval"],
                    gpu_idle_util=(cfg.get("alerts") or {}).get("gpu_idle_util"),
                    raw_util=True,
                ):
                    new_rows.append(rec)
                hist.append(rec)
            CP.attach_caps(hd, h)
            snap["hosts"].append(hd)
            continue
        if h["returned"]:
            # 已归还：只留一张标注卡片；没有代读主机的队列沿用归还前最后一次采到的状态
            hs.update(fails=0, down=None)
            raw_by_host[h["id"]] = _last_probe(last_path)
            rhd: dict = {"id": h["id"], "label": h["label"], "ok": False, "returned": h["returned"], "error": "已归还"}
            if h.get("out_of_scope"):
                rhd["out_of_scope"] = True
            CP.attach_caps(rhd, h, pool_map={})
            snap["hosts"].append(rhd)
            continue
        bop = busy_ops.get(h["id"])
        # 掉线判定与工作台同一处（link_step：连续至少 2 次、持续 DOWN_S 秒连不上才算）；在途平台操作期间连不上是预期的，暂停计数且保留既有健康历史（#562）
        if not (p is None and bop):
            if link_step(hs, None if lan_off and LK.needs_lan(h, caps=hcaps) else p is not None, t) == "down":
                hs["down"] = err
        hd: dict = {"id": h["id"], "label": h["label"], "ok": p is not None, "error": err, "borrow": lent.get(h["id"]) or h.get("borrow")}
        if hcaps.source == "ephemeral":
            hd.update({
                "ephemeral": True,
                "transport": "agent",
                "mode": "agent",
                "project": h.get("project"),
                "instance_id": h.get("instance_id"),
                "started_at": h.get("started_at"),
                "ttl_end": h.get("ttl_end") if h.get("ttl_end") is not None else EP.ttl_end(h.get("started_at")),
                "accel": h.get("accel"),
                "spec": h.get("spec"),
                "cu_rate": h.get("cu_rate"),
                "released": False,
                "release_reason": None,
                "grace_until": h.get("grace_until"),
                "phase": h.get("phase"),
                "handover_until": h.get("handover_until"),
                "artifact_dir": h.get("artifact_dir"),
                "want_stop": bool(h.get("want_stop")),
            })
        if bop:
            ov = FO.op_view(bop["kind"], admin=owner_admin)
            hd["op_kind"], hd["op_label"] = ov["kind"], ov["label"]
        if h.get("out_of_scope"):
            hd["out_of_scope"] = True
        le = (w_hosts.get(h["id"]) or {}).get("lease_end")
        if le is None and h.get("lease_until"):
            le = lease_end(None, None, h.get("lease_until"))
        if le is not None:
            hd["lease_end"] = le
        hp = host_pool(h["id"], pm) if pm else None
        if hp and _owner_can_see_pool(cfg["id"], hp["id"], pm):
            hd["pool_id"], hd["pool_label"] = hp["id"], hp["label"]
        if p is None:
            p = _last_probe(last_path)            # 显示上一次的数据，并标明过期
            hd["stale"] = p is not None
            hd["last_ok"] = p["t"] if p else None
        else:
            save_json(last_path, p)
        raw_by_host[h["id"]] = p
        if hs.get("down") and not bop:
            alerts.append(host_down_alert(hcaps, h["id"], h["label"], fails=hs["fails"], since=hs["since"], err=err))
        if hcaps.platform_ops == "remind" and le is not None:
            exp_a = host_expiring_lease_alert(h["id"], h["label"], float(le), t)
            if exp_a is not None:
                alerts.append(exp_a)
        rec = {"t": t, "host": h["id"], "ok": hd["ok"]}
        if p:
            gp = [dict(g) for g in (p.get("gpu") or [])]
            we = w_hosts.get(h["id"])
            wst = we.get("status") if we and we.get("worker_up") else None
            if wst:
                wg_list = (wst.get("info") or {}).get("gpus") or []
                ru = set((wst.get("room") or {}).get("unacct") or ())
                if not gp and wg_list:
                    # 无 nvidia-smi 的主机（如 Apple Silicon MPS）：直接由 worker 状态补出逻辑 GPU 列表
                    gp = [{
                        "index": wg.get("i", idx),
                        "name": wg.get("name") or "",
                        "util": wg.get("util"),
                        "mem_used": wg.get("used"),
                        "mem_total": wg.get("total"),
                        "temp": None,
                        "power": None,
                        "power_limit": None,
                        **({"backend": wg["backend"]} if wg.get("backend") else {}),
                        **({"unacct_mb": wg["unacct_mb"]} if wg.get("unacct_mb") else {}),
                        **({"unacct_paused": True} if wg.get("uuid") in ru else {}),
                    } for idx, wg in enumerate(wg_list)]
                elif gp:
                    wgs = {g.get("i"): g for g in wg_list}
                    for g in gp:
                        wg = wgs.get(g.get("index"))
                        if wg:
                            if wg.get("backend"):
                                g["backend"] = wg["backend"]
                            if wg.get("unacct_mb"):
                                g["unacct_mb"] = wg["unacct_mb"]
                            if wg.get("uuid") in ru:
                                g["unacct_paused"] = True
            cg = p.get("cgroup") or {}
            hd.update(gpus=gp, gpu_procs=p.get("gpu_procs") or [], cgroup=cg, loadavg=p.get("loadavg"))
            bi = {b["i"]: b for b in busy.get(h["id"]) or []}
            if bi:
                hd["busy"] = [bi.get(g.get("index"), {"i": g.get("index")}) for g in gp]     # 与 gpus 一一对应；页面上 utilText 出字
            if hd["ok"]:
                if any(b.get("m10") is not None for b in bi.values()):   # 各卡近 10 分钟的吃满程度（worker 刚起、样本不够时没有）：时间线主机行的浅底、利用率小图、每小时平均与 gpu_idle 都按它
                    rec["busy"] = [bi.get(g.get("index"), {}).get("m10") for g in gp]
                rec.update(util=[g.get("util") for g in gp], mem=[g.get("mem_used") for g in gp],
                           cpu_ns=cg.get("cpu_usage_ns"), cpu_quota=cg.get("cpu_quota"), ram=cg.get("mem_rss"))
                prev = next((x for x in reversed(hist) if x.get("host") == h["id"] and x.get("cpu_ns")), None)
                cpu = _host_cpu(cg, prev, t, w_hosts.get(h["id"]))
                if cpu:
                    hd["cpu"] = cpu
                    if cpu.get("pct") is not None:
                        rec["cpu_pct"] = cpu["pct"]
            hd["cpu_pct"] = rec.get("cpu_pct")
            # 磁盘
            hd["mounts"] = []
            for m in h["mounts"]:
                d = (p.get("mounts") or {}).get(m["path"])
                if not d:
                    continue
                md = {"path": m["path"], "label": m["label"], "total_gb": d["total"] / GIB, "avail_gb": d["avail"] / GIB,          # 探针给字节；页面与告警一律 GiB
                      "used_pct": d["used"] / d["total"] * 100 if d["total"] else None, "min_gb": m.get("min_gb")}
                hd["mounts"].append(md)
                if hd["ok"]:
                    rec.setdefault("disk", {})[m["path"]] = round(md["avail_gb"], 2)
                if hd["ok"] and ((m.get("min_gb") is not None and md["avail_gb"] < m["min_gb"]) or
                                 (m.get("max_used_pct") is not None and (md["used_pct"] or 0) > m["max_used_pct"])):
                    alerts.append(disk_low_alert(hcaps, h["id"], h["label"], m["path"], m["label"], md["avail_gb"], min_gb=m.get("min_gb")))
            if hcaps.source == "ephemeral":
                seen_mp = {m["path"] for m in hd["mounts"]}
                for s in h.get("storage") or []:
                    sp = s.get("path")
                    if not sp or sp in seen_mp:
                        continue
                    seen_mp.add(sp)
                    tot_gb = float(s.get("total_gb") or 0.0)
                    av_gb = float(s.get("avail_gb") or 0.0)
                    skind = s.get("kind") or "local"
                    min_gb = EP.CLOUD_LOW_GB if skind == "cloud" else None
                    md = {"path": sp, "label": s.get("label") or sp, "kind": skind,
                          "total_gb": tot_gb, "avail_gb": av_gb,
                          "used_pct": max(0.0, min(100.0, (1.0 - av_gb / tot_gb) * 100.0)) if tot_gb > 0 else None,
                          "min_gb": min_gb}
                    hd["mounts"].append(md)
                    if hd["ok"]:
                        rec.setdefault("disk", {})[sp] = round(av_gb, 2)
                        if skind == "cloud" and av_gb < EP.CLOUD_LOW_GB:
                            alerts.append(disk_low_alert(hcaps, h["id"], h["label"], sp, md["label"], av_gb, min_gb=EP.CLOUD_LOW_GB))
            # 自定义检查
            ck = {c["id"]: c for c in p.get("checks") or []}
            hd["checks"] = [{"id": c["id"], "label": c["label"], **{k: ck.get(c["id"], {}).get(k) for k in
                                                                   ("state", "out", "detail")}} for c in h["checks"]]
        if new_rows is not None and _should_persist_hist(hist, rec, cfg["interval"], gpu_idle_util=(cfg.get("alerts") or {}).get("gpu_idle_util")):
            new_rows.append(rec)
        hist.append(rec)
        # 透传脱敏运行态摘要（纯布尔/数字，绝不含他人任务名或路径，#690 U3a / #723），供项目页 hostState() 与工作台 100% 等价
        we_state = w_hosts.get(h["id"])
        if hd["ok"] and isinstance(we_state, dict) and not we_state.get("error") and not we_state.get("lan_off"):
            hd["worker_up"] = bool(we_state.get("worker_up"))
            if we_state.get("worker_slow"):
                hd["worker_slow"] = True
            if we_state.get("age") is not None:
                hd["age"] = we_state["age"]
            if we_state.get("status") is None and not we_state.get("worker_up") and not we_state.get("worker_slow"):
                hd["worker_none"] = True
            wst_s = we_state.get("status") if we_state.get("worker_up") and isinstance(we_state.get("status"), dict) else None
            if wst_s is not None:
                hd["running_n"] = len(wst_s.get("running") or []) + len(wst_s.get("external") or [])
                if any(isinstance(o, dict) and o.get("kind") == "drain" for o in (wst_s.get("overrides") or [])):
                    hd["draining"] = True
                if (wst_s.get("gate") or {}).get("on"):
                    hd["mem_gate"] = True
                if (wst_s.get("disk_gate") or {}).get("on") or ((we_state.get("work_disk") or {}).get("disk_gate") or {}).get("on"):
                    hd["disk_gate"] = True
        _src_h = {**h, **({"borrow": hd["borrow"]} if hd.get("borrow") else {}), **({"lease_end": hd["lease_end"]} if "lease_end" in hd else {})}
        CP.attach_caps(
            hd,
            _src_h,
            pool_map=pm if hd.get("pool_id") else {},
            pool_label=hd.get("pool_label"),
            holder=(hd.get("borrow") or {}).get("holder"),
        )
        snap["hosts"].append(hd)
    return raw_by_host


HISTORY_WINDOW_S = 24 * 3600
HISTORY_MAX_PTS = 360
HISTORY_KEYS = ("t", "host", "ok", "util", "busy", "mem", "cpu_pct", "ram", "disk")


def _downsample_history(rows: list[dict], t: float, *, window_s: int = HISTORY_WINDOW_S, max_pts: int = HISTORY_MAX_PTS) -> tuple[list[dict], int | None]:
    """对项目快照 snap["history"] 按主机保真降采样（#504）：
    - 先按 window_s（默认 24h）过滤并裁剪到 HISTORY_KEYS；
    - 所有主机点数均 <= max_pts 时原样返回 (recent, None)，零损失；
    - 任一主机点数超过 max_pts 时，仅对超限主机按 step = max(60, window_s // max_pts) 分桶：
      同桶内 ok!=False 正常点合并为 1 条（t 取桶末点，util/busy/mem 按同卡位、cpu_pct 与 disk 按同挂载点求 1 位小数均值，ram 取整型均值）；
      仅含 ok==False 的掉线桶保留 1 条 ok=False 断档点；每台主机始终保留最新 1 条原始采样。"""
    recent = [{k: x[k] for k in HISTORY_KEYS if x.get(k) is not None}
              for x in rows if x.get("t") is not None and t - x["t"] <= window_s]
    by_host: dict[str, list[dict]] = {}
    for x in recent:
        by_host.setdefault(x.get("host"), []).append(x)
    if not any(len(pts) > max_pts for pts in by_host.values()):
        return recent, None

    step = max(60, int(window_s // max_pts))
    out: list[dict] = []
    for h, pts in by_host.items():
        pts = sorted(pts, key=lambda x: x["t"])
        if len(pts) <= max_pts:
            out.extend(pts)
            continue
        buckets: dict[int, list[dict]] = {}
        for p in pts:
            buckets.setdefault(int(p["t"] // step), []).append(p)
        h_out: list[dict] = []
        for b in sorted(buckets):
            bpts = buckets[b]
            ok_pts = [p for p in bpts if p.get("ok") is not False]
            if not ok_pts:
                h_out.append({"t": bpts[-1]["t"], "host": h, "ok": False})
                continue
            agg: dict = {"t": ok_pts[-1]["t"], "host": h, "ok": True}
            for lk in ("util", "busy", "mem"):
                lists = [p[lk] for p in ok_pts if isinstance(p.get(lk), list) and p[lk]]
                if lists:
                    width = max(len(v) for v in lists)
                    avg_list = []
                    for i in range(width):
                        vals = [v[i] for v in lists if i < len(v) and v[i] is not None]
                        avg_list.append(round(sum(vals) / len(vals), 1) if vals else 0.0)
                    agg[lk] = avg_list
            cpus = [p["cpu_pct"] for p in ok_pts if p.get("cpu_pct") is not None]
            if cpus:
                agg["cpu_pct"] = round(sum(cpus) / len(cpus), 1)
            rams = [p["ram"] for p in ok_pts if p.get("ram") is not None]
            if rams:
                agg["ram"] = int(round(sum(rams) / len(rams)))
            disks = [p["disk"] for p in ok_pts if isinstance(p.get("disk"), dict) and p["disk"]]
            if disks:
                m_vals: dict[str, list[float]] = {}
                for d in disks:
                    for mp, val in d.items():
                        if val is not None:
                            m_vals.setdefault(mp, []).append(val)
                if m_vals:
                    agg["disk"] = {mp: round(sum(vs) / len(vs), 1) for mp, vs in m_vals.items()}
            h_out.append(agg)
        last = pts[-1]
        if h_out and h_out[-1]["t"] == last["t"]:
            h_out[-1] = last
        else:
            h_out.append(last)
        out.extend(h_out)
    out.sort(key=lambda x: x["t"])
    return out, step


HISTORY_MIN_GAP_S = 30


def _hist_gpu_active(rec: dict, thresh: float, *, raw_util: bool = False) -> bool:
    """判断一条历史采样是否达到 GPU 活跃阈值（_host_alerts、_should_persist_hist 与 _compact_history_rows 共用唯一口径，#542）。
    raw_util=True（按时计费临时实例，无 ka.sh 保活）优先看瞬时 util，避免 10 分钟滑窗 m10 与收紧后的空转窗口叠加延迟止损（#726）。"""
    vals = (rec.get("util") or rec.get("busy")) if raw_util else (rec.get("busy") or rec.get("util"))
    return bool(rec.get("ok")) and max([u or 0 for u in vals or [0]]) >= thresh


def _should_persist_hist(
    hist: list[dict],
    rec: dict,
    interval: float,
    *,
    gpu_idle_util: float | None = None,
    raw_util: bool = False,
) -> bool:
    """判断本轮单机采样是否应追加落盘到 SQLite history 表（写入防抖，#542/#511）：
    - hist 中无该主机记录、ok 状态翻转、或 GPU 活跃状态跨过 gpu_idle_util 阈值时立即落盘（避免吞掉中断空转判定的活跃脉冲）；
    - 否则距该主机最后一条历史记录至少间隔 min(HISTORY_MIN_GAP_S, max(5, interval // 2)) 秒才落盘；
    - 跳过落盘时本轮内存 hist 仍照常保留 rec，不影响 _long_term、当前快照与下轮 cpu_ns 差分。"""
    hid = rec.get("host")
    last = next((x for x in reversed(hist) if x.get("host") == hid), None)
    if last is None:
        return True
    if bool(last.get("ok")) != bool(rec.get("ok")):
        return True
    if gpu_idle_util is not None and _hist_gpu_active(rec, gpu_idle_util, raw_util=raw_util) != _hist_gpu_active(last, gpu_idle_util, raw_util=raw_util):
        return True
    min_gap = min(HISTORY_MIN_GAP_S, max(5, int(interval) // 2))
    try:
        return float(rec["t"]) - float(last["t"]) >= min_gap
    except (KeyError, TypeError, ValueError):
        return True


def _compact_history_rows(
    rows: list[dict],
    t: float,
    *,
    keep_s: float,
    step: int,
    gpu_idle_util: float | None = None,
    raw_util_hosts: set[str] | frozenset[str] = frozenset(),
) -> list[dict]:
    """按主机最小步长 step 保真压实历史采样行（#542/#511）：
    - 仅保留 t >= t - keep_s 的有效行；
    - 每台主机按 step 分桶保留同桶最新 1 条原始完整行（完整保留 cpu_ns/cpu_quota/ram/disk/busy/util/mem 等字段）；
    - 若同桶内含越过 gpu_idle_util 阈值的活跃点，亦保留该桶最新 1 条活跃点，避免压没中断空转判定的活跃样本
      （raw_util_hosts 中的按时计费临时实例按 raw_util=True 与 _host_alerts 同口径判定，#726）；
    - 强制保留每台主机的 ok 状态翻转前后点与最新 2 条完整原始行。"""
    cutoff = t - keep_s
    by_host: dict = {}
    for r in rows:
        if not isinstance(r, dict):
            continue
        rt = r.get("t")
        if not isinstance(rt, (int, float)) or isinstance(rt, bool) or rt < cutoff:
            continue
        by_host.setdefault(r.get("host"), []).append(r)

    out: list[dict] = []
    step_eff = max(1, int(step))
    for hid, pts in by_host.items():
        pts.sort(key=lambda x: x["t"])
        n = len(pts)
        if n <= 2:
            out.extend(pts)
            continue
        use_raw = hid in raw_util_hosts
        keep_idx: set[int] = {n - 1, n - 2}
        bucket_last: dict[int, int] = {}
        bucket_active_last: dict[int, int] = {}
        for i, p in enumerate(pts):
            b = int(p["t"] // step_eff)
            bucket_last[b] = i
            if gpu_idle_util is not None and _hist_gpu_active(p, gpu_idle_util, raw_util=use_raw):
                bucket_active_last[b] = i
            if i > 0 and bool(p.get("ok")) != bool(pts[i - 1].get("ok")):
                keep_idx.add(i - 1)
                keep_idx.add(i)
        keep_idx.update(bucket_last.values())
        keep_idx.update(bucket_active_last.values())
        out.extend(pts[i] for i in sorted(keep_idx))
    out.sort(key=lambda x: x["t"])
    return out


def _maybe_compact_history(cfg: dict, hist: list[dict], project_key: str, t: float, rows_to_append: list[dict]) -> bool:
    """检测到项目历史（如旧超密 history.jsonl 迁移后）单机超密时，自动保真压实并单事务写回 SQLite（#542/#511）。
    正常密度立即返回 False 零开销；返回 True 表示已含本轮新行写库完成。"""
    keep_s = float(cfg["history_hours"]) * 3600.0
    step = max(HISTORY_MIN_GAP_S, min(int(cfg["interval"]), 60))
    per_host_limit = max(1200, int(keep_s // step) + 200)
    counts: dict = {}
    for x in hist:
        if isinstance(x, dict):
            h = x.get("host")
            counts[h] = counts.get(h, 0) + 1
    if not any(c > per_host_limit for c in counts.values()):
        return False

    gpu_idle_util = (cfg.get("alerts") or {}).get("gpu_idle_util")
    disk_rows = DB.read_history(project_key, since=t - keep_s)
    extra = list(rows_to_append)
    cur_seen = {(r.get("host"), r.get("t")) for r in extra if isinstance(r, dict)}
    for r in hist:
        if isinstance(r, dict) and r.get("t") == t and (r.get("host"), r.get("t")) not in cur_seen:
            extra.append(r)
            cur_seen.add((r.get("host"), r.get("t")))
    seen_tail = {(r.get("host"), r.get("t")) for r in disk_rows if isinstance(r, dict)}
    merged = list(disk_rows)
    for r in extra:
        if isinstance(r, dict) and (r.get("host"), r.get("t")) not in seen_tail:
            merged.append(r)
            seen_tail.add((r.get("host"), r.get("t")))
    raw_util_hosts = frozenset(h["id"] for h in cfg.get("hosts") or () if supports(host_caps(h), "gpu_idle_tight")[0])
    slim = _compact_history_rows(merged, t, keep_s=keep_s, step=step, gpu_idle_util=gpu_idle_util, raw_util_hosts=raw_util_hosts)
    if len(slim) >= len(merged) * 0.9:
        return False
    DB.replace_history(project_key, slim)
    hist[:] = slim
    return True


def _history(cfg: dict, snap: dict, state: dict, hist: list, hist_path: Path | None, t: float, new_rows: list[dict] | None = None) -> None:
    """采样历史：写入内置 SQLite history 表（超密历史自动保真压实，否则增量追加并按 history_hours 索引裁剪，零全文件重写），
    长期的区间与每小时利用率（_long_term），快照里带近 24 小时的（超限时保真降采样）。"""
    project_key = str(cfg.get("id") or "") or (f"__path__:{hist_path.parent}" if hist_path is not None else "__anon__")
    rows_to_append = hist if new_rows is None else new_rows
    if not _maybe_compact_history(cfg, hist, project_key, t, rows_to_append):
        if rows_to_append:
            DB.append_history(project_key, rows_to_append, keep_s=cfg["history_hours"] * 3600, t=t, legacy_path=hist_path)
    _long_term(state, snap, hist, cfg, t)
    snap["history"], hist_step = _downsample_history(hist, t)
    if hist_step is not None:
        snap["history_step"] = hist_step
    else:
        snap.pop("history_step", None)


def _lanes(cfg: dict, snap: dict, state: dict, raw_by_host: dict, t: float, glob_snap: dict | None = None) -> tuple[dict, float]:
    """队列 → 车道与任务（每条队列一次 _lane），然后收拾状态（只为运行中的任务留进度采样、挂起记录留 3 天、见过分段的留 200 个）、
    全部完成的预计时刻、失败尝试。返回各计划项同类任务的 实际/估时（_groups 写进计划项）与收起的车道里最晚的一次活动（_no_work 用）。"""
    try:
        all_pm = pools()
    except ConfigError:
        all_pm = {}
    try:
        all_hs = PO.CF.all_hosts()
    except ConfigError:
        all_hs = []
    work = {"prog": state.setdefault("progress", {}),                # 运行中任务的进度采样
            "segs": state.setdefault("segments", {}),                # 多段任务：各运行中任务当前这一段从何时、第几步开始
            "multi": set(state.get("multiseg", [])),                 # 见过分段（进度回退或总步数变）的分组与任务名
            "susp": state.setdefault("suspended", {}),               # 各任务被挂起的累计秒数：从耗时与速度里扣掉
            "ratios": {},                                            # 计划项 → {同类名: 实际/估时}，任务里汇，计划项里取
            "running": set(),                                        # 运行中任务的 车道/任务 键
            "hcfg": {h["id"]: h for h in cfg["hosts"]},
            "regs": (glob_snap or {}).get("regs") or [],
            "pool_map": all_pm,
            "all_hosts": all_hs,
            "wst": {e["id"]: e for e in (glob_snap or {}).get("hosts") or [] if e.get("id")}}   # 工作台快照里各台（共享车道按池内各台的状态合，_shared_view）
    specs, quiet, snap["quiet"] = _lane_specs(cfg, raw_by_host, t)
    for q in specs:
        _lane(q, cfg, snap, raw_by_host, work, t)
    _lane_dep_alerts(cfg, snap, work)
    _backfill_ephemeral_done(cfg, snap, work, t)
    _state_dir_dup_alerts(snap, work)
    for k in list(work["prog"]):                       # 只为运行中的任务保留进度采样
        if k not in work["running"]:
            del work["prog"][k]
    for k in list(work["segs"]):                       # 同步清理非运行任务的分段与上次进度记录，防止 state.json 长期累积
        if k not in work["running"]:
            del work["segs"][k]
    for k in list(work["susp"]):                       # 挂起记录留到任务结束后记完账（3 天足够）
        if t - work["susp"][k]["t"] > 3 * 86400:
            del work["susp"][k]
    busy = [ln for ln in snap["lanes"] if ln.get("unfinished")]
    # 有意暂停的车道没有 ETA，不计；临时主机还在准备的车道完成时刻未知，整个项目的“全部完成”也写未知（#576 审查）
    prep = any(ln.get("prep") and not ln.get("paused") for ln in busy)
    snap["all_done_ts"] = None if prep else max((ln["eta_ts"] for ln in busy if ln.get("eta_ts")), default=None)
    eph_hids = {hid for hid, hc in work["hcfg"].items() if host_caps(hc).source == "ephemeral"}
    snap["attempts"] = _attempts(snap, cfg["id"], t, eph_hids=eph_hids)
    state["multiseg"] = sorted(work["multi"])[-200:]
    return work["ratios"], quiet


def _prune_out_of_scope_hosts(snap: dict, pid: str | None = None, glob_snap: dict | None = None) -> None:
    """仅在范围外主机仍有未完成车道、跨机在跑/排队任务、全局 worker 状态中的本项目运行中任务（含单元申请 slot），
    或在用主机因探针失败未读到车道状态（missing 且非 returned）时保留在 snap['hosts'] 中，
    彻底清除已确认无活跃任务的历史僵尸主机及其孤儿车道（#417、#431）。"""
    active_job_hosts = {
        ln["host"] for ln in snap["lanes"]
        if ln.get("host") and (ln.get("unfinished") or (ln.get("missing") and not ln.get("returned")))
    }
    active_job_hosts |= {j["host"] for j in snap["jobs"] if j.get("host") and j.get("status") in ("running", "queued")}
    if pid and glob_snap:
        for e in glob_snap.get("hosts") or []:
            if e.get("id") and any(j.get("project") == pid for j in (e.get("status") or {}).get("running") or []):
                active_job_hosts.add(str(e["id"]))
    drop = {h["id"] for h in snap["hosts"]
            if h.get("out_of_scope") and not h.get("pool") and caps_of_entry(h).source != "ephemeral" and h["id"] not in active_job_hosts}
    if not drop:
        return
    snap["hosts"] = [h for h in snap["hosts"] if h["id"] not in drop]
    snap["lanes"] = [ln for ln in snap["lanes"] if ln.get("host") not in drop]
    snap["history"] = [x for x in snap.get("history", []) if x.get("host") not in drop]
    snap["alerts"] = [a for a in snap["alerts"]
                      if not any(a["key"] == f"host_down:{hid}" or a["key"].startswith(f"host_down:{hid}:")
                                 or a["key"].startswith(f"disk_low:{hid}:") or a["key"].startswith(f"host_expiring:{hid}:")
                                 for hid in drop)]


def _state_dir_dup_alerts(snap: dict, work: dict) -> None:
    """采集侧兜底告警（#314）：同一项目同文件系统域内若有 2 条及以上不同 (root, queue) 的未归还活跃车道共用同一规整 state_dir，
    产出 state_dir_dup:<norm_state_dir> 告警（to='agent'），提醒摘除多余登记或修改清单旁 .env 中的 QUEUE_STATE。"""
    hcfg = work["hcfg"]
    by_dir: dict[tuple[tuple, str], dict[str, dict]] = {}
    for ln in snap["lanes"]:
        if ln.get("returned") or ln.get("type") == "ephemeral" or not ln.get("state_dir"):
            continue
        hid = ln.get("host") or ""
        hc = hcfg.get(hid)
        if hc and hc.get("worker_home"):
            scope = home_key(hc)
        elif hc and host_caps(hc).home[0] == "local":
            scope = ("host", str(hid), "")
        else:
            scope = ("shared", "")
        st_norm = posixpath.normpath(str(ln["state_dir"]))
        lp = list_path(ln["root"], ln["queue"]) if ln.get("root") and ln.get("queue") else str(ln.get("id") or "")
        by_dir.setdefault((scope, st_norm), {}).setdefault(lp, ln)
    seen_st: set[str] = set()
    for (scope, st_norm), items in by_dir.items():
        if len(items) < 2:
            continue
        uniq = list(items.values())
        who = "、".join(
            f"{(hcfg.get(ln['host']) or {}).get('label', ln['host'])} {ln['label']}"
            + (f"（{ln['root']}/{ln['queue']}）" if ln.get("root") and ln.get("queue") else "")
            for ln in uniq
        )
        key = f"state_dir_dup:{st_norm}" if st_norm not in seen_st else f"state_dir_dup:{st_norm}:{scope[1]}"
        seen_st.add(st_norm)
        snap["alerts"].append(alert(
            key, "agent",
            f"检测到 {len(uniq)} 条不同车道共用同一状态目录 {st_norm}：{who}。"
            f"共用状态目录会导致 current 与完成标记互相覆盖、时间线重复显示，请用 labmon worker rm 摘除多余登记，或修改清单旁 .env 中的 QUEUE_STATE 后重新登记",
        ))


def _lane(q: dict, cfg: dict, snap: dict, raw_by_host: dict, work: dict, t: float) -> None:
    """一条队列：按它的类型解析成车道与任务（QUEUE_PARSERS），各任务的归组与时间（_job_times），车道的汇总（总数、完成、未完成、预计完成）；
    已归还主机的队列由别的主机代读或冻在归还前；失败、队列进程不在、借用约定或外租到期截止挡住不会再放（host_cut）、归还后还有任务没跑完的告警。"""
    alerts, hcfg = snap["alerts"], work["hcfg"]
    src = q.get("read_via") or q["host"]                 # 实际读数据的主机（已归还的经共享盘由别的主机代读）
    hp = raw_by_host.get(src)
    raw = ((hp or {}).get("queues") or {}).get(q["id"])
    host_ok = next((x["ok"] for x in snap["hosts"] if x["id"] in (src, q["host"])), False)     # 只替池代读的主机不在快照里：看池那张卡
    returned = hcfg[q["host"]]["returned"]
    where = f"{hcfg[q['host']]['label']} {q['name']}"     # 告警里指明车道：主机名 + 车道名
    lane = {"id": q["id"], "label": q["name"], "host": q["host"], "type": q["type"], "stale": not host_ok and not returned and q["type"] != "ephemeral",
            **({"done_lane": True} if q.get("done_lane") else {})}
    if not q["discover"]:                                  # 页面按 root、queue 认 worker 事件（等待原因、队列结束）属于哪条车道
        lane.update(root=q.get("root"), queue=q.get("jobs"))
    if returned:
        lane.update(returned=returned, read_via=q.get("read_via"))
        if not q.get("read_via"):
            lane["frozen_at"] = hp["t"] if hp and hp.get("t") else None   # 归还前最后一次采到的时刻
    if raw is None:
        lane.update(missing=True, alive=False, total=0, done=0, unfinished=0)
        snap["lanes"].append(lane)
        return
    if returned and not q.get("read_via"):
        raw = dict(raw, lock_alive=False, worker=None, current=[dict(c, alive=False) for c in raw.get("current") or []])
    if q["discover"] and raw.get("discovered"):
        lane.update(root=raw["discovered"].get("root"), queue=raw["discovered"].get("jobs"))
    tz_off = (hp or {}).get("tz_offset")
    raw_in = dict(raw, tz_offset=tz_off) if (tz_off is not None and raw.get("tz_offset") is None) else raw
    info, jobs = QUEUE_PARSERS[q["type"]](raw_in, t)
    if raw.get("fs_skew"):
        info["fs_skew"] = raw["fs_skew"]
    lane.update(info)
    if not lane.get("managed") and q.get("reg_live") and not returned and worker_on(work["wst"].get(q["host"])):
        # 登记在这台（或正搬过来）、这台 worker 进程在（#614）：状态慢（#599）、登记刚搬来状态还没跟上都算在管，不是队列进程不在；
        # 锁只有 PID，可能是别的容器写的（共享模式各台认领都改写它，整条搬家后留着原主机的），这里不凭它下结论
        lane["managed"] = True
    sv = _shared_view(q, work["wst"], t, regs=work.get("regs"), project=cfg["id"],
                      pool_map=work.get("pool_map"), all_hosts=work.get("all_hosts")) if q.get("reg_shared") else None
    if sv is not None:                               # 算力池共享队列（#581）：池内各台逐行认领，一条逻辑车道；预计时刻按各台 plan 合（在跑的取所在那台，积压只有推演机推）
        paused = bool(lane.get("paused"))
        lane.update(pool=True, shared=q["reg_shared"], managed=sv["up"], alive=False, par=sv["par"] or lane.get("par") or 1,
                    waiting=None if paused else sv["waiting"], dep=None if paused else sv["dep"],
                    head=None if paused else sv["head"], bad={} if paused else sv["bad"],
                    cpu_wait=None if paused else sv["cpu_wait"], stuck=sv["stuck"], consumers=sv["consumers"])
        if sv.get("consumer_spans"):
            lane["consumer_spans"] = sv["consumer_spans"]
        if not paused and sv["cycles"]:
            lane["cycles"] = sv["cycles"]
        else:
            lane.pop("cycles", None)
        if not paused and sv.get("win_deadlock"):
            lane["win_deadlock"] = True
        else:
            lane.pop("win_deadlock", None)
        if not paused and sv.get("active_wait") and sv.get("dep") in DEAD_DEPS:
            lane["active_wait"] = True
        else:
            lane.pop("active_wait", None)
        if not paused and sv.get("bad_deps"):
            work.setdefault("bad_deps", {})[q["id"]] = sv["bad_deps"]
        nm = None if sv["up"] else PO.member_block(q["reg_shared"], cfg["id"])
        if nm:                                       # 项目主人已不是池成员：池内各台不领它（pool.claim_sources），写明原因，不报队列进程不在
            lane.update(managed=True, waiting=None if lane.get("paused") else nm)
        for j in jobs:
            j["plan"] = sv["plans"].get(j["id"]) if j["status"] in ("running", "queued") and not j.get("verify") else None
            if j["status"] == "running" and PO.frozen_claim(j.get("where"), work.setdefault("claims", PO.claim_view())):
                j["frozen"] = True                    # 认领它的主机失联满 10 分钟、看板没说归还：所有权冻结，别的主机不动它（与 queue retry --force 同一门槛）
    else:
        wk_bd = (raw_in.get("worker") or {}).get("bad_deps")
        if not lane.get("paused") and wk_bd:
            work.setdefault("bad_deps", {})[q["id"]] = wk_bd
    if lane.get("held") and not lane.get("paused") and not any(j["status"] == "running" for j in jobs):
        lane["paused"] = lane["waiting"]          # 被临时指令挡住（drain、本项目暂停、续租截止、约定归还）：按暂停算，不报空转（约定归还/外租截止挡住的另报 host_cut）
    if not lane.get("paused") and not returned:
        _par_hint(q, lane, cfg, work, alerts, where)
    if lane.get("cpu_wait"):                     # 队首一直因 CPU 被挡满 10 分钟（阈值在 worker）：只报给这条车道的项目
        alerts.append(alert(f"cpu:{q['id']}", "agent", f"{where} 因 CPU 被挡 {lane['cpu_wait'] // 60} 分钟：{lane['waiting']}"))
    lane["started"] = "activity" not in raw or raw["activity"] is not None   # 从没启动过（预先登记的队列）
    plans = {j["id"]: j.get("plan") for j in jobs}      # worker 推演里的这一条（_job_times 取走，_queued_times 还要按车道排）
    ngpu_by_idx = [j.pop("ngpu", None) for j in jobs]   # 清单行声明的用卡数（#312，不进快照）
    host_art = (work["hcfg"].get(q["host"]) or {}).get("artifact_dir")
    host_is_eph = bool(work["hcfg"].get(q["host"]) and host_caps(work["hcfg"][q["host"]]).source == "ephemeral")
    host_storage = (work["hcfg"].get(q["host"]) or {}).get("storage") or (hp or {}).get("storage")
    for j in jobs:
        j["lane"] = q["id"]
        if host_art and not j.get("artifact_dir"):
            j["artifact_dir"] = host_art
        away = j.pop("where", None)                    # current 里放行的主机（#95）：清单搬走前那台放的，那台接着跑完手上这几格
        if j["status"] == "running" and away and away != q["host"]:
            j["host"] = away                           # 运行中的这一格在哪台跑（#100）：车道仍按登记，项目页把它画到那台、标「在 X 上跑完」
        j["hold"] = is_hold(j["id"])
        j["group"] = None if j["hold"] else _group_of(j["id"], cfg["groups"], cfg["auto_groups"])
        _job_times(j, q["id"], cfg["id"], cfg["alerts"], work, alerts, t, where, fresh=host_ok)
        if j["status"] == "failed":
            art = j.get("artifact_dir")
            lane_hc = work["hcfg"].get(q["host"])
            can_retry = supports(host_caps(lane_hc), "job_retry")[0] if lane_hc is not None else (q["type"] != "ephemeral")
            if q["type"] == "ephemeral" or not can_retry:
                why = f"：{j['fail_reason']}" if j.get("fail_reason") else ""
                grace_until = (hp or {}).get("grace_until") if host_ok else None
                grace_s = ""
                if grace_until is not None and float(grace_until) > t:
                    grace_s = f"；实例正处于失败保修窗（剩余约 {fmt_dur(float(grace_until) - t)}，可原地接管修 bug 或点「停止实例」提前止损）"
                hp_storage = (hp or {}).get("storage")
                vol = EP.artifact_vol(art, hp_storage) if art else None
                art_text = EP.artifact_vol_text(art, hp_storage) if art else ""
                if art_text and not grace_s and vol and vol["persistent"]:
                    tail = f"；产物目录 {art_text}（确认旧实例已离线后可在新实例从 ckpt/latest.pt 续跑）"
                elif art_text:
                    tail = f"；产物目录 {art_text}"
                else:
                    tail = ""
                alerts.append(alert(f"failed:{j['id']}", "agent",
                                    f"任务被终止（退出码 {j['killed']}）：{j['id']}（{where}）{why}{grace_s}{tail}" if j.get("killed")
                                    else f"任务失败：{j['id']}（{where}）{why}{grace_s}{tail}"))
            else:
                q_host = lane.get("host") or q.get("host") or "<主机|pool>"
                q_file = lane.get("queue") or q.get("jobs") or "<清单>"
                redo = f"要重跑请执行 labmon queue retry {q_host} {q_file} --project {cfg['id']} --job {j['id']}"
                art_tail = f"；产物目录 {EP.artifact_vol_text(art, host_storage)}" if (host_is_eph and art) else ""
                alerts.append(alert(f"failed:{j['id']}", "agent",
                                    f"任务被终止（退出码 {j['killed']}）：{j['id']}（{where}）；{redo}{art_tail}" if j.get("killed")
                                    else f"任务失败：{j['id']}（{where}）；{redo}{art_tail}"))
    for j in jobs if sv is not None else ():
        if j.get("verify"):                           # 待核验（#581）：只给实验会话，不进红色告警计数；同一行几台都看见也只有这一个 key
            alerts.append(alert(f"verify:{cfg['id']}:{q['id']}:{j['id']}", "agent",
                                f"共享清单 {q.get('jobs')} 的 {j['id']} 上次中断、退出结果未知（{where}），不会自动重跑：先核对它的输出，"
                                f"要重跑执行 labmon queue retry {q['host']} {q.get('jobs')} --project {cfg['id']} --job {j['id']}"))
    _queued_times(jobs, plans, t, cfg["id"], lane.get("par") or 1, exact=sv is not None)
    snap["jobs"].extend(jobs)
    work["running"] |= {f"{q['id']}/{j['id']}" for j in jobs if j["status"] == "running"}
    unfinished = sum(j["status"] in ("running", "queued") for j in jobs)
    # 未完成里不用卡的（#73、#312）：占位任务（hold）、清单行声明不用卡（ngpu == 0，复用 worker.queue.hints），
    # 或 worker 推演里这一条用哪几张卡写的是 []（在跑的是开跑时分到的卡，排队的是推演里 place 选的）。
    # 其余（清单未声明不用卡且推演里没有的：排不上、不归 worker 管、worker 不在）照旧当要卡；gpu_idle 只数要卡的
    no_gpu = sum(j["status"] in ("running", "queued") and (
        j["hold"] or ng == 0 or (plans.get(j["id"]) or {}).get("gpus") == []
    ) for j, ng in zip(jobs, ngpu_by_idx))
    ends = [j.get("eta_ts") for j in jobs if j["status"] in ("running", "queued")]
    lane["holding"] = any((j["hold"] or j.get("suspended")) and j["status"] == "running" for j in jobs)
    lane["has_hold"] = any(j["hold"] and j["status"] in ("running", "queued") for j in jobs)
    lane["overrun"] = any(j.get("overrun_min") for j in jobs)     # 当前任务已超估时：本车道完成时间偏早
    # 临时主机还在准备（provisioning/staging/grace，#576）：这条车道的完成时刻未知，项目级“全部完成”也跟着未知
    lane["prep"] = any(j["status"] == "running" and not EP.is_running_phase(j.get("phase")) for j in jobs)
    lane.update(total=len(jobs), done=sum(j["status"] == "done" for j in jobs),
                failed=sum(j["status"] == "failed" for j in jobs), unfinished=unfinished, no_gpu=no_gpu,
                eta_ts=max(ends) if unfinished and None not in ends and not lane.get("paused") else None)   # 有推演不出的（stuck）就不写
    snap["lanes"].append(lane)
    if returned:
        if unfinished:
            left = f"{hcfg[q['host']]['label']} 已归还，{q['name']} 还有 {unfinished} 个任务没跑完"
            # key 带主机与归还时刻（#129）：搬到别的主机、那台又还掉是新的一件；归还期间不变
            alerts.append(alert(f"returned_unfinished:{q['id']}:{q['host']}:{int(returned)}", "both",
                                f"{left}：把这条清单 labmon worker add 到别的在用主机（车道跟着登记走，monitor.toml 不用改）",
                                f"{left}，在项目「管理」换到别的主机"))
    elif lane.get("held") == "deadline" and unfinished and (cut_a := host_cut_alert(q, where, unfinished, lane["waiting"], next(x for x in snap["hosts"] if x["id"] == q["host"]), hcfg[q["host"]])):
        alerts.append(cut_a)
    elif host_ok and unfinished and not lane["alive"] and not lane["managed"] and lane["started"] and not lane.get("paused"):
        # key 带锁里的 PID（#129）：拉起后又挂是新的一件；没有锁文件时不带
        alerts.append(alert(f"lock_dead:{q['id']}" + (f":{lane['pid']}" if lane.get("pid") else ""), "agent", f"{where} 的队列进程不在（PID {lane.get('pid')}），还有 {unfinished} 个任务没跑"))


def _lane_supports(ln: dict, hcfg: dict, snap_hosts: dict[str, dict], feature: str) -> tuple[bool, str]:
    """判断快照车道所属主机是否支持某项能力（统一走 caps.supports，避免绕过能力表的手写判断，#869）。"""
    hid = str(ln.get("host") or "")
    if hid in hcfg:
        hc = host_caps(hcfg[hid])
    elif hid in snap_hosts:
        hc = caps_of_entry(snap_hosts[hid])
    elif ln.get("type") == "ephemeral":
        hc = host_caps({"id": hid, "ephemeral": True})
    else:
        return True, ""
    return supports(hc, feature)


def _dep_stall_retry_plan(
    ln: dict, cfg: dict, snap: dict, failed_lanes: dict[str, list[dict]],
    hcfg: dict, snap_hosts: dict[str, dict], lanes_by_id: dict[str, dict], labels: dict[str, str],
    bad_deps: dict[str, str] | None = None,
    usage_cache: dict | None = None,
) -> tuple[list[str], list[str], list[str]]:
    """为并行窗口 failed 死依赖停摆生成上游恢复方案，返回 (可执行的 queue retry 命令列表, 不支持 job_retry 的上游恢复说明列表, 混合窗口内 dep=='missing' 的阻塞任务名列表)。

    规则（#869）：
    - 当内存态 bad_deps 可用时，仅扫描 dep == "failed" 的阻塞任务收集 after= 硬依赖，绝不把混合窗口中 dep == "missing" 的任务（含跨项目缺失依赖）塞进 queue retry；
    - 同项目上游统一复用 waits._job_state_core 归并项目级最终状态（快照未收录时按需查一次 SQLite usage），仅对有效终态仍为 failed 的上游定位重跑车道（排除旧车道残余 failed 但新车道已 done/running/queued 的同名任务，及找不到的 missing 任务）；
    - failed_lanes 仅含现役（非 returned）失败车道；跨多条现役失败车道且可重跑与不可重跑能力混合时，以 core["lane"]（最新终态所在现役车道）的能力为准；
    - 经 caps.supports(..., "job_retry") 筛选可重跑上游，绝不为推模式临时实例或已归还主机生成不可执行的 labmon queue retry；
    - 同一可重跑上游车道内的全部已定位失败上游完整展开为多个 --job（绝不截断），已知唯一 root 时带 --root 消歧；
    - 跨项目或存在多个可重跑现役目录同时失败歧义时保留上游位置占位符，绝不把下游车道硬套给上游任务。"""
    from . import waits as WT                    # waits 经 overview 在上层 import 本模块，这里延迟 import

    pid = cfg["id"]
    if bad_deps:
        scan_names = {n for n, d in bad_deps.items() if d == "failed"}
        missing_bad_names = sorted(n for n, d in bad_deps.items() if d == "missing")
    else:
        scan_names = set((ln.get("bad") or {}).keys())
        missing_bad_names = []
    deps: list[tuple[str, str]] = []
    seen_dep: set[tuple[str, str]] = set()
    for j in snap.get("jobs") or []:
        if j.get("lane") != ln.get("id") or j.get("id") not in scan_names:
            continue
        for d in j.get("deps") or []:
            if not isinstance(d, (list, tuple)) or len(d) < 2:
                continue
            if len(d) >= 3 and d[2] == "any":       # afterany= 上游失败亦算满足，不是导致 failed 死依赖的上游
                continue
            k = (str(d[0]), str(d[1]))
            if k not in seen_dep:
                seen_dep.add(k)
                deps.append(k)
    resolved: dict[tuple[str, str, str, str], list[str]] = {}
    non_retry_by_host: dict[str, tuple[list[str], str]] = {}
    unresolved: list[tuple[str, str]] = []
    for dp, dn in deps:
        if dp == pid:
            core = WT._job_state_core(snap, dn, [], lanes=lanes_by_id, labels=labels)
            if core["st"] == "missing":
                # 若同项目上游所在车道已收进 quiet，按需懒查一次 SQLite usage 复核终态，避免混在窗口里的已收起失败上游被静默漏掉
                if usage_cache is not None and not usage_cache.get("loaded"):
                    usage_cache["loaded"] = True
                    by_name: dict[str, list[tuple[str, dict]]] = {}
                    for h, r in DB.query_usage(project=pid, st_in=("done", "failed")):
                        nm = r.get("n") or r.get("name")
                        if nm:
                            by_name.setdefault(nm, []).append((h, r))
                    usage_cache["by_name"] = by_name
                rows = (usage_cache.get("by_name") or {}).get(dn, []) if usage_cache is not None else []
                if rows:
                    core = WT._job_state_core(snap, dn, rows, lanes=lanes_by_id, labels=labels)
            if core["st"] != "failed":
                # 经唯一实现归并后有效终态已非 failed（done/running/queued/blocked 或快照与历史均不存在的 missing），
                # 绝不选中旧车道残留 failed 误导重跑，也不为 missing 任务生成不可执行的 queue retry
                continue
            up_lns = [x for x in failed_lanes.get(dn) or [] if x.get("host")]
            retry_lns = []
            no_retry_lns = []
            for x in up_lns:
                ok, why = _lane_supports(x, hcfg, snap_hosts, "job_retry")
                if not ok:
                    no_retry_lns.append((x, why))
                elif x.get("queue"):
                    retry_lns.append(x)
            if retry_lns and no_retry_lns:
                core_ln = core.get("lane")
                if isinstance(core_ln, dict) and core_ln.get("host") and not core_ln.get("returned"):
                    c_ok, c_why = _lane_supports(core_ln, hcfg, snap_hosts, "job_retry")
                    if not c_ok:
                        retry_lns = []
                        no_retry_lns = [(core_ln, c_why)]
                    else:
                        no_retry_lns = []
            if no_retry_lns and not retry_lns:
                uh_uniq = list(dict.fromkeys((str(x["host"]), why) for x, why in no_retry_lns))
                if len(uh_uniq) == 1:
                    uh, why = uh_uniq[0]
                    entry = non_retry_by_host.setdefault(uh, ([], why))
                    if dn not in entry[0]:
                        entry[0].append(dn)
                else:
                    uh_s = "、".join(uh for uh, _ in uh_uniq)
                    why = uh_uniq[0][1]
                    entry = non_retry_by_host.setdefault(uh_s, ([], why))
                    if dn not in entry[0]:
                        entry[0].append(dn)
            elif retry_lns and not no_retry_lns:
                uniq = {(str(x["host"]), str(x.get("root") or ""), str(x["queue"])): x for x in retry_lns}
                if len(uniq) == 1:
                    uh, ur, uq = next(iter(uniq))
                    resolved.setdefault((uh, ur, uq, pid), []).append(dn)
                else:
                    unresolved.append((dp, dn))
            else:
                unresolved.append((dp, dn))
        else:
            unresolved.append((dp, dn))

    retry_cmds: list[str] = []
    for (uh, ur, uq, up), names in resolved.items():
        root_arg = f" --root {shlex.quote(ur)}" if ur else ""
        job_args = " ".join(f"--job {n}" for n in names)
        retry_cmds.append(f"labmon queue retry {uh} {uq} --project {up}{root_arg} {job_args}")
    if len(unresolved) == 1:
        dp, dn = unresolved[0]
        retry_cmds.append(f"labmon queue retry <上游主机|pool> <上游清单> --project {dp} --job {dn}")
    elif unresolved:
        retry_cmds.append("labmon queue retry <上游主机|pool> <上游清单> --project <上游项目> --job <上游任务>")

    non_retry_hints: list[str] = []
    for uh, (dns, why) in non_retry_by_host.items():
        why_s = f"（{why}）" if why else ""
        non_retry_hints.append(f"上游 {'、'.join(dns)} 位于 {uh}{why_s}，请重新拉起实例或重新提交该上游任务")

    if not retry_cmds and not non_retry_hints:
        retry_cmds.append("labmon queue retry <上游主机|pool> <上游清单> --project <上游项目> --job <上游任务>")
    return retry_cmds, non_retry_hints, missing_bad_names


def _lane_dep_alerts(cfg: dict, snap: dict, work: dict) -> None:
    """所有车道汇总完毕后统一生成 dep: 告警（#869）：可跨车道定位上游失败任务所在真实清单，生成准确的处置指引。"""
    alerts, hcfg = snap["alerts"], work["hcfg"]
    snap_hosts = {str(h["id"]): h for h in snap.get("hosts") or [] if isinstance(h, dict) and h.get("id")}
    labels = {hid: h.get("label") or hid for hid, h in snap_hosts.items()}
    lanes_by_id = {ln["id"]: ln for ln in snap["lanes"] if ln.get("id") is not None}
    failed_lanes: dict[str, list[dict]] = {}
    for j in snap["jobs"]:
        if j.get("status") == "failed" and not j.get("from_usage") and j.get("lane") in lanes_by_id:
            fln = lanes_by_id[j["lane"]]
            if fln.get("returned"):
                continue
            failed_lanes.setdefault(j["id"], []).append(fln)
    bad_deps_map = work.get("bad_deps") or {}
    usage_cache: dict = {"loaded": False, "by_name": {}}
    for ln in snap["lanes"]:
        if ln.get("missing") or ln.get("dep") not in DEAD_DEPS:
            continue
        hlabel = (hcfg.get(ln.get("host")) or {}).get("label") or ln.get("host") or ""
        where = f"{hlabel} {ln.get('label') or ln.get('id')}"
        stall = par_dead_dep_stall(ln)
        if stall:
            q_host = ln.get("host") or "<主机|pool>"
            q_file = ln.get("queue") or "<清单>"
            q_root = str(ln.get("root") or "")
            rm_root_arg = f" --root {shlex.quote(q_root)}" if q_root else ""
            behind_s = f"，连带堵死后段 {stall['behind']} 行无法放行" if stall["behind"] else ""
            kind_s = "依赖死锁" if stall["dep"] == "cycle" else "不可自愈依赖"
            rm_base = f"labmon queue rm {q_host} {q_file} --project {cfg['id']}{rm_root_arg}"
            rm_cmd = f"{rm_base} --job <阻塞任务> --cascade-after --dry-run（确认预览后去掉 --dry-run 执行移除，或用多个 --job 指定完整待删依赖闭包）"
            if stall["dep"] == "failed":
                retry_cmds, non_retry_hints, missing_bad = _dep_stall_retry_plan(
                    ln, cfg, snap, failed_lanes, hcfg, snap_hosts, lanes_by_id, labels,
                    bad_deps=bad_deps_map.get(ln["id"]), usage_cache=usage_cache,
                )
                miss_tail = f"；另请核对 {'、'.join(missing_bad)} 所等缺失上游的清单是否已登记" if missing_bad else ""
                if retry_cmds and non_retry_hints:
                    fix = f"请按需执行 {'、'.join(retry_cmds)}，且{'；'.join(non_retry_hints)}{miss_tail}；或按需执行 {rm_cmd} / 修改清单中的 after="
                elif non_retry_hints:
                    fix = f"{'；'.join(non_retry_hints)}{miss_tail}；或按需执行 {rm_cmd} / 修改清单中的 after="
                else:
                    fix = f"请按需执行 {'、'.join(retry_cmds)}、{rm_cmd} 或修改清单中的 after={miss_tail}"
            elif stall["dep"] == "cycle":
                cyc_seed = (ln.get("cycles") or [None])[0] or "<阻塞任务>"
                cyc_rm = f"{rm_base} --job {cyc_seed} --cascade-after --dry-run（确认预览后去掉 --dry-run 执行移除，或用多个 --job 指定完整待删依赖闭包）"
                fix = f"请先用 {cyc_rm}，或修改清单中的 after= 与任务顺序"
            else:
                fix = f"请核对上游清单是否已登记，或按需执行 {rm_cmd} / 修改清单中的 after="
            # key 升级为 dep:<qid>:<head>:stall:<dep>：cycle 仍以 :cycle 结尾兼容 cycle_wake_key 去重，
            # failed/missing 从局部阻塞恶化为 0/par 整车道停摆时形成新 key 再次唤醒 labmon wait（#869）
            alerts.append(alert(
                f"dep:{ln['id']}:{ln.get('head')}:stall:{ln['dep']}", "agent",
                f"{where} 并行窗口已被 {stall['bad_n']} 行{kind_s}占满（0/{stall['par']} 整条车道停摆{behind_s}）：{ln['waiting']}；{fix}",
            ))
        else:
            # key 带队首与依赖状态（#129）：处理完这一个、下一个队首又等不来是新的一件，6 小时内也叫醒；同一个队首卡着时不变
            alerts.append(alert(f"dep:{ln['id']}:{ln.get('head')}:{ln['dep']}", "agent", f"{where} 卡在依赖上：{ln['waiting']}"))


def _silent_tier(silent_s: float, min_s: float = 0.0) -> str | None:
    """按运行中日志静默秒数返回最高的阶梯标签（1h / 2h / 4h / 8h），仅取严格大于 min_s 的档位；未达门槛返回 None。
    noprogress（严重超估时 + 长静默）与 log_silent 共用唯一实现，避免重复告警或无限刷屏（#339）。"""
    tier = None
    for sec, tag in SILENT_TIERS:
        if sec > min_s and silent_s >= sec:
            tier = tag
    return tier


def _job_times(j: dict, lane_id: str, pid: str, al_cfg: dict, work: dict, alerts: list, t: float, where: str, fresh: bool = True) -> None:
    """一个任务的时间：预计时长（worker 的 duration，没有就清单估时）与同类的 实际/估时（汇到计划项）；跑完的实际耗时（不含挂起）；
    运行中的已用、进度与速度、预计结束（_segment_eta，退路是估时）、日志不更新与一直没有进度行（noprogress，where 是告警里的车道）的告警；排队的预计开始与结束按车道另算（_queued_times）。
    写了依赖（after=、afterany=）的带上推演里的 deps（[[项目, 任务(, "any")]]，时间线画连线）与其中还没满足的 wait（页面写“等 X 跑完”）；
    占位任务的预计结束也取 worker 推演的：写了依赖的是它等的任务预计结束里最晚的（worker 的 dep_end），时长来源写“等 X、Y 跑完”；
    没有推演（不归 worker 管）时按估时猜。
    fresh：这一轮读到了数据；探针失败、车道用的是上一次的（build 里的 last_probe）时为 False，已用时间与日志静默照常长，
    日志不更新与 noprogress 按它算不准，不报（主机掉线另有 host_down；整个离开内网时 collect 另外整体过滤）。"""
    key = f"{lane_id}/{j['id']}"
    d, pl, raw_deps = j.pop("dur") or {}, j.pop("plan"), j.pop("_raw_deps", None)   # 预计时长：worker 的 duration（同类历史、实际/估时比值），没有就用清单估时
    j["dur_min"] = d.get("min", j["est_min"])
    j["dur_src"] = d.get("src") or ("清单估时" if j["est_min"] is not None else None)
    plan_deps = bool(pl and pl.get("deps"))
    if plan_deps:
        j["deps"] = pl["deps"]
        if pl.get("wait"):
            j["wait"] = pl["wait"]           # 其中此刻还没满足的：页面写“等 X”只用它（#587）
        if j["hold"] and pl.get("t1"):
            j["dur_min"] = (pl["t1"] - pl["t0"]) / 60
            j["dur_src"] = "等 %s 跑完" % "、".join(d[1] if d[0] == pid else f"{d[0]} 的 {d[1]}" for d in pl["deps"])
    elif raw_deps:
        # 无推演结果（已完成/失败、暂停/卡住/待核验、共享清单非推演态或不归 worker 管的队列）：
        # 经唯一 job_hints + job_key 静态解析 deps，只用于时间线依赖连线与悬停说明，不写 wait、不改占位任务时长推演
        j["deps"] = _cmd_deps(raw_deps[0], raw_deps[1], pid)
    if d.get("k") is not None:                 # 各类任务的 实际/估时 汇到计划项（页面只看计划项的 ratios）
        x = work["ratios"].setdefault(j["group"], {}).setdefault(d["cls"], {"cls": d["cls"], "k": d["k"], "src": j["dur_src"], "open": False})
        x["open"] |= j["status"] in ("running", "queued")
    if j["status"] in ("done", "failed") and j.get("start_ts") and j.get("end_ts"):
        j["actual_min"] = (j["end_ts"] - j["start_ts"]) / 60
        sr = work["susp"].get(key)
        if sr and sr.get("start") == j["start_ts"] and sr["s"] > 0:
            j["actual_min"] = max(0.0, j["actual_min"] - sr["s"] / 60)   # 实际耗时不含挂起
    elif j["status"] == "running":
        in_prep = bool(j.get("phase") and not EP.is_running_phase(j.get("phase")))
        sr = _suspend_track(work["susp"], key, j, t, paused=bool(j.get("suspended") or in_prep), prep=in_prep)
        el = max(1.0, t - j["start_ts"] - sr["s"])             # 已用时间不含挂起与非 running 准备阶段
        j["elapsed_min"] = el / 60
        seg = None
        if in_prep:
            # 临时主机非 running 阶段（provisioning/staging/grace，#576）：暂停进度采样、速度/ETA 推演与 noprogress 告警，
            # 保留后续 log_silent 告警（避免准备期下载卡死永久静音）；切回 running 后恢复 ETA 推演与停滞判定
            j["speed"] = []
            # 阶段边界隔开进度采样：切回 running 后的速度只从这一刻起算，不把准备耗时摊进速度与剩余（#576 审查）；
            # 段的 seen（noprogress）与段数 k 保留，平均速度起点挪到此刻、此时的步数
            pkey = f"{j['lane']}/{j['id']}"
            work["prog"].pop(pkey, None)
            pseg = work["segs"].get(pkey)
            if pseg and pseg.get("run") == j.get("start_ts"):
                pseg["t0"], pseg["i0"] = t, int((pseg.get("last") or [0, 0])[0])
            j["eta_source"] = f"阶段：{EP.phase_label(j['phase'])}（暂不推演 ETA）"
            j["remaining_min"] = None
            j["eta_ts"] = None
        else:
            pr = j.get("progress")
            samples, seg = _progress_samples(work["prog"], work["segs"], j, t, sr["s"])
            if pr is None and seg and j.get("start_ts") is not None and j["start_ts"] != t and seg.get("run") == j["start_ts"]:
                # 本轮进度行被高频 \r 进度条刷出日志尾部窗口时，沿用同次运行上次真实采到的进度；不追加伪造采样或刷新时间戳
                prev = samples[-1][1:3] if samples else seg.get("last")
                if prev:
                    pr = j["progress"] = [int(prev[0]), int(prev[1])]
            j["speed"] = _speeds(samples)
            if seg and seg["k"] > 1:
                work["multi"] |= {j["id"]} | ({j["group"]} if j["group"] else set())
            is_multi = j["id"] in work["multi"] or (j["group"] in work["multi"] if j["group"] else False) or bool(pr and pr[0] >= pr[1])
            floor = j["dur_min"]                   # 整个任务的时长兜底
            est = _segment_eta(pr, samples, seg, el, floor, is_multi, t, hold=j["hold"], paused=sr["s"] - (seg or {}).get("sus0", sr["s"]))
            if est:
                rem, j["eta_source"], rate = est
                if rate is not None:
                    j["rate_per_min"] = rate
                if j["eta_source"] == "已超估时":
                    j["overrun_min"] = (el - floor * 60) / 60
            elif j["hold"]:
                # 没写依赖、超了估时的占位任务同 worker 的 run_end：剩余按 overrun_left，不当“马上结束”
                e = (j["est_min"] or 0) * 60
                rem = (max(0.0, pl["t1"] - t) if pl and pl.get("t1") else overrun_left(el) if e and el > e and not plan_deps
                       else max(0.0, e - el))
                j["eta_source"] = j["dur_src"] if plan_deps else "暂停（等条件放行，时长按估时猜）"
            elif j["dur_min"] is not None:
                # 超了估时又看不出进度：剩余按 overrun_left（已用的 20%、至少 10 分钟，与 worker 的 run_end 同一口径），不写 0（#138）
                rem = j["dur_min"] * 60 - el if j["dur_min"] * 60 >= el else overrun_left(el)
                j["eta_source"] = j["dur_src"] if j["dur_min"] * 60 >= el else "已超估时"
                if j["dur_min"] * 60 < el:
                    j["overrun_min"] = (el - j["dur_min"] * 60) / 60   # 页面据此显示“超估时 +N 分”，而不是停在 100%
            else:
                rem, j["eta_source"] = 0.0, "无估时"
            j["remaining_min"] = rem / 60
            j["eta_ts"] = t + rem
        # key 带这一次的开跑时刻（#129）：重跑后又卡住是新的一件；开跑时刻只是这一轮的现在（日志与 current 都没有）时不带，免得每轮变
        run = f":{int(j['start_ts'])}" if j.get("start_ts") and j["start_ts"] != t else ""
        # 运行中有效静默时长：非 running 准备阶段非进程挂起，log_silent 阶梯按真实日志静默计（不把准备期扣成 0）；
        # running 阶段扣除本次 log_mtime 之后累计的挂起/准备时长，且仅在已知开跑时刻、未挂起、非占位时计（#339、#576）
        raw_silent = max(0.0, t - j["log_mtime"]) if j.get("log_mtime") else 0.0
        if in_prep:
            wall_el = max(1.0, t - j["start_ts"]) if j.get("start_ts") else raw_silent
            silent_s = min(wall_el, raw_silent) if run and j.get("log_mtime") and not j.get("suspended") and not j["hold"] else 0.0
        else:
            sus_after_log = max(0.0, sr["s"] - sr.get("log_s", sr["s"]))
            silent_s = min(el, max(0.0, raw_silent - sus_after_log)) if run and j.get("log_mtime") and not j.get("suspended") and not j["hold"] else 0.0
        if fresh and not in_prep and j.get("overrun_min") and not (seg or {}).get("seen") and not j.get("suspended") and el >= NOPROG_MIN_S:
            # 超了折算估时、这一次一直没见过有效步进（k>0）：看板估不出到哪了，让漏写进度行或只打 0/1 假壳的任务暴露（#68、#534）。占位任务不设 overrun_min
            dur_s = (j["dur_min"] or 0.0) * 60
            over_s = j["overrun_min"] * 60
            severe = (dur_s > 0 and el >= dur_s * NOPROG_OVER_MULT) or over_s >= NOPROG_OVER_CAP_S
            tier = _silent_tier(silent_s) if severe else None
            if tier:
                alerts.append(alert(f"noprogress:{j['id']}{run}:{tier}", "agent",
                                    f"任务 {j['id']}（{where}）已跑 {fmt_dur(el)}，超出预计 {fmt_dur(over_s)}，且日志已连续静默 {fmt_dur(silent_s)}（无有效进度更新，疑似卡死）；"
                                    "请立即通过 labmon status 核查 CPU 与日志末尾，确认卡死且不再推进时可用 labmon queue kill 受控终止并排查，避免继续阻塞依赖或同批等待"))
            else:
                alerts.append(alert(f"noprogress:{j['id']}{run}", "agent",
                                    f"任务 {j['id']}（{where}）已跑 {fmt_dur(el)}，超出预计 {fmt_dur(over_s)}，这一次的日志里一直没有有效进度更新（PROGRESS k/N，k>0），"
                                    "看板估不出它到哪了、何时跑完；先看它还在不在干活（工作台运行中任务展开看 CPU 与日志末尾），"
                                    "还没开跑的同类任务先给脚本补上随步骤推进的进度行（docs/worker.md「进度行」）"))
        if fresh and al_cfg["log_silent_min"] and j.get("log_mtime") and t - j["log_mtime"] > al_cfg["log_silent_min"] * 60:
            raw_silent = t - j["log_mtime"]
            tier = _silent_tier(silent_s, al_cfg["log_silent_min"] * 60)
            key = f"log_silent:{j['id']}{run}:{tier}" if tier else f"log_silent:{j['id']}{run}"
            extra_hint = "（长静默升级提醒：请核查是否卡死，确认卡死可用 labmon queue kill 受控终止）" if tier else ""
            alerts.append(alert(key, "agent", f"任务 {j['id']} 的日志已 {raw_silent / 60:.0f} 分钟没更新{extra_hint}"))


def _par_hint(q: dict, lane: dict, cfg: dict, work: dict, alerts: list, where: str) -> None:
    """调 par 提示（#671 PR3）：清单的并行窗口占满、还有行没开跑，领它的台此刻还能再放行时出 par:<项目>:<车道>:<现在的 par> 只给实验会话。
    数据是 worker 推演写在 plan 车道上的 more（forecast.par_hints：本机清单由所在那台出，共享清单由这个池的积压推演机合各台的出），这里只从出它的那台找出来写成一句；
    key 带现在的 par：同一个 par 一直可调只叫醒一次，调过以后还能再加是新的一件。早多少按推演比，只是估计，真放行照样过加行门槛。"""
    root, jobs, pid = lane.get("root"), lane.get("queue"), q.get("reg_shared")
    if not root or not jobs:
        return
    # 只读出这条提示的那台：本机清单是登记它的主机；共享清单是这个池、本项目这条的积压推演机（shared_lists 的 fc）。
    # 别的主机上同路径的清单（独立主机目录可以相同）、别的项目、别的池的提示不套到这条上
    st = lambda e: (e.get("status") or {}) if e.get("worker_up") and not e.get("error") else {}       # worker 不在、读失败的不算
    srcs = [st(work["wst"].get(q["host"]) or {})] if not pid else [
        st(e) for _, e in sorted(work["wst"].items())
        if any(x.get("fc") and x.get("pool") == pid and x.get("project") == cfg["id"] and same_list(x, root, jobs) for x in st(e).get("shared_lists") or ())]
    h = next((ln["more"] for s in srcs for ln in (s.get("plan") or {}).get("lanes") or []
              if ln.get("more") and ln.get("project") == cfg["id"] and ln.get("root") and same_list({"root": ln["root"], "jobs": ln.get("queue")}, root, jobs)), None)
    if not h:
        return
    hcfg = work["hcfg"]
    per = "、".join(f"{(hcfg.get(x) or {}).get('label') or x} {n} 行" for x, n in sorted(h["hosts"].items()))
    a, b = h.get("from"), h.get("to")
    gain = (f"按推演这 {h['left']} 行约 {fmt_time(a)} 跑完，调到 {h['n']} 后约 {fmt_time(b)}" if a and b
            else f"按推演调到 {h['n']} 后这 {h['left']} 行约 {fmt_time(b)} 跑完（现在的推演排不出何时跑完）" if b
            else "调后何时跑完推演排不出（有行放不下或在等别处）")
    caveat = ("共享清单的积压推演不建模留卡与屏障回填、卡的利用率、加行门槛等（docs/worker.md「积压推演不建模的约束」）"
              if q.get("reg_shared") else "推演按此刻的空卡与余量")
    alerts.append(alert(
        f"par:{cfg['id']}:{q['id']}:{h['par']}", "agent",
        f"{where} 并行窗口已占满（par={h['par']}，还有 {h['left']} 行没开跑），此刻还能再放：{per}。"
        f"要多跑就执行 labmon queue par {q['host']} {jobs} {h['n']} --project {cfg['id']} --root {root}；{gain}。"
        f"只是估计：{caveat}，真放行照样过加行门槛（卡吃满、容器限流时不加行）"))


def _shared_view(q: dict, wst: dict, t: float, *, regs: list[dict] | None = None, project: str | None = None,
                 pool_map: dict[str, dict] | None = None, all_hosts: list[dict] | None = None) -> dict:
    """算力池共享车道（#581）按领这个池的各台（池内成员与同共享盘借来的主机，#671）的 worker 状态（工作台快照，没过期、pure.consumes 认它在领这个池的）合出来的：
    plans {任务: 推演里的那一条}：在跑的取认领它的那台（run 条），没认领的取积压推演机推的那一条（状态晚一轮时两台都推了的取开始最早的）；
    waiting / dep / head / bad / cpu_wait 统一经 probe.aggregate_lane_waiting(..., shared=True) 确定性规约（隔离单机 held，#869）、
    stuck 推演里排不上的原因、par（shared_lists 的）；
    consumers / consumer_spans 经 pool.shared_consumer_view 复用 pool.claim_sources / worker.pure.consumes 算出的真实消费主机列表及 [since, returned] 参与窗口（含同池/同盘已归还主机，#875）；
    up 有没有一台在管：池内成员在领这个池（consumes）、worker 进程在的（config.worker_on：新鲜或慢）就算，共享登记是全池的，
    刚切到共享还没列进 shared_lists、或 worker 慢状态没跟上时照样有人接（#614）；按这条的项目问 consumes（状态 shared_scope）：借来只领别的项目的、来源已撤只收尾的不算；推演与等待原因只取状态新鲜的。
    认领行冻结不按这一轮哪台读到了状态判（探针一轮出错、刚出池都会读不到），按 pool.frozen_claim（与 queue retry --force 同一门槛）。"""
    pid = q["reg_shared"]
    proj = q.get("project") or project
    plans: dict = {}
    consumers, consumer_spans = PO.shared_consumer_view(
        pid, proj, wst, regs=regs, pool_map=pool_map, hosts=all_hosts, include_returned=True,
    )
    wait_items: list[dict] = []
    out = {"plans": plans, "waiting": None, "dep": None, "head": None, "bad": {}, "cycles": [], "bad_deps": {},
           "win_deadlock": False, "active_wait": False, "cpu_wait": None, "stuck": None, "par": None, "up": False,
           "consumers": consumers, "consumer_spans": consumer_spans}
    for hid, e in sorted(wst.items()):
        st = e.get("status") or {}
        if not worker_on(e) or e.get("error") or not consumes(st, pid):
            continue
        sl = next((x for x in st.get("shared_lists") or [] if same_list(x, q.get("root"), q.get("jobs"))), None)
        if consumes(st, pid, q.get("project")):   # 会读这个项目的共享登记才算在管：借来只领别的项目的、来源已撤只收尾的不算（#671）
            out["up"] = True
        if sl is None or not e.get("worker_up"):
            continue
        out["par"] = out["par"] or sl.get("par")
        for ln in (st.get("plan") or {}).get("lanes") or []:
            if not (ln.get("root") and same_list({"root": ln["root"], "jobs": ln.get("queue")}, q.get("root"), q.get("jobs"))):
                continue
            if ln.get("stuck") and sl.get("fc"):
                out["stuck"] = ln["stuck"]
            for j in ln.get("jobs") or []:
                o = plans.get(j["name"])
                if o is None or (j.get("run") and not o.get("run")) or (not o.get("run") and not j.get("run") and j["t0"] < o["t0"]):
                    plans[j["name"]] = j
        for w in st.get("waiting") or []:
            if w.get("root") and same_list({"root": w["root"], "jobs": w.get("queue")}, q.get("root"), q.get("jobs")):
                wait_items.append(w)
    agg = aggregate_lane_waiting(wait_items, shared=True)
    out.update(waiting=agg["wait"], dep=agg["dep"], head=agg["head"], bad=agg["bad"], cycles=agg["cycles"],
               bad_deps=agg["bad_deps"], win_deadlock=agg["win_deadlock"], active_wait=agg["active_wait"], cpu_wait=agg["cpu"])
    return out


def _queued_times(jobs: list[dict], plans: dict, t: float, pid: str, par: int = 1, exact: bool = False) -> None:
    """一条车道上排队任务的预计开始与结束：取 worker 推演的（同机各项目一起排），再与这一轮对齐（#64）。
    推演用的在跑任务结束是看板上一轮写的 eta.json（整分钟取整），又是几分钟前算的；运行中的条却是这一轮按进度算的（_job_times），
    原样拼在一起，同一车道上前后两条就重叠或留缝。串行车道一次只跑一个，所以按推演顺序（在跑的在前）走一遍：
    推演里接着前一个开始的（t0 等于前一个推演的 t1：被它挡着）跟着前一个挪，可前可后；不是接着的（等资源、等依赖）不提前，
    只在会和前一个重叠时往后挪；都不早于现在（推演之后该开始还没开始的从现在算）。结束跟着开始挪，
    写了依赖的占位任务结束跟着它等的任务，不随它自己开始晚了往后挪：等的都是这条车道上还没跑完的（pid 是本项目、这一轮定下了结束）时，
    取它们这一轮的结束与它自己的开始里最晚的，往前拉时不留推演的旧结束（#86）；等别的车道、别的项目的，或等的在这条车道上已跑完
    （同名的可能在别处重跑，还会跑的盖过以前的结果，见 Worker.dep_state），这里不知道那边这一轮的结束，仍取 max(推演的结束, 开始)。不归 worker 管的队列没有推演，排队的不写预计时间。
    并行清单（par>1，或运行中调小了 par、在跑的还不止一行，#147）不对齐：几格怎么接、谁等谁只有 worker 的推演（simulate 的窗口）算得对，
    看板照搬推演的时刻，只把该开始还没开始的从现在算（结束跟着挪）。推演按看板每轮写的 eta.json 重算，落后的至多一轮采集。
    算力池共享车道（exact，#581）同并行清单照搬：在跑的在认领它的那台，积压只在积压推演机的推演里排了一次（已按全池 par 等别处在跑的行），不再按单机串行接一遍。"""
    run = [j for j in jobs if j["status"] == "running"]
    queued = sorted((j for j in jobs if j["status"] == "queued" and plans.get(j["id"])), key=lambda j: plans[j["id"]]["t0"])
    if par > 1 or len(run) > 1 or exact:
        for j in queued:
            pl = plans[j["id"]]
            j["plan_start_ts"] = s = max(pl["t0"], t)
            j["eta_ts"] = pl["t1"] and (max(pl["t1"], s) if j["hold"] and pl.get("deps") else pl["t1"] + s - pl["t0"])
            if pl.get("after"):
                j["after"] = pl["after"]
        return
    pt1, end = None, None          # 前一个：推演里的结束、这一轮定下的结束
    ends = {}                      # 这条车道上没跑完的：这一轮定下的结束
    for j in run:
        pt1, end = (plans.get(j["id"]) or {}).get("t1"), j.get("eta_ts")
        ends[j["id"]] = end
    for j in queued:
        pl = plans[j["id"]]
        s = pl["t0"] + (end - pt1 if pt1 is not None and end is not None and abs(pl["t0"] - pt1) <= 1 else 0)
        s = max(s, t, end or t)
        j["plan_start_ts"] = s
        if pl["t1"] and j["hold"] and pl.get("deps"):
            same = all(d[0] == pid and ends.get(d[1]) for d in pl["deps"])
            j["eta_ts"] = max([s] + [ends[d[1]] for d in pl["deps"]]) if same else max(pl["t1"], s)
        else:
            j["eta_ts"] = pl["t1"] and pl["t1"] + s - pl["t0"]
        ends[j["id"]] = j["eta_ts"]
        if pl.get("after"):
            j["after"] = pl["after"]          # 等到谁跑完才轮到它（[[项目, 任务]]），时间线在空档上写
        pt1, end = pl["t1"], j["eta_ts"]

def _groups(cfg: dict, snap: dict, state: dict, ratios: dict) -> None:
    """计划项：配置的在前，自动归组的按首次出现排在后面（颜色记在状态里不随顺序变）；各项的状态、任务计数、实际/估时、预计完成。"""
    groups = cfg["groups"]
    ids = {g["id"] for g in groups}
    colors = state.setdefault("auto_group_colors", {})
    fixed = {g["color"] for g in groups}
    auto_groups = []
    for j in snap["jobs"]:
        gid = j["group"]
        if gid and gid not in ids:
            ids.add(gid)
            auto_groups.append({"id": gid, "label": gid + "*", "color": pick_color(colors, gid, fixed), "auto": True})
    for g in groups + auto_groups:
        js = [j for j in snap["jobs"] if j["group"] == g["id"]]
        st = {s: sum(j["status"] == s for j in js) for s in ("done", "failed", "running", "queued")}
        marked = False
        dw = g.get("done_when")
        if dw:
            try:
                marked = re.search(dw["pattern"], Path(dw["file"]).read_text(encoding="utf-8"), re.M) is not None
            except OSError:
                pass
        if marked and not (st["running"] or st["queued"]):   # 队列里还有任务时以队列为准，勾选写错也不会误报完成
            status = "完成"
        elif st["running"]:
            status = "运行中"
        elif st["queued"]:
            status = "排队中"
        elif js:
            status = "有失败" if st["failed"] else ("跑完待汇总" if dw else "完成")
        else:
            status = "未排队"
        unfinished = [j for j in js if j["status"] in ("running", "queued")]
        ends = [j.get("eta_ts") for j in unfinished]
        snap["groups"].append({"id": g["id"], "label": g["label"], "color": g["color"], "status": status, "auto": g.get("auto", False),
                               "done_when": {"file": Path(dw["src"]).name, "pattern": dw["pattern"]} if dw else None,   # 待汇总时页面提示勾哪里：monitor.toml 里写的那个文件（读的是登记目录里的副本）
                               "total": len(js), **st, "ratios": sorted(ratios.get(g["id"], {}).values(), key=lambda x: x["cls"]),   # 各类任务的 实际/估时；open：这类还有没跑完的（页面的范围只算这些）
                               "eta_ts": max(ends) if unfinished and None not in ends else None})   # 与车道同一口径：有推演不出的就不写


def _host_alerts(cfg: dict, snap: dict, state: dict, hist: list, glob_snap: dict, t: float) -> None:
    """主机级告警：GPU 空转（还有任务未完成、利用率却一直低，写明各车道在做什么）、CPU 持续被限流且本项目有超核的任务、开跑核数给少给多（只给会话）、drain 挡住本项目的任务、空闲关机风险（when_idle 检查）。"""
    al_cfg, alerts, hstate = cfg["alerts"], snap["alerts"], state.setdefault("hosts", {})
    fits = {}                                     # (how, 类按什么认, 类) → [(运行中任务, cpu_fit, 在哪, 哪台)]：cpu_low:、cpu_high: 跨主机合并（_cpu_fit_alerts）
    spec_rates: dict[str, float] | None = None    # 仅在按时计费临时主机缺 cu_rate 时惰性查询近 30 天规格速率（S7，#726）
    lane_host_map = {ln["id"]: ln["host"] for ln in snap["lanes"]}
    for hd in snap["hosts"]:
        if not hd["ok"]:
            continue
        hcaps = caps_of_entry(hd)
        tight_idle = supports(hcaps, "gpu_idle_tight")[0]
        lanes = [ln for ln in snap["lanes"] if ln["host"] == hd["id"]]
        # 占位、暂停、队首在等依赖的车道不算：卡空着是在等别的任务（依赖等不来另有 dep 告警）；不用卡的任务（车道的 no_gpu，#73）不算：卡本来就不用
        gpu_left = {ln["id"]: ln.get("unfinished", 0) - ln.get("no_gpu", 0) for ln in lanes}
        unfinished = sum(gpu_left[ln["id"]] for ln in lanes if not ln.get("holding") and not ln.get("paused") and not ln.get("dep"))
        # 按时/按 CU 计费临时实例（#690 S7 / #726 / #786）：
        # 经唯一 ephemeral.phase_gpu_idle_mode 判定阶段豁免模式：
        # - "prep"（provisioning/staging/grace）：豁免 gpu_idle；
        # - "postprocess"（显式收尾阶段）：仅在 EP.POSTPROCESS_MAX_S（默认 20 分钟）硬上限内豁免，超时立即恢复常规 gpu_idle 告警防空烧；
        # - "running"（含多路混排只要存在任意 running 要卡任务）：绝不豁免。
        if tight_idle:
            running_gpu_jobs = [
                j for j in snap["jobs"]
                if (j.get("host") or lane_host_map.get(j.get("lane"))) == hd["id"]
                and j.get("status") == "running"
                and not j.get("hold")
                and not j.get("no_gpu")
            ]
            phase_mode = EP.phase_gpu_idle_mode(hd.get("phase"), running_gpu_jobs)
        else:
            running_gpu_jobs = []
            phase_mode = "running"
        if tight_idle:
            if EP._valid_cu_rate(hd.get("cu_rate")) is None and spec_rates is None:
                spec_rates = EP.spec_cu_rates(t)
            eff_min, _cu_rate, rate_desc = EP.gpu_idle_threshold(hd, al_cfg["gpu_idle_min"], spec_rates=spec_rates)
        else:
            eff_min, rate_desc = float(al_cfg["gpu_idle_min"]), ""
        win = eff_min * 60
        hs = hstate.setdefault(hd["id"], {})
        # 同 host_id 更换 instance_id 时重置空转段、切入时刻、收尾计时与历史起点，避免旧实例去重键吞掉新实例空转告警或旧历史误顶锅（#726、#786）
        inst_id = hd.get("instance_id") if tight_idle else None
        if inst_id:
            if hs.get("instance_id") and hs["instance_id"] != inst_id:
                hs["gpu_idle"] = None
                hs["work_since"] = 0
                hs["inst_since"] = round(t)
                hs["postprocess_jobs"] = None
                hs["postprocess_exempt"] = False
            hs["instance_id"] = inst_id
        inst_since = (hs.get("inst_since") or 0) if inst_id else 0
        # 显式 postprocess 收尾阶段硬时长上限计时（#786）：按单个任务的运行身份保留收尾起点，
        # 绝不因同机其他并行任务结束或切换而重置仍在收尾任务的计时；
        # 有效豁免期内免报 gpu_idle；任一收尾任务超时后立即解除豁免且不再追加 work_since 宽限，当轮即可恢复 gpu_idle 告警。
        hs.pop("postprocess_since", None)
        hs.pop("postprocess_key", None)
        old_pp = hs.get("postprocess_jobs") if isinstance(hs.get("postprocess_jobs"), dict) else {}
        was_pp_exempt = bool(hs.get("postprocess_exempt"))
        postprocess_expired = False
        postprocess_elapsed_s = 0.0
        if tight_idle and unfinished:
            new_pp: dict[str, int] = {}
            for j in running_gpu_jobs:
                if j.get("phase") == "postprocess":
                    st_s = str(round(float(j["start_ts"]))) if j.get("start_ts") is not None else ""
                    rk = f"{j.get('lane') or ''}/{j['id']}:{st_s}"
                    new_pp[rk] = int(old_pp.get(rk) or round(t))
            if not running_gpu_jobs and hd.get("phase") == "postprocess":
                new_pp["__host__"] = int(old_pp.get("__host__") or round(t))
            hs["postprocess_jobs"] = new_pp or None
            if phase_mode == "postprocess" and new_pp:
                oldest_pp = min(new_pp.values())
                postprocess_elapsed_s = max(0.0, t - float(oldest_pp))
                if postprocess_elapsed_s >= EP.POSTPROCESS_MAX_S:
                    postprocess_expired = True
                    in_prep_phase = False
                    hs["postprocess_exempt"] = False
                else:
                    in_prep_phase = True
                    hs["postprocess_exempt"] = True
            else:
                hs["postprocess_exempt"] = False
                in_prep_phase = (phase_mode == "prep")
                if was_pp_exempt and not in_prep_phase:
                    # 从 postprocess 正常退出切回 running：给新 running 阶段重置 work_since，避免收尾期低利用率历史立刻误顶锅
                    hs["work_since"] = round(t)
        else:
            hs["postprocess_jobs"] = None
            hs["postprocess_exempt"] = False
            in_prep_phase = (phase_mode == "prep")
        if tight_idle:
            # 按时计费临时实例按“最后一次活跃/非 ok 之后的连续低利用率尾段”判断空转时长（#726）：
            # 既不受较大采集间隔（如 interval=180s > win/2）截断边界点的困扰，也不被单点采样误触发
            host_pts = [x for x in hist if x.get("host") == hd["id"] and x["t"] >= inst_since]
            low_tail: list[dict] = []
            for x in reversed(host_pts):
                if not x.get("ok") or _hist_gpu_active(x, al_cfg["gpu_idle_util"], raw_util=True):
                    break
                low_tail.append(x)
            low_tail.reverse()
            recent = [x for x in host_pts if t - x["t"] <= win and x.get("ok")]
        else:
            low_tail = []
            recent = [x for x in hist if x.get("host") == hd["id"] and t - x["t"] <= win + 60 and x["t"] >= inst_since and x.get("ok")]
        # 记录主机从空闲（无待办要卡任务）切入有要卡任务的时刻（#491）：刚切入未满 win 秒时不拿提交前空闲保活历史顶锅；
        # 旧状态缺键时 hs.get("work_since") 为 None（非 0），ws==0 → work_long==True，不压制已持续空转的老项目首轮告警
        if not unfinished or in_prep_phase:
            hs["work_since"] = 0
        elif postprocess_expired:
            hs["work_since"] = 0
        elif hs.get("work_since") == 0:
            hs["work_since"] = round(t)
        ws = hs.get("work_since") or 0
        work_long = True if postprocess_expired else (not ws or t - ws >= win)
        # 去保活实时利用率守门（#491）：常驻主机看 worker 去保活 now（仅保活时为 0）；
        # 按时计费临时实例无 ka.sh 保活，直接看客户端实时 util，与 raw_util=True 历史口径一致（#726）
        if tight_idle:
            now_active = any((g.get("util") or 0) >= al_cfg["gpu_idle_util"] for g in hd.get("gpus") or ())
        else:
            now_active = any((b.get("now") or 0) >= al_cfg["gpu_idle_util"] for b in hd.get("busy") or ())
        # 外部活跃占卡默认整卡暂停放新任务，或全为 MPS 逻辑卡（不采集实时利用率，util 为 None，#114）：不报 gpu_idle 异常，免得反复叫醒 labmon wait
        all_unacct = bool(hd.get("gpus")) and all(g.get("unacct_paused") for g in hd["gpus"])
        all_mps = bool(hd.get("gpus")) and all(g.get("backend") == "mps" for g in hd["gpus"])
        if tight_idle:
            win_slack = min(150.0, win * 0.25)
            idle_hist_ok = bool(len(low_tail) >= 2 and t - low_tail[0]["t"] >= win - win_slack)
        else:
            idle_hist_ok = bool(
                recent and t - recent[0]["t"] >= win - 150
                and all(not _hist_gpu_active(x, al_cfg["gpu_idle_util"]) for x in recent)
            )
        idle_gpu = bool(unfinished and not in_prep_phase and hd.get("gpus") and not all_unacct and not all_mps and not now_active and work_long and idle_hist_ok)
        used = bool(recent) and _hist_gpu_active(recent[-1], al_cfg["gpu_idle_util"], raw_util=tight_idle)
        since = _idle_stretch(hs, idle_gpu, used, win, t)
        if idle_gpu:
            # 写明各车道当前在做什么，便于判断是有意让出 GPU 还是卡住了
            why = []
            for ln in lanes:
                if ln.get("unfinished") and not gpu_left[ln["id"]]:
                    continue                      # 只剩不用卡的任务的车道与 GPU 空着无关，不列
                j = next((x for x in snap["jobs"] if x["lane"] == ln["id"] and x["status"] == "running"), None)
                if ln.get("paused"):
                    why.append(f"{ln['label']} 已暂停")
                elif j is None:
                    why.append((f"{ln['label']} 等待中：{ln['waiting']}" if ln.get("waiting") else f"{ln['label']} 没有运行中的任务")
                               if ln.get("unfinished") else None)
                elif j.get("suspended"):
                    why.append(f"{j['id']} 被挂起")
                elif j.get("hold"):
                    why.append(f"{j['id']} 暂停中")
                elif j.get("log_mtime"):
                    why.append(f"{j['id']} 日志 {(t - j['log_mtime']) / 60:.0f} 分钟前更新")
            why = [w for w in why if w]
            if postprocess_expired:
                why.insert(0, f"收尾阶段（postprocess）已持续 {postprocess_elapsed_s / 60:.0f} 分钟，超过 {EP.POSTPROCESS_MAX_MIN} 分钟上限")
            if tight_idle:
                res_s = _gpu_idle_res_summary(hd)
                rate_s = f"（{rate_desc}，门槛按 CU 速率收紧至 {eff_min:g} 分钟）" if rate_desc else f"（按时计费，门槛收紧至 {eff_min:g} 分钟）"
                head = (f"{hd['label']}{rate_s}：还有 {unfinished} 个{'要用卡的' if any(ln.get('no_gpu') for ln in lanes) else ''}任务未完成，"
                        f"GPU 利用率已 {eff_min:g} 分钟低于 {al_cfg['gpu_idle_util']:.0f}%"
                        + (f"，{res_s}" if res_s else "")
                        + (f"（{'；'.join(why)}）" if why else ""))
                page_why = f"，{'；'.join(why)}" if why else ""
                page_res = f"，{res_s}" if res_s else ""
                page_msg = (f"{hd['label']} GPU 空转：已 {eff_min:g} 分钟低于 {al_cfg['gpu_idle_util']:.0f}%{page_res}"
                            f"（剩 {unfinished} 个任务{page_why}），不用就停实例免烧 CU")
                agent_msg = f"{head}。先检查任务是否卡住或未用到 GPU；无需继续就执行 labmon colab stop 停实例（或看板「停止实例」）止损"
                alerts.append(alert(f"gpu_idle:{hd['id']}:{since}", "both", agent_msg, page_msg))
            else:
                alerts.append(alert(f"gpu_idle:{hd['id']}:{since}", "agent", f"{hd['label']}：还有 {unfinished} 个{'要用卡的' if any(ln.get('no_gpu') for ln in lanes) else ''}任务未完成，"
                                    f"GPU 利用率（近 10 分钟平均，只有保活时按 0）已 {al_cfg['gpu_idle_min']} 分钟低于 {al_cfg['gpu_idle_util']:.0f}%"
                                    + (f"（{'；'.join(why)}）" if why else "")))
        if hcaps.runner != "worker":
            continue
        # CPU 被配额限流（#39）：worker 判的（Worker.throttle，门槛只在那边），持续满时本项目有超核的任务才报；key 带这一段的起点，同一段只叫醒一次
        st = next((e.get("status") for e in glob_snap.get("hosts", []) if e["id"] == hd["id"]), None)   # 工作台快照里这台 worker 的状态
        th = (st or {}).get("throttle")
        over = [o for o in (th or {}).get("over") or [] if o.get("project") == cfg["id"]] if (th or {}).get("alert") else []
        if over:
            who = "、".join(f"{o['name']} 实测 {o['cores']:g} 核（给 {o['give']} 核）" for o in over)
            thr = "" if th.get("thr") is None else f" {th['thr']:g}%"
            say = f"{hd['label']}：容器 CPU 被配额限流{thr}（已持续 {fmt_dur(th['for'])}），本项目超核的任务：{who}"
            alerts.append(alert(f"throttle:{hd['id']}:{th['since']}", "both",
                                f"{say}。没设的 OMP/MKL/OPENBLAS 线程数 worker 已缺省成 $LABMON_CPUS，仍超核的是别处写死了：查代码、.env 与清单行前缀里的线程数与进程数"
                                "（OMP_NUM_THREADS 等、torch.set_num_threads、DataLoader num_workers、进程池；按 nproc 取的是宿主机的核数），改成按 $LABMON_CPUS；"
                                "确实要更多核就在清单那一行写 cpus=，下次放行按它记账", say))
        # 开跑给的核数给少了、给多了（#46）：worker 判的（运行中任务的 cpu_fit，门槛只在 worker 的 cpu_fit），本项目的清单任务才报、只给会话；
        # 车道按清单认（目录 + 清单，list_path）：同一台上两条清单可以有同名任务。给少的加不了核（sug 为 None：已给到配额，或配额被同机别的任务与同类分完了，#112）不报。
        # 按类（cpu_fit 的 cls：tag，否则去种子号同名）跨主机合并、循环后一起报（#91）
        by_q = {list_path(ln["root"], ln["queue"]): ln for ln in lanes if ln.get("root") and ln.get("queue")}
        for r in (st or {}).get("running") or []:
            f, lane = r.get("cpu_fit"), by_q.get(list_path(r.get("root"), r.get("queue")))
            if not f or not f.get("sug") or r.get("kind") != "queue" or r.get("project") != cfg["id"] or lane is None:
                continue
            # 类连同来源（by：tag 还是去种子号的名字）认：tag 恰好等于另一类的名字时不合并（#99）。
            # 还没升级的 worker 不给 cls：按任务名各报一条（by 记 job；部署拉起新 worker 后就没有了）
            by, cls = (f.get("by") or "name", f["cls"]) if f.get("cls") else ("job", r["name"])
            fits.setdefault((f["how"], by, cls), []).append((r, f, f"{hd['label']} {lane['label']}", hd["label"]))
        # drain 是整台主机的（续租预备、跑完就还、别的会话手动下的）：挡住本项目的任务时报一次，免得会话一直睡着不知道
        dr = [ln for ln in lanes if ln.get("held") == "drain" and ln.get("unfinished")]
        if dr:
            ht = max((ln.get("held_t") or 0 for ln in dr), default=0)   # 这条 drain 下的时刻（#129）：撤了再下是新的一件
            alerts.append(alert(f"drain:{hd['id']}" + (f":{ht}" if ht else ""), "agent", f"{hd['label']} 不放新任务（{dr[0]['waiting']}），本项目还有 "
                                f"{sum(ln['unfinished'] for ln in dr)} 个任务在等；drain 管整台主机，可能是续租预备、跑完就还或别的会话下的，看工作台的临时指令"))
        # 空闲关机风险：卡上有进程、或有任务在跑就不算空闲。任务看本项目的车道，同机别的项目的经工作台快照里 worker 的状态看
        # （刚起来还没占卡的也算）；暂停占位不算，它不占卡、只能靠保活。
        ids = {ln["id"] for ln in lanes}
        wrun = (st or {}).get("running") or []
        busy = (any(ln.get("alive") for ln in lanes) or bool(hd.get("gpu_procs")) or any(not j.get("hold") for j in wrun)
                or any(g.get("unacct_paused") for g in hd.get("gpus") or [])
                or any(j["status"] == "running" and not j["hold"] and j["lane"] in ids for j in snap["jobs"]))
        hcfg = next(h for h in cfg["hosts"] if h["id"] == hd["id"])
        idle = [c for c, cd in zip(hcfg["checks"], hd.get("checks") or []) if c.get("when_idle") and cd.get("state") == "fail" and not busy]
        # 队列跑完到 worker 拉起保活之间有约半分钟空档，平台按空闲关机要几个小时：连续空闲 IDLE_GRACE_S 才报
        hs["idle_since"] = (hs.get("idle_since") or t) if idle else None
        for c in idle if hs["idle_since"] and t - hs["idle_since"] >= IDLE_GRACE_S else []:
            idle_say = f"{hd['label']}：{c['when_idle']}（卡上没有进程、也没有任务在跑）"
            alerts.append(alert(f"idle:{hd['id']}:{c['id']}", "both",
                                f"{idle_say}：先看本项目没跑的任务为什么没放（项目页车道状态、labmon worker status {hd['id']}），"
                                f"worker 不在就 labmon worker start {hd['id']}；保活由 worker 管，不自己 ka.sh start", idle_say))

    alerts.extend(_cpu_fit_alerts(fits))


def _gpu_idle_res_summary(hd: dict) -> str:
    """提炼临时实例 gpu_idle 告警的精简资源现场摘要（仅复用快照既有 cpu_pct 与 gpus 显存，单位 MiB → GiB，#848）。"""
    parts: list[str] = []
    cpu_val = hd.get("cpu_pct")
    if cpu_val is None and isinstance(hd.get("cpu"), dict):
        cpu_val = hd["cpu"].get("pct")
    if isinstance(cpu_val, (int, float)) and not isinstance(cpu_val, bool) and math.isfinite(cpu_val):
        pct = min(100.0, max(0.0, float(cpu_val)))
        parts.append(f"CPU {pct:.0f}%")
    valid_gpus: list[tuple[float, float]] = []
    for g in hd.get("gpus") or ():
        if not isinstance(g, dict):
            continue
        u, tot = g.get("mem_used"), g.get("mem_total")
        if (isinstance(u, (int, float)) and not isinstance(u, bool) and math.isfinite(u) and u >= 0
                and isinstance(tot, (int, float)) and not isinstance(tot, bool) and math.isfinite(tot) and tot > 0):
            valid_gpus.append((float(u), float(tot)))
    if valid_gpus:
        if all((u / 1024.0) < 0.5 or (u / tot) < 0.03 for u, tot in valid_gpus):
            parts.append("显存已释放")
        else:
            used_gib = sum(u for u, _ in valid_gpus) / 1024.0
            tot_gib = sum(tot for _, tot in valid_gpus) / 1024.0
            tot_s = f"{tot_gib:.0f}" if tot_gib >= 10.0 else f"{round(tot_gib, 1):g}"
            parts.append(f"显存 {used_gib:.1f}/{tot_s} GiB")
    return "、".join(parts)


def _idle_stretch(hs: dict, idle: bool, used: bool, gap: float, t: float) -> int | None:
    """GPU 空转的这一段从何时起（gpu_idle: 的 key 带它，#129）：条件第一次成立时记下（看板状态里这台的 gpu_idle.since）。
    idle 是整个窗口都低于门槛（_host_alerts 的条件），一个超线样本就让它假上 gpu_idle_min 分钟，不能拿它的否定判结束（Codex 审 #133）；
    所以只在 GPU 真用起来（used：最新一个采样过了门槛）时记 off，连续满 gap（gpu_idle_min）才算这一段结束，中途又有低于门槛的采样就清掉 off。
    门槛两侧短暂来回仍是同一段、同一个 key，labmon wait 不重复叫醒；GPU 真用起来过一阵再空转是新的一段，6 小时内也叫醒。
    返回此刻这一段的起点（不在空转为 None）。"""
    gi = hs.get("gpu_idle") or {}
    if gi.get("off") and t - gi["off"] >= gap:
        gi = {}
    if idle:
        gi = {"since": gi.get("since") or round(t)}
    elif gi and used:
        gi["off"] = gi.get("off") or round(t)
    elif gi:
        gi.pop("off", None)
    hs["gpu_idle"] = gi or None
    return gi.get("since") if idle else None


def _cpu_fit_alerts(fits: dict) -> list:
    """开跑核数给少、给多的告警（只给会话，#46）：同一个项目同一类（tag，否则去种子号同名）的合成一条，跨主机（#91）。
    key cpu_low:<来源>:<类>、cpu_high:<来源>:<类>（来源 tag 或 name，旧 worker 没给类的是 job:<任务名>）不带任务名：同类后面的任务接着被判出来时
    key 不变，消失后 6 小时内再出现不再叫醒（waits._new_alerts，#88）；带来源，tag 恰好等于另一类的名字时两类不共用去冗余记录（#99）。
    给少了的建议值 worker 已按各台的配额、同机别的任务已记的核与同类几条同时在跑封顶（cpu_budget，#112）：各台的值不同时按主机分写，
    并写出各台配额多少、别的任务记了多少（照取最大值写，在配额小的那台上照做会超）。
    fits 由 _host_alerts 收集：(how, 类按什么认, 类) → [(运行中任务, cpu_fit, 在哪, 哪台)]。"""
    out = []
    for (how, by, cls), xs in fits.items():
        if len(xs) == 1:
            subj = f"任务 {xs[0][0]['name']}（{xs[0][2]}）"
        else:                                     # 按主机车道列：本机 车道 1：a_s1、a_s2；别的主机 车道 2：a_s3
            who = "；".join(f"{w}：{'、'.join(x[0]['name'] for x in xs if x[2] == w)}" for w in dict.fromkeys(x[2] for x in xs))
            subj = f"{'同 tag' if by == 'tag' else '同类'} {cls} 的 {len(xs)} 个任务（{who}）"

        def rng(k):                               # 几个任务的平均核数、峰值：一样的写一个，否则写范围
            a, b = min(x[1][k] for x in xs), max(x[1][k] for x in xs)
            return f"{a:.1f}" if round(a, 1) == round(b, 1) else f"{a:.1f}–{b:.1f}"
        give = "、".join(f"{g:g}" for g in sorted({x[1]["give"] for x in xs}))
        if how == "low":
            best = {}                             # 各台建议值最大的那一份（同一台同类的封顶相同，give 不同时 2 倍不同）
            for x in xs:
                if x[3] not in best or x[1]["sug"] > best[x[3]]["sug"]:
                    best[x[3]] = x[1]
            sugs = {f["sug"] for f in best.values()}
            write = f"写 cpus={sugs.pop()}" if len(sugs) == 1 else "按主机写 " + "、".join(f"{h} 上 cpus={f['sug']}" for h, f in best.items())
            room = "；".join(_cpu_room_text(h if len(best) > 1 else "这台", f["room"]) for h, f in best.items() if f.get("room"))
            full = any(f.get("room") and f["sug"] >= f["room"]["per"] for f in best.values())   # 建议值已到每条最多能给的
            out.append(alert(f"cpu_low:{by}:{cls}", "agent",
                             f"{subj}近 10 分钟均用 {rng('avg')}/{give} 核且卡利用率 <50%：核数可能偏少。"
                             f"未开跑同类{write}" + (f"（{room}{'，已达上限' if full else ''}）" if room else "")
                             + "，按 $LABMON_CPUS 设线程，在跑不必停（见 alerts.md）"))
        else:
            sug = max(x[1]["sug"] for x in xs)
            hint = "、".join(f"{c:g}" for c in sorted({x[0]["cpus"] for x in xs if x[0].get("cpus") is not None})) or "?"
            out.append(alert(f"cpu_high:{by}:{cls}", "agent",
                             f"{subj}清单 cpus={hint}（给 {give} 核），1 分钟峰值仅 {rng('peak')} 核：写多了。"
                             f"同类跑满几次后自动按实测记账，一般不必改；想立即让出核可改为 cpus={sug} 或删 cpus=，在跑不必停（见 alerts.md）"))
    return out


def _cpu_room_text(where: str, rm: dict) -> str:
    """cpu_low: 里一台的核预算（worker 的 cpu_budget）：配额、同类几条同时在跑、别的任务已记的、labmon 之外占的、每条最多几核。"""
    bits = [f"{where}配额 {rm['cap']} 核" if where == "这台" else f"{where} 配额 {rm['cap']} 核"]
    if rm.get("same", 1) > 1:
        bits.append(f"同类 {rm['same']} 条同时在跑")
    if rm.get("other", 0) >= 0.1:
        bits.append(f"别的任务记了 {rm['other']:g} 核")
    if rm.get("out", 0) >= 0.1:
        bits.append(f"labmon 之外{'与给对方的预留' if rm.get('kept') else ''}占 {rm['out']:g} 核")
    return "，".join(bits) + f"，每条最多 {rm['per']} 核"


NO_WORK_WAKE_S = 86400   # 项目跑空后这么久内给实验会话那条 no_work:（只给会话，#43）


def _ephemeral_alerts(cfg: dict, snap: dict, raw_by_host: dict, t: float) -> None:
    """推模式临时主机告警（#213、#561、#715）：
    - host_down:<主机>:<实例>（to=both）：运行中失联/被回收（取代旧 ephemeral_down）；
    - host_expiring:<主机>:<实例>（to=both）：在线且连续运行满 22h（距 24h 上限 ≤ 2h），或在跑任务预计结束明显越过 24h 释放线（取代旧 ephemeral_ttl_warn）；
    - ephemeral_dup（to=agent）：同项目多实例重复 job_id；
    - ephemeral_unmonitored（to=both）：项目主人的 Colab 活跃数连续两次同步都多于看板在线临时主机数（EP.unmonitored_colab，#676）；
    - colab_budget（to=both）：本项目有在线 Colab 实例时，项目主人的 CU 按当前速率撑不到在跑任务的预计结束，或余额低于 EP.COLAB_LOW_CU（EP.colab_budget，#700）。
      key 按成立的条件种类（short、low），条件不变不重复叫醒；摘要过时或速率为 0（同步早于开机）不报。"""
    alerts = snap["alerts"]
    lane_host = {ln["id"]: ln["host"] for ln in snap["lanes"]}
    for hd in snap["hosts"]:
        if caps_of_entry(hd).source != "ephemeral" or hd.get("released"):
            continue
        p = raw_by_host.get(hd["id"]) or {}
        if not hd.get("ok"):
            lost = p.get("lost_jobs") or []
            if not lost:
                continue
            names = "、".join(x["id"] for x in lost)
            arts = list(dict.fromkeys(x["artifact_dir"] for x in lost if x.get("artifact_dir")))
            storage = p.get("storage") or hd.get("mounts") or []
            art_vols = [(a, EP.artifact_vol(a, storage)) for a in arts]
            art_s = f"；产物目录：{'、'.join(EP.artifact_vol_text(a, storage) for a in arts)}" if arts else ""
            all_local = bool(art_vols) and all(v and not v["persistent"] for _, v in art_vols)
            why = hd.get("error") or "心跳超时"
            page_msg = f"{hd['label']} 失联（{why}），中断：{names}{art_s}"
            if all_local:
                agent_msg = (
                    f"{page_msg}。产物在容器本地盘，实例销毁会丢失；先核实旧实例及任务已停"
                    "（必要时 labmon colab stop 止损），还能连就先拷回本地产物，"
                    "确认离线后再在新实例重跑并将重要产物写入 Google Drive"
                )
            else:
                agent_msg = f"{page_msg}。确认旧实例离线后，在新 Colab 实例挂载云盘从 ckpt/latest.pt 续跑"
            iid = p.get("instance_id") or "none"
            alerts.append(alert(f"host_down:{hd['id']}:{iid}", "both", agent_msg, page_msg))
            continue
        end_ts = hd.get("ttl_end") if hd.get("ttl_end") is not None else EP.ttl_end(hd.get("started_at"))
        if end_ts is None:
            continue
        end_f = float(end_ts)
        left_s = end_f - t
        near_limit = left_s <= EP.TTL_WARN_LEFT_S
        running_on_host = [
            j for j in snap["jobs"]
            if j.get("status") == "running" and (j.get("host") or lane_host.get(j.get("lane"))) == hd["id"]
        ]
        over_jobs = [
            j for j in running_on_host
            if j.get("eta_ts") is not None and j.get("eta_source") != "无估时"
            and float(j["eta_ts"]) > end_f + EP.TTL_OVERRUN_MARGIN_S
        ]
        if not (near_limit or over_jobs):
            continue
        max_h_s = f"{EP.MAX_RUN_HOURS:g}h"
        reasons: list[str] = []
        if left_s <= 0:
            reasons.append(f"已达 {max_h_s} 参考上限（参考释放时刻 {fmt_time(end_f)}）")
        elif near_limit:
            run_s = max(0.0, t - float(hd["started_at"])) if hd.get("started_at") else max(0.0, EP.MAX_RUN_S - left_s)
            reasons.append(f"已连续运行 {fmt_dur(run_s)}，距 {max_h_s} 参考释放（{fmt_time(end_f)}）仅剩 {fmt_dur(left_s)}")
        if over_jobs:
            names = "、".join(j["id"] for j in over_jobs)
            max_eta = max(float(j["eta_ts"]) for j in over_jobs)
            reasons.append(f"在跑任务 {names} 预计 {fmt_time(max_eta)} 结束，将越过 {max_h_s} 参考释放线（{fmt_time(end_f)}）约 {fmt_dur(max_eta - end_f)}")
        art_src = over_jobs or running_on_host
        arts = list(dict.fromkeys(j["artifact_dir"] for j in art_src if j.get("artifact_dir")))
        if not arts and hd.get("artifact_dir"):
            arts = [hd["artifact_dir"]]
        storage = p.get("storage") or hd.get("mounts") or []
        art_vols = [(a, EP.artifact_vol(a, storage)) for a in arts]
        art_s = f"；产物目录：{'、'.join(EP.artifact_vol_text(a, storage) for a in arts)}" if arts else ""
        has_local = any(v and not v["persistent"] for _, v in art_vols)
        head = f"{hd['label']} 临近 {max_h_s} 释放：{'；'.join(reasons)}"
        if has_local:
            page_msg = f"{head}{art_s}。本地盘产物会随销毁丢失，同步到 Drive 或拷回，勿开新任务"
            agent_msg = f"{head}{art_s}。产物位于容器本地盘，实例销毁即丢失，尽快同步至 Google Drive 或拷回本机，勿在该实例再开新任务"
        else:
            page_msg = f"{head}。确认 checkpoint 已存 Drive，勿开新任务"
            agent_msg = f"{head}{art_s}。确认 checkpoint 已同步至 Google Drive，勿在该实例再开新任务；跑不完就准备新开 Colab 实例挂载云盘续跑"
        iid = hd.get("instance_id") or p.get("instance_id") or "none"
        alerts.append(alert(f"host_expiring:{hd['id']}:{iid}", "both", agent_msg, page_msg))
    for jid, xs in sorted(EP.duplicate_jobs(cfg["id"], t).items()):
        hosts_s = "、".join(f"{x['label']}（{x['instance_id']}）" for x in xs)
        arts = list(dict.fromkeys(x["artifact_dir"] for x in xs if x.get("artifact_dir")))
        art_s = f"（产物目录 {'、'.join(arts)}）" if arts else ""
        alerts.append(alert(
            f"ephemeral_dup:{cfg['id']}:{jid}", "agent",
            f"同项目多个临时实例同时在跑任务 {jid}（{hosts_s}）{art_s}：存在云盘并发写入冲突风险，请核对并停止重复实例",
        ))
    for um in EP.unmonitored_colab(cfg["id"], t):
        extra = um["active"] - um["online"]
        head = (f"Colab 上有 {um['active']} 台实例在计费，看板只在线 {um['online']} 台：{extra} 台没接上看板"
                f"（{fmt_time(um['since'])} 起连续同步都多，最近一次 {fmt_time(um['updated'])}），可能卡在接入监控之前空烧额度")
        page_msg = (f"Colab 多出 {extra} 台未纳管（计费 {um['active']} 台，在线 {um['online']} 台，"
                    f"{fmt_time(um['since'])} 起），让会话补挂监控或 labmon colab stop 停掉")
        agent_msg = (f"{head}。在本机按各会话（-s）核对是哪台没上报：本会话开的、训练还在跑就用 "
                     f"labmon colab launch -s <会话> attach --pid <PID> [--log <PATH>] 补挂（见 colab.md 步骤 5）；"
                     f"卡住或不再需要的 labmon colab stop -s <会话> 止损；不是本会话开的先问用户。"
                     f"处理完 labmon colab sync 一次，活跃数不再多于在线数告警即消失")
        alerts.append(alert(f"ephemeral_unmonitored:{um['user']}:{round(um['since'])}", "both", agent_msg, page_msg))
    cb = EP.colab_budget(cfg["id"], snap, t, rates=False) if any(caps_of_entry(h).source == "ephemeral" and h.get("ok") for h in snap["hosts"]) else None
    if cb and (cb["short"] or cb["low"]):
        kinds = [k for k in ("short", "low") if cb[k]]
        # 项目告警进项目快照，看得到这个项目的管理员也看得到：只写结论，不写余额、速率这些个人数字（只本人可见，见 labmon status 的「Colab 额度」段）
        why = ([f"按当前速率撑不到本项目在跑 Colab 任务的预计结束 {fmt_time(cb['run_end'])}"] if cb["short"] else []) \
            + ([f"余额低于 {EP.COLAB_LOW_CU:g} CU"] if cb["low"] else [])
        head = f"Colab 额度告急：{'；'.join(why)}"
        page_msg = f"{head}，去充值或停掉不急的实例"
        agent_msg = (f"{head}。数字看 labmon status 的「Colab 额度」段；先让在跑任务把 checkpoint 存到 Drive，别再往 Colab 加新任务；"
                     f"告诉用户充值，或停掉不急的实例（labmon colab stop -s <会话>）。用户充值后 labmon colab sync 一次，数字够了告警即消失")
        alerts.append(alert(f"colab_budget:{cb['user']}:{'+'.join(kinds)}", "both", agent_msg, page_msg))


def _no_work(cfg: dict, snap: dict, glob_snap: dict, quiet: float, t: float) -> None:
    """暂时没实验：清单里没有待办，worker 上也没有本项目在跑、在等的（单元不进车道，经工作台快照看）。往清单里加任务就接着跑，不用做什么。
    起点取跑完的任务与收起的车道（quiet：_lane_specs 给的最后一次活动）里最晚的。
    这时主机的事（连不上、磁盘余量、空闲关机风险）不归它报：主机仍由工作台和在用它的项目盯着，没在用这台的会话不被叫醒。"""
    wjobs = [j for e in glob_snap.get("hosts", []) for k in ("running", "waiting") for j in (e.get("status") or {}).get(k) or []
             if j.get("project") == cfg["id"]]
    last = max([j.get("end_ts") or 0 for j in snap["jobs"]] + [quiet])
    snap["no_work_since"] = None if wjobs or any(ln.get("unfinished") for ln in snap["lanes"]) else last or t
    if snap["no_work_since"]:
        snap["alerts"] = [
            a for a in snap["alerts"]
            if not is_host_link_down(a)
            and not (a["key"].startswith("host_expiring:") and a.get("to") == "agent")
            and a["key"].split(":")[0] not in ("disk_low", "idle")
        ]
        # 跑空了叫醒实验会话一次（#43；维护者 2026-11-18 定只给会话、不推给用户）：key 带起点，这一段空着只报一次，加了任务再跑空才再报
        since = snap["no_work_since"]
        # 从没跑过任务的（刚登记）不算跑空：起点每轮都是现在，不报；空了一天以上的不再报（快照里的旧任务过了保留期，起点会往前挪）
        if last and t - since < NO_WORK_WAKE_S:
            snap["alerts"].append(alert(f"no_work:{round(since)}", "agent",
                                        f"项目从 {fmt_time(since)} 起没有活了：各车道跑空，也没有在等的任务。要接着跑就把下一批追加到各台的长期清单"
                                        f"（先 labmon worker fit <主机> <目录> <清单> --list --project {cfg['id']} 看能开几条车道）；确实做完了不用管"))


def dir_name(name: str) -> str:
    """项目根下一个目录在文字里的叫法（disk.project_storage 的 name）：「.」是项目根本层的文件，空串是还没拆开时的整个项目目录。页面上 dirName（page.html）同一口径。"""
    return "项目根下的文件" if name == "." else "整个项目目录" if not name else name


def _storage(cfg: dict, snap: dict, glob_snap: dict, t: float) -> None:
    """本项目的存储（disk.project_storage，取工作台上一轮的全局快照）进快照的 storage（项目页「本项目占用」、labmon disk 读它）；
    共享盘上本项目近 24 小时涨得快（burst，与按人的 burst: 同一条线）报 disk:<项目>，两边都给；
    单个任务跑的期间本项目目录净增超过 bigwrite_gb（big）报 bigwrite:<任务>:<结束时刻>，只给实验会话，结束 24 小时内报（#53）；
    并行的几个同项目任务用的是同一组扫描、量出来是同一个数，按 grp 合成一条（key 取最早结束的那个，_job_writes 定）。
    项目暂时没实验时照报：是项目自己的目录在涨，不是主机的事。"""
    st = snap["storage"] = DK.project_storage(cfg["id"], glob_snap)
    if st["burst"] and st["d24"]:
        top = max(st["dirs"], key=lambda d: d["d24"] or 0, default=None)
        head = (f"共享盘上本项目近 24 小时 +{gb(st['d24'])} GiB" + (f"（{dir_name(top['name'])} +{gb(top['d24'])} GiB）" if top and top["d24"] > 0 else "")
                + (f"，共享盘剩 {gb(st['free'])} GiB，按这个速度约 {st['free'] / st['d24']:.1f} 天占满" if st.get("free") else ""))
        snap["alerts"].append(alert(f"disk:{cfg['id']}", "both",
                                    head + "：能重算的缓存放 $LABMON_CACHE（用 needs= 声明），不再用的中间结果清掉；删结果、旧 checkpoint 前先问用户", head))
    for key, js in write_groups([j for j in st["jobs"] if j["big"] and t - j["t1"] < 86400]):
        snap["alerts"].append(alert(f"bigwrite:{key}", "agent", write_text(js) + "：能重算的缓存放 $LABMON_CACHE（用 needs= 声明），共享盘只留数据集、代码与结果"))
    seen_keys = {a["key"] for a in snap["alerts"]}
    for hid, sw in (st.get("standalone") or {}).items():
        root = sw.get("root") or "work"
        ak = f"disk_low:{hid}:{root}"
        if ak in seen_keys:
            continue
        dg = sw.get("disk_gate") or {}
        free, warn_gb, quota_gb, wb = sw.get("free"), sw.get("warn_gb"), sw.get("quota_gb"), sw.get("work_b")
        low = bool(dg.get("on")) or (free is not None and warn_gb and free < warn_gb * GIB) or (quota_gb and wb is not None and wb >= 0.85 * quota_gb * GIB)
        if not low:
            continue
        if dg.get("on"):
            short = f"{sw.get('label') or hid} 磁盘闸门已开启（暂停放新任务）"
            full = f"{sw.get('label') or hid}：{dg.get('why') or short}；可用 labmon worker clean {hid} --project {cfg['id']} 预览清理自管缓存，删 projects/ 旧产物前先问用户"
        elif quota_gb and wb is not None and wb >= 0.85 * quota_gb * GIB:
            short = f"{sw.get('label') or hid} 本地工作盘已占 {gb(wb)} / {quota_gb:g} GiB（达 85% 预警）"
            full = f"{short}：请运行 labmon disk 查看各目录与可回收项，先清理缓存（labmon worker clean {hid} --project {cfg['id']}），删旧产物前先问用户"
        else:
            short = f"{sw.get('label') or hid} 本地工作盘只剩 {gb(free)} GiB（低于 {warn_gb:g} GiB）"
            full = f"{short}：请运行 labmon disk 查看占用并清理缓存（labmon worker clean {hid} --project {cfg['id']}），低于停止线将暂停放新任务"
        snap["alerts"].append(alert(ak, "both", full, short))
        seen_keys.add(ak)


def gb(b: float) -> str:
    """共享盘上的量的文字（字节换 GiB 的数字，不带单位）：10 GiB 以内一位小数，再大取整（disk:、bigwrite: 告警与 labmon disk 共用；页面上 GB、dGB）。"""
    return f"{b / GIB:.1f}" if abs(b) < 10 * GIB else f"{b / GIB:.0f}"


def write_groups(jobs: list[dict]) -> list[tuple[str, list[dict]]]:
    """storage.jobs 按 grp 合成几组（并行的几个同项目任务用的是同一组扫描、量出来是同一个数，disk._job_writes 定 grp）：
    [(组的 key「任务:结束时刻」, 组里的任务按结束先后)]，新结束的组在前（bigwrite: 告警与 labmon disk 共用）。"""
    groups: dict = {}
    for j in jobs:
        groups.setdefault(j.get("grp") or f"{j['name']}:{j['t1']}", []).append(j)
    for js in groups.values():
        js.sort(key=lambda j: j["t1"])
    return sorted(groups.items(), key=lambda kv: -kv[1][-1]["t1"])


def write_text(js: list[dict]) -> str:
    """一组任务（write_groups 的一项）的写入量一句：谁跑的这段时间本项目在共享盘上净增多少、大头、同期还有几个本项目任务（bigwrite: 与 labmon disk 共用）。"""
    j, top = js[0], (js[0]["top"] or [None])[0]
    names = "、".join(x["name"] for x in js[:3]) + (f" 等 {len(js)} 个任务" if len(js) > 3 else "")
    more = max(x["with"] for x in js) - (len(js) - 1)
    return (f"{names} 跑的这段时间本项目在共享盘上净{'增' if j['b'] >= 0 else '减'} {gb(abs(j['b']))} GiB"
            + (f"，大头 {dir_name(top[0])} +{gb(top[1])} GiB" if top and top[1] > 0 else "")
            + (f"（同期还有 {more} 个本项目任务，一起算在内）" if more > 0 else ""))


def _wait_gone(cfg: dict, snap: dict, out_dir: Path, t: float) -> None:
    """别的会话想挂 wait 被拦下了（#142，waits.dup_refused）时出一条只给用户的 wait_dup:<项目>（被拦下后 1 小时内、正在等的会话还在时）。
    实验会话的 labmon wait 断了（#141，waits.gone_since）、项目还有活（不是暂时没实验）时，出一条只给用户的 wait_gone:<上次来等的时刻>：
    给会话的告警这时没人收。再来等一次就消失；key 带上次来等的时刻，回来后又断了是新的一件（push_owner 推给主人一次；推手机另等满 waits.WAIT_GONE_PUSH_S，#669）。"""
    from . import waits as WT                     # waits 经 overview 在上层 import 本模块，这里只能延迟 import
    r = WT.dup_refused(out_dir, t)
    if r:                                         # 一个项目只让一个会话等（#142）：别的会话想挂 wait 被拦下了，告诉用户
        snap["alerts"].append(alert(f"wait_dup:{cfg['id']}", "user",
                                    f"另一会话（{'账号 ' + r['a'] + '，' if r.get('a') else ''}{fmt_time(r['t'])}）尝试挂 labmon wait 被拦，"
                                    "要切过去就在那边跑 labmon wait --take"))
    last = WT.gone_since(out_dir, t)
    if last is None or snap.get("no_work_since"):
        return
    snap["alerts"].append(alert(f"wait_gone:{round(last)}", "user",
                                f"实验会话 {fmt_time(last)} 起断了 labmon wait，还有任务未跑完，告警送不到会话，回去重挂"))


def is_host_link_down(a: dict) -> bool:
    """判断一条告警是否为常驻主机（SSH/Agent）链路掉线告警（host_down:<主机>，to='user'；#690 U8 / #715）。
    工作台 overview.health 已另行推送与展示，项目侧 push_owner / alert_msgs / _no_work 跳过；
    推模式临时实例运行中失联（host_down:<主机>:<实例>，to='both'）携带中断任务与续跑目录，不跳过。"""
    return (a.get("key") or "").startswith("host_down:") and a.get("to") == "user"


def host_down_alert(caps: HostCaps, hid: str, label: str, *, fails: int, since: float, err: str | None) -> dict:
    """按主机能力 caps.link 生成常驻主机统一 host_down:<主机> 告警（唯一实现，#690 U8 + S3 / #715）。"""
    at = fmt_time(since, date=False)
    detail = f"：{err}" if err else ""
    if caps.link == "agent":
        msg = (f"{label}：出站 Agent 心跳连续超时 {fails} 次（{at} 起{detail}）；"
               "请检查目标机网络与本机 labmon-agent 服务状态（无入站 SSH）")
    else:
        msg = (f"{label}：SSH 探针连续失败 {fails} 次（{at} 起{detail}）；"
               "请检查主机连通、租期或是否触发 SSH 限流（勿频繁裸 ssh）")
    return alert(f"host_down:{hid}", "user", msg)


def host_expiring_lease_alert(hid: str, label: str, lease_end_ts: float, t: float) -> dict | None:
    """外租短租主机（caps.platform_ops == 'remind'）临期预警 host_expiring:<主机>:<6h|24h>:<到期时刻>（to='agent'，#715）。
    复用 health.LEASE_WARN_H 分档；用户侧已由 overview.health 推送 host_lease 与工作台 alertsOf 展示，不重复推手机。"""
    max_h, min_h = max(LEASE_WARN_H), min(LEASE_WARN_H)
    left_s = lease_end_ts - t
    if left_s > max_h * 3600:
        return None
    tier = f"{min_h}h" if left_s <= min_h * 3600 else f"{max_h}h"
    left_txt = f"已过到期时刻（{fmt_time(lease_end_ts)}）" if left_s <= 0 else f"距到期（{fmt_time(lease_end_ts)}）仅剩 {fmt_dur(left_s)}"
    msg = (f"外租主机 {label} 临近到期（{left_txt}）：请尽快将产物与日志回传本机或持久存储并逐项核对，"
           f"勿再投跑不完的长任务；如需继续使用请联系用户在外平台续租并更新到期时间（labmon host edit {hid} --until …），"
           f"退租后执行 labmon host return {hid}")
    return alert(f"host_expiring:{hid}:{tier}:{round(lease_end_ts)}", "agent", msg)


def host_cut_alert(q: dict, where: str, unfinished: int, waiting: str, hd: dict, h_cfg: dict) -> dict | None:
    """车道队首被截止挡住不会再放行时的统一 host_cut 告警（唯一实现，#690 U8 / #715）：
    - 借来主机：borrow.late 非空（约定归还是最早截止）发 host_cut:<车道>:<主机>[:<借用起点>]，复用 borrow.late_do / late_say；
    - 外租短租主机（caps.platform_ops == 'remind' 且 caps.deadline，非借来）：发 host_cut:<车道>:<主机>[:<到期时刻>]；
    - SCM 预备续租截止（续租后主机还会回来）：返回 None。"""
    head = f"{where} 还有 {unfinished} 个任务不会在这台放行：{waiting}"
    bw = hd.get("borrow") or {}
    if bw.get("late"):
        ep = f"{q['host']}:{round(bw['since'])}" if bw.get("since") else q["host"]
        return alert(f"host_cut:{q['id']}:{ep}", "both", f"{head}；{bw.get('late_do')}", f"{head}；{bw.get('late_say')}")
    hcaps = host_caps(h_cfg)
    if not bw and hcaps.platform_ops == "remind" and hcaps.deadline:
        le = hd.get("lease_end")
        if le is None and h_cfg.get("lease_until"):
            le = lease_end(None, None, h_cfg.get("lease_until"))
        ep = f"{q['host']}:{round(le)}" if le else q["host"]
        agent_msg = (f"{head}；外租主机到期前跑不完，不会在这台放行：请把清单换到其他可用主机（labmon worker add），"
                     f"或请用户在外平台续租并更新到期时间（labmon host edit {q['host']} --until …）")
        page_msg = f"{head}；外租主机到期前跑不完，可在外平台续租并更新到期时间，或由实验会话换到其他主机"
        return alert(f"host_cut:{q['id']}:{ep}", "both", agent_msg, page_msg)
    return None


def disk_low_alert(caps: HostCaps, hid: str, label: str, path: str, mount_label: str, avail_gb: float,
                   *, min_gb: float | None = None) -> dict:
    """按主机能力生成统一 disk_low:<主机>:<路径> 告警（唯一实现，#690 U8 / #715，合并旧 ephemeral_disk_low）。"""
    if caps.link == "push":
        lim = min_gb if min_gb is not None else EP.CLOUD_LOW_GB
        low = f"临时主机 {label} 云盘 {mount_label} 仅剩 {avail_gb:.2f} GiB（低于 {lim:g} GiB）"
        return alert(
            f"disk_low:{hid}:{path}", "agent",
            f"{low}：请及时清理云盘上旧 checkpoint 或已无用的归档，避免训练回写失败（严禁对 Google Drive 跑 du/find）",
        )
    low = f"{label} {mount_label} 只剩 {avail_gb:.1f} GiB"
    if caps.disk_scan == "work":
        return alert(
            f"disk_low:{hid}:{path}", "both",
            f"{low}：请运行 labmon disk 查看占用并清理缓存（labmon worker clean {hid}），删结果、旧 checkpoint 前先问用户（不跑 du、find）",
            low,
        )
    return alert(
        f"disk_low:{hid}:{path}", "both",
        f"{low}：先清本项目能重算的中间文件；删结果、旧 checkpoint 前先问用户，不是本项目的告诉用户、不动别人的文件"
        "（是谁占的：本地盘看工作台主机页“本地盘”一行，共享盘看组内服务器页「共享盘」；不跑 du、find）",
        low,
    )


def alert(key: str, to: str, msg: str, page: str | None = None) -> dict:
    """一条项目告警（#142）：key 稳定（labmon wait 按它只报一次）；to 给谁看（AUDIENCE）；msg 给实验会话（labmon wait、命令行）的那份，
    写会话照着做的操作；page 给用户（看板页面）的那份，写人话，只在 to="both" 且两份不同时给，缺省页面上也用 msg。"""
    if to not in AUDIENCE:
        raise ValueError(f"告警 {key} 的受众写错了：{to}")
    return {"key": key, "to": to, "msg": msg} | ({"page": page} if page is not None else {})


def user_alerts(alerts: list[dict], keys: bool = False) -> list:
    """页面上显眼列的告警文字（算告警数、进红框）：给用户的（to 不是 agent），文字取 page，没有就是 msg。
    只给实验会话的不列，页面上收在折叠的「给实验会话的提示」里（common.js 的 alertBox）。
    工作台的项目摘要（serve.proj_info）用它，页面上的 forUser（common.js）同一口径。keys：返回 (key, 文字)（推给项目主人按 key 去重，#167）。"""
    return [(a["key"], a.get("page") or a["msg"]) if keys else a.get("page") or a["msg"] for a in alerts if a.get("to") != "agent"]


MINE_WIN_S = 86400


def gpu_mine(pid: str, hids: list, glob_snap: dict, t: float) -> dict | None:
    """这个项目近 MINE_WIN_S 秒的平均 GPU 利用率（#51）：各任务所用卡的平均利用率（worker 的 util_mean：跑完的取工作台存的用量记录的 u，
    在跑的取全局快照 running[].use，worker 不在时只算到状态最后写的时刻），按 卡数 × 落在窗口里的秒数 加权。同卡有别的任务时 util_mean 是整卡合计。
    返回 {util 平均 %, card_s 卡·秒, n 任务数}；窗口里没有用卡的任务为 None。"""
    t0, acc, w, n = t - MINE_WIN_S, 0.0, 0.0, 0
    # 按 (主机, 任务, 开始时刻) 认一次运行：刚跑完的用量行已写、状态里还在 running 时只算一遍，用量行盖过在跑的（#54 审查）。
    # 在跑的算到现在；worker 不在（状态过期）的只算到状态最后写的时刻，停机后的时间不算
    one = {(e["id"], j.get("root"), j.get("queue"), j.get("name"), round(j.get("t0") or 0)): (len(j.get("gpus") or []), j.get("t0"), t if e.get("worker_up", True) else e["status"].get("t"),
                                                           (j.get("use") or {}).get("util_mean"))
           for e in glob_snap.get("hosts", []) if e["id"] in hids for j in (e.get("status") or {}).get("running") or [] if j.get("project") == pid}
    one.update({(h, r.get("root"), r.get("queue"), r.get("n"), round(r.get("s") or 0)): (len(r.get("g") or []), r.get("s"), r.get("t"), r.get("u"))
                for h, r in DB.query_usage(hosts=hids, project=pid, since_t=t0)})
    for k, s0, s1, u in one.values():
        d = min(s1 or 0, t) - max(s0 or 0, t0)
        if k and u is not None and d > 0:
            acc, w, n = acc + u * k * d, w + k * d, n + 1
    return {"util": round(acc / w, 1), "card_s": round(w), "n": n} if w else None


def _backfill_ephemeral_done(cfg: dict, snap: dict, work: dict, t: float) -> None:
    """按 host_id 从 SQLite usage 表回填 hide_done_hours 窗口内临时主机的历史 done 任务（#816）：
    同名 host_id 换新 instance_id 时 rec['jobs']（推模式）或容器本地盘（临时 Agent 模式）会重置，
    回填历史 done 任务进入 D.jobs 并按 (id, start_ts) 去重合并，使 GPU 曲线、D.jobs、attempts 与 laneGaps 按 host_id 完全对齐。"""
    eph_hids = {hid for hid, hc in work["hcfg"].items() if host_caps(hc).source == "ephemeral"}
    lanes_by_host: dict[str, list[dict]] = {}
    for ln in snap["lanes"]:
        if ln.get("missing") or ln.get("pool"):
            continue
        hid = ln.get("host")
        if hid and (ln.get("type") == "ephemeral" or hid in eph_hids):
            lanes_by_host.setdefault(hid, []).append(ln)
    if not lanes_by_host:
        return
    hide_s = float(cfg.get("hide_done_hours") or 24) * 3600.0
    rows = DB.query_usage(hosts=list(lanes_by_host), project=cfg["id"], since_t=t - hide_s, st_in=("done",))
    if not rows:
        return
    lane_meta = {ln["id"]: (hid, str(ln.get("root") or ""), str(ln.get("queue") or "")) for hid, lns in lanes_by_host.items() for ln in lns}
    exist_starts: dict[tuple[str, str, str, str], list[float]] = {}
    for j in snap["jobs"]:
        meta = lane_meta.get(j.get("lane"))
        if not meta or not j.get("id"):
            continue
        s_val = j.get("start_ts")
        if s_val is not None:
            hid, l_root, l_queue = meta
            exist_starts.setdefault((hid, l_root, l_queue, str(j["id"])), []).append(float(s_val))
    for hid, r in rows:
        h_lanes = lanes_by_host.get(hid)
        if not h_lanes:
            continue
        jid = str(r.get("n") or "").strip()
        s_raw, t_raw = r.get("s"), r.get("t")
        if not jid or s_raw is None or t_raw is None:
            continue
        s0, e1 = float(s_raw), float(t_raw)
        if e1 < s0:
            s0 = e1
        r_root, r_queue = str(r.get("root") or ""), str(r.get("queue") or "")
        prev_starts = exist_starts.setdefault((hid, r_root, r_queue, jid), [])
        if any(abs(ps - s0) <= 5.0 for ps in prev_starts):
            continue
        prev_starts.append(s0)
        target_ln = next(
            (ln for ln in h_lanes if ln.get("root") == r.get("root") and ln.get("queue") == r.get("queue")),
            h_lanes[0],
        )
        hold = is_hold(jid)
        job_row: dict = {
            "id": jid,
            "lane": target_ln["id"],
            "status": "done",
            "est_min": r.get("est_min"),
            "start_ts": s0,
            "end_ts": e1,
            "actual_min": round(max(0.0, e1 - s0) / 60.0, 2),
            "hold": hold,
            "group": None if hold else _group_of(jid, cfg["groups"], cfg["auto_groups"]),
            "last_line": None,
            "log_mtime": None,
            "from_usage": True,
        }
        if r.get("ngpu") == 0:
            job_row["no_gpu"] = True
        snap["jobs"].append(job_row)
        target_ln["total"] = int(target_ln.get("total") or 0) + 1
        target_ln["done"] = int(target_ln.get("done") or 0) + 1


def _attempts(snap: dict, pid: str, t: float, *, eph_hids: set[str] | None = None) -> list[dict]:
    """失败的尝试（任务后来重跑成功也留着）：时间线画成细红条，解释那段时间车道上发生了什么。
    经 SQLite usage 复合索引查询本项目用量记录（存 30 天），按主机、目录、清单对到本项目的车道。
    交回算力池的车道（#99）：车道主机是 pool，跑过的行记在实际跑的那几台下，各台都看；失败的尝试带上那台（host），
    跑完、失败的任务没有 host 的按最后一次的行补上那台，项目页把它们画在那台下面（#89：已经跑过的按实际跑的主机画）。"""
    root_lanes = [ln for ln in snap["lanes"] if ln.get("root")]
    if not root_lanes:
        return []
    has_pool = any(ln.get("pool") for ln in root_lanes)
    q_hosts = None if has_pool else list(dict.fromkeys(ln["host"] for ln in root_lanes if ln.get("host")))
    all_rows = DB.query_usage(hosts=q_hosts, project=pid, st_in=("done", "failed") if has_pool else ("failed",))   # 只用失败的（池车道另要跑完的认最后一台）：不解析别的行
    rows_by_host: dict[str, list[dict]] = {}
    for h, r in all_rows:
        rows_by_host.setdefault(h, []).append(r)
    eph_set = (
        set(eph_hids or ())
        | {h["id"] for h in snap.get("hosts") or [] if h.get("id") and caps_of_entry(h).source == "ephemeral"}
        | {ln["host"] for ln in root_lanes if ln.get("host") and ln.get("type") == "ephemeral"}
    )
    lanes_by_host: dict[str, list[dict]] = {}
    for ln in root_lanes:
        if not ln.get("pool") and ln.get("host"):
            lanes_by_host.setdefault(ln["host"], []).append(ln)
    out, last = [], {}
    for ln in root_lanes:
        if ln.get("pool"):
            mine = [(h, r) for h, r in all_rows if (r.get("root"), r.get("queue")) == (ln["root"], ln["queue"])]
        else:
            lh = ln["host"]
            h_lanes = lanes_by_host.get(lh) or []
            if lh in eph_set and h_lanes and ln is h_lanes[0]:
                # 临时主机按 host_id 兜底：未命中本机其他车道 (root, queue) 的历史失败行归入首条临时车道，与 done 回填对齐（#816）
                other_rqs = {(ol.get("root"), ol.get("queue")) for ol in h_lanes[1:]}
                mine = [(lh, r) for r in rows_by_host.get(lh) or ()
                        if (r.get("root"), r.get("queue")) == (ln["root"], ln["queue"])
                        or (r.get("root"), r.get("queue")) not in other_rqs]
            else:
                mine = [(lh, r) for r in rows_by_host.get(lh) or () if (r.get("root"), r.get("queue")) == (ln["root"], ln["queue"])]
        out += [{"name": r["n"], "lane": ln["id"], "t0": r["s"], "t1": r["t"], **({"host": h} if ln.get("pool") else {})}
                for h, r in mine if r.get("st") == "failed" and r["t"] >= t - KEEP_LONG_S]
        if ln.get("pool"):
            last.update({(ln["id"], r["n"]): h for h, r in sorted(mine, key=lambda x: x[1]["t"]) if r.get("st") in ("done", "failed")})   # 最后一次的那台
    for j in snap["jobs"]:
        if j["status"] in ("done", "failed") and not j.get("host") and (j["lane"], j["id"]) in last:
            j["host"] = last[(j["lane"], j["id"])]
    return out


def eta_by_progress(src: str | None) -> bool:
    """运行中任务的预计结束是不是真正按日志进度外推出来的（近期速度、进度、进度（停了一阵））：
    overview._to_worker 据此写进 eta.json 的 prog，worker 的 run_tot 只把这些算作“按进度估”，
    避免把没有进度行时看板回写的估时（开始 + 预计时长）当成按进度估的回声（#149）。"""
    return src in ("近期速度", "进度", "进度（停了一阵）")


def _segment_eta(pr, samples: list, seg: dict | None, el: float, floor: float | None, is_multi: bool, t: float,
                 hold: bool = False, paused: float = 0.0) -> tuple[float, str, float | None] | None:
    """运行中任务的剩余秒数：返回 (剩余, 来源, 速度 步/分钟) 或 None（交给估时、无估时等后备）。

    PROGRESS 只当作当前这一段的进度：有近期速度用近期速度，否则按这一段里第一个采样到最新采样的平均速度外推。
    第一段从第一个步数 > 0 的采样算起，不按任务开始时刻：开头加载、预热可能长时间不打进度（Issue #14：开头 102 分钟不打，
    按任务开始外推把预计结束推到 31～88 小时后），一行进度报出的步数也分不清是开头没做活还是做了没打。
    第一段只有一个步数 > 0 的采样时按 估时 − 已用；没有估时或已超估时按 overrun_left（已用的 20%、至少 10 分钟，与 worker 的
    run_end 同一口径），不按已用时间外推（Issue #17：开头静默比估时还长时同样出尖峰）。下一轮有了第二个采样就换成平均速度。
    返回的剩余都从 t 起算：按速度外推的（近期速度、进度）剩余步数是最后一个采样时的，从那个采样的时刻起算再扣掉到 t 的这段，
    日志隔一阵才打一行时预计结束不随采集轮次往后漂、新进度来了再跳回（#140；外推的结束已过还在跑时剩下的步数从现在起算，不写 0）；paused 是最后一个采样之后被挂起的秒数，不算在扣掉的这段里。
    多段任务（见过分段、同组任务分过段，或进度已到头仍在跑）剩余至少是 整个任务估时 − 已用，后面还没打进度的段不会被漏掉；
    刚换段还没有速度时也用它。进度停了（不打进度的段，如核对、审计）不再按比例外推，改用估时；没有估时才按平均速度（起点同上）。"""
    first = not seg or (seg["k"] == 1 and seg["i0"] == 0)
    gap = [b[0] - a[0] for a, b in zip(samples, samples[1:])]
    stale = (len(samples) >= 2 or not first) and bool(samples) and t - samples[-1][0] > max(600, 3 * (statistics.median(gap) if gap else 0))
    recent = None if stale else _recent_rate(samples, t)
    a = next((x for x in samples if x[1] > 0), None) if first else [seg["t0"], seg["i0"]]   # 平均速度的起点
    d = samples[-1][0] - a[0] if pr and a and samples and pr[0] > a[1] and samples[-1][0] > a[0] else None   # 平均速度的跨度（秒）
    # 第一段只有一个步数 > 0 的采样。采样修剪空了（日志 PROG_KEEP 以上没更新、进度还在）不算：那不是进度刚开始，交给估时等后备
    single = first and bool(pr) and pr[0] > 0 and d is None and bool(samples)
    over = (overrun_left(el), f"剩余按已用的 {OVER_FRAC:.0%}（进度刚开始）", None)   # 它又没有估时或已超估时
    out = None
    # 剩余步数是最后一个采样时的：按速度外推的从那时起算，换成从现在起的剩余（#140：不随轮次往后漂）；其间挂起的不算在跑。
    # 外推的结束已过、任务还在跑（最后一次进度之后变慢了）时不写 0（同 #138：预计结束总是“现在”，后面的任务每轮往后滑），
    # 剩下的步数按这个速度从现在起算
    since = max(0.0, t - samples[-1][0] - paused) if samples else 0.0
    left = lambda r: r - since if r > since else r   # noqa: E731
    if pr and recent:
        out = (left((pr[1] - pr[0]) / recent), "近期速度", recent * 60)
    elif pr and not stale:
        if d:
            out = (left(d * (pr[1] - pr[0]) / (pr[0] - a[1])), "进度", (pr[0] - a[1]) / d * 60)
        elif single:
            out = (floor * 60 - el, "估时（进度刚开始）", None) if floor and floor * 60 > el else over
    if out and is_multi and floor and floor * 60 - el > out[0]:
        out = (floor * 60 - el, "估时（多段任务，进度只算当前这段）", out[2])
    if out is None and pr and (stale or is_multi) and not hold:
        if floor:
            # 超了估时：剩余按 overrun_left，不写 0（否则预计结束总是“现在”，后面的任务每轮往后滑，#138）
            out = (floor * 60 - el, "估时（这段不打进度）" if stale else "估时（刚换段）", None) if floor * 60 >= el else (overrun_left(el), "已超估时", None)
        elif d:
            out = (d * (pr[1] - pr[0]) / (pr[0] - a[1]), "进度（停了一阵）", None)
        elif single:
            out = over
    return out


def _progress_samples(prog: dict, segs: dict, j: dict, t: float, sus: float = 0.0) -> tuple[list, dict | None]:
    """记下运行中任务这一次的进度（时刻取日志最后修改时间），返回 (这一段的全部采样 [[t, i, n], ...], 这一段的起点)。

    一个任务可以分几段各打各的 PROGRESS（如先训练一组、核对，再训练另一组）。进度回退或总步数变了就算换了一段：
    采样清空，段起点记为新段第一次看到的 (时刻, 步数)，第几段记在 k。这一次运行里实际出现过有效步进（k > 0）才记 seen（noprogress 告警看它，
    仅打 0/1 假壳或一直卡在 0/N 不置位，#534）；同时在 last 记下本轮真实解析到的最新进度 [i, n]（含 0/N 供界面展示，不随 PROG_KEEP 采样修剪丢失，随 seg 按 run 重建自动清零）。
    sus 是这一次运行到此刻累计挂起的秒数（_suspend_track）：记下新采样时的那份 sus0，_segment_eta 据此扣掉最后一个采样之后挂起的时长。"""
    key = f"{j['lane']}/{j['id']}"
    ss = prog.setdefault(key, [])
    seg = segs.get(key)
    start_ts = j.get("start_ts")
    if not seg or start_ts is None or seg.get("run") != start_ts:
        if seg or start_ts is None:                               # 新的一次运行（如失败后重跑）或缺失 start_ts：第一段从任务开始算
            ss.clear()
        # 第一次见到这个任务：已有采样（升级前留下的）就从最早那个采样算起，它一定在当前这段里
        seg = segs[key] = ({"run": start_ts, "t0": ss[0][0], "i0": ss[0][1], "k": 1} if ss else
                           {"run": start_ts, "t0": t if start_ts is None else start_ts, "i0": 0, "k": 1})
    if ss and "last" not in seg:
        seg["last"] = [int(ss[-1][1]), int(ss[-1][2])]
    pr = j.get("progress")
    last = seg.get("last")
    if (pr and pr[0] > 0) or any(x[1] > 0 for x in ss) or (last and last[0] > 0):
        seg["seen"] = True
    elif seg.get("seen") and seg.get("k", 1) <= 1 and seg.get("i0", 0) <= 0 and (last is not None or pr is not None):
        # 迁移升级前仅见过 0/1 或 0/N 就置 seen=True 的旧 state.json 记录（#534）：第一段步数单调不减，
        # 未换段（k<=1 且 i0<=0）且当前/历史进度全为 0 说明从未出现有效步进，自动清除旧假真；
        # 已换段（k>1）或无 last/ss 且本轮无进度行（升级前超 PROG_KEEP 的老状态）保留不变，不误伤真进度任务。
        seg.pop("seen", None)
    if pr:
        pr_pair = [int(pr[0]), int(pr[1])]
        ts = j.get("log_mtime") or t
        prev = ss[-1][1:3] if ss else seg.get("last")
        if prev and (prev[1] != pr_pair[1] or pr_pair[0] < prev[0]):  # 总步数变了或进度回退：换了一段，重新采
            ss.clear()
            seg.update(t0=ts, i0=pr_pair[0], k=seg["k"] + 1)
            seg.pop("last", None)
        if ss:
            if ss[-1][1] != pr_pair[0] and ts > ss[-1][0]:
                ss.append([ts, pr_pair[0], pr_pair[1]])
                seg["sus0"] = sus
        elif seg.get("last") != pr_pair:                          # 采样修剪空后若仍是同一旧进度（如仅 \r 刷新 mtime），不伪造新采样
            ss.append([ts, pr_pair[0], pr_pair[1]])
            seg["sus0"] = sus
        seg["last"] = pr_pair
    ss[:] = [x for x in ss if t - x[0] <= PROG_KEEP][-300:]
    return ss, seg


def _suspend_track(susp: dict, key: str, j: dict, t: float, *, paused: bool | None = None, prep: bool = False) -> dict:
    """累计运行中任务被挂起或处于临时主机非 running 准备阶段的时长。刚发现挂起时，从日志最后更新算起（挂起后日志不再写，最多多算一个日志间隔）；
    刚发现处于准备阶段且尚未有进度时，从 start_ts 起算的准备时长一并扣除，防止进入 running 后把准备期混入已用时长与速度推演（#576）；
    之后相邻两次采集都看到挂起/准备，就把这段间隔记上。同时记下最近一次看到的 log_mtime 与当时累计挂起秒数（log_t / log_s），
    供 _job_times 扣除日志最后更新之后的挂起区间（#339）；记上的一段跨过日志最后更新时，之前那部分同步记进 log_s，
    静默时长只扣日志之后的部分（如首次采到即在准备阶段、准备期里还写过日志，#576 审查）。"""
    sr = susp.get(key)
    created = not sr or sr.get("start") != j["start_ts"]
    if created:                                              # 新的一次运行（如失败后重跑）：重新计
        sr = susp[key] = {"start": j["start_ts"], "s": 0.0, "last": None, "t": t}
    mt = j.get("log_mtime")
    if mt and sr.get("log_t") != mt:                        # 必须在累加本轮挂起前记 log_s，使首次发现挂起的那段也算在 log_mtime 之后
        sr["log_t"] = mt
        sr["log_s"] = sr["s"]
    is_paused = bool(j.get("suspended")) if paused is None else bool(paused)
    def add(t_from: float) -> None:
        # 记上 t_from → t 这段；其中落在日志最后更新之前的部分同步记进 log_s，静默只扣日志之后的那部分（#576 审查）
        span = t - t_from
        if mt and sr.get("log_t") == mt:
            sr["log_s"] = sr.get("log_s", 0.0) + min(span, max(0.0, mt - t_from))
        sr["s"] += span

    if is_paused:
        if sr["last"] is not None:
            add(sr["last"])
        elif prep:
            # 仅在本次运行首次采集即处于准备阶段（created=True）才从 start_ts 起扣；带 0/N 这类还没步进的进度也算没开跑（#576 审查）；
            # 运行中途动态切到非 running 阶段时绝不回扣历史已跑时长，仅从本轮起记录准备起点（#576）
            pr0 = j.get("progress")
            if created and j.get("start_ts") and t > j["start_ts"] and not (pr0 and pr0[0] > 0):
                add(j["start_ts"])
        elif mt and j["start_ts"] < mt < t:
            sr["s"] += t - mt
        sr["last"] = t
    else:
        sr["last"] = None
    sr["t"] = t
    return sr


def _speeds(ss: list) -> list:
    """相邻两次采样之间的速度（步 / 分钟），供页面画速度曲线。"""
    return [[b[0], round((b[1] - a[1]) / (b[0] - a[0]) * 60, 3)] for a, b in zip(ss, ss[1:]) if b[0] - a[0] > 20]


def _recent_rate(ss: list, t: float) -> float | None:
    """最近 RECENT 秒内的平均速度（步 / 秒）；跨度不足 5 分钟或没有前进时返回 None。"""
    rs = [x for x in ss if t - x[0] <= RECENT]
    if len(rs) >= 2 and rs[-1][0] - rs[0][0] >= 300 and rs[-1][1] > rs[0][1]:
        return (rs[-1][1] - rs[0][1]) / (rs[-1][0] - rs[0][0])
    return None


_JS_SLOT = re.compile(r"/\*__JS:([A-Za-z0-9_./-]+\.js)__\*/")
_STYLE_RE = re.compile(r"<style>([\s\S]*?)</style>")
_SCRIPT_RE = re.compile(r"<script>([\s\S]*?)</script>")
_ASSET_PREFIX_SLOT = "__LABMON_ASSET_PREFIX__"
_ASSET_LOCK = threading.Lock()
_ASSET_CACHE: tuple[tuple, dict[str, tuple[bytes, bytes, str]], dict[str, str], str] | None = None
_INLINE_CACHE: dict[str, tuple[tuple, str]] = {}


_PY_SLOT = re.compile(r"/\*__PY:([a-z_]+)__\*/null")


def _py_consts() -> dict[str, str]:
    """页面脚本里 /*__PY:<名>__*/null 换成的 Python 常量（JSON）：后端唯一定义的取值表，页面不另写一份（#657、#690 U4、#812、#859）。"""
    from .caps import feature_meta
    from .push import all_cats_meta
    from .records import REPORT_PENDING_LABEL, REPORT_TRIAGE
    from .worker.pure import wait_states_meta
    return {
        "report_triage": json.dumps({"statuses": [list(x) for x in REPORT_TRIAGE], "pending": REPORT_PENDING_LABEL}, ensure_ascii=False),
        "feature_meta": json.dumps(feature_meta(), ensure_ascii=False),
        "push_cats": json.dumps(all_cats_meta(), ensure_ascii=False),
        "wait_states": json.dumps(wait_states_meta(), ensure_ascii=False),
    }


def _read_pkg_js(rel: str) -> str:
    p = (HERE / rel).resolve()
    if not p.is_relative_to(HERE) or not p.is_file():
        raise FileNotFoundError(f"找不到内联脚本：{rel}")
    consts = _py_consts()
    return _PY_SLOT.sub(lambda m: consts[m.group(1)], p.read_text(encoding="utf-8"))


def _inline_js(html: str) -> str:
    """把模板里的 /*__JS:<相对路径>__*/ 替换成包内对应脚本原文（单文件渲染，file:// 打开也可用）。"""
    return _JS_SLOT.sub(lambda m: _read_pkg_js(m.group(1)), html)


def _asset_sources() -> list[Path]:
    return [HERE / "overview.html", HERE / "page.html", HERE / "login.html", HERE / "common.js", *sorted((HERE / "overview_js").glob("*.js"))]


def _data_init_scripts(head_js: str) -> str:
    """HTTP 拆分模式将内联 DATA 放进 application/json 脚本标签，初始化脚本用 JSON.parse 读取，跳过 JS 字面量 AST 解析（#519）。"""
    init_js = head_js.replace("/*__DATA__*/null", 'JSON.parse(document.getElementById("labmon-data").textContent)', 1)
    return (
        '<script id="labmon-data" type="application/json">/*__DATA__*/null</script>\n'
        f"<script>\n{init_js}\n</script>"
    )


def _compute_ui_version(sources: list[Path] | None = None) -> str:
    """按全部前端静态资源与页面模板内容计算 12 位短哈希（#559）：仅前端变更时改变，纯后端部署不变。"""
    h = hashlib.sha256()
    for p in sources if sources is not None else _asset_sources():
        try:
            rel = p.relative_to(HERE).as_posix()
        except ValueError:
            rel = p.name
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(p.read_bytes())
        h.update(b"\0")
    h.update(json.dumps(_py_consts(), sort_keys=True).encode("utf-8"))     # 注入页面的后端常量变了也算前端变了
    return h.hexdigest()[:12]


def _build_static_assets() -> tuple[dict[str, tuple[bytes, bytes, str]], dict[str, str], str]:
    """把 overview.html / page.html / login.html 的静态 CSS 与 JS 拆成带内容哈希的内存白名单资源（#460、#519、#559）。
    返回 (assets, shells, ui_ver)：
    - assets：{文件名: (原始字节, gzip 预压缩字节, Content-Type)}，供 serve.py 的 /assets/<name> 查表服务；
    - shells：{模板名: 带 __LABMON_ASSET_PREFIX__ 占位与 ui_version meta 的轻量 HTML 壳}，CSS 与 defer JS 置入 <head> 首包即并发拉取，不触碰数据内容；
    - ui_ver：覆盖全部前端静态资源与模板内容的 12 位短哈希。"""
    assets: dict[str, tuple[bytes, bytes, str]] = {}
    ui_ver = _compute_ui_version()

    def put(stem: str, ext: str, text: str, ctype: str) -> str:
        raw = text.encode("utf-8")
        h = hashlib.sha256(raw).hexdigest()[:12]
        name = f"{stem}.{h}.{ext}"
        if name not in assets:
            gz = gzip.compress(raw, compresslevel=6)
            assets[name] = (raw, gz, ctype)
        return name

    def make_shell(raw_html: str, css_name: str, js_name: str, head_js: str) -> str:
        head_tags = (
            f'<meta name="labmon-ui-version" content="{ui_ver}">\n'
            f'<link rel="stylesheet" href="{_ASSET_PREFIX_SLOT}{css_name}">\n'
            f'<script src="{_ASSET_PREFIX_SLOT}{common_name}" defer></script>\n'
            f'<script src="{_ASSET_PREFIX_SLOT}{js_name}" defer></script>'
        )
        shell = _STYLE_RE.sub(lambda _: head_tags, raw_html, count=1)
        return _SCRIPT_RE.sub(lambda _: _data_init_scripts(head_js), shell, count=1)

    common_name = put("common", "js", _read_pkg_js("common.js"), "application/javascript; charset=utf-8")
    shells: dict[str, str] = {}

    # 1. overview.html：拆 <style> + common.js + overview_js/*.js
    ov_raw = (HERE / "overview.html").read_text(encoding="utf-8")
    sm = _STYLE_RE.search(ov_raw)
    jm = _SCRIPT_RE.search(ov_raw)
    if sm and jm:
        ov_css = put("overview", "css", sm.group(1), "text/css; charset=utf-8")
        slots = _JS_SLOT.findall(jm.group(1))
        ov_parts = [_read_pkg_js(rel) for rel in slots if rel != "common.js"]
        ov_js = put("overview", "js", "\n".join(ov_parts), "application/javascript; charset=utf-8")
        head_js = _JS_SLOT.sub("", jm.group(1)).strip()
        shells["overview.html"] = make_shell(ov_raw, ov_css, ov_js, head_js)

    # 2. page.html：拆 <style> + common.js + 模板内联脚本主体
    pg_raw = (HERE / "page.html").read_text(encoding="utf-8")
    sm = _STYLE_RE.search(pg_raw)
    jm = _SCRIPT_RE.search(pg_raw)
    if sm and jm and "/*__JS:common.js__*/" in jm.group(1):
        pg_css = put("page", "css", sm.group(1), "text/css; charset=utf-8")
        before, after = jm.group(1).split("/*__JS:common.js__*/", 1)
        pg_js = put("page", "js", after.lstrip("\n"), "application/javascript; charset=utf-8")
        shells["page.html"] = make_shell(pg_raw, pg_css, pg_js, before.strip())

    # 注：login.html 保持单文件内联（/assets/* 需要登录态，/login 为未登录入口且保持 no-store，#199、#519），经 _inline_template 走内存模板缓存

    return assets, shells, ui_ver


def asset_sig() -> tuple:
    """前端静态资源与模板源文件的签名（唯一实现），用于静态资源与首屏 HTML 缓存失效（#524）。"""
    return tuple(file_sig(p) for p in _asset_sources())


def _asset_bundle() -> tuple[dict[str, tuple[bytes, bytes, str]], dict[str, str], str]:
    global _ASSET_CACHE
    with _ASSET_LOCK:
        sig = asset_sig()
        if _ASSET_CACHE is None or _ASSET_CACHE[0] != sig:
            assets, shells, ui_ver = _build_static_assets()
            _ASSET_CACHE = (sig, assets, shells, ui_ver)
        return _ASSET_CACHE[1], _ASSET_CACHE[2], _ASSET_CACHE[3]


def static_assets() -> dict[str, tuple[bytes, bytes, str]]:
    """返回 HTTP 静态资源内存白名单 {name: (raw, gz, content_type)}；按源文件 file_sig 自动缓存与刷新（#460、#519）。"""
    return _asset_bundle()[0]


def ui_version() -> str:
    """返回覆盖全部静态资源与页面模板内容的 12 位前端版本指纹（唯一实现，#559）。"""
    return _asset_bundle()[2]


def _inline_template(tpl: str) -> str:
    """按源文件签名缓存离线单文件内联模板，避免 write_page 每次重复读盘 12 个前端源文件（#519）。"""
    with _ASSET_LOCK:
        sig = asset_sig()
        cached = _INLINE_CACHE.get(tpl)
        if cached is not None and cached[0] == sig:
            return cached[1]
        rendered = _inline_js((HERE / tpl).read_text(encoding="utf-8"))
        _INLINE_CACHE[tpl] = (sig, rendered)
        return rendered


def _page_shell(tpl: str, asset_prefix: str | None) -> str:
    if asset_prefix is not None and tpl in ("overview.html", "page.html"):
        _, shells, _ = _asset_bundle()
        shell = shells.get(tpl)
        if shell is not None:
            return shell.replace(_ASSET_PREFIX_SLOT, asset_prefix)
    return _inline_template(tpl)


def fill_raw(html: str, slot: str, raw_json: str) -> str:
    """把页面里的 /*__<slot>__*/null 换成已序列化的 JSON 字符串（第一处，仅做 < -> \\u003c 安全转义，#524）。"""
    return html.replace(f"/*__{slot}__*/null", raw_json.replace("<", "\\u003c"), 1)


def fill(html: str, slot: str, data, *, compact: bool = False) -> str:
    """把页面里的 /*__<slot>__*/null 换成数据（第一处）：数据里的 < 一律写成 \\u003c，任务名、日志里的 </script>、<!-- 都不能让浏览器提前结束脚本。
    DATA 在渲染时填（render_page，HTTP 拆分模式传 compact=True 省去冗余空格）；ME（看板账号，#160）由看板服务发页面时按请求填（serve.Handler._page）。"""
    dump = json.dumps(data, ensure_ascii=False, separators=(",", ":")) if compact else json.dumps(data, ensure_ascii=False)
    return fill_raw(html, slot, dump)


def render_page_raw(tpl: str, raw_json: str, title: str | None = None, asset_prefix: str | None = None) -> str:
    """用已序列化的 JSON 字符串填充页面模板（跳过 json.dumps），供 HTTP 首屏 HTML 缓存复用响应字节（#524）。"""
    html = fill_raw(_page_shell(tpl, asset_prefix), "DATA", raw_json)
    if title:
        html = html.replace("<title>labmon</title>", f"<title>{_esc(title)}</title>", 1)
    return html


def _normalize_waiting_rows(rows: list) -> list:
    """离线导出/渲染 overview.html 时对未规范化的旧快照等待行按唯一实现补齐 state 与 gpu_n（不原地修改入参，#859）。"""
    if not any(isinstance(w, dict) and (w.get("state") not in WAIT_STATE_MAP or w.get("gpu_n") is None) for w in rows):
        return rows
    out = []
    for w in rows:
        if not isinstance(w, dict):
            out.append(w)
            continue
        nw = dict(w)
        if nw.get("state") not in WAIT_STATE_MAP:
            nw["state"] = wait_state(nw)
        if nw.get("gpu_n") is None:
            gn = waiting_gpu_n(nw)
            if gn is not None:
                nw["gpu_n"] = gn
        out.append(nw)
    return out


def _normalize_overview_waiting(data: dict) -> dict:
    """确保渲染给 overview.html 的数据（含离线旧快照导出）里所有 waiting / pool.queue.items 均已经唯一实现规范化。"""
    if not isinstance(data, dict):
        return data
    changed = False
    out = data
    hosts = data.get("hosts")
    if isinstance(hosts, list):
        nhosts = None
        for i, h in enumerate(hosts):
            st = h.get("status") if isinstance(h, dict) else None
            ws = st.get("waiting") if isinstance(st, dict) else None
            if isinstance(ws, list):
                nws = _normalize_waiting_rows(ws)
                if nws is not ws:
                    if nhosts is None:
                        nhosts = list(hosts)
                    nhosts[i] = {**h, "status": {**st, "waiting": nws}}
        if nhosts is not None:
            out = {**out, "hosts": nhosts}
            changed = True
    pool_d = data.get("pool")
    if isinstance(pool_d, dict) and isinstance(pool_d.get("pools"), list):
        npools = None
        for i, p in enumerate(pool_d["pools"]):
            q = p.get("queue") if isinstance(p, dict) else None
            items = q.get("items") if isinstance(q, dict) else None
            if isinstance(items, list):
                nitems = _normalize_waiting_rows(items)
                if nitems is not items:
                    if npools is None:
                        npools = list(pool_d["pools"])
                    npools[i] = {**p, "queue": {**q, "items": nitems}}
        if npools is not None:
            out = {**(out if changed else data), "pool": {**pool_d, "pools": npools}}
    return out


def render_page(tpl: str, data: dict, title: str | None = None, asset_prefix: str | None = None) -> str:
    """把模板（page.html / overview.html / login.html）渲染成静态页：
    - asset_prefix 为 None（默认，file:// 离线导出与预览）：单文件内联所有脚本与样式；
    - asset_prefix 非空（HTTP 服务模式，如 'assets/' 或 '../../assets/'，#460、#519）：拆出带内容哈希的静态 JS/CSS，仅内联紧凑 JSON DATA 与 ME。"""
    if tpl == "overview.html" and isinstance(data, dict):
        data = _normalize_overview_waiting(data)
    dump = json.dumps(data, ensure_ascii=False, separators=(",", ":")) if asset_prefix is not None else json.dumps(data, ensure_ascii=False)
    return render_page_raw(tpl, dump, title=title, asset_prefix=asset_prefix)


def write_page(tpl: str, data: dict, f: Path, title: str | None = None) -> Path:
    """render_page 渲染、原子写入 f（state.write_atomic）。"""
    write_atomic(f, render_page(tpl, data, title))
    return f


def render(snap: dict, out_dir: Path) -> Path:
    return write_page("page.html", snap, out_dir / "index.html", snap["title"])


def _esc(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def collect(cfg: dict, out_dir: Path | None = None, use_ssh: bool = True, *, write_html: bool = True) -> dict:
    """采一次、写快照与页面。out_dir 缺省是看板上这个项目的输出目录（projects.out_dir，看板服务与 labmon collect 写同一处）。
    write_html：False 时仅原子写 snapshot.json、跳过离线 index.html 渲染（serve.Project.once 按 HTML_WRITE_EVERY_S 节流写入，#526）。
    备用时（服务租约在别的看板服务手里，#163）报 ConfigError：看板线程与 labmon collect 都经这里。"""
    LS.need("采集")
    out_dir = Path(out_dir or PJ.out_dir(cfg["id"])).expanduser()
    out_dir.mkdir(parents=True, exist_ok=True)
    glob_snap = snapshot()                             # 工作台上一轮的全局快照：本项目的登记（车道按它）、借来的主机、同机别的项目
    now = time.time()
    ephs = EP.project_hosts(cfg["id"], now, hide_s=cfg["hide_done_hours"] * 3600)
    # 在线临时 Agent 主机（C4 统一 worker）须在 lanes_cfg 之前进入 cfg["hosts"]，
    # 否则 with_queues 认不出该主机（临时主机不进 hosts.toml）会把 glob_snap["regs"] 里该机登记的真实 gpu_queue 车道滤掉（#786）
    if ephs:
        pre_hs = list(cfg["hosts"])
        pre_seen = {h["id"] for h in pre_hs}
        for rec in ephs:
            if not (EP._is_agent_rec(rec) and rec.get("state") == "online"):
                continue
            hid = rec["host_id"]
            eph_cfg = EP._agent_host_cfg(rec)
            eph_cfg.update({
                "grace_until": rec.get("grace_until"),
                "phase": EP.effective_phase(rec.get("phase"), online=True, grace_until=rec.get("grace_until")),
                "handover_until": rec.get("handover_until"),
                "want_stop": bool(rec.get("want_stop")),
            })
            if hid in pre_seen:
                pre_hs = [({**x, **eph_cfg} if x["id"] == hid else x) for x in pre_hs]
            else:
                pre_hs.append(eph_cfg)
                pre_seen.add(hid)
        cfg = dict(cfg, hosts=pre_hs)
    cfg = lanes_cfg(cfg, glob_snap, out_dir / ".labmon", now)
    if ephs:
        ehs = list(cfg["hosts"])
        eqs = list(cfg["queues"])
        seen_h = {h["id"] for h in ehs}
        for rec in ephs:
            hid = rec["host_id"]
            is_ag_online = EP._is_agent_rec(rec) and rec.get("state") == "online"
            if hid in seen_h:
                if is_ag_online:
                    # lanes_cfg 可能已按 glob_snap["regs"] 补了骨架主机条目：就地补全临时 Agent 配置字段，确保 host_caps 与探针正确
                    eph_cfg = EP._agent_host_cfg(rec)
                    eph_cfg.update({
                        "grace_until": rec.get("grace_until"),
                        "phase": EP.effective_phase(rec.get("phase"), online=True, grace_until=rec.get("grace_until")),
                        "handover_until": rec.get("handover_until"),
                        "want_stop": bool(rec.get("want_stop")),
                    })
                    ehs = [({**x, **eph_cfg} if x["id"] == hid else x) for x in ehs]
                else:
                    # 临时实例已结束但 lanes_cfg 曾从旧快照补了骨架项与旧 queue 队列：
                    # 统一降级为已结束临时主机并替换其旧非 ephemeral 队列，防止误走 SSH 或丢失结束/失联摘要（#739）
                    ehs = [({**x, "label": rec.get("label") or hid, "ephemeral": True, "ssh": None, "returned": None,
                             "transport": None, "mode": None, "worker_home": ""} if x["id"] == hid else x) for x in ehs]
                    eqs = [q for q in eqs if not (q.get("host") == hid and q.get("type") != "ephemeral")]
                    if not any(q.get("id") == f"ephemeral:{hid}" for q in eqs):
                        eqs.append({"id": f"ephemeral:{hid}", "host": hid, "root": f"ephemeral/{hid}", "jobs": EP.EPHEMERAL_QUEUE,
                                    "type": "ephemeral", "discover": False, "reg": True, "reg_live": True,
                                    "hide_done_hours": cfg["hide_done_hours"], "read_via": None, "label": ""})
                continue
            seen_h.add(hid)
            if is_ag_online:
                eph_cfg = EP._agent_host_cfg(rec)
                eph_cfg.update({
                    "grace_until": rec.get("grace_until"),
                    "phase": EP.effective_phase(rec.get("phase"), online=True, grace_until=rec.get("grace_until")),
                    "handover_until": rec.get("handover_until"),
                    "want_stop": bool(rec.get("want_stop")),
                })
                ehs.append(eph_cfg)
            else:
                ehs.append({"id": hid, "label": rec.get("label") or hid, "ephemeral": True, "ssh": None, "returned": None,
                            "mounts": [], "checks": [], "shared": [], "worker_home": ""})
                eqs.append({"id": f"ephemeral:{hid}", "host": hid, "root": f"ephemeral/{hid}", "jobs": EP.EPHEMERAL_QUEUE,
                            "type": "ephemeral", "discover": False, "reg": True, "reg_live": True,
                            "hide_done_hours": cfg["hide_done_hours"], "read_via": None, "label": ""})
        cfg = dict(cfg, hosts=ehs, queues=eqs)
    caps_by_id = {h["id"]: host_caps(h) for h in cfg["hosts"]}
    live = {h["id"]: h for h in cfg["hosts"] if not h["returned"] and not h.get("pool") and caps_by_id[h["id"]].link == "ssh"}     # 算力池、临时主机与 Agent 主机都不走 SSH 探测
    lan, probes = L.gather(live, lambda h: run_probe(cfg, h) if (use_ssh or not h["ssh"]) else (None, "未连接（--no-ssh）"),
                           lambda k: use_ssh and LK.needs_lan(live[k])) if live else ({"ok": True, "since": None}, {})     # 本机不在内网：不连，也不算探针失败
    active_agent_hids: set[str] = set()
    for h in cfg["hosts"]:
        if not h["returned"] and not h.get("pool") and caps_by_id[h["id"]].link == "agent":
            active_agent_hids.add(h["id"])
            probes[h["id"]] = AG.probe_for_project(cfg, h, now)
    AG.unregister_project(str(cfg["id"]), keep_hids=active_agent_hids)
    probes.update({h["id"]: (None, "已归还") for h in cfg["hosts"] if h["returned"]})     # 不再连接
    probes.update({h["id"]: (None, POOL_LABEL) for h in cfg["hosts"] if h.get("pool")})
    probes.update({h["id"]: EP.as_probe(h["id"], now) for h in cfg["hosts"] if caps_by_id[h["id"]].link == "push"})
    snap = build(cfg, probes, out_dir, lan, glob_snap)
    if not lan["ok"]:                                  # 数据是离开内网前的：仅过滤依赖内网旧探针的告警，保留出站 Agent 与推模式临时主机的新鲜告警（#213、#402、#715）
        remote_ids = {hid for hid, c in caps_by_id.items() if c.link in ("agent", "push")}
        ssh_ids = {hid for hid, c in caps_by_id.items() if c.link == "ssh"}
        push_online_hosts = {h["id"] for h in snap["hosts"] if h["id"] in remote_ids and h.get("ok")}
        lane_host = {ln["id"]: ln.get("host") for ln in snap["lanes"]}
        push_online_jobs = {j["id"] for j in snap["jobs"] if lane_host.get(j.get("lane")) in push_online_hosts}

        def _keep_offline(a: dict) -> bool:
            parts = a["key"].split(":")
            kind = parts[0]
            if kind in ("log_silent", "noprogress"):
                return len(parts) > 1 and parts[1] in push_online_jobs
            if kind == "gpu_idle":
                return len(parts) > 1 and parts[1] in push_online_hosts
            if kind == "host_down":
                return not (is_host_link_down(a) and len(parts) > 1 and parts[1] in ssh_ids)
            return True

        snap["alerts"] = [a for a in snap["alerts"] if _keep_offline(a)]
        snap["lan"] = lan
    save_json(out_dir / "snapshot.json", snap)
    if write_html:
        render(snap, out_dir)
    return snap

"""共有型算力池（#212）：多组员共享多台常驻 [[hosts]] 服务器，单一入口（pool / pool:<id>）提交，池内各台按公平份额逐行认领。

核心机制（与 borrow.py 个人借卡解耦）：
- 配置来自 hosts.toml 的 [pools.<id>]（config.pools，热读取免重启），支持多池、同 worker_home 与单机单池互斥强校验，出站 Agent 主机不能入池；
- 池里的清单只登记在共享队列（hosts/<池>/shared，#581、#671），池内成员与同共享盘借来的主机由 worker 逐行认领，去哪台由开跑那一刻的真放行定，
  看板不落机、不搬清单（claim_sources 定谁领、tick 记失联与迁移、出池卡统计）；
- 主机掉线或 worker 失联满 POOL_DOWN_S：它认领着的行冻结（claim_view），queue retry --force 收得回；
- 权限与隐私隔离：管理员可见所有池与明细，普通池成员仅见所属池聚合概况，非池成员不可见池概况。
"""
from __future__ import annotations

import posixpath
import time
from pathlib import Path

from . import caps as CP
from . import config as CF
from . import health as HL
from . import lease as LS
from . import projects as PJ
from . import users as U
from .probe import DEAD_DEPS
from .records import tell
from .state import load_json, save_json, snapshot, state_dir
from .worker.common import CLAIM_CAP, DOMAIN_CAP
from .worker.pure import DOMAIN, POOL, consumes, is_hold, is_pool_id, list_path, norm_path, other_load, other_load_text, path_key, pool_host_id, same_list, wait_state, waiting_gpu_n

POOL_DOWN_S = 10 * 60          # 可能认领共享清单的主机（池内、借来的、领域的自用主机，may_claim）连续掉线或 worker 失联满 10 分钟：它认领着的共享清单行冻结（claim_view）
POOL_QUEUE_ITEMS_MAX = 120     # 单池快照 queue.items 最多保留的排队明细行数（兜底防止万行积压撑爆 HTTP 载荷，超限时附 items_total 与 items_truncated，#859）


def key(root: str, jobs: str, pid: str | None = None) -> str:
    """一条池清单的稳定键：传入池 id 时返回 池id|规整目录|规整清单（隔离不同共享盘域的同名路径），未传时返回 规整目录|规整清单。"""
    base = f"{posixpath.normpath(root or '')}|{posixpath.normpath(jobs or '')}"
    return f"{pid}|{base}" if pid else base


def state_file() -> Path:
    return state_dir() / "pool.json"


def live_hosts() -> set[str]:
    """看板眼里还可能在跑任务的主机：主机清单里没归还的，去掉可能认领共享清单的主机里掉线或 worker 失联满 POOL_DOWN_S 的（tick 记的 down_state）。
    queue retry --force 收回共享清单的认领行只认不在这里面的主机（#581）：那台在线时行可能还在跑，要停先 queue kill。"""
    return claim_view()["live"]


def claim_view() -> dict[str, set[str]]:
    """看板认共享清单认领行所在主机的一份口径（#581）：{live: live_hosts, returned: 主机清单里标了归还的}，一轮里多次判定（frozen_claim）共用。"""
    hosts = CF.all_hosts()
    down = {h for h, st in ((load_json(state_file(), {}) or {}).get("down_state") or {}).items() if isinstance(st, dict) and st.get("down")}
    return {"live": {str(h["id"]) for h in hosts if not h.get("returned")} - down,
            "returned": {str(h["id"]) for h in hosts if h.get("returned")}}


def frozen_claim(hid: str | None, view: dict[str, set[str]] | None = None) -> bool:
    """看板口径下这台认领着的共享清单行是不是冻结（#581）：不在 live_hosts（认领它的主机掉线或 worker 失联满 POOL_DOWN_S、已从主机清单删掉）且没标归还
    （归还的由池内各台代收，不冻结）。项目页的「冻结」与 queue retry --force 的门槛同一口径：页面标冻结的，--force 就收得回；
    探针一轮出错、worker 刚停一会儿、主机刚出池都不算（worker 自己按读到的 peers 判，见 deps.list_state，只用于推演）。"""
    if not hid:
        return False
    v = claim_view() if view is None else view
    return hid not in v["live"] and hid not in v["returned"]


def claim_sources(h: dict, pool_map: dict[str, dict], regs: list[dict] | None = None, *, caps=(), returning: bool = False,
                  scope=None) -> list[dict]:
    """一台主机从哪几处共享清单逐行认领（#581、#671，唯一实现；overview._to_worker 写进它的 sched.json 的 claim，worker 的 shared_sources 读）：
    [{pool: 来源 id（池 id 或域 DOMAIN）, projects: 只领这些项目的行（排好序）或 None 不限}]。
    - 池内成员（config.host_pool，不是独立主机、不是自动接入的组员服务器）：领自己池的共享清单，项目主人已不是池成员的除外（_member_projects）；
    - 直接借来的组内服务器（borrow 不是 swap）：与池同一个 worker_home（config.home_key，共享盘上的清单锁、current 跨主机才认得）、
      worker 报了 CLAIM_CAP（caps：上一轮状态的；旧版 worker 不下发，免得它把借用来源当成整池来领）、还没进入归还阶段（returning：borrow.json 的要还、到了约定时间）时，
      领各池里这几个项目的共享清单：regs（全局快照的登记视图，池伪主机下带 shared 的）里有共享清单、借给了它（borrow.for，不写为全部）、
      项目可用算力范围（projects.compute_scope 的 borrowed_hosts，scope(项目) 缺省现算）允许这台的。没有这样的项目不列这个池。
    - 域（DOMAIN，#671 B4）：不是出站 Agent 主机、报了 DOMAIN_CAP 时，同一 worker_home 的域登记（regs 里 host 为 DOMAIN、home 与它相同的）里有共享清单的项目，
      这台在项目可用算力里的（compute_scope 的 static_hosts：自用主机；借来的按上面同样的条件，在 borrowed_hosts 里、borrow.for 允许、没进归还阶段）就领。
      池内成员与借来的主机都可能同时领域里的项目。
    借用约束（给对方留的、对方回来用、约定前跑不完的不放）照旧由 worker 的真放行守住，这里不另判。"""
    hid = str(h.get("id"))
    if not may_claim(h):
        return []
    scope = scope or (lambda p: PJ.compute_scope(p))
    borrow = PJ._is_direct_borrow(h)
    bfor = (set(h["borrow"].get("for") or ()) or None) if borrow else None
    out = []
    hp = CF.host_pool(hid, pool_map)
    if hp:
        out.append({"pool": hp["id"], "projects": _member_projects(hp, regs)})
    elif borrow and not returning and CLAIM_CAP in (caps or ()):
        out += _borrow_sources(hid, bfor, CF.home_key(h), pool_map, regs, scope)
    if DOMAIN_CAP in (caps or ()) and CP.host_caps(h).link != "agent" and not (borrow and returning):
        ps = sorted(p for p in domain_projects(regs, CF.home_key(h)) if hid in (scope(p).get("static_hosts") or ())
                    or (borrow and (bfor is None or p in bfor) and hid in (scope(p).get("borrowed_hosts") or ())))
        if ps:
            out.append({"pool": DOMAIN, "projects": ps})
    return out


def _ts_or_none(v) -> float | None:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    if isinstance(v, str) and v.strip():
        return CF.parse_time(v.strip())
    return None


def _returned_matches_shared(h: dict, pid: str, project: str | None, pool_map: dict[str, dict],
                             regs: list[dict] | None) -> bool:
    """已归还主机 h 在归还前是否曾有权消费共享来源 pid 下的项目 project（供历史时间线空档归因用，#875）：
    严格要求具备有限归还时间戳，并复用 _proj_member / PJ._scope_actor + CF.host_users 权限边界，
    避免管理员归还的 borrow_for=None 私借机或无权池成员泄露进普通用户项目快照。"""
    hid = str(h.get("id") or "")
    if not hid or not may_claim(h):
        return False
    bw = h.get("borrow") if isinstance(h.get("borrow"), dict) else {}
    if _ts_or_none(h.get("returned")) is None and _ts_or_none(bw.get("returned")) is None:
        return False
    hp = CF.host_pool(hid, pool_map)
    if hp and hp["id"] == pid:
        return not project or _proj_member(project, hp)
    if not PJ._is_direct_borrow(h):
        return False
    actor = PJ._scope_actor(project) if project else None
    if actor is not None and actor.role != "admin" and actor.name.lower() not in CF.host_users(h):
        return False
    bfor = set(bw.get("for") or ()) or None
    if bfor is not None and project and project not in bfor:
        return False
    hk = CF.home_key(h)
    if pid == DOMAIN:
        return any(x.get("host") == DOMAIN and x.get("home") and _dom_key(x["home"]) == hk
                   and (not project or any(q.get("shared") == DOMAIN and q.get("project") == project for q in x.get("queues") or ()))
                   for x in regs or ())
    pcfg = pool_map.get(pid)
    if not pcfg or not pcfg.get("worker_home"):
        return False
    return CF.home_key({"id": pcfg["host_id"], "worker_home": pcfg["worker_home"]}) == hk


def shared_consumer_view(pid: str, project: str | None, wst: dict[str, dict] | None = None, *,
                         regs: list[dict] | None = None, pool_map: dict[str, dict] | None = None,
                         hosts: list[dict] | None = None, include_returned: bool = True) -> tuple[list[str], dict[str, list[float | None]]]:
    """会消费共享来源 pid（池 id 或 DOMAIN）下项目 project 的主机 id 列表与参与窗口 {hid: [since, returned]}（唯一实现，#875）：
    - 在用主机：直接复用 claim_sources（配置/权限/共享盘资格，含此刻掉线的池成员与尚未认领过任务的同盘借用机）
      与 worker.pure.consumes（工作台快照里在线 worker 实际在消费的来源）；
    - include_returned=True（项目页时间线观测）：同步纳入同池/同盘已归还主机并下发 [borrow.since, returned]，
      避免已归还借用机不在活跃清单或 snap["hosts"] 时导致前端扫描线误把归还前的单机掉线标成「全池掉线」。"""
    if not pid:
        return [], {}
    if pool_map is None:
        try:
            pm = CF.pools()
        except CF.ConfigError:
            pm = {}
    else:
        pm = pool_map
    if hosts is None:
        try:
            hs = CF.all_hosts() if include_returned else CF.active_hosts()
        except CF.ConfigError:
            hs = []
    else:
        hs = hosts
    wst = wst or {}
    out: set[str] = set()
    by_id: dict[str, dict] = {}
    scope_cache: dict[str, dict] = {}

    def _scope(p: str) -> dict:
        if p not in scope_cache:
            scope_cache[p] = PJ.compute_scope(p)
        return scope_cache[p]

    for h in hs:
        hid = str(h.get("id") or "")
        if not hid:
            continue
        by_id[hid] = h
        e = wst.get(hid) or {}
        st = e.get("status") or {}
        if h.get("returned"):
            if include_returned and _returned_matches_shared(h, pid, project, pm, regs):
                out.add(hid)
            continue
        if consumes(st, pid, project):
            out.add(hid)
            continue
        caps = st.get("caps") or ()
        returning = bool((e.get("borrow") or {}).get("returning") or (h.get("borrow") or {}).get("returning"))
        for src in claim_sources(h, pm, regs, caps=caps, returning=returning, scope=_scope):
            if src.get("pool") == pid and (src.get("projects") is None or (project and project in src["projects"])):
                out.add(hid)
                break
    for hid, e in wst.items():
        hid_s = str(hid)
        if hid_s in out or (by_id.get(hid_s) or {}).get("returned"):
            continue
        if consumes((e or {}).get("status") or {}, pid, project):
            out.add(hid_s)
    ordered = sorted(out)
    spans: dict[str, list[float | None]] = {}
    for hid in ordered:
        h = by_id.get(hid) or {}
        e = wst.get(hid) or {}
        bw = (e.get("borrow") if isinstance(e.get("borrow"), dict) else None) or (h.get("borrow") if isinstance(h.get("borrow"), dict) else None) or {}
        since_ts = _ts_or_none(bw.get("since"))
        ret_ts = _ts_or_none(h.get("returned"))
        if ret_ts is None:
            ret_ts = _ts_or_none(bw.get("returned"))
        if since_ts is not None or ret_ts is not None:
            spans[hid] = [since_ts, ret_ts]
    return ordered, spans


def shared_consumers(pid: str, project: str | None, wst: dict[str, dict] | None = None, *,
                     regs: list[dict] | None = None, pool_map: dict[str, dict] | None = None,
                     hosts: list[dict] | None = None, include_returned: bool = False) -> list[str]:
    """共享来源 pid 下项目 project 的消费主机 id 列表（委托 shared_consumer_view 唯一实现，#875）。"""
    return shared_consumer_view(pid, project, wst, regs=regs, pool_map=pool_map,
                                hosts=hosts, include_returned=include_returned)[0]


def may_claim(h: dict) -> bool:
    """这台可能从共享清单认领行吗（claim_sources 的前置条件，tick 的失联跟踪同一口径，#671）：独立主机、组员自动接入的不领，别的（池内、自用、借来）都可能领。"""
    return CP.host_caps(h).claim


def domain_projects(regs: list[dict] | None, hk: tuple) -> set[str]:
    """全局快照的登记视图里，worker_home 共享域 hk（config.home_key）的域登记（hosts/domain/shared，#671 B4）有共享清单的项目。"""
    return {str(q["project"]) for x in regs or [] if x.get("host") == DOMAIN and x.get("home")
            and _dom_key(x["home"]) == hk
            for q in x.get("queues") or [] if q.get("shared") == DOMAIN and q.get("project")}


def domain_hosts(project: str, *, scope: dict | None = None, home: str | None = None) -> list[dict]:
    """项目 project 在域里能用、会领它的域共享清单的在用主机（#671 B4，与 claim_sources 的域那条同一口径）：可用算力里的自用主机（static_hosts）
    与借给它的主机（borrowed_hosts），去掉独立主机、出站 Agent 主机、组员自动接入的。home 给了只留这块盘上的（会领这块盘上域登记的那几台）。"""
    sc = scope or PJ.compute_scope(project)
    ids = set(sc.get("static_hosts") or ()) | set(sc.get("borrowed_hosts") or ())
    hk = _dom_key(home) if home else None
    return [h for h in CF.active_hosts() if str(h["id"]) in ids and CP.host_caps(h).claim
            and (hk is None or CF.home_key(h) == hk)]


def _dom_key(home: str) -> tuple:
    return CF.home_key({"id": DOMAIN, "worker_home": home})


def domain_reg_homes(project: str, snap: dict | None = None, root: str | None = None, jobs: str | None = None) -> dict[tuple, str]:
    """全局快照的登记视图里，项目 project 的域登记（hosts/domain/shared）在哪几块盘上：{home_key: worker_home}。
    给了 jobs 只看这条清单（root 给了按 same_list 比，没给按清单相对路径比）。"""
    snap = snapshot() if snap is None else snap
    nj = norm_path(jobs.strip()) if jobs and not root else None

    def hit(q: dict) -> bool:
        if q.get("project") != project:
            return False
        if root and jobs:
            return same_list(q, root, jobs)
        return nj is None or norm_path(str(q.get("jobs") or "")) == nj
    return {_dom_key(x["home"]): x["home"] for x in (snap or {}).get("regs") or []
            if x.get("host") == DOMAIN and x.get("home") and any(hit(q) for q in x.get("queues") or [])}


def domain_home(project: str, *, new: bool = False, root: str | None = None, jobs: str | None = None,
                snap: dict | None = None, scope: dict | None = None) -> str:
    """项目 project 的域在哪块共享盘（唯一实现，#671 B4）。一个项目的域登记只在一块盘上（总控 2026-12-05 定，#699 方向 A）：
    - 看板上已有它的域登记：就是登记所在的那块盘。看、调已有清单（queue ls/par/retry/rm/move/kill、worker rm、页面撤回与搬走）都走它，不看眼下的可用算力；
      新建（new：queue new、worker add、搬进域）也只落在这块盘上，可用算力里已没有这块盘上的主机时报错，先撤掉或搬走旧的；
    - 还没有：按可用算力（domain_hosts），要都在同一块盘上。
    登记分在几块盘上（只会是快照没跟上时两次新建撞在一起）不猜：报错说清楚；看已有清单时给了 jobs、这条清单只在其中一块盘上的取那块，好把多出来的撤掉或搬走。
    定不了时报 ConfigError（调用方按 409 报）。"""
    snap = snapshot() if snap is None else snap
    have = domain_reg_homes(project, snap)
    fix = f"先撤掉（labmon worker rm {DOMAIN} <目录> <清单> --project {project}）或搬到别的主机，刚撤的等下一轮采集（约 1 分钟）"
    if len(have) > 1:
        one = domain_reg_homes(project, snap, root, jobs) if jobs and not new else {}
        if len(one) == 1:
            return next(iter(one.values()))
        raise CF.ConfigError(f"项目 {project} 的{CF.DOMAIN_LABEL}登记分在几块共享盘上（{'、'.join(sorted(have.values()))}）：一个项目的域只能在一块盘上，"
                             f"{fix}" + (f"；清单 {jobs} 几块盘上都有，动不了" if jobs and not new else ""))
    if have and not new:
        return next(iter(have.values()))
    homes = {CF.home_key(h): h["worker_home"] for h in domain_hosts(project, scope=scope)}
    if have:
        hk, home = next(iter(have.items()))
        if hk in homes:
            return home
        raise CF.ConfigError(f"项目 {project} 的{CF.DOMAIN_LABEL}已登记在 {home}，可用算力里已没有这块盘上的主机"
                             + (f"（眼下在 {'、'.join(sorted(homes.values()))}）" if homes else "")
                             + f"：一个项目的域只能在一块盘上，要在别的盘上新建，{fix}")
    if not homes:
        raise CF.ConfigError(f"项目 {project} 的可用算力里没有共享盘上的主机（自用主机或借给它的主机），用不了域入口 {DOMAIN}：先在项目「管理 → 主机与队列 → 可用算力」勾上主机")
    if len(homes) > 1:
        raise CF.ConfigError(f"项目 {project} 能用的主机分在几个共享盘上（{'、'.join(sorted(homes.values()))}），域入口 {DOMAIN} 定不了是哪一个：直接登记到某一台主机")
    return next(iter(homes.values()))


def _borrow_sources(hid: str, bfor: set | None, hk: tuple, pool_map: dict[str, dict], regs: list[dict] | None, scope) -> list[dict]:
    """直接借来的主机领哪几个池里的哪些项目（claim_sources 的借用那条）。"""
    out = []
    for pid, pcfg in pool_map.items():
        if CF.home_key({"id": pcfg["host_id"], "worker_home": pcfg["worker_home"]}) != hk:
            continue
        cand = {str(q["project"]) for x in regs or [] if x.get("host") == pcfg["host_id"] for q in x.get("queues") or []
                if q.get("shared") == pid and q.get("project")}
        ps = sorted(p for p in cand if (bfor is None or p in bfor) and hid in (scope(p).get("borrowed_hosts") or ()))
        if ps:
            out.append({"pool": pid, "projects": ps})
    return out


POOL_NOT_MEMBER = "项目主人已不是这个算力池的成员，池内各台不再认领；在跑的行照常跑完，要接着跑请换到自己能用的主机"


def _member_projects(pcfg: dict, regs: list[dict] | None) -> list[str] | None:
    """池内成员领这个池的哪些项目（claim_sources 用，#671 PR4a）：池里的共享清单都是成员（_proj_member）的项目时不限（None，新交的不等下一轮）；
    有项目主人已被移出成员的（迁移前就移出、或交了以后才移出），只列成员的项目：worker add 时核过成员，这里把“之后被移出”也挡住，
    与以前整条调度时 pool.tick 不给非成员落机同一口径。"""
    projs = {str(q["project"]) for x in regs or [] if x.get("host") == pcfg["host_id"] for q in x.get("queues") or []
             if q.get("shared") == pcfg["id"] and q.get("project")}
    ok = {p for p in projs if _proj_member(p, pcfg)}
    return None if ok == projs else sorted(ok)


def member_block(pid: str, project: str, pool_map: dict[str, dict] | None = None) -> str | None:
    """项目页共享车道的等待原因（collect 用）：项目主人已不是池 pid 的成员时池内各台不领它，返回 POOL_NOT_MEMBER；是成员或池已不在为 None。"""
    try:
        pcfg = (CF.pools() if pool_map is None else pool_map).get(pid)
    except CF.ConfigError:
        return None
    return POOL_NOT_MEMBER if pcfg and not _proj_member(str(project), pcfg) else None


# ---------- 成员、池主机与权限查询 ----------
def member(who: U.Ident, pid: str | None = None, pool_map: dict[str, dict] | None = None) -> bool:
    """who 是否为共有池成员：pid 给定时核指定池，未给时核是否属于至少一个共有池。管理员对已配置的任意池为真。"""
    pm = CF.pools() if pool_map is None else pool_map
    if pid is not None:
        p = pm.get(pid)
        if not p:
            return False
        if who.role == "admin":
            return True
        low = who.name.lower()
        return "*" in p["members"] or low in p["members"]
    if who.role == "admin":
        return True
    low = who.name.lower()
    return any("*" in p["members"] or low in p["members"] for p in pm.values())


def user_pools(who: U.Ident, pool_map: dict[str, dict] | None = None) -> dict[str, dict]:
    """who 有权使用的所有共有池 {pid: cfg}（管理员为全部，普通用户为自己是成员的池）。"""
    pm = CF.pools() if pool_map is None else pool_map
    if who.role == "admin":
        return dict(pm)
    low = who.name.lower()
    return {pid: p for pid, p in pm.items() if "*" in p["members"] or low in p["members"]}


def user_pool_hosts(who: U.Ident, pool_map: dict[str, dict] | None = None) -> set[str]:
    """who 所属共有池中的所有常驻主机 id 集合（供只读查看与状态/拟合开放）。"""
    return {hid for p in user_pools(who, pool_map).values() for hid in p["hosts"]}


def exclusive_pool(hid: str, pool_map: dict[str, dict] | None = None) -> dict | None:
    """主机 hid 若属于某个 exclusive=True 的共有池，返回该池配置 dict；否则返回 None。"""
    p = CF.host_pool(hid, pool_map)
    return p if p and p.get("exclusive", True) else None


def locate(root: str, jobs: str, snap: dict | None = None, pid: str | None = None) -> str:
    """`labmon worker rm pool[:<id>]` 定位这条清单登记在哪个池入口（池伪主机 id）：池里的清单只登记在池的共享队列（#671 PR4a）。"""
    snap = snapshot() if snap is None else snap
    want_phid = pool_host_id(pid) if pid else None
    for x in (snap or {}).get("regs") or []:
        xh = x.get("host")
        if is_pool_id(xh) and (want_phid is None or xh == want_phid) and any(same_list(q, root, jobs) for q in x.get("queues") or []):
            return xh
    return want_phid or POOL


def reg_home(hid: str, root: str | None = None, jobs: str | None = None, snap: dict | None = None) -> str | None:
    """从快照 regs 里查目标主机/池入口 hid（优先精确匹配 root+jobs）对应的共享域 worker_home；找不到返回 None。
    用于强制删除命名池后，按残留登记的共享域精准代办 worker rm，避免跨共享域误连。"""
    snap = snapshot() if snap is None else snap
    fallback = None
    for x in (snap or {}).get("regs") or []:
        if str(x.get("host") or "") != str(hid):
            continue
        h = x.get("home") or None
        if root and jobs and any(same_list(q, root, jobs) for q in x.get("queues") or []):
            return h
        if fallback is None and h:
            fallback = h
    return fallback


def _has_override(st: dict, kind: str, t: float, *, skip_target: str | tuple[str, ...] | None = None) -> bool:
    skip = (skip_target,) if isinstance(skip_target, str) else tuple(skip_target or ())
    for o in st.get("overrides") or []:
        if o.get("kind") != kind:
            continue
        if skip and o.get("target") in skip:
            continue
        until = o.get("until")
        if until is None or until > t:
            return True
    return False


def _proj_member(pid_proj: str, pcfg: dict) -> bool:
    """项目主人是否仍是该共有池成员：归管理员（owner_of 为 None 或管理员账号）的始终为真；普通用户检查 members。"""
    if "*" in pcfg["members"]:
        return True
    owner = U.owner_of(pid_proj)
    if not owner:
        return True
    acc = U.account(owner)
    if not acc or acc.get("role") == "admin":
        return True
    return owner.lower() in pcfg["members"]


def _pool_entry(pcfg: dict, pool_map: dict[str, dict]) -> str:
    """对外展示的提交入口：全配置仅 1 个池时用默认入口 pool，多池时用 pool:<id>（或 pool）。"""
    return POOL if len(pool_map) <= 1 else pcfg["host_id"]


def tell_saved(pcfg: dict, *, create: bool, old_pool: dict | None = None,
               old_pools: dict[str, dict] | None = None, snap: dict | None = None) -> None:
    """共有池新建/修改成功后，经 records.tell 通知相关未归档项目的实验会话（#249）：
    仅通知项目主人为管理员或属于该池 members 的未归档项目，严格不向非成员项目泄露；
    改池移除原成员时，若其名下未归档项目此刻在原池仍有没跑完的清单，仅发送脱敏提示告知原池已调整。"""
    try:
        pm = CF.pools()
    except CF.ConfigError:
        pm = {pcfg["id"]: pcfg}
    entry = _pool_entry(pcfg, pm)
    action = "新建" if create else "修改"
    hosts_txt = "、".join(pcfg["hosts"])
    if pcfg.get("exclusive", True):
        msg = f"{action}了共有算力池「{pcfg['label']}」（入口 {entry}，主机：{hosts_txt}，独占模式）：后续清单请改投 {entry}"
    else:
        msg = f"{action}了共有算力池「{pcfg['label']}」（入口 {entry}，主机：{hosts_txt}，开放模式）：可经 {entry} 提交，也可直投池内单机"
    active_projs: set[str] = set()
    if not create and old_pool:
        _, active_projs = _scan_pool_activity(pcfg["id"], snap=snap, pool_map=old_pools or {pcfg["id"]: old_pool})
    for proj_id in PJ.project_ids():
        if _proj_member(proj_id, pcfg):
            tell(proj_id, "pool", msg)
        elif not create and old_pool and proj_id in active_projs and _proj_member(proj_id, old_pool):
            old_entry = _pool_entry(old_pool, old_pools or {pcfg["id"]: old_pool})
            tell(proj_id, "pool", f"共有算力池「{old_pool['label']}」（{old_entry}）已调整，当前账号已不在该池成员列表，请检查原池里还没跑完的清单")


def tell_removed(old_pool: dict, *, old_pools: dict[str, dict] | None = None) -> None:
    """共有池删除成功后，经 records.tell 仅通知原池成员或管理员名下未归档项目（#249）。"""
    old_entry = _pool_entry(old_pool, old_pools or {old_pool["id"]: old_pool})
    hosts_txt = "、".join(old_pool["hosts"])
    msg = f"移除了共有算力池「{old_pool['label']}」（原入口 {old_entry}，原主机：{hosts_txt}）：后续请改投其他可用主机或算力池"
    for proj_id in PJ.project_ids():
        if _proj_member(proj_id, old_pool):
            tell(proj_id, "pool", msg)


def _free_gpu_count(st: dict) -> int:
    """一台在线主机此刻空闲的 GPU 卡数（不含占位与保活）。"""
    gs = (st.get("info") or {}).get("gpus") or []
    if not gs:
        return 0
    busy = ({u for j in st.get("running") or [] if not j.get("hold") and not is_hold(j.get("name")) for u in j.get("gpus") or []}
            | {u for j in st.get("external") or [] for u in j.get("gpus") or []}
            | {g.get("uuid") for g in st.get("gpu_procs") or [] if g.get("owner") != "keepalive"})
    return sum(1 for g in gs if g.get("uuid") not in busy)


def _shared_stats(pid: str, pcfg: dict, by_host: dict[str, dict], regs: list[dict]) -> dict:
    """池卡上共享队列的统计（#581）：还没跑完的共享清单几条（lists：池共享目录下没空、没休眠的登记）、
    池内各台此刻认领着几行（claims {主机: 行数}，状态 running 里所在清单在 shared_lists 的）、
    同共享盘借来的主机认领着的（aid {台数 n, 行数 rows}，#671：只给数，池卡对池成员可见，不带借用人与主机名）、
    还没认领的积压共几行（backlog：各台 todo 里这个池的共享清单去掉在跑、冻结与待核验的，按 (项目, 任务) 去重，几台都列也只算一次）。"""
    claims: dict[str, int] = {}
    aid = {"n": 0, "rows": 0}
    left: set[tuple[str, str]] = set()
    run: set[tuple[str, str]] = set()
    frozen: set[tuple[str, str]] = set()
    for hid in sorted(by_host):
        st = (by_host.get(hid) or {}).get("status") or {}
        if not consumes(st, pid):
            continue
        # 与 same_list 同一判法（规整后的清单文件键），先算成集合：最坏规模下逐行逐条比对是 O(在跑 × 清单)，占满 tick 的大头
        mine = {path_key(list_path(x["root"], x["jobs"])) for x in st.get("shared_lists") or [] if x.get("pool") == pid and x.get("root") and x.get("jobs")}
        n = sum(1 for j in st.get("running") or [] if j.get("root") and j.get("queue") and path_key(list_path(j["root"], j["queue"])) in mine)
        if hid not in pcfg["hosts"]:
            if n:
                aid["n"] += 1
                aid["rows"] += n
        elif n:
            claims[hid] = n
        for j in st.get("running") or []:
            run.add((str(j.get("project")), str(j.get("name"))))
        for ln in st.get("todo") or []:
            if ln.get("shared") == pid:     # 冻结的行（所在主机失联）不算积压：它占着认领，等项目方确认后重试；哪台看到它冻结都算
                left |= {(str(ln.get("project")), str(n)) for n in ln.get("jobs") or []}
                frozen |= {(str(ln.get("project")), str(n)) for n in list(ln.get("frozen") or ()) + list(ln.get("verify") or ())}   # 待核验的同样不算（重试前不会跑）
    lists = sum(1 for x in regs or [] if x.get("host") == pcfg["host_id"] for q in x.get("queues") or []
                if q.get("shared") and not q.get("empty") and not q.get("sleeping"))
    out = {"lists": lists, "claims": claims, "backlog": len(left - run - frozen), **({"aid": aid} if aid["n"] else {})}
    items, total_n = _pool_queue_items(pid, pcfg, by_host, regs)
    out["items"] = items
    if total_n > len(items):
        out["items_total"] = total_n
        out["items_truncated"] = True
    return out


_WAIT_BLOCKED_STATES = frozenset(("dep_fail", "miss", "lease", "nofit", "dep", "paused"))
_WAIT_BLOCKED_PRIO = {"dep_fail": 0, "miss": 1, "lease": 2, "nofit": 3, "dep": 4, "paused": 5}


def _list_pk(root: str | None, queue: str | None) -> str:
    return path_key(list_path(root, queue)) if root and queue else ""


def _num_or_none(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _pool_queue_items(pid: str, pcfg: dict, by_host: dict[str, dict], regs: list[dict]) -> tuple[list[dict], int]:
    """汇总共有算力池 pid 的池级去重排队列表（唯一实现，#859）：
    - 合并两类来源：
      1) 池共享清单待认领任务（同一 (project, 规范清单路径, name) 全池去重只保留 1 行；优先取积压推演机 fc 的排位、
         预计落机主机 est_host 与预计开跑 start，并合入尚未进 waiting 但已在 todo/plan 中的待认领积压行，排除 running/frozen/verify）；
      2) 直投池内单台成员机的等待任务（标明绑定主机 host）；
    - 按「已排位（屏障优先 → pos.n）→ 有推演时刻的积压 → 其余积压/等待 → 被阻塞/异常/暂停项」稳定排序，
      为正常排队项编池级顺位 pool_rank，并在超 POOL_QUEUE_ITEMS_MAX 时截留返回 (items, total_n)。"""
    pool_hosts = [str(h) for h in pcfg.get("hosts") or []]
    known_links: set[str] = set()
    for e in by_host.values():
        st = (e or {}).get("status")
        if not isinstance(st, dict):
            continue
        for k in ("running", "waiting"):
            for j in st.get(k) or []:
                if isinstance(j, dict) and j.get("link"):
                    known_links.add(str(j["link"]))
    try:
        known_links |= set(PJ.project_ids())
    except Exception:  # noqa: BLE001 — 单测或未初始化项目库时优雅回退
        pass

    # 1. 识别本池活跃消费者、积压推演机 fc、共享清单路径集、正在跑/冻结/待核验集合
    shared_pks: set[str] = set()
    other_shared_pks: set[str] = set()
    for x in regs or []:
        is_this_pool = x.get("host") == pcfg["host_id"]
        for q in x.get("queues") or []:
            if isinstance(q, dict) and q.get("shared") and q.get("root") and q.get("jobs"):
                pk = _list_pk(q["root"], q["jobs"])
                if not pk:
                    continue
                if is_this_pool or q.get("shared") == pid:
                    shared_pks.add(pk)
                else:
                    other_shared_pks.add(pk)

    consumers: list[tuple[str, dict]] = []
    fc_hosts: set[str] = set()
    run_pn_all: set[tuple[str, str]] = set()
    run_pn_nopk: set[tuple[str, str]] = set()
    run_pkn: set[tuple[str, str, str]] = set()
    skip_pn_all: set[tuple[str, str]] = set()
    skip_pn_nopk: set[tuple[str, str]] = set()
    skip_pkn: set[tuple[str, str, str]] = set()
    todo_held_seen: dict[tuple[str, str], list[str | None]] = {}
    pool_host_set = set(pool_hosts)
    for hid in sorted(by_host):
        e = by_host.get(hid) or {}
        st = e.get("status")
        if not isinstance(st, dict):
            continue
        if hid in pool_host_set:
            for sl in st.get("shared_lists") or []:
                if isinstance(sl, dict) and sl.get("pool") and sl.get("pool") != pid:
                    pk = _list_pk(sl.get("root"), sl.get("jobs"))
                    if pk:
                        other_shared_pks.add(pk)
            for ln in st.get("todo") or []:
                if isinstance(ln, dict) and ln.get("shared") and ln.get("shared") != pid:
                    pk = _list_pk(ln.get("root"), ln.get("queue"))
                    if pk:
                        other_shared_pks.add(pk)
        if e.get("error") or not e.get("worker_up"):
            continue
        if not consumes(st, pid):
            continue
        consumers.append((hid, st))
        for sl in st.get("shared_lists") or []:
            if isinstance(sl, dict) and sl.get("pool") == pid:
                pk = _list_pk(sl.get("root"), sl.get("jobs"))
                if pk:
                    shared_pks.add(pk)
                if sl.get("fc"):
                    fc_hosts.add(hid)
        for j in st.get("running") or []:
            if not isinstance(j, dict) or not j.get("name"):
                continue
            p, n = str(j.get("project") or ""), str(j["name"])
            run_pn_all.add((p, n))
            pk = _list_pk(j.get("root"), j.get("queue"))
            if pk:
                run_pkn.add((p, pk, n))
            else:
                run_pn_nopk.add((p, n))
        for ln in st.get("todo") or []:
            if not isinstance(ln, dict) or ln.get("shared") != pid:
                continue
            p = str(ln.get("project") or "")
            pk = _list_pk(ln.get("root"), ln.get("queue"))
            if pk:
                shared_pks.add(pk)
            h_raw = ln.get("held")
            todo_held_seen.setdefault((p, pk), []).append(str(h_raw) if h_raw else None)
            for n in list(ln.get("frozen") or ()) + list(ln.get("verify") or ()):
                sn = str(n)
                skip_pn_all.add((p, sn))
                if pk:
                    skip_pkn.add((p, pk, sn))
                else:
                    skip_pn_nopk.add((p, sn))

    def _pool_lane_held(p: str, pk: str, fallback: str | None = None) -> str | None:
        """汇总多消费者对同一共享清单的 held 状态：仅清单级 paused（共享状态目录哨兵文件）单点即全池生效；
        单机/局部指令（pause / drain / deadline）仅当所有活跃消费者均被挡住时才算全池暂停。"""
        vals = todo_held_seen.get((p, pk))
        if not vals:
            return str(fallback) if fallback else None
        if "paused" in vals:
            return "paused"
        if all(vals):
            for pref in ("pause", "drain", "deadline"):
                if pref in vals:
                    return pref
            return vals[0]
        return None

    def _held_why(held_v: str) -> str:
        if held_v == "paused":
            return "清单已暂停（状态目录有 paused），恢复后继续认领"
        if held_v == "pause":
            return "项目已暂停，恢复后继续认领"
        if held_v == "deadline":
            return "临近截止时间，暂不放行新任务"
        return "池内节点均已暂停放行，恢复后继续认领"

    def _is_skipped(p: str, pk: str, n: str) -> bool:
        if pk:
            return (p, pk, n) in run_pkn or (p, pk, n) in skip_pkn or (p, n) in run_pn_nopk or (p, n) in skip_pn_nopk
        return (p, n) in run_pn_all or (p, n) in skip_pn_all

    # 2. 收集积压推演 plan 信息（优先积压推演机 fc，其次其余消费者）
    plan_shared: dict[tuple[str, str, str], dict] = {}
    lane_stuck: dict[tuple[str, str], str] = {}
    ordered_consumers = sorted(consumers, key=lambda x: (0 if x[0] in fc_hosts else 1, x[0]))
    plan_seq = 0
    for hid, st in ordered_consumers:
        for ln in (st.get("plan") or {}).get("lanes") or []:
            if not isinstance(ln, dict) or ln.get("shared") != pid:
                continue
            p = str(ln.get("project") or "")
            pk = _list_pk(ln.get("root"), ln.get("queue"))
            if ln.get("stuck") and (p, pk) not in lane_stuck:
                lane_stuck[(p, pk)] = str(ln["stuck"])
            for j in ln.get("jobs") or []:
                if not isinstance(j, dict) or j.get("run") or not j.get("name"):
                    continue
                n = str(j["name"])
                dk = (p, pk, n)
                if dk in plan_shared:
                    continue
                plan_seq += 1
                plan_shared[dk] = {
                    "t0": _num_or_none(j.get("t0")),
                    "est_host": str(j["host"]) if j.get("host") else None,
                    "gpu_n": waiting_gpu_n(j),
                    "excl": j.get("excl"),
                    "wait": j.get("wait") if isinstance(j.get("wait"), list) and j.get("wait") else None,
                    "root": ln.get("root"),
                    "queue": ln.get("queue"),
                    "order": plan_seq,
                }

    # 3. 扫描池内成员主机与池外共享消费者（aid 借来代领机）的 waiting：
    #    - 正式成员机：在线时拆分 A 类（池共享清单，跨机去重）与 B 类（直投单机）；
    #      状态过期/异常（worker_up=False）但仍保留最后已知 status 时，不参与在线共享队列竞争，
    #      但保留其最后已知直投单机等待项并标记 stale=True，避免在总览与池页同时消失；
    #    - 池外共享消费者：仅在线时收集属于本池的 A 类共享等待项进 shared_cands，不收其非共享直投等待项。
    shared_cands: dict[tuple[str, str, str], list[tuple[str, dict]]] = {}
    direct_items: list[dict] = []
    scan_wait_hosts = list(pool_hosts) + [hid for hid, _ in ordered_consumers if hid not in pool_host_set]
    for hid in scan_wait_hosts:
        e = by_host.get(hid) or {}
        st = e.get("status")
        if not isinstance(st, dict):
            continue
        is_member = hid in pool_host_set
        online_ok = not e.get("error") and bool(e.get("worker_up"))
        if not is_member and not online_ok:
            continue
        for w in st.get("waiting") or []:
            if not isinstance(w, dict) or not w.get("name"):
                continue
            p = str(w.get("project") or "")
            n = str(w["name"])
            pk = _list_pk(w.get("root"), w.get("queue"))
            is_shared = (w.get("shared") == pid) or (bool(pk) and pk in shared_pks)
            if is_shared:
                if not online_ok or _is_skipped(p, pk, n):
                    continue
                shared_cands.setdefault((p, pk, n), []).append((hid, w))
            elif is_member and not w.get("shared") and not (pk and pk in other_shared_pks):
                st_code = wait_state(w)
                item = {
                    "kind": w.get("kind") or "queue",
                    "project": w.get("project"),
                    "name": n,
                    "root": w.get("root"),
                    "queue": w.get("queue"),
                    "link": w.get("link") or (p if p in known_links else None),
                    "host": hid,
                    "est_host": None,
                    "shared": None,
                    "backlog": False,
                    "gpu_n": waiting_gpu_n(w),
                    "excl": w.get("excl"),
                    "est": w.get("est"),
                    "cpus": w.get("cpus"),
                    "io": w.get("io"),
                    "cpu_wait": w.get("cpu_wait"),
                    "miss": bool(w.get("miss")),
                    "held": w.get("held"),
                    "dep": w.get("dep"),
                    "pos": dict(w["pos"]) if isinstance(w.get("pos"), dict) else None,
                    "state": st_code,
                    "why": str(w.get("why") or ""),
                    "since": _num_or_none(w.get("since")),
                    "start": _num_or_none(w.get("start")),
                    **({"stale": True} if not online_ok else {}),
                }
                direct_items.append(item)

    # 4. 合并 A 类池共享清单等待项（每个 dk 严格输出 1 行）
    items: list[dict] = []
    seen_shared: set[tuple[str, str, str]] = set()
    for dk, cands in shared_cands.items():
        p, pk, n = dk
        seen_shared.add(dk)

        def _cand_tier(cw: dict) -> int:
            """多消费者合并优先级分档：仍可参与认领的节点严格优先于单机 drain/paused/miss/dep 阻塞节点。"""
            if cw.get("held") or cw.get("miss"):
                return 3
            dep = cw.get("dep")
            if dep in DEAD_DEPS:
                return 3
            if dep == "wait":
                return 2
            pos = cw.get("pos") if isinstance(cw.get("pos"), dict) else None
            if pos is not None and wait_state(cw) != "nofit":
                return 0
            return 1

        def _cand_key(pair: tuple[str, dict]):
            ch, cw = pair
            pos = cw.get("pos") if isinstance(cw.get("pos"), dict) else None
            st_t = _num_or_none(cw.get("start"))
            return (
                _cand_tier(cw),
                0 if cw.get("code") != "pool_hold_other" else 1,
                0 if pos and pos.get("barrier") else 1,
                0 if ch in pool_host_set else 1,
                0 if ch in fc_hosts else 1,
                pos.get("n", 10**9) if pos else 10**9,
                st_t if st_t is not None else 1e18,
                ch,
            )

        cands.sort(key=_cand_key)
        rep_h, rep = cands[0]
        pinfo = plan_shared.get(dk) or {}
        active_cands = [pair for pair in cands if _cand_tier(pair[1]) <= 1] or cands
        sinces = [v for _, cw in active_cands if (v := _num_or_none(cw.get("since"))) is not None]
        since_v = min(sinces) if sinces else None
        starts = [v for _, cw in active_cands if (v := _num_or_none(cw.get("start"))) is not None]
        start_v = pinfo.get("t0") if pinfo.get("t0") is not None else (min(starts) if starts else None)
        # 单机/局部指令（pause / drain / guest / deadline）不得在池内仍有其他未受阻活跃消费者时误提升为全池暂停
        rep_held = rep.get("held")
        local_only_held = (
            rep_held in ("pause", "drain", "guest", "deadline")
            and (p, pk) in todo_held_seen
            and _pool_lane_held(p, pk) is None
        )
        pos_v = None if local_only_held else (dict(rep["pos"]) if isinstance(rep.get("pos"), dict) else None)
        est_host = pinfo.get("est_host")
        if not est_host and not local_only_held and rep.get("code") != "pool_hold_other":
            if (pos_v and pos_v.get("barrier")) or rep.get("code") in ("xhost_wait", "xgpu_wait"):
                est_host = rep_h
        gpu_n = waiting_gpu_n(rep)
        if gpu_n is None:
            gpu_n = pinfo.get("gpu_n")
        excl = rep.get("excl") or pinfo.get("excl")
        if local_only_held:
            has_wait = bool(pinfo.get("wait"))
            st_code = "dep" if has_wait else "backlog"
            why_txt = "等待前置依赖完成" if has_wait else "共享队列待认领，按公平份额与空卡顺序自动认领"
            item_held = None
            item_dep = "wait" if has_wait else None
            is_bl = True
        else:
            st_code = wait_state(rep)
            why_txt = str(rep.get("why") or "")
            item_held = rep_held
            item_dep = rep.get("dep")
            is_bl = False
        item = {
            "kind": rep.get("kind") or "queue",
            "project": rep.get("project"),
            "name": n,
            "root": rep.get("root") or pinfo.get("root"),
            "queue": rep.get("queue") or pinfo.get("queue"),
            "link": rep.get("link") or (p if p in known_links else None),
            "host": None,
            "est_host": est_host,
            "shared": pid,
            "backlog": is_bl,
            "gpu_n": gpu_n,
            "excl": excl,
            "est": rep.get("est"),
            "cpus": rep.get("cpus"),
            "io": rep.get("io"),
            "cpu_wait": rep.get("cpu_wait"),
            "miss": False if local_only_held else bool(rep.get("miss")),
            "held": item_held,
            "dep": item_dep,
            "pos": pos_v,
            "state": st_code,
            "why": why_txt,
            "since": None if local_only_held else since_v,
            "start": start_v,
            **({"stuck": lane_stuck[(p, pk)]} if (p, pk) in lane_stuck else {}),
            "_ord": pinfo.get("order", 10**9),
        }
        items.append(item)

    # 5. 合入尚未进 waiting 的共享清单待认领积压行（先按 plan_shared 推演顺序，再补 todo 中未排出的行）
    for dk, pinfo in plan_shared.items():
        p, pk, n = dk
        if dk in seen_shared or _is_skipped(p, pk, n):
            continue
        seen_shared.add(dk)
        held_v = _pool_lane_held(p, pk)
        has_wait = bool(pinfo.get("wait"))
        if held_v:
            st_code = wait_state({"held": held_v})
            why_txt = _held_why(held_v)
            is_bl = False
        else:
            st_code = "dep" if has_wait else "backlog"
            why_txt = "等待前置依赖完成" if has_wait else "共享队列待认领，按公平份额与空卡顺序自动认领"
            is_bl = True
        items.append({
            "kind": "queue",
            "project": p or None,
            "name": n,
            "root": pinfo.get("root"),
            "queue": pinfo.get("queue"),
            "link": p if p in known_links else None,
            "host": None,
            "est_host": None if held_v else pinfo.get("est_host"),
            "shared": pid,
            "backlog": is_bl,
            "gpu_n": pinfo.get("gpu_n"),
            "excl": pinfo.get("excl"),
            "est": None,
            "held": held_v,
            "dep": None if held_v else ("wait" if has_wait else None),
            "pos": None,
            "state": st_code,
            "why": why_txt,
            "since": None,
            "start": None if held_v else pinfo.get("t0"),
            **({"stuck": lane_stuck[(p, pk)]} if (p, pk) in lane_stuck else {}),
            "_ord": pinfo.get("order", 10**9),
        })

    todo_seq = plan_seq
    for _, st in ordered_consumers:
        for ln in st.get("todo") or []:
            if not isinstance(ln, dict) or ln.get("shared") != pid:
                continue
            p = str(ln.get("project") or "")
            pk = _list_pk(ln.get("root"), ln.get("queue"))
            held_v = _pool_lane_held(p, pk, ln.get("held"))
            for raw_n in ln.get("jobs") or []:
                n = str(raw_n)
                dk = (p, pk, n)
                if dk in seen_shared or _is_skipped(p, pk, n):
                    continue
                seen_shared.add(dk)
                todo_seq += 1
                if held_v:
                    st_code = wait_state({"held": held_v})
                    why_txt = _held_why(held_v)
                    is_bl = False
                else:
                    st_code = "backlog"
                    why_txt = "共享队列待认领，按公平份额与空卡顺序自动认领"
                    is_bl = True
                items.append({
                    "kind": "queue",
                    "project": p or None,
                    "name": n,
                    "root": ln.get("root"),
                    "queue": ln.get("queue"),
                    "link": p if p in known_links else None,
                    "host": None,
                    "est_host": None,
                    "shared": pid,
                    "backlog": is_bl,
                    "gpu_n": 0 if is_hold(n) else None,
                    "excl": None,
                    "est": None,
                    "held": held_v,
                    "pos": None,
                    "state": st_code,
                    "why": why_txt,
                    "since": None,
                    "start": None,
                    **({"stuck": lane_stuck[(p, pk)]} if (p, pk) in lane_stuck else {}),
                    "_ord": todo_seq,
                })

    items.extend(direct_items)

    # 6. 统一 4 档稳定排序：已排位（屏障优先 → pos.n）→ 积压有推演时刻 → 其余积压/等待 → 阻塞/异常/暂停
    def _sort_key(x: dict):
        stc = x.get("state") or "other"
        pos = x.get("pos") if isinstance(x.get("pos"), dict) else None
        st_t = x["start"] if isinstance(x.get("start"), (int, float)) else 1e18
        sn_t = x["since"] if isinstance(x.get("since"), (int, float)) else 1e18
        ord_v = x.get("_ord", 10**9)
        tie = (str(x.get("project") or ""), str(x.get("name") or ""), str(x.get("host") or ""))
        if stc in _WAIT_BLOCKED_STATES and not pos:
            return (3, _WAIT_BLOCKED_PRIO.get(stc, 9), sn_t, ord_v, tie)
        if pos is not None:
            return (0, 0 if pos.get("barrier") else 1, pos.get("n", 10**9), st_t, sn_t, tie)
        if x.get("backlog") and st_t < 1e18:
            return (1, st_t, ord_v, tie)
        return (2, st_t, ord_v, tie)

    items.sort(key=_sort_key)
    total_n = len(items)
    rank = 0
    out_items: list[dict] = []
    for x in items[:POOL_QUEUE_ITEMS_MAX]:
        x.pop("_ord", None)
        stc = x.get("state") or "other"
        if x.get("pos") is not None or stc not in _WAIT_BLOCKED_STATES:
            rank += 1
            x["pool_rank"] = rank
        else:
            x["pool_rank"] = None
        out_items.append(x)
    return out_items, total_n


def _host_view(hid: str, hmap: dict[str, dict], by_host: dict[str, dict], t: float) -> dict:
    """构造单台池主机在全局快照 pool.pools[].hosts 中的只读摘要。"""
    e = by_host.get(hid)
    hc = hmap.get(hid) or {}
    label = (e or {}).get("label") or hc.get("label") or hid
    returned = bool(hc.get("returned"))
    st = (e or {}).get("status") or {}
    online = bool(e and not returned and not e.get("error") and e.get("worker_up"))
    down = bool(e and not returned and (e.get("error") or not e.get("worker_up")))
    drain = bool(online and _has_override(st, "drain", t))
    deadline = bool(online and _has_override(st, "deadline", t, skip_target=("borrow", "lease")))
    lease_end = (e or {}).get("lease_end")
    gs = (st.get("info") or {}).get("gpus") or []
    n_gpu = len(gs)
    vram_used_mb = int(round(sum(float(g.get("used") or 0) for g in gs if isinstance(g, dict)))) if (online and gs) else 0
    vram_total_mb = int(round(sum(float(g.get("total") or 0) for g in gs if isinstance(g, dict)))) if (online and gs) else 0
    free_g = _free_gpu_count(st) if online else 0
    ld = other_load(st, None) if online else {"running": 0, "queued": 0, "until": None}
    busy_list = (e or {}).get("busy") or []
    # 与页面 utilText 大字同口径：近 10 分钟优先，样本不够退回 1 小时、此刻（#665）
    vals = [b.get("m10") if b.get("m10") is not None else b.get("h1") if b.get("h1") is not None else b.get("now")
            for b in busy_list if isinstance(b, dict)]
    vals = [v for v in vals if v is not None]
    util = round(sum(vals) / len(vals), 1) if vals else None
    return {
        "id": hid, "label": label, "returned": returned, "online": online, "down": down,
        "drain": drain, "deadline": deadline, "lease_end": lease_end,
        "gpus": n_gpu, "free_gpus": free_g, "running": ld["running"], "queued": ld["queued"],
        "until": ld["until"], "util": util,
        "vram_used_mb": vram_used_mb, "vram_total_mb": vram_total_mb,
    }


# ---------- 池成员权重份额分布 ----------
def pool_shares(pcfg: dict, *, users_map: dict | None = None, links: dict | None = None) -> list[dict]:
    """计算共有算力池的完整成员权重份额分布（tick 与前端份额条唯一后端来源，#455）：
    返回 [{"user": 小写账号, "name": 展示名（绑定人员名或账号名）, "weight": 正数权重, "pct": 占比百分比, "admin": bool}, ...]。
    成员范围：显式 members（或 "*" 展开为全部已开通普通账号）+ member_weights 中配置了非 1 权重的管理员账号。"""
    um = (U._read().get("users") or {}) if users_map is None else users_map
    nmap = U.people_of(um) if links is None else links
    info: dict[str, tuple[str, bool, str]] = {}
    for k, u in um.items():
        low = k.lower()
        person = nmap.get(k, (None, None))[0]
        info[low] = (k, u.get("role") == "admin", person or k)
    mw_raw = pcfg.get("member_weights") or {}
    mw = {str(k).strip().lower(): v for k, v in mw_raw.items() if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0}
    mems = list(pcfg.get("members") or [])
    ordered: list[str] = []
    if "*" in mems:
        ordered = sorted(low for low, (_, is_adm, _) in info.items() if not is_adm)
    else:
        ordered = [m.strip().lower() for m in mems if isinstance(m, str) and m.strip() and m.strip() != "*"]
    seen = set(ordered)
    for k in sorted(mw):
        if k not in seen and (not info or k in info):
            ordered.append(k)
            seen.add(k)
    if not ordered:
        return []
    rows = []
    for low in ordered:
        w = mw.get(low, 1)
        orig, is_adm, disp = info.get(low, (low, False, low))
        rows.append({"user": low, "name": disp, "weight": w, "admin": is_adm})
    tot = sum(float(r["weight"]) for r in rows)
    for r in rows:
        r["pct"] = round(100.0 * float(r["weight"]) / tot, 1) if tot > 0 else 0.0
    rows.sort(key=lambda r: (-float(r["weight"]), r["admin"], r["user"]))
    return rows


# ---------- 每轮主循环 ----------
def tick(hosts: list[dict], regs: list[dict], t: float, *, lan_ok: bool = True,
         pool_map: dict[str, dict] | None = None) -> dict | None:
    """共有型算力池每轮的看板一侧（overview.collect 调）：池里的清单只登记在共享队列（hosts/<池>/shared），由池内各台逐行认领，看板不落机、不搬（#671 PR4a）。
    这里只做两件事：记可能认领共享清单的主机的连续失联（claim_view 冻结认领行用；池与同盘域 domain 都要，没配池也记）、
    出全局快照 snap["pool"] = {pools: [...]}（主机水位、份额、共享队列统计）。未配置任何池时快照返回 None。"""
    all_h = {str(h["id"]): h for h in CF.all_hosts()}
    by_host = {e["id"]: e for e in hosts if CP.caps_of_entry(e).source != "ephemeral"}
    pm_err = None
    if pool_map is None:
        try:
            pool_map = CF.pools()
        except CF.ConfigError as e:
            pool_map, pm_err = {}, str(e)

    pst = load_json(state_file(), {}) or {}
    down_state: dict[str, dict] = {k: dict(v) for k, v in (pst.get("down_state") or {}).items() if isinstance(v, dict)}

    # 可能认领共享清单行的主机（池内、借来的，以及同盘域 domain 的自用主机，#671：口径同 claim_sources 的 may_claim）连续失联状态
    # （复用 health.link_step 唯一实现，离网 ok=None 清零未判掉线的计数）：失联满 POOL_DOWN_S 的，它认领着的行在 claim_view 里冻结、queue retry --force 收得回。
    # 多记几台不认领的无妨：冻结只作用于它认领着的行
    all_pool_hids = {hid for p in pool_map.values() for hid in p["hosts"]} | {
        hid for hid, h in all_h.items() if not h.get("returned") and (may_claim(h) or PJ._is_direct_borrow(h))}
    for hid in all_pool_hids:
        e = by_host.get(hid)
        if not e:
            down_state.pop(hid, None)
            continue
        hs = down_state.setdefault(hid, {})
        ok = None if not lan_ok else bool(not e.get("error") and e.get("worker_up"))
        if HL.link_step(hs, ok, t, down_s=POOL_DOWN_S) == "down":
            hs["down"] = f"主机离线/worker 失联满 {POOL_DOWN_S // 60} 分钟"
    down_state = {hid: st for hid, st in down_state.items()
                  if hid in all_pool_hids and (st.get("fails") or st.get("down"))}
    if LS.primary():
        save_json(state_file(), {"t": round(t), "down_state": down_state})
    if pm_err:
        return {"error": pm_err, "pools": []}
    if not pool_map:
        return None
    users_map = U._read().get("users") or {}
    links = U.people_of(users_map)

    out_pools: list[dict] = []
    for pid, pcfg in pool_map.items():
        hviews = [_host_view(hid, all_h, by_host, t) for hid in pcfg["hosts"]]
        out_pools.append({
            "id": pid,
            "host_id": pcfg["host_id"],
            "label": pcfg["label"],
            "exclusive": pcfg["exclusive"],
            "members": list(pcfg["members"]),
            "member_weights": dict(pcfg.get("member_weights") or {}),
            "shares": pool_shares(pcfg, users_map=users_map, links=links),
            "hosts": hviews,
            "online": sum(1 for h in hviews if h["online"]),
            "total": sum(1 for h in hviews if not h["returned"]),
            "gpus": sum(h["gpus"] for h in hviews if h["online"]),
            "free_gpus": sum(h["free_gpus"] for h in hviews if h["online"]),
            "running": sum(h["running"] for h in hviews if h["online"]),
            "queued": sum(h["queued"] for h in hviews if h["online"]),
            "queue": _shared_stats(pid, pcfg, by_host, regs),
        })
    return {"pools": out_pools}


def _scan_pool_activity(pid: str, *, snap: dict | None = None,
                        pool_map: dict[str, dict] | None = None) -> tuple[int, set[str]]:
    """共有算力池 pid 还没跑完的清单的唯一扫描实现：返回 (条数, 涉及项目集合)。按全局快照的登记：池共享队列里没空、没休眠的。"""
    snap = snapshot() if snap is None else snap
    if not isinstance(snap, dict):
        return 0, set()
    if pool_map is None:
        try:
            pool_map = CF.pools()
        except CF.ConfigError:
            pool_map = {}
    pcfg = pool_map.get(pid)
    phid = pcfg["host_id"] if pcfg else pool_host_id(pid)
    regs = snap.get("regs") or []
    keys: set[str] = set()
    projs: set[str] = set()
    for q in [q for x in regs if x.get("host") == phid for q in x.get("queues") or [] if q.get("shared")]:
        if q.get("root") and q.get("jobs") and not q.get("empty") and not q.get("sleeping"):
            keys.add(key(q["root"], q["jobs"]))
            if q.get("project"):
                projs.add(str(q["project"]))
    return len(keys), projs


def pool_activity(pid: str, *, snap: dict | None = None, pool_map: dict[str, dict] | None = None) -> dict:
    """共有算力池 pid 还没跑完的清单条数 {lists}（save_pool 换共享域、remove_pool 与 manage_data 共用）。"""
    n, _ = _scan_pool_activity(pid, snap=snap, pool_map=pool_map)
    return {"lists": n}


def _host_busy_why(hid: str, snap: dict | None) -> str:
    """检查常驻主机 hid 当前是否有在跑/排队任务、未完成登记队列，或状态/队列无法核实（manage_data 与 demote_fleet_server 共用，#434）。"""
    if not isinstance(snap, dict):
        return "无法读取主机任务状态"
    e = next((x for x in (snap.get("hosts") or []) if isinstance(x, dict) and str(x.get("id") or "") == hid and CP.caps_of_entry(x).source != "ephemeral"), None)
    if e is not None:
        if e.get("error") or e.get("stale") or not isinstance(e.get("status"), dict):
            return "无法读取主机任务状态（离线或采集失败）"
        st = e["status"]
        running = [j for j in (st.get("running") or []) if isinstance(j, dict)]
        waiting = [w for w in (st.get("waiting") or []) if isinstance(w, dict)]
        if running or waiting:
            parts = []
            if running:
                parts.append(f"{len(running)} 个在跑")
            if waiting:
                parts.append(f"{len(waiting)} 个排队")
            return f"主机上仍有 {' / '.join(parts)} 任务"
    for x in snap.get("regs") or []:
        if not isinstance(x, dict) or str(x.get("host") or "") != hid:
            continue
        if x.get("queues") is None or x.get("stale"):
            return "无法读取主机登记队列状态"
        active_qs = [q for q in x["queues"] if isinstance(q, dict) and not q.get("empty") and not q.get("sleeping")]
        if active_qs:
            return f"主机上仍有 {len(active_qs)} 条未完成登记队列"
    return ""


def _stop_worker_for_mode_switch(h: dict, reason: str, *, stop_fn=None, strict: bool = False) -> str:
    """在 member_auto 与常驻 [[hosts]] 之间切换权限/保活模式时，停止旧模式 worker（写 auto:<reason>，不中断在跑任务），
    交由下一轮 overview.relaunch 按新模式自动重新拉起或恢复仅监控（#434）。
    strict=True（旧 worker 在跑或状态不可读时）若不在内网或停止失败直接抛 ConfigError 中止操作，防旧模式进程遗留。"""
    from . import lan as L
    from . import workerctl as W
    if stop_fn is None and not L.check()["ok"]:
        if strict:
            raise CF.ConfigError(f"当前不在内网，无法停止 {h.get('id')} 上的旧模式 worker，已中止操作（恢复内网后重试）")
        return "（当前不在内网，未切换远端旧 worker 进程）"
    try:
        rc, out = stop_fn(h, reason) if stop_fn is not None else W.stop_managed_worker(h, reason)
        if rc == 0:
            return "（已平滑停止旧模式 worker，不中断在跑任务）"
        tail = ((out or "").strip().splitlines() or [f"退出码 {rc}"])[-1][:120]
        if strict:
            raise CF.ConfigError(f"未能停止 {h.get('id')} 上的旧模式 worker（{tail}），已中止操作以防旧模式进程遗留")
        return f"（切换旧 worker 进程未完成：{tail}）"
    except CF.ConfigError:
        if strict:
            raise
        return "（切换旧 worker 进程未完成）"
    except OSError as x:
        if strict:
            raise CF.ConfigError(f"未能停止 {h.get('id')} 上的旧模式 worker（{x}），已中止操作以防旧模式进程遗留") from x
        return f"（切换旧 worker 进程未完成：{x}）"


def promote_fleet_server(sid: str, *, confirmed: bool, by: str, snap: dict | None = None, stop_fn=None) -> dict:
    """将 [[fleet.servers]] 中在线、未借用、尚未登记为 [[hosts]] 的组内服务器一键登记为常驻主机（#434，POST /api/fleet/promote 唯一实现）：
    - 严格过 lease.need 与 HOSTS_LOCK；
    - 要求显式 confirmed=True（遵守组内他人服务器“已说好”规则）；
    - 自动继承模板/_guest_tpl → [fleet] → [[fleet.servers]] 的 python/data_root/worker_home/ka_bin/shared/lease_days 及 ssh/port/label（复用 config.fleet_host_label），
      沿用组内 known_hosts，设 worker="auto"、share="pool"；
    - 若目标原为 member_auto 且快照显示旧 worker 在跑或状态不可读（error/stale/status=None），先于锁外严格停止旧 worker（auto:promote，不中断在跑任务），
      确认停止成功后再二次加锁复核并写入 [[hosts]]，失败则中止，避免旧 LABMON_RESTRICT_PROJECTS=1 / LABMON_NO_KA=1 进程滞留；
    - 复用 config.add_host(..., allow_fleet_id=True) 原子落盘并记 config 审计事件，清理 sent/relaunch 缓存。"""
    LS.need("将组内服务器登记为常驻主机")
    sid = str(sid or "").strip()
    if not sid:
        raise CF.ConfigError("服务器 id 不能为空")
    if confirmed is not True:
        raise CF.ConfigError("将组内服务器登记为常驻主机前，须先确认已与持有人说好（confirmed=true）")
    from . import fleet as F
    from . import fleetops as FO
    from . import overview as O
    snap_cur = snapshot() if snap is None else snap
    snap_e = next((x for x in ((snap_cur or {}).get("hosts") or []) if isinstance(x, dict) and str(x.get("id") or "") == sid), None)

    def _validate_locked():
        hf = CF.hosts_file()
        if not hf.exists():
            raise CF.ConfigError("主机清单不存在")
        raw = CF._read_toml(hf)
        raw_hosts = [dict(h) for h in raw.get("hosts") or [] if isinstance(h, dict) and h.get("id")]
        fcfg = raw.get("fleet") or {}
        servers = [dict(s) for s in fcfg.get("servers") or [] if isinstance(s, dict) and s.get("id")]
        s = next((x for x in servers if str(x["id"]) == sid), None)
        if not s:
            raise CF.ConfigError(f"组内服务器里没有 {sid}")
        if F.borrowed(s):
            raise CF.ConfigError(f"{sid} 当前处于借用中，请先归还后再登记为常驻主机")
        if sid in FO.busy():
            raise CF.ConfigError(f"{sid} 正在执行平台操作，请等操作结束后再登记为常驻主机")
        ms = CF.member_manage_state(s, raw_hosts)
        if ms.get("hosted"):
            raise CF.ConfigError(f"{sid} 已登记在常驻主机 [[hosts]] 中")
        if not s.get("ssh"):
            raise CF.ConfigError(f"组内服务器 {sid} 缺少 ssh 地址")
        old_member_h = None
        if ms.get("on") and ms.get("account"):
            # 所有 member_auto 启动时均带 LABMON_NO_KA=1（普通账号另带 LABMON_RESTRICT_PROJECTS=1），升格常驻前需停止旧 worker 切换运行模式
            old_member_h = CF.member_host(s, raw_hosts, ms["account"], fcfg)
        tpl = CF._guest_tpl(raw_hosts)
        entry: dict = {}
        inherit_keys = ("python", "data_root", "worker_home", "ka_bin", "shared", "lease_days")
        for k in inherit_keys:
            if tpl.get(k) is not None:
                entry[k] = tpl[k]
        for src in (fcfg, s):
            for k in inherit_keys:
                if src.get(k) is not None:
                    entry[k] = src[k]
            if src.get("home") is not None and src.get("worker_home") is None:
                entry["worker_home"] = src["home"]
            if src.get("ka") is not None and src.get("ka_bin") is None:
                entry["ka_bin"] = src["ka"]
        entry.update({
            "id": sid,
            "label": CF.fleet_host_label(s),
            "ssh": str(s["ssh"]),
            "port": int(s.get("port") or CF.PORT),
            "known_hosts": str(F.state_file("known_hosts")),
            "worker": "auto",
            "share": "pool",
        })
        hd = CF.host_defaults(dict(entry))
        if not CF.share_host(hd):
            raise CF.ConfigError(f"{sid} 的 SSH 地址为本机或回环地址，不可登记为共有算力池常驻主机")
        holder = str(s.get("holder") or "").strip()
        who_tag = f"（持有人 {holder}）" if holder else ""
        why = f"{by} 将组内服务器 {sid}{who_tag} 登记为常驻主机（share=pool，已与持有人确认）"
        return old_member_h, entry, why

    with CF.HOSTS_LOCK:
        old_member_h, entry, why = _validate_locked()
    switch_note = ""
    if old_member_h is not None:
        need_strict = bool(
            snap_e is not None
            and (snap_e.get("worker_up") or snap_e.get("error") or snap_e.get("stale") or not isinstance(snap_e.get("status"), dict))
        )
        if need_strict:
            # 先在锁外严格确认停掉旧 member_auto worker，失败直接中止且不写 [[hosts]]
            switch_note = _stop_worker_for_mode_switch(old_member_h, "promote", stop_fn=stop_fn, strict=True)
        elif snap_e is None:
            switch_note = _stop_worker_for_mode_switch(old_member_h, "promote", stop_fn=stop_fn, strict=False)
    with CF.HOSTS_LOCK:
        _, entry, why = _validate_locked()
        CF.add_host(entry, why, allow_fleet_id=True)
    O.clear_sent(sid)
    O.clear_relaunch(sid)
    return {
        "id": sid,
        "msg": f"已将组内服务器 {sid} 登记为常驻主机（share=pool），可在算力池中勾选入池{switch_note}",
        "host": entry,
    }


def demote_fleet_server(sid: str, *, by: str, snap: dict | None = None, stop_fn=None) -> dict:
    """将源自 [[fleet.servers]]、已不在任何共有算力池且无活跃任务的常驻 [[hosts]] 一键撤回（#434，POST /api/fleet/demote 唯一实现）：
    - 严格过 lease.need 与 HOSTS_LOCK；
    - 校验目标同时属于 [[fleet.servers]] 与 [[hosts]]、不在任何共有算力池中、无在途平台操作、且无在跑/排队任务或未完成队列（状态/队列不可读时拒撤回）；
    - 只要旧常驻 worker 正在运行（worker_up=True），无论撤回后回落仅监控还是 member_auto（含管理员与普通用户），
      均先于锁外严格停止旧常驻 worker（auto:demote），确认停止成功后再二次加锁复核并移除 [[hosts]]，失败中止保留 [[hosts]]；
    - 复用 config.remove_host 原子移除并记 config 审计事件，清理 sent/relaunch 缓存。"""
    LS.need("撤回组内服务器的常驻主机登记")
    sid = str(sid or "").strip()
    if not sid:
        raise CF.ConfigError("服务器 id 不能为空")
    from . import fleetops as FO
    from . import overview as O
    snap = snapshot() if snap is None else snap
    snap_e = next((x for x in ((snap or {}).get("hosts") or []) if isinstance(x, dict) and str(x.get("id") or "") == sid), None)
    worker_up = bool(snap_e is not None and snap_e.get("worker_up"))

    def _validate_locked():
        hf = CF.hosts_file()
        if not hf.exists():
            raise CF.ConfigError("主机清单不存在")
        raw = CF._read_toml(hf)
        raw_hosts = [dict(h) for h in raw.get("hosts") or [] if isinstance(h, dict) and h.get("id")]
        fcfg = raw.get("fleet") or {}
        servers = [dict(s) for s in fcfg.get("servers") or [] if isinstance(s, dict) and s.get("id")]
        s = next((x for x in servers if str(x["id"]) == sid), None)
        if not s:
            raise CF.ConfigError(f"{sid} 不是源自组内服务器，不能在此撤回常驻登记")
        if sid in FO.busy():
            raise CF.ConfigError(f"{sid} 正在执行平台操作，请等操作结束后再撤回常驻登记")
        old_h = next((h for h in raw_hosts if str(h["id"]) == sid), None)
        if old_h is None:
            raise CF.ConfigError(f"{sid} 当前未登记在常驻主机 [[hosts]] 中")
        try:
            pm = CF.pools(raw)
        except CF.ConfigError:
            pm = {}
            for pid, pval in (raw.get("pools") or {}).items():
                if isinstance(pval, dict):
                    pm[str(pid)] = {"id": str(pid), "label": str(pval.get("label") or pid),
                                    "hosts": [str(x) for x in (pval.get("hosts") or [])]}
        for pcfg in pm.values():
            if sid in pcfg["hosts"]:
                raise CF.ConfigError(f"{sid} 仍在算力池「{pcfg['label']}」中，请先将其移出算力池后再撤回常驻登记")
        busy_why = _host_busy_why(sid, snap)
        if busy_why:
            raise CF.ConfigError(f"{sid} 暂不可撤回常驻登记：{busy_why}，请等任务结束或恢复核实后再试")
        return s, old_h

    with CF.HOSTS_LOCK:
        s, old_h = _validate_locked()
    switch_note = ""
    if worker_up:
        # 无论撤回后回落仅监控还是 member_auto（均需切换 LABMON_NO_KA=1 / LABMON_RESTRICT_PROJECTS=1），先于锁外严格停止旧常驻 worker
        switch_note = _stop_worker_for_mode_switch(old_h, "demote", stop_fn=stop_fn, strict=True)
    with CF.HOSTS_LOCK:
        s, _ = _validate_locked()
        holder = str(s.get("holder") or "").strip()
        who_tag = f"（持有人 {holder}）" if holder else ""
        why = f"{by} 撤回组内服务器 {sid}{who_tag} 的常驻主机登记"
        CF.remove_host(sid, why)
    O.clear_sent(sid)
    O.clear_relaunch(sid)
    return {
        "id": sid,
        "msg": f"已撤回 {sid} 的常驻主机登记（恢复按组内服务器管理）{switch_note}",
    }


def manage_data(snap: dict | None = None, *, who: U.Ident | None = None) -> dict:
    """管理员 GUI 新建/编辑算力池所需的候选数据（GET /api/pools/options，仅内网管理员调用，绝不下发给普通用户）。
    实时读取 hosts.toml 与 users.json，返回当前池定义（含 user_root_prefix）、候选 [[hosts]]（含 worker_home、已归属池、是否源自组内及可撤回状态；
    自动排除他人个人私有主机，#479）、尚未接入 [[hosts]] 的 [[fleet.servers]] 组内服务器只读摘要与可登记状态（复用 config.member_manage_state，零 SSH）与已开通普通账号列表。"""
    snap = snapshot() if snap is None else snap
    hf = CF.hosts_file()
    raw = CF._read_toml(hf) if hf.exists() else {}
    pool_error = None
    try:
        pm = CF.pools(raw)
    except CF.ConfigError as e:
        pm, pool_error = {}, str(e)
    host_to_pool: dict[str, dict] = {}
    for pcfg in pm.values():
        for hid in pcfg["hosts"]:
            host_to_pool[hid] = pcfg
    fleet_raw = [dict(s) for s in (raw.get("fleet") or {}).get("servers") or [] if isinstance(s, dict) and s.get("id")]
    fleet_by_id = {str(s["id"]): s for s in fleet_raw}
    raw_hosts = [dict(h) for h in raw.get("hosts") or [] if isinstance(h, dict) and h.get("id")]
    snap_by_id = {str(e["id"]): e for e in (snap or {}).get("hosts") or [] if isinstance(e, dict) and e.get("id")}
    hosts_out: list[dict] = []
    for raw_h in raw_hosts:
        h = dict(raw_h)
        if h.get("borrow_until"):
            h["borrow"] = {"holder": h.get("borrow_from"), "swap": True}
        hd = CF.host_defaults(h)
        if CF.is_other_private_host(hd, who):
            continue
        hid = hd["id"]
        returned = bool(hd.get("returned"))
        hc = CP.host_caps(hd)
        standalone = hc.home[0] == "local"
        borrowed = bool(hd.get("borrow"))
        shared_ok = CF.share_host(hd)
        why = ""
        if returned:
            why = "主机已归还"
        elif not shared_ok:
            why = "本机或回环 SSH 不可入池"
        else:
            ok_join, join_why = CP.supports(hc, "pool_join")
            if not ok_join:
                why = join_why
        owner_pool = host_to_pool.get(hid)
        fsrc = fleet_by_id.get(hid)
        from_fleet = fsrc is not None
        demote_why = ""
        can_demote = False
        if from_fleet and owner_pool is None:
            busy_why = _host_busy_why(hid, snap)
            if busy_why:
                demote_why = f"{busy_why}，暂不可撤回常驻"
            else:
                can_demote = True
        se_info = ((snap_by_id.get(hid) or {}).get("status") or {}).get("info")
        ngpus = len(se_info.get("gpus") or []) if isinstance(se_info, dict) else None
        hosts_out.append({
            "id": hid,
            "label": hd.get("label") or hid,
            "worker_home": hd["worker_home"],
            "gpus": ngpus,
            "returned": returned,
            "standalone": standalone,
            "borrow": borrowed,
            "share_host": shared_ok,
            "eligible": not why,
            "why": why,
            "pool_id": owner_pool["id"] if owner_pool else None,
            "pool_label": owner_pool["label"] if owner_pool else None,
            "from_fleet": from_fleet,
            "fleet_holder": str(fsrc.get("holder") or "") if fsrc else "",
            "can_demote": can_demote,
            "demote_why": demote_why,
        })
    pools_out: list[dict] = []
    for pid, pcfg in pm.items():
        act = pool_activity(pid, snap=snap, pool_map=pm)
        pools_out.append({
            "id": pid,
            "host_id": pcfg["host_id"],
            "label": pcfg["label"],
            "hosts": list(pcfg["hosts"]),
            "members": list(pcfg["members"]),
            "member_weights": dict(pcfg.get("member_weights") or {}),
            "exclusive": bool(pcfg["exclusive"]),
            "worker_home": pcfg["worker_home"],
            "user_root_prefix": pcfg.get("user_root_prefix"),
            "lists": act["lists"],
        })
    users_map = U._read()["users"]
    links = U.people_of(users_map)
    users_out = [
        {"name": k, "fleet_person": links.get(k, (None, None))[0]}
        for k, u in sorted(users_map.items(), key=lambda x: x[0].lower())
        if u.get("role") != "admin"
    ]
    admins_out = [
        {"name": k, "fleet_person": links.get(k, (None, None))[0]}
        for k, u in sorted(users_map.items(), key=lambda x: x[0].lower())
        if u.get("role") == "admin"
    ]
    fleet_out: list[dict] = []
    if fleet_raw:
        for s in fleet_raw:
            sid = str(s["id"])
            ms = CF.member_manage_state(s, raw_hosts, links=links, snap_e=snap_by_id.get(sid))
            if ms.get("hosted"):
                continue
            st_code = ms.get("state")
            can_promote = False
            if st_code == "borrowed":
                fstate, fstatus = "borrowed", "借用中"
                _, fwhy = CP.supports(
                    CP.host_caps({"id": sid, "borrow": {"holder": s.get("holder"), "since": 1}}, pool_map={}),
                    "pool_join",
                )
            elif ms.get("on"):
                fstate, fstatus = "member", "仅本人调度"
                fwhy = "已接入持有人本人调度，尚未登记为常驻主机（可点击右侧「登记为常驻」以加入算力池）"
                can_promote = bool(s.get("ssh"))
            elif st_code == "opt_out":
                fstate, fstatus = "monitor_only", "仅监控"
                fwhy = "仅监控，尚未登记为常驻主机（可点击右侧「登记为常驻」以加入算力池）"
                can_promote = bool(s.get("ssh"))
            else:
                fstate, fstatus = "no_account", "仅监控"
                fwhy = "仅监控（持有人未开通看板账号），尚未登记为常驻主机（可点击右侧「登记为常驻」以加入算力池）"
                can_promote = bool(s.get("ssh"))
            fleet_out.append({
                "id": sid,
                "label": s.get("label") or sid,
                "holder": str(s.get("holder") or ""),
                "pool": str(s.get("pool") or ""),
                "state": fstate,
                "status": fstatus,
                "why": fwhy,
                "can_manage": bool(ms.get("can_toggle")),
                "can_promote": can_promote,
            })
    return {"pools": pools_out, "hosts": hosts_out, "fleet_servers": fleet_out, "users": users_out, "admins": admins_out, "error": pool_error}


# ---------- 权限裁剪与命令行状态排版 ----------
def summary(snap_pool: dict | None, who: U.Ident, acc: U.Access | None = None,
            pool_map: dict[str, dict] | None = None) -> dict | None:
    """按查看者身份投影全局快照的 pool 字段（users.view 唯一实现，#212/#479/#550/#859）：
    - 管理员保留所有共有池的完整视图（主机水位、成员列表、权重分布、共享队列统计与全量排队明细，返回浅拷贝不原地改原对象）；
    - 普通池成员仅看到所属共有池聚合概况、池内主机只读摘要、本池成员权重分布与隐私脱敏后的排队列表（本人明细 + 他人经 _anon_waiting 严格白名单脱敏，剥离原始 members 列表）；
    - 非池成员返回 None（不可见池概况）。"""
    if not isinstance(snap_pool, dict):
        return None
    if who.role == "admin":
        out = dict(snap_pool)
        if isinstance(snap_pool.get("pools"), list):
            pools_adm = []
            for p in snap_pool["pools"]:
                if not isinstance(p, dict):
                    continue
                np = dict(p)
                if isinstance(p.get("queue"), dict):
                    nq = dict(p["queue"])
                    if isinstance(nq.get("items"), list):
                        nq["items"] = [U._enrich_waiting_row(w) for w in nq["items"] if isinstance(w, dict)]
                    np["queue"] = nq
                pools_adm.append(np)
            out["pools"] = pools_adm
        return out
    if snap_pool.get("error"):
        return None
    pm = CF.pools() if pool_map is None else pool_map
    allowed_ids = set(user_pools(who, pm))
    if not allowed_ids:
        return None
    eff_acc = acc if acc is not None else U.access(who)
    own_projs = eff_acc.projects
    vis_hosts = eff_acc.hosts
    pools_out = []
    for p in snap_pool.get("pools") or []:
        if not isinstance(p, dict) or p.get("id") not in allowed_ids:
            continue
        np = {k: v for k, v in p.items() if k != "members"}
        if isinstance(p.get("queue"), dict):
            nq = dict(p["queue"])
            if isinstance(nq.get("items"), list):
                clean_items = []
                for w in nq["items"]:
                    if not isinstance(w, dict):
                        continue
                    if w.get("project") in own_projs:
                        clean_items.append(U._clean_waiting_row(w, own_projs, vis_hosts=vis_hosts))
                    else:
                        clean_items.append(U._anon_waiting(w, vis_hosts=vis_hosts, vis_pools=allowed_ids))
                nq["items"] = clean_items
            np["queue"] = nq
        pools_out.append(np)
    return {"pools": pools_out} if pools_out else None


def queue_text(p: dict) -> str:
    """池的共享队列一句话（#581、#671）：CLI（status_text）与页面池卡（overview_js 的 poolQueueText 同一说法）用。p 是 snap.pool.pools[] 的一项。"""
    q = (p or {}).get("queue") or {}
    bits = [f"共享清单 {q.get('lists') or 0} 条"]
    if q.get("claims"):
        bits.append("认领中 " + "、".join(f"{h} {n} 行" for h, n in sorted(q["claims"].items())))
    if q.get("aid"):
        bits.append(f"借来的卡 {q['aid']['n']} 台认领 {q['aid']['rows']} 行")
    if q.get("backlog"):
        bits.append(f"积压 {q['backlog']} 行")
    return "；".join(bits)


def status_text(pcfg: dict, snap: dict | None, *, own: bool = False, projects: set[str] | None = None, now: float | None = None) -> str:
    """`labmon worker status pool[:<id>]` 排版输出：池摘要、共享队列统计、各主机在线/空卡/负载、池里的共享清单、当前份额摘要。
    own=True 或传了 projects 时只列允许项目的清单（他人清单仅列聚合计数），主机负载用脱敏 other_load_text，绝不泄露他人项目名与路径。"""
    now = time.time() if now is None else now
    snap = snap or {}
    pid, phid = pcfg["id"], pcfg["host_id"]
    mode = "独占（仅经池入口提交）" if pcfg.get("exclusive", True) else "开放（允许直投单台）"
    lines = [f"算力池 {pcfg['label']}（{phid}，{mode}）：共 {len(pcfg['active_hosts'])} 台在用主机"]
    sp = next((p for p in (snap.get("pool") or {}).get("pools") or [] if p.get("id") == pid), None)
    if sp:
        lines.append("共享队列（池内各台逐行认领）：" + queue_text(sp))
    by_host = {e["id"]: e for e in snap.get("hosts") or [] if CP.caps_of_entry(e).source != "ephemeral"}
    for hid in pcfg["hosts"]:
        e = by_host.get(hid)
        if not e:
            lines.append(f"  主机 {hid}：未在用或已归还")
            continue
        if e.get("error"):
            lines.append(f"  主机 {hid}：连不上（{e['error']}）")
            continue
        if not e.get("worker_up"):
            lines.append(f"  主机 {hid}：worker 未运行")
            continue
        st = e.get("status") or {}
        gs = (st.get("info") or {}).get("gpus") or []
        free_g = _free_gpu_count(st)
        drain = "，drain 中" if _has_override(st, "drain", now) else ""
        ld = other_load(st, None)
        ld_txt = other_load_text(ld, now=now, show_until=True) or "空闲"
        lines.append(f"  主机 {hid}：在线，空 {free_g}/{len(gs)} 张卡{drain}；{ld_txt}")
    lists = [q for x in snap.get("regs") or [] if x.get("host") == phid for q in x.get("queues") or []
             if q.get("shared") and q.get("root") and q.get("jobs") and not q.get("empty") and not q.get("sleeping")]
    restrict = own or projects is not None
    mine = [q for q in lists if not restrict or q.get("project") in (projects or set())]
    other_n = len(lists) - len(mine)
    if mine:
        lines.append(f"共享清单（{len(mine)} 条）：")
        lines += [f"  {q.get('project')} {q['root']}/{q['jobs']}" for q in mine]
        if other_n:
            lines.append(f"  （另有 {other_n} 条他人清单）")
    else:
        lines.append(f"共享清单：{other_n} 条（他人）" if other_n else "共享清单：无")
    sc = snap.get("sched") or {}
    projs = sc.get("projects") or []
    if projs:
        if restrict:
            mine_p = [p for p in projs if p.get("id") in (projects or set())]
            if mine_p:
                bits = "；".join(f"{p['id']} 近期 {p.get('use', 0):.1f} 卡·时（占 {p.get('cards', 0):g} 卡）" for p in mine_p)
                lines.append(f"本人项目份额：{bits}")
        else:
            top = sorted(projs, key=lambda p: -(p.get("use") or 0))[:6]
            bits = "；".join(f"{p.get('person') or p['id']} {p.get('use', 0):.1f} 卡·时" for p in top)
            lines.append(f"近期份额（半衰期 {sc.get('half_life_h', 24):g}h）：{bits}")
    return "\n".join(lines) + "\n"

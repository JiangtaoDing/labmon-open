"""下游依赖链空等的提醒（#333、#545）：上游行滞留在持续受阻的车道（掉线、worker 停止、drain、借用约定截止、借来的主机对方持续用回）上，
同项目或别的项目写了 after= 等它的下游跟着空等，而别处有这个项目能用的空闲主机时，出 dep_blocked:<项目>:<上游主机>:<上游任务> 叫醒实验会话。

多主机负载均衡的挪法建议（rebalance.suggest、worker 的 offers）已删（#671）：同一共享盘上多台主机跑的项目改用一条共享清单逐行认领
（算力池 pool[:<id>] 或域 domain），去处由领取那台开跑时的真放行定；这里只剩这一条提醒，提示把被挡住的上游拆进共享清单。
"""
from __future__ import annotations

from . import caps as CP
from .config import ConfigError, active_hosts, is_admin_private_host, is_other_private_host, is_personal_host, pool_host_id, pools
from . import projects as PJ
from .worker.common import GUEST_STUCK_S
from .worker.pure import DOMAIN, barrier_of, is_hold


def _pool_maps(hosts: list[dict], pool_map: dict[str, dict] | None = None) -> tuple[dict[str, dict], dict[str, str], set[str], dict[str, str]]:
    """合并快照主机项与共有池配置的唯一算力池归属与独占目标解析（#516）：
    返回 (pm 池配置映射, host_pool_id {主机 id: 池 id}, excl_hosts 独占池主机 id 集合, pool_target {独占主机 id: pool / pool:<id>})。
    pool_map 显式传入时直接使用（不读盘，保留单测/调用方注入能力），缺省时经 config.pools() 读取。"""
    if pool_map is None:
        try:
            pm = pools()
        except ConfigError:
            pm = {}
    else:
        pm = pool_map
    host_pool_id = {str(e["id"]): str(e["pool_id"]) for e in hosts if e.get("id") and e.get("pool_id")}
    excl_hosts = {str(e["id"]) for e in hosts if e.get("id") and e.get("pool_exclusive")}
    for pid, pcfg in (pm or {}).items():
        for hid in pcfg.get("hosts") or []:
            h_s = str(hid)
            host_pool_id.setdefault(h_s, str(pid))
            if pcfg.get("exclusive"):
                excl_hosts.add(h_s)
    pool_target = {hid: pool_host_id(host_pool_id[hid]) for hid in excl_hosts if hid in host_pool_id}
    return pm, host_pool_id, excl_hosts, pool_target


def _priv_host_allows_project(cfg_h: dict, proj: str, owner_fn) -> bool:
    """个人主机（含已共享的个人独立主机与 member_auto）是否允许项目 proj 参与依赖链唤醒建议（#236/#479/#481）。"""
    if not is_personal_host(cfg_h):
        return True
    po = owner_fn(proj) if owner_fn else None
    if po:
        return not is_other_private_host(cfg_h, po)
    return is_admin_private_host(cfg_h)


def _host_allows_project(e: dict, proj: str, cfg_by_id: dict[str, dict], scope_h: list[dict],
                         scope_known: set[str], pm: dict[str, dict], owner_fn,
                         scope_cache: dict[str, dict]) -> bool:
    """主机 e 是否允许项目 proj 使用（唯一口径，dep_chain_wakes 用，#545）：
    依次核对个人主机隔离、projects.compute_scope（含算力池成员与资源白名单）、以及非配置态借用主机的 borrow.for。"""
    eid = str(e["id"])
    cfg_h = cfg_by_id.get(eid, e)
    if not _priv_host_allows_project(cfg_h, proj, owner_fn):
        return False
    sc = scope_cache.get(proj)
    if sc is None:
        sc = scope_cache[proj] = PJ.compute_scope(proj, hosts=scope_h, pool_map=pm)
    if sc["restricted"]:
        return eid in sc["hosts"]
    if eid in scope_known:
        return eid in sc["hosts"]
    b = e.get("borrow")
    if isinstance(b, dict) and not b.get("swap") and b.get("for") and proj not in b["for"]:
        return False
    return True


def dep_chain_wakes(hosts: list[dict], t: float, *,
                    scope_hosts: list[dict] | None = None,
                    pool_map: dict[str, dict] | None = None) -> list[dict]:
    """全局穿透识别「上游滞留在持续受阻车道导致下游 after= 链路空等」并生成去重 wake（#333/#545）：
    - 受阻源：掉线（health.down）、worker 停止（stopped）、drain、借用约定截止（borrow.late）、借用机持续对方用回（guest.stuck 或 borrow.back 满 GUEST_STUCK_S）；
    - 下游穿透：沿全集群未暂停车道的 todo[].deps 与串行顺序 BFS 收集受阻下游任务；
    - 仅当集群存在上游项目有权使用的其他可达、非受阻主机有空闲卡或完全空闲（经 _host_allows_project 校验 compute_scope）时发出，key 按 dep_blocked:<项目>:<上游主机>:<上游任务> 去重；
    - 提示把上游拆进共享清单（queue move）：空闲主机属于独占算力池的写池入口，同一共享盘的写域入口 domain（#671），独立主机写那台。"""
    label = {e["id"]: e.get("label") or e["id"] for e in hosts}
    pm, _, _, pool_target = _pool_maps(hosts, pool_map)
    blocked_up: dict[tuple[str, str], dict] = {}
    direct_deps: dict[tuple[str, str], set[tuple[str, str]]] = {}
    serial_next: dict[tuple[str, str], set[tuple[str, str]]] = {}
    free_cands: list[tuple[dict, int]] = []
    if scope_hosts is None:
        cfg_hosts = active_hosts()
        scope_h = cfg_hosts if cfg_hosts else hosts
    else:
        scope_h = scope_hosts
    cfg_by_id = {str(x["id"]): x for x in scope_h if isinstance(x, dict) and x.get("id")}
    scope_known = {str(h["id"]) for h in scope_h if isinstance(h, dict) and h.get("id")}
    has_priv = any(is_personal_host(cfg_by_id.get(str(e["id"]), e)) for e in hosts)
    owner_fn = None
    if has_priv:
        from . import users as U
        owner_fn = U.owner_of
    scope_cache: dict[str, dict] = {}

    for e in hosts:
        if CP.caps_of_entry(e).source == "ephemeral" or e.get("lan_off"):
            continue
        hid, st = e["id"], e.get("status") or {}
        run_set = {(j.get("root"), j.get("queue"), j.get("name")) for j in st.get("running") or []}
        bw = e.get("borrow") or {}
        g = st.get("guest") or {}
        ovrs = st.get("overrides") or []
        host_why = None
        if (e.get("health") or {}).get("state") == "down":
            host_why = "主机掉线"
        elif e.get("stopped"):
            host_why = "worker 已停止"
        elif any(o.get("kind") == "drain" for o in ovrs):
            host_why = "主机 drain 中"
        elif g.get("stuck") and g.get("block"):
            host_why = "借用机对方持续用回暂停放行"
        elif bw.get("back") and bw.get("back_since") and t - float(bw["back_since"]) >= GUEST_STUCK_S:
            host_why = "借用机对方持续用回暂停放行"

        late_lanes = {(x.get("root"), x.get("queue")) for x in bw.get("late") or []}
        plan_stuck = {(ln.get("root"), ln.get("queue")): ln.get("stuck") for ln in (st.get("plan") or {}).get("lanes") or []
                      if ln.get("kind") == "queue" and ln.get("stuck") and not ln.get("stuck_dep")}
        guest_stuck_flag = bool(g.get("stuck"))
        for ln in st.get("todo") or []:
            proj, root, queue = ln.get("project"), ln.get("root"), ln.get("queue")
            if not proj or not root or not queue or ln.get("held") in ("paused", "pause"):
                continue
            lkey = (root, queue)
            # 算力池共享清单（#581）不当成被这一台挡住的上游：还没认领的行池内别的成员照样认领；冻结的行（所在主机失联）要项目方确认后显式重试，
            # 挪走解不了堵。下游照常按这里的 deps 与串行先后收
            why = None if ln.get("shared") else (host_why or ("车道 drain 中" if ln.get("held") == "drain" else
                                "借用约定截止挡住" if lkey in late_lanes else
                                "借用机对方持续用回暂停放行" if guest_stuck_flag and lkey in plan_stuck else None))
            if why:
                for n in ln.get("jobs") or []:
                    if not is_hold(n) and (root, queue, n) not in run_set:
                        blocked_up.setdefault((proj, n), {"host": hid, "label": label.get(hid, hid), "root": root,
                                                          "queue": queue, "why": why, "proj": proj, "name": n})
            if e.get("worker_up") and not e.get("stopped"):
                pend = [n for n in ln.get("jobs") or [] if (root, queue, n) not in run_set]
                for n, ds in (ln.get("deps") or {}).items():
                    if (root, queue, n) in run_set:
                        continue
                    for d in ds or ():
                        if isinstance(d, (list, tuple)) and len(d) >= 2:
                            direct_deps.setdefault((d[0], d[1]), set()).add((proj, n))
                if (ln.get("par") or 1) <= 1 and len(pend) > 1:
                    for prev_n, cur_n in zip(pend, pend[1:]):
                        serial_next.setdefault((proj, prev_n), set()).add((proj, cur_n))

        # 有屏障的主机空着的卡是给屏障腾的，不当“空闲主机”提示（pure.barrier_of，#592）
        if (e.get("worker_up") and not e.get("stopped") and not host_why and not bw.get("returning") and not g.get("stuck")
                and barrier_of(st) is None):
            gpus = (st.get("info") or {}).get("gpus") or []
            running_non_hold = [j for j in st.get("running") or [] if not is_hold(j.get("name"))]
            if gpus:
                busy_g = {u for j in running_non_hold for u in (j.get("gpus") or ())}
                idle_cards = max(0, len(gpus) - len(busy_g))
                if idle_cards > 0 or not running_non_hold:
                    free_cands.append((e, idle_cards))
            elif not running_non_hold:
                free_cands.append((e, 0))

    if not blocked_up or not direct_deps:
        return []

    def can_use(e: dict, proj: str) -> bool:
        return _host_allows_project(e, proj, cfg_by_id, scope_h, scope_known, pm, owner_fn, scope_cache)

    out: list[dict] = []
    for up_key, up in sorted(blocked_up.items()):
        roots = direct_deps.get(up_key)
        if not roots:
            continue
        seen = {up_key}
        stack = []
        affected: set[tuple[str, str]] = set()
        for r in roots:
            if r not in seen:
                seen.add(r)
                affected.add(r)
                stack.append(r)
        while stack:
            cur = stack.pop()
            for nxt in (direct_deps.get(cur) or set()) | (serial_next.get(cur) or set()):
                if nxt not in seen:
                    seen.add(nxt)
                    affected.add(nxt)
                    stack.append(nxt)
        if not affected:
            continue
        by_proj: dict[str, list[str]] = {}
        for dp, dn in sorted(affected):
            by_proj.setdefault(dp, []).append(dn)
        up_proj = up["proj"]
        avail = [(e, ic) for e, ic in free_cands if e["id"] != up["host"] and can_use(e, up_proj)]
        if not avail:
            continue
        top = [f"{label.get(e['id'], e['id'])}" + (f"（空 {ic} 卡）" if ic > 0 else "（空闲）") for e, ic in avail[:3]]
        first = avail[0][0]
        entry = pool_target.get(str(first["id"])) or (first["id"] if CP.caps_of_entry(first).home[0] == "local" else DOMAIN)
        for proj, ns in sorted(by_proj.items()):
            hint = (f"集群仍有空闲主机：{'、'.join(top)}；建议把 {up['name']} 拆进共享清单由空着的主机认领"
                    f"（labmon queue new {entry} 新清单.txt --env-from {up['queue']} --root {up['root']} --project {up['proj']}，"
                    f"再用 labmon queue move --to {entry}:新清单.txt）")
            sample = "、".join(ns[:3]) + (f" 等 {len(ns)} 个" if len(ns) > 3 else "")
            out.append({
                "key": f"dep_blocked:{proj}:{up['host']}:{up['name']}",
                "projects": [proj],
                "msg": (f"下游依赖链空等：{up['label']} 上 {up['root'].rstrip('/')}/{up['queue']} 的上游任务 {up['name']} "
                        f"因{up['why']}滞留未跑，导致本项目 {len(ns)} 个下游任务（{sample}）空等；{hint}"),
            })
    return out

"""worker 任务依赖（after= / afterany=）与成组起跑（gang=）。"""
import collections
import json
import os

from . import common as _C
from . import pure as _P
from . import queue as _Q

def gang_file(host):
    """主机 host 的 gang.json（成组成员此刻怎样，Worker.gang_publish 写）；读不到、写到一半的为 None。"""
    try:
        d = json.loads(_C.read(os.path.join(_C.HOME, "hosts", host, "gang.json"), "") or "")
    except ValueError:
        return None
    return d if isinstance(d, dict) else None


def gang_bad(ms):
    """一组成员（Worker.gang_sync 的 mem 项 {(项目, 任务): {host, n…}}）人数对不上的说法：各行写的人数不一样、没写人数、凑不齐、多了；对得上为 None。"""
    ns = {v["n"] for v in ms.values()}
    n = next(iter(ns)) if len(ns) == 1 else None
    names = "、".join(sorted(x if v["host"] is None else "%s（%s）" % (x, v["host"]) for (_, x), v in ms.items()))
    return ("人数写得不一样（%s）" % "、".join(sorted(str(x) if x else "没写" for x in ns)) if len(ns) > 1
            else "没写人数（%s）" % names if not n
            else "凑不齐：要 %d 个，只见到 %d 个（%s）" % (n, len(ms), names) if len(ms) < n
            else "多了：要 %d 个，见到 %d 个（%s）；同一个组名同时只能有这么多行没跑完，几组就写几个组名" % (n, len(ms), names) if len(ms) > n
            else None)


def gang_cur(recs, k):
    """gang.json 的 members 里成员 k=(项目, 任务) 此刻的记录（wait、ready、run）；没有为 None。"""
    return next((e for e in recs or [] if (e.get("project"), e.get("name")) == k and e.get("state") in ("wait", "ready", "run")), None)


def gang_last(recs, project, name):
    """成员 (project, name) 最近一次结束的时刻（gang.json 里 done、fail、stop 记录的 t1，按它所在那台的时钟）；没有为 0。
    开跑时记进 gang_with 的第三项：同一次开跑按“谁开跑时已经看到了谁的哪次结束”认，不比两台的时刻（停下重排后几秒内又一起开跑也分得清，不怕时钟偏差）。"""
    return max((e.get("t1") or 0 for e in recs or [] if e.get("project") == project and e.get("name") == name
                and e.get("state") in ("done", "fail", "stop")), default=0)


def gang_peer(recs, project, name, t0, seen):
    """同伴在本机这一次开跑里怎样：fail、stop、done、run（几条都对得上时按这个先后）；还没跟着开跑为 None。
    算这一次的：开跑时刻与 t0 相差 GANG_JOIN_S 以内的 run，和本机开跑时没见过的结束（t1 晚于 seen，即开跑时记下的 gang_last；之前的结束是上一次的）。
    Worker.gang_watch 用：recs 是同伴那台 gang.json 的 members（本机的同伴取 gang_recs）。"""
    got = {e["state"] for e in recs or [] if e.get("project") == project and e.get("name") == name
           and (abs((e.get("t0") or 0) - t0) <= _C.GANG_JOIN_S if e.get("state") == "run" else
                e.get("state") in ("done", "fail", "stop") and (e.get("t1") or 0) > seen)}
    return next((s for s in ("fail", "stop", "done", "run") if s in got), None)


def gang_until(S, x, t):
    """成组成员 x 留的资源要留到何时（组里预计何时能一起开跑）：别的主机上的成员里最晚的（S["gangs"] 的 at），本机别的成员已留好的（S["gholds"]）算 t、
    没留好的取它的预计（local：上次推演里最早何时放得下，这一轮在队首、没被挡住的为现在）；有一个说不出为 None（不留）。place 与 Worker.gang_soon 用。"""
    g = (S.get("gangs") or {}).get((x["project"], x["gang"]))
    if not g or g["at"] is None:
        return None
    ts, gh = [t, g["at"]], S.get("gholds") or {}
    for (k, n), eta in g["local"].items():
        if (k, n) != (x["key"], x["name"]):
            h = gh.get(k)
            ts.append(t if h and h["name"] == n else eta)
    return None if None in ts else max(ts)


def dep_keys(r):
    """一行的依赖（hints 的 deps、deps_any，可带 项目/ 前缀）→ [(项目, 任务, 失败也算)]：不带前缀的是这一行自己的项目（r["project"]）。"""
    return [_P.job_key(a, r["project"]) + (False,) for a in r.get("deps") or []] + [_P.job_key(a, r["project"]) + (True,) for a in r.get("deps_any") or []]


def dep_end(keys, t0, ends, dead=()):
    """依赖（dep_keys）预计何时都满足：等的任务预计结束里最晚的，不早于 t0。推演（simulate：何时能开始，占位任务何时放行）与
    运行中、排队的占位任务的预计时长（Worker.req_dur，run_end 经它）都调这一处；看板取推演里的结果，不另算。
    ends {(项目, 任务): 预计结束}（forecast 汇的）：已跑完的为 0，排上了但不知道何时结束的为 None；dead 是跑失败了的（afterany 的算已结束）。
    有一项满足不了或不知道（after= 的失败了、哪里都找不到、时长不明）为 None。"""
    xs = [t0]
    for p, n, anyok in keys:
        if (p, n) in dead and anyok:
            continue
        x = None if (p, n) in dead else ends.get((p, n))
        if x is None:
            return None
        xs.append(x)
    return max(xs)


def dep_names(keys, project):
    """依赖的文字：本项目的写任务名，别的项目写 项目/任务。"""
    return "、".join(n if p == project else "%s/%s" % (p, n) for p, n, _ in keys)


def _intrinsic_cycle_nodes(nodes, hard_adj, gang_adj):
    """在不含并行窗口边的结构图（硬边=显式依赖/串行顺序，软边=成组）中，
    用迭代版 Tarjan 强连通分量算法在 O(V + E) 线性时间内找出所有处于至少含一条硬边的有向环上的节点。"""
    index, low, on_stack, scc_stack = {}, {}, set(), []
    next_idx = 0
    sccs = []
    for start in nodes:
        if start in index:
            continue
        nbrs = hard_adj.get(start, ())
        gnbrs = gang_adj.get(start, ())
        all_n = list(nbrs) + list(gnbrs) if gnbrs else list(nbrs)
        index[start] = low[start] = next_idx
        next_idx += 1
        scc_stack.append(start)
        on_stack.add(start)
        call_stack = [[start, all_n, 0]]
        while call_stack:
            frame = call_stack[-1]
            u, adj_list, pos = frame[0], frame[1], frame[2]
            if pos < len(adj_list):
                frame[2] = pos + 1
                v = adj_list[pos]
                if v not in index:
                    index[v] = low[v] = next_idx
                    next_idx += 1
                    scc_stack.append(v)
                    on_stack.add(v)
                    vn = hard_adj.get(v, ())
                    vg = gang_adj.get(v, ())
                    call_stack.append([v, list(vn) + list(vg) if vg else list(vn), 0])
                elif v in on_stack:
                    if index[v] < low[u]:
                        low[u] = index[v]
            else:
                call_stack.pop()
                if call_stack:
                    parent = call_stack[-1][0]
                    if low[u] < low[parent]:
                        low[parent] = low[u]
                if low[u] == index[u]:
                    comp = []
                    while True:
                        w = scc_stack.pop()
                        on_stack.remove(w)
                        comp.append(w)
                        if w == u:
                            break
                    sccs.append(comp)
    cyc = set()
    for comp in sccs:
        if len(comp) == 1:
            u = comp[0]
            if u in hard_adj.get(u, ()):
                cyc.add(u)
        else:
            cset = set(comp)
            if any(v in cset for u in comp for v in hard_adj.get(u, ())):
                cyc.update(cset)
    return cyc


def _add_edges(edge_map, ln):
    """把车道 ln 的显式依赖边并进 edge_map {(项目, 任务): [(项目, 任务)…]}（dep_state 展开可达闭包用）。"""
    proj = ln.get("project")
    for n, ds in (ln.get("deps") or {}).items():
        if ds:
            edge_map.setdefault((proj, n), []).extend((d[0], d[1]) for d in ds if isinstance(d, (list, tuple)) and len(d) >= 2)


def _lane_file_key(ln, data_root):
    """同盘共享物理清单的规范文件键 (project, path_key(list_path(root, queue)))；无 root/queue（单元申请或跨盘车道）、
    或不是同盘共享的物理文件（pure.on_shared_disk：容器本地盘私有清单、独立主机）返回 None，各台的副本互不合并（#870）。"""
    proj, root, queue = ln.get("project"), ln.get("root"), ln.get("queue")
    if proj and root and queue and _P.on_shared_disk(root, ln.get("shared"), data_root):
        return (proj, _P.path_key(_P.list_path(root, queue)))
    return None


def _dedup_dep_lanes(raw_lanes, peer_caps=None, local_qkeys=(), data_root=""):
    """对同盘同一物理清单（含共享清单）的多主机 todo 副本按本机权威与快照新鲜度选定唯一拓扑（#870）。

    规则：
    - 仅对具有相同 (project, path_key(list_path(root, queue))) 且确为同盘共享物理文件（_lane_file_key，data_root 为本机共享盘根）的条目去重；
      不同清单、容器本地盘私有清单或无 root/queue 的单元申请互不合并；
    - 优先级：本机（host is None）> 同伴按 age 越小（t 越新）优先 > 具备 deps2（deps_typed=True）优先 > host 字典序；
    - 若某清单键在 local_qkeys 中（本机本轮已完整读盘）但本机未产出 todo（盘上已无未认领行），则剥离滞后同伴副本中的旧 deps/deps_any；
    - 合并非权威同伴副本上正在运行（无 deps）的 gang 成员信息，避免丢失跨机运行中成组成员。"""
    pcaps = peer_caps or {}
    loc_set = set(local_qkeys or ())
    grouped = {}
    order = []
    out = []
    for entry in raw_lanes or ():
        host, age, t, ln = entry
        fk = _lane_file_key(ln, data_root)
        if fk is None:
            out.append(entry)
            continue
        if host is None:
            deps_typed = True
        elif "deps_typed" in ln:
            deps_typed = bool(ln["deps_typed"])
        else:
            deps_typed = (_C.DEPS_ANY_CAP in pcaps.get(host, ())) or ("deps_any" in ln)
        rk = (0 if host is None else 1, float(age), 0 if deps_typed else 1, "" if host is None else str(host))
        if fk not in grouped:
            grouped[fk] = []
            order.append(fk)
        grouped[fk].append((rk, entry))
    for fk in order:
        items = grouped[fk]
        items.sort(key=lambda x: x[0])
        best_host, best_age, best_t, best_ln = items[0][1]
        if best_host is not None and fk in loc_set:
            # 本机本轮已读该清单且无未认领行：滞后同伴副本仅可能贡献正在运行的无依赖行，绝不沿用旧 deps/deps_any
            stripped = dict(best_ln, deps={})
            stripped.pop("deps_any", None)
            best_ln = stripped
        elif len(items) > 1:
            extra_gang = {}
            base_gang = best_ln.get("gang") or {}
            for _, (_, _, _, pln) in items[1:]:
                pdeps = pln.get("deps") or {}
                for gn, gv in (pln.get("gang") or {}).items():
                    if gn not in base_gang and gn not in pdeps and gn not in extra_gang:
                        extra_gang[gn] = gv
            if extra_gang:
                merged_gang = dict(base_gang)
                merged_gang.update(extra_gang)
                best_ln = dict(best_ln, gang=merged_gang)
        out.append((best_host, best_age, best_t, best_ln))
    return out


def dead_dep_closure(
    dep_idx,
    lanes,
    *,
    dep_where=None,
    dep_miss=None,
    now=None,
    miss_s=None,
    board_stale=(),
    gang_map=None,
    extra_deps=None,
    out_cycles=None,
):
    """固有不可自愈死依赖的唯一传递闭包判定（#870，Python 3.8 纯标准库，严格 O(V + E) 线性时间）。

    真放行（Worker.dep_state / dep_block / next_jobs）、本机推演（simulate）、共享积压推演（backlog_sched）、
    并行窗口死锁判定（par_window_blocks）与 fit --list（fit_deps）全部共用此唯一判定：
    1. 直接不可自愈源头：
       - failed：存在确知强依赖 after=d 且 dep_idx[d] == "failed"（afterany=d 在上游已失败且非陈旧时视为已满足；
         来自未报 deps2 能力的旧版 worker/看板元数据且边类型未知时保守不判死，滚动升级零误杀）；
       - missing：存在依赖 d 不在 dep_idx 中且已在 dep_miss 持续缺失满 miss_s（默认 DEP_MISS_S）；
       - cycle：在不含并行窗口“窗”边的结构图（显式活跃依赖 + 串行清单 par<=1 相邻顺序 + 成组）中，
         由迭代版 Tarjan SCC 检出的固有环节点（纯成组环不算）。
    2. 多波次传递闭包：
       - 凡活跃（pending）任务 u 已被判定为不可自愈死依赖，其永不启动也不会产出终态，
         沿显式依赖反向边 BFS 传播至所有未满足等待 u 的下游，优先级 failed > missing > cycle。
    返回 {(project, name): (kind, direct_dep, root_dep)}，其中 kind 为 "failed" | "missing" | "cycle"。"""
    miss_lim = _C.DEP_MISS_S if miss_s is None else miss_s
    idx = dep_idx or {}
    stale_set = set(board_stale or ())
    miss_map = dep_miss or {}
    node_edges = {}
    active = set(dep_where) if dep_where is not None else set()
    hard_adj = {}
    # 边类型强弱合并优先级：确知强依赖("hard") > 未知旧元数据("unknown") > 确知 afterany("any")
    edge_rank = {"hard": 0, "unknown": 1, "any": 2}

    for item in lanes or ():
        if len(item) >= 6:
            proj, jobs, dmap, any_map, par, deps_typed = item[:6]
        elif len(item) >= 5:
            proj, jobs, dmap, any_map, par = item[:5]
            deps_typed = True
        else:
            proj, jobs, dmap, par = item[:4]
            any_map = {}
            deps_typed = True
        dmap = dmap or {}
        any_map = any_map or {}
        for j, n in enumerate(jobs or ()):
            k = (proj, n)
            active.add(k)
            if (par or 1) <= 1 and j > 0:
                prev_k = (proj, jobs[j - 1])
                hard_adj.setdefault(k, set()).add(prev_k)
            ds = dmap.get(n)
            if not ds:
                continue
            any_set = {(d[0], d[1]) for d in (any_map.get(n) or ()) if isinstance(d, (list, tuple)) and len(d) >= 2}
            cur_edges = node_edges.setdefault(k, {})
            for d in ds:
                if not isinstance(d, (list, tuple)) or len(d) < 2:
                    continue
                dk = (d[0], d[1])
                if len(d) >= 3:
                    ek = "any" if bool(d[2]) else "hard"
                elif dk in any_set:
                    ek = "any"
                elif deps_typed:
                    ek = "hard"
                else:
                    # 可删（#870 滚动升级兼容）：未报 deps2 能力的旧版 worker/旧版看板元数据不区分 after= 与 afterany=，保守标 unknown 防误判 failed；
                    # 各台 worker 与主备看板升级并写过一轮状态后不再触发，2026-12-22 后可删（见 docs/concepts.md「现有的兼容代码」）
                    ek = "unknown"
                old_ek = cur_edges.get(dk)
                if old_ek is None or edge_rank[ek] < edge_rank[old_ek]:
                    cur_edges[dk] = ek

    for k, ds in (extra_deps or {}).items():
        active.add(k)
        cur_edges = {}
        for p, n, anyok in ds or ():
            dk = (p, n)
            ek = "any" if bool(anyok) else "hard"
            old_ek = cur_edges.get(dk)
            if old_ek is None or edge_rank[ek] < edge_rank[old_ek]:
                cur_edges[dk] = ek
        node_edges[k] = cur_edges

    rev = {}
    for k, emap in node_edges.items():
        hset = hard_adj.setdefault(k, set())
        for dk in emap:
            if dk in active and idx.get(dk) not in ("done", "failed", "stale"):
                hset.add(dk)
                rev.setdefault(dk, []).append(k)

    gang_adj = {}
    if gang_map:
        for k, mates in gang_map.items():
            if k not in active:
                continue
            ms = [m for m in mates if m != k and m in active]
            if ms:
                gang_adj[k] = ms

    cycle_nodes = _intrinsic_cycle_nodes(active, hard_adj, gang_adj)
    if out_cycles is not None:
        out_cycles.update(cycle_nodes)

    # 直接死依赖标记（严格优先级：failed > missing > cycle）
    prio = {"failed": 0, "missing": 1, "cycle": 2}
    dead_map = {}

    def _mark(k, kind, direct, root):
        old = dead_map.get(k)
        if old is None or prio[kind] < prio[old[0]]:
            dead_map[k] = (kind, direct, root)
            return True
        return False

    for k, emap in node_edges.items():
        for dk, ek in emap.items():
            v = idx.get(dk)
            if v == "failed" and ek == "hard":
                _mark(k, "failed", dk, dk)
            elif v is None and now is not None and dk in miss_map and now - miss_map[dk] >= miss_lim:
                _mark(k, "missing", dk, dk)
            elif v == "stale" or (v == "failed" and ek == "any" and dk in stale_set):
                continue

    for k in cycle_nodes:
        _mark(k, "cycle", k, k)

    if not dead_map:
        return {}

    # 按优先级分桶反向 BFS，保证高优先级死因（failed > missing > cycle）稳定传播且严格 O(V + E)
    for kind in ("failed", "missing", "cycle"):
        q = collections.deque(k for k, info in dead_map.items() if info[0] == kind)
        while q:
            u = q.popleft()
            root = dead_map[u][2]
            for v in rev.get(u, ()):
                if _mark(v, kind, u, root):
                    q.append(v)

    return dead_map


class DepsMixin:

    def list_state(self, queues, reqs=()):
        """本机各清单此刻的状态（依赖按它认，也写进状态的 todo 给别的主机）：标完的 self.marks {(项目, 任务): done|failed}
        （几条清单说法不一的记 "?"，dep_state 看用量记录的最后一次）；还会跑的 self.todo，每条清单一项
        {project, root, queue, jobs [在跑的在前、其余按清单顺序], deps {任务: [[项目, 任务]…]}（只列写了依赖的）, gang {任务: [组名, 人数]}（只列成组的，
        在跑的也列）, held, par（并行清单才有，#147：依赖图里窗口内的行不算互相排队）}，在跑、在等的单元与登记已撤的在跑任务各一项（root、queue 为 null）。别的主机按它认谁还会跑（dep_state）、组里有谁（gang_sync）。本机的成组成员另记进 self.gang_local（gang_sync、gang_publish 用）。
        暂停、drain 的清单照样列（任务还会跑），held 写 paused（状态目录有 paused）、pause 或 drain（项目暂停优先于主机 drain，#25），
        等它的任务的等待原因据此写清。"""
        marks, todo, seen, gl = {}, [], set(), {}
        smarks = getattr(self, "sleep_marks", None) or {}
        for q in queues:
            if q.get("sleeping"):                 # 休眠队列无待办，不读状态目录；转休眠时的标记快照合入 marks（#164）
                for n, v in (smarks.get(q["key"]) or {}).items():
                    marks[(q["project"], n)] = v if marks.get((q["project"], n), v) == v else "?"
                continue
            c = self.qlists.get(q["key"])
            if not c:
                continue
            seen.add(q["key"])
            run = self.lane(q["key"])             # 在跑的（并行清单有几行，#147）
            cur = [j["name"] for j in run]
            # 共享清单别的主机认领着的行在那台的 todo 里（#581）；所在主机失联（状态过期或 worker stop 过、看板没说归还）的冻结着，那台的 todo 可能已读不到，
            # 这里照样列（frozen，依赖按还会跑认、不报找不到）
            cl = _Q.claims(q, cur)
            frozen = [x[0] for x in cl if x[3] and x[3] != self.host and x[3] not in self.peer_st and x[3] not in self.gone]
            ms, left = _Q.rows_left(q["state"], c[1], cur + [x[0] for x in cl if x[0] not in frozen])
            ms = ms or set()
            # 待核验的行（#581）：依赖照样按还会跑认，但项目方重试之前不会开跑，推演不排它（rows_left 的 skip_verify）；另列出来
            verify = [n for n, _ in left if n + _P.VERIFY_EXT in ms]
            ln = {"project": q["project"], "root": q["root"], "queue": q["jobs"], "jobs": list(cur), "deps": {}, "gang": {},
                  **({"shared": q["shared"]} if q.get("shared") else {}), **({"frozen": frozen} if frozen else {}), **({"verify": verify} if verify else {}),
                  **({"par": q["par"]} if (q.get("par") or 1) > 1 else {}),
                  "held": "paused" if "paused" in ms else (self.override_hit({"project": q["project"]}, ("pause",))
                                                           or self.override_hit({"project": q["project"]}, ("drain",)) or [None])[0]}
            m_done, m_failed, _ = _P.list_dep_marks(
                [n for n, _ in c[1]],
                {f[:-5] for f in ms if f.endswith(".done")},
                {f[:-7] for f in ms if f.endswith(".failed")},
                cur,
            )
            for n in m_done:
                marks[(q["project"], n)] = "done" if marks.get((q["project"], n), "done") == "done" else "?"
            for n in m_failed:
                marks[(q["project"], n)] = "failed" if marks.get((q["project"], n), "failed") == "failed" else "?"
            for n, h in [(j["name"], j) for j in run] + left:
                if n not in cur:
                    ln["jobs"].append(n)
                    d = dep_keys(dict(h, project=q["project"]))
                    if d:
                        ln["deps"][n] = [[p, x] for p, x, _ in d]
                        hard_set = {(p, x) for p, x, a in d if not a}
                        any_only = [[p, x] for p, x, a in d if a and (p, x) not in hard_set]
                        if any_only:
                            ln.setdefault("deps_any", {})[n] = any_only
                if h.get("gang") and not _C.is_hold(n):
                    ln["gang"][n] = [h["gang"], h.get("gn")]
                    gl.setdefault((q["project"], n), {"key": _Q.run_key(q, n), "lane": q["key"], "gang": h["gang"], "n": h.get("gn"), "root": q["root"], "queue": q["jobs"]})
            if ln["jobs"]:
                todo.append(ln)
        extra = [j for j in self.running.values() if _C.lane_key(j) not in seen] + [r for r in reqs if r["kind"] == "slot" and r["key"] not in self.running]
        todo += [{"project": j.get("project"), "root": None, "queue": None, "jobs": [j["name"]], "deps": {},
                  "gang": {j["name"]: [j["gang"], j.get("gn")]} if j.get("gang") else {}, "held": None} for j in extra]
        self.marks, self.todo, self.gang_local = marks, todo, gl

    def hist_last(self):
        """各任务最近一次跑完的结果 {(项目, 任务): (done|failed, 结束时刻)}：用量历史按结束时刻排好，后面的盖前面的；
        看板转送的跨机历史（shared_hist）、停下重排的与作废的不算。只把新行并进去（hist_since，#612），历史整份重建过才从头扫。"""
        new, self.hlast_at = self.hist_since(getattr(self, "hlast_at", None))
        if new is None:
            self.hlast, new = {}, self.hist
        last = self.hlast
        for h in new:
            if h.get("shared_hist") or h.get("requeued") or h.get("void"):
                continue
            k, t = (h.get("project"), h.get("name")), h.get("t1") or 0
            if k in last and last[k][1] > t:          # 晚到的、结束更早的旧行不盖
                continue
            last[k] = ("done" if h.get("rc") == "0" else "failed", t)
        return last

    def load_deps_board(self, now):
        """按 fsig 缓存读取看板中转的跨主机依赖快照 hosts/<host>/deps_board.json（#731），并按当前时钟 now 重新求值陈旧与过期状态。"""
        path = getattr(self.p, "deps_board", None)
        if not path:
            self.deps_board_m, self.deps_board_raw, self.deps_board_ok = None, None, False
            return _P.parse_deps_board(None, now, stale_s=_C.DEPS_BOARD_STALE_S, max_stale_s=_C.DEP_STALE_S)
        try:
            m = _C.fsig(path)
        except OSError:
            self.deps_board_m, self.deps_board_raw, self.deps_board_ok = None, None, False
            return _P.parse_deps_board(None, now, stale_s=_C.DEPS_BOARD_STALE_S, max_stale_s=_C.DEP_STALE_S)
        if m != getattr(self, "deps_board_m", None):
            try:
                raw = json.loads(_C.read(path, "{}") or "{}")
            except ValueError:
                raw = None
            self.deps_board_m = m
            self.deps_board_raw = raw if isinstance(raw, dict) else None
        parsed = _P.parse_deps_board(getattr(self, "deps_board_raw", None), now, stale_s=_C.DEPS_BOARD_STALE_S, max_stale_s=_C.DEP_STALE_S)
        self.deps_board_ok = bool(parsed["valid"])
        return parsed

    def dep_state(self, queues, now, reqs=()):
        """各任务此刻的状态 {(项目, 任务): pending|done|failed|stale}（self.dep_idx，非陈旧失败另记 self.dead），依赖的放行判定（dep_block）与推演都按它。依次：
        - pending：还会跑的：本机清单里没标完的、在跑的（list_state），同盘别的主机状态里的 todo（peers；那台 worker 不在、又没 worker stop 的
          DEP_STALE_S 内照样算，续租、重启时不误报找不到），以及看板中转 deps_board.json 里的外部跨主机 pending；
        - 本机清单里有这一行的按标记：.done 成功、.failed 失败（几条清单说法不一的看用量记录的最后一次，没有记录算失败）；
        - 同盘用量记录（hist_last，跳过 shared_hist/requeued/void）与看板中转 deps_board.json（统一经 pure.merge_dep_state 合并：
          本机/同盘 pending 优先；双侧终态按时间戳较新者胜出；看板快照超过 DEPS_BOARD_STALE_S 陈旧时 fail-closed 不放行跨主机依赖）。
        哪里都没有的不在表里（dep_block 满 DEP_MISS_S 才报找不到，起算时刻 self.dep_miss 只留这一轮还有人等、仍找不到的）。被等的任务按 项目 + 任务名 认，不看它在哪条清单、哪台主机。
        还会跑的在哪记进 self.dep_where（等待原因写清所在清单暂停、那台 worker 不在、看板依赖状态过期），各清单项记进 self.dep_lanes（dep_cycle 找环）。
        本机清单的状态每轮都算（list_state，写进状态给别的主机）；本机与别的主机都没有任务写依赖、也没有成组的任务时其余不算
        （成组的找环也要 dep_lanes，见 gang_block）。"""
        self.list_state(queues, reqs)
        self.peers(now)
        bd = self.load_deps_board(now)
        if (not any(ln["deps"] or ln["gang"] for ln in self.todo) and not any(dep_keys(j) for j in self.running.values())
                and not any(ln.get("deps") or ln.get("gang") for _, _, _, ln in self.peer_todo)
                and not any(ln.get("deps") for ln in (bd["lanes"] if bd["valid"] and not bd["expired"] else ()))):
            self.dep_idx, self.dead, self.dep_where, self.dep_lanes, self.dep_miss, self.dep_miss_far = {}, set(), {}, [], {}, set()
            self.dep_board_ends, self.dep_board_stale, self.dep_board_lanes = {}, {}, []
            self.dead_deps, self._dead_deps_now = {}, now
            self._cycle_nodes, self._dep_in_lanes, self._lane_dep_edges = set(), set(), {}
            self._dep_next_cache = None
            return
        last = self.hist_last()
        loc_idx = {k: v for k, (v, _) in last.items()}
        loc_idx.update((k, v if v != "?" else loc_idx.get(k, "failed")) for k, v in self.marks.items())
        where, raw_lanes = {}, [(None, 0.0, now, ln) for ln in self.todo] + self.peer_todo
        for host, age, t, ln in raw_lanes:
            for n in ln["jobs"]:
                k = (ln["project"], n)
                if host is not None and last.get(k, ("", 0))[1] > t:    # 那台写状态之后才跑完的：用量记录说了算
                    continue
                if k not in where or age < where[k][1]:                 # 几处都有的取本机的、再取状态最新的
                    where[k] = (host, age, ln.get("held"))
        # 同盘同一物理清单按本机权威与快照新鲜度选定唯一拓扑，避免共享清单修改后被同伴旧 todo 的强边/旧依赖覆盖（#870）
        data_root = self.shared_root()
        local_qkeys = {
            _lane_file_key({"project": q.get("project"), "root": q.get("root"), "queue": q.get("jobs"), "shared": q.get("shared")}, data_root)
            for q in queues
            if not q.get("sleeping") and q.get("_jobs_ok")
        } - {None}
        lanes = _dedup_dep_lanes(raw_lanes, getattr(self, "peer_caps", None) or {}, local_qkeys, data_root)
        want = {(d[0], d[1]) for ln in self.todo for ds in ln["deps"].values() for d in ds} | {k[:2] for r in reqs for k in dep_keys(r)}
        peer_hosts = set(self.peer_st)
        # 沿本机与新鲜同盘同伴车道、以及新鲜看板中转跨盘车道展开可达显式依赖闭包（#870）：供休眠标记懒读与远端缺失根因计时。
        # 陈旧看板 fail-closed 不展开；跨盘车道在这里先挑出来（只看看板快照本身），合并依赖状态后再并入 lanes
        fresh_edge_map = {}
        for host, _, _, ln in lanes:
            if host is not None and host not in peer_hosts:
                continue
            _add_edges(fresh_edge_map, ln)
        skip_hosts = set(peer_hosts) | ({self.host} if self.host else set())
        board_lanes = [bln for bln in (bd["lanes"] if bd["valid"] and not bd["expired"] else ())
                       if not ((bln.get("host") or "") and bln.get("host") in skip_hosts)]
        board_edge_map = {}
        for bln in board_lanes if not bd["stale"] else ():
            _add_edges(board_edge_map, bln)
        closure_want = set(want)
        bfs_q = collections.deque(want)
        while bfs_q:
            u = bfs_q.popleft()
            for dv in fresh_edge_map.get(u, []) + board_edge_map.get(u, []):
                if dv not in closure_want:
                    closure_want.add(dv)
                    bfs_q.append(dv)
        # 重启后恢复休眠态的队列尚未缓存 sleep_marks：当有同项目的依赖查询时按需懒读一次该休眠队列的状态目录，
        # 无论 usage.jsonl 是否已有旧记录（如历史失败后手工 .done 或反之），都以本机标记为准并与非休眠队列同口径覆盖 loc_idx（#164）。
        # 同盘同伴与跨盘车道下游引用到的本机休眠项目同样懒读（#870：跨盘车道展开须先于懒读，否则引用的休眠 .done 读不到）
        want_p = {p for p, _ in closure_want}
        for em in (fresh_edge_map, board_edge_map):
            for ds in em.values():
                want_p.update(p for p, _ in ds)
        if want_p:
            smarks = getattr(self, "sleep_marks", None)
            if smarks is not None:
                hist_idx = {k: v for k, (v, _) in last.items()}
                for q in queues:
                    if q.get("sleeping") and q["project"] in want_p and q["key"] not in smarks and q.get("_reg"):
                        full = _Q.load_queue(q["_reg"])
                        rows = _Q.list_jobs(full)
                        sm = self._mark_snapshot(full["state"], rows) if full.get("_env_ok", True) and full.get("_jobs_ok") else None
                        if sm is None:
                            continue                 # .env、清单正文或状态目录临时读取失败：不缓存空快照，下一轮重试
                        smarks[q["key"]] = sm
                        for n, v in sm.items():
                            mk = (q["project"], n)
                            self.marks[mk] = v if self.marks.get(mk, v) == v else "?"
                            if mk not in where:
                                loc_idx[mk] = self.marks[mk] if self.marks[mk] != "?" else hist_idx.get(mk, "failed")

        disk_done = [k for k, v in loc_idx.items() if v == "done"]
        disk_failed = [k for k, v in loc_idx.items() if v == "failed"]
        disk_pending = list(where)
        local_ts = {k: t1 for k, (_, t1) in last.items()}
        board_used = set()
        idx = _P.merge_dep_state(
            None, None, None,
            disk_done, disk_failed, disk_pending,
            board_jobs=bd["jobs"] if bd["valid"] else {},
            board_t=bd["t"],
            board_stale=bd["stale"],
            local_ts=local_ts,
            local_marks=set(self.marks),
            self_host=self.host,
            peer_hosts=peer_hosts,
            board_used=board_used,
        )

        board_ends = {}
        board_stale_map = {}
        if bd["valid"]:
            for k, bj in bd["jobs"].items():
                if k not in board_used:
                    continue
                bh = bj.get("host") or ""
                if bh and bh in skip_hosts:
                    continue
                cur_st = idx.get(k)
                if cur_st == "pending" and k not in where and bj.get("st") == "pending":
                    age = max(0.0, now - bj["st_t"]) if bj.get("st_t") is not None else (bd["age"] if bd["stale"] else 0.0)
                    where[k] = (bh or "board", age, bj.get("held"))
                    if not bd["stale"] and bj.get("eta") is not None:
                        board_ends[k] = bj["eta"]
                    if bd["stale"]:
                        board_stale_map[k] = bd["age"]
                elif cur_st == "stale":
                    board_stale_map[k] = bd["age"]
                elif bd["stale"] and cur_st == "failed" and bj.get("st") == "failed":
                    board_stale_map[k] = bd["age"]
        for bln in board_lanes:
            lanes.append((bln.get("host") or "board", bd["age"], bd["t"], bln))

        self.dep_idx = idx
        self.dead = {k for k, v in idx.items() if v == "failed" and k not in board_stale_map}
        self.dep_where = where
        self.dep_lanes = lanes
        self.dep_board_ends = board_ends
        self.dep_board_stale = board_stale_map
        self.dep_board_lanes = board_lanes
        # 缺失计时（#870）：只有本机直连依赖（want）由本机自行起算；只经远端多跳到达的（closure_want - want）本机看不到那台清单的
        # .done/.failed 标记（手工标记、无用量记录），不在 idx 里不等于真缺失，只认新鲜同盘同伴自己在 status["dep_miss"] 里显式上报的
        # （用同伴自身时钟差消除跨机时钟偏移）；跨盘车道没有同伴上报的一律不计时。远端转来的只参与本机判定，不写进本机状态（防同伴间互相回声）
        peer_miss_elapsed = {}
        for _, st in self.peer_st.items():
            st_t = st.get("t")
            if not isinstance(st_t, (int, float)):
                continue
            for item in st.get("dep_miss") or ():
                if isinstance(item, (list, tuple)) and len(item) >= 3 and item[0] and item[1] and isinstance(item[2], (int, float)):
                    el = max(0.0, float(st_t) - float(item[2]))
                    mk = (item[0], item[1])
                    if el > peer_miss_elapsed.get(mk, 0.0):
                        peer_miss_elapsed[mk] = el
        bd_stale = bool(bd["valid"] and bd["stale"])
        self.dep_miss = {k: t for k, t in self.dep_miss.items() if k in want and k not in idx}
        far = {}
        for k in closure_want:
            if k in idx:
                continue
            el = None if bd_stale else peer_miss_elapsed.get(k)
            if k in want:
                base_t = self.dep_miss.setdefault(k, now)
                if el is not None and now - min(el, _C.DEP_STALE_S) < base_t:
                    self.dep_miss[k] = now - min(el, _C.DEP_STALE_S)
            elif el is not None:
                far[k] = now - min(el, _C.DEP_STALE_S)
        self.dep_miss.update(far)
        self.dep_miss_far = set(far)
        self._slot_deps = {(r.get("project"), r["name"]): dep_keys(r) for r in reqs if r.get("kind") == "slot" and dep_keys(r)}
        self.dead_deps = self.compute_dead_deps(now)
        self._dead_deps_now = now

    def compute_dead_deps(self, now):
        """基于本轮 dep_state 产出的全图信息调用唯一 dead_dep_closure()，计算固有不可自愈死依赖集合（#870）。"""
        self._dep_next_cache = None
        lanes_in, grp = [], {}
        in_lanes, edge_map = set(), {}
        peer_caps = getattr(self, "peer_caps", None) or {}
        for host, _, _, ln in self.dep_lanes:
            proj = ln["project"]
            dmap = ln.get("deps") or {}
            # 可删（#870 滚动升级兼容）：按 peer_caps 里的 deps2（或 deps_board 透传的 deps_typed）识别是否具备边类型区分能力；
            # 各台 worker 与主备看板升级并写过一轮状态后不再需要区分旧版未知边，2026-12-22 后可删（见 docs/concepts.md「现有的兼容代码」）
            if host is None:
                deps_typed = True
            elif "deps_typed" in ln:
                deps_typed = bool(ln["deps_typed"])
            else:
                deps_typed = (_C.DEPS_ANY_CAP in peer_caps.get(host, ())) or ("deps_any" in ln)
            lanes_in.append((proj, ln["jobs"], dmap, ln.get("deps_any") or {}, ln.get("par") or 1, deps_typed))
            for n in ln["jobs"]:
                k = (proj, n)
                in_lanes.add(k)
                ds = dmap.get(n)
                if ds:
                    eset = edge_map.setdefault(k, set())
                    for d in ds:
                        if isinstance(d, (list, tuple)) and len(d) >= 2:
                            eset.add((d[0], d[1]))
            for n, (g, _) in (ln.get("gang") or {}).items():
                grp.setdefault((proj, g), set()).add((proj, n))
        mate = {k: ks for ks in grp.values() for k in ks}
        cyc_set = set()
        dd = dead_dep_closure(
            self.dep_idx,
            lanes_in,
            dep_where=self.dep_where,
            dep_miss=self.dep_miss,
            now=now,
            miss_s=_C.DEP_MISS_S,
            board_stale=getattr(self, "dep_board_stale", None) or (),
            gang_map=mate,
            extra_deps=getattr(self, "_slot_deps", None),
            out_cycles=cyc_set,
        )
        self._cycle_nodes = cyc_set
        self._dep_in_lanes = in_lanes
        self._lane_dep_edges = edge_map
        return dd

    def _dead_deps_at(self, now):
        """获取时刻 now 下的最新固有不可自愈死依赖表：当 now 推进跨过 DEP_MISS_S 边界或 dep_miss 被外部更新时懒刷新。"""
        dd = getattr(self, "dead_deps", None)
        last_now = getattr(self, "_dead_deps_now", None)
        if dd is None or (self.dep_miss and (last_now is None or now != last_now)):
            dd = self.dead_deps = self.compute_dead_deps(now)
            self._dead_deps_now = now
        return dd

    def dep_base_ends(self):
        """依赖推演的基础预计结束表 {(项目, 任务): 时刻}（forecast 与 fit_deps 共用）：已跑完的（dep_state 认的）为 0；
        还在排/在跑的认 dep_where 归属在别的主机上的有效主机 plan（peer_ends）或看板中转的 dep_board_ends（非陈旧），不被已停机或旧主机的残留 plan 污染（#166、#731）。"""
        ends = {k: 0 for k, v in self.dep_idx.items() if v == "done"}
        board_ends = getattr(self, "dep_board_ends", None) or {}
        for k, (host, _, _) in self.dep_where.items():
            if host is not None and k in self.peer_ends.get(host, ()):
                ends[k] = self.peer_ends[host][k]
            elif host is not None and k in board_ends:
                ends[k] = board_ends[k]
        # 算力池共享清单还没认领的行（#581）：各成员的 todo 都列着，dep_where 取到的那台（状态最新的）不一定推它，只有积压推演机推，取那台 plan 里的。
        # 本机消费这条清单时按本机这一轮选的（shq 的 fch）；池外主机按各成员状态 shared_lists 里报 fc 的那台（独立审计 N4：以前随 dep_where 选到的成员来回变）
        fch = self.backlog_hosts()
        for ln in self.todo + [x[3] for x in self.peer_todo]:
            if not (ln.get("shared") and ln.get("root") and ln.get("queue")):
                continue
            for h in fch.get(_P.path_key(_P.list_path(ln["root"], ln["queue"]))) or ():
                pe = self.peer_ends.get(h) if h != self.host else None
                for n in ln["jobs"] if pe else ():
                    if (ln["project"], n) in pe:
                        ends.setdefault((ln["project"], n), pe[(ln["project"], n)])
        return ends

    def backlog_hosts(self):
        """各算力池共享清单的积压推演机 {清单路径键（path_key）: [主机…]}（#581，dep_base_ends 取还没认领的行的预计结束用）：
        本机消费的取本机这一轮选的（shq 的 fch，本机是推演机时它的行在本机推演里，不另取）；
        别的取 peers 读到的各成员状态 shared_lists 里报 fc 的（状态晚一轮时可能有两台，按主机 id 排，先取到的为准）。"""
        out = {}
        for s in (getattr(self, "shq", None) or {}).values():
            if s.get("pk") and s.get("fch"):
                out[s["pk"]] = [s["fch"]]
        mine = set(out)
        for h, st in sorted(self.peer_st.items()):
            for x in st.get("shared_lists") or []:
                if x.get("fc") and x.get("root") and x.get("jobs"):
                    k = _P.path_key(_P.list_path(x["root"], x["jobs"]))
                    if k not in mine:
                        out.setdefault(k, []).append(h)
        return out

    def dep_waiting(self, project, h):
        """只读判断清单行（hints h）此刻是否有未满足的依赖（查 dep_idx，不改 dep_miss）：调 par 提示挑窗口外能放的行用（forecast.par_rows）。"""
        return bool(h) and any(not self.dep_met(k) for k in dep_keys(dict(h, project=project)))

    def dep_met(self, k):
        """一条依赖（dep_keys 的 (项目, 任务, afterany)）此刻满没满足（查 dep_idx）：after= 等的跑成功了，afterany= 等的跑完了（成功或失败）。
        看板中转状态陈旧（dep_board_stale）时 fail-closed 一律返回 False，绝不凭过期快照放行。
        dep_waiting 与 plan 里的 wait（plan_lanes：看板与 worker status 只写还没满足的，#587）共用。"""
        if k[:2] in (getattr(self, "dep_board_stale", None) or ()):
            return False
        v = self.dep_idx.get(k[:2])
        return v == "done" or (k[2] and v == "failed")

    def dep_block(self, r, now):
        """请求写的依赖（dep_keys）还没都满足：返回 (状态, 原因)，状态 wait（等的还在排、在跑或看板中转状态陈旧）、failed（after= 等的跑失败了）、
        missing（等的哪里都找不到，持续满 DEP_MISS_S：起算时刻记在 self.dep_miss，时限内算 wait、原因写 MISS_NOTE）、cycle（依赖成环，谁也轮不到：dep_cycle）；
        都满足或没写为 None。挡住期间同被临时指令挡住：不参与排队、不算等待时间、不为它停保活；推演里照样排（排在依赖满足的时刻）。
        wait 以外的在状态里标出（等待项的 dep），看板出告警；若命中并行窗口死锁（#334）则在请求上置 r["win_deadlock"] = True。"""
        r.pop("win_deadlock", None)
        st = [(k, self.dep_idx.get(k[:2])) for k in dep_keys(r)]
        stale_map = getattr(self, "dep_board_stale", None) or {}
        bad = [k for k, v in st if v == "failed" and not k[2]]
        stale_k = [k for k, v in st if v == "stale" or (v == "failed" and k[2] and k[:2] in stale_map)]
        new = [k for k, v in st if v is None and now - self.dep_miss.setdefault(k[:2], now) < _C.DEP_MISS_S]
        miss = [k for k, v in st if v is None and k not in new]
        pend = [k for k, v in st if v == "pending"]
        if bad:
            return "failed", "等的 %s 跑失败了，不会放行：修好后用 labmon queue retry 重跑它即接着等；不等了就删掉这一行的 after=" % dep_names(bad, r["project"])
        if miss:
            return "missing", "找不到等的 %s（任务名写错了，或它所在的清单没登记）：改对 after= 后下一轮生效" % dep_names(miss, r["project"])
        if pend:
            dd = self._dead_deps_at(now)
            prio = {"failed": 0, "missing": 1, "cycle": 2}
            hit = None
            for k in pend:
                info = dd.get(k[:2])
                if info is not None and (hit is None or prio[info[0]] < prio[hit[0][0]]):
                    hit = (info, k[:2])
            # 已知传递 failed / missing 优先级严格高于 cycle：直接 O(deg) 短路，免去重复全图找环（#870）
            if hit is not None and hit[0][0] in ("failed", "missing"):
                (dkind, _dmid, droot), ddirect = hit
                d_s = dep_names([ddirect + (False,)], r["project"])
                r_s = dep_names([droot + (False,)], r["project"])
                if dkind == "failed":
                    return "failed", "等的 %s 跑不成（上游 %s 跑失败了），不会放行：修好后用 labmon queue retry 重跑 %s 即接着等；不等了就删掉这一行的 after=" % (d_s, r_s, r_s)
                return "missing", "等的 %s 跑不成（上游找不到 %s），不会放行：改对 after= 后下一轮生效" % (d_s, r_s)
            _, win_blk = self._dep_next_cached()
            me = (r["project"], r["name"])
            in_lanes = getattr(self, "_dep_in_lanes", None) or ()
            edge_map = getattr(self, "_lane_dep_edges", None) or {}
            cyc_nodes = getattr(self, "_cycle_nodes", None) or ()
            # 集群无并行窗口死锁且 me 不在固有环 SCC 中、显式边与本轮 dep_lanes 一致时，数学上必然无环，免去 BFS
            fast_no_cycle = (
                not win_blk
                and r.get("kind") == "queue"
                and me in in_lanes
                and me not in cyc_nodes
                and all(k[:2] in edge_map.get(me, ()) for k in pend)
            )
            ring, is_win = (None, False) if fast_no_cycle else self._dep_cycle_detail(r, [k[:2] for k in pend])
            if ring:
                if is_win:
                    r["win_deadlock"] = True
                return "cycle", "依赖成环，谁也轮不到：%s。改清单顺序或 after= 后下一轮生效" % ring
            if hit is not None:
                (_dkind, _dmid, _droot), ddirect = hit
                d_s = dep_names([ddirect + (False,)], r["project"])
                return "cycle", "等的 %s 陷入依赖成环，不会放行：改清单顺序或 after= 后下一轮生效" % d_s
        why = []
        if pend:
            e = dep_end(pend, now, self.ends, self.dead)
            note = "；".join(x for x in (self.dep_note(k[:2], r["project"]) for k in pend) if x)
            why.append("等 %s 跑完%s%s" % (dep_names(pend, r["project"]), "（预计 %s）" % _C.now_str(e)[5:16] if e else "", "；" + note if note else ""))
        if stale_k:
            max_age = max(stale_map.get(k[:2], 0.0) for k in stale_k)
            why.append("等 %s（看板依赖状态已 %d 分钟未更新，暂不放行跨主机依赖）" % (dep_names(stale_k, r["project"]), max(1, int(max_age / 60))))
        if new:
            why.append("等 %s（%s）" % (dep_names(new, r["project"]), _C.MISS_NOTE))
        return ("wait", "；".join(why)) if why else None

    def dep_note(self, k, project):
        """还会跑、眼下却不会动的被等任务的说明（等待原因里写）：所在清单暂停、drain，或在 worker 不在的主机上、或看板依赖状态已过期；照常在排的为 None。"""
        host, age, held = self.dep_where.get(k, (None, 0, None))
        why = [{"paused": "所在清单暂停中", "pause": "所在项目暂停中", "drain": "所在主机 drain 中"}.get(held, held)] if held else []
        stale_age = (getattr(self, "dep_board_stale", None) or {}).get(k)
        if stale_age is not None:
            why.append("看板依赖状态已 %d 分钟未更新" % max(1, int(stale_age / 60)))
        elif host is not None and age > _C.STATUS_STALE_S:
            why.append("在 %s 上，那台 worker 已 %d 分钟没更新" % (host, age / 60))
        return "%s %s" % (dep_names([k + (False,)], project), "，".join(why)) if why else None

    def _dep_next_cached(self):
        """单轮缓存依赖图邻接闭包与 par_window_blocks 结果，避免同轮大量请求重复构图。"""
        dd = getattr(self, "dead_deps", None)
        ck = (id(self.dep_lanes), len(self.dep_lanes), id(self.dep_where), len(self.dep_where), id(dd), len(dd) if dd else 0)
        cached = getattr(self, "_dep_next_cache", None)
        if cached is not None and cached[0] == ck:
            return cached[1], cached[2]
        pos, grp, lanes_in = {}, {}, []
        for i, (_, _, _, ln) in enumerate(self.dep_lanes):
            lanes_in.append((ln["project"], ln["jobs"], ln.get("deps") or {}, ln.get("par") or 1))
            for j, n in enumerate(ln["jobs"]):
                pos.setdefault((ln["project"], n), []).append((i, j))
            for n, (g, _) in (ln.get("gang") or {}).items():
                grp.setdefault((ln["project"], g), set()).add((ln["project"], n))
        mate = {k: ks for ks in grp.values() for k in ks}
        win_blk = _P.par_window_blocks(lanes_in, set(self.dep_where), mate, skip_dead=dd)

        def nxt(k):                               # k 在等的：写的依赖里还会跑的、串行清单里排在它前面的、并行窗口死锁里占满窗口的、与它成组的
            for i, j in pos.get(k, []):
                ln = self.dep_lanes[i][3]
                yield from (((d[0], d[1]), "等") for d in (ln.get("deps") or {}).get(k[1], []) if (d[0], d[1]) in self.dep_where)
                if (ln.get("par") or 1) <= 1:     # 串行清单：排在它前面的都要先跑完
                    yield from (((ln["project"], x), "排") for x in ln["jobs"][:j])
                elif i in win_blk and k[1] in win_blk[i][1]:   # 并行清单窗口死锁：窗口内全部槽位均被依赖卡住，窗口外任务永远进不了窗口
                    yield from (((ln["project"], x), "窗") for x in win_blk[i][0])
            yield from ((x, "组") for x in sorted(mate.get(k, ())) if x != k)

        self._dep_next_cache = (ck, nxt, win_blk)
        return nxt, win_blk

    def dep_next(self):
        """依赖图里一个任务 (项目, 任务) 在等谁：返回 nxt(k) → [(等的任务, "等" 写的依赖里还会跑的 | "排" 串行清单里排在它前面的 |
        "窗" 并行清单窗口全被依赖占满时窗口外任务等窗口内任务腾位（par_window_blocks） | "组" 与它成组的)]。
        清单项取 dep_lanes（本机的与别的主机 todo 里的）。dep_cycle（成环）用。"""
        return self._dep_next_cached()[0]

    def dep_waiters(self):
        """谁写了 after= / afterany= 等着谁：{(项目, 任务): {等它的 (项目, 任务)}}，优先取已去重的 dep_lanes（无则回退 todo、peer_todo、dep_board_lanes）。
        有人等着的行不分到新车道：挪走后等它的何时开始会变（fit --list，#144）。"""
        out = {}
        src = [ln for _, _, _, ln in self.dep_lanes] if getattr(self, "dep_lanes", None) else (
            self.todo + [x[3] for x in self.peer_todo] + list(getattr(self, "dep_board_lanes", ()) or ())
        )
        for ln in src:
            for n, ds in (ln.get("deps") or {}).items():
                for k in ds:
                    out.setdefault(tuple(k[:2]), set()).add((ln.get("project"), n))
        return out

    def _dep_cycle_detail(self, r, pend, mates=()):
        """依赖成环（含并行窗口死锁判定）：返回 (最短一圈说明文字或 None, 是否命中并行窗口“窗”边死锁)。"""
        me = (r["project"], r["name"])
        name = lambda k: k[1] if k[0] == r["project"] else "%s/%s" % k
        if me in pend:
            return "%s 等它自己" % name(me), False
        nxt = self.dep_next()
        # 广度优先，状态是 (任务, 走过的路上有没有“等”“排”)：找到的一圈最短
        prev, todo, end = {}, collections.deque(), None
        for k, how in [(k, "等") for k in pend] + [(k, "组") for k in mates]:
            s = (k, how != "组")
            if s not in prev:
                prev[s] = ((me, False), how)
                todo.append(s)
        while todo and not end:
            s = todo.popleft()
            for x, how in nxt(s[0]):
                hard = s[1] or how != "组"
                if x == me:
                    if hard:
                        end = (s, how)
                        break
                    continue
                if (x, hard) not in prev:
                    prev[(x, hard)] = (s, how)
                    todo.append((x, hard))
        if not end:
            return None, False
        steps, s = [(end[0][0], end[1], me)], end[0]
        while s != (me, False):
            p, how = prev[s]
            steps.append((p[0], how, s[0]))
            s = p
        say = {
            "等": "%s 等 %s",
            "排": "%s 排在 %s 后面",
            "窗": "%%s 排在并行窗口外，需等窗口内 %%s 腾出槽位（%s，请将上游行挪到前面）" % _P.PAR_WIN_DEADLOCK_MARK,
            "组": "%s 与 %s 成组（要一起开跑）",
        }
        is_win = any(how == "窗" for _, how, _ in steps)
        return "，".join(say[how] % (name(a), name(b)) for a, how, b in reversed(steps)), is_win

    def dep_cycle(self, r, pend, mates=()):
        """依赖成环（清单顺序也算依赖：串行清单一行要等它前面的都跑完；并行清单窗口里的行不算，#147）：从 r 等的还会跑的任务 pend（与 r 成组的 mates）出发，沿“等谁”（写的依赖）、
        “排在谁后面”与“和谁成组”（gang=：要一起开跑，等于等同伴能开跑）找回 r 自己，返回最短的一圈的文字（“B 等 A，A 排在 B 后面”），没有为 None。
        只由“成组”连起来的一圈不算（几个成员本来就互相等着一起开跑）：圈里至少要有一条“等”或“排”（等谁跑完）。
        清单项取 dep_lanes（本机的与别的主机 todo 里的；在跑的排最前、不等谁）。dep_block 与 gang_block 共用。"""
        return self._dep_cycle_detail(r, pend, mates)[0]

    # ---- 成组（清单行尾 gang=组名:人数，#180）：几个成员都留好资源再一起开跑，一个失败或停下其余的跟着停 ----
    # 各台只经共享盘交换：成员按各自状态里的 todo 认（list_state），此刻怎样看各自的 gang.json（gang_publish 写）。
    # 一轮里：gang_sync（认组、读同伴、gang_watch 停该停的）→ prep 里 gang_block（不能排队的原因）→ admit 里 place 留资源 → gang_commit 一起放行 → 推演 → gang_publish。
    def gang_sync(self, now):
        """每轮在 dep_state 之后、prep 之前：本机有成员的组里有谁、各在哪台、此刻怎样，建 self.gctx {(项目, 组名): {mem {(项目, 任务): {host（本机为 None）,
        age 那台状态已多久没更新, n 写的人数, when 预计何时能一起开跑, now 此刻就能, rec 那台 gang.json 里它的记录}}, at 别的主机上的成员里最晚的 when
        （有一个说不出为 None）, now 别的主机上的都此刻就能, why 说不出的原因}} 与给 place、推演的 self.gsim {(项目, 组名): {at, local {(请求 key, 任务): 预计}}}
        （本机成员的预计先取上次推演的 gang_eta，prep 把这一轮在队首、没被挡住的改成现在）。成员按 todo 认（本机与别的主机的，同 dep_state 的 peer_todo），
        一处同时有几份的取本机的、再取状态最新的。同组别的主机的 gang.json 每轮直接读（固定路径、不到 1 KB；读不到、写到一半的沿用上次的）。
        最后看本机在跑的成员要不要跟着同伴停下（gang_watch）。"""
        mem = {}
        for host, age, _, ln in [(None, 0.0, now, ln) for ln in self.todo] + self.peer_todo:
            for n, (g, gn) in (ln.get("gang") or {}).items():
                ms = mem.setdefault((ln.get("project"), g), {})
                old = ms.get((ln.get("project"), n))
                if old is None or (old["host"] is not None and (host is None or age < old["age"])):
                    ms[(ln.get("project"), n)] = {"host": host, "age": age, "n": gn}
        mine = [gk for gk, ms in sorted(mem.items()) if any(v["host"] is None for v in ms.values())]
        # 近 GANG_LATE_S 内见过的同组别的主机上的成员在哪台（它跑完、失败后就不在 todo 里了，gang_doomed 还要读它的结果）
        self.gang_known.update({(gk, k): (v["host"], now) for gk in mine for k, v in mem[gk].items() if v["host"]})
        self.gang_known = {x: hv for x, hv in self.gang_known.items() if now - hv[1] <= _C.GANG_LATE_S}
        want = {v["host"] for gk in mine for v in mem[gk].values() if v["host"]} \
            | {w[0] for j in self.running.values() for w in j.get("gang_with") or [] if w[0] != self.host} \
            | {h for (gk, _), (h, _) in self.gang_known.items() if gk in mine}
        self.gpeer = {h: gang_file(h) or self.gpeer.get(h) for h in want}
        self.gctx, self.gsim = {}, {}
        for gk in mine:
            ctx = self.gctx[gk] = {"mem": mem[gk], "at": now, "now": True, "why": [], "bad": gang_bad(mem[gk])}
            for k, v in sorted(mem[gk].items()):
                if v["host"] is None:
                    continue
                v["when"], v["now"], why = self.gang_when(k, v, now)
                ctx["now"] = ctx["now"] and v["now"]
                if v["when"] is None:
                    ctx["at"] = None
                    ctx["why"].append(why)
                elif ctx["at"] is not None:
                    ctx["at"] = max(ctx["at"], v["when"])
            if ctx["bad"]:                        # 人数对不上：谁也不留、推演里同组的都不排
                ctx["at"], ctx["now"] = None, False
            loc = {(self.gang_local[k]["key"], k[1]) for k, v in mem[gk].items() if v["host"] is None and k in self.gang_local}
            self.gsim[gk] = {"at": ctx["at"], "local": {x: self.gang_eta.get(x) for x in loc}}
        self.gang_miss = {gk: t for gk, t in self.gang_miss.items() if gk in self.gctx}
        self.gang_watch(now)
        self.gang_doom = self.gang_lost(mine, now)

    def gang_lost(self, mine, now):
        """本机还没开跑的成员里，同一次开跑的同伴已经失败了的（先开跑的那个在这边跟上之前就失败收尾）：{(项目, 任务): 原因}，gang_doomed 记失败。
        认法同 gang_peer：同伴近 GANG_LATE_S 内的 fail 记录里，它开跑时记下的同伴（with）有这一员、记下的“最近一次结束”就是这一员此刻的（之后没跑过）。
        同伴失败后就不在 todo 里了，所以按近来见过的（gang_known）找它在哪台；本机的同伴看 gang_ends。"""
        run = {(j.get("project"), j["name"]) for j in self.running.values()}
        out = {}
        for gk in mine:
            recs = [(e["name"], e) for e in self.gang_ends if (e["project"], e["gang"]) == gk] + [
                ("%s（%s）" % (m[1], h), e) for (g, m), (h, _) in sorted(self.gang_known.items()) if g == gk
                for e in (self.gpeer.get(h) or {}).get("members") or [] if (e.get("project"), e.get("name")) == m]
            for k, m in sorted(self.gang_local.items()):
                if (k[0], m["gang"]) != gk or k in run:
                    continue
                last = gang_last(self.gang_ends, *k)
                for who, e in recs:
                    seen = {(w[0], w[1]): w[2] for w in e.get("with") or [] if len(w) > 2}
                    if e.get("state") == "fail" and now - (e.get("t1") or 0) <= _C.GANG_LATE_S and seen.get((self.host, k[1])) == last:
                        out[k] = "同组的 %s 开跑后失败了，这边还没跟上：同一次开跑的整组记失败，没开跑" % who
                        break
        return out

    def gang_doomed(self, reqs, now):
        """gang_lost 找出的成员（还在队首等着）经 fail_unstarted 记失败，从这一轮的请求里去掉（留着的资源随之放掉），清单接着往下走。返回剩下的请求。"""
        out = []
        for r in reqs:
            why = r.get("gang") and r["kind"] == "queue" and self.gang_doom.get((r["project"], r["name"]))
            if not why:
                out.append(r)
                continue
            self.fail_unstarted(r["q"], r, why, now=now)
        return out

    def gang_when(self, k, v, now):
        """别的主机上的成员 k（gang_sync 的 mem 项 v）此刻怎样：(预计何时能一起开跑：已留好资源的、刚开跑的为现在；说不出为 None,
        是不是此刻就能一起开跑（留好资源、那台 GANG_FRESH_S 内写的，或开跑不到 GANG_JOIN_S）, 说不出时的原因)。按那台 gang.json 里它的记录认，记进 v["rec"]。"""
        who = "%s（%s）" % (k[1], v["host"])
        if v["age"] > _C.STATUS_STALE_S:
            return None, False, "%s 那台 worker 已 %d 分钟没更新" % (who, v["age"] / 60)
        g = self.gpeer.get(v["host"]) or {}
        rec = v["rec"] = gang_cur(g.get("members"), k)
        age = now - (g.get("t") or 0)
        if rec is None or age > _C.STATUS_STALE_S:
            return None, False, "%s 还没给出就绪状态（那台 worker 若是旧版就不认 gang=，会单独放行它）" % who
        if rec["state"] == "ready":
            return now, age <= _C.GANG_FRESH_S, None
        if rec["state"] == "run":
            t0 = rec.get("t0") or 0
            # 本机同组的成员在这一次开跑里已经结束（停下重排、失败）：不再跟上这一次，等它也停下后一起重来。
            # 这一次的结束 = 开跑时刻相差 GANG_JOIN_S 以内、又晚于同伴开跑时见过的那次（它 run 记录的 with：[主机, 任务, gang_last]）
            seen = {(w[0], w[1]): w[2] for w in rec.get("with") or [] if len(w) > 2}
            if any(e["project"] == k[0] and e["gang"] == rec.get("gang") and abs(e["t0"] - t0) <= _C.GANG_JOIN_S
                   and e["t1"] > seen.get((self.host, e["name"]), 0) for e in self.gang_ends):
                return None, False, "%s 这一次开跑里同组这边的已结束，等它也停下后一起重来" % who
            if now - t0 <= _C.GANG_JOIN_S:
                return now, True, None
            return None, False, "%s 已开跑 %d 分钟（没等到这边），会停下重排" % (who, (now - t0) / 60)
        if rec.get("eta") is None:
            return None, False, "%s %s" % (who, rec.get("why") or "推演里排不上，不知道何时能放行")
        return max(now, rec["eta"]), False, None

    def gang_block(self, r, now):
        """成组的成员此刻还不能参加排队的原因（prep 在依赖之后看，记进 r["dep"]，同依赖没满足：不排位、不算等待、不为它停保活）：(状态, 原因)，状态同 dep_block：
        missing 没写人数、凑不齐、人数写得不一样（后两种持续满 DEP_MISS_S，起算时刻 self.gang_miss：两边清单同时加行时那台还没认出）、cycle 一起开跑成环（dep_cycle）、
        wait 组里别的主机上有成员说不出何时能放行（不留资源）。能排队为 None。组里本机别的成员不在这里挡：它们这一轮在不在队首、放不放得下由 place 与 gang_commit 看。"""
        g = r.get("gang")
        if not g or r["kind"] != "queue":
            return None
        gk = (r["project"], g)
        if not r.get("gn"):
            return "missing", "成组 %s 没写人数：写成 gang=%s:人数（几个成员一起开跑）后下一轮生效" % (g, g)
        ctx = self.gctx.get(gk) or {"mem": {}, "why": [], "bad": "凑不齐：还没认出同组的成员"}
        ms, bad = ctx["mem"], ctx["bad"]
        if bad:
            if self.local_home():
                loc_n = sum(1 for v in ms.values() if v.get("host") is None)
                if r["gn"] > loc_n:
                    t0 = self.gang_miss.setdefault(gk, now)
                    if now - t0 < _C.DEP_MISS_S:
                        return "wait", "成组 %s %s（独立主机不支持跨主机成组，只支持同机多清单成组）；%d 分钟后仍这样就报找不到" % (g, bad, _C.DEP_MISS_S // 60)
                    return "missing", "成组 %s %s（独立主机不支持跨主机成组，只支持同机多清单成组）：改清单后下一轮生效" % (g, bad)
            t0 = self.gang_miss.setdefault(gk, now)
            if now - t0 < _C.DEP_MISS_S:
                return "wait", "成组 %s %s；刚加的行要等那台 worker 认出，%d 分钟后仍这样就报找不到" % (g, bad, _C.DEP_MISS_S // 60)
            return "missing", "成组 %s %s：改清单后下一轮生效" % (g, bad)
        self.gang_miss.pop(gk, None)
        ring, is_win = self._dep_cycle_detail(r, [], [k for k in ms if k != (r["project"], r["name"])])
        if ring:
            if is_win:
                r["win_deadlock"] = True
            return "cycle", "一起开跑成环，谁也轮不到：%s。同组的成员放在不同的清单里、互不 after=，改后下一轮生效" % ring
        if ctx["why"]:
            return "wait", "成组 %s：%s；先不留资源" % (g, "；".join(ctx["why"]))
        return None

    def gang_dur(self, r, f="min"):
        """成组成员 r 截止前的准入与回填用的时长（分钟）：组里各成员预计时长里最长的（本机的取 queue_durs 算好的，别的主机的取它 gang.json 里的 dur）；
        有一个不知道为 None（约定归还照放、续租截止不放，同 override_hit）。req_dur 不给 k 时经它；运行中任务的预计结束按自己的（run_end 传 k）。
        f="cut"：截止前的准入用的（duration 的 cut，#139），别的主机的取 gang.json 的 cut，没有的（旧 worker 写的）按 dur × DUR_MARGIN。"""
        own = (self.durs.get(_C.lane_key(r), {}).get(r["name"]) or {}).get(f)
        ctx = self.gctx.get((r["project"], r["gang"]))
        ds = [own]
        for k, v in sorted((ctx or {}).get("mem", {}).items()):
            if k == (r["project"], r["name"]):
                continue
            m = self.gang_local.get(k) if v["host"] is None else None
            rec = v.get("rec") or {}
            ds.append((self.durs.get(m["lane"], {}).get(k[1]) or {}).get(f) if m else rec.get("cut", rec.get("dur") and rec["dur"] * _C.DUR_MARGIN) if f == "cut" else rec.get("dur"))
        return None if None in ds else max(ds)

    def gang_soon(self, r, now):
        """成组成员这一轮算不算要卡（gpu_state 停不停保活）：组里预计 GANG_SOON_S 内就能一起开跑（gang_until）。不成组的都算。"""
        if not r.get("gang"):
            return True
        u = gang_until({"gholds": self.gang_hold, "gangs": self.gsim}, r, now)
        return u is not None and u <= now + _C.GANG_SOON_S

    def gang_commit(self, reqs, waiting, now):
        """admit 之后：本机成员都是这一轮的队首、都在这一轮留好了资源（place 记的 gang_hold），别的主机上的成员都此刻就能（gang_when 的 now），
        就按留着的卡一起放行（launch；同伴记进 gang_with，接管时找回），从等待表里去掉。这一轮没重新留的（让位给屏障、不再是队首）已由 gang_recheck 放掉。
        推演里同一条规则在 simulate。先看到全员就绪的那台先跑，另一台看到它开跑（GANG_JOIN_S 内）就跟上；跟不上的由 gang_watch 停下重排。"""
        done = set()
        for gk, ctx in self.gctx.items():
            loc = sorted((r for r in reqs if r.get("gang") and (r["project"], r["gang"]) == gk), key=lambda r: r["key"])
            hs = [self.gang_hold.get(r["key"]) for r in loc]
            if (not loc or not ctx["now"] or len(loc) != sum(v["host"] is None for v in ctx["mem"].values())
                    or any(h is None or h["name"] != r["name"] for h, r in zip(hs, loc))):
                continue
            for idx, (r, h) in enumerate(zip(loc, hs)):
                del self.gang_hold[r["key"]]
                # 同伴 [主机, 任务, 它最近一次结束的时刻（gang_last：那之后的结束才算这一次的，gang_peer、gang_when 认同一次用）]
                r["gang_with"] = [[v["host"] or self.host, k[1], gang_last(self.gang_ends if v["host"] is None else (self.gpeer.get(v["host"]) or {}).get("members"), *k)]
                                  for k, v in sorted(ctx["mem"].items()) if k != (r["project"], r["name"])]
                got = self.launch(r, h["cards"])
                if got is None:
                    done.add(r["key"])
                    # launch 返回 None 但未进入 running：启动阶段遇 OSError 已记 .failed 与 gang_end("fail")，
                    # 立即阻断并经 fail_unstarted 记失败同组剩余本机成员，绝不继续放行已失败组的其余成员（#508）。
                    rk = _Q.run_key(r["q"], r["name"]) if r["kind"] == "queue" else r["key"]
                    if rk not in self.running:
                        for rem in loc[idx + 1:]:
                            self.gang_hold.pop(rem["key"], None)
                            if rem["kind"] == "queue":
                                self.fail_unstarted(rem["q"], rem, "同组的 %s 启动失败了" % r["name"], now=now)
                            done.add(rem["key"])
                        break
                else:
                    self.wlog("成组 %s：%s 没放成（%s）" % (gk[1], r["name"], got[0]))
        waiting[:] = [w for w in waiting if w["key"] not in done]

    def gang_watch(self, now):
        """本机在跑的成员按同伴在这一次开跑里怎样（gang_peer：开跑时记下的 gang_with）决定要不要停下（gang_sync 末尾调）：同伴失败（含被作废）→ 按停法停下、记失败；
        同伴停下重排（暂停、被挤掉、容器重启中断、没跟上）或所在主机已归还 → 按停法停下、重新排队；开跑满 GANG_LATE_S 同伴还没跟着开跑 → 同样停下重排。
        同伴跑成功了的不管。已在停的不再看。停法见 gang_stop。"""
        recs = self.gang_recs(now)
        for j in list(self.running.values()):
            if not j.get("gang") or j.get("gang_stop"):
                continue
            for h, n, seen in j.get("gang_with") or []:
                who = n if h == self.host else "%s（%s）" % (n, h)
                st = gang_peer(recs if h == self.host else (self.gpeer.get(h) or {}).get("members"), j.get("project"), n, j["t0"], seen)
                if st == "fail":
                    self.gang_stop(j, "fail", "同组的 %s 失败了" % who)
                elif st == "stop" or (st == "run" and h in self.gone):
                    self.gang_stop(j, "stop", "同组的 %s %s" % (who, "停下重排了" if st == "stop" else "所在的主机已归还"))
                elif st is None and now - j["t0"] > _C.GANG_LATE_S:
                    self.gang_stop(j, "stop", "开跑 %d 分钟了同组的 %s 还没跟着开跑" % ((now - j["t0"]) / 60, who))
                else:
                    continue
                break

    def gang_stop(self, j, kind, why):
        """跟着同伴停下一个成员：kind 是 fail（结束后记失败）或 stop（重新排队）。停法照这条清单登记的：term 发 SIGTERM、file 写停止请求文件；
        boundary 停不下，只记一条，等它自己跑完（跑成功记完成，否则照 kind）。结果由 finish 按 j["gang_stop"] 定（接管时找回）。"""
        mode = j.get("stop") or "boundary"
        j["gang_stop"] = {"kind": kind, "why": why, "sent": mode != "boundary"}
        if mode == "boundary":
            self.event("gang", "成组：%s；%s 登记的停法是 boundary，只能等它自己跑完（成组的清单请登记 --stop term）" % (why, j["name"]),
                       name=j["name"], project=j.get("project"), why=why)
            return
        if not self.send_stop(j, mode):
            j["gang_stop"]["sent"] = False
            self.event("gang", "成组：%s；未能向 %s 发停止请求" % (why, j["name"]),
                       name=j["name"], project=j.get("project"), why=why)
            return
        j["stopping"] = True
        self.event("gang", "成组：%s，按 %s 停下 %s，%s" % (why, mode, j["name"], "记失败" if kind == "fail" else "重新排队"),
                   name=j["name"], project=j.get("project"), why=why)

    def gang_end(self, j, state):
        """记下本机一个成员这一次开跑的结果（done、fail、stop）：写进 gang.json 留 GANG_KEEP_S，同伴按开跑时刻认同一次（gang_peer）。"""
        now = _C.time.time()
        self.gang_ends = [e for e in self.gang_ends if now - e["t1"] < _C.GANG_KEEP_S] + [
            {"project": j.get("project"), "gang": j["gang"], "n": j.get("gn"), "name": j["name"], "state": state, "t0": round(j["t0"]), "t1": round(now),
             "with": j.get("gang_with")}]

    def gang_durs(self, key, name):
        """gang.json 里一个成员的预计时长 dur 与截止用的 cut（分钟，queue_durs 算好的；同伴的 gang_dur 读，#139）。"""
        d = self.durs.get(key, {}).get(name) or {}
        return {"dur": d.get("min"), "cut": d.get("cut")}

    def gang_recs(self, now, waiting=()):
        """本机成员此刻怎样（gang.json 的 members；gang_watch 看本机的同伴也用它）：在跑的 run（开跑时刻 t0，一起开跑的同伴 with 即 gang_with）、留好资源的 ready（从何时 t）、
        其余 wait（推演里最早何时放得下 eta，说不出为 None；它在队首被挡着的原因 why），各带 n、自己的预计时长 dur（分钟），再接上结束的（gang_end，留 GANG_KEEP_S）。"""
        ws, out, seen = {w["key"]: w for w in waiting}, [], set()
        for j in self.running.values():
            if j.get("gang"):
                seen.add((j.get("project"), j["name"]))
                out.append({"project": j.get("project"), "gang": j["gang"], "n": j.get("gn"), "name": j["name"], "state": "run", "t0": round(j["t0"]),
                            "with": j.get("gang_with"), **self.gang_durs(_C.lane_key(j), j["name"])})
        for k, m in sorted(self.gang_local.items()):
            if k in seen:
                continue
            h, w = self.gang_hold.get(m["key"]), ws.get(m["key"])
            e = {"project": k[0], "gang": m["gang"], "n": m["n"], "name": k[1], **self.gang_durs(m["lane"], k[1])}
            if h and h["name"] == k[1]:
                e.update(state="ready", t=round(h["t"]))
            else:
                eta = self.gang_eta.get((m["key"], k[1]))
                e.update(state="wait", eta=eta and round(eta), why=w["why"] if w and w.get("name") in (k[1], None) else None)
            out.append(e)
        return out + [e for e in self.gang_ends if now - e["t1"] < _C.GANG_KEEP_S]

    def gang_publish(self, waiting, now):
        """写 gang.json（推演之后，每轮）：{t 写的时刻, host, members（gang_recs）, known 近来见过的同组别的主机上的成员 [[项目, 组名, 任务, 主机, 何时见到]]
        （gang_known；重启后 load_prev 读回：同伴失败后不在 todo 里了，不记着它在哪台就读不到它的结果，gang_lost 认不出）}。本机没有成员也没有近一天结束的时不写，之前写过的再写一次空的（文件建了不删：
        共享盘上新建的文件别的主机可能要等目录缓存过期才看得到，同伴只在 todo 里见到成员之后才读它）。"""
        recs = self.gang_recs(now, waiting)
        if recs or self.gang_pub:
            known = [[gk[0], gk[1], k[1], h, round(t)] for (gk, k), (h, t) in sorted(self.gang_known.items())]
            _C.write(self.p.gang, json.dumps({"t": round(now, 1), "host": self.host, "members": recs, "known": known}, ensure_ascii=False))
        self.gang_pub = recs

    def gang_poll(self):
        """主循环拍与拍之间（约 2 秒一次）：本机有留好资源的成员时重读同伴的 gang.json，状态变了（就绪、开跑、停下）返回 True，提前进下一轮，
        几台一起开跑相差几秒。没有留着的不读。"""
        if not self.gang_hold:
            return False
        sig = []
        for gk in sorted({h["gang"] for h in self.gang_hold.values()}):
            for k, v in sorted(((self.gctx.get(gk) or {}).get("mem") or {}).items()):
                if v["host"]:
                    rec = gang_cur((gang_file(v["host"]) or {}).get("members"), k)
                    sig.append((v["host"], k, rec and rec["state"]))
        changed = self.gang_sig is not None and sig != self.gang_sig
        self.gang_sig = sig
        return changed

    def gang_moved(self):
        """gang_poll 出错不拖垮主循环：记一次 worker.log，当没变。"""
        try:
            return self.gang_poll()
        except Exception as e:  # noqa: BLE001
            if self.noted.get("_gang") != str(e):
                self.wlog("读成组同伴的状态出错：%r" % e)
                self.noted["_gang"] = str(e)
            return False

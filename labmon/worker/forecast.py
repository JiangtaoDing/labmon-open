"""worker 推演（sim_snapshot / simulate / forecast；算力池共享清单的积压 shared_room / backlog_sched）。"""
import json
import time as _time

from . import common as _C
from . import pure as _P
from . import queue as _Q
from . import deps as _DP
from . import sched as _S

RESERVE_REUSE = True    # 推演里屏障的预约在只有回填时沿用（simulate 的 shadow，#598）；测试关掉它与每步重推的结果比


def sim_snapshot(S, cut, gangs=None, first=None, owner_extra=None):
    """推演用的快照：从真放行的快照（Worker.snapshot）换成推演口径。与真放行不同、且本来就该不同的只有这几处：
    - 卡的上限与空闲都按 总显存 − labmon 之外的占用 − 给对方留的 算：推演不模拟对方、外来进程何时退出，当它们一直占着；
      keep 已扣进去，不再单算（多卡时“先挑没给对方留的”在推演里不起作用）；内存的 room 与 CPU 的 cpu_room 同理，照搬此刻的（labmon 之外的当常量）；
    - 不放的卡（owner）默认留有停不了的保活的（卡的 ka）：它不会自己走，真放行一直不放，推演也不放（#45）；
      对方持续超出预留满 GUEST_STUCK_S 的卡经 owner_extra 并入 owner（#333），短抖动不模拟（#25）。
      对自己的输出再换一次不变（shadow 在推演里再调 simulate）；
    - 没有旧 gpu_queue.sh 的任务、GPU 进程与外来 CPU 占用（它们是此刻的实况，不在时间轴上）；独占留卡与成组留的资源从空的开始，各自推各自的；
      成组的组（gangs，同 Worker.gsim；不给为没有）照真放行的给，成员最早何时放得下记进 first（gfirst，place 写）；
    - 截止（cut）按时刻在时间轴上判断（真放行由 override_hit 在排队前挡住）；原因只要短的。"""
    unacct = set(S.get("unacct") or ())
    cards = []
    for c in S["cards"]:
        cap = max(0.0, c["total"] - c["other"] - c["keep"])
        vq = c.get("vram_cap")
        if vq is not None and vq > 0:
            cap = min(cap, float(vq))
        # 外部活跃占卡整卡暂停放行时，total 保留硬件总显存以免误报 nofit_vram，仍由 unacct 拦截给出“外部占卡暂停放行”
        tot = c["total"] if c["uuid"] in unacct else cap
        cards.append(dict(c, total=tot, free=cap, keep=0.0, other=0.0, hw_total=c.get("hw_total", c["total"])))
    owner = {c["uuid"] for c in S["cards"] if c["ka"]}
    if owner_extra:
        owner |= set(owner_extra)
    return dict(S, cards=cards,
                jobs=[dict(j) for j in S["jobs"]], ext=[], gp=[], cpu=None, holds={}, owner=owner,
                unacct=unacct, unacct_info=dict(S.get("unacct_info") or {}), cut=cut, brief=True,
                gholds={}, gangs=gangs or {}, gfirst={} if first is None else first)


def card_cap_allowed(r, S, card_cap):
    """推演里按卡级满载并发容量（card_cap：{gpu_uuid: 满载基线任务数}）校验并行清单要卡加行与跨机新建独立车道请求 r（#308/#569）。
    返回 (生效的 allowed 卡号列表或 None, 是否放行 True/False)：
    - 非占位且要卡（ngpu > 0）时，若为并行清单加行（par > 1 且该车道已有非占位 GPU 任务在跑）或跨机新建独立车道（cap_new=True），
      过滤出当前在跑非占位 GPU 任务数 < card_cap[uuid] 的卡（未进 card_cap 的空卡/低利用率卡不限）；
    - 若某张 card_cap 满载卡上已放行了 cap_new 虚拟任务，同推演中其他非占位 GPU 请求同样不得叠加到该满载卡超 card_cap[uuid]；
    - 可用卡数 >= ngpu 时仅在这些未满载卡上放行（多卡机优先放空闲卡，满载卡任务跑完腾出槽位后自动解禁）；
    - 可用卡数 < ngpu 时，并行清单加行若正处于补位（lane_gpu_n < par_lvl），按原有补位语义放行（同 par_gate 卡吃满也补）；否则拦截返回 (None, False)。"""
    if not card_cap or r.get("hold") or r["ngpu"] <= 0:
        return r["allowed"], True
    new_lane = bool(r.get("cap_new"))
    cap_new_gpus = {u for y in S["jobs"] if not y["hold"] and y.get("cap_new") for u in y["gpus"]}
    lane = r.get("lane") or r["key"]
    lane_gpu_n = sum(1 for y in S["jobs"] if not y["hold"] and (y.get("lane") or y["key"]) == lane and y["gpus"])
    is_par_add = (r.get("par") or 1) > 1 and lane_gpu_n > 0
    if not new_lane and not is_par_add and not cap_new_gpus:
        return r["allowed"], True
    card_n = {}
    for y in S["jobs"]:
        if not y["hold"]:
            for u in y["gpus"]:
                card_n[u] = card_n.get(u, 0) + 1
    if new_lane or is_par_add:
        avail = [c["i"] for c in S["cards"]
                 if (r["allowed"] is None or c["i"] in r["allowed"])
                 and (c["uuid"] not in card_cap or card_n.get(c["uuid"], 0) < card_cap[c["uuid"]])]
    else:
        avail = [c["i"] for c in S["cards"]
                 if (r["allowed"] is None or c["i"] in r["allowed"])
                 and (c["uuid"] not in cap_new_gpus or c["uuid"] not in card_cap or card_n.get(c["uuid"], 0) < card_cap[c["uuid"]])]
    if len(avail) >= r["ngpu"]:
        return avail, True
    if is_par_add and not new_lane and lane_gpu_n < (r.get("par_lvl") or 0):
        return r["allowed"], True
    return None, False


def _stuck_reason(k, never, blocked, gang, on_dep, project, dep_keys, *, ext_unk=False, gang_why=None, fallback=None):
    """推演（simulate 与 backlog_sched 共用）未排完车道的停滞原因归因与 on_dep 标记。"""
    if on_dep is not None and (never["hold"] if never else blocked or gang):
        on_dep[k] = (never or blocked or gang)["name"]
    if never:
        return "前面的占位任务不知道何时放行" if never["hold"] else "前面的 %s 不知道要跑多久（没估时也没有同类历史）" % never["name"]
    if blocked:
        return "%s 等的 %s 跑不成或不知道何时跑完" % (blocked["name"], _DP.dep_names(dep_keys, project))
    if gang_why and gang:
        return gang_why
    if ext_unk:
        return "共享清单在池内别的主机上认领着的行不知道何时跑完（所在主机失联或推演不出），占满了全池并行数"
    if gang:
        return "%s 是成组 %s 的，同组还排不上（凑不齐、成环，或别的主机上的成员说不出何时能放行）" % (gang["name"], gang["gang"])
    return fallback


def _sim_dead_deps(queues, ends, dead, dead_deps):
    """推演（simulate 与 backlog_sched 共用）获取固有不可自愈死依赖任务集合（#870）：
    - 若调用方已显式传入 dead_deps（如 Worker.forecast 透传 self.dead_deps），直接复用、零重复计算；
    - 否则若存在 par > 1 队列且存在已失败集 dead 或依赖边，调用唯一 deps.dead_dep_closure() 推导传递闭包。"""
    if dead_deps is not None:
        return set(dead_deps)
    if not any((q.get("par") or 1) > 1 for q in queues or ()):
        return set()
    has_dep = bool(dead) or any(x.get("deps") or x.get("deps_any") for q in queues or () for x in q.get("jobs") or ())
    if not has_dep:
        return set()
    dep_idx = {k: "done" for k, v in (ends or {}).items() if v == 0}
    for k in dead or ():
        dep_idx[k] = "failed"
    lanes_in, active = [], set()
    for q in queues or ():
        proj = q.get("project")
        jnames, dmap, any_map = [], {}, {}
        for x in q.get("jobs") or ():
            nm = x["name"]
            jnames.append(nm)
            k = (proj, nm)
            active.add(k)
            dep_idx[k] = "pending"
            dk = _DP.dep_keys(dict(x, project=proj))
            if dk:
                dmap[nm] = [[p, n] for p, n, _ in dk]
                hard_set = {(p, n) for p, n, a in dk if not a}
                any_only = [[p, n] for p, n, a in dk if a and (p, n) not in hard_set]
                if any_only:
                    any_map[nm] = any_only
        if jnames:
            lanes_in.append((proj, jnames, dmap, any_map, q.get("par") or 1))
    return set(_DP.dead_dep_closure(dep_idx, lanes_in, dep_where=active))


def simulate(now, snap, queues, focus, cut=None, horizon=None, pol=None, use=None, ends=None, dead=(), on_dep=None, gangs=None, first=None, card_cap=None, owner_extra=None, book=None, cuse=None, peer_runs=None, peer_wait=None, dead_deps=None):
    """推演：从 now 起按 admit 的规则一轮轮放行（place，与真放行同一份），在跑的到预计结束时腾出资源、队列接着取下一个，直到排完或超出 horizon（秒）。
    只模拟显存（各卡按估计值记账；借来的主机上有停不了的保活的卡不放，同真放行）、内存、CPU（按估计核数记账）、独占（留卡与回填）、tag 上限、截止前的准入与公平份额；
    缺本地文件、拷本地依赖（含共享盘慢时推迟）、内存闸门、对方超出预留这类此刻才有的原因不模拟。
    - snap：资源快照（Worker.snapshot；sim_snapshot 换成推演口径）；
    - queues：[{key, kind, project, allowed（能用的卡序号，None 不限）, since（队首开始等的时刻）, jobs [job_spec…], par（同时最多几行，缺省 1）,
      ext（算力池共享清单别的主机认领着的行各自的预计结束 [时刻或 None]，#581：par 是全池合计，它们跑完之前占着窗口，None 一直占着）, gpar（要卡的行只在这条在跑的少于它时排：兼容显式/瞬态门槛；None 不限）, gpar_until（瞬态 wpar / gpar 的恢复时刻：模拟时钟 t < gpar_until 时生效并在 gpar_until 唤醒，t >= gpar_until 自动解除恢复按 par 排；None 持久生效，#297）, par_lvl（该车道近 PAR_REFILL_S 达到过的并行行数，配合 card_cap 保留补位语义，#176、#308）}]，jobs 不含正在跑的；
      每条队列按清单顺序取窗口（同 next_jobs：还没排上的前 par − 在跑数 行），各行的请求 key 按 run_key（并行清单逐行一个，#147），车道按队列 key（快照 jobs 的 lane）；
    - card_cap：{gpu_uuid: 满载时的在跑非占位 GPU 任务基线数}（#308）：此刻因 UTIL_FULL 等非限流原因吃满的卡按容量动态约束并行清单要卡加行；
      同卡其他车道任务跑完使在跑数低于基线时自动恢复并行度与多卡解禁；None 不启用；
    - cut：(截止时刻, 没估时的放不放)：续租截止、约定归还前跑不完的不放（同 override_hit 的 deadline）；
    - pol：调度设置（缺省 POLICY）；use：开始时各项目的全量 GPU 用量（卡·时，不含本机在跑的），往后按半衰期衰减，再加上推演里跑的；
    - cuse / peer_runs / peer_wait（#797，可选）：人层竞争期起点用量（已含历史与 <= now 的本机/别机 c_spans，不含未来段）、别机在跑列表与此刻别机排队项目集合；
      给了 cuse 时与真放行零分叉：在每个离散事件区间动态判定全池竞争态，仅竞争期记人层账并在决策时刻预记未来段；未给时兼容单层 use 语义；
    - ends、dead：依赖查的各任务预计结束 {(项目, 任务): 时刻} 与跑失败了的（dep_end；forecast 汇的）。写了依赖的任务等依赖都满足才排，
      满足不了的（等的失败了、不知道何时跑完）那条队列停在它这里；占位任务排上后结束取 dep_end（依赖满足它就放行）；
    - gangs：成组的组（Worker.gsim）：成员放得下时先留资源（place），本机的成员都留好了、别的主机上的成员预计都到点（at）就一起开跑，
      还没到点的到点再看（同真放行的 gang_commit）；别的主机上有成员说不出何时能放行（at 为 None）的不留、排不上。first：成员最早何时放得下（{(请求 key, 任务): 时刻}，place 写）。
    - book（list，给了才记）：排上的各行的记账行（快照 jobs 的形状，acct_job 的结果加上 key、lane、name、project、t0、t1：excl、tag、hold、cpu、vram 都在），
      依次追加；共享清单积压推演的容量快照（shared_room）原样报这些行，不从展示用的结果拼字段。
    时长不明的任务（没估时也没有同类历史；占位任务等的条件不知道何时满足）排上后不知道何时结束（t1 为 None）：它那条队列停在它这里，
    要等它腾出资源的任务也排不上（不能当它 0 分钟就跑完，否则后面的全挤在同一刻）。
    - on_dep（forecast 给，dict）：排不上的队列里停在依赖上的记进去 {队列 key: 那一行的任务名}：写了依赖的行依赖满足不了或不知道何时满足，
      或前面的占位任务不知道何时放行（它的结束就是依赖何时满足），或成组的行同组还排不上（凑不齐、成环、别的主机上的成员说不出何时能放行：
      等的是同伴）。写成车道的 stuck_dep（plan_lanes），积压推演也按它认等着积压的本机行（shared_backlog，#183、#180）。
    返回 (排上的 [{key, lane（队列 key）, name, project, t0, t1, gpus, after（等到谁跑完才轮到它 [[项目, 任务]]）, gang（成组的组名）}], 排不上的 {队列 key: 原因})。"""
    horizon, pol, use0, ends, gangs = _C.FORECAST_S if horizon is None else horizon, pol or _C.POLICY, use or {}, dict(ends or {}), gangs or {}
    cuse0 = None if cuse is None else dict(cuse)
    pruns = list(peer_runs or ())
    pwait = set(peer_wait or ())
    S = sim_snapshot(snap, cut, gangs, first, owner_extra=owner_extra)
    dset = _sim_dead_deps(queues, ends, dead, dead_deps)
    out, freed, last, blocked, dead_blocked = [], [], {}, {}, {}
    gstuck = {}             # 队列 key → 停在它这里的成组的行（同组还排不上，place 的 gang_unk）：同依赖，记进 on_dep
    stuck_res = {}          # 队列 key → 最后一次是不是卡在资源上（等时长不明的任务腾资源时据此解释）
    put, since = {q["key"]: set() for q in queues}, {q["key"]: q["since"] for q in queues}   # 各队列已排上的行（下标）、开始等的时刻
    dead_idx = {q["key"]: {i for i, x in enumerate(q["jobs"]) if (q.get("par") or 1) > 1 and (q["project"], x["name"]) in dset} for q in queues}
    rows = [(y["project"], y["cards"], y["t0"], y["t1"]) for y in S["jobs"]]     # 推演里跑过的（含开始时在跑的）：算项目层全量用量
    sim_cacc = _S.DecayAcc(pol["hl"], now) if cuse0 is not None else None
    t = now
    prev_t = [now]
    prev_contended = [False]

    def cur_active_runs():
        return [(y["project"], y["cards"]) for y in S["jobs"] if not y["hold"] and y["project"] and y["cards"] > 0] + pruns

    def is_contended_at(cur_t, cur_reqs):
        # 复用 sched.contended_from + wait_gpu_projs 唯一实现，避免与真放行出现第二套竞争判定（#797）
        wp = _S.wait_gpu_projs(cur_reqs)
        if cur_t <= now + 1e-6 and pwait:
            wp |= pwait
        return _S.contended_from(pol, cur_active_runs(), wp, now=cur_t)

    def used():
        d = 0.5 ** ((t - now) / pol["hl"])
        u = {p: v * d for p, v in use0.items()}
        for p, v in _S.usage(rows, t, pol["hl"], default_min=_C.DEFAULT_CHARGE_MIN).items():
            u[p] = u.get(p, 0.0) + v
        return u

    def cused(cur_contended):
        d = 0.5 ** ((t - now) / pol["hl"])
        cu = {p: v * d for p, v in cuse0.items()}
        for p, v in sim_cacc.value(t).items():
            cu[p] = cu.get(p, 0.0) + v
        if cur_contended:
            # 复用唯一 usage_cuse 计算未来段预记（含无估时默认 DEFAULT_CHARGE_MIN 充电）
            fut = [(y["project"], y["cards"], max(y["t0"], t), y["t1"], [])
                   for y in S["jobs"] if not y["hold"] and y["project"] and y["cards"] > 0 and (y["t1"] is None or y["t1"] > t)]
            fut += [(row[0], row[1], max(row[2], t), row[3], [])
                    for row in pruns if len(row) >= 4 and row[0] and row[1] > 0 and (row[3] is None or row[3] > t)]
            if fut:
                cu = _S.usage_cuse(fut, t, pol["hl"], base=cu, contended=True, default_min=_C.DEFAULT_CHARGE_MIN)
        return cu

    ends_at = []            # 推演里排上的各个的预计结束（launch 依次记）：屏障的预约（smemo）按它判还作不作数
    smemo = {}              # 屏障 (key, 任务) → (预计最早放行时刻, 推它时已排上几个)

    def shadow(r):          # 屏障最早何时放行：从此刻的在跑的起，只排它一个（成组的按它自己最早何时放得下算）
        # 同 Slurm 回填的资源预约（#598）：推出来以后，之后排上的都在那个时刻之前结束（回填），时钟也还没过那个时刻，
        # 从现在再推一遍结果不变（在跑的只会按点结束、多排上的只占资源不腾资源，到那个时刻都已腾出），直接用；
        # 排上了结束晚于它或不知道何时结束的，才重推。推不出（None）的，多排上的只会更挤，仍推不出
        c = smemo.get((r["key"], r["name"]))
        if RESERVE_REUSE and c is not None and (c[0] is None or (t <= c[0] and all(e is not None and e <= c[0] for e in ends_at[c[1]:]))):
            return c[0]
        q = {"key": r["key"], "kind": r["kind"], "project": r["project"], "allowed": r["allowed"], "since": r["since"], "jobs": [dict(r, gang=None, lane=None)]}
        o, _ = simulate(t, S, [q], focus, cut, now + horizon - t, pol, ends=ends, dead=dead, owner_extra=owner_extra)
        u = o[0]["t0"] if o else None
        smemo[(r["key"], r["name"])] = (u, len(ends_at))
        return u

    push_box = [None]

    def launch(r, cs):
        d = dur_on(r, S, cs)                      # 按开跑时那几张卡上的 labmon 任务数（含自己）取时长（#67）
        e = {"key": r["key"], "lane": r["lane"], "_i": r["_i"], "name": r["name"], "project": r["project"], "t0": t, "gpus": [c["uuid"] for c in cs],
             "t1": _DP.dep_end(_DP.dep_keys(r), t, ends, dead) if r["hold"] and _DP.dep_keys(r) else t + d * 60 if d is not None else None,
             "after": [f for f in freed][:3] if t > r["since"] else [], **({"gang": r["gang"]} if r.get("gang") else {})}
        ends[(r["project"], r["name"])] = e["t1"]       # 同一遍里排在它后面、等它的任务就能看到
        S["jobs"].append(dict(e, **_S.acct_job(r, cs, t, e["t1"], S["cpu_cap"], _S.snap_ngpus(S)),
                              **({"cap_new": True} if r.get("cap_new") else {})))
        if book is not None:
            book.append(S["jobs"][-1])
        rows.append((r["project"], r["cards"], t, e["t1"]))
        out.append(e)
        ends_at.append(e["t1"])
        put[r["lane"]].add(r["_i"])
        if push_box[0] is not None and e["t1"] is not None:
            push_box[0](e["t1"])

    rest_box = [()]

    def check_dyn(cand, S_probe):
        if cand.get("gpar") and sum(1 for y in S_probe["jobs"] if (y.get("lane") or y["key"]) == (cand.get("lane") or cand["key"])) >= cand["gpar"]:
            return None
        eff_allowed, ok = card_cap_allowed(cand, S_probe, card_cap)
        if not ok:
            return None
        return dict(cand, allowed=eff_allowed) if eff_allowed != cand["allowed"] else cand

    def place_(r):
        if r.get("gpar") and r["ngpu"] > 0 and sum(1 for y in S["jobs"] if (y.get("lane") or y["key"]) == r["lane"]) >= r["gpar"]:
            return "并行清单的门槛此刻不给加要卡的行（卡吃满）", False   # forecast 的 gpar：逐行放行时按已排上的核，同一轮放了一行就到顶；不用卡的照排
        eff_allowed, ok = card_cap_allowed(r, S, card_cap)
        if not ok:
            return ("各卡已吃满，暂不新建并发车道" if r.get("cap_new") or (r.get("par") or 1) <= 1
                    else "并行清单的门槛此刻不给加要卡的行（卡吃满）"), False
        rx = dict(r, allowed=eff_allowed) if eff_allowed != r["allowed"] else r
        S["gpu_cpu_dyn"] = _S.gpu_dyn_reserve(S, rest_box[0], t, check=check_dyn) if _S.job_ngpu(r) == 0 else 0.0
        try:
            cs, why, res = _S.place(rx, S, t)
        finally:
            S["gpu_cpu_dyn"] = 0.0
        r["code"] = S["code"]                     # admit 按它认成组留下的（同 Worker.place）
        gstuck.pop(r["lane"], None)
        if cs is not None:
            return launch(r, cs)
        stuck_res[r["lane"]] = res
        if S["code"] == "gang_unk":
            gstuck[r["lane"]] = r
        return why, res

    def release_done(cur_t):
        nonlocal freed
        done = [y for y in S["jobs"] if y["t1"] is not None and y["t1"] <= cur_t]
        S["jobs"] = [y for y in S["jobs"] if not (y["t1"] is not None and y["t1"] <= cur_t)]
        freed = [[y["project"], y["name"]] for y in done if not y["hold"]]
        for y in done:
            lk = y.get("lane") or y["key"]
            if lk in since:
                since[lk] = cur_t

    first_tick = [True]

    def tick(cur_t, push):
        nonlocal t
        t = cur_t
        push_box[0] = push
        if first_tick[0]:
            first_tick[0] = False
        else:
            if cuse0 is not None and prev_contended[0] and t > prev_t[0]:
                pt = prev_t[0]
                for y in S["jobs"]:
                    if y["hold"] or not y["project"] or y["cards"] <= 0:
                        continue
                    e = t if y["t1"] is None else min(t, y["t1"])
                    if e > pt:
                        sim_cacc.add(y["project"], y["cards"], pt, e, t)
                for row in pruns:
                    p, n, a, b = row[:4]
                    if not p or n <= 0:
                        continue
                    s0 = max(pt, a)
                    e = t if b is None else min(t, b)
                    if e > s0:
                        sim_cacc.add(p, n, s0, e, t)
            release_done(t)
            prev_t[0] = t
        while True:
            busy, reqs = {}, []
            for y in S["jobs"]:
                busy[y.get("lane") or y["key"]] = busy.get(y.get("lane") or y["key"], 0) + 1
            for q in queues:
                k = q["key"]
                par_q = q.get("par") or 1
                gu = q.get("gpar_until")
                gactive = gu is None or t < gu
                eff_wpar = q.get("wpar") if gactive else None
                eff_gpar = q.get("gpar") if gactive else None
                has_live = len(put[k]) + len(dead_idx[k]) < len(q["jobs"])
                if gu is not None and t < gu and (q.get("wpar") or q.get("gpar")) and has_live:
                    push(gu)                      # 瞬态限流/暂缓加行在恢复点自动唤醒，避免把短期限流外推至全队列（#297）
                xb = sum(1 for e in q.get("ext") or () if e is None or e > t)     # 共享清单别的主机认领着、还没跑完的行占着全池 par（#581）
                if has_live:
                    for e in q.get("ext") or ():
                        if e is not None and e > t:
                            push(e)
                rem = [i for i in range(len(q["jobs"])) if i not in put[k]]
                win, first_dead = _Q.pick_window_indices(rem, q["jobs"], q["project"], par_q, (eff_wpar or par_q) - busy.get(k, 0) - xb, dset)   # 窗口（同 next_jobs，#870）
                if first_dead is not None and k not in dead_blocked:
                    dead_blocked[k] = dict(q["jobs"][first_dead], project=q["project"])
                if win:
                    blocked.pop(k, None)
                for i in win:
                    r = dict(q["jobs"][i], key=_Q.run_key(q, q["jobs"][i]["name"]), lane=k, _i=i, kind=q["kind"], project=q["project"], since=since[k], allowed=q["allowed"],
                             par=q.get("par") or 1, par_lvl=q.get("par_lvl") or 0, gpar=eff_gpar,
                             **({"cap_new": True} if q.get("cap_new") else {}))
                    r["charge"] = _S.charge_hours(r["cards"], r["dur"])
                    d = _DP.dep_end(_DP.dep_keys(r), since[k], ends, dead) if _DP.dep_keys(r) else None
                    if _DP.dep_keys(r) and d is None:     # 依赖满足不了或不知道何时满足：它占着窗口的这一格（串行清单就是停在它这里）
                        blocked.setdefault(k, r)
                    elif d is not None and d > t:     # 依赖还没满足：不参加这一轮，到时再看
                        push(d)
                    else:
                        if d is not None:             # 等依赖的时间不算排队（同真放行：依赖满足后才开始等，不覆盖已满足依赖的原起点）
                            since[k] = r["since"] = max(r["since"], d)
                        reqs.append(r)
            if cuse0 is not None:
                cur_contended = is_contended_at(t, reqs)
                rej = _S.admit(reqs, focus, pol, used(), t, place_, shadow,
                               before=lambda r, rest: rest_box.__setitem__(0, rest),
                               cuse=cused(cur_contended), contended=cur_contended)
            else:
                rej = _S.admit(reqs, focus, pol, used(), t, place_, shadow,
                               before=lambda r, rest: rest_box.__setitem__(0, rest))
            last.update({r["lane"]: why for r, why, _ in rej})
            # 成组：这一轮没重新留的（让位给屏障）放掉；本机的成员都留好了、别的主机上的预计都到点（at）了就一起开跑，没到点的到点再看（同 Worker.gang_commit）
            S["gholds"] = {k: h for k, h in S["gholds"].items() if h["seen"] >= t}
            for gk, g in sorted(gangs.items()):
                loc = sorted(g["local"])
                hs = [S["gholds"].get(k) for k, _ in loc]
                if not loc or any(h is None or h["name"] != n for h, (_, n) in zip(hs, loc)):
                    continue
                if g["at"] <= t:
                    for h in hs:
                        del S["gholds"][h["key"]]
                        launch(h["x"], h["cards"])
                else:
                    push(g["at"])
            if not any(len(put[q["key"]]) + len(dead_idx[q["key"]]) < len(q["jobs"]) for q in queues):
                return False
            # 开始时已超时的在跑任务（t1 <= now）或刚放行的 0 时长/已就绪占位任务（t1 <= t）：在当前时刻立刻释放并重排
            if not any(y["t1"] is not None and y["t1"] <= t for y in S["jobs"]):
                if cuse0 is not None:
                    prev_contended[0] = is_contended_at(t, [r for r, _, _ in rej])
                return True
            release_done(t)

    ev0 = [y["t1"] for y in S["jobs"] if y["t1"] is not None]
    if cuse0 is not None:
        ev0 += [row[3] for row in pruns if len(row) >= 4 and row[3] is not None and now < row[3] < now + horizon]
    hit_end = _P.event_clock(now, tick, ev0, now + horizon)
    never = {y.get("lane") or y["key"]: y for y in S["jobs"] if y["t1"] is None}       # 排上了但不知道何时结束的：它那条队列的后面排不上
    unknown = "、".join(y["name"] for y in never.values() if not y["hold"])
    stuck = {}
    for q in queues:
        if len(put[q["key"]]) >= len(q["jobs"]):
            continue
        k = q["key"]
        y, b, g = never.get(k), blocked.get(k) or dead_blocked.get(k), gstuck.get(k)
        fallback = ("等 %s 腾出资源，它不知道要跑多久" % unknown if unknown and stuck_res.get(k)
                    else "推演到 %d 天后还没轮到" % (horizon / 86400) if hit_end
                    else "一直排不上，" + last.get(k, "原因不明"))
        stuck[k] = _stuck_reason(k, y, b, g, on_dep, b["project"] if b else q["project"], _DP.dep_keys(b) if b else (),
                                 ext_unk=(None in (q.get("ext") or ()) and not put[k]), fallback=fallback)
    return out, stuck


def dur_on(r, S, cs):
    """一行开跑时的预计时长（分钟，不知道为 None）：有 durk 时按选中那几张卡上 labmon 的任务数（含自己）取（#67），没有用 dur。
    simulate 的 launch 与积压推演（backlog_sched）共用。"""
    d = r["dur"]
    if r.get("durk") and cs and not r["hold"]:
        k = sum(1 + sum(1 for y in S["jobs"] if not y["hold"] and c["uuid"] in y["gpus"]) for c in cs) / len(cs)
        d = (r["durk"](k) or {}).get("min")
    return d


ROOM_JOB = ("t0", "t1", "name", "gpus", "vram", "ram", "cpu", "ngpu", "excl", "tag", "hold", "idle", "wait")   # shared_room 的 jobs 每行的各项（顺序即下标）


def shared_room(S, done, now, cut=None, wait=None, nrun=None):
    """这台给算力池共享清单积压推演的容量快照（#671 PR2；写进状态 shared_room）：准入核心 place 要读的快照字段原样报，
    本机 plan 的记账行逐行报、不合并，积压推演机拼回快照（_RoomHost）后交给 place 判，和本机 simulate 在同一时刻看到的是同一份。
    只从本机这一轮的推演里取，不另推。S 是 sim_snapshot 换过的快照（推演口径：卡的上限已扣 labmon 之外的与给对方留的），
    done 是本机 plan 的记账行（快照 jobs 的形状：开始时在跑的加 simulate 的 book；不含积压），一行不少；
    nrun（#798，可选）：done 中前 nrun 行为此刻真正在跑的任务（不含私有队列未来 book 行），输出 nrun 为其中实际写入 jobs 的行数（供单点预约排空精确取在跑任务）；
    wait {(项目, 任务): [[项目, 任务]…]}：本机 plan 里直接或隔几层 after= 积压的行在等哪几条积压（ForecastMixin.shared_backlog 算）：
    - cards [[卡序号, 显存上限 MB, 空闲 MB, 标记]]：标记 m 是 MPS 卡，o 不放（owner：停不了的保活或对方持续超出预留，k 另标是停不了的保活），
      u 外部占卡暂停放行（unacct），x 有外部活跃占卡（unacct_info：允许共用卡时不暂停放行，整机独占照样当对方在用）；
    - ng、cap、cpu：卡数、CPU 记账上限、labmon 全停时还能给的核（cpu_room；读不到配额为 null）；mem [room, margin, limit]（读不到为 null）；tags、os、cut（截止 [时刻, 没估时的放不放]）；
    - jobs：还没跑完的各行，每行按 ROOM_JOB 的顺序（卡按序号，显存与卡一一对应，MB；idle 是 common.idle_job 认的不占资源的监督进程；
      wait 是这一行在等的积压 [[项目, 任务]…]，积压推演只在放这几条时不算它占着，见 _RoomHost.at）。
      占位任务不占显存、内存、核的不报（place 只看占位任务的这几项）。数值原样报、不取整：place 按它们比大小，取整会在边界上改判。"""
    idx = {c["uuid"]: c["i"] for c in S["cards"]}
    owner, unacct, busy = set(S.get("owner") or ()), set(S.get("unacct") or ()), set(S.get("unacct_info") or ())
    flag = lambda c: (("m" if c.get("backend") == "mps" else "") + ("o" if c["uuid"] in owner else "") + ("k" if c["uuid"] in owner and c.get("ka") else "")
                      + ("u" if c["uuid"] in unacct else "") + ("x" if c["uuid"] in busy else ""))
    jobs, kept_run = [], 0
    for pos_i, y in enumerate(done):
        g = [u for u in y.get("gpus") or () if u in idx]
        vr = [(y.get("vram") or {}).get(u, 0.0) for u in g]
        if (y.get("t1") is not None and y["t1"] <= now) or (y.get("hold") and not any(vr) and not y.get("ram") and not y.get("cpu")):
            continue
        jobs.append([y.get("t0"), y.get("t1"), y["name"], [idx[u] for u in g], vr, y.get("ram") or 0.0, y.get("cpu") or 0.0,
                     _S.job_ngpu(y), y.get("excl"), y.get("tag"), 1 if y.get("hold") else 0, 1 if _C.idle_job(y) else 0,
                     (wait or {}).get((y.get("project"), y["name"])) or []])
        if nrun is None or pos_i < nrun:
            kept_run += 1
    hw_vram = (min((c.get("hw_total") or c.get("total") or 0.0) for c in S["cards"]) / 1024.0) if S["cards"] else None
    plan_runs = ([[y["project"], float(y["cards"]), y.get("t0"), y.get("t1")]
                  for y in done[nrun:]
                  if not y.get("hold") and y.get("project") and (y.get("cards") or 0.0) > 0
                  and (y.get("t1") is None or y["t1"] > now)]
                 if nrun is not None else [])
    return {"cards": [[c["i"], _S._card_cap(c), c["free"], flag(c)] for c in S["cards"]], "ng": _S.snap_ngpus(S),
            **({"hw_vram": hw_vram} if hw_vram else {}),
            "cap": S.get("cpu_cap"), "cpu": S.get("cpu_room"), "mem": None if S.get("room") is None else [S["room"], S["margin"], S.get("limit")],
            "tags": dict(S.get("tags") or {}), "os": S.get("os"), "jobs": jobs, "nrun": kept_run,
            **({"plan_runs": plan_runs} if plan_runs else {}), **({"cut": [cut[0], bool(cut[1])]} if cut else {})}


def room_key(v):
    """shared_room 的快照取粗（积压推演机的 plan_key 用：别的消费者报的变了才重推）：时刻按分、内存与核按整数、显存按 256 MB，
    在跑的行记账随实测小幅抖动不让推演机每轮重推。"""
    if not v:
        return None
    m = lambda t: None if t is None else round(t / 60)
    rows = [(m(r[0]), m(r[1]), r[2], tuple(r[3]), tuple(round(x / 256) for x in r[4]), round(r[5]), round(r[6])) + tuple(r[7:]) for r in v.get("jobs") or ()]
    pr = [(r[0], round(r[1], 3), m(r[2]), m(r[3])) for r in v.get("plan_runs") or ()]
    return json.dumps(dict(v, jobs=rows, cut=v.get("cut") and [m(v["cut"][0]), v["cut"][1]],
                           **({"plan_runs": pr} if "plan_runs" in v else {})), sort_keys=True)


class _RoomHost:
    """积压推演里的一台消费者：shared_room 拼回的快照（形状同 Worker.snapshot，字段见 sched._place）。本机 plan 的各行原样当在跑的，
    积压排上的按 acct_job 记账加进来；放不放得下全由 place 判（place 方法），这里不写放行规则。"""

    def __init__(self, v):
        cards = v.get("cards") or ()
        mem = v.get("mem")
        self.S = {"cards": [{"i": i, "uuid": "c%d" % i, "total": float(tot), "free": float(fr), "keep": 0.0, "other": 0.0, "ka": "k" in f,
                             "backend": "mps" if "m" in f else None} for i, tot, fr, f in cards],
                  "ngpus": v.get("ng"), "os": v.get("os"), "room": mem and mem[0], "margin": mem[1] if mem else 0.0, "limit": mem and mem[2],
                  "cpu_cap": v.get("cap"), "cpu_room": v.get("cpu"), "jobs": [], "ext": [], "gp": [], "cpu": None, "tags": dict(v.get("tags") or {}),
                  "holds": {}, "owner": {"c%d" % i for i, _, _, f in cards if "o" in f}, "unacct": {"c%d" % i for i, _, _, f in cards if "u" in f},
                  "unacct_info": {"c%d" % i: {"busy": True} for i, _, _, f in cards if "x" in f}, "who": "对方", "kept": False,
                  "cut": tuple(v["cut"]) if v.get("cut") else None, "brief": True, "gangs": {}, "gfirst": {}, "gholds": {}}
        self.own, self.waiters = [], {}      # waiters {(项目, 积压任务): (在等它的本机行下标…)}
        hw = v.get("hw_vram")
        self.hw_vram = (float(hw) if isinstance(hw, (int, float)) and not isinstance(hw, bool) and hw > 0
                        else (min((c.get("total") or 0.0) for c in self.S["cards"]) / 1024.0 if self.S["cards"] else None))
        self.nrun = v.get("nrun") if isinstance(v.get("nrun"), int) and not isinstance(v.get("nrun"), bool) and v.get("nrun") >= 0 else None
        for n, r in enumerate(v.get("jobs") or ()):
            y = dict(zip(ROOM_JOB, r))
            gs = ["c%d" % i for i in y["gpus"]]
            self.own.append(dict(y, key="_room%d" % n, lane=None, project=None, gpus=gs, vram=dict(zip(gs, y["vram"])), hold=bool(y["hold"]),
                                 use={"cores": 0.0} if y["idle"] else {}, cards=0.0))
            for p, w in y.get("wait") or ():
                self.waiters[(p, w)] = self.waiters.get((p, w), ()) + (n,)
        self.jobs, self.ver, self.memo, self.why, self.firm = [], 0, {}, None, True

    def times(self):
        """本机 plan 的各行何时跑完：积压推演的事件（这台此后只在这些时刻腾出资源）。"""
        return [y["t1"] for y in self.own if y["t1"] is not None]

    def skip(self, x):
        """放积压行 x 时不算占用的本机 plan 行（下标）：它们（直接或隔几层 after=）在等 x，本来就要 x 跑完才开跑；
        算进去就成了依赖反馈，几遍推演越推越晚（Codex 审查 P2）。对别的积压行它们照常占着（第四次复盘）。"""
        return self.waiters.get((x.get("project"), x.get("name")), ())

    def at(self, t, end=None, x=None):
        """t 起跑、end 前跑完（None 为不知道何时跑完）的一行（积压行 x）眼里的快照：与这段时间有重叠的行都当在跑的（本机 plan 的与积压已排上的），
        在等 x 的本机行除外（skip）。本机 plan 里还没开跑、在 end 之前开跑的行同样占着（同 Slurm 回填：插空的不能挡住已排的行开跑）。"""
        S, sk = self.S, set(self.skip(x)) if x is not None else ()
        S["jobs"] = [y for y in [y for n, y in enumerate(self.own) if n not in sk] + self.jobs
                     if (y["t1"] is None or y["t1"] > t) and (end is None or y["t0"] is None or y["t0"] < end)]
        S["holds"], S["gholds"] = {}, {}     # 留卡与屏障回填不推（docs/worker.md「积压推演不建模的约束」）
        return S

    def place(self, x, t, end=None):
        """x 此刻在这台放不放得下（准入核心 place 判）：返回 (快照, 卡, 预计结束) 或 None（原因记在 why）。end 是已定的结束（写了依赖的占位任务）；
        否则按 dur_on 取时长，跑的这段与本机 plan 的哪几行重叠就看哪几行：先按估计时长看，开跑时同卡任务多、时长变长的再按新的结束看一次（只会变宽，有限步收住）。
        firm：放不下是不是按估计时长那一次判的（往后到这台腾出资源之前只会更挤，backlog_sched 才缓存它；按变长后的结束才放不下的，晚一点开跑可能换一种放法）。"""
        e = end if end is not None else None if x["dur"] is None else t + x["dur"] * 60
        self.firm = True
        while True:
            S = self.at(t, e, x)
            cs, why, _ = _S.place(x, S, t)
            if cs is None:
                self.why = why
                return None
            self.firm = False
            if end is not None:
                return S, cs, end
            d = dur_on(x, S, cs)
            t1 = None if d is None else t + d * 60
            if e is None or (t1 is not None and t1 <= e):
                return S, cs, t1
            e = t1

    def until(self, t):
        """t 之后这台第一次腾出资源的时刻（没有为无穷）：放不下的行到那时再试。"""
        return min((u for u in self.times() + [y["t1"] for y in self.jobs if y["t1"] is not None] if u > t), default=float("inf"))


def host_can_hold(st, pid, project, list_pk=None, name=None):
    """共有算力池/域单点预约排空（#798）的候选主机资格唯一判定：
    主机状态 st 健康且正在消费来源 pid 下项目 project 的共享清单、已报 shared_room，无满盘闸门（disk_gate）、
    内存闸门（gate）、借用整机退让（guest.block）或挡住该项目的持久临时指令（drain / pause / guest target），
    且该清单与该行在 st 上未被整条阻塞或行级前置条件挡住（shared_lists.drain / !take、waiting 的 miss / held / dep / elsewhere）时返回 True。"""
    if not isinstance(st, dict) or not st.get("shared_room"):
        return False
    if not _P.consumes(st, pid, project) or _C.SHARED_CAP not in (st.get("caps") or ()):
        return False
    if (st.get("disk_gate") or {}).get("on") or (st.get("gate") or {}).get("on"):
        return False
    if (st.get("guest") or {}).get("block"):
        return False
    for o in st.get("overrides") or ():
        if not isinstance(o, dict):
            continue
        k = o.get("kind")
        if k == "drain":
            return False
        if k == "pause" and o.get("target") == project:
            return False
        if k == "guest":
            ps = [x for x in (o.get("target") or "").split(",") if x]
            if ps and project not in ps:
                return False
    if list_pk:
        for sl in st.get("shared_lists") or ():
            if isinstance(sl, dict) and sl.get("pool") == pid and _P.path_key(_P.list_path(sl.get("root"), sl.get("jobs"))) == list_pk:
                if sl.get("drain") or (not sl.get("take") and not sl.get("empty")):
                    return False
                break
        for w in st.get("waiting") or ():
            if not isinstance(w, dict) or w.get("kind", "queue") != "queue":
                continue
            if not (w.get("root") and w.get("queue")):
                continue
            if _P.path_key(_P.list_path(w.get("root"), w.get("queue"))) != list_pk:
                continue
            wn = w.get("name")
            if wn is None:
                return False
            if name is not None and wn == name and (w.get("miss") or w.get("held") or w.get("dep") or w.get("elsewhere")):
                return False
    return True


def room_run_snap(st, t_ref):
    """将 peer 状态 st 还原为仅含此刻在跑任务与外部实况的 place 快照（#798）：
    复用 _RoomHost(shared_room)，按 nrun（旧版 worker 缺 nrun 时按 t0 <= t_ref + 1）剔除私有队列未来 plan 行，
    并补入 st.gpu_procs（外部进程与停不了的保活）、st.room.other_cpu 与 st.external，使 intruders 判定与真放行 100% 等价。"""
    view = st.get("shared_room")
    if not isinstance(view, dict):
        return None
    H = _RoomHost(view)
    if H.nrun is not None:
        raw_jobs = H.own[:H.nrun]
    else:
        raw_jobs = [y for y in H.own if y["t0"] is None or y["t0"] <= t_ref + 1.0]
    jobs = [y for y in raw_jobs if y["t1"] is None or y["t1"] > t_ref]
    uid_to_c = {}
    for g in (st.get("info") or {}).get("gpus") or ():
        if isinstance(g, dict) and g.get("uuid") and g.get("i") is not None:
            uid_to_c[g["uuid"]] = "c%d" % g["i"]
    ka_stuck = bool((st.get("keepalive") or {}).get("stuck"))
    gp = []
    for g in st.get("gpu_procs") or ():
        if not isinstance(g, dict):
            continue
        ow = g.get("owner")
        if ow == "other" or (ka_stuck and ow == "keepalive"):
            gp.append(dict(g, uuid=uid_to_c.get(g.get("uuid"), g.get("uuid")), _j=None))
    ext = []
    for e in st.get("external") or ():
        if not isinstance(e, dict):
            continue
        ext.append(dict(e, gpus=[uid_to_c.get(u, u) for u in (e.get("gpus") or ())], hold=bool(e.get("hold"))))
    other_cpu = (st.get("room") or {}).get("other_cpu")
    return dict(H.S, jobs=jobs, ext=ext, gp=gp, cpu=other_cpu, holds={}, gholds={}, brief=True)


def host_ready_wait(S_run, x, t_ref):
    """计算一台主机在仅含此刻在跑任务的快照 S_run 下，自其自身时钟参考时刻 t_ref 起预计最早何时能满足任务 x（#798）：
    完全复用唯一准入核心 sched._place，仅遍历当前在跑任务的已知结束事件点（至多 J+1 步）。
    返回：
    - (0, wait_s)：已知预计等待秒数（wait_s >= 0.0，0.0 表示此刻立即可放行）；
    - (1, unk_n)：硬件、外部条件与已知任务截止约束（cut）均满足、仅被 unk_n 个未知时长（t1 is None）在跑任务挡住；
    - None：本机硬件放不下（nofit_*）、外部进程占着（*_theirs / ext_gpu）、无卡、超推演视界或腾空前已过截止（cut）。"""
    if not S_run:
        return None
    x_probe = dict(x, allowed=None, no_hold=None, hold_eta=None)
    cur_jobs = [y for y in (S_run.get("jobs") or ()) if y["t1"] is None or y["t1"] > t_ref]
    S0 = dict(S_run, jobs=list(cur_jobs), holds={}, gholds={}, brief=True)
    cs, _, res = _S.place(x_probe, S0, t_ref)
    if cs is not None:
        return (0, 0.0)
    if not res and S0.get("code") != "tag":
        return None
    unk = [y for y in cur_jobs if y["t1"] is None and not y.get("hold") and not _C.idle_job(y)]
    if x_probe.get("excl") == "host":
        active = [y for y in cur_jobs if not y.get("hold") and not _C.idle_job(y)]
        if active:
            t_known = max((y["t1"] for y in active if y["t1"] is not None), default=t_ref)
            if t_known < t_ref:
                t_known = t_ref
            if t_known - t_ref > _C.FORECAST_S:
                return None
            if not unk:
                rem = [y for y in cur_jobs if y["t1"] is None or y["t1"] > t_known]
                Si = dict(S_run, jobs=rem, holds={}, gholds={}, brief=True)
                cs, _, _ = _S.place(x_probe, Si, t_known)
                if cs is not None:
                    return (0, float(t_known - t_ref))
                if Si.get("code") == "cut" or not rem:
                    return None
            else:
                # 未知与已知混跑：保留已知活跃任务最早腾空时刻 t_known 校验截止与外部约束，避免过截止主机误入未知档
                rem_k = [y for y in cur_jobs if y["t1"] is not None and y["t1"] > t_known]
                Se = dict(S_run, jobs=rem_k, holds={}, gholds={}, brief=True)
                cs, _, _ = _S.place(x_probe, Se, t_known)
                if cs is not None:
                    return (1, len(unk))
                if Se.get("code") == "cut" or not rem_k:
                    return None
    times = sorted({y["t1"] for y in cur_jobs if y["t1"] is not None and y["t1"] > t_ref})
    for ev_t in times:
        if ev_t - t_ref > _C.FORECAST_S:
            break
        rem = [y for y in cur_jobs if y["t1"] is None or y["t1"] > ev_t]
        Si = dict(S_run, jobs=rem, holds={}, gholds={}, brief=True)
        cs, _, _ = _S.place(x_probe, Si, ev_t)
        if cs is not None:
            return (0, float(ev_t - t_ref))
        if Si.get("code") == "cut":
            break
    if unk:
        # 乐观假设未知时长任务先结束，但保留全部已知在跑任务及其最早腾空时刻与截止约束（cut）
        known_only = [y for y in cur_jobs if y["t1"] is not None]
        for ev_t in [t_ref] + [u for u in times if u - t_ref <= _C.FORECAST_S]:
            rem_k = [y for y in known_only if y["t1"] > ev_t]
            Se = dict(S_run, jobs=rem_k, holds={}, gholds={}, brief=True)
            cs, _, _ = _S.place(x_probe, Se, ev_t)
            if cs is not None:
                return (1, len(unk))
            if Se.get("code") == "cut":
                break
    return None


SPEC_ID = ("name", "deps", "deps_any", "durk")   # job_spec 里不进 spec_key 的：身份、依赖（积压推演另判）与开跑后才用的时长函数（dur_on）


def spec_key(r):
    """积压推演里“同一类行”的键（job_spec 的一行）：除 SPEC_ID 外 job_spec 的全部字段，job_spec 加了字段自动跟上，不手列 place 看哪些。
    backlog_sched 的放不下缓存（同一类的在一台放不下，到那台下一次变之前不再问 place）与 backlog_next 的去重都按它。"""
    return tuple((f, tuple(v) if isinstance(v, list) else v) for f, v in sorted(r.items()) if f not in SPEC_ID)


def backlog_sched(now, lists, views, ends=None, dead=(), horizon=None, on_dep=None,
                  pol=None, focus=None, use=None, cuse=None, peer_runs=None, peer_wait=None, dead_deps=None):
    """算力池共享清单还没认领的行（积压，#671 PR2；#799 接入公平份额与人员权重）在各消费者上何时开跑、何时跑完：积压推演机（pure.backlog_host 挑的那台）调，
    结果进它的 plan（项目页排队行的预计时刻、别的主机 after= 它们的依赖），只是展示与依赖用的估计，不驱动任何挪动。
    多消费者的列表调度（Graham list scheduling），按离散事件推进（pure.event_clock，同 simulate）：在哪台、哪几张卡放得下由准入核心 place 判
    （各台 shared_room 报的快照与本机 plan 的记账行原样拼回，_RoomHost），不另写放行规则；最早能放下的那台领下一行，到这一行预计跑完再空出来；
    同 Slurm 的分区队列与回填：行不预先绑到哪台，谁先空出谁领，回填只用来估时刻，不搬已排的行。
    同一时刻多条清单竞争时严格复用 sched.fair_key / pure.person_use / sched.contended_from / sched.usage_cuse / sched.charge_hours / sched.starve_s：
    按人合并（pol["own"]）并按人员权重（pol["pw"]）与竞争期人层用量（cuse，传入时启用，未传退化为单层 use）排序，防止同人提交多条清单在推演里拿多倍槽位；
    同人项目间按 focus 与项目层全量用量 ÷ 项目权重排，等满 starve_s(pol) 的非占位行防饿死排前。
    - lists：[{key（队列 key）, project, par（全池合计）, since（队首开始等的时刻）, jobs [job_spec…，清单顺序，只含还没认领的],
      run [(项目, 任务, 预计结束或 None)…：全池已认领在跑的，本机的与别处认领着的；None 不知道何时跑完，一直占着 par], hosts [领这条清单的主机]}]；
      views {主机: shared_room}（各消费者状态 shared_room，本机取这一轮的）：几条清单在同一台上的行与那台本机 plan 的行记进同一份快照，
      显存、内存、CPU（含 GPU 保底核）、GPU 与整机独占、MPS、tag 都照 place 按行记账；一行跑的这段与本机 plan 的哪几行重叠就看哪几行（_RoomHost.at）；
    - pol / focus / use / cuse / peer_runs / peer_wait（#799，可选，口径与 simulate 完全一致）：
      pol 为调度设置（缺省 POLICY）；use 为 now 时刻历史已结束的项目层全量 GPU 用量（不含 peer_runs，peer_runs 随推演时钟精确积分并在结束时归档）；
      cuse 为 now 时刻人层竞争期过去段用量（不含未来段）；peer_runs 为 now 时刻全池已知在跑非占位 GPU 任务列表；peer_wait 为此刻别机排队要卡项目集合；
    - 窗口同 simulate 与认领：清单顺序里还没排上的前 par − 在跑数 行；写了依赖的等依赖满足（ends、dead 同 simulate，排上的随时记进 ends），
      依赖还没满足的占着窗口的那一格；占位任务同样要有领它的台（经 place，不占卡），结束取依赖满足的时刻；
    - 时长按推演机自己的估计，开跑时按同卡的任务数取（dur_on，同 simulate）；
    - 成组的行（gang=，交给算力池的清单本来不收，pool_refuse）不排：同组凑不齐时真放行也不放，占着窗口、写原因。
    on_dep（同 simulate）：排不上的停在依赖上的记 {队列 key: 那一行}。
    返回 (排上的 [{key, lane, name, project, t0, t1, gpus [], after}], 排不上的 {队列 key: 原因})。"""
    horizon = _C.FORECAST_S if horizon is None else horizon
    pol = pol or _C.POLICY
    focus = set(focus or ())
    use0 = dict(use or {})
    cuse0 = None if cuse is None else dict(cuse)
    sim_uacc = _S.DecayAcc(pol["hl"], now)
    sim_cacc = _S.DecayAcc(pol["hl"], now) if cuse0 is not None else None
    active_peer = []
    sc = pol.get("pool_hosts")
    sc_set = None if sc is None else set(sc)
    all_peer = list(peer_runs or ())
    for h, v in views.items():
        if not v or (sc_set is not None and h not in sc_set):
            continue
        for row in v.get("plan_runs") or ():
            if isinstance(row, (list, tuple)) and len(row) >= 4 and row[0] and row[1] > 0:
                all_peer.append((row[0], row[1], row[2], row[3], []))
    for row in all_peer:
        if not (isinstance(row, (list, tuple)) and len(row) >= 4 and row[0] and row[1] > 0):
            continue
        if row[3] is not None and row[3] <= now:
            sim_uacc.add(row[0], row[1], row[2], row[3], now)
        else:
            active_peer.append(row)
    pwait = set(peer_wait or ())
    sv = _S.starve_s(pol)
    ends, out = dict(ends or {}), []
    dset = _sim_dead_deps(lists, ends, dead, dead_deps)
    H = {h: _RoomHost(v) for h, v in views.items() if v}
    ev = [u for x in H.values() for u in x.times()]
    ev += [row[2] for row in active_peer if row[2] is not None and now < row[2] < now + horizon]
    ev += [row[3] for row in active_peer if row[3] is not None and now < row[3] < now + horizon]
    st = []
    for L in sorted(lists, key=lambda L: (L["since"], L["key"])):
        run = [list(x) for x in L.get("run") or ()]
        ev += [x[2] for x in run]
        par_l = L.get("par") or 1
        dead_i = {i for i, x in enumerate(L["jobs"]) if par_l > 1 and (L["project"], x["name"]) in dset}
        st.append({"L": L, "hosts": [h for h in sorted(L.get("hosts") or ()) if h in H], "run": run, "left": list(range(len(L["jobs"]))),
                   "dead_i": dead_i, "dead_blocked": None,
                   "since": L["since"], "blocked": None, "gang": None, "never": None, "why": None,
                   "dk": [_DP.dep_keys(dict(x, project=L["project"])) for x in L["jobs"]], "sk": [spec_key(x) for x in L["jobs"]]})

    active_sim = []
    first_tick = [True]
    prev_t = [now]
    prev_contended = [False]

    def cur_active_runs(cur_t):
        return ([(p, n) for p, n, a, b in active_sim if a <= cur_t and (b is None or b > cur_t)]
                + [(row[0], row[1]) for row in active_peer if row[2] <= cur_t and (row[3] is None or row[3] > cur_t)])

    def is_contended_at(cur_t, cur_cands):
        # 复用 sched.contended_from + wait_gpu_projs 唯一实现，并在 t == now 时统一合入 peer_wait
        wp = _S.wait_gpu_projs(cur_cands)
        if cur_t <= now + 1e-6 and pwait:
            wp |= pwait
        return _S.contended_from(pol, cur_active_runs(cur_t), wp, now=cur_t)

    def fit(s, x, t, k, end=None):
        """x 此刻在哪台、哪几张卡放得下（经 _RoomHost.place 问准入核心 place）：按台的先后（主机 id）问，只问领这条清单的台（hosts）；
        放不下的同一类行（spec_key 为 k，且那台不算占用的本机行 skip 相同）到那台下一次腾出资源之前不再问。占位任务同样走这里：没有台领就不排出时刻。
        返回 (台, 快照, 卡, 预计结束) 或 None。"""
        for h in s["hosts"]:
            V = H[h]
            mk = (k, V.skip(x))
            m = V.memo.get(mk)
            if m and m[0] == V.ver and t < m[1]:
                continue
            got = V.place(x, t, end)
            if got is not None:
                return (h, V) + got
            if V.firm:
                V.memo[mk] = (V.ver, V.until(t))
            s["why"] = V.why
        return None

    def collect_cands(t, push):
        """收集时刻 t 各清单窗口内依赖已满足、非成组的就绪候选行（所有消费者均被暂停/挡住的清单不参与竞争态）。"""
        cands = []
        for s in st:
            if not s["left"] or not s["hosts"]:
                continue
            L = s["L"]
            par_l = L.get("par") or 1
            nrun = sum(1 for x in s["run"] if x[2] is None or x[2] > t)
            win, first_dead = _Q.pick_window_indices(s["left"], L["jobs"], L["project"], par_l, par_l - nrun, dset)
            if first_dead is not None and s["dead_blocked"] is None:
                s["dead_blocked"] = first_dead
            if win:
                s["blocked"] = s["gang"] = None
            for i in win:
                r, dk = L["jobs"][i], s["dk"][i]
                d = _DP.dep_end(dk, s["since"], ends, dead) if dk else None
                if dk and d is None:              # 依赖满足不了或不知道何时满足：占着窗口的这一格
                    s["blocked"] = i if s["blocked"] is None else s["blocked"]
                    continue
                if r.get("gang"):                 # 成组的行不排（同组凑不齐真放行也不放）：占着窗口的这一格
                    s["gang"] = i if s["gang"] is None else s["gang"]
                    continue
                if d is not None and d > t:
                    push(d)
                    continue
                eff_since = max(s["since"], d) if d is not None else s["since"]
                cands.append({"s": s, "i": i, "r": r, "d": d, "dk": dk, "project": L["project"], "name": r["name"],
                              "hold": r["hold"], "ngpu": r["ngpu"], "excl": r["excl"], "since": eff_since, "lkey": L["key"]})
        return cands

    def tick(t, push):
        if first_tick[0]:
            first_tick[0] = False
        else:
            pt = prev_t[0]
            if cuse0 is not None and prev_contended[0] and t > pt:
                for p, n, a, b in active_sim:
                    s0 = max(pt, a)
                    e = t if b is None else min(t, b)
                    if e > s0:
                        sim_cacc.add(p, n, s0, e, t)
                for row in active_peer:
                    p, n, a, b = row[:4]
                    s0 = max(pt, a)
                    e = t if b is None else min(t, b)
                    if e > s0:
                        sim_cacc.add(p, n, s0, e, t)
            keep_sim = []
            for row in active_sim:
                p, n, a, b = row
                if b is not None and b <= t:
                    sim_uacc.add(p, n, a, b, t)
                else:
                    keep_sim.append(row)
            active_sim[:] = keep_sim
            keep_peer = []
            for row in active_peer:
                p, n, a, b = row[:4]
                if b is not None and b <= t:
                    sim_uacc.add(p, n, a, b, t)
                else:
                    keep_peer.append(row)
            active_peer[:] = keep_peer
            for s in st:
                if any(x[2] is not None and pt < x[2] <= t for x in s["run"]):
                    s["since"] = max(s["since"], t)
            prev_t[0] = t

        cands = collect_cands(t, push)
        if not cands:
            if cuse0 is not None:
                prev_contended[0] = is_contended_at(t, ())
            return any(any(i not in s["dead_i"] for i in s["left"]) for s in st)

        d_fac = 0.5 ** ((t - now) / pol["hl"])
        u = {p: v * d_fac for p, v in use0.items()}
        for p, v in sim_uacc.value(t).items():
            u[p] = u.get(p, 0.0) + v
        started = [row for row in active_sim if row[2] <= t] + [row for row in active_peer if row[2] <= t]
        if started:
            u = _S.usage(started, t, pol["hl"], base=u, default_min=_C.DEFAULT_CHARGE_MIN)

        if cuse0 is not None:
            cur_contended = is_contended_at(t, cands)
            cu = {p: v * d_fac for p, v in cuse0.items()}
            for p, v in sim_cacc.value(t).items():
                cu[p] = cu.get(p, 0.0) + v
            if cur_contended:
                fut = [(p, n, t, b, []) for p, n, a, b in active_sim if a <= t and (b is None or b > t)]
                fut += [(row[0], row[1], t, row[3], []) for row in active_peer if row[2] <= t and (row[3] is None or row[3] > t)]
                if fut:
                    cu = _S.usage_cuse(fut, t, pol["hl"], base=cu, contended=True, default_min=_C.DEFAULT_CHARGE_MIN)
        else:
            cur_contended, cu = False, None

        tried = set()
        tot = None
        while True:
            avail = [c for c in cands if (c["lkey"], c["i"]) not in tried]
            if not avail:
                break
            if tot is None:
                tot = _P.person_use(pol, cu if cu is not None else u)
            best = min(avail, key=lambda c: (not ((not c["hold"]) and (t - c["since"] >= sv)),
                                             _S.fair_key(c, focus, pol, u, tot), c["lkey"], c["i"]))
            s, i, r, d, dk = best["s"], best["i"], best["r"], best["d"], best["dk"]
            L = s["L"]
            x = dict(r, key=_Q.run_key(L, r["name"]), lane=L["key"], project=L["project"], allowed=None)
            got = fit(s, x, t, s["sk"][i], max(t, d) if r["hold"] and dk else None)   # 写了依赖的占位任务依赖满足就放行（同 simulate 的 launch）
            if got is None:
                tried.add((best["lkey"], i))
                continue
            h_id, V, S, cs, t1 = got
            cards_on = 0.0 if r["hold"] else _S.card_share(r["ngpu"], r["vram"], r["excl"], V.hw_vram, _S.snap_ngpus(S))
            V.jobs.append(_S.acct_job(dict(x, cards=cards_on), cs, t, t1, S["cpu_cap"], _S.snap_ngpus(S)))
            V.ver += 1
            push(t1)
            gone = [[p, n] for p, n, e in s["run"] if e == t] if t > L["since"] else []
            out.append({"key": x["key"], "lane": L["key"], "name": r["name"], "project": L["project"], "t0": t, "t1": t1,
                        "gpus": [], "host": h_id, "gpu_n": 0 if r["hold"] else r["ngpu"], "excl": r["excl"], "after": gone[:3]})
            ends[(L["project"], r["name"])] = t1
            if t1 is None and s["never"] is None:
                s["never"] = r
            s["run"].append([L["project"], r["name"], t1])
            s["left"].remove(i)
            if not r["hold"] and L["project"] and cards_on > 0:
                d_min = None if t1 is None else max(0.0, (t1 - t) / 60.0)
                ch = _S.charge_hours(cards_on, d_min)
                if t1 is None or t1 > t:
                    active_sim.append((L["project"], cards_on, t, t1))
                if ch > 0:
                    u[L["project"]] = u.get(L["project"], 0.0) + ch
                    if cu is not None and cur_contended:
                        cu[L["project"]] = cu.get(L["project"], 0.0) + ch
                    tot = None
            if t1 is not None and t1 <= t:
                tried.clear()
            cands = collect_cands(t, push)
            if cu is not None and not cur_contended and cands:
                if is_contended_at(t, cands):
                    cur_contended = True
                    fut = [(p, n, t, b, []) for p, n, a, b in active_sim if a <= t and (b is None or b > t)]
                    fut += [(row[0], row[1], t, row[3], []) for row in active_peer if row[2] <= t and (row[3] is None or row[3] > t)]
                    if fut:
                        cu = _S.usage_cuse(fut, t, pol["hl"], base=cu, contended=True, default_min=_C.DEFAULT_CHARGE_MIN)
                    tot = None

        if cuse0 is not None:
            prev_contended[0] = is_contended_at(t, cands)
        return any(any(i not in s["dead_i"] for i in s["left"]) for s in st)

    _P.event_clock(now, tick, ev, now + horizon)
    stuck = {}
    for s in st:
        if not s["left"]:
            continue
        L, never, k = s["L"], s["never"], s["L"]["key"]
        bi = s["blocked"] if s["blocked"] is not None else s["dead_blocked"]
        b = None if bi is None else L["jobs"][bi]
        g = None if s["gang"] is None else L["jobs"][s["gang"]]
        g_why = ("%s 是成组 %s 的：共享清单的积压不排成组的行（交给算力池的清单不收 gang=，成组的放到固定主机上跑）" % (g["name"], g["gang"])) if g else None
        fallback = ("领这条共享清单的主机都没报能接多少（还是旧版 worker，或都被临时指令挡住）" if not s["hosts"]
                    else "推演到 %d 天后还没轮到%s" % (horizon / 86400, "（最后一次：%s）" % s["why"] if s["why"] else ""))
        stuck[k] = _stuck_reason(k, never, b, g, on_dep, L["project"], s["dk"][bi] if b else (),
                                 ext_unk=(any(x[2] is None for x in s["run"]) and len(s["left"]) == len(L["jobs"])),
                                 gang_why=g_why, fallback=fallback)
    return out, stuck


def backlog_next(now, q, view):
    """这台最早何时能接共享清单 q 的一行（不算依赖与窗口；一行都放不下为 None）：状态 shared_lists[].next，只用来挑积压推演机（pool_cands、pure.backlog_host）；
    这台领不领这条清单另看 take，推演机按 take 派、逐行由 place 判，不看它。同 backlog_sched 一样经 place 判：各类行（spec_key 去重，跳过占位任务与成组的）
    各推一次取最早，第一行放不下不代表这台接不了后面的。"""
    if not view:
        return None
    best, seen = None, set()
    for r in q["jobs"]:
        k = spec_key(r)
        if r["hold"] or r.get("gang") or k in seen:
            continue
        seen.add(k)
        o, _ = backlog_sched(now, [{"key": q["key"], "project": q["project"], "par": 1, "since": now, "run": [], "hosts": ["_"],
                                    "jobs": [dict(r, deps=[], deps_any=[])]}], {"_": view})
        if o and (best is None or o[0]["t0"] < best):
            best = o[0]["t0"]
            if best <= now:                       # 不会更早了
                break
    return None if best is None else round(best)


def lane_end(out, k, n):
    """推演结果 out（simulate 或 backlog_sched 排上的）里车道 k 还没开跑的 n 行最晚何时跑完（调 par 提示比调前调后，#671 PR3）：
    有排不上、不知道何时跑完的为 None。只看还没开跑的行（调 par 只改它们何时开跑；在跑的何时跑完两边一样）。"""
    ts = [e["t1"] for e in out if (e.get("lane") or e["key"]) == k]
    return None if len(ts) < n or None in ts else max(ts)


def backlog_group(sid, project):
    """积压推演机按什么分组选（唯一实现，#671）：池按池（池里各条清单的积压在一次 backlog_sched 里一起记账，同一台的卡不被几台推演机重复预约）；
    域（DOMAIN，#671 B4）按项目：域里各项目的认领者不同，一台只读得到它能跑的那几个项目的登记，推不了别的项目的积压。"""
    return "%s/%s" % (sid, project) if sid == _P.DOMAIN else sid


def pool_cands(sts, pid, project=None):
    """来源 pid 的积压推演机候选（pure.backlog_host 的 cands {主机: (这台在本池各条清单里最早的 next 或 None, 有没有一条报 fc)}，#671 PR2）。
    积压推演机按 backlog_group 选一台：池里各条清单的积压在它的一次 backlog_sched 里一起记账，同一台的卡不被几台推演机重复预约；
    域按项目选（project：域里这个项目），候选是领域里这个项目的各台，只看这个项目的那几条。
    sts {主机: 状态}（本机的拼上这一轮的 shared_pools、shared_scope 与上一轮的 shared_lists）：领着这个池（pure.consumes）、报了 SHARED_CAP 的；
    其中读这个池全部项目的（consumes 的 whole：池内成员）才当候选，推演机要推池里每一条清单；都没有时（成员都不在）退回领着这个池的任一台，它推它读得到的那几条。
    各台按同一份状态算，结果一致。来源已撤只在收尾（drain）的清单不算。"""
    live = {h: st for h, st in sts.items() if _P.consumes(st, pid, project) and _C.SHARED_CAP in (st.get("caps") or ())}
    out = {}
    whole = {} if project is not None else {h: st for h, st in live.items() if _P.consumes(st, pid, whole=True)}
    for h, st in (whole or live).items():
        xs = [x for x in st.get("shared_lists") or () if x.get("pool") == pid and not x.get("drain") and (project is None or x.get("project") == project)]
        ns = [x["next"] for x in xs if x.get("next") is not None]
        out[h] = (min(ns) if ns else None, any(x.get("fc") for x in xs))
    return out


class ForecastMixin:

    # ---- 推演 ----
    def job_spec(self, n, h, est, dur, durk=None, cut=None):
        """一个任务在准入核心 place 眼里的样子（真放行经 as_job，推演里清单上的每个任务都这么拼）：h 资源提示（ngpu、excl、tag），
        est 资源估计（estimate：vram 每张卡 GiB 与来源 src、ram GiB 与来源 ram_src，cpus 核、cpu_src 来源），dur 预计时长（分钟，不知道为 None）。占位任务不独占、不占卡、不记 CPU，
        依赖（deps、deps_any）带着：推演里等它们满足才排，占位任务的结束取 dep_end。
        durk（推演给）：开跑时卡上有 k 条 labmon 任务（含自己）时的预计时长 durk(k)（duration 的结果，Worker.dur_k）；不给时用 dur。
        cut：截止前的准入用的时长（duration 的 cut，已含余量，#139）；不给时按 dur × DUR_MARGIN。
        成组的带 gang（组名，place 按它留资源）：dur 是组里最长的（截止与回填按整组），durk 是自己的（推演里开跑后何时结束）。"""
        hold = _C.is_hold(n)
        return {"name": n, "ngpu": h["ngpu"], "vram": est["vram"], "src": est["src"], "ram": est["ram"], "ram_src": est["ram_src"], "excl": None if hold else h["excl"],
                "cpus": 0 if hold else est["cpus"], "cpu_src": est["cpu_src"],
                "tag": h["tag"], "dur": dur, "durk": durk, "cut": dur and dur * _C.DUR_MARGIN if cut is None else cut, "hold": hold, "deps": h["deps"], "deps_any": h["deps_any"], "gang": None if hold else h.get("gang"),
                "cards": 0.0 if hold else self.cards(h["ngpu"], est["vram"], h["excl"])}

    def as_job(self, r):
        """补全过的请求（prep）→ place 认的任务：job_spec 加 key、project 与能用的卡（清单登记的 --gpus）。"""
        return dict(self.job_spec(r["name"], r, r["est"], r["dur"], cut=r.get("cut")), key=r["key"], project=r["project"],
                    allowed=r["q"]["gpus"] if r["kind"] == "queue" else None)

    def cutoff(self):
        """推演里的截止：最早的 deadline 指令时刻与是否允许无估时任务 (时刻, 没估时的放不放)；没有为 None。
        多条 deadline 共存时，时刻取最早者，无估时许可仅在所有生效 deadline 均允许时为 True（与 override_hit 逐条校验一致）。"""
        ds = [o for o in self.ovr if o["kind"] == "deadline" and o.get("at")]
        if not ds:
            return None
        return (min(o["at"] for o in ds), all(o.get("target") in ("borrow", "lease") for o in ds))

    def shadow(self, r, now, pol, focus, limits):
        """屏障（等满 wait_cap 还卡在资源上的请求）预计最早何时放行：只排它一个，在跑的按预计结束腾出资源（simulate）；推不出为 None。
        成组的按它自己最早何时放得下算（不等同伴）。"""
        q = {"key": r["key"], "kind": r["kind"], "project": r["project"], "since": r["since"],
             "allowed": r["q"]["gpus"] if r["kind"] == "queue" else None, "jobs": [dict(self.as_job(r), gang=None)]}
        out, _ = simulate(now, self.snapshot(limits), [q], focus, self.cutoff(), pol=pol, ends=self.ends, dead=self.dead)
        return out[0]["t0"] if out else None

    def shared_peers(self, q):
        """算力池共享清单 q（#581）的各消费者上一轮报的这一条 {主机: 状态 shared_lists 里的那一项}（take 这台领不领这条、fc 是不是积压推演机）：
        peers 读到的没过期、没 worker stop 的状态里在领这个池（pure.consumes：池内成员与借来认领的主机，#671）、报了 SHARED_CAP、
        shared_lists 里有这条、且不是来源已撤只等收尾（drain）的；本机取自己上一轮算的（self.shq）。
        积压推演机只派给 take 为真的那几台，按它们状态里的容量快照（shared_room）推积压（backlog_sched），逐行能不能放由 place 判。"""
        out = {}
        for h, st in self.peer_st.items():
            if not _P.consumes(st, q["shared"]) or _C.SHARED_CAP not in (st.get("caps") or []):
                continue
            s = next((x for x in st.get("shared_lists") or [] if _P.same_list(q, x.get("root"), x.get("jobs"))), None)
            if s is not None and not s.get("drain"):
                out[h] = s
        out[self.host] = (getattr(self, "shq", None) or {}).get(q["key"]) or {}
        return out

    def shared_backlog(self, now, shl, shq, speers, base, book, owner_extra, ends, on_dep, waits,
                       pol=None, focus=None, use=None, cuse=None, peer_runs=None, peer_wait=None, dead_deps=None):
        """算力池共享清单（#671 PR2）：本机的容量快照（shared_room，self.shv，状态 shared_room）与能接各条的最早时刻（backlog_next，shq 的 next，只用来挑推演机），
        本机是积压推演机的（按池选，pool_cands）那几条再合上别的消费者上一轮报的（peers 状态的 shared_room），一次按列表调度推还没认领的行（backlog_sched）：
        池里各条清单的积压在同一次里记账，同一台的容量只记一份。各条只派给领它的台（状态 take：本机的取 shq，别的取 peers 的）。
        shl：forecast 拼好的共享清单 {队列 key: simulate 的队列项 + ext（别处认领着的 [(项目, 任务, 预计结束)]）}；
        base、book：开始时的快照与这一遍推演排上的各行的记账行（simulate 的 book，带 excl、tag、hold、cpu；本机 plan，不含积压）；
        ends：这一遍的依赖预计结束（含本机推演的）；waits：写了依赖的任务（forecast 的）。
        本机推演里等着积压的行（直接或隔几层 after= 共享清单还没认领的行，中间隔着别的积压也算）照常报进快照，另标它在等哪几条积压（shared_room 的 wait）：
        积压推演只在放这几条时不算它占着（_RoomHost.at），不然它要等积压跑完才排、积压又要等它，依赖倒过来、几遍推演越推越晚（Codex 审查 P2）；
        对别的积压它照常占着资源，不让后面的积压把它的卡再用一遍（第四次复盘）。
        返回 backlog_sched 的 (排上的, 排不上的)，本机不推积压时为空。"""
        cut = self.cutoff()
        S = sim_snapshot(base, cut, owner_extra=owner_extra)
        blog = {(q["project"], x["name"]) for q in shl.values() for x in q["jobs"]}
        up = {(q["project"], x["name"]): {(p, n) for p, n, _ in _DP.dep_keys(dict(x, project=q["project"]))} for q in shl.values() for x in q["jobs"]}
        up.update({(e["project"], e["name"]): {(p, n) for p, n, _ in waits.get((e["key"], e["name"])) or ()} for e in book})
        wait = {k: ds & blog for k, ds in up.items()}
        grow = True
        while grow:                               # 在等哪几条积压（隔几层也算）：按 after= 往上找，直到不再多
            grow = False
            for k, ds in up.items():
                more = set().union(*(wait.get(d, ()) for d in ds)) - wait[k]
                if more:
                    wait[k] |= more
                    grow = True
        wait = {k: sorted([p, n] for p, n in v) for k, v in wait.items() if v and k not in blog}
        self.shv = view = shared_room(S, base["jobs"] + list(book), now, cut, wait, nrun=len(base["jobs"]))
        views = dict({h: self.peer_st[h].get("shared_room") for ps in speers.values() for h in ps if h != self.host}, **{self.host: view})
        lists = []
        for k, x in shl.items():
            v = shq[k]
            v["next"] = backlog_next(now, x, view) if v["take"] else None
            if not (v["fc"] and x["jobs"]):
                continue
            hosts = [h for h, p in speers[k].items() if h != self.host and p.get("take")] + ([self.host] if v["take"] else [])
            run = [(y["project"], y["name"], y["t1"]) for y in base["jobs"] if (y.get("lane") or y["key"]) == k] + list(x["ext"] or ())
            lists.append(dict(x, hosts=hosts, run=run))
        bl_kw = {"pol": pol, "focus": focus, "use": use, "cuse": cuse, "peer_runs": peer_runs, "peer_wait": peer_wait, "dead_deps": dead_deps}
        self.blin = (lists, views, dict(ends), bl_kw)   # 这一遍积压推演的输入：调 par 提示照原样换掉 par 再推一次（par_hints）
        return backlog_sched(now, lists, views, ends, self.dead, on_dep=on_dep, **bl_kw) if lists else ([], {})

    def spare_cards(self, cards, now):
        """此刻还能再放一行的卡（调 par 提示，#671 PR3）：并行清单加行门槛认的卡（local_cards 的 cards：容器限流、吃满了（util_full 滞回）、
        利用率低而上面在跑的被 CPU 卡住、MPS、外部占卡暂停放行的都不在里面），且近 UTIL_WIN_S 内上面没有新开跑的 labmon 任务：
        刚开跑的行利用率还在爬坡，近 10 分钟的平均还反映不出它。按行的开跑时刻算，池放的、提 par 后加的、借来认领的都一样（#580 的宽限以前只管池整条放过来的清单）。"""
        if not cards:
            return []
        t0 = {}
        for j in self.running.values():
            if not _C.is_hold(j["name"]):
                for u in j.get("gpus") or ():
                    t0[u] = max(t0.get(u, j["t0"]), j["t0"])
        uu = {g["i"]: g["uuid"] for g in self.info.get("gpus") or []}
        return [i for i in cards if uu.get(i) not in t0 or now - t0[uu[i]] >= _C.UTIL_WIN_S]

    def par_rows(self, q):
        """调 par 能让它早开跑的行（par_more 逐行问、par_hints 封顶 N）：清单 q（forecast 的队列项）里还没开跑的非占位、非成组、依赖此刻已满足的，
        至多 PAR_MAX 行。等依赖的行调了 par 也要等依赖，占位任务不占资源，成组的要整组一起放。"""
        return [x for x in q["jobs"] if not x["hold"] and not x.get("gang") and not self.dep_waiting(q["project"], x)][:_C.PAR_MAX]

    def par_more(self, full, S0, now, spare, hot):
        """调 par 提示（#671 PR3）：并行窗口已占满（本机在跑的加别处认领着的 = par）、还有行没开跑的几条清单 full {队列 key: forecast 的队列项}，
        这台此刻各还能再放几行 {队列 key: 行数}。逐行问准入核心 place（同真放行：此刻的快照 S0，含独占留卡；截止按 cutoff），放上的按 acct_job
        记进快照再问下一行；几条清单在同一份快照里轮流各放一行（按 since，同 backlog_sched 的轮流），一张空卡不算给两条。
        要卡的行只放在 spare（spare_cards）里且是这条清单能用的卡，不用卡的只要容器没在限流（hot）：都同并行清单加行门槛（par_gate）；
        估计只有提示值（没有实测）的行同 fit 开车道双向隔离（sched.solo_cards）：它只放空卡、之后哪一行都不与它同卡，不用卡的只在这台没有 labmon 任务时放、
        之后什么都不再放，免得按清单写的提示值把几行叠到一张卡上、真跑起来爆显存。独占留卡（holds）与成组成员留着的资源（gholds）照真放行扣：
        place 会在里面记这一行，判断用副本，不改快照里的。
        快照只会越放越满，同一类行（spec_key，加上项目与能用的卡）放不下一次就不再问 place（同 backlog_sched 的放不下缓存）。"""
        S = dict(S0, jobs=list(S0["jobs"]), holds=dict(S0.get("holds") or {}), gholds=dict(S0.get("gholds") or {}), cut=self.cutoff())   # S0 是 snapshot 加这一轮的 gp
        solo = {}
        items = [{"k": k, "q": full[k], "left": self.par_rows(full[k])}
                 for k in sorted(full, key=lambda k: (full[k]["since"], k))]
        out = {k: 0 for k in full}
        bad = set()

        def step(item, cur_t, _push):
            k, q = item["k"], item["q"]
            while item["left"]:
                x = item["left"].pop(0)
                hint = _S.is_hint_src(x["src" if x["ngpu"] > 0 else "ram_src"])
                al = _S.solo_cards(S, x, hint, q["allowed"] if x["ngpu"] <= 0 else [i for i in spare if q["allowed"] is None or i in q["allowed"]], solo)
                if (x["ngpu"] <= 0 and hot) or al == []:
                    continue
                sk = (spec_key(x), q["project"], None if al is None else tuple(al))
                if sk in bad:
                    continue
                y = dict(x, key=_Q.run_key(q, x["name"]), lane=k, project=q["project"], allowed=al)
                cs, _, _ = _S.place(y, S, cur_t)
                if cs is None:
                    bad.add(sk)
                    continue
                S["jobs"].append(_S.acct_job(y, cs, cur_t, None, S["cpu_cap"], _S.snap_ngpus(S)))
                if hint:
                    _S.solo_note(solo, x, cs, x["name"])
                out[k] += 1
                return True
            return False

        _P.event_sched(now, items, step, end=now)
        return out

    def par_hints(self, now, full, more, shq, speers, out, rerun):
        """调 par 提示（#671 PR3，写进 plan 车道的 more，看板出 par:<项目>:<车道> 只给实验会话）：并行窗口占满、还有行没开跑、
        领它的台此刻还能再放行（par_more）的清单 {队列 key: {par 现在的, n 建议调到, left 还没开跑几行, hosts {主机: 此刻还能再放几行},
        from 还没开跑的这几行按现在的推演何时都跑完, to 调到 n 后（推不出为 None）}}。
        本机的清单（不是共享的）本机就是全部；共享清单只由这个池的积压推演机出：本机的加上各消费者上一轮报的（shared_lists 的 more，领它的才算）。
        n = par + 各台合计还能放的（不超过 par_rows 的行数与 PAR_MAX）。早多少同一个推演：rerun({队列 key: n}) 把这几条的 par 换成 n、别的输入原样
        再推一次（本机清单再推一遍 simulate，共享清单再推一遍 backlog_sched），几条一起换，一张空卡不算两次；按推演早不到 PAR_GAIN_MIN_S 的不提示。
        只是估计：共享清单的积压推演不建模卡的利用率与留卡等（docs/worker.md「积压推演不建模的约束」），真放行照样过加行门槛。"""
        hints = {}
        for k, q in full.items():
            if k in shq:
                if not shq[k]["fc"]:
                    continue
                hs = {h: p["more"] for h, p in speers[k].items() if h != self.host and p.get("take") and p.get("more")}
            else:
                hs = {}
            if more.get(k):
                hs[self.host] = more[k]
            if hs:
                n = min(_C.PAR_MAX, q["par"] + min(sum(hs.values()), len(self.par_rows(q))))
                if n > q["par"]:
                    hints[k] = {"par": q["par"], "n": n, "left": len(q["jobs"]), "hosts": hs}
        if not hints:
            return {}
        o2 = rerun({k: h["n"] for k, h in hints.items()})
        dd = getattr(self, "dead_deps", None) or ()
        for k, h in list(hints.items()):
            fq = full[k]
            n_live = sum(1 for x in fq["jobs"] if not ((fq.get("par") or 1) > 1 and (fq["project"], x["name"]) in dd))
            n_chk = n_live or len(fq["jobs"])
            a, b = lane_end(out, k, n_chk), lane_end(o2, k, n_chk)
            if a is not None and b is not None and a - b < _C.PAR_GAIN_MIN_S:
                del hints[k]
                continue
            h.update({"from": a and round(a), "to": b and round(b)})
        return hints

    def pool_fc(self, queues, pol):
        """各池（域按项目）的积压推演机 {backlog_group: 主机}（pure.backlog_host 按 pool_cands 挑，#671 PR2、B4）：别的台取 peers 读到的状态，
        本机拼这一轮的 shared_pools、shared_scope 与上一轮的 shared_lists（self.shq）。"""
        grp = {backlog_group(q["shared"], q["project"]): (q["shared"], q["project"] if q["shared"] == _P.DOMAIN else None)
               for q in queues if q.get("shared") and not q.get("drain")}
        if not grp:
            return {}
        me = {"shared_pools": self.shared_pools(pol), "shared_scope": self.shared_scope(pol), "caps": list(_C.CAPS),
              "shared_lists": list((getattr(self, "shq", None) or {}).values())}
        sts = dict(self.peer_st, **{self.host: me})
        return {g: _P.backlog_host(pool_cands(sts, pid, proj), _C.SHQ_FC_HYST_S) for g, (pid, proj) in sorted(grp.items())}

    def forecast(self, queues, reqs, limits, now, pol):
        """推演（simulate）这台主机往后怎么排，写进状态的 plan：项目看板的预计开始与完成、工作台与项目页的时间线都用它。
        被持久的临时指令挡住的队列（暂停、drain、续租截止前跑不完、只给别人用）不推演，看板照旧标暂停；借来的主机上对方此刻超出预留的照常推演
        （真放行挡、推演不模拟，同 simulate；override_hit 的 lasting）；有停不了的保活的卡推演里同样不放（sim_snapshot，#45）。
        输入（在跑的、各队首、清单、历史、临时指令、看板写来的预计结束、调度设置）变了就重算，没变也每 FORECAST_EVERY 秒重算一次。
        依赖查的各任务预计结束（dep_end 的 ends，存进 self.ends 给 req_dur 与等待原因）在这里汇：已跑完的（dep_state 认的）为 0，
        再依次盖上别的主机 plan 里的（peers）、本机在跑的与推演出的。被等的任务可能排在等它的任务后面才推演到，有写了依赖的任务时推两遍，
        第二遍代入第一遍的结果（在跑的占位任务也按它重算预计结束）。
        算力池共享清单（#581、#671 PR2）还没认领的行不进本机的 simulate：各消费者把推演口径的快照与本机 plan 的记账行报进状态 shared_room，
        积压推演机（pure.backlog_host 挑的）把各台的拼回快照、经准入核心 place 推（backlog_sched），结果进它的 plan；本机在跑的认领行照常在 simulate 里。"""
        self.load_eta()
        dd = self._dead_deps_at(now)
        wait = [r for r in reqs if r["key"] not in self.running]
        base_ends = self.dep_base_ends()
        peer_key = tuple(sorted((k, None if v is None else round(v / 60)) for k, v in base_ends.items() if v != 0))   # 跨主机依赖预计结束（按分取整）：变了当轮重推（#166）
        # 等着的请求连同按历史估的时长、显存、内存、核数（#612）：清单行的随 durs_key 变，单元申请不在清单里，同类有新行时靠这几项当轮重推
        key = (tuple(sorted((r["key"], r["name"], bool(r["held"]), r.get("dur") and round(r["dur"], 1),
                             tuple((r.get("est") or {}).get(x) for x in ("vram", "ram", "cpus"))) for r in wait)),
               tuple(sorted((k, j["name"]) for k, j in self.running.items())),
               tuple(q["key"] for q in queues),
               self.durs_key, json.dumps(self.ovr, sort_keys=True), self.eta_m, json.dumps(pol, sort_keys=True), frozenset(self.dep_idx.items()),
               frozenset((k, v[0]) for k, v in dd.items()),   # 固有不可自愈死依赖闭包（#870）：missing 满时限或跨机传递跃迁当轮重推
               frozenset((getattr(self, "dep_board_stale", None) or {}).keys()),
               peer_key,
               json.dumps(self.todo),         # 还会跑的行（删了 .failed 重跑时清单与队首都没变）：plan 与写进状态的 todo 同一轮对得上（#25）
               frozenset(self.other["ka"]),   # 借来的主机上有停不了的保活的卡（推演不放它，#45）：出现、消失当轮重推
               # 未归因外部占卡（#114）：显存扣减、占卡态或共享配置变了当轮重推，对齐真放行
               tuple(sorted((u, round((v.get("deduct") or 0.0) / 128), bool(v.get("busy"))) for u, v in (self.other.get("unacct") or {}).items())),
               bool(self.allow_shared_gpu()),
               # 成组：别的主机上的成员预计何时能一起开跑（此刻就能的记 0，不随时钟变）、本机成员在不在队首
               tuple((gk, g["at"] and (0 if g["at"] <= now else round(g["at"] / 60)), tuple(sorted((k, n, e and e <= now) for (k, n), e in g["local"].items())))
                     for gk, g in sorted(self.gsim.items())))
        speers = {q["key"]: self.shared_peers(q) for q in queues if q.get("shared")}
        fchs = self.pool_fc(queues, pol)          # 各池的积压推演机（按池选一台，池里各条清单一起推；域按项目，backlog_group）
        cards, shut = self.local_cards()         # 并行清单加行的门槛（par_gate）：推演里区分瞬态 CFS 限流与持久卡吃满（#147、#297）
        throttled = bool(self.throttle(now))
        spare = self.spare_cards(cards, now)     # 此刻还能再放一行的卡（调 par 提示，#671 PR3）：新开跑的行过了爬坡宽限当轮重推
        lvl = {q["key"]: self.par_level(q["key"], now) for q in queues if (q.get("par") or 1) > 1}   # 补位到的行数（#176）
        g_whole, g_gpus, _ = self.guest_stuck(now)   # 借用机持续超出预留满 GUEST_STUCK_S（#333）：状态切换当轮立即重推
        peer_wait = self.peer_wait_projs(pol)
        contended_now = self.is_contended(now, pol, [r for r in wait if not r.get("held") and not r.get("dep")])
        key += (bool(shut), throttled, tuple(cards or ()), tuple(spare), tuple(sorted(lvl.items())), bool(g_whole), frozenset(g_gpus),
                bool(contended_now), tuple(sorted(peer_wait)),
                # 共享清单（#581）：积压推演机换了、别处认领着的行（及其所在主机 plan 里的预计结束，按分取整）变了当轮重推；
                # 本机推积压时另看别的消费者领不领（take）与报的容量快照（room_key 取粗，#671 PR2）：只让积压推演机重推，别的成员不随它变
                tuple((q["key"], fchs.get(backlog_group(q["shared"], q["project"])),
                       tuple(sorted((c[0], c[3], c[3] in self.peer_st and round(((self.peer_ends.get(c[3]) or {}).get((q["project"], c[0])) or 0) / 60))
                                    for c in _Q.claims(q))),
                       tuple(sorted((h, bool(x.get("take")), x.get("more"), room_key(self.peer_st[h].get("shared_room")))
                                    for h, x in speers[q["key"]].items() if h != self.host)) if fchs.get(backlog_group(q["shared"], q["project"])) == self.host else ())
                      for q in queues if q.get("shared")))
        if key == self.plan_key and now - self.plan["t"] < _C.FORECAST_EVERY:
            return
        self.plan_key = key
        # 排除被持久的挡法挡住的队列：对方短抖动（未满 GUEST_STUCK_S）真放行挡、推演不模拟，照常排（#25）；
        # 持续满 GUEST_STUCK_S 的整机 guest_block 将未开跑行标进 stuck，持续 GPU back 经 owner_extra 并入 sim_snapshot（#333）
        # 并行清单（#147）窗口里只是某一行截止前跑不完的不排除整条：截止由推演逐行判（simulate 的 cutoff），别的行照排
        held = {_C.lane_key(r) for r in wait if r["held"] for h in [self.override_hit(r, lasting=True)]
                if h and not (h[0] == "deadline" and ((r.get("q") or {}).get("par") or 1) > 1)}
        base = self.snapshot(limits)
        card_cap = None
        if not (shut and throttled):              # 非 CFS 限流时，此刻不可加行的卡记为卡级满载并发容量基线（#308）
            full_cards = base["cards"] if shut else [c for c in base["cards"] if c["i"] not in cards] if cards is not None else []
            if full_cards:
                card_n = {}
                for y in base["jobs"]:
                    if not y["hold"]:
                        for u in y["gpus"]:
                            card_n[u] = card_n.get(u, 0) + 1
                card_cap = {c["uuid"]: max(1, card_n.get(c["uuid"], 0)) for c in full_cards}
        qs, info, guest_stuck_lanes = [], {}, {}
        heads, lanes = {}, {}                     # 各车道等着的行里开始等得最早的（并行清单窗口里有几行，#147）、在跑的行
        for r in sorted(wait, key=lambda r: -r["since"]):
            heads[_C.lane_key(r)] = r
        for j in self.running.values():
            lanes.setdefault(_C.lane_key(j), []).append(j["name"])
        shq, shl = {}, {}                         # 共享清单（#581）：各条的 take、next、fc、more；还没认领的行（不进本机 simulate，backlog_sched 推）
        full = {}                                 # 并行窗口占满（本机在跑的加别处认领着的 = par）、还有行没开跑的清单：调 par 提示看它们（#671 PR3）
        for q in queues:
            k = q["key"]
            # 本机是这个池的积压推演机：本机被临时指令挡住的清单照样推（别的消费者照领），只是本机不领（take 为假）
            fck = bool(q.get("shared")) and not q.get("drain") and fchs.get(backlog_group(q["shared"], q["project"])) == self.host
            if (k in held and not fck) or (k not in lanes and k not in heads and not q.get("shared")) or k not in self.qlists:
                continue
            cur = lanes.get(k, [])
            cl = _Q.claims(q, cur)
            marks, pend = _Q.rows_left(q["state"], self.qlists[k][1], list(cur) + [c[0] for c in cl], skip_verify=True)
            if marks is None:
                continue
            if "paused" in marks or q.get("drain"):   # 清单暂停着（状态目录的 paused）、共享清单的认领来源已撤（drain，#671）：不放行未开跑的行，推演也不排它们，在跑的照推（共享清单没有请求也会走到这里，#581）
                pend = []
            ext = None
            if q.get("shared") and not q.get("drain"):                   # 别处认领着的行按它所在那台 plan 的预计结束占住全池 par；所在主机失联的不知道何时跑完（None）
                ext = [(q["project"], c[0], None if c[3] not in self.peer_st else (self.peer_ends.get(c[3]) or {}).get((q["project"], c[0])))
                       for c in cl if c[3] != self.host]
                fch = fchs.get(backlog_group(q["shared"], q["project"]))
                shq[k] = {"next": None, "take": False, "fc": fch == self.host, "fch": fch, "pool": q["shared"], "project": q["project"],
                          "pk": _P.path_key(_P.list_path(q["root"], q["jobs"]))}
                if not (cur or pend):
                    continue
            # 这一轮没出请求的车道（正在跑的队列下一行还没轮到；共享清单全池 par 被别处占满、本机可能一行都没在跑，#581）：
            # 下一个会不会被持久的临时指令挡住（暂停、drain、只给别的项目用、到期；截止前跑不完由推演按时刻判断），同出了请求的车道（held）一个口径。
            # 挡住的不推；共享清单这台不领（take 为假），积压推演机不派给它，本机是推演机时照样推给别的消费者
            take = k not in held
            hit = (cur or k not in heads) and pend and self.override_hit(dict(pend[0][1], q=q, key=k, kind="queue", name=pend[0][0], project=q["project"]), lasting=True)
            if hit and hit[0] != "deadline":
                take = False
                if not fck:
                    pend = []
            if g_whole and pend:                  # 整机持续 guest_block（#333）：未开跑任务标为受阻，不再按“原处很快跑完”推演
                take = False
                if not fck:
                    guest_stuck_lanes[k] = g_whole
                    info[k] = {"root": q["root"], "queue": q["jobs"], "project": q["project"], "kind": "queue"}
                    continue
            jobs = [self.job_spec(n, h, self.qest.get(k, {}).get(n) or _S.estimate(self.hist, dict(h, name=n, project=q["project"]), live=self.live_cpu(), resets=getattr(self, "hist_resets", None)),
                                  self.req_dur(x), self.dur_k(dict(h, name=n, project=q["project"], root=q["root"], queue=q["jobs"])), self.req_dur(x, cut=True))
                    for n, h in pend for x in [{"key": k, "name": n, "project": q["project"], "gang": None if _C.is_hold(n) else h["gang"]}]]
            par, wpar, allowed, gpar, gpar_until, par_lvl = q.get("par") or 1, None, q["gpus"], None, None, 0
            if par > 1:                           # 并行清单加行门槛：CFS 限流走恢复窗（#297），卡吃满走卡级满载并发容量 card_cap 并保留 par_lvl 补位（#176、#308）
                if cur and shut and throttled:
                    wpar = max(1, len(cur))
                    gpar_until = now + _C.GPAR_TRANSIENT_S
                elif lvl.get(k, 0) > 0:
                    par_lvl = lvl[k]
            qe = {"key": k, "kind": "queue", "project": q["project"], "allowed": allowed, "par": par, "gpar": gpar,
                  **({"wpar": wpar} if wpar is not None else {}),
                  **({"gpar_until": gpar_until} if gpar_until is not None else {}),
                  **({"par_lvl": par_lvl} if par_lvl else {}),
                  "since": heads[k]["since"] if k in heads else now, "jobs": jobs}
            info[k] = {"root": q["root"], "queue": q["jobs"], "project": q["project"], "kind": "queue", **({"shared": q["shared"]} if q.get("shared") else {})}
            if k in shq:                          # 共享清单：在跑的认领行在快照里照常推，还没认领的行另由积压推演机推（backlog_sched）
                shq[k]["take"] = take and bool(pend)
                shl[k] = dict(qe, ext=ext)
            else:
                qs.append(qe)
            if jobs and len(cur) + len(cl) >= par:
                full[k] = qe
        for r in wait:
            if r["kind"] == "slot" and _C.lane_key(r) not in held:
                qs.append({"key": r["key"], "kind": "slot", "project": r["project"], "allowed": None, "since": r["since"],
                           "jobs": [self.as_job(r)]})
        for j in self.running.values():
            jq = j.get("q") or {}
            # 共享清单（#581）的车道被挡住（暂停、drain）没进上面的循环时，在跑的行照样带清单与 shared：别的成员、池外主机与项目页按它认这条清单在跑的行
            info.setdefault(_C.lane_key(j), {"root": None, "queue": None, "project": j.get("project"), "kind": j.get("kind", "queue")} if not jq.get("shared") else
                            {"root": jq["root"], "queue": jq["jobs"], "project": j.get("project"), "kind": "queue", "shared": jq["shared"]})
        for r in wait:
            info.setdefault(r["key"], {"root": None, "queue": None, "project": r["project"], "kind": r["kind"]})
        # 调 par 提示（#671 PR3）：窗口占满的清单这台此刻还能各再放几行（本机领的才问）；共享清单的报进 shared_lists 的 more 给积压推演机合。
        # 快照带上这一轮 sample 认过归属的 GPU 进程（gp）：只有提示值的行只放空卡，卡上有 labmon 之外的进程不算空，同 fit（fit_snapshot 读状态的 gpu_procs）
        more = self.par_more({k: q for k, q in full.items() if k not in shq or shq[k]["take"]}, dict(base, gp=list(self.gp)), now, spare,
                             bool(shut and throttled)) if full else {}
        for k, n in more.items():
            if k in shq and n:
                shq[k]["more"] = n
        focus = {o.get("target") for o in self.ovr if o["kind"] == "focus"}
        peer_runs, hist_use, hist_cuse = self.share_parts(now, pol)       # 同真放行的两层份额口径（池成员只算池内，#683/#797）
        use = _S.usage(peer_runs, now, pol["hl"], hist_use, default_min=_C.DEFAULT_CHARGE_MIN)
        own_past = [(y["project"], y["cards"], y["t0"], y["t1"], y.get("c_spans") or [])
                    for y in base["jobs"] if not y["hold"] and y["cards"] > 0]
        cuse = _S.usage_cuse(list(peer_runs) + own_past, now, pol["hl"], hist_cuse, contended=False)
        waits = {(_Q.run_key(q, x["name"]), x["name"]): _DP.dep_keys(dict(x, project=q["project"])) for q in qs + [x for k, x in shl.items() if shq[k]["fc"]] for x in q["jobs"]}     # 写了依赖的任务（积压只在推演机上排）
        waits.update({(k, j["name"]): _DP.dep_keys(j) for k, j in self.running.items()})
        waits = {k: v for k, v in waits.items() if v}
        gangs = self.gsim
        local_ends, run_ends = {}, None
        # 有依赖或成组未知成员时从干净的 base_ends 迭代至收敛（最多 6 遍，防多跳链或资源反馈导致 self.ends 与 starts 不自洽，#166）
        max_pass = 6 if (waits or any(e is None for g in gangs.values() for e in g["local"].values())) else 1
        t_go = _time.monotonic()
        over = False                              # 超了时间预算（FORECAST_BUDGET_S，兜底）：后几遍与调 par 提示先不做
        self.shv = None                          # 本机的容量快照（shared_room）：这一轮没有要领的共享清单时不报
        self.blin = ([], {}, {}, {})                 # 积压推演的输入（shared_backlog 记，调 par 提示再推一次用）
        local_wait = [r for r in wait if not r.get("held") and not r.get("dep")]
        sim_peer_wait = peer_wait | _S.wait_gpu_projs([r for r in local_wait if _C.lane_key(r) in shl])
        bl_peer_wait = peer_wait | _S.wait_gpu_projs([r for r in local_wait if _C.lane_key(r) not in shl])
        bl_runs = list(peer_runs) + own_past
        for i in range(max_pass):
            ends_in = dict(base_ends)
            ends_in.update(local_ends)
            ends_in.update(((y["project"], y["name"]), y["t1"]) for y in base["jobs"])
            on_dep = {}
            first = {}                            # 成组成员最早何时放得下（place 记）：写进 gang.json 给同伴，只看本机，几台互相引用也不会越推越晚
            book = []                             # 这一遍排上的各行的记账行（共享清单的容量快照原样报它们）
            out, stuck = simulate(now, base, qs, focus, self.cutoff(), pol=pol, use=use, ends=ends_in, dead=self.dead, on_dep=on_dep,
                                  gangs=gangs, first=first, card_cap=card_cap, owner_extra=g_gpus, book=book,
                                  cuse=cuse, peer_runs=peer_runs, peer_wait=sim_peer_wait, dead_deps=dd)
            if shl:                               # 共享清单的积压：本机的容量快照取这一遍推演的，积压推演机合上别的消费者的再推（只多一遍事件堆，不另跑 simulate）
                ends_in.update(((e["project"], e["name"]), e["t1"]) for e in out)
                bo, bstuck = self.shared_backlog(now, shl, shq, speers, base, book, g_gpus, ends_in, on_dep, waits,
                                                 pol=pol, focus=focus, use=hist_use, cuse=cuse, peer_runs=bl_runs, peer_wait=bl_peer_wait, dead_deps=dd)
                out = out + bo
                stuck.update(bstuck)
            new_local = {(e["project"], e["name"]): e["t1"] for e in out}
            new_run = {(y["project"], y["name"]): y["t1"] for y in base["jobs"]}
            ends_out = dict(base_ends)
            ends_out.update(new_run)
            ends_out.update(new_local)
            self.ends = ends_out
            # 本机成员还不知道何时放得下的（上一轮推演没有它、不在队首）：下一遍按这一遍里它最早何时放得下算，同组的才留得住
            unk = any(e is None for g in gangs.values() for e in g["local"].values())
            if i + 1 >= max_pass or (not unk and new_local == local_ends and new_run == run_ends):
                break
            over = _time.monotonic() - t_go > _C.FORECAST_BUDGET_S
            if over:
                break
            local_ends, run_ends = new_local, new_run
            gangs = {gk: dict(g, local={x: first.get(x) if e is None else e for x, e in g["local"].items()}) for gk, g in gangs.items()}
            base = self.snapshot(limits)
            own_past = [(y["project"], y["cards"], y["t0"], y["t1"], y.get("c_spans") or [])
                        for y in base["jobs"] if not y["hold"] and y["cards"] > 0]
            bl_runs = list(peer_runs) + own_past
        for k, why in guest_stuck_lanes.items():
            stuck.setdefault(k, why)
        over = over or _time.monotonic() - t_go > _C.FORECAST_BUDGET_S

        def rerun(pars):
            """调 par 提示：把这几条清单的 par 换掉、别的输入照最后一遍原样再推一次（本机清单 simulate，共享清单 backlog_sched），返回排上的。"""
            o2 = []
            q2 = [dict({x: v for x, v in q.items() if x not in ("wpar", "gpar_until", "par_lvl")}, par=pars[q["key"]]) if q["key"] in pars else q for q in qs]
            if any(k in pars for k in (q["key"] for q in qs)):
                o2, _ = simulate(now, base, q2, focus, self.cutoff(), pol=pol, use=use, ends=ends_in, dead=self.dead, gangs=gangs, card_cap=card_cap, owner_extra=g_gpus,
                                 cuse=cuse, peer_runs=peer_runs, peer_wait=sim_peer_wait, dead_deps=dd)
            lists, views, ends, bl_kw = self.blin
            if any(L["key"] in pars for L in lists):
                o2 += backlog_sched(now, [dict(L, par=pars[L["key"]]) if L["key"] in pars else L for L in lists], views, ends, self.dead, **bl_kw)[0]
            return o2
        hints = {} if over or not full else self.par_hints(now, full, more, shq, speers, out, rerun)
        over = over or _time.monotonic() - t_go > _C.FORECAST_BUDGET_S
        if over and self.noted.get("_fc_budget") != self.plan_key:
            self.wlog("推演一轮用了 %.0f 秒，超过预算 %d 秒：这一轮只做了 %d 遍主推演，调 par 提示先不算" % (
                _time.monotonic() - t_go, _C.FORECAST_BUDGET_S, i + 1))
            self.noted["_fc_budget"] = self.plan_key
        self.shq = shq
        self.plan = {"t": now, "lanes": self.plan_lanes(base["jobs"], out, stuck, info, waits, on_dep, more=hints),
                     **({"over": round(_time.monotonic() - t_go)} if over else {})}   # 超了时间预算：这份没做完依赖收敛等后几步（秒数），看得出“没算完”
        self.starts = {(e["key"], e["name"]): round(e["t0"]) for e in out}
        self.gang_eta = first

    def plan_lanes(self, run, out, stuck, info, waits, on_dep=None, more=None):
        """推演结果（simulate 的排上的与排不上的，加开始时在跑的 run）→ 状态里 plan 的车道 [{root, queue, project, kind, jobs, stuck, stuck_dep, more}]。
        info：请求 key → {root, queue, project, kind}；waits：写了依赖的任务；
        on_dep：simulate 记的停在依赖上的队列 {key: 那一行}，写成车道的 stuck_dep（看板的下游依赖链提醒据此不把它当被借用挡住，depchain.dep_chain_wakes，#183）；
        more：调 par 提示（par_hints，#671 PR3）{队列 key: 提示}，写成车道的 more（看板出 par: 只给实验会话），没有的车道不带。"""
        idx = {g["uuid"]: g["i"] for g in self.info.get("gpus") or []}
        lanes = {}
        for e in [dict(x, run=True) for x in run] + out:
            ln = lanes.setdefault(e.get("lane") or e["key"], dict(info[e.get("lane") or e["key"]], jobs=[], stuck=None, stuck_dep=None))
            x = {"name": e["name"], "t0": round(e["t0"]), "t1": e["t1"] and round(e["t1"]), "gpus": [idx.get(u) for u in e["gpus"]],
                 **({"run": True} if e.get("run") else {"after": e["after"]} if e.get("after") else {}),
                 **({"host": e["host"]} if e.get("host") else {}),
                 **({"gpu_n": e["gpu_n"]} if not e.get("run") and e.get("gpu_n") is not None else {}),
                 **({"excl": e["excl"]} if not e.get("run") and e.get("excl") else {}),
                 **({"gang": e["gang"]} if e.get("gang") else {})}     # 成组的组名：同组的在各台的推演里一起开跑
            wf = waits.get((e["key"], e["name"]))
            if wf:
                x["deps"] = [[p, n] + (["any"] if a else []) for p, n, a in wf]     # 它写的依赖（看板画依赖连线、占位任务的时长依据）
                left = [d for d, k in zip(x["deps"], wf) if not self.dep_met(k)]
                if left:
                    x["wait"] = left        # 其中此刻还没满足的（写“等 X、Y 跑完”只用它；都满足了不带，#587）
            ln["jobs"].append(x)
        for k, why in stuck.items():
            ln = lanes.setdefault(k, dict(info[k], jobs=[], stuck=None, stuck_dep=None))
            ln["stuck"], ln["stuck_dep"] = why, (on_dep or {}).get(k)
        for k, h in (more or {}).items():
            lanes.setdefault(k, dict(info[k], jobs=[], stuck=None, stuck_dep=None))["more"] = h
        return list(lanes.values())

"""多主机负载均衡的提示（Issue #20 第一档“只提示”）：把各主机 worker 写的 offers 汇成每个项目一条挪法建议。

各台 worker 用自己的放行与推演规则算“别的主机上这个项目的哪几行我能接、接来后几点跑完”（labmon_worker 的 offers）；
这里按项目挑整批完工最早的一种挪法：哪台、挪前几行（同一台上多开一条车道、挪到同一台另一条早跑完的清单也算，offer 带 local，#43、#110），整批从何时提前到何时。
整批至少提前 max(GAIN_MIN_S, min(GAIN_S, 剩余时间 × GAIN_SHORT_FRAC), 剩余时间 × GAIN_FRAC) 才建议（_need；维护者 2026-11-08 定 1 小时与 10%，
#43 按推荐放宽短批：剩 2 小时的批早 36 分钟就报）；报过建议的项目降到阈值一半以下才收、目标主机沿用上一轮的（滞回，免得在阈值附近或几台之间来回叫醒）。挪不了的写原因（只在页面上，不叫醒）。
整批没有够门槛的挪法（整批被挪不动的行撑着，或何时跑完推不出），而接收方此刻没有 labmon 任务在跑（offer 的 idle）时，改按行比：
挪来的每一行都比在原处早 GAIN_MIN_S 以上跑完就建议（_idle_gain，#62）。
有主机吃不满（offer 的 room：卡有真余量、此刻还能多开车道，能放的卡近 30 分钟「吃满程度」低于 UNDER_BUSY，报过的到 UNDER_KEEP 才收）时（#145），
那台给的挪法整批早 GAIN_MIN_S 就建议，不要求到 _need；句首写这几台合计还能开几条、本项目还有多少行排队，让会话先 fit --list 再摊开（_room_text）；
只因吃不满才收下的（或按行比的）key 是 rebalance:<项目>:room:<这几台>，不带第一行：照做剪了队尾不再叫醒，吃不满的主机变了才再叫醒。
labmon 不改任何清单、不改放行规则：建议由实验会话照做（剪行、追加到目标主机的清单，见 SKILL「跑和盯」的 rebalance:）。

看板这头每轮再核对一遍（#25）：offers 里的行这一轮已在原处开跑、已不在原处的 todo（剪过、跑完了）就截掉（各 worker 读别的主机的状态最多晚几分钟）；
一台这一轮读失败时沿用它上一轮的 offers（keep_offers，照 borrow_cut 的先例），到它的状态按 STALE_S 过期为止，免得建议消失一轮再出现、重复叫醒。
原因句由这里拼（worker 的 why 只放原因、stop 是挪不动的那一行）。
结果放在工作台全局快照的 rebalance {项目: {...}}（overview.collect 算），项目看板据此出 rebalance:<项目>:<挪法> 告警（move_key）、页面写一句；
被借用约定挡住的车道（borrow.late_jobs）上的任务由 borrow_cut 告警带上“能挪到哪台、几点跑完”，这一轮出了那条就不在 rebalance 里再报。
"""
from __future__ import annotations

import re

from .config import STALE_S, ConfigError, active_hosts, fmt_dur, fmt_time, host_shared_users, is_admin_private_host, is_other_private_host, is_personal_host, pool_host_id, pools
from . import projects as PJ
from .pool import _free_gpu_count
from .worker.common import GUEST_STUCK_S, UTIL_WIN_S
from .worker.pure import barrier_of, is_hold, is_pool_id, list_path, path_key, person_use, same_list
from .worker.sched import _person_weight, fair_key

GAIN_S = 3600          # 整批完工至少提前这么多秒才建议（剩余时间短的批按 GAIN_SHORT_FRAC 放宽，不低于 GAIN_MIN_S）
GAIN_MIN_S = 900
GAIN_SHORT_FRAC = 0.3
GAIN_FRAC = 0.1        # 且至少占剩余时间的这么多
TAIL = "；按 %s 的推演"   # 建议句尾：按几点的推演（log_text 判变没变时去掉它）
TAIL_RE = re.compile(r"；按 \d\d:\d\d 的推演$")
UNDER_BUSY = 80       # 一台能放的卡近 30 分钟「吃满程度」低于这个 %、此刻还能多开车道（offer 的 room），算吃不满：门槛放宽到 GAIN_MIN_S、句首写合计能开几条（#145）
UNDER_KEEP = 90       # 报过的吃不满降到这以上才收（滞回；同 worker 的 UTIL_FULL：再满 worker 就不给这张卡了）
STICK_S = 900          # 上一轮建议的那台跑完的时刻比最优的晚不到这么多时沿用它（几台一样空时谁领先每轮都可能换）
UNDER_GRACE_S = UTIL_WIN_S   # 刚接到清单（池落机/搬移、挪法建议）的主机这么久内不凭“吃不满”放宽门槛或豁免同池冷却：新任务的利用率还在爬坡（与卡的近 10 分钟利用率窗口对齐，#580）
REV_COOL_S = 1800      # 同一项目跨主机挪法反向冷却（秒，#297）：A→B 后这么多秒内抑制反向 B→A（borrow_cut 紧急抢救豁免），防 A ↔ B 乒乓


def _top(xs: list) -> float | None:
    """几条清单何时都跑完：有一条不知道就不知道（None）。"""
    return None if None in xs else max(xs)


def _lane(j: dict) -> str:
    return f"{j['host']}|{j['root']}|{j['queue']}"


def _finish(o: dict, k: int) -> float | None:
    """worker 的一项 offer 里挪前 k 行后整批何时跑完：原处各清单（挪过的取挪完后的 rest）、挪来的几行、本机这个项目自己的清单取最晚。"""
    js, ends = o["jobs"][:k], dict(o["ends"])
    for j in js:                       # 同一条清单挪了几行：后挪的在前，它的 rest 更早
        ends[_lane(j)] = j["rest"]
    return _top(list(ends.values()) + [js[-1]["end"], js[-1]["own"]])


def _idle_gain(js: list, gap: float):
    """接收方空着时按行比（#62）：挪来的这几行在这台都跑完的时刻（最后一项的 end）比它们在原处最早的预计结束（there 里最小的；
    原处说不出的当很晚）早至少 gap 秒就成立。成立时返回原处最早的那个结束（都说不出为 None），不成立为 False。"""
    known = [j["there"] for j in js if j.get("there") is not None]
    there = min(known) if known else None
    return there if there is None or there - js[-1]["end"] >= gap else False


def _need(f: float, t: float) -> float:
    """整批从 f 跑完（现在 t）至少要提前多久才建议：剩余 2 小时要早 36 分钟，剩余 10 小时以上仍按 1 小时与 10%。"""
    left = f - t
    return max(GAIN_MIN_S, min(GAIN_S, GAIN_SHORT_FRAC * left), GAIN_FRAC * left)


def _needs_miss(jobs: list) -> list[str]:
    """挪来的几行在目标主机上当前缺失但可自补（redo / copy）的 needs= 路径（按原清单顺序去重，#190）。"""
    seen: dict = {}
    for j in reversed(jobs):
        for p in j.get("needs_miss") or ():
            seen.setdefault(p, None)
    return list(seen)


def _blocked_count(jobs: list) -> int:
    """受阻源车道豁免放行的关键上游任务挡住的下游依赖任务去重总数（#333）。"""
    names = {x for j in jobs for x in j.get("blocks") or ()}
    max_n = max((int(j.get("blocks_n") or 0) for j in jobs), default=0)
    return max(len(names), max_n)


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


def _pool_entry_for(p: dict, pool_target: dict | None, host_pool: dict | None = None) -> str | None:
    """解析建议操作应使用的共有算力池入口（pool / pool:<id>）：
    - 目标属于独占共有池（pool_target[tid]）：一律返回池入口，绝不诱导直投物理机；
    - 属于同池长清单拆分（源清单 src_pool 与目标所属池一致，即使该池为开放模式）：同样返回池入口交 pool.tick 自动落机；
    - 其余返回 None（按普通单机处理）。"""
    tid = str(p["target"])
    if pool_target and tid in pool_target:
        return pool_target[tid]
    tp = (host_pool or {}).get(tid)
    if tp and any(str(j.get("src_pool") or "") == tp for j in p.get("jobs") or ()):
        return pool_host_id(tp)
    return None


def _text(p: dict, proj: str, label: dict, t: float, pool_target: dict | None = None,
          host_pool: dict | None = None) -> str:
    """建议的一句话（告警与两个页面都用它）：把哪台哪条清单（写全目录：同项目几个目录下常有同名清单）的哪几行挪到哪台、接在哪
    （要新建的写出原清单的目录与项目 id：任务在清单的目录下跑、读这条清单的 .env，挪来的一批同一种环境）、整批从何时提前到何时、
    目标主机缺可自补本地文件时的并发预建提醒（#190）、按几点的推演。新开的是并行清单（par，#594）时写多开几条、清单的 par。
    目标属于独占共有池（pool_target）或同池拆分时，无论新建还是接已有清单，均明确指向 pool / pool:<id>（#516）。"""
    src: dict = {}
    for j in reversed(p["jobs"]):      # 挪的顺序是从队尾往前，写的时候照原清单的先后
        src.setdefault((j["host"], j["root"], j["queue"]), []).append(j["name"])
    what = "，".join(f"{label.get(h, h)} 上 {r.rstrip('/')}/{q} 的 {'、'.join(ns)}" for (h, r, q), ns in src.items())
    tid = p["target"]
    if p.get("idle"):                  # 接收方空着、按行比的（#62）：整批推得出、也提前了的另写一句
        there = f"最早 {fmt_time(p['there'])} 才跑完" if p["there"] else "说不出何时跑完"
        batch = (f"；整批预计从 {fmt_time(p['from'])} 提前到 {fmt_time(p['to'])}" if p["from"] is not None and p["to"] is not None and p["to"] < p["from"]
                 else "")
        when = f"{label.get(tid, tid)} 上现在没有 labmon 任务在跑，这几行在原处{there}，挪过来 {fmt_time(p['done'])} 前都跑完{batch}"
    elif p["from"] is not None:
        when = f"整批预计从 {fmt_time(p['from'])} 提前到 {fmt_time(p['to'])}（早 {fmt_dur(p['from'] - p['to'])}）"
    else:
        when = f"整批预计 {fmt_time(p['to'])} 跑完（现在有任务在原处跑不了，整批何时跑完推不出）"
    blk_n = _blocked_count(p.get("jobs") or [])
    blk = f"；它挡住了下游 {blk_n} 个依赖任务" if blk_n > 0 else ""
    par_dep = "；原清单的并行窗口被等依赖的行占满" if p.get("par_dep_full") or any(j.get("par_dep_full") for j in p.get("jobs") or ()) else ""
    miss = p.get("needs_miss") or _needs_miss(p.get("jobs") or [])
    if miss:
        shown = "、".join(miss[:3]) + (f" 等 {len(miss)} 个" if len(miss) > 3 else "")
        who = "本机" if p.get("local") else "目标主机"
        cache = f"；{who}当前缺本地文件 {shown}，首次运行会现场重建/拷贝；多车道并行前请先单行预建并用 after= 串起"
    else:
        cache = ""
    dep = [j["name"] for j in p["jobs"] if j.get("dep")]
    tail = f"；带 after= 的 {'、'.join(dep)} 放最后" if dep and len(dep) < len(p["jobs"]) else ""
    lane = p.get("lane") and f"{p['lane'][0].rstrip('/')}/{p['lane'][1]}"
    before_arg = f" --before {p['before']}" if lane and p.get("before") and not dep else ""
    where = (f"插在 {lane} 里 {p['before']} 前面（避开其 after= 阻塞）" if lane and p.get("before") and not dep
             else f"接在 {lane} 后面" if lane else None)
    add_to = _pool_entry_for(p, pool_target, host_pool)
    j0 = p["jobs"][0]
    if p.get("local") and lane:        # 同机挪到另一条早跑完的清单（#110）：车道数不变，原清单在同一台排到别的清单跑完后才跑完
        if add_to:
            return (f"把 {what} 挪到算力池 {add_to} 另一条早跑完的清单（当前落机 {label.get(tid, tid)}，{where}；"
                    f"请用 labmon queue move --to {add_to}:{p['lane'][1]}{before_arg}{tail}）："
                    f"{when}{blk}{par_dep}{cache}{TAIL % fmt_time(t, date=False)}")
        return f"把 {what} 挪到同一台上另一条早跑完的清单（{where}{tail}）：{when}{blk}{par_dep}{cache}{TAIL % fmt_time(t, date=False)}"
    # 新开的是并行清单（offer 的 par，#594）：一条清单同时跑 n 行，一次摊开，不分几轮挪；池入口的 queue new 带 --par，单机登记后 queue par
    n = 1 if lane else int(p.get("par") or 1)
    lanes = f" {n} 条" if n > 1 else "一条"
    par_new = f" --par {n}" if n > 1 else ""
    par_set = f"，再 labmon queue par {tid} 新清单 {n} --root {j0['root']} --project {proj}（同时跑 {n} 行）" if n > 1 else ""
    if p.get("local"):                 # 同机多开一条车道（#43）：剪到新的长期清单，与原清单同目录、同环境
        if add_to:
            # 独占共有池或同池拆分（add_to）须经池入口操作，不带单机专属的 --gpus（#516）
            return (f"在算力池 {add_to}（{label.get(tid, tid)} 有空余）多开{lanes}车道：可用 labmon queue par {add_to} {j0['queue']} <N> 调大并行数，"
                    f"或把 {what} 拆到同目录新清单（labmon queue new {add_to} 新清单.txt --env-from {j0['queue']} --root {j0['root']} --project {proj}{par_new} "
                    f"并 labmon queue move --to {add_to}:新清单.txt{tail}）："
                    f"{when}{blk}{par_dep}{cache}{TAIL % fmt_time(t, date=False)}")
        # 推演只在没吃满的卡上排（offer 的 gpus）：单机登记时照样限卡，否则真放行可能放到吃满的卡上（Codex 审 #63）
        gp = f" --gpus {','.join(map(str, p['gpus']))}" if p.get("gpus") else ""
        return (f"在 {label.get(tid, tid)} 上多开{lanes}车道：把 {what} 剪到同目录新清单（独立 QUEUE_STATE/QUEUE_LOGS，见 alerts.md）并 "
                f"labmon worker add {tid} {j0['root']} 新清单 --project {proj}{gp}{par_set}{tail}："
                f"{when}{blk}{par_dep}{cache}{TAIL % fmt_time(t, date=False)}")
    if add_to:
        if lane:
            return (f"把 {what} 挪到算力池 {add_to}（当前落机 {label.get(tid, tid)}，{where}；"
                    f"请用 labmon queue move --to {add_to}:{p['lane'][1]}{before_arg}{tail}）："
                    f"{when}{blk}{par_dep}{cache}{TAIL % fmt_time(t, date=False)}")
        return (f"把 {what} 拆到算力池 {add_to}（{label.get(tid, tid)} 可承接；用 "
                f"labmon queue new {add_to} 新清单.txt --env-from {j0['queue']} --root {j0['root']} --project {proj}{par_new} "
                f"建独立清单{f'（同时跑 {n} 行）' if n > 1 else ''}并 labmon queue move --to {add_to}:新清单.txt{tail}）："
                f"{when}{blk}{par_dep}{cache}{TAIL % fmt_time(t, date=False)}")
    where = where or (f"新建同目录清单（独立 QUEUE_STATE/QUEUE_LOGS，见 alerts.md）并 "
                      f"labmon worker add {tid} {j0['root']} 新清单 --project {proj}{par_set}")
    return f"把 {what} 挪到 {label.get(tid, tid)}（{where}{tail}）：{when}{blk}{par_dep}{cache}{TAIL % fmt_time(t, date=False)}"


def log_text(msg: str) -> str:
    """服务日志判告警变没变时用的文字：去掉建议句尾的推演时刻（每轮都变，页面与 labmon wait 照样显示它）。"""
    return msg[:-len(TAIL % "00:00")] if TAIL_RE.search(msg) else msg


def _why(hid: str, o: dict, f: float | None, label: dict, t: float) -> str:
    """一台一行也接不了时的原因句：“29（A6000）上本项目 11-09 06:34 后没活，接不了 X：放不下（…）”；整批推不出时不说没活（那台可能正排着
    本项目的活）。o：worker 的一项 offer（why 原因本身，stop 挪到这台排不上的那一行）。"""
    what = f"接不了 {o['stop']}：" if o.get("stop") else "接不了："
    if f is None:
        return f"{label.get(hid, hid)} {what}{o['why']}"
    idle = f" {fmt_time(o['free'])} 后" if o["free"] and o["free"] > t + 60 else ""
    return f"{label.get(hid, hid)} 上本项目{idle}没活，{what}{o['why']}"


def keep_offers(hosts: list[dict], old: dict | None, t: float) -> None:
    """一台这一轮读失败（error、status_error，没 worker stop、不是本机不在内网）时沿用它上一轮的 offers，写进这一轮的主机项 offers_kept
    {t 那份状态写下的时刻（本机时钟）, offers}，连续几轮失败也接得上（照 borrow.check 沿用 borrow_cut 的先例，#25）；那份状态按 STALE_S
    过期（与 worker_up 同一口径）就不再沿用，那台当作不在。old：上一轮的全局快照。"""
    prev = {x["id"]: x for x in (old or {}).get("hosts") or []}
    for e in hosts:
        oe = prev.get(e["id"]) or {}
        if not (e.get("error") or e.get("status_error")) or e.get("stopped") or e.get("lan_off") or oe.get("stopped"):
            continue
        st = oe.get("status") or {}
        kept = ({"t": (old or {}).get("generated", t) - (oe.get("age") or 0), "offers": st.get("offers") or []}
                if oe.get("worker_up") and not oe.get("lan_off") and st else oe.get("offers_kept"))
        if kept and t - kept["t"] < STALE_S:
            e["offers_kept"] = kept


def shared_lists(hosts: list[dict]) -> dict[str, str]:
    """这一轮各主机状态里正被消费的算力池共享清单（worker 状态 shared_lists，#581）{清单路径键（path_key）: 池 id}：
    rebalance.suggest 丢掉同池的拆分建议、dep_chain_wakes 不把还没认领的行算成被某一台挡住，看板 collect 认共享车道都按它。"""
    out: dict[str, str] = {}
    for e in hosts:
        for x in (e.get("status") or {}).get("shared_lists") or []:
            if x.get("root") and x.get("jobs") and x.get("pool"):
                out[path_key(list_path(x["root"], x["jobs"]))] = str(x["pool"])
    return out


def _live(hosts: list[dict]) -> dict:
    """这一轮读到了 worker 状态的主机：{主机: (在跑的 {(目录, 清单, 任务)}, 还会跑的 {(目录, 清单): {任务}})}，核对 offers 里的行还在不在原处。
    算力池共享清单（#581）的候选行来源写成池伪主机（pool:<id>）：按这一轮读到的各消费成员合起来记在池伪主机下，
    在跑的取各台在跑的并集（被哪一台认领了都算不在原处），还会跑的取各台 todo 里没在跑的交集（哪一台说它已不在了都算不在）。"""
    out = {}
    sh_run: dict = {}
    sh_left: dict = {}
    for e in hosts:
        st = e.get("status")
        if st and e.get("worker_up") and not e.get("lan_off") and not e.get("stopped"):
            run = {(j.get("root"), j.get("queue"), j.get("name")) for j in st.get("running") or []}
            out[e["id"]] = (run, {(ln.get("root"), ln.get("queue")): set(ln.get("jobs") or []) for ln in st.get("todo") or []})
            for x in st.get("shared_lists") or []:
                if not (x.get("pool") and x.get("root") and x.get("jobs")):
                    continue
                ph, k = pool_host_id(str(x["pool"])), (x["root"], x["jobs"])
                sh_run.setdefault(ph, set()).update(r for r in run if same_list({"root": r[0], "jobs": r[1]}, *k))
                todo = set().union(*[set(ln.get("jobs") or []) for ln in st.get("todo") or []
                                     if ln.get("root") and same_list({"root": ln["root"], "jobs": ln.get("queue")}, *k)])
                left = sh_left.setdefault(ph, {})
                left[k] = todo if k not in left else left[k] & todo
    for ph, left in sh_left.items():
        if ph in out:
            continue
        run = sh_run.get(ph) or set()
        runk = {(k[0], k[1], r[2]) for k in left for r in run if same_list({"root": r[0], "jobs": r[1]}, *k)}
        out[ph] = (runk, {k: v - {n for (a, b, n) in runk if (a, b) == k} for k, v in left.items()})
    return out


def _live_busy(hosts: list[dict]) -> dict[str, set[str]]:
    """这一轮读到了 worker 状态的主机上此刻正在跑（含 external）的清单键集合（与 pool.py:tick 同口径，复用 worker.pure.path_key/list_path，#516）。"""
    out: dict[str, set[str]] = {}
    for e in hosts:
        st = e.get("status")
        if st and e.get("worker_up") and not e.get("lan_off") and not e.get("stopped"):
            out[e["id"]] = {
                path_key(list_path(j["root"], j["queue"]))
                for j in (st.get("running") or []) + (st.get("external") or [])
                if j.get("root") and j.get("queue")
            }
    return out


def _src_lane_busy(j: dict, live_busy: dict[str, set[str]]) -> bool:
    """判断池清单拆分候选所在源清单此刻是否在原机已开跑（#516）：
    原主机本轮在线时以实时 running+external 为准（原机刚跑完变为未开跑立刻截断，留给 pool.tick 整条窃取）；
    原主机本轮未读到时回退核对 worker 透传的 src_busy。"""
    sh = j.get("host")
    if sh in live_busy:
        r, q = j.get("root"), j.get("queue")
        return bool(r and q and path_key(list_path(r, q)) in live_busy[sh])
    return bool(j.get("src_busy"))


def _fresh(o: dict, live: dict) -> dict:
    """offer 截到第一行已不在原处的前面（这一轮读到的那台状态里它已在跑、或已不在那条清单的 todo：剪过、跑完了；前 k 行的数仍然成立）。
    那台这一轮没读到的不核对。"""
    for i, j in enumerate(o["jobs"]):
        src = live.get(j["host"])
        if src and ((j["root"], j["queue"], j["name"]) in src[0] or j["name"] not in src[1].get((j["root"], j["queue"]), ())):
            return dict(o, jobs=o["jobs"][:i])
    return o


def _host_person_weights(hosts: list[dict], pm: dict[str, dict], sw: dict | None) -> dict[str, dict[str, float]]:
    """每台目标主机各自生效的人员权重映射（#455）：
    - 属于配置算力池的主机严格取该池的 member_weights 映射（未配为空 dict 即均分）；
    - 存在配置算力池时的池外主机严格按均分（仅叠加显式 sw.person_weight，不借用任何算力池权重）；
    - 未配置算力池（或主机不属于 pm 中的池）时，仅读取该目标主机自身上报的 status.share.person_weight（叠加显式 sw.person_weight），
      绝不跨主机借用全站最新上报的 person_weight，避免上报先后影响排序或跨池污染。"""
    sw_pw = dict((sw or {}).get("person_weight") or {})
    _, host_pool, _, _ = _pool_maps(hosts, pm or {})
    pool_pw: dict[str, dict[str, float]] = {}
    if pm:
        has_mw = any(pcfg.get("member_weights") for pcfg in pm.values())
        if has_mw:
            from . import fleet as F, users as U
            try:
                fcfg = F.conf()
            except ConfigError:
                fcfg = None
            users_map = U._read().get("users") or {}
            names = U.people_of(users_map)
            for pid, pcfg in pm.items():
                mw = pcfg.get("member_weights") or {}
                pool_pw[pid] = F.pool_person_weights(mw, fcfg, users_map=users_map, names=names) if mw else {}
        else:
            pool_pw = {pid: {} for pid in pm}
    out: dict[str, dict[str, float]] = {}
    for e in hosts:
        hid = e["id"]
        pid = host_pool.get(str(hid))
        if pid and pid in pool_pw:
            out[hid] = pool_pw[pid]
        elif pm:
            out[hid] = dict(sw_pw)
        else:
            own_pw = ((e.get("status") or {}).get("share") or {}).get("person_weight") or {}
            out[hid] = {**own_pw, **sw_pw}
    return out


def _host_owner_projects_map(hosts: list[dict], cfg_by_id: dict[str, dict] | None = None) -> dict[str, set[str]]:
    """解析每台个人共享独立机生效的机主项目集合（#545，复用 overview._host_owner_projects 唯一口径）：
    - 优先按主机配置调用 overview._host_owner_projects(cfg_h)；
    - 配置未提供共享个人机信息时（如离线夹具/旧调用方），回退读 worker 上报的 status.share.owner_projects。"""
    out: dict[str, set[str]] = {}
    owner_projs_fn = None
    for e in hosts:
        hid = e["id"]
        cfg_h = (cfg_by_id or {}).get(str(hid), e)
        op = None
        if not cfg_h.get("member_auto") and is_personal_host(cfg_h) and host_shared_users(cfg_h):
            if owner_projs_fn is None:
                from .overview import _host_owner_projects
                owner_projs_fn = _host_owner_projects
            op = owner_projs_fn(cfg_h)
        if not op:
            raw = ((e.get("status") or {}).get("share") or {}).get("owner_projects")
            if isinstance(raw, (list, tuple, set)):
                op = [str(x) for x in raw if x]
        if op:
            out[hid] = set(op)
    return out


def _rank_ctx(hosts: list[dict], sw: dict | None, t: float, pm: dict[str, dict] | None = None,
              cfg_by_id: dict[str, dict] | None = None):
    """构造全局联合规划复用的 fair_key 上下文（#289/#455/#545）：
    share 用量/项目权重口径与 overview.sched_view 一致（排除 ephemeral，优先非 standalone 的最新 share）；
    人员权重按各目标主机所属算力池独立解析（_host_person_weights），个人共享独立机补传 owner_projects 对齐机主非抢占优先位；
    返回 (proj_key, charge_use)：每轮定案后经 charge_use 累加虚拟卡·时并刷新 person_use，避免冷启动/低用量阶段单人多项目垄断多台空机；
    冷启动 use=0 打平时以 -_person_weight 为第一 tie-breaker，先让高权重用户拿到第 1 台，累加虚拟卡·时后第 2 台自动让给其他用户。"""
    valid = [h for h in hosts if not h.get("ephemeral")]
    cluster = [h["status"] for h in valid if not h.get("standalone") and (h.get("status") or {}).get("share")]
    sts = cluster or [h["status"] for h in valid if (h.get("status") or {}).get("share")]
    sh = max(sts, key=lambda s: s.get("t", 0))["share"] if sts else {}
    sw = sw or {}
    w = {**(sh.get("weight") or {}), **(sw.get("weight") or {})}
    own = dict(sw.get("owner") or {})
    use = dict(sh.get("use") or {})
    focus = set(sw.get("focus") or ())
    for h in valid:
        for o in (h.get("status") or {}).get("overrides") or []:
            if o.get("kind") == "focus" and o.get("target") and (o.get("until") is None or o["until"] > t):
                focus.add(o["target"])
    tot = person_use({"own": own}, use)
    pw_by_host = _host_person_weights(hosts, pm or {}, sw)
    op_by_host = _host_owner_projects_map(hosts, cfg_by_id)

    def proj_key(proj: str, target_hid: str | None):
        pol = {"own": own, "w": w, "pw": pw_by_host.get(target_hid) or {} if target_hid else {}}
        op = op_by_host.get(target_hid) if target_hid else None
        if op:
            pol["owner_projects"] = op
        pw_val = _person_weight(pol, own.get(proj))
        return (fair_key({"project": proj, "since": 0.0}, focus, pol, use, tot), -pw_val, -float(w.get(proj) or 1.0), proj)

    def charge_use(proj: str, card_hours: float) -> None:
        if card_hours > 0:
            use[proj] = use.get(proj, 0.0) + card_hours
            tot.clear()
            tot.update(person_use({"own": own}, use))

    return proj_key, charge_use


def _job_ngpu(j: dict) -> int:
    """挪入候选任务的占卡数：读取 worker 透传的 ngpu（旧 worker 缺省按 1，纯 CPU 为 0）。"""
    v = j.get("ngpu")
    return 1 if v is None else max(0, int(v))


def _job_slots(j: dict, cap: int) -> int:
    """挪入候选任务在目标机占用的并发槽位数（#545）：整机独占占满全槽，否则按实际 ngpu（至少 1 槽、不超过 cap）。"""
    c = max(1, cap)
    if j.get("excl") == "host":
        return c
    return min(c, max(1, _job_ngpu(j)))


def _lanes(o: dict, k: int) -> int:
    """offer o 挪前 k 行时在目标机上同时至多占几条车道（#594）：新开的并行清单（lane 为空、带 par）取 min(par, k)，其余（串行新清单、
    接在已有清单后面）为 1。全局联合规划扣槽（_apply_reserved、_reserve_target）与建议句里的并行数都按它。"""
    return max(1, min(int(o.get("par") or 1), k)) if not o.get("lane") else 1


def _need_slots(o: dict, k: int, cap: int) -> int:
    """offer o 挪前 k 行在目标机上要占的并发槽位数（#545/#594）：前 k 行里最大的单行槽位（_job_slots）× 同时跑的条数（_lanes），不超过 cap。"""
    one = max((_job_slots(j, cap) for j in o["jobs"][:k]), default=1)
    return min(max(1, cap), one * _lanes(o, k))


def _host_cutoff(e: dict) -> float | None:
    """目标主机当前生效的最早截止时刻（borrow / lease / renew 等 deadline override，与 worker.cutoff 同口径，#545）。"""
    ovrs = (e.get("status") or {}).get("overrides") or []
    ds = [float(o["at"]) for o in ovrs if o.get("kind") == "deadline" and o.get("at") is not None]
    return min(ds) if ds else None


def _plan_charge(best: dict, orig_o: dict, t: float, total_gpus: int) -> float:
    """计算本次定案挪法的新增预计 GPU 卡·时（#545）：同机挪到已有清单不新增算力记 0；
    优先读取 worker 基于 simulate() 实际运行区间 (t1 - t0) 与唯一实现 card_share() 透传的累计 charge（排除排队等待时间）；
    仅对未升级老版本 worker 缺 charge 字段时，回退按时间跨度 × card_share / (excl="host" | ngpu) 估算。"""
    if best.get("local") and best.get("lane"):
        return 0.0
    k = len(best["jobs"])
    if k > 0:
        ch = orig_o["jobs"][k - 1].get("charge")
        if isinstance(ch, (int, float)) and not isinstance(ch, bool):
            return max(0.0, float(ch))
    if not best.get("local") and best.get("lane") and not best.get("before"):
        base0 = max(t, orig_o["free"]) if orig_o.get("free") is not None else t
    else:
        base0 = t
    prev_t = float(base0)
    hours = 0.0
    for j in orig_o["jobs"][:k]:
        end_t = float(j["end"])
        dt = max(0.0, end_t - prev_t)
        prev_t = max(prev_t, end_t)
        cs = j.get("card_share")
        if isinstance(cs, (int, float)) and not isinstance(cs, bool):
            cards = max(0.0, float(cs))
        else:
            cards = max(1, total_gpus) if j.get("excl") == "host" else _job_ngpu(j)
        hours += (dt / 3600.0) * cards
    return hours


def _host_cap(e: dict, host_offers: list[dict]) -> int:
    """目标主机当前可用于承接新挪入车道的并发槽位数（#289）：
    取空闲卡数（总卡数减非占位在跑任务已占卡数）与本轮该主机 offers 中 room.lanes 最大值，至少为 1。"""
    st = e.get("status") or {}
    gpus = (st.get("info") or {}).get("gpus") or []
    if gpus:
        busy = {g for j in st.get("running") or [] if not is_hold(j.get("name")) for g in (j.get("gpus") or ())}
        idle_cards = max(0, len(gpus) - len(busy))
    else:
        idle_cards = 0
    max_room = max(((o.get("room") or {}).get("lanes") or 0 for o in host_offers), default=0)
    return max(1, idle_cards, max_room)


def _apply_reserved(o: dict, res: dict | None, t: float, cutoff: float | None = None) -> dict:
    """在评估低优项目对目标机的 offer 前，叠加高优项目已选定挪入该机的虚拟负载（#289/#545）：
    - 同机挪到另一条已有清单（local 且 lane 非 None）不新增车道，不扣减；
    - 按前 i 行的槽位需求（最大的单行 ngpu / excl="host" × 并行清单同时跑的条数，_need_slots，#594）取最早可用槽位组延迟 shift，将 jobs[i]["end"]（及目标机本有排队时的 own）往后平移 shift；
    - 平移后若目标机存在借用/续租截止时间 cutoff 且新预计结束超截止，截断超截止行（首行即超则不再输出）；
    - 目标机已被高优项目占用（used > 0）时清除 idle，并将 room["lanes"] 扣减 used（扣至 0 则清掉 room）。"""
    if not res or res["used"] <= 0 or (o.get("local") and o.get("lane")):
        return o
    sorted_slots = sorted(res["slots"])
    cap = len(sorted_slots)
    o2 = dict(o)
    has_own = o.get("free") is not None and o["free"] > t
    cur_shift = 0.0
    new_jobs = []
    for i, j in enumerate(o["jobs"]):
        shift = max(cur_shift, sorted_slots[_need_slots(o, i + 1, cap) - 1])
        cur_shift = shift
        new_end = j["end"] + shift
        if shift > 0 and cutoff is not None and new_end > cutoff:
            break
        if shift > 0:
            new_jobs.append(dict(j, end=new_end,
                                 own=(j["own"] + shift if has_own and j.get("own") is not None else j.get("own"))))
        else:
            new_jobs.append(j)
    o2["jobs"] = new_jobs
    o2["idle"] = False
    if o.get("room"):
        rem = max(0, (o["room"].get("lanes") or 0) - res["used"])
        o2["room"] = dict(o["room"], lanes=rem) if rem > 0 else None
    return o2


def _reserve_target(reserved: dict, tid: str, best: dict, orig_o: dict, t: float) -> None:
    """高优项目选定往 tid 挪前 k 行后，按实际占卡数/整机独占（新开并行清单再乘同时跑的条数，_need_slots，#594）扣减对应数量最早可用槽位并递增已占槽位数（#289/#545）。
    同机挪到另一条已有清单（local 且 lane 非 None）不新增车道，不扣减。"""
    if best.get("local") and best.get("lane"):
        return
    res = reserved.get(tid)
    if not res:
        return
    k = len(best["jobs"])
    orig_end = orig_o["jobs"][k - 1]["end"]
    if not best.get("local") and best.get("lane") and not best.get("before"):
        base0 = max(t, orig_o["free"]) if orig_o.get("free") is not None else t
        span = max(0.0, orig_end - base0)
    else:
        span = max(0.0, orig_end - t)
    cap = len(res["slots"])
    need_slots = _need_slots(orig_o, k, cap)
    picked = sorted(range(cap), key=lambda idx: res["slots"][idx])[:need_slots]
    start_shift = max(res["slots"][idx] for idx in picked)
    for idx in picked:
        res["slots"][idx] = start_shift + span
    res["used"] += need_slots


def _norm_dir_entry(d: object, t: float) -> dict | None:
    """校验并规整一条未过期的跨主机方向记录 {src, dst, t}。"""
    if not isinstance(d, dict) or not d.get("dst") or not d.get("src") or d.get("t") is None:
        return None
    dt = float(d["t"])
    if t - dt >= REV_COOL_S:
        return None
    raw_src = [d["src"]] if isinstance(d["src"], str) else list(d["src"])
    srcs = sorted({str(s) for s in raw_src if s})
    if not srcs:
        return None
    return {"src": srcs, "dst": str(d["dst"]), "t": dt}


def _merge_dirs(entries: list[dict], t: float) -> list[dict]:
    """合并未过期跨主机方向记录列表，按 (src, dst) 去重保留最新时间戳并按时间升序输出（#545）。"""
    best: dict[tuple[tuple[str, ...], str], dict] = {}
    for raw in entries:
        e = _norm_dir_entry(raw, t)
        if not e:
            continue
        k = (tuple(e["src"]), e["dst"])
        if k not in best or e["t"] >= best[k]["t"]:
            best[k] = e
    return sorted(best.values(), key=lambda x: (x["t"], x["dst"], x["src"]))


def _prev_dirs(was: dict | None, t: float) -> list[dict]:
    """从上一轮项目建议取未过期的跨主机方向冷却表 [{src, dst, t}, ...]（#297/#545）。"""
    if not isinstance(was, dict):
        return []
    raw: list = []
    if isinstance(was.get("dirs"), list):
        raw.extend(was["dirs"])
    # 兼容旧 snapshot.json 单条 dir 字段（#545 2026-12-03 起改写 dirs，2026-12-10 后可删）
    if isinstance(was.get("dir"), dict):
        raw.append(was["dir"])
    return _merge_dirs(raw, t)


def _prev_pool_cool(was: dict | None, t: float) -> dict[str, float]:
    """从上一轮项目建议取未过期的同池拆分/落机冷却表 {pool_id: t}（#569）。"""
    if not isinstance(was, dict) or not isinstance(was.get("pool_cool"), dict):
        return {}
    out: dict[str, float] = {}
    for pid, ts in was["pool_cool"].items():
        if pid and isinstance(ts, (int, float)) and not isinstance(ts, bool) and t - float(ts) < REV_COOL_S:
            out[str(pid)] = float(ts)
    return out


def _is_same_pool_split(opt: dict, host_pool_id: dict[str, str]) -> str | None:
    """判断候选 opt 是否为同池跨机拆清单建议，是则返回该池 id，否则返回 None（#569）。"""
    if opt.get("local"):
        return None
    tp = host_pool_id.get(str(opt.get("target") or ""))
    if tp and any(str(j.get("src_pool") or "") == tp for j in opt.get("jobs") or ()):
        return tp
    return None


def _free_hosts(hosts: list[dict]) -> set[str]:
    """此刻有空卡可接的在线主机（复用 pool._free_gpu_count 唯一口径）：有屏障的主机空着的卡是给屏障腾的，不算（pure.barrier_of，#592）。
    同池拆分冷却只按目标机自己有没有空卡豁免（#569/#580）。"""
    out: set[str] = set()
    for e in hosts:
        st = e.get("status") or {}
        if (e.get("worker_up") and not e.get("error") and not e.get("lan_off") and not e.get("stopped")
                and barrier_of(st) is None and _free_gpu_count(st) > 0):
            out.add(str(e["id"]))
    return out


def _ramping(prev: dict, pool_moves: list[dict] | None, pool_recv: dict[str, float] | None, t: float) -> set[str]:
    """近 UNDER_GRACE_S 内刚接到清单的主机（#580）：池落机/搬移（pool.recent_recv 读的 _note_move 记录，加同轮 pool_moves），
    以及各项目上一轮跨机挪法建议的目标（dirs 的 dst，建议展示期间每轮刷新、照做后从最后一次展示起算）。
    这些主机上新任务的利用率还在爬坡，低利用率不算“吃不满”的证据。"""
    recv: dict[str, float] = {}

    def _add(h, ts):
        if h and not is_pool_id(str(h)) and isinstance(ts, (int, float)) and not isinstance(ts, bool) and t - float(ts) < UNDER_GRACE_S:
            recv[str(h)] = max(recv.get(str(h), 0.0), float(ts))
    for h, ts in (pool_recv or {}).items():
        _add(h, ts)
    for m in pool_moves or ():
        if isinstance(m, dict):
            _add(m.get("dst"), t if m.get("t") is None else m["t"])
    for was in (prev or {}).values():
        for d in _prev_dirs(was, t):
            _add(d["dst"], d["t"])
    return set(recv)


def _under_ok(proj: str, was: dict | None, opt: dict, under: dict, ramping: set[str], live: dict) -> bool:
    """候选 opt 的目标机本身吃不满（_under）、可按吃不满放宽门槛、豁免同池冷却、写 room 句首（#145/#544/#580）：
    刚接到清单还在爬坡宽限期（_ramping）的不算，正在展示的同一条建议（_is_same_active）照旧，不闪烁。"""
    tid = opt["target"]
    return tid in under and (tid not in ramping or _is_same_active(proj, was, opt, live))


def _is_same_active(proj: str, was: dict | None, opt: dict, live: dict) -> bool:
    """判断候选 opt 是否沿用上一轮正在展示、还没照做的同一条跨机建议：同一目标，且 move_key 相同（含目标、源主机、清单与第一行），
    或上一轮那批行这一轮在原处都还在、没开跑（_not_acted：来源几条清单完工时刻相近、谁排最晚每轮在换，第一行跟着换，不算新的一条，#594）。
    即使上一轮展示告警 key 因吃不满改写为 rebalance:<项目>:room:... 也不误判闪烁；照做剪走了那批行（或来源这一轮没读到、核对不了）
    换了清单或第一行的仍正常受冷却与爬坡宽限期约束（#569/#580）。"""
    if not isinstance(was, dict) or not was.get("key") or was.get("est") or was.get("local") or opt.get("local"):
        return False
    if not was.get("target") or not was.get("jobs") or not opt.get("target") or not opt.get("jobs"):
        return False
    if str(was["target"]) != str(opt["target"]):
        return False
    return move_key(proj, was) == move_key(proj, opt) or _not_acted(was["jobs"], live)


def _not_acted(jobs: list, live: dict) -> bool:
    """上一轮建议挪的那批行这一轮在原处都还在（来源这一轮读到了、行还在那条清单的 todo 里、没开跑）：会话还没照做（#594）。
    来源有一台这一轮没读到的核对不了，不算（同 _fresh 的口径，但读不到时取保守的一边）。"""
    for j in jobs:
        src = live.get(j.get("host"))
        if not src or (j.get("root"), j.get("queue"), j.get("name")) in src[0] or j.get("name") not in src[1].get((j.get("root"), j.get("queue")), ()):
            return False
    return True


def _guest_stuck_lanes(hosts: list[dict]) -> set[str]:
    """借用机持续受阻（guest.stuck 为真且推演车道标为非依赖卡住）的车道键集合（#333）：与 borrow_cut 一并豁免反向冷却。"""
    out: set[str] = set()
    for e in hosts:
        st = e.get("status") or {}
        if not (st.get("guest") or {}).get("stuck"):
            continue
        for ln in (st.get("plan") or {}).get("lanes") or []:
            if ln.get("kind") == "queue" and ln.get("stuck") and not ln.get("stuck_dep") and ln.get("root") and ln.get("queue"):
                out.add(f"{e['id']}|{ln['root']}|{ln['queue']}")
    return out


def _reaches(srcs: set[str], dst: str, edges: list[tuple[str, str]]) -> bool:
    """有向边 edges 里从 dst 出发能否走回 srcs 中任一节点（2 机反向或 3+ 机有向环，_is_reverse 用）。"""
    adj: dict[str, set[str]] = {}
    for a, b in edges:
        adj.setdefault(a, set()).add(b)
    seen = {dst}
    stack = [dst]
    while stack:
        cur = stack.pop()
        for nxt in adj.get(cur) or ():
            if nxt in srcs:
                return True
            if nxt not in seen:
                seen.add(nxt)
                stack.append(nxt)
    return False


def _is_reverse(opt: dict, pdirs: list[dict], urgent: set[str], host_pool_id: dict[str, str] | None = None) -> bool:
    """候选跨主机挪法是否在冷却窗内与已有跨机方向构成 2 机反向或 3+ 机有向环，且非 borrow_cut / 持续 guest_block 紧急抢救（#297/#333/#545）。
    先按主机判；再把算力池成员与池伪主机 pool:<id> 归成一个池节点判一遍（#595）：池内各台对“往哪挪”是一个整体，
    “池内某台 → 外部主机”之后“外部主机 → 池内另一台”同样算反向。池内互挪在池节点上是自环，不进第二遍（同池拆分只按主机判）。
    只在判定时归并，dirs 的记录与展示照旧按主机。"""
    if not pdirs or opt.get("local"):
        return False
    if {_lane(j) for j in opt["jobs"]} & urgent:
        return False
    srcs = {str(j["host"]) for j in opt["jobs"]}
    dst = str(opt["target"])
    if _reaches(srcs, dst, [(s, d["dst"]) for d in pdirs for s in d["src"]]):
        return True
    if not host_pool_id:
        return False

    def node(h: str) -> str:
        pid = host_pool_id.get(h)
        return pool_host_id(pid) if pid else h
    nd = node(dst)
    psrcs = {node(s) for s in srcs} - {nd}
    edges = [(node(s), node(d["dst"])) for d in pdirs for s in d["src"] if node(s) != node(d["dst"])]
    return bool(psrcs) and _reaches(psrcs, nd, edges)


def _priv_host_allows_project(cfg_h: dict, proj: str, owner_fn) -> bool:
    """个人主机（含已共享的个人独立主机与 member_auto）是否允许项目 proj 参与负载均衡/链路建议（#236/#479/#481）。"""
    if not is_personal_host(cfg_h):
        return True
    po = owner_fn(proj) if owner_fn else None
    if po:
        return not is_other_private_host(cfg_h, po)
    return is_admin_private_host(cfg_h)


def _host_allows_project(e: dict, proj: str, cfg_by_id: dict[str, dict], scope_h: list[dict],
                         scope_known: set[str], pm: dict[str, dict], owner_fn,
                         scope_cache: dict[str, dict]) -> bool:
    """主机 e 是否允许项目 proj 使用（唯一口径，suggest 与 dep_chain_wakes 共用，#545）：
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


def suggest(hosts: list[dict], prev: dict | None, t: float, sw: dict | None = None, *,
            scope_hosts: list[dict] | None = None, pool_map: dict[str, dict] | None = None,
            pool_moves: list[dict] | None = None, pool_recv: dict[str, float] | None = None) -> dict:
    """各项目的挪法建议 {项目: 建议}。hosts：工作台这一轮的各主机（worker 状态在 status，借用的 borrow.late 已由 borrow.check 补上）；
    prev：上一轮的结果（滞回用）；sw：当前调度设置（weight、focus、owner，用于全局联合规划排序，缺省时从 hosts 的 share 回退）。
    只读 worker 在跑、状态新鲜、这轮连上了的主机（过期、worker stop 过的不读；本机不在内网时 overview 沿用上一轮的结果）；
    这轮读失败的读 keep_offers 沿用的 offers_kept。offers 里已不在原处的行按这一轮读到的来源状态截掉（_fresh）。
    多项目全局联合规划（#289/#455/#545）：通过 _rank_ctx（复用 fair_key + person_use，按竞争目标机所属算力池独立解析人员权重并补传共享个人机 owner_projects）
    逐轮在各目标机上决出胜出项目，高优项目选定目标机后经 charge_use 累加虚拟卡·时、经 _reserve_target / _apply_reserved 按实际占卡数/整机独占扣减该机并发槽位、
    平移后续低优项目发往同一目标机的 end/own（超 cutoff 则截断）并清除/扣减 idle/room，消除多项目同时瞄准同一空闲机互相打架，同时避免跨池权重串扰。
    key 带挪法（move_key：目标与第一行，#109）：同一挪法一直在、推演在抖时只叫醒一次，换目标、换清单、第一行换了算新的。
    报过真实挪法建议（排除 :est 缺估时告警）的项目门槛减半（滞回）；上一轮的目标主机仍够门槛、跑完的时刻比最优的晚不到 STICK_S 时沿用它，免得几台一样空时每轮换一句。
    建议 {key 告警 key, target 挪到哪台, lane 接在它哪条清单后面, before 插在那条清单里哪一行前面（它写了依赖；None 接在末尾）,
    jobs [{host, root, queue, name, there, rest, end, own, dep 这一行写了 after=}], from 原来整批何时跑完
    （推不出为 None）, to 挪后（推不出为 None）, cut 其中被借用约定挡住的清单 ["主机|目录|清单"], local 是不是同机的挪法（lane 为 None 是多开一条车道，否则挪到同一台的那条清单）,
    par 新开的那条是并行清单时同时跑几行（offer 的 par 与挪的行数取小，_lanes；串行的不带，#594）, text}；
    pool_recv：近 UNDER_GRACE_S 内池落机/搬移到各主机的时刻（pool.recent_recv），与 pool_moves、各项目 dirs 一起定爬坡宽限期（_ramping，#580）。
    有吃不满的主机（_under，#145；目标机在爬坡宽限期内的不算，正在展示的同一条除外，#580）时那台的挪法门槛放宽到 GAIN_MIN_S，建议另带 room {hosts {主机: 还能开几条}, busy {主机: 吃满程度 %}, lanes 合计, rows 本项目还有几行排队}、
    句首加 _room_text，不是按整批门槛收下的 key 换成 rebalance:<项目>:room:<主机,…>（带 loose: True 的是放宽门槛收下的）；
    整批没有够门槛的挪法、而有一台空着（offer 的 idle）时按行比（_idle_gain，#62）：建议另带 idle: True、there 这几行在原处最早何时跑完（说不出为 None）、
    done 挪过去后何时都跑完；挪不了的 {why [每台一句], from}；
    没有可挪的、却有一台有空（这个项目早就没活，或同机能多开车道）只因挪来的那一行没有估时推演算不出（offer 的 nodur）时，
    {key "rebalance:<项目>:est", est: True, text 让会话写 est_min= 或 fit --list, why, from}（#43；同样只给会话、只叫醒一次）；都没有的项目不列。"""
    prev = prev or {}
    label = {e["id"]: e.get("label") or e["id"] for e in hosts}
    late = {f"{e['id']}|{x.get('root')}|{x.get('queue')}" for e in hosts for x in (e.get("borrow") or {}).get("late") or []}
    urgent = late | _guest_stuck_lanes(hosts)
    offs: dict = {}
    host_offs: dict[str, list[dict]] = {}
    live = _live(hosts)
    live_busy = _live_busy(hosts)
    if scope_hosts is None:
        cfg_hosts = active_hosts()
        scope_h = cfg_hosts if cfg_hosts else hosts
    else:
        scope_h = scope_hosts
    cfg_by_id = {str(x["id"]): x for x in scope_h if isinstance(x, dict) and x.get("id")}
    has_priv = any(is_personal_host(cfg_by_id.get(str(e["id"]), e)) for e in hosts)
    owner_fn = None
    if has_priv:
        from . import users as U
        owner_fn = U.owner_of
    scope_known = {str(h["id"]) for h in scope_h if isinstance(h, dict) and h.get("id")}
    pm, host_pool_id, excl_hosts, pool_target = _pool_maps(hosts, pool_map)
    free_hosts = _free_hosts(hosts)
    ramping = _ramping(prev, pool_moves, pool_recv, t)
    shared = shared_lists(hosts)
    moved_pool_projs: set[tuple[str, str]] = set()
    pool_move_dirs: dict[str, list[dict]] = {}
    pool_move_ts: dict[str, dict[str, float]] = {}
    for m in pool_moves or ():
        if not isinstance(m, dict):
            continue
        mp, mpid = m.get("project"), m.get("pool")
        if not mp or not mpid:
            continue
        mp_s, mpid_s = str(mp), str(mpid)
        mt = float(m["t"]) if m.get("t") is not None else t
        moved_pool_projs.add((mp_s, mpid_s))
        pool_move_ts.setdefault(mp_s, {})[mpid_s] = max(pool_move_ts.get(mp_s, {}).get(mpid_s, 0.0), mt)
        msrc, mdst = m.get("src"), m.get("dst")
        if msrc and mdst and not is_pool_id(str(msrc)) and not is_pool_id(str(mdst)) and str(msrc) != str(mdst):
            pool_move_dirs.setdefault(mp_s, []).append({"src": [str(msrc)], "dst": str(mdst), "t": mt})
    scope_cache: dict[str, dict] = {}
    host_cutoffs = {e["id"]: _host_cutoff(e) for e in hosts}
    host_ngpus = {e["id"]: max(1, len(((e.get("status") or {}).get("info") or {}).get("gpus") or [])) for e in hosts}
    for e in hosts:
        st = e.get("status") or {}
        if e.get("worker_up") and not e.get("lan_off") and not e.get("stopped"):
            got = st.get("offers") or []
        else:
            got = (e.get("offers_kept") or {}).get("offers") or []
        eid = str(e["id"])
        tgt_pool = host_pool_id.get(eid)
        tgt_excl = eid in excl_hosts
        for o in got:
            proj = o["project"]
            fo = _fresh(o, live)
            jobs_fresh = fo.get("jobs") or []
            # 算力池共享清单（#581）：同池成员本来就逐行认领，不拆、不补车道；切换前缓存（offers_kept、按整条算的旧 offers）里同池的建议一并丢掉。
            # 池外的主机（独立、借来的、别的池）可以接走还没认领的行（worker 只给这些行），按普通清单处理
            if any((sh := shared.get(path_key(list_path(j.get("root") or "", j.get("queue") or "")))) and (fo.get("local") or tgt_pool == sh)
                   for j in jobs_fresh):
                continue
            job_pool_items = [j for j in jobs_fresh if j.get("src_pool") and not shared.get(path_key(list_path(j.get("root") or "", j.get("queue") or "")))]
            end_pool_vals = {str(v) for v in (fo.get("end_pools") or {}).values() if v}
            if job_pool_items:
                # 共有算力池来源双保险（#498/#516）：
                # - 池外主机（tgt_pool is None）：允许跨机分流（禁 local 与独占目标）；
                # - 池内主机（tgt_pool 非空）：仅放行「同池 + 新建独立清单（lane=None）+ 每条池源清单在原机已开跑（busy=True）」，
                #   拦截跨池、塞入已有清单及未开跑同池清单（留给 pool.tick 整条窃取）。
                if tgt_pool is None:
                    if fo.get("local") or tgt_excl:
                        continue
                else:
                    if fo.get("lane"):
                        continue
                    if not all(str(j["src_pool"]) == tgt_pool and _src_lane_busy(j, live_busy) for j in job_pool_items):
                        continue
            elif not jobs_fresh and end_pool_vals:
                if fo.get("local") or tgt_excl or tgt_pool:
                    continue
            if not _host_allows_project(e, proj, cfg_by_id, scope_h, scope_known, pm, owner_fn, scope_cache):
                continue
            offs.setdefault(proj, []).append((e["id"], fo))
            host_offs.setdefault(e["id"], []).append(fo)
    reserved = {e["id"]: {"slots": [0.0] * _host_cap(e, host_offs.get(e["id"], [])), "used": 0} for e in hosts}
    proj_key, charge_use = _rank_ctx(hosts, sw, t, pm, cfg_by_id)
    out = {}

    def _eval_proj(proj: str):
        raw_xs = offs[proj]
        xs_pairs = [(hid, _apply_reserved(o, reserved.get(hid), t, cutoff=host_cutoffs.get(hid)), o) for hid, o in raw_xs]
        xs = [(hid, o) for hid, o, _ in xs_pairs]
        was = prev.get(proj) or {}
        pdirs = _merge_dirs(_prev_dirs(was, t) + pool_move_dirs.get(proj, []), t)
        pcool = _prev_pool_cool(was, t)
        for mpid, mt in (pool_move_ts.get(proj) or {}).items():
            if t - mt < REV_COOL_S:
                pcool[mpid] = max(pcool.get(mpid, 0.0), mt)
        opts, why, est, idles = [], [], [], []
        half = 0.5 if was.get("key") and not was.get("est") else 1
        under = _under(xs, set(((was.get("room") or {}).get("hosts")) or ()))
        for hid, o, orig_o in xs_pairs:
            f = _top(list(o["ends"].values()) + [o["free"]])
            most = None                    # 这台空着时按行比成立的最多几行（#62）
            for k in range(1, len(o["jobs"]) + 1):
                new = _finish(o, k)
                if f is not None and new is not None and new > f:
                    continue
                opt = {"target": hid, "lane": o["lane"],
                       "before": None if any(j.get("dep") for j in o["jobs"][:k]) else o.get("before"),
                       "jobs": o["jobs"][:k], "from": f, "to": new,
                       "local": bool(o.get("local")), "gpus": o.get("gpus"), "_orig": orig_o}
                if _lanes(o, k) > 1:           # 新开的是并行清单：这 k 行同时至多跑几行（#594）
                    opt["par"] = _lanes(o, k)
                if _is_reverse(opt, pdirs, urgent, host_pool_id):
                    continue
                sp = _is_same_pool_split(opt, host_pool_id)
                if sp and not ({_lane(j) for j in opt["jobs"]} & urgent):
                    # 同轮 pool.tick() 刚为本项目做过池落机/搬移：旧快照与 offers 已过时，本轮抑制同池跨机拆清单（#569）
                    if (proj, sp) in moved_pool_projs:
                        continue
                    # 冷却窗内只按目标机自己豁免：它有空卡（屏障留的不算），或它本身吃不满且不在爬坡宽限期；
                    # 同池别的主机有空卡、吃不满不放开往满载机的拆分（#580）。仅对需要 GPU 的候选抑制顺向链式连续拆碎清单
                    # （纯 CPU 候选不受 GPU 满载冷却误拦，沿用正在展示的同一活跃建议不闪烁，#569）
                    needs_gpu = any(_job_ngpu(j) > 0 for j in opt["jobs"])
                    if (needs_gpu and sp in pcool and hid not in free_hosts and not _under_ok(proj, was, opt, under, ramping, live)
                            and not _is_same_active(proj, was, opt, live)):
                        continue
                there = _idle_gain(o["jobs"][:k], GAIN_MIN_S * half) if o.get("idle") and not o.get("local") else False
                if there is not False:
                    most = dict(opt, idle=True, there=there, done=o["jobs"][k - 1]["end"])
                if new is None:
                    continue
                if f is not None and f - new < _need(f, t) * half:
                    # 这台吃不满（#145）：整批早 GAIN_MIN_S 就建议（报过的减半），不要求到 _need；早得更少的不报，免得只早几分钟也叫醒
                    if not _under_ok(proj, was, opt, under, ramping, live) or f - new < GAIN_MIN_S * half:
                        continue
                    opt["loose"] = True
                opts.append(opt)
            if most:
                idles.append(most)
            # 挪不了：这台这个项目早就没活（离整批跑完还够阈值），却一行也接不了，写明为什么
            idle = f is None or (o["free"] is not None and f - max(o["free"], t) >= _need(f, t))
            if not o["jobs"] and o.get("why") and idle and not o.get("local"):     # 同机多开不成的不写：fit 会说
                why.append(_why(hid, o, f, label, t))
            if not o["jobs"] and o.get("nodur") and (idle or o.get("local")):
                est.append((hid, o))
        if opts or idles:
            if opts:
                rank = lambda x: (x["to"], len(x["jobs"]))
                best = min(opts, key=rank)
                same = [x for x in opts if x["target"] == was.get("target") and x["local"] == bool(was.get("local")) and x["to"] <= best["to"] + STICK_S]
            else:                      # 没有整批的建议、有一台空着：按行比的（#62），挪得多的在前、再看跑完早的；上一轮的目标还成立就沿用
                rank = lambda x: (-len(x["jobs"]), x["done"])
                best, same = min(idles, key=rank), [x for x in idles if x["target"] == was.get("target") and not was.get("local")]
            best = dict(min(same or [best], key=rank))
            orig_o = best.pop("_orig")
            return best, orig_o, under, xs, why, est, pdirs, pcool
        return None, None, under, xs, why, est, pdirs, pcool

    def _finish_none(proj: str, xs, why, est, pdirs, pcool):
        if why or est:
            out[proj] = {"why": why, "from": _top([_top(list(o["ends"].values()) + [o["free"]]) for _, o in xs])}
            if est:
                out[proj].update(key=f"rebalance:{proj}:est", est=True, text=_est_text(est, proj, label))
            if pdirs:
                out[proj]["dirs"] = pdirs
            if pcool:
                out[proj]["pool_cool"] = pcool
        elif pdirs or pcool:
            rec: dict = {}
            if pdirs:
                rec["dirs"] = pdirs
            if pcool:
                rec["pool_cool"] = pcool
            out[proj] = rec

    pending = {}
    proj_targets = {p: {hid for hid, _ in raw_xs} for p, raw_xs in offs.items()}
    for proj in offs:
        res = _eval_proj(proj)
        if res[0] is not None:
            pending[proj] = res
        else:
            _finish_none(proj, res[3], res[4], res[5], res[6], res[7])

    while pending:
        by_tid: dict[str, list[str]] = {}
        for proj, res in pending.items():
            by_tid.setdefault(res[0]["target"], []).append(proj)
        # 对每台被竞争的目标机，严格按该目标机所属池的人员权重与机主优先位选出第 1 名；再从各目标机第 1 名中取最优先者定案
        winners = []
        for tid, ps in by_tid.items():
            win_p = min(ps, key=lambda p: proj_key(p, tid))
            winners.append((proj_key(win_p, tid), win_p, tid))
        _, proj, pick_tid = min(winners, key=lambda item: item[0])
        best, orig_o, under, xs, why, est, pdirs, pcool = pending.pop(proj)
        best["key"] = move_key(proj, best)
        best["cut"] = sorted({_lane(j) for j in best["jobs"]} & late)
        miss = _needs_miss(best["jobs"])
        if miss:
            best["needs_miss"] = miss
        if any(j.get("par_dep_full") for j in best["jobs"]):
            best["par_dep_full"] = True
        best["text"] = _text(best, proj, label, t, pool_target, host_pool_id)
        if _under_ok(proj, prev.get(proj), best, under, ramping, live):
            # 主推目标机本身吃不满（#145/#544；刚接到清单还在爬坡的不算，#580）：句首写合计还能开几条、还有多少行排队；目标不同台时不误拼无关吃不满主语
            rm = {h: r for h, r in under.items() if h == best["target"] or h not in ramping}   # 别的还在爬坡的主机不列进“还能多开几条”
            best["room"] = {"hosts": {h: r["lanes"] for h, r in sorted(rm.items())}, "busy": {h: r["busy"] for h, r in sorted(rm.items())},
                            "lanes": sum(r["lanes"] for r in rm.values()), "rows": _queued(hosts, proj)}
            best["text"] = _room_text(best, proj, label, pool_target, host_pool_id) + best["text"]
            if best.get("loose") or best.get("idle"):
                best["key"] = f"rebalance:{proj}:room:{','.join(sorted(rm))}"
        pk = (prev.get(proj) or {}).get("key") or ""
        if _keep_key(proj, pk, best["key"]) and _is_same_active(proj, prev.get(proj), best, live):
            best["key"] = pk                   # 还没照做、目标没换：第一行在换或门槛减半后换了收法，不算新的挪法，不每轮换 key、不再叫醒（#594）
        if not best.get("local"):
            cur_dir = {"src": sorted({j["host"] for j in best["jobs"]}), "dst": best["target"], "t": t}
            best["dirs"] = _merge_dirs(pdirs + [cur_dir], t)
        elif pdirs:
            best["dirs"] = pdirs
        sp_best = _is_same_pool_split(best, host_pool_id)
        if sp_best and any(_job_ngpu(j) > 0 for j in best["jobs"]):
            pcool = dict(pcool)
            if sp_best not in pcool or not _is_same_active(proj, prev.get(proj), best, live):
                pcool[sp_best] = t
        if pcool:
            best["pool_cool"] = pcool
        charge_use(proj, _plan_charge(best, orig_o, t, host_ngpus.get(pick_tid, 1)))
        _reserve_target(reserved, best["target"], best, orig_o, t)
        out[proj] = best
        # 仅重算候选目标包含 pick_tid 的剩余项目
        if not (best.get("local") and best.get("lane")):
            for other in list(pending):
                if pick_tid in proj_targets[other]:
                    res = _eval_proj(other)
                    if res[0] is not None:
                        pending[other] = res
                    else:
                        pending.pop(other)
                        _finish_none(other, res[3], res[4], res[5], res[6], res[7])
    for proj in set(prev) | set(pool_move_ts) | set(pool_move_dirs):
        if proj not in out:
            was = prev.get(proj)
            pdirs = _merge_dirs(_prev_dirs(was, t) + pool_move_dirs.get(proj, []), t)
            pcool = _prev_pool_cool(was, t)
            for mpid, mt in (pool_move_ts.get(proj) or {}).items():
                if t - mt < REV_COOL_S:
                    pcool[mpid] = max(pcool.get(mpid, 0.0), mt)
            if pdirs or pcool:
                rec = {}
                if pdirs:
                    rec["dirs"] = pdirs
                if pcool:
                    rec["pool_cool"] = pcool
                out[proj] = rec
    return out


def _under(xs: list, was: set) -> dict:
    """吃不满的主机 {主机: room}（#145）：这台对本项目的 offer 带 room（worker 的 lane_room：卡有真余量、此刻还能多开车道），能放的卡近 30 分钟
    「吃满程度」低于 UNDER_BUSY（上一轮报过的这台放宽到 UNDER_KEEP，滞回）。窗口没满（busy 为 None）、推演里一行也接不了（jobs 为空）的不算。
    一台几个 offer 取能开得多的。"""
    out: dict = {}
    for hid, o in xs:
        r = o.get("room")
        if r and o.get("jobs") and r.get("lanes") and r.get("busy") is not None and r["busy"] < (UNDER_KEEP if hid in was else UNDER_BUSY):
            if r["lanes"] > (out.get(hid) or {}).get("lanes", 0):
                out[hid] = r
    return out


def _queued(hosts: list[dict], proj: str) -> int:
    """本项目各台还会跑、没在跑的行数（这一轮读到的各台状态 todo 减在跑的）：汇总句里的“还有约 M 行排队”（#145）。
    算力池共享清单（#581）各成员的 todo 都列着同一份积压：按 (目录, 清单, 任务) 只数一次，别处在跑的不算。"""
    n, sh, run_all = 0, set(), set()
    for e in hosts:
        run_all |= {(j.get("root"), j.get("queue"), j.get("name")) for j in (e.get("status") or {}).get("running") or []}
    for e in hosts:
        st = e.get("status") or {}
        run = {(j.get("root"), j.get("queue"), j.get("name")) for j in st.get("running") or []}
        for ln in st.get("todo") or []:
            if ln.get("project") != proj:
                continue
            skip = set(ln.get("verify") or ()) | set(ln.get("frozen") or ())   # 待核验、冻结的（#581）：重试之前不会跑，不算排队
            for x in ln.get("jobs") or []:
                k = (ln.get("root"), ln.get("queue"), x)
                if x in skip:
                    continue
                if ln.get("shared"):
                    if k not in run_all:
                        sh.add(k)
                elif k not in run:
                    n += 1
    return n + len(sh)


def _room_text(p: dict, proj: str, label: dict, pool_target: dict | None = None,
               host_pool: dict | None = None) -> str:
    """有吃不满的主机时建议句前面的一句（#145）：哪几台吃不满、合计此刻还能多开几条车道、本项目还有多少行排队，先 fit --list 再把行摊开；
    后面接的挪法只是其中一批（一次至多 MOVE_MAX 行、一个目标）。"""
    rm, j = p["room"], p["jobs"][0]
    hs = list(rm["hosts"])
    fit_hid = p["target"] if p.get("target") in rm["hosts"] else hs[0]
    fit_to = (pool_target or {}).get(fit_hid)
    if not fit_to and fit_hid == p.get("target"):
        fit_to = _pool_entry_for(p, pool_target, host_pool)
    fit_to = fit_to or fit_hid
    busy = "、".join(f"{label.get(h, h)} {rm['busy'][h]:.0f}%" for h in hs)
    each = f"（{'、'.join(f'{label.get(h, h)} {n}' for h, n in rm['hosts'].items())}）" if len(hs) > 1 else ""
    rows = f"，本项目还有约 {rm['rows']} 行在排队" if rm["rows"] else ""
    return (f"{'、'.join(label.get(h, h) for h in hs)} 吃不满（30 分钟 {busy}），合计还可开 {rm['lanes']} 条车道{each}{rows}："
            f"先跑 labmon worker fit {fit_to} {j['root']} {j['queue']} --list --project {proj} 摊开排队行（见 alerts.md）；示例挪法：")


def move_key(proj: str, p: dict) -> str:
    """挪法建议的告警 key（#109）：rebalance:<项目>:<挪到哪台>:<原主机>/<清单>/<第一行>。第一行是最先挪的那一行（排得最晚那条清单的队尾）：
    推演在抖、多挪少挪一行它不变，不重报；换了目标、换了清单、照做剪掉队尾后又建议接着挪，都是新的挪法，labmon wait 再叫醒一次
    （同一挪法消失后 6 小时内再出现仍不叫醒，waits.REWAKE_S）。提前多少不进 key：每轮都在漂，句子里写最新的。同机的两种挪法（挪到另一条清单、多开一条车道）目标都是原主机。"""
    j = p["jobs"][0]
    return f"rebalance:{proj}:{p['target']}:{j['host']}/{j['queue']}/{j['name']}"


def _key_kind(proj: str, key: str) -> str | None:
    """项目 proj 的建议 key 是哪种：move（move_key，带挪法）、room（只因吃不满或按行比收下的）、est（缺估时）；不是这个项目的为 None。"""
    rest = key[len(f"rebalance:{proj}:"):] if key.startswith(f"rebalance:{proj}:") else ""
    return None if not rest else "est" if rest == "est" else "room" if rest.startswith("room:") else "move"


def _keep_key(proj: str, pk: str, key: str) -> bool:
    """同一条还没照做的建议（_is_same_active）这一轮换出的 key 要不要沿用上一轮的 pk（#594）：move 换 move（来源几条清单完工相近、第一行每轮在换）、
    room 与 move 互换（报过一次后门槛减半，整批规则收下了，或反过来）都沿用，同一条不再叫醒；两边都是 room key（吃不满的主机变了）照原设计再叫醒，est 不沿用。"""
    kinds = {_key_kind(proj, pk), _key_kind(proj, key)}
    return bool(pk) and pk != key and kinds <= {"move", "room"} and kinds != {"room"}


def _est_text(est: list, proj: str, label: dict) -> str:
    """挪来的那一行没有估时、推演算不出能提前多少时给会话的一句（#43）：哪台有空、卡在哪几行，怎么补。"""
    where = "；".join(f"{label.get(h, h)}" + ("（同机多开一条车道）" if o.get("local") else " ") + f"接 {o['stop']} 时" for h, o in est)
    return (f"有主机有空，但推演算不出挪过去能提前多少：{where}没有估时（同类没跑过，清单也没写 est_min）。"
            f"给这类行写 est_min=（分钟，粗估就行），或 labmon worker fit <主机> <目录> <清单> --list --project {proj} 看此刻能再开几条车道")


def dep_chain_wakes(hosts: list[dict], rebal: dict | None, t: float, *,
                    scope_hosts: list[dict] | None = None,
                    pool_map: dict[str, dict] | None = None) -> list[dict]:
    """全局穿透识别「上游滞留在持续受阻车道导致下游 after= 链路空等」并生成去重 wake（#333/#545）：
    - 受阻源：掉线（health.down）、worker 停止（stopped）、drain、借用约定截止（borrow.late）、借用机持续对方用回（guest.stuck 或 borrow.back 满 GUEST_STUCK_S）；
    - 下游穿透：沿全集群未暂停车道的 todo[].deps 与串行顺序 BFS 收集受阻下游任务；
    - 仅当集群存在其他可用空位（本轮 rebalance 跨机建议或其他项目有权使用的可达非受阻主机有空闲卡/完全空闲，经 _host_allows_project 校验 compute_scope）时发出，key 按 dep_blocked:<项目>:<上游主机>:<上游任务> 去重。"""
    rebal = rebal or {}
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
        if e.get("ephemeral") or e.get("lan_off"):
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
        rb_up = rebal.get(up_proj) or {}
        rb_target = rb_up.get("target") if (rb_up.get("target") and not rb_up.get("local") and rb_up.get("target") != up["host"]) else None
        avail = [(e, ic) for e, ic in free_cands if e["id"] != up["host"] and can_use(e, up_proj)]
        if not rb_target and not avail:
            continue
        for proj, ns in sorted(by_proj.items()):
            if rb_target:
                tgt_pool = pool_target.get(str(rb_target))
                if tgt_pool:
                    hint = f"已有跨机挪法建议指向算力池 {tgt_pool}（可落机 {label.get(rb_target, rb_target)}），请尽快挪走该上游任务解堵"
                else:
                    hint = f"已有跨机挪法建议指向 {label.get(rb_target, rb_target)}（目标 {rb_target}），请尽快挪走该上游任务解堵"
            else:
                top = [f"{label.get(e['id'], e['id'])}" + (f"（空 {ic} 卡）" if ic > 0 else "（空闲）") for e, ic in avail[:3]]
                first_pool = pool_target.get(str(avail[0][0]["id"]))
                if first_pool:
                    hint = (f"集群仍有空闲主机：{'、'.join(top)}；建议把 {up['name']} 拆到算力池 {first_pool} 跑"
                            f"（labmon queue new {first_pool} 新清单.txt --env-from {up['queue']} --root {up['root']} --project {up['proj']}，"
                            f"再用 labmon queue move --to {first_pool}:新清单.txt）")
                else:
                    first_id = avail[0][0]["id"]
                    hint = (f"集群仍有空闲主机：{'、'.join(top)}；建议把 {up['name']} 挪过去跑"
                            f"（labmon worker add {first_id} {up['root']} 新清单 --project {up['proj']}）")
            sample = "、".join(ns[:3]) + (f" 等 {len(ns)} 个" if len(ns) > 3 else "")
            out.append({
                "key": f"dep_blocked:{proj}:{up['host']}:{up['name']}",
                "projects": [proj],
                "msg": (f"下游依赖链空等：{up['label']} 上 {up['root'].rstrip('/')}/{up['queue']} 的上游任务 {up['name']} "
                        f"因{up['why']}滞留未跑，导致本项目 {len(ns)} 个下游任务（{sample}）空等；{hint}"),
            })
    return out

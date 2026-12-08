"""worker 资源估计、时长估计、记账与准入（place / admit）、公平份额与 CPU 诊断。"""
import glob
import heapq
import json
import itertools
import math
import os
import re
import statistics

from . import common as _C
from . import queue as _Q
from . import measure as _M
from . import deps as _DP
from . import osutil as _OS
from . import pure as _P
from .pure import person_use

def card_share(ngpu, vram, excl, card, ncards):
    """一个任务占几张卡（公平份额按它记 GPU 用量）：独占卡算整卡，独占整机算这台全部的卡，同卡并行的按显存估计值（GiB）
    占卡总显存（card，GiB；不知道时算整卡）的比例；不用卡的为 0。"""
    if excl == "host":
        return float(max(ngpu, ncards))
    if not ngpu:
        return 0.0
    return float(ngpu) if excl == "gpu" or not card else ngpu * min(1.0, vram / card)


def wait_gpu_projs(reqs):
    """提取待调度请求/等待项中参与 GPU 竞争的项目集合（非占位、未被 held/dep 挡住且 ngpu > 0 或 excl == "host"，#797）。
    Worker.is_contended、Worker.peer_wait_projs、Worker.write_status、forecast.simulate、FitHost.queue_block 与 admit 共用。"""
    out = set()
    for r in reqs or ():
        if not isinstance(r, dict):
            continue
        p = r.get("project") or (r["q"]["project"] if isinstance(r.get("q"), dict) else None)
        n = r.get("name")
        if not p or not n or r.get("held") or r.get("dep") or r.get("hold") or _C.is_hold(n):
            continue
        if r.get("ngpu", 1) > 0 or r.get("excl") == "host":
            out.add(p)
    return out


def contended_from(pol, runs=(), wait_projs=(), now=None):
    """竞争态唯一判定（#797；真放行 Worker.is_contended、推演 forecast.simulate、FitHost.queue_block 与 admit 共用）：
    口径内存在 >= 2 个不同人员键（pol["own"]，未写归 None）在跑非占位 GPU 任务或排队要非占位 GPU 卡时返回 True；
    真正 1 人独用（含单人多项目或未配置 owner）时为 False。
    - runs：在跑非占位 GPU 任务列表，元素为 (proj, cards[, t0, end, ...])（cards > 0 生效；传入 now 时跳过 end <= now 的已结束同行）；
    - wait_projs：排队要非占位 GPU 卡的项目集合（经 wait_gpu_projs 或 share.wait 提取）。"""
    own = pol.get("own") or {}
    if not own:
        return False
    projs = set()
    for row in runs or ():
        if isinstance(row, str):
            if row:
                projs.add(row)
        elif isinstance(row, (list, tuple)) and len(row) >= 2 and row[0] and row[1] > 0:
            if now is not None and len(row) >= 4 and row[3] is not None and row[3] <= now:
                continue
            projs.add(row[0])
    for p in wait_projs or ():
        if p:
            projs.add(p)
    if len(projs) < 2:
        return False
    return len({own.get(p) for p in projs}) >= 2


def charge_hours(cards, dur_min):
    """请求放行时先记的预计卡·时（Worker.prep 与 forecast.simulate 共用唯一实现，#797）：
    dur_min 为 None（无估时且无同类历史）时按保守默认时长 DEFAULT_CHARGE_MIN（30 分钟）充电，杜绝无估时单轮扫空全池；
    cards <= 0（纯 CPU / 占位任务）不充电，返回 0.0。"""
    c = float(cards or 0.0)
    if c <= 0.0:
        return 0.0
    d = _C.DEFAULT_CHARGE_MIN if dur_min is None else float(dur_min)
    return max(0.0, c * max(0.0, d) / 60.0)


def usage(rows, t, hl, base=None, default_min=0.0):
    """各项目衰减后的 GPU 用量（卡·时）：rows [(项目, 卡数, 开始, 结束[, …])]，t 之前跑的部分按半衰期 hl（秒）衰减；
    结束在 t 之后的（在跑的、刚放行的）把预计还要跑的整段照记（开跑先记一笔，免得几台主机同时偏向同一个项目）；
    结束为 None 的按 t + default_min × 60 预记未来段（缺省 0 只记已跑的，公平份额在跑任务传 DEFAULT_CHARGE_MIN，#797）。
    base 给了时在它（各项目已算好的用量，如 DecayAcc.value）上接着加。"""
    k, out = math.log(2) / hl, dict(base or {})
    for row in rows:
        p, n, a, b = row[:4]
        if not p:
            continue
        b = t + default_min * 60.0 if b is None else b
        e = min(b, t)
        past = (math.exp(-k * (t - e)) - math.exp(-k * (t - a))) / k if e > a else 0.0
        out[p] = out.get(p, 0.0) + n * (past + max(0.0, b - max(a, t))) / 3600
    return out


def usage_cuse(runs, t, hl, base=None, contended=False, default_min=0.0):
    """在跑任务的人层竞争期衰减 GPU 用量（卡·时，与 usage 共用唯一指数衰减公式，#797）：
    - runs 每条为 (项目, 卡数, 开始, 预计结束[, c_spans])：
      - 过去段（<= t）：带 c_spans 列表（新 worker，含 []）时逐段截断至 min(e, t) 积分；无 c_spans（旧 worker 4 元组）时兼容按 [a, min(t, b)] 自然衰减过渡；
      - 未来预计段（> t）：仅当全池此刻处于竞争态（contended=True）时预记 [max(a, t), b_eff]（b 为 None 按 default_min 兜底）；独用时不预记未来进人层。"""
    crows = []
    for row in runs:
        p, n, a, b = row[:4]
        if not p or not n:
            continue
        cs = row[4] if len(row) > 4 else None
        if isinstance(cs, list):
            for seg in cs:
                if isinstance(seg, (list, tuple)) and len(seg) == 2:
                    s, e = seg[0], min(seg[1], t)
                    if e > s:
                        crows.append((p, n, s, e))
        else:
            e = t if b is None else min(b, t)
            if e > a:
                crows.append((p, n, a, e))
        if contended:
            b_eff = t + default_min * 60.0 if b is None else b
            s_fut = max(a, t)
            if b_eff > s_fut:
                crows.append((p, n, s_fut, b_eff))
    return usage(crows, t, hl, base)


class DecayAcc:
    """usage 的增量版（份额里各主机跑完的那部分，#612；同时序库的增量聚合）：加入时已结束的行按 n·(e^{k(b−t0)} − e^{k(a−t0)}) 累加到各项目，
    取值时乘 e^{−k(t−t0)}/(k·3600)，与 usage 逐行算的一样；加入时还没结束的（主机时钟偏差）留在 late 里每次照 usage 算。
    参考时刻 t0 在 k·(t−t0) 超过 50 时挪到 t（各项目同乘一个因子），指数不溢出。
    window（秒）给了时只算结束在 t − window 之后的：取值时把滑出窗口的行（按结束时刻的小顶堆）减掉，项目的行都滑出了就不再列出（同整份重算时的过滤）。"""

    def __init__(self, hl, t0, window=None):
        self.hl, self.k, self.t0, self.s, self.late = hl, math.log(2) / hl, t0, {}, []
        self.window, self.q, self.cnt = window, [], {}

    def _w(self, n, a, b):
        return n * (math.exp(self.k * (b - self.t0)) - math.exp(self.k * (a - self.t0))) if b > a else 0.0

    def add(self, p, n, a, b, now):
        if self.window is not None and b <= now - self.window:
            return
        if b > now:
            self.late.append((p, n, a, b))
            return
        self.s[p] = self.s.get(p, 0.0) + self._w(n, a, b)
        self.cnt[p] = self.cnt.get(p, 0) + 1
        if self.window is not None:
            heapq.heappush(self.q, (b, p, n, a))

    def value(self, t):
        if self.window is not None:
            cut = t - self.window
            while self.q and self.q[0][0] <= cut:
                b, p, n, a = heapq.heappop(self.q)
                self.s[p] -= self._w(n, a, b)
                self.cnt[p] -= 1
                if not self.cnt[p]:
                    del self.s[p], self.cnt[p]
            self.late = [x for x in self.late if x[3] > cut]
        if self.k * (t - self.t0) > 50:
            f = math.exp(-self.k * (t - self.t0))
            self.s, self.t0 = {p: v * f for p, v in self.s.items()}, t
        f = math.exp(-self.k * (t - self.t0)) / (self.k * 3600)
        return usage(self.late, t, self.hl, {p: v * f for p, v in self.s.items()})


def fits_before(t, dur_min, until, m=_C.DUR_MARGIN):
    """回填与截止：从 t 起跑、预计 dur_min 分钟（再乘 m）能在 until 前跑完。不知道时长或 until 的不算。
    回填按预计时长 × DUR_MARGIN；截止前的准入传已含余量的 cut（duration 的 cut，cut_min）、m=1（#139）。"""
    return until is not None and dur_min is not None and t + dur_min * m * 60 <= until


def cut_min(x):
    """place 认的任务 x 截止前的准入用的时长（分钟，已含余量；job_spec 的 cut）：不知道为 None。"""
    return x["cut"] if "cut" in x else x["dur"] and x["dur"] * _C.DUR_MARGIN


def acct_job(x, cs, t, t1, cap, cards=()):
    """开跑的（推演里）或留着资源的（成组成员，place）任务在快照 jobs 里的记账：显存按估计值记在选中的卡 cs 上（MB）、内存（GiB）、核数（cpu_give 封顶到该任务的上限）。
    t、t1 是开始与预计结束（不知道为 None）。simulate 的 launch、place 的成组留资源、fit 与调 par 提示（forecast.par_more）共用。"""
    return {"key": x["key"], "lane": x.get("lane") or x["key"], "name": x["name"], "project": x["project"], "t0": t, "t1": t1, "gpus": [c["uuid"] for c in cs],
            "vram": {c["uuid"]: x["vram"] * 1024 for c in cs}, "ram": x["ram"], "cpu": float(cpu_give(x["cpus"], cap, x["ngpu"], cards)),
            "excl": x["excl"], "tag": x["tag"], "hold": x["hold"], "ngpu": x["ngpu"], "use": {}, "cards": x["cards"]}


def vram_kinds(r):
    """显存让出看的同类分档（与 estimate 同一套 hist_key）：同 tag 同名 › 同 tag › 同名，没有 tag 只看同名。"""
    return (["tag_name", "tag"] if r.get("tag") else []) + ["name"]


def vram_tail_ok(hist, r):
    """运行中任务 r 用卡的进程退出后能不能把显存让出（#582，Worker.vram_release 用）：同类历史证明 GPU 段结束后不会再回卡。
    取 vram_kinds 第一档里带 v_back 的用量行（新字段之前的旧行与没用过卡的不算）最近 VRAM_REL_HIST 条：其中任何一条回过卡都不让出；
    没回卡的证据只认完整跑完的（rc "0"、没有重排）：停下重排、人工终止、中途失败的没回卡可能只是后面的 GPU 段没跑到，不算数；够 VRAM_REL_N 条才让出。
    第一档没有记录才看下一档；第一档有记录但不够时不让出（不往粗的档借，宁可晚让）。"""
    ix = hist_index(hist)
    for kind in vram_kinds(r):
        rows = [h for h in ix.rows(_C.hist_key(r, kind)) if h.get("v_back") is not None][-_C.VRAM_REL_HIST:]
        if rows:
            done = [h for h in rows if h.get("rc") == "0" and not h.get("requeued")]
            return len(done) >= _C.VRAM_REL_N and not any(h["v_back"] for h in rows)
    return False


def need_mb(vram_gib):
    """一张卡上要有这么多空闲显存（MB）才放：估计值另留 1 GiB。准入、推演、放不下的判断与 fit 共用这一处。"""
    return (vram_gib + 1) * 1024


def _card_cap(c):
    """单张卡的有效显存上限（MB）：配置了 vram_quota_gb（vram_cap）时取 min(total, vram_cap)，card_need 与 nofit 共用。"""
    vcap = c.get("vram_cap")
    if vcap and c["total"]:
        return min(c["total"], vcap)
    return vcap or c["total"]


def is_hint_src(src):
    """资源估计来源是否属于清单提示值（含无自身 tag_name 精确历史时触发粗粒度保守保护的提示值，#785）。
    card_need、ram_need、cpu_need、FitHost.open、par_more 与 cpu_fit 共用这一唯一判定入口。"""
    return bool(src) and (src == "提示值" or src.startswith("提示值（"))


def _hint_guard_hit(r, kind, hist_val, hint_val, min_diff):
    """是否触发跨模型粗粒度历史保守保护（#785）：仅当任务声明了 tag、无自身 tag_name 精确历史而回退到粗粒度历史档（tag / name），
    且清单显式申报的提示值显著高于旧历史估算值（hint >= HINT_GUARD_MULT * hist 且 hint - hist >= min_diff）时生效。
    无 tag 任务以 name 档为最细粒度自身历史，不触发（避免无法收敛）；跑出首条自身实测即命中 tag_name 档，自动切回实测。"""
    return (bool(r.get("tag")) and kind in ("tag", "name") and hint_val > 0
            and hint_val >= hist_val * _C.HINT_GUARD_MULT - 1e-9
            and hint_val - hist_val >= min_diff - 1e-9)


def card_need(x, c):
    """请求 x 在卡 c 上要有多少空闲显存（MB）才放（place、nofit 用）：need_mb；按历史估的（不是清单写的提示值）超过这张卡腾空后能给的
    （总显存 − 给对方留的 − 1 GiB，1 GiB 盖过驱动保留的几百 MB；配了 vram_quota_gb 时以配额为上限），按整卡算：卡上没有别的任务就放，不因为 ×1.1 的余量永远排不上
    （一次 OOM 的峰值就是整张卡）；配置没改的会再 OOM 一次、记失败。运行中的记账照估计值（整卡以上），这张卡上不再放别的。"""
    n = need_mb(x["vram"])
    cap_tot = _card_cap(c)
    return n if is_hint_src(x["src"]) or not cap_tot else min(n, cap_tot - c["keep"] - 1024)


def ram_need(x, S):
    """请求 x 放行要记多少内存（GiB）与原因里写的来源（place、nofit、fit 用；与 card_need、cpu_need 同理）：estimate 给的 ram；
    按历史估的（不是清单写的 ram=，含 OOM 后的下限）超过 labmon 全停时能给的减去余量（room − margin）时按这整份算：labmon 别的任务都没在跑就放，
    不因为翻倍后比容器还大永远“放不下”（#62）；来源里写明估计与封顶后的量。运行中的记账照估计值，跑着时不再放别的。读不到上限、整份不到 0 时不封顶。"""
    n, src = x["ram"], x["ram_src"]
    if is_hint_src(src) or S["room"] is None:
        return n, src
    m = S["room"] - S["margin"]
    return (n, src) if n <= m or m <= 0 else (m, "%s；估计 %.1f GiB，封顶为 %.1f GiB（labmon 全停时能给的减去余量）" % (src, n, m))


def ram_margin(limit_gib):
    """放行时内存另留的余量（GiB）：64 GiB 及以上为上限的 5% 且至少 8 GiB；小于 64 GiB 的机器按上限 12.5%（封顶 8、保底 1 GiB，16 GiB→2、32 GiB→4）。"""
    if limit_gib < 64.0:
        return min(8.0, max(1.0, 0.125 * limit_gib))
    return max(8.0, 0.05 * limit_gib)


def busy_cards(S):
    """快照里有别的任务的卡 {UUID}：labmon 在跑的（占位任务不算）、旧 gpu_queue.sh 的（ext）、卡上 labmon 之外的进程（gp，保活不算：放任务前 worker 先停它）
    与外部未归因占卡。估计只有提示值（没有实测）的 GPU 行只放不在这里面的卡、不与别的任务同卡：fit 开车道与调 par 提示（forecast.par_more）同一口径。"""
    return ({u for j in S["jobs"] if not j["hold"] for u in j["gpus"]} | {u for j in S["ext"] for u in j.get("gpus") or []}
            | {g["uuid"] for g in S.get("gp") or () if g.get("owner") != "keepalive"}
            | {c["uuid"] for c in S["cards"] if c.get("unacct_busy") or c.get("unacct_mb", 0) >= _C.UNACCT_VRAM_MB})


def solo_cards(S, x, hint, allowed, solo):
    """估计只有提示值（没有实测，hint）的行与别的任务双向隔离（fit 开车道与调 par 提示（forecast.par_more）共用，#671 PR3）：
    要卡的：hint 行只放空卡（busy_cards 之外）；谁都不放到这一次已分给 hint 行的卡上（solo {UUID: 任务名}，solo_note 记）；
    不用卡的 hint 行只在这台没有 labmon 任务时放；这一次已有不用卡的 hint 行占了整台（solo 的 "" 键）就什么都不再放。
    提示值可能远小于真用量，按它把几行叠到一张卡（或一台）上，真跑起来会爆显存、内存。返回这一行能用的卡号（None 不限、[] 放不了）。"""
    if "" in solo:
        return []
    if x["ngpu"] > 0:
        busy = busy_cards(S) if hint else ()
        return [c["i"] for c in S["cards"] if (allowed is None or c["i"] in allowed) and c["uuid"] not in solo and c["uuid"] not in busy]
    return [] if hint and any(not j["hold"] for j in S["jobs"]) else allowed


def solo_note(solo, x, cs, name):
    """solo_cards 的另一半：把这一次分给只有提示值的行 x 的卡（不用卡的记整台，"" 键）记进 solo。"""
    if x["ngpu"] > 0:
        solo.update({c["uuid"]: name for c in cs})
    else:
        solo[""] = name


def card_free(S):
    """快照里各卡此刻还能给新任务的显存 {UUID: MB}：卡的 free 减去在跑任务的记账。"""
    out = {c["uuid"]: c["free"] for c in S["cards"]}
    for j in S["jobs"]:
        for u, mb in j["vram"].items():
            if u in out:
                out[u] -= mb
    return out


def ram_free(S):
    """快照里容器内存还能给新任务多少（GiB）：labmon 任务全停时的余量减去在跑任务的记账；读不到上限为 None。"""
    return None if S["room"] is None else S["room"] - sum(j["ram"] for j in S["jobs"])


def job_ngpu(j):
    """任务或请求用几张 GPU（占位任务为 0）：优先读显式 ngpu；否则有 gpus 字段时按其长度认；都没写时按默认 1 张 GPU。"""
    if j.get("hold") or _C.is_hold(j.get("name")):
        return 0
    if "ngpu" in j and j["ngpu"] is not None:
        return int(j["ngpu"])
    if "gpus" in j and j["gpus"] is not None:
        return len(j["gpus"])
    return 1


def snap_ngpus(S):
    """快照对应主机的实际 GPU 卡数（#225）：优先读 S["ngpus"]（即使本轮全纯 CPU 请求未查显存使 S["cards"] 为空，仍保留主机 GPU 数），
    未写时回退 len(S["cards"])。"""
    n = S.get("ngpus")
    return len(S.get("cards") or ()) if n is None else int(n)


def gpu_cpu_reserve(cards, cap):
    """有 GPU 的主机为 GPU 任务预留的保底 CPU 核数（真放行、推演、fit、开跑导出与记账共用，#225）：
    无 CPU 配额或无 GPU（cards 为空或 0）为 0；有卡为 min(max(2, 卡数 × 2), cap // 4)。"""
    if cap is None or cap <= 0:
        return 0
    n = cards if isinstance(cards, int) else len(cards or ())
    return min(max(_C.GPU_CPU_RESERVE_PER_CARD, n * _C.GPU_CPU_RESERVE_PER_CARD), cap // _C.GPU_CPU_RESERVE_DIV) if n > 0 else 0


def cpu_limit(cap, ngpu=1, cards=()):
    """任务在这台主机上的 CPU 核数封顶上限（#225）：没设配额为 None；GPU 任务（ngpu > 0）取配额上限 cap；
    纯 CPU 任务（ngpu == 0）在有 GPU 的主机上扣掉 GPU 保底核数（gpu_cpu_reserve），至少为 1。"""
    if cap is None:
        return None
    if (ngpu or 0) > 0:
        return cap
    return max(1, cap - gpu_cpu_reserve(cards, cap))


def cpu_only_nice(ngpu, cards, hold=False):
    """GPU 主机上启动非占位纯 CPU 任务时的 nice 增量（清单 Worker.start 与单元 Worker.grant / slot_main 共用，#225）：
    有 GPU 且不用卡返回 CPU_ONLY_NICE（10）；无 GPU 机、GPU 任务与占位任务返回 0。"""
    if hold or (ngpu or 0) > 0:
        return 0
    n = cards if isinstance(cards, int) else len(cards or ())
    return _C.CPU_ONLY_NICE if n > 0 else 0


def cpu_free(S):
    """快照里还能给新任务多少核（同 ram_free）：labmon 任务全停时还能给的（cpu_room）减去在跑任务的记账；读不到配额为 None（不记 CPU）。"""
    return None if S["cpu_room"] is None else S["cpu_room"] - sum(j["cpu"] for j in S["jobs"])


def cpu_room_for(x, S):
    """labmon 全停时能给请求 x 的核数（nofit、cpu_need 共用，#225）：读不到配额为 None；
    GPU 任务取 S["cpu_room"]；纯 CPU 任务在有 GPU 的主机上扣除 GPU 保底核数（gpu_cpu_reserve）。"""
    if S["cpu_room"] is None:
        return None
    if job_ngpu(x) > 0:
        return S["cpu_room"]
    return S["cpu_room"] - gpu_cpu_reserve(snap_ngpus(S), S["cpu_cap"])


def cpu_free_for(x, S):
    """快照里此刻还能给请求 x 多少核与尚未填满的 GPU 保底/动态预留核数 (cores, rsv_left)（place、fit、推演共用，#225）：
    读不到配额为 (None, 0.0)。GPU 任务沿用 cpu_free(S)；纯 CPU 任务在有 GPU 保底或本轮存在待跑 GPU 动态预留
    （S["gpu_cpu_dyn"]，由 gpu_dyn_reserve 算得）时，取 max(static_rsv - gpu_used, min(dyn, cpu_room - gpu_used))
    作为纯 CPU 的临时预留核数 rsv_left：无待跑 GPU 时在跑 GPU 已用满 static_rsv 即不重复扣、不浪费余核；
    有待跑 GPU 时保护其所需核数，避免交接间隙被纯 CPU 长任务抢占。"""
    cores = cpu_free(S)
    if cores is None:
        return None, 0.0
    if job_ngpu(x) > 0:
        return cores, 0.0
    rsv = gpu_cpu_reserve(snap_ngpus(S), S["cpu_cap"])
    dyn = max(0.0, float(S.get("gpu_cpu_dyn") or 0.0))
    if rsv <= 0 and dyn <= 0:
        return cores, 0.0
    gpu_used = sum(j["cpu"] for j in S["jobs"] if not j["hold"] and job_ngpu(j) > 0)
    static_left = max(0.0, rsv - gpu_used) if rsv > 0 else 0.0
    dyn_left = min(dyn, max(0.0, S["cpu_room"] - gpu_used)) if dyn > 0 else 0.0
    rsv_left = max(static_left, dyn_left)
    return cores - rsv_left, rsv_left


def gpu_dyn_reserve(S, reqs, t, check=None):
    """本轮剩余待跑非占位 GPU 请求此刻的动态核预留（真放行与 simulate 推演共用）：
    只计入此刻除 CPU 核外其余条件（卡数、显存、内存、独占、tag、截止、成组、并行门槛等）均满足、且与已在跑及
    已计入的待跑 GPU 合计不超过 S["cpu_room"] 的待跑 GPU 请求所需核数。无 GPU 配额、无可用卡或无满足条件的
    待跑 GPU 时返回 0.0，避免纯 CPU 白白浪费核。
    check(r, S_probe) 可选：将请求 r 转为 _place 认的 job_spec 并做真放行侧只读前置检查（缺文件、par_gate、
    磁盘/内存闸门、本地依赖未就绪等），不满足返回 None。"""
    if not reqs or S["cpu_cap"] is None or S["cpu_room"] is None or snap_ngpus(S) <= 0 or not S["cards"]:
        return 0.0
    cands = [r for r in reqs if not (r.get("hold") or _C.is_hold(r.get("name"))) and job_ngpu(r) > 0]
    if not cands:
        return 0.0
    gpu_used = sum(j["cpu"] for j in S["jobs"] if not j["hold"] and job_ngpu(j) > 0)
    max_want = max(0.0, S["cpu_room"] - gpu_used)
    if max_want <= 1e-6:
        return 0.0
    S_probe = dict(S, jobs=list(S["jobs"]), holds=dict(S["holds"]), gholds=dict(S.get("gholds") or {}),
                   gfirst={}, cpu_cap=None, cpu_room=None, brief=True, gpu_cpu_dyn=0.0)
    want = 0.0
    for r in cands:
        if check is not None:
            x = check(r, S_probe)
            if x is None:
                continue
        else:
            if r.get("gpar") and sum(1 for y in S_probe["jobs"] if (y.get("lane") or y["key"]) == (r.get("lane") or r["key"])) >= r["gpar"]:
                continue
            x = r
        if x.get("hold") or job_ngpu(x) <= 0:
            continue
        if x.get("gang") and _DP.gang_until(S, x, t) is None:
            continue
        n, _ = cpu_need(x, S)
        if n <= 0 or n > S["cpu_room"] + 1e-6:
            continue
        if want + n > max_want + 1e-6:
            continue
        cs, _, _ = _place(x, S_probe, t)
        if cs is None:
            continue
        want += float(n)
        S_probe["jobs"].append(acct_job(x, cs, t, None, S["cpu_cap"], snap_ngpus(S)))
        if want >= max_want - 1e-6:
            return max_want
    return min(want, max_want)


def gpu_cpu_flex(x, S, n, blocked=()):
    """纯 CPU 实测超核挤满 cpu_free 且 GPU 空闲时的有限弹性放行（真放行、推演、fit 共用，#225）：
    纯 CPU 任务在 GPU 主机已自动降 nice，若其超核把记账挤满而 GPU 空着，允许低核 GPU 任务在保底核范围内放行。
    返回 (可用空闲卡 UUID 集合, 原因说明)，不满足为 (None, None)。硬护栏：
    - 仅限非占位、非整机独占的 GPU 任务（ngpu > 0, n > 0），且主机有配额与保底核（rsv > 0）；
    - 确实存在纯 CPU 任务挤占 GPU 保底区（cpu_only_used > max(0, cpu_room - rsv)）；
    - 按启动后实际分配并记账的核数（cpu_give）校验：在跑与新放行 GPU 任务总记账核数不超过保底核（gpu_used + need <= rsv，防无限超卖），
      且不超过 cpu_room（不挤占外部进程或借来主机预留，也避免 cpu_need 封顶后的 n 把高核 GPU 任务误当低核任务放行）；
    - 至少有 ngpu 张真正空闲且显存够的卡（无非占位 labmon 任务、无旧 gpu_queue.sh、无外部 GPU 进程、不在 owner/blocked 中）。"""
    ngpu = job_ngpu(x)
    if ngpu <= 0 or x.get("excl") == "host" or n <= 0:
        return None, None
    cap, room = S["cpu_cap"], S["cpu_room"]
    ngpus = snap_ngpus(S)
    rsv = gpu_cpu_reserve(ngpus, cap)
    if cap is None or room is None or rsv <= 0:
        return None, None
    gpu_used = sum(j["cpu"] for j in S["jobs"] if not j["hold"] and job_ngpu(j) > 0)
    cpu_only_used = sum(j["cpu"] for j in S["jobs"] if not j["hold"] and job_ngpu(j) == 0)
    if cpu_only_used <= max(0.0, room - rsv) + 1e-6:
        return None, None
    need = max(float(n), float(cpu_give(x["cpus"], cap, ngpu, ngpus)))
    if gpu_used + need > rsv + 1e-6 or gpu_used + need > room + 1e-6:
        return None, None
    busy = ({u for j in S["jobs"] if not j["hold"] for u in j["gpus"]}
            | {u for j in S["ext"] for u in j.get("gpus") or []}
            | {g["uuid"] for g in S["gp"] if g.get("owner") == "other"}
            | {c["uuid"] for c in S["cards"] if c.get("other", 0) > 0}
            | set(S["owner"]) | set(S.get("unacct") or ()) | set(blocked))
    free = card_free(S)
    idle = {c["uuid"] for c in S["cards"]
            if (x["allowed"] is None or c["i"] in x["allowed"])
            and c["uuid"] not in busy
            and free.get(c["uuid"], 0.0) >= card_need(x, c)}
    if len(idle) < x["ngpu"]:
        return None, None
    note = "纯 CPU 实测占 %.1f 核挤满配额，GPU 空闲：按保底 %d 核弹性放行（GPU 共 %g/%d 核）" % (cpu_only_used, rsv, round(gpu_used + need, 1), rsv)
    return idle, note


def cpu_need(x, S):
    """请求 x 放行要几个核与原因里写的来源（place、nofit、fit 用）：estimate 给的 cpus；
    写了 cpus=0 的（与占位任务）是 0：不记账，CPU 再紧也不挡它。
    有 GPU 主机上的纯 CPU 任务（ngpu == 0）：清单写的提示值若未超容器总配额 cpu_cap、仅超扣除 GPU 保底核后的纯 CPU 上限
    cpu_only_cap，像 cpu_give 一样自动封顶为 cpu_only_cap（不会因写 cpus=16 永远 nofit_cpu 卡死，#225）；超过 cpu_cap 仍不封顶（报 nofit_cpu）。
    按历史估的（不是 cpus= 写的）超过 labmon 全停时能给该任务的核数（cpu_room_for），按这整份封顶（不超过 cpu_limit），来源里写明估计与封顶后的核数。"""
    n, src = x["cpus"], x["cpu_src"]
    if n <= 0 or S["cpu_room"] is None:
        return n, src
    ngpu, cap, ngpus = job_ngpu(x), S["cpu_cap"], snap_ngpus(S)
    rsv = 0 if ngpu > 0 else gpu_cpu_reserve(ngpus, cap)
    lim = cpu_limit(cap, ngpu, ngpus)
    if is_hint_src(src):
        if rsv > 0 and lim is not None and cap is not None and lim < n <= cap:
            return lim, "%s；声明 %d 核，为 GPU 保底留 %d 核，封顶为 %d 核" % (src, n, rsv, lim)
        return n, src
    room = cpu_room_for(x, S)
    m = max(1, int(room + 1e-6))
    if lim is not None:
        m = min(m, lim)
    if n <= m:
        return n, src
    note = "为 GPU 保底留 %d 核，纯 CPU 上限" % rsv if rsv > 0 and lim is not None and m == lim and int(room + 1e-6) >= lim else "labmon 全停时能给的"
    return m, "%s；估计 %d 核，封顶为 %d 核（%s）" % (src, n, m, note)


def cpu_held(S, cores, n, rsv_left=0.0):
    """因记账不够放不下时：原因代码与“核被谁记着”的说明（place、fit 用）。返回 (code, held 文字)。
    还没回收的在跑任务（开跑不满 CPU_WARM_S，记的是估计）记账比此刻实测多出的核（多 0.5 核以上的才列）加回去就够 n 核的是 cpu_est
    （记账挡住、实际空着，满 10 分钟会回收，要告警），否则 cpu（核真被用着，正常排队）。已回收的记账就是近期窗口核数的峰值，
    此刻在两次冒尖之间低于它也不算“记得多”（#86）。推演里开跑的任务没有实测，原因只要短的、也不告警，口径不影响。
    S 要 jobs[{cpu 记账核数, use}]、cpu_cap、cpu_room、kept；rsv_left 是为 GPU 留着、尚未被 GPU 任务用满的保底核数（纯 CPU 被挡时写明）。"""
    run = [j for j in S["jobs"] if j["cpu"] > 0]
    over = [j for j in run if (j.get("use") or {}).get("cores") is not None and not cpu_warm(j["use"])
            and j["cpu"] - j["use"]["cores"] >= 0.5]   # 还没量到核数的（刚开跑、推演里的）与已回收的不算
    spare = sum(j["cpu"] - j["use"]["cores"] for j in over)
    out = S["cpu_cap"] - S["cpu_room"]
    held = "：在跑 %d 个记 %g 核" % (len(run), round(sum(j["cpu"] for j in run), 1)) if run else ""
    if over:
        held += "，其中 %d 个记账比实测多（实测共 %.1f 核）" % (len(over), sum(j["use"]["cores"] for j in over))
    if out >= 0.1:
        held += "%slabmon 之外%s占 %.1f" % ("；" if held else "：", "与给对方的预留" if S["kept"] else "", out)
    if rsv_left >= 0.1:
        held += "%s为 GPU 预留 %g 核" % ("；" if held else "：", round(rsv_left, 1))
    return ("cpu_est" if over and cores + spare >= n - 1e-6 else "cpu"), held


def cpu_warm(u, win=None):
    """运行中任务从开始量窗口核数（use 的 pk0）起满 win（默认 CPU_WARM_S=180 秒；cpu_fit 与在跑收敛传 CPU_FIT_WARM_S=600 秒）且量到了 pks。
    Worker.acct（回收）、cpu_held（只把没回收的算“记账比实测多”）、cpu_fit 与 live_cpu_rows 共用这一个判断。"""
    w = _C.CPU_WARM_S if win is None else win
    return bool(u.get("pks") and u.get("t") and u.get("pk0") and u["t"] - u["pk0"] >= w)


def cpu_threads(e):
    """估计 e（estimate 的结果）开跑时给几个核（导出 LABMON_CPUS、缺省线程数，判给多给少与超核都按它）：按实测收小了记账的（cpus_set，#91）
    仍给清单写的 cpus=，项目的线程数、DataLoader 进程数不因记账收小而变；其余同记账的 cpus。"""
    return e.get("cpus_set") or e.get("cpus", _C.CPU_DEFAULT)


def cpus_export(cpus, cap, ngpu=1, cards=()):
    """开跑时导出的 LABMON_CPUS（给这个任务的核数）：cpu_give 再至少 1。Worker.cpus_for 与判开跑核数给多给少（cpu_fit）共用。"""
    return max(1, cpu_give(cpus, cap, ngpu, cards))


def cpu_give(cpus, cap, ngpu=1, cards=()):
    """开跑后给任务的核数：估计（estimate 的 cpus）封顶到该任务在这台主机上的上限（cpu_limit：GPU 任务为 cpu_cap，
    纯 CPU 任务在有 GPU 的主机上扣掉 GPU 保底核数，#225；读不到配额不封顶）。运行中的记账（Worker.acct、
    推演与 fit 的 acct_job）与导出的 LABMON_CPUS（再至少 1）都取它：历史是各主机一起看的，在核多的主机上量到的峰值可能比这台的配额还大，
    照原样导出等于又让任务按宿主机的核数开进程。"""
    lim = cpu_limit(cap, ngpu, cards)
    return cpus if lim is None else min(cpus, lim)


def hold_until(S, cards, t):
    """为独占任务留着的卡（cards 为 None 是整台）预计何时腾空：上面 labmon 任务的预计结束取最晚的；这之前跑得完的任务可以回填。
    有一个时长不明的（t1 为 None）就不知道（None），不回填。占位任务与不用卡、不占 CPU 的任务不算。"""
    ts = [j["t1"] for j in S["jobs"] if not j["hold"] and not _C.idle_job(j) and (cards is None or set(j["gpus"]) & set(cards))]
    return None if None in ts else max(ts, default=t)


# 放不了的原因：同一个判定两种说法。真放行写全（给看板的等待表与事件），推演只要一句短的（plan 里 stuck 的“一直排不上，…”）。
WHY = {
    "nofit_ram": ("放不下（要的比容器内存还大）",
                  "放不下：要内存 %(ram).0f GiB（%(src)s，另留 %(margin).0f），这台容器上限 %(limit).0f GiB%(taken)s，labmon 的任务全停也不够；换内存大的主机或拆小"),
    "nofit_gpu_count": ("放不下（GPU 卡数不足：要 %(ngpu)d 张，只有 %(count)d 张）",
                        "放不下：要 %(ngpu)d 张 GPU，%(available)s；%(advice)s或减少用卡数"),
    "nofit_vram_count": ("放不下（显存够的卡数不足：要 %(ngpu)d 张，只有 %(count)d 张）",
                         "放不下：要 %(ngpu)d 张 GPU，每张要显存 %(vram).0f GiB（%(src)s，另留 1 GiB），只有 %(count)d 张满足；换有足够显存和卡数的主机或拆小"),
    "nofit_vram": ("放不下（要的比卡的显存还大）",
                   "放不下：要每张卡显存 %(vram).0f GiB（%(src)s，另留 1 GiB）× %(ngpu)d 张，这台的卡最大 %(max).0f GiB；换显存大的主机或拆小"),
    "cut": ("截止前跑不完", "截止前跑不完"),
    "tag": ("tag %(tag)s 已到上限", "tag %(tag)s 已有 %(n)d 个在跑（上限 %(lim)d）"),
    "xhost_run": ("等独占整机的任务", "独占整机的 %(name)s 在跑"),
    "xhost_hold": ("等独占整机的任务", "主机留给等腾空的独占任务（%(note)s）"),
    "xhost_theirs": ("独占整机：等%(who)s用完", "独占整机：%(who)s在用（%(names)s），等用完；不为它留主机，别的任务照常放"),
    "xhost_wait": ("独占整机：等主机腾空", "独占整机：等主机腾空（还在跑：%(names)s）"),
    "ram": ("内存不够", "内存不够：要 %(ram).0f GiB（%(src)s，另留 %(margin).0f），按记账只剩 %(left).0f GiB"),
    "nofit_cpu": ("放不下（要的核数比容器配额还多）",
                  "放不下：要 %(cpus)d 核（%(src)s），这台容器配额只有 %(cap)d 核；换配额大的主机或少开进程"),
    "cpu_other": ("CPU 不够（labmon 之外占着）",
                  "CPU 不够：要 %(cpus)d 核（%(src)s），配额 %(cap)d 核里 labmon 之外与给对方的预留此刻占 %(busy).1f 核%(note)s，labmon 的任务全停也不够；"
                  "先等它们退下，一直占着再换主机或少开进程"),
    "cpu": ("CPU 不够", "CPU 不够：要 %(cpus)d 核（%(src)s），按记账只剩 %(left).1f 核（配额 %(cap)d%(held)s）"),
    "cpu_est": ("CPU 不够（记账比实测多）", "CPU 不够：要 %(cpus)d 核（%(src)s），按记账只剩 %(left).1f 核（配额 %(cap)d%(held)s）；"
                "实际空着的够，是在跑的记账比实测多，开跑满 %(warm)d 分钟后按实测回收"),
    "xgpu_none": ("独占：没有可用的卡", "独占：没有可用的卡"),
    "xgpu_theirs": ("独占：等%(who)s用完", "独占：%(who)s在用卡（%(names)s），等用完；不为它留卡，别的任务照常放"),
    "xgpu_nofit": ("独占：没有放得下的卡", "独占：没有放得下的卡（要显存 %(vram).0f GiB，另留 1 GiB%(kept)s）"),
    "xgpu_wait": ("独占：等卡腾空", "独占：等卡 %(idx)s 腾空（还在跑：%(names)s）"),
    "no_gpu": ("看不到 GPU（nvidia-smi 无输出）", "看不到 GPU（nvidia-smi 无输出）"),
    "no_gpu_darwin": ("本机无可用 GPU（仅支持 gpus=0 纯 CPU 任务）", "本机无可用 GPU（仅支持 gpus=0 纯 CPU 任务）"),
    "mps_busy": ("MPS 逻辑卡被占用（默认单卡互斥）", "Apple Silicon MPS 逻辑卡默认单卡互斥，卡 %(idx)s 上正在跑 %(names)s，等跑完再放"),
    "ext_gpu": ("外部（如宿主机）占卡暂停放行",
                "卡 %(idx)s 有外部（如宿主机）占卡（%(note)s），默认整卡暂停放新任务；释放后自动恢复"),
    "gang_hold": ("成组 %(gang)s：已留好资源，等一起开跑",
                  "成组 %(gang)s：资源已留好，等同组的一起开跑（预计 %(at)s）；这之前跑得完的任务照样用这份资源"),
    "gang_unk": ("成组 %(gang)s：同组有成员不知道何时能放行", "成组 %(gang)s：放得下，但同组有成员说不出何时能放行，先不留资源"),
    "pool_hold_other": ("由主机 %(host)s 预约排空", "由主机 %(host)s 预约排空%(eta)s，本机不陪等、照常运行其他任务"),
    "vram": ("显存不够%(ka_s)s", "没有可用显存够 %(vram).0f GiB 的卡（%(src)s，另留 1 GiB%(kept)s）%(held)s%(ka)s%(owner)s%(note)s"),
}

SKIP = object()    # 共享清单多机并发认领撞车时的静默跳过哨兵（admit 不充电、不写入 waiting、不设屏障，直接继续看下一行，#798）


def why_text(code, brief, **kw):
    return WHY[code][0] % kw if brief else WHY[code][1] % kw


def why_of(S, code, **kw):
    """place 里给出一个原因：按快照要短的还是全的拼文字（why_text），同时把原因代码记进快照的 code
    （Worker.place 据此认“因 CPU 被挡”，不按文字认；每次 place 开头清掉，缺文件、pre 这类不经它的为 None）。"""
    S["code"] = code
    return why_text(code, S["brief"], **kw)


def nofit(x, S):
    """labmon 的任务全停也放不下（估计值加余量超过容器内存、卡数或总显存不够、或要的核数超过全停时能给的）：返回原因。
    这类请求每轮照样再试，但不算“卡在资源上”，不会成为不让越过的那一个，免得整台主机的所有项目都停住。"""
    ram, rsrc = ram_need(x, S)
    if S["room"] is not None and ram + S["margin"] > S["room"]:
        return why_of(S, "nofit_ram", ram=ram, src=rsrc, margin=S["margin"], limit=S["limit"],
                      taken="，labmon 之外与给对方的预留占 %.0f" % (S["limit"] - S["room"]) if S["limit"] - S["room"] >= 1 else "")
    if x["ngpu"] > 0:
        cards = [c for c in S["cards"] if c["total"]]
        cs = [c for c in cards if x["allowed"] is None or c["i"] in x["allowed"]]
        if cs:
            ngpu = x["ngpu"]
            if len(cs) < ngpu:
                if len(cards) < ngpu:
                    count, available, advice = len(cards), f"这台只检测到 {len(cards)} 张", "换有足够卡数的主机"
                else:
                    count = len(cs)
                    available = f"这台检测到 {len(cards)} 张，清单限制后只有 {count} 张可选"
                    advice = "调整清单的选卡范围"
                return why_of(S, "nofit_gpu_count", ngpu=ngpu, count=count, available=available, advice=advice)
            enough = sum(_card_cap(c) >= card_need(x, c) for c in cs)
            if enough < ngpu:
                if enough:
                    return why_of(S, "nofit_vram_count", vram=x["vram"], src=x["src"], ngpu=ngpu, count=enough)
                return why_of(S, "nofit_vram", vram=x["vram"], src=x["src"], ngpu=ngpu, max=max(_card_cap(c) for c in cs) / 1024)
    room_cpu = cpu_room_for(x, S)
    n, src = cpu_need(x, S) if room_cpu is not None else (0, None)
    if n > 0 and n > room_cpu + 1e-6:           # 要的比配额还多才是真放不下；没超配额、只是 labmon 之外、预留或 GPU 保底核占着的另说（cpu_other：等它们退下）
        rsv = 0 if job_ngpu(x) > 0 else gpu_cpu_reserve(snap_ngpus(S), S["cpu_cap"])
        return why_of(S, "nofit_cpu" if n > S["cpu_cap"] else "cpu_other", cpus=n, src=src, cap=S["cpu_cap"],
                      busy=S["cpu_cap"] - S["cpu_room"], note="，另为 GPU 保底留 %d 核" % rsv if rsv > 0 else "")
    return None


def tag_full(x, S):
    """同 tag 在跑的已到上限（limits.json 的 tags；占位任务不算）：返回原因。"""
    lim = S["tags"].get(x["tag"] or "")
    n = sum(j["tag"] == x["tag"] for j in S["jobs"] if not j["hold"])
    if lim is not None and n >= lim:
        return why_of(S, "tag", tag=x["tag"], n=n, lim=lim)
    return None


def place(x, S, t, pre=None):
    """放不放一个请求 x：真放行（Worker.place）与推演（simulate）都调这一个，返回同 _place。在准入核心 _place 外面只多成组（#180）这一层：
    - 成组成员（x 的 gang，S["gangs"] 里有它的组）留着的资源（S["gholds"]：真放行就是 Worker.gang_hold，跨轮留着）当在跑的任务扣（acct_job 的记账），
      x 预计在留到的时刻（until）之前跑得完的不扣（回填，同独占留卡）；同组别的成员留的总扣：它们要同时占着，彼此不算回填；
    - 成员自己放得下时不开跑，留下这份资源（选中的卡与记账、留到组里预计一起开跑的时刻 gang_until），返回 (None, 原因, False)：不算卡在资源上、不成屏障；
      推演里 S["gfirst"] 记下它最早何时放得下（Worker.gang_eta，写进 gang.json 给同伴）。组里有成员说不出何时能放行（until 为 None）的不留；放不下的放掉。
      一起开跑由 Worker.gang_commit（真放行）与 simulate（推演）在一轮 admit 之后看；
    - 两组在两台主机上互相留着对方要的资源时（各自先留了一个成员），按 (项目, 组名) 的先后，排在后面的组留的让给前面的组，两台判法一样，不会互相卡死。"""
    gh, gk = S.setdefault("gholds", {}), (x["project"], x["gang"]) if x.get("gang") else None
    mine = gh.get(x["key"])
    held = [h for k, h in gh.items() if k != x["key"] and (h["gang"] == gk or not fits_before(t, x["dur"], h["until"]))]
    until = _DP.gang_until(S, x, t) if gk else None

    def try_(hs):
        S2 = dict(S, jobs=S["jobs"] + [h["job"] for h in hs]) if hs else S
        got = _place(x, S2, t, pre)
        S["code"] = S2["code"]
        S["flex"] = S2.get("flex")
        return got
    cs, why, res = try_(held)
    low = [h for h in held if gk and until is not None and h["gang"] != gk and h["gang"] > gk]
    if cs is None and res and low:
        got = try_([h for h in held if h not in low])
        if got[0] is not None:
            for h in low:
                gh.pop(h["key"], None)
            cs, why, res = got
    if not gk:
        return cs, why, res
    if cs is None:
        gh.pop(x["key"], None)
        return cs, why, res
    S.setdefault("gfirst", {}).setdefault((x["key"], x["name"]), t)
    if until is None:
        gh.pop(x["key"], None)
        return None, why_of(S, "gang_unk", gang=x["gang"]), False
    gh[x["key"]] = {"key": x["key"], "gang": gk, "name": x["name"], "x": x, "cards": cs, "until": until, "seen": t,
                    "t": mine["t"] if mine and mine["name"] == x["name"] else t,
                    "job": acct_job(x, cs, t, until + x["dur"] * 60 if x["dur"] is not None else None, S["cpu_cap"], snap_ngpus(S))}
    return None, why_of(S, "gang_hold", gang=x["gang"], at=_C.now_str(until)[5:16]), False


def _place(x, S, t, pre=None):
    """准入核心：放不放一个请求 x（Worker.as_job / job_spec 的形状）：按资源快照 S 定，规则只有这一份，只经 place（外面一层是成组）调。
    返回 (给哪几张卡, 原因, 是否卡在资源上)：放行时卡是快照里的卡（不用卡为 []）、原因 None；不放时卡为 None。
    S（Worker.snapshot 从实时采样拼，simulate 在模拟的时间轴上维护；字段见 Worker.snapshot）：
    - cards [{i, uuid, total, free, keep, other, ka}]：total 总显存（放不下看它），keep 给对方留着、对方还没用上的，free 扣掉 keep 与
      labmon 之外的占用、还没扣在跑任务记账的空闲（记账在 jobs 里，card_free 再扣）；单位 MB；ka：这一轮卡上有借来主机的对方另起、ka.sh 停不了的保活
      （真放行经 guest_scan 记进 owner，推演由 sim_snapshot 照它挡，#45）；
    - room / margin / limit：labmon 任务全停时容器能放多少、另留的余量、上限（GiB；读不到上限都为 None；labmon 之外按收不回的内存算，不算页缓存）；
    - cpu_cap / cpu_room：CPU 记账上限（配额向下取整）、labmon 任务全停时还能给多少核（已扣 labmon 之外的与给对方留的；读不到配额都为 None，不记 CPU）；
    - jobs：labmon 在跑的 [{key, project, name, t0, t1（预计结束，不知道为 None）, gpus, vram {UUID: MB 记账}, ram（GiB 记账）, cpu（核，记账）, excl, tag, hold, ngpu, use, cards}]；
      ext：旧 gpu_queue.sh 的任务，只算打扰、不记账（用量已在 nvidia-smi 与容器用量里）；gp：GPU 进程（sample 认过归属）；cpu：labmon 之外占的核；
    - holds {请求 key: {cards: 留着的卡（整台为 ["*"]）, until: 预计腾空}}：独占任务轮到时在这里留卡，放行或不再等时清掉（真放行就是 excl_hold）；
    - tags：tag 上限；owner：借来的主机上对方超出预留（或刚回落）、有停不了的保活的卡，不放；who / kept：原因里怎么称呼对方、有没有扣给对方的预留；
    - cut：(截止时刻, 没估时的放不放)，截止前跑不完的不放；真放行里截止由 override_hit 在排队前挡住，这里 None；brief：原因只要短的；
    - code：place 写回的这一次的原因代码（WHY 的键，why_of 记；放行或缺文件、pre 时为 None）。
    pre：真放行在看资源前另要做的（拷本地依赖、内存闸门），返回原因或 None；推演不模拟这些，不传。
    独占任务轮到时先留住要腾空的卡（整机独占留住整台），记下预计何时腾空（hold_until）：别的任务预计在那之前跑完的照放（回填）；
    因为别的原因放不了（缺文件、放不下、截止、tag 上限、pre）时不留。
    挡着的是 labmon 之外的进程（借来的主机上多半是对方）时不留、也不算卡在资源上：留着它们也不会走，只会把别的任务一起堵住。"""
    w = lambda code, **kw: why_of(S, code, **kw)
    S["code"] = None
    S["flex"] = None
    if x["hold"] and not x["ngpu"]:
        return [], None, False
    if x["ngpu"] and any(card_need(x, c) < need_mb(x["vram"]) for c in S["cards"]):
        x = dict(x, src=x["src"] + "，超过整卡按整卡算")          # 原因里写明
    cut = S["cut"]
    why = (x.get("miss") or nofit(x, S)
           or (w("cut") if cut and (t >= cut[0] or (cut_min(x) is None and not cut[1]) or (cut_min(x) is not None and not fits_before(t, cut_min(x), cut[0], 1)))
               else None)
           or tag_full(x, S) or (pre() if pre else None))
    if why:                                   # 缺文件、放不下、截止前跑不完、tag 到上限、在拷本地依赖、内存闸门：走不到留卡这一步，留着的也放掉
        S["holds"].pop(x["key"], None)
        return None, why, False
    jobs = [j for j in S["jobs"] if not j["hold"]]
    rsv = {k: v for k, v in S["holds"].items() if k != x["key"] and not fits_before(t, x["dur"], v["until"])}   # 回填不了的留卡
    xh = next((j["name"] for j in jobs if j["excl"] == "host"), None)
    if xh:
        return None, w("xhost_run", name=xh), True
    until = [v["until"] for v in rsv.values() if v["cards"] == ["*"]]
    if until:
        return None, w("xhost_hold", note="预计 %s 腾空，这之前跑得完的才放" % _C.now_str(max(until))[5:16] if None not in until
                       else "上面有任务不知道要跑多久，不回填"), True
    held = {u for v in rsv.values() for u in v["cards"] if u != "*"}
    unacct_set = set(S.get("unacct") or ())
    unacct_info = S.get("unacct_info") or {}
    mps_uuids = {c["uuid"] for c in S["cards"] if c.get("backend") == "mps"}
    mps_busy = {u for j in jobs for u in j["gpus"] if u in mps_uuids}
    blocked = held | S["owner"] | unacct_set | mps_busy | {u for j in jobs if j["excl"] == "gpu" for u in j["gpus"]}
    allowed_cards = [c for c in S["cards"] if x["allowed"] is None or c["i"] in x["allowed"]]
    mine = [c for c in allowed_cards if c["uuid"] not in blocked]
    all_jobs = S["jobs"] + S["ext"]
    if x["excl"] == "host":
        ours, theirs = _C.intruders("host", (), all_jobs, S["gp"], S["cpu"], unacct=unacct_info)
        if theirs:
            S["holds"].pop(x["key"], None)
            return None, w("xhost_theirs", who=S["who"], names="、".join(theirs[:3])), False
        if ours:
            if x.get("no_hold"):
                S["holds"].pop(x["key"], None)
                return None, w("pool_hold_other", host=x["no_hold"], eta=x.get("hold_eta") or ""), False
            S["holds"][x["key"]] = {"cards": ["*"], "until": hold_until(S, None, t)}
            return None, w("xhost_wait", names="、".join(ours)), True
        S["holds"].pop(x["key"], None)

    def ext_detail(cs):
        bits = []
        for c in cs:
            mb = c.get("unacct_mb") or 0.0
            why = c.get("unacct_why") or ""
            if mb >= _C.UNACCT_VRAM_MB:
                bits.append("约 %.1f GiB，本环境不可见其进程" % (mb / 1024.0))
            elif "（" in why and "）" in why:
                bits.append(why.split("（", 1)[1].rsplit("）", 1)[0])
            else:
                bits.append("本环境不可见其进程")
        return "；".join(dict.fromkeys(bits))

    ext_cards = [c for c in allowed_cards if c["uuid"] in unacct_set] if x["ngpu"] > 0 else []
    # 外部占卡导致可用卡数不足：先于内存/CPU 检查返回，避免与内存/CPU 紧缺叠加时变成 bar=True 屏障挡住后续纯 CPU 任务
    if x["ngpu"] > 0 and S["cards"] and ext_cards and len(allowed_cards) - len(ext_cards) < x["ngpu"]:
        S["holds"].pop(x["key"], None)
        return None, w("ext_gpu", idx=",".join(str(c["i"]) for c in ext_cards), note=ext_detail(ext_cards)), False

    room_gib = ram_free(S)
    ram, rsrc = ram_need(x, S)
    if room_gib is not None and ram + S["margin"] > room_gib:
        return None, w("ram", ram=ram, src=rsrc, margin=S["margin"], left=max(0.0, room_gib)), True
    cores, rsv_left = cpu_free_for(x, S)
    n, src = cpu_need(x, S) if cores is not None else (0, None)
    flex_note = None
    if n > 0 and n > cores + 1e-6:            # 记账可能超过可放的（实测比估计多、labmon 之外的变多），这时 cpus=0 的照放
        idle_u, flex_note = gpu_cpu_flex(x, S, n, blocked)
        if idle_u is not None:
            mine = [c for c in mine if c["uuid"] in idle_u]
        else:
            code, held = cpu_held(S, cores, n, rsv_left)
            # 纯 CPU 请求若因让核给本轮待跑 GPU（动态预留 > 0 且不扣预留时本来够核）而被挡，不成屏障（res=False），
            # 否则会反向挡住后续待跑 GPU 请求并造成死锁
            gpu_yield = (job_ngpu(x) == 0 and (S.get("gpu_cpu_dyn") or 0.0) > 0 and rsv_left > 0
                         and n <= cores + rsv_left + 1e-6)
            return None, w(code, held=held, cpus=n, src=src, left=max(0.0, cores), cap=S["cpu_cap"], warm=_C.CPU_WARM_S // 60), not gpu_yield
    kept = "，已扣给对方的预留" if S["kept"] else ""

    if x["excl"] == "gpu" and x["ngpu"] > 0:
        if not mine:
            if x.get("no_hold"):
                S["holds"].pop(x["key"], None)
            return None, w("xgpu_none"), True
        free = card_free(S)                                  # MB
        occ = {c["uuid"]: _C.intruders("gpu", [c["uuid"]], all_jobs, S["gp"], None, unacct=unacct_info) for c in mine}
        # 候选：没有 labmon 之外的进程、扣掉给对方的预留也放得下；上面只有我们的任务时留着等腾空
        cand = [c for c in mine if not occ[c["uuid"]][1] and c["total"] - c["keep"] >= card_need(x, c)]
        keep = [u for u in (S["holds"].get(x["key"]) or {}).get("cards", []) if u in {c["uuid"] for c in cand}]
        empty = sorted((c for c in cand if not occ[c["uuid"]][0] and free[c["uuid"]] >= card_need(x, c)),
                       key=lambda c: (c["uuid"] not in keep, c["keep"], -free[c["uuid"]]))   # 先挑上一轮留的；多卡时先挑没给对方留的
        if len(empty) >= x["ngpu"]:
            S["holds"].pop(x["key"], None)
            S["flex"] = flex_note
            return empty[:x["ngpu"]], None, False
        if len(cand) < x["ngpu"]:
            S["holds"].pop(x["key"], None)
            theirs = sorted({n for c in mine for n in occ[c["uuid"]][1]})
            return None, (w("xgpu_theirs", who=S["who"], names="、".join(theirs[:3])) if theirs else w("xgpu_nofit", vram=x["vram"], kept=kept)), False
        if x.get("no_hold"):
            S["holds"].pop(x["key"], None)
            return None, w("pool_hold_other", host=x["no_hold"], eta=x.get("hold_eta") or ""), False
        if len(keep) < x["ngpu"]:             # 留下上面任务最少、最快能腾空的卡
            keep = [c["uuid"] for c in sorted(cand, key=lambda c: (len(occ[c["uuid"]][0]), c["keep"]))[:x["ngpu"]]]
        S["holds"][x["key"]] = {"cards": keep, "until": hold_until(S, keep, t)}
        return None, w("xgpu_wait", idx=",".join(str(c["i"]) for c in S["cards"] if c["uuid"] in keep),
                       names="、".join(sorted({n for u in keep for n in occ[u][0]})) or "刚启动的任务"), True
    if x["ngpu"] == 0:
        return [], None, False
    free = card_free(S)                                      # MB
    ok = sorted((c for c in mine if free[c["uuid"]] >= card_need(x, c)), key=lambda c: -free[c["uuid"]])
    if len(ok) >= x["ngpu"]:
        S["flex"] = flex_note
        return ok[:x["ngpu"]], None, False
    if not S["cards"]:                        # 不是资源等待，不成屏障：不然 30 分钟后连不用卡的任务也让位
        return None, w("no_gpu_darwin" if S.get("os") == "darwin" else "no_gpu"), False
    mps_hit = [c for c in allowed_cards if c["uuid"] in mps_busy]
    if mps_hit and len(allowed_cards) - len(mps_hit) < x["ngpu"]:
        names = sorted({j["name"] for j in jobs if set(j["gpus"]) & mps_busy})
        return None, w("mps_busy", idx=",".join(str(c["i"]) for c in mps_hit), names="、".join(names) or "在跑任务"), True
    ka = ",".join(str(c["i"]) for c in S["cards"] if c["uuid"] in S["owner"] and c["ka"])        # 停不了的保活不是对方在用，分开说
    owner = ",".join(str(c["i"]) for c in S["cards"] if c["uuid"] in S["owner"] and not c["ka"])
    ext_s = "；卡 %s 有外部（如宿主机）占卡暂停放行" % ",".join(str(c["i"]) for c in ext_cards) if ext_cards else ""
    return None, w("vram", vram=x["vram"], src=x["src"], kept=kept, held="；有卡留给独占任务" if blocked - S["owner"] - unacct_set else "",
                   ka="；卡 %s 上有对方另起、ka.sh 停不了的保活，不放（要停请对方停）" % ka if ka else "", ka_s="（卡 %s 有停不了的保活）" % ka if ka else "",
                   owner="；对方在用卡 %s（超出预留或刚回落，%d 分钟内不放）" % (owner, _C.GUEST_QUIET_S / 60) if owner else "", note=ext_s), True


def _person_weight(pol, pk):
    """取人员键 pk 的调度权重（pol["pw"] 没写或非法时缺省 1.0，Python 3.8 兼容）。"""
    if pk is None:
        return 1.0
    v = (pol.get("pw") or {}).get(pk, 1.0)
    if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0:
        return float(v)
    return 1.0


def fair_key(r, focus, pol, use, tot=None):
    """放行的先后（admit 逐个比；真放行、推演、算力池挑机与全局均衡共用这一份，#23/#455/#481）：
    (机主非抢占优先位, 这人的用量 ÷ 人员权重, 项目不在 focus 里, 项目的用量 ÷ 项目权重, 开始等的时刻)，小的先。
    - 机主非抢占优先位（个人共享独立机，#481）：pol["owner_projects"] 非空时，属于机主本人项目为 0、其余被共享成员项目为 1；
      仅影响有空资源时的放行顺序，绝不抢占已在跑任务；未配置 owner_projects 时全为 0，退化为完全公平份额；
    - 这人的用量：pol["own"] 里同一个人员键的各项目的 use（衰减后的卡·时）之和。先比人：
      未配人员权重（pol["pw"] 缺省 1.0）时一人一份均分；算力池配了 member_weights 时按 mine / pw 竞争；
      看板给它上的每个项目都写人员键，没写的（看板上没有的项目、旧看板没写 owner）合起来算一份（权重 1.0）；
    - 同一人的项目之间：focus 的先（维护者 2026-11-17 定：优先只在同一人的项目之间排前，不越过别人），再比用量 ÷ 权重（pol["w"] 里没写的为 1）；
    - 项目内先来先跑。所有项目属于同一人（或都没写人员键）时前两项都相同，顺序与按项目比时（#23 之前）一样。
    tot：person_use(pol, use) 先算好的（admit 一次挑选里各请求共用），不给时现算。"""
    p = r["project"]
    op = pol.get("owner_projects")
    not_owner = (0 if p in op else 1) if op else 0
    pk = (pol.get("own") or {}).get(p)
    mine = (person_use(pol, use) if tot is None else tot).get(pk, 0.0)
    pw = _person_weight(pol, pk)
    return (not_owner, mine / pw, p not in focus, use.get(p, 0.0) / (pol["w"].get(p) or 1.0), r["since"])


def starve_s(pol):
    """防饿死门槛（秒）：STARVE_S，不少于屏障门槛 pol["cap"]。admit 用它排序，命中的写进 pos.starve（分钟）给看板与 worker status 解释。"""
    return max(_C.STARVE_S, pol["cap"])


def admit(reqs, focus, pol, use, now, place, shadow=lambda r: None, before=None, cuse=None, contended=None):
    """一轮放行的规则（tick 真放行、simulate 推演与 FitHost.queue_block 共用，规则只在这一处）。每次取排在最前的一个（fair_key）：
    个人共享机上先放机主项目（非抢占优先），再比人（人层竞争期用量 cuse 按人合起来 ÷ 人员权重，#797；未传 cuse 时兼容退化为 use）；
    同一人的项目之间 focus 的先，再比项目层全量衰减后的 GPU 用量 ÷ 权重（use，卡·时；pol["w"] 里没写的为 1），小的先，放行一个就记上它预计的卡·时（r["charge"]；
    人层 cuse 仅当处于竞争态时同步累加），成组成员留下资源（place 的原因代码 gang_hold，记在 r["code"]）同样记上：留着就占着，后面的按记上之后的排；
    项目内先来先跑。独占任务不另排前面，轮到它时才留卡（place 里）。等得久不另排前面（否则单卡跑长任务时轮到的总是等了一整个任务的那个，
    权重不起作用；等满防饿死门槛的除外，见下），只防被越过：place(r) 放行返回 None，否则返回 (原因, 是否卡在资源上)；按这个顺序第一个卡在资源上又等满 pol["cap"] 的
    成为屏障，shadow(r) 给它预计最早能放行的时刻，排在它后面的（占位任务除外）只有预计在那之前跑完的才放（回填，fits_before），其余让位。
    防饿死（#586）：等满 starve_s(pol)（STARVE_S，不少于 cap）的请求（占位任务除外）排到所有没等这么久的前面，它们之间仍按 fair_key；
    公平份额更优先的项目不断用掉腾出的资源时，等得再久的大请求也凑不够资源，屏障只拦排在它后面的挡不住这种情况。
    before(r, left) 可选：在调用 place(r) 前传入当前剩余待评估请求列表 left（供真放行与推演统一计算动态 GPU 核预留）。
    返回没放行的 [(请求, 原因, 排位)]：排位 {n 在没放行的里排第几, puse 轮到它时这人的有效竞争期用量（用量 ÷ 人员权重）, pw 人员权重（仅非 1 时附带）, owner_prio 机主非抢占优先（仅生效且命中时为 True）, focus, ratio 轮到它时项目的 用量÷权重, barrier 是屏障,
    starve 等满防饿死门槛、排到了最前（门槛分钟数，仅命中时附带）, behind 被哪个屏障挡着 [项目, 任务], until 屏障自己的这一格才有：shadow 推出的预计最早放行时刻
    （epoch 秒，推不出为 None；后面没有要它推的请求时不推、不写，真放行由 Worker.tick 补，fit 判新来的回填照它，#592）}，看板的等待表据此逐条解释。"""
    use, left, barrier, until, out = dict(use), list(reqs), None, False, []
    hold = lambda r: r["kind"] == "queue" and _C.is_hold(r["name"])
    if cuse is None:
        cuse_map, charge_c = dict(use), True
    else:
        cuse_map = dict(cuse)
        if contended is None:
            charge_c = contended_from(pol, (), wait_gpu_projs(reqs))
        else:
            charge_c = bool(contended)
    bpos = None                                    # 屏障的排位：推出 until 后记进去
    has_owner_prio = bool(pol.get("owner_projects"))
    sv = starve_s(pol)
    starving = lambda r: now - r["since"] >= sv and not hold(r) and not r.get("no_hold")
    keys = None                                    # 各请求的 (没等满防饿死门槛, fair_key)：只在用量变了（放行、成组留下）时重算（#598），不每挑一个全算一遍
    while left:
        if keys is None:
            tot = person_use(pol, cuse_map)
            keys = [(not starving(x), fair_key(x, focus, pol, use, tot)) for x in left]
        i = min(range(len(left)), key=keys.__getitem__)
        r, (_, k) = left.pop(i), keys.pop(i)
        not_owner, puse, not_focus, ratio, _ = k
        pk = (pol.get("own") or {}).get(r["project"])
        pw = _person_weight(pol, pk)
        pos = {"n": len(out) + 1, "puse": round(puse, 3), "focus": not not_focus, "ratio": round(ratio, 3)}
        if has_owner_prio and not_owner == 0:
            pos["owner_prio"] = True
        if abs(pw - 1.0) >= 1e-9:
            pos["pw"] = round(pw, 3)
        if starving(r):
            pos["starve"] = round(sv / 60)
        if barrier and not hold(r):
            if until is False:
                until = shadow(barrier)            # 后面有请求才推（推演里只排屏障一个时不再往下推）
                bpos["until"] = until and round(until)
            if not fits_before(now, r.get("dur"), until):
                out.append((r, "让位：%s 的 %s 已等 %d 分钟（%s%s）" % (
                    barrier["project"], barrier["name"], (now - barrier["since"]) / 60,
                    "等了 %d 分钟以上的排到最前、谁都不再越过它" % (sv / 60) if starving(barrier) else "等了 %d 分钟以上的不再被越过" % (pol["cap"] / 60),
                    "；它预计 %s 能放行，这之前跑得完的才放" % _C.now_str(until)[5:16] if until else ""),
                    dict(pos, behind=[barrier["project"], barrier["name"]])))
                continue
        if before is not None:
            before(r, left)
        res = place(r)
        if res is SKIP:
            continue
        if res is None or r.get("code") == "gang_hold":
            ch = r.get("charge") or 0.0
            use[r["project"]] = use.get(r["project"], 0.0) + ch
            if charge_c:
                cuse_map[r["project"]] = cuse_map.get(r["project"], 0.0) + ch
            keys = None
        if res is None:
            continue
        why, is_res = res
        if r.get("no_hold"):
            pos["hold_host"] = r["no_hold"]
            if is_res and r.get("code") != "pool_hold_other":
                why = "%s；已由主机 %s 预约排空%s，本机不陪等" % (why, r["no_hold"], r.get("hold_eta") or "")
        if is_res and now - r["since"] >= pol["cap"] and not barrier and not r.get("no_hold"):
            barrier, pos["barrier"], bpos = r, True, pos
        out.append((r, why, pos))
    return out


def live_cpu_rows(running, cap, cards=()):
    """从运行中任务（本机 running 或 peer_st 的 running）提取满稳定观察期（CPU_LIVE_SHRINK_S）的实测峰值轨迹，供 estimate 的 cpu_shrink 使用（#292）：
    过滤占位任务、无 est 或未满观察期的任务；峰值取整段 1 分钟峰值 cores_peak（不因后段回落丢失开头加载峰）；give 按所在主机配额算（#99）。"""
    out = []
    for j in running or ():
        e, u = j.get("est"), j.get("use") or {}
        if not j.get("name") or _C.is_hold(j["name"]) or not e or not cpu_warm(u, _C.CPU_LIVE_SHRINK_S):
            continue
        pk = u.get("cores_peak")
        if pk is None:
            pk = max(x[1] for x in u["pks"])
        give = cpus_export(cpu_threads(e), cap, job_ngpu(j), cards)
        out.append({"project": j.get("project"), "name": j["name"], "tag": j.get("tag"),
                    "cores_peak": pk, "give": give, "live": True})
    return out


_IXN = itertools.count(1)   # HistIndex 的编号：缓存键认“换了一份索引”（id 会被复用）
_HIDX = {}           # 用量历史的索引缓存（hist_index）：{(id(hist), id(resets)): (签名, hist, resets, HistIndex)}
_HIDX_MAX = 8        # 最多留几份（几台 Worker、fit 各一份历史；多了丢最早的）


class HistIndex:
    """一份用量历史（load_hist 的结果，按结束时刻排好）的分组索引（#598）：estimate、cpu_hist_rows 与 duration 按同类的键取行，
    不再每次调用把整份历史扫一遍（全池几万行 × 每轮每个请求、推演里每个新的同卡并行数各扫一遍，共享模式下一轮要几分钟）。
    各组里的行保持原来的先后（同整份过滤），结果与逐行过滤一样。新行经 add 归并进各组（#612），不整份重建。
    - by：hist_keys 的四种键（tag_name、tag、name、queue）→ 行；
    - ok：项目 → duration 认的行（有用时、跑成功、没被停下重排）；ok_cls：(项目, 同类名) → 其中的同类；
    - split(项目, 型号)：duration 的同型号 / 别的型号两份（缓存，ratio_dur 的分档 tiers 也挂在它们上面）；
    - est：estimate 的结果按它的全部输入记下，est_dep 记它用到的组：add 只让碰到的组上的估计失效；
    - kv：各组最后一次有新行时的版本（四种键，加 ("ok", 项目)、("cls", 项目, 同类名)），推演的缓存键按本机排队行用到的组取（ver）。"""

    def __init__(self, rows, v=0, base=None):
        self.by, self.ok, self.ok_cls, self._split, self._tiers = {}, {}, {}, {}, {}
        self.est, self.est_dep, self.kv = {}, {}, {}
        self.v, self.base = v, base            # 跟到的 HistRows 版本（整份历史的 v、base；普通列表为 None）
        self.uid = next(_IXN)
        for h in rows:
            ks = _C.hist_keys(h)
            for k in ks:
                self.by.setdefault(k, []).append(h)
            _, proj, bn = ks[2]                    # name 键：(name, 项目, 同类名)
            if h.get("min") and ran_ok(h) and not h.get("requeued"):
                self.ok.setdefault(proj, []).append(h)
                self.ok_cls.setdefault((proj, bn), []).append(h)

    def add(self, rows, v):
        """新行归并进各组（按结束时刻，同一时刻排在已有的后面，与 HistRows.add 一致）；碰到的组记版本 v，用到它们的估计与分档缓存失效。"""
        touched, projs = set(), set()
        for h in rows:
            ks = _C.hist_keys(h)
            for k in ks:
                _ins(self.by.setdefault(k, []), h)
            touched.update(ks)
            _, proj, bn = ks[2]
            if h.get("min") and ran_ok(h) and not h.get("requeued"):
                _ins(self.ok.setdefault(proj, []), h)
                _ins(self.ok_cls.setdefault((proj, bn), []), h)
                touched.update((("ok", proj), ("cls", proj, bn)))
                projs.add(proj)
        for k in touched:
            self.kv[k] = v
            for mk in self.est_dep.pop(k, ()):
                self.est.pop(mk, None)
        for sk in [sk for sk in self._split if sk[0] in projs]:
            for hs in self._split.pop(sk):
                self._tiers.pop(id(hs), None)
        self.v = v

    def ver(self, keys):
        """这几组里最后一次有新行时的版本（都没有为 0）。"""
        return max((self.kv.get(k, 0) for k in keys), default=0)

    def rows(self, k):
        """hist_key 为 k 的行（没有为空表；不要改它）。"""
        return self.by.get(k, ())

    def split(self, proj, model):
        """duration 认的本项目记录分成 (同型号（没记型号的旧行算同型号）, 别的型号)。"""
        k = (proj, model)
        if k not in self._split:
            ok = self.ok.get(proj, [])
            self._split[k] = ([h for h in ok if not model or not h.get("gpu") or h["gpu"] == model],
                              [h for h in ok if model and h.get("gpu") and h["gpu"] != model])
        return self._split[k]

    def cls(self, proj, cls, model, other=False):
        """split 的同型号（other 为真时别的型号）里同类（去种子号同名）的行。"""
        return [h for h in self.ok_cls.get((proj, cls), ()) if bool(model and h.get("gpu") and h["gpu"] != model) == other]

    def tiers(self, hs):
        """ratio_dur 借比值用：hs（split 给的一份）里有估时、不是占位任务的行，及按 tag、名字前缀、清单分的组。"""
        c = self._tiers.get(id(hs))
        if c is None or c[0] is not hs:
            rated = [h for h in hs if h.get("est_min") and not _C.is_hold(h.get("name"))]
            by = {}
            for h in rated:
                pre = (_C.GROUP_RE.match(h.get("name") or "") or [None])[0]
                for k in (("tag", h.get("tag")), ("pre", pre), ("q", h.get("root"), h.get("queue"))):
                    by.setdefault(k, []).append(h)
            c = self._tiers[id(hs)] = (hs, rated, by)
        return c[1], c[2]


def _ins(lst, h):
    """h 按结束时刻插进已排好的 lst（同一时刻排在已有的后面）：新行大多比已有的都晚，从末尾往前找。"""
    t = h.get("t1") or 0
    i = len(lst)
    while i and (lst[i - 1].get("t1") or 0) > t:
        i -= 1
    lst.insert(i, h)


def _hsig(hist):
    """历史列表的签名：长度与首尾两行的身份。普通列表（fit、测试）用它认变了没有；HistRows 看 v、base。"""
    return (len(hist), id(hist[0]) if hist else None, id(hist[-1]) if hist else None)


def hist_index(hist, resets=None):
    """hist（再按 resets 的水印过滤，同 hist_after_reset）的 HistIndex，同一份历史与水印只建一次（#598）。
    hist 是 HistRows（load_hist 的结果）时按它的 log 只把新行（同样按水印过滤）归并进去，整份重建过、落后太多批或水印变了才重建（#612）。"""
    k = (id(hist), id(resets) if resets else 0)
    c = _HIDX.get(k)
    rsig = _hsig(resets) if resets else None
    rows_v = isinstance(hist, _C.HistRows)
    sig = (None if rows_v else _hsig(hist), rsig)
    if c is not None and c[0] == sig and c[1] is hist and c[2] is (resets or None):
        ix = c[3]
        if not rows_v:
            return ix
        new = hist.since(ix.v, ix.base)
        if new is not None:
            if new:
                ix.add(hist_after_reset(new, resets) if resets else new, hist.v)
            return ix
    if len(_HIDX) >= _HIDX_MAX:
        _HIDX.pop(next(iter(_HIDX)))
    ix = HistIndex(hist_after_reset(hist, resets) if resets else hist, *((hist.v, hist.base) if rows_v else (0, None)))
    _HIDX[k] = (sig, hist, resets or None, ix)
    return ix


def hist_after_reset(rows, resets):
    """按历史峰值水印（hist_reset.json，#300/#784）过滤早于匹配水印的记录（estimate 与 cpu_hist_rows 唯一实现）：
    - 匹配口径：rule["project"] == h 的项目（同 hist_key）；
      - 若 rule.get("all_tags") is True（且 tag/name 为空），匹配该项目所有记录（含无 tag 与任意 tag）；
      - 否则若 rule["tag"] 非空则 h.get("tag") == rule["tag"]，若 rule["name"] 非空则 base_name(h.get("name") or "") == rule["name"]
        （未标 all_tags 且 tag 与 name 全空规则跳过）；
    - 记录结束时刻（t1，兼容 e）严格早于任意匹配水印的 t 时过滤；t1 >= t 的新记录保留；
    - 绝不影响 usage.jsonl、share.use 与 duration。"""
    if not rows or not resets:
        return rows
    valid = [
        r for r in resets
        if isinstance(r, dict) and r.get("project") and r.get("t") is not None
        and ((r.get("all_tags") is True and not r.get("tag") and not r.get("name"))
             or (not r.get("all_tags") and (r.get("tag") or r.get("name"))))
    ]
    if not valid:
        return rows
    out = []
    for h in rows:
        _, proj, hname = _C.hist_key(h, "name")
        t1 = h.get("t1") if h.get("t1") is not None else (h.get("e") or 0)
        htag = h.get("tag")
        drop = False
        for r in valid:
            if r["project"] != proj:
                continue
            if r.get("all_tags") is not True:
                if r.get("tag") and htag != r["tag"]:
                    continue
                if r.get("name") and hname != r["name"]:
                    continue
            if t1 < r["t"]:
                drop = True
                break
        if not drop:
            out.append(h)
    return out


def estimate(hist, r, live=None, resets=None, deps=None):
    """资源估计：显存、内存取同类任务最近几次峰值的最大值 × 1.1，及单跑（同卡没有别的任务）时的平均 GPU 利用率。只看量到了用量的记录。worker 准入、推演与 fit 都用它。
    显存、内存逐项依次看（#61、#282、#785）：同 tag 下去种子同名（tag_name）› 同 tag › 去掉种子编号后同名的历史 › 清单写的提示值（vram=、ram=，> 0 才算写了）
    › 同一条队列的历史（同一份清单里可以是完全不同的任务，最弱，不盖过明写的提示值）› 0。这样同一批次 tag 下的轻量变体已有自身历史时不被重变体污染，
    尚无自身历史的新变体仍可回退到同 tag；但若带 tag 的新变体尚无自身 tag_name 精确历史而回退到粗粒度历史档（tag / name），且清单显式申报的 vram= / ram=
    显著高于该旧历史估算值（vram >= 2×hist 且差值 >= 4 GiB；ram >= 2×hist 且差值 >= 8 GiB，_hint_guard_hit），则改按清单提示值保守估算（util 置空，
    fit / par_more 经 is_hint_src 按无实测提示值隔离），跑出首条自身实测后自动命中 tag_name 切回实测历史。“近几次”按跑成功的数，跑满 5 分钟后失败的（非 OOM）
    只在比这几次里最旧的新时参与取最大值：没跑完的峰值只是下限，只能抬高、不占名额（peak_rows，#134）。
    连续瘦身离群淘汰（#294）：内存/显存窗口内若最近连续 OUTLIER_DROP_N（3）次跑成功且非 OOM 的记录（及期间/之后非 OOM 记录）峰值均严格低于窗口全量最大值的 OUTLIER_DROP_FRAC（50%），
    且这批记录之间及之后没有同资源 OOM，认定负载已稳定瘦身，截断旧离群高点、仅按瘦身后的连续低峰计算 max × 1.1。来源：显存 src、内存 ram_src；util 跟着显存的来源走
    （显存用的是提示值时为 None，不拿别的任务的利用率）。
    CPU（cpus 整数核，job_cpus 取整；cpu_src 来源）：清单的 cpus= 优先（来源“提示值”），否则同类（同 tag 同名 › 同 tag › 同名 › 同队列）近几次 1 分钟峰值核数（cores_peak，
    期 1 起才记，旧行当没有历史）的最大值 × 1.1，都没有按 CPU_DEFAULT（#4 维护者定：cpus= 优先于历史，历史优先于缺省）。
    写了的 cpus= 同类实测明显低于它时只收小记账（cpu_shrink，#91、#292）：支持完赛历史（≥ CPU_SHRINK_N 次）与同变体在跑满稳定观察期的实测轨迹（live，live_cpu_rows），
    cpus 是记账核数，cpus_set 记下清单写的值（开跑仍按它给，cpu_threads）。
    OOM 后抬高（#62、#282）：用量行标了 oom 的（finish 经 oom_of 记）不进历史（它的峰值是被当时可用的量截住的）；同 tag 同名、同 tag、同名各档里，
    取这一档最近一次跑成功之后的 OOM 记录，给 OOM 的那一项（vram 或 ram）一个下限 max(那次放行时的估计 est × 2, 那次的峰值 × 1.1)，几条取大；
    其中粗粒度同 tag 档的 OOM 下限仅在该变体在同 tag 同名档尚无自身画像（无跑成功记录、且对该项无有效峰值及自身 OOM）时才回退采纳，避免重变体 OOM 污染已有自身样本的轻变体；
    这一项的估计 = max(上面按顺序取的值, 下限)，提示值写小了的同样抬高。连续 OOM 连续翻倍（每条的 est 已含上一次的下限），封顶照 card_need、ram_need；
    这一档有一次新的跑成功（退出码 0；跑了 5 分钟后被停下、别的错误退出的不算）就回到按实测估。同队列一档的 OOM 不算（同一份清单里可以是完全不同的任务）。来源是下限时 util 为 None。"""
    ix = hist_index(hist, resets)
    mk = (r["project"], r.get("tag"), _C.base_name(r["name"]), r.get("root"), r.get("queue"), r.get("cpus"), r.get("vram"), r.get("ram"),
          tuple((x.get("project"), x.get("tag"), x["name"], x.get("cores_peak"), x.get("give")) for x in live or ()) if r.get("cpus") is not None else None)
    keys = _C.hist_keys(r, (("tag_name", "tag") if r.get("tag") else ()) + ("name",) + (("queue",) if r.get("queue") else ()))
    if deps is not None:                          # 用到的历史组（推演的缓存键按它取版本，#612）
        deps.update(keys)
    if mk in ix.est:                              # 输入全在键里（在跑轨迹只在写了 cpus= 时用到）
        return dict(ix.est[mk])
    ok = lambda h: not h.get("oom") and (ran_ok(h) or (h.get("min") or 0) >= 5)     # noqa: E731 — 跑成功的，或跑了 5 分钟以上、不是 OOM 的（没跑成功的只能抬高：peak_rows）
    label = {"tag_name": "同 tag 同名", "tag": "同 tag", "name": "同名", "queue": "同队列"}
    rpeak = None                                  # 内存取自的那一档历史：(档, 记录)
    vpeak = None                                  # 显存取自的那一档历史：(档, 记录)（跳过 MPS 等 vram_peak=None 的记录）
    floor = {"vram": (0.0, None), "ram": (0.0, None)}   # OOM 后的下限：(GiB, 来源)
    tn_has = {"vram": False, "ram": False}        # tag_name 档对该资源是否已有自身画像（跑成功 / 有效峰值 / 自身 OOM）：有则不继承粗粒度 tag 档 OOM 下限
    cpu = (_M.job_cpus(r["cpus"]), "提示值") if r.get("cpus") is not None else None
    shrink = None                                 # 写了 cpus= 时，同 tag 同名 › 同 tag › 同名第一档有峰值的历史：(kind, 中文标签, rows)
    for k in keys:
        kind = k[0]
        rows = ix.rows(k)                         # hist 按结束时刻排好（load_hist），索引里各组保持先后
        same = [h for h in rows if ok(h)]
        hrs = peak_rows(same, "ram_peak", rows)
        if hrs and rpeak is None:
            rpeak = (kind, hrs)
        hvs = peak_rows(same, "vram_peak", rows)
        if hvs and vpeak is None:
            vpeak = (kind, hvs)
        cr = peak_rows(same, "cores_peak")
        cs = [h["cores_peak"] for h in cr]
        if cs and cpu is None:
            cpu = (cpu_from_peak(max(cs)), "%s 近 %d 次峰值 ×1.1" % (label[kind], len(cs)))
        if kind == "queue":
            continue
        if cr and shrink is None:
            shrink = (kind, label[kind], cr)
        last = max((i for i, h in enumerate(rows) if h.get("rc") == "0"), default=-1)   # 只认真跑成功的：跑了 5 分钟后被停下、别的错误退出的不算资源够了
        if kind == "tag_name":
            if last >= 0 or hrs:
                tn_has["ram"] = True
            if last >= 0 or hvs:
                tn_has["vram"] = True
        for h in rows[last + 1:]:
            f = h.get("oom")
            if f not in floor:
                continue
            if kind == "tag" and tn_has[f]:
                continue
            if kind == "tag_name":
                tn_has[f] = True
            e = (h.get("est") or {}).get(f) or 0.0
            pk = (h.get("vram_peak") or 0) / 1024 / max(1, len(h.get("gpus") or [1])) if f == "vram" else h.get("ram_peak") or 0
            for v, s in ((2 * e, "放行时估 %.1f GiB ×2" % e), (1.1 * pk, "OOM 时峰值 %.1f GiB ×1.1" % pk)):
                if round(v, 2) > floor[f][0]:
                    floor[f] = (round(v, 2), "%s 上次 OOM：%s" % (label[kind], s))
    cpu = cpu or (_C.CPU_DEFAULT, "缺省 %d 核" % _C.CPU_DEFAULT)
    set_ = None
    if is_hint_src(cpu[1]):
        live_kind = "tag_name" if r.get("tag") else "name"
        live_k = _C.hist_key(r, live_kind) if live else None
        live_rows = [h for h in (live or ()) if _C.hist_key(h, live_kind) == live_k and h.get("cores_peak") is not None] if live_k else []
        if shrink or live_rows:
            # 本变体已有自身在跑稳定轨迹而历史只命中粗粒度 tag 档时，优先采用自身在跑轨迹（#282 变体隔离）
            if live_rows and (not shrink or shrink[0] == "tag"):
                s_label, h_rows, l_rows = label[live_kind], [], live_rows
            else:
                s_label, h_rows, l_rows = shrink[1], shrink[2], live_rows
            all_rows = h_rows + l_rows
            n = cpu_shrink(cpu[0], all_rows)
            if n is not None:
                pk_max = max(h["cores_peak"] for h in all_rows)
                who = ("近 %d 次+在跑 %d 个" % (len(h_rows), len(l_rows)) if h_rows and l_rows
                       else "近 %d 次" % len(h_rows) if h_rows else "在跑 %d 个" % len(l_rows))
                set_, cpu = cpu[0], (n, "清单 cpus=%d 偏大：%s %s峰值 %.1f 核 ×1.1（开跑仍给 %d 核）"
                                     % (cpu[0], s_label, who, pk_max, cpu[0]))
    out = {}
    rv, rr = r.get("vram") or 0.0, r.get("ram") or 0.0
    if rpeak and (rpeak[0] != "queue" or not rr):
        rkind, rhs = rpeak
        rsrc = "%s 近 %d 次峰值 ×1.1" % (label[rkind], len(rhs))
        hr = round(1.1 * max(h["ram_peak"] or 0 for h in rhs), 2)
        if _hint_guard_hit(r, rkind, hr, rr, _C.HINT_GUARD_RAM_GB):
            out["ram"] = rr
            out["ram_src"] = "提示值（清单 ram=%g GiB 显著高于%s %.1f GiB，无自身实测前保守估算）" % (rr, "同 tag 历史" if rkind == "tag" else "同名历史", hr)
        else:
            out["ram"], out["ram_src"] = hr, rsrc
    else:
        out["ram"], out["ram_src"], rsrc = rr, "提示值", None
    if vpeak and (vpeak[0] != "queue" or not rv):
        vkind, vhs = vpeak
        vsrc = "%s 近 %d 次峰值 ×1.1" % (label[vkind], len(vhs))
        hv = round(1.1 * max(_peak_val(h, "vram_peak") for h in vhs), 2)
        if _hint_guard_hit(r, vkind, hv, rv, _C.HINT_GUARD_VRAM_GB):
            out["vram"] = rv
            out["src"] = "提示值（清单 vram=%g GiB 显著高于%s %.1f GiB，无自身实测前保守估算）" % (rv, "同 tag 历史" if vkind == "tag" else "同名历史", hv)
            vsrc, v_util = None, None
        else:
            solo = [h["gpu_util"] for h in vhs if h.get("gpu_util") is not None and not [x for x in h.get("with_gpu") or [] if x != "GPU 保活"]]
            out["vram"], out["src"] = hv, vsrc
            v_util = round(sum(solo) / len(solo)) if solo else None
    elif rpeak and (rpeak[0] != "queue" or not rv) and not rv and not any(str(u).startswith("mps-") for h in rpeak[1] for u in (h.get("gpus") or ())):
        # 兼容未记 vram_peak 的旧记录（非 MPS 且未写 vram= 提示值）
        out["vram"], out["src"], vsrc, v_util = 0.0, rsrc, None, None
    else:
        out["vram"], out["src"], vsrc, v_util = rv, "提示值", None, None
    for f, s in (("vram", "src"), ("ram", "ram_src")):
        if floor[f][0] > out[f]:
            out[f], out[s] = floor[f]
    out["util"] = v_util if vpeak and out["src"] == vsrc else None
    ix.est[mk] = dict(out, cpus=cpu[0], cpu_src=cpu[1], **({"cpus_set": set_} if set_ else {}))
    for k in keys:                                # 这几组有新行时这条估计失效（HistIndex.add）
        ix.est_dep.setdefault(k, set()).add(mk)
    return dict(ix.est[mk])


def cpu_shrink(n, rows):
    """清单写了 cpus=n、同类实测样本 rows（完赛/跑满 5 分钟非 OOM 历史，和/或满 CPU_LIVE_SHRINK_S 的在跑同变体轨迹）低于它时，
    没开跑的行按实测峰值加裕量连续收敛记账（#91、#292）；不收小为 None。要至少 CPU_SHRINK_N 条，且每一条都满足：那次实际导出的核数
    （give，即开跑时的 LABMON_CPUS：按那台的配额封顶过，#99）不少于 n——量到的峰值才是在至少这么多线程下跑出来的；在配额小的主机上跑的、
    把 cpus= 改大以后的旧行、没记 give 的行（#99 之前的）都不算数。
    记账取全部样本峰值最大值按 cpu_from_peak 估，至少比 n 小 CPU_SPARE_MIN（1 核）即收小。
    只收记账：开跑仍按 n 给（cpu_threads），运行中照旧 max(估计, 实测) 与 #65 回收。"""
    if n < 2 or len(rows) < _C.CPU_SHRINK_N:
        return None
    for h in rows:
        give, pk = h.get("give"), h.get("cores_peak")
        if give is None or give < n or pk is None:
            return None
    m = cpu_from_peak(max(h["cores_peak"] for h in rows))
    return m if n - m >= _C.CPU_SPARE_MIN else None


def ran_ok(h):
    """一条用量记录是不是跑成功的：退出码 0，或拿不到退出码的单元（kind slot、rc 为空）。duration 只认它；estimate 的近 HIST_N 次窗口按它数（peak_rows）。"""
    return h.get("rc") == "0" or (h.get("rc") is None and h.get("kind") == "slot")


def trusted(q):
    """实际/估时 q 在 RATIO_OK 里：当时的估时可信（duration 才拿它折算改过的估时、借给别的名字，#134）。"""
    return _C.RATIO_OK[0] - 1e-9 <= q <= _C.RATIO_OK[1] + 1e-9


def _peak_val(h, f):
    """单条用量记录的峰值口径（与 estimate 一致）：vram_peak 折算为单卡 GiB，ram_peak / cores_peak 取原值。"""
    v = h.get(f) or 0.0
    return v / 1024.0 / max(1, len(h.get("gpus") or [1])) if f == "vram_peak" else float(v)


def peak_rows(rows, f, full=None):
    """estimate 取峰值 f（ram_peak、vram_peak、cores_peak）的那几条：rows 是同一档跑成功或跑满 5 分钟、非 OOM 的记录（按结束排好）。
    取有 f 的里最近 HIST_N 次跑成功的（ran_ok），比其中最旧那条新的没跑成功的也带上：没跑完的峰值只是下限，只能抬高、不占近几次的名额（#134）；
    这一档没有跑成功的，照旧取最近 HIST_N 条。
    连续瘦身离群淘汰（#294，仅内存/显存）：若窗口内自最后一个 >= max × OUTLIER_DROP_FRAC 的记录（且不早于该档全量 full 中最近一次同资源 OOM）
    之后至少有连续 OUTLIER_DROP_N 条跑成功的记录，且期间及之后无高点与同资源 OOM，则截断旧离群高点，仅返回这段连续低峰记录。"""
    hs = [h for h in rows if h.get(f) is not None]
    good = [i for i, h in enumerate(hs) if ran_ok(h)][-_C.HIST_N:]
    win = hs[good[0]:] if good else hs[-_C.HIST_N:]
    if not win or f not in ("ram_peak", "vram_peak"):
        return win
    hi = max(_peak_val(h, f) for h in win)
    if hi <= 0:
        return win
    lim = hi * _C.OUTLIER_DROP_FRAC - 1e-9
    cut = max(i for i, h in enumerate(win) if _peak_val(h, f) >= lim) + 1
    if full:
        oom_kind = "ram" if f == "ram_peak" else "vram"
        last_oom = max((i for i, h in enumerate(full) if h.get("oom") == oom_kind), default=-1)
        if last_oom >= 0:
            after_oom = {id(h) for h in full[last_oom + 1:]}
            cut = max(cut, next((i for i, h in enumerate(win) if id(h) in after_oom), len(win)))
    tail = win[cut:]
    if sum(1 for h in tail if ran_ok(h)) >= _C.OUTLIER_DROP_N:
        return tail
    return win


def rec_conc(h):
    """一条用量记录跑的时候同卡平均有几条 labmon 任务（含自己，measure 记的 conc，#67）。
    11-09 前的行没有 conc：同卡没有别的任务（with_gpu 只有保活）的当 1，其余不知道（None）。这条回退 11-23 后可删（那时同类近几次都有 conc）。"""
    if h.get("conc") is not None:
        return h["conc"]
    return None if [x for x in h.get("with_gpu") or [] if x != "GPU 保活"] else 1.0


def near(hs, k, n, need=1):
    """按同卡并行数挑记录（duration 用）：知道并行数的里按比例的差 |c − k| / k 取与 k 最接近的那一档（差不超过最接近的那条再多 NEAR_TOL），
    这一档不到 need 条时放宽到第 need 近的那条再多 NEAR_TOL；取其中最新的 n 条。同类那一支 need=1（有一条并行数对得上的就用它），
    借比值的各档 need=2（各档至少要 2 条）。以前按绝对差“最接近的 + 1”，1 条与 2 条并行总落在一起，k=1 也取挤着跑的（#138）。
    都不知道并行数（11-09 前的、挤着跑的旧行）时取最新的 n 条。保持原来的先后。"""
    known = [(h, abs(c - k) / k) for h in hs for c in [rec_conc(h)] if c is not None]
    if not known:
        return hs[-n:]
    ds = sorted(d for _, d in known)
    lim = ds[0] + _C.NEAR_TOL
    if sum(d <= lim + 1e-9 for d in ds) < need:
        lim = ds[min(need, len(ds)) - 1] + _C.NEAR_TOL
    return [h for h, d in known if d <= lim + 1e-9][-n:]


def conc_key(k):
    """同卡并行数取整、封顶到 [1, CONC_MAX]：Worker.dur_k 按它缓存，queue_durs 的缓存键也按它（k_of 是按时间加权的小数，每轮都在变）。"""
    return min(_C.CONC_MAX, max(1, int(round(k))))


def run_tot(running, eta, eta_t, prog=()):
    """在跑任务按日志进度估的总时长 {(项目, 同类名): [(任务, 分钟)]}：看板写来的预计结束（eta.json 的 jobs，写的时刻 eta_t 在任务开始之后才算）− 开始 − 累计挂起。
    只认看板标进 eta.json 的 prog（真正按日志进度外推，#149）的任务。
    同类还没有跑完的时，排队的按它估（duration 的 run，#67）。占位任务不算（它没有日志进度）。Worker.run_tot 与 fit（读状态里的 running）共用。"""
    out = {}
    for j in running:
        k = "%s|%s" % (j.get("project"), j["name"])
        if _C.is_hold(j["name"]) or k not in prog:
            continue
        e = eta.get(k)
        sus = _M.job_sus(j, e) if e and e > j["t0"] else 0.0
        if e and eta_t >= j["t0"] and e > j["t0"] + sus:
            out.setdefault((j.get("project"), _C.base_name(j["name"])), []).append((j["name"], round((e - j["t0"] - sus) / 60)))
    return out


def with_cut(d, hi=None, why=None, m=_C.DUR_MARGIN):
    """给 duration 的结果补上截止前的准入用的时长（分钟，已含余量）cut 与说明 cut_src（#139）：中间值 × 余量 m；
    同类历史给的再与 hi（同类挑出的那几次里最长的，why 是它的说法）取大——同类波动大时中间值 × 1.2 盖不住慢的那几次。返回 d。"""
    c = d["min"] * m
    d["cut"], d["cut_src"] = (hi, "%s（中间值 %.0f）" % (why, d["min"])) if hi is not None and hi > c + 1e-9 else (c, "%.0f × 余量 %g" % (d["min"], m))
    return d


def borrowable(pr):
    """借比值的一档里能借的记录（#139）：实际/估时 在 RATIO_OK 里的照借；不在里面的只在离这一档的中位数不超过 3 倍（同 RATIO_OK 的宽度）、
    且这样的记录至少来自 2 个同类（base_name）时才借——项目一贯少估（或多估）3 倍以上时各类任务都偏，照借；#134 的一次写错只在一个同类上
    （它跑了几次都偏 ×11），不借。以前按绝对区间一律不借，一贯偏 ×4 的项目新任务反而按清单估时。"""
    if not pr:
        return pr
    qs = [h["min"] / h["est_min"] for h in pr]
    m = statistics.median(qs)
    odd = {_C.base_name(h.get("name") or "") for h, q in zip(pr, qs) if not trusted(q) and trusted(q / m)}
    return [h for h, q in zip(pr, qs) if trusted(q) or (len(odd) >= 2 and trusted(q / m))]


def gpus_of(hs):
    """记录里的 GPU 型号（duration 借别的型号时写进依据）。"""
    return "、".join(sorted({h["gpu"] for h in hs if h.get("gpu")}))


def same_dur(hs, r, e, k, other=False):
    """duration 的同类那一支（hs 是可用的记录）：同类近 HIST_N 次（按并行数挑）。这一个与记录都有估时就按 实际/估时 的中位数折算
    （估时与现在相同的优先），否则取实际用时的中位数；估时改过、旧比值又不在 RATIO_OK 里时也取实际用时（#134）。
    other：hs 是别的型号的记录（#139）——速度不同，只借比值（要这一个有估时）、不用实际用时，截止余量按 CUT_EST_MARGIN。没有为 None。"""
    cls = _C.base_name(r["name"])
    same = near([h for h in hs if _C.base_name(h.get("name") or "") == cls][-_C.RATIO_N:], k, _C.HIST_N)
    if not same:
        return None
    cs = [c for c in map(rec_conc, same) if c is not None]
    par = "（同卡并行约 %g 条）" % round(statistics.median(cs), 1) if cs and max(cs) > 1.05 else ""
    pfx = "别的型号 %s 上" % gpus_of(same) if other else ""
    ks = [(h["est_min"], h["min"] / h["est_min"]) for h in same if h.get("est_min")]
    off = None
    if e and ks:
        cur = [q for x, q in ks if abs(x - e) < 1e-6]     # 估时与现在一样的优先：改过估时后跑过一次就以新的为准
        qs = cur or [q for _, q in ks]
        q = statistics.median(qs)
        if cur or trusted(q):
            return with_cut({"min": e * q, "src": "%s同类近 %d 次%s 实际/估时 ×%.2f" % (pfx, len(qs), par, q), "k": round(q, 3), "cls": cls, "same": not other},
                            e * max(qs), "%s同类近 %d 次里最长的" % (pfx, len(qs)), _C.CUT_EST_MARGIN if other else _C.DUR_MARGIN)
        off = q                                              # 当时的估时与实际差 3 倍以上（写错了）：不拿比值放大改过的估时，按实际用时（#134）
    if other:
        return None
    ms = [h["min"] for h in same]
    m = statistics.median(ms)
    return with_cut({"min": m, "src": "同类近 %d 次%s实际用时%s" % (len(same), par, "（当时估时与实际差 ×%.1f，不按比值折算）" % off if off else ""),
                     "k": round(m / e, 3) if e else None, "cls": cls, "same": True}, max(ms), "同类近 %d 次里最长的" % len(same))


def ratio_dur(hs, r, e, k, ix, other=False):
    """duration 借别的名字的 实际/估时 那一支（#113）：同 tag › 同名字前缀（GROUP_RE，同看板自动归组）› 同一清单 › 本项目，
    各档取这一档最近 2×RATIO_N 个里按并行数挑的 RATIO_N 个（near 至少给 2 个），其中能借的（borrowable）至少 2 个才用；
    比值取各条的中位数（不按时长加权：几条要跑几小时的不主导）。other：hs 是别的型号的记录（#139），截止余量按 CUT_EST_MARGIN。没有为 None。"""
    pre = lambda n: (_C.GROUP_RE.match(n or "") or [None])[0]   # noqa: E731 — 名字前缀，没有 _ 或 - 的为 None
    rated, by = ix.tiers(hs)                      # hs 里有估时的行与按 tag、名字前缀、清单分好的组（HistIndex，#598）
    tiers = ([("同 tag %s " % r["tag"], ("tag", r["tag"]))] if r.get("tag") else []) \
        + ([("同前缀 %s " % pre(r["name"]), ("pre", pre(r["name"])))] if pre(r["name"]) else []) \
        + ([("同一清单", ("q", r["root"], r["queue"]))] if r.get("root") and r.get("queue") else []) \
        + [("本项目", None)]
    for label, tk in tiers:
        pr = borrowable(near((rated if tk is None else by.get(tk, []))[-2 * _C.RATIO_N:], k, _C.RATIO_N, 2))
        if len(pr) >= 2:
            q = statistics.median(h["min"] / h["est_min"] for h in pr)
            return with_cut({"min": e * q, "src": "%s%s近 %d 个 实际/估时 ×%.2f" % ("别的型号 %s 上" % gpus_of(pr) if other else "", label, len(pr), q),
                             "k": round(q, 3), "cls": _C.base_name(r["name"]), "same": False}, m=_C.CUT_EST_MARGIN if other else _C.DUR_MARGIN)
    return None


def duration(hist, r, model=None, k=1, run=None, deps=None):
    """任务要跑多久（分钟，中间值）：看板的预计时间与截止前的准入共用这一处。r 是请求（项目、名字、est_min，有的再带 tag、清单 root + queue）。依次看：
    - 同型号的同类（项目 + 去掉种子编号的名字）跑成功过的（same_dur）；
    - 同类还没有跑完的、有在跑的：run 给的各个在跑同类按日志进度估的总时长（看板写来的 eta.json）的中位数；
    - 这一个有估时的：别的型号上同类的 实际/估时（#139：借来的主机常是别的型号，正是截止准入最要准的时候；速度不同，只借比值）；
      同型号别的名字的 实际/估时（ratio_dur，#113）；别的型号别的名字的；
    - 清单的 est_min。
    只认跑完的（停下重排的只跑了一段）、本项目的记录；没记型号的旧记录算同型号。同类与借来的比值的记录都按同卡并行数挑（near）：
    k 是这个任务预计会遇到的同卡 labmon 任务数（含自己），取并行数与它最接近的那几条——几条任务分时共用一张卡时，有的类几乎不拖慢、有的拖慢好几倍，
    单跑的记录估不了挤着跑的（#67：27 上的小任务并行 4 条与 6 条都是 20 分钟，sm_vit 并行 4 条要 300 分钟）。
    占位任务等的是条件、不是算力：就按清单估时，不看同类、不折算，它的时长也不进借来的比值（写了依赖的另由 dep_end 算）。
    返回 {"min", "src", "k"（实际/估时，不知道为 None）, "cls"（同类名）, "same"（是不是同型号同类历史给的：读写拥塞嫌疑只认它）,
    "cut", "cut_src"（截止前的准入用的时长与说明，with_cut：同型号的 × DUR_MARGIN、同类的再与最长的一次取大，别的型号与清单估时 × CUT_EST_MARGIN）}；
    没有估时也没有同类记录为 None。
    deps 给了（集合）时记下结果用到的历史组（HistIndex.kv 的键：同类 ("cls", 项目, 同类名)，借比值的再加 ("ok", 项目)），推演的缓存键按它取版本（#612）。"""
    cls, proj, e = _C.base_name(r["name"]), r["project"], r.get("est_min")
    if _C.is_hold(r["name"]):
        return with_cut({"min": e, "src": "清单估时", "k": None, "cls": cls, "same": False}) if e else None
    ix = hist_index(hist)
    if deps is not None:
        deps.add(("cls", proj, cls))
    d = same_dur(ix.cls(proj, cls, model), r, e, k)
    if d:
        return d
    if run:
        m = statistics.median(run)
        return with_cut({"min": m, "src": "同类在跑的 %d 个按进度估" % len(run), "k": round(m / e, 3) if e else None, "cls": cls, "same": False},
                        max(run), "同类在跑的 %d 个里最长的" % len(run))
    if not e:
        return None
    if deps is not None:
        deps.add(("ok", proj))
    mine, other = ix.split(proj, model)
    d = same_dur(ix.cls(proj, cls, model, True), r, e, k, True) or ratio_dur(mine, r, e, k, ix) or ratio_dur(other, r, e, k, ix, True)
    return d or with_cut({"min": e, "src": "清单估时", "k": None, "cls": cls, "same": False}, m=_C.CUT_EST_MARGIN)


def shrunk_text(e):
    """labmon worker status 的运行、等待行末尾：按实测收小了 CPU 记账的（cpu_shrink，#91）写一句，别的为空。"""
    return "；CPU 按实测记 %d 核（清单 cpus=%d，开跑仍给这么多）" % (e["cpus"], e["cpus_set"]) if (e or {}).get("cpus_set") else ""


def cpu_cls(j):
    """同类任务的类（看板合并 cpu_low:、cpu_high: 用，#91；cpu_budget 认同类）：有 tag 按 tag，否则去掉种子编号的名字（同 estimate 的同 tag › 同名）。
    认同类时 by 与 cls 一起比：tag 恰好等于别的任务去种子号后的名字时是两类（#99）。"""
    return {"by": "tag", "cls": j["tag"]} if j.get("tag") else {"by": "name", "cls": _C.base_name(j["name"])}


def cpu_from_peak(peak):
    """按 1 分钟峰值核数估几个核：峰值 ×1.1 取整（job_cpus）、至少 1。estimate 按同类历史估、cpu_fit 给“写小”的建议值共用。"""
    return max(1, _M.job_cpus(1.1 * peak))


def cpu_budget(S, j):
    """在跑的任务 j 那一类每条最多能给几个核（cpu_fit 给少了的建议值封顶用，#112）：这台 labmon 全停时能给的（快照的 cpu_room，已扣 labmon 之外的、
    给对方的预留与停不了的保活）减去同机别的任务（别的项目的、本项目别的类的）已记的核，再按本项目同一类（cpu_cls）此刻同时在跑的条数均分、向下取整：
    同类几条车道照同一条建议改清单，加起来不能超过配额。返回 {per 每条最多几核, cap 记账上限, other 别的任务已记, out labmon 之外与预留占的, same 同类几条, kept 有没有给对方留}；
    读不到配额为 None（不记 CPU，建议不封顶）。"""
    if S["cpu_room"] is None:
        return None
    cls = (j.get("project"), cpu_cls(j))          # 类连同来源（tag 还是去种子号的名字）比：tag 恰好等于别的任务去种子号后的名字时不是同一类（#99）
    mine = [not x["hold"] and (x.get("project"), cpu_cls(x)) == cls for x in S["jobs"]]
    other = sum(x["cpu"] for x, m in zip(S["jobs"], mine) if not m)
    n = max(1, sum(mine))
    return {"per": max(0, int((S["cpu_room"] - other) / n + 1e-6)), "cap": S["cpu_cap"], "other": round(other, 1),
            "out": round(S["cpu_cap"] - S["cpu_room"], 1), "same": n, "kept": bool(S.get("kept"))}


def cpu_line(st):
    """一台 status.json 里的 CPU 说成一句（#112；`labmon worker status`、`worker fit` 每台的开头与看板的 `labmon status` 共用）：容器配额与记账上限
    （nproc 报的是宿主机的核数）、labmon 在跑的任务记了几核、labmon 之外（借来的主机上含给对方的预留）占几核、还能给新任务几核（状态的 room.cpu）。
    状态里没有主机信息为 None。"""
    info, room = st.get("info") or {}, st.get("room") or {}
    if not info:
        return None
    q, n = info.get("cpu_quota"), info.get("nproc")
    if info.get("os") in ("darwin", "windows"):
        if n and info.get("cpu_quota_src") == "macos_default":
            host = "本机 %d 核（默认留 %d 核给桌面）" % (n, _C.MACOS_RESERVE_CPUS)
        else:
            host = "本机 %d 核" % n if n else ""
    else:
        host = "nproc 报的 %d 是宿主机的核数" % n if n else ""
    if not q:
        unit = "本机" if info.get("os") in ("darwin", "windows") else "容器"
        return "CPU：%s没设配额，不按核记账" % unit + ("（%s）" % host if host else "")
    cap = room.get("cpu_cap") or _M.cpu_cap(q, info.get("cpu_quota_src"))
    cards = info.get("gpus") or ()
    rsv = gpu_cpu_reserve(cards, cap)
    run = [j for j in st.get("running") or [] if (j.get("acct") or {}).get("cpu")]
    used = sum(j["acct"]["cpu"] for j in run)
    bits = []
    if abs(q - cap) > 1e-6:
        bits.append("按 %d 核记账" % cap)
    if rsv > 0:
        bits.append("为 GPU 保底留 %d 核，纯 CPU 上限 %d 核" % (rsv, cpu_limit(cap, 0, cards)))
    s = "CPU：配额 %g 核%s" % (round(q, 2), "（%s）" % "；".join(bits) if bits else "")
    s += "，%s" % host if host else ""
    s += "；labmon 在跑 %d 个任务记 %g 核" % (len(run), round(used, 1)) if run else "；labmon 没有任务记着核"
    free = room.get("cpu")
    if free is not None:
        out = cap - free - used
        if out >= 0.1:
            s += "，labmon 之外%s占 %g 核" % ("与给对方的预留" if (st.get("guest") or {}).get("keep") else "", round(out, 1))
        s += "，还能给新任务 %g 核" % max(0.0, round(free, 1))
        if rsv > 0:
            gpu_used = sum(j["acct"]["cpu"] for j in run if job_ngpu(j) > 0)
            rsv_left = max(0.0, rsv - gpu_used)
            if rsv_left >= 0.1:
                s += "（纯 CPU 最多 %g 核）" % max(0.0, round(free - rsv_left, 1))
    return s


_THREAD_VAR_RE = re.compile(r"(?<![\w-])(" + "|".join(_C.THREAD_VARS) + r")=([^\s;#]+)")


def _parse_pos_int(v):
    s = (str(v) if v is not None else "").strip().strip("\"'")
    if s.isdigit():
        n = int(s)
        return n if n > 0 else None
    return None


def thread_cap(env_text=None, env=None, cmd=None):
    """从队列 .env 正文/展开环境与任务命令行提取显式固定的 THREAD_VARS（OMP/MKL/OPENBLAS）线程上限（正整数）：
    未显式固定或赋值引用了 LABMON_CPUS（跟随分配核数动态变化）返回 None；多个变量取 max，命令行覆盖 .env 同名变量。"""
    vals = {}
    if env_text is not None:
        for raw in env_text.splitlines():
            line = raw.split("#", 1)[0].strip()
            if not line:
                continue
            for m in _THREAD_VAR_RE.finditer(line):
                k, rhs = m.group(1), m.group(2)
                if "LABMON_CPUS" in rhs:
                    vals.pop(k, None)
                    continue
                v = _parse_pos_int(env.get(k) if env is not None else rhs)
                if v is None and env is not None:
                    v = _parse_pos_int(rhs)
                if v is not None:
                    vals[k] = v
    elif env is not None:
        for k in _C.THREAD_VARS:
            v = _parse_pos_int(env.get(k))
            if v is not None:
                vals[k] = v
    if cmd:
        for m in _THREAD_VAR_RE.finditer(_Q.body(cmd)):
            k, rhs = m.group(1), m.group(2)
            if "LABMON_CPUS" in rhs:
                vals.pop(k, None)
                continue
            v = _parse_pos_int(rhs)
            if v is not None:
                vals[k] = v
    return max(vals.values()) if vals else None


def job_thread_cap(j, env_of=None):
    """运行中任务 j 的显式线程上限（复用队列 .env 与命令行 cmd，thread_cap）：
    env_of(q) 可选（如 Worker.qenv，带 fsig 缓存的 bash source 展开）；未给时按 .env 正文直接解析。"""
    q = j.get("q")
    env_file = q.get("env") if isinstance(q, dict) else None
    if not env_file and j.get("root") and j.get("queue"):
        p = _Q.env_path(j["root"], j["queue"])
        env_file = p if os.path.exists(p) else None
    env_text = _C.read(env_file, None) if env_file else None
    env = env_of(q) if (env_text is not None and env_of is not None and isinstance(q, dict)) else None
    return thread_cap(env_text=env_text, env=env, cmd=j.get("cmd"))


def cpu_hist_rows(hist, j, resets=None):
    """运行中任务 j 同类已完成非 OOM 历史记录（同 tag 同名 › 同 tag › 去种子号同名第一档有 cores_peak 的）：
    cpu_hist_peak 与 cpu_higher_peak 共用，保持 #282 变体隔离与 #300 水印过滤。"""
    if not hist or not j.get("name"):
        return []
    ix = hist_index(hist, resets)
    for kind in (("tag_name", "tag", "name") if j.get("tag") else ("name",)):
        same = [h for h in ix.rows(_C.hist_key(j, kind)) if ran_ok(h) and not h.get("oom") and h.get("cores_peak") is not None]
        if same:
            return same
    return []


def cpu_higher_peak(hist, j, give, resets=None):
    """同类历史中曾分配 give > 当前 give 的最近 HIST_N 次完成的最高 1 分钟峰值核数（无为 None）：
    供 cpu_fit 与 gpu_slack 判定加核是否真能吃进去，避免单线程任务在 cpus=1 ↔ cpus=2 之间触发互斥告警。"""
    if not give:
        return None
    hi = [h for h in cpu_hist_rows(hist, j, resets=resets) if (h.get("give") or 0) > give][-_C.HIST_N:]
    return max(h["cores_peak"] for h in hi) if hi else None


def cpu_fit(j, cap, util, room=None, cards=(), hist_peak=None, thread_cap=None, higher_peak=None):
    """在跑的任务 j（状态 running 的形状：name、gpus、est、use）开跑时给的核数是给少了还是给多了（#46；#37 的“被 CPU 卡住”也是它）。
    从开始量窗口核数起满 CPU_WARM_S（cpu_warm）才判；给的核数 give 是开跑时导出的 LABMON_CPUS（cpus_export(cpu_threads)）；util 各卡近 UTIL_WIN_S 的利用率 {uuid: %}。
    - low（给少了、被 CPU 卡住）：近 CPU_WARM_S 各 1 分钟窗口核数（use.pks）的平均不少于 give × CPU_BOUND_FRAC，且所用的卡里有利用率低于 UTIL_LOW 的
      （卡吃饱了加核也没用；不用卡的不判，单线程脚本本来就只用 1 核）。若队列 .env / 命令行已显式固定线程上限 <= give（thread_cap），
      或同类历史在曾分配更高 give（> 当前 give）的完成记录中最高 1 分钟峰值仍 <= give × 1.1（higher_peak），证明加核也吃不进去，直接抑制 low（#286）。
      sug 建议写的 cpus= 是 give 的 2 倍，封顶到这一类每条最多能给的（room：cpu_budget 的结果，#112；
      不给时封顶到记账上限 cap）；不比 give 多（已给到上限、配额被别的任务与同类分完了）为 None。low 另带 room 原样（看板写进告警：配额、别的任务记了多少）。
    - high（给多了）：估计来自清单的 cpus=（est.cpu_src 是“提示值”；按历史估的会往实测靠、按实测收小了记账的已经让出，都不判），跑到现在的 1 分钟峰值 use.cores_peak
      （若传了同类历史完成最高峰值 hist_peak，则与它取大，避免已知后段高核的多阶段同类任务在前段早判）不超过 give × CPU_SPARE_FRAC、且少至少 CPU_SPARE_MIN 核
      （看整段峰值：开头加载阶段用过的核不算多给）。sug 按实测峰值估（cpu_from_peak，同 estimate）。
    返回 {how, avg 近 10 分钟平均核数, peak 整段峰值, give, sug}（low 另有 room），都不是为 None。占位任务、没有估计的不判。
    gpu_slack（fit 开车道）只取 low；状态里运行中任务的 cpu_fit 是它，看板据此出只给实验会话的 cpu_low:、cpu_high: 告警。"""
    u, e = j.get("use") or {}, j.get("est")
    if _C.is_hold(j.get("name")) or not e or not cpu_warm(u, _C.CPU_FIT_WARM_S):
        return None
    give = cpus_export(cpu_threads(e), cap, job_ngpu(j), cards)
    avg = round(sum(x[1] for x in u["pks"]) / len(u["pks"]), 2)
    peak = u.get("cores_peak") or max(x[1] for x in u["pks"])
    out = {"avg": avg, "peak": peak, "give": give}
    if avg >= give * _C.CPU_BOUND_FRAC and any((util.get(g) is not None and util[g] < _C.UTIL_LOW) for g in j.get("gpus") or []):
        if (thread_cap is not None and thread_cap <= give) or (higher_peak is not None and higher_peak <= give * 1.1 + 1e-6):
            return None
        lim = room["per"] if room else cap
        return dict(out, how="low", sug=2 * give if lim is None else min(2 * give, lim) if lim > give else None, room=room)
    eff_peak = max(peak, hist_peak) if hist_peak is not None else peak
    if is_hint_src(e.get("cpu_src")) and e.get("cpus") and eff_peak <= give * _C.CPU_SPARE_FRAC and give - eff_peak >= _C.CPU_SPARE_MIN:
        return dict(out, how="high", sug=cpu_from_peak(peak))
    return None


def gpu_slack(cards, jobs, th, cap, hist=None, env_of=None, resets=None):
    """卡吃不满是不是真有余量（fit 开车道、并行清单加行门槛（local_cards）共用一条规则，#35、#37）：
    cards [{uuid, util 近 10 分钟利用率 %（样本不够为 None）}]；jobs 在跑的（状态 running 的形状：name、gpus、est、use）；
    th 是状态的 throttle（Worker.throttle：这一段限流，门槛 THR_HOT、THR_COOL 只在 thr_step；没在限流为 None）；cap 记账上限（cpu_cap）；
    hist 与 env_of 可选，传给 job_thread_cap / cpu_higher_peak 与 cpu_fit 保持唯一口径，避免锁线程或加核无效的单线程任务阻拦同卡开新车道（#286）。
    返回 {throttle: 限流时的那句说明、否则 None（这台先减线程，不开新车道）,
    bound: {卡 uuid: [(任务, 平均核数, 给的核数)]}：利用率低于 UTIL_LOW 的卡上被 CPU 卡住的在跑任务（cpu_fit 的 low；先给它们加核，不在这张卡上开新车道）}。"""
    util = {c["uuid"]: c.get("util") for c in cards}
    low = {u for u, v in util.items() if v is not None and v < _C.UTIL_LOW}
    bound = {}
    for j in jobs:
        e = j.get("est")
        give = cpus_export(cpu_threads(e), cap, job_ngpu(j), cards) if e else None
        tc = job_thread_cap(j, env_of=env_of) if give is not None else None
        hp = cpu_higher_peak(hist, j, give, resets=resets) if (hist and give is not None) else None
        b = cpu_fit(j, cap, util, cards=cards, thread_cap=tc, higher_peak=hp)
        for u in j.get("gpus") or []:
            if b and b["how"] == "low" and u in low:
                bound.setdefault(u, []).append((j["name"], b["avg"], b["give"]))
    thr = None if th is None else th.get("thr")
    return {"throttle": None if th is None else "容器 CPU 在限流（%s，已持续 %d 分钟）" % (
        "近 1 分钟 %.0f%% 的周期被限流" % thr if thr is not None else "近 1 分钟被限流的周期过了门槛", th.get("for", 0) // 60), "bound": bound}


class SchedMixin:

    def local_cards(self):
        """并行清单往上加行能往哪几张卡放（#43）：(卡号列表, None)，或 (None, 不加的原因)。与 fit 同一条规则（gpu_slack）：容器在限流不加；
        吃满了的卡（util_full：近 10 分钟利用率到 UTIL_FULL 算满，降到 UTIL_FULL_CLEAR 以下才算不满，#579）、利用率低于 UTIL_LOW 而上面在跑的被 CPU 卡住的卡（先加核）
        与 Apple Silicon MPS 逻辑卡（默认单卡互斥）不放；还没有利用率样本的卡照放。加行门槛（par_gate）、推演的 card_cap 与调 par 提示的空卡（forecast.spare_cards）
        都按它，滞回状态 self.ufull 同一份。
        同一组利用率重复调结论不变（滞回对同一输入幂等），一轮里调几次都一致。"""
        now = _C.time.time()
        u10, gs = self.util10(now), self.info.get("gpus") or []
        cards = [{"i": g["i"], "uuid": g["uuid"], "util": u10.get(g["uuid"]), "backend": g.get("backend")} for g in gs]
        self.ufull = {c["uuid"] for c in cards if _M.util_full(c["uuid"] in self.ufull, c["util"])}
        sl = gpu_slack(cards, list(self.running.values()), self.throttle(now), _M.cpu_cap(self.info.get("cpu_quota"), self.info.get("cpu_quota_src")),
                          hist=self.hist, env_of=self.qenv, resets=getattr(self, "hist_resets", None))
        if sl["throttle"] is not None:
            return None, sl["throttle"] + "：先减线程，不再给这条清单加行"
        if cards and all(c.get("backend") == "mps" for c in cards):
            return None, "Apple Silicon MPS 逻辑卡默认单卡互斥，不再给这条清单加行"
        unacct_blocked = set() if self.allow_shared_gpu() else {u for u, v in (self.other.get("unacct") or {}).items() if v.get("busy")}
        ok = [c["i"] for c in cards if c.get("backend") != "mps" and c["uuid"] not in self.ufull and c["uuid"] not in sl["bound"] and c["uuid"] not in unacct_blocked]
        if ok or not cards:
            return ok or None, None
        if unacct_blocked and all(c["uuid"] in unacct_blocked for c in cards):
            return None, "各卡有外部（如宿主机）占卡，暂不给这条清单加行"
        if sl["bound"]:
            return None, "利用率低的卡上在跑的任务跑满了给它的核：先给它们加核（cpus=），不再给这条清单加行"
        return None, "各卡近 10 分钟利用率吃满了（到 %d%% 算满，降到 %d%% 以下才算有余量），不再给这条清单加行" % (_C.UTIL_FULL, _C.UTIL_FULL_CLEAR)

    # ---- 估计与记账 ----
    def live_cpu(self):
        """本机与同共享盘活跃主机上满 CPU_LIVE_SHRINK_S 的在跑任务实测峰值轨迹（供 estimate 的 cpu_shrink 共用，#292）。"""
        rows = live_cpu_rows(self.running.values(), _M.cpu_cap(self.info.get("cpu_quota"), self.info.get("cpu_quota_src")), self.info.get("gpus") or ())
        for st in (self.peer_st or {}).values():
            info, room = st.get("info") or {}, st.get("room") or {}
            cap = room.get("cpu_cap") if room.get("cpu_cap") is not None else _M.cpu_cap(info.get("cpu_quota"), info.get("cpu_quota_src"))
            rows.extend(live_cpu_rows(st.get("running") or (), cap, info.get("gpus") or ()))
        return rows

    def acct(self, j):
        """运行中任务的记账：max(估计值, 实测)（CPU 开跑满 CPU_WARM_S 后见下；显存让出后见下）。内存 GiB；显存按卡，MB；CPU 核（估计是 job_cpus 取整过的，实测取此刻的核数；占位任务不记）。
        显存让出（#582）：vram_release 判定这一行用卡的进程已退出、同类历史不回卡（j 的 vrel）时，显存只记实测（此刻多半是 0）；回卡当轮 vrel 清掉，回到 max(估计, 实测)。
        CPU 另有回收（#65、#292）：从开始量窗口核数（use 的 pk0）起满 CPU_WARM_S（3 分钟）后，估计那一份换成 min(开跑时给的核数, max(1, 近 CPU_WARM_S 内 1 分钟窗口核数的最大值))，
        再与此刻实测取大：突增当轮立即跟进，回落后经 3 分钟窗口平滑释放。内存、显存是硬资源（超了 OOM），不回收；
        CPU 超用只是被限流变慢。写了 cpus=0 的给 0 核，回收后仍是 0。"""
        e, u = j.get("est") or {"ram": 0.0, "vram": 0.0}, j.get("use") or {}
        vb = u.get("vram_by") or {}
        give = float(cpu_give(e.get("cpus", _C.CPU_DEFAULT), _M.cpu_cap(self.info.get("cpu_quota"), self.info.get("cpu_quota_src")), job_ngpu(j), self.info.get("gpus") or ()))
        if cpu_warm(u):
            win_pks = [x[1] for x in u["pks"] if u["t"] - x[0] < _C.CPU_WARM_S] or [u["pks"][-1][1]]
            give = min(give, max(1.0, max(win_pks)))
        return {"ram": max(e["ram"], u.get("ram") or 0.0),
                "vram": {g: vb.get(g, 0.0) if j.get("vrel") else max(e["vram"] * 1024, vb.get(g, 0.0)) for g in j["gpus"]},
                "cpu": 0.0 if _C.is_hold(j["name"]) else max(give, u.get("cores") or 0.0)}

    def vram_release(self, t):
        """运行中任务的显存让出（#582）：每轮 sample 之后调一次，给每个在跑任务定 vrel（让出的为 GPU 段结束的时刻，否则 None），acct 据此记账。
        让出要同时满足：这一轮 sample 的 GPU 进程查询成功（gp_ok；没查成时已让出的也收回，回到 max(估计, 实测)）；本次运行用过卡、所有用卡的进程退出满 VRAM_REL_S（measure 的 v_off）；所在卡上没有未归因显存（other.unacct 的扣减不到 UNACCT_VRAM_MB，
        防 PID 映射不上把还在卡上的当成离卡）；不是独占、占位任务；不在借来的主机上（回卡会挤到对方）、不是 Windows 或 MPS（量不到单进程显存）；
        同类历史允许（vram_tail_ok）。回卡（measure 记的 v_back 涨了）：这一类本 worker 里不再让出（vback_keys，用量行要等那一行收尾才写）；这一行之前让出过的，
        给同卡在跑的各任务（含它自己）的 use 记 vback（同项目记任务名，别的项目只记 True），这些任务之后 CUDA OOM 按被挤掉重排、不抬同类估计（squeezed_by），并记一条事件。"""
        if not self.gp_ok:                    # 这一轮 GPU 进程没查成（或 sample 出错）：vram_by 是空的、未归因也是旧的，让出的先收回、回到保守记账；
            for j in self.running.values():   # 记住让出过（_vrel0），查成的那一轮若认出回卡照样标同卡任务
                if j.get("vrel"):
                    j["_vrel0"], j["vrel"] = j["vrel"], None
            return
        unacct = self.other.get("unacct") or {}
        mps = {g["uuid"] for g in self.info.get("gpus") or [] if g.get("backend") == "mps"}
        off = self.guest() or _OS.is_windows()
        for j in list(self.running.values()):
            u = j.get("use") or {}
            prev, nb = j.get("vrel") or j.pop("_vrel0", None), u.get("v_back") or 0
            if nb > j.get("_vb", 0):
                self.vback_keys |= {_C.hist_key(j, k) for k in vram_kinds(j)}
                if prev:
                    for k in self.running.values():
                        if set(k.get("gpus") or ()) & set(j.get("gpus") or ()):   # 别的项目的任务名不进对方的日志与状态
                            k.setdefault("use", {})["vback"] = j["name"] if k.get("project") == j.get("project") else True
                    self.event("worker", "%s 让出显存后又回到卡上（GPU 段 %s 结束），同类不再让出；同卡任务因此显存不够的按被挤掉重排"
                               % (j["name"], _C.now_str(prev)[11:16]), name=j["name"], project=j.get("project"))
            j["_vb"] = nb
            gs = j.get("gpus") or []
            ok = (not off and gs and u.get("v_off") is not None and t - u["v_off"] >= _C.VRAM_REL_S
                  and not j.get("excl") and not _C.is_hold(j["name"]) and not j.get("ext")
                  and not any(g in mps or (unacct.get(g) or {}).get("deduct", 0.0) >= _C.UNACCT_VRAM_MB for g in gs))
            if ok and any(_C.hist_key(j, k) in self.vback_keys for k in vram_kinds(j)):
                ok = False
            if ok:
                if self._vrel_ok[0] != self.hist_v:          # 同类历史判定按用量记录的版本缓存：每轮 acct 要算好几遍，不每次扫历史
                    self._vrel_ok = (self.hist_v, {})
                ck = (j.get("project"), j.get("tag"), _C.base_name(j["name"]))
                if ck not in self._vrel_ok[1]:
                    self._vrel_ok[1][ck] = vram_tail_ok(self.hist, j)
                ok = self._vrel_ok[1][ck]
            j["vrel"] = (prev or u["v_off"]) if ok else None

    def vram_defer(self, j):
        """已退出的清单任务要不要晚一轮收尾（#582，settle 在 finish 之前问）：同卡有让出了显存的任务（vrel）、它又是 CUDA OOM 失败的，
        可能是那条在两轮采样之间回卡把它挤掉的；先留在 running 里一轮，等这一轮 sample 与 vram_release 认出回卡、给它记上 vback，
        下一轮 finish 才能按被挤掉重排、不抬同类估计。每个任务只晚一轮（_vwait）；已有 vback、停下的、人工终止的、单元不晚。"""
        if j.get("_vwait") or j.get("kind") == "slot" or j.get("stopping") or j.get("killing") or (j.get("use") or {}).get("vback"):
            return False
        gs = set(j.get("gpus") or ())
        if not gs or not any(k is not j and (k.get("vrel") or k.get("_vrel0")) and gs & set(k.get("gpus") or ()) for k in self.running.values()):
            return False
        q = j.get("q") or {}
        if j.get("state_gone") or not q.get("state") or not os.path.isdir(q["state"]):
            return False
        rc = _C.read(os.path.join(q["state"], j["name"] + ".rc"))
        if rc == "0" or _M.oom_of(j, rc) != "vram":
            return False
        j["_vwait"] = True
        return True

    def cpus_for(self, j):
        """开跑时导出的 LABMON_CPUS：给的核数（cpu_threads：一般就是估计核数，按实测收小了记账的仍按清单的 cpus=）封顶到该任务在这台的上限（cpu_give），
        至少 1（写 cpus=0 的不记账，也给 1）。"""
        return cpus_export(cpu_threads(j["est"]), _M.cpu_cap(self.info.get("cpu_quota"), self.info.get("cpu_quota_src")), job_ngpu(j), self.info.get("gpus") or ())

    def _mem_bounds(self):
        """统一计算内存可用上限与安全余量 (room, margin)（GiB）：
        - 未配 mem_quota_gb 或配额不低于物理上限时，按物理上限与 ram_margin(limit) 计算；
        - 配了小于物理上限的 mem_quota_gb 时，余量按 ram_margin(mem_quota_gb) 缩放到配额口径（避免整机大余量吃光小配额），
          同时 room 受 phys_room - phys_margin + eff_margin 封顶，保证物理紧张时仍严守物理安全线。"""
        m = self.info.get("mem")
        if not m or not m.get("limit"):
            return None, None
        limit = float(m["limit"])
        obs = sum((j.get("use") or {}).get("ram") or 0.0 for j in self.running.values())
        k = self.keep() or {}
        left = max(0.0, k["ram"] - (self.other["ram"] or 0.0)) if k.get("ram") and self.held() else 0.0
        phys_room = limit - max(0.0, m["anon"] - obs) - left
        phys_margin = ram_margin(limit)
        mq = getattr(self, "_mem_quota_gb", None)
        if mq is not None and mq > 0 and float(mq) < limit:
            mq_f = float(mq)
            eff_margin = ram_margin(mq_f)
            room = min(mq_f, phys_room - phys_margin + eff_margin)
            return room, eff_margin
        return phys_room, phys_margin

    def mem_room(self):
        """labmon 的任务全停时容器内存还能放多少（GiB）：上限 − labmon 之外收不回的内存 − 借来的主机上给对方留着、对方还没用上的部分。
        labmon 之外 = 收不回的内存（mem.anon，不算页缓存）− 我们任务的实测：读数据留下的页缓存内核会先回收，不算别人的（#4 维护者定）。
        若主机配置了 mem_quota_gb（个人电脑/独立机防卡顿软上限，#402），由 _mem_bounds 与安全余量统一协调口径。
        读不到上限时为 None。在跑任务的记账由快照（snapshot）里的 jobs 扣（ram_free）。"""
        return self._mem_bounds()[0]

    def cpu_room(self):
        """labmon 的任务全停时还能给多少核（与 mem_room 同构）：记账上限（配额向下取整）− labmon 之外的 − 给对方留的 − ka.sh 停不了的保活。
        labmon 之外的按快照的 cpu（连着两轮占 1 核以上才算，零碎的 shell、一轮尖峰不算）；借来的主机上取 max(对方实测, keep.cpu)
        （对方还没用上的预留也扣；借来时对方空着的不预先留）。对方另起、ka.sh 停不了的保活不算对方的用量（不和预留取 max），
        它这一段占的核（other.ka_cpu）另扣，不看连着几轮（#37）。旧 gpu_queue.sh 的任务不记账，此刻用的核也算 labmon 之外。
        读不到配额为 None（不记 CPU）。在跑任务的记账由快照的 jobs 扣（cpu_free）。"""
        cap = _M.cpu_cap(self.info.get("cpu_quota"), self.info.get("cpu_quota_src"))
        if cap is None:
            return None
        o = (self.other["cpu"] or 0.0) if self.cpu_n >= 2 else 0.0
        k = self.keep() or {}
        ext = sum((j.get("use") or {}).get("cores") or 0.0 for j in self.ext.values())   # 旧 gpu_queue.sh 的任务不记账，此刻用的核算 labmon 之外（同 mem_room）
        return cap - (max(o, k["cpu"]) if k.get("cpu") and self.held() else o) - self.other.get("ka_cpu", 0.0) - ext

    def snapshot(self, limits, gpus=None, gp=()):
        """资源快照：准入核心 place 的输入（字段见 place 的说明），真放行每放一个就重拼一份（前面放行的已进 running），
        推演（forecast、shadow）拿它当起点。gpus 是 query_gpus 给的各卡空闲（停保活之后查的），不给时用 sample 读到的；
        gp 是 gpu_now 给的此刻 GPU 进程（有独占请求时才查）。holds 就是 excl_hold 本身：place 在里面留卡、清卡；gholds 同理是成组留的资源 gang_hold。"""
        now = _C.time.time()
        m = self.info.get("mem") or {}
        info = {g["uuid"]: g for g in self.info.get("gpus") or []}
        if gpus is None:
            gpus = [(g["i"], g["uuid"], g["free"]) for g in info.values()]
        seen, jobs = {}, []                   # seen：我们在跑任务在各卡上实测的显存。nvidia-smi 的空闲已经扣了它，记账在 jobs 里再扣，卡的 free 先加回去
        for j in self.running.values():
            a, vb = self.acct(j), (j.get("use") or {}).get("vram_by") or {}
            for g in j["gpus"]:
                seen[g] = seen.get(g, 0.0) + vb.get(g, 0.0)
            jobs.append({"key": j["key"], "lane": _C.lane_key(j), "project": j.get("project"), "name": j["name"], "t0": j["t0"], "t1": self.run_end(j, now),
                         "gpus": j["gpus"], "vram": a["vram"], "ram": a["ram"], "cpu": a["cpu"], "excl": j.get("excl"), "tag": j.get("tag"),
                         "hold": _C.is_hold(j["name"]), "ngpu": j.get("ngpu", 1), "use": j.get("use") or {}, "cards": self.job_cards(j), "gang": j.get("gang"),
                         "c_spans": [list(s) for s in ((j.get("use") or {}).get("c_spans") or ())]})
        stuck = {}                            # worker 停不了的保活（ka_stuck，#102）：推演当它一直占着（卡的 other 只有推演用；真放行的空闲是 nvidia-smi 实测、已扣）
        for g in self.gp if self.ka_stuck() else ():
            if g["owner"] == "keepalive":
                stuck[g["uuid"]] = stuck.get(g["uuid"], 0.0) + g["mb"]
        unacct = self.other.get("unacct") or {}
        unacct_busy = {u for u, v in unacct.items() if v.get("busy")}
        block_unacct = set() if self.allow_shared_gpu() else unacct_busy
        vq_gb = getattr(self, "_vram_quota_gb", None)
        vq_mb = float(vq_gb) * 1024.0 if (vq_gb is not None and vq_gb > 0) else None
        cards = []
        for i, u, f in gpus:
            back, tot = seen.get(u, 0.0), (info.get(u) or {}).get("total") or 0.0
            if tot:                           # 加回的不超过此刻卡上真有的（总显存 − 空闲 − labmon 之外的）：sample 之后、查空闲之前退出的进程，空闲里已含它的显存，不再加一遍（#582）
                back = min(back, max(0.0, tot - f - self.other["vram"].get(u, 0.0)))
            eff_free = f - self.keep_left(i, u) + back
            if vq_mb is not None:
                eff_free = min(eff_free, vq_mb)
            cards.append({"i": i, "uuid": u, "total": (info.get(u) or {}).get("total") or 0.0, "keep": self.keep_left(i, u),
                          "other": self.other["vram"].get(u, 0.0) + stuck.get(u, 0.0), "free": eff_free,
                          "vram_cap": vq_mb,
                          "ka": bool(self.other["ka"].get(u)),
                          "backend": (info.get(u) or {}).get("backend"),
                          "unacct_mb": (unacct.get(u) or {}).get("deduct") or 0.0,
                          "unacct_busy": u in unacct_busy,
                          "unacct_why": (unacct.get(u) or {}).get("why") or ""})
        mem_room, mem_margin = self._mem_bounds()
        return {"cards": cards, "ngpus": max(len(info), len(cards)), "os": self.info.get("os"), "limit": m.get("limit"), "room": mem_room, "margin": mem_margin,
                "cpu_cap": _M.cpu_cap(self.info.get("cpu_quota"), self.info.get("cpu_quota_src")), "cpu_room": self.cpu_room(),
                "jobs": jobs, "ext": list(self.ext.values()), "gp": list(gp), "cpu": self.other["cpu"] if self.cpu_n >= 2 else None,
                "holds": self.excl_hold, "tags": limits.get("tags") or {}, "owner": {u for u in self.back_last if u not in ("ram", "cpu")},
                "unacct": block_unacct, "unacct_info": {u: unacct[u] for u in unacct_busy},
                "who": "对方" if self.guest() else "labmon 之外的进程", "kept": self.held(), "cut": None, "brief": False,
                # 成组（#180）：gholds 就是 gang_hold 本身（place 在里面留、放、让）；gangs 组里何时能一起开跑（gang_sync 的 gsim）；gfirst 这一轮最早放得下的时刻（推演里用）
                "gholds": self.gang_hold, "gangs": self.gsim, "gfirst": {}}

    def model(self):
        """这台的 GPU 型号（时长只认同型号的记录）；看不到卡为 None。"""
        return ((self.info.get("gpus") or [{}])[0]).get("name")

    def req_dur(self, r, k=None, src=False, cut=False):
        """请求或运行中任务的预计时长（分钟，duration；估不出为 None）：清单任务取 queue_durs 算好的（按 k_now），单元现算（k 为 1）；
        给了 k（同卡并行数，运行中任务自己的 k_of）时按它挑同类记录，清单任务经 dur_k（与推演同一个缓存）。
        写了依赖的占位任务从开始（还没开始的按现在）到 dep_end 给的放行时刻，ends 用上一次推演汇的。
        成组的成员（不给 k 时）取组里各成员里最长的（gang_dur）：截止前跑不完、回填都按整组算（#180）。
        截止前的准入与回填（fits_before 再乘 DUR_MARGIN）、“开跑先记一笔”与运行中任务的预计结束（run_end，传 k）用。
        src=True 时返回 (分钟, 依据)：截止前跑不完的原因写明估时从哪来（override_hit，#134）。
        cut=True 时给截止前的准入用的时长（duration 的 cut，已含余量，#139），依据是“怎么算的；估时从哪来”。"""
        f = "cut" if cut else "min"
        if k is None and r.get("gang") and r.get("kind", "queue") == "queue":
            d = self.gang_dur(r, f)
            return (d, "成组 %s 里最长的成员" % r["gang"]) if src else d
        if r.get("kind", "queue") != "queue":
            d = duration(self.hist, r, self.model(), 1 if k is None else k)
        elif k is None:
            d = self.durs.get(_C.lane_key(r), {}).get(r["name"])
        else:
            d = self.dur_k(r)(k)
        why = d and ("%s；%s" % (d["cut_src"], d["src"]) if cut else d.get("src"))
        d = d and d[f]
        if _C.is_hold(r["name"]) and r.get("project") and _DP.dep_keys(r):
            t0 = r.get("t0") or _C.time.time()
            e = _DP.dep_end(_DP.dep_keys(r), t0, self.ends, self.dead)
            d, why = None if e is None else (e - t0) / 60 * (_C.DUR_MARGIN if cut else 1), "等依赖放行"
        return (d, why) if src else d

    def reload_hist(self):
        h = _C.load_hist(self.hist_cache, host=self.host, standalone=self.local_home())
        rs = _C.load_hist_resets(self.hist_reset_cache, host=self.host, standalone=self.local_home())
        if h is not None:
            self.hist = h
        if rs is not None:
            self.hist_resets = rs
        if h is not None or rs is not None:
            self.hist_v += 1

    def queue_durs(self, queues):
        """各队列清单里每个任务的预计时长（duration，写进状态）与资源估计（estimate），推演（forecast）与截止前的准入用；
        清单、历史与型号都没变就沿用上次的。运行中任务的依赖（deps、deps_any）也按此刻的清单行更新：占位任务跑着时补写的 after= 下一轮就生效
        （它是开跑时从清单行读的，不更新就要等 worker 重启接管）。"""
        lists = {}
        for q in queues:
            if q.get("sleeping"):                 # 休眠队列不读清单与不重算估时（#164）
                continue
            try:
                m = _C.fsig(q["jobs_path"])
            except OSError:
                continue
            c = self.qlists.get(q["key"])
            lists[q["key"]] = c if c and c[0] == m else (m, [(n, _Q.hints(cmd)) for n, cmd in _Q.list_jobs(q)])
        self.qlists = lists
        for j in self.running.values():
            k = _C.lane_key(j)
            h = _Q.first_rows(lists[k][1]).get(j["name"]) if k in lists else None
            if h:
                j["deps"], j["deps_any"] = h["deps"], h["deps_any"]
        kn, runs, live = self.k_now(), self.run_tot(), self.live_cpu()
        # 运行中任务那一行按它自己的 k（k_of，同 run_end；dur_k 按取整的 k 缓存）：看板据它算剩余、写回 eta.json，不能按给新任务的 k_now（#138）
        rk = {k: conc_key(self.k_of(j)) for k, j in self.running.items() if not _C.is_hold(j["name"])}
        live_sig = tuple(sorted((x.get("project") or "", x.get("tag") or "", _C.base_name(x["name"]), x["give"], cpu_from_peak(x["cores_peak"])) for x in live))
        # 历史只认本机排队行与在跑任务用到的那几组（上一次算时记下的 durs_dep）有没有新行（#612）：别的项目、别的同类跑完一行不重算、不触发重推
        rs = getattr(self, "hist_resets", None)
        ixd, ixe = hist_index(self.hist), hist_index(self.hist, rs)
        dd, de = self.durs_dep
        key = ((ixd.uid, ixd.ver(dd), ixe.uid, ixe.ver(de)), self.model(), tuple(sorted((k, c[0]) for k, c in lists.items())), kn,
               tuple(sorted((k, tuple(v)) for k, v in runs.items())), tuple(sorted((k, self.running[k]["name"], c) for k, c in rk.items())), live_sig)
        if key == self.durs_key:
            return
        self.durs, self.qest, memo = {}, {}, {}
        dd, de = self.durs_dep = (set(), set())
        if self.durk_v != (ixd.uid, self.model()) or len(self.durk) > _C.DURK_MAX:   # dur_k 的缓存条目各自按用到的组核对版本（#598、#612）
            self.durk, self.durk_v = {}, (ixd.uid, self.model())
        for q in queues:
            if q.get("sleeping"):
                continue
            out = self.durs[q["key"]] = {}
            est = self.qest[q["key"]] = {}
            mine = {j["name"]: (j, rk[k]) for k, j in self.running.items() if k in rk and _C.lane_key(j) == q["key"]}   # 这条清单在跑的（并行清单有几行，#147）
            for n, h in lists.get(q["key"], (0, []))[1]:
                d = self.dur_k(mine[n][0], dd)(mine[n][1]) if n in mine else self.dur_k(dict(h, name=n, project=q["project"], root=q["root"], queue=q["jobs"]), dd)(kn)
                if d:
                    out[n] = dict(d, min=round(d["min"], 1))
                k = (q["key"], h["tag"], _C.base_name(n), h["ram"], h["vram"], h["cpus"])      # 同类任务的估计一样，清单长时省得每个都扫一遍历史
                if k not in memo:
                    memo[k] = estimate(self.hist, dict(h, name=n, project=q["project"], root=q["root"], queue=q["jobs"]),
                                       live=live, resets=rs, deps=de)
                est[n] = memo[k]
        for k, j in self.running.items():         # 在跑任务的预计结束（run_end 经 dur_k）也随这几组变：按它自己的并行数算一遍，记下用到的组
            if k in rk:
                self.dur_k(j, dd)(rk[k])
        self.durs_key = ((ixd.uid, ixd.ver(dd), ixe.uid, ixe.ver(de)),) + key[1:]

    def k_now(self):
        """此刻放一个新任务会遇到几条同卡的 labmon 任务（含自己）：最空的那张卡上在跑的（占位任务不算）+ 1；没有卡为 1。
        清单任务写进状态的预计时长、截止前的准入（req_dur）按它挑同类记录（duration 的 k，#67；准入在选卡前判截止，按最空的卡）。"""
        cards = [g["uuid"] for g in self.info.get("gpus") or []]
        return min((1 + sum(1 for j in self.running.values() if not _C.is_hold(j["name"]) and u in (j.get("gpus") or [])) for u in cards), default=1)

    def k_of(self, j):
        """运行中任务自己的同卡并行数（含自己）：measure 记的 use.conc（按时间加权，与用量行的 conc 同口径，duration 挑记录比的就是它）；
        还没量到时按此刻它那几张卡上的 labmon 任务数（占位任务不算，多卡取平均）；不用卡的为 1。
        运行中任务的预计结束（run_end）与读写拥塞嫌疑（io_suspect）按它挑同类记录，不按给新任务的 k_now（#86）。"""
        c = (j.get("use") or {}).get("conc")
        on = j.get("gpus") or []
        if c or not on:
            return c or 1
        return _M.card_conc(j, on, self.running.values())

    def run_tot(self):
        """在跑任务按日志进度估的总时长（模块级 run_tot，fit 也用）。"""
        return run_tot(self.running.values(), self.eta, self.eta_t, self.eta_prog)

    def dur_k(self, r, deps=None):
        """清单里一个任务在同卡有 k 条 labmon 任务（含自己）时的预计时长（duration 的结果；估不出为 None）：返回 k → 结果 的函数，
        推演按开跑时那几张卡上的任务数调它（job_spec 的 durk）。r 是清单行（hints 加 name、project、root、queue）、请求或运行中任务（清单在 q 里）：
        tag 与所在清单要传进 duration，同类没有历史时借同 tag、同一清单的比值（#113）。
        按 (任务, 在跑同类按进度估的总长, k) 缓存：duration 的输入全在键里，每条记下用到的历史组与当时的版本，那几组有新行才重算（#598、#612；
        以前清单、在跑的、实测核数一变就整份清掉，后来是历史有任何新行就整份清掉）；deps 给了时把用到的组并进去（queue_durs 的缓存键）。"""
        q = r.get("q") or {}
        x = {"name": r["name"], "project": r.get("project"), "est_min": r.get("est_min"), "tag": r.get("tag"),
             "root": r.get("root") or q.get("root"), "queue": r.get("queue") or q.get("jobs")}
        run = [m for n, m in self.run_tot().get((x["project"], _C.base_name(x["name"])), []) if n != x["name"]]
        ck = (x["project"], x["name"], x["est_min"], x["tag"], x["root"], x["queue"], tuple(run))

        ix = hist_index(self.hist)

        def f(k):
            k = conc_key(k)
            c = self.durk.get(ck + (k,))
            if c is None or c[0] != ix.uid or ix.ver(c[1]) != c[2]:   # 用到的组有了新行才重算（#612）
                dp = set()
                d = duration(self.hist, x, self.model(), k, run, deps=dp)
                c = self.durk[ck + (k,)] = (ix.uid, dp, ix.ver(dp), d)
            if deps is not None:
                deps.update(c[1])
            return c[3]
        return f

    def load_eta(self):
        """看板写来的运行中任务预计结束 {"t": 写的时刻, "jobs": {"项目|任务": 时刻}, "prog": ["项目|任务", …]}（项目看板算的；prog 是其中真正按日志进度外推的，#149）；文件变了才重读。"""
        try:
            m = _C.fsig(self.p.eta)
        except OSError:
            self.eta, self.eta_prog, self.eta_t, self.eta_m = {}, set(), 0, None
            return
        if m != self.eta_m:
            try:
                d = json.loads(_C.read(self.p.eta, "{}") or "{}")
            except ValueError:
                d = {}
            p = d.get("prog")
            self.eta, self.eta_prog, self.eta_t, self.eta_m = d.get("jobs") or {}, set(p) if isinstance(p, list) else set(), d.get("t") or 0, m

    def run_end(self, j, now):
        """运行中任务的预计结束：看板写来的（任务开始后写的才算这一次）、否则 开始 + 累计挂起 + 预计时长；超了预计的剩余按 overrun_left 估（已跑不含挂起的 20%、至少 10 分钟，#149），
        不当“马上结束”。时长不明的（没估时也没有同类历史）为 None。
        占位任务不看看板写来的（它没有日志进度，看板的就是推演的回声）；写了 after= 的等的都已结束时算现在（它下一次检查就放行）。"""
        hold = _C.is_hold(j["name"])
        e = None if hold else self.eta.get("%s|%s" % (j.get("project"), j["name"]))
        d = self.req_dur(j, self.k_of(j))
        sus = _M.job_sus(j, now)
        end = e if e and self.eta_t >= j["t0"] else j["t0"] + sus + d * 60 if d is not None else None
        if end is None or end > now:
            return end
        return now if hold and _DP.dep_keys(j) else now + _C.overrun_left(max(0.0, now - j["t0"] - sus))

    # ---- 调度设置与公平份额 ----
    def policy(self):
        """调度设置：看板写来的 sched.json（用户级主机清单的 [sched]），没写的用缺省（POLICY）。返回 {cap 秒, hl 秒, w {项目: 权重}, own {项目: 人员键},
        pw {人员键: 权重}, pool, pool_hosts, claim, standalone, disk_warn_gb, disk_stop_gb, disk_quota_gb}。
        pool_hosts 是所在共有池的成员主机（含本机，排好序的列表；池外主机没有）：份额只算它们的用量（share_base，#683）。
        own 是看板按项目主人写的（owner，#23；人员名的短哈希，不是名字）：同一个键的几个项目在 fair_key 里合起来算一份；
        pw 是算力池按成员配置的权重映射（person_weight，#455；键同 own 的短哈希，未写为 1.0）。"""
        try:
            d = json.loads(_C.read(self.p.sched, "{}") or "{}")
        except ValueError:
            d = {}
        if "standalone" in d:
            self._sched_standalone = bool(d.get("standalone"))
        st = self.local_home()
        own = d.get("owner") if isinstance(d.get("owner"), dict) else {}
        pw_raw = d.get("person_weight") if isinstance(d.get("person_weight"), dict) else {}
        pw = {}
        for k, v in pw_raw.items():
            if k and isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and 0 < v <= 1000:
                fv = float(v)
                if abs(fv - 1.0) >= 1e-9:
                    pw[str(k)] = fv
        def _opt_num(k, default=None):
            v = d.get(k)
            if v is None:
                return default
            try:
                return float(v)
            except (TypeError, ValueError):
                return default
        out = {"cap": float(d["wait_cap_min"]) * 60 if d.get("wait_cap_min") else _C.POLICY["cap"],
               "hl": float(d["half_life_h"]) * 3600 if d.get("half_life_h") else _C.POLICY["hl"],
               "w": {str(k): float(v) for k, v in (d.get("weight") or {}).items()},
               "own": {str(k): str(v) for k, v in own.items() if v},
               "pw": pw}
        pool_raw = d.get("pool")
        if isinstance(pool_raw, str) and pool_raw.strip():
            out["pool"] = pool_raw.strip()
            ph = d.get("pool_hosts")
            if isinstance(ph, list):        # 池的份额只算池成员主机（#683）：看板只给池成员写，并上本机
                out["pool_hosts"] = sorted({str(x) for x in ph if x} | {self.host})   # 列表：pol 要能进推演的 json 键
        if isinstance(d.get("claim"), list):    # 从哪几个池的共享清单逐行认领（#671，看板 pool.claim_sources 写；逐条在 core.shared_sources 里核）
            out["claim"] = d["claim"]
        if "allowed_projects" in d:
            ap = d.get("allowed_projects")
            out["allowed_projects"] = [str(x) for x in ap] if isinstance(ap, list) else None
        op = d.get("owner_projects")
        if isinstance(op, list):
            op_list = sorted({str(x) for x in op if x})
            if op_list:
                out["owner_projects"] = op_list
        env_cq = os.environ.get("LABMON_CPU_QUOTA")
        env_mq = _M.num(os.environ.get("LABMON_MEM_QUOTA_GB"))
        env_vq = _M.num(os.environ.get("LABMON_VRAM_QUOTA_GB"))
        env_sg = os.environ.get("LABMON_ALLOW_SHARED_GPU") == "1"
        env_mv = _M.num(os.environ.get("LABMON_MPS_VRAM_GB"))
        if "allow_shared_gpu" in d:
            self._allow_shared_gpu = bool(d.get("allow_shared_gpu"))
        else:
            self._allow_shared_gpu = env_sg
        if "mem_quota_gb" in d:
            mq = _opt_num("mem_quota_gb", None)
            self._mem_quota_gb = mq if mq is not None and mq > 0 else None
        else:
            self._mem_quota_gb = env_mq if env_mq is not None and env_mq > 0 else None
        if "vram_quota_gb" in d:
            vq = _opt_num("vram_quota_gb", None)
            self._vram_quota_gb = vq if vq is not None and vq > 0 else None
        else:
            self._vram_quota_gb = env_vq if env_vq is not None and env_vq > 0 else None
        if "mps_vram_gb" in d:
            mv = _opt_num("mps_vram_gb", None)
            self._mps_vram_gb = mv if mv is not None and mv > 0 else None
        else:
            self._mps_vram_gb = env_mv if env_mv is not None and env_mv > 0 else None
        if st or any(k in d for k in ("standalone", "disk_warn_gb", "disk_stop_gb", "disk_quota_gb", "cpu_quota", "mem_quota_gb", "vram_quota_gb", "allow_shared_gpu", "mps_vram_gb")) or env_cq or env_mq or env_vq or env_sg or env_mv:
            out["standalone"] = st
            out["disk_warn_gb"] = _opt_num("disk_warn_gb", _C.DISK_WARN_GB if st else None)
            out["disk_stop_gb"] = _opt_num("disk_stop_gb", _C.DISK_STOP_GB if st else None)
            out["disk_quota_gb"] = _opt_num("disk_quota_gb", None)
            if "allow_shared_gpu" in d or env_sg:
                out["allow_shared_gpu"] = bool(self._allow_shared_gpu)
            if self._mem_quota_gb is not None:
                out["mem_quota_gb"] = self._mem_quota_gb
            if self._vram_quota_gb is not None:
                out["vram_quota_gb"] = self._vram_quota_gb
            if self._mps_vram_gb is not None:
                out["mps_vram_gb"] = self._mps_vram_gb
            # 区分看板显式清除（"cpu_quota" in d 且为 null）与尚未收到下发（回退启动时的 LABMON_CPU_QUOTA）
            if "cpu_quota" in d:
                cq = _opt_num("cpu_quota", None)
            elif env_cq:
                try:
                    cq = float(env_cq)
                except ValueError:
                    cq = None
            else:
                cq = None
            if cq is not None and cq > 0:
                out["cpu_quota"] = cq
        return out

    def cards(self, ngpu, vram_gib, excl):
        """这台主机上一个任务占几张卡（card_share；卡的总显存取这台最小的那张）。"""
        gs = self.info.get("gpus") or []
        return card_share(ngpu, vram_gib, excl, min((g.get("total") or 0) for g in gs) / 1024 if gs else None, len(gs))

    def job_cards(self, j):
        """运行中任务占几张卡（cards）：按所用的卡数、显存估计值与独占算。份额、快照与用量记录共用。"""
        return self.cards(len(j["gpus"]), (j.get("est") or {}).get("vram") or 0.0, j.get("excl"))

    def peer_every(self, pol=None):
        """跨主机状态重读周期（秒，#797）：共有算力池成员收紧至 PEER_EVERY_POOL（15s），池外维持 PEER_EVERY（60s）。"""
        return _C.PEER_EVERY_POOL if (pol or {}).get("pool_hosts") else _C.PEER_EVERY

    def peer_wait_projs(self, pol):
        """份额考察范围内别的主机上正在排队要卡（非占位、未被临时指令或依赖挡住）的项目集合（#797）：
        优先读新 worker 写的 share.wait，兼容旧 worker 回退读 status.waiting。"""
        sc = pol.get("pool_hosts")
        sc_set = None if sc is None else set(sc)
        out = set()
        for h, st in (self.peer_st or {}).items():
            if sc_set is not None and h not in sc_set:
                continue
            sh = st.get("share") or {}
            if isinstance(sh.get("wait"), list):
                for p in sh["wait"]:
                    if p:
                        out.add(p)
            else:
                out |= wait_gpu_projs(st.get("waiting"))
        return out

    def is_contended(self, now, pol, reqs=()):
        """全池（份额考察范围：池成员按 pol["pool_hosts"]，池外共享盘按同 worker_home 在用主机，独立机按本机）此刻是否处于竞争态（#797）：
        组装本机/同口径在跑非占位 GPU 任务与排队要卡项目后委托唯一纯函数 contended_from 判定。"""
        sc = pol.get("pool_hosts")
        sc_set = None if sc is None else set(sc)
        runs = [(j["project"], self.job_cards(j)) for j in self.running.values()
                if j.get("project") and not _C.is_hold(j["name"])]
        for h, rows in (self.peer_by or {}).items():
            if sc_set is not None and h not in sc_set:
                continue
            runs.extend(rows)
        return contended_from(pol, runs, wait_gpu_projs(reqs) | self.peer_wait_projs(pol))

    def update_cspans(self, now, contended):
        """按本轮竞争态推进本机所有在跑非占位 GPU 任务的动态竞争切片 use["c_spans"]（#797）：
        连续竞争轮次经 pure.merge_spans 自动合并，非竞争轮次暂停追加；重启停机超过 STATUS_STALE_S 的空白期不补记。"""
        for j in self.running.values():
            if _C.is_hold(j["name"]) or self.job_cards(j) <= 0:
                continue
            u = j.setdefault("use", {})
            t_prev = u.get("c_t")
            if t_prev is None:
                t_prev = j["t0"]
            if contended and now > t_prev and now - t_prev <= _C.STATUS_STALE_S:
                u["c_spans"] = _P.merge_spans(u.get("c_spans"), t_prev, now)
            u["c_t"] = now
            u["c_on"] = bool(contended)

    def share_pair(self, now, pol, contended=False):
        """项目层全量与人层竞争期两份衰减 GPU 用量 (use, cuse)（卡·时，#797）：
        - use：项目层照旧按全量 [t0, t1] 积分（含无估时在跑未来 30 分钟保守预记），保住单人多项目 [sched.weight] 权重与偏好顺序；
        - cuse：人层仅按竞争期切片 c_spans 积分（兼容无 c_spans 的旧记录按 [t0, t1] 自然衰减过渡），且在跑未来段仅当 contended=True 时预记。"""
        self.peers(now, every=self.peer_every(pol))
        runs, h_use, h_cuse = self.share_parts(now, pol)
        all_runs = runs + self.own_runs(now)
        use = usage(all_runs, now, pol["hl"], h_use, default_min=_C.DEFAULT_CHARGE_MIN)
        cuse = usage_cuse(all_runs, now, pol["hl"], h_cuse, contended=contended, default_min=_C.DEFAULT_CHARGE_MIN)
        return use, cuse

    def share(self, now, pol):
        """各项目衰减后的全量 GPU 用量（卡·时，兼容既有调用方；委托 share_pair）。"""
        return self.share_pair(now, pol, contended=False)[0]

    def share_parts(self, now, pol):
        """份额里别的主机的那部分：(别的主机在跑的 [(项目, 卡数, 开始, 预计结束[, c_spans])], 跑完的全量用量 hist_use, 跑完的竞争期用量 hist_cuse)。
        份额的口径只在这里定（share_pair 与推演 forecast 共用）：pol 带 pool_hosts（池成员，含本机）时只算这几台的（#683）；
        没有时（池外主机）算同一 worker_home 下的所有主机。"""
        sc = pol.get("pool_hosts")
        runs = self.peer if sc is None else [x for h, rows in self.peer_by.items() if h in sc for x in rows]
        h_use, h_cuse = self.hist_share(now, pol["hl"], tuple(sc) if sc is not None else None)
        return runs, h_use, h_cuse

    def share_base(self, now, pol):
        """份额里别的主机的在跑列表与全量历史用量（兼容既有调用方；委托 share_parts）。"""
        runs, h_use, _ = self.share_parts(now, pol)
        return runs, h_use

    def hist_share(self, now, hl, hosts=None):
        """各主机跑完的（usage.jsonl）两份衰减用量 (项目层全量 hist_use, 人层竞争期 hist_cuse)（卡·时，#612/#797）：
        同一次 hist_since 遍历同步增量维护 self.hacc（全量 [t0, t1]）与 self.hcacc（有 c_spans 列表的按各竞争段，无 c_spans 旧行兼容按 [t0, t1]）；
        历史整份重建过、半衰期、口径（hosts）或历史对象换了才从头加。"""
        acc = getattr(self, "hacc", None)
        cacc = getattr(self, "hcacc", None)
        same = acc is not None and cacc is not None and acc.hl == hl and getattr(self, "hacc_hosts", None) == hosts
        new, self.hacc_at = self.hist_since(getattr(self, "hacc_at", None) if same else None)
        if new is None:
            acc = self.hacc = DecayAcc(hl, now, 30 * 86400)
            cacc = self.hcacc = DecayAcc(hl, now, 30 * 86400)
            self.hacc_hosts = hosts
            new = self.hist
        hs = None if hosts is None else set(hosts)
        for x in new:
            if x.get("shared_hist") or (hs is not None and x.get("host") not in hs):
                continue
            # 只认记了 project 的行（看板的项目 id）：没记的旧行按目录名猜出来的与项目 id 对不上，不计入份额
            n, p = x.get("cards"), x.get("project")
            if n and p and x.get("t1"):                # 30 天前结束的不算（DecayAcc 的窗口，滑出的取值时减掉）
                acc.add(p, n, x["t0"], x["t1"], now)
                if "c_spans" in x and isinstance(x["c_spans"], list):
                    for seg in x["c_spans"]:
                        if isinstance(seg, (list, tuple)) and len(seg) == 2 and seg[1] > seg[0]:
                            cacc.add(p, n, seg[0], seg[1], now)
                else:
                    cacc.add(p, n, x["t0"], x["t1"], now)
        return acc.value(now), cacc.value(now)

    def hist_use(self, now, hl, hosts=None):
        """各主机跑完的全量衰减用量（兼容既有调用方；委托 hist_share）。"""
        return self.hist_share(now, hl, hosts)[0]

    def hist_since(self, at):
        """at（上一次跟到的位置，hist_since 给的）之后用量历史新加的行与新的位置：(新行, 位置)；整份重建过、历史对象换了、落后太多或 at 为 None 时新行为 None，
        调用方从头算（份额 hist_share、依赖完成表 hist_last，#612）。普通列表（fit 读的、测试直接赋值的）认不出改了什么，每次从头算。"""
        h = self.hist
        if not isinstance(h, _C.HistRows):
            return None, None
        return (h.since(*at[1]) if at is not None and at[0] is h else None), (h, (h.v, h.base))

    def own_runs(self, now):
        """本机在跑的任务 [(项目, 卡数, 开始, 预计结束, c_spans)]：算用量，也写进状态的 share.run 给别的主机（#797）。
        无估时且用卡（cards > 0）的在跑任务预计结束按 now + DEFAULT_CHARGE_MIN × 60 保守预记，不改 run_end() 的 None 契约。"""
        out = []
        for j in self.running.values():
            if _C.is_hold(j["name"]):
                continue
            cards = round(self.job_cards(j), 3)
            end = self.run_end(j, now)
            if end is None:
                end = now + _C.DEFAULT_CHARGE_MIN * 60.0 if cards > 0 else now
            cs = [list(s) for s in ((j.get("use") or {}).get("c_spans") or ())]
            out.append((j.get("project"), cards, round(j["t0"]), round(end), cs))
        return out

    def peers(self, now, every=None):
        """别的主机在跑的任务 [(项目, 卡数, 开始, 预计结束[, c_spans])]：各自状态里的 share.run（共享盘上同一个 HOME，池内每 PEER_EVERY_POOL=15s、池外每 PEER_EVERY=60s 重读一次，
        复用 fsig 跳过未变 status.json / returned.json / queues/*.json，几乎零 NFS 开销，#797；STATUS_STALE_S 秒没更新的状态不算，那台 worker 不在）。
        同时按主机记下各自推演（plan，含在跑的 run 条）里每个任务的预计结束（peer_ends，跳过已 stopped 主机）与还会跑的任务（状态里的 todo，见 list_state；peer_todo）：
        依赖等别的主机上的任务时查（dep_state、dep_base_ends、forecast）。
        todo 在那台 worker 不在时（状态没更新、又没有 worker stop 留下的 stopped）DEP_STALE_S 内照样算：续租、重启后那些任务还会跑；
        worker stop 过的（含借用归还）不算。另记下与本机在同一物理机上（状态里共享盘的 clientaddr 相同）的别的主机在跑的任务（peer_box，
        读写拥塞嫌疑的事件里列出）：29、29-15158、29-15159 这类同一物理机的几个容器读到的共享盘计数是同一份，按 addr 归到一起、不相加。
        没过期、没 worker stop 过的状态整份留在 peer_st（推演、共享清单与临时指令），这些主机登记的清单记进 peer_regs（registry 认同一条清单归谁）。
        一并读看板写来的 returned.json（主机清单里已归还的，平台上关了机的自用主机也标成归还）进 gone：它们放行、认领着的行由别的主机代收（run_elsewhere、deps.list_state），依赖照旧按 peer_todo。
        有没有更新看状态里那台 worker 自己写的时刻 t，不看文件修改时间：修改时间是共享盘服务器的时钟，比各容器慢 3 分多钟，看上去总超过 STATUS_STALE_S。"""
        interval = _C.PEER_EVERY if every is None else every
        if now - self.peer_t >= interval:
            self.peer_t, self.peer, self.peer_ends, self.peer_todo, self.peer_box, self.peer_st = now, [], {}, [], [], {}
            self.peer_by = {}
            self.peer_regs = {}
            self.peer_caps = {}
            ret_cache = getattr(self, "peer_ret_cache", None)
            try:
                rsig = _C.fsig(self.p.returned)
            except OSError:
                self.gone = set()
                self.peer_ret_cache = (None, set())
            else:
                if ret_cache and ret_cache[0] == rsig:
                    self.gone = set(ret_cache[1])
                else:
                    try:
                        self.gone = set(json.loads(_C.read(self.p.returned, "{}") or "{}").get("hosts") or [])
                    except (ValueError, AttributeError, TypeError):
                        self.gone = set()
                    self.peer_ret_cache = (rsig, set(self.gone))
            if self.local_home():
                return self.peer
            fcache = getattr(self, "peer_fcache", None)
            if fcache is None:
                fcache = self.peer_fcache = {}
            rcache = getattr(self, "peer_reg_cache", None)
            if rcache is None:
                rcache = self.peer_reg_cache = {}
            addr = ((self.info.get("press") or {}).get("nfs") or {}).get("addr")
            seen_f = set()
            for f in sorted(glob.glob(os.path.join(_C.HOME, "hosts", "*", "status.json"))):
                try:
                    if f == self.p.status:
                        continue
                    seen_f.add(f)
                    sig = _C.fsig(f)
                    cached = fcache.get(f)
                    if cached is not None and cached[0] == sig:
                        st = cached[1]
                    else:
                        st = json.loads(_C.read(f, "{}") or "{}")
                        if isinstance(st, dict):
                            fcache[f] = (sig, st)
                    d, age = os.path.dirname(f), now - (st.get("t") or 0)
                    h = os.path.basename(d)
                    stopped = os.path.exists(os.path.join(d, "stopped"))
                    if age <= _C.DEP_STALE_S and not stopped:
                        self.peer_todo += [(h, age, st["t"], ln) for ln in st.get("todo") or []]
                        self.peer_caps[h] = set(st.get("caps") or ())
                    if age > _C.STATUS_STALE_S:
                        continue
                    if not stopped:
                        self.peer_st[h] = st
                        self.peer_ends[h] = {(ln.get("project"), j["name"]): j.get("t1")
                                             for ln in (st.get("plan") or {}).get("lanes") or [] for j in ln.get("jobs") or []}
                    run = [tuple(x) for x in (st.get("share") or {}).get("run") or []]
                    self.peer += run
                    if run:
                        self.peer_by[h] = run            # 按来源主机分开：池的份额只取池成员的（share_base，#683）
                    if addr and (((st.get("info") or {}).get("press") or {}).get("nfs") or {}).get("addr") == addr:
                        self.peer_box += [(st.get("host") or h, j.get("project"), j["name"]) for j in st.get("running") or [] if not j.get("hold")]
                except (OSError, ValueError, TypeError, AttributeError, KeyError):
                    fcache.pop(f, None)
                    continue
            for k in [k for k in fcache if k not in seen_f]:
                fcache.pop(k, None)
            self.peer_regs = {}
            for h in self.peer_st:
                hc = rcache.setdefault(h, {})
                for _f, reg, _rsig, mtime, _ch in _Q.regs(os.path.join(_C.HOME, "hosts", h, "queues"), cache=hc, with_meta=True):
                    if isinstance(reg, Exception):
                        continue
                    try:
                        o = _Q.load_queue(reg, read_env=False)
                        self.peer_regs.setdefault((os.path.normpath(o["root"]), o["jobs"]), []).append((mtime, h))
                    except (OSError, ValueError, KeyError, TypeError, AttributeError):
                        continue
            for h in [h for h in rcache if h not in self.peer_st]:
                rcache.pop(h, None)
        return self.peer

    def cpu_hist_peak(self, j):
        """运行中任务 j 同类历史完成记录的最高 1 分钟核数峰值（同 tag 同名 › 同 tag › 去种子号同名第一档，跑成功、非 OOM 的近 HIST_N 条）：
        供 cpu_hints 传入 cpu_fit，避免已知后段高核的多阶段同类任务在前 10 分钟低核阶段早判 cpu_high；无历史为 None。"""
        cr = cpu_hist_rows(self.hist, j, resets=getattr(self, "hist_resets", None))[-_C.HIST_N:]
        return max(h["cores_peak"] for h in cr) if cr else None

    def cpu_hints(self, S, util):
        """运行中任务开跑核数给少、给多（cpu_fit，#46）：
        - low（给少了）：同一次运行一旦判出来就留到跑完（j 的 cpu_fit，写进状态、接管时找回），避免 avg/util 在门槛两侧波动时反复出现、消失；
          队列 .env/命令行显式锁线程 <= give 或同类历史在更高 give 下峰值 <= give × 1.1 时自动抑制（#286）；
        - high（给多了）：仅在整段峰值 cores_peak（及同类历史完成峰值）仍显著低于声明核数时保留；若任务后续进入高核阶段使峰值抬头、不再满足 high，
          自动清除 j["cpu_fit"]（因 cores_peak 单调不减，不会再抖回 high），且本次运行不再反转判为 low，避免多阶段任务产生 cpu_high ↔ cpu_low 反向乒乓。
        给少了的建议核数按这台此刻的快照 S 封顶（cpu_budget：配额减同机别的任务已记的、同类几条同时在跑就均分，#112）。
        fit 开车道（gpu_slack）要的是此刻的样子，照旧现算，不用这份。"""
        ngpus = snap_ngpus(S)
        for j in self.running.values():
            prev = j.get("cpu_fit")
            if prev and prev.get("how") == "low":
                continue
            e = j.get("est")
            give = cpus_export(cpu_threads(e), S["cpu_cap"], job_ngpu(j), ngpus) if e else None
            tc = job_thread_cap(j, env_of=self.qenv) if give is not None else None
            hp = cpu_higher_peak(self.hist, j, give, resets=getattr(self, "hist_resets", None)) if give is not None else None
            cur = cpu_fit(j, S["cpu_cap"], util, cpu_budget(S, j), ngpus,
                          hist_peak=self.cpu_hist_peak(j), thread_cap=tc, higher_peak=hp)
            if prev and prev.get("how") == "high":
                if cur and cur.get("how") == "high":
                    j["cpu_fit"] = cur
                else:
                    j["cpu_fit"] = None
                    j["cpu_high_cleared"] = True
            elif cur and cur.get("how") == "low" and j.get("cpu_high_cleared"):
                j["cpu_fit"] = None
            else:
                j["cpu_fit"] = cur

    def io_suspect(self, now):
        """读写拥塞嫌疑（只记录、不拦，#4 维护者定）：在跑的任务已跑过同类历史预计时长（duration 的 same）的 SLOW_RATIO 倍，
        同时共享盘慢（nfs_slow），记一条 io_suspect 事件；同一任务只记一次（io_sus，写进状态、接管时找回）。不改准入与推演。
        事件里列出同一物理机上在跑的别的任务（本机的与 peers 读的 peer_box）；共享盘的延迟与次数只用本机这一份，不把同机几个容器的同一份计数相加。"""
        nf = self.slow
        if not nf:
            return
        for j in list(self.running.values()):
            if j.get("io_sus") or _C.is_hold(j["name"]):
                continue
            d = duration(self.hist, {"name": j["name"], "project": j.get("project"), "est_min": j.get("est_min"), "kind": j.get("kind", "queue")}, self.model(),
                         self.k_of(j))          # 按它自己的同卡并行数比：挤着跑的不和单跑的记录比（#86）
            if not d or not d["same"] or now - j["t0"] < _C.SLOW_RATIO * d["min"] * 60:
                continue
            j["io_sus"] = round(now)
            box = [x["name"] for x in self.running.values() if x is not j and not _C.is_hold(x["name"])] + ["%s 的 %s" % (h, n) for h, _, n in self.peer_box]
            self.event("io_suspect", "读写拥塞嫌疑：%s 已跑 %.0f 分钟，同类历史约 %.0f 分钟（%s）；共享盘此刻 %.0f ms/次（本机基线 %.0f），%.1f 次/秒；同一物理机上还在跑：%s" % (
                j["name"], (now - j["t0"]) / 60, d["min"], d["src"], nf["ms"], nf["base"], nf["ops"], "、".join(box[:6]) or "没有别的任务"),
                name=j["name"], project=j.get("project"), ms=nf["ms"], base=nf["base"], box=box[:12])

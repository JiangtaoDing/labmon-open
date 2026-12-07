"""算力池共享清单的积压推演（#671 PR2）：还没认领的行不再只放在积压推演机一台的卡上推，各消费者（池内成员与同共享盘借来的主机）
从本机推演里报容量快照（shared_room：推演口径的快照字段与本机 plan 的记账行，逐行原样），积压推演机拼回快照，经准入核心 place 判放不放得下，
按“最早能放下的领下一行”用事件堆推（backlog_sched 调 pure.event_sched，Graham list scheduling）；只出展示与依赖用的时刻，不驱动挪动。
借来的主机约定归还前跑不完的行不派给它。"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent, _HERE.parent.parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from fixtures import gate, release  # noqa: E402
from helpers import UnitBase  # noqa: E402

POOL = {"pool": "a100", "claim": [{"pool": "a100", "projects": None}]}
T = 1_000_000.0


def row(name, dur, ngpu=1, vram=10.0, hold=False, deps=(), cut=None, excl=None, cpus=1.0, tag=None, durk=None):
    """backlog_sched 认的一行（job_spec 的样子，资源都按清单写的提示值）。"""
    return {"name": name, "ngpu": 0 if hold else ngpu, "vram": vram, "src": "提示值", "ram": 0.0, "ram_src": "提示值", "excl": excl,
            "cpus": 0 if hold else cpus, "cpu_src": "提示值", "tag": tag, "hold": hold, "dur": dur, "durk": durk,
            "cut": dur and dur * 1.2 if cut is None else cut, "deps": list(deps), "deps_any": [], "gang": None, "cards": float(ngpu)}


def view(*cards, cpu=None, cap=None, jobs=(), cut=None, tags=None, mps=(), mem=None):
    """shared_room（容量快照）：cards 各是 (几分钟后空出, 显存 GiB)：空出之前本机 plan 有一行占满这张卡（None 为不知道何时跑完，0 为空着）；
    cpu 是 labmon 全停时能给的核（cpu_room）、cap 记账上限；jobs 为本机 plan 的另几行 [(几分钟后跑完或 None, 独占, tag)]（不占卡、不记核，开始于现在）；
    mem 为 [room, margin, limit]。"""
    m = lambda x: None if x is None else T + x * 60
    rows = [[T - 60, m(f), "n%d" % i, [i], [g * 1024], 0.0, 0.0, 1, None, None, 0, 0] for i, (f, g) in enumerate(cards) if f != 0]
    rows += [[T - 60, m(t), "o%d" % n, [], [], 0.0, 0.0, 0, e, g, 0, 0] for n, (t, e, g) in enumerate(jobs)]
    return {"cards": [[i, g * 1024, g * 1024, "m" if i in mps else ""] for i, (_, g) in enumerate(cards)], "ng": len(cards),
            "cap": cap, "cpu": cpu, "mem": mem, "tags": tags or {}, "os": None, "jobs": rows,
            **({"cut": [m(cut[0]), cut[1]]} if cut else {})}


class BacklogSchedTest(UnitBase):
    """backlog_sched 本身：窗口（全池 par）、各台的容量快照经准入核心 place 判、截止、依赖、几条清单共用一台、排不上的原因。"""

    def sched(self, lists, views, **kw):
        out, stuck = self.m.backlog_sched(T, [dict({"project": "pa", "par": 1, "since": T, "run": [], "hosts": sorted(views)}, **L) for L in lists], views, **kw)
        return {e["name"]: (round((e["t0"] - T) / 60), e["t1"] and round((e["t1"] - T) / 60)) for e in out}, stuck

    def test_earliest_free_host_takes_next_row(self):
        # 两台：a 的卡此刻空着，b 的 30 分钟后空出；一张 40G 的卡放一行 30G 的，par=3。最早空出的领下一行，到这一行跑完再空出来（列表调度）
        got, stuck = self.sched([{"key": "q", "par": 3, "jobs": [row("j%d" % i, 60, vram=30.0) for i in range(1, 6)]}],
                                {"a": view((0, 40)), "b": view((30, 40))})
        self.assertEqual(got, {"j1": (0, 60), "j2": (30, 90), "j3": (60, 120), "j4": (90, 150), "j5": (120, 180)})
        self.assertEqual(stuck, {})

    def test_own_row_waiting_skipped_only_for_its_backlog(self):
        # 本机 plan 的 n0 占着唯一一张卡 60 分钟、标着在等积压的 x2：放 x2 时不算它，放 x3 时照常算（第四次复盘）。
        # 同一类行放不下的缓存要按“不算哪几行”分开：x3 放不下不能连带 x2 也不问（同 spec_key）
        v = view((60, 40))
        v["jobs"][0].append([["pa", "x2"]])
        got, _ = self.sched([{"key": "q", "par": 2, "jobs": [row("x3", 60, vram=30.0), row("x2", 60, vram=30.0)]}], {"a": v})
        self.assertEqual(got, {"x2": (0, 60), "x3": (60, 120)})

    def test_pool_par_counts_rows_claimed_elsewhere(self):
        # 全池 par=2：别处认领着的两行（一行 40 分钟后跑完、一行不知道何时跑完）占着窗口，卡再多也只能等那一行跑完
        got, stuck = self.sched([{"key": "q", "par": 2, "jobs": [row("j3", 60), row("j4", 60)], "run": [("pa", "j1", T + 2400), ("pa", "j2", None)]}],
                                {"a": view((0, 40), (0, 40)), "b": view((0, 40), (0, 40))})
        self.assertEqual(got, {"j3": (40, 100), "j4": (100, 160)})
        got, stuck = self.sched([{"key": "q", "par": 1, "jobs": [row("j3", 60)], "run": [("pa", "j2", None)]}], {"a": view((0, 40))})
        self.assertEqual(got, {})
        self.assertIn("不知道何时跑完", stuck["q"])

    def test_cut_host_gets_only_rows_that_fit(self):
        # b 是借来的主机，约定 100 分钟后归还：60 分钟的行（截止前的准入按 72 分钟）此刻派得给它，60 分钟后它的卡再空出时就不派了；
        # 2 小时的行一开始就不派给它；a 照常（place 的截止判断，同真放行的 override_hit）
        L = {"key": "q", "par": 3, "jobs": [row("long", 120, vram=30.0), row("j1", 60, vram=30.0), row("j2", 60, vram=30.0), row("j3", 60, vram=30.0)]}
        got, _ = self.sched([L], {"a": view((0, 40)), "b": view((0, 40), cut=(100, True))})
        self.assertEqual(got, {"long": (0, 120), "j1": (0, 60), "j2": (120, 180), "j3": (180, 240)})
        got, _ = self.sched([L], {"a": view((0, 40)), "b": view((0, 40))})               # 没有截止时 b 接着领
        self.assertEqual(got, {"long": (0, 120), "j1": (0, 60), "j2": (60, 120), "j3": (120, 180)})
        L["jobs"] = [row("u", None), row("j1", 60)]                                       # 截止前没估时的不放（续租）
        got, _ = self.sched([L], {"b": view((0, 40), cut=(100, False))})
        self.assertEqual(got, {"j1": (0, 60)})

    def test_deps_and_holds(self):
        # j2 after=j1（同一条清单）：j1 排上后 j2 等它跑完；占位任务 h 不占资源，依赖满足就放行；等的跑失败了的排不上
        got, stuck = self.sched([{"key": "q", "par": 3, "jobs": [row("j1", 60, vram=30.0), row("j2", 30, vram=30.0, deps=["j1"]),
                                                                  row("h", None, hold=True, deps=["j2"]), row("j3", 30, vram=30.0)]}],
                                {"a": view((0, 40), (0, 40))})
        self.assertEqual(got, {"j1": (0, 60), "j2": (60, 90), "h": (90, 90), "j3": (60, 90)})   # 等依赖的行占着窗口（同 simulate 与认领）
        od = {}
        got, stuck = self.sched([{"key": "q", "jobs": [row("j2", 30, deps=["x"])]}], {"a": view((0, 40))}, dead={("pa", "x")}, on_dep=od)
        self.assertEqual(got, {})
        self.assertIn("j2 等的 x", stuck["q"])
        self.assertEqual(od, {"q": "j2"})

    def test_lists_share_a_host_round_robin(self):
        # 两条清单都领 a 的两张卡：同一时刻轮流各领一行（不让先等的一条领光），一条占着的卡另一条要等它跑完
        got, _ = self.sched([{"key": "q1", "par": 2, "jobs": [row("x1", 60, vram=30.0), row("x2", 60, vram=30.0)]},
                             {"key": "q2", "project": "pb", "par": 2, "since": T + 1, "jobs": [row("y1", 60, vram=30.0), row("y2", 60, vram=30.0)]}],
                            {"a": view((0, 40), (0, 40))})
        self.assertEqual(got, {"x1": (0, 60), "y1": (0, 60), "x2": (60, 120), "y2": (60, 120)})

    def test_lists_share_card_by_vram(self):
        # Codex 复审 P2：几条清单在同一张卡上的行按 place 的显存记账（card_free 扣、card_need 要）：25G 与 20G 的两行一张 40G 的卡放不下，一前一后；
        # 10G 与 20G 的放得下，一起跑
        got, _ = self.sched([{"key": "q1", "jobs": [row("a1", 60, vram=25.0)]}, {"key": "q2", "since": T + 1, "jobs": [row("b1", 60, vram=20.0)]}],
                            {"a": view((0, 40))})
        self.assertEqual(got, {"a1": (0, 60), "b1": (60, 120)})
        got, _ = self.sched([{"key": "q1", "jobs": [row("a1", 60, vram=10.0)]}, {"key": "q2", "since": T + 1, "jobs": [row("b1", 60, vram=20.0)]}],
                            {"a": view((0, 40))})
        self.assertEqual(got, {"a1": (0, 60), "b1": (0, 60)})

    def test_excl_host_row_holds_whole_host(self):
        # Codex 复审 P2：整机独占的行等这台的 labmon 任务都跑完才开跑（xhost_wait；本机 plan 的行逐行在快照里），
        # 跑着时这台不接别的（xhost_run），别的行去别的台
        got, _ = self.sched([{"key": "q1", "jobs": [row("x", 60, excl="host")]}, {"key": "q2", "since": T + 1, "par": 2, "jobs": [row("y1", 30), row("y2", 30)]}],
                            {"a": view((0, 40), (0, 40), jobs=[(20, None, None)])})
        self.assertEqual(got, {"y1": (0, 30), "y2": (0, 30), "x": (30, 90)})
        got, _ = self.sched([{"key": "q1", "jobs": [row("x", 60, excl="host")]}, {"key": "q2", "since": T + 1, "jobs": [row("y1", 30)]}],
                            {"a": view((0, 40), (0, 40)), "b": view((10, 40))})
        self.assertEqual(got, {"x": (0, 60), "y1": (10, 40)})                         # a 被整机独占着：y1 等 b 空出

    def test_duration_by_rows_on_card(self):
        # Codex 复审 P2：时长按开跑时同卡上的 labmon 任务数（含自己）取（dur_on，同 simulate 的 launch，#67）
        dk = lambda k: {"min": 30 * k}
        got, _ = self.sched([{"key": "q", "par": 2, "jobs": [row("s1", 30, durk=dk), row("s2", 30, durk=dk)]}], {"a": view((0, 40))})
        self.assertEqual(got, {"s1": (0, 30), "s2": (0, 60)})

    def test_mps_card_and_tag_limit(self):
        # MPS 卡上有任务时不再放（place 的 mps_busy）；tag 上限把这台本机 plan 里还没跑完的同 tag 行一起算（快照的 jobs）
        got, _ = self.sched([{"key": "q", "par": 2, "jobs": [row("m1", 30), row("m2", 30)]}], {"a": view((0, 40), mps=(0,))})
        self.assertEqual(got, {"m1": (0, 30), "m2": (30, 60)})
        got, _ = self.sched([{"key": "q", "par": 2, "jobs": [row("t1", 30, tag="io"), row("t2", 30, tag="io")]}],
                            {"a": view((0, 40), jobs=[(20, None, "io")], tags={"io": 1})})
        self.assertEqual(got, {"t1": (20, 50), "t2": (50, 80)})

    def test_multi_gpu_row_and_unknown_duration(self):
        # 要 2 张卡的行要同一台上两张不同的卡（place 选卡）：a 只有一张、b 第二张 10 分钟后空出；时长不明的行排上后一直占着它的卡与窗口，后面的写原因
        got, stuck = self.sched([{"key": "q", "par": 2, "jobs": [row("g2", 60, ngpu=2), row("j1", 30)]}], {"a": view((0, 80)), "b": view((0, 80), (10, 80))})
        self.assertEqual(got, {"g2": (10, 70), "j1": (0, 30)})
        got, stuck = self.sched([{"key": "q", "jobs": [row("u", None), row("j1", 30)]}], {"a": view((0, 40), (0, 40))})
        self.assertEqual(got, {"u": (0, None)})
        self.assertIn("前面的 u 不知道要跑多久", stuck["q"])

    def test_excl_gpu_row_takes_whole_card(self):
        # GPU 独占的行占着整张卡：别的清单放得下两行的那张卡上，它跑着时也不给别人
        got, _ = self.sched([{"key": "q1", "jobs": [row("x", 60, excl="gpu")]}, {"key": "q2", "project": "pb", "since": T + 1, "jobs": [row("y", 30)]}],
                            {"a": view((0, 40))})
        self.assertEqual(got, {"x": (0, 60), "y": (60, 90)})

    def test_cpu_rows_follow_cpu_accounting(self):
        # 纯 CPU 的行按 CPU 记账（place 的 cpu_free_for 扣本机 plan 的行与积压排上的）：8 核、本机一行记 4 核跑到 60 分钟，每行 4 核
        v = view(cpu=8.0, cap=8.0)
        v["jobs"].append([T - 60, T + 3600, "n", [], [], 0.0, 4.0, 0, None, None, 0, 0])
        got, _ = self.sched([{"key": "q", "par": 3, "jobs": [row("c%d" % i, 90, ngpu=0, cpus=4.0) for i in range(1, 4)]}], {"a": v})
        self.assertEqual(got, {"c1": (0, 90), "c2": (60, 150), "c3": (90, 180)})

    def test_backfill_before_local_row_starts(self):
        # 本机 plan 里还没开跑的行同样占着：积压的一行跑的那段与它重叠就看它（同 Slurm 回填，插空的不挡已排的行开跑）。
        # 本机一行 60 分钟后开跑、要整张 40G 卡跑 60 分钟：30 分钟的积压此刻放得下（30 分钟前跑完），90 分钟的要等它跑完（120）
        v = view((0, 40))
        v["jobs"].append([T + 3600, T + 7200, "n", [0], [40960], 0.0, 0.0, 1, None, None, 0, 0])
        got, _ = self.sched([{"key": "q", "jobs": [row("short", 30, vram=30.0)]}], {"a": v})
        self.assertEqual(got, {"short": (0, 30)})
        got, _ = self.sched([{"key": "q", "jobs": [row("long", 90, vram=30.0)]}], {"a": v})
        self.assertEqual(got, {"long": (120, 210)})
        dk = lambda k: {"min": 50 * k}       # 本机一行 40 分钟后在同卡开跑（10G）：估计 50 分钟的与它重叠，同卡两条时 100 分钟，按变长后的结束再看一次
        v = view((0, 40))
        v["jobs"].append([T + 2400, T + 7200, "n", [0], [10240], 0.0, 0.0, 1, None, None, 0, 0])
        got, _ = self.sched([{"key": "q", "jobs": [row("k", 50, vram=10.0, durk=dk)]}], {"a": v})
        self.assertEqual(got, {"k": (0, 100)})

    def test_gang_rows_not_scheduled(self):
        # Codex 审查 P2：成组的行（交给算力池的清单本来不收 gang=）不当普通行排出时刻，占着窗口、写原因、记 on_dep
        od = {}
        got, stuck = self.sched([{"key": "q", "jobs": [dict(row("g1", 60), gang="G"), row("j2", 60)]}], {"a": view((0, 40))}, on_dep=od)
        self.assertEqual(got, {})
        self.assertIn("成组 G", stuck["q"])
        self.assertEqual(od, {"q": "g1"})

    def test_nofit_cache_key_follows_job_spec(self):
        # 交接用例 4（Codex 复审 P2）：放不下的缓存键随 job_spec 的字段自动生成，不手列。两行只差 cpu_src：写了 cpus=8 的（提示值，超过配额 4 核）
        # 永远放不下；按历史估的 8 核 place 封顶到全停时能给的 4 核，r1 跑完就放得下。改前缓存键没有 cpu_src，第三行命中第二行的失败，一直排不上
        got, stuck = self.sched([{"key": "q", "par": 3, "jobs": [row("r1", 60), row("r2", 60, cpus=8.0), dict(row("r3", 60, cpus=8.0), cpu_src="历史")]}],
                                {"a": view((0, 40), (0, 40), cpu=4.0, cap=4.0)})
        self.assertEqual(got, {"r1": (0, 60), "r3": (60, 120)})
        self.assertIn("还没轮到", stuck["q"])
        k = self.m.spec_key
        self.assertNotEqual(k(row("r2", 60, cpus=8.0)), k(dict(row("r3", 60, cpus=8.0), cpu_src="历史")))
        self.assertEqual(k(row("x", 60, deps=["a"], durk=len)), k(row("y", 60)))        # 身份、依赖与开跑后的时长函数不进键

    def test_pool_cands(self):
        # 积压推演机按池选（#671 PR2）：候选是读这个池全部项目的（池内成员），取它在本池各条清单（不算收尾的）里最早的 next、有没有一条报 fc；
        # 借来只领个别项目的不当候选（它读不到别的项目的清单，推不了整个池）；成员都不在时退回领着这个池的任一台
        caps = ["shq1", "shq2"]
        sl = lambda *xs: [dict(zip(("pool", "next", "fc", "drain"), x)) for x in xs]
        sts = {"m1": {"shared_pools": ["p"], "shared_scope": {"p": None}, "caps": caps, "shared_lists": sl(("p", T + 60, False, False), ("p", T + 30, False, False), ("q", T, True, False))},
               "m2": {"shared_pools": ["p"], "shared_scope": {"p": None}, "caps": caps, "shared_lists": sl(("p", None, True, False), ("p", T, False, True))},
               "b": {"shared_pools": ["p"], "shared_scope": {"p": ["pa"]}, "caps": caps, "shared_lists": sl(("p", T, False, False))},
               "old": {"shared_pools": ["p"], "shared_scope": {"p": None}, "caps": [], "shared_lists": sl(("p", T, False, False))}}
        self.assertEqual(self.m.pool_cands(sts, "p"), {"m1": (T + 30, False), "m2": (None, True)})
        self.assertEqual(self.m.pool_cands({h: sts[h] for h in ("b", "old")}, "p"), {"b": (T, False)})
        self.assertTrue(self.m.consumes(sts["b"], "p", "pa") and not self.m.consumes(sts["b"], "p", whole=True))

    def test_domain_backlog_host_per_project(self):
        # 域（#671 B4）的积压推演机按 (域, 项目) 各选一台（backlog_group）：候选是领域里这个项目的各台，只看这个项目那几条的 next 与 fc；
        # 池仍按池选一台（键就是池 id）
        caps = ["shq1", "shq2", "dom1"]
        sl = lambda *xs: [dict(zip(("pool", "project", "next", "fc"), x)) for x in xs]
        sts = {"a": {"shared_pools": ["domain"], "shared_scope": {"domain": ["pa", "pb"]}, "caps": caps,
                     "shared_lists": sl(("domain", "pa", T + 60, False), ("domain", "pb", T, True))},
               "b": {"shared_pools": ["domain"], "shared_scope": {"domain": ["pa"]}, "caps": caps, "shared_lists": sl(("domain", "pa", T + 30, False))}}
        self.assertEqual(self.m.pool_cands(sts, "domain", "pa"), {"a": (T + 60, False), "b": (T + 30, False)})
        self.assertEqual(self.m.pool_cands(sts, "domain", "pb"), {"a": (T, True)})
        self.assertEqual((self.m.backlog_group("domain", "pa"), self.m.backlog_group("a100", "pa")), ("domain/pa", "a100"))

    def test_no_views(self):
        got, stuck = self.sched([{"key": "q", "jobs": [row("j1", 30)]}], {})
        self.assertEqual(got, {})
        self.assertIn("都没报能接多少", stuck["q"])
        got, stuck = self.sched([{"key": "q", "jobs": [row("j1", 30, vram=60.0)]}], {"a": view((0, 40))})   # 放不下：原因带上 place 的最后一次
        self.assertIn("还没轮到（最后一次：", stuck["q"])

    def test_shared_room(self):
        # 容量快照：卡按 sim_snapshot 的上限与空闲原样报，不放的卡带标记（停不了的保活 ok、外部占卡暂停放行 u、外部活跃占卡 x、MPS m）；本机 plan 的记账行逐行报（不合并），
        # 已跑完的与不占资源的占位任务不报；CPU、内存、tag、截止原样
        cards = [{"i": i, "uuid": "G%d" % i, "total": 81920.0, "free": 81920.0 - i, "ka": i == 2, "backend": "mps" if i == 3 else None} for i in range(5)]
        S = {"cards": cards, "owner": {"G2"}, "unacct": {"G4"}, "unacct_info": {"G4": {"busy": True}, "G1": {"busy": True}}, "cpu_cap": 16.0, "cpu_room": 15.5, "ngpus": 5, "tags": {"io": 2},
             "room": 100.0, "margin": 8.0, "limit": 120.0, "os": "linux"}
        done = [{"name": "a", "gpus": ["G0"], "vram": {"G0": 10240.0}, "t0": T, "t1": T + 600, "ram": 4.0, "cpu": 2.0, "ngpu": 1, "excl": None, "tag": "io", "hold": False, "use": {}},
                {"name": "b", "project": "pa", "gpus": [], "vram": {}, "t0": T + 600, "t1": None, "ram": 1.0, "cpu": 1.0, "ngpu": 0, "excl": "host", "tag": None, "hold": False, "use": {"cores": 0.0}},
                {"name": "c", "gpus": [], "vram": {}, "t0": T - 600, "t1": T, "ram": 1.0, "cpu": 1.0, "ngpu": 0, "excl": None, "tag": None, "hold": False, "use": {}},
                {"name": "h_hold", "gpus": [], "vram": {}, "t0": T, "t1": None, "ram": 0.0, "cpu": 0.0, "ngpu": 0, "excl": None, "tag": None, "hold": True, "use": {}}]
        v = self.m.shared_room(S, done, T, cut=(T + 7200, False), wait={("pa", "b"): [["pa", "x"]]})   # b 在等积压的 x
        self.assertEqual(v["cards"], [[0, 81920, 81920, ""], [1, 81920, 81919, "x"], [2, 81920, 81918, "ok"], [3, 81920, 81917, "m"], [4, 81920, 81916, "ux"]])
        self.assertEqual(v["jobs"], [[T, T + 600, "a", [0], [10240], 4.0, 2.0, 1, None, "io", 0, 0, []], [T + 600, None, "b", [], [], 1.0, 1.0, 0, "host", None, 0, 1, [["pa", "x"]]]])
        self.assertEqual((v["ng"], v["cap"], v["cpu"], v["mem"], v["tags"], v["cut"]), (5, 16.0, 15.5, [100.0, 8.0, 120.0], {"io": 2}, [T + 7200, False]))
        self.assertIsNone(self.m.shared_room(dict(S, room=None), [], T)["mem"])      # 读不到内存上限：不判内存（同 place）
        # 拼回的快照与原快照对 place 是同一份：同一行在两边判定一致（GPU 保底核、显存、整机独占、tag 都按行记账）
        H = self.m._RoomHost(v)
        self.assertEqual(sorted(y["name"] for y in H.at(T + 300)["jobs"]), ["a", "b"])
        self.assertEqual([y["name"] for y in H.at(T + 300, T + 500)["jobs"]], ["a"])       # 在它之前跑完的不看 b（b 600 起跑）
        self.assertEqual([y["name"] for y in H.at(T + 300, None, {"project": "pa", "name": "x"})["jobs"]], ["a"])   # 放 b 等的积压 x 时不算 b
        self.assertEqual(sorted(y["name"] for y in H.at(T + 300, None, {"project": "pa", "name": "y"})["jobs"]), ["a", "b"])   # 对别的积压 b 照常占着
        self.assertEqual((H.at(T)["owner"], H.S["unacct"], set(H.S["unacct_info"])), ({"c2"}, {"c4"}, {"c1", "c4"}))   # 允许共用卡时外部占卡只在 unacct_info
        self.assertEqual(self.m.room_key(v), self.m.room_key(json.loads(json.dumps(v))))   # 经状态文件来回一趟不变

    def test_backlog_next(self):
        # 这台最早何时能接这条清单的下一行（状态 next）：同样经 place 判，跳过占位任务、不算依赖；放不下为 None
        q = {"key": "q", "project": "pa", "jobs": [row("h", None, hold=True), row("j1", 60, vram=30.0, deps=["x"])]}
        self.assertEqual(self.m.backlog_next(T, q, view((30, 40))), T + 1800)
        self.assertIsNone(self.m.backlog_next(T, q, view((30, 20))))
        self.assertIsNone(self.m.backlog_next(T, q, view((0, 40), cut=(60, True))))     # 截止前跑不完
        # 交接用例 2：第一行放不下不代表这台接不了这条清单，next 取各类行里最早放得下的（改前只排第一行，为 None）
        q = {"key": "q", "project": "pa", "jobs": [row("g2", 60, ngpu=2), row("long", 120), row("j1", 30)]}
        self.assertEqual(self.m.backlog_next(T, q, view((20, 40))), T + 1200)
        self.assertEqual(self.m.backlog_next(T, q, view((0, 40), cut=(100, True))), T)  # 120 分钟的行截止前跑不完，30 分钟的放得下


class EventSchedTest(UnitBase):
    """pure.event_sched：最早空出的领下一行的离散事件推进（积压推演与临时实例的并行槽位共用）。"""

    def test_slots(self):
        # 两个槽位、一个 20 分钟后空出：四行各 30 分钟，按顺序放进最早空出的槽位
        slots, out = [T, T + 1200], {}
        L = {"left": [30, 30, 30, 30]}

        def step(L, t, push):
            k = min(range(2), key=slots.__getitem__)
            if slots[k] > t:
                return False
            out[len(out)] = (round((t - T) / 60), round((t + L["left"][0] * 60 - T) / 60))
            slots[k] = t + L["left"].pop(0) * 60
            push(slots[k])
            return True
        self.m.event_sched(T, [L], step, slots)
        self.assertEqual(out, {0: (0, 30), 1: (20, 50), 2: (30, 60), 3: (50, 80)})

    def test_end_and_empty(self):
        n = []
        hit = self.m.event_sched(T, [{"left": [1]}], lambda L, t, push: n.append(t) or False, [T + 60, T + 7200], end=T + 3600)
        self.assertTrue(hit)
        self.assertEqual(n, [T, T + 60])                                                # 超过 end 的事件不再推
        hit2 = self.m.event_sched(T, [{"left": []}], lambda *a: self.fail("没有要排的不调 step"), [T + 60])
        self.assertFalse(hit2)

    def test_event_clock_bounds_and_dedup(self):
        # 同一时刻重复事件只停一次，过期/None 事件自动忽略；返回值精确区分 horizon 截断与正常结束
        seen = []

        def tick(t, push):
            seen.append(t)
            if t == T:
                push(None)
                push(T)
                push(T - 10)
                push(T + 120)
                push(T + 120)
                push(T + 500)
            return True

        hit = self.m.event_clock(T, tick, [None, T - 5, T, T + 60, T + 60], end=T + 300)
        self.assertTrue(hit)
        self.assertEqual(seen, [T, T + 60, T + 120])

        # tick 返回 False 时提前终止，不再消费后续事件
        early = []
        hit2 = self.m.event_clock(T, lambda t, push: early.append(t) or False, [T + 60, T + 120], end=T + 300)
        self.assertFalse(hit2)
        self.assertEqual(early, [T])

    def test_simulate_overdue_zero_dur_and_horizon(self):
        # simulate 复用 event_clock 后：开始时已超时的在跑任务（t1 <= now）、0 时长任务在同一时刻释放并接着排，超 horizon 正确归因
        w = self.w
        w.info = {"gpus": [{"i": 0, "uuid": "GPU-a", "name": "A100", "total": 40960.0, "free": 40960.0}],
                  "mem": {"limit": 128.0, "anon": 0.0}, "cpu_quota": 8.0}
        w.cpu_n = 2
        S = w.snapshot({})
        S["jobs"] = [{"key": "run0", "lane": "run0", "name": "old", "project": "pa", "t0": T - 600, "t1": T - 30,
                      "gpus": ["GPU-a"], "vram": {"GPU-a": 35000.0}, "ram": 4.0, "cpu": 2.0, "ngpu": 1,
                      "excl": None, "tag": None, "hold": False, "cards": 1.0}]
        q = {"key": "q1", "kind": "queue", "project": "pa", "allowed": None, "since": T - 60,
             "jobs": [row("z0", 0, vram=20.0), row("j1", 30, vram=20.0)]}
        out, stuck = self.m.simulate(T, S, [q], set(), horizon=3600)
        self.assertEqual(stuck, {})
        self.assertEqual([(e["name"], e["t0"], e["t1"]) for e in out], [("z0", T, T), ("j1", T, T + 1800)])
        self.assertEqual(out[0]["after"], [["pa", "old"]])

        # 在跑任务超过 horizon 才结束：返回“推演到 X 天后还没轮到”而非“一直排不上”
        S2 = dict(S, jobs=[dict(S["jobs"][0], t1=T + 90000)])
        q2 = {"key": "q2", "kind": "queue", "project": "pa", "allowed": None, "since": T,
              "jobs": [row("wait1", 30, vram=20.0)]}
        out2, stuck2 = self.m.simulate(T, S2, [q2], set(), horizon=86400)
        self.assertEqual(out2, [])
        self.assertIn("推演到 1 天后还没轮到", stuck2["q2"])


class BacklogForecastTest(UnitBase):
    """真实上游：两台池成员（各一张 40G 卡）真 tick 写的状态里的 slots，积压推演机按它们推积压；再按推演的时刻推进时钟、放行任务，
    逐轮真实认领的开跑时刻与推演一致（误差在一行估时内）。改前积压推演机把积压放在自己一张卡上推，整批晚一倍。"""

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, LABMON_GPUS="GPU-aaa:40960:40960", LABMON_GPU_APPS="")   # 各台一张 40G 的卡
        env.start()
        self.addCleanup(env.stop)
        self.o = self.hosts.worker("o")
        for w in (self.w, self.o):
            Path(w.p.sched).write_text(json.dumps(POOL))

    def shared(self, lines, par, name="s"):
        q, = self.hosts.queues({name: ["# labmon: par=%d" % par] + lines}, "pa")
        d = self.hosts.home / "hosts" / "pool:a100" / "shared"
        d.mkdir(parents=True, exist_ok=True)
        (d / (self.m.qslug(q["root"], "jobs/q.txt") + ".json")).write_text(json.dumps({"root": q["root"], "jobs": "jobs/q.txt", "project": "pa"}))
        os.makedirs(q["state"], exist_ok=True)
        return q

    def tick(self, w):
        w.peer_t, w.plan_key = 0, None
        w.tick(w.registry(), True)
        return json.loads(Path(w.p.status).read_text())

    def rounds(self, n=2):
        for _ in range(n):
            st = {w.host: self.tick(w) for w in (self.w, self.o)}
        return st

    def backlog(self, st):
        """积压推演机 plan 里这条共享清单还没开跑的行 {任务: 开跑距现在几分钟}。"""
        fc, = [h for h, x in st.items() if x["shared_lists"][0]["fc"]]
        now = self.hosts.now()
        return {j["name"]: round((j["t0"] - now) / 60) for ln in st[fc]["plan"]["lanes"] for j in ln["jobs"] if not j.get("run")}

    def wait_exit(self, w, name):
        j = next(j for j in w.running.values() if j["name"] == name)
        for _ in range(400):
            if not w.alive_job(j):
                return
            time.sleep(0.05)
        self.fail("%s 没退出" % name)

    def test_backlog_spreads_over_consumers_and_matches_real_claims(self):
        # 每行 30G、一张 40G 的卡一次只放得下一行：两台各领一行在跑，积压的 j3、j4 在两台上 60 分钟后一起开跑，j5、j6 120 分钟后
        # （改前积压推演机只按自己一张卡推：j3 60、j4 120、j5 180…，池的预计完工晚一倍，借来的主机与池之间因此来回挪）
        self.shared(["j%d|%s   # vram=30 est_min=60" % (i, gate(self.d, "g%d" % i)) for i in range(1, 7)], par=4)
        st = self.rounds(3)
        run = sorted((w.host, j["name"]) for w in (self.w, self.o) for j in w.running.values())
        self.assertEqual(len(run), 2, run)                                           # 显存只放得下一行：两台各一行（全池 par=4 没满）
        fc = self.backlog(st)
        left = sorted(fc)
        self.assertEqual(len(left), 4)
        self.assertEqual(sorted(fc.values()), [60, 60, 120, 120], fc)
        now = self.hosts.now()
        self.assertEqual({h: [round((r[1] - now) / 60) for r in x["shared_room"]["jobs"]] for h, x in st.items()}, {"t": [60], "o": [60]})   # 各台手上那行 60 分钟后跑完
        self.assertEqual({h: round((x["shared_lists"][0]["next"] - now) / 60) for h, x in st.items()}, {"t": 60, "o": 60})
        # 按推演推进时钟、放行跑完的，逐轮看真实认领：每一行真实开跑与推演的差不到一行估时
        base, real, seen = self.hosts.now(), {}, {n for _, n in run}
        for _ in range(2):
            self.hosts.advance(60 * 60)
            for w in (self.w, self.o):
                for j in list(w.running.values()):
                    release(self.d, "g" + j["name"][1:])
                    self.wait_exit(w, j["name"])
            self.rounds(1)
            for w in (self.w, self.o):
                for j in w.running.values():
                    if j["name"] not in seen:
                        seen.add(j["name"])
                        real[j["name"]] = round((self.hosts.now() - base) / 60)
        self.assertEqual(sorted(real), left)
        for n in left:
            self.assertLessEqual(abs(real[n] - fc[n]), 60, (n, real, fc))

    def test_borrowed_cut_and_status_view(self):
        # 借来的主机 b（只领 pa，约定 100 分钟后归还）：容量快照报 cut；积压推演机经 place 的截止判断，不把约定前跑不完的行派给它
        self.b = self.hosts.worker("b")
        Path(self.b.p.sched).write_text(json.dumps({"claim": [{"pool": "a100", "projects": ["pa"]}]}))
        at = self.hosts.now() + 100 * 60
        Path(self.b.p.overrides).write_text(json.dumps([{"kind": "guest", "target": "pa"}, {"kind": "deadline", "at": at, "target": "borrow"}]))
        self.shared(["j%d|%s   # vram=30 est_min=60" % (i, gate(self.d, "g%d" % i)) for i in range(1, 7)], par=6)
        for _ in range(3):
            st = {w.host: self.tick(w) for w in (self.w, self.o, self.b)}
        vb = st["b"]["shared_room"]
        self.assertEqual(vb["cut"], [at, True])
        self.assertEqual([round((r[1] - self.hosts.now()) / 60) for r in vb["jobs"]], [60])   # 手上那一行 60 分钟后跑完
        self.assertIsNone(st["b"]["shared_lists"][0]["next"])   # 那时再接一行约定前跑不完（60 × 余量 1.5 = 90 分钟，place 的截止判断）：不报能接
        fc = self.backlog(st)
        # 三台各跑一行；b 60 分钟后的空位再接一行约定前跑不完（截止前的准入按 60 × 余量 1.5 = 90 分钟），积压只派给池内两台
        self.assertEqual(sorted(fc.values()), [60, 60, 120], fc)

    def test_own_row_after_backlog_does_not_hold_its_slot(self):
        # Codex 审查 P2：本机普通清单的 b1 after= 共享积压的 a2，两者都要同一张卡。b1 等 a2 跑完才排，算 a2 的空位时不能把 b1 算进去，
        # 不然 a2 要等 b1、b1 又等 a2，几遍推演越推越晚（改前 6 遍后 b1 在 540 分钟、a2 在 600 分钟）
        Path(self.o.p.sched).write_text(json.dumps({}))                               # 只有 t 一台领这条共享清单
        self.shared(["a1|%s   # vram=30 est_min=60" % gate(self.d, "ga1"), "a2|true   # vram=30 est_min=60"], par=1)
        self.hosts.queues({"b": ["b1|true   # vram=30 est_min=60 after=a2"]}, "pa")
        self.hosts.register("t", "b", "pa")
        for _ in range(3):
            st = self.tick(self.w)
        self.assertEqual([j["name"] for j in self.w.running.values()], ["a1"])
        pl = {j["name"]: round((j["t0"] - self.hosts.now()) / 60) for ln in st["plan"]["lanes"] for j in ln["jobs"] if not j.get("run")}
        self.assertEqual(pl, {"a2": 60, "b1": 120}, st["plan"])
        self.assertEqual({r[2]: r[12] for r in st["shared_room"]["jobs"]}, {"a1": [], "b1": [["pa", "a2"]]})   # b1 留在快照里，标着它等 a2

    def test_own_row_after_backlog_still_holds_for_other_backlog(self):
        # Codex 复审 P2（第四次复盘）：单卡 40G，共享串行清单 a1、a2、a3（各 30G、60 分钟），本机 b1 after=a2。
        # b1 只对它等的 a2 不算占用；对 a3 照常占着，a3 不能与 b1 同在 120–180 把一张卡算成 60G（改前 b1 整行移出快照，a3 也排在 120）
        self.solo()
        self.shared(["a1|%s   # vram=30 est_min=60" % gate(self.d, "ga1"), "a2|true   # vram=30 est_min=60", "a3|true   # vram=30 est_min=60"], par=1)
        self.hosts.queues({"b": ["b1|true   # vram=30 est_min=60 after=a2"]}, "pa")
        self.hosts.register("t", "b", "pa")
        for _ in range(3):
            st = self.tick(self.w)
        self.assertEqual([j["name"] for j in self.w.running.values()], ["a1"])
        pl = self.plan(st)
        self.assertEqual(pl, {"a2": (60, 120), "b1": (120, 180), "a3": (180, 240)}, st["plan"])
        for _ in range(3):                                                           # 再推几遍不越推越晚
            st = self.tick(self.w)
        self.assertEqual(self.plan(st), pl)

    def solo(self, gpus=None):
        """只有 t 一台领共享清单（o 不在池里）；gpus 改这台的卡。"""
        Path(self.o.p.sched).write_text(json.dumps({}))
        if gpus:
            env = mock.patch.dict(os.environ, LABMON_GPUS=gpus)
            env.start()
            self.addCleanup(env.stop)

    def plan(self, st):
        """本机 plan 里还没开跑的行 {任务: (开跑, 跑完) 距现在几分钟}。"""
        now = self.hosts.now()
        return {j["name"]: (round((j["t0"] - now) / 60), j.get("t1") and round((j["t1"] - now) / 60))
                for ln in st["plan"]["lanes"] for j in ln["jobs"] if not j.get("run")}

    def test_lists_share_card_by_vram(self):
        # Codex 复审 P2：两条共享清单的行显存不同（25G、20G），一张 40G 的卡放不下两行一起跑（真放行按 card_free 扣），
        # 积压推演也要一前一后（改前各清单按自己的显存算空位，按“第几个”共用：两行都在 60 分钟后一起开跑）
        self.solo()
        self.hosts.queues({"n": ["n1|%s   # vram=30 est_min=60" % gate(self.d, "gn1")]}, "pa")
        self.hosts.register("t", "n", "pa")
        self.shared(["a1|true   # vram=25 est_min=60"], par=1, name="sa")
        self.shared(["b1|true   # vram=20 est_min=60"], par=1, name="sb")
        for _ in range(3):
            st = self.tick(self.w)
        self.assertEqual([j["name"] for j in self.w.running.values()], ["n1"])
        pl = self.plan(st)
        self.assertEqual(sorted(t0 for t0, _ in (pl["a1"], pl["b1"])), [60, 120], pl)

    def test_excl_host_row_holds_whole_host(self):
        # Codex 复审 P2：exclusive=host 的积压行要等整台没有 labmon 任务才开跑，跑着时这台不接别的（真放行的 xhost_wait、xhost_run）。
        # 两张卡：a1（60 分钟）、b1（30 分钟）各占一张在跑；b1 跑完 b2 接上（30–90），整机独占的 a2 要等 b2 跑完（90）。
        # 改前 a2 按 GPU 独占只占一张卡的空位，a1 跑完就在 60 分钟开跑
        self.solo("GPU-aaa:40960:40960,GPU-bbb:40960:40960")
        self.shared(["a1|%s   # vram=30 est_min=60" % gate(self.d, "ga1"), "a2|true   # exclusive=host est_min=60"], par=1, name="sa")
        self.shared(["b1|%s   # vram=30 est_min=30" % gate(self.d, "gb1"), "b2|true   # vram=10 est_min=60"], par=1, name="sb")
        for _ in range(3):
            st = self.tick(self.w)
        self.assertEqual(sorted(j["name"] for j in self.w.running.values()), ["a1", "b1"])
        pl = self.plan(st)
        self.assertEqual(pl["b2"][0], 30, pl)
        self.assertEqual(pl["a2"][0], 90, pl)

    def test_backlog_duration_by_rows_on_card(self):
        # Codex 复审 P2：积压行的时长按开跑时同卡上的 labmon 任务数取（durk，同 simulate 的 launch，#67）。
        # 卡上 n1 跑满 60 分钟；之后 s1、s2 同卡开跑：s1 开跑时卡上 1 条（30 分钟），s2 时 2 条（60 分钟）。改前两行都按此刻的估计 30 分钟
        self.solo()
        self.hosts.queues({"n": ["n1|%s   # vram=30 est_min=60" % gate(self.d, "gn1")]}, "pa")
        self.hosts.register("t", "n", "pa")
        self.shared(["s1|true   # vram=10 est_min=30", "s2|true   # vram=10 est_min=30"], par=2)
        orig = type(self.w).dur_k

        def dur_k(w, r, deps=None):
            f = orig(w, r, deps)
            return (lambda k: dict(f(k), min=30 * k)) if r["name"] in ("s1", "s2") else f
        with mock.patch.object(type(self.w), "dur_k", dur_k):
            for _ in range(3):
                st = self.tick(self.w)
        self.assertEqual([j["name"] for j in self.w.running.values()], ["n1"])
        self.assertEqual(sorted(self.plan(st).values()), [(60, 90), (60, 120)], self.plan(st))

    def test_room_from_sim_accounting_rows(self):
        # 交接用例 1（Codex 复审 P2）：容量快照里本机还没开跑的行从 simulate 的记账行取（带 excl、tag、hold），不从展示结果拼。
        # 本机普通清单：n0 只用 CPU、60 分钟；n1 整机独占（60–120）；n2 带有上限的 tag（120–150）；n3 是占位任务（不占资源，不报）。
        # 共享积压的 s1 after=n0：n1 整机独占跑着时这台不接别的，s1 120 分钟才开跑（改前摘要丢了 excl，s1 在 60 分钟排进另一张卡）
        self.solo("GPU-aaa:40960:40960,GPU-bbb:40960:40960")
        Path(self.w.p.limits).write_text(json.dumps({"tags": {"io": 1}}))
        self.hosts.queues({"n": ["n0|%s   # gpus=0 cpus=1 est_min=60" % gate(self.d, "gn0"), "n1|true   # exclusive=host est_min=60",
                                 "n2|true   # vram=10 tag=io est_min=30", "n3_hold|true   # gpus=0 after=n2"]}, "pa")
        self.hosts.register("t", "n", "pa")
        self.shared(["s1|true   # vram=10 est_min=30 after=n0"], par=1)
        for _ in range(3):
            st = self.tick(self.w)
        self.assertEqual([j["name"] for j in self.w.running.values()], ["n0"])
        now = self.hosts.now()
        m = lambda t: None if t is None else round((t - now) / 60)
        self.assertEqual(sorted([r[2], m(r[0]), m(r[1]), r[8], r[9]] for r in st["shared_room"]["jobs"]),
                         [["n0", 0, 60, None, None], ["n1", 60, 120, "host", None], ["n2", 120, 150, None, "io"]], st["shared_room"])   # 占位任务 n3 不占资源，不报
        self.assertEqual(self.plan(st)["s1"][0], 120, self.plan(st))

    def test_first_row_nofit_does_not_drop_host(self):
        # 交接用例 2（Codex 复审 P2）：这台一张卡，共享清单第一行要 2 张卡（这台放不下）、第二行要 1 张。领不领（take）与何时放得下分开：
        # 第二行照样在这台排出时刻，第一行写放不下的原因（改前 next 只排第一行，为空，整台被排除，第二行也没有时刻）
        self.solo()
        self.hosts.queues({"n": ["n0|%s   # gpus=0 cpus=1 est_min=60" % gate(self.d, "gn0")]}, "pa")
        self.hosts.register("t", "n", "pa")
        self.shared(["g2|true   # gpus=2 vram=10 est_min=60 after=n0", "j1|true   # vram=10 est_min=30 after=n0"], par=2)
        for _ in range(3):
            st = self.tick(self.w)
        sl, = st["shared_lists"]
        self.assertTrue(sl.get("take") and sl["fc"], sl)
        self.assertEqual(sl["next"], round(self.hosts.now()))
        self.assertEqual(self.plan(st), {"j1": (60, 90)}, st["plan"])
        why, = [ln["stuck"] for ln in st["plan"]["lanes"] if ln.get("shared")]
        self.assertIn("还没轮到（最后一次：", why)

    def test_paused_hold_row_has_no_time(self):
        # Codex 复审 db5d12e P2（真实 Worker.tick 复现）：唯一的消费者把项目暂停了，清单第一行是占位任务：实际不会开跑，plan 不该写它的预计时刻
        self.solo()
        Path(self.w.p.overrides).write_text(json.dumps([{"kind": "pause", "target": "pa"}]))
        self.shared(["a_hold|true   # gpus=0 est_min=10", "j1|true   # vram=10 est_min=30"], par=1)
        for _ in range(3):
            st = self.tick(self.w)
        self.assertEqual(self.w.running, {})
        self.assertEqual(self.plan(st), {}, st["plan"])

    def test_backlog_shares_card_with_local_row(self):
        # 本机普通清单的 n1（10G，60 分钟）在跑；共享积压的 s1（10G）after= 只用 CPU 的 n0（30 分钟）。n0 跑完时 n1 还占着卡，
        # 但同一张 40G 卡放得下两行（place 的 card_free 按行记账，真放行同样放）：s1 在 30 分钟开跑。
        # db5d12e 的摘要只报卡上本机的行全跑完的时刻，s1 排在 60 分钟后
        self.solo()
        self.hosts.queues({"n": ["n1|%s   # vram=10 est_min=60" % gate(self.d, "gn1")],
                           "m": ["n0|%s   # gpus=0 cpus=1 est_min=30" % gate(self.d, "gn0")]}, "pa")
        self.hosts.register("t", "n", "pa")
        self.hosts.register("t", "m", "pa")
        self.shared(["s1|true   # vram=10 est_min=30 after=n0"], par=1)
        for _ in range(3):
            st = self.tick(self.w)
        self.assertEqual(sorted(j["name"] for j in self.w.running.values()), ["n0", "n1"])
        self.assertEqual(self.plan(st), {"s1": (30, 60)}, st["plan"])


class PoolForecastTest(UnitBase):
    """交接用例 3（Codex 复审 P2）：积压推演机按池选一台，池内各条共享清单在同一次推演里一起记账。
    a 一张 40G 卡、b 一张 80G 卡；清单 ss（par=2，两行各 30G）与 sb（一行 60G），都 after= a 上只用 CPU 的 n0（60 分钟）。
    改前按清单各选推演机：ss 选 a（两台同时能接，按 id）、sb 选 b（a 放不下 60G），a 把 ss2 排到 b、b 又把 sb1 排到自己的卡，b 上同时要 90G。"""

    GPUS = {"a": "GPU-aaa:40960:40960", "b": "GPU-bbb:81920:81920"}

    def setUp(self):
        super().setUp()
        self.ws = [self.hosts.worker(h) for h in ("a", "b")]
        for w in self.ws:
            Path(w.p.sched).write_text(json.dumps(POOL))
        env = mock.patch.dict(os.environ, LABMON_GPU_APPS="")
        env.start()
        self.addCleanup(env.stop)

    def shared(self, name, lines, par):
        q, = self.hosts.queues({name: ["# labmon: par=%d" % par] + lines}, "pa")
        d = self.hosts.home / "hosts" / "pool:a100" / "shared"
        d.mkdir(parents=True, exist_ok=True)
        (d / (self.m.qslug(q["root"], "jobs/q.txt") + ".json")).write_text(json.dumps({"root": q["root"], "jobs": "jobs/q.txt", "project": "pa"}))
        os.makedirs(q["state"], exist_ok=True)

    def tick(self, w):
        with mock.patch.dict(os.environ, LABMON_GPUS=self.GPUS[w.host]):
            w.peer_t, w.plan_key = 0, None
            w.tick(w.registry(), True)
        return json.loads(Path(w.p.status).read_text())

    def test_one_forecaster_per_pool_books_capacity_once(self):
        self.hosts.queues({"n": ["n0|%s   # gpus=0 cpus=1 est_min=60" % gate(self.d, "gn0")]}, "pa")
        self.hosts.register("a", "n", "pa")
        self.shared("ss", ["ss1|true   # vram=30 est_min=60 after=n0", "ss2|true   # vram=30 est_min=60 after=n0"], par=2)
        self.shared("sb", ["sb1|true   # vram=60 est_min=60 after=n0"], par=1)
        for _ in range(3):
            st = {w.host: self.tick(w) for w in self.ws}
        self.assertEqual([j["name"] for w in self.ws for j in w.running.values()], ["n0"])
        fcs = {h for h, s in st.items() for x in s["shared_lists"] if x["fc"]}
        self.assertEqual(fcs, {"a"}, st)                                                # 池里只有一台推积压（两台同时能接，按 id 取 a）
        now, t0 = self.hosts.now(), {}
        for s in st.values():                                                           # 各台 plan 合起来（同看板合并：同名取最早）
            for ln in s["plan"]["lanes"]:
                for j in ln["jobs"]:
                    if not j.get("run") and j["name"] != "n0":
                        t0[j["name"]] = min(t0.get(j["name"], j["t0"]), j["t0"])
        self.assertEqual(sorted(round((v - now) / 60) for v in t0.values()), [60, 60, 120], t0)   # 两张卡同一时刻最多跑两行


class RoomRowsTest(UnitBase):
    """A 路线（#671 PR2 第三次复盘，总控 2026-12-05 定）：容量快照直接报本机 plan 的记账行，推演机按时刻取出还没跑完的、原样交给 place，
    不再把本机 plan 压成聚合量（各卡何时全空、CPU 时间线、合成一条最晚行）再拼回快照。用例从真实的 Worker.snapshot 起（真实上游），
    同一份快照直接交给 place 与经 shared_room → backlog_sched 两条路，判定要一致。"""

    def snap(self, cpu=8.0, mem=None, gpus=("GPU-a",)):
        """真实的 Worker.snapshot（sim_snapshot 换成推演口径）：一张或几张 40G 卡、cpu 核配额、mem GiB 内存上限（None 不读）。"""
        w = self.w
        w.info = {"gpus": [{"i": i, "uuid": u, "name": "A100", "total": 40960.0, "free": 40960.0} for i, u in enumerate(gpus)],
                  "mem": {"limit": mem, "anon": 0.0} if mem else {}, "cpu_quota": cpu}
        w.cpu_n = 2
        return w

    def run_job(self, w, name, end_min, gpus=("GPU-a",), cpus=2, ram=0.0, vram=10.0):
        now = self.hosts.now()
        w.running[name] = {"key": name, "name": name, "project": "pa", "t0": now - 60, "gpus": list(gpus), "ngpu": len(gpus),
                           "est": {"ram": ram, "vram": vram if gpus else 0.0, "cpus": cpus}, "use": {}}
        return None if end_min is None else now + end_min * 60

    def both(self, w, ends, x):
        """同一份真实快照：直接 place 放不放、经容量快照的积压推演何时开跑（距现在几分钟，排不上为 None）。"""
        now = self.hosts.now()
        S = self.m.sim_snapshot(w.snapshot({}), None)
        for y in S["jobs"]:
            y["t1"] = ends[y["name"]]
        cs, _, _ = self.m.place(dict(x, key="q|" + x["name"], project="pa", allowed=None), dict(S, jobs=list(S["jobs"])), now)
        v = self.m.shared_room(S, S["jobs"], now)
        out, _ = self.m.backlog_sched(now, [{"key": "q", "project": "pa", "par": 1, "since": now, "run": [], "hosts": ["a"], "jobs": [x]}], {"a": v})
        return cs is not None, (round((out[0]["t0"] - now) / 60) if out else None)

    def test_gpu_job_cpu_reserve_not_double_counted(self):
        # Codex 复审 db5d12e P2：单卡 8 核，本机 GPU 任务记 2 核、还要跑 60 分钟；纯 CPU 积压 cpus=6 原快照 place 立即放（GPU 保底 2 核已被 GPU 任务用着），
        # 积压推演也要立即排。db5d12e 上 cpu_after 已扣 2 核、重建的本机行又成了 cpu=0、ngpu=0，place 再留一份保底，推到 60 分钟后
        w = self.snap()
        ends = {"g": self.run_job(w, "g", 60)}
        self.assertEqual(self.both(w, ends, row("c", 30, ngpu=0, cpus=6.0)), (True, 0))

    def test_local_row_shares_card_by_vram(self):
        # 本机在跑的 10G 行还要 60 分钟，积压 10G 的行同一张 40G 卡放得下（place 的 card_free 按行记账）：立即排。
        # db5d12e 的摘要只报“卡上本机的行全跑完的时刻”，积压要等 60 分钟（偏晚，已删的近似）
        w = self.snap()
        ends = {"g": self.run_job(w, "g", 60)}
        self.assertEqual(self.both(w, ends, row("s", 30, vram=10.0)), (True, 0))
        self.assertEqual(self.both(w, ends, row("s", 30, vram=35.0)), (False, 60))   # 放不下的仍等它跑完

    def test_memory_counted(self):
        # 内存照 place 判（快照报 room、margin、limit 与各行记的 ram）：64G 上限（余量 8）、本机在跑的纯 CPU 行记 40G，积压要 30G 的放不下，等它跑完。
        # db5d12e 不报内存（room 为空不判），立即排
        w = self.snap(mem=64.0)
        ends = {"g": self.run_job(w, "g", 60, gpus=(), cpus=1, ram=40.0)}
        self.assertEqual(self.both(w, ends, dict(row("m", 30, vram=5.0), ram=30.0)), (False, 60))
        self.assertEqual(self.both(w, ends, dict(row("m", 30, vram=5.0), ram=10.0)), (True, 0))

    def test_room_snapshot_equivalent_for_place(self):
        # 等价性：真实 Worker.snapshot（推演口径）直接交给 place，与经 shared_room 报出、经状态文件来回一趟、_RoomHost 拼回的快照交给 place，
        # 对各种行判定一致（放不放、原因代码、给几张卡）。快照与本机行的字段只要 place 读、shared_room 没报或取整改了值（监督进程记 0.01 核，
        # 取整成 0 核就让 6 核的纯 CPU 行在边界上改判），这里就会不一致
        w = self.snap(cpu=16.0, mem=128.0, gpus=("GPU-a", "GPU-b", "GPU-c", "GPU-d"))
        w.info["gpus"][3]["backend"] = "mps"
        w.other["unacct"] = {"GPU-c": {"busy": True, "deduct": 0.0, "why": "外部"}}
        ends = {"g": self.run_job(w, "g", 60, gpus=("GPU-a",), cpus=3, ram=20.0, vram=30.0),
                "x": self.run_job(w, "x", 90, gpus=("GPU-b",), cpus=1, ram=4.0, vram=8.0),
                "c": self.run_job(w, "c", None, gpus=(), cpus=6, ram=50.0),
                "i": self.run_job(w, "i", 30, gpus=(), cpus=0, ram=0.0)}
        w.running["x"]["excl"], w.running["c"]["tag"] = "gpu", "io"
        w.running["i"]["use"] = {"cores": 0.01}
        now = self.hosts.now()
        S = self.m.sim_snapshot(w.snapshot({"tags": {"io": 1}}), (now + 7200, False))
        for y in S["jobs"]:
            y["t1"] = ends[y["name"]]
        H = self.m._RoomHost(json.loads(json.dumps(self.m.shared_room(S, S["jobs"], now, (now + 7200, False)))))
        xs = [row("a", 30, vram=5.0), row("b", 30, vram=12.0), row("c2", 30, ngpu=2, vram=5.0), row("d", 30, excl="gpu"), row("e", 30, excl="host"),
              row("f", 30, ngpu=0, cpus=6.0), row("f2", 30, ngpu=0, cpus=9.0), row("t", 30, ngpu=0, tag="io"), dict(row("m", 30, ngpu=0, cpus=1.0), ram=60.0),
              row("u", None), row("long", 200), row("big", 30, vram=50.0), row("h_hold", 10, hold=True)]
        for x in xs:
            x = dict(x, key="q|" + x["name"], project="pa", allowed=None)
            S1 = dict(S, jobs=list(S["jobs"]), holds={}, gholds={})
            got = []
            for SS in (S1, H.at(now)):
                cs, _, _ = self.m.place(x, SS, now)
                got.append((None if cs is None else len(cs), SS["code"]))
            self.assertEqual(got[0], got[1], x["name"])

    def test_hold_row_needs_a_taker(self):
        # Codex 复审 db5d12e P2：清单的消费者都被挡住（hosts 为空）时，占位行和普通行一样过“有台领”这道门，不排出时刻
        out, stuck = self.m.backlog_sched(T, [{"key": "q", "project": "pa", "par": 1, "since": T, "run": [], "hosts": [],
                                               "jobs": [row("a_hold", 10, hold=True), row("j1", 30)]}], {})
        self.assertEqual(out, [])
        self.assertIn("都没报能接多少", stuck["q"])


class BacklogFairShareTest(UnitBase):
    """#799：backlog_sched 接入与 admit/simulate 同源的两层公平份额、按人合并（share_key）、人员权重、竞争期 cuse 与防饿死。"""

    def pol(self, own=None, pw=None, w=None, hl=86400.0, cap=1800.0):
        return {"hl": hl, "cap": cap, "w": dict(w or {}), "own": dict(own or {}), "pw": dict(pw or {})}

    def sched(self, lists, views, **kw):
        out, stuck = self.m.backlog_sched(
            T, [dict({"project": "pa", "par": 1, "since": T, "run": [], "hosts": sorted(views)}, **L) for L in lists], views, **kw)
        return {e["name"]: (round((e["t0"] - T) / 60), e["t1"] and round((e["t1"] - T) / 60)) for e in out}, stuck

    def test_same_person_multi_lists_merged_by_share_key(self):
        # Alice 提交 5 条清单（分属 pa1..pa5，own 同归 alice），Bob 提交 1 条清单（pb，par=4）；
        # 全池 4 张 40G 卡、每行要 30G 跑 60 分钟：t=0 必须 1:1（Alice 2 张、Bob 2 张），防止 1 人交 5 条清单拿 5 倍槽位
        pol = self.pol(own={**{"pa%d" % i: "alice" for i in range(1, 6)}, "pb": "bob"})
        lists = [{"key": "qa%d" % i, "project": "pa%d" % i, "par": 2, "since": T + i,
                  "jobs": [row("a%d_1" % i, 60, vram=30.0)]} for i in range(1, 6)]
        lists.append({"key": "qb", "project": "pb", "par": 4, "since": T + 10,
                      "jobs": [row("b%d" % i, 60, vram=30.0) for i in range(1, 5)]})
        got, stuck = self.sched(lists, {"h1": view((0, 40), (0, 40)), "h2": view((0, 40), (0, 40))}, pol=pol, use={}, cuse={})
        self.assertEqual(stuck, {})
        at0 = [n for n, (t0, _) in got.items() if t0 == 0]
        self.assertEqual(sum(1 for n in at0 if n.startswith("a")), 2, got)
        self.assertEqual(sum(1 for n in at0 if n.startswith("b")), 2, got)

    def test_person_weights_drive_slot_ratio(self):
        # 人员权重 Alice=2.0、Bob=1.0；全池 6 张卡，t=0 应严格按 2:1 分配（Alice 4 张、Bob 2 张）
        pol = self.pol(own={"pa": "alice", "pb": "bob"}, pw={"alice": 2.0, "bob": 1.0})
        lists = [{"key": "qa", "project": "pa", "par": 6, "since": T,
                  "jobs": [row("a%d" % i, 60, vram=30.0) for i in range(1, 7)]},
                 {"key": "qb", "project": "pb", "par": 6, "since": T + 1,
                  "jobs": [row("b%d" % i, 60, vram=30.0) for i in range(1, 7)]}]
        got, stuck = self.sched(lists, {"h1": view(*([(0, 40)] * 6))}, pol=pol, use={}, cuse={})
        self.assertEqual(stuck, {})
        at0 = [n for n, (t0, _) in got.items() if t0 == 0]
        self.assertEqual(sum(1 for n in at0 if n.startswith("a")), 4, got)
        self.assertEqual(sum(1 for n in at0 if n.startswith("b")), 2, got)

    def test_cuse_decouples_solo_debt_from_person_fair_share(self):
        # Alice 夜间独用跑了 10 卡·时（项目层 use=10.0，人层竞争期 cuse=0.0），Bob 竞争期用过 2.0 卡·时；
        # 单卡竞争时按人层 cuse 排，Alice（0.0）优先于 Bob（2.0），不被独用历史债惩罚
        pol = self.pol(own={"pa": "alice", "pb": "bob"})
        lists = [{"key": "qa", "project": "pa", "since": T + 5, "jobs": [row("a1", 60, vram=30.0)]},
                 {"key": "qb", "project": "pb", "since": T, "jobs": [row("b1", 60, vram=30.0)]}]
        got, _ = self.sched(lists, {"h1": view((0, 40))}, pol=pol, use={"pa": 10.0, "pb": 2.0}, cuse={"pa": 0.0, "pb": 2.0})
        self.assertEqual(got, {"a1": (0, 60), "b1": (60, 120)})

    def test_dynamic_contended_transition_and_future_charge(self):
        # t=0 起 Alice 有一条在跑 120 分钟的任务（peer_runs），t=0..60 独用不记人层债；
        # t=60 时 Bob 的任务依赖满足进入竞争态，Alice 剩余 60 分钟（1 卡·时）立刻预记进 cuse，使 Bob 优先拿 t=60 空出的卡
        pol = self.pol(own={"pa": "alice", "pb": "bob"})
        lists = [{"key": "qa", "project": "pa", "since": T, "jobs": [row("a1", 60, vram=30.0)]},
                 {"key": "qb", "project": "pb", "since": T + 1, "jobs": [row("b1", 60, vram=30.0, deps=["pre"])]}]
        got, _ = self.sched(lists, {"h1": view((60, 40))}, pol=pol, use={}, cuse={},
                            peer_runs=[("pa", 1.0, T, T + 7200, [])], ends={("pb", "pre"): T + 3600})
        self.assertEqual(got, {"b1": (60, 120), "a1": (120, 180)})

    def test_peer_runs_recomputed_along_clock_not_pre_decayed(self):
        # Codex P2 回归：同人 pa、pb 两项目，hl=24h，pa 在 t=0..240m 有在跑 1 卡任务（peer_runs），pb 历史用量 4.1；
        # 卡在 240 分钟后空出：此时 pa 经 usage 精确积分约为 3.778、pb 历史衰减后约为 3.653，应先排 pb 而非把 pa 未来段提前衰减
        pol = self.pol(own={"pa": "alice", "pb": "alice"})
        lists = [{"key": "qa", "project": "pa", "since": T, "jobs": [row("a1", 60, vram=30.0)]},
                 {"key": "qb", "project": "pb", "since": T, "jobs": [row("b1", 60, vram=30.0)]}]
        got, _ = self.sched(lists, {"h1": view((240, 40))}, pol=pol, use={"pb": 4.1}, cuse={},
                            peer_runs=[("pa", 1.0, T, T + 14400, [])])
        self.assertEqual(got, {"b1": (240, 300), "a1": (300, 360)})

    def test_peer_wait_preserved_in_prev_contended(self):
        # Codex P2 回归：t=0 时初始竞争仅由 peer_wait 中的 Bob 项目 pc 触发、且 pa 积压已就绪；
        # t=0..60m 竞争期 Alice 在跑的 pa 1 卡任务应累计约 0.986 卡·时进 cuse，t=60m 时 Bob（初始 cuse=0.5）应先跑
        pol = self.pol(own={"pa": "alice", "pb": "bob", "pc": "bob"})
        lists = [{"key": "qa", "project": "pa", "since": T, "jobs": [row("a1", 60, vram=30.0)]},
                 {"key": "qb", "project": "pb", "since": T + 1, "jobs": [row("b1", 60, vram=30.0, deps=["pre"])]}]
        got, _ = self.sched(lists, {"h1": view((60, 40))}, pol=pol, use={}, cuse={"pb": 0.5},
                            peer_runs=[("pa", 1.0, T, T + 3600, [])], peer_wait={"pc"}, ends={("pb", "pre"): T + 3600})
        self.assertEqual(got, {"b1": (60, 120), "a1": (120, 180)})

    def test_card_share_computed_by_selected_consumer_hardware(self):
        # Codex P2 回归：推演机按自身 40 GiB 卡算 r["cards"]=0.75，但实际选中消费者为 80 GiB 卡（2 张槽位可同卡并行）：
        # 消费者真放行按 30/80 = 0.375 卡计费；Alice 两行（每行 30G、60m）与 Bob 一行（初始 cuse=0.5）竞争时，
        # 第 1 行后 Alice 为 0.375 < Bob 0.5，故 Alice 两行均在 t=0 开跑，Bob 等到 60 分钟后
        pol = self.pol(own={"pa": "alice", "pb": "bob"})
        a1 = dict(row("a1", 60, vram=30.0), cards=0.75)
        a2 = dict(row("a2", 60, vram=30.0), cards=0.75)
        b1 = dict(row("b1", 60, vram=30.0), cards=0.75)
        lists = [{"key": "qa", "project": "pa", "par": 2, "since": T, "jobs": [a1, a2]},
                 {"key": "qb", "project": "pb", "par": 1, "since": T + 1, "jobs": [b1]}]
        got, _ = self.sched(lists, {"h80": view((0, 80))}, pol=pol, use={}, cuse={"pb": 0.5})
        self.assertEqual(got, {"a1": (0, 60), "a2": (0, 60), "b1": (60, 120)})
        # 整机独占按消费者 GPU 总数计费：推演机 1 卡（r["cards"]=1.0），实际消费者 4 卡，放行后记 4.0 卡·时
        x1 = dict(row("x1", 60, ngpu=1, vram=10.0, excl="host"), cards=1.0)
        a_next = dict(row("a_next", 60, ngpu=1, vram=30.0), cards=1.0)
        b_next = dict(row("b_next", 60, ngpu=1, vram=30.0), cards=1.0)
        lists2 = [{"key": "qa", "project": "pa", "par": 2, "since": T, "jobs": [x1, a_next]},
                  {"key": "qb", "project": "pb", "par": 1, "since": T + 1, "jobs": [b_next]}]
        got2, _ = self.sched(lists2, {"h4": view((0, 40), (0, 40), (0, 40), (0, 40)), "h1": view((60, 40))},
                             pol=pol, use={}, cuse={"pb": 2.0})
        # t=0 时 Alice 在 4 卡机跑整机独占 x1 计 4.0 卡·时 > Bob 2.0，故 t=60 时 h1 空出先给 Bob
        self.assertEqual(got2["b_next"][0], 60, got2)

    def test_unknown_duration_peer_run_accumulates_full_contended_interval(self):
        # Codex P2 回归：peer_runs 中存在结束时刻为 None 的无估时在跑单卡任务，相邻推演事件相隔 120 分钟（> DEFAULT_CHARGE_MIN）；
        # 过去竞争区间 [0, 120m] 应完整积分进 sim_cacc（不能被 30m 截断），加上未来 30m 预记 Alice 约 2.443 > Bob 约 1.133，应先排 Bob
        pol = self.pol(own={"pa": "alice", "pb": "bob"})
        lists = [{"key": "qa", "project": "pa", "since": T, "jobs": [row("a1", 60, vram=30.0)]},
                 {"key": "qb", "project": "pb", "since": T + 1, "jobs": [row("b1", 60, vram=30.0)]}]
        got, _ = self.sched(lists, {"h1": view((120, 40))}, pol=pol, use={}, cuse={"pb": 1.2},
                            peer_runs=[("pa", 1.0, T, None, [])])
        self.assertEqual(got, {"b1": (120, 180), "a1": (180, 240)})

    def test_hw_vram_from_sim_snapshot_ignores_external_deduction(self):
        # 真实 Worker.snapshot → sim_snapshot → shared_room → backlog_sched 链路：80 GiB 卡有 40 GiB 外部占用，
        # sim_snapshot 将准入容量降为 40 GiB，但保留物理总显存 hw_total=80 GiB → shared_room["hw_vram"]=80.0；
        # Alice 两行、Bob 一行均需 15 GiB、60 分钟，Bob 初始 cuse=0.3：真实每行计 15/80=0.1875 卡，故 Alice 两行均在 t=0 开跑，Bob 等 60m
        pol = self.pol(own={"pa": "alice", "pb": "bob"})
        w = self.w
        w.info = {"gpus": [{"i": 0, "uuid": "GPU-0", "name": "A100", "total": 81920.0, "free": 40960.0}], "mem": {}, "cpu_quota": None}
        w.other["vram"] = {"GPU-0": 40960.0}
        S = self.m.sim_snapshot(w.snapshot({}), None)
        sr = self.m.shared_room(S, [], T)
        self.assertAlmostEqual(sr["hw_vram"], 80.0)
        lists = [{"key": "qa", "project": "pa", "par": 2, "since": T,
                  "jobs": [row("a1", 60, vram=15.0), row("a2", 60, vram=15.0)]},
                 {"key": "qb", "project": "pb", "par": 1, "since": T + 1,
                  "jobs": [row("b1", 60, vram=15.0)]}]
        got, _ = self.sched(lists, {"h80": sr}, pol=pol, use={}, cuse={"pb": 0.3})
        self.assertEqual(got, {"a1": (0, 60), "a2": (0, 60), "b1": (60, 120)})

    def test_local_book_rows_counted_in_backlog_fair_share(self):
        # 真实 Worker.snapshot → simulate → shared_room → backlog_sched 链路：双卡 40G 机上 Alice 两项本机普通队列任务由 simulate 排进 book（t=0..60m），
        # Alice、Bob 各有一项整机独占积压，Bob 初始 cuse=0.5；book 并入 peer_runs 后，竞争期 Alice 累计约 1.97 卡·时，第 60m 先开 Bob
        pol = self.pol(own={"pa": "alice", "pb": "bob"})
        w = self.w
        w.info = {"gpus": [{"i": i, "uuid": "GPU-%d" % i, "name": "A100", "total": 40960.0, "free": 40960.0} for i in range(2)],
                  "mem": {}, "cpu_quota": None}
        raw_snap = w.snapshot({})
        local_qs = [{"key": "lq1", "kind": "queue", "project": "pa", "allowed": None, "since": T,
                     "jobs": [row("l1", 60, vram=30.0)]},
                    {"key": "lq2", "kind": "queue", "project": "pa", "allowed": None, "since": T,
                     "jobs": [row("l2", 60, vram=30.0)]}]
        book = []
        self.m.simulate(T, raw_snap, local_qs, set(), pol=pol, use={}, cuse={"pb": 0.5}, book=book)
        self.assertEqual(len(book), 2)
        sr = self.m.shared_room(self.m.sim_snapshot(raw_snap, None), book, T, nrun=0)
        self.assertEqual(len(sr.get("plan_runs") or ()), 2)
        lists = [{"key": "qa", "project": "pa", "since": T, "jobs": [row("a_excl", 60, vram=10.0, excl="host")]},
                 {"key": "qb", "project": "pb", "since": T + 1, "jobs": [row("b_excl", 60, vram=10.0, excl="host")]}]
        # 本机与别机统一经 shared_room["plan_runs"] 聚合，不再由调用方另传 book_runs（防重复计账）
        got, _ = self.sched(lists, {"h2": sr}, pol=pol, use={}, cuse={"pb": 0.5})
        self.assertEqual(got, {"b_excl": (60, 120), "a_excl": (120, 180)})

    def test_paused_empty_hosts_list_does_not_trigger_contended(self):
        # Codex P2 回归：所有消费者均被暂停/挡住（hosts=[]）的共享清单保留 stuck 归因，但不触发竞争态；
        # Alice 单卡跑 120m、Alice 积压就绪、Bob pc 积压 120m 后满足且初始 cuse=0.5，另加 Bob 一条 hosts=[] 的暂停清单 pb：
        # 0..120m 实为 Alice 独用（不计人层债），t=120m 应先排 Alice（0.0 < Bob 0.5）
        pol = self.pol(own={"pa": "alice", "pb": "bob", "pc": "bob"})
        lists = [{"key": "qa", "project": "pa", "since": T, "jobs": [row("a1", 60, vram=30.0)]},
                 {"key": "qc", "project": "pc", "since": T + 1, "jobs": [row("c1", 60, vram=30.0, deps=["pre"])]},
                 {"key": "qb_paused", "project": "pb", "since": T, "hosts": [], "jobs": [row("b_paused", 60, vram=30.0)]}]
        got, stuck = self.sched(lists, {"h1": view((120, 40))}, pol=pol, use={}, cuse={"pc": 0.5},
                                peer_runs=[("pa", 1.0, T, T + 7200, [])], ends={("pc", "pre"): T + 7200})
        self.assertEqual(got, {"a1": (120, 180), "c1": (180, 240)})
        self.assertIn("qb_paused", stuck)

    def test_satisfied_dep_preserves_since_for_starve_promotion(self):
        # Codex P2 回归：带已满足依赖（ends=0）的积压行保留原排队起点 s["since"]，不被 dep_end 截断到当前时刻 t；
        # Bob 已等满 starve_s(pol) 且 cuse=20，加了已满足的 after=pre 后仍应触发防饿死排在 Alice 前面
        pol = self.pol(own={"pa": "alice", "pb": "bob"}, pw={"alice": 4.0, "bob": 1.0})
        sv = self.m.starve_s(pol)
        lists = [{"key": "qa", "project": "pa", "since": T, "jobs": [row("a1", 60, vram=30.0)]},
                 {"key": "qb", "project": "pb", "since": T - sv - 60, "jobs": [row("b1", 60, vram=30.0, deps=["pre"])]}]
        got, _ = self.sched(lists, {"h1": view((0, 40))}, pol=pol, use={"pa": 0.0, "pb": 20.0}, cuse={"pa": 0.0, "pb": 20.0},
                            ends={("pb", "pre"): 0})
        self.assertEqual(got, {"b1": (0, 60), "a1": (60, 120)})

    def test_future_book_row_activates_at_start_and_charges_contended_span(self):
        # 未来开跑的 book 任务（a=60m, b=120m，1 卡）在 t=0 不提前计账、不触发虚假竞争态；
        # t=60m 开跑时唤醒时钟并进入竞争态，[60m, 120m] 累计约 0.986 卡·时进 cuse，t=120m 卡空出时先排 Bob（初始 cuse=0.5）
        pol = self.pol(own={"pa": "alice", "pb": "bob"})
        lists = [{"key": "qa", "project": "pa", "since": T, "jobs": [row("a1", 60, vram=30.0)]},
                 {"key": "qb", "project": "pb", "since": T + 1, "jobs": [row("b1", 60, vram=30.0)]}]
        got, _ = self.sched(lists, {"h1": view((120, 40))}, pol=pol, use={}, cuse={"pb": 0.5},
                            peer_runs=[("pa", 1.0, T + 3600, T + 7200, [])])
        self.assertEqual(got, {"b1": (120, 180), "a1": (180, 240)})

    def test_unknown_duration_charges_default_30min(self):
        # 无估时行（dur=None）放行后按 DEFAULT_CHARGE_MIN（30 分钟）充电，同刻不会把 4 张空卡全扫空给同一人
        pol = self.pol(own={"pa": "alice", "pb": "bob"})
        lists = [{"key": "qa", "project": "pa", "par": 4, "since": T,
                  "jobs": [row("a%d" % i, None, vram=30.0) for i in range(1, 5)]},
                 {"key": "qb", "project": "pb", "par": 4, "since": T + 1,
                  "jobs": [row("b%d" % i, None, vram=30.0) for i in range(1, 5)]}]
        got, _ = self.sched(lists, {"h1": view(*([(0, 40)] * 4))}, pol=pol, use={}, cuse={})
        at0 = [n for n, (t0, _) in got.items() if t0 == 0]
        self.assertEqual(sum(1 for n in at0 if n.startswith("a")), 2, got)
        self.assertEqual(sum(1 for n in at0 if n.startswith("b")), 2, got)

    def test_focus_and_project_weight_within_same_person_only(self):
        # 同人（alice）的两个项目 pa1/pa2：focus 令 pa2 先于 pa1，但绝不越过另一人 bob
        pol = self.pol(own={"pa1": "alice", "pa2": "alice", "pb": "bob"})
        lists = [{"key": "qa1", "project": "pa1", "since": T, "jobs": [row("a1", 60, vram=30.0)]},
                 {"key": "qa2", "project": "pa2", "since": T + 1, "jobs": [row("a2", 60, vram=30.0)]},
                 {"key": "qb", "project": "pb", "since": T + 2, "jobs": [row("b1", 60, vram=30.0)]}]
        got, _ = self.sched(lists, {"h1": view((0, 40))}, pol=pol, focus={"pa2"},
                            use={"pa1": 2.0, "pa2": 2.0, "pb": 0.0}, cuse={"pa1": 2.0, "pa2": 2.0, "pb": 0.0})
        self.assertEqual(got, {"b1": (0, 60), "a2": (60, 120), "a1": (120, 180)})

    def test_starve_threshold_promotes_long_waiting_row(self):
        # Bob 历史用量高且权重低，但已等满 starve_s(pol)（4 小时）：防饿死排到 Alice 前面
        pol = self.pol(own={"pa": "alice", "pb": "bob"}, pw={"alice": 4.0, "bob": 1.0})
        sv = self.m.starve_s(pol)
        lists = [{"key": "qa", "project": "pa", "since": T, "jobs": [row("a1", 60, vram=30.0)]},
                 {"key": "qb", "project": "pb", "since": T - sv - 60, "jobs": [row("b1", 60, vram=30.0)]}]
        got, _ = self.sched(lists, {"h1": view((0, 40))}, pol=pol, use={"pa": 0.0, "pb": 20.0}, cuse={"pa": 0.0, "pb": 20.0})
        self.assertEqual(got, {"b1": (0, 60), "a1": (60, 120)})


class PoolForecastFairIntegrationTest(UnitBase):
    """#799 真实上游多主机集成测试：两台池成员主机经真实 sched.json（owner + person_weight + pool_hosts）与 Worker.tick 产出 plan，
    验证共享清单积压推演按人合并同人多清单与人员权重生效。"""

    GPUS = {"a": "GPU-a0:40960:40960,GPU-a1:40960:40960", "b": "GPU-b0:40960:40960,GPU-b1:40960:40960"}

    def setUp(self):
        super().setUp()
        self.ws = [self.hosts.worker(h) for h in ("a", "b")]
        sched_cfg = dict(POOL, pool_hosts=["a", "b"],
                         owner={"pa1": "alice", "pa2": "alice", "pa3": "alice", "pb": "bob"},
                         person_weight={"alice": 1.0, "bob": 2.0})
        for w in self.ws:
            Path(w.p.sched).write_text(json.dumps(sched_cfg))
        env = mock.patch.dict(os.environ, LABMON_GPU_APPS="")
        env.start()
        self.addCleanup(env.stop)

    def shared(self, name, proj, lines, par):
        q, = self.hosts.queues({name: ["# labmon: par=%d" % par] + lines}, proj)
        d = self.hosts.home / "hosts" / "pool:a100" / "shared"
        d.mkdir(parents=True, exist_ok=True)
        (d / (self.m.qslug(q["root"], "jobs/q.txt") + ".json")).write_text(json.dumps({"root": q["root"], "jobs": "jobs/q.txt", "project": proj}))
        os.makedirs(q["state"], exist_ok=True)

    def tick(self, w):
        with mock.patch.dict(os.environ, LABMON_GPUS=self.GPUS[w.host]):
            w.peer_t, w.plan_key = 0, None
            w.tick(w.registry(), True)
        return json.loads(Path(w.p.status).read_text())

    def test_real_worker_plan_merges_person_and_applies_weights(self):
        # a 上有一条纯 CPU 前置任务 n0（跑 60 分钟），所有共享积压行 after=pa1/n0，使所有积压行在 t=60 同一刻竞争 4 张 40G 卡：
        # Alice 提交 3 条清单（pa1/pa2/pa3，权重 1），Bob 提交 1 条清单（pb，权重 2，par=4）；
        # 若未按人合并且忽略权重，Alice 会拿 3 张、Bob 仅拿 1 张；接入公平份额后，t=60 时 Bob 应拿到 >= 2 张卡（实际 3 或 2 张，不小于 Alice）
        self.hosts.queues({"n": ["n0|%s   # gpus=0 cpus=1 est_min=60" % gate(self.d, "gn0")]}, "pa1")
        self.hosts.register("a", "n", "pa1")
        for i in range(1, 4):
            self.shared("sa%d" % i, "pa%d" % i, ["a%d_1|true   # vram=30 est_min=60 after=pa1/n0" % i,
                                                 "a%d_2|true   # vram=30 est_min=60 after=pa1/n0" % i], par=2)
        self.shared("sb", "pb", ["b%d|true   # vram=30 est_min=60 after=pa1/n0" % i for i in range(1, 5)], par=4)
        for _ in range(3):
            st = {w.host: self.tick(w) for w in self.ws}
        now, t0 = self.hosts.now(), {}
        for s in st.values():
            for ln in s["plan"]["lanes"]:
                for j in ln["jobs"]:
                    if not j.get("run") and j["name"] != "n0":
                        t0[j["name"]] = min(t0.get(j["name"], j["t0"]), j["t0"])
        at60 = [n for n, v in t0.items() if round((v - now) / 60) == 60]
        bob_n = sum(1 for n in at60 if n.startswith("b"))
        alice_n = sum(1 for n in at60 if n.startswith("a"))
        self.assertEqual(len(at60), 4, t0)
        self.assertGreaterEqual(bob_n, 2, (at60, t0))
        self.assertGreaterEqual(bob_n, alice_n, (at60, t0))

    def test_local_private_wait_triggers_contended_in_backlog_plan(self):
        # 独立预审 P2 回归（真实双机 Worker.tick）：a（2 卡 fc 机）跑 Alice 2 张卡 60m + 本机私有队列 Bob b_local 等卡，
        # b（1 卡）跑 Alice 1 张卡 70m；共享清单 Alice a_bl 就绪、Bob b_bl after=pa1/a_run1（60m 后满足）。
        # 本机私有队列 Bob 等卡应合入 backlog_sched 的 peer_wait，使 t=0..60m 处于竞争态、Alice 累计 ~3 卡·时，
        # 从而在 t=60m 空卡优先分给 Bob 的 b_bl（而非反过来先给 Alice a_bl）
        self.GPUS = {"a": "GPU-a0:40960:40960,GPU-a1:40960:40960", "b": "GPU-b0:40960:40960"}
        sched_cfg = dict(POOL, pool_hosts=["a", "b"], owner={"pa1": "alice", "pb": "bob"}, person_weight={"alice": 1.0, "bob": 1.0})
        for w in self.ws:
            Path(w.p.sched).write_text(json.dumps(sched_cfg))
        self.hosts.queues({"ar1": ["a_run1|%s   # vram=30 est_min=60" % gate(self.d, "gar1")],
                           "ar2": ["a_run2|%s   # vram=30 est_min=60" % gate(self.d, "gar2")],
                           "br": ["a_runb|%s   # vram=30 est_min=70" % gate(self.d, "garb")]}, "pa1")
        self.hosts.queues({"bl": ["b_local|%s   # vram=30 est_min=60" % gate(self.d, "gbl")]}, "pb")
        self.hosts.register("a", "ar1", "pa1")
        self.hosts.register("a", "ar2", "pa1")
        self.hosts.register("a", "bl", "pb")
        self.hosts.register("b", "br", "pa1")
        self.shared("sa_bl", "pa1", ["a_bl|true   # vram=30 est_min=60"], par=1)
        self.shared("sb_bl", "pb", ["b_bl|true   # vram=30 est_min=60 after=pa1/a_run1"], par=1)
        for _ in range(3):
            st = {w.host: self.tick(w) for w in self.ws}
        now, t0 = self.hosts.now(), {}
        for s in st.values():
            for ln in s["plan"]["lanes"]:
                for j in ln["jobs"]:
                    if not j.get("run") and j["name"] in ("a_bl", "b_bl"):
                        t0[j["name"]] = min(t0.get(j["name"], j["t0"]), j["t0"])
        self.assertIn("a_bl", t0)
        self.assertIn("b_bl", t0)
        self.assertEqual(round((t0["b_bl"] - now) / 60), 60, t0)
        self.assertEqual(round((t0["a_bl"] - now) / 60), 70, t0)


class BacklogFairPerfTest(UnitBase):
    """#799 最坏规模性能回归测试：6 台 × 8 卡（48 卡）、20 条共享清单 × 20 行（400 行积压）、5 人不同权重竞争，
    验证接入两层公平份额与动态竞争态后单轮 backlog_sched 仍在亚秒级完成。"""

    def test_worst_case_scale_under_budget(self):
        people = ["u%d" % i for i in range(5)]
        own = {"p%d" % i: people[i % len(people)] for i in range(20)}
        pw = {"u0": 2.0, "u1": 1.5, "u2": 1.0, "u3": 1.0, "u4": 0.5}
        pol = {"hl": 86400.0, "cap": 1800.0, "w": {}, "own": own, "pw": pw}
        views = {"h%d" % h: view(*([(h * 5, 80)] * 8), cpu=64.0, cap=64.0) for h in range(6)}
        lists = [{"key": "q%02d" % i, "project": "p%d" % i, "par": 4, "since": T + i, "run": [], "hosts": sorted(views),
                  "jobs": [row("j%02d_%02d" % (i, j), 30 + (j % 3) * 15, vram=30.0) for j in range(20)]}
                 for i in range(20)]
        peer_runs = [("p%d" % i, 1.0, T - 600, T + 1800 + i * 60, [[T - 600, T]]) for i in range(10)]
        t0 = time.monotonic()
        out, stuck = self.m.backlog_sched(T, lists, views, pol=pol, use={"p0": 4.0, "p1": 2.0}, cuse={"p0": 2.0, "p1": 1.0}, peer_runs=peer_runs)
        took = time.monotonic() - t0
        self.assertEqual(len(out), 400)
        self.assertEqual(stuck, {})
        self.assertLess(took, 1.0, "400 行最坏规模单轮耗时 %.3fs 超过 1.0s 预算" % took)



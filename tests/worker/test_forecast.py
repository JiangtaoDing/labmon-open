"""推演（forecast / simulate）与任务时长估计（duration）测试。"""
from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent, _HERE.parent.parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from fixtures import Hosts, load_worker, usage_row, worker_module  # noqa: E402
from helpers import UnitBase  # noqa: E402


class ForecastTest(UnitBase):
    """推演写进状态的 plan（forecast）：运行中的单元是 run 条，等待中的单元排在它后面、after 写着等谁，放不下的写原因；输入没变不重算。"""

    def test_slots_in_plan(self):
        now = time.time()
        self.cards(10000)
        self.w.running["slot:1"] = {"key": "slot:1", "kind": "slot", "name": "r1", "project": "p", "t0": now - 600, "est_min": 30, "gpus": ["GPU-a"],
                                    "est": {"ram": 1.0, "vram": 30.0}, "use": {}, "tag": None, "excl": None}
        reqs = [self.req(key="slot:2", project="q", name="u2", ngpu=1, vram=20.0, est_min=10),
                self.req(key="slot:3", project="q", name="u3", ngpu=1, vram=50.0, est_min=10)]
        self.w.forecast([], reqs, {}, now, self.m.POLICY)
        lanes = {ln["kind"] + ":" + ln["project"] + ":" + (ln["jobs"] or [{"name": ""}])[0]["name"]: ln for ln in self.w.plan["lanes"]}
        run = lanes["slot:p:r1"]["jobs"][0]
        self.assertEqual((run["run"], run["t0"], run["t1"], run["gpus"]), (True, round(now - 600), round(now + 1200), [0]))
        u2 = lanes["slot:q:u2"]["jobs"][0]
        self.assertEqual((u2["t0"], u2["t1"], u2["after"]), (round(now + 1200), round(now + 1800), [["p", "r1"]]))
        self.assertEqual(lanes["slot:q:"]["stuck"], "一直排不上，放不下（要的比卡的显存还大）")
        self.assertEqual(self.w.starts, {("slot:2", "u2"): round(now + 1200)})
        t = self.w.plan["t"]
        self.w.forecast([], reqs, {}, now + 1, self.m.POLICY)                              # 输入没变、不到 FORECAST_EVERY：沿用
        self.assertEqual(self.w.plan["t"], t)
        self.w.forecast([], reqs[:1], {}, now + 2, self.m.POLICY)                          # 等的变了：重算
        self.assertEqual((self.w.plan["t"], len(self.w.plan["lanes"])), (now + 2, 2))


    def test_run_end_by_own_concurrency(self):
        # #86：运行中任务的预计结束（没有 eta.json 时）按它自己的同卡并行数挑同类记录，不按给新任务的 k_now：
        # 卡 0 上 5 条在跑、卡 1 空着（k_now = 1）；同类单跑 20 分钟（conc 1）、并行 6 条 60 分钟（conc 6）
        now = time.time()
        self.cards(40000, 40000)
        self.w.hist = ([usage_row("v_s%d" % i, "p", now - 86400, now - 86400 + 1200, conc=1.0, gpus=["GPU-b"], gpu="A") for i in range(3)]
                       + [usage_row("v_s%d" % i, "p", now - 7200, now - 7200 + 3600, conc=6.0, gpus=["GPU-a"], gpu="A") for i in range(3, 6)])
        for i in range(5):
            self.w.running["k%d" % i] = {"key": "k%d" % i, "kind": "queue", "name": "v_s%d" % (10 + i), "project": "p", "t0": now - 600, "est_min": None,
                                         "gpus": ["GPU-a"], "est": {"ram": 1.0, "vram": 5.0, "cpus": 1}, "use": {}, "tag": None, "excl": None}
        self.assertEqual(self.w.k_now(), 1)
        self.w.durs = {"k0": {"v_s10": {"min": 20.0}}}                      # queue_durs 按 k_now 给排队的算的：单跑的 20 分钟
        j = self.w.running["k0"]
        self.assertEqual(self.w.k_of(j), 5)                                  # 还没量到 conc：按此刻卡 0 上的条数（含自己）
        self.assertAlmostEqual(self.w.run_end(j, now), now - 600 + 3600, delta=1)
        j["use"]["conc"] = 1.2                                               # 量到了：按它（按时间加权，与用量行同口径）
        self.assertAlmostEqual(self.w.run_end(j, now), now - 600 + 1200, delta=1)
        self.assertEqual(self.w.req_dur(j), 20.0)                            # 不给 k 的（等待中的请求、截止前的准入）照旧按 k_now
        # 此刻同卡几条（含自己、占位不算、多卡取平均）只有 card_conc 一处：measure 的 conc 与 k_of 的回退同口径（Codex 审查）
        hold = {"name": "hold_x", "gpus": ["GPU-a"]}
        jobs = list(self.w.running.values()) + [hold]
        self.assertEqual(self.m.card_conc(j, ["GPU-a", "GPU-b"], jobs), 3.0)    # 卡 0 上 5 条、卡 1 上只有自己
        self.assertEqual(self.m.card_conc({"name": "new"}, ["GPU-a"], jobs), 6.0)

    def test_io_does_not_change_admission(self):
        # io= 只记录（期 3 才可能用）：同样的请求带不带 io=，放不放（place）、放行顺序与排位（admit）、推演（forecast 的 plan）都一样
        h = self.m.hints("python x.py   # gpus=1 vram=20 cpus=64 io=heavy")
        self.assertEqual((h["cpus"], h["io"]), (64.0, "heavy"))
        self.assertEqual(dict(h, cpus=None, io=None), self.m.hints("python x.py   # gpus=1 vram=20"))
        now = time.time()
        gpus = self.cards(30000, 10000)
        self.w.running["slot:1"] = {"key": "slot:1", "kind": "slot", "name": "r1", "project": "p", "t0": now - 600, "est_min": 30, "gpus": ["GPU-b"],
                                    "est": {"ram": 1.0, "vram": 30.0}, "use": {}, "tag": None, "excl": None}
        plain = [self.req(key="slot:2", project="q", name="u2", ngpu=1, vram=20.0, est_min=10),
                 self.req(key="slot:3", project="r", name="u3", ngpu=1, vram=29.0, est_min=20),
                 self.req(key="slot:4", project="q", name="u4", ngpu=2, vram=50.0, est_min=10)]

        def place(r):                                                       # 准入核心按此刻的快照判（不真开跑）
            cards, why, res = self.m.place(self.w.as_job(r), self.w.snapshot({}, gpus, ()), now)
            return None if cards is not None else (why, res)

        def outcome(reqs):
            placed = [(place(r), self.m.place(self.w.as_job(r), self.w.snapshot({}, gpus, ()), now)[0]) for r in reqs]
            order = []
            waits = self.m.admit(reqs, set(), self.m.POLICY, {"q": 1.0}, now, lambda r: order.append(r["key"]) or place(r))
            self.w.plan_key = None
            self.w.forecast([], reqs, {}, now, self.m.POLICY)
            return placed, order, [(r["key"], why, pos) for r, why, pos in waits], self.w.plan["lanes"], self.w.starts
        base = outcome(plain)
        self.assertEqual([c is not None for _, c in base[0]], [True, False, False])   # u2 放得下；u3、u4 要等：比较有意义
        self.assertTrue(base[2] and base[4])
        self.assertEqual(base, outcome([dict(r, io="heavy") for r in plain]))
        self.assertEqual(base, outcome([dict(r, io="light") for r in plain]))


class SimulateTest(unittest.TestCase):
    """推演（simulate）：同一套放行规则往后排，在跑的按预计结束腾出资源。"""

    def setUp(self):
        self.m = load_worker({})
        self.now = 1_000_000.0

    def job(self, name, vram=19.0, dur=60, **kw):
        """清单上的一个任务（job_spec 的形状）：每张卡要 vram GiB（放行时另留 1 GiB），占卡按 40 GiB 的卡算。"""
        return dict({"name": name, "ngpu": 1, "vram": vram, "src": "提示值", "ram": 1.0, "ram_src": "提示值", "excl": None, "tag": None, "dur": dur, "hold": False,
                     "cpus": 1, "cpu_src": "缺省 1 核", "cards": vram / 40}, **kw)

    def test_parallel_queue_window(self):
        # #147：par=3 的队列在推演里同时排 3 行，第 4 行等前面有一行跑完；串行（不写 par）照旧一次一行
        jobs = [self.job("p%d" % i, vram=1.0, dur=10) for i in range(1, 5)]
        out, _ = self.run_([(0, "A", 40000.0)], [], [dict(self.q("a", jobs), par=3)])
        self.assertEqual(sorted(out[n][0] for n in ("p1", "p2", "p3", "p4")), [0.0, 0.0, 0.0, 10.0])
        out, _ = self.run_([(0, "A", 40000.0)], [], [self.q("a", [dict(j) for j in jobs])])
        self.assertEqual([out[n][0] for n in ("p1", "p2", "p3", "p4")], [0.0, 10.0, 20.0, 30.0])
        # 开始时同一车道已有 2 行在跑（快照 jobs 的 lane）：只再排 1 行
        run = [dict(self.ran("a|r%d" % i, "r%d" % i, 30, 1000.0), lane="a") for i in (1, 2)]
        out, _ = self.run_([(0, "A", 40000.0)], run, [dict(self.q("a", [dict(j) for j in jobs]), par=3)])
        self.assertEqual(sorted(out[n][0] for n in ("p1", "p2", "p3", "p4")), [0.0, 10.0, 20.0, 30.0])

    def test_duration_by_cards_at_start(self):
        # #67：推演按开跑时那张卡上的 labmon 任务数（含自己）取时长（job_spec 的 durk）：卡上已有 1 条时开跑的按 2 条算，再开的按 3 条算
        durk = lambda k: {"min": 10.0 * k}                                     # noqa: E731
        out, _ = self.run_([(0, "A", 40000.0)], [self.ran("r", "r", 100, 1000.0)],
                           [self.q("a", [self.job("a1", vram=1.0, durk=durk)]), self.q("b", [self.job("b1", vram=1.0, durk=durk)])])
        self.assertEqual(sorted((out["a1"][1], out["b1"][1])), [20.0, 30.0])
        out, _ = self.run_([(0, "A", 40000.0)], [], [self.q("a", [self.job("a1", vram=1.0, dur=7)])])   # 没给 durk：用 dur
        self.assertEqual(out["a1"][1], 7.0)

    def test_deadline_by_cut(self):
        # #139：推演里的截止按 job_spec 的 cut（已含余量）判，与真放行的 override_hit 同一个数；回填照旧按 dur × 1.2
        cut = (self.now + 3 * 3600, False)
        out, stuck = self.run_([(0, "A", 40000.0)], [], [self.q("a", [self.job("a1", dur=60, cut=200.0)]), self.q("b", [self.job("b1", dur=60)])], cut=cut)
        self.assertEqual((list(out), list(stuck)), (["b1"], ["a"]))             # a1 中间值 60 分钟，截止按同类最长的 200 分钟：3 小时内跑不完；b1 没给 cut：60 × 1.2
        self.assertEqual(self.m.cut_min(self.job("x", dur=50)), 60.0)
        self.assertIsNone(self.m.cut_min(self.job("x", dur=None)))

    def test_barrier_reservation_reused(self):
        # #598：屏障的预约（shadow）推出来以后只有回填（结束在它之前）排上时沿用，与每一步都重推的结果逐项相同，推演次数少
        import random
        F = self.m.forecast
        rnd = random.Random(598)
        calls = {True: 0, False: 0}
        real = F.simulate
        for case in range(40):
            run = [self.ran("r%d" % i, "r%d" % i, rnd.choice([10, 30, 45, 90, 200]), rnd.choice([8000.0, 12000.0, 20000.0])) for i in range(rnd.randint(1, 3))]
            qs = []
            for i in range(rnd.randint(4, 9)):
                jobs = [self.job("q%d_%d" % (i, k), vram=float(rnd.choice([2, 6, 12, 18, 26, 34])), dur=rnd.choice([5, 15, 40, 90, None if case % 7 == 0 else 60]))
                        for k in range(rnd.randint(2, 6))]
                qs.append(dict(self.q("q%d" % i, jobs, since=rnd.choice([0, 1800, 5 * 3600]), project="p%d" % (i % 3)), par=rnd.choice([1, 1, 2])))
            res = {}
            for reuse in (True, False):
                n = [0]

                def count(*a, **kw):
                    n[0] += 1
                    return real(*a, **kw)
                with mock.patch.object(F, "RESERVE_REUSE", reuse), mock.patch.object(F, "simulate", count):
                    res[reuse] = self.run_([(0, "A", 40000.0)], [dict(x) for x in run], [dict(q, jobs=[dict(j) for j in q["jobs"]]) for q in qs])
                calls[reuse] += n[0]
            self.assertEqual(res[True], res[False], case)
        self.assertLess(calls[True], calls[False])

    def ran(self, key, name, end_min, vram_mb, t0=None):
        """开始时在卡 A 上跑着的任务（快照 jobs 的形状，显存记账 vram_mb），end_min 分钟后结束。"""
        return {"key": key, "project": key, "name": name, "t0": self.now if t0 is None else t0, "t1": self.now + end_min * 60, "gpus": ["A"],
                "vram": {"A": vram_mb}, "ram": 1.0, "cpu": 1.0, "excl": None, "tag": None, "hold": False, "ngpu": 1, "use": {}, "cards": vram_mb / 40000}

    def q(self, key, jobs, since=0, project=None, allowed=None):
        return {"key": key, "kind": "queue", "project": project or key, "allowed": allowed, "since": self.now - since, "jobs": jobs}

    def snap(self, cards, running, tags=None, room=None, cpu_room=None):
        """真放行那样的资源快照（Worker.snapshot 的形状）：cards [(序号, UUID, 总显存 MB)]，推演自己换成推演口径（sim_snapshot）。"""
        return {"cards": [{"i": i, "uuid": u, "total": t, "free": t, "keep": 0.0, "other": 0.0, "ka": False} for i, u, t in cards], "limit": None,
                "room": room, "margin": 8.0, "cpu_cap": None if cpu_room is None else int(cpu_room), "cpu_room": cpu_room, "jobs": running, "ext": [], "gp": [], "cpu": None, "holds": {}, "tags": tags or {}, "owner": set(),
                "who": "labmon 之外的进程", "kept": False, "cut": None, "brief": False}

    def run_(self, cards, running, queues, **kw):
        S = self.snap(cards, running, kw.pop("tags", None), kw.pop("room", None), kw.pop("cpu_room", None))
        out, stuck = self.m.simulate(self.now, S, queues, kw.pop("focus", set()), **kw)
        return {e["name"]: ((e["t0"] - self.now) / 60, e["t1"] and (e["t1"] - self.now) / 60, e["gpus"], e["after"]) for e in out}, stuck

    def test_cross_project_and_order(self):
        # b 的 b1 占着卡还要跑 60 分钟；a 的 a1 等显存，b1 跑完才轮到；b2 比 a2 先等，先排
        run = [self.ran("b", "b1", 60, 30000.0, t0=self.now - 600)]
        out, stuck = self.run_([(0, "A", 40000.0)], run, [self.q("a", [self.job("a1"), self.job("a2", 4.0, 30)], since=100),
                                                          self.q("b", [self.job("b2", 28.0, 120)])])
        self.assertEqual(out["a1"], (60.0, 120.0, ["A"], [["b", "b1"]]))
        self.assertEqual(out["b2"][:2], (120.0, 240.0))
        self.assertEqual(out["a2"][:2], (120.0, 150.0))
        self.assertEqual(stuck, {})

    def test_exclusive_hold_and_backfill(self):
        # 独占卡的任务轮到时留住卡，等 x1 跑完（10 分钟后）；small 5 分钟（×1.2）在那之前跑得完，回填进去；long 要 20 分钟，等独占跑完
        out, _ = self.run_([(0, "A", 40000.0)], [self.ran("x", "x1", 10, 1000.0)],
                           [self.q("e", [self.job("ex", 1.0, 30, excl="gpu")], since=10), self.q("s", [self.job("small", 1.0, 5)], since=5),
                            self.q("l", [self.job("long", 1.0, 20)], since=1)])
        self.assertEqual(out["ex"][:2], (10.0, 40.0))
        self.assertEqual(out["small"][:2], (0.0, 5.0))
        self.assertEqual(out["long"][:2], (40.0, 60.0))

    def test_stuck_and_deadline(self):
        # 放不下的（要的比卡大）一直排不上；没估时的占位任务挡住后面；续租截止前跑不完的不放
        out, stuck = self.run_([(0, "A", 40000.0)], [], [self.q("big", [self.job("huge", 88.0)]),
                                                         self.q("h", [self.job("hold1", 0.0, None, ngpu=0, hold=True), self.job("after_hold")]),
                                                         self.q("d", [self.job("short", dur=30), self.job("long", dur=150)])],
                               cut=(self.now + 3 * 3600, False))
        self.assertEqual(stuck["big"], "一直排不上，放不下（要的比卡的显存还大）")
        self.assertEqual(stuck["h"], "前面的占位任务不知道何时放行")
        self.assertEqual((out["hold1"][0], out["hold1"][1]), (0.0, None))
        self.assertEqual(out["short"][:2], (0.0, 30.0))
        self.assertNotIn("long", out)                         # 30 + 150×1.2 分钟 > 3 小时
        self.assertIn("截止前跑不完", stuck["d"])

    def test_stuck_on_dep_marked(self):
        # #183：排不上的队列里停在依赖上的记进 on_dep（写了依赖、等的不知道何时跑完的那一行；前面的占位任务不知道何时放行的那个占位任务），
        # 别的原因（放不下、时长不明、截止前跑不完）不记：offers 只把后者当“原处跑不了”
        on_dep = {}
        out, stuck = self.run_([(0, "A", 40000.0)], [], [self.q("big", [self.job("huge", 88.0)]),
                                                         self.q("h", [self.job("hold1", 0.0, None, ngpu=0, hold=True), self.job("after_hold")]),
                                                         self.q("w", [self.job("w0", dur=10), self.job("w1", dur=10, deps=["ghost"])]),
                                                         self.q("u", [self.job("u0", 1.0, None), self.job("u1", 1.0)]),
                                                         self.q("d", [self.job("short", 1.0, dur=30), self.job("long", 1.0, dur=150)])],
                               cut=(self.now + 3 * 3600, False), on_dep=on_dep)
        self.assertEqual(set(stuck), {"big", "h", "w", "u", "d"})
        self.assertEqual((stuck["h"], stuck["w"]), ("前面的占位任务不知道何时放行", "w1 等的 ghost 跑不成或不知道何时跑完"))
        self.assertEqual(on_dep, {"h": "hold1", "w": "w1"})

    def test_long_wait_barrier(self):
        # 等了 31 分钟、显存不够的 big 成了屏障，预计 20 分钟后 r1 跑完才放得下：small 10 分钟（×1.2）在那之前跑得完，回填；
        # slow 要 30 分钟，会推迟 big，让位到 big 放行后
        out, _ = self.run_([(0, "A", 40000.0)], [self.ran("r", "r1", 20, 30000.0)],
                           [self.q("big", [self.job("big", 24.0, 10)], since=31 * 60), self.q("small", [self.job("small", 1.0, 10)], since=60),
                            self.q("slow", [self.job("slow", 1.0, 30)], since=30)])
        self.assertEqual(out["big"][:2], (20.0, 30.0))
        self.assertEqual(out["small"][:2], (0.0, 10.0))
        self.assertEqual(out["slow"][:2], (20.0, 50.0))

    def test_starving_barrier_in_forecast(self):
        # #586：lo 用得少、一条清单接连要 16 GiB；g 要 30 GiB、已等 5 小时。以前 r1 跑完后 lo 每一行都先放，g 等 lo 的清单跑空（第 200 分钟）；
        # 推演与真放行同一份 admit：g 等满防饿死门槛排到最前，r1 跑完当时就放
        lo = [self.job("lo%d" % i, 16.0, 60) for i in range(1, 4)]
        out, _ = self.run_([(0, "A", 40000.0)], [self.ran("r", "r1", 20, 30000.0)],
                           [self.q("lo", lo, since=60), self.q("g", [self.job("g1", 30.0, 30)], since=5 * 3600)], use={"g": 10.0})
        self.assertEqual(out["g1"][:2], (20.0, 50.0))
        self.assertEqual(out["lo1"][0], 50.0)

    def test_unknown_duration_not_zero(self):
        # 时长不明的 a1 排上后不知道何时结束：同队列的 a2 与要等它腾显存的 b1 都排不上、写明原因（以前按 0 分钟算，几个都挤在同一刻）；
        # 放得下的 c1 照排
        out, stuck = self.run_([(0, "A", 40000.0)], [], [self.q("a", [self.job("a1", 28.0, None), self.job("a2", 28.0, None)]),
                                                         self.q("b", [self.job("b1", 28.0, 10)]), self.q("c", [self.job("c1", 4.0, 10)])])
        self.assertEqual(out["a1"][:2], (0.0, None))
        self.assertEqual(out["c1"][:2], (0.0, 10.0))
        self.assertNotIn("b1", out)
        self.assertEqual(stuck, {"a": "前面的 a1 不知道要跑多久（没估时也没有同类历史）", "b": "等 a1 腾出资源，它不知道要跑多久"})

    def test_fair_share_and_weight(self):
        # 一张卡一次只放得下一个：a 近期用得多（5 卡·时），先排 b 的两个；a 权重 10 时按 用量÷权重 比，两边交替
        jobs = lambda p: [self.job(p + "1", 28.0, 60), self.job(p + "2", 28.0, 60)]
        qs = lambda: [self.q("a", jobs("a"), since=100), self.q("b", jobs("b"), since=50)]
        out, _ = self.run_([(0, "A", 40000.0)], [], qs(), use={"a": 5.0})
        self.assertEqual([out[n][0] for n in ("b1", "b2", "a1", "a2")], [0.0, 60.0, 120.0, 180.0])
        out, _ = self.run_([(0, "A", 40000.0)], [], qs(), use={"a": 5.0}, pol={"cap": 1800, "hl": 86400, "w": {"a": 10.0}})
        self.assertEqual([out[n][0] for n in ("b1", "a1", "a2", "b2")], [0.0, 60.0, 120.0, 180.0])

    def test_reservation_matches_real_admission(self):
        # 推演里放行的任务按估计值记显存（与真放行的记账一样，另留的 1 GiB 只在放行时看）：40 GiB 的卡上两个 19 GiB 的一起跑；
        # 以前推演多记了 1 GiB，第二个要等第一个跑完，与真放行不一致
        out, _ = self.run_([(0, "A", 40000.0)], [], [self.q("a", [self.job("a1", 19.0, 60)]), self.q("b", [self.job("b1", 19.0, 10)])])
        self.assertEqual((out["a1"][0], out["b1"][0]), (0.0, 0.0))
        out, _ = self.run_([(0, "A", 40000.0)], [], [self.q("a", [self.job("a1", 20.0, 60)]), self.q("b", [self.job("b1", 19.0, 10)])])
        self.assertEqual((out["a1"][0], out["b1"][0]), (0.0, 60.0))

    def test_cpu_frees_later(self):
        # 推演同样记 CPU：配额 4 核、b1 记 3 核还要跑 30 分钟，要 2 核的 a1 等 b1 跑完；cpus=0 的 z1 不记，马上开始
        run = [dict(self.ran("b", "b1", 30, 1000.0), cpu=3.0)]
        out, stuck = self.run_([(0, "A", 40000.0)], run, [self.q("a", [self.job("a1", 1.0, 10, cpus=2)], since=100),
                                                          self.q("z", [self.job("z1", 1.0, 10, cpus=0)])], cpu_room=4.0)
        self.assertEqual((out["a1"][:2], out["a1"][3]), ((30.0, 40.0), [["b", "b1"]]))
        self.assertEqual(out["z1"][:2], (0.0, 10.0))
        out, stuck = self.run_([(0, "A", 40000.0)], run, [self.q("a", [self.job("a1", 1.0, 10, cpus=5, cpu_src="提示值")])], cpu_room=4.0)
        self.assertEqual(stuck["a"], "一直排不上，放不下（要的核数比容器配额还多）")

    def test_usage_and_card_share(self):
        # 用量：跑完的按半衰期衰减（一个半衰期前跑了 1 小时）；在跑的已跑部分衰减、预计还要跑的照记
        h = 3600.0
        u = self.m.usage([("a", 1.0, self.now - 2 * h, self.now - h), ("b", 0.5, self.now - h / 2, self.now + h / 2)], self.now, h)
        self.assertAlmostEqual(u["a"], 0.25 / math.log(2), places=4)
        self.assertAlmostEqual(u["b"], 0.5 * (1 - 0.5 ** 0.5) / math.log(2) + 0.25, places=4)
        cs = self.m.card_share
        self.assertEqual((cs(1, 12.0, None, 48.0, 2), cs(1, 12.0, "gpu", 48.0, 2), cs(1, 0.0, "host", 48.0, 2), cs(0, 0.0, None, 48.0, 2)),
                         (0.25, 1.0, 2.0, 0.0))


class HistIndexTest(unittest.TestCase):
    """用量历史的分组索引（HistIndex，#598）：各组与逐行过滤的结果一样、先后不变；同一份历史只建一次，原地改了认得出。"""

    def setUp(self):
        self.m = load_worker({})

    def hist(self, n=800):
        import random
        rnd = random.Random(7)
        rows = []
        for i in range(n):
            rows.append(usage_row(rnd.choice(["a_x_s%d" % i, "a_y_seed%d" % i, "b-z_s1", "plain", "hold_w"]), rnd.choice(["pa", "pb", None]),
                                  i * 60, i * 60 + 600, root=rnd.choice(["/r/pa", "/r/pb", None]), queue=rnd.choice(["jobs/q.txt", "jobs/o.txt"]),
                                  tag=rnd.choice([None, "t1", "t2"]), rc=rnd.choice(["0", "0", "1", None]), kind=rnd.choice(["queue", "slot"]),
                                  requeued=rnd.random() < 0.1, gpu=rnd.choice([None, "A100", "H100"]), est_min=rnd.choice([None, 10, 30]),
                                  min=rnd.choice([0, 5.0, 12.0])))
        return rows

    def test_groups_match_scan(self):
        M, C = self.m, self.m.common
        hist = self.hist()
        ix = M.hist_index(hist)
        self.assertIs(M.hist_index(hist), ix)                                          # 同一份只建一次
        for h in hist:
            self.assertEqual({k for k, v in ix.by.items() if any(x is h for x in v)}, set(C.hist_keys(h)))   # 索引与查询同一个键构造（hist_keys）
            for kind in ("tag_name", "tag", "name", "queue"):
                k = C.hist_key(h, kind)
                self.assertEqual(k, C.hist_keys(h)[C.HIST_KINDS.index(kind)])
                self.assertEqual(list(ix.rows(k)), [x for x in hist if C.hist_key(x, kind) == k])
        for proj in ("pa", "pb", None):
            ok = [h for h in hist if h.get("min") and M.ran_ok(h) and not h.get("requeued") and C.hist_key(h, "name")[1] == proj]
            for model in (None, "A100"):
                mine, other = ix.split(proj, model)
                self.assertEqual(mine, [h for h in ok if not model or not h.get("gpu") or h["gpu"] == model])
                self.assertEqual(other, [h for h in ok if model and h.get("gpu") and h["gpu"] != model])
                for cls in ("a_x", "a_y", "b-z", "plain"):
                    self.assertEqual(ix.cls(proj, cls, model), [h for h in mine if C.base_name(h["name"]) == cls])
                    self.assertEqual(ix.cls(proj, cls, model, True), [h for h in other if C.base_name(h["name"]) == cls])
                rated, by = ix.tiers(mine)
                self.assertEqual(rated, [h for h in mine if h.get("est_min") and not C.is_hold(h.get("name"))])
                pre = lambda n: (C.GROUP_RE.match(n or "") or [None])[0]   # noqa: E731
                for h in rated:
                    self.assertEqual(by[("tag", h.get("tag"))], [x for x in rated if x.get("tag") == h.get("tag")])
                    self.assertEqual(by[("pre", pre(h["name"]))], [x for x in rated if pre(x.get("name")) == pre(h["name"])])
                    self.assertEqual(by[("q", h.get("root"), h.get("queue"))], [x for x in rated if (x.get("root"), x.get("queue")) == (h.get("root"), h.get("queue"))])
        resets = [{"project": "pa", "tag": "t1", "t": 300 * 60}]
        self.assertEqual([h for k_, v in M.hist_index(hist, resets).by.items() for h in v if k_[0] == "name"],
                         [h for k_, v in M.HistIndex(M.hist_after_reset(hist, resets)).by.items() for h in v if k_[0] == "name"])   # 水印过滤后的另建一份
        hist.append(usage_row("a_x_s9999", "pa", 0, 60, root="/r/pa"))                # 原地追加（测试会这么写）：认得出变了
        self.assertIsNot(M.hist_index(hist), ix)
        self.assertEqual(M.hist_index(hist).rows(C.hist_key(hist[-1], "name"))[-1], hist[-1])


class HistLogTest(UnitBase):
    """用量历史按（inode, 偏移）增量读、索引与份额、依赖完成表只并新行（#612）：结果与整份重读重建的一样，追加一行只解析这一行。"""

    def rows(self, n, host, t_end, seed=0):
        import random
        rnd = random.Random(seed)
        out = []
        for i in range(n):
            t1 = t_end - rnd.uniform(60, 20 * 86400)
            mn = rnd.uniform(5, 90)
            out.append(usage_row("%s_%d_s%d" % (rnd.choice(["a", "b", "c", "d"]), rnd.randrange(6), rnd.randrange(5)), rnd.choice(["pa", "pb", "pc"]),
                                 t1 - mn * 60, t1, root="/r/" + rnd.choice(["pa", "pb", "pc"]), tag=rnd.choice([None, "t1", "t2"]),
                                 rc=rnd.choice(["0", "0", "0", "1"]), cards=rnd.choice([0.0, 1.0, 2.0]), est_min=rnd.choice([None, 30]),
                                 ram_peak=rnd.uniform(1, 9), vram_peak=rnd.uniform(1, 20), gpu=rnd.choice([None, "A100"]), host=host))
        return out

    def fresh(self):
        """不带缓存整份读一遍：增量的结果要与它一样。"""
        return list(self.m.load_hist({}))

    def test_append_parses_only_new_rows(self):
        M, C = self.m, self.m.common
        now = time.time()
        for i, h in enumerate(("h0", "h1", "h2")):
            self.hosts.usage(h, sorted(self.rows(2000, h, now - 3600, i), key=lambda r: r["t1"]))
        cache = {}
        hr = M.load_hist(cache)
        self.assertEqual(len(hr), 6000)
        ix = M.hist_index(hr)
        self.assertIsNone(M.load_hist(cache))                                        # 没变不读
        base, v, uid = hr.base, hr.v, ix.uid
        seen = []
        orig = C._P.scan_jsonl

        def spy(*a, **k):
            r = orig(*a, **k)
            seen.append(len(r[2] or ()))
            return r
        late = usage_row("b_1_s0", "pb", now - 3 * 86400 - 600, now - 3 * 86400, root="/r/pb", cards=1.0, est_min=30, host="h1")   # 结束得比末尾早：插在中间
        with mock.patch.object(C._P, "scan_jsonl", spy), mock.patch.object(M.HistIndex, "__init__", side_effect=AssertionError("不该整份重建")):
            self.hosts.usage("h1", [late])
            self.assertIs(M.load_hist(cache), hr)
            self.assertIs(M.hist_index(hr), ix)
        self.assertEqual(seen, [1])                                                   # 只解析新加的那一行，不随历史总量
        self.assertEqual((hr.base, hr.v, ix.uid), (base, v + 1, uid))
        self.assertEqual([(h["host"], h["name"], h["t1"]) for h in hr], [(h["host"], h["name"], h["t1"]) for h in self.fresh()])
        self.assertEqual(ix.kv.get(C.hist_key(late, "name")), hr.v)
        fresh_ix = M.HistIndex(self.fresh())
        for k, v_ in fresh_ix.by.items():
            self.assertEqual([(h["host"], h["t1"]) for h in ix.rows(k)], [(h["host"], h["t1"]) for h in v_])

    def test_rewrite_rotate_and_partial_line(self):
        M = self.m
        now = time.time()
        self.hosts.usage("h0", self.rows(5, "h0", now))
        f = self.hosts.home / "hosts" / "h0" / "usage.jsonl"
        cache = {}
        hr = M.load_hist(cache)
        b0 = hr.base
        with open(f, "a") as fh:                                                      # 写到一半的行：不读、偏移不越过它
            fh.write(json.dumps(usage_row("x_s1", "pa", now - 60, now - 30))[:40])
        self.assertIsNone(M.load_hist(cache) and None)
        self.assertEqual(len(hr), 5)
        with open(f, "a") as fh:
            fh.write(json.dumps(usage_row("x_s1", "pa", now - 60, now - 30))[40:] + "\n")
        M.load_hist(cache)
        self.assertEqual((len(hr), hr.base), (6, b0))
        rows = [json.loads(x) for x in f.read_text().splitlines()][:3]                # 原地改写（同一 inode）：已读部分变了，整份重读
        f.write_text("".join(json.dumps(dict(r, name="z_s9")) + "\n" for r in rows) + json.dumps(usage_row("y_s2", "pa", now - 9, now - 1)) * 3 + "\n")
        M.load_hist(cache)
        self.assertEqual((len(hr), hr.base), (3, b0 + 1))
        self.assertEqual({h["name"] for h in hr}, {"z_s9"})
        tmp = f.with_name("usage.tmp")                                                # 整理后换文件（新 inode）
        tmp.write_text(json.dumps(usage_row("w_s1", "pc", now - 9, now - 1)) + "\n")
        os.replace(tmp, f)
        M.load_hist(cache)
        self.assertEqual(([h["name"] for h in hr], hr.base), (["w_s1"], b0 + 2))

    def test_worker_incremental_matches_full(self):
        """份额（DecayAcc）、依赖完成表与估计/时长：一行一行追加之后与新起一个 worker（整份读）的一样；别的项目的新行不让本机的估时缓存失效。"""
        now = time.time()
        self.hosts.usage("h0", sorted(self.rows(400, "h0", now - 600, 1), key=lambda r: r["t1"]))
        qs = self.hosts.queues({"q": ["a_1_s0|true   # est_min=30", "b_2_s1|true   # tag=t1 vram=3"]}, "pa")
        w = self.w
        w.reload_hist()
        pol = {"hl": 12 * 3600, "cap": 0, "w": {}}
        w.queue_durs(qs)
        k0 = w.durs_key
        self.hosts.usage("h0", [usage_row("c_0_s1", "pc", now - 900, now - 300, root="/r/pc", cards=1.0, est_min=30, host="h0")])   # 别的项目（新主机的文件头一次出现才整份重排）
        w.reload_hist()
        w.queue_durs(qs)
        self.assertEqual(w.durs_key, k0)                                              # 不重算、推演不因它重推
        for i, r in enumerate(self.rows(30, "h0", now - 60, 7)):
            self.hosts.usage("h0", [dict(r, t1=now - 100 + i, t0=now - 2000 + i)])
            w.reload_hist()
            w.share(now, pol)
            w.dep_state(qs, now)
            w.queue_durs(qs)
        self.hosts.usage("h0", [usage_row("a_1_s3", "pa", now - 1800, now - 50, root=str(qs[0]["root"]), queue="jobs/q.txt", est_min=30, rc="0", ram_peak=2.0)])
        w.reload_hist()
        w.queue_durs(qs)
        self.assertNotEqual(w.durs_key, k0)                                           # 同类有新行：重算
        x = self.hosts.worker("t2")
        self.assertEqual(w.hist_last(), x.hist_last())
        a, b = w.share(now, pol), x.share(now, pol)
        self.assertEqual(sorted(a), sorted(b))
        for p in a:
            self.assertAlmostEqual(a[p], b[p], places=9)
        x.queue_durs(qs)
        self.assertEqual((w.durs, w.qest), (x.durs, x.qest))

    def test_running_job_deps_in_durs_key(self):
        """在跑的单元申请不在任何清单里：它同类的新行也要让缓存键变（推演重推，run_end 跟着变）。"""
        now = time.time()
        self.hosts.usage("h0", sorted(self.rows(50, "h0", now - 600, 2), key=lambda r: r["t1"]))
        w = self.w
        w.reload_hist()
        w.running["s1"] = {"key": "s1", "kind": "slot", "name": "u_1_s9", "project": "pz", "t0": now - 600, "gpus": [], "use": {}, "est_min": 30, "tag": None}
        w.queue_durs([])
        k0 = w.durs_key
        self.hosts.usage("h0", [usage_row("u_1_s3", "pz", now - 3000, now - 60, est_min=30, rc="0")])
        w.reload_hist()
        w.queue_durs([])
        self.assertNotEqual(w.durs_key, k0)

    def test_waiting_unit_request_replans(self):
        """等着的单元申请不在清单里：同类有新行、它的预计时长变了，推演当轮重推（不等 FORECAST_EVERY）。"""
        now = time.time()
        self.hosts.usage("h0", [usage_row("u_s1", "p", now - 1200, now - 600, est_min=10, rc="0")])
        w = self.w
        w.reload_hist()
        r = self.req(name="u_s2", est_min=10)
        w.forecast([], [r], {}, now, self.m.POLICY)
        k0 = w.plan_key
        self.hosts.usage("h0", [usage_row("u_s3", "p", now - 4500, now - 300, est_min=10, rc="0")])
        w.reload_hist()
        r = self.req(name="u_s2", est_min=10)
        w.forecast([], [r], {}, now + 1, self.m.POLICY)
        self.assertNotEqual(w.plan_key, k0)

    def test_decay_acc_window(self):
        """30 天窗口：worker 一直开着，累计进去的行滑出窗口后不再计（与整份重算时的过滤一样）。"""
        import random
        M = self.m
        rnd = random.Random(5)
        hl, now, win = 720 * 3600.0, 1.7e9, 30 * 86400
        rows = []
        for _ in range(200):
            b = now - rnd.uniform(-200, 35 * 86400)
            rows.append((rnd.choice(["pa", "pb", "pc", "pd"]), rnd.choice([1, 2]), b - rnd.uniform(60, 86400), b))
        acc = M.DecayAcc(hl, now, win)
        for r in rows:
            acc.add(*r, now)
        for t in (now, now + 2 * 86400, now + 20 * 86400, now + 40 * 86400):
            want, got = M.usage([r for r in rows if r[3] > t - win], t, hl), acc.value(t)
            self.assertEqual(sorted(want), sorted(got))
            for p in want:
                self.assertAlmostEqual(got[p], want[p], delta=1e-7 * max(1.0, want[p]))

    def test_decay_acc_matches_usage(self):
        import random
        M = self.m
        rnd = random.Random(3)
        hl, now = 3600.0, 1.7e9
        rows = []
        for _ in range(300):
            b = now - rnd.uniform(-300, 20 * 86400)
            rows.append((rnd.choice(["pa", "pb", "pc"]), rnd.choice([0.5, 1, 2]), b - rnd.uniform(-60, 7200), b))
        acc = M.DecayAcc(hl, now - 30 * 86400)
        for r in rows:
            acc.add(*r, now)
        for t in (now, now + 3600, now + 60 * hl):                                    # 最后一个挪过参考时刻
            want, got = M.usage(rows, t, hl), acc.value(t)
            self.assertEqual(sorted(want), sorted(got))
            for p in want:
                self.assertAlmostEqual(got[p], want[p], delta=1e-9 * max(1.0, want[p]))


class DurationTest(unittest.TestCase):
    """任务要跑多久（duration）：同类的 实际/估时、借来的比值（同 tag › 同前缀 › 同一清单 › 本项目，中位数）、清单估时；各主机的历史一起看；写进状态给看板。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name).resolve()
        self.m = worker_module(self.d)

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def rec(name, mins, est=None, **kw):
        return dict({"name": name, "project": "bp", "rc": "0", "min": mins, "est_min": est, "ram_peak": 1.0, "t1": 1794412800}, **kw)

    def dur(self, hist, name, est=None, **kw):
        return self.m.duration(hist, {"name": name, "project": "bp", "est_min": est}, **kw)

    def test_rules(self):
        # 构造历史估时与实际耗时：bert 估 160 实际约 125，vit 估 400 实际约 245，两个探针估 20、5 实际 1 分钟
        hist = [self.rec("p1_sst2_bert_clean_s42", 122.0, 160), self.rec("p1_sst2_bert_clean_s43", 127.0, 160),
                self.rec("p1_cifar_vit_clean_s42", 247.0, 400), self.rec("p1_cifar_vit_clean_s43", 241.0, 400),
                self.rec("p1_probe_abpc_b128", 0.8, 20), self.rec("p1_probe_abpc_b128_full", 1.0, 5)]
        d = self.dur(hist, "p1_sst2_bert_clean_s44", 160)
        self.assertAlmostEqual(d["min"], 124.5, delta=0.1)                     # 同类 实际/估时 中位数，不被探针与 vit 拉低
        self.assertIn("同类近 2 次 实际/估时", d["src"])
        self.assertEqual((d["cls"], d["same"]), ("p1_sst2_bert_clean", True))                  # same：同类历史给的（读写拥塞嫌疑只认它）
        d = self.dur(hist, "p1_cifar_vit_wu_s42", 420)                         # 新类型：借同前缀 p1_ 的比值，取中位数（#113）；两个探针估时偏了 5 倍以上，不借（#134）
        self.assertFalse(d["same"])
        self.assertEqual((d["k"], d["src"]), (0.69, "同前缀 p1_ 近 4 个 实际/估时 ×0.69"))
        self.assertEqual(self.m.duration(hist, {"name": "p1_sst2_bert_clean_s44", "project": "a1", "est_min": 30})["src"], "清单估时")   # 别的项目的记录不看
        self.assertIsNone(self.dur(hist, "p1_new"))                            # 没估时、没同类
        hist.append(self.rec("p1_hold_s42", 30.0, 900))
        self.assertEqual(self.dur(hist, "p1_hold_s43", 900), {"min": 900, "src": "清单估时", "k": None, "cls": "p1_hold", "same": False,
                                                              "cut": 1080.0, "cut_src": "900 × 余量 1.2"})   # 占位任务：不看同类、不折算
        self.assertIsNone(self.dur(hist, "p1_hold_s43"))
        self.assertEqual(self.dur(hist, "p1_cifar_vit_clean_s44")["min"], 244.0)   # 没写估时：同类实际用时中位数

    def test_fallback_tiers(self):
        # #113：没有同名历史时依次借 同 tag › 同名字前缀 › 同一清单 › 本项目 的 实际/估时（各取中位数、至少 2 条），不被要跑几小时的长任务主导
        R = "/data/bp"
        hist = [self.rec("exp_m1_s1", 10.0, 25, tag="proj-b", root=R, queue="q1"), self.rec("exp_m2_s1", 12.5, 25, tag="proj-b", root=R, queue="q1"),
                self.rec("exp_m3_s1", 15.0, 25, tag="proj-b", root=R, queue="q1"),                          # 同 tag：0.4、0.5、0.6
                self.rec("exp_n1_s1", 20.0, 25, root=R, queue="q2"), self.rec("exp_n2_s1", 22.5, 25, root=R, queue="q2"),   # 同前缀 exp_ 另两条：0.8、0.9
                self.rec("z_a1", 30.0, 25, root=R, queue="q2"), self.rec("z_a2", 35.0, 25, root=R, queue="q2"),           # 同清单 q2 另两条：1.2、1.4
                self.rec("big_s1", 900.0, 300, root=R, queue="q3"), self.rec("big_s2", 900.0, 300, root=R, queue="q3"),   # 长训练：×3
                self.rec("solo_a1", 50.0, 25, tag="solo", root=R, queue="q3")]                                          # 同 tag 只有 1 条：×2
        dur = lambda name, **kw: self.m.duration(hist, dict({"name": name, "project": "bp", "est_min": 25}, **kw))   # noqa: E731
        d = dur("exp_m4_s1", tag="proj-b", root=R, queue="q1")
        self.assertEqual((d["min"], d["src"], d["k"], d["same"]), (12.5, "同 tag proj-b 近 3 个 实际/估时 ×0.50", 0.5, False))
        d = dur("exp_k1_s1", root=R, queue="q9")
        self.assertEqual((d["min"], d["src"]), (15.0, "同前缀 exp_ 近 5 个 实际/估时 ×0.60"))
        d = dur("y_k1", root=R, queue="q2")
        self.assertEqual((round(d["min"], 6), d["src"]), (26.25, "同一清单近 4 个 实际/估时 ×1.05"))
        d = dur("y_k1", tag="solo", root=R, queue="q9")                     # 同 tag 只有 1 条不够，前缀、清单都没有：本项目的中位数，不按时长加权（加权是 ×2.0）
        self.assertEqual((round(d["min"], 6), d["src"]), (25 * 1.05, "本项目近 10 个 实际/估时 ×1.05"))
        self.assertIsNone(dur("exp_m4_s1", tag="proj-b", root=R, queue="q1", est_min=None))   # 没写估时：借来的比例不给时长
        self.assertEqual(self.m.duration(hist, {"name": "exp_m4_s1", "project": "a1", "est_min": 25, "tag": "proj-b"})["src"], "清单估时")   # 别的项目的不借
        # #139：实际/估时 不在 [1/3, 3] 的，几个不同的同类都这么偏（一贯偏差）时照借；只有一个同类偏（#134 一次写错）不借
        lo = [self.rec("p_%d" % i, 1.0, 30, tag="probe") for i in range(3)]   # 三个不同的探针都 ×1/30
        self.assertEqual(self.m.duration(lo, {"name": "q_1", "project": "bp", "est_min": 30, "tag": "probe"})["src"], "同 tag probe 近 3 个 实际/估时 ×0.03")
        one = [self.rec("p_s%d" % i, 1.0, 30, tag="probe") for i in range(3)]   # 同一类（p）跑了三次
        self.assertEqual(self.m.duration(one, {"name": "q_1", "project": "bp", "est_min": 30, "tag": "probe"})["src"], "清单估时")
        one.append(self.rec("r_1", 10.0, 30, tag="probe"))                     # 边界 1/3 本身算可信，只有它一条：不够 2 条
        self.assertEqual(self.m.duration(one, {"name": "q_1", "project": "bp", "est_min": 30, "tag": "probe"})["src"], "清单估时")
        one.append(self.rec("r_2", 90.0, 30, tag="probe"))                     # 另一端 ×3 也算
        self.assertEqual(self.m.duration(one, {"name": "q_1", "project": "bp", "est_min": 30, "tag": "probe"})["k"], round((1 / 3 + 3) / 2, 3))

    def test_wrong_est_does_not_inflate(self):
        # #134：同类早先误写 est_min=3、实际 28–53 分钟（×11）；之后改成 35 并换了新 tag：以前按 ×11.33 估成 397 分钟（约定归还前一直不放）
        hist = [self.rec("exp_x_s1", 28.0, 3, tag="old"), self.rec("exp_x_s2", 34.0, 3, tag="old"), self.rec("exp_x_s3", 53.0, 3, tag="old")]
        d = self.dur(hist, "exp_x_s0", 35)
        self.assertEqual((d["min"], d["src"], d["k"], d["same"]),
                         (34.0, "同类近 3 次实际用时（当时估时与实际差 ×11.3，不按比值折算）", round(34 / 35, 3), True))
        self.assertAlmostEqual(self.dur(hist, "exp_x_s0", 3)["min"], 34.0)           # 估时没改（还是 3）：同估时的比值，照旧 = 实际
        hist.append(self.rec("exp_x_s4", 42.0, 35, tag="new"))                       # 按新估时跑完一次：以估时相同的为准
        d = self.dur(hist, "exp_x_s0", 35)
        self.assertEqual((round(d["min"], 6), d["src"]), (42.0, "同类近 1 次 实际/估时 ×1.20"))
        # 估时改了、但旧的比值可信（任务确实变大，估时跟着改）：照旧按比值折算改过的估时
        grow = [self.rec("g_s1", 50.0, 40), self.rec("g_s2", 60.0, 40)]
        self.assertEqual(self.dur(grow, "g_s3", 80)["src"], "同类近 2 次 实际/估时 ×1.38")
        # 写错的那几条也不借给同前缀、同 tag 的别的名字（以前同前缀 exp_ ×3.00 → 105 分钟）
        d = self.dur(hist[:3], "exp_y_s0", 35)
        self.assertEqual((d["min"], d["src"]), (35, "清单估时"))
        d = self.m.duration(hist[:3] + [self.rec("exp_z_s1", 20.0, 25), self.rec("exp_z_s2", 30.0, 25)], {"name": "exp_y_s0", "project": "bp", "est_min": 35, "tag": "old"})
        self.assertEqual(d["src"], "同前缀 exp_ 近 2 个 实际/估时 ×1.00")         # 同 tag 只有写错的：跳到同前缀里可信的

    def test_list_rows_pass_tag_and_list(self):
        # #113：清单任务经 Worker.dur_k 算时长，要把清单行的 tag 与所在清单传进 duration；别的主机的同 tag 记录一样借（多主机）
        h = Hosts(self.d / "hosts")
        try:
            qs = h.queues({"bp": ["exp_m4_s1|true   # tag=proj-b est_min=25", "y_k1|true   # est_min=25"]})
            root = qs[0]["root"]
            h.usage("29", [self.rec("exp_m1_s1", 10.0, 25, tag="proj-b"), self.rec("exp_m2_s1", 15.0, 25, tag="proj-b"),
                           self.rec("big_s1", 600.0, 200, root=root, queue="jobs/q.txt"), self.rec("big_s2", 600.0, 200, root=root, queue="jobs/q.txt")])
            w = h.worker("t")
            w.queue_durs(qs)
            self.assertEqual((w.durs["bp"]["exp_m4_s1"]["min"], w.durs["bp"]["exp_m4_s1"]["src"]), (12.5, "同 tag proj-b 近 2 个 实际/估时 ×0.50"))
            self.assertEqual(w.durs["bp"]["y_k1"]["src"], "同一清单近 2 个 实际/估时 ×3.00")
            self.assertEqual(w.req_dur({"key": "bp", "kind": "queue", "name": "exp_m4_s1"}), 12.5)    # 截止前的准入取的同一份
            j = {"name": "exp_m4_s1", "project": "bp", "est_min": 25.0, "tag": "proj-b", "q": qs[0], "kind": "queue", "t0": h.now(), "gpus": []}
            self.assertEqual(w.req_dur(j, 1), 12.5)                                                  # 运行中任务（run_end 传 k）：清单从 j["q"] 取
        finally:
            h.close()

    def test_wrong_est_across_hosts_and_deadline_why(self):
        # #134 多主机：写错估时的那几条记在别的主机（29），借来的主机（t）上改对估时的行按同类实际用时估；约定归还前跑不完的原因写明依据
        h = Hosts(self.d / "hosts")
        try:
            qs = h.queues({"bp": ["exp_x_s0|true   # tag=new est_min=35", "exp_y_s0|true   # tag=new est_min=35"]})
            h.usage("29", [self.rec("exp_x_s1", 28.0, 3, tag="old"), self.rec("exp_x_s2", 34.0, 3, tag="old"), self.rec("exp_x_s3", 53.0, 3, tag="old")])
            w = h.worker("t")
            w.queue_durs(qs)
            self.assertEqual((w.durs["bp"]["exp_x_s0"]["min"], w.durs["bp"]["exp_y_s0"]["src"]), (34.0, "清单估时"))
            w.ovr = [{"kind": "deadline", "target": "borrow", "at": time.time() + 30 * 60}]
            r = {"key": "bp", "kind": "queue", "name": "exp_x_s0", "project": "bp"}
            why = w.override_hit(r)[1]
            # 截止按同类近 3 次里最长的 53 分钟（中间值 34 × 1.2 = 41 盖不住，#139）
            self.assertTrue(why.endswith("前跑不完（估 53 分钟 = 同类近 3 次里最长的（中间值 34）；同类近 3 次实际用时（当时估时与实际差 ×11.3，不按比值折算））"), why)
            w.ovr[0]["at"] = time.time() + 55 * 60
            self.assertIsNone(w.override_hit(r))                                 # 以前估 397 × 1.2 分钟，一直挡着
        finally:
            h.close()

    def test_filters(self):
        hist = [self.rec("x_s1", 100.0, 100), self.rec("x_s2", 50.0, 100, gpu="V100"),        # 别的型号不认
                self.rec("x_s3", 200.0, 100, with_gpu=["y_s1"]),                              # 和别的任务同卡、不知道并行几条（旧行）：有知道的就不用
                self.rec("x_s4", 10.0, 100, requeued=True), self.rec("x_s5", 30.0, 100, rc="143")]   # 停下重排、失败的不算
        d = self.dur(hist, "x_s9", 100, model="NVIDIA RTX A6000")
        self.assertEqual((d["min"], d["src"]), (100.0, "同类近 1 次 实际/估时 ×1.00"))

    def test_by_concurrency(self):
        # #67：同类挤着跑与单跑差得多时，按预计的同卡并行数挑记录：k=1 取单跑的，k=6 取并行约 6 条的；旧行没有 conc：同卡没别的任务当 1，其余不知道、排最后
        hist = [self.rec("v_s1", 20.0, 30, conc=1.0), self.rec("v_s2", 21.0, 30, with_gpu=[]),
                self.rec("v_s3", 60.0, 30, conc=6.0), self.rec("v_s4", 64.0, 30, conc=5.4), self.rec("v_s5", 90.0, 30, with_gpu=["w_s1"])]
        self.assertAlmostEqual(self.dur(hist, "v_s9", 30)["min"], 20.5)
        d = self.dur(hist, "v_s9", 30, k=6)
        self.assertEqual((round(d["min"], 6), d["src"]), (62.0, "同类近 2 次（同卡并行约 5.7 条） 实际/估时 ×2.07"))
        self.assertEqual(self.dur(hist, "v_s9", k=6)["src"], "同类近 2 次（同卡并行约 5.7 条）实际用时")
        old = [self.rec("v_s5", 90.0, 30, with_gpu=["w_s1"]), self.rec("v_s6", 80.0, 30, with_gpu=["w_s2"])]   # 都不知道并行数：取最新的几条
        self.assertEqual(self.dur(old, "v_s9", k=3)["min"], 85.0)
        # 项目比值同样按并行数挑：新类在挤着跑的项目里，按挤着跑的比值折算
        d = self.dur(hist + [self.rec("u_s1", 10.0, 30, conc=1.0), self.rec("u_s2", 10.0, 30, conc=1.0)], "new_s1", 90, k=6)
        self.assertEqual(d["k"], round((60 + 64) / 60, 3))

    def test_running_siblings_by_progress(self):
        # #67：新类（sm_vit）没有跑完的同类，清单写 90 分钟；在跑的同类按日志进度估约 300 分钟：排队的按它估，不按清单估时，也不按项目比值
        hist = [self.rec("u_s1", 10.0, 30), self.rec("u_s2", 10.0, 30)]
        d = self.dur(hist, "vit_s43", 90, run=[300, 310])
        self.assertEqual((d["min"], d["src"], d["same"]), (305.0, "同类在跑的 2 个按进度估", False))
        hist.append(self.rec("vit_s41", 280.0, 90))                     # 同类有跑完的：回到同类历史
        self.assertIn("同类近 1 次", self.dur(hist, "vit_s43", 90, run=[300])["src"])
        w = self.m.Worker("t")                                                # Worker：在跑的同类按 eta.json（开跑后写的）算总长，排队的同类按它，在跑的自己不算
        now = time.time()
        w.running = {"a": {"key": "a", "name": "vit_s42", "project": "bp", "t0": now - 9000, "gpus": ["G"]},
                     "b": {"key": "b", "name": "hold_x", "project": "bp", "t0": now - 60, "gpus": []}}
        w.eta, w.eta_prog, w.eta_t = {"bp|vit_s42": now + 9000, "bp|hold_x": now + 60}, {"bp|vit_s42", "bp|hold_x"}, now - 30
        self.assertEqual(w.run_tot(), {("bp", "vit"): [("vit_s42", 300)]})
        root = self.d / "bp"
        (root / "jobs").mkdir(parents=True)
        (root / "jobs" / "q.txt").write_text("vit_s42|true   # est_min=90\nvit_s44|true   # est_min=90\n")
        q = self.m.load_queue({"_slug": "k", "root": str(root), "jobs": "jobs/q.txt", "project": "bp"})
        w.queue_durs([q])
        self.assertEqual(w.durs["k"]["vit_s44"]["src"], "同类在跑的 1 个按进度估")
        self.assertEqual(w.durs["k"]["vit_s44"]["min"], 300)
        self.assertEqual(w.durs["k"]["vit_s42"]["src"], "清单估时")      # 在跑的自己：不拿自己的进度估自己

    def test_eta_prog_filters_run_tot_and_fit(self):
        # #149：eta.json 的 prog 标记真正按进度外推的任务；无进度在跑任务不进 run_tot（落回借比值/清单估时），但 jobs 仍给 run_end 用
        w = self.m.Worker("t")
        now = time.time()
        w.hist = [self.rec("u_s1", 20.0, 10), self.rec("u_s2", 20.0, 10)]          # 本项目比值 ×2.00
        w.running = {"a": {"key": "a", "name": "vit_s42", "project": "bp", "t0": now - 600, "est_min": 90, "gpus": ["G"]}}
        root = self.d / "bp2"
        (root / "jobs").mkdir(parents=True)
        (root / "jobs" / "q.txt").write_text("vit_s42|true   # est_min=90\nvit_s44|true   # est_min=90\n")
        q = self.m.load_queue({"_slug": "k", "root": str(root), "jobs": "jobs/q.txt", "project": "bp"})

        # 看板写了 jobs 但 prog 为空（在跑的还没出进度）：不进 run_tot，排队同类落回本项目借比值（180），run_end 仍用 jobs
        Path(w.p.eta).parent.mkdir(parents=True, exist_ok=True)
        Path(w.p.eta).write_text(json.dumps({"t": now - 10, "jobs": {"bp|vit_s42": now + 4800}, "prog": []}))
        w.load_eta()
        self.assertEqual(w.eta_prog, set())
        self.assertEqual(w.run_tot(), {})
        self.assertAlmostEqual(w.run_end(w.running["a"], now), now + 4800, delta=1)
        w.queue_durs([q])
        self.assertEqual((w.durs["k"]["vit_s44"]["min"], w.durs["k"]["vit_s44"]["src"]), (180.0, "本项目近 2 个 实际/估时 ×2.00"))

        # fit 同口径：prog 为空时不进 runs，有 prog 时才算按进度估
        fh = object.__new__(self.m.FitHost)
        fh.st = {"running": [{"name": "vit_s42", "project": "bp", "t0": now - 600, "use": {"sus_s": 120.0}}]}
        fh.eta = {"t": now - 10, "jobs": {"bp|vit_s42": now + 17400}, "prog": []}
        self.assertEqual(fh.runs({"project": "bp", "name": "vit_s44"}), [])
        fh.eta["prog"] = ["bp|vit_s42"]
        self.assertEqual(fh.runs({"project": "bp", "name": "vit_s44"}), [298])     # (18000 - 120) / 60 = 298

        # 看板把任务放进 prog 后：run_tot 采纳，排队同类走“按进度估”
        Path(w.p.eta).write_text(json.dumps({"t": now - 5, "jobs": {"bp|vit_s42": now + 17400}, "prog": ["bp|vit_s42"]}))
        w.eta_m = None
        w.load_eta()
        self.assertEqual(w.run_tot(), {("bp", "vit"): [("vit_s42", 300)]})
        w.queue_durs([q])
        self.assertEqual((w.durs["k"]["vit_s44"]["min"], w.durs["k"]["vit_s44"]["src"]), (300.0, "同类在跑的 1 个按进度估"))

        # 不含 prog 字段的旧 eta.json：不留旧版兼容回退，视作无按进度外推（落回借比值/清单估时，避免估时回声）
        Path(w.p.eta).write_text(json.dumps({"t": now - 2, "jobs": {"bp|vit_s42": now + 17400}}))
        w.eta_m = None
        w.load_eta()
        self.assertEqual(w.eta_prog, set())
        self.assertEqual(w.run_tot(), {})
        fh.eta = {"t": now - 2, "jobs": {"bp|vit_s42": now + 17400}}
        self.assertEqual(fh.runs({"project": "bp", "name": "vit_s44"}), [])

    def test_concurrency_by_ratio(self):
        # #138：以前容差是“最接近的差 + 1”，单跑（conc 1）与两条挤一张卡（conc 2）落在一档，k=1、2、4 都给 120；按比例的差 |c − k| / k 分开
        hist = [self.rec("a_s%d" % i, 60.0, 60, conc=1.0) for i in range(3)] + [self.rec("a_s%d" % (i + 3), 120.0, 60, conc=2.0) for i in range(3)]
        self.assertEqual([self.dur(hist, "a_s9", 60, k=k)["min"] for k in (1, 2, 4)], [60.0, 120.0, 120.0])
        self.assertEqual(self.dur(hist + [self.rec("a_s7", 70.0, 60, conc=1.2)], "a_s9", 60)["min"], 60.0)   # 按时间加权的 1.2 仍算单跑那一档
        # 只有 1 条对得上：同类用它（不被更多挤着跑的淹掉）；借比值的各档至少 2 条，放宽到第 2 近的
        one = [self.rec("a_s1", 60.0, 60, conc=1.0)] + [self.rec("a_s%d" % i, 120.0, 60, conc=2.0) for i in range(2, 6)]
        self.assertEqual(self.dur(one, "a_s9", 60)["min"], 60.0)
        self.assertEqual(self.dur(one, "b_s9", 60)["src"], "本项目近 5 个 实际/估时 ×2.00")
        self.assertEqual(self.m.near(one, 1, 5, 2), one)

    def test_consistent_bias_borrowed(self):
        # #139：本项目 20 条不同类的任务都是估 30、实际 120（×4）：新名字以前按清单估时 30（绝对区间 [1/3, 3] 把一贯的偏差当写错）；×2.67 时反倒给 80
        hist = [self.rec("c%d_x" % i, 120.0, 30) for i in range(20)]
        d = self.dur(hist, "new_x", 30)
        self.assertEqual((d["min"], d["src"], d["cut"]), (120.0, "本项目近 20 个 实际/估时 ×4.00", 144.0))
        # 夹着一个离群的（×40，写错）：离中位数 3 倍以上，不借
        d = self.dur(hist[:5] + [self.rec("w_x", 1200.0, 30)], "new_x", 30)
        self.assertEqual(d["src"], "本项目近 5 个 实际/估时 ×4.00")

    def test_other_model_ratio(self):
        # #139：同类在 A 型号上 5 次都 200 分钟（估 60），在 B 型号上以前按清单估时 60（4 小时的约定截止前照放）。
        # 借别的型号上同类的 实际/估时（速度不同，只借比值），截止按 × 1.5；同型号别的名字的比值排在它后面
        hist = [self.rec("b_s%d" % i, 200.0, 60, gpu="A") for i in range(5)] + [self.rec("u_%d" % i, 30.0, 30, gpu="B") for i in range(3)]
        d = self.dur(hist, "b_s9", 60, model="B")
        self.assertEqual((round(d["min"], 6), d["src"], d["same"]), (200.0, "别的型号 A 上同类近 5 次 实际/估时 ×3.33", False))
        self.assertEqual((round(d["cut"], 6), d["cut_src"]), (300.0, "200 × 余量 1.5"))
        self.assertIsNone(self.dur(hist, "b_s9", model="B"))                    # 没写估时：别的型号的实际用时不直接用
        self.assertEqual(self.dur(hist, "z_1", 60, model="B")["src"], "本项目近 3 个 实际/估时 ×1.00")   # 别的名字：同型号的比值优先
        two = hist[:5] + [self.rec("c_s%d" % i, 200.0, 60, gpu="A") for i in range(3)]   # 别的名字、同型号没有：借别的型号的（偏 3 倍以上，要两个同类都这么偏）
        d = self.dur(two, "z_1", 60, model="B")
        self.assertEqual((round(d["min"], 6), d["src"], round(d["cut"], 6)), (200.0, "别的型号 A 上本项目近 8 个 实际/估时 ×3.33", 300.0))
        self.assertEqual(self.dur(hist[:5], "z_1", 60, model="B")["src"], "清单估时")
        self.assertEqual(self.dur(hist, "b_s9", 60, model="A")["src"], "同类近 5 次 实际/估时 ×3.33")    # 同型号的照旧

    def test_deadline_cut(self):
        # #139：截止用的时长 = max(中间值 × 1.2, 同类挑出的那几次里最长的)；只有清单估时 × 1.5。
        # 同类 5 次 [50, 55, 60, 80, 90]：以前截止按 60 × 1.2 = 72 判，5 次里 2 次超过它
        hist = [self.rec("d_s%d" % i, float(x), 60) for i, x in enumerate([50, 55, 60, 80, 90])]
        d = self.dur(hist, "d_s9", 60)
        self.assertEqual((d["min"], d["cut"], d["cut_src"]), (60.0, 90.0, "同类近 5 次里最长的（中间值 60）"))
        d = self.dur(hist, "d_s9")                                               # 没写估时：同类实际用时，最长的同样
        self.assertEqual((d["min"], d["cut"]), (60.0, 90.0))
        d = self.dur(hist[:1] * 3, "d_s9", 60)                                   # 波动小：中间值 × 1.2
        self.assertEqual((d["cut"], d["cut_src"]), (60.0, "50 × 余量 1.2"))
        d = self.dur([], "e_1", 40)
        self.assertEqual((d["min"], d["cut"], d["cut_src"]), (40, 60.0, "40 × 余量 1.5"))
        d = self.dur([], "e_1", 40, run=[100, 130])                             # 在跑同类按进度估的：同样与最长的取大
        self.assertEqual((d["min"], d["cut"]), (115.0, 138.0))
        d = self.dur([], "e_1", 40, run=[100, 160])
        self.assertEqual((d["cut"], d["cut_src"]), (160, "同类在跑的 2 个里最长的（中间值 130）"))

    def test_borrowed_deadline_other_model(self):
        # #139 多主机：同类在 29（A 型号）上跑过 5 次 200 分钟（估 60）；借来的主机 t 是 B 型号，约定归还在 4 小时后。
        # 以前 t 上按清单估时 60 × 1.2 放行、实际约 200 分钟跑不完；现在截止按 200 × 1.5 = 300 分钟，不放，原因写明依据
        h = Hosts(self.d / "hosts")
        try:
            qs = h.queues({"bp": ["b_s9|true   # est_min=60"]})
            h.usage("29", [self.rec("b_s%d" % i, 200.0, 60, gpu="A") for i in range(5)])
            w = h.worker("t")
            w.info = {"gpus": [{"i": 0, "uuid": "G0", "name": "B"}]}
            w.queue_durs(qs)
            self.assertEqual(w.durs["bp"]["b_s9"]["src"], "别的型号 A 上同类近 5 次 实际/估时 ×3.33")
            w.ovr = [{"kind": "deadline", "target": "borrow", "at": time.time() + 240 * 60}]
            r = {"key": "bp", "kind": "queue", "name": "b_s9", "project": "bp"}
            why = w.override_hit(r)[1]
            self.assertTrue(why.endswith("前跑不完（估 300 分钟 = 200 × 余量 1.5；别的型号 A 上同类近 5 次 实际/估时 ×3.33）"), why)
            self.assertEqual(w.req_dur(r, cut=True), w.as_job(dict(r, est=self.m.estimate(w.hist, r), dur=w.req_dur(r), cut=w.req_dur(r, cut=True),
                                                                   ngpu=1, excl=None, tag=None, deps=[], deps_any=[], q=qs[0]))["cut"])   # 推演用的同一个数
            w.ovr[0]["at"] = time.time() + 310 * 60
            self.assertIsNone(w.override_hit(r))
        finally:
            h.close()

    def test_running_row_by_own_concurrency(self):
        # #138 多主机：别的主机（29）记了单跑 60 分钟（conc 1）与 4 条挤一张卡 300 分钟（conc 4）；本机卡 0 上 4 条在跑、卡 1 空着（k_now = 1）。
        # 写进状态给看板的时长：排队的按 k_now（60），运行中那一行按它自己的 k（k_of = 4 → 300），与 run_end 同一个；以前也写 60，看板 60 分钟后报已超估时
        h = Hosts(self.d / "hosts")
        try:
            qs = h.queues({"bp": ["v_s1|true   # est_min=60", "v_s2|true   # est_min=60"]})
            h.usage("29", [self.rec("v_s%d" % (10 + i), 60.0, 60, conc=1.0) for i in range(3)]
                    + [self.rec("v_s%d" % (20 + i), 300.0, 60, conc=4.0) for i in range(3)])
            w = h.worker("t")
            w.info = {"gpus": [{"i": 0, "uuid": "G0"}, {"i": 1, "uuid": "G1"}]}
            w.running = {"bp": {"key": "bp", "kind": "queue", "name": "v_s1", "project": "bp", "est_min": 60.0, "tag": None, "q": qs[0],
                                "t0": h.now() - 600, "gpus": ["G0"], "use": {"conc": 4.0}}}
            w.running.update({"o%d" % i: {"key": "o%d" % i, "kind": "slot", "name": "o_%d" % i, "project": "x", "t0": h.now(), "gpus": ["G0"]} for i in range(3)})
            self.assertEqual((w.k_now(), w.k_of(w.running["bp"])), (1, 4.0))
            w.queue_durs(qs)
            self.assertEqual((w.durs["bp"]["v_s1"]["min"], w.durs["bp"]["v_s2"]["min"]), (300.0, 60.0))
            self.assertEqual(w.run_end(w.running["bp"], h.now()), w.running["bp"]["t0"] + 300 * 60)
            w.running["bp"]["use"]["conc"] = 1.0                                  # k 变了（取整后）：缓存失效、重算
            w.queue_durs(qs)
            self.assertEqual(w.durs["bp"]["v_s1"]["min"], 60.0)
        finally:
            h.close()

    def test_running_rows_of_parallel_list_by_own_concurrency(self):
        # #138 + #147：并行清单同时跑两行（key 是 队列 key|任务名），各行写进状态的时长按各自的 k；以前按队列 key 找在跑的，两行都当排队按 k_now
        h = Hosts(self.d / "hosts")
        try:
            qs = h.queues({"bp": ["# labmon: par=3", "v_s1|true   # est_min=60", "v_s2|true   # est_min=60", "v_s3|true   # est_min=60"]})
            h.usage("29", [self.rec("v_s%d" % (10 + i), 60.0, 60, conc=1.0) for i in range(3)]
                    + [self.rec("v_s%d" % (20 + i), 300.0, 60, conc=4.0) for i in range(3)])
            w = h.worker("t")
            w.info = {"gpus": [{"i": 0, "uuid": "G0"}, {"i": 1, "uuid": "G1"}]}
            self.m.list_jobs(qs[0])
            w.running = {"bp|v_s%d" % i: {"key": "bp|v_s%d" % i, "kind": "queue", "name": "v_s%d" % i, "project": "bp", "est_min": 60.0, "tag": None, "q": qs[0],
                                          "t0": h.now() - 600, "gpus": ["G0"], "use": {"conc": 4.0}} for i in (1, 2)}
            w.running.update({"o%d" % i: {"key": "o%d" % i, "kind": "slot", "name": "o_%d" % i, "project": "x", "t0": h.now(), "gpus": ["G0"]} for i in range(2)})
            self.assertEqual(w.k_now(), 1)
            w.queue_durs(qs)
            self.assertEqual([w.durs["bp"]["v_s%d" % i]["min"] for i in (1, 2, 3)], [300.0, 300.0, 60.0])
        finally:
            h.close()

    def test_conc_across_hosts(self):
        # #67 多主机：别的主机的用量行带的 conc 一样认。29 上挤着跑（并行 6 条，60 分钟）、借来的主机上单跑（20 分钟）；
        # 本机卡上已有 5 条在跑（k_now = 6）时，排队的按挤着跑的记录估
        for host, name, mins, conc in (("29", "x_s1", 60.0, 6.0), ("borrowed", "x_s2", 20.0, 1.0)):
            f = self.d / "home" / "hosts" / host / "usage.jsonl"
            f.parent.mkdir(parents=True)
            f.write_text(json.dumps(self.rec(name, mins, conc=conc)) + "\n")
        w = self.m.Worker("borrowed")
        w.info = {"gpus": [{"i": 0, "uuid": "G"}]}
        w.running = {"r%d" % i: {"key": "r%d" % i, "name": "y_s%d" % i, "project": "bp", "t0": time.time(), "gpus": ["G"]} for i in range(5)}
        self.assertEqual(w.k_now(), 6)
        root = self.d / "bp"
        (root / "jobs").mkdir(parents=True)
        (root / "jobs" / "q.txt").write_text("x_s3|true\n")
        q = self.m.load_queue({"_slug": "k", "root": str(root), "jobs": "jobs/q.txt", "project": "bp"})
        w.queue_durs([q])
        self.assertEqual(w.durs["k"]["x_s3"]["min"], 60.0)
        w.running = {}
        w.queue_durs([q])                                                     # 卡空了：按单跑的
        self.assertEqual(w.durs["k"]["x_s3"]["min"], 20.0)

    def test_hist_across_hosts_and_status(self):
        for host, name in (("29", "x_s1"), ("borrowed", "x_s2")):
            f = self.d / "home" / "hosts" / host / "usage.jsonl"
            f.parent.mkdir(parents=True)
            f.write_text(json.dumps(self.rec(name, 60.0, 100)) + "\n")
        w = self.m.Worker("borrowed")
        self.assertEqual(sorted((h["host"], h["name"]) for h in w.hist), [("29", "x_s1"), ("borrowed", "x_s2")])
        self.assertIsNone(self.m.load_hist(w.hist_cache))                      # 文件没变不重读
        root = self.d / "bp"
        (root / "jobs").mkdir(parents=True)
        (root / "jobs" / "q.txt").write_text("x_s3|true   # est_min=100\nnoest|true\n")
        q = self.m.load_queue({"_slug": "k", "root": str(root), "jobs": "jobs/q.txt", "project": "bp"})
        w.queue_durs([q])
        self.assertEqual(w.durs["k"], {"x_s3": {"min": 60.0, "src": "同类近 2 次 实际/估时 ×0.60", "k": 0.6, "cls": "x", "same": True,
                                                "cut": 72.0, "cut_src": "60 × 余量 1.2"}})
        r = {"key": "k", "kind": "queue", "name": "x_s3"}
        self.assertEqual(w.req_dur(r, cut=True), 72.0)                       # 截止前的准入看的：清单算好的 cut = 60 × DUR_MARGIN
        self.assertFalse(self.m.fits_before(0, w.req_dur(r, cut=True), 71 * 60, 1))
        self.assertTrue(self.m.fits_before(0, w.req_dur(r), 72 * 60))       # 回填照旧：预计时长 × DUR_MARGIN

    def test_cache_sees_second_write_within_same_mtime(self):
        # #31：同一个时间戳粒度里连写两次（os.utime 把修改时刻钉回去）第二次也要读到：用量记录（load_hist）与清单（queue_durs）都按 (inode, 纳秒, 大小) 认
        f = self.d / "home" / "hosts" / "29" / "usage.jsonl"
        f.parent.mkdir(parents=True)
        f.write_text(json.dumps(self.rec("x_s1", 60.0, 100)) + "\n")
        w = self.m.Worker("t")
        ns = f.stat().st_mtime_ns
        with open(f, "a") as fh:
            fh.write(json.dumps(self.rec("x_s2", 60.0, 100)) + "\n")
        os.utime(f, ns=(ns, ns))
        self.assertEqual([h["name"] for h in self.m.load_hist(w.hist_cache)], ["x_s1", "x_s2"])
        root = self.d / "bp"
        (root / "jobs").mkdir(parents=True)
        jf = root / "jobs" / "q.txt"
        jf.write_text("a|true\n")
        q = self.m.load_queue({"_slug": "k", "root": str(root), "jobs": "jobs/q.txt", "project": "bp"})
        w.queue_durs([q])
        ns = jf.stat().st_mtime_ns
        jf.write_text("a|true\nb|true\n")
        os.utime(jf, ns=(ns, ns))
        w.queue_durs([q])
        self.assertEqual([n for n, _ in w.qlists["k"][1]], ["a", "b"])

    def test_hist_order_and_share(self):
        # 排序与份额都按 t1；没记 project 的旧行（按目录名猜的）只供估时，不进份额；30 天前的也不进
        now = int(time.time())
        f = self.d / "home" / "hosts" / "t" / "usage.jsonl"
        f.parent.mkdir(parents=True)
        rows = [self.rec("x_s2", 60.0, t0=now - 7200, t1=now - 3600, cards=1.0),
                self.rec("x_s1", 60.0, t0=now - 14400, t1=now - 10800, cards=1.0, project=None, root=str(self.d / "bp")),
                self.rec("x_s0", 60.0, t0=now - 40 * 86400, t1=now - 40 * 86400 + 3600, cards=1.0),
                self.rec("y_s0", 60.0, t0=now - 3600, t1=now - 1800, cards=0.5, project="a1")]
        f.write_text("".join(json.dumps(r) + "\n" for r in rows))
        w = self.m.Worker("t")
        self.assertEqual([h["name"] for h in w.hist], ["x_s0", "x_s1", "x_s2", "y_s0"])
        self.assertEqual(self.m.hist_key(w.hist[1], "name"), ("name", "bp", "x"))       # 估时仍按目录名归项目
        use = w.share(now, {"hl": 12 * 3600, "cap": 0, "w": {}})
        self.assertEqual(sorted(use), ["a1", "bp"])
        self.assertEqual(sorted(w.hacc.s), ["a1", "bp"])                               # 份额的累加里只有记了 project、30 天内的


if __name__ == "__main__":
    unittest.main()

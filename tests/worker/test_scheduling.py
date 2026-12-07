"""放行顺序（admit）、公平份额（share）、准入核心（place）、GPU/CPU 保底与历史峰值水印测试。"""
from __future__ import annotations

import json
import os
import signal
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

from fixtures import load_worker, usage_row  # noqa: E402
from helpers import UnitBase  # noqa: E402


class AdmitTest(UnitBase):
    """放行顺序（admit）：focus、用量 ÷ 权重、先来先跑、等满 wait_cap 的屏障与回填、排位；屏障预计何时放行（shadow）。"""

    NOW = 1_000_000.0

    def rq(self, key, project, since, dur=None, charge=0.0, kind="queue", name=None):
        return {"key": key, "kind": kind, "project": project, "name": name or key, "since": self.NOW - since, "dur": dur, "charge": charge}

    def test_order(self):
        order = []
        place = lambda r: order.append(r["key"])                                           # 都放行（返回 None）
        reqs = [self.rq("a1", "a", 100), self.rq("a2", "a", 200), self.rq("b1", "b", 50), self.rq("c1", "c", 10)]
        self.assertEqual(self.m.admit(reqs, {"c"}, self.m.POLICY, {"a": 1.0, "b": 4.0}, self.NOW, place), [])
        self.assertEqual(order, ["c1", "a2", "a1", "b1"])                                   # focus 先；a 用得少先；a 里先来的 a2 先
        order.clear()
        self.m.admit(reqs, set(), dict(self.m.POLICY, w={"b": 8.0}), {"a": 1.0, "b": 4.0}, self.NOW, place)
        self.assertEqual(order, ["c1", "b1", "a2", "a1"])                                   # 没用过的 c 先；b 的 4 ÷ 8 < a 的 1
        order.clear()
        reqs[1]["charge"] = 5.0                                                             # 放行 a2 先记 5 卡·时：a 变成 6，轮到 b1
        self.m.admit(reqs, set(), self.m.POLICY, {"a": 1.0, "b": 4.0}, self.NOW, place)
        self.assertEqual(order, ["c1", "a2", "b1", "a1"])

    def test_person_share(self):
        # 按人的份额（#23）：先比人（同一人的几个项目用量合起来），同一人的项目之间才看优先与 用量 ÷ 权重
        order = []
        place = lambda r: order.append(r["key"])
        pol = dict(self.m.POLICY, own={"a": "amy", "b": "amy", "c": "bob"})
        reqs = [self.rq("a1", "a", 100), self.rq("b1", "b", 50), self.rq("c1", "c", 10)]
        use = {"a": 1.0, "b": 1.0, "c": 1.5}                                               # amy 合计 2 > bob 1.5：按项目比 a、b 都比 c 小
        self.assertEqual(self.m.admit(reqs, set(), pol, use, self.NOW, place), [])
        self.assertEqual(order, ["c1", "a1", "b1"])                                         # bob 先；amy 的两个之间同为 1.0、先来的 a1 先
        order.clear()
        self.m.admit(reqs, {"b"}, pol, use, self.NOW, place)
        self.assertEqual(order, ["c1", "b1", "a1"])                                         # 优先只在同一人的项目之间排前，不越过 bob（维护者 2026-11-17 定）
        order.clear()
        self.m.admit(reqs, set(), dict(pol, w={"a": 4.0}), use, self.NOW, place)
        self.assertEqual(order, ["c1", "a1", "b1"])                                         # 权重只在 amy 的项目之间起作用
        order.clear()
        self.m.admit(reqs, set(), dict(pol, w={"b": 4.0}), use, self.NOW, place)
        self.assertEqual(order, ["c1", "b1", "a1"])
        order.clear()
        reqs[2]["charge"] = 1.0                                                             # c1 放行记 1 卡·时：bob 变成 2.5 > amy 2，下一个仍是 amy 的
        self.m.admit(reqs + [self.rq("c2", "c", 5)], set(), pol, use, self.NOW, place)
        self.assertEqual(order, ["c1", "a1", "b1", "c2"])
        # 排位带这人的用量；没写人员键的项目合起来算一份（旧看板、看板上没有的项目），全都没写时与按项目比一样（test_order）
        out = self.m.admit([self.rq("a1", "a", 100), self.rq("z1", "z", 1)], set(), pol, {"a": 1.0, "b": 1.0, "z": 0.5}, self.NOW, lambda r: ("放不下", False))
        self.assertEqual([(r["key"], pos["puse"]) for r, _, pos in out], [("z1", 0.5), ("a1", 2.0)])
        self.assertEqual(self.m.fair_key(self.rq("z1", "z", 1), set(), pol, {"a": 1.0, "y": 0.25, "z": 0.5})[1], 0.75)

    def test_fair_key_person_weights_and_simulate(self):
        """#455：fair_key 第一项按 person_use / pw 排序，真放行 admit 与推演 simulate 共用唯一实现，无 pw 时 100% 退化均分。"""
        pol = dict(self.m.POLICY, own={"a": "k_amy", "b": "k_amy", "c": "k_bob"}, pw={"k_amy": 2.0})
        order = []
        place = lambda r: order.append(r["key"]) and None
        reqs = [self.rq("a1", "a", 100), self.rq("b1", "b", 50), self.rq("c1", "c", 10)]
        # amy 合计 3.0 卡·时，权重 2 → 3.0/2 = 1.5；bob 2.0 卡·时，默认权重 1 → 2.0/1 = 2.0；amy 先放！
        use = {"a": 2.0, "b": 1.0, "c": 2.0}
        self.m.admit(reqs, set(), pol, use, self.NOW, place)
        self.assertEqual(order, ["b1", "a1", "c1"])
        # 权重恢复为空（默认 1.0）时，bob 2.0 < amy 3.0，bob 先放
        order.clear()
        self.m.admit(reqs, set(), dict(pol, pw={}), use, self.NOW, place)
        self.assertEqual(order, ["c1", "b1", "a1"])
        # focus 仍只在同人项目内排前，不越过加权后更低的人
        order.clear()
        self.m.admit(reqs, {"c"}, pol, use, self.NOW, place)
        self.assertEqual(order, ["b1", "a1", "c1"])
        # 排位 pos：非 1 人员权重附 pw 且 puse 反映加权有效用量（1.5），默认权重不附 pw
        out = self.m.admit([self.rq("a1", "a", 100), self.rq("c1", "c", 10)], set(), pol, use, self.NOW, lambda r: ("显存不够", True))
        self.assertEqual([r["key"] for r, _, _ in out], ["a1", "c1"])
        self.assertEqual((out[0][2]["puse"], out[0][2].get("pw")), (1.5, 2.0))
        self.assertEqual((out[1][2]["puse"], "pw" in out[1][2]), (2.0, False))
        # 非法 pw（0 / 负 / NaN / bool）安全回退 1.0 不除零
        bad_pol = dict(pol, pw={"k_amy": 0, "k_bob": -2})
        self.assertAlmostEqual(self.m.fair_key(self.rq("a1", "a", 100), set(), bad_pol, use)[1], 3.0)
        self.assertAlmostEqual(self.m.fair_key(self.rq("c1", "c", 10), set(), bad_pol, use)[1], 2.0)
        # 推演 simulate 走同一份 fair_key + pol["pw"]：单卡只能先放一个，amy(3.0/2=1.5) 先于 bob(2.0/1=2.0)
        snap = {"cards": [{"i": 0, "uuid": "GPU-0", "total": 40000.0, "free": 40000.0, "keep": 0.0, "other": 0.0, "ka": False}],
                "room": None, "margin": 8.0, "limit": None, "cpu_cap": None, "cpu_room": None,
                "jobs": [], "ext": [], "gp": [], "cpu": 0.0, "holds": {}, "tags": {}, "owner": set(),
                "who": "对方", "kept": False, "cut": None, "brief": True}
        mkq = lambda k, p, n: {"key": k, "lane": k, "kind": "queue", "project": p, "allowed": None, "par": 1, "since": self.NOW - 60,
                               "jobs": [{"key": k, "lane": k, "project": p, "name": n, "ngpu": 1, "vram": 30.0,
                               "ram": 1.0, "cpus": 1, "src": "提示值", "ram_src": "提示值", "cpu_src": "提示值", "excl": None, "tag": None,
                               "hold": False, "allowed": None, "dur": 30.0, "cut": 36.0, "cards": 1.0, "charge": 0.5, "since": self.NOW - 60}]}
        sim_out, _ = self.m.simulate(self.NOW, snap, [mkq("qa", "a", "ja"), mkq("qc", "c", "jc")], set(), pol=pol, use=use)
        starts = {j["name"]: j["t0"] for j in sim_out}
        self.assertLess(starts["ja"], starts["jc"])

    def test_fair_key_owner_priority_and_simulate(self):
        """#481：个人共享机上机主非抢占优先——真放行 admit 与推演 simulate 共用唯一 fair_key，有空资源时机主优先，不抢占他人已在跑任务。"""
        # 场景 1：机主项目 own_p 用量远高于被共享成员 guest_p（12.0 vs 0.1），有空资源时机主仍优先放行
        pol = dict(self.m.POLICY, own={"own_p": "k_owner", "guest_p": "k_guest", "guest_p2": "k_guest2"},
                   owner_projects=["own_p"])
        use = {"own_p": 12.0, "guest_p": 0.1, "guest_p2": 0.5}
        order = []
        place = lambda r: order.append(r["key"]) and None
        reqs = [self.rq("g1", "guest_p", 200), self.rq("g2", "guest_p2", 150), self.rq("o1", "own_p", 10)]
        self.m.admit(reqs, {"guest_p"}, pol, use, self.NOW, place)
        self.assertEqual(order, ["o1", "g1", "g2"])

        # 排位 pos：机主项目附 owner_prio=True，被共享成员项目不附
        out = self.m.admit(reqs, set(), pol, use, self.NOW, lambda r: ("显存不够", True))
        self.assertEqual([r["key"] for r, _, _ in out], ["o1", "g1", "g2"])
        self.assertTrue(out[0][2].get("owner_prio"))
        self.assertNotIn("owner_prio", out[1][2])

        # 场景 2：推演 simulate 走同一 fair_key —— 单卡上被共享成员任务正在跑（30 分钟后结束），
        # 队列里同时有被共享成员下一项（先到且用量极低）与机主任务（后到且用量高）：
        # 不抢占正在跑的他人任务，且在其结束时刻 t0=NOW+1800 第一时间优先放行机主任务，随后再放被共享成员下一项！
        snap_busy = {
            "cards": [{"i": 0, "uuid": "GPU-0", "total": 40000.0, "free": 40000.0, "keep": 0.0, "other": 0.0, "ka": False}],
            "room": None, "margin": 8.0, "limit": None, "cpu_cap": None, "cpu_room": None,
            "jobs": [{"key": "run_g", "lane": "run_g", "name": "guest_running", "project": "guest_p",
                      "t0": self.NOW - 600, "t1": self.NOW + 1800, "gpus": ["GPU-0"], "vram": {"GPU-0": 30720.0},
                      "ram": 1.0, "cpu": 1.0, "excl": None, "tag": None, "hold": False, "ngpu": 1, "use": {}, "cards": 1.0}],
            "ext": [], "gp": [], "cpu": 0.0, "holds": {}, "tags": {}, "owner": set(),
            "who": "对方", "kept": False, "cut": None, "brief": True,
        }
        mkq = lambda k, p, n, wait_s: {
            "key": k, "lane": k, "kind": "queue", "project": p, "allowed": None, "par": 1, "since": self.NOW - wait_s,
            "jobs": [{"key": k, "lane": k, "project": p, "name": n, "ngpu": 1, "vram": 30.0,
                      "ram": 1.0, "cpus": 1, "src": "提示值", "ram_src": "提示值", "cpu_src": "提示值", "excl": None, "tag": None,
                      "hold": False, "allowed": None, "dur": 20.0, "cut": 24.0, "cards": 1.0, "charge": 0.33, "since": self.NOW - wait_s}],
        }
        # 确保 pol 可被 forecast.py 的 json.dumps(pol, sort_keys=True) 序列化
        json.dumps(pol, sort_keys=True)
        sim_out, stuck = self.m.simulate(
            self.NOW, snap_busy,
            [mkq("qg", "guest_p", "guest_next", 600), mkq("qo", "own_p", "owner_job", 10)],
            set(), pol=pol, use=use,
        )
        self.assertEqual(stuck, {})
        by_name = {j["name"]: j for j in sim_out}
        # 非抢占：机主任务必须等他人正在跑的任务在 NOW + 1800 结束后才开跑
        self.assertEqual(by_name["owner_job"]["t0"], self.NOW + 1800)
        # 机主优先：随后才放行被共享成员的排队任务（NOW + 1800 + 1200）
        self.assertEqual(by_name["guest_next"]["t0"], self.NOW + 3000)

        # 场景 3：清除 owner_projects 后立即恢复按人公平份额（guest_p 0.1 < own_p 12.0 → guest_next 先跑）
        pol_off = dict(pol)
        pol_off.pop("owner_projects")
        sim_off, _ = self.m.simulate(
            self.NOW, snap_busy,
            [mkq("qg", "guest_p", "guest_next", 600), mkq("qo", "own_p", "owner_job", 10)],
            set(), pol=pol_off, use=use,
        )
        by_name_off = {j["name"]: j for j in sim_off}
        self.assertEqual(by_name_off["guest_next"]["t0"], self.NOW + 1800)
        self.assertEqual(by_name_off["owner_job"]["t0"], self.NOW + 3000)

        # 场景 4：Worker.policy() 解析 sched.json 的 owner_projects 并可 JSON 序列化，显式 null 时清除
        w_stub = object.__new__(self.m.Worker)
        with tempfile.TemporaryDirectory() as td:
            sp = Path(td) / "sched.json"
            w_stub.p = type("P", (), {"sched": str(sp)})()
            w_stub._sched_standalone = True
            sp.write_text(json.dumps({"owner_projects": ["p2", "p1", "p1"]}))
            got = w_stub.policy()
            self.assertEqual(got["owner_projects"], ["p1", "p2"])
            json.dumps(got, sort_keys=True)
            sp.write_text(json.dumps({"owner_projects": None}))
            got2 = w_stub.policy()
            self.assertNotIn("owner_projects", got2)

    def test_barrier_backfill_and_pos(self):
        cap, shadows = self.m.POLICY["cap"], []
        place = lambda r: ("显存不够", True) if r["key"] == "big" else None

        def shadow(r):
            shadows.append(r["key"])
            return self.NOW + cap
        big = self.rq("big", "a", 31 * 60)
        reqs = [big, self.rq("small", "b", 60, dur=10), self.rq("slow", "c", 30, dur=60), self.rq("hold_x", "d", 5)]
        out = self.m.admit(reqs, set(), self.m.POLICY, {}, self.NOW, place, shadow)
        self.assertEqual([(r["key"], pos["n"]) for r, _, pos in out], [("big", 1), ("slow", 2)])     # small 回填（10×1.2 分钟内跑完），占位任务不受屏障管
        self.assertEqual(out[0][2], {"n": 1, "puse": 0.0, "focus": False, "ratio": 0.0, "barrier": True,
                                     "until": round(self.NOW + cap)})                       # 推出的预计放行时刻记在屏障的排位上（fit 判回填照它，#592）
        self.assertEqual(out[1][2]["behind"], ["a", "big"])
        self.assertEqual(out[1][1], "让位：a 的 big 已等 31 分钟（等了 30 分钟以上的不再被越过；它预计 %s 能放行，这之前跑得完的才放）"
                         % self.m.now_str(self.NOW + cap)[5:16])
        self.assertEqual(shadows, ["big"])                                                  # 后面有请求才推，且只推一次
        out = self.m.admit([big, self.rq("slow", "c", 30, dur=60)], set(), self.m.POLICY, {}, self.NOW, place, lambda r: None)
        self.assertEqual(out[1][1], "让位：a 的 big 已等 31 分钟（等了 30 分钟以上的不再被越过）")       # 推不出何时放行：一律让位
        out = self.m.admit([big], set(), self.m.POLICY, {}, self.NOW, place, shadow)
        self.assertEqual((len(out), shadows), (1, ["big"]))                                 # 只有屏障自己：不推
        self.assertNotIn("until", out[0][2])                                                # 没推就不写（真放行由 Worker.tick 补）
        out = self.m.admit([self.rq("big", "a", 100), self.rq("slow", "c", 30, dur=60)], set(), self.m.POLICY, {}, self.NOW, place)
        self.assertEqual([r["key"] for r, _, _ in out], ["big"])                            # 没等满 cap：不成屏障
        self.assertNotIn("barrier", out[0][2])
        place2 = lambda r: ("缺本地文件", False) if r["key"] == "big" else None             # 不是卡在资源上：等再久也不挡人
        out = self.m.admit([big, self.rq("slow", "c", 30, dur=60)], set(), self.m.POLICY, {}, self.NOW, place2)
        self.assertEqual([r["key"] for r, _, _ in out], ["big"])

    def test_starving_request_goes_first(self):
        # #586：公平份额更优先的 lo 每轮先放，腾出的显存总被它用掉，等了 19 小时的 geo 永远凑不够；
        # 等满防饿死门槛（STARVE_S）后 geo 排到最前：放得下就先放，lo 的大行再看剩下的
        room = [20.0]
        need = {"geo": 19.0, "lo1": 16.0, "lo2": 4.6, "lo_short": 1.0}

        def place(r):
            if need[r["key"]] > room[0]:
                return "没有可用显存", True
            room[0] -= need[r["key"]]
        reqs = [self.rq("geo", "g", 19 * 3600, dur=60), self.rq("lo1", "lo", 29 * 60, dur=92), self.rq("lo2", "lo", 60, dur=60)]
        out = self.m.admit(reqs, set(), self.m.POLICY, {"lo": 1.0, "g": 40.0}, self.NOW, place, lambda r: self.NOW + 1800)
        self.assertEqual([r["key"] for r, _, _ in out], ["lo1", "lo2"])                    # geo 先放（20 ≥ 19），lo 的两行剩 1 GiB 放不下
        self.assertNotIn("starve", out[0][2])
        # geo 自己也放不下时成屏障，前面的 lo 也只许回填：lo1 92 分钟跑不完让位，lo_short 10 分钟回填
        room[0], need["geo"] = 18.0, 30.0
        reqs = [self.rq("geo", "g", 19 * 3600, dur=60), self.rq("lo1", "lo", 29 * 60, dur=92), self.rq("lo_short", "lo", 60, dur=10)]
        out = self.m.admit(reqs, set(), self.m.POLICY, {"lo": 1.0, "g": 40.0}, self.NOW, place, lambda r: self.NOW + 1800)
        self.assertEqual([(r["key"], pos["n"]) for r, _, pos in out], [("geo", 1), ("lo1", 2)])
        self.assertEqual((out[0][2]["barrier"], out[0][2]["starve"]), (True, 240))
        self.assertEqual(out[1][2]["behind"], ["g", "geo"])
        self.assertEqual(out[1][1], "让位：g 的 geo 已等 1140 分钟（等了 240 分钟以上的排到最前、谁都不再越过它；它预计 %s 能放行，这之前跑得完的才放）"
                         % self.m.now_str(self.NOW + 1800)[5:16])
        self.assertEqual(room[0], 17.0)

    def test_starving_keeps_fair_order_and_skips_non_resource(self):
        # 都等满门槛时之间仍按公平份额排；等满的不是卡在资源上（缺本地文件之类）不成屏障、不挡人；没等满的照旧按公平份额
        order = []
        place = lambda r: ("缺本地文件", False) if r["key"] == "g2" else order.append(r["key"])
        reqs = [self.rq("g1", "g", 5 * 3600), self.rq("l1", "lo", 5 * 3600), self.rq("g2", "g", 6 * 3600), self.rq("l2", "lo", 60)]
        out = self.m.admit(reqs, set(), self.m.POLICY, {"lo": 1.0, "g": 40.0}, self.NOW, place)
        self.assertEqual(order, ["l1", "g1", "l2"])                                         # 等满的里 lo 用得少先；g 里先来的 g2 先轮到（不是资源，不挡）
        self.assertEqual([(r["key"], pos.get("barrier")) for r, _, pos in out], [("g2", None)])
        order.clear()
        reqs = [self.rq("g1", "g", 3 * 3600), self.rq("l2", "lo", 60)]
        self.m.admit(reqs, set(), self.m.POLICY, {"lo": 1.0, "g": 40.0}, self.NOW, place)
        self.assertEqual(order, ["l2", "g1"])                                               # 不到门槛：照旧按公平份额
        pol = dict(self.m.POLICY, cap=6 * 3600)                                             # 屏障门槛比 4 小时还长时，防饿死门槛跟着它
        order.clear()
        self.m.admit([self.rq("g1", "g", 5 * 3600), self.rq("l2", "lo", 60)], set(), pol, {"lo": 1.0, "g": 40.0}, self.NOW, place)
        self.assertEqual((order, self.m.starve_s(pol)), (["l2", "g1"], 6 * 3600))

    def test_fits_before(self):
        f = self.m.fits_before
        self.assertEqual((f(0, 10, 720), f(0, 10, 719), f(0, None, 1000), f(0, 10, None)), (True, False, False, False))

    def test_shadow(self):
        # 屏障 u 要 21 GiB，卡上 r1 占着 30 GiB 还要跑 20 分钟：预计那时放行；要的比卡大则推不出
        now = time.time()
        self.cards(9000)
        self.w.running["r"] = {"key": "r", "kind": "slot", "name": "r1", "project": "a", "t0": now - 600, "est_min": 30, "gpus": ["GPU-a"],
                               "est": {"ram": 1.0, "vram": 30.0}, "use": {}, "tag": None, "excl": None}
        r = self.req(ngpu=1, vram=20.0, est_min=10)
        self.assertAlmostEqual(self.w.shadow(r, now, self.m.POLICY, set(), {}), now + 1200, delta=1)
        self.assertIsNone(self.w.shadow(self.req(ngpu=1, vram=50.0, est_min=10), now, self.m.POLICY, set(), {}))


class ShareTest(UnitBase):
    """公平份额的输入：本机在跑的（own_runs）、别的主机在跑的（peers）、合起来的衰减用量（share）；运行中任务的预计结束取看板写来的（run_end）。"""

    def test_own_runs_and_share(self):
        now = time.time()
        self.cards(40000)
        j = lambda name, project, t0, est_min, ngpu=1, vram=20.0: {"key": name, "kind": "slot", "name": name, "project": project, "t0": t0,
                                                                   "est_min": est_min, "gpus": ["GPU-a"] if ngpu else [], "ngpu": ngpu,
                                                                   "est": {"ram": 1.0, "vram": vram}, "use": {}, "excl": None}
        self.w.running = {"a": j("a", "pa", now - 1800, 60), "h": j("hold_x", "pa", now - 60, None), "b": j("b", "pb", now - 60, 10, ngpu=0)}
        runs = self.w.own_runs(now)
        self.assertEqual([(p, c, t0) for p, c, t0, _t1, _cs in runs], [("pa", 0.512, round(now - 1800)), ("pb", 0.0, round(now - 60))])   # 20 GiB 占 39 GiB 卡；占位不算
        self.assertEqual(runs[0][3], round(now + 1800))
        self.assertEqual(runs[0][4], [])
        # #797：无估时在跑 GPU 任务在 own_runs 中按 DEFAULT_CHARGE_MIN=30 分钟保守预记未来段，但不改 run_end() 返回 None
        self.w.running["no_est"] = j("no_est", "pc", now - 600, None, ngpu=1, vram=40.0)
        self.assertIsNone(self.w.run_end(self.w.running["no_est"], now))
        runs2 = {r[0]: r for r in self.w.own_runs(now)}
        self.assertEqual(runs2["pc"][3], round(now + self.m.DEFAULT_CHARGE_MIN * 60))
        self.w.running.pop("no_est")
        use = self.w.share(now, self.m.POLICY)
        self.assertAlmostEqual(use["pa"], 0.512 * (0.5 + 0.5), delta=0.01)                 # 已跑半小时（衰减一点）+ 预计还要跑半小时
        self.assertEqual(use["pb"], 0.0)

    def test_peers(self):
        now = time.time()
        w = lambda h, run, age=0, reread=True: self.hosts.status(h, age=age, reread=reread, share={"run": run})   # noqa: E731
        f = w("o", [["x", 1.0, now - 3600, now + 3600]])
        os.utime(f, (now - 400, now - 400))                                                # 修改时间是共享盘服务器的时钟（慢几分钟）：不看它，看状态里的 t
        w("stale", [["y", 1.0, now - 3600, now + 3600]], age=400)                           # 那台 worker 不在了
        w("t", [["me", 1.0, now, now + 60]])                                               # 本机自己的不算（own_runs 另记）
        self.assertEqual(self.w.peers(now), [("x", 1.0, now - 3600, now + 3600)])
        w("o2", [["z", 2.0, now, now + 60]], reread=False)
        self.assertEqual(len(self.w.peers(now + 10)), 1)                                   # PEER_EVERY 内不重读

    def test_pool_share_only_counts_pool_members(self):
        """#683 多主机：池的份额只算池成员主机（sched.json 的 pool_hosts）。本机 t 与 p2 是池成员，x1 是同盘未入池的自用机，
        g1 是借来的卡（不入池）：x1、g1 上项目 pa 跑完的（usage.jsonl）与在跑的（share.run）都不进本机的份额，pa 因此排在 pb 前面；
        推演（share_base）与真放行同一口径；状态 share 带 pool；名单变了 DecayAcc 当轮整份重算；池外主机（没有 pool_hosts）照旧算整盘。"""
        now = self.hosts.now()
        for h, p, n in (("x1", "pa", 4.0), ("g1", "pa", 2.0), ("p2", "pb", 1.0)):
            self.hosts.usage(h, [usage_row("j-" + h, p, now - 3 * 3600, now - 2 * 3600, cards=n, host=h)])
            self.hosts.status(h, share={"run": [[p, 1.0, now - 600, now + 600]]})
        self.w.reload_hist()
        Path(self.w.p.sched).write_text(json.dumps({"owner": {"pa": "pk_amy", "pb": "pk_bob"}, "pool": "a100", "pool_hosts": ["t", "p2"]}))
        pol = self.w.policy()
        self.assertEqual(pol["pool_hosts"], ["p2", "t"])
        use = self.w.share(now, pol)
        self.assertNotIn("pa", use)                                                        # 池外 x1、借来的 g1 都不算
        self.assertGreater(use["pb"], 0.9)                                                 # 池成员 p2 跑完的 1 卡·时（衰减一点）+ 在跑的
        runs, base = self.w.share_base(now, pol)                                           # 推演取同一份
        self.assertEqual(runs, [("pb", 1.0, now - 600, now + 600)])
        self.assertEqual(set(base), {"pb"})
        acc = self.w.hacc
        self.w.share(now + 5, self.w.policy())                                             # 名单没变：跑完的那部分照旧增量累加，不整份重算（热路径，#612）
        self.assertIs(self.w.hacc, acc)
        order = []
        reqs = [{"key": k, "kind": "queue", "project": p, "name": k, "since": now - 60, "dur": None, "charge": 0.0} for k, p in (("b1", "pb"), ("a1", "pa"))]
        self.m.admit(reqs, set(), pol, use, now, lambda r: order.append(r["key"]))
        self.assertEqual(order, ["a1", "b1"])                                              # pa（池内没用过）先
        st = self.w.tick([], True) or json.loads(Path(self.w.p.status).read_text())
        self.assertEqual(st["share"]["pool"], "a100")                                      # 状态里的用量是这个池的口径（看板 pick_share 按它取）
        self.assertNotIn("pa", st["share"]["use"])
        # x1 入池：名单变了，跑完的整份重算一次，x1 的历史与在跑的随即计入
        Path(self.w.p.sched).write_text(json.dumps({"pool": "a100", "pool_hosts": ["t", "p2", "x1"]}))
        use2 = self.w.share(now, self.w.policy())
        self.assertIsNot(self.w.hacc, acc)
        self.assertGreater(use2["pa"], 4.0)
        self.assertEqual(len(self.w.share_base(now, self.w.policy())[0]), 2)              # 在跑的：p2、x1 的，借来的 g1 仍不算
        # 池外主机（看板不写 pool_hosts）照旧算同一 worker_home 下所有主机，状态不带 pool
        Path(self.w.p.sched).write_text(json.dumps({}))
        pol_out = self.w.policy()
        self.assertNotIn("pool_hosts", pol_out)
        use3 = self.w.share(now, pol_out)
        self.assertGreater(use3["pa"], 6.0)                                                # x1 4 + g1 2 + 两台在跑的
        self.assertGreater(use3["pa"], use3["pb"])

    def test_cross_host_person_weights(self):
        """#455 多主机用例（tests/fixtures.Hosts）：共享 HOME 两台主机经 peers 合并用量后，按 sched.json 下发的 person_weight 公平排序。"""
        now = time.time()
        # 另一台池主机 peer1 上正在跑 amy 的项目 pa（3 张卡跑 1 小时 → 约 3.0 卡·时）和 bob 的项目 pb（2 张卡跑 1 小时 → 约 2.0 卡·时）
        self.hosts.status("peer1", age=0, reread=True, share={
            "run": [["pa", 3.0, now - 1800, now + 1800], ["pb", 2.0, now - 1800, now + 1800]],
        })
        # 本机收到看板下发的 sched.json：owner + person_weight（amy 权重 2，bob 缺省 1）
        Path(self.w.p.sched).write_text(json.dumps({
            "owner": {"pa": "pk_amy", "pb": "pk_bob"},
            "person_weight": {"pk_amy": 2, "pk_one": 1, "pk_bad": -3},
        }))
        pol = self.w.policy()
        self.assertEqual(pol["pw"], {"pk_amy": 2.0})
        use = self.w.share(now, pol)
        self.assertGreater(use["pa"], use["pb"])
        ka = self.m.fair_key({"project": "pa", "since": now - 10}, set(), pol, use)
        kb = self.m.fair_key({"project": "pb", "since": now - 10}, set(), pol, use)
        # 跨主机合计 pa 约 3.0 / 2 = 1.5 < pb 约 2.0 / 1 = 2.0 → amy 在本机优先放行
        self.assertLess(ka[1], kb[1])
        # 清空 person_weight 后立即恢复按人均分（pb 2.0 < pa 3.0）
        Path(self.w.p.sched).write_text(json.dumps({"owner": {"pa": "pk_amy", "pb": "pk_bob"}}))
        pol_eq = self.w.policy()
        self.assertEqual(pol_eq["pw"], {})
        self.assertGreater(
            self.m.fair_key({"project": "pa", "since": now - 10}, set(), pol_eq, use)[1],
            self.m.fair_key({"project": "pb", "since": now - 10}, set(), pol_eq, use)[1],
        )
        self.assertEqual(len(self.w.peers(now + self.m.PEER_EVERY)), 2)

    def test_run_end_uses_dashboard_eta(self):
        # 看板按日志进度算的预计结束（eta.json）优先，但只认任务开始后写的；没有就 开始 + 预计时长
        now = time.time()
        j = {"key": "s", "kind": "slot", "name": "u", "project": "p", "t0": now - 100, "est_min": 30, "gpus": [], "use": {}}
        Path(self.w.p.eta).write_text(json.dumps({"t": now, "jobs": {"p|u": now + 500}}))
        self.w.load_eta()
        self.assertAlmostEqual(self.w.run_end(j, now), now + 500, delta=1)
        Path(self.w.p.eta).write_text(json.dumps({"t": now - 200, "jobs": {"p|u": now + 500}}))
        os.utime(self.w.p.eta, (now + 1, now + 1))                                          # 文件变了才重读
        self.w.load_eta()
        self.assertAlmostEqual(self.w.run_end(j, now), now - 100 + 1800, delta=1)
        os.remove(self.w.p.eta)
        self.w.load_eta()
        self.assertEqual(self.w.eta, {})
        # 占位任务不看看板写来的（它没有日志进度，看板的就是推演的回声）：按估时
        Path(self.w.p.eta).write_text(json.dumps({"t": now, "jobs": {"p|hold_u": now + 500}}))
        self.w.load_eta()
        self.assertAlmostEqual(self.w.run_end(dict(j, name="hold_u"), now), now - 100 + 1800, delta=1)


class PlaceTest(unittest.TestCase):
    """准入核心 place：真放行与推演同一份规则。手拼资源快照（Worker.snapshot 的形状）直接调它，核对决定、选的卡、独占留卡与原因的两种说法。"""

    NOW = 1_000_000.0

    def setUp(self):
        self.m = load_worker({})

    def card(self, i, total=40000.0, free=None, keep=0.0, other=0.0, ka=False):
        return {"i": i, "uuid": "GPU-" + "abcd"[i], "total": total, "free": total if free is None else free, "keep": keep, "other": other, "ka": ka}

    def ran(self, name, gpus, vram_mb=1024.0, t1=None, **kw):
        """快照里在跑的一个任务（labmon 的）。"""
        return dict({"key": name, "project": "p", "name": name, "t0": self.NOW - 60, "t1": t1, "gpus": gpus, "vram": {u: vram_mb for u in gpus},
                     "ram": 1.0, "cpu": 1.0, "excl": None, "tag": None, "hold": False, "ngpu": len(gpus), "use": {}, "cards": 1.0}, **kw)

    def snap(self, cards, jobs=(), **kw):
        return dict({"cards": cards, "limit": 100.0, "room": 90.0, "margin": 8.0, "cpu_cap": None, "cpu_room": None,
                     "jobs": list(jobs), "ext": [], "gp": [], "cpu": None, "holds": {},
                     "tags": {}, "owner": set(), "who": "labmon 之外的进程", "kept": False, "cut": None, "brief": False}, **kw)

    def job(self, name="x", **kw):
        return dict({"key": name, "project": "p", "name": name, "ngpu": 1, "vram": 10.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值", "excl": None, "tag": None,
                     "cpus": 1, "cpu_src": "缺省 1 核", "dur": 10.0, "hold": False, "cards": 0.25, "allowed": None}, **kw)

    def both(self, x, S, **kw):
        """同一个快照：推演（sim_snapshot，原因短；独占留卡照搬）与真放行（原因写全）各判一次，决定必须一样；返回真放行的结果。
        推演口径里没有的（对方超出预留、刚回落的卡 owner，GPU 进程、外来 CPU）不在这里比；owner 里有停不了的保活的卡（ka）推演照样挡，要比（#45）。"""
        sim = self.m.place(x, dict(self.m.sim_snapshot(S, None), holds=json.loads(json.dumps(S["holds"]))), self.NOW)
        real = self.m.place(x, S, self.NOW, **kw)
        self.assertEqual((real[0] and [c["uuid"] for c in real[0]], real[2]), (sim[0] and [c["uuid"] for c in sim[0]], sim[2]), (real, sim))
        return real

    def test_pick_and_accounting(self):
        # 选可用显存最多、够 估计值 + 1 GiB 的卡；在跑任务按记账扣（卡的 free 已加回它实测的那部分）
        S = self.snap([self.card(0), self.card(1)], [self.ran("r", ["GPU-a"], 30000.0), self.ran("r2", ["GPU-b"], 25000.0)])
        cards, why, res = self.both(self.job(vram=9.0), S)
        self.assertEqual([c["uuid"] for c in cards], ["GPU-b"])
        self.assertEqual(self.m.card_free(S), {"GPU-a": 10000.0, "GPU-b": 15000.0})
        cards, why, res = self.both(self.job(vram=19.0), S)
        self.assertEqual((cards, why, res), (None, "没有可用显存够 19 GiB 的卡（提示值，另留 1 GiB）", True))
        self.assertEqual(self.m.place(self.job(vram=19.0), self.m.sim_snapshot(S, None), self.NOW)[1], "显存不够")
        self.assertEqual(self.both(self.job(ngpu=0), S)[0], [])
        self.assertEqual(self.both(self.job(name="hold_x", hold=True, ngpu=0, excl="gpu"), S)[0], [])
        self.assertEqual(self.both(self.job(vram=9.0, allowed=[0]), S)[1:], ("没有可用显存够 9 GiB 的卡（提示值，另留 1 GiB）", True))

    def test_unstoppable_keepalive_card_same_in_forecast(self):
        # #45：借来的主机上对方另起、ka.sh 停不了的保活所在的卡（快照卡的 ka；真放行经 guest_scan 记进 owner）不会自己走，推演与真放行一样不放；
        # 对方超出预留、刚回落的卡（owner 里没有 ka 的）是此刻才有的，推演照旧不模拟。旧推演清空 owner，把任务排到卡 1 上
        S = self.snap([self.card(0), self.card(1, other=6000.0, ka=True)], [self.ran("r", ["GPU-a"], 30000.0, t1=self.NOW + 1800)],
                      owner={"GPU-b"}, who="对方", kept=True)
        cards, why, res = self.both(self.job(vram=9.0), S)
        self.assertEqual((cards, res), (None, True))
        self.assertEqual(why, "没有可用显存够 9 GiB 的卡（提示值，另留 1 GiB，已扣给对方的预留）；卡 1 上有对方另起、ka.sh 停不了的保活，不放（要停请对方停）")
        sim = self.m.sim_snapshot(S, None)
        self.assertEqual(sim["owner"], {"GPU-b"})
        self.assertEqual(self.m.sim_snapshot(sim, None), sim)                              # shadow 在推演里再换一次：不变
        self.assertEqual(self.m.place(self.job(vram=9.0), sim, self.NOW)[1], "显存不够（卡 1 有停不了的保活）")
        self.assertEqual([c["uuid"] for c in self.both(self.job(vram=5.0), S)[0]], ["GPU-a"])   # 卡 0 放得下的照放
        self.assertEqual([c["uuid"] for c in self.both(self.job(vram=5.0, excl="gpu"), S)[0] or []], [])   # 独占卡：卡 0 上有任务、卡 1 不算候选
        self.assertEqual(self.both(self.job(ngpu=0), S)[0], [])                            # 不用卡的照放
        # 对方在卡 1 上超出预留（没有停不了的保活）：真放行挡、推演不模拟（#25），原因照旧
        S["cards"][1]["ka"] = False
        self.assertEqual(self.m.sim_snapshot(S, None)["owner"], set())
        self.assertIn("对方在用卡 1（超出预留或刚回落，10 分钟内不放）", self.m.place(self.job(vram=9.0), S, self.NOW)[1])
        self.assertEqual([c["uuid"] for c in self.m.place(self.job(vram=9.0), self.m.sim_snapshot(S, None), self.NOW)[0]], ["GPU-b"])
        # 两类都有：分开写
        S = self.snap([self.card(0, ka=True), self.card(1)], owner={"GPU-a", "GPU-b"}, who="对方")
        self.assertEqual(self.m.place(self.job(vram=9.0), S, self.NOW)[1],
                         "没有可用显存够 9 GiB 的卡（提示值，另留 1 GiB）；卡 0 上有对方另起、ka.sh 停不了的保活，不放（要停请对方停）；对方在用卡 1（超出预留或刚回落，10 分钟内不放）")

    def test_never_fits_and_order_of_reasons(self):
        # 等不来的原因按 缺文件 → 放不下（内存、显存）→ 截止 → tag → pre（拷依赖、闸门）→ 资源 的顺序，前面的说了算；都不算卡在资源上
        S = self.snap([self.card(0)], tags={"h": 1})
        self.assertEqual(self.both(self.job(vram=40.0, miss="缺本地文件：a"), S)[1:], ("缺本地文件：a", False))
        self.assertEqual(self.both(self.job(vram=40.0, ram=90.0), S)[1],
                         "放不下：要内存 90 GiB（提示值，另留 8），这台容器上限 100 GiB，labmon 之外与给对方的预留占 10，labmon 的任务全停也不够；换内存大的主机或拆小")
        self.assertEqual(self.both(self.job(vram=40.0), S)[1:], ("放不下：要每张卡显存 40 GiB（提示值，另留 1 GiB）× 1 张，这台的卡最大 39 GiB；换显存大的主机或拆小", False))
        sim = self.m.sim_snapshot(S, (self.NOW + 600, False))
        self.assertEqual(self.m.place(self.job(vram=40.0), sim, self.NOW)[1], "放不下（要的比卡的显存还大）")
        self.assertEqual(self.m.place(self.job(tag="h"), sim, self.NOW)[1:], ("截止前跑不完", False))
        self.assertEqual(self.m.place(self.job(tag="h", dur=None), self.m.sim_snapshot(S, (self.NOW + 600, True)), self.NOW)[0],
                         [self.m.sim_snapshot(S, None)["cards"][0]])
        S["jobs"].append(self.ran("t", [], tag="h"))
        self.assertEqual(self.both(self.job(tag="h"), S)[1:], ("tag h 已有 1 个在跑（上限 1）", False))
        self.assertEqual(self.m.place(self.job(tag="h"), self.m.sim_snapshot(S, None), self.NOW)[1], "tag h 已到上限")
        S["jobs"].append(self.ran("xh", ["GPU-a"], excl="host"))
        self.assertEqual(self.m.place(self.job(), S, self.NOW, pre=lambda: "内存闸门")[1:], ("内存闸门", False))
        self.assertEqual(self.both(self.job(), S)[1:], ("独占整机的 xh 在跑", True))
        self.assertEqual(self.m.place(self.job(), self.m.sim_snapshot(S, None), self.NOW)[1], "等独占整机的任务")

    def test_history_estimate_over_card_takes_whole_card(self):
        # 按历史估的超过卡腾空后能给的（总显存 − 给对方留的 − 1 GiB）：按整卡算，卡上没别的任务就放（独占同理）；
        # 清单写的提示值超过卡照样放不下
        hist = "同名 近 1 次峰值 ×1.1"
        S = self.snap([self.card(0, free=39500.0)])                                      # 空卡：驱动保留几百 MB
        self.assertEqual(self.both(self.job(vram=40.0, src=hist), S)[0][0]["uuid"], "GPU-a")
        self.assertEqual(self.both(self.job(vram=40.0, src=hist, excl="gpu"), S)[0][0]["uuid"], "GPU-a")
        self.assertEqual(self.both(self.job(vram=40.0), S)[2], False)                     # 提示值：放不下，不算卡在资源上
        S["cards"][0]["keep"], S["cards"][0]["free"] = 2000.0, 37500.0                   # 借来的卡给对方留 2 GB：扣掉后整卡照放
        self.assertEqual(self.both(self.job(vram=40.0, src=hist, excl="gpu"), S)[0][0]["uuid"], "GPU-a")
        S = self.snap([self.card(0, free=39500.0)], [self.ran("r", ["GPU-a"], 2048.0)])
        self.assertEqual(self.both(self.job(vram=40.0, src=hist), S)[1:],
                         ("没有可用显存够 40 GiB 的卡（同名 近 1 次峰值 ×1.1，超过整卡按整卡算，另留 1 GiB）", True))
        S = self.snap([self.card(0, free=39500.0)], [self.ran("w", ["GPU-a"], 40.82 * 1024)])   # 整卡任务在跑：记账超过卡，别的放不进来
        self.assertIsNone(self.both(self.job(vram=0.0), S)[0])

    def test_history_ram_over_container_takes_whole(self):
        # #62：按历史估的内存（含 OOM 后翻倍的下限）超过 labmon 全停时能给的减余量：按这整份算，labmon 别的任务都没在跑就放（ram_need）；
        # 有别的任务在跑时等，原因写明估计与封顶；清单写的 ram= 照旧放不下
        hist = "同 tag 上次 OOM：放行时估 60.0 GiB ×2"
        S = self.snap([self.card(0)])                                                     # 容器 100 GiB，全停时能给 90，另留 8
        self.assertEqual(self.both(self.job(ram=120.0, ram_src=hist), S)[0][0]["uuid"], "GPU-a")
        self.assertEqual(self.both(self.job(ram=120.0, ram_src=hist, ngpu=0), S)[0], [])
        self.assertEqual(self.m.ram_need(self.job(ram=120.0, ram_src=hist), S), (82.0, hist + "；估计 120.0 GiB，封顶为 82.0 GiB（labmon 全停时能给的减去余量）"))
        self.assertEqual(self.m.ram_need(self.job(ram=50.0, ram_src=hist), S), (50.0, hist))
        real = self.both(self.job(ram=120.0), S)                                          # 提示值：放不下，不算卡在资源上
        self.assertEqual(real[2], False)
        self.assertIn("放不下：要内存 120 GiB（提示值，另留 8）", real[1])
        S = self.snap([self.card(0)], [self.ran("r", ["GPU-a"])])
        self.assertEqual(self.both(self.job(ram=120.0, ram_src=hist), S)[1:],
                         ("内存不够：要 82 GiB（%s；估计 120.0 GiB，封顶为 82.0 GiB（labmon 全停时能给的减去余量），另留 8），按记账只剩 89 GiB" % hist, True))
        S = self.snap([self.card(0)], [self.ran("w", ["GPU-a"], ram=120.0)])             # 整份的在跑：记账照估计值，别的放不进来
        self.assertIsNone(self.both(self.job(ram=0.0), S)[0])

    def test_exclusive_gpu_holds_and_backfills(self):
        # 独占卡的轮到时留住上面任务最少的卡、记预计腾空；别的任务预计在那之前跑完的回填，否则那张卡不给；放行或不再等时清掉留卡
        S = self.snap([self.card(0), self.card(1)], [self.ran("r1", ["GPU-a"], t1=self.NOW + 1200), self.ran("r2", ["GPU-b"], t1=self.NOW + 600),
                                                     self.ran("r3", ["GPU-b"], t1=self.NOW + 300)])
        x = self.job("e", excl="gpu", dur=30.0)
        self.assertEqual(self.both(x, S)[1:], ("独占：等卡 0 腾空（还在跑：r1）", True))
        self.assertEqual(S["holds"], {"e": {"cards": ["GPU-a"], "until": self.NOW + 1200}})
        self.assertEqual(self.both(self.job("s", dur=5.0), S)[0][0]["uuid"], "GPU-a")          # 20 分钟内跑得完：回填进留着的卡（可用最多的）
        self.assertEqual(self.both(self.job("l", dur=30.0), S)[0][0]["uuid"], "GPU-b")         # 回填不了：只剩没留的卡
        S["cards"][1]["free"] = 5000.0                                                           # 没留的卡也放不下：原因写明有卡留着
        self.assertEqual(self.m.place(self.job("l", dur=30.0), S, self.NOW)[1:], ("没有可用显存够 10 GiB 的卡（提示值，另留 1 GiB）；有卡留给独占任务", True))
        S["jobs"].append(self.ran("r4", ["GPU-a"]))                                             # 上面的任务变了：仍留着原来那张卡
        self.assertEqual(self.both(x, S)[1], "独占：等卡 0 腾空（还在跑：r1、r4）")
        self.assertEqual(S["holds"]["e"]["cards"], ["GPU-a"])
        S["jobs"] = [self.ran("r2", ["GPU-b"], t1=self.NOW + 600)]
        self.assertEqual([c["uuid"] for c in self.both(x, S)[0]], ["GPU-a"])                   # 腾空：放行，留卡清掉
        self.assertEqual(S["holds"], {})
        S["jobs"], S["holds"] = [], {"e": {"cards": ["GPU-b"], "until": None}}                   # 上一轮留的卡空了：先挑它，不挑更空的
        S["cards"][0]["free"], S["cards"][1]["free"] = 40000.0, 20000.0
        self.assertEqual([c["uuid"] for c in self.both(x, S)[0]], ["GPU-b"])
        S["holds"] = {"e": {"cards": ["GPU-b"], "until": None}}
        S["cards"][1]["keep"] = 36000.0                                                          # 留的卡扣掉给对方的预留后放不下了：不再等，留卡清掉
        self.assertEqual(self.m.place(self.job("e", excl="gpu", allowed=[1]), S, self.NOW)[1:], ("独占：没有放得下的卡（要显存 10 GiB，另留 1 GiB）", False))
        self.assertEqual(S["holds"], {})

    def test_blocked_exclusive_drops_hold(self):
        # 独占任务因为别的原因放不了（截止前跑不完、tag 到上限、缺文件……）：走不到留卡这一步，上一轮留的也放掉，推演同样
        S = self.snap([self.card(0)], [self.ran("r1", ["GPU-a"], t1=self.NOW + 1200)], tags={"h": 1})
        S["holds"] = {"e": {"cards": ["GPU-a"], "until": self.NOW + 1200}}
        S["jobs"].append(self.ran("t", [], tag="h"))
        self.assertEqual(self.both(self.job("e", excl="gpu", tag="h"), S)[1:], ("tag h 已有 1 个在跑（上限 1）", False))
        self.assertEqual(S["holds"], {})
        sim = dict(self.m.sim_snapshot(S, (self.NOW + 600, False)), holds={"e": {"cards": ["GPU-a"], "until": None}})
        self.assertEqual(self.m.place(self.job("e", excl="gpu"), sim, self.NOW)[1], "截止前跑不完")
        self.assertEqual(sim["holds"], {})

    def test_exclusive_gpu_blocked_is_resource_wait(self):
        # 卡都被在跑的独占任务（或别人留着）占着：算卡在资源上（等满 wait_cap 成屏障），推演也一样
        S = self.snap([self.card(0)], [self.ran("x", ["GPU-a"], excl="gpu", t1=None)])
        self.assertEqual(self.both(self.job("e", excl="gpu"), S)[1:], ("独占：没有可用的卡", True))
        self.assertEqual(self.both(self.job("n"), S)[1:], ("没有可用显存够 10 GiB 的卡（提示值，另留 1 GiB）；有卡留给独占任务", True))

    def test_exclusive_host(self):
        # 整机独占：有 labmon 的任务在跑就留住整台、记预计腾空；不用卡不占 CPU 的监督进程不算；labmon 之外的在用就不留、不算卡在资源上
        S = self.snap([self.card(0)], [self.ran("r", ["GPU-a"], t1=self.NOW + 600), self.ran("sup", [], ngpu=0, use={"cores": 0.05})])
        x = self.job("h", excl="host", ngpu=0, dur=30.0)
        self.assertEqual(self.both(x, S)[1:], ("独占整机：等主机腾空（还在跑：r）", True))
        self.assertEqual(S["holds"], {"h": {"cards": ["*"], "until": self.NOW + 600}})
        self.assertEqual(self.both(self.job("s", dur=5.0), S)[0][0]["uuid"], "GPU-a")          # 10 分钟内跑得完：回填
        self.assertEqual(self.both(self.job("l", dur=30.0), S)[1:],
                         ("主机留给等腾空的独占任务（预计 %s 腾空，这之前跑得完的才放）" % self.m.now_str(self.NOW + 600)[5:16], True))
        S["jobs"] = [self.ran("sup", [], ngpu=0, use={"cores": 0.05})]
        self.assertEqual((self.both(x, S)[0], S["holds"]), ([], {}))
        S["gp"] = [{"hpid": 7, "pid": None, "mb": 100.0, "uuid": "GPU-a", "comm": "python", "owner": "other", "ka": False, "job": None, "_j": None}]
        self.assertEqual(self.m.place(x, S, self.NOW)[1:], ("独占整机：labmon 之外的进程在用（PID 7（python）），等用完；不为它留主机，别的任务照常放", False))
        S["gp"], S["cpu"] = [], 2.5
        self.assertIn("占 2.5 核", self.m.place(x, S, self.NOW)[1])

    def test_guest_reserve_and_owner(self):
        # 借来的主机：给对方留的从卡的 free 与 total 里扣（多卡先挑没给对方留的）；对方超出预留（或刚回落）的卡不给，原因写明
        S = self.snap([self.card(0, free=30000.0, keep=8000.0, other=2000.0), self.card(1)], kept=True, who="对方", owner={"GPU-b"})
        self.assertEqual(self.m.place(self.job(vram=30.0), S, self.NOW)[1:],
                         ("没有可用显存够 30 GiB 的卡（提示值，另留 1 GiB，已扣给对方的预留）；对方在用卡 1（超出预留或刚回落，10 分钟内不放）", True))
        S["owner"] = set()
        self.assertEqual([c["uuid"] for c in self.both(self.job(vram=30.0), S)[0]], ["GPU-b"])
        self.assertEqual([c["uuid"] for c in self.both(self.job("e", excl="gpu", vram=1.0), S)[0]], ["GPU-b"])      # 独占：先挑没给对方留的
        S["cards"][0]["total"] = 10000.0
        self.assertEqual(self.both(self.job("e", excl="gpu", vram=1.0, allowed=[0]), S)[1],
                         "独占：没有放得下的卡（要显存 1 GiB，另留 1 GiB，已扣给对方的预留）")
        S["gp"] = [{"hpid": 7, "pid": None, "mb": 2000.0, "uuid": "GPU-a", "comm": "python", "owner": "other", "ka": False, "job": None, "_j": None}]
        self.assertEqual(self.m.place(self.job("e", excl="gpu", vram=1.0, allowed=[0]), S, self.NOW)[1:],
                         ("独占：对方在用卡（PID 7（python）），等用完；不为它留卡，别的任务照常放", False))

    def test_cpu_accounting(self):
        # CPU 像内存一样记账：配额 8 核，在跑的记 6 核，只剩 2；放不下的写“CPU 不够”（卡在资源上），推演同一个决定；
        # 要的比全停时能给的还多：放不下（不算卡在资源上）；按历史估的超过配额按整份算；cpus=0 不记；读不到配额不记 CPU
        S = self.snap([self.card(0)], [self.ran("r", ["GPU-a"], cpu=6.0)], cpu_cap=8, cpu_room=8.0)
        self.assertEqual(self.m.cpu_free(S), 2.0)
        self.assertEqual(self.both(self.job(cpus=2), S)[0][0]["uuid"], "GPU-a")
        self.assertEqual(self.both(self.job(cpus=3, cpu_src="提示值"), S)[1:], ("CPU 不够：要 3 核（提示值），按记账只剩 2.0 核（配额 8：在跑 1 个记 6 核）", True))
        self.assertEqual(S["code"], "cpu")
        self.assertEqual(self.m.place(self.job(cpus=3), self.m.sim_snapshot(S, None), self.NOW)[1], "CPU 不够")
        self.assertEqual(self.both(self.job(ngpu=0, cpus=3), S)[1:], ("CPU 不够：要 3 核（缺省 1 核），按记账只剩 2.0 核（配额 8：在跑 1 个记 6 核）", True))   # 不用卡的也要过
        self.assertEqual(self.both(self.job(cpus=0), dict(S, jobs=[self.ran("r", ["GPU-a"], cpu=8.0)]))[0][0]["uuid"], "GPU-a")
        S["cpu_room"] = 6.5                                                                        # labmon 之外占 1.5 核
        self.assertEqual(self.both(self.job(cpus=7, cpu_src="提示值"), S)[1:],                    # 没超配额：labmon 之外占着，等它们退下（不算卡在资源上）
                         ("CPU 不够：要 7 核（提示值），配额 8 核里 labmon 之外与给对方的预留此刻占 1.5 核，labmon 的任务全停也不够；"
                          "先等它们退下，一直占着再换主机或少开进程", False))
        self.assertEqual(S["code"], "cpu_other")
        self.assertEqual(self.m.place(self.job(cpus=7, cpu_src="提示值"), self.m.sim_snapshot(S, None), self.NOW)[1], "CPU 不够（labmon 之外占着）")
        self.assertEqual(self.both(self.job(cpus=9, cpu_src="提示值"), S)[1:],                    # 比配额还多：真放不下
                         ("放不下：要 9 核（提示值），这台容器配额只有 8 核；换配额大的主机或少开进程", False))
        self.assertEqual(S["code"], "nofit_cpu")
        self.assertEqual(self.m.place(self.job(cpus=9, cpu_src="提示值"), self.m.sim_snapshot(S, None), self.NOW)[1], "放不下（要的核数比容器配额还多）")
        hist = self.job(cpus=9, cpu_src="同名 近 1 次峰值 ×1.1")
        self.assertEqual(self.m.cpu_need(hist, S)[0], 6)                                           # 按历史估的：超过全停时能给的 6.5 核按整份，全停时照放
        self.assertEqual(self.both(hist, dict(S, jobs=[]))[0][0]["uuid"], "GPU-a")
        self.assertEqual(self.both(hist, S)[1:], ("CPU 不够：要 6 核（同名 近 1 次峰值 ×1.1；估计 9 核，封顶为 6 核（labmon 全停时能给的）），按记账只剩 0.5 核（配额 8：在跑 1 个记 6 核；labmon 之外占 1.5）", True))
        self.assertEqual(self.both(self.job(cpus=99), self.snap([self.card(0)], [self.ran("r", ["GPU-a"], cpu=6.0)]))[0][0]["uuid"], "GPU-a")

    def test_cpus0_not_blocked_when_overbooked(self):
        # 记账超过可放（实测比估计多、labmon 之外的变多、封顶放进来的）时 cpu_free 是负的：写了 cpus=0 的（不记账）照放，
        # 真放行与推演一致，没有原因代码（不成屏障、不计 CPU 被挡、不告警）；要核的照样“CPU 不够”。全停时能给的也是负的同样照放
        S = self.snap([self.card(0)], [self.ran("r", ["GPU-a"], cpu=4.5), self.ran("r2", [], cpu=3.0)], cpu_cap=7, cpu_room=7.0)
        self.assertEqual(self.m.cpu_free(S), -0.5)
        for x in (self.job(ngpu=0, cpus=0, cpu_src="提示值"), self.job(cpus=0, cpu_src="提示值"), self.job("hold_x", ngpu=1, cpus=0, hold=True)):
            cards, why, res = self.both(x, S)
            self.assertEqual((cards is not None, why, res, S["code"]), (True, None, False, None), x["name"])
        self.assertEqual(self.both(self.job(ngpu=0, cpus=1, cpu_src="提示值"), S)[1:], ("CPU 不够：要 1 核（提示值），按记账只剩 0.0 核（配额 7：在跑 2 个记 7.5 核）", True))
        S = dict(S, cpu_room=-0.5, jobs=[])                                                        # 借来的主机：对方用的超过了配额
        self.assertEqual(self.both(self.job(ngpu=0, cpus=0, cpu_src="提示值"), S)[0], [])
        self.assertIsNone(S["code"])

    def test_gpu_count_and_vram_shortages_have_distinct_reasons(self):
        x = self.job(ngpu=2, vram=2)
        one = self.snap([self.card(0, total=46068)])
        restricted = self.snap([self.card(0), self.card(1)])
        mixed = self.snap([self.card(0), self.card(1, total=2048)])
        for job, S, full, short in (
            (x, one, "放不下：要 2 张 GPU，这台只检测到 1 张；换有足够卡数的主机或减少用卡数", "放不下（GPU 卡数不足：要 2 张，只有 1 张）"),
            (dict(x, allowed=[0]), restricted, "放不下：要 2 张 GPU，这台检测到 2 张，清单限制后只有 1 张可选；调整清单的选卡范围或减少用卡数",
             "放不下（GPU 卡数不足：要 2 张，只有 1 张）"),
            (x, mixed, "放不下：要 2 张 GPU，每张要显存 2 GiB（提示值，另留 1 GiB），只有 1 张满足；换有足够显存和卡数的主机或拆小",
             "放不下（显存够的卡数不足：要 2 张，只有 1 张）"),
        ):
            with self.subTest(full=full):
                self.assertEqual(self.both(job, S), (None, full, False))
                self.assertEqual(self.m.place(job, self.m.sim_snapshot(S, None), self.NOW), (None, short, False))

    def test_memory_and_no_gpu(self):
        S = self.snap([self.card(0)], [self.ran("r", ["GPU-a"], ram=50.0)])
        self.assertEqual(self.m.ram_free(S), 40.0)
        self.assertEqual(self.both(self.job(ram=33.0), S)[1:], ("内存不够：要 33 GiB（提示值，另留 8），按记账只剩 40 GiB", True))
        self.assertEqual(self.m.place(self.job(ram=33.0), self.m.sim_snapshot(S, None), self.NOW)[1], "内存不够")
        self.assertEqual(self.both(self.job(), self.snap([]))[1:], ("看不到 GPU（nvidia-smi 无输出）", False))
        self.assertEqual(self.both(self.job(ngpu=0), self.snap([], room=None, margin=None, limit=None))[0], [])
        for code in self.m.WHY:                                                                    # 两种说法都能拼出来
            kw = {k: 1 for k in ("ram", "margin", "limit", "vram", "ngpu", "max", "n", "lim", "left", "cpus", "cap", "busy", "warm", "count")}
            kw.update({k: "x" for k in ("src", "taken", "tag", "name", "note", "who", "names", "kept", "idx", "held", "owner", "ka", "ka_s", "gang", "at", "available", "advice", "host", "eta")})
            self.assertTrue(self.m.why_text(code, True, **kw) and self.m.why_text(code, False, **kw), code)


class GpuCpuReserveTest(unittest.TestCase):
    """Issue #225：GPU 主机保底 CPU 核、纯 CPU 自动封顶与降 nice、纯 CPU 超核时的 GPU 有限弹性放行。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name).resolve()
        self.m = load_worker({"LABMON_HOME": str(self.d / "home"), "LABMON_LOCAL": str(self.d / "local"),
                              "LABMON_SLOTS": str(self.d / "slots"), "LABMON_TICK": "1"})
        self.now = 1_000_000.0

    def tearDown(self):
        self.tmp.cleanup()

    def card(self, i, free=45000.0, total=46068.0, other=0.0):
        return {"i": i, "uuid": "GPU-%s" % chr(97 + i), "total": total, "free": free, "keep": 0.0, "other": other, "ka": False}

    def job(self, name="j", ngpu=1, cpus=1, cpu_src="提示值", vram=1.0, ram=1.0, dur=60.0, excl=None, hold=False, allowed=None):
        return {"key": "k:" + name, "lane": "k:" + name, "name": name, "project": "pa", "ngpu": ngpu,
                "vram": vram if ngpu else 0.0, "src": "提示值", "ram": ram, "ram_src": "提示值",
                "cpus": cpus, "cpu_src": cpu_src, "excl": excl, "tag": None, "dur": dur,
                "hold": hold, "deps": [], "deps_any": [], "allowed": allowed, "cards": float(ngpu), "gang": None}

    def ran(self, name, gpus=(), cpu=1.0, ngpu=None, project="pa", hold=False, t1=None):
        ng = len(gpus) if ngpu is None else ngpu
        return {"key": "r:" + name, "lane": "r:" + name, "name": name, "project": project, "t0": self.now - 60, "t1": t1,
                "gpus": list(gpus), "vram": {u: 1024.0 for u in gpus}, "ram": 1.0, "cpu": float(cpu),
                "excl": None, "tag": None, "hold": hold, "ngpu": ng, "use": {"cores": float(cpu)}, "cards": float(ng)}

    def snap(self, cards, jobs=(), cpu_cap=17, cpu_room=None, owner=(), gp=(), ext=()):
        return {"cards": [dict(c) for c in cards], "limit": 100.0, "room": 90.0, "margin": 8.0,
                "cpu_cap": cpu_cap, "cpu_room": float(cpu_cap) if cpu_room is None and cpu_cap is not None else cpu_room,
                "jobs": [dict(j) for j in jobs], "ext": list(ext), "gp": list(gp), "cpu": None, "holds": {}, "tags": {},
                "owner": set(owner), "who": "labmon 之外的进程", "kept": False, "cut": None, "brief": False,
                "gholds": {}, "gangs": {}, "gfirst": {}}

    def test_reserve_limit_and_nice_pure_helpers(self):
        # 唯一实现纯函数边界：17 核 1 卡留 2 核、16 核 2 卡留 4 核、3 核 1 卡配额太小不扣、无 GPU 机不扣不降 nice
        c1, c2, c4 = [self.card(0)], [self.card(0), self.card(1)], [self.card(i) for i in range(4)]
        self.assertEqual(self.m.gpu_cpu_reserve(c1, 17), 2)
        self.assertEqual(self.m.gpu_cpu_reserve(c2, 16), 4)
        self.assertEqual(self.m.gpu_cpu_reserve(c4, 17), 4)       # cap // 4 封顶
        self.assertEqual(self.m.gpu_cpu_reserve(c1, 3), 0)        # 小配额不过度挤压纯 CPU
        self.assertEqual(self.m.gpu_cpu_reserve([], 17), 0)       # 无 GPU 主机不扣保底
        self.assertEqual(self.m.gpu_cpu_reserve(c1, None), 0)     # 无 CPU 配额不扣
        self.assertEqual(self.m.cpu_limit(17, ngpu=0, cards=c1), 15)
        self.assertEqual(self.m.cpu_limit(17, ngpu=1, cards=c1), 17)
        self.assertEqual(self.m.cpu_limit(17, ngpu=0, cards=[]), 17)
        self.assertEqual(self.m.cpu_give(16, 17, ngpu=0, cards=c1), 15)
        self.assertEqual(self.m.cpus_export(16, 17, ngpu=0, cards=c1), 15)
        self.assertEqual(self.m.cpu_give(16, 17, ngpu=0, cards=[]), 16)
        self.assertEqual(self.m.cpu_only_nice(0, c1), self.m.CPU_ONLY_NICE)
        self.assertEqual(self.m.cpu_only_nice(1, c1), 0)
        self.assertEqual(self.m.cpu_only_nice(0, []), 0)
        self.assertEqual(self.m.cpu_only_nice(0, c1, hold=True), 0)

    def test_17core_1gpu_cpu_only_caps_at_15_and_gpu_enters_immediately(self):
        # 17 核 1 卡：纯 CPU 申明 cpus=16 自动封顶为 15 核（不报 nofit_cpu），后续 GPU 2 核秒进，再来的纯 CPU 1 核被保底核挡住；
        # 超过整机容器配额 17（如 cpus=20）仍报 nofit_cpu；无 GPU 机 16 核原样放行不扣保底。
        S = self.snap([self.card(0)], cpu_cap=17)
        cpu16 = self.job("c16", ngpu=0, cpus=16, cpu_src="提示值")
        n, src = self.m.cpu_need(cpu16, S)
        self.assertEqual(n, 15)
        self.assertIn("为 GPU 保底留 2 核，封顶为 15 核", src)
        cs, why, res = self.m.place(cpu16, S, self.now)
        self.assertEqual((cs, why, res), ([], None, False))
        # 按 acct_job 记账进快照：记 15 核
        S["jobs"].append(self.m.acct_job(cpu16, cs, self.now, self.now + 3600, S["cpu_cap"], S["cards"]))
        self.assertEqual(S["jobs"][0]["cpu"], 15.0)
        # 再来纯 CPU 1 核：被 2 核 GPU 保底挡住（正常排队 code=cpu）
        c1 = self.job("c1", ngpu=0, cpus=1, cpu_src="提示值")
        cs2, why2, res2 = self.m.place(c1, S, self.now)
        self.assertIsNone(cs2)
        self.assertTrue(res2)
        self.assertEqual(S["code"], "cpu")
        self.assertIn("为 GPU 预留 2 核", why2)
        # GPU 任务要 2 核：直接秒进（不需要弹性放行，本来就留了 2 核）
        g2 = self.job("g2", ngpu=1, cpus=2, cpu_src="提示值")
        csg, whyg, resg = self.m.place(g2, S, self.now)
        self.assertEqual([c["uuid"] for c in csg], ["GPU-a"])
        self.assertIsNone(whyg)
        self.assertFalse(resg)
        self.assertIsNone(S.get("flex"))
        # 超整机容器配额 17 的纯 CPU 申明仍报 nofit_cpu
        S_empty = self.snap([self.card(0)], cpu_cap=17)
        cs_big, why_big, res_big = self.m.place(self.job("c20", ngpu=0, cpus=20, cpu_src="提示值"), S_empty, self.now)
        self.assertIsNone(cs_big)
        self.assertFalse(res_big)
        self.assertEqual(S_empty["code"], "nofit_cpu")
        self.assertIn("容器配额只有 17 核", why_big)
        # 无 GPU 主机：纯 CPU 16 核不扣保底，后续纯 CPU 1 核照进
        S_nogpu = self.snap([], cpu_cap=17)
        self.assertEqual(self.m.cpu_need(cpu16, S_nogpu), (16, "提示值"))
        cs_ng, _, _ = self.m.place(cpu16, S_nogpu, self.now)
        self.assertEqual(cs_ng, [])
        S_nogpu["jobs"].append(self.m.acct_job(cpu16, cs_ng, self.now, None, S_nogpu["cpu_cap"], S_nogpu["cards"]))
        self.assertEqual(S_nogpu["jobs"][0]["cpu"], 16.0)
        self.assertEqual(self.m.place(c1, S_nogpu, self.now)[0], [])

    def test_multi_cpu_only_and_gpu_already_using_reserve(self):
        # 多个纯 CPU 任务合占不越过 15 核；当在跑 GPU 任务已占 >= 2 核时，不重复扣保底、不浪费余核
        S = self.snap([self.card(0)], [self.ran("c1", [], cpu=6.0, ngpu=0), self.ran("c2", [], cpu=6.0, ngpu=0)], cpu_cap=17)
        self.assertEqual(self.m.cpu_free_for(self.job("c3", ngpu=0, cpus=4), S), (3.0, 2.0))
        self.assertIsNone(self.m.place(self.job("c3", ngpu=0, cpus=4), S, self.now)[0])
        self.assertEqual(self.m.place(self.job("c3", ngpu=0, cpus=3), S, self.now)[0], [])
        # 8 核 1 卡、GPU 已用 6 核（>= 2 核保底）：剩余 2 核纯 CPU 可直接用
        S_gpu = self.snap([self.card(0)], [self.ran("g", ["GPU-a"], cpu=6.0, ngpu=1)], cpu_cap=8)
        self.assertEqual(self.m.cpu_free_for(self.job("c2", ngpu=0, cpus=2), S_gpu), (2.0, 0.0))
        self.assertEqual(self.m.place(self.job("c2", ngpu=0, cpus=2), S_gpu, self.now)[0], [])

    def test_gpu_flex_admission_and_anti_oversell_guards(self):
        # 17 核 1 卡：纯 CPU 实测超核占 16.8 核（cpu_free=0.2），GPU 空闲：
        # 1 核或 2 核 GPU 任务在保底 2 核范围内弹性放行并带 S["flex"] 说明；
        # 超保底（4 核）、累计已达 2 核、目标卡非空、非纯 CPU 挤满、外部占满、整机独占均不触发弹性放行。
        S = self.snap([self.card(0)], [self.ran("c_over", [], cpu=16.8, ngpu=0)], cpu_cap=17)
        self.assertAlmostEqual(self.m.cpu_free(S), 0.2, 2)
        cs, why, res = self.m.place(self.job("g1", ngpu=1, cpus=1), S, self.now)
        self.assertEqual([c["uuid"] for c in cs], ["GPU-a"])
        self.assertIsNone(why)
        self.assertFalse(res)
        self.assertIn("弹性放行", S["flex"])
        self.assertIn("1/2 核", S["flex"])
        # 超保底核（要 3 核 > 2 核）：拒绝
        cs3, why3, res3 = self.m.place(self.job("g3", ngpu=1, cpus=3), S, self.now)
        self.assertIsNone(cs3)
        self.assertTrue(res3)
        self.assertIsNone(S["flex"])
        self.assertIn("CPU 不够", why3)
        # 整机独占：拒绝弹性放行
        self.assertIsNone(self.m.place(self.job("gx", ngpu=1, cpus=1, excl="host"), S, self.now)[0])
        # 卡上已有 GPU 任务（卡不空闲）：不弹性放行同卡硬塞
        S_busy_card = self.snap([self.card(0)], [self.ran("c_over", [], cpu=16.8, ngpu=0), self.ran("g0", ["GPU-a"], cpu=1.0, ngpu=1)], cpu_cap=17)
        self.assertIsNone(self.m.place(self.job("g_more", ngpu=1, cpus=1), S_busy_card, self.now)[0])
        # 2 卡 16 核（rsv=4）：卡 0 忙着 2 核，纯 CPU 超核到 13.8 核，卡 1 空闲 -> 2 核 GPU 弹性放行到卡 1（共 4/4 核），再来 1 核超过 4 核拒绝
        S2 = self.snap([self.card(0), self.card(1)],
                       [self.ran("g0", ["GPU-a"], cpu=2.0, ngpu=1), self.ran("c_over", [], cpu=13.8, ngpu=0)], cpu_cap=16)
        cs_c1, _, _ = self.m.place(self.job("g_c1", ngpu=1, cpus=2), S2, self.now)
        self.assertEqual([c["uuid"] for c in cs_c1], ["GPU-b"])
        self.assertIn("4/4 核", S2["flex"])
        S2["jobs"].append(self.m.acct_job(self.job("g_c1", ngpu=1, cpus=2), cs_c1, self.now, None, S2["cpu_cap"], S2["cards"]))
        self.assertIsNone(self.m.place(self.job("g_over", ngpu=1, cpus=1), S2, self.now)[0])
        # 非纯 CPU 挤满（GPU 自己占满 16.8 核，无纯 CPU 任务）：不弹性放行
        S_gpu_full = self.snap([self.card(0), self.card(1)], [self.ran("g_big", ["GPU-a"], cpu=16.8, ngpu=1)], cpu_cap=17)
        self.assertIsNone(self.m.place(self.job("g_wait", ngpu=1, cpus=1), S_gpu_full, self.now)[0])
        # 借来主机/外部进程占满（cpu_room=0.5 < n=1）：不弹性放行，绝不挤占外部或对方预留
        S_ext = self.snap([self.card(0)], [self.ran("c_over", [], cpu=16.0, ngpu=0)], cpu_cap=17, cpu_room=0.5)
        self.assertIsNone(self.m.place(self.job("g1", ngpu=1, cpus=1), S_ext, self.now)[0])
        # cpu_room 很小时（1 核），历史估计 10 核的 GPU 任务会被 cpu_need 封顶为 1 核，
        # 但启动后实际导出与记账仍为 10 核，gpu_cpu_flex 必须按实际记账核数校验、拒绝弹性放行；真正 1 核 GPU 任务照常放行
        S_small = self.snap([self.card(0)], [self.ran("c1", [], cpu=1.0, ngpu=0)], cpu_cap=17, cpu_room=1.0)
        g10 = self.job("g10", ngpu=1, cpus=10, cpu_src="同名")
        self.assertEqual(self.m.cpu_need(g10, S_small)[0], 1)
        self.assertIsNone(self.m.place(g10, S_small, self.now)[0])
        self.assertIsNone(S_small["flex"])
        g1_real = self.job("g1_real", ngpu=1, cpus=1, cpu_src="同名")
        self.assertEqual([c["uuid"] for c in self.m.place(g1_real, S_small, self.now)[0]], ["GPU-a"])
        self.assertIn("1/2 核", S_small["flex"])

    def test_cpu_only_tick_snapshot_keeps_host_gpu_reserve(self):
        # 回归测试：当一轮只有纯 CPU 请求时，gpu_state() 返回 gpus=[] 传入 snapshot(limits, [], [])，
        # S["cards"] 为空，但 S["ngpus"] 仍保留主机实际 GPU 卡数，保底 2 核不失效：
        # 17 核 1 卡机上 c16(cpus=16) 封顶 15 核放行并导出 LABMON_CPUS=15，同轮 c2(cpus=2) 被挡住，不侵占 GPU 保底核。
        w = self.m.Worker("t")
        os.makedirs(w.p.dir, exist_ok=True)
        w.info = {"gpus": [{"i": 0, "uuid": "GPU-a", "name": "fake", "total": 46068.0, "free": 45000.0}],
                  "cpu_quota": 17.0, "mem": {"limit": 100.0, "anon": 5.0}}
        S = w.snapshot({}, gpus=[], gp=[])
        self.assertEqual(S["cards"], [])
        self.assertEqual(S["ngpus"], 1)
        self.assertEqual(self.m.snap_ngpus(S), 1)
        c16 = self.job("c16", ngpu=0, cpus=16, cpu_src="提示值")
        self.assertEqual(self.m.cpu_need(c16, S)[0], 15)
        cs1, why1, _ = self.m.place(c16, S, self.now)
        self.assertEqual(cs1, [])
        self.assertIsNone(why1)
        # 记账后 c16 占 15 核（与 Worker.acct 一致），剩余 2 核为 GPU 保底，第二个纯 CPU 2 核（乃至 1 核）都应被挡住
        w.running["q1"] = {"key": "q1", "name": "c16", "ngpu": 0, "gpus": [], "t0": self.now,
                           "est": {"ram": 1.0, "vram": 0.0, "cpus": 16, "cpu_src": "提示值"}, "use": {}}
        S2 = w.snapshot({}, gpus=[], gp=[])
        self.assertEqual(S2["jobs"][0]["cpu"], 15.0)
        self.assertEqual(self.m.cpu_free_for(self.job("c2", ngpu=0, cpus=2, cpu_src="提示值"), S2), (0.0, 2.0))
        cs2, why2, res2 = self.m.place(self.job("c2", ngpu=0, cpus=2, cpu_src="提示值"), S2, self.now)
        self.assertIsNone(cs2)
        self.assertTrue(res2)
        self.assertIn("为 GPU 预留 2 核", why2)
        # 此时来一个 2 核 GPU 任务（带查卡列表）照常秒进
        S3 = w.snapshot({}, gpus=[(0, "GPU-a", 45000.0)], gp=[])
        cs3, why3, _ = self.m.place(self.job("g2", ngpu=1, cpus=2, cpu_src="提示值"), S3, self.now)
        self.assertEqual([c["uuid"] for c in cs3], ["GPU-a"])
        self.assertIsNone(why3)

    def test_simulate_and_fit_consistent_with_place(self):
        # 推演（simulate）、fit（FitHost.open）与真放行（place）共用同一套纯函数，结论一致
        S = self.snap([self.card(0)], [self.ran("c_over", [], cpu=16.8, ngpu=0, t1=self.now + 3600)], cpu_cap=17)
        # 1) 推演：1 核 GPU 任务在 t=now 立刻弹性放行，3 核 GPU 任务排在纯 CPU 结束（t=now+3600）之后
        q_g1 = {"key": "q1", "kind": "queue", "project": "pb", "allowed": None, "since": self.now, "jobs": [self.job("g1", ngpu=1, cpus=1, dur=30.0)]}
        q_g3 = {"key": "q3", "kind": "queue", "project": "pc", "allowed": None, "since": self.now, "jobs": [self.job("g3", ngpu=1, cpus=3, dur=30.0)]}
        out, stuck = self.m.simulate(self.now, S, [q_g1, q_g3], set())
        self.assertEqual(stuck, {})
        by_name = {e["name"]: e["t0"] for e in out}
        self.assertEqual(by_name["g1"], self.now)
        self.assertEqual(by_name["g3"], self.now + 3600)
        # 2) 推演：空 17 核 1 卡机上纯 CPU 申明 16 核与 GPU 2 核同时在 t=now 放行，纯 CPU 记 15 核、第二个纯 CPU 排在其后
        S0 = self.snap([self.card(0)], [], cpu_cap=17)
        q_c1 = {"key": "qc1", "kind": "queue", "project": "pa", "allowed": None, "since": self.now, "jobs": [self.job("c16", ngpu=0, cpus=16, dur=60.0)]}
        q_c2 = {"key": "qc2", "kind": "queue", "project": "pa", "allowed": None, "since": self.now, "jobs": [self.job("c2", ngpu=0, cpus=1, dur=10.0)]}
        q_g2 = {"key": "qg2", "kind": "queue", "project": "pb", "allowed": None, "since": self.now, "jobs": [self.job("g2", ngpu=1, cpus=2, dur=30.0)]}
        out2, stuck2 = self.m.simulate(self.now, S0, [q_c1, q_c2, q_g2], set())
        self.assertEqual(stuck2, {})
        t0s = {e["name"]: e["t0"] for e in out2}
        self.assertEqual((t0s["c16"], t0s["g2"], t0s["c2"]), (self.now, self.now, self.now + 3600))
        # 3) FitHost.open 与真放行一致：17 核 1 卡空机，纯 CPU cpus=16（有历史记录避免 solo_host）放行并记 15 核，随后 GPU 2 核放得下
        st = {"t": self.now, "info": {"gpus": [{"i": 0, "uuid": "GPU-a", "name": "fake", "total": 46068.0, "free": 45000.0}],
                                      "mem": {"limit": 100.0}, "cpu_quota": 17.0, "nproc": 64},
              "room": {"ram": 90.0, "margin": 8.0, "gpus": {"GPU-a": 45000.0}, "cpu": 17.0, "cpu_cap": 17, "other_cpu": 0.0, "keep": {}, "owner": []},
              "running": [], "external": [], "gpu_procs": [], "limits": {}, "overrides": [], "util10": {}}
        hist = [usage_row("c16", "pa", 100, 700, ram_peak=1.0, cores_peak=15.0, gpus=[]),
                usage_row("g2", "pb", 100, 700, ram_peak=1.0, vram_peak=2048.0, cores_peak=2.0, gpus=["GPU-a"])]
        fh = self.m.FitHost("t", st, hist, {})
        q_cpu = {"key": "q_cpu", "root": str(self.d), "jobs": "q.txt", "project": "pa", "gpus": None, "_host": "t"}
        q_gpu = {"key": "q_gpu", "root": str(self.d), "jobs": "g.txt", "project": "pb", "gpus": None, "_host": "t"}
        r1, e1, x1 = fh.req(q_cpu, "c16", "true   # gpus=0 cpus=16 ram=1", None)
        say1, why1 = fh.open(r1, e1, x1, self.now)
        self.assertIsNone(why1)
        self.assertIn("15 核", say1)
        self.assertEqual(fh.S["jobs"][0]["cpu"], 15.0)
        r2, e2, x2 = fh.req(q_gpu, "g2", "true   # gpus=1 cpus=2 vram=2 ram=1", None)
        say2, why2 = fh.open(r2, e2, x2, self.now)
        self.assertIsNone(why2)
        self.assertIn("卡 0", say2)
        # 4) FitHost 在纯 CPU 实测超核 16.8 核时也能对 1 核 GPU 任务弹性放行
        st_over = dict(st, room=dict(st["room"], cpu=0.2),
                       running=[{"name": "c_over", "project": "pa", "t0": self.now - 60, "gpus": [], "acct": {"ram": 1.0, "vram": 0, "cpu": 16.8}, "use": {"cores": 16.8}}])
        fh_over = self.m.FitHost("t", st_over, hist, {})
        r3, e3, x3 = fh_over.req(q_gpu, "g2", "true   # gpus=1 cpus=2 vram=2 ram=1", None)
        say3, why3 = fh_over.open(r3, e3, x3, self.now)
        self.assertIsNone(why3)
        self.assertIn("卡 0", say3)

    def test_start_and_slot_apply_capped_labmon_cpus_and_nice(self):
        # 17 核 1 卡启动纯 CPU 清单任务：LABMON_CPUS 自动封顶 15 且进程 nice 提升 +10；
        # 无 GPU 机启动纯 CPU：LABMON_CPUS 保持 16 且不降 nice；
        # 缺少 nice 命令与 setpriority 权限受限时静默降级不崩启动；单元申请 .ok 带 nice 并在 exec 前应用。
        w = self.m.Worker("t")
        os.makedirs(w.p.dir, exist_ok=True)
        root = self.d / "proj"
        (root / "jobs").mkdir(parents=True)
        (root / "state").mkdir()
        (root / "logs").mkdir()
        q = {"key": "q", "root": str(root), "jobs": "jobs/q.txt", "jobs_path": str(root / "jobs" / "q.txt"),
             "state": str(root / "state"), "logs": str(root / "logs"), "env": None, "project": "pa", "gpus": None, "stop": "term", "par": 1}
        base_nice = os.nice(0)
        py_cmd = "%s -c 'import os; print(os.environ[\"LABMON_CPUS\"], os.nice(0))'" % sys.executable

        def run_one(name, gpus_info, ngpu=0, cpus=16):
            w.info = {"gpus": gpus_info, "cpu_quota": 17.0, "mem": {"limit": 100.0, "anon": 5.0}}
            job = {"key": name, "name": name, "cmd": py_cmd + " > %s.out" % name, "ngpu": ngpu, "vram": 0.0, "ram": 1.0,
                   "cpus": cpus, "excl": None, "tag": None, "est": {"vram": 0.0, "ram": 1.0, "cpus": cpus, "cpu_src": "提示值"}}
            w.running.clear()
            (root / "state" / "current").unlink(missing_ok=True)
            self.assertIsNone(w.start(q, job, [{"i": 0, "uuid": "GPU-a"}] if ngpu else []))
            t = time.time()
            while not (root / "state" / (name + ".rc")).exists() and time.time() - t < 10:
                time.sleep(0.05)
            self.assertEqual((root / "state" / (name + ".rc")).read_text().strip(), "0")
            parts = (root / (name + ".out")).read_text().strip().split()
            return int(parts[0]), int(parts[1])

        gpu_list = [{"i": 0, "uuid": "GPU-a", "name": "fake", "total": 46068.0, "free": 45000.0}]
        # GPU 主机 + 纯 CPU 16 核 -> 封顶 15 核、nice +10
        cpus_gpu_host, nice_gpu_host = run_one("cpu_on_gpu", gpu_list, ngpu=0, cpus=16)
        self.assertEqual(cpus_gpu_host, 15)
        self.assertGreaterEqual(nice_gpu_host, min(19, base_nice + self.m.CPU_ONLY_NICE))
        # GPU 主机 + GPU 任务 16 核 -> 不封顶、不降 nice
        cpus_gpu_job, nice_gpu_job = run_one("gpu_on_gpu", gpu_list, ngpu=1, cpus=16)
        self.assertEqual(cpus_gpu_job, 16)
        self.assertEqual(nice_gpu_job, base_nice)
        # 无 GPU 主机 + 纯 CPU 16 核 -> 不封顶、不降 nice
        cpus_no_gpu, nice_no_gpu = run_one("cpu_on_cpu", [], ngpu=0, cpus=16)
        self.assertEqual(cpus_no_gpu, 16)
        self.assertEqual(nice_no_gpu, base_nice)
        # 缺少 nice 命令且 setpriority 报权限拒绝时，任务依然正常启动成功
        with mock.patch("shutil.which", return_value=None), mock.patch("os.setpriority", side_effect=PermissionError("denied")):
            cpus_fb, nice_fb = run_one("cpu_fallback", gpu_list, ngpu=0, cpus=16)
        self.assertEqual(cpus_fb, 15)
        self.assertEqual(nice_fb, base_nice)
        # 带 .env（含变量与 shell 函数）、含引号命令、非零退出码在 nice 包装下原样生效，且启动瞬间即被 alive_job 识别
        env_file = root / "env.sh"
        env_file.write_text("MY_TAG='a b'\nmy_fn() { echo \"fn:$MY_TAG\"; }\n")
        q_env = dict(q, env=str(env_file))
        w.info = {"gpus": gpu_list, "cpu_quota": 17.0, "mem": {"limit": 100.0, "anon": 5.0}}
        w.running.clear()
        (root / "state" / "current").unlink(missing_ok=True)
        j_env = {"key": "cpu_env", "name": "cpu_env", "cmd": "my_fn > cpu_env.out; exit 7", "ngpu": 0, "vram": 0.0, "ram": 1.0,
                 "cpus": 4, "excl": None, "tag": None, "est": {"vram": 0.0, "ram": 1.0, "cpus": 4, "cpu_src": "提示值"}}
        self.assertIsNone(w.start(q_env, j_env, []))
        t = time.time()
        while not (root / "state" / "cpu_env.rc").exists() and time.time() - t < 10:
            time.sleep(0.05)
        self.assertEqual((root / "state" / "cpu_env.rc").read_text().strip(), "7")
        self.assertEqual((root / "cpu_env.out").read_text().strip(), "fn:a b")
        # 启动后立即检查 alive_job（无二次 execve 竞态）
        w.running.clear()
        (root / "state" / "current").unlink(missing_ok=True)
        j_alive = {"key": "cpu_alive", "name": "cpu_alive", "cmd": "sleep 5", "ngpu": 0, "vram": 0.0, "ram": 1.0,
                   "cpus": 2, "excl": None, "tag": None, "est": {"vram": 0.0, "ram": 1.0, "cpus": 2, "cpu_src": "提示值"}}
        self.assertIsNone(w.start(q, j_alive, []))
        j_run = next(iter(w.running.values()))
        pid_alive = j_run["pid"]
        try:
            self.assertTrue(w.alive_job(j_run))
        finally:
            try:
                os.killpg(pid_alive, signal.SIGKILL)
            except OSError:
                pass
            try:
                os.waitpid(pid_alive, 0)
            except OSError:
                pass
        # 单元申请 grant：GPU 机纯 CPU 写 nice=10 与封顶 cpus=15 到 .ok；无 GPU 机不写 nice
        os.makedirs(self.m.SLOTS, exist_ok=True)
        w.info = {"gpus": gpu_list, "cpu_quota": 17.0}
        r_slot = {"key": "slot:s1", "id": "s1", "pid": os.getpid(), "project": "pa", "name": "sc1", "ngpu": 0,
                  "est": {"vram": 0.0, "ram": 1.0, "cpus": 16, "cpu_src": "提示值"}}
        w.grant(r_slot, [])
        ok1 = json.loads((Path(self.m.SLOTS) / "s1.ok").read_text())
        self.assertEqual((ok1["cpus"], ok1["nice"]), (15, self.m.CPU_ONLY_NICE))
        w.info = {"gpus": [], "cpu_quota": 17.0}
        r_slot2 = dict(r_slot, key="slot:s2", id="s2", name="sc2")
        w.grant(r_slot2, [])
        ok2 = json.loads((Path(self.m.SLOTS) / "s2.ok").read_text())
        self.assertEqual(ok2["cpus"], 16)
        self.assertNotIn("nice", ok2)

    def test_cpu_line_shows_gpu_reserve_only_when_gpu_present(self):
        # cpu_line 在有 GPU 主机展示保底核与纯 CPU 上限及剩余；无 GPU 主机保持原格式
        st_gpu = {"info": {"cpu_quota": 17.0, "nproc": 64, "gpus": [{"i": 0, "uuid": "GPU-a"}]},
                  "room": {"cpu": 2.0, "cpu_cap": 17},
                  "running": [{"name": "c16", "gpus": [], "acct": {"cpu": 15.0}}]}
        line = self.m.cpu_line(st_gpu)
        self.assertIn("为 GPU 保底留 2 核，纯 CPU 上限 15 核", line)
        self.assertIn("还能给新任务 2 核（纯 CPU 最多 0 核）", line)
        # GPU 任务已用满 2 核保底时不再重复附括号
        st_gpu_used = dict(st_gpu, room={"cpu": 11.0, "cpu_cap": 17},
                           running=[{"name": "g6", "gpus": ["GPU-a"], "acct": {"cpu": 6.0}}])
        line2 = self.m.cpu_line(st_gpu_used)
        self.assertIn("为 GPU 保底留 2 核，纯 CPU 上限 15 核", line2)
        self.assertNotIn("纯 CPU 最多", line2)

    def test_dynamic_gpu_reserve_prevents_cpu_steal_in_handover_gap(self):
        # 17 核 + 1 卡主机：GPU par=3, cpus=2 已有 1 路在跑、另 2 路待跑；纯 CPU par=2, cpus=7 已有 1 路（7 核 / 8 核）在跑、
        # 第 2 路待跑。纯 CPU 项目 card_share=0 在 fair_key 排前，动态预留必须拦下第 2 路纯 CPU、放行 2 路待跑 GPU，
        # 且真放行（Worker.tick 的 admit 链路）与 simulate 推演结论完全一致。
        for cpu1_used in (7.0, 8.0):
            S = self.snap(
                [self.card(0, free=45000.0, total=46068.0)],
                [self.ran("g1", ["GPU-a"], cpu=2.0, ngpu=1, project="pg", t1=self.now + 3600),
                 self.ran("c1", [], cpu=cpu1_used, ngpu=0, project="pc", t1=self.now + 3600)],
                cpu_cap=17,
            )
            S["jobs"][0]["lane"] = "qg"
            S["jobs"][1]["lane"] = "qc"
            q_gpu = {
                "key": "qg", "kind": "queue", "project": "pg", "allowed": None, "since": self.now, "par": 3,
                "jobs": [
                    dict(self.job("g2", ngpu=1, cpus=2, vram=8.0, dur=60.0), project="pg"),
                    dict(self.job("g3", ngpu=1, cpus=2, vram=8.0, dur=60.0), project="pg"),
                ],
            }
            q_cpu = {
                "key": "qc", "kind": "queue", "project": "pc", "allowed": None, "since": self.now, "par": 2,
                "jobs": [
                    dict(self.job("c2", ngpu=0, cpus=7, dur=120.0), project="pc"),
                ],
            }
            # 1) simulate 推演：pg 已有高 GPU 用量、pc 用量为 0，pc 排前但仍让核给 g2/g3，g2/g3 在 t=now 放行，c2 排在 t+3600 之后
            out, stuck = self.m.simulate(self.now, S, [q_cpu, q_gpu], set(), use={"pg": 10.0, "pc": 0.0})
            self.assertEqual(stuck, {})
            t0s = {e["name"]: e["t0"] for e in out}
            self.assertEqual(t0s["g2"], self.now)
            self.assertEqual(t0s["g3"], self.now)
            self.assertEqual(t0s["c2"], self.now + 3600)

            # 2) 真放行链路（Worker + _gpu_probe_spec + admit + place）：结果与推演完全一致
            w = self.m.Worker("h_dyn")
            os.makedirs(w.p.dir, exist_ok=True)
            w.info = {"gpus": [{"i": 0, "uuid": "GPU-a", "name": "fake", "total": 46068.0, "free": 45000.0}],
                      "cpu_quota": 17.0, "mem": {"limit": 100.0, "anon": 5.0}}
            w.running = {
                "qg:g1": {"key": "qg:g1", "lane": "qg", "kind": "queue", "project": "pg", "name": "g1", "ngpu": 1,
                          "gpus": ["GPU-a"], "t0": self.now - 60,
                          "est": {"ram": 1.0, "vram": 8.0, "cpus": 2, "cpu_src": "提示值"}, "use": {"cores": 2.0}},
                "qc:c1": {"key": "qc:c1", "lane": "qc", "kind": "queue", "project": "pc", "name": "c1", "ngpu": 0,
                          "gpus": [], "t0": self.now - 60,
                          "est": {"ram": 1.0, "vram": 0.0, "cpus": 7, "cpu_src": "提示值"}, "use": {"cores": cpu1_used}},
            }
            w.par_hi["qg"] = (3, self.now - 10)   # 此前跑过 3 路，此刻属交接补位
            q_g_meta = {"key": "qg", "gpus": None, "par": 3}
            q_c_meta = {"key": "qc", "gpus": None, "par": 2}
            reqs = [
                {"key": "qc:c2", "kind": "queue", "q": q_c_meta, "project": "pc", "name": "c2", "ngpu": 0,
                 "excl": None, "tag": None, "dur": 120.0, "cut": 144.0, "since": self.now, "charge": 0.0,
                 "deps": [], "deps_any": [], "needs": [],
                 "est": {"vram": 0.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值", "cpus": 7, "cpu_src": "提示值"}},
                {"key": "qg:g2", "kind": "queue", "q": q_g_meta, "project": "pg", "name": "g2", "ngpu": 1,
                 "excl": None, "tag": None, "dur": 60.0, "cut": 72.0, "since": self.now, "charge": 1.0,
                 "deps": [], "deps_any": [], "needs": [],
                 "est": {"vram": 8.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值", "cpus": 2, "cpu_src": "提示值"}},
                {"key": "qg:g3", "kind": "queue", "q": q_g_meta, "project": "pg", "name": "g3", "ngpu": 1,
                 "excl": None, "tag": None, "dur": 60.0, "cut": 72.0, "since": self.now, "charge": 1.0,
                 "deps": [], "deps_any": [], "needs": [],
                 "est": {"vram": 8.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值", "cpus": 2, "cpu_src": "提示值"}},
            ]
            launched = []

            def fake_launch(r, cards):
                launched.append(r["name"])
                w.running[r["key"]] = {
                    "key": r["key"], "lane": r["q"]["key"], "kind": "queue", "project": r["project"], "name": r["name"],
                    "ngpu": r["ngpu"], "gpus": [c["uuid"] for c in cards], "t0": self.now,
                    "est": r["est"], "use": {},
                }
                return None

            rest_box = [()]

            def place_tick(r):
                snap = w.snapshot({}, gpus=[(0, "GPU-a", 45000.0)], gp=[])
                if self.m.job_ngpu(r) == 0:
                    snap["gpu_cpu_dyn"] = self.m.gpu_dyn_reserve(snap, rest_box[0], self.now,
                                                                 lambda q, sp: w._gpu_probe_spec(q, sp, self.now))
                return w.place(r, snap, launch=fake_launch)

            waits = self.m.admit(reqs, set(), self.m.POLICY, {"pg": 10.0, "pc": 0.0}, self.now,
                                 place_tick, lambda r: None, before=lambda r, rest: rest_box.__setitem__(0, rest))
            self.assertEqual(launched, ["g2", "g3"])
            self.assertEqual([r["name"] for r, _, _ in waits], ["c2"])
            self.assertIn("为 GPU 预留 4 核", waits[0][1])

    def test_dynamic_gpu_reserve_zero_when_no_fit_gpu_and_capped(self):
        # 1) 无待跑 GPU 时，纯 CPU 按原静态保底上限正常放行不浪费核
        S_busy_gpu = self.snap(
            [self.card(0, free=45000.0, total=46068.0)],
            [self.ran("g1", ["GPU-a"], cpu=2.0, ngpu=1, project="pg", t1=self.now + 3600),
             self.ran("c1", [], cpu=7.0, ngpu=0, project="pc", t1=self.now + 3600)],
            cpu_cap=17,
        )
        self.assertEqual(self.m.gpu_dyn_reserve(S_busy_gpu, [], self.now), 0.0)
        q_cpu = {"key": "qc", "kind": "queue", "project": "pc", "allowed": None, "since": self.now, "par": 2,
                 "jobs": [dict(self.job("c2", ngpu=0, cpus=7, dur=60.0), project="pc")]}
        out_no_gpu, stuck_no_gpu = self.m.simulate(self.now, S_busy_gpu, [q_cpu], set())
        self.assertEqual(stuck_no_gpu, {})
        self.assertEqual(out_no_gpu[0]["t0"], self.now)

        # 2) 待跑 GPU 显存不够（卡已满）或外部占卡（unacct）放不下新 GPU 任务时，动态预留为 0，纯 CPU 照常放行
        S_vram_full = self.snap(
            [self.card(0, free=4000.0, total=46068.0)],
            [self.ran("g1", ["GPU-a"], cpu=2.0, ngpu=1, project="pg", t1=self.now + 3600),
             self.ran("c1", [], cpu=7.0, ngpu=0, project="pc", t1=self.now + 3600)],
            cpu_cap=17,
        )
        S_vram_full["jobs"][0]["vram"] = {"GPU-a": 40000.0}
        g_big_vram = dict(self.job("g_big", ngpu=1, cpus=4, vram=20.0, dur=60.0), project="pg")
        self.assertEqual(self.m.gpu_dyn_reserve(S_vram_full, [g_big_vram], self.now), 0.0)
        q_gpu_full = {"key": "qg", "kind": "queue", "project": "pg", "allowed": None, "since": self.now,
                      "jobs": [g_big_vram]}
        out_full, stuck_full = self.m.simulate(self.now, S_vram_full, [q_cpu, q_gpu_full], set(), use={"pg": 10.0, "pc": 0.0})
        self.assertEqual(stuck_full, {})
        t0s_full = {e["name"]: e["t0"] for e in out_full}
        self.assertEqual(t0s_full["c2"], self.now)

        S_unacct = dict(S_busy_gpu, unacct={"GPU-a"}, unacct_info={"GPU-a": {"busy": True, "deduct": 2048.0, "why": "外部占卡"}})
        self.assertEqual(self.m.gpu_dyn_reserve(S_unacct, [dict(self.job("g2", ngpu=1, cpus=4, vram=8.0), project="pg")], self.now), 0.0)

        # 3) 待跑 GPU 核需求之和超整机 cpu_room - gpu_used 时封顶不超上限
        S_cap = self.snap([self.card(0), self.card(1)],
                          [self.ran("g0", ["GPU-a"], cpu=2.0, ngpu=1, project="pg")], cpu_cap=10, cpu_room=10.0)
        g_6a = dict(self.job("g6a", ngpu=1, cpus=6, vram=4.0), project="pg")
        g_6b = dict(self.job("g6b", ngpu=1, cpus=6, vram=4.0), project="pg")
        g_2c = dict(self.job("g2c", ngpu=1, cpus=2, vram=4.0), project="pg")
        # 已有 2 核 GPU，上限 10 -> 最多预留 8 核：g6a(6) 计入，g6b(6) 超 8 跳过，g2c(2) 计入，合计 8.0
        self.assertEqual(self.m.gpu_dyn_reserve(S_cap, [g_6a, g_6b, g_2c], self.now), 8.0)

    def test_dynamic_gpu_reserve_cpu_yield_does_not_become_barrier(self):
        # 关键防死锁：纯 CPU 待跑任务已等满 wait_cap（40 分钟 >= 30 分钟）且在 fair_key 排前，
        # 因让核给待跑 GPU 被挡下时绝不能成为挡住后续待跑 GPU 的公平份额屏障（真放行 + 推演均不死锁）。
        S = self.snap(
            [self.card(0, free=45000.0, total=46068.0)],
            [self.ran("g1", ["GPU-a"], cpu=2.0, ngpu=1, project="pg", t1=self.now + 3600),
             self.ran("c1", [], cpu=7.0, ngpu=0, project="pc", t1=self.now + 3600)],
            cpu_cap=17,
        )
        old_since = self.now - 2400.0   # 已等 40 分钟 >= cap(1800s)
        c2 = dict(self.job("c2", ngpu=0, cpus=7, dur=120.0), kind="queue", project="pc", since=old_since, charge=0.0)
        g2 = dict(self.job("g2", ngpu=1, cpus=2, vram=8.0, dur=60.0), kind="queue", project="pg", since=self.now, charge=1.0)
        g3 = dict(self.job("g3", ngpu=1, cpus=2, vram=8.0, dur=60.0), kind="queue", project="pg", since=self.now, charge=1.0)

        # 1) 直接走 admit + place（模拟真放行）：c2 不成屏障，g2/g3 顺利放行
        S_live = dict(S, jobs=[dict(j) for j in S["jobs"]], holds={}, gholds={}, gfirst={})
        launched = []
        rest_box = [()]

        def do_place(r):
            S_live["gpu_cpu_dyn"] = self.m.gpu_dyn_reserve(S_live, rest_box[0], self.now) if self.m.job_ngpu(r) == 0 else 0.0
            try:
                cs, why, res = self.m.place(r, S_live, self.now)
            finally:
                S_live["gpu_cpu_dyn"] = 0.0
            if cs is not None:
                launched.append(r["name"])
                S_live["jobs"].append(self.m.acct_job(r, cs, self.now, self.now + 3600, S_live["cpu_cap"], self.m.snap_ngpus(S_live)))
                return None
            return why, res

        waits = self.m.admit([c2, g2, g3], set(), self.m.POLICY, {"pg": 10.0, "pc": 0.0}, self.now,
                             do_place, shadow=lambda r: self.now, before=lambda r, rest: rest_box.__setitem__(0, rest))
        self.assertEqual(launched, ["g2", "g3"])
        self.assertEqual([r["name"] for r, _, _ in waits], ["c2"])
        self.assertFalse(waits[0][2].get("barrier"))

        # 2) simulate 推演同样不死锁：g2/g3 在 t=now 放行，c2 排在 t+3600
        q_cpu = {"key": "qc", "kind": "queue", "project": "pc", "allowed": None, "since": old_since, "par": 2,
                 "jobs": [dict(self.job("c2", ngpu=0, cpus=7, dur=120.0), project="pc")]}
        q_gpu = {"key": "qg", "kind": "queue", "project": "pg", "allowed": None, "since": self.now, "par": 3,
                 "jobs": [dict(self.job("g2", ngpu=1, cpus=2, vram=8.0, dur=60.0), project="pg"),
                          dict(self.job("g3", ngpu=1, cpus=2, vram=8.0, dur=60.0), project="pg")]}
        out, stuck = self.m.simulate(self.now, S, [q_cpu, q_gpu], set(), use={"pg": 10.0, "pc": 0.0})
        self.assertEqual(stuck, {})
        t0s = {e["name"]: e["t0"] for e in out}
        self.assertEqual((t0s["g2"], t0s["g3"], t0s["c2"]), (self.now, self.now, self.now + 3600))

        # 3) 对比：无待跑 GPU 时（dyn=0），纯 CPU 因静态保底核被挡仍保持 res=True（不破坏既有屏障契约）
        S_static = self.snap([self.card(0)], [self.ran("c15", [], cpu=15.0, ngpu=0)], cpu_cap=17)
        cs_st, why_st, res_st = self.m.place(self.job("c1", ngpu=0, cpus=1), S_static, self.now)
        self.assertIsNone(cs_st)
        self.assertTrue(res_st)
        self.assertIn("为 GPU 预留 2 核", why_st)

    def test_dynamic_gpu_reserve_parallel_ramp_vs_refill(self):
        # 并行清单初次爬坡（actual_n >= par_level）本轮受 PAR_STEP_S 最多加 1 行，只预留 1 路核；
        # 交接补位（actual_n < par_level）可同时补齐，预留全部可补位路数核。
        w = self.m.Worker("h_par")
        os.makedirs(w.p.dir, exist_ok=True)
        w.info = {"gpus": [{"i": 0, "uuid": "GPU-a", "name": "fake", "total": 46068.0, "free": 45000.0}],
                  "cpu_quota": 17.0, "mem": {"limit": 100.0, "anon": 5.0}}
        w.running = {
            "qg:g1": {"key": "qg:g1", "lane": "qg", "kind": "queue", "project": "pg", "name": "g1", "ngpu": 1,
                      "gpus": ["GPU-a"], "t0": self.now - 600,
                      "est": {"ram": 1.0, "vram": 8.0, "cpus": 2, "cpu_src": "提示值"}, "use": {"cores": 2.0}},
        }
        q_g_meta = {"key": "qg", "gpus": None, "par": 3}
        reqs = [
            {"key": "qg:g2", "kind": "queue", "q": q_g_meta, "project": "pg", "name": "g2", "ngpu": 1,
             "excl": None, "tag": None, "dur": 60.0, "cut": 72.0, "since": self.now, "charge": 1.0,
             "deps": [], "deps_any": [], "needs": [],
             "est": {"vram": 8.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值", "cpus": 2, "cpu_src": "提示值"}},
            {"key": "qg:g3", "kind": "queue", "q": q_g_meta, "project": "pg", "name": "g3", "ngpu": 1,
             "excl": None, "tag": None, "dur": 60.0, "cut": 72.0, "since": self.now, "charge": 1.0,
             "deps": [], "deps_any": [], "needs": [],
             "est": {"vram": 8.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值", "cpus": 2, "cpu_src": "提示值"}},
        ]
        snap = w.snapshot({}, gpus=[(0, "GPU-a", 45000.0)], gp=[])
        # 初次爬坡：par_hi 为空（par_level=1），只应预留 1 路（2.0 核）
        w.par_hi.clear()
        dyn_ramp = self.m.gpu_dyn_reserve(snap, reqs, self.now, lambda q, sp: w._gpu_probe_spec(q, sp, self.now))
        self.assertEqual(dyn_ramp, 2.0)
        # 交接补位：此前跑过 3 路（par_level=3），应预留全部 2 路（4.0 核）
        w.par_hi["qg"] = (3, self.now - 10)
        dyn_refill = self.m.gpu_dyn_reserve(snap, reqs, self.now, lambda q, sp: w._gpu_probe_spec(q, sp, self.now))
        self.assertEqual(dyn_refill, 4.0)

    def test_cpu_affinity_staggered_alloc_and_release(self):
        # 未绑 cpuset 的 Linux CFS 容器下，纯 CPU 任务按声明 cpus 错峰分配互不重叠的逻辑核，退出回收，不足时轮转补齐
        w = self.m.Worker("h0")
        os.makedirs(w.p.dir, exist_ok=True)
        root = self.d / "proj_aff"
        (root / "state").mkdir(parents=True)
        (root / "logs").mkdir()
        q = {"key": "q", "root": str(root), "jobs": "jobs/q.txt", "jobs_path": str(root / "jobs" / "q.txt"),
             "state": str(root / "state"), "logs": str(root / "logs"), "env": None, "project": "pa",
             "gpus": None, "stop": "term", "par": 4}
        w.info = {"gpus": [{"i": 0, "uuid": "GPU-a"}], "cpu_quota": 12.0, "mem": {"limit": 64.0, "anon": 4.0}}
        set_calls = []
        next_pid = [50000]

        def fake_popen(args, **kw):
            preexec = kw.get("preexec_fn")
            if preexec is not None:
                preexec()
            next_pid[0] += 1
            pr = mock.Mock()
            pr.pid = next_pid[0]
            return pr

        def fake_setaff(pid, mask):
            set_calls.append((pid, tuple(mask)))

        def mk_job(name, cpus, ngpu=0):
            return {"key": "q|" + name, "name": name, "cmd": "echo " + name, "ngpu": ngpu, "vram": 0.0, "ram": 1.0,
                    "cpus": cpus, "excl": None, "tag": None, "est": {"vram": 0.0, "ram": 1.0, "cpus": int(cpus or 0), "cpu_src": "提示值"}}

        with mock.patch.dict(os.environ, {"LABMON_OS": "linux"}), \
             mock.patch.object(self.m, "is_wsl", return_value=False), \
             mock.patch.object(self.m, "cpu_quota", return_value=12.0), \
             mock.patch.object(os, "sched_getaffinity", create=True, return_value=set(range(16))), \
             mock.patch.object(os, "sched_setaffinity", create=True, side_effect=fake_setaff), \
             mock.patch("subprocess.Popen", side_effect=fake_popen):
            self.assertIsNone(w.start(q, mk_job("c1", 4), []))
            self.assertIsNone(w.start(q, mk_job("c2", 4), []))
            self.assertIsNone(w.start(q, mk_job("c3", 2.2), []))  # ceil(2.2) == 3
            self.assertEqual(set_calls, [
                (0, (0, 1, 2, 3)),
                (0, (4, 5, 6, 7)),
                (0, (8, 9, 10)),
            ])
            self.assertEqual(w.cpu_aff["q|c1"], [0, 1, 2, 3])
            self.assertEqual(w.cpu_aff["q|c2"], [4, 5, 6, 7])
            self.assertEqual(w.cpu_aff["q|c3"], [8, 9, 10])
            # 退出回收 c1，释放 [0, 1, 2, 3]
            (root / "state" / "c1.rc").write_text("0\n")
            w.finish("q|c1")
            self.assertNotIn("q|c1", w.cpu_aff)
            # 再起 c4 声明 10 核（12 核 CFS + 1 GPU → 纯 CPU 上限 10 核）：当前空闲核 9 个全部优先挑出，剩余 1 个轮转补齐
            self.assertIsNone(w.start(q, mk_job("c4", 10), []))
            c4_mask = set(set_calls[-1][1])
            self.assertEqual(len(c4_mask), 10)
            self.assertTrue({0, 1, 2, 3, 11, 12, 13, 14, 15}.issubset(c4_mask))

    def test_cpu_affinity_respects_gpu_reserve_cap(self):
        # 16 核 CFS + 1 GPU（可见 32 核）：GPU 保底 2 核，纯 CPU 上限 14 核，gpus=0 cpus=16 绑核数应封顶为 14（与 LABMON_CPUS 一致）
        w = self.m.Worker("h0")
        os.makedirs(w.p.dir, exist_ok=True)
        w.info = {"gpus": [{"i": 0, "uuid": "GPU-a"}], "cpu_quota": 16.0}
        job16 = {"name": "c16", "ngpu": 0, "cpus": 16}
        with mock.patch.dict(os.environ, {"LABMON_OS": "linux"}), \
             mock.patch.object(self.m, "is_wsl", return_value=False), \
             mock.patch.object(self.m, "cpu_quota", return_value=16.0), \
             mock.patch.object(os, "sched_getaffinity", create=True, return_value=set(range(32))), \
             mock.patch.object(os, "sched_setaffinity", create=True):
            picked_gpu_host, _ = w._pick_cpu_affinity(job16)
            self.assertEqual(len(picked_gpu_host), 14)
            # self.info 未填 cpu_quota 时，回退使用 _cpu_affinity_pool 返回的真实 CFS quota（16 核留 1 核→15，再扣 GPU 保底 2 核→13）
            w.info = {"gpus": [{"i": 0, "uuid": "GPU-a"}]}
            picked_fallback_q, _ = w._pick_cpu_affinity(job16)
            self.assertEqual(len(picked_fallback_q), 13)
            # 无 GPU 主机（16 核 CFS，可见 32 核）：不扣 GPU 保底，cpus=16 绑 16 核，cpus=20 封顶到 16 核
            w.info = {"gpus": [], "cpu_quota": 16.0}
            picked_no_gpu, _ = w._pick_cpu_affinity(job16)
            self.assertEqual(len(picked_no_gpu), 16)
            picked_over, _ = w._pick_cpu_affinity({"name": "c20", "ngpu": 0, "cpus": 20})
            self.assertEqual(len(picked_over), 16)

    def test_cpu_affinity_skip_gpu_hold_zero_cpuset_and_non_linux(self):
        # GPU 任务、cpus=0 / 未声明 cpus、占位任务、已有 cpuset、无 CFS 配额、macOS、WSL2 均不绑核
        w = self.m.Worker("h0")
        os.makedirs(w.p.dir, exist_ok=True)
        root = self.d / "proj_aff_skip"
        (root / "state").mkdir(parents=True)
        (root / "logs").mkdir()
        q = {"key": "q", "root": str(root), "jobs": "jobs/q.txt", "jobs_path": str(root / "jobs" / "q.txt"),
             "state": str(root / "state"), "logs": str(root / "logs"), "env": None, "project": "pa",
             "gpus": None, "stop": "term", "par": 4}
        w.info = {"gpus": [{"i": 0, "uuid": "GPU-a"}], "cpu_quota": 8.0, "mem": {"limit": 64.0, "anon": 4.0}}
        seen_preexec = []
        next_pid = [51000]

        def fake_popen(args, **kw):
            seen_preexec.append(kw.get("preexec_fn"))
            next_pid[0] += 1
            pr = mock.Mock()
            pr.pid = next_pid[0]
            return pr

        def mk_job(name, cpus, ngpu=0):
            return {"key": "q|" + name, "name": name, "cmd": "echo " + name, "ngpu": ngpu, "vram": 0.0, "ram": 1.0,
                    "cpus": cpus, "excl": None, "tag": None, "est": {"vram": 0.0, "ram": 1.0, "cpus": int(cpus or 0), "cpu_src": "提示值"}}

        # Linux 未绑 cpuset 环境下，测试 GPU / cpus=0 / cpus=None / hold 跳过
        with mock.patch.dict(os.environ, {"LABMON_OS": "linux"}), \
             mock.patch.object(self.m, "is_wsl", return_value=False), \
             mock.patch.object(self.m, "cpu_quota", return_value=8.0), \
             mock.patch.object(os, "sched_getaffinity", create=True, return_value=set(range(16))), \
             mock.patch.object(os, "sched_setaffinity", create=True), \
             mock.patch("subprocess.Popen", side_effect=fake_popen):
            self.assertIsNone(w.start(q, mk_job("g1", 4, ngpu=1), [{"i": 0, "uuid": "GPU-a"}]))
            self.assertIsNone(w.start(q, mk_job("z1", 0, ngpu=0), []))
            self.assertIsNone(w.start(q, mk_job("n1", None, ngpu=0), []))
            self.assertIsNone(w.start(q, mk_job("hold_wait", 4, ngpu=0), []))
        self.assertEqual(seen_preexec, [None, None, None, None])
        self.assertEqual(w.cpu_aff, {})

        # 已有 cpuset（len(avail) <= quota）
        with mock.patch.dict(os.environ, {"LABMON_OS": "linux"}), \
             mock.patch.object(self.m, "is_wsl", return_value=False), \
             mock.patch.object(self.m, "cpu_quota", return_value=8.0), \
             mock.patch.object(os, "sched_getaffinity", create=True, return_value=set(range(8))), \
             mock.patch.object(os, "sched_setaffinity", create=True):
            self.assertEqual(w._pick_cpu_affinity(mk_job("c1", 4)), (None, None))

        # 无 CFS 配额
        with mock.patch.dict(os.environ, {"LABMON_OS": "linux"}), \
             mock.patch.object(self.m, "is_wsl", return_value=False), \
             mock.patch.object(self.m, "cpu_quota", return_value=None), \
             mock.patch.object(os, "sched_getaffinity", create=True, return_value=set(range(16))), \
             mock.patch.object(os, "sched_setaffinity", create=True):
            self.assertEqual(w._pick_cpu_affinity(mk_job("c1", 4)), (None, None))

        # macOS（darwin）
        with mock.patch.dict(os.environ, {"LABMON_OS": "darwin"}), \
             mock.patch.object(self.m, "cpu_quota", return_value=8.0), \
             mock.patch.object(os, "sched_getaffinity", create=True, return_value=set(range(16))), \
             mock.patch.object(os, "sched_setaffinity", create=True):
            self.assertEqual(w._pick_cpu_affinity(mk_job("c1", 4)), (None, None))

        # WSL2
        with mock.patch.dict(os.environ, {"LABMON_OS": "linux"}), \
             mock.patch.object(self.m, "is_wsl", return_value=True), \
             mock.patch.object(self.m, "cpu_quota", return_value=8.0), \
             mock.patch.object(os, "sched_getaffinity", create=True, return_value=set(range(16))), \
             mock.patch.object(os, "sched_setaffinity", create=True):
            self.assertEqual(w._pick_cpu_affinity(mk_job("c1", 4)), (None, None))

    def test_cpu_affinity_oserror_fallback_adopt_and_rekey(self):
        # sched_setaffinity 抛 OSError 时静默降级不阻断启动；adopt 重启接管恢复核占用；rekey 迁移键名
        w = self.m.Worker("h0")
        os.makedirs(w.p.dir, exist_ok=True)
        root = self.d / "proj_aff_fb"
        (root / "state").mkdir(parents=True)
        (root / "logs").mkdir()
        (root / "jobs").mkdir()
        (root / "jobs" / "q.txt").write_text("# labmon: par=4\nc1 | echo c1 # gpus=0 cpus=4\n")
        q = {"key": "q", "root": str(root), "jobs": "jobs/q.txt", "jobs_path": str(root / "jobs" / "q.txt"),
             "state": str(root / "state"), "logs": str(root / "logs"), "env": None, "project": "pa",
             "gpus": None, "stop": "term", "par": 4}
        w.info = {"gpus": [], "cpu_quota": 8.0, "mem": {"limit": 64.0, "anon": 4.0}}
        preexec_ran = [False]

        def fake_popen(args, **kw):
            fn = kw.get("preexec_fn")
            self.assertIsNotNone(fn)
            fn()  # 内部捕获 OSError，不应向外抛异常
            preexec_ran[0] = True
            pr = mock.Mock()
            pr.pid = 52001
            return pr

        job = {"key": "q|c1", "name": "c1", "cmd": "echo c1", "ngpu": 0, "vram": 0.0, "ram": 1.0,
               "cpus": 4, "excl": None, "tag": None, "est": {"vram": 0.0, "ram": 1.0, "cpus": 4, "cpu_src": "提示值"}}
        with mock.patch.dict(os.environ, {"LABMON_OS": "linux"}), \
             mock.patch.object(self.m, "is_wsl", return_value=False), \
             mock.patch.object(self.m, "cpu_quota", return_value=8.0), \
             mock.patch.object(os, "sched_getaffinity", create=True, return_value=set(range(16))), \
             mock.patch.object(os, "sched_setaffinity", create=True, side_effect=PermissionError("denied")), \
             mock.patch("subprocess.Popen", side_effect=fake_popen):
            self.assertIsNone(w.start(q, job, []))
        self.assertTrue(preexec_ran[0])
        self.assertEqual(w.cpu_aff["q|c1"], [0, 1, 2, 3])
        # rekey 迁移键名
        q_new = dict(q, key="q_new")
        w.rekey(q_new)
        self.assertNotIn("q|c1", w.cpu_aff)
        self.assertEqual(w.cpu_aff["q_new|c1"], [0, 1, 2, 3])

        # adopt 接管运行中的纯 CPU 任务时恢复其当前亲和度核集合，新任务自动错峰
        w2 = self.m.Worker("h0")
        w2.info = {"gpus": [], "cpu_quota": 8.0}
        def fake_getaff(pid):
            return {0, 1, 2, 3} if pid == 53001 else set(range(16))

        with mock.patch.dict(os.environ, {"LABMON_OS": "linux"}), \
             mock.patch.object(self.m, "is_wsl", return_value=False), \
             mock.patch.object(self.m, "cpu_quota", return_value=8.0), \
             mock.patch.object(os, "sched_getaffinity", create=True, side_effect=fake_getaff), \
             mock.patch.object(os, "sched_setaffinity", create=True), \
             mock.patch.object(self.m, "alive", return_value=True):
            w2.adopt(q, ("c1", 53001, time.time(), "h0"))
            self.assertEqual(w2.cpu_aff["q|c1"], [0, 1, 2, 3])
            picked, _ = w2._pick_cpu_affinity(dict(job, name="c2", cpus=4))
            self.assertEqual(picked, [4, 5, 6, 7])

    def test_cfs_cpu_cap_headroom_and_cpu_line(self):
        """#301：Linux CFS 配额留安全余量（17 核→16、20 核→18、低配 <=2 核保底 1 核），非 CFS/macOS 不变，cpu_line 自然显示。"""
        cap = self.m.cpu_cap
        # Linux CFS 配额安全留白
        self.assertEqual(cap(17.0, "cfs"), 16)
        self.assertEqual(cap(16.0, "cfs"), 15)
        self.assertEqual(cap(20.0, "cfs"), 18)
        self.assertEqual(cap(7.5, "cfs"), 6)
        # 低配容器保底 1 核不归零
        self.assertEqual((cap(2.0, "cfs"), cap(1.0, "cfs"), cap(0.5, "cfs")), (1, 1, 1))
        self.assertIsNone(cap(None, "cfs"))
        self.assertIsNone(cap(0.0, "cfs"))
        # 非 CFS（None / macOS 默认 / 配置软配额）保持向下取整不变
        self.assertEqual(cap(17.0), 17)
        self.assertEqual(cap(10.0, "macos_default"), 10)
        self.assertEqual(cap(12.0, "config"), 12)
        self.assertEqual(cap(7.5, "config"), 7)
        # host_info 读到 cgroup CFS 时标注 cpu_quota_src="cfs"；apply_cpu_quota 收紧低于 CFS 切为 "config"，高于 CFS 保持 "cfs"
        cg = self.d / "cg_cfs_301"
        (cg / "cpu").mkdir(parents=True)
        (cg / "cpu" / "cpu.cfs_quota_us").write_text("1700000\n")
        (cg / "cpu" / "cpu.cfs_period_us").write_text("100000\n")
        with mock.patch.dict(os.environ, {"LABMON_OS": "linux"}), \
             mock.patch.object(self.m, "CG", str(cg)):
            info = self.m.host_info([], str(self.d))
        self.assertEqual((info["cpu_quota"], info.get("cpu_quota_src")), (17.0, "cfs"))
        w = self.m.Worker("h0")
        info_hi = dict(info, nproc=64)
        w.apply_cpu_quota(info_hi, {"cpu_quota": 20.0})
        self.assertEqual((info_hi["cpu_quota"], info_hi.get("cpu_quota_src")), (17.0, "cfs"))
        self.assertEqual(cap(info_hi["cpu_quota"], info_hi.get("cpu_quota_src")), 16)
        info_lo = dict(info, nproc=64)
        w.apply_cpu_quota(info_lo, {"cpu_quota": 12.0})
        self.assertEqual((info_lo["cpu_quota"], info_lo.get("cpu_quota_src")), (12.0, "config"))
        self.assertEqual(cap(info_lo["cpu_quota"], info_lo.get("cpu_quota_src")), 12)
        # 回归：配置落在 CFS 留白区间 (cfs_cap, orig) 时不得反超（20 核 CFS 留白得 18，配 19 仍为 18；配 18 切 config 得 18 不双扣）
        info_20 = {"cpu_quota": 20.0, "cpu_quota_src": "cfs", "nproc": 64}
        w.apply_cpu_quota(info_20, {"cpu_quota": 19.0})
        self.assertEqual((info_20["cpu_quota"], info_20.get("cpu_quota_src")), (20.0, "cfs"))
        self.assertEqual(cap(info_20["cpu_quota"], info_20.get("cpu_quota_src")), 18)
        info_20_eq = {"cpu_quota": 20.0, "cpu_quota_src": "cfs", "nproc": 64}
        w.apply_cpu_quota(info_20_eq, {"cpu_quota": 18.0})
        self.assertEqual((info_20_eq["cpu_quota"], info_20_eq.get("cpu_quota_src")), (18.0, "config"))
        self.assertEqual(cap(info_20_eq["cpu_quota"], info_20_eq.get("cpu_quota_src")), 18)
        info_175 = {"cpu_quota": 17.5, "cpu_quota_src": "cfs", "nproc": 64}
        w.apply_cpu_quota(info_175, {"cpu_quota": 17.0})
        self.assertEqual((info_175["cpu_quota"], info_175.get("cpu_quota_src")), (17.5, "cfs"))
        self.assertEqual(cap(info_175["cpu_quota"], info_175.get("cpu_quota_src")), 16)
        # cpu_line：17 核 CFS 自然展示“配额 17 核（按 16 核记账；为 GPU 保底留 2 核，纯 CPU 上限 14 核）”
        st = {
            "info": {"cpu_quota": 17.0, "cpu_quota_src": "cfs", "nproc": 144, "gpus": [{"i": 0, "uuid": "GPU-a"}]},
            "room": {"cpu": 16.0, "cpu_cap": 16},
            "running": [],
        }
        line = self.m.cpu_line(st)
        self.assertIn("配额 17 核（按 16 核记账；为 GPU 保底留 2 核，纯 CPU 上限 14 核）", line)
        # room.cpu_cap 缺失时同样按 cpu_quota_src="cfs" 回退到 16
        st_fallback = dict(st, room={"cpu": 16.0})
        self.assertIn("配额 17 核（按 16 核记账；为 GPU 保底留 2 核，纯 CPU 上限 14 核）", self.m.cpu_line(st_fallback))

    def test_cpu_affinity_shrink_cap_and_non_shrink(self):
        """#301：触发 cpu_shrink 的纯 CPU 任务绑核封顶到 min(原绑核上限, ceil(收小记账)+1) 且不超纯 CPU 上限；未触发与 GPU 任务不变。"""
        w = self.m.Worker("h0")
        os.makedirs(w.p.dir, exist_ok=True)
        # 17 核 CFS + 1 GPU → 留白后 cap=16，GPU 保底 2 核，纯 CPU 上限 14 核
        w.info = {"gpus": [{"i": 0, "uuid": "GPU-a"}], "cpu_quota": 17.0, "cpu_quota_src": "cfs"}
        with mock.patch.dict(os.environ, {"LABMON_OS": "linux"}), \
             mock.patch.object(self.m, "is_wsl", return_value=False), \
             mock.patch.object(self.m, "cpu_quota", return_value=17.0), \
             mock.patch.object(os, "sched_getaffinity", create=True, return_value=set(range(32))), \
             mock.patch.object(os, "sched_setaffinity", create=True):
            # 1. 触发 cpu_shrink（声明 7 → 收小记账 4）：绑核封顶为 min(7, ceil(4)+1) = 5
            j_shrunk = {"name": "c_shrunk", "ngpu": 0, "cpus": 7, "est": {"cpus": 4, "cpus_set": 7}}
            picked_shrunk, _ = w._pick_cpu_affinity(j_shrunk)
            self.assertEqual(len(picked_shrunk), 5)
            # 2. 触发 cpu_shrink 但 ceil(收小)+1 超纯 CPU 上限（声明 16 → 收小 14，14+1=15 > 14）：仍封顶到纯 CPU 上限 14
            j_hi = {"name": "c_hi", "ngpu": 0, "cpus": 16, "est": {"cpus": 14, "cpus_set": 16}}
            picked_hi, _ = w._pick_cpu_affinity(j_hi)
            self.assertEqual(len(picked_hi), 14)
            # 3. 未触发 cpu_shrink（无 cpus_set）：保持原声明上限 7
            j_norm = {"name": "c_norm", "ngpu": 0, "cpus": 7, "est": {"cpus": 7, "cpu_src": "提示值"}}
            picked_norm, _ = w._pick_cpu_affinity(j_norm)
            self.assertEqual(len(picked_norm), 7)
            # 4. GPU 任务即使带有 cpu_shrink 标记，仍照旧不绑核
            j_gpu = {"name": "g_shrunk", "ngpu": 1, "cpus": 7, "est": {"cpus": 4, "cpus_set": 7}}
            self.assertEqual(w._pick_cpu_affinity(j_gpu), (None, None))


class HistResetTest(UnitBase):
    """历史峰值水印（#300）：显式过滤水印之前的资源峰值与 OOM 下限，不删 usage.jsonl，不影响 share.use 与 duration。"""

    def test_reset_filters_ram_vram_cores_and_oom_floor(self):
        t_reset = 2000.0
        hist = [
            {"project": "pa", "name": "train_s0", "tag": "heavy", "t0": 1000, "t1": 1500, "rc": "0",
             "ram_peak": 80.0, "vram_peak": 32768.0, "cores_peak": 12.0, "give": 16, "gpus": ["GPU-a"], "min": 50},
            {"project": "pa", "name": "train_s1", "tag": "heavy", "t0": 1600, "t1": 1800, "rc": "1",
             "oom": "ram", "est": {"ram": 80.0, "vram": 32.0}, "ram_peak": 84.0, "gpus": ["GPU-a"], "min": 3},
        ]
        req = {"project": "pa", "name": "train_s2", "tag": "heavy", "ram": 18.0, "vram": 8.0, "cpus": None}
        # 未设水印：旧 OOM 下限 160 GiB 与旧显存/CPU 峰值均生效
        e0 = self.m.estimate(hist, req)
        self.assertGreaterEqual(e0["ram"], 160.0)
        self.assertGreater(e0["vram"], 30.0)
        self.assertGreater(e0["cpus"], 10)
        self.assertEqual(len(self.m.cpu_hist_rows(hist, req)), 1)
        self.assertEqual(self.m.cpu_higher_peak(hist, req, 4), 12.0)

        # 设水印 t_reset=2000：旧峰值与 OOM 下限全部失效，立即回退到清单提示值
        resets = [{"project": "pa", "tag": "heavy", "name": "train", "t": t_reset}]
        e1 = self.m.estimate(hist, req, resets=resets)
        self.assertEqual((e1["ram"], e1["ram_src"]), (18.0, "提示值"))
        self.assertEqual((e1["vram"], e1["src"]), (8.0, "提示值"))
        self.assertEqual(e1["cpus"], self.m.CPU_DEFAULT)
        self.assertEqual(self.m.cpu_hist_rows(hist, req, resets=resets), [])
        self.assertIsNone(self.m.cpu_higher_peak(hist, req, 4, resets=resets))

        # 水印之后新跑完的记录（t1 >= t_reset）正常参与统计
        hist_new = hist + [
            {"project": "pa", "name": "train_s2", "tag": "heavy", "t0": 2000, "t1": 2100, "rc": "0",
             "ram_peak": 16.0, "vram_peak": 6144.0, "cores_peak": 3.0, "give": 4, "gpus": ["GPU-a"], "min": 48},
        ]
        e2 = self.m.estimate(hist_new, req, resets=resets)
        self.assertEqual(e2["ram"], round(1.1 * 16.0, 2))
        self.assertEqual(e2["vram"], round(1.1 * 6.0, 2))
        self.assertEqual(e2["cpus"], self.m.cpu_from_peak(3.0))
        self.assertEqual(len(self.m.cpu_hist_rows(hist_new, req, resets=resets)), 1)

    def test_reset_isolation_tag_name_and_combo(self):
        hist = [
            {"project": "pa", "name": "alpha_s0", "tag": "t1", "t0": 100, "t1": 200, "rc": "0", "ram_peak": 60.0, "vram_peak": 20480.0, "gpus": ["GPU-a"]},
            {"project": "pa", "name": "beta_s0", "tag": "t1", "t0": 100, "t1": 200, "rc": "0", "ram_peak": 50.0, "vram_peak": 16384.0, "gpus": ["GPU-a"]},
            {"project": "pa", "name": "alpha_s0", "tag": "t2", "t0": 100, "t1": 200, "rc": "0", "ram_peak": 40.0, "vram_peak": 12288.0, "gpus": ["GPU-a"]},
            {"project": "pb", "name": "alpha_s0", "tag": "t1", "t0": 100, "t1": 200, "rc": "0", "ram_peak": 70.0, "vram_peak": 24576.0, "gpus": ["GPU-a"]},
        ]
        # 1) 仅按 (tag, name) 组合：只清 pa 的 (t1, alpha)，不误伤 pa 的 (t1, beta)、(t2, alpha) 和 pb
        r_combo = [{"project": "pa", "tag": "t1", "name": "alpha", "t": 500.0}]
        got_combo = self.m.hist_after_reset(hist, r_combo)
        self.assertEqual([(h["project"], h["tag"], h["name"]) for h in got_combo],
                         [("pa", "t1", "beta_s0"), ("pa", "t2", "alpha_s0"), ("pb", "t1", "alpha_s0")])

        # 2) 仅按 tag：清 pa 下 tag=t1 的所有变体，不误伤 pa 的 t2 和 pb 的 t1
        r_tag = [{"project": "pa", "tag": "t1", "name": None, "t": 500.0}]
        got_tag = self.m.hist_after_reset(hist, r_tag)
        self.assertEqual([(h["project"], h["tag"], h["name"]) for h in got_tag],
                         [("pa", "t2", "alpha_s0"), ("pb", "t1", "alpha_s0")])

        # 3) 仅按 name（经 base_name 归一化）：清 pa 下 alpha_* 所有 tag，不误伤 beta 与 pb
        r_name = self.m.normalize_hist_resets([{"project": "pa", "tag": None, "name": "alpha_seed9", "t": 500.0}], now=600.0)
        self.assertEqual(r_name[0]["name"], "alpha")
        got_name = self.m.hist_after_reset(hist, r_name)
        self.assertEqual([(h["project"], h["tag"], h["name"]) for h in got_name],
                         [("pa", "t1", "beta_s0"), ("pb", "t1", "alpha_s0")])

    def test_reset_keeps_share_and_duration_and_usage_jsonl(self):
        now = time.time()
        usage_p = Path(self.w.p.usage)
        usage_p.parent.mkdir(parents=True, exist_ok=True)
        row = {"project": "pa", "name": "train_s0", "tag": "heavy", "t0": now - 3600, "t1": now - 600,
               "rc": "0", "cards": 1.0, "min": 50.0, "est_min": 50.0, "ram_peak": 80.0, "vram_peak": 32768.0, "gpus": ["GPU-a"]}
        usage_p.write_text(json.dumps(row, ensure_ascii=False) + "\n")
        self.w.reload_hist()
        share_before = self.w.share(now, self.m.POLICY)
        dur_before = self.m.duration(self.w.hist, {"project": "pa", "name": "train_s1", "tag": "heavy", "est_min": 50.0})

        # 写水印并热加载
        Path(self.m.hist_reset_path()).write_text(json.dumps({
            "rules": [{"project": "pa", "tag": "heavy", "name": "train_s99", "t": now}]
        }, ensure_ascii=False))
        self.w.reload_hist()

        # usage.jsonl 未被删除或改写；share.use 与 duration 保持一致
        self.assertEqual(len(usage_p.read_text().splitlines()), 1)
        self.assertAlmostEqual(self.w.share(now, self.m.POLICY).get("pa", 0.0), share_before.get("pa", 0.0), places=5)
        dur_after = self.m.duration(self.w.hist, {"project": "pa", "name": "train_s1", "tag": "heavy", "est_min": 50.0})
        self.assertEqual(dur_after["min"], dur_before["min"])

    def test_reload_hist_hot_reloads_and_matches_admit_forecast_fit(self):
        # 多主机共享 worker_home：旧尖峰 80 GiB 在 64 GiB 容器内存上放不下（nofit_ram），写入水印后两台 worker 与 FitHost 同步放行
        now = time.time()
        self.cards(48000.0)
        self.w.info["mem"] = {"limit": 64.0, "anon": 4.0}
        self.w.info["cpu_quota"] = 8.0
        q, = self.hosts.queues({"s": ["# labmon: par=2", "train_s1|true  # ram=18 vram=8 tag=heavy est_min=30",
                                      "train_s2|true  # ram=18 vram=8 tag=heavy est_min=30"]}, "pa")
        self.hosts.register("t", "s", "pa")
        usage_p = Path(self.w.p.usage)
        usage_p.parent.mkdir(parents=True, exist_ok=True)
        usage_p.write_text(json.dumps({
            "project": "pa", "name": "train_s0", "tag": "heavy", "t0": now - 3600, "t1": now - 100,
            "rc": "0", "ram_peak": 80.0, "vram_peak": 8192.0, "gpus": ["GPU-a"], "min": 30.0,
        }, ensure_ascii=False) + "\n")
        self.w.reload_hist()
        w2 = self.hosts.worker("o")
        qs = self.w.registry()
        self.w.queue_durs(qs)
        self.assertGreater(self.w.qest[q["key"]]["train_s1"]["ram"], 64.0)

        # 写入共享盘 hist_reset.json，验证两台 worker 热加载、prep/forecast/admit 与 FitHost 口径一致
        old_v = self.w.hist_v
        Path(self.m.hist_reset_path()).write_text(json.dumps({
            "rules": [
                {"project": "pa", "tag": "heavy", "name": "train", "t": now},
                {"project": "pa", "tag": "old", "name": None, "t": now - self.m.HIST_RESET_KEEP_S - 100},  # 超 90 天应被清理
            ]
        }, ensure_ascii=False))
        self.w.reload_hist()
        w2.reload_hist()
        self.assertGreater(self.w.hist_v, old_v)
        self.assertEqual(len(self.w.hist_resets), 1)
        self.assertEqual(len(w2.hist_resets), 1)
        self.w.queue_durs(qs)
        self.assertEqual(self.w.qest[q["key"]]["train_s1"]["ram"], 18.0)

        _, reqs = self.w.requests(qs, False)
        for r in reqs:
            self.w.prep(r, now, {})
        self.assertEqual(reqs[0]["est"]["ram"], 18.0)
        self.assertIsNone(reqs[0]["stall"])
        self.w.forecast(qs, reqs, {}, now, self.m.POLICY)
        plan_jobs = [j["name"] for ln in self.w.plan["lanes"] for j in ln["jobs"]]
        self.assertIn("train_s1", plan_jobs)
        self.assertIn("train_s2", plan_jobs)

        # FitHost 同步尊重水印
        st = {"t": now, "info": self.w.info, "room": {"gpus": {"GPU-a": 48000.0}, "ram": 60.0, "margin": 8.0, "cpu_cap": 8, "cpu": 8.0},
              "running": [], "gpu_procs": [], "limits": {}, "overrides": []}
        fh = self.m.FitHost("t", st, self.w.hist, {}, resets=self.w.hist_resets)
        _, e_fit, _ = fh.req(q, "train_s1", "true  # ram=18 vram=8 tag=heavy est_min=30", "pa")
        self.assertEqual(e_fit["ram"], 18.0)

    def test_standalone_merges_hist_shared_resets(self):
        # 独立主机合并本地 hist_reset.json 与看板下发的 hist_shared.json["resets"]
        now = time.time()
        sf = Path(self.m.HOME) / "hosts" / "ext1" / "hist_shared.json"
        sf.parent.mkdir(parents=True, exist_ok=True)
        sf.write_text(json.dumps({
            "t": round(now), "rows": [],
            "resets": [
                {"project": "pa", "tag": "heavy", "name": "train", "t": now - 10},
                {"project": "pb", "tag": None, "name": None, "all_tags": True, "t": now - 5},
            ],
        }, ensure_ascii=False))
        got = self.m.load_hist_resets({}, host="ext1", standalone=True, now=now)
        self.assertEqual(len(got), 2)
        self.assertEqual((got[0]["project"], got[0]["tag"], got[0]["name"], got[0].get("all_tags")), ("pa", "heavy", "train", None))
        self.assertEqual((got[1]["project"], got[1]["tag"], got[1]["name"], got[1].get("all_tags")), ("pb", None, None, True))

    def test_reset_all_tags_clears_project_tags_keeps_post_reset_and_isolates_projects(self):
        # #784：--all-tags 清理同项目所有旧 tag/无 tag 峰值与 OOM 下限，保留重置后新样本与其他项目历史，残缺/互斥规则跳过
        now = time.time()
        reset_t = now - 50
        # 1. normalize_hist_resets 校验：残缺（无 all_tags 且 tag/name 全空）与冲突（all_tags=True 同时带 tag/name）均跳过
        norm = self.m.normalize_hist_resets([
            {"project": "pa", "tag": None, "name": None, "t": reset_t},
            {"project": "pa", "tag": "heavy", "name": None, "all_tags": True, "t": reset_t},
            {"project": "pa", "tag": None, "name": "train", "all_tags": True, "t": reset_t},
            {"project": "pa", "tag": None, "name": None, "all_tags": True, "t": reset_t - 10},
            {"project": "pa", "tag": None, "name": None, "all_tags": True, "t": reset_t},
        ], now=now)
        self.assertEqual(len(norm), 1)
        self.assertEqual(norm[0], {"project": "pa", "tag": None, "name": None, "all_tags": True, "t": reset_t})

        # 2. hist_after_reset + estimate：pa 的 heavy / light / 无 tag 旧峰值与 OOM 下限全部失效；t1 >= reset_t 保留；pb 不受影响
        hist = [
            {"project": "pa", "name": "train_s0", "tag": "heavy", "gpu": "GPU-a", "conc": 1, "ram_peak": 50.0, "vram_peak": 28672.0, "cores_peak": 12.0, "min": 40.0, "rc": "0", "t1": reset_t - 30},
            {"project": "pa", "name": "train_s0", "tag": "heavy", "ram_peak": 52.0, "vram_peak": 30720.0, "oom": "vram", "est": {"vram": 24.0}, "rc": "137", "t1": reset_t - 20},
            {"project": "pa", "name": "eval_s0", "tag": "light", "ram_peak": 30.0, "vram_peak": 18432.0, "cores_peak": 8.0, "min": 20.0, "rc": "0", "t1": reset_t - 15},
            {"project": "pa", "name": "plain_s0", "tag": None, "ram_peak": 25.0, "vram_peak": 12288.0, "cores_peak": 6.0, "min": 15.0, "rc": "0", "t1": reset_t - 10},
            {"project": "pa", "name": "eval_s1", "tag": "light", "ram_peak": 10.0, "vram_peak": 6144.0, "cores_peak": 2.0, "min": 18.0, "rc": "0", "t1": reset_t},
            {"project": "pb", "name": "train_s0", "tag": "heavy", "ram_peak": 45.0, "vram_peak": 24576.0, "cores_peak": 10.0, "min": 35.0, "rc": "0", "t1": reset_t - 25},
        ]
        # 残缺规则不得误清
        kept_invalid = self.m.hist_after_reset(hist, [{"project": "pa", "tag": None, "name": None, "t": reset_t}])
        self.assertEqual(len(kept_invalid), len(hist))

        # all_tags 生效
        e_heavy = self.m.estimate(hist, {"project": "pa", "name": "train_s2", "tag": "heavy", "ram": 12.0, "vram": 8.0}, resets=norm)
        self.assertEqual(e_heavy["ram"], 12.0)
        self.assertEqual(e_heavy["vram"], 8.0)
        e_light = self.m.estimate(hist, {"project": "pa", "name": "eval_s2", "tag": "light", "ram": 4.0, "vram": 2.0}, resets=norm)
        self.assertAlmostEqual(e_light["ram"], 11.0, places=2)     # 保留 t1 == reset_t 的新样本（10 * 1.1）
        self.assertAlmostEqual(e_light["vram"], 6.6, places=2)
        e_plain = self.m.estimate(hist, {"project": "pa", "name": "plain_s1", "tag": None, "ram": 5.0, "vram": 3.0}, resets=norm)
        self.assertEqual(e_plain["ram"], 5.0)
        self.assertEqual(e_plain["vram"], 3.0)
        e_pb = self.m.estimate(hist, {"project": "pb", "name": "train_s1", "tag": "heavy", "ram": 5.0, "vram": 3.0}, resets=norm)
        self.assertAlmostEqual(e_pb["ram"], 49.5, places=2)        # pb 历史不受影响
        self.assertAlmostEqual(e_pb["vram"], 26.4, places=2)
        # duration 不受水印影响
        d_heavy = self.m.duration(hist, {"project": "pa", "name": "train_s2", "tag": "heavy", "ngpu": 1}, "GPU-a", 1)["min"]
        self.assertAlmostEqual(d_heavy, 40.0, places=1)


class ContendedCspansTest(UnitBase):
    """#797：竞争期动态切片 c_spans、人/项目两层解耦、无估时默认充电 30 分钟、推演零分叉、池内 PEER_EVERY_POOL=15s 与 fsig 跳过未变文件。"""

    def _job(self, name, project, t0, est_min=60, ngpu=1, vram=40.0, use=None, excl=None):
        return {
            "key": name, "kind": "slot", "name": name, "project": project, "t0": t0,
            "est_min": est_min, "gpus": ["GPU-a"] if ngpu else [], "ngpu": ngpu,
            "est": {"ram": 1.0, "vram": vram, "cpus": 1}, "use": {} if use is None else dict(use), "excl": excl,
        }

    def test_merge_spans_edges(self):
        ms = self.m.merge_spans
        self.assertEqual(ms([], 100, 100), [])
        self.assertEqual(ms([], 120, 100), [])
        s = ms([], 100.2, 110.4)
        self.assertEqual(s, [[100, 110]])
        s = ms(s, 110.1, 120.0)
        self.assertEqual(s, [[100, 120]])                  # 相邻自动合并
        s = ms(s, 121.0, 130.0)
        self.assertEqual(s, [[100, 130]])                  # <= 1s 舍入容差合并
        s = ms(s, 200.0, 210.0)
        self.assertEqual(s, [[100, 130], [200, 210]])      # 断开开启新段
        s = ms(s, 130.0, 200.0)
        self.assertEqual(s, [[100, 210]])                  # 跨段补齐归并成一段

    def test_solo_no_person_debt_and_project_weights_preserved(self):
        """单人多项目独用全池不攒人层竞争债，但项目层照旧按全量 [t0, t1] 积分并维持 [sched.weight] 顺序。"""
        now = self.hosts.now()
        self.cards(40000)
        Path(self.w.p.sched).write_text(json.dumps({
            "owner": {"pa1": "pk_amy", "pa2": "pk_amy", "pb": "pk_bob"},
            "weight": {"pa1": 1.0, "pa2": 4.0},
            "pool": "main",
            "pool_hosts": ["t", "p2"],
        }))
        pol = self.w.policy()
        # Amy 独用跑完两个项目（显式 c_spans=[]）：pa1 2 卡·时、pa2 4 卡·时
        self.hosts.usage("t", [
            dict(usage_row("a1", "pa1", now - 3 * 3600, now - 1 * 3600, cards=1.0, host="t"), c_spans=[]),
            dict(usage_row("a2", "pa2", now - 5 * 3600, now - 1 * 3600, cards=1.0, host="t"), c_spans=[]),
        ])
        self.w.reload_hist()
        # 此刻 Amy 的两个项目在跑/排队：仍是 1 人独用，不触发竞争态
        self.w.running = {"r1": self._job("r1", "pa1", now - 600, est_min=120)}
        reqs = [{"key": "q2", "kind": "queue", "project": "pa2", "name": "j2", "ngpu": 1, "since": now - 10, "dur": 60, "charge": 1.0}]
        self.assertFalse(self.w.is_contended(now, pol, reqs))
        self.w.update_cspans(now, False)
        self.assertEqual(self.w.running["r1"]["use"].get("c_spans"), None)
        use, cuse = self.w.share_pair(now, pol, contended=False)
        self.assertGreater(use["pa1"], 1.5)
        self.assertGreater(use["pa2"], 3.0)
        self.assertEqual(cuse, {})                         # 单人独用人层竞争账严格为 0
        # 同一人名下 pa1(use~3.5/w1) vs pa2(use~3.5/w4=0.9)：项目层仍按全量 ÷ 项目权重，pa2 先放
        order = []
        reqs_amy = [
            {"key": "qa1", "kind": "queue", "project": "pa1", "name": "ja1", "since": now - 60, "dur": 60, "charge": 1.0},
            {"key": "qa2", "kind": "queue", "project": "pa2", "name": "ja2", "since": now - 30, "dur": 60, "charge": 1.0},
        ]
        self.m.admit(reqs_amy, set(), pol, use, now, lambda r: order.append(r["key"]), cuse=cuse, contended=False)
        self.assertEqual(order, ["qa2", "qa1"])

    def test_idle_long_job_enters_cspans_when_other_arrives(self):
        """闲时开跑的长任务：独用期不记 c_spans；他人到来排队立即切入 c_spans 并预记剩余未来段进人层；他人离开后停止追加，usage_rec 精确落盘竞争段。"""
        t0 = self.hosts.now()
        self.cards(40000)
        Path(self.w.p.sched).write_text(json.dumps({
            "owner": {"pa": "pk_amy", "pb": "pk_bob"},
            "pool": "main",
            "pool_hosts": ["t"],
        }))
        pol = self.w.policy()
        # t0 启动 Amy 的 4 小时任务
        j = self._job("a_long", "pa", t0, est_min=240, ngpu=1, vram=40.0)
        self.w.running = {"a": j}
        # 独跑 1 小时（每 60s 推进一次）：始终非竞争
        for step in range(1, 61):
            t_cur = t0 + step * 60
            c = self.w.is_contended(t_cur, pol, [])
            self.assertFalse(c)
            self.w.update_cspans(t_cur, c)
        self.assertEqual(j["use"].get("c_spans"), None)
        # t1 = t0 + 3600：Bob 提交一个 GPU 请求排队（此刻尚未拿到卡，仍在 reqs 里）
        t1 = t0 + 3600
        bob_req = [{"key": "qb", "kind": "queue", "project": "pb", "name": "b1", "ngpu": 1, "since": t1, "dur": 60, "charge": 1.0}]
        self.assertTrue(self.w.is_contended(t1, pol, bob_req))
        # 竞争 10 分钟（每次推进 10s）
        for step in range(1, 61):
            t_cur = t1 + step * 10
            c = self.w.is_contended(t_cur, pol, bob_req)
            self.assertTrue(c)
            self.w.update_cspans(t_cur, c)
        t2 = t1 + 600
        self.assertEqual(j["use"]["c_spans"], [[round(t1), round(t2)]])
        # 在 t2 竞争态下：Amy 人层含竞争段 10 分钟 + 剩余预计未来段 ~170 分钟；Bob 为 0 → Bob 立刻排在 Amy 新请求前面
        use, cuse = self.w.share_pair(t2, pol, contended=True)
        self.assertGreater(cuse["pa"], 2.5)
        self.assertEqual(cuse.get("pb", 0.0), 0.0)
        order = []
        self.m.admit([
            {"key": "qa2", "kind": "queue", "project": "pa", "name": "a2", "since": t2 - 300, "dur": 60, "charge": 1.0},
            {"key": "qb1", "kind": "queue", "project": "pb", "name": "b1", "since": t2 - 10, "dur": 60, "charge": 1.0},
        ], set(), pol, use, t2, lambda r: order.append(r["key"]), cuse=cuse, contended=True)
        self.assertEqual(order, ["qb1", "qa2"])
        # t2 之后 Bob 离开，恢复独用，10 分钟后在 t3 结束
        for step in range(1, 61):
            t_cur = t2 + step * 10
            c = self.w.is_contended(t_cur, pol, [])
            self.assertFalse(c)
            self.w.update_cspans(t_cur, c)
        t3 = t2 + 600
        self.hosts.advance(t3 - t0)
        rec = self.w.usage_rec(j, "0", None, False)
        self.assertEqual(rec["c_spans"], [[round(t1), round(t2)]])

    def test_legacy_usage_without_cspans_and_explicit_empty_cspans(self):
        """无 c_spans 的旧历史行按 [t0, t1] 自然衰减过渡；显式 c_spans=[] 的新行在人层记 0、项目层照常记全量。"""
        now = self.hosts.now()
        self.hosts.usage("t", [
            usage_row("old_row", "p_old", now - 2 * 3600, now - 1 * 3600, cards=1.0, host="t"),
            dict(usage_row("new_solo", "p_solo", now - 2 * 3600, now - 1 * 3600, cards=1.0, host="t"), c_spans=[]),
            dict(usage_row("new_half", "p_half", now - 2 * 3600, now - 1 * 3600, cards=1.0, host="t"),
                 c_spans=[[round(now - 90 * 60), round(now - 60 * 60)]]),
        ])
        self.w.reload_hist()
        h_use, h_cuse = self.w.hist_share(now, self.m.HALF_LIFE_S)
        self.assertAlmostEqual(h_use["p_old"], h_cuse["p_old"], places=6)       # 旧行兼容全量过渡
        self.assertGreater(h_use["p_solo"], 0.9)
        self.assertNotIn("p_solo", h_cuse)                                      # 显式 [] 人层记 0
        self.assertAlmostEqual(h_cuse["p_half"] / h_use["p_half"], 0.5, delta=0.02)

    def test_no_est_default_charge_prevents_sweep(self):
        """无估时任务（dur=None）按 DEFAULT_CHARGE_MIN=30 分钟充电，双人抢 4 张空卡严格交替放行，杜绝 charge=0 单轮扫空全池。"""
        now = self.hosts.now()
        self.cards(40000)
        pol = dict(self.m.POLICY, own={"pa": "pk_amy", "pb": "pk_bob"})
        self.assertAlmostEqual(self.m.charge_hours(1.0, None), 0.5, places=6)
        self.assertEqual(self.m.charge_hours(0.0, None), 0.0)
        # 经 Worker.prep 构造 4 个 Amy + 4 个 Bob 无估时 GPU 请求
        reqs = []
        for who, proj in (("a", "pa"), ("b", "pb")):
            for idx in range(4):
                r = self.req(key="%s%d" % (who, idx), name="%s%d" % (who, idx), project=proj, ngpu=1, vram=40.0, est_min=None)
                r["t"] = now - (100 - idx)
                self.w.prep(r, now, {})
                self.assertAlmostEqual(r["charge"], 0.5, places=3)
                reqs.append(r)
        picked = []
        def place_4(r):
            if len(picked) >= 4:
                return ("显存不够", True)
            picked.append(r["project"])
            return None
        self.m.admit(reqs, set(), pol, {}, now, place_4, cuse={}, contended=True)
        self.assertEqual(picked, ["pa", "pb", "pa", "pb"])

    def test_non_gpu_hold_held_dep_do_not_trigger_contention(self):
        """纯 CPU（gpus=0）、占位任务（is_hold）、被临时指令挡住（held）与等依赖（dep）的请求均不触发 GPU 竞争态。"""
        now = self.hosts.now()
        self.cards(40000)
        pol = dict(self.m.POLICY, own={"pa": "pk_amy", "pb": "pk_bob"})
        self.w.running = {"a": self._job("a1", "pa", now - 600, est_min=60, ngpu=1)}
        reqs = [
            {"key": "cpu", "kind": "queue", "project": "pb", "name": "prep", "ngpu": 0, "excl": None, "held": None, "dep": None},
            {"key": "hold", "kind": "queue", "project": "pb", "name": "hold_wait", "ngpu": 1, "excl": None, "held": None, "dep": None},
            {"key": "paused", "kind": "queue", "project": "pb", "name": "b_p", "ngpu": 1, "excl": None, "held": ("pause", "暂停"), "dep": None},
            {"key": "dep", "kind": "queue", "project": "pb", "name": "b_d", "ngpu": 1, "excl": None, "held": None, "dep": ("wait", "等依赖")},
        ]
        self.assertFalse(self.w.is_contended(now, pol, reqs))
        # 一旦出现真正可排队的非占位 GPU 请求即刻触发竞争态
        reqs.append({"key": "gpu", "kind": "queue", "project": "pb", "name": "b_real", "ngpu": 1, "excl": None, "held": None, "dep": None})
        self.assertTrue(self.w.is_contended(now, pol, reqs))

    def test_adopt_preserves_cspans_and_stale_gap_not_charged(self):
        """重启接管保留 use.c_spans；停机超 STATUS_STALE_S 不补记空白期；竞争期内收尾自动补齐最后数秒。"""
        now = self.hosts.now()
        self.cards(40000)
        j = self._job("j1", "pa", now - 1000, est_min=60, ngpu=1,
                      use={"c_spans": [[round(now - 900), round(now - 700)]], "c_t": round(now - 700), "c_on": True})
        self.w.running = {"j1": j}
        # 停机 700s > STATUS_STALE_S=180s 后恢复：不把 [now-700, now] 补记进 c_spans
        self.w.update_cspans(now, True)
        self.assertEqual(j["use"]["c_spans"], [[round(now - 900), round(now - 700)]])
        self.assertAlmostEqual(j["use"]["c_t"], now, places=3)
        # 8 秒后在竞争态下结束收尾：自动补齐 [now, now+8]
        self.hosts.advance(8)
        rec = self.w.usage_rec(j, "0", None, False)
        self.assertEqual(rec["c_spans"], [[round(now - 900), round(now - 700)], [round(now), round(now + 8)]])

    def test_pool_peer_every_15s_and_fsig_skip(self):
        """多主机（tests/fixtures.Hosts）：池内 PEER_EVERY_POOL=15s 刷新、池外 60s；fsig 跳过未变文件零重读；share.wait 跨机触发竞争态且隔离池外主机。"""
        now = self.hosts.now()
        self.cards(40000)
        self.hosts.status("p2", age=0, reread=True, share={"run": [], "wait": ["pb"]})
        self.hosts.status("x_out", age=0, reread=True, share={"run": [["pc", 2.0, now - 600, now + 600]], "wait": ["pc"]})
        Path(self.w.p.sched).write_text(json.dumps({
            "owner": {"pa": "pk_amy", "pb": "pk_bob", "pc": "pk_carol"},
            "pool": "main",
            "pool_hosts": ["t", "p2"],
        }))
        pol = self.w.policy()
        self.assertEqual(self.w.peer_every(pol), self.m.PEER_EVERY_POOL)
        self.assertEqual(self.w.peer_every({}), self.m.PEER_EVERY)
        self.w.peers(now, every=self.w.peer_every(pol))
        self.w.running = {"a": self._job("a1", "pa", now - 60, est_min=60, ngpu=1)}
        # p2 的 share.wait=["pb"] 触发池内竞争态
        self.assertTrue(self.w.is_contended(now, pol, []))
        # 16 秒后（> 15s < 60s）池成员重读 p2 新状态（pb 离开排队），x_out（池外机）的 pc 不污染池内竞争态
        self.hosts.advance(16)
        now2 = self.hosts.now()
        self.hosts.status("p2", age=0, reread=False, share={"run": [], "wait": []})
        self.w.peers(now2, every=self.w.peer_every(pol))
        self.assertFalse(self.w.is_contended(now2, pol, []))
        # 未变文件再次触发 peers 刷新：命中 fsig 缓存，不重新调用 json.loads 读盘
        self.hosts.advance(16)
        now3 = self.hosts.now()
        with mock.patch("labmon.worker.common.read", wraps=self.m.read) as spy_read:
            self.w.peers(now3, every=self.w.peer_every(pol))
            status_reads = [c for c in spy_read.call_args_list if c.args and str(c.args[0]).endswith("status.json")]
            self.assertEqual(status_reads, [])

    def test_simulate_zero_divergence_with_admit(self):
        """推演 simulate() 与真放行零分叉：独用历史免记人层债 + 推演时间轴动态切入竞争态 + 无估时默认充电 30 分钟。"""
        now = self.hosts.now()
        pol = dict(self.m.POLICY, own={"pa": "pk_amy", "pb": "pk_bob"})
        snap = {
            "cards": [{"i": i, "uuid": "GPU-%d" % i, "total": 40000.0, "free": 40000.0, "keep": 0.0, "other": 0.0, "ka": False} for i in range(4)],
            "ngpus": 4, "room": None, "margin": 8.0, "limit": None, "cpu_cap": None, "cpu_room": None,
            "jobs": [], "ext": [], "gp": [], "cpu": 0.0, "holds": {}, "tags": {}, "owner": set(),
            "who": "对方", "kept": False, "cut": None, "brief": True,
        }
        def mkq(k, p, names, dur=30.0):
            return {
                "key": k, "lane": k, "kind": "queue", "project": p, "allowed": None, "par": 1, "since": now - 60,
                "jobs": [{
                    "key": k, "lane": k, "project": p, "name": n, "ngpu": 1, "vram": 35.0,
                    "ram": 1.0, "cpus": 1, "src": "提示值", "ram_src": "提示值", "cpu_src": "提示值",
                    "excl": None, "tag": None, "hold": False, "allowed": None, "dur": dur,
                    "cut": None if dur is None else dur * 1.2, "cards": 1.0, "since": now - 60,
                } for n in names],
            }
        # 场景 1：单卡上 Amy 独用全量 10 卡·时但人层 cuse=0，Bob 竞争期 cuse=1.0 → 推演与真放行均先放 Amy
        snap1 = dict(snap, cards=snap["cards"][:1], ngpus=1)
        out1, _ = self.m.simulate(now, snap1, [mkq("qa", "pa", ["a1"]), mkq("qb", "pb", ["b1"])],
                                  set(), pol=pol, use={"pa": 10.0, "pb": 1.0}, cuse={"pa": 0.0, "pb": 1.0})
        st1 = {e["name"]: e["t0"] for e in out1}
        self.assertLess(st1["a1"], st1["b1"])
        # 场景 2：4 张空卡，Amy 与 Bob 各 2 条无估时（dur=None）队列 → 推演按 DEFAULT_CHARGE_MIN 充电，同刻交替放行 2A+2B
        out2, _ = self.m.simulate(now, snap, [
            mkq("qa1", "pa", ["a1"], dur=None), mkq("qa2", "pa", ["a2"], dur=None),
            mkq("qa3", "pa", ["a3"], dur=None), mkq("qb1", "pb", ["b1"], dur=None),
            mkq("qb2", "pb", ["b2"], dur=None),
        ], set(), pol=pol, use={}, cuse={})
        launched_now = [e["project"] for e in out2 if e["t0"] == now]
        self.assertEqual(launched_now.count("pa"), 2)
        self.assertEqual(launched_now.count("pb"), 2)
        # 场景 3：单卡上 Amy 在跑长任务（t0=now-3600, t1=now+7200，独用 c_spans=[]），Bob 任务 b1 因 after=dep 在 now+1800 解锁
        # 在 t=now+1800 推演切入竞争态，Amy 任务在 [now+1800, now+7200] 累积竞争账 1.5 卡·时；到 t=now+7200 卡腾出时 Bob(0) 先于 Amy 的 a2 放行
        snap3 = dict(snap1, jobs=[{
            "key": "run_a", "lane": "run_a", "name": "a_run", "project": "pa",
            "t0": now - 3600, "t1": now + 7200, "gpus": ["GPU-0"], "vram": {"GPU-0": 35840.0},
            "ram": 1.0, "cpu": 1.0, "excl": None, "tag": None, "hold": False, "ngpu": 1, "use": {}, "cards": 1.0, "c_spans": [],
        }])
        qb_dep = mkq("qb", "pb", ["b1"], dur=30.0)
        qb_dep["jobs"][0]["deps"] = ["px/pre"]
        qa_next = mkq("qa", "pa", ["a2"], dur=30.0)
        qa_next["since"] = now - 300
        out3, _ = self.m.simulate(now, snap3, [qa_next, qb_dep], set(), pol=pol,
                                  use={"pa": 5.0}, cuse={}, ends={("px", "pre"): now + 1800})
        st3 = {e["name"]: e["t0"] for e in out3}
        self.assertEqual(st3["b1"], now + 7200)
        self.assertEqual(st3["a2"], now + 9000)

    def test_performance_regression_cspans_and_peers(self):
        """性能回归用例（#797 第 17 维）：增量双 DecayAcc 不重建 + 4卡×16队列×20行=320行推演余量充足 + peers 缓存零重读。"""
        now = self.hosts.now()
        self.hosts.usage("t", [
            dict(usage_row("j%d" % i, "p%d" % (i % 8), now - (500 - i) * 60, now - (500 - i) * 60 + 300, cards=1.0, host="t"),
                 c_spans=[[round(now - (500 - i) * 60), round(now - (500 - i) * 60 + 180)]])
            for i in range(500)
        ])
        self.w.reload_hist()
        pol = dict(self.m.POLICY, own={"p%d" % i: "pk-%d" % (i % 4) for i in range(8)}, pool="main", pool_hosts=["t"])
        self.w.share_pair(now, pol, contended=True)
        hacc0, hcacc0 = self.w.hacc, self.w.hcacc
        for k in range(1, 20):
            self.w.share_pair(now + k, pol, contended=True)
        self.assertIs(self.w.hacc, hacc0)
        self.assertIs(self.w.hcacc, hcacc0)
        # 320 行推演耗时远低于 2.0s（本机约 80ms，留足 CI 余量）
        snap = {
            "cards": [{"i": i, "uuid": "GPU-%d" % i, "total": 49152.0, "free": 49152.0, "keep": 0.0, "other": 0.0, "ka": False} for i in range(4)],
            "ngpus": 4, "room": 256.0, "margin": 8.0, "limit": 256.0, "cpu_cap": 32, "cpu_room": 32.0,
            "jobs": [], "ext": [], "gp": [], "cpu": 0.0, "holds": {}, "tags": {}, "owner": set(),
            "who": "对方", "kept": False, "cut": None, "brief": True,
        }
        pol16 = dict(self.m.POLICY, own={"p%d" % i: "pk-%d" % (i % 4) for i in range(16)})
        qs = [{
            "key": "q%d" % q, "lane": "q%d" % q, "kind": "queue", "project": "p%d" % q, "allowed": None, "par": 1, "since": now - 60,
            "jobs": [{
                "key": "q%d" % q, "lane": "q%d" % q, "project": "p%d" % q, "name": "job_%d_%d" % (q, j), "ngpu": 1,
                "vram": 20.0, "ram": 4.0, "cpus": 2, "src": "提示值", "ram_src": "提示值", "cpu_src": "提示值",
                "excl": None, "tag": None, "hold": False, "allowed": None, "dur": 20.0, "cut": 24.0, "cards": 0.5, "since": now - 60,
            } for j in range(20)],
        } for q in range(16)]
        t0 = time.perf_counter()
        out, stuck = self.m.simulate(now, snap, qs, set(), pol=pol16, use={}, cuse={})
        dt = time.perf_counter() - t0
        self.assertEqual((len(out), len(stuck)), (320, 0))
        self.assertLess(dt, 2.0)

    def test_contended_from_shared_rules(self):
        """#797 P1 回归：contended_from 与 wait_gpu_projs 唯一判定覆盖单人多项目、多人、占位、纯 CPU、held/dep 与同行过期。"""
        pol = dict(self.m.POLICY, own={"pa1": "pk-a", "pa2": "pk-a", "pb": "pk-b"})
        self.assertFalse(self.m.contended_from(pol, [("pa1", 1.0, 100, 500)], ["pa2"], now=200))
        self.assertTrue(self.m.contended_from(pol, [("pa1", 1.0, 100, 500)], ["pb"], now=200))
        # 同行已过结束时刻（end <= now）不再算活跃
        self.assertFalse(self.m.contended_from(pol, [("pa1", 1.0, 100, 150), ("pb", 1.0, 100, 500)], (), now=200))
        # wait_gpu_projs 过滤占位、纯 CPU、held、dep，保留非占位 GPU 与整机独占
        reqs = [
            {"project": "pa1", "name": "hold_x", "ngpu": 1},
            {"project": "pa2", "name": "cpu_job", "ngpu": 0},
            {"project": "pb", "name": "paused_job", "ngpu": 1, "held": ("pause", "暂停")},
            {"project": "pb", "name": "dep_job", "ngpu": 1, "dep": ("wait", "等依赖")},
            {"project": "pb", "name": "host_excl", "ngpu": 0, "excl": "host"},
            {"project": "pa1", "name": "gpu_job", "ngpu": 1},
        ]
        self.assertEqual(self.m.wait_gpu_projs(reqs), {"pa1", "pb"})
        self.assertTrue(self.m.contended_from(pol, (), self.m.wait_gpu_projs(reqs)))

    def test_contended_short_job_finishes_before_next_tick(self):
        """#797 P2 回归：竞争态下 start()/grant() 放行的短 GPU 任务在下一轮 tick 前完成，usage_rec 仍准确补齐非空 c_spans；独用态为 []。"""
        root = Path(self.tmp.name) / "short_q"
        (root / "state").mkdir(parents=True, exist_ok=True)
        (root / "logs").mkdir(parents=True, exist_ok=True)
        (root / "jobs.txt").write_text("short_c\tpython3 -c 'import time; time.sleep(1.2)'\n")
        q = {"key": "q_short", "root": str(root), "jobs": "jobs.txt", "state": str(root / "state"),
             "logs": str(root / "logs"), "project": "pa", "stop": "kill", "gpus": None, "env": None}
        gpu = {"i": 0, "uuid": "GPU-0", "name": "fake", "total": 46068.0, "free": 45000.0}
        self.w.info = {"gpus": [gpu], "cpu_quota": 16.0, "mem": {"limit": 100.0, "anon": 5.0}}
        # 1) 竞争态下 start() 放行并在未再次调用 update_cspans 前结束收尾
        self.w._contended = True
        job = {"key": "short_c", "name": "short_c", "cmd": "python3 -c 'import time; time.sleep(1.2)'", "ngpu": 1,
               "vram": 40.0, "ram": 1.0, "cpus": 1, "excl": None, "tag": None,
               "est": {"vram": 40.0, "ram": 1.0, "cpus": 1, "cpu_src": "提示值"}}
        self.assertIsNone(self.w.start(q, job, [gpu]))
        k = next(iter(self.w.running))
        self.assertTrue(self.w.running[k]["use"].get("c_on"))
        t_wait = time.time()
        while not (root / "state" / "short_c.rc").exists() and time.time() - t_wait < 10:
            time.sleep(0.05)
        rec = self.w.usage_rec(self.w.running[k], "0", None, False)
        self.assertTrue(rec["c_spans"], "竞争态放行的短任务未跨 tick 也必须记入非空 c_spans")
        self.assertGreater(rec["c_spans"][0][1], rec["c_spans"][0][0])
        self.w.running.clear()
        # 2) 竞争态下 grant() 放行的短单元任务同样初始化 c_on 并记入 c_spans
        os.makedirs(self.m.SLOTS, exist_ok=True)
        r_slot = {"key": "slot:sc", "id": "sc", "pid": os.getpid(), "project": "pb", "name": "slot_short",
                  "ngpu": 1, "vram": 40.0, "ram": 1.0, "cpus": 1, "excl": None, "tag": None,
                  "est": {"vram": 40.0, "ram": 1.0, "cpus": 1, "cpu_src": "提示值"}}
        self.w.grant(r_slot, [gpu])
        self.assertTrue(self.w.running["slot:sc"]["use"].get("c_on"))
        self.w.running["slot:sc"]["t0"] -= 5.0
        self.w.running["slot:sc"]["use"]["c_t"] -= 5.0
        rec_s = self.w.usage_rec(self.w.running["slot:sc"], "0", None, False)
        self.assertTrue(rec_s["c_spans"])
        self.assertGreaterEqual(rec_s["c_spans"][0][1] - rec_s["c_spans"][0][0], 4)
        self.w.running.clear()
        # 3) 独用非竞争态下放行的同款短任务写 c_spans: []
        self.w._contended = False
        self.w.grant(dict(r_slot, key="slot:solo", id="solo"), [gpu])
        self.assertFalse(self.w.running["slot:solo"]["use"].get("c_on"))
        self.w.running["slot:solo"]["t0"] -= 5.0
        self.w.running["slot:solo"]["use"]["c_t"] -= 5.0
        rec_solo = self.w.usage_rec(self.w.running["slot:solo"], "0", None, False)
        self.assertEqual(rec_solo["c_spans"], [])

    def test_fit_queue_block_recomputes_contended_future_cuse(self):
        """#797 P2 回归：目标主机原先只有 A 独用（在跑剩 2h + 31m 资源屏障，contended=False），
        B 评估需跑 3h 的新 GPU 请求时 FitHost.queue_block 重算竞争态并补记 A 未来 2h，按 A=2、B=1 先放 B（与真放行零分叉）。"""
        now = self.hosts.now()
        # 写入主机 t 的 sched.json：A 与 B 属不同人员
        Path(self.w.p.sched).parent.mkdir(parents=True, exist_ok=True)
        Path(self.w.p.sched).write_text(json.dumps({
            "half_life_h": 24.0, "wait_cap_min": 30.0, "weight": {},
            "owner": {"pa": "pk-a", "pb": "pk-b"},
        }))
        st = {
            "t": now, "host": "t", "standalone": True,
            "info": {"gpus": [{"i": 0, "uuid": "GPU-0", "name": "A100", "total": 49152.0, "free": 24576.0}],
                     "mem": {"limit": 128.0, "anon": 10.0}, "cpu_quota": 16.0},
            "room": {"ram": 100.0, "margin": 8.0, "gpus": {"GPU-0": 24576.0}, "cpu": 14.0, "cpu_cap": 16},
            "running": [], "external": [], "overrides": [], "limits": {"tags": {}}, "gpu_procs": [],
            "waiting": [{
                "kind": "queue", "project": "pa", "name": "a_bar", "root": "/r", "queue": "a.txt",
                "since": now - 31 * 60, "ngpu": 1, "why": "显存不够",
                "pos": {"n": 1, "puse": 0.0, "focus": False, "ratio": 0.0, "barrier": True, "until": now + 7200},
            }],
            "share": {
                "wait_cap_min": 30.0, "half_life_h": 24.0, "weight": {},
                "use": {"pa": 2.0, "pb": 1.0},
                "cuse": {"pa": 0.0, "pb": 1.0},          # 此前 A 独用，未来 2h 未预记进人层
                "contended": False,
                "wait": ["pa"],
                "run": [["pa", 1.0, now - 600, now + 7200, []]],
            },
        }
        fh = self.m.FitHost("t", st, [], {})
        r_b = {"project": "pb", "name": "b_new", "root": "/rb", "queue": "b.txt"}
        x_b = {"key": "fit:b_new", "project": "pb", "name": "b_new", "ngpu": 1, "excl": None, "dur": 180.0, "cards": 1.0}
        # B 历史 cuse=1 < A 补记未来段后 cuse=2：B 排在 A 屏障之前，立刻可放行（返回 None）
        self.assertIsNone(fh.queue_block(r_b, x_b, now))
        # 对照 1：若 B 历史 cuse=3 > A 补记未来段后 cuse=2，且 3h 任务赶不上 2h 屏障：必须让位
        st2 = json.loads(json.dumps(st))
        st2["share"]["cuse"]["pb"] = 3.0
        fh2 = self.m.FitHost("t", st2, [], {})
        why2 = fh2.queue_block(r_b, x_b, now)
        self.assertIsNotNone(why2)
        self.assertIn("排在它后面", why2)
        # 对照 2：B 评估的是纯 CPU 任务（ngpu=0），不触发 GPU 竞争态，A 的 cuse 仍为 0 < B=1，仍按屏障让位
        x_cpu = {"key": "fit:b_cpu", "project": "pb", "name": "b_cpu", "ngpu": 0, "excl": None, "dur": 180.0, "cards": 0.0}
        why_cpu = fh.queue_block(r_b, x_cpu, now)
        self.assertIsNotNone(why_cpu)


if __name__ == "__main__":
    unittest.main()

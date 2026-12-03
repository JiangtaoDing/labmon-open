"""队列与状态流转：任务依赖（deps）、算力池清单、重复登记与并行清单（par=N）测试。"""
from __future__ import annotations

import contextlib
import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent, _HERE.parent.parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from fixtures import dead_pid, running_job  # noqa: E402
from helpers import UnitBase  # noqa: E402
from labmon import probe as P  # noqa: E402


class DepsTest(UnitBase):
    """任务依赖（after= 跑成功、afterany= 跑完）：按 项目 + 任务名 认（dep_state），没满足的不放行（dep_block，同被临时指令挡住），
    推演里排在依赖满足的时刻，占位任务排上后结束取 dep_end。"""

    def test_dep_end(self):
        k, e = self.m.dep_keys, self.m.dep_end
        keys = k({"project": "p", "deps": ["x", "q/y"], "deps_any": ["z"]})
        self.assertEqual(keys, [("p", "x", False), ("q", "y", False), ("p", "z", True)])
        ends = {("p", "x"): 500, ("q", "y"): 300, ("p", "z"): 200}
        self.assertEqual(e(keys, 100, ends), 500)                                     # 取最晚的
        self.assertEqual(e(keys, 600, ends), 600)                                     # 都已结束：不早于此刻
        self.assertIsNone(e(keys, 100, {("p", "x"): 500}))                            # 有不知道何时结束的
        self.assertIsNone(e(keys, 100, ends, {("p", "x")}))                           # after= 等的失败了：永远满足不了
        self.assertEqual(e(keys, 100, dict(ends, **{}), {("p", "z")}), 500)           # afterany= 等的失败了也算跑完
        self.assertEqual(self.m.dep_names(keys, "p"), "x、q/y、z")

    def test_dep_block_states(self):
        # a 清单：ok 跑成功、bad 失败、again 失败过又删了 .failed 重跑（还会跑）；b 清单的各行等它们；ghost 哪里都没有
        qs = self.hosts.queues({"a": ["ok|true", "bad|true", "again|true"],
                                "b": ["w1|true   # after=ok", "w2|true   # after=bad", "w3|true   # afterany=bad", "w4|true   # after=again",
                                      "w5|true   # after=ghost", "w6|true   # after=ok,pb/far"]}, "pa")
        os.makedirs(qs[0]["state"])
        for f in ("ok.done", "bad.failed"):
            Path(qs[0]["state"], f).write_text("")
        self.w.hist = [{"project": "pa", "name": "again", "rc": "1", "t1": 1, "ram_peak": 1.0},
                       {"project": "pb", "name": "far", "rc": "0", "t1": 2, "ram_peak": 1.0},
                       {"project": "pb", "name": "far", "rc": "137", "t1": 3, "ram_peak": 1.0, "requeued": True}]   # 被挤掉重排的不算失败
        now = time.time()
        self.w.queue_durs(qs)
        self.w.dep_state(qs, now)
        self.assertEqual({k: v for k, v in self.w.dep_idx.items() if k[1] in ("ok", "bad", "again", "far")},
                         {("pa", "ok"): "done", ("pa", "bad"): "failed", ("pa", "again"): "pending", ("pb", "far"): "done"})
        self.assertEqual(self.w.dead, {("pa", "bad")})
        blk = {n: self.w.dep_block(dict(h, project="pa", name=n), now) for n, h in self.w.qlists[qs[1]["key"]][1]}
        self.assertIsNone(blk["w1"])
        self.assertEqual(blk["w2"][0], "failed")
        self.assertIn("等的 bad 跑失败了", blk["w2"][1])
        self.assertIsNone(blk["w3"])                                                  # afterany= 不管成败
        self.assertEqual(blk["w4"], ("wait", "等 again 跑完"))                       # 还会跑、推演还没算出何时结束
        self.assertEqual(blk["w5"], ("wait", "等 ghost（%s）" % self.m.MISS_NOTE))       # 找不到：满 DEP_MISS_S 才报（#56）
        w5 = dict(self.w.qlists[qs[1]["key"]][1][4][1], project="pa", name="w5")
        self.assertEqual(self.w.dep_block(w5, now + self.m.DEP_MISS_S - 1)[0], "wait")
        self.assertEqual(self.w.dep_block(w5, now + self.m.DEP_MISS_S)[0], "missing")
        self.assertIn("找不到等的 ghost", self.w.dep_block(w5, now + self.m.DEP_MISS_S)[1])
        self.assertIsNone(blk["w6"])
        self.w.ends[("pa", "again")] = now + 3600
        self.assertEqual(self.w.dep_block(dict(self.w.qlists[qs[1]["key"]][1][3][1], project="pa", name="w4"), now),
                         ("wait", "等 again 跑完（预计 %s）" % self.m.now_str(now + 3600)[5:16]))

    def test_tick_holds_back_until_deps_done(self):
        # b1 等 a1：a1 在跑时 b1 不放行、不排位，等待项标 dep；a1 跑完（.done）后下一轮放行。c1 等的不存在：标 missing，记 dep 事件
        qs = self.hosts.queues({"a": ["a1|sleep 1   # gpus=0 est_min=1"], "b": ["b1|sleep 30   # gpus=0 after=a1"], "c": ["c1|true   # gpus=0 after=nope"]}, "pa")
        try:
            self.w.tick(qs, True)
            st = json.loads(Path(self.w.p.status).read_text())
            self.assertEqual({j["name"] for j in self.w.running.values()}, {"a1"})
            w = {x["name"]: x for x in st["waiting"]}
            self.assertEqual((w["b1"]["dep"], w["b1"]["pos"], w["b1"]["why"]), ("wait", None, w["b1"]["why"]))
            self.assertTrue(w["b1"]["why"].startswith("等 a1 跑完"))
            self.assertEqual(w["c1"]["dep"], "wait")                       # 找不到：满 DEP_MISS_S 才报
            self.assertEqual(self.events("dep"), [])
            plan = {j["name"]: j for ln in st["plan"]["lanes"] for j in ln["jobs"]}
            self.assertEqual(plan["b1"]["deps"], [["pa", "a1"]])
            j, t = next(iter(self.w.running.values())), time.time()
            while self.w.alive_job(j) and time.time() - t < 10:
                time.sleep(0.2)
            self.hosts.advance(self.m.DEP_MISS_S)
            self.w.tick(qs, False)                          # 先收尾 a1（.done），同一轮里 b1 的依赖就满足了；c1 满时限报找不到、记 dep 事件
            self.assertIn("b1", {j["name"] for j in self.w.running.values()})
            st = json.loads(Path(self.w.p.status).read_text())
            self.assertEqual({x["name"]: x["dep"] for x in st["waiting"]}["c1"], "missing")
            self.assertEqual([e["name"] for e in self.events("dep")], ["c1"])
            self.assertTrue(Path(qs[0]["state"], "a1.done").exists())
        finally:
            for j in self.w.running.values():
                os.killpg(j["pid"], 9)

    def test_forecast_gates_and_holds(self):
        # 本机：b1、hold_local 都等 a2（a2 排在 a1 后面，第一遍里晚于它们才推演到，等它排上再放）；n1 接在 hold_local 后面。
        # 别的主机：hold_peer 等 pb 在 o 上的 b9（那台 plan 里 5 小时后结束）。已跑完：old_ok 有 rc=0 的用量记录，old_mark 有 .done。
        # hold_ghost 等的哪里都找不到：排不上。运行中的 hold_run 也等 a2：按第二遍算预计结束
        now = time.time()
        self.cards(40000)
        qs = self.hosts.queues({"a": ["a1|true   # vram=20 est_min=60", "old_mark|true", "a2|true   # vram=20 est_min=30"],
                                "h1": ["hold_local|sleep 1   # est_min=900 after=a2", "n1|true   # gpus=0 est_min=10"],
                                "h2": ["hold_peer|sleep 1   # est_min=900 after=pb/b9"],
                                "h3": ["hold_done|sleep 1   # est_min=900 after=old_ok,pa/old_mark"],
                                "h4": ["hold_ghost|sleep 1   # est_min=900 after=ghost"],
                                "h5": ["hold_run|sleep 1   # est_min=900 after=a2"],
                                "h6": ["b1|true   # vram=10 est_min=20 after=a2"]}, "pa")
        os.makedirs(qs[0]["state"])
        Path(qs[0]["state"], "old_mark.done").write_text("")
        self.w.hist = [{"project": "pa", "name": "old_ok", "rc": "0", "t0": now - 7200, "t1": now - 3600, "ram_peak": 1.0}]
        self.hosts.status("o", plan={"t": now, "lanes": [{"project": "pb", "jobs": [{"name": "b9", "t0": now, "t1": now + 5 * 3600}]}]},
                          todo=[{"project": "pb", "jobs": ["b9"], "deps": {}, "held": None}])
        self.w.running["h5"] = {"key": "h5", "kind": "queue", "name": "hold_run", "project": "pa", "t0": now - 600, "deps": [], "deps_any": [],
                                "gpus": [], "use": {}, "est": None, "excl": None, "tag": None}
        _, reqs = self.w.requests(qs, False)
        self.w.queue_durs(qs)
        self.w.dep_state(qs, now)
        self.w.dep_miss[("pa", "ghost")] = now - self.m.DEP_MISS_S       # 找不到已满时限
        for r in reqs:
            self.w.prep(r, now, {})
        dep = {r["name"]: (r["dep"] or [None])[0] for r in reqs}
        self.assertEqual({k: dep[k] for k in ("hold_local", "hold_peer", "hold_done", "hold_ghost", "b1")},
                         {"hold_local": "wait", "hold_peer": "wait", "hold_done": None, "hold_ghost": "missing", "b1": "wait"})
        self.w.forecast(qs, reqs, {}, now, self.m.POLICY)
        plan = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}
        stuck = {os.path.basename(ln["root"]): ln["stuck"] for ln in self.w.plan["lanes"] if ln.get("stuck")}
        self.assertAlmostEqual(plan["a2"]["t1"], now + 90 * 60, delta=2)
        self.assertAlmostEqual(plan["b1"]["t0"], now + 90 * 60, delta=2)                      # 等依赖满足才排，不按资源提前放
        self.assertEqual(plan["b1"]["deps"], [["pa", "a2"]])
        self.assertAlmostEqual(plan["hold_local"]["t0"], now + 90 * 60, delta=2)
        self.assertAlmostEqual(plan["hold_local"]["t1"], now + 90 * 60, delta=2)              # 依赖满足就放行
        self.assertAlmostEqual(plan["n1"]["t0"], now + 90 * 60, delta=2)
        self.assertAlmostEqual(plan["hold_peer"]["t1"], now + 5 * 3600, delta=2)
        self.assertEqual(plan["hold_peer"]["deps"], [["pb", "b9"]])
        self.assertAlmostEqual(plan["hold_done"]["t1"], now, delta=2)
        self.assertNotIn("hold_ghost", plan)
        self.assertEqual(stuck["h4"], "hold_ghost 等的 ghost 跑不成或不知道何时跑完")
        self.assertTrue(plan["hold_run"]["run"])
        self.assertAlmostEqual(plan["hold_run"]["t1"], now + 90 * 60, delta=2)                  # 运行中的也按第二遍
        self.assertEqual(plan["hold_run"]["deps"], [["pa", "a2"]])
        self.assertNotIn("deps", plan["a2"])
        self.assertAlmostEqual(self.w.run_end(self.w.running["h5"], now), now + 90 * 60, delta=2)
        self.w.ends[("pa", "a2")] = 0                                                              # a2 跑完了、它还没放行：算现在，不按超时往后推
        self.assertEqual(self.w.run_end(self.w.running["h5"], now + 10), now + 10)

    def test_dep_why_matches_forecast_start(self):
        # #166：同份 status.json 中等待项的 why 预计时刻必须与推演 start 一致：
        # 1) 跨主机 peer_ends 从 16 小时后提前到 2 小时后：当轮立即重推，且同轮刷新 why，why 与 start 一致；
        # 2) 已 stopped 的旧主机留有更晚的旧 plan：不污染 peer_ends / self.ends，且不再维护旧 peer_end 兼容表；
        # 3) 依赖之一刚 .done（旧 ends 记着 14 小时后）：同轮 why 不再被已 done 的旧项拉高；
        # 4) 本机 4 层依赖链（清单倒序：s3 → s2 → s1 → t0）：forecast 迭代收敛，why 预计时刻与 start 一致。
        now = time.time()
        self.cards(40000)
        qs = self.hosts.queues({
            "a_wait": ["w_peer|true   # gpus=0 est_min=10 after=pb/p_fast,pb/p_done"],
            "b_chain": ["# labmon: par=3",
                        "s3|true   # gpus=0 est_min=10 after=s2",
                        "s2|true   # gpus=0 est_min=60 after=s1",
                        "s1|true   # gpus=0 est_min=30 after=t0"],
            "c_cpu": ["t0|sleep 5   # gpus=0 est_min=120"],
        }, "pa")
        # 初始：主机 o1 上 p_fast 预计 16 小时后完、p_done 预计 14 小时后完
        self.hosts.status("o1",
                          plan={"t": now, "lanes": [{"project": "pb", "jobs": [
                              {"name": "p_fast", "t0": now, "t1": now + 16 * 3600},
                              {"name": "p_done", "t0": now, "t1": now + 14 * 3600},
                          ]}]},
                          todo=[{"project": "pb", "jobs": ["p_fast", "p_done"], "deps": {}, "held": None}])
        # 已 stopped 的旧主机 o_old 留着 20 小时后的旧 plan：不应污染有效主机
        self.hosts.status("o_old",
                          plan={"t": now, "lanes": [{"project": "pb", "jobs": [
                              {"name": "p_fast", "t0": now, "t1": now + 20 * 3600},
                          ]}]},
                          todo=[{"project": "pb", "jobs": ["p_fast"], "deps": {}, "held": None}],
                          stopped=True)
        try:
            self.w.tick(qs, True)
            st1 = json.loads(Path(self.w.p.status).read_text())
            w1 = {x["name"]: x for x in st1["waiting"]}
            # 首轮即一致（不缺预计时刻，也不被 o_old 20h 污染；只维护 peer_ends，不再留旧 peer_end 兼容表）
            self.assertFalse(hasattr(self.w, "peer_end"))
            self.assertIn("o1", self.w.peer_ends)
            self.assertNotIn("o_old", self.w.peer_ends)
            self.assertAlmostEqual(w1["w_peer"]["start"], now + 16 * 3600, delta=60)
            self.assertIn("（预计 %s）" % self.m.now_str(w1["w_peer"]["start"])[5:16], w1["w_peer"]["why"])
            # 本机 4 层依赖链（t0 120m → s1 30m → s2 60m → s3）：每层 why 预计时刻与 start 完全一致
            for name in ("s1", "s2", "s3"):
                self.assertIsNotNone(w1[name]["start"])
                self.assertIn("（预计 %s）" % self.m.now_str(w1[name]["start"])[5:16], w1[name]["why"], (name, w1[name]))
            self.assertAlmostEqual(w1["s3"]["start"] - w1["s1"]["start"], 90 * 60, delta=120)

            # 第 2 轮（推进 PEER_EVERY，但仍未到 FORECAST_EVERY）：o1 上 p_fast 提前到 2 小时后、p_done 已跑完
            self.hosts.advance(self.m.PEER_EVERY + 5)
            t2 = time.time()
            self.hosts.status("o1",
                              plan={"t": t2, "lanes": [{"project": "pb", "jobs": [
                                  {"name": "p_fast", "t0": t2, "t1": t2 + 2 * 3600},
                              ]}]},
                              todo=[{"project": "pb", "jobs": ["p_fast"], "deps": {}, "held": None}])
            self.hosts.usage("o1", [{"project": "pb", "name": "p_done", "rc": "0", "t0": t2 - 600, "t1": t2 - 10, "ram_peak": 1.0}])
            self.w.tick(qs, False)
            st2 = json.loads(Path(self.w.p.status).read_text())
            w2 = {x["name"]: x for x in st2["waiting"]}
            # 旧代码：plan_key 漏跨主机结束时刻或同轮 prep 早于 forecast，why 仍写 16h/14h 而 start 是 2h
            self.assertAlmostEqual(w2["w_peer"]["start"], t2 + 2 * 3600, delta=60)
            self.assertIn("（预计 %s）" % self.m.now_str(w2["w_peer"]["start"])[5:16], w2["w_peer"]["why"])
            self.assertNotIn("p_done", w2["w_peer"]["why"])
        finally:
            for j in self.w.running.values():
                try:
                    os.killpg(j["pid"], 9)
                    os.waitpid(j["pid"], 0)
                except OSError:
                    pass

    def blocked(self, qs, now=None):
        """各清单队首的 dep_block：{任务: (状态, 原因) 或 None}。"""
        now = now or time.time()
        self.w.queue_durs(qs)
        self.w.dep_state(qs, now)
        return {r["name"]: self.w.dep_block(r, now) for r in self.w.requests(qs, False)[1]}

    def test_list_state(self):
        # 本机清单的状态（写进状态的 todo）：在跑的排最前、其余按清单顺序，标完的不列；只列写了依赖的；暂停的清单照样列、标 held
        qs = self.hosts.queues({"a": ["a0|true", "a1|true", "a2|true   # after=a9,pb/x afterany=a8"], "b": ["b1|true"]}, "pa")
        for q, f in ((qs[0], "a0.done"), (qs[1], "paused")):
            os.makedirs(q["state"], exist_ok=True)
            Path(q["state"], f).write_text("")
        self.w.running[qs[0]["key"]] = {"key": qs[0]["key"], "kind": "queue", "name": "a2", "project": "pa", "t0": time.time(), "deps": [], "deps_any": []}
        self.w.queue_durs(qs)
        self.w.list_state(qs)
        self.assertEqual(self.w.todo, [{"project": "pa", "root": qs[0]["root"], "queue": "jobs/q.txt", "jobs": ["a2", "a1"], "deps": {}, "gang": {}, "held": None},
                                       {"project": "pa", "root": qs[1]["root"], "queue": "jobs/q.txt", "jobs": ["b1"], "deps": {}, "gang": {}, "held": "paused"}])
        self.assertEqual(self.w.marks, {("pa", "a0"): "done"})
        del self.w.running[qs[0]["key"]]
        self.w.list_state(qs)
        self.assertEqual(self.w.todo[0]["deps"], {"a2": [["pa", "a9"], ["pb", "x"], ["pa", "a8"]]})

    def test_peer_todo(self):
        # 别的主机上被等的任务按那台状态里的 todo 认还会跑：排在时长不明的任务后面、所在清单被挡住的都看得到，
        # 以前跑成功过的（删了 .done 重跑）接着等；那台写状态之后才记下的用量记录说了算
        qs = self.hosts.queues({"b": ["B|true   # gpus=0 after=pb/A"]}, "pa")
        now = time.time()
        self.w.hist = [{"project": "pb", "name": "A", "rc": "0", "t1": now - 86400}]
        self.hosts.status("o", todo=[{"project": "pb", "jobs": ["x1", "A"], "deps": {}, "held": None}])
        self.assertEqual(self.blocked(qs)["B"], ("wait", "等 pb/A 跑完"))
        self.w.hist.append({"project": "pb", "name": "A", "rc": "0", "t1": now + 5})
        self.assertIsNone(self.blocked(qs)["B"])
        self.w.hist.pop()
        self.hosts.status("o", todo=[{"project": "pb", "jobs": ["x1", "A"], "deps": {}, "held": "drain"}])     # 所在主机 drain：写清
        self.assertEqual(self.blocked(qs)["B"], ("wait", "等 pb/A 跑完；pb/A 所在主机 drain 中"))
        self.hosts.status("o", todo=[{"project": "pb", "jobs": ["A"], "deps": {}, "held": None}], age=600)     # 那台 worker 不在（续租重启）：照样等
        self.assertEqual(self.blocked(qs)["B"], ("wait", "等 pb/A 跑完；pb/A 在 o 上，那台 worker 已 10 分钟没更新"))
        self.hosts.status("o", todo=[{"project": "pb", "jobs": ["A"], "deps": {}, "held": None}], age=self.m.DEP_STALE_S + 60)
        self.assertIsNone(self.blocked(qs)["B"])                                                  # 不在太久：退回用量记录（跑成功过）
        self.w.hist = []
        t = time.time()
        self.assertEqual(self.blocked(qs, t)["B"][0], "wait")                                     # 找不到：满 DEP_MISS_S 才报
        self.assertEqual(self.blocked(qs, t + self.m.DEP_MISS_S)["B"][0], "missing")
        self.hosts.status("o", todo=[{"project": "pb", "jobs": ["A"], "deps": {}, "held": None}], stopped=True)   # worker stop 过（归还）：不算
        self.assertEqual(self.blocked(qs, t + self.m.DEP_MISS_S)["B"][0], "missing")

    def test_last_outcome(self):
        # 结果看最后一次：本机清单有这一行的按标记（跑成功过、重跑失败了算失败），清单里没有的看用量记录的最后一次；
        # 几条清单说法不一的看用量记录，没有记录算失败；几秒内就失败、没量到用量的记录也读回来
        qs = self.hosts.queues({"a": ["A|true"], "c": ["C|true"], "c2": ["C|true"],
                                "b": ["B1|true   # after=A", "B2|true   # after=pb/far", "B3|true   # after=C"]}, "pa")
        for q, f in ((qs[0], "A.failed"), (qs[1], "C.done"), (qs[2], "C.failed")):
            os.makedirs(q["state"], exist_ok=True)
            Path(q["state"], f).write_text("")
        self.hosts.usage("o", [{"project": "pa", "name": "A", "rc": "0", "t1": 1, "ram_peak": 1.0}, {"project": "pb", "name": "far", "rc": "0", "t1": 2, "ram_peak": 1.0},
                               {"project": "pb", "name": "far", "rc": "1", "t1": 3, "ram_peak": None}])
        self.w.reload_hist()
        self.assertEqual(len(self.w.hist), 3)
        self.assertEqual(self.m.estimate(self.w.hist, {"project": "pb", "name": "far", "tag": None, "ram": 2.0, "vram": 0.0})["src"], "同名 近 1 次峰值 ×1.1")
        self.w.queue_durs(qs)
        self.w.dep_state(qs, time.time())
        self.assertEqual({k[1]: self.w.dep_idx[k] for k in (("pa", "A"), ("pb", "far"), ("pa", "C"))}, {"A": "failed", "far": "failed", "C": "failed"})
        self.w.hist.append({"project": "pa", "name": "C", "rc": "0", "t1": 4})
        self.w.dep_state(qs, time.time())
        self.assertEqual(self.w.dep_idx[("pa", "C")], "done")

    def test_dep_cycle(self):
        # 清单顺序也算依赖：等排在自己后面的、互相等的（跨项目、跨主机）、等自己的都标 cycle，原因写出这一圈；tick 记 dep 事件
        qs = self.hosts.queues({"a": ["B|true   # gpus=0 after=A", "A|true   # gpus=0"], "c": ["C|true   # gpus=0 after=pb/D"],
                                "s": ["S|true   # gpus=0 after=S"], "e": ["E|true   # gpus=0 after=pb/F"]}, "pa")
        qs += self.hosts.queues({"d": ["D|true   # gpus=0 after=pa/C"]}, "pb")
        self.hosts.status("o", todo=[{"project": "pb", "jobs": ["X", "F"], "deps": {"X": [["pa", "E"]]}, "held": None}])
        blk = self.blocked(qs)
        why = "依赖成环，谁也轮不到：%s。改清单顺序或 after= 后下一轮生效"
        self.assertEqual(blk["B"], ("cycle", why % "B 等 A，A 排在 B 后面"))
        self.assertEqual(blk["C"], ("cycle", why % "C 等 pb/D，pb/D 等 C"))
        self.assertEqual(blk["D"], ("cycle", why % "D 等 pa/C，pa/C 等 D"))
        self.assertEqual(blk["S"], ("cycle", why % "S 等它自己"))
        self.assertEqual(blk["E"], ("cycle", why % "E 等 pb/F，pb/F 排在 pb/X 后面，pb/X 等 E"))
        self.w.tick(qs, True)
        st = json.loads(Path(self.w.p.status).read_text())
        self.assertEqual({w["name"]: w["dep"] for w in st["waiting"]}, {n: "cycle" for n in "BCDSE"})
        self.assertEqual(sorted(e["name"] for e in self.events("dep")), list("BCDES"))
        self.assertEqual({k: v for k, v in st["todo"][0].items() if k not in ("root", "queue")}, {"project": "pa", "jobs": ["B", "A"], "deps": {"B": [["pa", "A"]]}, "gang": {}, "held": None})


    def test_dep_cycle_par_window(self):
        # Codex 审 #159 第三轮：并行清单（par=2）里 a after=y 在前、b 与另一条清单的 y 成组：b 与 a 同在窗口里，不排在 a 后面，不算成环
        qs = self.hosts.queues({"s": ["# labmon: par=2", "a|true   # gpus=0 after=y", "b|true   # gpus=0 gang=g:2"],
                                "u": ["y|true   # gpus=0 gang=g:2"]}, "pa")
        blk = self.blocked(qs)
        self.assertNotEqual((blk.get("a") or [None])[0], "cycle", blk)
        self.assertNotEqual((blk.get("y") or [None])[0], "cycle", blk)
        self.assertEqual(self.w.todo[0].get("par"), 2)                  # 写进状态的 todo：别的主机认依赖图时同样按窗口

    def test_dep_cycle_par_window_deadlock(self):
        # #334：par=3 并行清单窗口内前 3 行全部在等窗口外靠后的上游任务 -> 全部检出 cycle，并给出清晰修正提示；
        # 间接链式依赖窗口外（A after=B, B after=C）同样检出；窗口内另有任务等待他处可解任务时不误报
        qs = self.hosts.queues({
            "p3": [
                "# labmon: par=3",
                "J1|true   # gpus=0 after=U1",
                "J2|true   # gpus=0 after=U1",
                "J3|true   # gpus=0 after=U2",
                "U1|true   # gpus=0",
                "U2|true   # gpus=0",
            ],
            "p2_chain": [
                "# labmon: par=2",
                "A|true   # gpus=0 after=B",
                "B|true   # gpus=0 after=C",
                "C|true   # gpus=0",
            ],
            "p2_ok": [
                "# labmon: par=2",
                "M1|true   # gpus=0 after=M3",
                "M2|true   # gpus=0 after=Y",
                "M3|true   # gpus=0",
            ],
            "helper": [
                "Y|true   # gpus=0",
            ],
        }, "pa")
        blk = self.blocked(qs)
        for name in ("J1", "J2", "J3", "A", "B"):
            self.assertEqual((blk.get(name) or [None])[0], "cycle", blk)
            self.assertIn("窗口内任务均在等窗口外靠后的任务，请将上游行挪到前面", blk[name][1])
        self.assertEqual((blk.get("M1") or [None])[0], "wait", blk)
        self.assertEqual((blk.get("M2") or [None])[0], "wait", blk)
        # tick 写出 waiting[].dep == "cycle" 与 dep 事件
        self.w.tick(qs[:1], True)
        st = json.loads(Path(self.w.p.status).read_text())
        self.assertEqual({w["name"]: w["dep"] for w in st["waiting"]}, {"J1": "cycle", "J2": "cycle", "J3": "cycle"})
        self.assertEqual(sorted(e["name"] for e in self.events("dep")), ["J1", "J2", "J3"])


class PoolListTest(UnitBase):
    """交给算力池的清单（#24）：worker add --host pool 登记在共享盘 HOME/hosts/pool/queues/（池没有 worker、没有状态）；
    收的清单有限制，停法缺省 term；别处 after= 等池里的行算还会跑，不报找不到。"""

    def setUp(self):
        super().setUp()
        self.q, = self.hosts.queues({"p": ["A|true   # gpus=1", "A2|true   # gpus=1"]}, "pa")
        os.makedirs(self.q["state"])

    def add(self, *extra, jobs="jobs/q.txt"):
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", out):
            rc = self.m.main(["add", self.q["root"], jobs, "--host", "pool", "--project", "pa", *extra])
        return rc, out.getvalue()

    def regs(self):
        return [json.loads(f.read_text()) for f in (self.hosts.home / "hosts" / "pool" / "queues").glob("*.json")]

    def test_add_pool_keeps_stop_and_allows_boundary_hold(self):
        # #87、#212：共有型算力池不再强改 --stop term，允许默认 boundary 与占位任务 hold_*
        rc, out = self.add()
        self.assertEqual(rc, 0, out)
        reg, = self.regs()
        self.assertEqual((reg["project"], reg.get("stop")), ("pa", None))
        self.assertIsNone(reg.get("gpus"))
        rc, out = self.add("--stop", "boundary")
        self.assertEqual(rc, 0, out)
        Path(self.q["jobs_path"]).write_text("hold_wait|sleep 1\n")
        rc, out = self.add()
        self.assertEqual(rc, 0, out)

    def test_add_pool_refuses(self):
        # #212：共有型算力池仍拒绝 --gpus 与成组起跑 gang=
        rc, out = self.add("--gpus", "0")
        self.assertEqual(rc, 2)
        self.assertIn("--gpus", out)
        Path(self.q["jobs_path"]).write_text("A|true   # gpus=1 gang=g:2\nB|true   # gpus=1 gang=g:2\n")
        rc, out = self.add()
        self.assertEqual(rc, 2)
        self.assertIn("成组", out)
        self.assertEqual(self.regs(), [])

    def test_after_pool_row_waits_not_missing(self):
        # t 上的 B 等池里的 A：池目录里登记着、A 还没跑，算还会跑；满 DEP_MISS_S 也不报找不到，原因写在池里等
        rc, out = self.add()
        self.assertEqual(rc, 0, out)
        qb, = self.hosts.queues({"b": ["B|true   # gpus=0 after=A"]}, "pa")
        self.w.tick([qb], True)
        st = json.loads(Path(self.w.p.status).read_text())
        (x,) = [x for x in st["waiting"] if x["name"] == "B"]
        self.assertIn("在算力池里等着放到某台", x["why"])
        self.hosts.advance(self.m.DEP_MISS_S + 1)
        self.w.peer_t = 0
        self.w.tick([qb], False)
        st = json.loads(Path(self.w.p.status).read_text())
        (x,) = [x for x in st["waiting"] if x["name"] == "B"]
        self.assertNotEqual(x.get("dep"), "missing")
        self.assertEqual(self.events("dep"), [])
        self.assertEqual(self.w.running, {})


    def test_pool_heads_dep(self):
        # #25：worker 状态的 pool_heads 给看板池清单的队首、还剩几行、依赖满足没有（按这台的 dep_state：别的主机还在跑的算 wait）、暂停；
        # 跑完的不列（旧代码状态里没有 pool_heads）
        Path(self.q["jobs_path"]).write_text("A|true   # gpus=1 after=X\nA2|true   # gpus=1\n")
        rc, out = self.add()
        self.assertEqual(rc, 0, out)
        qx, = self.hosts.queues({"x": ["X|true   # gpus=0"]}, "pa")
        self.hosts.status("o", running=[running_job("X", "pa", root=qx["root"])],
                          todo=[{"project": "pa", "root": qx["root"], "queue": "jobs/q.txt", "jobs": ["X"], "deps": {}, "held": None}])
        self.w.tick([], True)
        st = json.loads(Path(self.w.p.status).read_text())
        k = "pool|%s|jobs/q.txt" % os.path.normpath(self.q["root"])
        h = st["pool_heads"][k]
        self.assertEqual((h["head"], h["n"], h["held"]), ("A", 2, None))
        self.assertEqual(h["dep"][0], "wait")
        Path(self.q["state"], "A.done").write_text("")
        self.w.peer_t = 0
        self.w.tick([], False)
        h = json.loads(Path(self.w.p.status).read_text())["pool_heads"][k]
        self.assertEqual((h["head"], h["n"], h["dep"]), ("A2", 1, None))
        Path(self.q["state"], "A2.done").write_text("")
        self.w.peer_t = 0
        self.w.tick([], False)
        h = json.loads(Path(self.w.p.status).read_text())["pool_heads"][k]      # 都跑完了照样列（#86）：head 为 null
        self.assertEqual((h["head"], h["n"], h["dep"]), (None, 0, None))


    def test_pool_heads_par_window(self):
        # Codex 审 #159 第四轮：池里的并行清单（par=2）A after=B 在前、B 独立：队首取窗口里依赖满足的 B，不把 A 判成 B 排在它后面的环、挡住整条
        Path(self.q["jobs_path"]).write_text("# labmon: par=2\nA|true   # gpus=1 after=B\nB|true   # gpus=1\n")
        rc, out = self.add()
        self.assertEqual(rc, 0, out)
        self.w.tick([], True)
        k = "pool|%s|jobs/q.txt" % os.path.normpath(self.q["root"])
        h = json.loads(Path(self.w.p.status).read_text())["pool_heads"][k]
        self.assertEqual((h["head"], h["n"], h["dep"]), ("B", 2, None))

    def test_pool_todo_multi_pool_readd_wakes_sleeping(self):
        # Codex P2：同 worker_home 下存在多个池目录时，各池目录登记缓存相互独立；
        # 池清单跑空满 2 天进入 sleeping 后，删除 .done 并重新 worker add 必须触发 changed=True 立即唤醒，不被另一池目录清空缓存。
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", out):
            rc = self.m.main(["add", self.q["root"], "jobs/q.txt", "--host", "pool:a100", "--project", "pa"])
        self.assertEqual(rc, 0, out.getvalue())
        # 同时存在第二个合法池目录（哪怕空着，rtx4090 排在 a100 之后）
        (self.hosts.home / "hosts" / "pool:rtx4090" / "queues").mkdir(parents=True, exist_ok=True)
        for name in ("A", "A2"):
            Path(self.q["state"], f"{name}.done").write_text("")
        self.w.peer_t = 0
        self.w.tick([], True)
        self.hosts.advance(self.m.IDLE_REG_S + 10)
        self.w.peer_t = 0
        self.w.tick([], False)
        k = "pool:a100|%s|jobs/q.txt" % os.path.normpath(self.q["root"])
        st = json.loads(Path(self.w.p.status).read_text())
        self.assertTrue(st["pool_heads"][k].get("sleeping"), st["pool_heads"])
        # 删除 .done 并重新 worker add（不改清单文件），应立刻唤醒
        Path(self.q["state"], "A.done").unlink()
        self.hosts.advance(2)
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", out):
            rc = self.m.main(["add", self.q["root"], "jobs/q.txt", "--host", "pool:a100", "--project", "pa"])
        self.assertEqual(rc, 0, out.getvalue())
        self.w.peer_t = 0
        self.w.tick([], False)
        h = json.loads(Path(self.w.p.status).read_text())["pool_heads"][k]
        self.assertFalse(h.get("sleeping"), h)
        self.assertEqual((h["head"], h["n"]), ("A", 1))

    def test_fit_list_read_failure_returns_error(self):
        # Codex P2：清单文件存在但读取失败（_jobs_ok=False）时，fit --list --json 返回非 0 错误，绝不返回退出码 0 + head=null 误判为已完成。
        self.w.tick([], True)
        cmod = self.m.fit_list.__globals__["_C"]
        orig_read = cmod.read

        def fail_jobs(path, default=""):
            if os.path.normpath(str(path)) == os.path.normpath(str(self.q["jobs_path"])):
                return None
            return orig_read(path, default)

        out = io.StringIO()
        with mock.patch.object(cmod, "read", side_effect=fail_jobs), \
                mock.patch("sys.stdout", out), mock.patch("sys.stderr", out):
            rc = self.m.fit_list(self.w.p, self.q["root"], "jobs/q.txt", "pa", [self.w.host], as_json=True)
        self.assertEqual(rc, 2, out.getvalue())
        self.assertNotIn('"head": null', out.getvalue())


class SharedBoundaryTest(UnitBase):
    """算力池共享队列的逻辑身份与协议边界（#581 PR1）：登记在 hosts/<池伪主机 id>/shared/，旧的扫法（hosts/*/queues）看不到，
    worker 不当普通清单放行、不进池待放；登记目录表（reg_dirs）把它算一处，查状态目录冲突与搬登记都认得；current 第 6 段 a<N> 与 .verify 标记读得出。"""

    def setUp(self):
        super().setUp()
        self.q, = self.hosts.queues({"s": ["j1|sleep 30   # gpus=0", "j2|sleep 30   # gpus=0"]}, "pa")
        os.makedirs(self.q["state"])

    def shared_reg(self, phid="pool:a100", jobs="jobs/q.txt"):
        d = self.hosts.home / "hosts" / phid / "shared"
        d.mkdir(parents=True, exist_ok=True)
        f = d / (self.m.qslug(self.q["root"], jobs) + ".json")
        f.write_text(json.dumps({"root": self.q["root"], "jobs": jobs, "project": "pa", "added": self.m.now_str()}))
        return f

    def add(self, host, jobs="jobs/q.txt"):
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", out):
            rc = self.m.main(["add", self.q["root"], jobs, "--host", host, "--project", "pa"])
        return rc, out.getvalue()

    def test_shared_identity(self):
        P_ = self.m
        self.assertEqual(P_.shared_key("pool:a100"), "pool:a100/shared")
        self.assertEqual(P_.shared_key("pool"), "pool/shared")
        with self.assertRaises(ValueError):
            P_.shared_key("h1")                                   # 只有池伪主机有共享登记目录
        self.assertEqual(P_.shared_host_of("pool:a100/shared"), "pool:a100")
        self.assertEqual(P_.shared_host_of("pool/shared"), "pool")
        for k in ("pool:a100", "h1/shared", "pool:a100/queues", None, "pool:/shared"):
            self.assertIsNone(P_.shared_host_of(k), k)
        self.assertEqual([P_.parse_attempt(x) for x in ("a1", "a12", "a", "x3", "", None, "a1x")], [1, 12, None, None, None, None, None])

    def test_read_current_attempt(self):
        # 第 6 段 a<N> 是共享认领的第几次；普通行（4、5 段）为 None，按位置取的前 4 项不变
        t0 = self.m.now_str()
        Path(self.q["state"], "current").write_text("j1 101 %s t a3\nj2 102 %s o\nj3 103 %s t ax\n" % (t0, t0, t0))
        cur = self.m.read_current(self.q["state"])
        self.assertEqual([(c[0], c[1], c[3], c[4]) for c in cur], [("j1", 101, "t", 3), ("j2", 102, "o", None), ("j3", 103, "t", None)])
        self.assertEqual(self.m.run_elsewhere("t", self.q, cur[1], set()), "o")
        self.assertIsNone(self.m.run_elsewhere("t", self.q, cur[0], set()))

    def test_next_jobs_skips_verify(self):
        # 待核验（.verify）的行不进窗口：清单切回整条调度后同样不重跑，等 queue retry
        Path(self.q["state"], "j1.verify").write_text(json.dumps({"attempt": 1, "host": "o"}))
        self.assertEqual([j["name"] for j in self.m.next_jobs(self.q)], ["j2"])
        raw = P.queue_gpu_queue({"root": self.q["root"], "jobs": "jobs/q.txt", "me": "t"})
        self.assertIn("j1.verify", raw["marks"])                  # 看板探针一并读回标记

    def test_probe_reads_attempt(self):
        Path(self.q["state"], "current").write_text("j1 %d %s o a2\n" % (os.getpid(), self.m.now_str()))
        c, = P.queue_gpu_queue({"root": self.q["root"], "jobs": "jobs/q.txt", "me": "t"})["current"]
        self.assertEqual((c["name"], c["host"], c["attempt"]), ("j1", "o", 2))
        Path(self.q["state"], "current").write_text("j1 %d %s o\n" % (os.getpid(), self.m.now_str()))
        c, = P.queue_gpu_queue({"root": self.q["root"], "jobs": "jobs/q.txt", "me": "t"})["current"]
        self.assertNotIn("attempt", c)

    def test_shared_registration_invisible_to_worker(self):
        # 协议边界：共享目录里的登记不是本机登记、也不是池待放（pool_todo 只扫 hosts/*/queues），worker 不放行、不列队首
        self.shared_reg()
        self.hosts.register("pool:a100", "s", "pa").unlink()      # 池伪主机目录在、queues 空
        self.w.tick(self.w.registry(), True)
        st = json.loads(Path(self.w.p.status).read_text())
        self.assertEqual(self.w.running, {})
        self.assertEqual(st["queues"], [])
        self.assertEqual(st.get("pool_heads") or {}, {})
        self.assertFalse(Path(self.q["state"], "current").exists())
        # 对照：同一条清单登记在 hosts/pool:a100/queues（整条交给池）时池队首照常列出
        self.hosts.register("pool:a100", "s", "pa")
        self.w.peer_t = 0
        self.w.tick(self.w.registry(), False)
        self.assertEqual(len(json.loads(Path(self.w.p.status).read_text())["pool_heads"]), 1)

    def test_reg_dirs_and_state_conflict_see_shared(self):
        # 共享目录也算一处登记：别的清单共用它的状态目录被拒，提示写明在哪个池的共享队列里
        self.shared_reg()
        self.assertEqual(self.m.reg_dirs()["pool:a100/shared"], str(self.hosts.home / "hosts" / "pool:a100" / "shared"))
        for n in ("q", "b"):
            Path(self.q["root"], "jobs", n + ".env").write_text("QUEUE_STATE=state\n")
        Path(self.q["root"], "jobs", "b.txt").write_text("b1|true   # gpus=0\n")
        rc, out = self.add("t", "jobs/b.txt")
        self.assertEqual(rc, 2, out)
        self.assertIn("已被算力池 pool:a100 的共享队列里登记的 %s/jobs/q.txt 用着" % self.q["root"], out)

    def test_add_elsewhere_moves_shared_registration(self):
        # 同一条清单只登记一处（#95）：登记到别处时共享目录里的那份一并搬走，不留两处各放各的
        f = self.shared_reg()
        rc, out = self.add("t")
        self.assertEqual(rc, 0, out)
        self.assertFalse(f.exists())
        self.assertEqual(len(list((self.hosts.home / "hosts" / "t" / "queues").glob("*.json"))), 1)


class SelfPoolTest(UnitBase):
    """入池的自用主机（#79）：看板把池清单放到这台时 worker add --pool，登记里记 pool；它与主人自己的清单在同一台按人的份额排（不另设优先），
    状态的 queues、todo 带 pool，offers 不叫会话挪它（落点由看板定）。"""

    def add(self, q, *extra):
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", out):
            rc = self.m.main(["add", q["root"], "jobs/q.txt", "--host", "t", "--project", q["project"], *extra])
        return rc, out.getvalue()

    def test_pool_flag_and_person_order(self):
        own, pooled = self.hosts.queues({n: [n + "1|sleep 5   # vram=30 est_min=10"] for n in "ac"})
        for q in (own, pooled):
            os.makedirs(q["state"])
        self.assertEqual(self.add(own)[0], 0)
        rc, out = self.add(pooled, "--pool")
        self.assertEqual(rc, 0, out)
        regs = {json.loads(f.read_text())["project"]: json.loads(f.read_text()) for f in (self.hosts.home / "hosts" / "t" / "queues").glob("*.json")}
        self.assertEqual((regs["a"].get("pool"), regs["c"].get("pool")), (None, "pool"))
        # 主人 amy 的 a 与池里 bob 的 c 同在 t、卡上一次只放得下一个：amy 在别的主机上正用着卡，按人比先放 bob 的池清单
        now = time.time()
        self.hosts.status("o", share={"run": [["b", 1.0, now - 3600, now + 3600]]})
        Path(self.w.p.sched).write_text(json.dumps({"owner": {"a": "k-amy", "b": "k-amy", "c": "k-bob"}}))
        os.environ["LABMON_GPUS"] = "GPU-aaa:40000:40000"
        try:
            qs = self.w.registry()
            self.assertEqual({q["project"]: q["pool"] for q in qs}, {"a": None, "c": "pool"})
            self.w.tick(qs, True)
            st = json.loads(Path(self.w.p.status).read_text())
            self.assertEqual([j["name"] for j in st["running"]], ["c1"])
            self.assertEqual(st["waiting"][0]["name"], "a1")
            self.assertEqual({q["project"]: q.get("pool") for q in st["queues"]}, {"a": None, "c": "pool"})
            self.assertEqual({ln["project"]: ln.get("pool") for ln in st["todo"]}, {"a": None, "c": "pool"})
            lanes = self.w.proj_lanes("t", st["todo"], st["plan"], {})
            self.assertEqual([x["project"] for x in lanes], ["a"])            # 池放的不进挪法建议
        finally:
            os.environ.pop("LABMON_GPUS")
            for j in self.w.running.values():
                os.killpg(j["pid"], 9)

    def test_pool_offers_external_vs_same_pool_and_cpu_only(self):
        # #498/#516：
        # - 池外主机（sched.json 无 pool）读取别机时纳入任意算力池排队清单（无论是否开跑）并透传 src_pool / end_pools；
        # - 同池主机（sched.json 带 pool="a100"）：仅对已在原机开跑（busy=True）且有未跑队尾的同池长清单产出拆分 offer（强制 lane=None，透传 src_busy=True），
        #   对未开跑（busy=False）的同池清单继续跳过交由 pool.tick 整条窃取；跨池（pool="h100"）继续跳过。
        qg, qc = self.hosts.queues({
            "pg": ["g1|sleep 5   # vram=20 est_min=120", "g2|sleep 5   # vram=20 est_min=180", "g3|sleep 5   # vram=20 est_min=180"],
            "pc": ["c1|sleep 5   # gpus=0 cpus=2 est_min=120", "c2|sleep 5   # gpus=0 cpus=2 est_min=180", "c3|sleep 5   # gpus=0 cpus=2 est_min=180"],
        })
        now = time.time()
        p1_todo = [
            {"project": "pg", "root": qg["root"], "queue": "jobs/q.txt", "jobs": ["g1", "g2", "g3"], "deps": {}, "gang": {}, "pool": "a100", "held": None},
            {"project": "pc", "root": qc["root"], "queue": "jobs/q.txt", "jobs": ["c1", "c2", "c3"], "deps": {}, "gang": {}, "pool": "a100", "held": None},
        ]
        p1_plan = {"t": now, "lanes": [
            {"kind": "queue", "project": "pg", "root": qg["root"], "queue": "jobs/q.txt", "stuck": None, "stuck_dep": None, "jobs": [
                {"name": "g1", "t0": now - 600, "t1": now + 6600, "run": True},
                {"name": "g2", "t0": now + 6600, "t1": now + 17400},
                {"name": "g3", "t0": now + 17400, "t1": now + 28200},
            ]},
            {"kind": "queue", "project": "pc", "root": qc["root"], "queue": "jobs/q.txt", "stuck": None, "stuck_dep": None, "jobs": [
                {"name": "c1", "t0": now - 600, "t1": now + 6600, "run": True},
                {"name": "c2", "t0": now + 6600, "t1": now + 17400},
                {"name": "c3", "t0": now + 17400, "t1": now + 28200},
            ]},
        ]}
        p1_run = [
            {"root": qg["root"], "queue": "jobs/q.txt", "name": "g1", "project": "pg"},
            {"root": qc["root"], "queue": "jobs/q.txt", "name": "c1", "project": "pc"},
        ]
        self.hosts.status("p1", running=p1_run, todo=p1_todo, plan=p1_plan)
        # 1) 池外主机（sched.json 无 pool）：默认 proj_lanes 仍跳过池清单，但 offers 对 GPU 与纯 CPU 池清单均产出建议并透传 src_pool / end_pools / src_busy
        Path(self.w.p.sched).write_text(json.dumps({}))
        os.environ["LABMON_GPUS"] = "GPU-ext:40000:40000"
        try:
            self.assertEqual(self.w.proj_lanes("p1", p1_todo, p1_plan, {}), [])
            self.w.peer_t = 0
            self.w.tick([], True)
            st = json.loads(Path(self.w.p.status).read_text())
            by_p = {o["project"]: o for o in st["offers"] if not o.get("local")}
            self.assertEqual(set(by_p), {"pg", "pc"})
            for pid, q in (("pg", qg), ("pc", qc)):
                o = by_p[pid]
                self.assertTrue(o["jobs"], o)
                self.assertTrue(all(j.get("src_pool") == "a100" and j.get("src_busy") for j in o["jobs"]), o["jobs"])
                lk = "p1|%s|jobs/q.txt" % q["root"]
                self.assertEqual((o.get("end_pools") or {}).get(lk), "a100")

            # 2) 同池主机（sched.json 带 pool="a100"）：对已在原机开跑（busy=True）的同池长清单产出拆分 offer，强制 lane=None 并带 src_busy=True
            Path(self.w.p.sched).write_text(json.dumps({"pool": "a100"}))
            self.w.peer_t = 0
            self.w.tick([], True)
            st_pool = json.loads(Path(self.w.p.status).read_text())
            by_p_same = {o["project"]: o for o in st_pool["offers"] if not o.get("local")}
            self.assertEqual(set(by_p_same), {"pg", "pc"})
            for pid in ("pg", "pc"):
                o = by_p_same[pid]
                self.assertIsNone(o["lane"])
                self.assertTrue(o["jobs"], o)
                self.assertTrue(all(j.get("src_pool") == "a100" and j.get("src_busy") for j in o["jobs"]), o["jobs"])

            # 2b) 即使本机已有同环境短清单，同池拆分也强制 lane=None（绝不塞进单机已有清单）
            q_loc = Path(qg["root"]) / "jobs" / "local.txt"
            q_loc.write_text("loc1|sleep 5   # vram=20 est_min=30\n")
            q_loc_env = Path(qg["root"]) / "jobs" / "local.env"
            q_loc_env.write_text("QUEUE_STATE=%s/st_loc\nQUEUE_LOGS=%s/lg_loc\n" % (qg["root"], qg["root"]))
            os.makedirs(Path(qg["root"]) / "st_loc", exist_ok=True)
            with mock.patch("sys.stdout", io.StringIO()), mock.patch("sys.stderr", io.StringIO()):
                rc = self.m.main(["add", qg["root"], "jobs/local.txt", "--host", "t", "--project", "pg", "--pool", "a100"])
            self.assertEqual(rc, 0)
            self.w.peer_t = 0
            self.w.tick(self.w.registry(), True)
            st_pool_loc = json.loads(Path(self.w.p.status).read_text())
            o_pg = next(o for o in st_pool_loc["offers"] if o["project"] == "pg" and not o.get("local"))
            self.assertIsNone(o_pg["lane"])
            self.assertTrue(o_pg["jobs"])
            for j in list(self.w.running.values()):
                os.killpg(j["pid"], 9)
            self.w.running.clear()
            for f in (self.hosts.home / "hosts" / "t" / "queues").glob("*.json"):
                f.unlink()

            # 3) 跨池主机（sched.json 带 pool="h100"）：即使原机 busy=True 也继续跳过其他池清单
            Path(self.w.p.sched).write_text(json.dumps({"pool": "h100"}))
            self.w.peer_t = 0
            self.w.tick([], True)
            st_other_pool = json.loads(Path(self.w.p.status).read_text())
            self.assertEqual([o for o in st_other_pool["offers"] if not o.get("local")], [])

            # 4) 未开跑的同池清单（busy=False，running=[]）：同池主机跳过不产 offer（留给 pool.tick 空闲窃取），池外主机仍可分流
            self.hosts.status("p1", running=[], todo=p1_todo, plan=p1_plan)
            Path(self.w.p.sched).write_text(json.dumps({"pool": "a100"}))
            self.w.peer_t = 0
            self.w.tick([], True)
            st_unstarted = json.loads(Path(self.w.p.status).read_text())
            self.assertEqual([o for o in st_unstarted["offers"] if not o.get("local")], [])
        finally:
            os.environ.pop("LABMON_GPUS", None)
            for j in list(self.w.running.values()):
                try:
                    os.killpg(j["pid"], 9)
                except OSError:
                    pass
        # 5) 无 GPU 的纯 CPU 池外主机：仍能对纯 CPU 池清单产出空闲分流 offer
        self.hosts.status("p1", running=p1_run, todo=p1_todo, plan=p1_plan)
        Path(self.w.p.sched).write_text(json.dumps({}))
        os.environ["LABMON_GPUS"] = ""
        try:
            self.w.peer_t = 0
            self.w.tick([], True)
            st_cpu = json.loads(Path(self.w.p.status).read_text())
            by_p = {o["project"]: o for o in st_cpu["offers"] if not o.get("local")}
            self.assertIn("pc", by_p)
            self.assertTrue(by_p["pc"]["idle"])
            self.assertTrue(by_p["pc"]["jobs"])
            self.assertTrue(all(j.get("src_pool") == "a100" for j in by_p["pc"]["jobs"]))
        finally:
            os.environ.pop("LABMON_GPUS", None)

    def test_loaded_pool_host_own_includes_pool_queues_no_false_free_now(self):
        # #516 缺陷 1：满载池机 offers() 与 try_move() 计算 own 时必须纳入本机池清单（include_pool=True），
        # 避免把满载池机误报为 free=now、选错目标 lane 或在 try_move 里算出虚假 own=now 压过池外真实救火建议。
        q_pool, q_ext = self.hosts.queues({
            "pa": [
                "p1|sleep 60   # vram=30 est_min=180",
                "p2|sleep 60   # vram=30 est_min=180",
                "p3|sleep 60   # vram=30 est_min=180",
                "p4|sleep 60   # vram=30 est_min=180",
            ],
            "ext": [
                "e1|sleep 60   # vram=30 est_min=60",
                "e2|sleep 60   # vram=30 est_min=60",
                "e3|sleep 60   # vram=30 est_min=60",
            ],
        })
        os.makedirs(q_pool["state"], exist_ok=True)
        self.assertEqual(self.add(q_pool, "--pool", "a100")[0], 0)
        now = time.time()
        # 池外主机 h4 有同项目 pa 的较短非池清单（约 3 小时完工），而本机 t（池机）排着 12 小时池清单
        h4_todo = [{"project": "pa", "root": q_ext["root"], "queue": "jobs/q.txt", "jobs": ["e1", "e2", "e3"], "deps": {}, "gang": {}, "held": None}]
        h4_plan = {"t": now, "lanes": [{
            "kind": "queue", "project": "pa", "root": q_ext["root"], "queue": "jobs/q.txt", "stuck": None, "stuck_dep": None,
            "jobs": [
                {"name": "e1", "t0": now - 300, "t1": now + 3300, "run": True},
                {"name": "e2", "t0": now + 3300, "t1": now + 6900},
                {"name": "e3", "t0": now + 6900, "t1": now + 10500},
            ],
        }]}
        self.hosts.status("h4", running=[{"root": q_ext["root"], "queue": "jobs/q.txt", "name": "e1", "project": "pa"}],
                          todo=h4_todo, plan=h4_plan)
        Path(self.w.p.sched).write_text(json.dumps({"pool": "a100"}))
        os.environ["LABMON_GPUS"] = "GPU-pool:40000:40000"
        try:
            self.w.peer_t = 0
            self.w.tick(self.w.registry(), True)
            st = json.loads(Path(self.w.p.status).read_text())
            o_pa = next(o for o in st["offers"] if o["project"] == "pa" and not o.get("local"))
            # free 与 try_move() 返回的 own 必须真实反映本机 ~12 小时池清单负载，绝不能误报为 now；
            # 挪入后整批完工（max(own, end)）必不早于 free，绝不产出虚假提前完工
            self.assertGreater(o_pa["free"], now + 10 * 3600)
            for j in o_pa["jobs"]:
                self.assertGreater(j["own"], now + 10 * 3600)
                self.assertGreaterEqual(max(j["own"], j["end"]), o_pa["free"])
        finally:
            os.environ.pop("LABMON_GPUS", None)
            for j in list(self.w.running.values()):
                try:
                    os.killpg(j["pid"], 9)
                except OSError:
                    pass


class RegDupTest(UnitBase):
    """同一条清单登记在两台（#88）：借来的主机还了再借回、自用主机恢复时，旧登记还在那台。两台共享 HOME（fixtures.Hosts）；
    o 的状态是假的（hosts.status），它容器里的任务 PID 在 t 这边看不到（dead_pid）。回来那台不能把 o 手上的任务当中断、删 current、重跑。"""

    def setUp(self):
        super().setUp()
        self.q, = self.hosts.queues({"s": ["j1|sleep 30   # gpus=0", "j2|sleep 30   # gpus=0"]}, "pa")
        os.makedirs(self.q["state"])
        self.fo, self.ft = self.hosts.register("o", "s", "pa"), self.hosts.register("t", "s", "pa")
        self.newer(self.ft)                       # t 的登记更晚：o 在用时 t 照样跑这条（registry 认更晚的那份，#95）

    def newer(self, f, s=10):
        st = os.stat(f)
        os.utime(f, (st.st_atime, st.st_mtime + s))

    def add(self, host, *extra):
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", out):
            rc = self.m.main(["add", self.q["root"], "jobs/q.txt", "--host", host, "--project", "pa", *extra])
        return rc, out.getvalue()

    # ---- 搬登记（#95）----
    def test_add_moves_registration(self):
        # worker add 把别的主机（含已归还的，那边删不掉）上同一条清单的登记搬过来，两边各记一条事件；o 正在跑的跑完后 t 接着跑
        self.ft.unlink()
        self.o_runs(who="o")
        rc, out = self.add("t")
        self.assertEqual(rc, 0, out)
        self.assertIn("从主机 o 搬过来，那边不再跑它；主机 o 上正在跑的 j1 跑完后这台接着跑", out)
        self.assertFalse(self.fo.exists())
        self.assertEqual(len(list((self.hosts.home / "hosts" / "t" / "queues").glob("*.json"))), 1)
        o_ev = [json.loads(l) for l in (self.hosts.home / "hosts" / "o" / "events.jsonl").read_text().splitlines()]
        self.assertEqual([e["msg"] for e in o_ev], ["登记搬到主机 t：%s/jobs/q.txt，这台不再跑它" % self.q["root"]])
        self.assertEqual([e["msg"] for e in self.events("worker")], ["登记从主机 o 搬来：%s/jobs/q.txt" % self.q["root"]])
        self.w.tick(self.w.registry(), True)       # 搬来后 o 手上的 j1 还没跑完：t 等它，不重跑
        self.assertEqual(self.w.running, {})
        self.assertEqual(self.events("interrupt"), [])

    def test_moved_lane_running_cell_stays_on_old_host(self):
        # #100：搬登记时 o 正在跑队首 j1。车道跟着登记到 t，但 j1 仍在 o 上跑：t 上的探针读到 current 里放行的是 o，
        # 项目快照里 j1 带 host=o（页面画到 o、标「在 o 上跑完」），wait --job 也照它说在 o 上跑；排队的 j2 不带
        from labmon import collect as C
        from labmon import waits as WT
        from labmon.config import load
        self.ft.unlink()
        self.o_runs(who="o")
        self.assertEqual(self.add("t")[0], 0)
        out = self.d / "out"
        mt = self.d / "monitor.toml"
        mt.write_text(f'''id = "pa"
out_dir = "{out}"
[[hosts]]
id = "t"
[[hosts]]
id = "o"
[[queues]]
id = "s"
host = "t"
root = "{self.q["root"]}"
jobs = "jobs/q.txt"
''')
        raw = P.queue_gpu_queue({"root": self.q["root"], "jobs": "jobs/q.txt", "me": "t"})
        self.assertEqual(raw["current"][0]["host"], "o")
        now = time.time()
        with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(self.d / "none.toml"), "LABMON_STATE": str(self.d / "state")}):
            snap = C.build(load(mt), {"t": ({"t": now, "queues": {"s": raw}}, None), "o": ({"t": now}, None)}, out)
        js = {j["id"]: j for j in snap["jobs"]}
        self.assertEqual((js["j1"]["status"], js["j1"].get("host")), ("running", "o"))
        self.assertNotIn("host", js["j2"])
        self.assertEqual(next(ln for ln in snap["lanes"] if ln["id"] == "s")["host"], "t")
        st = WT.job_state(snap, "j1", [])
        self.assertEqual(st["st"], "running")
        self.assertTrue(st["text"].startswith("在 o 上跑"), st["text"])

    def test_add_expect_from_requires_source(self):
        # 算力池搬清单（#25）带 --expect-from 原来那台：在登记锁里核对那台还登记着它；会话已撤回、已搬走的不再重新登记（Codex 审查 #75）
        self.ft.unlink()
        self.fo.unlink()
        rc, out = self.add("t", "--expect-from", "o")
        self.assertEqual(rc, 2, out)
        self.assertIn("已不在 o 上", out)
        self.assertEqual(list((self.hosts.home / "hosts" / "t" / "queues").glob("*.json")), [])
        self.fo = self.hosts.register("o", "s", "pa")
        rc, out = self.add("t", "--expect-from", "o")
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.fo.exists())

    def test_guarded_add_and_rm_reject_stale_project(self):
        # 看板采到的主人已过期时，worker 在登记锁内按当前文件核对。
        reg = json.loads(self.fo.read_text())
        self.fo.write_text(json.dumps({**reg, "project": "pb"}))
        self.ft.unlink()
        rc, out = self.add("t", "--expect-project", "pa")
        self.assertEqual(rc, 2, out)
        self.assertIn("登记归属已变", out)
        self.assertFalse(self.ft.exists())
        alias = self.hosts.home / "alias"
        alias.symlink_to(self.q["root"], target_is_directory=True)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            rc = self.m.main(["add", str(alias), "jobs/q.txt", "--host", "t", "--project", "pa", "--expect-project", "pa"])
        self.assertEqual(rc, 2, err.getvalue())
        self.assertIn("登记归属已变", err.getvalue())
        with contextlib.redirect_stderr(io.StringIO()) as err:
            rc = self.m.main(["rm", self.q["root"], "jobs/q.txt", "--host", "o", "--expect-project", "pa"])
        self.assertEqual(rc, 2, err.getvalue())
        self.assertTrue(self.fo.exists())
        with contextlib.redirect_stdout(io.StringIO()):
            rc = self.m.main(["rm", self.q["root"], "jobs/q.txt", "--host", "o", "--expect-project", "pb"])
        self.assertEqual(rc, 0)
        self.assertFalse(self.fo.exists())

    def test_concurrent_add_keeps_later(self):
        # 两个会话同时登记到两台：o 的那份比这次晚，这次让给它（删掉刚写的、退出码 2），不会互相删光
        self.ft.unlink()
        self.newer(self.fo, 100)
        rc, out = self.add("t")
        self.assertEqual(rc, 2)
        self.assertIn("主机 o 上刚登记了这条清单（比这次晚），以那边为准，没有登记到 t", out)
        self.assertTrue(self.fo.exists())
        self.assertEqual(list((self.hosts.home / "hosts" / "t" / "queues").glob("*.json")), [])

    def test_concurrent_add_interleaved_keeps_one(self):
        # Codex 审查 #120：t 上的 add 已判定 o 的登记较旧、还没删时，o 上的 add 插进来（写了更晚的 o、删了 t 的）；
        # 没有锁时 t 接着按过期的比较删掉 o 的新登记，两台都没了。现在整段在共享盘的一把锁里：o 的 add 等 t 做完再比，最后只留 o 的
        import threading
        self.ft.unlink()
        real, th = self.m.read_current, []

        def hook(st):
            if not th:                               # t 的 add 比完、删之前：o 上的 add 插进来（另一个会话，用线程模拟）
                os.utime(next((self.hosts.home / "hosts" / "t" / "queues").glob("*.json")), (time.time() - 5, time.time() - 5))
                th.append(threading.Thread(target=self.m.main, args=(["add", self.q["root"], "jobs/q.txt", "--host", "o", "--project", "pa"],)))
                th[0].start()
                th[0].join(1)
            return real(st)
        with mock.patch.object(self.m, "read_current", hook):
            rc, out = self.add("t")
        th[0].join(10)
        self.assertEqual(rc, 0, out)
        left = {h: [f.name for f in (self.hosts.home / "hosts" / h / "queues").glob("*.json")] for h in ("o", "t")}
        self.assertEqual(sum(len(v) for v in left.values()), 1, left)
        self.assertEqual(left["t"], [], left)

    def test_move_during_launch_not_run_twice(self):
        # Codex 审查 #120：t 正在开跑 j1（核过登记、还没写 current）时，另一个会话把登记搬到 o、o 的 worker 接着 tick：
        # 没有锁时 o 看不到 current 就也放了 j1，两台同跑、t 再覆盖 current。现在 t 核归属到写 current 在登记归属的锁里，
        # 搬登记等 t 写完 current 才做，o 据此等 t 跑完
        import threading
        o, th = self.hosts.worker("o"), []
        self.fo.unlink()
        self.newer(self.ft, -60)                     # t 的登记早于这次搬：搬得动
        real, rc = self.w.qlog, []

        def other():
            rc.append(self.add("o")[0])
            o.tick(o.registry(), True)

        def hook(q, msg):
            if not th:                               # t 第一次放这条清单（“队列启动”）：核过归属、还没起进程
                th.append(threading.Thread(target=other))
                th[0].start()
                th[0].join(1)
            return real(q, msg)
        try:
            with mock.patch.object(self.w, "qlog", hook):
                self.w.tick(self.w.registry(), True)
            th[0].join(10)
            runs = {"t": [j["name"] for j in self.w.running.values()], "o": [j["name"] for j in o.running.values()]}
            self.assertEqual(rc, [0])
            self.assertEqual(runs, {"t": ["j1"], "o": []})
            self.assertEqual(self.m.read_current(self.q["state"])[0][3], "t")
        finally:
            for j in o.running.values():
                os.killpg(j["pid"], 9)

    def test_probe_trusts_current_from_other_host(self):
        # 清单刚搬到 t、o 还在跑 j1（current 写着 o）：t 上的探针不按 t 的 PID 判（那是 o 容器里的），按在跑算，进度照样读；
        # 放行的就是这台、PID 不在，照旧算没在跑；已归还的代读（readonly）不查
        pid = dead_pid()
        start = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.hosts.now() - 60))
        Path(self.q["state"], "current").write_text(f"j1 {pid} {start} o")
        q = {"root": self.q["root"], "jobs": "jobs/q.txt"}
        self.assertTrue(P.queue_gpu_queue(dict(q, me="t"))["current"][0]["alive"])
        self.assertFalse(P.queue_gpu_queue(dict(q, me="o"))["current"][0]["alive"])
        self.assertFalse(P.queue_gpu_queue(dict(q, me="t", readonly=True))["current"][0]["alive"])

    def test_worker_view_par_bad_dep(self):
        # 并行清单（#147）：窗口里第一行照常等资源、第二行的依赖等不来：车道报那一行（dep: 告警），按行记进 bad；cpu 取最久的
        root = self.q["root"]
        st = {"t": time.time(), "queues": [{"root": root, "jobs": "jobs/q.txt", "par": 2}],
              "waiting": [{"root": root, "queue": "jobs/q.txt", "name": "a", "why": "没有可用显存", "dep": None, "cpu_wait": 700},
                          {"root": root, "queue": "jobs/q.txt", "name": "b", "why": "等的 x 跑失败了", "dep": "failed"}]}
        f = Path(self.hosts.d, "st.json")
        f.write_text(json.dumps(st))
        v = P.worker_view(str(f), 180)[os.path.normpath(os.path.join(root, "jobs/q.txt"))]
        self.assertEqual((v["head"], v["dep"], v["wait"], v["bad"], v["cpu"]), ("b", "failed", "等的 x 跑失败了", {"b": "等的 x 跑失败了"}, 700))

    def test_probe_reads_each_current_line(self):
        # 并行清单（#147）：current 一行一个在跑的，探针逐行读出、各自判 PID 与进度
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            start = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.hosts.now() - 60))
            Path(self.q["state"], "current").write_text(f"j1 {p.pid} {start} t\nj2 {dead_pid()} {start} t\n\n")
            os.makedirs(Path(self.q["root"], "logs"), exist_ok=True)
            cur = P.queue_gpu_queue({"root": self.q["root"], "jobs": "jobs/q.txt", "logs": "logs", "me": "t"})["current"]
            self.assertEqual([(c["name"], c["alive"]) for c in cur], [("j1", True), ("j2", False)])
        finally:
            p.kill()
            p.wait()

    def test_add_refuses_state_dir_used_on_other_host(self):
        # 别的主机上另一条清单用着同一个状态目录：同样不让登记（共享盘上 current、完成标记会互相覆盖）
        Path(self.q["root"], "jobs", "b.txt").write_text("x|true\n")
        self.hosts.register("o", "s", "pa").write_text(json.dumps({"root": self.q["root"], "jobs": "jobs/b.txt", "project": "pa"}))
        self.ft.unlink()
        rc, out = self.add("t")
        self.assertEqual(rc, 2)
        self.assertIn("已被主机 o 上登记的 %s/jobs/b.txt 用着" % self.q["root"], out)

    def test_older_registration_yields_while_newer_host_in_use(self):
        # o 的登记更晚、o 在用：t 不碰这条清单（不交给 tick，记一次事件）；o worker stop 后 t 接着跑，再记一次
        self.newer(self.fo, 100)
        self.hosts.status("o")
        self.assertEqual(self.w.registry(), [])
        self.assertEqual(self.w.registry(), [])
        ev = [e["msg"] for e in self.events("worker")]
        self.assertEqual(len(ev), 1)
        self.assertIn("也登记在主机 o、那边登记得更晚", ev[0])
        self.hosts.status("o", stopped=True)
        self.w.peer_t = 0
        self.assertEqual([q["root"] for q in self.w.registry()], [self.q["root"]])
        self.assertIn("不再被主机 o 的登记挡着", self.events("worker")[-1]["msg"])

    def test_broken_peer_registration_does_not_win(self):
        # o 上更晚的那份登记坏了（缺 project，o 自己也跳过它）：不算数，t 照常跑，不会两台都不跑
        self.fo.write_text(json.dumps({"root": self.q["root"], "jobs": "jobs/q.txt"}))
        self.newer(self.fo, 100)
        self.hosts.status("o")
        self.assertEqual([q["root"] for q in self.w.registry()], [self.q["root"]])

    def test_moved_away_mid_tick_not_launched(self):
        # t 这一轮已读了登记，放行前 worker add 把登记搬到 o：t 这次不放（start 再核一次登记），不会与 o 各跑一份
        qs = self.w.registry()
        self.ft.unlink()
        self.w.tick(qs, True)
        self.assertEqual(self.w.running, {})
        self.assertFalse(Path(self.q["state"], "current").exists())

    def test_restarted_worker_keeps_job_of_moved_list(self):
        # 清单已搬到 o，t 手上的 j1 还在跑时 t 的 worker 重启（升级）：新 worker 照样接管 j1、盯到跑完，o 据此（current 写着 t）等它，不重跑
        self.ft.unlink()
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "labmon-job:j1"], start_new_session=True)
        try:
            start = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.hosts.now() - 60))
            Path(self.q["state"], "current").write_text(f"j1 {p.pid} {start} t")
            self.hosts.status("t", running=[running_job("j1", "pa", root=self.q["root"], queue="jobs/q.txt", pid=p.pid, stop="boundary")])
            w2 = self.hosts.worker("t")
            w2.tick(w2.registry(), True)
            self.assertEqual([j["name"] for j in w2.running.values()], ["j1"])
            self.assertEqual(self.m.run_elsewhere("o", self.q, self.m.read_current(self.q["state"])[0], set()), "t")
            Path(self.q["state"], "j1.rc").write_text("0\n")
            p.kill()
            p.wait()
            w2.tick(w2.registry(), False)           # 跑完由 t 自己收尾：.done、删 current，o 接着放
            self.assertTrue(Path(self.q["state"], "j1.done").exists())
            self.assertFalse(Path(self.q["state"], "current").exists())
            self.assertEqual(w2.running, {})
        finally:
            p.kill()
            p.wait()

    def test_replace_takes_job_of_last_old_tick(self):
        # Codex 审查 #120：run --replace 时新 worker 构造在先，旧 worker 退出前最后一轮又放了 j1、写了状态，随后登记搬到 o。
        # 新 worker 要按旧 worker 最终的状态接管 j1（只在构造时读的话漏掉它，跑完无人收尾，o 一直被 current 挡着）
        class Stop(Exception):
            pass
        w2 = self.hosts.worker("t")                # 构造时旧 worker 还没放 j1
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "labmon-job:j1"], start_new_session=True)
        sig = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
        real = w2.tick

        def once(*a):
            real(*a)
            raise Stop
        try:
            start = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.hosts.now() - 60))
            Path(self.q["state"], "current").write_text(f"j1 {p.pid} {start} t")
            self.hosts.status("t", running=[running_job("j1", "pa", root=self.q["root"], queue="jobs/q.txt", pid=p.pid, stop="boundary")])
            self.ft.unlink()                       # 登记搬到 o
            with mock.patch.object(w2, "tick", once), self.assertRaises(Stop):
                w2.run(replace=True)
            self.assertEqual([j["name"] for j in w2.running.values()], ["j1"])
        finally:
            for s, h in sig.items():
                signal.signal(s, h)
            p.kill()
            p.wait()

    def test_legacy_name_moved_back_tracked_once(self):
        # Codex 审查 #120：t 上不带目录哈希的旧名登记（11-06 前，如 s.json）在跑 j1 时搬到 o、又搬回 t（搬回来的用 qslug 命名）：
        # t 沿用手上那一项、改记到新名下，不按新名再接管一次（同一个任务盯两份，收尾时 .done 与 .failed 都有）
        self.fo.unlink()
        self.assertEqual(self.ft.name, "s.json")
        self.w.tick(self.w.registry(), True)
        self.assertEqual([(k, j["name"]) for k, j in self.w.running.items()], [("s", "j1")])
        self.newer(self.ft, -60)
        self.assertEqual(self.add("o")[0], 0)        # 搬到 o：t 手上的 j1 照样跑
        self.w.tick(self.w.registry(), False)
        fo, = Path(self.hosts.home, "hosts", "o", "queues").glob("*.json")
        self.newer(fo, -30)
        self.assertEqual(self.add("t")[0], 0)        # 又搬回 t
        self.w.tick(self.w.registry(), False)
        key = self.m.qslug(self.q["root"], "jobs/q.txt")
        self.assertEqual([(k, j["name"]) for k, j in self.w.running.items()], [(key, "j1")])
        pid = self.w.running[key]["pid"]
        Path(self.q["state"], "j1.rc").write_text("0\n")
        os.killpg(pid, 9)
        time.sleep(0.2)
        self.w.tick(self.w.registry(), False)
        self.assertTrue(Path(self.q["state"], "j1.done").exists())
        self.assertFalse(Path(self.q["state"], "j1.failed").exists())

    def o_runs(self, name="j1", listed=True, who=None, **kw):
        """o 上的 worker 放行了 name：current 写的是 o 容器里的 PID（t 看不到）；who 给了就照现在的 worker 写上放行的主机，否则照旧版只写四项。
        listed：o 的状态里列着它。"""
        pid = dead_pid()
        start = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.hosts.now() - 300))
        Path(self.q["state"], "current").write_text(f"{name} {pid} {start}" + (f" {who}" if who else ""))
        self.hosts.status("o", running=[running_job(name, "pa", root=self.q["root"], queue="jobs/q.txt", pid=pid)] if listed else [], **kw)

    def why(self):
        return [w["why"] for w in json.loads(Path(self.w.p.status).read_text())["waiting"]]

    def test_pool_head_running_elsewhere(self):
        # #80：清单从 o 交给池（worker add pool）时 o 正在跑 j1（那格由 o 跑完）。池里这条的队首不算 j1、记 elsewhere [o, j1]，看板等它跑完再放；
        # 别处 after=j1 的原因照 j1 实际在哪写（在 o 上跑），不写“在算力池里等着放到某台”。o 跑完后 elsewhere 没了、队首是 j2。
        # 登记在 t 上（看板放过来）的这条清单在 t 的等待项也带 elsewhere，看板据此把它收回池里
        self.ft.unlink()
        extra = {"project": "pa", "root": None, "queue": None, "jobs": ["j1"], "deps": {}, "gang": {}, "held": None}   # o 的登记搬走后在跑的那格（list_state 的 extra）
        self.o_runs(who="o", todo=[extra])
        rc, out = self.add("pool")
        self.assertEqual(rc, 0, out)
        qb, = self.hosts.queues({"b": ["B|true   # gpus=0 after=j1"]}, "pa")
        self.w.tick([qb], True)
        st = json.loads(Path(self.w.p.status).read_text())
        k = "pool|%s|jobs/q.txt" % os.path.normpath(self.q["root"])
        h = st["pool_heads"][k]
        self.assertEqual((h["head"], h["n"], h.get("elsewhere"), h["dep"]), ("j2", 1, ["o", "j1"], None))
        (x,) = [x for x in st["waiting"] if x["name"] == "B"]
        self.assertIn("等 j1 跑完", x["why"])
        self.assertNotIn("在算力池里等着放到某台", x["why"])
        self.assertEqual(self.add("t")[0], 0)            # 看板（旧代码）照样放到了 t：t 一行也开不了，等待项带 elsewhere
        self.w.peer_t = 0
        self.w.tick(self.w.registry() + [qb], False)
        (x,) = [x for x in json.loads(Path(self.w.p.status).read_text())["waiting"] if x["queue"] == "jobs/q.txt" and x["root"] == self.q["root"]]
        self.assertEqual(x["elsewhere"], ["o", "j1"])
        self.assertEqual(self.w.running, {})
        for f in (self.hosts.home / "hosts" / "t" / "queues").glob("*.json"):
            self.newer(f, -10)                        # 同一秒里搬两次：t 那份比这次旧，worker add 才搬得回池里（按修改时间认先后）
        rc, out = self.add("pool")
        self.assertEqual(rc, 0, out)
        Path(self.q["state"], "j1.done").write_text("")
        Path(self.q["state"], "current").unlink()
        self.hosts.status("o", running=[], todo=[])
        self.w.tick([qb], False)
        h = json.loads(Path(self.w.p.status).read_text())["pool_heads"][k]
        self.assertEqual((h["head"], h["n"], h["elsewhere"]), ("j2", 1, None))

    def test_comeback_does_not_rerun_job_running_elsewhere(self):
        # 旧格式的 current（没写主机）、o 的状态里列着 j1：t 第一轮不当 j1 中断、不删 current、不重跑；o 跑完（j1.done、current 收掉）后 t 接着放 j2
        self.o_runs()
        self.w.tick(self.w.registry(), True)
        self.assertTrue(Path(self.q["state"], "current").exists())
        self.assertEqual(self.w.running, {})
        self.assertEqual(self.events("interrupt"), [])
        self.assertIn("主机 o 放行的 j1 还没收尾", self.why()[0])
        Path(self.q["state"], "j1.done").write_text("")
        Path(self.q["state"], "current").unlink()
        self.hosts.status("o")
        self.w.tick(self.w.registry(), False)
        self.assertEqual([j["name"] for j in self.w.running.values()], ["j2"])

    def test_current_from_other_host_left_alone_until_returned(self):
        # current 写明是 o 放的：o worker stop 过、状态里也没列着、j1 已留下 .rc，t 照样不动（不接管、不收尾、不放行），事件只记一次；
        # 看板把 o 标成已归还（容器没了）以后，t 下一轮才接管，按 .rc 记完成，接着放 j2
        self.o_runs(who="o", listed=False, stopped=True)
        Path(self.q["state"], "j1.rc").write_text("0\n")
        self.w.tick(self.w.registry(), True)
        self.w.tick(self.w.registry(), False)
        self.assertEqual(self.w.running, {})
        self.assertTrue(Path(self.q["state"], "j1.rc").exists())
        self.assertFalse(Path(self.q["state"], "j1.done").exists())
        self.assertEqual([e["name"] for e in self.events("worker") if "放行的" in e["msg"]], ["j1"])
        self.assertIn("删掉状态目录里的 current", self.why()[0])
        Path(self.w.p.returned).write_text(json.dumps({"hosts": ["o"]}))
        self.w.peer_t = 0
        self.w.tick(self.w.registry(), False)
        self.assertTrue(Path(self.q["state"], "j1.done").exists())
        self.assertEqual([j["name"] for j in self.w.running.values()], ["j2"])
        self.assertEqual(self.m.read_current(self.q["state"])[0][3], "t")      # 现在的 current 写明放行的主机

    def test_leftover_current_from_returned_host_is_interrupt(self):
        # 看板说 o 已归还：它状态里列着的不算在跑，current 是容器没了留下的，照旧记中断、重跑
        self.o_runs(who="o")
        Path(self.w.p.returned).write_text(json.dumps({"hosts": ["o"]}))
        self.w.peer_t = 0
        self.w.tick(self.w.registry(), True)
        self.assertEqual([j["name"] for j in self.w.running.values()], ["j1"])
        self.assertEqual([e["name"] for e in self.events("interrupt")], ["j1"])

    def test_returned_host_pid_not_taken_as_local_process(self):
        # 已归还的 o 放的 j1 留下 .rc=0：这台恰好有同 PID、同名的进程也不当成它接管（别的容器的 PID 在这里没有意义），按 .rc 记完成
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "labmon-job:j1"], start_new_session=True)
        try:
            start = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.hosts.now() - 300))
            Path(self.q["state"], "current").write_text(f"j1 {p.pid} {start} o")
            Path(self.q["state"], "j1.rc").write_text("0\n")
            Path(self.w.p.returned).write_text(json.dumps({"hosts": ["o"]}))
            self.w.peer_t = 0
            self.w.tick(self.w.registry(), True)
            self.assertTrue(Path(self.q["state"], "j1.done").exists())
            self.assertEqual([j["name"] for j in self.w.running.values()], ["j2"])
        finally:
            p.kill()
            p.wait()

    def test_own_leftover_current_still_interrupt(self):
        # current 是这台自己放的（容器重启后 PID 没了）：照旧记中断、重跑
        start = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.hosts.now() - 300))
        Path(self.q["state"], "current").write_text(f"j1 {dead_pid()} {start} t")
        self.w.tick(self.w.registry(), True)
        self.assertEqual([e["name"] for e in self.events("interrupt")], ["j1"])
        self.assertEqual([j["name"] for j in self.w.running.values()], ["j1"])

    def test_start_refuses_when_other_host_just_launched(self):
        # 收请求之后、放行之前 o 已放了这条清单（两台都登记着）：t 这次不放，不会两台各跑一份
        start = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.hosts.now()))
        r = self.w.prep(self.m.queue_req(self.q, self.m.next_jobs(self.q)[0]), time.time(), {})
        Path(self.q["state"], "current").write_text(f"j1 {dead_pid()} {start} o")
        self.assertTrue(self.w.start(self.q, r, []))
        self.assertEqual(self.w.running, {})
        self.assertEqual(self.m.read_current(self.q["state"])[0][3], "o")


class ParallelListTest(UnitBase):
    """清单声明并行数（#147）：`# labmon: par=N` 的清单在一台上最多同时跑 N 行，worker 每轮按清单顺序补到上限（窗口）；current 一行一个在跑的。"""

    def lines(self, n, par=3, extra=None):
        rows = ["# labmon: par=%d" % par] + ["j%d|sleep 30   # gpus=0" % i for i in range(1, n + 1)]
        return rows + list(extra or ())

    def setup_list(self, rows):
        self.q, = self.hosts.queues({"s": rows}, "pa")
        self.hosts.register("t", "s", "pa")

    def test_par_parsed_and_default(self):
        self.assertEqual(self.m.list_par("# labmon: par=8\na|x"), 8)
        self.assertEqual(self.m.list_par("#labmon: stop=x par=2\n"), 2)
        self.assertEqual(self.m.list_par("a|x  # labmon: par=8\n"), 1)       # 只认整行注释
        self.assertEqual(self.m.list_par("a|x\n# par=8\n"), 1)               # 要写 labmon:
        self.assertEqual(self.m.list_par("# labmon: par=999"), self.m.PAR_MAX)
        self.assertEqual(self.m.list_par("# labmon: par=0"), 1)

    def test_runs_up_to_par_and_refills(self):
        # par=3 的 5 行：同时放 3 行，current 三行；跑完一行补一行，第 5 行等到窗口有空
        self.setup_list(self.lines(5))
        self.w.tick(self.w.registry(), True)
        self.assertEqual(sorted(j["name"] for j in self.w.running.values()), ["j1", "j2", "j3"])
        self.assertEqual([c[0] for c in self.m.read_current(self.q["state"])], ["j1", "j2", "j3"])
        self.assertEqual(len({j["key"] for j in self.w.running.values()}), 3)          # 逐行一个 key
        st = json.loads(Path(self.w.p.status).read_text())
        self.assertEqual(st["queues"][0]["par"], 3)
        self.assertEqual(len(st["running"]), 3)
        j2 = next(j for j in self.w.running.values() if j["name"] == "j2")
        os.killpg(j2["pid"], signal.SIGKILL)
        os.waitpid(j2["pid"], 0)
        Path(self.q["state"], "j2.rc").write_text("0\n")
        self.w.tick(self.w.registry(), False)
        self.assertTrue(Path(self.q["state"], "j2.done").exists())
        self.assertEqual(sorted(j["name"] for j in self.w.running.values()), ["j1", "j3", "j4"])
        self.assertEqual(sorted(c[0] for c in self.m.read_current(self.q["state"])), ["j1", "j3", "j4"])

    def test_serial_unchanged(self):
        # 没声明的清单照旧一次一行，key 就是队列 key
        self.setup_list(["j1|sleep 30   # gpus=0", "j2|sleep 30   # gpus=0"])
        self.w.tick(self.w.registry(), True)
        self.assertEqual(list(self.w.running), [self.q["key"]])
        self.w.tick(self.w.registry(), False)
        self.assertEqual([j["name"] for j in self.w.running.values()], ["j1"])

    def test_dep_row_holds_its_slot(self):
        # 窗口里等依赖的行照样占一格（par=1 时同以前：队首等依赖挡住整条清单）
        self.setup_list(["# labmon: par=2", "a|sleep 30   # gpus=0 after=zz", "b|sleep 30   # gpus=0", "c|sleep 30   # gpus=0"])
        self.w.tick(self.w.registry(), True)
        self.assertEqual([j["name"] for j in self.w.running.values()], ["b"])
        st = json.loads(Path(self.w.p.status).read_text())
        self.assertEqual([w["name"] for w in st["waiting"]], ["a"])

    def test_paused_list_adds_nothing(self):
        self.setup_list(self.lines(4, par=2))
        self.w.tick(self.w.registry(), True)
        Path(self.q["state"], "paused").write_text("x")
        j1 = next(j for j in self.w.running.values() if j["name"] == "j1")
        os.killpg(j1["pid"], signal.SIGKILL)
        os.waitpid(j1["pid"], 0)
        Path(self.q["state"], "j1.rc").write_text("0\n")
        self.w.tick(self.w.registry(), False)
        self.assertEqual([j["name"] for j in self.w.running.values()], ["j2"])

    def test_adopt_each_line_and_interrupt(self):
        # 重启接管：current 两行，一行的进程还在（接管），一行的进程没了又没有 .rc（记中断、删掉那一行、重排）
        self.setup_list(self.lines(3, par=2))
        os.makedirs(self.q["state"], exist_ok=True)
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "labmon-job:j1"], start_new_session=True)
        try:
            now = time.strftime("%Y-%m-%d %H:%M:%S")
            Path(self.q["state"], "current").write_text("j1 %d %s t\nj2 %d %s t\n" % (p.pid, now, dead_pid(), now))
            self.w.tick(self.w.registry(), True)
            names = sorted(j["name"] for j in self.w.running.values())
            self.assertIn("j1", names)
            self.assertEqual([e["name"] for e in self.events("interrupt")], ["j2"])
            self.assertEqual(next(j for j in self.w.running.values() if j["name"] == "j1")["pid"], p.pid)
            self.assertEqual(len(names), 2)                                                     # 窗口补上一行（j2 重排）
            cur = self.m.read_current(self.q["state"])
            self.assertEqual(sorted(c[0] for c in cur), names)
        finally:
            p.kill()
            p.wait()

    def test_other_host_line_blocks_whole_list(self):
        # 一条清单只归一台（#95 不放宽）：current 里有别的主机放的行（那台没归还），整条清单这台不放
        self.setup_list(self.lines(3, par=3))
        os.makedirs(self.q["state"], exist_ok=True)
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        Path(self.q["state"], "current").write_text("j1 %d %s o\n" % (dead_pid(), now))
        self.hosts.status("o")
        self.w.tick(self.w.registry(), True)
        self.assertEqual(self.w.running, {})
        st = json.loads(Path(self.w.p.status).read_text())
        self.assertEqual(st["waiting"][0]["elsewhere"], ["o", "j1"])

    def end(self, w, name, rc=0):
        j = next(j for j in w.running.values() if j["name"] == name)
        os.killpg(j["pid"], signal.SIGKILL)
        os.waitpid(j["pid"], 0)
        Path(self.q["state"], name + ".rc").write_text("%d\n" % rc)

    def test_moved_to_other_host_waits_for_all_lines(self):
        # 多主机（#95 + #147）：t 上并行跑着两行时清单搬到 o。t 把手上两行都跑完（adopt_left 之前就在 running 里，照常收尾），
        # o 等 current 清空：一行跑完、还剩一行时照样不放；两行都完了 o 才按自己的窗口放
        self.setup_list(self.lines(5, par=2))
        self.w.tick(self.w.registry(), True)
        self.assertEqual(sorted(j["name"] for j in self.w.running.values()), ["j1", "j2"])
        o = self.hosts.worker("o")
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", out):
            self.assertEqual(self.m.main(["add", self.q["root"], "jobs/q.txt", "--host", "o", "--project", "pa"]), 0, out.getvalue())
        self.w.tick(self.w.registry(), False)
        self.assertEqual(sorted(j["name"] for j in self.w.running.values()), ["j1", "j2"])    # 搬走后 t 不再加行，手上的接着跑
        o.tick(o.registry(), True)
        self.assertEqual(o.running, {})
        self.end(self.w, "j1")
        self.w.tick(self.w.registry(), False)
        self.assertEqual([j["name"] for j in self.w.running.values()], ["j2"])
        self.assertEqual([c[0] for c in self.m.read_current(self.q["state"])], ["j2"])
        o.tick(o.registry(), False)
        self.assertEqual(o.running, {})                                                       # 还有 t 放的一行：整条清单这台不放
        self.end(self.w, "j2")
        self.w.tick(self.w.registry(), False)
        self.assertEqual(self.w.running, {})
        o.tick(o.registry(), False)
        self.assertEqual(sorted(j["name"] for j in o.running.values()), ["j3", "j4"])
        self.assertEqual({c[3] for c in self.m.read_current(self.q["state"])}, {"o"})
        for j in list(o.running.values()):
            os.killpg(j["pid"], signal.SIGKILL)
            os.waitpid(j["pid"], 0)

    def test_pause_now_stops_each_row(self):
        # pause --now：并行清单在跑的几行各停各的、各自重排，current 清空，之后不再加行
        self.setup_list(self.lines(3, par=3))
        f = self.hosts.home / "hosts" / "t" / "queues" / "s.json"
        f.write_text(json.dumps(dict(json.loads(f.read_text()), stop="term")))
        self.w.tick(self.w.registry(), True)
        self.assertEqual(len(self.w.running), 3)
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", out):
            self.assertEqual(self.m.main(["override", "add", "pause", "pa", "--now", "--host", "t"]), 0, out.getvalue())
        for _ in range(3):
            self.w.tick(self.w.registry(), False)
            if not self.w.running:
                break
            time.sleep(0.3)
        self.assertEqual(self.w.running, {})
        self.assertEqual(self.m.read_current(self.q["state"]), [])
        self.assertEqual(sorted(x for x in os.listdir(self.q["state"]) if x.endswith((".done", ".failed"))), [])

    def test_adopt_after_par_lowered_keeps_each_row(self):
        # Codex 审 #159：两行在跑时把 par 调回 1（删掉声明）再重启：两行各自接管，不因都拿到队列 key 而互相盖掉
        self.setup_list(self.lines(3, par=2))
        self.w.tick(self.w.registry(), True)
        procs = [j["pid"] for j in self.w.running.values()]
        Path(self.q["root"], "jobs", "q.txt").write_text("\n".join(self.lines(3, par=2)[1:]) + "\n")
        w2 = self.hosts.worker("t")
        try:
            w2.tick(w2.registry(), True)
            self.assertEqual(sorted(j["name"] for j in w2.running.values()), ["j1", "j2"])
            self.assertEqual(sorted(j["pid"] for j in w2.running.values()), sorted(procs))
            self.assertIn(self.q["key"], w2.running)                    # 一行照 run_key（串行就是队列 key），另一行逐行
            w2.tick(w2.registry(), False)
            self.assertEqual(sorted(j["name"] for j in w2.running.values()), ["j1", "j2"])   # 没有新行加进来，两行都还盯着
        finally:
            for pid in procs:
                os.killpg(pid, signal.SIGKILL)
                os.waitpid(pid, 0)

    def test_forecast_deadline_row_keeps_lane(self):
        # Codex 审 #159：并行清单窗口里只有一行截止前跑不完：整条不排除，别的行照常推演、车道带着目录与清单
        self.setup_list(["# labmon: par=2", "long|x   # gpus=0 est_min=120", "short|x   # gpus=0 est_min=1", "short2|x   # gpus=0 est_min=1"])
        qs = self.w.registry()
        _, reqs = self.w.requests(qs, False)
        self.w.queue_durs(qs)
        real, now = self.w.override_hit, time.time()
        with mock.patch.object(self.w, "override_hit", lambda r, *a, **k: ("deadline", "续租截止前跑不完") if r.get("name") == "long" else real(r, *a, **k)):
            for r in reqs:
                self.w.prep(r, now, {})
            self.assertEqual({r["name"]: bool(r["held"]) for r in reqs}, {"long": True, "short": False})
            self.w.forecast(qs, reqs, {}, now, self.m.POLICY)
        lanes = [ln for ln in self.w.plan["lanes"] if ln.get("root") == self.q["root"]]
        self.assertEqual(len(lanes), 1, self.w.plan["lanes"])
        self.assertIn("short", [j["name"] for j in lanes[0]["jobs"]])

    def test_forecast_uses_gate_cards(self):
        # Codex 审 #159：已有行在跑、卡 0 吃满卡 1 空着：推演里再加的行只放卡 1（同真放行的 par_gate），不按整台排到卡 0 上
        self.cards(40000.0, 20000.0)
        self.setup_list(["# labmon: par=3", "g1|x   # vram=1 est_min=30", "g2|x   # vram=1 est_min=30"])
        qs = self.w.registry()
        self.m.list_jobs(qs[0])
        now = time.time()
        self.w.running["s|g1"] = {"key": qs[0]["key"] + "|g1", "kind": "queue", "name": "g1", "project": "pa", "t0": now - 60, "deps": [], "deps_any": [],
                                  "gpus": ["GPU-a"], "use": {}, "est": None, "excl": None, "tag": None, "q": qs[0], "pid": 1}
        self.w.uwin = {"GPU-a": [(now - i, 95) for i in range(5)], "GPU-b": [(now - i, 10) for i in range(5)]}
        _, reqs = self.w.requests(qs, False)
        self.w.queue_durs(qs)
        reqs = [r for r in reqs if r["name"] == "g2"]
        for r in reqs:
            self.w.prep(r, now, {})
        self.w.forecast(qs, reqs, {}, now, self.m.POLICY)
        plan = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}
        self.assertEqual(plan["g2"]["gpus"], [1])

    def test_forecast_gate_spares_cpu_rows(self):
        # Codex 审 #159 第二轮：卡都吃满、门槛不给要卡的行加：窗口里不用卡的行照真放行（par_gate 只看限流）此刻就排，不跟着缩窗口
        self.cards(40000.0)
        self.setup_list(["# labmon: par=3", "g1|x   # vram=1 est_min=600", "g2|x   # vram=1 est_min=30", "c1|x   # gpus=0 est_min=30"])
        qs = self.w.registry()
        self.m.list_jobs(qs[0])
        now = time.time()
        self.w.running["s|g1"] = {"key": qs[0]["key"] + "|g1", "kind": "queue", "name": "g1", "project": "pa", "t0": now - 60, "deps": [], "deps_any": [],
                                  "gpus": ["GPU-a"], "use": {}, "est": None, "excl": None, "tag": None, "q": qs[0], "pid": 1}
        self.w.uwin = {"GPU-a": [(now - i, 95) for i in range(5)]}
        _, reqs = self.w.requests(qs, False)
        self.w.queue_durs(qs)
        reqs = [r for r in reqs if r["name"] != "g1"]
        for r in reqs:
            self.w.prep(r, now, {})
        self.assertEqual(self.w.par_gate([r for r in reqs if r["name"] == "c1"][0], now), (None, None))
        self.w.forecast(qs, reqs, {}, now, self.m.POLICY)
        plan = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}
        self.assertIn("c1", plan, self.w.plan["lanes"])
        self.assertLess(plan["c1"]["t0"] - now, 120)
        self.assertTrue("g2" not in plan or plan["g2"]["t0"] - now > 120, plan)   # 要卡的行等在跑的那行腾出（门槛此刻不给加）

    def test_forecast_gate_counts_rows_placed_same_round(self):
        # Codex 审 #159 第三轮：卡吃满、在跑的一行 10 分钟后结束：腾出的那一格只补一行要卡的，同一轮不一起补上三行（gpar 逐行放行时核）
        self.cards(40000.0)
        self.setup_list(["# labmon: par=3", "g0|x   # vram=1", "g1|x   # vram=1 est_min=30", "g2|x   # vram=1 est_min=30", "g3|x   # vram=1 est_min=30"])
        qs = self.w.registry()
        self.m.list_jobs(qs[0])
        now = time.time()
        self.w.running["s|g0"] = {"key": qs[0]["key"] + "|g0", "kind": "queue", "name": "g0", "project": "pa", "t0": now - 60, "deps": [], "deps_any": [],
                                  "gpus": ["GPU-a"], "use": {}, "est": None, "excl": None, "tag": None, "q": qs[0], "pid": 1}
        Path(self.w.p.eta).write_text(json.dumps({"t": now, "jobs": {"pa|g0": now + 600}}))
        self.w.uwin = {"GPU-a": [(now - i, 95) for i in range(5)]}
        _, reqs = self.w.requests(qs, False)
        self.w.queue_durs(qs)
        reqs = [r for r in reqs if r["name"] != "g0"]
        for r in reqs:
            self.w.prep(r, now, {})
        self.w.forecast(qs, reqs, {}, now, self.m.POLICY)
        plan = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}
        self.assertEqual(round(plan["g0"]["t1"] - now), 600, plan)
        t0s = sorted(round(plan[n]["t0"] - now) for n in ("g1", "g2", "g3"))
        self.assertEqual(t0s, [600, 600 + 1800, 600 + 3600], plan)

    def test_stage_one_copy_per_target(self):
        # Codex 审 #159 第四轮：并行清单两行 needs= 同一个本地文件：另一行正在拷它时这一行不另起一份拷贝（同写一个 .part），等它拷完
        gate = threading.Event()
        th = threading.Thread(target=gate.wait, daemon=True)
        th.start()
        dst = os.path.join(self.hosts.d, "local", "f.bin")
        self.w.stagers[("k|a", "a")] = {"th": th, "t0": time.time(), "n": 1, "out": {}, "dst": {dst}}
        try:
            why = self.w.stage_bg({"key": "k|b", "name": "b"}, [(os.path.join(self.hosts.d, "src.bin"), dst)])
            self.assertIn("正在拷同一个本地依赖", why)
            self.assertNotIn(("k|b", "b"), self.w.stagers)
        finally:
            gate.set()

    def test_move_rest_keeps_running_end(self):
        # Codex 审 #159 第二轮：并行清单里先开跑的长任务比后面的行晚跑完：挪走队尾后原处剩下的仍要等它（rest 取在跑与剩下的行里最晚的）
        now, H = time.time(), 3600
        h = {"ngpu": 1, "gang": None, "needs": []}
        ln = {"host": "o", "root": "/r", "queue": "q.txt", "project": "pa", "run": now + 10 * H, "end": now + 10 * H, "state": "ok", "unread": False,
              "pend": [("B", h, now + H, now + 2 * H), ("C", h, now + 2 * H, now + 3 * H)]}
        out, _ = self.w.move_cands([ln], now, {})
        self.assertEqual(out[0]["name"], "C")
        self.assertEqual(out[0]["rest"], round(now + 10 * H))

    def test_gate_for_gpu_rows(self):
        # 要卡的行：已有行在跑时，刚加过一行就等 PAR_STEP_S；过了间隔看卡吃满没有（local_cards），吃满了不加
        self.cards(30000.0)
        q = dict(self.hosts.queues({"g": ["# labmon: par=4", "g1|x", "g2|x"]}, "pa")[0], par=4)
        r = self.m.queue_req(q, self.m.job_of("g2", "x"))
        self.assertEqual(self.w.par_gate(r, time.time()), (None, None))               # 这条清单还没有在跑的：第一行不过门槛
        self.w.running["k|g1"] = {"key": "k|g1", "kind": "queue", "q": q, "name": "g1", "t0": time.time(), "gpus": ["GPU-a"], "pid": 1}
        self.w.par_t[q["key"]] = time.time()
        self.assertIn("刚加过一行", self.w.par_gate(r, time.time())[1])
        self.w.uwin = {"GPU-a": [(time.time() - i, 95) for i in range(5)]}
        self.assertIn("不再给这条清单加行", self.w.par_gate(r, time.time() + self.m.PAR_STEP_S)[1])
        self.w.uwin = {"GPU-a": [(time.time() - i, 40) for i in range(5)]}
        self.assertEqual(self.w.par_gate(r, time.time() + self.m.PAR_STEP_S), ([0], None))
        r0 = self.m.queue_req(q, self.m.job_of("g2", "x  # gpus=0"))
        self.assertEqual(self.w.par_gate(r0, time.time()), (None, None))             # 不用卡的行不等间隔、不看利用率

    def test_refill_skips_step(self):
        # #176：par=6、一行几分钟的短任务：跑完一行空出的格子当场补上（补位），不等 PAR_STEP_S、卡吃满也补；往上加新的一行照等间隔
        self.cards(30000.0)
        q = dict(self.hosts.queues({"g": ["# labmon: par=6"] + ["g%d|x" % i for i in range(1, 7)]}, "pa")[0], par=6)
        now = time.time()
        for n in ("g1", "g2", "g3"):
            self.w.running["k|" + n] = {"key": "k|" + n, "kind": "queue", "q": q, "name": n, "t0": now - 30, "gpus": ["GPU-a"], "pid": 1}
        with mock.patch.object(self.w, "alive_job", lambda j: True):
            self.w.settle([q])                    # 一轮开头记下这条清单同时跑着 3 行
        self.w.par_t[q["key"]] = now - 10         # 第 3 行刚加上
        self.w.uwin = {"GPU-a": [(now - i, 40) for i in range(5)]}
        r = self.m.queue_req(q, self.m.job_of("g4", "x"))
        self.assertIn("刚加过一行", self.w.par_gate(r, now)[1])                      # 往上加第 4 行：照等间隔
        del self.w.running["k|g1"]                # g1 跑完
        self.assertEqual(self.w.par_gate(r, now), ([0], None))                       # 补回 3 行：不等间隔
        self.w.uwin = {"GPU-a": [(now - i, 95) for i in range(5)]}
        self.assertEqual(self.w.par_gate(r, now), (None, None))                      # 卡吃满也补回 3 行（不往上加）
        with mock.patch.object(self.w, "throttle", lambda t: {"since": t}), \
                mock.patch.object(self.w, "local_cards", lambda: (None, "容器在限流：先减线程，不在这台多开车道")):
            self.assertIn("限流", self.w.par_gate(r, now)[1])                        # 限流：补位也不补，记的行数降到此刻的 2
        self.assertIn("不再给这条清单加行", self.w.par_gate(r, now + self.m.PAR_STEP_S)[1])
        self.assertEqual(self.w.par_level(q["key"], now), 2)

    def test_refill_keeps_step_clock(self):
        # #176：补位开跑不重设加行间隔的起点（par_t），往上加才重设；记的行数过了 PAR_REFILL_S 不再算；重启接管的在跑行数算达到过的
        q = dict(self.hosts.queues({"g": ["# labmon: par=6", "g1|x", "g2|x", "g3|x"]}, "pa")[0], par=6)
        k, now = q["key"], time.time()
        for i, n in enumerate(("g1", "g2")):
            self.w.par_note(k, now + i, 1)        # 往上加：第 1、2 行
            self.w.running["k|" + n] = {"key": "k|" + n, "kind": "queue", "q": q, "name": n, "t0": now + i, "gpus": [], "pid": 1}
        self.assertEqual((self.w.par_t[k], self.w.par_level(k, now + 1)), (now + 1, 2))
        del self.w.running["k|g1"]
        self.w.par_note(k, now + 50, 1)           # 补位：间隔仍从第 2 行算
        self.assertEqual((self.w.par_t[k], self.w.par_level(k, now + 50)), (now + 1, 2))
        self.assertEqual(self.w.par_level(k, now + 50 + self.m.PAR_REFILL_S + 1), 0)
        w = self.hosts.worker("t")
        w.par_note(k, now)                        # 新 worker 接管了 g2（还在 running 里的那行）之前：没有记录
        self.assertEqual(w.par_level(k, now), 0)
        w.running["k|g2"] = self.w.running["k|g2"]
        w.par_note(k, now)
        self.assertEqual(w.par_level(k, now), 1)

    def test_forecast_refills_to_level(self):
        # #176：卡吃满、近来同时跑到过 3 行、此刻在跑 2 行：推演里空出的那一格此刻就补（同真放行的补位），再往上的等在跑的腾出
        self.cards(40000.0)
        self.setup_list(["# labmon: par=4", "g0|x   # vram=1", "g1|x   # vram=1", "g2|x   # vram=1 est_min=30", "g3|x   # vram=1 est_min=30"])
        qs = self.w.registry()
        self.m.list_jobs(qs[0])
        now = time.time()
        for n in ("g0", "g1"):
            self.w.running["s|" + n] = {"key": qs[0]["key"] + "|" + n, "kind": "queue", "name": n, "project": "pa", "t0": now - 60, "deps": [], "deps_any": [],
                                        "gpus": ["GPU-a"], "use": {}, "est": None, "excl": None, "tag": None, "q": qs[0], "pid": 1}
        Path(self.w.p.eta).write_text(json.dumps({"t": now, "jobs": {"pa|g0": now + 600, "pa|g1": now + 600}}))
        self.w.par_hi[qs[0]["key"]] = (3, now - 20)
        self.w.uwin = {"GPU-a": [(now - i, 95) for i in range(5)]}
        _, reqs = self.w.requests(qs, False)
        self.w.queue_durs(qs)
        reqs = [r for r in reqs if r["name"] in ("g2", "g3")]
        for r in reqs:
            self.w.prep(r, now, {})
        self.w.forecast(qs, reqs, {}, now, self.m.POLICY)
        plan = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}
        self.assertLess(plan["g2"]["t0"] - now, 60, plan)
        self.assertGreaterEqual(round(plan["g3"]["t0"] - now), 600, plan)

    def test_simulate_transient_gpar_until_wakes_and_restores_par(self):
        # #297：simulate 传入瞬态 gpar_until 时，t < gpar_until 按 gpar 拦截并在 gpar_until 准时唤醒，之后自动恢复按 par 放行
        self.cards(40000.0)
        now = 1_700_000_000.0
        snap = self.w.snapshot({})
        snap["jobs"] = [{"key": "q|g0", "lane": "q", "name": "g0", "project": "pa", "gpus": ["GPU-a"], "t0": now - 60,
                         "t1": now + 3600, "hold": False, "cards": 0.25, "vram": {"GPU-a": 1000.0}, "ram": 1.0, "cpu": 1.0, "excl": None, "tag": None}]
        jobs = [self.w.job_spec("g%d" % i, self.m.hints("x  # vram=1 est_min=60"),
                                {"vram": 1.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值", "cpus": 1.0, "cpu_src": "缺省"}, 60.0)
                for i in range(1, 5)]
        q = {"key": "q", "kind": "queue", "project": "pa", "allowed": None, "since": now, "par": 4,
             "gpar": 1, "gpar_until": now + 600, "jobs": jobs}
        out, stuck = self.m.simulate(now, snap, [q], set())
        self.assertEqual(stuck, {})
        by_name = {e["name"]: e for e in out}
        # g0 要跑 60 分钟，但在 gpar_until（+600s）处自动唤醒并立即按 par=4 放行 g1、g2、g3，绝不外推成串行
        for n in ("g1", "g2", "g3"):
            self.assertEqual(round(by_name[n]["t0"] - now), 600, by_name)
        self.assertEqual(round(by_name["g4"]["t0"] - now), 3600, by_name)

    def test_forecast_cfs_throttle_does_not_extrapolate_full_queue(self):
        # #297：瞬态 CFS 限流（throttle）收窄并行窗口只锁 GPAR_TRANSIENT_S（10 分钟），不再把 40 行×1h 外推成 40h
        self.cards(40000.0)
        lines = ["# labmon: par=4"] + ["g%d|x   # vram=1 est_min=60" % i for i in range(41)]
        self.setup_list(lines)
        qs = self.w.registry()
        self.m.list_jobs(qs[0])
        now = time.time()
        self.w.running["s|g0"] = {"key": qs[0]["key"] + "|g0", "kind": "queue", "name": "g0", "project": "pa", "t0": now - 60, "deps": [], "deps_any": [],
                                  "gpus": ["GPU-a"], "use": {}, "est": None, "excl": None, "tag": None, "q": qs[0], "pid": 1}
        Path(self.w.p.eta).write_text(json.dumps({"t": now, "jobs": {"pa|g0": now + 3600}}))
        _, reqs = self.w.requests(qs, False)
        self.w.queue_durs(qs)
        reqs = [r for r in reqs if r["name"] != "g0"]
        for r in reqs:
            self.w.prep(r, now, {})
        with mock.patch.object(self.w, "throttle", lambda t: {"since": t - 120, "for": 120, "thr": 35.0, "alert": False, "over": [], "other": None}), \
                mock.patch.object(self.w, "local_cards", lambda: (None, "容器被配额限流：先减线程，不在这台多开车道")):
            self.w.forecast(qs, reqs, {}, now, self.m.POLICY)
        plan = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}
        # 瞬态 CFS 限流在 +600s 解除，g1/g2/g3 于 +600s 同步开跑，41 行总完工约 11h（远小于按 wpar=1 外推的 41h）
        for n in ("g1", "g2", "g3"):
            self.assertEqual(round(plan[n]["t0"] - now), self.m.GPAR_TRANSIENT_S, plan[n])
        max_end = max(j["t1"] for j in plan.values())
        self.assertLess(max_end - now, 13 * 3600, f"瞬态限流不应把 41 行外推至 {((max_end - now) / 3600):.1f}h")

    def test_forecast_card_cap_multi_lane_rebounds_when_peer_finishes(self):
        # #308：单卡双项目合用吃满（pa 占 2 + pb par=3 占 1 → card_cap=3）：
        # pa 的 2 个任务 10 分钟后跑完，卡上降至 1 < 3，pb 推演自动从 1 路拉升至 3 路并行（含 durk(k) 联动），完工显著提前
        self.cards(40000.0)
        self.hosts.queues({"qa": ["a0|x   # vram=1 est_min=10", "a1|x   # vram=1 est_min=10"]}, "pa")
        self.hosts.queues({"qb": ["# labmon: par=3", "b0|x   # vram=1 est_min=60", "b1|x   # vram=1 est_min=60",
                                  "b2|x   # vram=1 est_min=60", "b3|x   # vram=1 est_min=60", "b4|x   # vram=1 est_min=60"]}, "pb")
        self.hosts.register("t", "qa", "pa")
        self.hosts.register("t", "qb", "pb")
        qs = self.w.registry()
        for q in qs:
            self.m.list_jobs(q)
        qa_r = next(q for q in qs if q["project"] == "pa")
        qb_r = next(q for q in qs if q["project"] == "pb")
        now = time.time()
        for n in ("a0", "a1"):
            self.w.running["pa|" + n] = {"key": qa_r["key"] + "|" + n, "kind": "queue", "name": n, "project": "pa", "t0": now - 60,
                                         "deps": [], "deps_any": [], "gpus": ["GPU-a"], "use": {}, "est": None, "excl": None, "tag": None, "q": qa_r, "pid": 1}
        self.w.running["pb|b0"] = {"key": qb_r["key"] + "|b0", "kind": "queue", "name": "b0", "project": "pb", "t0": now - 60,
                                   "deps": [], "deps_any": [], "gpus": ["GPU-a"], "use": {}, "est": None, "excl": None, "tag": None, "q": qb_r, "pid": 1}
        Path(self.w.p.eta).write_text(json.dumps({"t": now, "jobs": {"pa|a0": now + 600, "pa|a1": now + 600, "pb|b0": now + 3600}}))
        self.w.uwin = {"GPU-a": [(now - i, 95) for i in range(5)]}
        _, reqs = self.w.requests(qs, False)
        self.w.queue_durs(qs)
        reqs = [r for r in reqs if r["name"] not in ("a0", "a1", "b0")]
        for r in reqs:
            self.w.prep(r, now, {})
        self.w.forecast(qs, reqs, {}, now, self.m.POLICY)
        pb_plan = {j["name"]: j for ln in self.w.plan["lanes"] if ln.get("project") == "pb" for j in ln["jobs"]}
        # a0/a1 在 +600s 跑完腾出 2 个槽位，b1/b2 立即于 +600s 同步开跑拉升至 3 路并行
        self.assertEqual(round(pb_plan["b1"]["t0"] - now), 600, pb_plan)
        self.assertEqual(round(pb_plan["b2"]["t0"] - now), 600, pb_plan)
        # b0 在 +3600s 跑完腾出 1 格，b3 于 +3600s 开跑；b1/b2 在 +4200s 跑完，b4 于 +4200s 开跑
        self.assertEqual(round(pb_plan["b3"]["t0"] - now), 3600, pb_plan)
        self.assertEqual(round(pb_plan["b4"]["t0"] - now), 4200, pb_plan)
        # 总完工约 2.17h（远小于旧 gpar=1 串行外推的 5h）
        self.assertLess(max(j["t1"] for j in pb_plan.values()) - now, 3 * 3600, pb_plan)

    def test_forecast_card_cap_single_lane_full_no_regression(self):
        # #308：单卡单车道自己吃满（仅 pb 占 2 行 → card_cap=2）：推演保持 2 路不往上误加（零退化）
        self.cards(40000.0)
        self.setup_list(["# labmon: par=4", "g0|x   # vram=1", "g1|x   # vram=1",
                         "g2|x   # vram=1 est_min=30", "g3|x   # vram=1 est_min=30", "g4|x   # vram=1 est_min=30"])
        qs = self.w.registry()
        self.m.list_jobs(qs[0])
        now = time.time()
        for n in ("g0", "g1"):
            self.w.running["s|" + n] = {"key": qs[0]["key"] + "|" + n, "kind": "queue", "name": n, "project": "pa", "t0": now - 60,
                                        "deps": [], "deps_any": [], "gpus": ["GPU-a"], "use": {}, "est": None, "excl": None, "tag": None, "q": qs[0], "pid": 1}
        Path(self.w.p.eta).write_text(json.dumps({"t": now, "jobs": {"pa|g0": now + 600, "pa|g1": now + 600}}))
        self.w.uwin = {"GPU-a": [(now - i, 95) for i in range(5)]}
        _, reqs = self.w.requests(qs, False)
        self.w.queue_durs(qs)
        reqs = [r for r in reqs if r["name"] not in ("g0", "g1")]
        for r in reqs:
            self.w.prep(r, now, {})
        self.w.forecast(qs, reqs, {}, now, self.m.POLICY)
        plan = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}
        # g0/g1 在 +600s 跑完，推演最多补 2 路（g2/g3 于 +600s 开跑），g4 必须等 +2400s 才开跑
        self.assertEqual(round(plan["g2"]["t0"] - now), 600, plan)
        self.assertEqual(round(plan["g3"]["t0"] - now), 600, plan)
        self.assertEqual(round(plan["g4"]["t0"] - now), 600 + 1800, plan)

    def test_forecast_card_cap_multi_gpu_unlocks_full_card_after_finish(self):
        # #308：多卡机卡 0 满载（card_cap[GPU-a]=1）、卡 1 空闲：
        # 当下放卡 1，卡 0 上任务跑完后推演自动解禁卡 0 放行后续行，不再永久剔除卡 0
        self.cards(40000.0, 40000.0)
        self.setup_list(["# labmon: par=3", "g0|x   # vram=1", "g1|x   # vram=25 est_min=60",
                         "g2|x   # vram=25 est_min=60"])
        qs = self.w.registry()
        self.m.list_jobs(qs[0])
        now = time.time()
        self.w.running["s|g0"] = {"key": qs[0]["key"] + "|g0", "kind": "queue", "name": "g0", "project": "pa", "t0": now - 60,
                                  "deps": [], "deps_any": [], "gpus": ["GPU-a"], "use": {}, "est": None, "excl": None, "tag": None, "q": qs[0], "pid": 1}
        Path(self.w.p.eta).write_text(json.dumps({"t": now, "jobs": {"pa|g0": now + 600}}))
        self.w.uwin = {"GPU-a": [(now - i, 95) for i in range(5)], "GPU-b": [(now - i, 10) for i in range(5)]}
        _, reqs = self.w.requests(qs, False)
        self.w.queue_durs(qs)
        reqs = [r for r in reqs if r["name"] != "g0"]
        for r in reqs:
            self.w.prep(r, now, {})
        self.w.forecast(qs, reqs, {}, now, self.m.POLICY)
        plan = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}
        # t=now：卡 0 满载（1 >= 1），g1（25G）只能放卡 1（40G）；卡 1 剩 15G 放不下 g2（25G）
        self.assertEqual(plan["g1"]["gpus"], [1], plan)
        self.assertLess(plan["g1"]["t0"] - now, 60, plan)
        # t=now+600：g0 在卡 0 跑完，卡 0 降至 0 < 1 自动解禁，g2 立即放行到卡 0（而非等卡 1 上 g1 跑 60 分钟）
        self.assertEqual(plan["g2"]["gpus"], [0], plan)
        self.assertEqual(round(plan["g2"]["t0"] - now), 600, plan)

    def test_simulate_card_cap_gpu_dyn_reserve_does_not_block_cpu(self):
        # #308：gpu_dyn_reserve 复用 card_cap 判定，不为被 card_cap 拦住的并行 GPU 加行误预留 CPU 核而挡住纯 CPU 任务
        self.cards(40000.0)
        now = 1_700_000_000.0
        snap = self.w.snapshot({})
        snap["cpu_cap"] = 4
        snap["cpu_room"] = 4.0
        snap["jobs"] = [{"key": "qg|g0", "lane": "qg", "name": "g0", "project": "pa", "gpus": ["GPU-a"], "t0": now - 60,
                         "t1": now + 3600, "hold": False, "cards": 0.25, "vram": {"GPU-a": 1000.0}, "ram": 1.0, "cpu": 2.0, "excl": None, "tag": None, "ngpu": 1}]
        g1 = self.w.job_spec("g1", self.m.hints("x  # vram=1 cpus=2 est_min=60"),
                             {"vram": 1.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值", "cpus": 2, "cpu_src": "提示值"}, 60.0)
        c0 = self.w.job_spec("c0", self.m.hints("x  # gpus=0 cpus=2 est_min=30"),
                             {"vram": 0.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值", "cpus": 2, "cpu_src": "提示值"}, 30.0)
        qs = [{"key": "qg", "kind": "queue", "project": "pa", "allowed": None, "since": now, "par": 3, "jobs": [g1]},
              {"key": "qc", "kind": "queue", "project": "pb", "allowed": None, "since": now, "par": 1, "jobs": [c0]}]
        out, stuck = self.m.simulate(now, snap, qs, set(), card_cap={"GPU-a": 1})
        self.assertEqual(stuck, {})
        by_name = {e["name"]: e for e in out}
        # g1 被 card_cap=1 挡住直到 +3600s，不应通过 gpu_dyn_reserve 抢占剩余 2 核；c0 应在 t=now 立刻放行
        self.assertEqual(round(by_name["c0"]["t0"] - now), 0, by_name)
        self.assertEqual(round(by_name["g1"]["t0"] - now), 3600, by_name)


if __name__ == "__main__":
    unittest.main()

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

from fixtures import dead_pid, running_job, usage_row  # noqa: E402
from helpers import UnitBase  # noqa: E402
from labmon import probe as P  # noqa: E402


def read_eio(*suffixes):
    """只让读路径以这几段结尾的文件时抛 EIO（共享盘一时读不了；写照常）。"""
    real = open

    def fake(f, *a, **kw):
        mode = a[0] if a else kw.get("mode", "r")
        if str(f).endswith(suffixes) and not any(c in mode for c in "wax+"):
            raise OSError(5, "Input/output error")
        return real(f, *a, **kw)
    return mock.patch("builtins.open", side_effect=fake)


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
        self.assertEqual(plan["b1"]["wait"], [["pa", "a2"]])                                    # 还没满足的依赖另列（#587）
        self.assertEqual(plan["hold_done"]["deps"], [["pa", "old_ok"], ["pa", "old_mark"]])      # 前置都跑完了：deps 照带（画连线），不带 wait
        self.assertNotIn("wait", plan["hold_done"])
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

        def fail_jobs(path, default="", strict=False):
            if os.path.normpath(str(path)) == os.path.normpath(str(self.q["jobs_path"])):
                return None
            return orig_read(path, default, strict)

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


class SharedClaimTest(UnitBase):
    """算力池共享队列的逐行认领（#581 PR2）：池内两台（t、o，sched.json 的 pool 都是 a100）在清单短锁里逐行认领同一条共享清单。
    par=N 是全池合计；启动握手没做完、放它的主机已归还且没留退出码的行记待核验（.verify），不自动重跑；
    owner 失联但没归还的行冻结；被显式重试（queue retry --force）收回的行，旧 owner 停下自己那一份、结果作废（attempt 隔离）。"""

    def setUp(self):
        super().setUp()
        self.o = self.hosts.worker("o")
        for w in (self.w, self.o):
            Path(w.p.sched).write_text(json.dumps({"pool": "a100", "claim": [{"pool": "a100", "projects": None}]}))

    def shared(self, lines, par=None):
        q, = self.hosts.queues({"s": (["# labmon: par=%d" % par] if par else []) + lines}, "pa")
        d = self.hosts.home / "hosts" / "pool:a100" / "shared"
        d.mkdir(parents=True, exist_ok=True)
        (d / (self.m.qslug(q["root"], "jobs/q.txt") + ".json")).write_text(json.dumps({"root": q["root"], "jobs": "jobs/q.txt", "project": "pa"}))
        os.makedirs(q["state"], exist_ok=True)
        return q

    def cur(self, q):
        """current 的各行，只取 名称 PID 主机 attempt 段。"""
        f = Path(q["state"], "current")
        return [" ".join(p[:2] + p[4:]) for p in (l.split() for l in f.read_text().splitlines())] if f.exists() else []

    def tick(self, w):
        w.tick(w.registry(), True)
        return json.loads(Path(w.p.status).read_text())

    def wait_gone(self, pid, timeout=10.0):
        """等真放行的任务进程退出（subprocess 可能已在别处回收了它：那时它已不在）。"""
        end = time.time() + timeout
        while time.time() < end:
            try:
                if os.waitpid(pid, os.WNOHANG) != (0, 0):
                    return
            except ChildProcessError:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    return
            time.sleep(0.02)
        self.fail("任务进程 %d 没有退出" % pid)

    def test_claim_confirm_settle_attempt(self):
        q = dict(self.shared(["j1|true", "j2|true"]), shared="a100", par=1)
        M = self.m
        self.assertEqual(M.claim(q, "j1", "t", time.time()), (1, None))
        self.assertEqual(self.cur(q), ["j1 0 t a1"])                                  # 启动中：PID 0
        self.assertIn("刚被主机 t 领走", M.claim(q, "j1", "o", time.time())[1])
        self.assertIn("全池已有 1 行在跑（par=1）", M.claim(q, "j2", "o", time.time())[1])   # par 是全池合计
        self.assertTrue(M.confirm_claim(q, "j1", "t", 1, 4321))
        self.assertTrue(M.confirm_claim(q, "j1", "t", 1, 4321))                     # 握手重做一次也认
        self.assertEqual(self.cur(q), ["j1 4321 t a1"])
        self.assertFalse(M.settle(q, "j1", 4321, "t", 2, [(".done", "")]))          # attempt 不对：不是这一格，什么都不写
        self.assertFalse(M.settle(q, "j1", 4321, "o", 1, [(".done", "")]))          # 主机不对
        self.assertFalse(Path(q["state"], "j1.done").exists())
        Path(q["state"], "j1.a1.rc").write_text("0")
        self.assertTrue(M.settle(q, "j1", 4321, "t", 1, [(".done", "")]))
        self.assertEqual(self.cur(q), [])
        self.assertTrue(Path(q["state"], "j1.done").exists())
        self.assertFalse(Path(q["state"], "j1.a1.rc").exists())
        self.assertIn("刚标完", M.claim(q, "j1", "o", time.time())[1])
        Path(q["state"], "j1.done").unlink()                                         # 项目方重试后再领：attempt 接着加
        self.assertEqual(M.claim(q, "j1", "o", time.time())[0], 2)
        c, = M.read_current(q["state"])                                              # 启动中的行按 attempt 认得出是哪一格
        self.assertTrue(M.is_claim(c, "j1", 999, "o", 2))
        self.assertFalse(M.is_claim(c, "j1", 999, "o", 1))
        self.assertFalse(M.is_claim(c, "j1", 999, "t", 2))
        self.assertFalse(M.is_claim(c, "j1", 999, "o", None))                       # 原地转来的旧行（没有 attempt）只按 PID 认
        with mock.patch.object(self.m.osutil, "lock_file", side_effect=OSError(37, "No locks available")):
            with self.assertRaises(OSError):                                         # 清单锁不上：不写
                M.claim(q, "j2", "o", time.time())
        self.assertEqual(self.cur(q), ["j1 0 o a2"])

    def test_claim_rereads_list_in_lock(self):
        # 这一轮开头读的清单可能已过时（labmon queue 改清单、改 par 都在同一把锁里）：认领在锁内重读清单正文，按此刻的 par 与行核对
        q = dict(self.shared(["j1|true", "j2|true", "j3|true"], par=2), shared="a100", par=2)
        M = self.m
        self.assertEqual(M.claim(q, "j1", "t", time.time())[0], 1)
        Path(q["jobs_path"]).write_text("# labmon: par=1\nj1|true\nj2|true\nj3|true\n")   # 改成 par=1，q 里还是这一轮开头读的 2
        self.assertIn("par=1", M.claim(q, "j2", "o", time.time())[1])
        Path(q["jobs_path"]).write_text("# labmon: par=3\nj1|true\nj3|true\n")             # j2 移走了
        self.assertIn("已不在清单里", M.claim(q, "j2", "o", time.time())[1])
        self.assertEqual(M.claim(q, "j3", "o", time.time())[0], 1)                     # 放宽到 par=3：照此刻的清单认
        self.assertEqual([l.split()[0] for l in self.cur(q)], ["j1", "j3"])
        self.assertEqual(q["par"], 2)                                                  # 不改这一轮的 q（车道 key 照这一轮的 par）

    def test_inplace_converted_row_finishes_under_lock(self):
        # 整条时 t 放的行（旧行，没有 attempt），pool-mode 转成共享后跑完：这一轮开头收尾时就按共享的规矩在清单锁内收尾，
        # 不用整条清单不加锁的 drop_current（池内别的主机正在同一把锁里认领，不加锁的读改写会吞掉对方刚写的认领行）
        q, = self.hosts.queues({"s": ["j1|true   # gpus=0", "j2|true   # gpus=0"]}, "pa")
        d = self.hosts.home / "hosts" / "t" / "queues"
        d.mkdir(parents=True, exist_ok=True)
        (d / (self.m.qslug(q["root"], "jobs/q.txt") + ".json")).write_text(json.dumps({"root": q["root"], "jobs": "jobs/q.txt", "project": "pa", "pool": "a100"}))
        locked, real_lock = [], self.m.queue.list_lock

        def lock_spy(qq, *a, **kw):
            locked.append(os.path.basename(qq["jobs_path"]))
            return real_lock(qq, *a, **kw)
        with mock.patch.object(self.m.queue, "list_lock", side_effect=lock_spy):
            self.tick(self.w)
        self.assertEqual(locked, ["q.txt"])                                          # 池放的整条清单开跑写 current 也在清单短锁里：转换那一轮不和别的主机的认领互相吞行
        (k, j), = self.w.running.items()
        self.assertEqual((j["name"], j.get("attempt"), bool(j["q"].get("shared"))), ("j1", None, False))
        self.wait_gone(j["pid"])
        self.assertEqual([m["project"] for m in self.pool_mode("shared")[1]["moved"]], ["pa"])
        calls, real_settle, real_drop = [], self.m.queue.settle, self.m.queue.drop_current

        def spy(tag, real):
            return lambda *a, **kw: calls.append((tag, a[1])) or real(*a, **kw)
        with mock.patch.object(self.m.queue, "settle", side_effect=spy("settle", real_settle)), \
                mock.patch.object(self.m.queue, "drop_current", side_effect=spy("drop", real_drop)):
            self.tick(self.w)
        self.assertEqual(calls[0], ("settle", "j1"))
        self.assertNotIn("drop", [c[0] for c in calls])
        self.assertTrue(Path(q["state"], "j1.done").exists())
        self.assertEqual([(x["name"], x["attempt"]) for x in self.w.running.values()], [("j2", 1)])   # 下一行按共享的规矩认领

    def test_pool_wide_par_across_hosts(self):
        q = self.shared(["j1|true   # gpus=0", "j2|sleep 30   # gpus=0", "j3|sleep 30   # gpus=0"], par=2)
        st = self.tick(self.w)
        self.assertEqual(sorted((j["name"], j["attempt"]) for j in self.w.running.values()), [("j1", 1), ("j2", 1)])
        self.assertEqual(sorted(l.split()[0] + " " + " ".join(l.split()[2:]) for l in self.cur(q)), ["j1 t a1", "j2 t a1"])
        self.assertEqual(st["caps"], ["shq1", "shq2"])
        self.assertEqual(st["queues"], [])                                           # 不进 queues：看板 pool.tick 不当整条清单撤离
        self.assertEqual([(x["jobs"], x["pool"], x["par"]) for x in st["shared_lists"]], [("jobs/q.txt", "a100", 2)])
        so = self.tick(self.o)
        self.assertEqual(self.o.running, {})                                         # 全池已跑满 par=2：o 不认领
        self.assertEqual(so["waiting"], [])                                          # 清单在正常跑（j3 等 t 腾出一格）：不是受阻，o 不报等待（#635）
        self.assertEqual([(ln["jobs"], ln["shared"]) for ln in so["todo"]], [(["j3"], "a100")])   # t 认领着的行在 t 的车道里，不进 o 的待跑
        k1 = next(k for k, j in self.w.running.items() if j["name"] == "j1")
        self.wait_gone(self.w.running[k1]["pid"])                                    # j1 跑完（true）
        self.w.finish(k1)
        self.assertTrue(Path(q["state"], "j1.done").exists())
        self.tick(self.o)                                                            # 腾出一格：o 认领下一行
        self.assertEqual([(j["name"], j["attempt"]) for j in self.o.running.values()], [("j3", 1)])
        self.assertEqual(sorted(l.split()[0] + " " + " ".join(l.split()[2:]) for l in self.cur(q)), ["j2 t a1", "j3 o a1"])

    def test_rest_claimed_elsewhere_not_blocked(self):
        # 剩下的行全被池内别的成员认领在跑（#635）：别的成员没有可领的行，不报“队列受阻”（名字为空的等待项）；暂停才是真受阻，照报
        q = self.shared(["j1|sleep 30   # gpus=0", "j2|sleep 30   # gpus=0"], par=2)
        self.tick(self.w)
        self.assertEqual(sorted(j["name"] for j in self.w.running.values()), ["j1", "j2"])
        so = self.tick(self.o)
        self.assertEqual(self.o.running, {})
        self.assertEqual(so["waiting"], [])
        self.assertEqual([(x["jobs"], x["empty"]) for x in so["shared_lists"]], [("jobs/q.txt", False)])   # 还在跑，不当跑空
        Path(q["state"], "paused").write_text("")
        so = self.tick(self.o)
        self.assertEqual([(w["name"], w["why"]) for w in so["waiting"]], [(None, "已暂停（状态目录有 paused）")])

    def test_unfinished_handshake_becomes_verify(self):
        q = self.shared(["j1|sleep 30   # gpus=0", "j2|sleep 30   # gpus=0"])
        Path(q["state"], "current").write_text("j1 0 %s t a1\n" % self.m.now_str())
        Path(q["state"], "attempts.json").write_text('{"j1": 1}')
        w = self.hosts.worker("t")                                                   # worker 在起进程前后退出、重启接管
        self.tick(w)
        v = json.loads(Path(q["state"], "j1.verify").read_text())
        self.assertEqual((v["attempt"], v["host"]), (1, "t"))
        self.assertIn("启动握手没做完", v["why"])
        self.assertEqual([(j["name"], j["attempt"]) for j in w.running.values()], [("j2", 1)])   # j1 不自动重跑，窗口给下一行
        self.assertEqual([l.split()[0] for l in self.cur(q)], ["j2"])

    def test_gone_owner_rows_settled_by_peer(self):
        q = self.shared(["j1|sleep 30   # gpus=0", "j2|sleep 30   # gpus=0", "j3|sleep 30   # gpus=0"], par=3)
        Path(q["state"], "current").write_text("j1 %d %s o a1\nj2 %d %s o a2\n" % (dead_pid(), self.m.now_str(), dead_pid(), self.m.now_str()))
        Path(q["state"], "j1.a1.rc").write_text("0")
        Path(self.w.p.returned).write_text(json.dumps({"hosts": ["o"]}))           # 看板说 o 已归还（容器没了）
        self.w.peer_t = 0
        self.tick(self.w)
        self.assertTrue(Path(q["state"], "j1.done").exists())                        # 留下了本次退出码：照它记
        self.assertFalse(Path(q["state"], "j1.a1.rc").exists())
        v = json.loads(Path(q["state"], "j2.verify").read_text())                    # 没留退出码：待核验，不自动重跑
        self.assertEqual((v["attempt"], v["host"]), (2, "o"))
        self.assertEqual([j["name"] for j in self.w.running.values()], ["j3"])
        self.assertEqual([l.split()[0] for l in self.cur(q)], ["j3"])
        # o 没来得及记用量就归还了：代收的结果补一行结果记录，写在 o 的用量文件里（峰值、卡、时长都不知道），待核验的不补
        rows = [json.loads(l) for l in (self.hosts.home / "hosts" / "o" / "usage.jsonl").read_text().splitlines()]
        self.assertEqual([(r["name"], r["rc"], r["attempt"], r["proxy"], r["min"], r["cards"], r["gpus"]) for r in rows], [("j1", "0", 1, "t", 0, 0, [])])
        self.assertIsNone(self.w.proxy_usage(q, ("j1", 0, rows[0]["t0"], "o", 1), "0"))   # 已记过的不再补
        self.assertEqual(len((self.hosts.home / "hosts" / "o" / "usage.jsonl").read_text().splitlines()), 1)
        # 池外主机 x 不消费这条共享清单，跨项目依赖按用量记录认它跑完
        x = self.hosts.worker("x")
        qb, = self.hosts.queues({"b": ["B|true   # after=pa/j1"]}, "pb")
        x.reload_hist()
        x.queue_durs([qb])
        x.dep_state([qb], time.time())
        self.assertEqual(x.dep_idx[("pa", "j1")], "done")

    def test_lost_owner_row_frozen(self):
        q = self.shared(["j1|sleep 30   # gpus=0", "j2|sleep 30   # gpus=0"])
        Path(q["state"], "current").write_text("j1 %d %s o a1\n" % (dead_pid(), self.m.now_str()))
        before = Path(q["state"], "current").read_text()
        st = self.tick(self.w)                                                       # o 失联、看板没说归还：这一行冻结，别人不动它
        self.assertEqual(Path(q["state"], "current").read_text(), before)
        self.assertEqual(self.w.running, {})                                         # par=1 全池已占满
        self.assertEqual(sorted(p.name for p in Path(q["state"]).glob("j1.*")), [])
        self.assertEqual(st["waiting"], [])                                          # 不报“队列受阻”：冻结由 todo 的 frozen、推演的 stuck 与项目页的「冻结」说（#635）
        self.assertEqual([(ln["jobs"], ln.get("frozen")) for ln in st["todo"]], [(["j1", "j2"], ["j1"])])

    def test_fenced_owner_stops_and_voids(self):
        q = self.shared(["j1|sleep 30   # gpus=0"])
        self.tick(self.w)
        (k, j), = self.w.running.items()
        self.assertEqual((j["name"], j["attempt"]), ("j1", 1))
        real_open = open

        def eio(f, *a, **kw):                                                        # 共享盘一时读不了 current：不当成被隔离
            if str(f).endswith(os.sep + "current"):
                raise OSError(5, "Input/output error")
            return real_open(f, *a, **kw)
        with mock.patch.object(self.w, "alive_job", return_value=True), mock.patch("builtins.open", side_effect=eio):
            self.tick(self.w)
        self.assertFalse(j.get("fenced") or j.get("killing"))
        # queue retry --force 收回了 t 这一格（锁内删掉它的行），o 随后认领了第 2 次
        Path(q["state"], "current").write_text("j1 0 %s o a2\n" % self.m.now_str())
        with mock.patch.object(self.w, "alive_job", return_value=True):              # 测试里 /proc 是假的：按进程还在跑看
            self.tick(self.w)
        self.assertTrue(j["fenced"])
        self.assertEqual((j["killing"]["by"], j["stopping"]), ("隔离", True))         # 停下本机这一份，免得两次认领同时写输出
        self.wait_gone(j["pid"])                                                     # SIGTERM 后进程组退出
        self.tick(self.w)
        self.assertEqual(self.w.running, {})
        self.assertEqual(sorted(p.name for p in Path(q["state"]).glob("j1.*")), [])   # 结果作废：不写标记，本次退出码文件删掉
        self.assertEqual(self.cur(q), ["j1 0 o a2"])                                 # o 的那一格不动
        rec = [json.loads(l) for l in Path(self.w.p.usage).read_text().splitlines()][-1]
        self.assertEqual((rec["name"], rec["rc"], rec["requeued"], rec.get("fenced")), ("j1", None, True, True))
        self.assertTrue(any("已被隔离" in e["msg"] for e in self.events("interrupt")))
        # o 的第 2 次认领先跑成功，t 被隔离的这一份后收尾：依赖照样认跑成功，不拿作废的这一行盖掉
        self.hosts.usage("o", [{"project": "pa", "name": "j1", "rc": "0", "t1": rec["t1"] - 1, "ram_peak": 1.0}])
        qb, = self.hosts.queues({"b": ["B|true   # after=pa/j1"]}, "pb")
        self.w.reload_hist()
        self.w.queue_durs([qb])
        self.w.dep_state([qb], time.time())
        self.assertEqual(self.w.dep_idx[("pa", "j1")], "done")

    def test_fenced_at_commit_does_not_publish(self):
        # 收尾时锁外的身份预检通过、锁内提交前一刻被 queue retry --force 收回：结果作废，主副本（needs=）不写、本地临时不清，成组按停下算
        q = self.shared(["j1|true   # gpus=0"])
        self.tick(self.w)
        (k, j), = self.w.running.items()
        self.wait_gone(j["pid"])
        Path(q["state"], "current").write_text("j1 0 %s o a2\n" % self.m.now_str())   # 收回后 o 认领了第 2 次
        with mock.patch.object(self.m.queue, "holds", return_value=True), mock.patch.object(self.w, "publish") as pub:
            self.w.finish(k)
        pub.assert_not_called()
        self.assertTrue(j["fenced"])
        self.assertFalse(Path(q["state"], "j1.done").exists())
        rec = [json.loads(l) for l in Path(self.w.p.usage).read_text().splitlines()][-1]
        self.assertEqual((rec["rc"], rec["requeued"], rec["fenced"]), (None, True, True))

    def test_unstarted_failure_after_reclaim_not_failed(self):
        # 认领了、还没起来就失败（启动异常、成组的同伴先失败），这期间那一行已被收回给 o：结果没提交，不记 .failed，用量行按停下重排记
        q = dict(self.shared(["j1|true"]), shared="a100", par=1)
        att, _ = self.m.claim(q, "j1", "t", time.time())
        Path(q["state"], "current").write_text("j1 0 %s o a2\n" % self.m.now_str())
        self.w.fail_unstarted(q, {"name": "j1", "attempt": att, "cmd": "true"}, "起不来")
        self.assertFalse(Path(q["state"], "j1.failed").exists())
        rec = [json.loads(l) for l in Path(self.w.p.usage).read_text().splitlines()][-1]
        self.assertEqual((rec["name"], rec["rc"], rec["requeued"], rec["attempt"]), ("j1", None, True, 1))

    def test_restart_fences_reclaimed_old_process(self):
        # t 的 worker 停着时，项目方 queue retry --force 收回了 t 的这一格、o 认领了第 2 次；t 的 worker 重启：
        # current 里没有它，shared_round 从 current 接管不到它，要从上一份状态接管进来再按隔离停下，免得两次认领同时写输出
        q = self.shared(["j1|sleep 30   # gpus=0"])
        self.tick(self.w)
        (k, j), = self.w.running.items()
        self.assertEqual(json.loads(Path(self.w.p.status).read_text())["running"][0]["attempt"], 1)
        Path(q["state"], "current").write_text("j1 0 %s o a2\n" % self.m.now_str())
        w2 = self.hosts.worker("t")
        with mock.patch.object(self.m.common, "alive", return_value=True), mock.patch.object(w2, "alive_job", return_value=True):
            self.tick(w2)
        (j2,) = w2.running.values()
        self.assertEqual((j2["name"], j2["pid"], j2["attempt"], j2["fenced"]), ("j1", j["pid"], 1, True))
        self.assertEqual(j2["killing"]["by"], "隔离")
        self.wait_gone(j["pid"])                                                     # SIGTERM 后进程组退出
        self.tick(w2)
        self.assertEqual(w2.running, {})
        self.assertEqual(self.cur(q), ["j1 0 o a2"])                                 # o 的那一格不动
        self.assertEqual(sorted(p.name for p in Path(q["state"]).glob("j1.*")), [])

    def test_settle_lock_failure_rewritten_once(self):
        q = self.shared(["j1|true   # gpus=0"])
        self.tick(self.w)
        (k, j), = self.w.running.items()
        self.wait_gone(j["pid"])
        real, calls = self.m.queue.settle, []

        def flaky(*a, **kw):
            calls.append(a[1])
            if len(calls) == 1:
                raise OSError(37, "No locks available")
            return real(*a, **kw)
        with mock.patch.object(self.m.queue, "settle", side_effect=flaky):
            self.w.finish(k)
            self.assertFalse(Path(q["state"], "j1.done").exists())                   # 锁不上：current 里的行留着
            usage = Path(self.w.p.usage)
            self.assertEqual([l for l in (usage.read_text().splitlines() if usage.exists() else []) if json.loads(l)["name"] == "j1"], [])   # 用量行等提交后再记
            self.tick(self.w)                                                        # 下一轮只补写标记
        self.assertEqual(calls, ["j1", "j1"])
        self.assertTrue(Path(q["state"], "j1.done").exists())
        self.assertEqual(self.cur(q), [])
        self.assertEqual(len([l for l in Path(self.w.p.usage).read_text().splitlines() if json.loads(l)["name"] == "j1"]), 1)
        self.assertEqual(len([e for e in self.events("done") if e.get("name") == "j1"]), 1)

    def test_unsettled_reclaimed_still_records_usage(self):
        # 收尾时清单锁不上、结果留到下一轮；这期间那一行被 queue retry --force 收回给 o：每轮的补写不靠 current 里那一行还在，
        # 核到身份已不在就按作废记——不写标记、不写主副本，用量行照记（真用了卡）、记 requeued 与 fenced，缓存清掉
        q = self.shared(["j1|true   # gpus=0"])
        self.tick(self.w)
        (k, j), = self.w.running.items()
        self.wait_gone(j["pid"])
        real = self.m.queue.settle
        with mock.patch.object(self.m.queue, "settle", side_effect=OSError(37, "No locks available")):
            self.w.finish(k)
        self.assertEqual(len(self.w.unsettled), 1)
        Path(q["state"], "current").write_text("j1 0 %s o a2\n" % self.m.now_str())
        with mock.patch.object(self.m.queue, "settle", side_effect=real), mock.patch.object(self.w, "publish") as pub:
            self.tick(self.w)
            self.tick(self.w)
        pub.assert_not_called()
        self.assertEqual(self.w.unsettled, {})
        self.assertFalse(Path(q["state"], "j1.done").exists())
        self.assertEqual(self.cur(q), ["j1 0 o a2"])
        rows = [json.loads(l) for l in Path(self.w.p.usage).read_text().splitlines() if json.loads(l)["name"] == "j1"]
        self.assertEqual([(r["rc"], r["requeued"], r["fenced"], r["attempt"]) for r in rows], [(None, True, True, 1)])
        self.assertEqual([e for e in self.events("done") if e.get("name") == "j1"], [])

    def test_failure_messages_wait_for_commit(self):
        # 契约：结果消息（失败、已记 .failed）与成组结果都在提交之后。提交前一刻被收回的不记“失败”，只记作废那条；
        # 锁不上留到下一轮的，补写标记时才记一次“失败”
        q = self.shared(["j1|exit 3   # gpus=0", "j2|exit 3   # gpus=0"], par=2)
        self.tick(self.w)
        js = {j["name"]: (k, j) for k, j in self.w.running.items()}
        for _, j in js.values():
            self.wait_gone(j["pid"])
        keep = [l for l in Path(q["state"], "current").read_text().splitlines() if l.startswith("j2 ")]
        Path(q["state"], "current").write_text("".join(l + "\n" for l in ["j1 0 %s o a2" % self.m.now_str()] + keep))
        with mock.patch.object(self.m.queue, "holds", return_value=True):
            self.w.finish(js["j1"][0])
        self.assertTrue(js["j1"][1]["fenced"])
        self.assertFalse(Path(q["state"], "j1.failed").exists())
        self.assertEqual([e for e in self.events("failed") if e.get("name") == "j1"], [])
        self.assertTrue(any("作废" in e["msg"] for e in self.events("interrupt") if e.get("name") == "j1"))
        real = self.m.queue.settle
        with mock.patch.object(self.m.queue, "settle", side_effect=OSError(37, "No locks available")):
            self.w.finish(js["j2"][0])
        self.assertEqual([e for e in self.events("failed") if e.get("name") == "j2"], [])   # 还没提交：不说“失败”
        with mock.patch.object(self.m.queue, "settle", side_effect=real):
            self.tick(self.w)
        self.assertTrue(Path(q["state"], "j2.failed").exists())
        self.assertEqual(len([e for e in self.events("failed") if e.get("name") == "j2"]), 1)

    def test_verify_on_adopt_tells_gang_peers(self):
        # 接管时记待核验的一格（结果未知、不自动重跑）：同伴按它停下重排，同整条清单记中断时一样
        q = self.shared(["j1|sleep 30   # gpus=0 gang=g:2"])
        Path(q["state"], "current").write_text("j1 %d %s t a1\n" % (dead_pid(), self.m.now_str()))
        Path(q["state"], "attempts.json").write_text('{"j1": 1}')
        w = self.hosts.worker("t")
        w.adopt(w.registry()[0], self.m.read_current(q["state"])[0])
        self.assertTrue(Path(q["state"], "j1.verify").exists())
        self.assertEqual([(e["name"], e["state"]) for e in w.gang_ends], [("j1", "stop")])

    def test_gang_doom_on_shared_row_checks_claim_in_lock(self):
        # 成组的同伴失败了、这一行还在本机队首等着（没认领过，fail_unstarted 没有 attempt）：共享清单要在清单锁内核对这一行
        # 此刻没被别的主机认领、也没标完才记 .failed；已被 o 认领的不记，只按停下算
        q = dict(self.shared(["j1|true   # gpus=0 gang=g:2", "j2|true   # gpus=0"]), shared="a100", par=2)
        Path(q["state"], "current").write_text("j1 0 %s o a1\n" % self.m.now_str())
        self.w.fail_unstarted(q, {"name": "j1", "cmd": "true", "gang": "g", "gn": 2}, "同组的 x 开跑后失败了")
        self.assertFalse(Path(q["state"], "j1.failed").exists())
        self.assertEqual([e for e in self.events("failed") if e.get("name") == "j1"], [])
        self.assertEqual([(e["name"], e["state"]) for e in self.w.gang_ends], [("j1", "stop")])
        rec = [json.loads(l) for l in Path(self.w.p.usage).read_text().splitlines()][-1]
        self.assertEqual((rec["name"], rec["rc"], rec["requeued"]), ("j1", None, True))
        Path(q["state"], "j2.done").write_text("")                                   # 已标完的不改记失败
        self.w.fail_unstarted(q, {"name": "j2", "cmd": "true"}, "同组的 x 开跑后失败了")
        self.assertFalse(Path(q["state"], "j2.failed").exists())
        Path(q["state"], "current").unlink()                                         # 没人认领、没标完：在清单锁内记 .failed
        locked, real_lock = [], self.m.queue.list_lock

        def spy(qq, **kw):
            locked.append(qq["jobs_path"])
            return real_lock(qq, **kw)
        with mock.patch.object(self.m.queue, "list_lock", side_effect=spy):
            self.w.fail_unstarted(q, {"name": "j1", "cmd": "true", "gang": "g", "gn": 2}, "同组的 x 开跑后失败了")
        self.assertEqual(locked, [q["jobs_path"]])
        self.assertTrue(Path(q["state"], "j1.failed").exists())
        self.assertEqual(len([e for e in self.events("failed") if e.get("name") == "j1"]), 1)

    # ---- F 类：锁内事务与结果提交不把“读不了”当成“没有”（共享盘一时出错，#581 PR2 第 4 轮审查）----
    def test_claim_refuses_when_attempts_unreadable_or_corrupt(self):
        q = dict(self.shared(["j1|true"]), shared="a100", par=1)
        M = self.m
        self.assertEqual(M.claim(q, "j1", "t", time.time())[0], 1)
        Path(q["state"], "current").unlink()                                         # queue retry --force 收回
        af = Path(q["state"], "attempts.json")
        with read_eio("attempts.json"):
            att, why = M.claim(q, "j1", "t", time.time())
        self.assertIsNone(att)
        self.assertIn("读不了", why)
        self.assertEqual(json.loads(af.read_text()), {"j1": 1})                     # 不从 1 重数、不覆盖
        self.assertEqual(self.cur(q), [])
        for bad in ("{", "[]", '{"j1": "x"}'):
            af.write_text(bad)
            att, why = M.claim(q, "j1", "t", time.time())
            self.assertIsNone(att, bad)
            self.assertIn("写坏了", why)
            self.assertEqual(af.read_text(), bad)
        af.write_text('{"j1": 1}')
        self.assertEqual(M.claim(q, "j1", "t", time.time())[0], 2)

    def test_settle_gone_waits_when_rc_unreadable(self):
        q = self.shared(["j1|true   # gpus=0"])
        Path(q["state"], "current").write_text("j1 %d %s o a1\n" % (dead_pid(), self.m.now_str()))
        Path(q["state"], "j1.a1.rc").write_text("0")
        sq = dict(q, shared="a100")
        c = self.m.read_current(q["state"])[0]
        with read_eio("j1.a1.rc"):
            self.w.settle_gone(sq, c)
        self.assertEqual(sorted(p.name for p in Path(q["state"]).glob("j1.*")), ["j1.a1.rc"])   # 不记待核验，这一行留着
        self.assertEqual(self.cur(q), ["j1 %d o a1" % c[1]])
        self.w.settle_gone(sq, c)
        self.assertTrue(Path(q["state"], "j1.done").exists())

    def test_proxy_usage_read_failure_defers_settle(self):
        # 原主机的用量文件一时读不了：不知道它记没记过这一格，这一轮不代收（不重复补、也不漏补）
        q = self.shared(["j1|true   # gpus=0"])
        t0 = time.time() - 60
        Path(q["state"], "current").write_text("j1 %d %s o a1\n" % (dead_pid(), self.m.now_str(t0)))
        Path(q["state"], "j1.a1.rc").write_text("0")
        self.hosts.usage("o", [{"project": "pa", "name": "j1", "root": q["root"], "queue": "jobs/q.txt", "attempt": 1, "t0": round(t0), "rc": "0"}])
        sq = dict(q, shared="a100")
        c = self.m.read_current(q["state"])[0]
        uf = self.hosts.home / "hosts" / "o" / "usage.jsonl"
        with read_eio(os.sep + "o" + os.sep + "usage.jsonl"):
            self.w.settle_gone(sq, c)
        self.assertFalse(Path(q["state"], "j1.done").exists())
        self.assertEqual(len(uf.read_text().splitlines()), 1)
        self.w.settle_gone(sq, c)
        self.assertTrue(Path(q["state"], "j1.done").exists())
        self.assertEqual(len(uf.read_text().splitlines()), 1)                        # 那台记过：不补

    def test_finish_waits_when_rc_unreadable(self):
        q = self.shared(["j1|true   # gpus=0"])
        self.tick(self.w)
        (k, j), = self.w.running.items()
        self.wait_gone(j["pid"])
        with read_eio("j1.a1.rc"):
            self.w.finish(k)
        self.assertIn(k, self.w.running)                                             # 留到下一轮，不当成没有退出码记失败
        self.assertEqual([p.name for p in Path(q["state"]).glob("j1.*") if not p.name.endswith(".rc")], [])
        usage = Path(self.w.p.usage)
        self.assertEqual([l for l in (usage.read_text().splitlines() if usage.exists() else []) if json.loads(l)["name"] == "j1"], [])
        self.w.finish(k)
        self.assertTrue(Path(q["state"], "j1.done").exists())

    def test_adopt_waits_when_rc_unreadable(self):
        q = self.shared(["j1|true   # gpus=0"])
        Path(q["state"], "current").write_text("j1 %d %s t a1\n" % (dead_pid(), self.m.now_str()))
        Path(q["state"], "attempts.json").write_text('{"j1": 1}')
        Path(q["state"], "j1.a1.rc").write_text("0")
        w = self.hosts.worker("t")
        sq, cur = w.registry()[0], self.m.read_current(q["state"])[0]
        with read_eio("j1.a1.rc"):
            w.adopt(sq, cur)
        self.assertEqual(sorted(p.name for p in Path(q["state"]).glob("j1.*")), ["j1.a1.rc"])   # 不记失败、不记待核验
        self.assertEqual(w.running, {})
        w.adopt(sq, cur)
        self.assertTrue(Path(q["state"], "j1.done").exists())

    def test_unstarted_failure_commits_without_isdir(self):
        # 共享清单的一格记失败不靠 isdir（一时读不了会当成状态目录不在、什么都不记）：锁内提交自己核
        q = dict(self.shared(["j1|true"]), shared="a100", par=1)
        att, _ = self.m.claim(q, "j1", "t", time.time())
        real = os.path.isdir
        with mock.patch("os.path.isdir", side_effect=lambda p: False if os.path.normpath(p) == os.path.normpath(q["state"]) else real(p)):
            self.w.fail_unstarted(q, {"name": "j1", "attempt": att, "cmd": "true"}, "起不来")
        self.assertTrue(Path(q["state"], "j1.failed").exists())
        self.assertEqual(self.cur(q), [])

    def test_settle_keeps_rc_until_row_removed(self):
        # 提交点是删行：写下 .done 之后删行写不下（共享盘 EIO），本次退出码要留着；worker 重启（延期缓存没了）接管时按它再提交一次，
        # 不当成没留退出码记待核验，结果记录也不丢
        q = self.shared(["j1|true   # gpus=0"])
        self.tick(self.w)
        (k, j), = self.w.running.items()
        self.wait_gone(j["pid"])
        real, n = self.m.queue._put_cur, []

        def flaky(st, lines):
            n.append(1)
            if len(n) == 1:
                raise OSError(5, "Input/output error")
            return real(st, lines)
        with mock.patch.object(self.m.queue, "_put_cur", side_effect=flaky):
            self.w.finish(k)
        self.assertEqual(len(self.w.unsettled), 1)
        self.assertTrue(Path(q["state"], "j1.a1.rc").exists())
        self.assertEqual([l.split()[0] for l in self.cur(q)], ["j1"])
        w2 = self.hosts.worker("t")
        self.tick(w2)
        self.assertEqual(sorted(p.name for p in Path(q["state"]).glob("j1.*")), ["j1.done"])
        self.assertEqual(self.cur(q), [])
        rows = [json.loads(l) for l in Path(w2.p.usage).read_text().splitlines() if json.loads(l)["name"] == "j1"]
        self.assertEqual([(r["rc"], r["requeued"], r["attempt"]) for r in rows], [("0", False, 1)])

    def test_claim_lock_failure_does_not_start(self):
        q = self.shared(["j1|sleep 30   # gpus=0"])
        with mock.patch.object(self.m.osutil, "lock_file", side_effect=OSError(37, "No locks available")):
            st = self.tick(self.w)
        self.assertEqual(self.w.running, {})
        self.assertEqual(self.cur(q), [])
        self.assertIn("清单锁不上", st["waiting"][0]["why"])

    def test_consumes_only_own_pool(self):
        self.shared(["j1|true"])
        self.assertEqual([q.get("shared") for q in self.w.registry()], ["a100"])
        for sched in ({}, {"pool": "h100"}, {"pool": "a100", "standalone": True}):
            Path(self.w.p.sched).write_text(json.dumps(sched))
            self.assertEqual(self.w.registry(), [], sched)

    def pool_mode(self, mode):
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", out):
            rc = self.m.main(["pool-mode", mode, "--host", "pool:a100"])
        return rc, json.loads(out.getvalue().strip().splitlines()[-1])

    def test_pool_mode_round_trip_keeps_running_rows(self):
        qa, qb, qc, qd, qe = self.hosts.queues({n: [n + "1|true"] for n in "abcde"})
        hd = self.hosts.home / "hosts"

        def reg(host, q, **kw):
            d = hd / host / "queues"
            d.mkdir(parents=True, exist_ok=True)
            (d / (self.m.qslug(q["root"], "jobs/q.txt") + ".json")).write_text(json.dumps(dict({"root": q["root"], "jobs": "jobs/q.txt", "project": q["project"]}, **kw)))
        reg("pool:a100", qa)                                                         # 池待放
        reg("t", qb, pool="a100")                                                    # 已落到 t，t 正跑着 b1（升级过的 worker）
        reg("o", qc, pool="a100")                                                    # 已落到 o，o 的 worker 还是旧版
        reg("t", qd)                                                                 # t 自己的清单不归池
        reg("g", qe, pool="a100")                                                    # 已落到 g，g 升级过、但现在借用中（不消费本池共享清单）
        for q in (qb, qc, qe):
            os.makedirs(q["state"])
        cur_b = "b1 %d %s t\n" % (dead_pid(), self.m.now_str())
        Path(qb["state"], "current").write_text(cur_b)
        Path(qc["state"], "current").write_text("c1 %d %s o\n" % (dead_pid(), self.m.now_str()))
        Path(qe["state"], "current").write_text("e1 %d %s g\n" % (dead_pid(), self.m.now_str()))
        self.hosts.status("t", caps=["shq1"], shared_pools=["a100"])
        self.hosts.status("o")
        self.hosts.status("g", caps=["shq1"], shared_pools=[])
        rc, res = self.pool_mode("shared")
        self.assertEqual(rc, 0)
        self.assertEqual(sorted(m["project"] for m in res["moved"]), ["a", "b"])
        why = {s["project"]: s["why"] for s in res["skipped"]}
        self.assertEqual(sorted(why), ["c", "e"])
        self.assertIn("主机 o worker 还没升级", why["c"])
        self.assertIn("主机 g 不会读这条共享清单", why["e"])                      # 读不到共享登记：收尾时会不加锁改 current
        self.assertEqual(Path(qb["state"], "current").read_text(), cur_b)            # 在跑的行不停、不迁
        self.assertEqual(len(list((hd / "pool:a100" / "shared").glob("*.json"))), 2)
        self.assertEqual(len(list((hd / "t" / "queues").glob("*.json"))), 1)         # 只剩 t 自己的 d
        self.assertEqual(len(list((hd / "g" / "queues").glob("*.json"))), 1)         # g 那条先不搬
        self.assertEqual(self.pool_mode("shared")[1]["moved"], [])                   # 幂等
        rc, res = self.pool_mode("whole")                                            # 关回整条：共享登记搬回池待放目录
        self.assertEqual(sorted(m["project"] for m in res["moved"]), ["a", "b"])
        self.assertEqual(list((hd / "pool:a100" / "shared").glob("*.json")), [])
        self.assertEqual(len(list((hd / "pool:a100" / "queues").glob("*.json"))), 2)
        self.assertEqual(Path(qb["state"], "current").read_text(), cur_b)

    def test_pool_mode_skips_when_current_unreadable(self):
        # current 读不了（不是没有）：在跑行在哪几台说不准，这条先不搬
        q, = self.hosts.queues({"a": ["a1|true"]})
        d = self.hosts.home / "hosts" / "o" / "queues"
        d.mkdir(parents=True, exist_ok=True)
        (d / (self.m.qslug(q["root"], "jobs/q.txt") + ".json")).write_text(json.dumps({"root": q["root"], "jobs": "jobs/q.txt", "project": q["project"], "pool": "a100"}))
        os.makedirs(q["state"])
        Path(q["state"], "current").write_text("a1 %d %s o\n" % (dead_pid(), self.m.now_str()))
        self.hosts.status("o", caps=["shq1"], shared_pools=["a100"])
        with read_eio(os.sep + "current"):
            rc, res = self.pool_mode("shared")
        self.assertEqual(res["moved"], [])
        self.assertIn("current 读不了", res["skipped"][0]["why"])
        self.assertEqual(res["skipped"][0]["kind"], "state")
        # 真实上游：这份摘要经看板对账写进池卡（池成员都看得到）：只写归类后的原因，不带原文里的清单路径与系统报错
        from labmon import pool as PL
        pcfg = {"host_id": "pool:a100", "label": "池", "shared": True, "active_hosts": ["o"]}
        whole = [{"host": "o", "queues": [{"root": q["root"], "jobs": "jobs/q.txt", "project": q["project"], "pool": "a100"}]}]
        by = {"o": {"id": "o", "worker_up": True, "status": {"t": 1, "caps": ["shq1"], "shared_pools": ["a100"]}}}
        m, _ = PL._mode_step("a100", pcfg, whole, by, 1000.0, can_act=True, mode_at={}, mode_fn=lambda pc, w: res)
        self.assertEqual(m["why"], "1 条清单这次先不搬：清单的状态目录读不了")
        self.assertNotIn(q["root"], m["why"])
        self.assertEqual(self.pool_mode("shared")[1]["moved"][0]["project"], q["project"])

    def test_pool_mode_checks_owner_host(self):
        # 落到 o 的池清单此刻没有在跑的行（current 空），但 o 的 worker 还是旧版：转换那一刻 o 可能正按整条的办法放新的一行，先不搬；
        # 落到已归还主机 r 上的不等它
        qa, qb = self.hosts.queues({n: [n + "1|true"] for n in "ab"})
        hd = self.hosts.home / "hosts"
        for host, q in (("o", qa), ("r", qb)):
            d = hd / host / "queues"
            d.mkdir(parents=True, exist_ok=True)
            (d / (self.m.qslug(q["root"], "jobs/q.txt") + ".json")).write_text(json.dumps({"root": q["root"], "jobs": "jobs/q.txt", "project": q["project"], "pool": "a100"}))
        self.hosts.status("o")
        Path(self.w.p.returned).write_text(json.dumps({"hosts": ["r"]}))
        rc, res = self.pool_mode("shared")
        self.assertEqual([m["project"] for m in res["moved"]], ["b"])
        self.assertEqual([(s["project"], s["why"]) for s in res["skipped"]], [("a", "主机 o worker 还没升级（状态里没有 shq1）")])


class SharedBacklogTest(UnitBase):
    """算力池共享清单的推演与负载（#581 PR3）：还没认领的行全池只由一台积压推演机推一次，别的成员只推自己认领的；
    全池 par 按别处认领着的行的预计结束占着；所在主机失联的认领行冻结着照样算“还会跑”（依赖不报找不到）；按主机算的负载不算积压。"""

    def setUp(self):
        UnitBase.setUp(self)
        self.o = self.hosts.worker("o")
        for w in (self.w, self.o):
            Path(w.p.sched).write_text(json.dumps({"pool": "a100", "claim": [{"pool": "a100", "projects": None}]}))

    shared = SharedClaimTest.shared
    tick = SharedClaimTest.tick

    def rows(self, n=5):
        return ["j%d|sleep 30   # gpus=0 est_min=10" % i for i in range(1, n + 1)]

    def plan_rows(self, st):
        return {j["name"]: j for ln in st["plan"]["lanes"] for j in ln["jobs"]}

    def events(self, kind=None):
        f = Path(self.w.p.events)
        rows = [json.loads(l) for l in f.read_text().splitlines()] if f.exists() else []
        return [e for e in rows if kind is None or e.get("kind") == kind]

    def both(self):
        """o 先认领 j1、j2（全池 par=2 已满），再互相读一轮对方上一轮报的“下一行最早何时能起”。"""
        so = self.tick(self.o)
        self.assertEqual(sorted(j["name"] for j in self.o.running.values()), ["j1", "j2"])
        for _ in range(2):
            self.w.peer_t = self.o.peer_t = 0
            st = self.tick(self.w)
            self.o.plan_key = None
            so = self.tick(self.o)
        return st, so

    def test_backlog_forecast_once_with_pool_par(self):
        self.shared(self.rows(), par=2)
        st, so = self.both()
        S = {"t": st, "o": so}
        fc = [h for h, x in S.items() if x["shared_lists"][0]["fc"]]
        self.assertEqual(len(fc), 1)                                                 # 只有一台推积压（同时刻按主机 id：o）
        self.assertTrue(all(x["shared_lists"][0]["next"] for x in S.values()))
        F, N = S[fc[0]], S["t" if fc == ["o"] else "o"]
        self.assertEqual(sorted(n for n, j in self.plan_rows(F).items() if not j.get("run")), ["j3", "j4", "j5"])   # 积压只在推演机的推演里
        self.assertFalse([n for n, j in self.plan_rows(N).items() if not j.get("run")])
        self.assertEqual(sorted(self.plan_rows(so)), (["j1", "j2"] if fc == ["t"] else ["j1", "j2", "j3", "j4", "j5"]))
        self.assertEqual({ln.get("shared") for x in S.values() for ln in x["plan"]["lanes"]}, {"a100"})
        self.assertEqual([ln["jobs"] for ln in st["todo"]], [["j3", "j4", "j5"]])    # 两台的 todo 都列着同一份积压
        self.assertEqual([ln["jobs"] for ln in so["todo"]], [["j1", "j2", "j3", "j4", "j5"]])
        # t 推积压时（换成 t）：全池 par 按 o 那两行在 o 推演里的预计结束占着，它们跑完前 t 不排积压
        po = self.plan_rows(so)
        with mock.patch.object(self.m.pure, "backlog_host", return_value="t"):
            self.w.plan_key = None
            st = self.tick(self.w)
        pt = self.plan_rows(st)
        self.assertTrue(st["shared_lists"][0]["fc"])
        self.assertEqual(sorted(n for n, j in pt.items() if not j.get("run")), ["j3", "j4", "j5"])
        self.assertGreaterEqual(pt["j3"]["t0"], min(po["j1"]["t1"], po["j2"]["t1"]) - 61)
        # 按主机算的负载不算积压：t 没有在跑的就是空闲，o 只算它在跑的两行
        self.assertEqual(self.m.other_load(st, None), {"running": 0, "queued": 0, "until": None})
        self.assertEqual(self.m.other_load(so, None)["queued"], 0)
        from labmon import overview as OV
        hosts = [{"id": "t", "status": st}, {"id": "o", "status": so}]
        occ = OV.occupancy(hosts, [], time.time() - 60)
        self.assertEqual(occ["t"], [])                                               # 主机页只画本机在跑的，积压不画在推演机上
        self.assertEqual(sorted(r["n"] for r in occ["o"]), ["j1", "j2"])

    def test_paused_shared_list_backlog_not_forecast(self):
        # 共享清单暂停着（状态目录的 paused）：没有放行请求，推演也不排它的积压（不给全局完工与依赖一个不会发生的时刻）；在跑的照推
        q = self.shared(self.rows(), par=2)
        st, so = self.both()
        Path(q["state"], "paused").write_text("")
        for w in (self.w, self.o):
            w.plan_key = None
            w.peer_t = 0
        st, so = self.tick(self.w), self.tick(self.o)
        for x in (st, so):
            self.assertFalse([n for n, j in self.plan_rows(x).items() if not j.get("run")], x["plan"])
            self.assertIsNone(x["shared_lists"][0]["next"])
        self.assertEqual(sorted(n for n, j in self.plan_rows(so).items() if j.get("run")), ["j1", "j2"])

    def rounds(self, n=2, fc=None):
        """两台各再走 n 轮（每轮先互相读对方上一轮的状态）；fc 给了就把积压推演机钉成那台。"""
        ctx = mock.patch.object(self.m.pure, "backlog_host", return_value=fc) if fc else contextlib.nullcontext()
        with ctx:
            for _ in range(n):
                for w in (self.w, self.o):
                    w.peer_t, w.plan_key = 0, None
                st, so = self.tick(self.w), self.tick(self.o)
        return st, so

    def test_lasting_holds_block_backlog_without_request(self):
        # o 占满全池 par=2，t 一行没在跑、也就没出放行请求：挡放的持久临时指令照样挡住 t 推积压（同出了请求的车道一个口径），
        # 挡住的那台不领（take 为假）、不报 next，积压推演机换到没挡住的那台（Codex 复审 P2：以前要本机有在跑的行才查）
        q = self.shared(self.rows(), par=2)
        self.both()
        for w in (self.w, self.o):                                                   # 项目 pa 两台都暂停
            Path(w.p.overrides).write_text(json.dumps([{"kind": "pause", "target": "pa"}]))
        st, so = self.rounds(fc="t")
        for x in (st, so):
            self.assertFalse([n for n, j in self.plan_rows(x).items() if not j.get("run")], x["plan"])
            self.assertIsNone(x["shared_lists"][0]["next"])
        self.assertEqual(sorted(n for n, j in self.plan_rows(so).items() if j.get("run")), ["j1", "j2"])
        # 全池 par 调到 3：o 这一轮出了 j3 的请求、被暂停挡住（车道进 held）；o 在跑的两行在推演里照样带着清单与 shared，别的主机与项目页认得出
        lf = Path(q["root"], "jobs/q.txt")
        lf.write_text(lf.read_text().replace("par=2", "par=3"))
        st, so = self.rounds(fc="t")
        self.assertTrue(any(w.get("held") == "pause" for w in so["waiting"]), so["waiting"])
        ln, = [ln for ln in so["plan"]["lanes"] if any(j["name"] == "j1" for j in ln["jobs"])]
        self.assertEqual((ln["root"], ln["queue"], ln.get("shared")), (q["root"], "jobs/q.txt", "a100"))
        self.assertFalse([n for n, j in self.plan_rows(st).items() if not j.get("run")], st["plan"])
        lf.write_text(lf.read_text().replace("par=3", "par=2"))
        Path(self.o.p.overrides).write_text("[]")                                     # 只剩 t drain：t 不领（take 为假、不报 next），积压换到 o 推
        Path(self.w.p.overrides).write_text(json.dumps([{"kind": "drain"}]))
        st, so = self.rounds(fc="t")
        self.assertEqual([(x["take"], x["next"]) for x in st["shared_lists"]], [(False, None)])
        self.assertTrue(so["shared_lists"][0]["take"])
        # 钉成 t 推时（#671 PR2：推演机按池选，本机被挡住的清单照样推）：积压只派给领它的 o，o 的两行跑完才轮到
        pt, po = self.plan_rows(st), self.plan_rows(so)
        self.assertEqual(sorted(n for n, j in pt.items() if not j.get("run")), ["j3", "j4", "j5"])
        self.assertGreaterEqual(pt["j3"]["t0"], min(po["j1"]["t1"], po["j2"]["t1"]) - 61)
        st, so = self.rounds()
        self.assertEqual((st["shared_lists"][0]["fc"], so["shared_lists"][0]["fc"]), (False, True))
        self.assertEqual(sorted(n for n, j in self.plan_rows(so).items() if not j.get("run")), ["j3", "j4", "j5"])

    def test_outside_host_gets_no_shared_offers(self):
        # 共享清单的行不再出挪法（#671）：池外主机 x 不从积压推演机或认领着长任务的主机那里拿共享清单的候选行；
        # 借来的主机要领，由看板写进 claim 逐行认领（tests/worker/test_borrow_claim.py）
        q = self.shared(["j1|sleep 30   # gpus=0 est_min=200", "j2|sleep 30   # gpus=0 est_min=40", "j3|sleep 30   # gpus=0 est_min=40"], par=2)
        self.both()
        st, so = self.rounds(fc="t")
        self.assertTrue(st["shared_lists"][0]["fc"])
        x = self.hosts.worker("x")
        x.peer_t = 0
        sx = self.tick(x)
        self.assertFalse([j for o in sx.get("offers") or [] for j in o.get("jobs") or [] if j.get("root") == q["root"]])
        for h, s in (("t", st), ("o", so)):
            self.assertEqual(x.proj_lanes(h, s["todo"], s["plan"], {}, include_pool=True), [])

    def test_verify_rows_not_offered_nor_block_batch_end(self):
        # 待核验的行（.verify）：依赖照样按还会跑认（todo 列着），但推演不排它（项目方重试前不会跑）。独立审计 N3：以前 proj_lanes 在推演里找不到它，
        # 整条车道判成“不知何时跑完”，池外主机对整个项目都出不了挪法建议；它还会进候选，挪时剪源被拒（409）
        q = self.shared(["j1|sleep 30   # gpus=0 est_min=200", "j2|sleep 30   # gpus=0 est_min=40", "jv|sleep 30   # gpus=0 est_min=40",
                         "j3|sleep 30   # gpus=0 est_min=40", "j4|sleep 30   # gpus=0 est_min=40"], par=2)
        Path(q["state"], "jv.verify").write_text(json.dumps({"attempt": 1, "host": "o", "why": "进程已不在"}))
        self.both()
        st, so = self.rounds(fc="t")
        ln, = st["todo"]
        self.assertIn("jv", ln["jobs"])                                               # 依赖按还会跑认
        self.assertEqual(ln.get("verify"), ["jv"])
        self.assertNotIn("jv", self.plan_rows(st))
        from labmon import pool as PO
        hosts = [{"id": "t", "status": st}, {"id": "o", "status": so}]
        pc = {"hosts": ["t", "o"]}
        self.assertEqual(PO._shared_stats("a100", pc, {h["id"]: h for h in hosts})["backlog"], 2)

    def test_outside_after_shared_backlog_row_uses_backlog_host_plan(self):
        # 池外主机 x 的行 after= 共享清单还没认领的行 j5：预计何时满足取积压推演机（t）plan 里的那一条。独立审计 N4：以前按 dep_where
        # （todo 里列着 j5、状态最新的那台）取，选到不推积压的 o 时它的 plan 里没有 j5，x 的推演在“能排 / 排不上”之间来回变
        self.shared(self.rows(), par=2)
        self.both()
        x = self.hosts.worker("x")
        self.hosts.queues({"sx": ["s1|sleep 1   # gpus=0 est_min=5 after=j5"]}, "pa")
        self.hosts.register("x", "sx", "pa")
        seen = []
        for newer in ("o", "t"):                                                     # 依次让 o、t 的状态更新（dep_where 选到哪台都一样）
            st, so = self.rounds(fc="t")
            if newer == "t":
                with mock.patch.object(self.m.pure, "backlog_host", return_value="t"):
                    self.w.peer_t, self.w.plan_key = 0, None
                    st = self.tick(self.w)
            self.assertTrue(st["shared_lists"][0]["fc"])
            x.peer_t, x.plan_key = 0, None
            sx = self.tick(x)
            self.assertEqual(x.dep_where[("pa", "j5")][0], newer)
            pl = self.plan_rows(sx).get("s1")
            self.assertIsNotNone(pl, sx["plan"])
            self.assertGreaterEqual(pl["t0"], self.plan_rows(st)["j5"]["t1"] - 61)
            seen.append(newer)
        self.assertEqual(seen, ["o", "t"])

    def test_project_lane_merges_pool_plans(self):
        # 真实上游：两台 worker 真 tick 写的状态（工作台快照 hosts）+ 真探针读的共享清单 → collect.lanes_cfg / build。
        # 项目页一条逻辑车道：在跑的行带认领它的主机、取那台推演的时刻，积压取积压推演机的；待核验的行告警给实验会话，冻结的标出来
        from labmon import collect as C
        from labmon.config import load
        q = self.shared(self.rows(4) + ["jv|true   # gpus=0 est_min=1"], par=2)
        Path(q["state"], "jv.verify").write_text(json.dumps({"attempt": 1, "host": "o", "why": "进程已不在"}))
        st, so = self.both()
        out, now = self.d / "out", time.time()
        (self.d / "hosts.toml").write_text(
            "".join(f'[[hosts]]\nid = "{h}"\nssh = "fake-{h}"\nworker_home = "{self.hosts.home}"\nshare_host = true\n\n' for h in ("t", "o"))
            + '[pools.a100]\nhosts = ["t", "o"]\nmembers = ["*"]\nshared = true\n')
        mt = self.d / "monitor.toml"
        mt.write_text(f'id = "pa"\nout_dir = "{out}"\n')
        gs = {"hosts": [{"id": "t", "worker_up": True, "status": st}, {"id": "o", "worker_up": True, "status": so}],
              "regs": [{"host": "pool:a100", "queues": [{"root": q["root"], "jobs": "jobs/q.txt", "project": "pa", "pool": "a100", "shared": "a100"}]}]}
        env = {"LABMON_HOSTS": str(self.d / "hosts.toml"), "LABMON_STATE": str(self.d / "state")}
        with mock.patch.dict(os.environ, env):
            cfg = C.lanes_cfg(load(mt), gs, out / ".labmon", now)
            lq, = [x for x in cfg["queues"] if x["host"] == "pool:a100"]
            self.assertEqual(lq.get("reg_shared"), "a100")
            rv = lq["read_via"]
            raw = P.queue_gpu_queue({"root": q["root"], "jobs": "jobs/q.txt", "me": rv})
            probes = {h["id"]: ({"t": now, "queues": {lq["id"]: raw} if h["id"] == rv else {}}, None) for h in cfg["hosts"] if not h.get("pool")}
            probes.update({h["id"]: (None, C.POOL_LABEL) for h in cfg["hosts"] if h.get("pool")})   # 同 collect.collect
            snap = C.build(cfg, probes, out, glob_snap=gs)
        ln, = [x for x in snap["lanes"] if x["id"] == lq["id"]]
        self.assertEqual((ln["shared"], ln["par"]), ("a100", 2))
        js = {j["id"]: j for j in snap["jobs"] if j.get("lane") == lq["id"]}
        self.assertEqual({n: (j["status"], j.get("host")) for n, j in js.items() if j["status"] == "running"}, {"j1": ("running", "o"), "j2": ("running", "o")})
        self.assertTrue(js["jv"].get("verify"))
        self.assertIsNone(js["jv"].get("plan_start_ts"))                              # 待核验的不排
        fc = so if so["shared_lists"][0]["fc"] else st
        pl = {j["name"]: j for l in fc["plan"]["lanes"] for j in l["jobs"]}
        self.assertAlmostEqual(js["j3"]["plan_start_ts"], max(pl["j3"]["t0"], now), delta=2)   # 取积压推演机推的，不按单机串行再接
        self.assertTrue(any(a["key"].startswith("verify:pa:") and "labmon queue retry" in a["msg"] for a in snap["alerts"]), snap["alerts"])
        self.assertFalse(any(j.get("frozen") for j in js.values()))
        from labmon import pool as PO, state as ST
        # 冻结与 queue retry --force 同一门槛（pool.frozen_claim，独立审计 N5）：o 的 worker 刚不在一会儿、探针一轮出错、刚出池都不冻结，
        # 失联满 10 分钟（pool.json 的 down_state）才冻结；看板标了归还的由池内各台代收，也不冻结
        def frozen(**kw):
            with mock.patch.dict(os.environ, env):
                if "down" in kw:
                    ST.save_json(PO.state_file(), {"down_state": {"o": {"fails": 12, "down": "失联满 10 分钟"}} if kw["down"] else {}})
                snap = C.build(cfg, probes, out, glob_snap=gs)
            return sorted(j["id"] for j in snap["jobs"] if j.get("lane") == lq["id"] and j.get("frozen"))
        gs["hosts"][1]["worker_up"] = False
        self.assertEqual(frozen(), [])
        gs["hosts"][1].update(worker_up=True, error="探针超时", status=dict(so, shared_pools=[]))
        self.assertEqual(frozen(), [])
        self.assertEqual(frozen(down=True), ["j1", "j2"])
        with mock.patch.dict(os.environ, env):
            self.assertNotIn("o", PO.live_hosts())                                   # 页面标冻结的，--force 就收得回
        ht = self.d / "hosts.toml"
        ht.write_text(ht.read_text().replace('id = "o"\n', 'id = "o"\nreturned = "2026-12-01 10:00"\n'))
        self.assertEqual(frozen(), [])

    def test_fit_list_recognizes_shared_list(self):
        # labmon worker fit … --list 认得共享登记目录里的清单（#581）：池内各台逐行认领，不用拆清单开车道
        q = self.shared(self.rows(3), par=2)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = self.m.fit_list(self.w.p, q["root"], "jobs/q.txt", None, ["t", "o"])
        self.assertEqual(rc, 0)
        self.assertIn("算力池 a100 的共享清单", out.getvalue())
        self.assertIn("par=2", out.getvalue())
        self.assertEqual([(h, x.get("shared")) for h, x, _ in self.m.known_lists(self.w.p)], [("pool:a100", "a100")])

    def test_backlog_host_choice_and_hysteresis(self):
        bh = self.m.backlog_host
        self.assertIsNone(bh({}, 600))
        self.assertEqual(bh({"a": (100, False), "b": (50, False)}, 600), "b")       # 最早能起的
        self.assertEqual(bh({"a": (100, False), "b": (100, False)}, 600), "a")      # 同时刻按主机 id
        self.assertEqual(bh({"a": (100, True), "b": (50, False)}, 600), "a")        # 现任只晚不到 10 分钟：不换（滞回）
        self.assertEqual(bh({"a": (1000, True), "b": (50, False)}, 600), "b")       # 晚过滞回：换
        self.assertEqual(bh({"a": (100, True), "b": (100, True)}, 600), "a")        # 短暂两台都说自己推：收敛到一台
        self.assertEqual(bh({"a": (None, True), "b": (50, False)}, 600), "b")       # 现任推不出何时能起：换
        self.assertEqual(bh({"a": (None, False), "b": (None, False)}, 600), "a")    # 都说不出：按主机 id 定一台，免得没人推

    def test_frozen_claim_still_counts_for_deps(self):
        # o 认领着 j1 后失联（状态没有、看板没说归还）：那一行冻结，t 的 todo 照样列着它（frozen），j2 的 after=j1 按还会跑等，不报找不到
        q = self.shared(["j1|sleep 30   # gpus=0 est_min=10", "j2|true   # gpus=0 est_min=1 after=j1"], par=2)
        Path(q["state"], "current").write_text("j1 %d %s o a1\n" % (dead_pid(), self.m.now_str()))
        st = self.tick(self.w)
        self.assertEqual([(ln["jobs"], ln.get("frozen")) for ln in st["todo"]], [(["j1", "j2"], ["j1"])])
        self.assertEqual(self.w.running, {})
        why = " ".join(str(w.get("why")) for w in st["waiting"])
        self.assertNotIn("找不到", why)
        self.assertEqual([e for e in self.events() if "找不到" in (e.get("msg") or "")], [])
        self.assertEqual(self.w.proj_lanes("t", st["todo"], st["plan"], {}, include_pool=True), [])   # 共享清单不出挪法（#671）

    def test_shared_lists_never_offered(self):
        # 共享清单（#581）的行由各消费者逐行认领，去处在开跑时由真放行定：同池成员、池外主机都不拿它出挪法（#671 起池外也不出，
        # 以前池外主机接没认领的行，借来的主机领了又被建议挪回池里，来回挪）
        q = self.shared(self.rows(), par=2)
        st, so = self.both()
        run = {(q["root"], "jobs/q.txt"): {"j1", "j2"}}
        x = self.hosts.worker("x")
        for w in (self.w, x):
            self.assertEqual(w.proj_lanes("o", so["todo"], so["plan"], run, include_pool=True), [])
            self.assertEqual(w.proj_lanes("t", st["todo"], st["plan"], {}, include_pool=True), [])


class SharedScaleTest(UnitBase):
    """共享模式的真实规模（#598）：4 台池主机 × 20 条共享清单 × 每条 8 行（百余行积压）、全池几千行用量历史、等满防饿死门槛的屏障。
    以前每台每轮按整份历史逐行扫（每个请求的资源估计、每个任务每种同卡并行数的时长、在跑任务的核数历史），加上屏障在推演每一步重推，
    一轮 tick 在生产上要近 5 分钟，看板 3 分钟不见新状态就当 worker 不在、反复拉起替换。现在历史按同类建一次索引，屏障的预约在只有回填时沿用。"""

    HOSTS, LISTS, ROWS, HIST = 4, 20, 8, 6000
    BORROW, GPUS = 0, "GPU-aaa:81920:81920"        # 同共享盘借来的主机几台（只领 p0、p1，约定 2 天后归还）、各台的卡（LABMON_GPUS 各台共用）

    def setUp(self):
        UnitBase.setUp(self)
        env = mock.patch.dict(os.environ, LABMON_GPUS=self.GPUS, LABMON_GPU_APPS="")
        env.start()
        self.addCleanup(env.stop)
        self.ws = [self.w] + [self.hosts.worker("h%d" % i) for i in range(1, self.HOSTS)]
        for w in self.ws:
            Path(w.p.sched).write_text(json.dumps({"pool": "a100", "claim": [{"pool": "a100", "projects": None}]}))
        for i in range(self.BORROW):                    # 借来的主机（#671）：看板写的 claim 只领借用项目，guest 与约定归还的截止同真借用
            b = self.hosts.worker("b%d" % i)
            Path(b.p.sched).write_text(json.dumps({"claim": [{"pool": "a100", "projects": ["p0", "p1"]}]}))
            Path(b.p.overrides).write_text(json.dumps([{"kind": "guest", "target": "p0,p1"},
                                                       {"kind": "deadline", "at": self.hosts.now() + 2 * 86400, "target": "borrow"}]))
            self.ws.append(b)
        sd = self.hosts.home / "hosts" / "pool:a100" / "shared"
        sd.mkdir(parents=True, exist_ok=True)
        now = time.time()
        for i in range(self.LISTS):
            n, proj = "s%02d" % i, "p%d" % (i % 5)
            lines = ["# labmon: par=%d" % (2 if i % 4 == 0 else 1)]
            lines += ["%s_j%d_s%d|sleep 30000   # vram=%d est_min=%d tag=t%d%s" % (n, k, k % 9, 14 + (i % 3) * 4, 40 + 7 * k, i % 4,
                                                                          " after=s%02d_j%d_s%d" % ((i + 1) % self.LISTS, self.ROWS - 3, (self.ROWS - 3) % 9) if k >= self.ROWS - 2 and i % 3 == 0 else "")
                      for k in range(self.ROWS)]
            q, = self.hosts.queues({n: lines}, proj)
            (sd / (self.m.qslug(q["root"], "jobs/q.txt") + ".json")).write_text(json.dumps({"root": q["root"], "jobs": "jobs/q.txt", "project": proj}))
            os.makedirs(q["state"], exist_ok=True)
        rows = []
        for i in range(self.HIST):                      # 用量历史：各清单各类都有跑过的，同卡并行 1–3 条
            li, k = i % self.LISTS, (i // self.LISTS) % self.ROWS
            t1 = now - 3600 - i * 60
            rows.append(dict(usage_row("s%02d_j%d_s%d" % (li, k, i % 9), "p%d" % (li % 5), t1 - (30 + i % 90) * 60, t1, root=str(self.d / ("s%02d" % li)),
                                       tag="t%d" % (li % 4), gpus=["GPU-aaa"], vram_peak=14000.0, ram_peak=3.0, cores_peak=1.0, conc=1 + i % 3, est_min=40 + 7 * k),
                             host="h%d" % (i % self.HOSTS)))
        for i in range(self.HOSTS):
            self.hosts.usage(self.ws[i].host, rows[i::self.HOSTS])

    def tick(self, w):
        w.peer_t = 0
        w.tick(w.registry(), True)
        return json.loads(Path(w.p.status).read_text())

    def test_pool_tick_scales(self):
        res = self.bench() if os.environ.get("LABMON_BENCH") else self.measure()
        hist = len(self.ws[0].hist)
        self.assertGreaterEqual(hist, self.HIST)
        for r, (w, st, took, sims, names, heap, _) in enumerate(res):
            wt = st["waiting"]
            if not w.host.startswith("b"):
                self.assertTrue(any((x.get("pos") or {}).get("barrier") for x in wt), w.host)   # 场景里真有屏障
                self.assertEqual(len(st["shared_lists"]), self.LISTS)
                # 在等的都是真请求（有排位或依赖）：别处认领着行、本机领不到的清单不再算一条等待（#635），以前它们凑出了 10 条以上
                self.assertGreaterEqual(len(wt), 3)
            self.assertTrue(all(x["name"] for x in wt), wt)
            self.assertLess(took, 5.0, (w.host, took))          # 本机约 0.1 秒；改前同规模要好几秒（生产上近 5 分钟）
            self.assertLess(sims, 1500, w.host)                # 推演次数（含屏障的预约）有上限
            if r >= len(self.ws):                       # 第二轮：索引已建好，同类名只为这一轮的请求与清单行算，不再按整份历史逐行算（改前每轮几十万次）
                # 积压推演机另给每条积压行按开跑时的同卡任务数取一次时长（dur_on → dur_k，同 simulate，#671 PR2）：每行常数次，不随历史长
                fc = any(x["fc"] for x in st["shared_lists"])
                self.assertLess(names, hist // 2 + (25 * self.LISTS * self.ROWS if fc else 0), (w.host, names, hist, fc))
        self.check_hints(res)
        # 积压不进各台的 simulate（#671 PR2）：改前积压推演机把百余行积压放进自己的推演（屏障在每一步预约），别的成员再另推一遍（probes），
        # 同机同输入每台每轮平均 simulate 一百多到三百多次；改后只推本机在跑的与自己的车道，积压由事件堆推，平均约 3 次
        self.assertLess(sum(x[3] for x in res) / len(res), 20)

    def check_hints(self, res):
        """调 par 提示（#671 PR3）的开销：每台每轮至多算一次，几条清单一起换 par 只重推一遍（本机清单 simulate、共享清单 backlog_sched 各至多 1 次），
        不随窗口占满的清单条数涨；超了时间预算的那一轮不算。"""
        for (w, st, *_), (n, hs, hb) in zip(res, self.hints):
            self.assertLessEqual(n, 1, w.host)
            self.assertLessEqual((hs, hb), (1, 1), w.host)

    def measure(self, rounds=2):
        """各台认领、等满防饿死门槛后，每台每轮都重推（plan_key、durs_key 清掉），逐台给出 (Worker, 状态, 秒数, simulate 次数, 同类名次数, 积压事件堆操作次数, place 次数)。
        事件堆按它所在的模块数（#671 PR2 起在 pure.event_sched，之前在 forecast），同一份用例在改前的代码上也能跑出对比数字。"""
        for _ in range(2):                              # 各台认领、互相读到对方报的积压推演机与空位
            for w in self.ws:
                self.tick(w)
        self.hosts.advance(5 * 3600)                    # 都等了 5 小时：等满防饿死门槛，推演里每一步都有屏障
        cnt = {"sim": 0, "bn": 0, "heap": 0, "place": 0, "bs": 0, "hint": 0, "hsim": 0, "hbs": 0}
        hm = next((m for m in (self.m.pure, self.m.forecast) if getattr(m, "heapq", None)), None)   # #671 PR2 之前没有事件堆
        real_sim, real_bn, real_pl = self.m.forecast.simulate, self.m.common.base_name, self.m.sched.place
        real_bs, real_ph = self.m.forecast.backlog_sched, getattr(type(self.w), "par_hints", None)   # #671 PR3 之前没有调 par 提示

        def counted(f, k, inner=None):
            def g(*a, **kw):
                cnt[k] += 1
                if inner and cnt["hint"] > cnt.get("_done", 0):
                    cnt[inner] += 1                  # 调 par 提示里那一次重推（par_hints 调 rerun）
                return f(*a, **kw)
            return g

        def hint(*a, **kw):
            cnt["hint"] += 1
            try:
                return real_ph(*a, **kw)
            finally:
                cnt["_done"] = cnt["hint"]
        ph = contextlib.nullcontext() if real_ph is None else mock.patch.object(type(self.w), "par_hints", hint)
        real_hq = hm and hm.heapq
        hq = contextlib.nullcontext() if hm is None else mock.patch.object(hm, "heapq", mock.Mock(
            wraps=real_hq, heappush=counted(real_hq.heappush, "heap"), heappop=counted(real_hq.heappop, "heap"), heapify=counted(real_hq.heapify, "heap")))
        out = []
        self.hints = []                                 # 每台每轮调 par 提示的 (par_hints 调了几次, 其中重推 simulate 几次, 重推 backlog_sched 几次)
        with mock.patch.object(self.m.forecast, "simulate", counted(real_sim, "sim", "hsim")), mock.patch.object(self.m.common, "base_name", counted(real_bn, "bn")), \
                mock.patch.object(self.m.sched, "place", counted(real_pl, "place")), \
                mock.patch.object(self.m.forecast, "backlog_sched", counted(real_bs, "bs", "hbs")), hq, ph:
            for _ in range(rounds):
                for w in self.ws:
                    w.plan_key = w.durs_key = None      # 每台每轮都重推、重算估时（生产上在跑任务的实测核数一变就是这样）
                    cnt.update(sim=0, bn=0, heap=0, place=0, hint=0, hsim=0, hbs=0, _done=0)
                    t0 = time.monotonic()
                    st = self.tick(w)
                    out.append((w, st, time.monotonic() - t0, cnt["sim"], cnt["bn"], cnt["heap"], cnt["place"]))
                    self.hints.append((cnt["hint"], cnt["hsim"], cnt["hbs"]))
        return out


    def bench(self):
        """LABMON_BENCH=1 时打出每台每轮的平均秒数、simulate 次数与事件堆操作次数（PR 正文的改前改后数字，同机同输入）。"""
        res = self.measure(rounds=3)[len(self.ws):]
        n = len(res)
        room = [len(json.dumps(x[1].get("shared_room"), separators=(",", ":"))) for x in res]    # 状态里容量快照的体积（字节）
        line = "%s：%d 台（借来 %d）× %d 卡，%d 条 × %d 行；每台每轮 %.3f 秒，simulate %.1f 次，事件堆 %.1f 次（最多 %d），place %.0f 次（最多 %d），shared_room %d–%d 字节" % (
            type(self).__name__, len(self.ws), self.BORROW, self.GPUS.count(",") + 1, self.LISTS, self.ROWS,
            sum(x[2] for x in res) / n, sum(x[3] for x in res) / n, sum(x[5] for x in res) / n, max(x[5] for x in res),
            sum(x[6] for x in res) / n, max(x[6] for x in res), min(room), max(room))
        if os.environ.get("LABMON_BENCH"):
            print("\n" + line)
        return res

    def test_forecast_budget_cuts_refinements(self):
        # 兜底：一轮推演超了时间预算（FORECAST_BUDGET_S），主推演做完一遍就停，不再做依赖收敛的后几遍与 offers（沿用上一次的），状态照写
        for w in self.ws:
            self.tick(w)
        w = self.ws[1]
        w.plan_key = None
        w.offer, w.offer_t = [{"keep": 1}], time.time()
        who = []
        real = self.m.forecast.simulate

        def sim(*a, **kw):
            who.append(sys._getframe(1).f_code.co_name)
            return real(*a, **kw)
        with mock.patch.object(self.m.common, "FORECAST_BUDGET_S", -1), mock.patch.object(self.m.forecast, "simulate", sim):
            st = self.tick(w)
        self.assertEqual(who.count("forecast"), 1)                                   # 有依赖时本要推好几遍；共享清单的积压不另跑 simulate（#671）
        self.assertNotIn("try_move", who)
        self.assertEqual(w.offer, [{"keep": 1}])
        self.assertTrue(st["plan"]["lanes"])
        self.assertIn("over", st["plan"])                                            # 看得出这份没算完
        self.assertIn("超过预算", Path(w.p.dir, "worker.log").read_text())
        w.plan_key = None
        self.assertNotIn("over", self.tick(w)["plan"])                               # 正常规模碰不到预算

class SharedScaleBorrowTest(SharedScaleTest):
    """#671 PR2 的规模（设计第八节最坏规模）：一个共享盘 6 台（4 台池成员 + 2 台借来的主机，只领 p0、p1，约定 2 天后归还），每台 8 卡，
    20 条共享清单 × 10 行积压、5 个项目。积压只由积压推演机按各台报的容量快照用事件堆推一次（backlog_sched），别的成员不再另推一遍 simulate（probes）。"""

    ROWS, BORROW, GPUS = 10, 2, ",".join("GPU-%02d:81920:81920" % i for i in range(8))

    def test_pool_tick_scales(self):
        res = self.bench()
        self.check_hints(res)
        rows = self.LISTS * self.ROWS
        for w, st, took, sims, names, heap, _ in res:
            self.assertLess(took, 5.0, (w.host, took))
            # 卡多、积压按 par 排：改前（同机同输入）每台每轮 simulate 平均约 3 次（非积压推演机另推一遍 probes），改后约 2 次
            self.assertLess(sims, 10, (w.host, sims))
            # 事件堆：每行进出堆常数次，加上各台本机行跑完的时刻（R + 行数）× 常数，远小于每行一遍 simulate
            self.assertLessEqual(heap, 10 * (rows + len(self.ws) * 16), (w.host, heap))
        fc = [w.host for w, st, *_ in res[-len(self.ws):] if any(x["fc"] for x in st["shared_lists"])]
        self.assertTrue(fc)                                                          # 有人推积压
        # 调 par 提示（#671 PR3）：8 卡的台大多空着、窗口占满：真出了提示，只由积压推演机出（各台把本机还能放几行报进 shared_lists 的 more）
        for w, st, *_ in res:
            hint = [ln["more"] for ln in st["plan"]["lanes"] if ln.get("more")]
            self.assertTrue(not hint or any(x["fc"] for x in st["shared_lists"]), w.host)
            for h in hint:
                self.assertGreater(h["n"], h["par"])
                self.assertTrue(set(h["hosts"]) <= {x.host for x in self.ws})
        self.assertTrue(any(ln.get("more") for _, st, *_ in res for ln in st["plan"]["lanes"]))
        self.assertTrue(any(x.get("more") for _, st, *_ in res for x in st["shared_lists"]))
        sb = next(st for w, st, *_ in res[-len(self.ws):] if w.host == "b0")
        self.assertEqual(sorted({x["project"] for x in sb["shared_lists"]}), ["p0", "p1"])
        cut = sb["shared_room"]["cut"]                                               # 借来的主机：容量快照报约定归还的截止，约定前跑不完的 place 不放
        self.assertTrue(cut and all(x["next"] is None or x["next"] < cut[0] for x in sb["shared_lists"]))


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
            Path(self.w.p.sched).write_text(json.dumps({"pool": "a100", "claim": [{"pool": "a100", "projects": None}]}))
            self.w.peer_t = 0
            self.w.tick([], True)
            st_pool = json.loads(Path(self.w.p.status).read_text())
            by_p_same = {o["project"]: o for o in st_pool["offers"]}
            self.assertEqual(set(by_p_same), {"pg", "pc"})
            for pid in ("pg", "pc"):
                o = by_p_same[pid]
                self.assertNotIn("lane", o)
                self.assertTrue(o["jobs"], o)
                self.assertTrue(all(j.get("src_pool") == "a100" and j.get("src_busy") for j in o["jobs"]), o["jobs"])

            # 2b) 即使本机已有同环境短清单，同池拆分也只建议新清单（绝不塞进单机已有清单；#671 PR3 起挪法一律新建）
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
            o_pg = next(o for o in st_pool_loc["offers"] if o["project"] == "pg")
            self.assertNotIn("lane", o_pg)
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
            Path(self.w.p.sched).write_text(json.dumps({"pool": "a100", "claim": [{"pool": "a100", "projects": None}]}))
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
        Path(self.w.p.sched).write_text(json.dumps({"pool": "a100", "claim": [{"pool": "a100", "projects": None}]}))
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

    def test_start_does_not_clobber_unreadable_current(self):
        # 开跑写 current 是读改写：读不了（不是没有）时不能当成空的整份重写，吞掉别的行；停掉刚起的进程，这次不放
        self.setup_list(self.lines(2, par=2))
        q = self.w.registry()[0]
        self.m.list_jobs(q)
        for d in (q["state"], q["logs"]):
            os.makedirs(d, exist_ok=True)
        before = "j1 %d %s t\n" % (dead_pid(), self.m.now_str())
        Path(q["state"], "current").write_text(before)
        r = self.w.prep(self.m.queue_req(q, self.m.next_jobs(q, {"j1"})[0]), time.time(), {})
        self.assertEqual(r["name"], "j2")
        with read_eio(os.sep + "current"):
            got = self.w.start(q, r, [])
        self.assertIn("current 读写不了", (got or ("没拦下：已开跑并整份重写了 current",))[0])
        self.assertEqual(self.w.running, {})
        self.assertEqual(Path(q["state"], "current").read_text(), before)

    def test_window_empty_when_state_unreadable(self):
        # 状态目录一时读不了（不是没有）：不知道哪些行已标完，这一轮窗口为空，不把跑完的行再放一遍；目录还没建的照常
        self.setup_list(self.lines(3, par=2))
        q = self.w.registry()[0]
        self.m.list_jobs(q)
        self.assertEqual([j["name"] for j in self.m.next_jobs(q)], ["j1", "j2"])      # 状态目录还没建
        os.makedirs(q["state"], exist_ok=True)
        Path(q["state"], "j1.done").write_text("")
        real = os.listdir

        def eio(p="."):
            if os.path.normpath(p) == os.path.normpath(q["state"]):
                raise OSError(5, "Input/output error")
            return real(p)
        with mock.patch("os.listdir", side_effect=eio):
            self.assertEqual(self.m.next_jobs(q), [])
        self.assertEqual([j["name"] for j in self.m.next_jobs(q)], ["j2", "j3"])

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

    def _util_flap_plan(self, util, now):
        """#579：近 10 分钟利用率取 util 时推演一遍，返回 (这条清单预计完工, 真放行加行门槛的结论)。"""
        self.w.uwin = {"GPU-a": [(now - i, util) for i in range(5)]}
        qs = self.w.registry()
        _, reqs = self.w.requests(qs, False)
        self.w.queue_durs(qs)
        reqs = [r for r in reqs if r["name"] not in ("g0", "g1")]
        for r in reqs:
            self.w.prep(r, now, {})
        self.w.forecast(qs, reqs, {}, now, self.m.POLICY)
        end = max(j["t1"] for ln in self.w.plan["lanes"] for j in ln["jobs"])
        return round(end - now), self.w.par_gate(reqs[0], now + self.m.PAR_STEP_S)

    def test_util_full_hysteresis_keeps_eta_and_gate_stable(self):
        # #579：单卡并行清单（par=4、在跑 2 行）近 10 分钟利用率在 UTIL_FULL（90%）上下小幅摆动（91 ↔ 89）时，
        # 推演的预计完工与真放行的加行门槛都不跟着来回翻（同一个 local_cards、同一份滞回状态）；降到 UTIL_FULL_CLEAR 以下才算没吃满
        self.cards(40000.0)
        self.setup_list(["# labmon: par=4", "g0|x   # vram=1", "g1|x   # vram=1"] + ["g%d|x   # vram=1 est_min=30" % i for i in range(2, 12)])
        qs = self.w.registry()
        self.m.list_jobs(qs[0])
        now = time.time()
        for n in ("g0", "g1"):
            self.w.running["s|" + n] = {"key": qs[0]["key"] + "|" + n, "kind": "queue", "name": n, "project": "pa", "t0": now - 60,
                                        "deps": [], "deps_any": [], "gpus": ["GPU-a"], "use": {}, "est": None, "excl": None, "tag": None, "q": qs[0], "pid": 1}
        Path(self.w.p.eta).write_text(json.dumps({"t": now, "jobs": {"pa|g0": now + 600, "pa|g1": now + 600}}))
        full_end, full_gate = self._util_flap_plan(91, now)
        self.assertIn("不再给这条清单加行", full_gate[1])
        for u in (89, 91, self.m.UTIL_FULL_CLEAR):                     # 在滞回带里摆动：仍按吃满算
            end, gate = self._util_flap_plan(u, now)
            self.assertEqual(end, full_end, u)
            self.assertIn("不再给这条清单加行", gate[1], u)
        end, gate = self._util_flap_plan(self.m.UTIL_FULL_CLEAR - 1, now)   # 降出滞回带：按没吃满算，并行加到 4 路，完工提前
        self.assertLess(end, full_end)
        self.assertEqual(gate, ([0], None))
        end, gate = self._util_flap_plan(89, now)                     # 回到带里：保持没吃满，不再翻回去
        self.assertLess(end, full_end)
        self.assertEqual(gate, ([0], None))

    def test_util_flap_does_not_reforecast(self):
        # #579 性能：近 10 分钟利用率在滞回带里来回摆（91、89、88、90…），推演缓存键（含 local_cards 的卡）不变，
        # 只重推一次（旧代码每跨一次 90% 就整段重推一次 simulate：这段轨迹重推 6 次）
        self.cards(40000.0)
        self.setup_list(["# labmon: par=4", "g0|x   # vram=1", "g1|x   # vram=1"] + ["g%d|x   # vram=1 est_min=30" % i for i in range(2, 12)])
        qs = self.w.registry()
        self.m.list_jobs(qs[0])
        now = time.time()
        for n in ("g0", "g1"):
            self.w.running["s|" + n] = {"key": qs[0]["key"] + "|" + n, "kind": "queue", "name": n, "project": "pa", "t0": now - 60,
                                        "deps": [], "deps_any": [], "gpus": ["GPU-a"], "use": {}, "est": None, "excl": None, "tag": None, "q": qs[0], "pid": 1}
        Path(self.w.p.eta).write_text(json.dumps({"t": now, "jobs": {"pa|g0": now + 600, "pa|g1": now + 600}}))
        runs, key = 0, None
        for u in (91, 89, 88, 90, 86, 91, 89):
            self._util_flap_plan(u, now)
            if self.w.plan_key is not key:          # forecast 只在重推时换 plan_key（缓存命中直接返回）
                runs, key = runs + 1, self.w.plan_key
        self.assertEqual(runs, 1)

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

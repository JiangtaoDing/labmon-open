"""Issue #870：并行清单与共享清单遇不可自愈 after= 死依赖时跳过窗口占格的全面离线单测。

覆盖：
1. dead_dep_closure 唯一传递闭包（多波次 after= 传递、afterany= 严格区分、混合强弱边、固有显式环与纯成组环排除、深链防递归栈溢出）；
2. 单机与算力池共享并行清单（par > 1）跳过不可自愈死依赖占格、告警零闪烁、仅剩死依赖不标 empty、上游 queue retry 自动复活；
3. 正常 wait（含上游在跑/排队、未满 DEP_MISS_S、上游时长不明、陈旧 deps_board）仍占窗口格，串行清单（par = 1）绝不跳过；
4. DEP_MISS_S 到期同轮跃迁与 plan_key 缓存失效联动；
5. 固有显式环跳过 vs #334 并行窗口死锁不跳过 + 混合死依赖消除假窗口死锁；
6. 真放行、simulate、backlog_sched、fit --list（fit_deps）、waits._job_state_core 口径一致；
7. 真实上游集成测试（waits.board_deps_snapshot -> overview._deps_board_payload -> pure.parse_deps_board -> Worker.dep_state）与滚动升级兼容；
8. 最坏规模性能基准与回归断言（6 主机 × 16 清单 × 200 行 = 3200 节点，严格线性 O(V + E)）。
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent, _HERE.parent.parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from helpers import UnitBase  # noqa: E402
from labmon import collect as CL  # noqa: E402
from labmon import overview as O  # noqa: E402
from labmon import probe as P  # noqa: E402
from labmon import waits as W  # noqa: E402
from labmon.worker import pure as WP  # noqa: E402


def _fake_launch_factory(worker, launched):
    """返回替代 Worker.launch 的轻量桩（兼容 Windows 与 Linux，不拉真实子进程），同步写入 running 与 current。"""
    def _launch(r, cards):
        q = r["q"]
        os.makedirs(q["state"], exist_ok=True)
        now = worker._tick_now if hasattr(worker, "_tick_now") else time.time()
        pid = 90000 + len(launched) + 1
        j = {
            "key": r["key"], "kind": "queue", "q": q, "project": r["project"], "name": r["name"],
            "pid": pid, "t0": now, "gpus": [c["uuid"] for c in cards], "ngpu": r["ngpu"],
            "vram": r["vram"], "ram": r["ram"], "tag": r["tag"], "excl": r["excl"],
            "est_min": r["est_min"], "cpus": r["cpus"], "io": r["io"], "est": r["est"],
            "deps": list(r.get("deps") or ()), "deps_any": list(r.get("deps_any") or ()),
            "cmd": r.get("cmd") or "", "use": {}, "stop": q.get("stop", "boundary"),
        }
        worker.running[r["key"]] = j
        cur_p = Path(q["state"], "current")
        prev = cur_p.read_text(encoding="utf-8") if cur_p.exists() else ""
        cur_p.write_text(prev + f"{r['name']} {pid} 2026-12-08 00:00:00 {worker.host}\n", encoding="utf-8")
        launched.append(r["name"])
        return None
    return _launch


class DeadDepClosureUnitTest(UnitBase):
    """唯一纯函数 dead_dep_closure 与 par_window_blocks(skip_dead=...) 单元测试。"""

    def test_transitive_after_vs_afterany_and_mixed(self):
        # root_fail 失败 -> w1(after=root_fail) -> w2(after=w1) -> w3(after=w2) 全部传递判 failed；
        # b_any(afterany=root_fail) 视为已满足，其下游 c_ok(after=b_any) 保持活节点；
        # both_j 同时写 after=root_fail 与 afterany=root_fail 时强依赖优先判 failed。
        dep_idx = {
            ("pa", "root_fail"): "failed",
            ("pa", "w1"): "pending",
            ("pa", "w2"): "pending",
            ("pa", "w3"): "pending",
            ("pa", "b_any"): "pending",
            ("pa", "c_ok"): "pending",
            ("pa", "both_j"): "pending",
            ("pa", "u1"): "pending",
        }
        lanes = [(
            "pa",
            ["w1", "w2", "w3", "b_any", "c_ok", "both_j", "u1"],
            {
                "w1": [["pa", "root_fail"]],
                "w2": [["pa", "w1"]],
                "w3": [["pa", "w2"]],
                "b_any": [["pa", "root_fail"]],
                "c_ok": [["pa", "b_any"]],
                "both_j": [["pa", "root_fail"]],
            },
            {
                "b_any": [["pa", "root_fail"]],
                # both_j 显式同时有 after=root_fail 时，list_state 不会把 root_fail 放进 deps_any
            },
            4,
        )]
        dd = self.m.dead_dep_closure(dep_idx, lanes)
        self.assertEqual(set(dd), {("pa", "w1"), ("pa", "w2"), ("pa", "w3"), ("pa", "both_j")})
        self.assertEqual(dd[("pa", "w1")], ("failed", ("pa", "root_fail"), ("pa", "root_fail")))
        self.assertEqual(dd[("pa", "w2")], ("failed", ("pa", "w1"), ("pa", "root_fail")))
        self.assertEqual(dd[("pa", "w3")], ("failed", ("pa", "w2"), ("pa", "root_fail")))
        self.assertNotIn(("pa", "b_any"), dd)
        self.assertNotIn(("pa", "c_ok"), dd)
        self.assertNotIn(("pa", "u1"), dd)

        # 上游已终态 failed 且同时残留在另一车道 todo 时，afterany= 下游仍已满足，不沿 rev 误判死
        dd_dup = self.m.dead_dep_closure(
            {("pa", "root_fail"): "failed", ("pa", "b_any"): "pending"},
            [("pa", ["root_fail", "b_any"], {"b_any": [["pa", "root_fail"]]}, {"b_any": [["pa", "root_fail"]]}, 2)],
        )
        self.assertNotIn(("pa", "b_any"), dd_dup)

    def test_intrinsic_cycle_vs_pure_gang_and_par_window_blocks_skip_dead(self):
        # 纯成组互等不算死环；显式环 x <-> y 及其下游 tail 均判 cycle；
        # par_window_blocks 扣除 skip_dead 后：混合场景不误报窗口死锁，#334 纯窗口死锁仍检出。
        dep_idx = {("pa", n): "pending" for n in ("g1", "g2", "x", "y", "tail", "u1")}
        lanes = [("pa", ["g1", "g2", "x", "y", "tail", "u1"], {"x": [["pa", "y"]], "y": [["pa", "x"]], "tail": [["pa", "x"]]}, {}, 2)]
        gang_map = {("pa", "g1"): {("pa", "g1"), ("pa", "g2")}, ("pa", "g2"): {("pa", "g1"), ("pa", "g2")}}
        dd = self.m.dead_dep_closure(dep_idx, lanes, gang_map=gang_map)
        self.assertEqual(set(dd), {("pa", "x"), ("pa", "y"), ("pa", "tail")})
        self.assertEqual(dd[("pa", "tail")], ("cycle", ("pa", "x"), ("pa", "x")))
        self.assertNotIn(("pa", "g1"), dd)
        self.assertNotIn(("pa", "g2"), dd)

        # 混合：D1(死) + W1(after=U1) + U1，par=2 -> 跳过 D1 后无窗口死锁
        mix_lanes = [("pa", ["D1", "W1", "U1"], {"W1": [["pa", "U1"]]}, 2)]
        act_mix = {("pa", n) for n in ("D1", "W1", "U1")}
        self.assertEqual(WP.par_window_blocks(mix_lanes, act_mix, skip_dead={("pa", "D1")}), {})
        # 若 D1 不是死依赖而是正常等待，则会触发窗口死锁
        self.assertEqual(WP.par_window_blocks(mix_lanes, act_mix, skip_dead=set()), {})  # D1 无活跃依赖
        mix_lanes2 = [("pa", ["D1", "W1", "U1"], {"D1": [["pa", "U1"]], "W1": [["pa", "U1"]]}, 2)]
        self.assertEqual(WP.par_window_blocks(mix_lanes2, act_mix, skip_dead=set()), {0: (["D1", "W1"], ["U1"])})
        self.assertEqual(WP.par_window_blocks(mix_lanes2, act_mix, skip_dead={("pa", "D1")}), {})

    def test_deep_chain_no_recursion_error(self):
        # 1500 波次超深依赖链，迭代版 Tarjan SCC + BFS 绝不触及 Python 递归栈上限
        n_depth = 1500
        jobs = [f"w{i}" for i in range(n_depth)]
        dep_idx = {("pa", "root_fail"): "failed"}
        dmap = {"w0": [["pa", "root_fail"]]}
        for i in range(n_depth):
            dep_idx[("pa", f"w{i}")] = "pending"
            if i > 0:
                dmap[f"w{i}"] = [["pa", f"w{i - 1}"]]
        dd = self.m.dead_dep_closure(dep_idx, [("pa", jobs, dmap, {}, 8)])
        self.assertEqual(len(dd), n_depth)
        self.assertEqual(dd[("pa", f"w{n_depth - 1}")][0], "failed")
        self.assertEqual(dd[("pa", f"w{n_depth - 1}")][2], ("pa", "root_fail"))


class DeadDepParallelWindowTest(UnitBase):
    """并行清单与共享并行清单真放行、推演、fit 与告警联动测试。"""

    def tearDown(self):
        # 桩 launch 写入的是虚拟 PID（无真实子进程），清理 running 避免 Windows 下 hosts.close 调 os.WNOHANG
        self.w.running.clear()
        super().tearDown()

    def test_par_list_skips_multiwave_dead_deps_and_keeps_alerts_stable(self):
        # par=2 混合清单：root_fail 失败 -> w1 -> w2 -> w3 均为传递死依赖，后段 u1/u2/u3 无依赖；
        # 1) 首轮 tick 立即跳过 w1/w2/w3 放行 u1/u2，且 status.waiting 保留全部 w1/w2/w3 (dep="failed")；
        # 2) 第 2 轮 u1/u2 仍在跑（窗口满 need=0），w1/w2/w3 仍稳定留在 waiting 不闪烁；
        # 3) u1 完赛后 u3 滑入窗口；
        # 4) u1/u2/u3 全完赛后清单仅剩 w1/w2/w3，绝不标 empty=True 且持续告警；
        # 5) 删除 root_fail.failed（模拟 queue retry）后，w1/w2/w3 立即退出 dead_deps 恢复正常 wait 占格！
        self.cards(40000)
        qs = self.hosts.queues({
            "up": ["root_fail|true   # gpus=0 est_min=1"],
            "mix": [
                "# labmon: par=2",
                "w1|true   # gpus=0 est_min=10 after=root_fail",
                "w2|true   # gpus=0 est_min=10 after=w1",
                "w3|true   # gpus=0 est_min=10 after=w2",
                "u1|true   # gpus=0 est_min=10",
                "u2|true   # gpus=0 est_min=10",
                "u3|true   # gpus=0 est_min=10",
            ],
        }, "pa")
        os.makedirs(qs[0]["state"], exist_ok=True)
        Path(qs[0]["state"], "root_fail.failed").write_text("boom\n", encoding="utf-8")

        launched = []
        with mock.patch.object(self.w, "launch", _fake_launch_factory(self.w, launched)), \
             mock.patch.object(self.w, "alive_job", lambda j: True):
            # 第 1 轮：当轮零延迟跳过 w1/w2/w3，放行 u1/u2
            self.w.tick(qs, True)
            self.assertEqual(sorted(launched), ["u1", "u2"])
            st1 = json.loads(Path(self.w.p.status).read_text(encoding="utf-8"))
            wmap1 = {w["name"]: w for w in st1["waiting"]}
            for nm in ("w1", "w2", "w3"):
                self.assertIn(nm, wmap1, f"{nm} 应持续留在 waiting 中供告警")
                self.assertEqual(wmap1[nm]["dep"], "failed")
            self.assertIn("上游 root_fail 跑失败了", wmap1["w2"]["why"])
            self.assertIn("上游 root_fail 跑失败了", wmap1["w3"]["why"])
            # 推演同步排出 u1/u2/u3，且 stuck 保留对死依赖的说明
            plan_lane = next(ln for ln in st1["plan"]["lanes"] if ln.get("root") == qs[1]["root"])
            self.assertEqual([j["name"] for j in plan_lane["jobs"]], ["u1", "u2", "u3"])
            self.assertIn("w1", plan_lane["stuck"] or "")
            # 真实上游 probe.worker_view 也能完整汇总 bad 与 dep
            wv = P.worker_view(self.w.p.status, 180)
            k_mix = os.path.normcase(os.path.normpath(os.path.join(qs[1]["root"], qs[1]["jobs"])))
            self.assertEqual(wv[k_mix]["dep"], "failed")
            self.assertEqual(set(wv[k_mix]["bad"]), {"w1", "w2", "w3"})

            # 第 2 轮：u1/u2 正在跑（窗口已满 need=0），w1/w2/w3 绝不闪烁消失
            self.hosts.advance(10)
            self.w.tick(qs, False)
            st2 = json.loads(Path(self.w.p.status).read_text(encoding="utf-8"))
            wmap2 = {w["name"]: w for w in st2["waiting"]}
            self.assertEqual({w for w, v in wmap2.items() if v["dep"] == "failed"}, {"w1", "w2", "w3"})

            # 第 3 轮：u1 完赛 -> u3 滑入窗口
            u1_key = next(k for k, j in self.w.running.items() if j["name"] == "u1")
            del self.w.running[u1_key]
            Path(qs[1]["state"], "u1.done").write_text("", encoding="utf-8")
            Path(qs[1]["state"], "current").write_text(f"u2 90002 2026-12-08 00:00:00 {self.w.host}\n", encoding="utf-8")
            self.hosts.advance(10)
            self.w.tick(qs, False)
            self.assertEqual(sorted(launched), ["u1", "u2", "u3"])

            # 第 4 轮：u2/u3 也完赛，清单只剩死依赖 w1/w2/w3 -> 不标 empty
            self.w.running.clear()
            for nm in ("u2", "u3"):
                Path(qs[1]["state"], f"{nm}.done").write_text("", encoding="utf-8")
            Path(qs[1]["state"], "current").unlink(missing_ok=True)
            self.hosts.advance(10)
            self.w.tick(qs, False)
            st4 = json.loads(Path(self.w.p.status).read_text(encoding="utf-8"))
            q_mix_st = next(q for q in st4["queues"] if q["root"] == qs[1]["root"])
            self.assertFalse(q_mix_st["empty"])
            self.assertEqual({w["name"] for w in st4["waiting"] if w["dep"] == "failed"}, {"w1", "w2", "w3"})

            # 第 5 轮：模拟 queue retry 删掉 root_fail.failed -> w1/w2/w3 自动复活回正常 wait 占格
            Path(qs[0]["state"], "root_fail.failed").unlink()
            self.hosts.advance(10)
            self.w.tick(qs, False)
            st5 = json.loads(Path(self.w.p.status).read_text(encoding="utf-8"))
            wmap5 = {w["name"]: w for w in st5["waiting"] if w["root"] == qs[1]["root"]}
            # par=2 且已复活为正常 wait，窗口只取前 2 格 w1/w2，均为 wait！
            self.assertEqual(set(wmap5), {"w1", "w2"})
            self.assertEqual(wmap5["w1"]["dep"], "wait")
            self.assertEqual(wmap5["w2"]["dep"], "wait")

    def test_normal_wait_still_holds_slot_and_serial_never_skips(self):
        # 1) par=2：[d1(dead), w_ok(normal wait), u1, u2] -> 仅 d1 跳过，w_ok 占第 1 格，u1 占第 2 格，u2 不得越过！
        # 2) par=1 串行：[sd1(dead), su1] -> sd1 占队首，su1 绝不放行！
        # 3) afterany=root_fail 视为已满足，下游 c_ok 正常 wait 占格。
        self.cards(40000)
        qs = self.hosts.queues({
            "up": ["root_fail|true   # gpus=0 est_min=1", "live_up|true   # gpus=0 est_min=30"],
            "mix": [
                "# labmon: par=2",
                "d1|true   # gpus=0 est_min=10 after=root_fail",
                "w_ok|true   # gpus=0 est_min=10 after=live_up",
                "u1|true   # gpus=0 est_min=10",
                "u2|true   # gpus=0 est_min=10",
            ],
            "serial": [
                "sd1|true   # gpus=0 est_min=10 after=root_fail",
                "su1|true   # gpus=0 est_min=10",
            ],
            "any_par": [
                "# labmon: par=2",
                "b_any|true   # gpus=0 est_min=10 afterany=root_fail",
                "c_ok|true   # gpus=0 est_min=10 after=b_any",
                "u_after|true   # gpus=0 est_min=10",
            ],
        }, "pa")
        os.makedirs(qs[0]["state"], exist_ok=True)
        Path(qs[0]["state"], "root_fail.failed").write_text("boom\n", encoding="utf-8")

        launched = []
        with mock.patch.object(self.w, "launch", _fake_launch_factory(self.w, launched)), \
             mock.patch.object(self.w, "alive_job", lambda j: True):
            self.w.tick(qs, True)
            # live_up（来自 up）、u1（来自 mix，w_ok 占第 1 格所以 u2 不放）、b_any（afterany 满足）放行；
            # su1（串行不跳过）与 u2（被正常 wait 挡住）、u_after（被 b_any+c_ok 占满 par=2 挡住）均不放行！
            self.assertEqual(sorted(launched), ["b_any", "live_up", "u1"])
            self.assertNotIn("u2", launched)
            self.assertNotIn("su1", launched)
            self.assertNotIn("u_after", launched)
            st = json.loads(Path(self.w.p.status).read_text(encoding="utf-8"))
            wmap = {w["name"]: w for w in st["waiting"]}
            self.assertEqual(wmap["d1"]["dep"], "failed")
            self.assertEqual(wmap["w_ok"]["dep"], "wait")
            self.assertEqual(wmap["sd1"]["dep"], "failed")
            self.assertEqual(wmap["c_ok"]["dep"], "wait")
            # 串行清单的推演也绝不越过 sd1 排 su1
            serial_ln = next(ln for ln in st["plan"]["lanes"] if ln.get("root") == qs[2]["root"])
            self.assertEqual(serial_ln["jobs"], [])
            self.assertIn("sd1", serial_ln["stuck"] or "")

    def test_missing_grace_period_transition_and_plan_recompute(self):
        # DEP_MISS_S 宽限期内 m1/m2 保持 wait 占格，u1/u2 不放且不排；
        # 推进到 DEP_MISS_S 后，当轮跃迁为 missing 跳过占格，u1/u2 立即放行且 plan_key 失效当轮重推！
        self.cards(40000)
        qs = self.hosts.queues({
            "miss": [
                "# labmon: par=2",
                "m1|true   # gpus=0 est_min=10 after=ghost_x",
                "m2|true   # gpus=0 est_min=10 after=m1",
                "u1|true   # gpus=0 est_min=10",
                "u2|true   # gpus=0 est_min=10",
            ],
        }, "pa")
        launched = []
        with mock.patch.object(self.w, "launch", _fake_launch_factory(self.w, launched)), \
             mock.patch.object(self.w, "alive_job", lambda j: True):
            self.w.tick(qs, True)
            self.assertEqual(launched, [])
            st1 = json.loads(Path(self.w.p.status).read_text(encoding="utf-8"))
            self.assertEqual({w["name"]: w["dep"] for w in st1["waiting"]}, {"m1": "wait", "m2": "wait"})
            self.assertEqual(st1["plan"]["lanes"][0]["jobs"], [])

            # 推进至 DEP_MISS_S - 5：仍在宽限期，照旧占格
            self.hosts.advance(self.m.DEP_MISS_S - 5)
            self.w.tick(qs, False)
            self.assertEqual(launched, [])

            # 再推进 6 秒跨过 DEP_MISS_S（注意总计仅 121s，即使 FORECAST_EVERY 未必另触，plan_key 因 dead_deps 变而重推）
            self.hosts.advance(6)
            self.w.tick(qs, False)
            self.assertEqual(sorted(launched), ["u1", "u2"])
            st2 = json.loads(Path(self.w.p.status).read_text(encoding="utf-8"))
            self.assertEqual({w["name"]: w["dep"] for w in st2["waiting"]}, {"m1": "missing", "m2": "missing"})
            self.assertEqual([j["name"] for j in st2["plan"]["lanes"][0]["jobs"]], ["u1", "u2"])

    def test_intrinsic_cycle_skips_while_window_deadlock_still_blocks(self):
        # 1) 固有显式环 x <-> y 及环下游 tail -> 均标 cycle 并跳过占格，u1/u2 放行；
        # 2) #334 窗口死锁 a(after=b), b(after=c), c -> 无固有死依赖，仍标 cycle 且不跳过，c 不放行；
        # 3) 混合消除假窗口死锁：d1(after=root_fail), w1(after=u3), u3 -> 跳过 d1，u3 放行，w1 仅为正常 wait！
        self.cards(40000)
        qs = self.hosts.queues({
            "up": ["root_fail|true   # gpus=0 est_min=1"],
            "cyc": [
                "# labmon: par=2",
                "x|true   # gpus=0 est_min=10 after=y",
                "y|true   # gpus=0 est_min=10 after=x",
                "tail|true   # gpus=0 est_min=10 after=x",
                "u1|true   # gpus=0 est_min=10",
                "u2|true   # gpus=0 est_min=10",
            ],
            "wlock": [
                "# labmon: par=2",
                "a|true   # gpus=0 est_min=10 after=b",
                "b|true   # gpus=0 est_min=10 after=c",
                "c|true   # gpus=0 est_min=10",
            ],
            "mix_ok": [
                "# labmon: par=2",
                "d1|true   # gpus=0 est_min=10 after=root_fail",
                "w1|true   # gpus=0 est_min=10 after=u3",
                "u3|true   # gpus=0 est_min=10",
            ],
        }, "pa")
        os.makedirs(qs[0]["state"], exist_ok=True)
        Path(qs[0]["state"], "root_fail.failed").write_text("boom\n", encoding="utf-8")

        launched = []
        with mock.patch.object(self.w, "launch", _fake_launch_factory(self.w, launched)), \
             mock.patch.object(self.w, "alive_job", lambda j: True):
            self.w.tick(qs, True)
            self.assertEqual(sorted(launched), ["u1", "u2", "u3"])
            self.assertNotIn("c", launched)
            st = json.loads(Path(self.w.p.status).read_text(encoding="utf-8"))
            wmap = {w["name"]: w for w in st["waiting"]}
            for nm in ("x", "y", "tail"):
                self.assertEqual(wmap[nm]["dep"], "cycle")
            for nm in ("a", "b"):
                self.assertEqual(wmap[nm]["dep"], "cycle")
                self.assertIn("窗口内任务均在等窗口外靠后的任务", wmap[nm]["why"])
            self.assertEqual(wmap["d1"]["dep"], "failed")
            self.assertEqual(wmap["w1"]["dep"], "wait")

    def test_unknown_duration_upstream_still_holds_slot_in_simulate_and_backlog(self):
        # 严格防误跳：上游正常在跑但时长不明（dep_end 返回 None，但不在 dead_deps 中）时，
        # simulate 与 backlog_sched 均必须让等待行占格，绝不放行后面的无依赖行！
        now = time.time()
        self.cards(40000)
        snap = self.w.snapshot({})
        q_sim = {
            "key": "q1", "kind": "queue", "project": "pa", "allowed": None, "since": now, "par": 2,
            "jobs": [
                self.w.job_spec("w1", self.m.hints("true   # gpus=0 est_min=10 after=unk_up"), {"vram": 0, "src": "", "ram": 1, "ram_src": "", "cpus": 1, "cpu_src": ""}, 10),
                self.w.job_spec("w2", self.m.hints("true   # gpus=0 est_min=10 after=unk_up"), {"vram": 0, "src": "", "ram": 1, "ram_src": "", "cpus": 1, "cpu_src": ""}, 10),
                self.w.job_spec("u1", self.m.hints("true   # gpus=0 est_min=10"), {"vram": 0, "src": "", "ram": 1, "ram_src": "", "cpus": 1, "cpu_src": ""}, 10),
            ],
        }
        # unk_up 在 ends 中为 None（正常在跑、时长不明），dead 为空
        out, stuck = self.m.simulate(now, snap, [q_sim], set(), ends={("pa", "unk_up"): None}, dead=set())
        self.assertEqual(out, [])
        self.assertIn("q1", stuck)

        # 同理验证 backlog_sched：w1/w2 等 unk_up（时长不明）占满 par=2，u1 不排；
        # 换成 dead={(pa, root_fail)} 且 w1(after=root_fail), w2(after=w1) 时，u1 立即排出！
        view = self.m.shared_room(self.m.sim_snapshot(snap, None), [], now)
        bl_unk = [{"key": "s1", "project": "pa", "par": 2, "since": now, "run": [], "hosts": ["t"], "jobs": q_sim["jobs"]}]
        bout1, bstuck1 = self.m.backlog_sched(now, bl_unk, {"t": view}, ends={("pa", "unk_up"): None}, dead=set())
        self.assertEqual(bout1, [])
        self.assertIn("s1", bstuck1)

        bl_dead_jobs = [
            self.w.job_spec("w1", self.m.hints("true   # gpus=0 est_min=10 after=root_fail"), {"vram": 0, "src": "", "ram": 1, "ram_src": "", "cpus": 1, "cpu_src": ""}, 10),
            self.w.job_spec("w2", self.m.hints("true   # gpus=0 est_min=10 after=w1"), {"vram": 0, "src": "", "ram": 1, "ram_src": "", "cpus": 1, "cpu_src": ""}, 10),
            self.w.job_spec("u1", self.m.hints("true   # gpus=0 est_min=10"), {"vram": 0, "src": "", "ram": 1, "ram_src": "", "cpus": 1, "cpu_src": ""}, 10),
            self.w.job_spec("u2", self.m.hints("true   # gpus=0 est_min=10"), {"vram": 0, "src": "", "ram": 1, "ram_src": "", "cpus": 1, "cpu_src": ""}, 10),
        ]
        bl_dead = [{"key": "s2", "project": "pa", "par": 2, "since": now, "run": [], "hosts": ["t"], "jobs": bl_dead_jobs}]
        bout2, bstuck2 = self.m.backlog_sched(now, bl_dead, {"t": view}, ends={}, dead={("pa", "root_fail")})
        self.assertEqual([e["name"] for e in bout2], ["u1", "u2"])
        self.assertIn("s2", bstuck2)
        self.assertIn("w1", bstuck2["s2"])

    def test_shared_pool_multihost_skip_and_backlog_consistency(self):
        # 多主机共享池（pool，无冒号兼容 Windows 与 Linux）：
        # 本机 t 与 peer o 同消费 pool 共享清单（par=2）：w1(after=root_fail), w2(after=w1), u1, u2；
        # 1) 真放行跳过 w1/w2，t 放行 u1/u2（或被 o 认领 1 格后 t 放行 u2）；
        # 2) 积压推演（Worker.forecast -> shared_backlog -> backlog_sched）同步跳过 w1/w2 并排出 u1/u2。
        self.cards(40000)
        now = time.time()
        # 配 sched.json 让 t 认领默认池 pool
        Path(self.w.p.sched).write_text(json.dumps({
            "pool": "pool", "pool_hosts": ["t", "o"],
            "claim": [{"pool": "pool", "projects": None}],
        }), encoding="utf-8")
        # 建共享清单目录 HOME/hosts/pool/shared/
        sdir = Path(self.m.HOME, "hosts", "pool", "shared")
        sdir.mkdir(parents=True, exist_ok=True)
        root = Path(self.hosts.d, "pool_mix")
        (root / "jobs").mkdir(parents=True, exist_ok=True)
        (root / "jobs" / "q.txt").write_text("\n".join([
            "# labmon: par=2",
            "w1|true   # gpus=0 est_min=10 after=root_fail",
            "w2|true   # gpus=0 est_min=10 after=w1",
            "u1|true   # gpus=0 est_min=10",
            "u2|true   # gpus=0 est_min=10",
        ]) + "\n", encoding="utf-8")
        (root / "jobs" / "q.env").write_text("QUEUE_STATE=state\nQUEUE_LOGS=logs\n", encoding="utf-8")
        (root / "state").mkdir(exist_ok=True)
        reg_file = sdir / (self.m.qslug(str(root), "jobs/q.txt") + ".json")
        reg_file.write_text(json.dumps({"root": str(root), "jobs": "jobs/q.txt", "project": "pa"}), encoding="utf-8")

        # 外部同盘 peer o 上记录 root_fail 已失败，且 o 也在消费 pool
        self.hosts.usage("o", [{"project": "pa", "name": "root_fail", "rc": "1", "t0": now - 100, "t1": now - 50, "ram_peak": 1.0}])
        self.w.reload_hist()
        view_o = self.m.shared_room(self.m.sim_snapshot(self.w.snapshot({}), None), [], now)
        self.hosts.status(
            "o",
            caps=list(self.m.CAPS),
            shared_pools=["pool"],
            shared_scope={"pool": None},
            shared_lists=[{"root": str(root), "jobs": "jobs/q.txt", "project": "pa", "pool": "pool", "par": 2, "take": True, "next": round(now + 600), "fc": False}],
            shared_room=view_o,
        )

        # 模拟 o 已经认领 u1 在跑，t 应跳过 w1/w2 仅放行 u2（且 waiting 保留 w1/w2），
        # 同时 t 作为积压推演机排出剩余待跑行！
        (root / "state" / "current").write_text(f"u1 88888 2026-12-08 00:00:00 o a1\n", encoding="utf-8")
        launched = []
        with mock.patch.object(self.w, "launch", _fake_launch_factory(self.w, launched)), \
             mock.patch.object(self.w, "alive_job", lambda j: True):
            qs = self.w.registry()
            self.w.tick(qs, True)
            self.assertEqual(launched, ["u2"])
            st = json.loads(Path(self.w.p.status).read_text(encoding="utf-8"))
            wmap = {w["name"]: w for w in st["waiting"]}
            self.assertEqual({k for k, v in wmap.items() if v["dep"] == "failed"}, {"w1", "w2"})

    def test_fit_deps_detects_transitive_dead_dep_and_fresh_dep_miss(self):
        # fit --list（fit_deps）复用唯一 dep_state / dep_block，准确识别多波次传递死依赖与本机 dep_miss
        self.cards(40000)
        now = time.time()
        qs = self.hosts.queues({
            "up": ["root_fail|true   # gpus=0"],
            "q": [
                "# labmon: par=2",
                "w1|true   # gpus=0 after=root_fail",
                "w2|true   # gpus=0 after=w1",
                "m1|true   # gpus=0 after=ghost_z",
                "m2|true   # gpus=0 after=m1",
                "u1|true   # gpus=0",
            ],
        }, "pa")
        os.makedirs(qs[0]["state"], exist_ok=True)
        Path(qs[0]["state"], "root_fail.failed").write_text("err\n", encoding="utf-8")
        # 写入本机新鲜状态，记录 ghost_z 已持续缺失满 DEP_MISS_S
        Path(self.w.p.status).write_text(json.dumps({
            "t": now,
            "info": self.w.info,
            "dep_miss": [["pa", "ghost_z", int(now - self.m.DEP_MISS_S - 5)]],
            "todo": [],
        }), encoding="utf-8")
        rows = self.m.list_jobs(qs[1])
        hist = [{"project": "pa", "name": "root_fail", "rc": "1", "t1": now - 60}]
        dw = self.m.fit_deps(self.w.p, qs[1], rows, hist, now)
        blk = {n: dw.dep_block(dict(self.m.job_of(n, c), project="pa", name=n), now) for n, c in rows}
        self.assertEqual(blk["w1"][0], "failed")
        self.assertEqual(blk["w2"][0], "failed")
        self.assertIn("上游 root_fail 跑失败了", blk["w2"][1])
        self.assertEqual(blk["m1"][0], "missing")
        self.assertEqual(blk["m2"][0], "missing")
        self.assertIsNone(blk["u1"])

    def test_cross_host_deps_board_preserves_deps_any_end_to_end(self):
        # 真实上游集成测试：waits.board_deps_snapshot -> overview._deps_board_payload -> pure.parse_deps_board -> Worker.dep_state
        # 外部独立机 ext1 上：root_fail 失败；mid_any(afterany=root_fail) 待跑；mid_hard(after=root_fail) 待跑；
        # 本机 t（独立 home）并行清单：
        #   w_any_down(after=mid_any) 必须保持正常 wait 占格（绝不误判为死依赖！）；
        #   w_hard_down(after=mid_hard) 必须经传递闭包判为 failed 并跳过占格！
        now = time.time()
        ext_todo = [{
            "project": "pa",
            "root": "/ext/proj",
            "queue": "q.txt",
            "jobs": ["mid_any", "mid_hard"],
            "deps": {
                "mid_any": [["pa", "root_fail"]],
                "mid_hard": [["pa", "root_fail"]],
            },
            "deps_any": {
                "mid_any": [["pa", "root_fail"]],
            },
            "gang": {},
            "held": None,
            "par": 2,
        }]
        # 核对新版 worker 写出的 todo.deps 始终保持 2 元组（兼容旧版 worker 解包）
        qs_local = self.hosts.queues({
            "local": [
                "# labmon: par=2",
                "w_hard_down|true   # gpus=0 est_min=10 after=mid_hard",
                "w_any_down|true   # gpus=0 est_min=10 after=mid_any",
                "u_free|true   # gpus=0 est_min=10",
            ],
        }, "pa")
        self.w.queue_durs(qs_local)
        self.w.list_state(qs_local)
        for ds in self.w.todo[0]["deps"].values():
            for d in ds:
                self.assertEqual(len(d), 2)

        # 真实上游构造：waits.board_deps_snapshot
        ov_snap = {
            "hosts": [
                {
                    "id": "ext1",
                    "online": True,
                    "worker_up": True,
                    "status": {"t": now, "caps": list(self.m.CAPS), "todo": ext_todo, "plan": {"t": now, "lanes": []}},
                },
                {
                    "id": "t",
                    "online": True,
                    "worker_up": True,
                    "status": {"t": now, "caps": list(self.m.CAPS), "todo": self.w.todo, "plan": {"t": now, "lanes": []}},
                },
            ],
        }
        psnaps = {
            "pa": {
                "lanes": [{"id": "l1", "host": "ext1"}],
                "jobs": [{"id": "root_fail", "lane": "l1", "status": "failed", "end_ts": now - 30}],
            },
        }
        hosts_cfg = [
            {"id": "ext1", "standalone": True, "data_root": "/ext1/work", "worker_home": "/ext1/home"},
            {"id": "t", "standalone": True, "data_root": "/t/work", "worker_home": "/t/home"},
        ]
        # 写入真实项目快照与 SQLite 空查询，走完整 board_deps_snapshot -> _deps_board_payload -> parse_deps_board -> Worker.dep_state
        bstate = Path(self.hosts.d, "board_state")
        pdir = bstate / "pa"
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "snapshot.json").write_text(json.dumps(psnaps["pa"]), encoding="utf-8")
        with mock.patch("labmon.waits.PJ.registered", lambda: ["pa"]), \
             mock.patch("labmon.waits.PJ.project_ids", lambda: ["pa"]), \
             mock.patch("labmon.waits.PJ.out_dir", lambda pid: bstate / pid), \
             mock.patch("labmon.waits.DB.query_usage", lambda **kw: []):
            bd_snap = W.board_deps_snapshot(
                ov_snap,
                t=now,
                ephemeral_recs=[],
                host_homes={"ext1": ("local", "ext1"), "t": ("local", "t")},
            )
        # 确认 board_deps_snapshot 保留了 deps_any
        ext_ln = next(ln for ln in bd_snap["lanes"] if ln["host"] == "ext1")
        self.assertEqual(ext_ln.get("deps_any"), {"mid_any": [["pa", "root_fail"]]})

        # 真实上游构造：overview._deps_board_payload -> 落盘 deps_board.json
        with mock.patch("labmon.overview._host_allowed_projects", lambda h: None):
            payload = O._deps_board_payload(hosts_cfg[1], bd_snap, [{"id": "pa", "lanes": []}], now, ov_snap)
        self.assertIsNotNone(payload)
        self.assertEqual(payload["lanes"][0].get("da"), 1)
        Path(self.w.p.deps_board).write_text(json.dumps(payload), encoding="utf-8")

        # worker 读取 deps_board.json 并运行 tick
        launched = []
        with mock.patch.object(self.w, "launch", _fake_launch_factory(self.w, launched)), \
             mock.patch.object(self.w, "alive_job", lambda j: True):
            self.w.tick(qs_local, True)
            # w_hard_down 跳过占格；w_any_down 正常 wait 占第 1 格；u_free 占第 2 格开跑！
            self.assertEqual(launched, ["u_free"])
            st = json.loads(Path(self.w.p.status).read_text(encoding="utf-8"))
            wmap = {w["name"]: w for w in st["waiting"]}
            self.assertEqual(wmap["w_hard_down"]["dep"], "failed")
            self.assertEqual(wmap["w_any_down"]["dep"], "wait")

    def test_rolling_upgrade_old_worker_unknown_edge_type_conservative(self):
        # 滚动升级兼容（P2 回归）：旧 worker（未报 deps2 能力）把 afterany=root_fail 也序列化成二元 deps 且无 deps_any；
        # 无论经同盘 peer_todo 还是跨盘 deps_board.json，新 worker 对未知边类型必须保守处理，绝不把仍可执行的 mid 及下游误判 failed 跳过窗口。
        now = time.time()
        # 1) 同盘 peer_todo 路径：旧 worker（无 deps2）上的 mid 写的是 afterany=root_fail，序列化后仅剩二元 deps
        qs_local = self.hosts.queues({
            "local": [
                "# labmon: par=2",
                "j_down|true   # gpus=0 est_min=10 after=mid",
                "u1|true   # gpus=0 est_min=10",
                "u2|true   # gpus=0 est_min=10",
            ],
        }, "pa")
        # 让 root_fail 失败
        self.w.hist = [{"project": "pa", "name": "root_fail", "rc": "1", "t1": now - 60}]
        old_todo = [{
            "project": "pa", "root": "/old/proj", "queue": "jobs/q.txt",
            "jobs": ["mid"], "deps": {"mid": [["pa", "root_fail"]]}, "gang": {}, "held": None, "par": 2,
        }]
        old_caps = [c for c in self.m.CAPS if c != self.m.DEPS_ANY_CAP]
        self.hosts.status("old_h", todo=old_todo, caps=old_caps)
        self.w.peer_t = 0.0
        launched = []
        with mock.patch.object(self.w, "launch", _fake_launch_factory(self.w, launched)), \
             mock.patch.object(self.w, "alive_job", lambda j: True):
            self.w.tick(qs_local, True)
            # mid 来自旧 worker 且无 deps2，不能把未知边当强依赖判死 -> j_down 保持正常 wait 占第 1 格，只放行 u1，不越格放行 u2！
            self.assertNotIn(("pa", "mid"), self.w.dead_deps)
            self.assertNotIn(("pa", "j_down"), self.w.dead_deps)
            self.assertEqual(launched, ["u1"])
            st = json.loads(Path(self.w.p.status).read_text(encoding="utf-8"))
            wmap = {w["name"]: w for w in st["waiting"]}
            self.assertEqual(wmap["j_down"]["dep"], "wait")

            # 远端升级为带 deps2 能力的新 worker，且 mid 确为强依赖 after=root_fail（无 deps_any） -> 立即判死跳过占格，放行 u2！
            self.hosts.status("old_h", todo=old_todo, caps=list(self.m.CAPS))
            self.w.peer_t = 0.0
            self.w.tick(qs_local, False)
            self.assertIn(("pa", "mid"), self.w.dead_deps)
            self.assertIn(("pa", "j_down"), self.w.dead_deps)
            self.assertEqual(launched, ["u1", "u2"])

        # 2) 跨盘 deps_board.json 路径：真实 board_deps_snapshot -> _deps_board_payload -> parse_deps_board
        ov_old = {
            "hosts": [
                {
                    "id": "ext_old", "online": True, "worker_up": True,
                    "status": {"t": now, "caps": old_caps, "todo": old_todo, "plan": {"t": now, "lanes": []}},
                },
                {
                    "id": "t", "online": True, "worker_up": True,
                    "status": {"t": now, "caps": list(self.m.CAPS), "todo": self.w.todo, "plan": {"t": now, "lanes": []}},
                },
            ],
        }
        bstate = Path(self.hosts.d, "board_state_old")
        pdir = bstate / "pa"
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "snapshot.json").write_text(json.dumps({
            "lanes": [{"id": "l1", "host": "ext_old"}],
            "jobs": [{"id": "root_fail", "lane": "l1", "status": "failed", "end_ts": now - 30}],
        }), encoding="utf-8")
        hosts_cfg = [
            {"id": "ext_old", "standalone": True, "data_root": "/ext_old/work", "worker_home": "/ext_old/home"},
            {"id": "t", "standalone": True, "data_root": "/t/work", "worker_home": "/t/home"},
        ]
        with mock.patch("labmon.waits.PJ.registered", lambda: ["pa"]), \
             mock.patch("labmon.waits.PJ.project_ids", lambda: ["pa"]), \
             mock.patch("labmon.waits.PJ.out_dir", lambda pid: bstate / pid), \
             mock.patch("labmon.waits.DB.query_usage", lambda **kw: []):
            bd_old = W.board_deps_snapshot(
                ov_old, t=now, ephemeral_recs=[],
                host_homes={"ext_old": ("local", "ext_old"), "t": ("local", "t")},
            )
        with mock.patch("labmon.overview._host_allowed_projects", lambda h: None):
            payload_old = O._deps_board_payload(hosts_cfg[1], bd_old, [{"id": "pa", "lanes": []}], now, ov_old)
        self.assertIsNotNone(payload_old)
        self.assertNotIn("da", payload_old["lanes"][0])
        parsed_old = WP.parse_deps_board(payload_old, now)
        self.assertFalse(parsed_old["lanes"][0]["deps_typed"])
        dd_old = self.m.dead_dep_closure(
            {("pa", "root_fail"): "failed", ("pa", "mid"): "pending", ("pa", "j_down"): "pending"},
            [
                ("pa", ["mid"], {"mid": [["pa", "root_fail"]]}, {}, 2, False),
                ("pa", ["j_down"], {"j_down": [["pa", "mid"]]}, {}, 2, True),
            ],
        )
        self.assertEqual(dd_old, {})

    def test_real_collect_pipeline_intrinsic_cycle_with_unknown_eta_wait_not_blocked(self):
        # P1 真实采集链路集成回归：Worker.tick -> status.json -> probe.worker_view -> collect.parse_gpu_queue -> waits._job_state_core
        # 1) par=2 清单含固有环 A <-> B + 正常等待 W（等另一车道无估时正在运行的 slow_up），车道无在跑且 W 无 ETA：
        #    A/B 判 blocked，W 必须保持 queued，绝不能因缺 ETA 被误判成并行窗口死锁！
        # 2) #334 真窗口死锁 [a(after=b), b(after=c), c] 走同一真实采集链路：ln["win_deadlock"] 为 True，窗口外 c 准确判 blocked。
        now = time.time()
        qs = self.hosts.queues({
            "up": ["slow_up|true   # gpus=0"],
            "par": [
                "# labmon: par=2",
                "A|true   # gpus=0 est_min=5 after=B",
                "B|true   # gpus=0 est_min=5 after=A",
                "W|true   # gpus=0 est_min=5 after=slow_up",
            ],
            "wlock": [
                "# labmon: par=2",
                "a1|true   # gpus=0 est_min=5 after=b1",
                "b1|true   # gpus=0 est_min=5 after=c1",
                "c1|true   # gpus=0 est_min=5",
            ],
        }, "pa")
        launched = []
        with mock.patch.object(self.w, "launch", _fake_launch_factory(self.w, launched)), \
             mock.patch.object(self.w, "alive_job", lambda j: True):
            self.w.tick(qs, True)
            self.assertEqual(launched, ["slow_up"])
            wv = P.worker_view(self.w.p.status, 180)
            k_par = os.path.normcase(os.path.normpath(os.path.join(qs[1]["root"], qs[1]["jobs"])))
            k_wl = os.path.normcase(os.path.normpath(os.path.join(qs[2]["root"], qs[2]["jobs"])))
            self.assertFalse(wv[k_par]["win_deadlock"])
            self.assertTrue(wv[k_wl]["win_deadlock"])

            # 经 collect.parse_gpu_queue 生成真实车道与任务快照
            raw_par = {
                "jobs": [
                    {"name": "A", "cmd": "true   # gpus=0 est_min=5 after=B"},
                    {"name": "B", "cmd": "true   # gpus=0 est_min=5 after=A"},
                    {"name": "W", "cmd": "true   # gpus=0 est_min=5 after=slow_up"},
                ],
                "marks": [], "current": [], "worker": wv[k_par],
            }
            ln_par, jobs_par = CL.parse_gpu_queue(raw_par, now)
            ln_par["id"], ln_par["host"], ln_par["label"] = "l_par", "t", "par"
            for j in jobs_par:
                j["lane"] = "l_par"
            self.assertFalse(ln_par.get("win_deadlock"))
            self.assertEqual(ln_par["dep"], "cycle")
            self.assertGreaterEqual(len(ln_par["bad"]), ln_par["par"])
            j_w = next(j for j in jobs_par if j["id"] == "W")
            self.assertIsNone(j_w.get("eta_ts"))
            self.assertEqual(ln_par["running_n"], 0)
            snap_par = {"hosts": [{"id": "t", "label": "t"}], "lanes": [ln_par], "jobs": jobs_par}
            self.assertEqual(W.job_state(snap_par, "A", [])["st"], "blocked")
            self.assertEqual(W.job_state(snap_par, "B", [])["st"], "blocked")
            self.assertEqual(W.job_state(snap_par, "W", [])["st"], "queued")

            # #334 真实窗口死锁经同一链路准确判 blocked
            raw_wl = {
                "jobs": [
                    {"name": "a1", "cmd": "true   # gpus=0 est_min=5 after=b1"},
                    {"name": "b1", "cmd": "true   # gpus=0 est_min=5 after=c1"},
                    {"name": "c1", "cmd": "true   # gpus=0 est_min=5"},
                ],
                "marks": [], "current": [], "worker": wv[k_wl],
            }
            ln_wl, jobs_wl = CL.parse_gpu_queue(raw_wl, now)
            ln_wl["id"], ln_wl["host"], ln_wl["label"] = "l_wl", "t", "wlock"
            for j in jobs_wl:
                j["lane"] = "l_wl"
            self.assertTrue(ln_wl.get("win_deadlock"))
            snap_wl = {"hosts": [{"id": "t", "label": "t"}], "lanes": [ln_wl], "jobs": jobs_wl}
            st_c1 = W.job_state(snap_wl, "c1", [])
            self.assertEqual(st_c1["st"], "blocked")
            self.assertIn("并行窗口已死锁", st_c1["text"])

            # 滚动升级兼容：旧版 worker status.json 未写 win_deadlock 键，但 why 含唯一窗口死锁标记 -> worker_view 仍正确置 True
            st_old = json.loads(Path(self.w.p.status).read_text(encoding="utf-8"))
            for w_item in st_old["waiting"]:
                w_item.pop("win_deadlock", None)
            old_sf = Path(self.hosts.d, "old_worker_status.json")
            old_sf.write_text(json.dumps(st_old), encoding="utf-8")
            wv_old = P.worker_view(str(old_sf), 180)
            self.assertFalse(wv_old[k_par]["win_deadlock"])
            self.assertTrue(wv_old[k_wl]["win_deadlock"])

    def test_waits_job_state_intrinsic_cycle_skip_vs_window_deadlock(self):
        # 衔接核对 waits._job_state_core（兼容无 win_deadlock 键的旧快照）：
        # 1) 固有显式环 A/B 占 len(bad)=2>=par=2，waiting 不含窗口死锁标记 -> A/B 判 blocked，u1（即使无 ETA）仍为 queued；
        # 2) #334 窗口死锁 -> 窗口外 u1 仍判 blocked（"并行窗口已死锁"）。
        ln_cyc = {
            "id": "p2", "host": "h1", "label": "p2", "par": 2, "dep": "cycle",
            "waiting": "依赖成环，谁也轮不到：A 等 B，B 等 A",
            "bad": {"A": "成环", "B": "成环"},
        }
        snap_active = {
            "hosts": [{"id": "h1", "label": "h1"}],
            "lanes": [ln_cyc],
            "jobs": [
                {"id": "A", "lane": "p2", "status": "queued"},
                {"id": "B", "lane": "p2", "status": "queued"},
                {"id": "u1", "lane": "p2", "status": "queued"},
            ],
        }
        self.assertEqual(W.job_state(snap_active, "A", [])["st"], "blocked")
        self.assertEqual(W.job_state(snap_active, "u1", [])["st"], "queued")

        ln_wlock = {
            "id": "p2w", "host": "h1", "label": "p2w", "par": 2, "dep": "cycle",
            "waiting": "依赖成环：窗口内任务均在等窗口外靠后的任务",
            "bad": {"A": "死锁", "B": "死锁"},
        }
        snap_wlock = {
            "hosts": [{"id": "h1", "label": "h1"}],
            "lanes": [ln_wlock],
            "jobs": [
                {"id": "A", "lane": "p2w", "status": "queued"},
                {"id": "B", "lane": "p2w", "status": "queued"},
                {"id": "u1", "lane": "p2w", "status": "queued"},
            ],
        }
        st_u1 = W.job_state(snap_wlock, "u1", [])
        self.assertEqual(st_u1["st"], "blocked")
        self.assertIn("并行窗口已死锁", st_u1["text"])

    def test_shared_list_edit_after_to_afterany_stale_peer_does_not_override(self):
        # 熔断清盘切面 A 回归（P1）：
        # 两台均声明 deps2 的同盘真实 worker 共同消费共享清单 q_sh；
        # 1) 初始 mid 写 after=root_fail，两台 tick 后均落盘 status.json；
        # 2) 将 q_sh 中的 mid 改为 afterany=root_fail，且本机 m1 对 mid 挂临时 deadline 暂缓（不立刻开跑），
        #    同伴 m2 尚未刷新旧 status.json（仍留旧 hard 边 after=root_fail）；
        # 3) 本机 m1 刷新后必须以本机最新拓扑为准，绝不被 m2 旧副本的 hard 压过 any，
        #    mid 与下游 d1/d2 不判死、d1/d2 保持正常 wait 占满 par=2 窗口，free1 不误跳过；
        # 4) 同步验证第 3 台未消费 q_sh 的 worker（按快照新鲜度选 m1）与 waits.board_deps_snapshot 同口径去重，
        #    以及不同路径的独立清单绝不被错合并。
        now = time.time()
        use_pool = os.name != "nt"
        sid = "demo" if use_pool else "domain"
        host_id = f"pool:{sid}" if use_pool else "domain"
        w1 = self.w
        w2 = self.hosts.worker("m2")
        w3 = self.hosts.worker("m3")
        sched_cfg = {"claim": [{"pool": sid, "projects": None if use_pool else ["pa"]}], **({"pool": sid} if use_pool else {})}
        for w in (w1, w2):
            Path(w.p.sched).write_text(json.dumps(sched_cfg), encoding="utf-8")
        q_sh, q_dn, q_priv = self.hosts.queues({
            "sh": ["root_fail|true   # gpus=0", "mid|true   # gpus=0 est_min=120 after=root_fail"],
            "dn": [
                "# labmon: par=2",
                "d1|true   # gpus=0 est_min=5 after=mid",
                "d2|true   # gpus=0 est_min=5 after=mid",
                "free1|true   # gpus=0 est_min=5",
            ],
            "priv": ["other_x|true   # gpus=0 after=root_fail"],
        }, "pa")
        for qx in (q_sh, q_dn, q_priv):
            os.makedirs(qx["state"], exist_ok=True)
        Path(q_sh["state"], "root_fail.failed").write_text("", encoding="utf-8")
        sh_dir = self.hosts.home / "hosts" / host_id / "shared"
        sh_dir.mkdir(parents=True, exist_ok=True)
        (sh_dir / (self.hosts.m.qslug(q_sh["root"], "jobs/q.txt") + ".json")).write_text(
            json.dumps({"root": q_sh["root"], "jobs": "jobs/q.txt", "project": "pa"}), encoding="utf-8",
        )
        m1_reg = self.hosts.home / "hosts" / "t" / "queues"
        m1_reg.mkdir(parents=True, exist_ok=True)
        (m1_reg / (self.hosts.m.qslug(q_dn["root"], "jobs/q.txt") + ".json")).write_text(
            json.dumps({"root": q_dn["root"], "jobs": "jobs/q.txt", "project": "pa"}), encoding="utf-8",
        )
        m2_reg = self.hosts.home / "hosts" / "m2" / "queues"
        m2_reg.mkdir(parents=True, exist_ok=True)
        (m2_reg / (self.hosts.m.qslug(q_priv["root"], "jobs/q.txt") + ".json")).write_text(
            json.dumps({"root": q_priv["root"], "jobs": "jobs/q.txt", "project": "pa"}), encoding="utf-8",
        )
        launched1, launched2 = [], []
        with mock.patch.object(w1, "launch", _fake_launch_factory(w1, launched1)), \
             mock.patch.object(w2, "launch", _fake_launch_factory(w2, launched2)), \
             mock.patch.object(w1, "alive_job", lambda j: True), \
             mock.patch.object(w2, "alive_job", lambda j: True):
            # 阶段 1：m2 先落盘旧拓扑（mid: after=root_fail，带 deps2 能力）
            w2.peer_t = 0
            w2.tick(w2.registry(), True)
            st2_old = json.loads(Path(w2.p.status).read_text(encoding="utf-8"))
            self.assertIn("deps2", st2_old.get("caps") or [])
            # 将 m2 状态时刻调早 20 秒，模拟滞后同伴快照
            st2_old["t"] = now - 20
            Path(w2.p.status).write_text(json.dumps(st2_old), encoding="utf-8")

            # 阶段 2：改写共享清单 q_sh，将 mid 从 after=root_fail 改为 afterany=root_fail；
            # 给 m1 挂临时 deadline（30 分钟）使 est_min=120 的 mid 暂缓，同时 m2 未刷新旧快照
            Path(q_sh["root"], "jobs", "q.txt").write_text(
                "root_fail|true   # gpus=0\nmid|true   # gpus=0 est_min=120 afterany=root_fail\n",
                encoding="utf-8",
            )
            Path(w1.p.overrides).write_text(json.dumps([{
                "id": "dl1", "kind": "deadline", "at": now + 1800, "until": now + 3600, "t": int(now), "why": "临时截止",
            }]), encoding="utf-8")
            w1.peer_t = 0
            w1.tick(w1.registry(), True)
            # 本机 m1 最新拓扑（afterany=root_fail）必须压过 m2 滞后旧副本的 hard 边
            self.assertNotIn(("pa", "mid"), w1.dead_deps)
            self.assertNotIn(("pa", "d1"), w1.dead_deps)
            self.assertNotIn(("pa", "d2"), w1.dead_deps)
            self.assertNotIn("free1", launched1)
            # 不同路径的独立清单 q_priv（other_x: after=root_fail）未被错合并，仍准确判死
            self.assertEqual(w1.dead_deps.get(("pa", "other_x")), ("failed", ("pa", "root_fail"), ("pa", "root_fail")))

            # 阶段 3：第 3 台不消费 q_sh 的 worker（w3）同时看到新鲜 m1 与滞后 m2：按新鲜度选 m1 的 afterany 拓扑
            st1_fresh = json.loads(Path(w1.p.status).read_text(encoding="utf-8"))
            st1_fresh["t"] = now - 1
            Path(w1.p.status).write_text(json.dumps(st1_fresh), encoding="utf-8")
            q_w3, = self.hosts.queues({"w3dn": ["# labmon: par=2", "w3a|true   # gpus=0 after=mid", "w3b|true   # gpus=0 after=mid", "w3free|true   # gpus=0"]}, "pa")
            os.makedirs(q_w3["state"], exist_ok=True)
            launched3 = []
            with mock.patch.object(w3, "launch", _fake_launch_factory(w3, launched3)), \
                 mock.patch.object(w3, "alive_job", lambda j: True):
                w3.peer_t = 0
                w3.tick([q_w3], True)
                self.assertNotIn(("pa", "mid"), w3.dead_deps)
                self.assertNotIn(("pa", "w3a"), w3.dead_deps)
                self.assertNotIn("w3free", launched3)

            # 阶段 4：waits.board_deps_snapshot 对同盘共享清单按新鲜度去重，仅下发新鲜 afterany 拓扑
            glob_snap = {
                "t": now,
                "hosts": [
                    {"id": "t", "label": "t", "online": True, "worker_up": True, "status": st1_fresh,
                     "caps": {"source": "ssh", "runner": "worker", "home": ["shared", "wh1"]}},
                    {"id": "m2", "label": "m2", "online": True, "worker_up": True, "status": st2_old,
                     "caps": {"source": "ssh", "runner": "worker", "home": ["shared", "wh1"]}},
                ],
            }
            bstate = Path(self.hosts.d, "bstate_dedup")
            pdir = bstate / "pa"
            pdir.mkdir(parents=True, exist_ok=True)
            (pdir / "snapshot.json").write_text(json.dumps({"generated": now, "hosts": [], "lanes": [], "jobs": []}), encoding="utf-8")
            with mock.patch("labmon.waits.PJ.registered", lambda: ["pa"]), \
                 mock.patch("labmon.waits.PJ.project_ids", lambda: ["pa"]), \
                 mock.patch("labmon.waits.PJ.out_dir", lambda pid: bstate / pid), \
                 mock.patch("labmon.waits.DB.query_usage", lambda **kw: []):
                bds = W.board_deps_snapshot(
                    glob_snap, t=now, ephemeral_recs=[],
                    host_homes={"t": ("shared", "wh1"), "m2": ("shared", "wh1")},
                )
            mid_lanes = [ln for ln in bds["lanes"] if "mid" in (ln.get("jobs") or [])]
            self.assertEqual(len(mid_lanes), 1, mid_lanes)
            self.assertEqual(mid_lanes[0]["host"], "t")
            self.assertIn("mid", mid_lanes[0].get("deps_any") or {})

    def test_remote_missing_dep_chain_propagates_to_local_skip(self):
        # 熔断清盘切面 C 回归（P2）：
        # 1) 单跳远端缺失链：m2 上 mid 依赖不存在的 typo，m1 上 par=2 清单 d1/d2 依赖 mid、后段 free1 无依赖；
        #    未满 DEP_MISS_S 前 d1/d2 保持 wait 占格不跳过；推进超过 DEP_MISS_S 后，m1 经闭包计时识别 typo 成熟缺失，
        #    跳过 d1/d2 并放行 free1；
        # 2) 两跳远端缺失链：m1(e1/e2 after=r1) -> m2(r1 after=r2) -> m3(r2 after=typo2) 同样在满 DEP_MISS_S 后跳过放行 free2；
        # 3) 安全护栏：未满 DEP_MISS_S 的新提交不误判缺失，且一旦新任务出现立即清除 dep_miss；过期离线同伴不触发缺失计时。
        t0 = time.time() - 500
        w1 = self.w
        w2 = self.hosts.worker("m2")
        w3 = self.hosts.worker("m3")
        q_m2, q_m3, q_m1 = self.hosts.queues({
            "m2q": ["mid|true   # gpus=0 after=typo", "r1|true   # gpus=0 after=r2", "fresh_mid|true   # gpus=0 after=brand_new"],
            "m3q": ["r2|true   # gpus=0 after=typo2"],
            "m1q": [
                "# labmon: par=2",
                "d1|true   # gpus=0 after=mid",
                "d2|true   # gpus=0 after=mid",
                "free1|true   # gpus=0",
            ],
        }, "pa")
        q_m1_2hop, q_m1_fresh = self.hosts.queues({
            "m1_2hop": [
                "# labmon: par=2",
                "e1|true   # gpus=0 after=r1",
                "e2|true   # gpus=0 after=r1",
                "free2|true   # gpus=0",
            ],
            "m1_fresh": [
                "# labmon: par=2",
                "f1|true   # gpus=0 after=fresh_mid",
                "f2|true   # gpus=0 after=fresh_mid",
                "free_hold|true   # gpus=0",
            ],
        }, "pa")
        for qx in (q_m2, q_m3, q_m1, q_m1_2hop, q_m1_fresh):
            os.makedirs(qx["state"], exist_ok=True)
        launched1, launched2, launched3 = [], [], []
        cur_t = [t0]
        with mock.patch("labmon.worker.common.time.time", side_effect=lambda: cur_t[0]), \
             mock.patch.object(w1, "launch", _fake_launch_factory(w1, launched1)), \
             mock.patch.object(w2, "launch", _fake_launch_factory(w2, launched2)), \
             mock.patch.object(w3, "launch", _fake_launch_factory(w3, launched3)), \
             mock.patch.object(w1, "alive_job", lambda j: True), \
             mock.patch.object(w2, "alive_job", lambda j: True), \
             mock.patch.object(w3, "alive_job", lambda j: True):
            # 时刻 T0：未满 DEP_MISS_S（120s），单跳、两跳与新提交均应保持 wait 占格，绝不提前跳过
            for w, qs in ((w3, [q_m3]), (w2, [q_m2]), (w1, [q_m1, q_m1_2hop, q_m1_fresh])):
                w.peer_t = -1e9
                w.tick(qs, True)
            self.assertEqual(launched1, [])
            self.assertEqual(w1.dead_deps, {})
            self.assertIn(("pa", "typo"), w1.dep_miss)
            self.assertIn(("pa", "typo2"), w1.dep_miss)
            self.assertIn(("pa", "brand_new"), w1.dep_miss)

            # 时刻 T0 + 30s：brand_new 在 m3 上新出现，应立即清除 dep_miss 且不误判缺失
            cur_t[0] = t0 + 30
            q_m3_new, = self.hosts.queues({"m3_new": ["brand_new|true   # gpus=0 after=r2"]}, "pa")
            os.makedirs(q_m3_new["state"], exist_ok=True)
            for w, qs in ((w3, [q_m3, q_m3_new]), (w2, [q_m2]), (w1, [q_m1, q_m1_2hop, q_m1_fresh])):
                w.peer_t = -1e9
                w.tick(qs, True)
            self.assertNotIn(("pa", "brand_new"), w1.dep_miss)
            self.assertEqual(launched1, [])

            # 时刻 T0 + DEP_MISS_S + 15s：远端 typo 与两跳 typo2 均满宽限期 -> m1 跳过 d1/d2 与 e1/e2 并放行 free1/free2；
            # brand_new 依赖 r2->typo2 亦随之传播，但先核对 d1/d2 与 e1/e2 的根因均为准确远端缺失任务
            cur_t[0] = t0 + self.hosts.m.DEP_MISS_S + 15
            for w, qs in ((w3, [q_m3]), (w2, [q_m2]), (w1, [q_m1, q_m1_2hop])):
                w.peer_t = -1e9
                w.tick(qs, True)
            self.assertEqual(w1.dead_deps.get(("pa", "mid")), ("missing", ("pa", "typo"), ("pa", "typo")))
            self.assertEqual(w1.dead_deps.get(("pa", "d1")), ("missing", ("pa", "mid"), ("pa", "typo")))
            self.assertEqual(w1.dead_deps.get(("pa", "d2")), ("missing", ("pa", "mid"), ("pa", "typo")))
            self.assertEqual(w1.dead_deps.get(("pa", "e1")), ("missing", ("pa", "r1"), ("pa", "typo2")))
            self.assertIn("free1", launched1)
            self.assertIn("free2", launched1)

            # 安全护栏：过期离线同伴（age > STATUS_STALE_S）里的远端缺失边绝不触发本机新缺失计时
            w4 = self.hosts.worker("m4")
            q_off, = self.hosts.queues({"offq": ["off_mid|true   # gpus=0 after=off_ghost"]}, "pa")
            os.makedirs(q_off["state"], exist_ok=True)
            w4.peer_t = -1e9
            w4.tick([q_off], True)
            st4 = json.loads(Path(w4.p.status).read_text(encoding="utf-8"))
            st4["t"] = cur_t[0] - (self.hosts.m.STATUS_STALE_S + 60)
            Path(w4.p.status).write_text(json.dumps(st4), encoding="utf-8")
            q_m1_off, = self.hosts.queues({"m1_off": ["# labmon: par=2", "g1|true   # gpus=0 after=off_mid", "g2|true   # gpus=0 after=off_mid", "free_off|true   # gpus=0"]}, "pa")
            os.makedirs(q_m1_off["state"], exist_ok=True)
            w1.peer_t = -1e9
            w1.tick([q_m1_off], True)
            self.assertNotIn(("pa", "off_ghost"), w1.dep_miss)
            self.assertNotIn(("pa", "off_mid"), w1.dead_deps)
            self.assertNotIn("free_off", launched1)


class DeadDepPreReviewRegressionTest(UnitBase):
    """#870 第 3 轮预审 5 项阻塞缺陷回归：远端多跳缺失只认同伴上报、死依赖不被单机暂缓遮蔽、
    同路径容器本地私有清单不跨机合并、共享清单未产出拓扑的副本不吞掉别的副本、跨盘车道引用的本机休眠项目懒读。"""

    def tearDown(self):
        for w in self.hosts.made:
            w.running.clear()
        super().tearDown()

    def _board(self, glob_snap, now, homes):
        """走真实 waits.board_deps_snapshot（项目快照为空、SQLite 用量为空）。"""
        bstate = Path(self.hosts.d, "bstate_%d" % len(list(Path(self.hosts.d).glob("bstate_*"))))
        (bstate / "pa").mkdir(parents=True, exist_ok=True)
        (bstate / "pa" / "snapshot.json").write_text(json.dumps({"generated": now, "hosts": [], "lanes": [], "jobs": []}), encoding="utf-8")
        with mock.patch("labmon.waits.PJ.registered", lambda: ["pa"]), \
             mock.patch("labmon.waits.PJ.project_ids", lambda: ["pa"]), \
             mock.patch("labmon.waits.PJ.out_dir", lambda pid: bstate / pid), \
             mock.patch("labmon.waits.DB.query_usage", lambda **kw: []):
            return W.board_deps_snapshot(glob_snap, t=now, ephemeral_recs=[], host_homes=homes)

    def test_remote_done_or_failed_upstream_never_misjudged_missing(self):
        # P1-1：m2 上 f0 已手工 .done（无用量记录）、r_mid(after=f0) 被截止暂缓健康等卡；f1 已 .failed、r_any(afterany=f1) 同样健康等着。
        # m2 的 todo 照样列着 r_mid -> f0、r_any -> f1 的边，m1 读不到 m2 清单的标记：m1 只经远端多跳到达 f0/f1，不得自行起算缺失，
        # 超过 DEP_MISS_S 后 m1 上 d1/d2(after=r_mid)、g1/g2(after=r_any) 仍正常等待占格，绝不误杀，free1/free2 不越过窗口
        t0 = time.time() - 500
        w1, w2 = self.w, self.hosts.worker("m2")
        q_m2a, q_m2b, q_dn, q_dn2 = self.hosts.queues({
            "m2a": ["f0|true   # gpus=0", "r_mid|true   # gpus=0 est_min=600 after=f0"],
            "m2b": ["f1|true   # gpus=0", "r_any|true   # gpus=0 est_min=600 afterany=f1"],
            "dn": ["# labmon: par=2", "d1|true   # gpus=0 after=r_mid", "d2|true   # gpus=0 after=r_mid", "free1|true   # gpus=0"],
            "dn2": ["# labmon: par=2", "g1|true   # gpus=0 after=r_any", "g2|true   # gpus=0 after=r_any", "free2|true   # gpus=0"],
        }, "pa")
        for qx in (q_m2a, q_m2b, q_dn, q_dn2):
            os.makedirs(qx["state"], exist_ok=True)
        Path(q_m2a["state"], "f0.done").write_text("", encoding="utf-8")
        Path(q_m2b["state"], "f1.failed").write_text("", encoding="utf-8")
        Path(w2.p.overrides).write_text(json.dumps([{
            "id": "dl2", "kind": "deadline", "at": t0 + 1800, "until": t0 + 3600, "t": int(t0), "why": "临时截止",
        }]), encoding="utf-8")
        launched1, launched2 = [], []
        cur_t = [t0]
        with mock.patch("labmon.worker.common.time.time", side_effect=lambda: cur_t[0]), \
             mock.patch.object(w1, "launch", _fake_launch_factory(w1, launched1)), \
             mock.patch.object(w2, "launch", _fake_launch_factory(w2, launched2)), \
             mock.patch.object(w1, "alive_job", lambda j: True), \
             mock.patch.object(w2, "alive_job", lambda j: True):
            for step in (0, 30, self.hosts.m.DEP_MISS_S + 60, 3 * self.hosts.m.DEP_MISS_S):
                cur_t[0] = t0 + step
                for w, qs in ((w2, [q_m2a, q_m2b]), (w1, [q_dn, q_dn2])):
                    w.peer_t = -1e9
                    w.tick(qs, step == 0)
                # m2 上 r_mid/r_any 健康等着（截止暂缓），todo 里仍列着指向 f0/f1 的边
                self.assertEqual(launched2, [])
                m2_deps = {n: ds for ln in w2.todo for n, ds in ln["deps"].items()}
                self.assertEqual(m2_deps.get("r_mid"), [["pa", "f0"]])
                self.assertEqual(m2_deps.get("r_any"), [["pa", "f1"]])
                self.assertNotIn(("pa", "f0"), w1.dep_miss)
                self.assertNotIn(("pa", "f1"), w1.dep_miss)
                for nm in ("r_mid", "r_any", "d1", "d2", "g1", "g2"):
                    self.assertNotIn(("pa", nm), w1.dead_deps, nm)
                self.assertEqual(launched1, [])
            st1 = json.loads(Path(w1.p.status).read_text(encoding="utf-8"))
            wmap = {w["name"]: w for w in st1["waiting"]}
            for nm in ("d1", "d2", "g1", "g2"):
                self.assertEqual(wmap[nm]["dep"], "wait", nm)

    def test_far_missing_published_only_by_direct_consumer(self):
        # P1-1 防回声：m1 经 m2 上报计时的远端多跳缺失 typo 参与 m1 判定，但不写进 m1 自己的 status.dep_miss；m2 改对后两边一起清掉
        t0 = time.time() - 500
        w1, w2 = self.w, self.hosts.worker("m2")
        q_m2, q_dn = self.hosts.queues({
            "m2": ["mid|true   # gpus=0 after=typo"],
            "dn": ["# labmon: par=2", "d1|true   # gpus=0 after=mid", "d2|true   # gpus=0 after=mid", "free1|true   # gpus=0"],
        }, "pa")
        for qx in (q_m2, q_dn):
            os.makedirs(qx["state"], exist_ok=True)
        launched1, launched2 = [], []
        cur_t = [t0]
        with mock.patch("labmon.worker.common.time.time", side_effect=lambda: cur_t[0]), \
             mock.patch.object(w1, "launch", _fake_launch_factory(w1, launched1)), \
             mock.patch.object(w2, "launch", _fake_launch_factory(w2, launched2)), \
             mock.patch.object(w1, "alive_job", lambda j: True), \
             mock.patch.object(w2, "alive_job", lambda j: True):
            for step in (0, self.hosts.m.DEP_MISS_S + 30):
                cur_t[0] = t0 + step
                for w, qs in ((w2, [q_m2]), (w1, [q_dn])):
                    w.peer_t = -1e9
                    w.tick(qs, step == 0)
            self.assertEqual(w1.dead_deps.get(("pa", "d1")), ("missing", ("pa", "mid"), ("pa", "typo")))
            self.assertIn("free1", launched1)
            self.assertIn(("pa", "typo"), w1.dep_miss)
            st1 = json.loads(Path(w1.p.status).read_text(encoding="utf-8"))
            self.assertNotIn(["pa", "typo"], [x[:2] for x in st1["dep_miss"]])
            st2 = json.loads(Path(w2.p.status).read_text(encoding="utf-8"))
            self.assertIn(["pa", "typo"], [x[:2] for x in st2["dep_miss"]])
            # m2 改对 after=（typo 不再被等）：下一轮两边都不再计时，m1 不靠自己旧值续命
            Path(q_m2["root"], "jobs", "q.txt").write_text("mid|true   # gpus=0 est_min=600\n", encoding="utf-8")
            cur_t[0] += 10
            for w, qs in ((w2, [q_m2]), (w1, [q_dn])):
                w.peer_t = -1e9
                w.tick(qs, False)
            self.assertNotIn(("pa", "typo"), w2.dep_miss)
            self.assertNotIn(("pa", "typo"), w1.dep_miss)

    def test_dead_dep_not_masked_by_deadline_real_pipeline(self):
        # P1-2：真实 Worker.tick -> probe.worker_view -> collect.parse_gpu_queue -> waits.job_state 对照：
        # 1) par=2 清单全是死依赖，其中 b3(est_min=120) 撞上 30 分钟截止：b3 仍按 failed 进 bad，车道 0/2 停摆，b3 判 blocked；
        # 2) par=2 清单 c1/c2 死依赖 + 健康 h1(est_min=120) 撞截止：h1 保持 dep=None、held=deadline，车道 active_wait 不判停摆，
        #    h1 为 queued，车道主项取死依赖、不带单机 held 文案
        now = time.time()
        rows_dead = ["# labmon: par=2", "b1|true   # gpus=0 est_min=5 after=prep_fail", "b2|true   # gpus=0 est_min=5 after=prep_fail",
                     "b3|true   # gpus=0 est_min=120 after=prep_fail"]
        rows_mix = ["# labmon: par=2", "c1|true   # gpus=0 est_min=5 after=prep_fail", "c2|true   # gpus=0 est_min=120 after=prep_fail",
                    "h1|true   # gpus=0 est_min=120"]
        qs = self.hosts.queues({"up": ["prep_fail|true   # gpus=0"], "alldead": rows_dead, "mix": rows_mix}, "pa")
        for qx in qs:
            os.makedirs(qx["state"], exist_ok=True)
        Path(qs[0]["state"], "prep_fail.failed").write_text("", encoding="utf-8")
        Path(self.w.p.overrides).write_text(json.dumps([{
            "id": "dl1", "kind": "deadline", "at": now + 1800, "until": now + 3600, "t": int(now), "why": "临时截止",
        }]), encoding="utf-8")
        launched = []
        with mock.patch.object(self.w, "launch", _fake_launch_factory(self.w, launched)), \
             mock.patch.object(self.w, "alive_job", lambda j: True):
            self.w.tick(qs, True)
        self.assertEqual(launched, [])
        st = json.loads(Path(self.w.p.status).read_text(encoding="utf-8"))
        wmap = {w["name"]: w for w in st["waiting"]}
        for nm in ("b1", "b2", "b3", "c1", "c2"):
            self.assertEqual(wmap[nm]["dep"], "failed", nm)
            self.assertIsNone(wmap[nm]["held"], nm)
        self.assertIn("prep_fail", wmap["b3"]["why"])
        self.assertIsNone(wmap["h1"]["dep"])
        self.assertEqual(wmap["h1"]["held"], "deadline")
        wv = P.worker_view(self.w.p.status, 180)

        def lane(q, rows, lid):
            k = os.path.normcase(os.path.normpath(os.path.join(q["root"], q["jobs"])))
            raw = {"jobs": [{"name": r.split("|")[0], "cmd": r.split("|", 1)[1]} for r in rows if "|" in r],
                   "marks": [], "current": [], "worker": wv[k]}
            ln, jobs = CL.parse_gpu_queue(raw, now)
            ln["id"], ln["host"], ln["label"] = lid, "t", lid
            for j in jobs:
                j["lane"] = lid
            return wv[k], ln, jobs

        v_dead, ln_dead, jobs_dead = lane(qs[1], rows_dead, "l_dead")
        self.assertEqual(set(v_dead["bad"]), {"b1", "b2", "b3"})
        self.assertFalse(v_dead.get("active_wait"))
        self.assertTrue(P.par_dead_dep_stall(ln_dead))
        snap_dead = {"hosts": [{"id": "t", "label": "t"}], "lanes": [ln_dead], "jobs": jobs_dead}
        for nm in ("b1", "b2", "b3"):
            self.assertEqual(W.job_state(snap_dead, nm, [])["st"], "blocked", nm)

        v_mix, ln_mix, jobs_mix = lane(qs[2], rows_mix, "l_mix")
        self.assertEqual(set(v_mix["bad"]), {"c1", "c2"})
        self.assertTrue(v_mix.get("active_wait"))
        self.assertIsNone(v_mix["held"])
        self.assertEqual(v_mix["dep"], "failed")
        self.assertIsNone(P.par_dead_dep_stall(ln_mix))
        snap_mix = {"hosts": [{"id": "t", "label": "t"}], "lanes": [ln_mix], "jobs": jobs_mix}
        self.assertEqual(W.job_state(snap_mix, "h1", [])["st"], "queued")
        self.assertEqual(W.job_state(snap_mix, "c2", [])["st"], "blocked")

    def test_same_path_container_local_lists_not_merged(self):
        # P1-3：同共享盘 HOME 的 m1、m2 各自登记同路径的容器本地私有清单（不在共享盘工作根下、也不是共享清单）：
        # worker 侧 m2 那份的 k2 -> fail2 边不被本机同路径清单去重吞掉，本机 dd1/dd2(after=k2) 照样判死跳过、free 开跑；
        # 看板侧两台同路径本地清单各列一份，共享盘工作根下的同路径清单仍只留一份
        now = time.time()
        loc = Path(tempfile.mkdtemp(prefix="lm_local_"))
        self.addCleanup(shutil.rmtree, loc, True)
        root = loc / "proj_local"
        (root / "jobs").mkdir(parents=True)
        (root / "jobs" / "q.txt").write_text("# labmon: par=2\ndd1|true   # gpus=0 after=k2\ndd2|true   # gpus=0 after=k2\nfree|true   # gpus=0\n",
                                            encoding="utf-8")
        q_loc = self.m.load_queue({"_slug": "loc", "root": str(root), "jobs": "jobs/q.txt", "project": "pa"})
        os.makedirs(q_loc["state"], exist_ok=True)
        self.assertFalse(self.m.on_shared_disk(str(root), None, self.w.shared_root()))
        self.hosts.usage("m2", [{"project": "pa", "name": "fail2", "rc": "1", "t0": now - 100, "t1": now - 50}])
        m2_lane = {"project": "pa", "root": str(root), "queue": "jobs/q.txt", "jobs": ["k2"], "deps": {"k2": [["pa", "fail2"]]},
                   "gang": {}, "held": None}
        self.hosts.status("m2", todo=[m2_lane], caps=list(self.m.CAPS))
        launched = []
        with mock.patch.object(self.w, "launch", _fake_launch_factory(self.w, launched)), \
             mock.patch.object(self.w, "alive_job", lambda j: True):
            self.w.tick([q_loc], True)
        self.assertEqual(self.w.dead_deps.get(("pa", "dd1")), ("failed", ("pa", "k2"), ("pa", "fail2")))
        self.assertEqual(launched, ["free"])

        st_m1 = {"t": now, "caps": list(self.m.CAPS), "plan": {"t": now, "lanes": []},
                 "todo": [{"project": "pa", "root": "/workspace/proj_local", "queue": "jobs/q.txt", "jobs": ["a1", "a2"],
                           "deps": {"a2": [["pa", "a1"]]}, "gang": {}, "held": None},
                          {"project": "pa", "root": "/srv/data1/proj", "queue": "jobs/q.txt", "jobs": ["s1", "s2"],
                           "deps": {"s2": [["pa", "s1"]]}, "gang": {}, "held": None}]}
        st_m2 = {"t": now - 5, "caps": list(self.m.CAPS), "plan": {"t": now, "lanes": []},
                 "todo": [{"project": "pa", "root": "/workspace/proj_local", "queue": "jobs/q.txt", "jobs": ["b1", "b2"],
                           "deps": {"b2": [["pa", "b1"]]}, "gang": {}, "held": None},
                          {"project": "pa", "root": "/srv/data1/proj", "queue": "jobs/q.txt", "jobs": ["s1", "s2"],
                           "deps": {"s2": [["pa", "s1"]]}, "gang": {}, "held": None}]}
        home = ("shared", "/srv/data1/labmon")
        snap = {"t": now, "hosts": [{"id": "m1", "online": True, "worker_up": True, "status": st_m1},
                                    {"id": "m2", "online": True, "worker_up": True, "status": st_m2}]}
        bds = self._board(snap, now, {"m1": home, "m2": home})
        loc_lanes = sorted((ln["host"], ln["jobs"], ln["deps"]) for ln in bds["lanes"] if ln["jobs"][0] in ("a1", "b1"))
        self.assertEqual(loc_lanes, [("m1", ["a1", "a2"], {"a2": [["pa", "a1"]]}), ("m2", ["b1", "b2"], {"b2": [["pa", "b1"]]})])
        self.assertEqual([ln["host"] for ln in bds["lanes"] if ln["jobs"][0] == "s1"], ["m1"])

    def test_shared_list_copy_without_topology_does_not_swallow(self):
        # P1-4：同一共享清单，更新鲜的 m1 只列着在跑的无依赖单行 j1（不产出拓扑），较旧的 m2 列着它认领的 y1、y2(after=y1)：
        # 看板取 m2 那份拓扑，不被 m1 占位吞掉；更新鲜副本也列着的行（清单改过、已无依赖）以更新鲜的为准去掉旧依赖
        now = time.time()
        sh = {"project": "pa", "root": "/srv/data1/proj", "queue": "jobs/q.txt", "shared": "demo", "gang": {}, "held": None}
        st_m1 = {"t": now, "caps": list(self.m.CAPS), "plan": {"t": now, "lanes": []}, "todo": [dict(sh, jobs=["j1"], deps={})]}
        st_m2 = {"t": now - 5, "caps": list(self.m.CAPS), "plan": {"t": now, "lanes": []},
                 "todo": [dict(sh, jobs=["y1", "y2"], deps={"y2": [["pa", "y1"]]})]}
        home = ("shared", "/srv/data1/labmon")
        snap = {"t": now, "hosts": [{"id": "m1", "online": True, "worker_up": True, "status": st_m1},
                                    {"id": "m2", "online": True, "worker_up": True, "status": st_m2}]}
        bds = self._board(snap, now, {"m1": home, "m2": home})
        self.assertEqual([(ln["host"], ln["jobs"], ln["deps"]) for ln in bds["lanes"]], [("m2", ["y1", "y2"], {"y2": [["pa", "y1"]]})])
        # 更新鲜的 m1 也列着 y2（清单把 y2 的 after= 删了）：m2 旧副本里 y2 的依赖去掉
        st_m1["todo"] = [dict(sh, jobs=["y2"], deps={})]
        bds = self._board(snap, now, {"m1": home, "m2": home})
        self.assertEqual([(ln["host"], ln["deps"]) for ln in bds["lanes"]], [("m2", {})])

    def test_cross_disk_lane_lazy_reads_local_sleeping_and_never_times_far_missing(self):
        # P2-5 + P1-1 跨盘：跨盘主机 far 的 X(after=ps/s1)、Y(after=f9)：s1 在本机已休眠清单里手工 .done（无用量记录），
        # f9 在 far 自己清单里手工标完（看板与本机都看不到）。本机 d1/d2(after=X)、e1/e2(after=Y)：
        # 跨盘展开须先于休眠懒读，s1 读成 done；f9 只经跨盘车道到达，本机不计时，超过 DEP_MISS_S 也不误杀 Y 与 e1/e2
        now = time.time()
        q_sl, q_dn = self.hosts.queues({
            "sl": ["s1|true   # gpus=0"],
            "dn": ["# labmon: par=2", "d1|true   # gpus=0 after=X", "d2|true   # gpus=0 after=X",
                   "e1|true   # gpus=0 after=Y", "e2|true   # gpus=0 after=Y", "free|true   # gpus=0"],
        }, "pa")
        q_sl = self.m.load_queue({"_slug": "sl", "root": q_sl["root"], "jobs": "jobs/q.txt", "project": "ps"})
        os.makedirs(q_sl["state"], exist_ok=True)
        os.makedirs(q_dn["state"], exist_ok=True)
        Path(q_sl["state"], "s1.done").write_text("", encoding="utf-8")
        q_sleep = dict(q_sl, sleeping=True, _reg={"_slug": "sl", "root": q_sl["root"], "jobs": "jobs/q.txt", "project": "ps"})
        far_todo = [{"project": "pa", "root": "/far/proj", "queue": "q.txt", "jobs": ["X", "Y"],
                     "deps": {"X": [["ps", "s1"]], "Y": [["pa", "f9"]]}, "gang": {}, "held": None, "par": 2}]
        snap = {"hosts": [{"id": "far", "online": True, "worker_up": True,
                           "status": {"t": now, "caps": list(self.m.CAPS), "todo": far_todo, "plan": {"t": now, "lanes": []}}}]}
        bds = self._board(snap, now, {"far": ("local", "far")})
        host_t = {"id": "t", "standalone": True, "data_root": "/t/work", "worker_home": "/t/home"}
        with mock.patch("labmon.overview._host_allowed_projects", lambda h: None):
            payload = O._deps_board_payload(host_t, bds, [{"id": "pa", "lanes": []}], now, snap)
        Path(self.w.p.deps_board).write_text(json.dumps(payload), encoding="utf-8")
        self.w.sleep_marks = {}
        self.w.queue_durs([q_dn])
        for dt in (0, self.m.DEP_MISS_S + 60):
            self.w.dep_state([q_dn, q_sleep], now + dt)
            self.assertIn(q_sleep["key"], self.w.sleep_marks)
            self.assertEqual(self.w.dep_idx.get(("ps", "s1")), "done")
            self.assertNotIn(("pa", "f9"), self.w.dep_miss)
            for nm in ("X", "Y", "d1", "e1"):
                self.assertNotIn(("pa", nm), self.w.dead_deps, nm)


class DeadDepScalePerfTest(UnitBase):
    """第 17 维性能回归用例：真实最坏规模（6 主机 × 16 清单 × 200 行 = 3200 节点）下严格线性 O(V + E)。"""

    def test_worst_case_dead_dep_closure_and_simulate_perf(self):
        # 构造 16 条清单 × 每条 200 行（共 3200 节点），每条清单前 100 行为 50 层 2 路传递死依赖 + 后 100 行为无依赖行
        n_lanes, n_rows = 16, 200
        dep_idx = {("pa", "root_fail"): "failed"}
        lanes = []
        for li in range(n_lanes):
            jobs, dmap, any_map = [], {}, {}
            for ri in range(n_rows):
                nm = f"l{li}_j{ri}"
                jobs.append(nm)
                dep_idx[("pa", nm)] = "pending"
                if ri == 0:
                    dmap[nm] = [["pa", "root_fail"]]
                elif ri < 100:
                    dmap[nm] = [["pa", f"l{li}_j{ri - 1}"]]
                elif ri == 100:
                    dmap[nm] = [["pa", "root_fail"]]
                    any_map[nm] = [["pa", "root_fail"]]
            lanes.append(("pa", jobs, dmap, any_map, 8))

        t0 = time.monotonic()
        dd = self.m.dead_dep_closure(dep_idx, lanes)
        dt_closure = time.monotonic() - t0
        self.assertEqual(len(dd), n_lanes * 100)
        self.assertNotIn(("pa", "l0_j100"), dd)  # afterany=root_fail 不判死
        # 3200 节点线性 O(V+E)，留足 CI 余量（实测仅数毫秒，上限 1.0s）
        self.assertLess(dt_closure, 1.0, f"dead_dep_closure 耗时过大: {dt_closure:.3f}s")

        # 推演：单条 par=16 混合清单（100 行传递死依赖 + 50 行无依赖）耗时回归
        now = time.time()
        self.cards(80000)
        snap = self.w.snapshot({})
        jobs_spec = []
        for ri in range(150):
            nm = f"l0_j{ri}"
            if ri == 0:
                h = self.m.hints("true   # gpus=0 est_min=5 after=root_fail")
            elif ri < 100:
                h = self.m.hints(f"true   # gpus=0 est_min=5 after=l0_j{ri - 1}")
            else:
                h = self.m.hints("true   # gpus=0 est_min=5")
            jobs_spec.append(self.w.job_spec(nm, h, {"vram": 0, "src": "", "ram": 0.5, "ram_src": "", "cpus": 1, "cpu_src": ""}, 5))
        q_sim = {"key": "q_perf", "kind": "queue", "project": "pa", "allowed": None, "since": now, "par": 16, "jobs": jobs_spec}
        t1 = time.monotonic()
        out, stuck = self.m.simulate(now, snap, [q_sim], set(), ends={}, dead={("pa", "root_fail")}, dead_deps=dd)
        dt_sim = time.monotonic() - t1
        self.assertEqual(len(out), 50)
        self.assertIn("q_perf", stuck)
        self.assertLess(dt_sim, 1.0, f"simulate 跳过死依赖耗时过大: {dt_sim:.3f}s")

    def test_real_requests_prep_dead_dep_chain_perf(self):
        # P1 热路径性能回归（复现单条 par=2、800 行、前 400 行直接/传递死依赖 + 后 400 行无依赖）：
        # 真实走 requests -> dep_state -> _refresh_par_reqs -> prep，断言不重复全图找环，耗时远低于 TICK=10s。
        lines = ["# labmon: par=2", "root_fail|true   # gpus=0 est_min=5", "d0|true   # gpus=0 est_min=5 after=root_fail"]
        for i in range(1, 400):
            lines.append(f"d{i}|true   # gpus=0 est_min=5 after=d{i - 1}")
        for i in range(400):
            lines.append(f"u{i}|true   # gpus=0 est_min=5")
        qs = self.hosts.queues({"big": lines}, "pa")
        os.makedirs(qs[0]["state"], exist_ok=True)
        Path(qs[0]["state"], "root_fail.failed").write_text("", encoding="utf-8")
        self.cards(80000)
        now = time.time()
        self.w.queue_durs(qs)

        calls = [0]
        p_mod = self.m.deps._P
        orig_pwb = p_mod.par_window_blocks

        def counted_pwb(*a, **kw):
            calls[0] += 1
            return orig_pwb(*a, **kw)

        t0 = time.monotonic()
        with mock.patch.object(p_mod, "par_window_blocks", counted_pwb):
            _, reqs = self.w.requests(qs, True)
            self.w.dep_state(qs, now, reqs)
            reqs = self.w._refresh_par_reqs(reqs, set(self.w.dead_deps))
            prep_snap = self.w.snapshot({})
            for r in reqs:
                self.w.prep(r, now, {}, snap=prep_snap)
        dt_failed = time.monotonic() - t0
        self.assertEqual(len(reqs), 402)
        self.assertEqual(sum(1 for r in reqs if r["dep"] and r["dep"][0] == "failed"), 400)
        self.assertEqual([r["name"] for r in reqs if not r["dep"]], ["u0", "u1"])
        self.assertLessEqual(calls[0], 1, f"par_window_blocks 不应重复调用: {calls[0]}")
        self.assertLess(dt_failed, 1.0, f"400 行传递 failed 链 requests->prep 耗时过大: {dt_failed:.3f}s")

        # 同样验证 400 行指向固有环 x <-> y 的传递 cycle 链：单轮构图与无环快速路径同样压在线性毫秒级
        clines = [
            "# labmon: par=2",
            "cx|true   # gpus=0 est_min=5 after=cy",
            "cy|true   # gpus=0 est_min=5 after=cx",
            "c0|true   # gpus=0 est_min=5 after=cx",
        ]
        for i in range(1, 398):
            clines.append(f"c{i}|true   # gpus=0 est_min=5 after=c{i - 1}")
        for i in range(400):
            clines.append(f"v{i}|true   # gpus=0 est_min=5")
        qs_c = self.hosts.queues({"bigc": clines}, "pa")
        self.w.queue_durs(qs_c)
        calls[0] = 0
        t1 = time.monotonic()
        with mock.patch.object(p_mod, "par_window_blocks", counted_pwb):
            _, reqs_c = self.w.requests(qs_c, True)
            self.w.dep_state(qs_c, now, reqs_c)
            reqs_c = self.w._refresh_par_reqs(reqs_c, set(self.w.dead_deps))
            prep_snap_c = self.w.snapshot({})
            for r in reqs_c:
                self.w.prep(r, now, {}, snap=prep_snap_c)
        dt_cyc = time.monotonic() - t1
        self.assertEqual(len(reqs_c), 402)
        self.assertEqual(sum(1 for r in reqs_c if r["dep"] and r["dep"][0] == "cycle"), 400)
        self.assertEqual([r["name"] for r in reqs_c if not r["dep"]], ["v0", "v1"])
        self.assertLessEqual(calls[0], 1, f"par_window_blocks 不应重复调用: {calls[0]}")
        self.assertLess(dt_cyc, 1.0, f"400 行传递 cycle 链 requests->prep 耗时过大: {dt_cyc:.3f}s")


if __name__ == "__main__":
    unittest.main()

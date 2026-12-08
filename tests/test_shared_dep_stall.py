"""Issue #869 回归与真实上游集成测试：
- worker.pure.DEAD_DEPS / probe.aggregate_lane_waiting / probe.par_dead_dep_stall 唯一实现；
- 算力池共享车道（readonly=True -> _shared_view -> collect.build）透传 dep/head/bad/cpu_wait、单机 held 隔离与成员机顺序无关；
- 并行窗口被 failed/missing/cycle 死依赖占满致 0/par 停摆时的 dep: 升级告警、api._lane_state 与 waits._job_state_core / _lane_cycle_alerts / wait_check 联动。
"""
from __future__ import annotations

import json
import os
import shlex
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from labmon import api as A
from labmon import caps as CP
from labmon import collect as C
from labmon import config as CF
from labmon import ephemeral as EP
from labmon import overview as O
from labmon import pool as PO
from labmon import probe as P
from labmon import projects as PJ
from labmon import store as DB
from labmon import waits as W
from labmon.state import save_json
from labmon.worker import ops as WOPS
from labmon.worker import pure as WP
from tests.fixtures import Hosts


def _make_shared_queue_dir(root: Path, lines: list[str], *, failed: tuple[str, ...] = (), done: tuple[str, ...] = (), paused: str | None = None) -> None:
    (root / "jobs").mkdir(parents=True, exist_ok=True)
    (root / "state").mkdir(parents=True, exist_ok=True)
    (root / "logs").mkdir(parents=True, exist_ok=True)
    (root / "jobs" / "q.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    (root / "jobs" / "q.env").write_text("QUEUE_STATE=state\nQUEUE_LOGS=logs\n", encoding="utf-8")
    for name in done:
        (root / "state" / f"{name}.done").write_text("", encoding="utf-8")
    for name in failed:
        (root / "state" / f"{name}.failed").write_text("", encoding="utf-8")
    if paused is not None:
        (root / "state" / "paused").write_text(paused, encoding="utf-8")


def _member_entry(hid: str, root: Path, jobs: str, waiting: list[dict], *, par: int = 2, pid: str = "demo", project: str = "p1", t: float = 1000.0) -> dict:
    return {
        "id": hid,
        "label": f"{hid}（A100）",
        "ok": True,
        "worker_up": True,
        "status": {
            "t": t,
            "shared_pools": [pid],
            "shared_scope": {pid: None},
            "shared_lists": [{"root": str(root), "jobs": jobs, "project": project, "pool": pid, "par": par, "fc": True}],
            "waiting": waiting,
            "plan": {"t": t, "lanes": []},
        },
    }


def _build_shared_snap(root: Path, wst: dict, *, out_dir: Path, t: float, par: int = 2, pid: str = "demo", project: str = "p1") -> dict:
    """用真实上游 config.load + config.with_queues + probe.queue_gpu_queue(readonly=True) + collect.build 走完共享车道采集全链路。"""
    hosts_file = out_dir / "hosts.toml"
    hosts_file.write_text(
        '[[hosts]]\nid = "m1"\nlabel = "m1（A100）"\nworker_home = "/shared/wh"\n'
        '[[hosts]]\nid = "m2"\nlabel = "m2（A100）"\nworker_home = "/shared/wh"\n'
        f'[pools.{pid}]\nlabel = "算力池 {pid}"\nhosts = ["m1", "m2"]\n',
        encoding="utf-8",
    )
    q_spec = {"id": "pool_lane", "type": "gpu_queue", "root": str(root), "jobs": "jobs/q.txt", "logs": "logs", "readonly": True, "me": "m1"}
    raw_q = P.queue_gpu_queue(q_spec)
    probes = {
        f"pool:{pid}": (None, None),
        "m1": ({"t": t, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"pool_lane": raw_q}, "errors": []}, None),
    }
    toml_txt = f'id = "{project}"\ntitle = "测试项目"\ninterval = 60\n'
    with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hosts_file)}):
        base_cfg = CF.load(out_dir / "monitor.toml", text=toml_txt)
        cfg = CF.with_queues(base_cfg, [{
            "id": "pool_lane", "name": "共享队列", "host": f"pool:{pid}",
            "type": "gpu_queue", "root": str(root), "jobs": "jobs/q.txt", "logs": "logs",
            "reg_shared": pid, "project": project,
        }])
        glob_snap = {"t": t, "hosts": list(wst.values())}
        with mock.patch.object(C.PO, "claim_view", return_value={"live": set(wst), "returned": set()}), \
             mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
            return C.build(cfg, probes, out_dir, glob_snap=glob_snap)


class AggregateAndStallUnitTest(unittest.TestCase):
    def test_dead_deps_single_source_and_probe_mirror(self):
        # 唯一权威定义在 worker.pure.DEAD_DEPS，看板侧直接引用同一对象，探针单文件保持同值镜像
        self.assertEqual(WP.DEAD_DEPS, ("cycle", "failed", "missing"))
        self.assertEqual(P.DEAD_DEPS, WP.DEAD_DEPS)
        self.assertIs(C.DEAD_DEPS, WP.DEAD_DEPS)
        self.assertIs(W.DEAD_DEPS, WP.DEAD_DEPS)
        self.assertIs(PO.DEAD_DEPS, WP.DEAD_DEPS)
        # api._lane_state 在 cycle 停摆时不建议 queue retry，且提示 --cascade-after --dry-run
        cyc_state = A._lane_state({"par": 2, "dep": "cycle", "bad": {"c1": "环", "c2": "环"}, "running_n": 0, "unfinished": 3})
        self.assertIn("依赖死锁占满", cyc_state)
        self.assertIn("labmon queue rm --cascade-after --dry-run", cyc_state)
        self.assertNotIn("labmon queue retry", cyc_state)

    def test_aggregate_priority_and_shared_determinism(self):
        items = [
            {"name": "j_norm", "why": "显存不够", "dep": None, "cpu_wait": 660},
            {"name": "j_wait", "why": "等 prep 跑完", "dep": "wait", "cpu_wait": None},
            {"name": "j_miss", "why": "找不到等的 ghost", "dep": "missing", "cpu_wait": 900},
            {"name": "j_fail", "why": "等的 prep 跑失败了", "dep": "failed", "cpu_wait": 720},
        ]
        # 严重度：failed > missing > 普通等待；cpu 取最大值
        agg1 = P.aggregate_lane_waiting(items, shared=True)
        agg2 = P.aggregate_lane_waiting(list(reversed(items)), shared=True)
        self.assertEqual(agg1, agg2)
        self.assertEqual((agg1["dep"], agg1["head"], agg1["wait"], agg1["cpu"]), ("failed", "j_fail", "等的 prep 跑失败了", 900))
        self.assertEqual(agg1["bad"], {"j_miss": "找不到等的 ghost", "j_fail": "等的 prep 跑失败了"})
        self.assertIsNone(agg1["held"])
        self.assertIsNone(agg1["held_t"])

        # cycle 严重度高于 failed；#334 窗口死锁优先于局部固有环
        items_cyc = items + [
            {"name": "j_cyc", "why": "依赖成环", "dep": "cycle"},
            {"name": "j_wl", "why": "依赖成环：窗口内任务均在等窗口外靠后的任务", "dep": "cycle", "win_deadlock": True},
        ]
        agg_c = P.aggregate_lane_waiting(items_cyc, shared=True)
        self.assertEqual((agg_c["dep"], agg_c["head"], agg_c["win_deadlock"], agg_c["active_wait"]), ("cycle", "j_wl", True, True))

        # 多主机视角差：m1 报 b1/b2 failed，m2 对同一 b1/b2 仍在宽限期报 wait -> 不算健康任务活跃等待（active_wait=False）
        agg_same = P.aggregate_lane_waiting([
            {"name": "b1", "why": "等的 p0 跑失败了", "dep": "failed"},
            {"name": "b2", "why": "等的 p0 跑失败了", "dep": "failed"},
            {"name": "b1", "why": "还没见到 p0", "dep": "wait"},
            {"name": "b2", "why": "还没见到 p0", "dep": "wait"},
        ], shared=True)
        self.assertFalse(agg_same["active_wait"])

        # 若有不属于 bad 的健康任务滑入窗口等待 -> active_wait=True
        agg_other = P.aggregate_lane_waiting([
            {"name": "b1", "why": "等的 p0 跑失败了", "dep": "failed"},
            {"name": "free1", "why": "等 slow_up", "dep": "wait"},
        ], shared=True)
        self.assertTrue(agg_other["active_wait"])

        # 无 bad 时优先正常排队等待项（dep is None），再回退 dep == "wait"
        agg_n = P.aggregate_lane_waiting([
            {"name": "z_wait", "why": "等前置", "dep": "wait"},
            {"name": "a_vram", "why": "显存不够", "dep": None},
        ], shared=True)
        self.assertEqual((agg_n["dep"], agg_n["head"], agg_n["wait"]), (None, "a_vram", "显存不够"))

    def test_aggregate_shared_isolates_host_held(self):
        # 一台成员机 drain（held），另一台正常：只聚合非 held 条目，不污染全池
        items = [
            {"name": "j1", "why": "这台不放新任务（drain）", "dep": None, "held": "drain"},
            {"name": "j2", "why": "等的 p0 跑失败了", "dep": "failed", "held": None},
        ]
        agg = P.aggregate_lane_waiting(items, ovt={"drain": 1234}, shared=True)
        self.assertEqual((agg["dep"], agg["head"], agg["held"], agg["held_t"]), ("failed", "j2", None, None))

        # 即使全员被 held，也不把单机 held/held_t 透传给共享车道
        all_held = [
            {"name": "j1", "why": "本机已排空", "dep": None, "held": "drain"},
            {"name": "j2", "why": "截止前跑不完", "dep": None, "held": "deadline"},
        ]
        agg_h = P.aggregate_lane_waiting(all_held, ovt={"drain": 1234, "deadline": 5678}, shared=True)
        self.assertIsNone(agg_h["held"])
        self.assertIsNone(agg_h["held_t"])
        self.assertEqual(agg_h["head"], "j1")

        # 共享车道隔离单机 held 文案的同时，必须保留被 deadline/drain 暂缓的健康具名行的 active_wait（#870）
        mixed_deadline = [
            {"name": "b1", "why": "等的 p0 跑失败了", "dep": "failed", "held": None},
            {"name": "b2", "why": "等的 p0 跑失败了", "dep": "failed", "held": None},
            {"name": "h1", "why": "截止前跑不完", "dep": None, "held": "deadline"},
        ]
        agg_dl = P.aggregate_lane_waiting(mixed_deadline, ovt={"deadline": 5678}, shared=True)
        self.assertEqual((agg_dl["dep"], agg_dl["head"], agg_dl["held"], agg_dl["held_t"]), ("failed", "b1", None, None))
        self.assertTrue(agg_dl["active_wait"])

        # 若被 held 暂缓的仅是同一批已在 bad 中的死依赖任务（无额外健康行），active_wait 仍为 False
        only_bad_held = [
            {"name": "b1", "why": "等的 p0 跑失败了", "dep": "failed", "held": None},
            {"name": "b2", "why": "等的 p0 跑失败了", "dep": "failed", "held": None},
            {"name": "b1", "why": "本机 drain", "dep": None, "held": "drain"},
        ]
        agg_bh = P.aggregate_lane_waiting(only_bad_held, ovt={"drain": 1234}, shared=True)
        self.assertFalse(agg_bh["active_wait"])

        # 单机模式（shared=False）照常透传 held 与 held_t
        agg_single = P.aggregate_lane_waiting(all_held, ovt={"drain": 1234}, shared=False)
        self.assertEqual((agg_single["held"], agg_single["held_t"]), ("drain", 1234))

    def test_par_dead_dep_stall_boundaries_and_legacy_compat(self):
        # par=1、dep=wait、running_n>0、bad<par 均不命中
        self.assertIsNone(P.par_dead_dep_stall({"par": 1, "dep": "failed", "bad": {"a": "x"}, "running_n": 0, "unfinished": 3}))
        self.assertIsNone(P.par_dead_dep_stall({"par": 2, "dep": "wait", "bad": {"a": "x", "b": "x"}, "running_n": 0, "unfinished": 3}))
        self.assertIsNone(P.par_dead_dep_stall({"par": 2, "dep": "failed", "bad": {"a": "x", "b": "x"}, "running_n": 1, "unfinished": 4}))
        self.assertIsNone(P.par_dead_dep_stall({"par": 2, "dep": "failed", "bad": {"a": "x"}, "running_n": 0, "unfinished": 4}))

        # 跳过死依赖后有健康任务在活跃窗口等待（active_wait=True 且非 #334 窗口死锁）不判停摆
        self.assertIsNone(P.par_dead_dep_stall({"par": 2, "dep": "failed", "bad": {"a": "x", "b": "y"}, "running_n": 0, "unfinished": 3, "active_wait": True}))
        self.assertIsNone(P.par_dead_dep_stall({"par": 2, "dep": "cycle", "bad": {"a": "x", "b": "y"}, "running_n": 0, "unfinished": 3, "active_wait": True}))
        # 若显式触发 #334 窗口死锁，仍命中停摆
        self.assertEqual(
            P.par_dead_dep_stall({"par": 2, "dep": "cycle", "bad": {"a": "x", "b": "y"}, "running_n": 0, "unfinished": 3, "active_wait": True, "win_deadlock": True}),
            {"dep": "cycle", "par": 2, "bad_n": 2, "behind": 1, "running_n": 0},
        )

        # 命中并正确计算 behind
        st = P.par_dead_dep_stall({"par": 2, "dep": "failed", "bad": {"a": "x", "b": "y"}, "running_n": 0, "unfinished": 5})
        self.assertEqual(st, {"dep": "failed", "par": 2, "bad_n": 2, "behind": 3, "running_n": 0})

        # 兼容旧快照缺 unfinished 与 running_n 简写
        legacy = P.par_dead_dep_stall({"par": 3, "dep": "cycle", "bad": {"a": "x", "b": "y", "c": "z"}})
        self.assertEqual(legacy, {"dep": "cycle", "par": 3, "bad_n": 3, "behind": 0, "running_n": 0})


class SharedDepStallIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name) / "proj"
        self.out = Path(self.tmp.name) / "out_build"
        self.out.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        DB.close_all()
        self.tmp.cleanup()

    def test_shared_lane_dep_stall_full_pipeline_and_rewake(self):
        now = time.time()
        _make_shared_queue_dir(
            self.root,
            [
                "# par=2",
                "prep|echo fail",
                "b1|echo b1  # after=prep",
                "b2|echo b2  # after=prep",
                "free1|echo free1",
                "free2|echo free2",
            ],
            failed=("prep",),
        )
        # 阶段 1：仅 1 行阻塞（未占满 par=2 窗口），m1 正常报 b1 失败依赖，m2 被 drain 不污染全池
        w_m1_partial = [
            {"root": str(self.root), "queue": "jobs/q.txt", "name": "b1", "dep": "failed", "why": "等的 prep 跑失败了"},
            {"root": str(self.root), "queue": "jobs/q.txt", "name": "free1", "dep": None, "why": "显存不够", "cpu_wait": 720},
        ]
        w_m2_drain = [
            {"root": str(self.root), "queue": "jobs/q.txt", "name": "b1", "dep": None, "held": "drain", "why": "本机 drain"},
        ]
        wst_partial = {
            "m1": _member_entry("m1", self.root, "jobs/q.txt", w_m1_partial, par=2, t=now),
            "m2": _member_entry("m2", self.root, "jobs/q.txt", w_m2_drain, par=2, t=now),
        }
        snap1 = _build_shared_snap(self.root, wst_partial, out_dir=self.out, t=now, par=2)
        ln1 = snap1["lanes"][0]
        self.assertEqual((ln1["dep"], ln1["head"], ln1["cpu_wait"]), ("failed", "b1", 720))
        self.assertEqual(ln1["bad"], {"b1": "等的 prep 跑失败了"})
        self.assertIsNone(ln1.get("held"))
        self.assertIsNone(ln1.get("paused"))
        dep_al1 = [a for a in snap1["alerts"] if a["key"].startswith("dep:")]
        cpu_al1 = [a for a in snap1["alerts"] if a["key"].startswith("cpu:")]
        self.assertEqual([a["key"] for a in dep_al1], ["dep:pool_lane:b1:failed"])
        self.assertEqual(len(cpu_al1), 1)
        self.assertIn("因 CPU 被挡 12 分钟", cpu_al1[0]["msg"])
        # 局部阻塞时，b1 判 blocked，后段无依赖行 free1 仍为 queued
        self.assertEqual(W._job_state_core(snap1, "b1", [])["st"], "blocked")
        self.assertEqual(W._job_state_core(snap1, "free1", [])["st"], "queued")
        self.assertIn("队首等的任务跑失败了", A._lane_state(ln1))

        # 阶段 2：恶化为 2 行死依赖占满 par=2 窗口（0/2 停摆，连带堵死后段 free1/free2 共 2 行）
        w_m1_full = [
            {"root": str(self.root), "queue": "jobs/q.txt", "name": "b2", "dep": "failed", "why": "等的 prep 跑失败了"},
            {"root": str(self.root), "queue": "jobs/q.txt", "name": "b1", "dep": "failed", "why": "等的 prep 跑失败了"},
        ]
        wst_full = {
            "m2": _member_entry("m2", self.root, "jobs/q.txt", w_m2_drain, par=2, t=now),
            "m1": _member_entry("m1", self.root, "jobs/q.txt", w_m1_full, par=2, t=now),
        }
        snap2 = _build_shared_snap(self.root, wst_full, out_dir=self.out, t=now, par=2)
        ln2 = snap2["lanes"][0]
        self.assertEqual((ln2["dep"], ln2["head"], ln2["unfinished"], ln2["running_n"]), ("failed", "b1", 4, 0))
        self.assertEqual(set(ln2["bad"]), {"b1", "b2"})
        dep_al2 = [a for a in snap2["alerts"] if a["key"].startswith("dep:")]
        self.assertEqual([a["key"] for a in dep_al2], ["dep:pool_lane:b1:stall:failed"])
        self.assertIn("0/2 整条车道停摆，连带堵死后段 2 行无法放行", dep_al2[0]["msg"])
        self.assertIn(f"labmon queue retry pool:demo jobs/q.txt --project p1 --root {shlex.quote(str(self.root))} --job prep", dep_al2[0]["msg"])
        self.assertIn(f"labmon queue rm pool:demo jobs/q.txt --project p1 --root {shlex.quote(str(self.root))} --job <阻塞任务>", dep_al2[0]["msg"])

        # api._lane_state 明确写出并行窗口停摆与连带堵死行数
        st_text = A._lane_state(ln2)
        self.assertIn("并行窗口已被 2 行不可自愈依赖占满（0/2 停摆，连带堵死后段 2 行无法放行", st_text)

        # waits._job_state_core 对后段无依赖行 free1 准确判 blocked
        jst = W._job_state_core(snap2, "free1", [])
        self.assertEqual(jst["st"], "blocked")
        self.assertIn("0/2 停摆，连带堵死后段 2 行", jst["blocked_why"])

        # waits.wait_check：从阶段 1 恶化到阶段 2 时，新 key 再次唤醒 labmon wait
        out_dir = Path(self.tmp.name) / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        sf = Path(self.tmp.name) / "wait_state.json"
        ov = Path(self.tmp.name) / "overview.json"
        save_json(ov, {"wake": []})
        cfg = {"id": "p1", "interval": 60, "alerts": {"stale_min": 10}}
        save_json(out_dir / "snapshot.json", snap1)
        with mock.patch.object(W.PJ, "archived_msg", return_value=None):
            w1 = W.wait_check(cfg, out_dir, sf, ov)
            self.assertIn("dep:pool_lane:b1:failed", w1)
            save_json(out_dir / "snapshot.json", snap2)
            w2 = W.wait_check(cfg, out_dir, sf, ov)
            self.assertIn("dep:pool_lane:b1:stall:failed", w2)

    def test_shared_lane_paused_suppresses_dep_and_cpu(self):
        now = time.time()
        _make_shared_queue_dir(self.root, ["# par=2", "b1|echo b1"], paused="人工暂停")
        wst = {
            "m1": _member_entry("m1", self.root, "jobs/q.txt", [
                {"root": str(self.root), "queue": "jobs/q.txt", "name": "b1", "dep": "failed", "why": "等的 prep 跑失败了", "cpu_wait": 900},
            ], par=2, t=now),
        }
        snap = _build_shared_snap(self.root, wst, out_dir=self.out, t=now, par=2)
        ln = snap["lanes"][0]
        self.assertEqual(ln["paused"], "人工暂停")
        self.assertIsNone(ln["dep"])
        self.assertIsNone(ln["head"])
        self.assertEqual(ln["bad"], {})
        self.assertIsNone(ln["cpu_wait"])
        self.assertFalse(any(a["key"].startswith(("dep:", "cpu:")) for a in snap["alerts"]))

    def test_shared_lane_cycle_stall_dedup_and_behind_count(self):
        now = time.time()
        _make_shared_queue_dir(
            self.root,
            ["# par=2", "c1|echo 1  # after=c2", "c2|echo 2  # after=tail1", "tail1|echo 3"],
        )
        wst = {
            "m1": _member_entry("m1", self.root, "jobs/q.txt", [
                {"root": str(self.root), "queue": "jobs/q.txt", "name": "c1", "dep": "cycle", "win_deadlock": True,
                 "why": "依赖成环：窗口内任务均在等窗口外靠后的任务（c1 等 c2，c2 等 tail1）"},
                {"root": str(self.root), "queue": "jobs/q.txt", "name": "c2", "dep": "cycle", "win_deadlock": True,
                 "why": "依赖成环：窗口内任务均在等窗口外靠后的任务（c2 等 tail1）"},
            ], par=2, t=now),
        }
        snap = _build_shared_snap(self.root, wst, out_dir=self.out, t=now, par=2)
        dep_al = [a for a in snap["alerts"] if a["key"].startswith("dep:")]
        self.assertEqual([a["key"] for a in dep_al], ["dep:pool_lane:c1:stall:cycle"])

        # waits._lane_cycle_alerts 补充连带停摆行数，且 wait_check 仍按 :cycle 去重
        cycs, lids = W._lane_cycle_alerts(snap)
        self.assertEqual(lids, {"pool_lane"})
        self.assertEqual(len(cycs), 1)
        cyc_msg = next(iter(cycs.values()))
        self.assertIn("0/2 停摆，连带堵死后段 1 行无法放行", cyc_msg)

        out_dir = Path(self.tmp.name) / "out_cyc"
        out_dir.mkdir(parents=True, exist_ok=True)
        sf = Path(self.tmp.name) / "wait_cyc.json"
        ov = Path(self.tmp.name) / "ov_cyc.json"
        save_json(ov, {"wake": []})
        save_json(out_dir / "snapshot.json", snap)
        cfg = {"id": "p1", "interval": 60, "alerts": {"stale_min": 10}}
        with mock.patch.object(W.PJ, "archived_msg", return_value=None):
            got = W.wait_check(cfg, out_dir, sf, ov)
        self.assertEqual(list(got.keys()), list(cycs.keys()))

        # waits._job_state_core 兼容 cycle 的“并行窗口已死锁”文案
        jst = W._job_state_core(snap, "tail1", [])
        self.assertEqual(jst["st"], "blocked")
        self.assertIn("并行窗口已死锁", jst["blocked_why"])

    def test_single_host_missing_dep_stall_via_worker_view(self):
        now = time.time()
        _make_shared_queue_dir(
            self.root,
            ["# par=2", "m1|echo 1  # after=ghost", "m2|echo 2  # after=ghost", "ok1|echo 3"],
        )
        st_file = Path(self.tmp.name) / "status.json"
        st_file.write_text(json.dumps({
            "t": now,
            "queues": [{"root": str(self.root), "jobs": "jobs/q.txt", "par": 2}],
            "waiting": [
                {"root": str(self.root), "queue": "jobs/q.txt", "name": "m1", "dep": "missing", "why": "找不到等的 ghost"},
                {"root": str(self.root), "queue": "jobs/q.txt", "name": "m2", "dep": "missing", "why": "找不到等的 ghost"},
            ],
        }), encoding="utf-8")
        wv = P.worker_view(str(st_file), 180)
        k = os.path.normcase(os.path.normpath(os.path.join(str(self.root), "jobs/q.txt")))
        raw_q = P.queue_gpu_queue({"id": "q1", "type": "gpu_queue", "root": str(self.root), "jobs": "jobs/q.txt", "logs": "logs", "worker": wv[k], "me": "h1"})
        toml_txt = (
            'id = "p1"\n'
            'title = "单机测试"\n'
            'interval = 60\n'
            '[[hosts]]\nid = "h1"\nlabel = "h1（A100）"\n'
            f'[[queues]]\nid = "q1"\nname = "单机并行"\nhost = "h1"\ntype = "gpu_queue"\nroot = "{self.root.as_posix()}"\njobs = "jobs/q.txt"\nlogs = "logs"\n'
        )
        cfg = CF.load(self.out / "monitor_single.toml", text=toml_txt)
        with mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
            snap = C.build(cfg, {"h1": ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"q1": raw_q}, "errors": []}, None)}, self.out)
        dep_al = [a for a in snap["alerts"] if a["key"].startswith("dep:")]
        self.assertEqual([a["key"] for a in dep_al], ["dep:q1:m1:stall:missing"])
        self.assertIn("0/2 整条车道停摆，连带堵死后段 1 行无法放行", dep_al[0]["msg"])
        self.assertEqual(W._job_state_core(snap, "ok1", [])["st"], "blocked")

    def test_dep_stall_retry_cmd_cross_lane_and_cross_project(self):
        # P2 回归：after= 指向其他清单或跨项目失败任务时，retry 命令指向真实上游车道或保留上游占位符，不误套下游清单
        now = time.time()
        root_up = Path(self.tmp.name) / "proj_up"
        root_dn = Path(self.tmp.name) / "proj_dn"
        _make_shared_queue_dir(root_up, ["prep|echo fail"], failed=("prep",))
        (root_up / "jobs" / "prepare.txt").write_text("prep|echo fail\n", encoding="utf-8")
        (root_up / "jobs" / "prepare.env").write_text("QUEUE_STATE=state\nQUEUE_LOGS=logs\n", encoding="utf-8")
        _make_shared_queue_dir(
            root_dn,
            ["# par=2", "b1|echo 1  # after=prep", "b2|echo 2  # after=prep", "free1|echo 3"],
        )
        (root_dn / "jobs" / "train.txt").write_text("# par=2\nb1|echo 1  # after=prep\nb2|echo 2  # after=prep\nfree1|echo 3\n", encoding="utf-8")
        (root_dn / "jobs" / "train.env").write_text("QUEUE_STATE=state\nQUEUE_LOGS=logs\n", encoding="utf-8")
        hosts_file = self.out / "hosts_cross.toml"
        hosts_file.write_text(
            '[[hosts]]\nid = "h_prep"\nlabel = "h_prep（A100）"\nworker_home = "/shared/wh_prep"\n'
            '[[hosts]]\nid = "m1"\nlabel = "m1（A100）"\nworker_home = "/shared/wh"\n'
            '[[hosts]]\nid = "m2"\nlabel = "m2（A100）"\nworker_home = "/shared/wh"\n'
            '[pools.demo]\nlabel = "算力池 demo"\nhosts = ["m1", "m2"]\n',
            encoding="utf-8",
        )
        raw_up = P.queue_gpu_queue({"id": "up_lane", "type": "gpu_queue", "root": str(root_up), "jobs": "jobs/prepare.txt", "logs": "logs", "me": "h_prep"})
        raw_dn = P.queue_gpu_queue({"id": "dn_lane", "type": "gpu_queue", "root": str(root_dn), "jobs": "jobs/train.txt", "logs": "logs", "readonly": True, "me": "m1"})
        wst = {
            "m1": _member_entry("m1", root_dn, "jobs/train.txt", [
                {"root": str(root_dn), "queue": "jobs/train.txt", "name": "b1", "dep": "failed", "why": "等的 prep 跑失败了"},
                {"root": str(root_dn), "queue": "jobs/train.txt", "name": "b2", "dep": "failed", "why": "等的 prep 跑失败了"},
            ], par=2, t=now),
        }
        probes = {
            "pool:demo": (None, None),
            "h_prep": ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"up_lane": raw_up, "dn_lane": raw_dn}, "errors": []}, None),
            "m1": ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"dn_lane": raw_dn}, "errors": []}, None),
            "m2": ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"dn_lane": raw_dn}, "errors": []}, None),
        }
        with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hosts_file)}):
            base_cfg = CF.load(self.out / "monitor_cross.toml", text='id = "p1"\ntitle = "跨清单测试"\ninterval = 60\n')
            # 故意把下游车道排在前面、上游车道排在后面，验证跨车道索引不依赖车道顺序
            cfg = CF.with_queues(base_cfg, [
                {"id": "dn_lane", "name": "训练队列", "host": "pool:demo", "type": "gpu_queue", "root": str(root_dn), "jobs": "jobs/train.txt", "logs": "logs", "reg_shared": "demo", "project": "p1"},
                {"id": "up_lane", "name": "准备队列", "host": "h_prep", "type": "gpu_queue", "root": str(root_up), "jobs": "jobs/prepare.txt", "logs": "logs", "project": "p1"},
            ])
            with mock.patch.object(C.PO, "claim_view", return_value={"live": {"m1"}, "returned": set()}), \
                 mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
                snap = C.build(cfg, probes, self.out, glob_snap={"t": now, "hosts": list(wst.values())})
        dep_al = [a for a in snap["alerts"] if a["key"] == "dep:dn_lane:b1:stall:failed"]
        self.assertEqual(len(dep_al), 1, (cfg["queues"], snap["lanes"], snap["alerts"]))
        self.assertIn(f"labmon queue retry h_prep jobs/prepare.txt --project p1 --root {shlex.quote(str(root_up))} --job prep", dep_al[0]["msg"])
        self.assertIn(f"labmon queue rm pool:demo jobs/train.txt --project p1 --root {shlex.quote(str(root_dn))} --job <阻塞任务>", dep_al[0]["msg"])

        # 跨项目失败上游：保留上游位置占位符，不误套下游 pool:demo / train.txt / p1
        root_xp = Path(self.tmp.name) / "proj_xp"
        _make_shared_queue_dir(
            root_xp,
            ["# par=2", "b1|echo 1  # after=other_p/ext_prep", "b2|echo 2  # after=other_p/ext_prep", "free1|echo 3"],
        )
        wst_xp = {
            "m1": _member_entry("m1", root_xp, "jobs/q.txt", [
                {"root": str(root_xp), "queue": "jobs/q.txt", "name": "b1", "dep": "failed", "why": "等的 other_p/ext_prep 跑失败了"},
                {"root": str(root_xp), "queue": "jobs/q.txt", "name": "b2", "dep": "failed", "why": "等的 other_p/ext_prep 跑失败了"},
            ], par=2, t=now),
        }
        snap_xp = _build_shared_snap(root_xp, wst_xp, out_dir=self.out, t=now, par=2)
        dep_xp = [a for a in snap_xp["alerts"] if a["key"] == "dep:pool_lane:b1:stall:failed"]
        self.assertEqual(len(dep_xp), 1)
        self.assertIn("labmon queue retry <上游主机|pool> <上游清单> --project other_p --job ext_prep", dep_xp[0]["msg"])
        self.assertNotIn("labmon queue retry pool:demo", dep_xp[0]["msg"])

    def test_dep_stall_retry_multi_jobs_and_same_queue_name_root_disambiguation(self):
        # 第 2 轮熔断清盘回归：
        # 1) 多上游失败任务 prep1/prep2 必须逐项展开 --job prep1 --job prep2（action='append'），绝不拼成 --job prep1 prep2；
        # 2) 同主机两目录均登记 jobs/q.txt 时按 (host, root, queue) 消歧并带 --root；多目录同名失败歧义时退回占位符。
        now = time.time()
        root_a = Path(self.tmp.name) / "dir_a"
        root_b = Path(self.tmp.name) / "dir_b"
        root_dn = Path(self.tmp.name) / "dir_dn"
        _make_shared_queue_dir(root_a, ["prep1|echo f1", "prep2|echo f2", "dup_up|echo fd"], failed=("prep1", "prep2", "dup_up"))
        _make_shared_queue_dir(root_b, ["dup_up|echo fd2"], failed=("dup_up",))
        _make_shared_queue_dir(
            root_dn,
            ["# par=2", "b1|echo 1  # after=prep1", "b2|echo 2  # after=prep2", "free1|echo 3"],
        )
        hf = self.out / "hosts_root.toml"
        hf.write_text(
            '[[hosts]]\nid = "h1"\nlabel = "h1（A100）"\nworker_home = "/shared/wh1"\n'
            '[[hosts]]\nid = "m1"\nlabel = "m1（A100）"\nworker_home = "/shared/wh2"\n'
            '[[hosts]]\nid = "m2"\nlabel = "m2（A100）"\nworker_home = "/shared/wh2"\n'
            '[pools.demo]\nlabel = "算力池 demo"\nhosts = ["m1", "m2"]\n',
            encoding="utf-8",
        )
        raw_a = P.queue_gpu_queue({"id": "up_a", "type": "gpu_queue", "root": str(root_a), "jobs": "jobs/q.txt", "logs": "logs", "me": "h1"})
        raw_b = P.queue_gpu_queue({"id": "up_b", "type": "gpu_queue", "root": str(root_b), "jobs": "jobs/q.txt", "logs": "logs", "me": "h1"})
        raw_dn = P.queue_gpu_queue({"id": "dn_l", "type": "gpu_queue", "root": str(root_dn), "jobs": "jobs/q.txt", "logs": "logs", "readonly": True, "me": "m1"})
        wst = {
            "m1": _member_entry("m1", root_dn, "jobs/q.txt", [
                {"root": str(root_dn), "queue": "jobs/q.txt", "name": "b1", "dep": "failed", "why": "等的 prep1 跑失败了"},
                {"root": str(root_dn), "queue": "jobs/q.txt", "name": "b2", "dep": "failed", "why": "等的 prep2 跑失败了"},
            ], par=2, t=now),
        }
        probes = {
            "pool:demo": (None, None),
            "h1": ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"up_a": raw_a, "up_b": raw_b, "dn_l": raw_dn}, "errors": []}, None),
            "m1": ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"dn_l": raw_dn}, "errors": []}, None),
            "m2": ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"dn_l": raw_dn}, "errors": []}, None),
        }
        with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hf)}):
            base_cfg = CF.load(self.out / "m_root.toml", text='id = "p1"\ntitle = "同主机多目录测试"\ninterval = 60\n')
            cfg = CF.with_queues(base_cfg, [
                {"id": "up_a", "name": "上游A", "host": "h1", "type": "gpu_queue", "root": str(root_a), "jobs": "jobs/q.txt", "logs": "logs", "project": "p1"},
                {"id": "up_b", "name": "上游B", "host": "h1", "type": "gpu_queue", "root": str(root_b), "jobs": "jobs/q.txt", "logs": "logs", "project": "p1"},
                {"id": "dn_l", "name": "下游", "host": "pool:demo", "type": "gpu_queue", "root": str(root_dn), "jobs": "jobs/q.txt", "logs": "logs", "reg_shared": "demo", "project": "p1"},
            ])
            with mock.patch.object(C.PO, "claim_view", return_value={"live": {"m1"}, "returned": set()}), \
                 mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
                snap = C.build(cfg, probes, self.out, glob_snap={"t": now, "hosts": list(wst.values())})
        dep_al = [a for a in snap["alerts"] if a["key"] == "dep:dn_l:b1:stall:failed"]
        self.assertEqual(len(dep_al), 1, snap["alerts"])
        msg = dep_al[0]["msg"]
        self.assertIn(f"labmon queue retry h1 jobs/q.txt --project p1 --root {shlex.quote(str(root_a))} --job prep1 --job prep2", msg)
        self.assertNotIn("--job prep1 prep2", msg)

        # 多目录同名失败歧义（dir_a 与 dir_b 均有 dup_up 失败）-> 退回上游占位符，不输出歧义命令
        _make_shared_queue_dir(root_dn, ["# par=2", "d1|echo 1  # after=dup_up", "d2|echo 2  # after=dup_up", "free1|echo 3"])
        raw_dn2 = P.queue_gpu_queue({"id": "dn_l", "type": "gpu_queue", "root": str(root_dn), "jobs": "jobs/q.txt", "logs": "logs", "readonly": True, "me": "m1"})
        probes["h1"][0]["queues"]["dn_l"] = raw_dn2
        probes["m1"][0]["queues"]["dn_l"] = raw_dn2
        probes["m2"][0]["queues"]["dn_l"] = raw_dn2
        wst_dup = {
            "m1": _member_entry("m1", root_dn, "jobs/q.txt", [
                {"root": str(root_dn), "queue": "jobs/q.txt", "name": "d1", "dep": "failed", "why": "等的 dup_up 跑失败了"},
                {"root": str(root_dn), "queue": "jobs/q.txt", "name": "d2", "dep": "failed", "why": "等的 dup_up 跑失败了"},
            ], par=2, t=now),
        }
        with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hf)}):
            with mock.patch.object(C.PO, "claim_view", return_value={"live": {"m1"}, "returned": set()}), \
                 mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
                snap2 = C.build(cfg, probes, self.out, glob_snap={"t": now, "hosts": list(wst_dup.values())})
        dep_al2 = [a for a in snap2["alerts"] if a["key"] == "dep:dn_l:d1:stall:failed"]
        self.assertEqual(len(dep_al2), 1, snap2["alerts"])
        self.assertIn("labmon queue retry <上游主机|pool> <上游清单> --project p1 --job dup_up", dep_al2[0]["msg"])
        self.assertNotIn("labmon queue retry h1 jobs/q.txt", dep_al2[0]["msg"])

    def test_real_multi_host_shared_cycle_wake_dedup(self):
        # P1 回归：使用真实多主机夹具 tests.fixtures.Hosts 起两台 worker 共同消费同一共享死锁清单，
        # 验证 overview._cycle_wakes 与 collect.build -> waits._lane_cycle_alerts 生成完全一致的 cycle_wake_key，
        # 全局先唤醒后项目快照更新绝不二次唤醒 labmon wait。
        # 注：Windows 文件名不支持冒号（pool:demo），Windows 下测同盘共享域 domain，POSIX/CI 下测算力池 pool:demo。
        use_pool = os.name != "nt"
        sid = "demo" if use_pool else "domain"
        host_id = f"pool:{sid}" if use_pool else "domain"
        mh_dir = Path(self.tmp.name) / "mh"
        mh_dir.mkdir(parents=True, exist_ok=True)
        hosts = Hosts(mh_dir)
        w1 = hosts.worker("m1")
        w2 = hosts.worker("m2")
        sched_cfg = {"claim": [{"pool": sid, "projects": None if use_pool else ["p1"]}], **({"pool": sid} if use_pool else {})}
        for w in (w1, w2):
            Path(w.p.sched).write_text(json.dumps(sched_cfg), encoding="utf-8")
        q, = hosts.queues({"sh": ["# labmon: par=2", "c1|echo 1  # after=c2", "c2|echo 2  # after=c1", "tail1|echo 3"]}, "p1")
        sh_dir = hosts.home / "hosts" / host_id / "shared"
        sh_dir.mkdir(parents=True, exist_ok=True)
        (sh_dir / (hosts.m.qslug(q["root"], "jobs/q.txt") + ".json")).write_text(
            json.dumps({"root": q["root"], "jobs": "jobs/q.txt", "project": "p1"}), encoding="utf-8",
        )
        os.makedirs(q["state"], exist_ok=True)
        # tail1 已完成：仅剩死锁环 c1/c2 未完成，#870 跳过死依赖后仍确认 0/2 停摆
        Path(q["state"], "tail1.done").write_text("", encoding="utf-8")
        try:
            for w in (w1, w2):
                w.peer_t = 0
                w.tick(w.registry(), True)
        finally:
            hosts.close()
        st1 = json.loads(Path(w1.p.status).read_text(encoding="utf-8"))
        st2 = json.loads(Path(w2.p.status).read_text(encoding="utf-8"))
        glob_hosts = [
            {"id": "m1", "label": "m1（A100）", "ok": True, "worker_up": True, "status": st1},
            {"id": "m2", "label": "m2（A100）", "ok": True, "worker_up": True, "status": st2},
        ]
        wakes = O._cycle_wakes(glob_hosts)
        # 两台成员机合并为唯一一条以逻辑宿主（pool:demo 或 domain）为键的 cycle_wake_key
        self.assertEqual(len(wakes), 1)
        self.assertTrue(wakes[0]["key"].startswith(f"cycle:{host_id}:"), wakes[0]["key"])

        # 先由 overview.wake 唤醒一次（项目快照尚无该死锁）
        out_dir = Path(self.tmp.name) / "out_mh"
        out_dir.mkdir(parents=True, exist_ok=True)
        sf = Path(self.tmp.name) / "wait_mh.json"
        ov = Path(self.tmp.name) / "ov_mh.json"
        save_json(ov, {"wake": wakes})
        cfg = {"id": "p1", "interval": 60, "alerts": {"stale_min": 10}}
        save_json(out_dir / "snapshot.json", {"generated": time.time(), "hosts": [{"id": host_id, "label": host_id}], "lanes": [], "jobs": [], "alerts": []})
        with mock.patch.object(W.PJ, "archived_msg", return_value=None):
            first = W.wait_check(cfg, out_dir, sf, ov)
            self.assertEqual(list(first.keys()), [wakes[0]["key"]])

            # 随后项目快照经真实 collect.build 采到共享车道的 dep=cycle 与 dep:...:stall:cycle
            if use_pool:
                snap = _build_shared_snap(Path(q["root"]), {"m1": glob_hosts[0], "m2": glob_hosts[1]}, out_dir=out_dir, t=time.time(), par=2, pid=sid)
            else:
                # 同盘域 domain：经真实 config.load + config.with_queues + probe.queue_gpu_queue(readonly=True) + collect.build
                hf = out_dir / "hosts_dom.toml"
                hf.write_text(
                    '[[hosts]]\nid = "m1"\nlabel = "m1（A100）"\nworker_home = "/shared/wh"\n'
                    '[[hosts]]\nid = "m2"\nlabel = "m2（A100）"\nworker_home = "/shared/wh"\n',
                    encoding="utf-8",
                )
                raw_q = P.queue_gpu_queue({"id": "dom_lane", "type": "gpu_queue", "root": q["root"], "jobs": "jobs/q.txt", "logs": "logs", "readonly": True, "me": "m1"})
                probes = {
                    "domain": (None, None),
                    "m1": ({"t": time.time(), "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"dom_lane": raw_q}, "errors": []}, None),
                }
                with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hf)}):
                    base_cfg = CF.load(out_dir / "m_dom.toml", text='id = "p1"\ntitle = "域测试"\ninterval = 60\n')
                    cfg_dom = CF.with_queues(base_cfg, [{
                        "id": "dom_lane", "name": "共享队列", "host": "domain", "reg_home": "/shared/wh",
                        "type": "gpu_queue", "root": q["root"], "jobs": "jobs/q.txt", "logs": "logs",
                        "reg_shared": "domain", "project": "p1",
                    }])
                    with mock.patch.object(C.PO, "claim_view", return_value={"live": {"m1", "m2"}, "returned": set()}), \
                         mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
                        snap = C.build(cfg_dom, probes, out_dir, glob_snap={"t": time.time(), "hosts": glob_hosts})
            cycs, _ = W._lane_cycle_alerts(snap)
            self.assertEqual(list(cycs.keys()), [wakes[0]["key"]])
            save_json(out_dir / "snapshot.json", snap)
            second = W.wait_check(cfg, out_dir, sf, ov)
            self.assertEqual(second, {})

    def test_real_multi_host_mixed_failed_and_cycle_wake_dedup(self):
        # 第 2 轮熔断清盘回归：par=3 混合阻塞（b1:failed + c1/c2:cycle）下，
        # bad 包含 3 项用于停摆判定，cycles 仅保留真实死锁成员 [c1, c2]，
        # 使 overview._cycle_wakes 与 waits._lane_cycle_alerts 生成完全一致的 cycle_wake_key，绝不二次唤醒。
        use_pool = os.name != "nt"
        sid = "demo" if use_pool else "domain"
        host_id = f"pool:{sid}" if use_pool else "domain"
        mh_dir = Path(self.tmp.name) / "mh_mix"
        mh_dir.mkdir(parents=True, exist_ok=True)
        hosts = Hosts(mh_dir)
        w1 = hosts.worker("m1")
        w2 = hosts.worker("m2")
        sched_cfg = {"claim": [{"pool": sid, "projects": None if use_pool else ["p1"]}], **({"pool": sid} if use_pool else {})}
        for w in (w1, w2):
            Path(w.p.sched).write_text(json.dumps(sched_cfg), encoding="utf-8")
        q, = hosts.queues(
            {"mix": ["# labmon: par=3", "prep|echo fail", "b1|echo 0  # after=prep", "c1|echo 1  # after=c2", "c2|echo 2  # after=c1", "tail1|echo 3"]},
            "p1",
        )
        os.makedirs(q["state"], exist_ok=True)
        Path(q["state"], "prep.failed").write_text("", encoding="utf-8")
        # tail1 已完成：剩余未完成任务全部被死依赖卡住（b1:failed + c1/c2:cycle），验证 0/3 停摆与 cycles 同键去重
        Path(q["state"], "tail1.done").write_text("", encoding="utf-8")
        sh_dir = hosts.home / "hosts" / host_id / "shared"
        sh_dir.mkdir(parents=True, exist_ok=True)
        (sh_dir / (hosts.m.qslug(q["root"], "jobs/q.txt") + ".json")).write_text(
            json.dumps({"root": q["root"], "jobs": "jobs/q.txt", "project": "p1"}), encoding="utf-8",
        )
        try:
            for w in (w1, w2):
                w.peer_t = 0
                w.tick(w.registry(), True)
        finally:
            hosts.close()
        st1 = json.loads(Path(w1.p.status).read_text(encoding="utf-8"))
        st2 = json.loads(Path(w2.p.status).read_text(encoding="utf-8"))
        glob_hosts = [
            {"id": "m1", "label": "m1（A100）", "ok": True, "worker_up": True, "status": st1},
            {"id": "m2", "label": "m2（A100）", "ok": True, "worker_up": True, "status": st2},
        ]
        wakes = O._cycle_wakes(glob_hosts)
        self.assertEqual(len(wakes), 1)
        self.assertTrue(wakes[0]["key"].endswith(":c1,c2"), wakes[0]["key"])

        out_dir = Path(self.tmp.name) / "out_mix"
        out_dir.mkdir(parents=True, exist_ok=True)
        sf = Path(self.tmp.name) / "wait_mix.json"
        ov = Path(self.tmp.name) / "ov_mix.json"
        save_json(ov, {"wake": wakes})
        cfg = {"id": "p1", "interval": 60, "alerts": {"stale_min": 10}}
        save_json(out_dir / "snapshot.json", {"generated": time.time(), "hosts": [{"id": host_id, "label": host_id}], "lanes": [], "jobs": [], "alerts": []})
        with mock.patch.object(W.PJ, "archived_msg", return_value=None):
            first = W.wait_check(cfg, out_dir, sf, ov)
            self.assertEqual(list(first.keys()), [wakes[0]["key"]])

            if use_pool:
                snap = _build_shared_snap(Path(q["root"]), {"m1": glob_hosts[0], "m2": glob_hosts[1]}, out_dir=out_dir, t=time.time(), par=3, pid=sid)
            else:
                hf = out_dir / "hosts_mix.toml"
                hf.write_text(
                    '[[hosts]]\nid = "m1"\nlabel = "m1（A100）"\nworker_home = "/shared/wh"\n'
                    '[[hosts]]\nid = "m2"\nlabel = "m2（A100）"\nworker_home = "/shared/wh"\n',
                    encoding="utf-8",
                )
                raw_q = P.queue_gpu_queue({"id": "mix_lane", "type": "gpu_queue", "root": q["root"], "jobs": "jobs/q.txt", "logs": "logs", "readonly": True, "me": "m1"})
                probes = {
                    "domain": (None, None),
                    "m1": ({"t": time.time(), "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"mix_lane": raw_q}, "errors": []}, None),
                }
                with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hf)}):
                    base_cfg = CF.load(out_dir / "m_mix.toml", text='id = "p1"\ntitle = "混合阻塞测试"\ninterval = 60\n')
                    cfg_dom = CF.with_queues(base_cfg, [{
                        "id": "mix_lane", "name": "共享队列", "host": "domain", "reg_home": "/shared/wh",
                        "type": "gpu_queue", "root": q["root"], "jobs": "jobs/q.txt", "logs": "logs",
                        "reg_shared": "domain", "project": "p1",
                    }])
                    with mock.patch.object(C.PO, "claim_view", return_value={"live": {"m1", "m2"}, "returned": set()}), \
                         mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
                        snap = C.build(cfg_dom, probes, out_dir, glob_snap={"t": time.time(), "hosts": glob_hosts})
            ln = snap["lanes"][0]
            self.assertEqual(set(ln["bad"]), {"b1", "c1", "c2"})
            self.assertEqual(ln["cycles"], ["c1", "c2"])
            self.assertEqual(P.par_dead_dep_stall(ln), {"dep": "cycle", "par": 3, "bad_n": 3, "behind": 0, "running_n": 0})
            cycs, _ = W._lane_cycle_alerts(snap)
            self.assertEqual(list(cycs.keys()), [wakes[0]["key"]])
            save_json(out_dir / "snapshot.json", snap)
            second = W.wait_check(cfg, out_dir, sf, ov)
            # failed:prep 是任务失败告警（独立于 cycle），但 cycle_wake_key 绝不二次唤醒
            self.assertNotIn(wakes[0]["key"], second)
            self.assertFalse(any(k.startswith("cycle:") or k.startswith("dep:") for k in second), second)

    def test_cycle_stall_rm_guidance_passes_real_op_queue_rm(self):
        # Codex P2 回归：依赖环 c1<->c2 下单任务 queue rm 会被 op_queue_rm 409 下游保护拒绝；
        # 停摆告警给出 --cascade-after --dry-run 预览指引，且按指引调用真实 op_queue_rm 可预览并成功破环。
        use_pool = os.name != "nt"
        sid = "demo" if use_pool else "domain"
        host_id = f"pool:{sid}" if use_pool else "domain"
        mh_dir = Path(self.tmp.name) / "mh_cyc_rm"
        mh_dir.mkdir(parents=True, exist_ok=True)
        hosts = Hosts(mh_dir)
        w1 = hosts.worker("m1")
        w2 = hosts.worker("m2")
        sched_cfg = {"claim": [{"pool": sid, "projects": None if use_pool else ["p1"]}], **({"pool": sid} if use_pool else {})}
        for w in (w1, w2):
            Path(w.p.sched).write_text(json.dumps(sched_cfg), encoding="utf-8")
        q, = hosts.queues({"cyc": ["# labmon: par=2", "c1|echo 1  # after=c2", "c2|echo 2  # after=c1", "tail1|echo 3"]}, "p1")
        sh_dir = hosts.home / "hosts" / host_id / "shared"
        sh_dir.mkdir(parents=True, exist_ok=True)
        (sh_dir / (hosts.m.qslug(q["root"], "jobs/q.txt") + ".json")).write_text(
            json.dumps({"root": q["root"], "jobs": "jobs/q.txt", "project": "p1"}), encoding="utf-8",
        )
        os.makedirs(q["state"], exist_ok=True)
        # tail1 已完成：仅剩死锁环 c1/c2 未完成，触发 0/2 cycle 停摆并验证 --cascade-after --dry-run 破环后保留 tail1
        Path(q["state"], "tail1.done").write_text("", encoding="utf-8")
        try:
            for w in (w1, w2):
                w.peer_t = 0
                w.tick(w.registry(), True)
        finally:
            hosts.close()
        st1 = json.loads(Path(w1.p.status).read_text(encoding="utf-8"))
        st2 = json.loads(Path(w2.p.status).read_text(encoding="utf-8"))
        glob_hosts = [
            {"id": "m1", "label": "m1（A100）", "ok": True, "worker_up": True, "status": st1},
            {"id": "m2", "label": "m2（A100）", "ok": True, "worker_up": True, "status": st2},
        ]
        out_dir = Path(self.tmp.name) / "out_cyc_rm"
        out_dir.mkdir(parents=True, exist_ok=True)
        if use_pool:
            snap = _build_shared_snap(Path(q["root"]), {"m1": glob_hosts[0], "m2": glob_hosts[1]}, out_dir=out_dir, t=time.time(), par=2, pid=sid)
        else:
            hf = out_dir / "hosts_cyc_rm.toml"
            hf.write_text(
                '[[hosts]]\nid = "m1"\nlabel = "m1（A100）"\nworker_home = "/shared/wh"\n'
                '[[hosts]]\nid = "m2"\nlabel = "m2（A100）"\nworker_home = "/shared/wh"\n',
                encoding="utf-8",
            )
            raw_q = P.queue_gpu_queue({"id": "cyc_lane", "type": "gpu_queue", "root": q["root"], "jobs": "jobs/q.txt", "logs": "logs", "readonly": True, "me": "m1"})
            probes = {
                "domain": (None, None),
                "m1": ({"t": time.time(), "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"cyc_lane": raw_q}, "errors": []}, None),
            }
            with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hf)}):
                base_cfg = CF.load(out_dir / "m_cyc_rm.toml", text='id = "p1"\ntitle = "环移除测试"\ninterval = 60\n')
                cfg_dom = CF.with_queues(base_cfg, [{
                    "id": "cyc_lane", "name": "共享队列", "host": "domain", "reg_home": "/shared/wh",
                    "type": "gpu_queue", "root": q["root"], "jobs": "jobs/q.txt", "logs": "logs",
                    "reg_shared": "domain", "project": "p1",
                }])
                with mock.patch.object(C.PO, "claim_view", return_value={"live": {"m1", "m2"}, "returned": set()}), \
                     mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
                    snap = C.build(cfg_dom, probes, out_dir, glob_snap={"t": time.time(), "hosts": glob_hosts})
        dep_al = [a for a in snap["alerts"] if a["key"].endswith(":stall:cycle")]
        self.assertEqual(len(dep_al), 1, snap["alerts"])
        msg = dep_al[0]["msg"]
        self.assertIn(f"labmon queue rm {host_id} jobs/q.txt --project p1 --root {shlex.quote(q['root'])} --job c1 --cascade-after --dry-run", msg)
        self.assertIn("多个 --job 指定完整待删依赖闭包", msg)

        # 真实 worker.ops.op_queue_rm 验证：单删 c1 被 409 下游保护拒绝，按指引加 cascade_after 可预览并移除整个环
        rejected = WOPS.op_queue_rm({"root": q["root"], "jobs": "jobs/q.txt", "project": "p1", "names": ["c1"]})
        self.assertFalse(rejected.get("ok"))
        self.assertEqual(rejected.get("code"), 409)
        self.assertIn("禁止漏删下游", rejected.get("error", ""))

        preview = WOPS.op_queue_rm({"root": q["root"], "jobs": "jobs/q.txt", "project": "p1", "names": ["c1"], "cascade_after": True, "dry_run": True})
        self.assertTrue(preview.get("ok"), preview)
        self.assertTrue(preview.get("dry_run"))
        self.assertEqual(preview.get("removed"), ["c1", "c2"])
        self.assertEqual(preview.get("cascaded"), ["c2"])
        self.assertEqual(preview.get("remaining"), 1)
        # dry-run 不改盘
        self.assertIn("c1|", (Path(q["root"]) / "jobs" / "q.txt").read_text(encoding="utf-8"))

        applied = WOPS.op_queue_rm({"root": q["root"], "jobs": "jobs/q.txt", "project": "p1", "names": ["c1"], "cascade_after": True, "dry_run": False})
        self.assertTrue(applied.get("ok"), applied)
        self.assertEqual(applied.get("removed"), ["c1", "c2"])
        self.assertEqual(applied.get("remaining"), 1)
        after_txt = (Path(q["root"]) / "jobs" / "q.txt").read_text(encoding="utf-8")
        self.assertNotIn("c1|", after_txt)
        self.assertNotIn("c2|", after_txt)
        self.assertIn("tail1|", after_txt)

    def test_dep_stall_retry_expands_all_four_failed_upstreams_and_skips_done(self):
        # Codex P2 回归：≥4 个失败上游必须全部展开 --job（不截断 names[:3]），且跳过同项目已完成前置任务
        now = time.time()
        mh_dir = Path(self.tmp.name) / "mh_4up"
        mh_dir.mkdir(parents=True, exist_ok=True)
        hosts = Hosts(mh_dir)
        w1 = hosts.worker("m1")
        w2 = hosts.worker("m2")
        use_pool = os.name != "nt"
        sid = "demo" if use_pool else "domain"
        host_id = f"pool:{sid}" if use_pool else "domain"
        sched_cfg = {"claim": [{"pool": sid, "projects": None if use_pool else ["p1"]}], **({"pool": sid} if use_pool else {})}
        for w in (w1, w2):
            Path(w.p.sched).write_text(json.dumps(sched_cfg), encoding="utf-8")
        q_up, q_dn = hosts.queues(
            {
                "up": ["prep_ok|echo ok", "prep1|echo 1", "prep2|echo 2", "prep3|echo 3", "prep4|echo 4"],
                "dn": [
                    "# labmon: par=2",
                    "b1|echo b1  # after=prep_ok,prep1,prep2",
                    "b2|echo b2  # after=prep3,prep4",
                    "free1|echo free",
                ],
            },
            "p1",
        )
        os.makedirs(q_up["state"], exist_ok=True)
        os.makedirs(q_dn["state"], exist_ok=True)
        Path(q_up["state"], "prep_ok.done").write_text("", encoding="utf-8")
        # free1 已完成：仅剩死依赖 b1/b2 未完成，触发 0/2 failed 停摆并展开全部 4 个失败上游
        Path(q_dn["state"], "free1.done").write_text("", encoding="utf-8")
        for n in ("prep1", "prep2", "prep3", "prep4"):
            Path(q_up["state"], f"{n}.failed").write_text("", encoding="utf-8")
        # 上游登记到 m1，下游登记到共享车道
        up_reg = hosts.home / "hosts" / "m1" / "queues"
        up_reg.mkdir(parents=True, exist_ok=True)
        (up_reg / (hosts.m.qslug(q_up["root"], "jobs/q.txt") + ".json")).write_text(
            json.dumps({"root": q_up["root"], "jobs": "jobs/q.txt", "project": "p1"}), encoding="utf-8",
        )
        sh_dir = hosts.home / "hosts" / host_id / "shared"
        sh_dir.mkdir(parents=True, exist_ok=True)
        (sh_dir / (hosts.m.qslug(q_dn["root"], "jobs/q.txt") + ".json")).write_text(
            json.dumps({"root": q_dn["root"], "jobs": "jobs/q.txt", "project": "p1"}), encoding="utf-8",
        )
        try:
            for w in (w1, w2):
                w.peer_t = 0
                w.tick(w.registry(), True)
        finally:
            hosts.close()
        st1 = json.loads(Path(w1.p.status).read_text(encoding="utf-8"))
        st2 = json.loads(Path(w2.p.status).read_text(encoding="utf-8"))
        glob_hosts = [
            {"id": "m1", "label": "m1（A100）", "ok": True, "worker_up": True, "status": st1},
            {"id": "m2", "label": "m2（A100）", "ok": True, "worker_up": True, "status": st2},
        ]
        out_dir = Path(self.tmp.name) / "out_4up"
        out_dir.mkdir(parents=True, exist_ok=True)
        hf = out_dir / "hosts_4up.toml"
        hf.write_text(
            '[[hosts]]\nid = "m1"\nlabel = "m1（A100）"\nworker_home = "/shared/wh"\n'
            '[[hosts]]\nid = "m2"\nlabel = "m2（A100）"\nworker_home = "/shared/wh"\n'
            + (f'[pools.{sid}]\nlabel = "算力池 {sid}"\nhosts = ["m1", "m2"]\n' if use_pool else ""),
            encoding="utf-8",
        )
        raw_up = P.queue_gpu_queue({"id": "up_lane", "type": "gpu_queue", "root": q_up["root"], "jobs": "jobs/q.txt", "logs": "logs", "me": "m1"})
        raw_dn = P.queue_gpu_queue({"id": "dn_lane", "type": "gpu_queue", "root": q_dn["root"], "jobs": "jobs/q.txt", "logs": "logs", "readonly": True, "me": "m1"})
        probes = {
            host_id: (None, None),
            "m1": ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"up_lane": raw_up, "dn_lane": raw_dn}, "errors": []}, None),
            "m2": ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"dn_lane": raw_dn}, "errors": []}, None),
        }
        with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hf)}):
            base_cfg = CF.load(out_dir / "m_4up.toml", text='id = "p1"\ntitle = "四上游展开测试"\ninterval = 60\n')
            dn_q = {
                "id": "dn_lane", "name": "共享训练", "host": host_id, "type": "gpu_queue",
                "root": q_dn["root"], "jobs": "jobs/q.txt", "logs": "logs", "reg_shared": sid, "project": "p1",
            }
            if not use_pool:
                dn_q["reg_home"] = "/shared/wh"
            cfg = CF.with_queues(base_cfg, [
                {"id": "up_lane", "name": "上游准备", "host": "m1", "type": "gpu_queue", "root": q_up["root"], "jobs": "jobs/q.txt", "logs": "logs", "project": "p1"},
                dn_q,
            ])
            with mock.patch.object(C.PO, "claim_view", return_value={"live": {"m1", "m2"}, "returned": set()}), \
                 mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
                snap = C.build(cfg, probes, out_dir, glob_snap={"t": now, "hosts": glob_hosts})
        dep_al = [a for a in snap["alerts"] if a["key"] == "dep:dn_lane:b1:stall:failed"]
        self.assertEqual(len(dep_al), 1, snap["alerts"])
        msg = dep_al[0]["msg"]
        self.assertIn(
            f"labmon queue retry m1 jobs/q.txt --project p1 --root {shlex.quote(q_up['root'])} "
            "--job prep1 --job prep2 --job prep3 --job prep4",
            msg,
        )
        self.assertNotIn("--job prep_ok", msg)

    def test_dep_stall_push_ephemeral_failed_upstream_skips_queue_retry(self):
        # Codex P2 回归：推模式 ephemeral 上游失败经真实 EP.push() -> EP.as_probe() -> collect.build()，
        # 按 caps.supports(..., "job_retry") 判定不可受控重跑，绝不输出 labmon queue retry，而是给出重新拉起提示；
        # 混合上游（worker 清单 + 推模式临时实例）仅对支持 job_retry 的上游生成 labmon queue retry。
        now = time.time()
        st_dir = Path(self.tmp.name) / "eph_state"
        st_dir.mkdir(parents=True, exist_ok=True)
        root_dn = Path(self.tmp.name) / "eph_dn"
        _make_shared_queue_dir(
            root_dn,
            ["# par=2", "b1|echo 1  # after=prep_eph", "b2|echo 2  # after=prep_eph", "free1|echo 3"],
        )
        with mock.patch.dict(os.environ, {"LABMON_STATE": str(st_dir), "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1", "LABMON_LAN": "off"}):
            pdir = PJ.root() / "p1"
            pdir.mkdir(parents=True, exist_ok=True)
            (pdir / "monitor.toml").write_text('id = "p1"\ntitle = "临时上游测试"\n', encoding="utf-8")
            res, _ = EP.push(
                {
                    "host_id": "colab-prep",
                    "instance_id": "inst-eph-1",
                    "project": "p1",
                    "label": "Colab-Prep（T4）",
                    "accel": "T4",
                    "ttl_s": 3600,
                    "phase": "grace",
                    "jobs": [{"id": "prep_eph", "status": "failed", "rc": 1, "start_ts": now - 60, "end_ts": now - 10}],
                },
                who="alice", who_role="admin", t=now,
            )
            self.assertTrue(res.get("ok"), res)
            ephs = EP.project_hosts("p1", now, hide_s=86400)
            self.assertEqual([r["host_id"] for r in ephs], ["colab-prep"])

            out_dir = Path(self.tmp.name) / "out_eph"
            out_dir.mkdir(parents=True, exist_ok=True)
            hf = out_dir / "hosts_eph.toml"
            hf.write_text(
                '[[hosts]]\nid = "m1"\nlabel = "m1（A100）"\nworker_home = "/shared/wh"\n'
                '[[hosts]]\nid = "m2"\nlabel = "m2（A100）"\nworker_home = "/shared/wh"\n'
                '[pools.demo]\nlabel = "算力池 demo"\nhosts = ["m1", "m2"]\n',
                encoding="utf-8",
            )
            raw_dn = P.queue_gpu_queue({"id": "dn_lane", "type": "gpu_queue", "root": str(root_dn), "jobs": "jobs/q.txt", "logs": "logs", "readonly": True, "me": "m1"})
            wst = {
                "m1": _member_entry("m1", root_dn, "jobs/q.txt", [
                    {"root": str(root_dn), "queue": "jobs/q.txt", "name": "b1", "dep": "failed", "why": "等的 prep_eph 跑失败了"},
                    {"root": str(root_dn), "queue": "jobs/q.txt", "name": "b2", "dep": "failed", "why": "等的 prep_eph 跑失败了"},
                ], par=2, t=now),
            }
            with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hf)}):
                base_cfg = CF.load(out_dir / "m_eph.toml", text='id = "p1"\ntitle = "临时上游测试"\ninterval = 60\n')
                cfg = CF.with_queues(base_cfg, [{
                    "id": "dn_lane", "name": "共享训练", "host": "pool:demo", "type": "gpu_queue",
                    "root": str(root_dn), "jobs": "jobs/q.txt", "logs": "logs", "reg_shared": "demo", "project": "p1",
                }])
                # 按真实主流程注入推模式临时主机与展示车道（带 root=ephemeral/colab-prep, jobs=ephemeral）
                rec = ephs[0]
                eph_host = {
                    "id": rec["host_id"], "label": rec.get("label") or rec["host_id"], "ephemeral": True,
                    "ssh": None, "returned": None, "mounts": [], "checks": [], "shared": [], "worker_home": "",
                }
                self.assertFalse(CP.supports(CP.host_caps(eph_host), "job_retry")[0])
                eph_q = {
                    "id": f"ephemeral:{rec['host_id']}", "name": rec.get("label") or rec["host_id"],
                    "host": rec["host_id"], "root": f"ephemeral/{rec['host_id']}", "jobs": EP.EPHEMERAL_QUEUE,
                    "type": "ephemeral", "discover": False, "reg": True, "reg_live": True,
                    "hide_done_hours": cfg["hide_done_hours"], "read_via": None, "label": "",
                }
                ecfg = dict(cfg, hosts=list(cfg["hosts"]) + [eph_host], queues=list(cfg["queues"]) + [eph_q])
                probes = {
                    "pool:demo": (None, None),
                    "m1": ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"dn_lane": raw_dn}, "errors": []}, None),
                    "m2": ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"dn_lane": raw_dn}, "errors": []}, None),
                    "colab-prep": EP.as_probe("colab-prep", now),
                }
                with mock.patch.object(C.PO, "claim_view", return_value={"live": {"m1"}, "returned": set()}), \
                     mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
                    snap = C.build(ecfg, probes, out_dir, glob_snap={"t": now, "hosts": list(wst.values())})

            dep_al = [a for a in snap["alerts"] if a["key"] == "dep:dn_lane:b1:stall:failed"]
            self.assertEqual(len(dep_al), 1, snap["alerts"])
            msg = dep_al[0]["msg"]
            self.assertNotIn("labmon queue retry", msg)
            self.assertIn("colab-prep", msg)
            self.assertIn("临时实例未运行 worker 清单队列，不支持受控重跑", msg)
            self.assertIn("重新拉起实例或重新提交该上游任务", msg)
            # waits.job_state 对推模式临时实例失败任务同样不生成 labmon queue retry
            jst_eph = W.job_state(snap, "prep_eph", [])
            self.assertEqual(jst_eph["st"], "failed")
            self.assertNotIn("labmon queue retry", jst_eph["text"])

            # 混合上游：b1 依赖 worker 清单 prep_w，b2 依赖推模式临时实例 prep_eph
            root_w = Path(self.tmp.name) / "eph_up_w"
            _make_shared_queue_dir(root_w, ["prep_w|echo fail"], failed=("prep_w",))
            _make_shared_queue_dir(
                root_dn,
                ["# par=2", "b1|echo 1  # after=prep_w", "b2|echo 2  # after=prep_eph", "free1|echo 3"],
            )
            raw_w = P.queue_gpu_queue({"id": "w_lane", "type": "gpu_queue", "root": str(root_w), "jobs": "jobs/q.txt", "logs": "logs", "me": "m1"})
            raw_dn_mix = P.queue_gpu_queue({"id": "dn_lane", "type": "gpu_queue", "root": str(root_dn), "jobs": "jobs/q.txt", "logs": "logs", "readonly": True, "me": "m1"})
            wst_mix = {
                "m1": _member_entry("m1", root_dn, "jobs/q.txt", [
                    {"root": str(root_dn), "queue": "jobs/q.txt", "name": "b1", "dep": "failed", "why": "等的 prep_w 跑失败了"},
                    {"root": str(root_dn), "queue": "jobs/q.txt", "name": "b2", "dep": "failed", "why": "等的 prep_eph 跑失败了"},
                ], par=2, t=now),
            }
            with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hf)}):
                cfg_mix = CF.with_queues(base_cfg, [
                    {"id": "w_lane", "name": "常驻准备", "host": "m1", "type": "gpu_queue", "root": str(root_w), "jobs": "jobs/q.txt", "logs": "logs", "project": "p1"},
                    {"id": "dn_lane", "name": "共享训练", "host": "pool:demo", "type": "gpu_queue", "root": str(root_dn), "jobs": "jobs/q.txt", "logs": "logs", "reg_shared": "demo", "project": "p1"},
                ])
                ecfg_mix = dict(cfg_mix, hosts=list(cfg_mix["hosts"]) + [eph_host], queues=list(cfg_mix["queues"]) + [eph_q])
                probes_mix = {
                    "pool:demo": (None, None),
                    "m1": ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"w_lane": raw_w, "dn_lane": raw_dn_mix}, "errors": []}, None),
                    "m2": ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"dn_lane": raw_dn_mix}, "errors": []}, None),
                    "colab-prep": EP.as_probe("colab-prep", now),
                }
                with mock.patch.object(C.PO, "claim_view", return_value={"live": {"m1"}, "returned": set()}), \
                     mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
                    snap_mix = C.build(ecfg_mix, probes_mix, out_dir, glob_snap={"t": now, "hosts": list(wst_mix.values())})
            dep_mix = [a for a in snap_mix["alerts"] if a["key"] == "dep:dn_lane:b1:stall:failed"]
            self.assertEqual(len(dep_mix), 1, snap_mix["alerts"])
            mix_msg = dep_mix[0]["msg"]
            self.assertIn(f"labmon queue retry m1 jobs/q.txt --project p1 --root {shlex.quote(str(root_w))} --job prep_w", mix_msg)
            self.assertNotIn("labmon queue retry colab-prep", mix_msg)
            self.assertIn("上游 prep_eph 位于 colab-prep", mix_msg)

    def test_dep_stall_retry_skips_superseded_failed_upstream_via_job_state_core(self):
        # 熔断清盘 P1 回归：旧车道保留 prep_ok.failed、新车道已有 prep_ok.done，且仅 prep_bad 真正失败时，
        # 复用 waits._job_state_core 归并项目级最终状态：只建议重跑 prep_bad，绝不重跑已成功的 prep_ok；
        # 同时验证混合 failed + missing（ghost）停摆下不为找不到的 ghost 生成 queue retry。
        now = time.time()
        mh_dir = Path(self.tmp.name) / "mh_superseded"
        mh_dir.mkdir(parents=True, exist_ok=True)
        hosts = Hosts(mh_dir)
        w1 = hosts.worker("m1")
        w2 = hosts.worker("m2")
        use_pool = os.name != "nt"
        sid = "demo" if use_pool else "domain"
        host_id = f"pool:{sid}" if use_pool else "domain"
        sched_cfg = {"claim": [{"pool": sid, "projects": None if use_pool else ["p1"]}], **({"pool": sid} if use_pool else {})}
        for w in (w1, w2):
            Path(w.p.sched).write_text(json.dumps(sched_cfg), encoding="utf-8")
        q_old, q_new, q_dn = hosts.queues(
            {
                "old_up": ["prep_ok|echo old_fail", "prep_bad|echo bad"],
                "new_up": ["prep_ok|echo new_ok"],
                "dn": [
                    "# labmon: par=2",
                    "b1|echo b1  # after=prep_ok,prep_bad",
                    "b2|echo b2  # after=prep_bad",
                    "free1|echo free",
                ],
            },
            "p1",
        )
        os.makedirs(q_old["state"], exist_ok=True)
        os.makedirs(q_new["state"], exist_ok=True)
        os.makedirs(q_dn["state"], exist_ok=True)
        # free1 已完成：仅剩死依赖 b1/b2 未完成，触发 0/2 failed 停摆
        Path(q_dn["state"], "free1.done").write_text("", encoding="utf-8")
        old_ok = Path(q_old["state"], "prep_ok.failed")
        old_bad = Path(q_old["state"], "prep_bad.failed")
        new_ok = Path(q_new["state"], "prep_ok.done")
        old_ok.write_text("", encoding="utf-8")
        old_bad.write_text("", encoding="utf-8")
        new_ok.write_text("", encoding="utf-8")
        # 显式设定旧失败早于新成功，并在同盘 usage.jsonl 写入对应最新成功记录，使 worker 与 waits._job_state_core 同认 prep_ok=done
        os.utime(old_ok, (now - 600, now - 600))
        os.utime(old_bad, (now - 300, now - 300))
        os.utime(new_ok, (now - 60, now - 60))
        Path(w2.p.usage).write_text(
            json.dumps({"project": "p1", "name": "prep_ok", "st": "failed", "t": now - 600, "s": now - 610}) + "\n"
            + json.dumps({"project": "p1", "name": "prep_bad", "st": "failed", "t": now - 300, "s": now - 310}) + "\n"
            + json.dumps({"project": "p1", "name": "prep_ok", "st": "done", "t": now - 60, "s": now - 70}) + "\n",
            encoding="utf-8",
        )
        # 旧上游登记到 m1，新上游登记到 m2，下游登记到共享车道
        for hid, qx in (("m1", q_old), ("m2", q_new)):
            rdir = hosts.home / "hosts" / hid / "queues"
            rdir.mkdir(parents=True, exist_ok=True)
            (rdir / (hosts.m.qslug(qx["root"], "jobs/q.txt") + ".json")).write_text(
                json.dumps({"root": qx["root"], "jobs": "jobs/q.txt", "project": "p1"}), encoding="utf-8",
            )
        sh_dir = hosts.home / "hosts" / host_id / "shared"
        sh_dir.mkdir(parents=True, exist_ok=True)
        (sh_dir / (hosts.m.qslug(q_dn["root"], "jobs/q.txt") + ".json")).write_text(
            json.dumps({"root": q_dn["root"], "jobs": "jobs/q.txt", "project": "p1"}), encoding="utf-8",
        )
        try:
            for w in (w1, w2):
                w.peer_t = 0
                w.tick(w.registry(), True)
        finally:
            hosts.close()
        st1 = json.loads(Path(w1.p.status).read_text(encoding="utf-8"))
        st2 = json.loads(Path(w2.p.status).read_text(encoding="utf-8"))
        glob_hosts = [
            {"id": "m1", "label": "m1（A100）", "ok": True, "worker_up": True, "status": st1},
            {"id": "m2", "label": "m2（A100）", "ok": True, "worker_up": True, "status": st2},
        ]
        out_dir = Path(self.tmp.name) / "out_superseded"
        out_dir.mkdir(parents=True, exist_ok=True)
        hf = out_dir / "hosts_superseded.toml"
        hf.write_text(
            '[[hosts]]\nid = "m1"\nlabel = "m1（A100）"\nworker_home = "/shared/wh"\n'
            '[[hosts]]\nid = "m2"\nlabel = "m2（A100）"\nworker_home = "/shared/wh"\n'
            + (f'[pools.{sid}]\nlabel = "算力池 {sid}"\nhosts = ["m1", "m2"]\n' if use_pool else ""),
            encoding="utf-8",
        )
        raw_old = P.queue_gpu_queue({"id": "old_lane", "type": "gpu_queue", "root": q_old["root"], "jobs": "jobs/q.txt", "logs": "logs", "me": "m1"})
        raw_new = P.queue_gpu_queue({"id": "new_lane", "type": "gpu_queue", "root": q_new["root"], "jobs": "jobs/q.txt", "logs": "logs", "me": "m2"})
        raw_dn = P.queue_gpu_queue({"id": "dn_lane", "type": "gpu_queue", "root": q_dn["root"], "jobs": "jobs/q.txt", "logs": "logs", "readonly": True, "me": "m1"})
        probes = {
            host_id: (None, None),
            "m1": ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"old_lane": raw_old, "dn_lane": raw_dn}, "errors": []}, None),
            "m2": ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"new_lane": raw_new, "dn_lane": raw_dn}, "errors": []}, None),
        }
        with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hf)}):
            base_cfg = CF.load(out_dir / "m_sup.toml", text='id = "p1"\ntitle = "终态归并测试"\ninterval = 60\n')
            dn_q = {
                "id": "dn_lane", "name": "共享训练", "host": host_id, "type": "gpu_queue",
                "root": q_dn["root"], "jobs": "jobs/q.txt", "logs": "logs", "reg_shared": sid, "project": "p1",
            }
            if not use_pool:
                dn_q["reg_home"] = "/shared/wh"
            cfg = CF.with_queues(base_cfg, [
                {"id": "old_lane", "name": "旧准备", "host": "m1", "type": "gpu_queue", "root": q_old["root"], "jobs": "jobs/q.txt", "logs": "logs", "project": "p1"},
                {"id": "new_lane", "name": "新准备", "host": "m2", "type": "gpu_queue", "root": q_new["root"], "jobs": "jobs/q.txt", "logs": "logs", "project": "p1"},
                dn_q,
            ])
            with mock.patch.object(C.PO, "claim_view", return_value={"live": {"m1", "m2"}, "returned": set()}), \
                 mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
                snap = C.build(cfg, probes, out_dir, glob_snap={"t": now, "hosts": glob_hosts})
        self.assertEqual(W._job_state_core(snap, "prep_ok", [])["st"], "done")
        self.assertEqual(W._job_state_core(snap, "prep_bad", [])["st"], "failed")
        dep_al = [a for a in snap["alerts"] if a["key"] == "dep:dn_lane:b1:stall:failed"]
        self.assertEqual(len(dep_al), 1, snap["alerts"])
        msg = dep_al[0]["msg"]
        self.assertIn(f"labmon queue retry m1 jobs/q.txt --project p1 --root {shlex.quote(q_old['root'])} --job prep_bad", msg)
        self.assertNotIn("--job prep_ok", msg)

        # 混合 failed + missing 停摆（b1 等 prep_bad，b2 等不存在的 ghost）：只为真失败的 prep_bad 生成 queue retry，绝不为 ghost 生成 queue retry
        Path(q_dn["root"], "jobs", "q.txt").write_text(
            "# labmon: par=2\nb1|echo b1  # after=prep_bad\nb2|echo b2  # after=ghost\nfree1|echo free\n",
            encoding="utf-8",
        )
        raw_dn_mix = P.queue_gpu_queue({"id": "dn_lane", "type": "gpu_queue", "root": q_dn["root"], "jobs": "jobs/q.txt", "logs": "logs", "readonly": True, "me": "m1"})
        probes["m1"][0]["queues"]["dn_lane"] = raw_dn_mix
        probes["m2"][0]["queues"]["dn_lane"] = raw_dn_mix
        wst_fm = [
            _member_entry("m1", Path(q_dn["root"]), "jobs/q.txt", [
                {"root": q_dn["root"], "queue": "jobs/q.txt", "name": "b1", "dep": "failed", "why": "等的 prep_bad 跑失败了"},
                {"root": q_dn["root"], "queue": "jobs/q.txt", "name": "b2", "dep": "missing", "why": "找不到等的 ghost"},
            ], par=2, pid=sid, t=now),
        ]
        with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hf)}):
            with mock.patch.object(C.PO, "claim_view", return_value={"live": {"m1"}, "returned": set()}), \
                 mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
                snap_fm = C.build(cfg, probes, out_dir, glob_snap={"t": now, "hosts": wst_fm})
        dep_fm = [a for a in snap_fm["alerts"] if a["key"] == "dep:dn_lane:b1:stall:failed"]
        self.assertEqual(len(dep_fm), 1, snap_fm["alerts"])
        msg_fm = dep_fm[0]["msg"]
        self.assertIn(f"labmon queue retry m1 jobs/q.txt --project p1 --root {shlex.quote(q_old['root'])} --job prep_bad", msg_fm)
        self.assertNotIn("--job ghost", msg_fm)

    def test_dep_stall_retry_returned_host_and_mixed_cap_double_fail(self):
        # 独立预审 BLOCK-1 回归：
        # 1) 仅已归还主机残留 prep.failed 时绝不生成不可执行的 labmon queue retry h_old ...；
        # 2) 已归还主机与现役主机均有 prep.failed 时排除已归还主机、直接定位现役主机；
        # 3) 常驻机与推模式 ephemeral 同名双失败时以 core["lane"]（最新 end_ts）能力为准，绝不丢弃不支持重跑原因或误退占位符。
        now = time.time()
        st_dir = Path(self.tmp.name) / "blk1_state"
        st_dir.mkdir(parents=True, exist_ok=True)
        root_old = Path(self.tmp.name) / "blk1_old"
        root_new = Path(self.tmp.name) / "blk1_new"
        root_dn = Path(self.tmp.name) / "blk1_dn"
        _make_shared_queue_dir(root_old, ["prep|echo fail_old"], failed=("prep",))
        _make_shared_queue_dir(root_new, ["prep|echo fail_new"], failed=("prep",))
        _make_shared_queue_dir(root_dn, ["# par=2", "b1|echo 1  # after=prep", "b2|echo 2  # after=prep", "free1|echo 3"])
        os.utime(root_old / "state" / "prep.failed", (now - 600, now - 600))
        os.utime(root_new / "state" / "prep.failed", (now - 300, now - 300))

        out_dir = Path(self.tmp.name) / "out_blk1"
        out_dir.mkdir(parents=True, exist_ok=True)
        hf = out_dir / "hosts_blk1.toml"
        hf.write_text(
            '[[hosts]]\nid = "h_old"\nlabel = "h_old（旧机）"\nworker_home = "/shared/wh"\nreturned = "2026-12-01 18:00"\nshared = ["/"]\n'
            '[[hosts]]\nid = "m1"\nlabel = "m1（A100）"\nworker_home = "/shared/wh"\nshared = ["/"]\n'
            '[[hosts]]\nid = "m2"\nlabel = "m2（A100）"\nworker_home = "/shared/wh"\nshared = ["/"]\n'
            '[pools.demo]\nlabel = "算力池 demo"\nhosts = ["m1", "m2"]\n',
            encoding="utf-8",
        )
        raw_old = P.queue_gpu_queue({"id": "old_l", "type": "gpu_queue", "root": str(root_old), "jobs": "jobs/q.txt", "logs": "logs", "readonly": True, "me": "m1"})
        raw_new = P.queue_gpu_queue({"id": "new_l", "type": "gpu_queue", "root": str(root_new), "jobs": "jobs/q.txt", "logs": "logs", "me": "m1"})
        raw_dn = P.queue_gpu_queue({"id": "dn_l", "type": "gpu_queue", "root": str(root_dn), "jobs": "jobs/q.txt", "logs": "logs", "readonly": True, "me": "m1"})
        wst = {
            "m1": _member_entry("m1", root_dn, "jobs/q.txt", [
                {"root": str(root_dn), "queue": "jobs/q.txt", "name": "b1", "dep": "failed", "why": "等的 prep 跑失败了"},
                {"root": str(root_dn), "queue": "jobs/q.txt", "name": "b2", "dep": "failed", "why": "等的 prep 跑失败了"},
            ], par=2, t=now),
        }
        probes_base = {
            "pool:demo": (None, None),
            "h_old": (None, None),
            "m1": ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"old_l": raw_old, "new_l": raw_new, "dn_l": raw_dn}, "errors": []}, None),
            "m2": ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"dn_l": raw_dn}, "errors": []}, None),
        }
        with mock.patch.dict(os.environ, {"LABMON_STATE": str(st_dir), "LABMON_HOSTS": str(hf), "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1", "LABMON_LAN": "off"}):
            pdir = PJ.root() / "p1"
            pdir.mkdir(parents=True, exist_ok=True)
            (pdir / "monitor.toml").write_text('id = "p1"\ntitle = "BLOCK-1 测试"\n', encoding="utf-8")
            base_cfg = CF.load(out_dir / "m_blk1.toml", text='id = "p1"\ntitle = "BLOCK-1 测试"\ninterval = 60\n')
            # 1) 仅已归还主机 h_old 有 prep.failed -> 退回占位符，绝不输出 labmon queue retry h_old
            cfg_ret_only = CF.with_queues(base_cfg, [
                {"id": "old_l", "name": "旧准备", "host": "h_old", "read_via": "m1", "type": "gpu_queue", "root": str(root_old), "jobs": "jobs/q.txt", "logs": "logs", "project": "p1"},
                {"id": "dn_l", "name": "共享训练", "host": "pool:demo", "type": "gpu_queue", "root": str(root_dn), "jobs": "jobs/q.txt", "logs": "logs", "reg_shared": "demo", "project": "p1"},
            ])
            with mock.patch.object(C.PO, "claim_view", return_value={"live": {"m1"}, "returned": {"h_old"}}), \
                 mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
                snap_ret = C.build(cfg_ret_only, probes_base, out_dir, glob_snap={"t": now, "hosts": list(wst.values())})
            al_ret = [a for a in snap_ret["alerts"] if a["key"] == "dep:dn_l:b1:stall:failed"]
            self.assertEqual(len(al_ret), 1, snap_ret["alerts"])
            self.assertIn("labmon queue retry <上游主机|pool> <上游清单> --project p1 --job prep", al_ret[0]["msg"])
            self.assertNotIn("labmon queue retry h_old", al_ret[0]["msg"])

            # 2) 已归还 h_old 与现役 m1 同时有 prep.failed -> 排除 h_old，直接定位现役 m1
            cfg_ret_and_live = CF.with_queues(base_cfg, [
                {"id": "old_l", "name": "旧准备", "host": "h_old", "read_via": "m1", "type": "gpu_queue", "root": str(root_old), "jobs": "jobs/q.txt", "logs": "logs", "project": "p1"},
                {"id": "new_l", "name": "新准备", "host": "m1", "type": "gpu_queue", "root": str(root_new), "jobs": "jobs/q.txt", "logs": "logs", "project": "p1"},
                {"id": "dn_l", "name": "共享训练", "host": "pool:demo", "type": "gpu_queue", "root": str(root_dn), "jobs": "jobs/q.txt", "logs": "logs", "reg_shared": "demo", "project": "p1"},
            ])
            with mock.patch.object(C.PO, "claim_view", return_value={"live": {"m1"}, "returned": {"h_old"}}), \
                 mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
                snap_rl = C.build(cfg_ret_and_live, probes_base, out_dir, glob_snap={"t": now, "hosts": list(wst.values())})
            al_rl = [a for a in snap_rl["alerts"] if a["key"] == "dep:dn_l:b1:stall:failed"]
            self.assertEqual(len(al_rl), 1, snap_rl["alerts"])
            self.assertIn(f"labmon queue retry m1 jobs/q.txt --project p1 --root {shlex.quote(str(root_new))} --job prep", al_rl[0]["msg"])
            self.assertNotIn("h_old", al_rl[0]["msg"])

            # 3) 常驻 m1 旧失败（now - 300）+ 推模式 colab-prep 新失败（now - 30）-> 以最新推模式为准，绝不输出 queue retry
            EP.push(
                {
                    "host_id": "colab-prep", "instance_id": "inst-blk1", "project": "p1",
                    "label": "Colab-Prep（T4）", "accel": "T4", "ttl_s": 3600, "phase": "grace",
                    "jobs": [{"id": "prep", "status": "failed", "rc": 1, "start_ts": now - 90, "end_ts": now - 30}],
                },
                who="alice", who_role="admin", t=now,
            )
            eph_host = {"id": "colab-prep", "label": "Colab-Prep（T4）", "ephemeral": True, "ssh": None, "returned": None, "mounts": [], "checks": [], "shared": [], "worker_home": ""}
            eph_q = {"id": "ephemeral:colab-prep", "name": "Colab-Prep（T4）", "host": "colab-prep", "root": "ephemeral/colab-prep", "jobs": EP.EPHEMERAL_QUEUE, "type": "ephemeral", "discover": False, "reg": True, "reg_live": True, "hide_done_hours": 24, "read_via": None, "label": ""}
            cfg_mix_cap = CF.with_queues(base_cfg, [
                {"id": "new_l", "name": "常驻准备", "host": "m1", "type": "gpu_queue", "root": str(root_new), "jobs": "jobs/q.txt", "logs": "logs", "project": "p1"},
                {"id": "dn_l", "name": "共享训练", "host": "pool:demo", "type": "gpu_queue", "root": str(root_dn), "jobs": "jobs/q.txt", "logs": "logs", "reg_shared": "demo", "project": "p1"},
            ])
            ecfg_mix = dict(cfg_mix_cap, hosts=list(cfg_mix_cap["hosts"]) + [eph_host], queues=list(cfg_mix_cap["queues"]) + [eph_q])
            probes_mix = dict(probes_base, **{"colab-prep": EP.as_probe("colab-prep", now)})
            with mock.patch.object(C.PO, "claim_view", return_value={"live": {"m1"}, "returned": set()}), \
                 mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
                snap_eph_new = C.build(ecfg_mix, probes_mix, out_dir, glob_snap={"t": now, "hosts": list(wst.values())})
            al_en = [a for a in snap_eph_new["alerts"] if a["key"] == "dep:dn_l:b1:stall:failed"]
            self.assertEqual(len(al_en), 1, snap_eph_new["alerts"])
            self.assertNotIn("labmon queue retry", al_en[0]["msg"])
            self.assertIn("上游 prep 位于 colab-prep", al_en[0]["msg"])

            # 4) 反转时间：推模式 colab-prep 旧失败（now - 30）< 常驻 m1 新失败（now - 5）-> 以最新常驻 m1 为准，输出精确 queue retry m1
            os.utime(root_new / "state" / "prep.failed", (now - 5, now - 5))
            raw_new2 = P.queue_gpu_queue({"id": "new_l", "type": "gpu_queue", "root": str(root_new), "jobs": "jobs/q.txt", "logs": "logs", "me": "m1"})
            probes_mix["m1"][0]["queues"]["new_l"] = raw_new2
            with mock.patch.object(C.PO, "claim_view", return_value={"live": {"m1"}, "returned": set()}), \
                 mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
                snap_w_new = C.build(ecfg_mix, probes_mix, out_dir, glob_snap={"t": now, "hosts": list(wst.values())})
            al_wn = [a for a in snap_w_new["alerts"] if a["key"] == "dep:dn_l:b1:stall:failed"]
            self.assertEqual(len(al_wn), 1, snap_w_new["alerts"])
            self.assertIn(f"labmon queue retry m1 jobs/q.txt --project p1 --root {shlex.quote(str(root_new))} --job prep", al_wn[0]["msg"])
            self.assertNotIn("colab-prep", al_wn[0]["msg"])

    def test_dep_stall_mixed_failed_and_cross_project_missing_skips_missing_retry(self):
        # 独立预审 BLOCK-2 回归 + quiet usage 兜底：
        # 1) par=2 并行窗口含 b1(after=prep_bad, dep=failed) 与 b2(after=other_p/ghost, dep=missing) 时，
        #    绝不为跨项目 missing 任务 other_p/ghost 生成 queue retry，且不把内存态 bad_deps 污染进落盘 lane schema；
        # 2) 单机模式（worker_view）同样隔离 missing 任务，且同项目已收进 quiet 的失败上游可通过 SQLite usage 复核保留占位符。
        now = time.time()
        root_up = Path(self.tmp.name) / "blk2_up"
        root_dn = Path(self.tmp.name) / "blk2_dn"
        _make_shared_queue_dir(root_up, ["prep_bad|echo fail"], failed=("prep_bad",))
        _make_shared_queue_dir(
            root_dn,
            ["# par=2", "b1|echo 1  # after=prep_bad", "b2|echo 2  # after=other_p/ghost", "free1|echo 3"],
        )
        out_dir = Path(self.tmp.name) / "out_blk2"
        out_dir.mkdir(parents=True, exist_ok=True)
        hf = out_dir / "hosts_blk2.toml"
        hf.write_text(
            '[[hosts]]\nid = "m1"\nlabel = "m1（A100）"\nworker_home = "/shared/wh"\n'
            '[[hosts]]\nid = "m2"\nlabel = "m2（A100）"\nworker_home = "/shared/wh"\n'
            '[pools.demo]\nlabel = "算力池 demo"\nhosts = ["m1", "m2"]\n',
            encoding="utf-8",
        )
        raw_up = P.queue_gpu_queue({"id": "up_l", "type": "gpu_queue", "root": str(root_up), "jobs": "jobs/q.txt", "logs": "logs", "me": "m1"})
        raw_dn = P.queue_gpu_queue({"id": "dn_l", "type": "gpu_queue", "root": str(root_dn), "jobs": "jobs/q.txt", "logs": "logs", "readonly": True, "me": "m1"})
        wst = {
            "m1": _member_entry("m1", root_dn, "jobs/q.txt", [
                {"root": str(root_dn), "queue": "jobs/q.txt", "name": "b1", "dep": "failed", "why": "等的 prep_bad 跑失败了"},
                {"root": str(root_dn), "queue": "jobs/q.txt", "name": "b2", "dep": "missing", "why": "找不到等的 other_p/ghost"},
            ], par=2, t=now),
        }
        probes = {
            "pool:demo": (None, None),
            "m1": ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"up_l": raw_up, "dn_l": raw_dn}, "errors": []}, None),
            "m2": ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"dn_l": raw_dn}, "errors": []}, None),
        }
        with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hf)}):
            base_cfg = CF.load(out_dir / "m_blk2.toml", text='id = "p1"\ntitle = "BLOCK-2 测试"\ninterval = 60\n')
            cfg = CF.with_queues(base_cfg, [
                {"id": "up_l", "name": "上游", "host": "m1", "type": "gpu_queue", "root": str(root_up), "jobs": "jobs/q.txt", "logs": "logs", "project": "p1"},
                {"id": "dn_l", "name": "共享训练", "host": "pool:demo", "type": "gpu_queue", "root": str(root_dn), "jobs": "jobs/q.txt", "logs": "logs", "reg_shared": "demo", "project": "p1"},
            ])
            with mock.patch.object(C.PO, "claim_view", return_value={"live": {"m1"}, "returned": set()}), \
                 mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
                snap = C.build(cfg, probes, out_dir, glob_snap={"t": now, "hosts": list(wst.values())})
        # 绝不把 bad_deps 污染进落盘快照 lane schema
        for ln in snap["lanes"]:
            self.assertNotIn("bad_deps", ln)
        al = [a for a in snap["alerts"] if a["key"] == "dep:dn_l:b1:stall:failed"]
        self.assertEqual(len(al), 1, snap["alerts"])
        msg = al[0]["msg"]
        self.assertIn(f"labmon queue retry m1 jobs/q.txt --project p1 --root {shlex.quote(str(root_up))} --job prep_bad", msg)
        self.assertNotIn("other_p", msg)
        self.assertNotIn("--job ghost", msg)
        self.assertIn("核对 b2 所等缺失上游的清单是否已登记", msg)

        # 单机 worker_view 路径 + 同项目已收进 quiet 的失败上游（仅存于 SQLite usage）：
        st_dir = Path(self.tmp.name) / "blk2_db"
        st_dir.mkdir(parents=True, exist_ok=True)
        root_s = Path(self.tmp.name) / "blk2_single"
        _make_shared_queue_dir(
            root_s,
            ["# par=2", "b1|echo 1  # after=prep_bad,quiet_fail", "b2|echo 2  # after=other_p/ghost", "free1|echo 3"],
        )
        st_file = Path(self.tmp.name) / "blk2_status.json"
        st_file.write_text(json.dumps({
            "t": now,
            "queues": [{"root": str(root_s), "jobs": "jobs/q.txt", "par": 2}],
            "waiting": [
                {"root": str(root_s), "queue": "jobs/q.txt", "name": "b1", "dep": "failed", "why": "等的 prep_bad、quiet_fail 跑失败了"},
                {"root": str(root_s), "queue": "jobs/q.txt", "name": "b2", "dep": "missing", "why": "找不到等的 other_p/ghost"},
            ],
        }), encoding="utf-8")
        wv = P.worker_view(str(st_file), 180)
        k = os.path.normcase(os.path.normpath(os.path.join(str(root_s), "jobs/q.txt")))
        raw_s = P.queue_gpu_queue({"id": "qs", "type": "gpu_queue", "root": str(root_s), "jobs": "jobs/q.txt", "logs": "logs", "worker": wv[k], "me": "m1"})
        with mock.patch.dict(os.environ, {"LABMON_STATE": str(st_dir), "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1", "LABMON_LAN": "off"}):
            DB.keep_usage(
                "m1",
                [{"p": "p1", "n": "quiet_fail", "st": "failed", "t": now - 100, "s": now - 120, "root": str(root_up), "queue": "jobs/old.txt"}],
                t=now,
            )
            toml_txt = (
                'id = "p1"\ntitle = "单机混合"\ninterval = 60\n'
                '[[hosts]]\nid = "m1"\nlabel = "m1（A100）"\n'
                f'[[queues]]\nid = "up_s"\nname = "上游"\nhost = "m1"\ntype = "gpu_queue"\nroot = "{root_up.as_posix()}"\njobs = "jobs/q.txt"\nlogs = "logs"\n'
                f'[[queues]]\nid = "qs"\nname = "单机并行"\nhost = "m1"\ntype = "gpu_queue"\nroot = "{root_s.as_posix()}"\njobs = "jobs/q.txt"\nlogs = "logs"\n'
            )
            cfg_s = CF.load(out_dir / "m_blk2_s.toml", text=toml_txt)
            with mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
                snap_s = C.build(cfg_s, {"m1": ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"up_s": raw_up, "qs": raw_s}, "errors": []}, None)}, out_dir)
        al_s = [a for a in snap_s["alerts"] if a["key"] == "dep:qs:b1:stall:failed"]
        self.assertEqual(len(al_s), 1, snap_s["alerts"])
        msg_s = al_s[0]["msg"]
        self.assertIn(f"labmon queue retry m1 jobs/q.txt --project p1 --root {shlex.quote(str(root_up))} --job prep_bad", msg_s)
        self.assertIn("labmon queue retry <上游主机|pool> <上游清单> --project p1 --job quiet_fail", msg_s)
        self.assertNotIn("other_p", msg_s)
        self.assertNotIn("--job ghost", msg_s)

    def test_wildcard_colon_lane_id_cycle_dedup_in_wait_check(self):
        # 独立预审 BLOCK-3 回归：含冒号的通配符队列 id（如 "exp:train"）发生 cycle 停摆时，
        # collect 产出 dep:exp:train:c1:stall:cycle，waits.wait_check 必须将其精确去重为唯一 cycle_wake_key，绝不双发告警。
        now = time.time()
        root_wc = Path(self.tmp.name) / "wc_cyc"
        _make_shared_queue_dir(root_wc, ["# par=2", "c1|echo 1  # after=c2", "c2|echo 2  # after=c1", "tail1|echo 3"])
        st_file = Path(self.tmp.name) / "wc_status.json"
        st_file.write_text(json.dumps({
            "t": now,
            "queues": [{"root": str(root_wc), "jobs": "jobs/q.txt", "par": 2}],
            "waiting": [
                {"root": str(root_wc), "queue": "jobs/q.txt", "name": "c1", "dep": "cycle", "why": "依赖成环：c1 -> c2 -> c1"},
                {"root": str(root_wc), "queue": "jobs/q.txt", "name": "c2", "dep": "cycle", "why": "依赖成环：c2 -> c1 -> c2"},
            ],
        }), encoding="utf-8")
        wv = P.worker_view(str(st_file), 180)
        k = os.path.normcase(os.path.normpath(os.path.join(str(root_wc), "jobs/q.txt")))
        raw_wc = P.queue_gpu_queue({"id": "exp:train", "type": "gpu_queue", "root": str(root_wc), "jobs": "jobs/q.txt", "logs": "logs", "worker": wv[k], "me": "h1"})
        toml_txt = (
            'id = "p1"\ntitle = "通配符冒号ID测试"\ninterval = 60\n'
            '[[hosts]]\nid = "h1"\nlabel = "h1（A100）"\n'
            f'[[queues]]\nid = "exp:train"\nname = "通配符车道"\nhost = "h1"\ntype = "gpu_queue"\nroot = "{root_wc.as_posix()}"\njobs = "jobs/q.txt"\nlogs = "logs"\n'
        )
        cfg = CF.load(self.out / "m_wc.toml", text=toml_txt)
        with mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
            snap = C.build(cfg, {"h1": ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"exp:train": raw_wc}, "errors": []}, None)}, self.out)
        dep_al = [a for a in snap["alerts"] if a["key"] == "dep:exp:train:c1:stall:cycle"]
        self.assertEqual(len(dep_al), 1, snap["alerts"])

        out_dir = Path(self.tmp.name) / "out_wc"
        out_dir.mkdir(parents=True, exist_ok=True)
        sf = Path(self.tmp.name) / "wait_wc.json"
        ov = Path(self.tmp.name) / "ov_wc.json"
        save_json(ov, {"wake": []})
        save_json(out_dir / "snapshot.json", snap)
        cycs, lids = W._lane_cycle_alerts(snap)
        self.assertEqual(lids, {"exp:train"})
        self.assertEqual(len(cycs), 1)
        with mock.patch.object(W.PJ, "archived_msg", return_value=None):
            got = W.wait_check({"id": "p1", "interval": 60, "alerts": {"stale_min": 10}}, out_dir, sf, ov)
        self.assertEqual(list(got.keys()), list(cycs.keys()))
        self.assertNotIn("dep:exp:train:c1:stall:cycle", got)

    def test_dead_dep_skip_healthy_running_or_active_wait_vs_all_dead_stall(self):
        # #882 + #883 联动回归：
        # 1) 并行/共享清单前排 b1/b2/b3 遇 failed 死依赖被跳过，后段健康任务 free1 滑入活跃窗口等待（active_wait=True）或运行（running_n>0）时，
        #    par_dead_dep_stall 必须返回 None，不得误报 0/2 停摆，且 free1 保持 queued/running 而非 blocked，同时保留 dep:...:b1:failed 告警；
        # 2) 待 free1 跑完（.done）后仅剩 b1/b2 及传递下游 b3(after=b2) 全被死依赖卡住时，par_dead_dep_stall 正常命中并输出精准 queue retry 指引。
        now = time.time()
        use_pool = os.name != "nt"
        sid = "demo" if use_pool else "domain"
        host_id = f"pool:{sid}" if use_pool else "domain"
        mh_dir = Path(self.tmp.name) / "mh_882_883"
        mh_dir.mkdir(parents=True, exist_ok=True)
        hosts = Hosts(mh_dir)
        w1 = hosts.worker("m1")
        sched_cfg = {"claim": [{"pool": sid, "projects": None if use_pool else ["p1"]}], **({"pool": sid} if use_pool else {})}
        Path(w1.p.sched).write_text(json.dumps(sched_cfg), encoding="utf-8")
        q_up, q_dn = hosts.queues(
            {
                "up": ["prep_fail|true   # gpus=0", "slow_up|true   # gpus=0"],
                "dn": [
                    "# labmon: par=2",
                    "b1|true   # gpus=0 after=prep_fail",
                    "b2|true   # gpus=0 after=prep_fail",
                    "b3|true   # gpus=0 after=b2",
                    "free1|true   # gpus=0 after=slow_up",
                ],
            },
            "p1",
        )
        os.makedirs(q_up["state"], exist_ok=True)
        os.makedirs(q_dn["state"], exist_ok=True)
        Path(q_up["state"], "prep_fail.failed").write_text("", encoding="utf-8")
        up_reg = hosts.home / "hosts" / "m1" / "queues"
        up_reg.mkdir(parents=True, exist_ok=True)
        (up_reg / (hosts.m.qslug(q_up["root"], "jobs/q.txt") + ".json")).write_text(
            json.dumps({"root": q_up["root"], "jobs": "jobs/q.txt", "project": "p1"}), encoding="utf-8",
        )
        sh_dir = hosts.home / "hosts" / host_id / "shared"
        sh_dir.mkdir(parents=True, exist_ok=True)
        (sh_dir / (hosts.m.qslug(q_dn["root"], "jobs/q.txt") + ".json")).write_text(
            json.dumps({"root": q_dn["root"], "jobs": "jobs/q.txt", "project": "p1"}), encoding="utf-8",
        )

        def _build_pair(st_dict, out_sub):
            od = Path(self.tmp.name) / out_sub
            od.mkdir(parents=True, exist_ok=True)
            hf = od / "hosts.toml"
            hf.write_text(
                '[[hosts]]\nid = "m1"\nlabel = "m1（A100）"\nworker_home = "/shared/wh"\n'
                + (f'[pools.{sid}]\nlabel = "算力池 {sid}"\nhosts = ["m1"]\n' if use_pool else ""),
                encoding="utf-8",
            )
            raw_up = P.queue_gpu_queue({"id": "up_lane", "type": "gpu_queue", "root": q_up["root"], "jobs": "jobs/q.txt", "logs": "logs", "me": "m1"})
            raw_dn = P.queue_gpu_queue({"id": "dn_lane", "type": "gpu_queue", "root": q_dn["root"], "jobs": "jobs/q.txt", "logs": "logs", "readonly": True, "pool": True, "me": "m1"})
            probes = {
                host_id: (None, None),
                "m1": ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"up_lane": raw_up, "dn_lane": raw_dn}, "errors": []}, None),
            }
            glob = {"t": now, "hosts": [{"id": "m1", "label": "m1（A100）", "ok": True, "worker_up": True, "status": st_dict}]}
            with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hf)}):
                base_cfg = CF.load(od / "m.toml", text='id = "p1"\ntitle = "联动测试"\ninterval = 60\n')
                dn_q = {
                    "id": "dn_lane", "name": "共享训练", "host": host_id, "type": "gpu_queue",
                    "root": q_dn["root"], "jobs": "jobs/q.txt", "logs": "logs", "reg_shared": sid, "project": "p1",
                }
                if not use_pool:
                    dn_q["reg_home"] = "/shared/wh"
                cfg = CF.with_queues(base_cfg, [
                    {"id": "up_lane", "name": "上游准备", "host": "m1", "type": "gpu_queue", "root": q_up["root"], "jobs": "jobs/q.txt", "logs": "logs", "project": "p1"},
                    dn_q,
                ])
                with mock.patch.object(C.PO, "claim_view", return_value={"live": {"m1"}, "returned": set()}), \
                     mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
                    return C.build(cfg, probes, od, glob_snap=glob)

        # 阶段 1：slow_up 在跑，free1 跳过死依赖 b1/b2/b3 滑入活跃窗口等待 slow_up（running_n=0, active_wait=True）
        launched = []
        def _fake_launch(r, cards):
            q = r["q"]
            os.makedirs(q["state"], exist_ok=True)
            pid = os.getpid()
            launched.append(r["name"])
            w1.running[r["key"]] = {
                "kind": "queue", "key": r["key"], "project": r["project"], "name": r["name"],
                "q": q, "pid": pid, "t0": now, "gpus": [c["uuid"] for c in cards],
                "ngpu": r["ngpu"], "vram": r["vram"], "ram": r["ram"], "tag": r["tag"],
                "excl": r["excl"], "est_min": r["est_min"], "cpus": r["cpus"], "io": r["io"],
                "est": r["est"], "deps": list(r.get("deps") or ()),
                "deps_any": list(r.get("deps_any") or ()), "cmd": r.get("cmd") or "",
                "use": {}, "stop": q.get("stop", "boundary"),
            }
            cur_p = Path(q["state"], "current")
            prev = cur_p.read_text(encoding="utf-8") if cur_p.exists() else ""
            cur_p.write_text(prev + f"{r['name']} {pid} 2026-12-08 00:00:00 m1\n", encoding="utf-8")
        try:
            with mock.patch.object(w1, "launch", _fake_launch), \
                 mock.patch.object(w1, "alive_job", lambda j: True):
                w1.peer_t = 0
                w1.tick(w1.registry(), True)
                self.assertEqual(launched, ["slow_up"])
                st_wait = json.loads(Path(w1.p.status).read_text(encoding="utf-8"))
                snap_wait = _build_pair(st_wait, "out_882_883_wait")
                ln_wait = next(x for x in snap_wait["lanes"] if x["id"] == "dn_lane")
                self.assertTrue(ln_wait.get("active_wait"))
                self.assertEqual(ln_wait["running_n"], 0)
                self.assertEqual(set(ln_wait["bad"]), {"b1", "b2", "b3"})
                self.assertIsNone(P.par_dead_dep_stall(ln_wait))
                self.assertEqual([a["key"] for a in snap_wait["alerts"] if a["key"].startswith("dep:")], ["dep:dn_lane:b1:failed"])
                self.assertNotIn("0/2 停摆", A._lane_state(ln_wait))
                self.assertEqual(W._job_state_core(snap_wait, "free1", [])["st"], "queued")
                self.assertEqual(W._job_state_core(snap_wait, "b3", [])["st"], "blocked")

                # 阶段 2：slow_up 跑完后 free1 跳过死依赖成功运行（running_n=1），不误判 0/2 停摆且 dep 告警持续保留
                Path(q_up["state"], "slow_up.done").write_text("", encoding="utf-8")
                Path(q_up["state"], "current").unlink(missing_ok=True)
                w1.running.clear()
                w1.peer_t = 0
                w1.tick(w1.registry(), True)
                self.assertIn("free1", launched)
                st_run = json.loads(Path(w1.p.status).read_text(encoding="utf-8"))
                snap_run = _build_pair(st_run, "out_882_883_run")
                ln_run = next(x for x in snap_run["lanes"] if x["id"] == "dn_lane")
                self.assertEqual(ln_run["running_n"], 1)
                self.assertIsNone(P.par_dead_dep_stall(ln_run))
                self.assertEqual([a["key"] for a in snap_run["alerts"] if a["key"].startswith("dep:")], ["dep:dn_lane:b1:failed"])
                self.assertEqual(W._job_state_core(snap_run, "free1", [])["st"], "running")

                # 阶段 3：free1 已完成，仅剩 b1/b2/b3 全部卡死依赖 -> 必须命中 par_dead_dep_stall 并给出精准 queue retry 指引
                Path(q_dn["state"], "current").unlink(missing_ok=True)
                Path(q_dn["state"], "free1.done").write_text("", encoding="utf-8")
                w1.running.clear()
                w1.peer_t = 0
                w1.tick(w1.registry(), True)
                st_stall = json.loads(Path(w1.p.status).read_text(encoding="utf-8"))
                snap_stall = _build_pair(st_stall, "out_882_883_stall")
                ln_stall = next(x for x in snap_stall["lanes"] if x["id"] == "dn_lane")
                self.assertFalse(ln_stall.get("active_wait"))
                self.assertEqual(P.par_dead_dep_stall(ln_stall), {"dep": "failed", "par": 2, "bad_n": 3, "behind": 0, "running_n": 0})
                dep_al = [a for a in snap_stall["alerts"] if a["key"] == "dep:dn_lane:b1:stall:failed"]
                self.assertEqual(len(dep_al), 1, snap_stall["alerts"])
                self.assertIn(f"labmon queue retry m1 jobs/q.txt --project p1 --root {shlex.quote(q_up['root'])} --job prep_fail", dep_al[0]["msg"])
        finally:
            hosts.close()

    def test_shared_pool_intrinsic_cycle_skip_vs_window_deadlock(self):
        # #882 + #883 共享车道联动回归：
        # 1) 共享车道前排固有环 A<->B + 健康任务 W 等 slow_up：win_deadlock=False、active_wait=True，不误报 0/2 停摆，W 保持 queued，
        #    同时 overview._cycle_wakes 与 waits._lane_cycle_alerts 仍以一致的 cycle_wake_key 去重；
        # 2) 共享车道真 #334 窗口死锁 [a1 after=b1, b1 after=c1, c1]：win_deadlock=True 经 _shared_view 透传，命中 0/2 停摆且 c1 准确判 blocked。
        now = time.time()
        use_pool = os.name != "nt"
        sid = "demo" if use_pool else "domain"
        host_id = f"pool:{sid}" if use_pool else "domain"
        mh_dir = Path(self.tmp.name) / "mh_cyc_vs_wl"
        mh_dir.mkdir(parents=True, exist_ok=True)
        hosts = Hosts(mh_dir)
        w1 = hosts.worker("m1")
        sched_cfg = {"claim": [{"pool": sid, "projects": None if use_pool else ["p1"]}], **({"pool": sid} if use_pool else {})}
        Path(w1.p.sched).write_text(json.dumps(sched_cfg), encoding="utf-8")
        q_up, q_cyc, q_wl = hosts.queues(
            {
                "up": ["slow_up|true   # gpus=0"],
                "cyc": ["# labmon: par=2", "A|true   # gpus=0 after=B", "B|true   # gpus=0 after=A", "W|true   # gpus=0 after=slow_up"],
                "wl": ["# labmon: par=2", "a1|true   # gpus=0 after=b1", "b1|true   # gpus=0 after=c1", "c1|true   # gpus=0"],
            },
            "p1",
        )
        for qx in (q_up, q_cyc, q_wl):
            os.makedirs(qx["state"], exist_ok=True)
        up_reg = hosts.home / "hosts" / "m1" / "queues"
        up_reg.mkdir(parents=True, exist_ok=True)
        (up_reg / (hosts.m.qslug(q_up["root"], "jobs/q.txt") + ".json")).write_text(
            json.dumps({"root": q_up["root"], "jobs": "jobs/q.txt", "project": "p1"}), encoding="utf-8",
        )
        sh_dir = hosts.home / "hosts" / host_id / "shared"
        sh_dir.mkdir(parents=True, exist_ok=True)
        for qx in (q_cyc, q_wl):
            (sh_dir / (hosts.m.qslug(qx["root"], "jobs/q.txt") + ".json")).write_text(
                json.dumps({"root": qx["root"], "jobs": "jobs/q.txt", "project": "p1"}), encoding="utf-8",
            )
        launched = []
        def _fake_launch(r, cards):
            q = r["q"]
            os.makedirs(q["state"], exist_ok=True)
            pid = 91000 + len(launched) + 1
            launched.append(r["name"])
            w1.running[r["key"]] = {
                "kind": "queue", "key": r["key"], "project": r["project"], "name": r["name"],
                "q": q, "pid": pid, "t0": now, "gpus": [c["uuid"] for c in cards],
                "ngpu": r["ngpu"], "vram": r["vram"], "ram": r["ram"], "tag": r["tag"],
                "excl": r["excl"], "est_min": r["est_min"], "cpus": r["cpus"], "io": r["io"],
                "est": r["est"], "deps": list(r.get("deps") or ()),
                "deps_any": list(r.get("deps_any") or ()), "cmd": r.get("cmd") or "",
                "use": {}, "stop": q.get("stop", "boundary"),
            }
            cur_p = Path(q["state"], "current")
            prev = cur_p.read_text(encoding="utf-8") if cur_p.exists() else ""
            cur_p.write_text(prev + f"{r['name']} {pid} 2026-12-08 00:00:00 m1\n", encoding="utf-8")
        try:
            with mock.patch.object(w1, "launch", _fake_launch), \
                 mock.patch.object(w1, "alive_job", lambda j: True):
                w1.peer_t = 0
                w1.tick(w1.registry(), True)
                self.assertEqual(launched, ["slow_up"])
                st = json.loads(Path(w1.p.status).read_text(encoding="utf-8"))
        finally:
            hosts.close()
        glob_hosts = [{"id": "m1", "label": "m1（A100）", "ok": True, "worker_up": True, "status": st}]
        od = Path(self.tmp.name) / "out_cyc_vs_wl"
        od.mkdir(parents=True, exist_ok=True)
        hf = od / "hosts.toml"
        hf.write_text(
            '[[hosts]]\nid = "m1"\nlabel = "m1（A100）"\nworker_home = "/shared/wh"\n'
            + (f'[pools.{sid}]\nlabel = "算力池 {sid}"\nhosts = ["m1"]\n' if use_pool else ""),
            encoding="utf-8",
        )
        raw_cyc = P.queue_gpu_queue({"id": "cyc_lane", "type": "gpu_queue", "root": q_cyc["root"], "jobs": "jobs/q.txt", "logs": "logs", "readonly": True, "me": "m1"})
        raw_wl = P.queue_gpu_queue({"id": "wl_lane", "type": "gpu_queue", "root": q_wl["root"], "jobs": "jobs/q.txt", "logs": "logs", "readonly": True, "me": "m1"})
        probes = {
            host_id: (None, None),
            "m1": ({"t": now, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"cyc_lane": raw_cyc, "wl_lane": raw_wl}, "errors": []}, None),
        }
        with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hf)}):
            base_cfg = CF.load(od / "m.toml", text='id = "p1"\ntitle = "环与窗口死锁测试"\ninterval = 60\n')
            q_defs = []
            for lid, nm, qx in (("cyc_lane", "固有环车道", q_cyc), ("wl_lane", "窗口死锁车道", q_wl)):
                qd = {"id": lid, "name": nm, "host": host_id, "type": "gpu_queue", "root": qx["root"], "jobs": "jobs/q.txt", "logs": "logs", "reg_shared": sid, "project": "p1"}
                if not use_pool:
                    qd["reg_home"] = "/shared/wh"
                q_defs.append(qd)
            cfg = CF.with_queues(base_cfg, q_defs)
            with mock.patch.object(C.PO, "claim_view", return_value={"live": {"m1"}, "returned": set()}), \
                 mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
                snap = C.build(cfg, probes, od, glob_snap={"t": now, "hosts": glob_hosts})
        ln_cyc = next(x for x in snap["lanes"] if x["id"] == "cyc_lane")
        ln_wl = next(x for x in snap["lanes"] if x["id"] == "wl_lane")
        self.assertFalse(ln_cyc.get("win_deadlock"))
        self.assertTrue(ln_cyc.get("active_wait"))
        self.assertIsNone(P.par_dead_dep_stall(ln_cyc))
        self.assertEqual(W._job_state_core(snap, "W", [])["st"], "queued")
        self.assertEqual(W._job_state_core(snap, "A", [])["st"], "blocked")

        self.assertTrue(ln_wl.get("win_deadlock"))
        self.assertEqual(P.par_dead_dep_stall(ln_wl), {"dep": "cycle", "par": 2, "bad_n": 2, "behind": 1, "running_n": 0})
        st_c1 = W._job_state_core(snap, "c1", [])
        self.assertEqual(st_c1["st"], "blocked")
        self.assertIn("并行窗口已死锁", st_c1["blocked_why"])
        self.assertTrue(any(a["key"] == "dep:wl_lane:a1:stall:cycle" for a in snap["alerts"]), snap["alerts"])
        # overview._cycle_wakes 与 waits._lane_cycle_alerts 对两条车道生成完全一致的去重键集合
        wakes = O._cycle_wakes(glob_hosts)
        cycs, _ = W._lane_cycle_alerts(snap)
        self.assertEqual({w["key"] for w in wakes}, set(cycs.keys()))

    def test_shared_pool_deadline_held_healthy_job_not_stalled_or_jobwatch_blocked(self):
        # 熔断清盘切面 B 回归（P1，真实 Worker.tick -> collect.build -> waits.JobWatch 全链路）：
        # par=2 共享清单跳过两条 failed 死依赖（b1/b2）后，后段健康任务 h1 仅因本机临时 deadline 暂缓；
        # 1) shared=True 仍隔离单机 held 文案（lane.held / lane.paused 为 None），但 active_wait=True 必须保留健康行信息；
        # 2) par_dead_dep_stall 返回 None（不误报 0/2 停摆），_job_state_core 保持 h1 为 queued；
        # 3) 连续 2 份新鲜快照喂给真实 JobWatch，绝不终结等待；
        # 4) 临时 deadline 到期清除后，无需修复失败上游，h1 在下一轮立即放行。
        now = time.time()
        use_pool = os.name != "nt"
        sid = "demo" if use_pool else "domain"
        host_id = f"pool:{sid}" if use_pool else "domain"
        mh_dir = Path(self.tmp.name) / "mh_deadline_hold"
        mh_dir.mkdir(parents=True, exist_ok=True)
        hosts = Hosts(mh_dir)
        w1 = hosts.worker("m1")
        sched_cfg = {"claim": [{"pool": sid, "projects": None if use_pool else ["p1"]}], **({"pool": sid} if use_pool else {})}
        Path(w1.p.sched).write_text(json.dumps(sched_cfg), encoding="utf-8")
        q_dn, = hosts.queues(
            {
                "dn": [
                    "# labmon: par=2",
                    "prep_fail|true   # gpus=0",
                    "b1|true   # gpus=0 est_min=5 after=prep_fail",
                    "b2|true   # gpus=0 est_min=5 after=prep_fail",
                    "h1|true   # gpus=0 est_min=120",
                ],
            },
            "p1",
        )
        os.makedirs(q_dn["state"], exist_ok=True)
        Path(q_dn["state"], "prep_fail.failed").write_text("", encoding="utf-8")
        sh_dir = hosts.home / "hosts" / host_id / "shared"
        sh_dir.mkdir(parents=True, exist_ok=True)
        (sh_dir / (hosts.m.qslug(q_dn["root"], "jobs/q.txt") + ".json")).write_text(
            json.dumps({"root": q_dn["root"], "jobs": "jobs/q.txt", "project": "p1"}), encoding="utf-8",
        )
        # 本机临时 deadline（30 分钟后截止）：est_min=5 的 b1/b2 不受 deadline 挡住仍报 dep=failed，est_min=120 的 h1 被 deadline 暂缓
        Path(w1.p.overrides).write_text(json.dumps([{
            "id": "dl_tmp", "kind": "deadline", "at": now + 1800, "until": now + 3600, "t": int(now), "why": "临时续租截止",
        }]), encoding="utf-8")
        launched = []

        def _fake_launch(r, cards):
            q = r["q"]
            os.makedirs(q["state"], exist_ok=True)
            pid = os.getpid()
            launched.append(r["name"])
            w1.running[r["key"]] = {
                "kind": "queue", "key": r["key"], "project": r["project"], "name": r["name"],
                "q": q, "pid": pid, "t0": now, "gpus": [c["uuid"] for c in cards],
                "ngpu": r["ngpu"], "vram": r["vram"], "ram": r["ram"], "tag": r["tag"],
                "excl": r["excl"], "est_min": r["est_min"], "cpus": r["cpus"], "io": r["io"],
                "est": r["est"], "deps": list(r.get("deps") or ()),
                "deps_any": list(r.get("deps_any") or ()), "cmd": r.get("cmd") or "",
                "use": {}, "stop": q.get("stop", "boundary"),
            }
            cur_p = Path(q["state"], "current")
            prev = cur_p.read_text(encoding="utf-8") if cur_p.exists() else ""
            cur_p.write_text(prev + f"{r['name']} {pid} 2026-12-08 00:00:00 m1\n", encoding="utf-8")

        def _build_snap(st_dict, gen_t, out_sub):
            od = Path(self.tmp.name) / out_sub
            od.mkdir(parents=True, exist_ok=True)
            hf = od / "hosts.toml"
            hf.write_text(
                '[[hosts]]\nid = "m1"\nlabel = "m1（A100）"\nworker_home = "/shared/wh"\n'
                + (f'[pools.{sid}]\nlabel = "算力池 {sid}"\nhosts = ["m1"]\n' if use_pool else ""),
                encoding="utf-8",
            )
            raw_dn = P.queue_gpu_queue({"id": "dn_lane", "type": "gpu_queue", "root": q_dn["root"], "jobs": "jobs/q.txt", "logs": "logs", "readonly": True, "pool": True, "me": "m1"})
            probes = {
                host_id: (None, None),
                "m1": ({"t": gen_t, "gpu": [], "gpu_procs": [], "mounts": [], "checks": [], "queues": {"dn_lane": raw_dn}, "errors": []}, None),
            }
            glob = {"t": gen_t, "hosts": [{"id": "m1", "label": "m1（A100）", "ok": True, "worker_up": True, "status": st_dict}]}
            with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hf)}):
                base_cfg = CF.load(od / "m.toml", text='id = "p1"\ntitle = "临时截止联动"\ninterval = 60\n')
                dn_q = {
                    "id": "dn_lane", "name": "共享训练", "host": host_id, "type": "gpu_queue",
                    "root": q_dn["root"], "jobs": "jobs/q.txt", "logs": "logs", "reg_shared": sid, "project": "p1",
                }
                if not use_pool:
                    dn_q["reg_home"] = "/shared/wh"
                cfg = CF.with_queues(base_cfg, [dn_q])
                with mock.patch.object(C.PO, "claim_view", return_value={"live": {"m1"}, "returned": set()}), \
                     mock.patch.object(C.EP, "duplicate_jobs", return_value={}):
                    snap = C.build(cfg, probes, od, glob_snap=glob)
            snap["generated"] = gen_t
            return snap

        try:
            with mock.patch.object(w1, "launch", _fake_launch), \
                 mock.patch.object(w1, "alive_job", lambda j: True):
                w1.peer_t = 0
                w1.tick(w1.registry(), True)
                self.assertEqual(launched, [])
                st1 = json.loads(Path(w1.p.status).read_text(encoding="utf-8"))
                by_name = {w["name"]: w for w in st1.get("waiting") or [] if w.get("name")}
                self.assertEqual(by_name["b1"]["dep"], "failed")
                self.assertEqual(by_name["b2"]["dep"], "failed")
                self.assertIsNone(by_name["h1"]["dep"])
                self.assertEqual(by_name["h1"]["held"], "deadline")

                snap1 = _build_snap(st1, now + 10, "out_dl_1")
                ln1 = snap1["lanes"][0]
                self.assertEqual((ln1["dep"], ln1["head"], ln1["running_n"]), ("failed", "b1", 0))
                self.assertIsNone(ln1.get("held"))
                self.assertIsNone(ln1.get("paused"))
                self.assertTrue(ln1.get("active_wait"))
                self.assertIsNone(P.par_dead_dep_stall(ln1))
                self.assertEqual([a["key"] for a in snap1["alerts"] if a["key"].startswith("dep:")], ["dep:dn_lane:b1:failed"])
                self.assertEqual(W._job_state_core(snap1, "h1", [])["st"], "queued")
                self.assertEqual(W._job_state_core(snap1, "b1", [])["st"], "blocked")

                # 真实 JobWatch 连续喂入 2 份新鲜快照：h1 绝不能被终结为 blocked
                jw_out = Path(self.tmp.name) / "jw_dl"
                jw_out.mkdir(parents=True, exist_ok=True)
                ov_p = Path(self.tmp.name) / "ov_dl.json"
                save_json(ov_p, {"wake": []})
                cfg_jw = {"id": "p1", "interval": 60, "alerts": {"stale_min": 10}}
                jw = W.JobWatch(cfg_jw, jw_out, ["h1"], overview=ov_p)
                jw.t0 = now
                with mock.patch.object(W.PJ, "archived_msg", return_value=None), \
                     mock.patch.object(W.DB, "query_usage", return_value=[]):
                    save_json(jw_out / "snapshot.json", snap1)
                    res1 = jw.check()
                    self.assertFalse(res1[("p1", "h1")]["final"])
                    self.assertEqual(res1[("p1", "h1")]["st"], "queued")

                    snap2 = _build_snap(st1, now + 20, "out_dl_2")
                    save_json(jw_out / "snapshot.json", snap2)
                    res2 = jw.check()
                    self.assertFalse(res2[("p1", "h1")]["final"])
                    self.assertEqual(res2[("p1", "h1")]["st"], "queued")

                # 临时 deadline 清除后，无需修复 prep_fail，下一轮 h1 立刻放行
                Path(w1.p.overrides).write_text("[]", encoding="utf-8")
                w1.peer_t = 0
                w1.tick(w1.registry(), True)
                self.assertEqual(launched, ["h1"])
        finally:
            hosts.close()


if __name__ == "__main__":
    unittest.main()

"""Issue #869 回归与真实上游集成测试：
- probe.DEAD_DEPS / aggregate_lane_waiting / par_dead_dep_stall 唯一实现；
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
from labmon import collect as C
from labmon import config as CF
from labmon import overview as O
from labmon import pool as PO
from labmon import probe as P
from labmon import store as DB
from labmon import waits as W
from labmon.state import save_json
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
        # api._lane_state 在 cycle 停摆时不建议 queue retry
        cyc_state = A._lane_state({"par": 2, "dep": "cycle", "bad": {"c1": "环", "c2": "环"}, "running_n": 0, "unfinished": 3})
        self.assertIn("依赖死锁占满", cyc_state)
        self.assertIn("labmon queue rm", cyc_state)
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

        # cycle 严重度高于 failed
        items_cyc = items + [{"name": "j_cyc", "why": "依赖成环", "dep": "cycle"}]
        agg_c = P.aggregate_lane_waiting(items_cyc, shared=True)
        self.assertEqual((agg_c["dep"], agg_c["head"]), ("cycle", "j_cyc"))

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

        # 单机模式（shared=False）照常透传 held 与 held_t
        agg_single = P.aggregate_lane_waiting(all_held, ovt={"drain": 1234}, shared=False)
        self.assertEqual((agg_single["held"], agg_single["held_t"]), ("drain", 1234))

    def test_par_dead_dep_stall_boundaries_and_legacy_compat(self):
        # par=1、dep=wait、running_n>0、bad<par 均不命中
        self.assertIsNone(P.par_dead_dep_stall({"par": 1, "dep": "failed", "bad": {"a": "x"}, "running_n": 0, "unfinished": 3}))
        self.assertIsNone(P.par_dead_dep_stall({"par": 2, "dep": "wait", "bad": {"a": "x", "b": "x"}, "running_n": 0, "unfinished": 3}))
        self.assertIsNone(P.par_dead_dep_stall({"par": 2, "dep": "failed", "bad": {"a": "x", "b": "x"}, "running_n": 1, "unfinished": 4}))
        self.assertIsNone(P.par_dead_dep_stall({"par": 2, "dep": "failed", "bad": {"a": "x"}, "running_n": 0, "unfinished": 4}))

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
            ["# par=2", "c1|echo 1  # after=c2", "c2|echo 2  # after=c1", "tail1|echo 3"],
        )
        wst = {
            "m1": _member_entry("m1", self.root, "jobs/q.txt", [
                {"root": str(self.root), "queue": "jobs/q.txt", "name": "c1", "dep": "cycle", "why": "依赖成环：c1 -> c2 -> c1"},
                {"root": str(self.root), "queue": "jobs/q.txt", "name": "c2", "dep": "cycle", "why": "依赖成环：c2 -> c1 -> c2"},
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
        for w in (w1, w2):
            w.peer_t = 0
            w.tick(w.registry(), True)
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
        sh_dir = hosts.home / "hosts" / host_id / "shared"
        sh_dir.mkdir(parents=True, exist_ok=True)
        (sh_dir / (hosts.m.qslug(q["root"], "jobs/q.txt") + ".json")).write_text(
            json.dumps({"root": q["root"], "jobs": "jobs/q.txt", "project": "p1"}), encoding="utf-8",
        )
        for w in (w1, w2):
            w.peer_t = 0
            w.tick(w.registry(), True)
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
            self.assertEqual(P.par_dead_dep_stall(ln), {"dep": "cycle", "par": 3, "bad_n": 3, "behind": 1, "running_n": 0})
            cycs, _ = W._lane_cycle_alerts(snap)
            self.assertEqual(list(cycs.keys()), [wakes[0]["key"]])
            save_json(out_dir / "snapshot.json", snap)
            second = W.wait_check(cfg, out_dir, sf, ov)
            # failed:prep 是任务失败告警（独立于 cycle），但 cycle_wake_key 绝不二次唤醒
            self.assertNotIn(wakes[0]["key"], second)
            self.assertFalse(any(k.startswith("cycle:") or k.startswith("dep:") for k in second), second)


if __name__ == "__main__":
    unittest.main()

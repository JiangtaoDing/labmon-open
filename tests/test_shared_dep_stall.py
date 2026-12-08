"""Issue #869 回归与真实上游集成测试：
- probe.DEAD_DEPS / aggregate_lane_waiting / par_dead_dep_stall 唯一实现；
- 算力池共享车道（readonly=True -> _shared_view -> collect.build）透传 dep/head/bad/cpu_wait、单机 held 隔离与成员机顺序无关；
- 并行窗口被 failed/missing/cycle 死依赖占满致 0/par 停摆时的 dep: 升级告警、api._lane_state 与 waits._job_state_core / _lane_cycle_alerts / wait_check 联动。
"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from labmon import api as A
from labmon import collect as C
from labmon import config as CF
from labmon import probe as P
from labmon import store as DB
from labmon import waits as W
from labmon.state import save_json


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
            "shared_lists": [{"root": str(root), "jobs": jobs, "par": par, "fc": True}],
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
        self.assertIn("labmon queue retry pool:demo jobs/q.txt", dep_al2[0]["msg"])
        self.assertIn("labmon queue rm pool:demo jobs/q.txt", dep_al2[0]["msg"])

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


if __name__ == "__main__":
    unittest.main()

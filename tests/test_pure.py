"""看板与 worker 共用纯模块（labmon/worker/pure.py）的离线测试（#168 第 2 步）。

    python -m unittest tests.test_pure -v
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from labmon import collect, config, fleet, overview, state, users, waits, worker
from labmon.worker import pure as P


class PureBehaviorTest(unittest.TestCase):
    def test_file_sig_strict_and_change(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "a.txt"
            self.assertIsNone(P.file_sig(f))
            with self.assertRaises(OSError):
                P.file_sig(f, strict=True)
            f.write_text("one")
            s1 = P.file_sig(f)
            self.assertIsNotNone(s1)
            self.assertEqual(s1, P.file_sig(f, strict=True))
            f.write_text("one-two")
            self.assertNotEqual(s1, P.file_sig(f))

    def test_parse_jsonl_skips_corrupt_lines(self):
        text = '{"a": 1}\nnot-json\n{"b": "中文"}\n{"half":\n'
        self.assertEqual(P.parse_jsonl(text), [{"a": 1}, {"b": "中文"}])
        self.assertEqual(P.parse_jsonl(""), [])
        self.assertEqual(P.parse_jsonl(None), [])

    def test_list_path_and_same_list(self):
        self.assertEqual(P.list_path("/data/proj", "jobs/q.txt"), "/data/proj/jobs/q.txt")
        self.assertEqual(P.list_path("/data/proj/", "./a/../jobs/q.txt"), "/data/proj/jobs/q.txt")
        reg = {"root": "/data/proj", "jobs": "jobs/q.txt"}
        self.assertTrue(P.same_list(reg, "/data/proj", "./jobs/q.txt"))
        self.assertTrue(P.same_list(reg, "/data/proj/jobs", "q.txt"))
        self.assertFalse(P.same_list(reg, "/data/proj", "jobs/other.txt"))
        self.assertFalse(P.same_list({"root": "/data/proj"}, "/data/proj", "jobs/q.txt"))

    def test_is_hold_and_group_re(self):
        for n in ("hold", "hold_1", "x_hold2", "pause-a", "A.PAUSE"):
            self.assertTrue(P.is_hold(n), n)
        for n in ("threshold", "household", "unpaused", "train_s1", "", None):
            self.assertFalse(P.is_hold(n), n)
        self.assertEqual(P.GROUP_RE.match("exp1_s0").group(1), "exp1")
        self.assertEqual(P.GROUP_RE.match("vit-b-1").group(1), "vit")
        self.assertIsNone(P.GROUP_RE.match("plain"))

    def test_job_key(self):
        self.assertEqual(P.job_key("run1", "p1"), ("p1", "run1"))
        self.assertEqual(P.job_key("p2/run1", "p1"), ("p2", "run1"))
        self.assertEqual(P.job_key("p2/sub/run1", "p1"), ("p2", "sub/run1"))

    def test_overrun_left(self):
        self.assertEqual(P.overrun_left(0), P.OVER_MIN_S)
        self.assertEqual(P.overrun_left(1000), P.OVER_MIN_S)
        self.assertAlmostEqual(P.overrun_left(5000), 5000 * P.OVER_FRAC)

    def test_person_use(self):
        pol = {"own": {"a": "alice", "b": "alice", "c": "bob"}}
        use = {"a": 1.5, "b": 2.0, "c": 0.5, "d": 3.0}
        self.assertEqual(P.person_use(pol, use), {"alice": 3.5, "bob": 0.5, None: 3.0})
        self.assertEqual(P.person_use({}, {"a": 2.0}), {None: 2.0})

    def test_mem_unevictable(self):
        self.assertEqual(P.mem_unevictable(100, 30, 20), 50)
        self.assertEqual(P.mem_unevictable(40, 30, 20), 0)

    def test_proc_tree_filters_missing_and_handles_cycles(self):
        procs = {
            1: {"ppid": 0},
            10: {"ppid": 1},
            11: {"ppid": 10},
            12: {"ppid": 11},
            20: {"ppid": 21},
            21: {"ppid": 20},
        }
        self.assertEqual(set(P.proc_tree(procs, [10, 999])), {10, 11, 12})
        self.assertEqual(set(P.proc_tree(procs, [20])), {20, 21})

    def test_proc_tree_pgids_and_exclude(self):
        procs = {
            1: {"ppid": 0, "pgid": 1},
            10: {"ppid": 1, "pgid": 10},
            11: {"ppid": 10, "pgid": 10},
            12: {"ppid": 11, "pgid": 10},
            13: {"ppid": 1, "pgid": 10},       # 脱壳孤儿，仍在同 pgid
            14: {"ppid": 13, "pgid": 14},      # 脱壳孤儿的子进程（改了 pgid）
            99: {"ppid": 1, "pgid": 99},
        }
        self.assertEqual(set(P.proc_tree(procs, [10], pgids=(10,))), {10, 11, 12, 13, 14})
        self.assertEqual(set(P.proc_tree(procs, [10], pgids=(10,), exclude={11})), {10, 13, 14})

    def test_script_arg(self):
        self.assertEqual(P.script_arg(["python3", "-W", "ignore", "./d/../a.py", "--x"], "/w"), ("/w/a.py", 4))
        self.assertEqual(P.script_arg(["python", "-uc", "print(1)"], "/w"), ("-c", 2))
        self.assertEqual(P.script_arg(["python", "-m", "pkg.mod"], "/w"), ("-m pkg.mod", 3))
        self.assertEqual(P.script_arg(["python", "--", "a.py"], "/w"), ("/w/a.py", 3))
        self.assertEqual(P.script_arg(["bash", "-o", "errexit", "run.sh"], "/w"), ("/w/run.sh", 4))
        self.assertEqual(P.script_arg(["bash", "-s"], "/w"), ("-s", 2))
        self.assertIsNone(P.script_arg(["python"], "/w"))
        self.assertIsNone(P.script_arg(["/usr/bin/sleep", "10"], "/w"))

    def test_par_window_blocks_and_cycle_wake_key(self):
        # par=3 窗口内 3 个任务均依赖窗口外上游 -> 检出窗口死锁
        lanes = [("p1", ["J1", "J2", "J3", "U1", "U2"],
                  {"J1": [("p1", "U1")], "J2": [("p1", "U1")], "J3": [("p1", "U2")]}, 3)]
        act = {("p1", n) for n in ("J1", "J2", "J3", "U1", "U2")}
        self.assertEqual(P.par_window_blocks(lanes, act), {0: (["J1", "J2", "J3"], ["U1", "U2"])})
        # par=2 间接链式依赖窗口外（A -> B -> C）-> 检出窗口死锁
        lanes2 = [("p1", ["A", "B", "C"], {"A": [("p1", "B")], "B": [("p1", "C")]}, 2)]
        self.assertEqual(P.par_window_blocks(lanes2, {("p1", n) for n in ("A", "B", "C")}), {0: (["A", "B"], ["C"])})
        # par=2 窗口内 B 等另一条清单可解任务 Y -> 不误报
        lanes3 = [
            ("p1", ["A", "B", "U"], {"A": [("p1", "U")], "B": [("p1", "Y")]}, 2),
            ("p1", ["Y"], {}, 1),
        ]
        self.assertEqual(P.par_window_blocks(lanes3, {("p1", n) for n in ("A", "B", "U", "Y")}), {})
        # par=2 先跑完无依赖行 A 后，剩余 [B, C, D] 窗口死锁 -> 提前检出
        lanes4 = [("p1", ["A", "B", "C", "D"], {"B": [("p1", "D")], "C": [("p1", "D")]}, 2)]
        self.assertEqual(P.par_window_blocks(lanes4, {("p1", n) for n in ("A", "B", "C", "D")}), {0: (["B", "C"], ["D"])})
        # cycle_wake_key 规范化路径与去重排序任务名
        self.assertEqual(
            P.cycle_wake_key("h1", "/r/proj/", "./sub/../q.txt", ["J2", "J1", "J2"]),
            "cycle:h1:/r/proj/q.txt:J1,J2",
        )


class SingleSourceIdentityTest(unittest.TestCase):
    def test_board_and_worker_share_identical_objects(self):
        """看板与 worker 均直接复用 labmon.worker.pure 的唯一实现。"""
        self.assertIs(state.file_sig, P.file_sig)
        self.assertIs(state.parse_rows, P.parse_jsonl)
        self.assertIs(config.GIB, P.GIB)
        self.assertIs(config.STALE_S, P.STALE_S)
        self.assertIs(config.POOL, P.POOL)
        self.assertIs(config.HOLD_RE, P.HOLD_RE)
        self.assertIs(config.AUTO_GROUP_RE, P.GROUP_RE)
        self.assertIs(collect.overrun_left, P.overrun_left)
        self.assertIs(collect.list_path, P.list_path)
        self.assertIs(collect.is_hold, P.is_hold)
        self.assertIs(users.same_list, P.same_list)
        self.assertIs(waits.job_key, P.job_key)
        self.assertIs(waits.cycle_wake_key, P.cycle_wake_key)
        self.assertIs(overview.person_use, P.person_use)
        self.assertIs(overview.cycle_wake_key, P.cycle_wake_key)
        self.assertIs(fleet.mem_unevictable, P.mem_unevictable)
        self.assertIs(fleet.proc_tree, P.proc_tree)
        self.assertIs(fleet.script_arg, P.script_arg)
        self.assertIs(worker.HOLD_RE, P.HOLD_RE)
        self.assertIs(worker.GROUP_RE, P.GROUP_RE)
        self.assertIs(worker.overrun_left, P.overrun_left)
        self.assertIs(worker.mem_unevictable, P.mem_unevictable)
        self.assertIs(worker.proc_tree, P.proc_tree)
        self.assertIs(worker.person_use, P.person_use)
        self.assertIs(worker.par_window_blocks, P.par_window_blocks)
        self.assertIs(worker.script_arg, P.script_arg)
        self.assertEqual(worker.STATUS_STALE_S, P.STALE_S)
        from labmon import agent as AG
        self.assertIs(AG.sync_content_hash, P.sync_content_hash)
        self.assertIs(AG.probe_hashes, P.probe_hashes)
        self.assertIs(AG.merge_probe_delta, P.merge_probe_delta)

    def test_sync_hash_and_probe_delta_merge_single_source(self):
        """#572：两级内容哈希与清单级增量打包/合并唯一实现，含失配拦截；Agent 客户端不另留哈希副本。"""
        from labmon import labmon_agent as LA

        for name in ("_sync_content_hash", "_probe_content_hash", "_build_probe_delta"):
            self.assertFalse(hasattr(LA, name), name)

        p1 = {
            "t": 1000.0,
            "host": "h1",
            "gpu": [{"index": 0, "util": 10.0}],
            "queues": {
                "q:a": {"jobs": [{"name": "j1"}], "marks": {"j1.done": 900.0}},
                "q:b": {"jobs": [{"name": "j2"}], "marks": {}},
                "q:c": {"jobs": [{"name": "j3"}], "marks": {"j3.done": 800.0}},
            },
        }
        # 整份哈希只忽略顶层 t；顶层其余字段或任一清单变了都变
        p1_later = dict(p1, t=1015.5)
        sha1, qshas = P.probe_hashes(p1)
        self.assertEqual(P.probe_hashes(p1_later)[0], sha1)
        self.assertNotEqual(P.probe_hashes(dict(p1, host="h2"))[0], sha1)
        self.assertNotEqual(P.probe_hashes(dict(p1, queues=dict(p1["queues"], **{"q:c": {"jobs": []}})))[0], sha1)
        self.assertNotEqual(P.sync_content_hash(p1), P.sync_content_hash(p1_later))
        self.assertEqual(qshas, P.probe_queue_hashes(p1))
        self.assertEqual(set(qshas.keys()), {"q:a", "q:b", "q:c"})
        self.assertEqual(P.probe_hashes(None), (None, {}))

        # 构造清单增（q:d）、改（q:b）、删（q:c）、保留未变（q:a）
        p2 = {
            "t": 1030.0,
            "host": "h1",
            "gpu": [{"index": 0, "util": 55.0}],
            "queues": {
                "q:a": {"jobs": [{"name": "j1"}], "marks": {"j1.done": 900.0}},
                "q:b": {"jobs": [{"name": "j2"}], "marks": {"j2.done": 1020.0}},
                "q:d": {"jobs": [{"name": "j4"}], "marks": {}},
            },
        }
        sha2, qshas2 = P.probe_hashes(p2)
        delta, unchanged, is_delta = P.build_probe_delta(p2, qshas, qshas2)
        self.assertEqual(P.build_probe_delta(p2, qshas), (delta, unchanged, is_delta))
        self.assertTrue(is_delta)
        self.assertEqual(set(delta["queues"].keys()), {"q:b", "q:d"})
        self.assertEqual(unchanged, {"q:a": qshas["q:a"]})

        # 服务端合并：结果应精确含 {q:a, q:b, q:d} 且 q:c 已删，整份哈希与清单哈希都与 p2 一致
        merged, m_sha, m_q, err = P.merge_probe_delta(p1, delta, unchanged, expected_probe_sha=sha2, prev_queue_shas=qshas)
        self.assertIsNone(err)
        self.assertEqual(merged, p2)
        self.assertEqual((m_sha, m_q), (sha2, qshas2))

        # 异常恢复边界：缺基线、清单缺失、单清单哈希失配、重复键、整份哈希失配均拒绝
        self.assertIsNotNone(P.merge_probe_delta(None, delta, unchanged)[3])
        self.assertIsNotNone(P.merge_probe_delta(p1, delta, {"q:missing": "deadbeef"})[3])
        self.assertIsNotNone(P.merge_probe_delta(p1, delta, {"q:a": "0" * 64})[3])
        self.assertIsNotNone(P.merge_probe_delta(p1, delta, {"q:b": qshas["q:b"]})[3])
        self.assertIsNotNone(P.merge_probe_delta(p1, delta, unchanged, expected_probe_sha="f" * 64)[3])
        # 落盘的清单哈希与正文不符时（没缓存命中）按正文重算核对
        self.assertIsNotNone(P.merge_probe_delta(dict(p1, queues=dict(p1["queues"], **{"q:a": {"jobs": []}})), delta, unchanged)[3])

    def test_other_load_supports_project_set_and_cli_fit_isolation(self):
        """#444：other_load 支持项目集合；worker fit 带 project 脱敏他人任务；worker override 带 --expect-by 仅回显目标项目。"""
        import io
        import json
        import tempfile
        import time
        from contextlib import redirect_stdout
        from unittest import mock
        from labmon.worker import cli as WC
        from labmon.worker import common as WCM
        from labmon.worker import fit as WFT

        now = time.time()
        st = {
            "t": now,
            "info": {"gpus": [{"i": 0, "uuid": "GPU-0", "name": "A100", "total": 40000.0, "free": 20000.0}]},
            "room": {"gpus": {"GPU-0": 20000.0}, "ram": 64.0, "cpu": 8.0, "cpu_cap": 16.0},
            "running": [
                {"project": "p1", "name": "my_a", "gpus": ["GPU-0"], "acct": {"ram": 4.0, "cpu": 2.0}},
                {"project": "p2", "name": "my_b", "gpus": ["GPU-0"], "acct": {"ram": 4.0, "cpu": 2.0}},
                {"project": "p_other", "name": "secret_run", "gpus": ["GPU-0"], "acct": {"ram": 4.0, "cpu": 2.0}},
            ],
            "waiting": [
                {"project": "p1", "name": "my_w"},
                {"project": "p_other", "name": "secret_wait"},
            ],
            "todo": [
                {"project": "p1", "root": "/r1", "queue": "q1", "jobs": ["my_a", "my_w"]},
                {"project": "p_other", "root": "/r2", "queue": "q2", "jobs": ["secret_run", "secret_wait"]},
            ],
            "plan": {"lanes": [{"project": "p_other", "jobs": [{"name": "secret_wait", "run": False, "t1": now + 600}]}]},
        }
        ld = P.other_load(st, {"p1", "p2"})
        self.assertEqual((ld["running"], ld["queued"]), (1, 1))
        self.assertEqual(ld["until"], now + 600)

        with tempfile.TemporaryDirectory() as d, mock.patch.object(WCM, "HOME", d):
            p = WCM.Paths("h1")
            Path(p.dir).mkdir(parents=True, exist_ok=True)
            Path(p.status).write_text(json.dumps(st), encoding="utf-8")
            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = WFT(p, ["new_job"], project="p1")
            self.assertEqual(rc, 0)
            out_proj = buf.getvalue()
            self.assertIn("my_a", out_proj)
            self.assertIn("他项 2 跑", out_proj)
            self.assertNotIn("secret_run", out_proj)

            # worker override：带 --expect-by 仅回显目标项目，不打印他人项目指令
            Path(p.overrides).write_text(json.dumps([
                {"kind": "pause", "target": "p_other", "until": None, "by": "bob"},
            ]), encoding="utf-8")
            buf_u = io.StringIO()
            with redirect_stdout(buf_u):
                rc_u = WC.main(["override", "add", "pause", "p1", "--host", "h1", "--by", "amy", "--expect-by", "amy"])
            self.assertEqual(rc_u, 0)
            self.assertIn("暂停 p1", buf_u.getvalue())
            self.assertNotIn("p_other", buf_u.getvalue())

            buf_a = io.StringIO()
            with redirect_stdout(buf_a):
                rc_a = WC.main(["override", "add", "pause", "p1", "--host", "h1", "--by", "boss"])
            self.assertEqual(rc_a, 0)
            self.assertIn("p_other", buf_a.getvalue())

            # 共用 format_status：全量与按 projects 集合脱敏同一份实现
            st_full = dict(st, running=[
                {"project": "p1", "name": "my_a", "queue": "q1", "pid": 11, "t0": now - 10, "gpus": ["GPU-0"], "vrel": now - 5},
                {"project": "p_other", "name": "secret_run", "queue": "q2", "pid": 22, "t0": now - 20, "gpus": ["GPU-0"]},
            ])
            full_txt = WC.format_status(st_full, up=True, pid=999, now=now)
            scoped_txt = WC.format_status(st_full, up=True, pid=999, projects={"p1"}, now=now)
            self.assertIn("PID 999", full_txt)
            self.assertIn("secret_run", full_txt)
            self.assertNotIn("PID 999", scoped_txt)
            self.assertNotIn("secret_run", scoped_txt)
            self.assertIn("my_a", scoped_txt)
            self.assertIn("GPU GPU-0，显存已让出（GPU 段 %s 结束））" % WCM.now_str(now - 5)[11:16], scoped_txt)   # #582
            self.assertIn("其他项目负载：", scoped_txt)
            st_w = dict(st, running=[], waiting=[{"project": "p1", "name": "big", "queue": "q1", "why": "没有可用显存", "since": now - 5 * 3600,   # #586
                                      "pos": {"n": 1, "starve": 240, "barrier": True}, "start": None}])
            self.assertIn("（排第 1，等满 240 分钟排到最前，屏障，预计开始 —）", WC.format_status(st_w, up=True, pid=999, now=now))
            # 推演里写了依赖的行（#587）：前置都满足了（worker 不带 wait）不写“依赖 … 等 X”，只有还没满足的才写
            lane = {"project": "p1", "queue": "q1", "jobs": [
                {"name": "x_met", "t0": now + 600, "t1": now + 1200, "gpus": [], "deps": [["p1", "prep_job"]]},
                {"name": "x_left", "t0": now + 600, "t1": now + 1200, "gpus": [], "deps": [["p1", "prep_job"], ["p1", "prep2", "any"]], "wait": [["p1", "prep2", "any"]]}]}
            txt = WC.format_status(dict(st, running=[], waiting=[], plan={"t": now, "lanes": [lane]}), up=True, pid=999, now=now)
            self.assertNotIn("x_met", txt)
            self.assertNotIn("prep_job 跑成功", txt)
            self.assertIn("依赖 q1 的 x_left：等 prep2 跑完，预计", txt)

    def test_standalone_worker_import_has_no_labmon_dependency(self):
        """模拟服务器上脱离 labmon 包直接导入 labmon_worker 与 worker.pure，不导入 labmon 其余模块。"""
        pkg_dir = Path(__file__).resolve().parent.parent / "labmon"
        code = (
            "import sys; "
            f"sys.path.insert(0, {str(pkg_dir)!r}); "
            "import labmon_worker, worker, worker.pure as p; "
            "assert 'labmon' not in sys.modules; "
            "assert labmon_worker.overrun_left is p.overrun_left; "
            "assert worker.person_use is p.person_use; "
            "assert worker.parse_jobs is p.parse_jobs; "
            "assert worker.body is p.job_body; "
            "assert worker.hints is p.job_hints; "
            "assert worker.PAR_RE is p.PAR_RE"
        )
        r = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_pure_list_parsing_matches_worker_and_ephemeral(self):
        """#706：清单解析唯一实现收口到 worker.pure，worker.queue 与 labmon_ephemeral 共用。"""
        from labmon import labmon_ephemeral as LE
        from labmon.worker import pure as P
        from labmon.worker import queue as WQ
        self.assertIs(WQ.parse_jobs, P.parse_jobs)
        self.assertIs(WQ.body, P.job_body)
        self.assertIs(WQ.hints, P.job_hints)
        text = "# labmon: par=4\n\n# 注释\nj1 | python3 train.py --gpus=0  # est_min=30 vram=8 after=p0\n"
        self.assertEqual(P.list_par(text), 4)
        self.assertEqual(P.list_par(text, max_par=2), 2)
        rows = P.parse_jobs(text)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][0], "j1")
        self.assertEqual(P.job_body(rows[0][1]).strip(), "python3 train.py --gpus=0")
        h = P.job_hints(rows[0][1])
        self.assertEqual((h["ngpu"], h["est_min"], h["vram"], h["deps"]), (1, 30.0, 8.0, ["p0"]))
        self.assertIs(LE._load_worker_pure(), P)


if __name__ == "__main__":
    unittest.main()

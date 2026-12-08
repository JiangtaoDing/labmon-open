"""受控队列 API 与 labmon queue CLI 单元测试（Issue #304）。"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixtures  # noqa: E402, F401
from fixtures import NO_HOSTS, bearer_opener, make_token, post_req  # noqa: E402

os.environ["LABMON_LAN"] = "on"
os.environ["LABMON_HOSTS"] = NO_HOSTS

from labmon import __main__ as CLI  # noqa: E402
from labmon import api as A  # noqa: E402
from labmon import config as CF  # noqa: E402
from labmon import lease as LS  # noqa: E402
from labmon import store as DB  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon import queuectl as QCTL  # noqa: E402
from labmon import records as RC  # noqa: E402
from labmon import serve as SV  # noqa: E402
from labmon import state as ST  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon import workerctl as WCTL  # noqa: E402
from labmon.worker import cli as WCLI  # noqa: E402
from labmon.worker import common as WC  # noqa: E402
from labmon.worker import pure as WP  # noqa: E402



def _events() -> list[dict]:
    """看板记录（SQLite events 表），按写入先后。"""
    return [ev for _, _, ev in reversed(list(DB.iter_records_merged(include_hostlog=False)))]

class QueueValidationTest(unittest.TestCase):
    """写前强校验、路径围栏与跨项目互斥单元测试。"""

    def test_validate_line_syntax_and_injection(self):
        # 合法行
        ok = QCTL.validate_line("exp1 | python train.py --lr 1e-3  # gpus=1 vram=12 est_min=30 after=prep")
        self.assertEqual(ok["name"], "exp1")
        self.assertEqual(ok["job"]["ngpu"], 1)
        self.assertEqual(ok["job"]["vram"], 12.0)
        self.assertEqual(ok["job"]["deps"], ["prep"])

        # 非法行：空行、纯注释、缺分隔符、空命令、多行注入、空字节、非法名
        bad_cases = [
            "",
            "   ",
            "# pure comment",
            "  # indented comment",
            "no_pipe_here python run.py",
            "empty_cmd |   ",
            "bad name | python a.py",
            "bad/name | python a.py",
            ".. | python a.py",
            ". | python a.py",
            "a | echo 1\nb | echo 2",
            "a | echo 1\rb | echo 2",
            "a | echo \x00",
            "x" * 129 + " | python a.py",
        ]
        for line in bad_cases:
            with self.subTest(line=line):
                with self.assertRaises(QCTL.QueueError) as cm:
                    QCTL.validate_line(line)
                self.assertEqual(cm.exception.code, 400)

        # 共有池禁止 gang=
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.validate_line("rank0 | python ddp.py  # gang=g1:2", is_pool=True)
        self.assertEqual(cm.exception.code, 400)
        # 非共有池允许 gang=
        g_ok = QCTL.validate_line("rank0 | python ddp.py  # gang=g1:2", is_pool=False)
        self.assertEqual(g_ok["job"]["gang"], "g1")

    def test_check_local_cycle(self):
        # 自环
        self.assertIsNotNone(QCTL.check_local_cycle("a | echo 1 # after=a\n", "p1"))
        # 显式互环
        self.assertIsNotNone(QCTL.check_local_cycle("a | echo 1 # after=b\nb | echo 2 # after=a\n", "p1"))
        # 串行清单逆序依赖（a 排在 b 前却等 b）成环
        self.assertIsNotNone(QCTL.check_local_cycle("a | echo 1 # after=b\nb | echo 2\n", "p1"))
        # 串行清单正序依赖无环
        self.assertIsNone(QCTL.check_local_cycle("a | echo 1\nb | echo 2 # after=a\n", "p1"))
        # 并行清单窗口未被占满时：a 等 b 且 b 无依赖不构成环；显式互环仍成环
        self.assertIsNone(QCTL.check_local_cycle("# labmon: par=2\na | echo 1 # after=b\nb | echo 2\n", "p1"))
        self.assertIsNotNone(QCTL.check_local_cycle("# labmon: par=2\na | echo 1 # after=b\nb | echo 2 # afterany=a\n", "p1"))
        # b 已 done 时 a 等 b 不成环
        self.assertIsNone(QCTL.check_local_cycle("a | echo 1 # after=b\nb | echo 2\n", "p1", done={"b"}))
        # #334：par=3 窗口内前 3 行均等窗口外上游 -> 拦截并提示挪到前面
        cyc_p3 = QCTL.check_local_cycle(
            "# labmon: par=3\n"
            "j1 | echo 1 # after=u1\n"
            "j2 | echo 2 # after=u1\n"
            "j3 | echo 3 # afterany=u2\n"
            "u1 | echo u1\n"
            "u2 | echo u2\n",
            "p1",
        )
        self.assertIsNotNone(cyc_p3)
        self.assertIn("并行窗口 par=3 被占满", cyc_p3)
        self.assertIn("请将上游行挪到前面", cyc_p3)
        # #334：par=2 间接依赖窗口外（a -> b -> c）-> 拦截；a 无依赖但后续窗口 [b, c] 等窗口外 d -> 拦截
        self.assertIsNotNone(QCTL.check_local_cycle(
            "# labmon: par=2\na | echo 1 # after=b\nb | echo 2 # after=c\nc | echo 3\n", "p1"
        ))
        self.assertIsNotNone(QCTL.check_local_cycle(
            "# labmon: par=2\na | echo 1\nb | echo 2 # after=d\nc | echo 3 # after=d\nd | echo 4\n", "p1"
        ))
        # #334：par=2 窗口内至少 1 行可放行（或已在 running 中）-> 不误报
        self.assertIsNone(QCTL.check_local_cycle(
            "# labmon: par=2\na | echo 1 # after=c\nb | echo 2\nc | echo 3\n", "p1"
        ))
        self.assertIsNone(QCTL.check_local_cycle(
            "# labmon: par=2\na | echo 1 # after=c\nb | echo 2 # after=c\nc | echo 3\n", "p1", running={"a"}
        ))

    def test_check_queue_path_and_cross_project(self):
        nr, nj = QCTL.check_queue_path("/data/alice/proj/", "queues/a.txt")
        self.assertEqual((nr, nj), ("/data/alice/proj", "queues/a.txt"))
        for bad_r, bad_j in [
            ("relative/root", "jobs.txt"),
            ("/data/../etc", "jobs.txt"),
            ("/data/proj", "/etc/passwd"),
            ("/data/proj", "../other/jobs.txt"),
            ("/data/proj", "sub/../../jobs.txt"),
            ("/data/proj\x00", "jobs.txt"),
            ("/data/proj", "jobs.txt\n"),
        ]:
            with self.subTest(r=bad_r, j=bad_j):
                with self.assertRaises(QCTL.QueueError) as cm:
                    QCTL.check_queue_path(bad_r, bad_j)
                self.assertEqual(cm.exception.code, 400)

        snap = {"regs": [
            {"host": "h1", "home": "/data1/labmon", "queues": [
                {"root": "/workspace", "jobs": "jobs.txt", "project": "p1"},
            ]},
            {"host": "ext1", "home": "/ext1/labmon", "standalone": True, "queues": [
                {"root": "/workspace", "jobs": "jobs.txt", "project": "p3"},
            ]},
        ]}
        # 同共享盘同项目允许
        QCTL.check_cross_project("/workspace", "jobs.txt", "p1", snap, home="/data1/labmon", host="h2")
        # 同共享盘不同项目拦 409
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.check_cross_project("/workspace", "./jobs.txt", "p2", snap, home="/data1/labmon", host="h2")
        self.assertEqual(cm.exception.code, 409)
        # 不同共享盘（不同 worker_home）同名路径允许不同项目登记
        QCTL.check_cross_project("/workspace", "jobs.txt", "p2", snap, home="/data2/labmon", host="h3")
        # 不同独立主机同名路径允许不同项目登记
        QCTL.check_cross_project("/workspace", "jobs.txt", "p2", snap, home="/ext2/labmon", host="ext2", standalone=True)
        # 同一独立主机不同项目拦 409
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.check_cross_project("/workspace", "jobs.txt", "p2", snap, home="/ext1/labmon", host="ext1", standalone=True)
        self.assertEqual(cm.exception.code, 409)

    def test_worker_cli_add_blocks_cross_project(self):
        """worker/cli.py add 锁内禁止跨项目登记同一清单文件。"""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            proj_dir = Path(td) / "proj"
            proj_dir.mkdir(parents=True)
            (proj_dir / "q.txt").write_text("j1 | echo 1\n")
            old_home = WC.HOME
            WC.HOME = str(home)
            try:
                rc1 = WCLI.main(["add", str(proj_dir), "q.txt", "--host", "h1", "--project", "p1"])
                self.assertEqual(rc1, 0)
                buf = io.StringIO()
                with mock.patch("sys.stderr", buf):
                    rc2 = WCLI.main(["add", str(proj_dir), "q.txt", "--host", "h2", "--project", "p2"])
                self.assertEqual(rc2, 2)
                self.assertIn("禁止跨项目登记同一清单", buf.getvalue())
            finally:
                WC.HOME = old_home

    def test_validate_par_new_name_and_env_builder(self):
        """#336：par 范围校验、头部重写、新清单名校验与 .env 隔离生成。"""
        self.assertEqual(QCTL.validate_par(1), 1)
        self.assertEqual(QCTL.validate_par("4"), 4)
        self.assertEqual(QCTL.validate_par(WC.PAR_MAX), WC.PAR_MAX)
        for bad in (0, -1, WC.PAR_MAX + 1, True, False, 1.5, "abc", None):
            with self.subTest(bad=bad):
                with self.assertRaises(QCTL.QueueError) as cm:
                    QCTL.validate_par(bad)
                self.assertEqual(cm.exception.code, 400)

        # 无头部插入首行；已有头部就地替换并保留同行的其他注释
        self.assertEqual(QCTL.rewrite_par_header("j1 | echo 1\n", 3), "# labmon: par=3\nj1 | echo 1\n")
        self.assertEqual(
            QCTL.rewrite_par_header("# header\n# labmon: par=2  # note\nj1 | echo 1\n", 5),
            "# header\n# labmon: par=5  # note\nj1 | echo 1\n",
        )

        # 新清单名：必须相对路径、安全字符且以 .txt 结尾
        self.assertEqual(QCTL.validate_new_queue_name("queues/gpu_29.txt"), "queues/gpu_29.txt")
        for bad_q in ("", "   ", "/abs/q.txt", "../q.txt", "a/../b.txt", "q.env", "q", ".txt", "sub/.txt", "bad name.txt", "a;b.txt", "q.txt\n"):
            with self.subTest(bad_q=bad_q):
                with self.assertRaises(QCTL.QueueError) as cm:
                    QCTL.validate_new_queue_name(bad_q)
                self.assertEqual(cm.exception.code, 400)

        # .env 最小生成与 --env-from 复用（保证独立 QUEUE_STATE / QUEUE_LOGS）
        min_env, st_rel, lg_rel = QCTL.build_env_text("queues/gpu_2.txt")
        self.assertEqual(st_rel, "results/_queue_queues_gpu_2")
        self.assertEqual(lg_rel, "results/_logs_queues_gpu_2")
        self.assertIn(f"QUEUE_STATE={st_rel}\n", min_env)
        self.assertIn(f"QUEUE_LOGS={lg_rel}\n", min_env)

        base = "PY=/opt/conda/bin/python\nQUEUE_STATE=results/_q1\nQUEUE_LOGS=results/_l1\nHF_HOME=/data/hf\n"
        cloned, cst, clg = QCTL.build_env_text("q3.txt", base)
        self.assertIn("PY=/opt/conda/bin/python\n", cloned)
        self.assertIn("HF_HOME=/data/hf\n", cloned)
        self.assertIn(f"QUEUE_STATE={cst}\n", cloned)
        self.assertIn(f"QUEUE_LOGS={clg}\n", cloned)
        self.assertNotIn("results/_q1", cloned)
        self.assertNotIn("results/_l1", cloned)

        # 若原 .env 恰好与默认派生目录同名，自动加 _new 避免冲突
        clash_base = "QUEUE_STATE=results/_queue_q3\nQUEUE_LOGS=results/_logs_q3\n"
        _, cst2, clg2 = QCTL.build_env_text("q3.txt", clash_base)
        self.assertEqual(cst2, "results/_queue_q3_new")
        self.assertEqual(clg2, "results/_logs_q3_new")


class QueueOpsAndServerTest(unittest.TestCase):
    """远端 flock 原子读写、move 安全语义、共有池目录围栏、HTTP 鉴权与审计日志端到端测试。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        os.environ["LABMON_STATE"] = str(self.base / "state")
        self.hosts_path = self.base / "hosts.toml"
        os.environ["LABMON_HOSTS"] = str(self.hosts_path)

        self.work_home = self.base / "shared" / "labmon"
        self.work_home.mkdir(parents=True)

        # 两个项目目录：amy 的 pa（在用户前缀下），bob 的 pb
        self.pa_root = self.base / "shared" / "users" / "amy" / "pa"
        self.pa_root.mkdir(parents=True)
        (self.pa_root / "q1.txt").write_text("# header\nj1 | echo 1\nj2 | echo 2\nj3 | echo 3\n")
        (self.pa_root / "q1.env").write_text("QUEUE_STATE=results/_q1\nQUEUE_LOGS=results/_l1\n")
        (self.pa_root / "results" / "_q1").mkdir(parents=True)
        (self.pa_root / "results" / "_q1" / "j1.done").write_text("")

        self.pa_q2_state = self.pa_root / "results" / "_q2"
        self.pa_q2_state.mkdir(parents=True)
        (self.pa_root / "q2.txt").write_text("t1 | echo t1\nt2 | echo t2  # after=t1\n")
        (self.pa_root / "q2.env").write_text("QUEUE_STATE=results/_q2\nQUEUE_LOGS=results/_l2\n")

        # amy 的越界目录（不在 user_root_prefix 下）
        self.pa_out = self.base / "shared" / "other" / "pa_out"
        self.pa_out.mkdir(parents=True)
        (self.pa_out / "bad.txt").write_text("o1 | echo o1\n")

        self.pb_root = self.base / "shared" / "users" / "bob" / "pb"
        self.pb_root.mkdir(parents=True)
        (self.pb_root / "qb.txt").write_text("b1 | echo b1\n")

        # 写 hosts.toml（模拟三台集群主机，经 patch workerctl.ssh 在本机执行 Python 脚本）
        self.hosts_path.write_text(
            f'[[hosts]]\nid = "h1"\nssh = "u@10.0.0.1"\npython = "{sys.executable}"\n'
            f'worker_home = "{self.work_home}"\ndata_root = "{self.base / "shared"}"\n'
            f'users = ["amy"]\n\n'
            f'[[hosts]]\nid = "h2"\nssh = "u@10.0.0.2"\npython = "{sys.executable}"\n'
            f'worker_home = "{self.work_home}"\ndata_root = "{self.base / "shared"}"\n'
            f'users = ["amy", "bob"]\n\n'
            f'[[hosts]]\nid = "h3"\nssh = "u@10.0.0.3"\npython = "{sys.executable}"\n'
            f'worker_home = "{self.work_home}"\ndata_root = "{self.base / "shared"}"\n'
            f'users = ["bob"]\n'
        )
        def _local_ssh(_h, remote, stdin="", timeout=None):
            r = subprocess.run(["bash", "-c", remote], input=stdin, capture_output=True, text=True, timeout=timeout)
            return r.returncode, r.stdout + r.stderr
        self._ssh_patch = mock.patch.object(WCTL, "ssh", side_effect=_local_ssh)
        self._ssh_patch.start()

        # 账号与项目登记
        self.admin_tok = make_token("boss", role="admin", scopes=("admin",))
        self.amy_tok = make_token("amy", role="user", scopes=("project",))
        self.bob_tok = make_token("bob", role="user", scopes=("project",))
        PJ.put_config("pa", 'id = "pa"\n', owner="amy")
        PJ.put_config("pb", 'id = "pb"\n', owner="bob")

        self.snap = {
            "generated": 1_700_000_000,
            "hosts": [
                {"id": "h1", "worker_up": True, "status": {"running": []}},
                {"id": "h2", "worker_up": True, "status": {"running": []}},
                {"id": "h3", "worker_up": True, "status": {"running": []}},
            ],
            "regs": [
                {"host": "h1", "home": str(self.work_home), "queues": [
                    {"root": str(self.pa_root), "jobs": "q1.txt", "project": "pa"},
                ]},
                {"host": "h2", "home": str(self.work_home), "queues": [
                    {"root": str(self.pa_root), "jobs": "q2.txt", "project": "pa"},
                    {"root": str(self.pb_root), "jobs": "qb.txt", "project": "pb"},
                ]},
                {"host": "h3", "home": str(self.work_home), "queues": [
                    {"root": str(self.pb_root), "jobs": "qb.txt", "project": "pb"},
                ]},
            ],
        }
        ST.save_json(ST.state_dir() / "snapshot.json", self.snap)

    def tearDown(self):
        self._ssh_patch.stop()
        self.tmp.cleanup()

    def _ident(self, name: str, role: str = "user") -> U.Ident:
        return U.Ident(name, role, frozenset({"read", "project"} | ({"admin"} if role == "admin" else set())), "token", "k")

    def test_ls_add_rm_and_running_guard(self):
        amy = self._ident("amy", "user")
        # 标记 j2 为运行中
        (self.pa_root / "results" / "_q1" / "current").write_text("j2 99999 2026-11-29 07:00:00 h1\n")

        ls_res = QCTL.ls_queues(amy, "pa", host="h1", snap=self.snap)
        self.assertEqual(len(ls_res["queues"]), 1)
        rows = {r["name"]: r["status"] for r in ls_res["queues"][0]["rows"]}
        self.assertEqual(rows, {"j1": "done", "j2": "running", "j3": "pending"})

        # 追加与 --before 插入在 j3 之前
        add_res = QCTL.add_jobs(amy, "pa", "h1", "q1.txt", ["j2b | echo 2b"], before="j3", snap=self.snap)
        self.assertEqual(add_res["added"], ["j2b"])
        txt = (self.pa_root / "q1.txt").read_text()
        self.assertLess(txt.index("j2b | echo 2b"), txt.index("j3 | echo 3"))

        # 重名拦截 409
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.add_jobs(amy, "pa", "h1", "q1.txt", ["j3 | echo dup"], snap=self.snap)
        self.assertEqual(cm.exception.code, 409)

        # 成环拦截 400（插入在 j3 前的新行 jx 等 j3，串行清单成环，拒绝落盘）
        before_txt = (self.pa_root / "q1.txt").read_text()
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.add_jobs(amy, "pa", "h1", "q1.txt", ["jx | echo x  # after=j3"], before="j3", snap=self.snap)
        self.assertEqual(cm.exception.code, 400)
        self.assertEqual((self.pa_root / "q1.txt").read_text(), before_txt)

        # #334：远端 _REMOTE_ADD 对 par=3 并行窗口死锁写前拦截 400、不落盘
        (self.pa_root / "q2.txt").write_text("# labmon: par=3\na1 | echo 1 # after=u1\na2 | echo 2 # after=u1\na3 | echo 3 # after=u1\n")
        q2_before = (self.pa_root / "q2.txt").read_text()
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.add_jobs(amy, "pa", "h2", "q2.txt", ["u1 | echo u1"], snap=self.snap)
        self.assertEqual(cm.exception.code, 400)
        self.assertIn("并行窗口 par=3 被占满", cm.exception.msg)
        self.assertEqual((self.pa_root / "q2.txt").read_text(), q2_before)

        # 禁删运行中任务 409
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.rm_jobs(amy, "pa", "h1", "q1.txt", ["j2"], snap=self.snap)
        self.assertEqual(cm.exception.code, 409)

        # 正常删除未跑任务 j2b
        rm_res = QCTL.rm_jobs(amy, "pa", "h1", "q1.txt", ["j2b"], snap=self.snap)
        self.assertEqual(rm_res["removed"], ["j2b"])
        self.assertNotIn("j2b | echo 2b", (self.pa_root / "q1.txt").read_text())

        # 检查审计日志
        evs = [e for e in RC.records(cat="queue") if e.get("kind") == "queue_edit"]
        self.assertEqual([e.get("action") for e in evs[:2]], ["rm", "add"])
        self.assertEqual(evs[0].get("actor"), "amy")
        self.assertEqual(evs[0].get("project"), "pa")

    def test_rm_cascade_dry_run_and_http_passthrough(self):
        """回归 #871：单机清单 rm_jobs 与 HTTP POST /api/queue/rm 端到端级联移除、--dry-run、状态标记清理、漏删拦截与 CLI 透传。"""
        amy = self._ident("amy", "user")
        st_dir = self.pa_root / "results" / "_q1"
        q1 = self.pa_root / "q1.txt"
        orig = (
            "j1 | echo 1\n"
            "jf | echo fail\n"
            "jd1 | echo d1 # after=jf\n"
            "jd2 | echo d2 # after=jd1\n"
            "ja | echo any # afterany=jf\n"
            "jkeep | echo keep\n"
        )
        q1.write_text(orig, encoding="utf-8")
        (st_dir / "j1.done").write_text("0\n", encoding="utf-8")
        (st_dir / "jf.failed").write_text("1\n", encoding="utf-8")
        (st_dir / "jf.rc").write_text("1\n", encoding="utf-8")
        (st_dir / "jd1.verify").write_text("1\n", encoding="utf-8")

        # 未传 cascade_after 时拦截漏删下游
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.rm_jobs(amy, "pa", "h1", "q1.txt", ["jf"], snap=self.snap)
        self.assertEqual(cm.exception.code, 409)
        self.assertIn("jd1", cm.exception.msg)
        self.assertIn("jd2", cm.exception.msg)
        self.assertNotIn("ja", cm.exception.msg)
        self.assertEqual(q1.read_text(encoding="utf-8"), orig)

        # HTTP POST /api/queue/rm --dry-run 与真实级联移除
        srv = SV.Server(("127.0.0.1", 0), [])
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        amy_op = bearer_opener(self.amy_tok)
        try:
            # --dry-run：预览但不写盘、不写审计
            evs_before = len([e for e in RC.records(cat="queue") if e.get("kind") == "queue_edit"])
            with amy_op.open(post_req(f"{base}/api/queue/rm", json.dumps({
                "project": "pa", "host": "h1", "jobs": "q1.txt",
                "names": ["jf"], "cascade_after": True, "dry_run": True,
            }).encode())) as r:
                self.assertEqual(r.status, 200)
                dry_r = json.loads(r.read())
            self.assertTrue(dry_r["dry_run"])
            self.assertEqual(dry_r["removed"], ["jf", "jd1", "jd2"])
            self.assertEqual(dry_r["cascaded"], ["jd1", "jd2"])
            self.assertEqual(sorted(dry_r["cleaned_marks"]), ["jd1.verify", "jf.failed", "jf.rc"])
            self.assertIn("[dry-run]", dry_r["out"])
            self.assertEqual(q1.read_text(encoding="utf-8"), orig)
            self.assertTrue((st_dir / "jf.failed").exists())
            self.assertEqual(len([e for e in RC.records(cat="queue") if e.get("kind") == "queue_edit"]), evs_before)

            # 真实级联移除：清标记、保留 .done 与 afterany=、写审计
            with amy_op.open(post_req(f"{base}/api/queue/rm", json.dumps({
                "project": "pa", "host": "h1", "jobs": "q1.txt",
                "names": ["jf"], "cascade_after": True,
            }).encode())) as r:
                self.assertEqual(r.status, 200)
                go_r = json.loads(r.read())
            self.assertFalse(go_r["dry_run"])
            self.assertEqual(go_r["removed"], ["jf", "jd1", "jd2"])
            self.assertEqual(go_r["cascaded"], ["jd1", "jd2"])
            self.assertEqual(sorted(go_r["cleaned_marks"]), ["jd1.verify", "jf.failed", "jf.rc"])
        finally:
            srv.shutdown()
            srv.server_close()
        after = q1.read_text(encoding="utf-8")
        self.assertNotIn("jf |", after)
        self.assertNotIn("jd1 |", after)
        self.assertNotIn("jd2 |", after)
        self.assertIn("ja |", after)
        self.assertIn("j1 |", after)
        self.assertIn("jkeep |", after)
        self.assertFalse((st_dir / "jf.failed").exists())
        self.assertFalse((st_dir / "jf.rc").exists())
        self.assertFalse((st_dir / "jd1.verify").exists())
        self.assertTrue((st_dir / "j1.done").exists())
        evs = [e for e in RC.records(cat="queue") if e.get("kind") == "queue_edit"]
        self.assertEqual(len(evs), evs_before + 1)
        self.assertEqual(evs[0].get("action"), "rm")
        self.assertEqual(evs[0].get("cascaded"), ["jd1", "jd2"])

        # CLI 参数解析与请求载荷透传
        calls = []
        with mock.patch.object(CLI, "_call", side_effect=lambda m, p, b=None: (calls.append((m, p, b)), {"ok": True, "out": ""})[1]):
            self.assertEqual(CLI.cmd_queue([
                "rm", "h1", "q1.txt", "--project", "pa", "--job", "jf", "--cascade-after", "--dry-run",
            ]), 0)
        self.assertEqual(calls, [("POST", "/api/queue/rm", {
            "project": "pa", "host": "h1", "jobs": "q1.txt", "names": ["jf"],
            "cascade_after": True, "dry_run": True,
        })])

    def test_move_success_target_fail_and_dep_before_guard(self):
        amy = self._ident("amy", "user")

        # 1. 目标失败（重名 409）不损源端
        (self.pa_root / "q1.txt").write_text("j1 | echo 1\nt1 | echo clash\nj3 | echo 3\n")
        src_before = (self.pa_root / "q1.txt").read_text()
        dst_before = (self.pa_root / "q2.txt").read_text()
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h2", "q2.txt", ["t1"], snap=self.snap)
        self.assertEqual(cm.exception.code, 409)
        self.assertEqual((self.pa_root / "q1.txt").read_text(), src_before)
        self.assertEqual((self.pa_root / "q2.txt").read_text(), dst_before)

        # 2. 被迁行带未完 after= 时禁止 --before 插前（复用 #291 口径，返 400）
        (self.pa_root / "q1.txt").write_text("j1 | echo 1\nj3 | echo 3\nj4 | echo 4  # after=j3\n")
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h2", "q2.txt", ["j4"], before="t2", snap=self.snap)
        self.assertEqual(cm.exception.code, 400)
        self.assertIn("after=/afterany=", cm.exception.msg)
        self.assertIn("j4 | echo 4", (self.pa_root / "q1.txt").read_text())

        # 3. 正常挪行（不带未完依赖，支持 --before 插在 t2 前）
        mv_res = QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h2", "q2.txt", ["j3"], before="t2", snap=self.snap)
        self.assertEqual(mv_res["moved"], ["j3"])
        self.assertNotIn("j3 | echo 3", (self.pa_root / "q1.txt").read_text())
        q2_txt = (self.pa_root / "q2.txt").read_text()
        self.assertIn("j3 | echo 3", q2_txt)
        self.assertLess(q2_txt.index("j3 | echo 3"), q2_txt.index("t2 | echo t2"))

        evs = [e for e in RC.records(cat="queue") if e.get("kind") == "queue_edit" and e.get("action") == "move"]
        self.assertEqual(len(evs), 1)
        self.assertEqual(evs[0]["jobs"], ["j3"])

    def test_move_same_list_reorder(self):
        """#400：同清单（含同共享盘不同入口）单锁原子重排（插前/置尾/幂等/运行中与已完成 409/锚点冲突/依赖护栏/死锁拒绝/审计）。"""
        amy = self._ident("amy", "user")

        # 准备并行清单：j1 已 done，j2 运行中，其余未跑；t_wait 等外部未完成任务 ext_u
        (self.pa_root / "q1.txt").write_text(
            "# labmon: par=2\n"
            "j1 | echo 1\n"
            "j2 | echo 2\n"
            "t_wait | echo wait  # after=ext_u\n"
            "t1 | echo t1\n"
            "t2 | echo t2\n"
            "t3 | echo t3\n"
        )
        (self.pa_root / "results" / "_q1" / "j1.done").write_text("")
        (self.pa_root / "results" / "_q1" / "j_fail.failed").write_text("")
        (self.pa_root / "results" / "_q1" / "current").write_text("j2 99999 2026-11-29 07:00:00 h1\n")

        # 1. 同清单 --before 插前（按传入顺序 [t3, t2] 插到 t_wait 前）
        r1 = QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t3", "t2"], before="t_wait", snap=self.snap)
        self.assertTrue(r1["ok"])
        self.assertTrue(r1["reordered"])
        self.assertTrue(r1["changed"])
        self.assertEqual(r1["moved"], ["t3", "t2"])
        self.assertEqual(r1["before"], "t_wait")
        lines1 = [ln for ln in (self.pa_root / "q1.txt").read_text().splitlines() if "|" in ln]
        self.assertEqual(
            [ln.split("|", 1)[0].strip() for ln in lines1],
            ["j1", "j2", "t3", "t2", "t_wait", "t1"],
        )

        # 2. 同清单省 --before 置尾（带未完成 after= 依赖允许置尾）
        r2 = QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t_wait"], snap=self.snap)
        self.assertTrue(r2["ok"])
        self.assertTrue(r2["reordered"])
        self.assertTrue(r2["changed"])
        lines2 = [ln for ln in (self.pa_root / "q1.txt").read_text().splitlines() if "|" in ln]
        self.assertEqual(
            [ln.split("|", 1)[0].strip() for ln in lines2],
            ["j1", "j2", "t3", "t2", "t1", "t_wait"],
        )

        # 3. 幂等：顺序未变化时不改盘、返回 changed=False
        before_txt = (self.pa_root / "q1.txt").read_text()
        r3 = QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t_wait"], snap=self.snap)
        self.assertTrue(r3["ok"])
        self.assertTrue(r3["reordered"])
        self.assertFalse(r3["changed"])
        self.assertEqual((self.pa_root / "q1.txt").read_text(), before_txt)

        # 4. 运行中、已完成(.done) 或已失败(.failed) 任务重排拒绝 409
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["j2"], snap=self.snap)
        self.assertEqual(cm.exception.code, 409)
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["j1"], snap=self.snap)
        self.assertEqual(cm.exception.code, 409)
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["j_fail"], snap=self.snap)
        self.assertEqual(cm.exception.code, 409)

        # 5. --before 锚点同名 400、缺失 404、已运行/已完成 409
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t1"], before="t1", snap=self.snap)
        self.assertEqual(cm.exception.code, 400)
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t1"], before="no_such", snap=self.snap)
        self.assertEqual(cm.exception.code, 404)
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t1"], before="j2", snap=self.snap)
        self.assertEqual(cm.exception.code, 409)
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t1"], before="j1", snap=self.snap)
        self.assertEqual(cm.exception.code, 409)

        # 6. 带未完成 after= 依赖的任务禁止 --before 插前（返 400），原文件不变
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t_wait"], before="t3", snap=self.snap)
        self.assertEqual(cm.exception.code, 400)
        self.assertIn("after=/afterany=", cm.exception.msg)
        self.assertEqual((self.pa_root / "q1.txt").read_text(), before_txt)

        # 7. 带已满足依赖（after=j1 且 j1 已 done，afterany=j_fail 且 j_fail 已 failed）允许 --before 插前
        (self.pa_root / "q1.txt").write_text(
            "# labmon: par=2\n"
            "j1 | echo 1\n"
            "j_fail | echo fail\n"
            "t1 | echo t1\n"
            "t_ok_after | echo ok  # after=j1\n"
            "t_ok_any | echo any  # afterany=j_fail\n"
        )
        r_ok = QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t_ok_after", "t_ok_any"], before="t1", snap=self.snap)
        self.assertTrue(r_ok["changed"])
        lines_ok = [ln.split("|", 1)[0].strip() for ln in (self.pa_root / "q1.txt").read_text().splitlines() if "|" in ln]
        self.assertEqual(lines_ok, ["j1", "j_fail", "t_ok_after", "t_ok_any", "t1"])

        # 8. 重排引入串行逆序依赖（u1 被置尾排到等它的 d1 后面）-> _check_cycle 拒绝 400、不落盘
        (self.pa_root / "q2.txt").write_text("u1 | echo u1\nd1 | echo d1  # after=u1\n")
        q2_serial = (self.pa_root / "q2.txt").read_text()
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h2", "q2.txt", "h2", "q2.txt", ["u1"], snap=self.snap)
        self.assertEqual(cm.exception.code, 400)
        self.assertEqual((self.pa_root / "q2.txt").read_text(), q2_serial)

        # 9. 重排引入并行窗口死锁（par=2，把上游 u1 置尾导致前两行 a1/a2 均等窗口外 u1）-> 拒绝 400、不落盘
        (self.pa_root / "q2.txt").write_text(
            "# labmon: par=2\n"
            "u1 | echo u1\n"
            "a1 | echo a1  # after=u1\n"
            "a2 | echo a2  # after=u1\n"
        )
        q2_par = (self.pa_root / "q2.txt").read_text()
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h2", "q2.txt", "h2", "q2.txt", ["u1"], snap=self.snap)
        self.assertEqual(cm.exception.code, 400)
        self.assertIn("并行窗口 par=2 被占满", cm.exception.msg)
        self.assertEqual((self.pa_root / "q2.txt").read_text(), q2_par)

        # 10. 同共享盘域不同主机入口指向同一文件时同样走单锁原子重排
        shared_snap = json.loads(json.dumps(self.snap))
        shared_snap["regs"][1]["queues"].append({"root": str(self.pa_root), "jobs": "q1.txt", "project": "pa"})
        r_shared = QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h2", "q1.txt", ["t1"], before="t_ok_after", snap=shared_snap)
        self.assertTrue(r_shared["reordered"])
        self.assertTrue(r_shared["changed"])
        lines_sh = [ln.split("|", 1)[0].strip() for ln in (self.pa_root / "q1.txt").read_text().splitlines() if "|" in ln]
        self.assertEqual(lines_sh, ["j1", "j_fail", "t1", "t_ok_after", "t_ok_any"])

        # 11. 审计日志落盘：仅对实际变更的 4 次（r1、r2、r_ok、r_shared）写入 queue_edit(action="reorder")，幂等 r3 不写
        evs = [e for e in RC.records(cat="queue") if e.get("kind") == "queue_edit" and e.get("action") == "reorder"]
        self.assertEqual(len(evs), 4)
        self.assertEqual(evs[0]["jobs"], ["t1"])
        self.assertEqual(evs[0]["actor"], "amy")
        self.assertEqual(evs[0]["project"], "pa")

    def test_move_reorder_cross_list_deps_and_standalone_isolation(self):
        """#400 复审回归：跨清单/跨项目已完成依赖允许插前（pending 覆盖旧结果），独立主机同名路径运行快照不误拦。"""
        amy = self._ident("amy", "user")

        # 1. 跨清单依赖：q2 中 t1 已 .done，q1 中 t_ready 依赖 after=t1，允许插到 t_wait 前
        (self.pa_root / "q2.txt").write_text("t1 | echo t1\n")
        (self.pa_root / "results" / "_q2" / "t1.done").write_text("")
        (self.pa_root / "q1.txt").write_text(
            "# labmon: par=2\n"
            "t_wait | echo wait  # after=ext_missing\n"
            "t_ready | echo ready  # after=t1\n"
            "t_xproj | echo xproj  # after=pb/b_done\n"
        )
        (self.pa_root / "results" / "_q1" / "current").write_text("")
        r_peer = QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t_ready"], before="t_wait", snap=self.snap)
        self.assertTrue(r_peer["changed"])
        lines_p = [ln.split("|", 1)[0].strip() for ln in (self.pa_root / "q1.txt").read_text().splitlines() if "|" in ln]
        self.assertEqual(lines_p, ["t_ready", "t_wait", "t_xproj"])

        # 2. 跨项目依赖：pb 项目快照里 b_done 已 done，允许 t_xproj 插到 t_wait 前
        ST.save_json(PJ.out_dir("pb") / "snapshot.json", {
            "lanes": [{"id": "l1", "host": "h3", "label": "qb", "logs_dir": "logs"}],
            "hosts": [{"id": "h3", "label": "h3"}],
            "jobs": [{"id": "b_done", "lane": "l1", "status": "done", "end_ts": 1700000000}],
        })
        r_xp = QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t_xproj"], before="t_wait", snap=self.snap)
        self.assertTrue(r_xp["changed"])
        lines_xp = [ln.split("|", 1)[0].strip() for ln in (self.pa_root / "q1.txt").read_text().splitlines() if "|" in ln]
        self.assertEqual(lines_xp, ["t_ready", "t_xproj", "t_wait"])

        # 3. 跨清单 t1.done 被删（回到 pending），即使看板快照曾有旧 done 记录，也按实盘 pending 覆盖并拒绝插前 400
        (self.pa_root / "results" / "_q2" / "t1.done").unlink()
        ST.save_json(PJ.out_dir("pa") / "snapshot.json", {
            "lanes": [{"id": "l2", "host": "h2", "label": "q2", "logs_dir": "logs"}],
            "hosts": [{"id": "h2", "label": "h2"}],
            "jobs": [{"id": "t1", "lane": "l2", "status": "done", "end_ts": 1700000000}],
        })
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t_ready"], before="t_xproj", snap=self.snap)
        self.assertEqual(cm.exception.code, 400)

        # 3b. 实盘 t1.failed 覆盖旧快照 done：after=t1 拒绝插前 400（不误放行）
        (self.pa_root / "results" / "_q2" / "t1.failed").write_text("")
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t_ready"], before="t_xproj", snap=self.snap)
        self.assertEqual(cm.exception.code, 400)
        (self.pa_root / "results" / "_q2" / "t1.failed").unlink()

        # 3c. 孤立残留标记（q2 正文已移除 t1，但留着旧 t1.done；看板最新快照记 t1 为 failed）不得覆盖看板失败 -> 拒绝插前 400
        (self.pa_root / "q2.txt").write_text("other | echo other\n")
        (self.pa_root / "results" / "_q2" / "t1.done").write_text("")
        ST.save_json(PJ.out_dir("pa") / "snapshot.json", {
            "lanes": [{"id": "l2", "host": "h2", "label": "q2", "logs_dir": "logs"}],
            "hosts": [{"id": "h2", "label": "h2"}],
            "jobs": [{"id": "t1", "lane": "l2", "status": "failed", "end_ts": 1700000100}],
        })
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t_ready"], before="t_xproj", snap=self.snap)
        self.assertEqual(cm.exception.code, 400)
        (self.pa_root / "results" / "_q2" / "t1.done").unlink()

        # 4. 独立主机快照里有同路径同名的运行中任务，不得误拦本机重排
        iso_snap = json.loads(json.dumps(self.snap))
        iso_snap["hosts"].append({
            "id": "ext1", "worker_up": True, "standalone": True, "home": "/ext1/labmon",
            "status": {
                "running": [
                    {"project": "pa", "name": "t_xproj", "root": str(self.pa_root), "queue": "q1.txt"},
                    {"project": "pa", "name": "t_ready", "root": str(self.pa_root), "queue": "q1.txt"},
                ],
            },
        })
        iso_snap["regs"].append({
            "host": "ext1", "home": "/ext1/labmon", "standalone": True,
            "queues": [{"root": str(self.pa_root), "jobs": "q1.txt", "project": "pa"}],
        })
        r_iso = QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["t_xproj"], before="t_ready", snap=iso_snap)
        self.assertTrue(r_iso["changed"])
        lines_iso = [ln.split("|", 1)[0].strip() for ln in (self.pa_root / "q1.txt").read_text().splitlines() if "|" in ln]
        self.assertEqual(lines_iso, ["t_xproj", "t_ready", "t_wait"])

        # 5. 大规模无关项目快照（4000 条已完成任务，>160 KiB）经 stdin 传递，不触发 Argument list too long
        ST.save_json(PJ.out_dir("pb") / "snapshot.json", {
            "lanes": [{"id": "l1", "host": "h3", "label": "qb", "logs_dir": "logs"}],
            "hosts": [{"id": "h3", "label": "h3"}],
            "jobs": [{"id": f"bulk_done_job_{i:05d}", "lane": "l1", "status": "done", "end_ts": 1700000000} for i in range(4000)]
            + [{"id": "b_done", "lane": "l1", "status": "done", "end_ts": 1700000000}],
        })
        (self.pa_root / "q1.txt").write_text("a1 | echo 1\na2 | echo 2\na3 | echo 3\n")
        r_big = QCTL.move_jobs(amy, "pa", "h1", "q1.txt", "h1", "q1.txt", ["a3"], before="a1", snap=self.snap)
        self.assertTrue(r_big["changed"])
        lines_big = [ln.split("|", 1)[0].strip() for ln in (self.pa_root / "q1.txt").read_text().splitlines() if "|" in ln]
        self.assertEqual(lines_big, ["a3", "a1", "a2"])

    def test_set_par_update_and_window_deadlock_reject(self):
        """#336：set_par 正常插入/更新头部、缩窄触发窗口死锁 400 拒绝不落盘、写审计日志。"""
        amy = self._ident("amy", "user")

        # 1. 原清单无 # labmon: par= 头部 -> 插入首行 par=3
        res1 = QCTL.set_par(amy, "pa", "h1", "q1.txt", 3, snap=self.snap)
        self.assertEqual(res1["old_par"], 1)
        self.assertEqual(res1["par"], 3)
        self.assertTrue((self.pa_root / "q1.txt").read_text().startswith("# labmon: par=3\n"))

        # 2. 已有头部 -> 就地更新为 par=2
        res2 = QCTL.set_par(amy, "pa", "h1", "q1.txt", 2, snap=self.snap)
        self.assertEqual(res2["old_par"], 3)
        self.assertEqual(res2["par"], 2)
        self.assertTrue((self.pa_root / "q1.txt").read_text().startswith("# labmon: par=2\n"))

        # 3. 缩窄 par 触发并行窗口死锁 -> 拒绝落盘返 400 且原文件不变
        (self.pa_root / "q2.txt").write_text(
            "# labmon: par=3\n"
            "a1 | echo 1 # after=u1\n"
            "a2 | echo 2 # after=u1\n"
            "u1 | echo u1\n"
        )
        before_q2 = (self.pa_root / "q2.txt").read_text()
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.set_par(amy, "pa", "h2", "q2.txt", 2, snap=self.snap)
        self.assertEqual(cm.exception.code, 400)
        self.assertIn("并行窗口 par=2 被占满", cm.exception.msg)
        self.assertEqual((self.pa_root / "q2.txt").read_text(), before_q2)

        # 4. 缩窄为串行 par=1 同样拦截逆序依赖成环 400
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.set_par(amy, "pa", "h2", "q2.txt", 1, snap=self.snap)
        self.assertEqual(cm.exception.code, 400)
        self.assertEqual((self.pa_root / "q2.txt").read_text(), before_q2)

        evs = [e for e in RC.records(cat="queue") if e.get("kind") == "queue_edit" and e.get("action") == "par"]
        self.assertEqual(len(evs), 2)
        self.assertEqual((evs[0]["old_par"], evs[0]["par"]), (3, 2))

    def test_new_queue_and_par_on_domain(self):
        """#671 B4：queue new domain 把新清单登记到项目所在共享盘的域（worker add domain，带 --env-from 复用 .env），
        之后 queue par domain 按 (domain, 这块盘) 找到同一条登记；项目可用算力里没有共享盘主机的拒绝（409）。"""
        amy = self._ident("amy", "user")
        reg_calls = []

        def ok_worker(sub, hid, rest, **kw):
            reg_calls.append((sub, hid, rest))
            return {"rc": 0, "out": "added\n", "err": ""}
        r = QCTL.new_queue(amy, "pa", "domain", "dom.txt", env_from="q1.txt", par=2, snap=self.snap, worker_fn=ok_worker)
        self.assertEqual((r["host"], r["jobs"], r["par"]), ("domain", "dom.txt", 2))
        self.assertEqual(reg_calls, [("add", "domain", [str(self.pa_root), "dom.txt"])])
        self.assertEqual((self.pa_root / "dom.txt").read_text(), "# labmon: par=2\n")
        dom = next(x for x in self.snap["regs"] if x["host"] == "domain")
        self.assertEqual((dom["home"].rstrip("/"), dom["queues"][0]["project"], dom["queues"][0].get("shared")),
                         (str(self.work_home), "pa", "domain"))
        r2 = QCTL.set_par(amy, "pa", "domain", "dom.txt", 3, snap=self.snap)
        self.assertEqual((r2["host"], r2["par"]), ("domain", 3))
        self.assertEqual((self.pa_root / "dom.txt").read_text(), "# labmon: par=3\n")
        with mock.patch.object(PJ, "compute_scope", return_value={"static_hosts": [], "borrowed_hosts": [], "hosts": set(), "pools": [],
                                                                   "pool_host_ids": set(), "pool_hosts": [], "restricted": True}):
            with self.assertRaises(QCTL.QueueError) as cm:
                QCTL.new_queue(amy, "pa", "domain", "dom2.txt", snap=self.snap, worker_fn=ok_worker)
            # Codex 审查：可用算力变了、定不出一块盘（没有或分在几块盘上）时，已有的域清单照样能看、能调：按看板核到的那条登记所在的盘
            r3 = QCTL.set_par(amy, "pa", "domain", "dom.txt", 4, snap=self.snap)
            self.assertEqual((r3["host"], r3["par"]), ("domain", 4))
            ls = QCTL.ls_queues(amy, "pa", host="domain", jobs="dom.txt", snap=self.snap)
            self.assertEqual([(q["host"], q["jobs"]) for q in ls["queues"]], [("domain", "dom.txt")])
        self.assertEqual(cm.exception.code, 409)

    def test_domain_project_stays_on_one_disk(self):
        """#699 方向 A：一个项目的域登记只在一块盘上。已有清单只走它那块盘（可用算力换盘、跨盘都一样）；换盘后新建 409；
        可用算力跨两块盘、其中一块是登记所在的盘时新建落在那块；登记分在两块盘上、同一路径两块都有时不串、不猜（409，文件不动）。"""
        amy = self._ident("amy", "user")
        disk2 = self.base / "disk2" / "labmon"
        disk2.mkdir(parents=True)
        self.hosts_path.write_text(self.hosts_path.read_text() + (
            f'\n[[hosts]]\nid = "h4"\nssh = "u@10.0.0.4"\npython = "{sys.executable}"\n'
            f'worker_home = "{disk2}"\ndata_root = "{self.base / "shared"}"\nusers = ["amy"]\n'))

        def scope(*hs):
            return {"static_hosts": list(hs), "borrowed_hosts": [], "hosts": set(hs), "pools": [], "pool_host_ids": set(), "pool_hosts": [], "restricted": True}
        calls = []

        def ok_worker(sub, hid, rest, **kw):
            calls.append((sub, hid, rest[1]))
            return {"rc": 0, "out": "added\n", "err": ""}
        with mock.patch.object(PJ, "compute_scope", return_value=scope("h1")):
            QCTL.new_queue(amy, "pa", "domain", "dom.txt", env_from="q1.txt", snap=self.snap, worker_fn=ok_worker)
        dom_rows = lambda: [(x["home"].rstrip("/"), sorted(q["jobs"] for q in x["queues"])) for x in self.snap["regs"] if x["host"] == "domain"]  # noqa: E731
        self.assertEqual(dom_rows(), [(str(self.work_home), ["dom.txt"])])
        with mock.patch.object(PJ, "compute_scope", return_value=scope("h1", "h4")):    # 跨两块盘：新建落在登记所在的那块
            QCTL.new_queue(amy, "pa", "domain", "dom3.txt", snap=self.snap, worker_fn=ok_worker)
        self.assertEqual(dom_rows(), [(str(self.work_home), ["dom.txt", "dom3.txt"])])
        with mock.patch.object(PJ, "compute_scope", return_value=scope("h4")):          # 换到另一块盘：已有的照样调，新建被拒
            with self.assertRaises(QCTL.QueueError) as cm:
                QCTL.new_queue(amy, "pa", "domain", "dom4.txt", snap=self.snap, worker_fn=ok_worker)
            self.assertEqual(cm.exception.code, 409)
            self.assertIn("已登记在", cm.exception.msg)
            self.assertFalse((self.pa_root / "dom4.txt").exists())
            r = QCTL.set_par(amy, "pa", "domain", "dom.txt", 2, snap=self.snap)
            self.assertEqual((r["host"], r["par"]), ("domain", 2))
            ls = QCTL.ls_queues(amy, "pa", host="domain", snap=self.snap)
            self.assertEqual(sorted(q["jobs"] for q in ls["queues"]), ["dom.txt", "dom3.txt"])
            # 快照没跟上时两次新建撞在一起：同一路径在两块盘上都登记了。不按快照顺序挑一块（换个顺序就改到另一块盘上的清单），一律 409
            self.snap["regs"].insert(0, {"host": "domain", "home": str(disk2), "queues": [
                {"root": str(self.pa_root), "jobs": "dom.txt", "project": "pa", "shared": "domain"}]})
            before = (self.pa_root / "dom.txt").read_text()
            for fn in (lambda: QCTL.set_par(amy, "pa", "domain", "dom.txt", 3, snap=self.snap),
                       lambda: QCTL.set_par(amy, "pa", "domain", "dom.txt", 3, root=str(self.pa_root), snap=self.snap),
                       lambda: QCTL.ls_queues(amy, "pa", host="domain", snap=self.snap)):
                with self.assertRaises(QCTL.QueueError) as cm:
                    fn()
                self.assertEqual(cm.exception.code, 409)
                self.assertIn("分在几块共享盘上", cm.exception.msg)
            self.assertEqual((self.pa_root / "dom.txt").read_text(), before)
            r = QCTL.set_par(amy, "pa", "domain", "dom3.txt", 2, snap=self.snap)        # 只在一块盘上的那条照样能调（好把多出来的撤掉）
            self.assertEqual(r["par"], 2)

    def test_recent_domain_regs_keyed_by_disk(self):
        """#699 扫查：刚登记的短期保护（record_reg → merge_recent_regs）按 config.reg_key 认项：两块盘上同路径的域登记各是一条，
        A 盘那项已读到不会把 B 盘刚登记的那条当成“已读到”消掉。"""
        a, b, r = str(self.work_home), str(self.base / "disk2" / "labmon"), str(self.pa_root)
        for home in (a, b):
            QCTL.record_reg(None, host="domain", root=r, jobs="d.txt", project="pa", home=home, is_pool=True, pool_id="domain")
        regs = QCTL.merge_recent_regs([{"host": "domain", "home": a, "stale": False, "queues": [{"root": r, "jobs": "d.txt", "project": "pa", "shared": "domain"}]}])
        self.assertEqual([x["home"].rstrip("/") for x in regs if x["host"] == "domain"], [a, b])
        QCTL.forget_reg("domain", r, "d.txt", home=b)
        self.assertEqual([x["home"] for x in QCTL.merge_recent_regs([]) if x["host"] == "domain"], [])

    def test_kill_domain_reaches_draining_host(self):
        """#699（Codex 审查）：kill domain 不只在眼下能领新行的主机里找：已从可用算力里去掉、还在收尾的主机上的域行同样找得到（快照里在跑本项目域行的、在域盘上的主机）；
        可用算力一台都不剩也一样。只认域清单的行（shared 为 domain），同名的单机清单行不算。"""
        amy = self._ident("amy", "user")

        def scope(*hs):
            return {"static_hosts": list(hs), "borrowed_hosts": [], "hosts": set(hs), "pools": [], "pool_host_ids": set(), "pool_hosts": [], "restricted": True}

        def row(name, pid, queue, shared=None):
            return {"project": "pa", "name": name, "pid": pid, "t0": 1730000000.0, "root": str(self.pa_root), "queue": queue, **({"shared": shared} if shared else {})}
        snap = {"hosts": [{"id": "h1", "worker_up": True, "home": str(self.work_home), "status": {"running": [row("d1", 4001, "dom.txt", "domain")], "waiting": []}},
                          {"id": "h2", "worker_up": True, "home": str(self.work_home), "status": {"running": [row("d2", 4002, "q2.txt")], "waiting": []}}],
                "regs": [{"host": "domain", "home": str(self.work_home), "queues": [
                    {"root": str(self.pa_root), "jobs": "dom.txt", "project": "pa", "shared": "domain"}]}]}
        with mock.patch.object(PJ, "compute_scope", return_value=scope("h2")):          # h1 已不在可用算力里、还在收尾
            r = QCTL.kill_job(amy, "pa", "domain", "d1", snap=snap)
            self.assertEqual((r["host"], r["pid"]), ("h1", 4001))
            with self.assertRaises(QCTL.QueueError) as cm:                              # h2 上同名的是单机清单的行，不是域任务
                QCTL.kill_job(amy, "pa", "domain", "d2", snap=snap)
            self.assertEqual(cm.exception.code, 404)
        with mock.patch.object(PJ, "compute_scope", return_value=scope()):
            r = QCTL.kill_job(amy, "pa", "domain", "d1", snap=snap)
            self.assertEqual(r["host"], "h1")

    def test_new_queue_empty_env_from_no_overwrite_and_rollback(self):
        """#336：new_queue 新建空清单、--env-from 独立 QUEUE_STATE/QUEUE_LOGS、防覆盖 409 与登记失败回滚。"""
        amy = self._ident("amy", "user")
        (self.pa_root / "q1.env").write_text("PY=/opt/py/bin/python\nQUEUE_STATE=results/_q1\nQUEUE_LOGS=results/_l1\nCUSTOM=ok\n")
        reg_calls = []

        def ok_worker(sub, hid, rest, **kw):
            reg_calls.append((sub, hid, rest, kw))
            return {"rc": 0, "out": "added\n", "err": ""}

        # 1. 不带 --env-from 新建空清单（par=1，自动推导唯一 root）
        r1 = QCTL.new_queue(amy, "pa", "h1", "queues/fresh.txt", snap=self.snap, worker_fn=ok_worker)
        self.assertEqual(r1["par"], 1)
        self.assertEqual(r1["jobs"], "queues/fresh.txt")
        self.assertEqual((self.pa_root / "queues" / "fresh.txt").read_text(), "")
        fresh_env = (self.pa_root / "queues" / "fresh.env").read_text()
        self.assertIn("QUEUE_STATE=results/_queue_queues_fresh\n", fresh_env)
        self.assertIn("QUEUE_LOGS=results/_logs_queues_fresh\n", fresh_env)
        self.assertEqual(reg_calls[-1][0:3], ("add", "h1", [str(self.pa_root), "queues/fresh.txt"]))

        # 2. 带 --env-from q1.txt 与 --par 3：继承 root、复用 PY/CUSTOM 并生成独立 QUEUE_STATE/QUEUE_LOGS
        r2 = QCTL.new_queue(amy, "pa", "h2", "split_h2.txt", par=3, env_from="q1.txt", snap=self.snap, worker_fn=ok_worker)
        self.assertEqual(r2["par"], 3)
        self.assertEqual(r2["env_from"], "h1:q1.txt")
        self.assertEqual((self.pa_root / "split_h2.txt").read_text(), "# labmon: par=3\n")
        s_env = (self.pa_root / "split_h2.env").read_text()
        self.assertIn("PY=/opt/py/bin/python\n", s_env)
        self.assertIn("CUSTOM=ok\n", s_env)
        self.assertIn("QUEUE_STATE=results/_queue_split_h2\n", s_env)
        self.assertIn("QUEUE_LOGS=results/_logs_split_h2\n", s_env)
        self.assertNotIn("results/_q1", s_env)

        # 3. 防覆盖已存在清单返 409
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.new_queue(amy, "pa", "h2", "split_h2.txt", snap=self.snap, worker_fn=ok_worker)
        self.assertEqual(cm.exception.code, 409)

        # 4. 登记失败自动回滚清理新建的 .txt 与 .env
        def fail_worker(*_a, **_kw):
            return {"rc": 2, "out": "", "err": "mock add failed"}

        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.new_queue(amy, "pa", "h1", "rollback_q.txt", par=2, snap=self.snap, worker_fn=fail_worker)
        self.assertEqual(cm.exception.code, 409)
        self.assertFalse((self.pa_root / "rollback_q.txt").exists())
        self.assertFalse((self.pa_root / "rollback_q.env").exists())

        # 5. 检查审计记录
        evs = [e for e in RC.records(cat="queue") if e.get("kind") == "queue_edit" and e.get("action") == "new"]
        self.assertEqual(len(evs), 2)
        self.assertEqual(evs[0]["par"], 3)
        self.assertEqual(evs[0]["env_from"], "h1:q1.txt")

    def test_new_queue_immediate_add_par_ls_and_recent_reg_merge(self):
        """#471：queue new 登记成功后立即同步刷新快照 regs，紧接着 queue add/par/ls 零延迟命中，且不被未刷新的旧采集覆盖。"""
        amy = self._ident("amy", "user")
        bob = self._ident("bob", "user")
        ST.save_json(ST.state_dir() / "snapshot.json", self.snap)

        def ok_worker(sub, hid, rest, **kw):
            return {"rc": 0, "out": "added\n", "err": ""}

        # 1. 新建清单（走磁盘 snapshot.json，不经过 overview.collect）
        r_new = QCTL.new_queue(amy, "pa", "h1", "queues/immediate.txt", worker_fn=ok_worker)
        self.assertEqual(r_new["jobs"], "queues/immediate.txt")

        # 2. 紧接着立刻 queue add / par / ls：必须零延迟命中（修复前会 404/403）
        r_add = QCTL.add_jobs(amy, "pa", "h1", "queues/immediate.txt", ["t1 | echo ok # gpus=0"])
        self.assertEqual(r_add["added"], ["t1"])
        r_par = QCTL.set_par(amy, "pa", "h1", "queues/immediate.txt", 2)
        self.assertEqual(r_par["par"], 2)
        r_ls = QCTL.ls_queues(amy, "pa", host="h1", jobs="queues/immediate.txt")
        self.assertEqual(len(r_ls["queues"]), 1)
        self.assertEqual([r["name"] for r in r_ls["queues"][0]["rows"]], ["t1"])

        # 3. 跨项目隔离校验仍严格生效
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.add_jobs(bob, "pb", "h1", "queues/immediate.txt", ["t2 | echo x # gpus=0"])
        self.assertEqual(cm.exception.code, 403)

        # 4. 模拟连接失败沿用 stale 旧快照、落盘前 prune=False 二次合并与远端未刷新前的旧采集：保护项均不被提前消费
        h1_home = self.snap["regs"][0].get("home")
        prev_fallback = [{"host": "h1", "label": "H1", "state": "active", "home": h1_home, "standalone": False, "stale": True,
                          "queues": [{"root": str(self.pa_root), "jobs": "queues/immediate.txt", "project": "pa"}]}]
        QCTL.merge_recent_regs(prev_fallback)
        stale_regs = [{"host": "h1", "label": "H1", "state": "active", "home": h1_home, "standalone": False, "stale": False, "queues": []}]
        QCTL.merge_recent_regs(stale_regs)
        QCTL.merge_recent_regs(stale_regs, prune=False)
        self.assertTrue(any(q.get("jobs") == "queues/immediate.txt" for q in stale_regs[0]["queues"]))
        stale_regs_round2 = [{"host": "h1", "label": "H1", "state": "active", "home": h1_home, "standalone": False, "stale": False, "queues": []}]
        QCTL.merge_recent_regs(stale_regs_round2)
        self.assertTrue(any(q.get("jobs") == "queues/immediate.txt" for q in stale_regs_round2[0]["queues"]))

        # 5. 共享盘搬移（同 worker_home 另一台非独立主机已上报该清单）：原主机保护项自动失效，不影响独立主机同名路径
        QCTL.record_reg(None, host="mac1", root=str(self.pa_root), jobs="queues/immediate.txt",
                        project="pa", home="/mac/wh", standalone=True)
        moved_regs = [
            {"host": "h1", "label": "H1", "state": "active", "home": h1_home, "standalone": False, "stale": False, "queues": []},
            {"host": "h2", "label": "H2", "state": "active", "home": h1_home, "standalone": False, "stale": False,
             "queues": [{"root": str(self.pa_root), "jobs": "queues/immediate.txt", "project": "pa"}]},
            {"host": "mac1", "label": "Mac1", "state": "active", "home": "/mac/wh", "standalone": True, "stale": False, "queues": []},
        ]
        QCTL.merge_recent_regs(moved_regs)
        self.assertEqual(moved_regs[0]["queues"], [])
        self.assertTrue(any(q.get("jobs") == "queues/immediate.txt" for q in moved_regs[2]["queues"]))

        # 6. 算力池撤登记不误伤独立主机同名路径；且改写 ROOT/JOBS 分界（same_list 等价）能准确清除对应保护项
        QCTL.forget_reg("pool:lab", str(self.pa_root), "queues/immediate.txt")
        still_mac = [{"host": "mac1", "label": "Mac1", "state": "active", "home": "/mac/wh", "standalone": True, "stale": False, "queues": []}]
        QCTL.merge_recent_regs(still_mac)
        self.assertTrue(any(q.get("jobs") == "queues/immediate.txt" for q in still_mac[0]["queues"]))

        QCTL.forget_reg("mac1", str(self.pa_root / "queues"), "immediate.txt")
        stale_regs2 = [{"host": "mac1", "label": "Mac1", "state": "active", "home": "/mac/wh", "standalone": True, "stale": False, "queues": []}]
        QCTL.merge_recent_regs(stale_regs2)
        self.assertEqual(stale_regs2[0]["queues"], [])

    def test_standalone_allow_outside_root_externalizes_runs_and_reads_logs(self):
        """#422：独立主机开 allow_outside_root 时，原地目录 queue new 外置 QUEUE_STATE/QUEUE_LOGS 到 data_root/runs/，且 queue logs 放行外置目录。"""
        amy = self._ident("amy", "user")
        dr = self.base / "mac_work"
        (dr / "projects" / "pa").mkdir(parents=True)
        repo_a = self.base / "repo_a"
        repo_b = self.base / "repo_b"
        repo_a.mkdir()
        repo_b.mkdir()
        # 在 hosts.toml 中增加一台开启 allow_outside_root 的独立主机（本机直连 ssh="" 供 _run_remote 本地执行）
        with open(self.hosts_path, "a", encoding="utf-8") as fh:
            fh.write(
                f'\n[[hosts]]\nid = "mac1"\nplatform_kind = "none"\nstandalone = true\n'
                f'owner = "amy"\nusers = ["amy"]\ndata_root = "{dr}"\nallow_outside_root = true\n'
                f'python = "{sys.executable}"\n'
            )

        def ok_worker(sub, hid, rest, **kw):
            return {"rc": 0, "out": "added\n", "err": ""}

        # 1. 原地源码仓 repo_a 建清单：QUEUE_STATE/QUEUE_LOGS 外置到 <data_root>/runs/pa/<slug>/{state,logs}
        r_a = QCTL.new_queue(amy, "pa", "mac1", "train.txt", root=str(repo_a), snap=self.snap, worker_fn=ok_worker)
        self.assertTrue(r_a["queue_state"].startswith(f"{dr}/runs/pa/train_"))
        self.assertTrue(r_a["queue_state"].endswith("/state"))
        self.assertTrue(r_a["queue_logs"].startswith(f"{dr}/runs/pa/train_"))
        self.assertTrue(r_a["queue_logs"].endswith("/logs"))
        env_a = (repo_a / "train.env").read_text(encoding="utf-8")
        self.assertIn(f"QUEUE_STATE={r_a['queue_state']}\n", env_a)
        self.assertIn(f"QUEUE_LOGS={r_a['queue_logs']}\n", env_a)
        self.assertFalse((repo_a / "results").exists())

        # 2. 同项目另一原地目录 repo_b 建同名 train.txt：slug 不同，状态目录互不冲突
        r_b = QCTL.new_queue(amy, "pa", "mac1", "train.txt", root=str(repo_b), snap=self.snap, worker_fn=ok_worker)
        self.assertNotEqual(r_a["queue_state"], r_b["queue_state"])
        self.assertNotEqual(r_a["queue_logs"], r_b["queue_logs"])

        # 3. 位于 <data_root>/projects/pa 内的目录不外置，仍用相对路径 results/_queue_...
        r_in = QCTL.new_queue(amy, "pa", "mac1", "in_proj.txt", root=str(dr / "projects" / "pa"), snap=self.snap, worker_fn=ok_worker)
        self.assertEqual(r_in["queue_state"], "results/_queue_in_proj")
        self.assertEqual(r_in["queue_logs"], "results/_logs_in_proj")

        # 4. read_job_log 放行外置 <data_root>/runs/ 目录下的任务日志，拦截任意越界目录
        (repo_a / "train.txt").write_text("exp1 | echo hi\n", encoding="utf-8")
        Path(r_a["queue_logs"]).mkdir(parents=True, exist_ok=True)
        (Path(r_a["queue_logs"]) / "exp1.log").write_text("epoch 1 ok\n", encoding="utf-8")
        snap_mac = {
            **self.snap,
            "regs": self.snap["regs"] + [{
                "host": "mac1", "home": str(dr / "labmon"), "standalone": True,
                "queues": [{"project": "pa", "root": str(repo_a), "jobs": "train.txt"}],
            }],
        }
        log_res = QCTL.read_job_log(amy, "pa", "mac1", "train.txt", "exp1", root=str(repo_a), snap=snap_mac)
        self.assertEqual(log_res["lines"], ["epoch 1 ok"])

        # 把 QUEUE_LOGS 篡改到非 runs/ 且非 root 的目录：403 拒绝
        evil_dir = self.base / "evil_logs"
        evil_dir.mkdir()
        (evil_dir / "exp1.log").write_text("secret\n", encoding="utf-8")
        (repo_a / "train.env").write_text(f"QUEUE_STATE={r_a['queue_state']}\nQUEUE_LOGS={evil_dir}\n", encoding="utf-8")
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.read_job_log(amy, "pa", "mac1", "train.txt", "exp1", root=str(repo_a), snap=snap_mac)
        self.assertEqual(cm.exception.code, 403)

        # 4b. 跨项目外置 runs 越权拦截：把空清单的 QUEUE_STATE/QUEUE_LOGS 指向另一项目 runs/pb/...，403 拒绝
        pb_st = dr / "runs" / "pb" / "secret_111111" / "state"
        pb_lg = dr / "runs" / "pb" / "secret_111111" / "logs"
        pb_st.mkdir(parents=True)
        pb_lg.mkdir(parents=True)
        (pb_st / "secret_job.done").write_text("", encoding="utf-8")
        (pb_lg / "secret_job.log").write_text("top secret\n", encoding="utf-8")
        (repo_a / "train.txt").write_text("", encoding="utf-8")
        (repo_a / "train.env").write_text(f"QUEUE_STATE={pb_st}\nQUEUE_LOGS={pb_lg}\n", encoding="utf-8")
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.read_job_log(amy, "pa", "mac1", "train.txt", "secret_job", root=str(repo_a), snap=snap_mac)
        self.assertEqual(cm.exception.code, 403)

        # 4c. 绝对路径 data_root 下 projects/ 内的符号链接指向外部源码仓时，执行端按 realpath 判定仍外置
        repo_sym_target = self.base / "repo_sym_target"
        repo_sym_target.mkdir()
        sym_in_proj = dr / "projects" / "pa_symlink"
        sym_in_proj.symlink_to(repo_sym_target)
        r_sym = QCTL.new_queue(amy, "pa", "mac1", "symq.txt", root=str(sym_in_proj), snap=self.snap, worker_fn=ok_worker)
        self.assertTrue(r_sym["queue_state"].startswith(f"{dr}/runs/pa/symq_"), r_sym)
        self.assertTrue(r_sym["queue_logs"].startswith(f"{dr}/runs/pa/symq_"), r_sym)

        # 4d. probe.queue_gpu_queue 完整解析带空格引号包裹的外置 QUEUE_STATE/QUEUE_LOGS
        from labmon import probe as PR
        space_dr = self.base / "work space"
        sp_st = space_dr / "runs" / "pa" / "sp_123456" / "state"
        sp_lg = space_dr / "runs" / "pa" / "sp_123456" / "logs"
        sp_st.mkdir(parents=True)
        sp_lg.mkdir(parents=True)
        (sp_st / "j_sp.done").write_text("", encoding="utf-8")
        sp_repo = self.base / "sp_repo"
        sp_repo.mkdir()
        (sp_repo / "sp.txt").write_text("j_sp | echo ok\n", encoding="utf-8")
        env_sp, _, _ = QCTL.build_env_text("sp.txt", state_dir=str(sp_st), logs_dir=str(sp_lg))
        (sp_repo / "sp.env").write_text(env_sp, encoding="utf-8")
        pq = PR.queue_gpu_queue({"root": str(sp_repo), "jobs": "sp.txt"})
        self.assertEqual(pq["state_dir"], str(sp_st))
        self.assertEqual(pq["logs_dir"], str(sp_lg))
        self.assertIn("j_sp.done", pq["marks"])

        # 5. 即使开 allow_outside_root，敏感系统目录仍被 400 拒绝
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.new_queue(amy, "pa", "mac1", "bad.txt", root="/etc", snap=self.snap, worker_fn=ok_worker)
        self.assertEqual(cm.exception.code, 400)

        # 6. data_root 以 ~ 开头时，远端展开并写入真实绝对路径（不留未展开的 ~）
        fake_home = self.base / "fake_home"
        fake_home.mkdir()
        repo_c = self.base / "repo_c"
        repo_c.mkdir()
        with open(self.hosts_path, "a", encoding="utf-8") as fh:
            fh.write(
                f'\n[[hosts]]\nid = "mac2"\nplatform_kind = "none"\nstandalone = true\n'
                f'owner = "amy"\nusers = ["amy"]\ndata_root = "~/labmon_work"\nallow_outside_root = true\n'
                f'python = "{sys.executable}"\n'
            )
        with mock.patch.dict(os.environ, {"HOME": str(fake_home)}):
            r_c = QCTL.new_queue(amy, "pa", "mac2", "tilde.txt", root=str(repo_c), snap=self.snap, worker_fn=ok_worker)
        self.assertTrue(r_c["queue_state"].startswith(str(fake_home / "labmon_work" / "runs" / "pa" / "tilde_")))
        self.assertNotIn("~", (repo_c / "tilde.env").read_text(encoding="utf-8"))

    def test_pool_user_root_prefix_fence(self):
        """共有池可选 user_root_prefix 围栏：普通用户越界 403，合法目录放行，管理员不受限。"""
        # 用非回环 ssh 字符串测试 config.pools() 校验，再通过 pool_cfg 直接测围栏函数
        pool_cfg = {
            "id": "gpu", "host_id": "pool:gpu", "label": "GPU 池",
            "hosts": ["h1", "h2"], "active_hosts": ["h1", "h2"],
            "members": ["amy"], "exclusive": True,
            "worker_home": str(self.work_home),
            "user_root_prefix": str(self.base / "shared" / "users" / "{user}"),
        }
        amy = self._ident("amy", "user")
        boss = self._ident("boss", "admin")

        # 合法目录放行
        QCTL.check_user_root_fence(amy, str(self.pa_root), pool_cfg)
        # 越界目录拦截 403
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.check_user_root_fence(amy, str(self.pa_out), pool_cfg)
        self.assertEqual(cm.exception.code, 403)
        # 相似前缀绕过（.../users/amy2/pa 不能匹配 .../users/amy）同样拦 403
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.check_user_root_fence(amy, str(self.base / "shared" / "users" / "amy2" / "pa"), pool_cfg)
        self.assertEqual(cm.exception.code, 403)
        # 管理员不受普通用户前缀限制
        QCTL.check_user_root_fence(boss, str(self.pa_out), pool_cfg)

        # 验证 config.pools() 解析与非法配置拦截
        valid_toml = {
            "hosts": [{"id": "g1", "ssh": "u@10.0.0.1", "worker_home": "/data/labmon"}],
            "pools": {"gpu": {"hosts": ["g1"], "members": ["amy"], "user_root_prefix": "/data/users/{user}"}},
        }
        pm = CF.pools(valid_toml)
        self.assertEqual(pm["gpu"]["user_root_prefix"], "/data/users/{user}")
        bad_toml = {
            "hosts": [{"id": "g1", "ssh": "u@10.0.0.1", "worker_home": "/data/labmon"}],
            "pools": {"gpu": {"hosts": ["g1"], "members": ["amy"], "user_root_prefix": "/data/../etc"}},
        }
        with self.assertRaises(CF.ConfigError):
            CF.pools(bad_toml)

    def test_public_standalone_user_root_fence_and_project_init(self):
        """#423：公共固定独立主机复用 check_user_root_fence 与 project_init 按用户目录隔离，管理员与私有单人机不受限。"""
        from labmon import workerctl as WCTL
        from labmon.worker import common as WCOM
        from labmon.worker import pure as WP

        amy = self._ident("amy", "user")
        bob = self._ident("bob", "user")
        boss = self._ident("boss", "admin")
        pub_root = self.base / "pub_work"
        pub_root.mkdir(parents=True, exist_ok=True)

        # 1. is_public_standalone 判定（#481 新模型）：owner 留空的独立机一律为公共固定独立机，填了 owner 的一律为个人独立机
        pub_host = CF.host_defaults({
            "id": "pub-gpu", "transport": "agent", "standalone": True,
            "data_root": str(pub_root), "users": ["amy", "bob"], "label": "公共固定机",
        })
        pub_single_u = CF.host_defaults({
            "id": "pub-1u", "transport": "agent", "standalone": True,
            "data_root": str(pub_root), "users": ["amy"],
        })
        priv_host = CF.host_defaults({
            "id": "priv-mac", "transport": "agent", "standalone": True,
            "data_root": str(pub_root), "owner": "amy", "users": ["amy"],
        })
        admin_personal = CF.host_defaults({
            "id": "adm-box", "transport": "agent", "standalone": True,
            "data_root": str(pub_root), "owner": "boss", "users": ["boss"],
        })
        pub_no_users = CF.host_defaults({
            "id": "pub-empty", "transport": "agent", "standalone": True,
            "data_root": str(pub_root),
        })
        custom_urp_host = CF.host_defaults({
            "id": "pub-custom", "transport": "agent", "standalone": True,
            "data_root": str(pub_root), "users": ["amy"],
            "user_root_prefix": str(pub_root / "team" / "{user}"),
        })
        self.assertTrue(CF.is_public_standalone(pub_host))
        self.assertTrue(CF.is_public_standalone(pub_single_u))
        self.assertTrue(CF.is_public_standalone(pub_no_users))
        self.assertFalse(CF.is_public_standalone(priv_host))
        self.assertFalse(CF.is_public_standalone(admin_personal))
        self.assertTrue(CF.is_public_standalone(custom_urp_host))

        # 非法主机级 user_root_prefix 被 host_defaults 拦截
        with self.assertRaises(CF.ConfigError):
            CF.host_defaults({"id": "bad", "standalone": True, "user_root_prefix": "relative/path"})
        with self.assertRaises(CF.ConfigError):
            CF.host_defaults({"id": "bad2", "standalone": True, "user_root_prefix": "/srv/../etc"})

        # 2. 默认围栏：<data_root>/users/<账号>/projects/<项目>/ 放行；越界、他人目录与 projects 根本身 403；管理员放行
        QCTL.check_user_root_fence(amy, str(pub_root / "users" / "amy" / "projects" / "pa"), host_cfg=pub_host)
        QCTL.check_user_root_fence(amy, str(pub_root / "users" / "amy" / "projects" / "pa" / "queues"), host_cfg=pub_host)
        for bad_dir in (
            pub_root / "projects" / "pa",
            pub_root / "users" / "bob" / "projects" / "pa",
            pub_root / "users" / "amy" / "projects",
            pub_root / "users" / "amy2" / "projects" / "pa",
        ):
            with self.assertRaises(QCTL.QueueError) as cm:
                QCTL.check_user_root_fence(amy, str(bad_dir), host_cfg=pub_host)
            self.assertEqual(cm.exception.code, 403)
        # 管理员不受限
        QCTL.check_user_root_fence(boss, str(pub_root / "projects" / "pa"), host_cfg=pub_host)
        QCTL.check_user_root_fence(boss, str(pub_root / "users" / "bob" / "projects" / "pb"), host_cfg=pub_host)
        # 私有单人机普通用户不受公共围栏拦截
        QCTL.check_user_root_fence(amy, str(pub_root / "projects" / "pa"), host_cfg=priv_host)

        # 3. 显式主机级 user_root_prefix 围栏
        QCTL.check_user_root_fence(amy, str(pub_root / "team" / "amy" / "proj1"), host_cfg=custom_urp_host)
        with self.assertRaises(QCTL.QueueError) as cm_c:
            QCTL.check_user_root_fence(amy, str(pub_root / "users" / "amy" / "projects" / "pa"), host_cfg=custom_urp_host)
        self.assertEqual(cm_c.exception.code, 403)
        QCTL.check_user_root_fence(boss, str(pub_root / "projects" / "pa"), host_cfg=custom_urp_host)

        # 4. data_root 含 ~/ 时不拿看板本机 HOME 误展开，按路径段比对
        tilde_host = CF.host_defaults({
            "id": "pub-tilde", "ssh": "lab@10.0.0.8", "standalone": True,
            "data_root": "~/.local/share/labmon/work", "users": ["amy"],
        })
        QCTL.check_user_root_fence(amy, "/home/lab/.local/share/labmon/work/users/amy/projects/pa", host_cfg=tilde_host)
        with self.assertRaises(QCTL.QueueError) as cm_t:
            QCTL.check_user_root_fence(amy, "/home/lab/.local/share/labmon/work/users/bob/projects/pa", host_cfg=tilde_host)
        self.assertEqual(cm_t.exception.code, 403)

        # 5. workerctl._check_standalone_root 与 worker 独立主机边界校验同步放行 users/<账号>/projects/<项目>/ 及显式 user_root_prefix，并拦截越界与符号链接逃逸
        u_proj = pub_root / "users" / "amy" / "projects" / "pa"
        u_proj.mkdir(parents=True, exist_ok=True)
        self.assertIsNone(WCTL._check_standalone_root(pub_host, str(u_proj)))
        self.assertIsNotNone(WCTL._check_standalone_root(pub_host, str(pub_root / "users" / "amy" / "projects")))
        self.assertIsNotNone(WCTL._check_standalone_root(pub_host, str(self.base / "outside_repo")))
        self.assertTrue(WP.standalone_root_inside(str(u_proj), str(pub_root)))
        self.assertFalse(WP.standalone_root_inside(str(pub_root / "users" / "amy" / "projects"), str(pub_root)))
        self.assertFalse(WP.standalone_root_inside(str(pub_root / "users" / "amy" / "other" / "pa"), str(pub_root)))
        WCOM.queue_root_ok(str(u_proj), str(pub_root))

        # 自定义 user_root_prefix 同步通过 _check_standalone_root、standalone_root_inside、queue_root_ok 与 _REMOTE_NEW
        custom_proj = pub_root / "team" / "amy" / "projects" / "demo"
        custom_proj.mkdir(parents=True, exist_ok=True)
        self.assertIsNone(WCTL._check_standalone_root(custom_urp_host, str(custom_proj)))
        self.assertIsNotNone(WCTL._check_standalone_root(custom_urp_host, str(pub_root / "team")))
        self.assertIsNotNone(WCTL._check_standalone_root(custom_urp_host, str(pub_root / "other" / "amy")))
        from labmon import caps as CP
        self.assertIn("LABMON_USER_ROOT_PREFIX=", CP.host_env_sh(custom_urp_host))
        WCOM.queue_root_ok(str(custom_proj), str(pub_root), user_root_prefix=custom_urp_host["user_root_prefix"])

        outside = self.base / "outside_repo"
        outside.mkdir(parents=True, exist_ok=True)
        escape_link = pub_root / "users" / "amy" / "projects" / "escape"
        escape_link.symlink_to(outside)
        with self.assertRaises(ValueError):
            WCOM.queue_root_ok(str(escape_link), str(pub_root))
        escape_custom = pub_root / "team" / "amy" / "projects" / "escape"
        escape_custom.symlink_to(outside)
        with self.assertRaises(ValueError):
            WCOM.queue_root_ok(str(escape_custom), str(pub_root), user_root_prefix=custom_urp_host["user_root_prefix"])

        # 5b. 跨用户符号链接逃逸拦截（users/amy/projects/alias -> users/bob/projects/victim）：worker 与 _REMOTE_NEW 均按真实路径拦 403
        bob_victim = pub_root / "users" / "bob" / "projects" / "victim"
        bob_victim.mkdir(parents=True, exist_ok=True)
        amy_alias = pub_root / "users" / "amy" / "projects" / "alias"
        amy_alias.symlink_to(bob_victim)
        amy_fence = str(pub_root / "users" / "amy" / "projects")
        with self.assertRaises(ValueError):
            WCOM.queue_user_fence_ok(str(amy_alias), amy_fence, require_child=True)
        WCOM.queue_user_fence_ok(str(u_proj), amy_fence, require_child=True)
        from labmon import link as LK
        cmd_sym, stdin_sym = LK.build_ssh_ops_invocation(
            {"id": "pub-gpu", "python": sys.executable, "worker_home": ""},
            "queue_new",
            {
                "root": str(amy_alias), "jobs": "queues/hijack.txt",
                "jobs_text": "", "env_text": "",
                "data_root": str(pub_root), "user_fence": amy_fence, "user_fence_child": True,
            },
        )
        r_sym = subprocess.run(["bash", "-c", cmd_sym], input=stdin_sym, capture_output=True, text=True)
        self.assertNotEqual(r_sym.returncode, 0)
        self.assertEqual(json.loads(r_sym.stdout.strip())["code"], 403)
        self.assertFalse((bob_victim / "queues" / "hijack.txt").exists())

        # 5c. project_dir / project_of 与 WorkDisk.summary 对多用户 users/<账号>/projects/<项目>/ 独立映射不互覆盖
        from labmon.worker import disk as WDISK
        with mock.patch.object(WCOM, "DATA_ROOT", str(pub_root)):
            pd_a = WCOM.project_dir(str(u_proj / "queues"))
            pd_b = WCOM.project_dir(str(bob_victim / "queues"))
            self.assertEqual(pd_a, str(pub_root / "users" / "amy" / "projects" / "pa"))
            self.assertEqual(pd_b, str(pub_root / "users" / "bob" / "projects" / "victim"))
            self.assertEqual(WCOM.project_of(str(u_proj / "queues")), "pa")
            self.assertEqual(WCOM.project_of(str(bob_victim / "queues")), "victim")
        pmap = {pd_a: "proj-a", pd_b: "proj-b"}
        wd = WDISK.WorkDisk("pub-gpu", root=str(pub_root))
        wd.ix = {
            "t": 1700000000.0,
            "units": {
                str(u_proj): {"b": 1000, "m": 1700000000.0, "t": 1700000000.0},
                str(bob_victim): {"b": 2500, "m": 1700000000.0, "t": 1700000000.0},
            },
        }
        wk, _ = wd.summary(pmap)
        self.assertEqual(wk["projects"]["proj-a"]["b"], 1000)
        self.assertEqual(wk["projects"]["proj-b"]["b"], 2500)
        self.assertEqual(wk["projects"]["proj-a"]["dir"], "users/amy/projects/pa")
        self.assertEqual(wk["projects"]["proj-b"]["dir"], "users/bob/projects/victim")

        # 5d. 显式自定义 user_root_prefix（如 <data_root>/team/{user}）下 project_dir / WorkDisk.summary 同样按各自项目根独立映射，不归并为 team/
        bob_team_proj = pub_root / "team" / "bob" / "projects" / "demo2"
        bob_team_proj.mkdir(parents=True, exist_ok=True)
        urp_team = custom_urp_host["user_root_prefix"]
        with mock.patch.object(WCOM, "DATA_ROOT", str(pub_root)), \
                mock.patch.dict(os.environ, {"LABMON_USER_ROOT_PREFIX": urp_team}):
            pd_ta = WCOM.project_dir(str(custom_proj / "queues"))
            pd_tb = WCOM.project_dir(str(bob_team_proj / "queues"))
            self.assertEqual(pd_ta, str(custom_proj))
            self.assertEqual(pd_tb, str(bob_team_proj))
            self.assertEqual(WCOM.project_of(str(custom_proj / "queues")), "demo")
            self.assertEqual(WCOM.project_of(str(bob_team_proj / "queues")), "demo2")
        pmap_t = {pd_ta: "proj-ta", pd_tb: "proj-tb"}
        wd2 = WDISK.WorkDisk("pub-custom", root=str(pub_root))
        wd2.ix = {
            "t": 1700000000.0,
            "units": {
                str(pub_root / "team"): {"b": 0, "m": 1700000000.0, "t": 1700000000.0},
                str(custom_proj): {"b": 1200, "m": 1700000000.0, "t": 1700000000.0},
                str(bob_team_proj): {"b": 3400, "m": 1700000000.0, "t": 1700000000.0},
            },
        }
        wk2, _ = wd2.summary(pmap_t)
        self.assertEqual(wk2["projects"]["proj-ta"]["b"], 1200)
        self.assertEqual(wk2["projects"]["proj-tb"]["b"], 3400)
        self.assertEqual(wk2["projects"]["proj-ta"]["dir"], "team/amy/projects/demo")
        self.assertEqual(wk2["projects"]["proj-tb"]["dir"], "team/bob/projects/demo2")

        # 6. workerctl.project_init（本机模拟 SSH 路径）为普通用户建到 users/<账号>/projects/<项目>/，管理员建到 projects/<项目>/
        ssh_pub_root = self.base / "ssh_pub_work"
        old_hosts = self.hosts_path.read_text()
        try:
            self.hosts_path.write_text(
                old_hosts + (
                    '\n[[hosts]]\nid = "pub-ssh"\nstandalone = true\n'
                    f'data_root = "{ssh_pub_root}"\n'
                    'users = ["amy", "bob"]\n'
                )
            )
            with mock.patch.object(CF, "share_host", return_value=True):
                rc_u, out_u = WCTL.project_init("pub-ssh", "demo-x", who=amy)
                rc_a, out_a = WCTL.project_init("pub-ssh", "demo-x", who=boss)
            self.assertEqual(rc_u, 0, out_u)
            self.assertEqual(rc_a, 0, out_a)
            self.assertTrue((ssh_pub_root / "users" / "amy" / "projects" / "demo-x" / "queues").is_dir())
            self.assertTrue((ssh_pub_root / "projects" / "demo-x" / "queues").is_dir())
            self.assertTrue((ssh_pub_root / "envs").is_dir())
            self.assertIn("users/amy/projects/demo-x/", out_u)
            self.assertIn("projects/demo-x/", out_a)
            self.assertNotIn("users/", out_a)
            # bob 越界到 amy 的目录被拦 403
            with self.assertRaises(QCTL.QueueError) as cm_b:
                QCTL.check_user_root_fence(bob, str(ssh_pub_root / "users" / "amy" / "projects" / "demo-x"), host_cfg=pub_host)
            self.assertEqual(cm_b.exception.code, 403)
        finally:
            self.hosts_path.write_text(old_hosts)

    def test_kill_job_single_pool_errors_lease_and_audit(self):
        """#340：单机与共有池定位终止、幂等去重、排队中 409 / 不存在 404 / 离线 409 / 越权 403 / 备节点 409 与审计记录。"""
        amy = self._ident("amy")
        bob = self._ident("bob")
        boss = self._ident("boss", "admin")
        # 给 hosts.toml 补一个共有池 g（含 h2，成员 amy）
        old_hosts_txt = self.hosts_path.read_text()
        self.hosts_path.write_text(
            old_hosts_txt
            + '\n[pools.g]\nlabel = "共有池G"\nhosts = ["h2"]\nmembers = ["amy"]\n'
        )
        try:
            snap = {
                "hosts": [
                    {
                        "id": "h1", "worker_up": True, "home": str(self.work_home),
                        "status": {
                            "running": [{"project": "pa", "name": "j2", "pid": 4242, "t0": 1730000000.0, "root": str(self.pa_root), "queue": "q1.txt"}],
                            "waiting": [{"project": "pa", "name": "j3", "root": str(self.pa_root), "queue": "q1.txt"}],
                        },
                    },
                    {
                        "id": "h2", "worker_up": True, "home": str(self.work_home),
                        "status": {
                            "running": [{"project": "pa", "name": "j_pool", "pid": 5353, "t0": 1730000100.0, "root": str(self.pa_root), "queue": "q2.txt"}],
                            "waiting": [],
                        },
                    },
                    {
                        "id": "h3", "worker_up": False, "error": "ssh timeout", "home": str(self.work_home),
                        "status": {
                            "running": [{"project": "pb", "name": "jb1", "pid": 6464, "t0": 1730000200.0, "root": str(self.pb_root), "queue": "qb.txt"}],
                        },
                    },
                ],
                "regs": [],
            }
            # 单机正常终止 + 幂等去重
            r1 = QCTL.kill_job(amy, "pa", "h1", "j2", snap=snap)
            self.assertTrue(r1["ok"])
            self.assertEqual(r1["host"], "h1")
            self.assertEqual(r1["pid"], 4242)
            self.assertFalse(r1["requeue"])
            self.assertFalse(r1["dedup"])
            kp1 = self.work_home / "hosts" / "h1" / "kills.json"
            rows1 = json.loads(kp1.read_text())
            self.assertEqual(len(rows1), 1)
            self.assertEqual(rows1[0]["name"], "j2")
            self.assertEqual(rows1[0]["pid"], 4242)
            self.assertEqual(rows1[0]["by"], "amy")

            r1_dup = QCTL.kill_job(amy, "pa", "h1", "j2", snap=snap)
            self.assertTrue(r1_dup["dedup"])
            self.assertEqual(len(json.loads(kp1.read_text())), 1)

            # 共有池自动定位到实际运行主机 h2（带 requeue=True）
            r2 = QCTL.kill_job(amy, "pa", "pool:g", "j_pool", requeue=True, snap=snap)
            self.assertEqual(r2["host"], "h2")
            self.assertEqual(r2["pid"], 5353)
            self.assertTrue(r2["requeue"])
            rows2 = json.loads((self.work_home / "hosts" / "h2" / "kills.json").read_text())
            self.assertEqual(rows2[0]["name"], "j_pool")
            self.assertTrue(rows2[0]["requeue"])

            # 排队中任务回 409 并指引 queue rm
            with self.assertRaises(QCTL.QueueError) as cm:
                QCTL.kill_job(amy, "pa", "h1", "j3", snap=snap)
            self.assertEqual(cm.exception.code, 409)
            self.assertIn("queue rm", cm.exception.msg)

            # 不存在任务回 404
            with self.assertRaises(QCTL.QueueError) as cm:
                QCTL.kill_job(amy, "pa", "h1", "no_such", snap=snap)
            self.assertEqual(cm.exception.code, 404)

            # 目标主机离线 / worker 未运行回 409
            with self.assertRaises(QCTL.QueueError) as cm:
                QCTL.kill_job(boss, "pb", "h3", "jb1", snap=snap)
            self.assertEqual(cm.exception.code, 409)

            # 普通用户越权终止他人项目或无权主机/池回 403
            with self.assertRaises(QCTL.QueueError) as cm:
                QCTL.kill_job(bob, "pa", "h2", "j_pool", snap=snap)
            self.assertEqual(cm.exception.code, 403)
            with self.assertRaises(QCTL.QueueError) as cm:
                QCTL.kill_job(amy, "pa", "h3", "jb1", snap=snap)
            self.assertEqual(cm.exception.code, 403)

            # 备用节点拒绝 409
            with mock.patch.object(LS, "primary", return_value=False):
                with self.assertRaises(QCTL.QueueError) as cm:
                    QCTL.kill_job(amy, "pa", "h1", "j2", snap=snap)
                self.assertEqual(cm.exception.code, 409)

            # 审计日志核对
            from labmon import records as RC
            evs = RC.records()
            kill_evs = [e for e in evs if e.get("kind") == "kill"]
            self.assertTrue(any(e.get("actor") == "amy" and e.get("host") == "h1" and e.get("name") == "j2" and e.get("requeue") is False for e in kill_evs))
            self.assertTrue(any(e.get("actor") == "amy" and e.get("host") == "h2" and e.get("name") == "j_pool" and e.get("requeue") is True for e in kill_evs))
        finally:
            self.hosts_path.write_text(old_hosts_txt)

    def test_http_routes_permissions_and_body_limit(self):
        """端到端 HTTP 路由：未登录 401、跨人/跨项目/跨主机 403、超体 413、正常 200。"""
        srv = SV.Server(("127.0.0.1", 0), [])
        t = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        t.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        def _post(path: str, payload: dict):
            return post_req(f"{base}{path}", json.dumps(payload).encode())
        try:
            # 未登录 401
            with self.assertRaises(urllib.error.HTTPError) as cm:
                urllib.request.urlopen(f"{base}/api/queue/ls?project=pa")
            self.assertEqual(cm.exception.code, 401)

            amy_op = bearer_opener(self.amy_tok)
            bob_op = bearer_opener(self.bob_tok)

            # amy 读取自己项目 200
            with amy_op.open(f"{base}/api/queue/ls?project=pa&host=h1") as r:
                d = json.loads(r.read())
                self.assertTrue(d["ok"])
                self.assertEqual(len(d["queues"]), 1)

            # amy 读取 bob 项目 403
            with self.assertRaises(urllib.error.HTTPError) as cm:
                amy_op.open(f"{base}/api/queue/ls?project=pb")
            self.assertEqual(cm.exception.code, 403)

            # bob 改 amy 项目 403
            with self.assertRaises(urllib.error.HTTPError) as cm:
                bob_op.open(_post("/api/queue/add", {
                    "project": "pa", "host": "h2", "jobs": "q2.txt", "lines": ["x1 | echo x"],
                }))
            self.assertEqual(cm.exception.code, 403)

            # amy 改无权主机 h3 403
            with self.assertRaises(urllib.error.HTTPError) as cm:
                amy_op.open(_post("/api/queue/add", {
                    "project": "pa", "host": "h3", "jobs": "qb.txt", "lines": ["x1 | echo x"],
                }))
            self.assertEqual(cm.exception.code, 403)

            # amy 正常追加 200
            with amy_op.open(_post("/api/queue/add", {
                "project": "pa", "host": "h1", "jobs": "q1.txt", "lines": ["j9 | echo 9"],
            })) as r:
                d = json.loads(r.read())
                self.assertEqual(d["added"], ["j9"])

            # #400：POST /api/queue/move 同清单原子重排 200（把 j9 插到 j2 前）
            with amy_op.open(_post("/api/queue/move", {
                "project": "pa", "from_host": "h1", "from_jobs": "q1.txt",
                "to_host": "h1", "to_jobs": "q1.txt", "names": ["j9"], "before": "j2",
            })) as r:
                d = json.loads(r.read())
                self.assertTrue(d["ok"])
                self.assertTrue(d["reordered"])
                self.assertTrue(d["changed"])
                self.assertEqual(d["moved"], ["j9"])

            # 超 256 KiB 请求体 413
            big_payload = {"project": "pa", "host": "h1", "jobs": "q1.txt", "lines": ["j10 | " + "a" * (QCTL.QUEUE_MAX_BYTES + 100)]}
            with self.assertRaises(urllib.error.HTTPError) as cm:
                amy_op.open(_post("/api/queue/add", big_payload))
            self.assertEqual(cm.exception.code, 413)

            # 备用看板拒绝写 409 standby
            with mock.patch.object(LS, "primary", return_value=False):
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    amy_op.open(_post("/api/queue/add", {
                        "project": "pa", "host": "h1", "jobs": "q1.txt", "lines": ["j11 | echo 11"],
                    }))
                self.assertEqual(cm.exception.code, 409)
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    amy_op.open(_post("/api/queue/par", {
                        "project": "pa", "host": "h1", "jobs": "q1.txt", "par": 2,
                    }))
                self.assertEqual(cm.exception.code, 409)
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    amy_op.open(_post("/api/queue/new", {
                        "project": "pa", "host": "h1", "jobs": "q_standby.txt",
                    }))
                self.assertEqual(cm.exception.code, 409)
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    amy_op.open(_post("/api/queue/kill", {
                        "project": "pa", "host": "h1", "job": "j2",
                    }))
                self.assertEqual(cm.exception.code, 409)
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    amy_op.open(_post("/api/queue/retry", {
                        "project": "pa", "host": "h1", "jobs": "q1.txt", "names": ["j1"],
                    }))
                self.assertEqual(cm.exception.code, 409)

            # #340：POST /api/queue/kill 正常 200（池定位与单机）、越权 403
            kill_snap = {
                "hosts": [
                    {
                        "id": "h1", "worker_up": True, "home": str(self.work_home),
                        "status": {"running": [{"project": "pa", "name": "j2", "pid": 7788, "t0": 1730000300.0, "root": str(self.pa_root), "queue": "q1.txt"}]},
                    },
                ],
                "regs": [],
            }
            with mock.patch.object(SV, "snapshot", return_value=kill_snap):
                with amy_op.open(_post("/api/queue/kill", {
                    "project": "pa", "host": "h1", "job": "j2", "requeue": True,
                })) as r:
                    d = json.loads(r.read())
                    self.assertTrue(d["ok"])
                    self.assertEqual(d["host"], "h1")
                    self.assertEqual(d["pid"], 7788)
                    self.assertTrue(d["requeue"])
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    bob_op.open(_post("/api/queue/kill", {
                        "project": "pa", "host": "h1", "job": "j2",
                    }))
                self.assertEqual(cm.exception.code, 403)
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    amy_op.open(_post("/api/queue/kill", {
                        "project": "pa", "host": "h3", "job": "jb1",
                    }))
                self.assertEqual(cm.exception.code, 403)

            # #336：POST /api/queue/par 正常 200、越权 403
            with amy_op.open(_post("/api/queue/par", {
                "project": "pa", "host": "h1", "jobs": "q1.txt", "par": 2,
            })) as r:
                d = json.loads(r.read())
                self.assertEqual(d["par"], 2)

            # #409：POST /api/queue/retry 正常 200（单条 + all_failed）、越权 403
            st_q1 = self.pa_root / "results" / "_q1"
            st_q1.mkdir(parents=True, exist_ok=True)
            (st_q1 / "j3.failed").write_text("rc=1\n", encoding="utf-8")
            (st_q1 / "j3.rc").write_text("1\n", encoding="utf-8")
            with amy_op.open(_post("/api/queue/retry", {
                "project": "pa", "host": "h1", "jobs": "q1.txt", "names": ["j3"],
            })) as r:
                d = json.loads(r.read())
                self.assertTrue(d["ok"])
                self.assertEqual(d["retried"], ["j3"])
            self.assertFalse((st_q1 / "j3.failed").exists())
            self.assertFalse((st_q1 / "j3.rc").exists())
            with amy_op.open(_post("/api/queue/retry", {
                "project": "pa", "host": "h1", "jobs": "q1.txt", "all_failed": True,
            })) as r:
                d = json.loads(r.read())
                self.assertTrue(d["ok"])
                self.assertEqual(d["retried"], [])
                self.assertIn("没有可重跑的失败任务", d["out"])
            with self.assertRaises(urllib.error.HTTPError) as cm:
                bob_op.open(_post("/api/queue/retry", {
                    "project": "pa", "host": "h1", "jobs": "q1.txt", "all_failed": True,
                }))
            self.assertEqual(cm.exception.code, 403)
            with self.assertRaises(urllib.error.HTTPError) as cm:
                amy_op.open(_post("/api/queue/retry", {
                    "project": "pa", "host": "h3", "jobs": "qb.txt", "all_failed": True,
                }))
            self.assertEqual(cm.exception.code, 403)
            with self.assertRaises(urllib.error.HTTPError) as cm:
                bob_op.open(_post("/api/queue/par", {
                    "project": "pa", "host": "h2", "jobs": "q2.txt", "par": 2,
                }))
            self.assertEqual(cm.exception.code, 403)

            # #336：POST /api/queue/new 正常 200、越权主机 403
            with mock.patch.object(A, "worker", return_value={"rc": 0, "out": "ok\n", "err": ""}):
                with amy_op.open(_post("/api/queue/new", {
                    "project": "pa", "host": "h1", "jobs": "q_http.txt", "par": 2, "env_from": "q1.txt",
                })) as r:
                    d = json.loads(r.read())
                    self.assertTrue(d["ok"])
                    self.assertEqual(d["par"], 2)
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    amy_op.open(_post("/api/queue/new", {
                        "project": "pa", "host": "h3", "jobs": "q_forbid.txt",
                    }))
                self.assertEqual(cm.exception.code, 403)

            # POST /api/worker/add 远端返回状态目录冲突时转为 HTTP 409（#314）
            dup_msg = "状态目录 /data/state 已被主机 h1 上登记的 /data/q1.txt 用着：请修改清单旁 .env 中的 QUEUE_STATE\n"
            with mock.patch.object(SV.W, "run_out", return_value=(2, dup_msg)):
                with self.assertRaises(urllib.error.HTTPError) as cm:
                    amy_op.open(_post("/api/worker/add", {
                        "project": "pa", "host": "h1", "args": [str(self.pa_root), "q2.txt"],
                    }))
                self.assertEqual(cm.exception.code, 409)
                err_body = json.loads(cm.exception.read())
                self.assertIn("QUEUE_STATE", err_body["error"])
        finally:
            srv.shutdown()
            srv.server_close()


class QueueCliTest(unittest.TestCase):
    """本机 CLI 参数解析测试（labmon queue ls|add|rm|move）。"""

    def test_parse_queue_target(self):
        self.assertEqual(CLI.parse_queue_target("29:jobs.txt"), ("29", "jobs.txt"))
        self.assertEqual(CLI.parse_queue_target("29:sub/jobs.txt"), ("29", "sub/jobs.txt"))
        self.assertEqual(CLI.parse_queue_target("pool:jobs.txt"), ("pool", "jobs.txt"))
        self.assertEqual(CLI.parse_queue_target("pool:gpu1:jobs.txt"), ("pool:gpu1", "jobs.txt"))
        self.assertEqual(CLI.parse_queue_target("pool:gpu1:sub/jobs.txt"), ("pool:gpu1", "sub/jobs.txt"))
        for bad in ("", "no_colon", ":jobs.txt", "29:", "pool:"):
            with self.assertRaises(ValueError):
                CLI.parse_queue_target(bad)

    def test_cmd_queue_calls(self):
        calls = []

        def fake_call(method, path, body=None, **_kw):
            calls.append((method, path, body))
            return {"ok": True, "out": "OK\n"}

        with mock.patch.object(CLI, "_call", side_effect=fake_call):
            self.assertEqual(CLI.cmd_queue(["ls", "--project", "pa", "--host", "29", "--jobs", "q.txt"]), 0)
            self.assertEqual(CLI.cmd_queue(["add", "pool:gpu", "q.txt", "--project", "pa", "--line", "j1 | echo 1", "--before", "j0"]), 0)
            self.assertEqual(CLI.cmd_queue(["rm", "29", "q.txt", "--project", "pa", "--job", "j1", "--job", "j2"]), 0)
            self.assertEqual(CLI.cmd_queue([
                "move", "--project", "pa",
                "--from", "pool:gpu:q1.txt", "--to", "29:q2.txt",
                "--job", "j1", "--before", "j2",
            ]), 0)

        self.assertEqual(calls[0][0], "GET")
        self.assertIn("/api/queue/ls?", calls[0][1])
        self.assertIn("project=pa", calls[0][1])
        self.assertEqual(calls[1], ("POST", "/api/queue/add", {
            "project": "pa", "host": "pool:gpu", "jobs": "q.txt", "lines": ["j1 | echo 1"], "before": "j0",
        }))
        self.assertEqual(calls[2], ("POST", "/api/queue/rm", {
            "project": "pa", "host": "29", "jobs": "q.txt", "names": ["j1", "j2"],
        }))
        self.assertEqual(calls[3], ("POST", "/api/queue/move", {
            "project": "pa", "from_host": "pool:gpu", "from_jobs": "q1.txt",
            "to_host": "29", "to_jobs": "q2.txt", "names": ["j1"], "before": "j2",
        }))

        # --stdin 模式
        calls.clear()
        with mock.patch.object(CLI, "_call", side_effect=fake_call), \
             mock.patch("sys.stdin", io.StringIO("# comment\n\nj1 | echo 1\nj2 | echo 2\n")):
            self.assertEqual(CLI.cmd_queue(["add", "29", "q.txt", "--project", "pa", "--stdin"]), 0)
        self.assertEqual(calls[0][2]["lines"], ["j1 | echo 1", "j2 | echo 2"])

        # #336：par 与 new 子命令
        calls.clear()
        with mock.patch.object(CLI, "_call", side_effect=fake_call):
            self.assertEqual(CLI.cmd_queue(["par", "29", "q.txt", "3", "--project", "pa", "--root", "/data/pa"]), 0)
            self.assertEqual(CLI.cmd_queue([
                "new", "pool:gpu", "queues/gpu2.txt",
                "--env-from", "q.txt", "--par", "4", "--root", "/data/pa", "--project", "pa", "--stop", "term",
            ]), 0)
        self.assertEqual(calls[0], ("POST", "/api/queue/par", {
            "project": "pa", "host": "29", "jobs": "q.txt", "par": 3, "root": "/data/pa",
        }))
        self.assertEqual(calls[1], ("POST", "/api/queue/new", {
            "project": "pa", "host": "pool:gpu", "jobs": "queues/gpu2.txt", "par": 4,
            "env_from": "q.txt", "root": "/data/pa", "stop": "term",
        }))

        # #340：kill 子命令
        calls.clear()
        with mock.patch.object(CLI, "_call", side_effect=fake_call):
            self.assertEqual(CLI.cmd_queue(["kill", "29", "j_stuck", "--project", "pa"]), 0)
            self.assertEqual(CLI.cmd_queue(["kill", "pool:gpu", "j_stuck", "--project", "pa", "--requeue", "--root", "/data/pa"]), 0)
        self.assertEqual(calls[0], ("POST", "/api/queue/kill", {
            "project": "pa", "host": "29", "job": "j_stuck",
        }))
        self.assertEqual(calls[1], ("POST", "/api/queue/kill", {
            "project": "pa", "host": "pool:gpu", "job": "j_stuck", "requeue": True, "root": "/data/pa",
        }))

        # #409：retry 子命令（--job / --all-failed / 互斥校验）
        calls.clear()
        with mock.patch.object(CLI, "_call", side_effect=fake_call):
            self.assertEqual(CLI.cmd_queue(["retry", "29", "q.txt", "--project", "pa", "--job", "j1", "--job", "j2"]), 0)
            self.assertEqual(CLI.cmd_queue(["retry", "pool:gpu", "q.txt", "--project", "pa", "--all-failed", "--root", "/data/pa"]), 0)
        self.assertEqual(calls[0], ("POST", "/api/queue/retry", {
            "project": "pa", "host": "29", "jobs": "q.txt", "names": ["j1", "j2"],
        }))
        self.assertEqual(calls[1], ("POST", "/api/queue/retry", {
            "project": "pa", "host": "pool:gpu", "jobs": "q.txt", "all_failed": True, "root": "/data/pa",
        }))
        with self.assertRaises(SystemExit) as cm:
            CLI.cmd_queue(["retry", "29", "q.txt", "--project", "pa"])
        self.assertEqual(cm.exception.code, 2)
        with self.assertRaises(SystemExit) as cm:
            CLI.cmd_queue(["retry", "29", "q.txt", "--project", "pa", "--job", "j1", "--all-failed"])
        self.assertEqual(cm.exception.code, 2)
        # #581：--force 只和 --job 一起用，透传 force
        calls.clear()
        with mock.patch.object(CLI, "_call", side_effect=fake_call):
            self.assertEqual(CLI.cmd_queue(["retry", "pool:gpu", "q.txt", "--project", "pa", "--job", "j1", "--force"]), 0)
        self.assertEqual(calls[0], ("POST", "/api/queue/retry", {
            "project": "pa", "host": "pool:gpu", "jobs": "q.txt", "names": ["j1"], "force": True,
        }))
        with self.assertRaises(SystemExit) as cm:
            CLI.cmd_queue(["retry", "pool:gpu", "q.txt", "--project", "pa", "--all-failed", "--force"])
        self.assertEqual(cm.exception.code, 2)


class QueueRetryTest(unittest.TestCase):
    """#409：labmon queue retry 受控重跑失败任务（SSH / pool:<id> / 出站 Agent / 休眠唤醒 / 权限围栏 / 4 处文案）。"""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.prev_state = os.environ.get("LABMON_STATE")
        self.prev_hosts = os.environ.get("LABMON_HOSTS")
        os.environ["LABMON_STATE"] = str(self.root / "state")
        self.hosts_path = self.root / "hosts.toml"
        os.environ["LABMON_HOSTS"] = str(self.hosts_path)

        self.work_home = self.root / "wh"
        self.pa_root = self.root / "users" / "amy" / "projects" / "pa"
        self.pa_root.mkdir(parents=True)
        self.st_dir = self.pa_root / "results" / "_queue"
        self.st_dir.mkdir(parents=True)

        self.q_file = self.pa_root / "q1.txt"
        self.q_file.write_text(
            "j_done | echo done\n"
            "j_run | echo run\n"
            "j_fail1 | echo fail1\n"
            "j_fail2 | echo fail2\n"
            "j_pend | echo pend\n",
            encoding="utf-8",
        )
        (self.st_dir / "j_done.done").write_text("", encoding="utf-8")
        (self.st_dir / "current").write_text("j_run 12345 2026-12-03 10:00:00 h1\n", encoding="utf-8")
        (self.st_dir / "j_fail1.failed").write_text("rc=1\n", encoding="utf-8")
        (self.st_dir / "j_fail1.rc").write_text("1\n", encoding="utf-8")
        (self.st_dir / "j_fail2.failed").write_text("rc=137\n", encoding="utf-8")

        self.hosts_path.write_text(
            f'[[hosts]]\nid = "h1"\nssh = "fake-h1"\npython = "{sys.executable}"\n'
            f'worker_home = "{self.work_home}"\nusers = ["amy"]\n\n'
            f'[[hosts]]\nid = "ag1"\ntransport = "agent"\nstandalone = true\npython = "{sys.executable}"\n'
            f'worker_home = "{self.work_home}_ag"\ndata_root = "{self.root}"\nusers = ["amy"]\n\n'
            f'[pools.gpu]\nhosts = ["h1"]\nmembers = ["amy"]\n'
            f'user_root_prefix = "{self.root}/users/{{user}}"\n',
            encoding="utf-8",
        )
        self.snap = {
            "hosts": [{"id": "h1", "worker_up": True, "home": str(self.work_home), "status": {}}],
            "regs": [
                {"host": "h1", "queues": [{"root": str(self.pa_root), "jobs": "q1.txt", "project": "pa", "pool": False}]},
                {"host": "pool:gpu", "queues": [{"root": str(self.pa_root), "jobs": "q1.txt", "project": "pa", "pool": True}]},
                {"host": "ag1", "queues": [{"root": str(self.pa_root), "jobs": "q1.txt", "project": "pa", "pool": False}]},
            ],
        }
        self.amy = U.Ident("amy", "user", frozenset({"read", "project"}), "token", "k")

        def _local_ssh(_h, remote, stdin="", timeout=None):
            p = subprocess.run(remote, shell=True, input=stdin, text=True, capture_output=True, timeout=timeout or 15)
            return p.returncode, p.stdout + p.stderr
        self._ssh = _local_ssh

    def tearDown(self):
        if self.prev_state is None:
            os.environ.pop("LABMON_STATE", None)
        else:
            os.environ["LABMON_STATE"] = self.prev_state
        if self.prev_hosts is None:
            os.environ.pop("LABMON_HOSTS", None)
        else:
            os.environ["LABMON_HOSTS"] = self.prev_hosts
        self.td.cleanup()

    def test_retry_ssh_single_and_utime_wakeup(self):
        # 模拟休眠 3 天的清单文件，重跑后删 .failed/.rc 且 mtime 变化以唤醒 worker
        # 同时验证 .env 使用 `export QUEUE_STATE=...` 时 SSH 路径复用唯一 parse_dotenv 解析
        custom_st = self.pa_root / "results" / "custom_st"
        custom_st.mkdir(parents=True, exist_ok=True)
        (self.pa_root / "q_exp.txt").write_text("j_e1 | echo e1\n", encoding="utf-8")
        (self.pa_root / "q_exp.env").write_text('export QUEUE_STATE="results/custom_st"\n', encoding="utf-8")
        (custom_st / "j_e1.failed").write_text("rc=1\n", encoding="utf-8")
        (custom_st / "j_e1.rc").write_text("1\n", encoding="utf-8")
        exp_snap = {
            "hosts": self.snap["hosts"],
            "regs": [{"host": "h1", "queues": [{"root": str(self.pa_root), "jobs": "q_exp.txt", "project": "pa", "pool": False}]}],
        }
        res_exp = QCTL.retry_jobs(self.amy, "pa", "h1", "q_exp.txt", ["j_e1"], snap=exp_snap, ssh_fn=self._ssh)
        self.assertTrue(res_exp["ok"])
        self.assertEqual(res_exp["retried"], ["j_e1"])
        self.assertFalse((custom_st / "j_e1.failed").exists())
        self.assertFalse((custom_st / "j_e1.rc").exists())

        old_ts = time.time() - 3 * 86400
        os.utime(self.q_file, (old_ts, old_ts))
        sig_before = WP.file_sig(str(self.q_file))

        res = QCTL.retry_jobs(self.amy, "pa", "h1", "q1.txt", ["j_fail1"], snap=self.snap, ssh_fn=self._ssh)
        self.assertTrue(res["ok"])
        self.assertEqual(res["retried"], ["j_fail1"])
        self.assertFalse((self.st_dir / "j_fail1.failed").exists())
        self.assertFalse((self.st_dir / "j_fail1.rc").exists())
        self.assertTrue((self.st_dir / "j_fail2.failed").exists())
        self.assertTrue((self.st_dir / "j_done.done").exists())
        self.assertNotEqual(WP.file_sig(str(self.q_file)), sig_before)

        # 审计日志记 action="retry"
        from labmon import records as RC
        ev_rows = list(reversed(RC.records()))
        retry_evs = [r for r in ev_rows if r.get("kind") == "queue_edit" and r.get("action") == "retry"]
        self.assertEqual(len(retry_evs), 2)
        self.assertEqual(retry_evs[-1]["jobs"], ["j_fail1"])

    def test_retry_all_failed_pool_and_empty_noop(self):
        # 经 pool:gpu 路由执行 --all-failed，仅重跑两个失败任务，跳过 done/running/pending
        res = QCTL.retry_jobs(self.amy, "pa", "pool:gpu", "q1.txt", all_failed=True, snap=self.snap, ssh_fn=self._ssh)
        self.assertTrue(res["ok"])
        self.assertEqual(res["retried"], ["j_fail1", "j_fail2"])
        self.assertFalse((self.st_dir / "j_fail1.failed").exists())
        self.assertFalse((self.st_dir / "j_fail2.failed").exists())
        self.assertTrue((self.st_dir / "j_done.done").exists())

        # 再次 --all-failed 无失败任务时返回 200 清晰提示且不新增审计
        from labmon import records as RC
        before_n = len(RC.records())
        res2 = QCTL.retry_jobs(self.amy, "pa", "pool:gpu", "q1.txt", all_failed=True, snap=self.snap, ssh_fn=self._ssh)
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["retried"], [])
        self.assertIn("没有可重跑的失败任务", res2["out"])
        self.assertEqual(len(RC.records()), before_n)

    def test_retry_rejections_and_cycle_check(self):
        # 参数互斥 / 空参数 → 400
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.retry_jobs(self.amy, "pa", "h1", "q1.txt", [], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 400)
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.retry_jobs(self.amy, "pa", "h1", "q1.txt", ["j_fail1"], all_failed=True, snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 400)

        # 不在清单中 → 404
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.retry_jobs(self.amy, "pa", "h1", "q1.txt", ["j_ghost"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 404)

        # 运行中 → 409
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.retry_jobs(self.amy, "pa", "h1", "q1.txt", ["j_run"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 409)

        # 已完成 .done → 409
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.retry_jobs(self.amy, "pa", "h1", "q1.txt", ["j_done"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 409)

        # 未失败（pending）→ 409
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.retry_jobs(self.amy, "pa", "h1", "q1.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 409)

        # 恢复待跑后成环 → 400 且不删 .failed
        q_cyc = self.pa_root / "q_cyc.txt"
        q_cyc.write_text("j_a | echo a # after=j_b\nj_b | echo b\n", encoding="utf-8")
        (self.st_dir / "j_a.failed").write_text("rc=1\n", encoding="utf-8")
        cyc_snap = {
            "hosts": self.snap["hosts"],
            "regs": [{"host": "h1", "queues": [{"root": str(self.pa_root), "jobs": "q_cyc.txt", "project": "pa", "pool": False}]}],
        }
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.retry_jobs(self.amy, "pa", "h1", "q_cyc.txt", ["j_a"], snap=cyc_snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 400)
        self.assertIn("依赖成环", cm.exception.msg)
        self.assertTrue((self.st_dir / "j_a.failed").exists())

    def test_retry_agent_host_dispatch(self):
        # 出站 HTTPS Agent 主机：真实执行 LabmonAgent._op_queue_retry（兼容 Windows/Linux 文件锁与路径）
        from labmon import agent as AG
        from labmon import labmon_agent as LA

        ag_wh = Path(str(self.work_home) + "_ag")
        (ag_wh / "worker").mkdir(parents=True, exist_ok=True)
        (ag_wh / "worker" / "__init__.py").write_text("", encoding="utf-8")
        repo_w = Path(__file__).resolve().parent.parent / "labmon" / "worker"
        for fn in ("pure.py", "osutil.py"):
            (ag_wh / "worker" / fn).write_text((repo_w / fn).read_text(encoding="utf-8"), encoding="utf-8")
        ag = LA.LabmonAgent(
            ["https://127.0.0.1:1"], "ag1", "lma_test",
            worker_home=str(ag_wh), data_root=str(self.root),
            interval=5, poll_timeout=1,
        )
        old_ts = time.time() - 3 * 86400
        os.utime(self.q_file, (old_ts, old_ts))
        sig_before = WP.file_sig(str(self.q_file))

        def fake_dispatch(hid, op, spec, *, timeout=None, need_primary=True):
            self.assertEqual(hid, "ag1")
            self.assertEqual(op, "queue_retry")
            self.assertTrue(need_primary)
            return ag.execute_op(op, spec)

        removed_order = []
        real_remove = os.remove

        def track_remove(path):
            removed_order.append(os.path.basename(path))
            return real_remove(path)

        with mock.patch.object(AG, "dispatch", side_effect=fake_dispatch), \
             mock.patch.object(LA.os, "remove", side_effect=track_remove):
            res = QCTL.retry_jobs(self.amy, "pa", "ag1", "q1.txt", ["j_fail1"], snap=self.snap)
            self.assertTrue(res["ok"])
            self.assertEqual(res["retried"], ["j_fail1"])
            self.assertEqual(removed_order, ["j_fail1.rc", "j_fail1.failed"])
            self.assertFalse((self.st_dir / "j_fail1.failed").exists())
            self.assertFalse((self.st_dir / "j_fail1.rc").exists())
            self.assertNotEqual(WP.file_sig(str(self.q_file)), sig_before)

            # Agent 侧 --all-failed 与已完成 409 校验
            res_all = QCTL.retry_jobs(self.amy, "pa", "ag1", "q1.txt", all_failed=True, snap=self.snap)
            self.assertEqual(res_all["retried"], ["j_fail2"])
            with self.assertRaises(QCTL.QueueError) as cm:
                QCTL.retry_jobs(self.amy, "pa", "ag1", "q1.txt", ["j_done"], snap=self.snap)
            self.assertEqual(cm.exception.code, 409)

            # Agent 侧目录围栏越权拦截（403）
            outside_root = self.root / "users" / "other" / "projects" / "pa"
            outside_root.mkdir(parents=True, exist_ok=True)
            (outside_root / "q1.txt").write_text("j_fail1 | echo fail\n", encoding="utf-8")
            bad_snap = {
                "hosts": self.snap["hosts"],
                "regs": [{"host": "ag1", "queues": [{"root": str(outside_root), "jobs": "q1.txt", "project": "pa", "pool": False}]}],
            }
            with self.assertRaises(QCTL.QueueError) as cm:
                QCTL.retry_jobs(self.amy, "pa", "ag1", "q1.txt", ["j_fail1"], snap=bad_snap)
            self.assertEqual(cm.exception.code, 403)

    def test_retry_hints_unified_and_ephemeral_preserved(self):
        # 核实 4 处失败提示文案：collect.py / waits.py / api.py / worker/deps.py，并保留 ephemeral 分支
        from labmon import collect as C
        from labmon import waits as W
        from labmon.worker import deps as WD

        # 1. worker/deps.py
        class _Dummy(WD.DepsMixin):
            def __init__(self):
                self.dep_idx = {("pa", "j_pre"): "failed"}
                self.dep_miss = {}
                self.ends = {}
                self.dead = {("pa", "j_pre")}
                self.dep_where = {}
                self.dep_lanes = {}
                self.queues = {}
                self.running = {}
            def local_home(self):
                return False

        st, reason = _Dummy().dep_block({"project": "pa", "name": "j_next", "deps": ["j_pre"]}, time.time())
        self.assertEqual(st, "failed")
        self.assertIn("labmon queue retry", reason)
        self.assertNotIn("删掉它的 .failed", reason)

        # 2. waits.py（常驻走 queue retry，ephemeral 保留产物续跑）
        psnap = {
            "id": "pa", "hosts": [{"id": "29", "label": "29"}, {"id": "colab1", "label": "Colab"}],
            "lanes": [
                {"id": "l1", "label": "车道 1", "host": "29", "queue": "jobs.txt", "state_dir": "/r/s", "logs_dir": "/r/l"},
                {"id": "l2", "label": "Colab", "host": "colab1", "type": "ephemeral"},
            ],
            "jobs": [
                {"id": "j1", "lane": "l1", "status": "failed", "end_ts": 1730000000},
                {"id": "je", "lane": "l2", "status": "failed", "end_ts": 1730000000, "artifact_dir": "/drive/run1"},
            ],
        }
        s1 = W.job_state(psnap, "j1", [])
        self.assertIn("labmon queue retry 29 jobs.txt --project pa --job j1", s1["text"])
        se = W.job_state(psnap, "je", [])
        self.assertIn("产物目录 /drive/run1", se["text"])
        self.assertNotIn("labmon queue retry", se["text"])

        # 3. api.py（labmon status 失败区块提示）
        ST.save_json(PJ.out_dir("pa") / "snapshot.json", psnap)
        out = A.status("pa")["out"]
        self.assertIn("labmon queue retry", out)
        self.assertNotIn("删状态目录里的", out)

        # 4. collect.py（用真实上游 _lane_specs 构造含 jobs 字段的 q，验证不退化为 <清单> 且 ephemeral 保留原文案）
        now = time.time()
        cfg = {
            "id": "pa", "name": "PA",
            "hosts": [{"id": "pool:gpu", "label": "共有池", "returned": False}],
            "queues": [{"id": "l1", "name": "", "host": "pool:gpu", "root": "/r", "jobs": "sub/jobs.txt", "type": "gpu_queue", "discover": False}],
            "groups": [], "auto_groups": [], "alerts": {},
        }
        q_norm = C._lane_specs(cfg, {"pool:gpu": {"queues": {"l1": {"jobs": [{"name": "j1", "cmd": "echo 1"}], "marks": {"j1.failed": now - 10}, "state_dir": "/r/s"}}}}, now)[0][0]
        self.assertEqual(q_norm.get("jobs"), "sub/jobs.txt")
        self.assertNotIn("queue", q_norm)
        snap_out = {"hosts": [{"id": "pool:gpu", "ok": True}, {"id": "colab1", "ok": True}], "jobs": [], "lanes": [], "alerts": []}
        work = {
            "hcfg": {
                "pool:gpu": {"id": "pool:gpu", "label": "共有池", "returned": False},
                "colab1": {"id": "colab1", "label": "Colab", "returned": False},
            },
            "running": set(), "prev_jobs": {}, "prev_lanes": {}, "attempts": {}, "segs": {}, "wst": {},
        }
        raw_norm = {
            "pool:gpu": {
                "queues": {
                    "l1": {
                        "jobs": [{"name": "j1", "cmd": "echo 1"}],
                        "marks": {"j1.failed": now - 10},
                        "state_dir": "/r/s",
                    }
                }
            }
        }
        C._lane(q_norm, cfg, snap_out, raw_norm, work, now)
        failed_alerts = [a for a in snap_out["alerts"] if a["key"] == "failed:j1"]
        self.assertEqual(len(failed_alerts), 1)
        self.assertIn("labmon queue retry pool:gpu sub/jobs.txt --project pa --job j1", failed_alerts[0]["msg"])

        snap_out["alerts"].clear()
        q_eph = {"id": "l2", "name": "Colab", "host": "colab1", "root": "", "queue": "", "type": "ephemeral", "discover": False}
        raw_eph = {
            "colab1": {
                "queues": {
                    "l2": {
                        "jobs": [{"id": "je", "status": "failed", "artifact_dir": "/drive/run1", "dur": {}, "plan": None, "est_min": None}],
                        "lane": {"id": "l2", "label": "Colab", "host": "colab1", "type": "ephemeral"},
                    }
                }
            }
        }
        with mock.patch.dict(C.QUEUE_PARSERS, {"ephemeral": lambda raw, t: (raw["lane"], list(raw["jobs"]))}):
            C._lane(q_eph, cfg, snap_out, raw_eph, work, now)
        eph_alerts = [a for a in snap_out["alerts"] if a["key"] == "failed:je"]
        self.assertEqual(len(eph_alerts), 1)
        self.assertIn("产物目录 /drive/run1", eph_alerts[0]["msg"])
        self.assertNotIn("labmon queue retry", eph_alerts[0]["msg"])


class SharedQueueCtlTest(unittest.TestCase):
    """#581：算力池共享清单的受控编辑。待核验（.verify）的行经 queue retry 显式重试（--all-failed 不带它）；
    认领行的主机失联满 10 分钟或已归还时 --force 在清单锁内收回它那一行（旧 owner 回来时被 attempt 隔离），审计记 retry_force；
    ls 标出待核验与认领行所在主机；挪行不挪待核验的行；清单锁锁不上的远端脚本一律不改。"""

    tearDown = QueueRetryTest.tearDown

    def setUp(self):
        QueueRetryTest.setUp(self)                                               # 同一套夹具（h1 与 pool:gpu 共用 worker_home），不重跑那边的用例
        (self.st_dir / "current").write_text(
            "j_run 12345 2026-12-03 10:00:00 h1 a2\nj_pend2 23456 2026-12-03 10:00:00 h2 a1\n", encoding="utf-8")
        (self.st_dir / "j_run.a2.rc").write_text("0", encoding="utf-8")
        (self.st_dir / "j_v.verify").write_text(json.dumps({"attempt": 1, "host": "h2", "why": "进程已不在"}), encoding="utf-8")
        (self.st_dir / "j_v.a1.rc").write_text("137", encoding="utf-8")
        with open(self.q_file, "a", encoding="utf-8") as f:
            f.write("j_v | echo v\nj_pend2 | echo p2\n")
        (self.pa_root / "q2.txt").write_text("k1 | echo k1\n", encoding="utf-8")
        self.snap = {
            "hosts": [{"id": "h1", "worker_up": True, "home": str(self.work_home), "status": {}}],
            "regs": [
                {"host": "pool:gpu", "queues": [{"root": str(self.pa_root), "jobs": "q1.txt", "project": "pa", "pool": "gpu", "shared": "gpu"}]},
                {"host": "h1", "queues": [{"root": str(self.pa_root), "jobs": "q2.txt", "project": "pa", "pool": False}]},
            ],
        }

    def retry(self, names=None, **kw):
        return QCTL.retry_jobs(self.amy, "pa", "pool:gpu", "q1.txt", names, snap=self.snap, ssh_fn=self._ssh, **kw)

    def test_verify_rows_need_explicit_retry(self):
        res = self.retry(all_failed=True)
        self.assertEqual(res["retried"], ["j_fail1", "j_fail2"])                 # 待核验的不跟着 --all-failed 重跑
        self.assertTrue((self.st_dir / "j_v.verify").exists())
        res = self.retry(["j_v"])
        self.assertEqual((res["retried"], res["forced"]), (["j_v"], []))
        self.assertFalse((self.st_dir / "j_v.verify").exists())
        self.assertFalse((self.st_dir / "j_v.a1.rc").exists())                   # 旧 attempt 的退出码一并清掉
        with self.assertRaises(QCTL.QueueError) as cm:                           # 待跑的行：不在失败或待核验状态
            self.retry(["j_pend"])
        self.assertIn("失败或待核验", cm.exception.msg)

    def test_force_reclaims_only_lost_owner_rows(self):
        with self.assertRaises(QCTL.QueueError) as cm:                           # 不加 --force：提示可以收回
            self.retry(["j_run"])
        self.assertEqual(cm.exception.code, 409)
        self.assertIn("可加 --force 收回：j_run（主机 h1）", cm.exception.msg)
        with self.assertRaises(QCTL.QueueError) as cm:
            self.retry(all_failed=True, force=True)
        self.assertEqual(cm.exception.code, 400)
        with self.assertRaises(QCTL.QueueError) as cm:                           # 整条清单不收回
            QCTL.retry_jobs(self.amy, "pa", "h1", "q2.txt", ["k1"], force=True, snap=self.snap, ssh_fn=self._ssh)
        self.assertIn("不是共享清单", cm.exception.msg)
        with self.assertRaises(QCTL.QueueError) as cm:                           # h1 还在线：行可能还在跑
            self.retry(["j_run"], force=True)
        self.assertIn("所在主机还在线", cm.exception.msg)
        self.assertIn("j_run 12345", (self.st_dir / "current").read_text())
        ST.save_json(ST.state_dir() / "pool.json", {"down_state": {"h1": {"fails": 12, "down": "主机离线/worker 失联满 10 分钟"}}})
        res = self.retry(["j_run"], force=True)
        self.assertEqual(res["retried"], ["j_run"])
        self.assertEqual(res["forced"], [{"name": "j_run", "host": "h1", "attempt": "a2", "rc": "0"}])
        self.assertEqual((self.st_dir / "current").read_text().split()[0], "j_pend2")   # 只删收回的那一行
        self.assertFalse((self.st_dir / "j_run.a2.rc").exists())
        ev = [r for r in _events() if r.get("kind") == "queue_edit"][-1]
        self.assertEqual(ev["action"], "retry_force")
        self.assertIn("收回失联主机上的认领行：j_run（h1，a2，留下退出码 0）", ev["msg"])
        # h2 不在主机清单里（已删掉的主机）：同样算不在了
        res = self.retry(["j_pend2"], force=True)
        self.assertEqual([f["host"] for f in res["forced"]], ["h2"])
        self.assertFalse((self.st_dir / "current").exists())

    def test_ls_marks_verify_and_claim_host(self):
        res = QCTL.ls_queues(self.amy, "pa", host="pool:gpu", jobs="q1.txt", snap=self.snap, ssh_fn=self._ssh)
        q, = res["queues"]
        st = {r["name"]: (r["status"], r.get("host")) for r in q["rows"]}
        self.assertEqual(st["j_v"], ("verify", None))
        self.assertEqual(st["j_run"], ("running", "h1"))
        self.assertEqual(q["counts"]["verify"], 1)
        self.assertIn("/ 待核验 1）", res["out"])
        self.assertIn("[running@h1] j_run", res["out"])

    def test_move_refuses_verify_rows(self):
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_v"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 409)
        self.assertIn("待核验", cm.exception.msg)
        self.assertNotIn("j_v", (self.pa_root / "q2.txt").read_text())

    def _names(self, path=None):
        return [l.split("|")[0].strip() for l in (path or self.q_file).read_text().splitlines()]

    def _unresolved(self):
        return [r for r in _events() if r.get("action") == "move_unresolved"]

    def test_move_cuts_unclaimed_rows_in_lock(self):
        # 往池外挪共享清单的行（#581 PR3）：核对与剪掉在同一把清单锁里（先剪源、再写目标），中间池内各台认领不到；认领着的行一律拒
        calls = []
        real = QCTL._run_remote

        def spy(host, home, op, cfg, **kw):
            calls.append(op)
            return real(host, home, op, cfg, **kw)
        with mock.patch.object(QCTL, "_run_remote", side_effect=spy):
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(calls, ["queue_extract", "queue_ls", "queue_extract", "queue_add"])  # 预读、只读预检目标、锁内再核并剪、写目标；不再另删源
        self.assertNotIn("j_pend |", self.q_file.read_text())
        self.assertIn("j_pend | echo pend", (self.pa_root / "q2.txt").read_text())
        with self.assertRaises(QCTL.QueueError) as cm:                           # 认领着（在跑）的行不挪
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend2"], snap=self.snap, ssh_fn=self._ssh)
        self.assertIn("j_pend2", self.q_file.read_text())
        self.assertNotIn("j_pend2", (self.pa_root / "q2.txt").read_text())
        self.assertGreaterEqual(cm.exception.code, 400)

    def test_move_prechecks_target_before_cut(self):
        # 动源之前只读预检目标（B 方案）：目标里同名但整行不同、或同名已跑过的，不剪源、直接拒；同名且整行一字不差还没跑的算上次挪过，照常收尾
        calls = []
        real = QCTL._run_remote

        def spy(host, home, op, cfg, **kw):
            calls.append((op, bool(cfg.get("cut"))))
            return real(host, home, op, cfg, **kw)
        q2 = self.pa_root / "q2.txt"
        before = self.q_file.read_text()
        q2.write_text("k1 | echo k1\nj_pend | echo other\n")
        with mock.patch.object(QCTL, "_run_remote", side_effect=spy), self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 409)
        self.assertIn("已有同名任务", cm.exception.msg)
        self.assertNotIn(("queue_extract", True), calls)                         # 没进锁剪
        self.assertEqual(self.q_file.read_text(), before)
        q2.write_text("k1 | echo k1\nj_pend | echo pend\n")
        (self.pa_root / "q2.env").write_text("QUEUE_STATE=results/_q2\n")        # 目标清单另用一个状态目录：同名一字不差但已跑过
        q2_st = self.pa_root / "results" / "_q2"
        q2_st.mkdir(parents=True)
        (q2_st / "j_pend.done").write_text("")
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertIn("已有同名任务", cm.exception.msg)
        self.assertEqual(self.q_file.read_text(), before)
        (q2_st / "j_pend.done").unlink()
        QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertNotIn("j_pend |", self.q_file.read_text())
        self.assertEqual(q2.read_text().count("j_pend | echo pend"), 1)          # 不重写第二份

    def test_move_restores_cut_rows_when_target_fails(self):
        # 剪下之后写目标失败（连不上，再发也连不上，只读核过没写进去）：按原位置写回源清单（插在原来后面那一行之前），报 409 说明已写回
        before = self._names()
        real = QCTL._run_remote

        def fail_dst(host, home, op, cfg, **kw):
            if op == "queue_add" and cfg.get("jobs") == "q2.txt":
                raise QCTL.QueueError(502, "目标主机连不上")
            return real(host, home, op, cfg, **kw)
        with mock.patch.object(QCTL, "_run_remote", side_effect=fail_dst), self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 409)
        self.assertIn("已把剪下的行写回源清单", cm.exception.msg)
        self.assertEqual(self._names(), before)
        self.assertNotIn("j_pend", (self.pa_root / "q2.txt").read_text())

    def test_move_cut_response_lost_resends_then_restores(self):
        # 剪源那一步回包丢了（502）：原样再发一次（只剪预读时的原样，按内容幂等），再不成按内容只读核；
        # 核出剪了就往下写目标，核出没剪就报源清单没动；连核都核不了才按预读的原行写回（整行原样已在的不重写）
        before = self._names()
        real = QCTL._run_remote

        def lost(times, run_first, ls_ok=True):
            n = {"cut": 0}

            def fn(host, home, op, cfg, **kw):
                if op == "queue_extract" and cfg.get("cut"):
                    n["cut"] += 1
                    if n["cut"] <= times:
                        if n["cut"] == 1 and run_first:
                            real(host, home, op, cfg, **kw)
                        raise QCTL.QueueError(502, "无法连接目标主机或代办主机：h1：连接断开")
                if op == "queue_ls" and not ls_ok and cfg["items"][0]["jobs"] == "q1.txt":
                    raise QCTL.QueueError(502, "无法连接目标主机或代办主机：h1：连接断开")
                return real(host, home, op, cfg, **kw)
            return fn
        q2 = self.pa_root / "q2.txt"
        for times, run_first in ((1, True), (1, False), (2, True)):              # 再发成了、或核出已剪：挪成，只在目标一处
            with mock.patch.object(QCTL, "_run_remote", side_effect=lost(times, run_first)):
                QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
            self.assertNotIn("j_pend |", self.q_file.read_text(), (times, run_first))
            self.assertEqual(q2.read_text().count("j_pend | echo pend"), 1)
            q2.write_text("k1 | echo k1\n")
            self.q_file.write_text(self.q_file.read_text() + "j_pend | echo pend\n")
            before = self._names()
        with mock.patch.object(QCTL, "_run_remote", side_effect=lost(2, False)), self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 502)                                 # 两次都没剪、核出原样都在
        self.assertIn("源清单没动", cm.exception.msg)
        self.assertEqual(self._names(), before)
        self.assertNotIn("j_pend", q2.read_text())
        for run_first, say in ((True, "已把剪下的行写回源清单"), (False, "都在源清单")):   # 核不了：按原行写回，原样已在的不重写
            with mock.patch.object(QCTL, "_run_remote", side_effect=lost(2, run_first, ls_ok=False)), self.assertRaises(QCTL.QueueError) as cm:
                QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
            self.assertEqual(cm.exception.code, 502, cm.exception.msg)
            self.assertIn(say, cm.exception.msg)
            self.assertEqual(self._names(), before)
            self.assertNotIn("j_pend", q2.read_text())

    def test_move_cut_dropped_then_peer_refuses_checks_by_content(self):
        # 剪源经第一台代办时连接中途断了（ssh 255，远端其实已剪），换下一台代办再剪回 404“找不到”：不能当成明确没剪而丢下不管
        # （旧代码：两边都没有这几行、也不记 move_unresolved）；带 maybe 交给 _apply 再发、按内容核，核出已剪就照常写目标
        real_vc = QCTL.W.via_candidates

        def vc(hid, home=None, **kw):
            c = real_vc(hid, home, **kw)
            return [c[0], dict(c[0], id=c[0]["id"] + "-peer")]
        n = {"cut": 0}

        def ssh(h, remote, stdin="", timeout=None):
            rc, out = self._ssh(h, remote, stdin=stdin, timeout=timeout)
            if '"cut": true' in stdin and n["cut"] == 0:
                n["cut"] += 1
                return 255, "Connection reset by peer"
            return rc, out
        q2 = self.pa_root / "q2.txt"
        with mock.patch.object(QCTL.W, "via_candidates", side_effect=vc):
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=ssh)
        self.assertNotIn("j_pend |", self.q_file.read_text())
        self.assertEqual(q2.read_text().count("j_pend | echo pend"), 1)
        self.assertEqual(self._unresolved(), [])
        # 交互操作（单步写）照旧报那台的拒绝，只补一句先前那次可能已做成
        with mock.patch.object(QCTL.W, "via_candidates", side_effect=vc), self.assertRaises(QCTL.QueueError) as cm:
            n["cut"] = 0
            QCTL.rm_jobs(self.amy, "pa", "h1", "q2.txt", ["nope"], snap=self.snap,
                         ssh_fn=lambda h, r, stdin="", timeout=None: (255, "reset") if h["id"] == "h1" else self._ssh(h, r, stdin=stdin, timeout=timeout))
        self.assertTrue(cm.exception.maybe)
        self.assertIn("可能已经做成", cm.exception.msg)

    def test_move_restore_keeps_each_row_in_place(self):
        # 挪不连续的几行、写目标失败：各回原位置（不并成一块）；原位置后面那一行这时被认领了（在跑）也照样插回它前面
        with open(self.q_file, "a", encoding="utf-8") as f:
            f.write("j_x | echo x\nj_y | echo y\n")
        before = self._names()
        real = QCTL._run_remote

        def fail_dst(host, home, op, cfg, **kw):
            if op == "queue_add" and cfg.get("jobs") == "q2.txt":
                with open(self.st_dir / "current", "a", encoding="utf-8") as f:     # 剪下之后 j_y 被池内别的主机认领
                    f.write("j_y 34567 2026-12-03 10:00:00 h2 a1\n")
                raise QCTL.QueueError(409, "目标清单拒了")
            return real(host, home, op, cfg, **kw)
        with mock.patch.object(QCTL, "_run_remote", side_effect=fail_dst), self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend", "j_x"], snap=self.snap, ssh_fn=self._ssh)
        self.assertIn("已把剪下的行写回源清单", cm.exception.msg)
        self.assertEqual(self._names(), before)

    def test_move_restore_response_lost_is_idempotent(self):
        # 写回源清单的回包丢了：原样再发，整行原样已在的算写回过（不出第二份）；
        # 写回再发也不成、又核不了：报错带原行，并记一条 move_unresolved（原行、源清单位置），不看返回值的调用方也能从记录里找回
        before = self._names()
        real = QCTL._run_remote

        def mk(times, write_first, ls_ok=True):
            n = {"r": 0}

            def f(host, home, op, cfg, **kw):
                if op == "queue_add" and cfg.get("jobs") == "q2.txt":
                    raise QCTL.QueueError(409, "目标清单拒了")
                if op == "queue_add" and cfg.get("restore"):
                    n["r"] += 1
                    if n["r"] <= times:
                        if n["r"] == 1 and write_first:
                            real(host, home, op, cfg, **kw)
                        raise QCTL.QueueError(502, "无法连接目标主机或代办主机：h1：连接断开")
                if op == "queue_ls" and not ls_ok and cfg["items"][0]["jobs"] == "q1.txt":
                    raise QCTL.QueueError(502, "无法连接目标主机或代办主机：h1：连接断开")
                return real(host, home, op, cfg, **kw)
            return f
        with mock.patch.object(QCTL, "_run_remote", side_effect=mk(1, True)), self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 409, cm.exception.msg)
        self.assertIn("都在源清单", cm.exception.msg)
        self.assertEqual(self._names(), before)                                  # 只一份，回原位
        self.assertEqual(self._unresolved(), [])
        with mock.patch.object(QCTL, "_run_remote", side_effect=mk(2, False, ls_ok=False)), self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 502)
        self.assertIn("j_pend | echo pend", cm.exception.msg)
        self.assertNotIn("j_pend |", self.q_file.read_text())
        ev, = self._unresolved()
        self.assertIn("pool:gpu:q1.txt", ev["msg"])
        self.assertEqual(ev["detail"], "j_pend | echo pend")
        self.assertEqual(ev["from_queue"], f"{self.pa_root}/q1.txt")

    def test_move_target_response_lost_checks_target_by_content(self):
        # 写目标的回包丢了（502）：原样再发（same_ok：整行一字不差已在的算写过），再不成按内容只读核。
        # 写进去了照成功（源已剪、不写回）；同名但内容不同的不是这次写的，按没写进去写回源；核不了就两边都不动、报错带原行并记录
        real = QCTL._run_remote
        calls = []

        def lost(write, times=1, ls_ok=True, plant=None):
            n = {"add": 0}

            def fn(host, home, op, cfg, **kw):
                calls.append(op)
                if op == "queue_add" and cfg.get("jobs") == "q2.txt":
                    n["add"] += 1
                    if n["add"] <= times:
                        if n["add"] == 1 and write:
                            real(host, home, op, cfg, **kw)
                        if n["add"] == 1 and plant:
                            q2.write_text(q2.read_text() + plant)
                        raise QCTL.QueueError(502, "无法连接目标主机或代办主机：h1：连接断开")
                if op == "queue_ls" and not ls_ok and calls.count("queue_ls") > 1:
                    raise QCTL.QueueError(502, "无法连接目标主机或代办主机：h1：连接断开")
                return real(host, home, op, cfg, **kw)
            return fn
        q2 = self.pa_root / "q2.txt"

        def reset():
            q2.write_text("k1 | echo k1\n")
            if "j_pend |" not in self.q_file.read_text():
                self.q_file.write_text(self.q_file.read_text() + "j_pend | echo pend\n")
            calls.clear()
        # 写进去了、回包丢：再发按内容幂等成功，不再另读目标核
        with mock.patch.object(QCTL, "_run_remote", side_effect=lost(True)):
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(calls, ["queue_extract", "queue_ls", "queue_extract", "queue_add", "queue_add"])
        self.assertNotIn("j_pend |", self.q_file.read_text())
        self.assertEqual(q2.read_text().count("j_pend | echo pend"), 1)
        # 没写进去、这时目标冒出同名但内容不同的一行：不是这次写的（只按名字核会当成写进去了、源已剪就丢了），写回源
        reset()
        with mock.patch.object(QCTL, "_run_remote", side_effect=lost(False, plant="j_pend | echo other\n")), self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 409, cm.exception.msg)
        self.assertIn("已把剪下的行写回源清单", cm.exception.msg)
        self.assertIn("j_pend | echo pend", self.q_file.read_text())
        self.assertNotIn("j_pend | echo pend", q2.read_text())
        # 再发也丢、核不了：不写回、不删源，报错带原行并记一条 move_unresolved
        reset()
        with mock.patch.object(QCTL, "_run_remote", side_effect=lost(True, times=2, ls_ok=False)), self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 502)
        self.assertIn("确定不了", cm.exception.msg)
        self.assertIn("j_pend | echo pend", cm.exception.msg)                  # 原行写在报错里，供核对后补回
        self.assertNotIn("j_pend |", self.q_file.read_text())                  # 不写回：目标可能已有，写回会两边都能放行
        ev, = self._unresolved()
        self.assertEqual(ev["detail"], "j_pend | echo pend")
        self.assertIn("pool:gpu:q1.txt", ev["msg"])

    def test_move_whole_lists_by_content(self):
        # 整条清单（非共享）之间挪：写目标回包丢了也按内容幂等再发、删源只删整行一字不差的（expect），已经不在的算删过；
        # 写进目标之后源里这一行被改了：不删改过的那行，报错并记一条 move_unresolved（只按名字删会把改过的行一起删掉）
        q2, q3 = self.pa_root / "q2.txt", self.pa_root / "q3.txt"
        q2.write_text("k1 | echo k1\nj_a | echo a\nj_b | echo b\n")
        q3.write_text("m1 | echo m1\n")
        snap = json.loads(json.dumps(self.snap))
        snap["regs"][1]["queues"].append({"root": str(self.pa_root), "jobs": "q3.txt", "project": "pa", "pool": False})
        real = QCTL._run_remote

        def lost_q3(host, home, op, cfg, **kw):
            if op == "queue_add" and cfg.get("jobs") == "q3.txt" and not lost_q3.done:
                lost_q3.done = True
                real(host, home, op, cfg, **kw)
                raise QCTL.QueueError(502, "无法连接目标主机或代办主机：h1：连接断开")
            if op == "queue_rm" and not lost_q3.rm:
                lost_q3.rm = True
                real(host, home, op, cfg, **kw)
                raise QCTL.QueueError(502, "无法连接目标主机或代办主机：h1：连接断开")
            return real(host, home, op, cfg, **kw)
        lost_q3.done = lost_q3.rm = False
        with mock.patch.object(QCTL, "_run_remote", side_effect=lost_q3):
            QCTL.move_jobs(self.amy, "pa", "h1", "q2.txt", "h1", "q3.txt", ["j_a"], snap=snap, ssh_fn=self._ssh)
        self.assertNotIn("j_a", q2.read_text())
        self.assertEqual(q3.read_text().count("j_a | echo a"), 1)

        def edit_src(host, home, op, cfg, **kw):
            res = real(host, home, op, cfg, **kw)
            if op == "queue_add" and cfg.get("jobs") == "q3.txt":
                q2.write_text(q2.read_text().replace("j_b | echo b", "j_b | echo b2"))
            return res
        with mock.patch.object(QCTL, "_run_remote", side_effect=edit_src), self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(self.amy, "pa", "h1", "q2.txt", "h1", "q3.txt", ["j_b"], snap=snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 409, cm.exception.msg)
        self.assertIn("刚被改过", cm.exception.msg)
        self.assertIn("j_b | echo b2", q2.read_text())
        self.assertIn("j_b | echo b", q3.read_text())
        ev, = self._unresolved()
        self.assertEqual(ev["detail"], "j_b | echo b")

    def test_move_cut_refuses_rows_changed_since_preread(self):
        # 预读之后、剪之前这一行被改了：不剪、不写目标（409）
        real = QCTL._run_remote

        def edit_between(host, home, op, cfg, **kw):
            if op == "queue_extract" and cfg.get("cut"):
                self.q_file.write_text(self.q_file.read_text().replace("j_pend | echo pend", "j_pend | echo changed"))
            return real(host, home, op, cfg, **kw)
        with mock.patch.object(QCTL, "_run_remote", side_effect=edit_between), self.assertRaises(QCTL.QueueError) as cm:
            QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 409)
        self.assertIn("刚被改过", cm.exception.msg)
        self.assertIn("j_pend | echo changed", self.q_file.read_text())
        self.assertNotIn("j_pend", (self.pa_root / "q2.txt").read_text())

    def test_unreadable_state_refuses_in_lock_edits(self):
        # 清单锁内改清单前读状态（#581）：只有不存在才算没有；current 读不了（这里换成目录）时挪、删、重试、重排、调并行数一律不改，
        # 不把认领着的 j_pend2 当成没认领剪走或删掉
        cur = self.st_dir / "current"
        cur.rename(self.st_dir / "current.bak")
        cur.mkdir()
        before = self.q_file.read_text()
        for fn in (lambda: QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend2"], snap=self.snap, ssh_fn=self._ssh),
                   lambda: QCTL.rm_jobs(self.amy, "pa", "pool:gpu", "q1.txt", ["j_pend2"], snap=self.snap, ssh_fn=self._ssh),
                   lambda: self.retry(["j_v"]),
                   lambda: QCTL.set_par(self.amy, "pa", "pool:gpu", "q1.txt", 3, snap=self.snap, ssh_fn=self._ssh)):
            with self.assertRaises(QCTL.QueueError) as cm:
                fn()
            self.assertEqual(cm.exception.code, 503, cm.exception.msg)
            self.assertIn("读不了清单的状态目录", cm.exception.msg)
        self.assertEqual(self.q_file.read_text(), before)
        self.assertNotIn("j_pend2", (self.pa_root / "q2.txt").read_text())
        cur.rmdir()                                                              # 不存在才算没有：照常挪
        QCTL.move_jobs(self.amy, "pa", "pool:gpu", "q1.txt", "h1", "q2.txt", ["j_pend"], snap=self.snap, ssh_fn=self._ssh)
        self.assertIn("j_pend | echo pend", (self.pa_root / "q2.txt").read_text())

    def test_remote_list_lock_failure_refuses(self):
        # 清单短锁锁不上（共享盘没起 lockd 等）：唯一实现 worker.ops 对全部 7 个清单写操作一律返回 503，不落盘
        from labmon.worker import ops as WOPS
        from labmon.worker import osutil as WOS
        before = self.q_file.read_text(encoding="utf-8")
        cases = (
            ("queue_add", {"root": str(self.pa_root), "jobs": "q1.txt", "project": "pa", "items": [{"name": "j_new", "line": "j_new | echo 1"}]}),
            ("queue_rm", {"root": str(self.pa_root), "jobs": "q1.txt", "names": ["j_pend"]}),
            ("queue_retry", {"root": str(self.pa_root), "jobs": "q1.txt", "project": "pa", "names": ["j_v"]}),
            ("queue_extract", {"root": str(self.pa_root), "jobs": "q1.txt", "names": ["j_pend"]}),
            ("queue_reorder", {"root": str(self.pa_root), "jobs": "q1.txt", "project": "pa", "names": ["j_pend"]}),
            ("queue_par", {"root": str(self.pa_root), "jobs": "q1.txt", "project": "pa", "par": 3}),
            ("queue_new", {"root": str(self.pa_root), "jobs": "q_lockfail.txt", "jobs_text": "", "env_text": ""}),
        )
        with mock.patch.object(WOS, "lock_file", side_effect=OSError("No locks available")):
            for op, spec in cases:
                with self.subTest(op=op):
                    res = WOPS.run_op(op, spec)
                    self.assertFalse(res.get("ok"), res)
                    self.assertEqual(res.get("code"), 503, res)
                    self.assertIn("清单锁不上", res.get("error", ""))
        self.assertEqual(self.q_file.read_text(encoding="utf-8"), before)
        self.assertFalse((self.pa_root / "q_lockfail.txt").exists())

    def test_ls_queues_and_resolve_dedup_prefer_non_stale(self):
        """回归 #853：snap['regs'] 存在同 (host, root, jobs) 重复项（含 stale=True 与非 stale）时，
        ls_queues 去重且优先保留非 stale 项，_resolve_reg / _resolve_env_source / _snap_running_names 同样优先非 stale。"""
        q2 = self.pa_root / "q2.txt"
        q2.write_text("j_ok | echo ok\n", encoding="utf-8")
        stale_row = {
            "host": "h1", "label": "h1", "state": "unlisted", "stale": True,
            "home": "/stale/home/path", "standalone": True,
            "queues": [{"root": str(self.pa_root), "jobs": "q2.txt", "project": "pa"}],
        }
        fresh_row = {
            "host": "h1", "label": "h1", "state": "active", "stale": False,
            "home": str(self.work_home), "standalone": False,
            "queues": [{"root": str(self.pa_root), "jobs": "q2.txt", "project": "pa"}],
        }

        for order_name, regs in (("stale_first", [stale_row, fresh_row]), ("fresh_first", [fresh_row, stale_row])):
            with self.subTest(order=order_name):
                dup_snap = {"hosts": list(self.snap["hosts"]), "regs": regs}
                seen_calls: list[tuple[str, str | None, list[dict]]] = []
                real_run = QCTL._run_remote

                def spy_run(host, home, op, cfg, **kw):
                    seen_calls.append((host, home, list(cfg.get("items") or [])))
                    return real_run(host, home, op, cfg, **kw)

                with mock.patch.object(QCTL, "_run_remote", side_effect=spy_run):
                    res = QCTL.ls_queues(self.amy, "pa", host="h1", snap=dup_snap, ssh_fn=self._ssh)
                self.assertTrue(res["ok"])
                self.assertEqual(len(res["queues"]), 1, f"{order_name} 返回重复队列：{res['queues']}")
                self.assertEqual(len(seen_calls), 1)
                self.assertEqual(seen_calls[0][1], str(self.work_home))
                self.assertEqual(len(seen_calls[0][2]), 1)

                chosen = QCTL._resolve_reg(self.amy, "pa", "h1", "q2.txt", snap=dup_snap)
                self.assertEqual(chosen["home"], str(self.work_home))
                self.assertFalse(chosen["standalone"])

                env_src = QCTL._resolve_env_source(self.amy, "pa", "q2.txt", snap=dup_snap)
                self.assertEqual(env_src["home"], str(self.work_home))
                self.assertFalse(env_src["standalone"])

                run_snap = {
                    "hosts": [{
                        "id": "h1",
                        "status": {"running": [{"name": "j_run", "root": str(self.pa_root), "queue": "q2.txt"}], "external": []},
                    }],
                    "regs": regs,
                }
                self.assertEqual(
                    QCTL._snap_running_names(run_snap, str(self.pa_root), "q2.txt", host="h2", home=str(self.work_home), standalone=False),
                    {"j_run"},
                )

        # Codex P2 回归：两块不同共享盘上同路径的 host="domain" 登记必须经 CF.reg_key(xh, xhome) 保留为 2 条；
        # 同一共享盘上同路径的 domain 重复项（含 stale）则仍合并为 1 条。
        home_a, home_b = str(self.work_home), str(self.work_home.parent / "disk_b_home")
        dom_snap = {
            "hosts": list(self.snap["hosts"]),
            "regs": [
                {"host": "domain", "home": home_a, "stale": True,
                 "queues": [{"root": str(self.pa_root), "jobs": "q2.txt", "project": "pa", "shared": "domain"}]},
                {"host": "domain", "home": home_a, "stale": False,
                 "queues": [{"root": str(self.pa_root), "jobs": "q2.txt", "project": "pa", "shared": "domain"}]},
                {"host": "domain", "home": home_b, "stale": False,
                 "queues": [{"root": str(self.pa_root), "jobs": "q2.txt", "project": "pa", "shared": "domain"}]},
            ],
        }
        dom_calls: list[str | None] = []

        def fake_dom_run(host, home, op, cfg, **kw):
            dom_calls.append(home)
            return {"ok": True, "items": [{"root": it["root"], "jobs": it["jobs"], "par": 1, "rows": []} for it in cfg["items"]]}

        with mock.patch.object(QCTL, "_run_remote", side_effect=fake_dom_run):
            dom_res = QCTL.ls_queues(self.amy, "pa", host=None, snap=dom_snap)
        self.assertTrue(dom_res["ok"])
        self.assertEqual(len(dom_res["queues"]), 2, f"跨盘 domain 不应被误合并：{dom_res['queues']}")
        self.assertEqual(sorted(dom_calls), sorted([home_a, home_b]))

    def test_shared_pool_rm_cascade_and_running_guard(self):
        """回归 #871：算力池共享清单（pool:gpu）多波次 after= 级联移除、afterany= 豁免、
        池认领 .verify/.aN.rc 清理、级联命中在跑认领行原子拒绝 409 与 --dry-run 不写盘。"""
        orig = (
            "# labmon: par=4\n"
            "j_done | echo done\n"
            "j_fail | echo fail\n"
            "j_w1 | echo w1 # after=j_fail\n"
            "j_w2 | echo w2 # after=j_w1\n"
            "j_any | echo any # afterany=j_fail\n"
            "j_keep | echo keep\n"
        )
        self.q_file.write_text(orig, encoding="utf-8")
        (self.st_dir / "j_done.done").write_text("0\n", encoding="utf-8")
        (self.st_dir / "j_fail.failed").write_text("1\n", encoding="utf-8")
        (self.st_dir / "j_fail.a1.rc").write_text("1\n", encoding="utf-8")
        (self.st_dir / "j_w1.verify").write_text("1\n", encoding="utf-8")
        (self.st_dir / "j_w1.a2.rc").write_text("1\n", encoding="utf-8")
        # 池内另一台主机 h2 正在认领运行 j_w2 → 级联删除必须原子拒绝 409
        (self.st_dir / "current").write_text("j_w2 222 1700000000 0 h2 a1\n", encoding="utf-8")
        with self.assertRaises(QCTL.QueueError) as cm:
            QCTL.rm_jobs(self.amy, "pa", "pool:gpu", "q1.txt", ["j_fail"], cascade_after=True, snap=self.snap, ssh_fn=self._ssh)
        self.assertEqual(cm.exception.code, 409)
        self.assertIn("j_w2", cm.exception.msg)
        self.assertEqual(self.q_file.read_text(encoding="utf-8"), orig)
        self.assertTrue((self.st_dir / "j_fail.failed").exists())

        # 移除 current 后：dry-run 预览不写盘不记审计
        (self.st_dir / "current").unlink()
        evs_before = len([e for e in RC.records(cat="queue") if e.get("kind") == "queue_edit"])
        dry = QCTL.rm_jobs(
            self.amy, "pa", "pool:gpu", "q1.txt", ["j_fail"],
            cascade_after=True, dry_run=True, snap=self.snap, ssh_fn=self._ssh,
        )
        self.assertTrue(dry["ok"] and dry["dry_run"])
        self.assertEqual(dry["removed"], ["j_fail", "j_w1", "j_w2"])
        self.assertEqual(dry["cascaded"], ["j_w1", "j_w2"])
        self.assertEqual(sorted(dry["cleaned_marks"]), ["j_fail.a1.rc", "j_fail.failed", "j_w1.a2.rc", "j_w1.verify"])
        self.assertEqual(self.q_file.read_text(encoding="utf-8"), orig)
        self.assertEqual(len([e for e in RC.records(cat="queue") if e.get("kind") == "queue_edit"]), evs_before)

        # 真实执行级联移除：清理全部残留标记并保留 .done 与 afterany= 行
        go = QCTL.rm_jobs(
            self.amy, "pa", "pool:gpu", "q1.txt", ["j_fail"],
            cascade_after=True, snap=self.snap, ssh_fn=self._ssh,
        )
        self.assertTrue(go["ok"] and not go["dry_run"])
        self.assertEqual(go["removed"], ["j_fail", "j_w1", "j_w2"])
        after = self.q_file.read_text(encoding="utf-8")
        self.assertNotIn("j_fail |", after)
        self.assertNotIn("j_w1 |", after)
        self.assertNotIn("j_w2 |", after)
        self.assertIn("j_done |", after)
        self.assertIn("j_any |", after)
        self.assertIn("j_keep |", after)
        for dead_mark in ("j_fail.failed", "j_fail.a1.rc", "j_w1.verify", "j_w1.a2.rc"):
            self.assertFalse((self.st_dir / dead_mark).exists(), dead_mark)
        self.assertTrue((self.st_dir / "j_done.done").exists())
        self.assertEqual(len([e for e in RC.records(cat="queue") if e.get("kind") == "queue_edit"]), evs_before + 1)


if __name__ == "__main__":
    unittest.main()

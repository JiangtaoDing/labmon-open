"""受控队列 API 与 labmon queue CLI 单元测试（Issue #304）。"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixtures  # noqa: E402
from fixtures import NO_HOSTS, bearer_opener, make_token, post_req  # noqa: E402

os.environ["LABMON_LAN"] = "on"
os.environ["LABMON_HOSTS"] = NO_HOSTS

from labmon import __main__ as CLI  # noqa: E402
from labmon import api as A  # noqa: E402
from labmon import config as CF  # noqa: E402
from labmon import lease as LS  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon import queuectl as QCTL  # noqa: E402
from labmon import records as RC  # noqa: E402
from labmon import serve as SV  # noqa: E402
from labmon import state as ST  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon import workerctl as WCTL  # noqa: E402
from labmon.worker import cli as WCLI  # noqa: E402
from labmon.worker import common as WC  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()

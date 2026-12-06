"""Issue #783：`labmon worker add --par N` 与本机 `labmon_worker.py add --par N` 回归测试。

覆盖：
1. 未传 --par 保持清单原样、绝不读取 .env 中的 PAR、绝不把并发度写入登记 JSON；
2. 传 --par N 经唯一 queuectl.set_par -> worker/ops.py::op_queue_par 写入清单头 # labmon: par=N，并记 queue_edit 审计；
3. 非法 --par（0、负数、>PAR_MAX、布尔、非整数、非 add 子命令）在登记前即拦截；
4. 缩窄并行度触发窗口死锁（par_window_blocks）时拒绝落盘并返回非 0，原清单无损；
5. 多类主机链路：本机无 SSH（含首次无 snapshot.json 场景）、共有算力池（pool:gpu）、出站 Agent 主机（AgentLink.op）、本机直跑 worker/cli.py。
"""
from __future__ import annotations

import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixtures as FX  # noqa: E402
from labmon import __main__ as CLI  # noqa: E402
from labmon import agent as AG  # noqa: E402
from labmon import api as A  # noqa: E402
from labmon import lan as L  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon import records as RC  # noqa: E402
from labmon import workerctl as W  # noqa: E402
from labmon.worker import ops as WOPS  # noqa: E402
from labmon.worker import pure as WP  # noqa: E402


def _install_local_worker(worker_home: Path) -> None:
    """将仓库当前工作区的 labmon_worker.py 与 worker/*.py 复制到临时 worker_home，供离线真实执行。"""
    src_root = Path(__file__).resolve().parent.parent / "labmon"
    worker_home.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_root / "labmon_worker.py", worker_home / "labmon_worker.py")
    dst_pkg = worker_home / "worker"
    if dst_pkg.exists():
        shutil.rmtree(dst_pkg)
    shutil.copytree(src_root / "worker", dst_pkg)


def _register_project(pid: str, root: Path) -> None:
    cfg = f'id = "{pid}"\ntitle = "{pid}"\n'
    PJ.put_config(pid, cfg, {}, None, "boss", ops=False)


class WorkerAddParBoardTest(unittest.TestCase):
    """端到端走真实看板服务（fixtures.board）+ 真实 worker/ops.py::op_queue_par。"""

    def setUp(self):
        self.td = Path(tempfile.mkdtemp(prefix="labmon-addpar-")).resolve()
        self.addCleanup(shutil.rmtree, self.td, True)
        self.state_dir = self.td / "state"
        self.state_dir.mkdir(parents=True)
        self.wh = self.td / "shared_wh"
        _install_local_worker(self.wh)
        self.proj_dir = self.td / "proj_a"
        self.proj_dir.mkdir(parents=True)

        self.hosts_toml = self.td / "hosts.toml"
        self.hosts_toml.write_text(
            f'[[hosts]]\n'
            f'id = "h1"\n'
            f'label = "本机 1"\n'
            f'worker_home = "{self.wh}"\n'
            f'python = "{sys.executable}"\n'
            f'\n'
            f'[[hosts]]\n'
            f'id = "h2"\n'
            f'label = "池节点 2"\n'
            f'ssh = "alice@node2.example"\n'
            f'worker_home = "{self.wh}"\n'
            f'python = "{sys.executable}"\n'
            f'\n'
            f'[pools.gpu]\n'
            f'label = "共有池"\n'
            f'hosts = ["h2"]\n'
            f'exclusive = false\n',
            encoding="utf-8",
        )
        self.env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(self.state_dir),
            "LABMON_HOSTS": str(self.hosts_toml),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
            "LABMON_LAN": "off",
        })
        self.env.start()
        self.addCleanup(self.env.stop)

        self.srv = FX.board(self, scopes=("project", "admin"), name="boss", role="admin")
        _register_project("pa", self.proj_dir)

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            try:
                rc = CLI.main(argv)
            except SystemExit as e:
                rc = int(e.code) if isinstance(e.code, int) else 2
        return rc, out.getvalue(), err.getvalue()

    def _reg_jsons(self, host_sub: str) -> list[dict]:
        qdir = self.wh / "hosts" / host_sub
        if not qdir.exists():
            return []
        return [json.loads(p.read_text(encoding="utf-8")) for p in sorted(qdir.glob("*.json"))]

    def test_without_par_keeps_list_unchanged_and_ignores_env_par(self):
        """未传 --par 时保持清单原样，且绝不读取 .env 中的 PAR，登记 JSON 无 par 字段。"""
        jobs = self.proj_dir / "q_nopar.txt"
        envf = self.proj_dir / "q_nopar.env"
        orig = "j1|echo 1\nj2|echo 2\n"
        jobs.write_text(orig, encoding="utf-8")
        envf.write_text("PAR=8\nQUEUE_STATE=results/_q_nopar\n", encoding="utf-8")

        rc, out, err = self._run_cli(["worker", "add", "h1", str(self.proj_dir), "q_nopar.txt", "--project", "pa"])
        self.assertEqual(rc, 0, msg=f"out={out!r} err={err!r}")
        self.assertEqual(jobs.read_text(encoding="utf-8"), orig)
        self.assertEqual(WP.list_par(jobs.read_text(encoding="utf-8")), 1)
        regs = self._reg_jsons("h1/queues")
        self.assertEqual(len(regs), 1)
        self.assertNotIn("par", regs[0])

    def test_with_par_writes_header_via_op_queue_par_and_not_in_reg_json(self):
        """传 --par N 时（含首次无 snapshot.json 场景）写入清单头 # labmon: par=N，不落登记 JSON，并记审计。"""
        jobs = self.proj_dir / "q_par.txt"
        envf = self.proj_dir / "q_par.env"
        jobs.write_text("j1|echo 1\nj2|echo 2\n", encoding="utf-8")
        envf.write_text("PAR=9\nQUEUE_STATE=results/_q_par\n", encoding="utf-8")

        # 确认此时 snapshot.json 尚不存在（验证首次登记后零延迟命中 set_par）
        self.assertFalse((self.state_dir / "overview" / "snapshot.json").exists())

        rc, out, err = self._run_cli([
            "worker", "add", "h1", str(self.proj_dir), "q_par.txt", "--project", "pa", "--par", "3",
        ])
        self.assertEqual(rc, 0, msg=f"out={out!r} err={err!r}")
        self.assertIn("已登记", out)
        self.assertIn("par=3", out)
        txt = jobs.read_text(encoding="utf-8")
        self.assertTrue(txt.startswith("# labmon: par=3\n"), msg=txt)
        self.assertEqual(WP.list_par(txt), 3)

        # 登记 JSON 绝不存 par
        regs = self._reg_jsons("h1/queues")
        self.assertEqual(len(regs), 1)
        self.assertNotIn("par", regs[0])

        # 再次 worker add --par 4 覆盖原头部 par=3
        rc2, out2, err2 = self._run_cli([
            "worker", "add", "h1", str(self.proj_dir), "q_par.txt", "--project", "pa", "--par", "4",
        ])
        self.assertEqual(rc2, 0, msg=f"out={out2!r} err={err2!r}")
        self.assertIn("原 par=3", out2)
        self.assertEqual(WP.list_par(jobs.read_text(encoding="utf-8")), 4)

        # 校验写入了 queue_edit(action=par) 审计事件
        rows = RC.records(limit=20)
        par_ev = [r for r in rows if r.get("kind") == "queue_edit" and r.get("action") == "par"]
        self.assertGreaterEqual(len(par_ev), 2)
        self.assertEqual(par_ev[0].get("par"), 4)
        self.assertEqual(par_ev[0].get("old_par"), 3)

    def test_invalid_par_rejected_before_registration(self):
        """非法 --par 在 CLI 与 API 登记前即被拦截，绝不落盘登记 JSON。"""
        jobs = self.proj_dir / "q_bad.txt"
        jobs.write_text("j1|echo 1\n", encoding="utf-8")

        for bad in ("0", "-2", str(WP.PAR_MAX + 1), "abc"):
            rc, _out, err = self._run_cli([
                "worker", "add", "h1", str(self.proj_dir), "q_bad.txt", "--project", "pa", "--par", bad,
            ])
            self.assertEqual(rc, 2, msg=f"bad={bad!r} err={err!r}")

        # 非 add 子命令传 --par
        rc_rm, _o, err_rm = self._run_cli([
            "worker", "rm", "h1", str(self.proj_dir), "q_bad.txt", "--par", "2",
        ])
        self.assertEqual(rc_rm, 2, msg=err_rm)

        # 直接走后端 api.worker 测 0 / bool / 超上限 / 非整数（确保 serve.py 不会吞 0）
        for bad_val in (0, -1, True, WP.PAR_MAX + 1, 1.5, "bad"):
            res = A.worker("add", "h1", [str(self.proj_dir), "q_bad.txt"], project="pa", par=bad_val)
            self.assertTrue(res.get("usage"), msg=f"bad_val={bad_val!r} res={res!r}")

        # 全部被前置拦截，没有产生登记文件
        self.assertEqual(self._reg_jsons("h1/queues"), [])

    def test_window_deadlock_rejected_without_modifying_list(self):
        """缩窄并行数触发窗口死锁时，op_queue_par 拒绝落盘、原清单无损且返回非 0 退出码。"""
        jobs = self.proj_dir / "q_deadlock.txt"
        orig = "# labmon: par=2\nj2|echo 2 # after=j1\nj1|echo 1\n"
        jobs.write_text(orig, encoding="utf-8")

        rc, out, err = self._run_cli([
            "worker", "add", "h1", str(self.proj_dir), "q_deadlock.txt", "--project", "pa", "--par", "1",
        ])
        self.assertEqual(rc, 2, msg=f"out={out!r} err={err!r}")
        self.assertIn("已登记", out)
        self.assertIn("原清单未修改", err)
        self.assertIn("死锁", err)
        # 清单原文保持未修改
        self.assertEqual(jobs.read_text(encoding="utf-8"), orig)
        self.assertEqual(WP.list_par(jobs.read_text(encoding="utf-8")), 2)

    def test_pool_entry_worker_add_with_par(self):
        """共有算力池入口（pool:gpu）worker add --par N：经远端 SSH 登记到 shared 目录并经 op_queue_par 写入清单头。"""
        import subprocess
        jobs = self.proj_dir / "q_pool.txt"
        jobs.write_text("p1|echo 1\np2|echo 2\n", encoding="utf-8")

        def local_sh(_h, cmd, stdin=""):
            r = subprocess.run(["sh", "-c", cmd], input=stdin, capture_output=True, text=True, encoding="utf-8")
            return r.returncode, r.stdout + r.stderr

        def local_ssh_run(_h, cmd, **kw):
            r = subprocess.run(["sh", "-c", cmd], input=kw.get("input"), capture_output=True, text=True, encoding="utf-8")
            return r

        with mock.patch.dict(os.environ, {"LABMON_LAN": "on"}), \
                mock.patch.object(W, "ssh", side_effect=local_sh), \
                mock.patch.object(L, "ssh_run", side_effect=local_ssh_run):
            rc, out, err = self._run_cli([
                "worker", "add", "pool:gpu", str(self.proj_dir), "q_pool.txt", "--project", "pa", "--par", "3",
            ])
        self.assertEqual(rc, 0, msg=f"out={out!r} err={err!r}")
        self.assertIn("par=3", out)
        self.assertEqual(WP.list_par(jobs.read_text(encoding="utf-8")), 3)
        regs = self._reg_jsons("pool:gpu/shared")
        self.assertEqual(len(regs), 1)
        self.assertNotIn("par", regs[0])

    def test_agent_host_worker_add_with_par_uses_op_queue_par(self):
        """出站 Agent 主机：worker_cmd 不传 --par，登记后经 AgentLink.op('queue_par') 调用唯一 op_queue_par。"""
        ag_wh = self.td / "agent_wh"
        _install_local_worker(ag_wh)
        ag_data = self.td / "agent_data"
        ag_proj = ag_data / "projects" / "pa"
        ag_proj.mkdir(parents=True)
        jobs = ag_proj / "q_ag.txt"
        jobs.write_text("a1|echo 1\na2|echo 2\n", encoding="utf-8")

        self.hosts_toml.write_text(
            self.hosts_toml.read_text(encoding="utf-8")
            + '\n[[hosts]]\n'
            + 'id = "ag1"\n'
            + 'label = "出站机 1"\n'
            + 'transport = "agent"\n'
            + f'worker_home = "{ag_wh}"\n'
            + f'data_root = "{ag_data}"\n'
            + f'python = "{sys.executable}"\n',
            encoding="utf-8",
        )

        dispatched: list[tuple[str, dict]] = []

        def fake_dispatch(hid, op, payload, **_kw):
            dispatched.append((op, dict(payload)))
            if op == "worker_cmd":
                # 确认看板侧没有向 worker_cmd 传递 par（保持旧 worker 兼容且不重复执行）
                self.assertNotIn("par", payload.get("opts") or {})
                # 真实落盘登记（调用本地 worker_home/labmon_worker.py）
                import subprocess
                argv = [sys.executable, str(ag_wh / "labmon_worker.py"), payload["sub"], *payload["args"]]
                opts = payload.get("opts") or {}
                if opts.get("project"):
                    argv.extend(["--project", str(opts["project"])])
                argv.extend(["--host", hid])
                r = subprocess.run(argv, capture_output=True, text=True, env={**os.environ, **(payload.get("env") or {})})
                return {"ok": r.returncode == 0, "rc": r.returncode, "out": r.stdout + r.stderr}
            if op == "queue_par":
                res = WOPS.run_op("queue_par", payload, allow_shared=False)
                return {"ok": bool(res.get("ok")), "data": res, "error": res.get("error", "")}
            raise AssertionError(f"unexpected op: {op}")

        with mock.patch.object(AG, "dispatch", side_effect=fake_dispatch):
            rc, out, err = self._run_cli([
                "worker", "add", "ag1", str(ag_proj), "q_ag.txt", "--project", "pa", "--par", "2",
            ])

        self.assertEqual(rc, 0, msg=f"out={out!r} err={err!r}")
        self.assertEqual([op for op, _ in dispatched], ["worker_cmd", "queue_par"])
        self.assertEqual(dispatched[1][1]["par"], 2)
        self.assertEqual(WP.list_par(jobs.read_text(encoding="utf-8")), 2)
        reg_files = list((ag_wh / "hosts" / "ag1" / "queues").glob("*.json"))
        self.assertEqual(len(reg_files), 1)
        self.assertNotIn("par", json.loads(reg_files[0].read_text(encoding="utf-8")))


class WorkerCliDirectParTest(unittest.TestCase):
    """直接调用本机 labmon/worker/cli.py（labmon_worker.py add --par N）的回归测试。"""

    def setUp(self):
        self.td = Path(tempfile.mkdtemp(prefix="labmon-wcli-par-")).resolve()
        self.addCleanup(shutil.rmtree, self.td, True)
        self.wh = self.td / "wh"
        self.wh.mkdir(parents=True)
        self.proj = self.td / "proj"
        self.proj.mkdir(parents=True)
        self.env = mock.patch.dict(os.environ, {"LABMON_HOME": str(self.wh)})
        self.env.start()
        self.addCleanup(self.env.stop)

    def _run_worker_cli(self, argv: list[str]) -> tuple[int, str, str]:
        import subprocess
        src = Path(__file__).resolve().parent.parent / "labmon" / "labmon_worker.py"
        r = subprocess.run(
            [sys.executable, str(src), *argv],
            capture_output=True, text=True, encoding="utf-8",
            env={**os.environ, "LABMON_HOME": str(self.wh)},
        )
        return r.returncode, r.stdout, r.stderr

    def test_direct_worker_add_par_and_deadlock(self):
        jobs = self.proj / "direct.txt"
        envf = self.proj / "direct.env"
        jobs.write_text("a|echo a\nb|echo b\n", encoding="utf-8")
        envf.write_text("PAR=16\n", encoding="utf-8")

        rc, out, err = self._run_worker_cli([
            "add", str(self.proj), "direct.txt", "--host", "h1", "--project", "pa", "--par", "3",
        ])
        self.assertEqual(rc, 0, msg=f"out={out!r} err={err!r}")
        self.assertIn("par=3", out)
        self.assertEqual(WP.list_par(jobs.read_text(encoding="utf-8")), 3)
        regs = [json.loads(p.read_text(encoding="utf-8")) for p in (self.wh / "hosts" / "h1" / "queues").glob("*.json")]
        self.assertEqual(len(regs), 1)
        self.assertNotIn("par", regs[0])

        # 窗口死锁拒绝落盘（独立 QUEUE_STATE 避免与 direct.txt 冲突）
        dl = self.proj / "dl.txt"
        (self.proj / "dl.env").write_text("QUEUE_STATE=results/_dl\n", encoding="utf-8")
        orig = "# labmon: par=2\nb|echo b # after=a\na|echo a\n"
        dl.write_text(orig, encoding="utf-8")
        rc2, out2, err2 = self._run_worker_cli([
            "add", str(self.proj), "dl.txt", "--host", "h1", "--project", "pa", "--par", "1",
        ])
        self.assertEqual(rc2, 2, msg=f"out={out2!r} err={err2!r}")
        self.assertIn("原清单未修改", err2)
        self.assertEqual(dl.read_text(encoding="utf-8"), orig)

        # 非法值与非 add 子命令拦截
        rc3, _, _ = self._run_worker_cli(["add", str(self.proj), "direct.txt", "--host", "h1", "--project", "pa", "--par", "0"])
        self.assertEqual(rc3, 2)
        rc4, _, _ = self._run_worker_cli(["rm", str(self.proj), "direct.txt", "--host", "h1", "--par", "2"])
        self.assertEqual(rc4, 2)


if __name__ == "__main__":
    unittest.main()

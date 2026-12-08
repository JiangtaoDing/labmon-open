"""E1（#690 Q6 / #721）：任务统一注入只读环境变量 $LABMON_PROJ 与 $LABMON_SHARED 离线测试。

覆盖：
1. worker.pure.task_env / apply_task_env（POSIX / Windows 盘符与 UNC / 大小写去重 / 清空外层残留）；
2. 共享盘 worker（Worker.start）真实子进程注入与 .env 引用；
3. 独立/Agent worker（standalone=True）清空外层残留 LABMON_SHARED 且兼容 bash set -u；
4. Windows 环境（LABMON_OS=windows）Worker.start 构造 job_env 大小写规范化；
5. Worker.grant + slot_main 单元放行同步注入；
6. Colab labmon_ephemeral.py 的 run 与 batch --jobs（串行与并行）带/不带 --drive-root 注入。
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("LABMON_NO_NOTIFY", "1")
os.environ.setdefault("LABMON_NO_KEYCHAIN", "1")

from labmon import labmon_ephemeral as LE  # noqa: E402
from labmon.worker import pure as P  # noqa: E402
from labmon.worker import common as WC  # noqa: E402
from labmon.worker import core as WCore  # noqa: E402
from labmon.worker import cli as WCli  # noqa: E402
from labmon.worker import osutil as WOS  # noqa: E402
from labmon.worker import queue as WQ  # noqa: E402


class _FakeSampler:
    """离线测试桩：避免在单元测试中调用 nvidia-smi 或读取真实 /proc。"""

    def gpus(self):
        return []

    def cpu_pct(self):
        return 10.0

    def cpu_count(self):
        return 4.0

    def mem(self):
        return {"used_gb": 1.0, "total_gb": 16.0}

    def storage(self, drive_root, local_paths):
        return []


@contextlib.contextmanager
def _worker_ctx(tmp: Path, *, host: str = "h1", standalone: bool = False, data_root: str | None = None):
    """全程隔离 WC.HOME / WC.DATA_ROOT / WC.LOCAL，避免 reg_lock() 等写入夹具之外。"""
    home = tmp / "labmon_home"
    local = tmp / "local"
    home.mkdir(parents=True, exist_ok=True)
    local.mkdir(parents=True, exist_ok=True)
    dr = data_root if data_root is not None else str(tmp / "shared_root")
    with mock.patch.object(WC, "HOME", str(home)), \
         mock.patch.object(WC, "DATA_ROOT", dr), \
         mock.patch.object(WC, "LOCAL", str(local)):
        w = WCore.Worker(host, standalone=standalone)
        os.makedirs(w.p.dir, exist_ok=True)
        w.info = {"nproc": 4, "gpus": [], "mem": {"limit": 16 * WC.GIB}}
        yield w, dr, str(local)


def _make_queue(tmp: Path, root: Path, *, project: str = "demo", env_text: str = "", jobs_text: str = "") -> dict:
    root.mkdir(parents=True, exist_ok=True)
    st = tmp / "q_state"
    lg = tmp / "q_logs"
    st.mkdir(parents=True, exist_ok=True)
    lg.mkdir(parents=True, exist_ok=True)
    env_file = root / "jobs.env"
    env_file.write_text(
        f"QUEUE_STATE={st}\nQUEUE_LOGS={lg}\n{env_text}",
        encoding="utf-8",
    )
    jobs_file = root / "jobs.txt"
    jobs_file.write_text(jobs_text, encoding="utf-8")
    return {
        "key": f"{root}:jobs.txt",
        "project": project,
        "root": str(root),
        "jobs": "jobs.txt",
        "jobs_path": str(jobs_file),
        "env": str(env_file),
        "state": str(st),
        "logs": str(lg),
        "stop": "term",
        "par": 1,
    }


def _wait_for_file(path: Path, timeout: float = 5.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.is_file() and path.stat().st_size > 0:
            return path.read_text(encoding="utf-8")
        time.sleep(0.05)
    raise AssertionError(f"等待文件超时：{path}")


class TaskEnvPureTest(unittest.TestCase):
    def test_task_env_posix_and_empty_shared(self):
        with tempfile.TemporaryDirectory() as td:
            proj = os.path.join(td, "projects", "demo", ".")
            shared = os.path.join(td, "shared", "")
            got = P.task_env(proj, shared)
            self.assertEqual(got["LABMON_PROJ"], os.path.abspath(proj))
            self.assertEqual(got["LABMON_SHARED"], os.path.abspath(shared))
            got_local = P.task_env(proj, None)
            self.assertEqual(got_local["LABMON_PROJ"], os.path.abspath(proj))
            self.assertEqual(got_local["LABMON_SHARED"], "")
            self.assertEqual(P.task_env(proj, "   ")["LABMON_SHARED"], "")

    def test_task_env_windows_drive_and_unc_on_any_os(self):
        got = P.task_env(r"d:\labmon\projects\demo", r"\\filesrv\lab\shared")
        if os.name == "nt":
            self.assertTrue(got["LABMON_PROJ"].lower().endswith(r"\labmon\projects\demo"))
        else:
            self.assertEqual(got["LABMON_PROJ"], "D:/labmon/projects/demo")
            self.assertEqual(got["LABMON_SHARED"], "//filesrv/lab/shared")

    def test_apply_task_env_overwrites_stale_and_dedupes_case_insensitive(self):
        env = {
            "labmon_shared": "/stale/shared",
            "Labmon_Proj": "/stale/proj",
            "PATH": "/usr/bin",
        }
        P.apply_task_env(env, "/work/proj", None, case_insensitive=True)
        self.assertEqual(env["LABMON_PROJ"], os.path.abspath("/work/proj"))
        self.assertEqual(env["LABMON_SHARED"], "")
        self.assertNotIn("labmon_shared", env)
        self.assertNotIn("Labmon_Proj", env)
        self.assertEqual(env["PATH"], "/usr/bin")


class WorkerTaskEnvTest(unittest.TestCase):
    @unittest.skipUnless(os.name == "posix", "需要 POSIX bash 执行队列命令")
    def test_shared_worker_start_injects_proj_and_shared_for_job_and_dotenv(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            outer_home = tmp / "outer_home"
            outer_home.mkdir()
            shared_root = tmp / "data1"
            proj_root = shared_root / "projects" / "demo"
            out_json = tmp / "out.json"
            q = _make_queue(
                tmp,
                proj_root,
                env_text='FROM_DOTENV_PROJ="$LABMON_PROJ"\nFROM_DOTENV_SHARED="$LABMON_SHARED"\n',
                jobs_text="j_shared | echo ok\n",
            )
            py = sys.executable
            cmd = (
                f'set -u; {py} -c '
                f'"import json, os; open({str(out_json)!r}, \'w\').write(json.dumps('
                f'{{k: os.environ.get(k) for k in (\'LABMON_PROJ\', \'LABMON_SHARED\', '
                f'\'FROM_DOTENV_PROJ\', \'FROM_DOTENV_SHARED\')}}))"'
            )
            job = {"name": "j_shared", "cmd": cmd, "ngpu": 0, "est": {"ram": 0, "vram": 0, "cpus": 1}}
            with mock.patch.object(WC, "HOME", str(outer_home)):
                with _worker_ctx(tmp, standalone=False, data_root=str(shared_root)) as (w, _dr, _local):
                    self.assertIsNone(w.start(q, job, []))
                    data = json.loads(_wait_for_file(out_json))
            self.assertEqual(list(outer_home.iterdir()), [], "HOME 隔离补丁须覆盖整个启动与收尾流程")
            self.assertEqual(data["LABMON_PROJ"], os.path.abspath(str(proj_root)))
            self.assertEqual(data["LABMON_SHARED"], os.path.abspath(str(shared_root)))
            self.assertEqual(data["FROM_DOTENV_PROJ"], os.path.abspath(str(proj_root)))
            self.assertEqual(data["FROM_DOTENV_SHARED"], os.path.abspath(str(shared_root)))

    @unittest.skipUnless(os.name == "posix", "需要 POSIX bash 执行队列命令")
    def test_standalone_worker_start_clears_stale_shared_and_set_u_safe(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            work_root = tmp / "local_work"
            proj_root = work_root / "projects" / "demo"
            out_json = tmp / "out_sa.json"
            q = _make_queue(tmp, proj_root, jobs_text="j_sa | echo ok\n")
            py = sys.executable
            cmd = (
                'set -u; '
                'if [ -n "$LABMON_SHARED" ]; then HAS_SHARED=1; else HAS_SHARED=0; fi; '
                f'HAS_SHARED=$HAS_SHARED {py} -c '
                f'"import json, os; open({str(out_json)!r}, \'w\').write(json.dumps('
                f'{{k: os.environ.get(k) for k in (\'LABMON_PROJ\', \'LABMON_SHARED\', \'HAS_SHARED\')}}))"'
            )
            job = {"name": "j_sa", "cmd": cmd, "ngpu": 0, "est": {"ram": 0, "vram": 0, "cpus": 1}}
            with mock.patch.dict(os.environ, {"LABMON_SHARED": "/stale/should_clear"}), \
                 _worker_ctx(tmp, standalone=True, data_root=str(work_root)) as (w, _dr, _local):
                self.assertIsNone(w.start(q, job, []))
                data = json.loads(_wait_for_file(out_json))
            self.assertEqual(data["LABMON_PROJ"], os.path.abspath(str(proj_root)))
            self.assertEqual(data["LABMON_SHARED"], "")
            self.assertEqual(data["HAS_SHARED"], "0")

    def test_qenv_and_missing_expand_proj_and_shared(self):
        """#721 Codex P1 回归：qenv()/env_of() 与 check_needs()/missing() 同步注入 $LABMON_PROJ 与 $LABMON_SHARED。"""
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            shared_root = tmp / "shared_disk"
            proj_root = shared_root / "projects" / "demo"
            proj_root.mkdir(parents=True)
            (proj_root / "weights.pt").write_bytes(b"w")
            (shared_root / "common.pt").write_bytes(b"c")
            q = _make_queue(
                tmp,
                proj_root,
                env_text='MY_W="$LABMON_PROJ/weights.pt"\nMY_SH="$LABMON_SHARED/common.pt"\n',
            )
            req = {
                "kind": "queue",
                "q": q,
                "project": "demo",
                "name": "j_need",
                "cmd": "python train.py",
                "needs": ["$LABMON_PROJ/weights.pt", "$LABMON_SHARED/common.pt", "$MY_W", "$MY_SH"],
            }
            with _worker_ctx(tmp / "ws", standalone=False, data_root=str(shared_root)) as (w_sh, _dr, _local):
                env_sh = w_sh.qenv(q)
                self.assertEqual(env_sh["LABMON_PROJ"], os.path.abspath(str(proj_root)))
                self.assertEqual(env_sh["LABMON_SHARED"], os.path.abspath(str(shared_root)))
                self.assertEqual(env_sh["MY_W"], os.path.join(os.path.abspath(str(proj_root)), "weights.pt"))
                self.assertEqual(env_sh["MY_SH"], os.path.join(os.path.abspath(str(shared_root)), "common.pt"))
                self.assertIsNone(w_sh.missing(req))

            req_sa = dict(req, needs=["$LABMON_PROJ/weights.pt", "$MY_W"])
            with mock.patch.dict(os.environ, {"LABMON_SHARED": "/stale/qenv"}), \
                 _worker_ctx(tmp / "wl", standalone=True, data_root=str(shared_root)) as (w_sa, _dr, _local):
                env_sa = w_sa.qenv(q)
                self.assertEqual(env_sa["LABMON_PROJ"], os.path.abspath(str(proj_root)))
                self.assertEqual(env_sa["LABMON_SHARED"], "")
                self.assertIsNone(w_sa.missing(req_sa))

    def test_windows_worker_start_injects_case_normalized_task_env(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            proj_root = tmp / "win_proj"
            q = _make_queue(tmp, proj_root, jobs_text="j_win | python train.py\n")
            q["root"] = r"D:\labmon\projects\demo"
            job = {"name": "j_win", "cmd": "python train.py", "ngpu": 0, "est": {"ram": 0, "vram": 0, "cpus": 1}}
            captured: dict = {}

            class _FakeProc:
                pid = 43210
                _handle = None

            def fake_popen(args, **kw):
                captured["env"] = dict(kw["env"])
                return _FakeProc()

            with mock.patch.dict(os.environ, {"labmon_shared": r"Z:\stale", "LABMON_OS": "windows"}), \
                 _worker_ctx(tmp, standalone=True, data_root=r"D:\labmon") as (w, _dr, _local), \
                 mock.patch.object(WOS, "is_windows", return_value=True), \
                 mock.patch.object(WOS, "WinJob", side_effect=OSError("no winjob on posix")), \
                 mock.patch.object(WOS, "job_popen_kwargs", return_value={}), \
                 mock.patch.object(WCore.subprocess, "Popen", side_effect=fake_popen):
                self.assertIsNone(w.start(q, job, []))
            env = captured["env"]
            self.assertEqual(env["LABMON_SHARED"], "")
            self.assertNotIn("labmon_shared", env)
            if os.name == "nt":
                self.assertTrue(env["LABMON_PROJ"].lower().endswith(r"\labmon\projects\demo"))
            else:
                self.assertEqual(env["LABMON_PROJ"], "D:/labmon/projects/demo")

    def test_slot_grant_and_slot_main_inject_task_env(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            slots = tmp / "slots"
            slots.mkdir(parents=True, exist_ok=True)
            shared_root = tmp / "shared"

            req = {"id": "100-1", "key": "slot:100-1", "project": "demo", "name": "s1", "pid": os.getpid(), "ngpu": 0, "est": {"cpus": 1}}
            with mock.patch.object(WC, "SLOTS", str(slots)), \
                 _worker_ctx(tmp / "ws", standalone=False, data_root=str(shared_root)) as (w_shared, dr_s, _local_s):
                w_shared.grant(req, [])
            ok_shared = json.loads((slots / "100-1.ok").read_text(encoding="utf-8"))
            self.assertEqual(ok_shared["shared"], dr_s)

            req2 = dict(req, id="100-2", key="slot:100-2")
            with mock.patch.object(WC, "SLOTS", str(slots)), \
                 _worker_ctx(tmp / "wl", standalone=True, data_root=str(tmp / "local_data")) as (w_local, _dr_l, local_l):
                w_local.grant(req2, [])
            ok_local = json.loads((slots / "100-2.ok").read_text(encoding="utf-8"))
            self.assertEqual(ok_local["shared"], "")

            # 验证 slot_main 消费 .ok 并通过 apply_task_env 写入 os.environ
            seen_env: dict = {}

            def fake_execvp(_prog, _argv):
                seen_env["LABMON_PROJ"] = os.environ.get("LABMON_PROJ")
                seen_env["LABMON_SHARED"] = os.environ.get("LABMON_SHARED")
                raise SystemExit(0)

            orig_read = WC.read

            def fake_read(path, default=""):
                if str(path).endswith(".ok"):
                    return json.dumps({"gpus": [], "accel": "cpu", "cpus": 1, "shared": ""})
                return orig_read(path, default)

            with mock.patch.dict(os.environ, {"LABMON_SHARED": "/stale/slot", "LABMON_PROJ": ""}, clear=False), \
                 mock.patch.object(WC, "HOME", str(tmp / "slot_home")), \
                 mock.patch.object(WC, "SLOTS", str(slots)), \
                 mock.patch.object(WC, "LOCAL", local_l), \
                 mock.patch.object(WC, "read", side_effect=fake_read), \
                 mock.patch.object(WQ, "scratch_dir", return_value=str(tmp / "sc")), \
                 mock.patch.object(WQ, "cache_dir", return_value=str(tmp / "ca")), \
                 mock.patch.object(WOS, "is_windows", return_value=False), \
                 mock.patch.object(WCli.os, "execvp", side_effect=fake_execvp):
                with self.assertRaises(SystemExit):
                    WCli.slot_main(["--host", "h1", "--project", "demo", "--name", "s1", "--", "echo", "ok"])
            self.assertEqual(seen_env["LABMON_PROJ"], os.path.abspath(os.getcwd()))
            self.assertEqual(seen_env["LABMON_SHARED"], "")


class EphemeralTaskEnvTest(unittest.TestCase):
    """#690 C4+C5：Colab 经统一 worker 临时 Agent（labmon_agent.EphemeralAgent）透传 --drive-root → LABMON_SHARED_ROOT，
    由 worker.core.Worker.shared_root() + worker.pure.apply_task_env 唯一入口注入 $LABMON_PROJ / $LABMON_SHARED；
    薄推模式（Notebook track / attach）不再拉起子进程，caps.FEATURE_NEEDS['task_env'] 对推模式返回 False。"""

    def test_ephemeral_agent_worker_with_and_without_drive_root(self):
        from labmon import caps as CP
        from labmon import labmon_agent as LA
        from labmon.worker import core as WCore
        from labmon.worker import pure as WP

        # 能力声明：临时 Agent 支持 task_env，最薄推模式不支持
        ok_ag, _ = CP.supports(CP.caps_of_entry(CP.CAP_PROFILES["colab_agent"].cfg), "task_env")
        ok_push, why_push = CP.supports(CP.caps_of_entry(CP.CAP_PROFILES["colab_ephemeral"].cfg), "task_env")
        self.assertTrue(ok_ag)
        self.assertFalse(ok_push)
        self.assertIn("launch worker", why_push)

        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            drive = tmp / "MyDrive" / "labmon"
            drive.mkdir(parents=True)
            proj_dir = tmp / "work" / "demo"
            proj_dir.mkdir(parents=True)

            # 1) 带 --drive-root：EphemeralAgent._worker_env 透传 LABMON_SHARED_ROOT，Worker.shared_root 返回 Drive 绝对路径
            ag_yes = LA.EphemeralAgent(
                urls=["https://board.example.test"],
                project="demo",
                host_id="colab-env-1",
                token="tok_test",
                worker_dir=str(tmp / "wdir1"),
                drive_root=str(drive),
                root_dir=str(proj_dir),
            )
            wenv_yes = ag_yes._build_worker_env()
            self.assertEqual(wenv_yes.get("LABMON_STANDALONE"), "1")
            self.assertEqual(wenv_yes.get("LABMON_SHARED_ROOT"), os.path.abspath(str(drive)))
            with mock.patch.dict(os.environ, wenv_yes, clear=True):
                w = WCore.Worker(host="colab-env-1", standalone=True)
                self.assertEqual(w.shared_root(), os.path.abspath(str(drive)))
                env_task = WP.task_env(str(proj_dir), w.shared_root())
                self.assertEqual(env_task["LABMON_PROJ"], os.path.abspath(str(proj_dir)))
                self.assertEqual(env_task["LABMON_SHARED"], os.path.abspath(str(drive)))

            # 2) 不带 --drive-root：即使外层残留 LABMON_SHARED 也被 apply_task_env 显式清空为 ""
            ag_no = LA.EphemeralAgent(
                urls=["https://board.example.test"],
                project="demo",
                host_id="colab-env-2",
                token="tok_test",
                worker_dir=str(tmp / "wdir2"),
                drive_root=None,
                root_dir=str(proj_dir),
            )
            wenv_no = ag_no._build_worker_env()
            self.assertNotIn("LABMON_SHARED_ROOT", wenv_no)
            with mock.patch.dict(os.environ, {**wenv_no, "LABMON_SHARED": "/stale/drive"}, clear=True):
                w2 = WCore.Worker(host="colab-env-2", standalone=True)
                self.assertEqual(w2.shared_root(), "")
                sub = dict(os.environ)
                WP.apply_task_env(sub, str(proj_dir), w2.shared_root())
                self.assertEqual(sub["LABMON_PROJ"], os.path.abspath(str(proj_dir)))
                self.assertEqual(sub["LABMON_SHARED"], "")


if __name__ == "__main__":
    unittest.main()

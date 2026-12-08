"""Issue #872 回归测试：测试进程异常中断后的 detached worker/agent 父进程存活守卫与测试清理收口。

全程离线运行在临时目录，不连接任何真实主机或看板服务，覆盖：
1. worker.osutil.parent_guard_from_env / parent_guard_reason 唯一实现与 labmon_agent 薄兜底一致性；
2. 真实 detached labmon_worker.py：父进程强杀后自动优雅退出、LABMON_MAX_LIFE_S 兜底退出、未设置时生产行为零影响；
3. LabmonAgent.run_forever() 在守卫触发后优雅退出；
4. tests/fixtures.py 唯一清理辅助：ps -axww 防超长命令行截断、严格路径边界与 PID 复用防护绝不误杀宿主机真实进程、mkdtemp 自动清理。
"""
from __future__ import annotations

import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import fixtures as FX  # noqa: E402

from labmon import labmon_agent as LA  # noqa: E402
from labmon.worker import osutil as WOS  # noqa: E402


def _wait_until(pred, timeout: float = 10.0, step: float = 0.05) -> bool:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(step)
    return bool(pred())


class ParentGuardUnitTest(unittest.TestCase):
    """验证 worker.osutil 父进程守卫唯一实现与 labmon_agent 薄兜底口径一致。"""

    def test_unset_and_invalid_env_returns_none(self):
        self.assertIsNone(WOS.parent_guard_from_env({}))
        self.assertIsNone(WOS.parent_guard_from_env({"LABMON_PARENT_PID": "", "LABMON_MAX_LIFE_S": ""}))
        self.assertIsNone(WOS.parent_guard_from_env({"LABMON_PARENT_PID": "abc", "LABMON_MAX_LIFE_S": "-5"}))
        self.assertIsNone(WOS.parent_guard_from_env({"LABMON_PARENT_PID": "1", "LABMON_MAX_LIFE_S": "0"}))
        self.assertIsNone(WOS.parent_guard_from_env({"LABMON_PARENT_PID": str(os.getpid()), "LABMON_MAX_LIFE_S": "nan"}))
        self.assertIsNone(WOS.parent_guard_from_env({"LABMON_MAX_LIFE_S": "inf"}))
        self.assertIsNone(WOS.parent_guard_reason(None))

    def test_parent_pid_and_max_life_monotonic_trigger(self):
        g = WOS.parent_guard_from_env({"LABMON_PARENT_PID": "987654", "LABMON_MAX_LIFE_S": "2.5"}, now=100.0)
        self.assertIsNotNone(g)
        self.assertEqual(g["parent_pid"], 987654)
        self.assertEqual(g["deadline"], 102.5)
        # 父进程存活且未到期：不触发
        self.assertIsNone(WOS.parent_guard_reason(g, now=101.0, alive_fn=lambda _p: True))
        # 父进程退出：立即触发
        why_dead = WOS.parent_guard_reason(g, now=101.0, alive_fn=lambda _p: False)
        self.assertIsNotNone(why_dead)
        self.assertIn("987654", why_dead)
        # 父进程存活但单调时钟到期：触发上限退出
        why_life = WOS.parent_guard_reason(g, now=102.5, alive_fn=lambda _p: True)
        self.assertIsNotNone(why_life)
        self.assertIn("2.5s", why_life)

    def test_agent_fallback_matches_osutil_when_standalone(self):
        env = {"LABMON_PARENT_PID": "55555", "LABMON_MAX_LIFE_S": "1.5"}
        with mock.patch.object(LA, "_load_worker_osutil", return_value=None):
            g = LA._parent_guard_from_env(worker_home=None, env=env, now=50.0)
            self.assertEqual(g, {"parent_pid": 55555, "max_life_s": 1.5, "deadline": 51.5})
            with mock.patch.object(LA, "_pid_alive", return_value=True):
                self.assertIsNone(LA._parent_guard_reason(g, worker_home=None, now=51.0))
                why_life = LA._parent_guard_reason(g, worker_home=None, now=51.5)
                self.assertIn("1.5s", why_life or "")
            with mock.patch.object(LA, "_pid_alive", return_value=False):
                why_dead = LA._parent_guard_reason(g, worker_home=None, now=50.5)
                self.assertIn("55555", why_dead or "")


class DetachedWorkerParentGuardTest(unittest.TestCase):
    """端到端验证真实 detached labmon_worker.py 的父进程存活守卫与生产零影响。"""

    def _spawn_detached_worker(self, tmp: Path, host: str, extra_env: dict[str, str]) -> tuple[subprocess.Popen, Path]:
        wh = tmp / "wh"
        FX.copy_worker(wh)
        env = dict(os.environ)
        env.pop("LABMON_PARENT_PID", None)
        env.pop("LABMON_MAX_LIFE_S", None)
        env.update(FX.no_host(tmp))
        env.update({
            "LABMON_HOME": str(wh),
            "LABMON_LOCAL": str(tmp / "local"),
            "LABMON_SLOTS": str(tmp / "slots"),
            "LABMON_DATA_ROOT": str(tmp / "data"),
            "LABMON_STANDALONE": "1",
            "LABMON_NO_KA": "1",
            "LABMON_TICK": "0.3",
            "LABMON_GPUS": "",
            "LABMON_GPU_APPS": "",
        })
        env.update(extra_env)
        p = subprocess.Popen(
            [sys.executable, str(wh / "labmon_worker.py"), "run", "--host", host, "--standalone"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **WOS.daemon_popen_kwargs(),
        )

        def _reap():
            if p.poll() is None:
                try:
                    p.kill()
                    p.wait(timeout=5)
                except OSError:
                    pass

        self.addCleanup(_reap)
        return p, wh / "hosts" / host

    def test_detached_worker_exits_when_parent_killed(self):
        """模拟测试父进程被强杀：带 LABMON_PARENT_PID 启动的 detached worker 自动优雅退出且清理 worker.pid。"""
        tmp = FX.mkdtemp(self, prefix="labmon-guard-parent-", procs=True)
        parent = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(lambda: (parent.kill(), parent.wait(timeout=5)) if parent.poll() is None else None)

        wk, hdir = self._spawn_detached_worker(tmp, "guard-p", {"LABMON_PARENT_PID": str(parent.pid)})
        pid_file = hdir / "worker.pid"
        self.assertTrue(_wait_until(lambda: pid_file.is_file(), timeout=10.0), "worker 未按预期启动并写入 worker.pid")
        self.assertIsNone(wk.poll(), "父进程存活时 worker 不应提前退出")

        # 模拟父进程被 SIGKILL / TerminateProcess 强杀（不走任何 addCleanup）
        parent.kill()
        parent.wait(timeout=5)

        self.assertTrue(_wait_until(lambda: wk.poll() is not None, timeout=8.0), "父进程死亡后 detached worker 未自动退出")
        self.assertEqual(wk.returncode, 0)
        self.assertFalse(pid_file.exists(), "优雅退出后应清理 worker.pid")
        wlog = (hdir / "worker.log").read_text(encoding="utf-8", errors="replace")
        self.assertIn("worker 守卫退出", wlog)

    def test_detached_worker_exits_on_max_life_s(self):
        """验证 LABMON_MAX_LIFE_S 兜底生效：即使父进程仍存活，到期后 detached worker 自动优雅退出。"""
        tmp = FX.mkdtemp(self, prefix="labmon-guard-life-", procs=True)
        wk, hdir = self._spawn_detached_worker(
            tmp, "guard-life",
            {"LABMON_PARENT_PID": str(os.getpid()), "LABMON_MAX_LIFE_S": "0.6"},
        )
        self.assertTrue(_wait_until(lambda: wk.poll() is not None, timeout=8.0), "超过 LABMON_MAX_LIFE_S 后 worker 未退出")
        self.assertEqual(wk.returncode, 0)
        wlog = (hdir / "worker.log").read_text(encoding="utf-8", errors="replace")
        self.assertIn("LABMON_MAX_LIFE_S", wlog)

    def test_detached_worker_unaffected_without_guard_env(self):
        """生产未设置 LABMON_PARENT_PID / LABMON_MAX_LIFE_S 时，worker 行为不受影响、持续正常运行。"""
        tmp = FX.mkdtemp(self, prefix="labmon-guard-none-", procs=True)
        wk, hdir = self._spawn_detached_worker(tmp, "guard-none", {})
        pid_file = hdir / "worker.pid"
        self.assertTrue(_wait_until(lambda: pid_file.is_file(), timeout=10.0), "worker 未按预期启动")
        time.sleep(0.9)
        self.assertIsNone(wk.poll(), "未设置守卫环境变量时 worker 不应自行退出")
        # 正常停掉
        class _P:
            dir = str(hdir)
            stop_req = str(hdir / "stop.req")
            stopped = str(hdir / "stopped")
        WOS.stop_worker_process(_P(), wk.pid)
        self.assertTrue(_wait_until(lambda: wk.poll() is not None, timeout=8.0))


class AgentParentGuardTest(unittest.TestCase):
    """验证 LabmonAgent.run_forever() 复用同一守卫口径并在触发后优雅退出。"""

    def test_agent_run_forever_exits_on_max_life_guard(self):
        tmp = FX.mkdtemp(self, prefix="labmon-agent-guard-")
        ag = LA.LabmonAgent(
            host_id="ag-guard",
            urls=["http://127.0.0.1:1"],
            token="lma_test_only",
            worker_home=str(tmp / "wh"),
            data_root=str(tmp / "data"),
            interval=30.0,
        )
        with mock.patch.dict(os.environ, {"LABMON_MAX_LIFE_S": "0.15"}, clear=False), \
             mock.patch.object(ag, "sync_once", return_value=(True, 200)), \
             mock.patch.object(ag, "_poll_loop", return_value=None):
            t0 = time.monotonic()
            rc = ag.run_forever()
            elapsed = time.monotonic() - t0
        self.assertEqual(rc, 0)
        self.assertLess(elapsed, 3.0, f"Agent 守卫未及时退出：elapsed={elapsed:.2f}s")


class FixturesCleanupHelperTest(unittest.TestCase):
    """验证 tests/fixtures.py 唯一清理辅助：ps -axww 防截断、严格路径边界绝不误伤宿主进程、mkdtemp 自动清理。"""

    def test_path_in_cmdline_strict_boundary(self):
        pref = ("/tmp/labmon-c4-test-abc",)
        # 合法命中
        self.assertTrue(FX.path_in_cmdline("python3 /tmp/labmon-c4-test-abc/labmon_worker.py run", pref))
        self.assertTrue(FX.path_in_cmdline("python3 worker.py --home=/tmp/labmon-c4-test-abc", pref))
        self.assertTrue(FX.path_in_cmdline("python3 '/tmp/labmon-c4-test-abc/a.py'", pref))
        # 前缀碰撞与宿主真实进程绝不误命中
        self.assertFalse(FX.path_in_cmdline("python3 /tmp/labmon-c4-test-abcdef/labmon_worker.py run", pref))
        self.assertFalse(FX.path_in_cmdline("python3 /root/labmon/labmon_worker.py run --host prod-1", pref))
        self.assertFalse(FX.path_in_cmdline("python3 -m labmon wait -c monitor.toml", pref))

    def test_find_tmp_procs_uses_ps_axww_and_protects_host_procs(self):
        tmp = FX.mkdtemp(self, prefix="labmon-ps-ww-")
        # 模拟 worker.pid 被复用为宿主机真实进程的 PID
        wp = tmp / "hosts" / "h1" / "worker.pid"
        wp.parent.mkdir(parents=True, exist_ok=True)
        wp.write_text("44444\n", encoding="utf-8")

        long_pad = "x" * 240
        fake_ps = "\n".join([
            f"  1   1 /sbin/init",
            f"  {os.getpid()}   {os.getpid()} python3 -m unittest {tmp}",
            f"  22222 22222 python3 --pad {long_pad} {tmp}/labmon_worker.py run --host t1",
            f"  33333 33333 python3 {tmp}2/labmon_worker.py run --host t2",
            f"  44444 44444 python3 /root/labmon/labmon_worker.py run --host real-host",
            f"  55555 55555 python3 -m labmon wait -c /home/u/proj/monitor.toml",
        ]) + "\n"
        res = subprocess.CompletedProcess(["ps"], 0, stdout=fake_ps, stderr="")
        with mock.patch.object(FX.os, "name", "posix"), \
             mock.patch.object(FX.subprocess, "run", return_value=res) as m_run:
            found = FX.find_tmp_procs(tmp)

        argv = m_run.call_args.args[0]
        self.assertIn("-axww", argv, f"ps 必须带 -axww 防长命令行截断：{argv}")
        self.assertEqual(found, [(22222, 22222)], f"只应命中本测试目录进程，绝不误伤宿主或前缀碰撞进程：{found}")

    def test_mkdtemp_registers_cleanup(self):
        created: list[Path] = []

        class _Dummy(unittest.TestCase):
            def runTest(self):
                d = FX.mkdtemp(self, prefix="labmon-mkdtemp-check-")
                created.append(d)
                self.assertTrue(d.is_dir())

        tc = _Dummy()
        tc.runTest()
        self.assertEqual(len(created), 1)
        self.assertTrue(created[0].exists())
        tc.doCleanups()
        self.assertFalse(created[0].exists())


if __name__ == "__main__":
    unittest.main()

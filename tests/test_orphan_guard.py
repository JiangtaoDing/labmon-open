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

    def test_agent_delegates_to_single_osutil_implementation(self):
        """labmon_agent 严格复用唯一实现 worker.osutil，无共享模块时安全返回 None，不维护第二份规则。"""
        env = {"LABMON_PARENT_PID": "55555", "LABMON_MAX_LIFE_S": "1.5"}
        g = LA._parent_guard_from_env(worker_home=None, env=env, now=50.0)
        self.assertEqual(g, {"parent_pid": 55555, "max_life_s": 1.5, "deadline": 51.5})
        with mock.patch.object(LA, "_load_worker_osutil", return_value=None):
            self.assertIsNone(LA._parent_guard_from_env(worker_home=None, env=env, now=50.0))
            self.assertIsNone(LA._parent_guard_reason(g, worker_home=None, now=51.5))

    def test_zombie_parent_treated_as_dead(self):
        """POSIX 上处于 Z/X 状态的 zombie 父进程即使 os.kill(pid, 0) 成功，也必须被守卫判定为已退出。"""
        with mock.patch.object(WOS, "is_windows", return_value=False), \
             mock.patch.object(WOS.os, "kill", return_value=None), \
             mock.patch.object(WOS, "is_pid_zombie", return_value=True):
            self.assertTrue(WOS.is_pid_alive(77777))
            self.assertFalse(WOS.is_pid_alive(77777, treat_zombie_dead=True))
            g = WOS.parent_guard_from_env({"LABMON_PARENT_PID": "77777"}, now=10.0)
            why = WOS.parent_guard_reason(g, now=10.0)
            self.assertIn("77777", why or "")

        # 覆盖 /proc/<pid>/stat 解析（含进程名带空格与右括号，及 Z/X/S 态）
        stat_z = "77777 (my ) proc) Z 1 77777 77777 0 -1 4194304\n"
        stat_x = "77777 (my ) proc) X 1 77777 77777 0 -1 4194304\n"
        stat_s = "77777 (my ) proc) S 1 77777 77777 0 -1 4194304\n"
        with mock.patch.object(WOS, "is_windows", return_value=False), \
             mock.patch.object(WOS.os.path, "isdir", return_value=True):
            with mock.patch("builtins.open", mock.mock_open(read_data=stat_z)):
                self.assertTrue(WOS.is_pid_zombie(77777))
            with mock.patch("builtins.open", mock.mock_open(read_data=stat_x)):
                self.assertTrue(WOS.is_pid_zombie(77777))
            with mock.patch("builtins.open", mock.mock_open(read_data=stat_s)):
                self.assertFalse(WOS.is_pid_zombie(77777))

    def test_common_cmdline_shares_osutil_zombie_and_dead_stat_semantics(self):
        """唯一实现回归：common.cmdline 与 osutil.is_pid_zombie / is_dead_proc_stat 严格同源（含 Z/X 态与无 /proc 回退）。"""
        from labmon import worker as WK
        from labmon.worker import common as WC

        self.assertIs(WK.is_pid_zombie, WOS.is_pid_zombie)
        self.assertIs(WK.is_dead_proc_stat, WOS.is_dead_proc_stat)
        self.assertTrue(WOS.is_dead_proc_stat("Z+"))
        self.assertTrue(WOS.is_dead_proc_stat("X"))
        self.assertFalse(WOS.is_dead_proc_stat("S+"))

        # Linux /proc 路径：X 态（终结态）与 Z 态均应使 common.cmdline 返回 None
        stat_x = "88888 (worker) X 1 88888 88888 0 -1 4194304\n"
        with mock.patch.object(WOS, "is_windows", return_value=False), \
             mock.patch.object(WC.os.path, "isdir", return_value=True), \
             mock.patch.object(WOS.os.path, "isdir", return_value=True), \
             mock.patch("builtins.open", mock.mock_open(read_data=stat_x)):
            self.assertIsNone(WC.cmdline(88888))

        # 无 /proc（macOS/BSD）路径：ps 返回 X 态同样返回 None，S 态正常返回命令行
        res_x = subprocess.CompletedProcess(["ps"], 0, stdout="X+ python3 worker.py\n", stderr="")
        res_s = subprocess.CompletedProcess(["ps"], 0, stdout="S+ python3 worker.py\n", stderr="")
        with mock.patch.object(WOS, "is_windows", return_value=False), \
             mock.patch.object(WC.os.path, "isdir", return_value=False):
            with mock.patch.object(WC.subprocess, "run", return_value=res_x):
                self.assertIsNone(WC.cmdline(88888))
            with mock.patch.object(WC.subprocess, "run", return_value=res_s):
                self.assertEqual(WC.cmdline(88888), "python3 worker.py")

    def test_max_life_s_reason_preserves_subsecond_precision(self):
        """P3 回归：LABMON_MAX_LIFE_S=0.15 的提示文案保留 0.15s，不截断成 0.1s。"""
        g = WOS.parent_guard_from_env({"LABMON_MAX_LIFE_S": "0.15"}, now=10.0)
        why = WOS.parent_guard_reason(g, now=10.2)
        self.assertIn("0.15s", why or "")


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

    def test_detached_worker_exits_when_parent_is_unreaped_zombie(self):
        """POSIX 回归：父进程被强杀但尚未被上层 wait() 回收（保持 zombie Z 状态）时，detached worker 也必须立即识别并退出。"""
        if os.name == "nt":
            self.skipTest("POSIX zombie 进程回归测试")
        tmp = FX.mkdtemp(self, prefix="labmon-guard-zombie-", procs=True)
        parent = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        self.addCleanup(lambda: (parent.kill() if parent.poll() is None else None, parent.wait(timeout=5)))

        wk, hdir = self._spawn_detached_worker(tmp, "guard-z", {"LABMON_PARENT_PID": str(parent.pid)})
        pid_file = hdir / "worker.pid"
        self.assertTrue(_wait_until(lambda: pid_file.is_file(), timeout=10.0), "worker 未按预期启动")

        # 故意只 kill 不 wait，使 parent 维持 zombie 状态
        parent.kill()
        self.assertTrue(_wait_until(lambda: WOS.is_pid_zombie(parent.pid), timeout=5.0), "被杀子进程未进入 zombie 态")
        self.assertTrue(_wait_until(lambda: wk.poll() is not None, timeout=8.0), "父进程为未回收 zombie 时 detached worker 未自动退出")
        self.assertEqual(wk.returncode, 0)
        self.assertFalse(pid_file.exists(), "优雅退出后应清理 worker.pid")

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
    """验证 LabmonAgent.run_forever() 复用同一守卫口径并在触发后优雅退出，且严格隔离用户级状态目录。"""

    def test_agent_run_forever_exits_on_max_life_guard(self):
        tmp = FX.mkdtemp(self, prefix="labmon-agent-guard-")
        fake_home = tmp / "home"
        fake_home.mkdir(parents=True, exist_ok=True)
        ag = LA.LabmonAgent(
            host_id="ag-guard",
            urls=["http://127.0.0.1:1"],
            token="lma_test_only",
            worker_home=str(tmp / "wh"),
            data_root=str(tmp / "data"),
            interval=30.0,
        )
        with mock.patch.dict(os.environ, {
            "HOME": str(fake_home),
            "USERPROFILE": str(fake_home),
            "LABMON_MAX_LIFE_S": "0.15",
        }, clear=False), \
             mock.patch.object(ag, "sync_once", return_value=(True, 200)), \
             mock.patch.object(ag, "_poll_loop", return_value=None):
            self.assertTrue(Path(LA._agent_state_dir()).resolve().is_relative_to(fake_home.resolve()))
            t0 = time.monotonic()
            rc = ag.run_forever()
            elapsed = time.monotonic() - t0
            self.assertFalse(os.path.exists(LA._pid_file_path("ag-guard")))
        self.assertEqual(rc, 0)
        self.assertLess(elapsed, 3.0, f"Agent 守卫未及时退出：elapsed={elapsed:.2f}s")

    def test_agent_run_forever_rebuilds_guard_after_bundle_ready(self):
        """单文件 Agent 启动时若共享 osutil 尚未就绪，首轮 sync_once 拉取就绪后应以最初启动时刻补建守卫并优雅退出。"""
        tmp = FX.mkdtemp(self, prefix="labmon-agent-late-guard-")
        fake_home = tmp / "home"
        fake_home.mkdir(parents=True, exist_ok=True)
        ag = LA.LabmonAgent(
            host_id="ag-late-guard",
            urls=["http://127.0.0.1:1"],
            token="lma_test_only",
            worker_home=str(tmp / "wh"),
            data_root=str(tmp / "data"),
            interval=30.0,
        )
        ready = {"on": False}

        def fake_load(_wh=None):
            return WOS if ready["on"] else None

        def fake_sync():
            time.sleep(0.16)
            ready["on"] = True
            return True, 200

        with mock.patch.dict(os.environ, {
            "HOME": str(fake_home),
            "USERPROFILE": str(fake_home),
            "LABMON_MAX_LIFE_S": "0.15",
        }, clear=False), \
             mock.patch.object(LA, "_load_worker_osutil", side_effect=fake_load), \
             mock.patch.object(ag, "sync_once", side_effect=fake_sync), \
             mock.patch.object(ag, "_poll_loop", return_value=None):
            t0 = time.monotonic()
            rc = ag.run_forever()
            elapsed = time.monotonic() - t0
        self.assertEqual(rc, 0)
        self.assertLess(elapsed, 2.0, f"共享模块就绪后未以启动时刻补建守卫及时退出：elapsed={elapsed:.2f}s")

    def test_ephemeral_agent_rebuilds_guard_after_worker_bundle_ready(self):
        """临时 Agent 启动时若共享 osutil 尚未就绪，start_local_worker 就绪后应以最初启动时刻补建守卫并走 _shutdown 收尾。"""
        tmp = FX.mkdtemp(self, prefix="labmon-eph-late-guard-")
        ag = LA.EphemeralAgent(
            urls=["http://127.0.0.1:1"],
            project="proj-a",
            host_id="eph-late-guard",
            token="tok_test_only",
            worker_dir=str(tmp / "wdir"),
            interval=30.0,
        )
        ready = {"on": False}
        shutdown_called = []

        def fake_load(_wh=None):
            return WOS if ready["on"] else None

        def fake_start():
            time.sleep(0.16)
            ready["on"] = True

        with mock.patch.dict(os.environ, {"LABMON_MAX_LIFE_S": "0.15"}, clear=False), \
             mock.patch.object(LA, "_load_worker_osutil", side_effect=fake_load), \
             mock.patch.object(ag, "register", return_value=None), \
             mock.patch.object(ag, "start_local_worker", side_effect=fake_start), \
             mock.patch.object(ag, "sync_once", return_value=(True, 200)), \
             mock.patch.object(ag, "_poll_loop", return_value=None), \
             mock.patch.object(ag, "_check_lifecycle", return_value=False), \
             mock.patch.object(ag, "_shutdown", side_effect=lambda **kw: shutdown_called.append(kw)):
            t0 = time.monotonic()
            rc = ag.run_ephemeral()
            elapsed = time.monotonic() - t0
        self.assertEqual(rc, 0)
        self.assertLess(elapsed, 2.0, f"临时 Agent 共享模块就绪后未补建守卫及时退出：elapsed={elapsed:.2f}s")
        self.assertEqual(len(shutdown_called), 1)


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

    def test_sigterm_handler_runs_cleanup_and_stops_suite(self):
        """收到 SIGTERM 时既执行当前用例 addCleanup，又置 result.shouldStop=True 阻止后续用例继续执行。"""
        import signal as _sig
        import unittest.signals as _usig
        import weakref

        events: list[str] = []

        class _Pair(unittest.TestCase):
            def test_first(self):
                self.addCleanup(events.append, "cleanup1")
                events.append("run1")
                FX._on_sigterm(getattr(_sig, "SIGTERM", 15), None)

            def test_second(self):
                events.append("run2")

        suite = unittest.TestSuite([_Pair("test_first"), _Pair("test_second")])
        res = unittest.TestResult()
        # 隔离 _usig._results，避免把外层正在运行的真实 TextTestRunner 的 TestResult 一并 stop 掉
        isolated_results: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
        with mock.patch.object(_usig, "_results", isolated_results):
            _usig.registerResult(res)
            suite.run(res)
        self.assertEqual(events, ["run1", "cleanup1"], f"SIGTERM 后必须执行清理且停止后续用例：{events}")
        self.assertTrue(res.shouldStop, "SIGTERM 后 TestResult.shouldStop 必须置为 True")


if __name__ == "__main__":
    unittest.main()

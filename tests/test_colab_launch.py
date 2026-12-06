"""本机 Colab 启动链命令 labmon colab launch / keepalive / stop（#675）：经短 colab exec 脱离启动、核对上线、低频保活与收尾。

远端 kernel 用本机 python 充当（stdin 源码原样在新解释器里跑），看板是真实临时看板（FX.board），colab CLI 打桩。
"""
from __future__ import annotations

import ast
import io
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import fixtures as FX  # noqa: E402

from labmon import __main__ as CLI  # noqa: E402
from labmon import client  # noqa: E402
from labmon import colab_launch as CL  # noqa: E402
from labmon import colab_relay as CR  # noqa: E402
from labmon import ephemeral as EP  # noqa: E402
from labmon import labmon_ephemeral as LE  # noqa: E402
from labmon import projects as PJ  # noqa: E402


def _kernel(calls: list, *, fail=None):
    """本机 python 充当远端 kernel：记下每次 colab 调用（argv、stdin），stop 只记不跑；fail(argv, stdin) 为真时这次返回失败。"""
    def run(argv, timeout, stdin_text=None):
        argv = list(argv)
        calls.append((argv, stdin_text))
        if fail is not None and fail(argv, stdin_text):
            return 1, "", "WebSocketConnectionClosedException"
        if "stop" in argv:
            return 0, "stopped", ""
        r = subprocess.run([sys.executable, "-I", "-"], input=stdin_text, capture_output=True, text=True, timeout=timeout)
        return r.returncode, r.stdout, r.stderr
    return run


def _entry(stdin_text: str | None) -> str | None:
    """这次 exec 调的远端入口（build_remote_py_source 末行 `_labmon_relay(<源码>, '<入口>', '<参数 JSON>')`）。"""
    for e in CR._REMOTE_ENTRIES:
        if stdin_text and f"\", '{e}', '" in stdin_text:
            return e
    return None


def _args_part(stdin_text: str) -> str:
    """这次 exec 送去的参数 JSON（不含源码）。"""
    return stdin_text.rsplit("', '", 1)[-1]


def _wait_dead(pid: int, timeout: float = 15.0) -> None:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if not LE._is_target_alive(pid, None):
            return
        time.sleep(0.1)


class TestRemoteEntries(unittest.TestCase):
    def test_launch_entries_are_labmon_ephemeral_code_py38_and_per_entry(self):
        """远端只送 labmon_ephemeral 里现成的 launch_detached / launch_check（按入口收齐），能在 3.8 上解析；relay 入口不被带上。"""
        for e in ("launch_detached", "launch_check"):
            src = CR.remote_source((e,))
            ast.parse(src, feature_version=(3, 8))
            self.assertIn(f"def {e}(", src)
            self.assertNotIn("def relay_probe(", src)
        self.assertIn("def _read_log_chunk(", CR.remote_source(("launch_check",)))
        self.assertNotIn("def launch_detached(", CR.build_remote_py_source("relay_probe", {}))
        launch_code = Path(CL.__file__).read_text(encoding="utf-8")
        for dup in ("start_new_session", "/proc/", "Popen"):
            self.assertNotIn(dup, launch_code, f"colab_launch.py 不应再写一份 {dup} 相关实现")

    def test_detached_child_survives_kernel_and_check_reads_marker_incrementally(self):
        with tempfile.TemporaryDirectory() as td:
            log = str(Path(td) / "l.log")
            calls: list = []
            run = _kernel(calls)
            code = f"import sys,time; print('hello'); sys.stderr.write('x {LE.ONLINE_MARK} y\\n'); sys.stderr.flush(); time.sleep(2)"
            res = CR.exec_remote(run, "colab", "launch_detached", {"argv": [sys.executable, "-c", code], "log": log, "env": {"K_X": "1"}})
            self.assertNotIn("error", res)
            pid = res["pid"]
            time.sleep(0.6)
            c1 = CR.exec_remote(run, "colab", "launch_check", {"pid": pid, "starttime": res["starttime"], "log": log, "tail": True})
            self.assertTrue(c1["alive"])                      # kernel 那次 exec 已结束，子进程还在
            self.assertTrue(c1["online"])
            self.assertIn("hello", c1["tail"])
            c2 = CR.exec_remote(run, "colab", "launch_check", {"pid": pid, "starttime": res["starttime"], "log": log,
                                                               "inode": c1["inode"], "offset": c1["offset"]})
            self.assertFalse(c2["online"])                    # 增量读：标记只认一次
            _wait_dead(pid)
            self.assertFalse(CR.exec_remote(run, "colab", "launch_check", {"pid": pid, "starttime": res["starttime"]})["alive"])
            bad = CR.exec_remote(run, "colab", "launch_detached", {"argv": ["run"], "log": log, "client_path": str(Path(td) / "none.py")})
            self.assertIn("远端没有 labmon 客户端", bad["error"])


    def test_online_mark_survives_big_log_and_split_between_checks(self):
        """审查 P2：标记之后又写了超过 1 MiB 也认得出（不截头丢标记）；标记恰好被两次核对切开也认得出。"""
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "l.log"
            mark = LE.ONLINE_MARK.encode("ascii")
            log.write_bytes(b"start\n" + b"[labmon-ephemeral] " + mark + b" ok\n" + b"x" * (3 * 1024 * 1024) + b"\n")
            run = _kernel([])
            c = CR.exec_remote(run, "colab", "launch_check", {"pid": os.getpid(), "log": str(log), "tail": True})
            self.assertTrue(c["online"])
            self.assertLessEqual(len(c["tail"]), LE.LAUNCH_TAIL_BYTES + 200)
            log.write_bytes(b"a" * 70000 + mark[:5])
            c1 = CR.exec_remote(run, "colab", "launch_check", {"pid": os.getpid(), "log": str(log)})
            self.assertFalse(c1["online"])
            with open(log, "ab") as fh:
                fh.write(mark[5:] + b" ok\n")
            c2 = CR.exec_remote(run, "colab", "launch_check", {"pid": os.getpid(), "log": str(log), "inode": c1["inode"], "offset": c1["offset"]})
            self.assertTrue(c2["online"])

    def test_split_matches_parser_for_every_valued_option(self):
        """审查 P2：launch 自己的每个带值选项（含 --server、--session 别名）后面的值都不会被当成远端子命令。"""
        for opt in ("-s", "--session", "--server", "--colab-config", "--colab-bin", "--client", "--log", "--cwd", "--wait"):
            self.assertEqual(CL.split_launch_argv([opt, "run", "run", "--project", "p"]), ([opt, "run"], "run", ["--project", "p"]), opt)
        self.assertEqual(CL.split_launch_argv(["--server=run", "batch", "x"]), (["--server=run"], "batch", ["x"]))


class LaunchBoardBase(unittest.TestCase):
    def setUp(self):
        td = tempfile.TemporaryDirectory()
        self.addCleanup(td.cleanup)
        self.td = Path(td.name)
        env = mock.patch.dict(os.environ, {"LABMON_STATE": td.name, "LABMON_HOSTS": str(self.td / "hosts.toml"),
                                           "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1", "LABMON_LAN": "off"})
        env.start()
        self.addCleanup(env.stop)
        self.srv = FX.board(self, scopes=("read", "project"), name="boss", role="admin")
        PJ.put_config("proj-a", 'id = "proj-a"\ntitle = "项目"\n', {}, None, owner="boss")
        self.srv.sync()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.token = os.environ["LABMON_TOKEN"]
        self.sync = mock.MagicMock(return_value=0)
        for p in (mock.patch.object(EP, "MIN_PUSH_GAP_S", 0.0), mock.patch.object(EP, "find_colab_bin", return_value="colab"),
                  mock.patch.object(EP, "sync_colab_usage", self.sync), mock.patch.object(LE, "LAUNCH_DIR", str(self.td / "remote")),
                  mock.patch.object(CL, "FIRST_CHECK_S", 0.5), mock.patch.object(CL, "CHECK_EVERY_S", 0.5)):
            p.start()
            self.addCleanup(p.stop)

    def _launch(self, args: list[str], runner) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = CL.launch_cli(args, runner=runner)
        return rc, out.getvalue(), err.getvalue()


class TestLaunchEndToEnd(LaunchBoardBase):
    def test_launch_run_goes_online_then_keepalive_stops_when_job_ends(self):
        calls: list = []
        run = _kernel(calls)
        with mock.patch.dict(os.environ, {"LABMON_URL": self.url}):
            rc, out, err = self._launch(["-s", "s1", "--colab-config", "/tmp/c.json", "--wait", "20", "run", "--project", "proj-a",
                                         "--host-id", "colab-l1", "--job", "j1", "--interval", "5",
                                         "--", sys.executable, "-c", "import time; print('PROGRESS 1/2'); time.sleep(4)"], run)
        self.assertEqual(rc, 0, err)
        self.assertIn("colab-l1 已在看板上线", out)
        self.assertIn("labmon colab keepalive --colab-config /tmp/c.json -s s1 --pid", out)
        self.assertIn("labmon wait --project proj-a --job j1", out)
        self.sync.assert_called_once()
        rec = EP.load_json(EP._file("colab-l1"), None)
        self.assertEqual((rec["state"], rec["project"], rec["jobs"][0]["id"]), ("online", "proj-a", "j1"))
        # 只走短 exec：每次都带 --timeout、--config 在 exec 前、-s 在 exec 后；令牌不进命令行，只在启动那次的 stdin 里给子进程
        for argv, stdin in calls:
            self.assertEqual(argv[:4], ["colab", "--config", "/tmp/c.json", "exec"])
            self.assertEqual(argv[4:6], ["-s", "s1"])
            self.assertIn("--timeout", argv)
            self.assertNotIn(self.token, " ".join(argv))
        entries = [_entry(s) for _, s in calls]
        self.assertEqual(entries[0], "launch_detached")
        self.assertTrue(all(e == "launch_check" for e in entries[1:]))
        self.assertIn('"client_z"', _args_part(calls[0][1]))
        self.assertTrue(all(self.token not in s for _, s in calls[1:]))
        self.assertTrue((self.td / "remote" / "labmon_ephemeral.py").read_bytes() == Path(LE.__file__).read_bytes())
        log = next(self.td.joinpath("remote").glob("colab-l1-*.log")).read_text(encoding="utf-8")
        self.assertEqual(log.count(LE.ONLINE_MARK), 1)
        self.assertNotIn(self.token, log)

        pid = int(out.split("远端 PID ")[1].split("，")[0])
        kcalls: list = []
        with mock.patch.object(CL, "MIN_KEEPALIVE_S", 0.2), redirect_stdout(io.StringIO()) as kout:
            krc = CL.keepalive_cli(pid=pid, project="proj-a", host_id="colab-l1", every=0.5, colab_config="/tmp/c.json",
                                   server="s1", runner=_kernel(kcalls))
        self.assertEqual(krc, 0)
        self.assertIn("已退出，停止保活", kout.getvalue())
        self.assertGreaterEqual(len(kcalls), 2)
        self.assertTrue(all(_entry(s) == "launch_check" for _, s in kcalls))
        rec = EP.load_json(EP._file("colab-l1"), None)
        self.assertEqual(rec["jobs"][0]["status"], "done")

    def test_bad_token_never_online_reports_tail_and_stop_hint(self):
        with mock.patch.dict(os.environ, {"LABMON_URL": self.url, "LABMON_TOKEN": "lmt_bad"}):
            rc, out, err = self._launch(["-s", "s2", "--wait", "3", "run", "--project", "proj-a", "--host-id", "colab-bad",
                                         "--job", "j1", "--", sys.executable, "-c", "import time; time.sleep(8)"], _kernel([]))
        self.assertEqual(rc, 3)
        self.assertIn("还没在看板上线", err)
        self.assertIn("远端进程还在跑", err)
        self.assertIn("上报被拒", err)                       # 远端日志末尾带回来了
        self.assertIn("止损：labmon colab stop -s s2", err)
        self.assertNotIn("lmt_bad", err + out)
        self.sync.assert_not_called()

    def test_remote_exit_before_online_fails_fast(self):
        with mock.patch.dict(os.environ, {"LABMON_URL": "http://127.0.0.1:9"}):
            t0 = time.monotonic()
            rc, _, err = self._launch(["--wait", "60", "run", "--project", "proj-a", "--host-id", "colab-x", "--job", "j1",
                                       "--", sys.executable, "-c", "raise SystemExit(0)"], _kernel([]))
        self.assertEqual(rc, 3)
        self.assertIn("远端 labmon 进程已退出", err)
        self.assertIn("labmon colab stop", err)
        self.assertLess(time.monotonic() - t0, 45)

    def test_spawn_exec_failure_reports_stop_hint(self):
        calls: list = []
        with mock.patch.dict(os.environ, {"LABMON_URL": self.url}):
            rc, _, err = self._launch(["-s", "s3", "run", "--project", "proj-a", "--host-id", "colab-y", "--job", "j1", "--", "true"],
                                      _kernel(calls, fail=lambda a, s: True))
        self.assertEqual(rc, 3)
        self.assertIn("远端启动没成", err)
        self.assertIn("wss://", err)
        self.assertIn("labmon colab stop -s s3", err)
        self.assertEqual(len(calls), 1)

    def test_bare_launch_detaches_without_token_or_client_and_points_to_relay(self):
        calls: list = []
        rc, out, _ = self._launch(["-s", "s4", "--log", str(self.td / "bare.log"), "--", sys.executable, "-c",
                                   "import time; time.sleep(1)"], _kernel(calls))
        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1)
        self.assertNotIn(self.token, calls[0][1])
        self.assertEqual(_entry(calls[0][1]), "launch_detached")
        self.assertNotIn('"client_z"', _args_part(calls[0][1]))
        self.assertIn("labmon colab relay -s s4 --pid", out)

    def test_local_validation_before_touching_colab(self):
        calls: list = []
        run = _kernel(calls)
        with redirect_stderr(io.StringIO()):
            for bad in (["run", "--project", "p", "--job", "j", "--", "true"],                 # 没写 --host-id
                        ["run", "--project", "p", "--host-id", "h", "--job", "j"],              # run 没命令
                        ["batch", "--project", "p", "--host-id", "h"],                          # batch 没写 --jobs
                        ["batch", "--project", "p", "--host-id", "h", "--task", "a::true"],     # 已删除的旧 --task
                        ["batch", "--project", "p", "--host-id", "h", "--tasks-file", "t.json"],  # 已删除的旧 --tasks-file
                        ["batch", "--project", "p", "--host-id", "h", "--jobs", "j.txt", "--par", "0"],
                        ["run", "--project", "p", "--host-id", "h", "--job", "j", "--bogus", "--", "true"],
                        []):
                with self.assertRaises(SystemExit):
                    CL.launch_cli(bad, runner=run)
        with mock.patch.dict(os.environ, {"LABMON_TOKEN": "", "LABMON_URL": self.url}):
            rc, _, err = self._launch(["run", "--project", "p", "--host-id", "h", "--job", "j", "--", "true"], run)
        self.assertEqual(rc, 2)
        self.assertIn("LABMON_TOKEN", err)
        self.assertEqual(calls, [])

    def test_launch_batch_jobs_pushes_worker_pure_and_runs_unified_list(self):
        """#706：labmon colab launch ... batch --jobs 清单.txt 下发 worker/pure.py 并在远端复用同一套清单语法与 # labmon: par=2。"""
        jf = self.td / "jobs.txt"
        py = sys.executable.replace("\\", "/")
        jf.write_text(
            "# labmon: par=2\n"
            f"j1 | {py} -c \"import time; print('PROGRESS 1/2', flush=True); time.sleep(2.5)\"  # est_min=10\n"
            f"j2 | {py} -c \"import time; print('PROGRESS 1/1', flush=True); time.sleep(2.5)\"  # est_min=15\n",
            encoding="utf-8",
        )
        calls: list = []
        run = _kernel(calls)
        with mock.patch.dict(os.environ, {"LABMON_URL": self.url}):
            rc, out, err = self._launch(
                ["-s", "sb", "--wait", "20", "batch", "--project", "proj-a", "--host-id", "colab-b1",
                 "--jobs", str(jf), "--interval", "5"],
                run,
            )
        self.assertEqual(rc, 0, err)
        self.assertIn("colab-b1 已在看板上线", out)
        self.assertIn('"pure_z"', _args_part(calls[0][1]))
        remote_pure = self.td / "remote" / "worker" / "pure.py"
        local_pure = Path(LE.__file__).resolve().parent / "worker" / "pure.py"
        self.assertTrue(remote_pure.is_file(), "远端应同步写入 worker/pure.py")
        self.assertEqual(remote_pure.read_bytes(), local_pure.read_bytes())
        rec = EP.load_json(EP._file("colab-b1"), None)
        self.assertEqual(rec["par"], 2)
        self.assertEqual(sorted(j["id"] for j in rec["jobs"]), ["j1", "j2"])
        pid = int(out.split("远端 PID ")[1].split("，")[0])
        _wait_dead(pid)

    def test_url_falls_back_to_labmon_url_info(self):
        calls: list = []
        with mock.patch.dict(os.environ, {"LABMON_URL": ""}), \
                mock.patch.object(client, "url_info", return_value={"labmon_url": "https://edge.example.com"}) as m, \
                mock.patch.object(CR, "exec_remote", side_effect=CR.ProbeError("x")) as ex:
            rc, _, _ = self._launch(["run", "--project", "proj-a", "--host-id", "h", "--job", "j", "--", "true"], _kernel(calls))
        self.assertEqual(rc, 3)
        m.assert_called_once_with("proj-a")
        self.assertEqual(ex.call_args.args[3]["env"]["LABMON_URL"], "https://edge.example.com")
        with mock.patch.dict(os.environ, {"LABMON_URL": ""}), mock.patch.object(client, "url_info", return_value={"labmon_url": ""}):
            rc, _, err = self._launch(["run", "--project", "proj-a", "--host-id", "h", "--job", "j", "--", "true"], _kernel(calls))
        self.assertEqual(rc, 2)
        self.assertIn("labmon colab relay", err)


class TestKeepaliveAndStop(unittest.TestCase):
    def setUp(self):
        p = mock.patch.object(EP, "find_colab_bin", return_value="colab")
        p.start()
        self.addCleanup(p.stop)

    def _ka(self, results, **kw):
        it = iter(results)
        sleeps: list = []

        def fake_exec(runner, exe, entry, args, **k):
            self.assertEqual(entry, "launch_check")
            r = next(it)
            if isinstance(r, Exception):
                raise r
            return r

        with mock.patch.object(CR, "exec_remote", side_effect=fake_exec), redirect_stdout(io.StringIO()) as o, redirect_stderr(io.StringIO()) as e:
            rc = CL.keepalive_cli(pid=42, sleep=sleeps.append, **kw)
        return rc, sleeps, o.getvalue() + e.getvalue()

    def test_interval_floor_and_exit_when_process_ends(self):
        rc, sleeps, _ = self._ka([{"alive": True, "starttime": 7}, {"alive": True}, {"alive": False}], every=5)
        self.assertEqual(rc, 0)
        self.assertEqual(sleeps, [CL.MIN_KEEPALIVE_S, CL.MIN_KEEPALIVE_S])

    def test_pid_not_running_at_start(self):
        rc, sleeps, out = self._ka([{"alive": False}])
        self.assertEqual(rc, 2)
        self.assertIn("不在跑", out)

    def test_unreachable_after_release_is_normal_end(self):
        err = CR.ProbeError("no runtime")
        with mock.patch.object(CL, "board_host_state", return_value="released") as m:
            rc, _, out = self._ka([{"alive": True}, err, err, err], project="proj-a", host_id="colab-1")
        self.assertEqual(rc, 0)
        m.assert_called_once_with("proj-a", "colab-1")
        self.assertIn("已释放", out)
        with mock.patch.object(CL, "board_host_state", return_value="down"):
            rc, _, out = self._ka([{"alive": True}, err, {"alive": True}, err, err, err], project="proj-a", host_id="colab-1", server="s9")
        self.assertEqual(rc, 3)
        self.assertIn("labmon colab stop -s s9", out)

    def test_board_host_state_reads_status_snapshot(self):
        snap = {"hosts": [{"id": "c1", "ephemeral": True, "ok": False, "released": True}, {"id": "c2", "ephemeral": True, "ok": True}]}
        with mock.patch.object(client, "call", return_value={"rc": 0, "data": snap}) as m:
            self.assertEqual(CL.board_host_state("p", "c1"), "released")
            self.assertEqual(CL.board_host_state("p", "c2"), "online")
            self.assertIsNone(CL.board_host_state("p", "c3"))
        self.assertEqual(m.call_args.args[:2], ("GET", "/api/project/p/status"))
        self.assertIsNone(CL.board_host_state(None, "c1"))
        with mock.patch.object(client, "call", side_effect=client.Unreachable("x")):
            self.assertIsNone(CL.board_host_state("p", "c1"))

    def test_stop_runs_colab_stop_then_syncs_after_stop(self):
        calls: list = []
        with mock.patch.object(EP, "sync_colab_usage", return_value=0) as sync, redirect_stdout(io.StringIO()):
            rc = CL.stop_cli(colab_config="/tmp/c.json", server="s1", runner=_kernel(calls))
        self.assertEqual(rc, 0)
        self.assertEqual(calls[0][0], ["colab", "--config", "/tmp/c.json", "stop", "-s", "s1"])
        sync.assert_called_once_with(colab_bin="colab", after_stop=True)
        with mock.patch.object(EP, "sync_colab_usage", return_value=0), redirect_stderr(io.StringIO()) as e:
            rc = CL.stop_cli(runner=_kernel([], fail=lambda a, s: True))
        self.assertEqual(rc, 3)
        self.assertIn("colab stop 返回 1", e.getvalue())

    def test_cli_dispatch(self):
        with mock.patch.object(CL, "keepalive_cli", return_value=0) as m:
            self.assertEqual(CLI.main(["colab", "keepalive", "--pid", "5", "-s", "s1", "--project", "p", "--host-id", "h", "--every", "120"]), 0)
        self.assertEqual((m.call_args.kwargs["pid"], m.call_args.kwargs["server"], m.call_args.kwargs["every"]), (5, "s1", 120.0))
        with mock.patch.object(CL, "stop_cli", return_value=0) as m:
            self.assertEqual(CLI.main(["colab", "stop", "--colab-config", "/c.json"]), 0)
        self.assertEqual(m.call_args.kwargs["colab_config"], "/c.json")
        with mock.patch.object(CL, "launch_cli", return_value=0) as m:
            self.assertEqual(CLI.main(["colab", "launch", "-s", "run", "run", "--project", "p", "--help"]), 0)
        self.assertEqual(m.call_args.args[0], ["-s", "run", "run", "--project", "p", "--help"])   # 子命令后的 --help 交给远端解析器
        self.assertEqual(CL.split_launch_argv(["-s", "run", "run", "--project", "p"]), (["-s", "run"], "run", ["--project", "p"]))
        self.assertEqual(CL.split_launch_argv(["--wait", "9", "--", "python", "run"]), (["--wait", "9"], None, ["python", "run"]))


class TestSyncAfterStopHint(unittest.TestCase):
    def test_after_stop_hint_says_stop_not_attach(self):
        proc = subprocess.CompletedProcess(["colab", "usage"], 0, stdout="Current balance: 10 CU\nUsage rate: 1.5 CU/hr\nActive assignments: 2\n", stderr="")
        for after_stop, want, unwanted in ((True, "逐个执行 labmon colab stop", "attach"), (False, "labmon colab launch [-s <会话>] attach", "逐个")):
            with mock.patch.object(EP, "find_colab_bin", return_value="colab"), mock.patch.object(EP.subprocess, "run", return_value=proc), \
                    mock.patch.object(client, "call", return_value={"ok": True, "online_count": 1}), redirect_stdout(io.StringIO()) as o:
                self.assertEqual(EP.sync_colab_usage(after_stop=after_stop), 0)
            self.assertIn(want, o.getvalue())
            self.assertNotIn(unwanted, o.getvalue())


if __name__ == "__main__":
    unittest.main()

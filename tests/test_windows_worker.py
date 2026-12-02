"""Issue #403 原生 Windows Worker 跨平台 OS 适配层与计划任务脚本离线单测。

在 macOS / Linux CI 环境下通过 mock `LABMON_OS=windows` / `os.name == "nt"` 与 Win32 ctypes / subprocess 桩
全面覆盖：跨平台文件锁、Win32 Job Object 进程树与 detach、后台 --daemon 与 stop.req 协同退出、
纯 Python .env 解析、PowerShell / cmd 命令包装、Win32 资源与进程采集、路径归一化、保活旁路与 PS1 安全配置。

    LABMON_NO_NOTIFY=1 LABMON_NO_KEYCHAIN=1 LABMON_LAN=off python3.11 -m unittest tests.test_windows_worker -v
"""
from __future__ import annotations

import ast
import contextlib
import ctypes
import json
import os
import re
import shutil
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixtures as FX  # noqa: E402
from labmon import worker as W  # noqa: E402
from labmon.worker import osutil as OS  # noqa: E402
from labmon.worker import pure as P  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent


@contextlib.contextmanager
def _iso_win_worker(td, extra_env=None):
    """隔离 worker 路径到临时目录并开启 Windows 模式（屏蔽真实 /proc 与宿主状态）。"""
    d = Path(td).resolve()
    env = FX.no_host(d)
    home = str(d / "labmon")
    work = str(d / "work")
    local = str(d / "local")
    slots = str(d / "local" / "slots")
    patch_env = {**env, "LABMON_OS": "windows", "LABMON_HOME": home, "LABMON_DATA_ROOT": work, "LABMON_LOCAL": local}
    if extra_env:
        patch_env.update(extra_env)
    with mock.patch.dict(os.environ, patch_env, clear=False), \
            mock.patch.object(W, "HOME", home), \
            mock.patch.object(W, "DATA_ROOT", work), \
            mock.patch.object(W, "LOCAL", local), \
            mock.patch.object(W, "SLOTS", slots), \
            mock.patch.object(W, "PROC", env["LABMON_PROC"]), \
            mock.patch.object(W, "CG", env["LABMON_CGROUP"]), \
            mock.patch.object(W, "ROOTFS", env["LABMON_ROOTFS"]):
        yield d


class _FakeKernel32:
    """可控 Win32 kernel32 / psapi 桩：覆盖锁、Job Object、内存、CPU、进程快照与终止。"""

    def __init__(self):
        self.calls = []
        self.next_handle = 100
        self.lock_ok = True
        self.job_flags = {}
        self.job_assigned = {}
        self.job_pids = {}
        self.closed = set()
        self.terminated_jobs = []
        self.terminated_pids = []
        self.alive_pids = {1000, 1001, 1002}
        self.exit_codes = {}
        self.mem_total = 32 * 1024 ** 3
        self.mem_avail = 20 * 1024 ** 3
        self.sys_idle = 1000 * 100000
        self.sys_kernel = 1500 * 100000   # 含 idle：busy_kernel = 500 ticks
        self.sys_user = 300 * 100000      # busy_total = 800 ticks
        self.tick_count_ms = 3600 * 1000
        self.proc_list = [
            (1000, 1, "powershell.exe", 20 * 100000, 10 * 100000, 64 * 1024 * 1024, 1730000100),
            (1001, 1000, "python.exe", 120 * 100000, 80 * 100000, 512 * 1024 * 1024, 1730000101),
            (1002, 1001, "python.exe", 50 * 100000, 40 * 100000, 256 * 1024 * 1024, 1730000102),
            (2000, 1, "other.exe", 10 * 100000, 5 * 100000, 32 * 1024 * 1024, 1730000050),
        ]
        self.image_names = {1000: r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"}
        self.priority_calls = []
        self.reparse_paths = set()
        self.attach_console_ok = True
        self.ctrl_events = []
        self.console_attached = False
        self._open_handles = {}
        self._snap_cursors = {}

    def _alloc(self):
        self.next_handle += 1
        return self.next_handle

    def _ptr(self, p):
        return p._obj if hasattr(p, "_obj") else p

    def _hval(self, h):
        return h.value if isinstance(h, ctypes.c_void_p) else int(h or 0)

    def LockFileEx(self, h, flags, reserved, lo, hi, ov):
        self.calls.append(("LockFileEx", self._hval(h), flags))
        return 1 if self.lock_ok else 0

    def UnlockFileEx(self, h, reserved, lo, hi, ov):
        self.calls.append(("UnlockFileEx", self._hval(h)))
        return 1

    def CreateJobObjectW(self, attr, name):
        h = self._alloc()
        self.job_flags[h] = 0
        self.job_assigned[h] = []
        self.calls.append(("CreateJobObjectW", h))
        return h

    def SetInformationJobObject(self, h, cls, info_ptr, size):
        hv = self._hval(h)
        info = self._ptr(info_ptr)
        flags = int(info.BasicLimitInformation.LimitFlags)
        self.job_flags[hv] = flags
        self.calls.append(("SetInformationJobObject", hv, cls, flags, size))
        return 1

    def AssignProcessToJobObject(self, h_job, h_proc):
        hv, pv = self._hval(h_job), self._hval(h_proc)
        self.job_assigned.setdefault(hv, []).append(pv)
        self.calls.append(("AssignProcessToJobObject", hv, pv))
        return 1

    def QueryInformationJobObject(self, h_job, cls, buf_ptr, size, ret_ptr):
        hv = self._hval(h_job)
        buf = self._ptr(buf_ptr)
        pids = list(self.job_pids.get(hv, []))
        buf.NumberOfAssignedProcesses = len(pids)
        buf.NumberOfProcessIdsInList = len(pids)
        for i, pid in enumerate(pids):
            buf.ProcessIdList[i] = pid
        return 1

    def TerminateJobObject(self, h_job, code):
        hv = self._hval(h_job)
        self.terminated_jobs.append((hv, int(code)))
        for p in self.job_pids.get(hv, []):
            self.alive_pids.discard(p)
        self.job_pids[hv] = []
        self.calls.append(("TerminateJobObject", hv, int(code)))
        return 1

    def OpenProcess(self, access, inherit, pid):
        pid = int(pid)
        if pid not in self.alive_pids and pid not in {r[0] for r in self.proc_list} and pid not in self.exit_codes:
            return 0
        h = self._alloc()
        self._open_handles[h] = pid
        return h

    def GetExitCodeProcess(self, h, code_ptr):
        pid = self._open_handles.get(self._hval(h))
        if pid is None:
            return 0
        code = self._ptr(code_ptr)
        if pid in self.exit_codes:
            code.value = self.exit_codes[pid]
        else:
            code.value = OS.STILL_ACTIVE if pid in self.alive_pids else 0
        return 1

    def TerminateProcess(self, h, code):
        pid = self._open_handles.get(self._hval(h))
        if pid is None:
            return 0
        self.terminated_pids.append((pid, int(code)))
        self.alive_pids.discard(pid)
        return 1

    def CloseHandle(self, h):
        hv = self._hval(h)
        self.closed.add(hv)
        self._open_handles.pop(hv, None)
        self._snap_cursors.pop(hv, None)
        self.calls.append(("CloseHandle", hv))
        return 1

    def GlobalMemoryStatusEx(self, st_ptr):
        st = self._ptr(st_ptr)
        st.ullTotalPhys = self.mem_total
        st.ullAvailPhys = self.mem_avail
        return 1

    def GetSystemTimes(self, idle_p, kernel_p, user_p):
        for p, v in ((idle_p, self.sys_idle), (kernel_p, self.sys_kernel), (user_p, self.sys_user)):
            ft = self._ptr(p)
            ft.dwLowDateTime = v & 0xFFFFFFFF
            ft.dwHighDateTime = (v >> 32) & 0xFFFFFFFF
        return 1

    def GetTickCount64(self):
        return self.tick_count_ms

    def CreateToolhelp32Snapshot(self, flags, pid):
        h = self._alloc()
        self._snap_cursors[h] = 0
        return h

    def _fill_pe(self, h, pe_ptr):
        hv = self._hval(h)
        idx = self._snap_cursors.get(hv, 0)
        if idx >= len(self.proc_list):
            return 0
        pid, ppid, exe, *_ = self.proc_list[idx]
        self._snap_cursors[hv] = idx + 1
        pe = self._ptr(pe_ptr)
        pe.th32ProcessID = pid
        pe.th32ParentProcessID = ppid
        pe.szExeFile = exe
        return 1

    def Process32FirstW(self, h, pe_ptr):
        return self._fill_pe(h, pe_ptr)

    def Process32NextW(self, h, pe_ptr):
        return self._fill_pe(h, pe_ptr)

    def GetProcessTimes(self, h, ct_p, et_p, kt_p, ut_p):
        pid = self._open_handles.get(self._hval(h))
        row = next((r for r in self.proc_list if r[0] == pid), None)
        if row is None:
            return 0
        _, _, _, kt, ut, _, cepoch = row
        cft = OS._FILETIME_EPOCH_DIFF + cepoch * 10000000
        for p, v in ((ct_p, cft), (kt_p, kt), (ut_p, ut)):
            ft = self._ptr(p)
            ft.dwLowDateTime = v & 0xFFFFFFFF
            ft.dwHighDateTime = (v >> 32) & 0xFFFFFFFF
        return 1

    def K32GetProcessMemoryInfo(self, h, pmc_ptr, cb):
        pid = self._open_handles.get(self._hval(h))
        row = next((r for r in self.proc_list if r[0] == pid), None)
        if row is None:
            return 0
        pmc = self._ptr(pmc_ptr)
        pmc.WorkingSetSize = row[5]
        return 1

    def QueryFullProcessImageNameW(self, h, flags, buf, len_ptr):
        pid = self._open_handles.get(self._hval(h))
        img = self.image_names.get(pid)
        if not img:
            return 0
        buf.value = img
        self._ptr(len_ptr).value = len(img)
        return 1

    def GetCurrentProcess(self):
        return 999

    def SetPriorityClass(self, h, cls):
        self.priority_calls.append((self._hval(h), int(cls)))
        return 1

    def GetFileAttributesW(self, path):
        if str(path) in self.reparse_paths:
            return OS.FILE_ATTRIBUTE_REPARSE_POINT
        return 0

    def AttachConsole(self, pid):
        if not self.attach_console_ok:
            return 0
        self.console_attached = True
        self.calls.append(("AttachConsole", int(pid)))
        return 1

    def SetConsoleCtrlHandler(self, handler, add):
        self.calls.append(("SetConsoleCtrlHandler", bool(add)))
        return 1

    def GenerateConsoleCtrlEvent(self, evt, pid):
        self.ctrl_events.append((int(evt), int(pid)))
        self.calls.append(("GenerateConsoleCtrlEvent", int(evt), int(pid)))
        return 1

    def FreeConsole(self):
        self.console_attached = False
        self.calls.append(("FreeConsole",))
        return 1


class NoTopLevelFcntlTest(unittest.TestCase):
    def test_worker_package_has_no_top_level_fcntl_import(self):
        """确保 labmon/worker/*.py 不再在模块顶层硬 import fcntl（Windows 导入不抛 ModuleNotFoundError）。"""
        for py in sorted((REPO_ROOT / "labmon" / "worker").glob("*.py")):
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=str(py))
            for node in tree.body:
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                    self.assertNotIn("fcntl", names, f"{py.name} 顶层不应硬 import fcntl")
                elif isinstance(node, ast.ImportFrom):
                    self.assertNotEqual(node.module, "fcntl", f"{py.name} 顶层不应硬 from fcntl import")


class PathNormalizationTest(unittest.TestCase):
    def test_norm_path_and_list_path_windows_and_posix(self):
        # Windows 盘符与反斜杠路径规整一致
        self.assertEqual(P.norm_path("c:\\work\\proj\\sub\\..\\"), "C:/work/proj")
        self.assertEqual(P.norm_path("c:\\"), "C:/")
        self.assertEqual(P.norm_path(r"\\srv\share\a\b\..\c"), "//srv/share/a/c")
        self.assertEqual(P.list_path(r"c:\work\proj", r"queues\q.txt"), "C:/work/proj/queues/q.txt")
        self.assertEqual(P.list_path("C:/work/proj/", "./sub/../queues/q.txt"), "C:/work/proj/queues/q.txt")
        self.assertTrue(P.same_list({"root": r"c:\work\proj", "jobs": r"queues\q.txt"}, "C:/work/proj", "queues/q.txt"))
        self.assertTrue(P.same_list({"root": r"C:\work\proj\queues", "jobs": "q.txt"}, r"c:\work\proj", r"queues\q.txt"))
        # 纯 POSIX 路径保持原样不变
        self.assertEqual(P.norm_path("/root/data1/proj/"), "/root/data1/proj")
        self.assertEqual(P.norm_path("/"), "/")
        self.assertEqual(P.list_path("/root/data1/proj", "jobs/q.txt"), "/root/data1/proj/jobs/q.txt")
        # path_under 支持大小写不敏感的 Windows 路径与大小写敏感的 POSIX 路径
        self.assertTrue(P.path_under(r"c:\Work\Projects\p1", r"C:\work"))
        self.assertFalse(P.path_under(r"D:\work\p1", r"C:\work"))
        self.assertTrue(P.path_under("/data/projects/p1", "/data"))
        self.assertFalse(P.path_under("/Data/projects/p1", "/data"))

    def test_project_dir_and_project_of_windows_paths(self):
        with mock.patch.object(W, "DATA_ROOT", r"C:\work"):
            self.assertEqual(W.project_dir(r"c:\work\projects\proj-a\code"), r"C:\work\projects\proj-a")
            self.assertEqual(W.project_of(r"c:\work\projects\proj-a\code"), "proj-a")
            self.assertIsNone(W.project_dir(r"D:\other\proj"))
        # qslug 兼容 Windows 路径且对 POSIX 路径结果不变
        slug_win = W.qslug(r"C:\work\projects\proj-a", r"queues\train.txt")
        self.assertTrue(slug_win.startswith("proj-a__queues_train.txt__"))

    def test_disk_scan_unit_without_st_blocks_and_workdisk_windows_keys(self):
        """Windows os.stat_result 无 st_blocks 属性时回退 st_size，WorkDisk 正确归类 Windows 路径。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            f = d / "a.bin"
            f.write_bytes(b"x" * 1234)
            real_stat = os.lstat(f)
            fake_st = types.SimpleNamespace(
                st_mode=real_stat.st_mode, st_nlink=1, st_dev=0, st_ino=0,
                st_size=1234, st_mtime=real_stat.st_mtime, st_ctime=real_stat.st_ctime,
            )
            fake_entry = mock.Mock()
            fake_entry.name = "a.bin"
            fake_entry.path = str(f)
            fake_entry.stat.return_value = fake_st
            with mock.patch.object(os, "scandir", return_value=[fake_entry]):
                res = W.scan_unit(str(d), 1000.0, W.Pace(1000))
            self.assertEqual(res["b"], 1234)
            self.assertEqual(res["n"], 1)

        with mock.patch.object(W, "DATA_ROOT", r"C:\work"), mock.patch.object(W, "LOCAL", r"C:\work\.tmp"):
            wd = W.WorkDisk("win-pc", r"C:\work")
            wd.ix = {
                "t": 1000,
                "units": {
                    "C:/work/projects/p1/runs": {"b": 4096, "n": 2, "m": 990},
                    "C:/work/.tmp/cache/proj-1": {"b": 2048, "n": 1, "m": 995},
                    "C:/work/datasets/coco": {"b": 8192, "n": 3, "m": 980},
                },
            }
            wk, loc = wd.summary({r"C:\work\projects\p1": "proj-1"})
            self.assertEqual(wk["projects"]["proj-1"]["b"], 4096)
            self.assertEqual(wk["common"]["datasets"], 8192)
            self.assertEqual(wk["common"]["tmp"], 2048)
            self.assertEqual(loc["proj-1"]["cache"], 2048)


class WindowsFileLockTest(unittest.TestCase):
    def test_win32_lockfileex_and_unlock(self):
        k32 = _FakeKernel32()
        fake_msvcrt = types.SimpleNamespace(get_osfhandle=lambda fd: 777)
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.dict(os.environ, {"LABMON_OS": "windows"}, clear=False), \
                mock.patch.object(OS, "_win_dll", return_value=k32), \
                mock.patch.object(OS, "_msvcrt", fake_msvcrt):
            p = os.path.join(td, "overrides.json")
            with W.flock(p, required=True):
                self.assertIn(("LockFileEx", 777, OS.LOCKFILE_EXCLUSIVE_LOCK), k32.calls)
            self.assertIn(("UnlockFileEx", 777), k32.calls)

            # 加锁失败：required=True 抛 OSError，required=False 降级放行
            k32.lock_ok = False
            with self.assertRaises(OSError):
                with W.flock(p, required=True):
                    pass
            entered = False
            with W.flock(p, required=False):
                entered = True
            self.assertTrue(entered)

    def test_msvcrt_fallback_lock(self):
        calls = []
        fake_msvcrt = types.SimpleNamespace(
            LK_LOCK=1, LK_UNLCK=0,
            locking=lambda fd, mode, n: calls.append((mode, n)),
        )
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.dict(os.environ, {"LABMON_OS": "windows"}, clear=False), \
                mock.patch.object(OS, "_win_dll", return_value=None), \
                mock.patch.object(OS, "_msvcrt", fake_msvcrt):
            p = os.path.join(td, "events.jsonl")
            with W.flock(p, required=True):
                pass
        self.assertEqual(calls, [(1, 1), (0, 1)])


class WindowsJobObjectAndProcessTest(unittest.TestCase):
    def test_winjob_lifecycle_terminate_and_detach(self):
        k32 = _FakeKernel32()
        wj = OS.WinJob(k32=k32)
        self.assertIsNotNone(wj.handle)
        h = wj.handle
        # 创建时已开启 JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        self.assertEqual(k32.job_flags[h], OS.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
        self.assertTrue(wj.assign(proc_handle=555))
        self.assertEqual(k32.job_assigned[h], [555])
        k32.job_pids[h] = [1000, 1001, 1002]
        self.assertEqual(wj.pids(), [1000, 1001, 1002])
        self.assertTrue(wj.has_alive())
        # terminate() 强杀整棵树并关闭句柄
        self.assertTrue(wj.terminate(1))
        self.assertEqual(k32.terminated_jobs, [(h, 1)])
        self.assertIsNone(wj.handle)
        self.assertIn(h, k32.closed)

        # detach() 在 worker 正常退出前先清零 LimitFlags 再关闭句柄，不杀任务
        wj2 = OS.WinJob(k32=k32)
        h2 = wj2.handle
        wj2.detach()
        self.assertEqual(k32.job_flags[h2], 0)
        self.assertIn(h2, k32.closed)
        self.assertEqual(k32.terminated_jobs, [(h, 1)])

    def test_stop_process_tree_windows_graceful_job_and_tree_fallback(self):
        k32 = _FakeKernel32()
        wj = OS.WinJob(k32=k32)
        k32.job_pids[wj.handle] = [1000, 1001]
        procs = {
            1000: {"ppid": 1, "pgid": 1000},
            1001: {"ppid": 1000, "pgid": 1001},
            1002: {"ppid": 1001, "pgid": 1002},
        }
        with mock.patch.dict(os.environ, {"LABMON_OS": "windows"}, clear=False), \
                mock.patch.object(OS, "_win_dll", return_value=k32):
            # 优雅停：先通过 AttachConsole + GenerateConsoleCtrlEvent(CTRL_BREAK_EVENT=1, pid) + FreeConsole 发送
            OS.stop_process_tree(1000, force=False, job=wj, procs=procs)
            self.assertEqual(k32.ctrl_events, [(1, 1000)])
            self.assertFalse(k32.console_attached)
            self.assertEqual(k32.terminated_jobs, [])

            # 无控制台场景（AttachConsole 失败且 os.kill 抛 OSError）：自动降级经 WinJob.terminate(1) 强杀，不抛异常
            k32.attach_console_ok = False
            h = wj.handle
            with mock.patch.object(os, "kill", side_effect=OSError("no console")):
                OS.stop_process_tree(1000, force=False, job=wj, procs=procs)
            self.assertEqual(k32.terminated_jobs, [(h, 1)])

            # 无 Job 句柄（如重启接管后）回退枚举进程树逆序 TerminateProcess
            k32.alive_pids = {1000, 1001, 1002}
            OS.stop_process_tree(1000, force=True, job=None, procs=procs)
            self.assertEqual({p for p, _ in k32.terminated_pids}, {1000, 1001, 1002})

    def test_daemon_and_job_popen_kwargs_and_stop_req(self):
        with mock.patch.dict(os.environ, {"LABMON_OS": "windows"}, clear=False):
            nkw = OS.no_window_kwargs()
            self.assertEqual(nkw, {"creationflags": OS.CREATE_NO_WINDOW})
            dkw = OS.daemon_popen_kwargs()
            self.assertNotIn("start_new_session", dkw)
            self.assertEqual(
                dkw["creationflags"],
                OS.CREATE_NEW_PROCESS_GROUP | OS.CREATE_NO_WINDOW,
            )
            self.assertFalse(dkw["creationflags"] & OS.DETACHED_PROCESS)
            jkw_norm = OS.job_popen_kwargs(nice_inc=0)
            self.assertEqual(jkw_norm["creationflags"], OS.CREATE_NEW_PROCESS_GROUP | OS.CREATE_NO_WINDOW)
            jkw_low = OS.job_popen_kwargs(nice_inc=10)
            self.assertTrue(jkw_low["creationflags"] & OS.BELOW_NORMAL_PRIORITY_CLASS)
            with mock.patch.dict(os.environ, {"LABMON_LOW_PRIORITY": "1"}, clear=False):
                jkw_env_low = OS.job_popen_kwargs(nice_inc=0)
                self.assertTrue(jkw_env_low["creationflags"] & OS.BELOW_NORMAL_PRIORITY_CLASS)

            # stop_worker_process / stop_requested / clear_stop_request 协同退出
            with tempfile.TemporaryDirectory() as td, _iso_win_worker(td):
                p = W.Paths("win-pc")
                OS.stop_worker_process(p, 4321, replace=True)
                self.assertTrue(OS.stop_requested(p, my_pid=4321))
                self.assertFalse(OS.stop_requested(p, my_pid=9999))
                OS.clear_stop_request(p, my_pid=4321)
                self.assertFalse(OS.stop_requested(p, my_pid=4321))

        with mock.patch.dict(os.environ, {"LABMON_OS": "linux"}, clear=False):
            self.assertEqual(OS.no_window_kwargs(), {})


class DotenvAndCommandWrapTest(unittest.TestCase):
    def test_parse_dotenv_variants(self):
        txt = (
            "\ufeff# 注释行\r\n"
            "BASE=C:\\work\\proj\r\n"
            "export PY=\"$BASE\\venv\\python.exe\"\r\n"
            "SINGLE='$BASE literal # keep'\r\n"
            "ESCAPED=\"line1\\nline2 \\\"ok\\\" \\$NO_EXP\"\r\n"
            "WITH_COMMENT=hello_world   # trailing comment\r\n"
            "DEF_VAL=${MISSING_VAR:-fallback}\r\n"
            "EMPTY=\r\n"
        )
        got = OS.parse_dotenv(txt, {"EXISTING": "1"})
        self.assertEqual(got["EXISTING"], "1")
        self.assertEqual(got["BASE"], r"C:\work\proj")
        self.assertEqual(got["PY"], r"C:\work\proj\venv\python.exe")
        self.assertEqual(got["SINGLE"], "$BASE literal # keep")
        self.assertEqual(got["ESCAPED"], 'line1\nline2 "ok" $NO_EXP')
        self.assertEqual(got["WITH_COMMENT"], "hello_world")
        self.assertEqual(got["DEF_VAL"], "fallback")
        self.assertEqual(got["EMPTY"], "")

    def test_env_of_and_load_queue_use_pure_python_on_windows(self):
        with tempfile.TemporaryDirectory() as td, _iso_win_worker(td):
            root = Path(td) / "work" / "projects" / "p1"
            (root / "queues").mkdir(parents=True)
            (root / "queues" / "q.txt").write_text("j1|python train.py\n", encoding="utf-8")
            (root / "queues" / "q.env").write_text(
                "export QUEUE_STATE=results/_q1\r\nQUEUE_LOGS=\"results/_l1\"\r\nMY_FLAG=abc # cmt\r\n",
                encoding="utf-8",
            )
            q = W.load_queue({"_slug": "s1", "root": str(root), "jobs": "queues/q.txt", "project": "p1"})
            self.assertEqual(P.norm_path(q["state"]), P.norm_path(os.path.join(str(root), "results/_q1")))
            self.assertEqual(P.norm_path(q["logs"]), P.norm_path(os.path.join(str(root), "results/_l1")))
            with mock.patch.object(W.queue.subprocess, "run", side_effect=AssertionError("Windows 不应调用 bash")):
                env = W.env_of(q)
            self.assertEqual(env["MY_FLAG"], "abc")
            self.assertEqual(env["QUEUE_ROOT"], str(root))

    def test_build_job_command_powershell_and_cmd(self):
        with tempfile.TemporaryDirectory() as td:
            ef = Path(td) / "q.env"
            ef.write_text("OMP_NUM_THREADS=8\nCUSTOM_X=42\n", encoding="utf-8")
            st_dir = Path(td) / "state"
            st_dir.mkdir()
            rcf = str(st_dir / "j'1.rc")
            cleanup = []
            with mock.patch.dict(os.environ, {"LABMON_OS": "windows", "LABMON_WIN_SHELL": "powershell"}, clear=False):
                argv, env, use_nice = OS.build_job_command(
                    "j1", "python train.py --lr 1e-3; exit 0   # gpus=0 cpus=2", str(ef), rcf,
                    env={"OMP_NUM_THREADS": "2"}, nice_inc=10, cleanup=cleanup,
                )
            self.assertFalse(use_nice)
            self.assertEqual(env["OMP_NUM_THREADS"], "8")   # .env 覆盖默认线程数
            self.assertEqual(env["CUSTOM_X"], "42")
            self.assertIn("-NoProfile", argv)
            self.assertIn("-OutputFormat", argv)
            self.assertEqual(argv[argv.index("-OutputFormat") + 1], "Text")
            self.assertIn("-File", argv)
            self.assertNotIn("-EncodedCommand", argv)
            self.assertNotIn("-Command", argv)
            self.assertEqual(argv[-1], "labmon-job:j1")
            outer_ps1 = argv[argv.index("-File") + 1]
            self.assertEqual(len(cleanup), 2)
            inner_ps1 = [p for p in cleanup if p != outer_ps1][0]
            self.assertEqual(Path(outer_ps1).parent, st_dir)
            self.assertEqual(Path(inner_ps1).parent, st_dir)
            # 两个临时 .ps1 均以 UTF-8 with BOM 落盘，防止 PowerShell 5.1 按 GBK 误读中文
            self.assertTrue(Path(outer_ps1).read_bytes().startswith(b"\xef\xbb\xbf"))
            self.assertTrue(Path(inner_ps1).read_bytes().startswith(b"\xef\xbb\xbf"))
            script = Path(outer_ps1).read_text(encoding="utf-8-sig")
            inner = Path(inner_ps1).read_text(encoding="utf-8-sig")
            self.assertIn("# labmon-job:j1", script)
            self.assertIn("$ProgressPreference = 'SilentlyContinue'", script)
            self.assertIn("[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false", script)
            self.assertIn("$OutputEncoding = [Console]::OutputEncoding", script)
            self.assertIn("-OutputFormat Text -File $__inner", script)
            self.assertNotIn("-EncodedCommand", script)
            self.assertIn("Remove-Item -LiteralPath $__inner, $__outer -Force -ErrorAction SilentlyContinue", script)
            self.assertIn("j''1.rc'", script)
            self.assertIn("WriteAllText", script)
            self.assertIn("  $__ok = $?\n  $__lec = $LASTEXITCODE\n", script)
            self.assertIn("$ProgressPreference = 'SilentlyContinue'", inner)
            self.assertIn("[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false", inner)
            self.assertIn("$OutputEncoding = [Console]::OutputEncoding", inner)
            # 闭合花括号必须位于独立行，绝不被行尾 `# gpus=0 cpus=2` 注释吞掉
            self.assertIn("& {\npython train.py --lr 1e-3; exit 0   # gpus=0 cpus=2\n  }", inner)
            # 在求值任何条件前先保存 $?，确保失败的 cmdlet 不会丢失非终止错误状态
            self.assertIn("  }\n  $__ok = $?\n  $__lec = $LASTEXITCODE\n", inner)
            # cleanup_job_files 可安全删除临时脚本
            OS.cleanup_job_files(cleanup)
            self.assertFalse(os.path.exists(outer_ps1))
            self.assertFalse(os.path.exists(inner_ps1))

            # cmd 模式：不用 rem 吞掉整行 `&`，剥离行尾 `#` 提示并经独立子 cmd.exe（LABMON_CMD）隔离 exit /b 0
            with mock.patch.dict(os.environ, {"LABMON_OS": "windows", "LABMON_WIN_SHELL": "cmd"}, clear=False):
                argv_cmd, env_cmd, _ = OS.build_job_command(
                    "j1", "python train.py & exit /b 0   # gpus=0 cpus=2", str(ef), r"C:\work\j1.rc", env={}
                )
            self.assertIn("/v:on", argv_cmd)
            self.assertNotIn("rem labmon-job:", argv_cmd[-1])
            self.assertIn('set "LABMON_JOB=labmon-job:j1"', argv_cmd[-1])
            self.assertIn('/d /s /c "!LABMON_CMD!"', argv_cmd[-1])
            self.assertEqual(env_cmd["LABMON_CMD"], "python train.py & exit /b 0")
            self.assertNotIn("# gpus=0", env_cmd["LABMON_CMD"])
            self.assertIn("!ERRORLEVEL!", argv_cmd[-1])

    def test_build_job_command_long_powershell_avoids_winerror_206(self):
        """Windows PowerShell 超长命令（>25 KB，含中文与行尾注释）改走临时 .ps1 后 argv 长度远小于 32,767。"""
        with tempfile.TemporaryDirectory() as td:
            st_dir = Path(td) / "state"
            st_dir.mkdir()
            rcf = str(st_dir / "long_cn_job.rc")
            long_arg = "中文参数_" + ("a1b2c3d4" * 3300)   # >26 KB
            cmd = f'python train.py --payload "{long_arg}"   # gpus=0 cpus=2'
            self.assertGreater(len(cmd), 25000)
            cleanup = []
            with mock.patch.dict(os.environ, {"LABMON_OS": "windows", "LABMON_WIN_SHELL": "powershell"}, clear=False):
                argv, _, _ = OS.build_job_command("long_cn_job", cmd, "", rcf, env={}, cleanup=cleanup)
            cmdline_len = sum(len(x) + 1 for x in argv)
            self.assertLess(cmdline_len, 2048)
            self.assertIn("labmon-job:long_cn_job", argv)
            self.assertEqual(len(cleanup), 2)
            inner_ps1 = [p for p in cleanup if p.endswith(".inner.ps1")][0]
            self.assertTrue(Path(inner_ps1).read_bytes().startswith(b"\xef\xbb\xbf"))
            self.assertIn(cmd, Path(inner_ps1).read_text(encoding="utf-8-sig"))
            OS.cleanup_job_files(cleanup)

    def test_write_queue_stop_windows_and_reparse_guard(self):
        k32 = _FakeKernel32()
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.dict(os.environ, {"LABMON_OS": "windows"}, clear=False), \
                mock.patch.object(OS, "_win_dll", return_value=k32):
            root = Path(td) / "proj"
            (root / "sub").mkdir(parents=True)
            W.write_queue_stop(str(root), "file:sub/stop.flag", "stop now\n")
            self.assertEqual((root / "sub" / "stop.flag").read_text(encoding="utf-8"), "stop now\n")

            # 禁止盘符绝对路径与越界 ..
            with self.assertRaises(ValueError):
                W.queue_stop_path(r"file:C:\evil.flag", str(root))
            with self.assertRaises(ValueError):
                W.queue_stop_path("file:../evil.flag", str(root))

            # 拦截 NTFS 重解析点（junction/symlink）
            k32.reparse_paths.add(os.path.realpath(str(root / "sub")))
            with self.assertRaises(OSError):
                W.write_queue_stop(str(root), "file:sub/stop2.flag", "nope\n")


class Win32SamplingAndWorkerTest(unittest.TestCase):
    def test_win32_host_info_procs_cpu_and_no_ka_bypass(self):
        k32 = _FakeKernel32()
        with tempfile.TemporaryDirectory() as td, \
                _iso_win_worker(td, {"LABMON_WIN_PROBE": "1"}), \
                mock.patch.object(OS, "_win_dll", return_value=k32):
            # Windows 下 posix_fallback_ok 恒为 False
            self.assertFalse(W.posix_fallback_ok())
            self.assertTrue(OS.win_probe_ok(W.PROC))
            self.assertEqual(OS.clk_tck(), 100)

            # host_info：内存来自 GlobalMemoryStatusEx、os="windows"、rootfs=None、disk 来自 shutil.disk_usage
            dr = Path(td) / "work"
            dr.mkdir(parents=True, exist_ok=True)
            fake_du = shutil._ntuple_diskusage(500 * W.GIB, 200 * W.GIB, 300 * W.GIB)
            with mock.patch.object(shutil, "disk_usage", return_value=fake_du), \
                    mock.patch.object(os, "cpu_count", return_value=12):
                info = W.host_info([], str(dr))
            self.assertEqual(info["os"], "windows")
            self.assertEqual(info["mem"]["src"], "win32")
            self.assertAlmostEqual(info["mem"]["limit"], 32.0, places=3)
            self.assertAlmostEqual(info["mem"]["used"], 12.0, places=3)
            self.assertIsNone(info["rootfs"])
            self.assertAlmostEqual(info["disk"][0]["free"], 300.0, places=3)
            self.assertIsNotNone(info["started"])

            # 全机 CPU ticks（GetSystemTimes）与进程扫描（CreateToolhelp32Snapshot + GetProcessMemoryInfo）
            self.assertEqual(W.host_cpu_ticks(), 800)
            procs = W.scan_procs()
            self.assertEqual(set(procs), {1000, 1001, 1002, 2000})
            self.assertEqual(procs[1001]["comm"], "python.exe")
            self.assertEqual(procs[1001]["ticks"], 200)
            self.assertEqual(W.mem_of(1001, procs), 512 * 1024 * 1024)
            self.assertAlmostEqual(W.cpu_since(250, 100), 1.5, places=3)

            # 进程树归集：powershell(1000) -> python(1001) -> worker(1002)
            j1 = {"pid": 1000, "kind": "queue"}
            mine = W.job_procs(procs, [j1], self_pid=9999)
            self.assertEqual(set(mine[id(j1)]), {1000, 1001, 1002})

            # win_cmdline 回退映像名，已退出进程返回 None
            self.assertIn("powershell.exe", W.cmdline(1000))
            k32.exit_codes[1000] = 0
            self.assertIsNone(W.cmdline(1000))

            # Worker 初始化在 Windows 下自动旁路保活与 Linux 绑核，且接入同一套 sched/apply_cpu_quota
            w = W.Worker("win-pc", standalone=True)
            self.assertTrue(w.no_ka)
            self.assertIsNone(w.ka_reg)
            self.assertEqual(w._cpu_affinity_pool(), (None, None))
            w.apply_cpu_quota(info, {"cpu_quota": 6.0})
            self.assertEqual(info["cpu_quota"], 6.0)
            self.assertEqual(info["cpu_quota_src"], "config")
            cl = W.cpu_line({"info": info, "room": {"cpu": 6.0, "cpu_cap": 6}, "running": []})
            self.assertIn("本机", cl)
            self.assertIn("配额 6 核", cl)

    def test_worker_start_binds_winjob_and_detaches_on_exit(self):
        """Worker.start() 在 Windows 下用 PowerShell 启动、纯 CPU 设 BELOW_NORMAL、绑定 WinJob、退出前 detach。"""
        k32 = _FakeKernel32()
        fake_msvcrt = types.SimpleNamespace(get_osfhandle=lambda fd: 888)
        with tempfile.TemporaryDirectory() as td, \
                _iso_win_worker(td, {"LABMON_WIN_SHELL": "powershell"}), \
                mock.patch.object(OS, "_win_dll", return_value=k32), \
                mock.patch.object(OS, "_msvcrt", fake_msvcrt):
            root = Path(td) / "work" / "projects" / "p1"
            st_dir = root / "state"
            lg_dir = root / "logs"
            (root / "queues").mkdir(parents=True)
            st_dir.mkdir(parents=True)
            lg_dir.mkdir(parents=True)
            (root / "queues" / "q.txt").write_text("cpu1|python run.py   # gpus=0\n", encoding="utf-8")
            (root / "queues" / "q.env").write_text("QUEUE_STATE=state\nQUEUE_LOGS=logs\nFOO=bar\n", encoding="utf-8")
            w = W.Worker("win-pc", standalone=True)
            os.makedirs(w.p.dir, exist_ok=True)
            w.info = {"os": "windows", "gpus": [{"i": 0, "uuid": "GPU-0"}], "nproc": 8, "mem": {"limit": 32.0, "used": 8.0, "anon": 8.0, "src": "win32"}}
            q = W.load_queue({"_slug": "s1", "root": str(root), "jobs": "queues/q.txt", "project": "p1"})
            job = W.queue_req(q, W.job_of("cpu1", "python run.py   # gpus=0"))
            job["est"] = {"ram": 1.0, "vram": 0.0, "cpus": 1}

            popen_seen = []
            order = []

            def fake_popen(args, **kw):
                order.append("popen")
                popen_seen.append((args, kw))
                pr = mock.Mock()
                pr.pid = 4567
                pr._handle = 7654
                pr.poll.return_value = None
                return pr

            orig_assign = k32.AssignProcessToJobObject

            def track_assign(jh, ph):
                order.append("assign")
                return orig_assign(jh, ph)

            def track_resume(pid, k32=None):
                order.append(("resume", pid))
                return 1

            k32.alive_pids.add(4567)
            with mock.patch.object(k32, "AssignProcessToJobObject", side_effect=track_assign), \
                 mock.patch.object(OS, "resume_process_threads", side_effect=track_resume), \
                 mock.patch.object(W.core.subprocess, "Popen", side_effect=fake_popen):
                ret = w.start(q, job, [])
            self.assertIsNone(ret)
            self.assertEqual(len(popen_seen), 1)
            argv, kw = popen_seen[0]
            self.assertNotIn("start_new_session", kw)
            self.assertTrue(kw["creationflags"] & OS.CREATE_NEW_PROCESS_GROUP)
            self.assertTrue(kw["creationflags"] & OS.CREATE_SUSPENDED)
            self.assertTrue(kw["creationflags"] & OS.BELOW_NORMAL_PRIORITY_CLASS)
            self.assertEqual(order, ["popen", "assign", ("resume", 4567)])
            self.assertEqual(kw["env"]["FOO"], "bar")
            self.assertIn("labmon-job:cpu1", argv)
            self.assertIn("-File", argv)
            self.assertIn(4567, w._win_jobs)
            jh = w._win_jobs[4567].handle
            self.assertEqual(k32.job_flags[jh], OS.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE)
            self.assertEqual(k32.job_assigned[jh], [7654])

            # 退出前解绑：清零 LimitFlags 后关闭句柄，不强杀任务
            w._detach_win_jobs()
            self.assertEqual(w._win_jobs, {})
            self.assertEqual(k32.job_flags[jh], 0)
            self.assertIn(jh, k32.closed)
            self.assertEqual(k32.terminated_jobs, [])

    def test_start_isolates_popen_oserror_and_continues_queue(self):
        """单条任务在 Popen 阶段抛 OSError（如 WinError 206）时记 .failed、清理临时脚本与 WinJob，不拖垮 worker 且继续放行下一条。"""
        k32 = _FakeKernel32()
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.dict(os.environ, {"LABMON_OS": "windows", "LABMON_WIN_SHELL": "powershell",
                                             "LABMON_HOME": td, "LABMON_LOCAL": os.path.join(td, "loc"),
                                             "LABMON_NO_WIN": "1"}, clear=False), \
                mock.patch.object(OS, "_win_dll", return_value=k32), \
                mock.patch.object(W.common, "HOME", td), \
                mock.patch.object(W.common, "LOCAL", os.path.join(td, "loc")):
            root = Path(td) / "proj"
            st = root / "state"
            lg = root / "logs"
            st.mkdir(parents=True)
            lg.mkdir(parents=True)
            ef = root / "q.env"
            ef.write_text("", encoding="utf-8")
            w = W.Worker("winbox")
            os.makedirs(w.p.dir, exist_ok=True)
            w.info = {"gpus": [], "cpus": 8, "mem": {"limit": 16.0, "used": 2.0, "anon": 2.0}}
            q = {"key": "k1", "root": str(root), "jobs": "jobs.txt", "state": str(st), "logs": str(lg),
                 "env": str(ef), "project": "demo", "stop": "term"}
            job_bad = {"name": "bad1", "cmd": "python bad.py", "ngpu": 0, "excl": None, "cpus": 1, "est": {"cpus": 1}}
            job_ok = {"name": "ok2", "cmd": "python ok.py", "ngpu": 0, "excl": None, "cpus": 1, "est": {"cpus": 1}}

            calls = []

            def fake_popen(argv, **kw):
                calls.append(argv)
                if len(calls) == 1:
                    raise FileNotFoundError(206, "文件名或扩展名太长")
                pr = mock.Mock()
                pr.pid = 5678
                pr._handle = 8765
                return pr

            k32.alive_pids.add(5678)
            with mock.patch.object(OS, "resume_process_threads", return_value=1), \
                 mock.patch.object(W.core.subprocess, "Popen", side_effect=fake_popen):
                ret1 = w.start(q, job_bad, [])
                # 第一条失败被隔离：返回 None，写 .failed、任务日志、events、usage，不留 current/running/WinJob/临时脚本
                self.assertIsNone(ret1)
                self.assertTrue((st / "bad1.failed").exists())
                self.assertFalse((st / "current").exists())
                self.assertEqual(w.running, {})
                self.assertEqual(w._win_jobs, {})
                self.assertEqual(len(k32.closed), 1)
                self.assertEqual(list(st.glob(".labmon-ps-*.ps1")), [])
                log_txt = (lg / "bad1.log").read_text(encoding="utf-8")
                self.assertIn("labmon 启动失败", log_txt)
                self.assertIn("文件名或扩展名太长", log_txt)
                ev_rows = [json.loads(l) for l in Path(w.p.events).read_text(encoding="utf-8").splitlines() if l.strip()]
                self.assertTrue(any(e.get("kind") == "failed" and e.get("name") == "bad1" for e in ev_rows))
                usage_rows = [json.loads(l) for l in Path(w.p.usage).read_text(encoding="utf-8").splitlines() if l.strip()]
                self.assertTrue(any(u.get("name") == "bad1" and u.get("rc") is None for u in usage_rows))

                # worker 仍存活，继续正常放行下一条任务
                ret2 = w.start(q, job_ok, [])
                self.assertIsNone(ret2)
                self.assertIn("k1", w.running)
                self.assertEqual(w.running["k1"]["name"], "ok2")
                self.assertIn("ok2 5678 ", (st / "current").read_text(encoding="utf-8"))
                self.assertIn(5678, w._win_jobs)
                # 正常启动后临时 .ps1 存在，若被强杀/中止未跑到 PS finally，finish() 必须兜底清理
                self.assertEqual(len(list(st.glob(".labmon-ps-*.ps1"))), 2)
                w.finish("k1")
                self.assertEqual(list(st.glob(".labmon-ps-*.ps1")), [])
                self.assertEqual(w._win_jobs, {})

    def test_gang_commit_stops_remaining_members_when_first_start_fails(self):
        """同机双成员成组任务首成员 Popen 抛 OSError 时，阻断次成员放行并复用 fail_unstarted 双双记 .failed。"""
        k32 = _FakeKernel32()
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.dict(os.environ, {"LABMON_OS": "windows", "LABMON_WIN_SHELL": "powershell",
                                             "LABMON_HOME": td, "LABMON_LOCAL": os.path.join(td, "loc"),
                                             "LABMON_NO_WIN": "1"}, clear=False), \
                mock.patch.object(OS, "_win_dll", return_value=k32), \
                mock.patch.object(W.common, "HOME", td), \
                mock.patch.object(W.common, "LOCAL", os.path.join(td, "loc")):
            root = Path(td) / "proj"
            q1_st, q1_lg = root / "st1", root / "lg1"
            q2_st, q2_lg = root / "st2", root / "lg2"
            for d in (q1_st, q1_lg, q2_st, q2_lg):
                d.mkdir(parents=True)
            ef = root / "q.env"
            ef.write_text("", encoding="utf-8")
            w = W.Worker("winbox")
            os.makedirs(w.p.dir, exist_ok=True)
            w.info = {"gpus": [], "cpus": 8, "mem": {"limit": 16.0, "used": 2.0, "anon": 2.0}}
            q1 = {"key": "k1", "root": str(root), "jobs": "q1.txt", "state": str(q1_st), "logs": str(q1_lg),
                  "env": str(ef), "project": "demo", "stop": "term"}
            q2 = {"key": "k2", "root": str(root), "jobs": "q2.txt", "state": str(q2_st), "logs": str(q2_lg),
                  "env": str(ef), "project": "demo", "stop": "term"}
            r1 = {"key": "k1", "kind": "queue", "q": q1, "project": "demo", "name": "m1", "cmd": "python m1.py",
                  "ngpu": 0, "excl": None, "cpus": 1, "est": {"cpus": 1}, "gang": "g1", "gn": 2}
            r2 = {"key": "k2", "kind": "queue", "q": q2, "project": "demo", "name": "m2", "cmd": "python m2.py",
                  "ngpu": 0, "excl": None, "cpus": 1, "est": {"cpus": 1}, "gang": "g1", "gn": 2}
            w.gctx = {("demo", "g1"): {"now": True, "mem": {("demo", "m1"): {"host": None, "n": 2},
                                                            ("demo", "m2"): {"host": None, "n": 2}}}}
            w.gang_hold = {"k1": {"name": "m1", "cards": []}, "k2": {"name": "m2", "cards": []}}
            waiting = [{"key": "k1", "name": "m1"}, {"key": "k2", "name": "m2"}]
            popen_calls = []

            def fail_popen(argv, **kw):
                popen_calls.append(argv)
                raise FileNotFoundError(206, "文件名或扩展名太长")

            with mock.patch.object(W.core.subprocess, "Popen", side_effect=fail_popen):
                w.gang_commit([r1, r2], waiting, 1000.0)

            self.assertEqual(len(popen_calls), 1)   # 首成员启动失败后绝不再拉起次成员
            self.assertEqual(w.running, {})
            self.assertEqual(w.gang_hold, {})
            self.assertEqual(waiting, [])
            self.assertTrue((q1_st / "m1.failed").exists())
            self.assertTrue((q2_st / "m2.failed").exists())
            self.assertFalse((q1_st / "current").exists())
            self.assertFalse((q2_st / "current").exists())
            self.assertEqual(list(q1_st.glob(".labmon-ps-*.ps1")), [])
            self.assertEqual(list(q2_st.glob(".labmon-ps-*.ps1")), [])

    def test_win_probe_gate_isolation(self):
        """假 PROC 目录且未设 LABMON_WIN_PROBE 时绝不误触宿主 Win32 采集；LABMON_NO_WIN=1 强制关闭。"""
        with mock.patch.dict(os.environ, {"LABMON_OS": "windows"}, clear=False):
            os.environ.pop("LABMON_WIN_PROBE", None)
            os.environ.pop("LABMON_NO_WIN", None)
            self.assertFalse(OS.win_probe_ok("/tmp/fake_proc_dir"))
        with mock.patch.dict(os.environ, {"LABMON_OS": "windows", "LABMON_WIN_PROBE": "1", "LABMON_NO_WIN": "1"}, clear=False):
            self.assertFalse(OS.win_probe_ok("/proc"))


class Utf8EncodingConsistencyTest(unittest.TestCase):
    def test_state_files_read_write_utf8_under_non_utf8_default_locale(self):
        """模拟非 UTF-8 默认编码（如 Windows cp1252/ascii）：验证状态/事件/登记/日志读写全链路统一 UTF-8 无乱码不抛错。"""
        import builtins
        import json

        real_open = builtins.open

        def ascii_default_open(file, mode="r", *args, **kwargs):
            if "b" not in mode and "encoding" not in kwargs:
                kwargs["encoding"] = "ascii"
            return real_open(file, mode, *args, **kwargs)

        k32 = _FakeKernel32()
        fake_msvcrt = types.SimpleNamespace(get_osfhandle=lambda fd: 901)
        with tempfile.TemporaryDirectory() as td, \
                _iso_win_worker(td), \
                mock.patch.object(OS, "_win_dll", return_value=k32), \
                mock.patch.object(OS, "_msvcrt", fake_msvcrt), \
                mock.patch.object(builtins, "open", side_effect=ascii_default_open):
            w = W.Worker("win-pc", standalone=True)
            os.makedirs(w.p.queues, exist_ok=True)
            W.write(w.p.status, json.dumps({
                "t": 1000.0,
                "running": [{"root": r"C:\数据\项目", "queue": "q.txt", "name": "训练1", "pid": 1234, "why": "运行中"}],
            }, ensure_ascii=False))
            self.assertIn("运行中", W.read(w.p.status))
            w.load_prev()
            self.assertIn((r"C:\数据\项目", "q.txt", "训练1", 1234), w.prev)

            W.append_jsonl(w.p.events, {"t": 1000, "kind": "worker", "msg": "中文事件：测试"})
            self.assertEqual(W.load_jsonl(w.p.events)[-1]["msg"], "中文事件：测试")

            W.write(os.path.join(w.p.queues, "q1.json"), json.dumps({
                "root": r"C:\数据\项目", "jobs": "q.txt", "project": "项目甲",
            }, ensure_ascii=False))
            got_regs = W.regs(w.p.queues)
            self.assertEqual(len(got_regs), 1)
            self.assertEqual(got_regs[0][1]["project"], "项目甲")

            W.write(w.p.overrides, json.dumps([{"kind": "pause", "target": "项目甲", "until": None}], ensure_ascii=False))
            self.assertEqual(len(w.load_overrides()), 1)
            w.wlog("中文日志行")


class WindowsReviewRegressionTest(unittest.TestCase):
    def test_replace_waits_for_old_worker_without_force_terminate(self):
        """Windows run --replace 超过 15 秒也不得 TerminateProcess 强杀旧 worker，防止未 detach 误杀在跑任务。"""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            work = Path(td) / "work"
            home.mkdir()
            work.mkdir()
            now_box = [1000.0]
            alive_calls = [0]

            def fake_sleep(dt):
                now_box[0] += dt

            def fake_alive(pid, words=()):
                # 前 50 次（模拟 25 秒，> 旧 15 秒上限）旧 worker 仍在处理 nvidia-smi，随后优雅退出
                alive_calls[0] += 1
                return alive_calls[0] <= 50

            with mock.patch.object(W.common, "HOME", str(home)), \
                 mock.patch.object(W.common, "DATA_ROOT", str(work)), \
                 mock.patch.object(W.common, "SLOTS", str(home / "slots")), \
                 mock.patch.object(OS, "is_windows", return_value=True), \
                 mock.patch.object(W.common.time, "time", side_effect=lambda: now_box[0]), \
                 mock.patch.object(W.common.time, "sleep", side_effect=fake_sleep), \
                 mock.patch.object(W.common, "alive", side_effect=fake_alive), \
                 mock.patch.object(OS, "_win_terminate_pid") as m_term, \
                 mock.patch.object(OS, "stop_worker_process") as m_stop_req, \
                 mock.patch.object(OS, "stop_requested", return_value=True), \
                 mock.patch.object(W.measure, "host_info", return_value={"os": "windows", "started": 900}), \
                 mock.patch.object(W.Worker, "tick", return_value=None):
                w = W.Worker("win-host", standalone=True)
                os.makedirs(w.p.dir, exist_ok=True)
                W.write(w.p.pid, "99999")
                detach_called = []
                w._detach_win_jobs = lambda: detach_called.append(True)
                rc = w.run(replace=True)

            self.assertEqual(rc, 0)
            m_stop_req.assert_called_once()
            m_term.assert_not_called()
            self.assertGreater(alive_calls[0], 50)
            self.assertEqual(detach_called, [True])

    def test_queue_state_conflict_windows_case_insensitive_and_samefile(self):
        """Windows 路径语义下仅大小写不同的 QUEUE_STATE 必须检出冲突，且同目录软链别名经 samefile 检出。"""
        with tempfile.TemporaryDirectory() as td:
            qdir = Path(td) / "queues"
            qdir.mkdir()
            root = Path(td) / "proj"
            root.mkdir()
            (root / "q1.txt").write_text("j1|echo 1\n", encoding="utf-8")
            (root / "q2.txt").write_text("j2|echo 2\n", encoding="utf-8")
            (root / "q1.env").write_text("QUEUE_STATE=results/state\n", encoding="utf-8")
            (root / "q2.env").write_text("QUEUE_STATE=results/STATE\n", encoding="utf-8")
            (qdir / "r1.json").write_text(json.dumps({
                "root": str(root), "jobs": "q1.txt", "project": "p1",
            }), encoding="utf-8")

            # 1) 模拟 Windows（os.name == "nt"）：results/state 与 results/STATE 判为同一状态目录冲突
            with mock.patch.object(P.os, "name", "nt"):
                q2 = W.load_queue({"_slug": "r2", "root": str(root), "jobs": "q2.txt", "project": "p1"})
                err = W.queue_state_conflict(q2, "win-pc", {"win-pc": str(qdir)})
                self.assertIsNotNone(err)
                self.assertIn("状态目录", err)

                # 同一清单仅大小写不同不算冲突
                self.assertTrue(W.same_list({"root": r"C:\Work\Proj", "jobs": "Q1.txt"}, r"c:\work\proj", "q1.txt"))

            # 2) POSIX 下存在不同路径名指向同一目录（软链别名）：经 os.path.samefile 检出冲突
            real_state = root / "results" / "state"
            real_state.mkdir(parents=True)
            alias_state = root / "results" / "alias_state"
            alias_state.symlink_to(real_state, target_is_directory=True)
            (root / "q2.env").write_text("QUEUE_STATE=results/alias_state\n", encoding="utf-8")
            q2_alias = W.load_queue({"_slug": "r2", "root": str(root), "jobs": "q2.txt", "project": "p1"})
            err_alias = W.queue_state_conflict(q2_alias, "linux-pc", {"linux-pc": str(qdir)})
            self.assertIsNotNone(err_alias)
            self.assertIn("状态目录", err_alias)

    def test_scan_units_and_scan_unit_skip_windows_ntfs_junction(self):
        """模拟 Windows NTFS junction（S_ISDIR=True 但 st_file_attributes 含 REPARSE_POINT=0x0400）：绝不递归进入。"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "work"
            proj = root / "projects"
            real_sub = proj / "good"
            junc_sub = proj / "junction_to_outside"
            real_sub.mkdir(parents=True)
            junc_sub.mkdir(parents=True)
            (real_sub / "ok.bin").write_bytes(b"a" * 1024)
            (junc_sub / "huge_outside.bin").write_bytes(b"b" * 99999)

            class FakeStat:
                def __init__(self, real_st, reparse=False):
                    self.st_mode = real_st.st_mode
                    self.st_dev = real_st.st_dev
                    self.st_ino = real_st.st_ino
                    self.st_nlink = real_st.st_nlink
                    self.st_size = real_st.st_size
                    self.st_mtime = real_st.st_mtime
                    self.st_ctime = real_st.st_ctime
                    self.st_file_attributes = 0x0410 if reparse else 0x0010

            class FakeEntry:
                def __init__(self, real_e):
                    self._e = real_e
                    self.name = real_e.name
                    self.path = real_e.path

                def is_dir(self, follow_symlinks=True):
                    # 复现 CPython Windows 行为：NTFS junction 的 is_dir(follow_symlinks=False) 仍返回 True
                    return self._e.is_dir(follow_symlinks=follow_symlinks)

                def stat(self, follow_symlinks=True):
                    st = self._e.stat(follow_symlinks=follow_symlinks)
                    return FakeStat(st, reparse=(self.name == "junction_to_outside"))

            real_scandir = os.scandir

            def fake_scandir(p):
                return [FakeEntry(e) for e in real_scandir(p)]

            with mock.patch.object(os, "scandir", side_effect=fake_scandir):
                units = W.scan_units(str(root), (), W.Pace(1000))
                self.assertIn(W.norm_path(str(real_sub)), units)
                self.assertNotIn(W.norm_path(str(junc_sub)), units)

                res = W.scan_unit(str(proj), 1000.0, W.Pace(1000))
                self.assertEqual(res["n"], 1)
                self.assertEqual(res["b"], 1024)

            # 入口本身就是重解析点时直接返回空统计
            with mock.patch.object(OS, "is_reparse_point", return_value=True):
                empty = W.scan_unit(str(junc_sub), 1000.0, W.Pace(1000))
                self.assertEqual(empty["n"], 0)
                self.assertEqual(empty["b"], 0)

    def test_job_procs_winjob_extra_pids_preserves_slot_exclusivity(self):
        """外层清单 WinJob 含内层 slot 进程时，job_procs(extra_pids=...) 必须保持 slot 独占，绝不重复归属给外层清单。"""
        procs = {
            10: {"ppid": 1, "pgid": 10, "sid": 10},       # worker 自身
            100: {"ppid": 10, "pgid": 100, "sid": 10},    # 外层清单任务根
            105: {"ppid": 1, "pgid": 100, "sid": 10},     # 外层清单的脱壳孤儿子进程（仅靠 WinJob 追踪）
            200: {"ppid": 100, "pgid": 200, "sid": 10},   # 外层清单内发起的 slot 单元根
            201: {"ppid": 200, "pgid": 200, "sid": 10},   # slot 单元的子进程
        }
        q_job = {"kind": "queue", "pid": 100, "name": "outer"}
        s_job = {"kind": "slot", "pid": 200, "name": "inner_slot"}
        # Windows 上内层 slot 及其子进程也继承在外层清单的 WinJob 中
        mine = W.job_procs(procs, [q_job, s_job], self_pid=10, extra_pids={100: [100, 105, 200, 201]})
        self.assertEqual(set(mine[id(s_job)]), {200, 201})
        self.assertEqual(set(mine[id(q_job)]), {100, 105})
        self.assertTrue(set(mine[id(s_job)]).isdisjoint(mine[id(q_job)]))

    def test_win_scan_procs_sets_hpid_for_gpu_owners(self):
        """Windows 进程表必须写入 hpid=pid，确保 gpu_owners 将训练进程正确归属为 job 而非 other。"""
        k32 = _FakeKernel32()
        k32.proc_list = [
            (200, 10, "powershell.exe", 200 * 100000, 300 * 100000, 50 * 1024 * 1024, 1700000000),
            (201, 200, "python.exe", 800 * 100000, 1200 * 100000, 2048 * 1024 * 1024, 1700000001),
        ]
        procs = OS.win_scan_procs(k32=k32, psapi=k32)
        self.assertEqual(procs[200]["hpid"], 200)
        self.assertEqual(procs[201]["hpid"], 201)
        j = {"kind": "queue", "pid": 200, "name": "train", "project": "p1", "gpus": ["GPU-0"]}
        mine = W.job_procs(procs, [j], self_pid=10)
        gp = W.gpu_owners(
            [(201, 8192.0, "GPU-0")],
            procs,
            {pid: j for pid in mine[id(j)]},
            None,
            no_ka=True,
        )
        self.assertEqual(len(gp), 1)
        self.assertEqual(gp[0]["owner"], "job")
        self.assertIs(gp[0]["_j"], j)

    def test_win_measure_preserves_parent_cpu_delta_when_child_exits(self):
        """Windows 子进程退出不向父进程累加 CPU：按 (pid, start) 逐成员差分，父进程增量不被抵消为 0。"""
        with tempfile.TemporaryDirectory() as td, _iso_win_worker(td):
            w = W.Worker("win-pc", standalone=True)
            j = {"kind": "queue", "pid": 200, "name": "train", "project": "p1", "gpus": [], "t0": 1000.0}
            # 第 1 拍：父进程累计 10s (1000 ticks)，DataLoader 子进程累计 100s (10000 ticks)
            procs1 = {
                200: {"comm": "python.exe", "state": "R", "ppid": 10, "pgid": 200, "sid": None,
                      "ticks": 1000, "hpid": 200, "rss": 1024 * 1024, "start": 500001},
                201: {"comm": "python.exe", "state": "R", "ppid": 200, "pgid": 201, "sid": None,
                      "ticks": 10000, "hpid": 201, "rss": 1024 * 1024, "start": 500002},
            }
            w.measure(j, [200, 201], procs1, [], {}, {}, [j], 1010.0)
            # 第 2 拍（+10s）：子进程 201 已退出，父进程 200 累计升至 20s (2000 ticks)
            procs2 = {
                200: {"comm": "python.exe", "state": "R", "ppid": 10, "pgid": 200, "sid": None,
                      "ticks": 2000, "hpid": 200, "rss": 1024 * 1024, "start": 500001},
            }
            w.measure(j, [200], procs2, [], {}, {}, [j], 1020.0)
            self.assertAlmostEqual(j["use"]["cpu_s"], 10.0, places=2)
            self.assertAlmostEqual(j["use"]["cores"], 1.0, places=2)

    def test_resume_process_threads_only_resumes_target_pid(self):
        """resume_process_threads 仅恢复目标 PID 所属线程，不触碰其他进程线程。"""
        resumed_tids = []

        class FakeThreadK32:
            def __init__(self):
                self._threads = [(1001, 4567), (1002, 9999), (1003, 4567)]
                self._idx = 0
                self._opened = {}

            def CreateToolhelp32Snapshot(self, flags, pid):
                self.snap_flags = flags
                self._idx = 0
                return 77

            def _fill(self, ptr):
                if self._idx >= len(self._threads):
                    return 0
                tid, owner = self._threads[self._idx]
                self._idx += 1
                te = ptr._obj
                te.th32ThreadID = tid
                te.th32OwnerProcessID = owner
                return 1

            def Thread32First(self, snap, ptr):
                return self._fill(ptr)

            def Thread32Next(self, snap, ptr):
                return self._fill(ptr)

            def OpenThread(self, access, inherit, tid):
                h = 5000 + tid
                self._opened[h] = tid
                return h

            def ResumeThread(self, h):
                resumed_tids.append(self._opened[h.value])
                return 1

            def CloseHandle(self, h):
                return 1

        fk = FakeThreadK32()
        n = OS.resume_process_threads(4567, k32=fk)
        self.assertEqual(fk.snap_flags, OS.TH32CS_SNAPTHREAD)
        self.assertEqual(n, 2)
        self.assertEqual(resumed_tids, [1001, 1003])


class WindowsTaskScriptContractTest(unittest.TestCase):
    def test_install_and_uninstall_scripts_exist_and_cover_security_and_modes(self):
        inst = (REPO_ROOT / "tools" / "win" / "install-worker-task.ps1").read_text(encoding="utf-8")
        uninst = (REPO_ROOT / "tools" / "win" / "uninstall-worker-task.ps1").read_text(encoding="utf-8")
        for needle in (
            "UserLogon", "MachineBoot",
            "S-1-5-18", "S-1-5-32-544", "ReparsePoint",
            "Assert-NoReparseChain", "Protect-TrustedDir", "Grant-ServiceStateDir", "$svcSid", r"C:\ProgramData\labmon\runtime",
            "ExecutionTimeLimit ([TimeSpan]::Zero)", "RestartCount 999",
            "DontStopIfGoingOnBatteries", "LABMON_NO_KA", "LABMON_LOW_PRIORITY",
            "-AgentScript", "-ServerUrl", "-TokenFile", "-CaCert", "-TlsServerName", "-AtStartupS4U",
        ):
            self.assertIn(needle, inst, f"install-worker-task.ps1 缺少关键配置：{needle}")
        for needle in (
            "UserLogon", "MachineBoot", "Unregister-ScheduledTask",
            "stop.req", "stopped", r"C:\ProgramData\labmon\runtime",
            "Get-Process -Id $targetPid", "$WaitSeconds", "$ForceStop",
        ):
            self.assertIn(needle, uninst, f"uninstall-worker-task.ps1 缺少关键逻辑：{needle}")
        self.assertNotIn("Start-Sleep -Seconds 2", uninst)

    def test_install_script_fixes_openssh_identity_tls_sni_and_s4u_startup(self):
        """Issue #416 回归：UserLogon 改用 WindowsIdentity 解析当前账户，支持 -TlsServerName 校验透传与 -AtStartupS4U。"""
        inst = (REPO_ROOT / "tools" / "win" / "install-worker-task.ps1").read_text(encoding="utf-8")
        # 1. 不再拼 $env:USERDOMAIN\$env:USERNAME，避免 OpenSSH 下 WORKGROUP 触发 0x80070534
        self.assertNotIn("$env:USERDOMAIN", inst)
        self.assertIn("[System.Security.Principal.WindowsIdentity]::GetCurrent().Name", inst)
        # 2. -TlsServerName 参数校验（禁换行/空白）并透传 --tls-server-name
        self.assertIn("[string]$TlsServerName = ''", inst)
        self.assertIn(r"($TlsServerName -match '[\r\n\s]')", inst)
        self.assertIn("'--tls-server-name'", inst)
        self.assertIn("(PsQuote $TlsServerName)", inst)
        # 3. -AtStartupS4U 在 UserLogon 下配置 AtStartup + S4U + RunLevel Highest
        self.assertIn("[switch]$AtStartupS4U", inst)
        m = re.search(r"if\s*\(\$AtStartupS4U\)\s*\{(.+?)\}\s*else\s*\{", inst, re.S)
        self.assertIsNotNone(m, "install-worker-task.ps1 缺少 -AtStartupS4U 分支")
        s4u_block = m.group(1)
        self.assertIn("New-ScheduledTaskTrigger -AtStartup", s4u_block)
        self.assertIn("New-ScheduledTaskPrincipal -UserId $curUser -LogonType S4U -RunLevel Highest", s4u_block)

    def test_write_mask_excludes_read_and_execute_bits_and_intro_synced(self):
        """$writeMask 绝不并入含读取/执行位的 Modify/FullControl，且介绍页同步原生 Windows 支持。"""
        inst = (REPO_ROOT / "tools" / "win" / "install-worker-task.ps1").read_text(encoding="utf-8")
        m = re.search(r"\$writeMask\s*=(.+?)\n\s*\$pyChain", inst, re.S)
        self.assertIsNotNone(m)
        mask_block = m.group(1)
        self.assertNotIn("FileSystemRights]::Modify", mask_block)
        self.assertNotIn("FileSystemRights]::FullControl", mask_block)
        for bit in ("Write", "Delete", "DeleteSubdirectoriesAndFiles", "ChangePermissions", "TakeOwnership"):
            self.assertIn(f"FileSystemRights]::{bit}", mask_block)
        # Python 路径校验必须采用白名单核验所有者与所有写权限主体，而非仅黑名单 3 个公共组
        self.assertNotIn("$untrustedWriteSids", inst)
        self.assertIn("$trustedPyOwnerSids", inst)
        self.assertIn("$trustedPyWriteSids", inst)
        self.assertIn("InheritOnly", inst)
        # 按 .NET FileSystemRights 位值验证：Users 的 ReadAndExecute 与 $writeMask 无交集，Modify/FullControl/Write 有交集
        read_and_execute = 0x200A9
        write_mask = 0x00000116 | 0x00010000 | 0x00000040 | 0x00040000 | 0x00080000
        self.assertEqual(read_and_execute & write_mask, 0)
        self.assertNotEqual(0x000301BF & write_mask, 0)   # Modify
        self.assertNotEqual(0x001F01FF & write_mask, 0)   # FullControl
        self.assertNotEqual(0x00000116 & write_mask, 0)   # Write

        intro = (REPO_ROOT / "docs" / "intro.html").read_text(encoding="utf-8")
        self.assertIn("原生 Windows", intro)
        self.assertIn("install-worker-task.ps1", intro)
        self.assertIn("docs/deploy.md#原生-windows-worker-常驻计划任务", intro)


class WindowsDotenvCaseAndPyPathTest(unittest.TestCase):
    """Issue #420：原生 Windows .env 大小写规范合并与 PY 所属环境 Path 自动注入回归测试。"""

    def test_windows_case_insensitive_merge_and_expand(self):
        with mock.patch.dict(os.environ, {"LABMON_OS": "windows"}, clear=False):
            base = {"Path": r"C:\Windows\System32;C:\Tools", "SystemRoot": r"C:\Windows"}
            txt = (
                "PATH=C:\\MyBin;$PATH\r\n"
                "ALT_PATH=\"$Path;C:\\Extra\"\r\n"
                "SYS=${systemroot}\\Temp\r\n"
                "FOO=first\r\n"
                "foo=second\r\n"
            )
            got = OS.parse_dotenv(txt, base)
            # 保留已有规范键名 Path，不产生 Path 与 PATH 双键冲突
            self.assertIn("Path", got)
            self.assertNotIn("PATH", got)
            self.assertEqual(got["Path"], r"C:\MyBin;C:\Windows\System32;C:\Tools")
            self.assertEqual(got["ALT_PATH"], r"C:\MyBin;C:\Windows\System32;C:\Tools;C:\Extra")
            self.assertEqual(got["SYS"], r"C:\Windows\Temp")
            # 同文件内不同大小写键合并为单键
            self.assertEqual(got["FOO"], "second")
            self.assertNotIn("foo", got)
            # 所有键的小写形式必须唯一
            self.assertEqual(len({k.lower() for k in got}), len(got))

            # merge_env 对输入自带的大小写冲突键也做规范消重
            merged = OS.merge_env({"Path": r"C:\A", "PATH": r"C:\B"}, {"path": r"C:\C"})
            self.assertEqual(merged, {"Path": r"C:\C"})

    def test_posix_dotenv_stays_case_sensitive_and_no_py_inject(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.dict(os.environ, {"LABMON_OS": "linux"}, clear=False):
            py = Path(td) / "env" / "python.exe"
            py.parent.mkdir(parents=True)
            py.write_text("", encoding="utf-8")
            got = OS.parse_dotenv("PATH=/usr/local/bin:$Path\nFOO=1\nfoo=2\n", {"Path": "/orig"})
            self.assertEqual(got["Path"], "/orig")
            self.assertEqual(got["PATH"], "/usr/local/bin:/orig")
            self.assertEqual(got["FOO"], "1")
            self.assertEqual(got["foo"], "2")
            # POSIX 下 inject_py_path 零副作用
            before = {"PATH": "/usr/bin", "PY": str(py)}
            after = OS.inject_py_path(dict(before))
            self.assertEqual(after, before)

    def test_inject_py_path_conda_venv_dedup_and_guards(self):
        with tempfile.TemporaryDirectory() as td, \
                mock.patch.dict(os.environ, {"LABMON_OS": "windows", "LABMON_WIN_SHELL": "powershell"}, clear=False):
            root = Path(td)
            # 1) Conda 环境：含 python.exe、Scripts、Library/bin
            conda_dir = root / "miniconda" / "envs" / "pt24"
            conda_scripts = conda_dir / "Scripts"
            conda_lib_bin = conda_dir / "Library" / "bin"
            conda_scripts.mkdir(parents=True)
            conda_lib_bin.mkdir(parents=True)
            conda_py = conda_dir / "python.exe"
            conda_py.write_text("", encoding="utf-8")

            ef = root / "q.env"
            # 原 Path 中已包含不同大小写与尾斜杠的 Scripts，验证去重前置且保留系统目录
            dup_scripts = str(conda_scripts).upper() + "/"
            ef.write_text(f"PY={conda_py}\nDATA_DIR=D:\\datasets\n", encoding="utf-8")
            base = {"Path": f"{dup_scripts};C:\\Windows\\System32"}
            _, job_env, _ = OS.build_job_command("j1", "& $env:PY train.py", str(ef), str(root / "j1.rc"), env=base)
            self.assertIn("Path", job_env)
            self.assertNotIn("PATH", job_env)
            parts = job_env["Path"].split(";")
            self.assertEqual(parts[:3], [str(conda_dir), str(conda_scripts), str(conda_lib_bin)])
            self.assertEqual(parts[3:], [r"C:\Windows\System32"])
            self.assertEqual(job_env["DATA_DIR"], r"D:\datasets")

            # 2) venv / uv 环境（.venv/Scripts/python.exe）与相对 QUEUE_ROOT 路径 + env_of 一致性
            proj = root / "work" / "projects" / "p_win"
            venv_scripts = proj / ".venv" / "Scripts"
            venv_scripts.mkdir(parents=True)
            venv_py = venv_scripts / "python.exe"
            venv_py.write_text("", encoding="utf-8")
            (proj / "queues").mkdir(parents=True)
            (proj / "queues" / "q.txt").write_text("j1|python train.py\n", encoding="utf-8")
            (proj / "queues" / "q.env").write_text("py=.venv/Scripts/python.exe\n", encoding="utf-8")
            q = W.load_queue({"_slug": "s_win", "root": str(proj), "jobs": "queues/q.txt", "project": "p_win"})
            with mock.patch.dict(os.environ, {"Path": r"C:\Windows\System32"}, clear=False):
                # 清理可能从 macOS/Linux 宿主继承的 PATH 以便精确断言
                os.environ.pop("PATH", None)
                q_env = W.env_of(q)
            self.assertIn("Path", q_env)
            self.assertNotIn("PATH", q_env)
            q_parts = q_env["Path"].split(";")
            self.assertEqual(P.path_key(q_parts[0], casefold=True), P.path_key(str(venv_scripts), casefold=True))
            self.assertIn(r"C:\Windows\System32", q_parts)

            # 3) 边界保护：PY 缺失、文件不存在、或非 python.exe 时不修改 Path
            for bad_py in ("", str(root / "missing" / "python.exe"), str(root / "tool.bat")):
                if bad_py.endswith(".bat"):
                    Path(bad_py).write_text("@echo hi\n", encoding="utf-8")
                src = {"Path": r"C:\Windows\System32", "PY": bad_py}
                out = OS.inject_py_path(src)
                self.assertEqual(out["Path"], r"C:\Windows\System32")


class WindowsNoWindowPopupTest(unittest.TestCase):
    """Issue #480：原生 Windows UserLogon 消除每 15s 终端黑框回归测试。"""

    def test_measure_smi_passes_create_no_window_on_windows(self):
        seen = []

        def fake_run(cmd, **kw):
            seen.append((cmd, kw))
            r = mock.Mock()
            r.returncode = 0
            r.stdout = "0, 10\n"
            return r

        with mock.patch.dict(os.environ, {"LABMON_OS": "windows"}, clear=False), \
             mock.patch.object(W.measure.subprocess, "run", side_effect=fake_run):
            rows = W.smi("gpu", "index,utilization.gpu")
        self.assertEqual(rows, [["0", "10"]])
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][1].get("creationflags"), OS.CREATE_NO_WINDOW)

        seen.clear()
        with mock.patch.dict(os.environ, {"LABMON_OS": "linux"}, clear=False), \
             mock.patch.object(W.measure.subprocess, "run", side_effect=fake_run):
            W.smi("gpu", "index,utilization.gpu")
        self.assertEqual(len(seen), 1)
        self.assertNotIn("creationflags", seen[0][1])

    def test_probe_sh_passes_create_no_window_on_windows(self):
        from labmon import probe as PR

        seen = []

        def fake_run(cmd, **kw):
            seen.append((cmd, kw))
            r = mock.Mock()
            r.returncode = 0
            r.stdout = "ok\n"
            return r

        with mock.patch.object(PR.os, "name", "nt"), \
             mock.patch.object(PR.subprocess, "run", side_effect=fake_run):
            rc, out = PR.sh("nvidia-smi --version")
        self.assertEqual((rc, out), (0, "ok\n"))
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0][1].get("creationflags"), 0x08000000)

        seen.clear()
        with mock.patch.object(PR.os, "name", "posix"), \
             mock.patch.object(PR.subprocess, "run", side_effect=fake_run):
            PR.sh("nvidia-smi --version")
        self.assertEqual(len(seen), 1)
        self.assertNotIn("creationflags", seen[0][1])

    def test_install_script_pythonw_order_and_blocking_wrapper(self):
        inst = (REPO_ROOT / "tools" / "win" / "install-worker-task.ps1").read_text(encoding="utf-8")
        # 1. 优先探测同目录 pythonw.exe，且切换必须位于 MachineBoot 重解析点与 ACL 白名单校验之前
        pos_pyw = inst.find("Join-Path (Split-Path -Parent $PythonExe) 'pythonw.exe'")
        pos_reparse = inst.find("Assert-NoReparseChain $PythonExe")
        pos_acl = inst.find("$trustedPyOwnerSids")
        self.assertGreater(pos_pyw, 0, "install-worker-task.ps1 缺少同目录 pythonw.exe 探测")
        self.assertGreater(pos_reparse, pos_pyw, "pythonw.exe 切换必须在 Assert-NoReparseChain $PythonExe 之前完成")
        self.assertGreater(pos_acl, pos_pyw, "pythonw.exe 切换必须在 ACL 白名单校验之前完成")
        self.assertIn("$usePythonw = (([IO.Path]::GetFileName($PythonExe)) -ieq 'pythonw.exe')", inst)

        # 2. 使用 pythonw.exe 时包装脚本必须阻塞等待退出并透传退出码，且正确转义含空格/引号参数
        m = re.search(r"if\s*\(\$usePythonw\)\s*\{(.+?)\}\s*else\s*\{(.+?)\}", inst, re.S)
        self.assertIsNotNone(m, "install-worker-task.ps1 缺少 $usePythonw 包装执行分支")
        pyw_branch, py_branch = m.group(1), m.group(2)
        for needle in (
            "Quote-WinArg",
            "System.Diagnostics.ProcessStartInfo",
            "$psi.UseShellExecute = $false",
            "$psi.CreateNoWindow = $true",
            "[System.Diagnostics.Process]::Start($psi)",
            "$proc.WaitForExit()",
            "exit $proc.ExitCode",
        ):
            self.assertIn(needle, pyw_branch, f"$usePythonw 分支缺少关键阻塞/转义逻辑：{needle}")
        self.assertNotIn("& $py @argsList", pyw_branch)
        self.assertIn("& $py @argsList", py_branch)
        self.assertIn("exit $LASTEXITCODE", py_branch)


if __name__ == "__main__":
    unittest.main()

"""用量采样与归属（Usage）、主机压力（Press）、IO 让路与磁盘扫描节奏测试。"""
from __future__ import annotations

import json
import os
import signal
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path
from types import SimpleNamespace

_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent, _HERE.parent.parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from fixtures import Clock, running_job, usage_row, worker_module  # noqa: E402
from helpers import UnitBase  # noqa: E402


class UsageTest(unittest.TestCase):
    """用假 /proc、假 cgroup 与假 nvidia-smi 核对主机现状与每个任务的用量归属。"""

    def proc(self, pid, comm, sid, hpid, ticks=0, pss_kb=None, start=0, ppid=1, pgid=None):
        d = self.p / str(pid)
        d.mkdir(exist_ok=True)
        f = ["S", str(ppid), str(sid if pgid is None else pgid), str(sid)] + ["0"] * 7 + [str(ticks), "0", "0", "0"] + ["0"] * 4 + [str(start)]
        (d / "stat").write_text(f"{pid} ({comm}) " + " ".join(f) + " 0 0\n")
        (d / "sched").write_text(f"{comm} ({hpid}, #threads: 1)\n---\n")
        (d / "cmdline").write_text(comm)
        if pss_kb is not None:
            (d / "smaps").write_text(f"Rss: {pss_kb * 2} kB\nPss: {pss_kb} kB\nPss: {pss_kb} kB\n")

    def test_sample_attributes_memory_and_gpu(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            self.p = d / "proc"
            self.p.mkdir()
            (self.p / "stat").write_text("cpu 1 2 3\nbtime 1000\n")
            self.proc(1, "sh", 1, 44101, start=500)          # 容器的 PID 1：启动于开机后 5 秒（CLK_TCK=100）
            self.proc(100, "bash", 100, 5100)                  # 任务会话：bash 加一个 python
            self.proc(101, "python", 100, 5101, ticks=300, pss_kb=512 * 1024)
            self.proc(200, "python2", 200, 5200)               # 容器里别的进程
            self.proc(300, "python", 300, 5300)
            (self.p / "300" / "cmdline").write_text("python\0train_keep_alive.py")
            self.proc(400, "sup", 400, 5400, pss_kb=50 * 1024)     # 登记成清单任务的监督进程，它起的单元（slot）在同一会话里
            self.proc(401, "unit", 400, 5401, pss_kb=256 * 1024, ppid=400)
            cgm = d / "cg" / "memory"
            cgm.mkdir(parents=True)
            (cgm / "memory.limit_in_bytes").write_text(str(122 * 2 ** 30))
            (cgm / "memory.usage_in_bytes").write_text(str(10 * 2 ** 30))
            (cgm / "memory.stat").write_text(f"total_rss {3 * 2 ** 30}\ntotal_shmem {2 ** 30}\ntotal_active_file {4 * 2 ** 30}\ntotal_inactive_file {2 * 2 ** 30}\n")
            (cgm / "memory.failcnt").write_text("3")
            (d / "cg" / "cpu").mkdir()
            (d / "cg" / "cpu" / "cpu.cfs_quota_us").write_text("1700000")
            (d / "cg" / "cpu" / "cpu.cfs_period_us").write_text("100000")
            m = worker_module(d, LABMON_PROC=str(self.p), LABMON_CGROUP=str(d / "cg"))
            env = {"LABMON_GPUS": "GPU-aaa:20000:48000:77",
                   "LABMON_GPU_APPS": "5101:2048:GPU-aaa,5200:1000:GPU-aaa,5300:6886:GPU-aaa,7777:18066:GPU-aaa"}
            os.environ.update(env)
            try:
                w = m.Worker("t")
                q = {"key": "k", "root": "/r", "jobs": "jobs/q.txt", "state": str(d / "st")}
                w.running["k"] = {"name": "j", "pid": 100, "t0": time.time(), "q": q, "gpus": ["GPU-aaa"], "vram": 0.0}
                w.running["s"] = {"name": "sup", "pid": 400, "t0": time.time(), "q": q, "gpus": [], "vram": 0.0}
                w.running["u"] = {"name": "unit", "kind": "slot", "pid": 401, "t0": time.time(), "gpus": [], "vram": 0.0}
                w.sample([])
                w.sample([])                      # 第二轮才有区间：核数与所用卡的平均利用率
            finally:
                for k in env:
                    os.environ.pop(k)
            u = w.running["k"]["use"]
            self.assertEqual((u["ram"], u["vram"], u["nproc"]), (1.0, 2048.0, 2))   # PSS 之和，不重复计 RSS
            self.assertEqual(u["util_mean"], 77)
            self.assertEqual(len(w.uwin["GPU-aaa"]), 0)                         # 保活占着这张卡：利用率不进近 10 分钟的样本
            self.assertEqual(u["with_gpu"], ["GPU 保活", "PID 5200（python2）", "PID 7777（labmon 之外）"])
            owners = {g["hpid"]: (g["owner"], g["pid"]) for g in w.gprocs}
            self.assertEqual(owners, {5101: ("job", 101), 5200: ("other", 200), 5300: ("keepalive", 300), 7777: ("other", None)})
            h = w.info
            self.assertEqual((h["mem"]["limit"], h["mem"]["used"], h["mem"]["anon"], h["mem"]["failcnt"]), (122.0, 8.0, 4.0, 3.0))
            self.assertEqual((w.running["s"]["use"]["ram"], w.running["u"]["use"]["ram"]), (0.1, 0.5))   # 单元的内存只记在单元上
            self.assertAlmostEqual(w.other["ram"], 2.4, 1)  # 收不回的 4 − 我们的 1 + 0.1 + 0.5：活跃页缓存不记到别人头上（按工作集是 7）
            self.assertEqual(h["cpu_quota"], 17.0)
            self.assertEqual(h["started"], 1005.0)
            self.assertEqual(h["gpus"][0]["used"], 28000.0)

    def test_sample_orphan_pgid_worker_attributed_to_job(self):
        """#196：中间进程退出后工作进程脱壳成 ppid=1、仍在独立 pgid=root_pid 内时，CPU/内存/GPU 均正确归属任务，不漏计进 other_cpu。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            self.p = d / "proc"
            self.p.mkdir()
            (self.p / "stat").write_text("cpu 1 2 3\nbtime 1000\n")
            self.proc(1, "sh", 1, 44101, start=500)
            # 独立进程组的单元任务（pid=100, pgid=100, sid=50）：中间进程已退，工作进程 102 脱壳（ppid=1, pgid=100），其子进程 103 改了 pgid=103
            self.proc(100, "wrapper", 50, 5100, ticks=0, pss_kb=5 * 1024, ppid=1, pgid=100)
            self.proc(102, "worker", 50, 5102, ticks=0, pss_kb=1024 * 1024, ppid=1, pgid=100)
            self.proc(103, "helper", 50, 5103, ticks=0, pss_kb=512 * 1024, ppid=102, pgid=103)
            cgm = d / "cg" / "memory"
            cgm.mkdir(parents=True)
            (cgm / "memory.limit_in_bytes").write_text(str(64 * 2 ** 30))
            (cgm / "memory.usage_in_bytes").write_text(str(4 * 2 ** 30))
            (cgm / "memory.stat").write_text("total_active_file 0\ntotal_inactive_file 0\n")
            cgc = d / "cg" / "cpu"
            cgc.mkdir()
            (cgc / "cpu.cfs_quota_us").write_text("1700000")
            (cgc / "cpu.cfs_period_us").write_text("100000")
            cga = d / "cg" / "cpuacct"
            cga.mkdir()
            (cga / "cpuacct.usage").write_text("0")
            m = worker_module(d, LABMON_PROC=str(self.p), LABMON_CGROUP=str(d / "cg"))
            clk = os.sysconf("SC_CLK_TCK")
            env = {"LABMON_GPUS": "GPU-aaa:20000:48000:80", "LABMON_GPU_APPS": "5102:4096:GPU-aaa"}
            os.environ.update(env)
            now = [10000.0]
            old_time = m.time.time
            m.time.time = lambda: now[0]
            try:
                w = m.Worker("t")
                w.running["u"] = {"name": "job_a", "kind": "slot", "project": "p", "pid": 100, "t0": now[0], "gpus": ["GPU-aaa"], "use": {}}
                ps = m.scan_procs()
                self.assertEqual((ps[100]["pgid"], ps[102]["pgid"], ps[103]["pgid"]), (100, 100, 103))
                w.sample([])
                # 10 秒后：脱壳工作进程 102 跑了 15 核（150 CPU 秒），子进程 103 跑了 1 核（10 CPU 秒），容器总计 16 核
                now[0] += 10.0
                self.proc(102, "worker", 50, 5102, ticks=150 * clk, pss_kb=1024 * 1024, ppid=1, pgid=100)
                self.proc(103, "helper", 50, 5103, ticks=10 * clk, pss_kb=512 * 1024, ppid=102, pgid=103)
                (cga / "cpuacct.usage").write_text(str(160 * 10 ** 9))
                w.sample([])
            finally:
                m.time.time = old_time
                for k in env:
                    os.environ.pop(k)
            u = w.running["u"]["use"]
            self.assertEqual(u["nproc"], 3)
            self.assertAlmostEqual(u["cores"], 16.0, delta=0.1)
            self.assertAlmostEqual(u["ram"], 3.01, delta=0.05)     # 10 MiB + 2 GiB + 1 GiB（smaps 两段各 pss_kb）
            self.assertEqual(u["vram"], 4096.0)
            self.assertEqual({g["hpid"]: (g["owner"], g["pid"]) for g in w.gprocs}, {5102: ("job", 102)})
            self.assertLess(w.other["cpu"], 0.2)                   # 不再把 16 核误算成 labmon 之外
            self.assertAlmostEqual(w.other["ram"], 0.99, delta=0.1)

    def test_job_procs_safety_boundaries(self):
        """#196：slot 非独立 pgid 不误拉同组进程；不拉入 worker 自身；清单任务树内 setsid 子进程与监督进程下独立 pgid slot 均正确归集；无独立 sid 旧任务不误拉共享会话。"""
        with tempfile.TemporaryDirectory() as td:
            m = worker_module(Path(td))
            procs = {
                1: {"ppid": 0, "pgid": 1, "sid": 1},
                # worker 自身与临时子进程（如 nvidia-smi）
                50: {"ppid": 1, "pgid": 50, "sid": 50},
                51: {"ppid": 50, "pgid": 50, "sid": 50},
                # 场景 A：普通 slot 201 与 200/202 共享 pgid=200（非独立 pgid）
                200: {"ppid": 1, "pgid": 200, "sid": 200},
                201: {"ppid": 200, "pgid": 200, "sid": 200},
                202: {"ppid": 200, "pgid": 200, "sid": 200},
                203: {"ppid": 201, "pgid": 200, "sid": 200},
                # 场景 B：清单任务 100 下子进程 101 调了 setsid（sid=101），孙进程 102 在其下；另有脱壳孤儿 103（ppid=1, pgid=100, sid=100）
                100: {"ppid": 50, "pgid": 100, "sid": 100},
                101: {"ppid": 100, "pgid": 101, "sid": 101},
                102: {"ppid": 101, "pgid": 101, "sid": 101},
                103: {"ppid": 1, "pgid": 100, "sid": 100},
                # 场景 C：接管的旧 gpu_queue.sh 任务 300 与同会话 299/301 共享 sid=299、pgid=299
                299: {"ppid": 1, "pgid": 299, "sid": 299},
                300: {"ppid": 299, "pgid": 299, "sid": 299},
                301: {"ppid": 299, "pgid": 299, "sid": 299},
                302: {"ppid": 300, "pgid": 299, "sid": 299},
                # 场景 D：监督进程清单任务 400 启动带独立 pgid=401 的 slot 401，其脱壳进程 402（ppid=1, pgid=401, sid=400）归 slot 不归 400
                400: {"ppid": 50, "pgid": 400, "sid": 400},
                401: {"ppid": 400, "pgid": 401, "sid": 400},
                402: {"ppid": 1, "pgid": 401, "sid": 400},
            }
            j_slot = {"kind": "slot", "pid": 201}
            j_queue = {"kind": "queue", "pid": 100}
            j_ext = {"ext": True, "pid": 300}
            j_sup = {"kind": "queue", "pid": 400}
            j_sup_slot = {"kind": "slot", "pid": 401}
            res = m.job_procs(procs, [j_slot, j_queue, j_ext, j_sup, j_sup_slot], self_pid=50)
            self.assertEqual(set(res[id(j_slot)]), {201, 203})           # 不误拉 200、202
            self.assertEqual(set(res[id(j_queue)]), {100, 101, 102, 103})  # setsid 子进程与脱壳孤儿均纳入，不含 50/51
            self.assertEqual(set(res[id(j_ext)]), {300, 302})            # 不误拉共享会话的 299、301
            self.assertEqual(set(res[id(j_sup_slot)]), {401, 402})       # 独立 pgid slot 纳入脱壳进程 402
            self.assertEqual(set(res[id(j_sup)]), {400})                 # 监督进程不重复计 401、402
            # 即使某任务与 worker 共享 pgid/sid，也绝不拉入 worker 自身或临时子进程
            procs_w = {50: {"ppid": 1, "pgid": 50, "sid": 50}, 51: {"ppid": 50, "pgid": 50, "sid": 50},
                       52: {"ppid": 1, "pgid": 50, "sid": 50}}
            j_w = {"kind": "slot", "pid": 52}
            self.assertEqual(set(m.job_procs(procs_w, [j_w], self_pid=50)[id(j_w)]), {52})

    def test_guest_keepalive_tree_is_ours(self):
        """借来的主机（#29）：保活带两个 fork 出来的 DataLoader 子进程，整棵进程树的 PSS 都是我们的，不算对方的内存。
        对方在预留以内就照放；对方真超出预留时照旧整台不放，原因里的预留按原值写（5.3 不写成 5）。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            self.p = d / "proc"
            self.p.mkdir()
            (self.p / "stat").write_text("cpu 1 2 3\nbtime 1000\n")
            self.proc(1, "sh", 1, 44101)
            self.proc(300, "python", 300, 5300, pss_kb=256 * 1024)               # 保活主进程（GPU 上的那个），PSS 0.5 GiB（smaps 两段各 256 MiB）
            (self.p / "300" / "cmdline").write_text("python\0train_keep_alive.py")
            for c in (301, 302):                                                  # DataLoader 子进程：不在 nvidia-smi 的列表里
                self.proc(c, "python", 300, 0, pss_kb=128 * 1024, ppid=300)
            self.proc(400, "node", 400, 5400, pss_kb=2 * 1024 * 1024)             # 对方的 VS Code
            cgm = d / "cg" / "memory"
            cgm.mkdir(parents=True)
            (cgm / "memory.limit_in_bytes").write_text(str(61 * 2 ** 30))

            def mem(anon_gib):
                (cgm / "memory.usage_in_bytes").write_text(str(int((anon_gib + 13) * 2 ** 30)))
                (cgm / "memory.stat").write_text(f"total_active_file {10 * 2 ** 30}\ntotal_inactive_file {3 * 2 ** 30}\n")
            mem(6.0)                                                              # 收不回的 6 GiB = 对方 5 + 保活整棵树 1
            m = worker_module(d, LABMON_PROC=str(self.p), LABMON_CGROUP=str(d / "cg"))
            env = {"LABMON_GPUS": "GPU-aaa:42000:49140:90", "LABMON_GPU_APPS": "5300:6748:GPU-aaa"}
            os.environ.update(env)
            try:
                w = m.Worker("t")
                os.makedirs(w.p.dir)
                w.ovr = [{"kind": "guest", "target": "a1", "t": 0, "keep": {"vram": 2.0, "ram": 5.3, "cpu": 1.1, "hold": True}}]
                w.sample([])
                self.assertAlmostEqual(w.other["ram"], 5.0, 2)                    # 只扣主进程会是 5.5，超出 5.3
                self.assertNotIn("ram", w.back)
                self.assertIsNone(w.guest_block())
                mem(7.5)                                                          # 对方真涨到 6.5 GiB：连续两轮确认后整台不放
                w.sample([])
                w.sample([])
            finally:
                for k in env:
                    os.environ.pop(k)
            self.assertEqual(w.guest_block(), "借来的主机：内存：对方用 6.5 GiB，预留 5.3，暂不放行")

    def test_sticky_keepalive_yields_to_this_round(self):
        """沿用上一轮的保活根只给这一轮 nvidia-smi 里没有的 PID：对方另起、ka.sh 停不了的保活，漏读一轮 guest 指令时被认作 ka.sh 管的，
        下一轮读到指令、归回停不了的（owner other、ka 为真）。两类的内存都不算对方的（#37），核数归回停不了的那份（cpu_room 另扣）。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            self.p = d / "proc"
            self.p.mkdir()
            (self.p / "stat").write_text("cpu 1 2 3\nbtime 1000\n")
            self.proc(1, "sh", 1, 44101)
            self.proc(300, "python", 300, 5300, pss_kb=512 * 1024, start=777)     # 对方的保活：PSS 1 GiB
            (self.p / "300" / "cmdline").write_text("python\0/root/carol/train_keep_alive.py")
            cgm = d / "cg" / "memory"
            cgm.mkdir(parents=True)
            (cgm / "memory.limit_in_bytes").write_text(str(61 * 2 ** 30))
            (cgm / "memory.usage_in_bytes").write_text(str(int(19 * 2 ** 30)))      # 收不回的 6
            (cgm / "memory.stat").write_text(f"total_active_file {10 * 2 ** 30}\ntotal_inactive_file {3 * 2 ** 30}\n")
            m = worker_module(d, LABMON_PROC=str(self.p), LABMON_CGROUP=str(d / "cg"))
            os.environ.update({"LABMON_GPUS": "GPU-aaa:42000:49140:90", "LABMON_GPU_APPS": "5300:6748:GPU-aaa"})
            try:
                w = m.Worker("t")
                os.makedirs(w.p.dir)
                w.ka_full = "/root/data1/alice/keepalive-demo/keepalive/train_keep_alive.py"
                w.sample([])                                                          # 这一轮没读到 guest 指令：按保活算
                self.assertAlmostEqual(w.other["ram"], 5.0, 2)
                w.ovr = [{"kind": "guest", "target": "a1", "t": 0, "keep": {"vram": 2.0, "ram": 5.3, "cpu": 1.1, "hold": True}}]
                w.sample([])
                self.assertEqual([(g["owner"], g["ka"]) for g in w.gp], [("other", True)])
                self.assertEqual(w.ka_roots, {300: (777, True)})                     # 按这一轮的归属，不沿用上一轮的“ka.sh 管的”
                self.assertAlmostEqual(w.other["ram"], 5.0, 2)
            finally:
                for k in ("LABMON_GPUS", "LABMON_GPU_APPS"):
                    os.environ.pop(k, None)

    def test_guest_keepalive_sticks_when_unseen(self):
        """保活这一轮没被认出来（nvidia-smi 超时、刚拉起还没建上下文），但上一轮认出的保活进程还在（PID 与启动时刻都对得上）：照样从对方内存里扣，
        不当轮整台挡 10 分钟（维护者 11-08 定）；进程换了（启动时刻变了）就不再算。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            self.p = d / "proc"
            self.p.mkdir()
            (self.p / "stat").write_text("cpu 1 2 3\nbtime 1000\n")
            self.proc(1, "sh", 1, 44101)
            self.proc(300, "python", 300, 5300, pss_kb=256 * 1024, start=777)
            (self.p / "300" / "cmdline").write_text("python\0train_keep_alive.py")
            for c in (301, 302):
                self.proc(c, "python", 300, 0, pss_kb=128 * 1024, ppid=300)
            cgm = d / "cg" / "memory"
            cgm.mkdir(parents=True)
            (cgm / "memory.limit_in_bytes").write_text(str(61 * 2 ** 30))
            (cgm / "memory.usage_in_bytes").write_text(str(int(19 * 2 ** 30)))      # 收不回的 6 = 对方 5 + 保活树 1
            (cgm / "memory.stat").write_text(f"total_active_file {10 * 2 ** 30}\ntotal_inactive_file {3 * 2 ** 30}\n")
            m = worker_module(d, LABMON_PROC=str(self.p), LABMON_CGROUP=str(d / "cg"))
            os.environ["LABMON_GPUS"] = "GPU-aaa:42000:49140:90"
            try:
                w = m.Worker("t")
                os.makedirs(w.p.dir)
                w.ovr = [{"kind": "guest", "target": "a1", "t": 0, "keep": {"vram": 2.0, "ram": 5.3, "cpu": 1.1, "hold": True}}]
                os.environ["LABMON_GPU_APPS"] = "5300:6748:GPU-aaa"
                w.sample([])
                os.environ["LABMON_GPU_APPS"] = ""                                    # 这一轮 nvidia-smi 没给出进程
                w.sample([])
                self.assertAlmostEqual(w.other["ram"], 5.0, 2)
                self.assertIsNone(w.guest_block())
                st = (self.p / "300" / "stat").read_text().split()
                st[21] = "888"                                                        # 同一个 PID 换了进程：不再算保活
                (self.p / "300" / "stat").write_text(" ".join(st) + "\n")
                w.sample([])
                self.assertAlmostEqual(w.other["ram"], 6.0, 2)
            finally:
                for k in ("LABMON_GPUS", "LABMON_GPU_APPS"):
                    os.environ.pop(k, None)

    def ext_host(self, d):
        """两卡借来的主机（#37）：对方在卡 1 上另起了保活（脚本不是 ka.sh 认的那个，停不了），带两个 DataLoader 子进程。
        保活整棵树 PSS 1.5 GiB（主进程 1、子进程各 0.25），收不回的内存 5.7 = 对方别的 4.2 + 保活 1.5；预留内存 5.3、CPU 1.1；配额 17 核。
        返回 (worker 模块, 时钟, 设 /proc 里保活树累计 CPU 秒的函数)。"""
        self.p = d / "proc"
        self.p.mkdir()
        (self.p / "stat").write_text("cpu 1 2 3\nbtime 1000\n")
        self.proc(1, "sh", 1, 44101)
        self.proc(300, "python", 300, 5300, pss_kb=512 * 1024, start=777)
        (self.p / "300" / "cmdline").write_text("python\0/root/carol/train_keep_alive.py")
        for c in (301, 302):
            self.proc(c, "python", 300, 0, pss_kb=128 * 1024, ppid=300, start=778)
        self.proc(400, "node", 400, 5400)                                        # 对方的 VS Code（内存在 cgroup 的收不回里）
        cgm = d / "cg" / "memory"
        cgm.mkdir(parents=True)
        (cgm / "memory.limit_in_bytes").write_text(str(61 * 2 ** 30))
        (cgm / "memory.usage_in_bytes").write_text(str(int((5.7 + 13) * 2 ** 30)))
        (cgm / "memory.stat").write_text(f"total_active_file {10 * 2 ** 30}\ntotal_inactive_file {3 * 2 ** 30}\n")
        (d / "cg" / "cpu").mkdir()
        (d / "cg" / "cpu" / "cpu.cfs_quota_us").write_text("1700000")
        (d / "cg" / "cpu" / "cpu.cfs_period_us").write_text("100000")
        m = worker_module(d, LABMON_PROC=str(self.p), LABMON_CGROUP=str(d / "cg"))
        clock = Clock()
        base = time.time()
        clock.time = lambda: base + clock.offset                                 # 冻结真时间：两轮 sample 的间隔恰好是推进的 15 秒，不被机器卡顿掺进零头（核数按这段时长求）
        m.time = clock
        tck = os.sysconf("SC_CLK_TCK")

        def ticks(sec):                                                          # 保活树这一刻的累计 CPU 秒：主进程 sec，两个子进程各 sec / 4
            for pid, s in ((300, sec), (301, sec / 4), (302, sec / 4)):
                st = (self.p / str(pid) / "stat").read_text().split()
                st[13] = str(int(s * tck))
                (self.p / str(pid) / "stat").write_text(" ".join(st) + "\n")
        return m, clock, ticks

    def test_guest_ext_keepalive_not_counted_as_theirs(self):
        """借来的主机（#37 方案 A）：对方另起、ka.sh 停不了的保活整棵树不算对方的用量（与算预留的组内探针同口径）：
        对方别的用量在预留以内时只有保活所在的卡 1 不放，卡 0 照放；保活的核数另从 cpu_room 扣，内存本来就在收不回的里。
        旧做法把整棵树算成对方的（5.7 GiB、2.0 核），内存与 CPU 都超出预留、两张卡都不放。"""
        with tempfile.TemporaryDirectory() as td:
            m, clock, ticks = self.ext_host(Path(td))
            env = {"LABMON_GPUS": "GPU-aaa:49140:49140:0,GPU-bbb:42000:49140:90", "LABMON_GPU_APPS": "5300:6748:GPU-bbb"}
            os.environ.update(env)
            try:
                w = m.Worker("t")
                os.makedirs(w.p.dir)
                w.ka_full = "/root/data1/alice/keepalive/train_keep_alive.py"
                w.ovr = [{"kind": "guest", "target": "a1", "t": 0, "keep": {"vram": 2.0, "ram": 5.3, "cpu": 1.1, "hold": True}}]
                extra = iter([None, 2.0, 2.0])                                    # labmon 之外此刻占的核：对方别的 0.3 + 保活树 1.7（第一轮没有区间）
                w.other_cpu = lambda jobs, h, t: next(extra)
                for i in range(3):
                    ticks(17 * i)                                                 # 每 15 秒：主进程 17 秒、子进程各 4.25 秒，整棵树 25.5 秒 = 1.7 核
                    w.sample([])
                    clock.offset += 15
            finally:
                for k in env:
                    os.environ.pop(k)
            self.assertEqual([(g["owner"], g["ka"]) for g in w.gp], [("other", True)])
            self.assertAlmostEqual(w.other["ram"], 4.2, 2)                        # 旧做法 5.7，超出 5.3
            self.assertAlmostEqual(w.other["ka_cpu"], 1.7, 2)                     # 25.5 秒 / 15 秒
            self.assertAlmostEqual(w.other["cpu"], 0.3, 2)                        # 旧做法 2.0，连着两轮超出 1.1
            self.assertEqual(list(w.back), ["GPU-bbb"])
            self.assertIn("保活 PID 5300 不归 ka.sh 管、停不了，要停请对方停", w.back["GPU-bbb"])
            self.assertIsNone(w.guest_block())
            self.assertAlmostEqual(w.cpu_room(), 16 - 1.1 - 1.7, 2)              # 17 核 CFS 留 1 核安全余量（记账上限 16）− max(对方 0.3, 预留 1.1) − 停不了的保活 1.7
            self.assertAlmostEqual(w.mem_room(), 61 - 5.7 - (5.3 - 4.2), 2)      # 公式不变：保活的内存在收不回的里，对方没用上的预留照留
            S = w.snapshot({})
            self.assertEqual(S["owner"], {"GPU-bbb"})
            r = w.prep(m.new_req("slot", "r", "a1", "u", id="1", pid=1, vram=1.0, ram=1.0, t=clock.time()), clock.time(), {})
            cards, why, _ = m.place(w.as_job(r), S, clock.time())
            self.assertIsNone(why)
            self.assertEqual([c["uuid"] for c in cards], ["GPU-aaa"])

    def run_ext(self, m, clock, ticks, w, rounds):
        """按轮跑 sample：rounds 是 [(LABMON_GPU_APPS, labmon 之外此刻占的核, 保活树累计 CPU 秒)]，每轮之后时钟推 15 秒。"""
        extra = iter([r[1] for r in rounds])
        w.other_cpu = lambda jobs, h, t: next(extra)
        os.environ["LABMON_GPUS"] = "GPU-aaa:42000:49140:0,GPU-bbb:42000:49140:90"
        try:
            for apps, _, sec in rounds:
                os.environ["LABMON_GPU_APPS"] = apps
                ticks(sec)
                w.sample([])
                clock.offset += 15
        finally:
            for k in ("LABMON_GPUS", "LABMON_GPU_APPS"):
                os.environ.pop(k, None)

    def test_guest_ext_keepalive_cores_switch_no_spike(self):
        """保活刚归进“停不了的”这一类（漏读一轮 guest 指令后读到）：各棵保活树分开记累计（ka_cores 按根），归类只决定加进哪一份，
        改类那一轮照常按这一段求差，不会把它启动以来的 CPU 一起算进来、把 cpu_room 扣成负的。"""
        with tempfile.TemporaryDirectory() as td:
            m, clock, ticks = self.ext_host(Path(td))
            w = m.Worker("t")
            os.makedirs(w.p.dir)
            w.ka_full = "/root/data1/alice/keepalive/train_keep_alive.py"
            self.run_ext(m, clock, ticks, w, [("5300:6748:GPU-bbb", None, 1000)])   # 已经跑了很久的保活；这一轮没读到 guest 指令：算 ka.sh 管的
            self.assertEqual(w.other["ka_cpu"], 0.0)
            w.ovr = [{"kind": "guest", "target": "a1", "t": 0, "keep": {"vram": 2.0, "ram": 5.3, "cpu": 1.1, "hold": True}}]
            self.run_ext(m, clock, ticks, w, [("5300:6748:GPU-bbb", 2.0, 1017)])
            self.assertAlmostEqual(w.other["ka_cpu"], 1.7, 2)                     # 这一段 25.5 秒 / 15 秒，不是 (1000 + 500 + 25.5) / 15

    def test_ext_cores_never_negative(self):
        """没有停不了的保活（自用主机、没借的）：labmon 之外的测量误差（extra 为负，t 与 cgroup 的 cpu_ns 不在同一刻读）不进另扣的核数，
        cpu_room 不超过记账上限（审查阻塞 1 现象 A）。"""
        with tempfile.TemporaryDirectory() as td:
            m, clock, ticks = self.ext_host(Path(td))
            w = m.Worker("t")
            os.makedirs(w.p.dir)
            self.run_ext(m, clock, ticks, w, [("", None, 0), ("", -0.6, 0), ("", -0.6, 0)])
            self.assertEqual(w.other["ka_cpu"], 0.0)
            self.assertEqual(w.cpu_room(), 16)                                    # 17 核 CFS 留 1 核安全余量，记账上限 16

    def test_ext_cores_ignore_low_extra(self):
        """停不了的保活稳态 1.7 核，这一轮 labmon 之外的只测到 1.0（测量误差）：另扣的核数按 /proc 里整棵树求差，仍约 1.7，不被压低（审查阻塞 1 现象 B）。"""
        with tempfile.TemporaryDirectory() as td:
            m, clock, ticks = self.ext_host(Path(td))
            w = m.Worker("t")
            os.makedirs(w.p.dir)
            w.ka_full = "/root/data1/alice/keepalive/train_keep_alive.py"
            w.ovr = [{"kind": "guest", "target": "a1", "t": 0, "keep": {"vram": 2.0, "ram": 5.3, "cpu": 1.1, "hold": True}}]
            self.run_ext(m, clock, ticks, w, [("5300:6748:GPU-bbb", None, 0), ("5300:6748:GPU-bbb", 2.0, 17), ("5300:6748:GPU-bbb", 1.0, 34)])
            self.assertAlmostEqual(w.other["ka_cpu"], 1.7, 2)
            self.assertEqual(w.other["cpu"], 0.0)                                 # 对方的照旧截到 0

    def test_ext_cores_nested_roots_by_start(self):
        """同一棵保活树里父、子都有 GPU 上下文（都认作停不了的保活根），父进程一轮漏认、从 ka_roots 补回来：按启动时刻遍历（祖先在前），
        子树仍归父的那份累计，不挪到从 0 起算的子的键上把启动以来的 CPU 一起算进来（复核非阻塞 1：旧顺序那一轮 17.2 核）。"""
        with tempfile.TemporaryDirectory() as td:
            m, clock, ticks = self.ext_host(Path(td))
            (self.p / "301" / "sched").write_text("python (5301, #threads: 1)\n---\n")
            (self.p / "301" / "cmdline").write_text("python\0/root/carol/train_keep_alive.py")
            w = m.Worker("t")
            os.makedirs(w.p.dir)
            w.ka_full = "/root/data1/alice/keepalive/train_keep_alive.py"
            w.ovr = [{"kind": "guest", "target": "a1", "t": 0, "keep": {"vram": 2.0, "ram": 5.3, "cpu": 1.1, "hold": True}}]
            both = "5300:6748:GPU-bbb,5301:500:GPU-bbb"
            self.run_ext(m, clock, ticks, w, [(both, None, 1000), (both, 2.0, 1017), ("5301:500:GPU-bbb", 2.0, 1034)])   # 第三轮父进程漏认
            self.assertAlmostEqual(w.other["ka_cpu"], 1.7, 2)

    def test_ext_cores_one_tree_exits(self):
        """两张卡上各有一棵停不了的保活，卡 0 那棵退出的那一轮：剩下那棵的核数照算（按根分开记），不因整份之和变小归 0（审查非阻塞 1）。"""
        with tempfile.TemporaryDirectory() as td:
            m, clock, ticks = self.ext_host(Path(td))
            self.proc(500, "python", 500, 5500, start=900)                         # 卡 0 上另一棵：每 15 秒 15 秒 = 1 核
            (self.p / "500" / "cmdline").write_text("python\0/home/bob/keep_alive.py")
            tck = os.sysconf("SC_CLK_TCK")

            def both(sec):
                ticks(sec)
                if (self.p / "500").exists():
                    st = (self.p / "500" / "stat").read_text().split()
                    st[13] = str(int(sec / 17 * 15 * tck))
                    (self.p / "500" / "stat").write_text(" ".join(st) + "\n")
            w = m.Worker("t")
            os.makedirs(w.p.dir)
            w.ka_full = "/root/data1/alice/keepalive/train_keep_alive.py"
            w.ovr = [{"kind": "guest", "target": "a1", "t": 0, "keep": {"vram": 2.0, "ram": 5.3, "cpu": 1.1, "hold": True}}]
            apps = "5300:6748:GPU-bbb,5500:6000:GPU-aaa"
            self.run_ext(m, clock, both, w, [(apps, None, 0), (apps, 3.0, 17)])
            self.assertAlmostEqual(w.other["ka_cpu"], 2.7, 2)
            import shutil
            shutil.rmtree(self.p / "500")                                          # 卡 0 那棵退出
            self.run_ext(m, clock, both, w, [("5300:6748:GPU-bbb", 2.0, 34)])
            self.assertAlmostEqual(w.other["ka_cpu"], 1.7, 2)
            self.assertEqual(set(w.ka_ticks), {"all", (300, 777)})                 # 退出的那棵不再记

    def test_guest_ext_keepalive_sticks_when_unseen(self):
        """对方另起的保活这一轮没出现在 nvidia-smi 里（超时、漏认），进程还在（PID 与启动时刻对得上）：照样不算对方的内存，
        核数照样另记（ka_roots 记着它是对方的保活）；那张卡这一轮没认出来，回落后 GUEST_QUIET_S 内照样不放（back_last）。"""
        with tempfile.TemporaryDirectory() as td:
            m, clock, ticks = self.ext_host(Path(td))
            os.environ["LABMON_GPUS"] = "GPU-aaa:49140:49140:0,GPU-bbb:42000:49140:90"
            try:
                w = m.Worker("t")
                os.makedirs(w.p.dir)
                w.ka_full = "/root/data1/alice/keepalive/train_keep_alive.py"
                w.ovr = [{"kind": "guest", "target": "a1", "t": 0, "keep": {"vram": 2.0, "ram": 5.3, "cpu": 1.1, "hold": True}}]
                extra = iter([None, 2.0, 2.0])
                w.other_cpu = lambda jobs, h, t: next(extra)
                for i, apps in enumerate(["5300:6748:GPU-bbb", "5300:6748:GPU-bbb", ""]):   # 第三轮 nvidia-smi 没给出进程
                    os.environ["LABMON_GPU_APPS"] = apps
                    ticks(17 * i)
                    w.sample([])
                    clock.offset += 15
            finally:
                for k in ("LABMON_GPUS", "LABMON_GPU_APPS"):
                    os.environ.pop(k, None)
            self.assertEqual(w.gp, [])
            self.assertAlmostEqual(w.other["ram"], 4.2, 2)
            self.assertAlmostEqual(w.other["ka_cpu"], 1.7, 2)
            self.assertIsNone(w.guest_block())
            self.assertEqual(w.snapshot({})["owner"], {"GPU-bbb"})


class PressTest(UnitBase):
    """CPU 与读写的测量（期 1）：假 /proc 与 cgroup 上的主机压力（限流、共享盘、本地盘、PSI）、基线历史 press.jsonl 与 io_base、
    任务的读写与 1 分钟峰值、用量行新字段、清单的 cpus= / io= 与 LABMON_CPUS。时刻走夹具的时钟（Hosts.advance）。"""

    def extra(self):
        return {"LABMON_PROC": str(self.d / "proc"), "LABMON_CGROUP": str(self.d / "cg")}

    def setUp(self):
        super().setUp()
        self.proc, self.cg = self.d / "proc", self.d / "cg"
        (self.proc / "self").mkdir(parents=True)
        (self.cg / "cpu").mkdir(parents=True)
        (self.cg / "blkio").mkdir()
        (self.cg / "blkio" / "blkio.throttle.io_service_bytes").write_text(
            "8:0 Read 4096\n8:0 Write 0\n259:0 Read 32768\n259:0 Write 35700000000\n8:0 Total 4096\nTotal 35700036864\n")
        (self.proc / "self" / "mountinfo").write_text("21 1 0:45 / / rw - overlay overlay rw\n")

    def counters(self, ops=0, ms=0, rbytes=0, periods=0, throttled=0, ios=0, wait=0, busy=0):
        """写一份累计计数：共享盘挂在 worker 的 DATA_ROOT（夹具 HOME 的上一级）上，READ 与 WRITE 各占一半；本地盘 nvme0n1（259:0）。"""
        root = os.path.dirname(self.m.HOME.rstrip("/"))

        def op(name, n, b, t):
            return f"\t{name}: {n} {n} 0 {b if name == 'WRITE' else 0} {b if name == 'READ' else 0} 0 {t} {t}\n"
        (self.proc / "self" / "mountstats").write_text(
            "device rootfs mounted on / with fstype overlay\n"
            f"device 192.0.2.1:/nfs/users/me mounted on {root} with fstype nfs4 statvers=1.1\n"
            "\topts:\trw,vers=4.1,rsize=1048576,clientaddr=192.0.2.7,local_lock=none\n\tper-op statistics\n"
            "\t        NULL: 0 0 0 0 0 0 0 0\n" + op("READ", ops // 2, rbytes // 2, ms // 2) + op("WRITE", ops - ops // 2, rbytes - rbytes // 2, ms - ms // 2)
            + "\t     GETATTR: 999 999 0 1 1 0 9999 9999\n")
        (self.proc / "diskstats").write_text(f" 259       0 nvme0n1 {ios} 0 0 {wait} 0 0 0 0 0 {busy} 0\n   8       0 sda 9 0 0 9 9 0 0 9 0 9 0\n")
        (self.cg / "cpu" / "cpu.stat").write_text(f"nr_periods {periods}\nnr_throttled {throttled}\nthrottled_time 0\n")

    def test_host_press_rates_history_and_reset(self):
        t0 = self.hosts.now()
        self.counters(ops=1000, ms=8000, periods=100, ios=500, wait=1000)
        p = self.w.press(t0)
        self.assertEqual((p["nfs"]["addr"], p["nfs"]["path"], p["nfs"]["ms"], p["nfs"]["base"], p["nfs"]["n"]),
                         ("192.0.2.7", os.path.dirname(self.m.HOME.rstrip("/")), None, 20.0, 0))
        self.assertEqual((p["disk"]["dev"], p["disk"]["busy"], p["thr"], p["psi"]), ("nvme0n1", None, None, None))   # 第一轮没有上一份计数
        # 一分钟里共享盘 120 次、每次 30 ms、读写 120 MiB；限流 60 / 600 个周期；本地盘 100 次、每次 2 ms、忙 30 秒
        self.counters(ops=1120, ms=8000 + 120 * 30, rbytes=120 * 2 ** 20, periods=700, throttled=60, ios=600, wait=1200, busy=30000)
        p = self.w.press(self.hosts.advance(60))
        self.assertEqual((p["nfs"]["ms"], p["nfs"]["ops"], p["nfs"]["mib"]), (30.0, 2.0, 2.0))
        self.assertTrue(p["nfs"]["slow"])                                   # 超过基线 20 ms、每秒 2 次：算慢
        self.assertEqual((p["thr"], p["disk"]["busy"], p["disk"]["await"]), (10.0, 50.0, 2.0))
        self.assertFalse(os.path.exists(self.w.p.press))                 # 还不到 5 分钟：不记历史
        self.counters(ops=1120, ms=11600, rbytes=120 * 2 ** 20, periods=800, throttled=60, ios=600, wait=1200, busy=30000)
        p = self.w.press(self.hosts.advance(self.m.PRESS_EVERY))
        self.assertIsNone(p["nfs"]["ms"])                                   # 这一分钟没有读写：没有每次的时间，不当 0
        rows = self.m.load_jsonl(self.w.p.press)
        self.assertEqual([(r["ms"], r["ops"], r["thr"], r["busy"]) for r in rows], [(30.0, 0.3, 8.6, 8.3)])   # 5 分钟一行：这段的聚合值
        self.assertEqual(rows[0]["t"], round(self.hosts.now()))
        # 容器重启：cgroup 计数归零（限流那项丢掉）；mountstats 是宿主机的，照常求差
        self.counters(ops=1220, ms=11600 + 100 * 5, rbytes=120 * 2 ** 20, periods=5, ios=700, wait=1300, busy=33000)
        p = self.w.press(self.hosts.advance(10))
        self.assertEqual((p["thr"], p["nfs"]["ms"]), (None, 5.0))
        # 有 PSI 的新内核：带上 some avg60
        (self.proc / "pressure").mkdir()
        (self.proc / "pressure" / "io").write_text("some avg10=1.50 avg60=2.25 avg300=0.10 total=123\nfull avg10=0 avg60=0 avg300=0 total=0\n")
        self.assertEqual(self.w.press(self.hosts.advance(10))["psi"], {"io": 2.25})

    def test_throttle_step_and_over(self):
        # 限流的起止（#39）：≥ 25% 起算，降到 10% 以下才算结束；thr 为 None（刚起、计数归零）沿用；超核看最近一个 1 分钟窗口
        step = self.m.thr_step
        self.assertIsNone(step(None, 24.9, 100))
        self.assertEqual(step(None, 25.0, 100), 100)
        self.assertEqual(step(100, 12.0, 160), 100)                        # 门槛与缓过来之间：还算这一段
        self.assertEqual(step(100, None, 160), 100)
        self.assertIsNone(step(100, 9.9, 220))
        over, t = self.m.cpu_over, 1000.0
        self.assertEqual(over({"pks": [[990, 6.0]], "cores": 1.0}, 4, t), 6.0)    # 窗口 6 核、给 4 核：超 1.5 倍且多 2 核
        self.assertIsNone(over({"pks": [[990, 5.9]]}, 4, t))                # 不到 1.5 倍
        self.assertIsNone(over({"pks": [[990, 1.6]]}, 1, t))                # 1.6 倍但只多 0.6 核
        self.assertEqual(over({"pks": [[800, 1.0]], "cores": 3.0}, 1, t), 3.0)    # 窗口过了两分钟：取每轮的核数
        self.assertIsNone(over({}, 1, t))

    def test_util_full_hysteresis(self):
        # #579：卡吃满没有（util_full）：≥ UTIL_FULL 算满，吃满后降到 UTIL_FULL_CLEAR 以下才算不满，中间沿用上一次；没有样本不算满
        full, hi, lo = self.m.util_full, self.m.UTIL_FULL, self.m.UTIL_FULL_CLEAR
        self.assertLess(lo, hi)
        self.assertFalse(full(False, hi - 1))
        self.assertTrue(full(False, hi))
        self.assertTrue(full(True, hi - 1))                                # 带里：沿用
        self.assertTrue(full(True, lo))
        self.assertFalse(full(True, lo - 1))
        self.assertFalse(full(False, lo))
        self.assertFalse(full(True, None))                                 # 样本不够：照放
        self.assertEqual(full(full(True, hi - 1), hi - 1), True)           # 同一输入重复调结论不变

    def test_cpu_fit(self):
        # #46：给少、给多由 cpu_fit 一处判定。满 10 分钟（cpu_warm）才判；给少 = 近 10 分钟平均 ≥ 给的 × 0.9、所用的卡有利用率 < 50% 的，
        # 建议 2 倍封顶到配额（已到配额为 None）；给多 = 写了 cpus=、整段 1 分钟峰值 ≤ 给的一半且少至少 1 核，建议照 estimate 的峰值 ×1.1 取整
        fit, t = self.m.cpu_fit, 10000.0
        warm = lambda avg, peak=None: {"t": t, "pk0": t - 700, "pks": [[t - 60 * i, avg] for i in range(10)], "cores": avg,   # noqa: E731
                                       "cores_peak": avg if peak is None else peak}
        job = lambda cpus, use, gpus=("GPU-a",), src="同名 近 3 次峰值 ×1.1", name="x_s1": {"name": name, "gpus": list(gpus), "use": use,   # noqa: E731
                                                                                           "est": {"cpus": cpus, "cpu_src": src, "ram": 1.0, "vram": 1.0}}
        low = {"GPU-a": 30}
        self.assertEqual(fit(job(1, warm(0.98)), 8, low), {"how": "low", "avg": 0.98, "peak": 0.98, "give": 1, "sug": 2, "room": None})
        self.assertEqual(fit(job(3, warm(2.9)), 4, low)["sug"], 4)                       # 2 倍超过配额：封顶到配额
        self.assertIsNone(fit(job(4, warm(3.9)), 4, low)["sug"])                         # 已给到配额：写大也给不了
        self.assertEqual(fit(job(2, warm(1.9)), None, low)["sug"], 4)                    # 没有配额：不封顶
        self.assertIsNone(fit(job(1, warm(0.98)), 8, {"GPU-a": 80}))                     # 卡吃饱了：加核也没用
        self.assertIsNone(fit(job(1, warm(0.98)), 8, {}))                                # 利用率样本不够
        self.assertIsNone(fit(job(1, warm(0.98), gpus=()), 8, low))                      # 不用卡的不报给少
        self.assertIsNone(fit(job(1, dict(warm(0.98), pk0=t - 300)), 8, low))            # 不满 10 分钟
        self.assertIsNone(fit(job(1, warm(0.98), name="hold_x"), 8, low))                # 占位任务
        self.assertIsNone(fit({"name": "x", "gpus": ["GPU-a"], "use": warm(0.98), "est": None}, 8, low))
        # 给多：只认写了 cpus= 的（估计来自提示值）；看整段峰值，开头加载阶段冒过尖的不算写多
        self.assertEqual(fit(job(5, warm(0.9, 1.2), src="提示值"), 8, low), {"how": "high", "avg": 0.9, "peak": 1.2, "give": 5, "sug": 1})
        self.assertEqual(fit(job(8, warm(0.9, 1.2), gpus=(), src="提示值"), 6, {})["give"], 6)   # 给的按配额封顶；不用卡的也报给多
        self.assertIsNone(fit(job(5, warm(0.9, 3.0), src="提示值"), 8, low))              # 峰值过了一半
        self.assertIsNone(fit(job(2, warm(0.5, 1.1), src="提示值"), 8, low))              # 只少 0.9 核
        self.assertIsNone(fit(job(5, warm(0.9, 1.2)), 8, low))                           # 按历史估的：历史会往实测靠，不报
        # 按实测收小了记账的（#91）：给的仍是清单的 cpus=4，用了 1 核不算“用满给的核”，也不再报给多（已经让出了）
        shrunk = job(1, warm(0.98, 1.2), src="清单 cpus=4 偏大")
        shrunk["est"]["cpus_set"] = 4
        self.assertIsNone(fit(shrunk, 8, low))
        self.assertEqual(fit(dict(shrunk, use=warm(3.8)), 8, low), {"how": "low", "avg": 3.8, "peak": 3.8, "give": 4, "sug": 8, "room": None})
        # 每条最多能给的（cpu_budget，#112）：封顶到它，不比给的多时不建议
        rm = lambda per: {"per": per, "cap": 7, "other": 0.0, "out": 0.0, "same": 2, "kept": False}   # noqa: E731
        self.assertEqual(fit(job(2, warm(1.9)), 7, low, rm(3))["sug"], 3)
        self.assertEqual(fit(job(2, warm(1.9)), 7, low, rm(3))["room"], rm(3))
        self.assertIsNone(fit(job(3, warm(2.9)), 7, low, rm(3))["sug"])
        self.assertEqual(fit(job(2, warm(1.9)), 7, low, rm(6))["sug"], 4)
        # 状态里的 cpu_fit 带类（看板按它合并同类的告警，#91）：tag › 去种子号同名
        self.assertEqual(self.m.cpu_cls({"name": "x_s1_seed2", "tag": "sm"}), {"by": "tag", "cls": "sm"})
        self.assertEqual(self.m.cpu_cls({"name": "x_s1_seed2", "tag": None}), {"by": "name", "cls": "x"})
        self.assertEqual(self.m.cpu_from_peak(1.2), 1)                                    # 与 estimate 的峰值 ×1.1 取整同一处
        self.assertEqual(self.m.cpu_from_peak(1.5), 2)

    def test_cpu_hints_latch_per_run(self):
        # 同一次运行判出给少了就留到跑完：测量在门槛两侧来回时状态里的 cpu_fit 不消失（看板的 cpu_low: 不反复叫醒会话，Codex 审 #65）；新的一次运行重新判
        t = self.hosts.now()
        use = lambda avg: {"t": t, "pk0": t - 700, "pks": [[t - 60 * i, avg] for i in range(10)], "cores": avg, "cores_peak": avg}   # noqa: E731
        j = {"key": "a", "name": "x_s1", "project": "pa", "t0": t - 700, "gpus": ["GPU-a"], "est": {"ram": 1.0, "vram": 1.0, "cpus": 1, "cpu_src": "缺省 1 核"},
             "use": use(0.98)}
        self.w.info = dict(self.w.info, cpu_quota=8.0)
        self.w.running = {"a": j}
        self.w.cpu_hints(self.w.snapshot({}), {"GPU-a": 30})
        self.assertEqual(j["cpu_fit"]["how"], "low")
        j["use"] = use(0.5)                                                  # 降到门槛下
        self.w.cpu_hints(self.w.snapshot({}), {"GPU-a": 30})
        self.assertEqual(j["cpu_fit"]["how"], "low")
        k = dict(j, key="b", name="x_s2", cpu_fit=None)
        self.w.running = {"b": k}
        self.w.cpu_hints(self.w.snapshot({}), {"GPU-a": 30})
        self.assertIsNone(k["cpu_fit"])

    def test_cpu_hints_high_clears_without_pingpong(self):
        # 多阶段任务：前 10 分钟低核判出 cpu_high，后段真实 CPU 峰值抬头后自动清除 cpu_high，
        # 且同一次运行不再反转为 cpu_low（避免 cpu_high ↔ cpu_low 反向乒乓）；
        # 同类已有高核历史完成峰值时，新任务前段低核不再早判 cpu_high；持续全程低核仍正常报 cpu_high
        t = self.hosts.now()
        use = lambda avg, peak=None: {   # noqa: E731
            "t": t, "pk0": t - 700, "pks": [[t - 60 * i, avg] for i in range(10)],
            "cores": avg, "cores_peak": avg if peak is None else peak,
        }
        mk = lambda key, name, u: {   # noqa: E731
            "key": key, "name": name, "project": "pa", "t0": t - 700, "gpus": ["GPU-a"],
            "est": {"ram": 1.0, "vram": 1.0, "cpus": 6, "cpu_src": "提示值"}, "use": u,
        }
        self.w.info = dict(self.w.info, cpu_quota=8.0)
        # 1) 前 10 分钟低核判 high → 后段峰值抬头清除 high → 后续高核低 GPU 利用率不反转为 low
        j = mk("a", "stage_s1", use(1.0, 1.2))
        self.w.running = {"a": j}
        self.w.cpu_hints(self.w.snapshot({}), {"GPU-a": 80})
        self.assertEqual(j["cpu_fit"]["how"], "high")
        j["use"] = use(4.5, 4.5)                                             # 后段峰值抬头，不再满足 high
        self.w.cpu_hints(self.w.snapshot({}), {"GPU-a": 80})
        self.assertIsNone(j["cpu_fit"])
        j["use"] = use(5.8, 5.8)                                             # 后段纯 CPU 阶段（GPU 利用率低、吃满声明核）：不反转为 low
        self.w.cpu_hints(self.w.snapshot({}), {"GPU-a": 10})
        self.assertIsNone(j["cpu_fit"])
        # 2) 前段判 high 后直接一步切到高核 + 低 GPU 利用率：同样清为 None，不直接跳成 low
        j2 = mk("a2", "stage_s2", use(1.0, 1.2))
        self.w.running = {"a2": j2}
        self.w.cpu_hints(self.w.snapshot({}), {"GPU-a": 80})
        self.assertEqual(j2["cpu_fit"]["how"], "high")
        j2["use"] = use(5.8, 5.8)
        self.w.cpu_hints(self.w.snapshot({}), {"GPU-a": 10})
        self.assertIsNone(j2["cpu_fit"])
        # 3) 持续全程低核（峰值略升但仍在 high 门槛内）：仍正常报 cpu_high 并刷新峰值
        low_all = mk("b", "steady_s1", use(0.9, 1.1))
        self.w.running = {"b": low_all}
        self.w.cpu_hints(self.w.snapshot({}), {"GPU-a": 80})
        self.assertEqual(low_all["cpu_fit"]["how"], "high")
        low_all["use"] = use(1.2, 1.6)
        self.w.cpu_hints(self.w.snapshot({}), {"GPU-a": 80})
        self.assertEqual(low_all["cpu_fit"]["how"], "high")
        self.assertEqual(low_all["cpu_fit"]["peak"], 1.6)
        # 4) 同类已有跑完的高核历史峰值：新任务前 10 分钟低核不再早判 cpu_high
        self.w.hist = [{"project": "pa", "name": "stage_s1", "rc": "0", "cores_peak": 5.8, "give": 6}]
        j3 = mk("a3", "stage_s3", use(1.0, 1.2))
        self.w.running = {"a3": j3}
        self.w.cpu_hints(self.w.snapshot({}), {"GPU-a": 80})
        self.assertIsNone(j3["cpu_fit"])
        # 同类历史峰值仍低核时照常报 cpu_high
        self.w.hist = [{"project": "pa", "name": "steady_s0", "rc": "0", "cores_peak": 1.4, "give": 6}]
        low_all2 = mk("b2", "steady_s2", use(1.0, 1.2))
        self.w.running = {"b2": low_all2}
        self.w.cpu_hints(self.w.snapshot({}), {"GPU-a": 80})
        self.assertEqual(low_all2["cpu_fit"]["how"], "high")

    def test_cpu_low_suppressed_for_singlethread_jobs(self):
        # #286：单线程 GPU 任务在 cpus=1 与 cpus=2 下不再触发 cpu_low ↔ cpu_high 互斥告警；
        # gpu_slack（fit / offers）共用同一抑制口径
        t = self.hosts.now()
        use = lambda avg, peak=None: {   # noqa: E731
            "t": t, "pk0": t - 700, "pks": [[t - 60 * i, avg] for i in range(10)],
            "cores": avg, "cores_peak": avg if peak is None else peak,
        }
        self.w.info = dict(self.w.info, cpu_quota=8.0)
        util = {"GPU-a": 30}
        cards = [{"i": 0, "uuid": "GPU-a", "util": 30}]

        # 1) 队列 .env 显式设 OMP_NUM_THREADS=1：cpus=1 + 稳定 1.0 核 + GPU 30% 不报 cpu_low，gpu_slack 也不标 bound
        qdir = os.path.join(self.tmp.name, "st_env_proj")
        os.makedirs(qdir, exist_ok=True)
        envf = os.path.join(qdir, "q.env")
        with open(envf, "w") as f:
            f.write("OMP_NUM_THREADS=1\n")
        q = {"key": "q_env1", "root": qdir, "jobs": "q.txt", "env": envf, "project": "pa"}
        j_env = {"key": "e1", "name": "det_s1", "project": "pa", "t0": t - 700, "gpus": ["GPU-a"], "q": q,
                 "root": qdir, "queue": "q.txt", "cmd": "python train.py # cpus=1",
                 "est": {"ram": 1.0, "vram": 1.0, "cpus": 1, "cpu_src": "提示值"}, "use": use(1.0)}
        self.w.running = {"e1": j_env}
        self.w.cpu_hints(self.w.snapshot({}), util)
        self.assertIsNone(j_env["cpu_fit"])
        self.assertEqual(self.m.gpu_slack(cards, [j_env], None, 8, hist=self.w.hist, env_of=self.w.qenv)["bound"], {})
        # 静态路径（fit 读 status.json，不传 q 与 env_of，只带 root/queue/cmd）同样生效
        j_st = {k: v for k, v in j_env.items() if k != "q"}
        self.assertEqual(self.m.gpu_slack(cards, [j_st], None, 8, hist=self.w.hist)["bound"], {})

        # 边界：.env 中通过变量引用固定为 1（需 qenv 展开）同样识别；引用 LABMON_CPUS 则不视为写死
        envf_var = os.path.join(qdir, "qvar.env")
        with open(envf_var, "w") as f:
            f.write("MY_TH=1\nOMP_NUM_THREADS=$MY_TH\n")
        q_var = dict(q, key="q_var", env=envf_var, jobs="qvar.txt")
        self.assertEqual(self.m.job_thread_cap({"q": q_var, "cmd": "python train.py"}, env_of=self.w.qenv), 1)
        envf_dyn = os.path.join(qdir, "qdyn.env")
        with open(envf_dyn, "w") as f:
            f.write("OMP_NUM_THREADS=${LABMON_CPUS:-1}\n")
        q_dyn = dict(q, key="q_dyn", env=envf_dyn, jobs="qdyn.txt")
        j_dyn = dict(j_env, key="e_dyn", q=q_dyn, cpu_fit=None)
        self.w.running = {"e_dyn": j_dyn}
        self.w.cpu_hints(self.w.snapshot({}), util)
        self.assertEqual(j_dyn["cpu_fit"]["how"], "low")
        # 边界：.env 写 OMP_NUM_THREADS=1 但命令行覆盖为 OMP_NUM_THREADS=4：不抑制
        j_ovr = dict(j_env, key="e_ovr", cmd="OMP_NUM_THREADS=4 python train.py # cpus=1", cpu_fit=None)
        self.w.running = {"e_ovr": j_ovr}
        self.w.cpu_hints(self.w.snapshot({}), util)
        self.assertEqual(j_ovr["cpu_fit"]["how"], "low")
        # 边界：无 .env 但命令行显式写 OMP_NUM_THREADS=1：抑制
        j_cmd = dict(j_env, key="e_cmd", q=None, root=None, queue=None, cmd="OMP_NUM_THREADS=1 python train.py # cpus=1", cpu_fit=None)
        self.w.running = {"e_cmd": j_cmd}
        self.w.cpu_hints(self.w.snapshot({}), util)
        self.assertIsNone(j_cmd["cpu_fit"])
        # 边界：同时设 OMP_NUM_THREADS=1 与 OPENBLAS_NUM_THREADS=4（max=4 > give=1）：不抑制
        self.assertEqual(self.m.thread_cap(env_text="OMP_NUM_THREADS=1\nOPENBLAS_NUM_THREADS=4\n"), 4)

        # 2) 未设 .env，但同类历史在 give=2 下 cores_peak=1.0：cpus=1 不再报 cpu_low（含连跑多轮 cpus=1 后仍有效）
        self.w.hist = [
            {"project": "pa", "name": "solo_s0", "tag": "t1", "rc": "0", "cores_peak": 1.0, "give": 2},
            *[{"project": "pa", "name": f"solo_s{i}", "tag": "t1", "rc": "0", "cores_peak": 1.0, "give": 1} for i in range(1, 7)],
        ]
        j_hist = {"key": "h1", "name": "solo_s7", "tag": "t1", "project": "pa", "t0": t - 700, "gpus": ["GPU-a"],
                  "est": {"ram": 1.0, "vram": 1.0, "cpus": 1, "cpu_src": "提示值"}, "use": use(1.0)}
        self.w.running = {"h1": j_hist}
        self.w.cpu_hints(self.w.snapshot({}), util)
        self.assertIsNone(j_hist["cpu_fit"])
        self.assertEqual(self.m.gpu_slack(cards, [j_hist], None, 8, hist=self.w.hist)["bound"], {})

        # 3) 反例：真正吃多核的任务（无锁 .env 且无更高 give 低核历史）仍正常报 cpu_low
        j_multi_fresh = {"key": "m0", "name": "fresh_multi_s1", "project": "pa", "t0": t - 700, "gpus": ["GPU-a"],
                         "est": {"ram": 1.0, "vram": 1.0, "cpus": 1, "cpu_src": "提示值"}, "use": use(1.0)}
        self.w.running = {"m0": j_multi_fresh}
        self.w.cpu_hints(self.w.snapshot({}), util)
        self.assertEqual((j_multi_fresh["cpu_fit"]["how"], j_multi_fresh["cpu_fit"]["sug"]), ("low", 2))
        self.assertIn("GPU-a", self.m.gpu_slack(cards, [j_multi_fresh], None, 8, hist=self.w.hist)["bound"])

        # 反例：历史在 give=2 下确实跑到了 1.8 核，cpus=1 时仍正常报 cpu_low（且同 tag 下不同变体按 tag_name 隔离）
        self.w.hist = [
            {"project": "pa", "name": "solo_s0", "tag": "t1", "rc": "0", "cores_peak": 1.0, "give": 2},
            {"project": "pa", "name": "multi_s0", "tag": "t1", "rc": "0", "cores_peak": 1.8, "give": 2},
        ]
        j_multi = {"key": "m1", "name": "multi_s1", "tag": "t1", "project": "pa", "t0": t - 700, "gpus": ["GPU-a"],
                   "est": {"ram": 1.0, "vram": 1.0, "cpus": 1, "cpu_src": "提示值"}, "use": use(1.0)}
        self.w.running = {"m1": j_multi}
        self.w.cpu_hints(self.w.snapshot({}), util)
        self.assertEqual((j_multi["cpu_fit"]["how"], j_multi["cpu_fit"]["sug"]), ("low", 2))
        self.assertIn("GPU-a", self.m.gpu_slack(cards, [j_multi], None, 8, hist=self.w.hist)["bound"])

    def test_cpu_low_sug_within_quota(self):
        # #112：配额 7 核，同一类两条车道各给 2 核、都跑满了：旧的建议各自是 2 倍 = 4（只封顶到配额），两条照改就要 8 核；
        # 现在按配额减同机别的任务已记的、同类同时在跑的条数均分：每条最多 3 核。别的项目、本项目别的类记的核先扣掉
        t = self.hosts.now()
        use = lambda avg: {"t": t, "pk0": t - 700, "pks": [[t - 60 * i, avg] for i in range(10)], "cores": avg, "cores_peak": avg}   # noqa: E731
        job = lambda key, name, project="pa", cpus=2, gpu="GPU-a": {   # noqa: E731
            "key": key, "name": name, "project": project, "t0": t - 700, "gpus": [gpu], "use": use(cpus - 0.05),
            "est": {"ram": 1.0, "vram": 1.0, "cpus": cpus, "cpu_src": "提示值"}}
        self.w.info = dict(self.w.info, cpu_quota=7.0)
        util = {"GPU-a": 30, "GPU-b": 30}

        def hints(*jobs):
            self.w.running = {j["key"]: j for j in jobs}
            self.w.cpu_hints(self.w.snapshot({}), util)
            return [j["cpu_fit"] for j in jobs]
        a, b = hints(job("a", "x_s1"), job("b", "x_s2", gpu="GPU-b"))
        self.assertEqual((a["sug"], b["sug"]), (3, 3))
        self.assertEqual(a["room"], {"per": 3, "cap": 7, "other": 0.0, "out": 0.0, "same": 2, "kept": False})
        a, = hints(job("a", "x_s1"))                                         # 只有它一条：2 倍 = 4，没超
        self.assertEqual(a["sug"], 4)
        a, _ = hints(job("a", "x_s1", cpus=3), job("o", "y_s1", project="pb", cpus=3, gpu="GPU-b"))   # 别的项目记 3 核：每条最多 4 核
        self.assertEqual((a["sug"], a["room"]["other"], a["room"]["same"]), (4, 3.0, 1))
        a, _, _ = hints(job("a", "x_s1", cpus=3), job("b", "x_s2", cpus=3), job("o", "y_s1", cpus=1, gpu="GPU-b"))   # (7 − 1) / 2 = 3，不比给的多
        self.assertIsNone(a["sug"])
        # #99（Codex 审 #97）：tag 恰好与另一类无 tag 任务去种子号后的名字相同（tag=train 的 prep_s1、无 tag 的 train_s1）：不是同一类，不均分
        a, _ = hints(dict(job("a", "prep_s1"), tag="train"), job("b", "train_s1", gpu="GPU-b"))
        self.assertEqual((a["room"]["same"], a["sug"]), (1, 4))
        self.assertGreater(a["room"]["other"], 1.5)                          # train_s1 记的核算“别的任务”
        self.w.info = dict(self.w.info, cpu_quota=None)                      # 没设配额：照旧 2 倍
        a, b = hints(job("a", "x_s1"), job("b", "x_s2"))
        self.assertEqual((a["sug"], a["room"]), (4, None))

    def test_cpu_line(self):
        # #112：一台的 CPU 一句（worker status、fit、labmon status 共用）：配额、nproc 是宿主机的、labmon 记了几核、labmon 之外占的、还能给几核
        L = self.m.cpu_line
        self.assertIsNone(L({}))
        run = [{"name": "a", "acct": {"cpu": 2.0}}, {"name": "b", "acct": {"cpu": 3.0}}, {"name": "hold_x", "acct": {"cpu": 0.0}}]
        st = {"info": {"cpu_quota": 7.0, "nproc": 64}, "room": {"cpu": 1.5, "cpu_cap": 7}, "running": run}
        self.assertEqual(L(st), "CPU：配额 7 核，nproc 报的 64 是宿主机的核数；labmon 在跑 2 个任务记 5 核，labmon 之外占 0.5 核，还能给新任务 1.5 核")
        self.assertEqual(L(dict(st, info={"cpu_quota": 7.5, "nproc": 64}, room={"cpu": 2.0, "cpu_cap": 7}, guest={"keep": {"cpu": 1}})),
                         "CPU：配额 7.5 核（按 7 核记账），nproc 报的 64 是宿主机的核数；labmon 在跑 2 个任务记 5 核，还能给新任务 2 核")
        self.assertEqual(L(dict(st, room={"cpu": 1.0, "cpu_cap": 7}, guest={"keep": {"cpu": 1}})),
                         "CPU：配额 7 核，nproc 报的 64 是宿主机的核数；labmon 在跑 2 个任务记 5 核，labmon 之外与给对方的预留占 1 核，还能给新任务 1 核")
        self.assertEqual(L({"info": {"cpu_quota": 7.0}, "room": {"cpu": -0.5, "cpu_cap": 7}, "running": run}),
                         "CPU：配额 7 核；labmon 在跑 2 个任务记 5 核，labmon 之外占 2.5 核，还能给新任务 0 核")
        self.assertEqual(L({"info": {"cpu_quota": None, "nproc": 64}, "room": {"cpu": None}}), "CPU：容器没设配额，不按核记账（nproc 报的 64 是宿主机的核数）")

    def test_throttle_status_alert_and_restore(self):
        # 持续限流 10 分钟才标 alert，指出超核的任务（占位任务不算）；限流结束为 None；状态里的起点重启后找回（#39）
        t0 = self.hosts.now()
        self.w.info = dict(self.w.info, cpu_quota=8.0)
        self.w.other["cpu"] = 0.42
        self.w.ext = {"old": {"name": "legacy", "use": {"cores": 2.0}}}  # 旧 gpu_queue.sh 的任务：算在 labmon 之外（同 cpu_room），不进超核列表
        now = t0 + 60
        pk = [[round(now), 6.0]]
        self.w.running = {"a": {"key": "a", "name": "train", "project": "pa", "t0": t0, "gpus": [], "est": {"ram": 1.0, "vram": 0.0, "cpus": 2}, "use": {"pks": pk}},
                          "b": {"key": "b", "name": "ok", "project": "pb", "t0": t0, "gpus": [], "est": {"ram": 1.0, "vram": 0.0, "cpus": 4}, "use": {"pks": [[round(now), 4.2]]}},
                          "h": {"key": "h", "name": "hold_x", "project": "pa", "t0": t0, "gpus": [], "est": {"ram": 0.0, "vram": 0.0, "cpus": 1}, "use": {"pks": pk}}}
        self.counters(periods=100)
        self.w.press(t0)
        self.assertIsNone(self.w.throttle(t0))                              # 第一轮没有速率：没在限流
        self.counters(periods=700, throttled=300)                           # 近 1 分钟一半的周期被限流
        self.w.info["press"] = self.w.press(self.hosts.advance(60))
        th = self.w.throttle(now)
        self.assertEqual((th["since"], th["for"], th["thr"], th["alert"], th["other"]), (round(now), 0, 50.0, False, 2.4))
        self.assertEqual(th["over"], [{"project": "pa", "name": "train", "cores": 6.0, "give": 2}])
        self.counters(periods=1300, throttled=600)
        self.w.info["press"] = self.w.press(self.hosts.advance(self.m.THR_HOLD_S))
        th = self.w.throttle(self.hosts.now())
        self.assertTrue(th["alert"])
        self.assertEqual(th["for"], self.m.THR_HOLD_S)
        Path(self.w.p.status).write_text(json.dumps({"t": self.hosts.now(), "running": [], "throttle": th}))
        w2 = self.hosts.worker("t")                                         # 升级、重启：起点沿用，告警不从头计时
        self.assertEqual(w2.thr_since, th["since"])
        Path(self.w.p.status).write_text(json.dumps({"t": self.hosts.now() - 3600, "running": [], "throttle": th}))
        self.assertIsNone(self.hosts.worker("t").thr_since)                # 停久了：不沿用
        self.counters(periods=1900, throttled=630)                          # 缓过来（5%）：这一段结束
        self.w.press(self.hosts.advance(60))
        self.assertIsNone(self.w.throttle(self.hosts.now()))

    def test_unevictable_memory(self):
        # 收不回的内存 = 用量 − 文件页（活跃 + 不活跃页缓存）。#4 在 29（3.10 内核、cgroup v1）的采样：memory.stat 没有 total_shmem，
        # 用量 36.44、活跃 25.48、不活跃 7.37 GiB → 3.59（与 rss 3.57 吻合）；/dev/shm 里另有 20 GiB 没人映射的：它记在 cache 下、
        # 不在 *_file 里，算收不回的（以前取 total_rss 会当成能回收的页缓存）；v2 同理（memory.current − active_file − inactive_file）
        G = 2 ** 30
        cgm = self.cg / "memory"
        cgm.mkdir()
        (cgm / "memory.limit_in_bytes").write_text(str(122 * G))

        def v1(use, cache, rss, act, inact):
            (cgm / "memory.usage_in_bytes").write_text(str(int(use * G)))
            (cgm / "memory.stat").write_text(f"cache {int(cache * G)}\nrss {int(rss * G)}\nactive_file 1\ninactive_file 1\n"
                                             f"total_cache {int(cache * G)}\ntotal_rss {int(rss * G)}\n"
                                             f"total_active_file {int(act * G)}\ntotal_inactive_file {int(inact * G)}\n")
            return self.m.host_info([], "/tmp")["mem"]
        m = v1(36.44, 32.87, 3.57, 25.48, 7.37)
        self.assertEqual((round(m["anon"], 2), round(m["used"], 2)), (3.59, 29.07))
        m = v1(56.44, 52.87, 3.57, 25.48, 7.37)                              # /dev/shm 多了 20 GiB：cache 与用量涨，文件页不变
        self.assertEqual(round(m["anon"], 2), 23.59)
        for f in cgm.iterdir():
            f.unlink()
        cgm.rmdir()
        (self.cg / "memory.max").write_text(str(122 * G))
        (self.cg / "memory.current").write_text(str(int(30.5 * G)))
        (self.cg / "memory.stat").write_text(f"anon {3 * G}\nfile {int(27 * G)}\nshmem {2 * G}\nactive_file {20 * G}\ninactive_file {5 * G}\n")
        m = self.m.host_info([], "/tmp")["mem"]
        self.assertEqual((m["anon"], m["used"]), (5.5, 25.5))                # 匿名 3 + shmem 2 + 内核 0.5；不活跃页缓存不算工作集

    def test_press_write_failure_keeps_sampling(self):
        # press.jsonl 写不进（这里换成目录）：这一轮的主机现状照常更新、准入用新数据；只记一次日志，5 分钟后再试，恢复后照常追加
        self.counters(ops=1000, ms=8000)
        self.w.sample([])
        os.makedirs(self.w.p.press)
        self.w.info = {"stale": True}
        self.counters(ops=1100, ms=9000)
        self.hosts.advance(self.m.PRESS_EVERY)
        self.w.sample([])
        self.assertNotIn("stale", self.w.info)
        self.assertEqual(self.w.info["press"]["nfs"]["ms"], 10.0)
        self.assertEqual(len(self.w.prows), 1)                              # 基线照常用这一段
        t1 = self.w.plast["t"]
        self.w.sample([])                                                   # 不到 5 分钟：不再试
        self.assertEqual(self.w.plast["t"], t1)
        self.hosts.advance(self.m.PRESS_EVERY)
        self.w.sample([])                                                   # 5 分钟后再试，仍失败：日志只记一次
        self.assertGreater(self.w.plast["t"], t1)
        self.assertEqual(Path(self.w.p.log).read_text().count("press.jsonl 写不进"), 1)
        os.rmdir(self.w.p.press)
        self.hosts.advance(self.m.PRESS_EVERY)
        self.w.sample([])                                                   # 恢复：照常追加
        self.assertEqual(len(self.m.load_jsonl(self.w.p.press)), 1)
        self.assertEqual(len(self.w.prows), 3)

    def test_io_base(self):
        now = self.hosts.now()

        def row(ms, age=0, ops=5.0):
            return {"t": now - age - 1, "ms": ms, "ops": ops}
        n = self.m.IO_BASE_N
        self.assertEqual(self.m.io_base([row(500.0)] * (n - 1), now), (20.0, n - 1))   # 不够一天：取 20 ms
        rows = [row(float(k)) for k in range(1, 301)] + [row(None)] * 50 + [row(900.0, self.m.PRESS_KEEP_S)] * 50
        self.assertEqual(self.m.io_base(rows, now), (285.0, 300))         # 95 分位；没读写的、14 天前的不算
        self.assertEqual(self.m.io_base([row(3.0)] * 400, now), (20.0, 400))   # 平时很快：不低于 20 ms
        self.assertEqual(self.m.io_base([row(900.0, ops=1.0)] * 300 + [row(30.0)] * 300, now), (30.0, 300))   # 每秒不到 2 次的样本不算

    def test_press_history_kept_14_days_and_reloaded(self):
        now = self.hosts.now()
        old = [{"t": now - self.m.PRESS_KEEP_S - 2 * 86400, "ms": 9.0}, {"t": now - 3600, "ms": 4.0}]
        Path(self.w.p.press).write_text("".join(json.dumps(r) + "\n" for r in old))
        w = self.m.Worker("t")                                            # worker 重启：只读回近 14 天的
        self.assertEqual([r["ms"] for r in w.prows], [4.0])
        self.m.append_jsonl(w.p.press, {"t": round(now), "ms": 5.0}, self.m.PRESS_KEEP_S)   # 第一行超出保留期一天以上：整份重写
        self.assertEqual([r["ms"] for r in self.m.load_jsonl(w.p.press)], [4.0, 5.0])
        self.m.append_jsonl(w.p.press, {"t": round(now), "ms": 6.0}, self.m.PRESS_KEEP_S)
        self.assertEqual(len(self.m.load_jsonl(w.p.press)), 3)

    def test_local_dev(self):
        self.assertEqual(self.m.local_dev(), "259:0")                     # cgroup 里本容器读写最多的那块
        (self.cg / "blkio" / "blkio.throttle.io_service_bytes").write_text("Total 0\n")
        self.assertIsNone(self.m.local_dev())                             # /tmp 在 overlay 上（假设备 0:45）：不算
        (self.proc / "self" / "mountinfo").write_text("21 1 0:45 / / rw - overlay overlay rw\n30 21 259:2 / /tmp rw - ext4 /dev/nvme0n1p2 rw\n")
        self.assertEqual(self.m.local_dev(), "259:2")

    def io(self, pid, rchar, wchar=0):
        (self.proc / str(pid)).mkdir(exist_ok=True)
        (self.proc / str(pid) / "io").write_text(f"rchar: {rchar}\nwchar: {wchar}\nsyscr: 1\nsyscw: 1\nread_bytes: 0\nwrite_bytes: {wchar}\n")

    def test_job_io_peaks_and_usage_row(self):
        # 精确采样间隔只由advance推进，CI文件读写耗时不应改变预期峰值。
        base = self.hosts.now() - self.hosts.clock.offset
        self.enterContext(mock.patch.object(self.hosts.clock, "time", side_effect=lambda: base + self.hosts.clock.offset))
        M, tck = 2 ** 20, os.sysconf("SC_CLK_TCK")
        j = {"key": "s", "name": "u", "kind": "slot", "id": "1", "pid": 100, "t0": self.hosts.now(), "gpus": [], "project": "p", "cpus": 4.0, "io": "heavy"}
        self.w.running["s"] = j

        def step(dt, cpu_s, io):
            for pid, (r, w_) in io.items():
                self.io(pid, r, w_)
            procs = {pid: {"ticks": cpu_s * tck if pid == 100 else 0} for pid in io}
            self.w.measure(j, sorted(io), procs, [], {}, {}, [j], self.hosts.advance(dt))
            return j["use"]
        step(0, 0, {100: (0, 0), 101: (0, 0)})                            # 第一轮：只记基线
        u = step(10, 20, {100: (10 * M, 0), 101: (20 * M, M)})
        self.assertEqual((u["rd"], u["wr"], u["rd_b"], u["cores"]), (3.0, 0.1, 30 * M, 2.0))
        step(30, 80, {100: (60 * M, 0), 101: (120 * M, M)})
        u = step(10, 100, {100: (180 * M, M)})                            # 子进程退出、被会话里的父进程回收：计数并进父进程，合计不变
        self.assertEqual((u["rd"], u["rd_b"]), (0.0, 180 * M))
        u = step(25, 150, {100: (180 * M, M)})                            # 窗口满 60 秒（从第二轮起）：150 MiB / 65 秒 → 峰值
        self.assertEqual((u["rd_peak"], u["cores_peak"]), (2.31, 2.0))
        self.assertEqual((u["pks"], u["pk0"]), ([[round(self.hosts.now()), 2.0]], round(self.hosts.now()) - 75))   # 近 CPU_WARM_S 的窗口核数（记账回收用）
        self.assertNotIn("conc", u)                                           # 不用卡的：不记同卡并行数
        u = step(10, 170, {100: (100 * M, M)})                            # 回收者不在树里：合计变小那一轮按 0 算
        self.assertEqual((u["rd"], u["rd_b"]), (0.0, 180 * M))
        self.w.finish("s")
        rec = self.m.load_jsonl(self.w.p.usage)[-1]
        self.assertEqual((rec["rd_b"], rec["wr_b"], rec["rd_peak"], rec["cores_peak"], rec["cpus"], rec["io"]), (180 * M, M, 2.31, 2.0, 4.0, "heavy"))

    def test_conc_time_weighted(self):
        # #67：同卡平均几条 labmon 任务（含自己，按时间加权；占位任务不算），写进用量行的 conc
        tck = os.sysconf("SC_CLK_TCK")
        j = {"key": "s", "name": "u", "kind": "slot", "id": "1", "pid": 100, "t0": self.hosts.now(), "gpus": ["G"], "project": "p"}
        o = {"key": "o", "name": "o", "pid": 200, "gpus": ["G"]}
        h = {"key": "h", "name": "hold_x", "pid": 300, "gpus": ["G"]}
        self.w.running["s"] = j
        procs = {100: {"ticks": tck}}
        self.io(100, 0)
        self.w.measure(j, [100], procs, [], {}, {}, [j], self.hosts.advance(0))
        self.w.measure(j, [100], procs, [], {}, {}, [j, h], self.hosts.advance(30))     # 30 秒只有自己（占位任务不算）
        self.w.measure(j, [100], procs, [], {}, {}, [j, o], self.hosts.advance(90))     # 90 秒有两条
        self.assertEqual(j["use"]["conc"], 1.75)
        self.w.finish("s")
        self.assertEqual(self.m.load_jsonl(self.w.p.usage)[-1]["conc"], 1.75)

    def test_hints_cpus_io_and_labmon_cpus(self):
        h = self.m.hints("python x.py --cpus=8 io=medium   # cpus=4 io=heavy")
        self.assertEqual((h["cpus"], h["io"]), (4.0, "heavy"))
        h = self.m.hints("python x.py --cpus=8 --io=light")
        self.assertEqual((h["cpus"], h["io"]), (None, None))                 # 命令自己的参数不算
        # 取整口径（记账与 LABMON_CPUS 同一个）：四舍五入至少 1，写明 0 的是 0；配额向下取整
        self.assertEqual([self.m.job_cpus(v) for v in (4.0, 1.4, 1.5, 0.3, 0)], [4, 1, 2, 1, 0])
        self.assertEqual((self.m.cpu_cap(7.5), self.m.cpu_cap(17.0), self.m.cpu_cap(0.5), self.m.cpu_cap(None)), (7, 17, 1, None))
        self.assertIsNone(self.m.cpu_quota())                                # 没设上限
        (self.cg / "cpu" / "cpu.cfs_quota_us").write_text("1700000\n")
        (self.cg / "cpu" / "cpu.cfs_period_us").write_text("100000\n")
        self.assertEqual(self.m.cpu_quota(), 17.0)
        # LABMON_CPUS 是给这个任务记账的核数（estimate）：没写 cpus= 又没历史是缺省 1 核，不再是整份配额；写了 cpus=0 的导出 1
        q, = self.hosts.queues({"c": ["a|echo $LABMON_CPUS > a.out   # gpus=0", "b|echo $LABMON_CPUS > b.out   # gpus=0 cpus=3",
                                      "z|echo $LABMON_CPUS > z.out   # gpus=0 cpus=0"]}, "p")
        for d in (q["state"], q["logs"]):
            os.makedirs(d)
        self.w.info = {"cpu_quota": 17.0}
        for name, cmd in self.m.list_jobs(q):
            r = self.w.prep(self.m.new_req("queue", "c", "p", q=q, root=q["root"], queue=q["jobs"], **dict(self.m.hints(cmd), name=name, cmd=cmd.strip())), time.time(), {})
            self.w.start(q, r, [])
            t = time.time()
            while not Path(q["state"], name + ".rc").exists() and time.time() - t < 10:
                time.sleep(0.05)
            Path(q["state"], "current").unlink()                         # 同 finish 收尾：start 见 current 还在就不放（#88）
        self.assertEqual([Path(q["root"], n + ".out").read_text().strip() for n in "abz"], ["1", "3", "1"])
        os.makedirs(self.m.SLOTS)
        self.w.grant(self.req(key="slot:1", cpus=2.0), [])
        self.assertEqual(json.loads(Path(self.m.SLOTS, "1.ok").read_text())["cpus"], 2)

    def test_thread_vars_default_to_labmon_cpus(self):
        # #38：没设的 OMP/MKL/OPENBLAS 线程数缺省同 LABMON_CPUS；worker 自己环境里的、.env 里的、清单行前缀的都不盖；cpus=0 导出 1、线程数也是 1
        e = {"OMP_NUM_THREADS": "", "MKL_NUM_THREADS": "2"}
        self.assertEqual(self.m.cpu_env(e, 3), {"LABMON_CPUS": "3", "OMP_NUM_THREADS": "3", "MKL_NUM_THREADS": "2", "OPENBLAS_NUM_THREADS": "3"})
        show = "echo $LABMON_CPUS $OMP_NUM_THREADS $MKL_NUM_THREADS $OPENBLAS_NUM_THREADS"
        q, = self.hosts.queues({"t": [f"a|{show} > a.out   # gpus=0 cpus=3",
                                      f"b|OMP_NUM_THREADS=8 bash -c '{show}' > b.out   # gpus=0 cpus=0"]}, "p")
        Path(q["root"], "jobs", "q.env").write_text("MKL_NUM_THREADS=4\n")
        q["env"] = str(Path(q["root"], "jobs", "q.env"))
        for d in (q["state"], q["logs"]):
            os.makedirs(d)
        self.w.info = {"cpu_quota": 17.0}
        with mock.patch.dict(os.environ, {"OPENBLAS_NUM_THREADS": "6"}):
            for k in ("OMP_NUM_THREADS", "MKL_NUM_THREADS"):
                os.environ.pop(k, None)
            for name, cmd in self.m.list_jobs(q):
                r = self.w.prep(self.m.new_req("queue", "t", "p", q=q, root=q["root"], queue=q["jobs"], **dict(self.m.hints(cmd), name=name, cmd=cmd.strip())), time.time(), {})
                self.w.start(q, r, [])
                t = time.time()
                while not Path(q["state"], name + ".rc").exists() and time.time() - t < 10:
                    time.sleep(0.05)
                Path(q["state"], "current").unlink()
        self.assertEqual([Path(q["root"], n + ".out").read_text().strip() for n in "ab"], ["3 3 4 6", "1 8 4 6"])

    def test_peers_read_status_with_press_fields(self):
        # 别的主机写的状态带 info.press、运行中任务带读写，用量记录有新字段也有旧行：本机照常读进份额与历史、写出自己的 info.press
        o = {"thr": 2.0, "psi": None, "nfs": {"path": "/data", "addr": "192.0.2.7", "ms": 4.0, "ops": 1.0, "mib": 0.5, "base": 20.0, "n": 3, "need": 288, "floor": 20},
             "disk": {"dev": "nvme0n1", "busy": 1.0, "await": 0.2}}
        now = self.hosts.now()
        self.hosts.status("o", info={"gpus": [], "mem": {}, "disk": [], "started": now - 3600, "press": o},
                          share={"wait_cap_min": 30, "half_life_h": 24, "weight": {}, "use": {}, "run": [["pb", 1.0, now - 600, now + 600]]},
                          running=[running_job("x", "pb", use={"cores": 1.0, "rd": 3.0, "rd_b": 2 ** 30, "cores_peak": 1.5})])
        old = {k: v for k, v in usage_row("old", "pb", now - 7200, now - 3600, ram_peak=1.0).items()
               if k not in ("cores_peak", "rd_peak", "wr_peak", "rd_b", "wr_b", "cpus", "io")}   # 期 1 之前的 worker 写的：没有这些键
        self.hosts.usage("o", [old,
                               usage_row("new", "pb", now - 3000, now - 600, ram_peak=1.0, cores_peak=1.2, rd_b=2 ** 30, rd_peak=40.0, cpus=2.0, io="light")])
        q = self.hosts.queues({"a": ["a1|sleep 30   # gpus=0"]}, "pa")
        try:
            self.w.tick(q, True)
            st = json.loads(Path(self.w.p.status).read_text())
            self.assertEqual(set(st["info"]["press"]), {"thr", "psi", "nfs", "disk"})
            self.assertEqual(self.w.peer, [("pb", 1.0, now - 600, now + 600)])
            self.assertEqual({h["name"]: h.get("rd_peak") for h in self.w.hist if h["host"] == "o"}, {"old": None, "new": 40.0})
            self.assertEqual({j["name"] for j in self.w.running.values()}, {"a1"})
        finally:
            for j in self.w.running.values():
                os.killpg(j["pid"], 9)


class IoYieldTest(UnitBase):
    """共享盘慢时让路（扫描、拷本地依赖推迟，最多推迟 IO_YIELD_MAX_S）与“读写拥塞嫌疑”事件（只记录、不拦）。时刻走夹具的时钟。"""

    NF = {"path": "/data", "addr": "192.0.2.7", "ms": 80.0, "ops": 5.0, "mib": 3.0, "base": 25.0, "n": 300, "need": 288, "floor": 20, "min_ops": 2}

    def test_nfs_slow(self):
        slow = self.m.nfs_slow
        self.assertTrue(slow(self.NF))
        self.assertFalse(slow(dict(self.NF, ops=1.5)))                     # 次数太少：几次小写不决定慢不慢
        self.assertFalse(slow(dict(self.NF, ms=25.0)))                     # 不超过基线
        self.assertFalse(slow(dict(self.NF, ms=None)))                     # 这一分钟没有读写
        self.assertFalse(slow(None))

    def test_yield_defers_with_cap(self):
        # 慢的时候推迟，同一件连着推迟满 30 分钟就照做一次、计时清零；不慢了立即照做；开始推迟时记一次日志
        self.w.slow = self.NF
        t = self.hosts.now()
        self.assertIn("共享盘慢（此刻 80 ms/次，本机基线 25）", self.w.io_yield("scan", t))
        self.assertTrue(self.w.io_yield("scan", t + self.m.IO_YIELD_MAX_S - 1))
        self.assertIsNone(self.w.io_yield("scan", t + self.m.IO_YIELD_MAX_S))
        self.assertTrue(self.w.io_yield("scan", t + self.m.IO_YIELD_MAX_S + 10))   # 重新计时
        self.w.slow = None
        self.assertIsNone(self.w.io_yield("scan", t + self.m.IO_YIELD_MAX_S + 20))
        self.assertEqual(self.w.defer, {})
        log = Path(self.w.p.log).read_text()
        self.assertEqual((log.count("推迟共享盘扫描"), log.count("已推迟满 30 分钟，照做一次共享盘扫描")), (2, 1))

    def test_disk_scan_yields(self):
        # 共享盘扫描：慢时不开始新的一件（状态里 disk.yield 写着），不慢了照常开始
        root = self.d / "data1"
        (root / "alice").mkdir(parents=True)
        d = self.m.Disk(str(root), "t")
        d.step(self.hosts.now(), lambda key, now: "共享盘慢")
        self.assertEqual((d.job, d.brief()["yield"]), (None, "共享盘慢"))
        d.step(self.hosts.now())
        self.assertEqual((d.job[1], d.brief()["yield"]), ("list", None))
        d.job[0].join()

    def test_stage_deferred(self):
        # 拷本地依赖：慢时不起拷贝线程，等待原因写明推迟；推迟满 30 分钟照拷
        src, dst = self.d / "a.pt", self.d / "local" / "a.pt"
        src.write_bytes(b"x" * 10)
        r = {"key": "k", "name": "u", "project": "p"}
        self.w.slow = self.NF
        why = self.w.stage_bg(r, [(str(src), str(dst))])
        self.assertEqual(why, "共享盘慢（此刻 80 ms/次，本机基线 25），推迟拷 1 个本地依赖（最多推迟 30 分钟）")
        self.assertEqual(self.w.stagers, {})
        self.hosts.advance(self.m.IO_YIELD_MAX_S)
        # 拷贝停在闸门上，看完“正在拷”再放行：只拷 10 字节，不拦着的话线程可能在 is_alive 之前就跑完（#178）
        hold, real = threading.Event(), self.m.stage
        with mock.patch.object(self.m, "stage", lambda pairs: (hold.wait(10), real(pairs))[1]):
            self.assertIn("正在从共享盘拷", self.w.stage_bg(r, [(str(src), str(dst))]))
            hold.set()
            self.w.stagers[("k", "u")]["th"].join()
        self.assertIsNone(self.w.stage_bg(r, []))
        self.assertEqual(dst.read_bytes(), b"x" * 10)

    def suspect_setup(self, age_min):
        now = self.hosts.now()
        self.w.hist = [usage_row("train_s%d" % k, "p", now - 86400, now - 86400 + 600, host="o") for k in range(3)]   # 同类跑 10 分钟
        self.w.running["k"] = {"key": "k", "kind": "queue", "name": "train_s9", "project": "p", "t0": now - age_min * 60, "gpus": [], "est_min": None,
                               "est": {"ram": 1.0, "vram": 0.0, "cpus": 1}, "use": {}}
        self.w.running["h"] = {"key": "h", "kind": "queue", "name": "hold_x", "project": "p", "t0": now - 3600, "gpus": [], "est_min": 5,
                               "est": {"ram": 0.0, "vram": 0.0, "cpus": 0}, "use": {}}
        return now

    def test_io_suspect_once_and_no_admission_change(self):
        # 已跑过同类历史的 1.5 倍、共享盘又慢：记一条 io_suspect，同一任务只记一次；不慢、还没到 1.5 倍、占位任务、没有同类历史的都不记；
        # 不改准入：记事件前后的资源快照一样
        now = self.suspect_setup(14)
        self.w.slow = self.NF
        self.w.io_suspect(now)
        self.assertEqual(self.events("io_suspect"), [])                    # 14 分钟 < 10 × 1.5
        self.hosts.advance(60)
        self.w.slow = None
        self.w.io_suspect(now + 60)
        self.assertEqual(self.events("io_suspect"), [])                    # 共享盘不慢
        freeze = mock.patch.object(self.m.time, "time", return_value=now + 61)   # 快照里超了预计的在跑任务按现在估剩余：两次取同一个现在
        with freeze:
            before = self.w.snapshot({})
        self.w.slow = self.NF
        self.w.io_suspect(now + 61)
        self.w.io_suspect(now + 120)
        ev = self.events("io_suspect")
        self.assertEqual([(e["name"], e["ms"], e["base"]) for e in ev], [("train_s9", 80.0, 25.0)])
        self.assertIn("读写拥塞嫌疑：train_s9 已跑 15 分钟，同类历史约 10 分钟（同类近 3 次实际用时）", ev[0]["msg"])
        self.assertEqual(self.w.running["k"]["io_sus"], round(now + 61))
        self.assertNotIn("io_sus", self.w.running["h"])
        with freeze:
            self.assertEqual(self.w.snapshot({}), before)
        self.w.running["k"].pop("io_sus")
        self.w.hist = []                                                   # 只有清单估时：不是同类历史，不记
        self.w.running["k"]["est_min"] = 5
        self.w.io_suspect(now + 180)
        self.assertEqual(len(self.events("io_suspect")), 1)

    def test_io_suspect_by_own_concurrency(self):
        # #86：挤着跑的任务和并行数相近的同类记录比，不和单跑的比：同类单跑 10 分钟、并行 6 条 40 分钟，它并行约 6 条、跑了 20 分钟不记嫌疑
        now = self.suspect_setup(20)
        self.w.hist = ([usage_row("train_s%d" % k, "p", now - 86400, now - 86400 + 600, host="o", conc=1.0) for k in range(3)]
                       + [usage_row("train_s%d" % k, "p", now - 7200, now - 7200 + 2400, host="o", conc=6.0) for k in range(3, 6)])
        self.w.running["k"]["use"]["conc"] = 6.0
        self.w.slow = self.NF
        self.w.io_suspect(now)
        self.assertEqual(self.events("io_suspect"), [])
        self.w.io_suspect(now + 41 * 60)                                     # 61 分钟 > 40 × 1.5
        ev, = self.events("io_suspect")
        self.assertIn("同类历史约 40 分钟（同类近 3 次（同卡并行约 6 条）实际用时）", ev["msg"])

    def test_io_suspect_lists_same_machine(self):
        # 多主机：同一物理机（共享盘 clientaddr 相同）上别的容器在跑的任务列进事件；别的物理机的、状态过期的、占位任务不列
        now = self.suspect_setup(20)
        same, other = {"nfs": dict(self.NF)}, {"nfs": dict(self.NF, addr="192.0.2.99")}
        self.hosts.status("o", info={"gpus": [], "mem": {}, "disk": [], "started": now - 3600, "press": same},
                          running=[running_job("x1", "pb"), running_job("hold_y", "pb", hold=True)])
        self.hosts.status("q", info={"gpus": [], "mem": {}, "disk": [], "started": now - 3600, "press": other}, running=[running_job("far", "pc")])
        self.hosts.status("s", age=self.m.STATUS_STALE_S + 60, info={"gpus": [], "mem": {}, "disk": [], "started": now - 3600, "press": same},
                          running=[running_job("old", "pd")])
        self.w.info = {"press": same}
        self.w.peers(now)
        self.assertEqual(self.w.peer_box, [("o", "pb", "x1")])
        self.w.slow = self.NF
        self.w.io_suspect(now)
        ev, = self.events("io_suspect")
        self.assertEqual(ev["box"], ["o 的 x1"])
        self.assertIn("同一物理机上还在跑：o 的 x1", ev["msg"])
        self.assertIn("80 ms/次（本机基线 25），5.0 次/秒", ev["msg"])        # 次数只用本机读到的这一份，不按容器数相加


class ProjectDiskTest(UnitBase):
    """共享盘按项目（#53）：登记了清单的项目根（本机与别的主机状态里的 storage.projects）连同父目录拆开，项目根下的一级目录各成一个单位；
    各主机的用量行里新结束的清单任务（成败都算）让它的项目目录提前重扫（disk_ends，取代 finish 里只认本机跑成功的 hint）。"""

    def scan(self, now):
        for _ in range(200):
            self.w.scan_local([], now)
            jobs = [d.job for d in (self.w.disk, self.w.ldisk) if d.job]
            if not jobs:
                return
            for j in jobs:
                j[0].join()

    def test_roots_split_and_ends_from_all_hosts(self):
        d = self.d
        for rel in ("projects/pa/cache/w.bin", "projects/pa/out/r.txt", "projects/pa/top.txt", "projects/pb/x.bin", "bob/c/z.bin"):
            (d / rel).parent.mkdir(parents=True, exist_ok=True)
            (d / rel).write_bytes(b"x" * 100)
        pa, pb = str(d / "projects" / "pa"), str(d / "projects" / "pb")
        self.w.disk = self.m.Disk(str(d), "t")
        now = self.hosts.now()
        self.scan(now)
        u = self.w.disk.ix["units"]
        self.assertIn(pa, u)                                                     # 还没有登记：照旧到二级目录
        self.hosts.status("u", storage={"projects": {pa: "pa"}})                # 项目根只在别的主机的状态里
        self.w.peers(now)
        self.scan(now + 61)                                                       # 新的项目根：不等 10 分钟就重列
        u = self.w.disk.ix["units"]
        self.assertTrue({f"{pa}/cache", f"{pa}/out", f"{pa}/.", pb} <= set(u), sorted(u))
        self.assertNotIn(pa, u)
        x = self.m.Disk(str(d), "x")
        x.want([str(d / "alice" / "projects" / "px"), "/elsewhere/p", str(d / "top")])
        self.assertEqual(x.forced(), {str(d / "alice" / "projects"), str(d / "alice" / "projects" / "px")})   # 第二级起到项目根；别的盘上的、第一级的不管
        self.assertIn(pa, self.w.disk.ix["split"])
        self.assertTrue(all(u[k].get("b") is not None for k in (f"{pa}/cache", f"{pa}/out", f"{pa}/.")))
        far = now + 10 ** 6
        for r in u.values():
            r["due"] = far
        self.hosts.usage("u", [{"t0": now - 600, "t1": now - 10, "root": pa + "/run", "queue": "q.txt", "name": "j", "project": "pa", "rc": "1"},
                               {"t0": now - 9000, "t1": now - 7200, "root": pb, "queue": "q.txt", "name": "old", "project": "pb", "rc": "0"}])
        self.w.reload_hist()
        self.w.disk_ends(now)
        self.assertTrue(all(u[k]["due"] < far for k in (f"{pa}/cache", f"{pa}/out", f"{pa}/.")))   # 别的主机上失败的也算
        self.assertEqual((u[pb]["due"], u[str(d / "bob" / "c")]["due"]), (far, far))   # 只认近一小时结束的；别的项目不动
        for r in u.values():
            r["due"] = far
        self.w.disk_ends(now + 10)
        self.assertEqual({r["due"] for r in u.values()}, {far})                # 已提前过的不再提前
        self.hosts.usage("u", [{"t0": now, "t1": now + 20, "root": pb, "queue": "q.txt", "name": "new", "project": "pb", "rc": "0"}])
        self.w.reload_hist()
        self.w.disk_ends(now + 30)
        self.assertLess(u[pb]["due"], far)


    def test_ends_hinted_after_taking_lease(self):
        # PR #56 审查：没拿到扫描租约（没有索引）时读到的结束记录不算提前过，接手租约、读进索引后再提前重扫
        d = self.d
        (d / "projects" / "pa").mkdir(parents=True)
        (d / "projects" / "pa" / "w.bin").write_bytes(b"x" * 100)
        pa = str(d / "projects" / "pa")
        self.w.disk = self.m.Disk(str(d), "t")
        now = self.hosts.now()
        self.scan(now)
        lease = os.path.join(self.w.disk.dir, "lease")
        with open(lease, "w") as f:
            f.write("other %d" % now)                                         # 别的主机接着扫
        self.w.disk = self.m.Disk(str(d), "t")                                # 这台重启：租约在别人手上
        self.hosts.usage("u", [{"t0": now - 600, "t1": now - 10, "root": pa + "/run", "queue": "q.txt", "name": "j", "project": "pa", "rc": "0"}])
        self.w.reload_hist()
        self.w.scan_local([], now + 1)
        self.assertIsNone(self.w.disk.ix)
        later = now + self.m.SCAN_LEASE_S + 60                                # 那台不扫了：这台接手
        self.assertTrue(self.w.disk.lease(later))
        far = later + 10 ** 6
        for r in self.w.disk.ix["units"].values():
            r["due"] = far
        self.w.disk_ends(later)
        self.assertLess(self.w.disk.ix["units"][pa]["due"], far)


class LocalDiskTest(UnitBase):
    """容器根盘开机以来的新写入（#149）：LocalDisk 在假根盘上扫（只进开机以后动过的目录、跳过 /proc 等、labmon 目录拆到各项目）、
    借来的主机只数借来以后的、labmon 之外的新写入变了 LOCAL_DRIFT 才提前重扫；rootfs_info 的可信判定与 /dev/shm；scan_local 的接线。
    df 用假的 statvfs（根盘 750 GiB 配额、宿主盘 3.5 TiB，已用 self.used）：真的会随跑测试这台机器的写入变。"""

    def extra(self):
        self.root = self.d / "root"
        self.used = 2 * 2 ** 30
        return {"LABMON_ROOTFS": str(self.root), "LABMON_LOCAL": str(self.root / "tmp" / "labmon")}

    def put(self, rel, n):
        f = self.root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_bytes(b"x" * n)

    def mark(self):
        """一个与前后写入的 ctime 分得开的时刻。"""
        time.sleep(0.05)
        t = time.time()
        time.sleep(0.05)
        return t

    def df(self, host=3584):
        def f(path):
            if str(path).endswith("etc/hosts"):
                if host is None:
                    raise OSError("no such file")
                tot = host * 2 ** 30
            else:
                tot = 750 * 2 ** 30
            return SimpleNamespace(f_blocks=tot // 4096, f_bfree=(tot - self.used) // 4096, f_bavail=(tot - self.used) // 4096, f_frsize=4096)
        return f

    def scan(self, d, now):
        """一直走到没有该做的：返回做了的几件（"list" 或单位路径）。"""
        out = []
        with mock.patch.object(os, "statvfs", self.df()):
            for _ in range(200):
                d.step(now)
                if not d.job:
                    return out
                out.append(d.job[1])
                d.job[0].join()
        return out

    def R(self, p):
        return f"{self.root}/{p}"

    def test_scan_new_writes(self):
        self.put("usr/lib/big.so", 400 * 1024)                                    # 镜像里的（开机以前的）
        self.put("etc/old.conf", 4096)
        boot = self.mark()
        for rel, n in (("root/.cache/hf/model.bin", 400 * 1024), ("root/.cache/pip/x.whl", 40 * 1024), ("root/notes.txt", 4096),
                       ("data/out/run1/ckpt.pt", 800 * 1024), ("tmp/other.bin", 4096), ("proc/self/junk", 4096),
                       ("tmp/labmon/cache/proj-a/w.pt", 12 * 1024), ("tmp/labmon/jobs/proj-a/j1/s.bin", 8 * 1024)):
            self.put(rel, n)
        d = self.m.LocalDisk("t")
        d.setup(boot, boot)
        now = self.hosts.now() + 10
        self.scan(d, now)
        R = self.R
        self.assertFalse([u for u in d.ix["units"] if u.startswith((R("usr"), R("etc"), R("proc")))])   # 开机以前的目录整棵不进；/proc 不进
        s = d.summary()
        w = s["wrote"]
        self.assertEqual((w["since"], w["n"], w["pending"], w["more"]), (boot, 5, 0, [0, 0]))       # labmon 目录不算
        self.assertEqual([x[0] for x in w["top"][:3]], [R("data/out/run1"), R("root/.cache/hf"), R("root/.cache/pip")])   # 按前三级汇总、按占用排
        self.assertEqual(sorted(x[0] for x in w["top"][3:]), [R("root/."), R("tmp/.")])              # 一、二级目录本层的文件
        self.assertEqual(w["b"], sum(x[1] for x in w["top"]))
        self.assertTrue(all(x[2] and x[2] >= boot - 1 for x in w["top"]))                             # 最近写入取 ctime
        a = s["local"]["proj-a"]
        self.assertEqual(set(s["local"]), {"proj-a"})                                                    # labmon 目录拆到各项目的缓存与单格临时
        self.assertTrue(a["cache"] >= 12 * 1024 and a["scratch"] >= 8 * 1024)
        self.assertGreaterEqual(s["own"], a["cache"] + a["scratch"])
        self.assertTrue((self.root / "tmp" / "labmon" / "disk.json").exists())                         # 索引在容器本地（续租即清）

        # 对账：labmon 之外的新写入变了不到 LOCAL_DRIFT 只列目录；变了这么多，最近一天有写入的单位提前重扫（大文件追加，目录修改时刻看不出）
        with open(self.root / "data/out/run1/ckpt.pt", "ab") as f:
            f.write(b"y" * 400 * 1024)
        self.used += 2 ** 20
        self.assertEqual(self.scan(d, now + 601), ["list"])
        self.used += 100 * 2 ** 20
        got = self.scan(d, now + 1202)
        self.assertEqual(got[0], "list")
        self.assertIn(R("data/out"), got)
        self.assertGreaterEqual(d.summary()["wrote"]["top"][0][1], 1200 * 1024)

    def test_borrowed_counts_since_borrow(self):
        boot = self.mark()
        self.put("root/.cache/hf/theirs.bin", 400 * 1024)                         # 借来以前对方写的
        since = self.mark()
        self.put("root/.cache/hf/ours.bin", 40 * 1024)                            # 借来以后：在旧的上层目录里新建（只按借来时刻剪枝会漏掉它）
        self.put("work/new/x.bin", 8 * 1024)
        d = self.m.LocalDisk("t")
        d.setup(boot, since, True)
        self.scan(d, self.hosts.now() + 10)
        w = d.summary()["wrote"]
        R = self.R
        self.assertEqual((w["since"], w["n"]), (since, 2))
        self.assertEqual({x[0] for x in w["top"]}, {R("root/.cache/hf"), R("work/new/x.bin")})
        self.assertLess(w["b"], 400 * 1024)                                                             # 对方的那个不算
        n = len(d.ix["units"])
        d.setup(boot, since + 100, True)                                                                # 借用中 guest 指令重下：取这次借用里最早的时刻，索引不作废
        self.assertEqual((d.cfg["since"], len(d.ix["units"])), (since, n))
        d.setup(boot, boot)                                                                             # 还了（或不是借来的）：换扫法，索引作废
        self.assertEqual((d.cfg["since"], d.ix), (boot, {"cfg": d.cfg}))

    def test_split_units_count_to_project(self):
        # labmon 目录里扫得太慢被拆开的单位（cache/proj-a/models、本层的 cache/proj-a/.、jobs/proj-a/j1）照样按前两段算到所属项目（PR #152 Codex 指出）；
        # cache、jobs 本层的文件不归哪个项目，只进 own
        d = self.m.LocalDisk("t")
        d.setup(None, None)
        L = str(self.root / "tmp" / "labmon")
        d.ix["units"] = {f"{L}/cache/proj-a/models": {"b": 300, "n": 2}, f"{L}/cache/proj-a/.": {"b": 20, "n": 1}, f"{L}/jobs/proj-a/j1": {"b": 50, "n": 1},
                         f"{L}/cache/proj-b": {"b": 7, "n": 1}, f"{L}/cache/.": {"b": 5, "n": 1}, f"{L}/.": {"b": 3, "n": 1}}
        s = d.summary()
        self.assertEqual(s["local"], {"proj-a": {"cache": 320, "scratch": 50}, "proj-b": {"cache": 7, "scratch": 0}})
        self.assertEqual(s["own"], 385)

    def test_local_only_when_unsure(self):
        # 根盘测不准（不是 overlay、没配额、不知道开机时刻）：只扫 labmon 目录，给各项目的缓存与单格临时，不给 labmon 之外的新写入
        self.put("root/notes.txt", 4096)
        self.put("tmp/labmon/cache/proj-a/w.pt", 12 * 1024)
        d = self.m.LocalDisk("t")
        d.setup(None, None)
        self.scan(d, self.hosts.now() + 10)
        L = str(self.root / "tmp" / "labmon")
        self.assertTrue(all(u.startswith(L + "/") for u in d.ix["units"]))
        s = d.summary()
        self.assertIsNone(s["wrote"])
        self.assertGreaterEqual(s["local"]["proj-a"]["cache"], 12 * 1024)

    def test_rootfs_info(self):
        proc = self.d / "proc"
        proc.mkdir()
        self.m.PROC = str(proc)
        mounts = proc / "mounts"
        ov = "overlay / overlay rw,relatime,lowerdir=/l,upperdir=/u,workdir=/w 0 0\n"
        self.used = 3 * 2 ** 30
        with mock.patch.object(os, "statvfs", self.df()):
            mounts.write_text(ov + "tmpfs /dev/shm tmpfs rw,nosuid,nodev 0 0\n")                       # 与宿主共用的 /dev/shm（29 就是）：不算这台的
            r = self.m.rootfs_info()
            self.assertEqual((r["fs"], r["ok"], r["used"], r["total"], "shm" in r), ("overlay", True, 3.0, 750.0, False))
            mounts.write_text(ov + "shm /dev/shm tmpfs rw,nosuid,nodev,noexec,relatime,size=65536k 0 0\n")   # 容器私有的：续租同样清掉
            self.assertEqual(self.m.rootfs_info()["shm"], 3.0)
            mounts.write_text("/dev/sda1 / ext4 rw 0 0\n")
            self.assertEqual(self.m.rootfs_info()["ok"], False)                                      # 不是 overlay：测不准
        mounts.write_text(ov)
        with mock.patch.object(os, "statvfs", self.df(host=750)):
            self.assertEqual(self.m.rootfs_info()["ok"], False)                                      # 根盘与宿主盘一样大：没配额，已用不只是这个容器的
        with mock.patch.object(os, "statvfs", self.df(host=None)):
            self.assertEqual(self.m.rootfs_info()["ok"], False)                                      # 看不出宿主盘

    def test_worker_wiring(self):
        # scan_local：根盘测得准、知道开机时刻时扫整个根盘，数开机以来的；借来的主机数借来以后的；测不准时 wrote 为 None
        st = time.time() - 60
        self.put("root/w.bin", 8192)
        w = self.w

        def go():
            now = self.hosts.now() + 10
            with mock.patch.object(os, "statvfs", self.df()):
                for k in range(60):
                    w.scan_local([], now + k)
                    if w.ldisk.job:
                        w.ldisk.job[0].join()
            return w.storage

        w.info = {"started": st, "rootfs": {"ok": True}}
        s = go()
        self.assertEqual((s["wrote"]["since"], s["wrote"]["n"], s["projects"]), (round(st), 1, {}))
        # 借来的时刻取文件自己的 ctime 往前 0.1 秒，不靠 time.time() 与文件时刻的先后（文件时刻按内核粗时钟，可能早几毫秒，#70）；
        # 写在一秒的后段：借来时刻四舍五入会进到下一秒、晚于文件，往下取整才数得到它
        time.sleep(1.2)                                                                                 # w.bin 与借来时刻隔开一秒以上
        while not 0.7 <= time.time() % 1 < 0.8:
            time.sleep(0.01)
        self.put("root/ours.bin", 4096)
        g = (self.root / "root" / "ours.bin").stat().st_ctime - 0.1
        w.ovr = [{"kind": "guest", "target": None, "t": g}]
        s = go()
        self.assertEqual((s["wrote"]["since"], s["wrote"]["n"]), (int(g), 1))                         # 借来以前的 w.bin 不算，借来之后的 ours.bin 算
        w.ovr = [{"kind": "guest", "target": None, "t": g + 30}]                                          # 指令重下：沿用最早的
        self.assertEqual(go()["wrote"]["since"], int(g))
        w.info = {"started": st, "rootfs": {"ok": False}}
        self.assertIsNone(go()["wrote"])


class ScanTimingTest(UnitBase):
    """扫描的节奏（#153）：耗时按扫描本身记（不是主循环的一拍）、做完一件不等下一拍就接着下一件（Worker.scan_chain）、
    一件接一件时合起来照样守限速、共享盘慢时照样让路、接连做的时候索引不每件都写。共享盘 Disk 与本地盘 LocalDisk 各测一遍。"""

    NF = IoYieldTest.NF

    def extra(self):
        self.root = self.d / "root"
        return {"LABMON_ROOTFS": str(self.root), "LABMON_LOCAL": str(self.root / "tmp" / "labmon")}

    def tree(self):
        """共享盘与本地盘各放几个小目录，返回 (共享盘, 本地盘) 两个扫描者。"""
        data = self.d / "data1"
        for rel in ("alice/a/x.bin", "alice/b/y.bin", "bob/c/z.bin", "top.sh"):
            (data / rel).parent.mkdir(parents=True, exist_ok=True)
            (data / rel).write_bytes(b"x" * 100)
        L = self.root / "tmp" / "labmon"
        for rel in ("cache/proj-a/w.pt", "cache/proj-b/w.pt", "jobs/proj-a/j1/s.bin"):
            (L / rel).parent.mkdir(parents=True, exist_ok=True)
            (L / rel).write_bytes(b"x" * 100)
        ld = self.m.LocalDisk("t")
        ld.setup(None, None)
        return self.m.Disk(str(data), "t"), ld

    def test_cost_is_scan_itself(self):
        # 隔一拍（10 秒）才收结果：记的耗时是扫描本身的，扫完的时刻也不是收结果的那一拍（旧代码两者都按收的时刻，29 上每个单位都记成 10.3 秒）
        for d in self.tree():
            with self.subTest(d=type(d).__name__):
                now = self.hosts.now()
                d.step(now)
                self.assertEqual(d.job[1], "list")
                d.job[0].join()
                d.step(now + 10)
                self.assertLessEqual(d.ix["listed"], round(now) + 1)
                u = d.job[1]
                d.job[0].join()
                d.step(now + 20)
                r = d.ix["units"][u]
                self.assertLess(r["s"], 1)
                self.assertLessEqual(r["t"], round(now + 10) + 1)
                self.assertGreaterEqual(r["due"], r["t"] + self.m.SCAN_HOT_S - 1)
                d.job[0].join()

    def test_pace_across_jobs(self):
        # 一件接一件的小活（每件不满 20 次）合起来也守每秒 iops 次；闲下来再开始时从头算，闲着的时间不攒成一阵猛扫
        rate = {}
        t0 = time.monotonic()
        for _ in range(10):
            p = self.m.Pace(200, None, rate)
            for _ in range(5):
                p()
        self.assertGreaterEqual(time.monotonic() - t0, 0.15)            # 50 次、每秒 200 次：约 0.2 秒（第一批 20 次不等）
        time.sleep(0.5)
        t0 = time.monotonic()
        p = self.m.Pace(200, None, rate)
        for _ in range(40):
            p()
        self.assertGreaterEqual(time.monotonic() - t0, 0.08)            # 闲了 0.5 秒：不攒下 100 次的额度
        p = self.m.Pace(200, 1e-9, dict(rate))                          # 超时拆开按这一件自己的次数：不满 20 次的不超时
        for _ in range(15):
            p()

    def test_chain_without_waiting_for_tick(self):
        # Worker.scan_chain（主循环拍与拍之间每 0.5 秒调）：线程做完一件就收结果、开下一件，不等下一拍；两种扫描都是
        w = self.w
        w.disk, w.ldisk = self.tree()
        now = self.hosts.now()
        for d in (w.disk, w.ldisk):
            d.step(now)
        for _ in range(50):
            jobs = [d.job for d in (w.disk, w.ldisk) if d.job]
            if not jobs:
                break
            for j in jobs:
                j[0].join()
            w.scan_chain(now)
        for d in (w.disk, w.ldisk):
            self.assertIsNone(d.job)
            self.assertTrue(d.ix["units"])
            self.assertTrue(all(r.get("b") is not None for r in d.ix["units"].values()), d.ix["units"])

        # 共享盘慢：收完上一件就不开下一件（yield 写着），不慢了照常开
        d = w.ldisk
        d.hint(d.root)
        d.step(now + 100)
        d.job[0].join()
        w.slow = self.NF
        w.scan_chain(now + 100)
        self.assertIsNone(d.job)
        self.assertIn("共享盘慢", d.brief()["yield"])
        w.slow = None
        d.step(now + 101)
        self.assertIsNotNone(d.job)
        d.job[0].join()

    def test_run_loop_chains(self):
        # 主循环拍与拍之间调 scan_chain
        class Stop(Exception):
            pass
        ticks, calls = [], []

        def tick(*a):
            ticks.append(1)
            if len(ticks) > 1:
                raise Stop

        def chain(now):
            calls.append(now)
            raise Stop
        sig = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
        self.w.info = {"mem": {}}
        try:
            with mock.patch.object(self.w, "tick", tick), mock.patch.object(self.w, "scan_chain", chain), self.assertRaises(Stop):
                self.w.run()
        finally:
            for s, h in sig.items():
                signal.signal(s, h)
        self.assertEqual((len(ticks), len(calls)), (1, 1))

    def test_index_saved_when_idle(self):
        # 接连做的时候索引最多 SCAN_SAVE_S 写一次（共享盘上整份重写），这一轮做完立刻写
        d, _ = self.tree()
        now = self.hosts.now()
        d.step(now)
        d.job[0].join()
        d.step(now + 0.1)                       # 收了列目录、开第一个单位：第一次写
        u = d.job[1]
        d.job[0].join()
        d.step(now + 0.2)                       # 收了第一个单位、开下一个：不到 SCAN_SAVE_S 不写
        self.assertIsNotNone(d.job)
        ix = json.loads(Path(d.ixf).read_text())
        self.assertIsNone(ix["units"][u].get("b"))
        for _ in range(50):
            if not d.job:
                break
            d.job[0].join()
            d.step(now + 0.3)
        ix = json.loads(Path(d.ixf).read_text())
        self.assertTrue(all(r.get("b") is not None for r in ix["units"].values()))


if __name__ == "__main__":
    unittest.main()

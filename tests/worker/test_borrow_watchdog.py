"""借用机约束（Guest）、外来进程作废（Void）、借用撤离（BorrowEvac）与保活看门狗（Watchdog）测试。"""
from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent, _HERE.parent.parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from fixtures import WORKER, Hosts, load_worker, worker_env  # noqa: E402
from helpers import UnitBase  # noqa: E402


class GuestTest(UnitBase):
    """借来的主机（guest 指令）：给对方留的量、对方超出预留、整台不放、快撞上限、被挤掉、内核杀了对方的进程。用假 cgroup。"""

    KEEP = {"vram": 8, "ram": 16, "cpu": 4}

    def extra(self):
        return {"LABMON_CGROUP": str(self.d / "cg")}

    def guest(self, keep=KEEP, **kw):
        self.w.ovr = [dict({"kind": "guest", "target": "a1", "t": 0}, **({"keep": keep} if keep else {}), **kw)]

    def oom(self, n):
        """容器的 oom_kill 计数（cgroup v2 memory.events）。"""
        (self.d / "cg").mkdir(exist_ok=True)
        (self.d / "cg" / "memory.events").write_text("low 0\noom_kill %d\n" % n)

    def test_keep_left(self):
        # 单卡就是对方的卡：留 8 GiB 减去对方已用；多卡只留 0 号卡与对方有进程的卡；借来时对方空着（hold 为假）或不是借来的不留
        self.cards(40000)
        self.assertEqual(self.w.keep_left(0, "GPU-a"), 0.0)
        self.guest()
        self.w.other["vram"] = {"GPU-a": 2048.0}
        self.assertEqual(self.w.keep_left(0, "GPU-a"), 8 * 1024 - 2048)
        self.w.other["vram"] = {"GPU-a": 10000.0}
        self.assertEqual(self.w.keep_left(0, "GPU-a"), 0.0)                              # 对方用的已超过预留：没有“还没用上的”
        self.cards(40000, 40000, 40000)
        self.w.other["vram"] = {"GPU-b": 1000.0}
        self.assertEqual([self.w.keep_left(i, u) for i, u in ((0, "GPU-a"), (1, "GPU-b"), (2, "GPU-c"))], [8192.0, 7192.0, 0.0])
        self.guest(dict(self.KEEP, hold=False))
        self.assertEqual(self.w.keep_left(0, "GPU-a"), 0.0)

    def test_guest_scan_and_block(self):
        # 对方某张卡超出预留：只那张卡不放；内存或 CPU 超出：整台不放；回到预留以内后 GUEST_QUIET_S 内仍算着；变化时各记一次事件
        gpus = self.cards(40000, 40000)
        self.guest()
        t = time.time()
        self.w.other = {"vram": {"GPU-b": 9000.0}, "ram": 10.0, "cpu": 2.0, "ka": {}}
        self.w.guest_scan(t)
        self.assertEqual(self.w.back, {"GPU-b": "卡 1：对方用 8.8 GiB 显存，预留 8"})
        self.assertIsNone(self.w.guest_block())                                           # 只超出一张卡：整台照放
        self.assertIn("这部分不再放新任务", self.events("guest")[-1]["msg"])
        self.w.other["ram"] = 20.0
        self.w.guest_scan(t + 1)
        self.assertEqual(sorted(self.w.back), ["GPU-b"])                                   # 内存首轮超滞回上限：尚未满两轮，暂不触发
        self.w.guest_scan(t + 2)
        self.assertEqual(sorted(self.w.back), ["GPU-b", "ram"])
        self.assertEqual(self.w.guest_block(), "借来的主机：内存：对方用 20.0 GiB，预留 16，暂不放行")
        self.assertEqual(len(self.events("guest")), 1)                                   # 仍是“超出”：不重复记
        self.w.other = {"vram": {}, "ram": 1.0, "cpu": 0.5, "ka": {}}
        self.w.guest_scan(t + 3)
        self.assertEqual((self.w.back, sorted(self.w.back_last)), ({}, ["GPU-b", "ram"]))  # 回落：仍记着，静默期内不放
        self.assertEqual(self.w.guest_block(), "借来的主机：对方的内存 0 分钟前超出预留，暂不放行")
        self.assertIn("回到预留以内", self.events("guest")[-1]["msg"])
        self.w.guest_scan(t + 3 + self.m.GUEST_QUIET_S)
        self.assertEqual((self.w.back_last, self.w.guest_block()), ({}, None))
        # 放行时那张卡不给：对方在卡 1 上超出（或刚回落），请求 1 张卡时只剩卡 0；两张卡都被对方占着就等，原因写明
        self.w.other["vram"] = {"GPU-b": 9000.0}
        self.w.guest_scan(t + 3 + self.m.GUEST_QUIET_S)
        starts = []
        self.w.launch = lambda r, sel: starts.append([c["uuid"] for c in sel])
        self.assertIsNone(self.place(self.req(project="a1", ngpu=1, vram=1.0), gpus))
        self.assertEqual(starts, [["GPU-a"]])
        self.assertEqual(self.req(ngpu=1, vram=1.0)["held"], ("guest", "借来的主机只给 a1 用"))   # 别的项目被指令挡住，不进排队
        self.w.other["vram"] = {"GPU-a": 9000.0, "GPU-b": 9000.0}
        self.w.guest_scan(t + 4 + self.m.GUEST_QUIET_S)
        why, res = self.place(self.req(project="a1", ngpu=1, vram=1.0), gpus)
        self.assertTrue(res)
        self.assertIn("对方在用卡 0,1（超出预留或刚回落，10 分钟内不放）", why)
        self.assertIn("已扣给对方的预留", why)
        # 借来时对方空着（hold 为假）或旧指令没带 keep：对方有 GPU 进程的卡就算超出
        self.guest(dict(self.KEEP, hold=False))
        self.w.other = {"vram": {"GPU-a": 100.0}, "ram": 1.0, "cpu": 0.5, "ka": {}}
        self.w.guest_scan(t + 5 + self.m.GUEST_QUIET_S)
        self.assertEqual(self.w.back, {"GPU-a": "卡 0：对方用 0.1 GiB 显存，借来时对方空着"})
        self.guest(None)
        self.w.guest_scan(t + 6 + self.m.GUEST_QUIET_S)
        self.assertEqual(list(self.w.back), ["GPU-a"])
        self.w.ovr = []                                                                     # 还了：全清
        self.w.guest_scan(t + 7 + self.m.GUEST_QUIET_S)
        self.assertEqual((self.w.back, self.w.back_last, self.w.tight), ({}, {}, None))

    def test_unstoppable_keepalive_card_in_plan(self):
        # #45：两卡借来的主机，卡 0 上的单元还要 30 分钟，卡 1 上有对方另起、ka.sh 停不了的保活（只占 6 GiB）：真放行不放卡 1，推演也不放，
        # 等着的单元排在 30 分钟后的卡 0（旧推演清空了 owner，排在马上、卡 1）。保活没了：推演当轮重推（不等 FORECAST_EVERY）、排到马上的卡 1；
        # 真放行照旧挡 GUEST_QUIET_S（刚回落是此刻才有的，推演不模拟，#25）
        now = time.time()
        gpus = self.cards(10000, 34000)
        self.guest(dict(self.KEEP, hold=False))
        self.w.running["slot:1"] = {"key": "slot:1", "kind": "slot", "name": "r1", "project": "a1", "t0": now, "est_min": 30, "gpus": ["GPU-a"],
                                    "est": {"ram": 1.0, "vram": 30.0}, "use": {}, "tag": None, "excl": None}
        self.w.other = {"vram": {"GPU-b": 6000.0}, "ram": 1.0, "cpu": 0.5, "ka": {"GPU-b": [5300]}, "gid": {"GPU-b": {5300}}, "ka_cpu": 0.0}
        self.w.guest_scan(now)
        r = self.req(key="slot:2", project="a1", name="u2", ngpu=1, vram=9.0, est_min=10)
        self.w.forecast([], [r], {}, now, self.m.POLICY)
        u2 = next(j for ln in self.w.plan["lanes"] for j in ln["jobs"] if j["name"] == "u2")
        self.assertEqual((u2["t0"], u2["gpus"], u2.get("after")), (round(now + 1800), [0], [["a1", "r1"]]))
        cards, why, res = self.m.place(self.w.as_job(r), self.w.snapshot({}, gpus), now)
        self.assertIsNone(cards)
        self.assertIn("卡 1 上有对方另起、ka.sh 停不了的保活，不放（要停请对方停）", why)
        self.w.other = dict(self.w.other, vram={}, ka={}, gid={})
        self.w.guest_scan(now + 1)
        self.assertIsNotNone(self.m.place(self.w.as_job(r), self.w.snapshot({}, gpus), now + 1)[1])   # 真放行：刚回落，10 分钟内仍不放
        self.w.forecast([], [r], {}, now + 2, self.m.POLICY)
        u2 = next(j for ln in self.w.plan["lanes"] for j in ln["jobs"] if j["name"] == "u2")
        self.assertEqual((self.w.plan["t"], u2["t0"], u2["gpus"]), (now + 2, round(now + 2), [1]))

    def test_guest_cpu_two_rounds_and_keepalive_cores(self):
        """对方的 CPU（#29）：保活进程树这一段的核数从 labmon 之外的里扣掉（ka_cores，上一轮没有的进程不计）；
        超出预留连着两轮才算，刚停的保活留下的一轮尖峰不挡放行。"""
        t = time.time()
        self.guest()
        self.w.other = {"vram": {}, "ram": 1.0, "cpu": 6.0, "ka": {}}
        self.w.guest_scan(t)
        self.assertEqual((self.w.back, self.w.guest_block()), ({}, None))           # 一轮超出：不算
        self.w.other["cpu"] = 1.0
        self.w.guest_scan(t + 10)
        self.w.other["cpu"] = 6.0
        self.w.guest_scan(t + 20)
        self.assertEqual(self.w.back, {})                                           # 中间回落过：重新数
        self.w.guest_scan(t + 30)
        self.assertEqual(self.w.back, {"cpu": "CPU：对方用 6.0 核，预留 4"})
        self.assertEqual(self.w.guest_block(), "借来的主机：CPU：对方用 6.0 核，预留 4，暂不放行")
        procs = {300: {"ppid": 1, "ticks": 0}, 301: {"ppid": 300, "ticks": 0}}
        self.assertEqual(self.w.ka_cores(procs, [300, 301], t), 0.0)              # 第一轮没有区间
        tck = os.sysconf("SC_CLK_TCK")
        procs = {300: {"ppid": 1, "ticks": 10 * tck}, 301: {"ppid": 300, "ticks": 5 * tck}}
        self.assertAlmostEqual(self.w.ka_cores(procs, [300, 301], t + 10), 1.5)   # (10 + 5) 秒 / 10 秒

    def test_guest_ram_hysteresis_and_two_rounds(self):
        """借用机对方内存滤波（#263）：贴 4.0 GiB 预留线 4.0–4.3 GiB 抖动不触发退让也不重置冷却窗；
        连续两轮超过滞回上限（4.5 GiB）触发退让，退让后需回落至 <= 4.0 GiB 才清零计数并进入 10 分钟冷却。"""
        t = time.time()
        self.guest(dict(self.KEEP, ram=4.0))
        self.assertAlmostEqual(self.m.guest_ram_hi(4.0), 4.5)
        self.assertAlmostEqual(self.m.guest_ram_hi(16.0), 17.6)
        self.w.info["mem"] = {"limit": 64.0, "used": 20.0, "anon": 12.0}
        # 1. 贴 4.0 GiB 线 4.0–4.3 GiB 多轮抖动：不触发退让
        for i, r in enumerate((4.0, 4.1, 4.3, 4.2, 4.49, 4.05)):
            self.w.other = {"vram": {}, "ram": r, "cpu": 0.5, "ka": {}}
            self.w.guest_scan(t + 10 * i)
            self.assertEqual((self.w.back, self.w.back_last, self.w.guest_block()), ({}, {}, None))
            self.assertEqual(self.w.ram_hot, 0)
        # 2. 单轮超 4.5 GiB 尖峰后回落滞回带：不触发退让
        self.w.other["ram"] = 4.6
        self.w.guest_scan(t + 100)
        self.assertEqual((self.w.back, self.w.ram_hot), ({}, 1))
        self.w.other["ram"] = 4.2
        self.w.guest_scan(t + 110)
        self.assertEqual((self.w.back, self.w.back_last, self.w.ram_hot), ({}, {}, 0))
        # 3. 持续真实超线（连续两轮 > 4.5 GiB）：第 2 轮触发退让
        self.w.other["ram"] = 4.8
        self.w.guest_scan(t + 120)
        self.assertEqual(self.w.back, {})
        self.w.guest_scan(t + 130)
        self.assertIn("ram", self.w.back)
        self.assertEqual(self.w.back_last["ram"], t + 130)
        self.assertIn("内存：对方用 4.8 GiB，预留 4", self.w.guest_block())
        # 4. 退让后降至滞回带（4.2 GiB，仍 > 4.0）：维持退让并刷新 back_last
        self.w.other["ram"] = 4.2
        self.w.guest_scan(t + 140)
        self.assertIn("ram", self.w.back)
        self.assertEqual(self.w.back_last["ram"], t + 140)
        # 5. 回落至 <= 4.0 GiB：清零计数、退出 back、进入 10 分钟冷却窗（t0 = t + 140）
        self.w.other["ram"] = 3.9
        self.w.guest_scan(t + 150)
        self.assertEqual((self.w.back, self.w.ram_hot), ({}, 0))
        self.assertEqual(self.w.back_last["ram"], t + 140)
        # 6. 冷却窗内反复贴线 4.0–4.3 GiB 抖动及单轮 4.6 尖峰：绝不重置 back_last["ram"]
        for dt, r in ((250, 4.1), (350, 4.3), (450, 4.6), (460, 4.2), (700, 4.25)):
            self.w.other["ram"] = r
            self.w.guest_scan(t + dt)
            self.assertEqual(self.w.back, {})
            self.assertEqual(self.w.back_last["ram"], t + 140)
        # 7. 距最后一次退让（t + 140）满 GUEST_QUIET_S（600s）：顺利恢复放行
        self.w.other["ram"] = 4.2
        self.w.guest_scan(t + 140 + self.m.GUEST_QUIET_S)
        self.assertEqual((self.w.back, self.w.back_last, self.w.guest_block()), ({}, {}, None))

    def test_guest_ram_tight_mem_bypasses_hysteresis(self):
        """容器整机收不回内存到 TIGHT_MEM（95%）硬底线：对方内存只要超过预留基线，首轮即刻触发退让与 guest_tight，不受滞回与两轮确认拖延（#263）。"""
        t = time.time()
        self.guest(dict(self.KEEP, ram=4.0))
        self.w.info["mem"] = {"limit": 64.0, "used": 62.0, "anon": 61.0}            # 95.3% >= TIGHT_MEM (0.95)
        # 对方未超预留基线（3.8 <= 4.0）：不误判为对方超预留
        self.w.other = {"vram": {}, "ram": 3.8, "cpu": 0.5, "ka": {}}
        self.w.guest_scan(t)
        self.w.guest_tight(t)
        self.assertEqual((self.w.back, self.w.tight), ({}, None))
        # 对方仅在滞回带内（4.2 > 4.0 且 <= 4.5）且为首轮：硬底线立即触发
        self.w.other["ram"] = 4.2
        self.w.guest_scan(t + 10)
        self.w.guest_tight(t + 10)
        self.assertIn("ram", self.w.back)
        self.assertIn("内存：对方用 4.2 GiB，预留 4", self.w.guest_block())
        self.assertIn("容器内存（不算页缓存）61 / 64 GiB", self.w.tight)

    def test_guest_cpu_hysteresis_and_headroom_protection(self):
        """#331：CPU 退让补齐滞回上限（guest_cpu_hi）+ 连续多轮防抖（GUEST_CPU_HOT）+ 整机余量保护：
        1) 对方未占 GPU 且整机 CPU 充裕、对方非重载时：即使轻度超出滞回上限，也不触发 over["cpu"] 整机退让，仅由 cpu_room() 扣减对方实际 CPU，GPU 任务照常放行；
        2) 对方单方 CPU 重载（>= 40% 配额）或对方已占 GPU 时：超滞回连续两轮触发整机退让；
        3) 整机 CPU 紧张（>= 80% 配额或限流）时：硬底线首轮即触发整机退让；
        4) write_status 输出 guest.back_kinds 结构化类别字段。"""
        t = time.time()
        gpus = self.cards(40000)
        self.guest(dict(self.KEEP, vram=2.0, ram=4.0, cpu=2.0))
        self.assertAlmostEqual(self.m.guest_cpu_hi(2.0), 2.5)
        self.assertAlmostEqual(self.m.guest_cpu_hi(4.0), 4.8)
        self.w.info["cpu_quota"] = 16.0
        self.w.info["mem"] = {"limit": 64.0, "used": 10.0, "anon": 6.0}

        # 1. 对方未占 GPU 且整机 CPU 充裕（16 核）：对方用 2.4 核（滞回带内）与 3.5 核（超滞回但 < 40% 重载且整机 < 80%），不触发整机退让
        for i, c in enumerate((2.1, 2.4, 3.5, 3.5, 3.5)):
            self.w.other = {"vram": {}, "ram": 2.0, "cpu": c, "ka": {}, "gid": {}, "ka_cpu": 0.0}
            self.w.cpu_n = 2
            self.w.guest_scan(t + 10 * i)
            self.assertEqual((self.w.back, self.w.back_last, self.w.guest_block()), ({}, {}, None))
        # cpu_room 照常扣减对方实测 3.5 核，GPU 任务可正常通过 place 放行
        self.assertAlmostEqual(self.w.cpu_room(), 16.0 - 3.5)
        r = self.req(key="slot:1", project="a1", name="g1", ngpu=1, vram=8.0, est_min=10)
        cards, why, _ = self.m.place(self.w.as_job(r), self.w.snapshot({}, gpus), t + 50)
        self.assertEqual([c["uuid"] for c in cards], ["GPU-a"])
        self.assertIsNone(why)

        # 2. 对方 CPU 重载（7.0 / 16 = 43.75% >= 40%）：连续两轮超滞回触发整机退让
        self.w.other["cpu"] = 7.0
        self.w.guest_scan(t + 60)
        self.assertEqual((self.w.back, self.w.cpu_hot), ({}, 1))
        self.w.guest_scan(t + 70)
        self.assertIn("cpu", self.w.back)
        self.assertIn("CPU：对方用 7.0 核，预留 2", self.w.guest_block())
        # write_status 写入结构化 back_kinds
        self.w.write_status([], [], {}, self.m.POLICY, {}, t + 70)
        st = json.loads(Path(self.w.p.status).read_text())
        self.assertEqual(st["guest"]["back_kinds"], ["cpu"])
        # 回落至 <= 2.0 核：清零并进入冷却，满 GUEST_QUIET_S 后恢复
        self.w.other["cpu"] = 1.5
        self.w.guest_scan(t + 80)
        self.assertEqual((self.w.back, self.w.cpu_hot), ({}, 0))
        self.w.guest_scan(t + 70 + self.m.GUEST_QUIET_S)
        self.assertEqual((self.w.back, self.w.back_last, self.w.guest_block()), ({}, {}, None))

        # 3. 整机 CPU 紧张（cpu_used = 13.5 / 16 = 84.4% >= 80%）：对方仅 2.2 核（超基线 2.0 但在滞回带内），首轮硬底线即触发
        self.w.info["cpu_used"] = 13.5
        self.w.other = {"vram": {}, "ram": 2.0, "cpu": 2.2, "ka": {}, "gid": {}, "ka_cpu": 0.0}
        self.w.guest_scan(t + 1000)
        self.assertIn("cpu", self.w.back)
        self.assertIn("CPU：对方用 2.2 核，预留 2", self.w.guest_block())
        # 清理状态
        self.w.info["cpu_used"] = 2.0
        self.w.other["cpu"] = 1.0
        self.w.guest_scan(t + 1010)
        self.w.guest_scan(t + 1000 + self.m.GUEST_QUIET_S)
        self.assertIsNone(self.w.guest_block())

        # 4. 对方占 GPU（1.0 GiB < 预留 2.0 GiB，不触发卡显存超线）且 CPU 贴线 2.3 核不触发，超滞回 2.8 核连续两轮触发
        self.w.other = {"vram": {"GPU-a": 1024.0}, "ram": 2.0, "cpu": 2.3, "ka": {}, "gid": {"GPU-a": {9001}}, "ka_cpu": 0.0}
        self.w.guest_scan(t + 2000)
        self.w.guest_scan(t + 2010)
        self.assertEqual((self.w.back, self.w.cpu_hot), ({}, 0))
        self.w.other["cpu"] = 2.8
        self.w.guest_scan(t + 2020)
        self.assertEqual((self.w.back, self.w.cpu_hot), ({}, 1))
        self.w.guest_scan(t + 2030)
        self.assertIn("cpu", self.w.back)
        self.assertIn("CPU：对方用 2.8 核，预留 2", self.w.guest_block())

    def test_cpu_room_ext_keepalive(self):
        """ka.sh 停不了的保活占的核（other.ka_cpu，#37）另从 cpu_room 扣：不和预留取 max（混在对方用量里时会被预留吃掉），
        不看 labmon 之外连着几轮（cpu_n）；借来时对方空着（不预先留）也扣。"""
        self.w.info = {"cpu_quota": 17.0}
        self.guest(dict(self.KEEP, ram=5.3, cpu=1.1))
        self.w.other = {"vram": {}, "ram": 4.2, "cpu": 0.3, "ka": {}, "ka_cpu": 1.7}
        self.w.cpu_n = 0
        self.assertAlmostEqual(self.w.cpu_room(), 17 - 1.1 - 1.7)
        self.w.cpu_n = 2
        self.assertAlmostEqual(self.w.cpu_room(), 17 - 1.1 - 1.7)                 # 对方 0.3 在预留以内：取预留
        self.guest(dict(self.KEEP, cpu=1.1, hold=False))
        self.assertAlmostEqual(self.w.cpu_room(), 17 - 0.3 - 1.7)

    def test_keepalive_cores_tree_sum(self):
        """保活进程树的核数按整棵树的累计求和求差（同 measure，cpu_since）：DataLoader 子进程被主进程回收时，一生的 CPU 并进主进程的 cutime，
        逐个 PID 求差会把它整份算成这一段的、盖掉对方真超出（审查阻塞 1 现象 B）。"""
        tck = os.sysconf("SC_CLK_TCK")
        t = time.time()
        self.w.ka_cores({300: {"ticks": 50 * tck}, 301: {"ticks": 100 * tck}}, [300, 301], t)
        # 这 10 秒：主进程用了 5 秒，301 退出被回收（100 秒并进主进程），新开的 302 用了 1 秒
        self.assertAlmostEqual(self.w.ka_cores({300: {"ticks": 155 * tck}, 302: {"ticks": 1 * tck}}, [300, 302], t + 10), 0.6)

    def test_keepalive_first_seen_no_two_round_block(self):
        """保活有一轮没认出来（刚拉起还没建 CUDA 上下文、nvidia-smi 超时）：那一轮它的核数算到对方头上；下一轮认出来时整棵树启动以来的 CPU
        一起扣掉（多扣、偏宽），不会连着两轮判超出、整台挡 10 分钟（审查阻塞 1 现象 A）。"""
        tck = os.sysconf("SC_CLK_TCK")
        t = time.time()
        self.guest(dict(self.KEEP, cpu=1.1))
        for i, (extra, procs) in enumerate([(0.1, {}), (1.3, {}), (1.8, {300: {"ticks": 30 * tck}, 301: {"ticks": 4 * tck}, 302: {"ticks": 4 * tck}})]):
            ka = self.w.ka_cores(procs, list(procs), t + 10 * i)
            self.w.other = {"vram": {}, "ram": 1.0, "cpu": max(0.0, extra - ka), "ka": {}}   # 同 sample：labmon 之外的减去保活进程树
            self.w.guest_scan(t + 10 * i)
        self.assertEqual((self.w.back, self.w.guest_block()), ({}, None))

    def test_guest_tight(self):
        # 对方超出预留且那张卡只剩不到 1 GiB、或容器内存（不算页缓存）到 95%：记“快撞上限”，只记一次事件
        self.cards(500, 20000)
        self.guest()
        self.w.back = {"GPU-a": "卡 0：对方用 30.0 GiB 显存，预留 8"}
        self.w.guest_tight(time.time())
        self.assertEqual(self.w.tight, "卡 0：对方用 30.0 GiB 显存，预留 8，这张卡只剩 500 MB")
        self.w.guest_tight(time.time())
        self.assertEqual(len(self.events("guest")), 1)
        self.w.back = {"ram": "内存：对方用 20.0 GiB，预留 16"}
        self.w.info["mem"] = {"limit": 100.0, "used": 90.0, "anon": 96.0}
        self.w.guest_tight(time.time())
        self.assertEqual(self.w.tight, "内存：对方用 20.0 GiB，预留 16，容器内存（不算页缓存）96 / 100 GiB")
        self.w.info["mem"]["anon"] = 50.0
        self.w.guest_tight(time.time())
        self.assertIsNone(self.w.tight)
        self.w.back = {"GPU-b": "卡 1：…"}                                                   # 超出的那张卡还有 20 GiB：不算
        self.w.guest_tight(time.time())
        self.assertIsNone(self.w.tight)

    def test_squeezed_by(self):
        # 运行期间 oom_kill 涨了且任务被 SIGKILL（137，或 bash 一起被杀没留退出码）：被挤掉；退出码 1 的不算，再看日志末尾是不是 CUDA OOM 且对方在同卡
        root = self.d / "p"
        q = {"key": "k", "root": str(root), "jobs": "q.txt", "state": str(root / "st"), "logs": str(root / "logs"), "project": "a1"}
        os.makedirs(q["logs"])
        j = lambda **kw: dict({"key": "k", "name": "x1", "kind": "queue", "pid": 5, "gpus": ["GPU-a"], "t0": time.time(), "q": q, "project": "a1",
                               "use": {}, "oom0": 3, "fc0": None}, **kw)
        sq = lambda x, rc: self.w.squeezed_by(x, self.m.oom_of(x, rc))                    # noqa: E731 — finish 里同样先 oom_of 再 squeezed_by
        self.oom(5)
        self.assertIsNone(sq(j(), "137"))                                 # 不是借来的
        self.guest()
        self.assertIsNone(sq(j(kind="slot"), "137"))                      # 单元由申请方自己处理
        self.assertEqual(sq(j(), "137"), "容器内存撞上限，被内核杀掉")
        self.assertEqual(sq(j(), None), "容器内存撞上限，被内核杀掉")
        self.assertEqual(self.w.oom_ours, 2)
        self.assertIsNone(sq(j(), "1"))
        (root / "logs" / "x1.log").write_text("step 3\ntorch.cuda.OutOfMemoryError: CUDA out of memory. Tried to allocate 2 GiB\n")
        self.assertIsNone(sq(j(), "1"))                                   # 对方没在这张卡上用过：是任务自己要的太多
        self.assertEqual(sq(j(owner_gpu=True), "1"), "对方在同一张卡上，显存不够（CUDA out of memory）")
        self.oom(3)                                                                         # 计数没涨：退出码 137 也不算被挤
        self.assertIsNone(sq(j(), "137"))

    def test_finish_marks_oom(self):
        # #62：失败的清单任务是 OOM 的，用量行记 oom（日志末尾 CUDA OOM 为 vram；容器 oom_kill 涨了且退出码 137 或没留为 ram），失败事件句尾说同类下次抬高；
        # 借来的主机上被对方挤掉的（重排的与挤满次数后记失败的）不记；停下的不认
        root = self.d / "p"
        q = {"key": "k", "root": str(root), "jobs": "q.txt", "state": str(root / "st"), "logs": str(root / "logs"), "project": "a1"}
        os.makedirs(q["state"])
        os.makedirs(q["logs"])
        lg = root / "logs" / "x1.log"

        def finish(rc, log="step 3\n", **kw):
            lg.write_text(log)
            Path(q["state"], "x1.rc").write_text(rc)
            self.w.running["k"] = dict({"key": "k", "name": "x1", "kind": "queue", "pid": 5, "gpus": ["GPU-a"], "t0": time.time(), "q": q, "project": "a1",
                                        "use": {}, "oom0": 3, "fc0": None, "est": {"vram": 7.0, "ram": 1.0}}, **kw)
            self.w.finish("k")
            return json.loads(Path(self.w.p.usage).read_text().splitlines()[-1])
        cuda = "step 3\ntorch.OutOfMemoryError: CUDA out of memory. Tried to allocate 2 GiB\n"
        self.oom(3)
        self.assertIsNone(finish("1")["oom"])                                              # 别的失败
        self.assertEqual(finish("1", cuda)["oom"], "vram")
        self.assertIn("失败 x1（退出码 1，见 logs/x1.log；CUDA 显存不够（OOM），同类下次估计抬高）", self.events("failed")[-1]["msg"])
        self.assertIn("CUDA 显存不够（OOM），同类下次估计抬高", (root / "st" / "queue.log").read_text())
        self.assertIsNone(finish("1", cuda, stopping=True)["oom"])                          # 暂停停下的：不认
        self.assertIsNone(finish("0", cuda)["oom"])
        self.oom(5)
        self.assertEqual(finish("137")["oom"], "ram")
        self.assertIn("容器内存撞上限被杀（OOM），同类下次估计抬高", self.events("failed")[-1]["msg"])
        self.assertIsNone(finish("1")["oom"])                                              # 计数涨了但不是被杀的
        self.guest()
        row = finish("137")                                                                 # 借来的主机：被对方挤掉，重排、不记
        self.assertEqual((row["oom"], row["requeued"]), (None, True))
        self.assertEqual(finish("1", cuda)["oom"], "vram")                                  # 对方没在这张卡上：是自己要的太多
        self.assertEqual(finish("1", cuda, owner_gpu=True)["oom"], None)                   # 第 2 次被挤掉
        row = finish("137")                                                                 # 挤满 SQUEEZE_MAX 次后记失败：照样不记
        self.assertEqual((row["oom"], row["requeued"]), (None, False))
        self.assertIn("不再重排", self.events("failed")[-1]["msg"])

    def test_oom_check(self):
        # oom_kill 比上一轮涨的比我们被杀的多：内核杀了 labmon 之外的进程（借来的主机上多半是对方），记时刻 hit 与事件；不是借来的不记
        t = time.time()
        self.w.info = {"mem": {"oom_kill": 3.0}}
        self.w.oom_check(t)                                                                 # 第一轮只记基数
        self.assertEqual((self.w.oom_n, self.w.hit), (3.0, None))
        self.w.info["mem"]["oom_kill"], self.w.oom_ours = 5.0, 1
        self.w.oom_check(t)
        self.assertIsNone(self.w.hit)                                                       # 不是借来的
        self.guest()
        self.w.info["mem"]["oom_kill"], self.w.oom_ours = 8.0, 1
        self.w.oom_check(t + 1)
        self.assertEqual((self.w.hit, self.w.oom_ours), (round(t + 1), 0))
        self.assertIn("杀了 labmon 之外的进程 2 次", self.events("owner_oom")[-1]["msg"])
        self.w.info["mem"]["oom_kill"], self.w.oom_ours = 9.0, 1                           # 只杀了我们的：不算
        self.w.oom_check(t + 2)
        self.assertEqual((self.w.hit, len(self.events("owner_oom"))), (round(t + 1), 1))


class VoidTest(UnitBase):
    """外来进程与作废：独占任务会被谁打扰（intruders），运行中连着两轮被打扰就作废（void_check → void_job），停下重排的记录（note_stop）。"""

    def gp(self, owner, uuid, hpid=7, job=None):
        return {"hpid": hpid, "pid": None, "mb": 100.0, "uuid": uuid, "comm": "python" if owner == "other" else None, "owner": owner,
                "ka": False, "job": job["name"] if job else None, "_j": job}

    def test_intruders(self):
        me = {"name": "e", "gpus": ["A"], "ngpu": 1, "use": {}}
        o = {"name": "o", "gpus": ["A"], "ngpu": 1, "use": {}}
        jobs = [me, o, {"name": "p", "gpus": ["B"], "ngpu": 1, "use": {}}, {"name": "hold_x", "gpus": ["A"], "ngpu": 1, "use": {}},
                {"name": "sup", "gpus": [], "ngpu": 0, "use": {"cores": 0.05}}]           # 占位任务与不占 CPU 的监督进程不算打扰
        gp = [self.gp("other", "A"), self.gp("keepalive", "B", 8), self.gp("job", "A", 9, o)]
        I = self.m.intruders
        self.assertEqual(I("gpu", ["A"], jobs, gp, None, me), (["o"], ["PID 7（python）"]))
        self.assertEqual(I("gpu", ["B"], jobs, gp, None, me), (["GPU 保活", "p"], []))
        self.assertEqual(I("gpu", ["A"], jobs, gp, None), (["e", "o"], ["PID 7（python）"]))   # 放行前（me 为空）：卡上所有任务都算
        self.assertEqual(I("host", (), jobs, gp, 2.5, me), (["GPU 保活", "o", "p"], ["PID 7（python）", "labmon 之外的进程占 2.5 核"]))
        self.assertEqual(I("host", (), jobs, gp, 0.5, me)[1], ["PID 7（python）"])           # 不到 VOID_CPU 核不算
        self.assertEqual(I("gpu", ["C"], jobs, gp, None, me), ([], []))

    def test_void_check_and_note_stop(self):
        # 独占卡的 e 同卡连着两轮有 labmon 之外的进程：第二轮作废（直接 SIGTERM、记 voided 与事件），之后不再重复；一轮的尖峰不算
        stops = []
        self.w.send_stop = lambda j, mode: stops.append((j["name"], mode))
        e = {"key": "e", "kind": "queue", "name": "e", "project": "p", "excl": "gpu", "gpus": ["A"], "pid": 1, "use": {}, "ngpu": 1}
        n = {"key": "n", "kind": "queue", "name": "n", "project": "p", "excl": None, "gpus": ["B"], "pid": 2, "use": {}, "ngpu": 1}
        self.w.running = {"e": e, "n": n}
        jobs, near = [e, n], {id(e): {"A"}, id(n): {"B"}}
        hit = [self.gp("other", "A")]
        self.w.void_check(jobs, near, hit, None)
        self.assertEqual((e["void_n"], stops, self.w.voided), (1, [], []))
        self.w.void_check(jobs, near, [], None)                                            # 这一轮没了：重新数
        self.assertEqual(e["void_n"], 0)
        self.w.void_check(jobs, near, hit, None)
        self.w.void_check(jobs, near, hit, None)
        self.assertEqual((e["stopping"], e["void"], stops), (True, "独占卡期间有 PID 7（python）", [("e", "term")]))
        self.assertEqual([(v["name"], v["how"], v["why"]) for v in self.w.voided], [("e", "void", "独占卡期间有 PID 7（python）")])
        self.assertEqual(self.events("void")[0]["name"], "e")
        self.w.void_check(jobs, near, hit, None)                                           # 已在停：不再作废第二次
        self.assertEqual(len(stops), 1)
        self.assertNotIn("void_n", n)                                                       # 不独占的不看
        # 整机独占：labmon 之外的进程占 VOID_CPU 核以上也算打扰
        h = {"key": "h", "kind": "slot", "name": "h", "project": "p", "excl": "host", "gpus": [], "pid": 3, "use": {}, "ngpu": 0}
        self.w.running = {"h": h}
        for _ in range(2):
            self.w.void_check([h], {id(h): set()}, [], 1.5)
        self.assertEqual((h["void"], stops[-1]), ("独占整机期间有 labmon 之外的进程占 1.5 核", ("h", "term")))
        self.assertIn("单元已停下", self.events("void")[-1]["msg"])
        # note_stop：留 VOID_KEEP_S，过期的清掉；被挤掉的 how 为 squeeze
        self.w.voided[0]["t"] = time.time() - self.m.VOID_KEEP_S - 1
        self.w.note_stop(n, "容器内存撞上限", "squeeze")
        self.assertEqual([(v["name"], v["how"]) for v in self.w.voided], [("h", "void"), ("n", "squeeze")])


class BorrowEvacTest(unittest.TestCase):
    """#333：借用机持续 guest_block / GPU back 纳入推演、热重启恢复 back_since、受阻关键上游豁免 waiters 拦截。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.h = Hosts(self.d / "hosts")
        self.m = self.h.m

    def tearDown(self):
        self.h.close()
        self.tmp.cleanup()

    def _borrow_worker(self, host, ngpus=1, rows=None):
        qs = self.h.queues({"pa": rows or ["u1|true   # gpus=1 est_min=30", "u2|true   # gpus=1 est_min=30"]})
        os.makedirs(qs[0]["state"], exist_ok=True)
        w = self.h.worker(host)
        w.info = {
            "gpus": [{"i": i, "uuid": "G%d" % i, "total": 24576, "free": 24576, "util": 0} for i in range(ngpus)],
            "mem": {"total": 128.0, "limit": 128.0, "anon": 4.0, "avail": 120.0},
            "cpu_quota": 16.0, "cpu_quota_src": "cgroup",
        }
        w.ovr = [{"kind": "guest", "target": "", "keep": {"vram": 2.0, "ram": 4.0, "cpu": 2.0, "hold": True}}]
        w.queue_durs(qs)
        w.list_state(qs)
        return w, qs

    def test_sustained_guest_block_marks_plan_stuck_and_persists_back_since(self):
        w, qs = self._borrow_worker("b1", ngpus=1)
        t0 = self.h.now()
        # 模拟对方内存超出滞回上限持续两轮触发 guest_block
        w.other["ram"] = 10.0
        w.guest_scan(t0)
        w.guest_scan(t0 + 10)
        self.assertIn("ram", w.back)
        self.assertEqual(w.back_since.get("ram"), t0 + 10)

        _, reqs = w.requests(qs, False)
        for r in reqs:
            w.prep(r, t0 + 10, {"tags": {}})
        # 未满 GUEST_STUCK_S（短抖动）：不标为持续受阻，推演照常排
        self.assertEqual(w.guest_stuck(t0 + 100)[0], None)
        w.forecast(qs, reqs, {"tags": {}}, t0 + 100, self.m.POLICY)
        lanes = w.plan["lanes"]
        self.assertTrue(lanes and not lanes[0].get("stuck"))
        self.assertEqual([j["name"] for j in lanes[0]["jobs"]], ["u1", "u2"])

        # 推进到满 GUEST_STUCK_S：整机持续受阻，推演车道标 stuck，且不再排未开跑行
        t_stuck = self.h.advance(10 + self.m.GUEST_STUCK_S + 1)
        w.guest_scan(t_stuck)
        gw, gg, gs = w.guest_stuck(t_stuck)
        self.assertIsNotNone(gw)
        self.assertEqual(gg, set())
        self.assertEqual(gs, t0 + 10)
        w.forecast(qs, reqs, {"tags": {}}, t_stuck, self.m.POLICY)
        lanes2 = w.plan["lanes"]
        self.assertEqual(len(lanes2), 1)
        self.assertTrue(lanes2[0]["stuck"])
        self.assertEqual(lanes2[0]["jobs"], [])

        # 写状态后重启新 worker（fresh）：load_prev 恢复 back_since，不重置持续计时
        w.write_status(qs, [dict(r, why=r.get("why") or "") for r in reqs], {"tags": {}}, self.m.POLICY, {}, t_stuck)
        st = json.loads(Path(w.p.status).read_text())
        self.assertTrue(st["guest"]["stuck"])
        self.assertEqual(st["guest"]["back_since"]["ram"], round(t0 + 10))
        self.h.advance(5)
        w2 = self.h.worker("b1")
        self.assertEqual(w2.back_since.get("ram"), float(round(t0 + 10)))

    def test_sustained_gpu_back_partial_vs_all_cards(self):
        w, qs = self._borrow_worker("b2", ngpus=2)
        t0 = self.h.now()
        # 2 卡借用机仅卡 0 持续被对方占满 GUEST_STUCK_S：卡 1 仍可正常推演
        w.other["vram"] = {"G0": 8192.0}
        w.guest_scan(t0)
        t_stuck = t0 + self.m.GUEST_STUCK_S + 5
        w.guest_scan(t_stuck)
        gw, gg, _ = w.guest_stuck(t_stuck)
        self.assertIsNone(gw)
        self.assertEqual(gg, {"G0"})
        _, reqs = w.requests(qs, False)
        for r in reqs:
            w.prep(r, t_stuck, {"tags": {}})
        w.forecast(qs, reqs, {"tags": {}}, t_stuck, self.m.POLICY)
        self.assertFalse(w.plan["lanes"][0].get("stuck"))
        self.assertTrue(all(j["gpus"] == [1] for j in w.plan["lanes"][0]["jobs"]))

        # 两张卡全部持续被占满 GUEST_STUCK_S：推演排不上，标 stuck
        w.other["vram"] = {"G0": 8192.0, "G1": 8192.0}
        w.guest_scan(t_stuck)
        t_all = t_stuck + self.m.GUEST_STUCK_S + 5
        w.guest_scan(t_all)
        w.forecast(qs, reqs, {"tags": {}}, t_all, self.m.POLICY)
        self.assertTrue(w.plan["lanes"][0].get("stuck"))
        self.assertEqual(w.plan["lanes"][0]["jobs"], [])

    def test_trapped_upstream_bypasses_waiters_and_stuck_target_refuses(self):
        # 借用机 b1 上有 u0（先跑 60m）和队尾关键上游 u1；自用机 h_down 上有 s1、s2 通过 after=u1 等着它；空闲机 h_free 算 offers
        w_src, qs_src = self._borrow_worker("b1", ngpus=1, rows=["u0|true   # gpus=1 est_min=60", "u1|true   # gpus=1 est_min=30"])
        t0 = self.h.now()
        # 1) 源车道正常（ok）时：h_free 因 h_down 上有 waiters 拦截 u1，不挪
        _, reqs0 = w_src.requests(qs_src, False)
        for r in reqs0:
            w_src.prep(r, t0, {"tags": {}})
        w_src.forecast(qs_src, reqs0, {"tags": {}}, t0, self.m.POLICY)
        w_src.write_status(qs_src, [dict(r, why=r.get("why") or "") for r in reqs0], {"tags": {}}, self.m.POLICY, {}, t0)
        # h_down 上跑的是下游项目 pb，通过 after=pa/u1 等待 b1 上的 u1（这样 h_free 对 pa 只需看 b1）
        self.h.status("h_down", todo=[{
            "project": "pb", "root": "/proj_down", "queue": "jobs/down.txt",
            "jobs": ["s1", "s2"], "deps": {"s1": [["pa", "u1"]], "s2": [["pa", "u1"]]},
        }], plan={"lanes": []})
        w_free = self.h.worker("h_free")
        w_free.info = {
            "gpus": [{"i": 0, "uuid": "GF0", "total": 24576, "free": 24576, "util": 0}],
            "mem": {"total": 128.0, "limit": 128.0, "anon": 4.0, "avail": 120.0},
            "cpu_quota": 16.0, "cpu_quota_src": "cgroup",
        }
        w_free.peers(t0)
        w_free.dep_state([], t0)
        w_free.forecast([], [], {"tags": {}}, t0, self.m.POLICY)
        off_ok = next(o for o in w_free.offer if o["project"] == "pa")
        self.assertEqual(off_ok["jobs"], [])
        self.assertIn("after=", off_ok["why"])

        # 2) 借用机 b1 持续 guest_block 受阻（trapped）：h_free 豁免 waiters 拦截，挑出 u1 并带上 blocks/blocks_n
        w_src.other["ram"] = 10.0
        w_src.guest_scan(t0)
        w_src.guest_scan(t0 + 10)
        t_stuck = self.h.advance(10 + self.m.GUEST_STUCK_S + 5)
        w_src.guest_scan(t_stuck)
        _, reqs_src = w_src.requests(qs_src, False)
        for r in reqs_src:
            w_src.prep(r, t_stuck, {"tags": {}})
        w_src.forecast(qs_src, reqs_src, {"tags": {}}, t_stuck, self.m.POLICY)
        w_src.write_status(qs_src, [dict(r, why=r.get("why") or "") for r in reqs_src], {"tags": {}}, self.m.POLICY, {}, t_stuck)
        self.h.status("h_down", todo=[{
            "project": "pb", "root": "/proj_down", "queue": "jobs/down.txt",
            "jobs": ["s1", "s2"], "deps": {"s1": [["pa", "u1"]], "s2": [["pa", "u1"]]},
        }], plan={"lanes": []})
        w_free.peer_t = 0
        w_free.peers(t_stuck)
        w_free.dep_state([], t_stuck)
        w_free.plan_key = None
        w_free.forecast([], [], {"tags": {}}, t_stuck, self.m.POLICY)
        off_trapped = next(o for o in w_free.offer if o["project"] == "pa")
        self.assertIn("u1", [j["name"] for j in off_trapped["jobs"]])
        u1_job = next(j for j in off_trapped["jobs"] if j["name"] == "u1")
        self.assertEqual(u1_job["blocks_n"], 2)
        self.assertEqual(u1_job["blocks"], ["pb/s1", "pb/s2"])

        # 3) 目标机自身处于整机持续 guest_block 时拒绝接单
        w_free.ovr = [{"kind": "guest", "target": "", "keep": {"vram": 2.0, "ram": 4.0, "cpu": 2.0, "hold": True}}]
        w_free.other["ram"] = 10.0
        w_free.guest_scan(t_stuck)
        w_free.guest_scan(t_stuck + 10)
        t_free_stuck = self.h.advance(10 + self.m.GUEST_STUCK_S + 5)
        w_free.guest_scan(t_free_stuck)
        w_src.write_status(qs_src, [dict(r, why=r.get("why") or "") for r in reqs_src], {"tags": {}}, self.m.POLICY, {}, t_free_stuck)
        w_free.peer_t = 0
        w_free.peers(t_free_stuck)
        w_free.plan_key = None
        w_free.forecast([], [], {"tags": {}}, t_free_stuck, self.m.POLICY)
        off_refuse = next(o for o in w_free.offer if o["project"] == "pa")
        self.assertEqual(off_refuse["jobs"], [])
        self.assertIn("借来的主机", off_refuse["why"])


class WatchdogTest(unittest.TestCase):
    """保活看门狗：用假 /proc 认谁会把保活又拉起来；暂停、恢复用真的 sleep 进程试。"""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.d = Path(self.td.name).resolve()
        self.p = self.d / "proc"
        self.p.mkdir()
        self.m = load_worker(worker_env(self.d, LABMON_PROC=str(self.p)))
        self.kids = []

    def tearDown(self):
        for k in self.kids:
            k.send_signal(18)                     # SIGCONT：暂停着的也能收尸
            k.kill()
            k.wait()
        self.td.cleanup()

    def proc(self, pid, args, sid=None, ppid=1, comm=None, script=None, cwd=None, env=None, start=1000):
        """一个假进程；script 给了就在 cwd（缺省 d/w<pid>）下写 args[1] 这个脚本。"""
        d = self.p / str(pid)
        d.mkdir()
        comm = comm or os.path.basename(args[0])
        f = ["S", str(ppid), str(sid or pid), str(sid or pid)] + ["0"] * 15 + [str(start)]
        (d / "stat").write_text(f"{pid} ({comm}) " + " ".join(f) + " 0 0\n")
        (d / "cmdline").write_bytes(b"\0".join(a.encode() for a in args) + b"\0")
        cwd = Path(cwd) if cwd else self.d / f"w{pid}"
        cwd.mkdir(exist_ok=True)
        os.symlink(cwd, d / "cwd")
        if script is not None:
            (cwd / args[1]).write_text(script)
        if env:
            (d / "environ").write_bytes(b"\0".join(f"{k}={v}".encode() for k, v in env.items()))

    def live(self):
        k = subprocess.Popen(["sleep", "30"])
        self.kids.append(k)
        return k.pid

    def stopped(self, pid):
        return subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip().startswith("T")

    def test_watchdogs_sure_and_maybe(self):
        P = "/root/project-demo/evals/train_keep_alive.py"
        self.proc(1, ["/bin/sh", "-c", "/etc/init.d/ssh restart && sleep infinity"])   # 平台容器的 1 号进程
        self.proc(300, ["python3.8", P])                                       # ka.sh 拉起的保活：setsid，脱离后父进程是 1 号（1 号不算看门狗）
        self.proc(400, ["bash", "keepalive_final_check.sh"],                   # demo_eval 那样的：循环里调恢复保活的脚本
                  script="while true; do\n  grep -q 'RUN DONE' q.log && bash keepalive_guard.sh true && exit 0\n  sleep 60\ndone\n")
        self.proc(500, ["bash", "-c", "cd /root/y && python train_keep_alive.py"])   # 前台起保活、等着它的 shell
        self.proc(501, ["python", "/root/y/train_keep_alive.py"], ppid=500, sid=500)
        self.proc(600, ["bash", "loop.sh"], script="while :; do bash restore.sh; sleep 30; done\n")   # 循环调另一个脚本，那个脚本调 ka.sh
        (self.d / "w600" / "restore.sh").write_text("/root/data1/alice/keepalive-demo/bin/ka.sh start\n")
        self.proc(700, ["python3", "check.py"], script="import subprocess\nsubprocess.run(['bash', 'ka.sh', 'start'])\n")
        self.proc(800, ["bash", "gpuwatch.sh"], script="while true; do nvidia-smi >> g.log; sleep 5; done\n")
        self.proc(900, ["python", "train.py"], script="ch = grpc.insecure_channel(a, options=[('grpc.keepalive_time_ms', 1)])\n"
                                                      "while True:\n    time.sleep(1)\n")          # 提到 keepalive 但不是保活程序
        self.proc(1000, ["bash", "-c", "while :; do sleep 20; done; bash ka.sh stop"], env={"ST": "/tmp/labmon-guard.state"})   # 保活守护
        self.proc(1100, ["bash", "/root/data1/alice/keepalive-demo/bin/ka.sh", "start"])
        self.proc(1200, ["bash", "job.sh"], script="while :; do bash ka.sh start; sleep 1; done\n")   # labmon 的任务（skip）
        self.proc(1300, ["-bash"])
        self.proc(1310, ["bash", "/root/demo_eval/exp/keepalive_final_check.sh"])  # 脚本文件已删，bash 还开着它（fd 255）
        (self.p / "1310" / "fd").mkdir()
        (self.p / "1310" / "fd" / "255").write_text("until grep -q 'RUN DONE' q.log; do sleep 60; done\nbash keepalive_guard.sh true\n")
        self.proc(1400, ["cron"])
        self.proc(1500, ["bash", "queue.sh"],                                  # 对方的实验队列：跑完一批拉起保活，此刻在跑实验
                  script="while read c; do python train.py $c; done < cfgs.txt\nbash /root/data1/alice/keepalive-demo/bin/ka.sh start\n")
        self.proc(1501, ["python", "train.py", "a"], ppid=1500, sid=1500)
        cron = self.d / "cron"
        (cron / "crontabs").mkdir(parents=True)
        (cron / "crontabs" / "root").write_text("# */5 * * * * bash /root/keepalive_guard.sh\n*/5 * * * * bash /root/demo_eval/keepalive_guard.sh true\n")
        self.m.CRON = (str(cron),)
        sure, maybe = self.m.watchdogs(self.m.scan_procs(), {1200})
        why = {w["pid"]: w["why"] for w in sure}
        self.assertEqual(why, {400: "提到保活程序，在循环里", 500: "拉起了保活（PID 501 的父进程）", 600: "提到保活程序，在循环里",
                               1310: "提到保活程序，在循环里"})
        self.assertEqual([(w["pid"], w["why"]) for w in maybe],
                         [(700, "提到保活程序，没见循环"), (800, "在循环里盯着 GPU"),
                          (1500, "提到保活程序，在循环里，但下面在跑 PID 1501（python train.py a），暂停会耽误对方，没动"),
                          (1400, "cron 定时任务（%s）提到保活程序（暂停不了）" % (cron / "crontabs" / "root"))])
        self.assertEqual(maybe[3]["cmd"], "*/5 * * * * bash /root/demo_eval/keepalive_guard.sh true")
        self.assertEqual(sure[0]["start"], 1000)

    def test_freeze_then_thaw(self):
        """暂停记进 frozen.json，重复暂停（被恢复后又拉起了保活）再停一次、不重复记；thaw 核对启动时刻后恢复，PID 被复用的不碰。"""
        a, b = self.live(), self.live()
        self.proc(a, ["bash", "wd.sh"], start=111)
        self.proc(b, ["bash", "wd2.sh"], start=222)
        pp = self.m.Paths("t")
        os.makedirs(pp.dir)
        w = [{"pid": a, "start": 111, "cmd": "bash wd.sh", "cwd": "/", "why": "提到保活程序，在循环里"},
             {"pid": b, "start": 222, "cmd": "bash wd2.sh", "cwd": "/", "why": "提到保活程序，在循环里"}]
        self.assertEqual([x["pid"] for x in self.m.freeze(pp, w, [])], [a, b])
        self.assertEqual([x["pid"] for x in self.m.freeze(pp, w[:1])], [a])
        self.assertTrue(self.stopped(a) and self.stopped(b))
        self.assertEqual(len(self.m.load_frozen(pp)["frozen"]), 2)
        (self.p / str(b) / "stat").write_text((self.p / str(b) / "stat").read_text().replace(" 222 ", " 333 "))   # b 的 PID 换了人
        msg = self.m.thaw(pp)
        self.assertEqual(msg, "看门狗：恢复了 PID %d（bash wd.sh：提到保活程序，在循环里）；已不在 PID %d" % (a, b))
        self.assertFalse(self.stopped(a))
        self.assertTrue(self.stopped(b))
        self.assertEqual((self.m.thaw(pp), self.m.load_frozen(pp)), ("", {"frozen": [], "seen": []}))

    def test_restart_while_running_is_fight(self):
        """要卡时保活停过又被拉起：记事件与状态；借来的主机上暂停确定的看门狗，独占任务的队列日志记一笔；空闲下来再要卡不算。"""
        wd = self.live()
        self.proc(wd, ["bash", "keepalive_final_check.sh"], script="while true; do bash keepalive_guard.sh true; sleep 60; done\n")
        self.proc(300, ["python3.8", "/root/x/train_keep_alive.py"])
        w = self.m.Worker("t")
        os.makedirs(w.p.dir)
        w.procs = self.m.scan_procs()
        w.ovr = [{"kind": "guest", "target": None}]
        qs = self.d / "qs"
        qs.mkdir()
        w.running["k"] = {"name": "x1", "excl": "gpu", "q": {"state": str(qs)}, "pid": 0, "gpus": []}
        ka_on = self.d / "keepalive_demo" / "ka_on"
        w.keepalive(True)                                                      # 一开始在跑的保活：照常停，不算
        self.assertFalse(ka_on.exists())
        self.assertIsNone(w.fight)
        w.keepalive(True)
        ka_on.write_text("300\n")                                             # 看门狗经 ka.sh 拉起（没写调用者），保活的进程组 300
        (self.d / "keepalive_demo" / "keepalive").mkdir()
        (self.d / "keepalive_demo" / "keepalive" / "events.log").write_text(self.restored(time.time() + 1, 300, "?"))
        w.keepalive(True)
        self.assertFalse(ka_on.exists())
        self.assertTrue(self.stopped(wd))
        self.assertEqual([x["pid"] for x in self.m.load_frozen(w.p)["frozen"]], [wd])
        ev = [json.loads(x) for x in Path(w.p.events).read_text().splitlines()]
        self.assertEqual(ev[-1]["kind"], "ka_fight")
        self.assertIn("1 小时内第 1 次", ev[-1]["msg"])
        self.assertIn("ka.sh 记的调用者 ?", ev[-1]["msg"])
        self.assertIn("暂停了看门狗 PID %d（bash keepalive_final_check.sh：提到保活程序，在循环里），还卡时恢复" % wd, ev[-1]["msg"])
        self.assertIn("x1 运行中 GPU 保活被拉起过一次", (qs / "queue.log").read_text())
        w.keepalive(False)                                                     # 空闲了：之后再要卡时第一次停保活不算被拉起
        ka_on.touch()
        w.keepalive(True)
        self.assertEqual(len(w.ka_hits), 1)

    def restored(self, t, pg, who, tz=8):
        """ka.sh 记的一行 RESTORED（date -Iseconds：带时区）。"""
        z = datetime.timezone(datetime.timedelta(hours=tz))
        return "%s RESTORED 进程组 %d；调用者 %s\n" % (datetime.datetime.fromtimestamp(t, z).isoformat(timespec="seconds"), pg, who)

    def test_caller_only_this_container(self):
        """events.log 在共享盘上、各容器共用、行里不带主机（#123）：只认进程组是这台此刻在跑的保活、时刻在停保活之后、
        又落在保活进程启动后 KA_LOG_LAG 内的那条 RESTORED；别的容器写的（进程组不同、撞号但时刻对不上、写在这台那条之后、别的时区）都不认。"""
        now, tck = time.time(), os.sysconf("SC_CLK_TCK")
        boot = int(now) - 10000
        (self.p / "stat").write_text("cpu  1 2 3 4\nbtime %d\n" % boot)
        self.proc(1, ["/bin/sh"], start=50 * tck)
        self.proc(300, ["python3.8", "/root/x/train_keep_alive.py"], start=int((now - 3 - boot) * tck))   # 3 秒前起来的保活
        w = self.m.Worker("t")
        os.makedirs(w.p.dir)
        w.running["k"] = {"name": "x1", "pid": 0, "gpus": []}
        ka_on = self.d / "keepalive_demo" / "ka_on"
        ev = self.d / "keepalive_demo" / "keepalive" / "events.log"
        ev.parent.mkdir()
        fights = lambda: [e["msg"] for e in map(json.loads, Path(w.p.events).read_text().splitlines()) if e["kind"] == "ka_fight"]
        w.keepalive(True)                                                      # 停保活
        self.assertFalse(ka_on.exists())
        w.ka_stop_t -= 3600                                                    # 停了 1 小时了
        ka_on.write_text("300\n")                                             # 不经 ka.sh 被拉起：进程组 300
        ev.write_text(self.restored(now - 7200, 300, "before") +              # 停保活之前的
                      self.restored(now - 1800, 300, "clash") +               # 别的容器撞号：进程组也是 300，但比这台的保活早半小时
                      self.restored(now - 1, 96, "other"))                    # 别的容器，进程组 96
        w.keepalive(True)
        self.assertEqual(len(fights()), 1)
        self.assertIn("不是经 ka.sh 拉起的", fights()[0])
        self.assertNotIn("调用者", fights()[0])
        w.ka_stop_t -= 3600
        ka_on.write_text("300\n")                                             # 又被拉起：这回经 ka.sh，拉起后 2 秒记；后面又有别的容器（UTC 时区）写了一条
        with open(ev, "a") as f:
            f.write(self.restored(now - 1, 300, "ours") + self.restored(now, 97, "later", tz=0))
        w.keepalive(True)
        self.assertEqual(len(fights()), 2)
        self.assertIn("ka.sh 记的调用者 ours", fights()[1])
        self.assertAlmostEqual(self.m.started_at(300), now - 3, delta=1)
        self.assertEqual(self.m.host_info([], str(self.d))["started"], boot + 50)   # 容器启动时刻与保活启动时刻同一口径

    def test_idle_log_wording(self):
        """没有任务要卡、GPU 上还有别的进程时不拉起保活，日志不写成“GPU 空闲，但GPU 上还有进程”（自相矛盾）。"""
        w = self.m.Worker("t")
        os.makedirs(w.p.dir)
        (self.d / "keepalive_demo" / "ka_on").unlink()
        w.ka_others = lambda: []
        self.m.gpu_apps = lambda: ["4242"]
        w.keepalive(False)
        self.assertIn("没有任务要卡，但还有进程在用 GPU（PID 4242），不拉起保活", Path(w.p.log).read_text())

    def restart(self, w, age=0.0):
        """w 写一份状态（write_status，时刻往前推 age 秒），再起一个新 Worker 读它（load_prev，同部署时 --replace 接管）。"""
        run, w.running = w.running, {}                                         # 用例里的假任务不全，写状态时不带
        w.sample([])
        w.write_status([], [], {}, self.m.POLICY, {}, time.time())
        w.running = run
        if age:
            st = json.loads(Path(w.p.status).read_text())
            st["t"] -= age
            Path(w.p.status).write_text(json.dumps(st))
        return self.m.Worker("t")

    def test_kafight_survives_restart(self):
        """kafight 与“要卡时保活停着”写进状态、重启后找回（#124）：告警不因部署重启提前消失，次数接着算、过了 1 小时的筛掉；
        重启那段里被拉起的保活，新 worker 第一轮照样记“保活被拉起”。上一份状态停得太久（STATUS_STALE_S 外）不沿用“停着”。"""
        w = self.m.Worker("t")
        os.makedirs(w.p.dir)
        w.running["k"] = {"name": "x1", "pid": 0, "gpus": []}
        ka_on = self.d / "keepalive_demo" / "ka_on"
        w.keepalive(True)                                                      # 停保活
        ka_on.touch()
        w.keepalive(True)                                                      # 被拉起一次
        self.assertEqual(len(w.ka_hits), 1)
        w.ka_hits.insert(0, time.time() - self.m.FIGHT_S - 5)                  # 一次 1 小时前的：不该再算
        w.ka_hits.insert(1, time.time() - 600)
        stop_t = w.ka_stop_t
        w2 = self.restart(w)
        st = json.loads(Path(w.p.status).read_text())
        self.assertEqual((st["kafight"]["n"], len(st["kafight"]["hits"])), (2, 2))
        self.assertAlmostEqual(st["ka_stop"], stop_t, delta=0.01)
        self.assertEqual((len(w2.ka_hits), w2.fight["who"], w2.ka_off), (2, w.fight["who"], True))
        self.assertAlmostEqual(w2.ka_stop_t, stop_t, delta=0.01)
        w2.running["k"] = {"name": "x1", "pid": 0, "gpus": []}
        ka_on.touch()                                                          # 重启那段里被拉起
        w2.keepalive(True)
        self.assertFalse(ka_on.exists())
        ev = [e for e in map(json.loads, Path(w.p.events).read_text().splitlines()) if e["kind"] == "ka_fight"]
        self.assertEqual(len(ev), 2)
        self.assertIn("1 小时内第 3 次", ev[-1]["msg"])
        w3 = self.restart(w2, age=self.m.STATUS_STALE_S + 60)                  # 停得太久：被拉起的次数照样按时刻留，“停着”不沿用
        self.assertEqual((len(w3.ka_hits), w3.ka_off, w3.ka_stop_t), (3, False, 0.0))
        w3.running["k"] = {"name": "x1", "pid": 0, "gpus": []}
        ka_on.touch()
        w3.keepalive(True)                                                     # 当成一开始就在跑的保活：照常停，不记
        self.assertFalse(ka_on.exists())
        self.assertEqual(len([e for e in map(json.loads, Path(w.p.events).read_text().splitlines()) if e["kind"] == "ka_fight"]), 2)
        w3.ka_hits = []                                                        # 都过了 1 小时：状态里没有 kafight，再起来也没有
        w4 = self.restart(w3)
        self.assertEqual((json.loads(Path(w.p.status).read_text())["kafight"], w4.ka_hits, w4.fight), (None, [], None))

    def test_stuck_keepalive_said(self):
        """#102：借来的主机上 ka.sh 管的保活（owner keepalive），要卡时 ka.sh stop 一直失败：连着两次、满 KA_STUCK_S 才算停不了，
        记一条 ka_stuck 事件（带 ka.sh 的报错）、状态的 keepalive.stuck，worker status 不再写“自动停”；推演（快照卡的 other）与 fit 当它一直占着；
        重启接管不重复记；ka.sh 恢复后当轮停掉、清掉。以前只在 worker.log 每轮写一行“停 GPU 保活失败”，别处都照常说会自动停。"""
        kad = self.d / "keepalive_demo"
        (kad / "ka_stuck").write_text("另一个调用者正持着锁\n")
        ka = {"hpid": 9300, "pid": 300, "mb": 6754.0, "uuid": "GPU-aaa", "comm": "python", "owner": "keepalive", "ka": False, "job": None, "_j": None}
        w = self.m.Worker("t")
        os.makedirs(w.p.dir)
        w.ovr = [{"kind": "guest", "target": None}]
        w.info = {"gpus": [{"i": 0, "uuid": "GPU-aaa", "total": 46068.0, "free": 20000.0}]}
        w.running["k"] = {"name": "x1", "pid": 0, "gpus": []}
        kinds = lambda: [e["kind"] for e in map(json.loads, Path(w.p.events).read_text().splitlines())] if Path(w.p.events).exists() else []
        w.gp = [ka]
        w.keepalive(True)                                                      # 第一次失败：还不算停不了
        self.assertTrue((kad / "ka_on").exists())
        self.assertEqual((w.ka_stuck(), kinds(), w.ka_off), (None, [], False))
        w.keepalive(True)                                                      # 两次了，但不到 KA_STUCK_S
        self.assertIsNone(w.ka_stuck())
        w.ka_fail["t0"] -= self.m.KA_STUCK_S + 1
        w.keepalive(True)
        st = w.ka_stuck()
        self.assertEqual((st["n"], st["why"]), (3, "ka.sh stop 退出码 1：另一个调用者正持着锁"))
        self.assertEqual(kinds(), ["ka_stuck"])
        ev = json.loads(Path(w.p.events).read_text().splitlines()[-1])["msg"]
        self.assertIn("要卡时停 GPU 保活没停成（ka.sh stop 退出码 1：另一个调用者正持着锁", ev)
        self.assertIn("PID 9300，卡 0 占 6.6 GiB", ev)
        self.assertIn("请对方停掉它或查 ka.sh", ev)
        w.keepalive(True)
        self.assertEqual(kinds(), ["ka_stuck"])                               # 同一段只记一次
        run, w.running = w.running, {}
        S = w.snapshot({}, gpus=[(0, "GPU-aaa", 20000.0)])
        self.assertEqual((S["cards"][0]["other"], S["cards"][0]["free"]), (6754.0, 20000.0))   # 推演按它一直占着；真放行照 nvidia-smi 的空闲（已扣）
        sim = self.m.sim_snapshot(S, None)
        self.assertEqual(sim["cards"][0]["total"], 46068.0 - 6754.0)
        w.running = run
        L = self.m.ka_lines({"keepalive": {"ctl": True, "why": None, "stuck": st}, "info": w.info, "gpu_procs": [dict(ka, t0=None)]})
        self.assertEqual(len(L), 1)
        self.assertNotIn("自动停", L[0])
        self.assertIn("worker 要卡时停它没停成（ka.sh stop 退出码 1：另一个调用者正持着锁，%s 起 3 次），和任务同卡分算力、占着显存" % self.m.now_str(st["t0"])[5:16], L[0])
        fs = lambda stuck: self.m.fit_snapshot({"room": {"gpus": {"GPU-aaa": 13000.0}}, "info": w.info, "gpu_procs": [ka],
                                                "keepalive": {"ctl": True, "stuck": stuck}})["cards"][0]["free"]
        self.assertEqual((fs(st), fs(None)), (13000.0, 13000.0 + 6754.0))    # fit：停不了的不加回
        w2 = self.restart(w)                                                   # 重启接管：找回，不重记
        self.assertEqual(json.loads(Path(w.p.status).read_text())["keepalive"]["stuck"]["n"], 4)
        w2.running["k"], w2.ovr, w2.gp = {"name": "x1", "pid": 0, "gpus": []}, w.ovr, [ka]
        w2.keepalive(True)
        self.assertEqual((kinds(), w2.ka_stuck()["n"]), (["ka_stuck"], 5))
        (kad / "ka_stuck").unlink()                                            # ka.sh 好了：当轮停掉、清掉
        w2.keepalive(True)
        self.assertFalse((kad / "ka_on").exists())
        self.assertEqual((w2.ka_fail, w2.ka_off), (None, True))
        self.assertIn("GPU 保活停下了（之前从", Path(w.p.log).read_text())

    def test_own_keepalive_marked(self):
        """#102：worker 空闲时经 ka.sh start 拉起的保活，记下身份（进程组、组长出生时钟）写进状态的 keepalive.mine，归还时据此登记成看板的保活。
        只认 events.log 里这台 worker 记的那条 RESTORED（ka.sh start 退出 0 也可能是别人刚开了一个）；重启接管找回；
        保活没了（被 worker 停、被人 pkill -f train_keep_alive.py）就清掉，不当故障、不记事件。以前状态里没有它，还掉以后认不出是谁开的。"""
        btime = int(time.time()) - 86400
        (self.p / "stat").write_text(f"cpu 0\nbtime {btime}\n")
        tck = os.sysconf("SC_CLK_TCK")
        born = 3600 * tck
        self.proc(4321, ["/usr/bin/python3", "/x/kad/train_keep_alive.py"], start=born)
        demo = self.d / "keepalive_demo"
        (demo / "keepalive").mkdir()
        ev = demo / "keepalive" / "events.log"
        when = lambda t: time.strftime("%Y-%m-%dT%H:%M:%S%z", time.localtime(t))
        ka_on = demo / "ka_on"
        ka_on.unlink()
        w = self.m.Worker("t")
        os.makedirs(w.p.dir)
        w.ka_others = lambda: []
        for _ in range(2):                                                   # 连着两次空着：拉起
            w.ka_checked = 0
            w.keepalive(False)
        self.assertIn("start", (demo / "ka.log").read_text())
        self.assertIsNone(w.ka_mine)                                          # running 没列出进程组：认不了，不记
        ka_on.write_text("4321\n")
        ev.write_text(f"{when(btime + 3600 + 8)} RESTORED 进程组 4321 出生 {born}；调用者 labmon-worker:u\n")
        w.ka_mark()
        self.assertIsNone(w.ka_mine)                                          # 别的主机的 worker 开的：不算自己的
        ev.write_text(f"{when(btime + 3600 + 8)} RESTORED 进程组 4321 出生 {born}；调用者 labmon-worker:t\n")
        w.ka_mark()
        self.assertEqual(w.ka_mine, {"g": 4321, "born": born, "t": btime + 3600})
        w2 = self.restart(w, age=self.m.STATUS_STALE_S + 600)                  # 停多久都找回：按出生时钟认，换了容器不会认错
        self.assertEqual(json.loads(Path(w.p.status).read_text())["keepalive"]["mine"], w.ka_mine)
        self.assertEqual(w2.ka_mine, w.ka_mine)
        ka_on.unlink()                                                         # 被人 pkill 了：就是没了
        self.assertIsNone(w2.ka_groups())
        self.assertIsNone(w2.ka_mine)
        self.assertFalse(Path(w.p.events).exists() and Path(w.p.events).read_text().strip())   # 不记事件、不告警

    def test_stuck_keepalive_cleared_when_gone_idle(self):
        """#102（Codex 审查）：停不了的保活在空闲时（没有任务要卡）被人停掉了：空闲那条路径也清掉 stuck，
        不让工作台一直误报、之后 worker 拉起的保活继承旧状态、下一段失败跳过门槛不记事件。"""
        kad = self.d / "keepalive_demo"
        (kad / "ka_stuck").write_text("另一个调用者正持着锁\n")
        ka = {"hpid": 9300, "pid": 300, "mb": 6754.0, "uuid": "GPU-aaa", "comm": "python", "owner": "keepalive", "ka": False, "job": None, "_j": None}
        w = self.m.Worker("t")
        os.makedirs(w.p.dir)
        w.running["k"] = {"name": "x1", "pid": 0, "gpus": []}
        w.gp = [ka]
        w.keepalive(True)
        w.ka_fail["t0"] -= self.m.KA_STUCK_S + 1
        w.keepalive(True)
        self.assertIsNotNone(w.ka_stuck())
        w.running = {}                                                         # 最后一个任务跑完
        (kad / "ka_on").unlink()                                               # 有人把保活停了
        w.gp = []
        w.ka_others = lambda: []
        w.ka_checked = 0
        w.keepalive(False)
        self.assertIsNone(w.ka_fail)

    def test_stuck_keepalive_not_listed(self):
        """#102：ka.sh running 说没在跑，GPU 上却有它认的保活（ka_owned）：worker 同样停不了它，照停失败算（门槛相同；刚停下的一分钟里不算）；保活没了就清掉。"""
        (self.d / "keepalive_demo" / "ka_on").unlink()
        ka = {"hpid": 9300, "pid": 300, "mb": 6754.0, "uuid": "GPU-aaa", "comm": "python", "owner": "keepalive", "ka": False, "job": None, "_j": None}
        w = self.m.Worker("t")
        os.makedirs(w.p.dir)
        w.running["k"] = {"name": "x1", "pid": 0, "gpus": []}
        w.gp = [ka]
        w.ka_stop_t = time.time()                                              # 刚停下：nvidia-smi 还列着正在退出的，不算没停成
        w.keepalive(True)
        self.assertIsNone(w.ka_fail)
        w.ka_stop_t = 0.0
        w.keepalive(True)
        w.ka_fail["t0"] -= self.m.KA_STUCK_S + 1
        w.keepalive(True)
        self.assertIn("ka.sh running 说没在跑，GPU 上却有它管的保活", w.ka_stuck()["why"])
        self.assertIn("请查 ka.sh", json.loads(Path(w.p.events).read_text().splitlines()[-1])["msg"])   # 自用主机：不写“请对方停”
        w.gp = []
        w.keepalive(True)
        self.assertIsNone(w.ka_fail)

    def test_guest_watch_only_lists(self):
        """借来的主机：第一轮就找一遍，只列出来、不暂停（真把保活拉起来了才暂停，见上一条）；同一批不重复记事件。"""
        wd = self.live()
        self.proc(wd, ["bash", "keepalive_final_check.sh"], script="while true; do bash keepalive_guard.sh true; sleep 60; done\n")
        self.proc(700, ["python3", "check.py"], script="import os\nos.system('bash ka.sh start')\n")
        w = self.m.Worker("t")
        os.makedirs(w.p.dir)
        w.procs = self.m.scan_procs()
        w.watch(time.time())
        self.assertFalse(self.m.load_frozen(w.p)["seen"])                     # 不是借来的：不找
        w.ovr = [{"kind": "guest", "target": None}]
        w.watch(time.time())
        self.assertFalse(self.stopped(wd))
        d = self.m.load_frozen(w.p)
        self.assertEqual((d["frozen"], [(x["pid"], x["why"]) for x in d["seen"]]),
                         ([], [(wd, "提到保活程序，在循环里；确定的：要卡时它把保活拉起来就暂停，还卡时恢复"), (700, "提到保活程序，没见循环")]))
        w.watch(time.time() + self.m.WATCH_EVERY + 1)
        ev = [json.loads(x) for x in Path(w.p.events).read_text().splitlines()]
        self.assertEqual([e["kind"] for e in ev], ["watchdog"])
        self.assertIn("找到保活看门狗，没动（把保活拉起来了才暂停确定的）：PID %d" % wd, ev[0]["msg"])
        self.assertIn("PID 700（python3 check.py：提到保活程序，没见循环）", ev[0]["msg"])
        out = subprocess.run([sys.executable, WORKER, "ls", "--host", "t"], capture_output=True, text=True,
                             env=dict(os.environ, LABMON_HOME=str(self.d / "home"))).stdout
        self.assertIn("找到的保活看门狗（没动）：PID %d" % wd, out)

    def test_status_shows_keepalive(self):
        """worker status 列出这台的保活（#61）：在跑、几点起、nvidia-smi 里的 PID（宿主机的）对得上哪张卡；归属照 sample 认的（gpu_owners）。"""
        (self.p / "stat").write_text("cpu 1 2 3\nbtime 1000\n")
        self.proc(300, ["python3.8", "/x/train_keep_alive.py"], start=500)   # 开机后 5 秒起（CLK_TCK=100）
        (self.p / "300" / "sched").write_text("python3.8 (5300, #threads: 1)\n---\n")
        env = {"LABMON_GPUS": "GPU-aaa:7000:48000:99", "LABMON_GPU_APPS": "5300:6886:GPU-aaa"}
        os.environ.update(env)
        try:
            w = self.m.Worker("t")
            os.makedirs(w.p.dir)
            w.sample([])
            w.write_status([], [], {}, self.m.POLICY, {}, time.time())
        finally:
            for k in env:
                os.environ.pop(k)
        st = json.loads(Path(w.p.status).read_text())
        self.assertEqual((st["gpu_procs"][0]["owner"], st["gpu_procs"][0]["t0"]), ("keepalive", 1005))
        self.assertEqual(st["keepalive"], {"ctl": True, "why": None, "stuck": None, "mine": None})
        out = subprocess.run([sys.executable, WORKER, "ls", "--host", "t"], capture_output=True, text=True,
                             env=dict(os.environ, LABMON_HOME=str(self.d / "home"))).stdout
        self.assertIn("  GPU 保活：在跑（%s 起）：PID 5300（容器内 300），卡 0 占 6.7 GiB；有任务要卡时 worker 自动停" % self.m.now_str(1005)[5:16], out)

    def test_ka_lines_states(self):
        """保活的几种说法（#61）：停着、不拉起的原因、等着拉起、没配 ka.sh、对方停不了的、被拉起；旧状态没有这些字段时什么都不说。"""
        L, ns = self.m.ka_lines, lambda t: self.m.now_str(t)[5:16]
        info = {"gpus": [{"i": 0, "uuid": "GPU-a"}, {"i": 1, "uuid": "GPU-b"}]}
        on = {"keepalive": {"ctl": True, "why": None}, "info": info}
        self.assertEqual(L({}), [])
        self.assertEqual(L(dict(on, ka_stop=1793970000)), ["GPU 保活：停着（worker %s 停的，有任务要卡；卡空下来后 worker 再拉起）" % ns(1793970000)])
        self.assertEqual(L(dict(on, ka_stop=0.0)), ["GPU 保活：停着（有任务要卡；卡空下来后 worker 再拉起）"])
        self.assertEqual(L(dict(on, keepalive={"ctl": True, "why": "还有进程在用 GPU（PID 7777）"})),
                         ["GPU 保活：没在跑，没有任务要卡，但还有进程在用 GPU（PID 7777），不拉起"])
        self.assertEqual(L(on), ["GPU 保活：没在跑（卡连着空两轮后 worker 拉起）"])
        two = [{"hpid": 5300, "pid": 5300, "mb": 1024, "uuid": "GPU-a", "owner": "keepalive", "ka": False},
               {"hpid": 5300, "pid": 5300, "mb": 512, "uuid": "GPU-b", "owner": "keepalive", "ka": False}]
        self.assertEqual(L({"keepalive": {"ctl": False}, "info": info, "gpu_procs": two}),
                         ["GPU 保活：在跑：PID 5300，卡 0,1 占 1.5 GiB；这台没配 ka.sh，worker 不停它"])
        ext = [{"hpid": 6100, "pid": 61, "mb": 2048, "uuid": "GPU-b", "owner": "other", "ka": True}]
        fight = {"n": 2, "t": 1793970000, "who": "看门狗 PID 400"}
        self.assertEqual(L(dict(on, gpu_procs=ext, kafight=fight)),
                         ["GPU 保活：没在跑（卡连着空两轮后 worker 拉起）", "对方的保活（ka.sh 停不了，这几张卡不放）：PID 6100（容器内 61），卡 1 占 2.0 GiB",
                          "GPU 保活 1 小时内被拉起 2 次（最近 %s）：看门狗 PID 400" % ns(1793970000)])

    def test_owner_keepalive_manager(self):
        """出借方自己的保活管理器（#31，照 BOB 的 keepalive_control.py）：guardian 起 watchdog，watchdog 每 5 秒看登记文件里的 keeper，
        不在就拉起；keeper 与 ka.sh 同一个解释器、同一个脚本。这里是 run / start 这类会退出的命令起的 keeper（start_new_session，起它的命令退出后
        父进程是 1 号；watchdog 自己拉回的见下一条）。按脚本内容 watchdog 是确定的、guardian 下面在跑它是可能的；
        keeper 算 ka.sh 管的保活（worker 停得了）；借来时只列出来，保活被拉起才暂停 watchdog，guardian 不动。"""
        FULL = "/root/data1/alice/project-demo/evals/eval4_end_to_end/train_keep_alive.py"
        ctl = ("KEEPER_SCRIPT = Path('%s')\nWATCH_INTERVAL = 5\n\ndef watchdog():\n    while True:\n        if not keeper_healthy():\n"
               "            start_keeper()\n        time.sleep(WATCH_INTERVAL)\n" % FULL)
        bob, py = self.d / "bob", "/root/data1/bob/envs/torch-demo/bin/python"
        wd = self.live()
        self.proc(60025, [py, "keepalive_control.py", "guardian"], script=ctl, cwd=bob)
        self.proc(wd, [py, "keepalive_control.py", "watchdog"], ppid=60025, script=ctl, cwd=bob)
        self.proc(300, ["/root/miniconda3/envs/py38/bin/python", "-u", FULL])         # keeper：起它的命令已退出，父进程是 1 号
        self.proc(301, ["/root/miniconda3/envs/py38/bin/python", "-u", FULL], ppid=300, sid=300)   # 它的 DataLoader 子进程
        sure, maybe = self.m.watchdogs(self.m.scan_procs(), set())
        self.assertEqual([(w["pid"], w["why"]) for w in sure], [(wd, "提到保活程序，在循环里")])
        self.assertEqual([w["pid"] for w in maybe], [60025])
        self.assertIn("但下面在跑 PID %d" % wd, maybe[0]["why"])
        gp = self.m.gpu_owners([(9300, 6700.0, "GPU-a")], {300: {"hpid": 9300, "comm": "pt_main_thread"}}, {}, FULL)
        self.assertEqual((gp[0]["owner"], gp[0]["ka"]), ("keepalive", False))          # 同脚本：ka.sh 认得、停得了，不另算对方的保活
        w = self.m.Worker("t")
        os.makedirs(w.p.dir)
        w.procs = self.m.scan_procs()
        w.ovr = [{"kind": "guest", "target": None}]
        w.watch(time.time())
        self.assertFalse(self.stopped(wd))
        seen = {x["pid"]: x["why"] for x in self.m.load_frozen(w.p)["seen"]}
        self.assertEqual(seen[wd], "提到保活程序，在循环里；确定的：要卡时它把保活拉起来就暂停，还卡时恢复")
        ka_on = self.d / "keepalive_demo" / "ka_on"
        w.keepalive(True)                                                      # 要卡：停 keeper
        w.keepalive(True)
        ka_on.touch()                                                          # watchdog 5 秒内拉回（不经 ka.sh）
        w.keepalive(True)
        self.assertTrue(self.stopped(wd))
        self.assertFalse(ka_on.exists())
        self.assertEqual([x["pid"] for x in self.m.load_frozen(w.p)["frozen"]], [wd])   # guardian 不动

    def test_owner_keepalive_manager_keeper_child(self):
        """watchdog 自己拉回的 keeper 是 watchdog 的子进程（start_new_session 只做 setsid，不改父进程）：watchdog 按“拉起了保活”认成确定的。
        keeper 用 spawn 起的子进程（命令行是 multiprocessing.spawn，不带 keep_alive）是保活自己的子树，不算 watchdog 下面在跑的程序，
        不把 watchdog 降成可能的（#36 审查第 3 条）；guardian 下面在跑 watchdog，仍是可能的。"""
        FULL = "/root/data1/alice/project-demo/evals/eval4_end_to_end/train_keep_alive.py"
        ctl = ("KEEPER_SCRIPT = Path('%s')\nWATCH_INTERVAL = 5\n\ndef watchdog():\n    while True:\n        if not keeper_healthy():\n"
               "            start_keeper()\n        time.sleep(WATCH_INTERVAL)\n" % FULL)
        bob, py, kpy = self.d / "bob", "/root/data1/bob/envs/torch-demo/bin/python", "/root/miniconda3/envs/py38/bin/python"
        wd = self.live()
        self.proc(60025, [py, "keepalive_control.py", "guardian"], script=ctl, cwd=bob)
        self.proc(wd, [py, "keepalive_control.py", "watchdog"], ppid=60025, script=ctl, cwd=bob)
        self.proc(300, [kpy, "-u", FULL], ppid=wd, sid=300)                           # watchdog 拉回的 keeper
        self.proc(301, [kpy, "-c", "from multiprocessing.spawn import spawn_main; spawn_main(tracker_fd=5, pipe_handle=7)", "--multiprocessing-fork"],
                  ppid=300, sid=300)                                                 # keeper 用 spawn 起的 DataLoader 子进程
        sure, maybe = self.m.watchdogs(self.m.scan_procs(), set())
        self.assertEqual([(w["pid"], w["why"]) for w in sure], [(wd, "拉起了保活（PID 300 的父进程）")])
        self.assertEqual([w["pid"] for w in maybe], [60025])
        self.assertIn("但下面在跑 PID %d" % wd, maybe[0]["why"])

    # ---- #38：暂停看门狗前看它是不是正持着平时不持的锁 ----
    @staticmethod
    def lkey(path):
        """/proc/locks 里这个文件的写法（主:次:inode）。"""
        st = os.stat(path)
        return "%02x:%02x:%d" % (os.major(st.st_dev), os.minor(st.st_dev), st.st_ino)

    def fds(self, pid, *paths):
        """假进程开着的文件：PROC/<pid>/fd/3、4……指向真文件。"""
        d = self.p / str(pid) / "fd"
        d.mkdir(exist_ok=True)
        for i, f in enumerate(paths, 3):
            f.touch()
            os.symlink(f, d / str(i))

    def locks(self, *rows):
        """写假的 PROC/locks：每行 (类型, PID, 文件)，类型带 "-> " 前缀是在等的。"""
        (self.p / "locks").write_text("".join("%d: %s ADVISORY  WRITE %s %s 0 EOF\n" % (i, t, pid, self.lkey(f)) for i, (t, pid, f) in enumerate(rows, 1)))

    def test_held_locks(self):
        """held_locks：FLOCK、POSIX 按持有者 PID；OFD（PID -1）按它开着的文件；在等的、租约、别人的不算；读不到 /proc/locks 为 None。"""
        a, b, c = (self.d / x for x in ("a.lock", "b.lock", "c.lock"))
        self.proc(4242, ["python", "wd.py"])
        self.fds(4242, a, c)
        b.touch()
        self.assertIsNone(self.m.held_locks(4242))
        self.locks(("FLOCK ", 4242, a), ("-> FLOCK ", 4242, b), ("POSIX ", 999, b), ("OFDLCK", -1, c), ("OFDLCK", -1, b), ("LEASE ", 4242, b))
        self.assertEqual(self.m.held_locks(4242), {self.lkey(a): str(a), self.lkey(c): str(c)})
        self.assertEqual(self.m.held_locks(999), {self.lkey(b): None})       # 读不到它的 fd：只有 inode

    def bob(self):
        """BOB 的结构（同 test_owner_keepalive_manager）：guardian → watchdog（真进程，好看暂不暂停），keeper 与 ka.sh 同脚本；
        watchdog 一生持着自己的单例锁 .keepalive_watchdog.lock，拉起 keeper 时另持 .experiment_keepalive.lock（run/start 共用）。"""
        FULL = "/root/data1/alice/project-demo/evals/eval4_end_to_end/train_keep_alive.py"
        ctl = ("KEEPER_SCRIPT = Path('%s')\nWATCH_INTERVAL = 5\n\ndef watchdog():\n    while True:\n        if not keeper_healthy():\n"
               "            with exclusive():\n                start_keeper()\n        time.sleep(WATCH_INTERVAL)\n" % FULL)
        bob, py = self.d / "bob", "/root/data1/bob/envs/torch-demo/bin/python"
        wd = self.live()
        self.proc(60025, [py, "keepalive_control.py", "guardian"], script=ctl, cwd=bob)
        self.proc(wd, [py, "keepalive_control.py", "watchdog"], ppid=60025, script=ctl, cwd=bob)
        self.proc(300, ["/root/miniconda3/envs/py38/bin/python", "-u", FULL])
        single, run = bob / ".keepalive_watchdog.lock", bob / ".experiment_keepalive.lock"
        self.fds(wd, single, run)
        self.locks(("FLOCK ", wd, single))
        w = self.m.Worker("t")
        os.makedirs(w.p.dir)
        w.procs = self.m.scan_procs()
        w.ovr = [{"kind": "guest", "target": None}]
        return wd, w, single, run

    def events(self, w):
        return [json.loads(x) for x in Path(w.p.events).read_text().splitlines()] if os.path.exists(w.p.events) else []

    def test_watchdog_holding_lock_not_frozen(self):
        """保活被拉起时 watchdog 正持着平时不持的锁（拉起 keeper 那 8 秒里持着对方 run/start 共用的锁）：这一轮不暂停、不停保活，
        下一轮锁放了再暂停、停保活；“保活被拉起”只记一次，写明推迟了。旧代码第一轮就暂停，锁会一直占到还卡（#38）。"""
        wd, w, single, run = self.bob()
        w.watch(time.time())                                                   # 借来第一轮：记下它平时持的锁（只有单例锁）
        self.assertEqual([x.get("locks") for x in self.m.load_frozen(w.p)["seen"] if x["pid"] == wd], [[self.lkey(single)]])
        ka_on = self.d / "keepalive_demo" / "ka_on"
        w.keepalive(True)                                                      # 要卡：停 keeper
        w.keepalive(True)
        ka_on.touch()                                                          # watchdog 拉回 keeper，此刻持着 run 锁
        self.locks(("FLOCK ", wd, single), ("FLOCK ", wd, run))
        w.keepalive(True)
        self.assertFalse(self.stopped(wd))
        self.assertTrue(ka_on.exists())                                        # 保活也没停：停了它会再拉一次、又持锁
        self.assertEqual(self.m.load_frozen(w.p)["frozen"], [])
        self.assertIn("PID %d 正持着 %s：这一轮先不暂停、不停保活" % (wd, run), Path(w.p.log).read_text())
        self.assertEqual(([e["kind"] for e in self.events(w)], w.ka_hits), (["watchdog"], []))   # 只有借来第一轮“找到看门狗”那条
        self.assertEqual([x.get("locks") for x in self.m.load_frozen(w.p)["seen"] if x["pid"] == wd], [[self.lkey(single)]])   # 交集：run 锁进不了基线
        self.locks(("FLOCK ", wd, single))                                     # 起稳 keeper、放了锁、在睡
        w.keepalive(True)
        self.assertTrue(self.stopped(wd))
        self.assertFalse(ka_on.exists())
        self.assertEqual([x["pid"] for x in self.m.load_frozen(w.p)["frozen"]], [wd])
        ev = self.events(w)
        self.assertEqual([e["kind"] for e in ev], ["watchdog", "ka_fight"])
        self.assertIn("1 小时内第 1 次", ev[1]["msg"])
        self.assertIn("等它放了平时不持的锁才暂停（推迟", ev[1]["msg"])
        self.assertIsNone(w.ka_wait)

    def test_watchdog_lock_long_hold(self):
        """一直持着平时不持的锁满 LOCK_WAIT_S：照样不暂停（暂停会把对方的锁占到还卡），保活停不下来，记一次“看门狗”事件。"""
        wd, w, single, run = self.bob()
        w.watch(time.time())
        ka_on = self.d / "keepalive_demo" / "ka_on"
        w.keepalive(True)
        w.keepalive(True)
        ka_on.touch()
        self.locks(("FLOCK ", wd, single), ("FLOCK ", wd, run))
        w.keepalive(True)
        w.ka_wait["t0"] -= self.m.LOCK_WAIT_S + 1                              # 一直持着
        w.keepalive(True)
        w.keepalive(True)
        self.assertFalse(self.stopped(wd))
        self.assertTrue(ka_on.exists())
        ev = [e for e in self.events(w) if e["kind"] == "watchdog" and "找到保活看门狗" not in e["msg"]]
        self.assertEqual(len(ev), 1)
        self.assertIn("看门狗一直持着平时不持的锁", ev[0]["msg"])
        self.assertIn(str(run), ev[0]["msg"])

    def test_void_check_skips_deferred_keepalive(self):
        """运行中的独占任务：只有借来的主机上正推迟暂停看门狗（ka_wait 有值、还没满 LOCK_WAIT_S）时，被拉起的保活不算打扰（#38）；
        别的时候卡上的保活照旧算（连着两轮作废）：要卡这段里自用主机每轮拉回的、推迟满 1 分钟还停不下来的都算，同 main。"""
        w = self.m.Worker("t")
        os.makedirs(w.p.dir)
        j = {"key": "k", "name": "x1", "excl": "gpu", "gpus": ["GPU-a"], "pid": 0, "q": None}
        w.running["k"] = j
        gp = [{"hpid": 9300, "pid": 300, "mb": 6700.0, "uuid": "GPU-a", "comm": "python", "owner": "keepalive", "ka": False, "job": None, "_j": None}]
        hit = []
        w.void_job = lambda j, why: hit.append(why)
        w.ka_off, w.ka_wait = True, {"t0": time.time(), "said": False}
        for _ in range(3):
            w.void_check([j], {id(j): {"GPU-a"}}, gp, None)
        self.assertEqual(hit, [])
        w.ka_wait["t0"] -= self.m.LOCK_WAIT_S + 1                              # 一直持着锁满 1 分钟：保活停不下来，算打扰
        for _ in range(2):
            w.void_check([j], {id(j): {"GPU-a"}}, gp, None)
        self.assertEqual(hit, ["独占卡期间有 GPU 保活"])
        w.ka_wait, j["void_n"] = None, 0                                       # 要卡这段里、没在推迟（自用主机每轮拉回）：同 main，连着两轮作废
        for _ in range(2):
            w.void_check([j], {id(j): {"GPU-a"}}, gp, None)
        self.assertEqual(len(hit), 2)

    def test_frozen_watchdog_skips_lock_check(self):
        """已暂停的看门狗不参与看锁：它停着拿不了新锁。10 分钟后又找一遍（seen 里不再有它），之后保活被别的原因拉起，一轮就停（审查阻塞 1）。"""
        wd, w, single, run = self.bob()
        w.watch(time.time())
        ka_on = self.d / "keepalive_demo" / "ka_on"
        w.keepalive(True)
        w.keepalive(True)
        ka_on.touch()
        w.keepalive(True)                                                      # 锁没多：暂停 wd、停保活
        self.assertTrue(self.stopped(wd))
        self.assertFalse(ka_on.exists())
        w.watch(time.time() + self.m.WATCH_EVERY + 1)                          # 又找一遍：seen 里没有 wd 了
        self.assertEqual([x["pid"] for x in self.m.load_frozen(w.p)["seen"] if x["pid"] == wd], [])
        ka_on.touch()                                                          # 出借方 start、别的队列退出时 ka.sh start
        w.keepalive(True)
        self.assertFalse(ka_on.exists())
        self.assertNotIn("还没记过它平时持的锁", Path(w.p.log).read_text())
        self.assertEqual([e["kind"] for e in self.events(w)].count("ka_fight"), 2)

    def test_watchdog_lock_wait_cleared(self):
        """推迟中保活自己没了（同卡 CUDA OOM）：ka_wait 清掉，这次被拉起照样记一次；很久以后再被拉起，推迟从那时算，不一进来就满 1 分钟（审查 3）。
        旧 gpu_queue.sh 还在时返回（不算打架）也清掉。"""
        wd, w, single, run = self.bob()
        w.watch(time.time())
        ka_on = self.d / "keepalive_demo" / "ka_on"
        w.keepalive(True)
        w.keepalive(True)
        ka_on.touch()
        self.locks(("FLOCK ", wd, single), ("FLOCK ", wd, run))
        w.keepalive(True)                                                      # 推迟
        w.ka_wait["t0"] -= 3000                                                # 推迟了很久
        ka_on.unlink()                                                         # 保活自己退了
        w.keepalive(True)
        self.assertIsNone(w.ka_wait)
        self.assertEqual(len(w.ka_hits), 1)
        ev = [e for e in self.events(w) if e["kind"] == "ka_fight"]
        self.assertEqual(len(ev), 1)
        self.assertIn("保活自己退了", ev[0]["msg"])
        self.assertNotIn("已停", ev[0]["msg"])
        self.assertFalse(self.stopped(wd))
        ka_on.touch()                                                          # 很久以后又被拉起，它又持着锁
        w.keepalive(True)
        self.assertLess(time.time() - w.ka_wait["t0"], 5)
        self.assertEqual([e for e in self.events(w) if "一直持着" in e["msg"]], [])
        w.ka_others = lambda: ["gpu_queue"]                                    # 旧 gpu_queue.sh 退出时拉的：不算打架，也清掉
        w.keepalive(True)
        self.assertIsNone(w.ka_wait)

    def test_watchdog_first_baseline_at_restart(self):
        """没有基线时第一份是在保活刚被拉起时取的（它多半正持着锁）：要等它放下一把再暂停，持锁超过一轮也不暂停在锁里；
        一直不少（第一份其实就是平时的）满 LOCK_WAIT_S 再暂停（审查 4）。"""
        wd, w, single, run = self.bob()
        ka_on = self.d / "keepalive_demo" / "ka_on"
        w.keepalive(True)
        w.keepalive(True)
        ka_on.touch()
        self.locks(("FLOCK ", wd, single), ("FLOCK ", wd, run))
        w.keepalive(True)                                                      # 没有基线：记下第一份（含 run 锁），推迟
        self.assertIn("PID %d 还没记过它平时持的锁" % wd, Path(w.p.log).read_text())
        w.keepalive(True)                                                      # 还持着（残留 keeper 时最长约 28 秒）：不暂停
        self.assertFalse(self.stopped(wd))
        self.assertTrue(ka_on.exists())
        self.locks(("FLOCK ", wd, single))                                     # 放了 run 锁
        w.keepalive(True)
        self.assertTrue(self.stopped(wd))
        self.assertFalse(ka_on.exists())
        # 第一份就是平时的：一直不少，满 1 分钟再暂停（macOS 上 SIGCONT 之后 ps 仍报 T，这段看 frozen.json）
        Path(w.p.frozen).unlink()
        w.ka_wait = None
        ka_on.touch()
        w.keepalive(True)
        w.keepalive(True)
        self.assertEqual(self.m.load_frozen(w.p)["frozen"], [])
        self.assertTrue(ka_on.exists())
        w.ka_wait["t0"] -= self.m.LOCK_WAIT_S + 1
        d = json.loads(Path(w.p.frozen).read_text())
        for x in d["seen"]:
            if "locks_t" in x:
                x["locks_t"] -= self.m.LOCK_WAIT_S + 1
        Path(w.p.frozen).write_text(json.dumps(d))
        w.keepalive(True)
        self.assertEqual([x["pid"] for x in self.m.load_frozen(w.p)["frozen"]], [wd])
        self.assertFalse(ka_on.exists())
        self.assertEqual([e for e in self.events(w) if "一直持着" in e["msg"]], [])
        ev = [e for e in self.events(w) if e["kind"] == "ka_fight"]
        self.assertIn("等它放了平时不持的锁才暂停", ev[0]["msg"])             # 第一段：放了 run 锁才暂停
        self.assertIn("满 1 分钟没少，到点暂停", ev[1]["msg"])                # 第二段：到点暂停，不是等它放锁
        self.assertNotIn("等它放了", ev[1]["msg"])

    def test_watchdog_no_lock_not_delayed(self):
        """此刻一把锁都不持的看门狗：没有基线也直接暂停，不白等 60 秒（复核 2）。"""
        wd, w, single, run = self.bob()
        self.locks()                                                           # 什么锁都没有
        ka_on = self.d / "keepalive_demo" / "ka_on"
        w.keepalive(True)
        w.keepalive(True)
        ka_on.touch()
        w.keepalive(True)
        self.assertTrue(self.stopped(wd))
        self.assertFalse(ka_on.exists())
        self.assertIsNone(w.ka_wait)

    def test_watch_baseline_while_keepalive_stopped(self):
        """要卡这段里（保活已被 worker 停着）找到看门狗记的第一份也带 locks_t：它这时可能正拉回保活、持着 run 锁，
        同一轮保活被拉起时不暂停在锁里，等它少一把（复核 1）。借来第一轮（保活还没停）记的不带。"""
        wd, w, single, run = self.bob()
        ka_on = self.d / "keepalive_demo" / "ka_on"
        w.keepalive(True)
        w.keepalive(True)                                                      # 要卡：保活已停
        ka_on.touch()
        self.locks(("FLOCK ", wd, single), ("FLOCK ", wd, run))               # watchdog 正拉回 keeper
        w.watch(time.time())                                                   # 这一轮先找看门狗：第一份含 run 锁
        self.assertIn("locks_t", [x for x in self.m.load_frozen(w.p)["seen"] if x["pid"] == wd][0])
        w.keepalive(True)                                                      # 同一轮看到保活被拉起：不暂停
        self.assertFalse(self.stopped(wd))
        self.assertTrue(ka_on.exists())
        self.locks(("FLOCK ", wd, single))
        w.keepalive(True)
        self.assertTrue(self.stopped(wd))
        self.assertFalse(ka_on.exists())

    @unittest.skipUnless(sys.platform.startswith("linux"), "要真的 Linux /proc/locks（CI 在 Linux 上跑）：核对真内核的格式与 PID、flock 的锁认得出")
    def test_held_locks_real_flock(self):
        """真进程 flock 一个文件：held_locks 认得出（PID 是它、路径对），它退出后锁就没了。"""
        m = self.m
        f = self.d / "x.lock"
        k = subprocess.Popen([sys.executable, "-c", "import fcntl, sys, time\nf = open(sys.argv[1], 'a')\nfcntl.flock(f, fcntl.LOCK_EX)\n"
                              "print('ok', flush=True)\ntime.sleep(30)\n", str(f)], stdout=subprocess.PIPE, text=True)
        self.kids.append(k)
        self.assertEqual(k.stdout.readline().strip(), "ok")
        k.stdout.close()
        ino = ":%d" % os.stat(f).st_ino          # 只比 inode 与路径：btrfs 子卷的 st_dev 与 /proc/locks 的 s_dev 不同，主:次 对不上
        with mock.patch.object(m, "PROC", "/proc"):                              # 别的用例都用假 /proc（no_host），这条要真的
            got = m.held_locks(k.pid)
            self.assertEqual([(x.endswith(ino), v) for x, v in got.items()], [(True, str(f))])
            # 没持锁的活进程认出空：另起一个只睡觉的子进程（测试进程本身可能持着锁，如同进程前面用例留下的 SQLite 常驻连接，#639）
            idle = subprocess.Popen([sys.executable, "-c", "import time\ntime.sleep(30)\n"])
            self.kids.append(idle)
            self.assertEqual(m.held_locks(idle.pid), {})
            k.kill()
            k.wait()
            self.assertEqual(m.held_locks(k.pid), {})

    def test_unmanaged_keepalive_is_theirs(self):
        """借来的主机上（给了 ka_full）：命令行里没有 ka.sh 那个脚本的保活 worker 停不了，算对方在用；不给时照旧都算保活。"""
        full = "/root/data1/alice/keepalive-demo/keepalive/train_keep_alive.py"
        self.proc(300, ["python3.8", "/root/carol/train_keep_alive.py"])
        self.proc(301, ["python3.8", full])
        procs = {300: {"hpid": 9300, "comm": "python3.8"}, 301: {"hpid": 9301, "comm": "python3.8"}}
        apps = [(9300, 6000.0, "GPU-a"), (9301, 6000.0, "GPU-a")]
        gp = self.m.gpu_owners(apps, procs, {}, full)
        self.assertEqual([(g["owner"], g["ka"]) for g in gp], [("other", True), ("keepalive", False)])
        self.assertEqual(self.m.gp_label(gp[0]), "对方的保活 PID 9300（ka.sh 停不了）")
        self.assertEqual([g["owner"] for g in self.m.gpu_owners(apps, procs, {})], ["keepalive", "keepalive"])

    def test_relative_keepalive_is_ka(self):
        """相对路径起的同一保活脚本（先 cd 进保活目录、用 train_keep_alive.py、./、.. 起的）也算 ka.sh 的（维护者 11-17 定，#29），
        同 ka.sh 的 pgids()：按进程工作目录还原后比；别的目录里的同名脚本、python -c、不是 python 跑的仍停不了。"""
        ka_dir = self.d / "ka" / "demo"
        ka_dir.mkdir(parents=True)
        full = str(ka_dir / "train_keep_alive.py")
        other = self.d / "carol"
        other.mkdir()
        cases = [(["python3.8", "train_keep_alive.py"], ka_dir, ("keepalive", False)),
                 (["/opt/conda/bin/python", "-u", "./train_keep_alive.py"], ka_dir, ("keepalive", False)),
                 (["python3", "demo/../demo/train_keep_alive.py"], ka_dir.parent, ("keepalive", False)),
                 (["python3.8", "train_keep_alive.py"], other, ("other", True)),
                 (["python3", "-c", "import time", "train_keep_alive.py"], ka_dir, ("other", True)),
                 (["bash", "train_keep_alive.py"], ka_dir, ("other", True))]
        procs, apps = {}, []
        for i, (args, cwd, _) in enumerate(cases):
            self.proc(400 + i, args, cwd=cwd)
            procs[400 + i] = {"hpid": 9400 + i, "comm": "python"}
            apps.append((9400 + i, 6000.0, "GPU-a"))
        gp = self.m.gpu_owners(apps, procs, {}, full)
        self.assertEqual([(g["owner"], g["ka"]) for g in gp], [c[2] for c in cases])
        self.assertFalse(self.m.ka_owned(["python3", "train_keep_alive.py"], "", full))   # 工作目录读不到（进程没了）：认不出

    def test_keepalive_yields(self):
        """空闲时保活在跑、GPU 上有了别的进程（对方回来用）：停保活让路；只有保活时不动。"""
        w = self.m.Worker("t")
        os.makedirs(w.p.dir)
        ka_on = self.d / "keepalive_demo" / "ka_on"
        w.gp = [{"hpid": 9300, "pid": 300, "mb": 6000.0, "uuid": "GPU-a", "comm": "python", "owner": "keepalive", "ka": False, "job": None, "_j": None}]
        w.keepalive(False)
        self.assertTrue(ka_on.exists())
        w.gp.append({"hpid": 9400, "pid": None, "mb": 8000.0, "uuid": "GPU-a", "comm": "python", "owner": "other", "ka": False, "job": None, "_j": None})
        w.ka_checked = 0
        w.keepalive(False)
        self.assertFalse(ka_on.exists())
        self.assertIn("GPU 上有了 PID 9400（python），停保活让路", Path(w.p.log).read_text())


if __name__ == "__main__":
    unittest.main()

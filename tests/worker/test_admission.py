"""Worker 准入控制（3b 记账放行、历史估计、tag 限额、内存闸门与防饿死）测试。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest
from unittest import mock
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent, _HERE.parent.parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from fixtures import WORKER, running_job, usage_row, worker_module  # noqa: E402
from helpers import WorkerBase, UnitBase  # noqa: E402


class AdmissionTest(WorkerBase):
    """3b 准入：按记账放行、历史估计、tag 限额、单元申请、暂停与停法。"""

    def test_accounting_reserves_estimate(self):
        # 刚启动的任务显存还没占上：按估计值记账，第三个放不下就等
        qs = [self.queue(n, [f"{n}1|{self.gate()}   # vram=15"]) for n in "abc"]
        self.start()
        self.until(lambda: len(self.status().get("running", [])) == 2 and self.status().get("waiting"))
        self.assertIn("没有可用显存够 15 GiB", self.status()["waiting"][0]["why"])
        self.release()
        self.until(lambda: all((q / "state" / f"{q.name}1.done").exists() for q in qs))

    def test_new_tag_hint_beats_queue_history(self):
        # #61：三条车道各有一条旧 tag=sm_train、峰值 6000 MB 的历史，各追加一条新 tag 的 vram=24：同一条队列别的任务的历史不盖过明写的提示值，
        # 40 GiB 的卡按 24+1 只放 1 条（以前按同队列 6.45 GiB 估，三条同时放行，现场 OOM）
        h = self.d / "home" / "hosts" / "t"
        h.mkdir(parents=True)
        now = time.time()
        (h / "usage.jsonl").write_text("".join(json.dumps(usage_row("old_" + n, n, now - 900, now - 600, root=str(self.d / n), tag="sm_train",
                                                                    gpus=["GPU-aaa"], ram_peak=1.0, vram_peak=6000.0)) + "\n" for n in "abc"))
        for n in "abc":
            self.queue(n, [f"vit_{n}|{self.gate()}   # vram=24 ram=12 tag=sm_vit"])
        self.start()
        self.until(lambda: self.status().get("running") and len(self.status().get("waiting") or []) == 2)
        st = self.status()
        self.assertEqual(len(st["running"]), 1)
        self.assertEqual({k: st["running"][0]["est"][k] for k in ("vram", "src", "ram", "ram_src")}, {"vram": 24.0, "src": "提示值", "ram": 12.0, "ram_src": "提示值"})
        self.assertIn("没有可用显存够 24 GiB 的卡（提示值", st["waiting"][0]["why"])

    def test_history_estimate_overrides_hint(self):
        # 同类任务（去掉种子编号同名）历史峰值 37 GiB：提示只写 1 GiB 也按 37×1.1 估；超过这张 40 GiB 卡就按整卡算，卡空着照放，
        # 记账照估计值，跑着时这张卡不再放别的
        h = self.d / "home" / "hosts" / "t"
        h.mkdir(parents=True)
        (h / "usage.jsonl").write_text(json.dumps({"name": "x_s0", "project": "a", "rc": "0", "min": 30, "gpus": ["GPU-aaa"],
                                                   "ram_peak": 1.0, "vram_peak": 38000}) + "\n")
        self.queue("a", [f"x_s1|{self.gate()}   # vram=1"])
        self.start()
        self.until(lambda: self.status().get("running"))
        self.queue("b", ["small|true   # vram=1"])
        self.until(lambda: self.status().get("waiting"))
        st = self.status()
        self.assertEqual([j["name"] for j in st["running"]], ["x_s1"])
        self.assertIn("没有可用显存够 1 GiB 的卡", st["waiting"][0]["why"])
        self.assertEqual(st["room"]["gpus"], {"GPU-aaa": 0.0})

    def test_cuda_oom_raises_next_estimate(self):
        # #62：清单任务打印 CUDA OOM 退出 1：用量行记 oom、放行时的估计；删 .failed 重排后按估计 ×2 = 24 GiB 等着，不再放进 hog 旁边原来的空位
        # （40000 MB 的卡，hog 记 15 GiB，剩 24.1 GiB < 24+1）；hog 跑完后放行，再 OOM 一次，记的估计是 24。hog 停在闸门上，看完等着的再放行
        qa = self.queue("a", [f"hog|{self.gate()}   # vram=15"])
        self.start()
        self.until(lambda: self.status().get("running"))
        qb = self.queue("b", ["x_s0|echo 'torch.OutOfMemoryError: CUDA out of memory. Tried to allocate 2 GiB'; exit 1   # vram=12 tag=t"])
        # 收尾先写 .failed、后写用量行：等用量行（#185），不以 .failed 为准
        def x_rows():
            return [r for r in self.usage() if r["name"] == "x_s0"]
        self.until(x_rows)
        row = x_rows()[-1]
        self.assertEqual((row["oom"], row["est"]["vram"], row["est"]["src"]), ("vram", 12.0, "提示值"))
        self.assertIn("CUDA 显存不够（OOM），同类下次估计抬高", (qb / "state" / "queue.log").read_text())
        (qb / "state" / "x_s0.failed").unlink()
        self.until(lambda: any(w["name"] == "x_s0" for w in self.status().get("waiting") or []))
        w = next(w for w in self.status()["waiting"] if w["name"] == "x_s0")
        self.assertIn("没有可用显存够 24 GiB 的卡（同 tag 同名 上次 OOM：放行时估 12.0 GiB ×2", w["why"])
        self.assertTrue(any(j["name"] == "hog" for j in self.status()["running"]))
        self.release()
        self.until(lambda: len(x_rows()) == 2 and (qa / "state" / "hog.done").exists(), timeout=30)
        self.assertEqual([r["est"]["vram"] for r in x_rows()], [12.0, 24.0])

    def fit_case(self, gpus, peak_mb):
        """卡的状态为 gpus（LABMON_GPUS），同类任务历史显存峰值 peak_mb；一个任务占着卡在跑，问 x_s1 要不要开车道并行。"""
        h = self.d / "home" / "hosts" / "t"
        h.mkdir(parents=True)
        (h / "usage.jsonl").write_text(json.dumps({"name": "x_s0", "project": "a", "rc": "0", "min": 30, "gpus": ["GPU-aaa"],
                                                   "ram_peak": 1.0, "vram_peak": peak_mb, "gpu_util": 60, "with_gpu": []}) + "\n")
        self.env["LABMON_GPUS"] = gpus
        parts = gpus.split(":")
        used_mb = int(parts[2]) - int(parts[1])
        if used_mb > 0:
            self.env["LABMON_GPU_APPS"] = f"9999:{used_mb}:{parts[0]}"
        self.queue("a", ["r_s0|sleep 30   # vram=1"])
        self.start()
        self.until(lambda: self.status().get("running") and len((self.status().get("util10") or {})) == 1)
        r = self.w("fit", "x_s1")
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip().splitlines()[-1]

    def test_fit_vram_short(self):
        # 要 32.2+1 GiB，卡只空 29.3 GiB：不开车道
        self.assertIn("没有可用显存够 32 GiB 的卡", self.fit_case("GPU-aaa:30000:48000:30", 30000))

    def test_fit_card_full_not_blocked(self):
        # 显存够、卡的利用率已到 95%：利用率是“有核函数在跑”的时间占比，到 100% 不等于算满，不据此劝阻（#67）；写同类在这张卡上并行 2 条时约要多久
        line = self.fit_case("GPU-aaa:40000:48000:95", 30000)
        self.assertIn("可以开车道并行", line)
        self.assertIn("同卡 2 条时约要 30 分钟（同类近 1 次实际用时）", line)
        self.assertIn("单跑时利用率约 60%", line)                             # 同类单跑时的利用率照写，只是不据此劝阻
        with open(self.d / "home" / "hosts" / "t" / "usage.jsonl", "a") as f:   # 别的型号上跑的同类不算（#86：与 worker 同口径）
            f.write(json.dumps({"name": "x_s2", "project": "a", "rc": "0", "min": 90, "gpus": ["GPU-aaa"], "gpu": "A100",
                                "ram_peak": 1.0, "vram_peak": 30000, "gpu_util": 60, "with_gpu": []}) + "\n")
        self.assertIn("同卡 2 条时约要 30 分钟（同类近 1 次实际用时）", self.w("fit", "x_s1").stdout)

    def test_tag_limit(self):
        self.assertIn("heavy=1", self.w("limit", "heavy=1").stdout)
        a = self.queue("a", [f"a1|{self.gate()}   # gpus=0 tag=heavy"])
        b = self.queue("b", ["b1|true   # gpus=0 tag=heavy"])
        self.start()
        self.until(lambda: "tag heavy" in json.dumps(self.status().get("waiting", []), ensure_ascii=False))
        self.release()
        self.until(lambda: (b / "state" / "b1.done").exists())
        self.assertTrue((a / "state" / "a1.done").exists())

    def test_slot_grant_and_release(self):
        self.start()
        out = self.d / "out"
        env = {k: v for k, v in self.env.items() if k not in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS")}
        env["MKL_NUM_THREADS"] = "5"                            # 申请方自己设了的不盖，没设的缺省同 LABMON_CPUS（#38）
        r = subprocess.run([sys.executable, str(WORKER), "slot", "--host", "t", "--project", "demo-b", "--name", "u1", "--vram", "1", "--cpus", "2",
                            "--", "bash", "-c", f"echo $CUDA_VISIBLE_DEVICES $LABMON_CPUS $OMP_NUM_THREADS $MKL_NUM_THREADS $OPENBLAS_NUM_THREADS > {out}; exit 7"],
                           env=env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 7)                       # exec 原命令：退出码原样返回
        self.assertEqual(out.read_text().strip(), "GPU-aaa 2 2 5 2")
        usage = self.d / "home" / "hosts" / "t" / "usage.jsonl"
        self.until(lambda: usage.exists() and '"kind": "slot"' in usage.read_text())
        self.assertEqual(list((self.d / "slots").iterdir()), [])  # 交换文件清掉

    def test_slot_waits_without_worker(self):
        r = subprocess.run([sys.executable, str(WORKER), "slot", "--host", "t", "--project", "demo-b", "--name", "u1", "--timeout", "2",
                            "--", "true"], env=self.env, capture_output=True, text=True, timeout=30)
        self.assertEqual(r.returncode, 75)
        self.assertIn("worker 不在", r.stderr)

    def test_pause_now_requeues_and_resume_reruns(self):
        a = self.queue("a", ["long|sleep 30"], "", "--stop", "term", "--project", "p1")
        self.start()
        self.until(lambda: (a / "state" / "current").exists())
        self.assertIn("暂停 p1", self.w("override", "add", "pause", "p1", "--now").stdout)
        self.until(lambda: "暂停中" in json.dumps(self.status().get("waiting", []), ensure_ascii=False))
        self.assertFalse((a / "state" / "long.failed").exists())   # 停下的重新排队，不记失败
        self.assertIn("停下 long（暂停", (a / "state" / "queue.log").read_text())
        self.w("override", "rm", "pause", "p1")
        self.until(lambda: (a / "state" / "current").exists())
        ev = (self.d / "home" / "hosts" / "t" / "events.jsonl").read_text()
        for k in ("临时指令：暂停 p1", "暂停：按 term 停下 long", "撤销临时指令"):
            self.assertIn(k, ev)
        ov = [json.loads(l) for l in ev.splitlines() if '"override"' in l]   # 结构化字段：时间线按它画暂停区间
        self.assertEqual([(e["act"], e["okind"], e["target"]) for e in ov], [("add", "pause", "p1"), ("rm", "pause", "p1")])


    def test_override_once_and_global_listing(self):
        # #96：命令行 override add … --once 只写这台的“只停一次”、不记指令事件（暂停由看板记全局的那条）；
        # 列出生效中的指令时带上看板写来的项目级暂停、优先，不列 once
        sd = self.d / "home" / "hosts" / "t"
        sd.mkdir(parents=True, exist_ok=True)
        (sd / "sched.json").write_text(json.dumps({"pause": {"p2": None}}))
        self.w("override", "add", "pause", "p1")                                   # 这台单独下的暂停：全局的 pause --now 不替掉它（Codex 审查）
        self.assertIn("下一轮按停法停下 p1", self.w("override", "add", "pause", "p1", "--now", "--once").stdout)
        self.assertEqual([(o["target"], o.get("once")) for o in json.loads((sd / "overrides.json").read_text())], [("p1", None), ("p1", True)])
        self.assertEqual([json.loads(l)["act"] for l in (sd / "events.jsonl").read_text().splitlines()], ["add"])    # once 不记指令事件
        self.assertEqual(self.w("override", "ls").stdout.strip(), "生效中：暂停 p1，无期限；暂停 p2，无期限，所有主机")
        self.w("override", "rm", "pause", "p1")                                    # 撤这台的：once 一起撤
        self.assertEqual(json.loads((sd / "overrides.json").read_text()), [])

    def test_restop_applies_to_running(self):
        # 登记时是 boundary（等跑完）：重新登记 --stop term 后 pause --now，正在跑的也按新停法停下（以前沿用放行时的，停不下）
        a = self.queue("a", ["long|sleep 30"], "", "--project", "p1")
        self.start()
        self.until(lambda: (a / "state" / "current").exists())
        self.w("override", "add", "pause", "p1", "--now")
        ev = self.d / "home" / "hosts" / "t" / "events.jsonl"
        self.until(lambda: "按 boundary 等它跑完" in ev.read_text())
        self.assertEqual(self.w("add", str(a), "jobs/q.txt", "--stop", "term", "--project", "p1").returncode, 0)
        self.w("override", "add", "pause", "p1", "--now")
        self.until(lambda: "停下 long（暂停" in (a / "state" / "queue.log").read_text())
        self.assertFalse((a / "state" / "long.failed").exists())


class AdmissionUnitTest(UnitBase):
    """不起进程，直接核对内存记账、闸门、到期与“等了 30 分钟不再被越过”。"""

    def block(self, r):
        """挡住这个请求的临时指令的原因（override_hit 的第二项），没有为 None。"""
        return (self.w.override_hit(r) or (None, None))[1]

    def test_crash_logged(self):
        # 输出接的是 /dev/null：崩之前把出错位置记进 worker.log，主机页看得到
        def boom(*_):
            raise RuntimeError("坏了")
        self.w.tick, self.w.info = boom, {"mem": {}}
        with self.assertRaises(RuntimeError):
            self.w.run()
        log = Path(self.w.p.log).read_text()
        self.assertIn("worker 出错退出", log)
        self.assertIn("RuntimeError: 坏了", log)

    def test_memory_room_counts_estimate(self):
        self.w.info = {"mem": {"limit": 100.0, "used": 30.0, "anon": 30.0}}
        self.w.running["j"] = {"key": "j", "name": "j", "t0": time.time(), "gpus": [], "est": {"ram": 50.0, "vram": 0.0}, "use": {"ram": 10.0}}
        self.assertAlmostEqual(self.w.mem_room(), 80.0)          # labmon 全停时：100 − 其他 20
        self.assertAlmostEqual(self.m.ram_free(self.w.snapshot({})), 30.0)   # 再扣记账 50
        why, res = self.place(self.req(ram=25.0))
        self.assertTrue(res)
        self.assertIn("内存不够", why)
        self.w.gate = True
        self.w.info["mem"]["anon"] = 95.0
        self.assertIn("内存闸门", self.place(self.req())[0])

    def test_snapshot_measured_vram_not_added_back_twice(self):
        # #582：sample 量到任务在卡上占 10 GiB，停保活之后 query_gpus 之前它的训练进程退出了：查到的空闲里已含这 10 GiB，
        # 快照再把实测加回一遍，空闲就多算一整份（现场账面超出约 10 GiB、多放了一行）。加回的不超过此刻卡上真有的
        os.makedirs(self.m.SLOTS, exist_ok=True)
        gone = self.cards(40000.0)                                             # 查空闲时进程已退出：整卡空着
        self.w.info["mem"] = {"limit": 100.0, "used": 5.0, "anon": 5.0}
        self.w.running["j"] = {"key": "j", "name": "j", "t0": time.time(), "gpus": ["GPU-a"], "est": {"ram": 1.0, "vram": 10.0},
                               "use": {"vram": 10240.0, "vram_peak": 10240.0, "vram_by": {"GPU-a": 10240.0}}}
        self.assertAlmostEqual(self.m.card_free(self.w.snapshot({}, gone))["GPU-a"], 40000.0 - 10240.0)
        on = [(0, "GPU-a", 40000.0 - 10240.0)]                                 # 进程还在卡上：空闲扣了它，加回再按记账扣，结果相同
        self.assertAlmostEqual(self.m.card_free(self.w.snapshot({}, on))["GPU-a"], 40000.0 - 10240.0)
        self.assertIn("没有可用显存够 29 GiB", self.place(self.req(ngpu=1, vram=29.0), gone)[0])   # 29 + 1 GiB 放不下：不按多算的空闲超放

    def test_page_cache_not_others_memory(self):
        # 读数据留下的页缓存很多（工作集 100 / 122，收不回的只有 10）：不算 labmon 之外的内存，90 GiB 的任务照放；内存闸门也不关
        os.makedirs(self.m.SLOTS, exist_ok=True)
        self.w.info = {"mem": {"limit": 122.0, "used": 100.0, "anon": 10.0}}
        self.assertAlmostEqual(self.w.mem_room(), 112.0)
        self.assertIsNone(self.place(self.req(ram=90.0)))
        self.w.mem_events(self.w.info["mem"])
        self.assertFalse(self.w.gate)
        self.w.mem_events({"limit": 122.0, "used": 121.0, "anon": 115.0})
        self.assertTrue(self.w.gate)
        self.assertIn("收不回的内存 115.0 / 122.0 GiB", self.events("gate")[-1]["msg"])

    def test_failcnt_page_cache_suppressed_and_high_pressure_throttled(self):
        # 1) 纯文件页缓存回收（高 used、低 anon < GATE、无 oom_kill）：连续多轮 failcnt 增长不刷屏
        t = 1000.0
        self.w.mem_events({"limit": 122.0, "used": 118.0, "anon": 20.0, "failcnt": 100.0, "oom_kill": 0.0}, t)
        for i in range(1, 6):
            self.w.mem_events({"limit": 122.0, "used": 122.0, "anon": 25.0, "failcnt": 100.0 + i * 50.0, "oom_kill": 0.0}, t + i * 10)
        self.assertEqual(self.events("failcnt"), [])
        self.assertFalse(self.w.gate)

        # 2) 真实内存高压（anon / limit >= GATE）：首次立即记一条，窗内继续增长折叠累计，满 FAILCNT_WIN_S 记一条摘要
        t0 = t + 100.0
        self.w.mem_events({"limit": 122.0, "used": 122.0, "anon": 112.0, "failcnt": 360.0, "oom_kill": 0.0}, t0)
        evs = self.events("failcnt")
        self.assertEqual(len(evs), 1)
        self.assertIn("容器内存撞上限 10 次（累计 360", evs[0]["msg"])
        # 窗内多轮高压增长 + 穿插一轮低 anon 页缓存回收（不计入高压折叠）
        self.w.mem_events({"limit": 122.0, "used": 122.0, "anon": 114.0, "failcnt": 375.0, "oom_kill": 0.0}, t0 + 30)
        self.w.mem_events({"limit": 122.0, "used": 122.0, "anon": 118.0, "failcnt": 395.0, "oom_kill": 0.0}, t0 + 60)
        self.w.mem_events({"limit": 122.0, "used": 122.0, "anon": 30.0, "failcnt": 450.0, "oom_kill": 0.0}, t0 + 120)
        self.assertEqual(len(self.events("failcnt")), 1)
        # 满 FAILCNT_WIN_S 后输出一条带累计增量（15 + 20 = 35）与高压峰值（118.0）的摘要
        self.w.mem_events({"limit": 122.0, "used": 120.0, "anon": 30.0, "failcnt": 450.0, "oom_kill": 0.0}, t0 + self.m.FAILCNT_WIN_S)
        evs = self.events("failcnt")
        self.assertEqual(len(evs), 2)
        self.assertIn("近 5 分钟容器内存撞上限 35 次（累计 395；高压峰值 118.0 / 122.0 GiB）", evs[1]["msg"])

        # 3) 过了很久（无积压）再次高压：立即按单次事件记，不误写“近 N 分钟”
        t1 = t0 + self.m.FAILCNT_WIN_S + 3600.0
        self.w.mem_events({"limit": 122.0, "used": 122.0, "anon": 111.0, "failcnt": 455.0, "oom_kill": 0.0}, t1)
        evs = self.events("failcnt")
        self.assertEqual(len(evs), 3)
        self.assertTrue(evs[2]["msg"].startswith("容器内存撞上限 5 次（累计 455"))

    def test_failcnt_oom_kill_emits_immediately(self):
        # 发生 oom_kill 递增时立即记录（即使仍在时间窗内或 anon 已回落），并合并窗内挂起的高压 failcnt 增量
        t0 = 2000.0
        self.w.mem_events({"limit": 122.0, "used": 120.0, "anon": 110.0, "failcnt": 10.0, "oom_kill": 0.0}, t0)
        # 首次高压立即记一条
        self.w.mem_events({"limit": 122.0, "used": 122.0, "anon": 112.0, "failcnt": 15.0, "oom_kill": 0.0}, t0 + 10)
        self.assertEqual(len(self.events("failcnt")), 1)
        # 窗内继续高压，折叠进 pend（+7）
        self.w.mem_events({"limit": 122.0, "used": 122.0, "anon": 115.0, "failcnt": 22.0, "oom_kill": 0.0}, t0 + 20)
        self.assertEqual(len(self.events("failcnt")), 1)
        # 窗内发生 oom_kill（哪怕此时 anon 因进程被杀已回落到低水位）：立即记一条并合并 pend + 本次增量（7 + 3 = 10）
        self.w.mem_events({"limit": 122.0, "used": 80.0, "anon": 40.0, "failcnt": 25.0, "oom_kill": 1.0}, t0 + 30)
        evs = self.events("failcnt")
        self.assertEqual(len(evs), 2)
        self.assertIn("撞上限 10 次并触发 OOM 杀进程 1 次（累计撞上限 25、OOM 1", evs[1]["msg"])
        # cgroup v2 仅 oom_kill 增加、无 failcnt（None）时也立即记录
        self.w.mem_events({"limit": 122.0, "used": 90.0, "anon": 50.0, "failcnt": None, "oom_kill": 2.0}, t0 + 40)
        evs = self.events("failcnt")
        self.assertEqual(len(evs), 3)
        self.assertIn("触发 OOM 杀进程 1 次（累计 OOM 2", evs[2]["msg"])

    def test_cpu_wait_alert_after_10_min(self):
        # 请求一直因记账被挡、实际空着的却够（cpu_est）：满 10 分钟（CPU_ALERT_S）才在等待项写 cpu_wait（秒）；腾出 CPU 放下了、换了原因就清掉、重新计时。
        # 核真被我们自己的任务用着（cpu）是正常排队：不计时、不告警（#65）
        os.makedirs(self.m.SLOTS, exist_ok=True)
        self.w.info = {"mem": {"limit": 100.0, "used": 5.0, "anon": 5.0}, "cpu_quota": 4.5}
        self.w.running["j"] = {"key": "j", "name": "j", "t0": time.time(), "gpus": [], "est": {"ram": 1.0, "vram": 0.0, "cpus": 4}, "use": {"cores": 4.0}}

        def tick(r):
            out = self.place(r)
            w = [dict(r, why=out[0])] if out else []
            self.w.note_waits(w, [r], self.hosts.now())
            return w[0]["cpu_wait"] if w else "放了"
        r = self.req(key="k", name="u", cpus=1)
        self.assertEqual(self.place(r), ("CPU 不够：要 1 核（提示值），按记账只剩 0.0 核（配额 4：在跑 1 个记 4 核）", True))
        self.assertEqual(r["code"], "cpu")
        self.assertIsNone(tick(r))
        self.hosts.advance(self.m.CPU_ALERT_S)
        self.assertIsNone(tick(r))                                                   # 核真被用着：满 10 分钟也不告警
        self.assertEqual(self.w.cpu_block, {})
        self.w.running["j"]["use"] = {"cores": 0.5}                                 # 记 4 核、实测 0.5：实际空着的够，是记账挡住的
        self.assertEqual(self.place(r), ("CPU 不够：要 1 核（提示值），按记账只剩 0.0 核（配额 4：在跑 1 个记 4 核，其中 1 个记账比实测多（实测共 0.5 核））；"
                                         "实际空着的够，是在跑的记账比实测多，开跑满 3 分钟后按实测回收", True))
        self.assertEqual(r["code"], "cpu_est")
        self.assertIsNone(tick(r))
        self.hosts.advance(self.m.CPU_ALERT_S - 1)
        self.assertIsNone(tick(r))
        self.hosts.advance(1)
        self.assertEqual(tick(r), self.m.CPU_ALERT_S)
        big = self.req(key="k", name="u", cpus=9)                                   # 要的比配额还多：放不下（nofit_cpu）也算因 CPU 被挡，接着计时
        self.assertEqual(self.place(big)[1], False)
        self.assertEqual((big["code"], tick(big)), ("nofit_cpu", self.m.CPU_ALERT_S))
        self.w.running["j"]["est"]["cpus"] = 1                                      # 腾出 CPU：这一个放下了，计时清掉
        self.w.running["j"]["use"] = {}
        self.assertEqual(tick(self.req(key="k", name="u", cpus=1)), "放了")
        self.assertEqual(self.w.cpu_block, {})

    def test_cpu_acct_reclaimed_after_warmup(self):
        # #65（27-15151，11-09 13:10–13:56）：同 tag 估计 2 核（开头加载阶段的 1 分钟峰值）、整段只用 1 核的任务一直按 2 核记，
        # 配额 7、给对方留 1、在跑 4 个（1+1+2+2）只剩 0，要 2 核的等了半小时。开跑满 CPU_WARM_S 后按近 CPU_WARM_S 的窗口核数记，腾出 2 核放得下
        os.makedirs(self.m.SLOTS, exist_ok=True)
        now = self.hosts.now()
        self.w.info = {"mem": {"limit": 100.0, "used": 5.0, "anon": 5.0}, "cpu_quota": 6.0}
        warm = self.m.CPU_WARM_S

        def job(k, cpus, pk0):
            use = {"cores": 1.0, "t": now, "pk0": pk0, "pks": [[now - 120, 1.4], [now - 60, 1.0], [now, 1.0]]}
            self.w.running[k] = {"key": k, "name": k, "t0": pk0, "gpus": [], "est": {"ram": 1.0, "vram": 0.0, "cpus": cpus}, "use": use}
        for k in ("a", "b"):
            job(k, 1, now - 3 * warm)
        for k in ("c", "d"):
            job(k, 2, now - warm + 60)                                         # 才跑了 9 分钟：还按估计 2 核记
        self.assertEqual([self.w.acct(self.w.running[k])["cpu"] for k in "abcd"], [1.0, 1.0, 2.0, 2.0])
        r = self.req(key="k", name="u", cpus=2)
        self.assertEqual(self.place(r), ("CPU 不够：要 2 核（提示值），按记账只剩 0.0 核（配额 6：在跑 4 个记 6 核，其中 2 个记账比实测多（实测共 2.0 核））；"
                                         "实际空着的够，是在跑的记账比实测多，开跑满 3 分钟后按实测回收", True))
        self.assertEqual(r["code"], "cpu_est")
        for k in ("c", "d"):
            self.w.running[k]["use"]["pk0"] = now - warm                       # 满 3 分钟：按近 3 分钟窗口核数的最大值 1.4 记
        self.assertEqual([self.w.acct(self.w.running[k])["cpu"] for k in "abcd"], [1.0, 1.0, 1.4, 1.4])
        self.assertIsNone(self.place(self.req(key="k2", name="u2", cpus=1)))  # 6 − 4.8 = 1.2 核：要 1 核的放得下
        c = self.w.running["c"]
        c["use"]["cores"] = 0.3                                                # #86：已回收、此刻在两次冒尖之间：记账就是近期实测的峰值
        r = self.req(key="k", name="u", cpus=1)                                # 刚放的 u2 记 1 核：只剩 0.2
        self.assertEqual(self.place(r), ("CPU 不够：要 1 核（提示值），按记账只剩 0.2 核（配额 6：在跑 5 个记 5.8 核）", True))
        self.assertEqual(r["code"], "cpu")                                     # 核真会被用到：正常排队，不算“记账比实测多”、不告警
        # #292：开头加载高核留在近 3 分钟子窗内时不贸然回收，滑出 3 分钟子窗后平滑回落；突增当轮立即跟进不欠记账
        c["est"]["cpus"] = 6
        c["use"].update(t=now, pk0=now - warm, cores=1.0, cores_peak=5.5,
                        pks=[[now - 120, 5.5], [now - 60, 1.0], [now, 1.0]])
        self.assertEqual(self.w.acct(c)["cpu"], 5.5)                           # 加载尖峰仍在近 3 分钟窗内：保持 5.5
        c["use"].update(t=now + 60, pks=[[now - 120, 5.5], [now - 60, 1.0], [now, 1.0], [now + 60, 1.0]])
        self.assertEqual(self.w.acct(c)["cpu"], 1.0)                           # 滑出 3 分钟子窗：平滑回落到 1.0（旧窗仍保留供 cpu_fit）
        c["use"]["cores"] = 4.5                                                # 后段突增：当轮立即跟进到 4.5，不欠记账
        self.assertEqual(self.w.acct(c)["cpu"], 4.5)
        # cpu_fit 仍守 10 分钟（CPU_FIT_WARM_S）观察窗，不因回收提速到 3 分钟提前误报
        c["use"].update(t=now, pk0=now - warm, cores=1.0, cores_peak=1.0, pks=[[now - 60, 1.0], [now, 1.0]])
        self.assertIsNone(self.m.cpu_fit(dict(c, gpus=["GPU-a"], est={"cpus": 6, "cpu_src": "提示值", "ram": 1.0, "vram": 1.0}), 6, {"GPU-a": 30}))
        c["est"]["cpus"] = 2
        c["use"].update(t=now, pk0=now - warm, cores=3.0, pks=[[now, 1.0]])    # 后段又冒尖：跟着实测涨回去
        self.assertEqual(self.w.acct(c)["cpu"], 3.0)
        c["use"].update(cores=0.2, pks=[[now, 0.2]])                           # 几乎不用：不低于 1 核
        self.assertEqual(self.w.acct(c)["cpu"], 1.0)
        c["use"]["pks"] = [[now, 5.0]]                                         # 窗口核数比给的还多：不超过开跑时给的核数（此刻实测另算）
        self.assertEqual(self.w.acct(c)["cpu"], 2.0)
        c["est"]["cpus"] = 0                                                   # cpus=0：不记账，回收后仍是 0
        self.assertEqual(self.w.acct(c)["cpu"], 0.2)
        c["est"]["cpus"], c["use"] = 2, {"cores": 1.0, "t": now}               # 接管旧 worker 的、还没量过窗口核数：按估计记
        self.assertEqual(self.w.acct(c)["cpu"], 2.0)

    def test_cpu_reason_flips_logged_once(self):
        # labmon 之外的占用在抖：原因在“按记账只剩”与“labmon 之外…占”之间来回换，都算因 CPU 被挡的一类，只记一条等待事件，计时连着算
        os.makedirs(self.m.SLOTS, exist_ok=True)
        self.w.info = {"mem": {"limit": 100.0, "used": 5.0, "anon": 5.0}, "cpu_quota": 8.0}
        self.w.running["j"] = {"key": "j", "name": "j", "t0": time.time(), "gpus": [], "est": {"ram": 1.0, "vram": 0.0, "cpus": 4}, "use": {"cores": 0.5}}
        self.w.cpu_n = 2
        codes = []
        for other in (0.0, 4.0, 0.0, 4.0):
            self.w.other["cpu"] = other
            r = self.req(key="k", name="u", cpus=5)
            why, _ = self.place(r)
            codes.append(r["code"])
            self.w.note_waits([dict(r, why=why)], [r], self.hosts.now())
            self.hosts.advance(60)
        self.assertEqual(codes, ["cpu_est", "cpu_other", "cpu_est", "cpu_other"])
        self.assertEqual(len(self.events("wait")), 1)
        self.assertAlmostEqual(self.w.cpu_block["k"][1], self.hosts.now() - 240, delta=1)

    def test_fit_cpu_short(self):
        # labmon worker fit 也按 CPU 记账判断，与 place 同一口径：同类峰值 2 核 ×1.1 → 2 核，在跑的记 2 核、只剩 1.5 核：不开车道；
        # 同类峰值 9 核 ×1.1 → 10 核，超过全停时能给的 3.5 核按 3 核算（原因里写明估计与封顶），也不开；只剩的够封顶后的核数就开
        import contextlib
        import io
        now = self.hosts.now()
        self.hosts.usage("t", [usage_row("x_s0", "a", now - 3600, now - 1800, ram_peak=1.0, vram_peak=1000.0, cores_peak=2.0),
                               usage_row("y_s0", "a", now - 3600, now - 1800, ram_peak=1.0, vram_peak=1000.0, cores_peak=9.0)])
        room = {"ram": 50.0, "margin": 8.0, "gpus": {"GPU-a": 40000.0}, "cpu": 1.5, "cpu_cap": 4}
        info = {"gpus": [{"i": 0, "uuid": "GPU-a", "free": 40000.0}], "mem": {}, "disk": [], "started": now - 3600}
        self.hosts.status("t", info=info, room=room, running=[running_job("r", "b", acct={"ram": 1.0, "vram": 0, "cpu": 2.0})])

        def fit(*names):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(self.m.fit(self.w.p, list(names), "a"), 0)
            return out.getvalue()
        self.assertIn("x_s1：CPU 不够：要 2 核（同名 近 1 次峰值 ×1.1），按记账只剩 1.5 核（配额 4：在跑 1 个记 2 核；labmon 之外占 0.5） → 排在已有车道后面", fit("x_s1"))
        self.assertIn("y_s1：CPU 不够：要 3 核（同名 近 1 次峰值 ×1.1；估计 10 核，封顶为 3 核（labmon 全停时能给的）），按记账只剩 1.5 核（配额 4：在跑 1 个记 2 核；", fit("y_s1"))
        # #86：核被谁记着与真放行同一个 cpu_held；在跑的还没回收、此刻只用 0.5 核，加回去就够：句尾同真放行写会回收
        self.hosts.status("t", info=info, room=room, running=[running_job("r", "b", acct={"ram": 1.0, "vram": 0, "cpu": 2.0}, use={"cores": 0.5, "t": now})])
        self.assertIn("其中 1 个记账比实测多（实测共 0.5 核）；labmon 之外占 0.5）；实际空着的够，是在跑的记账比实测多，开跑满 3 分钟后按实测回收 → 排在已有车道后面", fit("x_s1"))
        self.hosts.status("t", info=info, room=dict(room, cpu=3.5), running=[])
        self.assertIn("y_s1：可以开车道并行", fit("y_s1"))
        # #112：fit 与 worker status 每台都写配额与已记的核（cpu_line），status 的运行行写这个任务记几核
        info = dict(info, cpu_quota=4.0, nproc=64)
        self.hosts.status("t", info=info, room=room, running=[running_job("r", "b", acct={"ram": 1.0, "vram": 0, "cpu": 2.0})])
        line = "CPU：配额 4 核（为 GPU 保底留 1 核，纯 CPU 上限 3 核），nproc 报的 64 是宿主机的核数；labmon 在跑 1 个任务记 2 核，labmon 之外占 0.5 核，还能给新任务 1.5 核（纯 CPU 最多 0.5 核）"
        self.assertIn("\n" + line + "\n", fit("x_s1"))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.m.main(["ls", "--host", "t"]), 0)
        self.assertIn("\n  " + line + "\n", out.getvalue())
        self.assertIn("  运行 jobs/q.txt：r（PID 1，", out.getvalue())
        self.assertIn("GPU 无，CPU 记 2 核）", out.getvalue())

    def fit_out(self, names, project=None, host="t"):
        """在主机 host 上跑 labmon worker fit（状态由 fit_status 写好），返回各任务那一行 {任务: 句子}。"""
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.m.fit(self.m.Paths(host), list(names), project), 0)
        return {ln.split("：", 1)[0]: ln.split("：", 1)[1] for ln in out.getvalue().splitlines() if not ln.startswith(("卡 ", "CPU：", "容器 CPU 在限流"))}

    def fit_status(self, host="t", cpu=6.0):
        """一张 44 GiB 空闲的卡、内存与 CPU 都够（cpu 为还能给的核数），卡上有一个任务在跑。"""
        now = self.hosts.now()
        room = {"ram": 50.0, "margin": 8.0, "gpus": {"GPU-a": 45000.0}, "cpu": cpu, "cpu_cap": 8}
        info = {"gpus": [{"i": 0, "uuid": "GPU-a", "free": 45000.0}], "mem": {}, "disk": [], "started": now - 3600}
        self.hosts.status(host, info=info, room=room, running=[running_job("sm1_psm5_pattern", "bp", gpus=["GPU-a"])])

    def test_fit_reads_list_row(self):
        # #43：fit 按清单行估，与真放行同一口径。名字各不相同、写了同一个 tag 的任务按“同 tag”找到历史（历史那行在别的目录、别的清单，
        # 只能靠 tag 认出）；没写 tag、和跑过的在同一条清单的按“同队列”；清单的 cpus= 照算；不写 --project 也从登记取项目
        now = self.hosts.now()
        self.hosts.usage("t", [usage_row("sm1_psm5_honest", "bp", now - 3600, now - 3300, root="/elsewhere", queue="jobs/old.txt", tag="sm_train",
                                         ram_peak=3.0, vram_peak=1500.0, gpu_util=9, cores_peak=1.0),
                               usage_row("sm1_prep", "bp", now - 3300, now - 3000, root=str(self.d / "s1"), queue="jobs/q.txt",
                                         ram_peak=2.0, vram_peak=800.0, cores_peak=1.0)])
        self.hosts.queues({"s1": ["sm1_prep|true", "sm1_psm5_noise|true   # tag=sm_train", "sm1_class_honest|true   # tag=sm_train cpus=7",
                                  "sm1_plot|true"]}, project="bp")
        self.hosts.register("t", "s1", "bp")
        self.fit_status()
        out = self.fit_out(["sm1_psm5_noise", "sm1_plot", "sm1_class_honest"])
        self.assertIn("可以开车道并行", out["sm1_psm5_noise"])
        self.assertIn("同 tag 近 1 次峰值 ×1.1", out["sm1_psm5_noise"])
        self.assertIn("单跑时利用率约 9%", out["sm1_psm5_noise"])
        self.assertIn("清单：t 上 s1/jobs/q.txt", out["sm1_psm5_noise"])
        self.assertIn("同队列 近 1 次峰值 ×1.1", out["sm1_plot"])
        self.assertIn("CPU 不够：要 7 核（提示值）", out["sm1_class_honest"])

    def test_fit_hint_with_only_queue_history(self):
        # #61：同一条清单里只有别的 tag 的历史，这一行写了提示值：按提示值估、没有实测，不开新车道（以前按同队列判“可以开车道”，现场并行 OOM）；
        # 不用卡的看内存的来源；写了 tag、没写提示值的照旧按同队列
        now = self.hosts.now()
        self.hosts.usage("t", [usage_row("sm9_r18", "bp", now - 3600, now - 3300, root=str(self.d / "s4"), tag="sm_train", gpus=["GPU-a"],
                                         ram_peak=1.0, vram_peak=6000.0, cores_peak=1.0)])
        self.hosts.queues({"s4": ["vit_a|true   # vram=24 ram=12 tag=sm_vit", "agg_a|true   # gpus=0 ram=4 tag=sm_agg", "vit_b|true   # tag=sm_vit2"]}, project="bp")
        self.hosts.register("t", "s4", "bp")
        self.fit_status()
        out = self.fit_out(["vit_a", "agg_a", "vit_b"])
        self.assertIn("没有同 tag、同名任务的实测，清单写了 vram=24，还没有实测（同一条清单里别的任务的历史不用） → 不开新车道", out["vit_a"])
        self.assertIn("清单写了 ram=4，还没有实测", out["agg_a"])
        self.assertIn("不开新车道", out["agg_a"])
        self.assertIn("可以开车道并行", out["vit_b"])
        self.assertIn("同队列 近 1 次峰值 ×1.1", out["vit_b"])

    def test_fit_after_oom(self):
        # #62：写了 vram= 的行 OOM 过：来源是 OOM 下限，按历史处理（不再是“只有提示值、不开新车道”），句中写出来源；
        # 不用卡的内存 OOM 后翻倍超过全停时能给的减余量：按整份算（ram_need），没有别的记账时照开
        now = self.hosts.now()
        self.hosts.usage("t", [usage_row("vit_a", "bp", now - 600, now - 540, tag="sm_vit", rc="1", oom="vram", gpus=["GPU-a"], est={"vram": 8.0, "ram": 1.0}),
                               usage_row("agg_a", "bp", now - 600, now - 540, tag="sm_agg", rc="137", oom="ram", est={"vram": 0.0, "ram": 30.0}, ram_peak=29.0)])
        self.hosts.queues({"s5": ["vit_a|true   # vram=8 tag=sm_vit", "agg_a|true   # gpus=0 ram=4 tag=sm_agg"]}, project="bp")
        self.hosts.register("t", "s5", "bp")
        self.fit_status()
        out = self.fit_out(["vit_a", "agg_a"])
        self.assertIn("可以开车道并行：卡 0 可用 43.9 GiB，要 17.0 GiB（同 tag 同名 上次 OOM：放行时估 8.0 GiB ×2，含另留的 1 GiB）", out["vit_a"])
        self.assertIn("可以开车道并行：不用 GPU，内存要 42 GiB（同 tag 同名 上次 OOM：放行时估 30.0 GiB ×2；估计 60.0 GiB，封顶为 42.0 GiB（labmon 全停时能给的减去余量））",
                      out["agg_a"])

    def test_fit_list_row_on_other_host(self):
        # 清单登记在别的主机上（排程前逐台查放不放得下）也找得到，写明用的是哪台的；同名的行本机有就用本机的（本机优先），
        # 写了 --project 的只认这个项目的清单
        now = self.hosts.now()
        self.hosts.usage("u", [usage_row("a_s0", "bp", now - 3600, now - 3300, tag="small", ram_peak=1.0, vram_peak=1000.0)])
        self.hosts.queues({"qu": ["b_new|true   # tag=small"]}, project="bp")
        self.hosts.queues({"qt": ["b_new|true   # tag=other"]}, project="zz")
        self.hosts.register("u", "qu", "bp")
        self.fit_status()
        self.assertIn("清单：u 上 qu/jobs/q.txt", self.fit_out(["b_new"])["b_new"])
        self.assertIn("同 tag", self.fit_out(["b_new"])["b_new"])
        self.hosts.register("t", "qt", "zz")
        line = self.fit_out(["b_new"])["b_new"]
        self.assertIn("清单：t 上 qt/jobs/q.txt", line)
        self.assertIn("没有同类任务的历史", line)
        self.assertNotIn("写同一个 tag=", line)          # 已经写了 tag 的不再劝它写 tag
        self.assertIn("清单：u 上 qu/jobs/q.txt", self.fit_out(["b_new"], "bp")["b_new"])

    def test_fit_without_list_row(self):
        # 清单里找不到的照旧按名字估，提示先追加到已登记的清单再问（不说按 tag 找过）；只有清单提示值、没有同类历史的不开车道，
        # 句子里写明（用卡的说 vram=，不用卡的说 ram=）；没写 tag 的劝它给同类写同一个 tag=；不用卡、有历史的不看显存
        now = self.hosts.now()
        self.hosts.usage("t", [usage_row("d_s0", "bp", now - 3600, now - 3300, ram_peak=2.0, vram_peak=0.0, cores_peak=1.0)])
        self.hosts.queues({"q": ["v_new|true   # vram=6", "c_new|true   # gpus=0 ram=2", "d_s1|true   # gpus=0"]}, project="bp")
        self.hosts.register("t", "q", "bp")
        self.fit_status()
        out = self.fit_out(["zz_new", "v_new", "c_new", "d_s1"], "bp")
        self.assertIn("没有同类任务的历史", out["zz_new"])
        self.assertIn("清单里没找到这一行，按名字估；先把它追加到已登记的清单（比如占着卡的那条末尾）再问", out["zz_new"])
        self.assertNotIn("tag", out["zz_new"])
        self.assertIn("清单写了 vram=6，还没有实测", out["v_new"])
        self.assertIn("不开新车道", out["v_new"])
        self.assertIn("写同一个 tag=", out["v_new"])
        self.assertIn("清单写了 ram=2，还没有实测", out["c_new"])
        self.assertIn("不开新车道", out["c_new"])
        self.assertIn("可以开车道并行：不用 GPU", out["d_s1"])

    def test_fit_same_name_in_two_lists(self):
        # 同一台的两条清单里有同名的行：按登记文件名的顺序取第一条（qb 先登记、qa 后登记，取 qa），写明用的哪条
        self.hosts.queues({"qb": ["dup|true   # tag=b"], "qa": ["dup|true   # tag=a"]}, project="bp")
        self.hosts.register("t", "qb", "bp")
        self.hosts.register("t", "qa", "bp")
        self.fit_status()
        self.assertIn("清单：t 上 qa/jobs/q.txt", self.fit_out(["dup"])["dup"])

    def fit_two_cards(self, host="t", util=None, running=None, room=None, **kw):
        """两张 44 GiB 空闲的卡（卡 0 上有一个任务在跑），内存与 CPU 都够；util 是各卡近 10 分钟利用率 {uuid: %}。"""
        now = self.hosts.now()
        room = dict({"ram": 50.0, "margin": 8.0, "gpus": {"GPU-a": 45000.0, "GPU-b": 45000.0}, "cpu": 6.0, "cpu_cap": 8}, **(room or {}))
        info = dict({"gpus": [{"i": 0, "uuid": "GPU-a", "free": 45000.0}, {"i": 1, "uuid": "GPU-b", "free": 45000.0}], "mem": {}, "disk": [],
                     "started": now - 3600}, **kw.pop("info", {}))
        self.hosts.status(host, info=info, room=room, util10=util or {},
                          running=running if running is not None else [running_job("r0", "bp", gpus=["GPU-a"])], **kw)

    def test_fit_nofit_not_queued_behind_lanes(self):
        # #94：一张卡的主机上问 gpus=2 的行：原因说卡数不够（与真放行同一句），结论是这台跑不了，不说“排在已有车道后面”
        self.hosts.queues({"g": ["two|true   # gpus=2 vram=2"]}, project="bp")
        self.hosts.register("t", "g", "bp")
        now = self.hosts.now()
        self.hosts.status("t", info={"gpus": [{"i": 0, "uuid": "GPU-a", "total": 46068.0, "free": 45000.0}], "mem": {}, "disk": [], "started": now - 3600},
                          room={"ram": 50.0, "margin": 8.0, "gpus": {"GPU-a": 45000.0}, "cpu": 6.0, "cpu_cap": 8},
                          running=[running_job("r0", "bp", gpus=["GPU-a"])])
        out = self.fit_out(["two"])["two"]
        self.assertIn("放不下：要 2 张 GPU，这台只检测到 1 张；换有足够卡数的主机或减少用卡数 → 这台跑不了", out)
        self.assertNotIn("排在已有车道后面", out)

    def test_fit_goes_through_place(self):
        # #37/#35 B：fit 的判断就是真放行的 place：tag 到上限、登记的 --gpus 限卡、对方超出预留的卡（状态 room.owner）都照挡；
        # 旧 fit 只看显存、内存、CPU 三段，这几种都会说“可以开车道”
        now = self.hosts.now()
        self.hosts.usage("t", [usage_row("x_s0", "bp", now - 3600, now - 1800, tag="tt", ram_peak=1.0, vram_peak=1000.0, cores_peak=1.0)])
        self.hosts.queues({"g": ["x_s1|true   # tag=tt"]}, project="bp")
        f = self.hosts.register("t", "g", "bp")
        self.fit_two_cards(limits={"tags": {"tt": 1}}, running=[running_job("x_s0", "bp", gpus=["GPU-a"], tag="tt")])
        self.assertIn("tag tt 已有 1 个在跑（上限 1） → 排在已有车道后面", self.fit_out(["x_s1"])["x_s1"])
        f.write_text(json.dumps(dict(json.loads(f.read_text()), gpus=[0])))         # 这条清单只用卡 0，卡 0 只剩 0.5 GiB
        self.fit_two_cards(room={"gpus": {"GPU-a": 500.0, "GPU-b": 45000.0}})
        self.assertIn("没有可用显存够 1 GiB 的卡", self.fit_out(["x_s1"])["x_s1"])
        f.write_text(json.dumps(dict(json.loads(f.read_text()), gpus=None)))
        self.fit_two_cards(room={"gpus": {"GPU-a": 500.0, "GPU-b": 45000.0}, "owner": ["GPU-b"]})
        self.assertIn("没有可用显存够 1 GiB 的卡", self.fit_out(["x_s1"])["x_s1"])
        self.fit_two_cards(room={"gpus": {"GPU-a": 500.0, "GPU-b": 45000.0}})
        self.assertIn("可以开车道并行：卡 1 可用 43.9 GiB", self.fit_out(["x_s1"])["x_s1"])

    def test_fit_cpu_bound_and_throttle(self):
        # #37：卡 0 近 10 分钟利用率 30%，上面在跑的 r0 近 10 分钟各窗口平均 1.0 核、给了 1 核（跑满）：不在卡 0 上开，说先给它加核；
        # 卡 1 空着照开。只有一张卡时不开；容器近 1 分钟 35% 的周期被限流：整台不开，说先减线程；利用率 ≥50% 的卡不判 CPU 受限
        now = self.hosts.now()
        self.hosts.usage("t", [usage_row("x_s0", "bp", now - 3600, now - 1800, ram_peak=1.0, vram_peak=1000.0, cores_peak=1.0)])
        self.hosts.queues({"c": ["x_s1|true", "x_s2|true"]}, project="bp")
        self.hosts.register("t", "c", "bp")
        use = {"t": now, "pk0": now - 700, "pks": [[now - 60 * i, 0.98] for i in range(10)], "cores": 1.0}
        r0 = running_job("r0", "bp", gpus=["GPU-a"], est={"cpus": 1, "ram": 1.0, "vram": 1.0}, use=use)
        self.fit_two_cards(util={"GPU-a": 30, "GPU-b": 0}, running=[r0])
        out = self.fit_out(["x_s1", "x_s2"])
        self.assertIn("可以开车道并行：卡 1", out["x_s1"])
        self.assertIn("可以开车道并行：卡 1", out["x_s2"])                  # 卡 1 上的不受卡 0 的 CPU 受限影响
        self.assertIn("r0 1.0/1 核", self.fit_lines()[0])                      # 卡的那行标出来
        self.fit_two_cards(util={"GPU-a": 30, "GPU-b": 0}, running=[r0], room={"gpus": {"GPU-a": 45000.0, "GPU-b": 500.0}})
        self.assertIn("卡 0 近 10 分钟利用率 30%，低是因为在跑的 r0（近 10 分钟平均 1.0 核，给了 1 核）跑满了给它的核 → 不在这张卡上开新车道："
                      "先给它那条车道加核（清单行 cpus=）；这台还能给 6 核", self.fit_out(["x_s1"])["x_s1"])
        self.fit_two_cards(util={"GPU-a": 80, "GPU-b": 0}, running=[r0])
        self.assertIn("可以开车道并行", self.fit_out(["x_s1", "x_s2"])["x_s2"])
        self.fit_two_cards(util={"GPU-a": 30}, running=[r0], info={"press": {"thr": 35.0}})
        self.assertIn("可以开车道并行", self.fit_out(["x_s1"])["x_s1"])          # 一轮的 thr 不算：门槛只在 thr_step，fit 读状态的 throttle（#39）
        self.fit_two_cards(util={"GPU-a": 30}, running=[r0], throttle={"since": now - 600, "for": 600, "thr": 35.0, "alert": True, "over": [], "other": None})
        self.assertIn("容器 CPU 在限流（近 1 分钟 35% 的周期被限流，已持续 10 分钟） → 不开新车道：先减线程", self.fit_out(["x_s1"])["x_s1"])

    def test_fit_hint_only_takes_an_empty_card(self):
        # 只有清单提示值（没有实测）的行：只放空卡、不与别的任务同卡（旧 fit 一律不开）；空卡用掉后下一行不开
        self.hosts.queues({"h": ["v1|true   # vram=10", "v2|true   # vram=10"]}, project="bp")
        self.hosts.register("t", "h", "bp")
        self.fit_two_cards()
        out = self.fit_out(["v1", "v2"])
        self.assertIn("可以开车道并行：卡 1 可用 43.9 GiB，要 11.0 GiB（提示值", out["v1"])
        self.assertIn("没有实测的只放空卡、不与别的任务同卡：卡上都有任务在跑", out["v2"])

    def test_fit_measured_row_after_hint_row(self):
        # Codex 审 #49 第五轮：同一次 fit 先把只有提示值的 new 分到空卡，后面有实测的 old_s1 也不与它同卡（旧代码只看当前行是不是提示值，两行都放卡 1）；
        # 不用卡、只有提示值的 cpu_new 分到这台后，同一次 fit 后面的行这台都不开
        now = self.hosts.now()
        self.hosts.usage("t", [usage_row("old_s0", "bp", now - 3600, now - 1800, ram_peak=1.0, vram_peak=1000.0, cores_peak=1.0)])
        self.hosts.queues({"g": ["new|true   # vram=10", "old_s1|true", "cpu_new|true   # gpus=0 ram=2", "old_s2|true"]}, project="bp")
        self.hosts.register("t", "g", "bp")
        self.fit_two_cards(room={"gpus": {"GPU-a": 500.0, "GPU-b": 45000.0}})          # 卡 0 放不下，old_s1 只能去卡 1
        out = self.fit_out(["new", "old_s1"])
        self.assertIn("可以开车道并行：卡 1", out["new"])
        self.assertIn("这次已把没有实测的 new 分到卡 1 → 不与它同卡", out["old_s1"])
        self.fit_two_cards(running=[])
        out = self.fit_out(["cpu_new", "old_s2"])
        self.assertIn("可以开车道并行：不用 GPU", out["cpu_new"])
        self.assertIn("这次已把没有实测的 cpu_new 分到这台", out["old_s2"])

    def test_fit_full_overrides_and_foreign_cards(self):
        # Codex 审 #49：截止前跑不完的（续租、约定归还）、借来的主机上对方此刻用得比预留多的整台，与真放行一样不开；
        # 只有提示值的行不放到有 labmon 之外进程（或旧队列任务）的卡上（旧代码只看 labmon 在跑的）
        now = self.hosts.now()
        self.hosts.usage("t", [usage_row("x_s0", "bp", now - 7200, now - 3600, ram_peak=1.0, vram_peak=1000.0, cores_peak=1.0)])
        self.hosts.queues({"g": ["x_s1|true", "v1|true   # vram=10"]}, project="bp")
        self.hosts.register("t", "g", "bp")
        self.fit_two_cards(overrides=[{"kind": "deadline", "at": now + 1200, "target": "renew"}])
        self.assertIn("前跑不完", self.fit_out(["x_s1"])["x_s1"])
        self.fit_two_cards(guest={"back": ["内存 12.0 GiB，超出预留 4.0 GiB"], "block": "借来的主机：对方内存 12.0 GiB，超出预留 4.0 GiB，暂不放行"})
        self.assertIn("借来的主机：对方内存 12.0 GiB，超出预留 4.0 GiB，暂不放行 → 这台不开新车道", self.fit_out(["x_s1"])["x_s1"])
        self.fit_two_cards(gpu_procs=[{"uuid": "GPU-b", "owner": "other", "mb": 2000, "hpid": 9}])
        self.assertIn("没有实测的只放空卡、不与别的任务同卡", self.fit_out(["v1"])["v1"])
        self.fit_two_cards(gpu_procs=[{"uuid": "GPU-b", "owner": "keepalive", "mb": 2000, "hpid": 9}])
        self.assertIn("可以开车道并行：卡 1", self.fit_out(["v1"])["v1"])     # 保活不算：放任务前 worker 先停它

    def test_fit_exclusive_and_concurrency_duration(self):
        # Codex 审 #49 第二轮：独占的行看得到卡上 labmon 之外的进程（快照的 gp 不清空）；截止前跑不跑得完按此刻同卡并行数估时（同 k_now），
        # 不按单跑：单跑 10 分钟、同卡 4 条 300 分钟，两张卡各 3 条在跑，60 分钟后续租：放不下
        now = self.hosts.now()
        self.hosts.usage("t", [usage_row("e_s0", "bp", now - 3600, now - 1800, ram_peak=1.0, vram_peak=1000.0, cores_peak=1.0)])
        self.hosts.queues({"x": ["e_s1|true   # exclusive=gpu"]}, project="bp")
        self.hosts.register("t", "x", "bp")
        gs = {"gpus": [{"i": i, "uuid": u, "free": 45000.0, "total": 46000.0} for i, u in enumerate(("GPU-a", "GPU-b"))]}
        self.fit_two_cards(running=[], info=gs)
        self.assertIn("可以开车道并行", self.fit_out(["e_s1"])["e_s1"])
        self.fit_two_cards(running=[], info=gs, gpu_procs=[{"uuid": u, "owner": "other", "mb": 2000, "hpid": 9, "job": None, "ka": False, "comm": "py"} for u in ("GPU-a", "GPU-b")])
        self.assertIn("独占：labmon 之外的进程在用卡（PID 9（py））", self.fit_out(["e_s1"])["e_s1"])
        self.hosts.usage("t", [usage_row("k_s0", "bp", now - 9000, now - 8400, conc=1.0, gpus=["GPU-a"], ram_peak=1.0, vram_peak=1000.0, cores_peak=1.0),
                               usage_row("k_s1", "bp", now - 30000, now - 12000, conc=4.0, gpus=["GPU-a"], ram_peak=1.0, vram_peak=1000.0, cores_peak=1.0)])
        self.hosts.queues({"k": ["k_s2|true"]}, project="bp")
        self.hosts.register("t", "k", "bp")
        run = [running_job("o%d" % i, "bq", gpus=[u]) for i, u in enumerate(["GPU-a"] * 3 + ["GPU-b"] * 3)]
        self.fit_two_cards(running=run, overrides=[{"kind": "deadline", "at": now + 3600, "target": "renew"}])
        self.assertIn("前跑不完", self.fit_out(["k_s2"])["k_s2"])

    def test_fit_exclusive_keepalive_and_foreign_cpu(self):
        # Codex 审 #49 第三轮：卡上只有 worker 停得了的保活时独占照开（放任务前先停它，同真放行）；整机独占看状态 room.other_cpu
        # （认得准的 labmon 之外的核数）：占 3 核时不开（旧代码快照的 cpu 恒为 None，看不到）
        now = self.hosts.now()
        self.hosts.usage("t", [usage_row("e_s0", "bp", now - 3600, now - 1800, ram_peak=1.0, vram_peak=1000.0, cores_peak=1.0)])
        self.hosts.queues({"x": ["e_s1|true   # exclusive=gpu"], "h": ["e_s2|true   # exclusive=host"]}, project="bp")
        self.hosts.register("t", "x", "bp")
        self.hosts.register("t", "h", "bp")
        gs = {"gpus": [{"i": i, "uuid": u, "free": 45000.0, "total": 46000.0} for i, u in enumerate(("GPU-a", "GPU-b"))]}
        ka = [{"uuid": u, "owner": "keepalive", "mb": 2000, "hpid": 9, "job": None, "ka": False, "comm": "py"} for u in ("GPU-a", "GPU-b")]
        self.fit_two_cards(running=[], info=gs, gpu_procs=ka)
        self.assertIn("可以开车道并行", self.fit_out(["e_s1"])["e_s1"])
        self.fit_two_cards(running=[], info=gs, room={"other_cpu": 3.0})
        self.assertIn("labmon 之外的进程占 3.0 核", self.fit_out(["e_s2"])["e_s2"])
        self.fit_two_cards(running=[], info=gs, room={"other_cpu": 0.5})
        self.assertIn("可以开车道并行", self.fit_out(["e_s2"])["e_s2"])

    def test_fit_guest_card_over_and_keep(self):
        # Codex 审 #49 第四轮：借来的主机上只有卡 0 的显存超出预留（guest.back 非空、没有 guest.block、room.owner 只有卡 0）：卡 1 照开，
        # 同真放行的 guest_block 只为内存、CPU 挡整台（旧代码见 back 就整台不开）；
        # 卡 1 给对方留 10200 MB（room.keep）、可用 37300 MB，历史估 50 GiB：整卡封顶按 总量 − 预留 − 1 GiB 算，放得下（旧代码 keep 恒为 0，封顶到 47 GiB 放不下）
        now = self.hosts.now()
        self.hosts.usage("t", [usage_row("x_s0", "bp", now - 3600, now - 1800, ram_peak=1.0, vram_peak=1000.0, cores_peak=1.0),
                               usage_row("b_s0", "bp", now - 3600, now - 1800, ram_peak=1.0, vram_peak=50 * 1024.0 / 1.1, cores_peak=1.0)])
        self.hosts.queues({"g": ["x_s1|true", "b_s1|true"]}, project="bp")
        self.hosts.register("t", "g", "bp")
        gs = {"gpus": [{"i": i, "uuid": u, "free": 45000.0, "total": 48000.0} for i, u in enumerate(("GPU-a", "GPU-b"))]}
        self.fit_two_cards(running=[], info=gs, guest={"back": ["卡 0 显存 20.0 GiB，超出预留 8.0 GiB"]}, room={"owner": ["GPU-a"]})
        self.assertIn("可以开车道并行：卡 1", self.fit_out(["x_s1"])["x_s1"])
        self.fit_two_cards(running=[], info=gs, guest={"back": []}, room={"owner": ["GPU-a"], "gpus": {"GPU-a": 0.0, "GPU-b": 37300.0}, "keep": {"GPU-b": 10200}})
        self.assertIn("可以开车道并行：卡 1", self.fit_out(["b_s1"])["b_s1"])

    def test_fit_list_skips_row_in_current(self):
        # Codex 审 #49：放行它的主机状态过期了，状态目录的 current 还写着它在跑：不再分给别的主机（旧代码只看新鲜主机状态里的 running）
        now = self.hosts.now()
        self.hosts.usage("t", [usage_row("j_s0", "bp", now - 3600, now - 1800, ram_peak=1.0, vram_peak=1000.0, cores_peak=1.0)])
        q, = self.hosts.queues({"L": ["j_s1|true", "j_s2|true"]}, project="bp")
        os.makedirs(q["state"])
        Path(q["state"], "current").write_text("j_s1 4242 %s u\n" % time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now - 600)))
        self.hosts.register("t", "L", "bp")
        self.fit_two_cards(running=[])
        self.hosts.status("u", age=900, info={"gpus": []})
        rc, out = self.fit_list_out(self.d / "L", hosts=("t", "u"))
        self.assertIn("还会跑 1 行，在跑 j_s1", out)
        self.assertNotIn("j_s1 ← 卡", out)

    def fit_lines(self, names=("x_s1",)):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.m.fit(self.m.Paths("t"), list(names), None)
        return [ln for ln in out.getvalue().splitlines() if ln.startswith("卡 ")]

    def fit_list_out(self, root, jobs="jobs/q.txt", project="bp", hosts=("t",)):
        import contextlib
        import io
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = self.m.fit_list(self.m.Paths("t"), str(root), jobs, project, list(hosts))
        return rc, out.getvalue()

    def test_fit_list_across_hosts(self):
        # #35 B：一条清单还会跑的行在共用 worker 目录的几台上能再开几条车道：按清单顺序、先给分到车道少的主机；跑完的（.done）、
        # 在跑的不算；after=、成组、占位的单列；状态过期的主机写明没算；放不下的到此为止
        now = self.hosts.now()
        self.hosts.usage("t", [usage_row("j_s0", "bp", now - 3600, now - 1800, ram_peak=1.0, vram_peak=20000.0, cores_peak=1.0)])
        q, = self.hosts.queues({"L": ["j_s1|true", "j_s2|true", "j_s3|true", "j_s4|true", "j_s5|true", "j_s6|true",
                                      "dep|true   # after=j_s2", "grp|true   # gang=g:2", "hold_x|true   # gpus=0"]}, project="bp")
        os.makedirs(q["state"])
        Path(q["state"], "j_s1.done").write_text("")
        self.hosts.register("t", "L", "bp")
        self.fit_two_cards(running=[running_job("j_s2", "bp", gpus=["GPU-a"], root=str(self.d / "L"), queue="jobs/q.txt")],
                           room={"gpus": {"GPU-a": 22000.0, "GPU-b": 45000.0}})
        self.fit_two_cards(host="u", running=[])
        self.hosts.status("old", age=600, info={"gpus": []})
        rc, out = self.fit_list_out(self.d / "L", hosts=("t", "u", "old"))
        self.assertEqual(rc, 0, out)
        self.assertIn("还会跑 7 行，在跑 j_s2", out)
        self.assertIn("不分的 3 行（留在原处）：dep（等 j_s2 跑完）、grp（成组 gang=g）、hold_x（占位）", out)
        self.assertIn("没算：old 的 worker 没在跑（状态 10 分钟没更新）", out)
        # 一行要 22.5 GiB：t 卡 0 只剩 21.5、卡 1 43.9，u 两张 43.9；先给分到少的：j_s3→t 卡 1、j_s4→u、j_s5 t 放不下→u、j_s6 哪台都放不下，到此为止
        self.assertIn("== t ==\n  卡 0：可用 21.5 GiB，近 10 分钟利用率 —（样本不够）（在跑 j_s2）", out)      # 卡的样子是开车道之前的
        self.assertIn("可再开 1 条车道：\n    j_s3 ← 卡 1", out)
        self.assertIn("可再开 2 条车道：\n    j_s4 ← 卡 0：", out)
        self.assertIn("j_s5 ← 卡 1", out)
        self.assertIn("不再开：j_s6：没有可用显存够 21 GiB 的卡", out)
        self.assertIn("合计可再开 3 条车道", out)
        self.assertIn("余 1 行（j_s6…）留原清单或均摊", out)
        rc, out = self.fit_list_out(self.d / "nope", project=None)
        self.assertEqual(rc, 2)
        self.assertIn("还没登记：写 --project", out)

    def test_fit_list_other_load_hint_and_prefer_less_crowded(self):
        # #197：两台同空余主机（t 有他项长队、u 无他项），fit --list 仅报极短聚合提示且不含他人项目名/任务名，
        # 贪心选主机在已分车道数相同时优先避开拥挤主机；占位任务与暂停清单不计入他项负载
        now = self.hosts.now()
        self.hosts.usage("t", [usage_row("j_s0", "bp", now - 3600, now - 1800, ram_peak=1.0, vram_peak=10000.0, cores_peak=1.0)])
        q, = self.hosts.queues({"L": ["j_s1|true"]}, project="bp")
        os.makedirs(q["state"])
        self.hosts.register("t", "L", "bp")
        t_until = now + 3600 * 2
        other_runs = [
            running_job("secret_run1", "secret_proj", gpus=["GPU-a"], root="/x/other", queue="jobs/o.txt"),
            running_job("secret_run2", "secret_proj", gpus=["GPU-b"], root="/x/other", queue="jobs/o.txt"),
            running_job("hold_secret", "secret_proj", gpus=[], root="/x/other", queue="jobs/h.txt"),
        ]
        other_todo = [
            {"project": "secret_proj", "root": "/x/other", "queue": "jobs/o.txt",
             "jobs": ["secret_run1", "secret_run2"] + ["secret_q%d" % i for i in range(1, 9)] + ["hold_wait"],
             "deps": {}, "gang": {}, "held": None},
            {"project": "secret_proj", "root": "/x/paused", "queue": "jobs/p.txt",
             "jobs": ["paused_secret1", "paused_secret2"], "deps": {}, "gang": {}, "held": "pause"},
        ]
        other_plan = {
            "t": now,
            "lanes": [{"project": "secret_proj", "root": "/x/other", "queue": "jobs/o.txt", "kind": "queue",
                       "jobs": [{"name": "secret_run1", "t0": now - 600, "t1": now + 1800, "gpus": [0], "run": True},
                                {"name": "secret_q8", "t0": now + 1800, "t1": t_until, "gpus": [0]}]}],
        }
        self.fit_two_cards(host="t", running=other_runs, todo=other_todo, plan=other_plan,
                           room={"gpus": {"GPU-a": 30000.0, "GPU-b": 30000.0}})
        self.fit_two_cards(host="u", running=[], room={"gpus": {"GPU-a": 30000.0, "GPU-b": 30000.0}})
        rc, out = self.fit_list_out(self.d / "L", hosts=("t", "u"))
        self.assertEqual(rc, 0, out)
        same_day = time.localtime(t_until)[:3] == time.localtime(now)[:3]
        expect_ts = time.strftime("%H:%M" if same_day else "%m-%d %H:%M", time.localtime(t_until))
        self.assertIn("== t（他项 2 跑/8 排，忙至 %s） ==" % expect_ts, out)
        self.assertIn("== u ==", out)
        self.assertNotIn("== u（", out)
        # 卡行不泄露他人任务名
        self.assertIn("（他项 1 跑）", out)
        for secret in ("secret_proj", "secret_run1", "secret_run2", "secret_q1", "secret_q8", "paused_secret1", "hold_secret"):
            self.assertNotIn(secret, out)
        # t 在 hosts 里排前面但有他项长队，唯一一行 j_s1 优先分到无他项的 u
        sec_t, sec_u = out.split("== u ==", 1)
        self.assertNotIn("j_s1 ←", sec_t)
        self.assertIn("可再开 1 条车道：\n    j_s1 ← 卡 0：", sec_u)
        # other_load / other_load_text 边界：单跑、单排、过期 until 省略、简化状态仅含 waiting
        self.assertEqual(self.m.other_load_text({"running": 2, "queued": 0, "until": None}), "他项 2 跑")
        self.assertEqual(self.m.other_load_text({"running": 0, "queued": 3, "until": now - 60}, now=now, show_until=True), "他项 3 排")
        w_only = self.m.other_load({"waiting": [{"project": "p2", "name": "a", "held": None}, {"project": "p2", "name": "b", "held": "pause"}]}, "bp")
        self.assertEqual(w_only, {"running": 0, "queued": 1, "until": None})
        # Codex 审查：目录 paused 文件暂停生成的 name=None、held=None 等待记录不计入他项排队
        paused_dir_st = {
            "todo": [{"project": "p2", "root": "/x/p", "queue": "jobs/p.txt", "jobs": ["p1"], "held": "paused"}],
            "waiting": [
                {"project": "p2", "root": "/x/p", "queue": "jobs/p.txt", "name": None, "held": None, "why": "队列暂停中"},
                {"project": "p2", "root": "/x/p", "queue": "jobs/p.txt", "name": "p1", "held": None, "why": "队列暂停中"},
            ],
        }
        self.assertEqual(self.m.other_load(paused_dir_st, "bp"), {"running": 0, "queued": 0, "until": None})
        # Codex 审查：目录 paused 文件暂停但仍有任务在收尾时，plan 中未运行后续任务不计入排队与 until，保留收尾任务
        paused_tail_st = {
            "running": [{"project": "p2", "root": "/x/p", "queue": "jobs/p.txt", "name": "r1"}],
            "todo": [{"project": "p2", "root": "/x/p", "queue": "jobs/p.txt", "jobs": ["r1", "p_later"], "held": "paused"}],
            "plan": {"t": now, "lanes": [{"project": "p2", "root": "/x/p", "queue": "jobs/p.txt",
                                          "jobs": [{"name": "r1", "t0": now - 600, "t1": now + 1200, "run": True},
                                                   {"name": "p_later", "t0": now + 1200, "t1": now + 36000}]}]},
        }
        self.assertEqual(self.m.other_load(paused_tail_st, "bp"), {"running": 1, "queued": 0, "until": float(now + 1200)})

    def test_fit_list_deps_by_state(self):
        # #144：写了 after= 的行按前置此刻的状态（同真放行的 dep_block）分：前置已跑成功的、afterany= 等的已跑完（失败也算）的照常分；
        # 前置还会跑的、跑失败的留在原处并写是哪一个；有别的行写 after= 等着的那一行也留在原处（`dep_waiters`）。
        # 旧代码见 after= 就整行不分。另有 #147 参考里的场景：别的主机另一条清单上的缓存行跑完了（用量记录），等它的行照常分
        now = self.hosts.now()
        self.hosts.usage("t", [usage_row("j_s0", "bp", now - 3600, now - 1800, ram_peak=1.0, vram_peak=2000.0, cores_peak=1.0)])
        self.hosts.usage("u", [usage_row("cache_u", "bp", now - 900, now - 600, queue="jobs/c.txt")])
        q, = self.hosts.queues({"L": ["smoke|true", "bad|true", "base|true",
                                      "t1|true   # after=smoke", "t2|true   # after=bad", "t3|true   # afterany=bad",
                                      "t4|true   # after=base", "t5|true   # after=cache_u", "t6|true   # after=pc/far"]}, project="bp")
        os.makedirs(q["state"])
        Path(q["state"], "smoke.done").write_text("")
        Path(q["state"], "bad.failed").write_text("")
        self.hosts.register("t", "L", "bp")
        # pc/far 还在 u 的清单里排着（u 状态的 todo）
        self.fit_two_cards(running=[], todo=[{"project": "pc", "root": "/x", "queue": "jobs/q.txt", "jobs": ["far"], "deps": {}, "gang": {}, "held": None}])
        rc, out = self.fit_list_out(self.d / "L", hosts=("t",))
        self.assertEqual(rc, 0, out)
        self.assertIn("还会跑 7 行", out)
        line = next(x for x in out.splitlines() if x.startswith("不分的"))
        self.assertIn("不分的 4 行（留在原处）：", line)
        self.assertIn("base（t4 写了 after= 等着它）", line)
        self.assertIn("t2（等的 bad 跑失败了", line)
        self.assertIn("t4（等 base 跑完", line)
        # #200：apart 超过 3 条折叠为前 3 条 + 总数，第 4 条 t6 折叠不展开
        self.assertNotIn("t6（", line)
        self.assertTrue(line.endswith("等共 4 行"), line)
        for n in ("t1", "t3", "t5"):
            self.assertNotIn(n + "（", line)
        self.assertIn("  t1 ← 卡 0", out)
        self.assertIn("  t3 ← 卡 1", out)
        self.assertIn("不再开：t5：", out)                 # 参与分了，只是两张卡都分出去了（只有提示值的行只放空卡）

    def barrier_on_t(self, wait_min, a_use=0.0):
        """真 worker t 上做出一个屏障（#592）：两张 40 GB 卡，bp 的 r1 占着一张跑（预计 30 分钟），a 的 big1 要两张卡、放不下、已等 wait_min 分钟；
        a_use 是 a 之前在别的主机上用过的卡·时（usage.jsonl）。另建清单 L（bp 的 s1，只有提示值、预计 120 分钟，空着的卡 1 放得下）。
        返回 (t 的几条清单, L)。调用方负责清掉 LABMON_GPUS。"""
        now = self.hosts.now()
        if a_use:
            self.hosts.usage("o", [usage_row("old", "a", now - 7200, now - 3600, cards=a_use)])
            self.w.reload_hist()
        qr, qbig, ql = self.hosts.queues({"r": ["r1|sleep 30   # vram=30 est_min=30"], "big": ["big1|true   # gpus=2 vram=30 est_min=60"],
                                          "L": ["s1|true   # vram=10 est_min=120"]})
        qr["project"], qbig["project"], ql["project"] = "bp", "a", "bp"
        self.hosts.register("t", "L", "bp")
        os.environ["LABMON_GPUS"] = "GPU-aaa:40000:40000,GPU-bbb:40000:40000"
        self.w.tick([qr], True)                                       # r1 先占上一张卡
        self.assertEqual([j["name"] for j in self.w.running.values()], ["r1"])
        self.w.wsince = {qbig["key"]: ("big1", now - wait_min * 60, False)}
        self.w.tick([qr, qbig], False)
        return [qr, qbig], ql

    def ask_fit(self):
        """fit --list 问 L 在 t 上还能开几条车道（文字版）。"""
        rc, out = self.fit_list_out(self.d / "L")
        self.assertEqual(rc, 0, out)
        return out

    def test_fit_respects_target_barrier(self):
        # #592：目标机上 a 的 big1 等满 wait_cap（30 分钟）成了屏障，卡 1 空着是给它腾的。fit 与真放行同一个 admit：
        # s1 预计 120 分钟、屏障预计 30 分钟后放行，判让位；真把 L 放到 t 上 tick 一轮，worker 同样让位
        try:
            qs, ql = self.barrier_on_t(31)
            st = json.loads(Path(self.w.p.status).read_text())
            big = next(w for w in st["waiting"] if w["name"] == "big1")
            self.assertTrue(big["pos"]["barrier"])
            self.assertAlmostEqual(big["pos"]["until"], self.hosts.now() + 1800, delta=120)   # 后面没人也推一次 shadow，写进状态
            out = self.ask_fit()
            self.assertIn("一条也不再开：s1：这台他项任务已等 31 分钟（等了 30 分钟以上的不再被越过），它预计", out)
            self.assertIn("这一行预计 120 分钟、那之前跑不完 → 排在它后面，此刻不放", out)
            self.assertNotIn("big1", out)                                                     # 别的项目不写名字（#197）
            self.w.tick(qs + [ql], False)
            st = json.loads(Path(self.w.p.status).read_text())
            self.assertTrue(next(w for w in st["waiting"] if w["name"] == "s1")["why"].startswith("让位：a 的 big1 已等 31 分钟"))
        finally:
            os.environ.pop("LABMON_GPUS", None)

    def test_fit_ahead_of_barrier_by_fair_share(self):
        # 同一个屏障，但 a 之前用得多：s1 按公平份额排在屏障前面，真放行照放（屏障只拦排在它后面的），fit 也说放得下
        try:
            qs, ql = self.barrier_on_t(31, a_use=50.0)
            self.assertIn("s1 ← 卡", self.ask_fit())
            self.w.tick(qs + [ql], False)
            self.assertIn("s1", [j["name"] for j in self.w.running.values()])
        finally:
            os.environ.pop("LABMON_GPUS", None)

    def test_fit_respects_starving_barrier(self):
        # 防饿死（#586）：a 用得多，但 big1 已等 5 小时，排到最前、谁都不再越过它：fit 判让位，真放行也让位
        try:
            qs, ql = self.barrier_on_t(300, a_use=50.0)
            self.assertIn("这台他项任务已等 300 分钟（等了 240 分钟以上的排到最前、谁都不再越过它）", self.ask_fit())
            self.w.tick(qs + [ql], False)
            st = json.loads(Path(self.w.p.status).read_text())
            self.assertIn("等了 240 分钟以上的排到最前", next(w for w in st["waiting"] if w["name"] == "s1")["why"])
            self.assertNotIn("s1", [j["name"] for j in self.w.running.values()])
        finally:
            os.environ.pop("LABMON_GPUS", None)

    def test_fit_short_row_backfills_before_barrier(self):
        # 回填：预计 10 分钟的行在屏障预计放行（30 分钟后）之前跑得完，fit 与真放行都放（fit --list 文字版同一判断）
        try:
            qs, ql = self.barrier_on_t(31)
            Path(ql["jobs_path"]).write_text("s1|true   # vram=10 est_min=10\n")
            self.assertIn("s1 ← 卡", self.ask_fit())
            Path(ql["jobs_path"]).write_text("s1|true   # vram=10 est_min=120\n")
            rc, out = self.fit_list_out(self.d / "L")
            self.assertIn("一条也不再开：s1：这台他项任务已等 31 分钟", out)
        finally:
            os.environ.pop("LABMON_GPUS", None)

    def test_fit_snapshot_restores_holds(self):
        # 独占任务留着的卡、成组成员留着的资源写进状态（room.holds、room.gholds），fit 的快照照它们还原：
        # 新来的在留到的时刻前跑不完就不放在留着的卡上，跑得完的照回填（以前 fit 当这些卡空着，池照样往那台搬，#592）
        now = self.hosts.now()
        self.hosts.usage("t", [usage_row("one_s0", "bp", now - 3600, now - 1800, ram_peak=1.0, vram_peak=2000.0, cores_peak=1.0)])
        self.hosts.queues({"g": ["one_s1|true"]}, project="bp")
        self.hosts.register("t", "g", "bp")
        job = {"key": "g1", "lane": "g", "name": "m1", "project": "bp", "t0": now, "t1": None, "gpus": ["GPU-a"], "vram": {"GPU-a": 30000.0},
               "ram": 1.0, "cpu": 1.0, "excl": None, "tag": None, "hold": False, "ngpu": 1, "use": {}, "cards": 1.0}
        self.fit_two_cards(room={"holds": {"x": {"cards": ["GPU-a", "GPU-b"], "until": round(now + 1800)}},
                                 "gholds": {"g1": {"gang": ["bp", "g"], "name": "m1", "until": round(now + 1800), "job": job}}})
        S = self.m.fit_snapshot(json.loads(Path(self.m.Paths("t").status).read_text()))
        self.assertEqual(S["holds"], {"x": {"cards": ["GPU-a", "GPU-b"], "until": round(now + 1800)}})
        self.assertEqual((S["gholds"]["g1"]["gang"], S["gholds"]["g1"]["job"]["vram"]), (("bp", "g"), {"GPU-a": 30000.0}))
        out = self.fit_out(["one_s1"])                                  # 同名历史 30 分钟 ×1.2，在留到的 30 分钟内跑不完
        self.assertIn("有卡留给独占任务", out["one_s1"])
        self.fit_two_cards(room={"holds": {"x": {"cards": ["GPU-a", "GPU-b"], "until": round(now + 7200)}}})
        self.assertTrue(self.fit_out(["one_s1"])["one_s1"].startswith("可以开车道并行"))   # 留到 2 小时后：回填

    def test_fit_blocked_by_gates(self):
        # 真放行 place 的 pre 里挡整台的内存闸门、本地盘闸门：fit 同样不开（以前池照样往那台搬，#592）
        self.hosts.queues({"g": ["one|true   # vram=2"]}, project="bp")
        self.hosts.register("t", "g", "bp")
        self.fit_two_cards(gate={"on": True, "at": 0.92})
        self.assertIn("内存闸门开着", self.fit_out(["one"])["one"])
        self.fit_two_cards(disk_gate={"on": True, "why": "磁盘闸门：本地盘只剩 8 GiB"})
        self.assertIn("磁盘闸门：本地盘只剩 8 GiB → 不开新车道", self.fit_out(["one"])["one"])

    def test_job_cmd_first_row(self):
        # 按名字找清单里的一行只有一处（job_cmd）：取第一条、跳过注释行，找不到为 None
        q, = self.hosts.queues({"q": ["# x|old", "x|echo 1   # tag=a", "x|echo 2"]})
        self.assertEqual(self.m.job_cmd(q, "x"), "echo 1   # tag=a")
        self.assertIsNone(self.m.job_cmd(q, "y"))

    def test_cpu_given_capped_to_quota(self):
        # 历史是各主机一起看的：在 17 核的主机上量到 17 核、估 19 核，到配额 7.5 核的主机上，运行中的记账与导出的 LABMON_CPUS 都封顶到 7
        # （配额向下取整）；读不到配额不封顶；cpus=0 的不记账、导出 1；实测超过时记账照实测
        self.w.info = {"cpu_quota": 7.5}
        j = {"key": "j", "name": "j", "t0": time.time(), "gpus": [], "est": {"ram": 1.0, "vram": 0.0, "cpus": 19}, "use": {}}
        self.assertEqual((self.w.cpus_for(j), self.w.acct(j)["cpu"]), (7, 7.0))
        self.assertEqual(self.w.cpus_for(dict(j, est=dict(j["est"], cpus=0))), 1)
        self.assertEqual(self.w.acct(dict(j, est=dict(j["est"], cpus=0)))["cpu"], 0.0)
        self.assertEqual(self.w.acct(dict(j, est=dict(j["est"], cpus=2), use={"cores": 3.4}))["cpu"], 3.4)
        self.w.info = {}
        self.assertEqual((self.w.cpus_for(j), self.w.acct(j)["cpu"]), (19, 19.0))
        os.makedirs(self.m.SLOTS)
        self.w.info = {"cpu_quota": 7.5}
        self.w.grant(self.req(key="slot:1", cpus=19.0), [])
        self.assertEqual(json.loads(Path(self.m.SLOTS, "1.ok").read_text())["cpus"], 7)

    def test_old_queue_cpu_counted_outside(self):
        # 旧 gpu_queue.sh 的任务不记账：它此刻用的核从全停时能给的里扣（other_cpu 已把它从 labmon 之外减掉，不扣就两头都没算；同内存）
        self.w.info = {"cpu_quota": 8.0}
        self.assertEqual(self.w.cpu_room(), 8)
        self.w.ext = {"k": {"name": "old", "pid": 1, "t0": time.time(), "gpus": [], "use": {"cores": 2.5}, "ext": True}}
        self.assertAlmostEqual(self.w.cpu_room(), 5.5)

    def test_slot_adopt_keeps_io_suspect(self):
        # worker 重启后接管已放行的单元：带回上一份状态里记过的读写拥塞嫌疑（io_sus），同一个单元不再记一次
        os.makedirs(self.m.SLOTS)
        pid = os.getpid()
        Path(self.m.SLOTS, "9.req").write_text(json.dumps({"pid": pid, "project": "p", "name": "u9", "gpus": 0, "t": time.time()}))
        Path(self.m.SLOTS, "9.ok").write_text(json.dumps({"gpus": [], "t": time.time(), "cpus": 1}))
        self.w.prev = {(None, None, "u9", pid): {"name": "u9", "pid": pid, "io_sus": 1234, "use": {}, "est": {"ram": 0.0, "vram": 0.0, "cpus": 1}}}
        self.assertEqual(self.w.slot_reqs(), [])
        self.assertEqual(self.w.running["slot:9"]["io_sus"], 1234)

    def test_estimate_order_per_field(self):
        # #61：显存、内存逐项取 同 tag › 同名 › 清单提示值 › 同队列 › 0；来源 src（显存）、ram_src（内存）；util 跟着显存的来源走
        q = dict(root="/r", queue="jobs/q.txt")
        hist = [usage_row("old", "p", 0, 600, tag="sm_train", gpus=["GPU-a"], ram_peak=1.0, vram_peak=6000.0, gpu_util=50, **q)]
        est = lambda **kw: {k: self.m.estimate(hist, dict(dict({"project": "p", "name": "vit_a", "tag": "sm_vit", "ram": 0.0, "vram": 0.0}, **q), **kw))[k]  # noqa: E731
                            for k in ("vram", "src", "ram", "ram_src", "util")}
        qs = "同队列 近 1 次峰值 ×1.1"
        self.assertEqual(est(vram=24.0, ram=12.0), {"vram": 24.0, "src": "提示值", "ram": 12.0, "ram_src": "提示值", "util": None})
        self.assertEqual(est(vram=24.0), {"vram": 24.0, "src": "提示值", "ram": 1.1, "ram_src": qs, "util": None})
        self.assertEqual(est(ram=12.0), {"vram": 6.45, "src": qs, "ram": 12.0, "ram_src": "提示值", "util": 50})
        self.assertEqual(est(), {"vram": 6.45, "src": qs, "ram": 1.1, "ram_src": qs, "util": 50})          # 写了 tag、没写提示值：照旧看同队列
        self.assertEqual(est(vram=24.0, tag=None, queue=None), {"vram": 24.0, "src": "提示值", "ram": 0.0, "ram_src": "提示值", "util": None})
        # 同 tag、同名的实测盖过提示值，两项一起取自那一档
        hist.append(usage_row("vit_b", "p", 0, 600, tag="sm_vit", gpus=["GPU-a"], ram_peak=10.0, vram_peak=16000.0, root="/o", queue="jobs/o.txt"))
        self.assertEqual(est(vram=24.0, ram=12.0), {"vram": 17.19, "src": "同 tag 近 1 次峰值 ×1.1", "ram": 11.0, "ram_src": "同 tag 近 1 次峰值 ×1.1", "util": None})
        self.assertEqual(est(vram=24.0, ram=12.0, tag=None, name="old")["src"], "同名 近 1 次峰值 ×1.1")

    def test_estimate_after_oom(self):
        # #62：OOM 失败的记录不进峰值历史；同 tag、同名里最近一次跑成功之后的 OOM 给那一项下限 max(放行时估计 ×2, OOM 时峰值 ×1.1)，几条取大；
        # 连续 OOM 连续翻倍；跑成功一次后回到按实测估；同队列的 OOM 不算；提示值写小了也抬高；内存 OOM 只抬内存
        q = dict(root="/r", queue="jobs/q.txt")
        hist = [usage_row("old", "p", 0, 600, tag="sm_train", gpus=["GPU-a"], ram_peak=1.0, vram_peak=6600.0, gpu_util=50, **q)]
        r = dict({"project": "p", "name": "vit_s1", "tag": "sm_vit", "ram": 0.0, "vram": 0.0}, **q)
        est = lambda **kw: {k: self.m.estimate(hist, dict(r, **kw))[k] for k in ("vram", "src", "ram", "ram_src", "util")}  # noqa: E731
        qs = "同队列 近 1 次峰值 ×1.1"
        self.assertEqual(est(), {"vram": 7.09, "src": qs, "ram": 1.1, "ram_src": qs, "util": 50})
        e0 = self.m.estimate(hist, r)
        oom = lambda name, t, e, **kw: usage_row(name, "p", t, t + 60, **dict(dict(q, tag="sm_vit", rc="1", oom="vram", gpus=["GPU-a"], est=e), **kw))  # noqa: E731
        hist.append(oom("vit_s0", 600, e0, ram_peak=2.0))                    # 几十秒就 OOM、没采到显存峰值：按放行时的估计翻倍
        self.assertEqual(est(), {"vram": 14.18, "src": "同 tag 同名 上次 OOM：放行时估 7.1 GiB ×2", "ram": 1.1, "ram_src": qs, "util": None})
        self.assertEqual(est(name="vit_other_s0")["src"], "同 tag 上次 OOM：放行时估 7.1 GiB ×2")   # 同 tag 全新变体回退到同 tag OOM 下限
        hist.append(oom("vit_s0", 700, self.m.estimate(hist, r), ram_peak=2.0))   # 再 OOM：再翻一倍
        self.assertEqual(est()["vram"], 28.36)
        hist[1:] = [oom("vit_s0", 600, e0, ram_peak=2.0, vram_peak=15360.0)]   # 峰值 15 GiB ×1.1 比估计 ×2 大
        self.assertEqual(est()["vram"], 16.5)
        self.assertEqual(est()["src"], "同 tag 同名 上次 OOM：OOM 时峰值 15.0 GiB ×1.1")
        self.assertEqual(est(tag=None)["src"], "同名 上次 OOM：OOM 时峰值 15.0 GiB ×1.1")   # 没写 tag：同名一档照样认
        self.assertEqual(est(vram=8.0)["vram"], 16.5)                       # 写了提示值也抬高
        self.assertEqual(est(vram=24.0)["src"], "提示值")                     # 提示值本来就够大：不动
        self.assertEqual(est(tag="other", name="plot")["vram"], 7.09)        # 同队列的 OOM 不算
        # OOM 后跑了 6 分钟被暂停停下（或别的错误退出）：不是跑成功，下限照旧（Codex 审查 #103）
        hist[1:] = [oom("vit_s0", 600, e0, ram_peak=2.0),
                    usage_row("vit_s0", "p", 700, 1060, tag="sm_vit", rc="143", requeued=True, gpus=["GPU-a"], ram_peak=2.0, vram_peak=4096.0, **q)]
        self.assertEqual(est()["vram"], 14.18)
        # 跑满 8 分钟才 OOM：峰值是被截住的，只当下限，不当跑成功的峰值（以前按 12 GiB ×1.1 = 13.2 估）
        hist[1:] = [oom("vit_s0", 600, e0, ram_peak=2.0, vram_peak=12288.0, min=8.0)]
        self.assertEqual(est()["vram"], 14.18)
        hist.append(usage_row("vit_s2", "p", 800, 900, tag="sm_vit", gpus=["GPU-a"], ram_peak=3.0, vram_peak=16300.0, **q))   # 跑成功一次：回到按实测
        self.assertEqual(est(), {"vram": 17.51, "src": "同 tag 同名 近 1 次峰值 ×1.1", "ram": 3.3, "ram_src": "同 tag 同名 近 1 次峰值 ×1.1", "util": None})
        hist.append(oom("vit_s3", 1000, self.m.estimate(hist, r), oom="ram", ram_peak=30.0))   # 内存 OOM：只抬内存
        self.assertEqual(est(), {"vram": 17.51, "src": "同 tag 同名 近 1 次峰值 ×1.1", "ram": 33.0, "ram_src": "同 tag 同名 上次 OOM：OOM 时峰值 30.0 GiB ×1.1", "util": None})

    def test_estimate_tag_name_isolation_and_fallback(self):
        # #282：同 tag 下优先按 (tag, base_name) 匹配峰值与 OOM 下限；重变体不污染已有自身样本的轻变体，
        # 全新变体回退到同 tag，同变体不同 seed 共享 (tag, base_name) 历史与 OOM 下限
        q = dict(root="/r", queue="jobs/q.txt", tag="batch_a", gpus=["GPU-a"])
        hist = [
            usage_row("exp_light_s0", "p", 100, 700, ram_peak=14.0, vram_peak=8192.0, cores_peak=2.0, **q),
            usage_row("exp_heavy_s0", "p", 800, 1400, ram_peak=50.0, vram_peak=32768.0, cores_peak=10.0, **q),
            usage_row("exp_heavy_s1", "p", 1500, 1560, rc="1", oom="ram", ram_peak=56.0, vram_peak=30720.0,
                      est={"ram": 55.0, "vram": 36.0}, **q),
        ]
        mk = lambda name, **kw: dict({"project": "p", "name": name, "tag": "batch_a", "ram": 0.0, "vram": 0.0, "root": "/r", "queue": "jobs/q.txt"}, **kw)  # noqa: E731
        # 1. 轻变体不同 seed（_s1 / _seed2 / _rep1）只用自身 (tag, base_name) 样本，不被重变体高峰值及 OOM 污染
        for nm in ("exp_light_s1", "exp_light_seed2", "exp_light_rep1"):
            e = self.m.estimate(hist, mk(nm))
            self.assertEqual((e["ram"], e["vram"], e["cpus"]), (15.4, 8.8, 2))
            self.assertEqual((e["ram_src"], e["src"], e["cpu_src"]),
                             ("同 tag 同名 近 1 次峰值 ×1.1", "同 tag 同名 近 1 次峰值 ×1.1", "同 tag 同名 近 1 次峰值 ×1.1"))
        # 2. 重变体不同 seed 共享 (tag, base_name) OOM 下限；即便轻变体之后再跑成功，重变体 OOM 下限仍不丢失
        hist.append(usage_row("exp_light_s1", "p", 1600, 2200, ram_peak=13.5, vram_peak=8192.0, cores_peak=2.0, **q))
        eh = self.m.estimate(hist, mk("exp_heavy_seed9"))
        self.assertEqual(eh["ram"], 110.0)
        self.assertEqual(eh["ram_src"], "同 tag 同名 上次 OOM：放行时估 55.0 GiB ×2")
        self.assertEqual(eh["vram"], 35.2)
        self.assertEqual(eh["cpus"], 11)
        # 3. 轻变体自身发生 OOM 时下限照常生效，跑成功一次后解除
        hist.append(usage_row("exp_light_s2", "p", 2300, 2360, rc="1", oom="ram", ram_peak=20.0,
                              est={"ram": 15.4, "vram": 8.8}, **q))
        el_oom = self.m.estimate(hist, mk("exp_light_s3"))
        self.assertEqual(el_oom["ram"], 30.8)
        self.assertEqual(el_oom["ram_src"], "同 tag 同名 上次 OOM：放行时估 15.4 GiB ×2")
        hist.append(usage_row("exp_light_s3", "p", 2400, 3000, ram_peak=14.0, vram_peak=8192.0, cores_peak=2.0, **q))
        el_ok = self.m.estimate(hist, mk("exp_light_s4"))
        self.assertEqual((el_ok["ram"], el_ok["ram_src"]), (15.4, "同 tag 同名 近 3 次峰值 ×1.1"))
        # 4. 同 tag 下全新变体（尚无自身历史）回退到同 tag 峰值（若有更新的重变体 OOM 也会回退到同 tag OOM 下限）
        en = self.m.estimate(hist, mk("exp_brandnew_s0"))
        self.assertEqual(en["ram"], 55.0)
        self.assertEqual(en["ram_src"], "同 tag 近 4 次峰值 ×1.1")
        hist.append(usage_row("exp_heavy_s2", "p", 3100, 3160, rc="1", oom="ram", ram_peak=58.0,
                              est={"ram": 55.0, "vram": 36.0}, **q))
        en2 = self.m.estimate(hist, mk("exp_brandnew_s0"))
        self.assertEqual(en2["ram"], 110.0)
        self.assertEqual(en2["ram_src"], "同 tag 上次 OOM：放行时估 55.0 GiB ×2")
        # 已有自身样本的轻变体依然不被新的重变体 OOM 污染
        self.assertEqual(self.m.estimate(hist, mk("exp_light_s5"))["ram"], 15.4)
        # 5. 换 tag 后同名变体自身曾 OOM 仍由 name 档兜底
        hist_rename = [usage_row("exp_only_s0", "p", 100, 160, rc="1", oom="ram", ram_peak=25.0,
                                 est={"ram": 20.0, "vram": 8.0}, tag="old_tag", gpus=["GPU-a"], root="/r", queue="jobs/q.txt")]
        er = self.m.estimate(hist_rename, mk("exp_only_s1", tag="new_tag"))
        self.assertEqual((er["ram"], er["ram_src"]), (40.0, "同名 上次 OOM：放行时估 20.0 GiB ×2"))

    def test_tag_name_scope_admit_forecast_and_multi_host(self):
        # #282：多主机（Hosts）跨机历史下，同 tag 重变体高内存及 OOM 不影响轻变体 par=3 并发准入与推演一致性；cpu_hist_peak 同步隔离
        now = self.hosts.now()
        self.hosts.usage("u", [
            usage_row("exp_light_s0", "p", now - 2000, now - 1400, tag="batch_a", gpus=["GPU-a"],
                      ram_peak=14.0, vram_peak=6144.0, cores_peak=1.5, min=20.0),
            usage_row("exp_heavy_s0", "p", now - 1300, now - 1240, tag="batch_a", rc="1", oom="ram", gpus=["GPU-a"],
                      ram_peak=56.0, vram_peak=32768.0, cores_peak=12.0, est={"ram": 50.0, "vram": 30.0}),
        ])
        self.hosts.queues({"q1": [
            "# labmon: par=3",
            "exp_light_s1|true   # tag=batch_a est_min=20",
            "exp_light_s2|true   # tag=batch_a est_min=20",
            "exp_light_s3|true   # tag=batch_a est_min=20",
        ]}, project="p")
        self.hosts.register("t", "q1", "p")
        w = self.w
        w.info = {"gpus": [{"i": 0, "uuid": "GPU-a", "name": "A100", "total": 49152.0, "free": 48000.0}],
                  "mem": {"limit": 64.0, "anon": 0.0}, "cpu_quota": 16.0}
        w.reload_hist()
        qs = w.registry()
        w.queue_durs(qs)
        # 1. 真放行与推演共用 estimate：轻变体均按 14 * 1.1 = 15.4 GiB 记账，3 行同时满足 64 - 8 = 56 GiB 内存空间
        reqs = [w.prep(r, now, {}) for r in w.requests(qs, False)[1]]
        self.assertEqual([r["name"] for r in reqs], ["exp_light_s1", "exp_light_s2", "exp_light_s3"])
        self.assertTrue(all(r["est"]["ram"] == 15.4 and "同 tag 同名" in r["est"]["ram_src"] for r in reqs))
        snap = w.snapshot({})
        placed = []
        def _place_sim(r):
            x = w.as_job(r)
            cs, why, res = self.m.place(x, snap, now)
            if cs is None:
                return why, res
            placed.append(r["name"])
            snap["jobs"].append(self.m.acct_job(x, cs, now, now + 1200, snap["cpu_cap"], self.m.snap_ngpus(snap)))
            return None
        left = self.m.admit(reqs, set(), self.m.POLICY, {}, now, _place_sim)
        self.assertEqual(placed, ["exp_light_s1", "exp_light_s2", "exp_light_s3"])
        self.assertEqual(left, [])
        # 2. forecast 推演与 admit 一致：3 行轻变体均在 now 时刻并发排上
        w.forecast(qs, reqs, {}, now, self.m.POLICY)
        lanes = w.plan["lanes"]
        self.assertEqual(len(lanes), 1)
        self.assertIsNone(lanes[0]["stuck"])
        self.assertEqual([(j["name"], j["t0"]) for j in lanes[0]["jobs"]],
                         [("exp_light_s1", round(now)), ("exp_light_s2", round(now)), ("exp_light_s3", round(now))])
        # 3. cpu_hist_peak 优先取 (tag, base_name)，不被同 tag 重变体高核峰值掩盖
        self.hosts.usage("u", [
            usage_row("exp_light_s0", "p", now - 2000, now - 1400, tag="batch_a", gpus=["GPU-a"],
                      ram_peak=14.0, vram_peak=6144.0, cores_peak=1.5, min=20.0),
            usage_row("exp_heavy_s1", "p", now - 1200, now - 600, tag="batch_a", gpus=["GPU-a"],
                      ram_peak=50.0, vram_peak=32768.0, cores_peak=12.0, min=20.0),
        ])
        w.reload_hist()
        self.assertEqual(w.cpu_hist_peak({"project": "p", "name": "exp_light_s1", "tag": "batch_a"}), 1.5)
        self.assertEqual(w.cpu_hist_peak({"project": "p", "name": "exp_new_s0", "tag": "batch_a"}), 12.0)

    def test_estimate_coarse_hint_guard_vram_and_ram(self):
        # #785：跨模型复用同 tag（或换新 tag 复用常见任务名）时，无自身 tag_name 精确历史且显式 vram=/ram= 显著高于粗粒度旧历史
        # （vram >= 2×hist 且差值 >= 4 GiB；ram >= 2×hist 且差值 >= 8 GiB）时按显式提示值保守估算；跑出首条自身实测即自动切回 tag_name
        q = dict(root="/r", queue="jobs/q.txt", tag="shared_tag", gpus=["GPU-a"])
        hist = [usage_row("light_s0", "p", 100, 700, ram_peak=1.5, vram_peak=600.0, gpu_util=42, **q)]  # hv=0.64, hr=1.65
        mk = lambda name="heavy_s0", **kw: dict({"project": "p", "name": name, "tag": "shared_tag",
                                                 "ram": 0.0, "vram": 0.0, "root": "/r", "queue": "jobs/q.txt"}, **kw)  # noqa: E731
        # 1. 同 tag 粗粒度回退：vram=11 触发保守保护（util 置空，ram 未达门槛仍按同 tag 历史 1.65）
        e_v = self.m.estimate(hist, mk(vram=11.0, ram=8.0))
        self.assertEqual(e_v["vram"], 11.0)
        self.assertTrue(self.m.is_hint_src(e_v["src"]))
        self.assertIn("显著高于同 tag 历史", e_v["src"])
        self.assertIsNone(e_v["util"])
        self.assertEqual((e_v["ram"], e_v["ram_src"]), (1.65, "同 tag 近 1 次峰值 ×1.1"))  # 8.0 - 1.65 = 6.35 < 8.0 不误伤
        # 2. 显存阈值边界：差值不足 4 GiB 不触发，刚好 4 GiB 且 >= 2× 触发
        e_below_diff = self.m.estimate(hist, mk(vram=4.5))   # 4.5 - 0.64 = 3.86 < 4.0
        self.assertEqual((e_below_diff["vram"], e_below_diff["src"], e_below_diff["util"]), (0.64, "同 tag 近 1 次峰值 ×1.1", 42))
        e_exact_diff = self.m.estimate(hist, mk(vram=4.64))  # 4.64 - 0.64 = 4.0 且 >= 1.28
        self.assertEqual(e_exact_diff["vram"], 4.64)
        self.assertTrue(self.m.is_hint_src(e_exact_diff["src"]))
        # 倍率不足 2×（旧估 6.0 GiB，vram=11.9 < 12.0）不触发；刚好 12.0 触发
        h_mid = [usage_row("mid_s0", "p", 100, 700, ram_peak=10.0, vram_peak=5585.45, **q)]  # hv=6.0, hr=11.0
        self.assertEqual(self.m.estimate(h_mid, mk(vram=11.9))["vram"], 6.0)
        self.assertEqual(self.m.estimate(h_mid, mk(vram=12.0))["vram"], 12.0)
        self.assertTrue(self.m.is_hint_src(self.m.estimate(h_mid, mk(vram=12.0))["src"]))
        # 3. 内存对称保护阈值边界（倍率 2× 且差值 8 GiB）：ram=16 触发，21.9 < 2×11 不触发，22.0 触发
        e_r = self.m.estimate(hist, mk(ram=16.0))
        self.assertEqual(e_r["ram"], 16.0)
        self.assertTrue(self.m.is_hint_src(e_r["ram_src"]))
        self.assertEqual(e_r["vram"], 0.64)                  # 逐项独立：未写 vram= 照用同 tag 历史
        self.assertEqual(self.m.estimate(h_mid, mk(ram=21.9))["ram"], 11.0)
        self.assertEqual(self.m.estimate(h_mid, mk(ram=22.0))["ram"], 22.0)
        self.assertTrue(self.m.is_hint_src(self.m.estimate(h_mid, mk(ram=22.0))["ram_src"]))
        # 4. 换新 tag 复用常见任务名（有 tag 但 tag_name/tag 均空，回退 name 档）：触发保守保护
        e_name_with_tag = self.m.estimate(hist, mk(name="light_s9", tag="new_heavy_tag", vram=11.0, ram=16.0))
        self.assertEqual((e_name_with_tag["vram"], e_name_with_tag["ram"]), (11.0, 16.0))
        self.assertIn("显著高于同名历史", e_name_with_tag["src"])
        self.assertIn("显著高于同名历史", e_name_with_tag["ram_src"])
        # 5. 无 tag 任务以 name 档为最细粒度自身历史：绝不触发保守保护（防老清单永不收敛）
        e_notag = self.m.estimate(hist, mk(name="light_s9", tag=None, vram=11.0, ram=16.0))
        self.assertEqual((e_notag["vram"], e_notag["src"]), (0.64, "同名 近 1 次峰值 ×1.1"))
        self.assertEqual((e_notag["ram"], e_notag["ram_src"]), (1.65, "同名 近 1 次峰值 ×1.1"))
        # 6. 自动收敛：一旦该 tag_name 跑出首条自身实测（即便实测远小于 vram=/ram=），立刻切回 tag_name 实测历史
        hist_conv = hist + [usage_row("heavy_s0", "p", 800, 1400, ram_peak=2.0, vram_peak=1024.0, gpu_util=77, **q)]
        e_conv = self.m.estimate(hist_conv, mk(name="heavy_s1", vram=11.0, ram=16.0))
        self.assertEqual((e_conv["vram"], e_conv["src"], e_conv["util"]), (1.1, "同 tag 同名 近 1 次峰值 ×1.1", 77))
        self.assertEqual((e_conv["ram"], e_conv["ram_src"]), (2.2, "同 tag 同名 近 1 次峰值 ×1.1"))
        # 7. OOM 下限优先级：高于保守提示值的 OOM 下限仍兜底生效，低于的取保守提示值
        hist_oom_hi = hist + [usage_row("other_s0", "p", 800, 860, rc="1", oom="vram",
                                        est={"vram": 10.0, "ram": 2.0}, **q)]   # floor=20.0 > 11.0
        e_oom_hi = self.m.estimate(hist_oom_hi, mk(vram=11.0))
        self.assertEqual(e_oom_hi["vram"], 20.0)
        self.assertIn("上次 OOM", e_oom_hi["src"])
        hist_oom_lo = hist + [usage_row("other_s0", "p", 800, 860, rc="1", oom="vram",
                                        est={"vram": 2.5, "ram": 2.0}, **q)]    # floor=5.0 < 11.0
        e_oom_lo = self.m.estimate(hist_oom_lo, mk(vram=11.0))
        self.assertEqual(e_oom_lo["vram"], 11.0)
        self.assertTrue(self.m.is_hint_src(e_oom_lo["src"]))
        # 8. 特殊旧记录边界：vram_peak=0 触发保守保护；无 vram_peak 旧记录且仅 ram= 触发时 out["src"] 不为 None
        hist_zero = [usage_row("cpu_s0", "p", 100, 700, ram_peak=1.0, vram_peak=0.0, gpus=[], tag="shared_tag", root="/r", queue="jobs/q.txt")]
        self.assertEqual(self.m.estimate(hist_zero, mk(vram=4.0))["vram"], 4.0)
        hist_no_vram = [usage_row("legacy_s0", "p", 100, 700, ram_peak=1.0, vram_peak=None, **q)]
        e_nv = self.m.estimate(hist_no_vram, mk(vram=0.0, ram=16.0))
        self.assertEqual((e_nv["ram"], e_nv["vram"]), (16.0, 0.0))
        self.assertEqual(e_nv["src"], "同 tag 近 1 次峰值 ×1.1")
        # 9. 与 reset-hist 交互：局部清掉重变体自身历史后回退同 tag 轻变体时，保守保护接住；整 tag 清掉则回纯“提示值”
        resets_local = [{"project": "p", "tag": "shared_tag", "name": "heavy", "t": 1500.0}]
        e_rl = self.m.estimate(hist_conv, mk(name="heavy_s2", vram=11.0, ram=16.0), resets=resets_local)
        self.assertEqual((e_rl["vram"], e_rl["ram"]), (11.0, 16.0))
        self.assertIn("显著高于同 tag 历史", e_rl["src"])
        resets_tag = [{"project": "p", "tag": "shared_tag", "name": None, "t": 1500.0}]
        e_rt = self.m.estimate(hist_conv, mk(name="heavy_s2", vram=11.0, ram=16.0), resets=resets_tag)
        self.assertEqual((e_rt["vram"], e_rt["src"], e_rt["ram"], e_rt["ram_src"]), (11.0, "提示值", 16.0, "提示值"))

    def test_coarse_hint_guard_fit_admit_forecast_par_more_and_convergence(self):
        # #785 真实上游多主机集成：fit / fit_list / place / forecast / par_more / status.json 全部共用唯一 estimate()，零分叉
        now = self.hosts.now()
        self.hosts.usage("u", [
            usage_row("light_s0", "p", now - 2000, now - 1400, tag="exp", gpus=["GPU-a"],
                      ram_peak=1.2, vram_peak=600.0, cores_peak=2.0, min=10.0),
        ])
        self.hosts.queues({
            "q1": [
                "# labmon: par=3",
                "heavy_s0|true   # tag=exp vram=13 ram=16 est_min=20",
                "heavy_s1|true   # tag=exp vram=13 ram=16 est_min=20",
                "heavy_s2|true   # tag=exp vram=13 ram=16 est_min=20",
            ],
            "q_huge": [
                "huge_v|true   # tag=exp vram=30 ram=4 est_min=10",
                "huge_r|true   # tag=exp vram=2 ram=100 est_min=10",
            ],
        }, project="p")
        self.hosts.register("t", "q1", "p")
        self.hosts.register("t", "q_huge", "p")
        w = self.w
        # 主机 t 有 2 张 24 GiB 卡（卡 0 已在跑 1 个 1 GiB 轻任务，卡 1 空着），64 GiB 内存，16 核
        w.info = {"gpus": [{"i": 0, "uuid": "GPU-0", "name": "RTX4090", "total": 24576.0, "free": 23500.0},
                           {"i": 1, "uuid": "GPU-1", "name": "RTX4090", "total": 24576.0, "free": 24500.0}],
                  "mem": {"limit": 64.0, "anon": 1.0}, "cpu_quota": 16.0}
        w.running = {"run:light": {"key": "run:light", "lane": "other", "kind": "queue", "pid": 12345, "name": "light_s1", "project": "p",
                                   "t0": now - 300, "gpus": ["GPU-0"], "ngpu": 1, "excl": None, "tag": "exp",
                                   "est": {"vram": 0.64, "src": "同 tag 同名 近 1 次峰值 ×1.1", "ram": 1.32, "ram_src": "同 tag 同名 近 1 次峰值 ×1.1",
                                           "cpus": 2, "cpu_src": "提示值"},
                                   "use": {"vram": {"GPU-0": 600.0}, "ram": 1.2, "cores": 1.0}}}
        w.reload_hist()
        qs = w.registry()
        q1 = next(q for q in qs if os.path.basename(q["root"]) == "q1")
        w.queue_durs(qs)
        # 1. 真放行 prep、qest、fit 三处估算 100% 一致
        reqs = [w.prep(r, now, {}) for r in w.requests(qs, False)[1]]
        heavy_reqs = [r for r in reqs if r["name"].startswith("heavy_")]
        self.assertEqual([r["name"] for r in heavy_reqs], ["heavy_s0", "heavy_s1", "heavy_s2"])
        for r in heavy_reqs:
            self.assertEqual((r["est"]["vram"], r["est"]["ram"]), (13.0, 16.0))
            self.assertTrue(self.m.is_hint_src(r["est"]["src"]))
            self.assertEqual(r["est"], w.qest[q1["key"]][r["name"]])
        # 2. card_need / ram_need 对超整卡/超容器的保守提示值不封顶，直接判 nofit
        snap = w.snapshot({})
        for r in reqs:
            if r["name"] == "huge_v":
                self.assertIn("放不下", self.m.nofit(w.as_job(r), snap) or "")
            elif r["name"] == "huge_r":
                self.assertIn("放不下", self.m.nofit(w.as_job(r), snap) or "")
        # 3. 真放行 place：24 GiB 卡按 13+1=14 GiB 占位，卡 0 剩 22.9 GiB 放 1 条、卡 1 空放 1 条，第 3 条必须等（绝不按 0.64 GiB 连放 3 条）
        placed = []
        for r in heavy_reqs:
            x = w.as_job(r)
            cs, _, _ = self.m.place(x, snap, now)
            if cs is not None:
                placed.append((r["name"], cs[0]["i"]))
                snap["jobs"].append(self.m.acct_job(x, cs, now, now + 1200, snap["cpu_cap"], self.m.snap_ngpus(snap)))
        self.assertEqual(len(placed), 2)
        # 4. forecast 推演与真放行零分叉：heavy_s0/s1 在 now 并发，heavy_s2 排到之后
        w.forecast([q1], heavy_reqs, {}, now, self.m.POLICY)
        lane = next(ln for ln in w.plan["lanes"] if ln.get("root") == q1["root"])
        t0s = {j["name"]: j["t0"] for j in lane["jobs"]}
        self.assertEqual(t0s["heavy_s0"], round(now))
        self.assertEqual(t0s["heavy_s1"], round(now))
        self.assertGreater(t0s["heavy_s2"], round(now))
        # 5. par_more 调 par 提示经 is_hint_src 走 solo_cards：卡 0 非空不叠跑，仅空卡 1 能多放 1 条（不放 2 条）
        q_full = {"key": q1["key"], "kind": "queue", "project": "p", "allowed": None, "par": 1, "since": now,
                  "jobs": [w.as_job(r) for r in heavy_reqs]}
        more = w.par_more({q1["key"]: q_full}, w.snapshot({}), now, [0, 1], False)
        self.assertEqual(more[q1["key"]], 1)
        # 6. worker fit（通过真实 write_status → fit_snapshot 上游契约）：卡 0 非空跳过，heavy_s0 放空卡 1，heavy_s1 因无自身实测拒放且写明保守原因
        w.write_status(qs, [dict(r, why="vram") for r in heavy_reqs], {}, self.m.POLICY, {}, now)
        st = json.loads(Path(w.p.status).read_text())
        self.assertEqual(st["waiting"][0]["est"]["vram"], 13.0)
        self.assertTrue(self.m.is_hint_src(st["waiting"][0]["est"]["src"]))
        fh = self.m.FitHost("t", st, w.hist, {}, resets=getattr(w, "hist_resets", None))
        r0, e0, x0 = fh.req(dict(q1, _host="t"), "heavy_s0", "true   # tag=exp vram=13 ram=16 est_min=20", None)
        say0, why0 = fh.open(r0, e0, x0, now)
        self.assertIsNotNone(say0)
        self.assertIsNone(why0)
        self.assertEqual(fh.lanes, [("heavy_s0", [1])])       # 跳过在跑轻任务的卡 0，只放空卡 1
        r1, e1, x1 = fh.req(dict(q1, _host="t"), "heavy_s1", "true   # tag=exp vram=13 ram=16 est_min=20", None)
        say1, why1 = fh.open(r1, e1, x1, now)
        self.assertIsNone(say1)
        self.assertIn("显著高于同 tag 历史", why1)
        self.assertIn("没有自身实测的只放空卡", why1)
        # 7. 跨机跑出首条自身实测后自动收敛：主机 u 写入 heavy_s0 实测 5 GiB / 6 GiB，主机 t 立刻切回 tag_name 实测并恢复同卡并发
        self.hosts.usage("u", [
            usage_row("light_s0", "p", now - 2000, now - 1400, tag="exp", gpus=["GPU-a"],
                      ram_peak=1.2, vram_peak=600.0, cores_peak=2.0, min=10.0),
            usage_row("heavy_s0", "p", now - 1300, now - 700, tag="exp", gpus=["GPU-a"],
                      ram_peak=6.0, vram_peak=5120.0, cores_peak=2.0, min=10.0),
        ])
        w.reload_hist()
        w.queue_durs(qs)
        reqs2 = [w.prep(r, now, {}) for r in w.requests(qs, False)[1] if r["name"].startswith("heavy_")]
        for r in reqs2:
            self.assertEqual((r["est"]["vram"], r["est"]["ram"]), (5.5, 6.6))
            self.assertFalse(self.m.is_hint_src(r["est"]["src"]))
            self.assertEqual(r["est"]["src"], "同 tag 同名 近 1 次峰值 ×1.1")
        w.forecast([q1], reqs2, {}, now, self.m.POLICY)
        lane2 = next(ln for ln in w.plan["lanes"] if ln.get("root") == q1["root"])
        t0s2 = {j["name"]: j["t0"] for j in lane2["jobs"]}
        self.assertEqual(t0s2, {"heavy_s0": round(now), "heavy_s1": round(now), "heavy_s2": round(now)})

    def test_estimate_coarse_hint_guard_perf_regression(self):
        # #785 性能回归断言：5000 行多 tag 历史 × 100 条混合请求，冷算后 1000 次热调用 100% 命中 HistIndex.est 缓存（0 次额外 peak_rows）
        hist = [usage_row("light_%d_s%d" % (i % 30, i % 5), "p%d" % (i % 6), 1000 + i * 10, 1500 + i * 10,
                          tag="t%d" % (i % 15), root="/r%d" % (i % 6), queue="jobs/q%d.txt" % (i % 3),
                          gpus=["GPU-0"], vram_peak=600.0 + (i % 4) * 50, ram_peak=1.5 + (i % 3) * 0.2)
                for i in range(5000)]
        reqs = [{"project": "p%d" % (i % 6), "name": "heavy_new_%d_s0" % i, "tag": "t%d" % (i % 15),
                 "root": "/r%d" % (i % 6), "queue": "jobs/q%d.txt" % (i % 3),
                 "vram": 11.0 if i % 2 == 0 else 2.0, "ram": 16.0 if i % 3 == 0 else 4.0}
                for i in range(100)]
        calls = [0]
        real_pr = self.m.sched.peak_rows
        def counted(*a, **kw):
            calls[0] += 1
            return real_pr(*a, **kw)
        with mock.patch.object(self.m.sched, "peak_rows", counted):
            for r in reqs:
                e = self.m.estimate(hist, r)
                self.assertEqual(e["vram"], 11.0 if r["vram"] == 11.0 else round(1.1 * 750.0 / 1024.0, 2))
            cold_calls = calls[0]
            self.assertGreater(cold_calls, 0)
            t0 = time.monotonic()
            for _ in range(10):
                for r in reqs:
                    self.m.estimate(hist, r)
            hot_dt = time.monotonic() - t0
            self.assertEqual(calls[0], cold_calls)     # 热缓存 100% 命中，零重复扫描
            self.assertLess(hot_dt, 0.5)               # 1000 次热调用充足余量上限（实测约 4ms）

    def test_estimate_outlier_drop_and_boundaries(self):
        # #294：内存/显存连续 3 次跑成功且非 OOM 峰值均严格低于窗口最大值 50%（且期间及之后无同资源 OOM）时淘汰旧离群高点；
        # 覆盖：56→14 连续 3 次滑出、仅 1-2 次不滑出、刚好 50% 不滑出、中间穿插高点重置、非 OOM 失败高点兜底、
        # 近期 OOM（瘦身后/瘦身中/瘦身前）边界、多卡单卡显存折算、与 #282 协同、以及 cores_peak 不受影响
        q = dict(root="/r", queue="jobs/q.txt", tag="leakfix", gpus=["GPU-a"])
        r = {"project": "p", "name": "train_s9", "tag": "leakfix", "ram": 0.0, "vram": 0.0, "root": "/r", "queue": "jobs/q.txt"}
        ok = lambda i, ram, vram=8192.0, **kw: usage_row("train_s%d" % i, "p", 100 * i, 100 * i + 600, ram_peak=ram, vram_peak=vram, **dict(q, **kw))  # noqa: E731
        # 1. 仅 1-2 次瘦身（56 → 14×2）：不淘汰旧高点
        h2 = [ok(0, 56.0), ok(1, 14.0), ok(2, 14.0)]
        e2 = self.m.estimate(h2, r)
        self.assertEqual((e2["ram"], e2["ram_src"]), (61.6, "同 tag 同名 近 3 次峰值 ×1.1"))
        # 2. 连续 3 次瘦身（56 → 14×3）：自动滑出旧高点，按 14 × 1.1 = 15.4 估
        h3 = h2 + [ok(3, 14.0)]
        e3 = self.m.estimate(h3, r)
        self.assertEqual((e3["ram"], e3["ram_src"]), (15.4, "同 tag 同名 近 3 次峰值 ×1.1"))
        # 第 4 次正常波动（56 → 16, 14, 14, 14）：保留瘦身后全部 4 条连续低峰，不提前丢掉 16
        h4 = [ok(0, 56.0), ok(1, 16.0), ok(2, 14.0), ok(3, 14.0), ok(4, 14.0)]
        e4 = self.m.estimate(h4, r)
        self.assertEqual((e4["ram"], e4["ram_src"]), (17.6, "同 tag 同名 近 4 次峰值 ×1.1"))
        # 3. 刚好 50%（56 → 28×3）：不满足严格低于 50%，不淘汰
        e_half = self.m.estimate([ok(0, 56.0), ok(1, 28.0), ok(2, 28.0), ok(3, 28.0)], r)
        self.assertEqual(e_half["ram"], 61.6)
        # 4. 中间穿插高点（56 → 14 → 40 → 14 → 14）：重置计数，仅 2 次连续低峰不淘汰；再补 1 次 14 后连续 3 次滑出
        h_mid = [ok(0, 56.0), ok(1, 14.0), ok(2, 40.0), ok(3, 14.0), ok(4, 14.0)]
        self.assertEqual(self.m.estimate(h_mid, r)["ram"], 61.6)
        self.assertEqual(self.m.estimate(h_mid + [ok(5, 14.0)], r)["ram"], 15.4)
        # 5. 低峰后穿插跑满 5 分钟但非 OOM 失败的高点（40 GiB）：#134 失败峰值只能抬高，不淘汰
        fail_hi = usage_row("train_s10", "p", 1000, 1600, rc="1", ram_peak=40.0, vram_peak=8192.0, **q)
        self.assertEqual(self.m.estimate(h3 + [fail_hi], r)["ram"], 61.6)
        # 6. 近期 OOM 边界：
        # 6a. 瘦身 3 次后发生内存 OOM：不淘汰旧高点，且 OOM 下限仍兜底
        oom_low = usage_row("train_s4", "p", 500, 560, rc="1", oom="ram", ram_peak=16.0, est={"ram": 15.4, "vram": 8.8}, **q)
        e_oom_after = self.m.estimate(h3 + [oom_low], r)
        self.assertEqual(e_oom_after["ram"], 61.6)                                       # 旧高点未被淘汰（61.6 > floor 30.8）
        oom_hi = usage_row("train_s4", "p", 500, 560, rc="1", oom="ram", ram_peak=60.0, est={"ram": 40.0, "vram": 8.8}, **q)
        e_oom_floor = self.m.estimate(h3 + [oom_hi], r)
        self.assertEqual(e_oom_floor["ram"], 80.0)                                       # OOM 下限 80.0 兜底
        self.assertIn("上次 OOM", e_oom_floor["ram_src"])
        # 6b. 瘦身中间夹杂内存 OOM（56 → 14 → OOM → 14×2）：OOM 后仅 2 次成功，不淘汰旧高点
        h_mid_oom = [ok(0, 56.0), ok(1, 14.0), oom_low, ok(2, 14.0), ok(3, 14.0)]
        self.assertEqual(self.m.estimate(h_mid_oom, r)["ram"], 61.6)
        # 6c. 修复 OOM 后连续 3 次瘦身（56 → OOM → 14×3）：正常滑出旧高点并解除 OOM 下限
        h_fix_oom = [ok(0, 56.0), oom_hi, ok(1, 14.0), ok(2, 14.0), ok(3, 14.0)]
        e_fix_oom = self.m.estimate(h_fix_oom, r)
        self.assertEqual((e_fix_oom["ram"], e_fix_oom["ram_src"]), (15.4, "同 tag 同名 近 3 次峰值 ×1.1"))
        # 6d. 跨资源 OOM 隔离：vram OOM 不阻断 ram 的连续 3 次瘦身
        oom_vram = usage_row("train_s4", "p", 500, 560, rc="1", oom="vram", ram_peak=14.0, vram_peak=40960.0, est={"ram": 15.4, "vram": 32.0}, **q)
        e_cross = self.m.estimate(h3 + [oom_vram], r)
        self.assertEqual(e_cross["ram"], 15.4)
        self.assertEqual(e_cross["vram"], 64.0)
        # 7. 显存 vram_peak 连续瘦身（含多卡单卡 GiB 折算：2 卡 80 GiB = 每卡 40 GiB → 1 卡 12 GiB × 3）
        hv = [
            ok(0, 14.0, vram=81920.0, gpus=["GPU-a", "GPU-b"]),                          # 每卡 40 GiB
            ok(1, 14.0, vram=12288.0, gpus=["GPU-a"]),                                   # 每卡 12 GiB (< 20 GiB)
            ok(2, 14.0, vram=12288.0, gpus=["GPU-a"]),
        ]
        self.assertEqual(self.m.estimate(hv, r)["vram"], 44.0)                           # 仅 2 次不滑出
        hv.append(ok(3, 14.0, vram=12288.0, gpus=["GPU-a"]))
        ev = self.m.estimate(hv, r)
        self.assertEqual((ev["vram"], ev["src"]), (13.2, "同 tag 同名 近 3 次峰值 ×1.1"))
        # 8. 与 #282 协同：同 tag 重变体高点及 OOM 不干扰已瘦身的轻变体，重变体自身也不误降
        heavy_hi = usage_row("heavy_s0", "p", 50, 650, ram_peak=58.0, vram_peak=32768.0, **q)
        heavy_oom = usage_row("heavy_s1", "p", 700, 760, rc="1", oom="ram", ram_peak=60.0, est={"ram": 60.0, "vram": 36.0}, **q)
        self.assertEqual(self.m.estimate([heavy_hi] + h3 + [heavy_oom], r)["ram"], 15.4)
        self.assertEqual(self.m.estimate([heavy_hi] + h3 + [heavy_oom], dict(r, name="heavy_s2"))["ram"], 120.0)
        # 9. cores_peak 不触发硬资源离群淘汰（保持近 HIST_N 次窗口）
        hc = [ok(0, 14.0, cores_peak=10.0), ok(1, 14.0, cores_peak=2.0), ok(2, 14.0, cores_peak=2.0), ok(3, 14.0, cores_peak=2.0)]
        self.assertEqual(self.m.estimate(hc, r)["cpus"], 11)

    def test_outlier_drop_admit_forecast_and_multi_host(self):
        # #294：多主机（Hosts）跨机历史下，56→14 GiB 仅 2 次瘦身仍被旧高点阻塞并发，连续 3 次成功后 admit 真放行与 forecast 推演一致并发
        now = self.hosts.now()
        self.hosts.queues({"q1": [
            "# labmon: par=3",
            "train_s10|true   # tag=leakfix est_min=20",
            "train_s11|true   # tag=leakfix est_min=20",
            "train_s12|true   # tag=leakfix est_min=20",
        ]}, project="p")
        self.hosts.register("t", "q1", "p")
        w = self.w
        w.info = {"gpus": [{"i": 0, "uuid": "GPU-a", "name": "A100", "total": 49152.0, "free": 48000.0}],
                  "mem": {"limit": 64.0, "anon": 0.0}, "cpu_quota": 16.0}
        # 阶段 1：另一主机 u 上有 1 次 56 GiB 旧尖峰 + 2 次 14 GiB 瘦身（不足 3 次）→ 记账 61.6 GiB（封顶 56 GiB），只放得下 1 条
        self.hosts.usage("u", [
            usage_row("train_s0", "p", now - 4000, now - 3400, tag="leakfix", gpus=["GPU-a"], ram_peak=56.0, vram_peak=6144.0, cores_peak=2.0, min=20.0),
            usage_row("train_s1", "p", now - 3000, now - 2400, tag="leakfix", gpus=["GPU-a"], ram_peak=14.0, vram_peak=6144.0, cores_peak=2.0, min=20.0),
            usage_row("train_s2", "p", now - 2000, now - 1400, tag="leakfix", gpus=["GPU-a"], ram_peak=14.0, vram_peak=6144.0, cores_peak=2.0, min=20.0),
        ])
        w.reload_hist()
        qs = w.registry()
        w.queue_durs(qs)
        reqs2 = [w.prep(r, now, {}) for r in w.requests(qs, False)[1]]
        self.assertTrue(all(r["est"]["ram"] == 61.6 for r in reqs2))
        snap2 = w.snapshot({})
        placed2 = []
        def _run_admit(reqs, snap, placed):
            def _place_sim(r):
                x = w.as_job(r)
                cs, why, res = self.m.place(x, snap, now)
                if cs is None:
                    return why, res
                placed.append(r["name"])
                snap["jobs"].append(self.m.acct_job(x, cs, now, now + 1200, snap["cpu_cap"], self.m.snap_ngpus(snap)))
                return None
            return self.m.admit(reqs, set(), self.m.POLICY, {}, now, _place_sim)
        _run_admit(reqs2, snap2, placed2)
        self.assertEqual(placed2, ["train_s10"])
        w.forecast(qs, reqs2, {}, now, self.m.POLICY)
        self.assertEqual([j["t0"] == round(now) for j in w.plan["lanes"][0]["jobs"]], [True, False, False])
        # 阶段 2：再完成第 3 次 14 GiB 瘦身（跨主机落盘）→ 旧高点滑出，按 15.4 GiB 记账，3 条同时在 now 并发放行且 forecast 一致
        self.hosts.usage("u", [
            usage_row("train_s0", "p", now - 4000, now - 3400, tag="leakfix", gpus=["GPU-a"], ram_peak=56.0, vram_peak=6144.0, cores_peak=2.0, min=20.0),
            usage_row("train_s1", "p", now - 3000, now - 2400, tag="leakfix", gpus=["GPU-a"], ram_peak=14.0, vram_peak=6144.0, cores_peak=2.0, min=20.0),
            usage_row("train_s2", "p", now - 2000, now - 1400, tag="leakfix", gpus=["GPU-a"], ram_peak=14.0, vram_peak=6144.0, cores_peak=2.0, min=20.0),
            usage_row("train_s3", "p", now - 1000, now - 400, tag="leakfix", gpus=["GPU-a"], ram_peak=14.0, vram_peak=6144.0, cores_peak=2.0, min=20.0),
        ])
        w.reload_hist()
        w.queue_durs(qs)
        reqs3 = [w.prep(r, now, {}) for r in w.requests(qs, False)[1]]
        self.assertTrue(all(r["est"]["ram"] == 15.4 for r in reqs3))
        snap3 = w.snapshot({})
        placed3 = []
        left3 = _run_admit(reqs3, snap3, placed3)
        self.assertEqual(placed3, ["train_s10", "train_s11", "train_s12"])
        self.assertEqual(left3, [])
        w.forecast(qs, reqs3, {}, now, self.m.POLICY)
        self.assertEqual([(j["name"], j["t0"]) for j in w.plan["lanes"][0]["jobs"]],
                         [("train_s10", round(now)), ("train_s11", round(now)), ("train_s12", round(now))])

    def test_estimate_failed_runs_only_raise(self):
        # #134：跑满 5 分钟后失败（没标 oom）的峰值没跑完、只是下限：不占近 5 次的名额，只能抬高；以前近 5 次全是这种失败时估计掉到它们的小峰值
        q = dict(root="/r", queue="jobs/q.txt", tag="sm", gpus=["GPU-a"])
        r = {"project": "p", "name": "vit_s9", "tag": "sm", "ram": 0.0, "vram": 0.0, "root": "/r", "queue": "jobs/q.txt"}
        hist = [usage_row("vit_s%d" % i, "p", 100 * i, 100 * i + 600, vram_peak=18432.0, ram_peak=4.0, **q) for i in range(3)]
        fail = [usage_row("vit_s%d" % (10 + i), "p", 1000 + 100 * i, 1600 + 100 * i, rc="1", vram_peak=2048.0, ram_peak=1.0, **q) for i in range(5)]
        e = self.m.estimate(hist + fail, r)
        self.assertEqual((e["vram"], e["ram"], e["src"]), (19.8, 4.4, "同 tag 同名 近 8 次峰值 ×1.1"))
        hi = usage_row("vit_s20", "p", 2000, 2600, rc="1", vram_peak=20480.0, ram_peak=1.0, **q)
        self.assertEqual(self.m.estimate(hist + fail + [hi], r)["vram"], 22.0)          # 失败的峰值更大：照样抬高
        self.assertEqual(self.m.estimate([hi] + hist, r)["vram"], 19.8)                  # 比近 5 次跑成功的都旧：不算
        self.assertEqual(self.m.estimate(fail, r)["vram"], 2.2)                          # 一次也没跑成功：照旧取这几条

    def test_estimate_cpu_order(self):
        # CPU 估计：清单的 cpus= 优先，其次同类近几次 1 分钟峰值核数 ×1.1（期 1 之前的旧行没有 cores_peak，当没有历史），都没有按 1 核
        r = {"project": "pb", "name": "far", "tag": None, "ram": 2.0, "vram": 0.0}
        hist = [dict(usage_row("far", "pb", 0, 600), ram_peak=1.0, host="o")]
        self.assertEqual({k: self.m.estimate(hist, r)[k] for k in ("cpus", "cpu_src")}, {"cpus": 1, "cpu_src": "缺省 1 核"})
        hist.append(dict(usage_row("far", "pb", 0, 600), ram_peak=1.0, cores_peak=3.4, host="o"))
        self.assertEqual({k: self.m.estimate(hist, r)[k] for k in ("cpus", "cpu_src")}, {"cpus": 4, "cpu_src": "同名 近 1 次峰值 ×1.1"})
        self.assertEqual({k: self.m.estimate(hist, dict(r, cpus=2.0))[k] for k in ("cpus", "cpu_src")}, {"cpus": 2, "cpu_src": "提示值"})
        self.assertEqual(self.m.estimate(hist, dict(r, cpus=0))["cpus"], 0)
        self.assertEqual(self.w.prep(self.m.new_req("slot", "s", "pb", "far", id="1", pid=1, ngpu=0, t=time.time()), time.time(), {})["est"]["cpu_src"],
                         "缺省 1 核")                                               # 本机没有这条历史

    def test_estimate_cpu_shrink(self):
        # #91、#292：写了 cpus= 的同类已有 ≥1 次有效历史，且开跑给的核不少于现在写的、按实测峰值 ×1.1 取整至少比声明小 1 核，
        # 没开跑的即连续收敛记账；开跑仍按 cpus= 给（cpu_threads：LABMON_CPUS、线程数不变）
        r = {"project": "pb", "name": "a_s9", "tag": "sm", "ram": 1.0, "vram": 0.0, "cpus": 4.0}
        row = lambda i, pk, give=4, **kw: dict(usage_row("a_s%d" % i, "pb", 100 * i, 100 * i + 600, tag="sm", ram_peak=1.0,   # noqa: E731
                                                         cores_peak=pk, est={"cpus": give, "cpu_src": "提示值"}, give=give), host="o", **kw)
        est = lambda hist, **kw: {k: v for k, v in self.m.estimate(hist, dict(r, **kw)).items() if k.startswith("cpu")}   # noqa: E731
        hist = [row(1, 1.0)]
        self.assertEqual(est(hist), {"cpus": 1, "cpus_set": 4, "cpu_src": "清单 cpus=4 偏大：同 tag 同名 近 1 次峰值 1.0 核 ×1.1（开跑仍给 4 核）"})
        hist += [row(2, 1.2), row(3, 1.1)]
        e = est(hist)
        self.assertEqual(e, {"cpus": 1, "cpus_set": 4, "cpu_src": "清单 cpus=4 偏大：同 tag 同名 近 3 次峰值 1.2 核 ×1.1（开跑仍给 4 核）"})
        self.assertEqual(self.m.cpu_threads(e), 4)
        self.assertEqual(self.w.cpus_for({"est": e}), 4)                               # 导出的 LABMON_CPUS 仍按 cpus=
        self.assertEqual(self.m.cpu_threads({"cpus": 3}), 3)
        # 收小以后跑的行：记账 1 核、给的仍是 4（est 的 cpus_set），峰值照旧低：保持收小，不来回跳
        hist += [dict(row(4, 1.5), est={"cpus": 1, "cpus_set": 4, "cpu_src": "清单 cpus=4 偏大"}, give=4), row(5, 1.0)]
        self.assertEqual(est(hist)["cpus"], 2)                                         # 峰值最大 1.5 ×1.1 取整
        self.assertEqual(est(hist, cpus=8.0), {"cpus": 8, "cpu_src": "提示值"})       # 改大了：旧行给的核比现在写的少，不算证据
        self.assertEqual(est(hist, cpus=2.0), {"cpus": 2, "cpu_src": "提示值"})       # 峰值 1.5 ×1.1 取整 = 2，不比 2 小：不收
        self.assertEqual(est(hist, cpus=0), {"cpus": 0, "cpu_src": "提示值"})          # cpus=0 不记账，不动
        # #292 连续校准：峰值 2.5 过了 4 的一半，但 cpu_from_peak(2.5)=3 仍比 4 少 1 核，照样收敛到 3；峰值 3.3 则 cpu_from_peak(3.3)=4 不收
        self.assertEqual(est(hist + [row(6, 2.5)])["cpus"], 3)
        self.assertEqual(est(hist + [row(6, 3.3)]), {"cpus": 4, "cpu_src": "提示值"})
        self.assertEqual(est([dict(h, est=None, give=None) for h in hist]), {"cpus": 4, "cpu_src": "提示值"})   # 旧行不知道给了几核：不收
        self.assertEqual(est([{k: v for k, v in h.items() if k != "give"} for h in hist]), {"cpus": 4, "cpu_src": "提示值"})   # 没记导出核数的行（#99 之前）：不算证据
        # #99（Codex 审 #97）：按那次实际导出的 LABMON_CPUS 认，不按估计。cpus=8 收小过的任务在配额 2 核的主机上跑，导出的只有 2 核，
        # 峰值被线程数封在 2 附近：不能当“给多了”的证据，否则回到大配额主机时记账被低估
        cut = [dict(row(10 + i, 2.0), est={"cpus": 1, "cpus_set": 8, "cpu_src": "清单 cpus=8 偏大"}, give=2) for i in range(3)]
        self.assertEqual(est(cut, cpus=8.0), {"cpus": 8, "cpu_src": "提示值"})
        self.assertEqual(est([dict(h, give=8) for h in cut], cpus=8.0)["cpus"], 2)      # 同样的峰值、真给了 8 核：照收（2.0 ×1.1 取整）
        self.assertEqual(est(hist, tag=None)["cpu_src"], "清单 cpus=4 偏大：同名 近 5 次峰值 1.5 核 ×1.1（开跑仍给 4 核）")   # 没 tag：按去种子号同名
        self.assertEqual(est(hist + [row(7, 0.5, rc="1", min=1.0)])["cpus"], 2)        # 没跑成功、不满 5 分钟的不算历史
        self.assertEqual(est([dict(h, queue="jobs/other.txt") for h in hist], tag="other", name="b")["cpus"], 4)   # 同队列一档不收（同一份清单里可以是不同任务）

    def test_cpu_shrink_from_live_running_and_peers(self):
        # #292：长任务尚无完赛历史，但同变体在跑满 CPU_LIVE_SHRINK_S（10 分钟）后，排队行按在跑峰值连续收敛记账；
        # 开跑仍按声明值导出 LABMON_CPUS；严格同变体隔离（#282），且支持跨主机 peer_st 与推演 queue_durs 刷新
        now = self.hosts.now()
        q, = self.hosts.queues({"c": ["long_a_s1|echo $LABMON_CPUS > out.txt   # gpus=0 cpus=8 tag=exp"]}, "p")
        for d in (q["state"], q["logs"]):
            os.makedirs(d)
        self.w.info = {"mem": {"limit": 100.0, "used": 5.0, "anon": 5.0}, "cpu_quota": 10.0}
        # 同变体在跑仅 5 分钟（不满 10 分钟）：不收敛排队记账
        live_use = {"t": now, "pk0": now - 300, "pks": [[now - 60, 1.2], [now, 1.2]], "cores": 1.2, "cores_peak": 1.2}
        self.w.running["r0"] = {"key": "r0", "project": "p", "name": "long_a_s0", "tag": "exp", "t0": now - 300, "ngpu": 0, "gpus": [],
                                "est": {"ram": 1.0, "vram": 0.0, "cpus": 8, "cpu_src": "提示值"}, "use": dict(live_use)}
        (name, cmd), = self.m.list_jobs(q)
        mk = lambda: self.w.prep(self.m.new_req("queue", "c", "p", q=q, root=q["root"], queue=q["jobs"],
                                                **dict(self.m.hints(cmd), name=name, cmd=cmd.strip())), now, {})
        r0 = mk()
        self.assertEqual((r0["est"]["cpus"], r0["est"].get("cpus_set")), (8, None))
        # 满 10 分钟稳定观察期：无完赛历史也收敛到 1 核（1.2 * 1.1 取整），开跑仍导出 8 核，queue_durs/forecast 同步刷新
        self.w.running["r0"]["use"]["pk0"] = now - self.m.CPU_LIVE_SHRINK_S
        r1 = mk()
        self.assertEqual((r1["est"]["cpus"], r1["est"]["cpus_set"]), (1, 8))
        self.assertIn("同 tag 同名 在跑 1 个峰值 1.2 核 ×1.1（开跑仍给 8 核）", r1["est"]["cpu_src"])
        self.assertEqual(self.w.cpus_for({"est": r1["est"], "ngpu": 0, "gpus": []}), 8)
        self.w.queue_durs([q])
        self.assertEqual(self.w.qest[q["key"]][name]["cpus"], 1)
        # 同变体在跑峰值抬头至 3.8 核：queue_durs 缓存自动失效并刷新为 4 核（3.8 * 1.1 = 4.18 -> 4）
        self.w.running["r0"]["use"]["cores_peak"] = 3.8
        self.w.queue_durs([q])
        self.assertEqual(self.w.qest[q["key"]][name]["cpus"], 4)
        # #282 变体隔离：同 tag 下不同变体（long_b_s0）在跑满 10 分钟，不得把 long_a_s1 收小
        self.w.running["r0"]["name"] = "long_b_s0"
        self.w.running["r0"]["use"]["cores_peak"] = 1.0
        r_iso = mk()
        self.assertEqual((r_iso["est"]["cpus"], r_iso["est"].get("cpus_set")), (8, None))
        # 跨主机 peer_st 在跑同变体满 10 分钟：配额够（give=8 >= 8）可收敛，小配额主机（give=2 < 8）不收敛（#99 护栏）
        self.w.running.clear()
        peer_job = {"project": "p", "name": "long_a_s0", "tag": "exp", "ngpu": 0, "gpus": [],
                    "est": {"ram": 1.0, "vram": 0.0, "cpus": 8, "cpu_src": "提示值"},
                    "use": {"t": now, "pk0": now - self.m.CPU_LIVE_SHRINK_S, "pks": [[now, 1.5]], "cores": 1.5, "cores_peak": 1.5}}
        self.w.peer_st = {"small": {"info": {"cpu_quota": 2.0, "gpus": []}, "running": [peer_job]}}
        self.assertEqual((mk()["est"]["cpus"], mk()["est"].get("cpus_set")), (8, None))
        self.w.peer_st = {"big": {"info": {"cpu_quota": 16.0, "gpus": []}, "running": [peer_job]}}
        r_peer = mk()
        self.assertEqual((r_peer["est"]["cpus"], r_peer["est"]["cpus_set"]), (2, 8))
        # 回归测试（PR #298 审查阻塞）：同项目同时存在有 tag（str）和无 tag（None）的满 10 分钟在跑任务时，queue_durs 不得因 sorted(None vs str) 抛 TypeError
        notag_job = dict(peer_job, name="plain_s0", tag=None)
        self.w.running["r_notag"] = dict(notag_job, key="r_notag", t0=now - self.m.CPU_LIVE_SHRINK_S)
        self.w.queue_durs([q])
        self.assertEqual(self.w.qest[q["key"]][name]["cpus"], 2)

    def test_cpu_shrunk_admits_but_labmon_cpus_kept(self):
        # #91：清单写 cpus=4、同 tag 近 3 次峰值只有 1 核出头：排队的按 1 核记账（配额 5、别的任务记着 3 核时照样放得下），
        # 开跑导出的 LABMON_CPUS 仍是 4（线程数不因记账收小而变）；判给多给少、超核也按给的 4 核
        q, = self.hosts.queues({"c": ["a_s9|echo $LABMON_CPUS > a.out   # gpus=0 cpus=4 tag=sm"]}, "p")
        for d in (q["state"], q["logs"]):
            os.makedirs(d)
        self.w.info = {"mem": {"limit": 100.0, "used": 5.0, "anon": 5.0}, "cpu_quota": 5.0}
        self.w.hist = [usage_row("a_s%d" % i, "p", 100 * i, 100 * i + 600, tag="sm", ram_peak=1.0, cores_peak=pk,
                                          est={"cpus": 4, "cpu_src": "提示值"}, give=4) for i, pk in ((1, 1.0), (2, 1.2), (3, 1.1))]
        self.w.running["j"] = {"key": "j", "name": "j", "t0": time.time(), "gpus": [], "est": {"ram": 1.0, "vram": 0.0, "cpus": 3}, "use": {"cores": 3.0}}
        (name, cmd), = self.m.list_jobs(q)
        r = self.w.prep(self.m.new_req("queue", "c", "p", q=q, root=q["root"], queue=q["jobs"], **dict(self.m.hints(cmd), name=name, cmd=cmd.strip())),
                        time.time(), {})
        self.assertEqual((r["est"]["cpus"], r["est"]["cpus_set"]), (1, 4))
        self.assertIsNone(self.place(r))                                         # 记 1 核：配额 5 − 在跑 3 核还够
        self.assertIsNotNone(self.place(dict(r, est=dict(r["est"], cpus=4))))    # 按手写的 4 核记就放不下（旧做法）
        del self.w.running["j"]
        self.w.start(q, r, [])
        t = time.time()
        while not Path(q["state"], name + ".rc").exists() and time.time() - t < 10:
            time.sleep(0.05)
        self.assertEqual(Path(q["root"], "a.out").read_text().strip(), "4")
        self.assertIn("CPU 按实测记 1 核（清单 cpus=4", self.m.shrunk_text(r["est"]))
        # 用量行记下那次导出的核数（#99）：按配额封顶后的，cpu_shrink 按它认
        j = self.w.running[q["key"]]
        self.assertEqual(self.w.usage_rec(j, "0", None, False)["give"], 4)
        self.w.info = dict(self.w.info, cpu_quota=2.0)
        self.assertEqual(self.w.usage_rec(dict(j, est={"cpus": 1, "cpus_set": 8}), "0", None, False)["give"], 2)
        self.assertIsNone(self.w.usage_rec(dict(j, est=None), None, None, False)["give"])   # 没开跑就跟着同伴记失败的

    def test_exclusive_host_ignores_idle_supervisor(self):
        # 不用卡、几乎不占 CPU 的常驻任务（等单元的监督进程）：整机独占不等它，也不算打扰；占着 CPU 的照样要等
        os.makedirs(self.m.SLOTS, exist_ok=True)
        self.w.info = {"mem": {"limit": 100.0, "used": 5.0, "anon": 5.0}}
        self.w.running["s"] = {"key": "s", "kind": "slot", "project": "p", "name": "sup", "t0": time.time(), "ngpu": 0, "gpus": [],
                               "est": {"ram": 1.0, "vram": 0.0}, "use": {"ram": 1.0, "cores": 2.0}}
        why, res = self.place(self.req(excl="host"))
        self.assertIn("等主机腾空", why)
        self.w.running["s"]["use"]["cores"] = 0.05
        self.w.excl_hold = {}
        self.assertIsNone(self.place(self.req(excl="host")))
        self.assertTrue(self.m.idle_job(self.w.running["s"]))

    def test_hold_ignores_deadline(self):
        # 截止（续租、约定归还）不挡占位任务：它不占资源，打断了也只是重开后接着等；没估时的普通任务照旧挡
        self.w.ovr = [{"kind": "deadline", "at": time.time() + 600}]
        self.assertIsNone(self.block(self.req(name="hold_x")))
        self.assertIn("没有估时", self.block(self.req(name="u")))
        self.w.ovr = [{"kind": "drain"}]
        self.assertIn("drain", self.block(self.req(name="hold_x")))

    def test_exclusive_hold_dropped_when_blocked(self):
        # 独占任务留着卡、它的项目暂停了（或依赖变成没满足）：留卡放掉，别的项目照常用这张卡
        os.makedirs(self.m.SLOTS, exist_ok=True)
        gpus = self.cards(30000)
        self.w.running["k0"] = {"key": "k0", "kind": "slot", "name": "run0", "project": "pc", "t0": time.time() - 60, "gpus": ["GPU-a"], "use": {},
                                "est": {"vram": 5.0, "ram": 1.0}, "excl": None, "tag": None, "ngpu": 1, "est_min": 2, "deps": [], "deps_any": []}
        ex = self.req(key="ex", project="pa", name="ex", ngpu=1, excl="gpu", est_min=60)
        self.assertEqual(self.place(ex, gpus)[1], True)
        self.assertEqual(list(self.w.excl_hold), ["ex"])
        self.w.ovr = [{"kind": "pause", "target": "pa"}]
        self.w.running.clear()
        ex, ok = self.req(key="ex", project="pa", name="ex", ngpu=1, excl="gpu", est_min=60), self.req(key="ok", project="pb", name="ok", ngpu=1, vram=5.0, est_min=600)
        self.assertEqual(ex["held"][0], "pause")
        self.w.gpu_state([ex, ok])
        self.assertEqual(self.w.excl_hold, {})
        self.assertIsNone(self.place(ok, gpus))

    def test_never_fits_memory(self):
        # 估计值加余量超过容器上限：labmon 的任务全停也放不下，原因写明，不算卡在资源上
        os.makedirs(self.m.SLOTS, exist_ok=True)
        self.w.info = {"mem": {"limit": 122.0, "used": 3.0, "anon": 3.0}}
        why, res = self.place(self.req(ram=113.0))
        self.assertIn("放不下", why)
        self.assertFalse(res)
        self.assertIsNone(self.place(self.req(ram=100.0)))

    def test_slot_duration_from_history(self):
        # 单元拿不到退出码（rc 为空）：续租截止前按单元自己的历史判断，不再一律“没有估时”
        self.w.ovr = [{"kind": "deadline", "at": time.time() + 3600}]
        self.w.hist = [{"name": "u", "project": "p", "rc": None, "kind": "slot", "min": 10.0, "ram_peak": 1.0}]
        self.assertIsNone(self.block(self.req()))
        self.w.hist = []
        self.assertIsNone(self.block(self.req(est_min=20)))

    def test_overrides_expire(self):
        Path(self.w.p.overrides).write_text(json.dumps([{"kind": "drain", "until": time.time() - 1}, {"kind": "focus", "target": "a"}]))
        self.assertEqual([o["kind"] for o in self.w.load_overrides()], ["focus"])
        e = json.loads(Path(self.w.p.events).read_text().splitlines()[0])
        self.assertIn("到期", e["msg"])
        self.assertEqual((e["act"], e["okind"]), ("expire", "drain"))

    def test_global_pause_focus_from_sched(self):
        # #96：看板写来的 sched.json 里项目级的暂停、优先当成同名的临时指令（global），接在这台单独下的后面；过期的跳过、不记事件
        now = time.time()
        Path(self.w.p.overrides).write_text(json.dumps([{"kind": "focus", "target": "a"}]))
        Path(self.w.p.sched).write_text(json.dumps({"weight": {"p": 2}, "pause": {"p": None}, "focus": {"q": now + 600, "old": now - 1}}))
        self.w.ovr = self.w.load_overrides()
        self.assertEqual([(o["kind"], o["target"], bool(o.get("global"))) for o in self.w.ovr], [("focus", "a", False), ("pause", "p", True), ("focus", "q", True)])
        self.assertIn("项目 p 暂停中", self.block(self.req(project="p")))
        self.assertIsNone(self.block(self.req(project="x")))
        self.assertEqual(self.m.ovr_text(self.w.ovr[1]), "暂停 p，无期限，所有主机")
        self.assertEqual(self.events("override"), [])
        self.assertEqual(json.loads(Path(self.w.p.overrides).read_text()), [{"kind": "focus", "target": "a"}])   # 全局的不写进这台的文件
        self.assertEqual(self.w.policy()["w"], {"p": 2.0})

    def test_queue_stop_file_stays_inside_root(self):
        root = self.d / "queue"
        (root / "signals").mkdir(parents=True)
        (root / "escape").symlink_to(self.d, target_is_directory=True)
        outside = self.d / "outside"
        outside.write_text("原内容")
        (root / "signals" / "link").symlink_to(outside)
        (root / "signals" / "stop.tmp").symlink_to(outside)
        for path in ("../outside", str(outside), "escape/outside", "signals/link"):
            j = {"name": "job", "project": "p", "q": {"root": str(root)}, "stop": "file:" + path}
            self.w.stop_job(j)
            self.assertFalse(j.get("stopping"))
            self.assertEqual(outside.read_text(), "原内容")
        j = {"name": "job", "project": "p", "q": {"root": str(root)}, "stop": "file:signals/stop"}
        self.w.stop_job(j)
        self.assertTrue(j["stopping"])
        self.assertIn("停下 p", (root / "signals" / "stop").read_text())
        self.assertEqual(outside.read_text(), "原内容")
        target = root / "signals" / "existing"
        target.write_text("保留")
        linked = root / "signals" / "local"
        linked.symlink_to(target)
        self.w.stop_job(dict(j, stop="file:signals/local"))
        self.assertFalse(linked.is_symlink())
        self.assertIn("停下 p", linked.read_text())
        self.assertEqual(target.read_text(), "保留")
        slot = {"name": "单元", "project": "p", "kind": "slot", "stop": "file:" + str(self.d / "slot-stop")}
        self.w.stop_job(slot)
        self.assertTrue(slot["stopping"])
        self.assertTrue((self.d / "slot-stop").is_file())

    def test_pause_once_stops_then_drops(self):
        # #96：不带 --host 的 pause --now 给各台下“只停一次”（once）：按停法停下这个项目正在跑的；全局暂停随 sched.json 送到之前它照样挡着
        # （Codex P1：停完立刻删，被停的任务下一轮就又放行了），送到了才删、由全局的接着挡；一直没送到的最多挡 ONCE_HOLD_S
        now = time.time()
        Path(self.w.p.overrides).write_text(json.dumps([{"kind": "pause", "target": "p", "now": True, "once": True, "t": now}, {"kind": "drain"}]))
        self.w.running = {"k": {"project": "p", "name": "j"}, "k2": {"project": "x", "name": "j2"}}
        with mock.patch.object(self.w, "stop_job") as stop:
            self.w.ovr = self.w.load_overrides()
            self.assertEqual([c.args[0]["name"] for c in stop.call_args_list], ["j"])
            self.assertEqual([(o["kind"], o.get("once")) for o in self.w.ovr], [("pause", True), ("drain", None)])
            self.w.running = {}
            self.assertIn("项目 p 暂停中", self.block(self.req(project="p")))       # 全局的还没到：照样挡
            Path(self.w.p.sched).write_text(json.dumps({"pause": {"p": None}}))
            ovr = self.w.load_overrides()
            self.assertEqual(stop.call_count, 1)                      # 只停一次
            self.assertEqual([(o["kind"], o.get("global")) for o in ovr], [("drain", None), ("pause", True)])
            self.assertEqual(json.loads(Path(self.w.p.overrides).read_text()), [{"kind": "drain"}])
            Path(self.w.p.sched).write_text("{}")                     # 全局的一直没送到（或先被 resume 了）：最多挡 ONCE_HOLD_S
            Path(self.w.p.overrides).write_text(json.dumps([{"kind": "pause", "target": "p", "now": True, "once": True, "applied": True,
                                                              "t": now - self.m.ONCE_HOLD_S - 1}]))
            self.assertEqual(self.w.load_overrides(), [])

    def test_deadline_admission(self):
        # 续租截止：跑得完的放行，跑不完或没估时的不放；预计时长（duration）再乘 1.2
        self.w.ovr = [{"kind": "deadline", "at": time.time() + 3600}]
        self.assertIsNone(self.block(self.req(est_min=30)))             # 30×1.2 = 36 分钟 < 60
        self.assertIn("跑不完", self.block(self.req(est_min=55)))       # 66 分钟 > 60
        self.assertIn("没有估时", self.block(self.req()))
        self.w.hist = [{"name": "u", "project": "p", "rc": "0", "min": 20.0, "ram_peak": 1.0}]
        self.assertIsNone(self.block(self.req(est_min=100)))            # 同类实际 20 分钟 ×1.2 = 24 分钟
        self.assertIn("续租截止", self.m.ovr_text(self.w.ovr[0]))

    def test_long_wait_blocks_later_requests(self):
        # a 等了 31 分钟、卡上显存被占着放不下；b 本来放得下，也要让位（不管 b 是哪个项目、在跑的多少）
        qs = self.hosts.queues({"a": ["big|true   # vram=30"], "b": ["small|sleep 5   # vram=1"]})
        os.environ["LABMON_GPUS"] = "GPU-aaa:20000:40000"
        os.environ["LABMON_GPU_APPS"] = "9999:20000:GPU-aaa"
        try:
            self.w.wsince = {"a": ("big", time.time() - 31 * 60, False)}
            self.w.tick(qs, True)
        finally:
            os.environ.pop("LABMON_GPUS")
            os.environ.pop("LABMON_GPU_APPS", None)
        why = {w["name"]: w["why"] for w in json.loads(Path(self.w.p.status).read_text())["waiting"]}
        self.assertIn("没有可用显存", why["big"])
        self.assertIn("让位：a 的 big 已等 31 分钟", why["small"])

    def test_forecast_in_status(self):
        # 推演写进状态：a1 在跑（看板写来的预计结束 30 分钟后）；b1 等 a1 跑完腾出显存，after 写着等谁；a2 再等 b1
        qs = self.hosts.queues({"a": ["a1|sleep 30   # vram=20", "a2|true   # vram=20 est_min=10"], "b": ["b1|true   # vram=30 est_min=60"]})
        os.environ["LABMON_GPUS"] = "GPU-aaa:40000:40000"
        try:
            self.w.wsince = {"b": ("b1", time.time() - 60, False)}
            self.w.tick(qs[:1], True)                       # 先只有 a：a1 放行
            now = time.time()
            Path(self.w.p.eta).write_text(json.dumps({"t": now + 1, "jobs": {"a|a1": now + 1800}}))
            self.w.tick(qs, False)
        finally:
            os.environ.pop("LABMON_GPUS")
            for j in self.w.running.values():
                os.killpg(j["pid"], 9)
        plan = {ln["queue"] and ln["project"]: {j["name"]: j for j in ln["jobs"]} for ln in json.loads(Path(self.w.p.status).read_text())["plan"]["lanes"]}
        self.assertTrue(plan["a"]["a1"]["run"])
        self.assertAlmostEqual(plan["a"]["a1"]["t1"], now + 1800, delta=2)              # 用了看板写来的预计结束
        self.assertAlmostEqual(plan["b"]["b1"]["t0"], now + 1800, delta=2)      # a1 跑完：先等的 b1 先排
        self.assertEqual((plan["b"]["b1"]["gpus"], plan["b"]["b1"]["after"]), ([0], [["a", "a1"]]))
        self.assertAlmostEqual(plan["a"]["a2"]["t0"], now + 1800 + 3600, delta=2)  # b1 占了 31 GiB，a2 放不下，等 b1 跑完
        self.assertEqual(plan["a"]["a2"]["after"], [["b", "b1"]])
        self.assertAlmostEqual(plan["a"]["a2"]["t1"] - plan["a"]["a2"]["t0"], 600, delta=2)

    def test_fair_share_across_hosts(self):
        # 卡上一次只放得下一个：a 在别的主机上正跑着一个（它状态里的 share.run），先放 b；sched.json 给 a 的权重够大时先放 a
        qs = self.hosts.queues({n: [n + "1|sleep 5   # vram=30 est_min=10"] for n in "ab"})      # 有估时：推演才知道 b1 何时跑完
        now = time.time()
        self.hosts.status("o", share={"run": [["a", 1.0, now - 3600, now + 3600]]})
        os.environ["LABMON_GPUS"] = "GPU-aaa:40000:40000"
        try:
            self.w.tick(qs, True)
            st = json.loads(Path(self.w.p.status).read_text())
            self.assertEqual([j["name"] for j in st["running"]], ["b1"])
            self.assertGreater(st["share"]["use"]["a"], 1.0)                  # 已跑的衰减了，预计还要跑的 1 小时照记
            self.assertEqual((st["share"]["wait_cap_min"], st["share"]["half_life_h"], st["share"]["weight"]), (30.0, 24.0, {}))
            self.assertEqual(st["share"]["run"][0][:2], ["b", 0.768])           # 30 GiB 估计值占 39 GiB 卡的比例
            w = st["waiting"][0]                                                  # 排位：等待表逐条解释用
            self.assertEqual((w["name"], w["pos"]["n"], w["pos"]["focus"]), ("a1", 1, False))
            self.assertGreater(w["pos"]["ratio"], 1.0)
            self.assertIsNotNone(w["start"])                                      # 推演里 b1 跑完就轮到它
            self.assertEqual(st["running"][0]["wait"], 0.0)                        # 一来就放行
            Path(self.w.p.sched).write_text(json.dumps({"weight": {"a": 100}, "wait_cap_min": 10}))
            self.assertEqual(self.w.policy(), {"cap": 600.0, "hl": 86400.0, "w": {"a": 100.0}, "own": {}, "pw": {}})
            Path(self.w.p.sched).write_text(json.dumps({"owner": {"a": "k1", "b": "k1", "c": ""}}))      # 看板写的人员键（#23）；空的当没写
            self.assertEqual(self.w.policy()["own"], {"a": "k1", "b": "k1"})
        finally:
            os.environ.pop("LABMON_GPUS")
            for j in self.w.running.values():
                os.killpg(j["pid"], 9)

    def test_person_share_across_hosts(self):
        # 按人的份额跨主机（#23）：别的主机上 amy 的 b 正跑着（它状态里的 share.run），这台 amy 的 a 与 bob 的 c 都在等、卡上一次只放得下一个：
        # 按项目比 a 没用过、该先放；按人比 amy 已经在用，先放 bob 的 c
        qs = self.hosts.queues({n: [n + "1|sleep 5   # vram=30 est_min=10"] for n in "ac"})
        now = time.time()
        self.hosts.status("o", share={"run": [["b", 1.0, now - 3600, now + 3600]]})
        Path(self.w.p.sched).write_text(json.dumps({"owner": {"a": "k-amy", "b": "k-amy", "c": "k-bob"}}))
        os.environ["LABMON_GPUS"] = "GPU-aaa:40000:40000"
        try:
            self.w.tick(qs, True)
            st = json.loads(Path(self.w.p.status).read_text())
            self.assertEqual([j["name"] for j in st["running"]], ["c1"])
            w = st["waiting"][0]
            self.assertEqual((w["name"], w["pos"]["n"]), ("a1", 1))
            self.assertGreater(w["pos"]["puse"], 1.0)                             # amy 的用量是 b 在别的主机上跑的
            self.assertEqual(w["pos"]["ratio"], 0.0)                              # a 自己没用过
        finally:
            os.environ.pop("LABMON_GPUS")
            for j in self.w.running.values():
                os.killpg(j["pid"], 9)

    def test_never_fits_does_not_block(self):
        # a 要的显存超过卡的总量：labmon 的任务全停也放不下，等多久都不挡后面的请求（以前整台主机所有项目都会停住）
        qs = self.hosts.queues({"a": ["big|true   # vram=100"], "b": ["small|sleep 5   # vram=1"]})
        os.environ["LABMON_GPUS"] = "GPU-aaa:40000"
        try:
            self.w.wsince = {"a": ("big", time.time() - 31 * 60, False)}
            self.w.tick(qs, True)
        finally:
            os.environ.pop("LABMON_GPUS")
        st = json.loads(Path(self.w.p.status).read_text())
        why = {w["name"]: w["why"] for w in st["waiting"]}
        self.assertIn("放不下", why["big"])
        self.assertNotIn("small", why)
        self.assertEqual([j["name"] for j in st["running"]], ["small"])

    def kill_running(self):
        for j in self.w.running.values():
            os.killpg(j["pid"], 9)

    def test_log_tail_current_attempt(self):
        # 日志追加写：只取最后一行分隔之后的（上一次的 CUDA OOM 不算进这一次的判断），分隔行本身不算
        lg = self.d / "x.log"
        lg.write_text("CUDA out of memory\n===== 2026-11-07 13:18:34 labmon 开始（GPU 0）=====\nstep 1\n")
        self.assertEqual(self.m.log_tail(str(lg), 40), ["step 1"])
        lg.write_text("old\n===== 2026-11-07 13:18:34 开始（可能是续跑；labmon worker，GPU 无）=====\n")
        self.assertEqual(self.m.log_tail(str(lg)), [])
        lg.write_text("a\nb\n")
        self.assertEqual(self.m.log_tail(str(lg)), ["a", "b"])                                   # 没有分隔行（不经 worker 起的）照旧

    def test_log_tail_fold(self):
        # 逐字出现过的行（库反复打印的提示）连着的折成一行；数字在变的行不受影响；OOM 判断取原文；从中间读起时丢掉开头半行
        lg = self.d / "x.log"
        hint = "Some weights were not initialized\nYou should probably TRAIN this model\n"
        lg.write_text(f"{hint}PROGRESS 1/9\n{hint}{hint}PROGRESS 2/9\n{hint}")
        self.assertEqual(self.m.log_tail(str(lg)), ["Some weights were not initialized", "You should probably TRAIN this model", "PROGRESS 1/9",
                                                    "…（4 行与前面重复，略）", "PROGRESS 2/9", "…（2 行与前面重复，略）"])
        self.assertEqual(self.m.log_tail(str(lg), 40, fold=False)[-3:], ["PROGRESS 2/9"] + hint.split("\n")[:2])
        lg.write_text("x" * 40000 + "半行\nstep 1\n")
        self.assertEqual(self.m.log_tail(str(lg)), ["step 1"])

    def test_hints_ignore_command_args(self):
        # 命令自己的 --gpus=0、--ram=64 不是资源提示（以前 ngpu=0 让任务看不到卡）；不带 # 的行内提示仍认；needs= 只认 # 之后
        h = self.m.hints("python train.py --gpus=0 --ram=64 --vram=8 --tag=x --needs=a   # est_min=30 tag=heavy")
        self.assertEqual((h["ngpu"], h["ram"], h["vram"], h["tag"], h["est_min"], h["needs"]), (1, 0.0, 0.0, "heavy", 30.0, []))
        h = self.m.hints("python x.py gpus=2 vram=10 exclusive=gpu")
        self.assertEqual((h["ngpu"], h["vram"], h["excl"]), (2, 10.0, "gpu"))
        self.assertEqual(self.m.hints("x --exclusive=host # ram=4")["excl"], None)
        # after= / afterany= 只认 # 之后，命令自己的 after=3、--after=x 不算；可写几次、逗号分隔
        h = self.m.hints("python x.py after=3 --after=x   # est_min=5 after=a,pb/b afterany=c after=d")
        self.assertEqual((h["deps"], h["deps_any"]), (["a", "pb/b", "d"], ["c"]))
        self.assertEqual(self.m.hints("python x.py after=3")["deps"], [])

    def test_hints_vram0_implies_ngpu0_and_keeps_keepalive(self):
        # 清单行未写 gpus= 且显式写了 vram=0 时自动按 ngpu=0 处理，不分配 GPU、不停保活；显式 gpus=1 vram=0 仍按 1 卡处理（#189）
        self.assertEqual(self.m.hints("python audit.py   # vram=0 cpus=2")["ngpu"], 0)
        self.assertEqual(self.m.hints("python audit.py   # vram=0.0")["ngpu"], 0)
        self.assertEqual(self.m.hints("python audit.py   # gpus=1 vram=0")["ngpu"], 1)
        self.assertEqual(self.m.hints("python audit.py   # gpus=2 vram=0")["ngpu"], 2)
        self.assertEqual(self.m.hints("python audit.py   # vram=4")["ngpu"], 1)
        self.assertEqual(self.m.hints("python audit.py --vram=0")["ngpu"], 1)          # 命令自己的 --vram=0 不算提示
        qs = self.hosts.queues({"p": ["audit|sleep 5   # vram=0 cpus=2"]})
        rec = []
        self.w.keepalive = lambda need: rec.append(need)
        os.environ["LABMON_GPUS"] = "GPU-aaa:40000"
        try:
            self.w.tick(qs, True)
            self.assertEqual(len(self.w.running), 1)
            j = next(iter(self.w.running.values()))
            self.assertEqual((j["ngpu"], j["gpus"]), (0, []))
            self.assertEqual(rec, [False])                                             # 纯 CPU 任务不为它停保活
            # 显式 gpus=1 vram=0 仍分配 1 张卡并停保活
            qs2 = self.hosts.queues({"p2": ["gpu_job|sleep 5   # gpus=1 vram=0"]})
            self.w.tick(qs + qs2, False)
            gjob = next(v for v in self.w.running.values() if v["name"] == "gpu_job")
            self.assertEqual((gjob["ngpu"], gjob["gpus"]), (1, ["GPU-aaa"]))
            self.assertEqual(rec[-1], True)
        finally:
            os.environ.pop("LABMON_GPUS")
            self.kill_running()

    def test_prep_since_and_request_shape(self):
        # 请求由 new_req 拼、prep 补全：单元从申请时刻起算；被临时指令挡住的起点推到现在；同一个任务一直在等就沿用上一轮的起点，上一轮被挡着的重新起算
        now = time.time()
        r = self.req(ngpu=1, vram=2.0, est_min=10)
        self.assertEqual((r["kind"], r["est"], r["held"], r["stall"], r["dur"]), ("slot", {"vram": 2.0, "src": "提示值", "ram": 0.0, "ram_src": "提示值", "util": None, "cpus": 1, "cpu_src": "缺省 1 核"}, None, None, 10.0))
        self.assertAlmostEqual(r["since"], r["t"], delta=0.01)
        self.assertAlmostEqual(r["charge"], 10 / 60, delta=0.001)                            # 放行先记的卡·时：看不到卡时按整卡 × 10 分钟
        self.w.wsince = {"r": ("u", now - 600, False)}
        self.assertEqual(self.w.prep(self.m.new_req("slot", "r", "p", "u", id="1", pid=1, t=now), now, {})["since"], now - 600)
        self.w.wsince = {"r": ("u", now - 600, True)}
        self.assertEqual(self.w.prep(self.m.new_req("slot", "r", "p", "u", id="1", pid=1, t=now), now, {})["since"], now)
        self.w.ovr = [{"kind": "pause", "target": "p"}]
        self.w.wsince = {"r": ("u", now - 600, False)}
        r = self.w.prep(self.m.new_req("slot", "r", "p", "u", id="1", pid=1, t=now), now, {})
        self.assertEqual((r["held"][0], r["since"]), ("pause", now))
        q = {"key": "k", "project": "p", "root": "/r", "jobs": "q.txt", "gpus": None}
        r = self.m.new_req("queue", "k", "p", q=q, root="/r", queue="q.txt", **self.m.hints("x   # gpus=2 vram=8 tag=h"), name="j", cmd="x")
        self.assertEqual((r["key"], r["kind"], r["ngpu"], r["vram"], r["tag"], r["q"]["jobs"], r["needs"]), ("k", "queue", 2, 8.0, "h", "q.txt", []))

    def test_hold_never_takes_a_card(self):
        # 占位任务漏写 gpus=0：也不要卡、不独占（否则它“占着”一张卡几小时，保活被停，平台可能按 GPU 空闲关机）
        q, = self.hosts.queues({"h": ["hold_x|sleep 30   # exclusive=gpu"]}, "p")
        os.makedirs(q["state"])
        job = self.m.next_jobs(q)[0]
        self.assertEqual((job["ngpu"], job["excl"]), (0, None))

    def test_hold_names(self):
        # 占位任务按名字里的词认：开头、结尾或被 _ . - 或数字隔开的 hold / pause
        for n in ("hold", "Hold", "hold_x", "x_hold2", "pause-1", "my.pause", "p1_hold_s1", "pause", "2hold"):
            self.assertTrue(self.m.is_hold(n), n)
        for n in ("threshold_sweep", "household_s1", "unpaused", "holder", "withhold", "x", "", None):
            self.assertFalse(self.m.is_hold(n), n)

    def test_pause_time_not_counted_as_wait(self):
        # pa 被暂停期间不算在等：resume 后不会立刻满 wait_cap 成屏障，pb 照常放行（以前暂停半小时一恢复别的项目全让位）
        qs = self.hosts.queues({"pa": ["big|true   # vram=30"], "pb": ["small|sleep 5   # vram=1"]})
        os.environ["LABMON_GPUS"] = "GPU-aaa:20000:40000"           # 卡上只剩 20 GiB：big 放不下、small 放得下
        os.environ["LABMON_GPU_APPS"] = "9999:20000:GPU-aaa"
        try:
            Path(self.w.p.overrides).write_text(json.dumps([{"kind": "pause", "target": "pa", "until": None, "t": time.time()}]))
            self.w.wsince = {"pa": ("big", time.time() - 31 * 60, False)}   # 暂停前已等了一阵
            self.w.tick(qs[:1], True)
            self.assertAlmostEqual(self.w.wsince["pa"][1], time.time(), delta=5)   # 暂停中：起点推到现在
            self.w.wsince["pa"] = ("big", time.time() - 31 * 60, True)          # 暂停了 31 分钟
            Path(self.w.p.overrides).write_text("[]")                           # resume
            self.w.tick(qs, False)
            st = json.loads(Path(self.w.p.status).read_text())
            w = {x["name"]: x for x in st["waiting"]}
            self.assertNotIn("small", w)
            self.assertFalse((w["big"].get("pos") or {}).get("barrier"))
            self.assertAlmostEqual(w["big"]["since"], time.time(), delta=5)
            self.assertEqual(st["running"][0]["wait"], 0.0)
        finally:
            os.environ.pop("LABMON_GPUS")
            os.environ.pop("LABMON_GPU_APPS", None)
            self.kill_running()

    def test_stalled_requests_leave_keepalive_on(self):
        # 等也等不来的请求（要的比卡大、缺本地文件补不了、tag 到上限）不为它停保活；要看显存的照旧先停保活
        qs = self.hosts.queues({"a": ["big|true   # vram=100"], "b": ["need|true   # needs=/nonexist/w.pt"], "c": ["t1|sleep 5   # gpus=0 tag=h"],
                                "d": ["t2|true   # tag=h"]})
        Path(self.w.p.limits).write_text(json.dumps({"tags": {"h": 1}}))
        rec = []
        self.w.keepalive = lambda need: rec.append(need)
        os.environ["LABMON_GPUS"] = "GPU-aaa:40000"
        try:
            self.w.tick(qs, True)                                   # 第一轮 t2 还可能放行：停保活
            self.w.tick(qs, False)                                  # 第二轮 t1 在跑（gpus=0），t2 被 tag 上限挡住：等不来
            st = json.loads(Path(self.w.p.status).read_text())
            why = {x["name"]: x["why"] for x in st["waiting"]}
            self.assertIn("放不下", why["big"])
            self.assertIn("缺本地文件", why["need"])
            self.assertIn("tag h", why["t2"])
            self.assertEqual(rec, [True, False])
            qs += self.hosts.queues({"e": ["e1|sleep 5   # vram=1"]})
            self.w.tick(qs, False)
            self.assertEqual(rec[-1], True)
        finally:
            os.environ.pop("LABMON_GPUS")
            self.kill_running()

    def test_no_gpu_is_not_barrier(self):
        # 看不到 GPU（nvidia-smi 无输出）不算卡在资源上：等再久也不成屏障，不用卡的任务照常放
        qs = self.hosts.queues({"a": ["g|true   # vram=1"], "b": ["c|sleep 5   # gpus=0"]})
        os.environ["LABMON_GPUS"] = ""
        try:
            self.w.wsince = {"a": ("g", time.time() - 31 * 60, False)}
            self.w.tick(qs, True)
            st = json.loads(Path(self.w.p.status).read_text())
            self.assertEqual([(x["name"], x["why"]) for x in st["waiting"]], [("g", "看不到 GPU（nvidia-smi 无输出）")])
            self.assertFalse(st["waiting"][0]["pos"].get("barrier"))
            self.assertEqual([j["name"] for j in st["running"]], ["c"])
        finally:
            os.environ.pop("LABMON_GPUS")
            self.kill_running()

    def test_bad_files_do_not_crash(self):
        # lock / worker.pid 写坏了当没有；坏的登记文件跳过并只记一次事件，别的队列照常
        bad = self.d / "bad"
        bad.mkdir()
        (bad / "lock").write_text("garbage\n")
        self.assertEqual(self.m.read_pid(str(bad / "lock")), 0)
        self.assertEqual(self.m.read_pid(str(bad / "none")), 0)
        (bad / "pid").write_text(" 42\n")
        self.assertEqual(self.m.read_pid(str(bad / "pid")), 42)
        qd = Path(self.w.p.queues)
        qd.mkdir()
        (qd / "broken.json").write_text("{not json")
        (qd / "noroot.json").write_text(json.dumps({"jobs": "q.txt"}))
        (qd / "ok.json").write_text(json.dumps({"root": str(self.d / "ok"), "jobs": "jobs/q.txt", "project": "ok"}))
        for _ in range(2):
            self.assertEqual([q["key"] for q in self.w.registry()], ["ok"])
        ev = [json.loads(l)["msg"] for l in Path(self.w.p.events).read_text().splitlines()]
        self.assertEqual(len(ev), 2)                                  # 两个坏文件各记一次，第二轮不再记
        self.assertTrue(all(str(qd / f) in "\n".join(ev) for f in ("broken.json", "noroot.json")))

    def test_owner_hit_expires(self):
        # 内核杀了对方进程的记录带时刻，过了 VOID_KEEP_S 不再出现在状态里
        self.w.ovr, self.w.info = [{"kind": "guest", "target": "a1"}], {"mem": {}}
        self.w.hit = time.time() - self.m.VOID_KEEP_S + 60
        self.w.oom_check(time.time())
        self.assertTrue(self.w.hit)
        self.w.hit = time.time() - self.m.VOID_KEEP_S - 1
        self.w.oom_check(time.time())
        self.assertIsNone(self.w.hit)

    def test_squeezed_by_failcnt_without_oom_kill(self):
        # 3.10 内核的 cgroup v1 没有 oom_kill 计数：failcnt 涨了且任务被 SIGKILL（退出码 137）就算被挤掉、重新排队；退出码 1 的不算
        cgm = self.d / "cg" / "memory"
        cgm.mkdir(parents=True)
        (cgm / "memory.oom_control").write_text("oom_kill_disable 0\nunder_oom 0\n")
        (cgm / "memory.failcnt").write_text("7")
        m = worker_module(self.d, LABMON_CGROUP=str(self.d / "cg"))
        self.assertIsNone(m.oom_kills())
        w = m.Worker("t")
        w.ovr = [{"kind": "guest", "target": "a1", "keep": {"vram": 4, "ram": 8, "cpu": 2}}]
        root = self.d / "p"
        q = {"key": "k", "root": str(root), "jobs": "q.txt", "state": str(root / "st"), "logs": str(root / "logs"), "project": "a1"}
        os.makedirs(q["state"])
        os.makedirs(q["logs"])

        def finish(rc, fc0):
            Path(q["state"], "x1.rc").write_text(rc)
            w.running["k"] = {"key": "k", "name": "x1", "kind": "queue", "pid": 5, "gpus": ["GPU-a"], "t0": time.time(), "q": q,
                              "project": "a1", "use": {}, "oom0": None, "fc0": fc0}
            w.finish("k")
        finish("137", 3)
        self.assertEqual([v["how"] for v in w.voided], ["squeeze"])
        self.assertEqual(w.oom_ours, 1)
        self.assertFalse(Path(q["state"], "x1.failed").exists())
        finish("1", 3)                                              # 撞过上限但不是被杀的：是任务自己的错
        self.assertTrue(Path(q["state"], "x1.failed").exists())
        self.assertEqual(len(w.voided), 1)

    def test_adopt_reads_gpus_from_environ(self):
        # 接管时上一份状态里没有这个任务：从进程的 CUDA_VISIBLE_DEVICES 找回所用的卡（只认此刻看得到的）
        job = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "labmon-job:x1"])
        proc = self.d / "proc" / str(job.pid)
        proc.mkdir(parents=True)
        (proc / "environ").write_bytes(b"PATH=/bin\0CUDA_VISIBLE_DEVICES=GPU-aaa,GPU-gone\0")
        m = worker_module(self.d, LABMON_PROC=str(self.d / "proc"))
        root = self.d / "p"
        (root / "jobs").mkdir(parents=True)
        (root / "jobs" / "q.txt").write_text("x1|true   # vram=1\n")
        q = m.load_queue({"_slug": "k", "root": str(root), "jobs": "jobs/q.txt", "project": "a"})
        os.makedirs(q["state"])
        Path(q["state"], "current").write_text("x1 %d %s" % (job.pid, m.now_str()))
        os.environ["LABMON_GPUS"] = "GPU-aaa:40000"
        try:
            w = m.Worker("t")
            m.list_jobs(q)
            for c in m.read_current(q["state"]):
                w.adopt(q, c)
        finally:
            os.environ.pop("LABMON_GPUS")
            job.kill()
            job.wait()
        self.assertEqual(w.running["k"]["gpus"], ["GPU-aaa"])

    def test_external_job_start_is_epoch(self):
        # 旧 gpu_queue.sh 还在管的队列：它 current 文件里的文字时刻读进来就换成 epoch 秒 t0（与 running[] 同名），状态里不再有文字时刻 start
        lock = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "gpu_queue"])
        try:
            root = self.d / "p"
            (root / "jobs").mkdir(parents=True)
            (root / "jobs" / "q.txt").write_text("x1|true\n")
            q = self.m.load_queue({"_slug": "k", "root": str(root), "jobs": "jobs/q.txt", "project": "a"})
            os.makedirs(q["state"])
            t0 = time.time() - 600
            Path(q["state"], "lock").write_text(str(lock.pid))
            Path(q["state"], "current").write_text("x1 %d %s" % (lock.pid, self.m.now_str(t0)))
            self.assertEqual(self.m.read_current(q["state"]), [("x1", lock.pid, float(int(t0)), None, None)])
            os.environ["LABMON_GPUS"] = ""
            try:
                self.w.sample([q])
                self.w.tick([q], False)
            finally:
                os.environ.pop("LABMON_GPUS")
            st = json.loads(Path(self.w.p.status).read_text())
            e = st["external"][0]
            self.assertEqual((e["name"], e["pid"], e["t0"]), ("x1", lock.pid, float(int(t0))))
            self.assertNotIn("start", e)
            self.assertEqual(st["waiting"][0]["why"], "旧 gpu_queue.sh（PID %d）还在跑这条队列" % lock.pid)
        finally:
            lock.kill()
            lock.wait()
        Path(q["state"], "current").write_text("x1 abc")                   # PID 写坏、没写时刻：PID 算 0，时刻算现在
        name, pid, t0, _, _ = self.m.read_current(q["state"])[0]
        self.assertEqual((name, pid), ("x1", 0))
        self.assertAlmostEqual(t0, time.time(), delta=2)

    def test_run_end_overdue_and_unknown(self):
        # 超了预计的运行中任务：剩余按已跑的 20%（至少 10 分钟）估，不当马上结束；时长不明的为 None，留的卡不知何时腾空、不回填
        now = time.time()
        self.w.info = {"gpus": [{"i": 0, "uuid": "GPU-a", "name": "A", "total": 40000, "free": 40000}]}
        j = lambda name, t0, est=None: {"key": name, "kind": "slot", "name": name, "project": "p", "t0": t0, "est_min": est, "gpus": ["GPU-a"], "use": {"cores": 1}}
        self.assertAlmostEqual(self.w.run_end(j("a", now - 300, 60), now), now + 3300, delta=1)
        self.assertAlmostEqual(self.w.run_end(j("b", now - 600, 1), now), now + 600, delta=1)
        self.assertAlmostEqual(self.w.run_end(j("c", now - 7200, 1), now), now + 1440, delta=1)
        self.assertIsNone(self.w.run_end(j("d", now - 600), now))
        until = lambda cards: self.m.hold_until(self.w.snapshot({}), cards, now)
        self.w.running = {"d": j("d", now - 600)}
        self.assertIsNone(until(["GPU-a"]))
        self.w.running["a"] = j("a", now - 300, 60)
        self.assertIsNone(until(["GPU-a"]))
        del self.w.running["d"]
        self.assertAlmostEqual(until(["GPU-a"]), now + 3300, delta=1)
        self.assertAlmostEqual(until(None), now + 3300, delta=1)                         # 整台主机：看所有在跑的
        self.w.running["h"] = j("hold_x", now - 60)                                     # 占位任务不占卡：留卡何时腾空不看它
        self.assertAlmostEqual(until(["GPU-a"]), now + 3300, delta=1)
        self.assertEqual(until(["GPU-b"]), now)                                          # 卡上没人：现在就空

    def test_suspend_measure_adopt_usage_and_run_end(self):
        # #149：measure 在进程树里看 T 状态累计 use.sus_s，重启接管找回；usage_rec 的 min 与 run_end / run_tot 扣挂起并另记 sus（秒）
        proc = self.d / "proc"
        for pid, st, ppid, sid in ((101, "S", 1, 101), (102, "T", 101, 101)):
            (proc / str(pid)).mkdir(parents=True)
            (proc / str(pid) / "stat").write_text(f"{pid} (py) {st} {ppid} 101 {sid} 0 0 0 0 0 0 0 10 5 0 0 20 0 1 0 100 0 0\n")
        old_proc = self.m.PROC
        self.m.PROC = str(proc)
        try:
            ps = self.m.scan_procs()
        finally:
            self.m.PROC = old_proc
        self.assertEqual((ps[101]["state"], ps[102]["state"]), ("S", "T"))

        t0 = 10000.0
        j = {"key": "q1", "kind": "queue", "name": "a1", "project": "p", "pid": 101, "t0": t0, "est_min": 60, "gpus": ["GPU-a"], "use": {}}
        self.w.info = {"gpus": [{"i": 0, "uuid": "GPU-a", "name": "A", "total": 40000, "free": 40000}]}
        # 首轮建立基线 → 正常跑 600s → 连续观测子进程 T 状态累计挂起 1800s（15 步 × 120s，首轮刚见 T 建基线不累）→ 恢复跑 600s
        p_run = {101: {"comm": "sh", "state": "S", "ppid": 1, "sid": 101, "ticks": 0, "hpid": None},
                 102: {"comm": "py", "state": "R", "ppid": 101, "sid": 101, "ticks": 10, "hpid": None}}
        p_sus = {101: p_run[101], 102: dict(p_run[102], state="T")}
        samples = [(t0, p_run), (t0 + 600, p_run)] + [(t0 + 600 + 120 * i, p_sus) for i in range(1, 17)] + [(t0 + 3000, p_run)]
        for ts, pr in samples:
            self.w.measure(j, [101, 102], pr, [], {}, {}, [j], ts)
        self.assertEqual(j["use"]["sus_s"], 1800.0)

        # run_end：墙钟已过 70 分钟（t0 + 4200），扣挂起 30 分钟后实际已跑 40 分钟，未超 60 分钟估时 → 预计 t0 + 30m + 60m = t0 + 5400
        self.assertAlmostEqual(self.w.run_end(j, t0 + 4200), t0 + 5400, delta=1)
        # 墙钟已过 110 分钟（t0 + 6600），扣挂起 30 分钟后实际已跑 80 分钟（4800s）超 60 分钟 → 剩余按 overrun_left(4800) = 960s（不按 6600s 的 1320s）
        self.assertAlmostEqual(self.w.run_end(j, t0 + 6600), t0 + 6600 + 960, delta=1)
        # run_tot 扣挂起：看板预计结束 t0 + 6000（墙钟 100 分），扣挂起 30 分 → 总长 70 分
        self.assertEqual(self.m.run_tot([j], {"p|a1": t0 + 6000}, t0 + 3000, {"p|a1"}), {("p", "a1"): [("a1", 70)]})

        # worker 停机 24 小时后接管、任务此刻恰好被挂起：绝不把未观测的 86400s 计为挂起，只保留已确认的 sus_s，之后连续观测到 T 才续累
        j_gap = dict(j, use=dict(j["use"], sus_on=True))
        root = self.d / "proj"
        (root / "jobs").mkdir(parents=True)
        (root / "jobs" / "q.txt").write_text("a1|true   # est_min=60\n")
        q = self.m.load_queue({"_slug": "q1", "root": str(root), "jobs": "jobs/q.txt", "project": "p"})
        Path(q["state"]).mkdir(parents=True, exist_ok=True)
        j_gap["q"] = q
        self.w.running = {"q1": j_gap}
        self.w.write_status([q], [], {}, self.m.POLICY, {}, t0 + 3000)
        w_gap = self.m.Worker(self.w.host)
        old_alive = self.m.alive
        self.m.alive = lambda pid, *a: pid == 101
        try:
            w_gap.adopt(q, ("a1", 101, t0, self.w.host))
        finally:
            self.m.alive = old_alive
        jg = w_gap.running["q1"]
        self.assertEqual(jg["use"]["sus_s"], 1800.0)
        self.assertFalse(jg["use"].get("sus_on"))
        w_gap.measure(jg, [101, 102], p_sus, [], {}, {}, [jg], t0 + 3000 + 86400)   # 接管后首轮见 T：重建基线，不计 86400s
        self.assertEqual(jg["use"]["sus_s"], 1800.0)
        w_gap.measure(jg, [101, 102], p_sus, [], {}, {}, [jg], t0 + 3000 + 86460)   # 连续观测到 T：累 60s
        self.assertEqual(jg["use"]["sus_s"], 1860.0)

        # 重启接管（adopt）且重启期间已完成按 .rc 收尾时：usage_rec 扣挂起并记 sus（秒）
        j["q"] = q
        self.w.running = {"q1": j}
        self.w.write_status([q], [], {}, self.m.POLICY, {}, t0 + 3000)

        w2 = self.m.Worker(self.w.host)
        self.assertEqual(w2.prev[(str(root), "jobs/q.txt", "a1", 101)]["use"]["sus_s"], 1800.0)
        Path(q["state"]).mkdir(parents=True, exist_ok=True)
        Path(q["state"], "a1.rc").write_text("0")
        old_time = self.m.time
        class _T:
            @staticmethod
            def time():
                return t0 + 4200.0
            @staticmethod
            def strftime(*a, **kw):
                return old_time.strftime(*a, **kw)
            @staticmethod
            def localtime(*a, **kw):
                return old_time.localtime(*a, **kw)
        self.m.time = _T
        try:
            w2.adopt(q, ("a1", 101, t0, self.w.host))
        finally:
            self.m.time = old_time
        recs = self.m.load_jsonl(w2.p.usage)
        self.assertEqual((recs[-1]["min"], recs[-1]["sus"]), (40.0, 1800))
        # 未挂起过的任务 sus 为 0
        j0 = {"key": "q2", "kind": "slot", "name": "a2", "project": "p", "t0": t0, "gpus": [], "use": {}}
        self.m.time = _T
        try:
            rec0 = w2.usage_rec(j0, "0", None, False)
        finally:
            self.m.time = old_time
        self.assertEqual((rec0["min"], rec0["sus"]), (70.0, 0))


class VramReleaseTest(UnitBase):
    """#582：用卡的进程都退出（GPU 段结束）、同类历史不回卡的在跑任务让出显存；回卡则同类不再让出，同卡因此 CUDA OOM 的按被挤掉重排。"""

    def setUp(self):
        super().setUp()
        self.w.gp_ok = True                       # 这一轮 sample 的 GPU 进程查询成功（让出只信这样的轮）

    def run_on(self, name="train_s2", key="j", off=400.0, tag=None, **kw):
        """GPU-a 上一条在跑的清单任务：估计 20 GiB、峰值 20 GiB，GPU 段在 off 秒前结束（此刻显存为 0）。"""
        now = time.time()
        j = dict({"key": key, "name": name, "kind": "queue", "project": "p", "tag": tag, "pid": 5, "t0": now - 3600, "gpus": ["GPU-a"],
                  "est": {"ram": 1.0, "vram": 20.0},
                  "use": {"vram": 0.0, "vram_peak": 20480.0, "vram_by": {}, "v_last": round(now - off - 30), "v_off": round(now - off)}}, **kw)
        self.w.running[key] = j
        return j

    def hist(self, host="t", backs=(0, 0), name="train_s", tag=None, start=0, **kw):
        now = time.time()
        self.hosts.usage(host, [usage_row("%s%d" % (name, i), "p", now - 7200 + i * 600, now - 6900 + i * 600, tag=tag, gpus=["GPU-a"],
                                          vram_peak=20480.0, ram_peak=1.0, v_back=b, v_tail=30.0, **kw) for i, b in enumerate(backs, start)])
        self.w.reload_hist()

    def test_release_frees_card_for_next_row(self):
        # 同类近两次 GPU 段结束后都没再回卡：这一行退出满 3 分钟后显存按实测（0）记，整卡空出来，下一行 30 GiB 当场放得下
        os.makedirs(self.m.SLOTS, exist_ok=True)
        free = self.cards(40000.0)
        self.w.info["mem"] = {"limit": 100.0, "used": 5.0, "anon": 5.0}
        self.hist()
        j = self.run_on()
        self.assertIn("没有可用显存够 30 GiB", self.place(self.req(ngpu=1, vram=30.0), free)[0])   # 还没判定：按估计 20 GiB 留着
        self.w.vram_release(time.time())
        self.assertEqual(j["vrel"], j["use"]["v_off"])
        self.assertEqual(self.w.acct(j)["vram"], {"GPU-a": 0.0})
        self.assertAlmostEqual(self.m.card_free(self.w.snapshot({}, free))["GPU-a"], 40000.0)
        self.assertIsNone(self.place(self.req(ngpu=1, vram=30.0), free))
        self.assertEqual(self.w.job_view(j)["vrel"], j["use"]["v_off"])

    def test_measure_then_release_chain(self):
        # 真实上游：use 由 measure 量出来（不手写），经 vram_release、acct 到快照与状态行
        free = self.cards(40000.0)
        self.hist()
        now = time.time()
        j = {"key": "j", "name": "train_s2", "kind": "queue", "project": "p", "tag": None, "pid": 101, "t0": now - 3600, "gpus": ["GPU-a"],
             "est": {"ram": 1.0, "vram": 20.0}, "use": {}}
        self.w.running["j"] = j
        pr = {101: {"comm": "py", "state": "R", "ppid": 1, "sid": 101, "ticks": 0, "hpid": None}}
        self.w.measure(j, [101], pr, [{"_j": j, "mb": 18000.0, "uuid": "GPU-a", "pid": 101, "hpid": 101}], {}, {}, [j], now - 600)
        self.w.measure(j, [101], pr, [], {}, {}, [j], now - 300)
        self.w.vram_release(now - 200)                                             # 离卡 100 秒：还不让
        self.assertIsNone(j["vrel"])
        self.assertAlmostEqual(self.m.card_free(self.w.snapshot({}, free))["GPU-a"], 40000.0 - 20480.0)
        self.w.vram_release(now)
        self.assertEqual(j["vrel"], round(now - 300))
        self.assertAlmostEqual(self.m.card_free(self.w.snapshot({}, free))["GPU-a"], 40000.0)
        self.assertEqual(self.w.job_view(j)["acct"]["vram"], 0)
        # GPU 进程查询失败的一轮：measure 量不到（vram_by 空）、未归因是旧的，让出的收回、按估计记；查成了再让
        self.w.measure(j, [101], pr, [], {}, {}, [j], now, gp_ok=False)
        self.w.gp_ok = False
        self.w.vram_release(now)
        self.assertIsNone(j["vrel"])
        self.assertAlmostEqual(self.m.card_free(self.w.snapshot({}, free))["GPU-a"], 40000.0 - 20480.0)
        self.assertIn("没有可用显存够 24 GiB", self.place(self.req(ngpu=1, vram=24.0), free)[0])
        self.w.gp_ok = True
        self.w.vram_release(now)
        self.assertEqual(j["vrel"], round(now - 300))
        # 查询失败那轮之后认出回卡：之前让出过，照样标同卡任务
        n = self.run_on(name="nb_x", key="n", off=0.0)
        self.w.gp_ok = False
        self.w.vram_release(now)
        self.w.measure(j, [101], pr, [{"_j": j, "mb": 8000.0, "uuid": "GPU-a", "pid": 101, "hpid": 101}], {}, {}, [j], now + 10)
        self.w.gp_ok = True
        self.w.vram_release(now + 10)
        self.assertIsNone(j["vrel"])
        self.assertEqual(n["use"].get("vback"), "train_s2")

    def test_release_gates(self):
        # 让出要同时满足：同类第一档至少 2 条带 v_back 的记录且都没回卡、退出满 VRAM_REL_S、卡上没有未归因显存、不独占不占位、不在借来的主机上
        self.cards(40000.0)
        self.hist(name="one_s", backs=(0,))
        self.hist(name="bk_s", backs=(0, 1))
        self.hist(name="hold_s")                                                    # 占位任务同类历史允许，也不让出
        self.hist(name="cut_s", rc="143", requeued=True)                            # 停下重排的两条：没回卡可能只是后面的 GPU 段没跑到
        self.hist(name="mix_s")
        self.hist(name="mix_s", backs=(1,), start=2, rc="1")                         # 两条完整跑完没回卡，但一条中途失败的回过卡：照样否决
        self.hist()
        now = time.time()
        old = dict(usage_row("old_s0", "p", now - 9000, now - 8000, gpus=["GPU-a"], vram_peak=1.0))
        self.hosts.usage("t", [old, dict(old, name="old_s1")])                     # 新字段之前的旧行（没有 v_back）不算历史
        self.w.reload_hist()
        cases = [("同类只有 1 条", self.run_on(name="one_s9", key="1")),
                 ("同类近几次回过卡", self.run_on(name="bk_s9", key="2")),
                 ("同类只有停下重排的记录", self.run_on(name="cut_s9", key="3")),
                 ("失败的那条回过卡", self.run_on(name="mix_s9", key="4")),
                 ("旧行不算", self.run_on(name="old_s2", key="o")),
                 ("退出不满 3 分钟", self.run_on(key="r", off=60.0)),
                 ("独占", self.run_on(key="x", excl="card")),
                 ("占位任务", self.run_on(name="hold_s9", key="h"))]
        ok = self.run_on(key="k")
        self.w.vram_release(time.time())
        for why, j in cases:
            self.assertIsNone(j["vrel"], why)
        self.assertTrue(ok["vrel"])
        self.w.other["unacct"] = {"GPU-a": {"deduct": float(self.m.UNACCT_VRAM_MB), "busy": True}}   # PID 映射不上的显存：可能就是它还在卡上
        self.w.vram_release(time.time())
        self.assertIsNone(ok["vrel"])
        self.w.other["unacct"] = {}
        self.w.ovr = [{"kind": "guest", "target": "a1"}]                           # 借来的主机：回卡会挤到对方
        self.w.vram_release(time.time())
        self.assertIsNone(ok["vrel"])
        self.w.ovr = []
        self.w.vram_release(time.time())
        self.assertTrue(ok["vrel"])

    def test_tag_tier_first(self):
        # 同类分档与估计同一套：有 tag 的先看同 tag 同名，没有再看同 tag；第一档有记录就只看它（不够 2 条不让出，不往粗的档借）
        self.cards(40000.0)
        self.hist(name="eval_s", tag="T")
        j = self.run_on(name="other_s0", tag="T")                                 # 同 tag、名字没有记录：按同 tag 的两条
        self.w.vram_release(time.time())
        self.assertTrue(j["vrel"])
        self.hist(name="mix_s", tag="T", backs=(0,))
        k = self.run_on(name="mix_s5", key="m", tag="T")                          # 同 tag 同名只有 1 条：不让出
        self.w.vram_release(time.time())
        self.assertIsNone(k["vrel"])

    def test_other_host_history_counts(self):
        # 同类在别的主机上回过卡（用量记录在共享盘上各台共读）：这台也不让出
        self.cards(40000.0)
        self.hist(host="u", backs=(0, 1))
        j = self.run_on()
        self.w.vram_release(time.time())
        self.assertIsNone(j["vrel"])

    def test_back_on_card_stops_class_and_marks_neighbors(self):
        # 让出的一行又回到卡上：当轮回到 max(估计, 实测) 记账；同类在本 worker 里不再让出；同卡任务记 vback，之后 CUDA OOM 按被挤掉重排
        self.cards(40000.0)
        self.hist()
        j = self.run_on()
        n = self.run_on(name="nb_x", key="n", off=0.0)
        n["use"] = {"vram": 8000.0, "vram_by": {"GPU-a": 8000.0}, "v_last": round(time.time())}
        o = self.run_on(name="theirs", key="o", off=0.0, project="q")
        o["use"] = dict(n["use"])
        b = self.run_on(name="nb_y", key="b", off=0.0, gpus=["GPU-b"])          # 别的卡上的不记
        b["use"] = {}
        self.w.vram_release(time.time())
        self.assertTrue(j["vrel"])
        off = j["use"]["v_off"]
        j["use"].update(v_back=1, v_last=round(time.time()), vram=12000.0, vram_by={"GPU-a": 12000.0})   # measure：离卡满 3 分钟后又有显存
        j["use"].pop("v_off")
        self.w.vram_release(time.time())
        self.assertIsNone(j["vrel"])
        self.assertEqual(self.w.acct(j)["vram"], {"GPU-a": 20480.0})
        self.assertEqual((n["use"]["vback"], j["use"]["vback"], o["use"]["vback"]), ("train_s2", "train_s2", True))   # 别的项目的任务名不记
        ev = self.events("worker")[-1]["msg"]
        self.assertIn("train_s2 让出显存后又回到卡上（GPU 段 %s 结束）" % self.m.now_str(off)[11:16], ev)
        s = self.run_on(name="train_s3", key="s")                                   # 同类的下一行：历史仍是两条 0，但本 worker 见过回卡
        self.w.vram_release(time.time())
        self.assertIsNone(s["vrel"])
        self.assertNotIn("vback", b["use"])
        self.assertEqual(self.w.squeezed_by(n, "vram"), "同卡让出显存的任务 train_s2 回到卡上，显存不够（CUDA out of memory）")
        self.assertEqual(self.w.squeezed_by(o, "vram"), "同卡让出显存的别的项目的任务回到卡上，显存不够（CUDA out of memory）")
        self.assertIsNone(self.w.squeezed_by(n, "ram"))                              # 内存 OOM 与让出无关
        self.assertIsNone(self.w.squeezed_by(dict(n, use={}), "vram"))                # 没有回卡的：是它自己要得多

    def test_back_squeeze_requeues_without_raising_estimate(self):
        # 同卡回卡后 CUDA OOM：不记失败、重新排队，用量行 oom 为 None（不抬同类估计）；没有回卡记号的照记 OOM 失败
        root = self.d / "p"
        q = {"key": "k", "root": str(root), "jobs": "q.txt", "state": str(root / "st"), "logs": str(root / "logs"), "project": "p"}
        os.makedirs(q["state"])
        os.makedirs(q["logs"])

        def finish(use):
            (root / "logs" / "x1.log").write_text("step 3\ntorch.cuda.OutOfMemoryError: CUDA out of memory. Tried to allocate 2 GiB\n")
            Path(q["state"], "x1.rc").write_text("1")
            self.w.running["k"] = {"key": "k", "name": "x1", "kind": "queue", "pid": 5, "gpus": ["GPU-a"], "t0": time.time(), "q": q,
                                   "project": "p", "use": use, "oom0": None, "fc0": None, "est": {"vram": 7.0, "ram": 1.0}}
            self.w.finish("k")
            return self.m.load_jsonl(self.w.p.usage)[-1]
        rec = finish({"vback": "train_s2", "vram_peak": 9000.0, "v_last": round(time.time())})
        self.assertEqual((rec["oom"], rec["requeued"], rec["v_back"]), (None, True, 0))
        self.assertFalse(Path(q["state"], "x1.failed").exists())
        self.assertEqual([v["how"] for v in self.w.voided], ["squeeze"])
        self.assertIn("被挤掉：x1（同卡让出显存的任务 train_s2 回到卡上", self.events("squeeze")[-1]["msg"])
        rec = finish({"vram_peak": 9000.0})
        self.assertEqual((rec["oom"], rec["requeued"]), ("vram", False))
        self.assertTrue(Path(q["state"], "x1.failed").exists())

    def test_oom_between_samples_waits_one_round(self):
        # 让出的任务在两轮采样之间回卡、同卡任务因此 CUDA OOM 退出：settle 先于 sample，这一轮还认不出回卡。
        # 退出的那条晚一轮收尾，等 vram_release 给它记上 vback，下一轮按被挤掉重排、不记 oom；同卡没有让出的照常当轮收尾
        root = self.d / "p"
        q = {"key": "k", "root": str(root), "jobs": "q.txt", "state": str(root / "st"), "logs": str(root / "logs"), "project": "p"}
        os.makedirs(q["state"])
        os.makedirs(q["logs"])
        (root / "logs" / "x1.log").write_text("step 3\ntorch.cuda.OutOfMemoryError: CUDA out of memory. Tried to allocate 2 GiB\n")
        Path(q["state"], "x1.rc").write_text("1")
        self.cards(40000.0)
        self.hist()
        r = self.run_on(pid=os.getpid())                                          # 让出了显存、还活着的那条
        self.w.vram_release(time.time())
        self.assertTrue(r["vrel"])
        x = {"key": "k", "name": "x1", "kind": "queue", "pid": 999999, "gpus": ["GPU-a"], "t0": time.time() - 600, "q": q, "project": "p",
             "use": {"vram_peak": 9000.0, "v_last": round(time.time())}, "oom0": None, "fc0": None, "est": {"vram": 7.0, "ram": 1.0}}
        self.w.running["k"] = x
        with mock.patch.object(self.w, "alive_job", side_effect=lambda j: j is r):
            self.w.settle([])
            self.assertIn("k", self.w.running)                                   # 晚一轮
            r["use"].update(v_back=1, v_last=round(time.time()))                 # 这一轮 sample 量到它回卡
            r["use"].pop("v_off")
            self.w.vram_release(time.time())
            self.assertEqual(x["use"]["vback"], "train_s2")
            self.w.settle([])
        self.assertNotIn("k", self.w.running)
        rec = self.m.load_jsonl(self.w.p.usage)[-1]
        self.assertEqual((rec["name"], rec["oom"], rec["requeued"]), ("x1", None, True))
        self.assertFalse(Path(q["state"], "x1.failed").exists())
        y = dict(x, use={"vram_peak": 9000.0})                                    # 同卡没有让出的任务：当轮收尾，照记 OOM 失败
        self.w.running["k"] = y
        r["vrel"] = None
        with mock.patch.object(self.w, "alive_job", side_effect=lambda j: j is r):
            self.w.settle([])
        self.assertNotIn("k", self.w.running)
        self.assertEqual(self.m.load_jsonl(self.w.p.usage)[-1]["oom"], "vram")

    def test_measure_tracks_gpu_segments(self):
        # measure 记 GPU 段：v_last 最近有显存的时刻；没了显存记 v_off；离卡满 VRAM_REL_S 又有显存算回卡一次；GPU 进程没查成的轮不算离卡
        t0 = 10000.0
        j = {"key": "q1", "kind": "queue", "name": "a1", "project": "p", "pid": 101, "t0": t0, "gpus": ["GPU-a"], "use": {}}
        self.w.info = {"gpus": [{"i": 0, "uuid": "GPU-a", "name": "A", "total": 40000, "free": 40000}]}
        pr = {101: {"comm": "py", "state": "R", "ppid": 1, "sid": 101, "ticks": 0, "hpid": None}}
        on = [{"_j": j, "mb": 8000.0, "uuid": "GPU-a", "pid": 101, "hpid": 101}]

        def at(dt, gp, ok=True):
            self.w.measure(j, [101], pr, gp, {}, {}, [j], t0 + dt, gp_ok=ok)
            return {k: j["use"].get(k) for k in ("v_last", "v_off", "v_back")}
        self.assertEqual(at(0, []), {"v_last": None, "v_off": None, "v_back": None})        # 还没用过卡：不算离卡
        self.assertEqual(at(60, on), {"v_last": t0 + 60, "v_off": None, "v_back": None})
        self.assertEqual(at(120, [], ok=False), {"v_last": t0 + 60, "v_off": None, "v_back": None})   # nvidia-smi 没查成
        self.assertEqual(at(180, []), {"v_last": t0 + 60, "v_off": t0 + 180, "v_back": None})
        self.assertEqual(at(240, on), {"v_last": t0 + 240, "v_off": None, "v_back": None})   # 离卡 1 分钟就回来：同一段 GPU（如评测间隙）
        at(300, [])
        at(400, [])
        self.assertEqual(at(600, on), {"v_last": t0 + 600, "v_off": None, "v_back": 1})       # 离卡 5 分钟后回来：回卡一次
        at(700, [])
        self.w.running["q1"] = j
        rec = self.w.usage_rec(j, "0", None, False)
        self.assertEqual(rec["v_back"], 1)
        self.assertGreater(rec["v_tail"], 0)
        self.assertEqual(self.w.usage_rec({"name": "c", "t0": t0, "gpus": [], "use": {}}, "0", None, False)["v_back"], None)   # 没用过卡


if __name__ == "__main__":
    unittest.main()

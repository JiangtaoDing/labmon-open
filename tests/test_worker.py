"""labmon worker 的离线测试：起真 worker 的（并行、选卡、接管、保活、与旧 gpu_queue.sh 共存，用假 GPU LABMON_GPUS 和假 ka.sh）
与不起进程、直接调函数的（准入、借来的主机、外来进程与作废、放行顺序、时长与份额、推演）。夹具在 fixtures.py。

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import contextlib
import io
import shutil
import signal
import datetime
import json
import math
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import WORKER, Clock, Hosts, dead_pid, gate, load_worker, release, running_job, usage_row, worker_env, worker_module  # noqa: E402

from labmon import probe as P  # noqa: E402
from labmon import rebalance as RB  # noqa: E402


class WorkerBase(unittest.TestCase):
    """起真 worker 进程的公共部分：临时目录、假保活、登记队列、等条件。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name).resolve()
        self.env = worker_env(self.d)                 # 假保活本来在跑、一张 40 GiB 空卡
        self.procs = []

    def tearDown(self):
        for p in self.procs:
            p.terminate()
            p.wait()
        self.tmp.cleanup()

    def w(self, *args):
        return subprocess.run([sys.executable, str(WORKER), *args, "--host", "t"], env=self.env,
                              capture_output=True, text=True)

    def start(self):
        p = subprocess.Popen([sys.executable, str(WORKER), "run", "--host", "t", "--replace"], env=self.env)
        self.procs.append(p)
        return p

    def queue(self, name, lines, env="", *opts):
        root = self.d / name
        (root / "jobs").mkdir(parents=True)
        (root / "jobs" / "q.txt").write_text("\n".join(lines) + "\n")
        (root / "jobs" / "q.env").write_text("QUEUE_STATE=state\nQUEUE_LOGS=logs\n" + env)
        if "--project" not in opts:                                           # add 必写项目 id：缺省用目录名
            opts += ("--project", name)
        self.assertEqual(self.w("add", str(root), "jobs/q.txt", *opts).returncode, 0)
        return root

    def status(self):
        st = self.d / "home" / "hosts" / "t" / "status.json"
        try:
            return json.loads(st.read_text())
        except (OSError, ValueError):
            return {}

    def gate(self, name="go"):
        """任务命令里的闸门：停在这里直到 release(name)（fixtures.gate）。"""
        return gate(self.d, name)

    def release(self, name="go"):
        release(self.d, name)

    def usage(self):
        """本机 usage.jsonl 的各行（还没有为空）。收尾先写 .done 再写用量行：要读用量行就等它，不以 .done 为准。"""
        f = self.d / "home" / "hosts" / "t" / "usage.jsonl"
        return [json.loads(l) for l in f.read_text().splitlines()] if f.exists() else []

    def until(self, cond, timeout=15):
        t = time.time()
        while time.time() - t < timeout:
            if cond():
                return True
            time.sleep(0.1)
        self.fail("等待超时")


class WorkerTest(WorkerBase):
    def test_parallel_queues_marks_and_probe(self):
        a = self.queue("a", [f"a1|{self.gate()}; echo $X $CUDA_VISIBLE_DEVICES   # est_min=1", "a2|exit 3"], env="X=从env来\n")
        b = self.queue("b", [f"b1|{self.gate()}   # gpus=0"])
        self.start()
        self.until(lambda: (a / "state" / "current").exists() and (b / "state" / "current").exists())   # 两条队列并行
        lane = P.queue_gpu_queue({"root": str(a), "jobs": "jobs/q.txt"})
        self.assertTrue(lane["lock_alive"])                     # 看板认得 worker 的锁
        self.release()
        self.until(lambda: (a / "state" / "a2.failed").exists() and (b / "state" / "b1.done").exists())
        self.assertTrue((a / "state" / "a1.done").exists())
        self.assertIn("从env来 GPU-aaa", (a / "logs" / "a1.log").read_text())
        self.until(lambda: not (a / "state" / "lock").exists())
        log = (a / "state" / "queue.log").read_text()
        for s in ("队列启动", "开始 a1（GPU 0 GPU-aaa）", "完成 a1（0 分钟）", "失败 a2（退出码 3", "队列结束"):
            self.assertIn(s, log)
        self.until(lambda: (self.d / "keepalive_demo" / "ka_on").exists())   # 跑完恢复保活
        self.assertEqual((self.d / "keepalive_demo" / "ka.log").read_text().split(), ["stop", "start"])

    def test_waits_for_memory(self):
        self.env["LABMON_GPUS"] = "GPU-aaa:80000:80000"           # 卡 80 GiB，先由占卡任务记账占 40 GiB：60 GiB 放得下，只是现在没空
        self.queue("0bg", [f"holder|{self.gate()}   # vram=40 est_min=0.01"])
        a = self.queue("a", ["big|true   # vram=60", "small|true"])
        self.start()
        st = self.d / "home" / "hosts" / "t" / "status.json"
        self.until(lambda: st.exists() and json.loads(st.read_text())["waiting"])
        w = json.loads(st.read_text())["waiting"][0]
        self.assertEqual(w["name"], "big")
        self.assertIn("60 GiB", w["why"])
        self.assertFalse((self.d / "keepalive_demo" / "ka_on").exists())   # 等卡期间保活保持停着，不来回停启
        self.assertFalse((a / "state" / "small.done").exists())  # 队列内按顺序，不越过等待中的任务
        self.assertIn("排第 1，预计开始 马上）", self.w("ls").stdout)   # 命令行的等待表也写排位与预计开始，与看板一致
        # 等待原因记成事件（项目页时间线据此解释空档）；原因里的数字每轮在变，按类别只记一次（测试里轮与轮之间不睡，0.6 秒已是许多轮）
        time.sleep(0.6)
        ev = [json.loads(l) for l in (self.d / "home" / "hosts" / "t" / "events.jsonl").read_text().splitlines()]
        wt = [e for e in ev if e["kind"] == "wait"]
        self.assertEqual(len(wt), 1)
        self.assertEqual((wt[0]["name"], wt[0]["queue"], wt[0]["root"]), ("big", "jobs/q.txt", str(a)))
        self.assertIn("60 GiB", wt[0]["why"])
        self.release()

    def test_status_has_cmd_tail_and_wait_since(self):
        # 页面展开任务要看命令与日志末尾；等待列表要写已等多久（同一个任务一直等就不重置）
        self.queue("a", [f"t|echo hello; {self.gate()}   # est_min=5 gpus=0"])
        self.queue("b", ["big|true   # vram=60"])
        self.start()
        st = self.d / "home" / "hosts" / "t" / "status.json"
        load = lambda: json.loads(st.read_text()) if st.exists() else {}
        self.until(lambda: load().get("running") and load()["running"][0]["tail"][-1:] == ["hello"] and load().get("waiting"))
        j = load()["running"][0]
        self.assertIn("echo hello", j["cmd"])
        self.assertEqual((j["est_min"], j["log"]), (5.0, "logs/t.log"))
        self.assertTrue(isinstance(j["t0"], float) and 0 < time.time() - j["t0"] < 60 and "start" not in j)   # 开始时刻只写 epoch 秒
        since = load()["waiting"][0]["since"]
        time.sleep(0.5)
        self.assertEqual(load()["waiting"][0]["since"], since)

    def test_idle_start_brings_up_keepalive(self):
        # 服务器重启后手动拉起 worker：没有队列、GPU 上也没进程，就像看门狗一样拉起保活；GPU 上有进程则不拉
        (self.d / "keepalive_demo" / "ka_on").unlink()
        self.env["LABMON_GPU_APPS"] = "4242"
        p = self.start()
        time.sleep(1.2)                                         # 多于 KA_CHECK_S（3 × LABMON_TICK = 0.9 秒）：至少又看过一次
        self.assertFalse((self.d / "keepalive_demo" / "ka_on").exists())
        p.terminate()
        p.wait()
        self.env["LABMON_GPU_APPS"] = ""
        self.start()
        self.until(lambda: (self.d / "keepalive_demo" / "ka_on").exists())

    def test_restart_adopts_running_job(self):
        a = self.queue("a", [f"long|{self.gate()}"])
        p = self.start()
        self.until(lambda: (a / "state" / "current").exists())
        p.terminate()
        p.wait()
        pid = int((a / "state" / "current").read_text().split()[1])
        os.kill(pid, 0)                                         # worker 退出，任务还在跑
        q = self.start()
        self.until(lambda: (a / "state" / "lock").read_text() == str(q.pid))   # 接管后 lock 指向新 worker
        self.release()
        self.until(lambda: (a / "state" / "long.done").exists())
        self.assertEqual((a / "state" / "queue.log").read_text().count("开始 long"), 1)   # 没有重跑

    def test_replace_waits_for_old_worker(self):
        # --replace 接管：旧 worker 正在一个长 tick 里（拷文件、遍历 /tmp），新进程一直等到它退出再接手，不是 30 秒就放弃
        home = self.d / "home" / "hosts" / "t"
        home.mkdir(parents=True)
        old = subprocess.Popen([sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, lambda *a: None); time.sleep(1.5)",
                                "labmon_worker"])
        self.procs.append(old)
        (home / "worker.pid").write_text(str(old.pid))
        t0 = time.time()
        p = self.start()
        self.until(lambda: (home / "worker.pid").read_text() == str(p.pid), timeout=20)
        self.assertGreaterEqual(time.time() - t0, 1.2)
        self.assertIsNotNone(old.poll())

    def test_interrupted_job_requeued(self):
        a = self.queue("a", ["j|true"])
        st = a / "state"
        st.mkdir()
        (st / "current").write_text("j 999999 2026-11-04 10:00:00")   # 服务器重启前在跑、没留退出码
        self.start()
        self.until(lambda: (st / "j.done").exists())
        self.assertIn("中断 j", (st / "queue.log").read_text())

    def test_exclusive_gpu_waits_for_empty_card(self):
        # 独占任务轮到时把卡留住：卡上的任务跑完才启动它，期间后来的、不知道要跑多久的任务也不往这张卡放
        a = self.queue("a", [f"a1|{self.gate('a1')}"])
        self.start()
        self.until(lambda: (a / "state" / "current").exists())
        b = self.queue("b", [f"e|{self.gate('e')}   # exclusive=gpu"])
        self.until(lambda: "等卡" in json.dumps(self.status().get("waiting", []), ensure_ascii=False))
        c = self.queue("c", ["c1|true"])
        self.until(lambda: "c1" in [w["name"] for w in self.status().get("waiting", [])])   # a1 还在跑：c1 也排着，不往留着的卡放
        self.release("a1")
        self.until(lambda: (b / "state" / "current").exists())
        self.assertTrue((a / "state" / "a1.done").exists())
        self.assertFalse((c / "state" / "c1.done").exists())
        self.release("e")
        self.until(lambda: len(self.usage()) == 3)                            # 收尾先写 .done、后写用量行：等用量行齐了再读（3f3ea21 的 CI 在这里偶发失败）
        self.assertTrue((c / "state" / "c1.done").exists())
        recs = self.usage()
        self.assertEqual([(r["name"], r["excl"]) for r in recs], [("a1", None), ("e", "gpu"), ("c1", None)])
        for r in recs:                                                        # 起止时刻只写 epoch 秒（整数），项目 id 就是登记的
            self.assertTrue(isinstance(r["t0"], int) and isinstance(r["t1"], int) and r["t0"] <= r["t1"] <= time.time() + 1)
            self.assertFalse({"start", "end"} & set(r))
        self.assertEqual([r["project"] for r in recs], ["a", "b", "c"])

    def test_deadline_while_queue_runs(self):
        # 队列正在跑、下一个排着时推演要看它会不会被截止指令挡住（11-07 这里漏传队列 key，worker 出错退出）
        a = self.queue("a", ["a1|sleep 1   # est_min=1", "a2|true   # est_min=600"])
        (self.d / "home" / "hosts" / "t").mkdir(parents=True, exist_ok=True)
        (self.d / "home" / "hosts" / "t" / "overrides.json").write_text(json.dumps([{"kind": "deadline", "at": time.time() + 3600}]))
        self.start()
        self.until(lambda: (a / "state" / "a1.done").exists())
        self.until(lambda: "截止" in json.dumps(self.status().get("waiting", []), ensure_ascii=False))
        self.assertNotIn("出错退出", (self.d / "home" / "hosts" / "t" / "worker.log").read_text())

    def test_exclusive_gpu_takes_free_card(self):
        self.env["LABMON_GPUS"] = "GPU-aaa:40000,GPU-bbb:40000"
        a = self.queue("a", [f"a1|{self.gate()}"])
        self.start()
        self.until(lambda: (a / "state" / "current").exists())
        b = self.queue("b", ["e|true   # exclusive=gpu"])
        self.until(lambda: (b / "state" / "e.done").exists())
        self.assertFalse((a / "state" / "a1.done").exists())          # 另一张卡空着，不用等
        self.assertIn("开始 e（GPU 1 GPU-bbb）", (b / "state" / "queue.log").read_text())

    def test_paused_project_leaves_keepalive_on(self):
        # 暂停的项目还有 GPU 任务排着：不会放行，就不为它停保活（以前卡空着、保活也不开，平台可能按空闲关机）
        self.queue("a", ["g|sleep 1"], "", "--project", "p1")
        self.assertIn("暂停 p1", self.w("override", "add", "pause", "p1").stdout)
        self.start()
        self.until(lambda: "暂停中" in json.dumps(self.status().get("waiting", []), ensure_ascii=False))
        time.sleep(0.5)
        self.assertTrue((self.d / "keepalive_demo" / "ka_on").exists())

    def test_hold_obeys_drain(self):
        # 占位任务也守临时指令：drain 下不起（以前绕过所有指令，预备续租等不到“跑完了”）
        a = self.queue("a", ["hold_x|sleep 30   # gpus=0"])
        self.w("override", "add", "drain")
        self.start()
        self.until(lambda: "drain" in json.dumps(self.status().get("waiting", []), ensure_ascii=False))
        self.assertFalse((a / "state" / "current").exists())


class RegistryTest(WorkerBase):
    def test_add_rm_by_content(self):
        # 两个项目的子目录同名、清单路径也相同：各登记一份，不互相覆盖；再 add 同一条沿用原文件；rm 只删自己的
        roots = [self.d / "a1" / "smoke", self.d / "bp" / "smoke"]
        for i, r in enumerate(roots):
            (r / "jobs").mkdir(parents=True)
            (r / "jobs" / "q.txt").write_text("x|true\n")
            (r / "jobs" / "q.env").write_text(f"QUEUE_STATE=state{i}\n")
        qd = self.d / "home" / "hosts" / "t" / "queues"
        for r in roots:
            self.assertEqual(self.w("add", str(r), "jobs/q.txt", "--project", r.parent.name).returncode, 0)
        self.assertEqual(len(list(qd.glob("*.json"))), 2)
        self.assertEqual(self.w("add", str(roots[0]), "jobs/q.txt", "--project", "a1", "--stop", "term").returncode, 0)
        self.assertEqual(len(list(qd.glob("*.json"))), 2)
        self.w("rm", str(roots[0]), "jobs/q.txt")
        self.assertEqual([json.loads(f.read_text())["project"] for f in qd.glob("*.json")], ["bp"])

    def test_rm_by_list_file(self):
        # #77：登记时 ROOT 写到了 jobs 子目录（ROOT=<根>/code/<时间戳>/jobs、JOBS=q.txt），status 列的是拼起来的路径；
        # 按 status 里看到的路径从别处断开去 rm（<根>/code/<时间戳> + jobs/q.txt，或 <根> + code/<时间戳>/jobs/q.txt）也撤得掉，代码目录已经删了也一样
        top = self.d / "proj"
        code = top / "code" / "20261118T000000Z-abc"
        (code / "jobs").mkdir(parents=True)
        (code / "jobs" / "q.txt").write_text("x|true\n")
        (code / "jobs" / "r.txt").write_text("x|true\n")
        (code / "jobs" / "r.env").write_text("QUEUE_STATE=state_r\n")
        qd = self.d / "home" / "hosts" / "t" / "queues"
        for jobs in ("q.txt", "r.txt"):
            self.assertEqual(self.w("add", str(code / "jobs"), jobs, "--project", "p").returncode, 0)
        shutil.rmtree(top / "code")
        r = self.w("rm", str(code), "jobs/q.txt")
        self.assertEqual(r.returncode, 0, r)
        self.assertIn("已移除 %s q.txt" % (code / "jobs"), r.stdout)
        r = self.w("rm", str(top) + "/", "./code/20261118T000000Z-abc/jobs/r.txt", "--expect-project", "p")
        self.assertEqual(r.returncode, 0, r)
        self.assertEqual(list(qd.glob("*.json")), [])
        self.assertIn("没登记过", self.w("rm", str(code), "jobs/q.txt").stdout)

    def test_invalid_stop_keeps_existing_registration(self):
        root = self.queue("q", ["x|true"])
        (root / "escape").symlink_to(self.d, target_is_directory=True)
        reg = next((self.d / "home" / "hosts" / "t" / "queues").glob("*.json"))
        before = reg.read_bytes()
        for stop in ("file:../outside", "file:/outside", "file:escape/stop"):
            with self.subTest(stop=stop):
                result = self.w("add", str(root), "jobs/q.txt", "--project", "q", "--stop", stop)
                self.assertEqual(result.returncode, 2, result)
                self.assertEqual(reg.read_bytes(), before)
        moved = subprocess.run([sys.executable, str(WORKER), "add", str(root), "jobs/q.txt", "--project", "q",
                                "--stop", "file:../outside", "--host", "u"], env=self.env, capture_output=True, text=True)
        self.assertEqual(moved.returncode, 2, moved)
        self.assertEqual(reg.read_bytes(), before)
        self.assertFalse((self.d / "home" / "hosts" / "u" / "queues").exists())
        result = self.w("add", str(root), "jobs/q.txt", "--project", "q", "--stop", "file:signals/stop")
        self.assertEqual(result.returncode, 0, result)
        self.assertEqual(json.loads(reg.read_text())["stop"], "file:signals/stop")

    def test_add_refuses_shared_state_dir(self):
        # 两条队列的状态目录相同：current、lock、完成标记会互相覆盖，不让登记（同机、跨主机、算力池均拦截，#314）
        for n in ("a", "b"):
            (self.d / "r" / "jobs").mkdir(parents=True, exist_ok=True)
            (self.d / "r" / "jobs" / f"{n}.txt").write_text("x|true\n")
            (self.d / "r" / "jobs" / f"{n}.env").write_text("QUEUE_STATE=state\n")
        self.assertEqual(self.w("add", str(self.d / "r"), "jobs/a.txt", "--project", "r").returncode, 0)
        # 同主机不同清单共用 QUEUE_STATE 拒绝
        r = self.w("add", str(self.d / "r"), "jobs/b.txt", "--project", "r")
        self.assertEqual(r.returncode, 2)
        self.assertIn("状态目录", r.stderr)
        self.assertIn("jobs/a.txt", r.stderr)
        self.assertIn("QUEUE_STATE", r.stderr)
        # 同共享域另一主机（及算力池）不同清单共用 QUEUE_STATE 拒绝
        r_other = subprocess.run([sys.executable, str(WORKER), "add", str(self.d / "r"), "jobs/b.txt",
                                  "--project", "r", "--host", "u"], env=self.env, capture_output=True, text=True)
        self.assertEqual(r_other.returncode, 2)
        self.assertIn("主机 t 上登记的", r_other.stderr)
        self.assertIn("QUEUE_STATE", r_other.stderr)
        r_pool = subprocess.run([sys.executable, str(WORKER), "add", str(self.d / "r"), "jobs/b.txt",
                                 "--project", "r", "--host", "pool"], env=self.env, capture_output=True, text=True)
        self.assertEqual(r_pool.returncode, 2)
        self.assertIn("QUEUE_STATE", r_pool.stderr)
        # 同一清单重登记（含不同路径写法 ./jobs/a.txt 与换主机搬到 u）允许
        r_same = self.w("add", str(self.d / "r"), "./jobs/a.txt", "--project", "r")
        self.assertEqual(r_same.returncode, 0, r_same.stderr)
        r_move = subprocess.run([sys.executable, str(WORKER), "add", str(self.d / "r" / "jobs"), "a.txt",
                                 "--project", "r", "--host", "u"], env=self.env, capture_output=True, text=True)
        self.assertEqual(r_move.returncode, 0, r_move.stderr)

    def test_add_requires_project(self):
        # 项目 id 只认登记时写的 --project（就是看板项目 id），不写就不登记
        (self.d / "r" / "jobs").mkdir(parents=True)
        (self.d / "r" / "jobs" / "a.txt").write_text("x|true\n")
        r = self.w("add", str(self.d / "r"), "jobs/a.txt")
        self.assertEqual(r.returncode, 2)
        self.assertIn("--project", r.stderr)
        qd = self.d / "home" / "hosts" / "t" / "queues"
        self.assertEqual(list(qd.glob("*.json")) if qd.exists() else [], [])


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


class EmptyQueueTest(WorkerBase):
    def test_empty_queue_marked(self):
        # 清单跑空了的队列（项目暂时没实验）照样登记着，状态里标“空着”，别的项目不当它在抢卡
        root = self.queue("q", ["a|true"])
        self.start()
        self.until(lambda: (root / "state" / "a.done").exists())
        self.until(lambda: (self.status().get("queues") or [{}])[0].get("empty") is True)
        self.assertIn("空着", self.w("ls").stdout)
        with open(root / "jobs" / "q.txt", "a") as f:                     # 往清单里加任务就接着跑
            f.write("b|true\n")
        self.until(lambda: (root / "state" / "b.done").exists())


class UnitBase(unittest.TestCase):
    """不起进程、直接调 worker 函数的公共部分：临时目录下的多主机夹具（hosts，共享 HOME），worker 模块与本机 t 的 Worker（状态目录已建）。
    别的主机的状态、用量记录与清单都经 hosts 写（fixtures.Hosts）。"""

    def extra(self) -> dict:
        """worker 模块另加的环境变量（假 cgroup 等），子类按需覆盖。"""
        return {}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name).resolve()
        self.hosts = Hosts(self.d, **self.extra())
        self.m = self.hosts.m
        self.w = self.hosts.worker("t")

    def tearDown(self):
        self.hosts.close()                        # tick 真放行的任务还在写状态目录时删不掉（#185）
        self.tmp.cleanup()

    def req(self, **kw):
        """一次单元申请（缺省不用卡），与 tick 一样经 new_req 拼、prep 补全（est、held、stall、since、dur、charge）；kw 覆盖字段。"""
        r = self.m.new_req("slot", kw.pop("key", "r"), kw.pop("project", "p"), kw.pop("name", "u"), id="1", pid=1, ngpu=kw.pop("ngpu", 0), t=time.time(), **kw)
        return self.w.prep(r, time.time(), {})

    def place(self, r, gpus=None, apps=()):
        """真放行一个请求：按此刻的快照（gpus 为 query_gpus 形状的各卡空闲，不给用 info 里的；apps 是 GPU 进程）。"""
        return self.w.place(r, self.w.snapshot({}, gpus, apps))

    def cards(self, *free, total=40000.0):
        """主机现状里的几张卡 GPU-a、GPU-b…，各空 free MB；返回 query_gpus 形状的 [(序号, UUID, 空闲)]。"""
        gs = [{"i": i, "uuid": "GPU-" + "abcd"[i], "name": "A", "total": total, "used": total - f, "free": f, "util": 0.0} for i, f in enumerate(free)]
        self.w.info = dict(self.w.info, gpus=gs)
        return [(g["i"], g["uuid"], g["free"]) for g in gs]

    def events(self, kind=None):
        f = Path(self.w.p.events)
        ev = [json.loads(l) for l in f.read_text().splitlines()] if f.exists() else []
        return [e for e in ev if kind is None or e["kind"] == kind]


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
        # 前置还会跑的、跑失败的留在原处并写是哪一个；有别的行写 after= 等着的那一行也留在原处（同 offers 的 cant_move）。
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

    def test_fit_list_json_head(self):
        # #25：算力池往哪台放（pool.fit_head）问 fit --list --json：只看队首（跑完的、在跑的跳过），打一行 JSON：要多少（没有能算的主机也给）、
        # 各台放不放得下与原因（同 FitHost.open）、状态过期的写原因；池目录（--host pool）没有 worker，不看它自己（旧代码不认 --json）
        now = self.hosts.now()
        self.hosts.usage("t", [usage_row("j_s0", "bp", now - 3600, now - 1800, ram_peak=2.0, vram_peak=20000.0, cores_peak=1.0)])
        q, = self.hosts.queues({"L": ["j_s1|true", "j_s2|true", "j_s3|true   # gpus=3"]}, project="bp")
        os.makedirs(q["state"])
        Path(q["state"], "j_s1.done").write_text("")
        self.hosts.register(self.m.POOL, "L", "bp")
        self.fit_two_cards(running=[])
        self.hosts.status("old", age=900, info={"gpus": []})
        import contextlib
        import io

        def ask(hosts):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                rc = self.m.fit_list(self.m.Paths(self.m.POOL), str(self.d / "L"), "jobs/q.txt", "bp", list(hosts), True)
            self.assertEqual(rc, 0, out.getvalue())
            return json.loads(out.getvalue().strip().splitlines()[-1])
        r = ask(("t", "old"))
        self.assertEqual(r["head"], "j_s2")
        self.assertEqual((r["need"]["ngpu"], round(r["need"]["vram"]), r["need"]["cpus"], r["need"]["src"]), (1, 21, 1, "同名 近 1 次峰值 ×1.1"))
        self.assertTrue(r["hosts"]["t"]["ok"], r)
        self.assertIn("可用", r["hosts"]["t"]["why"])
        self.assertEqual(r["hosts"]["old"], {"ok": False, "why": "old 的 worker 没在跑（状态 15 分钟没更新）", "nofit": False, "skip": True})
        self.assertNotIn(self.m.POOL, r["hosts"])
        self.assertEqual(ask(())["need"]["ngpu"], 1)                           # 没有候选主机也给 need（池据此挑服务器来借）
        Path(q["state"], "j_s2.done").write_text("")
        r = ask(("t",))
        self.assertEqual((r["head"], r["need"]["ngpu"]), ("j_s3", 3))       # 要 3 张卡，t 只有 2 张
        self.assertFalse(r["hosts"]["t"]["ok"])
        Path(q["state"], "j_s3.done").write_text("")
        self.assertIsNone(ask(("t",))["head"])
        # 池借的主机 gone 换了容器、清单回池里：current 里还记着它放的 j_s3（容器没了，任务也没了）。看板说 gone 已归还（returned.json）时
        # 不算在跑，j_s3 重新当队首；没说的照旧当在跑、不再分（Codex 审查 #75）
        os.remove(Path(q["state"], "j_s3.done"))
        Path(q["state"], "current").write_text("j_s3 4242 %s gone\n" % time.strftime("%Y-%m-%d %H:%M:%S"))
        self.assertIsNone(ask(("t",))["head"])
        Path(self.m.Paths("t").returned).write_text(json.dumps({"hosts": ["gone"]}))
        self.assertEqual(ask(("t",))["head"], "j_s3")

    def test_fit_list_json_head_par(self):
        # 并行清单（#147）：池问 fit --list --json 时队首同 pool_view，取窗口里第一行依赖满足的（A after=B 在前、B 独立：问的是 B）
        q, = self.hosts.queues({"L": ["# labmon: par=2", "A|true   # after=B", "B|true"]}, project="bp")
        os.makedirs(q["state"])
        self.hosts.register(self.m.POOL, "L", "bp")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = self.m.fit_list(self.m.Paths(self.m.POOL), str(self.d / "L"), "jobs/q.txt", "bp", [], True)
        self.assertEqual(rc, 0, out.getvalue())
        self.assertEqual(json.loads(out.getvalue().strip().splitlines()[-1])["head"], "B")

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
            self.assertEqual(self.w.policy(), {"cap": 600.0, "hl": 86400.0, "w": {"a": 100.0}, "own": {}})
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
            self.assertEqual(self.m.read_current(q["state"]), [("x1", lock.pid, float(int(t0)), None)])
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
        name, pid, t0, _ = self.m.read_current(q["state"])[0]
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


class AdmitTest(UnitBase):
    """放行顺序（admit）：focus、用量 ÷ 权重、先来先跑、等满 wait_cap 的屏障与回填、排位；屏障预计何时放行（shadow）。"""

    NOW = 1_000_000.0

    def rq(self, key, project, since, dur=None, charge=0.0, kind="queue", name=None):
        return {"key": key, "kind": kind, "project": project, "name": name or key, "since": self.NOW - since, "dur": dur, "charge": charge}

    def test_order(self):
        order = []
        place = lambda r: order.append(r["key"])                                           # 都放行（返回 None）
        reqs = [self.rq("a1", "a", 100), self.rq("a2", "a", 200), self.rq("b1", "b", 50), self.rq("c1", "c", 10)]
        self.assertEqual(self.m.admit(reqs, {"c"}, self.m.POLICY, {"a": 1.0, "b": 4.0}, self.NOW, place), [])
        self.assertEqual(order, ["c1", "a2", "a1", "b1"])                                   # focus 先；a 用得少先；a 里先来的 a2 先
        order.clear()
        self.m.admit(reqs, set(), dict(self.m.POLICY, w={"b": 8.0}), {"a": 1.0, "b": 4.0}, self.NOW, place)
        self.assertEqual(order, ["c1", "b1", "a2", "a1"])                                   # 没用过的 c 先；b 的 4 ÷ 8 < a 的 1
        order.clear()
        reqs[1]["charge"] = 5.0                                                             # 放行 a2 先记 5 卡·时：a 变成 6，轮到 b1
        self.m.admit(reqs, set(), self.m.POLICY, {"a": 1.0, "b": 4.0}, self.NOW, place)
        self.assertEqual(order, ["c1", "a2", "b1", "a1"])

    def test_person_share(self):
        # 按人的份额（#23）：先比人（同一人的几个项目用量合起来），同一人的项目之间才看优先与 用量 ÷ 权重
        order = []
        place = lambda r: order.append(r["key"])
        pol = dict(self.m.POLICY, own={"a": "amy", "b": "amy", "c": "bob"})
        reqs = [self.rq("a1", "a", 100), self.rq("b1", "b", 50), self.rq("c1", "c", 10)]
        use = {"a": 1.0, "b": 1.0, "c": 1.5}                                               # amy 合计 2 > bob 1.5：按项目比 a、b 都比 c 小
        self.assertEqual(self.m.admit(reqs, set(), pol, use, self.NOW, place), [])
        self.assertEqual(order, ["c1", "a1", "b1"])                                         # bob 先；amy 的两个之间同为 1.0、先来的 a1 先
        order.clear()
        self.m.admit(reqs, {"b"}, pol, use, self.NOW, place)
        self.assertEqual(order, ["c1", "b1", "a1"])                                         # 优先只在同一人的项目之间排前，不越过 bob（维护者 2026-11-17 定）
        order.clear()
        self.m.admit(reqs, set(), dict(pol, w={"a": 4.0}), use, self.NOW, place)
        self.assertEqual(order, ["c1", "a1", "b1"])                                         # 权重只在 amy 的项目之间起作用
        order.clear()
        self.m.admit(reqs, set(), dict(pol, w={"b": 4.0}), use, self.NOW, place)
        self.assertEqual(order, ["c1", "b1", "a1"])
        order.clear()
        reqs[2]["charge"] = 1.0                                                             # c1 放行记 1 卡·时：bob 变成 2.5 > amy 2，下一个仍是 amy 的
        self.m.admit(reqs + [self.rq("c2", "c", 5)], set(), pol, use, self.NOW, place)
        self.assertEqual(order, ["c1", "a1", "b1", "c2"])
        # 排位带这人的用量；没写人员键的项目合起来算一份（旧看板、看板上没有的项目），全都没写时与按项目比一样（test_order）
        out = self.m.admit([self.rq("a1", "a", 100), self.rq("z1", "z", 1)], set(), pol, {"a": 1.0, "b": 1.0, "z": 0.5}, self.NOW, lambda r: ("放不下", False))
        self.assertEqual([(r["key"], pos["puse"]) for r, _, pos in out], [("z1", 0.5), ("a1", 2.0)])
        self.assertEqual(self.m.fair_key(self.rq("z1", "z", 1), set(), pol, {"a": 1.0, "y": 0.25, "z": 0.5})[0], 0.75)

    def test_barrier_backfill_and_pos(self):
        cap, shadows = self.m.POLICY["cap"], []
        place = lambda r: ("显存不够", True) if r["key"] == "big" else None

        def shadow(r):
            shadows.append(r["key"])
            return self.NOW + cap
        big = self.rq("big", "a", 31 * 60)
        reqs = [big, self.rq("small", "b", 60, dur=10), self.rq("slow", "c", 30, dur=60), self.rq("hold_x", "d", 5)]
        out = self.m.admit(reqs, set(), self.m.POLICY, {}, self.NOW, place, shadow)
        self.assertEqual([(r["key"], pos["n"]) for r, _, pos in out], [("big", 1), ("slow", 2)])     # small 回填（10×1.2 分钟内跑完），占位任务不受屏障管
        self.assertEqual(out[0][2], {"n": 1, "puse": 0.0, "focus": False, "ratio": 0.0, "barrier": True})
        self.assertEqual(out[1][2]["behind"], ["a", "big"])
        self.assertEqual(out[1][1], "让位：a 的 big 已等 31 分钟（等了 30 分钟以上的不再被越过；它预计 %s 能放行，这之前跑得完的才放）"
                         % self.m.now_str(self.NOW + cap)[5:16])
        self.assertEqual(shadows, ["big"])                                                  # 后面有请求才推，且只推一次
        out = self.m.admit([big, self.rq("slow", "c", 30, dur=60)], set(), self.m.POLICY, {}, self.NOW, place, lambda r: None)
        self.assertEqual(out[1][1], "让位：a 的 big 已等 31 分钟（等了 30 分钟以上的不再被越过）")       # 推不出何时放行：一律让位
        out = self.m.admit([big], set(), self.m.POLICY, {}, self.NOW, place, shadow)
        self.assertEqual((len(out), shadows), (1, ["big"]))                                 # 只有屏障自己：不推
        out = self.m.admit([self.rq("big", "a", 100), self.rq("slow", "c", 30, dur=60)], set(), self.m.POLICY, {}, self.NOW, place)
        self.assertEqual([r["key"] for r, _, _ in out], ["big"])                            # 没等满 cap：不成屏障
        self.assertNotIn("barrier", out[0][2])
        place2 = lambda r: ("缺本地文件", False) if r["key"] == "big" else None             # 不是卡在资源上：等再久也不挡人
        out = self.m.admit([big, self.rq("slow", "c", 30, dur=60)], set(), self.m.POLICY, {}, self.NOW, place2)
        self.assertEqual([r["key"] for r, _, _ in out], ["big"])

    def test_fits_before(self):
        f = self.m.fits_before
        self.assertEqual((f(0, 10, 720), f(0, 10, 719), f(0, None, 1000), f(0, 10, None)), (True, False, False, False))

    def test_shadow(self):
        # 屏障 u 要 21 GiB，卡上 r1 占着 30 GiB 还要跑 20 分钟：预计那时放行；要的比卡大则推不出
        now = time.time()
        self.cards(9000)
        self.w.running["r"] = {"key": "r", "kind": "slot", "name": "r1", "project": "a", "t0": now - 600, "est_min": 30, "gpus": ["GPU-a"],
                               "est": {"ram": 1.0, "vram": 30.0}, "use": {}, "tag": None, "excl": None}
        r = self.req(ngpu=1, vram=20.0, est_min=10)
        self.assertAlmostEqual(self.w.shadow(r, now, self.m.POLICY, set(), {}), now + 1200, delta=1)
        self.assertIsNone(self.w.shadow(self.req(ngpu=1, vram=50.0, est_min=10), now, self.m.POLICY, set(), {}))


class ShareTest(UnitBase):
    """公平份额的输入：本机在跑的（own_runs）、别的主机在跑的（peers）、合起来的衰减用量（share）；运行中任务的预计结束取看板写来的（run_end）。"""

    def test_own_runs_and_share(self):
        now = time.time()
        self.cards(40000)
        j = lambda name, project, t0, est_min, ngpu=1, vram=20.0: {"key": name, "kind": "slot", "name": name, "project": project, "t0": t0,
                                                                   "est_min": est_min, "gpus": ["GPU-a"] if ngpu else [], "ngpu": ngpu,
                                                                   "est": {"ram": 1.0, "vram": vram}, "use": {}, "excl": None}
        self.w.running = {"a": j("a", "pa", now - 1800, 60), "h": j("hold_x", "pa", now - 60, None), "b": j("b", "pb", now - 60, 10, ngpu=0)}
        runs = self.w.own_runs(now)
        self.assertEqual([(p, c, t0) for p, c, t0, _ in runs], [("pa", 0.512, round(now - 1800)), ("pb", 0.0, round(now - 60))])   # 20 GiB 占 39 GiB 卡；占位不算
        self.assertEqual(runs[0][3], round(now + 1800))
        use = self.w.share(now, self.m.POLICY)
        self.assertAlmostEqual(use["pa"], 0.512 * (0.5 + 0.5), delta=0.01)                 # 已跑半小时（衰减一点）+ 预计还要跑半小时
        self.assertEqual(use["pb"], 0.0)

    def test_peers(self):
        now = time.time()
        w = lambda h, run, age=0, reread=True: self.hosts.status(h, age=age, reread=reread, share={"run": run})   # noqa: E731
        f = w("o", [["x", 1.0, now - 3600, now + 3600]])
        os.utime(f, (now - 400, now - 400))                                                # 修改时间是共享盘服务器的时钟（慢几分钟）：不看它，看状态里的 t
        w("stale", [["y", 1.0, now - 3600, now + 3600]], age=400)                           # 那台 worker 不在了
        w("t", [["me", 1.0, now, now + 60]])                                               # 本机自己的不算（own_runs 另记）
        self.assertEqual(self.w.peers(now), [("x", 1.0, now - 3600, now + 3600)])
        w("o2", [["z", 2.0, now, now + 60]], reread=False)
        self.assertEqual(len(self.w.peers(now + 10)), 1)                                   # PEER_EVERY 内不重读
        self.assertEqual(len(self.w.peers(now + self.m.PEER_EVERY)), 2)

    def test_run_end_uses_dashboard_eta(self):
        # 看板按日志进度算的预计结束（eta.json）优先，但只认任务开始后写的；没有就 开始 + 预计时长
        now = time.time()
        j = {"key": "s", "kind": "slot", "name": "u", "project": "p", "t0": now - 100, "est_min": 30, "gpus": [], "use": {}}
        Path(self.w.p.eta).write_text(json.dumps({"t": now, "jobs": {"p|u": now + 500}}))
        self.w.load_eta()
        self.assertAlmostEqual(self.w.run_end(j, now), now + 500, delta=1)
        Path(self.w.p.eta).write_text(json.dumps({"t": now - 200, "jobs": {"p|u": now + 500}}))
        os.utime(self.w.p.eta, (now + 1, now + 1))                                          # 文件变了才重读
        self.w.load_eta()
        self.assertAlmostEqual(self.w.run_end(j, now), now - 100 + 1800, delta=1)
        os.remove(self.w.p.eta)
        self.w.load_eta()
        self.assertEqual(self.w.eta, {})
        # 占位任务不看看板写来的（它没有日志进度，看板的就是推演的回声）：按估时
        Path(self.w.p.eta).write_text(json.dumps({"t": now, "jobs": {"p|hold_u": now + 500}}))
        self.w.load_eta()
        self.assertAlmostEqual(self.w.run_end(dict(j, name="hold_u"), now), now - 100 + 1800, delta=1)


class DepsTest(UnitBase):
    """任务依赖（after= 跑成功、afterany= 跑完）：按 项目 + 任务名 认（dep_state），没满足的不放行（dep_block，同被临时指令挡住），
    推演里排在依赖满足的时刻，占位任务排上后结束取 dep_end。"""

    def test_dep_end(self):
        k, e = self.m.dep_keys, self.m.dep_end
        keys = k({"project": "p", "deps": ["x", "q/y"], "deps_any": ["z"]})
        self.assertEqual(keys, [("p", "x", False), ("q", "y", False), ("p", "z", True)])
        ends = {("p", "x"): 500, ("q", "y"): 300, ("p", "z"): 200}
        self.assertEqual(e(keys, 100, ends), 500)                                     # 取最晚的
        self.assertEqual(e(keys, 600, ends), 600)                                     # 都已结束：不早于此刻
        self.assertIsNone(e(keys, 100, {("p", "x"): 500}))                            # 有不知道何时结束的
        self.assertIsNone(e(keys, 100, ends, {("p", "x")}))                           # after= 等的失败了：永远满足不了
        self.assertEqual(e(keys, 100, dict(ends, **{}), {("p", "z")}), 500)           # afterany= 等的失败了也算跑完
        self.assertEqual(self.m.dep_names(keys, "p"), "x、q/y、z")

    def test_dep_block_states(self):
        # a 清单：ok 跑成功、bad 失败、again 失败过又删了 .failed 重跑（还会跑）；b 清单的各行等它们；ghost 哪里都没有
        qs = self.hosts.queues({"a": ["ok|true", "bad|true", "again|true"],
                                "b": ["w1|true   # after=ok", "w2|true   # after=bad", "w3|true   # afterany=bad", "w4|true   # after=again",
                                      "w5|true   # after=ghost", "w6|true   # after=ok,pb/far"]}, "pa")
        os.makedirs(qs[0]["state"])
        for f in ("ok.done", "bad.failed"):
            Path(qs[0]["state"], f).write_text("")
        self.w.hist = [{"project": "pa", "name": "again", "rc": "1", "t1": 1, "ram_peak": 1.0},
                       {"project": "pb", "name": "far", "rc": "0", "t1": 2, "ram_peak": 1.0},
                       {"project": "pb", "name": "far", "rc": "137", "t1": 3, "ram_peak": 1.0, "requeued": True}]   # 被挤掉重排的不算失败
        now = time.time()
        self.w.queue_durs(qs)
        self.w.dep_state(qs, now)
        self.assertEqual({k: v for k, v in self.w.dep_idx.items() if k[1] in ("ok", "bad", "again", "far")},
                         {("pa", "ok"): "done", ("pa", "bad"): "failed", ("pa", "again"): "pending", ("pb", "far"): "done"})
        self.assertEqual(self.w.dead, {("pa", "bad")})
        blk = {n: self.w.dep_block(dict(h, project="pa", name=n), now) for n, h in self.w.qlists[qs[1]["key"]][1]}
        self.assertIsNone(blk["w1"])
        self.assertEqual(blk["w2"][0], "failed")
        self.assertIn("等的 bad 跑失败了", blk["w2"][1])
        self.assertIsNone(blk["w3"])                                                  # afterany= 不管成败
        self.assertEqual(blk["w4"], ("wait", "等 again 跑完"))                       # 还会跑、推演还没算出何时结束
        self.assertEqual(blk["w5"], ("wait", "等 ghost（%s）" % self.m.MISS_NOTE))       # 找不到：满 DEP_MISS_S 才报（#56）
        w5 = dict(self.w.qlists[qs[1]["key"]][1][4][1], project="pa", name="w5")
        self.assertEqual(self.w.dep_block(w5, now + self.m.DEP_MISS_S - 1)[0], "wait")
        self.assertEqual(self.w.dep_block(w5, now + self.m.DEP_MISS_S)[0], "missing")
        self.assertIn("找不到等的 ghost", self.w.dep_block(w5, now + self.m.DEP_MISS_S)[1])
        self.assertIsNone(blk["w6"])
        self.w.ends[("pa", "again")] = now + 3600
        self.assertEqual(self.w.dep_block(dict(self.w.qlists[qs[1]["key"]][1][3][1], project="pa", name="w4"), now),
                         ("wait", "等 again 跑完（预计 %s）" % self.m.now_str(now + 3600)[5:16]))

    def test_tick_holds_back_until_deps_done(self):
        # b1 等 a1：a1 在跑时 b1 不放行、不排位，等待项标 dep；a1 跑完（.done）后下一轮放行。c1 等的不存在：标 missing，记 dep 事件
        qs = self.hosts.queues({"a": ["a1|sleep 1   # gpus=0 est_min=1"], "b": ["b1|sleep 30   # gpus=0 after=a1"], "c": ["c1|true   # gpus=0 after=nope"]}, "pa")
        try:
            self.w.tick(qs, True)
            st = json.loads(Path(self.w.p.status).read_text())
            self.assertEqual({j["name"] for j in self.w.running.values()}, {"a1"})
            w = {x["name"]: x for x in st["waiting"]}
            self.assertEqual((w["b1"]["dep"], w["b1"]["pos"], w["b1"]["why"]), ("wait", None, w["b1"]["why"]))
            self.assertTrue(w["b1"]["why"].startswith("等 a1 跑完"))
            self.assertEqual(w["c1"]["dep"], "wait")                       # 找不到：满 DEP_MISS_S 才报
            self.assertEqual(self.events("dep"), [])
            plan = {j["name"]: j for ln in st["plan"]["lanes"] for j in ln["jobs"]}
            self.assertEqual(plan["b1"]["deps"], [["pa", "a1"]])
            j, t = next(iter(self.w.running.values())), time.time()
            while self.w.alive_job(j) and time.time() - t < 10:
                time.sleep(0.2)
            self.hosts.advance(self.m.DEP_MISS_S)
            self.w.tick(qs, False)                          # 先收尾 a1（.done），同一轮里 b1 的依赖就满足了；c1 满时限报找不到、记 dep 事件
            self.assertIn("b1", {j["name"] for j in self.w.running.values()})
            st = json.loads(Path(self.w.p.status).read_text())
            self.assertEqual({x["name"]: x["dep"] for x in st["waiting"]}["c1"], "missing")
            self.assertEqual([e["name"] for e in self.events("dep")], ["c1"])
            self.assertTrue(Path(qs[0]["state"], "a1.done").exists())
        finally:
            for j in self.w.running.values():
                os.killpg(j["pid"], 9)

    def test_forecast_gates_and_holds(self):
        # 本机：b1、hold_local 都等 a2（a2 排在 a1 后面，第一遍里晚于它们才推演到，等它排上再放）；n1 接在 hold_local 后面。
        # 别的主机：hold_peer 等 pb 在 o 上的 b9（那台 plan 里 5 小时后结束）。已跑完：old_ok 有 rc=0 的用量记录，old_mark 有 .done。
        # hold_ghost 等的哪里都找不到：排不上。运行中的 hold_run 也等 a2：按第二遍算预计结束
        now = time.time()
        self.cards(40000)
        qs = self.hosts.queues({"a": ["a1|true   # vram=20 est_min=60", "old_mark|true", "a2|true   # vram=20 est_min=30"],
                                "h1": ["hold_local|sleep 1   # est_min=900 after=a2", "n1|true   # gpus=0 est_min=10"],
                                "h2": ["hold_peer|sleep 1   # est_min=900 after=pb/b9"],
                                "h3": ["hold_done|sleep 1   # est_min=900 after=old_ok,pa/old_mark"],
                                "h4": ["hold_ghost|sleep 1   # est_min=900 after=ghost"],
                                "h5": ["hold_run|sleep 1   # est_min=900 after=a2"],
                                "h6": ["b1|true   # vram=10 est_min=20 after=a2"]}, "pa")
        os.makedirs(qs[0]["state"])
        Path(qs[0]["state"], "old_mark.done").write_text("")
        self.w.hist = [{"project": "pa", "name": "old_ok", "rc": "0", "t0": now - 7200, "t1": now - 3600, "ram_peak": 1.0}]
        self.hosts.status("o", plan={"t": now, "lanes": [{"project": "pb", "jobs": [{"name": "b9", "t0": now, "t1": now + 5 * 3600}]}]},
                          todo=[{"project": "pb", "jobs": ["b9"], "deps": {}, "held": None}])
        self.w.running["h5"] = {"key": "h5", "kind": "queue", "name": "hold_run", "project": "pa", "t0": now - 600, "deps": [], "deps_any": [],
                                "gpus": [], "use": {}, "est": None, "excl": None, "tag": None}
        _, reqs = self.w.requests(qs, False)
        self.w.queue_durs(qs)
        self.w.dep_state(qs, now)
        self.w.dep_miss[("pa", "ghost")] = now - self.m.DEP_MISS_S       # 找不到已满时限
        for r in reqs:
            self.w.prep(r, now, {})
        dep = {r["name"]: (r["dep"] or [None])[0] for r in reqs}
        self.assertEqual({k: dep[k] for k in ("hold_local", "hold_peer", "hold_done", "hold_ghost", "b1")},
                         {"hold_local": "wait", "hold_peer": "wait", "hold_done": None, "hold_ghost": "missing", "b1": "wait"})
        self.w.forecast(qs, reqs, {}, now, self.m.POLICY)
        plan = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}
        stuck = {os.path.basename(ln["root"]): ln["stuck"] for ln in self.w.plan["lanes"] if ln.get("stuck")}
        self.assertAlmostEqual(plan["a2"]["t1"], now + 90 * 60, delta=2)
        self.assertAlmostEqual(plan["b1"]["t0"], now + 90 * 60, delta=2)                      # 等依赖满足才排，不按资源提前放
        self.assertEqual(plan["b1"]["deps"], [["pa", "a2"]])
        self.assertAlmostEqual(plan["hold_local"]["t0"], now + 90 * 60, delta=2)
        self.assertAlmostEqual(plan["hold_local"]["t1"], now + 90 * 60, delta=2)              # 依赖满足就放行
        self.assertAlmostEqual(plan["n1"]["t0"], now + 90 * 60, delta=2)
        self.assertAlmostEqual(plan["hold_peer"]["t1"], now + 5 * 3600, delta=2)
        self.assertEqual(plan["hold_peer"]["deps"], [["pb", "b9"]])
        self.assertAlmostEqual(plan["hold_done"]["t1"], now, delta=2)
        self.assertNotIn("hold_ghost", plan)
        self.assertEqual(stuck["h4"], "hold_ghost 等的 ghost 跑不成或不知道何时跑完")
        self.assertTrue(plan["hold_run"]["run"])
        self.assertAlmostEqual(plan["hold_run"]["t1"], now + 90 * 60, delta=2)                  # 运行中的也按第二遍
        self.assertEqual(plan["hold_run"]["deps"], [["pa", "a2"]])
        self.assertNotIn("deps", plan["a2"])
        self.assertAlmostEqual(self.w.run_end(self.w.running["h5"], now), now + 90 * 60, delta=2)
        self.w.ends[("pa", "a2")] = 0                                                              # a2 跑完了、它还没放行：算现在，不按超时往后推
        self.assertEqual(self.w.run_end(self.w.running["h5"], now + 10), now + 10)

    def test_dep_why_matches_forecast_start(self):
        # #166：同份 status.json 中等待项的 why 预计时刻必须与推演 start 一致：
        # 1) 跨主机 peer_ends 从 16 小时后提前到 2 小时后：当轮立即重推，且同轮刷新 why，why 与 start 一致；
        # 2) 已 stopped 的旧主机留有更晚的旧 plan：不污染 peer_ends / self.ends，且不再维护旧 peer_end 兼容表；
        # 3) 依赖之一刚 .done（旧 ends 记着 14 小时后）：同轮 why 不再被已 done 的旧项拉高；
        # 4) 本机 4 层依赖链（清单倒序：s3 → s2 → s1 → t0）：forecast 迭代收敛，why 预计时刻与 start 一致。
        now = time.time()
        self.cards(40000)
        qs = self.hosts.queues({
            "a_wait": ["w_peer|true   # gpus=0 est_min=10 after=pb/p_fast,pb/p_done"],
            "b_chain": ["# labmon: par=3",
                        "s3|true   # gpus=0 est_min=10 after=s2",
                        "s2|true   # gpus=0 est_min=60 after=s1",
                        "s1|true   # gpus=0 est_min=30 after=t0"],
            "c_cpu": ["t0|sleep 5   # gpus=0 est_min=120"],
        }, "pa")
        # 初始：主机 o1 上 p_fast 预计 16 小时后完、p_done 预计 14 小时后完
        self.hosts.status("o1",
                          plan={"t": now, "lanes": [{"project": "pb", "jobs": [
                              {"name": "p_fast", "t0": now, "t1": now + 16 * 3600},
                              {"name": "p_done", "t0": now, "t1": now + 14 * 3600},
                          ]}]},
                          todo=[{"project": "pb", "jobs": ["p_fast", "p_done"], "deps": {}, "held": None}])
        # 已 stopped 的旧主机 o_old 留着 20 小时后的旧 plan：不应污染有效主机
        self.hosts.status("o_old",
                          plan={"t": now, "lanes": [{"project": "pb", "jobs": [
                              {"name": "p_fast", "t0": now, "t1": now + 20 * 3600},
                          ]}]},
                          todo=[{"project": "pb", "jobs": ["p_fast"], "deps": {}, "held": None}],
                          stopped=True)
        try:
            self.w.tick(qs, True)
            st1 = json.loads(Path(self.w.p.status).read_text())
            w1 = {x["name"]: x for x in st1["waiting"]}
            # 首轮即一致（不缺预计时刻，也不被 o_old 20h 污染；只维护 peer_ends，不再留旧 peer_end 兼容表）
            self.assertFalse(hasattr(self.w, "peer_end"))
            self.assertIn("o1", self.w.peer_ends)
            self.assertNotIn("o_old", self.w.peer_ends)
            self.assertAlmostEqual(w1["w_peer"]["start"], now + 16 * 3600, delta=60)
            self.assertIn("（预计 %s）" % self.m.now_str(w1["w_peer"]["start"])[5:16], w1["w_peer"]["why"])
            # 本机 4 层依赖链（t0 120m → s1 30m → s2 60m → s3）：每层 why 预计时刻与 start 完全一致
            for name in ("s1", "s2", "s3"):
                self.assertIsNotNone(w1[name]["start"])
                self.assertIn("（预计 %s）" % self.m.now_str(w1[name]["start"])[5:16], w1[name]["why"], (name, w1[name]))
            self.assertAlmostEqual(w1["s3"]["start"] - w1["s1"]["start"], 90 * 60, delta=120)

            # 第 2 轮（推进 PEER_EVERY，但仍未到 FORECAST_EVERY）：o1 上 p_fast 提前到 2 小时后、p_done 已跑完
            self.hosts.advance(self.m.PEER_EVERY + 5)
            t2 = time.time()
            self.hosts.status("o1",
                              plan={"t": t2, "lanes": [{"project": "pb", "jobs": [
                                  {"name": "p_fast", "t0": t2, "t1": t2 + 2 * 3600},
                              ]}]},
                              todo=[{"project": "pb", "jobs": ["p_fast"], "deps": {}, "held": None}])
            self.hosts.usage("o1", [{"project": "pb", "name": "p_done", "rc": "0", "t0": t2 - 600, "t1": t2 - 10, "ram_peak": 1.0}])
            self.w.tick(qs, False)
            st2 = json.loads(Path(self.w.p.status).read_text())
            w2 = {x["name"]: x for x in st2["waiting"]}
            # 旧代码：plan_key 漏跨主机结束时刻或同轮 prep 早于 forecast，why 仍写 16h/14h 而 start 是 2h
            self.assertAlmostEqual(w2["w_peer"]["start"], t2 + 2 * 3600, delta=60)
            self.assertIn("（预计 %s）" % self.m.now_str(w2["w_peer"]["start"])[5:16], w2["w_peer"]["why"])
            self.assertNotIn("p_done", w2["w_peer"]["why"])
        finally:
            for j in self.w.running.values():
                try:
                    os.killpg(j["pid"], 9)
                    os.waitpid(j["pid"], 0)
                except OSError:
                    pass

    def blocked(self, qs, now=None):
        """各清单队首的 dep_block：{任务: (状态, 原因) 或 None}。"""
        now = now or time.time()
        self.w.queue_durs(qs)
        self.w.dep_state(qs, now)
        return {r["name"]: self.w.dep_block(r, now) for r in self.w.requests(qs, False)[1]}

    def test_list_state(self):
        # 本机清单的状态（写进状态的 todo）：在跑的排最前、其余按清单顺序，标完的不列；只列写了依赖的；暂停的清单照样列、标 held
        qs = self.hosts.queues({"a": ["a0|true", "a1|true", "a2|true   # after=a9,pb/x afterany=a8"], "b": ["b1|true"]}, "pa")
        for q, f in ((qs[0], "a0.done"), (qs[1], "paused")):
            os.makedirs(q["state"], exist_ok=True)
            Path(q["state"], f).write_text("")
        self.w.running[qs[0]["key"]] = {"key": qs[0]["key"], "kind": "queue", "name": "a2", "project": "pa", "t0": time.time(), "deps": [], "deps_any": []}
        self.w.queue_durs(qs)
        self.w.list_state(qs)
        self.assertEqual(self.w.todo, [{"project": "pa", "root": qs[0]["root"], "queue": "jobs/q.txt", "jobs": ["a2", "a1"], "deps": {}, "gang": {}, "held": None},
                                       {"project": "pa", "root": qs[1]["root"], "queue": "jobs/q.txt", "jobs": ["b1"], "deps": {}, "gang": {}, "held": "paused"}])
        self.assertEqual(self.w.marks, {("pa", "a0"): "done"})
        del self.w.running[qs[0]["key"]]
        self.w.list_state(qs)
        self.assertEqual(self.w.todo[0]["deps"], {"a2": [["pa", "a9"], ["pb", "x"], ["pa", "a8"]]})

    def test_peer_todo(self):
        # 别的主机上被等的任务按那台状态里的 todo 认还会跑：排在时长不明的任务后面、所在清单被挡住的都看得到，
        # 以前跑成功过的（删了 .done 重跑）接着等；那台写状态之后才记下的用量记录说了算
        qs = self.hosts.queues({"b": ["B|true   # gpus=0 after=pb/A"]}, "pa")
        now = time.time()
        self.w.hist = [{"project": "pb", "name": "A", "rc": "0", "t1": now - 86400}]
        self.hosts.status("o", todo=[{"project": "pb", "jobs": ["x1", "A"], "deps": {}, "held": None}])
        self.assertEqual(self.blocked(qs)["B"], ("wait", "等 pb/A 跑完"))
        self.w.hist.append({"project": "pb", "name": "A", "rc": "0", "t1": now + 5})
        self.assertIsNone(self.blocked(qs)["B"])
        self.w.hist.pop()
        self.hosts.status("o", todo=[{"project": "pb", "jobs": ["x1", "A"], "deps": {}, "held": "drain"}])     # 所在主机 drain：写清
        self.assertEqual(self.blocked(qs)["B"], ("wait", "等 pb/A 跑完；pb/A 所在主机 drain 中"))
        self.hosts.status("o", todo=[{"project": "pb", "jobs": ["A"], "deps": {}, "held": None}], age=600)     # 那台 worker 不在（续租重启）：照样等
        self.assertEqual(self.blocked(qs)["B"], ("wait", "等 pb/A 跑完；pb/A 在 o 上，那台 worker 已 10 分钟没更新"))
        self.hosts.status("o", todo=[{"project": "pb", "jobs": ["A"], "deps": {}, "held": None}], age=self.m.DEP_STALE_S + 60)
        self.assertIsNone(self.blocked(qs)["B"])                                                  # 不在太久：退回用量记录（跑成功过）
        self.w.hist = []
        t = time.time()
        self.assertEqual(self.blocked(qs, t)["B"][0], "wait")                                     # 找不到：满 DEP_MISS_S 才报
        self.assertEqual(self.blocked(qs, t + self.m.DEP_MISS_S)["B"][0], "missing")
        self.hosts.status("o", todo=[{"project": "pb", "jobs": ["A"], "deps": {}, "held": None}], stopped=True)   # worker stop 过（归还）：不算
        self.assertEqual(self.blocked(qs, t + self.m.DEP_MISS_S)["B"][0], "missing")

    def test_last_outcome(self):
        # 结果看最后一次：本机清单有这一行的按标记（跑成功过、重跑失败了算失败），清单里没有的看用量记录的最后一次；
        # 几条清单说法不一的看用量记录，没有记录算失败；几秒内就失败、没量到用量的记录也读回来
        qs = self.hosts.queues({"a": ["A|true"], "c": ["C|true"], "c2": ["C|true"],
                                "b": ["B1|true   # after=A", "B2|true   # after=pb/far", "B3|true   # after=C"]}, "pa")
        for q, f in ((qs[0], "A.failed"), (qs[1], "C.done"), (qs[2], "C.failed")):
            os.makedirs(q["state"], exist_ok=True)
            Path(q["state"], f).write_text("")
        self.hosts.usage("o", [{"project": "pa", "name": "A", "rc": "0", "t1": 1, "ram_peak": 1.0}, {"project": "pb", "name": "far", "rc": "0", "t1": 2, "ram_peak": 1.0},
                               {"project": "pb", "name": "far", "rc": "1", "t1": 3, "ram_peak": None}])
        self.w.reload_hist()
        self.assertEqual(len(self.w.hist), 3)
        self.assertEqual(self.m.estimate(self.w.hist, {"project": "pb", "name": "far", "tag": None, "ram": 2.0, "vram": 0.0})["src"], "同名 近 1 次峰值 ×1.1")
        self.w.queue_durs(qs)
        self.w.dep_state(qs, time.time())
        self.assertEqual({k[1]: self.w.dep_idx[k] for k in (("pa", "A"), ("pb", "far"), ("pa", "C"))}, {"A": "failed", "far": "failed", "C": "failed"})
        self.w.hist.append({"project": "pa", "name": "C", "rc": "0", "t1": 4})
        self.w.dep_state(qs, time.time())
        self.assertEqual(self.w.dep_idx[("pa", "C")], "done")

    def test_dep_cycle(self):
        # 清单顺序也算依赖：等排在自己后面的、互相等的（跨项目、跨主机）、等自己的都标 cycle，原因写出这一圈；tick 记 dep 事件
        qs = self.hosts.queues({"a": ["B|true   # gpus=0 after=A", "A|true   # gpus=0"], "c": ["C|true   # gpus=0 after=pb/D"],
                                "s": ["S|true   # gpus=0 after=S"], "e": ["E|true   # gpus=0 after=pb/F"]}, "pa")
        qs += self.hosts.queues({"d": ["D|true   # gpus=0 after=pa/C"]}, "pb")
        self.hosts.status("o", todo=[{"project": "pb", "jobs": ["X", "F"], "deps": {"X": [["pa", "E"]]}, "held": None}])
        blk = self.blocked(qs)
        why = "依赖成环，谁也轮不到：%s。改清单顺序或 after= 后下一轮生效"
        self.assertEqual(blk["B"], ("cycle", why % "B 等 A，A 排在 B 后面"))
        self.assertEqual(blk["C"], ("cycle", why % "C 等 pb/D，pb/D 等 C"))
        self.assertEqual(blk["D"], ("cycle", why % "D 等 pa/C，pa/C 等 D"))
        self.assertEqual(blk["S"], ("cycle", why % "S 等它自己"))
        self.assertEqual(blk["E"], ("cycle", why % "E 等 pb/F，pb/F 排在 pb/X 后面，pb/X 等 E"))
        self.w.tick(qs, True)
        st = json.loads(Path(self.w.p.status).read_text())
        self.assertEqual({w["name"]: w["dep"] for w in st["waiting"]}, {n: "cycle" for n in "BCDSE"})
        self.assertEqual(sorted(e["name"] for e in self.events("dep")), list("BCDES"))
        self.assertEqual({k: v for k, v in st["todo"][0].items() if k not in ("root", "queue")}, {"project": "pa", "jobs": ["B", "A"], "deps": {"B": [["pa", "A"]]}, "gang": {}, "held": None})


    def test_dep_cycle_par_window(self):
        # Codex 审 #159 第三轮：并行清单（par=2）里 a after=y 在前、b 与另一条清单的 y 成组：b 与 a 同在窗口里，不排在 a 后面，不算成环
        qs = self.hosts.queues({"s": ["# labmon: par=2", "a|true   # gpus=0 after=y", "b|true   # gpus=0 gang=g:2"],
                                "u": ["y|true   # gpus=0 gang=g:2"]}, "pa")
        blk = self.blocked(qs)
        self.assertNotEqual((blk.get("a") or [None])[0], "cycle", blk)
        self.assertNotEqual((blk.get("y") or [None])[0], "cycle", blk)
        self.assertEqual(self.w.todo[0].get("par"), 2)                  # 写进状态的 todo：别的主机认依赖图时同样按窗口

    def test_dep_cycle_par_window_deadlock(self):
        # #334：par=3 并行清单窗口内前 3 行全部在等窗口外靠后的上游任务 -> 全部检出 cycle，并给出清晰修正提示；
        # 间接链式依赖窗口外（A after=B, B after=C）同样检出；窗口内另有任务等待他处可解任务时不误报
        qs = self.hosts.queues({
            "p3": [
                "# labmon: par=3",
                "J1|true   # gpus=0 after=U1",
                "J2|true   # gpus=0 after=U1",
                "J3|true   # gpus=0 after=U2",
                "U1|true   # gpus=0",
                "U2|true   # gpus=0",
            ],
            "p2_chain": [
                "# labmon: par=2",
                "A|true   # gpus=0 after=B",
                "B|true   # gpus=0 after=C",
                "C|true   # gpus=0",
            ],
            "p2_ok": [
                "# labmon: par=2",
                "M1|true   # gpus=0 after=M3",
                "M2|true   # gpus=0 after=Y",
                "M3|true   # gpus=0",
            ],
            "helper": [
                "Y|true   # gpus=0",
            ],
        }, "pa")
        blk = self.blocked(qs)
        for name in ("J1", "J2", "J3", "A", "B"):
            self.assertEqual((blk.get(name) or [None])[0], "cycle", blk)
            self.assertIn("窗口内任务均在等窗口外靠后的任务，请将上游行挪到前面", blk[name][1])
        self.assertEqual((blk.get("M1") or [None])[0], "wait", blk)
        self.assertEqual((blk.get("M2") or [None])[0], "wait", blk)
        # tick 写出 waiting[].dep == "cycle" 与 dep 事件
        self.w.tick(qs[:1], True)
        st = json.loads(Path(self.w.p.status).read_text())
        self.assertEqual({w["name"]: w["dep"] for w in st["waiting"]}, {"J1": "cycle", "J2": "cycle", "J3": "cycle"})
        self.assertEqual(sorted(e["name"] for e in self.events("dep")), ["J1", "J2", "J3"])

class CrossHostTest(UnitBase):
    """两台 worker 共享一个 HOME（fixtures.Hosts）：一台 tick 写出的状态与用量记录，另一台按共享盘上的真实路径读；推进时钟看过期。"""

    def waiting(self, w):
        """一台 worker 写出的状态里等待中的任务：{任务: (dep, why)}。"""
        st = json.loads(Path(w.p.status).read_text())
        return {x["name"]: (x.get("dep"), x["why"]) for x in st["waiting"]}

    def test_estimate_queue_history_from_other_host(self):
        # #61：同一条清单的历史记在别的主机的 usage.jsonl 里（load_hist 一起读）：写了提示值的行照样按提示值估，没写的按那台的同队列历史；
        # 别的主机上同 tag 的实测盖过提示值
        now = self.hosts.now()
        self.hosts.usage("o", [usage_row("old", "pa", now - 900, now - 600, root=str(self.d / "s"), tag="sm_train", gpus=["GPU-a"],
                                         ram_peak=1.0, vram_peak=6000.0)])
        q, = self.hosts.queues({"s": ["vit_a|true   # vram=24 ram=12 tag=sm_vit", "plot|true"]}, "pa")
        os.makedirs(q["state"])
        self.w.reload_hist()

        def est(name):
            r = self.w.prep(self.m.queue_req(q, self.m.job_of(name, self.m.job_cmd(q, name))), now, {})
            return r["est"]["vram"], r["est"]["src"], r["est"]["ram"], r["est"]["ram_src"]
        self.assertEqual(est("vit_a"), (24.0, "提示值", 12.0, "提示值"))
        self.assertEqual(est("plot"), (6.45, "同队列 近 1 次峰值 ×1.1", 1.1, "同队列 近 1 次峰值 ×1.1"))
        self.hosts.usage("o", [usage_row("vit_z", "pa", now - 600, now - 300, tag="sm_vit", gpus=["GPU-a"], ram_peak=10.0, vram_peak=16000.0)])
        self.w.reload_hist()
        self.assertEqual(est("vit_a"), (17.19, "同 tag 近 1 次峰值 ×1.1", 11.0, "同 tag 近 1 次峰值 ×1.1"))

    def test_oom_on_other_host_raises_estimate(self):
        # #62：同类在别的主机上 OOM（记在那台的 usage.jsonl）：本机同类按下限估；那台随后跑成功一次（同样记在那台）就回到按实测
        now = self.hosts.now()
        q, = self.hosts.queues({"s": ["vit_a|true   # vram=8 tag=sm_vit"]}, "pa")
        os.makedirs(q["state"])
        self.hosts.usage("o", [usage_row("vit_z", "pa", now - 900, now - 840, tag="sm_vit", rc="1", oom="vram", gpus=["GPU-a"], est={"vram": 8.0, "ram": 0.0})])
        self.w.reload_hist()

        def est():
            r = self.w.prep(self.m.queue_req(q, self.m.job_of("vit_a", self.m.job_cmd(q, "vit_a"))), now, {})
            return r["est"]["vram"], r["est"]["src"]
        self.assertEqual(est(), (16.0, "同 tag 上次 OOM：放行时估 8.0 GiB ×2"))
        self.hosts.usage("o", [usage_row("vit_y", "pa", now - 600, now - 300, tag="sm_vit", gpus=["GPU-a"], ram_peak=2.0, vram_peak=15000.0)])
        self.w.reload_hist()
        self.assertEqual(est(), (16.11, "同 tag 近 1 次峰值 ×1.1"))

    def test_global_pause_reaches_later_host(self):
        # #96：项目级暂停由看板随 sched.json 写给各在用主机：后来加入的 o 拿到同一份就挡住，todo 的 held 写 pause（offers 不当可挪的活）、
        # 等待原因写暂停；t 上撤了（sched.json 不再带）下一轮照常放行。以前逐台下指令，之后加入的主机上没有
        sched = json.dumps({"pause": {"pa": None}})
        Path(self.w.p.sched).write_text(sched)
        o = self.hosts.worker("o")
        Path(o.p.sched).write_text(sched)
        qo = self.hosts.queues({"d": ["D|true   # gpus=0"]}, "pa")
        o.tick(qo, True)
        self.assertEqual(self.waiting(o)["D"][1], "项目 pa 暂停中（暂停 pa，无期限，所有主机）")
        self.assertEqual([ln["held"] for ln in json.loads(Path(o.p.status).read_text())["todo"] if ln["root"]], ["pause"])
        Path(o.p.sched).write_text("{}")
        o.tick(qo, False)
        self.assertNotIn("D", self.waiting(o))

    def test_dep_cycle_across_workers(self):
        # t 上 pa/C 等 pb/D，o 上 pb/D 等 pa/C：各自 tick，读到对方写的 todo 后两边都标成环；
        # o 不再更新（续租重启）时 t 照样认它的 todo，过了 DEP_STALE_S 才不认，C 改报找不到
        o = self.hosts.worker("o")
        qt = self.hosts.queues({"c": ["C|true   # gpus=0 after=pb/D"]}, "pa")
        qo = self.hosts.queues({"d": ["D|true   # gpus=0 after=pa/C"]}, "pb")
        self.w.tick(qt, True)                                           # t 先写：这时还没有 o 的状态，D 还没见到，DEP_MISS_S 内先当在等（#56）
        self.assertEqual(self.waiting(self.w)["C"], ("wait", "等 pb/D（%s）" % self.m.MISS_NOTE))
        o.tick(qo, True)
        why = "依赖成环，谁也轮不到：%s。改清单顺序或 after= 后下一轮生效"
        self.assertEqual(self.waiting(o)["D"], ("cycle", why % "D 等 pa/C，pa/C 等 D"))
        self.hosts.advance(self.m.PEER_EVERY)                           # 到点重读别的主机
        self.w.tick(qt, False)
        self.assertEqual(self.waiting(self.w)["C"], ("cycle", why % "C 等 pb/D，pb/D 等 C"))
        self.hosts.advance(self.m.STATUS_STALE_S + 60)                  # o 不更新了：todo 照样算
        self.w.tick(qt, False)
        self.assertEqual(self.waiting(self.w)["C"][0], "cycle")
        self.hosts.advance(self.m.DEP_STALE_S)                          # 不在太久：不再认它的 todo，也没有用量记录
        self.w.tick(qt, False)
        self.assertEqual(self.waiting(self.w)["C"][0], "wait")          # 从这时起算找不到，满 DEP_MISS_S 才报
        self.hosts.advance(self.m.DEP_MISS_S)
        self.w.tick(qt, False)
        self.assertEqual(self.waiting(self.w)["C"][0], "missing")
        self.assertEqual([e["name"] for e in self.events("dep")], ["C", "C"])     # 成环、找不到：原因的类别变了才记，时限内的在等不记 dep

    def test_dep_released_by_other_worker(self):
        # o 上 pb/A 所在清单暂停：t 上等它的 B 不放行，原因写明；o 恢复后跑完 A（.done 与 o 的用量记录），t 下一轮放行 B
        o = self.hosts.worker("o")
        qt = self.hosts.queues({"b": ["B|sleep 30   # gpus=0 after=pb/A"]}, "pa")
        qa, = self.hosts.queues({"a": ["A|true   # gpus=0 est_min=1"]}, "pb")
        os.makedirs(qa["state"])
        Path(qa["state"], "paused").write_text("")
        try:
            o.tick([qa], True)
            self.w.tick(qt, True)
            self.assertEqual(self.waiting(self.w)["B"], ("wait", "等 pb/A 跑完；pb/A 所在清单暂停中"))
            os.remove(Path(qa["state"], "paused"))
            o.tick([qa], False)
            j, t = next(iter(o.running.values())), time.time()
            while o.alive_job(j) and time.time() - t < 10:
                time.sleep(0.1)
            o.tick([qa], False)                                         # 收尾：A.done，用量记录写进 o 的 usage.jsonl
            self.assertTrue(Path(qa["state"], "A.done").exists())
            self.hosts.advance(self.m.PEER_EVERY)
            self.w.tick(qt, False)
            self.assertEqual({j["name"] for j in self.w.running.values()}, {"B"})
        finally:
            for w in (o, self.w):
                for j in w.running.values():
                    os.killpg(j["pid"], 9)


    def test_dep_on_job_just_started_elsewhere(self):
        # Issue #56：两边清单同时加行，o 先认出自己清单里的 A 并开跑、写进状态的 todo；t 隔几十秒才认出等 A 的 B，
        # 这时 t 读别的主机状态的缓存（peers，PEER_EVERY 秒一次）还是 A 加进来之前的：B 不该报找不到
        o = self.hosts.worker("o")
        qa, = self.hosts.queues({"a": ["# 还没有任务"]}, "pa")
        qz, = self.hosts.queues({"z": ["# 还没有任务"]}, "pa")
        try:
            o.tick([qa], True)
            self.w.tick([qz], True)                                     # t 读了一次 o 的状态：这时 o 还没有 A
            self.hosts.advance(5)
            Path(qa["jobs_path"]).write_text("A|sleep 60   # gpus=0 est_min=30\n")
            qb, = self.hosts.queues({"b": ["B|true   # gpus=0 after=A"]}, "pa")
            o.tick([qa], False)                                         # o 认出 A、开跑，状态的 todo 里有它
            self.assertEqual({j["name"] for j in o.running.values()}, {"A"})
            self.hosts.advance(25)                                      # 没到 PEER_EVERY
            self.w.tick([qz, qb], False)
            self.assertEqual(self.waiting(self.w)["B"][0], "wait")
            self.assertEqual(self.events("dep"), [])
            self.hosts.advance(self.m.PEER_EVERY)                       # 重读后认出 A 在 o 上跑着
            self.w.tick([qz, qb], False)
            self.assertTrue(self.waiting(self.w)["B"][1].startswith("等 A 跑完（预计 "), self.waiting(self.w)["B"][1])
            self.assertEqual(self.w.dep_miss, {})
        finally:
            for j in o.running.values():
                os.killpg(j["pid"], 9)

    def test_dep_seen_before_other_host_reads_its_list(self):
        # 反过来的顺序（#56）：t 先认出等 A 的 B，o 还没认出自己清单里新加的 A：时限内照“依赖没满足”挡着（不排位、不算等待），
        # 不记 dep 事件；o 认出后 t 到点重读就改成等 A 跑完
        o = self.hosts.worker("o")
        qa, = self.hosts.queues({"a": ["# 还没有任务"]}, "pa")
        o.tick([qa], True)
        qb, = self.hosts.queues({"b": ["B|true   # gpus=0 after=A"]}, "pa")
        self.w.tick([qb], True)
        st = json.loads(Path(self.w.p.status).read_text())
        w, = st["waiting"]
        self.assertEqual((w["dep"], w["pos"], w["why"]), ("wait", None, "等 A（%s）" % self.m.MISS_NOTE))
        self.assertEqual(self.w.running, {})
        self.assertEqual(self.events("dep"), [])
        Path(qa["jobs_path"]).write_text("A|true   # gpus=1 est_min=30\n")     # 要卡、o 没卡：在排
        self.hosts.advance(5)
        o.tick([qa], False)
        self.hosts.advance(self.m.PEER_EVERY)
        self.w.tick([qb], False)
        self.assertEqual(self.waiting(self.w)["B"], ("wait", "等 A 跑完"))
        self.hosts.advance(self.m.DEP_MISS_S)                           # 之前的找不到不再算：不会到点报 missing
        self.w.tick([qb], False)
        self.assertEqual(self.waiting(self.w)["B"][0], "wait")
        self.assertEqual(self.events("dep"), [])

    def test_dep_missing_reported_after_grace(self):
        # 名字真写错：满 DEP_MISS_S 才报找不到（状态 dep 为 missing、记 dep 事件，看板据此告警）；
        # 起算时刻写进状态的 dep_miss，worker 重启接管时从上一份状态找回（状态没过期才认），不从头再等
        qb, = self.hosts.queues({"b": ["B|true   # gpus=0 after=nope"]}, "pa")
        t0 = self.hosts.now()
        self.w.tick([qb], True)
        self.assertEqual(self.waiting(self.w)["B"], ("wait", "等 nope（%s）" % self.m.MISS_NOTE))
        (p, n, t), = json.loads(Path(self.w.p.status).read_text())["dep_miss"]
        self.assertEqual((p, n), ("pa", "nope"))
        self.assertTrue(t0 - 1 <= t <= self.hosts.now())                 # tick 里取的时刻，往下取整
        self.hosts.advance(self.m.DEP_MISS_S - 1)
        self.w.tick([qb], False)
        self.assertEqual(self.waiting(self.w)["B"][0], "wait")
        self.assertEqual(self.events("dep"), [])
        w2 = self.hosts.worker("t")                                     # 重启接管：起算时刻沿用
        self.assertEqual(w2.dep_miss, {("pa", "nope"): t})
        self.hosts.advance(1)
        w2.tick([qb], True)
        self.assertEqual(self.waiting(w2)["B"], ("missing", "找不到等的 nope（任务名写错了，或它所在的清单没登记）：改对 after= 后下一轮生效"))
        self.assertEqual([e["name"] for e in self.events("dep")], ["B"])
        self.hosts.advance(self.m.STATUS_STALE_S + 1)                   # 停了太久才重启：从头计时
        self.assertEqual(self.hosts.worker("t").dep_miss, {})
        Path(qb["jobs_path"]).write_text("B|true   # gpus=0\n")          # 删掉 after=：不再记
        w2.tick([qb], False)
        self.assertEqual(json.loads(Path(w2.p.status).read_text())["dep_miss"], [])

    def test_host_pause_records_who_and_expect_by(self):
        # #27：只给某几台的暂停记谁下的（--by），各台各记各的；--expect-by 在 overrides.json 的锁里核：
        # 这台已有同目标的暂停是别人下的或没记是谁的不改、退出码 2；once 不算、也不被替掉。挡不挡照旧，状态带出 by
        self.hosts.worker("o")

        def ovr(*args):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                return self.m.main(["override", *args])

        def on(host):
            return [(o["kind"], o["target"], o.get("by"), bool(o.get("once"))) for o in json.loads((self.hosts.home / "hosts" / host / "overrides.json").read_text())]
        self.assertEqual(ovr("add", "pause", "pa", "--host", "o", "--by", "boss"), 0)                        # 管理员在 o 上下的
        self.assertEqual(ovr("add", "pause", "pa", "--host", "t", "--by", "amy", "--expect-by", "amy"), 0)  # t 上没有：普通用户能下
        self.assertEqual(ovr("add", "pause", "pa", "--host", "o", "--by", "amy", "--expect-by", "amy"), 2)  # 不能重下成自己的
        self.assertEqual(ovr("rm", "pause", "pa", "--host", "o", "--expect-by", "AMY"), 2)                  # 也撤不掉
        self.assertEqual((on("o"), on("t")), ([("pause", "pa", "boss", False)], [("pause", "pa", "amy", False)]))
        self.assertEqual(ovr("add", "pause", "pa", "--host", "o", "--now", "--once"), 0)                    # 只停一次不替掉、不核
        self.assertEqual(ovr("add", "pause", "pa", "--host", "t", "--until", str(self.hosts.now() + 600), "--by", "amy", "--expect-by", "Amy"), 0)  # 自己的能改（不分大小写）
        self.assertEqual(ovr("rm", "pause", "pa", "--host", "t", "--expect-by", "amy"), 0)
        self.assertEqual((on("o"), on("t")), ([("pause", "pa", "boss", False), ("pause", "pa", None, True)], []))
        (self.hosts.home / "hosts" / "o" / "overrides.json").write_text(json.dumps([{"kind": "pause", "target": "pa", "until": None, "t": 1}]))
        self.assertEqual(ovr("rm", "pause", "pa", "--host", "o", "--expect-by", "amy"), 2)                  # 没记是谁的：当管理员下的
        self.assertEqual(ovr("rm", "pause", "pa", "--host", "o"), 0)                                        # 不核（管理员）照撤
        self.assertEqual(ovr("add", "pause", "pa", "--host", "o", "--by", "boss"), 0)
        w = self.hosts.ws["o"]
        w.ovr = w.load_overrides()
        self.assertEqual([(o["target"], o.get("by")) for o in w.ovr], [("pa", "boss")])
        self.assertEqual(w.override_hit({"project": "pa", "name": "a"})[0], "pause")                        # by 不影响挡不挡


class PoolListTest(UnitBase):
    """交给算力池的清单（#24）：worker add --host pool 登记在共享盘 HOME/hosts/pool/queues/（池没有 worker、没有状态）；
    收的清单有限制，停法缺省 term；别处 after= 等池里的行算还会跑，不报找不到。"""

    def setUp(self):
        super().setUp()
        self.q, = self.hosts.queues({"p": ["A|true   # gpus=1", "A2|true   # gpus=1"]}, "pa")
        os.makedirs(self.q["state"])

    def add(self, *extra, jobs="jobs/q.txt"):
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", out):
            rc = self.m.main(["add", self.q["root"], jobs, "--host", "pool", "--project", "pa", *extra])
        return rc, out.getvalue()

    def regs(self):
        return [json.loads(f.read_text()) for f in (self.hosts.home / "hosts" / "pool" / "queues").glob("*.json")]

    def test_add_pool_keeps_stop_and_allows_boundary_hold(self):
        # #87、#212：共有型算力池不再强改 --stop term，允许默认 boundary 与占位任务 hold_*
        rc, out = self.add()
        self.assertEqual(rc, 0, out)
        reg, = self.regs()
        self.assertEqual((reg["project"], reg.get("stop")), ("pa", None))
        self.assertIsNone(reg.get("gpus"))
        rc, out = self.add("--stop", "boundary")
        self.assertEqual(rc, 0, out)
        Path(self.q["jobs_path"]).write_text("hold_wait|sleep 1\n")
        rc, out = self.add()
        self.assertEqual(rc, 0, out)

    def test_add_pool_refuses(self):
        # #212：共有型算力池仍拒绝 --gpus 与成组起跑 gang=
        rc, out = self.add("--gpus", "0")
        self.assertEqual(rc, 2)
        self.assertIn("--gpus", out)
        Path(self.q["jobs_path"]).write_text("A|true   # gpus=1 gang=g:2\nB|true   # gpus=1 gang=g:2\n")
        rc, out = self.add()
        self.assertEqual(rc, 2)
        self.assertIn("成组", out)
        self.assertEqual(self.regs(), [])

    def test_after_pool_row_waits_not_missing(self):
        # t 上的 B 等池里的 A：池目录里登记着、A 还没跑，算还会跑；满 DEP_MISS_S 也不报找不到，原因写在池里等
        rc, out = self.add()
        self.assertEqual(rc, 0, out)
        qb, = self.hosts.queues({"b": ["B|true   # gpus=0 after=A"]}, "pa")
        self.w.tick([qb], True)
        st = json.loads(Path(self.w.p.status).read_text())
        (x,) = [x for x in st["waiting"] if x["name"] == "B"]
        self.assertIn("在算力池里等着放到某台", x["why"])
        self.hosts.advance(self.m.DEP_MISS_S + 1)
        self.w.peer_t = 0
        self.w.tick([qb], False)
        st = json.loads(Path(self.w.p.status).read_text())
        (x,) = [x for x in st["waiting"] if x["name"] == "B"]
        self.assertNotEqual(x.get("dep"), "missing")
        self.assertEqual(self.events("dep"), [])
        self.assertEqual(self.w.running, {})


    def test_pool_heads_dep(self):
        # #25：worker 状态的 pool_heads 给看板池清单的队首、还剩几行、依赖满足没有（按这台的 dep_state：别的主机还在跑的算 wait）、暂停；
        # 跑完的不列（旧代码状态里没有 pool_heads）
        Path(self.q["jobs_path"]).write_text("A|true   # gpus=1 after=X\nA2|true   # gpus=1\n")
        rc, out = self.add()
        self.assertEqual(rc, 0, out)
        qx, = self.hosts.queues({"x": ["X|true   # gpus=0"]}, "pa")
        self.hosts.status("o", running=[running_job("X", "pa", root=qx["root"])],
                          todo=[{"project": "pa", "root": qx["root"], "queue": "jobs/q.txt", "jobs": ["X"], "deps": {}, "held": None}])
        self.w.tick([], True)
        st = json.loads(Path(self.w.p.status).read_text())
        k = "pool|%s|jobs/q.txt" % os.path.normpath(self.q["root"])
        h = st["pool_heads"][k]
        self.assertEqual((h["head"], h["n"], h["held"]), ("A", 2, None))
        self.assertEqual(h["dep"][0], "wait")
        Path(self.q["state"], "A.done").write_text("")
        self.w.peer_t = 0
        self.w.tick([], False)
        h = json.loads(Path(self.w.p.status).read_text())["pool_heads"][k]
        self.assertEqual((h["head"], h["n"], h["dep"]), ("A2", 1, None))
        Path(self.q["state"], "A2.done").write_text("")
        self.w.peer_t = 0
        self.w.tick([], False)
        h = json.loads(Path(self.w.p.status).read_text())["pool_heads"][k]      # 都跑完了照样列（#86）：head 为 null
        self.assertEqual((h["head"], h["n"], h["dep"]), (None, 0, None))


    def test_pool_heads_par_window(self):
        # Codex 审 #159 第四轮：池里的并行清单（par=2）A after=B 在前、B 独立：队首取窗口里依赖满足的 B，不把 A 判成 B 排在它后面的环、挡住整条
        Path(self.q["jobs_path"]).write_text("# labmon: par=2\nA|true   # gpus=1 after=B\nB|true   # gpus=1\n")
        rc, out = self.add()
        self.assertEqual(rc, 0, out)
        self.w.tick([], True)
        k = "pool|%s|jobs/q.txt" % os.path.normpath(self.q["root"])
        h = json.loads(Path(self.w.p.status).read_text())["pool_heads"][k]
        self.assertEqual((h["head"], h["n"], h["dep"]), ("B", 2, None))

    def test_pool_todo_multi_pool_readd_wakes_sleeping(self):
        # Codex P2：同 worker_home 下存在多个池目录时，各池目录登记缓存相互独立；
        # 池清单跑空满 2 天进入 sleeping 后，删除 .done 并重新 worker add 必须触发 changed=True 立即唤醒，不被另一池目录清空缓存。
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", out):
            rc = self.m.main(["add", self.q["root"], "jobs/q.txt", "--host", "pool:a100", "--project", "pa"])
        self.assertEqual(rc, 0, out.getvalue())
        # 同时存在第二个合法池目录（哪怕空着，rtx4090 排在 a100 之后）
        (self.hosts.home / "hosts" / "pool:rtx4090" / "queues").mkdir(parents=True, exist_ok=True)
        for name in ("A", "A2"):
            Path(self.q["state"], f"{name}.done").write_text("")
        self.w.peer_t = 0
        self.w.tick([], True)
        self.hosts.advance(self.m.IDLE_REG_S + 10)
        self.w.peer_t = 0
        self.w.tick([], False)
        k = "pool:a100|%s|jobs/q.txt" % os.path.normpath(self.q["root"])
        st = json.loads(Path(self.w.p.status).read_text())
        self.assertTrue(st["pool_heads"][k].get("sleeping"), st["pool_heads"])
        # 删除 .done 并重新 worker add（不改清单文件），应立刻唤醒
        Path(self.q["state"], "A.done").unlink()
        self.hosts.advance(2)
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", out):
            rc = self.m.main(["add", self.q["root"], "jobs/q.txt", "--host", "pool:a100", "--project", "pa"])
        self.assertEqual(rc, 0, out.getvalue())
        self.w.peer_t = 0
        self.w.tick([], False)
        h = json.loads(Path(self.w.p.status).read_text())["pool_heads"][k]
        self.assertFalse(h.get("sleeping"), h)
        self.assertEqual((h["head"], h["n"]), ("A", 1))

    def test_fit_list_read_failure_returns_error(self):
        # Codex P2：清单文件存在但读取失败（_jobs_ok=False）时，fit --list --json 返回非 0 错误，绝不返回退出码 0 + head=null 误判为已完成。
        self.w.tick([], True)
        cmod = self.m.fit_list.__globals__["_C"]
        orig_read = cmod.read

        def fail_jobs(path, default=""):
            if os.path.normpath(str(path)) == os.path.normpath(str(self.q["jobs_path"])):
                return None
            return orig_read(path, default)

        out = io.StringIO()
        with mock.patch.object(cmod, "read", side_effect=fail_jobs), \
                mock.patch("sys.stdout", out), mock.patch("sys.stderr", out):
            rc = self.m.fit_list(self.w.p, self.q["root"], "jobs/q.txt", "pa", [self.w.host], as_json=True)
        self.assertEqual(rc, 2, out.getvalue())
        self.assertNotIn('"head": null', out.getvalue())

class SelfPoolTest(UnitBase):
    """入池的自用主机（#79）：看板把池清单放到这台时 worker add --pool，登记里记 pool；它与主人自己的清单在同一台按人的份额排（不另设优先），
    状态的 queues、todo 带 pool，offers 不叫会话挪它（落点由看板定）。"""

    def add(self, q, *extra):
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", out):
            rc = self.m.main(["add", q["root"], "jobs/q.txt", "--host", "t", "--project", q["project"], *extra])
        return rc, out.getvalue()

    def test_pool_flag_and_person_order(self):
        own, pooled = self.hosts.queues({n: [n + "1|sleep 5   # vram=30 est_min=10"] for n in "ac"})
        for q in (own, pooled):
            os.makedirs(q["state"])
        self.assertEqual(self.add(own)[0], 0)
        rc, out = self.add(pooled, "--pool")
        self.assertEqual(rc, 0, out)
        regs = {json.loads(f.read_text())["project"]: json.loads(f.read_text()) for f in (self.hosts.home / "hosts" / "t" / "queues").glob("*.json")}
        self.assertEqual((regs["a"].get("pool"), regs["c"].get("pool")), (None, "pool"))
        # 主人 amy 的 a 与池里 bob 的 c 同在 t、卡上一次只放得下一个：amy 在别的主机上正用着卡，按人比先放 bob 的池清单
        now = time.time()
        self.hosts.status("o", share={"run": [["b", 1.0, now - 3600, now + 3600]]})
        Path(self.w.p.sched).write_text(json.dumps({"owner": {"a": "k-amy", "b": "k-amy", "c": "k-bob"}}))
        os.environ["LABMON_GPUS"] = "GPU-aaa:40000:40000"
        try:
            qs = self.w.registry()
            self.assertEqual({q["project"]: q["pool"] for q in qs}, {"a": None, "c": "pool"})
            self.w.tick(qs, True)
            st = json.loads(Path(self.w.p.status).read_text())
            self.assertEqual([j["name"] for j in st["running"]], ["c1"])
            self.assertEqual(st["waiting"][0]["name"], "a1")
            self.assertEqual({q["project"]: q.get("pool") for q in st["queues"]}, {"a": None, "c": "pool"})
            self.assertEqual({ln["project"]: ln.get("pool") for ln in st["todo"]}, {"a": None, "c": "pool"})
            lanes = self.w.proj_lanes("t", st["todo"], st["plan"], {})
            self.assertEqual([x["project"] for x in lanes], ["a"])            # 池放的不进挪法建议
        finally:
            os.environ.pop("LABMON_GPUS")
            for j in self.w.running.values():
                os.killpg(j["pid"], 9)


class RegDupTest(UnitBase):
    """同一条清单登记在两台（#88）：借来的主机还了再借回、自用主机恢复时，旧登记还在那台。两台共享 HOME（fixtures.Hosts）；
    o 的状态是假的（hosts.status），它容器里的任务 PID 在 t 这边看不到（dead_pid）。回来那台不能把 o 手上的任务当中断、删 current、重跑。"""

    def setUp(self):
        super().setUp()
        self.q, = self.hosts.queues({"s": ["j1|sleep 30   # gpus=0", "j2|sleep 30   # gpus=0"]}, "pa")
        os.makedirs(self.q["state"])
        self.fo, self.ft = self.hosts.register("o", "s", "pa"), self.hosts.register("t", "s", "pa")
        self.newer(self.ft)                       # t 的登记更晚：o 在用时 t 照样跑这条（registry 认更晚的那份，#95）

    def newer(self, f, s=10):
        st = os.stat(f)
        os.utime(f, (st.st_atime, st.st_mtime + s))

    def add(self, host, *extra):
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", out):
            rc = self.m.main(["add", self.q["root"], "jobs/q.txt", "--host", host, "--project", "pa", *extra])
        return rc, out.getvalue()

    # ---- 搬登记（#95）----
    def test_add_moves_registration(self):
        # worker add 把别的主机（含已归还的，那边删不掉）上同一条清单的登记搬过来，两边各记一条事件；o 正在跑的跑完后 t 接着跑
        self.ft.unlink()
        self.o_runs(who="o")
        rc, out = self.add("t")
        self.assertEqual(rc, 0, out)
        self.assertIn("从主机 o 搬过来，那边不再跑它；主机 o 上正在跑的 j1 跑完后这台接着跑", out)
        self.assertFalse(self.fo.exists())
        self.assertEqual(len(list((self.hosts.home / "hosts" / "t" / "queues").glob("*.json"))), 1)
        o_ev = [json.loads(l) for l in (self.hosts.home / "hosts" / "o" / "events.jsonl").read_text().splitlines()]
        self.assertEqual([e["msg"] for e in o_ev], ["登记搬到主机 t：%s/jobs/q.txt，这台不再跑它" % self.q["root"]])
        self.assertEqual([e["msg"] for e in self.events("worker")], ["登记从主机 o 搬来：%s/jobs/q.txt" % self.q["root"]])
        self.w.tick(self.w.registry(), True)       # 搬来后 o 手上的 j1 还没跑完：t 等它，不重跑
        self.assertEqual(self.w.running, {})
        self.assertEqual(self.events("interrupt"), [])

    def test_moved_lane_running_cell_stays_on_old_host(self):
        # #100：搬登记时 o 正在跑队首 j1。车道跟着登记到 t，但 j1 仍在 o 上跑：t 上的探针读到 current 里放行的是 o，
        # 项目快照里 j1 带 host=o（页面画到 o、标「在 o 上跑完」），wait --job 也照它说在 o 上跑；排队的 j2 不带
        from labmon import collect as C
        from labmon import waits as WT
        from labmon.config import load
        self.ft.unlink()
        self.o_runs(who="o")
        self.assertEqual(self.add("t")[0], 0)
        out = self.d / "out"
        mt = self.d / "monitor.toml"
        mt.write_text(f'''id = "pa"
out_dir = "{out}"
[[hosts]]
id = "t"
[[hosts]]
id = "o"
[[queues]]
id = "s"
host = "t"
root = "{self.q["root"]}"
jobs = "jobs/q.txt"
''')
        raw = P.queue_gpu_queue({"root": self.q["root"], "jobs": "jobs/q.txt", "me": "t"})
        self.assertEqual(raw["current"][0]["host"], "o")
        now = time.time()
        with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(self.d / "none.toml"), "LABMON_STATE": str(self.d / "state")}):
            snap = C.build(load(mt), {"t": ({"t": now, "queues": {"s": raw}}, None), "o": ({"t": now}, None)}, out)
        js = {j["id"]: j for j in snap["jobs"]}
        self.assertEqual((js["j1"]["status"], js["j1"].get("host")), ("running", "o"))
        self.assertNotIn("host", js["j2"])
        self.assertEqual(next(ln for ln in snap["lanes"] if ln["id"] == "s")["host"], "t")
        st = WT.job_state(snap, "j1", [])
        self.assertEqual(st["st"], "running")
        self.assertTrue(st["text"].startswith("在 o 上跑"), st["text"])

    def test_add_expect_from_requires_source(self):
        # 算力池搬清单（#25）带 --expect-from 原来那台：在登记锁里核对那台还登记着它；会话已撤回、已搬走的不再重新登记（Codex 审查 #75）
        self.ft.unlink()
        self.fo.unlink()
        rc, out = self.add("t", "--expect-from", "o")
        self.assertEqual(rc, 2, out)
        self.assertIn("已不在 o 上", out)
        self.assertEqual(list((self.hosts.home / "hosts" / "t" / "queues").glob("*.json")), [])
        self.fo = self.hosts.register("o", "s", "pa")
        rc, out = self.add("t", "--expect-from", "o")
        self.assertEqual(rc, 0, out)
        self.assertFalse(self.fo.exists())

    def test_guarded_add_and_rm_reject_stale_project(self):
        # 看板采到的主人已过期时，worker 在登记锁内按当前文件核对。
        reg = json.loads(self.fo.read_text())
        self.fo.write_text(json.dumps({**reg, "project": "pb"}))
        self.ft.unlink()
        rc, out = self.add("t", "--expect-project", "pa")
        self.assertEqual(rc, 2, out)
        self.assertIn("登记归属已变", out)
        self.assertFalse(self.ft.exists())
        alias = self.hosts.home / "alias"
        alias.symlink_to(self.q["root"], target_is_directory=True)
        with contextlib.redirect_stderr(io.StringIO()) as err:
            rc = self.m.main(["add", str(alias), "jobs/q.txt", "--host", "t", "--project", "pa", "--expect-project", "pa"])
        self.assertEqual(rc, 2, err.getvalue())
        self.assertIn("登记归属已变", err.getvalue())
        with contextlib.redirect_stderr(io.StringIO()) as err:
            rc = self.m.main(["rm", self.q["root"], "jobs/q.txt", "--host", "o", "--expect-project", "pa"])
        self.assertEqual(rc, 2, err.getvalue())
        self.assertTrue(self.fo.exists())
        with contextlib.redirect_stdout(io.StringIO()):
            rc = self.m.main(["rm", self.q["root"], "jobs/q.txt", "--host", "o", "--expect-project", "pb"])
        self.assertEqual(rc, 0)
        self.assertFalse(self.fo.exists())

    def test_concurrent_add_keeps_later(self):
        # 两个会话同时登记到两台：o 的那份比这次晚，这次让给它（删掉刚写的、退出码 2），不会互相删光
        self.ft.unlink()
        self.newer(self.fo, 100)
        rc, out = self.add("t")
        self.assertEqual(rc, 2)
        self.assertIn("主机 o 上刚登记了这条清单（比这次晚），以那边为准，没有登记到 t", out)
        self.assertTrue(self.fo.exists())
        self.assertEqual(list((self.hosts.home / "hosts" / "t" / "queues").glob("*.json")), [])

    def test_concurrent_add_interleaved_keeps_one(self):
        # Codex 审查 #120：t 上的 add 已判定 o 的登记较旧、还没删时，o 上的 add 插进来（写了更晚的 o、删了 t 的）；
        # 没有锁时 t 接着按过期的比较删掉 o 的新登记，两台都没了。现在整段在共享盘的一把锁里：o 的 add 等 t 做完再比，最后只留 o 的
        import threading
        self.ft.unlink()
        real, th = self.m.read_current, []

        def hook(st):
            if not th:                               # t 的 add 比完、删之前：o 上的 add 插进来（另一个会话，用线程模拟）
                os.utime(next((self.hosts.home / "hosts" / "t" / "queues").glob("*.json")), (time.time() - 5, time.time() - 5))
                th.append(threading.Thread(target=self.m.main, args=(["add", self.q["root"], "jobs/q.txt", "--host", "o", "--project", "pa"],)))
                th[0].start()
                th[0].join(1)
            return real(st)
        with mock.patch.object(self.m, "read_current", hook):
            rc, out = self.add("t")
        th[0].join(10)
        self.assertEqual(rc, 0, out)
        left = {h: [f.name for f in (self.hosts.home / "hosts" / h / "queues").glob("*.json")] for h in ("o", "t")}
        self.assertEqual(sum(len(v) for v in left.values()), 1, left)
        self.assertEqual(left["t"], [], left)

    def test_move_during_launch_not_run_twice(self):
        # Codex 审查 #120：t 正在开跑 j1（核过登记、还没写 current）时，另一个会话把登记搬到 o、o 的 worker 接着 tick：
        # 没有锁时 o 看不到 current 就也放了 j1，两台同跑、t 再覆盖 current。现在 t 核归属到写 current 在登记归属的锁里，
        # 搬登记等 t 写完 current 才做，o 据此等 t 跑完
        import threading
        o, th = self.hosts.worker("o"), []
        self.fo.unlink()
        self.newer(self.ft, -60)                     # t 的登记早于这次搬：搬得动
        real, rc = self.w.qlog, []

        def other():
            rc.append(self.add("o")[0])
            o.tick(o.registry(), True)

        def hook(q, msg):
            if not th:                               # t 第一次放这条清单（“队列启动”）：核过归属、还没起进程
                th.append(threading.Thread(target=other))
                th[0].start()
                th[0].join(1)
            return real(q, msg)
        try:
            with mock.patch.object(self.w, "qlog", hook):
                self.w.tick(self.w.registry(), True)
            th[0].join(10)
            runs = {"t": [j["name"] for j in self.w.running.values()], "o": [j["name"] for j in o.running.values()]}
            self.assertEqual(rc, [0])
            self.assertEqual(runs, {"t": ["j1"], "o": []})
            self.assertEqual(self.m.read_current(self.q["state"])[0][3], "t")
        finally:
            for j in o.running.values():
                os.killpg(j["pid"], 9)

    def test_probe_trusts_current_from_other_host(self):
        # 清单刚搬到 t、o 还在跑 j1（current 写着 o）：t 上的探针不按 t 的 PID 判（那是 o 容器里的），按在跑算，进度照样读；
        # 放行的就是这台、PID 不在，照旧算没在跑；已归还的代读（readonly）不查
        pid = dead_pid()
        start = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.hosts.now() - 60))
        Path(self.q["state"], "current").write_text(f"j1 {pid} {start} o")
        q = {"root": self.q["root"], "jobs": "jobs/q.txt"}
        self.assertTrue(P.queue_gpu_queue(dict(q, me="t"))["current"][0]["alive"])
        self.assertFalse(P.queue_gpu_queue(dict(q, me="o"))["current"][0]["alive"])
        self.assertFalse(P.queue_gpu_queue(dict(q, me="t", readonly=True))["current"][0]["alive"])

    def test_worker_view_par_bad_dep(self):
        # 并行清单（#147）：窗口里第一行照常等资源、第二行的依赖等不来：车道报那一行（dep: 告警），按行记进 bad；cpu 取最久的
        root = self.q["root"]
        st = {"t": time.time(), "queues": [{"root": root, "jobs": "jobs/q.txt", "par": 2}],
              "waiting": [{"root": root, "queue": "jobs/q.txt", "name": "a", "why": "没有可用显存", "dep": None, "cpu_wait": 700},
                          {"root": root, "queue": "jobs/q.txt", "name": "b", "why": "等的 x 跑失败了", "dep": "failed"}]}
        f = Path(self.hosts.d, "st.json")
        f.write_text(json.dumps(st))
        v = P.worker_view(str(f), 180)[os.path.normpath(os.path.join(root, "jobs/q.txt"))]
        self.assertEqual((v["head"], v["dep"], v["wait"], v["bad"], v["cpu"]), ("b", "failed", "等的 x 跑失败了", {"b": "等的 x 跑失败了"}, 700))

    def test_probe_reads_each_current_line(self):
        # 并行清单（#147）：current 一行一个在跑的，探针逐行读出、各自判 PID 与进度
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            start = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.hosts.now() - 60))
            Path(self.q["state"], "current").write_text(f"j1 {p.pid} {start} t\nj2 {dead_pid()} {start} t\n\n")
            os.makedirs(Path(self.q["root"], "logs"), exist_ok=True)
            cur = P.queue_gpu_queue({"root": self.q["root"], "jobs": "jobs/q.txt", "logs": "logs", "me": "t"})["current"]
            self.assertEqual([(c["name"], c["alive"]) for c in cur], [("j1", True), ("j2", False)])
        finally:
            p.kill()
            p.wait()

    def test_add_refuses_state_dir_used_on_other_host(self):
        # 别的主机上另一条清单用着同一个状态目录：同样不让登记（共享盘上 current、完成标记会互相覆盖）
        Path(self.q["root"], "jobs", "b.txt").write_text("x|true\n")
        self.hosts.register("o", "s", "pa").write_text(json.dumps({"root": self.q["root"], "jobs": "jobs/b.txt", "project": "pa"}))
        self.ft.unlink()
        rc, out = self.add("t")
        self.assertEqual(rc, 2)
        self.assertIn("已被主机 o 上登记的 %s/jobs/b.txt 用着" % self.q["root"], out)

    def test_older_registration_yields_while_newer_host_in_use(self):
        # o 的登记更晚、o 在用：t 不碰这条清单（不交给 tick，记一次事件）；o worker stop 后 t 接着跑，再记一次
        self.newer(self.fo, 100)
        self.hosts.status("o")
        self.assertEqual(self.w.registry(), [])
        self.assertEqual(self.w.registry(), [])
        ev = [e["msg"] for e in self.events("worker")]
        self.assertEqual(len(ev), 1)
        self.assertIn("也登记在主机 o、那边登记得更晚", ev[0])
        self.hosts.status("o", stopped=True)
        self.w.peer_t = 0
        self.assertEqual([q["root"] for q in self.w.registry()], [self.q["root"]])
        self.assertIn("不再被主机 o 的登记挡着", self.events("worker")[-1]["msg"])

    def test_broken_peer_registration_does_not_win(self):
        # o 上更晚的那份登记坏了（缺 project，o 自己也跳过它）：不算数，t 照常跑，不会两台都不跑
        self.fo.write_text(json.dumps({"root": self.q["root"], "jobs": "jobs/q.txt"}))
        self.newer(self.fo, 100)
        self.hosts.status("o")
        self.assertEqual([q["root"] for q in self.w.registry()], [self.q["root"]])

    def test_moved_away_mid_tick_not_launched(self):
        # t 这一轮已读了登记，放行前 worker add 把登记搬到 o：t 这次不放（start 再核一次登记），不会与 o 各跑一份
        qs = self.w.registry()
        self.ft.unlink()
        self.w.tick(qs, True)
        self.assertEqual(self.w.running, {})
        self.assertFalse(Path(self.q["state"], "current").exists())

    def test_restarted_worker_keeps_job_of_moved_list(self):
        # 清单已搬到 o，t 手上的 j1 还在跑时 t 的 worker 重启（升级）：新 worker 照样接管 j1、盯到跑完，o 据此（current 写着 t）等它，不重跑
        self.ft.unlink()
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "labmon-job:j1"], start_new_session=True)
        try:
            start = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.hosts.now() - 60))
            Path(self.q["state"], "current").write_text(f"j1 {p.pid} {start} t")
            self.hosts.status("t", running=[running_job("j1", "pa", root=self.q["root"], queue="jobs/q.txt", pid=p.pid, stop="boundary")])
            w2 = self.hosts.worker("t")
            w2.tick(w2.registry(), True)
            self.assertEqual([j["name"] for j in w2.running.values()], ["j1"])
            self.assertEqual(self.m.run_elsewhere("o", self.q, self.m.read_current(self.q["state"])[0], set()), "t")
            Path(self.q["state"], "j1.rc").write_text("0\n")
            p.kill()
            p.wait()
            w2.tick(w2.registry(), False)           # 跑完由 t 自己收尾：.done、删 current，o 接着放
            self.assertTrue(Path(self.q["state"], "j1.done").exists())
            self.assertFalse(Path(self.q["state"], "current").exists())
            self.assertEqual(w2.running, {})
        finally:
            p.kill()
            p.wait()

    def test_replace_takes_job_of_last_old_tick(self):
        # Codex 审查 #120：run --replace 时新 worker 构造在先，旧 worker 退出前最后一轮又放了 j1、写了状态，随后登记搬到 o。
        # 新 worker 要按旧 worker 最终的状态接管 j1（只在构造时读的话漏掉它，跑完无人收尾，o 一直被 current 挡着）
        class Stop(Exception):
            pass
        w2 = self.hosts.worker("t")                # 构造时旧 worker 还没放 j1
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "labmon-job:j1"], start_new_session=True)
        sig = {s: signal.getsignal(s) for s in (signal.SIGTERM, signal.SIGINT)}
        real = w2.tick

        def once(*a):
            real(*a)
            raise Stop
        try:
            start = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.hosts.now() - 60))
            Path(self.q["state"], "current").write_text(f"j1 {p.pid} {start} t")
            self.hosts.status("t", running=[running_job("j1", "pa", root=self.q["root"], queue="jobs/q.txt", pid=p.pid, stop="boundary")])
            self.ft.unlink()                       # 登记搬到 o
            with mock.patch.object(w2, "tick", once), self.assertRaises(Stop):
                w2.run(replace=True)
            self.assertEqual([j["name"] for j in w2.running.values()], ["j1"])
        finally:
            for s, h in sig.items():
                signal.signal(s, h)
            p.kill()
            p.wait()

    def test_legacy_name_moved_back_tracked_once(self):
        # Codex 审查 #120：t 上不带目录哈希的旧名登记（11-06 前，如 s.json）在跑 j1 时搬到 o、又搬回 t（搬回来的用 qslug 命名）：
        # t 沿用手上那一项、改记到新名下，不按新名再接管一次（同一个任务盯两份，收尾时 .done 与 .failed 都有）
        self.fo.unlink()
        self.assertEqual(self.ft.name, "s.json")
        self.w.tick(self.w.registry(), True)
        self.assertEqual([(k, j["name"]) for k, j in self.w.running.items()], [("s", "j1")])
        self.newer(self.ft, -60)
        self.assertEqual(self.add("o")[0], 0)        # 搬到 o：t 手上的 j1 照样跑
        self.w.tick(self.w.registry(), False)
        fo, = Path(self.hosts.home, "hosts", "o", "queues").glob("*.json")
        self.newer(fo, -30)
        self.assertEqual(self.add("t")[0], 0)        # 又搬回 t
        self.w.tick(self.w.registry(), False)
        key = self.m.qslug(self.q["root"], "jobs/q.txt")
        self.assertEqual([(k, j["name"]) for k, j in self.w.running.items()], [(key, "j1")])
        pid = self.w.running[key]["pid"]
        Path(self.q["state"], "j1.rc").write_text("0\n")
        os.killpg(pid, 9)
        time.sleep(0.2)
        self.w.tick(self.w.registry(), False)
        self.assertTrue(Path(self.q["state"], "j1.done").exists())
        self.assertFalse(Path(self.q["state"], "j1.failed").exists())

    def o_runs(self, name="j1", listed=True, who=None, **kw):
        """o 上的 worker 放行了 name：current 写的是 o 容器里的 PID（t 看不到）；who 给了就照现在的 worker 写上放行的主机，否则照旧版只写四项。
        listed：o 的状态里列着它。"""
        pid = dead_pid()
        start = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.hosts.now() - 300))
        Path(self.q["state"], "current").write_text(f"{name} {pid} {start}" + (f" {who}" if who else ""))
        self.hosts.status("o", running=[running_job(name, "pa", root=self.q["root"], queue="jobs/q.txt", pid=pid)] if listed else [], **kw)

    def why(self):
        return [w["why"] for w in json.loads(Path(self.w.p.status).read_text())["waiting"]]

    def test_pool_head_running_elsewhere(self):
        # #80：清单从 o 交给池（worker add pool）时 o 正在跑 j1（那格由 o 跑完）。池里这条的队首不算 j1、记 elsewhere [o, j1]，看板等它跑完再放；
        # 别处 after=j1 的原因照 j1 实际在哪写（在 o 上跑），不写“在算力池里等着放到某台”。o 跑完后 elsewhere 没了、队首是 j2。
        # 登记在 t 上（看板放过来）的这条清单在 t 的等待项也带 elsewhere，看板据此把它收回池里
        self.ft.unlink()
        extra = {"project": "pa", "root": None, "queue": None, "jobs": ["j1"], "deps": {}, "gang": {}, "held": None}   # o 的登记搬走后在跑的那格（list_state 的 extra）
        self.o_runs(who="o", todo=[extra])
        rc, out = self.add("pool")
        self.assertEqual(rc, 0, out)
        qb, = self.hosts.queues({"b": ["B|true   # gpus=0 after=j1"]}, "pa")
        self.w.tick([qb], True)
        st = json.loads(Path(self.w.p.status).read_text())
        k = "pool|%s|jobs/q.txt" % os.path.normpath(self.q["root"])
        h = st["pool_heads"][k]
        self.assertEqual((h["head"], h["n"], h.get("elsewhere"), h["dep"]), ("j2", 1, ["o", "j1"], None))
        (x,) = [x for x in st["waiting"] if x["name"] == "B"]
        self.assertIn("等 j1 跑完", x["why"])
        self.assertNotIn("在算力池里等着放到某台", x["why"])
        self.assertEqual(self.add("t")[0], 0)            # 看板（旧代码）照样放到了 t：t 一行也开不了，等待项带 elsewhere
        self.w.peer_t = 0
        self.w.tick(self.w.registry() + [qb], False)
        (x,) = [x for x in json.loads(Path(self.w.p.status).read_text())["waiting"] if x["queue"] == "jobs/q.txt" and x["root"] == self.q["root"]]
        self.assertEqual(x["elsewhere"], ["o", "j1"])
        self.assertEqual(self.w.running, {})
        for f in (self.hosts.home / "hosts" / "t" / "queues").glob("*.json"):
            self.newer(f, -10)                        # 同一秒里搬两次：t 那份比这次旧，worker add 才搬得回池里（按修改时间认先后）
        rc, out = self.add("pool")
        self.assertEqual(rc, 0, out)
        Path(self.q["state"], "j1.done").write_text("")
        Path(self.q["state"], "current").unlink()
        self.hosts.status("o", running=[], todo=[])
        self.w.tick([qb], False)
        h = json.loads(Path(self.w.p.status).read_text())["pool_heads"][k]
        self.assertEqual((h["head"], h["n"], h["elsewhere"]), ("j2", 1, None))

    def test_comeback_does_not_rerun_job_running_elsewhere(self):
        # 旧格式的 current（没写主机）、o 的状态里列着 j1：t 第一轮不当 j1 中断、不删 current、不重跑；o 跑完（j1.done、current 收掉）后 t 接着放 j2
        self.o_runs()
        self.w.tick(self.w.registry(), True)
        self.assertTrue(Path(self.q["state"], "current").exists())
        self.assertEqual(self.w.running, {})
        self.assertEqual(self.events("interrupt"), [])
        self.assertIn("主机 o 放行的 j1 还没收尾", self.why()[0])
        Path(self.q["state"], "j1.done").write_text("")
        Path(self.q["state"], "current").unlink()
        self.hosts.status("o")
        self.w.tick(self.w.registry(), False)
        self.assertEqual([j["name"] for j in self.w.running.values()], ["j2"])

    def test_current_from_other_host_left_alone_until_returned(self):
        # current 写明是 o 放的：o worker stop 过、状态里也没列着、j1 已留下 .rc，t 照样不动（不接管、不收尾、不放行），事件只记一次；
        # 看板把 o 标成已归还（容器没了）以后，t 下一轮才接管，按 .rc 记完成，接着放 j2
        self.o_runs(who="o", listed=False, stopped=True)
        Path(self.q["state"], "j1.rc").write_text("0\n")
        self.w.tick(self.w.registry(), True)
        self.w.tick(self.w.registry(), False)
        self.assertEqual(self.w.running, {})
        self.assertTrue(Path(self.q["state"], "j1.rc").exists())
        self.assertFalse(Path(self.q["state"], "j1.done").exists())
        self.assertEqual([e["name"] for e in self.events("worker") if "放行的" in e["msg"]], ["j1"])
        self.assertIn("删掉状态目录里的 current", self.why()[0])
        Path(self.w.p.returned).write_text(json.dumps({"hosts": ["o"]}))
        self.w.peer_t = 0
        self.w.tick(self.w.registry(), False)
        self.assertTrue(Path(self.q["state"], "j1.done").exists())
        self.assertEqual([j["name"] for j in self.w.running.values()], ["j2"])
        self.assertEqual(self.m.read_current(self.q["state"])[0][3], "t")      # 现在的 current 写明放行的主机

    def test_leftover_current_from_returned_host_is_interrupt(self):
        # 看板说 o 已归还：它状态里列着的不算在跑，current 是容器没了留下的，照旧记中断、重跑
        self.o_runs(who="o")
        Path(self.w.p.returned).write_text(json.dumps({"hosts": ["o"]}))
        self.w.peer_t = 0
        self.w.tick(self.w.registry(), True)
        self.assertEqual([j["name"] for j in self.w.running.values()], ["j1"])
        self.assertEqual([e["name"] for e in self.events("interrupt")], ["j1"])

    def test_returned_host_pid_not_taken_as_local_process(self):
        # 已归还的 o 放的 j1 留下 .rc=0：这台恰好有同 PID、同名的进程也不当成它接管（别的容器的 PID 在这里没有意义），按 .rc 记完成
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "labmon-job:j1"], start_new_session=True)
        try:
            start = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.hosts.now() - 300))
            Path(self.q["state"], "current").write_text(f"j1 {p.pid} {start} o")
            Path(self.q["state"], "j1.rc").write_text("0\n")
            Path(self.w.p.returned).write_text(json.dumps({"hosts": ["o"]}))
            self.w.peer_t = 0
            self.w.tick(self.w.registry(), True)
            self.assertTrue(Path(self.q["state"], "j1.done").exists())
            self.assertEqual([j["name"] for j in self.w.running.values()], ["j2"])
        finally:
            p.kill()
            p.wait()

    def test_own_leftover_current_still_interrupt(self):
        # current 是这台自己放的（容器重启后 PID 没了）：照旧记中断、重跑
        start = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.hosts.now() - 300))
        Path(self.q["state"], "current").write_text(f"j1 {dead_pid()} {start} t")
        self.w.tick(self.w.registry(), True)
        self.assertEqual([e["name"] for e in self.events("interrupt")], ["j1"])
        self.assertEqual([j["name"] for j in self.w.running.values()], ["j1"])

    def test_start_refuses_when_other_host_just_launched(self):
        # 收请求之后、放行之前 o 已放了这条清单（两台都登记着）：t 这次不放，不会两台各跑一份
        start = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(self.hosts.now()))
        r = self.w.prep(self.m.queue_req(self.q, self.m.next_jobs(self.q)[0]), time.time(), {})
        Path(self.q["state"], "current").write_text(f"j1 {dead_pid()} {start} o")
        self.assertTrue(self.w.start(self.q, r, []))
        self.assertEqual(self.w.running, {})
        self.assertEqual(self.m.read_current(self.q["state"])[0][3], "o")

class ParallelListTest(UnitBase):
    """清单声明并行数（#147）：`# labmon: par=N` 的清单在一台上最多同时跑 N 行，worker 每轮按清单顺序补到上限（窗口）；current 一行一个在跑的。"""

    def lines(self, n, par=3, extra=None):
        rows = ["# labmon: par=%d" % par] + ["j%d|sleep 30   # gpus=0" % i for i in range(1, n + 1)]
        return rows + list(extra or ())

    def setup_list(self, rows):
        self.q, = self.hosts.queues({"s": rows}, "pa")
        self.hosts.register("t", "s", "pa")

    def test_par_parsed_and_default(self):
        self.assertEqual(self.m.list_par("# labmon: par=8\na|x"), 8)
        self.assertEqual(self.m.list_par("#labmon: stop=x par=2\n"), 2)
        self.assertEqual(self.m.list_par("a|x  # labmon: par=8\n"), 1)       # 只认整行注释
        self.assertEqual(self.m.list_par("a|x\n# par=8\n"), 1)               # 要写 labmon:
        self.assertEqual(self.m.list_par("# labmon: par=999"), self.m.PAR_MAX)
        self.assertEqual(self.m.list_par("# labmon: par=0"), 1)

    def test_runs_up_to_par_and_refills(self):
        # par=3 的 5 行：同时放 3 行，current 三行；跑完一行补一行，第 5 行等到窗口有空
        self.setup_list(self.lines(5))
        self.w.tick(self.w.registry(), True)
        self.assertEqual(sorted(j["name"] for j in self.w.running.values()), ["j1", "j2", "j3"])
        self.assertEqual([c[0] for c in self.m.read_current(self.q["state"])], ["j1", "j2", "j3"])
        self.assertEqual(len({j["key"] for j in self.w.running.values()}), 3)          # 逐行一个 key
        st = json.loads(Path(self.w.p.status).read_text())
        self.assertEqual(st["queues"][0]["par"], 3)
        self.assertEqual(len(st["running"]), 3)
        j2 = next(j for j in self.w.running.values() if j["name"] == "j2")
        os.killpg(j2["pid"], signal.SIGKILL)
        os.waitpid(j2["pid"], 0)
        Path(self.q["state"], "j2.rc").write_text("0\n")
        self.w.tick(self.w.registry(), False)
        self.assertTrue(Path(self.q["state"], "j2.done").exists())
        self.assertEqual(sorted(j["name"] for j in self.w.running.values()), ["j1", "j3", "j4"])
        self.assertEqual(sorted(c[0] for c in self.m.read_current(self.q["state"])), ["j1", "j3", "j4"])

    def test_serial_unchanged(self):
        # 没声明的清单照旧一次一行，key 就是队列 key
        self.setup_list(["j1|sleep 30   # gpus=0", "j2|sleep 30   # gpus=0"])
        self.w.tick(self.w.registry(), True)
        self.assertEqual(list(self.w.running), [self.q["key"]])
        self.w.tick(self.w.registry(), False)
        self.assertEqual([j["name"] for j in self.w.running.values()], ["j1"])

    def test_dep_row_holds_its_slot(self):
        # 窗口里等依赖的行照样占一格（par=1 时同以前：队首等依赖挡住整条清单）
        self.setup_list(["# labmon: par=2", "a|sleep 30   # gpus=0 after=zz", "b|sleep 30   # gpus=0", "c|sleep 30   # gpus=0"])
        self.w.tick(self.w.registry(), True)
        self.assertEqual([j["name"] for j in self.w.running.values()], ["b"])
        st = json.loads(Path(self.w.p.status).read_text())
        self.assertEqual([w["name"] for w in st["waiting"]], ["a"])

    def test_paused_list_adds_nothing(self):
        self.setup_list(self.lines(4, par=2))
        self.w.tick(self.w.registry(), True)
        Path(self.q["state"], "paused").write_text("x")
        j1 = next(j for j in self.w.running.values() if j["name"] == "j1")
        os.killpg(j1["pid"], signal.SIGKILL)
        os.waitpid(j1["pid"], 0)
        Path(self.q["state"], "j1.rc").write_text("0\n")
        self.w.tick(self.w.registry(), False)
        self.assertEqual([j["name"] for j in self.w.running.values()], ["j2"])

    def test_adopt_each_line_and_interrupt(self):
        # 重启接管：current 两行，一行的进程还在（接管），一行的进程没了又没有 .rc（记中断、删掉那一行、重排）
        self.setup_list(self.lines(3, par=2))
        os.makedirs(self.q["state"], exist_ok=True)
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", "labmon-job:j1"], start_new_session=True)
        try:
            now = time.strftime("%Y-%m-%d %H:%M:%S")
            Path(self.q["state"], "current").write_text("j1 %d %s t\nj2 %d %s t\n" % (p.pid, now, dead_pid(), now))
            self.w.tick(self.w.registry(), True)
            names = sorted(j["name"] for j in self.w.running.values())
            self.assertIn("j1", names)
            self.assertEqual([e["name"] for e in self.events("interrupt")], ["j2"])
            self.assertEqual(next(j for j in self.w.running.values() if j["name"] == "j1")["pid"], p.pid)
            self.assertEqual(len(names), 2)                                                     # 窗口补上一行（j2 重排）
            cur = self.m.read_current(self.q["state"])
            self.assertEqual(sorted(c[0] for c in cur), names)
        finally:
            p.kill()
            p.wait()

    def test_other_host_line_blocks_whole_list(self):
        # 一条清单只归一台（#95 不放宽）：current 里有别的主机放的行（那台没归还），整条清单这台不放
        self.setup_list(self.lines(3, par=3))
        os.makedirs(self.q["state"], exist_ok=True)
        now = time.strftime("%Y-%m-%d %H:%M:%S")
        Path(self.q["state"], "current").write_text("j1 %d %s o\n" % (dead_pid(), now))
        self.hosts.status("o")
        self.w.tick(self.w.registry(), True)
        self.assertEqual(self.w.running, {})
        st = json.loads(Path(self.w.p.status).read_text())
        self.assertEqual(st["waiting"][0]["elsewhere"], ["o", "j1"])

    def end(self, w, name, rc=0):
        j = next(j for j in w.running.values() if j["name"] == name)
        os.killpg(j["pid"], signal.SIGKILL)
        os.waitpid(j["pid"], 0)
        Path(self.q["state"], name + ".rc").write_text("%d\n" % rc)

    def test_moved_to_other_host_waits_for_all_lines(self):
        # 多主机（#95 + #147）：t 上并行跑着两行时清单搬到 o。t 把手上两行都跑完（adopt_left 之前就在 running 里，照常收尾），
        # o 等 current 清空：一行跑完、还剩一行时照样不放；两行都完了 o 才按自己的窗口放
        self.setup_list(self.lines(5, par=2))
        self.w.tick(self.w.registry(), True)
        self.assertEqual(sorted(j["name"] for j in self.w.running.values()), ["j1", "j2"])
        o = self.hosts.worker("o")
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", out):
            self.assertEqual(self.m.main(["add", self.q["root"], "jobs/q.txt", "--host", "o", "--project", "pa"]), 0, out.getvalue())
        self.w.tick(self.w.registry(), False)
        self.assertEqual(sorted(j["name"] for j in self.w.running.values()), ["j1", "j2"])    # 搬走后 t 不再加行，手上的接着跑
        o.tick(o.registry(), True)
        self.assertEqual(o.running, {})
        self.end(self.w, "j1")
        self.w.tick(self.w.registry(), False)
        self.assertEqual([j["name"] for j in self.w.running.values()], ["j2"])
        self.assertEqual([c[0] for c in self.m.read_current(self.q["state"])], ["j2"])
        o.tick(o.registry(), False)
        self.assertEqual(o.running, {})                                                       # 还有 t 放的一行：整条清单这台不放
        self.end(self.w, "j2")
        self.w.tick(self.w.registry(), False)
        self.assertEqual(self.w.running, {})
        o.tick(o.registry(), False)
        self.assertEqual(sorted(j["name"] for j in o.running.values()), ["j3", "j4"])
        self.assertEqual({c[3] for c in self.m.read_current(self.q["state"])}, {"o"})
        for j in list(o.running.values()):
            os.killpg(j["pid"], signal.SIGKILL)
            os.waitpid(j["pid"], 0)

    def test_pause_now_stops_each_row(self):
        # pause --now：并行清单在跑的几行各停各的、各自重排，current 清空，之后不再加行
        self.setup_list(self.lines(3, par=3))
        f = self.hosts.home / "hosts" / "t" / "queues" / "s.json"
        f.write_text(json.dumps(dict(json.loads(f.read_text()), stop="term")))
        self.w.tick(self.w.registry(), True)
        self.assertEqual(len(self.w.running), 3)
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", out):
            self.assertEqual(self.m.main(["override", "add", "pause", "pa", "--now", "--host", "t"]), 0, out.getvalue())
        for _ in range(3):
            self.w.tick(self.w.registry(), False)
            if not self.w.running:
                break
            time.sleep(0.3)
        self.assertEqual(self.w.running, {})
        self.assertEqual(self.m.read_current(self.q["state"]), [])
        self.assertEqual(sorted(x for x in os.listdir(self.q["state"]) if x.endswith((".done", ".failed"))), [])

    def test_adopt_after_par_lowered_keeps_each_row(self):
        # Codex 审 #159：两行在跑时把 par 调回 1（删掉声明）再重启：两行各自接管，不因都拿到队列 key 而互相盖掉
        self.setup_list(self.lines(3, par=2))
        self.w.tick(self.w.registry(), True)
        procs = [j["pid"] for j in self.w.running.values()]
        Path(self.q["root"], "jobs", "q.txt").write_text("\n".join(self.lines(3, par=2)[1:]) + "\n")
        w2 = self.hosts.worker("t")
        try:
            w2.tick(w2.registry(), True)
            self.assertEqual(sorted(j["name"] for j in w2.running.values()), ["j1", "j2"])
            self.assertEqual(sorted(j["pid"] for j in w2.running.values()), sorted(procs))
            self.assertIn(self.q["key"], w2.running)                    # 一行照 run_key（串行就是队列 key），另一行逐行
            w2.tick(w2.registry(), False)
            self.assertEqual(sorted(j["name"] for j in w2.running.values()), ["j1", "j2"])   # 没有新行加进来，两行都还盯着
        finally:
            for pid in procs:
                os.killpg(pid, signal.SIGKILL)
                os.waitpid(pid, 0)

    def test_forecast_deadline_row_keeps_lane(self):
        # Codex 审 #159：并行清单窗口里只有一行截止前跑不完：整条不排除，别的行照常推演、车道带着目录与清单
        self.setup_list(["# labmon: par=2", "long|x   # gpus=0 est_min=120", "short|x   # gpus=0 est_min=1", "short2|x   # gpus=0 est_min=1"])
        qs = self.w.registry()
        _, reqs = self.w.requests(qs, False)
        self.w.queue_durs(qs)
        real, now = self.w.override_hit, time.time()
        with mock.patch.object(self.w, "override_hit", lambda r, *a, **k: ("deadline", "续租截止前跑不完") if r.get("name") == "long" else real(r, *a, **k)):
            for r in reqs:
                self.w.prep(r, now, {})
            self.assertEqual({r["name"]: bool(r["held"]) for r in reqs}, {"long": True, "short": False})
            self.w.forecast(qs, reqs, {}, now, self.m.POLICY)
        lanes = [ln for ln in self.w.plan["lanes"] if ln.get("root") == self.q["root"]]
        self.assertEqual(len(lanes), 1, self.w.plan["lanes"])
        self.assertIn("short", [j["name"] for j in lanes[0]["jobs"]])

    def test_forecast_uses_gate_cards(self):
        # Codex 审 #159：已有行在跑、卡 0 吃满卡 1 空着：推演里再加的行只放卡 1（同真放行的 par_gate），不按整台排到卡 0 上
        self.cards(40000.0, 20000.0)
        self.setup_list(["# labmon: par=3", "g1|x   # vram=1 est_min=30", "g2|x   # vram=1 est_min=30"])
        qs = self.w.registry()
        self.m.list_jobs(qs[0])
        now = time.time()
        self.w.running["s|g1"] = {"key": qs[0]["key"] + "|g1", "kind": "queue", "name": "g1", "project": "pa", "t0": now - 60, "deps": [], "deps_any": [],
                                  "gpus": ["GPU-a"], "use": {}, "est": None, "excl": None, "tag": None, "q": qs[0], "pid": 1}
        self.w.uwin = {"GPU-a": [(now - i, 95) for i in range(5)], "GPU-b": [(now - i, 10) for i in range(5)]}
        _, reqs = self.w.requests(qs, False)
        self.w.queue_durs(qs)
        reqs = [r for r in reqs if r["name"] == "g2"]
        for r in reqs:
            self.w.prep(r, now, {})
        self.w.forecast(qs, reqs, {}, now, self.m.POLICY)
        plan = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}
        self.assertEqual(plan["g2"]["gpus"], [1])

    def test_forecast_gate_spares_cpu_rows(self):
        # Codex 审 #159 第二轮：卡都吃满、门槛不给要卡的行加：窗口里不用卡的行照真放行（par_gate 只看限流）此刻就排，不跟着缩窗口
        self.cards(40000.0)
        self.setup_list(["# labmon: par=3", "g1|x   # vram=1 est_min=600", "g2|x   # vram=1 est_min=30", "c1|x   # gpus=0 est_min=30"])
        qs = self.w.registry()
        self.m.list_jobs(qs[0])
        now = time.time()
        self.w.running["s|g1"] = {"key": qs[0]["key"] + "|g1", "kind": "queue", "name": "g1", "project": "pa", "t0": now - 60, "deps": [], "deps_any": [],
                                  "gpus": ["GPU-a"], "use": {}, "est": None, "excl": None, "tag": None, "q": qs[0], "pid": 1}
        self.w.uwin = {"GPU-a": [(now - i, 95) for i in range(5)]}
        _, reqs = self.w.requests(qs, False)
        self.w.queue_durs(qs)
        reqs = [r for r in reqs if r["name"] != "g1"]
        for r in reqs:
            self.w.prep(r, now, {})
        self.assertEqual(self.w.par_gate([r for r in reqs if r["name"] == "c1"][0], now), (None, None))
        self.w.forecast(qs, reqs, {}, now, self.m.POLICY)
        plan = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}
        self.assertIn("c1", plan, self.w.plan["lanes"])
        self.assertLess(plan["c1"]["t0"] - now, 120)
        self.assertTrue("g2" not in plan or plan["g2"]["t0"] - now > 120, plan)   # 要卡的行等在跑的那行腾出（门槛此刻不给加）

    def test_forecast_gate_counts_rows_placed_same_round(self):
        # Codex 审 #159 第三轮：卡吃满、在跑的一行 10 分钟后结束：腾出的那一格只补一行要卡的，同一轮不一起补上三行（gpar 逐行放行时核）
        self.cards(40000.0)
        self.setup_list(["# labmon: par=3", "g0|x   # vram=1", "g1|x   # vram=1 est_min=30", "g2|x   # vram=1 est_min=30", "g3|x   # vram=1 est_min=30"])
        qs = self.w.registry()
        self.m.list_jobs(qs[0])
        now = time.time()
        self.w.running["s|g0"] = {"key": qs[0]["key"] + "|g0", "kind": "queue", "name": "g0", "project": "pa", "t0": now - 60, "deps": [], "deps_any": [],
                                  "gpus": ["GPU-a"], "use": {}, "est": None, "excl": None, "tag": None, "q": qs[0], "pid": 1}
        Path(self.w.p.eta).write_text(json.dumps({"t": now, "jobs": {"pa|g0": now + 600}}))
        self.w.uwin = {"GPU-a": [(now - i, 95) for i in range(5)]}
        _, reqs = self.w.requests(qs, False)
        self.w.queue_durs(qs)
        reqs = [r for r in reqs if r["name"] != "g0"]
        for r in reqs:
            self.w.prep(r, now, {})
        self.w.forecast(qs, reqs, {}, now, self.m.POLICY)
        plan = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}
        self.assertEqual(round(plan["g0"]["t1"] - now), 600, plan)
        t0s = sorted(round(plan[n]["t0"] - now) for n in ("g1", "g2", "g3"))
        self.assertEqual(t0s, [600, 600 + 1800, 600 + 3600], plan)

    def test_stage_one_copy_per_target(self):
        # Codex 审 #159 第四轮：并行清单两行 needs= 同一个本地文件：另一行正在拷它时这一行不另起一份拷贝（同写一个 .part），等它拷完
        gate = threading.Event()
        th = threading.Thread(target=gate.wait, daemon=True)
        th.start()
        dst = os.path.join(self.hosts.d, "local", "f.bin")
        self.w.stagers[("k|a", "a")] = {"th": th, "t0": time.time(), "n": 1, "out": {}, "dst": {dst}}
        try:
            why = self.w.stage_bg({"key": "k|b", "name": "b"}, [(os.path.join(self.hosts.d, "src.bin"), dst)])
            self.assertIn("正在拷同一个本地依赖", why)
            self.assertNotIn(("k|b", "b"), self.w.stagers)
        finally:
            gate.set()

    def test_move_rest_keeps_running_end(self):
        # Codex 审 #159 第二轮：并行清单里先开跑的长任务比后面的行晚跑完：挪走队尾后原处剩下的仍要等它（rest 取在跑与剩下的行里最晚的）
        now, H = time.time(), 3600
        h = {"ngpu": 1, "gang": None, "needs": []}
        ln = {"host": "o", "root": "/r", "queue": "q.txt", "project": "pa", "run": now + 10 * H, "end": now + 10 * H, "state": "ok", "unread": False,
              "pend": [("B", h, now + H, now + 2 * H), ("C", h, now + 2 * H, now + 3 * H)]}
        out, _ = self.w.move_cands([ln], now, {})
        self.assertEqual(out[0]["name"], "C")
        self.assertEqual(out[0]["rest"], round(now + 10 * H))

    def test_gate_for_gpu_rows(self):
        # 要卡的行：已有行在跑时，刚加过一行就等 PAR_STEP_S；过了间隔看卡吃满没有（local_cards），吃满了不加
        self.cards(30000.0)
        q = dict(self.hosts.queues({"g": ["# labmon: par=4", "g1|x", "g2|x"]}, "pa")[0], par=4)
        r = self.m.queue_req(q, self.m.job_of("g2", "x"))
        self.assertEqual(self.w.par_gate(r, time.time()), (None, None))               # 这条清单还没有在跑的：第一行不过门槛
        self.w.running["k|g1"] = {"key": "k|g1", "kind": "queue", "q": q, "name": "g1", "t0": time.time(), "gpus": ["GPU-a"], "pid": 1}
        self.w.par_t[q["key"]] = time.time()
        self.assertIn("刚加过一行", self.w.par_gate(r, time.time())[1])
        self.w.uwin = {"GPU-a": [(time.time() - i, 95) for i in range(5)]}
        self.assertIn("不再给这条清单加行", self.w.par_gate(r, time.time() + self.m.PAR_STEP_S)[1])
        self.w.uwin = {"GPU-a": [(time.time() - i, 40) for i in range(5)]}
        self.assertEqual(self.w.par_gate(r, time.time() + self.m.PAR_STEP_S), ([0], None))
        r0 = self.m.queue_req(q, self.m.job_of("g2", "x  # gpus=0"))
        self.assertEqual(self.w.par_gate(r0, time.time()), (None, None))             # 不用卡的行不等间隔、不看利用率

    def test_refill_skips_step(self):
        # #176：par=6、一行几分钟的短任务：跑完一行空出的格子当场补上（补位），不等 PAR_STEP_S、卡吃满也补；往上加新的一行照等间隔
        self.cards(30000.0)
        q = dict(self.hosts.queues({"g": ["# labmon: par=6"] + ["g%d|x" % i for i in range(1, 7)]}, "pa")[0], par=6)
        now = time.time()
        for n in ("g1", "g2", "g3"):
            self.w.running["k|" + n] = {"key": "k|" + n, "kind": "queue", "q": q, "name": n, "t0": now - 30, "gpus": ["GPU-a"], "pid": 1}
        with mock.patch.object(self.w, "alive_job", lambda j: True):
            self.w.settle([q])                    # 一轮开头记下这条清单同时跑着 3 行
        self.w.par_t[q["key"]] = now - 10         # 第 3 行刚加上
        self.w.uwin = {"GPU-a": [(now - i, 40) for i in range(5)]}
        r = self.m.queue_req(q, self.m.job_of("g4", "x"))
        self.assertIn("刚加过一行", self.w.par_gate(r, now)[1])                      # 往上加第 4 行：照等间隔
        del self.w.running["k|g1"]                # g1 跑完
        self.assertEqual(self.w.par_gate(r, now), ([0], None))                       # 补回 3 行：不等间隔
        self.w.uwin = {"GPU-a": [(now - i, 95) for i in range(5)]}
        self.assertEqual(self.w.par_gate(r, now), (None, None))                      # 卡吃满也补回 3 行（不往上加）
        with mock.patch.object(self.w, "throttle", lambda t: {"since": t}), \
                mock.patch.object(self.w, "local_cards", lambda: (None, "容器在限流：先减线程，不在这台多开车道")):
            self.assertIn("限流", self.w.par_gate(r, now)[1])                        # 限流：补位也不补，记的行数降到此刻的 2
        self.assertIn("不再给这条清单加行", self.w.par_gate(r, now + self.m.PAR_STEP_S)[1])
        self.assertEqual(self.w.par_level(q["key"], now), 2)

    def test_refill_keeps_step_clock(self):
        # #176：补位开跑不重设加行间隔的起点（par_t），往上加才重设；记的行数过了 PAR_REFILL_S 不再算；重启接管的在跑行数算达到过的
        q = dict(self.hosts.queues({"g": ["# labmon: par=6", "g1|x", "g2|x", "g3|x"]}, "pa")[0], par=6)
        k, now = q["key"], time.time()
        for i, n in enumerate(("g1", "g2")):
            self.w.par_note(k, now + i, 1)        # 往上加：第 1、2 行
            self.w.running["k|" + n] = {"key": "k|" + n, "kind": "queue", "q": q, "name": n, "t0": now + i, "gpus": [], "pid": 1}
        self.assertEqual((self.w.par_t[k], self.w.par_level(k, now + 1)), (now + 1, 2))
        del self.w.running["k|g1"]
        self.w.par_note(k, now + 50, 1)           # 补位：间隔仍从第 2 行算
        self.assertEqual((self.w.par_t[k], self.w.par_level(k, now + 50)), (now + 1, 2))
        self.assertEqual(self.w.par_level(k, now + 50 + self.m.PAR_REFILL_S + 1), 0)
        w = self.hosts.worker("t")
        w.par_note(k, now)                        # 新 worker 接管了 g2（还在 running 里的那行）之前：没有记录
        self.assertEqual(w.par_level(k, now), 0)
        w.running["k|g2"] = self.w.running["k|g2"]
        w.par_note(k, now)
        self.assertEqual(w.par_level(k, now), 1)

    def test_forecast_refills_to_level(self):
        # #176：卡吃满、近来同时跑到过 3 行、此刻在跑 2 行：推演里空出的那一格此刻就补（同真放行的补位），再往上的等在跑的腾出
        self.cards(40000.0)
        self.setup_list(["# labmon: par=4", "g0|x   # vram=1", "g1|x   # vram=1", "g2|x   # vram=1 est_min=30", "g3|x   # vram=1 est_min=30"])
        qs = self.w.registry()
        self.m.list_jobs(qs[0])
        now = time.time()
        for n in ("g0", "g1"):
            self.w.running["s|" + n] = {"key": qs[0]["key"] + "|" + n, "kind": "queue", "name": n, "project": "pa", "t0": now - 60, "deps": [], "deps_any": [],
                                        "gpus": ["GPU-a"], "use": {}, "est": None, "excl": None, "tag": None, "q": qs[0], "pid": 1}
        Path(self.w.p.eta).write_text(json.dumps({"t": now, "jobs": {"pa|g0": now + 600, "pa|g1": now + 600}}))
        self.w.par_hi[qs[0]["key"]] = (3, now - 20)
        self.w.uwin = {"GPU-a": [(now - i, 95) for i in range(5)]}
        _, reqs = self.w.requests(qs, False)
        self.w.queue_durs(qs)
        reqs = [r for r in reqs if r["name"] in ("g2", "g3")]
        for r in reqs:
            self.w.prep(r, now, {})
        self.w.forecast(qs, reqs, {}, now, self.m.POLICY)
        plan = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}
        self.assertLess(plan["g2"]["t0"] - now, 60, plan)
        self.assertGreaterEqual(round(plan["g3"]["t0"] - now), 600, plan)

    def test_simulate_transient_gpar_until_wakes_and_restores_par(self):
        # #297：simulate 传入瞬态 gpar_until 时，t < gpar_until 按 gpar 拦截并在 gpar_until 准时唤醒，之后自动恢复按 par 放行
        self.cards(40000.0)
        now = 1_700_000_000.0
        snap = self.w.snapshot({})
        snap["jobs"] = [{"key": "q|g0", "lane": "q", "name": "g0", "project": "pa", "gpus": ["GPU-a"], "t0": now - 60,
                         "t1": now + 3600, "hold": False, "cards": 0.25, "vram": {"GPU-a": 1000.0}, "ram": 1.0, "cpu": 1.0, "excl": None, "tag": None}]
        jobs = [self.w.job_spec("g%d" % i, self.m.hints("x  # vram=1 est_min=60"),
                                {"vram": 1.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值", "cpus": 1.0, "cpu_src": "缺省"}, 60.0)
                for i in range(1, 5)]
        q = {"key": "q", "kind": "queue", "project": "pa", "allowed": None, "since": now, "par": 4,
             "gpar": 1, "gpar_until": now + 600, "jobs": jobs}
        out, stuck = self.m.simulate(now, snap, [q], set())
        self.assertEqual(stuck, {})
        by_name = {e["name"]: e for e in out}
        # g0 要跑 60 分钟，但在 gpar_until（+600s）处自动唤醒并立即按 par=4 放行 g1、g2、g3，绝不外推成串行
        for n in ("g1", "g2", "g3"):
            self.assertEqual(round(by_name[n]["t0"] - now), 600, by_name)
        self.assertEqual(round(by_name["g4"]["t0"] - now), 3600, by_name)

    def test_forecast_cfs_throttle_does_not_extrapolate_full_queue(self):
        # #297：瞬态 CFS 限流（throttle）收窄并行窗口只锁 GPAR_TRANSIENT_S（10 分钟），不再把 40 行×1h 外推成 40h
        self.cards(40000.0)
        lines = ["# labmon: par=4"] + ["g%d|x   # vram=1 est_min=60" % i for i in range(41)]
        self.setup_list(lines)
        qs = self.w.registry()
        self.m.list_jobs(qs[0])
        now = time.time()
        self.w.running["s|g0"] = {"key": qs[0]["key"] + "|g0", "kind": "queue", "name": "g0", "project": "pa", "t0": now - 60, "deps": [], "deps_any": [],
                                  "gpus": ["GPU-a"], "use": {}, "est": None, "excl": None, "tag": None, "q": qs[0], "pid": 1}
        Path(self.w.p.eta).write_text(json.dumps({"t": now, "jobs": {"pa|g0": now + 3600}}))
        _, reqs = self.w.requests(qs, False)
        self.w.queue_durs(qs)
        reqs = [r for r in reqs if r["name"] != "g0"]
        for r in reqs:
            self.w.prep(r, now, {})
        with mock.patch.object(self.w, "throttle", lambda t: {"since": t - 120, "for": 120, "thr": 35.0, "alert": False, "over": [], "other": None}), \
                mock.patch.object(self.w, "local_cards", lambda: (None, "容器被配额限流：先减线程，不在这台多开车道")):
            self.w.forecast(qs, reqs, {}, now, self.m.POLICY)
        plan = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}
        # 瞬态 CFS 限流在 +600s 解除，g1/g2/g3 于 +600s 同步开跑，41 行总完工约 11h（远小于按 wpar=1 外推的 41h）
        for n in ("g1", "g2", "g3"):
            self.assertEqual(round(plan[n]["t0"] - now), self.m.GPAR_TRANSIENT_S, plan[n])
        max_end = max(j["t1"] for j in plan.values())
        self.assertLess(max_end - now, 13 * 3600, f"瞬态限流不应把 41 行外推至 {((max_end - now) / 3600):.1f}h")

    def test_forecast_card_cap_multi_lane_rebounds_when_peer_finishes(self):
        # #308：单卡双项目合用吃满（pa 占 2 + pb par=3 占 1 → card_cap=3）：
        # pa 的 2 个任务 10 分钟后跑完，卡上降至 1 < 3，pb 推演自动从 1 路拉升至 3 路并行（含 durk(k) 联动），完工显著提前
        self.cards(40000.0)
        self.hosts.queues({"qa": ["a0|x   # vram=1 est_min=10", "a1|x   # vram=1 est_min=10"]}, "pa")
        self.hosts.queues({"qb": ["# labmon: par=3", "b0|x   # vram=1 est_min=60", "b1|x   # vram=1 est_min=60",
                                  "b2|x   # vram=1 est_min=60", "b3|x   # vram=1 est_min=60", "b4|x   # vram=1 est_min=60"]}, "pb")
        self.hosts.register("t", "qa", "pa")
        self.hosts.register("t", "qb", "pb")
        qs = self.w.registry()
        for q in qs:
            self.m.list_jobs(q)
        qa_r = next(q for q in qs if q["project"] == "pa")
        qb_r = next(q for q in qs if q["project"] == "pb")
        now = time.time()
        for n in ("a0", "a1"):
            self.w.running["pa|" + n] = {"key": qa_r["key"] + "|" + n, "kind": "queue", "name": n, "project": "pa", "t0": now - 60,
                                         "deps": [], "deps_any": [], "gpus": ["GPU-a"], "use": {}, "est": None, "excl": None, "tag": None, "q": qa_r, "pid": 1}
        self.w.running["pb|b0"] = {"key": qb_r["key"] + "|b0", "kind": "queue", "name": "b0", "project": "pb", "t0": now - 60,
                                   "deps": [], "deps_any": [], "gpus": ["GPU-a"], "use": {}, "est": None, "excl": None, "tag": None, "q": qb_r, "pid": 1}
        Path(self.w.p.eta).write_text(json.dumps({"t": now, "jobs": {"pa|a0": now + 600, "pa|a1": now + 600, "pb|b0": now + 3600}}))
        self.w.uwin = {"GPU-a": [(now - i, 95) for i in range(5)]}
        _, reqs = self.w.requests(qs, False)
        self.w.queue_durs(qs)
        reqs = [r for r in reqs if r["name"] not in ("a0", "a1", "b0")]
        for r in reqs:
            self.w.prep(r, now, {})
        self.w.forecast(qs, reqs, {}, now, self.m.POLICY)
        pb_plan = {j["name"]: j for ln in self.w.plan["lanes"] if ln.get("project") == "pb" for j in ln["jobs"]}
        # a0/a1 在 +600s 跑完腾出 2 个槽位，b1/b2 立即于 +600s 同步开跑拉升至 3 路并行
        self.assertEqual(round(pb_plan["b1"]["t0"] - now), 600, pb_plan)
        self.assertEqual(round(pb_plan["b2"]["t0"] - now), 600, pb_plan)
        # b0 在 +3600s 跑完腾出 1 格，b3 于 +3600s 开跑；b1/b2 在 +4200s 跑完，b4 于 +4200s 开跑
        self.assertEqual(round(pb_plan["b3"]["t0"] - now), 3600, pb_plan)
        self.assertEqual(round(pb_plan["b4"]["t0"] - now), 4200, pb_plan)
        # 总完工约 2.17h（远小于旧 gpar=1 串行外推的 5h）
        self.assertLess(max(j["t1"] for j in pb_plan.values()) - now, 3 * 3600, pb_plan)

    def test_forecast_card_cap_single_lane_full_no_regression(self):
        # #308：单卡单车道自己吃满（仅 pb 占 2 行 → card_cap=2）：推演保持 2 路不往上误加（零退化）
        self.cards(40000.0)
        self.setup_list(["# labmon: par=4", "g0|x   # vram=1", "g1|x   # vram=1",
                         "g2|x   # vram=1 est_min=30", "g3|x   # vram=1 est_min=30", "g4|x   # vram=1 est_min=30"])
        qs = self.w.registry()
        self.m.list_jobs(qs[0])
        now = time.time()
        for n in ("g0", "g1"):
            self.w.running["s|" + n] = {"key": qs[0]["key"] + "|" + n, "kind": "queue", "name": n, "project": "pa", "t0": now - 60,
                                        "deps": [], "deps_any": [], "gpus": ["GPU-a"], "use": {}, "est": None, "excl": None, "tag": None, "q": qs[0], "pid": 1}
        Path(self.w.p.eta).write_text(json.dumps({"t": now, "jobs": {"pa|g0": now + 600, "pa|g1": now + 600}}))
        self.w.uwin = {"GPU-a": [(now - i, 95) for i in range(5)]}
        _, reqs = self.w.requests(qs, False)
        self.w.queue_durs(qs)
        reqs = [r for r in reqs if r["name"] not in ("g0", "g1")]
        for r in reqs:
            self.w.prep(r, now, {})
        self.w.forecast(qs, reqs, {}, now, self.m.POLICY)
        plan = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}
        # g0/g1 在 +600s 跑完，推演最多补 2 路（g2/g3 于 +600s 开跑），g4 必须等 +2400s 才开跑
        self.assertEqual(round(plan["g2"]["t0"] - now), 600, plan)
        self.assertEqual(round(plan["g3"]["t0"] - now), 600, plan)
        self.assertEqual(round(plan["g4"]["t0"] - now), 600 + 1800, plan)

    def test_forecast_card_cap_multi_gpu_unlocks_full_card_after_finish(self):
        # #308：多卡机卡 0 满载（card_cap[GPU-a]=1）、卡 1 空闲：
        # 当下放卡 1，卡 0 上任务跑完后推演自动解禁卡 0 放行后续行，不再永久剔除卡 0
        self.cards(40000.0, 40000.0)
        self.setup_list(["# labmon: par=3", "g0|x   # vram=1", "g1|x   # vram=25 est_min=60",
                         "g2|x   # vram=25 est_min=60"])
        qs = self.w.registry()
        self.m.list_jobs(qs[0])
        now = time.time()
        self.w.running["s|g0"] = {"key": qs[0]["key"] + "|g0", "kind": "queue", "name": "g0", "project": "pa", "t0": now - 60,
                                  "deps": [], "deps_any": [], "gpus": ["GPU-a"], "use": {}, "est": None, "excl": None, "tag": None, "q": qs[0], "pid": 1}
        Path(self.w.p.eta).write_text(json.dumps({"t": now, "jobs": {"pa|g0": now + 600}}))
        self.w.uwin = {"GPU-a": [(now - i, 95) for i in range(5)], "GPU-b": [(now - i, 10) for i in range(5)]}
        _, reqs = self.w.requests(qs, False)
        self.w.queue_durs(qs)
        reqs = [r for r in reqs if r["name"] != "g0"]
        for r in reqs:
            self.w.prep(r, now, {})
        self.w.forecast(qs, reqs, {}, now, self.m.POLICY)
        plan = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}
        # t=now：卡 0 满载（1 >= 1），g1（25G）只能放卡 1（40G）；卡 1 剩 15G 放不下 g2（25G）
        self.assertEqual(plan["g1"]["gpus"], [1], plan)
        self.assertLess(plan["g1"]["t0"] - now, 60, plan)
        # t=now+600：g0 在卡 0 跑完，卡 0 降至 0 < 1 自动解禁，g2 立即放行到卡 0（而非等卡 1 上 g1 跑 60 分钟）
        self.assertEqual(plan["g2"]["gpus"], [0], plan)
        self.assertEqual(round(plan["g2"]["t0"] - now), 600, plan)

    def test_simulate_card_cap_gpu_dyn_reserve_does_not_block_cpu(self):
        # #308：gpu_dyn_reserve 复用 card_cap 判定，不为被 card_cap 拦住的并行 GPU 加行误预留 CPU 核而挡住纯 CPU 任务
        self.cards(40000.0)
        now = 1_700_000_000.0
        snap = self.w.snapshot({})
        snap["cpu_cap"] = 4
        snap["cpu_room"] = 4.0
        snap["jobs"] = [{"key": "qg|g0", "lane": "qg", "name": "g0", "project": "pa", "gpus": ["GPU-a"], "t0": now - 60,
                         "t1": now + 3600, "hold": False, "cards": 0.25, "vram": {"GPU-a": 1000.0}, "ram": 1.0, "cpu": 2.0, "excl": None, "tag": None, "ngpu": 1}]
        g1 = self.w.job_spec("g1", self.m.hints("x  # vram=1 cpus=2 est_min=60"),
                             {"vram": 1.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值", "cpus": 2, "cpu_src": "提示值"}, 60.0)
        c0 = self.w.job_spec("c0", self.m.hints("x  # gpus=0 cpus=2 est_min=30"),
                             {"vram": 0.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值", "cpus": 2, "cpu_src": "提示值"}, 30.0)
        qs = [{"key": "qg", "kind": "queue", "project": "pa", "allowed": None, "since": now, "par": 3, "jobs": [g1]},
              {"key": "qc", "kind": "queue", "project": "pb", "allowed": None, "since": now, "par": 1, "jobs": [c0]}]
        out, stuck = self.m.simulate(now, snap, qs, set(), card_cap={"GPU-a": 1})
        self.assertEqual(stuck, {})
        by_name = {e["name"]: e for e in out}
        # g1 被 card_cap=1 挡住直到 +3600s，不应通过 gpu_dyn_reserve 抢占剩余 2 核；c0 应在 t=now 立刻放行
        self.assertEqual(round(by_name["c0"]["t0"] - now), 0, by_name)
        self.assertEqual(round(by_name["g1"]["t0"] - now), 3600, by_name)


class OffersTest(UnitBase):
    """能接别处的任务（offers，Issue #20 第一档）：别的主机 o 上 pa 的清单排得很晚、本机 t 将空时，t 用自己的推演算出能接哪几行、几点跑完，
    看板（rebalance.suggest）汇成一条挪法建议。o 的状态是假的（hosts.status），清单是真文件；t 一张 46 GiB 的空卡。"""

    H = 3600

    def setUp(self):
        super().setUp()
        self.cards(46000.0, total=46000.0)
        self.now = self.hosts.now()

    def origin(self, lines, run=None, step=2, held=None, overrides=(), age=0, stopped=False, host="o", project="pa", name="a", extra_todo=(), in_plan=True, root=None):
        """o 上 project 的一条清单 lines（任务名 a0、a1…）：run 是在跑的那个预计还要几小时（None 为没有在跑的），其余每个 step 小时、
        依次排在推演里；held 为真时 o 的推演里没有这条清单（被临时指令挡住，等待项的 held 写它）；in_plan 为假时推演里也没有它、等待项又没有 held
        （读不了状态目录之类）；root 给了就把清单放在那个已有目录下（jobs/<name>.txt，同一种环境）。返回清单。"""
        if root:
            (self.d / root / "jobs" / (name + ".txt")).write_text("\n".join(lines) + "\n")
            q = self.m.load_queue({"_slug": name, "root": str(self.d / root), "jobs": "jobs/%s.txt" % name, "project": project})
        else:
            q, = self.hosts.queues({name: lines}, project)
        names = [ln.split("|")[0] for ln in lines]
        jobs, t, running, waiting = [], self.now, [], []
        if run is not None:
            t += run * self.H
            jobs.append({"name": names[0], "t0": round(self.now - 600), "t1": round(t), "gpus": [0], "run": True})
            running.append({"root": q["root"], "queue": q["jobs"], "name": names[0], "project": project})
        for n in names[1 if run is not None else 0:]:
            jobs.append({"name": n, "t0": round(t), "t1": round(t + step * self.H), "gpus": [0]})
            t += step * self.H
        if held:
            waiting.append({"kind": "queue", "queue": q["jobs"], "root": q["root"], "project": project, "name": names[len(running)], "why": "挡住了", "held": held})
        lanes = [] if held or not in_plan else [{"root": q["root"], "queue": q["jobs"], "project": project, "kind": "queue", "jobs": jobs, "stuck": None}]
        deps = {}
        for ln in lines:
            n, cmd = ln.split("|", 1)
            d = self.m.dep_keys(dict(self.m.hints(cmd), project=project))
            if d:
                deps[n] = [[x, y] for x, y, _ in d]
        todo = [{"project": project, "root": q["root"], "queue": q["jobs"], "jobs": names, "deps": deps, "held": held if held in ("paused", "pause", "drain") else None}]
        self.hosts.status(host, age=age, stopped=stopped, overrides=list(overrides), running=running, waiting=waiting, plan={"t": self.now, "lanes": lanes},
                          todo=todo + list(extra_todo),
                          queues=[{"root": q["root"], "jobs": q["jobs"], "gpus": None, "project": project, "stop": "boundary", "empty": False, "dur": {}}])
        return q

    def offer(self, queues=(), reqs=()):
        """t 照 tick 的次序算一遍本机清单与依赖的状态（dep_state，内含 peers）再推演（forecast 里算 offers），返回 {项目: offer}。"""
        self.w.peer_t = 0
        self.w.dep_state(list(queues), self.now, list(reqs))
        self.w.peers(self.now)                    # dep_state 里已读过：不再读（这一行只为在旧代码上也读到别的主机）
        self.w.plan_key = None
        self.w.forecast(list(queues), list(reqs), {}, self.now, self.m.POLICY)
        return {o["project"]: o for o in self.w.offer}

    def suggest(self, prev=None, extra=()):
        """看板把 t（与 extra 里别的主机）的 offers 汇成的挪法建议（rebalance.suggest）。"""
        return RB.suggest([{"id": "t", "label": "t", "worker_up": True, "status": {"offers": self.w.offer}}, *extra], prev, self.now)

    def rel(self, t):
        return None if t is None else round((t - self.now) / self.H, 2)

    def test_offer_numbers_and_suggestion(self):
        # o：a0 在跑还要 1 小时，a1–a5 各 2 小时，排到 11 小时后；t 空着。从 o 的队尾往前挑 a5、a4…，挪前 k 行后 t 在 2k 小时后跑完、
        # o 那条清单提前到 11 − 2k 小时；整批最早是挪 3 行：6 小时后（早 5 小时）。挪 3 行时挪来的（6 小时后）已比原处剩下的（5 小时后）晚跑完，
        # 再挪只会更晚，不再往下试（moved_past，#110；以前 a2、a1 也各推演一遍）
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(6)], run=1)
        o = self.offer()["pa"]
        self.assertEqual([j["name"] for j in o["jobs"]], ["a5", "a4", "a3"])
        self.assertEqual([self.rel(j["end"]) for j in o["jobs"]], [2, 4, 6])
        self.assertEqual([self.rel(j["rest"]) for j in o["jobs"]], [9, 7, 5])
        self.assertEqual([self.rel(j["there"]) for j in o["jobs"]], [11, 9, 7])
        self.assertEqual((self.rel(o["free"]), o["lane"], o["why"]), (0, None, None))
        self.assertEqual([self.rel(v) for v in o["ends"].values()], [11])
        s = self.suggest()["pa"]
        self.assertEqual((s["target"], [j["name"] for j in s["jobs"]], self.rel(s["from"]), self.rel(s["to"])), ("t", ["a5", "a4", "a3"], 11, 6))
        self.assertEqual((s["key"], s["cut"]), ("rebalance:pa:t:o/jobs/q.txt/a5", []))   # 目标与第一行（#109）
        self.assertIn("把 o 上 %s/jobs/q.txt 的 a3、a4、a5 挪到 t（新建同目录清单（独立 QUEUE_STATE/QUEUE_LOGS，见 alerts.md）并 labmon worker add t %s 新清单 --project pa）"
                      % (self.d / "a", self.d / "a"), s["text"])
        self.assertIn("（早 5.0 小时）", s["text"])
        # 真把这 3 行挪过来（t 上新建 pa 的清单）：t 的推演里 a5 何时跑完与建议里的一样（同一份 simulate）
        qb, = self.hosts.queues({"b": ["a%d|true   # est_min=120 vram=20" % i for i in (3, 4, 5)]}, "pa")
        os.makedirs(qb["state"])                                        # tick 里 requests 建的
        self.w.queue_durs([qb])
        r = self.w.prep(self.m.new_req("queue", qb["key"], "pa", q=qb, root=qb["root"], queue=qb["jobs"], **self.m.next_jobs(qb)[0]), self.now, {})
        self.offer([qb], [r])
        plan = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}
        self.assertEqual(plan["a5"]["t1"], s["to"])

    def local_lane(self, lines, name="L"):
        """t 上 pa 自己的一条清单（登记在本机）：返回 (队列, 队首请求)。"""
        (self.d / "a").mkdir(exist_ok=True)
        (self.d / "a" / "jobs").mkdir(exist_ok=True)
        (self.d / "a" / "jobs" / (name + ".txt")).write_text("\n".join(lines) + "\n")
        q = self.m.load_queue({"_slug": name, "root": str(self.d / "a"), "jobs": "jobs/%s.txt" % name, "project": "pa"})
        os.makedirs(q["state"], exist_ok=True)
        self.w.queue_durs([q])
        r = self.w.prep(self.m.new_req("queue", q["key"], "pa", q=q, root=q["root"], queue=q["jobs"], **self.m.next_jobs(q)[0]), self.now, {})
        return q, r

    def test_local_lane_offer(self):
        # #43：t 上 pa 只有一条清单 b0–b5（各 2 小时），一张 46 GiB 的卡还放得下第二条：同机多开一条车道，把队尾 3 行剪过去，
        # 整批从 12 小时后提前到 6 小时后（旧 offers 只看别的主机，同机的不出）
        self.hosts.usage("t", [usage_row("b_old", "pa", self.now - 9000, self.now - 1800, tag="bt", ram_peak=1.0, vram_peak=19000.0, gpus=["GPU-a"])])
        self.w.reload_hist()
        q, r = self.local_lane(["b%d|true   # est_min=120 vram=20 tag=bt" % i for i in range(6)])
        o = self.offer([q], [r])["pa"]
        self.assertTrue(o["local"])
        self.assertEqual([j["name"] for j in o["jobs"]][:3], ["b5", "b4", "b3"])
        self.assertEqual([self.rel(j["rest"]) for j in o["jobs"][:3]], [10, 8, 6])
        s = RB.suggest([{"id": "t", "label": "t", "worker_up": True, "status": {"offers": self.w.offer, "todo": self.w.todo}}], None, self.now)["pa"]
        self.assertEqual(([j["name"] for j in s["jobs"]], self.rel(s["from"]), self.rel(s["to"]), s["local"]), (["b5", "b4", "b3"], 12, 6, True))
        self.assertIn("在 t 上多开一条车道：把 t 上 %s/jobs/L.txt 的 b3、b4、b5 剪到同目录新清单" % (self.d / "a"), s["text"])
        self.assertIn("labmon worker add t %s 新清单 --project pa" % (self.d / "a"), s["text"])
        # 卡吃满了（近 10 分钟 ≥90%）、容器在限流：不出同机的
        self.w.uwin = {"GPU-a": [(self.now - 60 * i, 95) for i in range(5)]}
        self.assertNotIn("pa", self.offer([q], [r]))
        self.w.uwin = {}
        self.w.info = dict(self.w.info, press={"thr": 40.0})
        self.assertIn("pa", self.offer([q], [r]))                       # 一轮的 thr 不算：限流按 thr_step 的这一段（状态的 throttle，#39）
        self.w.thr_since = self.now - 600
        self.assertNotIn("pa", self.offer([q], [r]))

    def test_local_lane_pins_cards_used_in_forecast(self):
        # #43（Codex 审 #63）：两张卡里 GPU-a 吃满了（近 10 分钟 95%）、只有 GPU-b 放：推演只在卡 1 上排新车道，
        # 建议的登记命令要带 --gpus 1，否则真放行按空闲显存可能放到吃满的卡 0
        self.cards(46000.0, 30000.0, total=46000.0)
        self.hosts.usage("t", [usage_row("b_old", "pa", self.now - 9000, self.now - 1800, tag="bt", ram_peak=1.0, vram_peak=19000.0, gpus=["GPU-a"])])
        self.w.reload_hist()
        self.w.uwin = {"GPU-a": [(self.now - 60 * i, 95) for i in range(5)]}
        q, r = self.local_lane(["b%d|true   # est_min=120 vram=20 tag=bt" % i for i in range(6)])
        o = self.offer([q], [r])["pa"]
        self.assertEqual((o["local"], o["gpus"]), (True, [1]))
        s = RB.suggest([{"id": "t", "label": "t", "worker_up": True, "status": {"offers": self.w.offer, "todo": self.w.todo}}], None, self.now)["pa"]
        self.assertTrue(s["local"])
        self.assertIn("新清单 --project pa --gpus 1", s["text"])
        self.cards(46000.0, 30000.0, total=46000.0)
        self.w.uwin = {}                                                  # 两张卡都能放：不限卡，不写 --gpus
        o = self.offer([q], [r])["pa"]
        self.assertIsNone(o["gpus"])

    def test_local_lane_without_duration_asks_for_est(self):
        # #43（Codex 审 #63）：只在本机排队、显存有同 tag 实测、卡也放得下，但任务名没有时长历史又没写 est_min：原推演何时跑完推不出，
        # 照样给一条同机的 nodur，看板出 rebalance:pa:est（旧代码 free 为 None 时整个项目跳过，什么都不出）
        self.hosts.usage("t", [usage_row("b_old", "pa", self.now - 9000, self.now - 1800, tag="bt", ram_peak=1.0, vram_peak=19000.0, gpus=["GPU-a"])])
        self.w.reload_hist()
        q, r = self.local_lane(["n%d|true   # vram=20 tag=bt" % i for i in range(6)])
        o = self.offer([q], [r])["pa"]
        self.assertEqual((o["local"], o["jobs"], o["nodur"]), (True, [], True))
        s = RB.suggest([{"id": "t", "label": "t", "worker_up": True, "status": {"offers": self.w.offer, "todo": self.w.todo}}], None, self.now)["pa"]
        self.assertEqual((s["key"], s["est"]), ("rebalance:pa:est", True))
        self.assertIn("t（同机多开一条车道）接 %s 时没有估时" % o["stop"], s["text"])

    def test_local_lane_skips_hint_only_rows(self):
        # 只有提示值（没有实测）的 GPU 行不作同机来源：同卡并行怕 OOM（同 fit）
        q, r = self.local_lane(["c%d|true   # est_min=120 vram=20" % i for i in range(4)], name="H")
        self.w.reload_hist()
        o = self.offer([q], [r]).get("pa")
        self.assertTrue(o is None or not o["jobs"], o)

    def test_local_lane_room(self):
        # #145：同机多开的 offer 带 room：一张 46 GiB 的卡、每行估 20 GiB（另留 1 GiB）此刻还能再开 2 条；能放的卡近 30 分钟吃满程度 40%。
        # 吃满程度的窗口不满 30 分钟时 busy 为 None（看板不算吃不满）
        self.hosts.usage("t", [usage_row("b_old", "pa", self.now - 9000, self.now - 1800, tag="bt", ram_peak=1.0, vram_peak=19000.0, gpus=["GPU-a"])])
        self.w.reload_hist()
        q, r = self.local_lane(["b%d|true   # est_min=120 vram=20 tag=bt" % i for i in range(6)])
        o = self.offer([q], [r])["pa"]
        self.assertEqual(o["room"], {"busy": None, "lanes": 2})
        self.w.bwin = {"GPU-a": [(self.now - 60 * i, 40) for i in range(30, -1, -1)]}
        self.assertEqual(self.offer([q], [r])["pa"]["room"], {"busy": 40.0, "lanes": 2})
        self.w.bwin = {"GPU-a": [(self.now - 60 * i, 40) for i in range(9, -1, -1)]}      # 只有 10 分钟的样本
        self.assertIsNone(self.offer([q], [r])["pa"]["room"]["busy"])

    def test_cross_host_room(self):
        # #145：跨主机的 offer 同样带 room：t 一张 46 GiB 的空卡，o 上 pa 的行各 20 GiB：此刻 t 能开 2 条
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(6)], run=1)
        self.assertEqual(self.offer()["pa"]["room"]["lanes"], 2)

    def test_gain_threshold_short_batch(self):
        # #43：门槛 max(15 分钟, min(1 小时, 剩余 30%), 剩余 10%)：剩 2 小时要早 36 分钟（旧门槛要 1 小时），剩 20 小时要 2 小时
        t = self.now
        self.assertEqual([RB._need(t + h * self.H, t) for h in (0.5, 1, 2, 5, 20)], [900, 1080, 2160, 3600, 7200])

    def test_no_duration_asks_for_est(self):
        # #43：o 上 pa 排得很晚、t 空着，但挪来的那一行没有估时：推演算不出能提前多少，不给挪法，出一条只给会话的 rebalance:pa:est
        self.origin(["a%d|true   # vram=20" % i for i in range(4)], run=1)
        o = self.offer()["pa"]
        self.assertEqual((o["jobs"], o["stop"], o["nodur"]), ([], "a3", True))
        s = self.suggest()["pa"]
        self.assertEqual((s["key"], s["est"]), ("rebalance:pa:est", True))
        self.assertIn("t 接 a3 时没有估时", s["text"])
        self.assertIn("写 est_min=", s["text"])

    def test_insert_before_dep_row(self):
        # #43：t 上 pa 的清单 r 里第二行写了 after=：挪来的插在它前面（接在后面会被它堵住），建议句写明
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(6)], run=1)
        q, r = self.local_lane(["b0|true   # est_min=60 vram=20", "b1|true   # est_min=60 vram=20 after=b0"], name="r")
        self.offer([q], [r])
        o = next(x for x in self.w.offer if x["project"] == "pa" and not x.get("local"))
        self.assertEqual((o["lane"], o["before"]), ([q["root"], "jobs/r.txt"], "b1"))
        s = self.suggest()["pa"]
        if not s.get("local"):
            self.assertIn("插在 %s/jobs/r.txt 里 b1 前面" % q["root"], s["text"])

    def test_insert_before_dep_row_not_ahead_of_own_dep(self):
        # #43（Codex 审 #63 第二轮）：挪来的 a5 写了 after=b1，而 b1 就是目标清单里第一条写了依赖的行：插在 b1 前面会成环（a5 等 b1、b1 排在 a5 后面），
        # 所以不插、接在末尾
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(5)] + ["a5|true   # est_min=120 vram=20 after=b1"], run=1)
        q, r = self.local_lane(["b0|true   # est_min=60 vram=20", "b1|true   # est_min=60 vram=20 after=b0"], name="r")
        self.offer([q], [r])
        o = next(x for x in self.w.offer if x["project"] == "pa" and not x.get("local"))
        self.assertEqual((o["lane"], o["before"]), ([q["root"], "jobs/r.txt"], None))
        self.assertEqual(o["jobs"][0]["name"], "a5")

    def test_insert_before_dep_row_not_ahead_of_indirect_dep(self):
        # #43（Codex 审 #63 第三轮）：a5 写 after=x，另一条本机清单上的 x 写 after=b1：a5 间接等 b1，插在 b1 前面同样成环，接在末尾
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(5)] + ["a5|true   # est_min=120 vram=20 after=x"], run=1)
        q, r = self.local_lane(["b0|true   # est_min=60 vram=20", "b1|true   # est_min=60 vram=20 after=b0"], name="r")
        (self.d / "a" / "jobs" / "s.env").write_text("QUEUE_STATE=state_s\n")      # 另一条清单：状态目录各写各的
        q2, r2 = self.local_lane(["x|true   # est_min=60 vram=20 after=b1"], name="s")
        self.w.queue_durs([q, q2])                                        # local_lane 每次只登记它那一条
        self.offer([q, q2], [r, r2])
        o = next(x for x in self.w.offer if x["project"] == "pa" and not x.get("local"))
        self.assertEqual(o["before"], None)

    def test_borrowed_unstoppable_keepalive_card_cannot_take(self):
        # #45：t 是借来只给 pa 用的，唯一的卡上有对方另起、ka.sh 停不了的保活（只占 6 GiB）：真放行一直不放这张卡，t 的推演也不放，
        # 所以接不了 o 上的行，只写原因（旧推演清空了 owner，按剩下的 40 GiB 报能接）
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(4)], run=1)
        self.w.ovr = [{"kind": "guest", "target": "pa", "t": 0}]
        self.w.other = {"vram": {"GPU-a": 6000.0}, "ram": 1.0, "cpu": 0.5, "ka": {"GPU-a": [5300]}, "gid": {"GPU-a": {5300}}, "ka_cpu": 0.0}
        self.w.guest_scan(self.now)
        o = self.offer()["pa"]
        self.assertEqual((o["jobs"], o["stop"], o["why"]), ([], "a3", "一直排不上，显存不够（卡 0 有停不了的保活）"))
        self.assertEqual(self.suggest()["pa"]["why"], ["t 上本项目没活，接不了 a3：一直排不上，显存不够（卡 0 有停不了的保活）"])

    def test_move_duration_by_card_concurrency(self):
        # #82 审查阻塞：挪来的行与别处的推演同口径，按开跑时同卡的并行数估时。同类记录：单跑 20 分钟、并行 6 条 60 分钟；
        # t 的卡上已有 5 条在跑（挪来的开跑时是第 6 条）：挪来的 m_s9 约 60 分钟跑完，不是按单跑的 20 分钟
        self.hosts.usage("t", [usage_row("m_s1", "pa", self.now - 7200, self.now - 7200 + 1200, conc=1.0, gpus=["GPU-a"]),
                               usage_row("m_s2", "pa", self.now - 3600, self.now - 3600 + 3600, conc=6.0, gpus=["GPU-a"])])
        self.w.reload_hist()
        self.w.running = {"r%d" % i: {"key": "r%d" % i, "name": "y_s%d" % i, "project": "px", "t0": self.now, "gpus": ["GPU-a"],
                                      "est": {"ram": 1.0, "vram": 0.0, "cpus": 1}, "use": {}} for i in range(5)}
        self.origin(["m_s%d|true   # vram=1" % i for i in range(6, 10)], run=1, step=3)
        o = self.offer()["pa"]
        self.assertEqual(self.rel(o["jobs"][0]["end"]), 1.0)

    def test_appends_to_existing_lane(self):
        # t 上已有 pa 的清单（同一目录、还要 1 小时）：挪来的接在它后面（不另开车道），建议写明接在哪条清单后面
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(6)], run=1)
        (self.d / "a" / "jobs" / "r.txt").write_text("b0|true   # est_min=60 vram=20\n")
        qb = self.m.load_queue({"_slug": "r", "root": str(self.d / "a"), "jobs": "jobs/r.txt", "project": "pa"})
        os.makedirs(qb["state"], exist_ok=True)                         # tick 里 requests 建的
        self.w.queue_durs([qb])
        r = self.w.prep(self.m.new_req("queue", qb["key"], "pa", q=qb, root=qb["root"], queue=qb["jobs"], **self.m.next_jobs(qb)[0]), self.now, {})
        o = self.offer([qb], [r])["pa"]
        self.assertEqual((o["lane"], self.rel(o["free"])), ([qb["root"], "jobs/r.txt"], 1))
        self.assertEqual([self.rel(j["end"]) for j in o["jobs"][:2]], [3, 5])
        self.assertIn("接在 %s/jobs/r.txt 后面" % qb["root"], self.suggest()["pa"]["text"])

    def test_cannot_move_reasons(self):
        # 挪不了的只写原因（页面上），不给建议：显存放不下、依赖不知道何时满足、借来的主机约定前跑不完、借来的主机只给别的项目用；
        # 挪不动的那一行在 stop（与具体某行无关的为 None），看板拼成“t 上本项目没活，接不了 X：原因”（#25 B）
        cases = [
            (["a%d|true   # est_min=120 vram=50" % i for i in range(4)], [], "a3", "一直排不上，放不下（要的比卡的显存还大）"),
            (["a0|true   # est_min=120", "a1|true   # est_min=120", "a2|true   # est_min=120 after=nowhere"], [], "a2", "a2 等的 nowhere 跑不成或不知道何时跑完"),
            (["a%d|true   # est_min=120" % i for i in range(4)], [{"kind": "deadline", "target": "borrow", "at": self.now + 1800}], "a3", "一直排不上，截止前跑不完"),
            (["a%d|true   # est_min=120" % i for i in range(4)], [{"kind": "guest", "target": "pb"}], None, "借来的主机只给 pb 用"),
        ]
        for i, (lines, ovr, stop, why) in enumerate(cases):
            with self.subTest(why=why):
                self.origin(lines, run=1, name="c%d" % i)
                self.w.ovr = ovr
                o = self.offer()["pa"]
                self.assertEqual((o["jobs"], o["stop"], o["why"]), ([], stop, why))
                s = self.suggest()["pa"]
                self.assertNotIn("key", s)
                self.assertEqual(s["why"], ["t 上本项目没活，接不了%s：%s" % (" " + stop if stop else "", why)])

    def test_hold_and_soon_not_moved(self):
        # 队尾是占位任务、原处 10 分钟内就开跑的都不挑
        self.origin(["a0|true   # est_min=120", "a1|true   # est_min=120", "hold_x|true   # gpus=0 est_min=60"], run=1)
        o = self.offer()["pa"]
        self.assertEqual((o["jobs"], o["why"]), ([], "o 上 jobs/q.txt 的队尾 hold_x 是占位任务，不挪"))
        self.origin(["b0|true   # est_min=120", "b1|true   # est_min=120"], run=0.1, host="o", name="b")
        self.assertIn("10 分钟内就开跑", self.offer()["pa"]["why"])

    def test_stale_or_stopped_origin(self):
        # 那台状态过期或 worker stop 过（含已归还）：不当来源
        self.origin(["a%d|true   # est_min=120" % i for i in range(4)], run=1, age=self.m.STATUS_STALE_S + 60)
        self.assertEqual(self.offer(), {})
        self.origin(["b%d|true   # est_min=120" % i for i in range(4)], run=1, stopped=True, name="b")
        self.assertEqual(self.offer(), {})

    def test_same_name_rows(self):
        # 阻塞 1：两台上 pa 的清单队尾都叫 dup，t 是借来的、约定 3 小时后还，只来得及跑一个：挪来的按在车道里的位置认，不按名字（以前 StopIteration，
        # worker 退出、拉起后反复崩）；第二个 dup 写明挪不来的原因
        for h in ("o", "o2"):                                                # 同一目录下的两条清单（同一种环境，一批里能一起挪）
            self.origin(["x|true   # est_min=120", "dup|true   # est_min=120"], run=1, host=h, name=h, root="o" if h == "o2" else None)
        self.w.ovr = [{"kind": "deadline", "target": "borrow", "at": self.now + 3 * self.H}]
        o = self.offer()["pa"]
        self.assertEqual([(j["host"], j["name"]) for j in o["jobs"]], [("o", "dup")])
        self.assertEqual(self.rel(o["jobs"][0]["end"]), 2)
        self.assertTrue(o["stop"] == "dup" and "截止前跑不完" in o["why"], o)

    def test_offers_error_isolated(self):
        # 算 offers 出错只丢掉这一轮的 offers、记一行日志（同一个错只记一次），推演照常写 plan，不让 worker 退出
        self.origin(["a%d|true   # est_min=120" % i for i in range(4)], run=1)
        qb, = self.hosts.queues({"b": ["b0|true   # est_min=60"]}, "pa")
        os.makedirs(qb["state"])
        self.w.queue_durs([qb])
        r = self.w.prep(self.m.new_req("queue", qb["key"], "pa", q=qb, root=qb["root"], queue=qb["jobs"], **self.m.next_jobs(qb)[0]), self.now, {})
        self.w.offer = [{"project": "old"}]
        logs = []
        with mock.patch.object(self.w, "offers", side_effect=RuntimeError("坏了")), mock.patch.object(self.w, "wlog", logs.append):
            self.offer([qb], [r])
            self.offer([qb], [r])
        self.assertEqual(self.w.offer, [])
        self.assertEqual([j["name"] for ln in self.w.plan["lanes"] for j in ln["jobs"]], ["b0"])
        self.assertEqual(logs, ["算能接别处的任务出错：RuntimeError('坏了')"])

    def test_deps_by_dep_state(self):
        # 阻塞 2：写了 after= 的行按 dep_state 同一口径（别的主机的 todo 与 plan、各主机用量记录）判依赖，接收方本机没有依赖时也一样：
        # 被等的正在 o 上跑（1 小时后完）、早已跑完的照常挪；跑失败的不挪，原因写跑不成
        lines = ["a0|true   # est_min=120", "a1|true   # est_min=120", "a2|true   # est_min=120", "a3|true   # est_min=120 after=%s"]
        self.origin([lines[0], lines[1], lines[2], lines[3] % "a0"], run=1)
        o = self.offer()["pa"]
        self.assertEqual(([j["name"] for j in o["jobs"]][:2], self.rel(o["jobs"][0]["end"])), (["a3", "a2"], 3))      # a3 等 a0（1 小时后完）：接来后 1 小时开跑
        self.hosts.usage("o", [{"project": "pa", "name": "z", "rc": "0", "t0": self.now - 7200, "t1": self.now - 3600, "ram_peak": 1.0}])
        self.w.reload_hist()
        self.origin([lines[0], lines[1], lines[2], lines[3] % "z"], run=1, name="b")
        self.assertEqual(self.offer()["pa"]["jobs"][0]["name"], "a3")
        self.hosts.usage("o", [{"project": "pa", "name": "z", "rc": "1", "t0": self.now - 3000, "t1": self.now - 1800, "ram_peak": 1.0}])
        self.w.reload_hist()
        self.origin([lines[0], lines[1], lines[2], lines[3] % "z"], run=1, name="c")
        o = self.offer()["pa"]
        self.assertEqual(o["jobs"], [])
        self.assertEqual(o["stop"], "a3")
        self.assertIn("z", o["why"])

    def test_waited_on_not_moved(self):
        # 别处的行写了 after= 等着队尾这一行：挪走后它何时开始会变，不挪
        self.origin(["a%d|true   # est_min=120" % i for i in range(4)], run=1,
                    extra_todo=[{"project": "pb", "root": None, "queue": None, "jobs": ["w"], "deps": {"w": [["pa", "a3"]]}, "held": None}])
        o = self.offer()["pa"]
        self.assertEqual((o["jobs"], o["why"]), ([], "a3 有 w 写了 after= 等着它，不挪"))

    def cross(self, queues, reqs, project="pa"):
        """t 推演一遍后 project 的跨主机那一项 offer（同机的另列，offer() 按项目合并时会盖掉它）。"""
        self.offer(queues, reqs)
        return next(x for x in self.w.offer if x["project"] == project and not x.get("local"))

    def test_local_summary_waiting_on_origin_rows(self):
        # #167：o 上 pa 的 a0–a5（各 2 小时，11 小时后跑完）；t 上 pa 只有一条同目录的 CPU 清单，汇总行 sum_x after= 等着 o 上这 6 行。
        # 以前 t 上本项目“何时跑完”（free）被 sum_x 钉在 11 小时后，o 那条不晚于它，一行不挑；队尾的行又都有 sum_x 等着，挪不动。
        # sum_x 在 t 上、本项目、挪来后推演里跟着重排（own 算进去）：照常挪，sum_x 跟着提前
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(6)], run=1)
        q, r = self.local_lane(["sum_x|true   # gpus=0 est_min=10 after=%s" % ",".join("a%d" % i for i in range(6))], name="s")
        o = self.cross([q], [r])
        self.assertEqual((o["lane"], o["before"]), ([q["root"], "jobs/s.txt"], "sum_x"))
        self.assertEqual([j["name"] for j in o["jobs"]], ["a5", "a4", "a3"])
        self.assertEqual([self.rel(j["own"]) for j in o["jobs"]], [9.17, 7.17, 6.17])   # sum_x 等 o 上剩下的与挪来的都跑完
        s = self.suggest()["pa"]
        self.assertEqual((s["target"], [j["name"] for j in s["jobs"]], self.rel(s["from"]), self.rel(s["to"])), ("t", ["a5", "a4", "a3"], 11.17, 6.17))
        self.assertIn("插在 %s/jobs/s.txt 里 sum_x 前面" % q["root"], s["text"])

    def test_local_waiter_only_partly_late(self):
        # #167：sum_x 只等 a3（7 小时后跑完）：free 是 7 小时 10 分，以前挑到 o 剩下的不晚于它（a5、a4）就停；a3 有 sum_x 等着也不挑。
        # 现在 a3 照挑（sum_x 在 t 上、本项目，跟着重推）：整批到 6 小时 10 分。别的项目在 t 上等着 a3 的照旧不挪（它何时开始不进 own）
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(6)], run=1)
        q, r = self.local_lane(["sum_x|true   # gpus=0 est_min=10 after=a3"], name="s")
        o = self.cross([q], [r])
        self.assertEqual([j["name"] for j in o["jobs"]], ["a5", "a4", "a3"])
        self.assertEqual(self.rel(self.suggest()["pa"]["to"]), 6.17)
        (self.d / "pb" / "jobs").mkdir(parents=True)
        (self.d / "pb" / "jobs" / "w.txt").write_text("w|true   # gpus=0 est_min=10 after=pa/a3\n")
        qw = self.m.load_queue({"_slug": "w", "root": str(self.d / "pb"), "jobs": "jobs/w.txt", "project": "pb"})
        os.makedirs(qw["state"], exist_ok=True)
        self.w.queue_durs([q, qw])
        rw = self.w.prep(self.m.new_req("queue", qw["key"], "pb", q=qw, root=qw["root"], queue=qw["jobs"], **self.m.next_jobs(qw)[0]), self.now, {})
        o = self.cross([q, qw], [r, rw])
        self.assertEqual([j["name"] for j in o["jobs"]], ["a5", "a4"])
        self.assertEqual(o["why"], "a3 有 w 写了 after= 等着它，不挪")

    def test_local_waiter_on_trapped_rows(self):
        # #167：o 上 a0–a6 被续租截止挡住、推演里没有（trapped），t 上的 sum_x after= 等它们，t 的推演停在依赖上（stuck_dep）、本项目何时跑完说不出。
        # 以前整个项目只写“推演不出何时跑完”；现在照挪：7 行都挪过来后 sum_x 说得出，整批 3 小时 40 分跑完（原处推不出，from 为 None）
        self.origin(["a%d|true   # est_min=30" % i for i in range(7)], held="deadline", overrides=[{"kind": "deadline", "at": self.now + 1800}])
        q, r = self.local_lane(["sum_x|true   # gpus=0 est_min=10 after=%s" % ",".join("a%d" % i for i in range(7))], name="s")
        o = self.cross([q], [r])
        self.assertEqual((len(o["jobs"]), o["free"], o["why"]), (7, None, None))
        self.assertEqual([self.rel(j["own"]) for j in o["jobs"]], [None] * 6 + [3.67])
        s = self.suggest()["pa"]
        self.assertEqual((len(s["jobs"]), s["from"], self.rel(s["to"])), (7, None, 3.67))

    def test_trapped_origin_and_renewing_receiver(self):
        # 维护者 11-08 定：原处被续租截止（或 drain）挡住、在原处跑不了的照常能挪，跑不了的清单一次至多挑 MOVE_TRAP_MAX 行（超过 MOVE_MAX）；
        # 接收方自己在预备续租（续租截止）时不接
        ovr = [{"kind": "deadline", "at": self.now + 1800}]
        self.origin(["a%d|true   # est_min=30" % i for i in range(7)], held="deadline", overrides=ovr)
        o = self.offer()["pa"]
        self.assertEqual(len(o["jobs"]), 7)
        self.assertEqual(list(o["ends"].values()), [None])
        self.assertEqual(self.rel(o["jobs"][-1]["end"]), 3.5)
        s = self.suggest()["pa"]
        self.assertEqual((len(s["jobs"]), s["from"], self.rel(s["to"])), (7, None, 3.5))
        self.origin(["a%d|true   # est_min=30" % i for i in range(7)], held="drain", overrides=[{"kind": "drain"}], name="b")
        self.assertEqual(len(self.offer()["pa"]["jobs"]), 7)
        self.w.ovr = [{"kind": "deadline", "at": self.now + 86400}]
        o = self.offer()["pa"]
        self.assertEqual(o["jobs"], [])
        self.assertTrue(o["why"].startswith("这台在预备续租（续租截止"), o["why"])

    def test_threshold_and_hysteresis(self):
        # o：a0 还要 3 小时、a1 50 分钟：挪 a1 早 50 分钟，不到 1 小时不建议；报过同一建议的，降到阈值一半以下才收。
        # t 上有任务在跑（不空着：空着时按行比，a1 早 3 小时就报，#62）
        self.busy()
        self.origin(["a0|true   # est_min=180", "a1|true   # est_min=50"], run=3, step=50 / 60)
        self.offer()
        self.assertEqual(self.suggest(), {})
        self.assertEqual(self.suggest({"pa": {"key": "rebalance:pa:t:o/jobs/q.txt/a1"}})["pa"]["key"], "rebalance:pa:t:o/jobs/q.txt/a1")
        # 整批还要 21 小时：挪一行早 1.5 小时，不到剩余的 10%（2.1 小时）不建议；早 3 小时的建议
        job = {"host": "o", "root": "/r", "queue": "q.txt", "name": "x", "there": self.now + 21 * self.H, "end": self.now + 1.5 * self.H, "own": self.now}
        o = {"project": "pa", "lane": None, "free": self.now, "ends": {"o|/r|q.txt": self.now + 21 * self.H}, "why": None,
             "jobs": [dict(job, rest=self.now + 19.5 * self.H)]}
        self.w.offer = [o]
        self.assertEqual(self.suggest(), {})
        self.w.offer = [dict(o, jobs=[dict(job, rest=self.now + 18 * self.H)])]
        self.assertEqual(self.rel(self.suggest()["pa"]["to"]), 18)

    def test_key_stable_across_rounds(self):
        # 阻塞 3：两台一样空的接收方 B、C 各约 2 分钟重算一次、相位不同，谁的完工早每轮都可能换（差一分钟）；原处两条清单的预计结束也在漂、
        # 第一行跟着换。目标沿用上一轮的（差不到 STICK_S）；key 带挪法（目标与第一行，#109）：两种挪法来回换，各叫醒一次，之后不再叫醒（REWAKE_S，_new_alerts 同 labmon wait）
        from labmon.waits import _new_alerts
        H, now = self.H, self.now

        def off(d, first):
            js = [{"host": "o", "root": "/r", "queue": "jobs/%s.txt" % first, "name": first, "there": now + 10 * H, "rest": now + H,
                   "end": now + 2 * H + d, "own": now}]
            return {"project": "pa", "lane": None, "free": now, "ends": {"o|/r|jobs/%s.txt" % first: now + 10 * H}, "jobs": js, "why": None}
        prev, keys, targets, woke = None, [], [], []
        sf = self.d / "wait.json"
        for i in range(6):
            b, c = (0, 60) if i % 2 else (60, 0)
            first = "x" if i % 3 else "y"
            hosts = [{"id": "B", "label": "B", "worker_up": True, "status": {"offers": [off(b, first)]}},
                     {"id": "C", "label": "C", "worker_up": True, "status": {"offers": [off(c, first)]}}]
            prev = RB.suggest(hosts, prev, now)
            keys.append(prev["pa"]["key"])
            targets.append(prev["pa"]["target"])
            woke += _new_alerts(sf, {prev["pa"]["key"]: prev["pa"]["text"]})
        tg = targets[0]
        want = {f"rebalance:pa:{tg}:o/jobs/{n}.txt/{n}" for n in "xy"}
        self.assertEqual((set(keys), set(targets), set(woke), len(woke)), (want, {tg}, want, 2))
        # 另一台明显更好（早 STICK_S 以上）才换过去；换了目标是新的挪法，叫醒一次
        hosts = [{"id": "B", "label": "B", "worker_up": True, "status": {"offers": [off(0, "x")]}},
                 {"id": "C", "label": "C", "worker_up": True, "status": {"offers": [off(0, "x")]}}]
        other = "B" if tg == "C" else "C"
        hosts[0 if other == "B" else 1]["status"]["offers"][0]["jobs"][0]["end"] -= H
        s = RB.suggest(hosts, prev, now)["pa"]
        self.assertEqual((s["target"], _new_alerts(sf, {s["key"]: s["text"]})), (other, [f"rebalance:pa:{other}:o/jobs/x.txt/x"]))

    def test_key_follows_move(self):
        # #109：挪法建议出现 → 消失 → 换了挪法（别的清单的队尾）再出现，labmon wait 要叫醒（以前 key 只按项目，6 小时内再出现不叫醒）；
        # 同一挪法推演时刻在抖、多挪少挪一行都不重报；一直在场时换成别的清单同样叫醒；会话照做剪掉队尾后又建议接着挪，第一行换了，也叫醒
        from labmon.waits import _new_alerts
        H, now, sf = self.H, self.now, self.d / "wait109.json"

        def hosts(q, names, d=0):
            js = [{"host": "o", "root": "/r", "queue": q, "name": n, "there": now + 10 * H, "rest": now + (8 - i) * H,
                   "end": now + (2 + i) * H + d, "own": now} for i, n in enumerate(names)]
            return [{"id": "B", "label": "B", "worker_up": True,
                     "status": {"offers": [{"project": "pa", "lane": None, "free": now, "ends": {f"o|/r|{q}": now + 10 * H}, "jobs": js, "why": None}]}}]
        prev, woke = None, []

        def rnd(hs, t=now):
            nonlocal prev
            prev = RB.suggest(hs, prev, t)
            cur = {prev["pa"]["key"]: prev["pa"]["text"]} if prev.get("pa", {}).get("key") else {}
            new = _new_alerts(sf, cur, t)
            woke.append(new)
            return prev.get("pa", {}).get("key")
        k1 = rnd(hosts("jobs/a.txt", ["a9", "a8"]))
        self.assertEqual(k1, "rebalance:pa:B:o/jobs/a.txt/a9")
        rnd(hosts("jobs/a.txt", ["a9", "a8", "a7"], d=120), now + 120)       # 推演在抖、多挪一行：key 不变，不叫醒
        rnd([], now + 240)                                                   # 消失
        rnd(hosts("jobs/a.txt", ["a9"], d=-60), now + 360)                   # 同一挪法 6 小时内再出现：不叫醒
        k2 = rnd(hosts("jobs/b.txt", ["b5", "b4"]), now + 480)              # 一直在场、换了清单：叫醒
        rnd([], now + 600)
        k3 = rnd(hosts("jobs/b.txt", ["b3", "b2"]), now + 720)              # 照做剪掉了 b5、b4，又建议接着挪：第一行换了，叫醒
        self.assertEqual(woke, [[k1], [], [], [], [k2], [], [k3]])
        self.assertEqual((k2, k3), ("rebalance:pa:B:o/jobs/b.txt/b5", "rebalance:pa:B:o/jobs/b.txt/b3"))

    def test_why_when_batch_unknown(self):
        # 整批推不出（原处有跑不了的、这台又接不了）：原因不说“没有本项目的任务”
        hosts = [{"id": "t", "label": "t", "worker_up": True,
                  "status": {"offers": [{"project": "pa", "lane": None, "free": self.now + 3 * self.H, "ends": {"o|/r|jobs/q.txt": None}, "jobs": [], "why": "放不下"}]}}]
        self.assertEqual(RB.suggest(hosts, None, self.now)["pa"]["why"], ["t 接不了：放不下"])

    def test_borrow_cut_lane(self):
        # o 是借来的主机，pa 的清单被约定归还挡住（推演里没有它）：在原处跑不了（there 为 None），整批何时跑完推不出；挪完才推得出，照样建议，
        # 并标出这批来自约定挡住的清单（cut）：由 borrow_cut 告警带上这句，rebalance 不再报
        from labmon import borrow as BW
        ovr = [{"kind": "deadline", "target": "borrow", "at": self.now + 1800}]
        self.origin(["a%d|true   # est_min=60" % i for i in range(3)], held="deadline", overrides=ovr)
        o = self.offer()["pa"]
        self.assertEqual([(j["name"], j["there"]) for j in o["jobs"]], [("a2", None), ("a1", None), ("a0", None)])
        self.assertEqual(list(o["ends"].values()), [None])
        st = json.loads((self.hosts.home / "hosts" / "o" / "status.json").read_text())
        s = self.suggest(extra=[{"id": "o", "label": "o（借 X）", "worker_up": False, "status": st, "borrow": {"late": BW.late_jobs(st)}}])["pa"]
        self.assertEqual(([j["name"] for j in s["jobs"]], s["from"], self.rel(s["to"])), (["a2", "a1", "a0"], None, 3))
        self.assertEqual(s["cut"], ["o|%s|jobs/q.txt" % (self.d / "a")])
        self.assertIn("现在有任务在原处跑不了", s["text"])

    # ---- #25 ----
    def busy_guest(self, w, target="pa"):
        """把 w 当成借来的主机：只给 target 用，对方的内存此刻超出预留（guest_block 为真）。"""
        w.ovr = [{"kind": "guest", "target": target}]
        w.back_last, w.back = {"ram": self.now}, {"ram": "对方的内存超出预留"}

    def test_guest_busy_lane_still_planned(self):
        # #25 A1：借来的主机 o 上对方此刻超出预留（guest_block，真放行照旧挡住）：推演照常排这条清单（此刻才有的原因不模拟），
        # 队首 t0≈现在，t 不建议挪它（以前 o 的推演整条丢掉，t 把整条当“原处跑不了”、连队首一起挪，队首随即在原处放行）
        q, = self.hosts.queues({"a": ["a%d|true   # est_min=120 vram=20" % i for i in range(3)]}, "pa")
        os.makedirs(q["state"])
        o = self.hosts.worker("o")
        o.info = dict(o.info, gpus=[{"i": 0, "uuid": "GPU-o", "name": "A", "total": 46000.0, "used": 0.0, "free": 46000.0, "util": 0.0}])
        self.busy_guest(o)
        o.queue_durs([q])
        r = o.prep(self.m.new_req("queue", q["key"], "pa", q=q, root=q["root"], queue=q["jobs"], **self.m.next_jobs(q)[0]), self.now, {})
        self.assertEqual(r["held"][0], "guest")
        o.list_state([q], [r])
        o.forecast([q], [r], {}, self.now, self.m.POLICY)
        plan = {j["name"]: j for ln in o.plan["lanes"] for j in ln["jobs"]}
        self.assertEqual(sorted(plan), ["a0", "a1", "a2"])
        self.assertLess(plan["a0"]["t0"] - self.now, 60)
        self.hosts.status("o", plan=o.plan, todo=o.todo, overrides=o.ovr,
                          waiting=[{"kind": "queue", "queue": q["jobs"], "root": q["root"], "project": "pa", "name": "a0", "why": "超出预留", "held": "guest"}])
        off = self.offer()["pa"]
        self.assertNotIn("a0", [j["name"] for j in off["jobs"]])
        self.assertIn("a0 10 分钟内就开跑", off["why"])
        # “只给别的项目用”是持久的挡法：推演照旧不排
        self.busy_guest(o, target="pb")
        o.back_last, o.back = {}, {}
        r = o.prep(self.m.new_req("queue", q["key"], "pa", q=q, root=q["root"], queue=q["jobs"], **self.m.next_jobs(q)[0]), self.now, {})
        o.plan_key = None
        o.forecast([q], [r], {}, self.now, self.m.POLICY)
        self.assertEqual([j["name"] for ln in o.plan["lanes"] for j in ln["jobs"]], [])

    def test_unknown_lane_not_moved(self):
        # #25 A2：推演里没有、等待项也没有 held 的清单（读不了状态目录、队列没出请求）说不出原处为什么跑不了：不挪、整批推不出
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(4)], in_plan=False)
        o = self.offer()["pa"]
        self.assertEqual((o["jobs"], list(o["ends"].values())), ([], [None]))
        self.assertIn("推演里没有", o["why"])
        self.assertNotIn("key", self.suggest().get("pa", {}))

    def test_stale_origin_batch_unknown(self):
        # #25 第 8 条：o2 的 worker 不在（状态过了 STATUS_STALE_S、没 worker stop，DEP_STALE_S 内）：它的清单整条看不见，整批推不出、不建议。
        # t 上有任务在跑（空着时跳过 o2 那条、按行比，见 test_idle_receiver_skips_unknown_lane，#62）
        self.busy()
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(6)], run=1)
        self.origin(["b%d|true   # est_min=120 vram=20" % i for i in range(2)], run=1, host="o2", name="b", age=self.m.STATUS_STALE_S + 60)
        o = self.offer()["pa"]
        self.assertIn(None, list(o["ends"].values()))
        self.assertNotIn("key", self.suggest().get("pa", {}))

    def test_returned_origin_not_unknown(self):
        # #25 非阻塞 1（维护者 11-09 定）：o2 是已归还（host return）或平台已关机的自用主机（看板下发的 returned.json 里有它）：
        # 它没 worker stop、状态在 DEP_STALE_S 内，以前清单记 unknown、一天内整批推不出、不出建议；现在不挡。只是暂时不在的仍然挡（上一条用例）
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(6)], run=1)
        self.origin(["b%d|true   # est_min=120 vram=20" % i for i in range(2)], run=1, host="o2", name="b", age=self.m.STATUS_STALE_S + 60)
        Path(self.w.p.dir, "returned.json").write_text(json.dumps({"hosts": ["o2"]}))
        o = self.offer()["pa"]
        self.assertNotIn(None, list(o["ends"].values()))
        self.assertTrue(o["jobs"])
        self.assertIn("key", self.suggest()["pa"])
        self.assertIn("o2", [h for h, _, _, _ in self.w.peer_todo])          # 依赖那边照旧：没 stop 过的主机还会跑

    def test_rows_missing_from_list(self):
        # #25 第 2 条：todo 里有、清单文件里没有的行（刚剪过）不挪；清单读不了的也不挪（以前按缺省资源提示当候选）
        q = self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(4)], run=1)
        Path(q["jobs_path"]).write_text("".join("a%d|true   # est_min=120 vram=20\n" % i for i in range(3)))
        o = self.offer()["pa"]
        self.assertEqual(o["jobs"], [])
        self.assertIn("a3 不在", o["why"])
        os.rename(q["jobs_path"], q["jobs_path"] + ".x")
        o = self.offer()["pa"]
        self.assertEqual(o["jobs"], [])
        self.assertIn("读不到", o["why"])

    def test_same_name_first_row(self):
        # #43 复核非阻塞 1：同一清单里同名的行按名字取资源提示时取第一条（worker 跑的是第一条），以前取最后一条（vram=60 放不下 46 GiB 的卡）
        self.origin(["a0|true   # est_min=120 vram=20", "a1|true   # est_min=120 vram=20", "a2|true   # est_min=120 vram=20", "a2|true   # est_min=120 vram=60"], run=1)
        self.assertIn("a2", [j["name"] for j in self.offer()["pa"]["jobs"]])

    def test_pause_beats_drain_in_todo(self):
        # #25 第 4 条：主机 drain 又暂停了本项目：todo 的 held 写 pause（用户有意停的），offers 不列；以前按指令先后写 drain、当成可挪
        q, = self.hosts.queues({"a": ["a0|true   # est_min=120"]}, "pa")
        os.makedirs(q["state"])
        self.w.ovr = [{"kind": "drain"}, {"kind": "pause", "target": "pa"}]
        self.w.queue_durs([q])
        self.w.list_state([q])
        self.assertEqual(self.w.todo[0]["held"], "pause")

    def test_receiver_guest_busy_still_offers(self):
        # #25 第 1 条：接收方 t 是借来的主机、对方此刻超出预留：几小时后接不接得了不看它（推演也不模拟），照常给挪法；
        # 以前 offers 只写原因、建议消失一轮再出现又叫醒一次
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(6)], run=1)
        self.busy_guest(self.w)
        o = self.offer()["pa"]
        self.assertEqual(len(o["jobs"]), 3)                              # 第 3 行起挪来的比原处剩下的晚跑完（moved_past）
        self.assertIsNone(o["why"])

    def test_offers_error_keeps_last(self):
        # #25 第 1 条：offers 出错时沿用上一次的（最多 STATUS_STALE_S），免得建议消失一轮再出现；再久就清空
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(6)], run=1)
        good = self.offer()
        self.assertIn("pa", good)
        with mock.patch.object(self.w, "offers", side_effect=RuntimeError("坏了")), mock.patch.object(self.w, "wlog"):
            self.assertEqual(self.offer(), good)
            self.now = self.hosts.advance(self.m.STATUS_STALE_S + 1)
            self.assertEqual(self.offer(), {})

    def test_dep_stuck_origin_not_trapped(self):
        # #183：o 上 pa 的 b1 写了 after=x1，x1 在 t 自己的清单里。o 读到的 t 的状态里 todo 已有 x1、推演里还没有它（两边清单刚改、
        # 对方的推演还没跟上；两台的 after= 交错成链时，一台一轮没算出的依赖时刻会沿着链来回传几轮），o 的推演停在 b1（stuck：等的 x1 不知道何时跑完）。
        # t 自己推得出 x1 何时跑完：以前 t 把 o 那条清单当“原处跑不了”（trapped），挪 b1 过来、原处整批“推不出”，叫醒会话去挪（11-10 23:19 a1）；
        # 现在停在依赖上的清单记为不知道：不挪、整批推不出，原因写依赖（页面上一句，不叫醒）
        now = self.now
        qx, = self.hosts.queues({"x": ["x0|true   # est_min=60 vram=20", "x1|true   # est_min=60 vram=20"]}, "pa")
        qb, = self.hosts.queues({"b": ["b0|true   # est_min=600 vram=20", "b1|true   # est_min=60 vram=20 after=x1"]}, "pa")
        for q in (qx, qb):
            os.makedirs(q["state"])
        self.hosts.status("t", todo=[{"project": "pa", "root": qx["root"], "queue": qx["jobs"], "jobs": ["x0", "x1"], "deps": {}, "held": None}])
        o = self.hosts.worker("o")
        o.info = dict(o.info, gpus=[{"i": 0, "uuid": "GPU-o", "name": "A", "total": 46000.0, "used": 0.0, "free": 46000.0, "util": 0.0}])
        o.queue_durs([qb])
        r = self.m.new_req("queue", qb["key"], "pa", q=qb, root=qb["root"], queue=qb["jobs"], **self.m.next_jobs(qb)[0])
        o.dep_state([qb], now, [r])
        r = o.prep(r, now, {})
        o.forecast([qb], [r], {}, now, self.m.POLICY)
        ln, = o.plan["lanes"]
        self.assertEqual(([j["name"] for j in ln["jobs"]], ln["stuck"], ln["stuck_dep"]), (["b0"], "b1 等的 x1 跑不成或不知道何时跑完", "b1"))
        self.hosts.status("o", plan=o.plan, todo=o.todo,
                          queues=[{"root": qb["root"], "jobs": qb["jobs"], "gpus": None, "project": "pa", "stop": "boundary", "empty": False, "dur": {}}])
        self.w.queue_durs([qx])
        rt = self.w.prep(self.m.new_req("queue", qx["key"], "pa", q=qx, root=qx["root"], queue=qx["jobs"], **self.m.next_jobs(qx)[0]), now, {})
        off = self.offer([qx], [rt])["pa"]
        self.assertEqual((off["jobs"], list(off["ends"].values())), ([], [None]))
        self.assertIn("b1 等的 x1 跑不成或不知道何时跑完", off["why"])
        s = self.suggest()["pa"]
        self.assertNotIn("key", s)
        self.assertIn("等的 x1", s["why"][0])

    def test_why_sentence(self):
        # #25 B：原因句由看板拼：“t 上本项目没活，接不了 a3：放不下（…）”；offers 的 why 只放原因、挪不动的那行在 stop
        self.cards(10000.0, total=10000.0)
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(4)], run=1)
        o = self.offer()["pa"]
        self.assertEqual((o["jobs"], o["stop"], o["why"]), ([], "a3", "一直排不上，放不下（要的比卡的显存还大）"))
        self.assertEqual(self.suggest()["pa"]["why"], ["t 上本项目没活，接不了 a3：一直排不上，放不下（要的比卡的显存还大）"])
        o["free"] = self.now + 3 * self.H
        from labmon.config import fmt_time
        self.assertEqual(self.suggest()["pa"]["why"], ["t 上本项目 %s 后没活，接不了 a3：一直排不上，放不下（要的比卡的显存还大）" % fmt_time(o["free"])])

    def test_board_drops_started_rows(self):
        # #25 A3：看板按这一轮读到的来源状态核对：offer 里第一行已在原处开跑（或已不在 todo：剪过、跑完了）就截到它前面
        q = self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(6)], run=1)
        self.offer()
        st = json.loads((self.hosts.home / "hosts" / "o" / "status.json").read_text())
        src = lambda **kw: {"id": "o", "label": "o", "worker_up": True, "status": dict(st, **kw)}
        self.assertEqual([j["name"] for j in self.suggest(extra=[src()])["pa"]["jobs"]], ["a5", "a4", "a3"])
        run = [{"root": q["root"], "queue": q["jobs"], "name": "a3", "project": "pa"}]
        self.assertEqual([j["name"] for j in self.suggest(extra=[src(running=run)])["pa"]["jobs"]], ["a5", "a4"])
        cut = [dict(st["todo"][0], jobs=[n for n in st["todo"][0]["jobs"] if n != "a5"])]
        self.assertNotIn("key", self.suggest(extra=[src(todo=cut)]).get("pa", {}))
        self.assertEqual(len(self.suggest(extra=[{"id": "o", "label": "o", "error": "连不上", "status": None}])["pa"]["jobs"]), 3)   # 这轮没读到：不过滤

    def test_keep_offers_on_read_failure(self):
        # #25 第 1 条：目标主机这一轮读失败（error、status_error，没 stop）：沿用上一轮的 offers（照 borrow_cut 的先例），key 不消失；
        # 连续几轮都接得上，到那台状态按 STALE_S 过期为止
        from labmon.config import STALE_S
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(6)], run=1)
        self.offer()
        t0 = self.now
        old = {"generated": t0, "hosts": [{"id": "t", "label": "t", "worker_up": True, "age": 10, "status": {"t": t0 - 10, "offers": self.w.offer}}]}
        prev = RB.suggest(old["hosts"], None, t0)
        for i, err in enumerate(({"error": "连不上"}, {"status_error": "status.json 解析不了"})):
            hosts = [dict({"id": "t", "label": "t", "status": None}, **err)]
            RB.keep_offers(hosts, old, t0 + 60 * (i + 1))
            self.assertIn("offers_kept", hosts[0])
            s = RB.suggest(hosts, prev, t0 + 60 * (i + 1))
            self.assertEqual(s["pa"]["key"], "rebalance:pa:t:o/jobs/q.txt/a5")       # 同一挪法：key 不变，不重报
            old = {"generated": t0 + 60 * (i + 1), "hosts": hosts}
        hosts = [{"id": "t", "label": "t", "error": "连不上", "status": None}]
        RB.keep_offers(hosts, old, t0 + STALE_S + 1)
        self.assertNotIn("offers_kept", hosts[0])
        hosts = [{"id": "t", "label": "t", "error": "连不上", "status": None, "stopped": "x"}]
        RB.keep_offers(hosts, {"generated": t0, "hosts": [dict(old["hosts"][0], offers_kept={"t": t0, "offers": self.w.offer})]}, t0 + 60)
        self.assertNotIn("offers_kept", hosts[0])

    def test_text_new_lane_and_time(self):
        # #25 第 5 条、A4：新建清单那句写出原清单的目录与项目 id，.env 照抄；句尾写推演时刻
        from labmon.config import fmt_time
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(6)], run=1)
        self.offer()
        s = self.suggest()["pa"]
        self.assertIn("新建同目录清单（独立 QUEUE_STATE/QUEUE_LOGS，见 alerts.md）并 labmon worker add t %s 新清单 --project pa" % (self.d / "a"), s["text"])
        self.assertTrue(s["text"].endswith("；按 %s 的推演" % fmt_time(self.now, date=False)), s["text"])

    def test_needs_miss_heal_hint(self):
        # #190：目标主机缺 needs= 本地缓存但可自补（redo / copy）时，offers 记录缺失摘要，rebalance 建议句提醒先单行预建并用 after= 串起
        from labmon.config import fmt_time
        cache_dir = Path(self.m.cache_dir("pa"))
        redo_done = cache_dir / "ds-cache" / "DONE"
        master = self.d / "shared_w0.pt"
        master.write_text("weights")
        copy_dst = cache_dir / "w0.pt"
        # 1) redo 自补缺失：多行缺同一路径去重，建议句含缺文件与并发预建提醒，且推演时刻仍在句尾（log_text 可正常去尾）
        self.origin(
            ["a%d|[ -f $LABMON_CACHE/ds-cache/DONE ] || true   # est_min=120 vram=20 needs=$LABMON_CACHE/ds-cache/DONE" % i for i in range(6)],
            run=1,
        )
        o = self.offer()["pa"]
        self.assertEqual([j.get("needs_miss") for j in o["jobs"]], [[str(redo_done)]] * 3)
        s = self.suggest()["pa"]
        self.assertEqual(s.get("needs_miss"), [str(redo_done)])
        self.assertIn("目标主机当前缺本地文件 %s，首次运行会现场重建/拷贝；多车道并行前请先单行预建并用 after= 串起" % redo_done, s["text"])
        self.assertEqual(s["text"].count(str(redo_done)), 1)
        self.assertTrue(s["text"].endswith("；按 %s 的推演" % fmt_time(self.now, date=False)))
        self.assertNotIn("；按 ", RB.log_text(s["text"]))
        # 2) copy 自补缺失（共享盘主副本存在、目标主机本地缺失）：同样带提醒
        self.origin(
            ["b%d|true   # est_min=120 vram=20 needs=$LABMON_CACHE/w0.pt<%s" % (i, master) for i in range(6)],
            run=1,
            name="b",
        )
        o2 = self.offer()["pa"]
        self.assertEqual([j.get("needs_miss") for j in o2["jobs"]], [[str(copy_dst)]] * 3)
        s2 = self.suggest()["pa"]
        self.assertEqual(s2.get("needs_miss"), [str(copy_dst)])
        self.assertIn("目标主机当前缺本地文件 %s" % copy_dst, s2["text"])
        # 3) _fresh 截断后，仅被截掉的那一行缺缓存时，最终建议不误报
        q = self.origin(
            ["c%d|true   # est_min=120 vram=20" % i for i in range(3)]
            + ["c3|[ -f $LABMON_CACHE/ds-cache/DONE ] || true   # est_min=120 vram=20 needs=$LABMON_CACHE/ds-cache/DONE"]
            + ["c%d|true   # est_min=120 vram=20" % i for i in (4, 5)],
            run=1,
            name="c",
        )
        self.offer()
        st = json.loads((self.hosts.home / "hosts" / "o" / "status.json").read_text())
        run_c3 = [{"root": q["root"], "queue": q["jobs"], "name": "c3", "project": "pa"}]
        s3 = self.suggest(extra=[{"id": "o", "label": "o", "worker_up": True, "status": dict(st, running=run_c3)}])["pa"]
        self.assertEqual([j["name"] for j in s3["jobs"]], ["c5", "c4"])
        self.assertNotIn("needs_miss", s3)
        self.assertNotIn("目标主机当前缺本地文件", s3["text"])
        # 4) 目标主机本地缓存已存在：不带 needs_miss，也不出缺缓存提醒
        redo_done.parent.mkdir(parents=True, exist_ok=True)
        redo_done.write_text("ok")
        self.origin(
            ["d%d|[ -f $LABMON_CACHE/ds-cache/DONE ] || true   # est_min=120 vram=20 needs=$LABMON_CACHE/ds-cache/DONE" % i for i in range(6)],
            run=1,
            name="d",
        )
        o4 = self.offer()["pa"]
        self.assertTrue(all("needs_miss" not in j for j in o4["jobs"]))
        s4 = self.suggest()["pa"]
        self.assertNotIn("needs_miss", s4)
        self.assertNotIn("目标主机当前缺本地文件", s4["text"])

    def test_par_dep_window_full_rebalance_hint(self):
        # #166：原清单是并行清单（par=3）且剩余窗口被等依赖的行占满，后面无依赖短行被推后数小时；
        # 挪到空主机产生收益时，offers 标 par_dep_full，rebalance 建议句点明“原清单的并行窗口被等依赖的行占满”；
        # 窗口未全被等依赖占满、或窗口外行本身在等更晚依赖、或串行清单（par=1）均不误报。
        from labmon.config import fmt_time
        H = self.H
        # 1a) 还原 #166：主机 o 上 par=3 清单前 3 行（smoke_y / y / y_sum）全在等依赖占满窗口，
        #     后 2 行（smoke_sum_x 无依赖 5 分钟、sum_x 等 smoke_sum_x 与 train_x 1 小时后完）：
        #     在 o 上 smoke_sum_x 等 3 小时腾格后跑完，sum_x 又因占格被推到 5.5 小时后才开跑；
        #     把 sum_x 挪到 t 上后 3 小时出头即可跑完（早 2 小时），点明“原清单的并行窗口被等依赖的行占满”
        q_cpu, q_gpu = self.hosts.queues({
            "cpu": [
                "# labmon: par=3",
                "smoke_y|true   # gpus=0 est_min=5 after=train_y",
                "y|true   # gpus=0 est_min=120 after=smoke_y",
                "y_sum|true   # gpus=0 est_min=5 after=y",
                "smoke_sum_x|true   # gpus=0 est_min=5",
                "sum_x|true   # gpus=0 est_min=10 after=smoke_sum_x,train_x",
            ],
            "gpu": ["train_y|true   # vram=20 est_min=180", "train_x|true   # vram=20 est_min=60"],
        }, "pa")
        self.hosts.status(
            "o",
            plan={"t": self.now, "lanes": [
                {"root": q_gpu["root"], "queue": q_gpu["jobs"], "project": "pa", "kind": "queue", "jobs": [
                    {"name": "train_y", "t0": self.now, "t1": self.now + 3 * H, "run": True},
                    {"name": "train_x", "t0": self.now, "t1": self.now + 1 * H, "run": True},
                ]},
                {"root": q_cpu["root"], "queue": q_cpu["jobs"], "project": "pa", "kind": "queue", "jobs": [
                    {"name": "smoke_y", "t0": self.now + 3 * H, "t1": self.now + 3 * H + 300},
                    {"name": "y", "t0": self.now + 3 * H + 300, "t1": self.now + 5 * H + 300},
                    {"name": "y_sum", "t0": self.now + 5 * H + 300, "t1": self.now + 5 * H + 600},
                    {"name": "smoke_sum_x", "t0": self.now + 3 * H + 300, "t1": self.now + 3 * H + 600},
                    {"name": "sum_x", "t0": self.now + 5 * H + 600, "t1": self.now + 5 * H + 1200},
                ]},
            ]},
            todo=[
                {"project": "pa", "root": q_gpu["root"], "queue": q_gpu["jobs"], "jobs": ["train_y", "train_x"], "deps": {}, "held": None},
                {"project": "pa", "root": q_cpu["root"], "queue": q_cpu["jobs"], "par": 3,
                 "jobs": ["smoke_y", "y", "y_sum", "smoke_sum_x", "sum_x"],
                 "deps": {"smoke_y": [["pa", "train_y"]], "y": [["pa", "smoke_y"]], "y_sum": [["pa", "y"]],
                          "sum_x": [["pa", "smoke_sum_x"], ["pa", "train_x"]]}, "held": None},
            ],
            running=[
                {"root": q_gpu["root"], "queue": q_gpu["jobs"], "name": "train_y", "project": "pa"},
                {"root": q_gpu["root"], "queue": q_gpu["jobs"], "name": "train_x", "project": "pa"},
            ],
        )
        o = self.offer()["pa"]
        self.assertIn("sum_x", [j["name"] for j in o["jobs"]])
        self.assertTrue(any(j["name"] == "sum_x" and j.get("par_dep_full") for j in o["jobs"]), o["jobs"])
        s = self.suggest()["pa"]
        self.assertTrue(s.get("par_dep_full"), s)
        self.assertIn("原清单的并行窗口被等依赖的行占满", s["text"])
        self.assertTrue(s["text"].endswith("；按 %s 的推演" % fmt_time(self.now, date=False)), s["text"])
        self.assertNotIn("；按 ", RB.log_text(s["text"]))

        # 1b) 窗口外是无依赖短行：同样触发 par_dep_full
        q_short = self.hosts.queues({"short": [
            "# labmon: par=3",
            "smoke_y|true   # gpus=0 est_min=5 after=train_y",
            "y|true   # gpus=0 est_min=10 after=smoke_y",
            "y_sum|true   # gpus=0 est_min=5 after=y",
            "short_x|true   # gpus=0 est_min=10",
        ]}, "pa")[0]
        self.hosts.status(
            "o",
            plan={"t": self.now, "lanes": [
                {"root": q_gpu["root"], "queue": q_gpu["jobs"], "project": "pa", "kind": "queue", "jobs": [
                    {"name": "train_y", "t0": self.now, "t1": self.now + 5 * H, "run": True},
                ]},
                {"root": q_short["root"], "queue": q_short["jobs"], "project": "pa", "kind": "queue", "jobs": [
                    {"name": "smoke_y", "t0": self.now + 5 * H, "t1": self.now + 5 * H + 300},
                    {"name": "y", "t0": self.now + 5 * H + 300, "t1": self.now + 5 * H + 900},
                    {"name": "y_sum", "t0": self.now + 5 * H + 900, "t1": self.now + 5 * H + 1200},
                    {"name": "short_x", "t0": self.now + 5 * H + 300, "t1": self.now + 5 * H + 900},
                ]},
            ]},
            todo=[
                {"project": "pa", "root": q_gpu["root"], "queue": q_gpu["jobs"], "jobs": ["train_y"], "deps": {}, "held": None},
                {"project": "pa", "root": q_short["root"], "queue": q_short["jobs"], "par": 3,
                 "jobs": ["smoke_y", "y", "y_sum", "short_x"],
                 "deps": {"smoke_y": [["pa", "train_y"]], "y": [["pa", "smoke_y"]], "y_sum": [["pa", "y"]]}, "held": None},
            ],
            running=[{"root": q_gpu["root"], "queue": q_gpu["jobs"], "name": "train_y", "project": "pa"}],
        )
        o1b = self.offer()["pa"]
        self.assertTrue(any(j["name"] == "short_x" and j.get("par_dep_full") for j in o1b["jobs"]), o1b["jobs"])
        s1b = self.suggest()["pa"]
        self.assertIn("原清单的并行窗口被等依赖的行占满", s1b["text"])

        # 2) 负例：前 3 行中有一行无依赖（窗口未全部被等依赖占满）→ 不标 par_dep_full
        q_part = self.hosts.queues({"part": [
            "# labmon: par=3",
            "smoke_y|true   # gpus=0 est_min=5 after=train_y",
            "free_mid|true   # vram=40 est_min=300",
            "y_sum|true   # gpus=0 est_min=5 after=smoke_y",
            "tail_x|true   # gpus=0 est_min=10",
        ]}, "pa")[0]
        self.hosts.status(
            "o",
            plan={"t": self.now, "lanes": [
                {"root": q_gpu["root"], "queue": q_gpu["jobs"], "project": "pa", "kind": "queue", "jobs": [
                    {"name": "train_y", "t0": self.now, "t1": self.now + 5 * H, "run": True},
                ]},
                {"root": q_part["root"], "queue": q_part["jobs"], "project": "pa", "kind": "queue", "jobs": [
                    {"name": "smoke_y", "t0": self.now + 5 * H, "t1": self.now + 5 * H + 300},
                    {"name": "free_mid", "t0": self.now + 1 * H, "t1": self.now + 6 * H},
                    {"name": "y_sum", "t0": self.now + 5 * H + 300, "t1": self.now + 5 * H + 600},
                    {"name": "tail_x", "t0": self.now + 6 * H, "t1": self.now + 6 * H + 600},
                ]},
            ]},
            todo=[
                {"project": "pa", "root": q_gpu["root"], "queue": q_gpu["jobs"], "jobs": ["train_y"], "deps": {}, "held": None},
                {"project": "pa", "root": q_part["root"], "queue": q_part["jobs"], "par": 3,
                 "jobs": ["smoke_y", "free_mid", "y_sum", "tail_x"],
                 "deps": {"smoke_y": [["pa", "train_y"]], "y_sum": [["pa", "smoke_y"]]}, "held": None},
            ],
            running=[{"root": q_gpu["root"], "queue": q_gpu["jobs"], "name": "train_y", "project": "pa"}],
        )
        o2 = self.offer()["pa"]
        self.assertTrue(all("par_dep_full" not in j for j in o2["jobs"]), o2["jobs"])
        s2 = self.suggest()["pa"]
        self.assertNotIn("par_dep_full", s2)
        self.assertNotIn("原清单的并行窗口被等依赖的行占满", s2["text"])

        # 3) 负例：串行清单（par=1）队首等依赖 → 不是并行窗口，不标 par_dep_full
        q_ser = self.hosts.queues({"ser": [
            "head_y|true   # gpus=0 est_min=5 after=train_y",
            "tail_s|true   # gpus=0 est_min=10",
        ]}, "pa")[0]
        self.hosts.status(
            "o",
            plan={"t": self.now, "lanes": [
                {"root": q_gpu["root"], "queue": q_gpu["jobs"], "project": "pa", "kind": "queue", "jobs": [
                    {"name": "train_y", "t0": self.now, "t1": self.now + 5 * H, "run": True},
                ]},
                {"root": q_ser["root"], "queue": q_ser["jobs"], "project": "pa", "kind": "queue", "jobs": [
                    {"name": "head_y", "t0": self.now + 5 * H, "t1": self.now + 5 * H + 300},
                    {"name": "tail_s", "t0": self.now + 5 * H + 300, "t1": self.now + 5 * H + 900},
                ]},
            ]},
            todo=[
                {"project": "pa", "root": q_gpu["root"], "queue": q_gpu["jobs"], "jobs": ["train_y"], "deps": {}, "held": None},
                {"project": "pa", "root": q_ser["root"], "queue": q_ser["jobs"],
                 "jobs": ["head_y", "tail_s"],
                 "deps": {"head_y": [["pa", "train_y"]]}, "held": None},
            ],
            running=[{"root": q_gpu["root"], "queue": q_gpu["jobs"], "name": "train_y", "project": "pa"}],
        )
        o3 = self.offer()["pa"]
        self.assertTrue(all("par_dep_full" not in j for j in o3["jobs"]), o3["jobs"])
        s3 = self.suggest()["pa"]
        self.assertNotIn("par_dep_full", s3)
        self.assertNotIn("原清单的并行窗口被等依赖的行占满", s3["text"])

    def test_target_lane_same_root_and_env(self):
        # #25 D：只接到与挪来的行目录相同、.env 一样的清单后面（任务在清单的目录下跑、读那条清单的 .env）；不同目录的当新的一条
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(6)], run=1)
        qb, = self.hosts.queues({"b": ["b0|true   # est_min=60 vram=20"]}, "pa")         # 另一个目录
        os.makedirs(qb["state"])
        (self.d / "a" / "jobs" / "r.txt").write_text("r0|true   # est_min=60 vram=20\n")    # 同目录的另一条清单
        qr = self.m.load_queue({"_slug": "r", "root": str(self.d / "a"), "jobs": "jobs/r.txt", "project": "pa"})
        os.makedirs(qr["state"], exist_ok=True)

        def lane(qs):
            self.w.queue_durs(qs)
            rs = [self.w.prep(self.m.new_req("queue", q["key"], "pa", q=q, root=q["root"], queue=q["jobs"], **self.m.next_jobs(q)[0]), self.now, {}) for q in qs]
            return self.offer(qs, rs)["pa"]["lane"]
        self.assertIsNone(lane([qb]))
        self.assertEqual(lane([qb, qr]), [str(self.d / "a"), "jobs/r.txt"])
        (self.d / "a" / "jobs" / "r.env").write_text("X=1\n")                                # .env 不一样
        self.assertIsNone(lane([qb, qr]))

    def test_env_ignores_queue_state(self):
        # #25 审查阻塞：同目录的几条清单按规矩靠各自 .env 的 QUEUE_STATE（QUEUE_LOGS）分开状态目录，比“同一种环境”时不看这两行：
        # .env 只差 QUEUE_STATE 的能接上；任务的环境（PY）不同的接不上。以前整份比，正确配置的清单永远接不上
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(6)], run=1)
        (self.d / "a" / "jobs" / "q.env").write_text("PY=python3\nQUEUE_STATE=results/_q\nQUEUE_LOGS=results/_ql\n")
        (self.d / "a" / "jobs" / "r.txt").write_text("r0|true   # est_min=60 vram=20\n")
        (self.d / "a" / "jobs" / "r.env").write_text("PY=python3\nQUEUE_STATE=results/_r\nQUEUE_LOGS=results/_rl\n")
        qr = self.m.load_queue({"_slug": "r", "root": str(self.d / "a"), "jobs": "jobs/r.txt", "project": "pa"})
        os.makedirs(qr["state"], exist_ok=True)

        def lane():
            self.w.queue_durs([qr])
            r = self.w.prep(self.m.new_req("queue", qr["key"], "pa", q=qr, root=qr["root"], queue=qr["jobs"], **self.m.next_jobs(qr)[0]), self.now, {})
            return self.offer([qr], [r])["pa"]["lane"]
        self.assertEqual(lane(), [str(self.d / "a"), "jobs/r.txt"])
        (self.d / "a" / "jobs" / "r.env").write_text("PY=python3.11\nQUEUE_STATE=results/_r\n")
        self.assertIsNone(lane())

    def test_new_lane_own_state_dir(self):
        # #25 审查阻塞：新建清单那句不能让人整份照抄 .env（照抄后状态目录与原清单相同，两台 worker 互相覆盖 current、lock 与完成标记）：
        # 写明 QUEUE_STATE（与 QUEUE_LOGS）写这条自己的；照这句做出来的新清单状态目录与原清单不同
        q = self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(6)], run=1)
        self.offer()
        text = self.suggest()["pa"]["text"]
        self.assertIn("新建同目录清单（独立 QUEUE_STATE/QUEUE_LOGS，见 alerts.md）", text)
        (self.d / "a" / "jobs" / "new.txt").write_text("")
        (self.d / "a" / "jobs" / "new.env").write_text("QUEUE_STATE=results/_new\nQUEUE_LOGS=results/_new_logs\n")
        qn = self.m.load_queue({"_slug": "n", "root": str(self.d / "a"), "jobs": "jobs/new.txt", "project": "pa"})
        self.assertNotEqual(qn["state"], q["state"])

    def test_env_missing_vs_only_queue_lines(self):
        # #25 复核阻塞：原清单没有 .env、照新建那句建的清单 .env 只写 QUEUE_STATE、QUEUE_LOGS：去掉这两行（与空行）后什么都不剩，
        # 与没有 .env 同一种环境，下一轮接在它后面（以前 None 对 ""，永远接不上、反复建议新建）；反方向（原清单 .env 只写 QUEUE_STATE、
        # 接收方没有 .env）同样接得上；两条都没有 .env 时也接得上。句子写明原清单没有 .env 时也新建一个、只写这两行
        q = self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(6)], run=1)
        self.offer()
        text = self.suggest()["pa"]["text"]
        jobs = self.d / "a" / "jobs"
        (jobs / "new.txt").write_text("n0|true   # est_min=60 vram=20\n")

        def lane():
            self.w.olists.clear()
            qn = self.m.load_queue({"_slug": "n", "root": str(self.d / "a"), "jobs": "jobs/new.txt", "project": "pa"})
            os.makedirs(qn["state"], exist_ok=True)
            self.w.queue_durs([qn])
            r = self.w.prep(self.m.new_req("queue", qn["key"], "pa", q=qn, root=qn["root"], queue=qn["jobs"], **self.m.next_jobs(qn)[0]), self.now, {})
            return self.offer([qn], [r])["pa"]["lane"]
        (jobs / "new.env").write_text("QUEUE_STATE=results/_new\n\nQUEUE_LOGS=results/_new_logs\n")
        self.assertEqual(lane(), [str(self.d / "a"), "jobs/new.txt"])           # 原清单没有 .env，新清单只写 QUEUE_*
        (jobs / "new.env").unlink()
        self.assertEqual(lane(), [str(self.d / "a"), "jobs/new.txt"])           # 两条都没有
        (jobs / "q.env").write_text("QUEUE_STATE=results/_q\n")
        self.assertEqual(lane(), [str(self.d / "a"), "jobs/new.txt"])           # 原清单只写 QUEUE_STATE，接收方没有
        self.assertIn("独立 QUEUE_STATE/QUEUE_LOGS，见 alerts.md", text)
        self.assertTrue(q["state"])

    def test_plan_redone_after_marks_change(self):
        # #25 审查非阻塞 2：删掉 .failed 重跑（清单没改、队首没变）：推演的输入里有还会跑的行，当轮重推；以前 FORECAST_EVERY 内 plan 少这一行，
        # 别的主机把这条清单判成说不出何时放行、建议消失一两轮再出现
        q, = self.hosts.queues({"a": ["a0|true   # est_min=60", "a1|true   # est_min=60"]}, "pa")
        os.makedirs(q["state"])
        (Path(q["state"]) / "a1.failed").write_text("")
        self.w.queue_durs([q])

        def plan():
            r = self.w.prep(self.m.new_req("queue", q["key"], "pa", q=q, root=q["root"], queue=q["jobs"], **self.m.next_jobs(q)[0]), self.now, {})
            self.w.list_state([q], [r])
            self.w.forecast([q], [r], {}, self.now, self.m.POLICY)
            return [j["name"] for ln in self.w.plan["lanes"] for j in ln["jobs"]]
        self.assertEqual(plan(), ["a0"])
        os.remove(Path(q["state"]) / "a1.failed")
        self.assertEqual(plan(), ["a0", "a1"])

    def test_candidates_one_root(self):
        # #25 D：一批候选跨了不同目录（或 .env）的清单时，挑到第一个不同的就停
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(5)], run=1)
        self.origin(["b%d|true   # est_min=120 vram=20" % i for i in range(5)], run=1, host="o2", name="b")
        o = self.offer()["pa"]
        self.assertEqual(len({j["root"] for j in o["jobs"]}), 1)
        self.assertIn("另一个目录或环境", o["why"])

    # ---- #62：接收方空着（没有 labmon 任务在跑）、别处的行在等 ----
    def lanes_on(self, host, specs, project="pa", age=0, extra_todo=()):
        """host 上 project 的几条清单（各在自己的目录下，状态是假的、清单是真文件）。spec：(名字, 各行, 在跑的第一行还要几小时（None 没有在跑的，
        "?" 推演说不出何时跑完）, 待跑的第一行几小时后开跑（None 推演里排不上）, 每行几小时, 推演写的 stuck)。"""
        todo, lanes, running, queues = [], [], [], []
        for name, lines, run, start, step, stuck in specs:
            q, = self.hosts.queues({name: lines}, project)
            names = [ln.split("|")[0] for ln in lines]
            jobs = []
            if run is not None:
                jobs.append({"name": names[0], "t0": round(self.now - 600), "t1": None if run == "?" else round(self.now + run * self.H), "gpus": [0], "run": True})
                running.append({"root": q["root"], "queue": q["jobs"], "name": names[0], "project": project})
            t = None if start is None else self.now + start * self.H
            for n in names[1 if run is not None else 0:] if t else ():
                jobs.append({"name": n, "t0": round(t), "t1": round(t + step * self.H), "gpus": [0]})
                t += step * self.H
            lanes.append({"root": q["root"], "queue": q["jobs"], "project": project, "kind": "queue", "jobs": jobs, "stuck": stuck, "stuck_dep": None})
            todo.append({"project": project, "root": q["root"], "queue": q["jobs"], "jobs": names, "deps": {}, "held": None})
            queues.append({"root": q["root"], "jobs": q["jobs"], "gpus": None, "project": project, "stop": "boundary", "empty": False, "dur": {}})
        self.hosts.status(host, age=age, running=running, plan={"t": self.now, "lanes": lanes}, todo=todo + list(extra_todo), queues=queues)

    def waiting_rows(self, big):
        """o 上 pa：x0 在跑还要 big 小时（占着显存，"?" 为说不出何时跑完），b0–b2 各 30 分钟、在等它腾显存（说不出时推演里排不上）。"""
        self.lanes_on("o", [("x", ["x0|true   # vram=30" + ("" if big == "?" else " est_min=%d" % (big * 60))], big, None, 0, None),
                            ("b", ["b%d|true   # est_min=30 vram=20" % i for i in range(3)], None, None if big == "?" else big, 0.5,
                             "等 x0 腾出资源，它不知道要跑多久" if big == "?" else None)])

    def busy(self):
        """t 上有一个别的项目的任务在跑（不用显存）：t 不算空着。"""
        self.w.running = {"r0": {"key": "r0", "name": "y0", "project": "px", "t0": self.now - 600, "gpus": ["GPU-a"], "est_min": 600,
                                 "est": {"ram": 1.0, "vram": 0.0, "cpus": 1}, "use": {}}}

    def test_idle_receiver_batch_held_by_long_job(self):
        # #62 R2：x0 还要 20 小时，b0–b2 在等它腾显存。挪到空着的 t 上 1.5 小时内跑完、各早 20 小时，但整批被 x0 撑着只早 1.5 小时，
        # 不到剩余的 10%（2.15 小时）：以前不报。t 没有 labmon 任务在跑：按行比，报
        self.waiting_rows(20)
        o = self.offer()["pa"]
        self.assertTrue(o["idle"])
        s = self.suggest()["pa"]
        self.assertEqual((s["key"], s["idle"], [j["name"] for j in s["jobs"]], self.rel(s["there"]), self.rel(s["done"])),
                         ("rebalance:pa:t:o/jobs/q.txt/b2", True, ["b2", "b1", "b0"], 20.5, 1.5))
        self.assertEqual((self.rel(s["from"]), self.rel(s["to"])), (21.5, 20))
        from labmon.config import fmt_time
        self.assertIn("把 o 上 %s/jobs/q.txt 的 b0、b1、b2 挪到 t（新建同目录清单" % (self.d / "b"), s["text"])
        self.assertIn("t 上现在没有 labmon 任务在跑，这几行在原处最早 %s 才跑完，挪过来 %s 前都跑完；整批预计从 %s 提前到 %s"
                      % (fmt_time(s["there"]), fmt_time(s["done"]), fmt_time(s["from"]), fmt_time(s["to"])), s["text"])
        # t 上有任务在跑：不算空着，照旧按整批门槛，不报
        self.busy()
        self.assertFalse(self.offer()["pa"]["idle"])
        self.assertEqual(self.suggest(), {})

    def test_idle_receiver_batch_unknown(self):
        # #62 R3：x0 没估时、没同类历史，b0–b2 推演里排不上（trapped）：整批何时跑完推不出，挪了也推不出（_top 为 None），
        # jobs 不空所以连原因也不写。t 空着：b0–b2 挪过来 1.5 小时内跑完，原处说不出何时，报
        self.waiting_rows("?")
        self.offer()
        s = self.suggest()["pa"]
        self.assertEqual(([j["name"] for j in s["jobs"]], s["from"], s["to"], s["there"]), (["b2", "b1", "b0"], None, None, None))
        self.assertIn("这几行在原处说不出何时跑完，挪过来", s["text"])
        self.assertNotIn("整批预计", s["text"])
        self.busy()
        self.offer()
        self.assertNotIn("key", self.suggest().get("pa", {}))

    def test_idle_receiver_skips_unknown_lane(self):
        # #62 R4：另有一台 worker 不在的 o2 上也有 pa 的清单：说不出它何时跑完，以前整个项目一行也不挑、只写原因。
        # t 空着：跳过 o2 那条，照样挪 o 上在等的；o2 上有行 after= 等着 b2 的，b 那条不挪（挪走后等它的何时开始会变）
        self.waiting_rows(5)
        self.origin(["c0|true   # est_min=120 vram=20", "c1|true   # est_min=120 vram=20"], run=1, host="o2", name="c", age=self.m.STATUS_STALE_S + 60)
        o = self.offer()["pa"]
        self.assertEqual([j["name"] for j in o["jobs"]], ["b2", "b1", "b0"])
        self.assertIn("o2 的 worker 不在", o["why"])
        s = self.suggest()["pa"]
        self.assertEqual((s["idle"], s["from"], [j["name"] for j in s["jobs"]]), (True, None, ["b2", "b1", "b0"]))
        self.origin(["c0|true   # est_min=120 vram=20", "c1|true   # est_min=120 vram=20 after=b2"], run=1, host="o2", name="d", age=self.m.STATUS_STALE_S + 60)
        self.assertEqual(self.offer()["pa"]["jobs"], [])

    def test_idle_receiver_skips_unmovable_tail(self):
        # #62 R5：o 上排得最晚的清单 x 队尾 x1 有别的项目的 w 写了 after= 等着（挪不动），b 那条在等：以前在 x1 就停、一行也不挑。
        # t 空着：跳过 x，挪 b 的；整批被 x 撑着，按行比报。t 不空着时照旧停在 x1
        w = [{"project": "pb", "root": None, "queue": None, "jobs": ["w"], "deps": {"w": [["pa", "x1"]]}, "held": None}]
        self.lanes_on("o", [("x", ["x0|true   # est_min=60 vram=20", "x1|true   # est_min=600 vram=20"], 1, 1, 10, None),
                            ("b", ["b%d|true   # est_min=30 vram=20" % i for i in range(3)], None, 1, 0.5, None)], extra_todo=w)
        o = self.offer()["pa"]
        self.assertEqual([j["name"] for j in o["jobs"]], ["b2", "b1", "b0"])
        self.assertIn("x1 有 w 写了 after= 等着它", o["why"])
        s = self.suggest()["pa"]
        # 按行比取最保守的（这几行都跑完的时刻比原处最早跑完的那行早 15 分钟以上）：b0 留在原处 1.5 小时跑完，b1、b2 挪过来 1 小时跑完
        self.assertEqual(([j["name"] for j in s["jobs"]], s["idle"], self.rel(s["there"]), self.rel(s["done"])), (["b2", "b1"], True, 2, 1))
        self.busy()
        o = self.offer()["pa"]
        self.assertEqual((o["jobs"], o["why"]), ([], "x1 有 w 写了 after= 等着它，不挪"))

    def test_idle_receiver_small_gain(self):
        # #62：原处 12 分钟后就开跑（过了 MOVE_LEAD_S 能挑），30 分钟跑完；挪到 t 上只早 12 分钟，不到 15 分钟不报；报过的门槛减半（滞回）
        self.lanes_on("o", [("b", ["b0|true   # est_min=30 vram=20"], None, 0.2, 0.5, None)])
        o = self.offer()["pa"]
        self.assertEqual(([j["name"] for j in o["jobs"]], o["idle"]), (["b0"], True))
        self.assertEqual(self.suggest(), {})
        self.assertEqual(self.suggest({"pa": {"key": "rebalance:pa:t:o/jobs/q.txt/b0", "target": "t"}})["pa"]["key"], "rebalance:pa:t:o/jobs/q.txt/b0")

    def test_idle_receiver_prefers_batch_rule(self):
        # #62 R1：整批门槛够（x0 还要 5 小时，整批早 1.5 小时）时照旧用整批的建议（有“早多少”），不按行比
        self.waiting_rows(5)
        self.offer()
        s = self.suggest()["pa"]
        self.assertNotIn("idle", s)
        self.assertIn("（早 1.5 小时）", s["text"])

    def test_idle_host(self):
        # #62：空着 = 没有 labmon 任务在跑（占位任务不算），推演里也没有 10 分钟内就开跑的
        self.w.plan = {"t": self.now, "lanes": []}
        self.assertTrue(self.w.idle(self.now))
        self.w.running = {"h": {"key": "h", "name": "hold_x", "project": "pa", "gpus": []}}
        self.assertTrue(self.w.idle(self.now))
        self.w.plan = {"t": self.now, "lanes": [{"jobs": [{"name": "a", "t0": self.now + 300, "t1": None}]}]}
        self.assertFalse(self.w.idle(self.now))
        self.w.plan = {"t": self.now, "lanes": [{"jobs": [{"name": "a", "t0": self.now + 3600, "t1": None}]}]}
        self.assertTrue(self.w.idle(self.now))
        self.busy()
        self.assertFalse(self.w.idle(self.now))

    # ---- #110：排得最晚的清单比同项目别的清单晚很多、行又短（同卡几条车道争卡，它排在别的车道后面才跑得完） ----
    def lane_at(self, root, name, lines):
        """t 上 pa 的一条清单，放在已有目录 root 下的 jobs/<name>.txt；.env 只写它自己的 QUEUE_STATE、QUEUE_LOGS（两条队列不共用状态目录），
        所以与同目录的清单是同一种环境（list_env 不比这两行）。返回队列（状态目录已建）。"""
        d = self.d / root / "jobs"
        d.mkdir(parents=True, exist_ok=True)
        (d / (name + ".txt")).write_text("\n".join(lines) + "\n")
        (d / (name + ".env")).write_text("QUEUE_STATE=state_%s\nQUEUE_LOGS=logs_%s\n" % (name, name))
        q = self.m.load_queue({"_slug": name, "root": str(self.d / root), "jobs": "jobs/%s.txt" % name, "project": "pa"})
        os.makedirs(q["state"], exist_ok=True)
        return q

    def heads(self, qs):
        """几条本机清单的队首请求（同 tick：queue_durs 先算时长，new_req 拼、prep 补全）。"""
        self.w.queue_durs(qs)
        return [self.w.prep(self.m.new_req("queue", q["key"], "pa", q=q, root=q["root"], queue=q["jobs"], **self.m.next_jobs(q)[0]), self.now, {}) for q in qs]

    def lane_end(self, root, queue):
        """这一次推演里本机一条清单的最后一行何时跑完。"""
        ln, = [ln for ln in self.w.plan["lanes"] if (ln["root"], ln["queue"]) == (root, queue)]
        return max(j["t1"] for j in ln["jobs"])

    def test_long_lane_of_short_rows_moves_more_than_five(self):
        # #110：o 上 pa 三条清单：a、b 各 20 行 12 小时后跑完；c 40 行（各 36 分钟）排在它们后面（同卡只放得下两条），32 小时后才跑完。
        # t 上 pa 有一条与 c 同目录、同一种环境的清单 r，12 小时后跑完。以前至多挑 5 行：整批只早 3 小时，不到剩余的 10%（3.2 小时），一直不建议；
        # 现在挑到挪来的比原处剩下的晚跑完为止（第 17 行：r 22.2 小时后跑完，c 剩下的 21.8 小时），整批早近 10 小时
        st = 0.6
        rows = lambda p, n: ["%s%d|true   # est_min=36 vram=20" % (p, i) for i in range(n)]      # noqa: E731
        self.lanes_on("o", [("a", rows("a", 20), st, st, st, None), ("b", rows("b", 20), st, st, st, None), ("c", rows("c", 40), None, 8, st, None)])
        r = self.lane_at("c", "r", rows("r", 20))
        o = self.offer([r], self.heads([r]))["pa"]
        self.assertEqual((o["lane"], len(o["jobs"]), o["jobs"][0]["name"], o["jobs"][-1]["name"]), ([r["root"], "jobs/r.txt"], 17, "c39", "c23"))
        self.assertEqual([self.rel(o["jobs"][k][x]) for k in (4, 16) for x in ("rest", "end")], [29, 15, 21.8, 22.2])
        s = self.suggest()["pa"]
        self.assertEqual((len(s["jobs"]), self.rel(s["from"]), self.rel(s["to"])), (17, 32, 22.2))
        self.assertIn("接在 %s/jobs/r.txt 后面" % r["root"], s["text"])
        self.assertIn("（早 9.8 小时）", s["text"])
        # 照做：这 17 行接到 r 后面，t 的推演里 r 何时跑完与建议里的一样（同一份 simulate）
        moved = [ln for ln in rows("c", 40) if ln.split("|")[0] in {j["name"] for j in s["jobs"]}]
        Path(r["jobs_path"]).write_text("\n".join(rows("r", 20) + moved) + "\n")
        self.offer([r], self.heads([r]))
        self.assertEqual(self.lane_end(r["root"], r["jobs"]), s["to"])

    def test_same_host_serial_lane_moves_to_shorter_lane(self):
        # #110：t 一张 46 GiB 的卡上 pa 三条同目录的清单，每行 vram=20（同时只放得下两条）：x、y 各 20 行，z 40 行（各 36 分钟）。
        # 推演里 z 与 x、y 轮着跑，x、y 跑完后 z 一条占着卡又跑十多个小时、卡空着一半。卡近 10 分钟吃满了（不出新开车道），以前什么都不建议；
        # 现在把 z 的队尾接到最早跑完的那条后面：车道数不变、两条一起跑到最后，整批明显提前
        rows = lambda p, n: ["%s%d|true   # est_min=36 vram=20" % (p, i) for i in range(n)]      # noqa: E731
        qs = [self.lane_at("w", n, rows(n, k)) for n, k in (("x", 20), ("y", 20), ("z", 40))]
        self.w.uwin = {"GPU-a": [(self.now - 60 * i, 95) for i in range(5)]}
        self.offer(qs, self.heads(qs))
        ends = {q["key"]: self.rel(self.lane_end(q["root"], q["jobs"])) for q in qs}
        self.assertGreater(ends["z"] - max(ends["x"], ends["y"]), 10)
        o, = [o for o in self.w.offer if o["project"] == "pa"]
        first = min(("x", "y"), key=ends.get)
        self.assertEqual((o["local"], o["lane"], o["gpus"], o["jobs"][0]["name"]), (True, [qs[0]["root"], "jobs/%s.txt" % first], None, "z39"))
        s = RB.suggest([{"id": "t", "label": "t", "worker_up": True, "status": {"offers": self.w.offer, "todo": self.w.todo}}], None, self.now)["pa"]
        self.assertTrue(s["local"])
        self.assertEqual(s["key"], "rebalance:pa:t:t/jobs/z.txt/z39")
        self.assertGreater(self.rel(s["from"]) - self.rel(s["to"]), 4)
        self.assertIn("挪到同一台上另一条早跑完的清单（接在 %s/jobs/%s.txt 后面）" % (qs[0]["root"], first), s["text"])
        self.assertNotIn("多开一条车道", s["text"])
        # 照做：从 z 剪掉、接到那条后面，t 的推演里整批何时跑完与建议里的一样
        names = {j["name"] for j in s["jobs"]}
        Path(qs[2]["jobs_path"]).write_text("\n".join(ln for ln in rows("z", 40) if ln.split("|")[0] not in names) + "\n")
        i = ("x", "y").index(first)
        Path(qs[i]["jobs_path"]).write_text("\n".join(rows(first, 20) + [ln for ln in rows("z", 40) if ln.split("|")[0] in names]) + "\n")
        self.offer(qs, self.heads(qs))
        self.assertEqual(max(self.lane_end(q["root"], q["jobs"]) for q in qs), s["to"])
        # 另一个目录（或 .env 不同）的清单不是同一种环境：不往那里挪
        for q in qs[:2]:
            Path(q["env"]).write_text("QUEUE_STATE=state_%s\nCUDA_HOME=/opt/%s\n" % (q["key"], q["key"]))
        Path(qs[2]["jobs_path"]).write_text("\n".join(rows("z", 40)) + "\n")
        Path(qs[i]["jobs_path"]).write_text("\n".join(rows(first, 20)) + "\n")
        self.offer(qs, self.heads(qs))
        self.assertEqual([o for o in self.w.offer if o["project"] == "pa"], [])

    def test_done_after_dep_not_treated_as_blocking_or_inserted_before(self):
        # #273：目标清单里有行写了 after=pre_done，但 pre_done 早已完成（dep_waiting 为假）：
        # 不再误判阻塞、不插队（before 为 None，接在末尾）；挪来的行写了已完成 after= 也不标 dep、不排到最后
        self.hosts.usage("t", [usage_row("pre_done", "pa", self.now - 7200, self.now - 3600, ram_peak=1.0, vram_peak=1000.0, gpus=["GPU-a"])])
        self.w.reload_hist()
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(5)]
                    + ["a5|true   # est_min=120 vram=20 after=pre_done"], run=1)
        q, r = self.local_lane(["b0|true   # est_min=60 vram=20", "b1|true   # est_min=60 vram=20 after=pre_done"], name="r")
        o = self.cross([q], [r])
        self.assertEqual((o["lane"], o["before"]), ([q["root"], "jobs/r.txt"], None))
        self.assertTrue(o["jobs"])
        self.assertFalse(o["jobs"][0]["dep"])
        s = self.suggest()["pa"]
        if not s.get("local"):
            self.assertIn("接在 %s/jobs/r.txt 后面" % q["root"], s["text"])
            self.assertNotIn("插在", s["text"])
            self.assertNotIn("放最后", s["text"])

    def test_fast_lane_not_inserted_into_slower_target_lane(self):
        # #273：源主机快车道（5 小时后完）绝不被挪去目标主机更晚完工的慢车道（12 小时后完）插队；
        # 无论目标清单里的 after= 是已完成还是仍在等别处不相关的任务，只要目标清单不等源候选行，都不挪
        self.hosts.usage("t", [usage_row("pre_done", "pa", self.now - 7200, self.now - 3600, ram_peak=1.0, vram_peak=1000.0, gpus=["GPU-a"])])
        self.w.reload_hist()
        self.origin(["a0|true   # est_min=120 vram=20", "a1|true   # est_min=120 vram=20", "a2|true   # est_min=120 vram=20"], run=1)
        # 1) 目标慢车道含已完成 after=pre_done（共 12 小时）
        q_done, r_done = self.local_lane(["b0|true   # est_min=360 vram=20", "b1|true   # est_min=360 vram=20 after=pre_done"], name="r_done")
        o1 = self.cross([q_done], [r_done])
        self.assertEqual((o1["jobs"], o1["before"]), ([], None))
        self.assertNotIn("pa", self.suggest())
        # 2) 目标慢车道含真实未满足的外部依赖 after=ext_wait（与 a1/a2 无关，目标清单 12 小时后完）
        self.origin(["ext_wait|true   # est_min=360 vram=20"], run=6, host="o2", name="ext")
        q_wait, r_wait = self.local_lane(["b1|true   # est_min=360 vram=20 after=ext_wait"], name="r_wait")
        o2 = self.cross([q_wait], [r_wait])
        self.assertEqual((o2["jobs"], o2["before"]), ([], None))
        self.assertNotIn("pa", self.suggest())

    def test_rebalance_rejects_makespan_regression_including_idle_gain(self):
        # #273：rebalance.suggest 硬底线（含空机按行比 _idle_gain）：若挪动后含被插队车道 own 在内的新完工 new 晚于原全局 makespan f，直接拒绝
        t, H = self.now, self.H
        base_offer = {
            "project": "pa", "lane": ["/r", "jobs/slow.txt"], "before": "b1", "idle": True,
            "free": t + 12 * H,
            "ends": {"o|/r|jobs/fast.txt": t + 4 * H},
            "why": None, "stop": None,
            "jobs": [{"host": "o", "root": "/r", "queue": "jobs/fast.txt", "name": "a1",
                      "there": t + 4 * H, "rest": t + 2 * H, "end": t + 2 * H, "own": t + 14 * H, "dep": False}],
        }
        # own=14h > f=12h：尽管 there-end=2h 满足 _idle_gain，仍被硬底线拒绝
        hosts_bad = [{"id": "t", "label": "t", "worker_up": True, "status": {"offers": [base_offer]}}]
        self.assertEqual(RB.suggest(hosts_bad, None, t), {})
        # 对照：own=12h == f=12h（不恶化全局 makespan）时，空机按行比照常生效
        ok_offer = dict(base_offer, jobs=[dict(base_offer["jobs"][0], own=t + 12 * H)])
        hosts_ok = [{"id": "t", "label": "t", "worker_up": True, "status": {"offers": [ok_offer]}}]
        s = RB.suggest(hosts_ok, None, t)["pa"]
        self.assertTrue(s["idle"])
        self.assertEqual((s["target"], s["jobs"][0]["name"]), ("t", "a1"))

    def test_real_waiting_after_dep_still_inserts_before(self):
        # #273：目标清单确实存在未满足的 after= 依赖（b1 等别处还在跑的 ext_wait），且源清单比目标清单更晚时，仍保留合理插队
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(6)], run=1)
        self.origin(["ext_wait|true   # est_min=240 vram=20"], run=4, host="o2", name="ext")
        q, r = self.local_lane(["b0|true   # est_min=60 vram=20", "b1|true   # est_min=60 vram=20 after=ext_wait"], name="r_real")
        o = self.cross([q], [r])
        self.assertEqual((o["lane"], o["before"]), ([q["root"], "jobs/r_real.txt"], "b1"))
        self.assertTrue(o["jobs"])
        s = self.suggest()["pa"]
        self.assertIn("插在 %s/jobs/r_real.txt 里 b1 前面" % q["root"], s["text"])
        self.assertLess(s["to"], s["from"])

    def test_insert_before_skipped_when_moved_job_has_waiting_after_dep(self):
        # #291：目标清单存在未满足 after= 阻塞行 b1，而被迁任务 a5 自身也带有未满足的 after=ext_a 依赖（即使与 b1 无环）：
        # 禁止插在 b1 前面（避免逆序依赖或用未就绪迁移行反阻塞前段），改为追加到目标清单末尾，不产生「插在 X 前面」文案
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(5)]
                    + ["a5|true   # est_min=120 vram=20 after=ext_a"], run=1)
        self.origin(["ext_a|true   # est_min=60 vram=20", "ext_b|true   # est_min=120 vram=20"], run=2, host="o2", name="ext")
        q, r = self.local_lane(["b0|true   # est_min=60 vram=20", "b1|true   # est_min=60 vram=20 after=ext_b"], name="r_wait")
        o = self.cross([q], [r])
        self.assertEqual((o["lane"], o["before"]), ([q["root"], "jobs/r_wait.txt"], None))
        self.assertTrue(o["jobs"])
        self.assertTrue(o["jobs"][0]["dep"])
        s = self.suggest()["pa"]
        self.assertIsNone(s["before"])
        self.assertIn("接在 %s/jobs/r_wait.txt 后面" % q["root"], s["text"])
        self.assertNotIn("插在", s["text"])

    def test_insert_before_still_applies_when_moved_job_after_is_done(self):
        # #291：被迁任务 a5 的 after=pre_done 已完成（dep_waiting 为假），目标清单存在真实未满足 after= 阻塞行 b1 时，照常插在 b1 前面
        self.hosts.usage("t", [usage_row("pre_done", "pa", self.now - 7200, self.now - 3600, ram_peak=1.0, vram_peak=1000.0, gpus=["GPU-a"])])
        self.w.reload_hist()
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(5)]
                    + ["a5|true   # est_min=120 vram=20 after=pre_done"], run=1)
        self.origin(["ext_b|true   # est_min=240 vram=20"], run=4, host="o2", name="ext")
        q, r = self.local_lane(["b0|true   # est_min=60 vram=20", "b1|true   # est_min=60 vram=20 after=ext_b"], name="r_done_src")
        o = self.cross([q], [r])
        self.assertEqual((o["lane"], o["before"]), ([q["root"], "jobs/r_done_src.txt"], "b1"))
        self.assertTrue(o["jobs"])
        self.assertFalse(o["jobs"][0]["dep"])
        s = self.suggest()["pa"]
        self.assertIn("插在 %s/jobs/r_done_src.txt 里 b1 前面" % q["root"], s["text"])

    def test_rebalance_suggest_and_text_drop_before_when_job_has_dep(self):
        # #291：看板侧兜底（兼容未升级的旧 worker）：若选中迁移行含 dep=True，即使 offer 带了 before，也归一为 None 且不输出「插在 X 前面」
        t, H = self.now, self.H
        base_offer = {
            "project": "pa", "lane": ["/r", "jobs/r.txt"], "before": "b1", "idle": False,
            "free": t + 4 * H,
            "ends": {"o|/r|jobs/q.txt": t + 10 * H},
            "why": None, "stop": None,
            "jobs": [{"host": "o", "root": "/r", "queue": "jobs/q.txt", "name": "a5",
                      "there": t + 10 * H, "rest": t + 6 * H, "end": t + 6 * H, "own": t + 4 * H, "dep": True}],
        }
        s_dep = RB.suggest([{"id": "t", "label": "t", "worker_up": True, "status": {"offers": [base_offer]}}], None, t)["pa"]
        self.assertIsNone(s_dep["before"])
        self.assertIn("接在 /r/jobs/r.txt 后面", s_dep["text"])
        self.assertNotIn("插在", s_dep["text"])
        # 对照：dep=False 时照常保留 before 与「插在 X 前面」
        ok_offer = dict(base_offer, jobs=[dict(base_offer["jobs"][0], dep=False)])
        s_ok = RB.suggest([{"id": "t", "label": "t", "worker_up": True, "status": {"offers": [ok_offer]}}], None, t)["pa"]
        self.assertEqual(s_ok["before"], "b1")
        self.assertIn("插在 /r/jobs/r.txt 里 b1 前面", s_ok["text"])


class ForecastTest(UnitBase):
    """推演写进状态的 plan（forecast）：运行中的单元是 run 条，等待中的单元排在它后面、after 写着等谁，放不下的写原因；输入没变不重算。"""

    def test_slots_in_plan(self):
        now = time.time()
        self.cards(10000)
        self.w.running["slot:1"] = {"key": "slot:1", "kind": "slot", "name": "r1", "project": "p", "t0": now - 600, "est_min": 30, "gpus": ["GPU-a"],
                                    "est": {"ram": 1.0, "vram": 30.0}, "use": {}, "tag": None, "excl": None}
        reqs = [self.req(key="slot:2", project="q", name="u2", ngpu=1, vram=20.0, est_min=10),
                self.req(key="slot:3", project="q", name="u3", ngpu=1, vram=50.0, est_min=10)]
        self.w.forecast([], reqs, {}, now, self.m.POLICY)
        lanes = {ln["kind"] + ":" + ln["project"] + ":" + (ln["jobs"] or [{"name": ""}])[0]["name"]: ln for ln in self.w.plan["lanes"]}
        run = lanes["slot:p:r1"]["jobs"][0]
        self.assertEqual((run["run"], run["t0"], run["t1"], run["gpus"]), (True, round(now - 600), round(now + 1200), [0]))
        u2 = lanes["slot:q:u2"]["jobs"][0]
        self.assertEqual((u2["t0"], u2["t1"], u2["after"]), (round(now + 1200), round(now + 1800), [["p", "r1"]]))
        self.assertEqual(lanes["slot:q:"]["stuck"], "一直排不上，放不下（要的比卡的显存还大）")
        self.assertEqual(self.w.starts, {("slot:2", "u2"): round(now + 1200)})
        t = self.w.plan["t"]
        self.w.forecast([], reqs, {}, now + 1, self.m.POLICY)                              # 输入没变、不到 FORECAST_EVERY：沿用
        self.assertEqual(self.w.plan["t"], t)
        self.w.forecast([], reqs[:1], {}, now + 2, self.m.POLICY)                          # 等的变了：重算
        self.assertEqual((self.w.plan["t"], len(self.w.plan["lanes"])), (now + 2, 2))


    def test_run_end_by_own_concurrency(self):
        # #86：运行中任务的预计结束（没有 eta.json 时）按它自己的同卡并行数挑同类记录，不按给新任务的 k_now：
        # 卡 0 上 5 条在跑、卡 1 空着（k_now = 1）；同类单跑 20 分钟（conc 1）、并行 6 条 60 分钟（conc 6）
        now = time.time()
        self.cards(40000, 40000)
        self.w.hist = ([usage_row("v_s%d" % i, "p", now - 86400, now - 86400 + 1200, conc=1.0, gpus=["GPU-b"], gpu="A") for i in range(3)]
                       + [usage_row("v_s%d" % i, "p", now - 7200, now - 7200 + 3600, conc=6.0, gpus=["GPU-a"], gpu="A") for i in range(3, 6)])
        for i in range(5):
            self.w.running["k%d" % i] = {"key": "k%d" % i, "kind": "queue", "name": "v_s%d" % (10 + i), "project": "p", "t0": now - 600, "est_min": None,
                                         "gpus": ["GPU-a"], "est": {"ram": 1.0, "vram": 5.0, "cpus": 1}, "use": {}, "tag": None, "excl": None}
        self.assertEqual(self.w.k_now(), 1)
        self.w.durs = {"k0": {"v_s10": {"min": 20.0}}}                      # queue_durs 按 k_now 给排队的算的：单跑的 20 分钟
        j = self.w.running["k0"]
        self.assertEqual(self.w.k_of(j), 5)                                  # 还没量到 conc：按此刻卡 0 上的条数（含自己）
        self.assertAlmostEqual(self.w.run_end(j, now), now - 600 + 3600, delta=1)
        j["use"]["conc"] = 1.2                                               # 量到了：按它（按时间加权，与用量行同口径）
        self.assertAlmostEqual(self.w.run_end(j, now), now - 600 + 1200, delta=1)
        self.assertEqual(self.w.req_dur(j), 20.0)                            # 不给 k 的（等待中的请求、截止前的准入）照旧按 k_now
        # 此刻同卡几条（含自己、占位不算、多卡取平均）只有 card_conc 一处：measure 的 conc 与 k_of 的回退同口径（Codex 审查）
        hold = {"name": "hold_x", "gpus": ["GPU-a"]}
        jobs = list(self.w.running.values()) + [hold]
        self.assertEqual(self.m.card_conc(j, ["GPU-a", "GPU-b"], jobs), 3.0)    # 卡 0 上 5 条、卡 1 上只有自己
        self.assertEqual(self.m.card_conc({"name": "new"}, ["GPU-a"], jobs), 6.0)

    def test_io_does_not_change_admission(self):
        # io= 只记录（期 3 才可能用）：同样的请求带不带 io=，放不放（place）、放行顺序与排位（admit）、推演（forecast 的 plan）都一样
        h = self.m.hints("python x.py   # gpus=1 vram=20 cpus=64 io=heavy")
        self.assertEqual((h["cpus"], h["io"]), (64.0, "heavy"))
        self.assertEqual(dict(h, cpus=None, io=None), self.m.hints("python x.py   # gpus=1 vram=20"))
        now = time.time()
        gpus = self.cards(30000, 10000)
        self.w.running["slot:1"] = {"key": "slot:1", "kind": "slot", "name": "r1", "project": "p", "t0": now - 600, "est_min": 30, "gpus": ["GPU-b"],
                                    "est": {"ram": 1.0, "vram": 30.0}, "use": {}, "tag": None, "excl": None}
        plain = [self.req(key="slot:2", project="q", name="u2", ngpu=1, vram=20.0, est_min=10),
                 self.req(key="slot:3", project="r", name="u3", ngpu=1, vram=29.0, est_min=20),
                 self.req(key="slot:4", project="q", name="u4", ngpu=2, vram=50.0, est_min=10)]

        def place(r):                                                       # 准入核心按此刻的快照判（不真开跑）
            cards, why, res = self.m.place(self.w.as_job(r), self.w.snapshot({}, gpus, ()), now)
            return None if cards is not None else (why, res)

        def outcome(reqs):
            placed = [(place(r), self.m.place(self.w.as_job(r), self.w.snapshot({}, gpus, ()), now)[0]) for r in reqs]
            order = []
            waits = self.m.admit(reqs, set(), self.m.POLICY, {"q": 1.0}, now, lambda r: order.append(r["key"]) or place(r))
            self.w.plan_key = None
            self.w.forecast([], reqs, {}, now, self.m.POLICY)
            return placed, order, [(r["key"], why, pos) for r, why, pos in waits], self.w.plan["lanes"], self.w.starts
        base = outcome(plain)
        self.assertEqual([c is not None for _, c in base[0]], [True, False, False])   # u2 放得下；u3、u4 要等：比较有意义
        self.assertTrue(base[2] and base[4])
        self.assertEqual(base, outcome([dict(r, io="heavy") for r in plain]))
        self.assertEqual(base, outcome([dict(r, io="light") for r in plain]))


class PlaceTest(unittest.TestCase):
    """准入核心 place：真放行与推演同一份规则。手拼资源快照（Worker.snapshot 的形状）直接调它，核对决定、选的卡、独占留卡与原因的两种说法。"""

    NOW = 1_000_000.0

    def setUp(self):
        self.m = load_worker({})

    def card(self, i, total=40000.0, free=None, keep=0.0, other=0.0, ka=False):
        return {"i": i, "uuid": "GPU-" + "abcd"[i], "total": total, "free": total if free is None else free, "keep": keep, "other": other, "ka": ka}

    def ran(self, name, gpus, vram_mb=1024.0, t1=None, **kw):
        """快照里在跑的一个任务（labmon 的）。"""
        return dict({"key": name, "project": "p", "name": name, "t0": self.NOW - 60, "t1": t1, "gpus": gpus, "vram": {u: vram_mb for u in gpus},
                     "ram": 1.0, "cpu": 1.0, "excl": None, "tag": None, "hold": False, "ngpu": len(gpus), "use": {}, "cards": 1.0}, **kw)

    def snap(self, cards, jobs=(), **kw):
        return dict({"cards": cards, "limit": 100.0, "room": 90.0, "margin": 8.0, "cpu_cap": None, "cpu_room": None,
                     "jobs": list(jobs), "ext": [], "gp": [], "cpu": None, "holds": {},
                     "tags": {}, "owner": set(), "who": "labmon 之外的进程", "kept": False, "cut": None, "brief": False}, **kw)

    def job(self, name="x", **kw):
        return dict({"key": name, "project": "p", "name": name, "ngpu": 1, "vram": 10.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值", "excl": None, "tag": None,
                     "cpus": 1, "cpu_src": "缺省 1 核", "dur": 10.0, "hold": False, "cards": 0.25, "allowed": None}, **kw)

    def both(self, x, S, **kw):
        """同一个快照：推演（sim_snapshot，原因短；独占留卡照搬）与真放行（原因写全）各判一次，决定必须一样；返回真放行的结果。
        推演口径里没有的（对方超出预留、刚回落的卡 owner，GPU 进程、外来 CPU）不在这里比；owner 里有停不了的保活的卡（ka）推演照样挡，要比（#45）。"""
        sim = self.m.place(x, dict(self.m.sim_snapshot(S, None), holds=json.loads(json.dumps(S["holds"]))), self.NOW)
        real = self.m.place(x, S, self.NOW, **kw)
        self.assertEqual((real[0] and [c["uuid"] for c in real[0]], real[2]), (sim[0] and [c["uuid"] for c in sim[0]], sim[2]), (real, sim))
        return real

    def test_pick_and_accounting(self):
        # 选可用显存最多、够 估计值 + 1 GiB 的卡；在跑任务按记账扣（卡的 free 已加回它实测的那部分）
        S = self.snap([self.card(0), self.card(1)], [self.ran("r", ["GPU-a"], 30000.0), self.ran("r2", ["GPU-b"], 25000.0)])
        cards, why, res = self.both(self.job(vram=9.0), S)
        self.assertEqual([c["uuid"] for c in cards], ["GPU-b"])
        self.assertEqual(self.m.card_free(S), {"GPU-a": 10000.0, "GPU-b": 15000.0})
        cards, why, res = self.both(self.job(vram=19.0), S)
        self.assertEqual((cards, why, res), (None, "没有可用显存够 19 GiB 的卡（提示值，另留 1 GiB）", True))
        self.assertEqual(self.m.place(self.job(vram=19.0), self.m.sim_snapshot(S, None), self.NOW)[1], "显存不够")
        self.assertEqual(self.both(self.job(ngpu=0), S)[0], [])
        self.assertEqual(self.both(self.job(name="hold_x", hold=True, ngpu=0, excl="gpu"), S)[0], [])
        self.assertEqual(self.both(self.job(vram=9.0, allowed=[0]), S)[1:], ("没有可用显存够 9 GiB 的卡（提示值，另留 1 GiB）", True))

    def test_unstoppable_keepalive_card_same_in_forecast(self):
        # #45：借来的主机上对方另起、ka.sh 停不了的保活所在的卡（快照卡的 ka；真放行经 guest_scan 记进 owner）不会自己走，推演与真放行一样不放；
        # 对方超出预留、刚回落的卡（owner 里没有 ka 的）是此刻才有的，推演照旧不模拟。旧推演清空 owner，把任务排到卡 1 上
        S = self.snap([self.card(0), self.card(1, other=6000.0, ka=True)], [self.ran("r", ["GPU-a"], 30000.0, t1=self.NOW + 1800)],
                      owner={"GPU-b"}, who="对方", kept=True)
        cards, why, res = self.both(self.job(vram=9.0), S)
        self.assertEqual((cards, res), (None, True))
        self.assertEqual(why, "没有可用显存够 9 GiB 的卡（提示值，另留 1 GiB，已扣给对方的预留）；卡 1 上有对方另起、ka.sh 停不了的保活，不放（要停请对方停）")
        sim = self.m.sim_snapshot(S, None)
        self.assertEqual(sim["owner"], {"GPU-b"})
        self.assertEqual(self.m.sim_snapshot(sim, None), sim)                              # shadow 在推演里再换一次：不变
        self.assertEqual(self.m.place(self.job(vram=9.0), sim, self.NOW)[1], "显存不够（卡 1 有停不了的保活）")
        self.assertEqual([c["uuid"] for c in self.both(self.job(vram=5.0), S)[0]], ["GPU-a"])   # 卡 0 放得下的照放
        self.assertEqual([c["uuid"] for c in self.both(self.job(vram=5.0, excl="gpu"), S)[0] or []], [])   # 独占卡：卡 0 上有任务、卡 1 不算候选
        self.assertEqual(self.both(self.job(ngpu=0), S)[0], [])                            # 不用卡的照放
        # 对方在卡 1 上超出预留（没有停不了的保活）：真放行挡、推演不模拟（#25），原因照旧
        S["cards"][1]["ka"] = False
        self.assertEqual(self.m.sim_snapshot(S, None)["owner"], set())
        self.assertIn("对方在用卡 1（超出预留或刚回落，10 分钟内不放）", self.m.place(self.job(vram=9.0), S, self.NOW)[1])
        self.assertEqual([c["uuid"] for c in self.m.place(self.job(vram=9.0), self.m.sim_snapshot(S, None), self.NOW)[0]], ["GPU-b"])
        # 两类都有：分开写
        S = self.snap([self.card(0, ka=True), self.card(1)], owner={"GPU-a", "GPU-b"}, who="对方")
        self.assertEqual(self.m.place(self.job(vram=9.0), S, self.NOW)[1],
                         "没有可用显存够 9 GiB 的卡（提示值，另留 1 GiB）；卡 0 上有对方另起、ka.sh 停不了的保活，不放（要停请对方停）；对方在用卡 1（超出预留或刚回落，10 分钟内不放）")

    def test_never_fits_and_order_of_reasons(self):
        # 等不来的原因按 缺文件 → 放不下（内存、显存）→ 截止 → tag → pre（拷依赖、闸门）→ 资源 的顺序，前面的说了算；都不算卡在资源上
        S = self.snap([self.card(0)], tags={"h": 1})
        self.assertEqual(self.both(self.job(vram=40.0, miss="缺本地文件：a"), S)[1:], ("缺本地文件：a", False))
        self.assertEqual(self.both(self.job(vram=40.0, ram=90.0), S)[1],
                         "放不下：要内存 90 GiB（提示值，另留 8），这台容器上限 100 GiB，labmon 之外与给对方的预留占 10，labmon 的任务全停也不够；换内存大的主机或拆小")
        self.assertEqual(self.both(self.job(vram=40.0), S)[1:], ("放不下：要每张卡显存 40 GiB（提示值，另留 1 GiB）× 1 张，这台的卡最大 39 GiB；换显存大的主机或拆小", False))
        sim = self.m.sim_snapshot(S, (self.NOW + 600, False))
        self.assertEqual(self.m.place(self.job(vram=40.0), sim, self.NOW)[1], "放不下（要的比卡的显存还大）")
        self.assertEqual(self.m.place(self.job(tag="h"), sim, self.NOW)[1:], ("截止前跑不完", False))
        self.assertEqual(self.m.place(self.job(tag="h", dur=None), self.m.sim_snapshot(S, (self.NOW + 600, True)), self.NOW)[0],
                         [self.m.sim_snapshot(S, None)["cards"][0]])
        S["jobs"].append(self.ran("t", [], tag="h"))
        self.assertEqual(self.both(self.job(tag="h"), S)[1:], ("tag h 已有 1 个在跑（上限 1）", False))
        self.assertEqual(self.m.place(self.job(tag="h"), self.m.sim_snapshot(S, None), self.NOW)[1], "tag h 已到上限")
        S["jobs"].append(self.ran("xh", ["GPU-a"], excl="host"))
        self.assertEqual(self.m.place(self.job(), S, self.NOW, pre=lambda: "内存闸门")[1:], ("内存闸门", False))
        self.assertEqual(self.both(self.job(), S)[1:], ("独占整机的 xh 在跑", True))
        self.assertEqual(self.m.place(self.job(), self.m.sim_snapshot(S, None), self.NOW)[1], "等独占整机的任务")

    def test_history_estimate_over_card_takes_whole_card(self):
        # 按历史估的超过卡腾空后能给的（总显存 − 给对方留的 − 1 GiB）：按整卡算，卡上没别的任务就放（独占同理）；
        # 清单写的提示值超过卡照样放不下
        hist = "同名 近 1 次峰值 ×1.1"
        S = self.snap([self.card(0, free=39500.0)])                                      # 空卡：驱动保留几百 MB
        self.assertEqual(self.both(self.job(vram=40.0, src=hist), S)[0][0]["uuid"], "GPU-a")
        self.assertEqual(self.both(self.job(vram=40.0, src=hist, excl="gpu"), S)[0][0]["uuid"], "GPU-a")
        self.assertEqual(self.both(self.job(vram=40.0), S)[2], False)                     # 提示值：放不下，不算卡在资源上
        S["cards"][0]["keep"], S["cards"][0]["free"] = 2000.0, 37500.0                   # 借来的卡给对方留 2 GB：扣掉后整卡照放
        self.assertEqual(self.both(self.job(vram=40.0, src=hist, excl="gpu"), S)[0][0]["uuid"], "GPU-a")
        S = self.snap([self.card(0, free=39500.0)], [self.ran("r", ["GPU-a"], 2048.0)])
        self.assertEqual(self.both(self.job(vram=40.0, src=hist), S)[1:],
                         ("没有可用显存够 40 GiB 的卡（同名 近 1 次峰值 ×1.1，超过整卡按整卡算，另留 1 GiB）", True))
        S = self.snap([self.card(0, free=39500.0)], [self.ran("w", ["GPU-a"], 40.82 * 1024)])   # 整卡任务在跑：记账超过卡，别的放不进来
        self.assertIsNone(self.both(self.job(vram=0.0), S)[0])

    def test_history_ram_over_container_takes_whole(self):
        # #62：按历史估的内存（含 OOM 后翻倍的下限）超过 labmon 全停时能给的减余量：按这整份算，labmon 别的任务都没在跑就放（ram_need）；
        # 有别的任务在跑时等，原因写明估计与封顶；清单写的 ram= 照旧放不下
        hist = "同 tag 上次 OOM：放行时估 60.0 GiB ×2"
        S = self.snap([self.card(0)])                                                     # 容器 100 GiB，全停时能给 90，另留 8
        self.assertEqual(self.both(self.job(ram=120.0, ram_src=hist), S)[0][0]["uuid"], "GPU-a")
        self.assertEqual(self.both(self.job(ram=120.0, ram_src=hist, ngpu=0), S)[0], [])
        self.assertEqual(self.m.ram_need(self.job(ram=120.0, ram_src=hist), S), (82.0, hist + "；估计 120.0 GiB，封顶为 82.0 GiB（labmon 全停时能给的减去余量）"))
        self.assertEqual(self.m.ram_need(self.job(ram=50.0, ram_src=hist), S), (50.0, hist))
        real = self.both(self.job(ram=120.0), S)                                          # 提示值：放不下，不算卡在资源上
        self.assertEqual(real[2], False)
        self.assertIn("放不下：要内存 120 GiB（提示值，另留 8）", real[1])
        S = self.snap([self.card(0)], [self.ran("r", ["GPU-a"])])
        self.assertEqual(self.both(self.job(ram=120.0, ram_src=hist), S)[1:],
                         ("内存不够：要 82 GiB（%s；估计 120.0 GiB，封顶为 82.0 GiB（labmon 全停时能给的减去余量），另留 8），按记账只剩 89 GiB" % hist, True))
        S = self.snap([self.card(0)], [self.ran("w", ["GPU-a"], ram=120.0)])             # 整份的在跑：记账照估计值，别的放不进来
        self.assertIsNone(self.both(self.job(ram=0.0), S)[0])

    def test_exclusive_gpu_holds_and_backfills(self):
        # 独占卡的轮到时留住上面任务最少的卡、记预计腾空；别的任务预计在那之前跑完的回填，否则那张卡不给；放行或不再等时清掉留卡
        S = self.snap([self.card(0), self.card(1)], [self.ran("r1", ["GPU-a"], t1=self.NOW + 1200), self.ran("r2", ["GPU-b"], t1=self.NOW + 600),
                                                     self.ran("r3", ["GPU-b"], t1=self.NOW + 300)])
        x = self.job("e", excl="gpu", dur=30.0)
        self.assertEqual(self.both(x, S)[1:], ("独占：等卡 0 腾空（还在跑：r1）", True))
        self.assertEqual(S["holds"], {"e": {"cards": ["GPU-a"], "until": self.NOW + 1200}})
        self.assertEqual(self.both(self.job("s", dur=5.0), S)[0][0]["uuid"], "GPU-a")          # 20 分钟内跑得完：回填进留着的卡（可用最多的）
        self.assertEqual(self.both(self.job("l", dur=30.0), S)[0][0]["uuid"], "GPU-b")         # 回填不了：只剩没留的卡
        S["cards"][1]["free"] = 5000.0                                                           # 没留的卡也放不下：原因写明有卡留着
        self.assertEqual(self.m.place(self.job("l", dur=30.0), S, self.NOW)[1:], ("没有可用显存够 10 GiB 的卡（提示值，另留 1 GiB）；有卡留给独占任务", True))
        S["jobs"].append(self.ran("r4", ["GPU-a"]))                                             # 上面的任务变了：仍留着原来那张卡
        self.assertEqual(self.both(x, S)[1], "独占：等卡 0 腾空（还在跑：r1、r4）")
        self.assertEqual(S["holds"]["e"]["cards"], ["GPU-a"])
        S["jobs"] = [self.ran("r2", ["GPU-b"], t1=self.NOW + 600)]
        self.assertEqual([c["uuid"] for c in self.both(x, S)[0]], ["GPU-a"])                   # 腾空：放行，留卡清掉
        self.assertEqual(S["holds"], {})
        S["jobs"], S["holds"] = [], {"e": {"cards": ["GPU-b"], "until": None}}                   # 上一轮留的卡空了：先挑它，不挑更空的
        S["cards"][0]["free"], S["cards"][1]["free"] = 40000.0, 20000.0
        self.assertEqual([c["uuid"] for c in self.both(x, S)[0]], ["GPU-b"])
        S["holds"] = {"e": {"cards": ["GPU-b"], "until": None}}
        S["cards"][1]["keep"] = 36000.0                                                          # 留的卡扣掉给对方的预留后放不下了：不再等，留卡清掉
        self.assertEqual(self.m.place(self.job("e", excl="gpu", allowed=[1]), S, self.NOW)[1:], ("独占：没有放得下的卡（要显存 10 GiB，另留 1 GiB）", False))
        self.assertEqual(S["holds"], {})

    def test_blocked_exclusive_drops_hold(self):
        # 独占任务因为别的原因放不了（截止前跑不完、tag 到上限、缺文件……）：走不到留卡这一步，上一轮留的也放掉，推演同样
        S = self.snap([self.card(0)], [self.ran("r1", ["GPU-a"], t1=self.NOW + 1200)], tags={"h": 1})
        S["holds"] = {"e": {"cards": ["GPU-a"], "until": self.NOW + 1200}}
        S["jobs"].append(self.ran("t", [], tag="h"))
        self.assertEqual(self.both(self.job("e", excl="gpu", tag="h"), S)[1:], ("tag h 已有 1 个在跑（上限 1）", False))
        self.assertEqual(S["holds"], {})
        sim = dict(self.m.sim_snapshot(S, (self.NOW + 600, False)), holds={"e": {"cards": ["GPU-a"], "until": None}})
        self.assertEqual(self.m.place(self.job("e", excl="gpu"), sim, self.NOW)[1], "截止前跑不完")
        self.assertEqual(sim["holds"], {})

    def test_exclusive_gpu_blocked_is_resource_wait(self):
        # 卡都被在跑的独占任务（或别人留着）占着：算卡在资源上（等满 wait_cap 成屏障），推演也一样
        S = self.snap([self.card(0)], [self.ran("x", ["GPU-a"], excl="gpu", t1=None)])
        self.assertEqual(self.both(self.job("e", excl="gpu"), S)[1:], ("独占：没有可用的卡", True))
        self.assertEqual(self.both(self.job("n"), S)[1:], ("没有可用显存够 10 GiB 的卡（提示值，另留 1 GiB）；有卡留给独占任务", True))

    def test_exclusive_host(self):
        # 整机独占：有 labmon 的任务在跑就留住整台、记预计腾空；不用卡不占 CPU 的监督进程不算；labmon 之外的在用就不留、不算卡在资源上
        S = self.snap([self.card(0)], [self.ran("r", ["GPU-a"], t1=self.NOW + 600), self.ran("sup", [], ngpu=0, use={"cores": 0.05})])
        x = self.job("h", excl="host", ngpu=0, dur=30.0)
        self.assertEqual(self.both(x, S)[1:], ("独占整机：等主机腾空（还在跑：r）", True))
        self.assertEqual(S["holds"], {"h": {"cards": ["*"], "until": self.NOW + 600}})
        self.assertEqual(self.both(self.job("s", dur=5.0), S)[0][0]["uuid"], "GPU-a")          # 10 分钟内跑得完：回填
        self.assertEqual(self.both(self.job("l", dur=30.0), S)[1:],
                         ("主机留给等腾空的独占任务（预计 %s 腾空，这之前跑得完的才放）" % self.m.now_str(self.NOW + 600)[5:16], True))
        S["jobs"] = [self.ran("sup", [], ngpu=0, use={"cores": 0.05})]
        self.assertEqual((self.both(x, S)[0], S["holds"]), ([], {}))
        S["gp"] = [{"hpid": 7, "pid": None, "mb": 100.0, "uuid": "GPU-a", "comm": "python", "owner": "other", "ka": False, "job": None, "_j": None}]
        self.assertEqual(self.m.place(x, S, self.NOW)[1:], ("独占整机：labmon 之外的进程在用（PID 7（python）），等用完；不为它留主机，别的任务照常放", False))
        S["gp"], S["cpu"] = [], 2.5
        self.assertIn("占 2.5 核", self.m.place(x, S, self.NOW)[1])

    def test_guest_reserve_and_owner(self):
        # 借来的主机：给对方留的从卡的 free 与 total 里扣（多卡先挑没给对方留的）；对方超出预留（或刚回落）的卡不给，原因写明
        S = self.snap([self.card(0, free=30000.0, keep=8000.0, other=2000.0), self.card(1)], kept=True, who="对方", owner={"GPU-b"})
        self.assertEqual(self.m.place(self.job(vram=30.0), S, self.NOW)[1:],
                         ("没有可用显存够 30 GiB 的卡（提示值，另留 1 GiB，已扣给对方的预留）；对方在用卡 1（超出预留或刚回落，10 分钟内不放）", True))
        S["owner"] = set()
        self.assertEqual([c["uuid"] for c in self.both(self.job(vram=30.0), S)[0]], ["GPU-b"])
        self.assertEqual([c["uuid"] for c in self.both(self.job("e", excl="gpu", vram=1.0), S)[0]], ["GPU-b"])      # 独占：先挑没给对方留的
        S["cards"][0]["total"] = 10000.0
        self.assertEqual(self.both(self.job("e", excl="gpu", vram=1.0, allowed=[0]), S)[1],
                         "独占：没有放得下的卡（要显存 1 GiB，另留 1 GiB，已扣给对方的预留）")
        S["gp"] = [{"hpid": 7, "pid": None, "mb": 2000.0, "uuid": "GPU-a", "comm": "python", "owner": "other", "ka": False, "job": None, "_j": None}]
        self.assertEqual(self.m.place(self.job("e", excl="gpu", vram=1.0, allowed=[0]), S, self.NOW)[1:],
                         ("独占：对方在用卡（PID 7（python）），等用完；不为它留卡，别的任务照常放", False))

    def test_cpu_accounting(self):
        # CPU 像内存一样记账：配额 8 核，在跑的记 6 核，只剩 2；放不下的写“CPU 不够”（卡在资源上），推演同一个决定；
        # 要的比全停时能给的还多：放不下（不算卡在资源上）；按历史估的超过配额按整份算；cpus=0 不记；读不到配额不记 CPU
        S = self.snap([self.card(0)], [self.ran("r", ["GPU-a"], cpu=6.0)], cpu_cap=8, cpu_room=8.0)
        self.assertEqual(self.m.cpu_free(S), 2.0)
        self.assertEqual(self.both(self.job(cpus=2), S)[0][0]["uuid"], "GPU-a")
        self.assertEqual(self.both(self.job(cpus=3, cpu_src="提示值"), S)[1:], ("CPU 不够：要 3 核（提示值），按记账只剩 2.0 核（配额 8：在跑 1 个记 6 核）", True))
        self.assertEqual(S["code"], "cpu")
        self.assertEqual(self.m.place(self.job(cpus=3), self.m.sim_snapshot(S, None), self.NOW)[1], "CPU 不够")
        self.assertEqual(self.both(self.job(ngpu=0, cpus=3), S)[1:], ("CPU 不够：要 3 核（缺省 1 核），按记账只剩 2.0 核（配额 8：在跑 1 个记 6 核）", True))   # 不用卡的也要过
        self.assertEqual(self.both(self.job(cpus=0), dict(S, jobs=[self.ran("r", ["GPU-a"], cpu=8.0)]))[0][0]["uuid"], "GPU-a")
        S["cpu_room"] = 6.5                                                                        # labmon 之外占 1.5 核
        self.assertEqual(self.both(self.job(cpus=7, cpu_src="提示值"), S)[1:],                    # 没超配额：labmon 之外占着，等它们退下（不算卡在资源上）
                         ("CPU 不够：要 7 核（提示值），配额 8 核里 labmon 之外与给对方的预留此刻占 1.5 核，labmon 的任务全停也不够；"
                          "先等它们退下，一直占着再换主机或少开进程", False))
        self.assertEqual(S["code"], "cpu_other")
        self.assertEqual(self.m.place(self.job(cpus=7, cpu_src="提示值"), self.m.sim_snapshot(S, None), self.NOW)[1], "CPU 不够（labmon 之外占着）")
        self.assertEqual(self.both(self.job(cpus=9, cpu_src="提示值"), S)[1:],                    # 比配额还多：真放不下
                         ("放不下：要 9 核（提示值），这台容器配额只有 8 核；换配额大的主机或少开进程", False))
        self.assertEqual(S["code"], "nofit_cpu")
        self.assertEqual(self.m.place(self.job(cpus=9, cpu_src="提示值"), self.m.sim_snapshot(S, None), self.NOW)[1], "放不下（要的核数比容器配额还多）")
        hist = self.job(cpus=9, cpu_src="同名 近 1 次峰值 ×1.1")
        self.assertEqual(self.m.cpu_need(hist, S)[0], 6)                                           # 按历史估的：超过全停时能给的 6.5 核按整份，全停时照放
        self.assertEqual(self.both(hist, dict(S, jobs=[]))[0][0]["uuid"], "GPU-a")
        self.assertEqual(self.both(hist, S)[1:], ("CPU 不够：要 6 核（同名 近 1 次峰值 ×1.1；估计 9 核，封顶为 6 核（labmon 全停时能给的）），按记账只剩 0.5 核（配额 8：在跑 1 个记 6 核；labmon 之外占 1.5）", True))
        self.assertEqual(self.both(self.job(cpus=99), self.snap([self.card(0)], [self.ran("r", ["GPU-a"], cpu=6.0)]))[0][0]["uuid"], "GPU-a")

    def test_cpus0_not_blocked_when_overbooked(self):
        # 记账超过可放（实测比估计多、labmon 之外的变多、封顶放进来的）时 cpu_free 是负的：写了 cpus=0 的（不记账）照放，
        # 真放行与推演一致，没有原因代码（不成屏障、不计 CPU 被挡、不告警）；要核的照样“CPU 不够”。全停时能给的也是负的同样照放
        S = self.snap([self.card(0)], [self.ran("r", ["GPU-a"], cpu=4.5), self.ran("r2", [], cpu=3.0)], cpu_cap=7, cpu_room=7.0)
        self.assertEqual(self.m.cpu_free(S), -0.5)
        for x in (self.job(ngpu=0, cpus=0, cpu_src="提示值"), self.job(cpus=0, cpu_src="提示值"), self.job("hold_x", ngpu=1, cpus=0, hold=True)):
            cards, why, res = self.both(x, S)
            self.assertEqual((cards is not None, why, res, S["code"]), (True, None, False, None), x["name"])
        self.assertEqual(self.both(self.job(ngpu=0, cpus=1, cpu_src="提示值"), S)[1:], ("CPU 不够：要 1 核（提示值），按记账只剩 0.0 核（配额 7：在跑 2 个记 7.5 核）", True))
        S = dict(S, cpu_room=-0.5, jobs=[])                                                        # 借来的主机：对方用的超过了配额
        self.assertEqual(self.both(self.job(ngpu=0, cpus=0, cpu_src="提示值"), S)[0], [])
        self.assertIsNone(S["code"])

    def test_gpu_count_and_vram_shortages_have_distinct_reasons(self):
        x = self.job(ngpu=2, vram=2)
        one = self.snap([self.card(0, total=46068)])
        restricted = self.snap([self.card(0), self.card(1)])
        mixed = self.snap([self.card(0), self.card(1, total=2048)])
        for job, S, full, short in (
            (x, one, "放不下：要 2 张 GPU，这台只检测到 1 张；换有足够卡数的主机或减少用卡数", "放不下（GPU 卡数不足：要 2 张，只有 1 张）"),
            (dict(x, allowed=[0]), restricted, "放不下：要 2 张 GPU，这台检测到 2 张，清单限制后只有 1 张可选；调整清单的选卡范围或减少用卡数",
             "放不下（GPU 卡数不足：要 2 张，只有 1 张）"),
            (x, mixed, "放不下：要 2 张 GPU，每张要显存 2 GiB（提示值，另留 1 GiB），只有 1 张满足；换有足够显存和卡数的主机或拆小",
             "放不下（显存够的卡数不足：要 2 张，只有 1 张）"),
        ):
            with self.subTest(full=full):
                self.assertEqual(self.both(job, S), (None, full, False))
                self.assertEqual(self.m.place(job, self.m.sim_snapshot(S, None), self.NOW), (None, short, False))

    def test_memory_and_no_gpu(self):
        S = self.snap([self.card(0)], [self.ran("r", ["GPU-a"], ram=50.0)])
        self.assertEqual(self.m.ram_free(S), 40.0)
        self.assertEqual(self.both(self.job(ram=33.0), S)[1:], ("内存不够：要 33 GiB（提示值，另留 8），按记账只剩 40 GiB", True))
        self.assertEqual(self.m.place(self.job(ram=33.0), self.m.sim_snapshot(S, None), self.NOW)[1], "内存不够")
        self.assertEqual(self.both(self.job(), self.snap([]))[1:], ("看不到 GPU（nvidia-smi 无输出）", False))
        self.assertEqual(self.both(self.job(ngpu=0), self.snap([], room=None, margin=None, limit=None))[0], [])
        for code in self.m.WHY:                                                                    # 两种说法都能拼出来
            kw = {k: 1 for k in ("ram", "margin", "limit", "vram", "ngpu", "max", "n", "lim", "left", "cpus", "cap", "busy", "warm", "count")}
            kw.update({k: "x" for k in ("src", "taken", "tag", "name", "note", "who", "names", "kept", "idx", "held", "owner", "ka", "ka_s", "gang", "at", "available", "advice")})
            self.assertTrue(self.m.why_text(code, True, **kw) and self.m.why_text(code, False, **kw), code)


class SimulateTest(unittest.TestCase):
    """推演（simulate）：同一套放行规则往后排，在跑的按预计结束腾出资源。"""

    def setUp(self):
        self.m = load_worker({})
        self.now = 1_000_000.0

    def job(self, name, vram=19.0, dur=60, **kw):
        """清单上的一个任务（job_spec 的形状）：每张卡要 vram GiB（放行时另留 1 GiB），占卡按 40 GiB 的卡算。"""
        return dict({"name": name, "ngpu": 1, "vram": vram, "src": "提示值", "ram": 1.0, "ram_src": "提示值", "excl": None, "tag": None, "dur": dur, "hold": False,
                     "cpus": 1, "cpu_src": "缺省 1 核", "cards": vram / 40}, **kw)

    def test_parallel_queue_window(self):
        # #147：par=3 的队列在推演里同时排 3 行，第 4 行等前面有一行跑完；串行（不写 par）照旧一次一行
        jobs = [self.job("p%d" % i, vram=1.0, dur=10) for i in range(1, 5)]
        out, _ = self.run_([(0, "A", 40000.0)], [], [dict(self.q("a", jobs), par=3)])
        self.assertEqual(sorted(out[n][0] for n in ("p1", "p2", "p3", "p4")), [0.0, 0.0, 0.0, 10.0])
        out, _ = self.run_([(0, "A", 40000.0)], [], [self.q("a", [dict(j) for j in jobs])])
        self.assertEqual([out[n][0] for n in ("p1", "p2", "p3", "p4")], [0.0, 10.0, 20.0, 30.0])
        # 开始时同一车道已有 2 行在跑（快照 jobs 的 lane）：只再排 1 行
        run = [dict(self.ran("a|r%d" % i, "r%d" % i, 30, 1000.0), lane="a") for i in (1, 2)]
        out, _ = self.run_([(0, "A", 40000.0)], run, [dict(self.q("a", [dict(j) for j in jobs]), par=3)])
        self.assertEqual(sorted(out[n][0] for n in ("p1", "p2", "p3", "p4")), [0.0, 10.0, 20.0, 30.0])

    def test_duration_by_cards_at_start(self):
        # #67：推演按开跑时那张卡上的 labmon 任务数（含自己）取时长（job_spec 的 durk）：卡上已有 1 条时开跑的按 2 条算，再开的按 3 条算
        durk = lambda k: {"min": 10.0 * k}                                     # noqa: E731
        out, _ = self.run_([(0, "A", 40000.0)], [self.ran("r", "r", 100, 1000.0)],
                           [self.q("a", [self.job("a1", vram=1.0, durk=durk)]), self.q("b", [self.job("b1", vram=1.0, durk=durk)])])
        self.assertEqual(sorted((out["a1"][1], out["b1"][1])), [20.0, 30.0])
        out, _ = self.run_([(0, "A", 40000.0)], [], [self.q("a", [self.job("a1", vram=1.0, dur=7)])])   # 没给 durk：用 dur
        self.assertEqual(out["a1"][1], 7.0)

    def test_deadline_by_cut(self):
        # #139：推演里的截止按 job_spec 的 cut（已含余量）判，与真放行的 override_hit 同一个数；回填照旧按 dur × 1.2
        cut = (self.now + 3 * 3600, False)
        out, stuck = self.run_([(0, "A", 40000.0)], [], [self.q("a", [self.job("a1", dur=60, cut=200.0)]), self.q("b", [self.job("b1", dur=60)])], cut=cut)
        self.assertEqual((list(out), list(stuck)), (["b1"], ["a"]))             # a1 中间值 60 分钟，截止按同类最长的 200 分钟：3 小时内跑不完；b1 没给 cut：60 × 1.2
        self.assertEqual(self.m.cut_min(self.job("x", dur=50)), 60.0)
        self.assertIsNone(self.m.cut_min(self.job("x", dur=None)))

    def ran(self, key, name, end_min, vram_mb, t0=None):
        """开始时在卡 A 上跑着的任务（快照 jobs 的形状，显存记账 vram_mb），end_min 分钟后结束。"""
        return {"key": key, "project": key, "name": name, "t0": self.now if t0 is None else t0, "t1": self.now + end_min * 60, "gpus": ["A"],
                "vram": {"A": vram_mb}, "ram": 1.0, "cpu": 1.0, "excl": None, "tag": None, "hold": False, "ngpu": 1, "use": {}, "cards": vram_mb / 40000}

    def q(self, key, jobs, since=0, project=None, allowed=None):
        return {"key": key, "kind": "queue", "project": project or key, "allowed": allowed, "since": self.now - since, "jobs": jobs}

    def snap(self, cards, running, tags=None, room=None, cpu_room=None):
        """真放行那样的资源快照（Worker.snapshot 的形状）：cards [(序号, UUID, 总显存 MB)]，推演自己换成推演口径（sim_snapshot）。"""
        return {"cards": [{"i": i, "uuid": u, "total": t, "free": t, "keep": 0.0, "other": 0.0, "ka": False} for i, u, t in cards], "limit": None,
                "room": room, "margin": 8.0, "cpu_cap": None if cpu_room is None else int(cpu_room), "cpu_room": cpu_room, "jobs": running, "ext": [], "gp": [], "cpu": None, "holds": {}, "tags": tags or {}, "owner": set(),
                "who": "labmon 之外的进程", "kept": False, "cut": None, "brief": False}

    def run_(self, cards, running, queues, **kw):
        S = self.snap(cards, running, kw.pop("tags", None), kw.pop("room", None), kw.pop("cpu_room", None))
        out, stuck = self.m.simulate(self.now, S, queues, kw.pop("focus", set()), **kw)
        return {e["name"]: ((e["t0"] - self.now) / 60, e["t1"] and (e["t1"] - self.now) / 60, e["gpus"], e["after"]) for e in out}, stuck

    def test_cross_project_and_order(self):
        # b 的 b1 占着卡还要跑 60 分钟；a 的 a1 等显存，b1 跑完才轮到；b2 比 a2 先等，先排
        run = [self.ran("b", "b1", 60, 30000.0, t0=self.now - 600)]
        out, stuck = self.run_([(0, "A", 40000.0)], run, [self.q("a", [self.job("a1"), self.job("a2", 4.0, 30)], since=100),
                                                          self.q("b", [self.job("b2", 28.0, 120)])])
        self.assertEqual(out["a1"], (60.0, 120.0, ["A"], [["b", "b1"]]))
        self.assertEqual(out["b2"][:2], (120.0, 240.0))
        self.assertEqual(out["a2"][:2], (120.0, 150.0))
        self.assertEqual(stuck, {})

    def test_exclusive_hold_and_backfill(self):
        # 独占卡的任务轮到时留住卡，等 x1 跑完（10 分钟后）；small 5 分钟（×1.2）在那之前跑得完，回填进去；long 要 20 分钟，等独占跑完
        out, _ = self.run_([(0, "A", 40000.0)], [self.ran("x", "x1", 10, 1000.0)],
                           [self.q("e", [self.job("ex", 1.0, 30, excl="gpu")], since=10), self.q("s", [self.job("small", 1.0, 5)], since=5),
                            self.q("l", [self.job("long", 1.0, 20)], since=1)])
        self.assertEqual(out["ex"][:2], (10.0, 40.0))
        self.assertEqual(out["small"][:2], (0.0, 5.0))
        self.assertEqual(out["long"][:2], (40.0, 60.0))

    def test_stuck_and_deadline(self):
        # 放不下的（要的比卡大）一直排不上；没估时的占位任务挡住后面；续租截止前跑不完的不放
        out, stuck = self.run_([(0, "A", 40000.0)], [], [self.q("big", [self.job("huge", 88.0)]),
                                                         self.q("h", [self.job("hold1", 0.0, None, ngpu=0, hold=True), self.job("after_hold")]),
                                                         self.q("d", [self.job("short", dur=30), self.job("long", dur=150)])],
                               cut=(self.now + 3 * 3600, False))
        self.assertEqual(stuck["big"], "一直排不上，放不下（要的比卡的显存还大）")
        self.assertEqual(stuck["h"], "前面的占位任务不知道何时放行")
        self.assertEqual((out["hold1"][0], out["hold1"][1]), (0.0, None))
        self.assertEqual(out["short"][:2], (0.0, 30.0))
        self.assertNotIn("long", out)                         # 30 + 150×1.2 分钟 > 3 小时
        self.assertIn("截止前跑不完", stuck["d"])

    def test_stuck_on_dep_marked(self):
        # #183：排不上的队列里停在依赖上的记进 on_dep（写了依赖、等的不知道何时跑完的那一行；前面的占位任务不知道何时放行的那个占位任务），
        # 别的原因（放不下、时长不明、截止前跑不完）不记：offers 只把后者当“原处跑不了”
        on_dep = {}
        out, stuck = self.run_([(0, "A", 40000.0)], [], [self.q("big", [self.job("huge", 88.0)]),
                                                         self.q("h", [self.job("hold1", 0.0, None, ngpu=0, hold=True), self.job("after_hold")]),
                                                         self.q("w", [self.job("w0", dur=10), self.job("w1", dur=10, deps=["ghost"])]),
                                                         self.q("u", [self.job("u0", 1.0, None), self.job("u1", 1.0)]),
                                                         self.q("d", [self.job("short", 1.0, dur=30), self.job("long", 1.0, dur=150)])],
                               cut=(self.now + 3 * 3600, False), on_dep=on_dep)
        self.assertEqual(set(stuck), {"big", "h", "w", "u", "d"})
        self.assertEqual((stuck["h"], stuck["w"]), ("前面的占位任务不知道何时放行", "w1 等的 ghost 跑不成或不知道何时跑完"))
        self.assertEqual(on_dep, {"h": "hold1", "w": "w1"})

    def test_long_wait_barrier(self):
        # 等了 31 分钟、显存不够的 big 成了屏障，预计 20 分钟后 r1 跑完才放得下：small 10 分钟（×1.2）在那之前跑得完，回填；
        # slow 要 30 分钟，会推迟 big，让位到 big 放行后
        out, _ = self.run_([(0, "A", 40000.0)], [self.ran("r", "r1", 20, 30000.0)],
                           [self.q("big", [self.job("big", 24.0, 10)], since=31 * 60), self.q("small", [self.job("small", 1.0, 10)], since=60),
                            self.q("slow", [self.job("slow", 1.0, 30)], since=30)])
        self.assertEqual(out["big"][:2], (20.0, 30.0))
        self.assertEqual(out["small"][:2], (0.0, 10.0))
        self.assertEqual(out["slow"][:2], (20.0, 50.0))

    def test_unknown_duration_not_zero(self):
        # 时长不明的 a1 排上后不知道何时结束：同队列的 a2 与要等它腾显存的 b1 都排不上、写明原因（以前按 0 分钟算，几个都挤在同一刻）；
        # 放得下的 c1 照排
        out, stuck = self.run_([(0, "A", 40000.0)], [], [self.q("a", [self.job("a1", 28.0, None), self.job("a2", 28.0, None)]),
                                                         self.q("b", [self.job("b1", 28.0, 10)]), self.q("c", [self.job("c1", 4.0, 10)])])
        self.assertEqual(out["a1"][:2], (0.0, None))
        self.assertEqual(out["c1"][:2], (0.0, 10.0))
        self.assertNotIn("b1", out)
        self.assertEqual(stuck, {"a": "前面的 a1 不知道要跑多久（没估时也没有同类历史）", "b": "等 a1 腾出资源，它不知道要跑多久"})

    def test_fair_share_and_weight(self):
        # 一张卡一次只放得下一个：a 近期用得多（5 卡·时），先排 b 的两个；a 权重 10 时按 用量÷权重 比，两边交替
        jobs = lambda p: [self.job(p + "1", 28.0, 60), self.job(p + "2", 28.0, 60)]
        qs = lambda: [self.q("a", jobs("a"), since=100), self.q("b", jobs("b"), since=50)]
        out, _ = self.run_([(0, "A", 40000.0)], [], qs(), use={"a": 5.0})
        self.assertEqual([out[n][0] for n in ("b1", "b2", "a1", "a2")], [0.0, 60.0, 120.0, 180.0])
        out, _ = self.run_([(0, "A", 40000.0)], [], qs(), use={"a": 5.0}, pol={"cap": 1800, "hl": 86400, "w": {"a": 10.0}})
        self.assertEqual([out[n][0] for n in ("b1", "a1", "a2", "b2")], [0.0, 60.0, 120.0, 180.0])

    def test_reservation_matches_real_admission(self):
        # 推演里放行的任务按估计值记显存（与真放行的记账一样，另留的 1 GiB 只在放行时看）：40 GiB 的卡上两个 19 GiB 的一起跑；
        # 以前推演多记了 1 GiB，第二个要等第一个跑完，与真放行不一致
        out, _ = self.run_([(0, "A", 40000.0)], [], [self.q("a", [self.job("a1", 19.0, 60)]), self.q("b", [self.job("b1", 19.0, 10)])])
        self.assertEqual((out["a1"][0], out["b1"][0]), (0.0, 0.0))
        out, _ = self.run_([(0, "A", 40000.0)], [], [self.q("a", [self.job("a1", 20.0, 60)]), self.q("b", [self.job("b1", 19.0, 10)])])
        self.assertEqual((out["a1"][0], out["b1"][0]), (0.0, 60.0))

    def test_cpu_frees_later(self):
        # 推演同样记 CPU：配额 4 核、b1 记 3 核还要跑 30 分钟，要 2 核的 a1 等 b1 跑完；cpus=0 的 z1 不记，马上开始
        run = [dict(self.ran("b", "b1", 30, 1000.0), cpu=3.0)]
        out, stuck = self.run_([(0, "A", 40000.0)], run, [self.q("a", [self.job("a1", 1.0, 10, cpus=2)], since=100),
                                                          self.q("z", [self.job("z1", 1.0, 10, cpus=0)])], cpu_room=4.0)
        self.assertEqual((out["a1"][:2], out["a1"][3]), ((30.0, 40.0), [["b", "b1"]]))
        self.assertEqual(out["z1"][:2], (0.0, 10.0))
        out, stuck = self.run_([(0, "A", 40000.0)], run, [self.q("a", [self.job("a1", 1.0, 10, cpus=5, cpu_src="提示值")])], cpu_room=4.0)
        self.assertEqual(stuck["a"], "一直排不上，放不下（要的核数比容器配额还多）")

    def test_usage_and_card_share(self):
        # 用量：跑完的按半衰期衰减（一个半衰期前跑了 1 小时）；在跑的已跑部分衰减、预计还要跑的照记
        h = 3600.0
        u = self.m.usage([("a", 1.0, self.now - 2 * h, self.now - h), ("b", 0.5, self.now - h / 2, self.now + h / 2)], self.now, h)
        self.assertAlmostEqual(u["a"], 0.25 / math.log(2), places=4)
        self.assertAlmostEqual(u["b"], 0.5 * (1 - 0.5 ** 0.5) / math.log(2) + 0.25, places=4)
        cs = self.m.card_share
        self.assertEqual((cs(1, 12.0, None, 48.0, 2), cs(1, 12.0, "gpu", 48.0, 2), cs(1, 0.0, "host", 48.0, 2), cs(0, 0.0, None, 48.0, 2)),
                         (0.25, 1.0, 2.0, 0.0))


class DurationTest(unittest.TestCase):
    """任务要跑多久（duration）：同类的 实际/估时、借来的比值（同 tag › 同前缀 › 同一清单 › 本项目，中位数）、清单估时；各主机的历史一起看；写进状态给看板。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name).resolve()
        self.m = worker_module(self.d)

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def rec(name, mins, est=None, **kw):
        return dict({"name": name, "project": "bp", "rc": "0", "min": mins, "est_min": est, "ram_peak": 1.0, "t1": 1794412800}, **kw)

    def dur(self, hist, name, est=None, **kw):
        return self.m.duration(hist, {"name": name, "project": "bp", "est_min": est}, **kw)

    def test_rules(self):
        # 构造历史估时与实际耗时：bert 估 160 实际约 125，vit 估 400 实际约 245，两个探针估 20、5 实际 1 分钟
        hist = [self.rec("p1_sst2_bert_clean_s42", 122.0, 160), self.rec("p1_sst2_bert_clean_s43", 127.0, 160),
                self.rec("p1_cifar_vit_clean_s42", 247.0, 400), self.rec("p1_cifar_vit_clean_s43", 241.0, 400),
                self.rec("p1_probe_abpc_b128", 0.8, 20), self.rec("p1_probe_abpc_b128_full", 1.0, 5)]
        d = self.dur(hist, "p1_sst2_bert_clean_s44", 160)
        self.assertAlmostEqual(d["min"], 124.5, delta=0.1)                     # 同类 实际/估时 中位数，不被探针与 vit 拉低
        self.assertIn("同类近 2 次 实际/估时", d["src"])
        self.assertEqual((d["cls"], d["same"]), ("p1_sst2_bert_clean", True))                  # same：同类历史给的（读写拥塞嫌疑只认它）
        d = self.dur(hist, "p1_cifar_vit_wu_s42", 420)                         # 新类型：借同前缀 p1_ 的比值，取中位数（#113）；两个探针估时偏了 5 倍以上，不借（#134）
        self.assertFalse(d["same"])
        self.assertEqual((d["k"], d["src"]), (0.69, "同前缀 p1_ 近 4 个 实际/估时 ×0.69"))
        self.assertEqual(self.m.duration(hist, {"name": "p1_sst2_bert_clean_s44", "project": "a1", "est_min": 30})["src"], "清单估时")   # 别的项目的记录不看
        self.assertIsNone(self.dur(hist, "p1_new"))                            # 没估时、没同类
        hist.append(self.rec("p1_hold_s42", 30.0, 900))
        self.assertEqual(self.dur(hist, "p1_hold_s43", 900), {"min": 900, "src": "清单估时", "k": None, "cls": "p1_hold", "same": False,
                                                              "cut": 1080.0, "cut_src": "900 × 余量 1.2"})   # 占位任务：不看同类、不折算
        self.assertIsNone(self.dur(hist, "p1_hold_s43"))
        self.assertEqual(self.dur(hist, "p1_cifar_vit_clean_s44")["min"], 244.0)   # 没写估时：同类实际用时中位数

    def test_fallback_tiers(self):
        # #113：没有同名历史时依次借 同 tag › 同名字前缀 › 同一清单 › 本项目 的 实际/估时（各取中位数、至少 2 条），不被要跑几小时的长任务主导
        R = "/data/bp"
        hist = [self.rec("exp_m1_s1", 10.0, 25, tag="proj-b", root=R, queue="q1"), self.rec("exp_m2_s1", 12.5, 25, tag="proj-b", root=R, queue="q1"),
                self.rec("exp_m3_s1", 15.0, 25, tag="proj-b", root=R, queue="q1"),                          # 同 tag：0.4、0.5、0.6
                self.rec("exp_n1_s1", 20.0, 25, root=R, queue="q2"), self.rec("exp_n2_s1", 22.5, 25, root=R, queue="q2"),   # 同前缀 exp_ 另两条：0.8、0.9
                self.rec("z_a1", 30.0, 25, root=R, queue="q2"), self.rec("z_a2", 35.0, 25, root=R, queue="q2"),           # 同清单 q2 另两条：1.2、1.4
                self.rec("big_s1", 900.0, 300, root=R, queue="q3"), self.rec("big_s2", 900.0, 300, root=R, queue="q3"),   # 长训练：×3
                self.rec("solo_a1", 50.0, 25, tag="solo", root=R, queue="q3")]                                          # 同 tag 只有 1 条：×2
        dur = lambda name, **kw: self.m.duration(hist, dict({"name": name, "project": "bp", "est_min": 25}, **kw))   # noqa: E731
        d = dur("exp_m4_s1", tag="proj-b", root=R, queue="q1")
        self.assertEqual((d["min"], d["src"], d["k"], d["same"]), (12.5, "同 tag proj-b 近 3 个 实际/估时 ×0.50", 0.5, False))
        d = dur("exp_k1_s1", root=R, queue="q9")
        self.assertEqual((d["min"], d["src"]), (15.0, "同前缀 exp_ 近 5 个 实际/估时 ×0.60"))
        d = dur("y_k1", root=R, queue="q2")
        self.assertEqual((round(d["min"], 6), d["src"]), (26.25, "同一清单近 4 个 实际/估时 ×1.05"))
        d = dur("y_k1", tag="solo", root=R, queue="q9")                     # 同 tag 只有 1 条不够，前缀、清单都没有：本项目的中位数，不按时长加权（加权是 ×2.0）
        self.assertEqual((round(d["min"], 6), d["src"]), (25 * 1.05, "本项目近 10 个 实际/估时 ×1.05"))
        self.assertIsNone(dur("exp_m4_s1", tag="proj-b", root=R, queue="q1", est_min=None))   # 没写估时：借来的比例不给时长
        self.assertEqual(self.m.duration(hist, {"name": "exp_m4_s1", "project": "a1", "est_min": 25, "tag": "proj-b"})["src"], "清单估时")   # 别的项目的不借
        # #139：实际/估时 不在 [1/3, 3] 的，几个不同的同类都这么偏（一贯偏差）时照借；只有一个同类偏（#134 一次写错）不借
        lo = [self.rec("p_%d" % i, 1.0, 30, tag="probe") for i in range(3)]   # 三个不同的探针都 ×1/30
        self.assertEqual(self.m.duration(lo, {"name": "q_1", "project": "bp", "est_min": 30, "tag": "probe"})["src"], "同 tag probe 近 3 个 实际/估时 ×0.03")
        one = [self.rec("p_s%d" % i, 1.0, 30, tag="probe") for i in range(3)]   # 同一类（p）跑了三次
        self.assertEqual(self.m.duration(one, {"name": "q_1", "project": "bp", "est_min": 30, "tag": "probe"})["src"], "清单估时")
        one.append(self.rec("r_1", 10.0, 30, tag="probe"))                     # 边界 1/3 本身算可信，只有它一条：不够 2 条
        self.assertEqual(self.m.duration(one, {"name": "q_1", "project": "bp", "est_min": 30, "tag": "probe"})["src"], "清单估时")
        one.append(self.rec("r_2", 90.0, 30, tag="probe"))                     # 另一端 ×3 也算
        self.assertEqual(self.m.duration(one, {"name": "q_1", "project": "bp", "est_min": 30, "tag": "probe"})["k"], round((1 / 3 + 3) / 2, 3))

    def test_wrong_est_does_not_inflate(self):
        # #134：同类早先误写 est_min=3、实际 28–53 分钟（×11）；之后改成 35 并换了新 tag：以前按 ×11.33 估成 397 分钟（约定归还前一直不放）
        hist = [self.rec("exp_x_s1", 28.0, 3, tag="old"), self.rec("exp_x_s2", 34.0, 3, tag="old"), self.rec("exp_x_s3", 53.0, 3, tag="old")]
        d = self.dur(hist, "exp_x_s0", 35)
        self.assertEqual((d["min"], d["src"], d["k"], d["same"]),
                         (34.0, "同类近 3 次实际用时（当时估时与实际差 ×11.3，不按比值折算）", round(34 / 35, 3), True))
        self.assertAlmostEqual(self.dur(hist, "exp_x_s0", 3)["min"], 34.0)           # 估时没改（还是 3）：同估时的比值，照旧 = 实际
        hist.append(self.rec("exp_x_s4", 42.0, 35, tag="new"))                       # 按新估时跑完一次：以估时相同的为准
        d = self.dur(hist, "exp_x_s0", 35)
        self.assertEqual((round(d["min"], 6), d["src"]), (42.0, "同类近 1 次 实际/估时 ×1.20"))
        # 估时改了、但旧的比值可信（任务确实变大，估时跟着改）：照旧按比值折算改过的估时
        grow = [self.rec("g_s1", 50.0, 40), self.rec("g_s2", 60.0, 40)]
        self.assertEqual(self.dur(grow, "g_s3", 80)["src"], "同类近 2 次 实际/估时 ×1.38")
        # 写错的那几条也不借给同前缀、同 tag 的别的名字（以前同前缀 exp_ ×3.00 → 105 分钟）
        d = self.dur(hist[:3], "exp_y_s0", 35)
        self.assertEqual((d["min"], d["src"]), (35, "清单估时"))
        d = self.m.duration(hist[:3] + [self.rec("exp_z_s1", 20.0, 25), self.rec("exp_z_s2", 30.0, 25)], {"name": "exp_y_s0", "project": "bp", "est_min": 35, "tag": "old"})
        self.assertEqual(d["src"], "同前缀 exp_ 近 2 个 实际/估时 ×1.00")         # 同 tag 只有写错的：跳到同前缀里可信的

    def test_list_rows_pass_tag_and_list(self):
        # #113：清单任务经 Worker.dur_k 算时长，要把清单行的 tag 与所在清单传进 duration；别的主机的同 tag 记录一样借（多主机）
        h = Hosts(self.d / "hosts")
        try:
            qs = h.queues({"bp": ["exp_m4_s1|true   # tag=proj-b est_min=25", "y_k1|true   # est_min=25"]})
            root = qs[0]["root"]
            h.usage("29", [self.rec("exp_m1_s1", 10.0, 25, tag="proj-b"), self.rec("exp_m2_s1", 15.0, 25, tag="proj-b"),
                           self.rec("big_s1", 600.0, 200, root=root, queue="jobs/q.txt"), self.rec("big_s2", 600.0, 200, root=root, queue="jobs/q.txt")])
            w = h.worker("t")
            w.queue_durs(qs)
            self.assertEqual((w.durs["bp"]["exp_m4_s1"]["min"], w.durs["bp"]["exp_m4_s1"]["src"]), (12.5, "同 tag proj-b 近 2 个 实际/估时 ×0.50"))
            self.assertEqual(w.durs["bp"]["y_k1"]["src"], "同一清单近 2 个 实际/估时 ×3.00")
            self.assertEqual(w.req_dur({"key": "bp", "kind": "queue", "name": "exp_m4_s1"}), 12.5)    # 截止前的准入取的同一份
            j = {"name": "exp_m4_s1", "project": "bp", "est_min": 25.0, "tag": "proj-b", "q": qs[0], "kind": "queue", "t0": h.now(), "gpus": []}
            self.assertEqual(w.req_dur(j, 1), 12.5)                                                  # 运行中任务（run_end 传 k）：清单从 j["q"] 取
        finally:
            h.close()

    def test_wrong_est_across_hosts_and_deadline_why(self):
        # #134 多主机：写错估时的那几条记在别的主机（29），借来的主机（t）上改对估时的行按同类实际用时估；约定归还前跑不完的原因写明依据
        h = Hosts(self.d / "hosts")
        try:
            qs = h.queues({"bp": ["exp_x_s0|true   # tag=new est_min=35", "exp_y_s0|true   # tag=new est_min=35"]})
            h.usage("29", [self.rec("exp_x_s1", 28.0, 3, tag="old"), self.rec("exp_x_s2", 34.0, 3, tag="old"), self.rec("exp_x_s3", 53.0, 3, tag="old")])
            w = h.worker("t")
            w.queue_durs(qs)
            self.assertEqual((w.durs["bp"]["exp_x_s0"]["min"], w.durs["bp"]["exp_y_s0"]["src"]), (34.0, "清单估时"))
            w.ovr = [{"kind": "deadline", "target": "borrow", "at": time.time() + 30 * 60}]
            r = {"key": "bp", "kind": "queue", "name": "exp_x_s0", "project": "bp"}
            why = w.override_hit(r)[1]
            # 截止按同类近 3 次里最长的 53 分钟（中间值 34 × 1.2 = 41 盖不住，#139）
            self.assertTrue(why.endswith("前跑不完（估 53 分钟 = 同类近 3 次里最长的（中间值 34）；同类近 3 次实际用时（当时估时与实际差 ×11.3，不按比值折算））"), why)
            w.ovr[0]["at"] = time.time() + 55 * 60
            self.assertIsNone(w.override_hit(r))                                 # 以前估 397 × 1.2 分钟，一直挡着
        finally:
            h.close()

    def test_filters(self):
        hist = [self.rec("x_s1", 100.0, 100), self.rec("x_s2", 50.0, 100, gpu="V100"),        # 别的型号不认
                self.rec("x_s3", 200.0, 100, with_gpu=["y_s1"]),                              # 和别的任务同卡、不知道并行几条（旧行）：有知道的就不用
                self.rec("x_s4", 10.0, 100, requeued=True), self.rec("x_s5", 30.0, 100, rc="143")]   # 停下重排、失败的不算
        d = self.dur(hist, "x_s9", 100, model="NVIDIA RTX A6000")
        self.assertEqual((d["min"], d["src"]), (100.0, "同类近 1 次 实际/估时 ×1.00"))

    def test_by_concurrency(self):
        # #67：同类挤着跑与单跑差得多时，按预计的同卡并行数挑记录：k=1 取单跑的，k=6 取并行约 6 条的；旧行没有 conc：同卡没别的任务当 1，其余不知道、排最后
        hist = [self.rec("v_s1", 20.0, 30, conc=1.0), self.rec("v_s2", 21.0, 30, with_gpu=[]),
                self.rec("v_s3", 60.0, 30, conc=6.0), self.rec("v_s4", 64.0, 30, conc=5.4), self.rec("v_s5", 90.0, 30, with_gpu=["w_s1"])]
        self.assertAlmostEqual(self.dur(hist, "v_s9", 30)["min"], 20.5)
        d = self.dur(hist, "v_s9", 30, k=6)
        self.assertEqual((round(d["min"], 6), d["src"]), (62.0, "同类近 2 次（同卡并行约 5.7 条） 实际/估时 ×2.07"))
        self.assertEqual(self.dur(hist, "v_s9", k=6)["src"], "同类近 2 次（同卡并行约 5.7 条）实际用时")
        old = [self.rec("v_s5", 90.0, 30, with_gpu=["w_s1"]), self.rec("v_s6", 80.0, 30, with_gpu=["w_s2"])]   # 都不知道并行数：取最新的几条
        self.assertEqual(self.dur(old, "v_s9", k=3)["min"], 85.0)
        # 项目比值同样按并行数挑：新类在挤着跑的项目里，按挤着跑的比值折算
        d = self.dur(hist + [self.rec("u_s1", 10.0, 30, conc=1.0), self.rec("u_s2", 10.0, 30, conc=1.0)], "new_s1", 90, k=6)
        self.assertEqual(d["k"], round((60 + 64) / 60, 3))

    def test_running_siblings_by_progress(self):
        # #67：新类（sm_vit）没有跑完的同类，清单写 90 分钟；在跑的同类按日志进度估约 300 分钟：排队的按它估，不按清单估时，也不按项目比值
        hist = [self.rec("u_s1", 10.0, 30), self.rec("u_s2", 10.0, 30)]
        d = self.dur(hist, "vit_s43", 90, run=[300, 310])
        self.assertEqual((d["min"], d["src"], d["same"]), (305.0, "同类在跑的 2 个按进度估", False))
        hist.append(self.rec("vit_s41", 280.0, 90))                     # 同类有跑完的：回到同类历史
        self.assertIn("同类近 1 次", self.dur(hist, "vit_s43", 90, run=[300])["src"])
        w = self.m.Worker("t")                                                # Worker：在跑的同类按 eta.json（开跑后写的）算总长，排队的同类按它，在跑的自己不算
        now = time.time()
        w.running = {"a": {"key": "a", "name": "vit_s42", "project": "bp", "t0": now - 9000, "gpus": ["G"]},
                     "b": {"key": "b", "name": "hold_x", "project": "bp", "t0": now - 60, "gpus": []}}
        w.eta, w.eta_prog, w.eta_t = {"bp|vit_s42": now + 9000, "bp|hold_x": now + 60}, {"bp|vit_s42", "bp|hold_x"}, now - 30
        self.assertEqual(w.run_tot(), {("bp", "vit"): [("vit_s42", 300)]})
        root = self.d / "bp"
        (root / "jobs").mkdir(parents=True)
        (root / "jobs" / "q.txt").write_text("vit_s42|true   # est_min=90\nvit_s44|true   # est_min=90\n")
        q = self.m.load_queue({"_slug": "k", "root": str(root), "jobs": "jobs/q.txt", "project": "bp"})
        w.queue_durs([q])
        self.assertEqual(w.durs["k"]["vit_s44"]["src"], "同类在跑的 1 个按进度估")
        self.assertEqual(w.durs["k"]["vit_s44"]["min"], 300)
        self.assertEqual(w.durs["k"]["vit_s42"]["src"], "清单估时")      # 在跑的自己：不拿自己的进度估自己

    def test_eta_prog_filters_run_tot_and_fit(self):
        # #149：eta.json 的 prog 标记真正按进度外推的任务；无进度在跑任务不进 run_tot（落回借比值/清单估时），但 jobs 仍给 run_end 用
        w = self.m.Worker("t")
        now = time.time()
        w.hist = [self.rec("u_s1", 20.0, 10), self.rec("u_s2", 20.0, 10)]          # 本项目比值 ×2.00
        w.running = {"a": {"key": "a", "name": "vit_s42", "project": "bp", "t0": now - 600, "est_min": 90, "gpus": ["G"]}}
        root = self.d / "bp2"
        (root / "jobs").mkdir(parents=True)
        (root / "jobs" / "q.txt").write_text("vit_s42|true   # est_min=90\nvit_s44|true   # est_min=90\n")
        q = self.m.load_queue({"_slug": "k", "root": str(root), "jobs": "jobs/q.txt", "project": "bp"})

        # 看板写了 jobs 但 prog 为空（在跑的还没出进度）：不进 run_tot，排队同类落回本项目借比值（180），run_end 仍用 jobs
        Path(w.p.eta).parent.mkdir(parents=True, exist_ok=True)
        Path(w.p.eta).write_text(json.dumps({"t": now - 10, "jobs": {"bp|vit_s42": now + 4800}, "prog": []}))
        w.load_eta()
        self.assertEqual(w.eta_prog, set())
        self.assertEqual(w.run_tot(), {})
        self.assertAlmostEqual(w.run_end(w.running["a"], now), now + 4800, delta=1)
        w.queue_durs([q])
        self.assertEqual((w.durs["k"]["vit_s44"]["min"], w.durs["k"]["vit_s44"]["src"]), (180.0, "本项目近 2 个 实际/估时 ×2.00"))

        # fit 同口径：prog 为空时不进 runs，有 prog 时才算按进度估
        fh = object.__new__(self.m.FitHost)
        fh.st = {"running": [{"name": "vit_s42", "project": "bp", "t0": now - 600, "use": {"sus_s": 120.0}}]}
        fh.eta = {"t": now - 10, "jobs": {"bp|vit_s42": now + 17400}, "prog": []}
        self.assertEqual(fh.runs({"project": "bp", "name": "vit_s44"}), [])
        fh.eta["prog"] = ["bp|vit_s42"]
        self.assertEqual(fh.runs({"project": "bp", "name": "vit_s44"}), [298])     # (18000 - 120) / 60 = 298

        # 看板把任务放进 prog 后：run_tot 采纳，排队同类走“按进度估”
        Path(w.p.eta).write_text(json.dumps({"t": now - 5, "jobs": {"bp|vit_s42": now + 17400}, "prog": ["bp|vit_s42"]}))
        w.eta_m = None
        w.load_eta()
        self.assertEqual(w.run_tot(), {("bp", "vit"): [("vit_s42", 300)]})
        w.queue_durs([q])
        self.assertEqual((w.durs["k"]["vit_s44"]["min"], w.durs["k"]["vit_s44"]["src"]), (300.0, "同类在跑的 1 个按进度估"))

        # 不含 prog 字段的旧 eta.json：不留旧版兼容回退，视作无按进度外推（落回借比值/清单估时，避免估时回声）
        Path(w.p.eta).write_text(json.dumps({"t": now - 2, "jobs": {"bp|vit_s42": now + 17400}}))
        w.eta_m = None
        w.load_eta()
        self.assertEqual(w.eta_prog, set())
        self.assertEqual(w.run_tot(), {})
        fh.eta = {"t": now - 2, "jobs": {"bp|vit_s42": now + 17400}}
        self.assertEqual(fh.runs({"project": "bp", "name": "vit_s44"}), [])

    def test_concurrency_by_ratio(self):
        # #138：以前容差是“最接近的差 + 1”，单跑（conc 1）与两条挤一张卡（conc 2）落在一档，k=1、2、4 都给 120；按比例的差 |c − k| / k 分开
        hist = [self.rec("a_s%d" % i, 60.0, 60, conc=1.0) for i in range(3)] + [self.rec("a_s%d" % (i + 3), 120.0, 60, conc=2.0) for i in range(3)]
        self.assertEqual([self.dur(hist, "a_s9", 60, k=k)["min"] for k in (1, 2, 4)], [60.0, 120.0, 120.0])
        self.assertEqual(self.dur(hist + [self.rec("a_s7", 70.0, 60, conc=1.2)], "a_s9", 60)["min"], 60.0)   # 按时间加权的 1.2 仍算单跑那一档
        # 只有 1 条对得上：同类用它（不被更多挤着跑的淹掉）；借比值的各档至少 2 条，放宽到第 2 近的
        one = [self.rec("a_s1", 60.0, 60, conc=1.0)] + [self.rec("a_s%d" % i, 120.0, 60, conc=2.0) for i in range(2, 6)]
        self.assertEqual(self.dur(one, "a_s9", 60)["min"], 60.0)
        self.assertEqual(self.dur(one, "b_s9", 60)["src"], "本项目近 5 个 实际/估时 ×2.00")
        self.assertEqual(self.m.near(one, 1, 5, 2), one)

    def test_consistent_bias_borrowed(self):
        # #139：本项目 20 条不同类的任务都是估 30、实际 120（×4）：新名字以前按清单估时 30（绝对区间 [1/3, 3] 把一贯的偏差当写错）；×2.67 时反倒给 80
        hist = [self.rec("c%d_x" % i, 120.0, 30) for i in range(20)]
        d = self.dur(hist, "new_x", 30)
        self.assertEqual((d["min"], d["src"], d["cut"]), (120.0, "本项目近 20 个 实际/估时 ×4.00", 144.0))
        # 夹着一个离群的（×40，写错）：离中位数 3 倍以上，不借
        d = self.dur(hist[:5] + [self.rec("w_x", 1200.0, 30)], "new_x", 30)
        self.assertEqual(d["src"], "本项目近 5 个 实际/估时 ×4.00")

    def test_other_model_ratio(self):
        # #139：同类在 A 型号上 5 次都 200 分钟（估 60），在 B 型号上以前按清单估时 60（4 小时的约定截止前照放）。
        # 借别的型号上同类的 实际/估时（速度不同，只借比值），截止按 × 1.5；同型号别的名字的比值排在它后面
        hist = [self.rec("b_s%d" % i, 200.0, 60, gpu="A") for i in range(5)] + [self.rec("u_%d" % i, 30.0, 30, gpu="B") for i in range(3)]
        d = self.dur(hist, "b_s9", 60, model="B")
        self.assertEqual((round(d["min"], 6), d["src"], d["same"]), (200.0, "别的型号 A 上同类近 5 次 实际/估时 ×3.33", False))
        self.assertEqual((round(d["cut"], 6), d["cut_src"]), (300.0, "200 × 余量 1.5"))
        self.assertIsNone(self.dur(hist, "b_s9", model="B"))                    # 没写估时：别的型号的实际用时不直接用
        self.assertEqual(self.dur(hist, "z_1", 60, model="B")["src"], "本项目近 3 个 实际/估时 ×1.00")   # 别的名字：同型号的比值优先
        two = hist[:5] + [self.rec("c_s%d" % i, 200.0, 60, gpu="A") for i in range(3)]   # 别的名字、同型号没有：借别的型号的（偏 3 倍以上，要两个同类都这么偏）
        d = self.dur(two, "z_1", 60, model="B")
        self.assertEqual((round(d["min"], 6), d["src"], round(d["cut"], 6)), (200.0, "别的型号 A 上本项目近 8 个 实际/估时 ×3.33", 300.0))
        self.assertEqual(self.dur(hist[:5], "z_1", 60, model="B")["src"], "清单估时")
        self.assertEqual(self.dur(hist, "b_s9", 60, model="A")["src"], "同类近 5 次 实际/估时 ×3.33")    # 同型号的照旧

    def test_deadline_cut(self):
        # #139：截止用的时长 = max(中间值 × 1.2, 同类挑出的那几次里最长的)；只有清单估时 × 1.5。
        # 同类 5 次 [50, 55, 60, 80, 90]：以前截止按 60 × 1.2 = 72 判，5 次里 2 次超过它
        hist = [self.rec("d_s%d" % i, float(x), 60) for i, x in enumerate([50, 55, 60, 80, 90])]
        d = self.dur(hist, "d_s9", 60)
        self.assertEqual((d["min"], d["cut"], d["cut_src"]), (60.0, 90.0, "同类近 5 次里最长的（中间值 60）"))
        d = self.dur(hist, "d_s9")                                               # 没写估时：同类实际用时，最长的同样
        self.assertEqual((d["min"], d["cut"]), (60.0, 90.0))
        d = self.dur(hist[:1] * 3, "d_s9", 60)                                   # 波动小：中间值 × 1.2
        self.assertEqual((d["cut"], d["cut_src"]), (60.0, "50 × 余量 1.2"))
        d = self.dur([], "e_1", 40)
        self.assertEqual((d["min"], d["cut"], d["cut_src"]), (40, 60.0, "40 × 余量 1.5"))
        d = self.dur([], "e_1", 40, run=[100, 130])                             # 在跑同类按进度估的：同样与最长的取大
        self.assertEqual((d["min"], d["cut"]), (115.0, 138.0))
        d = self.dur([], "e_1", 40, run=[100, 160])
        self.assertEqual((d["cut"], d["cut_src"]), (160, "同类在跑的 2 个里最长的（中间值 130）"))

    def test_borrowed_deadline_other_model(self):
        # #139 多主机：同类在 29（A 型号）上跑过 5 次 200 分钟（估 60）；借来的主机 t 是 B 型号，约定归还在 4 小时后。
        # 以前 t 上按清单估时 60 × 1.2 放行、实际约 200 分钟跑不完；现在截止按 200 × 1.5 = 300 分钟，不放，原因写明依据
        h = Hosts(self.d / "hosts")
        try:
            qs = h.queues({"bp": ["b_s9|true   # est_min=60"]})
            h.usage("29", [self.rec("b_s%d" % i, 200.0, 60, gpu="A") for i in range(5)])
            w = h.worker("t")
            w.info = {"gpus": [{"i": 0, "uuid": "G0", "name": "B"}]}
            w.queue_durs(qs)
            self.assertEqual(w.durs["bp"]["b_s9"]["src"], "别的型号 A 上同类近 5 次 实际/估时 ×3.33")
            w.ovr = [{"kind": "deadline", "target": "borrow", "at": time.time() + 240 * 60}]
            r = {"key": "bp", "kind": "queue", "name": "b_s9", "project": "bp"}
            why = w.override_hit(r)[1]
            self.assertTrue(why.endswith("前跑不完（估 300 分钟 = 200 × 余量 1.5；别的型号 A 上同类近 5 次 实际/估时 ×3.33）"), why)
            self.assertEqual(w.req_dur(r, cut=True), w.as_job(dict(r, est=self.m.estimate(w.hist, r), dur=w.req_dur(r), cut=w.req_dur(r, cut=True),
                                                                   ngpu=1, excl=None, tag=None, deps=[], deps_any=[], q=qs[0]))["cut"])   # 推演用的同一个数
            w.ovr[0]["at"] = time.time() + 310 * 60
            self.assertIsNone(w.override_hit(r))
        finally:
            h.close()

    def test_running_row_by_own_concurrency(self):
        # #138 多主机：别的主机（29）记了单跑 60 分钟（conc 1）与 4 条挤一张卡 300 分钟（conc 4）；本机卡 0 上 4 条在跑、卡 1 空着（k_now = 1）。
        # 写进状态给看板的时长：排队的按 k_now（60），运行中那一行按它自己的 k（k_of = 4 → 300），与 run_end 同一个；以前也写 60，看板 60 分钟后报已超估时
        h = Hosts(self.d / "hosts")
        try:
            qs = h.queues({"bp": ["v_s1|true   # est_min=60", "v_s2|true   # est_min=60"]})
            h.usage("29", [self.rec("v_s%d" % (10 + i), 60.0, 60, conc=1.0) for i in range(3)]
                    + [self.rec("v_s%d" % (20 + i), 300.0, 60, conc=4.0) for i in range(3)])
            w = h.worker("t")
            w.info = {"gpus": [{"i": 0, "uuid": "G0"}, {"i": 1, "uuid": "G1"}]}
            w.running = {"bp": {"key": "bp", "kind": "queue", "name": "v_s1", "project": "bp", "est_min": 60.0, "tag": None, "q": qs[0],
                                "t0": h.now() - 600, "gpus": ["G0"], "use": {"conc": 4.0}}}
            w.running.update({"o%d" % i: {"key": "o%d" % i, "kind": "slot", "name": "o_%d" % i, "project": "x", "t0": h.now(), "gpus": ["G0"]} for i in range(3)})
            self.assertEqual((w.k_now(), w.k_of(w.running["bp"])), (1, 4.0))
            w.queue_durs(qs)
            self.assertEqual((w.durs["bp"]["v_s1"]["min"], w.durs["bp"]["v_s2"]["min"]), (300.0, 60.0))
            self.assertEqual(w.run_end(w.running["bp"], h.now()), w.running["bp"]["t0"] + 300 * 60)
            w.running["bp"]["use"]["conc"] = 1.0                                  # k 变了（取整后）：缓存失效、重算
            w.queue_durs(qs)
            self.assertEqual(w.durs["bp"]["v_s1"]["min"], 60.0)
        finally:
            h.close()

    def test_running_rows_of_parallel_list_by_own_concurrency(self):
        # #138 + #147：并行清单同时跑两行（key 是 队列 key|任务名），各行写进状态的时长按各自的 k；以前按队列 key 找在跑的，两行都当排队按 k_now
        h = Hosts(self.d / "hosts")
        try:
            qs = h.queues({"bp": ["# labmon: par=3", "v_s1|true   # est_min=60", "v_s2|true   # est_min=60", "v_s3|true   # est_min=60"]})
            h.usage("29", [self.rec("v_s%d" % (10 + i), 60.0, 60, conc=1.0) for i in range(3)]
                    + [self.rec("v_s%d" % (20 + i), 300.0, 60, conc=4.0) for i in range(3)])
            w = h.worker("t")
            w.info = {"gpus": [{"i": 0, "uuid": "G0"}, {"i": 1, "uuid": "G1"}]}
            self.m.list_jobs(qs[0])
            w.running = {"bp|v_s%d" % i: {"key": "bp|v_s%d" % i, "kind": "queue", "name": "v_s%d" % i, "project": "bp", "est_min": 60.0, "tag": None, "q": qs[0],
                                          "t0": h.now() - 600, "gpus": ["G0"], "use": {"conc": 4.0}} for i in (1, 2)}
            w.running.update({"o%d" % i: {"key": "o%d" % i, "kind": "slot", "name": "o_%d" % i, "project": "x", "t0": h.now(), "gpus": ["G0"]} for i in range(2)})
            self.assertEqual(w.k_now(), 1)
            w.queue_durs(qs)
            self.assertEqual([w.durs["bp"]["v_s%d" % i]["min"] for i in (1, 2, 3)], [300.0, 300.0, 60.0])
        finally:
            h.close()

    def test_conc_across_hosts(self):
        # #67 多主机：别的主机的用量行带的 conc 一样认。29 上挤着跑（并行 6 条，60 分钟）、借来的主机上单跑（20 分钟）；
        # 本机卡上已有 5 条在跑（k_now = 6）时，排队的按挤着跑的记录估
        for host, name, mins, conc in (("29", "x_s1", 60.0, 6.0), ("borrowed", "x_s2", 20.0, 1.0)):
            f = self.d / "home" / "hosts" / host / "usage.jsonl"
            f.parent.mkdir(parents=True)
            f.write_text(json.dumps(self.rec(name, mins, conc=conc)) + "\n")
        w = self.m.Worker("borrowed")
        w.info = {"gpus": [{"i": 0, "uuid": "G"}]}
        w.running = {"r%d" % i: {"key": "r%d" % i, "name": "y_s%d" % i, "project": "bp", "t0": time.time(), "gpus": ["G"]} for i in range(5)}
        self.assertEqual(w.k_now(), 6)
        root = self.d / "bp"
        (root / "jobs").mkdir(parents=True)
        (root / "jobs" / "q.txt").write_text("x_s3|true\n")
        q = self.m.load_queue({"_slug": "k", "root": str(root), "jobs": "jobs/q.txt", "project": "bp"})
        w.queue_durs([q])
        self.assertEqual(w.durs["k"]["x_s3"]["min"], 60.0)
        w.running = {}
        w.queue_durs([q])                                                     # 卡空了：按单跑的
        self.assertEqual(w.durs["k"]["x_s3"]["min"], 20.0)

    def test_hist_across_hosts_and_status(self):
        for host, name in (("29", "x_s1"), ("borrowed", "x_s2")):
            f = self.d / "home" / "hosts" / host / "usage.jsonl"
            f.parent.mkdir(parents=True)
            f.write_text(json.dumps(self.rec(name, 60.0, 100)) + "\n")
        w = self.m.Worker("borrowed")
        self.assertEqual(sorted((h["host"], h["name"]) for h in w.hist), [("29", "x_s1"), ("borrowed", "x_s2")])
        self.assertIsNone(self.m.load_hist(w.hist_cache))                      # 文件没变不重读
        root = self.d / "bp"
        (root / "jobs").mkdir(parents=True)
        (root / "jobs" / "q.txt").write_text("x_s3|true   # est_min=100\nnoest|true\n")
        q = self.m.load_queue({"_slug": "k", "root": str(root), "jobs": "jobs/q.txt", "project": "bp"})
        w.queue_durs([q])
        self.assertEqual(w.durs["k"], {"x_s3": {"min": 60.0, "src": "同类近 2 次 实际/估时 ×0.60", "k": 0.6, "cls": "x", "same": True,
                                                "cut": 72.0, "cut_src": "60 × 余量 1.2"}})
        r = {"key": "k", "kind": "queue", "name": "x_s3"}
        self.assertEqual(w.req_dur(r, cut=True), 72.0)                       # 截止前的准入看的：清单算好的 cut = 60 × DUR_MARGIN
        self.assertFalse(self.m.fits_before(0, w.req_dur(r, cut=True), 71 * 60, 1))
        self.assertTrue(self.m.fits_before(0, w.req_dur(r), 72 * 60))       # 回填照旧：预计时长 × DUR_MARGIN

    def test_cache_sees_second_write_within_same_mtime(self):
        # #31：同一个时间戳粒度里连写两次（os.utime 把修改时刻钉回去）第二次也要读到：用量记录（load_hist）与清单（queue_durs）都按 (inode, 纳秒, 大小) 认
        f = self.d / "home" / "hosts" / "29" / "usage.jsonl"
        f.parent.mkdir(parents=True)
        f.write_text(json.dumps(self.rec("x_s1", 60.0, 100)) + "\n")
        w = self.m.Worker("t")
        ns = f.stat().st_mtime_ns
        with open(f, "a") as fh:
            fh.write(json.dumps(self.rec("x_s2", 60.0, 100)) + "\n")
        os.utime(f, ns=(ns, ns))
        self.assertEqual([h["name"] for h in self.m.load_hist(w.hist_cache)], ["x_s1", "x_s2"])
        root = self.d / "bp"
        (root / "jobs").mkdir(parents=True)
        jf = root / "jobs" / "q.txt"
        jf.write_text("a|true\n")
        q = self.m.load_queue({"_slug": "k", "root": str(root), "jobs": "jobs/q.txt", "project": "bp"})
        w.queue_durs([q])
        ns = jf.stat().st_mtime_ns
        jf.write_text("a|true\nb|true\n")
        os.utime(jf, ns=(ns, ns))
        w.queue_durs([q])
        self.assertEqual([n for n, _ in w.qlists["k"][1]], ["a", "b"])

    def test_hist_order_and_share(self):
        # 排序与份额都按 t1；没记 project 的旧行（按目录名猜的）只供估时，不进份额；30 天前的也不进
        now = int(time.time())
        f = self.d / "home" / "hosts" / "t" / "usage.jsonl"
        f.parent.mkdir(parents=True)
        rows = [self.rec("x_s2", 60.0, t0=now - 7200, t1=now - 3600, cards=1.0),
                self.rec("x_s1", 60.0, t0=now - 14400, t1=now - 10800, cards=1.0, project=None, root=str(self.d / "bp")),
                self.rec("x_s0", 60.0, t0=now - 40 * 86400, t1=now - 40 * 86400 + 3600, cards=1.0),
                self.rec("y_s0", 60.0, t0=now - 3600, t1=now - 1800, cards=0.5, project="a1")]
        f.write_text("".join(json.dumps(r) + "\n" for r in rows))
        w = self.m.Worker("t")
        self.assertEqual([h["name"] for h in w.hist], ["x_s0", "x_s1", "x_s2", "y_s0"])
        self.assertEqual(self.m.hist_key(w.hist[1], "name"), ("name", "bp", "x"))       # 估时仍按目录名归项目
        use = w.share(now, {"hl": 12 * 3600, "cap": 0, "w": {}})
        self.assertEqual(sorted(use), ["a1", "bp"])
        self.assertEqual([r[0] for r in w.hrows], ["bp", "a1"])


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
            self.assertEqual(m.held_locks(os.getpid()), {})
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


class ProjectInitTest(unittest.TestCase):
    def test_init_builds_layout(self):
        from labmon import workerctl
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            (d / "hosts.toml").write_text(f'[[hosts]]\nid = "here"\ndata_root = "{d / "alice"}"\n')
            (d / "alice" / "envs" / "py311-torch2.4").mkdir(parents=True)
            old = os.environ.get("LABMON_HOSTS")
            os.environ["LABMON_HOSTS"] = str(d / "hosts.toml")
            try:
                self.assertEqual(workerctl.project_init("here", "keepalive_demo")[0], 0)
                rc, out = workerctl.project_init("here", None)
                self.assertEqual(rc, 0)
                self.assertIn("envs/：py311-torch2.4", out)                     # 回输出、不打印（命令行经 /api/project/init 原样打出，#162）
            finally:
                if old is None:
                    os.environ.pop("LABMON_HOSTS")
                else:
                    os.environ["LABMON_HOSTS"] = old
            for p in ("projects/keepalive_demo", "datasets", "weights", "archive", "envs/py311-torch2.4"):
                self.assertTrue((d / "alice" / p).is_dir(), p)
            self.assertTrue((d / "alice" / "README.md").read_text().startswith("# 共享盘目录"))


class LocalDepsTest(WorkerBase):
    """本地盘：标准目录、needs= 声明、放行前检查、续租前列出会丢的文件。"""

    def test_local_deps(self):
        W = load_worker({"LABMON_LOCAL": str(self.d / "local"), "LABMON_HOME": str(self.d / "home")})
        data, cache = self.d / "data1", self.d / "local" / "cache" / "proj" / "w0"
        (data / "proj" / "jobs").mkdir(parents=True)
        (data / "proj" / "st").mkdir()
        cache.mkdir(parents=True)
        for n in ("a.pt", "b.pt", "c.pt"):
            (cache / n).write_bytes(b"x" * 10)
        (data / "proj" / "keep.pt").write_bytes(b"y")
        (data / "proj" / "jobs" / "q.env").write_text(f"W=$LABMON_CACHE/w0\nSH={data}/proj\n")
        (data / "proj" / "jobs" / "q.txt").write_text("\n".join([
            "done1|python x.py --w0 $W/a.pt   # needs=$W/a.pt",
            "fatal|python x.py --w0 $W/a.pt --ref $SH/keep.pt   # est_min=5 needs=$W/a.pt,$SH/keep.pt",
            "heal|{ [ -f $W/b.pt ] || python cap.py --dir $W; } && python x.py --w0 $W/b.pt   # needs=$W/b.pt",
            "glob|python x.py --dir $W   # needs=$W/*.pt",
            "nodecl|python x.py --w0 $W/c.pt",
            "missing|python x.py   # needs=$W/zz.pt",
            "copy|python x.py --w0 $W/a.pt   # needs=$W/a.pt<$SH/m/"]) + "\n")
        (data / "proj" / "m").mkdir()
        (data / "proj" / "m" / "a.pt").write_bytes(b"x" * 10)
        (data / "proj" / "st" / "done1.done").touch()
        q = {"key": "k", "root": str(data / "proj"), "jobs": "jobs/q.txt", "jobs_path": str(data / "proj" / "jobs" / "q.txt"),
             "env": str(data / "proj" / "jobs" / "q.env"), "state": str(data / "proj" / "st"), "project": "proj"}
        rows = {r["job"]: r for r in W.local_deps([q], str(data), W.env_of)}
        self.assertEqual(set(rows), {"fatal", "heal", "glob", "copy"})              # 只认声明；没声明、文件不在的不算
        self.assertEqual((rows["copy"]["heal"], rows["copy"]["how"], rows["heal"]["how"], rows["fatal"]["how"]), (True, "copy", "redo", None))
        c = W.check_needs({"name": "x", "cmd": "true", "needs": [f"{cache}/zz.pt<{data}/proj/m/zz.pt", f"{cache}/*.pt<{data}/proj/m"], "project": "proj"}, {})
        self.assertEqual((c[0]["how"], c[0]["copy"]), (None, []))                       # 主副本也没有：补不了
        self.assertEqual((c[1]["how"], c[1]["copy"]), ("copy", []))                       # 本地已有：不用拷
        self.assertEqual(sorted(m for m, _ in c[1]["publish"]), [f"{data}/proj/m/b.pt", f"{data}/proj/m/c.pt"])   # 主副本没有的跑完写回
        self.assertEqual(rows["fatal"]["files"], [f"{cache}/a.pt"])                  # 共享盘上的不算
        self.assertFalse(rows["fatal"]["heal"])
        self.assertTrue(rows["heal"]["heal"])
        self.assertEqual((len(rows["glob"]["files"]), rows["glob"]["bytes"], rows["glob"]["heal"]), (3, 30, False))
        self.assertEqual(W.hints("x   # gpus=0 needs=$A/b,$C/d needs=e")["needs"], ["$A/b", "$C/d", "e"])
        self.assertEqual(W.hints("python x.py --needs=1")["needs"], [])              # 命令本身里的不算

    def test_shared_disk_scan(self):
        # 共享盘：拿着租约的那台轮流扫二级目录（一次一个）；变了的 1 小时后再扫，没变的间隔翻倍；
        # 目录里增删过东西、有任务跑完的提前；扫得太慢的拆成子目录；别的主机不扫
        root = self.d / "data1"
        W = load_worker({"LABMON_HOME": str(root / "alice" / "labmon"), "LABMON_LOCAL": str(self.d / "local")})
        # x.bin 占 12 KiB，sub 是目录块加 y.bin：ext4 上 8 KiB。x.bin 写 5000 字节时两边都是 8 KiB，同样大的顺序随 scandir，偶发互换（#70）
        for p, n in (("alice/a1/x.bin", 9000), ("alice/a1/sub/y.bin", 3000), ("bob/ckpt/z.bin", 9000), ("bob/readme", 10), ("top.sh", 10)):
            f = root / p
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_bytes(b"x" * n)
        for k in range(30):
            (root / "bob" / "big").mkdir(exist_ok=True)
            (root / "bob" / "big" / f"f{k}").write_bytes(b"y" * 100)
        os.link(root / "alice" / "a1" / "x.bin", root / "alice" / "a1" / "sub" / "x2.bin")   # 硬链接只算一次
        d = W.Disk(str(root), "t")
        scanned = []

        def run(now):
            for _ in range(100):
                d.step(now)
                if not d.job:
                    return
                scanned.append(d.job[1])
                d.job[0].join()
        t = time.time() + 10
        old = W.SCAN_SPLIT_S
        W.SCAN_SPLIT_S = 1e-9                                                     # 30 个文件的目录一扫就超时
        try:
            run(t)
        finally:
            W.SCAN_SPLIT_S = old
        u = d.ix["units"]
        r = lambda p: f"{root}/{p}"
        self.assertEqual(scanned[0], "list")
        self.assertEqual(set(u), {r("."), r("bob/."), r("bob/ckpt"), r("bob/big/."), r("alice/."), r("alice/a1"), r("alice/labmon")})
        self.assertEqual(d.ix["split"], [r("bob/big")])                         # 太慢：拆开，本层文件另算一个单位
        self.assertEqual(u[r("bob/big/.")]["n"], 30)
        a1 = u[r("alice/a1")]
        self.assertEqual(a1["n"], 2)
        self.assertEqual([x[0] for x in a1["top"]], ["x.bin", "sub"])            # 直接子项按占用排
        self.assertEqual(u[r("bob/.")]["n"], 1)                                   # 只看本层：readme
        self.assertEqual(a1["age"][0], sum(a1["age"]))                         # 刚写的文件都在“7 天内”
        self.assertLessEqual(sum(a1["age"]), a1["b"])                             # 目录本身的块不分龄
        ix = json.loads((root / "alice" / "labmon" / "disk" / "index.json").read_text())
        self.assertEqual((ix["host"], len(ix["units"])), ("t", 7))              # 放在共享盘上，各主机都能读
        self.assertIn("used", ix["df"])
        scanned.clear()
        run(t + 601)
        self.assertEqual(scanned, ["list"])                                       # 都扫过了：只列目录
        scanned.clear()
        run(t + 3700)
        self.assertEqual(len(scanned), 8)                                         # 第一次扫完都算“变了”：1 小时后各扫一次
        self.assertEqual(u[r("bob/ckpt")]["gap"], 7200)                          # 这次没变：间隔翻倍
        scanned.clear()
        (root / "bob" / "ckpt" / "w.bin").write_bytes(b"z" * 4000000)
        os.utime(root / "bob" / "ckpt", (t + 4400, t + 4400))
        run(t + 4400)
        self.assertEqual(scanned, ["list", r("bob/ckpt")])                       # 目录里新增了文件：提前扫
        self.assertEqual((u[r("bob/ckpt")]["gap"], u[r("bob/ckpt")]["pb"] < u[r("bob/ckpt")]["b"]), (3600, True))
        scanned.clear()
        d.hint(r("alice/a1"))
        run(t + 4410)
        self.assertEqual(scanned, [r("alice/a1")])                                  # 有任务在这个项目目录下跑完
        other = W.Disk(str(root), "u")
        other.step(t + 4420)
        self.assertFalse(other.mine)                                              # 租约在 t 手里：别的主机不扫
        other.lease_t = 0
        other.step(t + 4420 + W.SCAN_LEASE_S + 61)
        self.assertTrue(other.mine)                                               # t 久不续：接着扫，从它留下的索引接着来
        self.assertEqual(len(other.ix["units"]), 7)

    def test_standard_dirs_and_needs_gate(self):
        a = self.queue("a", ["need|true   # gpus=0 needs=$LABMON_CACHE/w0.pt"])
        b = self.queue("b", ["heal|{ [ -f $LABMON_CACHE/x.pt ] || touch $LABMON_CACHE/x.pt; } && echo $LABMON_SCRATCH > $LABMON_CACHE/scr.txt"
                             " && touch $LABMON_SCRATCH/t   # gpus=0 needs=$LABMON_CACHE/x.pt"])
        self.start()
        self.until(lambda: (b / "state" / "heal.done").exists())                     # 能自己补的照常放行
        scr = (self.d / "local" / "cache" / "b" / "scr.txt").read_text().strip()
        self.assertEqual(scr, str(self.d / "local" / "jobs" / "b" / "heal"))
        self.until(lambda: not Path(scr).exists())                                   # 跑成功删单格临时目录（在写 .done 之后删）
        self.until(lambda: any(w["miss"] and "缺本地文件" in w["why"] for w in self.status().get("waiting", [])))
        self.assertFalse((a / "state" / "need.failed").exists())                     # 缺文件：挡在队首，不跑也不记失败
        (self.d / "local" / "cache" / "a").mkdir(parents=True, exist_ok=True)
        (self.d / "local" / "cache" / "a" / "w0.pt").touch()
        self.until(lambda: (a / "state" / "need.done").exists())

    def test_master_copy_then_publish(self):
        # needs=本地<主副本：本地缺、共享盘有就先拷再放行；主副本还没有的，跑成功后写回共享盘
        m = self.d / "data1" / "master"
        m.mkdir(parents=True)
        (m / "w0.pt").write_bytes(b"w" * 100)
        a = self.queue("a", [f"use|cmp $LABMON_CACHE/w0.pt {m}/w0.pt   # gpus=0 needs=$LABMON_CACHE/w0.pt<{m}/",
                             f"make|[ -f $LABMON_CACHE/w1.pt ] || echo v > $LABMON_CACHE/w1.pt   # gpus=0 needs=$LABMON_CACHE/w1.pt<{m}/w1.pt"])
        self.start()
        ev = self.d / "home" / "hosts" / "t" / "events.jsonl"
        kinds = lambda: [json.loads(x)["kind"] for x in ev.read_text().splitlines()] if ev.exists() else []   # noqa: E731
        self.until(lambda: (a / "state" / "make.done").exists() and "publish" in kinds())   # .done 先写，随后才写回主副本、记 publish
        self.assertTrue((a / "state" / "use.done").exists())
        self.assertEqual((m / "w1.pt").read_text(), "v\n")
        self.assertFalse(list(m.glob("*.part")))
        self.assertIn("stage", kinds())


class RoomSuggestTest(unittest.TestCase):
    """吃不满的主机（#145）：offer 带 room（worker 的 lane_room）、能放的卡近 30 分钟吃满程度低于 80% 时，整批早 15 分钟就建议，
    句首写合计还能开几条、还有多少行排队、先 fit --list；只因吃不满才收下的 key 不带第一行。offers 是手写的（数从 worker 来的部分见 OffersTest）。"""

    H = 3600

    def setUp(self):
        self.now = 1_800_000_000

    def host(self, hid, gain_min, busy=40.0, lanes=3, todo=8, room=True):
        """hid 上 pa 的一条同机多开 offer：原推演 10 小时后跑完，剪 b5 过去后整批早 gain_min 分钟；todo 是这台状态里还会跑的行数。"""
        t, f = self.now, self.now + 10 * self.H
        new = f - gain_min * 60
        o = {"project": "pa", "local": True, "lane": None, "free": f, "ends": {}, "why": None, "stop": None, "gpus": None, "idle": False,
             "jobs": [{"host": hid, "root": "/r", "queue": "jobs/L.txt", "name": "b5", "there": f, "rest": new, "end": t + 5 * self.H, "own": new, "dep": False}]}
        if room:
            o["room"] = {"busy": busy, "lanes": lanes}
        st = {"offers": [o], "running": [], "todo": [{"project": "pa", "root": "/r", "queue": "jobs/L.txt", "jobs": ["b%d" % i for i in range(todo)]}]}
        return {"id": hid, "label": hid.upper(), "worker_up": True, "status": st}

    def test_underused_relaxes_gain(self):
        # 早 20 分钟（剩 10 小时的门槛是 1 小时）：旧代码不建议；吃不满的这台照报，key 按吃不满的主机、不带第一行
        self.assertEqual(RB.suggest([self.host("t", 20, room=False)], None, self.now), {})
        s = RB.suggest([self.host("t", 20)], None, self.now)["pa"]
        self.assertEqual(s["key"], "rebalance:pa:room:t")
        self.assertEqual(s["room"], {"hosts": {"t": 3}, "busy": {"t": 40.0}, "lanes": 3, "rows": 8})
        self.assertIn("T 吃不满（30 分钟 T 40%），合计还可开 3 条车道，本项目还有约 8 行在排队", s["text"])
        self.assertIn("labmon worker fit t /r jobs/L.txt --list --project pa", s["text"])
        self.assertIn("在 T 上多开一条车道", s["text"])
        # 早不到 15 分钟的不报：收益小的不叫醒
        self.assertEqual(RB.suggest([self.host("t", 10)], None, self.now), {})
        # 吃满程度 85%：不算吃不满；报过的沿用到 90%（滞回）
        self.assertEqual(RB.suggest([self.host("t", 20, busy=85)], None, self.now), {})
        self.assertEqual(RB.suggest([self.host("t", 20, busy=85)], {"pa": s}, self.now)["pa"]["key"], "rebalance:pa:room:t")
        self.assertEqual(RB.suggest([self.host("t", 20, busy=92)], {"pa": s}, self.now), {})
        # 窗口不满 30 分钟（busy None）、此刻一条也开不了的不算
        self.assertEqual(RB.suggest([self.host("t", 20, busy=None)], None, self.now), {})
        self.assertEqual(RB.suggest([self.host("t", 20, lanes=0)], None, self.now), {})

    def test_underused_hosts_summed(self):
        # 两台都吃不满：句首写合计与各台几条，key 带两台；整批够门槛（早 2 小时）的仍按挪法 key，句首照样写合计
        s = RB.suggest([self.host("t", 20, lanes=3), self.host("u", 25, busy=0.0, lanes=8)], None, self.now)["pa"]
        self.assertEqual(s["key"], "rebalance:pa:room:t,u")
        self.assertIn("T、U 吃不满（30 分钟 T 40%、U 0%），合计还可开 11 条车道（T 3、U 8），本项目还有约 16 行在排队", s["text"])
        s = RB.suggest([self.host("t", 120)], None, self.now)["pa"]
        self.assertEqual(s["key"], "rebalance:pa:t:t/jobs/L.txt/b5")
        self.assertIn("合计还可开 3 条车道", s["text"])

    def test_exclusive_pool_rebalance_commands(self):
        # 独占共有算力池主机：需要新建清单时改推荐池入口（pool / pool:<id>）并去掉单机专属的 --gpus，
        # _room_text 同步指向池入口；已有可追加清单时照旧提示追加；非独占/普通主机保持原行为
        t, f = self.now, self.now + 10 * self.H

        def make_host(hid, *, local=True, lane=None, gpus=None, room=False, pool_id=None, pool_exclusive=False):
            new = f - 2 * self.H
            o = {"project": "pa", "local": local, "lane": lane, "free": f, "ends": {}, "why": None, "stop": None,
                 "gpus": gpus, "idle": False,
                 "jobs": [{"host": "srv-a", "root": "/r", "queue": "jobs/L.txt", "name": "b5",
                           "there": f, "rest": new, "end": t + 5 * self.H, "own": new, "dep": False}]}
            if room:
                o["room"] = {"busy": 40.0, "lanes": 2}
            h = {"id": hid, "label": hid, "worker_up": True,
                 "status": {"offers": [o], "running": [],
                            "todo": [{"project": "pa", "root": "/r", "queue": "jobs/L.txt", "jobs": ["b5"]}]}}
            if pool_id is not None:
                h["pool_id"] = pool_id
                h["pool_exclusive"] = pool_exclusive
            return h

        # 1. 独占命名池（pool:demo）跨机新建清单
        s = RB.suggest([make_host("srv-b", local=False, pool_id="demo", pool_exclusive=True)], None, self.now)["pa"]
        self.assertIn("labmon worker add pool:demo /r 新清单 --project pa", s["text"])
        self.assertNotIn("labmon worker add srv-b", s["text"])

        # 2. 独占默认池（pool）同机多开 + gpus=[1] + 吃不满：去掉 --gpus，fit/add 均指 pool
        s = RB.suggest([make_host("srv-b", local=True, gpus=[1], room=True, pool_id="pool", pool_exclusive=True)],
                       None, self.now)["pa"]
        self.assertIn("labmon worker fit pool /r jobs/L.txt --list --project pa", s["text"])
        self.assertIn("labmon worker add pool /r 新清单 --project pa：", s["text"])
        self.assertNotIn("--gpus", s["text"])
        self.assertNotIn("labmon worker add srv-b", s["text"])
        self.assertNotIn("labmon worker fit srv-b", s["text"])

        # 3. 独占池已有可追加清单：照旧提示追加，不生成 worker add
        s = RB.suggest([make_host("srv-b", local=False, lane=["/r", "jobs/r.txt"], pool_id="demo", pool_exclusive=True)],
                       None, self.now)["pa"]
        self.assertIn("接在 /r/jobs/r.txt 后面", s["text"])
        self.assertNotIn("labmon worker add", s["text"])

        # 4. 非独占共有池（exclusive=False）与普通主机：保持原单机行为与 --gpus
        for h in (make_host("srv-b", local=True, gpus=[1], room=True, pool_id="demo", pool_exclusive=False),
                  make_host("srv-b", local=True, gpus=[1], room=True)):
            s = RB.suggest([h], None, self.now)["pa"]
            self.assertIn("labmon worker fit srv-b /r jobs/L.txt --list --project pa", s["text"])
            self.assertIn("labmon worker add srv-b /r 新清单 --project pa --gpus 1", s["text"])


class IdleSleepTest(UnitBase):
    """#164：跑空登记满 IDLE_REG_S（2 天）自动休眠：不摘登记、每轮只 stat 清单文件（不读 .env、状态目录、清单正文）；
    清单文件变动或重新 worker add 自动醒来；worker 重启从 status.json 恢复休眠态；
    多主机（fixtures.Hosts）下休眠清单作为 after= 被等方仍能正常认出；池待放清单同样休眠与唤醒。"""

    def add(self, q, host="t", *extra):
        out = io.StringIO()
        with mock.patch("sys.stdout", out), mock.patch("sys.stderr", out):
            rc = self.m.main(["add", q["root"], q["jobs"], "--host", host, "--project", q["project"], *extra])
        return rc, out.getvalue()

    def status(self, w=None):
        return json.loads(Path((w or self.w).p.status).read_text())

    def test_sleep_skip_io_wake_and_restart(self):
        q, = self.hosts.queues({"s": ["j1|true   # gpus=0"]}, "pa")
        os.makedirs(q["state"], exist_ok=True)
        Path(q["state"], "j1.done").write_text("")
        self.assertEqual(self.add(q)[0], 0)
        # 首轮空队列但未满 IDLE_REG_S：不休眠，记录 empty_since
        self.w.tick(self.w.registry(), True)
        st0 = self.status()
        (sq0,) = st0["queues"]
        self.assertFalse(sq0["sleeping"])
        self.assertIsNotNone(sq0["empty_since"])
        # 推进超过 IDLE_REG_S：自动转休眠
        self.hosts.advance(self.m.IDLE_REG_S + 10)
        self.w.tick(self.w.registry(), False)
        st1 = self.status()
        (sq1,) = st1["queues"]
        self.assertTrue(sq1["sleeping"])
        self.assertTrue(st1.get("reg_idle"))
        # 休眠期间每轮不再读 .env、状态目录与清单正文（断言 env_path 未被调验证）
        envf = Path(q["jobs_path"]).with_suffix(".env")
        real_env = self.m.queue.env_path
        env_calls = []
        with mock.patch.object(self.m.queue, "env_path", side_effect=lambda *a, **k: (env_calls.append(a), real_env(*a, **k))[1]):
            qs = self.w.registry()
            self.assertTrue(qs[0]["sleeping"])
            self.w.tick(qs, False)
        self.assertEqual(env_calls, [])
        self.assertTrue(self.status()["queues"][0]["sleeping"])
        # worker 重启：从 status.json 恢复休眠态，仍不读 .env
        w2 = self.hosts.worker("t")
        w2.load_prev()
        with mock.patch.object(self.m.queue, "env_path", side_effect=lambda *a, **k: (env_calls.append(a), real_env(*a, **k))[1]):
            qs2 = w2.registry()
            self.assertTrue(qs2[0]["sleeping"])
            w2.tick(qs2, False)
        self.assertEqual(env_calls, [])
        # 往清单追加新行：改清单文件，下一轮 file_sig 变化自动醒来并放行 j2
        with Path(q["jobs_path"]).open("a") as f:
            f.write("j2|sleep 30   # gpus=0\n")
        qs3 = w2.registry()
        self.assertFalse(qs3[0].get("sleeping"))
        w2.tick(qs3, False)
        self.assertFalse(self.status(w2)["queues"][0]["sleeping"])
        self.assertTrue(any(j["name"] == "j2" for j in w2.running.values()) or Path(q["state"], "j2.done").exists())
        # 清理并测试停机期间修改清单后重启立刻醒来 + 重新 worker add 醒来
        for j in list(w2.running.values()):
            try:
                os.killpg(j["pid"], 9)
            except OSError:
                pass
        w2.running.clear()
        Path(q["state"], "j2.done").write_text("")
        if Path(q["state"], "current").exists():
            Path(q["state"], "current").unlink()
        w2.tick(w2.registry(), False)
        self.hosts.advance(self.m.IDLE_REG_S + 10)
        w2.tick(w2.registry(), False)
        self.assertTrue(self.status(w2)["queues"][0]["sleeping"])
        # 停机期间改清单文件 → 新 worker load_prev 后 registry 立即醒来
        with Path(q["jobs_path"]).open("a") as f:
            f.write("j3|true   # gpus=0\n")
        w3 = self.hosts.worker("t")
        w3.load_prev()
        qs4 = w3.registry()
        self.assertFalse(qs4[0].get("sleeping"))
        # 再休眠一次，然后重新 worker add 刷新登记文件 → 自动醒来
        Path(q["state"], "j3.done").write_text("")
        w3.tick(w3.registry(), False)
        self.hosts.advance(self.m.IDLE_REG_S + 10)
        w3.tick(w3.registry(), False)
        self.assertTrue(self.status(w3)["queues"][0]["sleeping"])
        self.assertEqual(self.add(q)[0], 0)
        self.assertFalse(w3.registry()[0].get("sleeping"))

    def test_sleeping_as_after_dependency_across_hosts(self):
        # 多主机（fixtures.Hosts）：主机 o 上清单 s 跑完 A 后满 2 天休眠；主机 t 上清单 b 写 after=A，
        # 1) 休眠时 t 的 sleep_marks 保留已完成标记，同机能正常认出 A 已完成；
        # 2) 重启后 sleep_marks 为空且 A 是手工写 .done（不在 usage.jsonl）：同机 dep_state 懒查休眠清单状态目录仍能认出 A 已完成，不会误报找不到；
        # 3) 跨主机：o 上 s 休眠且 usage.jsonl 记了 A 完成，t 上仍能认出 A 已完成。
        qa, qb = self.hosts.queues({"s": ["A|true   # gpus=0"], "b": ["B|sleep 30   # gpus=0 after=A"]}, "pa")
        for q in (qa, qb):
            os.makedirs(q["state"], exist_ok=True)
        Path(qa["state"], "A.done").write_text("")
        self.assertEqual(self.add(qa, host="t")[0], 0)
        self.w.tick(self.w.registry(), True)
        self.hosts.advance(self.m.IDLE_REG_S + 10)
        self.w.tick(self.w.registry(), False)
        self.assertTrue(self.status()["queues"][0]["sleeping"])
        # 1) 同机休眠且保留 sleep_marks：加入 B after=A 直接认出 A 已完成并放行
        self.assertEqual(self.add(qb, host="t")[0], 0)
        self.w.tick(self.w.registry(), False)
        self.assertTrue(any(j["name"] == "B" for j in self.w.running.values()))
        # 2) 重启后 sleep_marks 为空（且无 usage.jsonl 记录），A 在已休眠的 s 清单中靠手工 .done 存在：dep_state 懒查仍认出 done
        for j in list(self.w.running.values()):
            try:
                os.killpg(j["pid"], 9)
            except OSError:
                pass
        self.w.running.clear()
        for f in ("B.done", "current"):
            p = Path(qb["state"], f)
            if p.exists():
                p.unlink()
        w2 = self.hosts.worker("t")
        w2.load_prev()
        qs = w2.registry()
        self.assertTrue(any(q["root"] == qa["root"] and q.get("sleeping") for q in qs))
        w2.tick(qs, True)
        self.assertEqual(w2.dep_idx.get(("pa", "A")), "done")
        self.assertTrue(any(j["name"] == "B" for j in w2.running.values()))
        for j in list(w2.running.values()):
            try:
                os.killpg(j["pid"], 9)
            except OSError:
                pass
        w2.running.clear()
        for f in ("B.done", "current"):
            p = Path(qb["state"], f)
            if p.exists():
                p.unlink()
        # 3) 跨主机：o 有 usage.jsonl 记录 A 完成且 s 已休眠，t 上的 B after=A 通过 usage 认出已完成
        o = self.hosts.worker("o")
        self.hosts.usage("o", [{"name": "A", "project": "pa", "rc": "0", "t0": int(self.hosts.now() - 3 * 86400), "t1": int(self.hosts.now() - 3 * 86400 + 60)}])
        self.assertEqual(self.add(qa, host="o")[0], 0)
        o.tick(o.registry(), True)
        self.hosts.advance(self.m.IDLE_REG_S + 10)
        o.tick(o.registry(), False)
        self.assertTrue(self.status(o)["queues"][0]["sleeping"])
        w2.peer_t = 0
        w2.tick(w2.registry(), False)
        self.assertFalse(any(x["name"] == "B" and x.get("dep") == "missing" for x in self.status(w2)["waiting"]))
        for j in list(w2.running.values()):
            try:
                os.killpg(j["pid"], 9)
            except OSError:
                pass

    def test_status_cli_folds_many_sleeping(self):
        # worker status：超过 3 条休眠队列合并成一行汇总，不刷屏
        st = {"t": time.time(), "pid": os.getpid(), "running": [], "waiting": [], "queues": [
            {"root": "/r/p", "jobs": "jobs/active.txt", "project": "pa", "empty": False, "sleeping": False},
            *[{"root": "/r/p", "jobs": f"jobs/s{i}.txt", "project": "pa", "empty": True, "sleeping": True} for i in range(4)],
        ]}
        Path(self.w.p.status).write_text(json.dumps(st))
        out = io.StringIO()
        with mock.patch("sys.stdout", out):
            rc = self.m.main(["ls", "--host", "t"])
        self.assertEqual(rc, 0)
        txt = out.getvalue()
        self.assertIn("active.txt", txt)
        self.assertIn("另有 4 条已休眠的登记", txt)
        self.assertNotIn("s3.txt", txt)

    def test_reg_cache_retries_after_transient_io_error(self):
        # 主审意见 #1 / #3：登记文件读取统一经 worker.queue.regs(cache=...)，临时读取 OSError 不得按文件签名永久缓存
        q, = self.hosts.queues({"s": ["j1|sleep 30   # gpus=0"]}, "pa")
        self.assertEqual(self.add(q)[0], 0)
        rf = next((self.hosts.home / "hosts" / "t" / "queues").glob("*.json"))
        real_open = open
        boom = [True]

        def flaky_open(path, *a, **k):
            if boom[0] and str(path) == str(rf):
                boom[0] = False
                raise OSError("transient NFS read error")
            return real_open(path, *a, **k)

        with mock.patch("builtins.open", side_effect=flaky_open):
            self.assertEqual(self.w.registry(), [])
        # 文件签名（ino/mtime/size）未变，但下一轮能正常读回登记，不会被缓存的异常锁死
        qs = self.w.registry()
        self.assertEqual(len(qs), 1)
        self.assertEqual(qs[0]["jobs"], q["jobs"])
        # 池目录同理：临时 OSError 后下一轮恢复
        self.assertEqual(self.add(q, host="pool")[0], 0)
        pf = next((self.hosts.home / "hosts" / "pool" / "queues").glob("*.json"))
        boom[0] = True

        def flaky_pool_open(path, *a, **k):
            if boom[0] and str(path) == str(pf):
                boom[0] = False
                raise OSError("transient NFS read error")
            return real_open(path, *a, **k)

        with mock.patch("builtins.open", side_effect=flaky_pool_open):
            self.w.pool_todo(self.hosts.now())
            self.assertEqual(self.w.pool_heads, [])
        self.w.pool_todo(self.hosts.now())
        self.assertEqual(len(self.w.pool_heads), 1)

    def test_restart_restores_sleep_marks_over_hist(self):
        # 主审意见 #2：休眠清单的 A 在 usage.jsonl 有历史失败记录，但状态目录里手工放了 A.done；
        # worker 重启丢失 sleep_marks 后，同机 B after=A 仍应懒读恢复该休眠清单标记覆盖历史失败并正常放行。
        qa, qb = self.hosts.queues({"s": ["A|true   # gpus=0"], "b": ["B|sleep 30   # gpus=0 after=A"]}, "pa")
        for q in (qa, qb):
            os.makedirs(q["state"], exist_ok=True)
        self.hosts.usage("t", [{"name": "A", "project": "pa", "rc": "1",
                                "t0": int(self.hosts.now() - 4 * 86400), "t1": int(self.hosts.now() - 4 * 86400 + 60)}])
        Path(qa["state"], "A.done").write_text("")
        self.assertEqual(self.add(qa, host="t")[0], 0)
        self.w.reload_hist()
        self.w.tick(self.w.registry(), True)
        self.hosts.advance(self.m.IDLE_REG_S + 10)
        self.w.tick(self.w.registry(), False)
        self.assertTrue(self.status()["queues"][0]["sleeping"])
        self.assertEqual(self.add(qb, host="t")[0], 0)
        # 重启 worker（sleep_marks 为空，但 hist 里已有 ("pa", "A")="failed"）
        w2 = self.hosts.worker("t")
        w2.load_prev()
        qs = w2.registry()
        self.assertTrue(any(q["root"] == qa["root"] and q.get("sleeping") for q in qs))
        w2.tick(qs, True)
        try:
            self.assertEqual(w2.dep_idx.get(("pa", "A")), "done")
            self.assertTrue(any(j["name"] == "B" for j in w2.running.values()))
        finally:
            for j in list(w2.running.values()):
                try:
                    os.killpg(j["pid"], 9)
                except OSError:
                    pass

    def test_sleep_race_append_after_read_not_missed(self):
        # 主审意见 #5：worker 读完清单判定无待办后、存休眠签名之前，实验会话恰好追加新行 j2；
        # 必须对比读前读后签名，内容已变则本轮不转休眠，下一轮立即读到并放行 j2（pool_todo 同理）。
        q, = self.hosts.queues({"s": ["j1|true   # gpus=0"]}, "pa")
        os.makedirs(q["state"], exist_ok=True)
        Path(q["state"], "j1.done").write_text("")
        self.assertEqual(self.add(q)[0], 0)
        self.w.tick(self.w.registry(), True)
        self.hosts.advance(self.m.IDLE_REG_S + 10)
        real_next = self.m.queue.next_jobs
        injected = [False]

        def hook_next(*a, **k):
            res = real_next(*a, **k)
            if not injected[0]:
                injected[0] = True
                with Path(q["jobs_path"]).open("a") as f:
                    f.write("j2|sleep 30   # gpus=0\n")
            return res

        with mock.patch.object(self.m.queue, "next_jobs", side_effect=hook_next):
            self.w.tick(self.w.registry(), False)
        # 读后追加了 j2：不能用新签名进入休眠
        self.assertFalse(self.status()["queues"][0]["sleeping"])
        qs2 = self.w.registry()
        self.assertFalse(qs2[0].get("sleeping"))
        self.w.tick(qs2, False)
        try:
            self.assertTrue(any(j["name"] == "j2" for j in self.w.running.values()))
        finally:
            for j in list(self.w.running.values()):
                try:
                    os.killpg(j["pid"], 9)
                except OSError:
                    pass

    def test_pool_sleep_race_append_after_read_not_missed(self):
        # 主审意见 #5（算力池 pool_todo 路径）：读完 rows 后、进入休眠前追加新行 p2，不能带着新签名进入休眠
        qp, = self.hosts.queues({"p": ["p1|true   # gpus=0"]}, "pa")
        os.makedirs(qp["state"], exist_ok=True)
        Path(qp["state"], "p1.done").write_text("")
        self.assertEqual(self.add(qp, host="pool")[0], 0)
        self.w.pool_todo(self.hosts.now())
        h0 = next(x for x in self.w.pool_heads if x["root"] == qp["root"])
        self.assertFalse(h0.get("sleeping"))
        self.hosts.advance(self.m.IDLE_REG_S + 10)
        real_left = self.m.queue.rows_left
        pinj = [False]

        def hook_left(*a, **k):
            res = real_left(*a, **k)
            if not pinj[0]:
                pinj[0] = True
                with Path(qp["jobs_path"]).open("a") as f:
                    f.write("p2|true   # gpus=0\n")
            return res

        with mock.patch.object(self.m.queue, "rows_left", side_effect=hook_left):
            self.w.pool_todo(self.hosts.now())
        self.assertTrue(pinj[0])
        h1 = next(x for x in self.w.pool_heads if x["root"] == qp["root"])
        self.assertFalse(h1.get("sleeping"))
        self.w.pool_todo(self.hosts.now())
        h2 = next(x for x in self.w.pool_heads if x["root"] == qp["root"])
        self.assertEqual((h2["name"], h2["n"]), ("p2", 1))

    def test_transient_jobs_read_error_does_not_sleep(self):
        # 第二轮主审意见 #1：清单满 2 天且已追加待办，但本轮读清单正文遇到临时 OSError（返回 None）：
        # 不能把含待办的 file_sig 当空清单缓存成休眠，恢复可读后下一轮应立即放行。
        q, = self.hosts.queues({"s": ["j1|true   # gpus=0"]}, "pa")
        os.makedirs(q["state"], exist_ok=True)
        Path(q["state"], "j1.done").write_text("")
        self.assertEqual(self.add(q)[0], 0)
        self.w.tick(self.w.registry(), True)
        self.hosts.advance(self.m.IDLE_REG_S + 10)
        with Path(q["jobs_path"]).open("a") as f:
            f.write("j2|sleep 30   # gpus=0\n")
        real_read = self.m.common.read
        fail_once = [True]

        def flaky_read(p, default=None):
            if fail_once[0] and str(p) == str(q["jobs_path"]):
                fail_once[0] = False
                return default
            return real_read(p, default)

        with mock.patch.object(self.m.common, "read", side_effect=flaky_read):
            self.w.tick(self.w.registry(), False)
        self.assertFalse(self.status()["queues"][0]["sleeping"])
        qs2 = self.w.registry()
        self.assertFalse(qs2[0].get("sleeping"))
        self.w.tick(qs2, False)
        try:
            self.assertTrue(any(j["name"] == "j2" for j in self.w.running.values()))
        finally:
            for j in list(self.w.running.values()):
                try:
                    os.killpg(j["pid"], 9)
                except OSError:
                    pass

    def test_lazy_sleep_marks_retries_after_transient_read_error(self):
        # 第三轮主审意见：worker 重启后首次懒恢复休眠清单标记时，若清单正文读失败或状态目录 listdir 抛 OSError，
        # 不得把空快照缓存进 sleep_marks，恢复后下一轮应重试并正确识别手工 A.done 放行 B。
        qa, qb = self.hosts.queues({"s": ["A|true   # gpus=0"], "b": ["B|sleep 30   # gpus=0 after=A"]}, "pa")
        for q in (qa, qb):
            os.makedirs(q["state"], exist_ok=True)
        Path(qa["state"], "A.done").write_text("")
        self.assertEqual(self.add(qa, host="t")[0], 0)
        self.w.tick(self.w.registry(), True)
        self.hosts.advance(self.m.IDLE_REG_S + 10)
        self.w.tick(self.w.registry(), False)
        self.assertTrue(self.status()["queues"][0]["sleeping"])
        self.assertEqual(self.add(qb, host="t")[0], 0)
        w2 = self.hosts.worker("t")
        w2.load_prev()
        qs = w2.registry()
        # 1) 模拟清单正文临时读失败：不得缓存空快照
        real_read = self.m.common.read
        with mock.patch.object(self.m.common, "read", side_effect=lambda p, default=None: default if str(p) == str(qa["jobs_path"]) else real_read(p, default)):
            w2.tick(qs, True)
        self.assertEqual(w2.sleep_marks, {})
        self.assertIsNone(w2.dep_idx.get(("pa", "A")))
        # 2) 模拟状态目录 listdir 临时 OSError：同样不得缓存空快照
        real_ls = os.listdir
        with mock.patch("os.listdir", side_effect=lambda p: (_ for _ in ()).throw(OSError("nfs timeout")) if str(p) == str(qa["state"]) else real_ls(p)):
            w2.tick(qs, False)
        self.assertEqual(w2.sleep_marks, {})
        self.assertIsNone(w2.dep_idx.get(("pa", "A")))
        # 3) 恢复正常后，下一轮重试成功恢复 A.done 并放行 B
        w2.tick(qs, False)
        try:
            self.assertEqual(w2.dep_idx.get(("pa", "A")), "done")
            self.assertTrue(any(j["name"] == "B" for j in w2.running.values()))
        finally:
            for j in list(w2.running.values()):
                try:
                    os.killpg(j["pid"], 9)
                except OSError:
                    pass

    def test_pool_opars_retries_after_transient_read_error(self):
        # 第四轮主审意见 #1：算力池 par=2 清单在 list_of 命中缓存但读取 par 发生临时 I/O 错误时，
        # 不能把缺省 par=1 缓存进 opars；恢复可读后应读出 par=2 并把无依赖的 B 放进窗口。
        qp, = self.hosts.queues({"p": ["# labmon: par=2", "A|true   # gpus=0 after=B", "B|true   # gpus=0"]}, "pa")
        os.makedirs(qp["state"], exist_ok=True)
        self.assertEqual(self.add(qp, host="pool")[0], 0)
        # 先预热 list_of 缓存，但清空 opars（模拟 list_of 缓存命中而本次读取 par 遇到临时读失败）
        self.assertIsNotNone(self.w.list_of(qp["jobs_path"]))
        self.w.opars.clear()
        real_read = self.m.common.read
        with mock.patch.object(self.m.common, "read", side_effect=lambda p, default=None: default if str(p) == str(qp["jobs_path"]) else real_read(p, default)):
            self.w.pool_todo(self.hosts.now())
        # 临时读取失败不得把 par=1 写进 opars
        self.assertNotIn(qp["jobs_path"], self.w.opars)
        # 恢复正常后，下一轮读出 par=2，win 包含 (A, B)，pool_view 选中无依赖的 B
        self.w.pool_todo(self.hosts.now())
        h = next(x for x in self.w.pool_heads if x["root"] == qp["root"])
        self.assertEqual(len(h.get("win") or []), 2)
        self.assertEqual([n for n, _ in h["win"]], ["A", "B"])


class WorkerPackageTest(unittest.TestCase):
    """#168 第 1 步：worker 拆成 labmon/worker/ 子包后，默认路径、薄入口转发与模块级打桩透传均保持与原单文件一致。"""

    def test_default_paths_and_facade_forwarding(self):
        from labmon import labmon_worker, worker as WPKG
        pkg_parent = str(WORKER.resolve().parent)
        m = load_worker({})
        # 默认 HOME 与 KA_SH 指回 worker/ 的上级目录（即 <worker_home>），不是 worker/ 子目录本身
        self.assertEqual(m.BASE_DIR, pkg_parent)
        self.assertEqual(os.path.dirname(m.KA_SH), pkg_parent)
        self.assertEqual(os.path.basename(m.KA_SH), "ka.sh")
        # 薄入口 labmon_worker.py 透明转发公共符号，与 labmon.worker 同一对象
        self.assertIs(labmon_worker.Worker, WPKG.Worker)
        self.assertIs(labmon_worker.queue_stop_path, WPKG.queue_stop_path)
        self.assertIs(labmon_worker.fair_key, WPKG.fair_key)
        # 对包外观写入属性（如 Clock、PROC）同步穿透到归属子模块，恢复后不残留
        orig_proc = m.PROC
        with mock.patch.object(m, "PROC", "/fake/proc"):
            self.assertEqual(m.common.PROC, "/fake/proc")
        self.assertEqual(m.common.PROC, orig_proc)

    def test_entry_script_runs_from_copied_worker_home(self):
        """把入口与 worker/ 拷到独立临时目录（模拟服务器 <worker_home>）：不依赖仓库路径也能独立运行子命令。"""
        from fixtures import copy_worker
        with tempfile.TemporaryDirectory() as td:
            wh = Path(td).resolve() / "home"
            copy_worker(wh)
            env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "LABMON_HOME", "KA_SH")}
            r = subprocess.run([sys.executable, str(wh / "labmon_worker.py"), "ls", "--host", "demo"],
                               cwd=td, env=env, capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("worker：未运行", r.stdout)


class GpuCpuReserveTest(unittest.TestCase):
    """Issue #225：GPU 主机保底 CPU 核、纯 CPU 自动封顶与降 nice、纯 CPU 超核时的 GPU 有限弹性放行。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name).resolve()
        self.m = load_worker({"LABMON_HOME": str(self.d / "home"), "LABMON_LOCAL": str(self.d / "local"),
                              "LABMON_SLOTS": str(self.d / "slots"), "LABMON_TICK": "1"})
        self.now = 1_000_000.0

    def tearDown(self):
        self.tmp.cleanup()

    def card(self, i, free=45000.0, total=46068.0, other=0.0):
        return {"i": i, "uuid": "GPU-%s" % chr(97 + i), "total": total, "free": free, "keep": 0.0, "other": other, "ka": False}

    def job(self, name="j", ngpu=1, cpus=1, cpu_src="提示值", vram=1.0, ram=1.0, dur=60.0, excl=None, hold=False, allowed=None):
        return {"key": "k:" + name, "lane": "k:" + name, "name": name, "project": "pa", "ngpu": ngpu,
                "vram": vram if ngpu else 0.0, "src": "提示值", "ram": ram, "ram_src": "提示值",
                "cpus": cpus, "cpu_src": cpu_src, "excl": excl, "tag": None, "dur": dur,
                "hold": hold, "deps": [], "deps_any": [], "allowed": allowed, "cards": float(ngpu), "gang": None}

    def ran(self, name, gpus=(), cpu=1.0, ngpu=None, project="pa", hold=False, t1=None):
        ng = len(gpus) if ngpu is None else ngpu
        return {"key": "r:" + name, "lane": "r:" + name, "name": name, "project": project, "t0": self.now - 60, "t1": t1,
                "gpus": list(gpus), "vram": {u: 1024.0 for u in gpus}, "ram": 1.0, "cpu": float(cpu),
                "excl": None, "tag": None, "hold": hold, "ngpu": ng, "use": {"cores": float(cpu)}, "cards": float(ng)}

    def snap(self, cards, jobs=(), cpu_cap=17, cpu_room=None, owner=(), gp=(), ext=()):
        return {"cards": [dict(c) for c in cards], "limit": 100.0, "room": 90.0, "margin": 8.0,
                "cpu_cap": cpu_cap, "cpu_room": float(cpu_cap) if cpu_room is None and cpu_cap is not None else cpu_room,
                "jobs": [dict(j) for j in jobs], "ext": list(ext), "gp": list(gp), "cpu": None, "holds": {}, "tags": {},
                "owner": set(owner), "who": "labmon 之外的进程", "kept": False, "cut": None, "brief": False,
                "gholds": {}, "gangs": {}, "gfirst": {}}

    def test_reserve_limit_and_nice_pure_helpers(self):
        # 唯一实现纯函数边界：17 核 1 卡留 2 核、16 核 2 卡留 4 核、3 核 1 卡配额太小不扣、无 GPU 机不扣不降 nice
        c1, c2, c4 = [self.card(0)], [self.card(0), self.card(1)], [self.card(i) for i in range(4)]
        self.assertEqual(self.m.gpu_cpu_reserve(c1, 17), 2)
        self.assertEqual(self.m.gpu_cpu_reserve(c2, 16), 4)
        self.assertEqual(self.m.gpu_cpu_reserve(c4, 17), 4)       # cap // 4 封顶
        self.assertEqual(self.m.gpu_cpu_reserve(c1, 3), 0)        # 小配额不过度挤压纯 CPU
        self.assertEqual(self.m.gpu_cpu_reserve([], 17), 0)       # 无 GPU 主机不扣保底
        self.assertEqual(self.m.gpu_cpu_reserve(c1, None), 0)     # 无 CPU 配额不扣
        self.assertEqual(self.m.cpu_limit(17, ngpu=0, cards=c1), 15)
        self.assertEqual(self.m.cpu_limit(17, ngpu=1, cards=c1), 17)
        self.assertEqual(self.m.cpu_limit(17, ngpu=0, cards=[]), 17)
        self.assertEqual(self.m.cpu_give(16, 17, ngpu=0, cards=c1), 15)
        self.assertEqual(self.m.cpus_export(16, 17, ngpu=0, cards=c1), 15)
        self.assertEqual(self.m.cpu_give(16, 17, ngpu=0, cards=[]), 16)
        self.assertEqual(self.m.cpu_only_nice(0, c1), self.m.CPU_ONLY_NICE)
        self.assertEqual(self.m.cpu_only_nice(1, c1), 0)
        self.assertEqual(self.m.cpu_only_nice(0, []), 0)
        self.assertEqual(self.m.cpu_only_nice(0, c1, hold=True), 0)

    def test_17core_1gpu_cpu_only_caps_at_15_and_gpu_enters_immediately(self):
        # 17 核 1 卡：纯 CPU 申明 cpus=16 自动封顶为 15 核（不报 nofit_cpu），后续 GPU 2 核秒进，再来的纯 CPU 1 核被保底核挡住；
        # 超过整机容器配额 17（如 cpus=20）仍报 nofit_cpu；无 GPU 机 16 核原样放行不扣保底。
        S = self.snap([self.card(0)], cpu_cap=17)
        cpu16 = self.job("c16", ngpu=0, cpus=16, cpu_src="提示值")
        n, src = self.m.cpu_need(cpu16, S)
        self.assertEqual(n, 15)
        self.assertIn("为 GPU 保底留 2 核，封顶为 15 核", src)
        cs, why, res = self.m.place(cpu16, S, self.now)
        self.assertEqual((cs, why, res), ([], None, False))
        # 按 acct_job 记账进快照：记 15 核
        S["jobs"].append(self.m.acct_job(cpu16, cs, self.now, self.now + 3600, S["cpu_cap"], S["cards"]))
        self.assertEqual(S["jobs"][0]["cpu"], 15.0)
        # 再来纯 CPU 1 核：被 2 核 GPU 保底挡住（正常排队 code=cpu）
        c1 = self.job("c1", ngpu=0, cpus=1, cpu_src="提示值")
        cs2, why2, res2 = self.m.place(c1, S, self.now)
        self.assertIsNone(cs2)
        self.assertTrue(res2)
        self.assertEqual(S["code"], "cpu")
        self.assertIn("为 GPU 预留 2 核", why2)
        # GPU 任务要 2 核：直接秒进（不需要弹性放行，本来就留了 2 核）
        g2 = self.job("g2", ngpu=1, cpus=2, cpu_src="提示值")
        csg, whyg, resg = self.m.place(g2, S, self.now)
        self.assertEqual([c["uuid"] for c in csg], ["GPU-a"])
        self.assertIsNone(whyg)
        self.assertFalse(resg)
        self.assertIsNone(S.get("flex"))
        # 超整机容器配额 17 的纯 CPU 申明仍报 nofit_cpu
        S_empty = self.snap([self.card(0)], cpu_cap=17)
        cs_big, why_big, res_big = self.m.place(self.job("c20", ngpu=0, cpus=20, cpu_src="提示值"), S_empty, self.now)
        self.assertIsNone(cs_big)
        self.assertFalse(res_big)
        self.assertEqual(S_empty["code"], "nofit_cpu")
        self.assertIn("容器配额只有 17 核", why_big)
        # 无 GPU 主机：纯 CPU 16 核不扣保底，后续纯 CPU 1 核照进
        S_nogpu = self.snap([], cpu_cap=17)
        self.assertEqual(self.m.cpu_need(cpu16, S_nogpu), (16, "提示值"))
        cs_ng, _, _ = self.m.place(cpu16, S_nogpu, self.now)
        self.assertEqual(cs_ng, [])
        S_nogpu["jobs"].append(self.m.acct_job(cpu16, cs_ng, self.now, None, S_nogpu["cpu_cap"], S_nogpu["cards"]))
        self.assertEqual(S_nogpu["jobs"][0]["cpu"], 16.0)
        self.assertEqual(self.m.place(c1, S_nogpu, self.now)[0], [])

    def test_multi_cpu_only_and_gpu_already_using_reserve(self):
        # 多个纯 CPU 任务合占不越过 15 核；当在跑 GPU 任务已占 >= 2 核时，不重复扣保底、不浪费余核
        S = self.snap([self.card(0)], [self.ran("c1", [], cpu=6.0, ngpu=0), self.ran("c2", [], cpu=6.0, ngpu=0)], cpu_cap=17)
        self.assertEqual(self.m.cpu_free_for(self.job("c3", ngpu=0, cpus=4), S), (3.0, 2.0))
        self.assertIsNone(self.m.place(self.job("c3", ngpu=0, cpus=4), S, self.now)[0])
        self.assertEqual(self.m.place(self.job("c3", ngpu=0, cpus=3), S, self.now)[0], [])
        # 8 核 1 卡、GPU 已用 6 核（>= 2 核保底）：剩余 2 核纯 CPU 可直接用
        S_gpu = self.snap([self.card(0)], [self.ran("g", ["GPU-a"], cpu=6.0, ngpu=1)], cpu_cap=8)
        self.assertEqual(self.m.cpu_free_for(self.job("c2", ngpu=0, cpus=2), S_gpu), (2.0, 0.0))
        self.assertEqual(self.m.place(self.job("c2", ngpu=0, cpus=2), S_gpu, self.now)[0], [])

    def test_gpu_flex_admission_and_anti_oversell_guards(self):
        # 17 核 1 卡：纯 CPU 实测超核占 16.8 核（cpu_free=0.2），GPU 空闲：
        # 1 核或 2 核 GPU 任务在保底 2 核范围内弹性放行并带 S["flex"] 说明；
        # 超保底（4 核）、累计已达 2 核、目标卡非空、非纯 CPU 挤满、外部占满、整机独占均不触发弹性放行。
        S = self.snap([self.card(0)], [self.ran("c_over", [], cpu=16.8, ngpu=0)], cpu_cap=17)
        self.assertAlmostEqual(self.m.cpu_free(S), 0.2, 2)
        cs, why, res = self.m.place(self.job("g1", ngpu=1, cpus=1), S, self.now)
        self.assertEqual([c["uuid"] for c in cs], ["GPU-a"])
        self.assertIsNone(why)
        self.assertFalse(res)
        self.assertIn("弹性放行", S["flex"])
        self.assertIn("1/2 核", S["flex"])
        # 超保底核（要 3 核 > 2 核）：拒绝
        cs3, why3, res3 = self.m.place(self.job("g3", ngpu=1, cpus=3), S, self.now)
        self.assertIsNone(cs3)
        self.assertTrue(res3)
        self.assertIsNone(S["flex"])
        self.assertIn("CPU 不够", why3)
        # 整机独占：拒绝弹性放行
        self.assertIsNone(self.m.place(self.job("gx", ngpu=1, cpus=1, excl="host"), S, self.now)[0])
        # 卡上已有 GPU 任务（卡不空闲）：不弹性放行同卡硬塞
        S_busy_card = self.snap([self.card(0)], [self.ran("c_over", [], cpu=16.8, ngpu=0), self.ran("g0", ["GPU-a"], cpu=1.0, ngpu=1)], cpu_cap=17)
        self.assertIsNone(self.m.place(self.job("g_more", ngpu=1, cpus=1), S_busy_card, self.now)[0])
        # 2 卡 16 核（rsv=4）：卡 0 忙着 2 核，纯 CPU 超核到 13.8 核，卡 1 空闲 -> 2 核 GPU 弹性放行到卡 1（共 4/4 核），再来 1 核超过 4 核拒绝
        S2 = self.snap([self.card(0), self.card(1)],
                       [self.ran("g0", ["GPU-a"], cpu=2.0, ngpu=1), self.ran("c_over", [], cpu=13.8, ngpu=0)], cpu_cap=16)
        cs_c1, _, _ = self.m.place(self.job("g_c1", ngpu=1, cpus=2), S2, self.now)
        self.assertEqual([c["uuid"] for c in cs_c1], ["GPU-b"])
        self.assertIn("4/4 核", S2["flex"])
        S2["jobs"].append(self.m.acct_job(self.job("g_c1", ngpu=1, cpus=2), cs_c1, self.now, None, S2["cpu_cap"], S2["cards"]))
        self.assertIsNone(self.m.place(self.job("g_over", ngpu=1, cpus=1), S2, self.now)[0])
        # 非纯 CPU 挤满（GPU 自己占满 16.8 核，无纯 CPU 任务）：不弹性放行
        S_gpu_full = self.snap([self.card(0), self.card(1)], [self.ran("g_big", ["GPU-a"], cpu=16.8, ngpu=1)], cpu_cap=17)
        self.assertIsNone(self.m.place(self.job("g_wait", ngpu=1, cpus=1), S_gpu_full, self.now)[0])
        # 借来主机/外部进程占满（cpu_room=0.5 < n=1）：不弹性放行，绝不挤占外部或对方预留
        S_ext = self.snap([self.card(0)], [self.ran("c_over", [], cpu=16.0, ngpu=0)], cpu_cap=17, cpu_room=0.5)
        self.assertIsNone(self.m.place(self.job("g1", ngpu=1, cpus=1), S_ext, self.now)[0])
        # cpu_room 很小时（1 核），历史估计 10 核的 GPU 任务会被 cpu_need 封顶为 1 核，
        # 但启动后实际导出与记账仍为 10 核，gpu_cpu_flex 必须按实际记账核数校验、拒绝弹性放行；真正 1 核 GPU 任务照常放行
        S_small = self.snap([self.card(0)], [self.ran("c1", [], cpu=1.0, ngpu=0)], cpu_cap=17, cpu_room=1.0)
        g10 = self.job("g10", ngpu=1, cpus=10, cpu_src="同名")
        self.assertEqual(self.m.cpu_need(g10, S_small)[0], 1)
        self.assertIsNone(self.m.place(g10, S_small, self.now)[0])
        self.assertIsNone(S_small["flex"])
        g1_real = self.job("g1_real", ngpu=1, cpus=1, cpu_src="同名")
        self.assertEqual([c["uuid"] for c in self.m.place(g1_real, S_small, self.now)[0]], ["GPU-a"])
        self.assertIn("1/2 核", S_small["flex"])

    def test_cpu_only_tick_snapshot_keeps_host_gpu_reserve(self):
        # 回归测试：当一轮只有纯 CPU 请求时，gpu_state() 返回 gpus=[] 传入 snapshot(limits, [], [])，
        # S["cards"] 为空，但 S["ngpus"] 仍保留主机实际 GPU 卡数，保底 2 核不失效：
        # 17 核 1 卡机上 c16(cpus=16) 封顶 15 核放行并导出 LABMON_CPUS=15，同轮 c2(cpus=2) 被挡住，不侵占 GPU 保底核。
        w = self.m.Worker("t")
        os.makedirs(w.p.dir, exist_ok=True)
        w.info = {"gpus": [{"i": 0, "uuid": "GPU-a", "name": "fake", "total": 46068.0, "free": 45000.0}],
                  "cpu_quota": 17.0, "mem": {"limit": 100.0, "anon": 5.0}}
        S = w.snapshot({}, gpus=[], gp=[])
        self.assertEqual(S["cards"], [])
        self.assertEqual(S["ngpus"], 1)
        self.assertEqual(self.m.snap_ngpus(S), 1)
        c16 = self.job("c16", ngpu=0, cpus=16, cpu_src="提示值")
        self.assertEqual(self.m.cpu_need(c16, S)[0], 15)
        cs1, why1, _ = self.m.place(c16, S, self.now)
        self.assertEqual(cs1, [])
        self.assertIsNone(why1)
        # 记账后 c16 占 15 核（与 Worker.acct 一致），剩余 2 核为 GPU 保底，第二个纯 CPU 2 核（乃至 1 核）都应被挡住
        w.running["q1"] = {"key": "q1", "name": "c16", "ngpu": 0, "gpus": [], "t0": self.now,
                           "est": {"ram": 1.0, "vram": 0.0, "cpus": 16, "cpu_src": "提示值"}, "use": {}}
        S2 = w.snapshot({}, gpus=[], gp=[])
        self.assertEqual(S2["jobs"][0]["cpu"], 15.0)
        self.assertEqual(self.m.cpu_free_for(self.job("c2", ngpu=0, cpus=2, cpu_src="提示值"), S2), (0.0, 2.0))
        cs2, why2, res2 = self.m.place(self.job("c2", ngpu=0, cpus=2, cpu_src="提示值"), S2, self.now)
        self.assertIsNone(cs2)
        self.assertTrue(res2)
        self.assertIn("为 GPU 预留 2 核", why2)
        # 此时来一个 2 核 GPU 任务（带查卡列表）照常秒进
        S3 = w.snapshot({}, gpus=[(0, "GPU-a", 45000.0)], gp=[])
        cs3, why3, _ = self.m.place(self.job("g2", ngpu=1, cpus=2, cpu_src="提示值"), S3, self.now)
        self.assertEqual([c["uuid"] for c in cs3], ["GPU-a"])
        self.assertIsNone(why3)

    def test_simulate_fit_and_offers_consistent_with_place(self):
        # 推演（simulate）、fit（FitHost.open）与真放行（place）共用同一套纯函数，结论一致
        S = self.snap([self.card(0)], [self.ran("c_over", [], cpu=16.8, ngpu=0, t1=self.now + 3600)], cpu_cap=17)
        # 1) 推演：1 核 GPU 任务在 t=now 立刻弹性放行，3 核 GPU 任务排在纯 CPU 结束（t=now+3600）之后
        q_g1 = {"key": "q1", "kind": "queue", "project": "pb", "allowed": None, "since": self.now, "jobs": [self.job("g1", ngpu=1, cpus=1, dur=30.0)]}
        q_g3 = {"key": "q3", "kind": "queue", "project": "pc", "allowed": None, "since": self.now, "jobs": [self.job("g3", ngpu=1, cpus=3, dur=30.0)]}
        out, stuck = self.m.simulate(self.now, S, [q_g1, q_g3], set())
        self.assertEqual(stuck, {})
        by_name = {e["name"]: e["t0"] for e in out}
        self.assertEqual(by_name["g1"], self.now)
        self.assertEqual(by_name["g3"], self.now + 3600)
        # 2) 推演：空 17 核 1 卡机上纯 CPU 申明 16 核与 GPU 2 核同时在 t=now 放行，纯 CPU 记 15 核、第二个纯 CPU 排在其后
        S0 = self.snap([self.card(0)], [], cpu_cap=17)
        q_c1 = {"key": "qc1", "kind": "queue", "project": "pa", "allowed": None, "since": self.now, "jobs": [self.job("c16", ngpu=0, cpus=16, dur=60.0)]}
        q_c2 = {"key": "qc2", "kind": "queue", "project": "pa", "allowed": None, "since": self.now, "jobs": [self.job("c2", ngpu=0, cpus=1, dur=10.0)]}
        q_g2 = {"key": "qg2", "kind": "queue", "project": "pb", "allowed": None, "since": self.now, "jobs": [self.job("g2", ngpu=1, cpus=2, dur=30.0)]}
        out2, stuck2 = self.m.simulate(self.now, S0, [q_c1, q_c2, q_g2], set())
        self.assertEqual(stuck2, {})
        t0s = {e["name"]: e["t0"] for e in out2}
        self.assertEqual((t0s["c16"], t0s["g2"], t0s["c2"]), (self.now, self.now, self.now + 3600))
        # 3) FitHost.open 与真放行一致：17 核 1 卡空机，纯 CPU cpus=16（有历史记录避免 solo_host）放行并记 15 核，随后 GPU 2 核放得下
        st = {"t": self.now, "info": {"gpus": [{"i": 0, "uuid": "GPU-a", "name": "fake", "total": 46068.0, "free": 45000.0}],
                                      "mem": {"limit": 100.0}, "cpu_quota": 17.0, "nproc": 64},
              "room": {"ram": 90.0, "margin": 8.0, "gpus": {"GPU-a": 45000.0}, "cpu": 17.0, "cpu_cap": 17, "other_cpu": 0.0, "keep": {}, "owner": []},
              "running": [], "external": [], "gpu_procs": [], "limits": {}, "overrides": [], "util10": {}}
        hist = [usage_row("c16", "pa", 100, 700, ram_peak=1.0, cores_peak=15.0, gpus=[]),
                usage_row("g2", "pb", 100, 700, ram_peak=1.0, vram_peak=2048.0, cores_peak=2.0, gpus=["GPU-a"])]
        fh = self.m.FitHost("t", st, hist, {})
        q_cpu = {"key": "q_cpu", "root": str(self.d), "jobs": "q.txt", "project": "pa", "gpus": None, "_host": "t"}
        q_gpu = {"key": "q_gpu", "root": str(self.d), "jobs": "g.txt", "project": "pb", "gpus": None, "_host": "t"}
        r1, e1, x1 = fh.req(q_cpu, "c16", "true   # gpus=0 cpus=16 ram=1", None)
        say1, why1 = fh.open(r1, e1, x1, self.now)
        self.assertIsNone(why1)
        self.assertIn("15 核", say1)
        self.assertEqual(fh.S["jobs"][0]["cpu"], 15.0)
        r2, e2, x2 = fh.req(q_gpu, "g2", "true   # gpus=1 cpus=2 vram=2 ram=1", None)
        say2, why2 = fh.open(r2, e2, x2, self.now)
        self.assertIsNone(why2)
        self.assertIn("卡 0", say2)
        # 4) FitHost 在纯 CPU 实测超核 16.8 核时也能对 1 核 GPU 任务弹性放行
        st_over = dict(st, room=dict(st["room"], cpu=0.2),
                       running=[{"name": "c_over", "project": "pa", "t0": self.now - 60, "gpus": [], "acct": {"ram": 1.0, "vram": 0, "cpu": 16.8}, "use": {"cores": 16.8}}])
        fh_over = self.m.FitHost("t", st_over, hist, {})
        r3, e3, x3 = fh_over.req(q_gpu, "g2", "true   # gpus=1 cpus=2 vram=2 ram=1", None)
        say3, why3 = fh_over.open(r3, e3, x3, self.now)
        self.assertIsNone(why3)
        self.assertIn("卡 0", say3)

    def test_start_and_slot_apply_capped_labmon_cpus_and_nice(self):
        # 17 核 1 卡启动纯 CPU 清单任务：LABMON_CPUS 自动封顶 15 且进程 nice 提升 +10；
        # 无 GPU 机启动纯 CPU：LABMON_CPUS 保持 16 且不降 nice；
        # 缺少 nice 命令与 setpriority 权限受限时静默降级不崩启动；单元申请 .ok 带 nice 并在 exec 前应用。
        w = self.m.Worker("t")
        os.makedirs(w.p.dir, exist_ok=True)
        root = self.d / "proj"
        (root / "jobs").mkdir(parents=True)
        (root / "state").mkdir()
        (root / "logs").mkdir()
        q = {"key": "q", "root": str(root), "jobs": "jobs/q.txt", "jobs_path": str(root / "jobs" / "q.txt"),
             "state": str(root / "state"), "logs": str(root / "logs"), "env": None, "project": "pa", "gpus": None, "stop": "term", "par": 1}
        base_nice = os.nice(0)
        py_cmd = "%s -c 'import os; print(os.environ[\"LABMON_CPUS\"], os.nice(0))'" % sys.executable

        def run_one(name, gpus_info, ngpu=0, cpus=16):
            w.info = {"gpus": gpus_info, "cpu_quota": 17.0, "mem": {"limit": 100.0, "anon": 5.0}}
            job = {"key": name, "name": name, "cmd": py_cmd + " > %s.out" % name, "ngpu": ngpu, "vram": 0.0, "ram": 1.0,
                   "cpus": cpus, "excl": None, "tag": None, "est": {"vram": 0.0, "ram": 1.0, "cpus": cpus, "cpu_src": "提示值"}}
            w.running.clear()
            (root / "state" / "current").unlink(missing_ok=True)
            self.assertIsNone(w.start(q, job, [{"i": 0, "uuid": "GPU-a"}] if ngpu else []))
            t = time.time()
            while not (root / "state" / (name + ".rc")).exists() and time.time() - t < 10:
                time.sleep(0.05)
            self.assertEqual((root / "state" / (name + ".rc")).read_text().strip(), "0")
            parts = (root / (name + ".out")).read_text().strip().split()
            return int(parts[0]), int(parts[1])

        gpu_list = [{"i": 0, "uuid": "GPU-a", "name": "fake", "total": 46068.0, "free": 45000.0}]
        # GPU 主机 + 纯 CPU 16 核 -> 封顶 15 核、nice +10
        cpus_gpu_host, nice_gpu_host = run_one("cpu_on_gpu", gpu_list, ngpu=0, cpus=16)
        self.assertEqual(cpus_gpu_host, 15)
        self.assertGreaterEqual(nice_gpu_host, min(19, base_nice + self.m.CPU_ONLY_NICE))
        # GPU 主机 + GPU 任务 16 核 -> 不封顶、不降 nice
        cpus_gpu_job, nice_gpu_job = run_one("gpu_on_gpu", gpu_list, ngpu=1, cpus=16)
        self.assertEqual(cpus_gpu_job, 16)
        self.assertEqual(nice_gpu_job, base_nice)
        # 无 GPU 主机 + 纯 CPU 16 核 -> 不封顶、不降 nice
        cpus_no_gpu, nice_no_gpu = run_one("cpu_on_cpu", [], ngpu=0, cpus=16)
        self.assertEqual(cpus_no_gpu, 16)
        self.assertEqual(nice_no_gpu, base_nice)
        # 缺少 nice 命令且 setpriority 报权限拒绝时，任务依然正常启动成功
        with mock.patch("shutil.which", return_value=None), mock.patch("os.setpriority", side_effect=PermissionError("denied")):
            cpus_fb, nice_fb = run_one("cpu_fallback", gpu_list, ngpu=0, cpus=16)
        self.assertEqual(cpus_fb, 15)
        self.assertEqual(nice_fb, base_nice)
        # 带 .env（含变量与 shell 函数）、含引号命令、非零退出码在 nice 包装下原样生效，且启动瞬间即被 alive_job 识别
        env_file = root / "env.sh"
        env_file.write_text("MY_TAG='a b'\nmy_fn() { echo \"fn:$MY_TAG\"; }\n")
        q_env = dict(q, env=str(env_file))
        w.info = {"gpus": gpu_list, "cpu_quota": 17.0, "mem": {"limit": 100.0, "anon": 5.0}}
        w.running.clear()
        (root / "state" / "current").unlink(missing_ok=True)
        j_env = {"key": "cpu_env", "name": "cpu_env", "cmd": "my_fn > cpu_env.out; exit 7", "ngpu": 0, "vram": 0.0, "ram": 1.0,
                 "cpus": 4, "excl": None, "tag": None, "est": {"vram": 0.0, "ram": 1.0, "cpus": 4, "cpu_src": "提示值"}}
        self.assertIsNone(w.start(q_env, j_env, []))
        t = time.time()
        while not (root / "state" / "cpu_env.rc").exists() and time.time() - t < 10:
            time.sleep(0.05)
        self.assertEqual((root / "state" / "cpu_env.rc").read_text().strip(), "7")
        self.assertEqual((root / "cpu_env.out").read_text().strip(), "fn:a b")
        # 启动后立即检查 alive_job（无二次 execve 竞态）
        w.running.clear()
        (root / "state" / "current").unlink(missing_ok=True)
        j_alive = {"key": "cpu_alive", "name": "cpu_alive", "cmd": "sleep 5", "ngpu": 0, "vram": 0.0, "ram": 1.0,
                   "cpus": 2, "excl": None, "tag": None, "est": {"vram": 0.0, "ram": 1.0, "cpus": 2, "cpu_src": "提示值"}}
        self.assertIsNone(w.start(q, j_alive, []))
        j_run = next(iter(w.running.values()))
        pid_alive = j_run["pid"]
        try:
            self.assertTrue(w.alive_job(j_run))
        finally:
            try:
                os.killpg(pid_alive, signal.SIGKILL)
            except OSError:
                pass
            try:
                os.waitpid(pid_alive, 0)
            except OSError:
                pass
        # 单元申请 grant：GPU 机纯 CPU 写 nice=10 与封顶 cpus=15 到 .ok；无 GPU 机不写 nice
        os.makedirs(self.m.SLOTS, exist_ok=True)
        w.info = {"gpus": gpu_list, "cpu_quota": 17.0}
        r_slot = {"key": "slot:s1", "id": "s1", "pid": os.getpid(), "project": "pa", "name": "sc1", "ngpu": 0,
                  "est": {"vram": 0.0, "ram": 1.0, "cpus": 16, "cpu_src": "提示值"}}
        w.grant(r_slot, [])
        ok1 = json.loads((Path(self.m.SLOTS) / "s1.ok").read_text())
        self.assertEqual((ok1["cpus"], ok1["nice"]), (15, self.m.CPU_ONLY_NICE))
        w.info = {"gpus": [], "cpu_quota": 17.0}
        r_slot2 = dict(r_slot, key="slot:s2", id="s2", name="sc2")
        w.grant(r_slot2, [])
        ok2 = json.loads((Path(self.m.SLOTS) / "s2.ok").read_text())
        self.assertEqual(ok2["cpus"], 16)
        self.assertNotIn("nice", ok2)

    def test_cpu_line_shows_gpu_reserve_only_when_gpu_present(self):
        # cpu_line 在有 GPU 主机展示保底核与纯 CPU 上限及剩余；无 GPU 主机保持原格式
        st_gpu = {"info": {"cpu_quota": 17.0, "nproc": 64, "gpus": [{"i": 0, "uuid": "GPU-a"}]},
                  "room": {"cpu": 2.0, "cpu_cap": 17},
                  "running": [{"name": "c16", "gpus": [], "acct": {"cpu": 15.0}}]}
        line = self.m.cpu_line(st_gpu)
        self.assertIn("为 GPU 保底留 2 核，纯 CPU 上限 15 核", line)
        self.assertIn("还能给新任务 2 核（纯 CPU 最多 0 核）", line)
        # GPU 任务已用满 2 核保底时不再重复附括号
        st_gpu_used = dict(st_gpu, room={"cpu": 11.0, "cpu_cap": 17},
                           running=[{"name": "g6", "gpus": ["GPU-a"], "acct": {"cpu": 6.0}}])
        line2 = self.m.cpu_line(st_gpu_used)
        self.assertIn("为 GPU 保底留 2 核，纯 CPU 上限 15 核", line2)
        self.assertNotIn("纯 CPU 最多", line2)

    def test_dynamic_gpu_reserve_prevents_cpu_steal_in_handover_gap(self):
        # 17 核 + 1 卡主机：GPU par=3, cpus=2 已有 1 路在跑、另 2 路待跑；纯 CPU par=2, cpus=7 已有 1 路（7 核 / 8 核）在跑、
        # 第 2 路待跑。纯 CPU 项目 card_share=0 在 fair_key 排前，动态预留必须拦下第 2 路纯 CPU、放行 2 路待跑 GPU，
        # 且真放行（Worker.tick 的 admit 链路）与 simulate 推演结论完全一致。
        for cpu1_used in (7.0, 8.0):
            S = self.snap(
                [self.card(0, free=45000.0, total=46068.0)],
                [self.ran("g1", ["GPU-a"], cpu=2.0, ngpu=1, project="pg", t1=self.now + 3600),
                 self.ran("c1", [], cpu=cpu1_used, ngpu=0, project="pc", t1=self.now + 3600)],
                cpu_cap=17,
            )
            S["jobs"][0]["lane"] = "qg"
            S["jobs"][1]["lane"] = "qc"
            q_gpu = {
                "key": "qg", "kind": "queue", "project": "pg", "allowed": None, "since": self.now, "par": 3,
                "jobs": [
                    dict(self.job("g2", ngpu=1, cpus=2, vram=8.0, dur=60.0), project="pg"),
                    dict(self.job("g3", ngpu=1, cpus=2, vram=8.0, dur=60.0), project="pg"),
                ],
            }
            q_cpu = {
                "key": "qc", "kind": "queue", "project": "pc", "allowed": None, "since": self.now, "par": 2,
                "jobs": [
                    dict(self.job("c2", ngpu=0, cpus=7, dur=120.0), project="pc"),
                ],
            }
            # 1) simulate 推演：pg 已有高 GPU 用量、pc 用量为 0，pc 排前但仍让核给 g2/g3，g2/g3 在 t=now 放行，c2 排在 t+3600 之后
            out, stuck = self.m.simulate(self.now, S, [q_cpu, q_gpu], set(), use={"pg": 10.0, "pc": 0.0})
            self.assertEqual(stuck, {})
            t0s = {e["name"]: e["t0"] for e in out}
            self.assertEqual(t0s["g2"], self.now)
            self.assertEqual(t0s["g3"], self.now)
            self.assertEqual(t0s["c2"], self.now + 3600)

            # 2) 真放行链路（Worker + _gpu_probe_spec + admit + place）：结果与推演完全一致
            w = self.m.Worker("h_dyn")
            os.makedirs(w.p.dir, exist_ok=True)
            w.info = {"gpus": [{"i": 0, "uuid": "GPU-a", "name": "fake", "total": 46068.0, "free": 45000.0}],
                      "cpu_quota": 17.0, "mem": {"limit": 100.0, "anon": 5.0}}
            w.running = {
                "qg:g1": {"key": "qg:g1", "lane": "qg", "kind": "queue", "project": "pg", "name": "g1", "ngpu": 1,
                          "gpus": ["GPU-a"], "t0": self.now - 60,
                          "est": {"ram": 1.0, "vram": 8.0, "cpus": 2, "cpu_src": "提示值"}, "use": {"cores": 2.0}},
                "qc:c1": {"key": "qc:c1", "lane": "qc", "kind": "queue", "project": "pc", "name": "c1", "ngpu": 0,
                          "gpus": [], "t0": self.now - 60,
                          "est": {"ram": 1.0, "vram": 0.0, "cpus": 7, "cpu_src": "提示值"}, "use": {"cores": cpu1_used}},
            }
            w.par_hi["qg"] = (3, self.now - 10)   # 此前跑过 3 路，此刻属交接补位
            q_g_meta = {"key": "qg", "gpus": None, "par": 3}
            q_c_meta = {"key": "qc", "gpus": None, "par": 2}
            reqs = [
                {"key": "qc:c2", "kind": "queue", "q": q_c_meta, "project": "pc", "name": "c2", "ngpu": 0,
                 "excl": None, "tag": None, "dur": 120.0, "cut": 144.0, "since": self.now, "charge": 0.0,
                 "deps": [], "deps_any": [], "needs": [],
                 "est": {"vram": 0.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值", "cpus": 7, "cpu_src": "提示值"}},
                {"key": "qg:g2", "kind": "queue", "q": q_g_meta, "project": "pg", "name": "g2", "ngpu": 1,
                 "excl": None, "tag": None, "dur": 60.0, "cut": 72.0, "since": self.now, "charge": 1.0,
                 "deps": [], "deps_any": [], "needs": [],
                 "est": {"vram": 8.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值", "cpus": 2, "cpu_src": "提示值"}},
                {"key": "qg:g3", "kind": "queue", "q": q_g_meta, "project": "pg", "name": "g3", "ngpu": 1,
                 "excl": None, "tag": None, "dur": 60.0, "cut": 72.0, "since": self.now, "charge": 1.0,
                 "deps": [], "deps_any": [], "needs": [],
                 "est": {"vram": 8.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值", "cpus": 2, "cpu_src": "提示值"}},
            ]
            launched = []

            def fake_launch(r, cards):
                launched.append(r["name"])
                w.running[r["key"]] = {
                    "key": r["key"], "lane": r["q"]["key"], "kind": "queue", "project": r["project"], "name": r["name"],
                    "ngpu": r["ngpu"], "gpus": [c["uuid"] for c in cards], "t0": self.now,
                    "est": r["est"], "use": {},
                }
                return None

            rest_box = [()]

            def place_tick(r):
                snap = w.snapshot({}, gpus=[(0, "GPU-a", 45000.0)], gp=[])
                if self.m.job_ngpu(r) == 0:
                    snap["gpu_cpu_dyn"] = self.m.gpu_dyn_reserve(snap, rest_box[0], self.now,
                                                                 lambda q, sp: w._gpu_probe_spec(q, sp, self.now))
                return w.place(r, snap, launch=fake_launch)

            waits = self.m.admit(reqs, set(), self.m.POLICY, {"pg": 10.0, "pc": 0.0}, self.now,
                                 place_tick, lambda r: None, before=lambda r, rest: rest_box.__setitem__(0, rest))
            self.assertEqual(launched, ["g2", "g3"])
            self.assertEqual([r["name"] for r, _, _ in waits], ["c2"])
            self.assertIn("为 GPU 预留 4 核", waits[0][1])

    def test_dynamic_gpu_reserve_zero_when_no_fit_gpu_and_capped(self):
        # 1) 无待跑 GPU 时，纯 CPU 按原静态保底上限正常放行不浪费核
        S_busy_gpu = self.snap(
            [self.card(0, free=45000.0, total=46068.0)],
            [self.ran("g1", ["GPU-a"], cpu=2.0, ngpu=1, project="pg", t1=self.now + 3600),
             self.ran("c1", [], cpu=7.0, ngpu=0, project="pc", t1=self.now + 3600)],
            cpu_cap=17,
        )
        self.assertEqual(self.m.gpu_dyn_reserve(S_busy_gpu, [], self.now), 0.0)
        q_cpu = {"key": "qc", "kind": "queue", "project": "pc", "allowed": None, "since": self.now, "par": 2,
                 "jobs": [dict(self.job("c2", ngpu=0, cpus=7, dur=60.0), project="pc")]}
        out_no_gpu, stuck_no_gpu = self.m.simulate(self.now, S_busy_gpu, [q_cpu], set())
        self.assertEqual(stuck_no_gpu, {})
        self.assertEqual(out_no_gpu[0]["t0"], self.now)

        # 2) 待跑 GPU 显存不够（卡已满）或外部占卡（unacct）放不下新 GPU 任务时，动态预留为 0，纯 CPU 照常放行
        S_vram_full = self.snap(
            [self.card(0, free=4000.0, total=46068.0)],
            [self.ran("g1", ["GPU-a"], cpu=2.0, ngpu=1, project="pg", t1=self.now + 3600),
             self.ran("c1", [], cpu=7.0, ngpu=0, project="pc", t1=self.now + 3600)],
            cpu_cap=17,
        )
        S_vram_full["jobs"][0]["vram"] = {"GPU-a": 40000.0}
        g_big_vram = dict(self.job("g_big", ngpu=1, cpus=4, vram=20.0, dur=60.0), project="pg")
        self.assertEqual(self.m.gpu_dyn_reserve(S_vram_full, [g_big_vram], self.now), 0.0)
        q_gpu_full = {"key": "qg", "kind": "queue", "project": "pg", "allowed": None, "since": self.now,
                      "jobs": [g_big_vram]}
        out_full, stuck_full = self.m.simulate(self.now, S_vram_full, [q_cpu, q_gpu_full], set(), use={"pg": 10.0, "pc": 0.0})
        self.assertEqual(stuck_full, {})
        t0s_full = {e["name"]: e["t0"] for e in out_full}
        self.assertEqual(t0s_full["c2"], self.now)

        S_unacct = dict(S_busy_gpu, unacct={"GPU-a"}, unacct_info={"GPU-a": {"busy": True, "deduct": 2048.0, "why": "外部占卡"}})
        self.assertEqual(self.m.gpu_dyn_reserve(S_unacct, [dict(self.job("g2", ngpu=1, cpus=4, vram=8.0), project="pg")], self.now), 0.0)

        # 3) 待跑 GPU 核需求之和超整机 cpu_room - gpu_used 时封顶不超上限
        S_cap = self.snap([self.card(0), self.card(1)],
                          [self.ran("g0", ["GPU-a"], cpu=2.0, ngpu=1, project="pg")], cpu_cap=10, cpu_room=10.0)
        g_6a = dict(self.job("g6a", ngpu=1, cpus=6, vram=4.0), project="pg")
        g_6b = dict(self.job("g6b", ngpu=1, cpus=6, vram=4.0), project="pg")
        g_2c = dict(self.job("g2c", ngpu=1, cpus=2, vram=4.0), project="pg")
        # 已有 2 核 GPU，上限 10 -> 最多预留 8 核：g6a(6) 计入，g6b(6) 超 8 跳过，g2c(2) 计入，合计 8.0
        self.assertEqual(self.m.gpu_dyn_reserve(S_cap, [g_6a, g_6b, g_2c], self.now), 8.0)

    def test_dynamic_gpu_reserve_cpu_yield_does_not_become_barrier(self):
        # 关键防死锁：纯 CPU 待跑任务已等满 wait_cap（40 分钟 >= 30 分钟）且在 fair_key 排前，
        # 因让核给待跑 GPU 被挡下时绝不能成为挡住后续待跑 GPU 的公平份额屏障（真放行 + 推演均不死锁）。
        S = self.snap(
            [self.card(0, free=45000.0, total=46068.0)],
            [self.ran("g1", ["GPU-a"], cpu=2.0, ngpu=1, project="pg", t1=self.now + 3600),
             self.ran("c1", [], cpu=7.0, ngpu=0, project="pc", t1=self.now + 3600)],
            cpu_cap=17,
        )
        old_since = self.now - 2400.0   # 已等 40 分钟 >= cap(1800s)
        c2 = dict(self.job("c2", ngpu=0, cpus=7, dur=120.0), kind="queue", project="pc", since=old_since, charge=0.0)
        g2 = dict(self.job("g2", ngpu=1, cpus=2, vram=8.0, dur=60.0), kind="queue", project="pg", since=self.now, charge=1.0)
        g3 = dict(self.job("g3", ngpu=1, cpus=2, vram=8.0, dur=60.0), kind="queue", project="pg", since=self.now, charge=1.0)

        # 1) 直接走 admit + place（模拟真放行）：c2 不成屏障，g2/g3 顺利放行
        S_live = dict(S, jobs=[dict(j) for j in S["jobs"]], holds={}, gholds={}, gfirst={})
        launched = []
        rest_box = [()]

        def do_place(r):
            S_live["gpu_cpu_dyn"] = self.m.gpu_dyn_reserve(S_live, rest_box[0], self.now) if self.m.job_ngpu(r) == 0 else 0.0
            try:
                cs, why, res = self.m.place(r, S_live, self.now)
            finally:
                S_live["gpu_cpu_dyn"] = 0.0
            if cs is not None:
                launched.append(r["name"])
                S_live["jobs"].append(self.m.acct_job(r, cs, self.now, self.now + 3600, S_live["cpu_cap"], self.m.snap_ngpus(S_live)))
                return None
            return why, res

        waits = self.m.admit([c2, g2, g3], set(), self.m.POLICY, {"pg": 10.0, "pc": 0.0}, self.now,
                             do_place, shadow=lambda r: self.now, before=lambda r, rest: rest_box.__setitem__(0, rest))
        self.assertEqual(launched, ["g2", "g3"])
        self.assertEqual([r["name"] for r, _, _ in waits], ["c2"])
        self.assertFalse(waits[0][2].get("barrier"))

        # 2) simulate 推演同样不死锁：g2/g3 在 t=now 放行，c2 排在 t+3600
        q_cpu = {"key": "qc", "kind": "queue", "project": "pc", "allowed": None, "since": old_since, "par": 2,
                 "jobs": [dict(self.job("c2", ngpu=0, cpus=7, dur=120.0), project="pc")]}
        q_gpu = {"key": "qg", "kind": "queue", "project": "pg", "allowed": None, "since": self.now, "par": 3,
                 "jobs": [dict(self.job("g2", ngpu=1, cpus=2, vram=8.0, dur=60.0), project="pg"),
                          dict(self.job("g3", ngpu=1, cpus=2, vram=8.0, dur=60.0), project="pg")]}
        out, stuck = self.m.simulate(self.now, S, [q_cpu, q_gpu], set(), use={"pg": 10.0, "pc": 0.0})
        self.assertEqual(stuck, {})
        t0s = {e["name"]: e["t0"] for e in out}
        self.assertEqual((t0s["g2"], t0s["g3"], t0s["c2"]), (self.now, self.now, self.now + 3600))

        # 3) 对比：无待跑 GPU 时（dyn=0），纯 CPU 因静态保底核被挡仍保持 res=True（不破坏既有屏障契约）
        S_static = self.snap([self.card(0)], [self.ran("c15", [], cpu=15.0, ngpu=0)], cpu_cap=17)
        cs_st, why_st, res_st = self.m.place(self.job("c1", ngpu=0, cpus=1), S_static, self.now)
        self.assertIsNone(cs_st)
        self.assertTrue(res_st)
        self.assertIn("为 GPU 预留 2 核", why_st)

    def test_dynamic_gpu_reserve_parallel_ramp_vs_refill(self):
        # 并行清单初次爬坡（actual_n >= par_level）本轮受 PAR_STEP_S 最多加 1 行，只预留 1 路核；
        # 交接补位（actual_n < par_level）可同时补齐，预留全部可补位路数核。
        w = self.m.Worker("h_par")
        os.makedirs(w.p.dir, exist_ok=True)
        w.info = {"gpus": [{"i": 0, "uuid": "GPU-a", "name": "fake", "total": 46068.0, "free": 45000.0}],
                  "cpu_quota": 17.0, "mem": {"limit": 100.0, "anon": 5.0}}
        w.running = {
            "qg:g1": {"key": "qg:g1", "lane": "qg", "kind": "queue", "project": "pg", "name": "g1", "ngpu": 1,
                      "gpus": ["GPU-a"], "t0": self.now - 600,
                      "est": {"ram": 1.0, "vram": 8.0, "cpus": 2, "cpu_src": "提示值"}, "use": {"cores": 2.0}},
        }
        q_g_meta = {"key": "qg", "gpus": None, "par": 3}
        reqs = [
            {"key": "qg:g2", "kind": "queue", "q": q_g_meta, "project": "pg", "name": "g2", "ngpu": 1,
             "excl": None, "tag": None, "dur": 60.0, "cut": 72.0, "since": self.now, "charge": 1.0,
             "deps": [], "deps_any": [], "needs": [],
             "est": {"vram": 8.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值", "cpus": 2, "cpu_src": "提示值"}},
            {"key": "qg:g3", "kind": "queue", "q": q_g_meta, "project": "pg", "name": "g3", "ngpu": 1,
             "excl": None, "tag": None, "dur": 60.0, "cut": 72.0, "since": self.now, "charge": 1.0,
             "deps": [], "deps_any": [], "needs": [],
             "est": {"vram": 8.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值", "cpus": 2, "cpu_src": "提示值"}},
        ]
        snap = w.snapshot({}, gpus=[(0, "GPU-a", 45000.0)], gp=[])
        # 初次爬坡：par_hi 为空（par_level=1），只应预留 1 路（2.0 核）
        w.par_hi.clear()
        dyn_ramp = self.m.gpu_dyn_reserve(snap, reqs, self.now, lambda q, sp: w._gpu_probe_spec(q, sp, self.now))
        self.assertEqual(dyn_ramp, 2.0)
        # 交接补位：此前跑过 3 路（par_level=3），应预留全部 2 路（4.0 核）
        w.par_hi["qg"] = (3, self.now - 10)
        dyn_refill = self.m.gpu_dyn_reserve(snap, reqs, self.now, lambda q, sp: w._gpu_probe_spec(q, sp, self.now))
        self.assertEqual(dyn_refill, 4.0)

    def test_cpu_affinity_staggered_alloc_and_release(self):
        # 未绑 cpuset 的 Linux CFS 容器下，纯 CPU 任务按声明 cpus 错峰分配互不重叠的逻辑核，退出回收，不足时轮转补齐
        w = self.m.Worker("h0")
        os.makedirs(w.p.dir, exist_ok=True)
        root = self.d / "proj_aff"
        (root / "state").mkdir(parents=True)
        (root / "logs").mkdir()
        q = {"key": "q", "root": str(root), "jobs": "jobs/q.txt", "jobs_path": str(root / "jobs" / "q.txt"),
             "state": str(root / "state"), "logs": str(root / "logs"), "env": None, "project": "pa",
             "gpus": None, "stop": "term", "par": 4}
        w.info = {"gpus": [{"i": 0, "uuid": "GPU-a"}], "cpu_quota": 12.0, "mem": {"limit": 64.0, "anon": 4.0}}
        set_calls = []
        next_pid = [50000]

        def fake_popen(args, **kw):
            preexec = kw.get("preexec_fn")
            if preexec is not None:
                preexec()
            next_pid[0] += 1
            pr = mock.Mock()
            pr.pid = next_pid[0]
            return pr

        def fake_setaff(pid, mask):
            set_calls.append((pid, tuple(mask)))

        def mk_job(name, cpus, ngpu=0):
            return {"key": "q|" + name, "name": name, "cmd": "echo " + name, "ngpu": ngpu, "vram": 0.0, "ram": 1.0,
                    "cpus": cpus, "excl": None, "tag": None, "est": {"vram": 0.0, "ram": 1.0, "cpus": int(cpus or 0), "cpu_src": "提示值"}}

        with mock.patch.dict(os.environ, {"LABMON_OS": "linux"}), \
             mock.patch.object(self.m, "is_wsl", return_value=False), \
             mock.patch.object(self.m, "cpu_quota", return_value=12.0), \
             mock.patch.object(os, "sched_getaffinity", create=True, return_value=set(range(16))), \
             mock.patch.object(os, "sched_setaffinity", create=True, side_effect=fake_setaff), \
             mock.patch("subprocess.Popen", side_effect=fake_popen):
            self.assertIsNone(w.start(q, mk_job("c1", 4), []))
            self.assertIsNone(w.start(q, mk_job("c2", 4), []))
            self.assertIsNone(w.start(q, mk_job("c3", 2.2), []))  # ceil(2.2) == 3
            self.assertEqual(set_calls, [
                (0, (0, 1, 2, 3)),
                (0, (4, 5, 6, 7)),
                (0, (8, 9, 10)),
            ])
            self.assertEqual(w.cpu_aff["q|c1"], [0, 1, 2, 3])
            self.assertEqual(w.cpu_aff["q|c2"], [4, 5, 6, 7])
            self.assertEqual(w.cpu_aff["q|c3"], [8, 9, 10])
            # 退出回收 c1，释放 [0, 1, 2, 3]
            (root / "state" / "c1.rc").write_text("0\n")
            w.finish("q|c1")
            self.assertNotIn("q|c1", w.cpu_aff)
            # 再起 c4 声明 10 核（12 核 CFS + 1 GPU → 纯 CPU 上限 10 核）：当前空闲核 9 个全部优先挑出，剩余 1 个轮转补齐
            self.assertIsNone(w.start(q, mk_job("c4", 10), []))
            c4_mask = set(set_calls[-1][1])
            self.assertEqual(len(c4_mask), 10)
            self.assertTrue({0, 1, 2, 3, 11, 12, 13, 14, 15}.issubset(c4_mask))

    def test_cpu_affinity_respects_gpu_reserve_cap(self):
        # 16 核 CFS + 1 GPU（可见 32 核）：GPU 保底 2 核，纯 CPU 上限 14 核，gpus=0 cpus=16 绑核数应封顶为 14（与 LABMON_CPUS 一致）
        w = self.m.Worker("h0")
        os.makedirs(w.p.dir, exist_ok=True)
        w.info = {"gpus": [{"i": 0, "uuid": "GPU-a"}], "cpu_quota": 16.0}
        job16 = {"name": "c16", "ngpu": 0, "cpus": 16}
        with mock.patch.dict(os.environ, {"LABMON_OS": "linux"}), \
             mock.patch.object(self.m, "is_wsl", return_value=False), \
             mock.patch.object(self.m, "cpu_quota", return_value=16.0), \
             mock.patch.object(os, "sched_getaffinity", create=True, return_value=set(range(32))), \
             mock.patch.object(os, "sched_setaffinity", create=True):
            picked_gpu_host, _ = w._pick_cpu_affinity(job16)
            self.assertEqual(len(picked_gpu_host), 14)
            # self.info 未填 cpu_quota 时，回退使用 _cpu_affinity_pool 返回的真实 CFS quota（16 核留 1 核→15，再扣 GPU 保底 2 核→13）
            w.info = {"gpus": [{"i": 0, "uuid": "GPU-a"}]}
            picked_fallback_q, _ = w._pick_cpu_affinity(job16)
            self.assertEqual(len(picked_fallback_q), 13)
            # 无 GPU 主机（16 核 CFS，可见 32 核）：不扣 GPU 保底，cpus=16 绑 16 核，cpus=20 封顶到 16 核
            w.info = {"gpus": [], "cpu_quota": 16.0}
            picked_no_gpu, _ = w._pick_cpu_affinity(job16)
            self.assertEqual(len(picked_no_gpu), 16)
            picked_over, _ = w._pick_cpu_affinity({"name": "c20", "ngpu": 0, "cpus": 20})
            self.assertEqual(len(picked_over), 16)

    def test_cpu_affinity_skip_gpu_hold_zero_cpuset_and_non_linux(self):
        # GPU 任务、cpus=0 / 未声明 cpus、占位任务、已有 cpuset、无 CFS 配额、macOS、WSL2 均不绑核
        w = self.m.Worker("h0")
        os.makedirs(w.p.dir, exist_ok=True)
        root = self.d / "proj_aff_skip"
        (root / "state").mkdir(parents=True)
        (root / "logs").mkdir()
        q = {"key": "q", "root": str(root), "jobs": "jobs/q.txt", "jobs_path": str(root / "jobs" / "q.txt"),
             "state": str(root / "state"), "logs": str(root / "logs"), "env": None, "project": "pa",
             "gpus": None, "stop": "term", "par": 4}
        w.info = {"gpus": [{"i": 0, "uuid": "GPU-a"}], "cpu_quota": 8.0, "mem": {"limit": 64.0, "anon": 4.0}}
        seen_preexec = []
        next_pid = [51000]

        def fake_popen(args, **kw):
            seen_preexec.append(kw.get("preexec_fn"))
            next_pid[0] += 1
            pr = mock.Mock()
            pr.pid = next_pid[0]
            return pr

        def mk_job(name, cpus, ngpu=0):
            return {"key": "q|" + name, "name": name, "cmd": "echo " + name, "ngpu": ngpu, "vram": 0.0, "ram": 1.0,
                    "cpus": cpus, "excl": None, "tag": None, "est": {"vram": 0.0, "ram": 1.0, "cpus": int(cpus or 0), "cpu_src": "提示值"}}

        # Linux 未绑 cpuset 环境下，测试 GPU / cpus=0 / cpus=None / hold 跳过
        with mock.patch.dict(os.environ, {"LABMON_OS": "linux"}), \
             mock.patch.object(self.m, "is_wsl", return_value=False), \
             mock.patch.object(self.m, "cpu_quota", return_value=8.0), \
             mock.patch.object(os, "sched_getaffinity", create=True, return_value=set(range(16))), \
             mock.patch.object(os, "sched_setaffinity", create=True), \
             mock.patch("subprocess.Popen", side_effect=fake_popen):
            self.assertIsNone(w.start(q, mk_job("g1", 4, ngpu=1), [{"i": 0, "uuid": "GPU-a"}]))
            self.assertIsNone(w.start(q, mk_job("z1", 0, ngpu=0), []))
            self.assertIsNone(w.start(q, mk_job("n1", None, ngpu=0), []))
            self.assertIsNone(w.start(q, mk_job("hold_wait", 4, ngpu=0), []))
        self.assertEqual(seen_preexec, [None, None, None, None])
        self.assertEqual(w.cpu_aff, {})

        # 已有 cpuset（len(avail) <= quota）
        with mock.patch.dict(os.environ, {"LABMON_OS": "linux"}), \
             mock.patch.object(self.m, "is_wsl", return_value=False), \
             mock.patch.object(self.m, "cpu_quota", return_value=8.0), \
             mock.patch.object(os, "sched_getaffinity", create=True, return_value=set(range(8))), \
             mock.patch.object(os, "sched_setaffinity", create=True):
            self.assertEqual(w._pick_cpu_affinity(mk_job("c1", 4)), (None, None))

        # 无 CFS 配额
        with mock.patch.dict(os.environ, {"LABMON_OS": "linux"}), \
             mock.patch.object(self.m, "is_wsl", return_value=False), \
             mock.patch.object(self.m, "cpu_quota", return_value=None), \
             mock.patch.object(os, "sched_getaffinity", create=True, return_value=set(range(16))), \
             mock.patch.object(os, "sched_setaffinity", create=True):
            self.assertEqual(w._pick_cpu_affinity(mk_job("c1", 4)), (None, None))

        # macOS（darwin）
        with mock.patch.dict(os.environ, {"LABMON_OS": "darwin"}), \
             mock.patch.object(self.m, "cpu_quota", return_value=8.0), \
             mock.patch.object(os, "sched_getaffinity", create=True, return_value=set(range(16))), \
             mock.patch.object(os, "sched_setaffinity", create=True):
            self.assertEqual(w._pick_cpu_affinity(mk_job("c1", 4)), (None, None))

        # WSL2
        with mock.patch.dict(os.environ, {"LABMON_OS": "linux"}), \
             mock.patch.object(self.m, "is_wsl", return_value=True), \
             mock.patch.object(self.m, "cpu_quota", return_value=8.0), \
             mock.patch.object(os, "sched_getaffinity", create=True, return_value=set(range(16))), \
             mock.patch.object(os, "sched_setaffinity", create=True):
            self.assertEqual(w._pick_cpu_affinity(mk_job("c1", 4)), (None, None))

    def test_cpu_affinity_oserror_fallback_adopt_and_rekey(self):
        # sched_setaffinity 抛 OSError 时静默降级不阻断启动；adopt 重启接管恢复核占用；rekey 迁移键名
        w = self.m.Worker("h0")
        os.makedirs(w.p.dir, exist_ok=True)
        root = self.d / "proj_aff_fb"
        (root / "state").mkdir(parents=True)
        (root / "logs").mkdir()
        (root / "jobs").mkdir()
        (root / "jobs" / "q.txt").write_text("# labmon: par=4\nc1 | echo c1 # gpus=0 cpus=4\n")
        q = {"key": "q", "root": str(root), "jobs": "jobs/q.txt", "jobs_path": str(root / "jobs" / "q.txt"),
             "state": str(root / "state"), "logs": str(root / "logs"), "env": None, "project": "pa",
             "gpus": None, "stop": "term", "par": 4}
        w.info = {"gpus": [], "cpu_quota": 8.0, "mem": {"limit": 64.0, "anon": 4.0}}
        preexec_ran = [False]

        def fake_popen(args, **kw):
            fn = kw.get("preexec_fn")
            self.assertIsNotNone(fn)
            fn()  # 内部捕获 OSError，不应向外抛异常
            preexec_ran[0] = True
            pr = mock.Mock()
            pr.pid = 52001
            return pr

        job = {"key": "q|c1", "name": "c1", "cmd": "echo c1", "ngpu": 0, "vram": 0.0, "ram": 1.0,
               "cpus": 4, "excl": None, "tag": None, "est": {"vram": 0.0, "ram": 1.0, "cpus": 4, "cpu_src": "提示值"}}
        with mock.patch.dict(os.environ, {"LABMON_OS": "linux"}), \
             mock.patch.object(self.m, "is_wsl", return_value=False), \
             mock.patch.object(self.m, "cpu_quota", return_value=8.0), \
             mock.patch.object(os, "sched_getaffinity", create=True, return_value=set(range(16))), \
             mock.patch.object(os, "sched_setaffinity", create=True, side_effect=PermissionError("denied")), \
             mock.patch("subprocess.Popen", side_effect=fake_popen):
            self.assertIsNone(w.start(q, job, []))
        self.assertTrue(preexec_ran[0])
        self.assertEqual(w.cpu_aff["q|c1"], [0, 1, 2, 3])
        # rekey 迁移键名
        q_new = dict(q, key="q_new")
        w.rekey(q_new)
        self.assertNotIn("q|c1", w.cpu_aff)
        self.assertEqual(w.cpu_aff["q_new|c1"], [0, 1, 2, 3])

        # adopt 接管运行中的纯 CPU 任务时恢复其当前亲和度核集合，新任务自动错峰
        w2 = self.m.Worker("h0")
        w2.info = {"gpus": [], "cpu_quota": 8.0}
        def fake_getaff(pid):
            return {0, 1, 2, 3} if pid == 53001 else set(range(16))

        with mock.patch.dict(os.environ, {"LABMON_OS": "linux"}), \
             mock.patch.object(self.m, "is_wsl", return_value=False), \
             mock.patch.object(self.m, "cpu_quota", return_value=8.0), \
             mock.patch.object(os, "sched_getaffinity", create=True, side_effect=fake_getaff), \
             mock.patch.object(os, "sched_setaffinity", create=True), \
             mock.patch.object(self.m, "alive", return_value=True):
            w2.adopt(q, ("c1", 53001, time.time(), "h0"))
            self.assertEqual(w2.cpu_aff["q|c1"], [0, 1, 2, 3])
            picked, _ = w2._pick_cpu_affinity(dict(job, name="c2", cpus=4))
            self.assertEqual(picked, [4, 5, 6, 7])

    def test_cfs_cpu_cap_headroom_and_cpu_line(self):
        """#301：Linux CFS 配额留安全余量（17 核→16、20 核→18、低配 <=2 核保底 1 核），非 CFS/macOS 不变，cpu_line 自然显示。"""
        cap = self.m.cpu_cap
        # Linux CFS 配额安全留白
        self.assertEqual(cap(17.0, "cfs"), 16)
        self.assertEqual(cap(16.0, "cfs"), 15)
        self.assertEqual(cap(20.0, "cfs"), 18)
        self.assertEqual(cap(7.5, "cfs"), 6)
        # 低配容器保底 1 核不归零
        self.assertEqual((cap(2.0, "cfs"), cap(1.0, "cfs"), cap(0.5, "cfs")), (1, 1, 1))
        self.assertIsNone(cap(None, "cfs"))
        self.assertIsNone(cap(0.0, "cfs"))
        # 非 CFS（None / macOS 默认 / 配置软配额）保持向下取整不变
        self.assertEqual(cap(17.0), 17)
        self.assertEqual(cap(10.0, "macos_default"), 10)
        self.assertEqual(cap(12.0, "config"), 12)
        self.assertEqual(cap(7.5, "config"), 7)
        # host_info 读到 cgroup CFS 时标注 cpu_quota_src="cfs"；apply_cpu_quota 收紧低于 CFS 切为 "config"，高于 CFS 保持 "cfs"
        cg = self.d / "cg_cfs_301"
        (cg / "cpu").mkdir(parents=True)
        (cg / "cpu" / "cpu.cfs_quota_us").write_text("1700000\n")
        (cg / "cpu" / "cpu.cfs_period_us").write_text("100000\n")
        with mock.patch.dict(os.environ, {"LABMON_OS": "linux"}), \
             mock.patch.object(self.m, "CG", str(cg)):
            info = self.m.host_info([], str(self.d))
        self.assertEqual((info["cpu_quota"], info.get("cpu_quota_src")), (17.0, "cfs"))
        w = self.m.Worker("h0")
        info_hi = dict(info, nproc=64)
        w.apply_cpu_quota(info_hi, {"cpu_quota": 20.0})
        self.assertEqual((info_hi["cpu_quota"], info_hi.get("cpu_quota_src")), (17.0, "cfs"))
        self.assertEqual(cap(info_hi["cpu_quota"], info_hi.get("cpu_quota_src")), 16)
        info_lo = dict(info, nproc=64)
        w.apply_cpu_quota(info_lo, {"cpu_quota": 12.0})
        self.assertEqual((info_lo["cpu_quota"], info_lo.get("cpu_quota_src")), (12.0, "config"))
        self.assertEqual(cap(info_lo["cpu_quota"], info_lo.get("cpu_quota_src")), 12)
        # 回归：配置落在 CFS 留白区间 (cfs_cap, orig) 时不得反超（20 核 CFS 留白得 18，配 19 仍为 18；配 18 切 config 得 18 不双扣）
        info_20 = {"cpu_quota": 20.0, "cpu_quota_src": "cfs", "nproc": 64}
        w.apply_cpu_quota(info_20, {"cpu_quota": 19.0})
        self.assertEqual((info_20["cpu_quota"], info_20.get("cpu_quota_src")), (20.0, "cfs"))
        self.assertEqual(cap(info_20["cpu_quota"], info_20.get("cpu_quota_src")), 18)
        info_20_eq = {"cpu_quota": 20.0, "cpu_quota_src": "cfs", "nproc": 64}
        w.apply_cpu_quota(info_20_eq, {"cpu_quota": 18.0})
        self.assertEqual((info_20_eq["cpu_quota"], info_20_eq.get("cpu_quota_src")), (18.0, "config"))
        self.assertEqual(cap(info_20_eq["cpu_quota"], info_20_eq.get("cpu_quota_src")), 18)
        info_175 = {"cpu_quota": 17.5, "cpu_quota_src": "cfs", "nproc": 64}
        w.apply_cpu_quota(info_175, {"cpu_quota": 17.0})
        self.assertEqual((info_175["cpu_quota"], info_175.get("cpu_quota_src")), (17.5, "cfs"))
        self.assertEqual(cap(info_175["cpu_quota"], info_175.get("cpu_quota_src")), 16)
        # cpu_line：17 核 CFS 自然展示“配额 17 核（按 16 核记账；为 GPU 保底留 2 核，纯 CPU 上限 14 核）”
        st = {
            "info": {"cpu_quota": 17.0, "cpu_quota_src": "cfs", "nproc": 144, "gpus": [{"i": 0, "uuid": "GPU-a"}]},
            "room": {"cpu": 16.0, "cpu_cap": 16},
            "running": [],
        }
        line = self.m.cpu_line(st)
        self.assertIn("配额 17 核（按 16 核记账；为 GPU 保底留 2 核，纯 CPU 上限 14 核）", line)
        # room.cpu_cap 缺失时同样按 cpu_quota_src="cfs" 回退到 16
        st_fallback = dict(st, room={"cpu": 16.0})
        self.assertIn("配额 17 核（按 16 核记账；为 GPU 保底留 2 核，纯 CPU 上限 14 核）", self.m.cpu_line(st_fallback))

    def test_cpu_affinity_shrink_cap_and_non_shrink(self):
        """#301：触发 cpu_shrink 的纯 CPU 任务绑核封顶到 min(原绑核上限, ceil(收小记账)+1) 且不超纯 CPU 上限；未触发与 GPU 任务不变。"""
        w = self.m.Worker("h0")
        os.makedirs(w.p.dir, exist_ok=True)
        # 17 核 CFS + 1 GPU → 留白后 cap=16，GPU 保底 2 核，纯 CPU 上限 14 核
        w.info = {"gpus": [{"i": 0, "uuid": "GPU-a"}], "cpu_quota": 17.0, "cpu_quota_src": "cfs"}
        with mock.patch.dict(os.environ, {"LABMON_OS": "linux"}), \
             mock.patch.object(self.m, "is_wsl", return_value=False), \
             mock.patch.object(self.m, "cpu_quota", return_value=17.0), \
             mock.patch.object(os, "sched_getaffinity", create=True, return_value=set(range(32))), \
             mock.patch.object(os, "sched_setaffinity", create=True):
            # 1. 触发 cpu_shrink（声明 7 → 收小记账 4）：绑核封顶为 min(7, ceil(4)+1) = 5
            j_shrunk = {"name": "c_shrunk", "ngpu": 0, "cpus": 7, "est": {"cpus": 4, "cpus_set": 7}}
            picked_shrunk, _ = w._pick_cpu_affinity(j_shrunk)
            self.assertEqual(len(picked_shrunk), 5)
            # 2. 触发 cpu_shrink 但 ceil(收小)+1 超纯 CPU 上限（声明 16 → 收小 14，14+1=15 > 14）：仍封顶到纯 CPU 上限 14
            j_hi = {"name": "c_hi", "ngpu": 0, "cpus": 16, "est": {"cpus": 14, "cpus_set": 16}}
            picked_hi, _ = w._pick_cpu_affinity(j_hi)
            self.assertEqual(len(picked_hi), 14)
            # 3. 未触发 cpu_shrink（无 cpus_set）：保持原声明上限 7
            j_norm = {"name": "c_norm", "ngpu": 0, "cpus": 7, "est": {"cpus": 7, "cpu_src": "提示值"}}
            picked_norm, _ = w._pick_cpu_affinity(j_norm)
            self.assertEqual(len(picked_norm), 7)
            # 4. GPU 任务即使带有 cpu_shrink 标记，仍照旧不绑核
            j_gpu = {"name": "g_shrunk", "ngpu": 1, "cpus": 7, "est": {"cpus": 4, "cpus_set": 7}}
            self.assertEqual(w._pick_cpu_affinity(j_gpu), (None, None))


class HistResetTest(UnitBase):
    """历史峰值水印（#300）：显式过滤水印之前的资源峰值与 OOM 下限，不删 usage.jsonl，不影响 share.use 与 duration。"""

    def test_reset_filters_ram_vram_cores_and_oom_floor(self):
        t_reset = 2000.0
        hist = [
            {"project": "pa", "name": "train_s0", "tag": "heavy", "t0": 1000, "t1": 1500, "rc": "0",
             "ram_peak": 80.0, "vram_peak": 32768.0, "cores_peak": 12.0, "give": 16, "gpus": ["GPU-a"], "min": 50},
            {"project": "pa", "name": "train_s1", "tag": "heavy", "t0": 1600, "t1": 1800, "rc": "1",
             "oom": "ram", "est": {"ram": 80.0, "vram": 32.0}, "ram_peak": 84.0, "gpus": ["GPU-a"], "min": 3},
        ]
        req = {"project": "pa", "name": "train_s2", "tag": "heavy", "ram": 18.0, "vram": 8.0, "cpus": None}
        # 未设水印：旧 OOM 下限 160 GiB 与旧显存/CPU 峰值均生效
        e0 = self.m.estimate(hist, req)
        self.assertGreaterEqual(e0["ram"], 160.0)
        self.assertGreater(e0["vram"], 30.0)
        self.assertGreater(e0["cpus"], 10)
        self.assertEqual(len(self.m.cpu_hist_rows(hist, req)), 1)
        self.assertEqual(self.m.cpu_higher_peak(hist, req, 4), 12.0)

        # 设水印 t_reset=2000：旧峰值与 OOM 下限全部失效，立即回退到清单提示值
        resets = [{"project": "pa", "tag": "heavy", "name": "train", "t": t_reset}]
        e1 = self.m.estimate(hist, req, resets=resets)
        self.assertEqual((e1["ram"], e1["ram_src"]), (18.0, "提示值"))
        self.assertEqual((e1["vram"], e1["src"]), (8.0, "提示值"))
        self.assertEqual(e1["cpus"], self.m.CPU_DEFAULT)
        self.assertEqual(self.m.cpu_hist_rows(hist, req, resets=resets), [])
        self.assertIsNone(self.m.cpu_higher_peak(hist, req, 4, resets=resets))

        # 水印之后新跑完的记录（t1 >= t_reset）正常参与统计
        hist_new = hist + [
            {"project": "pa", "name": "train_s2", "tag": "heavy", "t0": 2000, "t1": 2100, "rc": "0",
             "ram_peak": 16.0, "vram_peak": 6144.0, "cores_peak": 3.0, "give": 4, "gpus": ["GPU-a"], "min": 48},
        ]
        e2 = self.m.estimate(hist_new, req, resets=resets)
        self.assertEqual(e2["ram"], round(1.1 * 16.0, 2))
        self.assertEqual(e2["vram"], round(1.1 * 6.0, 2))
        self.assertEqual(e2["cpus"], self.m.cpu_from_peak(3.0))
        self.assertEqual(len(self.m.cpu_hist_rows(hist_new, req, resets=resets)), 1)

    def test_reset_isolation_tag_name_and_combo(self):
        hist = [
            {"project": "pa", "name": "alpha_s0", "tag": "t1", "t0": 100, "t1": 200, "rc": "0", "ram_peak": 60.0, "vram_peak": 20480.0, "gpus": ["GPU-a"]},
            {"project": "pa", "name": "beta_s0", "tag": "t1", "t0": 100, "t1": 200, "rc": "0", "ram_peak": 50.0, "vram_peak": 16384.0, "gpus": ["GPU-a"]},
            {"project": "pa", "name": "alpha_s0", "tag": "t2", "t0": 100, "t1": 200, "rc": "0", "ram_peak": 40.0, "vram_peak": 12288.0, "gpus": ["GPU-a"]},
            {"project": "pb", "name": "alpha_s0", "tag": "t1", "t0": 100, "t1": 200, "rc": "0", "ram_peak": 70.0, "vram_peak": 24576.0, "gpus": ["GPU-a"]},
        ]
        # 1) 仅按 (tag, name) 组合：只清 pa 的 (t1, alpha)，不误伤 pa 的 (t1, beta)、(t2, alpha) 和 pb
        r_combo = [{"project": "pa", "tag": "t1", "name": "alpha", "t": 500.0}]
        got_combo = self.m.hist_after_reset(hist, r_combo)
        self.assertEqual([(h["project"], h["tag"], h["name"]) for h in got_combo],
                         [("pa", "t1", "beta_s0"), ("pa", "t2", "alpha_s0"), ("pb", "t1", "alpha_s0")])

        # 2) 仅按 tag：清 pa 下 tag=t1 的所有变体，不误伤 pa 的 t2 和 pb 的 t1
        r_tag = [{"project": "pa", "tag": "t1", "name": None, "t": 500.0}]
        got_tag = self.m.hist_after_reset(hist, r_tag)
        self.assertEqual([(h["project"], h["tag"], h["name"]) for h in got_tag],
                         [("pa", "t2", "alpha_s0"), ("pb", "t1", "alpha_s0")])

        # 3) 仅按 name（经 base_name 归一化）：清 pa 下 alpha_* 所有 tag，不误伤 beta 与 pb
        r_name = self.m.normalize_hist_resets([{"project": "pa", "tag": None, "name": "alpha_seed9", "t": 500.0}], now=600.0)
        self.assertEqual(r_name[0]["name"], "alpha")
        got_name = self.m.hist_after_reset(hist, r_name)
        self.assertEqual([(h["project"], h["tag"], h["name"]) for h in got_name],
                         [("pa", "t1", "beta_s0"), ("pb", "t1", "alpha_s0")])

    def test_reset_keeps_share_and_duration_and_usage_jsonl(self):
        now = time.time()
        usage_p = Path(self.w.p.usage)
        usage_p.parent.mkdir(parents=True, exist_ok=True)
        row = {"project": "pa", "name": "train_s0", "tag": "heavy", "t0": now - 3600, "t1": now - 600,
               "rc": "0", "cards": 1.0, "min": 50.0, "est_min": 50.0, "ram_peak": 80.0, "vram_peak": 32768.0, "gpus": ["GPU-a"]}
        usage_p.write_text(json.dumps(row, ensure_ascii=False) + "\n")
        self.w.reload_hist()
        share_before = self.w.share(now, self.m.POLICY)
        dur_before = self.m.duration(self.w.hist, {"project": "pa", "name": "train_s1", "tag": "heavy", "est_min": 50.0})

        # 写水印并热加载
        Path(self.m.hist_reset_path()).write_text(json.dumps({
            "rules": [{"project": "pa", "tag": "heavy", "name": "train_s99", "t": now}]
        }, ensure_ascii=False))
        self.w.reload_hist()

        # usage.jsonl 未被删除或改写；share.use 与 duration 保持一致
        self.assertEqual(len(usage_p.read_text().splitlines()), 1)
        self.assertAlmostEqual(self.w.share(now, self.m.POLICY).get("pa", 0.0), share_before.get("pa", 0.0), places=5)
        dur_after = self.m.duration(self.w.hist, {"project": "pa", "name": "train_s1", "tag": "heavy", "est_min": 50.0})
        self.assertEqual(dur_after["min"], dur_before["min"])

    def test_reload_hist_hot_reloads_and_matches_admit_forecast_fit(self):
        # 多主机共享 worker_home：旧尖峰 80 GiB 在 64 GiB 容器内存上放不下（nofit_ram），写入水印后两台 worker 与 FitHost 同步放行
        now = time.time()
        self.cards(48000.0)
        self.w.info["mem"] = {"limit": 64.0, "anon": 4.0}
        self.w.info["cpu_quota"] = 8.0
        q, = self.hosts.queues({"s": ["# labmon: par=2", "train_s1|true  # ram=18 vram=8 tag=heavy est_min=30",
                                      "train_s2|true  # ram=18 vram=8 tag=heavy est_min=30"]}, "pa")
        self.hosts.register("t", "s", "pa")
        usage_p = Path(self.w.p.usage)
        usage_p.parent.mkdir(parents=True, exist_ok=True)
        usage_p.write_text(json.dumps({
            "project": "pa", "name": "train_s0", "tag": "heavy", "t0": now - 3600, "t1": now - 100,
            "rc": "0", "ram_peak": 80.0, "vram_peak": 8192.0, "gpus": ["GPU-a"], "min": 30.0,
        }, ensure_ascii=False) + "\n")
        self.w.reload_hist()
        w2 = self.hosts.worker("o")
        qs = self.w.registry()
        self.w.queue_durs(qs)
        self.assertGreater(self.w.qest[q["key"]]["train_s1"]["ram"], 64.0)

        # 写入共享盘 hist_reset.json，验证两台 worker 热加载、prep/forecast/admit 与 FitHost 口径一致
        old_v = self.w.hist_v
        Path(self.m.hist_reset_path()).write_text(json.dumps({
            "rules": [
                {"project": "pa", "tag": "heavy", "name": "train", "t": now},
                {"project": "pa", "tag": "old", "name": None, "t": now - self.m.HIST_RESET_KEEP_S - 100},  # 超 90 天应被清理
            ]
        }, ensure_ascii=False))
        self.w.reload_hist()
        w2.reload_hist()
        self.assertGreater(self.w.hist_v, old_v)
        self.assertEqual(len(self.w.hist_resets), 1)
        self.assertEqual(len(w2.hist_resets), 1)
        self.w.queue_durs(qs)
        self.assertEqual(self.w.qest[q["key"]]["train_s1"]["ram"], 18.0)

        _, reqs = self.w.requests(qs, False)
        for r in reqs:
            self.w.prep(r, now, {})
        self.assertEqual(reqs[0]["est"]["ram"], 18.0)
        self.assertIsNone(reqs[0]["stall"])
        self.w.forecast(qs, reqs, {}, now, self.m.POLICY)
        plan_jobs = [j["name"] for ln in self.w.plan["lanes"] for j in ln["jobs"]]
        self.assertIn("train_s1", plan_jobs)
        self.assertIn("train_s2", plan_jobs)

        # FitHost 同步尊重水印
        st = {"t": now, "info": self.w.info, "room": {"gpus": {"GPU-a": 48000.0}, "ram": 60.0, "margin": 8.0, "cpu_cap": 8, "cpu": 8.0},
              "running": [], "gpu_procs": [], "limits": {}, "overrides": []}
        fh = self.m.FitHost("t", st, self.w.hist, {}, resets=self.w.hist_resets)
        _, e_fit, _ = fh.req(q, "train_s1", "true  # ram=18 vram=8 tag=heavy est_min=30", "pa")
        self.assertEqual(e_fit["ram"], 18.0)

    def test_standalone_merges_hist_shared_resets(self):
        # 独立主机合并本地 hist_reset.json 与看板下发的 hist_shared.json["resets"]
        now = time.time()
        sf = Path(self.m.HOME) / "hosts" / "ext1" / "hist_shared.json"
        sf.parent.mkdir(parents=True, exist_ok=True)
        sf.write_text(json.dumps({
            "t": round(now), "rows": [],
            "resets": [{"project": "pa", "tag": "heavy", "name": "train", "t": now - 10}],
        }, ensure_ascii=False))
        got = self.m.load_hist_resets({}, host="ext1", standalone=True, now=now)
        self.assertEqual(len(got), 1)
        self.assertEqual((got[0]["project"], got[0]["tag"], got[0]["name"]), ("pa", "heavy", "train"))


class TestAdoptOrphanStateGone(UnitBase):
    """Issue #310：队列摘除且状态目录被删后，worker 重启经 adopt_left 兜底接管存活任务且安全收尾。"""

    def _run_orphan_setup(self, cmd="sleep 30  # gpus=0 cpus=2 ram=2"):
        q, = self.hosts.queues({"s": ["j1|" + cmd]}, "pa")
        self.hosts.register("t", "s", "pa")
        self.w.tick(self.w.registry(), True)
        self.assertEqual(len(self.w.running), 1)
        j = next(iter(self.w.running.values()))
        # 摘除登记并删除状态目录（含 current）
        for f in Path(self.w.p.queues).glob("*.json"):
            f.unlink()
        shutil.rmtree(q["state"])
        self.assertFalse(os.path.exists(q["state"]))
        return q, j

    def test_adopt_left_state_gone_and_safe_finish(self):
        q, j = self._run_orphan_setup()
        pid = j["pid"]
        try:
            # 模拟 worker 重启：新 Worker 实例从 status.json 读回 prev，经 adopt_left 接管
            w2 = self.hosts.worker("t")
            w2.tick(w2.registry(), True)
            self.assertEqual(len(w2.running), 1)
            rj = next(iter(w2.running.values()))
            self.assertEqual(rj["name"], "j1")
            self.assertEqual(rj["pid"], pid)
            self.assertTrue(rj.get("state_gone"))
            # 接管时绝不重建已被删除的状态目录
            self.assertFalse(os.path.exists(q["state"]))

            # 模拟该任务绑定了 cpu_aff，验证收尾正常释放
            rk = rj["key"]
            w2.cpu_aff[rk] = [0, 1]

            # 结束进程并进入下一轮收尾
            os.killpg(pid, signal.SIGKILL)
            try:
                os.waitpid(pid, 0)
            except ChildProcessError:
                pass
            w2.tick(w2.registry(), False)

            self.assertEqual(w2.running, {})
            self.assertNotIn(rk, w2.cpu_aff)
            # 收尾时绝不重建已被删除的状态目录，也不写 .done/.failed/current
            self.assertFalse(os.path.exists(q["state"]))
            log_txt = Path(w2.p.log).read_text()
            self.assertIn("接管运行中的 j1", log_txt)
            self.assertIn("状态目录已删除", log_txt)
            evs = [json.loads(l) for l in Path(w2.p.events).read_text().splitlines() if l.strip()]
            self.assertTrue(any(e.get("kind") == "end" and e.get("name") == "j1" for e in evs))
            self.assertFalse(any(e.get("kind") == "failed" and e.get("name") == "j1" for e in evs))
            usage = [json.loads(l) for l in Path(w2.p.usage).read_text().splitlines() if l.strip()]
            self.assertTrue(any(u.get("name") == "j1" and u.get("project") == "pa" for u in usage))
        finally:
            try:
                os.killpg(pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                os.waitpid(pid, 0)
            except OSError:
                pass

    def test_adopt_left_dead_pid_without_current_not_adopted_or_interrupted(self):
        q, j = self._run_orphan_setup()
        pid = j["pid"]
        os.killpg(pid, signal.SIGKILL)
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass
        w2 = self.hosts.worker("t")
        w2.tick(w2.registry(), True)
        self.assertEqual(w2.running, {})
        self.assertFalse(os.path.exists(q["state"]))
        evs = [json.loads(l) for l in Path(w2.p.events).read_text().splitlines() if l.strip()]
        self.assertFalse(any(e.get("kind") == "interrupt" and e.get("name") == "j1" for e in evs))

    def test_adopt_left_skips_mismatched_cmdline_pid(self):
        # PID 存活但命令行不是 "labmon-job:<name>"（例如已搬走且本机 PID 被复用），不误接管
        q, j = self._run_orphan_setup()
        pid = j["pid"]
        os.killpg(pid, signal.SIGKILL)
        try:
            os.waitpid(pid, 0)
        except ChildProcessError:
            pass
        # 把 prev 里的 pid 改成当前测试进程（存活但命令行不含 labmon-job:j1）
        st = json.loads(Path(self.w.p.status).read_text())
        st["running"][0]["pid"] = os.getpid()
        Path(self.w.p.status).write_text(json.dumps(st, ensure_ascii=False))
        w2 = self.hosts.worker("t")
        w2.tick(w2.registry(), True)
        self.assertEqual(w2.running, {})
        self.assertFalse(os.path.exists(q["state"]))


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


class QueueKillTest(UnitBase):
    """受控终止运行中任务（#340）：进程组 SIGTERM→SIGKILL、身份核对防误杀、默认 .failed 与 --requeue 重排、重启接管。"""

    def _start_job(self, name, cmd, project="pa"):
        q, = self.hosts.queues({"q": [f"{name}|{cmd}   # gpus=0 est_min=5"]}, project)
        self.hosts.register("t", "q", project)
        self.w.tick(self.w.registry(), True)
        self.assertEqual(len(self.w.running), 1)
        j = next(iter(self.w.running.values()))
        return q, j

    @staticmethod
    def _reap(pid):
        try:
            os.waitpid(pid, os.WNOHANG)
        except ChildProcessError:
            pass

    def _wait_dead(self, pid, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            self._reap(pid)
            if not self.m.alive(pid, ("labmon-job:",)):
                return True
            time.sleep(0.05)
        return False

    def _cleanup_pgrp(self, pid):
        try:
            os.killpg(pid, signal.SIGKILL)
        except OSError:
            pass
        try:
            os.waitpid(pid, 0)
        except OSError:
            pass

    def test_kill_graceful_sigterm_default_failed(self):
        q, j = self._start_job("j1", "sleep 60")
        pid = j["pid"]
        try:
            Path(self.w.p.kills).write_text(json.dumps([{
                "id": "k1", "project": "pa", "name": "j1", "pid": pid, "t0": j["t0"],
                "root": q["root"], "queue": q["jobs"], "requeue": False, "by": "amy", "t": time.time(),
            }]))
            self.w.tick(self.w.registry(), False)
            self.assertTrue(self._wait_dead(pid), "SIGTERM 后进程组应在短时间内退出")
            self.w.tick(self.w.registry(), False)

            self.assertEqual(self.w.running, {})
            ff = Path(q["state"]) / "j1.failed"
            self.assertTrue(ff.exists())
            self.assertIn("人工终止", ff.read_text())
            usage = [json.loads(l) for l in Path(self.w.p.usage).read_text().splitlines() if l.strip()]
            rec = [u for u in usage if u.get("name") == "j1"][-1]
            self.assertIsNone(rec["rc"])
            self.assertIsNone(rec["oom"])
            self.assertFalse(rec["requeued"])
            evs = [json.loads(l) for l in Path(self.w.p.events).read_text().splitlines() if l.strip()]
            self.assertTrue(any(e.get("kind") == "kill" and e.get("name") == "j1" and e.get("by") == "amy" for e in evs))
            # 下一轮不会重新拉起已记 .failed 的任务
            self.w.tick(self.w.registry(), False)
            self.assertEqual(self.w.running, {})
        finally:
            self._cleanup_pgrp(pid)

    def test_kill_requeue_no_failed_and_restarts(self):
        q, j = self._start_job("j1", "sleep 60")
        pid1 = j["pid"]
        pid2 = None
        try:
            Path(self.w.p.kills).write_text(json.dumps([{
                "id": "k2", "project": "pa", "name": "j1", "pid": pid1, "t0": j["t0"],
                "root": q["root"], "queue": q["jobs"], "requeue": True, "by": "amy", "t": time.time(),
            }]))
            self.w.tick(self.w.registry(), False)
            self.assertTrue(self._wait_dead(pid1))
            self.w.tick(self.w.registry(), False)

            self.assertFalse((Path(q["state"]) / "j1.failed").exists())
            self.assertTrue(any(v.get("name") == "j1" and v.get("how") == "kill" for v in self.w.voided))
            usage = [json.loads(l) for l in Path(self.w.p.usage).read_text().splitlines() if l.strip()]
            rec = [u for u in usage if u.get("name") == "j1"][-1]
            self.assertTrue(rec["requeued"])
            self.assertIsNone(rec["oom"])
            # 因为 --requeue 未写 .failed，本轮收尾后已被重新排队放行
            self.assertEqual(len(self.w.running), 1)
            j2 = next(iter(self.w.running.values()))
            pid2 = j2["pid"]
            self.assertEqual(j2["name"], "j1")
            self.assertNotEqual(pid2, pid1)
        finally:
            self._cleanup_pgrp(pid1)
            if pid2:
                self._cleanup_pgrp(pid2)

    def test_kill_escalates_to_sigkill_whole_pgrp(self):
        child_pid_f = Path(self.d) / "child.pid"
        cmd = f'trap "" TERM; (trap "" TERM; sleep 60) & echo $! > {child_pid_f}; wait'
        q, j = self._start_job("j_stubborn", cmd)
        pid = j["pid"]
        try:
            deadline = time.time() + 5.0
            while time.time() < deadline and not child_pid_f.exists():
                time.sleep(0.05)
            self.assertTrue(child_pid_f.exists())
            cpid = int(child_pid_f.read_text().strip())

            Path(self.w.p.kills).write_text(json.dumps([{
                "id": "k3", "project": "pa", "name": "j_stubborn", "pid": pid, "t0": j["t0"],
                "root": q["root"], "queue": q["jobs"], "requeue": False, "by": "admin", "t": time.time(),
            }]))
            self.w.tick(self.w.registry(), False)
            time.sleep(0.15)
            # 忽略 SIGTERM：宽限期内进程组依然存活，且尚未发 SIGKILL
            self.assertTrue(self.w.alive_job(j) or self.w._pgrp_alive(j))
            self.assertIsNone(j["killing"]["t_kill"])

            # 模拟宽限期已过，poll_kills 异步升级发 SIGKILL
            self.w.poll_kills(j["killing"]["t_term"] + self.m.KILL_GRACE_S + 1)
            self.assertIsNotNone(j["killing"]["t_kill"])
            self.assertTrue(self._wait_dead(pid), "SIGKILL 后主进程应立即退出")
            # 子进程也应随进程组一并终止
            deadline = time.time() + 3.0
            child_alive = True
            while time.time() < deadline:
                try:
                    os.kill(cpid, 0)
                    time.sleep(0.05)
                except OSError:
                    child_alive = False
                    break
            self.assertFalse(child_alive, "进程组内的子进程也应被 SIGKILL 清理")
        finally:
            self._cleanup_pgrp(pid)

    def test_kill_mismatch_pid_t0_project_or_expired_ignored(self):
        q, j = self._start_job("j1", "sleep 60")
        pid = j["pid"]
        now = time.time()
        try:
            Path(self.w.p.kills).write_text(json.dumps([
                {"id": "m1", "project": "pb", "name": "j1", "pid": pid, "t0": j["t0"], "requeue": False, "by": "bob", "t": now},
                {"id": "m2", "project": "pa", "name": "j1", "pid": pid + 99999, "t0": j["t0"], "requeue": False, "by": "amy", "t": now},
                {"id": "m3", "project": "pa", "name": "j1", "pid": pid, "t0": j["t0"] - 100, "requeue": False, "by": "amy", "t": now},
                {"id": "m4", "project": "pa", "name": "j1", "pid": pid, "t0": j["t0"], "requeue": False, "by": "amy", "t": now - self.m.KILL_EXPIRE_S - 10},
            ]))
            self.w.tick(self.w.registry(), False)
            self.assertIn(j["key"], self.w.running)
            self.assertIsNone(j.get("killing"))
            self.assertTrue(self.w.alive_job(j))
        finally:
            self._cleanup_pgrp(pid)

    def test_kill_survives_worker_restart_adopt(self):
        q, j = self._start_job("j_adopt", 'trap "" TERM; sleep 60')
        pid = j["pid"]
        try:
            Path(self.w.p.kills).write_text(json.dumps([{
                "id": "k5", "project": "pa", "name": "j_adopt", "pid": pid, "t0": j["t0"],
                "root": q["root"], "queue": q["jobs"], "requeue": False, "by": "amy", "t": time.time(),
            }]))
            self.w.tick(self.w.registry(), False)
            self.assertIsNotNone(j.get("killing"))

            # 模拟 worker 在宽限期内重启接管
            w2 = self.hosts.worker("t")
            w2.tick(w2.registry(), True)
            self.assertEqual(len(w2.running), 1)
            j2 = next(iter(w2.running.values()))
            self.assertIsNotNone(j2.get("killing"))
            self.assertTrue(j2.get("stopping"))

            # 模拟宽限期到期，新接管的 worker 升级发 SIGKILL 并按默认记 .failed
            j2["killing"]["t_term"] -= (self.m.KILL_GRACE_S + 1)
            w2.tick(w2.registry(), False)
            self.assertTrue(self._wait_dead(pid))
            w2.tick(w2.registry(), False)
            self.assertEqual(w2.running, {})
            self.assertTrue((Path(q["state"]) / "j_adopt.failed").exists())
        finally:
            self._cleanup_pgrp(pid)


if __name__ == "__main__":
    unittest.main()

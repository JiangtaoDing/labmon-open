"""Worker 进程生命周期、登记、空队列、休眠、子包入口、受控终止与孤儿接管测试。"""
from __future__ import annotations

import io
import json
import os
import shutil
import signal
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

from fixtures import WORKER, load_worker  # noqa: E402
from helpers import WorkerBase, UnitBase  # noqa: E402
from labmon import probe as P  # noqa: E402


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


class SinceRestartTest(UnitBase):
    """#586：worker 重启接管（状态没过期）时，清单行开始等的时刻沿用上一个 worker 记的，屏障与防饿死门槛不因每次部署重启从头计时；
    被临时指令、依赖挡着的照旧从解除时起算；状态过期了从头计时。"""

    def test_since_survives_restart(self):
        qa, qb, qc = self.hosts.queues({"a": ["big|true   # gpus=0"], "b": ["held_one|true   # gpus=0"], "c": ["fresh_one|true   # gpus=0"]}, "pa")
        for n in ("a", "b", "c"):
            self.hosts.register("t", n, "pa")
        now = self.hosts.now()
        wt = lambda q, name, since, **kw: dict({"kind": "queue", "root": q["root"], "queue": q["jobs"], "project": "pa", "name": name, "why": "等",
                                                "since": since, "held": None, "dep": None}, **kw)
        waiting = [wt(qa, "big", now - 5 * 3600), wt(qb, "held_one", now - 5 * 3600, held="pause"), wt(qc, "other_name", now - 5 * 3600)]

        def since_after_restart(age):
            self.hosts.status("t", age=age, waiting=waiting)
            w = self.hosts.worker("t")
            return {r["name"]: now - r["since"] for r in (w.prep(r, now, {}) for r in w.requests(w.registry(), False)[1])}
        got = since_after_restart(0)
        self.assertAlmostEqual(got["big"], 5 * 3600, delta=1)             # 沿用
        self.assertAlmostEqual(got["held_one"], 0, delta=1)               # 上一个 worker 那里被挡着：从现在起算
        self.assertAlmostEqual(got["fresh_one"], 0, delta=1)              # 上一个 worker 没见过这一行
        got = since_after_restart(self.m.STATUS_STALE_S + 60)
        self.assertAlmostEqual(got["big"], 0, delta=1)                    # 停久了：从头计时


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
        envf = Path(q["jobs_path"]).with_suffix(".env")  # noqa: F841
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

        def flaky_read(p, default=None, strict=False):
            if fail_once[0] and str(p) == str(q["jobs_path"]):
                fail_once[0] = False
                return default
            return real_read(p, default, strict)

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
        with mock.patch.object(self.m.common, "read", side_effect=lambda p, default=None, strict=False: default if str(p) == str(qa["jobs_path"]) else real_read(p, default, strict)):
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
        with mock.patch.object(self.m.common, "read", side_effect=lambda p, default=None, strict=False: default if str(p) == str(qp["jobs_path"]) else real_read(p, default, strict)):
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


class TickSlowLogTest(UnitBase):
    """#599：一轮 tick 超过 TICK_SLOW_S 时在 worker.log 记一行各阶段耗时（慢在哪一段），不慢不记。"""

    def test_slow_tick_logs_phases(self):
        log = Path(self.w.p.log)
        self.w.tick(self.w.registry(), True)
        self.assertNotIn("这一轮用了", log.read_text() if log.exists() else "")
        real = self.w.forecast

        def slow_forecast(*a, **kw):
            time.sleep(0.6)
            return real(*a, **kw)

        with mock.patch.object(self.m.common, "TICK_SLOW_S", 0.5), mock.patch.object(self.w, "forecast", side_effect=slow_forecast):
            self.w.tick(self.w.registry(), False)
        line = [ln for ln in log.read_text().splitlines() if "这一轮用了" in ln]
        self.assertEqual(len(line), 1, log.read_text())
        self.assertIn("推演 1 秒", line[0])            # 0.6 秒按整秒写；不到 0.5 秒的阶段不列
        self.assertNotIn("写状态", line[0])

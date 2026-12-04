"""labmon worker 测试共用基类（WorkerBase、UnitBase）与路径引导。"""
from __future__ import annotations

import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent, _HERE.parent.parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from fixtures import WORKER, Hosts, gate, release, worker_env  # noqa: E402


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
        # 停在闸门上的任务（worker 的孙进程，worker 退出后照跑）先放走，再删目录：它们退出时收尾会往状态目录写 .rc，
        # 和删目录撞上就报 “Directory not empty”（#185 同一类，CI 上 test_exclusive_gpu_takes_free_card 撞到过）。删不掉就等它写完再删
        shutil.rmtree(self.d / "gates", ignore_errors=True)
        for i in range(50):
            try:
                self.tmp.cleanup()
                break
            except OSError:
                if i == 49:
                    raise
                time.sleep(0.1)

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

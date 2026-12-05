"""登记搬家与 worker 慢时的车道判定（#614）：池内整条清单搬家、池里待放落机、pool-mode 整条↔共享切换的那几轮，
以及 worker 单轮慢（状态过期、进程在，#599）时，在线主机上的车道不误报 lock_dead、不被当成 worker rm 收起。

走真实上游：tests/fixtures.Hosts 的共享 HOME（各台 hosts/<主机>/ 下的状态与登记）、真 pool-mode 搬登记、
真 overview.collect（本机 fetch：读状态、登记文件与 worker.pid，_host_entry、_regs）写全局快照，再由真 collect.collect（本机探针）出项目快照。

    python -m unittest tests.test_pool_flux -v
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import Hosts, dead_pid, fake_status  # noqa: E402
from labmon import collect as C  # noqa: E402
from labmon import lease as LS  # noqa: E402
from labmon import overview as OV  # noqa: E402
from labmon import pool as P  # noqa: E402
from labmon.config import load  # noqa: E402
from labmon.state import load_json  # noqa: E402


class PoolFluxTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name).resolve()
        self.env = mock.patch.dict(os.environ, {"LABMON_HOSTS": str(self.d / "hosts.toml"), "LABMON_STATE": str(self.d / "state")})
        self.env.start()
        self.H = Hosts(self.d)
        home = self.H.home
        (self.d / "hosts.toml").write_text("".join(f"""
[[hosts]]
id = "{h}"
worker_home = "{home}"
data_root = "{self.d}"
shared = ["{self.d}"]
share_host = true
""" for h in ("h1", "h2")) + """
[pools.xp]
label = "池"
hosts = ["h1", "h2"]
members = ["alice"]
""")
        (self.d / "monitor.toml").write_text(f'id = "p1"\nout_dir = "{self.d / "out"}"\n')
        self.procs: list = []
        self.root = self.d / "la"
        (self.root / "jobs").mkdir(parents=True)
        (self.root / "jobs" / "q.txt").write_text("j1|echo 1\nj2|echo 2\n")
        (self.root / "jobs" / "q.env").write_text("QUEUE_STATE=state\nQUEUE_LOGS=logs\n")
        for sub in ("state", "logs"):
            (self.root / sub).mkdir()
        (self.root / "state" / "queue.log").write_text("")
        self.foreign = dead_pid()
        (self.root / "state" / "lock").write_text(str(self.foreign))   # 锁里是别的容器写的 PID：在这台查不到
        self.reg = {"root": str(self.root), "jobs": "jobs/q.txt", "project": "p1"}
        self.key = C.list_path(str(self.root), "jobs/q.txt")

    def tearDown(self):
        for p in self.procs:
            p.kill()
            p.wait()
        self.env.stop()
        self.tmp.cleanup()

    def regdir(self, host: str, sub: str = "queues") -> Path:
        d = self.H.home / "hosts" / host / sub
        d.mkdir(parents=True, exist_ok=True)
        return d

    def status(self, host: str, queues: list, age: float = 0, **kw) -> None:
        """这台 worker 的状态（别的主机与看板眼里的它）：queues 是它载入的整条登记；age 秒前写的。"""
        f = self.H.home / "hosts" / host / "status.json"
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(json.dumps(fake_status(t=time.time() - age, host=host, queues=queues, **kw)))

    def alive(self, host: str) -> None:
        """这台的 worker 进程在（worker.pid 指着一个命令行含 labmon_worker 的进程）：状态过期时工作台判「worker 慢」而不是不在。"""
        p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", "labmon_worker"])
        self.procs.append(p)
        (self.H.home / "hosts" / host / "worker.pid").write_text(str(p.pid))

    def glob(self) -> dict:
        """工作台一轮（真 overview.collect，本机 fetch）：池的落机、模式对账打桩成不动。"""
        with mock.patch.object(LS, "decide", return_value="primary"), mock.patch.object(LS, "primary", return_value=True), \
                mock.patch.object(P, "_default_move", side_effect=AssertionError("这里不让池自己搬")), \
                mock.patch.object(P, "_default_mode", return_value={"moved": [], "skipped": []}), \
                mock.patch.object(P, "_default_fit", return_value=None):
            return OV.collect(use_ssh=False)

    def proj(self) -> dict:
        return C.collect(load(self.d / "monitor.toml"), self.d / "out", use_ssh=False, write_html=False)

    def lane(self, snap: dict) -> dict:
        (ln,) = snap["lanes"]
        return ln

    def no_lock_dead(self, snap: dict) -> None:
        self.assertFalse([a["key"] for a in snap["alerts"] if a["key"].startswith("lock_dead:")])

    def pool_mode(self, mode: str) -> dict:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(self.H.m.main(["pool-mode", mode, "--host", "pool:xp"]), 0)
        return json.loads(out.getvalue().strip().splitlines()[-1])

    def test_slow_worker_is_not_lock_dead(self):
        """worker 单轮慢（状态过期 >STALE_S、进程在，#598 那天约 290 秒一轮）：登记在这台、锁里是别的容器的 PID，算 worker 在管，不报 lock_dead；
        进程真不在（状态过期、worker.pid 指着的进程没了）照报。"""
        reg = dict(self.reg, pool="xp")
        (self.regdir("h2") / "la.json").write_text(json.dumps(reg))
        self.status("h1", [])
        self.status("h2", [reg], age=C.STALE_S + 220)
        self.alive("h2")
        g = self.glob()
        self.assertEqual({e["id"]: (e["worker_up"], e["worker_slow"]) for e in g["hosts"]}, {"h1": (True, False), "h2": (False, True)})
        snap = self.proj()
        ln = self.lane(snap)
        self.assertEqual((ln["host"], ln["alive"], ln["managed"]), ("h2", False, True))
        self.no_lock_dead(snap)
        # worker 真不在：照报，key 带锁里的 PID
        (self.H.home / "hosts" / "h2" / "worker.pid").unlink()
        g = self.glob()
        self.assertEqual({e["id"]: (e["worker_up"], e["worker_slow"]) for e in g["hosts"]}["h2"], (False, False))
        snap = self.proj()
        self.assertFalse(self.lane(snap)["managed"])
        self.assertIn(f"lock_dead:la/jobs/q.txt:{self.foreign}", [a["key"] for a in snap["alerts"]])

    def test_whole_list_moves_inside_pool(self):
        """整条清单池内搬家 h1 → h2：h1 已重读、h2 的状态还没跟上的那一轮，登记在 regs 里哪儿都没有。
        车道留在 h1（不当 worker rm 收起、不从 reg_lanes.json 淘汰），h1 的 worker 在就算在管，不报 lock_dead；h2 跟上后车道跟过去。"""
        reg = dict(self.reg, pool="xp")
        f = self.regdir("h1") / "la.json"
        f.write_text(json.dumps(reg))
        self.regdir("h2")
        self.status("h1", [reg])
        self.status("h2", [])
        self.glob()
        self.assertEqual(self.lane(self.proj())["host"], "h1")
        f.rename(self.H.home / "hosts" / "h2" / "queues" / "la.json")      # 池撤离 / 窃取（reg_move → worker add --pool）
        self.status("h1", [])
        g = self.glob()
        self.assertFalse(any(q["jobs"] == "jobs/q.txt" for x in g["regs"] for q in x.get("queues") or []))
        snap = self.proj()
        ln = self.lane(snap)
        self.assertEqual((ln["host"], ln["managed"], ln["unfinished"]), ("h1", True, 2))
        self.no_lock_dead(snap)
        self.assertIsNone(snap.get("no_work_since"))
        self.assertIn(self.key, load_json(self.d / "out" / ".labmon" / "reg_lanes.json", {}))
        self.status("h2", [reg])
        self.glob()
        snap = self.proj()
        self.assertEqual((self.lane(snap)["host"], self.lane(snap)["managed"]), ("h2", True))
        self.no_lock_dead(snap)

    def test_pool_pending_lands_on_slow_worker(self):
        """池里待放的落到 h2，而 h2 的 worker 慢（状态比 REG_GONE_S 还旧，进程在）：落机后好几轮 regs 里都没有它。
        车道留在池那一格等着（同一 worker_home 有 worker 慢的主机，登记看不全），不收起、不报 lock_dead；h2 跟上后车道到 h2。"""
        pd = self.regdir("pool:xp")
        (pd / "la.json").write_text(json.dumps(self.reg))
        self.regdir("h2")
        self.status("h1", [])
        self.status("h2", [], age=C.REG_GONE_S + 60)
        self.alive("h2")
        self.glob()
        self.assertEqual(self.lane(self.proj())["host"], "pool:xp")
        (pd / "la.json").rename(self.H.home / "hosts" / "h2" / "queues" / "la.json")
        self.glob()
        mem = load_json(self.d / "out" / ".labmon" / "reg_lanes.json", {})
        mem[self.key]["seen"] -= C.REG_GONE_S + 1                          # 已经好几轮没见到它
        (self.d / "out" / ".labmon" / "reg_lanes.json").write_text(json.dumps(mem))
        snap = self.proj()
        ln = self.lane(snap)
        self.assertEqual((ln["host"], ln["managed"], ln["unfinished"]), ("pool:xp", True, 2))
        self.no_lock_dead(snap)
        self.status("h2", [dict(self.reg, pool="xp")])
        self.glob()
        snap = self.proj()
        self.assertEqual((self.lane(snap)["host"], self.lane(snap)["managed"]), ("h2", True))
        self.no_lock_dead(snap)

    def test_pool_mode_whole_to_shared_and_back(self):
        """pool-mode 整条 → 共享（真 pool-mode 搬登记）：全局快照还按 h2 上一轮状态把车道放在 h2、h2 新状态已不列它的那一轮，
        h2 的 worker 在就算在管；刚转成共享、各台还没列进 shared_lists（或都慢）时，池里有消费这个池的 worker 就算有人接，不报 lock_dead。
        再切回整条：共享登记回池里待放，车道在池里等着。"""
        reg = dict(self.reg, pool="xp")
        (self.regdir("h2") / "la.json").write_text(json.dumps(reg))
        cap = {"caps": [P.SHARED_CAP], "shared_pools": ["xp"]}
        self.status("h1", [], **cap)
        self.status("h2", [reg], **cap)
        self.glob()                                                          # 看板这一轮：h2 还列着
        self.assertEqual([m["jobs"] for m in self.pool_mode("shared")["moved"]], ["jobs/q.txt"])
        self.status("h2", [], **cap)                                         # 之后 h2 重读：整条登记没了，共享清单还没载入
        snap = self.proj()
        ln = self.lane(snap)
        self.assertEqual((ln["host"], ln["managed"]), ("h2", True))
        self.no_lock_dead(snap)
        self.glob()                                                          # 下一轮：登记在池的 shared 下
        snap = self.proj()
        ln = self.lane(snap)
        self.assertEqual((ln["host"], ln.get("shared"), ln["managed"]), ("pool:xp", "xp", True))
        self.no_lock_dead(snap)
        for h in ("h1", "h2"):                                               # 两台都慢：状态过期、进程在
            self.status(h, [], age=C.STALE_S + 100, **cap)
            self.alive(h)
        self.glob()
        snap = self.proj()
        self.assertTrue(self.lane(snap)["managed"])
        self.no_lock_dead(snap)
        for h in ("h1", "h2"):                                               # 都真不在：照报
            (self.H.home / "hosts" / h / "worker.pid").unlink()
        self.glob()
        snap = self.proj()
        self.assertFalse(self.lane(snap)["managed"])
        self.assertIn(f"lock_dead:la/jobs/q.txt:{self.foreign}", [a["key"] for a in snap["alerts"]])
        # 切回整条：回到池里待放
        for h in ("h1", "h2"):
            self.status(h, [], **cap)
        self.assertEqual([m["jobs"] for m in self.pool_mode("whole")["moved"]], ["jobs/q.txt"])
        self.glob()
        snap = self.proj()
        ln = self.lane(snap)
        self.assertEqual((ln["host"], ln.get("shared"), ln["managed"]), ("pool:xp", None, True))
        self.no_lock_dead(snap)

    def test_removed_registration_folds_after_grace(self):
        """真 worker rm：登记不见不满 REG_GONE_S 车道照留（这台 worker 在，不报 lock_dead）；满了还不见就照 #463 收起并淘汰。"""
        reg = dict(self.reg, pool="xp")
        f = self.regdir("h1") / "la.json"
        f.write_text(json.dumps(reg))
        self.status("h1", [reg])
        self.status("h2", [])
        self.glob()
        self.proj()
        f.unlink()
        self.status("h1", [])
        self.glob()
        snap = self.proj()
        self.assertEqual((self.lane(snap)["host"], self.lane(snap)["managed"]), ("h1", True))
        self.no_lock_dead(snap)
        mf = self.d / "out" / ".labmon" / "reg_lanes.json"
        mem = load_json(mf, {})
        mem[self.key]["seen"] -= C.REG_GONE_S + 1
        mf.write_text(json.dumps(mem))
        snap = self.proj()
        self.assertEqual(snap["lanes"], [])
        self.no_lock_dead(snap)
        self.assertNotIn(self.key, load_json(mf, {}))


if __name__ == "__main__":
    unittest.main()

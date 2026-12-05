"""调 par 提示（#671 PR3）：清单的并行窗口占满（本机在跑的加别处认领着的 = par）、还有行没开跑，领它的台此刻还能再放行时，
worker 在推演的车道上写 more（forecast.par_hints：本机清单由所在那台出，共享清单由积压推演机合各台报的 shared_lists.more），
看板出 par:<项目>:<车道>:<现在的 par> 只给实验会话（collect._par_hint）。取代以前的同机多开车道、吃不满（room）与时长不明（est）三类挪法提示。
都走真 tick（真放行、真推演），看板那一步吃 worker 写出的真状态。"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest import mock

_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent, _HERE.parent.parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from fixtures import usage_row  # noqa: E402
from helpers import UnitBase  # noqa: E402
from labmon import collect as CL  # noqa: E402


def gpus(n, mb=40000):
    return ",".join("GPU-%s:%d:%d" % ("abcdefgh"[i], mb, mb) for i in range(n))


class LocalParHintTest(UnitBase):
    """本机清单：窗口占满、还有空卡（或卡上还放得下、近 10 分钟没有新开跑的行、没吃满）时出提示。"""

    def setUp(self):
        super().setUp()
        self.env = mock.patch.dict(os.environ, LABMON_GPU_APPS="")
        self.env.start()
        self.addCleanup(self.env.stop)

    def lst(self, par, n=8, extra=""):
        q, = self.hosts.queues({"pa": ["# labmon: par=%d" % par] + ["a%d|sleep 30000   # vram=10 est_min=60%s" % (i, extra) for i in range(n)]})
        os.makedirs(q["state"], exist_ok=True)
        self.hosts.register("t", "pa")
        return q

    def tick(self, until=None):
        """一轮真 tick；until 给了就隔 PAR_STEP_S 再 tick，直到在跑的有这么多行（并行清单往上加行两次至少隔 PAR_STEP_S）。"""
        for _ in range(until or 1):
            self.w.peer_t = 0
            self.w.plan_key = None
            self.w.tick(self.w.registry(), True)
            st = json.loads(Path(self.w.p.status).read_text())
            if until is None or len(st["running"]) >= until:
                return st
            self.hosts.advance(self.m.PAR_STEP_S + 1)
        return st

    @staticmethod
    def more(st):
        return [ln["more"] for ln in st["plan"]["lanes"] if ln.get("more")]

    def test_spare_cards_hint_and_gain(self):
        # 4 张空卡、par=2：放了两行后窗口占满，另两张卡空着：当轮就出提示，调到 4，还没开跑的 6 行按推演提前跑完。
        # 行只有提示值（没有实测）：同 fit 只算空卡，有行在跑的卡不算（每行 10 GiB、40 GiB 的卡按显存放得下好几行）
        os.environ["LABMON_GPUS"] = gpus(4)
        q = self.lst(2)
        st = self.tick(until=2)
        self.assertEqual(len(st["running"]), 2)
        h, = self.more(st)
        self.assertEqual((h["par"], h["n"], h["left"], h["hosts"]), (2, 4, 6, {"t": 2}))
        self.assertGreaterEqual(h["from"] - h["to"], self.m.PAR_GAIN_MIN_S)
        # 看板：吃 worker 写的真状态，出 par:<项目>:<车道>:<现在的 par> 只给实验会话，命令照抄得出
        alerts = []
        work = {"wst": {"t": {"worker_up": True, "status": st}}, "hcfg": {"t": {"label": "T 机"}}}
        CL._par_hint({"id": "q1", "host": "t", "jobs": "jobs/q.txt"}, {"root": q["root"], "queue": "jobs/q.txt"}, {"id": "pa"}, work, alerts, "T 机 q")
        a, = alerts
        self.assertEqual((a["key"], a["to"]), ("par:pa:q1:2", "agent"))
        self.assertIn("此刻还能再放：T 机 2 行", a["msg"])
        self.assertIn("labmon queue par t jobs/q.txt 4 --project pa --root %s" % q["root"], a["msg"])
        self.assertIn("调到 4 后约", a["msg"])
        self.assertIn("真放行照样过加行门槛", a["msg"])
        self.assertNotIn("共享清单的积压推演", a["msg"])
        # 不是这条清单的、worker 不在的不出
        alerts = []
        CL._par_hint({"id": "q1", "host": "t", "jobs": "jobs/other.txt"}, {"root": q["root"], "queue": "jobs/other.txt"}, {"id": "pa"}, work, alerts, "x")
        work["wst"]["t"]["worker_up"] = False
        CL._par_hint({"id": "q1", "host": "t", "jobs": "jobs/q.txt"}, {"root": q["root"], "queue": "jobs/q.txt"}, {"id": "pa"}, work, alerts, "x")
        self.assertEqual(alerts, [])

    def test_source_is_own_host_and_project(self):
        # 看板只读这条清单所在那台、本项目的车道：别的主机上同路径的清单（独立主机目录相同）、别的项目的提示不套到这条上
        os.environ["LABMON_GPUS"] = gpus(4)
        q = self.lst(2)
        st = self.tick(until=2)
        self.assertTrue(self.more(st))
        ql, ln = {"id": "q1", "host": "t", "jobs": "jobs/q.txt"}, {"root": q["root"], "queue": "jobs/q.txt"}
        alerts = []
        work = {"wst": {"o": {"worker_up": True, "status": st}, "t": {"worker_up": True, "status": {"plan": {"lanes": []}}}}, "hcfg": {}}
        CL._par_hint(ql, ln, {"id": "pa"}, work, alerts, "x")                       # 只有 o 有提示：不给 t 的清单出
        work = {"wst": {"t": {"worker_up": True, "status": st}}, "hcfg": {}}
        CL._par_hint(ql, ln, {"id": "pb"}, work, alerts, "x")                       # 车道是 pa 的：不给 pb 出
        self.assertEqual(alerts, [])

    def test_hint_rows_isolated_both_ways(self):
        # 只有提示值的行同 fit 开车道双向隔离：它只放空卡，之后有实测的行也不与它同卡（不然两行按提示值叠在一张卡上，真跑起来可能爆显存）。
        # 两张卡、par=1：r0 刚在一张卡上开跑（爬坡中，不算余量），剩下没实测的 a1 与有实测的 b1：只能再放 a1 一行
        os.environ["LABMON_GPUS"] = gpus(2)
        now = self.hosts.now()
        self.hosts.usage("t", [usage_row("b_old", "pa", now - 9000, now - 1800, tag="bt", ram_peak=1.0, vram_peak=9000.0, gpus=["GPU-a"])])
        self.w.reload_hist()
        q, = self.hosts.queues({"pa": ["# labmon: par=1", "r0|sleep 30000   # vram=10 est_min=60 tag=bt",
                                       "a1|sleep 30000   # vram=10 est_min=60", "b1|sleep 30000   # vram=10 est_min=60 tag=bt"]})
        os.makedirs(q["state"], exist_ok=True)
        self.hosts.register("t", "pa")
        st = self.tick()
        self.assertEqual([j["name"] for j in st["running"]], ["r0"])
        h, = self.more(st)
        self.assertEqual((h["n"], h["hosts"]), (2, {"t": 1}))

    def test_hint_rows_skip_foreign_gpu_procs(self):
        # 只有提示值的行只放空卡：卡上有 labmon 之外的 GPU 进程（sample 认过归属的 gp）也不算空，同 fit（它读状态的 gpu_procs）
        os.environ["LABMON_GPUS"] = "GPU-a:40000:40000,GPU-b:40000:30000"
        os.environ["LABMON_GPU_APPS"] = "9999:10000:GPU-b"
        self.lst(1, n=4)
        st = self.tick()
        self.assertEqual(len(st["running"]), 1)
        self.assertIn("GPU-b", {g["uuid"] for g in st["gpu_procs"] if g.get("owner") != "keepalive"})
        self.assertEqual(self.more(st), [])

    def test_gang_holds_kept(self):
        # 成组成员留着的资源照真放行扣（place 的 gholds）：另一张卡被别的组留了 35 GB，有实测的行放不上，不算余量
        os.environ["LABMON_GPUS"] = gpus(2)
        now = self.hosts.now()
        self.hosts.usage("t", [usage_row("b_old", "pa", now - 9000, now - 1800, tag="bt", ram_peak=1.0, vram_peak=9000.0, gpus=["GPU-a"])])
        self.w.reload_hist()
        self.lst(1, n=4, extra=" tag=bt")
        calls, orig = [], self.w.par_more
        self.w.par_more = lambda *a: (calls.append(a), orig(*a))[1]
        st = self.tick()
        self.assertEqual(len(st["running"]), 1)
        full, S0, t, spare, hot = calls[-1]
        k, = full
        self.assertGreater(orig(full, S0, t, spare, hot)[k], 0)
        ub = next(g["uuid"] for g in self.w.info["gpus"] if g["uuid"] not in S0["jobs"][0]["gpus"])
        job = dict(S0["jobs"][0], key="gx", name="g1", project="pz", gpus=[ub], vram={ub: 35000})
        S1 = dict(S0, gholds={"gx": {"key": "gx", "gang": ("pz", "g"), "name": "g1", "until": t + 60, "seen": t, "t": t, "job": job}})
        self.assertEqual(orig(full, S1, t, spare, hot)[k], 0)
        self.assertIn("gx", S1["gholds"])                                          # 判断用副本，不改快照里留着的

    def test_no_spare_no_hint(self):
        # 卡都占着（par 与卡数一样、行只有提示值）：没有空卡，不出
        os.environ["LABMON_GPUS"] = gpus(2)
        self.lst(2)
        st = self.tick(until=2)
        self.assertEqual(len(st["running"]), 2)
        self.assertEqual(self.more(st), [])

    def test_small_gain_no_hint(self):
        # 只剩一行没开跑（每行 10 分钟）：调了 par 也早不到 PAR_GAIN_MIN_S，不叫醒会话改清单
        os.environ["LABMON_GPUS"] = gpus(3)
        q, = self.hosts.queues({"pa": ["# labmon: par=2"] + ["a%d|sleep 30000   # vram=10 est_min=10" % i for i in range(3)]})
        os.makedirs(q["state"], exist_ok=True)
        self.hosts.register("t", "pa")
        st = self.tick(until=2)
        self.assertEqual(len(st["running"]), 2)
        self.assertEqual(self.more(st), [])

    def test_ramp_grace_and_full_cards(self):
        # 问题 4（#580 漏掉的同机提 par）：一张 40 GiB 的卡、行有实测（每行约 9 GiB，同卡放得下几行），par=1 放了一行。
        # 刚开跑的行还在爬坡，近 10 分钟的利用率反映不出它：这张卡不算余量，不出提示；过了 10 分钟、利用率没吃满才出
        os.environ["LABMON_GPUS"] = gpus(1)
        now = self.hosts.now()
        self.hosts.usage("t", [usage_row("b_old", "pa", now - 9000, now - 1800, tag="bt", ram_peak=1.0, vram_peak=9000.0, gpus=["GPU-a"])])
        self.w.reload_hist()
        self.lst(1, n=6, extra=" tag=bt")
        st = self.tick()
        self.assertEqual(len(st["running"]), 1)
        self.assertEqual(self.more(st), [])
        self.hosts.advance(self.m.UTIL_WIN_S + 60)
        h, = self.more(self.tick())
        self.assertEqual((h["par"], h["hosts"]["t"] >= 1, h["n"]), (1, True, 1 + h["hosts"]["t"]))
        # 卡近 10 分钟吃满了（≥ UTIL_FULL）：不再算余量，提示消失（以前 room 按 30 分钟平均，提 par 后几分钟已吃满还报）
        os.environ["LABMON_GPUS"] = "GPU-a:40000:40000:95"               # 之后每轮采到 95%：近 10 分钟够 3 个样本（推演在采样之后）就算吃满
        self.w.uwin = {}                                                  # 窗口里只剩这几轮的（假时钟推进了，采样时刻与墙上时钟对不齐，直接清掉旧样本）
        for _ in range(4):
            st = self.tick()
        self.assertEqual(self.more(st), [])


class SharedParHintTest(UnitBase):
    """共享清单：各消费者把本机此刻还能再放几行报进 shared_lists 的 more，积压推演机合起来出提示（hosts 写各台），
    早多少按换了 par 的积压推演（backlog_sched）比；看板的句子写明积压推演不建模的约束。"""

    def test_fc_merges_consumers(self):
        env = mock.patch.dict(os.environ, LABMON_GPUS=gpus(1, 81920), LABMON_GPU_APPS="")
        env.start()
        self.addCleanup(env.stop)
        ws = [self.w, self.hosts.worker("o")]
        for w in ws:
            Path(w.p.sched).write_text(json.dumps({"pool": "a100", "claim": [{"pool": "a100", "projects": None}]}))
        sd = self.hosts.home / "hosts" / "pool:a100" / "shared"
        sd.mkdir(parents=True, exist_ok=True)
        q, = self.hosts.queues({"s": ["# labmon: par=1"] + ["s%d|sleep 30000   # vram=20 est_min=60" % i for i in range(6)]}, "pa")
        (sd / (self.m.qslug(q["root"], "jobs/q.txt") + ".json")).write_text(json.dumps({"root": q["root"], "jobs": "jobs/q.txt", "project": "pa"}))
        os.makedirs(q["state"], exist_ok=True)
        sts = {}
        for _ in range(3):                          # 认领一行（窗口占满）、互相读到对方报的 take、more 与积压推演机
            for w in ws:
                w.peer_t = 0
                w.plan_key = None
                w.tick(w.registry(), True)
                sts[w.host] = json.loads(Path(w.p.status).read_text())
        self.assertEqual(sum(len(st["running"]) for st in sts.values()), 1)
        idle = next(h for h, st in sts.items() if not st["running"])
        sl = {h: st["shared_lists"][0] for h, st in sts.items()}
        self.assertEqual(sl[idle].get("more"), 1)                                   # 空着的那台报还能放一行
        fc, = [h for h in sl if sl[h]["fc"]]
        h, = [ln["more"] for ln in sts[fc]["plan"]["lanes"] if ln.get("more")]      # 只有积压推演机出
        self.assertEqual((h["par"], h["n"], h["hosts"].get(idle)), (1, 2, 1))
        self.assertTrue(all(not ln.get("more") for x, st in sts.items() if x != fc for ln in st["plan"]["lanes"]))
        # 看板：哪台都读得到（只找带 more 的那条车道），句子写明是估计、不建模的约束
        alerts = []
        work = {"wst": {x: {"worker_up": True, "status": st} for x, st in sts.items()}, "hcfg": {"t": {"label": "T"}, "o": {"label": "O"}}}
        CL._par_hint({"id": "q1", "host": "pool:a100", "jobs": "jobs/q.txt", "reg_shared": "a100"}, {"root": q["root"], "queue": "jobs/q.txt"},
                     {"id": "pa"}, work, alerts, "池 q")
        a, = alerts
        self.assertEqual(a["key"], "par:pa:q1:1")
        self.assertIn("labmon queue par pool:a100 jobs/q.txt 2 --project pa", a["msg"])
        self.assertIn("积压推演不建模", a["msg"])
        # 只认这个池、本项目的积压推演机：别的台（不是推演机）读到的同一条车道不算
        alerts = []
        z = json.loads(json.dumps(sts[fc]))
        for x in z["shared_lists"]:
            x["fc"] = False
        work = {"wst": {"z": {"worker_up": True, "status": z}}, "hcfg": {}}
        CL._par_hint({"id": "q1", "host": "pool:a100", "jobs": "jobs/q.txt", "reg_shared": "a100"}, {"root": q["root"], "queue": "jobs/q.txt"},
                     {"id": "pa"}, work, alerts, "池 q")
        work = {"wst": {fc: {"worker_up": True, "status": sts[fc]}}, "hcfg": {}}
        CL._par_hint({"id": "q1", "host": "pool:b", "jobs": "jobs/q.txt", "reg_shared": "b"}, {"root": q["root"], "queue": "jobs/q.txt"},
                     {"id": "pa"}, work, alerts, "池 q")
        self.assertEqual(alerts, [])

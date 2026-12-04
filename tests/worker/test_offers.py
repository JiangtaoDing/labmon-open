"""跨主机状态协同（CrossHost）、可接任务（offers）与空余建议（RoomSuggest）测试。"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import time
import unittest
from unittest import mock
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent, _HERE.parent.parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from fixtures import usage_row  # noqa: E402
from helpers import UnitBase  # noqa: E402
from labmon import rebalance as RB  # noqa: E402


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
        # 行有实测、卡上还放得下 2 条（room）：新车道按并行清单推演，建议句写多开几条、登记后 queue par（#594）
        self.assertEqual((o["par"], s["par"]), (2, 2))
        self.assertIn("在 t 上多开 2 条车道：把 t 上 %s/jobs/L.txt 的 b3、b4、b5 剪到同目录新清单" % (self.d / "a"), s["text"])
        self.assertIn("labmon worker add t %s 新清单 --project pa，再 labmon queue par t 新清单 2 --root %s --project pa（同时跑 2 行）" % (self.d / "a", self.d / "a"), s["text"])
        # 卡吃满了（近 10 分钟 ≥90%）、容器在限流：不出同机的
        self.w.uwin = {"GPU-a": [(self.now - 60 * i, 95) for i in range(5)]}
        self.assertNotIn("pa", self.offer([q], [r]))
        self.w.uwin = {}
        self.w.info = dict(self.w.info, press={"thr": 40.0})
        self.assertIn("pa", self.offer([q], [r]))                       # 一轮的 thr 不算：限流按 thr_step 的这一段（状态的 throttle，#39）
        self.w.thr_since = self.now - 600
        self.assertNotIn("pa", self.offer([q], [r]))

    def test_local_lane_offer_allowed_with_lease_deadline(self):
        # #421（Codex 复审）：外租短租机配置远期 lease_until（target="lease"）不视为预备续租，同机多开车道建议仍正常产出
        self.hosts.usage("t", [usage_row("b_old", "pa", self.now - 9000, self.now - 1800, tag="bt", ram_peak=1.0, vram_peak=19000.0, gpus=["GPU-a"])])
        self.w.reload_hist()
        q, r = self.local_lane(["b%d|true   # est_min=120 vram=20 tag=bt" % i for i in range(6)])
        self.w.ovr = [{"kind": "deadline", "target": "lease", "at": self.now + 72 * 3600, "until": None}]
        o = self.offer([q], [r]).get("pa")
        self.assertIsNotNone(o)
        self.assertTrue(o["local"])
        self.assertEqual([j["name"] for j in o["jobs"]][:3], ["b5", "b4", "b3"])
        # 对比：SCM 预备续租 deadline（target=None）仍按原规则禁用同机优化建议
        self.w.ovr = [{"kind": "deadline", "target": None, "at": self.now + 72 * 3600, "until": None}]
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

    def test_cross_host_par_lane_multi_card(self):
        # #594：t 四张 46 GiB 的空卡、o 上 pa 一条 12 行的清单（a0 在跑还要 1 小时，其余各 2 小时，排到 23 小时后）。
        # 以前新车道按一条串行清单推演：挪 k 行要 2k 小时，至多早到 12 小时后上下；现在按并行清单（par=还能开几条）一次摊开：
        # 9 行四张卡同时跑，6 小时后跑完。行只有提示值（没有实测）：同 fit 只放空卡，par 不超过空卡数 4（room 按显存算是 8）
        self.cards(46000.0, 46000.0, 46000.0, 46000.0, total=46000.0)
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(12)], run=1)
        o = self.offer()["pa"]
        self.assertEqual((o["room"]["lanes"], o["par"], o["lane"]), (8, 4, None))
        self.assertEqual([self.rel(j["end"]) for j in o["jobs"]], [2, 2, 2, 2, 4, 4, 4, 4, 6])
        s = self.suggest()["pa"]
        self.assertEqual((s["par"], len(s["jobs"]), self.rel(s["from"]), self.rel(s["to"])), (4, 9, 23, 6))
        self.assertIn("labmon worker add t %s 新清单 --project pa，再 labmon queue par t 新清单 4 --root %s --project pa（同时跑 4 行）"
                      % (self.d / "a", self.d / "a"), s["text"])
        # 照做：t 上新建 par=4 的清单放这 9 行，t 的推演里它们何时跑完与建议里的一样（同一份 simulate）
        names = [j["name"] for j in s["jobs"]][::-1]
        qb, = self.hosts.queues({"b": ["# labmon: par=4"] + ["%s|true   # est_min=120 vram=20" % n for n in names]}, "pa")
        os.makedirs(qb["state"])
        self.w.queue_durs([qb])
        r = self.w.prep(self.m.new_req("queue", qb["key"], "pa", q=qb, root=qb["root"], queue=qb["jobs"], **self.m.next_jobs(qb)[0]), self.now, {})
        self.offer([qb], [r])
        plan = {j["name"]: j for ln in self.w.plan["lanes"] for j in ln["jobs"]}
        self.assertEqual(max(plan[n]["t1"] for n in names), s["to"])
        # 只剩一张卡：开不了两条，照旧一条串行清单（不带 par，句子不写 queue par）
        self.cards(46000.0, total=46000.0)
        o = self.offer()["pa"]
        self.assertNotIn("par", o)
        self.assertNotIn("queue par", self.suggest()["pa"]["text"])

    def test_par_lane_offer_cost_bounded(self):
        # #594 性能：四张卡、o 上 40 行时并行新车道一路试到 MOVE_MAX 行；一遍 forecast 的推演次数不超过主推演 1 次 + 每个候选前缀 1 次（MOVE_MAX），
        # 每行的 job_spec（估计、按并发的时长）这一遍只拼一次（以前挪前 k 行时前 k 行都重拼，40 行时 211 次）
        self.cards(46000.0, 46000.0, 46000.0, 46000.0, total=46000.0)
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(40)], run=1)
        FC = type(self.w).offers.__globals__["_FC"]
        n = {"sim": 0, "spec": 0}
        rs, rj = FC.simulate, type(self.w).job_spec

        def sim(*a, **k):
            n["sim"] += 1
            return rs(*a, **k)

        def spec(*a, **k):
            n["spec"] += 1
            return rj(*a, **k)
        with mock.patch.object(FC, "simulate", sim), mock.patch.object(type(self.w), "job_spec", spec):
            o = self.offer()["pa"]
        self.assertEqual((o["par"], len(o["jobs"])), (4, self.m.MOVE_MAX))
        self.assertLessEqual(n["sim"], 1 + self.m.MOVE_MAX)
        self.assertLessEqual(n["spec"], 1 + self.m.MOVE_MAX)

    def test_room_opens_par_lane_instead_of_serial_tail(self):
        # #594：t 上已有 pa 的串行清单 r（同目录、还要 1 小时），四张空卡还能开几条：不接在 r 后面一行行排，新开一条并行清单；
        # r 自己是并行清单（par=2）时照旧接在它后面，用它自己的窗口
        self.cards(46000.0, 46000.0, 46000.0, 46000.0, total=46000.0)
        self.origin(["a%d|true   # est_min=120 vram=20" % i for i in range(12)], run=1)

        def local(head):
            (self.d / "a" / "jobs" / "r.txt").write_text(head + "b0|true   # est_min=60 vram=20\n")
            qb = self.m.load_queue({"_slug": "r", "root": str(self.d / "a"), "jobs": "jobs/r.txt", "project": "pa"})
            os.makedirs(qb["state"], exist_ok=True)
            self.w.queue_durs([qb])
            r = self.w.prep(self.m.new_req("queue", qb["key"], "pa", q=qb, root=qb["root"], queue=qb["jobs"], **self.m.next_jobs(qb)[0]), self.now, {})
            return self.offer([qb], [r])["pa"], qb
        o, qb = local("")
        self.assertEqual((o["lane"], o["par"]), (None, 4))
        o, qb = local("# labmon: par=2\n")
        self.assertEqual(o["lane"], [qb["root"], "jobs/r.txt"])
        self.assertNotIn("par", o)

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

    def test_offers_carry_ngpu_and_excl(self):
        # #545：worker offers 透传候选任务的 ngpu、excl 与 card_share（复用 card_share() 唯一口径）
        w = self.hosts.worker("t")
        now = self.hosts.now()
        q, = self.hosts.queues({"q": [
            "j1|sleep 60   # vram=10 est_min=180",
            "j2|sleep 60   # gpus=2 vram=10 est_min=120 exclusive=gpu",
            "j3|sleep 60   # gpus=1 vram=10 est_min=120 exclusive=host",
            "j4|sleep 60   # gpus=1 vram=4 est_min=120",
        ]}, "pa")
        os.makedirs(q["state"])
        todo = [{"project": "pa", "root": q["root"], "queue": "jobs/q.txt", "jobs": ["j1", "j2", "j3", "j4"], "deps": {}, "gang": {}, "held": None}]
        plan = {"t": now, "lanes": [{"kind": "queue", "project": "pa", "root": q["root"], "queue": "jobs/q.txt", "stuck": None, "stuck_dep": None,
                                     "jobs": [{"name": "j1", "t0": now, "t1": now + 10800, "run": True},
                                              {"name": "j2", "t0": now + 10800, "t1": now + 18000},
                                              {"name": "j3", "t0": now + 18000, "t1": now + 25200},
                                              {"name": "j4", "t0": now + 25200, "t1": now + 32400}]}]}
        self.hosts.status("o", running=[{"root": q["root"], "queue": "jobs/q.txt", "name": "j1", "project": "pa"}], todo=todo, plan=plan)
        with mock.patch.dict(os.environ, {"LABMON_GPUS": "GPU-0:40960:40960,GPU-1:40960:40960", "LABMON_NO_NOTIFY": "1"}):
            w.peer_t = 0
            w.tick([], True)
            st = json.loads(Path(w.p.status).read_text())
        o = next(x for x in st["offers"] if x["project"] == "pa")
        by_name = {j["name"]: j for j in o["jobs"]}
        # 非独占共享卡小显存任务（4 GiB / 40 GiB 卡，est_min=120 → 2h）：charge = 0.1 * 2 = 0.2 卡·时
        self.assertEqual(by_name["j4"]["ngpu"], 1)
        self.assertAlmostEqual(by_name["j4"]["charge"], 0.2, places=3)
        if "j3" in by_name:
            self.assertEqual(by_name["j3"]["ngpu"], 1)
            self.assertEqual(by_name["j3"]["excl"], "host")
            # 累计前 2 行：j4 (0.2) + j3 (2 卡 * 2h = 4.0) = 4.2 卡·时
            self.assertAlmostEqual(by_name["j3"]["charge"], 4.2, places=3)
        if "j2" in by_name:
            self.assertEqual(by_name["j2"]["ngpu"], 2)
            self.assertEqual(by_name["j2"]["excl"], "gpu")
            # 累计前 3 行：4.2 + j2 (2 卡 * 2h = 4.0) = 8.2 卡·时
            self.assertAlmostEqual(by_name["j2"]["charge"], 8.2, places=3)

    def test_full_pool_cross_host_new_lane_respects_card_cap(self):
        # #569：共有算力池内 4 台主机各卡近 10 分钟利用率 99%（>= UTIL_FULL）且各有在跑与排队任务时，
        # 跨机同池拆清单（tgt=None 新建独立车道 offer:<proj>）必须受 card_cap 约束，不得在满载卡上凭空叠出并发槽位算出虚假提前量；
        # 同时不误伤：目标机含空闲/低利用率卡、目标机跑完当前任务后确实更早空出、以及纯 CPU 任务（gpus=0）。
        now, H = self.now, self.H
        pol = dict(self.m.POLICY, pool="shared")
        # 1) 4 台同池主机 h1..h4 均为 1 张 46 GiB 卡、99% 利用率、显存仅用 10 GiB（足够再放 10 GiB），
        #    各自跑 1 个 1h 任务 + 排队 2 个 1h 任务（整条 3h）。h2 推演 offers 不得算出虚假提前量。
        qs = self.hosts.queues({
            "h1": ["a0|true   # est_min=60 vram=10", "a1|true   # est_min=60 vram=10", "a2|true   # est_min=60 vram=10"],
            "h2": ["b0|true   # est_min=60 vram=10", "b1|true   # est_min=60 vram=10", "b2|true   # est_min=60 vram=10"],
            "h3": ["c0|true   # est_min=60 vram=10", "c1|true   # est_min=60 vram=10", "c2|true   # est_min=60 vram=10"],
            "h4": ["d0|true   # est_min=60 vram=10", "d1|true   # est_min=60 vram=10", "d2|true   # est_min=60 vram=10"],
        }, "pa")
        for q in qs:
            os.makedirs(q["state"], exist_ok=True)
            q["pool"] = "shared"
        for hid, q, jns in (("h1", qs[0], ["a0", "a1", "a2"]), ("h3", qs[2], ["c0", "c1", "c2"]), ("h4", qs[3], ["d0", "d1", "d2"])):
            self.hosts.status(
                hid,
                running=[{"root": q["root"], "queue": q["jobs"], "name": jns[0], "project": "pa", "gpus": [f"GPU-{hid}"]}],
                plan={"t": now, "lanes": [{"root": q["root"], "queue": q["jobs"], "project": "pa", "kind": "queue", "jobs": [
                    {"name": jns[0], "t0": round(now), "t1": round(now + 1 * H), "gpus": [0], "run": True},
                    {"name": jns[1], "t0": round(now + 1 * H), "t1": round(now + 2 * H), "gpus": [0]},
                    {"name": jns[2], "t0": round(now + 2 * H), "t1": round(now + 3 * H), "gpus": [0]},
                ], "stuck": None, "stuck_dep": None}]},
                todo=[{"project": "pa", "root": q["root"], "queue": q["jobs"], "jobs": jns, "deps": {}, "held": None, "pool": "shared"}],
                queues=[{"root": q["root"], "jobs": q["jobs"], "gpus": None, "project": "pa", "stop": "boundary", "empty": False, "dur": {}, "pool": "shared"}],
            )
        w2 = self.hosts.worker("h2")
        w2.info = dict(w2.info, gpus=[{"i": 0, "uuid": "GPU-h2", "name": "A", "total": 46000.0, "used": 10000.0, "free": 36000.0, "util": 99.0}])
        w2.uwin = {"GPU-h2": [(now - 300, 99.0), (now - 200, 99.0), (now - 100, 99.0), (now, 99.0)]}
        q2 = qs[1]
        w2.running = {q2["key"]: {
            "key": q2["key"], "lane": q2["key"], "kind": "queue", "name": "b0", "project": "pa",
            "q": q2, "t0": now, "gpus": ["GPU-h2"], "est_min": 60.0,
            "est": {"vram": 10.0, "ram": 4.0, "cpus": 2, "src": "提示值", "ram_src": "缺省", "cpu_src": "缺省"},
            "use": {}, "cards": 1.0,
        }}
        w2.queue_durs([q2])
        w2.list_state([q2], [])
        w2.dep_state([q2], now, [])
        w2.plan_key = None
        w2.forecast([q2], [], {}, now, pol)
        off_full = {o["project"]: o for o in w2.offer if not o.get("local")}["pa"]
        # 满载卡上不得凭空叠出并发槽位：挪来任何 1 行都不会早于 3h（b0 1h + b1 1h + b2 1h + a2 1h = 4h）
        self.assertTrue(all(max(j["end"], j["own"]) >= round(now + 4 * H) for j in off_full["jobs"]), off_full["jobs"])
        s_full = RB.suggest([{"id": "h2", "label": "h2", "worker_up": True, "pool_id": "shared", "pool_exclusive": True,
                              "status": {"offers": w2.offer, "info": w2.info, "running": list(w2.running.values())}}],
                            None, now, pool_map={"shared": {"id": "shared", "host_id": "pool:shared", "hosts": ["h1", "h2", "h3", "h4"], "exclusive": True}})
        self.assertNotIn("key", s_full.get("pa", {}), s_full)

        # 2) 当 h2 当前 1h 任务跑完后无后续排队，而 h1 有 3h 队列：offer:pa 必须在 now+1h 后才开跑（不与 b0 叠跑），仍能给出真实提前量
        w2_short = self.hosts.worker("h2")
        w2_short.info = dict(w2.info)
        w2_short.uwin = dict(w2.uwin)
        q2_short, = self.hosts.queues({"h2s": ["b0|true   # est_min=60 vram=10"]}, "pa")
        os.makedirs(q2_short["state"], exist_ok=True)
        q2_short["pool"] = "shared"
        w2_short.running = {q2_short["key"]: dict(w2.running[q2["key"]], key=q2_short["key"], lane=q2_short["key"], q=q2_short)}
        w2_short.queue_durs([q2_short])
        w2_short.list_state([q2_short], [])
        w2_short.dep_state([q2_short], now, [])
        w2_short.plan_key = None
        w2_short.forecast([q2_short], [], {}, now, pol)
        off_after = {o["project"]: o for o in w2_short.offer if not o.get("local")}["pa"]
        self.assertTrue(off_after["jobs"])
        # 第 1 行挪来只能在 b0 1h 结束后开跑，故完工不早于 now + 2h（绝不是 now + 1h 与 b0 并跑）
        self.assertGreaterEqual(off_after["jobs"][0]["end"], round(now + 2 * H))

        # 3) 当 h2 增加第 2 张低利用率卡（util=40% < UTIL_FULL）：未吃满卡不进 card_cap，跨机新建车道可立刻放行（now + 1h 完工）
        w2_low = self.hosts.worker("h2")
        w2_low.info = dict(w2.info, gpus=[
            {"i": 0, "uuid": "GPU-h2", "name": "A", "total": 46000.0, "used": 10000.0, "free": 36000.0, "util": 99.0},
            {"i": 1, "uuid": "GPU-h2-low", "name": "A", "total": 46000.0, "used": 0.0, "free": 46000.0, "util": 40.0},
        ])
        w2_low.uwin = {
            "GPU-h2": [(now - 300, 99.0), (now - 200, 99.0), (now - 100, 99.0), (now, 99.0)],
            "GPU-h2-low": [(now - 300, 40.0), (now - 200, 40.0), (now - 100, 40.0), (now, 40.0)],
        }
        w2_low.running = dict(w2.running)
        w2_low.queue_durs([q2])
        w2_low.list_state([q2], [])
        w2_low.dep_state([q2], now, [])
        w2_low.plan_key = None
        w2_low.forecast([q2], [], {}, now, pol)
        off_low = {o["project"]: o for o in w2_low.offer if not o.get("local")}["pa"]
        self.assertEqual(off_low["jobs"][0]["end"], round(now + 1 * H))

        # 4) 纯 CPU 任务（gpus=0）不受 GPU card_cap 拦截：即使 h2 单卡 99% 满载，纯 CPU 任务仍可立刻放行
        q_cpu, = self.hosts.queues({"h1c": ["u0|true   # gpus=0 est_min=60", "u1|true   # gpus=0 est_min=60", "u2|true   # gpus=0 est_min=60"]}, "pc")
        os.makedirs(q_cpu["state"], exist_ok=True)
        self.hosts.status(
            "h1",
            running=[{"root": q_cpu["root"], "queue": q_cpu["jobs"], "name": "u0", "project": "pc", "gpus": []}],
            plan={"t": now, "lanes": [{"root": q_cpu["root"], "queue": q_cpu["jobs"], "project": "pc", "kind": "queue", "jobs": [
                {"name": "u0", "t0": round(now), "t1": round(now + 1 * H), "gpus": [], "run": True},
                {"name": "u1", "t0": round(now + 1 * H), "t1": round(now + 2 * H), "gpus": []},
                {"name": "u2", "t0": round(now + 2 * H), "t1": round(now + 3 * H), "gpus": []},
            ], "stuck": None, "stuck_dep": None}]},
            todo=[{"project": "pc", "root": q_cpu["root"], "queue": q_cpu["jobs"], "jobs": ["u0", "u1", "u2"], "deps": {}, "held": None, "pool": "shared"}],
            queues=[{"root": q_cpu["root"], "jobs": q_cpu["jobs"], "gpus": None, "project": "pc", "stop": "boundary", "empty": False, "dur": {}, "pool": "shared"}],
        )
        w2.peer_t = 0
        w2.plan_key = None
        w2.dep_state([q2], now, [])
        w2.forecast([q2], [], {}, now, pol)
        off_cpu = {o["project"]: o for o in w2.offer if not o.get("local")}["pc"]
        self.assertEqual(off_cpu["jobs"][0]["end"], round(now + 1 * H))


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
        # #516：独占共有算力池主机无论新建、同机多开还是接已有清单，操作目标一律统一指向 pool / pool:<id>
        # （labmon queue new / move / par），不暴露单机直投命令与 --gpus；_room_text 同步指向池入口；
        # 非独占开放池（非池源）与普通主机保持原单机行为。
        t, f = self.now, self.now + 10 * self.H

        def make_host(hid, *, local=True, lane=None, before=None, gpus=None, room=False, pool_id=None, pool_exclusive=False):
            new = f - 2 * self.H
            o = {"project": "pa", "local": local, "lane": lane, "before": before, "free": f, "ends": {}, "why": None, "stop": None,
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
        self.assertIn("算力池 pool:demo", s["text"])
        self.assertIn("labmon queue new pool:demo 新清单.txt --env-from jobs/L.txt --root /r --project pa", s["text"])
        self.assertIn("labmon queue move --to pool:demo:新清单.txt", s["text"])
        self.assertNotIn("labmon worker add srv-b", s["text"])
        self.assertNotIn("labmon queue new srv-b", s["text"])
        self.assertNotIn("--to srv-b:", s["text"])

        # 2. 独占默认池（pool）同机多开 + gpus=[1] + 吃不满：去掉 --gpus，fit / par / new / move 均指 pool
        s = RB.suggest([make_host("srv-b", local=True, gpus=[1], room=True, pool_id="pool", pool_exclusive=True)],
                       None, self.now)["pa"]
        self.assertIn("labmon worker fit pool /r jobs/L.txt --list --project pa", s["text"])
        self.assertIn("labmon queue par pool jobs/L.txt <N>", s["text"])
        self.assertIn("labmon queue new pool 新清单.txt --env-from jobs/L.txt --root /r --project pa", s["text"])
        self.assertIn("labmon queue move --to pool:新清单.txt", s["text"])
        self.assertNotIn("--gpus", s["text"])
        self.assertNotIn("labmon worker add srv-b", s["text"])
        self.assertNotIn("labmon worker fit srv-b", s["text"])
        self.assertNotIn("labmon queue new srv-b", s["text"])

        # 3. 独占池已有可追加清单（末尾与 --before）：明确指向 pool:demo 与 queue move --to pool:demo:<清单>，不诱导直投物理机
        s = RB.suggest([make_host("srv-b", local=False, lane=["/r", "jobs/r.txt"], pool_id="demo", pool_exclusive=True)],
                       None, self.now)["pa"]
        self.assertIn("算力池 pool:demo", s["text"])
        self.assertIn("接在 /r/jobs/r.txt 后面", s["text"])
        self.assertIn("labmon queue move --to pool:demo:jobs/r.txt", s["text"])
        self.assertNotIn("labmon worker add", s["text"])
        self.assertNotIn("--to srv-b:", s["text"])

        s_bf = RB.suggest([make_host("srv-b", local=False, lane=["/r", "jobs/r.txt"], before="dep_j", pool_id="demo", pool_exclusive=True)],
                          None, self.now)["pa"]
        self.assertIn("插在 /r/jobs/r.txt 里 dep_j 前面", s_bf["text"])
        self.assertIn("labmon queue move --to pool:demo:jobs/r.txt --before dep_j", s_bf["text"])
        self.assertNotIn("--to srv-b:", s_bf["text"])

        # 4. 非独占共有池（exclusive=False，非池源）与普通主机：保持原单机行为与 --gpus
        for h in (make_host("srv-b", local=True, gpus=[1], room=True, pool_id="demo", pool_exclusive=False),
                  make_host("srv-b", local=True, gpus=[1], room=True)):
            s = RB.suggest([h], None, self.now)["pa"]
            self.assertIn("labmon worker fit srv-b /r jobs/L.txt --list --project pa", s["text"])
            self.assertIn("labmon worker add srv-b /r 新清单 --project pa --gpus 1", s["text"])


if __name__ == "__main__":
    unittest.main()

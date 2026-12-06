"""跨主机状态协同测试：几台 worker 共享一个 HOME（fixtures.Hosts），互相读状态、用量记录与依赖。"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import time
import unittest
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _p in (_HERE, _HERE.parent, _HERE.parent.parent):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

from fixtures import usage_row  # noqa: E402
from helpers import UnitBase  # noqa: E402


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
        # #96：项目级暂停由看板随 sched.json 写给各在用主机：后来加入的 o 拿到同一份就挡住，todo 的 held 写 pause、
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


if __name__ == "__main__":
    unittest.main()

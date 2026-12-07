"""Issue #798：共有算力池多机单点预约排空（保留 exclusive=host/gpu，防全池锁卡陪等）与共享清单认领撞车静默跳过测试。"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from fixtures import Hosts, fake_status  # noqa: E402


class PoolSingleHoldTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name).resolve()
        self.hosts = Hosts(self.d)
        self.m = self.hosts.m

    def tearDown(self):
        self.hosts.close()
        self.tmp.cleanup()

    def _setup_pool_worker(self, hid, pool_hosts, *, ngpus=2, total_mb=81920.0, free_mb=81920.0, mem_gb=128.0, cpu=16.0, own=None):
        w = self.hosts.worker(hid)
        pol = {
            "cap": 1800,
            "hl": 86400,
            "w": {},
            "own": dict(own or {"pa": "u_a", "pb": "u_b"}),
            "pool": "p1",
            "pool_hosts": list(pool_hosts),
            "claim": [{"pool": "p1", "projects": None}],
        }
        (Path(w.p.dir) / "sched.json").write_text(json.dumps(pol), encoding="utf-8")
        w.info = {
            "os": "linux",
            "gpus": [{"i": i, "uuid": f"GPU-{hid}-{i}", "total": total_mb, "free": free_mb, "name": "A100"} for i in range(ngpus)],
            "mem": {"limit": mem_gb, "anon": 4.0},
            "cpu_quota": cpu,
            "cpu_quota_src": "cfs",
        }
        return w, pol

    def _add_shared_queue(self, name, proj, lines):
        sd = self.hosts.home / "hosts" / "pool:p1" / "shared"
        sd.mkdir(parents=True, exist_ok=True)
        q, = self.hosts.queues({name: lines}, proj)
        os.makedirs(q["state"], exist_ok=True)
        os.makedirs(q["logs"], exist_ok=True)
        (sd / (self.m.qslug(q["root"], "jobs/q.txt") + ".json")).write_text(
            json.dumps({"root": q["root"], "jobs": "jobs/q.txt", "project": proj}),
            encoding="utf-8",
        )
        return dict(q, shared="p1", pool="p1")

    def _make_peer_room(self, now, *, ngpus=2, total_mb=81920.0, jobs=(), cut=None, mem_gb=128.0, cpu=16.0):
        return {
            "cards": [[i, total_mb, total_mb, ""] for i in range(ngpus)],
            "ng": ngpus,
            "cap": int(cpu),
            "cpu": float(cpu),
            "mem": [float(mem_gb), 8.0, float(mem_gb)],
            "tags": {},
            "os": "linux",
            "jobs": list(jobs),
            "nrun": len(jobs),
            **({"cut": list(cut)} if cut else {}),
        }

    def _put_running(self, w, name, proj, gpus, *, t0, est_min, vram=10.0, ram=4.0, cpus=2, excl=None, pid=99991):
        w.running[f"run:{name}"] = {
            "key": f"run:{name}",
            "kind": "queue",
            "project": proj,
            "name": name,
            "pid": pid,
            "t0": t0,
            "gpus": list(gpus),
            "ngpu": len(gpus),
            "vram": vram,
            "excl": excl,
            "est": {"vram": vram, "ram": ram, "cpus": cpus, "src": "提示值", "ram_src": "提示值", "cpu_src": "提示值"},
            "est_min": est_min,
            "use": {},
            "q": {"key": f"q_{name}", "root": str(self.d), "jobs": f"{name}.txt", "state": str(self.d), "logs": str(self.d), "project": proj, "stop": "boundary"},
        }

    def test_pool_hold_pick_deterministic_and_hysteresis(self):
        pick = self.m.pool_hold_pick
        # 最快优先
        self.assertEqual(pick({"h1": (0, 600), "h2": (0, 1200)}), "h1")
        # 60s 向上分桶 + host id 确定性 tie-break：550s 与 590s 均在 600s 桶内
        self.assertEqual(pick({"h2": (0, 550), "h1": (0, 590)}), "h1")
        # 现任滞回（120s 内不换机）
        self.assertEqual(pick({"h1": (0, 500), "h2": (0, 600)}, cur_holders=["h2"], hyst=120, bucket=60), "h2")
        # 差值超滞回立即切机
        self.assertEqual(pick({"h1": (0, 400), "h2": (0, 600)}, cur_holders=["h2"], hyst=120, bucket=60), "h1")
        # 另一台已立即可用 (0, 0) 而现任仍在等，不等滞回立即切给空机
        self.assertEqual(pick({"h1": (0, 0), "h2": (0, 60)}, cur_holders=["h2"], hyst=120, bucket=60), "h1")
        # 并发初态双现任 1 轮收敛为单台
        self.assertEqual(pick({"h1": (0, 600), "h2": (0, 600)}, cur_holders=["h1", "h2"], hyst=120, bucket=60), "h1")
        # 未知时长档 (1, unk_n) 确定性挑单台；有已知时长档时立即切给已知档
        self.assertEqual(pick({"h2": (1, 1), "h1": (1, 2)}), "h2")
        self.assertEqual(pick({"h1": (1, 1), "h2": (1, 1)}), "h1")
        self.assertEqual(pick({"h1": (0, 1800), "h2": (1, 1)}, cur_holders=["h2"]), "h1")
        # 现任不在候选集（如掉线/满盘）时自动切到次快主机
        self.assertEqual(pick({"h2": (0, 900), "h3": (0, 1500)}, cur_holders=["h1"]), "h2")
        self.assertIsNone(pick({}))

    def test_pool_allows_exclusive_host_and_gpu(self):
        # 维护者已定硬约束：绝不禁止 exclusive=host / exclusive=gpu 进共有算力池
        f = self.d / "bench.txt"
        f.write_text("bench_host|echo 1   # exclusive=host est_min=20\nbench_gpu|echo 2   # exclusive=gpu est_min=10\n", encoding="utf-8")
        self.assertIsNone(self.m.pool_refuse(str(f), "boundary", None))

    def test_exclusive_host_single_hold_backfill_and_full_card_cspan(self):
        # 3 台 2 卡机：h1 剩 10 分钟腾空、h2 剩 40 分钟、h3 剩 60 分钟
        # 共享清单含 1 条 exclusive=host 任务 + 1 条 5 分钟短任务（可回填） + 1 条 25 分钟长任务（不可回填 h1，但可在 h2/h3 满速跑）
        now = self.hosts.now()
        pool_hosts = ["h1", "h2", "h3"]
        w1, pol1 = self._setup_pool_worker("h1", pool_hosts, ngpus=2)
        w2, pol2 = self._setup_pool_worker("h2", pool_hosts, ngpus=2)
        w3, pol3 = self._setup_pool_worker("h3", pool_hosts, ngpus=2)
        self._add_shared_queue("q_excl", "pa", ["bench_host|sleep 10   # exclusive=host gpus=1 vram=10 est_min=30"])
        self._add_shared_queue("q_short", "pb", ["short_bf|sleep 10   # gpus=1 vram=10 est_min=5"])
        self._add_shared_queue("q_long", "pb", ["long_run|sleep 10   # gpus=1 vram=10 est_min=25"])

        # 三台都在卡 0 上跑着不同剩余时长的任务，卡 1 空着
        self._put_running(w1, "bg1", "pb", ["GPU-h1-0"], t0=now - 600, est_min=20.0)   # 剩 10 分钟
        self._put_running(w2, "bg2", "pb", ["GPU-h2-0"], t0=now - 600, est_min=50.0)   # 剩 40 分钟
        self._put_running(w3, "bg3", "pb", ["GPU-h3-0"], t0=now - 600, est_min=70.0)   # 剩 60 分钟

        def write_peer(hid, rem_s):
            room = self._make_peer_room(
                now, ngpus=2,
                jobs=[[now - 600, now + rem_s, f"bg_{hid}", [0], [10240.0], 4.0, 2.0, 1, None, None, 0, 0, []]],
            )
            self.hosts.status(
                hid, age=2.0, caps=list(self.m.CAPS),
                shared_pools=["p1"], shared_scope={"p1": None}, shared_room=room,
                info={"os": "linux", "gpus": [{"i": i, "uuid": f"GPU-{hid}-{i}", "total": 81920.0, "free": 81920.0, "name": "A100"} for i in range(2)]},
                room={"other_cpu": None}, gpu_procs=[], external=[], overrides=[],
            )

        write_peer("h1", 600)
        write_peer("h2", 2400)
        write_peer("h3", 3600)

        def run_admit_only(w, pol):
            w.peer_t = 0
            w.peers(now, every=0)
            qs = w.registry()
            w.queue_durs(qs)
            _, reqs = w.requests(qs, False, pol=pol)
            limits = {"tags": {}}
            for r in reqs:
                w.prep(r, now, limits)
            admit_reqs = [r for r in reqs if not r["held"] and not r["dep"]]
            w.assign_pool_holds(admit_reqs, limits, now, pol)
            launched = []
            gpus = [(g["i"], g["uuid"], g["free"]) for g in w.info["gpus"]]

            def _place(r):
                S = w.snapshot(limits, gpus, [])
                return w.place(r, S, launch=lambda rr, cs: launched.append(rr["name"]) and None)

            out = self.m.admit(admit_reqs, set(), pol, {}, now, _place, lambda r: None, cuse={}, contended=True)
            return launched, out

        # 在最快主机 h1：承接 bench_host 整机排空预约，回填 5 分钟短任务 short_bf，拦截 25 分钟长任务 long_run
        l1, out1 = run_admit_only(w1, pol1)
        self.assertIn("short_bf", l1)
        self.assertNotIn("long_run", l1)
        self.assertTrue(any(v["cards"] == ["*"] for v in w1.excl_hold.values()))
        why_long1 = next(why for r, why, _ in out1 if r["name"] == "long_run")
        self.assertIn("留给等腾空的独占任务", why_long1)

        # 在其余两台主机 h2 / h3：绝不写 excl_hold，不陪等，照常满速放行 long_run 与 short_bf
        for w, pol in ((w2, pol2), (w3, pol3)):
            launched, out = run_admit_only(w, pol)
            self.assertEqual(w.excl_hold, {}, w.host)
            self.assertIn("long_run", launched, w.host)
            bench_row = next((r, why, pos) for r, why, pos in out if r["name"] == "bench_host")
            self.assertEqual(bench_row[2].get("hold_host"), "h1")
            self.assertFalse(bench_row[2].get("barrier"))
            self.assertIn("由主机 h1 预约排空", bench_row[1])

        # 验证整机独占在 2 卡机运行期间按整机全卡数（2.0 卡）计竞争期 c_spans 与 cuse（复用 #797）
        w1.running.clear()
        w1.excl_hold.clear()
        self._put_running(w1, "bench_host", "pa", ["GPU-h1-0"], t0=now, est_min=30.0, excl="host")
        self.assertEqual(w1.job_cards(w1.running["run:bench_host"]), 2.0)
        w1._contended = True
        w1._init_cspan(w1.running["run:bench_host"])
        t2 = self.hosts.advance(60)
        w1.update_cspans(t2, contended=True)
        spans = w1.running["run:bench_host"]["use"]["c_spans"]
        self.assertEqual(len(spans), 1)
        self.assertAlmostEqual(spans[0][1] - spans[0][0], 60.0, delta=1.0)
        rec = w1.usage_rec(w1.running["run:bench_host"], "0", None, False)
        self.assertEqual(rec["cards"], 2.0)
        self.assertTrue(rec["c_spans"])

    def test_exclusive_gpu_single_hold_and_tiebreak(self):
        # 两台 1 卡机预计腾空时刻落在同一 60s 桶，exclusive=gpu 按 host id 确定性由 h1 留卡，h2 不留卡
        now = self.hosts.now()
        pool_hosts = ["h1", "h2"]
        w1, pol1 = self._setup_pool_worker("h1", pool_hosts, ngpus=1)
        w2, pol2 = self._setup_pool_worker("h2", pool_hosts, ngpus=1)
        self._add_shared_queue("q_xg", "pa", ["ex_gpu|sleep 10   # exclusive=gpu gpus=1 vram=10 est_min=20"])
        self._put_running(w1, "bg1", "pb", ["GPU-h1-0"], t0=now - 610, est_min=20.0)   # 剩 590s
        self._put_running(w2, "bg2", "pb", ["GPU-h2-0"], t0=now - 630, est_min=20.0)   # 剩 570s（同属 600s 桶）

        for hid, rem_s in (("h1", 590), ("h2", 570)):
            room = self._make_peer_room(
                now, ngpus=1,
                jobs=[[now - 600, now + rem_s, f"bg_{hid}", [0], [10240.0], 4.0, 2.0, 1, None, None, 0, 0, []]],
            )
            self.hosts.status(
                hid, age=1.0, caps=list(self.m.CAPS),
                shared_pools=["p1"], shared_scope={"p1": None}, shared_room=room,
                info={"os": "linux", "gpus": [{"i": 0, "uuid": f"GPU-{hid}-0", "total": 81920.0, "free": 81920.0, "name": "A100"}]},
                room={"other_cpu": None}, gpu_procs=[], external=[], overrides=[],
            )

        for w, pol, expect_hold in ((w1, pol1, True), (w2, pol2, False)):
            w.peer_t = 0
            w.peers(now, every=0)
            qs = w.registry()
            w.queue_durs(qs)
            _, reqs = w.requests(qs, False, pol=pol)
            limits = {"tags": {}}
            for r in reqs:
                w.prep(r, now, limits)
            w.assign_pool_holds(reqs, limits, now, pol)
            gpus = [(g["i"], g["uuid"], g["free"]) for g in w.info["gpus"]]
            self.m.admit(reqs, set(), pol, {}, now, lambda r: w.place(r, w.snapshot(limits, gpus, []), launch=lambda rr, cs: None), lambda r: None)
            self.assertEqual(bool(w.excl_hold), expect_hold, w.host)

    def test_barrier_single_hold_prevents_pool_lockout(self):
        # 普通大显存共享任务（vram=60，非独占）等满 wait_cap（甚至满 STARVE_S）：
        # 仅最快主机 h1 设 barrier 拦住长任务，h2 不设 barrier、不触发本机 starve、照常放行其他项目普通任务
        now = self.hosts.now()
        pool_hosts = ["h1", "h2"]
        w1, pol1 = self._setup_pool_worker("h1", pool_hosts, ngpus=1)
        w2, pol2 = self._setup_pool_worker("h2", pool_hosts, ngpus=1)
        self._add_shared_queue("q_big", "pa", ["big_vram|sleep 10   # gpus=1 vram=60 est_min=30"])
        self._add_shared_queue("q_norm", "pb", ["norm_job|sleep 10   # gpus=1 vram=10 est_min=30"])
        # h1 跑 30G 任务剩 10 分钟（装不下 60G，但装得下 10G），h2 跑 30G 任务剩 50 分钟
        self._put_running(w1, "bg1", "pb", ["GPU-h1-0"], t0=now - 600, est_min=20.0, vram=30.0)
        self._put_running(w2, "bg2", "pb", ["GPU-h2-0"], t0=now - 600, est_min=60.0, vram=30.0)

        for hid, rem_s in (("h1", 600), ("h2", 3000)):
            room = self._make_peer_room(
                now, ngpus=1,
                jobs=[[now - 600, now + rem_s, f"bg_{hid}", [0], [30720.0], 4.0, 2.0, 1, None, None, 0, 0, []]],
            )
            self.hosts.status(
                hid, age=1.0, caps=list(self.m.CAPS),
                shared_pools=["p1"], shared_scope={"p1": None}, shared_room=room,
                info={"os": "linux", "gpus": [{"i": 0, "uuid": f"GPU-{hid}-0", "total": 81920.0, "free": 51200.0, "name": "A100"}]},
                room={"other_cpu": None}, gpu_procs=[], external=[], overrides=[],
            )

        def run_host(w, pol):
            w.peer_t = 0
            w.peers(now, every=0)
            qs = w.registry()
            w.queue_durs(qs)
            _, reqs = w.requests(qs, False, pol=pol)
            limits = {"tags": {}}
            for r in reqs:
                w.prep(r, now, limits)
                if r["name"] == "big_vram":
                    r["since"] = now - 5 * 3600    # 等满 STARVE_S（4 小时）
            w.assign_pool_holds(reqs, limits, now, pol)
            launched = []
            gpus = [(g["i"], g["uuid"], g["free"]) for g in w.info["gpus"]]
            out = self.m.admit(
                reqs, set(), pol, {}, now,
                lambda r: w.place(r, w.snapshot(limits, gpus, []), launch=lambda rr, cs: launched.append(rr["name"]) and None),
                lambda r: now + 600,
                cuse={}, contended=True,
            )
            return launched, out

        l1, out1 = run_host(w1, pol1)
        self.assertNotIn("norm_job", l1)
        big1 = next(pos for r, _, pos in out1 if r["name"] == "big_vram")
        self.assertTrue(big1.get("barrier"))
        self.assertTrue(big1.get("starve"))

        l2, out2 = run_host(w2, pol2)
        self.assertIn("norm_job", l2)
        big2 = next((why, pos) for r, why, pos in out2 if r["name"] == "big_vram")
        self.assertFalse(big2[1].get("barrier"))
        self.assertFalse(big2[1].get("starve"))
        self.assertEqual(big2[1].get("hold_host"), "h1")
        self.assertIn("已由主机 h1 预约排空", big2[0])

    def test_failover_on_offline_disk_gate_drain_and_theirs(self):
        # 3 台主机：h1 最快（10 分钟）、h2 次快（30 分钟）、h3 最慢（60 分钟）
        now = self.hosts.now()
        pool_hosts = ["h1", "h2", "h3"]
        w2, pol2 = self._setup_pool_worker("h2", pool_hosts, ngpus=1)
        self._add_shared_queue("q_excl", "pa", ["ex_host|sleep 10   # exclusive=host gpus=1 vram=10 est_min=20"])
        self._put_running(w2, "bg2", "pb", ["GPU-h2-0"], t0=now - 600, est_min=40.0)   # h2 剩 30 分钟

        def set_peers(h1_age=1.0, h1_disk_on=False, h1_gate_on=False, h1_ovr=(), h1_other_cpu=None, h1_cut=None, h1_holds=()):
            for hid, rem_s, extra in (
                ("h1", 600, {
                    "age": h1_age,
                    "disk_gate": {"on": h1_disk_on, "why": "满盘"} if h1_disk_on else None,
                    "gate": {"on": h1_gate_on, "at": 0.9},
                    "overrides": list(h1_ovr),
                    "room": {"other_cpu": h1_other_cpu},
                    "pool_holds": list(h1_holds),
                    "cut": h1_cut,
                }),
                ("h3", 3600, {"age": 1.0, "disk_gate": None, "gate": {"on": False, "at": 0.9}, "overrides": [], "room": {"other_cpu": None}, "pool_holds": [], "cut": None}),
            ):
                room = self._make_peer_room(
                    now, ngpus=1,
                    jobs=[[now - 600, now + rem_s, f"bg_{hid}", [0], [10240.0], 4.0, 2.0, 1, None, None, 0, 0, []]],
                    cut=extra["cut"],
                )
                self.hosts.status(
                    hid, age=extra["age"], caps=list(self.m.CAPS),
                    shared_pools=["p1"], shared_scope={"p1": None}, shared_room=room,
                    info={"os": "linux", "gpus": [{"i": 0, "uuid": f"GPU-{hid}-0", "total": 81920.0, "free": 81920.0, "name": "A100"}]},
                    room=extra["room"], gpu_procs=[], external=[], overrides=extra["overrides"],
                    disk_gate=extra["disk_gate"], gate=extra["gate"],
                    **({"pool_holds": extra["pool_holds"]} if extra["pool_holds"] else {}),
                )

        def eval_h2():
            w2.peer_t = 0
            w2.peers(now, every=0)
            qs = w2.registry()
            w2.queue_durs(qs)
            _, reqs = w2.requests(qs, False, pol=pol2)
            limits = {"tags": {}}
            for r in reqs:
                w2.prep(r, now, limits)
            w2.assign_pool_holds(reqs, limits, now, pol2)
            return reqs[0].get("no_hold")

        # 正常情况：h1 最快，h2 上 no_hold == "h1"
        set_peers()
        self.assertEqual(eval_h2(), "h1")
        # 1. h1 中途掉线（age > STATUS_STALE_S）→ 自动切给次快主机 h2（no_hold 为 None）
        set_peers(h1_age=self.m.STATUS_STALE_S + 30)
        self.assertIsNone(eval_h2())
        # 2. h1 满盘（disk_gate.on=True）→ 即使曾持有 pool_holds 也自动切给 h2
        set_peers(h1_disk_on=True, h1_holds=[[self.m.path_key(self.m.list_path(str(self.d / "q_excl"), "jobs/q.txt")), "ex_host"]])
        self.assertIsNone(eval_h2())
        # 3. h1 开内存闸门 → 自动切给 h2
        set_peers(h1_gate_on=True)
        self.assertIsNone(eval_h2())
        # 4. h1 被 drain → 自动切给 h2
        set_peers(h1_ovr=[{"kind": "drain", "target": None, "until": None}])
        self.assertIsNone(eval_h2())
        # 5. h1 有外部进程占 CPU > VOID_CPU（intruders 判 xhost_theirs）→ 自动切给 h2
        set_peers(h1_other_cpu=2.5)
        self.assertIsNone(eval_h2())
        # 6. h1 临近截止（腾空后跑不完 20 分钟独占任务）→ 自动切给 h2
        set_peers(h1_cut=(now + 900, False))
        self.assertIsNone(eval_h2())

    def test_clock_skew_immune(self):
        # h1 时钟比 h2 快 300s：h1 实际剩 1200s、h2 实际剩 600s，跨容器时钟偏差不颠倒最快判断
        now = self.hosts.now()
        pool_hosts = ["h1", "h2"]
        w2, pol2 = self._setup_pool_worker("h2", pool_hosts, ngpus=1)
        self._add_shared_queue("q_excl", "pa", ["ex_host|sleep 10   # exclusive=host gpus=1 vram=10 est_min=20"])
        self._put_running(w2, "bg2", "pb", ["GPU-h2-0"], t0=now - 600, est_min=20.0)   # h2 剩 600s
        # h1 时钟快 300s，但 status.json 的 t 与 shared_room.t1 同用 h1 自己时钟：差值 1200s
        t_h1 = now + 300
        room1 = self._make_peer_room(
            t_h1, ngpus=1,
            jobs=[[t_h1 - 600, t_h1 + 1200, "bg1", [0], [10240.0], 4.0, 2.0, 1, None, None, 0, 0, []]],
        )
        self.hosts.status(
            "h1", age=-300.0, caps=list(self.m.CAPS),
            shared_pools=["p1"], shared_scope={"p1": None}, shared_room=room1,
            info={"os": "linux", "gpus": [{"i": 0, "uuid": "GPU-h1-0", "total": 81920.0, "free": 81920.0, "name": "A100"}]},
            room={"other_cpu": None}, gpu_procs=[], external=[], overrides=[],
        )
        w2.peer_t = 0
        w2.peers(now, every=0)
        qs = w2.registry()
        w2.queue_durs(qs)
        _, reqs = w2.requests(qs, False, pol=pol2)
        for r in reqs:
            w2.prep(r, now, {"tags": {}})
        w2.assign_pool_holds(reqs, {"tags": {}}, now, pol2)
        self.assertIsNone(reqs[0].get("no_hold"))   # h2 确实更快，由 h2 承接

    def test_shared_claim_race_silent_skip_and_continues_next_row(self):
        # 共享清单 par=2（j1, j2, j3）：h2 准备认领 j1 时遭遇 h1 先一步抢锁领走 j1：
        # h2 静默跳过 j1（不写入 waiting、不发 wait 事件、不虚增虚拟 charge），并在同一轮 tick 内直接认领开跑下一行 j2！
        now = self.hosts.now()
        w2, pol2 = self._setup_pool_worker("h2", ["h1", "h2"], ngpus=2)
        q = self._add_shared_queue("q_par", "pa", [
            "# labmon: par=2",
            "j1|sleep 30   # gpus=1 vram=10 est_min=10",
            "j2|sleep 30   # gpus=1 vram=10 est_min=10",
            "j3|sleep 30   # gpus=1 vram=10 est_min=10",
        ])
        qs = w2.registry()
        w2.queue_durs(qs)
        _, reqs = w2.requests(qs, False, pol=pol2)
        self.assertEqual([r["name"] for r in reqs], ["j1", "j2"])

        # 在 h2 进入 admit 之前，模拟 h1 先抢走 j1（此时 h2 窗口已拿到 [j1, j2]）
        att1, why1, raced1 = self.m.claim_try(q, "j1", "h1", now)
        self.assertEqual((att1, why1, raced1), (1, None, False))

        limits = {"tags": {}}
        for r in reqs:
            w2.prep(r, now, limits)
        gpus = [(g["i"], g["uuid"], g["free"]) for g in w2.info["gpus"]]
        use0 = {"pa": 0.0}
        out = self.m.admit(reqs, set(), pol2, use0, now, lambda r: w2.place(r, w2.snapshot(limits, gpus, [])), lambda r: None, cuse=dict(use0), contended=True)
        w2.note_waits([dict(r, why=why, pos=pos) for r, why, pos in out], reqs, now)

        # j1 被静默跳过，不进 waiting，也没有 wait 事件；同轮已直接认领并开跑 j2！
        self.assertEqual(out, [])
        self.assertIn("j2", [j["name"] for j in w2.running.values()])
        self.assertNotIn("j1", [j["name"] for j in w2.running.values()])
        evs = self.m.load_jsonl(w2.p.events)
        self.assertFalse(any(e.get("kind") == "wait" and "领走" in (e.get("msg") or "") for e in evs), evs)

        # 再验证：真实故障（attempts.json 损坏）不被静默吞掉，仍正常进入 waiting 并记 wait 事件
        q_bad = self._add_shared_queue("q_bad", "pb", ["jb|sleep 10   # gpus=1 vram=10 est_min=10"])
        (Path(q_bad["state"]) / self.m.ATTEMPTS).write_text("{bad json", encoding="utf-8")
        att_b, why_b, raced_b = self.m.claim_try(q_bad, "jb", "h2", now)
        self.assertIsNone(att_b)
        self.assertFalse(raced_b)
        self.assertIn("写坏了", why_b)

    def test_pool_single_hold_worst_case_perf_regression(self):
        # 16 台主机 × 每台 8 个在跑任务 × 8 条共享独占/大任务（最坏规模性能回归，#798）
        now = self.hosts.now()
        M, J, K = 16, 8, 8
        pool_hosts = [f"h{i:02d}" for i in range(M)]
        w, pol = self._setup_pool_worker("h00", pool_hosts, ngpus=4, total_mb=81920.0, free_mb=10000.0, mem_gb=256.0, cpu=32.0)
        for j in range(J):
            self._put_running(w, f"bg_{j}", "p_bg", [f"GPU-h00-{j % 4}"], t0=now - 600, est_min=30.0 + j * 10, vram=16.0, ram=8.0, cpus=2, pid=20000 + j)
        for i in range(1, M):
            hid = f"h{i:02d}"
            jobs = [[now - 600, now + 600 + i * 60 + j * 120, f"bg_{i}_{j}", [j % 4], [16384.0], 8.0, 2.0, 1, None, None, 0, 0, []] for j in range(J)]
            room = self._make_peer_room(now, ngpus=4, total_mb=81920.0, jobs=jobs, mem_gb=256.0, cpu=32.0)
            self.hosts.status(
                hid, age=2.0, caps=list(self.m.CAPS),
                shared_pools=["p1"], shared_scope={"p1": None}, shared_room=room,
                info={"os": "linux", "gpus": [{"i": g, "uuid": f"GPU-{hid}-{g}", "total": 81920.0, "free": 10000.0, "name": "A100"} for g in range(4)]},
                room={"other_cpu": None}, gpu_procs=[], external=[], overrides=[],
            )
        w.peer_t = 0
        w.peers(now, every=0)
        reqs = []
        for k in range(K):
            q = {"key": f"sq{k}", "root": str(self.d / f"sp{k}"), "jobs": "q.txt", "project": f"p{k}",
                 "gpus": None, "shared": "p1", "pool": "p1", "par": 1, "state": str(self.d), "logs": str(self.d), "stop": "boundary"}
            excl = "host" if k < 4 else ("gpu" if k < 6 else None)
            ngpu = 1 if k < 6 else 4
            vram = 20.0 if k < 6 else 60.0
            r = self.m.new_req("queue", q["key"], q["project"], f"job_{k}", ngpu=ngpu, vram=vram, excl=excl, est_min=30.0, q=q, root=q["root"], queue=q["jobs"])
            r["est"] = {"vram": vram, "ram": 16.0, "cpus": 2, "src": "提示值", "ram_src": "提示值", "cpu_src": "提示值"}
            r["held"], r["dep"], r["dur"], r["cut"], r["stall"], r["since"] = None, None, 30.0, 36.0, None, now - 2400
            r["charge"] = self.m.charge_hours(self.m.card_share(ngpu, vram, excl, 80.0, 4), 30.0)
            reqs.append(r)

        calls = [0]
        real_place = self.m.sched.place

        def counted_place(*a, **kw):
            calls[0] += 1
            return real_place(*a, **kw)

        t0 = time.perf_counter()
        with mock.patch.object(self.m.sched, "place", side_effect=counted_place):
            w.assign_pool_holds(reqs, {"tags": {}}, now, pol)
        took = time.perf_counter() - t0
        # 借助 spec_key 轮内缓存（8 条归并为 3 类规格）与整机剪枝，place 调用次数远低于朴素 1152 次
        self.assertLessEqual(calls[0], 350, calls[0])
        self.assertLess(took, 0.5, took)

    def test_full_tick_writes_pool_holds_and_load_prev_restores(self):
        # 端到端 tick() → status.json（pool_holds / shared_room.nrun）→ load_prev() 恢复现任黏性，且非预约机不闪停保活
        now = self.hosts.now()
        pool_hosts = ["h1", "h2"]
        w1, _ = self._setup_pool_worker("h1", pool_hosts, ngpus=1)
        w2, _ = self._setup_pool_worker("h2", pool_hosts, ngpus=1)
        self._add_shared_queue("q_ex", "pa", ["ex_h|sleep 30   # exclusive=host gpus=1 vram=10 est_min=20"])
        self._put_running(w1, "bg1", "pb", ["GPU-h1-0"], t0=now - 600, est_min=20.0)   # 剩 10 分钟
        self._put_running(w2, "bg2", "pb", ["GPU-h2-0"], t0=now - 600, est_min=60.0)   # 剩 50 分钟
        # 打桩 sample / keepalive / query_gpus / gpu_now / alive_job 保持离线确定性
        for w, hid, rem_s in ((w1, "h1", 600), (w2, "h2", 3000)):
            w.sample = lambda qs: None
            w.alive_job = lambda j: True
            w.gpu_now = lambda: []
            room = self._make_peer_room(
                now, ngpus=1,
                jobs=[[now - 600, now + rem_s, f"bg_{hid}", [0], [10240.0], 4.0, 2.0, 1, None, None, 0, 0, []]],
            )
            self.hosts.status(
                hid, age=1.0, caps=list(self.m.CAPS),
                shared_pools=["p1"], shared_scope={"p1": None}, shared_room=room,
                info=w.info, room={"other_cpu": None}, gpu_procs=[], external=[], overrides=[],
            )
        ka_calls = []
        w2.running.clear()   # h2 上仅跑 1 个纯 CPU 任务剩 50 分钟（无 GPU 任务），验证不会为 h1 预约的整机独占任务闪停保活
        self._put_running(w2, "cpu2", "pb", [], t0=now - 600, est_min=60.0, vram=0.0, cpus=4)
        w2.keepalive = lambda need: ka_calls.append(bool(need))
        w1.keepalive = lambda need: None

        with mock.patch.object(self.m.measure, "query_gpus", side_effect=lambda **kw: [(0, "GPU-h1-0", 70000.0)]):
            w1.peer_t = 0
            w1.tick(w1.registry(), False)
        st1 = json.loads(Path(w1.p.status).read_text(encoding="utf-8"))
        self.assertEqual(len(st1.get("pool_holds") or ()), 1)
        self.assertEqual(st1["pool_holds"][0][1], "ex_h")
        self.assertEqual((st1.get("shared_room") or {}).get("nrun"), 1)

        # 重启接管：load_prev 恢复 pool_holds
        w1_new = self.hosts.worker("h1")
        self.assertEqual(w1_new.pool_holds, st1["pool_holds"])

        # h2 上 tick：由 h1 承接预约，h2 不写 excl_hold / pool_holds，且 keepalive(need_gpu=False) 不闪停保活
        with mock.patch.object(self.m.measure, "query_gpus", side_effect=lambda **kw: [(0, "GPU-h2-0", 70000.0)]):
            w2.peer_t = 0
            w2.tick(w2.registry(), False)
        st2 = json.loads(Path(w2.p.status).read_text(encoding="utf-8"))
        self.assertFalse(st2.get("pool_holds"))
        self.assertFalse((st2.get("room") or {}).get("holds"))
        self.assertEqual(ka_calls, [False])

    def test_missing_local_needs_and_row_blockers_excluded_from_hold_candidates(self):
        # Codex P2 回归：空闲主机 h1 缺失某行 needs= 且无法补齐的本地文件（真实 tick 状态 shared_lists[].take=true 但 waiting[].miss=true），
        # 在跑任务的主机 h2 具备该文件时，必须将 h1 排除出该行预约候选，由 h2 自己预约排空而不把 no_hold 挂给 h1；同清单另一行无缺失时仍可选 h1
        now = self.hosts.now()
        pool_hosts = ["h1", "h2"]
        w1, _ = self._setup_pool_worker("h1", pool_hosts, ngpus=1)
        w2, _ = self._setup_pool_worker("h2", pool_hosts, ngpus=1)
        need_path = str(self.d / "only_on_h2.bin")
        q = self._add_shared_queue("q_needs", "pa", [
            "# labmon: par=2",
            f"need_ex|sleep 10   # exclusive=host gpus=1 vram=10 est_min=20 needs={need_path}",
            "plain_ex|sleep 10   # exclusive=host gpus=1 vram=10 est_min=20",
        ])
        self._add_shared_queue("q_bg", "pb", ["long_other|sleep 10   # gpus=1 vram=10 est_min=40"])

        # h1 空闲但缺 need_path；h2 正在跑 20 分钟任务，且具备 need_path
        self._put_running(w2, "bg2", "pb", ["GPU-h2-0"], t0=now - 600, est_min=30.0)
        for w in (w1, w2):
            w.sample = lambda qs: None
            w.alive_job = lambda j: True
            w.gpu_now = lambda: []
            w.keepalive = lambda need: None

        # 先让 h1 跑真实 tick（need_path 不存在），核验真实状态：shared_lists[].take=True 且 waiting[].miss=True
        # 只让 need_ex 留在清单（用独立单行清单测完整 tick 排空行为）
        q1 = self._add_shared_queue("q_need1", "pa", [f"need_only|sleep 10   # exclusive=host gpus=1 vram=10 est_min=20 needs={need_path}"])
        with mock.patch.object(self.m.measure, "query_gpus", side_effect=lambda **kw: [(0, "GPU-h1-0", 81920.0)]):
            w1.peer_t = 0
            w1.tick([q1], False)
        st1 = json.loads(Path(w1.p.status).read_text(encoding="utf-8"))
        sl1 = next(s for s in st1.get("shared_lists") or () if s["root"] == q1["root"])
        self.assertTrue(sl1["take"])
        w_need1 = next(w for w in st1.get("waiting") or () if w.get("name") == "need_only")
        self.assertTrue(w_need1["miss"])
        list_pk1 = self.m.path_key(self.m.list_path(q1["root"], q1["jobs"]))
        self.assertFalse(self.m.host_can_hold(st1, "p1", "pa", list_pk1, "need_only"))
        # 同清单另一行未报 miss 时，host_can_hold 不误伤它
        self.assertTrue(self.m.host_can_hold(st1, "p1", "pa", list_pk1, "other_row"))

        # 切到 h2 视角：模拟 h2 本地有 need_path，跑真实 tick 读 h1 的真实 status.json
        Path(need_path).write_bytes(b"ok")
        launched_h2 = []
        orig_launch = w2.launch
        w2.launch = lambda r, cs: launched_h2.append(r["name"]) and None
        try:
            with mock.patch.object(self.m.measure, "query_gpus", side_effect=lambda **kw: [(0, "GPU-h2-0", 70000.0)]):
                w2.peer_t = 0
                w2.tick([q1, self._add_shared_queue("q_long2", "pb", ["long_other2|sleep 10   # gpus=1 vram=10 est_min=40"])], False)
        finally:
            w2.launch = orig_launch
        st2 = json.loads(Path(w2.p.status).read_text(encoding="utf-8"))
        # h2 必须排除缺文件的 h1，自己为 need_only 建立整机排空预约（excl_hold + pool_holds），并拦截长任务抢卡
        self.assertIn([list_pk1, "need_only"], st2.get("pool_holds") or [])
        self.assertTrue(any(v.get("cards") == ["*"] for v in ((st2.get("room") or {}).get("holds") or {}).values()))
        self.assertNotIn("long_other2", launched_h2)

        # 同类行级阻塞核验（held / dep / 清单级 name=None 阻塞均排除；普通资源等待不排除）
        pk_q = self.m.path_key(self.m.list_path(q["root"], q["jobs"]))
        base_st = dict(st1, shared_lists=[{"root": q["root"], "jobs": q["jobs"], "project": "pa", "pool": "p1", "take": True, "empty": False}], waiting=[])
        self.assertTrue(self.m.host_can_hold(base_st, "p1", "pa", pk_q, "plain_ex"))
        for bad_w in (
            {"kind": "queue", "root": q["root"], "queue": q["jobs"], "name": "plain_ex", "miss": True},
            {"kind": "queue", "root": q["root"], "queue": q["jobs"], "name": "plain_ex", "held": "deadline"},
            {"kind": "queue", "root": q["root"], "queue": q["jobs"], "name": "plain_ex", "dep": "wait"},
            {"kind": "queue", "root": q["root"], "queue": q["jobs"], "name": "plain_ex", "elsewhere": ["h9", "plain_ex"]},
            {"kind": "queue", "root": q["root"], "queue": q["jobs"], "name": None, "why": "已暂停"},
        ):
            self.assertFalse(self.m.host_can_hold(dict(base_st, waiting=[bad_w]), "p1", "pa", pk_q, "plain_ex"), bad_w)
        ok_w = {"kind": "queue", "root": q["root"], "queue": q["jobs"], "name": "plain_ex", "miss": False, "held": None, "dep": None}
        self.assertTrue(self.m.host_can_hold(dict(base_st, waiting=[ok_w]), "p1", "pa", pk_q, "plain_ex"))

    def test_host_ready_wait_unknown_preserves_known_cutoff_for_host_and_gpu(self):
        # Codex P2 回归：未知时长分支必须保留已知在跑任务的最早腾空时间与截止约束（cut），
        # 防止加入未知任务反而让已赶不上截止的主机从 None 变成 (1, 1) 抢走预约权（覆盖 exclusive=host 与多卡通用分支）
        now = self.hosts.now()

        def make_snap(jobs, *, ngpus=2, cut=None):
            room = self._make_peer_room(now, ngpus=ngpus, jobs=jobs, cut=cut)
            st = fake_status(
                t=now, shared_room=room,
                info={"os": "linux", "gpus": [{"i": i, "uuid": f"GPU-x-{i}", "total": 81920.0, "free": 81920.0, "name": "A100"} for i in range(ngpus)]},
                room={"other_cpu": None}, gpu_procs=[], external=[],
            )
            return self.m.room_run_snap(st, now)

        def make_req(*, ngpu=1, vram=10.0, excl=None, dur=10.0, cut_m=10.0):
            return {
                "key": "req1", "project": "pa", "name": "req1", "ngpu": ngpu, "vram": vram, "ram": 4.0, "cpus": 2,
                "src": "提示值", "ram_src": "提示值", "cpu_src": "提示值",
                "excl": excl, "tag": None, "hold": False, "dur": dur, "cut": cut_m, "allowed": None, "cards": float(ngpu),
            }

        # 1. exclusive=host：请求跑 10m、主机 30m 后截止；在跑 1 个 60m 已知任务 → None；再加 1 个未知任务仍必须是 None
        x_host = make_req(ngpu=1, excl="host", dur=10.0, cut_m=10.0)
        j_60m = [now - 600, now + 3600, "known_60m", [0], [10240.0], 4.0, 2.0, 1, None, None, 0, 0, []]
        j_15m = [now - 600, now + 900, "known_15m", [0], [10240.0], 4.0, 2.0, 1, None, None, 0, 0, []]
        j_unk = [now - 600, None, "unk_job", [1], [10240.0], 4.0, 2.0, 1, None, None, 0, 0, []]
        j_unk2 = [now - 600, None, "unk_job2", [0], [10240.0], 4.0, 2.0, 1, None, None, 0, 0, []]
        cut_30m = (now + 1800, False)

        self.assertIsNone(self.m.host_ready_wait(make_snap([j_60m], cut=cut_30m), x_host, now))
        self.assertIsNone(self.m.host_ready_wait(make_snap([j_60m, j_unk], cut=cut_30m), x_host, now))
        # 已知任务 15m + 请求 10m <= 30m 截止 → 可进未知档 (1, 1)
        self.assertEqual(self.m.host_ready_wait(make_snap([j_15m, j_unk], cut=cut_30m), x_host, now), (1, 1))
        # 配合 pool_hold_pick：h1（30m 截止 + 60m 已知 + 1 未知）淘汰，选出无截止但有 2 个未知任务的 h2
        w_h1 = self.m.host_ready_wait(make_snap([j_60m, j_unk], cut=cut_30m), x_host, now)
        w_h2 = self.m.host_ready_wait(make_snap([j_unk, j_unk2], cut=None), x_host, now)
        cands = {h: w for h, w in (("h1", w_h1), ("h2", w_h2)) if w is not None}
        self.assertEqual(self.m.pool_hold_pick(cands), "h2")

        # 2. 同模式通用多卡分支（exclusive=gpu 与非独占 2 卡大任务）：
        #    2 卡机 30m 截止，卡 0 跑 60m 已知，卡 1 跑未知：
        #    - 要 2 张卡（必须等卡 0 的 60m 任务，已过截止）→ None
        #    - 要 1 张卡（只要卡 1 的未知任务先结束即可放卡 1，赶得上截止）→ (1, 1)
        S_mix = make_snap([j_60m, j_unk], ngpus=2, cut=cut_30m)
        self.assertIsNone(self.m.host_ready_wait(S_mix, make_req(ngpu=2, excl="gpu", dur=10.0, cut_m=10.0), now))
        self.assertIsNone(self.m.host_ready_wait(S_mix, make_req(ngpu=2, vram=75.0, excl=None, dur=10.0, cut_m=10.0), now))
        self.assertEqual(self.m.host_ready_wait(S_mix, make_req(ngpu=1, excl="gpu", dur=10.0, cut_m=10.0), now), (1, 1))
        self.assertEqual(self.m.host_ready_wait(S_mix, make_req(ngpu=1, vram=75.0, excl=None, dur=10.0, cut_m=10.0), now), (1, 1))

        # 3. 已知任务超过 24h 推演视界 + 未知任务 → None
        j_25h = [now - 600, now + self.m.FORECAST_S + 3600, "known_25h", [0], [10240.0], 4.0, 2.0, 1, None, None, 0, 0, []]
        self.assertIsNone(self.m.host_ready_wait(make_snap([j_25h, j_unk], cut=None), x_host, now))


if __name__ == "__main__":
    unittest.main()

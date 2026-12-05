"""多项目 rebalance 全局联合规划单元测试（Issue #289）。"""
from __future__ import annotations

import unittest

from labmon import rebalance as RB

H = 3600
NOW = 1_700_000_000.0


def _offer(
    proj: str,
    src_host: str,
    *,
    src_end_h: float,
    step_h: float,
    n: int,
    free_h: float = 0.0,
    idle: bool = False,
    queue: str = "q.txt",
    root: str = "/proj",
    ngpu: int | None = None,
    excl: str | None = None,
    card_share: float | None = None,
    charge: float | None = None,
) -> dict:
    """构造一项 worker offer：原清单排到 NOW + src_end_h*H，每行耗时 step_h*H，挪前 k 行到目标机后在 free_h + k*step_h 完成。"""
    jobs = []
    for k in range(1, n + 1):
        there = NOW + (src_end_h - (k - 1) * step_h) * H
        rest = NOW + (src_end_h - k * step_h) * H
        end = NOW + (free_h + k * step_h) * H
        own = NOW + free_h * H
        item = {
            "host": src_host,
            "root": root,
            "queue": queue,
            "name": f"{proj}_j{n - k + 1}",
            "there": there,
            "rest": rest,
            "end": end,
            "own": own,
            "dep": False,
        }
        if ngpu is not None:
            item["ngpu"] = ngpu
        if excl is not None:
            item["excl"] = excl
        if card_share is not None:
            item["card_share"] = card_share
        if charge is not None:
            item["charge"] = charge * k
        jobs.append(item)
    return {
        "project": proj,
        "free": NOW + free_h * H,
        "ends": {f"{src_host}|{root}|{queue}": NOW + src_end_h * H},
        "jobs": jobs,
        "why": None,
        "stop": None,
        "idle": idle,
    }


def _host(
    hid: str,
    offers: list[dict],
    *,
    ngpus: int = 1,
    running: list[dict] | None = None,
    todo: list[dict] | None = None,
    share: dict | None = None,
    overrides: list[dict] | None = None,
    borrow_late: list[dict] | None = None,
    t: float = NOW,
) -> dict:
    st: dict = {
        "t": t,
        "offers": offers,
        "info": {"gpus": [{"i": i, "uuid": f"GPU-{hid}-{i}"} for i in range(ngpus)]},
        "running": list(running or []),
        "todo": list(todo or []),
    }
    if share is not None:
        st["share"] = share
    if overrides is not None:
        st["overrides"] = overrides
    e: dict = {"id": hid, "label": hid, "worker_up": True, "status": st}
    if borrow_late:
        e["borrow"] = {"late": borrow_late}
    return e


class GlobalRebalanceTest(unittest.TestCase):
    def test_single_project_unchanged(self):
        """单项目场景与原行为完全一致（零退化）。"""
        t1 = _host("t1", [_offer("pa", "o1", src_end_h=10, step_h=2, n=3, idle=True)])
        out = RB.suggest([t1], None, NOW)
        self.assertIn("pa", out)
        s = out["pa"]
        self.assertEqual(s["target"], "t1")
        # 挪 2 行：rest=6h, end=4h -> new=6h；挪 3 行：rest=4h, end=6h -> new=6h；选行少的 2 行
        self.assertEqual(len(s["jobs"]), 2)
        self.assertEqual(s["from"], NOW + 10 * H)
        self.assertEqual(s["to"], NOW + 6 * H)

    def test_focus_project_wins_idle_host_and_other_backs_off(self):
        """两项目同瞄 1 卡空机：有 focus 的项目优先拿满该机，低优项目因扣减后不再满足门槛而退让不报。"""
        # 两项目原处各 8h，每行 3h，挪 1 行到 t1 需 3h（原处剩 5h -> new=5h，早 3h >= 门槛 1h）
        # 当高优 pb 挪 1 行占掉 3h 后，pa 挪 1 行到 t1 变为 end=3h+3h=6h，原处剩 5h -> new=6h（早 2h）；
        # 若 pb 挪 2 行占掉 6h（src_end=10h, step=3h -> 挪 2 行 rest=4h, end=6h -> new=6h），
        # pa 原处 8h，挪 1 行到 t1 后 end=6h+3h=9h > 8h（恶化被拒）-> pa 不报撞车建议！
        o_pa = _offer("pa", "o1", src_end_h=8, step_h=3, n=2, idle=True)
        o_pb = _offer("pb", "o2", src_end_h=10, step_h=3, n=2, idle=True)
        t1 = _host("t1", [o_pa, o_pb], ngpus=1)
        sw = {"focus": {"pb": None}, "weight": {}, "owner": {}}
        out = RB.suggest([t1], None, NOW, sw=sw)
        self.assertEqual(out["pb"]["target"], "t1")
        self.assertEqual(len(out["pb"]["jobs"]), 2)
        self.assertNotIn("pa", out)

    def test_weight_priority_and_spillover_to_second_host(self):
        """两项目同瞄 1 卡空机 t1 且存在第二台空机 t2：高权重项目拿 t1，低优项目自动分流到 t2。"""
        # pb 权重 4，pa 权重 1；t1 对两者都更快（free=0h），t2 稍慢（free=1h）
        t1 = _host(
            "t1",
            [
                _offer("pa", "o1", src_end_h=10, step_h=3, n=2, free_h=0, idle=True),
                _offer("pb", "o2", src_end_h=10, step_h=3, n=2, free_h=0, idle=True),
            ],
            ngpus=1,
            share={"use": {"pa": 2.0, "pb": 2.0}, "weight": {"pa": 1, "pb": 4}},
        )
        t2 = _host(
            "t2",
            [
                _offer("pa", "o1", src_end_h=10, step_h=3, n=2, free_h=1, idle=False),
                _offer("pb", "o2", src_end_h=10, step_h=3, n=2, free_h=1, idle=False),
            ],
            ngpus=1,
        )
        sw = {"weight": {"pa": 1, "pb": 4}, "focus": {}, "owner": {}}
        out = RB.suggest([t1, t2], None, NOW, sw=sw)
        # pb（use/w = 0.5）优先于 pa（use/w = 2.0）：pb 拿 t1（6h），pa 看到 t1 被占 6h 后自动分流到 t2（7h）
        self.assertEqual(out["pb"]["target"], "t1")
        self.assertEqual(out["pa"]["target"], "t2")
        self.assertEqual(out["pa"]["to"], NOW + 7 * H)

    def test_cold_start_weight_tiebreaker(self):
        """冷启动无历史用量（use=0）时，fair_key 相同，权重更高者优先。"""
        o_pa = _offer("pa", "o1", src_end_h=8, step_h=3, n=2)
        o_pb = _offer("pb", "o2", src_end_h=10, step_h=3, n=2)
        t1 = _host("t1", [o_pa, o_pb], ngpus=1)
        sw = {"weight": {"pa": 1, "pb": 3}, "focus": {}, "owner": {}}
        out = RB.suggest([t1], None, NOW, sw=sw)
        self.assertIn("pb", out)
        self.assertNotIn("pa", out)

    def test_person_use_fair_order(self):
        """不同人之间按个人近期总用量（person_use）从小到大排序，低用量者的项目优先。"""
        # Alice 名下 pa1(use=10) + pa2(use=1) -> 个人总用量 11；Bob 名下 pb(use=4) -> 个人总用量 4
        # 即使 pa2 单项目用量(1) < pb(4)，但按人算 Bob(4) < Alice(11)，因此 pb 优先拿到 t1
        o_pa2 = _offer("pa2", "o1", src_end_h=8, step_h=3, n=2)
        o_pb = _offer("pb", "o2", src_end_h=10, step_h=3, n=2)
        t1 = _host("t1", [o_pa2, o_pb], ngpus=1, share={"use": {"pa1": 10.0, "pa2": 1.0, "pb": 4.0}, "weight": {}})
        sw = {"owner": {"pa1": "alice", "pa2": "alice", "pb": "bob"}, "weight": {}, "focus": {}}
        out = RB.suggest([t1], None, NOW, sw=sw)
        self.assertIn("pb", out)
        self.assertNotIn("pa2", out)

    def test_person_weights_scoped_by_target_pool_independent_of_report_order(self):
        """#455 回归：多池不同权重与池外共享机共存时，各目标机只应用所属池的人员权重，绝不受其他主机上报先后影响。"""
        # 用量相等：alice(10) 与 bob(10)；竞争同一目标机时，权重高者优先拿到该目标机的唯一槽位
        use = {"pa": 10.0, "pb": 10.0, "pc": 10.0, "pd": 10.0}
        sw = {"owner": {"pa": "alice", "pb": "bob", "pc": "alice", "pd": "bob"}, "weight": {}, "focus": {}}

        # 场景 A：池 p1（alice=3, bob=1）与池外机 h_out（无权重）共存；仅改变两机上报时刻 t，结果必须完全一致
        for t_p1, t_out in ((NOW, NOW + 30), (NOW + 30, NOW)):
            # 1 卡目标机，src_end_h=8, step_h=5, n=1：先选者挪 1 行占 5h（早 3h），后选者 5+5=10h > 8h 必然退出
            o_pa = _offer("z_a", "s1", src_end_h=8, step_h=5, n=1)
            o_pb = _offer("a_b", "s2", src_end_h=8, step_h=5, n=1)
            o_pc = _offer("z_c", "s3", src_end_h=8, step_h=5, n=1)
            o_pd = _offer("a_d", "s4", src_end_h=8, step_h=5, n=1)
            sw_a = {"owner": {"z_a": "alice", "a_b": "bob", "z_c": "alice", "a_d": "bob"}, "weight": {}, "focus": {}}
            use_a = {"z_a": 10.0, "a_b": 10.0, "z_c": 10.0, "a_d": 10.0}
            h1 = _host("h1", [o_pa, o_pb], ngpus=1, t=t_p1,
                       share={"use": use_a, "weight": {}, "person_weight": {"alice": 3.0}})
            h1["pool_id"] = "p1"
            h_out = _host("h_out", [o_pc, o_pd], ngpus=1, t=t_out,
                          share={"use": use_a, "weight": {}})
            out = RB.suggest([h1, h_out], None, NOW, sw=sw_a, scope_hosts=[], pool_map={})
            # h1 属于加权池（alice=3）：z_a(10/3) 必须赢过 ID 更小的 a_b(10/1)
            self.assertEqual(out.get("z_a", {}).get("target"), "h1", f"t_p1={t_p1}, t_out={t_out}")
            self.assertNotIn("a_b", out, f"t_p1={t_p1}, t_out={t_out}")
            # h_out 为池外机（无权重均分）：z_c(10/1) 与 a_d(10/1) 打平，ID 更小的 a_d 获胜，绝不被 h1 的 alice=3 污染
            self.assertEqual(out.get("a_d", {}).get("target"), "h_out", f"t_p1={t_p1}, t_out={t_out}")
            self.assertNotIn("z_c", out, f"t_p1={t_p1}, t_out={t_out}")

        # 场景 B：池 p1（alice=3）与池 p2（bob=3）与池外 h_out（均分，py 项目权重=2 压过 px=1）共存；
        # 无论哪台主机最后上报：p1 始终 pa1 赢、p2 始终 pb2 赢、h_out 始终不受两池权重污染
        sw_b = {
            "owner": {"pa1": "alice", "pb1": "bob", "pa2": "alice", "pb2": "bob", "px": "alice", "py": "bob"},
            "weight": {"px": 1, "py": 2},
            "focus": {},
        }
        use_b = {k: 10.0 for k in sw_b["owner"]}
        for ts in ((NOW + 30, NOW + 20, NOW + 10), (NOW + 10, NOW + 30, NOW + 20), (NOW + 10, NOW + 20, NOW + 30)):
            h1 = _host("h1", [_offer("pa1", "s1", src_end_h=8, step_h=5, n=1),
                              _offer("pb1", "s2", src_end_h=8, step_h=5, n=1)],
                       ngpus=1, t=ts[0], share={"use": use_b, "weight": {}, "person_weight": {"alice": 3.0}})
            h2 = _host("h2", [_offer("pa2", "s3", src_end_h=8, step_h=5, n=1),
                              _offer("pb2", "s4", src_end_h=8, step_h=5, n=1)],
                       ngpus=1, t=ts[1], share={"use": use_b, "weight": {}, "person_weight": {"bob": 3.0}})
            h3 = _host("h3", [_offer("px", "s5", src_end_h=8, step_h=5, n=1),
                              _offer("py", "s6", src_end_h=8, step_h=5, n=1)],
                       ngpus=1, t=ts[2], share={"use": use_b, "weight": {}})
            out = RB.suggest([h1, h2, h3], None, NOW, sw=sw_b, scope_hosts=[], pool_map={})
            self.assertEqual(out.get("pa1", {}).get("target"), "h1", f"ts={ts}")
            self.assertNotIn("pb1", out, f"ts={ts}")
            self.assertEqual(out.get("pb2", {}).get("target"), "h2", f"ts={ts}")
            self.assertNotIn("pa2", out, f"ts={ts}")
            # h3 池外均分（alice=10/1 == bob=10/1），次级按项目用量/权重：py(10/2=5) < px(10/1=10)，故 py 稳赢
            self.assertEqual(out.get("py", {}).get("target"), "h3", f"ts={ts}")
            self.assertNotIn("px", out, f"ts={ts}")

        # 场景 C：通过 pool_map 配置池级 member_weights（覆盖生产路径 _host_person_weights 的 pm 分支）
        import tempfile
        from unittest import mock
        from labmon import fleet as F, fleetboot as FB, users as U
        with tempfile.TemporaryDirectory() as td, mock.patch.dict("os.environ", {"LABMON_STATE": td}):
            FB.set_person("BOSS", create=True, roster_only=True)
            FB.set_person("AMY", create=True, roster_only=True)
            FB.set_person("BOB", create=True, roster_only=True)
            U.add("boss", "admin", "cli", person="BOSS")
            U.add("amy", "user", "boss", person="AMY")
            U.add("bob", "user", "boss", person="BOB")
            ka, kb = F.share_key("AMY"), F.share_key("BOB")
            pm = {
                "p1": {"id": "p1", "hosts": ["h1"], "members": ["amy", "bob"], "member_weights": {"amy": 3}},
                "p2": {"id": "p2", "hosts": ["h2"], "members": ["amy", "bob"], "member_weights": {"bob": 3}},
            }
            sw_c = {"owner": {"za": ka, "ab": kb, "pa2": ka, "pb2": kb, "zc": ka, "ad": kb}, "weight": {}, "focus": {}}
            use_c = {k: 10.0 for k in sw_c["owner"]}
            h1 = _host("h1", [_offer("za", "s1", src_end_h=8, step_h=5, n=1),
                              _offer("ab", "s2", src_end_h=8, step_h=5, n=1)],
                       ngpus=1, t=NOW, share={"use": use_c, "weight": {}})
            h1["pool_id"] = "p1"
            h2 = _host("h2", [_offer("pa2", "s3", src_end_h=8, step_h=5, n=1),
                              _offer("pb2", "s4", src_end_h=8, step_h=5, n=1)],
                       ngpus=1, t=NOW + 10, share={"use": use_c, "weight": {}})
            h2["pool_id"] = "p2"
            h3 = _host("h3", [_offer("zc", "s5", src_end_h=8, step_h=5, n=1),
                              _offer("ad", "s6", src_end_h=8, step_h=5, n=1)],
                       ngpus=1, t=NOW + 20, share={"use": use_c, "weight": {}})
            out_c = RB.suggest([h1, h2, h3], None, NOW, sw=sw_c, scope_hosts=[], pool_map=pm)
            self.assertEqual(out_c.get("za", {}).get("target"), "h1")
            self.assertNotIn("ab", out_c)
            self.assertEqual(out_c.get("pb2", {}).get("target"), "h2")
            self.assertNotIn("pa2", out_c)
            self.assertEqual(out_c.get("ad", {}).get("target"), "h3")
            self.assertNotIn("zc", out_c)
            # [fleet] 配置有错时降级 fcfg=None 照常完成建议，不抛 ConfigError
            with mock.patch.object(F, "conf", side_effect=RB.ConfigError("bad fleet")):
                out_bad = RB.suggest([h1, h2, h3], None, NOW, sw=sw_c, scope_hosts=[], pool_map=pm)
            self.assertEqual(out_bad.get("za", {}).get("target"), "h1")

    def test_idle_cleared_after_high_priority_takes_host(self):
        """目标机原本 idle 被高优项目占掉后，低优项目不再按 idle 放宽门槛误报（#671 PR3 起没有吃不满的 room 放宽）。"""
        # idle 放宽门槛（整批被原处另一条长清单撑到 20h 无法提前，单项目靠 idle 按行比成立）
        o_pb = _offer("pb", "o2", src_end_h=10, step_h=3, n=2, idle=True)
        o_pa_idle = _offer("pa", "o1", src_end_h=8, step_h=2, n=1, idle=True)
        o_pa_idle["ends"]["o1|/proj|long.txt"] = NOW + 20 * H  # 撑住整批 f=20h，只能走 _idle_gain
        t_idle = _host("t_idle", [o_pa_idle, o_pb], ngpus=1)
        out_idle = RB.suggest([t_idle], None, NOW, sw={"focus": {"pb": None}})
        self.assertEqual(out_idle["pb"]["target"], "t_idle")
        self.assertNotIn("pa", out_idle)

    def test_multi_gpu_host_allows_parallel_projects_up_to_cap(self):
        """2 卡空机允许前 2 个项目各自占 1 张卡不互相阻塞，第 3 个项目才看到排队平移。"""
        offers = [
            _offer("pa", "o1", src_end_h=10, step_h=3, n=2, idle=True),
            _offer("pb", "o2", src_end_h=10, step_h=3, n=2, idle=True),
            _offer("pc", "o3", src_end_h=8, step_h=3, n=2, idle=True),
        ]
        t2g = _host("t2g", offers, ngpus=2)
        out = RB.suggest([t2g], None, NOW)
        # 无 share 时按项目 ID 排序：pa, pb, pc
        # pa 占槽 0 (6h)，pb 占槽 1 (6h)，pc 看到 min(slots)=6h -> end=9h > 8h 被拒
        self.assertEqual(out["pa"]["target"], "t2g")
        self.assertEqual(out["pb"]["target"], "t2g")
        self.assertNotIn("pc", out)

    def test_fallback_to_project_id_without_share_or_sw(self):
        """无 share 与 sw 时稳定回退按项目 ID 排序。"""
        o_pa = _offer("pa", "o1", src_end_h=10, step_h=3, n=2)
        o_pb = _offer("pb", "o2", src_end_h=8, step_h=3, n=2)
        t1 = _host("t1", [o_pb, o_pa], ngpus=1)
        out = RB.suggest([t1], None, NOW)
        self.assertIn("pa", out)
        self.assertNotIn("pb", out)

    def test_stick_hysteresis_yields_when_prev_target_filled(self):
        """上一轮目标机 t1 被高优项目占满后，低优项目不会因 STICK_S 强粘 t1，而是改选 t2。"""
        t1 = _host(
            "t1",
            [
                _offer("pa", "o1", src_end_h=8, step_h=3, n=2),
                _offer("pb", "o2", src_end_h=10, step_h=3, n=2),
            ],
            ngpus=1,
        )
        t2 = _host(
            "t2",
            [_offer("pa", "o1", src_end_h=8, step_h=3, n=2, free_h=0.5)],
            ngpus=1,
        )
        prev = {"pa": {"key": "rebalance:pa:t1:o1/q.txt/pa_j2", "target": "t1"}}
        out = RB.suggest([t1, t2], prev, NOW, sw={"focus": {"pb": None}})
        self.assertEqual(out["pb"]["target"], "t1")
        self.assertEqual(out["pa"]["target"], "t2")

    def test_borrow_cut_compatible_with_spillover(self):
        """两项目同时被借用截止挡住时，高优优先选 t1，低优自动分流到 t2，各自保留 cut 字段。"""
        o_host = _host(
            "o_guest",
            [],
            todo=[
                {"project": "pa", "root": "/proj", "queue": "qa.txt", "jobs": ["pa_j1", "pa_j2"]},
                {"project": "pb", "root": "/proj", "queue": "qb.txt", "jobs": ["pb_j1", "pb_j2"]},
            ],
            borrow_late=[
                {"root": "/proj", "queue": "qa.txt"},
                {"root": "/proj", "queue": "qb.txt"},
            ],
        )
        t1 = _host(
            "t1",
            [
                _offer("pa", "o_guest", src_end_h=10, step_h=3, n=2, queue="qa.txt"),
                _offer("pb", "o_guest", src_end_h=10, step_h=3, n=2, queue="qb.txt"),
            ],
            ngpus=1,
        )
        t2 = _host(
            "t2",
            [_offer("pa", "o_guest", src_end_h=10, step_h=3, n=2, free_h=1, queue="qa.txt")],
            ngpus=1,
        )
        out = RB.suggest([o_host, t1, t2], None, NOW, sw={"focus": {"pb": None}})
        self.assertEqual(out["pb"]["target"], "t1")
        self.assertEqual(out["pb"]["cut"], ["o_guest|/proj|qb.txt"])
        self.assertEqual(out["pa"]["target"], "t2")
        self.assertEqual(out["pa"]["cut"], ["o_guest|/proj|qa.txt"])

    def test_reverse_direction_suppressed_within_cooldown(self):
        """#297/#545：A→B 发出后 30 分钟内（含中间有一轮无建议）抑制反向 B→A，超过 REV_COOL_S 后恢复。"""
        hb = _host("B", [_offer("pa", "A", src_end_h=10, step_h=2, n=3, idle=True)])
        out1 = RB.suggest([hb], None, NOW)
        self.assertEqual(out1["pa"]["target"], "B")
        self.assertEqual(out1["pa"]["dirs"], [{"src": ["A"], "dst": "B", "t": NOW}])

        # 中间一轮风平浪静无建议：dirs 仍延续保留，且不含 key/text/why
        out_quiet = RB.suggest([_host("A", []), _host("B", [])], out1, NOW + 300)
        self.assertNotIn("key", out_quiet.get("pa", {}))
        self.assertEqual(out_quiet["pa"]["dirs"][0]["dst"], "B")

        # 10 分钟后出现反向 B→A：被抑制（无 key/text），dirs 仍保留
        ha = _host("A", [_offer("pa", "B", src_end_h=10, step_h=2, n=3, idle=True)])
        out2 = RB.suggest([ha], out_quiet, NOW + 600)
        self.assertNotIn("key", out2.get("pa", {}))
        self.assertNotIn("text", out2.get("pa", {}))
        self.assertEqual(out2["pa"]["dirs"][0]["dst"], "B")

        # 超过 REV_COOL_S（30 分钟）后反向 B→A 正常放行
        out3 = RB.suggest([ha], out2, NOW + RB.REV_COOL_S)
        self.assertEqual(out3["pa"]["target"], "A")
        self.assertEqual(out3["pa"]["dirs"], [{"src": ["B"], "dst": "A", "t": NOW + RB.REV_COOL_S}])

    def test_reverse_cooldown_allows_non_reverse_and_borrow_cut(self):
        """#297/#545：冷却期内非反向（A→C）及 borrow_cut 紧急抢救均不受抑制（同机挪法 #671 PR3 起没有了）。"""
        hb = _host("B", [_offer("pa", "A", src_end_h=10, step_h=2, n=3, idle=True)])
        out1 = RB.suggest([hb], None, NOW)
        self.assertEqual(out1["pa"]["target"], "B")

        # 非反向：B→C 允许
        hc = _host("C", [_offer("pa", "B", src_end_h=10, step_h=2, n=3, idle=True)])
        out_c = RB.suggest([hc], out1, NOW + 300)
        self.assertEqual(out_c["pa"]["target"], "C")

        # borrow_cut 紧急抢救：B 马上要还卡，允许立即反向 B→A
        hb_late = _host(
            "B",
            [],
            todo=[{"project": "pa", "root": "/proj", "queue": "q.txt", "jobs": ["pa_j1", "pa_j2", "pa_j3"]}],
            borrow_late=[{"root": "/proj", "queue": "q.txt"}],
        )
        ha_cut = _host("A", [_offer("pa", "B", src_end_h=10, step_h=2, n=3, idle=True)])
        out_cut = RB.suggest([hb_late, ha_cut], out1, NOW + 300)
        self.assertEqual(out_cut["pa"]["target"], "A")
        self.assertEqual(out_cut["pa"]["cut"], ["B|/proj|q.txt"])

    def test_reverse_suppression_does_not_block_other_projects_in_joint_plan(self):
        """#297 × #289：高优项目反向 B→A 被抑制时，不占用 A 的槽位，低优项目仍可正常挪入 A。"""
        hb = _host("B", [_offer("pb", "A", src_end_h=10, step_h=3, n=2, idle=True)])
        prev = RB.suggest([hb], None, NOW)
        self.assertEqual(prev["pb"]["target"], "B")

        ha = _host(
            "A",
            [
                _offer("pb", "B", src_end_h=10, step_h=3, n=2, idle=True),
                _offer("pa", "C", src_end_h=8, step_h=3, n=2, idle=True),
            ],
            ngpus=1,
        )
        out = RB.suggest([ha], prev, NOW + 300, sw={"focus": {"pb": None}})
        self.assertNotIn("key", out.get("pb", {}))
        self.assertEqual(out["pa"]["target"], "A")

    def test_guest_stuck_bypasses_reverse_cooldown_and_mentions_blocked_downstream(self):
        """#333：借用机持续 guest_block 受阻时豁免反向冷却，且关键上游挪法文案明确指出挡住下游依赖任务数。"""
        hb = _host("B", [_offer("pa", "A", src_end_h=10, step_h=2, n=2, idle=True)])
        prev = RB.suggest([hb], None, NOW)
        self.assertEqual(prev["pa"]["target"], "B")

        # 5 分钟后借用机 B 持续 guest_block 受阻，且队尾 u1 挡住了下游 30 个依赖任务
        hb_stuck = _host(
            "B",
            [],
            todo=[{"project": "pa", "root": "/proj", "queue": "q.txt", "jobs": ["u1"]}],
        )
        hb_stuck["status"]["guest"] = {"stuck": True, "block": "借来的主机：内存超预留，暂不放行", "stuck_gpus": [], "stuck_since": NOW - 700}
        hb_stuck["status"]["plan"] = {
            "lanes": [{"kind": "queue", "root": "/proj", "queue": "q.txt", "project": "pa", "jobs": [], "stuck": "借来的主机：内存超预留，暂不放行", "stuck_dep": None}]
        }
        off_a = {
            "project": "pa",
            "free": NOW,
            "ends": {"B|/proj|q.txt": None},
            "jobs": [
                {
                    "host": "B",
                    "root": "/proj",
                    "queue": "q.txt",
                    "name": "u1",
                    "there": None,
                    "rest": 0,
                    "end": NOW + 1800,
                    "own": NOW,
                    "dep": False,
                    "blocks": [f"down_{i}" for i in range(30)],
                    "blocks_n": 30,
                }
            ],
            "why": None,
            "stop": None,
            "idle": True,
        }
        ha = _host("A", [off_a], ngpus=1)
        out = RB.suggest([hb_stuck, ha], prev, NOW + 300)
        self.assertEqual(out["pa"]["target"], "A")
        self.assertIn("它挡住了下游 30 个依赖任务", out["pa"]["text"])

    def test_dep_chain_wakes_detects_blocked_upstream_and_respects_free_capacity(self):
        """#333：上游卡在持续受阻借用机/掉线/drain 导致下游 after= 链路空等，且集群有空位时生成 dep_blocked wake；无空位或纯串行不误报。"""
        from labmon import waits as WT

        hb_stuck = _host(
            "B",
            [],
            todo=[{"project": "pa", "root": "/proj", "queue": "up.txt", "jobs": ["u1"]}],
        )
        hb_stuck["status"]["guest"] = {"stuck": True, "block": "借来的主机：内存超预留，暂不放行", "stuck_gpus": [], "stuck_since": NOW - 700}
        hb_stuck["status"]["plan"] = {
            "lanes": [{"kind": "queue", "root": "/proj", "queue": "up.txt", "project": "pa", "jobs": [], "stuck": "借来的主机：内存超预留，暂不放行", "stuck_dep": None}]
        }
        # 自用机 A 上有汇总任务 s1 after=u1，后面串行跟着 s2..s30（共 30 个受阻下游）
        hc_down = _host(
            "A",
            [],
            ngpus=1,
            running=[{"name": "busy0", "gpus": ["G0"]}],
            todo=[{
                "project": "pa",
                "root": "/proj",
                "queue": "down.txt",
                "jobs": [f"s{i}" for i in range(1, 31)],
                "deps": {"s1": [["pa", "u1"]]},
            }],
        )
        # 无空闲机且无 rebalance 跨机建议时：不发 dep_blocked
        self.assertEqual(RB.dep_chain_wakes([hb_stuck, hc_down], {}, NOW), [])

        # 有第三台空闲机 C 时：穿透识别全部 30 个下游并定向唤醒 pa
        hc_free = _host("C", [], ngpus=2, running=[])
        wakes = RB.dep_chain_wakes([hb_stuck, hc_down, hc_free], {}, NOW)
        self.assertEqual(len(wakes), 1)
        w = wakes[0]
        self.assertEqual(w["key"], "dep_blocked:pa:B:u1")
        self.assertEqual(w["projects"], ["pa"])
        self.assertIn("30 个下游任务", w["msg"])
        self.assertIn("C", w["msg"])

        # waits._wakes 定向给 pa，不唤醒无关项目 pb
        import json
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            ov = Path(td) / "snapshot.json"
            ov.write_text(json.dumps({"wake": wakes}))
            self.assertIn("dep_blocked:pa:B:u1", WT._wakes("pa", {"A"}, overview=ov))
            self.assertNotIn("dep_blocked:pa:B:u1", WT._wakes("pb", {"A"}, overview=ov))

        # 源机掉线（health.down）同样能穿透唤醒
        hb_down = _host(
            "B",
            [],
            todo=[{"project": "pa", "root": "/proj", "queue": "up.txt", "jobs": ["u1"]}],
        )
        hb_down["health"] = {"state": "down", "since": NOW - 600}
        wakes_down = RB.dep_chain_wakes([hb_down, hc_down, hc_free], {}, NOW)
        self.assertEqual(len(wakes_down), 1)
        self.assertIn("主机掉线", wakes_down[0]["msg"])

        # 纯串行清单（无 after= 依赖）不误报 dep_blocked
        hb_serial = _host(
            "B",
            [],
            todo=[{"project": "pa", "root": "/proj", "queue": "up.txt", "jobs": ["u1", "u2", "u3"]}],
        )
        hb_serial["status"]["guest"] = {"stuck": True, "block": "借来的主机：内存超预留，暂不放行"}
        self.assertEqual(RB.dep_chain_wakes([hb_serial, hc_free], {}, NOW), [])


class PoolToExternalRebalanceTest(unittest.TestCase):
    """池内主机上的清单向同共享盘池外可用主机（含借用机）的只读分流建议按借用项目与可用范围过滤（Issue #498；#671 PR4a 起池里的共享清单不出挪法，这里是池内主机上自己登记的清单）。"""

    def test_to_worker_emits_pool_id_only_for_pool_hosts(self):
        """overview._to_worker 为池内主机下发 sched.json.pool，池外自用机/借用机/standalone/member_auto 均不下发。"""
        from unittest import mock
        from labmon import overview as OV

        pm = {"a100": {"id": "a100", "label": "A100", "hosts": ["p1"], "active_hosts": ["p1"], "exclusive": True, "member_weights": {}}}
        with mock.patch.object(OV, "user_hosts", return_value=[]):
            _, for_host = OV._to_worker([], NOW, {"pool": "stale"}, pool_map=pm)
        # 池内主机：即使未配 member_weights 也下发 pool="a100"
        out_pool = for_host({"id": "p1"})
        self.assertEqual(out_pool["sched.json"].get("pool"), "a100")
        # 池外自用机：不下发 pool，且清除 sw 残留键
        out_ext = for_host({"id": "ext1"})
        self.assertNotIn("pool", out_ext["sched.json"])
        # 借用机：不在 pool_map["hosts"]，不下发 pool
        out_borrow = for_host({"id": "b1", "borrow": {"for": ["pa"]}})
        self.assertNotIn("pool", out_borrow["sched.json"])
        # standalone 与 member_auto：绝不下发 pool
        out_st = for_host({"id": "p1", "standalone": True})
        self.assertNotIn("pool", out_st["sched.json"])
        out_ma = for_host({"id": "p1", "member_auto": True})
        self.assertNotIn("pool", out_ma["sched.json"])

    def test_pool_rebalance_respects_borrow_for_external_host_and_member_isolation(self):
        """真实上游集成：复用真实 users 账号与 projects.compute_scope，验证 borrow.for 命中/不命中、池外自用机可用、普通池成员严格隔离。"""
        import os
        import tempfile
        from pathlib import Path
        from unittest import mock
        from labmon import fleetboot as FB, projects as PJ, users as U

        with tempfile.TemporaryDirectory() as td, mock.patch.dict(
            os.environ,
            {"LABMON_STATE": str(Path(td) / "state"), "LABMON_HOSTS": str(Path(td) / "hosts.toml"),
             "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1"},
        ), mock.patch("labmon.lease.primary", return_value=True):
            for p in ("ADMIN", "ALICE"):
                FB.set_person(p, create=True, roster_only=True)
            U.add("admin", "admin", "test", person="ADMIN")
            U.add("alice", "user", "test", person="ALICE")
            PJ.put_config("pa", 'id = "pa"\ntitle = "PA"\n', owner="admin")
            PJ.put_config("p_alice", 'id = "p_alice"\ntitle = "PA_ALICE"\n', owner="alice")

            pm = {
                "a100": {
                    "id": "a100",
                    "host_id": "pool:a100",
                    "label": "A100 池",
                    "hosts": ["p1", "p2"],
                    "active_hosts": ["p1", "p2"],
                    "exclusive": True,
                    "members": ["alice"],
                }
            }
            scope_hosts = [
                {"id": "p1", "label": "p1"},
                {"id": "p2", "label": "p2"},
                {"id": "ext1", "label": "ext1"},
                {"id": "b1", "label": "借用机b1", "borrow": {"for": ["pa"], "since": NOW}},
                {"id": "b2", "label": "借用机b2", "borrow": {"for": ["pb"], "since": NOW}},
                {"id": "b_any", "label": "借用机不限", "borrow": {"since": NOW}},
            ]

            # 1) borrow.for 命中 pa 的借用机 b1 产出建议；borrow.for 仅含 pb 的 b2 被过滤
            hp1 = _host("p1", [], todo=[
                {"project": "pa", "root": "/proj", "queue": "q.txt", "jobs": ["pa_j1", "pa_j2", "pa_j3"]},
                {"project": "p_alice", "root": "/proj_alice", "queue": "q.txt", "jobs": ["p_alice_j1", "p_alice_j2", "p_alice_j3"]},
            ])
            hb1 = _host("b1", [_offer("pa", "p1", src_end_h=10, step_h=2, n=3, idle=True)])
            hb1["label"] = "借用机b1"
            hb1["borrow"] = {"for": ["pa"], "since": NOW}
            hb2 = _host("b2", [_offer("pa", "p1", src_end_h=10, step_h=2, n=3, idle=True)])
            hb2["borrow"] = {"for": ["pb"], "since": NOW}

            out_b2_only = RB.suggest([hp1, hb2], None, NOW, scope_hosts=scope_hosts, pool_map=pm)
            self.assertNotIn("pa", out_b2_only)

            out_b1 = RB.suggest([hp1, hb1, hb2], None, NOW, scope_hosts=scope_hosts, pool_map=pm)
            self.assertIn("pa", out_b1)
            self.assertEqual(out_b1["pa"]["target"], "b1")
            self.assertIn("labmon worker add b1 /proj 新清单 --project pa", out_b1["pa"]["text"])

            # 2) 池外自用机 ext1 对管理员项目 pa 产出分流建议
            hext = _host("ext1", [_offer("pa", "p1", src_end_h=10, step_h=2, n=3, idle=True)])
            out_ext = RB.suggest([hp1, hext], None, NOW, scope_hosts=scope_hosts, pool_map=pm)
            self.assertIn("pa", out_ext)
            self.assertEqual(out_ext["pa"]["target"], "ext1")
            self.assertIn("labmon worker add ext1 /proj 新清单 --project pa", out_ext["pa"]["text"])

            # 3) 普通池成员 alice 的项目 p_alice 绝不收到管理员借用机 b_any（即使未设 borrow.for）或无权自用机 ext1 的建议
            hb_any = _host("b_any", [_offer("p_alice", "p1", src_end_h=10, step_h=2, n=3, idle=True, root="/proj_alice")])
            hb_any["borrow"] = {"since": NOW}
            hext_alice = _host("ext1", [_offer("p_alice", "p1", src_end_h=10, step_h=2, n=3, idle=True, root="/proj_alice")])
            out_alice = RB.suggest([hp1, hb_any, hext_alice], None, NOW, scope_hosts=scope_hosts, pool_map=pm)
            self.assertNotIn("p_alice", out_alice)

    def test_no_moves_between_pool_and_borrowed_claimers(self):
        """#671：借来的主机 b 与池成员 p1 都在逐行认领 pa 在池 a100 里的共享清单（状态 shared_lists）时，两台之间不出挪法（去处在开跑时由真放行定），
        免得 b 的行挪到池里、池里的又建议挪回 b 来回挪；b 约定前跑不完（borrow.late，urgent）的照旧给出抢救建议；b 不领这个池时照旧。
        改前没有这条：p1 ← b 的建议照出。"""
        pm = {"a100": {"id": "a100", "host_id": "pool:a100", "label": "A100", "hosts": ["p1"], "active_hosts": ["p1"], "exclusive": False}}
        scope_hosts = [{"id": "p1"}, {"id": "b"}]
        sl = [{"root": "/s", "jobs": "jobs/s.txt", "pool": "a100", "project": "pa"}]

        def hosts(*, b_claims=True, late=False):
            hp1 = _host("p1", [_offer("pa", "b", src_end_h=10, step_h=2, n=3, idle=True)])
            hb = _host("b", [], todo=[{"project": "pa", "root": "/proj", "queue": "q.txt", "jobs": ["pa_j1", "pa_j2", "pa_j3"]}],
                       borrow_late=[{"root": "/proj", "queue": "q.txt"}] if late else None)
            hb.setdefault("borrow", {}).update({"for": ["pa"], "since": NOW})
            hp1["status"]["shared_lists"] = sl
            if b_claims:
                hb["status"]["shared_lists"] = sl
            return [hp1, hb]

        self.assertIn("pa", RB.suggest(hosts(b_claims=False), None, NOW, scope_hosts=scope_hosts, pool_map=pm))
        self.assertNotIn("pa", RB.suggest(hosts(), None, NOW, scope_hosts=scope_hosts, pool_map=pm))
        self.assertIn("pa", RB.suggest(hosts(late=True), None, NOW, scope_hosts=scope_hosts, pool_map=pm))
        drain = hosts()
        drain[1]["status"]["shared_lists"] = [dict(sl[0], drain=True)]                 # 归还阶段只收尾、不再领：不算在领
        self.assertIn("pa", RB.suggest(drain, None, NOW, scope_hosts=scope_hosts, pool_map=pm))
        self.assertEqual(RB._claim_split(hosts(), {"p1": "a100"}), {"pa": {"a100": {"p1", "b"}}})
        self.assertEqual(RB._claim_split([hosts()[0]], {"p1": "a100"}), {"pa": {}})   # 只有池内成员在领：不算

    def test_dep_chain_wakes_exclusive_pool_uses_pool_entry(self):
        """dep_chain_wakes 目标属于独占共有池时，统一引导向 pool:<id> 下单（queue new / queue move），不诱导直投物理机。"""
        hb_down = {
            "id": "b1", "label": "借用机b1", "worker_up": False, "health": {"state": "down"},
            "status": {"running": [], "todo": [{"project": "pa", "root": "/proj", "queue": "q.txt", "jobs": ["u1"]}]},
        }
        hc_wait = {
            "id": "c1", "label": "c1", "worker_up": True,
            "status": {
                "info": {"gpus": [{"uuid": "g0"}]},
                "running": [{"root": "/proj", "queue": "q_run.txt", "name": "busy0", "gpus": ["g0"]}],
                "todo": [{"project": "pa", "root": "/proj", "queue": "q_down.txt", "jobs": ["d1"], "deps": {"d1": [["pa", "u1"]]}}],
            },
        }
        hp_free = {
            "id": "p2", "label": "池机p2", "worker_up": True, "pool_id": "demo", "pool_exclusive": True,
            "status": {"info": {"gpus": [{"uuid": "g1"}]}, "running": [], "todo": []},
        }
        # 1) 无既有跨机 rebalance 建议：引导 queue new pool:demo + queue move --to pool:demo:新清单.txt
        w1 = RB.dep_chain_wakes([hb_down, hc_wait, hp_free], {}, NOW)
        self.assertEqual(len(w1), 1)
        self.assertIn("算力池 pool:demo", w1[0]["msg"])
        self.assertIn("labmon queue new pool:demo 新清单.txt --env-from q.txt --root /proj --project pa", w1[0]["msg"])
        self.assertIn("labmon queue move --to pool:demo:新清单.txt", w1[0]["msg"])
        self.assertNotIn("labmon worker add p2", w1[0]["msg"])

        # 2) 已有跨机 rebalance 建议指向独占池主机 p2：文案明确指向算力池 pool:demo
        w2 = RB.dep_chain_wakes([hb_down, hc_wait, hp_free], {"pa": {"target": "p2"}}, NOW)
        self.assertEqual(len(w2), 1)
        self.assertIn("指向算力池 pool:demo（池内 池机p2 有空）", w2[0]["msg"])

        # 3) 快照主机项未填 pool_id/pool_exclusive 时，经共用 _pool_maps 从 pool_map 解析仍与 suggest() 口径一致
        hp_cfg_only = {
            "id": "p2", "label": "池机p2", "worker_up": True,
            "status": {"info": {"gpus": [{"uuid": "g1"}]}, "running": [], "todo": []},
        }
        pm_cfg = {"demo": {"id": "demo", "host_id": "pool:demo", "label": "Demo", "hosts": ["p2"], "active_hosts": ["p2"], "exclusive": True}}
        w3 = RB.dep_chain_wakes([hb_down, hc_wait, hp_cfg_only], {}, NOW, pool_map=pm_cfg)
        self.assertEqual(len(w3), 1)
        self.assertIn("labmon queue new pool:demo 新清单.txt --env-from q.txt --root /proj --project pa", w3[0]["msg"])
        self.assertNotIn("labmon worker add p2", w3[0]["msg"])

    def test_cpu_only_idle_borrow_host_produces_pool_rebalance(self):
        """纯 CPU 空闲借用机（ngpus=0）对共有池纯 CPU 排队清单正常产出分流建议。"""
        pm = {"a100": {"id": "a100", "host_id": "pool:a100", "label": "A100", "hosts": ["p1"], "active_hosts": ["p1"], "exclusive": True}}
        scope_hosts = [{"id": "p1"}, {"id": "b_cpu", "borrow": {"for": ["pc"]}}]
        hb_cpu = _host("b_cpu", [_offer("pc", "p1", src_end_h=8, step_h=2, n=2, idle=True)], ngpus=0)
        hb_cpu["borrow"] = {"for": ["pc"]}
        out = RB.suggest([hb_cpu], None, NOW, scope_hosts=scope_hosts, pool_map=pm)
        self.assertIn("pc", out)
        self.assertEqual(out["pc"]["target"], "b_cpu")
        self.assertIn("labmon worker add b_cpu /proj 新清单 --project pc", out["pc"]["text"])

class RebalanceBoundary545Test(unittest.TestCase):
    """Issue #545：多用户算力池仲裁虚拟用量累加、多卡扣槽与 cutoff、机主优先位、compute_scope、:est 滞回、3 机环路冷却。"""

    def test_virtual_usage_accumulation_and_cold_start_weight(self):
        """#545-1：冷启动 use=0 时高权重用户先拿第 1 台空机，累加虚拟卡·时后第 2 台自动让给其他用户，第 3 台再按 2:1 权重回到高权重用户。"""
        # alice（权重 2）有 pa1/pa2，bob（权重 1）有 pb1；初始 use 全为 0，三台单卡空机 t1/t2/t3
        sw = {
            "owner": {"pa1": "alice", "pa2": "alice", "pb1": "bob"},
            "person_weight": {"alice": 2.0, "bob": 1.0},
            "weight": {},
            "focus": {},
        }
        # 每台空机均可承接 pa1/pa2/pb1，每个项目挪 1 行耗时 3h（3 卡·时），原处 6h 完工：
        # 平移 3h 后 end=6h 无收益会退让，因此每台单卡空机只能被 1 个项目抢到
        def make_t(hid):
            return _host(
                hid,
                [
                    _offer("pa1", "o1", src_end_h=6, step_h=3, n=1, idle=True),
                    _offer("pa2", "o2", src_end_h=6, step_h=3, n=1, idle=True),
                    _offer("pb1", "o3", src_end_h=6, step_h=3, n=1, idle=True),
                ],
                ngpus=1,
                share={"use": {}, "weight": {}},
            )

        # 2 台空机：alice 拿 1 台、bob 拿 1 台，单人多项目不再垄断 2 台空机
        out2 = RB.suggest([make_t("t1"), make_t("t2")], None, NOW, sw=sw)
        alice_t = [out2[p]["target"] for p in ("pa1", "pa2") if p in out2 and out2[p].get("target")]
        self.assertEqual(len(alice_t), 1)
        self.assertIn("pb1", out2)
        self.assertIsNotNone(out2["pb1"].get("target"))
        self.assertNotEqual(out2["pb1"]["target"], alice_t[0])

        # 3 台空机：第 1 台给 alice（冷启动高权重），第 2 台给 bob（use=0 < 3/2=1.5），第 3 台 bob 变 3/1=3 > alice 3/2=1.5 回到 alice
        out3 = RB.suggest([make_t("t1"), make_t("t2"), make_t("t3")], None, NOW, sw=sw)
        self.assertEqual(len({out3["pa1"]["target"], out3["pa2"]["target"], out3["pb1"]["target"]}), 3)

    def test_reserve_target_by_ngpu_and_excl_host_with_cutoff_recheck(self):
        """#545-2：按实际 ngpu / excl=host 扣减槽位，且平移后超过目标机 deadline cutoff 时截断不再输出。"""
        # 场景 A：4 卡空机，高优 pb 挪入 4 卡任务（耗时 3h），扣满 4 槽；低优 pa（1 卡，耗时 2h）平移 3h 后仍满足 10h→5h 但超 4h cutoff 被截断
        t_cut = _host(
            "t_cut",
            [
                _offer("pb", "o1", src_end_h=10, step_h=3, n=1, ngpu=4),
                _offer("pa", "o2", src_end_h=10, step_h=2, n=1, ngpu=1),
            ],
            ngpus=4,
            overrides=[{"kind": "deadline", "target": "borrow", "at": NOW + 4 * H}],
            share={"use": {"pb": 1.0, "pa": 10.0}, "weight": {}},
        )
        out_cut = RB.suggest([t_cut], None, NOW)
        self.assertEqual(out_cut["pb"]["target"], "t_cut")
        # 若只扣 1 槽，pa 会以 shift=0 拿到 t_cut；按 4 卡扣满后 pa 平移 3h 变 5h > 4h cutoff，必须被拦
        self.assertNotIn("pa", out_cut)

        # 场景 B：整机独占 excl="host"（即使 ngpu=1）同样扣满 4 槽
        t_excl = _host(
            "t_excl",
            [
                _offer("pb", "o1", src_end_h=10, step_h=3, n=1, ngpu=1, excl="host"),
                _offer("pa", "o2", src_end_h=10, step_h=2, n=1, ngpu=1),
            ],
            ngpus=4,
            overrides=[{"kind": "deadline", "target": "lease", "at": NOW + 4 * H}],
            share={"use": {"pb": 1.0, "pa": 10.0}, "weight": {}},
        )
        out_excl = RB.suggest([t_excl], None, NOW)
        self.assertEqual(out_excl["pb"]["target"], "t_excl")
        self.assertNotIn("pa", out_excl)

        # 场景 C：4 卡空机，高优 pb 占 2 卡（耗时 3h），剩余 2 卡：2 卡任务 pa2 无需平移仍 2h 完工，3 卡任务 pa3 须平移 3h 后超 4h cutoff 被截断
        t_mix = _host(
            "t_mix",
            [
                _offer("pb", "o1", src_end_h=10, step_h=3, n=1, ngpu=2),
                _offer("pa2", "o2", src_end_h=10, step_h=2, n=1, ngpu=2),
                _offer("pa3", "o3", src_end_h=10, step_h=2, n=1, ngpu=3),
            ],
            ngpus=4,
            overrides=[{"kind": "deadline", "target": "borrow", "at": NOW + 4 * H}],
            share={"use": {"pb": 1.0, "pa2": 5.0, "pa3": 10.0}, "weight": {}},
        )
        out_mix = RB.suggest([t_mix], None, NOW)
        self.assertEqual(out_mix["pb"]["target"], "t_mix")
        self.assertEqual(out_mix["pa2"]["target"], "t_mix")
        self.assertEqual(out_mix["pa2"]["to"], NOW + 8 * H)  # 原 10h 挪走 2h，本机 2h 完工，整批 8h
        self.assertNotIn("pa3", out_mix)

    def test_owner_projects_priority_on_shared_personal_host(self):
        """#545-3：共享个人独立机经真实 overview._host_owner_projects 补传 owner_projects，机主项目虽历史用量远高仍优先赢得该机。"""
        import os
        import tempfile
        from pathlib import Path
        from unittest import mock
        from labmon import fleetboot as FB, projects as PJ, users as U

        # 1) 真实上游集成：临时状态目录写入 users、hosts.toml 共享个人独立机与已登记项目 owner
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            hosts_toml = d / "hosts.toml"
            hosts_toml.write_text(
                '[[hosts]]\nid = "pc-alice"\nssh = "alice@192.0.2.31"\nowner = "alice"\nusers = ["alice", "bob"]\nstandalone = true\n'
            )
            with mock.patch.dict(os.environ, {"LABMON_STATE": str(d / "state"), "LABMON_HOSTS": str(hosts_toml)}), \
                 mock.patch("labmon.lease.primary", return_value=True):
                for p in ("ADMIN", "ALICE", "BOB"):
                    FB.set_person(p, create=True, roster_only=True)
                U.add("admin", "admin", "test", person="ADMIN")
                U.add("alice", "user", "test", person="ALICE")
                U.add("bob", "user", "test", person="BOB")
                PJ.put_config("pa", 'id = "pa"\ntitle = "A"\n', owner="alice", ops=True)
                PJ.put_config("pb", 'id = "pb"\ntitle = "B"\n', owner="bob", ops=True)
                from labmon import config as CF
                scope_hosts = CF.active_hosts()
                pc = _host(
                    "pc-alice",
                    [
                        _offer("pa", "o1", src_end_h=10, step_h=3, n=1, idle=True),
                        _offer("pb", "o2", src_end_h=10, step_h=3, n=1, idle=True),
                    ],
                    ngpus=1,
                    # 机主 pa 历史用量 50 卡·时远高于被共享成员 pb（0 卡·时）
                    share={"use": {"pa": 50.0, "pb": 0.0}, "weight": {}},
                )
                sw = {"owner": {"pa": "alice", "pb": "bob"}, "weight": {}, "focus": {}}
                out = RB.suggest([pc], None, NOW, sw=sw, scope_hosts=scope_hosts, pool_map={})
            self.assertEqual(out["pa"]["target"], "pc-alice")
            # 单卡机被机主 pa 占掉 3h 后，pa 拿到优先权（end=NOW+3h），pb 只能排在其后（end>=NOW+6h）
            self.assertEqual(out["pa"]["jobs"][0]["end"], NOW + 3 * H)
            if "pb" in out:
                self.assertGreaterEqual(out["pb"]["jobs"][0]["end"], NOW + 6 * H)

        # 2) 回退读取 status.share.owner_projects（离线夹具或旧调用方未传完整配置）
        pc_fb = _host(
            "pc-fb",
            [
                _offer("pa", "o1", src_end_h=10, step_h=3, n=1, idle=True),
                _offer("pb", "o2", src_end_h=10, step_h=3, n=1, idle=True),
            ],
            ngpus=1,
            share={"use": {"pa": 50.0, "pb": 0.0}, "weight": {}, "owner_projects": ["pa"]},
        )
        out_fb = RB.suggest([pc_fb], None, NOW, sw={"owner": {"pa": "alice", "pb": "bob"}}, scope_hosts=[], pool_map={})
        self.assertEqual(out_fb["pa"]["target"], "pc-fb")
        self.assertEqual(out_fb["pa"]["jobs"][0]["end"], NOW + 3 * H)

    def test_dep_chain_wakes_respects_compute_scope(self):
        """#545-4：dep_chain_wakes 经真实 projects.compute_scope 过滤 avail，绝不将项目无权使用的公共机或其它算力池推荐进 dep_blocked: 告警。"""
        import os
        import tempfile
        from pathlib import Path
        from unittest import mock
        from labmon import projects as PJ

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            hosts_toml = d / "hosts.toml"
            wh = str(d / "home")
            hosts_toml.write_text(
                f'[pools.p1]\nhosts = ["srv-p1", "srv-p1b"]\nexclusive = true\n'
                f'[pools.p2]\nhosts = ["srv-p2"]\nexclusive = true\n'
                f'[[hosts]]\nid = "srv-p1"\nssh = "root@192.0.2.21"\nworker_home = "{wh}"\n'
                f'[[hosts]]\nid = "srv-p1b"\nssh = "root@192.0.2.22"\nworker_home = "{wh}"\n'
                f'[[hosts]]\nid = "srv-p2"\nssh = "root@192.0.2.23"\nworker_home = "{wh}"\n'
                f'[[hosts]]\nid = "srv-pub"\nssh = "root@192.0.2.24"\nworker_home = "{wh}"\n'
            )
            with mock.patch.dict(os.environ, {"LABMON_STATE": str(d), "LABMON_HOSTS": str(hosts_toml)}):
                # 项目 proj-x 仅授权使用 pool:p1（含 srv-p1），无权使用 srv-pub 与 pool:p2 的 srv-p2
                PJ.put_config("proj-x", 'id = "proj-x"\ntitle = "X"\n', ops=True)
                PJ.set_compute("proj-x", ["pool:p1"], by="admin")
                pm = {
                    "p1": {"id": "p1", "host_id": "pool:p1", "label": "P1", "hosts": ["srv-p1"], "active_hosts": ["srv-p1"], "exclusive": True},
                    "p2": {"id": "p2", "host_id": "pool:p2", "label": "P2", "hosts": ["srv-p2"], "active_hosts": ["srv-p2"], "exclusive": True},
                }
                scope_hosts = [{"id": "srv-p1"}, {"id": "srv-p2"}, {"id": "srv-pub"}]
                # 上游任务 up1 滞留在掉线的 srv-p1，下游任务 dn1 依赖 up1；集群里仅 srv-pub 与 srv-p2 空闲（但 proj-x 均无权使用）
                h_down = {
                    "id": "srv-p1", "label": "srv-p1", "worker_up": False, "health": {"state": "down"},
                    "status": {"todo": [{"project": "proj-x", "root": "/proj", "queue": "q1.txt", "jobs": ["up1"], "deps": {}}]},
                }
                h_wait = {
                    "id": "srv-wait", "label": "srv-wait", "worker_up": True, "pool_id": "p1",
                    "status": {
                        "info": {"gpus": [{"i": 0, "uuid": "G0"}]},
                        "running": [{"name": "busy", "gpus": ["G0"]}],
                        "todo": [{"project": "proj-x", "root": "/proj", "queue": "q2.txt", "jobs": ["dn1"], "deps": {"dn1": [["proj-x", "up1"]]}}],
                    },
                }
                h_pub = {
                    "id": "srv-pub", "label": "srv-pub", "worker_up": True,
                    "status": {"info": {"gpus": [{"i": 0, "uuid": "G1"}]}, "running": [], "todo": []},
                }
                h_p2 = {
                    "id": "srv-p2", "label": "srv-p2", "worker_up": True, "pool_id": "p2", "pool_exclusive": True,
                    "status": {"info": {"gpus": [{"i": 0, "uuid": "G2"}]}, "running": [], "todo": []},
                }
                wakes_denied = RB.dep_chain_wakes([h_down, h_wait, h_pub, h_p2], {}, NOW, scope_hosts=scope_hosts, pool_map=pm)
                self.assertEqual(wakes_denied, [])

                # 若 pool:p1 内新增另一台有权空闲机 srv-p1b，则仅推荐 pool:p1（srv-p1b），不出现 srv-pub / srv-p2
                pm["p1"]["hosts"].append("srv-p1b")
                pm["p1"]["active_hosts"].append("srv-p1b")
                scope_hosts.append({"id": "srv-p1b"})
                h_p1b = {
                    "id": "srv-p1b", "label": "srv-p1b", "worker_up": True, "pool_id": "p1", "pool_exclusive": True,
                    "status": {"info": {"gpus": [{"i": 0, "uuid": "G3"}]}, "running": [], "todo": []},
                }
                wakes_ok = RB.dep_chain_wakes([h_down, h_wait, h_pub, h_p2, h_p1b], {}, NOW, scope_hosts=scope_hosts, pool_map=pm)
                self.assertEqual(len(wakes_ok), 1)
                self.assertIn("srv-p1b", wakes_ok[0]["msg"])
                self.assertNotIn("srv-pub", wakes_ok[0]["msg"])
                self.assertNotIn("srv-p2", wakes_ok[0]["msg"])

    def test_three_host_cycle_cooldown(self):
        """#545-6：A→B→C 保留多条冷却方向，抑制 30 分钟内 B→A 与 C→A 环路，放行不成环 C→D（旧 snapshot.json 单条 dir 的兼容 #671 PR3 删了）。"""
        # t=0: A → B
        out1 = RB.suggest([_host("B", [_offer("pa", "A", src_end_h=10, step_h=2, n=2, idle=True)])], None, NOW)
        self.assertEqual(out1["pa"]["target"], "B")
        # t=300: B → C（允许，且 dirs 同时保留 A→B 与 B→C）
        out2 = RB.suggest([_host("C", [_offer("pa", "B", src_end_h=10, step_h=2, n=2, idle=True)])], out1, NOW + 300)
        self.assertEqual(out2["pa"]["target"], "C")
        self.assertEqual(len(out2["pa"]["dirs"]), 2)

        # t=600: B → A 被抑制（旧 A→B 未被 B→C 覆盖）
        out_ba = RB.suggest([_host("A", [_offer("pa", "B", src_end_h=10, step_h=2, n=2, idle=True)])], out2, NOW + 600)
        self.assertNotIn("key", out_ba.get("pa", {}))

        # t=600: C → A 构成 3 机环路 A→B→C→A，同样被抑制
        out_ca = RB.suggest([_host("A", [_offer("pa", "C", src_end_h=10, step_h=2, n=2, idle=True)])], out2, NOW + 600)
        self.assertNotIn("key", out_ca.get("pa", {}))

        # t=600: C → D 不成环，正常放行
        out_cd = RB.suggest([_host("D", [_offer("pa", "C", src_end_h=10, step_h=2, n=2, idle=True)])], out2, NOW + 600)
        self.assertEqual(out_cd["pa"]["target"], "D")

        # 超过 REV_COOL_S（A→B 在 NOW+1800 过期，B→C 仍在冷却）：C→A 不再成环放行，B→C 反向 C→B 仍被抑制
        out_ca_exp = RB.suggest([_host("A", [_offer("pa", "C", src_end_h=10, step_h=2, n=2, idle=True)])], out2, NOW + RB.REV_COOL_S)
        self.assertEqual(out_ca_exp["pa"]["target"], "A")
        out_cb_still = RB.suggest([_host("B", [_offer("pa", "C", src_end_h=10, step_h=2, n=2, idle=True)])], out2, NOW + RB.REV_COOL_S)
        self.assertNotIn("key", out_cb_still.get("pa", {}))

    def test_shared_gpu_small_vram_charges_by_card_share(self):
        """#545 P1 回归：非独占共享卡小显存任务按 worker card_share 口径累加虚拟用量，不按整卡 ngpu 过度降权同人其他项目。"""
        # alice（use=0）有 pa1（共享卡小显存 card_share=0.1，耗时 3h → 仅 0.3 卡·时）和 pa2；bob（use=1.0）有 pb1
        sw = {"owner": {"pa1": "alice", "pa2": "alice", "pb1": "bob"}, "weight": {}, "focus": {}}

        def make_t(hid):
            return _host(
                hid,
                [
                    _offer("pa1", "o1", src_end_h=6, step_h=3, n=1, idle=True, ngpu=1, card_share=0.1),
                    _offer("pa2", "o2", src_end_h=6, step_h=3, n=1, idle=True, ngpu=1, card_share=0.1),
                    _offer("pb1", "o3", src_end_h=6, step_h=3, n=1, idle=True, ngpu=1, card_share=1.0),
                ],
                ngpus=1,
                share={"use": {"pa1": 0.0, "pa2": 0.0, "pb1": 1.0}, "weight": {}},
            )

        # 第 1 轮 pa1 拿 t1 后仅累加 0.3 卡·时（< bob 的 1.0），第 2 轮 pa2 仍优先于 pb1 拿到 t2
        out = RB.suggest([make_t("t1"), make_t("t2")], None, NOW, sw=sw)
        self.assertIn("pa1", out)
        self.assertIn("pa2", out)
        self.assertNotIn("pb1", out)
        self.assertEqual({out["pa1"]["target"], out["pa2"]["target"]}, {"t1", "t2"})

    def test_virtual_usage_excludes_queue_wait_via_charge(self):
        """#545 P2 回归：目标机需等待其他项目 10 小时后才跑 1 小时（end=NOW+11h），虚拟用量仅累加 1 卡·时而非 11 卡·时。"""
        # alice（use=0）有 pa1/pa2；bob（use=5.0）有 pb1。
        # t1 被其他项目占卡 10h，pa1 挪到 t1 后需等 10h、实际只跑 1h（end=NOW+11h, charge=1.0），原处 15h 完工（收益 4h）。
        # t2 为空机，pa2 与 pb1 竞争 t2（各跑 3h，原处 6h 完工）。
        sw = {"owner": {"pa1": "alice", "pa2": "alice", "pb1": "bob"}, "weight": {}, "focus": {}}
        o_pa1_t1 = _offer("pa1", "o1", src_end_h=15, step_h=1, n=1, free_h=10, ngpu=1, charge=1.0)
        # 模拟目标机没有本项目的排队（free=NOW），10h 等待来自其他项目占卡，因此 end=NOW+11h、free=NOW，挪走后原处 rest=NOW+11h（整批提前 4h >= 1.5h）
        o_pa1_t1["free"] = NOW
        o_pa1_t1["jobs"][0]["own"] = NOW
        o_pa1_t1["jobs"][0]["rest"] = NOW + 11 * H
        t1 = _host("t1", [o_pa1_t1], ngpus=1, share={"use": {"pa1": 0.0, "pa2": 0.0, "pb1": 5.0}, "weight": {}})
        t2 = _host(
            "t2",
            [
                _offer("pa2", "o2", src_end_h=6, step_h=3, n=1, idle=True, ngpu=1, charge=3.0),
                _offer("pb1", "o3", src_end_h=6, step_h=3, n=1, idle=True, ngpu=1, charge=3.0),
            ],
            ngpus=1,
            share={"use": {"pa1": 0.0, "pa2": 0.0, "pb1": 5.0}, "weight": {}},
        )
        out = RB.suggest([t1, t2], None, NOW, sw=sw)
        # 第 1 轮 pa1 拿 t1 仅累加 1.0 卡·时（而非 end-t = 11.0），alice 合计 1.0 < bob 5.0，故第 2 轮 pa2 仍优先赢得 t2
        self.assertEqual(out["pa1"]["target"], "t1")
        self.assertEqual(out["pa2"]["target"], "t2")
        self.assertNotIn("pb1", out)

    def test_dep_chain_wakes_checks_upstream_project_scope(self):
        """#545 P2 回归：跨项目依赖场景按待迁移上游项目 up['proj'] 校验解堵目标权限，外层告警仍按下游 proj 组织。"""
        import os
        import tempfile
        from pathlib import Path
        from unittest import mock
        from labmon import projects as PJ

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            hosts_toml = d / "hosts.toml"
            wh = str(d / "home")
            hosts_toml.write_text(
                f'[pools.p1]\nhosts = ["srv-p1", "srv-p1b"]\nexclusive = true\n'
                f'[pools.p2]\nhosts = ["srv-p2"]\nexclusive = true\n'
                f'[[hosts]]\nid = "srv-p1"\nssh = "root@192.0.2.21"\nworker_home = "{wh}"\n'
                f'[[hosts]]\nid = "srv-p1b"\nssh = "root@192.0.2.22"\nworker_home = "{wh}"\n'
                f'[[hosts]]\nid = "srv-p2"\nssh = "root@192.0.2.23"\nworker_home = "{wh}"\n'
            )
            with mock.patch.dict(os.environ, {"LABMON_STATE": str(d / "state"), "LABMON_HOSTS": str(hosts_toml)}):
                # 上游 proj-up 仅授权 pool:p1；下游 proj-dn 仅授权 pool:p2
                PJ.put_config("proj-up", 'id = "proj-up"\ntitle = "UP"\n', ops=True)
                PJ.set_compute("proj-up", ["pool:p1"], by="admin")
                PJ.put_config("proj-dn", 'id = "proj-dn"\ntitle = "DN"\n', ops=True)
                PJ.set_compute("proj-dn", ["pool:p2"], by="admin")

                pm = {
                    "p1": {"id": "p1", "host_id": "pool:p1", "label": "P1", "hosts": ["srv-p1", "srv-p1b"], "active_hosts": ["srv-p1", "srv-p1b"], "exclusive": True},
                    "p2": {"id": "p2", "host_id": "pool:p2", "label": "P2", "hosts": ["srv-p2"], "active_hosts": ["srv-p2"], "exclusive": True},
                }
                scope_hosts = [{"id": "srv-p1"}, {"id": "srv-p1b"}, {"id": "srv-p2"}]
                h_down = {
                    "id": "srv-p1", "label": "srv-p1", "worker_up": False, "health": {"state": "down"},
                    "status": {"todo": [{"project": "proj-up", "root": "/proj", "queue": "q1.txt", "jobs": ["up1"], "deps": {}}]},
                }
                h_wait = {
                    "id": "srv-wait", "label": "srv-wait", "worker_up": True,
                    "status": {
                        "info": {"gpus": [{"i": 0, "uuid": "G0"}]},
                        "running": [{"name": "busy", "gpus": ["G0"]}],
                        "todo": [{"project": "proj-dn", "root": "/proj", "queue": "q2.txt", "jobs": ["dn1"], "deps": {"dn1": [["proj-up", "up1"]]}}],
                    },
                }
                h_p2 = {
                    "id": "srv-p2", "label": "srv-p2", "worker_up": True, "pool_id": "p2", "pool_exclusive": True,
                    "status": {"info": {"gpus": [{"i": 0, "uuid": "G2"}]}, "running": [], "todo": []},
                }
                # 仅 srv-p2 空闲：下游 proj-dn 有权，但待迁移的上游 proj-up 无权，必须不推荐 srv-p2
                wakes_none = RB.dep_chain_wakes([h_down, h_wait, h_p2], {}, NOW, scope_hosts=scope_hosts, pool_map=pm)
                self.assertEqual(wakes_none, [])

                # 当 pool:p1 的 srv-p1b 空闲（proj-up 有权，即使 proj-dn 无权），应按下游 proj-dn 发告警并推荐 srv-p1b 给 proj-up 解堵
                h_p1b = {
                    "id": "srv-p1b", "label": "srv-p1b", "worker_up": True, "pool_id": "p1", "pool_exclusive": True,
                    "status": {"info": {"gpus": [{"i": 0, "uuid": "G3"}]}, "running": [], "todo": []},
                }
                wakes_ok = RB.dep_chain_wakes([h_down, h_wait, h_p2, h_p1b], {}, NOW, scope_hosts=scope_hosts, pool_map=pm)
                self.assertEqual(len(wakes_ok), 1)
                self.assertEqual(wakes_ok[0]["projects"], ["proj-dn"])
                self.assertEqual(wakes_ok[0]["key"], "dep_blocked:proj-dn:srv-p1:up1")
                self.assertIn("srv-p1b", wakes_ok[0]["msg"])
                self.assertIn("--project proj-up", wakes_ok[0]["msg"])
                self.assertNotIn("srv-p2", wakes_ok[0]["msg"])

class PoolNodeReverse595Test(unittest.TestCase):
    """#595：反向/成环冷却把算力池成员与 pool:<id> 归成一个池节点判定，池与借来主机之间来回挪在 REV_COOL_S 内拦住；dirs 照旧按主机记。"""

    PM = {"pool-a": {"id": "pool-a", "host_id": "pool:pool-a", "label": "A", "hosts": ["srv-p1", "srv-p2", "srv-p3", "srv-p4"],
                     "active_hosts": ["srv-p1", "srv-p2", "srv-p3", "srv-p4"], "exclusive": False}}
    SCOPE = [{"id": h} for h in ("srv-p1", "srv-p2", "srv-p3", "srv-p4", "srv-b1")]

    def _board(self, tgt, src, prev, *, late=None, t=NOW):
        o = _offer("proj-a", src, src_end_h=10, step_h=2, n=2, idle=True)
        hs = [_host(tgt, [o])]
        if tgt.startswith("srv-p"):
            hs[0]["pool_id"] = "pool-a"
        if late:
            hs[0]["borrow"] = {"late": late}
        return RB.suggest(hs, prev, t, scope_hosts=self.SCOPE, pool_map=self.PM)

    def test_pool_and_borrowed_round_trip_sequence(self):
        dirs = lambda *xs: {"proj-a": {"dirs": [{"src": [a], "dst": b, "t": NOW - 60 * (i + 1)} for i, (a, b) in enumerate(xs)]}}
        # 无冷却记录：池内某台 → 借来主机、借来主机 → 池内某台都照常建议
        self.assertEqual(self._board("srv-b1", "srv-p2", None)["proj-a"]["target"], "srv-b1")
        self.assertEqual(self._board("srv-p4", "srv-b1", None)["proj-a"]["target"], "srv-p4")
        # 第 1 条 b1 → p3 之后，第 2 条 p2 → b1 就是池 ↔ 借来主机的反向
        self.assertNotIn("key", self._board("srv-b1", "srv-p2", dirs(("srv-b1", "srv-p3"))).get("proj-a", {}))
        # 第 2、3 条（p2 → b1、pool → b1）之后，第 4、5 条 b1 → p4、b1 → p1 被拦
        prev = dirs(("srv-p2", "srv-b1"), ("pool:pool-a", "srv-b1"))
        self.assertNotIn("key", self._board("srv-p4", "srv-b1", prev).get("proj-a", {}))
        self.assertNotIn("key", self._board("srv-p1", "srv-b1", prev).get("proj-a", {}))
        # 只有 pool:<id> 来源（共享清单的行记池伪主机）同样算池节点
        self.assertNotIn("key", self._board("srv-p3", "srv-b1", dirs(("pool:pool-a", "srv-b1"))).get("proj-a", {}))
        # dirs 记录照旧按主机，不改成池节点
        r = self._board("srv-p4", "srv-b1", dirs(("srv-b1", "srv-p3")))
        self.assertEqual(r["proj-a"]["target"], "srv-p4")
        self.assertIn({"src": ["srv-b1"], "dst": "srv-p4", "t": NOW}, r["proj-a"]["dirs"])
        # 池内互挪（p1 → p2）之后，同池别的拆分不因池节点自环被拦
        h2 = _host("srv-p3", [_offer("proj-a", "srv-p4", src_end_h=10, step_h=2, n=2, idle=True)])
        h2["pool_id"] = "pool-a"
        r2 = RB.suggest([h2], dirs(("srv-p1", "srv-p2")), NOW, scope_hosts=self.SCOPE, pool_map=self.PM)
        self.assertEqual(r2["proj-a"]["target"], "srv-p3")
        # 借用截止的紧急抢救照旧豁免
        late = [{"root": "/proj", "queue": "q.txt"}]
        hb = _host("srv-p4", [_offer("proj-a", "srv-b1", src_end_h=10, step_h=2, n=2, idle=True)])
        hb["pool_id"] = "pool-a"
        hsrc = {"id": "srv-b1", "label": "srv-b1", "worker_up": True, "borrow": {"late": late},
                "status": {"t": NOW, "offers": [], "todo": [{"project": "proj-a", "root": "/proj", "queue": "q.txt", "jobs": ["proj-a_j1", "proj-a_j2"]}]}}
        r3 = RB.suggest([hb, hsrc], prev, NOW, scope_hosts=self.SCOPE, pool_map=self.PM)
        self.assertEqual(r3["proj-a"]["target"], "srv-p4")

    def test_real_worker_offer_pool_member_takes_back_from_borrowed(self):
        """真实 worker（fixtures.Hosts）：池成员 srv-p4 空着，读借来主机 srv-b1 积压清单的状态算出 offer；
        冷却窗内刚有 srv-p2 → srv-b1，这条 srv-b1 → srv-p4 按池节点算反向被拦，没有冷却记录时照常建议。"""
        import json
        import os
        import sys
        import tempfile
        from pathlib import Path
        from unittest import mock

        tests_dir = str(Path(__file__).resolve().parent)
        if tests_dir not in sys.path:
            sys.path.insert(0, tests_dir)
        from fixtures import Hosts  # noqa: E402

        with tempfile.TemporaryDirectory() as td:
            hx = Hosts(Path(td))
            try:
                (q,) = hx.queues({"qb": ["b%d|sleep 60   # vram=20 est_min=120" % i for i in range(1, 7)]}, project="proj-a")
                os.makedirs(q["state"], exist_ok=True)
                now = hx.now()
                names = ["b%d" % i for i in range(1, 7)]
                hx.status("srv-b1", running=[{"root": q["root"], "queue": "jobs/q.txt", "name": "b1", "project": "proj-a"}],
                          todo=[{"project": "proj-a", "root": q["root"], "queue": "jobs/q.txt", "jobs": names, "deps": {}, "gang": {}, "held": None}],
                          plan={"t": now, "lanes": [{"kind": "queue", "project": "proj-a", "root": q["root"], "queue": "jobs/q.txt",
                                                     "stuck": None, "stuck_dep": None,
                                                     "jobs": [dict(name=n, t0=now - 60 + i * 7200, t1=now - 60 + (i + 1) * 7200, **({"run": True} if i == 0 else {}))
                                                              for i, n in enumerate(names)]}]})
                w = hx.worker("srv-p4")
                Path(w.p.sched).write_text(json.dumps({"pool": "pool-a"}))
                with mock.patch.dict(os.environ, {"LABMON_GPUS": "GPU-4:40000:40000", "LABMON_NO_NOTIFY": "1"}), \
                        mock.patch("sys.stdout", mock.MagicMock()), mock.patch("sys.stderr", mock.MagicMock()):
                    w.peer_t = 0
                    w.tick([], True)
                st = json.loads(Path(w.p.status).read_text())
            finally:
                hx.close()
        self.assertTrue([o for o in st.get("offers") or [] if o["project"] == "proj-a" and o.get("jobs")])
        board = [{"id": "srv-p4", "label": "srv-p4", "worker_up": True, "pool_id": "pool-a", "status": st}]
        free = RB.suggest(board, None, now, scope_hosts=self.SCOPE, pool_map=self.PM)
        self.assertEqual(free["proj-a"]["target"], "srv-p4")
        prev = {"proj-a": {"dirs": [{"src": ["srv-p2"], "dst": "srv-b1", "t": now - 600}]}}
        self.assertNotIn("key", RB.suggest(board, prev, now, scope_hosts=self.SCOPE, pool_map=self.PM).get("proj-a", {}))


class JitterKey594Test(unittest.TestCase):
    """#594：来源几条清单完工相近、第一行每轮在换时，还没照做的同一条建议不消失、不换 key；照做了接着建议下一批换 key。
    （新车道按并行清单摊开、吃不满放宽 #671 PR3 删了：挪来的当串行新清单，加并行由调 par 提示说。）"""

    def _jitter(self, gain_min, r, *, todo=None):
        """目标 t 的 offer：o 上 pa 两条清单 L、M 完工只差 1 分钟，谁排最晚每轮在换（第一行 b7 / c7 交替）；挪两行后整批早 gain_min 分钟。"""
        f = NOW + 10 * H
        a, b = (("L", "b7"), ("M", "c7")) if r % 2 == 0 else (("M", "c7"), ("L", "b7"))
        jobs = [{"host": "o", "root": "/r", "queue": f"jobs/{a[0]}.txt", "name": a[1], "there": f, "rest": f - 3 * H, "end": NOW + 3 * H,
                 "own": NOW, "dep": False, "ngpu": 1},
                {"host": "o", "root": "/r", "queue": f"jobs/{b[0]}.txt", "name": b[1], "there": f - 60, "rest": f - gain_min * 60, "end": NOW + 6 * H,
                 "own": NOW, "dep": False, "ngpu": 1}]
        o = {"project": "pa", "free": NOW, "why": None, "stop": None, "idle": False, "jobs": jobs,
             "ends": {f"o|/r|jobs/{a[0]}.txt": f, f"o|/r|jobs/{b[0]}.txt": f - 60}}
        if todo is None:
            todo = {"L": [f"b{i}" for i in range(8)], "M": [f"c{i}" for i in range(8)]}
        src = {"id": "o", "label": "o", "worker_up": True, "status": {"offers": [], "running": [], "todo": [
            {"project": "pa", "root": "/r", "queue": f"jobs/{q}.txt", "jobs": js} for q, js in todo.items()]}}
        return [{"id": "t", "label": "t", "worker_up": True, "status": {"offers": [o], "running": [], "todo": []}}, src]

    def _rounds(self, gain_min, n=6, **kw):
        prev, keys = None, []
        for r in range(n):
            prev = RB.suggest(self._jitter(gain_min, r, **kw), prev, NOW + r * 120, scope_hosts=[], pool_map={})
            keys.append(prev.get("pa", {}).get("key"))
        return keys

    def test_jittering_first_row_does_not_flicker(self):
        # 够门槛（早 70 分钟）：以前 key 在 …/L.txt/b7 与 …/M.txt/c7 间每轮换，每轮都是“新的挪法”
        self.assertEqual(self._rounds(70), ["rebalance:pa:t:o/jobs/L.txt/b7"] * 6)
        # 不够门槛（早 20 分钟）：不再凭吃不满放宽（#671 PR3），一直不出
        self.assertEqual(self._rounds(20), [None] * 6)

    def test_acted_suggestion_new_key(self):
        # 够门槛的照做了（b7、c7 已从 o 的清单剪走）、接着建议 b6：新的挪法，换 key
        cut = {"L": [f"b{i}" for i in range(7)], "M": [f"c{i}" for i in range(7)]}
        r0 = RB.suggest(self._jitter(70, 0), None, NOW, scope_hosts=[], pool_map={})
        hosts = self._jitter(70, 0, todo=cut)
        hosts[0]["status"]["offers"][0]["jobs"][0]["name"] = "b6"
        hosts[0]["status"]["offers"][0]["jobs"][1]["name"] = "c6"
        self.assertEqual(RB.suggest(hosts, r0, NOW + 120, scope_hosts=[], pool_map={})["pa"]["key"], "rebalance:pa:t:o/jobs/L.txt/b6")


class PoolShareScopeTest(unittest.TestCase):
    """#683：池成员算的份额只含池成员主机的用量（share.pool），池外主机算整盘（不带 pool）。看板取份额按口径取（pure.pick_share），
    调度卡、全局挪法排序与 pool.tick 不在两种口径之间来回跳。"""

    def setUp(self):
        sh = lambda use, pool=None: {"wait_cap_min": 30.0, "half_life_h": 24.0, "weight": {}, "use": use, "run": [], **({"pool": pool} if pool else {})}   # noqa: E731
        # 池 a100 两台成员（p1、p2）在池内 pa 没用过；同盘池外 x1 的整盘口径里 pa 用了很多，且 x1 的状态最新
        self.hosts = [_host("p1", [], share=sh({"pb": 2.0}, "a100"), t=NOW - 30),
                      _host("p2", [], share=sh({"pb": 2.1}, "a100"), t=NOW - 20),
                      _host("x1", [], share=sh({"pa": 9.0, "pb": 2.1}), t=NOW)]
        for h in self.hosts[:2]:
            h["pool_id"] = "a100"
        self.pm = {"a100": {"id": "a100", "label": "A100", "hosts": ["p1", "p2"], "active_hosts": ["p1", "p2"], "exclusive": False, "member_weights": {}}}

    def test_pick_share(self):
        from labmon.worker.pure import pick_share
        sts = [h["status"] for h in self.hosts]
        self.assertEqual(pick_share(sts, "a100")["use"], {"pb": 2.1})                    # 池口径里最新的 p2
        self.assertEqual(pick_share(sts, None)["use"], {"pa": 9.0, "pb": 2.1})            # 池外口径
        self.assertEqual(pick_share(sts, "*")["use"], {"pb": 2.1})                        # 有池口径的先取池（报的主机最多的那个池）
        self.assertEqual(pick_share(sts[2:], "a100")["use"], {"pa": 9.0, "pb": 2.1})      # 没有同口径的（旧 worker）退回最新一份
        self.assertEqual(pick_share([None, {"t": 1}], "*"), {})

    def test_sched_view_scope(self):
        from labmon import overview as O
        v = O.sched_view(self.hosts, [{"id": "pa"}, {"id": "pb"}], NOW, {"weight": {}}, {"pa": None, "pb": None}, pool_map=self.pm, fcfg={})
        self.assertIs(v["pool_only"], True)
        self.assertEqual({p["id"]: p["use"] for p in v["projects"]}, {"pa": 0.0, "pb": 2.1})
        v2 = O.sched_view(self.hosts[2:], [{"id": "pa"}], NOW, {"weight": {}}, {"pa": None}, pool_map={}, fcfg={})
        self.assertIs(v2["pool_only"], False)

    def test_rank_ctx_uses_target_scope(self):
        """全局挪法排序：目标主机在池里时按池内用量比（pa 没用过、排在 pb 前），池外目标按整盘（pa 用得多、排在后）。"""
        proj_key, charge_use = RB._rank_ctx(self.hosts, {"weight": {}}, NOW, self.pm)
        self.assertLess(proj_key("pa", "p1"), proj_key("pb", "p1"))
        self.assertGreater(proj_key("pa", "x1"), proj_key("pb", "x1"))
        charge_use("pa", 5.0)                                                             # 虚拟卡·时各口径都记
        self.assertGreater(proj_key("pa", "p1"), proj_key("pb", "p1"))


if __name__ == "__main__":
    unittest.main()

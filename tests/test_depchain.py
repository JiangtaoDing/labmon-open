"""下游依赖链空等的提醒（depchain.dep_chain_wakes，#333、#545）与给 worker 的 sched.json、份额口径（#498、#683）的单元测试。
多主机挪法建议已删（#671 PR4b），原先与它同文件、与它无关的用例挪到这里。"""
from __future__ import annotations

import unittest

from labmon import depchain as DC

H = 3600
NOW = 1_700_000_000.0


def _host(
    hid: str,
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


class DepChainWakesTest(unittest.TestCase):
    def test_dep_chain_wakes_detects_blocked_upstream_and_respects_free_capacity(self):
        """#333：上游卡在持续受阻借用机/掉线/drain 导致下游 after= 链路空等，且集群有空位时生成 dep_blocked wake；无空位或纯串行不误报。"""
        from labmon import waits as WT

        hb_stuck = _host(
            "B",
            todo=[{"project": "pa", "root": "/proj", "queue": "up.txt", "jobs": ["u1"]}],
        )
        hb_stuck["status"]["guest"] = {"stuck": True, "block": "借来的主机：内存超预留，暂不放行", "stuck_gpus": [], "stuck_since": NOW - 700}
        hb_stuck["status"]["plan"] = {
            "lanes": [{"kind": "queue", "root": "/proj", "queue": "up.txt", "project": "pa", "jobs": [], "stuck": "借来的主机：内存超预留，暂不放行", "stuck_dep": None}]
        }
        # 自用机 A 上有汇总任务 s1 after=u1，后面串行跟着 s2..s30（共 30 个受阻下游）
        hc_down = _host(
            "A",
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
        # 无空闲机时：不发 dep_blocked
        self.assertEqual(DC.dep_chain_wakes([hb_stuck, hc_down], NOW), [])

        # 有第三台空闲机 C 时：穿透识别全部 30 个下游并定向唤醒 pa
        hc_free = _host("C", ngpus=2, running=[])
        wakes = DC.dep_chain_wakes([hb_stuck, hc_down, hc_free], NOW)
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
            todo=[{"project": "pa", "root": "/proj", "queue": "up.txt", "jobs": ["u1"]}],
        )
        hb_down["health"] = {"state": "down", "since": NOW - 600}
        wakes_down = DC.dep_chain_wakes([hb_down, hc_down, hc_free], NOW)
        self.assertEqual(len(wakes_down), 1)
        self.assertIn("主机掉线", wakes_down[0]["msg"])

        # 纯串行清单（无 after= 依赖）不误报 dep_blocked
        hb_serial = _host(
            "B",
            todo=[{"project": "pa", "root": "/proj", "queue": "up.txt", "jobs": ["u1", "u2", "u3"]}],
        )
        hb_serial["status"]["guest"] = {"stuck": True, "block": "借来的主机：内存超预留，暂不放行"}
        self.assertEqual(DC.dep_chain_wakes([hb_serial, hc_free], NOW), [])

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
        # 1) 引导 queue new pool:demo + queue move --to pool:demo:新清单.txt
        w1 = DC.dep_chain_wakes([hb_down, hc_wait, hp_free], NOW)
        self.assertEqual(len(w1), 1)
        self.assertIn("labmon queue new pool:demo 新清单.txt --env-from q.txt --root /proj --project pa", w1[0]["msg"])
        self.assertIn("labmon queue move --to pool:demo:新清单.txt", w1[0]["msg"])
        self.assertNotIn("labmon worker add p2", w1[0]["msg"])

        # 3) 快照主机项未填 pool_id/pool_exclusive 时，经 _pool_maps 从 pool_map 解析
        hp_cfg_only = {
            "id": "p2", "label": "池机p2", "worker_up": True,
            "status": {"info": {"gpus": [{"uuid": "g1"}]}, "running": [], "todo": []},
        }
        pm_cfg = {"demo": {"id": "demo", "host_id": "pool:demo", "label": "Demo", "hosts": ["p2"], "active_hosts": ["p2"], "exclusive": True}}
        w3 = DC.dep_chain_wakes([hb_down, hc_wait, hp_cfg_only], NOW, pool_map=pm_cfg)
        self.assertEqual(len(w3), 1)
        self.assertIn("labmon queue new pool:demo 新清单.txt --env-from q.txt --root /proj --project pa", w3[0]["msg"])
        self.assertNotIn("labmon worker add p2", w3[0]["msg"])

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
                wakes_denied = DC.dep_chain_wakes([h_down, h_wait, h_pub, h_p2], NOW, scope_hosts=scope_hosts, pool_map=pm)
                self.assertEqual(wakes_denied, [])

                # 若 pool:p1 内新增另一台有权空闲机 srv-p1b，则仅推荐 pool:p1（srv-p1b），不出现 srv-pub / srv-p2
                pm["p1"]["hosts"].append("srv-p1b")
                pm["p1"]["active_hosts"].append("srv-p1b")
                scope_hosts.append({"id": "srv-p1b"})
                h_p1b = {
                    "id": "srv-p1b", "label": "srv-p1b", "worker_up": True, "pool_id": "p1", "pool_exclusive": True,
                    "status": {"info": {"gpus": [{"i": 0, "uuid": "G3"}]}, "running": [], "todo": []},
                }
                wakes_ok = DC.dep_chain_wakes([h_down, h_wait, h_pub, h_p2, h_p1b], NOW, scope_hosts=scope_hosts, pool_map=pm)
                self.assertEqual(len(wakes_ok), 1)
                self.assertIn("srv-p1b", wakes_ok[0]["msg"])
                self.assertNotIn("srv-pub", wakes_ok[0]["msg"])
                self.assertNotIn("srv-p2", wakes_ok[0]["msg"])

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
                wakes_none = DC.dep_chain_wakes([h_down, h_wait, h_p2], NOW, scope_hosts=scope_hosts, pool_map=pm)
                self.assertEqual(wakes_none, [])

                # 当 pool:p1 的 srv-p1b 空闲（proj-up 有权，即使 proj-dn 无权），应按下游 proj-dn 发告警并推荐 srv-p1b 给 proj-up 解堵
                h_p1b = {
                    "id": "srv-p1b", "label": "srv-p1b", "worker_up": True, "pool_id": "p1", "pool_exclusive": True,
                    "status": {"info": {"gpus": [{"i": 0, "uuid": "G3"}]}, "running": [], "todo": []},
                }
                wakes_ok = DC.dep_chain_wakes([h_down, h_wait, h_p2, h_p1b], NOW, scope_hosts=scope_hosts, pool_map=pm)
                self.assertEqual(len(wakes_ok), 1)
                self.assertEqual(wakes_ok[0]["projects"], ["proj-dn"])
                self.assertEqual(wakes_ok[0]["key"], "dep_blocked:proj-dn:srv-p1:up1")
                self.assertIn("srv-p1b", wakes_ok[0]["msg"])
                self.assertIn("--project proj-up", wakes_ok[0]["msg"])
                self.assertNotIn("srv-p2", wakes_ok[0]["msg"])


class ToWorkerPoolTest(unittest.TestCase):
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


class PoolShareScopeTest(unittest.TestCase):
    """#683：池成员算的份额只含池成员主机的用量（share.pool），池外主机算整盘（不带 pool）。看板取份额按口径取（pure.pick_share），调度卡不在两种口径之间来回跳。"""

    def setUp(self):
        sh = lambda use, pool=None: {"wait_cap_min": 30.0, "half_life_h": 24.0, "weight": {}, "use": use, "run": [], **({"pool": pool} if pool else {})}   # noqa: E731
        # 池 a100 两台成员（p1、p2）在池内 pa 没用过；同盘池外 x1 的整盘口径里 pa 用了很多，且 x1 的状态最新
        self.hosts = [_host("p1", share=sh({"pb": 2.0}, "a100"), t=NOW - 30),
                      _host("p2", share=sh({"pb": 2.1}, "a100"), t=NOW - 20),
                      _host("x1", share=sh({"pa": 9.0, "pb": 2.1}), t=NOW)]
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


if __name__ == "__main__":
    unittest.main()

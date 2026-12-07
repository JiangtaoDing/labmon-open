"""serve 与 wait 的离线测试：本机主机、假队列、端口 0。

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixtures  # noqa: E402
from fixtures import NO_HOSTS, ROOT, bearer_opener, fake_host, fake_status, kill_procs, login, make_queue, make_token, post_req, queue_procs, register, running_job, usage_row, waiting_job, write_config  # noqa: E402
os.environ["LABMON_LAN"] = "on"                       # 假服务器连不上：别判成本机不在内网
os.environ["LABMON_HOSTS"] = NO_HOSTS                 # 不受本机用户级主机清单影响

from labmon import collect as C  # noqa: E402
from labmon import config as K  # noqa: E402
from labmon import overview as O  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon.waits import wait_check  # noqa: E402
from labmon import waits as W  # noqa: E402
from labmon.config import load, stale_limit  # noqa: E402
from labmon.health import DOWN_S, link_step  # noqa: E402
from labmon.records import log_events, records, told  # noqa: E402
from labmon.state import load_rows, save_json, state_dir, write_atomic  # noqa: E402
from labmon import records as RC  # noqa: E402
from labmon import store as DB  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon import serve as S  # noqa: E402
from labmon.serve import Handler, Listener, Overview, Project, Server  # noqa: E402


class PersonShareTest(unittest.TestCase):
    """按人的公平份额（#23）：项目算在谁名下（fleet.project_people）、调度卡的 person 与 pk、普通用户看不到别人项目的主人名。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["LABMON_STATE"] = str(Path(self.tmp.name) / "state")

    def tearDown(self):
        self.tmp.cleanup()

    def test_people_and_sched_view(self):
        from labmon import fleet as F
        make_token("amy", role="user", scopes=("project",))
        make_token("bob", role="user", scopes=("project",))
        PJ.put_config("pa", 'id = "pa"\n', owner="amy")
        PJ.put_config("pb", 'id = "pb"\n', owner="amy")
        PJ.put_config("pc", 'id = "pc"\n', owner="bob")
        PJ.put_config("pd", 'id = "pd"\n')                                              # 没有主人：归管理员
        people = F.project_people(["pa", "pb", "pc", "pd"])
        self.assertEqual(people, {"pa": "amy", "pb": "amy", "pc": "bob", "pd": F.ADMIN_PERSON})
        now = time.time()
        hosts = [fake_host("x", status=dict(share={"wait_cap_min": 30.0, "half_life_h": 24.0, "weight": {}, "use": {"pa": 1.0, "pc": 2.0, "zz": 0.5}, "run": []},
                                            waiting=[waiting_job("w1", "zz", pos={"n": 1})]))]
        v = O.sched_view(hosts, [{"id": p} for p in ("pa", "pb", "pc", "pd")], now, {}, people)
        sp = {p["id"]: p for p in v["projects"]}
        self.assertEqual({k: p["person"] for k, p in sp.items()}, {"pa": "amy", "pb": "amy", "pc": "bob", "pd": F.ADMIN_PERSON, "zz": None})
        self.assertEqual(sp["pa"]["pk"], sp["pb"]["pk"])
        self.assertNotEqual(sp["pa"]["pk"], sp["pc"]["pk"])
        self.assertEqual((sp["pa"]["pk"], sp["zz"]["pk"]), (F.share_key("amy"), None))   # 看板上没有的项目没有人员键（worker 里合起来算一份）
        self.assertNotIn("amy", F.share_key("amy"))                                      # 共享盘上写的是短哈希，不是名字
        # 普通用户（#441）：仅留本人项目，彻底移除他人项目条目，附纯匿名活跃人数 people_n
        amy = U.Ident("amy", "user", frozenset({"read", "project"}), "token", "k")
        out = U.view(amy, {"sched": v, "hosts": [], "projects": []}, U.Access({"pa", "pb"}, set(), set()))
        sv = {p["id"]: p for p in out["sched"]["projects"]}
        self.assertEqual({k: p["person"] for k, p in sv.items()}, {"pa": "amy", "pb": "amy"})
        self.assertEqual(out["sched"]["people_n"], 3)                                      # pa(amy)、pc(bob)、zz(None) 共 3 组活跃
        self.assertEqual(v["projects"][2]["person"], "bob")                                # 不改原快照

    def test_person_total_counts_hidden_projects(self):
        # 人的用量合计取 worker 完整的 share.use（与 worker 的 person_use 同一口径）：已归档、调度卡上不显示的项目的用量也算在原主人名下
        from labmon import fleet as F
        people = {"pa": "amy", "parch": "amy", "pc": "bob"}                               # parch 已归档：不在 projects 里，用量还在半衰期里
        hosts = [fake_host("x", status=dict(share={"wait_cap_min": 30.0, "half_life_h": 24.0, "weight": {}, "use": {"parch": 10.0, "pc": 1.0, "zz": 0.5}, "run": []}))]
        v = O.sched_view(hosts, [{"id": "pa"}, {"id": "pc"}], time.time(), {}, people)
        sp = {p["id"]: p for p in v["projects"]}
        self.assertNotIn("parch", sp)
        self.assertEqual((sp["pa"]["use"], sp["pa"]["puse"], sp["pc"]["puse"]), (0.0, 10.0, 1.0))
        self.assertEqual(v["use_sum"], 11.5)                                               # 各项目占比的分母也是完整的合计
        self.assertEqual(F.share_key("amy"), sp["pa"]["pk"])

    def test_sched_view_cuse_decoupled_and_dual_order_isolation(self):
        """#797：sched_view 优先按 share.cuse 算人层 puse/cuse_sum（兼容旧 worker 回退 use），且 users.view 双序隔离 share.cuse / share.wait 零串缓存。"""
        people = {"pa": "amy", "pb": "bob", "priv": "bob"}
        sh = {
            "wait_cap_min": 30.0, "half_life_h": 24.0, "weight": {"pa": 2.0},
            "use": {"pa": 12.0, "pb": 2.0, "priv": 5.0},
            "cuse": {"pa": 1.0, "pb": 2.0, "priv": 5.0},
            "contended": True,
            "wait": ["pa", "pb", "priv"],
            "run": [["pa", 1.0, 1000, 2800, [[1200, 1500]]], ["priv", 1.0, 1000, 2800, []]],
        }
        pub = fake_host("h-pub", status=dict(share=sh, running=[], waiting=[]))
        priv_h = fake_host("h-priv", share="private", owner="bob", standalone=True, status=dict(
            running=[{"project": "priv", "name": "secret_job"}], waiting=[], share=None,
        ))
        v = O.sched_view([pub], [{"id": "pa"}, {"id": "pb"}], time.time(), {}, people)
        sp = {p["id"]: p for p in v["projects"]}
        self.assertEqual(sp["pa"]["use"], 12.0)
        self.assertEqual(sp["pa"]["puse"], 1.0)                 # 人层取 cuse，不被独用 12.0 污染
        self.assertEqual(v["use_sum"], 19.0)
        self.assertEqual(v["cuse_sum"], 8.0)
        self.assertTrue(v["contended"])
        # 双序隔离验证（先管理员后普通用户 + 先普通用户后管理员），原 snap 零原地污染
        snap = {
            "sched": v, "hosts": [pub, priv_h],
            "projects": [{"id": "pa", "owner": "amy"}, {"id": "pb", "owner": "bob"}, {"id": "priv", "owner": "bob"}],
            "regs": [], "occ": {},
        }
        snap_orig = json.dumps(snap, sort_keys=True)
        adm = U.Ident("admin", "admin", frozenset({"read", "admin"}), "token", "k1")
        amy = U.Ident("amy", "user", frozenset({"read", "project"}), "token", "k2")
        acc_adm = U.Access({"pa", "pb"}, {"h-pub"}, {"h-pub"})
        acc_amy = U.Access({"pa"}, {"h-pub"}, {"h-pub"})
        out_a1 = U.view(adm, snap, acc_adm)
        out_u1 = U.view(amy, snap, acc_amy)
        out_u2 = U.view(amy, snap, acc_amy)
        out_a2 = U.view(adm, snap, acc_adm)
        self.assertEqual(json.dumps(snap, sort_keys=True), snap_orig)
        for out_u in (out_u1, out_u2):
            uh_sh = out_u["hosts"][0]["status"]["share"]
            self.assertEqual(set(uh_sh["cuse"]), {"pa"})        # 普通用户不泄露 pb / priv
            self.assertEqual(uh_sh["wait"], ["pa"])
            self.assertTrue(uh_sh["contended"])
            self.assertAlmostEqual(uh_sh["cuse_total"], 8.0, places=3)
            self.assertEqual(out_u["sched"]["cuse_sum"], 8.0)
            self.assertEqual((out_u["sched"]["cpeople_n"], out_u["sched"]["cpeople_w"]), (2, 2.0))
        for out_a in (out_a1, out_a2):
            self.assertEqual((out_a["sched"]["cpeople_n"], out_a["sched"]["cpeople_w"]), (2, 2.0))
            ah_sh = out_a["hosts"][0]["status"]["share"]
            self.assertNotIn("priv", ah_sh["cuse"])             # 管理员公共机视图裁剪他人私有机纯私有项目
            self.assertNotIn("priv", ah_sh["wait"])
            self.assertIn("pb", ah_sh["cuse"])
            self.assertIn("pb", ah_sh["wait"])

    def test_multi_pool_merge_aggregates_cuse_and_contended(self):
        """#797 × #800：多算力池共存时 merge_pool_shares 与 sched_view 同步累加各池 cuse 与 contended，不丢另一池竞争期用量。"""
        people = {"pa": "amy", "pb": "bob"}
        now = time.time()
        h1 = fake_host("p1-h1", pool_id="p1", status=dict(
            t=now - 5,
            share={"pool": "p1", "wait_cap_min": 30.0, "half_life_h": 24.0, "weight": {},
                   "use": {"pa": 10.0, "pb": 2.0}, "cuse": {"pa": 1.5, "pb": 2.0}, "contended": True, "run": []},
        ))
        h2 = fake_host("p2-h1", pool_id="p2", status=dict(
            t=now,
            share={"pool": "p2", "wait_cap_min": 30.0, "half_life_h": 24.0, "weight": {},
                   "use": {"pa": 4.0}, "cuse": {"pa": 0.5}, "contended": False, "run": []},
        ))
        v = O.sched_view([h1, h2], [{"id": "pa"}, {"id": "pb"}], now, {}, people)
        sp = {p["id"]: p for p in v["projects"]}
        self.assertAlmostEqual(sp["pa"]["use"], 14.0, places=3)
        self.assertAlmostEqual(sp["pa"]["puse"], 2.0, places=3)   # 1.5 + 0.5（两池 cuse 合并，不丢 p1）
        self.assertAlmostEqual(sp["pb"]["puse"], 2.0, places=3)
        self.assertAlmostEqual(v["use_sum"], 16.0, places=3)
        self.assertAlmostEqual(v["cuse_sum"], 4.0, places=3)
        self.assertTrue(v["contended"])                           # 任一池处于竞争态即为 True

    def test_sched_view_person_weights_single_and_multi_pool(self):
        """#455：sched_view 同步算力池 member_weights 到项目 pw（单池直取、池外为 1、跨多池按池在线 GPU 加权）。"""
        from labmon import fleet as F
        people = {"pa": "AMY", "pb": "BOB"}
        hosts = [
            fake_host("h1", pool_id="p1", status=dict(
                info={"gpus": [{"i": 0}, {"i": 1}, {"i": 2}, {"i": 3}]},
                running=[{"project": "pa", "name": "j1"}],
                share={"wait_cap_min": 30.0, "half_life_h": 24.0, "weight": {}, "use": {"pa": 4.0, "pb": 2.0}, "run": []},
            )),
            fake_host("h2", pool_id="p2", status=dict(
                info={"gpus": [{"i": 0}, {"i": 1}]},
                running=[],
                share={"wait_cap_min": 30.0, "half_life_h": 24.0, "weight": {}, "use": {"pa": 4.0, "pb": 2.0}, "run": []},
            )),
        ]
        # 单池配置：amy=2，bob 缺省 1
        pm1 = {"p1": {"id": "p1", "hosts": ["h1"], "active_hosts": ["h1"], "members": ["amy", "bob"], "member_weights": {"amy": 2}}}
        with mock.patch.object(F, "pool_person_weights", side_effect=lambda mw, *a, **kw: {F.share_key("AMY"): mw["amy"]} if "amy" in mw else {}):
            v1 = O.sched_view(hosts, [{"id": "pa"}, {"id": "pb"}], time.time(), {}, people, pool_map=pm1)
        sp1 = {p["id"]: p for p in v1["projects"]}
        self.assertEqual((sp1["pa"]["pw"], sp1["pb"]["pw"]), (2, 1))
        # 无池权重时全部为 1
        v0 = O.sched_view(hosts, [{"id": "pa"}, {"id": "pb"}], time.time(), {}, people, pool_map={})
        self.assertEqual({p["id"]: p["pw"] for p in v0["projects"]}, {"pa": 1, "pb": 1})
        # 多池不同权重且项目无单池活跃绑定时：按池 GPU 数加权（p1 4 卡权 3 + p2 2 卡权 1.5 → (4*3+2*1.5)/6 = 2.5）
        pm2 = {
            "p1": {"id": "p1", "hosts": ["h1"], "active_hosts": ["h1"], "members": ["amy", "bob"], "member_weights": {"amy": 3}},
            "p2": {"id": "p2", "hosts": ["h2"], "active_hosts": ["h2"], "members": ["amy", "bob"], "member_weights": {"amy": 1.5}},
        }
        hosts_idle = [
            fake_host("h1", pool_id="p1", status=dict(
                info={"gpus": [{"i": 0}, {"i": 1}, {"i": 2}, {"i": 3}]},
                share={"wait_cap_min": 30.0, "half_life_h": 24.0, "weight": {}, "use": {"pa": 4.0, "pb": 2.0}, "run": []},
            )),
            fake_host("h2", pool_id="p2", status=dict(
                info={"gpus": [{"i": 0}, {"i": 1}]},
                share={"wait_cap_min": 30.0, "half_life_h": 24.0, "weight": {}, "use": {"pa": 4.0, "pb": 2.0}, "run": []},
            )),
        ]
        with mock.patch.object(F, "pool_person_weights", side_effect=lambda mw, *a, **kw: {F.share_key("AMY"): mw["amy"]} if "amy" in mw else {}):
            v2 = O.sched_view(hosts_idle, [{"id": "pa"}, {"id": "pb"}], time.time(), {}, people, pool_map=pm2)
        self.assertEqual({p["id"]: p["pw"] for p in v2["projects"]}, {"pa": 2.5, "pb": 1})

    def test_sched_view_person_weight_consistent_across_projects_and_pools(self):
        """#455 回归：同一人的多个项目分别活跃在权重不同的池时，全局调度卡中该人员各项目必须使用统一折算权重 pw，
        使分子/分母与 users.view 的 people_w 严格一致且与项目排列顺序无关。"""
        from labmon import fleetboot as FB, users as U
        FB.set_person("BOSS", create=True, roster_only=True)
        FB.set_person("AMY", create=True, roster_only=True)
        FB.set_person("BOB", create=True, roster_only=True)
        U.add("boss", "admin", "cli", person="BOSS")
        U.add("amy", "user", "boss", person="AMY")
        U.add("bob", "user", "boss", person="BOB")
        people = {"pa1": "AMY", "pa2": "AMY", "pb": "BOB"}
        hosts = [
            fake_host("h1", pool_id="p1", status=dict(
                info={"gpus": [{"i": 0}, {"i": 1}, {"i": 2}, {"i": 3}]},
                running=[{"project": "pa1", "name": "j1"}],
                share={"wait_cap_min": 30.0, "half_life_h": 24.0, "weight": {}, "use": {"pa1": 4.0, "pa2": 2.0, "pb": 2.0}, "run": []},
            )),
            fake_host("h2", pool_id="p2", status=dict(
                info={"gpus": [{"i": 0}, {"i": 1}, {"i": 2}, {"i": 3}]},
                running=[{"project": "pa2", "name": "j2"}],
                share={"wait_cap_min": 30.0, "half_life_h": 24.0, "weight": {}, "use": {"pa1": 4.0, "pa2": 2.0, "pb": 2.0}, "run": []},
            )),
        ]
        # p1（4 卡）：amy=4；p2（4 卡）：均分（amy 默认 1）；amy 同时是两池成员，统一折算权重 = (4*4 + 4*1)/8 = 2.5
        pm = {
            "p1": {"id": "p1", "hosts": ["h1"], "active_hosts": ["h1"], "members": ["amy", "bob"], "member_weights": {"amy": 4}},
            "p2": {"id": "p2", "hosts": ["h2"], "active_hosts": ["h2"], "members": ["amy", "bob"], "member_weights": {}},
        }
        v_ab = O.sched_view(hosts, [{"id": "pa1"}, {"id": "pa2"}, {"id": "pb"}], time.time(), {}, people, pool_map=pm, fcfg={})
        v_ba = O.sched_view(hosts, [{"id": "pa2"}, {"id": "pa1"}, {"id": "pb"}], time.time(), {}, people, pool_map=pm, fcfg={})
        for v in (v_ab, v_ba):
            sp = {p["id"]: p for p in v["projects"]}
            self.assertEqual(sp["pa1"]["pw"], sp["pa2"]["pw"])
            self.assertEqual((sp["pa1"]["pw"], sp["pb"]["pw"]), (2.5, 1))
            # 分子之和（按人员份额拆项目）严格等于分母（应得之和 = 100%）
            tot_w = 2.5 + 1.0
            share_sum = (sp["pa1"]["pw"] / tot_w) * 0.5 + (sp["pa2"]["pw"] / tot_w) * 0.5 + (sp["pb"]["pw"] / tot_w)
            self.assertAlmostEqual(share_sum, 1.0, places=6)
        # users.view 投影给普通用户时，无论项目顺序如何，people_w 恒为 3.5
        who_bob = U.Ident("bob", "user", frozenset({"read"}), "session", "k")
        acc_bob = U.Access(projects={"pb"}, allowed=set(), hosts=set())
        pv1 = U.view(who_bob, {"generated": 1.0, "hosts": [], "projects": [], "sched": v_ab}, acc_bob)["sched"]
        pv2 = U.view(who_bob, {"generated": 1.0, "hosts": [], "projects": [], "sched": v_ba}, acc_bob)["sched"]
        self.assertEqual((pv1["people_w"], pv2["people_w"]), (3.5, 3.5))

    def test_collect_survives_bad_fleet_conf(self):
        # [fleet] 写错了（无效正则）：认人按没有 [fleet] 降级，整轮采集照样出快照、写调度设置；错误仍由 _notices 报出来
        hf = Path(self.tmp.name) / "hosts.toml"
        hf.write_text('[fleet]\n[[fleet.rules]]\nmatch = "["\nkind = "job"\n')
        PJ.put_config("pa", 'id = "pa"\n', owner="amy")
        with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hf)}):
            snap = O.collect([{"id": "pa"}], use_ssh=False)
        self.assertIsNotNone(snap)
        self.assertTrue(any("正则" in n for n in snap.get("notices") or []), snap.get("notices"))


class TellTest(unittest.TestCase):
    """页面上的改动告诉实验会话（#121）：records.tell 记一行，told 进全局快照的 wake（按项目、不按主机）；labmon wait 报一次，
    labmon check 列出还没报过的、记成已报（只加不删），之后 wait 不重报；7 天后不再给。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        os.environ["LABMON_STATE"] = str(self.d / "state")

    def tearDown(self):
        self.tmp.cleanup()

    def test_tell_wait_and_check(self):
        from labmon import records as RC
        from labmon.waits import check_told
        now = time.time()
        RC.tell("a1", "rm", "移除了 a1 在 x 上的 2 条清单登记", now - 8 * 86400)          # 过了 7 天：不再给
        m = RC.tell("a1", "move", "把 a1 的 1 条清单登记搬到 b", now - 60)
        RC.tell("demo-b", "pause", "暂停 demo-b", now - 30)
        self.assertTrue(m.startswith("看板页面上 ") and m.endswith("：把 a1 的 1 条清单登记搬到 b"))
        w = RC.told(now)
        self.assertEqual([(x["key"].split(":")[:3], x["projects"], "host" in x) for x in w], [(["page", "move", "a1"], ["a1"], False), (["page", "pause", "demo-b"], ["demo-b"], False)])
        (self.d / "m.toml").write_text(f'out_dir = "{self.d}/a1"\nid = "a1"\n')
        cfg, out = load(self.d / "m.toml"), self.d / "a1"
        out.mkdir()
        save_json(out / "snapshot.json", {"generated": now, "alerts": [{"key": "failed:j", "msg": "任务失败"}], "hosts": []})
        ov, sf = self.d / "ov.json", self.d / "w.json"
        save_json(ov, {"wake": w + [{"key": "host_expiring:x", "projects": None, "host": "x", "msg": "要还"}]})
        self.assertEqual(wait_check(cfg, out, sf, ov), {"failed:j": "任务失败", w[0]["key"]: m})       # 不按主机定向：项目快照里没有那台照样报
        self.assertEqual(wait_check(cfg, out, sf, ov), {})                                         # 只报一次
        # check：只列 wait 还没报过的页面改动，记成已报（别的告警的记账不动）
        RC.tell("a1", "restore", "恢复了项目 a1", now - 10)
        save_json(ov, {"wake": RC.told(now)})
        got = check_told(cfg, sf, ov)
        self.assertEqual(len(got), 1)
        self.assertIn("恢复了项目 a1", got[0])
        self.assertEqual(check_told(cfg, sf, ov), [])
        self.assertEqual(wait_check(cfg, out, sf, ov), {})                                         # check 列过的 wait 不重报，failed:j 照旧算已报


PCFG = """# 我的项目
title = "老标题"   # 页面标题
id = "pc"
interval = 120     # 采集间隔
out_dir = "out"

[[groups]]
id = "E1"
label = "主实验"   # 组名
prefix = "e1_"

# 消融放后面
[[groups]]
id = "abl"
label = "消融"
color = "#123456"
match = "^abl_"

[[markers]]
date = "2026-11-17"
label = "截稿"

[alerts]
gpu_idle_min = 15    # 空闲多久告警
"""


class ProjectConfigTest(unittest.TestCase):
    """页面上改项目的 monitor.toml（#122，config.set_project、POST /project/config）：只动相关行、注释留着，整套 load 校验后原子写入，
    记配置改动、告诉实验会话；顶层 hide_done_hours 是各车道的缺省。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.env = mock.patch.dict(os.environ, {"LABMON_STATE": str(self.d / "state")})
        self.env.start()
        self.cfg = PJ.cfg_file("pc")              # 看板上登记的那份（#161）：页面改的、Project 读的都是它
        self.cfg.parent.mkdir(parents=True)
        self.cfg.write_text(PCFG)

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_set_project_keeps_other_lines(self):
        said = K.set_project(self.cfg, {"title": '新"标题"\\', "interval": "60", "auto_groups": False, "hide_done_hours": 6,
                                        "alerts": {"gpu_idle_min": 30, "log_silent_min": "20"},
                                        "groups": [{"id": "abl", "label": "消融 B"}, {"id": "E1", "label": "主实验"}],
                                        "markers": [{"date": "2026-11-18", "label": "截稿"}, {"date": "2026-12-01 12:00", "label": "答辩"}]})
        self.assertEqual(said, ['标题 老标题 → 新"标题"\\', "采集间隔 120 秒 → 60 秒", "车道收起 24 小时 → 6 小时", "自动归组 开 → 关",
                                "GPU 空闲多久告警 15 → 30 分钟", "日志多久没更新告警 0 → 20 分钟", "计划项 abl 改名 消融 → 消融 B",
                                "计划项顺序改成 消融 B、主实验", "里程碑改成 2026-11-18 截稿、2026-12-01 12:00 答辩"])
        text = self.cfg.read_text()
        for keep in ("# 我的项目\n", "   # 页面标题\n", "interval = 60     # 采集间隔\n", 'label = "主实验"   # 组名\n', "# 消融放后面\n",
                     "gpu_idle_min = 30    # 空闲多久告警\n", 'out_dir = "out"\n'):
            self.assertIn(keep, text)
        c = load(self.cfg)
        self.assertEqual((c["title"], c["interval"], c["auto_groups"], c["hide_done_hours"]), ('新"标题"\\', 60, False, 6))
        self.assertEqual((c["alerts"]["gpu_idle_min"], c["alerts"]["log_silent_min"]), (30, 20))
        # 调了顺序：没写颜色的 E1 钉住原来的颜色（第一个），写了的不动；块之间的注释留在原处
        self.assertEqual([(g["id"], g["label"], g["color"]) for g in c["groups"]], [("abl", "消融 B", "#123456"), ("E1", "主实验", K.PALETTE[0])])
        self.assertLess(text.index("# 消融放后面"), text.index('id = "E1"'))
        self.assertEqual([(m["date"], m["label"]) for m in c["markers"]], [("2026-11-18", "截稿"), ("2026-12-01 12:00", "答辩")])
        ev = [e for e in records(cat="config")]
        self.assertEqual([(e["project"], e.get("host"), e.get("hosts")) for e in ev], [("pc", None, None)])
        self.assertIn("看板页面上改了 pc 的 monitor.toml：标题", ev[0]["msg"])
        # 没变的不写；删光里程碑；改回去
        m0 = self.cfg.stat().st_mtime_ns
        self.assertEqual(K.set_project(self.cfg, {"title": '新"标题"\\', "interval": 60, "alerts": {"gpu_idle_min": 30}}), [])
        self.assertEqual(self.cfg.stat().st_mtime_ns, m0)
        self.assertEqual(K.set_project(self.cfg, {"markers": []}), ["里程碑改成 没有"])
        self.assertNotIn("[[markers]]", self.cfg.read_text())
        self.assertEqual(K.set_project(self.cfg, {"markers": [{"date": "2026-11-20", "label": ""}]}), ["里程碑改成 2026-11-20"])
        self.assertEqual([(m["date"], m["label"]) for m in load(self.cfg)["markers"]], [("2026-11-20", "2026-11-20")])

    def test_set_project_codex_cases(self):
        # Codex 审查 #128：①前面的里程碑没写 label、删掉后面的：改前面那块插了一行，删后面的不能还按改前的行号；
        # ②标题里已有转义的引号再改：旧值要按整个 TOML 字符串认，不能在第一个 \" 处断开；计划项、里程碑的名字同理
        self.cfg.write_text(PCFG.replace('[[markers]]\ndate = "2026-11-17"\nlabel = "截稿"\n', '[[markers]]\ndate = "2026-11-17"\n\n[[markers]]\ndate = "2026-11-20"\nlabel = "答辩"\n'))
        self.assertEqual(K.set_project(self.cfg, {"markers": [{"date": "2026-11-17", "label": "截稿"}]}), ["里程碑改成 2026-11-17 截稿"])
        self.assertEqual([(m["date"], m["label"]) for m in load(self.cfg)["markers"]], [("2026-11-17", "截稿")])
        self.assertNotIn("答辩", self.cfg.read_text())
        for title in ['a"b', 'c"d\\e', "f"]:
            K.set_project(self.cfg, {"title": title, "groups": [{"id": "E1", "label": title + "组"}, {"id": "abl", "label": "消融"}],
                                     "markers": [{"date": "2026-11-17", "label": title + "碑"}]})
            c = load(self.cfg)
            self.assertEqual((c["title"], c["groups"][0]["label"], c["markers"][0]["label"]), (title, title + "组", title + "碑"))
        self.assertIn('title = "f"   # 页面标题\n', self.cfg.read_text())
        # Codex 审查 #128 第二轮：③表头行尾带注释的块照样认；④原生日期时间（中间有空格）整个换掉
        self.cfg.write_text(PCFG.replace('[[markers]]\ndate = "2026-11-17"\n', '[[markers]]   # 截稿日\ndate = 2026-11-17 12:00:00\n'))
        self.assertEqual(K.set_project(self.cfg, {"markers": [{"date": "2026-12-01", "label": "截稿"}]}), ["里程碑改成 2026-12-01 截稿"])
        self.assertEqual([(m["date"], m["label"]) for m in load(self.cfg)["markers"]], [("2026-12-01", "截稿")])
        self.assertEqual(K.set_project(self.cfg, {"markers": []}), ["里程碑改成 没有"])
        self.assertEqual(load(self.cfg)["markers"], [])

    def test_set_project_rejects(self):
        before = self.cfg.read_text()
        for bad, why in [({"interval": 5}, "采集间隔要在 30–3600"), ({"interval": "1.5e2"}, None), ({"title": "  "}, "标题不能空"),
                         ({"id": "x"}, "页面上不能改 id"), ({"alerts": {"nope": 1}}, "不能改告警的 nope"), ({"interval": "abc"}, "要填数"),
                         ({"groups": [{"id": "E1", "label": "x"}]}, "对不上"), ({"groups": [{"id": "zz", "label": "x"}, {"id": "E1", "label": "y"}]}, "没有计划项 zz"),
                         ({"markers": [{"date": "明天", "label": "x"}]}, "里程碑日期格式不对"), ({"refresh": 10.5}, "要填整数")]:
            if why is None:
                K.set_project(self.cfg, bad)               # 150 是合法整数：写了再改回去
                K.set_project(self.cfg, {"interval": 120})
                continue
            with self.assertRaises(K.ConfigError) as e:
                K.set_project(self.cfg, bad)
            self.assertIn(why, str(e.exception), bad)
        self.assertEqual(self.cfg.read_text(), before)
        # alerts 写成内联表的不改，叫人改成段
        self.cfg.write_text(PCFG.replace("[alerts]\ngpu_idle_min = 15    # 空闲多久告警\n", "").replace('out_dir = "out"\n', 'out_dir = "out"\nalerts = {gpu_idle_min = 15}\n'))
        with self.assertRaises(K.ConfigError) as e:
            K.set_project(self.cfg, {"alerts": {"gpu_idle_min": 3}})
        self.assertIn("改成 [alerts] 段", str(e.exception))
        # 没有 [alerts] 段：加在末尾
        self.cfg.write_text(PCFG.replace("[alerts]\ngpu_idle_min = 15    # 空闲多久告警\n", ""))
        K.set_project(self.cfg, {"alerts": {"stale_min": 9}})
        self.assertTrue(self.cfg.read_text().endswith("[alerts]\nstale_min = 9\n"), self.cfg.read_text()[-80:])
        # load 的校验挡住改完不对的文本（如 [[queues]] 本来就写坏了的，这里不写）
        self.cfg.write_text(PCFG + '\n[[queues]]\nid = "q"\nhost = "nope"\nroot = "/r"\njobs = "j.txt"\n')
        with self.assertRaises(K.ConfigError) as e:
            K.set_project(self.cfg, {"title": "x"})
        self.assertIn("host=nope", str(e.exception))

    def test_set_project_color_and_field(self):
        # #133：计划项能换色（只认 #rrggbb）；出错带上是哪一项（field），页面标到那一行
        said = K.set_project(self.cfg, {"groups": [{"id": "E1", "label": "主实验", "color": "#112233"}, {"id": "abl", "label": "消融"}]})
        self.assertEqual(said, [f"计划项 主实验 换色 {K.PALETTE[0]} → #112233"])
        self.assertEqual([(g["id"], g["color"]) for g in load(self.cfg)["groups"]], [("E1", "#112233"), ("abl", "#123456")])
        self.assertIn('color = "#112233"', self.cfg.read_text())
        before = self.cfg.read_text()
        for bad, field in [({"groups": [{"id": "E1", "label": "x", "color": "red"}, {"id": "abl", "label": "y"}]}, "groups"), ({"interval": 5}, "interval"),
                           ({"alerts": {"gpu_idle_min": 0}}, "gpu_idle_min"), ({"title": ""}, "title"), ({"markers": [{"date": "明天"}]}, "markers"), ({"id": "x"}, "id")]:
            with self.assertRaises(K.ConfigError) as e:
                K.set_project(self.cfg, bad)
            self.assertEqual(e.exception.field, field, bad)
        self.assertEqual(self.cfg.read_text(), before)

    def test_set_project_auto_groups(self):
        # #150：自动归出的组（带 auto 与颜色）写成 [[groups]]：id、label、prefix、color，接在最后一个 [[groups]] 后面再按页面上的顺序排；
        # 写明组挪动时没写 color 的照旧钉住颜色；只是接在末尾的不算换顺序
        said = K.set_project(self.cfg, {"groups": [{"id": "E1", "label": "主实验"}, {"id": "sm1_", "label": "sm1_", "color": "#D85A30", "auto": True},
                                                   {"id": "abl", "label": "消融"}, {"id": "x5-", "label": "x5 组", "color": "#1d9e75", "auto": True}]})
        self.assertEqual(said, ["自动归出的计划项 sm1_ 写成 [[groups]]（prefix = sm1_，颜色 #D85A30）", "自动归出的计划项 x5 组 写成 [[groups]]（prefix = x5-，颜色 #1d9e75）",
                                "计划项顺序改成 主实验、sm1_、消融、x5 组"])
        text = self.cfg.read_text()
        self.assertIn('[[groups]]\nid = "sm1_"\nlabel = "sm1_"\nprefix = "sm1_"\ncolor = "#D85A30"\n', text)
        self.assertIn("# 消融放后面\n", text)
        c = load(self.cfg)
        self.assertEqual([(g["id"], g["label"], g.get("prefix"), g["color"]) for g in c["groups"]],
                         [("E1", "主实验", "e1_", K.PALETTE[0]), ("sm1_", "sm1_", "sm1_", "#D85A30"), ("abl", "消融", None, "#123456"), ("x5-", "x5 组", "x5-", "#1d9e75")])
        self.assertEqual([C._group_of(n, c["groups"], True) for n in ("sm1_a", "x5-b", "e1_c", "zz_d")], ["sm1_", "x5-", "E1", "zz_"])
        # 只接在末尾：不报换顺序
        said = K.set_project(self.cfg, {"groups": [{"id": g["id"], "label": g["label"]} for g in c["groups"]] + [{"id": "q_", "label": "q_", "color": "#000000", "auto": True}]})
        self.assertEqual(said, ["自动归出的计划项 q_ 写成 [[groups]]（prefix = q_，颜色 #000000）"])
        self.assertEqual([g["id"] for g in load(self.cfg)["groups"]], ["E1", "sm1_", "abl", "x5-", "q_"])
        # 没有 [[groups]] 的：接在文件末尾
        self.cfg.write_text('id = "pc"\nout_dir = "out"\n\n[alerts]\nstale_min = 9\n')
        K.set_project(self.cfg, {"groups": [{"id": "a_", "label": "a_", "color": "#111111", "auto": True}]})
        self.assertTrue(self.cfg.read_text().endswith('stale_min = 9\n\n[[groups]]\nid = "a_"\nlabel = "a_"\nprefix = "a_"\ncolor = "#111111"\n'), self.cfg.read_text())
        self.assertEqual([(g["id"], g["prefix"]) for g in load(self.cfg)["groups"]], [("a_", "a_")])

    def test_set_project_auto_groups_rejects(self):
        # #150：已写明的、不是前缀形状的、没带颜色的不写；排在用 prefix 的写明组前面会抢走它的任务的不写；文件不动
        self.cfg.write_text(PCFG.replace('prefix = "e1_"', 'prefix = "sm1_big"'))
        before = self.cfg.read_text()
        E1, abl = {"id": "E1", "label": "主实验"}, {"id": "abl", "label": "消融"}
        auto = lambda gid, **kw: {"id": gid, "label": gid, "color": "#D85A30", "auto": True, **kw}   # noqa: E731
        for groups, why in [([E1, abl, auto("E1")], "已经写在"), ([E1, abl, auto("sm1")], "不是自动归出"), ([E1, abl, auto("a_b_")], "不是自动归出"),
                            ([E1, abl, auto("sm1_", color=None)], "不是自动归出"), ([E1, abl, auto("sm1_"), auto("sm1_")], "已经写在"),
                            ([E1, abl, auto("sm1_", label="")], "名字不能空"), ([auto("sm1_"), E1, abl], "会把它的任务（前缀 sm1_big）归过来")]:
            with self.assertRaises(K.ConfigError) as e:
                K.set_project(self.cfg, {"groups": groups})
            self.assertIn(why, str(e.exception), groups)
            self.assertEqual(e.exception.field, "groups")
        self.assertEqual(self.cfg.read_text(), before)
        self.assertEqual(K.set_project(self.cfg, {"groups": [E1, auto("sm1_"), abl]})[-1], "计划项顺序改成 主实验、sm1_、消融")

    def test_spec_is_the_one_source(self):
        # 页面的档位、范围与缺省都取 cfg_spec，load 补缺省也取同一张表：两边不会各写一份
        self.cfg.write_text('id = "pc"\nout_dir = "out"\n')
        c, spec = load(self.cfg), K.cfg_spec()
        for k in ("title", "interval", "refresh", "hide_done_hours", "auto_groups"):
            self.assertEqual(c[k], spec[k]["dft"], k)
        for k in ("gpu_idle_util", "gpu_idle_min", "stale_min", "log_silent_min"):
            self.assertEqual(c["alerts"][k], spec[k]["dft"], k)
        self.assertEqual((spec["interval"]["lo"], spec["interval"]["hi"], spec["interval"]["int"], spec["hide_done_hours"]["int"]), (30, 3600, True, False))
        self.assertEqual((spec["title"]["max"], spec["label"]["max"]), (K.TITLE_MAX, K.LABEL_MAX))
        self.assertEqual(Overview.cfg_info(Project("pc"))["spec"], spec)

    def test_cfg_info_marker_ts(self):
        # Codex 审查 #136：不带年份的里程碑由 load 经 parse_time 解析，cfg_info 带上 ts，页面按它填日期框，不另写一套解析
        self.cfg.write_text(PCFG.replace('date = "2026-11-17"', 'date = "11-17"'))
        m = Overview.cfg_info(Project("pc"))["markers"][0]
        self.assertEqual((m["date"], m["ts"]), ("11-17", K.parse_time("11-17")))
        self.assertIsNotNone(m["ts"])

    def test_proj_info_groups(self):
        # 「管理」抽屉的计划项进度：各组几个任务、跑完几个；没归进任何组的（占位任务不算）
        proj = Project("pc")
        proj.snapshot = lambda: {"groups": [{"id": "E1", "label": "主实验", "color": "#1", "auto": False, "status": "运行中", "total": 3, "done": 1, "failed": 1, "running": 1, "queued": 0},
                                            {"id": "x", "label": "x*", "color": "#2", "auto": True, "status": "完成", "total": 1, "done": 1, "failed": 0, "running": 0, "queued": 0}],
                                 "jobs": [{"id": "e1_a", "group": "E1"}, {"id": "solo", "group": None}, {"id": "hold_1", "group": None, "hold": True}], "lanes": [], "alerts": []}
        pi = Overview([proj]).proj_info()[0]
        self.assertEqual(pi["groups"], [{"id": "E1", "label": "主实验", "color": "#1", "auto": False, "total": 3, "done": 1, "failed": 1, "running": 1, "queued": 0},
                                        {"id": "x", "label": "x*", "color": "#2", "auto": True, "total": 1, "done": 1, "failed": 0, "running": 0, "queued": 0}])
        self.assertEqual(pi["ungrouped"], 1)

    def test_hide_done_hours_default(self):
        self.cfg.write_text(PCFG.replace('interval = 120', 'interval = 120\nhide_done_hours = 6') + '\n[[queues]]\nid = "a"\nroot = "/r"\njobs = "a.txt"\n'
                            + '\n[[queues]]\nid = "b"\nroot = "/r"\njobs = "b.txt"\nhide_done_hours = 48\n')
        c = load(self.cfg)
        self.assertEqual([q["hide_done_hours"] for q in c["queues"]], [6, 48])
        self.assertEqual([q["hide_done_hours"] for q in K.with_queues(c, [{"id": "r", "host": "local", "root": "/r", "jobs": "r.txt"}])["queues"]], [6])
        self.cfg.write_text(PCFG + '\n[[queues]]\nid = "a"\nroot = "/r"\njobs = "a.txt"\n')
        self.assertEqual([q["hide_done_hours"] for q in load(self.cfg)["queues"]], [24])

    def test_route_writes_reloads_and_tells(self):
        proj = Project("pc")
        srv = Server(("127.0.0.1", 0), [proj])
        login(self)
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        post = lambda b: json.loads(urllib.request.urlopen(post_req(f"{base}/project/config", json.dumps(b).encode())).read())  # noqa: E731
        try:
            info = srv.overview.cfg_info(proj)
            self.assertEqual((info["title"], info["hide_done_hours"], info["interval_fixed"], info["markers"], info["groups"][0]),
                             ("老标题", 24, False, [{"date": "2026-11-17", "label": "截稿", "ts": K.parse_time("2026-11-17")}], {"id": "E1", "label": "主实验", "color": K.PALETTE[0]}))
            self.assertEqual(post({"project": "pc", "set": {"title": "老标题"}}), {"msg": "没有改动"})
            self.assertEqual(told(), [])
            r = post({"project": "pc", "set": {"title": "新标题", "alerts": {"stale_min": 7}}})
            self.assertEqual(r["msg"], "改了 pc 的 monitor.toml：标题 老标题 → 新标题；数据多久算过期 5 → 7 分钟")
            self.assertEqual((proj.cfg["title"], proj.cfg["alerts"]["stale_min"]), ("新标题", 7))      # 当场重读，不等下一轮
            w = told()
            self.assertEqual([(x["key"].split(":")[:3], x["projects"]) for x in w], [(["page", "config", "pc"], ["pc"])])
            self.assertIn("改的是看板上的那份；labmon wait 下一轮把它拉回项目目录", w[0]["msg"])
            self.assertEqual(PJ.get_config("pc")["text"], self.cfg.read_text())          # 改的是登记目录里那份（#161）
            for body, code, why in [({"project": "pc", "set": {"interval": 1}}, 409, "采集间隔"), ({"project": "zz", "set": {}}, 404, "没有项目 zz"),
                                    ({"project": "pc"}, 400, "没说要改什么")]:
                with self.assertRaises(urllib.error.HTTPError) as e:
                    post(body)
                j = json.loads(e.exception.read())
                self.assertEqual((e.exception.code, why in j["error"], j.get("field")), (code, True, "interval" if code == 409 else None))
        finally:
            srv.shutdown()
            srv.server_close()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


class ServeTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        os.environ["LABMON_STATE"] = str(d / "state")
        self.lock, self.cur = queue_procs()
        make_queue(d / "proj", self.lock.pid, self.cur.pid)
        self.cfg = write_config(d, d / "proj", d / "out")
        self.proj = Project(register(self.cfg), interval=3600)
        threading.Thread(target=self.proj.loop, daemon=True).start()
        with self.proj.cond:
            self.proj.cond.wait_for(lambda: self.proj.runs > 0, 60)

    def tearDown(self):
        kill_procs(self.lock, self.cur)
        if hasattr(self, "srv"):
            self.srv.shutdown()
            self.srv.server_close()
        self.tmp.cleanup()

    def start(self):
        self.srv = Server(("127.0.0.1", 0), [self.proj])
        login(self)
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()   # shutdown 不用等缺省 0.5 秒的轮询
        return f"http://127.0.0.1:{self.srv.server_address[1]}"

    def test_missing_lane_progress_unknown(self):
        # 项目探针没读到的车道（collect._lane 的 missing 占位，unfinished=0）：管理抽屉要的未完成、在跑写空值（说不出），不写 0 冒充空着（Codex 审查 #105）
        snap = {"lanes": [{"id": "l1", "host": "here", "root": "/r", "queue": "jobs/q.txt", "label": "车道 1", "missing": True, "unfinished": 0},
                          {"id": "l2", "host": "here", "root": "/r", "queue": "jobs/p.txt", "label": "车道 2", "unfinished": 2}], "jobs": []}
        self.proj.snapshot = lambda: snap
        ln = Overview([self.proj]).proj_info()[0]["lanes"]
        self.assertEqual([(x["unfinished"], x["run"]) for x in ln], [(None, None), (2, 0)])

    def test_overview_keeps_proj_fields(self):
        # 全局快照的 projects 照 proj_info 给的带全：以前 overview.collect 另按一份白名单挑，漏了 #133 加的 groups、ungrouped，
        # 管理抽屉的计划项一直写“这一轮还没读到项目的任务”（#139）；running 只给 eta.json，不进快照
        g = {"id": "sm1", "label": "sm1", "color": "#123", "auto": True, "total": 2, "done": 1, "failed": 0, "running": 1, "queued": 0}
        snap = {"lanes": [], "groups": [g], "jobs": [{"id": "sm1_a", "group": "sm1", "status": "done"}, {"id": "sm1_b", "group": "sm1", "status": "running"},
                                                      {"id": "x", "status": "queued"}, {"id": "hold_1", "hold": True, "status": "queued"}]}
        self.proj.snapshot = lambda: snap
        p = O.collect(Overview([self.proj]).proj_info())["projects"][0]
        self.assertEqual((p["groups"], p["ungrouped"]), ([g], 1))
        self.assertNotIn("running", p)
        self.assertEqual(json.loads((state_dir() / "snapshot.json").read_text())["projects"][0]["groups"], [g])

    def test_routes_and_collect(self):
        base = self.start()
        pid = self.proj.id
        self.assertEqual(pid, "out")                                       # 缺省取 out_dir 的目录名
        O.collect(self.srv.overview.proj_info())                            # 全局页：没有在用主机时只列项目
        home = urllib.request.urlopen(base + "/").read().decode()
        self.assertIn("<title>labmon 工作台</title>", home)
        ov = json.loads(urllib.request.urlopen(base + "/overview.json").read())
        self.assertEqual([p["id"] for p in ov["projects"]], [pid])
        ln = ov["projects"][0]["lanes"]
        self.assertEqual([{k: x[k] for k in ("host", "root", "queue", "label")} for x in ln],
                         [{"host": "here", "root": str(Path(self.tmp.name) / "proj"), "queue": "jobs/q.txt", "label": "车道 1 训练方"}])   # 时间线按它给 worker 推演里的任务标车道名
        self.assertEqual((ln[0]["returned"], ln[0]["run"]), (None, 1))                               # 项目「管理」抽屉：在跑几个、主机归还没有（#93）
        self.assertIsInstance(ln[0]["unfinished"], int)
        cf = ov["projects"][0]["cfg"]                                                              # 项目配置的只读摘要（#93）
        self.assertEqual((cf["path"], cf["out_dir"], cf["interval"], cf["refresh"]), (str(PJ.cfg_file("out")), str(PJ.out_dir("out")), 3600, 60))   # 看板上登记的那份（#161）
        self.assertEqual(set(cf["alerts"]), {"gpu_idle_util", "gpu_idle_min", "stale_min", "log_silent_min"})
        self.assertEqual(cf["stale"], {"s": 3 * 120 + 60, "runs": 3, "pad": 60, "iv": 120})   # 数据过期的实际门槛 max(3×采集间隔, stale_min) + 1 分钟：按 monitor.toml 的间隔（缺省 120），与 labmon wait 同口径，不按 --interval（#141）
        page = urllib.request.urlopen(f"{base}/p/{pid}/").read().decode()
        self.assertIn("<title>测试监控</title>", page)
        snap = json.loads(urllib.request.urlopen(f"{base}/p/{pid}/snapshot.json").read())
        self.assertEqual(snap["schema"], C.SCHEMA)
        self.assertEqual(snap["thresholds"], {"stale_s": 3 * 120 + 60})          # 项目页标红与 labmon wait 同一门槛（#141）
        self.assertEqual((len(snap["spans"]), snap["attempts"]), (1, []))           # 采集在跑的区间、失败尝试（时间线用）
        self.assertEqual((snap["lanes"][0]["root"], snap["lanes"][0]["queue"]), (str(Path(self.tmp.name) / "proj"), "jobs/q.txt"))
        ev = json.loads(urllib.request.urlopen(f"{base}/p/{pid}/events.json").read())
        self.assertEqual((ev["events"], ev["occ"], "storage" in ev), ({"here": []}, {}, False))       # 本项目的存储在项目快照里（#53）
        self.assertEqual((snap["storage"]["dirs"], snap["storage"]["jobs"], snap["storage"]["free"], snap["storage"]["local"]), ([], [], None, {}))
        self.proj.last_end = 0                                             # 跳过“两次立即采集至少隔 10 秒”
        new = json.loads(urllib.request.urlopen(post_req(f"{base}/p/{pid}/collect")).read())
        self.assertGreater(new["generated"], snap["generated"])
        self.assertEqual(self.proj.runs, 2)
        self.assertNotIn("cached", new)
        again = json.loads(urllib.request.urlopen(post_req(f"{base}/p/{pid}/collect")).read())
        self.assertEqual((again["cached"], again["generated"], self.proj.runs), (True, new["generated"], 2))   # 10 秒内再点：没采，标 cached
        with self.assertRaises(urllib.error.HTTPError) as e:
            urllib.request.urlopen(f"{base}/p/nope/")
        self.assertEqual(e.exception.code, 404)

    def test_sched_weight_and_view(self):
        # 页面上改权重：只动 [sched.weight] 里这一行，写 1 删掉；调度卡汇总各主机的占卡、排队、在等、近 1 天平均等多久与优先
        from labmon import projects
        base, hf = self.start(), Path(self.tmp.name) / "hosts.toml"
        for pid in ("a1", "demo-b"):
            if not projects.cfg_file(pid).is_file():
                projects.put_config(pid, f'id = "{pid}"\n')
        hf.write_text('[[hosts]]\nid = "here"\n')
        os.environ["LABMON_HOSTS"] = str(hf)
        try:
            post = lambda b: urllib.request.urlopen(post_req(base + "/sched/weight", json.dumps(b).encode()))  # noqa: E731
            with mock.patch.object(self.srv.overview, "wake_dirty", wraps=self.srv.overview.wake_dirty) as spy_wd:
                self.srv.overview.wake.clear()
                self.assertIn("a1 的调度权重改成 2", json.loads(post({"project": "a1", "weight": 2}).read())["msg"])
                spy_wd.assert_called_once()
                self.assertTrue(self.srv.overview.wake.is_set())
            K.set_weight("demo-b", 1.5)
            self.assertEqual(K.sched(), {"weight": {"a1": 2, "demo-b": 1.5}})
            K.set_weight("a1", 1)
            self.assertEqual(K.sched(), {"weight": {"demo-b": 1.5}})
            self.assertIn('[[hosts]]\nid = "here"\n', hf.read_text())                 # 别的行不动
            with self.assertRaises(urllib.error.HTTPError) as e:
                post({"project": "a1", "weight": -1})
            self.assertEqual(e.exception.code, 409)
            with self.assertRaises(urllib.error.HTTPError) as e:              # 优先的到期已经过去：拒绝，提示与命令行同一句
                urllib.request.urlopen(post_req(base + "/sched/focus", json.dumps({"project": "a1", "until": time.time() - 60}).encode()))
            self.assertEqual(e.exception.code, 409)
            self.assertIn("到期时间", json.loads(e.exception.read())["error"])
            # #96：优先、暂停只改主机清单（所有主机，含之后加入的），不连服务器；看板下一轮随 sched.json 写给各在用主机
            sp = lambda act, b: json.loads(urllib.request.urlopen(post_req(f"{base}/sched/{act}", json.dumps(b).encode())).read())["msg"]  # noqa: E731
            until = time.time() + 3600
            self.assertIn("暂停 demo-b，到", sp("pause", {"project": "demo-b", "until": until}))
            self.assertIn("优先 a1，无期限", sp("focus", {"project": "a1"}))
            g = K.sched()
            self.assertEqual((set(g["pause"]), g["focus"]), ({"demo-b"}, {"a1": None}))
            _, put = O._to_worker([], time.time(), g)
            self.assertEqual(put({"id": "later"})["sched.json"]["focus"], {"a1": None})     # 后加入的主机拿到同一份
            self.assertIn("撤销 demo-b 的暂停", sp("resume", {"project": "demo-b"}))
            self.assertIn("撤销 a1 的优先", sp("unfocus", {"project": "a1"}))
            self.assertEqual(K.sched(), {"weight": {"demo-b": 1.5}})
            # #121：页面上暂停、恢复告诉那个项目的实验会话（records.tell）；权重、优先只改排序，不叫醒；本来就没有的撤销不告诉
            sp("resume", {"project": "demo-b"})
            w = told()
            self.assertEqual([(x["key"].split(":")[1:3], x["projects"]) for x in w], [(["pause", "demo-b"], ["demo-b"]), (["resume", "demo-b"], ["demo-b"])])
            self.assertIn("暂停 demo-b，到", w[0]["msg"])
            self.assertIn("不再放行它的新任务", w[0]["msg"])
            self.assertIn("恢复 demo-b（所有主机）", w[1]["msg"])
        finally:
            os.environ["LABMON_HOSTS"] = NO_HOSTS
        now = time.time()
        # 近 1 天平均等待：跑完的取本机存的用量记录（不止 worker 那边最后 60 行），按开始时刻取 24 小时窗口；在跑的取状态
        DB.keep_usage("x", [
            {"t": now - 3000, "s": now - 3600, "n": "d1", "p": "a1", "g": [], "st": "done", "wait": 10.0},
            {"t": now - 3 * 86400 + 60, "s": now - 3 * 86400, "n": "d0", "p": "a1", "g": [], "st": "done", "wait": 99.0},
        ] + [{"t": now - 2000 - i, "s": now - 2100 - i, "n": f"o{i}", "p": "b", "g": [], "st": "done", "wait": 1.0} for i in range(70)],
            keep_s=None, t=now)
        hosts = [fake_host("x", done=[usage_row("d2", "a1", now - 300, now - 100, wait=77.0)],       # 快照里的 done 不再单独算（已在用量记录里）
                           status=dict(share={"wait_cap_min": 30.0, "half_life_h": 24.0, "weight": {"a1": 2.0}, "use": {"a1": 3.0}, "run": [["a1", 0.5, now, now + 60]]},
                                       running=[running_job("r", "a1", now - 60, wait=20.0)],
                                       waiting=[waiting_job("w1", "b", pos={"n": 1}), waiting_job("w2", "b", held="pause")],
                                       plan={"lanes": [{"project": "b", "jobs": [{"name": "w1"}, {"name": "w3"}]}]},
                                       overrides=[{"kind": "focus", "target": "a1", "until": now + 600}, {"kind": "pause", "target": "b"},
                                                  {"kind": "pause", "target": "a1", "global": True}])),
                 fake_host("y", status=dict(t=now - 100, share={"wait_cap_min": 30.0, "half_life_h": 24.0, "weight": {}, "use": {}, "run": [["a1", 1.0, now, None]]},
                                            overrides=[{"kind": "focus", "target": "a1"}]))]
        v = O.sched_view(hosts, [{"id": "a1"}], now, {"pause": {"a1": now + 60}})
        self.assertEqual((v["cap_min"], [p["id"] for p in v["projects"]]), (30.0, ["a1", "b"]))     # 在等的别的项目也列上
        a, b = v["projects"]
        # 优先、暂停：项目级的（主机清单，hosts 为 None）取 sw；只在几台单独下的列出主机、到期取最晚（None 为无期限）；状态里的 global 项不重复算
        self.assertEqual((a["w"], a["use"], a["cards"], a["wait_avg"], a["wait_n"], a["focus"], a["paused"]),
                         (2.0, 3.0, 1.5, 15.0, 2, {"until": None, "hosts": ["x", "y"]}, {"until": now + 60, "hosts": None, "by": None}))
        self.assertEqual((b["w"], b["queued"], b["waiting"], b["paused"], b["focus"]), (1, 2, 1, {"until": None, "hosts": ["x"], "by": {"x": None}}, None))
        self.assertEqual((b["wait_avg"], b["wait_n"]), (1.0, 70))

    def test_sched_view_prefers_hosts_weight(self):
        # #280：sched_view 优先合并主机清单最新落盘的 [sched.weight]，不等 worker 上一轮旧 share.weight
        now = time.time()
        hosts = [fake_host("x", status=dict(share={"wait_cap_min": 30.0, "half_life_h": 24.0, "weight": {"a1": 2.0, "b1": 3.0}, "use": {"a1": 1.0, "b1": 1.0}, "run": []}))]
        projs = [{"id": "a1"}, {"id": "b1"}]
        # 1) sw 带 weight：以 hosts.toml 最新值为准，不在 weight 里的立即恢复为 1
        v1 = O.sched_view(hosts, projs, now, {"weight": {"a1": 5}})
        self.assertEqual({p["id"]: p["w"] for p in v1["projects"]}, {"a1": 5, "b1": 1})
        # 2) 所有项目都改回 1（[sched.weight] 清空，sw["weight"] == {}）：不回退到 worker 旧值
        v2 = O.sched_view(hosts, projs, now, {"weight": {}})
        self.assertEqual({p["id"]: p["w"] for p in v2["projects"]}, {"a1": 1, "b1": 1})
        # 3) sw=None 从 hosts.toml 现读：改完即生效，删行即恢复 1
        hf = Path(self.tmp.name) / "hosts.toml"
        old_hf = os.environ.get("LABMON_HOSTS")
        os.environ["LABMON_HOSTS"] = str(hf)
        try:
            hf.write_text('[sched.weight]\na1 = 4\n')
            v3 = O.sched_view(hosts, projs, now)
            self.assertEqual({p["id"]: p["w"] for p in v3["projects"]}, {"a1": 4, "b1": 1})
            hf.write_text("")
            v4 = O.sched_view(hosts, projs, now)
            self.assertEqual({p["id"]: p["w"] for p in v4["projects"]}, {"a1": 1, "b1": 1})
        finally:
            if old_hf is None:
                os.environ.pop("LABMON_HOSTS", None)
            else:
                os.environ["LABMON_HOSTS"] = old_hf

    def test_events_only_this_project(self):
        # 项目页时间线的事件：同机别的项目的作废、对它的暂停不给（会画进本项目的事件带、被当成空档原因），整台主机的照给
        from labmon.serve import proj_events
        log_events([{"kind": "void", "host": "here", "project": "other", "msg": "别人的作废"},
                      {"kind": "override", "host": "here", "okind": "pause", "target": "other", "act": "add", "msg": "暂停 other"},
                      {"kind": "override", "host": "here", "okind": "drain", "act": "add", "msg": "drain"},
                      {"kind": "void", "host": "here", "project": self.proj.id, "msg": "本项目的作废"},
                      # #96：项目级的暂停（所有主机，记录没有 host）并进项目每台主机的事件，别的项目的不给
                      {"kind": "override", "okind": "pause", "target": self.proj.id, "act": "add", "msg": "暂停本项目（所有主机）"},
                      {"kind": "override", "okind": "pause", "target": "other", "act": "add", "msg": "暂停 other（所有主机）"}])
        ev = proj_events(self.proj)["events"]["here"]
        self.assertEqual(sorted(e["msg"] for e in ev), ["drain", "暂停本项目（所有主机）", "本项目的作废"])
        self.assertEqual([e["msg"] for e in ev if e.get("glob")], ["暂停本项目（所有主机）"])              # 时间线按它与单台的分开配对

    def test_global_collect_and_fresh(self):
        # POST /collect：离上一轮不到 10 秒回现有快照并标 cached；之后真采一轮；?fresh 不受 10 秒限制、等请求之后才开始的那一轮
        base, ov = self.start(), self.srv.overview
        threading.Thread(target=ov.loop, daemon=True).start()
        with ov.cond:
            ov.cond.wait_for(lambda: ov.runs > 0, 60)
        post = lambda q="": json.loads(urllib.request.urlopen(post_req(base + "/collect" + q)).read())  # noqa: E731
        first = post()
        self.assertEqual((first["cached"], ov.runs), (True, 1))
        self.assertEqual(json.loads(urllib.request.urlopen(base + "/overview.json").read())["generated"], first["generated"])
        ov.last_end = 0
        new = post()
        self.assertEqual((ov.runs, "cached" in new), (2, False))
        self.assertGreater(new["generated"], first["generated"])
        self.assertEqual([p["id"] for p in new["projects"]], [self.proj.id])
        fresh = post("?fresh=1")                                           # 刚采过：fresh 照样再采（页面发的就是 ?fresh=1）
        self.assertEqual((ov.runs, "cached" in fresh), (3, False))
        self.assertGreater(fresh["generated"], new["generated"])

    def test_collect_reads_json_before_starting(self):
        """两种立即采集都先读请求体，空请求体也可以。"""
        base = self.start()
        for path, collector in (("/collect?fresh", self.srv.overview), (f"/p/{self.proj.id}/collect", self.proj)):
            with self.subTest(path=path), mock.patch.object(collector, "collect_now", return_value=None) as go:
                req = post_req(base + path)
                req.data = b"[]"
                with self.assertRaises(urllib.error.HTTPError) as bad:
                    urllib.request.urlopen(req)
                self.assertEqual(bad.exception.code, 400)
                bad.exception.close()
                go.assert_not_called()
                for body in (b"{}", b""):
                    req = post_req(base + path)
                    req.data = body
                    with self.assertRaises(urllib.error.HTTPError) as failed:
                        urllib.request.urlopen(req)
                    self.assertEqual(failed.exception.code, 504)
                    failed.exception.close()
                self.assertEqual(go.call_count, 2)

    def test_global_collect_bare_fresh(self):
        # 光写 ?fresh（没有 =1）也算 fresh：parse_qs 要 keep_blank_values，否则空值被丢掉、10 秒内只回 cached
        base, ov = self.start(), self.srv.overview
        threading.Thread(target=ov.loop, daemon=True).start()
        with ov.cond:
            ov.cond.wait_for(lambda: ov.runs > 0, 60)
        r = json.loads(urllib.request.urlopen(post_req(base + "/collect?fresh")).read())
        self.assertEqual((ov.runs, "cached" in r), (2, False))


class AuthTest(unittest.TestCase):
    """看板要登录（#160）：没有“来自本机就放行”；会话 Cookie 的属性；公网入口不认平台操作；普通用户与 project 令牌做不了平台操作、看不到组内服务器；
    吊销立即失效、最后一个管理员撤不掉；口令不进日志。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"LABMON_STATE": str(Path(self.tmp.name) / "state"), "LABMON_HOSTS": str(Path(self.tmp.name) / "hosts.toml")})
        self.env.start()
        self.iters = mock.patch.object(U, "ITER", 1000)
        self.iters.start()
        U._GHOST.clear()
        snap = {"generated": time.time(), "hosts": [], "projects": [], "colors": {}, "lan": {"ok": True}, "wake": [{"key": "borrow:x"}], "notices": ["租期"],
                "event_kinds": {}, "event_cats": [["link", "连接"], ["op", "平台操作"], ["queue", "队列"]],
                "fleet": {"servers": [{"id": "srv-secret-id"}], "mine": []},
                "disk": {"df": {"free": 1, "used": 1, "total": 2}, "owners": [{"name": "某人甲"}], "alerts": [{"key": "burst:某人甲", "msg": "某人甲暴涨"}]}}
        save_json(state_dir() / "snapshot.json", snap)
        C.write_page("overview.html", snap, state_dir() / "index.html")
        log_events([{"kind": "fleet_renew", "host": "srv-secret-id", "msg": "续租了 srv-secret-id"}, {"kind": "host_down", "host": "a", "msg": "a 掉线"},
                    {"kind": "config", "who": "某人甲", "msg": "共享盘归给某人甲"}])
        self.srv = Server(("127.0.0.1", 0), [])
        self.pub = Listener(("127.0.0.1", 0), self.srv)
        for s in (self.srv, self.pub):
            threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.lan = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.wan = f"http://127.0.0.1:{self.pub.server_address[1]}"

    def tearDown(self):
        for s in (self.srv, self.pub):
            s.shutdown()
            s.server_close()
        self.iters.stop()
        self.env.stop()
        self.tmp.cleanup()

    def call(self, url, body=None, tok=None, cookie=None, method=None, headers=None):
        """一个请求：返回 (状态码, 头, 内容)；不跟随跳转。"""
        h = dict(headers or {})
        if cookie:
            h["Cookie"] = f"{U.COOKIE}={cookie}"
        req = post_req(url, json.dumps(body).encode()) if body is not None else urllib.request.Request(url)
        if method:
            req.method = method
        for k, v in h.items():
            req.add_header(k, v)
        op = bearer_opener(tok, _NoRedirect) if tok else urllib.request.build_opener(_NoRedirect)
        try:
            r = op.open(req, timeout=10)
            return r.status, r.headers, r.read()
        except urllib.error.HTTPError as e:
            return e.code, e.headers, e.read()

    def test_problem_reports(self):
        admin = make_token(scopes=("admin",))
        watcher = make_token(scopes=("reports",))
        amy = make_token("amy", role="user", scopes=("project",))
        read = make_token("amy", role="user", scopes=("read",))
        K.hosts_file().write_text('[[hosts]]\nid = "a"\nssh = "remote-a"\nusers = ["amy"]\n')
        PJ.put_config("owned", 'id = "owned"\n', {}, owner="amy")
        body = {"title": "推演异常", "evidence": "证据 <script>\n第二行", "host": "a", "project": "owned",
                "reporter": "boss", "occurred": 0}
        path = self.wan + "/api/report"
        self.assertEqual(self.call(path, body)[0], 401)
        self.assertEqual(self.call(path, body, tok=read)[0], 403)
        self.assertEqual(self.call(path, {**body, "host": "b"}, tok=amy)[0], 403)
        self.assertEqual(self.call(path, {**body, "project": "other"}, tok=amy)[0], 403)
        for invalid in ({"title": []}, {"evidence": " "}, {"occurred": True}, {"occurred": 10**400}, {"project": {}}):
            self.assertEqual(self.call(path, {**body, **invalid}, tok=amy)[0], 400)
        status, _, raw = self.call(path, body, tok=amy)
        self.assertEqual(status, 201)
        rid = json.loads(raw)["report_id"]
        rows_url = self.lan + "/records.json?cat=report"
        amy_rows = json.loads(self.call(rows_url, tok=amy)[2])["rows"]
        self.assertEqual([r["report_id"] for r in amy_rows], [rid])
        self.assertEqual(self.call(rows_url, tok=watcher)[0], 403)
        row, = json.loads(self.call(rows_url + "&q=" + rid, tok=admin)[2])["rows"]
        self.assertEqual((row["reporter"], row["project"], row["host"], row["occurred"], row["detail"]),
                         ("amy", "owned", "a", 0, body["evidence"]))
        index = self.wan + "/api/reports"
        self.assertEqual(self.call(index, tok=amy)[0], 403)
        self.assertEqual(json.loads(self.call(index, tok=watcher)[2]),
                         {"reports": [{"report_id": rid, "reporter": "amy", "t": row["t"], "status": ""}]})
        with mock.patch.object(S.LS, "primary", return_value=False):
            self.assertTrue(json.loads(self.call(index, tok=watcher)[2])["standby"])
            self.assertTrue(json.loads(self.call(path, body, tok=amy)[2])["standby"])
        # 每个普通账号 24 小时最多 REPORT_DAY 份（#18）：再交 429，管理员不受限
        self.assertEqual(RC.REPORT_DAY, 30)
        with mock.patch.object(RC, "REPORT_DAY", 2):
            self.assertEqual(self.call(path, body, tok=amy)[0], 201)
            status, _, raw = self.call(path, body, tok=amy)
            self.assertEqual(status, 429)
            self.assertIn("24 小时", json.loads(raw)["error"])
            self.assertEqual(self.call(path, {"title": "看板", "evidence": "x"}, tok=admin)[0], 201)
            with mock.patch("labmon.records.time.time", return_value=time.time() + 86400 + 60):
                self.assertEqual(self.call(path, body, tok=amy)[0], 201)       # 过了 24 小时又能交
        self.assertEqual(len(json.loads(self.call(index, tok=watcher)[2])["reports"]), 4)

    def test_records_relaunch_detail_admin_only(self):
        # #599 审查：同机普通用户经 /records.json 看得到主机级的拉起记录，但看不到 worker 原始输出（detail）；管理员照看
        admin = make_token(scopes=("admin",))
        amy = make_token("amy", role="user", scopes=("read",))
        K.hosts_file().write_text('[[hosts]]\nid = "a"\nssh = "remote-a"\nusers = ["amy"]\n')
        log_events([{"kind": "relaunch", "host": "a", "msg": "a：worker 不在，已重新拉起", "detail": "清单 /data/bob/secret/jobs.txt"}])
        def rows(tok, q=""):
            return [r for r in json.loads(self.call(self.lan + "/records.json" + q, tok=tok)[2])["rows"] if r["kind"] == "relaunch"]
        mine = rows(amy)
        self.assertEqual(len(mine), 1)
        self.assertNotIn("detail", mine[0])
        self.assertEqual(rows(amy, "?q=secret"), [])
        self.assertEqual(rows(admin)[0]["detail"], "清单 /data/bob/secret/jobs.txt")

    def test_report_kind_and_triage_isolation(self):
        admin = make_token("boss", role="admin", scopes=("admin",))
        watcher = make_token("boss", role="admin", scopes=("reports",))
        amy = make_token("amy", role="user", scopes=("project",))
        bob = make_token("bob", role="user", scopes=("project",))
        read_amy = make_token("amy", role="user", scopes=("read",))
        K.hosts_file().write_text('[[hosts]]\nid = "a"\nssh = "remote-a"\nusers = ["amy", "bob"]\n')
        PJ.put_config("owned", 'id = "owned"\n', {}, owner="amy")
        report_url = self.wan + "/api/report"
        triage_url = self.wan + "/api/report/triage"
        # kind 校验与历史缺省兼容
        for bad_kind in ("other", 123, ["bug"]):
            self.assertEqual(self.call(report_url, {"title": "异常", "evidence": "日志", "kind": bad_kind}, tok=amy)[0], 400)
        st1, _, raw1 = self.call(report_url, {"title": "故障报告", "evidence": "e1", "host": "a", "project": "owned", "kind": "bug"}, tok=amy)
        self.assertEqual(st1, 201)
        rid1 = json.loads(raw1)["report_id"]
        st2, _, raw2 = self.call(report_url, {"title": "旧版无分类", "evidence": "e2", "host": "a"}, tok=amy)
        self.assertEqual(st2, 201)
        rid2 = json.loads(raw2)["report_id"]
        st3, _, raw3 = self.call(report_url, {"title": "bob 的建议", "evidence": "e3", "host": "a", "kind": "idea"}, tok=bob)
        self.assertEqual(st3, 201)
        rid3 = json.loads(raw3)["report_id"]
        # 严格跨用户权限隔离：同主机 a 下，amy 仅见自己的报告，bob 仅见自己的报告
        amy_rep = json.loads(self.call(self.lan + "/records.json?cat=report", tok=amy)[2])["rows"]
        bob_rep = json.loads(self.call(self.lan + "/records.json?cat=report", tok=bob)[2])["rows"]
        self.assertEqual({r["report_id"] for r in amy_rep}, {rid1, rid2})
        self.assertEqual({r["report_id"] for r in bob_rep}, {rid3})
        by_id = {r["report_id"]: r for r in amy_rep}
        self.assertEqual(by_id[rid1].get("report_kind"), "bug")
        self.assertNotIn("report_kind", by_id[rid2])
        # 普通用户视图的 event_cats 保留 report 分类
        amy_ident = S.U.check({"Authorization": "Bearer " + amy}, "read")
        cats = [c[0] for c in S.U.view(amy_ident, {"generated": time.time(), "hosts": [], "projects": []})["event_cats"]]
        self.assertIn("report", cats)
        # 处置回执鉴权与参数校验（#782：管理员 reports 作用域可用，admin 兼容；普通用户、非 reports 作用域、降级管理员均拒）
        deployer = make_token("boss", role="admin", scopes=("deploy",))
        proj_boss = make_token("boss", role="admin", scopes=("project",))
        read_boss = make_token("boss", role="admin", scopes=("read",))
        payload = {"report_id": rid1, "status": "accepted", "issue": 379, "note": "已建单跟进"}
        self.assertEqual(self.call(triage_url, payload)[0], 401)
        self.assertEqual(self.call(triage_url, payload, tok=amy)[0], 403)
        self.assertEqual(self.call(triage_url, payload, tok=read_amy)[0], 403)
        self.assertEqual(self.call(triage_url, payload, tok=deployer)[0], 403)
        self.assertEqual(self.call(triage_url, payload, tok=proj_boss)[0], 403)
        self.assertEqual(self.call(triage_url, payload, tok=read_boss)[0], 403)
        # 曾为管理员签发的 reports 令牌在账号降级为普通用户后立刻被拒
        ex_adm = make_token("exadm", role="admin", scopes=("reports",))
        S.U.set_role("exadm", "user", "boss")
        self.assertEqual(self.call(triage_url, payload, tok=ex_adm)[0], 403)
        # reports 作用域严格隔离：不能调用高危 admin/deploy 接口，也不能读报告原文
        self.assertEqual(self.call(self.lan + "/api/users", tok=watcher)[0], 403)
        self.assertEqual(self.call(self.lan + "/api/admin/deploy", {}, tok=watcher)[0], 403)
        self.assertEqual(self.call(self.lan + "/api/borrow", {}, tok=watcher)[0], 403)
        self.assertEqual(self.call(self.lan + "/api/report/deployed", {"before": time.time()}, tok=watcher)[0], 403)
        self.assertEqual(self.call(self.lan + "/records.json?cat=report", tok=watcher)[0], 403)
        # 真实上游 users.scope_info() 文案与「我的账号」一致包含分诊回执说明
        self.assertIn("分诊回执", S.U.scope_info()["reports"][1])
        for bad in ({"status": "unknown"}, {"report_id": ""}, {"issue": 0}, {"issue": -5}, {"issue": True},
                    {"issue": "379"}, {"note": "x" * 201}, {"note": "a\x00b"}):
            self.assertEqual(self.call(triage_url, {**payload, **bad}, tok=watcher)[0], 400)
        self.assertEqual(self.call(triage_url, {**payload, "report_id": "R-nonexistent"}, tok=watcher)[0], 404)
        # 备用节点拒绝（HTTP _standby 与后端 lease.need 双保险，reports 与 admin 令牌同受保护）
        with mock.patch.object(S.LS, "primary", return_value=False):
            for tok in (watcher, admin):
                st_sb, _, raw_sb = self.call(triage_url, payload, tok=tok)
                self.assertEqual(st_sb, 409)
                self.assertTrue(json.loads(raw_sb)["standby"])
            with self.assertRaises(K.ConfigError):
                RC.triage_report(rid1, "accepted", by="boss", note="x", issue=379)
        # 管理员 reports 令牌写入处置回执，admin 令牌兼容更新；本人可见最新回执且看不到内部审计行，他人完全隔离
        st_ok, _, raw_ok = self.call(triage_url, payload, tok=watcher)
        self.assertEqual(st_ok, 200)
        res = json.loads(raw_ok)
        self.assertEqual((res["report_id"], res["triage"]["status"], res["triage"]["issue"], res["triage"]["note"], res["triage"]["by"]),
                         (rid1, "accepted", 379, "已建单跟进", "boss"))
        # 再次更新并清空 note
        st_upd, _, raw_upd = self.call(triage_url, {"report_id": rid1, "status": "duplicate", "issue": 120, "note": ""}, tok=admin)
        self.assertEqual(st_upd, 200)
        amy_after = {r["report_id"]: r for r in json.loads(self.call(self.lan + "/records.json?cat=report", tok=amy)[2])["rows"]}
        self.assertEqual(amy_after[rid1]["triage"]["status"], "duplicate")
        self.assertEqual(amy_after[rid1]["triage"]["issue"], 120)
        self.assertNotIn("note", amy_after[rid1]["triage"])
        self.assertNotIn("triage", amy_after[rid2])
        # GET /api/reports 附带无敏感信息的处置状态枚举，绝不泄露原文/备注/处置人/单号（#708）
        headers = {h["report_id"]: h for h in json.loads(self.call(self.wan + "/api/reports", tok=watcher)[2])["reports"]}
        self.assertEqual({k: v["status"] for k, v in headers.items()}, {rid1: "duplicate", rid2: "", rid3: ""})
        for h in headers.values():
            self.assertEqual(set(h), {"report_id", "reporter", "t", "status"})
        # 普通用户查全部记录看不到 report_triage 审计行，也看不到他人报告
        amy_all = json.loads(self.call(self.lan + "/records.json", tok=amy)[2])["rows"]
        self.assertFalse(any(r.get("kind") == "report_triage" for r in amy_all))
        self.assertFalse(any(r.get("report_id") == rid3 for r in amy_all))
        bob_all = json.loads(self.call(self.lan + "/records.json", tok=bob)[2])["rows"]
        self.assertFalse(any(r.get("report_id") in (rid1, rid2) for r in bob_all))
        # 管理员可以看到 report_triage 审计日志
        adm_board = json.loads(self.call(self.lan + "/records.json?cat=board", tok=admin)[2])["rows"]
        triage_audits = [r for r in adm_board if r.get("kind") == "report_triage" and r.get("report_id") == rid1]
        self.assertEqual(len(triage_audits), 2)

    def test_report_lifecycle_batch_and_auto_advance(self):
        """#657：一次标多份（缺一份整批 404、一份不写）；reports 令牌只能按已关闭单号推进为已修复，deploy 令牌只在内网推进为已部署、告诉报告人。"""
        admin = make_token("boss", role="admin", scopes=("admin",))
        watcher = make_token("boss", role="admin", scopes=("reports",))
        deployer = make_token("boss", role="admin", scopes=("deploy",))
        amy = make_token("amy", role="user", scopes=("project",))
        K.hosts_file().write_text('[[hosts]]\nid = "a"\nssh = "remote-a"\nusers = ["amy"]\n')
        PJ.put_config("owned", 'id = "owned"\n', {}, owner="amy")
        rids = [json.loads(self.call(self.wan + "/api/report", {"title": f"现象{i}", "evidence": "e", "project": "owned"}, tok=amy)[2])["report_id"]
                for i in range(3)]
        triage, fixed, deployed = (self.wan + "/api/report/" + x for x in ("triage", "fixed", "deployed"))
        lan_deployed = self.lan + "/api/report/deployed"

        def states():
            rows = json.loads(self.call(self.lan + "/records.json?cat=report", tok=amy)[2])["rows"]
            return {r["report_id"]: (r.get("triage") or {}).get("status") for r in rows}
        # 批量：缺一份整批 404、一份不写；参数校验；reports 作用域可批量标定回执（#782）
        self.assertEqual(self.call(triage, {"report_ids": rids[:2] + ["R-nonexistent"], "status": "closed"}, tok=watcher)[0], 404)
        self.assertEqual(set(states().values()), {None})
        for bad in ([], [""], "R-x", [1], ["R-x"] * (RC.REPORT_BATCH + 1)):
            self.assertEqual(self.call(triage, {"report_ids": bad, "status": "closed"}, tok=watcher)[0], 400, bad)
        st, _, raw = self.call(triage, {"report_ids": rids[:2], "status": "accepted", "issue": 700}, tok=watcher)
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw)["report_ids"], rids[:2])
        self.assertEqual(self.call(triage, {"report_id": rids[2], "status": "accepted", "issue": 701}, tok=admin)[0], 200)
        # 已修复：只有 reports（或 admin）作用域；普通用户、deploy 令牌不行；deploy 令牌也不能标 triage
        self.assertEqual(self.call(fixed, {"issues": [700]}, tok=amy)[0], 403)
        self.assertEqual(self.call(fixed, {"issues": [700]}, tok=deployer)[0], 403)
        self.assertEqual(self.call(triage, {"report_id": rids[0], "status": "closed"}, tok=deployer)[0], 403)
        self.assertEqual(self.call(lan_deployed, {"before": time.time()}, tok=watcher)[0], 403)
        for bad in (None, "700", [0], [True], ["700"]):
            self.assertEqual(self.call(fixed, {"issues": bad}, tok=watcher)[0], 400, bad)
        st, _, raw = self.call(fixed, {"issues": [700, 999]}, tok=watcher)
        self.assertEqual((st, json.loads(raw)["advanced"]), (200, 2))
        self.assertNotIn(rids[0], raw.decode())                  # 只回条数，不回报告编号
        self.assertEqual(states(), {rids[0]: "fixed", rids[1]: "fixed", rids[2]: "accepted"})
        self.assertEqual(json.loads(self.call(fixed, {"issues": [700]}, tok=watcher)[2])["advanced"], 0)   # 重复交不重复写
        # 已部署：只在内网入口、只给 deploy；before 早于已修复的时刻不推进
        t_fixed = time.time()
        self.assertEqual(self.call(deployed, {"before": t_fixed}, tok=deployer)[0], 404)
        self.assertEqual(self.call(lan_deployed, {"before": t_fixed}, tok=watcher)[0], 403)
        self.assertEqual(self.call(lan_deployed, {"before": t_fixed}, tok=amy)[0], 403)
        for bad in (None, "1", 0, time.time() + 3600):
            self.assertEqual(self.call(lan_deployed, {"before": bad}, tok=deployer)[0], 400, bad)
        self.assertEqual(json.loads(self.call(lan_deployed, {"before": t_fixed - 3600}, tok=deployer)[2])["advanced"], 0)
        with mock.patch("labmon.service.notify") as push:
            st, _, raw = self.call(lan_deployed, {"before": t_fixed + 1}, tok=deployer)
        self.assertEqual((st, json.loads(raw)["advanced"], json.loads(raw)["pending"]), (200, 2, 0))
        self.assertEqual(states(), {rids[0]: "deployed", rids[1]: "deployed", rids[2]: "accepted"})
        push.assert_called_once()                                  # 同一报告人两份合成一条
        self.assertEqual((push.call_args.kwargs["to"], push.call_args.kwargs["cat"]), (["amy"], "project_alert"))
        self.assertIn("现象0", push.call_args.args[0][0])
        told = [r for r in RC.told() if r["projects"] == ["owned"]]
        self.assertEqual(len(told), 1)
        self.assertIn(rids[1], told[0]["msg"])
        # 备用不推进
        with mock.patch.object(S.LS, "primary", return_value=False):
            self.assertEqual(self.call(fixed, {"issues": [701]}, tok=watcher)[0], 409)
        self.assertEqual(states()[rids[2]], "accepted")
        # 管理员手动标已完成
        self.assertEqual(self.call(triage, {"report_ids": rids, "status": "closed"}, tok=admin)[0], 200)
        self.assertEqual(set(states().values()), {"closed"})

    def test_report_host_pool_visibility(self):
        """#560：report --host 支持算力池入口 pool / pool:<id>，普通用户按 resolve_pool(..., who=who) 校验可见性，管理员放行。"""
        admin = make_token("boss", role="admin", scopes=("project",))
        amy = make_token("amy", role="user", scopes=("project",))
        carol = make_token("carol", role="user", scopes=("project",))
        K.hosts_file().write_text(
            '[[hosts]]\nid = "g1"\nssh = "remote-g1"\nworker_home = "/data/wh"\n'
            '[[hosts]]\nid = "g2"\nssh = "remote-g2"\nworker_home = "/data/wh"\n'
            '[pools.shared]\nlabel = "公共池"\nhosts = ["g1"]\nmembers = ["amy", "carol"]\n'
            '[pools.vip]\nlabel = "VIP池"\nhosts = ["g2"]\nmembers = ["carol"]\n',
            encoding="utf-8",
        )
        PJ.put_config("pa", 'id = "pa"\n', {}, owner="amy")
        PJ.put_config("pc", 'id = "pc"\n', {}, owner="carol")
        url = self.wan + "/api/report"

        # 普通用户 amy（仅可见 pool:shared）：有权池与单池裸 pool 均放行
        self.assertEqual(self.call(url, {"title": "池报告", "evidence": "e1", "project": "pa", "host": "pool:shared"}, tok=amy)[0], 201)
        self.assertEqual(self.call(url, {"title": "裸池报告", "evidence": "e2", "project": "pa", "host": "pool"}, tok=amy)[0], 201)
        # 普通用户 amy 报告无权池或不存在池：均 403「只能报告你可见的主机」（防枚举）
        for bad_pool in ("pool:vip", "pool:ghost"):
            st, _, raw = self.call(url, {"title": "越权池", "evidence": "e3", "project": "pa", "host": bad_pool}, tok=amy)
            self.assertEqual(st, 403, f"expected 403 for {bad_pool}")
            self.assertIn("只能报告你可见的主机", json.loads(raw)["error"])

        # 多池普通用户 carol：裸 pool 报 400 要求显式指定池入口，显式命名池放行
        st_amb, _, raw_amb = self.call(url, {"title": "多池歧义", "evidence": "e4", "project": "pc", "host": "pool"}, tok=carol)
        self.assertEqual(st_amb, 400)
        self.assertIn("pool:shared", json.loads(raw_amb)["error"])
        self.assertIn("pool:vip", json.loads(raw_amb)["error"])
        self.assertEqual(self.call(url, {"title": "多池显式", "evidence": "e5", "project": "pc", "host": "pool:vip"}, tok=carol)[0], 201)

        # 管理员报告任意池均放行
        self.assertEqual(self.call(url, {"title": "管理员池报告", "evidence": "e6", "host": "pool:vip"}, tok=admin)[0], 201)
        self.assertEqual(self.call(url, {"title": "管理员池报告2", "evidence": "e7", "host": "pool:shared"}, tok=admin)[0], 201)

    def test_worker_add_pool_immediate_queue_ls_and_wake_dirty(self):
        """#560：worker add pool:<id> 成功后立即经 QCTL.record_reg 更新快照使 queue ls 零延迟命中，且 worker 写操作触发 wake_dirty()。"""
        amy = make_token("amy", role="user", scopes=("project",))
        qroot = Path(self.tmp.name) / "proj_pa"
        (qroot / "queues").mkdir(parents=True)
        (qroot / "queues" / "exp.txt").write_text("t1 | echo hi # gpus=0\n", encoding="utf-8")
        wh = Path(self.tmp.name) / "wh"
        wh.mkdir()
        K.hosts_file().write_text(
            f'[[hosts]]\nid = "g1"\nssh = "remote-g1"\nworker_home = "{wh}"\npython = "{sys.executable}"\n'
            f'[pools.shared]\nlabel = "公共池"\nhosts = ["g1"]\nmembers = ["amy"]\n',
            encoding="utf-8",
        )
        PJ.put_config("pa", 'id = "pa"\n', {}, owner="amy")
        # 落盘空 regs 的全局快照，模拟后台采集尚未跑完下一轮
        save_json(state_dir() / "snapshot.json", {"generated": time.time(), "hosts": [], "regs": []})

        def _local_ssh(_h, cmd, *, stdin=None, **_kw):
            import subprocess
            cp = subprocess.run(cmd, shell=True, input=stdin, text=True, capture_output=True)
            return cp.returncode, cp.stdout + cp.stderr

        with mock.patch.object(S.A.W, "run_out", return_value=(0, "added\n")), \
             mock.patch.object(S.QCTL.W, "ssh", _local_ssh), \
             mock.patch.object(self.srv.overview, "wake_dirty", wraps=self.srv.overview.wake_dirty) as spy_wd:
            self.srv.overview.wake.clear()
            st_add, _, raw_add = self.call(
                self.wan + "/api/worker/add",
                {"host": "pool:shared", "args": [str(qroot), "queues/exp.txt"], "project": "pa"},
                tok=amy,
            )
            self.assertEqual(st_add, 200)
            self.assertEqual(json.loads(raw_add)["rc"], 0)
            self.assertEqual(spy_wd.call_count, 1)
            self.assertTrue(self.srv.overview.wake.is_set())

            # 不等待后台采集，立即 queue ls 零延迟命中刚登记的池清单
            st_ls, _, raw_ls = self.call(self.wan + "/api/queue/ls?project=pa", tok=amy)
            self.assertEqual(st_ls, 200)
            qs = json.loads(raw_ls)["queues"]
            self.assertEqual(len(qs), 1)
            self.assertEqual(qs[0]["host"], "pool:shared")
            self.assertEqual(qs[0]["jobs"], "queues/exp.txt")
            self.assertEqual(len(qs[0]["rows"]), 1)
            self.assertEqual(qs[0]["rows"][0]["name"], "t1")

            st_ls_h, _, raw_ls_h = self.call(self.wan + "/api/queue/ls?project=pa&host=pool:shared", tok=amy)
            self.assertEqual(st_ls_h, 200)
            self.assertEqual(len(json.loads(raw_ls_h)["queues"]), 1)

            # 只读 worker/status 不触发 wake_dirty()
            self.assertEqual(self.call(self.wan + "/api/worker/status", {"host": "pool:shared"}, tok=amy)[0], 200)
            self.assertEqual(spy_wd.call_count, 1)

            # 写操作 worker/rm 成功触发 wake_dirty()
            st_rm, _, raw_rm = self.call(
                self.wan + "/api/worker/rm",
                {"host": "pool:shared", "args": [str(qroot), "queues/exp.txt"]},
                tok=amy,
            )
            self.assertEqual(st_rm, 200)
            self.assertEqual(json.loads(raw_rm)["rc"], 0)
            self.assertEqual(spy_wd.call_count, 2)

        # 失败的 worker/add（rc != 0）不触发 wake_dirty()
        with mock.patch.object(S.A.W, "run_out", return_value=(1, "boom\n")), \
             mock.patch.object(self.srv.overview, "wake_dirty", wraps=self.srv.overview.wake_dirty) as spy_fail:
            st_bad, _, raw_bad = self.call(
                self.wan + "/api/worker/add",
                {"host": "pool:shared", "args": [str(qroot), "queues/fail.txt"], "project": "pa"},
                tok=amy,
            )
            self.assertEqual(st_bad, 200)
            self.assertEqual(json.loads(raw_bad)["rc"], 1)
            self.assertEqual(spy_fail.call_count, 0)

    def test_user_project_quota(self):
        # 普通用户名下的项目（含已归档的）最多 USER_PROJECTS 个（#18）：再登记新的回 409；已登记的照常推，管理员不受限
        amy = make_token("amy", role="user", scopes=("project",))
        admin = make_token("boss", role="admin", scopes=("project",))
        put = lambda pid, tok, **kw: self.call(self.lan + f"/api/project/{pid}/config", {"text": f'id = "{pid}"\n', "files": {}}, tok=tok, method="PUT", **kw)   # noqa: E731
        with mock.patch.object(S.U, "USER_PROJECTS", 2):
            self.assertEqual(put("e1", amy)[0], 200)
            status, hd, _ = put("e2", amy)
            self.assertEqual(status, 200)
            PJ.archive("e1", {"generated": time.time(), "no_work_since": time.time() - 100, "lanes": []}, {"generated": time.time(), "hosts": [], "regs": []})
            status, _, raw = put("e3", amy)
            self.assertEqual(status, 409)
            self.assertIn("2 个", json.loads(raw)["error"])
            self.assertFalse(PJ.cfg_file("e3").is_file())
            self.assertEqual(put("e2", amy, headers={"If-Match": hd["ETag"]})[0], 200)   # 已登记的照常推
            self.assertEqual(put("e4", admin)[0], 200)

    def test_object_checks_live_in_own(self):
        """对象鉴权只在 _own 定（#19）：登记新项目的名额、撤别人下的暂停不靠业务函数各自补；业务函数在锁里再核用的是 _own 给的同一份 guard。"""
        amy = make_token("amy", role="user", scopes=("project",))
        admin = make_token("boss", role="admin", scopes=("admin", "project"))
        PJ.put_config("exp", 'id = "exp"\n', owner="amy")
        put = lambda pid: self.call(self.lan + f"/api/project/{pid}/config", {"text": f'id = "{pid}"\n', "files": {}}, tok=amy, method="PUT")   # noqa: E731
        with mock.patch.object(S.U, "USER_PROJECTS", 1), mock.patch.object(S.PJ, "put_config") as stub:
            status, _, raw = put("e2")
            self.assertEqual(status, 409, raw)
            stub.assert_not_called()
        self.assertEqual(self.call(self.lan + "/sched/pause", {"project": "exp"}, tok=admin)[0], 200)
        with mock.patch.object(S.A, "override") as ov, mock.patch.object(S, "set_sched_ovr") as sso:
            for path, data in (("/api/override/resume", {"target": "exp"}), ("/sched/resume", {"project": "exp"})):
                self.assertEqual(self.call(self.lan + path, data, tok=amy)[0], 403, path)
            ov.assert_not_called()
            sso.assert_not_called()
        self.assertEqual(self.call(self.lan + "/api/override/resume", {"target": "exp"}, tok=admin)[0], 200)

    def test_minimum_client_and_version_metadata(self):
        code = fixtures.add_account("boss", "admin", "本机命令行")
        _, headers, _ = self.call(self.lan + "/api/setup", {"name": "boss", "code": code, "password": "correct horse"})
        sid = headers["Set-Cookie"].split(";")[0].split("=", 1)[1]
        raw, _ = U.token_add("boss", "命令行", ["project"])
        self.srv.min_client_commit = "a" * 40
        version = {"X-Labmon-Client": "b" * 40}
        with mock.patch("labmon.serve.DI.client_status", return_value="below_minimum"):
            status, _, body = self.call(self.lan + "/api/hosts", tok=raw, headers=version)
            self.assertEqual(status, 426)
            self.assertEqual(json.loads(body)["reason"], "client_outdated")
            self.assertEqual(json.loads(body)["commit"], S.DP.RUNNING["commit"])     # 在跑的提交：wait 自动更新时核对下载的版本（#17）
            self.assertEqual(self.call(self.lan + "/api/hosts", tok=raw)[0], 200)
            self.assertEqual(self.call(self.lan + "/api/hosts", cookie=sid, headers=version)[0], 200)
            self.assertEqual(self.call(self.lan + "/api/me", tok=raw, headers=version)[0], 200)
            token = json.loads(self.call(self.lan + "/api/me", cookie=sid)[2])["tokens"][0]
            self.assertEqual(token["client_commit"], "b" * 40)
            self.assertEqual(token["client_status"], "below_minimum")
            self.assertGreater(token["client_seen"], 0)
            self.assertNotIn(raw, json.dumps(token))
            with mock.patch("labmon.serve.LS.primary", return_value=False):
                status, _, body = self.call(self.lan + "/api/hosts", tok=raw, headers=version)
                self.assertEqual(status, 409)
                self.assertTrue(json.loads(body)["standby"])

    def test_unknown_client_version_is_not_refused(self):
        # #17：比看板新、分支上跑、冷备回退后的客户端不在运行版本的祖先链上（unknown）：只提示，不当太旧拒绝
        raw = make_token(scopes=("project",))
        self.srv.min_client_commit = "a" * 40
        with mock.patch("labmon.serve.DI.client_status", return_value="unknown"):
            self.assertEqual(self.call(self.lan + "/api/hosts", tok=raw, headers={"X-Labmon-Client": "c" * 40})[0], 200)

    def test_cli_version_response_headers_and_hint(self):
        # #432：已鉴权 CLI 响应统一附带 X-Labmon-Commit 与 X-Labmon-Skill-Changed；未鉴权与公开端点不泄露；
        # client.call / client.run 在 stderr 打印 1 行且同进程去重、stdout/--json 干净，wait/check/update 不重复。
        import io
        from labmon import __main__ as cli_main
        from labmon import client as CL
        from labmon import dist as DI

        raw = make_token(scopes=("project",))
        old_commit = "1" * 40
        srv_commit = "2" * 40
        cli_hdr = {"X-Labmon-Client": old_commit}

        with mock.patch.dict(S.DP.RUNNING, {"commit": srv_commit}), \
                mock.patch("labmon.serve.DI.client_status", return_value="outdated"), \
                mock.patch("labmon.serve.DI.skill_diff_commits", return_value=["SKILL.md「排任务」", "新增 colab.md"]):
            # 1) 未鉴权（401）与公开端点（/healthz、/login）绝不泄露 X-Labmon-Commit / X-Labmon-Skill-Changed
            for url in (self.lan + "/api/hosts", self.lan + "/healthz", self.lan + "/login"):
                _, h, _ = self.call(url, headers=cli_hdr)
                self.assertIsNone(h.get("X-Labmon-Commit"), url)
                self.assertIsNone(h.get("X-Labmon-Skill-Changed"), url)

            # 2) 已鉴权但未带 X-Labmon-Client 的请求（浏览器）不附带 CLI 响应头
            st, h, _ = self.call(self.lan + "/api/hosts", tok=raw)
            self.assertEqual(st, 200)
            self.assertIsNone(h.get("X-Labmon-Commit"))
            self.assertIsNone(h.get("X-Labmon-Skill-Changed"))

            # 3) 已鉴权且带 X-Labmon-Client 的普通 CLI 请求附带完整提交号与 ASCII 安全 skill 变更文件名
            st, h, _ = self.call(self.lan + "/api/hosts", tok=raw, headers=cli_hdr)
            self.assertEqual(st, 200)
            self.assertEqual(h.get("X-Labmon-Commit"), srv_commit)
            self.assertEqual(h.get("X-Labmon-Skill-Changed"), "SKILL.md,colab.md")

            # 4) 经 client.run(--json) / client.call 触发：stderr 打 1 行含 skill 文件名，stdout/--json 干净，同进程最多 1 次
            out, err = io.StringIO(), io.StringIO()
            with mock.patch.object(CL, "servers", return_value=[{"url": self.lan, "ctx": None}]), \
                    mock.patch.object(CL, "token", return_value=raw), \
                    mock.patch.object(DI, "version", return_value=old_commit), \
                    mock.patch.object(DI, "installed", return_value=True), \
                    mock.patch.object(CL, "_STALE_HINTED", False), \
                    mock.patch.object(CL, "_SUPPRESS_STALE", 0), \
                    mock.patch("sys.stdout", out), mock.patch("sys.stderr", err):
                rc = CL.run("GET", "/api/hosts", as_json=True)
                self.assertEqual(rc, 0)
                # stdout 是合法 JSON，不含 [labmon] 提示
                json.loads(out.getvalue())
                self.assertNotIn("[labmon]", out.getvalue())
                # stderr 恰好 1 行提示且包含 skill 变更文件名
                lines = [ln for ln in err.getvalue().splitlines() if ln.strip()]
                self.assertEqual(len(lines), 1, err.getvalue())
                self.assertIn("SKILL.md", lines[0])
                self.assertIn("colab.md", lines[0])
                self.assertIn("labmon update", lines[0])
                # 同一进程内第二次 client.call 不重复打印
                CL.call("GET", "/api/hosts")
                lines2 = [ln for ln in err.getvalue().splitlines() if ln.strip()]
                self.assertEqual(len(lines2), 1, err.getvalue())

            # 5) cmd_check 与 cmd_wait（suppress_stale_hint）内不经响应头重复打印
            cfg = Path(self.tmp.name) / "monitor.toml"
            cfg.write_text('id = "demo"\ninterval = 60\n')
            out_c, err_c = io.StringIO(), io.StringIO()
            with mock.patch.object(CL, "servers", return_value=[{"url": self.lan, "ctx": None}]), \
                    mock.patch.object(CL, "token", return_value=raw), \
                    mock.patch.object(DI, "version", return_value=old_commit), \
                    mock.patch.object(DI, "installed", return_value=True), \
                    mock.patch.object(DI, "skill_problem_hint", return_value=None), \
                    mock.patch.object(CL, "_STALE_HINTED", False), \
                    mock.patch.object(CL, "_SUPPRESS_STALE", 0), \
                    mock.patch("labmon.serve.A.check", return_value={"rc": 0, "out": "ok\n", "after": []}), \
                    mock.patch("labmon.__main__.PS.status", return_value={"act": "same"}), \
                    mock.patch("labmon.__main__.PS.say", return_value="一致"), \
                    mock.patch("sys.stdout", out_c), mock.patch("sys.stderr", err_c):
                rc = cli_main.cmd_check(str(cfg))
                self.assertEqual(rc, 0)
                self.assertEqual(out_c.getvalue().count("labmon update"), 1)
                self.assertEqual(err_c.getvalue(), "")

            out_w, err_w = io.StringIO(), io.StringIO()
            with mock.patch.object(CL, "servers", return_value=[{"url": self.lan, "ctx": None}]), \
                    mock.patch.object(CL, "token", return_value=raw), \
                    mock.patch.object(DI, "version", return_value=old_commit), \
                    mock.patch.object(DI, "installed", return_value=False), \
                    mock.patch.object(DI, "skill_problem_hint", return_value=None), \
                    mock.patch.object(CL, "_STALE_HINTED", False), \
                    mock.patch.object(CL, "_SUPPRESS_STALE", 0), \
                    mock.patch("labmon.__main__._sync", return_value={"act": "ok"}), \
                    mock.patch("labmon.serve.WT.wait", return_value={"watch": None, "new": {"a": "告警"}, "jobs": [], "done": False}), \
                    mock.patch("sys.stdout", out_w), mock.patch("sys.stderr", err_w):
                rc = cli_main.cmd_wait(str(cfg))
                self.assertEqual(rc, 1)
                self.assertEqual(err_w.getvalue().count("含 skill 变更"), 1, err_w.getvalue())

            # 6) client.update() 内也不触发响应头重复提示
            out_u, err_u = io.StringIO(), io.StringIO()
            with mock.patch.object(CL, "servers", return_value=[{"url": self.lan, "ctx": None}]), \
                    mock.patch.object(CL, "token", return_value=raw), \
                    mock.patch.object(DI, "version", return_value=old_commit), \
                    mock.patch.object(DI, "installed", return_value=True), \
                    mock.patch.object(DI, "ensure_skill", return_value=[]), \
                    mock.patch.object(DI, "skill_status_lines", return_value=[]), \
                    mock.patch.object(CL, "_STALE_HINTED", False), \
                    mock.patch.object(CL, "_SUPPRESS_STALE", 0), \
                    mock.patch.object(CL, "install_update", side_effect=lambda **kw: (CL.call("GET", "/api/hosts"), (srv_commit, None))[1]), \
                    mock.patch("sys.stdout", out_u), mock.patch("sys.stderr", err_u):
                rc = CL.update()
                self.assertEqual(rc, 0)
                self.assertEqual(err_u.getvalue(), "")

    def test_login_required_even_from_localhost(self):
        # 以前本机来的请求一律放行（trust_local）：现在两个入口都要登录
        for base in (self.lan, self.wan):
            code, h, _ = self.call(base + "/")
            self.assertEqual((code, h["Location"]), (302, "login?next="))
            code, h, _ = self.call(base + "/p/x/")
            self.assertEqual((code, h["Location"]), (302, "../../login?next=p/x/"))
            for path in ("/overview.json", "/records.json", "/api/me", "/fleet/op.json"):
                self.assertEqual(self.call(base + path)[0], 401, path)
            self.assertEqual(self.call(base + "/collect", {})[0], 401)
        code, _, body = self.call(self.lan + "/login")
        self.assertEqual(code, 200)
        self.assertIn('"empty": true', body.decode())                     # 还没有账号：页面上写怎么在本机建第一个管理员

    def test_setup_login_logout_cookie(self):
        code = fixtures.add_account("boss", "admin", "本机命令行")
        st, h, body = self.call(self.lan + "/api/setup", {"name": "boss", "code": code, "password": "correct horse"})
        self.assertEqual(st, 200, body)
        ck = h["Set-Cookie"]
        self.assertRegex(ck, r"^labmon_s=[^;]+; Path=/; Max-Age=2592000; HttpOnly; SameSite=Strict$")   # 内网入口没配证书：不加 Secure（配了的见 test_public.TlsTest）
        sid = ck.split(";")[0].split("=", 1)[1]
        me = json.loads(self.call(self.lan + "/api/me", cookie=sid)[2])
        self.assertEqual((me["name"], me["admin"], me["ops"], me["write"], me["entry"], len(me["sessions"])), ("boss", True, True, True, "lan", 1))
        page = self.call(self.lan + "/", cookie=sid)[2].decode()
        self.assertIn('let ME = {"name": "boss"', page)                     # 发页面时填进 ME
        self.assertIn("srv-secret-id", page)                                # 管理员看得到组内服务器
        self.assertEqual(self.call(self.lan + "/login?next=p/x/", cookie=sid)[1]["Location"], "./p/x/")    # 已登录：直接回去
        self.assertEqual(self.call(self.lan + "/login?next=//evil.example", cookie=sid)[1]["Location"], "./")
        st, h, _ = self.call(self.wan + "/api/login", {"name": "boss", "password": "correct horse"})
        self.assertEqual(st, 200)
        self.assertTrue(h["Set-Cookie"].endswith("; Secure"))               # 公网入口只经 HTTPS 反代用
        st, h, _ = self.call(self.lan + "/api/logout", {}, cookie=sid)
        self.assertEqual((st, "Max-Age=0" in h["Set-Cookie"]), (200, True))
        self.assertEqual(self.call(self.lan + "/api/me", cookie=sid)[0], 401)   # 退出后会话作废

    def test_public_platform_permission_switch(self):
        admin = make_token()
        body = {"name": "boss", "enabled": True}
        self.assertEqual(self.call(self.wan + "/api/users/public-ops", body, tok=admin)[0], 404)
        self.assertEqual(self.call(self.lan + "/api/users/public-ops", body, tok=admin)[0], 200)
        fake = lambda handler, *args: handler._json(200, {"ok": True})
        with mock.patch.object(Handler, "_fleet_op", fake):
            self.assertEqual(self.call(self.wan + "/fleet/op/sync", {}, tok=admin)[0], 200)
            self.assertTrue(json.loads(self.call(self.wan + "/api/me", tok=admin)[2])["ops"])
            for path in ("/api/admin/deploy", "/api/worker/start"):
                self.assertEqual(self.call(self.wan + path, {}, tok=admin)[0], 404)
            self.call(self.lan + "/api/users/public-ops", {**body, "enabled": False}, tok=admin)
            self.assertEqual(self.call(self.wan + "/fleet/op/sync", {}, tok=admin)[0], 403)

    def test_backup_and_accounts_only_on_lan(self):
        # #17：冷备与账号管理只在内网入口（公网入口当没这条路由，开了公网平台许可也一样）；冷备拉取本来就走内网入口（docs/deploy.md）
        admin, backup = make_token(), make_token(scopes=("backup",))
        self.call(self.lan + "/api/users/public-ops", {"name": "boss", "enabled": True}, tok=admin)
        self.assertEqual(self.call(self.wan + "/api/admin/backup", tok=backup)[0], 404)
        self.assertEqual(self.call(self.wan + "/api/users", tok=admin)[0], 404)
        for act in ("add", "role", "reset", "revoke", "remove", "hosts"):
            self.assertEqual(self.call(self.wan + "/api/users/" + act, {"name": "amy"}, tok=admin)[0], 404, act)
        self.assertEqual(self.call(self.lan + "/api/users", tok=admin)[0], 200)
        with mock.patch("labmon.serve.BK.make_bytes", return_value=("b.tar.gz", b"x")):
            self.assertEqual(self.call(self.lan + "/api/admin/backup", tok=backup)[0], 200)

    def test_public_entry_has_no_platform_ops(self):
        hit = []
        fake = lambda self, *a: (hit.append(self.path), self._json(200, {"ok": True}))   # noqa: E731
        admin = make_token()
        with mock.patch.object(Handler, "_fleet_op", fake), mock.patch.object(Handler, "_probe", fake), mock.patch.object(Handler, "_renew", fake):
            for path in ("/fleet/op/sync", "/fleet/probe/s1", "/renew/a/reserve"):
                for tok in (admin, None):                                    # 公网入口：登没登录都当没这条路由
                    code, _, body = self.call(self.wan + path, {}, tok=tok)
                    self.assertEqual(code, 403 if tok else 401, path)
                self.assertEqual(self.call(self.lan + path, {}, tok=admin)[0], 200, path)
            proj = make_token(scopes=("project",))
            user = make_token("amy", role="user", scopes=("read",))
            for tok in (proj, user):                                         # project 令牌、普通用户：平台操作 403
                self.assertEqual(self.call(self.lan + "/fleet/op/renew", {}, tok=tok)[0], 403)
            self.assertEqual(hit, ["/fleet/op/sync", "/fleet/probe/s1", "/renew/a/reserve"])
        self.assertEqual(self.call(self.lan + "/collect", {}, tok=user)[0], 403)
        self.assertEqual(self.call(self.lan + "/sched/pause", {"project": "x"}, tok=user)[0], 403)
        self.assertEqual(self.call(self.lan + "/sched/weight", {"project": "x"}, tok=user)[0], 403)
        me = json.loads(self.call(self.wan + "/api/me", tok=admin)[2])
        self.assertEqual((me["admin"], me["ops"], me["entry"]), (True, False, "public"))     # 管理员从公网入口来：页面上那些位置写“要在内网入口做”

    def test_fleet_identity_uses_authenticated_account(self):
        Path(os.environ["LABMON_HOSTS"]).write_text('[fleet]\nme = "legacy"\n')
        first, second = make_token("boss"), make_token("other")
        for token, name in ((first, "boss"), (second, "other")):
            me = json.loads(self.call(self.lan + "/api/me", tok=token)[2])
            self.assertEqual(me["fleet_person"], name)
        with mock.patch("labmon.serve.FB.preview", return_value={}) as plan:
            self.assertEqual(self.call(self.lan + "/fleet/plan.json?person=somebody", tok=second)[0], 200)
            self.assertEqual(plan.call_args.kwargs["account"], "other")
            self.assertIsNone(plan.call_args.kwargs["spec"])
            self.assertEqual(self.call(self.lan + "/fleet/plan.json?kind=move&sid=b&spec=sB", tok=second)[0], 200)
            self.assertEqual(plan.call_args.args[1:3], ("move", "b"))
            self.assertEqual(plan.call_args.kwargs["spec"], "sB")
        with mock.patch.object(S.F, "conf", return_value={"servers": []}), mock.patch.object(S.L, "check", return_value={"ok": True}), \
                mock.patch.object(S.FO, "start") as start, mock.patch.object(S.FO, "view", return_value={"ok": True}):
            self.assertEqual(self.call(self.lan + "/fleet/op/move", {"ids": ["b"], "spec": "sB", "ack": ["b"]}, tok=second)[0], 200)
            self.assertEqual((start.call_args.args[0], start.call_args.kwargs["ids"], start.call_args.kwargs["spec"],
                              start.call_args.kwargs["ack"], start.call_args.kwargs["account"]),
                             ("move", ["b"], "sB", ["b"], "other"))
            self.assertEqual(self.call(self.lan + "/fleet/op/swap", {"ids": ["b"], "person": "DD", "spec": "sB"}, tok=second)[0], 200)
            self.assertEqual((start.call_args.args[0], start.call_args.kwargs["spec"]), ("swap", "sB"))
            self.assertEqual(self.call(self.wan + "/fleet/op/move", {"ids": ["b"], "spec": "sB"}, tok=second)[0], 403)
        with mock.patch("labmon.serve.A.borrow", return_value={"rc": 0}) as borrow:
            self.assertEqual(self.call(self.lan + "/api/borrow", {"id": "s", "account": "boss"}, tok=second)[0], 200)
            self.assertEqual(borrow.call_args.kwargs["account"], "other")

    def test_fleet_pools_routes_and_auth(self):
        """#328：GET /fleet/pools.json 与 POST /fleet/pools/refresh 鉴权矩阵（普通用户 403、内网管理员含 read 令牌可调、公网需 can_ops）。"""
        read_tok = make_token("boss", scopes=("read",))
        adm_tok = make_token("boss", scopes=("read", "project", "admin"))
        amy_tok = make_token("amy", role="user", scopes=("read", "project"))
        pub_no_ops = make_token("pubadm", scopes=("read", "admin"))

        sample = {"t": 1794000000, "pools": {"pool-a": {"private": False, "specs": []}}, "session": {"logged_in": True, "state": "ok"}}
        ref_out = {**sample, "cached": False, "stale": False, "note": None}

        with mock.patch.object(S.FO, "pools_view", return_value=sample), \
                mock.patch.object(S.FO, "refresh_pools", return_value=ref_out) as ref, \
                mock.patch.object(S.L, "check", return_value={"ok": True}):
            # GET /fleet/pools.json：普通用户 403，管理员 200
            self.assertEqual(self.call(self.lan + "/fleet/pools.json", tok=amy_tok)[0], 403)
            st, _, raw = self.call(self.lan + "/fleet/pools.json", tok=read_tok)
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw)["t"], 1794000000)

            # POST /fleet/pools/refresh：普通用户 403
            self.assertEqual(self.call(self.lan + "/fleet/pools/refresh", {}, tok=amy_tok)[0], 403)
            # 内网管理员（含仅 read 令牌）200
            st, _, raw = self.call(self.lan + "/fleet/pools/refresh", {}, tok=read_tok)
            self.assertEqual(st, 200)
            self.assertFalse(json.loads(raw)["cached"])
            self.assertEqual(ref.call_count, 1)
            # 公网未开 public_ops 管理员 403；公网仅 read 令牌 403
            self.assertEqual(self.call(self.wan + "/fleet/pools/refresh", {}, tok=pub_no_ops)[0], 403)
            self.assertEqual(self.call(self.wan + "/fleet/pools/refresh", {}, tok=read_tok)[0], 403)
            # 公网开启 public_ops 且带 admin 令牌的管理员 200
            U.set_public_ops("boss", True, "boss")
            st, _, _ = self.call(self.wan + "/fleet/pools/refresh", {}, tok=adm_tok)
            self.assertEqual(st, 200)
            self.assertEqual(ref.call_count, 2)

        # 备用机回 409
        with mock.patch.object(S.LS, "primary", return_value=False):
            self.assertEqual(self.call(self.lan + "/fleet/pools/refresh", {}, tok=read_tok)[0], 409)

    def test_account_people_conflicts_do_not_merge_or_change_access(self):
        """账号库里两个账号绑到同一人（手改出来的）：两边都不认这人，管理员照样能登录、管账号；再给这人开账号 409（#19：只认账号库的绑定）。"""
        from labmon import fleetboot as FB
        boss, other = make_token("boss"), make_token("other")
        FB.set_person("OWNER", create=True, roster_only=True)
        with S.U._edit() as d:
            d["users"]["boss"]["fleet_person"] = "owner"
            d["users"]["other"]["fleet_person"] = "OWNER"
        rc, _, body = self.call(self.lan + "/api/users/add", {"name": "owner", "person": "OWNER"}, tok=boss)
        self.assertEqual(rc, 409)
        self.assertIn("已开通账号", json.loads(body)["error"])
        rc, _, body = self.call(self.lan + "/api/users", tok=boss)
        self.assertEqual(rc, 200)
        for account in json.loads(body)["users"]:
            self.assertIsNone(account["fleet_person"])
            self.assertIn("对应多个账号", account["fleet_person_error"])
        rc, _, body = self.call(self.lan + "/api/me", tok=other)
        self.assertEqual(rc, 200)
        self.assertIsNone(json.loads(body)["fleet_person"])
        S.U.bind_person("boss", "boss", "本机命令行")                          # 冲突的一方改绑别人：另一方就认得出了
        self.assertEqual(json.loads(self.call(self.lan + "/api/me", tok=other)[2])["fleet_person"], "OWNER")
        read = S.U.token_add("boss", "读页面", ["read"])[0]
        self.assertEqual(self.call(self.lan + "/api/users", tok=read)[0], 403)

    def test_platform_post_reads_body_before_operation(self):
        admin = make_token()
        cfg = {"servers": [{"id": "s1"}]}
        cases = (("/fleet/probe/s1", {"servers": [{"id": "s1"}]}), ("/renew/a/reserve", {"msg": "已预备"}))
        with mock.patch.object(S.F, "conf", return_value=cfg), mock.patch.object(S.L, "check", return_value={"ok": True}), \
                mock.patch.object(self.srv.fleet, "tick") as probe, mock.patch.object(S.FV, "view", return_value=cfg), \
                mock.patch.object(S, "active_hosts", return_value=[{"id": "a"}]), mock.patch.object(S.R, "reserve", return_value="已预备") as reserve:
            for path, expected in cases:
                with self.subTest(path=path):
                    probe.reset_mock()
                    reserve.reset_mock()
                    url = self.lan + path
                    for body, headers in (([], {}), ({}, {"Content-Length": "-1"}), ({}, {"Content-Length": "bad"})):
                        self.assertEqual(self.call(url, body, tok=admin, headers=headers)[0], 400)
                    self.assertEqual(self.call(url, [], tok=None)[0], 401)
                    with mock.patch.object(S.LS, "primary", return_value=False):
                        status, _, body = self.call(url, [], tok=admin)
                        self.assertEqual(status, 409)
                        self.assertTrue(json.loads(body)["standby"])
                    probe.assert_not_called()
                    reserve.assert_not_called()
                    for body in ({}, None):
                        status, _, reply = self.call(url, body, tok=admin, method="POST", headers={"Content-Type": "application/json"})
                        self.assertEqual((status, json.loads(reply)), (200, expected))
                    acted = probe if path.startswith("/fleet/") else reserve
                    self.assertEqual(acted.call_count, 2)

    def test_user_sees_no_fleet(self):
        user = make_token("amy", role="user", scopes=("read",))
        K.hosts_file().write_text('[[hosts]]\nid = "a"\nssh = "remote-a"\nusers = ["amy"]\n')
        ov = json.loads(self.call(self.lan + "/overview.json", tok=user)[2])
        self.assertEqual((ov["fleet"], ov["wake"], ov["notices"], ov["disk"]),
                         (None, [], [], {"df": {"free": 1, "used": 1, "total": 2}, "person": "amy", "owners": [], "alerts": []}))
        self.assertIsNone(ov["pool"])
        self.assertEqual([c[0] for c in ov["event_cats"]], ["link", "queue"])
        page = self.call(self.lan + "/", tok=user)[2].decode()
        self.assertNotIn("srv-secret-id", page)                             # 现渲染的：不发磁盘上带全量数据的 index.html
        self.assertNotIn("某人甲", page)
        self.assertIn('"role": "user"', page)
        for path in ("/fleet/op.json", "/fleet/s1.json", "/fleet/person/x.json", "/fleet/plan.json", "/api/users"):
            self.assertEqual(self.call(self.lan + path, tok=user)[0], 403, path)
        rec = json.loads(self.call(self.lan + "/records.json?cats=1", tok=user)[2])
        self.assertEqual([r["msg"] for r in rec["rows"]], ["a 掉线"])
        self.assertEqual(rec["cats"], {"link": 1})
        admin = make_token()
        self.assertEqual(len(json.loads(self.call(self.lan + "/records.json", tok=admin)[2])["rows"]), 3)

    def test_member_portal_routes_and_isolation(self):
        """#211：普通用户可读自己持有服务器曲线与本人共享盘；他人与不存在 ID 统一 403；换人或改绑后旧持有人立即 403；管理路由与平台写路由均 403。"""
        from labmon import fleetboot as FB
        FB.set_person("OWNER", create=True, roster_only=True)
        FB.set_person("OTHER", create=True, roster_only=True)
        write_atomic(K.hosts_file(), 
            '[fleet]\n'
            '[[fleet.servers]]\nid = "s-own"\nholder = "OWNER"\nssh = "root@192.0.2.10"\nport = 15101\npool = "p1"\n'
            '[[fleet.servers]]\nid = "s-other"\nholder = "OTHER"\nssh = "root@192.0.2.11"\nport = 15102\npool = "p1"\n'
        )
        amy = make_token("amy", role="user", scopes=("read", "project"))
        bob = make_token("bob", role="user", scopes=("read", "project"))
        with S.U._edit() as d:
            d["users"]["amy"]["fleet_person"] = "OWNER"
            d["users"]["bob"]["fleet_person"] = "OTHER"
        admin = make_token("boss")
        # 1. 曲线路由：本人 200，他人与不存在 ID 统一 403（防 ID 枚举）
        with mock.patch.object(S.FV, "detail", return_value={"id": "s-own", "series": [{"t": 1}]}):
            rc, _, body = self.call(self.lan + "/fleet/s-own.json", tok=amy)
            self.assertEqual((rc, json.loads(body)["id"]), (200, "s-own"))
            self.assertEqual(self.call(self.lan + "/fleet/s-own.json", tok=admin)[0], 200)
        for path in ("/fleet/s-other.json", "/fleet/s-ghost.json", "/fleet/op.json", "/fleet/plan.json",
                     "/fleet/person/OWNER.json", "/fleet/person/OTHER.json"):
            self.assertEqual(self.call(self.lan + path, tok=amy)[0], 403, path)
        # 平台写路由仍 403
        for path in ("/fleet/op/renew", "/fleet/op/off", "/fleet/op/swap", "/fleet/probe/s-own", "/renew/s-own/reserve"):
            self.assertEqual(self.call(self.lan + path, {}, tok=amy)[0], 403, path)
        # 2. 换人后旧持有人立即 403，新持有人立即 200
        write_atomic(K.hosts_file(), 
            '[fleet]\n'
            '[[fleet.servers]]\nid = "s-own"\nholder = "OTHER"\nssh = "root@192.0.2.10"\nport = 15101\npool = "p1"\n'
            '[[fleet.servers]]\nid = "s-other"\nholder = "OTHER"\nssh = "root@192.0.2.11"\nport = 15102\npool = "p1"\n'
        )
        self.assertEqual(self.call(self.lan + "/fleet/s-own.json", tok=amy)[0], 403)
        with mock.patch.object(S.FV, "detail", return_value={"id": "s-own", "series": []}):
            self.assertEqual(self.call(self.lan + "/fleet/s-own.json", tok=bob)[0], 200)
        # 3. 改绑 fleet_person 后旧绑定立即失效
        FB.set_person("NEWP", create=True, roster_only=True)
        with S.U._edit() as d:
            d["users"]["bob"]["fleet_person"] = "NEWP"
        self.assertEqual(self.call(self.lan + "/fleet/s-own.json", tok=bob)[0], 403)
        # 4. /api/me 对普通用户返回本人 fleet_person（不含 person 键，供前端 mySchedGroup 等直接消费，#832），不泄露冲突报错
        me_amy = json.loads(self.call(self.lan + "/api/me", tok=amy)[2])
        self.assertEqual(me_amy["fleet_person"], "OWNER")
        self.assertNotIn("person", me_amy)
        self.assertNotIn("fleet_person_error", me_amy)
        # 5. GET /api/disk：仅返回总盘 + 本人目录；备用节点回 409 standby
        save_json(state_dir() / "snapshot.json", {
            "generated": time.time(),
            "disk": {
                "root": "/data/share", "df": {"total": 1000 * K.GIB, "used": 400 * K.GIB, "free": 600 * K.GIB},
                "eta": 15.0, "warn_gb": 30, "names": ["OWNER", "OTHER"], "now": "/data/share/other/secret",
                "owners": [
                    {"name": "OWNER", "public": False, "b": 100 * K.GIB, "d24": 5 * K.GIB, "d7": 10 * K.GIB, "cold": 20 * K.GIB,
                     "units": [{"u": "owner/exp", "b": 100 * K.GIB, "d24": 5 * K.GIB, "d7": 10 * K.GIB, "n": 42}]},
                    {"name": "OTHER", "public": False, "b": 300 * K.GIB, "units": [{"u": "other/secret", "b": 300 * K.GIB}]},
                ],
                "alerts": [{"key": "low", "msg": "剩余低"}, {"key": "burst:OWNER", "msg": "OWNER 涨快"}, {"key": "burst:OTHER", "msg": "OTHER 涨快"}],
            },
        })
        rc, _, body = self.call(self.lan + "/api/disk", tok=amy)
        self.assertEqual(rc, 200, body)
        dk = json.loads(body)
        self.assertIn("OWNER", dk["out"])
        self.assertIn("owner/exp", dk["out"])
        self.assertNotIn("OTHER", dk["out"])
        self.assertNotIn("other/secret", json.dumps(dk, ensure_ascii=False))
        self.assertEqual([o["name"] for o in dk["data"]["owners"]], ["OWNER"])
        with mock.patch.object(S.LS, "primary", return_value=False):
            rc, _, body = self.call(self.lan + "/api/disk", tok=amy)
            self.assertEqual((rc, json.loads(body).get("standby")), (409, True))

    def test_project_owner_and_host_permissions(self):
        admin = make_token()
        amy = make_token("amy", role="user", scopes=("project",))
        bob = make_token("bob", role="user", scopes=("project",))
        K.hosts_file().write_text('[[hosts]]\nid = "a"\nssh = "remote-a"\n[[hosts]]\nid = "b"\nssh = "root@127.0.0.1"\n')
        body = {"text": 'id = "exp"\n', "files": {}}
        uri = self.lan + "/api/project/exp/config"
        status, hd, payload = self.call(uri, body, tok=amy, method="PUT")
        self.assertEqual(status, 200, payload)
        self.assertEqual(PJ.owner("exp"), "amy")
        self.assertEqual(self.call(uri, tok=amy)[0], 200)
        self.assertEqual(self.call(uri, body, tok=bob, method="PUT", headers={"If-Match": hd["ETag"]})[0], 403)
        for path, data in (("/project/config", {"project": "exp", "set": {}}),
                           ("/project/archive", {"project": "exp"}),
                           ("/project/restore", {"project": "exp"}),
                           ("/sched/pause", {"project": "exp"}),
                           ("/api/wait", {"project": "exp"}),
                           ("/api/wait", {"project": "exp", "jobs": ["other/job"]})):
            self.assertEqual(self.call(self.lan + path, data, tok=bob)[0], 403, path)
        self.assertEqual(self.call(self.lan + "/p/exp/snapshot.json", tok=bob)[0], 403)
        self.assertEqual(self.call(self.lan + "/collect", {}, tok=amy)[0], 403)
        self.assertEqual(self.call(self.lan + "/api/users/hosts", {"name": "amy", "hosts": ["b"]}, tok=admin)[0], 409)
        self.assertEqual(self.call(self.lan + "/api/users/hosts", {"name": "amy", "hosts": ["a"]}, tok=admin)[0], 200)
        users = json.loads(self.call(self.lan + "/api/users", tok=admin)[2])
        self.assertEqual([h["id"] for h in users["hosts"]], ["a"])
        self.assertEqual([h["id"] for h in json.loads(self.call(self.lan + "/api/hosts", tok=amy)[2])["hosts"]], ["a"])
        self.assertEqual(self.call(self.lan + "/project/owner", {"project": "exp", "owner": "bob"}, tok=admin)[0], 200)
        self.assertEqual(self.call(uri, tok=amy)[0], 403)
        self.assertEqual(self.call(uri, tok=bob)[0], 200)

    def test_queue_stop_path_is_checked_for_both_roles_before_dispatch(self):
        admin = make_token("boss", role="admin", scopes=("project",))
        amy = make_token("amy", role="user", scopes=("project",))
        PJ.put_config("exp", 'id = "exp"\n', owner="amy")
        K.hosts_file().write_text('[[hosts]]\nid = "a"\nssh = "remote-a"\nusers = ["amy"]\n[[hosts]]\nid = "b"\nssh = "remote-b"\nusers = ["amy"]\n')
        first = {"host": "a", "project": "exp", "root": "/root", "jobs": "q.txt", "stop": "term"}
        save_json(state_dir() / "snapshot.json", {"regs": [{"host": "a", "queues": [first]}]})
        with mock.patch.object(S.W, "run_out", return_value=(0, "完成")) as run, mock.patch.object(S.L, "check", return_value={"ok": True}):
            for token in (admin, amy):
                for stop in ("file:../outside", "file:/outside", "file:.", "file:", "file:a/../b", "file:a\x00b", 0, "other"):
                    item = dict(first, stop=stop)
                    data = {"host": "a", "project": "exp", "args": ["/root", "q.txt"], "stop": stop}
                    self.assertEqual(self.call(self.lan + "/api/worker/add", data, tok=token)[0], 400)
                    self.assertEqual(self.call(self.lan + "/reg/move", {"to": "b", "items": [first, item]}, tok=token)[0], 400)
            run.assert_not_called()
            for token in (admin, amy):
                data = {"host": "a", "project": "exp", "args": ["/root", "q.txt"], "stop": "file:signals/stop"}
                self.assertEqual(self.call(self.lan + "/api/worker/add", data, tok=token)[0], 200)
                self.assertEqual(run.call_args.kwargs["stop"], "file:signals/stop")

    def test_project_compute_permissions_and_removed_host_assign(self):
        # #357：旧 POST /host/assign 已删除；POST /project/compute 与 GET /api/hosts?project=<id> 权限、参数校验、tell 通知与主备租约
        admin = make_token("boss", role="admin", scopes=("project",))
        amy = make_token("amy", role="user", scopes=("project",))
        bob = make_token("bob", role="user", scopes=("project",))
        PJ.put_config("exp", 'id = "exp"\n', owner="amy")
        PJ.put_config("other", 'id = "other"\n', owner="bob")
        K.hosts_file().write_text(
            '[[hosts]]\nid = "a"\nssh = "remote-a"\nusers = ["amy"]\n'
            '[[hosts]]\nid = "b"\nssh = "remote-b"\n'
            '[[hosts]]\nid = "swap1"\nssh = "remote-s"\nusers = ["amy"]\n[hosts.borrow]\nholder = "bob"\nsince = 1\nswap = true\n'
            '[[hosts]]\nid = "lent1"\nssh = "remote-l"\nusers = ["amy"]\n[hosts.borrow]\nholder = "bob"\nsince = 1\n'
            '[[hosts]]\nid = "old"\nssh = "remote-o"\nreturned = "2026-11-01 00:00"\n'
        )
        # 1. 旧入口 POST /host/assign 已移除：不在路由表（project 令牌回 403，admin 令牌回 404），且 serve.host_assign 不存在
        self.assertFalse(hasattr(S, "host_assign"))
        admin_full = make_token("boss", role="admin", scopes=("admin",))
        self.assertEqual(self.call(self.lan + "/host/assign", {"host": "a", "project": "exp"}, tok=admin)[0], 403)
        self.assertEqual(self.call(self.lan + "/host/assign", {"host": "a", "project": "exp"}, tok=admin_full)[0], 404)
        # 2. 参数校验（缺 compute、类型错误、含空字符 -> 400）
        for tok in (admin, amy):
            for bad in ({"project": "exp"}, {"project": "exp", "compute": "a"}, {"project": "exp", "compute": [1]},
                        {"project": "exp", "compute": ["a\x00"]}):
                self.assertEqual(self.call(self.lan + "/project/compute", bad, tok=tok)[0], 400, bad)
        # 3. 越权：普通用户改他人项目 -> 403；勾选无权主机 -> 409；新增借用机或已归还主机 -> 409
        self.assertEqual(self.call(self.lan + "/project/compute", {"project": "other", "compute": ["a"]}, tok=amy)[0], 403)
        self.assertEqual(self.call(self.lan + "/project/compute", {"project": "exp", "compute": ["a"]}, tok=bob)[0], 403)
        self.assertEqual(self.call(self.lan + "/project/compute", {"project": "exp", "compute": ["b"]}, tok=amy)[0], 409)
        for bad_c in (["lent1"], ["old"], ["nope"]):
            self.assertEqual(self.call(self.lan + "/project/compute", {"project": "exp", "compute": bad_c}, tok=admin)[0], 409, bad_c)
        self.assertEqual(told(), [])
        # 4. 正常保存（含 swap 自用主机）：写 meta.json、记 config 审计、发 tell(compute) 并叫醒 overview
        n0 = len(records(cat="config"))
        self.srv.overview.wake.clear()
        status, _, body = self.call(self.lan + "/project/compute", {"project": "exp", "compute": ["a", "swap1"]}, tok=amy)
        self.assertEqual(status, 200, body)
        res = json.loads(body)
        self.assertTrue(res["compute"]["restricted"])
        self.assertEqual(res["compute"]["configured"], ["a", "swap1"])
        self.assertEqual(res["compute"]["borrowed_hosts"], ["lent1"])
        self.assertTrue(self.srv.overview.wake.is_set())
        ts = told()
        self.assertEqual([(x["key"].split(":")[1], x["projects"]) for x in ts], [("compute", ["exp"])])
        self.assertIn("labmon host list --project exp", ts[0]["msg"])
        self.assertEqual(len(records(cat="config")) - n0, 1)
        # 5. GET /api/hosts?project=<id> 鉴权与过滤
        self.assertEqual(self.call(self.lan + "/api/hosts?project=other", tok=amy)[0], 403)
        self.assertEqual(self.call(self.lan + "/api/hosts?project=missing", tok=admin)[0], 404)
        st_h, _, bd_h = self.call(self.lan + "/api/hosts?project=exp", tok=amy)
        self.assertEqual(st_h, 200, bd_h)
        hd = json.loads(bd_h)
        self.assertEqual([h["id"] for h in hd["hosts"]], ["a", "swap1", "lent1"])
        self.assertEqual(hd["project"], "exp")
        # 6. 切回不限（compute=null）移除 meta.json 中的 compute 键
        self.assertEqual(self.call(self.lan + "/project/compute", {"project": "exp", "compute": None}, tok=amy)[0], 200)
        self.assertIsNone(PJ.compute("exp"))
        # 7. 备用看板拒绝（HTTP 409 standby，直接调用 set_compute 也过 lease.need）
        with mock.patch.object(S.LS, "primary", return_value=False):
            status, _, body = self.call(self.lan + "/project/compute", {"project": "exp", "compute": ["a"]}, tok=admin)
            self.assertEqual(status, 409, body)
            self.assertTrue(json.loads(body).get("standby"))
            with self.assertRaises(K.ConfigError):
                PJ.set_compute("exp", ["a"], "boss")

    def test_worker_and_override_authorize_executed_parameters(self):
        amy = make_token("amy", role="user", scopes=("project",))
        PJ.put_config("exp", 'id = "exp"\n', owner="amy")
        K.hosts_file().write_text('[[hosts]]\nid = "a"\nssh = "remote-a"\nusers = ["amy"]\n[[hosts]]\nid = "b"\n')
        save_json(state_dir() / "snapshot.json", {"regs": [
            {"host": "a", "home": "/real", "queues": [{"root": "/root", "jobs": "own.txt", "project": "exp"},
                                                     {"root": "/root", "jobs": "other.txt", "project": "private"}]},
        ]})
        with mock.patch.object(S.W, "run_out", return_value=(0, "完成")) as run:
            for path, data, expected in (
                ("/api/worker/add", {"host": "b", "project": "exp", "args": ["/root", "q.txt"]}, 403),
                ("/api/worker/add", {"host": "a", "project": "exp", "args": ["/root", "other.txt"]}, 403),
                ("/api/worker/add", {"host": "a", "project": "exp", "args": ["/root", "./other.txt"]}, 403),      # JOBS 换个写法也认得（#18）
                ("/api/worker/add", {"host": "a", "project": "exp", "args": ["/root/", "x/../other.txt"]}, 403),
                ("/api/worker/rm", {"host": "a", "args": ["/root", "other.txt"]}, 403),
                ("/api/worker/rm", {"host": "a", "args": ["/root", "./other.txt"]}, 403),
                ("/api/worker/rm", {"host": "a", "args": ["/", "root/other.txt"]}, 403),                        # 从别处断开也是同一条（#77）
                ("/api/worker/add", {"host": "a", "project": "exp", "args": ["/", "root/other.txt"]}, 403),
                ("/api/worker/rm", {"host": "a", "args": ["/root", "own.txt", "--host=b"]}, 400),
                ("/api/worker/add", {"host": "a", "project": "exp", "args": ["/root", "q.txt", "--project=private"]}, 400),
                ("/api/worker/add", {"host": "a", "project": "exp", "args": ["/root", "q.txt"], "stop": "file:../outside"}, 400),
                ("/api/worker/fit", {"host": "a", "args": ["--host=b", "task"]}, 400),
                ("/api/worker/status", {"host": "a", "args": "--host=b"}, 400),
                ("/api/project/init", {"host": "a", "name": "../x"}, 400),
                ("/api/override/pause", {"target": "exp", "hosts": ["a"], "until": "1; false"}, 400),
                ("/api/override/pause", {"target": "exp", "hosts": ["b"]}, 403),
            ):
                self.assertEqual(self.call(self.lan + path, data, tok=amy)[0], expected, path)
            run.assert_not_called()
            # #501：普通用户 pause --now（不带 --host）仅对有权主机 ["a"] 下发，不因无权主机 "b" 误报 403
            with mock.patch.object(S.W, "override_each", return_value=[{"host": "a", "rc": 0, "out": "生效中：暂停 exp\n"}]) as ovr:
                self.assertEqual(self.call(self.lan + "/api/override/pause", {"target": "exp", "now": True}, tok=amy)[0], 200)
            self.assertEqual(ovr.call_args.args[3], ["a"])
            self.assertEqual(self.call(self.lan + "/api/worker/rm", {"host": "a", "args": ["/root", "own.txt"]}, tok=amy)[0], 200)
            self.assertEqual(run.call_args.kwargs["expect_project"], "exp")
            self.assertEqual(self.call(self.lan + "/api/worker/rm", {"host": "a", "args": ["/", "root/own.txt"]}, tok=amy)[0], 200)   # #77
            self.assertEqual(run.call_args.kwargs["expect_project"], "exp")
            with mock.patch.object(S.L, "check", return_value={"ok": True}):
                self.assertEqual(self.call(self.lan + "/reg/rm", {"host": "a", "home": "/fake", "project": "exp",
                                      "items": [{"root": "/root", "jobs": "own.txt"}]}, tok=amy)[0], 200)
            self.assertEqual(run.call_args.kwargs, {"home": None, "expect_project": "exp"})

    def test_reg_rm_and_move_domain_home_from_snapshot(self):
        """#671 B4（Codex 审查）：在页面上撤回、搬走同盘域 domain 的登记：请求里的 home 不算数，按 pool.domain_home 定的盘代办
        （一个项目的域只在一块盘上；分在两块盘上时只在一块上的那条可以单独撤，一次撤两块盘上的 409）。"""
        amy = make_token("amy", role="user", scopes=("project",))
        PJ.put_config("exp", 'id = "exp"\n', owner="amy")
        K.hosts_file().write_text('[[hosts]]\nid = "a"\nssh = "remote-a"\nworker_home = "/disk1/labmon"\nusers = ["amy"]\n')
        save_json(state_dir() / "snapshot.json", {"regs": [
            {"host": "domain", "home": "/disk2/labmon", "queues": [{"root": "/disk2/exp", "jobs": "other.txt", "project": "exp", "shared": "domain"}]},
            {"host": "domain", "home": "/disk1/labmon", "queues": [{"root": "/disk1/exp", "jobs": "d.txt", "project": "exp", "shared": "domain"}]},
        ]})
        with mock.patch.object(S.W, "run_out", return_value=(0, "完成")) as run, mock.patch.object(S.L, "check", return_value={"ok": True}):
            st, _, r = self.call(self.lan + "/reg/rm", {"host": "domain", "home": "/fake", "project": "exp",
                                                     "items": [{"root": "/disk1/exp", "jobs": "d.txt"}]}, tok=amy)
            self.assertEqual(st, 200, r)
            self.assertEqual(run.call_args.args[:2], ("rm", "domain"))
            self.assertEqual(run.call_args.kwargs, {"home": "/disk1/labmon", "expect_project": "exp"})
            run.reset_mock()
            st, _, r = self.call(self.lan + "/reg/rm", {"host": "domain", "project": "exp", "items": [
                {"root": "/disk1/exp", "jobs": "d.txt"}, {"root": "/disk2/exp", "jobs": "other.txt"}]}, tok=amy)
            self.assertEqual(st, 409, r)                                                   # 分在两块盘上：一次只动一块盘上的
            run.assert_not_called()
            # 管理员也不信请求里的 home：按 pool.domain_home 定的盘代办（#699）
            boss = make_token("boss", role="admin", scopes=("admin", "project"))
            st, _, r = self.call(self.lan + "/reg/rm", {"host": "domain", "home": "/fake", "project": "exp",
                                                     "items": [{"root": "/disk2/exp", "jobs": "other.txt"}]}, tok=boss)
            self.assertEqual(st, 200, r)
            self.assertEqual(run.call_args.kwargs.get("home"), "/disk2/labmon")
        # 搬走：从域搬出的来源盘按 pool.domain_home 定，请求里伪造的 home 绕不过“不在同一块共享盘”
        with mock.patch.object(S.W, "run_out", return_value=(0, "完成")) as run:
            with self.assertRaisesRegex(K.ConfigError, "不在同一块共享盘"):
                S.reg_move("a", [{"host": "domain", "project": "exp", "root": "/disk2/exp", "jobs": "other.txt", "home": "/disk1/labmon"}])
            run.assert_not_called()

    def test_focus_owner_and_isolation(self):
        """#535：优先、撤销优先向项目主人开放（页面与命令行两个入口，仅本人名下项目，绝不越权动他人项目或无权主机）；权重仍仅限管理员。"""
        amy = make_token("amy", role="user", scopes=("project",))
        admin = make_token("boss", role="admin", scopes=("admin", "project"))
        PJ.put_config("exp", 'id = "exp"\n', owner="amy")
        PJ.put_config("other", 'id = "other"\n', owner="bob")
        K.hosts_file().write_text(
            '[[hosts]]\nid = "a"\nssh = "remote-a"\nusers = ["amy"]\n\n'
            '[[hosts]]\nid = "h-priv"\nssh = "remote-priv"\n'
        )
        # 1. 普通用户操作他人项目、无权主机、或修改权重一律 403
        with mock.patch.object(S.W, "override_each", return_value=[]) as each:
            for path, data in (
                ("/sched/weight", {"project": "exp", "weight": 3}),
                ("/sched/focus", {"project": "other"}),
                ("/sched/unfocus", {"project": "other"}),
                ("/api/override/focus", {"target": "other"}),
                ("/api/override/unfocus", {"target": "other"}),
                ("/api/override/focus", {"target": "other", "hosts": ["a"]}),
                ("/api/override/focus", {"target": "exp", "hosts": ["h-priv"]}),
                ("/api/override/unfocus", {"target": "exp", "hosts": ["h-priv"]}),
            ):
                self.assertEqual(self.call(self.lan + path, data, tok=amy)[0], 403, path)
            each.assert_not_called()
        self.assertNotIn("focus", K.sched())

        # 2. 普通用户操作本人项目（页面与 CLI，项目级与有权主机）均成功，单机回显脱敏
        self.assertEqual(self.call(self.lan + "/sched/focus", {"project": "exp"}, tok=amy)[0], 200)
        self.assertIn("exp", K.sched()["focus"])
        self.assertEqual(self.call(self.lan + "/sched/unfocus", {"project": "exp"}, tok=amy)[0], 200)
        self.assertNotIn("focus", K.sched())
        self.assertEqual(self.call(self.lan + "/api/override/focus", {"target": "exp"}, tok=amy)[0], 200)
        self.assertIn("exp", K.sched()["focus"])
        self.assertEqual(self.call(self.lan + "/api/override/unfocus", {"target": "exp"}, tok=amy)[0], 200)
        self.assertNotIn("focus", K.sched())
        raw_ovr = "生效中：优先 exp，无期限；优先 other，无期限；暂停 other，无期限"
        with mock.patch.object(S.W, "override_each", return_value=[{"host": "a", "rc": 0, "out": raw_ovr}]) as each:
            code, _, payload = self.call(self.lan + "/api/override/focus", {"target": "exp", "hosts": ["a"]}, tok=amy)
            self.assertEqual(code, 200, payload)
            out = json.loads(payload)["out"]
            self.assertEqual(out.strip(), "[a] 生效中：优先 exp，无期限")
            self.assertNotIn("other", out)
            code_u, _, payload_u = self.call(self.lan + "/api/override/unfocus", {"target": "exp", "hosts": ["a"]}, tok=amy)
            self.assertEqual(code_u, 200, payload_u)
            self.assertNotIn("other", json.loads(payload_u)["out"])
            self.assertEqual(each.call_count, 2)

        # 3. 管理员仍可对任意项目设/撤优先
        self.assertEqual(self.call(self.lan + "/sched/focus", {"project": "exp"}, tok=admin)[0], 200)
        self.assertIn("exp", K.sched()["focus"])

    def test_issue535_diff_no_leak_and_pool_worker_clean(self):
        """#535 回归：
        1. 普通用户 pause/focus 新增 [sched.pause]/[sched.focus] 时，records 的 detail/host/hosts 绝不泄露相邻池外主机 id；
        2. 纯算力池成员 worker clean pool[:<id>] --project <own_proj> 按在线池机汇总清理，缺 --project 或传他人项目被 403 拒绝。"""
        from labmon import lease as LS
        from labmon import records as RC
        from labmon import state as ST
        amy = make_token("amy", role="user", scopes=("read", "project"))
        carol = make_token("carol", role="user", scopes=("read", "project"))
        admin = make_token("boss", role="admin", scopes=("read", "admin", "project"))
        PJ.put_config("amy_proj", 'id = "amy_proj"\n', owner="amy")
        PJ.put_config("bob_proj", 'id = "bob_proj"\n', owner="bob")
        PJ.put_config("carol_proj", 'id = "carol_proj"\n', owner="carol")
        # 故意把池外独享机 h-priv 放在 hosts.toml 最后一个 [[hosts]] 块，紧邻新增的 [sched.*] 段
        K.hosts_file().write_text(
            '[[hosts]]\nid = "h-p1"\nssh = "u@p1"\n\n'
            '[[hosts]]\nid = "h-p2"\nssh = "u@p2"\n\n'
            '[[hosts]]\nid = "h-priv"\nssh = "u@priv"\n\n'
            '[pools.main]\nlabel = "公共主池"\nhosts = ["h-p1", "h-p2"]\nmembers = ["amy"]\n'
        )
        # 1. 普通用户 pause/focus 新增 [sched.pause]/[sched.focus]：绝不泄露 h-priv
        self.assertEqual(self.call(self.lan + "/api/override/pause", {"target": "amy_proj"}, tok=amy)[0], 200)
        self.assertEqual(self.call(self.lan + "/api/override/focus", {"target": "amy_proj"}, tok=amy)[0], 200)
        evs = RC.records(limit=50)
        ovr_evs = [e for e in evs if e.get("kind") == "override" and e.get("target") == "amy_proj"]
        self.assertGreaterEqual(len(ovr_evs), 2)
        for ev in ovr_evs:
            self.assertNotIn("h-priv", ev.get("detail") or "")
            self.assertIsNone(ev.get("host"))
            self.assertIsNone(ev.get("hosts"))
        code_rec, _, rec_raw = self.call(self.lan + "/api/project/amy_proj/records", tok=amy)
        self.assertEqual(code_rec, 200, rec_raw)
        self.assertNotIn("h-priv", rec_raw.decode("utf-8"))

        # 2. 纯算力池成员 worker clean pool / pool:main
        # 缺 --project、空白 project、他人项目、非池成员均 403
        with mock.patch.object(S.W, "run_out", return_value=(0, "SHOULD_NOT_RUN")) as run:
            self.assertEqual(self.call(self.lan + "/api/worker/clean", {"host": "pool", "dry_run": True}, tok=amy)[0], 403)
            self.assertEqual(self.call(self.lan + "/api/worker/clean", {"host": "pool:main", "project": "  ", "dry_run": True}, tok=amy)[0], 403)
            self.assertEqual(self.call(self.lan + "/api/worker/clean", {"host": "pool:main", "project": "bob_proj", "dry_run": True}, tok=amy)[0], 403)
            self.assertEqual(self.call(self.lan + "/api/worker/clean", {"host": "pool:main", "project": "carol_proj", "dry_run": True}, tok=carol)[0], 403)
            run.assert_not_called()

        # 快照标注 h-p2 在线、h-p1 异常，应优先调度 h-p2；单台 255 不可达记录跳过但不阻塞在线机，整体 rc == 0
        ST.save_json(ST.state_dir() / "snapshot.json", {
            "t": time.time(),
            "hosts": [
                {"id": "h-p1", "worker_up": False, "error": "timeout"},
                {"id": "h-p2", "worker_up": True},
            ],
        })
        seen_order = []

        def fake_clean(sub, hid, args, **kw):
            seen_order.append((sub, hid, kw))
            if hid == "h-p2":
                return 0, "可清理 1 项，共 128 MiB\n  [缓存] amy_proj  128 MiB"
            return 255, "ssh: connect to host p1 timed out"

        with mock.patch.object(S.W, "run_out", side_effect=fake_clean):
            code, _, raw = self.call(self.lan + "/api/worker/clean", {"host": "pool", "project": "amy_proj", "dry_run": True}, tok=amy)
            self.assertEqual(code, 200, raw)
            res = json.loads(raw)
            self.assertEqual(res["rc"], 0)
            self.assertEqual([x[1] for x in seen_order], ["h-p2", "h-p1"])
            self.assertEqual(seen_order[0][2]["project"], "amy_proj")
            self.assertIn("[h-p2] 可清理 1 项", res["out"])
            self.assertIn("[h-p1] 不可达，已跳过", res["out"])
            self.assertNotIn("h-priv", res["out"])

        # 全部池机不可达返回非零；pool:main 显式池 id 同样生效；管理员可省略 --project
        with mock.patch.object(S.W, "run_out", return_value=(255, "connection refused")):
            code_fail, _, raw_fail = self.call(self.lan + "/api/worker/clean", {"host": "pool:main", "project": "amy_proj", "dry_run": True}, tok=amy)
            self.assertEqual(code_fail, 200)
            self.assertEqual(json.loads(raw_fail)["rc"], 255)

        with mock.patch.object(S.W, "run_out", return_value=(0, "已清理 2 项")) as run:
            code_adm, _, raw_adm = self.call(self.lan + "/api/worker/clean", {"host": "pool:main", "yes": True}, tok=admin)
            self.assertEqual(code_adm, 200, raw_adm)
            self.assertEqual(json.loads(raw_adm)["rc"], 0)
            self.assertEqual(run.call_count, 2)
            self.assertIsNone(run.call_args.kwargs["project"])
            self.assertTrue(run.call_args.kwargs["yes"])

        # yes=True 在备用机模式下过 LS.need 返回 409 standby
        with mock.patch.object(LS, "primary", return_value=False), mock.patch.object(S.W, "run_out") as run:
            code_sb, _, raw_sb = self.call(self.lan + "/api/worker/clean", {"host": "pool:main", "project": "amy_proj", "yes": True}, tok=amy)
            self.assertEqual(code_sb, 409, raw_sb)
            self.assertTrue(json.loads(raw_sb).get("standby"))
            run.assert_not_called()

    def test_issue444_cli_echo_and_fit_isolation(self):
        """#444：普通用户调用 worker/status、worker/fit 与 override/(pause|resume) 的回显隔离与参数收紧。"""
        from labmon import state as ST
        amy = make_token("amy", role="user", scopes=("project",))
        admin = make_token("boss", role="admin", scopes=("admin", "project"))
        PJ.put_config("exp", 'id = "exp"\n', owner="amy")
        PJ.put_config("secret-bob", 'id = "secret-bob"\n', owner="bob")
        K.hosts_file().write_text('[[hosts]]\nid = "a"\nssh = "remote-a"\nusers = ["amy", "bob"]\n')
        now = time.time()
        ST.save_json(ST.state_dir() / "snapshot.json", {
            "t": now,
            "hosts": [{
                "id": "a",
                "worker_up": True,
                "status": {
                    "t": now,
                    "overrides": [
                        {"kind": "pause", "target": "exp", "until": None, "by": "amy"},
                        {"kind": "pause", "target": "secret-bob", "until": None, "by": "bob_secret_op"},
                        {"kind": "guest", "target": "secret-bob", "keep": {"vram": 4, "ram": 8, "cpu": 2}},
                        {"kind": "drain", "target": None, "until": None},
                    ],
                    "throttle": {
                        "thr": 35, "since": now - 600, "for": 600, "alert": False,
                        "over": [
                            {"project": "exp", "name": "amy_job", "cores": 6.0, "give": 4},
                            {"project": "secret-bob", "name": "bob_secret_job", "cores": 8.0, "give": 4},
                        ],
                    },
                    "queues": [
                        {"project": "exp", "root": "/data/amy", "jobs": "amy_q.txt"},
                        {"project": "secret-bob", "root": "/data/bob/secret_dir", "jobs": "bob_q.txt"},
                    ],
                    "running": [
                        {"project": "exp", "name": "amy_job", "root": "/data/amy", "queue": "amy_q.txt", "pid": 101, "t0": now - 60, "gpus": ["GPU-0"]},
                        {"project": "secret-bob", "name": "bob_secret_job", "root": "/data/bob/secret_dir", "queue": "bob_q.txt", "pid": 202, "t0": now - 120, "gpus": ["GPU-1"]},
                    ],
                    "waiting": [
                        {"project": "exp", "name": "amy_wait", "queue": "amy_q.txt", "why": "显存不够"},
                        {"project": "secret-bob", "name": "bob_wait_job", "queue": "bob_q.txt", "why": "显存不够"},
                    ],
                    "todo": [
                        {"project": "exp", "root": "/data/amy", "queue": "amy_q.txt", "jobs": ["amy_job", "amy_wait"]},
                        {"project": "secret-bob", "root": "/data/bob/secret_dir", "queue": "bob_q.txt", "jobs": ["bob_secret_job", "bob_wait_job"]},
                    ],
                    "plan": {"lanes": [
                        {"project": "exp", "queue": "amy_q.txt", "jobs": [{"name": "amy_dep", "t0": now + 300, "t1": now + 900, "deps": [["exp", "amy_job"]]}]},
                        {"project": "secret-bob", "queue": "bob_q.txt", "jobs": [{"name": "bob_dep_job", "t0": now + 300, "t1": now + 1800, "deps": [["secret-bob", "bob_secret_job"]]}]},
                    ]},
                },
            }],
            "regs": {"a": [{"project": "exp", "root": "/data/amy", "jobs": "amy_q.txt"}]},
        })

        # 1. POST /api/worker/status：普通用户不调远端 W.run_out，返回脱敏单机状态（本人队列/任务 + 他项匿名聚合负载）
        with mock.patch.object(S.W, "run_out", return_value=(0, "RAW_ADMIN_OUT")) as run:
            code, _, payload = self.call(self.lan + "/api/worker/status", {"host": "a"}, tok=amy)
            self.assertEqual(code, 200, payload)
            run.assert_not_called()
            out = json.loads(payload)["out"]
            self.assertIn("amy_job", out)
            self.assertIn("amy_wait", out)
            self.assertIn("/data/amy/amy_q.txt", out)
            self.assertIn("暂停 exp", out)
            self.assertIn("drain 主机", out)
            self.assertIn("另有 1 个他项任务超核", out)
            self.assertIn("其他项目负载：他项 1 跑/1 排", out)
            for forbidden in ("secret-bob", "bob_secret_job", "bob_wait_job", "bob_dep_job", "/data/bob/secret_dir", "bob_q.txt", "bob_secret_op"):
                self.assertNotIn(forbidden, out)
            # 管理员照常走远端原样输出
            code_a, _, payload_a = self.call(self.lan + "/api/worker/status", {"host": "a"}, tok=admin)
            self.assertEqual(code_a, 200, payload_a)
            self.assertIn("RAW_ADMIN_OUT", json.loads(payload_a)["out"])
            run.assert_called_once()

        # 2. POST /api/worker/fit：普通用户强制要求必填本人 project；管理员可省略
        with mock.patch.object(S.W, "run_out", return_value=(0, "FIT_OK")) as run:
            self.assertEqual(self.call(self.lan + "/api/worker/fit", {"host": "a", "args": ["task1"]}, tok=amy)[0], 403)
            self.assertEqual(self.call(self.lan + "/api/worker/fit", {"host": "a", "args": ["/data/amy", "amy_q.txt"], "list": True}, tok=amy)[0], 400)
            self.assertEqual(self.call(self.lan + "/api/worker/fit", {"host": "a", "project": "secret-bob", "args": ["task1"]}, tok=amy)[0], 403)
            run.assert_not_called()
            self.assertEqual(self.call(self.lan + "/api/worker/fit", {"host": "a", "project": "exp", "args": ["task1"]}, tok=amy)[0], 200)
            self.assertEqual(self.call(self.lan + "/api/worker/fit", {"host": "a", "args": ["task1"]}, tok=admin)[0], 200)

        # 3. POST /api/override/(pause|resume)：普通用户仅回显当前 target 项目指令，屏蔽他人指令（兼容旧 worker 原样输出）
        raw_ovr = "生效中：暂停 exp，无期限；暂停 secret-bob，无期限；优先 secret-bob，无期限；借来的主机：只给 secret-bob 用，对方有 GPU 进程的卡不放新任务"
        with mock.patch.object(S.W, "override_each", return_value=[{"host": "a", "rc": 0, "out": raw_ovr}]):
            code, _, payload = self.call(self.lan + "/api/override/pause", {"target": "exp", "hosts": ["a"]}, tok=amy)
            self.assertEqual(code, 200, payload)
            out = json.loads(payload)["out"]
            self.assertEqual(out.strip(), "[a] 生效中：暂停 exp，无期限")
            self.assertNotIn("secret-bob", out)
            code_r, _, payload_r = self.call(self.lan + "/api/override/resume", {"target": "exp", "hosts": ["a"]}, tok=amy)
            self.assertEqual(code_r, 200, payload_r)
            self.assertNotIn("secret-bob", json.loads(payload_r)["out"])
            # 管理员保留全部指令回显
            code_a, _, payload_a = self.call(self.lan + "/api/override/pause", {"target": "exp", "hosts": ["a"]}, tok=admin)
            self.assertEqual(code_a, 200, payload_a)
            self.assertIn("secret-bob", json.loads(payload_a)["out"])
        self.assertEqual(self.call(self.lan + "/api/override/unfocus", {"target": "exp"}, tok=admin)[0], 200)
        self.assertNotIn("focus", K.sched())

    def test_pause_records_who_and_user_cannot_undo_admin_pause(self):
        """项目级暂停记谁下的（#16）：管理员下的普通用户撤不掉、也不能重下一次改成自己的；自己下的自己能撤。页面与命令行同一条规则。"""
        amy = make_token("amy", role="user", scopes=("project",))
        admin = make_token("boss", role="admin", scopes=("admin", "project"))
        PJ.put_config("exp", 'id = "exp"\n', owner="amy")
        K.hosts_file().write_text('[[hosts]]\nid = "a"\nssh = "remote-a"\nusers = ["amy"]\n')
        later = time.time() + 3600
        self.assertEqual(self.call(self.lan + "/sched/pause", {"project": "exp"}, tok=admin)[0], 200)
        self.assertEqual(K.pause_by(), {"exp": "boss"})
        for path, data in (("/sched/resume", {"project": "exp"}), ("/api/override/resume", {"target": "exp"}),
                           ("/sched/pause", {"project": "exp", "until": later}), ("/api/override/pause", {"target": "exp", "until": later})):
            self.assertEqual(self.call(self.lan + path, data, tok=amy)[0], 403, path)
        self.assertEqual(K.sched()["pause"], {"exp": None})                  # 还是管理员那条：无期限、记着管理员
        self.assertEqual(K.pause_by(), {"exp": "boss"})
        self.assertEqual(self.call(self.lan + "/sched/resume", {"project": "exp"}, tok=admin)[0], 200)
        self.assertEqual(K.pause_by(), {})
        self.assertEqual(self.call(self.lan + "/sched/pause", {"project": "exp", "until": later}, tok=amy)[0], 200)
        self.assertEqual(K.pause_by(), {"exp": "amy"})
        self.assertEqual(self.call(self.lan + "/api/override/resume", {"target": "exp"}, tok=amy)[0], 200)
        self.assertNotIn("pause", K.sched())
        self.assertEqual(self.call(self.lan + "/api/override/pause", {"target": "exp"}, tok=amy)[0], 200)
        self.assertEqual(self.call(self.lan + "/sched/resume", {"project": "exp"}, tok=amy)[0], 200)
        K.set_sched_ovr("pause", "exp", True)                                   # 没记谁下的（手写、以前下的）：当管理员下的
        self.assertEqual(self.call(self.lan + "/sched/resume", {"project": "exp"}, tok=amy)[0], 403)
        snap = O.sched_view([{"id": "a", "status": {"t": 1, "share": {"weight": {}, "use": {}, "wait_cap_min": 30, "half_life_h": 24}}}],
                            [{"id": "exp"}, {"id": "other"}], time.time())
        self.assertEqual(snap["projects"][0]["paused"], {"until": None, "hosts": None, "by": None})
        K.set_sched_ovr("pause", "other", True, by="boss")
        snap = O.sched_view([{"id": "a", "status": {"t": 1, "share": {"weight": {}, "use": {}, "wait_cap_min": 30, "half_life_h": 24}}}],
                            [{"id": "exp"}, {"id": "other"}], time.time())
        self.assertEqual(snap["projects"][1]["paused"]["by"], "boss")
        seen = U.view(U.Ident("amy", "user", frozenset({"project"}), "token", "k"), {"sched": snap, "projects": [], "hosts": []})
        self.assertEqual([p["id"] for p in seen["sched"]["projects"]], ["exp"])    # #441：普通用户调度卡彻底不返回他人项目
        self.assertIn("by", seen["sched"]["projects"][0]["paused"])

    def test_host_pause_records_who_and_user_cannot_undo_admin_pause(self):
        """只给某几台的暂停（--host）也记谁下的（#27）：两台各按那台 worker 状态里的 by 判断，同 users.need_pause；
        普通用户在管理员下过的那台上撤不掉、也重下不了，另一台照常下，写的时候带 --by 与 --expect-by；管理员只带 --by。
        普通用户看得到的主机状态里，别人项目的指令去掉 by。"""
        amy = make_token("amy", role="user", scopes=("project",))
        admin = make_token("boss", role="admin", scopes=("admin", "project"))
        PJ.put_config("exp", 'id = "exp"\n', owner="amy")
        K.hosts_file().write_text('[[hosts]]\nid = "a"\nssh = "remote-a"\nusers = ["amy"]\n[[hosts]]\nid = "b"\nssh = "remote-b"\nusers = ["amy"]\n')
        ov = {"a": [{"kind": "pause", "target": "exp", "by": "boss"}, {"kind": "pause", "target": "other", "by": "bob"}],
              "b": [{"kind": "pause", "target": "exp", "once": True}]}
        save_json(state_dir() / "snapshot.json", {"hosts": [{"id": h, "status": {"t": time.time(), "overrides": o}} for h, o in ov.items()]})
        with mock.patch.object(S.W, "override_each", return_value=[{"host": "b", "rc": 0, "out": "ok"}]) as each:
            for path, data in (("/api/override/resume", {"target": "exp", "hosts": ["a"]}),
                               ("/api/override/pause", {"target": "exp", "hosts": ["b", "a"]}),
                               ("/api/override/pause", {"target": "exp", "hosts": ["a"], "now": True})):
                self.assertEqual(self.call(self.lan + path, data, tok=amy)[0], 403, path)
            each.assert_not_called()
            self.assertEqual(self.call(self.lan + "/api/override/pause", {"target": "exp", "hosts": ["b"]}, tok=amy)[0], 200)   # once 不算
            self.assertEqual(each.call_args.args[:4], ("add", "pause", "exp", ["b"]))
            self.assertEqual((each.call_args.kwargs["by"], each.call_args.kwargs["expect_by"]), ("amy", "amy"))
            self.assertEqual(self.call(self.lan + "/api/override/resume", {"target": "exp", "hosts": ["a"]}, tok=admin)[0], 200)
            self.assertEqual((each.call_args.kwargs["by"], each.call_args.kwargs["expect_by"]), ("boss", None))
        self.assertEqual(O.sched_view([{"id": h, "status": {"t": 1, "overrides": o, "share": {"weight": {}, "use": {}, "wait_cap_min": 30, "half_life_h": 24}}}
                                       for h, o in ov.items()], [{"id": "exp"}], time.time())["projects"][0]["paused"],
                         {"until": None, "hosts": ["a", "b"], "by": {"a": "boss"}})
        seen = U.view(U.Ident("amy", "user", frozenset({"project"}), "token", "k"), {"hosts": [{"id": h, "status": {"overrides": o}} for h, o in ov.items()]})
        self.assertEqual([(o.get("target"), o.get("by")) for o in seen["hosts"][0]["status"]["overrides"]], [("exp", "boss")])   # 自己项目的照给，别人项目的彻底过滤（#442）

    def test_check_hides_hosts_not_opened_to_user(self):
        """普通用户的 labmon check（#16、#200）：默认打紧凑校验摘要，--probe 才打完整探针规格；
        引用了没开给他的主机，两种模式下都不泄露连接信息与探针规格；管理员带 probe=True 全打。"""
        amy = make_token("amy", role="user", scopes=("project",))
        admin = make_token("boss", role="admin", scopes=("admin", "project"))
        K.hosts_file().write_text('[[hosts]]\nid = "a"\nssh = "remote-a"\nusers = ["amy"]\n'
                                  '[[hosts]]\nid = "b"\nssh = "secret-b"\n[[hosts.checks]]\nid = "c"\ncmd = "secret-cmd"\n')
        text = 'id = "fresh"\n[[hosts]]\nid = "a"\n[[hosts]]\nid = "b"\n[[hosts]]\nid = "nowhere"\n'
        save_json(state_dir() / "snapshot.json", {"wake": []})
        # 默认紧凑摘要：不倾倒 probe_spec JSON，也不泄露未开放主机信息
        code, _, body = self.call(self.lan + "/api/project/fresh/check", {"text": text}, tok=amy)
        self.assertEqual(code, 200, body)
        out = json.loads(body)["out"]
        self.assertIn("校验通过：fresh（1 台主机：a，0 条清单）", out)
        self.assertIn("--probe", out)
        for leak in ("remote-a", "secret-b", "secret-cmd", '"worker_status"'):
            self.assertNotIn(leak, out)
        self.assertEqual(out.count("没开给你用"), 2)                          # 清单里有的 b 与没有的 nowhere 一个样
        # 带 probe=True：普通用户看开放主机的探针规格，仍隐藏未开放主机；管理员全看
        out_p = json.loads(self.call(self.lan + "/api/project/fresh/check", {"text": text, "probe": True}, tok=amy)[2])["out"]
        self.assertIn("remote-a", out_p)
        self.assertIn('"worker_status"', out_p)
        for leak in ("secret-b", "secret-cmd"):
            self.assertNotIn(leak, out_p)
        self.assertEqual(out_p.count("没开给你用"), 2)
        out_adm = json.loads(self.call(self.lan + "/api/project/fresh/check", {"text": text, "probe": True}, tok=admin)[2])["out"]
        self.assertIn("secret-b", out_adm)
        self.assertIn("secret-cmd", out_adm)

    def test_get_project_config_unregistered_404_and_others_403(self):
        """#819：GET /api/project/<id>/config 对未登记新项目回 404（使 labmon check 给出未登记友好提示），他人已登记项目仍严格 403 不泄配置。"""
        import contextlib
        import io
        from labmon import __main__ as M, client as CL
        amy = make_token("amy", role="user", scopes=("project",))
        make_token("bob", role="user", scopes=("project",))
        PJ.put_config("bob_proj", 'id = "bob_proj"\ntitle = "secret-bob-title"\n', owner="bob")
        # 1. 未登记新项目：普通用户 GET 返回 404（不误报 403「项目不是你的」）
        code, _, body = self.call(self.lan + "/api/project/fresh_new/config", tok=amy)
        self.assertEqual(code, 404, body)
        self.assertIn("没有项目 fresh_new", json.loads(body)["error"])
        # 2. 他人已登记项目：严格 403，且绝不泄露配置原文
        code_other, _, body_other = self.call(self.lan + "/api/project/bob_proj/config", tok=amy)
        self.assertEqual(code_other, 403, body_other)
        self.assertNotIn(b"secret-bob-title", body_other)
        self.assertIn("不是你的", json.loads(body_other)["error"])
        # 3. 非法项目 id：严格 403
        code_bad, _, _ = self.call(self.lan + "/api/project/bad!id/config", tok=amy)
        self.assertEqual(code_bad, 403)
        # 4. 端到端 labmon check（未登记新项目）：走 POST /check + GET /config，输出友好提示而非「不是你的」
        K.hosts_file().write_text('[[hosts]]\nid = "a"\nssh = "remote-a"\nusers = ["amy"]\n')
        save_json(state_dir() / "snapshot.json", {"wake": []})
        cfg_file = Path(self.tmp.name) / "fresh_new.toml"
        cfg_file.write_text('id = "fresh_new"\n[[hosts]]\nid = "a"\n')
        cli_conf = Path(self.tmp.name) / "client.toml"
        cli_conf.write_text(f'[[servers]]\nurl = "{self.lan}"\n')
        buf = io.StringIO()
        with mock.patch.dict(os.environ, {"LABMON_CLIENT": str(cli_conf), "LABMON_TOKEN": amy}), \
             mock.patch.object(CL, "stale_hint", return_value=""), \
             contextlib.redirect_stdout(buf):
            rc = M.cmd_check(str(cfg_file))
        out = buf.getvalue()
        self.assertEqual(rc, 0, out)
        self.assertIn("校验通过：fresh_new", out)
        self.assertIn("看板上还没有项目 fresh_new", out)
        self.assertIn("labmon project push", out)
        self.assertNotIn("不是你的", out)

    def test_status_clips_running_last_line_and_check_probe_cli(self):
        """#200：api.status 对运行中任务的 last_line 限制单行 <= 100 字符并去换行；check --probe 透传参数。"""
        import contextlib
        import io
        from labmon import __main__ as M, api as A
        raw_tail = "Traceback (most recent call last):\n  " + "x" * 160
        snap = {"title": "演示", "generated": 1700000000.0, "hosts": [], "lanes": [{"id": "l1", "label": "车道 1", "host": "h1", "done": 0, "total": 1}],
                "jobs": [{"id": "j1", "lane": "l1", "status": "running", "elapsed_min": 5, "last_line": raw_tail, "log_mtime": 1699999990.0}],
                "groups": [], "alerts": []}
        out_dir = PJ.out_dir("clip")
        out_dir.mkdir(parents=True, exist_ok=True)
        save_json(out_dir / "snapshot.json", snap)
        res = A.status("clip", now=1700000010.0)
        log_lines = [ln for ln in res["out"].splitlines() if "日志" in ln]
        self.assertEqual(len(log_lines), 1, res["out"])
        shown = log_lines[0].split("：", 1)[1]
        self.assertNotIn("\n", shown)
        self.assertLessEqual(len(shown), 100)
        self.assertTrue(shown.endswith("…"), shown)
        self.assertEqual(res["data"]["jobs"][0]["last_line"], raw_tail)   # --json 原始数据不截断
        got = []
        with mock.patch.object(M, "cmd_check", lambda p, probe=False: got.append((p, probe)) or 0):
            M.main(["check", "-c", "m.toml"])
            M.main(["check", "-c", "m.toml", "--probe"])
        self.assertEqual(got, [("m.toml", False), ("m.toml", True)])
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            M.main(["wait", "-c", "m.toml", "--probe"])

    def test_status_other_load_hint_and_user_isolation(self):
        """#197：api.status 在主机摘要行附极短他项聚合数（仅在有他项且 worker_up 时显示），普通用户经 users.view 同样安全不泄露他人项目名/任务名。"""
        from labmon import api as A, users as U
        now = 1700000000.0
        snap = {
            "title": "演示", "generated": now,
            "hosts": [
                {"id": "h-busy", "label": "h-busy", "ok": True, "gpus": [{"index": 0, "util": 20, "mem_used": 1024, "mem_total": 49152}]},
                {"id": "h-idle", "label": "h-idle", "ok": True, "gpus": [{"index": 0, "util": 0, "mem_used": 0, "mem_total": 49152}]},
                {"id": "h-down", "label": "h-down", "ok": True, "gpus": [{"index": 0, "util": 0, "mem_used": 0, "mem_total": 49152}]},
            ],
            "lanes": [], "jobs": [], "groups": [], "alerts": [],
        }
        out_dir = PJ.out_dir("mine")
        out_dir.mkdir(parents=True, exist_ok=True)
        save_json(out_dir / "snapshot.json", snap)
        busy_st = {
            "running": [
                {"project": "secret_proj", "name": "secret_r1", "root": "/x", "queue": "q.txt"},
                {"project": "secret_proj", "name": "secret_r2", "root": "/x", "queue": "q.txt"},
                {"project": "secret_proj", "name": "hold_skip", "hold": True, "root": "/x", "queue": "h.txt"},
                {"project": "mine", "name": "my_run", "root": "/m", "queue": "q.txt"},
            ],
            "todo": [
                {"project": "secret_proj", "root": "/x", "queue": "q.txt",
                 "jobs": ["secret_r1", "secret_r2"] + [f"secret_q{i}" for i in range(1, 9)], "held": None},
                {"project": "secret_proj", "root": "/p", "queue": "p.txt", "jobs": ["paused_x"], "held": "pause"},
            ],
            "plan": {"t": now, "lanes": [{"project": "secret_proj", "jobs": [{"name": "secret_q8", "t0": now, "t1": now + 3600}]}]},
        }
        glob = {
            "generated": now, "lan": {"ok": True},
            "projects": [{"id": "mine", "lanes": [{"host": "h-busy"}, {"host": "h-idle"}, {"host": "h-down"}]}],
            "hosts": [
                {"id": "h-busy", "worker_up": True, "status": busy_st},
                {"id": "h-idle", "worker_up": True, "status": {"running": [{"project": "mine", "name": "my_run"}], "todo": []}},
                {"id": "h-down", "worker_up": False, "status": busy_st},
            ],
        }
        # 管理员与普通用户（经 users.view）视角均只看到聚合数，绝不泄露他人明细
        acc = U.Access(projects={"mine"}, allowed={"h-busy", "h-idle", "h-down"}, hosts={"h-busy", "h-idle", "h-down"})
        who = U.Ident("amy", "user", frozenset({"read", "project"}), "token", "k")
        for g in (glob, U.view(who, glob, acc=acc)):
            res = A.status("mine", g, now=now + 10)
            lines = {ln.strip().split("：", 1)[0]: ln for ln in res["out"].splitlines() if "：" in ln}
            self.assertIn("；他项 2 跑/8 排", lines["h-busy"])
            self.assertNotIn("忙至", lines["h-busy"])
            self.assertNotIn("他项", lines["h-idle"])
            self.assertNotIn("他项", lines["h-down"])
            for secret in ("secret_proj", "secret_r1", "secret_r2", "secret_q1", "secret_q8", "paused_x", "hold_skip"):
                self.assertNotIn(secret, res["out"])

    def test_wait_request_cache_isolated_by_account_and_project(self):
        amy = make_token("amy", role="user", scopes=("project",))
        bob = make_token("bob", role="user", scopes=("project",))
        PJ.put_config("a", 'id = "a"\n', owner="amy")
        PJ.put_config("b", 'id = "b"\n', owner="bob")
        url = self.lan + "/api/wait"
        save_json(state_dir() / "snapshot.json", {"wake": []})
        a = self.call(url, {"project": "a", "rid": "same", "extra": {"demo": "甲"}}, tok=amy)
        b = self.call(url, {"project": "b", "rid": "same", "extra": {"demo": "乙"}}, tok=bob)
        self.assertEqual((a[0], b[0]), (200, 200), (a, b))
        self.assertEqual(json.loads(a[2])["new"]["demo"], "甲")
        self.assertEqual(json.loads(b[2])["new"]["demo"], "乙")

    def test_user_reads_own_global_schedule_records(self):
        amy = make_token("amy", role="user", scopes=("project",))
        PJ.put_config("own", 'id = "own"\n', owner="amy")
        PJ.put_config("other", 'id = "other"\n', owner="bob")
        self.srv.projects["own"] = Project("own")
        save_json(PJ.out_dir("own") / "snapshot.json", {"hosts": [{"id": "here"}]})
        K.set_sched_ovr("pause", "own", True)
        K.set_sched_ovr("pause", "own", False)
        until = time.time() + 60
        K.set_sched_ovr("focus", "own", True, until)
        K.expire_sched(until + 1)
        K.set_sched_ovr("pause", "other", True)
        log_events([{"kind": "override", "okind": "drain", "act": "add", "target": "own", "msg": "无关主机指令"}])
        for path in ("/records.json", "/p/own/events.json"):
            with self.subTest(path=path):
                status, _, payload = self.call(self.lan + path, tok=amy)
                self.assertEqual(status, 200, payload)
                result = json.loads(payload)
                rows = result["rows"] if path == "/records.json" else result["events"]["here"]
                self.assertCountEqual([(r["okind"], r["act"], r["target"]) for r in rows], [
                    ("pause", "add", "own"), ("pause", "rm", "own"), ("focus", "add", "own"), ("focus", "expire", "own"),
                ])

    def test_user_events_records_and_hosts_borrow_isolation(self):
        """#442：验证普通用户经 HTTP 访问 /p/<id>/events.json、/records.json、/api/hosts 时彻底隔离他人项目数据。"""
        from labmon import api as A
        amy = make_token("amy", role="user", scopes=("read", "project"))
        admin = make_token("boss", role="admin", scopes=("admin", "read", "project"))
        PJ.put_config("own", 'id = "own"\n', owner="amy")
        PJ.put_config("secret-proj", 'id = "secret-proj"\n', owner="bob")
        now = time.time()
        K.hosts_file().write_text(
            '[[hosts]]\nid = "h-shared"\nssh = "remote-h"\nusers = ["amy", "bob"]\n'
            f'[hosts.borrow]\nsince = {int(now - 3600)}\nuntil = {int(now + 3600)}\n'
            'by = "boss"\nholder = "OTHER"\nfor = ["secret-proj"]\naway = true\n'
        )
        self.srv.projects["own"] = Project("own")
        save_json(PJ.out_dir("own") / "snapshot.json", {"hosts": [{"id": "h-shared"}]})
        save_json(state_dir() / "snapshot.json", {
            "generated": now,
            "hosts": [{
                "id": "h-shared", "worker_up": True,
                "status": {
                    "t": now,
                    "info": {"gpus": [{"i": 0, "uuid": "G0"}]},
                    "running": [
                        {"project": "secret-proj", "name": "secret_gpu_job", "gpus": ["G0"], "t0": now - 60, "t1": now + 300},
                    ],
                    "plan": {"t": now, "lanes": [
                        {"project": "secret-proj", "root": "/data/bob/sec", "queue": "jobs/s.txt",
                         "jobs": [{"name": "secret_cpu_plan", "t0": now + 60, "t1": now + 400, "gpus": [], "after": ["secret-proj/pre_sec"]}]},
                    ]},
                },
            }],
            "projects": [{"id": "secret-proj", "lanes": [{"host": "h-shared", "root": "/data/bob/sec", "queue": "jobs/s.txt", "label": "秘密车道"}]}],
            "colors": {"own": "#111111", "secret-proj": "#222222"},
        })
        # 1. GET /p/own/events.json：普通用户 occ 脱敏 + colors 仅含本人项目；管理员完整保留
        st_u, _, bd_u = self.call(self.lan + "/p/own/events.json", tok=amy)
        self.assertEqual(st_u, 200, bd_u)
        ev_u = json.loads(bd_u)
        self.assertEqual(ev_u["colors"], {"own": "#111111"})
        self.assertEqual(len(ev_u["occ"]["h-shared"]), 2)
        for item in ev_u["occ"]["h-shared"]:
            self.assertIsNone(item["p"])
            self.assertEqual(item["n"], "他人占用")
            self.assertIsNone(item["lane"])
            self.assertTrue(item["other"])
            self.assertNotIn("after", item)
        for leak in ("secret-proj", "secret_gpu_job", "secret_cpu_plan", "pre_sec", "秘密车道"):
            self.assertNotIn(leak, bd_u.decode())
        st_a, _, bd_a = self.call(self.lan + "/p/own/events.json", tok=admin)
        self.assertEqual(st_a, 200, bd_a)
        ev_a = json.loads(bd_a)
        # #479：管理员视角同样按 admin_projects 裁剪 colors 与 clean_occ（own 属 amy 被隐藏，secret-proj 因 bob 未开账号算无主项目保留）
        self.assertEqual(ev_a["colors"], {"secret-proj": "#222222"})
        self.assertEqual({x["p"] for x in ev_a["occ"]["h-shared"]}, {"secret-proj"})
        # 2. GET /records.json：共享主机上他人项目事件全部拦截，纯主机事件与本人项目事件放行
        log_events([
            {"kind": "host_down", "host": "h-shared", "msg": "h-shared 掉线"},
            {"kind": "start", "host": "h-shared", "project": "own", "msg": "开始 own_job"},
            {"kind": "start", "host": "h-shared", "project": "secret-proj", "msg": "开始 secret_start"},
            {"kind": "done", "host": "h-shared", "project": "secret-proj", "msg": "完成 secret_done"},
            {"kind": "failed", "host": "h-shared", "project": "secret-proj", "msg": "失败 secret_fail"},
            {"kind": "kill", "host": "h-shared", "project": "secret-proj", "msg": "终止 secret_kill"},
            {"kind": "queue_edit", "host": "h-shared", "project": "secret-proj", "msg": "改队列 secret_q"},
            {"kind": "override", "okind": "pause", "target": "secret-proj", "host": "h-shared", "msg": "暂停 secret-proj"},
        ], t=now)
        rc_u, _, rbd_u = self.call(self.lan + "/records.json", tok=amy)
        self.assertEqual(rc_u, 200, rbd_u)
        msgs_u = [r["msg"] for r in json.loads(rbd_u)["rows"]]
        self.assertCountEqual(msgs_u, ["h-shared 掉线", "开始 own_job"])
        self.assertNotIn("secret", rbd_u.decode())
        rc_a, _, rbd_a = self.call(self.lan + "/records.json", tok=admin)
        self.assertEqual(rc_a, 200, rbd_a)
        msgs_a = [r["msg"] for r in json.loads(rbd_a)["rows"]]
        self.assertIn("完成 secret_done", msgs_a)
        self.assertNotIn("开始 own_job", msgs_a)

        # 3. GET /api/hosts：普通用户按 SELF_BORROW_KEYS 裁剪 borrow（剔除 for/away/holder），且 borrow_text 不报错
        hc_u, _, hbd_u = self.call(self.lan + "/api/hosts", tok=amy)
        self.assertEqual(hc_u, 200, hbd_u)
        hosts_u = json.loads(hbd_u)["hosts"]
        self.assertEqual([h["id"] for h in hosts_u], ["h-shared"])
        bu = hosts_u[0]["borrow"]
        self.assertTrue(set(bu).issubset(set(U.SELF_BORROW_KEYS)))
        self.assertNotIn("for", bu)
        self.assertNotIn("away", bu)
        self.assertNotIn("secret-proj", hbd_u.decode())
        self.assertIn("借用主机", A.borrow_text(bu))
        hc_a, _, hbd_a = self.call(self.lan + "/api/hosts", tok=admin)
        self.assertEqual(hc_a, 200, hbd_a)
        ba = json.loads(hbd_a)["hosts"][0]["borrow"]
        self.assertEqual(ba["for"], ["secret-proj"])
        self.assertTrue(ba["away"])

    def test_admin_blocked_from_other_private_host_and_no_static_index_fallback(self):
        """#479：GET / 移除未过滤静态 index.html 回退；管理员经 HTTP 对他人个人私有主机执行队列/worker/override/init/host/reg 操作一律 403 硬拦截。"""
        admin = make_token("boss", role="admin", scopes=("admin", "read", "project", "deploy"))
        PJ.put_config("p-boss", 'id = "p-boss"\n', owner="boss")
        K.hosts_file().write_text(
            '[[hosts]]\nid = "ext-amy"\nssh = "u@203.0.113.88"\nstandalone = true\nshare = "private"\nowner = "amy"\nusers = ["amy"]\n'
        )
        # 1. GET / 无 snapshot.json 时即使存在未过滤 index.html 也返回 503，绝不回退泄露静态页
        (state_dir() / "index.html").write_text("<html>UNFILTERED_SECRET_STATIC</html>")
        snap_f = state_dir() / "snapshot.json"
        if snap_f.exists():
            snap_f.unlink()
        st_idx, _, bd_idx = self.call(self.lan + "/", tok=admin)
        self.assertEqual(st_idx, 503)
        self.assertNotIn("UNFILTERED_SECRET_STATIC", bd_idx.decode())

        # 2. 管理员对他人个人私有主机 ext-amy 的所有使用与运维路由均 403 拒绝
        for path, body in (
            ("/api/worker/start", {"host": "ext-amy"}),
            ("/api/worker/stop", {"host": "ext-amy"}),
            ("/api/worker/status", {"host": "ext-amy"}),
            ("/api/worker/add", {"host": "ext-amy", "args": ["/tmp/p", "q.txt"], "project": "p-boss"}),
            ("/api/queue/new", {"project": "p-boss", "host": "ext-amy", "jobs": "q.txt"}),
            ("/api/queue/add", {"project": "p-boss", "host": "ext-amy", "jobs": "q.txt", "lines": ["j1 | echo hi"]}),
            ("/api/queue/kill", {"project": "p-boss", "host": "ext-amy", "job": "j1"}),
            ("/api/queue/retry", {"project": "p-boss", "host": "ext-amy", "jobs": "q.txt", "names": ["j1"]}),
            ("/api/override/drain", {"target": "ext-amy"}),
            ("/api/override/pause", {"target": "p-boss", "hosts": ["ext-amy"]}),
            ("/api/project/init", {"host": "ext-amy", "name": "p-boss"}),
            ("/api/host/return", {"id": "ext-amy"}),
            ("/reg/move", {"to": "ext-amy", "items": [{"project": "p-boss", "root": "/tmp/p", "jobs": "q.txt", "host": "pub-1"}]}),
            ("/reg/rm", {"host": "ext-amy", "project": "p-boss", "items": [{"root": "/tmp/p", "jobs": "q.txt"}]}),
        ):
            with self.subTest(path=path):
                st, _, bd = self.call(self.lan + path, body=body, tok=admin)
                self.assertEqual(st, 403, f"{path} 应 403 硬拦截他人私有机，实际 {st}: {bd}")
        st_qls, _, bd_qls = self.call(self.lan + "/api/queue/ls?project=p-boss&host=ext-amy", tok=admin)
        self.assertEqual(st_qls, 403, bd_qls)

    def test_standby_precedes_object_permissions(self):
        amy = make_token("amy", role="user", scopes=("project",))
        read, _ = U.token_add("amy", "只读", ["read"])
        PJ.put_config("old", 'id = "old"\n', owner="bob")
        with mock.patch.object(S.LS, "primary", return_value=False):
            for method, path, body in (
                ("GET", "/api/project/old/config", None),
                ("HEAD", "/api/project/old/config", None),
                ("PUT", "/api/project/old/config", {"text": 'id = "old"\n'}),
                ("POST", "/api/wait", {"project": "old"}),
                ("POST", "/api/worker/status", {"host": "new-host"}),
            ):
                with self.subTest(method=method, path=path):
                    code, _, payload = self.call(self.lan + path, body, tok=amy, method=method)
                    self.assertEqual(code, 409, payload)
                    if method != "HEAD":
                        self.assertTrue(json.loads(payload)["standby"])
            self.assertEqual(self.call(self.lan + "/api/project/old/config")[0], 401)
            self.assertEqual(self.call(self.lan + "/api/wait", {"project": "old"}, tok=read)[0], 403)
            self.assertEqual(self.call(self.lan + "/p/old/")[0], 302)
            self.assertEqual(self.call(self.lan + "/p/old/", tok=amy)[0], 403)
            self.assertEqual(self.call(self.wan + "/login")[0], 200)
            self.assertEqual(self.call(self.wan + "/api/logout", {})[0], 200)

    def test_download_uses_running_commit_and_entry(self):
        tok = make_token("amy", role="user", scopes=("read",))
        with mock.patch.object(S.DI, "install_sh", return_value=("labmon-install.sh", "脚本")) as pack:
            path = "/api/client/install.sh?"
            for site, base in ((self.lan, self.lan + "/"), (self.wan, self.wan.replace("http:", "https:") + "/tx/")):
                url = site + path + urllib.parse.urlencode({"base": base})
                status, head, _ = self.call(url, tok=tok)
                self.assertEqual((status, head["Content-Disposition"]), (200, 'attachment; filename="labmon-install.sh"'))
                pack.assert_called_with(base, None, site == self.wan, S.DP.RUNNING["commit"])
            for base in (self.wan, "https://evil.example/tx/", self.wan.replace("http:", "https:") + "/../"):
                self.assertEqual(self.call(self.wan + path + urllib.parse.urlencode({"base": base}), tok=tok)[0], 400)
        with mock.patch.object(S.LS, "primary", return_value=False):
            status, _, response = self.call(self.wan + "/api/client/wheel", tok=tok)
            self.assertEqual(status, 409)
            self.assertTrue(json.loads(response)["standby"])

    def test_client_ca_crt_endpoint(self):
        """#477：/api/client/ca.crt 鉴权、未配置 404、已配置返回纯 PEM 公钥且拒绝私钥；/api/me 返回 has_ca。"""
        import shutil
        import subprocess
        tok = make_token("amy", role="user", scopes=("read",))
        # 未登录 401
        self.assertEqual(self.call(self.lan + "/api/client/ca.crt")[0], 401)
        # 未配置 ca_cert 返回 404，且 /api/me has_ca 为 False
        self.assertEqual(self.call(self.lan + "/api/client/ca.crt", tok=tok)[0], 404)
        me0 = json.loads(self.call(self.lan + "/api/me", tok=tok)[2])
        self.assertFalse(me0["has_ca"])
        if not shutil.which("openssl"):
            return
        with tempfile.TemporaryDirectory() as td:
            ca_crt = Path(td) / "ca.crt"
            ca_key = Path(td) / "ca.key"
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                 "-subj", "/CN=test-ca", "-keyout", str(ca_key), "-out", str(ca_crt)],
                check=True, capture_output=True,
            )
            pem = ca_crt.read_text(encoding="ascii")
            write_atomic(K.hosts_file(), f'[server]\nca_cert = "{ca_crt}"\n')
            status, head, body = self.call(self.lan + "/api/client/ca.crt", tok=tok)
            self.assertEqual(status, 200)
            self.assertEqual(head["Content-Type"], "application/x-pem-file")
            self.assertEqual(head["Content-Disposition"], 'attachment; filename="labmon-ca.crt"')
            self.assertEqual(body.decode("ascii") if isinstance(body, bytes) else body, pem)
            self.assertNotIn("PRIVATE KEY", body.decode("ascii", errors="replace") if isinstance(body, bytes) else body)
            me1 = json.loads(self.call(self.lan + "/api/me", tok=tok)[2])
            self.assertTrue(me1["has_ca"])
            self.assertEqual(me1.get("board_urls"), {"lan": None, "public": None, "public_exact": False})
            # #824：复用唯一 board_urls，双入口配置时内网与公网 /api/me 均下发完整双入口根地址
            write_atomic(
                K.hosts_file(),
                f'[server]\nca_cert = "{ca_crt}"\nlan_hosts = ["127.0.0.1:8765"]\npublic_hosts = ["pub.example"]\n',
            )
            me_lan = json.loads(self.call(self.lan + "/api/me", tok=tok)[2])
            self.assertEqual(me_lan.get("board_urls"), {"lan": "http://127.0.0.1:8765", "public": "https://pub.example", "public_exact": False})
            me_pub = json.loads(self.call(self.wan + "/api/me", tok=tok)[2])
            self.assertEqual(me_pub.get("board_urls"), {"lan": "http://127.0.0.1:8765", "public": "https://pub.example", "public_exact": False})
            # 误配私钥文件时服务端拒绝分发（503）
            write_atomic(K.hosts_file(), f'[server]\nca_cert = "{ca_key}"\n')
            self.assertEqual(self.call(self.lan + "/api/client/ca.crt", tok=tok)[0], 503)

    def test_removed_account_does_not_inherit_old_grants(self):
        admin = make_token()
        amy = make_token("amy", role="user", scopes=("project",))
        PJ.put_config("exp", 'id = "exp"\n', owner="amy")
        K.hosts_file().write_text('[[hosts]]\nid = "a"\nssh = "remote-a"\nusers = ["amy"]\n')
        uri = self.lan + "/api/project/exp/config"
        self.assertEqual(self.call(uri, tok=amy)[0], 200)
        self.assertEqual(self.call(self.lan + "/api/users/remove", {"name": "Amy"}, tok=admin)[0], 200)
        self.assertEqual(self.call(uri, tok=amy)[0], 401)
        self.assertIsNone(PJ.owner("exp"))
        new = make_token("amy", role="user", scopes=("project",))
        self.assertEqual(self.call(uri, tok=new)[0], 403)
        self.assertEqual(json.loads(self.call(self.lan + "/api/hosts", tok=new)[2])["hosts"], [])

    def test_account_onboarding_binding(self):
        from labmon import fleet as F
        from labmon.state import save_json
        K.hosts_file().write_text('[fleet]\ninterval = 600\n')
        save_json(F.state_file("people.json"), {"Amy": {}, "Bob": {}})
        boss, ordinary = make_token(), make_token("reader", role="user", scopes=("project",))
        add = self.lan + "/api/users/add"
        listing = lambda: json.loads(self.call(self.lan + "/api/users", tok=boss)[2])  # noqa: E731
        self.assertEqual(listing()["person_choices"], ["Amy", "Bob"])
        for body in ({"name": "amy"}, {"name": "amy", "person": None}, {"name": "amy", "person": "未知"}):
            rc, _, raw = self.call(add, body, tok=boss)
            self.assertIn(rc, (400, 409))
            self.assertNotIn("code", json.loads(raw))
            self.assertIsNone(U.account("amy"))
        self.assertEqual(self.call(add, {"name": "amy", "person": "Amy"}, tok=ordinary)[0], 403)
        self.assertEqual(self.call(add, {"name": "amy", "person": "Amy"}, tok=boss)[0], 200)
        self.assertNotIn("Amy", listing()["person_choices"])
        self.assertEqual(self.call(add, {"name": "retry", "person": "Amy"}, tok=boss)[0], 409)
        self.assertIsNone(U.account("retry"))
        self.assertEqual(self.call(self.lan + "/fleet/op/person", {"name": "Amy", "remove": True}, tok=boss)[0], 409)
        self.assertEqual(self.call(add, {"name": "retry", "person": "Bob"}, tok=boss)[0], 200)

    def test_accounts_api(self):
        admin = make_token()
        from labmon import fleetboot as FB
        for name in ("amy", "carol"):
            FB.set_person(name, create=True, roster_only=True)
        code = json.loads(self.call(self.lan + "/api/users/add", {"name": "amy", "person": "amy"}, tok=admin)[2])["code"]
        self.assertRegex(code, r"^[2-9A-Z]{4}-[2-9A-Z]{4}-[2-9A-Z]{4}$")
        st, h, _ = self.call(self.lan + "/api/setup", {"name": "amy", "code": code, "password": "amy password"})
        amy = h["Set-Cookie"].split(";")[0].split("=", 1)[1]
        st, _, body = self.call(self.lan + "/api/password", {"old": "not it", "new": "amy password 2"}, cookie=amy)
        self.assertEqual((st, json.loads(body)["error"]), (403, "原口令不对"))       # 不是 401：页面拿到 401 会跳登录页（PR #176 审查）
        self.assertEqual(self.call(self.lan + "/api/me", cookie=amy)[0], 200)                              # 会话照样有效
        self.assertEqual(self.call(self.lan + "/api/users/add", {"name": "bob"}, cookie=amy)[0], 403)      # 普通用户不能加人
        tok = json.loads(self.call(self.lan + "/api/tokens/add", {"name": "只读", "scopes": ["read"]}, cookie=amy)[2])
        self.assertTrue(tok["token"].startswith("lm_"))
        self.assertEqual(self.call(self.lan + "/api/tokens/add", {"name": "x", "scopes": ["read"]}, tok=tok["token"])[0], 403)  # 令牌不能再造令牌
        self.assertEqual(self.call(self.lan + "/overview.json", tok=tok["token"])[0], 200)
        L = json.loads(self.call(self.lan + "/api/users", tok=admin)[2])
        self.assertEqual({u["name"]: (u["role"], len(u["sessions"]), len(u["tokens"])) for u in L["users"]}, {"boss": ("admin", 0, 1), "amy": ("user", 1, 1)})
        self.assertNotIn(tok["token"], json.dumps(L))
        self.assertEqual(self.call(self.lan + "/api/users/revoke", {"name": "amy"}, tok=admin)[0], 200)
        self.assertEqual(self.call(self.lan + "/overview.json", tok=tok["token"])[0], 401)               # 吊销后立即失效
        self.assertEqual(self.call(self.lan + "/overview.json", cookie=amy)[0], 401)
        self.call(self.lan + "/api/users/add", {"name": "carol", "person": "carol"}, tok=admin)
        st, _, body = self.call(self.lan + "/api/users/remove", {"name": "carol"}, tok=admin)
        self.assertEqual((st, json.loads(body)["msg"]), (200, "删了账号 carol，它的会话与令牌都已失效"))
        self.assertEqual(self.call(self.lan + "/api/users/remove", {"name": "boss"}, tok=admin)[0], 409)            # 不能删自己
        self.assertEqual(self.call(self.lan + "/api/users/remove", {"name": "amy"}, cookie=amy)[0], 401)
        self.assertNotIn("carol", [u["name"] for u in json.loads(self.call(self.lan + "/api/users", tok=admin)[2])["users"]])
        st, _, body = self.call(self.lan + "/api/users/role", {"name": "boss", "admin": False}, tok=admin)
        self.assertEqual((st, "最后一个管理员" in json.loads(body)["error"]), (409, True))
        self.assertEqual(self.call(self.lan + "/api/users/role", {"name": "amy", "admin": True}, tok=admin)[0], 200)
        self.assertEqual(self.call(self.lan + "/api/users/role", {"name": "boss", "admin": False}, tok=admin)[0], 200)
        self.assertEqual(self.call(self.lan + "/api/users", tok=admin)[0], 403)                          # 撤了管理员：它的 admin 令牌下一次请求就不行

    def test_wrong_password_not_logged(self):
        fixtures.add_account("boss", "admin", "本机命令行")
        lines = []
        with mock.patch("labmon.serve.log", lines.append):
            for _ in range(U.FAIL_MAX):
                self.assertEqual(self.call(self.lan + "/api/login", {"name": "boss", "password": "hunter2-secret"})[0], 401)
            self.assertEqual(self.call(self.lan + "/api/login", {"name": "boss", "password": "hunter2-secret"})[0], 429)
        self.assertTrue(lines)
        self.assertFalse([x for x in lines if "hunter2" in x])
        self.assertNotIn("hunter2", U.path().read_text())

    def test_login_setup_code_fallback_http_and_no_secret_leak(self):
        # #841：HTTP 层 POST /api/login 精准兜底 409 need_setup / 400 setup_expired，零原文回传与零日志泄露
        fixtures.add_account("boss", "admin", "本机命令行")
        code = fixtures.add_account("amy", "user", "boss")
        lines = []
        with mock.patch("labmon.serve.log", lines.append):
            st, h, body = self.call(self.lan + "/api/login", {"name": "amy", "password": code})
        js = json.loads(body)
        self.assertEqual(st, 409)
        self.assertTrue(js.get("need_setup"))
        self.assertNotIn(code, body.decode())
        self.assertEqual(h.get("Cache-Control"), "no-store")
        self.assertFalse([x for x in lines if code in x])

        # 差 1 位仍 401 且不含 need_setup
        bad = code[:-1] + ("2" if code[-1] != "2" else "3")
        st, _, body = self.call(self.lan + "/api/login", {"name": "amy", "password": bad})
        js = json.loads(body)
        self.assertEqual((st, js.get("error")), (401, "登录名或口令不对"))
        self.assertNotIn("need_setup", js)

        # 未被消耗的设置码仍可完成 /api/setup
        st, _, _ = self.call(self.lan + "/api/setup", {"name": "amy", "code": code, "password": "amy strong pw"})
        self.assertEqual(st, 200)

        # 过期设置码返 400 setup_expired 且不回传原文
        code2 = fixtures.add_account("carol", "user", "本机命令行", t=1000)
        st, _, body = self.call(self.lan + "/api/login", {"name": "carol", "password": code2})
        js = json.loads(body)
        self.assertEqual(st, 400)
        self.assertTrue(js.get("setup_expired"))
        self.assertNotIn(code2, body.decode())

    def test_routes_table(self):
        from labmon.serve import ROUTES, login_url, route_of, safe_next
        r = route_of("POST", "/something/new")
        self.assertEqual((r.scope, r.admin, r.lan), ("admin", True, False))      # 没登记的 POST 从严：只给管理员
        self.assertEqual(route_of("GET", "/whatever").scope, "read")
        for path in ("/fleet/op/renew", "/fleet/probe/x", "/renew/a/cancel"):
            self.assertTrue(route_of("POST", path).ops, path)
        self.assertEqual({r.path.pattern for r in ROUTES if r.method == "GET" and r.lan},
                         {r"/api/admin/backup", r"/api/admin/deploy", r"/api/users", r"/api/pools/options"})   # 只在内网入口的读：冷备、部署/自诊、账号与算力池管理（#17、#240、#536）
        self.assertEqual((login_url("/"), login_url("/p/a/"), login_url("/p/a")), ("login?next=", "../../login?next=p/a/", "../login?next=p/a"))
        for bad in ("//evil.example", "https://evil.example", "/abs", "../x", "a\\b", "p/../../x"):
            self.assertEqual(safe_next(bad), "", bad)
        self.assertEqual(safe_next("p/a/"), "p/a/")


class GuardTest(unittest.TestCase):
    """防跨站请求与 DNS 重绑定（#158，serve.Handler._gate）：POST 只认 JSON 类型、带了 Sec-Fetch-Site 的只认 same-origin 与 none；
    Host 只认 127.0.0.1、localhost 加这个入口的端口（[server] 另认的与缺省端口见 test_public.HostTest）。被拒的请求不进路由（也不看登录）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        os.environ["LABMON_STATE"] = str(Path(self.tmp.name) / "state")

    def tearDown(self):
        if getattr(self, "srv", None):
            self.srv.shutdown()
            self.srv.server_close()
        self.tmp.cleanup()

    def start(self):
        self.srv = Server(("127.0.0.1", 0), [])
        threading.Thread(target=self.srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.port = self.srv.server_address[1]
        self.tok = make_token()

    def req(self, method, path, headers=None, body=None):
        import http.client
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.putrequest(method, path, skip_host="Host" in (headers or {}))
        for k, v in {"Authorization": f"Bearer {self.tok}", **(headers or {})}.items():
            c.putheader(k, v)
        b = body if body is not None else (b"{}" if method == "POST" else b"")
        if method == "POST":
            c.putheader("Content-Length", str(len(b)))
        c.endheaders(b or None)
        r = c.getresponse()
        out = (r.status, r.read())
        c.close()
        return out

    def test_post_needs_json_and_same_site(self):
        self.start()
        js = {"Content-Type": "application/json"}
        with mock.patch.object(self.srv.overview, "collect_now", return_value=None) as go:
            # 跨站表单能拼出的三种类型（text/plain 能凑出 JSON 请求体）、不带类型的都拒，不进路由
            for ct in ("text/plain", "application/x-www-form-urlencoded", "multipart/form-data; boundary=x", None):
                code, _ = self.req("POST", "/collect?fresh", {"Content-Type": ct} if ct else {}, b'{"project": "a"}')
                self.assertEqual(code, 415, ct)
            for site in ("cross-site", "same-site"):                 # 别的站点（含同一站点的别的端口与子域）来的
                code, body = self.req("POST", "/collect?fresh", {**js, "Sec-Fetch-Site": site})
                self.assertEqual(code, 403, site)
                self.assertIn("跨站", json.loads(body)["error"])
            go.assert_not_called()
            # 同源页面（same-origin）、地址栏与命令行（none、不带）照常进路由；类型带 charset 也认
            for h in ({**js, "Sec-Fetch-Site": "same-origin"}, {**js, "Sec-Fetch-Site": "none"}, js,
                      {"Content-Type": "application/json; charset=utf-8"}):
                self.assertEqual(self.req("POST", "/collect?fresh", h)[0], 504, h)
            self.assertEqual(go.call_count, 4)
        self.assertEqual(self.req("POST", "/nope", js)[0], 404)

    def test_host_allowlist(self):
        self.start()
        js = {"Content-Type": "application/json"}
        for host in (f"127.0.0.1:{self.port}", f"localhost:{self.port}", f"LocalHost:{self.port}"):
            self.assertEqual(self.req("GET", "/favicon.ico", {"Host": host})[0], 204, host)
            self.assertEqual(self.req("POST", "/nope", {**js, "Host": host})[0], 404, host)
        # DNS 重绑定：攻击者的域名解析到 127.0.0.1，Host 是它的名字；端口不对、不带端口、局域网 IP 都不认
        for host in (f"evil.example:{self.port}", f"127.0.0.1.evil.example:{self.port}", f"127.0.0.1:{self.port + 1}", "127.0.0.1",
                     f"192.0.2.3:{self.port}", f"localhost.:{self.port}"):
            code, body = self.req("GET", "/overview.json", {"Host": host})
            self.assertEqual(code, 403, host)
            self.assertIn("Host", body.decode())
            self.assertEqual(self.req("POST", "/nope", {**js, "Host": host})[0], 403, host)



class OverviewTest(unittest.TestCase):
    def test_reads_worker_status(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            wh = d / "alice" / "labmon" / "hosts" / "here"
            wh.mkdir(parents=True)
            now = time.time()
            j1 = running_job("j1", "demo-b", root=str(d / "alice" / "projects" / "demo-b" / "run"), pid=5, gpus=["GPU-a"], use={"ram": 30, "vram": 20000})
            st = fake_status(t=now, host="here", gpu_procs=[{"hpid": 9, "pid": 5, "mb": 20000, "uuid": "GPU-a", "owner": "job", "job": "j1"}],
                             info={"gpus": [{"i": 0, "uuid": "GPU-a", "name": "NVIDIA RTX A6000", "total": 49140, "used": 30000, "util": 80}],
                                   "mem": {"limit": 122, "used": 40, "src": "cgroup"}, "cpu_used": 3.5, "disk": [], "started": now - 3600},
                             running=[j1], waiting=[waiting_job("e", "a1", "等", root=str(d / "alice" / "project-a" / "r9"))])
            a1 = str(d / "alice" / "project-a")
            st["storage"] = {"projects": {a1: "a1"}, "local": {"a1": {"cache": 1, "scratch": 2}}}
            st["plan"] = {"t": now, "lanes": [{"root": str(d / "alice" / "projects" / "demo-b" / "run"), "queue": "jobs/q.txt", "project": "demo-b", "kind": "queue",
                                               "jobs": [{"name": "j1", "t0": now - 3600, "t1": now + 600, "gpus": [0], "run": True},
                                                        {"name": "j2", "t0": now + 600, "t1": now + 1200, "gpus": [0], "after": [["a1", "x"]]}]}]}
            st["info"]["disk"] = [{"path": str(d / "alice"), "free": 200, "total": 1000}]
            (wh / "status.json").write_text(json.dumps(st))
            ix = d / "alice" / "labmon" / "disk"
            ix.mkdir(parents=True)
            (ix / "index.json").write_text(json.dumps({"root": str(d), "host": "here", "t": now, "split": [], "units": {
                a1: {"b": 5 * 2 ** 30, "n": 9, "t": now, "s": 3, "age": [0, 0, 0, 0, 0]},
                str(d / "alice" / "other"): {"b": 1, "n": 1, "t": now, "s": 1, "age": [0, 0, 0, 0, 0]}}}))
            (wh / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in [
                {"t": now - 60, "kind": "start", "msg": "开始 j1"},
                {"t": now - 50, "kind": "override", "msg": "临时指令：drain 主机，无期限", "act": "add", "okind": "drain"},
                {"t": now - 40, "kind": "wait", "msg": "等待", "root": str(d / "alice" / "project-a" / "r9"), "queue": "jobs/q.txt", "why": "drain"}]))
            (wh / "worker.log").write_text("2026-11-04 10:00:00 worker 启动\n")
            # old 没写 project、没有起止（存用量时跳过）；old2、old3 是 epoch 秒的 t0 / t1
            (wh / "usage.jsonl").write_text(json.dumps({"name": "old", "root": str(d / "alice" / "project-a" / "r9"), "rc": "0"}) + "\n"
                                            + json.dumps({"name": "old2", "root": str(d / "alice" / "project-a" / "r9"), "project": "a1", "rc": "0",
                                                          "t0": now - 7200, "t1": now - 3600, "gpus": ["GPU-a"]}) + "\n"
                                            + json.dumps({"name": "old3", "root": str(d / "alice" / "project-a" / "r9"), "project": "a1", "rc": "0",
                                                          "t0": now - 3000, "t1": now - 2400, "gpus": ["GPU-a"], "wait": 5.0}) + "\n")
            (d / "hosts.toml").write_text(f'[[hosts]]\nid = "here"\ndata_root = "{d / "alice"}"\n'
                                          f'[[hosts]]\nid = "gone"\nreturned = "2026-11-01 10:00"\n'
                                          '[sched]\nhalf_life_h = 12\nwait_cap_min = 0\n[sched.weight]\na1 = 2\ndemo-b = "x"\n')
            env = {"LABMON_HOSTS": str(d / "hosts.toml"), "LABMON_STATE": str(d / "state")}
            old = {k: os.environ.get(k) for k in env}
            os.environ.update(env)
            try:
                pj = [{"id": "a1", "title": "A1", "queues": [{"root": str(d / "alice" / "project-a" / "*"), "host": "here"}]},
                      {"id": "demo-b", "running": [{"id": "j1", "progress": [3, 10], "eta_ts": now + 600}]}]
                snap = O.collect(pj)
                snap = O.collect(pj)
            finally:
                for k, v in old.items():
                    os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)
            self.assertEqual([h["id"] for h in snap["hosts"]], ["here"])          # 已归还的主机不读
            h = snap["hosts"][0]
            self.assertTrue(h["worker_up"])
            self.assertEqual((h["status"]["running"][0]["project"], h["status"]["running"][0]["link"]), ("demo-b", "demo-b"))   # 只认 worker 写的项目 id
            self.assertEqual((h["status"]["waiting"][0]["project"], h["status"]["waiting"][0]["link"]), ("a1", "a1"))
            self.assertEqual([x.get("project") for x in h["done"]], [None, "a1", "a1"])     # 没写 project 的旧行不按目录猜
            self.assertEqual(h["log"], ["2026-11-04 10:00:00 worker 启动"])
            self.assertEqual(len(h["series"]), 2)
            self.assertEqual(h["status"]["running"][0]["prog"]["progress"], [3, 10])   # 进度按项目与任务名从项目看板对上
            self.assertEqual(set(snap["colors"]), {"demo-b", "a1"})
            self.assertIn('"worker_up": true', (d / "state" / "overview" / "index.html").read_text())
            # 运行中任务的预计结束（项目看板按进度算的）写给 worker 推演；占用：已跑的从本机存的用量记录来，在跑与排队的从推演来
            self.assertEqual(json.loads((wh / "eta.json").read_text())["jobs"], {"demo-b|j1": round((now + 600) / 60) * 60})
            self.assertEqual(json.loads((wh / "eta.json").read_text())["prog"], [])            # 未标进度来源的不进 prog（#149）
            with mock.patch.dict(os.environ, {"LABMON_STATE": str(d / "state")}):
                usage = [r for _, r in DB.query_usage(hosts=["here"])]
            self.assertEqual((usage[0]["gi"], usage[0]["wait"]), ([0], None))                  # 用的卡也存序号（换容器后 uuid 全变还能画）
            self.assertEqual([(r["n"], r["s"], r["t"]) for r in usage], [("old2", now - 7200, now - 3600), ("old3", now - 3000, now - 2400)])
            os.environ.update(env)
            try:                                                     # eta.json 的 t 是给 worker 与服务器上的任务开始时刻比的：按这台的时钟差换算
                O._CLOCK["here"] = 3600
                pj[1]["running"][0]["eta_ts"] = now + 1200
                O.collect(pj)
            finally:
                for k, v in old.items():
                    os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)
            self.assertGreater(json.loads((wh / "eta.json").read_text())["t"], now + 3000)
            sj = json.loads((wh / "sched.json").read_text())
            own = sj.pop("owner")
            self.assertEqual(sj, {"half_life_h": 12, "weight": {"a1": 2}})   # [sched] 原样下发，不是正数的不发
            self.assertEqual((set(own), len(set(own.values()))), ({"a1", "demo-b"}, 1))   # 各项目算在谁名下（#23）：都没主人，归管理员、算一个人
            self.assertEqual(json.loads((wh / "returned.json").read_text()), {"hosts": ["gone"]})   # 主机清单里已归还的（#25 非阻塞 1）
            occ = {r["n"]: r for r in snap["occ"]["here"]}
            self.assertEqual((occ["old2"]["st"], occ["old2"]["g"], occ["old2"]["p"]), ("done", [0], "a1"))
            self.assertEqual((occ["j1"]["st"], occ["j2"]["st"], occ["j2"]["after"]), ("run", "plan", [["a1", "x"]]))
            with mock.patch.dict(os.environ, {"LABMON_STATE": str(d / "state")}):
                self.assertEqual(len(DB.query_usage(hosts=["here"])), 2)   # 两次采集不重复记
            # worker 事件续存进本机 hostlog（跳过任务起止，两次采集不重复），项目页按主机取 30 天
            os.environ["LABMON_STATE"] = str(d / "state")
            try:
                self.assertEqual([e["kind"] for e in records(host="here")][::-1], ["override", "wait"])
                from labmon import disk as DK
                st = DK.project_storage("a1")
                self.assertEqual([(d["path"], d["name"], d["b"], d["t"]) for d in st["dirs"]], [(a1, "", 5 * 2 ** 30, now)])   # 旧 worker 没拆开：整个项目目录一项
                self.assertEqual((st["roots"], st["b"], st["free"], st["total"], st["warn_gb"], st["local"]),
                                 ([a1], 5 * 2 ** 30, 200 * 2 ** 30, 1000 * 2 ** 30, 30, {"here": {"cache": 1, "scratch": 2}}))
                self.assertEqual([o["name"] for o in snap["disk"]["owners"]], ["alice"])     # 索引变了才取回（第二次采集不再传）
            finally:
                os.environ.pop("LABMON_STATE") if old["LABMON_STATE"] is None else os.environ.__setitem__("LABMON_STATE", old["LABMON_STATE"])


class RegsTest(unittest.TestCase):
    """登记的全局视图（全局快照的 regs，#93）：在用主机取状态里的 queues，已归还的与主机清单里没有的经同一 worker_home 的第一台在用主机读登记文件。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = self.d = Path(self.tmp.name)
        self.home = d / "alice" / "labmon" / "hosts"
        (d / "hosts.toml").write_text(f'[[hosts]]\nid = "a"\ndata_root = "{d / "alice"}"\n[[hosts]]\nid = "b"\ndata_root = "{d / "alice"}"\n'
                                      f'[[hosts]]\nid = "c"\ndata_root = "{d / "other"}"\n'
                                      f'[[hosts]]\nid = "gone"\nlabel = "借 X"\ndata_root = "{d / "alice"}"\nreturned = "2026-11-01 10:00"\n')
        self.env = {"LABMON_HOSTS": str(d / "hosts.toml"), "LABMON_STATE": str(d / "state")}
        self.old = {k: os.environ.get(k) for k in self.env}
        os.environ.update(self.env)
        O._SENT.clear()

    def tearDown(self):
        for k, v in self.old.items():
            os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)
        self.tmp.cleanup()

    def reg(self, host, name, **kw):
        q = self.home / host / "queues"
        q.mkdir(parents=True, exist_ok=True)
        (q / f"{name}.json").write_text(kw.pop("raw", None) or json.dumps(kw))

    def test_active_status_returned_files_and_stale(self):
        st_q = {"root": "/r/p1", "jobs": "jobs/a.txt", "gpus": [0], "project": "p1", "stop": "boundary", "empty": True, "dur": {}}
        (self.home / "a").mkdir(parents=True)
        (self.home / "a" / "status.json").write_text(json.dumps(fake_status(host="a", queues=[st_q])))
        self.reg("a", "only_in_file", root="/r/x", jobs="jobs/x.txt", project="p9")          # a 有状态：登记取状态，不读文件
        self.reg("b", "b1", root="/r/p1", jobs="jobs/b.txt", project="p1", added="2026-11-10 09:00")   # b 的 worker 没写过状态：读文件
        self.reg("gone", "g1", root="/r/p1", jobs="jobs/g.txt", project="p1", stop="term")
        self.reg("gone", "bad", raw="{半个")
        self.reg("old", "o1", root="/r/p2", jobs="jobs/o.txt", project="p2")                   # 主机清单里已没有这台
        (self.home / "empty" / "queues").mkdir(parents=True)
        calls = []
        real = O.fetch
        O.fetch = lambda h, timeout=60: (calls.append((h["id"], h.get("regs"))), real(h, timeout))[1]
        try:
            snap = O.collect([], use_ssh=False)
        finally:
            O.fetch = real
        regs = {x["host"]: x for x in snap["regs"]}
        self.assertEqual([x["host"] for x in snap["regs"]], ["a", "b", "c", "gone", "empty", "old"])
        self.assertEqual(dict(calls)["a"], ["a", "b", "c"])                 # 每个 worker_home 挑第一台：a 读 alice 的，c 读 other 的
        self.assertEqual(dict(calls)["c"], ["a", "b", "c"])
        self.assertIsNone(dict(calls)["b"])
        a = regs["a"]
        self.assertEqual((a["state"], a["stale"], a["queues"]),
                         ("active", False, [{"root": "/r/p1", "jobs": "jobs/a.txt", "project": "p1", "stop": "boundary", "gpus": [0], "empty": True, "sleeping": False, "added_t": None}]))
        self.assertEqual([(q["jobs"], q["added"], q["key"]) for q in regs["b"]["queues"]], [("jobs/b.txt", "2026-11-10 09:00", "b1")])
        self.assertEqual(regs["c"]["queues"], [])                          # c 的 worker_home 读到了、没有登记
        g = regs["gone"]
        self.assertEqual((g["state"], g["label"], g["returned"], [q["stop"] for q in g["queues"]]),
                         ("returned", "借 X", K.parse_time("2026-11-01 10:00"), ["term"]))
        self.assertEqual((regs["old"]["state"], regs["old"]["queues"][0]["project"]), ("unlisted", "p2"))
        self.assertEqual(regs["empty"]["queues"], [])
        # 首选代读主机 a 这一轮连不上、同域 b 仍在线：自动切换到 b 补读登记（#212），a 自己沿用并标 stale，b 与 gone 均读到最新（不标 stale）
        O.fetch = lambda h, timeout=60: (None, "ssh 超时") if h["id"] == "a" else real(h, timeout)
        try:
            snap = O.collect([], use_ssh=False)
        finally:
            O.fetch = real
        regs = {x["host"]: x for x in snap["regs"]}
        self.assertEqual((regs["gone"]["stale"], regs["gone"]["queues"][0]["jobs"]), (False, "jobs/g.txt"))
        self.assertEqual((regs["a"]["stale"], regs["a"]["queues"][0]["jobs"]), (True, "jobs/a.txt"))
        self.assertEqual((regs["b"]["stale"], regs["b"]["queues"][0]["jobs"]), (False, "jobs/b.txt"))
        self.assertFalse(regs["c"]["stale"])
        self.assertEqual({x["host"] for x in snap["regs"]}, {"a", "b", "c", "gone", "empty", "old"})
        # 整块共享域（a 与 b）都连不上：已归还的与该域主机均沿用上一轮、标 stale，另一域 c 不受影响
        O.fetch = lambda h, timeout=60: (None, "ssh 超时") if h["id"] in ("a", "b") else real(h, timeout)
        try:
            snap = O.collect([], use_ssh=False)
        finally:
            O.fetch = real
        regs = {x["host"]: x for x in snap["regs"]}
        self.assertEqual((regs["gone"]["stale"], regs["gone"]["queues"][0]["jobs"]), (True, "jobs/g.txt"))
        self.assertEqual((regs["a"]["stale"], regs["a"]["queues"][0]["jobs"]), (True, "jobs/a.txt"))
        self.assertEqual((regs["b"]["stale"], regs["b"]["queues"][0]["jobs"]), (True, "jobs/b.txt"))
        self.assertFalse(regs["c"]["stale"])
        self.assertEqual({x["host"] for x in snap["regs"]}, {"a", "b", "c", "gone", "empty", "old"})

    def test_project_lane_follows_registration(self):
        # 端到端（#94、#417）：几台共用一个 worker_home；monitor.toml 不写 [[queues]] 与 [[hosts]]，项目不限模式按 compute_scope 展开全部可用主机 [a, b, c]，
        # 工作台读到的登记（regs）在 b 上 → 项目页的车道在 b；登记换到 a（worker add 搬过去）→ 同一车道 id 换到 a；别的项目的登记不进来
        root = self.d / "proj"
        (root / "jobs").mkdir(parents=True)
        (root / "jobs" / "q.txt").write_text("x1|echo 1\nx2|echo 2\n")
        (self.d / "m.toml").write_text('id = "p1"\n')
        cfg = load(self.d / "m.toml")
        self.reg("b", "q", root=str(root), jobs="jobs/q.txt", project="p1")
        self.reg("b", "z", root="/r/z", jobs="jobs/z.txt", project="p9")
        O.collect([], use_ssh=False)
        snap = C.collect(cfg)
        self.assertEqual(([h["id"] for h in snap["hosts"]], [(ln["id"], ln["host"], ln["total"]) for ln in snap["lanes"]]), (["a", "b", "c"], [("proj/jobs/q.txt", "b", 2)]))
        (self.home / "b" / "queues" / "q.json").unlink()
        self.reg("a", "q", root=str(root), jobs="jobs/q.txt", project="p1")
        O.collect([], use_ssh=False)
        snap = C.collect(cfg)
        self.assertEqual(([h["id"] for h in snap["hosts"]], [(ln["id"], ln["host"], ln["total"]) for ln in snap["lanes"]]), (["a", "b", "c"], [("proj/jobs/q.txt", "a", 2)]))


    def test_duplicate_on_two_active_hosts_takes_later(self):
        # 同一清单登记在两台在用主机上（#88 之前会有）：在用主机的登记取自 worker 状态，状态里带登记时刻 added，项目车道取登记晚的那台（Codex 审查 #114）
        for h, added in (("a", 1_800_000_600), ("b", 1_800_000_000)):
            (self.home / h).mkdir(parents=True)
            q = {"root": "/r/p", "jobs": "jobs/q.txt", "gpus": None, "project": "p1", "stop": "boundary", "empty": False, "added_t": added, "dur": {}}
            (self.home / h / "status.json").write_text(json.dumps(fake_status(host=h, queues=[q])))
        regs = O.collect([], use_ssh=False)["regs"]
        self.assertEqual({x["host"]: x["queues"][0]["added_t"] for x in regs if x["host"] in ("a", "b")}, {"a": 1_800_000_600, "b": 1_800_000_000})
        (self.d / "m.toml").write_text(f'id = "p1"\nout_dir = "{self.d / "out"}"\n')
        qs, _ = C.reg_queues(load(self.d / "m.toml"), regs[::-1], {}, time.time())
        self.assertEqual([(q["id"], q["host"]) for q in qs], [("p/jobs/q.txt", "a")])

    def _worker_home(self):
        """各主机共用的 worker_home 里放上这份 worker（没有 ssh 的主机在本机跑 worker add / rm），再建一条清单。"""
        from fixtures import copy_worker
        self.home.mkdir(parents=True, exist_ok=True)
        copy_worker(self.home.parent)
        root = self.d / "proj"
        (root / "jobs").mkdir(parents=True)
        (root / "jobs" / "q.txt").write_text("x1|echo 1\n")
        return str(root)

    def test_move_and_remove_from_page(self):
        # #95：页面上搬 = 在目标主机上 worker add（把别的主机上同一条清单的登记删掉）：带 project、stop，不带原主机的 --gpus；
        # 已归还主机上的登记经 worker_home 相同的在用主机代办移除（命令照样 --host 那台，不连它）；每条记一条配置改动。
        # #121：按主机成批（rm 带 items），做成的按项目告诉实验会话一次（records.tell → wake 的 page:）
        from labmon import projects, serve as S
        projects.put_config("p1", 'id = "p1"\n')
        root = self._worker_home()
        self.reg("gone", "q", root=root, jobs="jobs/q.txt", project="p1", stop="term", gpus=[1], added="2026-11-01 09:00:00")
        rq = lambda: {h.name: [json.loads(f.read_text()) for f in (h / "queues").glob("*.json")] for h in self.home.iterdir() if (h / "queues").is_dir()}   # noqa: E731
        msg = S.reg_move("a", [{"host": "gone", "root": root, "jobs": "jobs/q.txt", "project": "p1", "stop": "term"}])
        self.assertIn("已登记", msg)
        regs = rq()
        self.assertEqual(regs.get("gone"), [])                                       # 原主机那份由 worker add 删掉
        self.assertEqual([(r["project"], r["stop"], r.get("gpus")) for r in regs["a"]], [("p1", "term", None)])
        self.assertEqual([(e["kind"], e["hosts"], e["project"]) for e in [e for e in records(cat="config") if e.get("kind") == "config"]], [("config", ["a", "gone"], "p1")])
        w = told()
        self.assertEqual([(x["key"].split(":")[:3], x["projects"]) for x in w], [(["page", "move", "p1"], ["p1"])])
        self.assertIn("把 p1 在 gone 上的 1 条清单登记搬到 a（jobs/q.txt）", w[0]["msg"])
        self.assertIn("labmon worker add a ROOT JOBS --project p1", w[0]["msg"])
        # 在跑的不让移除：按全局快照里这台的 running
        save_json(state_dir() / "snapshot.json", {"hosts": [fake_host("a", status=fake_status(host="a", running=[running_job("x1", "p1", root=root, queue="jobs/q.txt")]))]})
        with self.assertRaises(K.ConfigError) as e:                                    # 一批里有一条在跑：整批拒绝，一条也不移除
            S.reg_rm("a", [{"root": root, "jobs": "jobs/none.txt"}, {"root": root, "jobs": "jobs/q.txt"}], project="p1")
        self.assertIn("x1 正在跑", str(e.exception))
        self.assertEqual((len(rq()["a"]), len(told())), (1, 1))
        save_json(state_dir() / "snapshot.json", {"hosts": []})
        # 已归还主机上的登记：经 a 代办（ssh 只叫到 a，--host 是 gone）
        self.reg("gone", "q", root=root, jobs="jobs/q.txt", project="p1")
        calls, real = [], S.W.ssh
        with mock.patch.object(S.W, "ssh", lambda h, remote, stdin="": (calls.append((h["id"], remote)), real(h, remote, stdin))[1]):
            self.assertIn("移除了 gone 上的 1 条登记", S.reg_rm("gone", [{"root": root, "jobs": "jobs/q.txt"}], project="p1"))
            with self.assertRaises(K.ConfigError):                                       # 主机清单里没有、又没给 worker_home 的：说不出该经哪台
                S.reg_rm("old", [{"root": root, "jobs": "jobs/q.txt"}])
            with self.assertRaises(K.ConfigError) as e:                                # 页面从 regs 带上它的 worker_home；已经没有这条了：报回、不记
                S.reg_rm("old", [{"root": root, "jobs": "jobs/q.txt"}], home=str(self.d / "alice" / "labmon"), project="p1")
            self.assertIn("没登记过", str(e.exception))
        w = told()
        self.assertEqual([x["key"].split(":")[1] for x in w], ["move", "rm"])           # 没移除成的不告诉
        self.assertIn("移除了 p1 在 gone 上的 1 条清单登记（jobs/q.txt）", w[1]["msg"])
        with self.assertRaises(K.ConfigError):
            S.reg_rm("a", [])
        self.assertEqual([h for h, _ in calls], ["a", "a"])
        self.assertTrue(all("--host gone" in r or "--host old" in r for _, r in calls))
        self.assertEqual(rq()["gone"], [])
        # 不认识的主机、worker add 报错（清单不在）：原样带回，不记录
        with self.assertRaises(K.ConfigError) as e:
            S.reg_move("nope", [{"host": "a", "root": root, "jobs": "jobs/q.txt", "project": "p1"}])
        self.assertIn("没有主机 nope", str(e.exception))
        with self.assertRaises(K.ConfigError) as e:
            S.reg_move("b", [{"host": "a", "root": root, "jobs": "jobs/none.txt", "project": "p1"}])
        self.assertIn("没搬到 b：清单不存在", str(e.exception))
        self.assertEqual((len([e for e in records(cat="config") if e.get("kind") == "config"]), len(told())), (2, 2))

    def test_home_peers_in_host_list_and_worker_status(self):
        # 共用 worker 目录（同一块共享盘）的在用主机（#35 A）：a、b 同目录，c 另一块盘，已归还的 gone 不算；
        # /api/hosts 每台给 worker_home 与 home_with，worker status 末尾补一行，普通用户只列他能用的
        from labmon import api as A
        from labmon import workerctl as W
        self.assertEqual((K.home_peers("a"), K.home_peers("c"), K.home_peers("gone")), (["a", "b"], ["c"], []))
        hs = {h["id"]: h for h in A.hosts()["hosts"]}
        self.assertEqual((hs["a"]["home_with"], hs["b"]["home_with"], hs["c"]["home_with"], hs["gone"]["home_with"]), (["b"], ["a"], [], []))
        self.assertEqual(hs["a"]["worker_home"], str(self.d / "alice" / "labmon"))
        with mock.patch.object(W, "run_out", return_value=(0, "worker：运行中 PID 1\n")):
            out = A.worker("status", "a", [])["out"]
            self.assertIn(f"与 b 共用 worker 目录 {self.d / 'alice' / 'labmon'}", out)
            self.assertNotIn("共用", A.worker("status", "a", [], may=lambda h: h == "a")["out"])
            self.assertNotIn("共用", A.worker("status", "c", [])["out"])
        with mock.patch.object(W, "run_out", return_value=(3, "连不上\n")):
            self.assertNotIn("共用", A.worker("status", "a", [])["out"])
        # fit --list（#35 B）：看板给 worker 共用 worker 目录的在用主机（普通用户只给他能用的；这台自己总在）
        with mock.patch.object(W, "run_out", return_value=(0, "")) as ro:
            A.worker("fit", "a", ["/r", "jobs/q.txt"], project="p", lst=True)
            A.worker("fit", "a", ["/r", "jobs/q.txt"], project="p", lst=True, may=lambda h: False)
            A.worker("fit", "a", ["x_s1"], project="p")
        self.assertEqual([(c.kwargs.get("list"), c.kwargs.get("hosts")) for c in ro.call_args_list], [(True, "a,b"), (True, "a"), (None, None)])
        with self.assertRaises(U.Denied):
            S._worker_args("fit", {"args": ["/r", "jobs/q.txt"], "list": True})          # --list 要 project
        with self.assertRaises(U.Denied):
            S._worker_args("status", {"args": [], "list": True, "project": "p"})
        self.assertEqual(S._worker_args("fit", {"args": ["/r", "jobs/q.txt"], "list": True, "project": "p"}), ["/r", "jobs/q.txt"])
        import contextlib
        import io
        from labmon import __main__ as M
        with mock.patch.object(M, "_call", return_value=A.hosts()), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(M.main(["host", "list"]), 0)
        self.assertEqual([x for x in out.getvalue().splitlines() if "共用" in x],
                         [f"  共用 worker 目录 {self.d / 'alice' / 'labmon'}（同一块共享盘，放在这块盘上的文件各台都读得到）：a、b"])

    def test_prev_host_and_home_host(self):
        # 在用主机那项带 pool 与上一台 prev：同一个池里最近归还的自用主机（fleetboot.last_mine，给自己开回来沿用端口的那台，接上卡排第一）；
        # 别的池、没写 platform_job 的不算。代读、代办的那台是同一 worker_home 里照主机清单顺序的第一台在用主机（config.home_host）
        from labmon import fleetboot as FB
        x = self.d / "alice"
        hf = Path(self.env["LABMON_HOSTS"])
        hf.write_text(f'[[hosts]]\nid = "n-2"\ndata_root = "{x}"\nplatform_job = "ME"\nplatform_pool = "P"\nport = 2\n'
                      f'[[hosts]]\nid = "o1"\ndata_root = "{x}"\nplatform_job = "ME"\nplatform_pool = "P"\nport = 1\nreturned = "2026-11-01 10:00"\n'
                      f'[[hosts]]\nid = "o2"\ndata_root = "{x}"\nplatform_job = "ME"\nplatform_pool = "P"\nport = 3\nreturned = "2026-11-05 10:00"\n'
                      f'[[hosts]]\nid = "o3"\ndata_root = "{x}"\nplatform_job = "ME"\nplatform_pool = "Q"\nport = 4\nreturned = "2026-11-09 10:00"\n'
                      f'[[hosts]]\nid = "g"\ndata_root = "{x}"\nport = 5\nreturned = "2026-11-09 11:00"\n')
        self.assertEqual((FB.last_mine("P")["id"], FB.last_mine("P", skip="o2")["id"], FB.last_mine(None)), ("o2", "o1", None))
        self.assertEqual(K.home_host(str(x / "labmon") + "/")["id"], "n-2")
        self.assertIsNone(K.home_host("/别处"))
        regs = {r["host"]: r for r in O.collect([], use_ssh=False)["regs"]}
        self.assertEqual((regs["n-2"]["pool"], regs["n-2"]["prev"]), ("P", "o2"))

    def test_reg_route_local_and_offline(self):
        # POST /reg/…：要登录（project 作用域），本机不在内网时拒绝（同调度卡）
        srv = Server(("127.0.0.1", 0), [])
        login(self)
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            post = lambda act, b: urllib.request.urlopen(post_req(f"{base}/reg/{act}", json.dumps(b).encode()))  # noqa: E731
            with mock.patch.dict(os.environ, {"LABMON_LAN": "off"}), self.assertRaises(urllib.error.HTTPError) as e:
                post("rm", {"host": "a", "project": "p1", "items": [{"root": "/r", "jobs": "q.txt"}]})
            self.assertEqual((e.exception.code, "不在内网" in json.loads(e.exception.read())["error"]), (409, True))
            with self.assertRaises(urllib.error.HTTPError) as e:
                post("nope", {})
            self.assertEqual(e.exception.code, 404)
        finally:
            srv.shutdown()
            srv.server_close()

    def _two(self):
        """a、b 两台在用、同一 worker_home，都有状态（各登记一条）。"""
        for h in ("a", "b"):
            (self.home / h).mkdir(parents=True)
            q = {"root": f"/r/{h}", "jobs": "jobs/q.txt", "gpus": None, "project": "p1", "stop": "boundary", "empty": False, "dur": {}}
            (self.home / h / "status.json").write_text(json.dumps(fake_status(host=h, queues=[q])))
            self.reg(h, "q", root=f"/r/{h}", jobs="jobs/q.txt", project="p1")
        self.assertEqual({x["host"]: len(x["queues"]) for x in O.collect([], use_ssh=False)["regs"] if x["queues"] is not None}, {"a": 1, "b": 1, "c": 0})

    def test_failed_host_with_status_keeps_last_round(self):
        # b 有 status.json（代读的 a 不扫它），这一轮连不上：沿用上一轮、标 stale，不能当成“读到了、没有登记”（Codex 审查 #105）
        self._two()
        real = O.fetch
        O.fetch = lambda h, timeout=60: (None, "ssh 超时") if h["id"] == "b" else real(h, timeout)
        try:
            regs = {x["host"]: x for x in O.collect([], use_ssh=False)["regs"]}
        finally:
            O.fetch = real
        self.assertEqual((regs["b"]["stale"], [q["root"] for q in regs["b"]["queues"]]), (True, ["/r/b"]))
        self.assertFalse(regs["a"]["stale"])

    def test_just_returned_host_kept_when_not_read(self):
        # b 上一轮在用、这一轮归还了，代读的 a 又连不上：b 的登记沿用上一轮、标 stale，状态改成已归还（Codex 审查 #105）
        self._two()
        hf = Path(self.env["LABMON_HOSTS"])
        hf.write_text(hf.read_text().replace(f'id = "b"\ndata_root = "{self.d / "alice"}"\n', f'id = "b"\ndata_root = "{self.d / "alice"}"\nreturned = "2026-11-09 10:00"\n'))
        real = O.fetch
        O.fetch = lambda h, timeout=60: (None, "ssh 超时") if h["id"] == "a" else real(h, timeout)
        try:
            regs = {x["host"]: x for x in O.collect([], use_ssh=False)["regs"]}
        finally:
            O.fetch = real
        b = regs["b"]
        self.assertEqual((b["state"], b["returned"], b["stale"], [q["root"] for q in b["queues"]]), ("returned", K.parse_time("2026-11-09 10:00"), True, ["/r/b"]))
        regs = {x["host"]: x for x in O.collect([], use_ssh=False)["regs"]}          # a 连上了：b 的目录由 a 读回（不再跳过）
        self.assertEqual((regs["b"]["state"], regs["b"]["stale"], [q["root"] for q in regs["b"]["queues"]]), ("returned", False, ["/r/b"]))


class WakeMovedTest(unittest.TestCase):
    def test_wakes_projects_whose_regs_changed(self):
        # #78：全局采集一轮后登记变了的项目（算力池放到某台、搬、登记、撤）当场叫醒它的采集线程；没变的、第一轮都不叫
        class P:
            def __init__(self, pid):
                self.id, self.wake = pid, threading.Event()
        pa, pb = P("pa"), P("pb")
        ov = Overview([pa, pb])
        q = lambda p, j: {"root": "/r", "jobs": j, "project": p}          # noqa: E731
        s1 = {"regs": [{"host": "pool", "state": "pool", "queues": [q("pa", "x.txt")]}, {"host": "h", "state": "active", "queues": [q("pb", "y.txt")]}]}
        self.assertEqual(ov.wake_moved(s1), [])
        self.assertEqual(ov.wake_moved(s1), [])
        s2 = {"regs": [{"host": "pool", "state": "pool", "queues": []}, {"host": "h", "state": "active", "queues": [q("pb", "y.txt"), q("pa", "x.txt")]}]}
        self.assertEqual(ov.wake_moved(s2), ["pa"])
        self.assertTrue(pa.wake.is_set())
        self.assertFalse(pb.wake.is_set())
        s3 = {"regs": [{"host": "pool", "state": "pool", "queues": []}, {"host": "h", "state": "active", "queues": [q("pa", "x.txt")]},
                       {"host": "old", "state": "unlisted", "queues": [q("pb", "y.txt")]}]}
        self.assertEqual(ov.wake_moved(s3), ["pb"])                      # pb 撤掉了（主机清单里没有的那台不算）


class LongTermTest(unittest.TestCase):
    def test_spans_and_hourly_util(self):
        # 采集区间：隔得近的接上，断开超过 10 分钟另起一段；每小时 GPU 利用率按次平均，取各次的吃满程度 busy（#51），
        # 只有探针瞬时值 util 的那次（worker 不在）不记
        t = 1_800_000_000.0 // 3600 * 3600 + 1800
        state, snap = {"spans": [[t - 4000, t - 3000]]}, {"hosts": [{"id": "h"}]}
        C._long_term(state, snap, [{"t": t - 100, "host": "h", "util": [99, 99], "busy": [40, 60]}], {"interval": 120}, t - 100)
        C._long_term(state, snap, [{"t": t - 50, "host": "h", "util": [99, 99]}], {"interval": 120}, t - 50)
        C._long_term(state, snap, [{"t": t, "host": "h", "util": [0, 0], "busy": [100, None]}], {"interval": 120}, t)
        self.assertEqual(snap["spans"], [[t - 4000, t - 3000], [t - 100, t]])
        self.assertEqual(snap["util_hourly"], {"h": [[t - 1800, 75.0]]})


class RelaunchTest(unittest.TestCase):
    def test_relaunch_only_auto_hosts_once(self):
        with tempfile.TemporaryDirectory() as td:
            old = os.environ.get("LABMON_STATE")
            os.environ["LABMON_STATE"] = td
            try:
                hosts = [{"id": "a", "label": "A", "auto": True, "status": {"t": 1}, "worker_up": False},
                         {"id": "b", "label": "B", "auto": False, "status": None},
                         {"id": "c", "label": "C", "auto": True, "stopped": "11-04", "status": None},
                         {"id": "d", "label": "D", "auto": True, "error": "ssh 超时"},
                         {"id": "e", "label": "E", "auto": True, "status": {"t": 1}, "worker_up": True}]
                hosts.append({"id": "f", "label": "F", "auto": True, "status_error": "status.json 解析不了"})   # 连得上、状态读不出：worker 多半还在，不拉
                calls = []
                msgs = O.relaunch({"hosts": hosts}, start=lambda h: calls.append(h) or (0, "队列 2 条\n"))
                O.relaunch({"hosts": hosts}, start=lambda h: calls.append(h) or (0, ""))     # 10 分钟内不再拉
                ev = records(host="a")
            finally:
                os.environ.pop("LABMON_STATE") if old is None else os.environ.__setitem__("LABMON_STATE", old)
            self.assertEqual(calls, ["a"])
            self.assertIn("已重新拉起", msgs[0])
            self.assertTrue(msgs[0].endswith("\n队列 2 条"))                                 # worker 的输出跟在消息后面，进带时间戳的服务日志
            self.assertEqual(ev[0]["detail"], "队列 2 条")

    def test_slow_worker_alive_not_replaced(self):
        # #599：worker 进程活着、只是这一轮慢（状态过了 STALE_S 还没写）——真实 fetch（本机 bash）→ _host_entry → _annotate → relaunch：
        # 进程在 → worker_slow、不调 start、同一次慢只记一条 worker_slow 事件；PID 不在或被别的进程占了（容器重启后）→ 照旧拉起
        import subprocess
        with tempfile.TemporaryDirectory() as td:
            env = {"LABMON_STATE": td, "LABMON_HOSTS": str(Path(td) / "none.toml")}
            old = {k: os.environ.get(k) for k in env}
            os.environ.update(env)
            wk = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)", "labmon_worker.py", "run"])
            gone = subprocess.Popen([sys.executable, "-c", "pass", "labmon_worker.py"])
            gone.wait()
            try:
                wh = Path(td) / "wh"
                hd = wh / "hosts" / "h1"
                hd.mkdir(parents=True)
                now = time.time()
                (hd / "status.json").write_text(json.dumps({"t": now - 400, "pid": wk.pid, "running": [], "external": [], "waiting": []}))
                (hd / "worker.log").write_text("2026-12-04 10:00:00 这一轮用了 290 秒（超过 60 秒）：推演 280 秒\n"
                                               "2026-12-04 10:00:01 清单 /data/other-user/secret/jobs.txt 文件有变动\n")
                h = {"id": "h1", "label": "H1", "worker_home": str(wh), "ssh": None, "port": 22, "worker": "auto"}
                sd = state_dir()

                def entry(pid):
                    (hd / "worker.pid").write_text(str(pid))
                    raw, err = O.fetch(h)
                    self.assertIsNone(err)
                    e = O._host_entry(h, raw, err, False, None, sd, now)
                    O._annotate(e, h, [], {}, {}, now)
                    return e

                calls = []
                start = lambda hid: calls.append(hid) or (0, "")          # noqa: E731
                e = entry(wk.pid)
                self.assertEqual((e["worker_up"], e["worker_alive"], e["worker_slow"]), (False, True, True))
                self.assertEqual(K.relaunch_state(e)["code"], "slow")
                msgs = O.relaunch({"hosts": [e]}, start=start)
                O.relaunch({"hosts": [entry(wk.pid)]}, start=start)             # 同一次慢：不重复记
                self.assertEqual(calls, [])
                self.assertEqual(len(msgs), 1)
                self.assertIn("H1：worker 在但这一轮慢（状态停在", msgs[0])
                evs = [r for r in records(host="h1") if r["kind"] == "worker_slow"]
                self.assertEqual(len(evs), 1)
                self.assertEqual(evs[0]["detail"], "2026-12-04 10:00:00 这一轮用了 290 秒（超过 60 秒）：推演 280 秒")   # 只带耗时那一行，别的日志行（别人的清单路径）不进记录
                for pid in (gone.pid, os.getpid()):                            # 已退出的 PID、被别的进程占用的 PID（命令行不含 labmon_worker）
                    e = entry(pid)
                    self.assertEqual((e["worker_alive"], e["worker_slow"]), (False, False))
                self.assertEqual(K.relaunch_state(e)["code"], "pending")
                msgs = O.relaunch({"hosts": [e]}, start=start)
                self.assertEqual(calls, ["h1"])
                self.assertIn("worker 不在", msgs[0])
                (hd / "worker.pid").unlink()
                e = entry(0)                                                   # 写成 0 的坏 PID 同样算不在
                self.assertFalse(e["worker_alive"])
                e2 = O._host_entry(h, None, "ssh 超时", False, None, sd, now)      # 连不上：不知道，不算慢
                O._annotate(e2, h, [], {}, {}, now)
                self.assertEqual((e2["worker_alive"], e2.get("worker_slow")), (None, False))
            finally:
                wk.kill()
                wk.wait()
                for k, v in old.items():
                    os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)

    def test_relaunch_raw_detail_admin_only(self):
        # #599 审查：拉起记录的 detail 是 worker 原始输出（worker ls 列着同机各项目的清单路径与任务名），主机级、无项目归属，
        # 同机普通用户看得到这条记录：只给正文、不给 detail，按词搜也搜不到它的 detail；管理员原样；worker_slow 的耗时行照给
        with tempfile.TemporaryDirectory() as td:
            old = os.environ.get("LABMON_STATE")
            os.environ["LABMON_STATE"] = td
            try:
                log_events([{"kind": "relaunch", "host": "h", "msg": "H：worker 不在，已重新拉起", "detail": "队列 /data/bob/secret/jobs.txt"},
                            {"kind": "worker_slow", "host": "h", "msg": "H：worker 在但这一轮慢", "detail": "这一轮用了 290 秒：推演 280 秒"}])
                rows = records(host="h")
                usr, adm = U.event_view(U.Ident("alice", "user", frozenset(), "session", "k")), U.event_view(U.Ident("root", "admin", frozenset(), "session", "k"))
                by = {e["kind"]: e for e in rows}
                self.assertNotIn("detail", usr(by["relaunch"]))
                self.assertEqual(adm(by["relaunch"])["detail"], "队列 /data/bob/secret/jobs.txt")
                self.assertEqual(usr(by["worker_slow"])["detail"], "这一轮用了 290 秒：推演 280 秒")
                self.assertEqual(records(host="h", q="secret"), [])
                self.assertEqual(len(records(host="h", q="推演")), 1)
            finally:
                os.environ.pop("LABMON_STATE") if old is None else os.environ.__setitem__("LABMON_STATE", old)

    def test_slow_worker_first_tick_and_member_manage(self):
        # 新容器里刚拉起的 worker 第一轮就慢、还没写出 status.json：进程在也算慢、不再拉；组员服务器卡片的说明跟着 relaunch_state 走（#599）
        with tempfile.TemporaryDirectory() as td:
            old = os.environ.get("LABMON_STATE")
            os.environ["LABMON_STATE"] = td
            try:
                e = {"id": "m", "label": "M", "auto": True, "member_auto": True, "status": None, "worker_alive": True, "error": None, "lan_off": False}
                e["worker_slow"] = O.worker_slow(e)
                self.assertTrue(e["worker_slow"])
                rs = K.relaunch_state(e, member_auto=True)
                self.assertEqual((rs["code"], rs["can_relaunch"], rs["blocked"]), ("slow", False, False))
                self.assertIn("还没写出状态", rs["why"])
                calls = []
                O.relaunch({"hosts": [e]}, start=lambda hid: calls.append(hid) or (0, ""))
                self.assertEqual(calls, [])
                s = {"id": "m", "holder": "bob"}
                ms = K.member_manage_state(s, [], links={"bob": ("bob", None)}, snap_e=e)
                self.assertEqual((ms["state"], ms["blocked"]), ("slow", False))
                self.assertIn("worker 在但这一轮慢", ms["why"])
                for k in ("error", "status_error", "lan_off"):                # 连不上、状态读不出、不在内网：没核实，不算慢
                    self.assertFalse(O.worker_slow({**e, k: "x"}))
                from labmon import api as A, queuectl as QC
                self.assertIn("这一轮慢", QC._kill_down("m", e))                   # 受控终止：说清是慢，不说离线
                self.assertIn("当前离线或 worker 未运行", QC._kill_down("m", {**e, "worker_slow": False}))
                st = {"t": time.time() - 400, "running": [], "external": [], "waiting": [], "queues": []}
                txt = A._worker_status_text("m", {"hosts": [{**e, "status": st}]}, {"p"})
                self.assertTrue(txt.startswith("worker：运行中（状态"), txt)       # 普通用户的 worker status：进程在写运行中，状态时刻看得出旧
            finally:
                os.environ.pop("LABMON_STATE") if old is None else os.environ.__setitem__("LABMON_STATE", old)


class DiskTest(unittest.TestCase):
    """共享盘：一级目录按名字归人；按前后两次扫描插值算近 24 小时增量（含新建、删掉的目录）；快满、暴涨通知，超提醒线只记事件。"""

    def test_owners_growth_and_alerts(self):
        from labmon import disk as DK
        G = 2 ** 30
        with tempfile.TemporaryDirectory() as td:
            env = {"LABMON_STATE": td, "LABMON_HOSTS": str(Path(td) / "none.toml")}
            old = {k: os.environ.get(k) for k in env}
            os.environ.update(env)
            try:
                t0 = 1_800_000_000
                (Path(td) / "overview" / "fleet").mkdir(parents=True)
                save_json(Path(td) / "overview" / "fleet" / "people.json", {"BOB": {}, "ALICE": {}})
                cfg = {"servers": [], "disk": {}}
                u = lambda b, t, **k: {"b": b * G, "n": 3, "m": t, "age": [b * G, 0, 0, 0, 0], "t": t, "s": 5, **k}
                ix = {"root": "/r", "host": "29", "t": t0, "listed": t0, "split": [],
                      "units": {"/r/bob/ckpt": u(100, t0), "/r/alice/a1": u(5, t0), "/r/adg/x": u(10, t0), "/r/.": u(0, t0)}}
                DK.absorb("123\n" + json.dumps(ix), t0)
                self.assertEqual(DK.seen(), 123)
                hosts = lambda free, t: [{"id": "h", "status": {"t": t, "info": {"disk": [{"path": "/r/alice", "free": free, "total": 1000}]}}}]
                v, msgs = DK.update(hosts(200, t0), t0, cfg)
                by = {o["name"]: o for o in v["owners"]}
                self.assertEqual([o["name"] for o in v["owners"]], ["BOB", "adg", "ALICE", "公共"])   # 大小写不同也归到名单里的人
                self.assertEqual((by["BOB"]["person"], by["adg"]["person"], by["BOB"]["d24"]), (True, False, 0))
                self.assertEqual((v["df"]["free"], msgs), (200 * G, []))
                cols = dict(v["colors"])
                self.assertEqual((sorted(cols), len(set(cols.values()))), (["ALICE", "BOB"], 2))   # 只给名单里的人；「公共」与对不上人的目录不占颜色
                t1 = t0 + 3600
                ix2 = {**ix, "t": t1, "listed": t1, "units": {"/r/bob/ckpt": u(150, t1, pb=100 * G, pt=t0), "/r/bob/new": u(20, t1),
                                                            "/r/alice/a1": u(5, t0), "/r/.": u(0, t0)}}
                DK.absorb("124\n" + json.dumps(ix2), t1)
                DK.absorb("124\n", t1)                                            # 没变：服务器不传，什么也不做
                v, msgs = DK.update(hosts(130, t1), t1, cfg)
                by = {o["name"]: o for o in v["owners"]}
                self.assertEqual(round(by["BOB"]["d24"] / G), 70)                  # 原有目录 +50，新建的 +20
                self.assertNotIn("adg", by)                                        # 整个删掉的目录不再单独列在按人表里（#179）
                self.assertEqual(round(v["d24"] / G), 60)                          # 删掉释放的 -10 GiB 仍算进总近 24 小时增量
                self.assertEqual(len(msgs), 1)
                self.assertIn("BOB 共享盘暴涨：近 24 小时 +70 GiB", msgs[0])
                self.assertEqual(DK.update(hosts(130, t1 + 60), t1 + 60, cfg)[1], [])   # 已报过，不重报
                DK.set_limit("ALICE", 1)
                DK.set_owner("alice", "公共")
                v, msgs = DK.update(hosts(20, t1 + 120), t1 + 120, cfg)
                self.assertEqual([o["name"] for o in v["owners"]][:2], ["BOB", "公共"])
                self.assertEqual({k: v["colors"][k] for k in cols}, cols)          # 排名变了颜色不变
                self.assertEqual(len(msgs), 1)
                self.assertIn("只剩 20 GiB", msgs[0])
                DK.set_owner("alice", None)
                v, msgs = DK.update(hosts(20, t1 + 180), t1 + 180, cfg)
                self.assertEqual(msgs, [])                                         # 超过提醒线只记事件，不弹通知
                evs = [e["msg"] for e in records()]
                self.assertTrue(any("提醒线 1 GiB" in m for m in evs), evs)
                hrs = load_rows(Path(td) / "overview" / "fleet" / "disk" / "hours.jsonl")
                self.assertEqual(len(hrs), 2)                                      # 每小时一行
            finally:
                for k, v in old.items():
                    os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)

    def test_gone_only_owner_omitted(self):
        # #179：整个一级目录被删掉、只剩已删除单位时，不再进 v["owners"]，释放空间仍计入总 d24/d7；
        # 仍有现存单位的人删掉部分子目录时，照常留在 v["owners"] 并扣减自己的 d24/d7；未扫的现存目录照常保留 pending。
        from labmon import disk as DK
        G = 2 ** 30
        with tempfile.TemporaryDirectory() as td:
            env = {"LABMON_STATE": td, "LABMON_HOSTS": str(Path(td) / "none.toml")}
            old = {k: os.environ.get(k) for k in env}
            os.environ.update(env)
            try:
                t0 = 1_800_000_000
                (Path(td) / "overview" / "fleet").mkdir(parents=True)
                save_json(Path(td) / "overview" / "fleet" / "people.json", {"BOB": {}})
                cfg = {"servers": [], "disk": {}}
                u = lambda b, t: {"b": b * G, "n": 1, "m": t, "age": [b * G, 0, 0, 0, 0], "t": t, "s": 1}
                hosts = lambda t: [{"id": "h", "status": {"t": t, "info": {"disk": [{"path": "/r/bob", "free": 500, "total": 1000}]}}}]
                ix1 = {"root": "/r", "host": "h", "t": t0, "listed": t0, "split": [],
                       "units": {"/r/bob/keep": u(20, t0), "/r/bob/drop": u(8, t0), "/r/export_gone/a": u(12, t0)}}
                DK.absorb("1\n" + json.dumps(ix1), t0)
                DK.update(hosts(t0), t0, cfg)
                t1 = t0 + 3600
                ix2 = {"root": "/r", "host": "h", "t": t1, "listed": t1, "split": [],
                       "units": {"/r/bob/keep": u(20, t0), "/r/new_dir/wait": {"b": None, "t": None}}}
                DK.absorb("2\n" + json.dumps(ix2), t1)
                v, _ = DK.update(hosts(t1), t1, cfg)
                by = {o["name"]: o for o in v["owners"]}
                self.assertNotIn("export_gone", by)
                self.assertEqual(round(by["BOB"]["d24"] / G), -8)
                self.assertEqual(round(by["BOB"]["d7"] / G), -8)
                self.assertEqual((by["new_dir"]["t0"], by["new_dir"]["pending"]), (None, 1))
                self.assertEqual(round(v["d24"] / G), -20)                         # BOB -8 + export_gone -12
                self.assertEqual(round(v["d7"] / G), -20)
            finally:
                for k, v in old.items():
                    os.environ.pop(k) if v is None else os.environ.__setitem__(k, v)

    def test_project_dirs_growth_and_job_writes(self):
        # #53：worker 把登记了清单的项目根拆开扫（项目根下的一级目录各一个单位）。新拆开的子单位不算新建（不误报暴涨），
        # 已拆开的目录下新建的照常从 0 算（以前 split 里任何目录下新建的都漏掉）；按项目合计增量，涨得快标 burst（disk: 告警）；
        # 任务写入量：开跑前最后一次扫描到跑完那次重扫之差，超过 bigwrite_gb 标 big；告警由 collect._storage 发，disk: 两边都给、bigwrite: 只给会话
        from labmon import disk as DK
        G = 2 ** 30
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"LABMON_STATE": td, "LABMON_HOSTS": str(Path(td) / "hosts.toml")}):
            (Path(td) / "hosts.toml").write_text('[[hosts]]\nid = "h"\ndata_root = "/r/alice"\n')
            (Path(td) / "overview" / "fleet").mkdir(parents=True)
            save_json(Path(td) / "overview" / "fleet" / "people.json", {"ALICE": {}})
            cfg = {"servers": [], "disk": {"burst_gb": 20}}
            t0 = 1_800_000_000
            u = lambda b, t, **k: {"b": b * G, "n": 3, "m": t, "age": [b * G, 0, 0, 0, 0], "t": t, "s": 5, **k}
            pa, pb = "/r/alice/projects/pa", "/r/alice/projects/pb"
            ix = {"root": "/r", "host": "h", "t": t0, "listed": t0, "split": [], "units": {"/r/alice/projects": u(100, t0), "/r/alice/.": u(0, t0)}}
            DK.absorb("1\n" + json.dumps(ix), t0)
            t1 = t0 + 600                                                  # 拆开：项目根与它的父目录进 split，原来那个单位消失
            ix = {**ix, "t": t1, "listed": t1, "split": ["/r/alice/projects", pa],
                  "units": {f"{pa}/cache": u(60, t1), f"{pa}/out": u(40, t1), f"{pa}/.": u(0, t1), pb: u(0, t1), "/r/alice/.": u(0, t0)}}
            DK.absorb("2\n" + json.dumps(ix), t1)
            hosts = lambda t, run=(): [{"id": "h", "status": {"t": t, "info": {"disk": [{"path": "/r/alice", "free": 130, "total": 1000}]},
                                                             "storage": {"projects": {pa: "pa", pb: "pb"}}, "running": list(run)}}]
            v, _ = DK.update(hosts(t1), t1, cfg)
            self.assertEqual(round(v["owners"][0]["d24"] / G), 0)          # 拆出来的不算新建
            p = v["ours"]["projects"]["pa"]
            self.assertEqual((round(p["b"] / G), p["d24"], p["burst"], p["roots"]), (100, 0, False, [pa]))
            s0, e0 = t1 + 100, t1 + 3000                                    # 一个任务在两次扫描之间跑完
            DB.keep_usage("h", [
                {"t": e0, "s": s0, "n": "j1", "p": "pa", "root": pa + "/run", "queue": "q.txt", "st": "done"},
                {"t": e0 - 60, "s": s0 + 60, "n": "j2", "p": "pa", "root": pa + "/run", "queue": "q.txt", "st": "failed"},
            ], keep_s=30 * 86400, t=e0)
            t2 = t1 + 3600                                                  # 跑完那次重扫：cache +7、新建的 new +20
            ix = {**ix, "t": t2, "listed": t2, "units": {f"{pa}/cache": u(67, t2, pb=60 * G, pt=t1), f"{pa}/out": u(40, t2), f"{pa}/.": u(0, t2),
                                                          f"{pa}/new": u(20, t2), pb: u(0, t2), "/r/alice/.": u(0, t0)}}
            DK.absorb("3\n" + json.dumps(ix), t2)
            v, _ = DK.update(hosts(t2, [{"project": "pb", "name": "x", "t0": s0}]), t2, cfg)
            self.assertEqual(round(v["owners"][0]["d24"] / G), 27)         # 已拆开的目录下新建的从 0 算
            p = v["ours"]["projects"]["pa"]
            self.assertEqual((round(p["d24"] / G), p["burst"], p["pending"]), (27, True, 0))
            j1 = next(j for j in p["jobs"] if j["name"] == "j1")
            self.assertEqual((round(j1["b"] / G), [(n, round(b / G)) for n, b in j1["top"]], j1["from"], j1["to"], j1["with"], j1["wait"], j1["big"]),
                             (27, [("new", 20), ("cache", 7)], t1, t2, 1, False, True))   # 同期 j2 也算在内；别的项目在跑的不算
            snap_g = {"disk": v, "hosts": hosts(t2)}
            st = DK.project_storage("pa", snap_g)
            self.assertEqual(sorted(d["name"] for d in st["dirs"]), [".", "cache", "new", "out"])
            self.assertEqual((st["roots"], st["free"], st["bigwrite_gb"]), ([pa], 130 * G, 5))
            self.assertEqual(DK.project_storage("pb", snap_g)["jobs"], [])
            snap = {"alerts": []}
            C._storage({"id": "pa"}, snap, snap_g, e0 + 600)
            al = {a["key"]: a for a in snap["alerts"]}
            self.assertEqual(al["disk:pa"]["to"], "both")
            self.assertIn("共享盘上本项目近 24 小时 +27 GiB（new +20 GiB）", al["disk:pa"]["msg"])
            self.assertIn("$LABMON_CACHE", al["disk:pa"]["msg"])
            self.assertNotIn("$LABMON_CACHE", al["disk:pa"]["page"])
            bw = [a for a in snap["alerts"] if a["key"].startswith("bigwrite:")]
            self.assertEqual([(a["key"], a["to"]) for a in bw], [(f"bigwrite:j2:{e0 - 60}", "agent")])   # 同一对扫描量出来的两个任务合成一条
            self.assertIn("j2、j1 跑的这段时间本项目在共享盘上净增 27 GiB，大头 new +20 GiB：", bw[0]["msg"])
            self.assertEqual(snap["storage"]["d24"], p["d24"])
            snap = {"alerts": []}
            C._storage({"id": "pa"}, snap, snap_g, e0 + 86400)               # 结束一天后不再报 bigwrite
            self.assertFalse(any(a["key"].startswith("bigwrite:") for a in snap["alerts"]))
            v, _ = DK.update(hosts(t2 + 60), t2 + 60, {"servers": [], "disk": {}})
            self.assertFalse(v["ours"]["projects"]["pa"]["burst"])           # 门槛与按人的 burst 同一条：30 GiB 以下不算

    def test_project_writes_split_history_slots_and_scan_sets(self):
        # #53 审查意见（PR #56）：
        # 1. 拆开前整个项目根扫过的旧单位不再扫，不算等重扫（否则拆开后结束的任务一直 wait、bigwrite 漏报）；
        # 2. worker 先把父目录并进 split、去掉父单位，子单位下一份索引才出现时，子单位照样不算新建（不误报暴涨）；
        # 3. 单元申请的用量行（没有 root）不算任务写入；
        # 4. 合不合成一条按实际用到的那组扫描，不按最外侧两个时刻：先后跑的两个任务各报各的
        from labmon import disk as DK
        G = 2 ** 30
        u = lambda b, t, **k: {"b": b * G, "n": 3, "m": t, "age": [b * G, 0, 0, 0, 0], "t": t, "s": 5, **k}
        pa = "/r/alice/projects/pa"
        hosts = lambda t: [{"id": "h", "status": {"t": t, "info": {"disk": [{"path": "/r/alice", "free": 500 * G, "total": 1000 * G}]},
                                                 "storage": {"projects": {pa: "pa"}}, "running": []}}]
        cfg = {"servers": [], "disk": {"burst_gb": 20}}
        use = lambda n, s, e, root=pa + "/run": DB.keep_usage("h", [{"t": e, "s": s, "n": n, "p": "pa", "root": root, "queue": "q.txt" if root else None, "st": "done"}], keep_s=30 * 86400, t=e)

        import shutil

        def board():
            td = tempfile.mkdtemp()
            self.addCleanup(shutil.rmtree, td, True)
            ctx = mock.patch.dict(os.environ, {"LABMON_STATE": td, "LABMON_HOSTS": str(Path(td) / "hosts.toml")})
            ctx.start()
            self.addCleanup(ctx.stop)
            (Path(td) / "hosts.toml").write_text('[[hosts]]\nid = "h"\ndata_root = "/r/alice"\n')
            (Path(td) / "overview" / "fleet").mkdir(parents=True, exist_ok=True)

        t0 = 1_800_000_000
        board()                                                          # 1：项目根原来整个是一个单位、扫过几次，后来拆开
        ix = {"root": "/r", "host": "h", "t": t0, "listed": t0, "split": ["/r/alice/projects"], "units": {pa: u(100, t0), "/r/alice/.": u(0, t0)}}
        DK.absorb("1\n" + json.dumps(ix), t0)
        t1 = t0 + 600
        ix = {**ix, "t": t1, "listed": t1, "split": ["/r/alice/projects", pa], "units": {f"{pa}/out": u(100, t1), "/r/alice/.": u(0, t0)}}
        DK.absorb("2\n" + json.dumps(ix), t1)
        use("j", t1 + 60, t1 + 120, root=pa + "/run")
        use("slot1", t1 + 60, t1 + 120, root=None)                       # 3：单元申请
        t2 = t1 + 600
        ix = {**ix, "t": t2, "listed": t2, "units": {f"{pa}/out": u(110, t2), "/r/alice/.": u(0, t0)}}
        DK.absorb("3\n" + json.dumps(ix), t2)
        v, _ = DK.update(hosts(t2), t2, cfg)
        jobs = {j["name"]: j for j in v["ours"]["projects"]["pa"]["jobs"]}
        self.assertEqual(sorted(jobs), ["j"])
        self.assertEqual((round(jobs["j"]["b"] / G), jobs["j"]["pending"], jobs["j"]["wait"], jobs["j"]["big"]), (10, 0, False, True))

        board()                                                          # 2：拆开分两份索引到看板
        ix = {"root": "/r", "host": "h", "t": t0, "listed": t0, "split": ["/r/alice/projects"], "units": {pa: u(100, t0), "/r/alice/.": u(0, t0)}}
        DK.absorb("1\n" + json.dumps(ix), t0)
        ix = {**ix, "t": t0 + 60, "split": ["/r/alice/projects", pa], "units": {"/r/alice/.": u(0, t0)}}   # Disk.done：父单位去掉、子单位还没列
        DK.absorb("2\n" + json.dumps(ix), t0 + 60)
        ix = {**ix, "t": t1, "listed": t1, "units": {f"{pa}/out": u(100, t1), "/r/alice/.": u(0, t0)}}
        DK.absorb("3\n" + json.dumps(ix), t1)
        v, _ = DK.update(hosts(t1), t1, cfg)
        self.assertEqual(v["ours"]["projects"]["pa"]["d24"], 0)
        ix = {**ix, "t": t2, "listed": t2, "units": {f"{pa}/out": u(100, t2), f"{pa}/new": u(3, t2), "/r/alice/.": u(0, t0)}}
        DK.absorb("4\n" + json.dumps(ix), t2)
        v, _ = DK.update(hosts(t2), t2, cfg)
        self.assertEqual(round(v["ours"]["projects"]["pa"]["d24"] / G), 3)   # 已列过的目录下新建的照常从 0 算

        board()                                                          # 5：开跑前是 0、还在索引里的目录没重扫：等，不当作删掉了
        C0, O = f"{pa}/cache", f"{pa}/out"
        ix = {"root": "/r", "host": "h", "t": t0, "listed": t0, "split": ["/r/alice/projects", pa], "units": {C0: u(0, t0), O: u(100, t0)}}
        DK.absorb("1\n" + json.dumps(ix), t0)
        use("z", t0 + 60, t0 + 120)
        ix = {**ix, "t": t1, "listed": t1, "units": {C0: u(0, t0), O: u(110, t1)}}
        DK.absorb("2\n" + json.dumps(ix), t1)
        v, _ = DK.update(hosts(t1), t1, cfg)
        z = v["ours"]["projects"]["pa"]["jobs"][0]
        self.assertEqual((z["pending"], z["wait"], z["big"]), (1, True, False))

        board()                                                          # 4：A 扫得勤、B 扫得慢；两个任务先后跑，最外侧时刻相同
        T = [t0, t0 + 1000, t0 + 2000, t0 + 3000]
        A, B = f"{pa}/a", f"{pa}/b"
        ix = {"root": "/r", "host": "h", "t": T[0], "listed": T[0], "split": ["/r/alice/projects", pa], "units": {A: u(100, T[0]), B: u(50, T[0])}}
        DK.absorb("1\n" + json.dumps(ix), T[0])
        for i, (a, ub) in enumerate([(u(110, T[1]), u(50, T[0])), (u(130, T[2]), u(50, T[0])), (u(130, T[3]), u(55, T[3]))], 1):
            ix = {**ix, "t": T[i], "listed": T[i], "units": {A: a, B: ub}}
            DK.absorb(f"{i + 1}\n" + json.dumps(ix), T[i])
        use("k1", T[0] + 100, T[1] - 100)
        use("k2", T[1] + 100, T[2] - 100)
        v, _ = DK.update(hosts(T[3]), T[3], cfg)
        js = {j["name"]: j for j in v["ours"]["projects"]["pa"]["jobs"]}
        self.assertEqual((round(js["k1"]["b"] / G), round(js["k2"]["b"] / G)), (15, 25))
        snap = {"alerts": []}
        C._storage({"id": "pa"}, snap, {"disk": v, "hosts": hosts(T[3])}, T[3])
        bw = sorted(a["key"] for a in snap["alerts"] if a["key"].startswith("bigwrite:"))
        self.assertEqual(bw, [f"bigwrite:k1:{T[1] - 100}", f"bigwrite:k2:{T[2] - 100}"])

    def test_rows_cache_sees_second_write_within_same_mtime(self):
        # #31：scans.jsonl 同一个修改时刻里续写一行也要读到（以前只比 st_mtime，漏读到下次写）；换了状态目录不拿另一个目录的缓存
        from labmon import disk as DK
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"LABMON_STATE": td}):
            f = DK._f("scans.jsonl")
            f.parent.mkdir(parents=True)
            f.write_text(json.dumps({"u": "a"}) + "\n")
            self.assertEqual([r["u"] for r in DK._rows("scans.jsonl")], ["a"])
            ns = f.stat().st_mtime_ns
            with open(f, "a") as fh:
                fh.write(json.dumps({"u": "b"}) + "\n")
            os.utime(f, ns=(ns, ns))
            self.assertEqual([r["u"] for r in DK._rows("scans.jsonl")], ["a", "b"])
            with tempfile.TemporaryDirectory() as td2, mock.patch.dict(os.environ, {"LABMON_STATE": td2}):
                self.assertEqual(list(DK._rows("scans.jsonl")), [])


class LinkStepTest(unittest.TestCase):
    """掉线判定的边界：连不上要连续至少 2 次、且从第一次起持续 DOWN_S 秒才算；判过一次不再判；连上了才算恢复、清计数。"""

    def test_boundaries(self):
        hs, t = {}, 1_800_000_000
        self.assertIsNone(link_step(hs, False, t))                          # 第一次：记起点
        self.assertEqual((hs["fails"], hs["since"]), (1, t))
        self.assertIsNone(link_step(hs, False, t + DOWN_S - 1))           # 差 1 秒：还不算
        self.assertEqual(link_step(hs, False, t + DOWN_S), "down")        # 刚够：掉线（之后由调用方写 hs["down"]）
        hs["down"] = "连不上"
        self.assertIsNone(link_step(hs, False, t + DOWN_S + 100))         # 已判过：不再报
        self.assertEqual(hs["fails"], 4)
        self.assertEqual(link_step(hs, True, t + 3600), "up")               # 连上：恢复，计数清零，since 留着给调用方算离线多久
        self.assertEqual((hs["fails"], hs["down"], hs["since"]), (0, None, t))
        self.assertIsNone(link_step(hs, True, t + 3700))                    # 一直连着：没事
        self.assertIsNone(link_step(hs, False, t + 4000))                   # 抖一下
        self.assertIsNone(link_step(hs, True, t + 4060))                    # 没判掉线就恢复：不报恢复
        self.assertEqual((hs["fails"], hs["since"]), (0, t + 4000))
        hs = {"fails": 0, "down": None}
        link_step(hs, False, t)
        self.assertEqual(link_step(hs, False, t + 10 * DOWN_S), "down")   # 第 2 次离第 1 次够久：第 2 次就算
        self.assertIsNone(link_step({"fails": 0, "down": None}, False, t + 10 * DOWN_S))   # 只 1 次：再久也不算


class HealthTest(unittest.TestCase):
    """连不上持续约 3 分钟才算掉线，按租期与平台能否打开给原因；恢复、换容器、租期将到都记事件。"""

    def run_health(self, td, err, t, started=None, platform=True):
        os.environ["LABMON_STATE"] = td
        e = {"id": "a", "label": "A", "error": err,
             "status": None if err else {"info": {"started": started}}}
        cfg = {"a": {"lease_days": 7, "platform": "http://p/"}}
        msgs = O.health([e], cfg, t, probe=lambda url: platform)
        return e, msgs

    def test_down_reason_and_recover(self):
        old = os.environ.get("LABMON_STATE")
        try:
            with tempfile.TemporaryDirectory() as td:
                t0 = 1_800_000_000
                save_json(Path(td) / "overview" / "health.json", {"a": {"fails": 0, "down": None, "warned": [], "disk_low": False, "disk_soon": False}})
                self.run_health(td, None, t0, started=t0 - 86400)
                self.assertEqual(set(json.loads((Path(td) / "overview" / "health.json").read_text())["a"]), {"fails", "down", "warned", "started", "miss", "lease_end", "active_projects"})   # 旧告警的键不再写回
                e, m = self.run_health(td, "ssh 超时", t0 + 60)
                self.assertEqual((e["health"]["state"], m), ("suspect", []))          # 抖一下不报
                e, m = self.run_health(td, "ssh 超时", t0 + 120)
                self.assertEqual(m, [])
                e, m = self.run_health(td, "ssh 超时", t0 + 240)
                self.assertEqual(e["health"]["state"], "down")
                self.assertIn("作业可能已停", m[0])
                self.assertEqual(self.run_health(td, "ssh 超时", t0 + 300)[1], [])     # 掉线只报一次
                e, m = self.run_health(td, None, t0 + 3600, started=t0 + 3000)
                self.assertIn("恢复连接", m[0])
                evs = list(reversed(records()))
                self.assertEqual([x["kind"] for x in evs], ["host_down", "host_up", "container_new"])
                self.assertEqual(evs[-1]["started"], t0 + 3000)                        # 新容器的启动时刻随事件记下，项目页的里程碑取它
                self.assertEqual(e["lease_end"], t0 + 3000 + 7 * 86400)                # 新容器起算新租期
        finally:
            os.environ.pop("LABMON_STATE") if old is None else os.environ.__setitem__("LABMON_STATE", old)

    def test_bad_status_not_down(self):
        # 连得上、status.json 读不出（status_error）：不进掉线判定，连不上的计数也清零
        old = os.environ.get("LABMON_STATE")
        try:
            with tempfile.TemporaryDirectory() as td:
                t0 = 1_800_000_000
                self.run_health(td, "ssh 超时", t0)
                os.environ["LABMON_STATE"] = td
                e = {"id": "a", "label": "A", "error": None, "status_error": "status.json 解析不了", "status": None}
                for k in range(3):
                    msgs = O.health([e], {"a": {}}, t0 + 100 + k * 100, probe=lambda url: True)
                self.assertEqual((e["health"]["state"], msgs), ("ok", []))
        finally:
            os.environ.pop("LABMON_STATE") if old is None else os.environ.__setitem__("LABMON_STATE", old)

    def test_lease_warnings_and_platform_down(self):
        old = os.environ.get("LABMON_STATE")
        try:
            with tempfile.TemporaryDirectory() as td:
                s0 = 1_800_000_000
                end = s0 + 7 * 86400
                self.assertEqual(self.run_health(td, None, end - 30 * 3600, started=s0)[1], [])
                m = self.run_health(td, None, end - 20 * 3600, started=s0)[1]
                self.assertEqual(len(m), 1)
                self.assertIn("租期将到：剩 20 小时", m[0])
                self.assertEqual(self.run_health(td, None, end - 19 * 3600, started=s0)[1], [])   # 同一档不重复
                self.assertEqual(len(self.run_health(td, None, end - 5 * 3600, started=s0)[1]), 1)
                for k in range(3):                                          # 平台也打不开
                    _, m = self.run_health(td, "ssh 超时", end - 4 * 3600 + k * 100, platform=False)
                self.assertIn("平台网页也打不开", m[0])
            with tempfile.TemporaryDirectory() as td:
                self.run_health(td, None, s0, started=s0)
                for k in range(3):                                          # 到期后掉线：归为到期
                    _, m = self.run_health(td, "ssh 超时", end + k * 100)
                self.assertIn("租期已到", m[0])
        finally:
            os.environ.pop("LABMON_STATE") if old is None else os.environ.__setitem__("LABMON_STATE", old)


class WaitTest(unittest.TestCase):
    def test_alerts_and_stale(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "m.toml").write_text(f'out_dir = "{d}"\n')
            cfg = load(d / "m.toml")
            sf = d / "wait_state.json"
            wait = lambda: wait_check(cfg, d, sf, d / "overview.json")     # 不读真的全局快照（借到卡等全局消息）
            self.assertIn("collector_stale", wait())                        # 还没有快照
            snap = {"generated": time.time(), "alerts": [{"key": "gpu_idle:x", "msg": "GPU 闲"}]}
            save_json(d / "snapshot.json", snap)
            self.assertEqual(wait(), {"gpu_idle:x": "GPU 闲"})
            self.assertEqual(wait(), {})                                   # 同一条不重复报
            snap["generated"] -= 3600
            save_json(d / "snapshot.json", snap)
            self.assertEqual(list(wait()), [])                             # 报过的 collector_stale 消失后 6 小时内再出现：不再叫醒（#88）
            st = json.loads(sf.read_text())
            st["reported"].remove("collector_stale")                      # 又消失过一次、最后一次在场是 6 小时前
            sf.write_text(json.dumps(dict(st, last=dict(st["last"], collector_stale=st["last"]["collector_stale"] - W.REWAKE_S))))
            self.assertEqual(list(wait()), ["collector_stale"])            # 过了 6 小时再出现照报

    def test_user_only_and_rewake(self):
        """#88/#715：只给用户的告警（常驻主机 host_down:）不叫醒会话；报过的消失后 REWAKE_S 内再出现不叫醒、过了再报；
        failed: 每次出现都报（删了 .failed 重跑又失败）。"""
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "m.toml").write_text(f'out_dir = "{d}"\n')
            cfg = load(d / "m.toml")
            sf = d / "wait_state.json"

            def wait(*alerts):
                save_json(d / "snapshot.json", {"generated": time.time(), "alerts": [{"key": k, "to": to, "msg": k} for k, to in alerts]})
                return sorted(wait_check(cfg, d, sf, d / "overview.json"))
            self.assertEqual(wait(("host_down:a", "user"), ("disk:x", "both"), ("no_work", "agent"), ("failed:j", "agent")),
                             ["disk:x", "failed:j", "no_work"])
            self.assertEqual(wait(("host_down:a", "user"), ("no_work", "agent")), [])               # disk、failed 消失；no_work 还在
            self.assertEqual(wait(("disk:x", "both"), ("no_work", "agent"), ("failed:j", "agent")), ["failed:j"])   # disk 6 小时内回来：不报
            st = json.loads(sf.read_text())
            self.assertNotIn("host_down:a", st["reported"])
            old = {k: v - W.REWAKE_S - 1 for k, v in st["last"].items()}
            sf.write_text(json.dumps(dict(st, reported=[], last=old)))
            self.assertEqual(wait(("disk:x", "both"), ("no_work", "agent")), ["disk:x", "no_work"])    # 过了 REWAKE_S：照报

    def test_stale_limit(self):
        """collector_stale 的门槛 max(3×interval, stale_min) + 1 分钟（config.stale_limit；项目页标红、配置抽屉的说法同一个，#141）。"""
        self.assertEqual((stale_limit(120, 5), stale_limit(120, 10), stale_limit(60, 1)), (420, 660, 240))
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "m.toml").write_text(f'out_dir = "{d}"\ninterval = 120\n[alerts]\nstale_min = 5\n')
            cfg = load(d / "m.toml")
            sf = d / "wait_state.json"
            for ago, want in ((6 * 60, []), (8 * 60, ["collector_stale"])):   # 过了 stale_min、没到 3 次采集 + 1 分钟的不报
                save_json(d / "snapshot.json", {"generated": time.time() - ago, "alerts": []})
                self.assertEqual(list(wait_check(cfg, d, sf, d / "overview.json")), want, ago)


if __name__ == "__main__":
    unittest.main()


class StateFilesTest(unittest.TestCase):
    """本机状态目录里的 JSONL：坏行、原子写、给 worker 的文件只在真写成时记已发。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.old = os.environ.get("LABMON_STATE")
        os.environ["LABMON_STATE"] = self.tmp.name

    def tearDown(self):
        os.environ.pop("LABMON_STATE") if self.old is None else os.environ.__setitem__("LABMON_STATE", self.old)
        self.tmp.cleanup()

    def test_keep_log_skips_broken_line(self):
        # 旧版 hostlog/*.jsonl 含 3001 行加半截坏行：首次 _keep_log 自动无损迁移到 SQLite 时丢弃坏行，不抛异常，并归档旧文件为 .migrated
        sd = state_dir()
        f = sd / "hostlog" / "h.jsonl"
        f.parent.mkdir(parents=True)
        t = time.time()
        f.write_text("".join(json.dumps({"t": t - i, "kind": "wait", "msg": "x"}) + "\n" for i in range(3001)) + '{"t": 1, "kind": "wa')
        O._keep_log(sd, "h", [{"t": t, "kind": "override", "msg": "new"}, {"t": t - 40 * 86400, "kind": "override", "msg": "old"}], t)
        rows = [ev for _, hstem, ev in DB.iter_records_merged(host="h", include_hostlog=True) if hstem is not None]
        self.assertEqual((len(rows), rows[0]["msg"]), (3002, "new"))
        self.assertFalse(f.exists())
        self.assertTrue(Path(str(f) + ".migrated").is_file())

    def test_put_only_counted_when_written(self):
        # worker 目录还没建（没 start 过）时 sched.json 写不进去：不记成已发，目录出现后那一轮补写；之后内容不变不再写
        O._SENT.clear()
        wh = Path(self.tmp.name) / "wh"
        h = {"id": "h1", "worker_home": str(wh), "ssh": None, "port": 22, "put": {"sched.json": {"weight": {"a1": 2}}, "eta.json": {"t": 1, "jobs": {}}}}
        raw, err = O.fetch(h)
        self.assertEqual((err, dict(O._SENT)), (None, {}))
        (wh / "hosts" / "h1").mkdir(parents=True)
        raw, err = O.fetch(h)
        self.assertEqual(json.loads((wh / "hosts" / "h1" / "sched.json").read_text()), {"weight": {"a1": 2}})
        self.assertEqual(O._SENT, {("h1", "sched.json"): {"weight": {"a1": 2}}, ("h1", "eta.json"): {"jobs": {}}})
        self.assertEqual(len(raw.split(O.SEP + "\n")), 9)                        # 回显的那一段已经摘掉，collect 照旧按段解析（第 8 段是登记，只有 h["regs"] 的那台有内容；第 9 段是服务租约，#163）
        (wh / "hosts" / "h1" / "sched.json").unlink()
        O.fetch(h)
        self.assertFalse((wh / "hosts" / "h1" / "sched.json").exists())
        h["put"]["eta.json"] = {"t": 2, "jobs": {}}                            # 只有写的时刻变了：不算变
        O.fetch(h)
        self.assertEqual(json.loads((wh / "hosts" / "h1" / "eta.json").read_text()), {"t": 1, "jobs": {}})
        h["put"]["eta.json"] = {"t": 3, "jobs": {"a1|x": 60}}                 # 预计结束变了：写，并记新内容
        O.fetch(h)
        self.assertEqual(json.loads((wh / "hosts" / "h1" / "eta.json").read_text()), {"t": 3, "jobs": {"a1|x": 60}})
        self.assertEqual(O._SENT[("h1", "eta.json")], {"jobs": {"a1|x": 60}})
        self.assertIsNone(O.fetch({**h, "id": "h2"})[1])                      # 另一台（目录没有）：不记已发，也不影响 h1 的
        self.assertNotIn(("h2", "eta.json"), O._SENT)
        self.assertEqual(O._SENT[("h1", "eta.json")], {"jobs": {"a1|x": 60}})

    def test_to_worker_eta_prog(self):
        # #149：eta.json 的 prog 只放真正按日志进度外推的任务（近期速度、进度、进度（停了一阵）），估时回声与兜底不进 prog；jobs 照旧全给
        projects = [{"id": "p", "running": [
            {"id": "j_recent", "eta_ts": 1200, "eta_source": "近期速度"},
            {"id": "j_prog", "eta_ts": 1260, "eta_source": "进度"},
            {"id": "j_stall", "eta_ts": 1320, "eta_source": "进度（停了一阵）"},
            {"id": "j_est", "eta_ts": 1380, "eta_source": "清单估时"},
            {"id": "j_first", "eta_ts": 1440, "eta_source": "估时（进度刚开始）"},
            {"id": "j_multi", "eta_ts": 1500, "eta_source": "估时（多段任务，进度只算当前这段）"},
            {"id": "j_over", "eta_ts": 1560, "eta_source": "已超估时"},
            {"id": "j_none", "eta_ts": None, "eta_source": "无估时"},
        ]}]
        _, put_fn = O._to_worker(projects, 1000.0, {})
        eta = put_fn({"id": "h1"})["eta.json"]
        self.assertEqual(set(eta["jobs"]), {"p|j_recent", "p|j_prog", "p|j_stall", "p|j_est", "p|j_first", "p|j_multi", "p|j_over"})
        self.assertEqual(eta["prog"], ["p|j_prog", "p|j_recent", "p|j_stall"])

    def test_occupancy_since_skip_and_lanes(self):
        # 只取 since 之后结束的；skip 的项目不给（项目页只看同机别的项目占卡，默认不含纯 CPU）；车道名按项目看板登记的 (主机, 目录, 清单) 对上；
        # 非占位纯 CPU 任务（已跑、在跑、推演排队）在总览保留 g=[]，占位任务跳过（#207）
        DB.keep_usage("h", [
            {"t": 200, "s": 100, "n": "early", "p": "a", "g": ["G0"], "gi": [0], "st": "done", "root": "/r", "queue": "q.txt"},
            {"t": 400, "s": 300, "n": "mine", "p": "a", "g": ["G0"], "gi": [0], "st": "failed", "root": "/r", "queue": "q.txt"},
            {"t": 500, "s": 450, "n": "theirs", "p": "b", "g": ["G0"], "gi": [0], "st": "stop", "root": "/o", "queue": "q.txt"},
            {"t": 600, "s": 550, "n": "cpu", "p": "b", "g": [], "gi": [], "st": "done", "root": "/o", "queue": "q.txt"},
            {"t": 610, "s": 560, "n": "hold_done", "p": "b", "g": [], "gi": [], "st": "done"},
        ], keep_s=None, t=700)
        hosts = [{"id": "h", "status": {"info": {"gpus": [{"i": 0, "uuid": "G0"}]},
                                        "plan": {"lanes": [{"root": "/r", "queue": "q.txt", "project": "a", "jobs": [
                                                            {"name": "a2", "t0": 700, "t1": 800, "gpus": [0]},
                                                            {"name": "cpu_run", "t0": 680, "t1": 740, "gpus": [], "run": True},
                                                            {"name": "cpu_plan", "t0": 740, "t1": 820, "gpus": [], "after": [["a", "cpu_run"]]}]},
                                                           {"root": "/o", "queue": "q.txt", "project": "b", "jobs": [
                                                            {"name": "b2", "t0": 700, "t1": 900, "gpus": [0], "after": [["a", "a2"]]},
                                                            {"name": "hold", "t0": 700, "t1": None, "gpus": []},
                                                            {"name": "hold_wait", "t0": 700, "t1": 760, "gpus": []}]}]}}}]
        projects = [{"id": "a", "lanes": [{"host": "h", "root": "/r", "queue": "q.txt", "label": "车道 1 训练"}]},
                    {"id": "b", "lanes": [{"host": "h", "root": "/o", "queue": "q.txt", "label": "车道 2"}]}]
        occ = O.occupancy(hosts, projects, 250)
        self.assertEqual([(r["n"], r["lane"], r["g"], r["st"], r.get("after")) for r in occ["h"]],
                         [("mine", "车道 1 训练", [0], "failed", None), ("theirs", "车道 2", [0], "stop", None),
                          ("cpu", "车道 2", [], "done", None), ("a2", "车道 1 训练", [0], "plan", None),
                          ("cpu_run", "车道 1 训练", [], "run", None), ("cpu_plan", "车道 1 训练", [], "plan", [["a", "cpu_run"]]),
                          ("b2", "车道 2", [0], "plan", [["a", "a2"]])])
        self.assertEqual([r["n"] for r in O.occupancy(hosts, projects, 250, skip="a")["h"]], ["theirs", "b2"])
        self.assertEqual([r["n"] for r in O.occupancy(hosts, projects, 250, skip="a", cpu=True)["h"]], ["theirs", "cpu", "b2"])
        self.assertEqual(O.occupancy(hosts, [], 1000)["h"], [{"p": "a", "n": "a2", "lane": None, "t0": 700, "t1": 800, "g": [0], "st": "plan"},
                                                             {"p": "a", "n": "cpu_run", "lane": None, "t0": 680, "t1": 740, "g": [], "st": "run"},
                                                             {"p": "a", "n": "cpu_plan", "lane": None, "t0": 740, "t1": 820, "g": [], "st": "plan", "after": [["a", "cpu_run"]]},
                                                             {"p": "b", "n": "b2", "lane": None, "t0": 700, "t1": 900, "g": [0], "st": "plan", "after": [["a", "a2"]]}])

    def test_occupancy_after_new_container(self):
        # 换容器后 GPU 的 uuid 全变：历史占用条按记录时的卡序号 gi 画，uuid 还对得上的仍按此刻的序号
        DB.keep_usage("h", [
            {"t": 200, "s": 100, "n": "old", "p": "a", "g": ["GPU-old"], "gi": [1], "st": "done"},
            {"t": 300, "s": 250, "n": "cur", "p": "a", "g": ["GPU-new"], "gi": [0], "st": "done"},
            {"t": 400, "s": 350, "n": "legacy", "p": "a", "g": ["GPU-gone"], "st": "done"},   # 11-07 前的记录没有 gi：画不了
        ], keep_s=None, t=500)
        occ = O.occupancy([{"id": "h", "status": {"info": {"gpus": [{"i": 3, "uuid": "GPU-new"}]}}}], [], 0)
        self.assertEqual([(r["n"], r["g"]) for r in occ["h"]], [("old", [1]), ("cur", [3])])

    def test_occupancy_prefers_live_running_and_fallbacks(self):
        # #305：occupancy 优先从实时 status.running 生成在跑条目，避免 plan 滞后或无估时（t1=None）丢弃；同任务与 plan 去重，保留 skip/cpu/hold 过滤
        hosts = [{
            "id": "h",
            "status": {
                "t": 1000,
                "info": {"gpus": [{"i": 0, "uuid": "G0"}, {"i": 1, "uuid": "G1"}]},
                "running": [
                    # 1. plan 尚未更新的新开跑 GPU 任务（按 est_min 算 t1）
                    {"project": "a", "root": "/r", "queue": "q.txt", "name": "fresh_est", "gpus": ["G0"], "t0": 950, "est_min": 10},
                    # 2. 无估时在跑任务（plan 里 t1=None），兜底 max(status.t, t0+60)
                    {"project": "a", "root": "/r", "queue": "q.txt", "name": "no_est_old", "gpus": ["G1"], "t0": 800},
                    # 3. 刚起跑无估时任务（t0+60 > status.t），兜底 t0+60；且兼容整数卡号
                    {"project": "b", "root": "/o", "queue": "q.txt", "name": "no_est_new", "gpus": [1], "t0": 990},
                    # 4. 与 plan 同时存在的在跑任务：复用 plan.t1 且只输出 1 条
                    {"project": "a", "root": "/r", "queue": "q.txt", "name": "both_run", "gpus": ["G0"], "t0": 900, "eta": 1200},
                    # 5. 纯 CPU 实时在跑任务（测试 prog.eta_ts 优先于 eta，以及 include_cpu 与 skip）
                    {"project": "b", "root": "/o", "queue": "q.txt", "name": "live_cpu", "gpus": [], "t0": 960, "prog": {"eta_ts": 1250}, "eta": 1100},
                    # 6. 超估时在跑任务（t0 + est_min*60 < status.t）：兜底 t1 >= now
                    {"project": "b", "root": "/o", "queue": "q.txt", "name": "overrun_est", "gpus": ["G0"], "t0": 600, "est_min": 2},
                    # 7. 占位任务不展示
                    {"project": "b", "root": "/o", "queue": "q.txt", "name": "hold_live", "gpus": ["G0"], "t0": 900, "hold": True},
                ],
                "plan": {
                    "lanes": [
                        {"root": "/r", "queue": "q.txt", "project": "a", "jobs": [
                            {"name": "both_run", "t0": 900, "t1": 1500, "gpus": [0], "run": True},
                            {"name": "no_est_old", "t0": 800, "t1": None, "gpus": [1], "run": True},
                            # plan 尚未重算仍把 fresh_est 标为排队：应被去重不重复绘制
                            {"name": "fresh_est", "t0": 950, "t1": 1550, "gpus": [0]},
                            # plan 里残留的旧在跑任务（已不在 live running 中）：不输出
                            {"name": "stale_plan_run", "t0": 700, "t1": 1100, "gpus": [0], "run": True},
                            # 正常排队条目保留
                            {"name": "queued_next", "t0": 1500, "t1": 1800, "gpus": [0], "after": [["a", "both_run"]]},
                        ]},
                        {"root": "/o", "queue": "q.txt", "project": "b", "jobs": [
                            {"name": "b_queued", "t0": 1100, "t1": 1300, "gpus": [1]},
                        ]},
                    ]
                },
            },
        }]
        projects = [
            {"id": "a", "lanes": [{"host": "h", "root": "/r", "queue": "q.txt", "label": "车道 A"}]},
            {"id": "b", "lanes": [{"host": "h", "root": "/o", "queue": "q.txt", "label": "车道 B"}]},
        ]
        occ = O.occupancy(hosts, projects, 0)["h"]
        self.assertEqual(
            [(r["p"], r["n"], r["lane"], r["t0"], r["t1"], r["g"], r["st"]) for r in occ],
            [
                ("a", "fresh_est", "车道 A", 950, 1550, [0], "run"),
                ("a", "no_est_old", "车道 A", 800, 1000, [1], "run"),
                ("b", "no_est_new", "车道 B", 990, 1050, [1], "run"),
                ("a", "both_run", "车道 A", 900, 1500, [0], "run"),
                ("b", "live_cpu", "车道 B", 960, 1250, [], "run"),
                ("b", "overrun_est", "车道 B", 600, 1000, [0], "run"),
                ("a", "queued_next", "车道 A", 1500, 1800, [0], "plan"),
                ("b", "b_queued", "车道 B", 1100, 1300, [1], "plan"),
            ],
        )
        # skip="a" 默认不带纯 CPU；传 cpu=True 时带上纯 CPU，且均过滤掉 a 与占位任务
        self.assertEqual([r["n"] for r in O.occupancy(hosts, projects, 0, skip="a")["h"]], ["no_est_new", "overrun_est", "b_queued"])
        self.assertEqual([r["n"] for r in O.occupancy(hosts, projects, 0, skip="a", cpu=True)["h"]], ["no_est_new", "live_cpu", "overrun_est", "b_queued"])
        # running 为显式空列表 []（最后一个任务刚结束而 plan 尚未重算）时，过滤 plan 残留的 run: True 僵尸条，仅保留排队条目
        empty_run_hosts = [{
            "id": "h",
            "status": {
                "t": 1000,
                "info": {"gpus": [{"i": 0, "uuid": "G0"}]},
                "running": [],
                "plan": {"lanes": [{"root": "/r", "queue": "q.txt", "project": "a", "jobs": [
                    {"name": "zombie_run", "t0": 800, "t1": 1200, "gpus": [0], "run": True},
                    {"name": "still_queued", "t0": 1200, "t1": 1500, "gpus": [0]},
                ]}]},
            },
        }]
        self.assertEqual(
            [(r["n"], r["st"]) for r in O.occupancy(empty_run_hosts, projects, 0)["h"]],
            [("still_queued", "plan")],
        )

    def test_proj_events_includes_other_cpu_and_excludes_other_member_auto(self):
        # #244：项目页 events.json 的 occ 包含同机其他项目纯 CPU 任务（与 GPU 任务对称），并排除他人 member_auto 主机的实时占用
        now = time.time()
        DB.keep_usage("h", [{"t": now - 100, "s": now - 300, "n": "cpu_done", "p": "b", "g": [], "st": "done"}], keep_s=None, t=now)
        save_json(state_dir() / "snapshot.json", {
            "hosts": [
                {"id": "h", "status": {
                    "info": {"gpus": [{"i": 0, "uuid": "G0"}]},
                    "plan": {"lanes": [
                        {"root": "/r", "queue": "q.txt", "project": "a", "jobs": [{"name": "a_gpu", "t0": now - 60, "t1": now + 60, "gpus": [0], "run": True}]},
                        {"root": "/o", "queue": "q.txt", "project": "b", "jobs": [
                            {"name": "b_cpu_run", "t0": now - 50, "t1": now + 50, "gpus": [], "run": True},
                            {"name": "b_gpu_plan", "t0": now + 60, "t1": now + 180, "gpus": [0]},
                            {"name": "hold_b", "t0": now, "t1": now + 30, "gpus": []},
                        ]},
                    ]},
                }},
                {"id": "srv-alice", "member_auto": True, "member_account": "alice", "status": {
                    "info": {"gpus": [{"i": 0, "uuid": "GA"}]},
                    "plan": {"lanes": [{"root": "/a", "queue": "q.txt", "project": "p-alice", "jobs": [
                        {"name": "alice_priv", "t0": now - 20, "t1": now + 80, "gpus": [0], "run": True}
                    ]}]},
                }},
            ],
            "projects": [{"id": "b", "lanes": [{"host": "h", "root": "/o", "queue": "q.txt", "label": "车道 1"}]}],
            "colors": {"a": "#7F77DD", "b": "#D85A30"},
        })

        class FakeProj:
            id = "a"

            def snapshot(self):
                return {"hosts": [{"id": "h"}, {"id": "srv-alice", "returned": now - 3600}]}

        ev = S.proj_events(FakeProj())
        self.assertEqual([(r["n"], r["g"], r["st"]) for r in ev["occ"]["h"]],
                         [("cpu_done", [], "done"), ("b_cpu_run", [], "run"), ("b_gpu_plan", [0], "plan")])
        self.assertNotIn("srv-alice", ev["occ"])

    def test_write_page_escapes_all_lt(self):
        # 数据里同时有 <!-- 与 <script：浏览器会把 <!-- 之后的 </script> 当注释里的，脚本整段失效；< 一律转义
        f = Path(self.tmp.name) / "x.html"
        C.write_page("overview.html", {"generated": 1, "hosts": [], "notices": [], "projects": [], "colors": {}, "msg": "<!-- <script> </script>"}, f)
        html = f.read_text()
        self.assertIn('"msg": "\\u003c!-- \\u003cscript> \\u003c/script>"', html)
        self.assertEqual(html.count("<!--"), (ROOT / "labmon" / "overview.html").read_text().count("<!--"))


class CollectorTest(unittest.TestCase):
    def test_fresh_waits_for_round_started_after_request(self):
        # 一轮进行中发起 fresh 的立即采集：进行中的那轮读的是改之前的，要等请求之后才开始的那一轮
        from labmon.serve import _Collector
        seq = []

        class Slow(_Collector):
            interval = 100

            def once(self):
                seq.append(time.time())
                time.sleep(0.3)
        c = Slow()
        threading.Thread(target=c.loop, daemon=True).start()
        time.sleep(0.1)
        t0 = time.time()
        self.assertEqual(c.collect_now(fresh=True, timeout=5), "done")
        self.assertEqual((c.runs, [s > t0 for s in seq]), (2, [False, True]))
        c.last_end = time.time()
        self.assertEqual(c.collect_now(timeout=5), "cached")                    # 刚采过：不采
        c.last_end = 0
        self.assertEqual((c.collect_now(timeout=5), c.runs), ("done", 3))

    def test_wake_dirty_reuses_single_round_without_double_collect(self):
        """#554：后端写盘后调 wake_dirty()，前端紧接着发非 fresh collect_now() 应复用刚唤醒的新配置轮次，
        绝不逼出第二轮完整采集；若变更发生在旧轮进行中，仍等待旧轮之后的新配置轮次完成。"""
        from labmon.serve import _Collector
        seq = []
        entered = threading.Event()

        class Slow(_Collector):
            interval = 100

            def once(self):
                seq.append(time.time())
                entered.set()
                time.sleep(0.25)

        c = Slow()
        threading.Thread(target=c.loop, daemon=True).start()
        # 等初始第 1 轮跑完进入空闲
        with c.cond:
            self.assertTrue(c.cond.wait_for(lambda: c.runs >= 1, 5))
        self.assertEqual((c.started, c.runs), (1, 1))

        # 场景 1：空闲时 wake_dirty() 唤醒第 2 轮，紧接着非 fresh collect_now() 复用该轮，仅跑到 runs==2，不跑第 3 轮
        entered.clear()
        c.wake_dirty()
        self.assertTrue(entered.wait(5))                                        # 确认第 2 轮已开始且仍在运行中（started==2, runs==1）
        self.assertEqual(c.collect_now(fresh=False, timeout=5), "done")
        self.assertEqual(c.runs, 2)
        time.sleep(0.15)                                                        # 确认不会残留 wake 标志在后台白跑第 3 轮（Codex P2）
        self.assertEqual((c.started, c.runs), (2, 2))
        # 紧接着再发普通 collect_now(fresh=False)（无新 dirty）：仍在 MIN_GAP 内返回 cached
        self.assertEqual(c.collect_now(fresh=False, timeout=5), "cached")
        self.assertEqual((c.started, c.runs), (2, 2))

        # 场景 2：旧轮（第 3 轮）进行中发生 wake_dirty()：collect_now(fresh=False) 等到第 4 轮（新配置）完成，不多跑第 5 轮
        entered.clear()
        c.last_end = 0
        c.wake.set()
        self.assertTrue(entered.wait(5))                                        # 确认第 3 轮已开始且仍在运行中（started==3, runs==2）
        c.wake_dirty()                                                          # _dirty_after = 3
        self.assertEqual(c.collect_now(fresh=False, timeout=5), "done")
        self.assertEqual(c.runs, 4)
        time.sleep(0.15)
        self.assertEqual((c.started, c.runs), (4, 4))


class ProjectReloadTest(unittest.TestCase):
    def test_bad_config_and_id_change(self):
        # 配置里不是 ConfigError 的错（alerts 写成数字）：只记日志、沿用旧配置，项目线程不退出；登记目录里的 id 被人改了也沿用旧配置（#161：推、页面都改不了 id）
        import contextlib
        import io
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"LABMON_STATE": td + "/state"}):
            d = Path(td)
            proj = Project(register(write_config(d, d / "proj", d / "out")), interval=3600)
            cfg = PJ.cfg_file("out")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                cfg.write_text("alerts = 5\n" + cfg.read_text())              # 顶层（写在文件开头，不落进别的段）
                os.utime(cfg, (time.time() + 2, time.time() + 2))
                proj._reload()
                self.assertEqual(proj.cfg["alerts"]["stale_min"], 5)
                cfg.write_text(cfg.read_text().replace("alerts = 5", 'id = "renamed"'))
                os.utime(cfg, (time.time() + 4, time.time() + 4))
                proj._reload()
            self.assertEqual((proj.id, proj.cfg["id"]), ("out", "out"))
            self.assertIn("沿用旧配置", buf.getvalue())
            self.assertIn("登记目录里的配置 id 改成了 renamed", buf.getvalue())


class ParseUntilTest(unittest.TestCase):
    def test_past_month_day(self):
        import datetime as dt
        from labmon.__main__ import parse_until
        now = dt.datetime.now()
        long_ago = (now - dt.timedelta(days=200)).strftime("%m-%d")
        self.assertEqual(dt.datetime.fromtimestamp(parse_until(long_ago)).year, now.year + 1)   # 过了半年以上的月日：算明年（12 月底写 01-05）
        for past in ((now - dt.timedelta(days=3)).strftime("%m-%d"), f"{now.year - 1}-{long_ago}", (now - dt.timedelta(minutes=5)).strftime("%m-%d %H:%M")):
            with self.assertRaises(SystemExit) as c:                                           # 近期已经过去的、写全年份的过去：拒绝，不悄悄变成明年
                parse_until(past)
            self.assertIn("已经过去", str(c.exception))
        soon = (now + dt.timedelta(days=2)).strftime("%m-%d")
        self.assertEqual(dt.datetime.fromtimestamp(parse_until(soon + " 18:00")).strftime("%m-%d %H:%M"), soon + " 18:00")

    def test_minutes_and_relative_days(self):
        """精确到分（Issue #9）：+30m、明天 HH:MM、只写 HH:MM；只写日期的仍取当天结束。"""
        import datetime as dt
        from labmon.__main__ import parse_until
        t0 = time.time()
        self.assertAlmostEqual(parse_until("+30m"), t0 + 1800, delta=5)
        self.assertAlmostEqual(parse_until("+1.5h"), t0 + 5400, delta=5)
        tom = dt.date.today() + dt.timedelta(days=1)
        self.assertEqual(parse_until("明天 18:37"), dt.datetime.combine(tom, dt.time(18, 37)).timestamp())
        self.assertEqual(parse_until(tom.strftime("%m-%d")), dt.datetime.combine(tom, dt.time(23, 59, 59)).timestamp())
        with self.assertRaises(SystemExit) as c:
            parse_until("今天 00:00")                                                         # 今天已经过去的时刻
        self.assertIn("到期时间", str(c.exception))
        with self.assertRaises(SystemExit):
            parse_until("下周")


class HandleErrorTest(unittest.TestCase):
    def test_client_disconnect_not_logged(self):
        # 浏览器关页面时断开连接：不往日志里写 traceback；别的异常照常写
        import contextlib
        import io
        srv = Server.__new__(Server)
        for exc, logged in ((ConnectionResetError(54, "reset"), False), (BrokenPipeError(32, "pipe"), False), (ValueError("坏了"), True)):
            buf = io.StringIO()
            with contextlib.redirect_stderr(buf):
                try:
                    raise exc
                except Exception:
                    srv.handle_error(None, ("127.0.0.1", 1))
            self.assertEqual("Traceback" in buf.getvalue(), logged, exc)


class PoolChangeTellTest(unittest.TestCase):
    """共有型算力池新建/修改/删除后自动经 records.tell 通知相关项目实验会话（#249）。"""

    def _post(self, base: str, path: str, tok: str, body: dict):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(
            base + path,
            data=json.dumps(body).encode(),
            method="POST",
            headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"},
        )
        try:
            with opener.open(req, timeout=5) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    def test_pool_save_and_remove_tell_scoped_to_members_and_admins(self):
        from labmon import lease as LS
        from labmon import projects as PJ
        from labmon import records as RC
        from labmon import state as ST
        from fixtures import board, make_token

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            hf = d / "hosts.toml"
            hf.write_text(
                '[[hosts]]\nid = "h1"\nssh = "u@10.0.0.1"\nworker_home = "/data/lab/labmon"\n'
                '[[hosts]]\nid = "h2"\nssh = "u@10.0.0.2"\nworker_home = "/data/lab/labmon"\n'
                '[[hosts]]\nid = "h3"\nssh = "u@10.0.0.3"\nworker_home = "/data/lab/labmon"\n'
            )
            env = {
                "LABMON_STATE": str(d / "state"),
                "LABMON_HOSTS": str(hf),
                "LABMON_NO_NOTIFY": "1",
                "LABMON_NO_KEYCHAIN": "1",
            }
            with mock.patch.dict(os.environ, env):
                srv = board(self, scopes=("admin",), name="boss", role="admin")
                admin_tok = make_token("boss", role="admin", scopes=("admin",))
                make_token("alice", role="user", scopes=("read", "project"))
                make_token("bob", role="user", scopes=("read", "project"))
                base = f"http://127.0.0.1:{srv.server_address[1]}"

                # 登记 5 个项目：无主（归管理员）、boss（管理员）、alice（池成员）、bob（非成员）、alice 已归档项目
                for pid, owner in (
                    ("p_none", None),
                    ("p_boss", "boss"),
                    ("p_alice", "alice"),
                    ("p_bob", "bob"),
                    ("p_arch", "alice"),
                ):
                    PJ.put_config(pid, f'id = "{pid}"\ntitle = "{pid}"\n', owner=owner)
                ST.save_json(ST.state_dir() / "projects.json", {"archived": {"p_arch": {"id": "p_arch", "title": "p_arch", "t": 1}}})

                def clear_tells():
                    tf = RC._tell_file()
                    if tf.exists():
                        tf.unlink()

                def tells_by_proj():
                    out = {}
                    for r in RC.told():
                        for p in r["projects"]:
                            out.setdefault(p, []).append(r)
                    return out

                with mock.patch.object(LS, "primary", return_value=True):
                    # 1. 新建单池（独占模式，members=["alice"]）：入口用 pool，提示改投 pool；非成员 bob 与已归档 p_arch 不收
                    clear_tells()
                    st, out = self._post(base, "/api/pools/save", admin_tok, {
                        "id": "a100", "label": "A100 池", "hosts": ["h1", "h2"],
                        "members": ["alice"], "exclusive": True, "create": True,
                    })
                    self.assertEqual(st, 200, out)
                    got = tells_by_proj()
                    self.assertEqual(set(got), {"p_none", "p_boss", "p_alice"})
                    self.assertNotIn("p_bob", got)
                    self.assertNotIn("p_arch", got)
                    for pid in ("p_none", "p_boss", "p_alice"):
                        rec = got[pid][0]
                        self.assertTrue(rec["key"].startswith(f"page:pool:{pid}:"))
                        self.assertIn("新建了共有算力池「A100 池」", rec["msg"])
                        self.assertIn("入口 pool，", rec["msg"])
                        self.assertIn("h1、h2", rec["msg"])
                        self.assertIn("独占模式", rec["msg"])
                        self.assertIn("改投 pool", rec["msg"])

                    # 2. 无改动编辑：不重复发 tell
                    clear_tells()
                    st, out = self._post(base, "/api/pools/save", admin_tok, {
                        "id": "a100", "label": "A100 池", "hosts": ["h1", "h2"],
                        "members": ["alice"], "exclusive": True, "create": False,
                    })
                    self.assertEqual(st, 200, out)
                    self.assertFalse(out["changed"])
                    self.assertEqual(tells_by_proj(), {})

                    # 3. 新建第二个池（多池、开放模式，members=["bob"]）：入口用 pool:h800，开放模式文案；非成员 alice 不收
                    clear_tells()
                    st, out = self._post(base, "/api/pools/save", admin_tok, {
                        "id": "h800", "label": "H800 池", "hosts": ["h3"],
                        "members": ["bob"], "exclusive": False, "create": True,
                    })
                    self.assertEqual(st, 200, out)
                    got = tells_by_proj()
                    self.assertEqual(set(got), {"p_none", "p_boss", "p_bob"})
                    self.assertNotIn("p_alice", got)
                    self.assertNotIn("p_arch", got)
                    msg = got["p_bob"][0]["msg"]
                    self.assertIn("新建了共有算力池「H800 池」", msg)
                    self.assertIn("入口 pool:h800", msg)
                    self.assertIn("开放模式", msg)
                    self.assertIn("直投池内单机", msg)

                    # 4. 修改 a100（移除 alice、改为开放模式）：
                    #    先模拟 p_alice 在 a100 的共享队列里有清单，验证 p_alice 仅收到脱敏调整提示（不泄露新主机/新模式），bob 仍不收
                    clear_tells()
                    ST.save_json(ST.state_dir() / "snapshot.json", {
                        "regs": [{"host": "pool:a100", "state": "pool", "queues": [
                            {"root": "/data/lab/p_alice", "jobs": "jobs/q.txt", "project": "p_alice", "shared": "a100"}]}],
                    })
                    st, out = self._post(base, "/api/pools/save", admin_tok, {
                        "id": "a100", "label": "A100 池", "hosts": ["h1"],
                        "members": [], "exclusive": False, "create": False,
                    })
                    self.assertEqual(st, 200, out)
                    got = tells_by_proj()
                    self.assertEqual(set(got), {"p_none", "p_boss", "p_alice"})
                    self.assertNotIn("p_bob", got)
                    self.assertIn("修改了共有算力池「A100 池」", got["p_boss"][0]["msg"])
                    self.assertIn("入口 pool:a100", got["p_boss"][0]["msg"])
                    self.assertIn("开放模式", got["p_boss"][0]["msg"])
                    self.assertIn("已调整", got["p_alice"][0]["msg"])
                    self.assertNotIn("开放模式", got["p_alice"][0]["msg"])

                    # 5. 清空快照后再次修改 a100（仍不含 alice）：无待放记录的非成员 alice 与 bob 均绝不收到通知
                    clear_tells()
                    ST.save_json(ST.state_dir() / "snapshot.json", {"regs": []})
                    st, out = self._post(base, "/api/pools/save", admin_tok, {
                        "id": "a100", "label": "A100 池", "hosts": ["h1", "h2"],
                        "members": [], "exclusive": True, "create": False,
                    })
                    self.assertEqual(st, 200, out)
                    got = tells_by_proj()
                    self.assertEqual(set(got), {"p_none", "p_boss"})
                    self.assertNotIn("p_alice", got)
                    self.assertNotIn("p_bob", got)

                    # 6. 删除 h800（多池中删除，原成员 bob）：仅通知原池成员 bob 与管理员项目，不通知非成员 alice 与已归档项目
                    clear_tells()
                    st, out = self._post(base, "/api/pools/remove", admin_tok, {"id": "h800"})
                    self.assertEqual(st, 200, out)
                    got = tells_by_proj()
                    self.assertEqual(set(got), {"p_none", "p_boss", "p_bob"})
                    self.assertNotIn("p_alice", got)
                    self.assertNotIn("p_arch", got)
                    msg = got["p_bob"][0]["msg"]
                    self.assertIn("移除了共有算力池「H800 池」", msg)
                    self.assertIn("原入口 pool:h800", msg)
                    self.assertIn("h3", msg)

                    # 7. 删除最后剩下的单池 a100（members=[]）：仅通知管理员项目，原入口为 pool
                    clear_tells()
                    st, out = self._post(base, "/api/pools/remove", admin_tok, {"id": "a100"})
                    self.assertEqual(st, 200, out)
                    got = tells_by_proj()
                    self.assertEqual(set(got), {"p_none", "p_boss"})
                    self.assertNotIn("p_alice", got)
                    self.assertNotIn("p_bob", got)
                    self.assertIn("原入口 pool，", got["p_boss"][0]["msg"])


class ResetHistApiTest(unittest.TestCase):
    """POST /api/worker/reset-hist 与 labmon worker reset-hist 的权限、参数校验、共享盘去重与独立主机透传（#300）。"""

    def _post(self, base: str, path: str, token: str, body: dict):
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(
            base + path,
            data=json.dumps(body).encode(),
            method="POST",
            headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        )
        try:
            with opener.open(req, timeout=5) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    def test_reset_hist_api_auth_validation_dedup_and_cli(self):
        import io
        from labmon import __main__ as CLI
        from labmon import client as CL
        from labmon import lease as LS
        from labmon import overview as OV
        from labmon import projects as PJ
        from labmon import workerctl as WC
        from fixtures import board, make_token

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            shared_home = d / "shared_labmon"
            ext_home = d / "ext_labmon"
            hf = d / "hosts.toml"
            hf.write_text(
                f'[[hosts]]\nid = "h1"\nssh = "u@10.0.0.1"\npython = "{sys.executable}"\nworker_home = "{shared_home}"\nusers = ["alice"]\n'
                f'[[hosts]]\nid = "h2"\nssh = "u@10.0.0.2"\npython = "{sys.executable}"\nworker_home = "{shared_home}"\nusers = ["alice"]\n'
                f'[[hosts]]\nid = "ext1"\nssh = "u@10.0.0.3"\npython = "{sys.executable}"\nworker_home = "{ext_home}"\nstandalone = true\nowner = "alice"\n'
                f'[[hosts]]\nid = "h_bob"\nssh = "u@10.0.0.4"\npython = "{sys.executable}"\nworker_home = "{d / "bob_labmon"}"\nusers = ["bob"]\n'
                '[pools.a100]\nlabel = "A100"\nhosts = ["h1", "h2"]\nmembers = ["alice"]\n'
            )
            env = {
                "LABMON_STATE": str(d / "state"),
                "LABMON_HOSTS": str(hf),
                "LABMON_NO_NOTIFY": "1",
                "LABMON_NO_KEYCHAIN": "1",
            }
            with mock.patch.dict(os.environ, env):
                srv = board(self, scopes=("admin",), name="boss", role="admin")
                admin_tok = make_token("boss", role="admin", scopes=("admin",))
                alice_tok = make_token("alice", role="user", scopes=("read", "project"))
                bob_tok = make_token("bob", role="user", scopes=("read", "project"))
                base = f"http://127.0.0.1:{srv.server_address[1]}"

                PJ.put_config("p_alice", 'id = "p_alice"\ntitle = "Alice"\n', owner="alice")
                PJ.put_config("p_bob", 'id = "p_bob"\ntitle = "Bob"\n', owner="bob")

                with mock.patch.object(LS, "primary", return_value=True):
                    # 1. 参数校验：缺 project / tag 与 name 全空 / 多余 args 均返 400
                    st, out = self._post(base, "/api/worker/reset-hist", alice_tok, {"host": "h1", "tag": "heavy"})
                    self.assertEqual(st, 400, out)
                    st, out = self._post(base, "/api/worker/reset-hist", alice_tok, {"host": "h1", "project": "p_alice"})
                    self.assertEqual(st, 400, out)
                    st, out = self._post(base, "/api/worker/reset-hist", alice_tok, {"host": "h1", "project": "p_alice", "tag": "heavy", "args": ["extra"]})
                    self.assertEqual(st, 400, out)

                    # 2. 权限校验：无权项目返 403、无权主机返 403
                    st, out = self._post(base, "/api/worker/reset-hist", bob_tok, {"host": "h_bob", "project": "p_alice", "tag": "heavy"})
                    self.assertEqual(st, 403, out)
                    st, out = self._post(base, "/api/worker/reset-hist", alice_tok, {"host": "h_bob", "project": "p_alice", "tag": "heavy"})
                    self.assertEqual(st, 403, out)

                    # 3. pool 目标共享盘去重（h1 与 h2 共用 shared_home，只调用一次 ssh）
                    calls = []
                    real_ssh = WC.ssh

                    def spy_ssh(h, remote, stdin="", timeout=None):
                        calls.append(h["id"])
                        return real_ssh(dict(h, ssh=""), remote, stdin, timeout)

                    with mock.patch.object(WC, "ssh", side_effect=spy_ssh):
                        st, out = self._post(base, "/api/worker/reset-hist", alice_tok, {
                            "host": "pool", "project": "p_alice", "tag": "heavy", "name": "train_seed0",
                        })
                    self.assertEqual(st, 200, out)
                    self.assertEqual(out["rc"], 0, out)
                    self.assertEqual(len(calls), 1, calls)
                    self.assertIn("任务前缀=train", out["out"])
                    self.assertIn("h1、h2", out["out"])
                    rf = json.loads((shared_home / "hist_reset.json").read_text())
                    self.assertEqual(len(rf["rules"]), 1)
                    self.assertEqual((rf["rules"][0]["project"], rf["rules"][0]["tag"], rf["rules"][0]["name"]),
                                     ("p_alice", "heavy", "train"))

                    # 4. all 目标（#479）：管理员 reset-hist all 自动排除他人私有机 ext1（绝不写入 alice 私有机），同时核对 ext1 的 _hist_payload 只透传 p_alice 的 resets
                    with mock.patch.object(WC, "ssh", side_effect=spy_ssh):
                        st, out = self._post(base, "/api/worker/reset-hist", admin_tok, {
                            "host": "all", "project": "p_bob", "tag": "t_bob",
                        })
                    self.assertEqual(st, 200, out)
                    self.assertEqual(out["rc"], 0, out)
                    self.assertFalse((ext_home / "hist_reset.json").is_file(), "#479 管理员 reset-hist all 绝不得写入他人个人私有主机")
                    # 管理员指定单台他人私有机 ext1 也必须 403 硬拦截
                    st_priv, _ = self._post(base, "/api/worker/reset-hist", admin_tok, {
                        "host": "ext1", "project": "p_bob", "tag": "t_bob",
                    })
                    self.assertEqual(st_priv, 403)
                    ext_h = {"id": "ext1", "standalone": True, "owner": "alice"}
                    hp = OV._hist_payload(ext_h, [{"id": "p_alice", "lanes": []}, {"id": "p_bob", "lanes": []}], time.time(), {})
                    self.assertIsNotNone(hp)
                    self.assertEqual([r["project"] for r in hp.get("resets") or []], ["p_alice"])

                # 5. CLI 调用与参数校验
                with mock.patch.object(CL, "run", return_value=0) as mrun:
                    rc = CLI.main(["worker", "reset-hist", "pool", "--project", "p_alice", "--tag", "heavy", "--name", "train_s0"])
                    self.assertEqual(rc, 0)
                    mrun.assert_called_once()
                    args_c, _ = mrun.call_args
                    self.assertEqual(args_c[:2], ("POST", "/api/worker/reset-hist"))
                    self.assertEqual(args_c[2], {"host": "pool", "args": [], "project": "p_alice", "tag": "heavy", "name": "train_s0"})
                with self.assertRaises(SystemExit) as cm, mock.patch("sys.stderr", io.StringIO()):
                    CLI.main(["worker", "reset-hist", "h1", "--project", "p_alice"])
                self.assertEqual(cm.exception.code, 2)

    def test_reset_hist_all_tags_validation_multi_host_pool_link_and_cli(self):
        """#784：worker reset-hist --all-tags 全链路（CLI/API/serve/workerctl/link/overview/worker）与互斥防误清集成测试。"""
        import io
        from labmon import __main__ as CLI
        from labmon import client as CL
        from labmon import lease as LS
        from labmon import link as LK
        from labmon import overview as OV
        from labmon import projects as PJ
        from labmon import workerctl as WC
        from labmon.worker import sched as WS
        from fixtures import board, make_token

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            shared_home = d / "shared_labmon"
            ext_home = d / "ext_labmon"
            bob_home = d / "bob_labmon"
            hf = d / "hosts.toml"
            hf.write_text(
                f'[[hosts]]\nid = "h1"\nssh = "u@10.0.0.1"\npython = "{sys.executable}"\nworker_home = "{shared_home}"\nusers = ["alice"]\n'
                f'[[hosts]]\nid = "h2"\nssh = "u@10.0.0.2"\npython = "{sys.executable}"\nworker_home = "{shared_home}"\nusers = ["alice"]\n'
                f'[[hosts]]\nid = "ext1"\nssh = "u@10.0.0.3"\npython = "{sys.executable}"\nworker_home = "{ext_home}"\nstandalone = true\nowner = "alice"\n'
                f'[[hosts]]\nid = "h_bob"\nssh = "u@10.0.0.4"\npython = "{sys.executable}"\nworker_home = "{bob_home}"\nusers = ["bob"]\n'
                '[pools.a100]\nlabel = "A100"\nhosts = ["h1", "h2"]\nmembers = ["alice"]\n'
            )
            env = {
                "LABMON_STATE": str(d / "state"),
                "LABMON_HOSTS": str(hf),
                "LABMON_NO_NOTIFY": "1",
                "LABMON_NO_KEYCHAIN": "1",
            }
            with mock.patch.dict(os.environ, env):
                srv = board(self, scopes=("admin",), name="boss", role="admin")
                alice_tok = make_token("alice", role="user", scopes=("read", "project"))
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                PJ.put_config("p_alice", 'id = "p_alice"\ntitle = "Alice"\n', owner="alice")

                with mock.patch.object(LS, "primary", return_value=True):
                    # 1. HTTP 校验：三者全空、all_tags 与 tag/name 互斥、非布尔 all_tags 均返 400
                    for bad_body in (
                        {"host": "h1", "project": "p_alice"},
                        {"host": "h1", "project": "p_alice", "all_tags": False},
                        {"host": "h1", "project": "p_alice", "all_tags": True, "tag": "heavy"},
                        {"host": "h1", "project": "p_alice", "all_tags": True, "name": "train"},
                        {"host": "h1", "project": "p_alice", "all_tags": "yes"},
                    ):
                        st, out = self._post(base, "/api/worker/reset-hist", alice_tok, bad_body)
                        self.assertEqual(st, 400, (bad_body, out))

                    # 2. pool:a100 目标 + --all-tags：共享盘去重仅写一次，落盘 all_tags=True 且同步看板本机副本
                    calls = []
                    real_ssh = WC.ssh

                    def spy_ssh(h, remote, stdin="", timeout=None):
                        calls.append(h["id"])
                        return real_ssh(dict(h, ssh=""), remote, stdin, timeout)

                    with mock.patch.object(WC, "ssh", side_effect=spy_ssh):
                        st, out = self._post(base, "/api/worker/reset-hist", alice_tok, {
                            "host": "pool:a100", "project": "p_alice", "all_tags": True,
                        })
                    self.assertEqual(st, 200, out)
                    self.assertEqual(out["rc"], 0, out)
                    self.assertEqual(len(calls), 1, calls)
                    self.assertIn("全部 tag", out["out"])
                    rf = json.loads((shared_home / "hist_reset.json").read_text())
                    self.assertEqual(len(rf["rules"]), 1)
                    self.assertTrue(rf["rules"][0].get("all_tags"))
                    self.assertIsNone(rf["rules"][0].get("tag"))
                    self.assertIsNone(rf["rules"][0].get("name"))

                    # 3. 真实上游端到端集成断言：落盘规则直接喂给 worker estimate，清理多 tag 旧峰值、保留重置后新样本
                    wt = rf["rules"][0]["t"]
                    hist = [
                        {"project": "p_alice", "name": "a_s0", "tag": "t1", "ram_peak": 48.0, "vram_peak": 24576.0, "rc": "0", "t1": wt - 10},
                        {"project": "p_alice", "name": "b_s0", "tag": "t2", "ram_peak": 36.0, "vram_peak": 20480.0, "rc": "0", "t1": wt - 5},
                        {"project": "p_alice", "name": "b_s1", "tag": "t2", "ram_peak": 8.0, "vram_peak": 4096.0, "rc": "0", "t1": wt + 1},
                    ]
                    e1 = WS.estimate(hist, {"project": "p_alice", "name": "a_s1", "tag": "t1", "ram": 6.0, "vram": 4.0}, resets=rf["rules"])
                    self.assertEqual((e1["ram"], e1["vram"]), (6.0, 4.0))
                    e2 = WS.estimate(hist, {"project": "p_alice", "name": "b_s2", "tag": "t2", "ram": 2.0, "vram": 2.0}, resets=rf["rules"])
                    self.assertAlmostEqual(e2["ram"], 8.8, places=2)
                    self.assertAlmostEqual(e2["vram"], 4.4, places=2)

                    # 4. all 目标：alice 同时写入共享盘与独立机 ext1，不碰 h_bob；独立机 _hist_payload 透传 all_tags=True
                    calls.clear()
                    with mock.patch.object(WC, "ssh", side_effect=spy_ssh):
                        st, out = self._post(base, "/api/worker/reset-hist", alice_tok, {
                            "host": "all", "project": "p_alice", "all_tags": True,
                        })
                    self.assertEqual(st, 200, out)
                    self.assertEqual(out["rc"], 0, out)
                    self.assertTrue((ext_home / "hist_reset.json").is_file())
                    self.assertFalse((bob_home / "hist_reset.json").is_file())
                    ext_h = {"id": "ext1", "standalone": True, "owner": "alice"}
                    hp = OV._hist_payload(ext_h, [{"id": "p_alice", "lanes": []}], time.time(), {})
                    self.assertTrue(any(r.get("project") == "p_alice" and r.get("all_tags") is True for r in hp.get("resets") or []))

                    # 5. SSHLink.op("reset_hist") 直接透传 all_tags
                    h1_cfg = WC.host_conf("h1")
                    r_lk = LK.link_for(h1_cfg).op("reset_hist", {"project": "p_alice", "all_tags": True}, ssh_fn=spy_ssh)
                    self.assertTrue(r_lk["ok"], r_lk)

                # 6. CLI：--all-tags 正常发请求；互斥、全空、非 reset-hist 子命令均报 2
                with mock.patch.object(CL, "run", return_value=0) as mrun:
                    rc = CLI.main(["worker", "reset-hist", "pool:a100", "--project", "p_alice", "--all-tags"])
                    self.assertEqual(rc, 0)
                    args_c, _ = mrun.call_args
                    self.assertEqual(args_c[:2], ("POST", "/api/worker/reset-hist"))
                    self.assertEqual(args_c[2], {
                        "host": "pool:a100", "args": [], "project": "p_alice",
                        "tag": None, "name": None, "all_tags": True,
                    })
                for bad_argv in (
                    ["worker", "reset-hist", "h1", "--project", "p_alice"],
                    ["worker", "reset-hist", "h1", "--project", "p_alice", "--all-tags", "--tag", "heavy"],
                    ["worker", "reset-hist", "h1", "--project", "p_alice", "--all-tags", "--name", "train"],
                    ["worker", "status", "h1", "--all-tags"],
                ):
                    with self.assertRaises(SystemExit) as cm, mock.patch("sys.stderr", io.StringIO()):
                        CLI.main(bad_argv)
                    self.assertEqual(cm.exception.code, 2, bad_argv)


class CacheGzipEtagTest(unittest.TestCase):
    """#460：静态资源独立哈希缓存、快照/HTML ETag+304、原生 gzip 压缩与敏感路由 no-store 回归测试。"""

    def _req(self, base: str, path: str, *, method: str = "GET", tok: str | None = None,
             cookie: str | None = None, headers: dict | None = None, body: bytes | None = None):
        hd = dict(headers or {})
        if tok:
            hd["Authorization"] = "Bearer " + tok
        if cookie:
            hd["Cookie"] = f"{U.COOKIE}={cookie}"
        if body is not None:
            hd.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(base + path, data=body, method=method, headers=hd)
        opener = urllib.request.build_opener(urllib.request.HTTPRedirectHandler)

        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None

        opener = urllib.request.build_opener(_NoRedirect)
        try:
            with opener.open(req, timeout=10) as r:
                return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
        except urllib.error.HTTPError as e:
            return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()

    def test_assets_etag_304_gzip_and_sensitive_no_store(self):
        import gzip
        from labmon import backup as BK, fleetboot as FB
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {
            "LABMON_STATE": td + "/state",
            "LABMON_HOSTS": str(ROOT / "tests" / "_no_user_hosts.toml"),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
        }):
            d = Path(td)
            pid = register(write_config(d, d / "proj", d / "out"))
            FB.set_person("OWNER", create=True, roster_only=True)
            U.add("boss", "admin", "test", person="OWNER")
            sid, _ = U.setup("boss", U.reset("boss", "test"), "boss-secret-pw", "lan")
            tok, _ = U.token_add("boss", "t", ["read", "project", "admin", "backup"])
            proj = Project(pid, interval=3600)
            snap_ov = {
                "generated": 1700000000, "hosts": [], "notices": [], "colors": {},
                "projects": [{"id": pid, "title": "测试项目", "alerts": 0, "lanes": []}],
                "padding": "x" * 2048,
            }
            snap_pj = {
                "id": pid, "title": "测试项目", "generated": 1700000000,
                "hosts": [{"id": "h1"}], "lanes": [], "jobs": [], "groups": [], "alerts": [],
                "padding": "y" * 2048,
            }
            save_json(state_dir() / "snapshot.json", snap_ov)
            save_json(proj.out / "snapshot.json", snap_pj)
            S.log_events([{"kind": "collect", "msg": "测试记录 " + "z" * 1500}])

            srv = Server(("127.0.0.1", 0), [proj])
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                assets = C.static_assets()
                common_js = next(k for k in assets if k.startswith("common.") and k.endswith(".js"))
                ov_js = next(k for k in assets if k.startswith("overview.") and k.endswith(".js"))
                ov_css = next(k for k in assets if k.startswith("overview.") and k.endswith(".css"))
                pg_js = next(k for k in assets if k.startswith("page.") and k.endswith(".js"))
                pg_css = next(k for k in assets if k.startswith("page.") and k.endswith(".css"))

                # 1. 静态资源：未登录 401（不匿名、不 302）；路径遍历与未知文件 404；登录后 immutable + ETag + 304 + gzip
                st, _, bd = self._req(base, f"/assets/{common_js}")
                self.assertEqual(st, 401)
                self.assertNotIn(b"function api", bd)
                for bad in ("/assets/../serve.py", "/assets/..%2fserve.py", "/assets/no-such-file.js"):
                    st, _, _ = self._req(base, bad, tok=tok)
                    self.assertEqual(st, 404, bad)

                st, hd, raw_js = self._req(base, f"/assets/{common_js}", tok=tok)
                self.assertEqual(st, 200)
                self.assertEqual(hd.get("cache-control"), "private, max-age=31536000, immutable")
                self.assertIn("accept-encoding", (hd.get("vary") or "").lower())
                etag_plain = hd.get("etag")
                self.assertTrue(etag_plain and etag_plain.startswith('"') and not etag_plain.startswith('W/'))

                # gzip 压缩与强 ETag 区分编码
                st, hd_gz, gz_js = self._req(base, f"/assets/{common_js}", tok=tok, headers={"Accept-Encoding": "gzip, deflate"})
                self.assertEqual(st, 200)
                self.assertEqual(hd_gz.get("content-encoding"), "gzip")
                self.assertIn("accept-encoding", (hd_gz.get("vary") or "").lower())
                self.assertEqual(gzip.decompress(gz_js), raw_js)
                etag_gz = hd_gz.get("etag")
                self.assertNotEqual(etag_gz, etag_plain)
                self.assertTrue(etag_gz.endswith('-gzip"'))

                # If-None-Match 命中 304（含强、弱 W/、多值、*、HEAD）
                for inm in (etag_gz, f"W/{etag_gz}", f'"other", {etag_gz}', "*"):
                    st, hd304, b304 = self._req(base, f"/assets/{common_js}", tok=tok,
                                                headers={"Accept-Encoding": "gzip", "If-None-Match": inm})
                    self.assertEqual((st, b304), (304, b""), inm)
                    self.assertEqual(hd304.get("etag"), etag_gz)
                    self.assertEqual(hd304.get("cache-control"), "private, max-age=31536000, immutable")
                st, _, b_head = self._req(base, f"/assets/{common_js}", method="HEAD", tok=tok,
                                          headers={"Accept-Encoding": "gzip", "If-None-Match": etag_gz})
                self.assertEqual((st, b_head), (304, b""))

                # Accept-Encoding: gzip;q=0 不压缩
                st, hd_q0, b_q0 = self._req(base, f"/assets/{common_js}", tok=tok, headers={"Accept-Encoding": "gzip;q=0"})
                self.assertEqual(st, 200)
                self.assertNotIn("content-encoding", hd_q0)
                self.assertEqual(b_q0, raw_js)

                # 2. 工作台 / 与项目页 /p/<id>/ 使用相对路径引用外链资源（兼容反代前缀），并支持 private, no-cache + ETag/304
                st, hd_ov, b_ov = self._req(base, "/", cookie=sid, headers={"Accept-Encoding": "gzip"})
                self.assertEqual(st, 200)
                self.assertEqual(hd_ov.get("cache-control"), "private, no-cache")
                self.assertEqual(hd_ov.get("content-encoding"), "gzip")
                html_ov = gzip.decompress(b_ov).decode()
                self.assertIn(f'href="assets/{ov_css}"', html_ov)
                self.assertIn(f'src="assets/{common_js}"', html_ov)
                self.assertIn(f'src="assets/{ov_js}"', html_ov)
                self.assertNotIn('src="/assets/', html_ov)
                st, _, b304 = self._req(base, "/", cookie=sid, headers={"Accept-Encoding": "gzip", "If-None-Match": hd_ov["etag"]})
                self.assertEqual((st, b304), (304, b""))

                st, hd_pg, b_pg = self._req(base, f"/p/{pid}/", cookie=sid, headers={"Accept-Encoding": "gzip"})
                self.assertEqual(st, 200)
                self.assertEqual(hd_pg.get("cache-control"), "private, no-cache")
                html_pg = gzip.decompress(b_pg).decode()
                self.assertIn(f'href="../../assets/{pg_css}"', html_pg)
                self.assertIn(f'src="../../assets/{common_js}"', html_pg)
                self.assertIn(f'src="../../assets/{pg_js}"', html_pg)
                self.assertNotIn('src="/assets/', html_pg)
                st, _, b304 = self._req(base, f"/p/{pid}/", cookie=sid, headers={"Accept-Encoding": "gzip", "If-None-Match": hd_pg["etag"]})
                self.assertEqual((st, b304), (304, b""))

                # 3. 四个快照/事件/记录接口支持 ETag + 304 + private, no-cache + gzip
                for path in ("/overview.json", f"/p/{pid}/snapshot.json", f"/p/{pid}/events.json", "/records.json"):
                    st, hd_j, bj = self._req(base, path, tok=tok, headers={"Accept-Encoding": "gzip"})
                    self.assertEqual(st, 200, path)
                    self.assertEqual(hd_j.get("cache-control"), "private, no-cache", path)
                    self.assertTrue(hd_j.get("etag"), path)
                    raw_j = gzip.decompress(bj) if hd_j.get("content-encoding") == "gzip" else bj
                    self.assertIsInstance(json.loads(raw_j), dict, path)
                    st3, _, b3 = self._req(base, path, tok=tok, headers={"Accept-Encoding": "gzip", "If-None-Match": hd_j["etag"]})
                    self.assertEqual((st3, b3), (304, b""), path)

                # 3b. /p/<id>/events.json?days=N 按窗口过滤、保留跨窗口未闭合状态起点、钳位 [1, 30]、非法回退 30 且各窗口 ETag/304 正常（#509）
                now_ev = time.time()
                RC.log_events([
                    {"kind": "lease", "host": "h1", "msg": "15天前租期"},
                ], t=now_ev - 15 * 86400)
                RC.log_events([
                    {"kind": "lease", "host": "h1", "msg": "5天前租期"},
                    {"kind": "override", "okind": "drain", "host": "h1", "act": "add", "msg": "5天前持续drain"},
                ], t=now_ev - 5 * 86400)
                RC.log_events([
                    {"kind": "lease", "host": "h1", "msg": "12小时前租期"},
                ], t=now_ev - 12 * 3600)
                st2, hd2, b2 = self._req(base, f"/p/{pid}/events.json?days=2", tok=tok)
                self.assertEqual(st2, 200)
                msgs2 = [e["msg"] for e in json.loads(b2)["events"]["h1"]]
                self.assertEqual(msgs2, ["5天前持续drain", "12小时前租期"])
                st7, hd7, b7 = self._req(base, f"/p/{pid}/events.json?days=7", tok=tok)
                self.assertEqual(st7, 200)
                msgs7 = [e["msg"] for e in json.loads(b7)["events"]["h1"]]
                self.assertEqual(msgs7, ["5天前租期", "5天前持续drain", "12小时前租期"])
                self.assertNotEqual(hd2.get("etag"), hd7.get("etag"))
                st2_304, _, b2_304 = self._req(base, f"/p/{pid}/events.json?days=2", tok=tok, headers={"If-None-Match": hd2["etag"]})
                self.assertEqual((st2_304, b2_304), (304, b""))
                # 默认 30 天、超上限钳位 30、非法值回退 30、小于 1 钳位 1（保留未闭合 drain + 12h 内事件）
                for q, want in (("", 4), ("?days=99", 4), ("?days=abc", 4), ("?days=nan", 4), ("?days=0", 2), ("?days=-5", 2)):
                    st_q, _, b_q = self._req(base, f"/p/{pid}/events.json{q}", tok=tok)
                    self.assertEqual(st_q, 200, q)
                    self.assertEqual(len(json.loads(b_q)["events"]["h1"]), want, q)

                # 数据变更后旧 ETag 不再命中 304，返回新 ETag
                st, hd_old, _ = self._req(base, "/overview.json", tok=tok)
                save_json(state_dir() / "snapshot.json", {**snap_ov, "generated": 1700000099})
                st, hd_new, b_new = self._req(base, "/overview.json", tok=tok, headers={"If-None-Match": hd_old["etag"]})
                self.assertEqual(st, 200)
                self.assertNotEqual(hd_new.get("etag"), hd_old.get("etag"))
                self.assertEqual(json.loads(b_new)["generated"], 1700000099)

                # 4. 小于 1024 字节不压缩；二进制压缩流（/api/admin/backup）不重复压缩且严格 no-store
                st, hd_hz, b_hz = self._req(base, "/healthz", headers={"Accept-Encoding": "gzip"})
                self.assertEqual(st, 200)
                self.assertNotIn("content-encoding", hd_hz)
                self.assertEqual(hd_hz.get("cache-control"), "no-store")
                self.assertTrue(json.loads(b_hz)["ok"])

                with mock.patch.object(BK, "make_bytes", return_value=("b.tar.gz", gzip.compress(b"x" * 4096))):
                    st, hd_bk, _ = self._req(base, "/api/admin/backup", tok=tok, headers={"Accept-Encoding": "gzip"})
                self.assertEqual(st, 200)
                self.assertEqual(hd_bk.get("cache-control"), "no-store")
                self.assertNotIn("content-encoding", hd_bk)

                # 5. 敏感接口（登录页、/api/me、/api/users、登录与建令牌）严格保持 Cache-Control: no-store
                st, hd_lg, _ = self._req(base, "/login", headers={"Accept-Encoding": "gzip"})
                self.assertEqual((st, hd_lg.get("cache-control")), (200, "no-store"))
                self.assertNotIn("etag", hd_lg)
                for p in ("/api/me", "/api/users"):
                    st, hd_s, _ = self._req(base, p, tok=tok)
                    self.assertEqual((st, hd_s.get("cache-control")), (200, "no-store"), p)
                    self.assertNotIn("etag", hd_s, p)
                st, hd_tk, _ = self._req(base, "/api/tokens/add", method="POST", cookie=sid,
                                         body=json.dumps({"name": "t2", "scopes": ["read"]}).encode())
                self.assertEqual((st, hd_tk.get("cache-control")), (200, "no-store"))
            finally:
                srv.shutdown()
                srv.server_close()


class AvatarServeTest(unittest.TestCase):
    """#458：头像上传、清除、安全读取响应头、防枚举与普通用户隔离的端到端 HTTP 回归。"""

    def _req(self, base, method, path, headers=None, body=None):
        data = None if body is None else json.dumps(body).encode()
        hdrs = dict(headers or {})
        if method in ("POST", "PUT", "DELETE"):
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(base + path, data=data, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5) as r:
                return r.status, dict(r.headers.items()), r.read()
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers.items()), e.read()

    def test_avatar_http_flow_security_and_isolation(self):
        import base64
        from fixtures import board
        from tests.test_users import _make_jpeg, _make_png, _make_webp_vp8l

        with tempfile.TemporaryDirectory() as td:
            env = {"LABMON_STATE": td, "LABMON_HOSTS": str(Path(td) / "hosts.toml")}
            with mock.patch.dict(os.environ, env):
                U._CACHE[:] = [None, U._blank()]
                srv = board(self, scopes=("admin",), name="boss", role="admin")
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                save_json(Path(td) / "overview" / "snapshot.json", {"generated": 1_800_000_000, "hosts": [], "projects": [], "colors": {}, "notices": [], "wake": []})
                from labmon import fleetboot as FB
                FB.set_person("Alice", create=True, roster_only=True)
                FB.set_person("Bob", create=True, roster_only=True)
                c_boss = U.reset("boss", "cli", self_ok=True)
                s_boss, _ = U.setup("boss", c_boss, "boss-pass-123", "lan")
                c_alice = U.add("alice", "user", "cli", person="Alice")
                s_alice, _ = U.setup("alice", c_alice, "alice-pass-123", "lan")
                c_bob = U.add("bob", "user", "cli", person="Bob")
                U.setup("bob", c_bob, "bob-pass-123", "lan")
                tok_boss, _ = U.token_add("boss", "cli", ["admin"])

                boss_ck = {"Cookie": f"{U.COOKIE}={s_boss}"}
                alice_ck = {"Cookie": f"{U.COOKIE}={s_alice}"}
                tok_hdr = {"Authorization": f"Bearer {tok_boss}"}

                # 1. 未登录一律 401
                self.assertEqual(self._req(base, "GET", "/api/avatar/boss")[0], 401)
                self.assertEqual(self._req(base, "POST", "/api/account/avatar", body={"data": ""})[0], 401)
                self.assertEqual(self._req(base, "DELETE", "/api/account/avatar", body={})[0], 401)

                # 2. Bearer 令牌不能改头像（必须浏览器会话 U.ACCOUNT）
                png = _make_png(160, 160)
                png_b64 = "data:image/png;base64," + base64.b64encode(png).decode()
                self.assertEqual(self._req(base, "POST", "/api/account/avatar", tok_hdr, {"data": png_b64})[0], 403)

                # 3. 管理员上传 PNG / JPEG / WebP 成功并验证严格安全响应头
                for raw, want_mime in ((png, "image/png"), (_make_jpeg(160, 160), "image/jpeg"), (_make_webp_vp8l(160, 160), "image/webp")):
                    payload = {"data": "data:text/html;base64," + base64.b64encode(raw).decode()}  # 故意伪造前端 MIME，服务端只信字节魔数
                    st, _, body = self._req(base, "POST", "/api/account/avatar", boss_ck, payload)
                    self.assertEqual(st, 200, body)
                    ver = json.loads(body)["avatar_v"]
                    st, hdrs, got = self._req(base, "GET", f"/api/avatar/boss?v={ver}", boss_ck)
                    self.assertEqual(st, 200)
                    self.assertEqual(got, raw)
                    lh = {k.lower(): v for k, v in hdrs.items()}
                    self.assertEqual(lh["content-type"], want_mime)
                    self.assertEqual(lh["x-content-type-options"], "nosniff")
                    self.assertEqual(lh["content-security-policy"], "default-src 'none'; sandbox")
                    self.assertEqual(lh["cache-control"], "private, max-age=86400")

                # 4. 恶意格式、APNG、超尺寸、超体积、路径遍历拦截
                svg_b64 = base64.b64encode(b"<svg xmlns='http://www.w3.org/2000/svg'/>").decode()
                self.assertEqual(self._req(base, "POST", "/api/account/avatar", boss_ck, {"data": svg_b64})[0], 400)
                apng_b64 = base64.b64encode(_make_png(160, 160, extra_chunks=[(b"acTL", b"\x00\x00\x00\x02\x00\x00\x00\x00")])).decode()
                self.assertEqual(self._req(base, "POST", "/api/account/avatar", boss_ck, {"data": apng_b64})[0], 400)
                big_dim = base64.b64encode(_make_png(600, 600)).decode()
                self.assertEqual(self._req(base, "POST", "/api/account/avatar", boss_ck, {"data": big_dim})[0], 400)
                too_big = base64.b64encode(b"A" * (U.AVATAR_MAX_BYTES + 100)).decode()
                self.assertEqual(self._req(base, "POST", "/api/account/avatar", boss_ck, {"data": too_big})[0], 413)
                self.assertEqual(self._req(base, "GET", "/api/avatar/..%2Fusers.json", boss_ck)[0], 404)
                self.assertEqual(self._req(base, "GET", "/api/avatar/nobody", boss_ck)[0], 404)

                # 5. 所有已登录用户共享已设头像（#487）：普通用户 overview.json 可见全站已设头像并可读他人头像（大小写不敏感 + ETag/304），未设/不存在仍 404；本人上传与删除正常
                st, _, ov_alice = self._req(base, "GET", "/overview.json", alice_ck)
                self.assertEqual(st, 200)
                av_a1 = json.loads(ov_alice).get("avatars") or {}
                self.assertEqual(set(av_a1.get("users") or {}), {"boss"})
                st, hdrs, got = self._req(base, "GET", "/api/avatar/boss", alice_ck)
                self.assertEqual(st, 200)
                self.assertTrue(len(got) > 0)
                lh = {k.lower(): v for k, v in hdrs.items()}
                self.assertEqual(lh["content-type"], "image/webp")
                self.assertEqual(lh["x-content-type-options"], "nosniff")
                self.assertEqual(lh["content-security-policy"], "default-src 'none'; sandbox")
                self.assertEqual(lh["cache-control"], "private, max-age=86400")
                self.assertIn("etag", lh)
                # 大小写不敏感解析 + If-None-Match 304
                st_ci, _, got_ci = self._req(base, "GET", "/api/avatar/BOSS", alice_ck)
                self.assertEqual(st_ci, 200)
                self.assertEqual(got_ci, got)
                st_304, _, body_304 = self._req(base, "GET", "/api/avatar/boss", {**alice_ck, "If-None-Match": lh["etag"]})
                self.assertEqual(st_304, 304)
                self.assertEqual(body_304, b"")
                # 未设头像与不存在账号仍 404
                self.assertEqual(self._req(base, "GET", "/api/avatar/bob", alice_ck)[0], 404)
                self.assertEqual(self._req(base, "GET", "/api/avatar/nobody", alice_ck)[0], 404)

                st, _, body = self._req(base, "POST", "/api/account/avatar", alice_ck, {"data": png_b64})
                self.assertEqual(st, 200, body)
                st, _, me_alice = self._req(base, "GET", "/api/me", alice_ck)
                self.assertEqual(json.loads(me_alice)["avatar_v"], json.loads(body)["avatar_v"])
                st, _, ov_alice2 = self._req(base, "GET", "/overview.json", alice_ck)
                av_a2 = json.loads(ov_alice2)["avatars"]
                self.assertEqual(set(av_a2["users"]), {"boss", "alice"})
                self.assertEqual(av_a2["people"]["Alice"][0], "alice")
                self.assertEqual(self._req(base, "GET", "/api/avatar/alice", alice_ck)[0], 200)

                st, _, del_body = self._req(base, "DELETE", "/api/account/avatar", alice_ck, {})
                self.assertEqual(st, 200, del_body)
                self.assertIsNone(json.loads(del_body)["avatar_v"])
                self.assertEqual(self._req(base, "GET", "/api/avatar/alice", alice_ck)[0], 404)


class WorkerCtrlAuthTest(unittest.TestCase):
    """#483：POST /api/worker/(start|stop|limit) 双路径对象鉴权与越权隔离。"""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(self.root / "state"),
            "LABMON_SECRETS": str(self.root / "secrets"),
            "LABMON_HOSTS": str(self.root / "hosts.toml"),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
        })
        self.env.start()
        from labmon import fleet as FL
        from labmon import lease as LS
        from labmon import users as U
        self.U = U
        self.LS = LS
        (self.root / "hosts.toml").write_text(
            '[[hosts]]\nid = "srv-cluster"\nssh = "u@192.0.2.10"\nusers = ["alice"]\n\n'
            '[[hosts]]\nid = "pub-fix"\nssh = "u@192.0.2.11"\nstandalone = true\nshare = "private"\nusers = ["alice", "bob"]\n',
            encoding="utf-8",
        )
        FL.conf.cache_clear() if hasattr(FL.conf, "cache_clear") else None
        from labmon import fleetboot as FB
        FB.set_person("Boss", create=True, roster_only=True)
        FB.set_person("Alice", create=True, roster_only=True)
        FB.set_person("Bob", create=True, roster_only=True)
        c_boss = U.add("boss", "admin", "cli", person="Boss")
        U.setup("boss", c_boss, "boss-pass-123", "lan")
        c_a = U.add("alice", "user", "boss", person="Alice")
        self.s_alice, _ = U.setup("alice", c_a, "alice-pass-123", "lan")
        c_b = U.add("bob", "user", "boss", person="Bob")
        U.setup("bob", c_b, "bob-pass-123", "lan")
        self.tok_alice_proj, _ = U.token_add("alice", "alice", ["project"])
        self.tok_alice_read, _ = U.token_add("alice", "alice", ["read"])
        self.tok_bob_proj, _ = U.token_add("bob", "bob", ["project"])
        self.tok_boss_adm, _ = U.token_add("boss", "boss", ["admin"])
        self.tok_boss_dep, _ = U.token_add("boss", "boss", ["deploy"])
        self.tok_boss_proj, _ = U.token_add("boss", "boss", ["project"])

        self.srv_lan = Server(("127.0.0.1", 0), [])
        self.srv_wan = Listener(("127.0.0.1", 0), self.srv_lan)
        self.lan = f"http://127.0.0.1:{self.srv_lan.server_address[1]}"
        self.wan = f"http://127.0.0.1:{self.srv_wan.server_address[1]}"
        self.t_lan = threading.Thread(target=self.srv_lan.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.t_wan = threading.Thread(target=self.srv_wan.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.t_lan.start()
        self.t_wan.start()

    def tearDown(self):
        for s in (self.srv_lan, self.srv_wan):
            s.shutdown()
            s.server_close()
        self.env.stop()
        self.td.cleanup()

    def _post(self, base: str, path: str, body: dict, *, tok: str | None = None, cookie: str | None = None):
        hdrs = {"Content-Type": "application/json", "Accept": "application/json"}
        if tok:
            hdrs["Authorization"] = f"Bearer {tok}"
        if cookie:
            hdrs["Cookie"] = f"{self.U.COOKIE}={cookie}"
        req = urllib.request.Request(base + path, data=json.dumps(body).encode(), headers=hdrs, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    def test_worker_ctrl_self_external_host_and_isolation(self):
        from labmon import serve as SV
        # 普通用户自助添加本人外部主机（SSH 与 Agent 模式），并核验自动进入 access(who).allowed
        with mock.patch("labmon.exthost.PF.ssh_key_info", return_value=None), \
             mock.patch("labmon.exthost.PF.ensure_ssh_key", return_value={"pubkey": "ssh-ed25519 AAAA test", "fingerprint": "SHA256:test", "auth_cmd": "echo ok"}):
            st, r = self._post(self.wan, "/api/hosts/external", {"id": "ext-alice", "ssh": "u@203.0.113.51"}, tok=self.tok_alice_proj)
            self.assertEqual(st, 201, r)
            st, r = self._post(self.lan, "/api/hosts/external", {"id": "ext-bob", "transport": "agent"}, tok=self.tok_bob_proj)
            self.assertEqual(st, 201, r)

        alice_ident = self.U.Ident("alice", "user", frozenset({"read", "project"}), "token", "")
        self.assertIn("ext-alice", self.U.access(alice_ident).allowed)
        self.assertNotIn("ext-bob", self.U.access(alice_ident).allowed)

        with mock.patch.object(SV.W, "run_out", return_value=(0, "ok\n")) as ro:
            # 1. 普通用户用 project 令牌与浏览器会话，在公网和内网均可对本人外部主机 start/stop/limit
            for base in (self.lan, self.wan):
                for path, payload in (
                    ("/api/worker/start", {"host": "ext-alice"}),
                    ("/api/worker/stop", {"host": "ext-alice"}),
                    ("/api/worker/limit", {"host": "ext-alice", "args": ["heavy=2"]}),
                ):
                    st, r = self._post(base, path, payload, tok=self.tok_alice_proj)
                    self.assertEqual(st, 200, (base, path, r))
                    self.assertEqual(r["rc"], 0)
            st, r = self._post(self.wan, "/api/worker/start", {"host": "ext-alice"}, cookie=self.s_alice)
            self.assertEqual(st, 200, r)
            self.assertEqual(ro.call_count, 7)

            # 2. 只读令牌无权操作本人外部主机
            for path in ("/api/worker/start", "/api/worker/stop", "/api/worker/limit"):
                st, _ = self._post(self.lan, path, {"host": "ext-alice"}, tok=self.tok_alice_read)
                self.assertEqual(st, 403, path)

            # 3. 普通用户对集群机、公共固定机、他人私有机、不存在主机一律 403
            for bad_host in ("srv-cluster", "pub-fix", "ext-bob", "no-such-host", ""):
                for path in ("/api/worker/start", "/api/worker/stop", "/api/worker/limit"):
                    st, _ = self._post(self.lan, path, {"host": bad_host}, tok=self.tok_alice_proj)
                    self.assertEqual(st, 403, (bad_host, path))
                    st, _ = self._post(self.wan, path, {"host": bad_host}, tok=self.tok_alice_proj)
                    self.assertEqual(st, 403, (bad_host, path))

            # 4. 管理员红线不变：公网 /api/worker/start 仍 404，project 令牌仍 403，内网 deploy/admin 令牌正常
            self.assertEqual(self._post(self.wan, "/api/worker/start", {"host": "srv-cluster"}, tok=self.tok_boss_adm)[0], 404)
            self.assertEqual(self._post(self.wan, "/api/worker/start", {"host": "ext-alice"}, tok=self.tok_boss_dep)[0], 404)
            self.assertEqual(self._post(self.lan, "/api/worker/start", {"host": "srv-cluster"}, tok=self.tok_boss_proj)[0], 403)
            self.assertEqual(self._post(self.lan, "/api/worker/stop", {"host": "srv-cluster"}, tok=self.tok_boss_proj)[0], 403)
            self.assertEqual(self._post(self.lan, "/api/worker/limit", {"host": "srv-cluster", "args": ["t=1"]}, tok=self.tok_boss_proj)[0], 403)
            self.assertEqual(self._post(self.lan, "/api/worker/start", {"host": "srv-cluster"}, tok=self.tok_boss_dep)[0], 200)
            self.assertEqual(self._post(self.lan, "/api/worker/stop", {"host": "srv-cluster"}, tok=self.tok_boss_adm)[0], 200)
            self.assertEqual(self._post(self.lan, "/api/worker/limit", {"host": "srv-cluster", "args": ["t=1"]}, tok=self.tok_boss_adm)[0], 200)

            # 5. 备用看板拒绝普通用户启动 worker（409 standby）
            with mock.patch.object(self.LS, "primary", return_value=False):
                st, r = self._post(self.wan, "/api/worker/start", {"host": "ext-alice"}, tok=self.tok_alice_proj)
                self.assertEqual(st, 409)
                self.assertTrue(r.get("standby"))


class ServePerf518Test(unittest.TestCase):
    """#518：多级缓存与 304 零重算短路、/assets 哈希 ETag、/api/avatar 304 零读盘、/fleet 与 /api/hosts ETag、
    proj_events 复用 ov['occ']、Overview 离线 HTML 节流、POST /collect 45s 上限与 HTTP/1.1 Keep-Alive 端到端回归。"""

    def _req(self, base, path, *, method="GET", tok=None, headers=None, body=None):
        hd = {"Accept-Encoding": "identity", **(headers or {})}
        if tok:
            hd["Authorization"] = f"Bearer {tok}"
        req = urllib.request.Request(base + path, data=body, method=method, headers=hd)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
        except urllib.error.HTTPError as e:
            return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()

    def test_304_short_circuit_caches_etag_and_occ_reuse(self):
        import base64
        import gzip
        from labmon import ephemeral as EP
        from labmon import fleet as F
        from labmon import fleetview as FV
        from labmon import overview as O
        from labmon import projects as PJ
        from labmon import state as ST

        with tempfile.TemporaryDirectory() as td:
            hf = Path(td) / "hosts.toml"
            hf.write_text(
                '[[hosts]]\nid = "h1"\nssh = "u@203.0.113.10"\nworker_home = "/data/labmon"\n'
                '[fleet]\n[[fleet.servers]]\nid = "s1"\nholder = "Alice"\nssh = "u@203.0.113.11"\nport = 22\npool = "pub"\n',
                encoding="utf-8",
            )
            env = {
                "LABMON_STATE": td, "LABMON_HOSTS": str(hf),
                "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1", "LABMON_LAN": "off",
            }
            with mock.patch.dict(os.environ, env):
                fixtures.add_account("boss", "admin", "test", t=1700000000, person="Alice")
                tok, _ = U.token_add("boss", "t", ["read", "project", "admin"])
                pid = "proj-cache"
                PJ.put_config(pid, f'id = "{pid}"\ntitle = "缓存测试"\n', owner="boss", by="test")
                now = time.time()
                snap_ov = {
                    "generated": now - 10,
                    "hosts": [{"id": "h1", "label": "H1", "status": {"t": now - 10, "info": {"gpus": [{"i": 0, "uuid": "G0"}]}, "running": [], "plan": {"lanes": []}}}],
                    "projects": [{"id": pid, "title": "缓存测试"}],
                    "colors": {pid: "#378ADD", "other": "#D85A30"},
                    "notices": [],
                    "wake": [],
                    "occ": {
                        "h1": [
                            {"p": pid, "n": "self_job", "lane": None, "t0": now - 7200, "t1": now - 3600, "g": [0], "st": "done"},
                            {"p": "other", "n": "other_recent", "lane": None, "t0": now - 7200, "t1": now - 3600, "g": [0], "st": "done"},
                            {"p": "other", "n": "other_old_5d", "lane": None, "t0": now - 5 * 86400 - 3600, "t1": now - 5 * 86400, "g": [0], "st": "done"},
                            {"p": "other", "n": "other_run", "lane": None, "t0": now - 60, "t1": now + 600, "g": [], "st": "run"},
                        ],
                    },
                }
                save_json(state_dir() / "snapshot.json", snap_ov)
                psnap = {
                    "id": pid, "title": "缓存测试", "generated": now - 10,
                    "hosts": [{"id": "h1"}], "lanes": [], "jobs": [], "groups": [], "alerts": [], "pad": "x" * 2048,
                }
                save_json(PJ.out_dir(pid) / "snapshot.json", psnap)
                ST.append_rows(F.state_dir() / "series" / "s1.jsonl", [{"t": round(now) - 60, "util": 33}])
                ST.append_rows(F.state_dir() / "hours" / "s1.jsonl", [
                    {"h": int(now // 3600 * 3600) - 3600, "holder": "Alice", "n": 4, "c": {"job": 4}, "sh": 0, "uj": 200, "vj": 4000, "nr": 4, "cr": 4, "mr": 8},
                ])
                # 上传真实 1x1 PNG 头像
                png_1x1 = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==")
                U.set_avatar("boss", png_1x1)

                proj = S.Project(pid)
                srv = S.Server(("127.0.0.1", 0), [proj])
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                try:
                    # 1. /overview.json 命中缓存后 304 零投影、零序列化短路，且改任意依赖文件立即失效
                    st, hd1, b1 = self._req(base, "/overview.json", tok=tok, headers={"Accept-Encoding": "gzip"})
                    self.assertEqual(st, 200)
                    raw1 = gzip.decompress(b1) if hd1.get("content-encoding") == "gzip" else b1
                    self.assertNotIn(b": ", raw1)  # 紧凑 JSON
                    with mock.patch.object(U, "view", side_effect=AssertionError("命中缓存不应重算 users.view")):
                        st304, _, b304 = self._req(base, "/overview.json", tok=tok,
                                                   headers={"Accept-Encoding": "gzip", "If-None-Match": hd1["etag"]})
                        self.assertEqual((st304, b304), (304, b""))
                        st200, _, _ = self._req(base, "/overview.json", tok=tok, headers={"Accept-Encoding": "gzip"})
                        self.assertEqual(st200, 200)
                    # 修改个人 Colab 状态 → /overview.json 缓存立即失效返回新 ETag
                    EP.save_colab("boss", {"balance": 55.0}, t=now)
                    st_new, hd_new, b_new = self._req(base, "/overview.json", tok=tok,
                                                      headers={"Accept-Encoding": "gzip", "If-None-Match": hd1["etag"]})
                    self.assertEqual(st_new, 200)
                    self.assertNotEqual(hd_new["etag"], hd1["etag"])
                    dec_new = json.loads(gzip.decompress(b_new) if hd_new.get("content-encoding") == "gzip" else b_new)
                    self.assertEqual(dec_new["my_colab"]["balance"], 55.0)

                    # 2. /p/<id>/snapshot.json 命中缓存后 304 零读盘短路，写盘后失效
                    st_p, hd_p, _ = self._req(base, f"/p/{pid}/snapshot.json", tok=tok, headers={"Accept-Encoding": "gzip"})
                    self.assertEqual(st_p, 200)
                    with mock.patch.object(Path, "read_bytes", side_effect=AssertionError("命中缓存不应重读 snapshot.json")):
                        st_p304, _, b_p304 = self._req(base, f"/p/{pid}/snapshot.json", tok=tok,
                                                       headers={"Accept-Encoding": "gzip", "If-None-Match": hd_p["etag"]})
                        self.assertEqual((st_p304, b_p304), (304, b""))
                    save_json(PJ.out_dir(pid) / "snapshot.json", {**psnap, "generated": now})
                    st_p2, hd_p2, _ = self._req(base, f"/p/{pid}/snapshot.json", tok=tok,
                                                headers={"Accept-Encoding": "gzip", "If-None-Match": hd_p["etag"]})
                    self.assertEqual(st_p2, 200)
                    self.assertNotEqual(hd_p2["etag"], hd_p["etag"])

                    # 3. /assets/* 直接复用文件名 12 位哈希作 ETag，不调 _make_etag 重算 sha256
                    assets = C.static_assets()
                    common_js = next(k for k in assets if k.startswith("common.") and k.endswith(".js"))
                    h12 = common_js.split(".")[1]
                    with mock.patch.object(S, "_make_etag", side_effect=AssertionError("/assets 不应重算 sha256")):
                        st_a, hd_a, _ = self._req(base, f"/assets/{common_js}", tok=tok, headers={"Accept-Encoding": "gzip"})
                        self.assertEqual(st_a, 200)
                        self.assertEqual(hd_a["etag"], f'"{h12}-gzip"')
                        st_a304, _, b_a304 = self._req(base, f"/assets/{common_js}", tok=tok,
                                                       headers={"Accept-Encoding": "gzip", "If-None-Match": hd_a["etag"]})
                        self.assertEqual((st_a304, b_a304), (304, b""))

                    # 4. /api/avatar/* 先按内存 avatar_v 判 304，零 read_bytes()
                    st_av, hd_av, b_av = self._req(base, "/api/avatar/boss", tok=tok)
                    self.assertEqual((st_av, b_av), (200, png_1x1))
                    with mock.patch.object(Path, "read_bytes", side_effect=AssertionError("头像 304 不应 read_bytes")):
                        st_av304, _, b_av304 = self._req(base, "/api/avatar/boss", tok=tok, headers={"If-None-Match": hd_av["etag"]})
                        self.assertEqual((st_av304, b_av304), (304, b""))

                    # 5. /fleet/<id>.json、/fleet/person/<name>.json、/api/hosts 均支持 ETag + 304
                    for ep in ("/fleet/s1.json", "/fleet/person/Alice.json", "/api/hosts"):
                        st_e, hd_e, _ = self._req(base, ep, tok=tok)
                        self.assertEqual(st_e, 200, ep)
                        self.assertEqual(hd_e.get("cache-control"), "private, no-cache", ep)
                        self.assertTrue(hd_e.get("etag"), ep)
                        st_e3, _, b_e3 = self._req(base, ep, tok=tok, headers={"If-None-Match": hd_e["etag"]})
                        self.assertEqual((st_e3, b_e3), (304, b""), ep)

                    # 6. proj_events(days <= 7) 直接复用 ov["occ"] 跳过 O.occupancy()；days > 7 走 O.occupancy()
                    with mock.patch.object(O, "occupancy", side_effect=AssertionError("days<=7 应直接复用 ov['occ']")) as spy_occ:
                        ev2 = S.proj_events(proj, days=2)
                        spy_occ.assert_not_called()
                    # 验证已过滤掉自身 proj 和超过 2 天的 done，保留 2 天内 done 与 run（含纯 CPU）
                    occ_names = [r["n"] for r in ev2["occ"]["h1"]]
                    self.assertEqual(occ_names, ["other_recent", "other_run"])
                    with mock.patch.object(O, "occupancy", wraps=O.occupancy) as spy_occ30:
                        S.proj_events(proj, days=30)
                        self.assertEqual(spy_occ30.call_count, 1)

                    # 7. Overview.once() 离线 overview/index.html 按 HTML_WRITE_EVERY_S 节流写入
                    ov_col = S.Overview([proj])
                    html_flags: list[bool] = []
                    def fake_collect(projs, *, write_html=True):
                        html_flags.append(write_html)
                        if write_html:
                            (state_dir() / "index.html").write_text("ok", encoding="utf-8")
                        return {"generated": time.time(), "notices": [], "hosts": [], "projects": [], "regs": []}
                    with mock.patch.object(O, "collect", side_effect=fake_collect), \
                            mock.patch.object(S.FO, "auto_tick", return_value=[]), \
                            mock.patch.object(O, "relaunch", return_value=[]):
                        ov_col.once()
                        ov_col.once()
                        ov_col._last_html -= S.HTML_WRITE_EVERY_S + 1
                        ov_col.once()
                    self.assertEqual(html_flags, [True, False, True])

                    # 8. POST /collect 与 _Collector 默认超时上限收紧至 COLLECT_HTTP_TIMEOUT (45s)
                    self.assertEqual(srv.overview.TIMEOUT, S.COLLECT_HTTP_TIMEOUT)
                    self.assertEqual(proj.TIMEOUT, S.COLLECT_HTTP_TIMEOUT)
                    self.assertLessEqual(S.COLLECT_HTTP_TIMEOUT, 45)
                    with mock.patch.object(srv.overview, "collect_now", return_value=None) as spy_cn:
                        st_c, _, b_c = self._req(base, "/collect?fresh", method="POST", tok=tok,
                                                 headers={"Content-Type": "application/json"}, body=b"{}")
                        self.assertEqual(st_c, 504)
                        self.assertIn("后台仍在采集中", json.loads(b_c)["error"])
                        spy_cn.assert_called_once_with(timeout=S.COLLECT_FRESH_LAN_TIMEOUT, fresh=True)
                finally:
                    srv.shutdown()
                    srv.server_close()

    def test_http11_keep_alive_pipeline_and_long_poll(self):
        """#518：HTTP/1.1 Keep-Alive 单连接多请求复用（200/304/HEAD/204）、提前拒绝带体写请求安全关连接，且不误杀长轮询。"""
        import http.client
        from labmon import projects as PJ

        with tempfile.TemporaryDirectory() as td:
            hf = Path(td) / "hosts.toml"
            hf.write_text("", encoding="utf-8")
            env = {
                "LABMON_STATE": td, "LABMON_HOSTS": str(hf),
                "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1", "LABMON_LAN": "off",
            }
            with mock.patch.dict(os.environ, env):
                fixtures.add_account("boss", "admin", "test", t=1700000000, person="Alice")
                tok, _ = U.token_add("boss", "t", ["read", "project"])
                PJ.put_config("p1", 'id = "p1"\ntitle = "P1"\n', owner="boss", by="test")
                save_json(state_dir() / "snapshot.json", {"generated": time.time(), "hosts": [], "projects": [], "colors": {}, "notices": [], "wake": []})
                srv = S.Server(("127.0.0.1", 0), [S.Project("p1")])
                self.assertEqual(srv.request_queue_size, 64)
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                port = srv.server_address[1]
                try:
                    # 1. 同一 TCP 连接连续发送 5 个不同类型请求（200 / 200 / 304 / HEAD / 204），sock fileno 保持一致
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    conn.request("GET", "/healthz")
                    r1 = conn.getresponse()
                    self.assertEqual((r1.version, r1.status), (11, 200))
                    self.assertTrue(json.loads(r1.read())["ok"])
                    sock_id = id(conn.sock)

                    conn.request("GET", "/overview.json", headers={"Authorization": f"Bearer {tok}"})
                    r2 = conn.getresponse()
                    self.assertEqual(r2.status, 200)
                    etag = r2.getheader("ETag")
                    self.assertTrue(etag)
                    r2.read()
                    self.assertEqual(id(conn.sock), sock_id)

                    conn.request("GET", "/overview.json", headers={"Authorization": f"Bearer {tok}", "If-None-Match": etag})
                    r3 = conn.getresponse()
                    self.assertEqual((r3.status, r3.read()), (304, b""))
                    self.assertEqual(id(conn.sock), sock_id)

                    conn.request("HEAD", "/overview.json", headers={"Authorization": f"Bearer {tok}"})
                    r4 = conn.getresponse()
                    self.assertEqual((r4.status, r4.read()), (200, b""))
                    self.assertEqual(id(conn.sock), sock_id)

                    conn.request("GET", "/favicon.ico")
                    r5 = conn.getresponse()
                    self.assertEqual((r5.status, r5.read()), (204, b""))
                    self.assertIsNone(r5.getheader("Content-Length"))
                    self.assertEqual(id(conn.sock), sock_id)

                    # 2. 提前拒绝带请求体的 POST（401 未登录）：服务端须返回 Connection: close 防止连接错位
                    conn.request("POST", "/api/users/add", body=b'{"name":"x","person":"y"}', headers={"Content-Type": "application/json"})
                    r6 = conn.getresponse()
                    self.assertEqual(r6.status, 401)
                    self.assertEqual((r6.getheader("Connection") or "").lower(), "close")
                    r6.read()
                    conn.close()

                    # 3. 长轮询 /api/wait 耗时超过空闲读超时时不被误杀
                    with mock.patch.object(S.Handler, "timeout", 0.2), \
                            mock.patch.object(S.WT, "wait", side_effect=lambda *a, **kw: (time.sleep(0.35), {"wake": [], "done": []})[1]):
                        conn2 = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                        conn2.request("POST", "/api/wait", body=json.dumps({"project": "p1"}).encode(),
                                      headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})
                        rw = conn2.getresponse()
                        self.assertEqual(rw.status, 200)
                        got_w = json.loads(rw.read())
                        self.assertEqual((got_w["wake"], got_w["done"]), ([], []))
                        conn2.close()
                finally:
                    srv.shutdown()
                    srv.server_close()


class ServePerf524Test(unittest.TestCase):
    """#524：首屏 / 与 /p/<id>/ HTML 整页缓存与 304 零重算、用户/入口/配置隔离、/records.json 304 零扫描、
    /p/<id>/events.json 精确输入签名缓存与失效、POST /collect?fresh 内网 90s vs 公网 45s 及缓存复用。"""

    def _req(self, base, path, *, method="GET", tok=None, headers=None, body=None):
        hd = {"Accept-Encoding": "identity", **(headers or {})}
        if tok:
            hd["Authorization"] = f"Bearer {tok}"
        req = urllib.request.Request(base + path, data=body, method=method, headers=hd)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
        except urllib.error.HTTPError as e:
            return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()

    def _setup_board(self, td: str):
        from labmon import projects as PJ
        hf = Path(td) / "hosts.toml"
        hf.write_text(
            '[[hosts]]\nid = "h1"\nssh = "u@203.0.113.10"\nworker_home = "/data/labmon"\nusers = ["amy"]\n'
            '[fleet]\n[[fleet.servers]]\nid = "s1"\nholder = "Alice"\nssh = "u@203.0.113.11"\nport = 22\npool = "pub"\n',
            encoding="utf-8",
        )
        env = {
            "LABMON_STATE": td, "LABMON_HOSTS": str(hf),
            "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1", "LABMON_LAN": "off",
        }
        return hf, env, PJ

    def test_html_cache_304_and_isolation(self):
        import gzip
        from labmon import ephemeral as EP
        with tempfile.TemporaryDirectory() as td, tempfile.TemporaryDirectory() as td2:
            _, env, PJ = self._setup_board(td)
            with mock.patch.dict(os.environ, env):
                fixtures.add_account("boss", "admin", "test", t=1700000000, person="Alice")
                fixtures.add_account("amy", "user", "test", t=1700000000, person="Amy")
                tok_boss, _ = U.token_add("boss", "t", ["read", "project", "admin"])
                tok_amy, _ = U.token_add("amy", "t", ["read", "project"])
                pid = "proj-html"
                PJ.put_config(pid, f'id = "{pid}"\ntitle = "首屏缓存"\n', owner="boss", by="test")
                now = time.time()
                snap_ov = {
                    "generated": now - 5,
                    "hosts": [{"id": "h1", "label": "H1</script><!--xss"}],
                    "projects": [{"id": pid, "title": "首屏缓存"}],
                    "colors": {pid: "#378ADD"},
                    "notices": [],
                    "wake": [],
                    "fleet": {"servers": [{"id": "s1"}], "mine": []},
                }
                save_json(state_dir() / "snapshot.json", snap_ov)
                psnap = {
                    "id": pid, "title": "首屏缓存", "generated": now - 5,
                    "hosts": [{"id": "h1"}], "lanes": [], "jobs": [{"name": "</script>"}], "groups": [], "alerts": [],
                }
                save_json(PJ.out_dir(pid) / "snapshot.json", psnap)

                proj = S.Project(pid)
                srv_lan = S.Server(("127.0.0.1", 0), [proj])
                srv_pub = S.Listener(("127.0.0.1", 0), srv_lan, "public")
                threading.Thread(target=srv_lan.serve_forever, daemon=True).start()
                threading.Thread(target=srv_pub.serve_forever, daemon=True).start()
                lan = f"http://127.0.0.1:{srv_lan.server_address[1]}"
                pub = f"http://127.0.0.1:{srv_pub.server_address[1]}"
                try:
                    # 1. GET / 首屏命中缓存后 304 零重算、200 复用预压缩 gzip，且 < 安全转义为 \u003c
                    st, hd1, b1 = self._req(lan, "/", tok=tok_boss, headers={"Accept-Encoding": "gzip"})
                    self.assertEqual(st, 200)
                    self.assertEqual(hd1.get("content-encoding"), "gzip")
                    html1 = gzip.decompress(b1).decode("utf-8")
                    self.assertIn(r"\u003c/script>\u003c!--xss", html1)
                    self.assertIn('"entry": "lan"', html1)
                    with mock.patch.object(U, "view", side_effect=AssertionError("命中 HTML 缓存不应重跑 U.view")), \
                            mock.patch.object(C, "render_page_raw", side_effect=AssertionError("命中 HTML 缓存不应重渲染")):
                        st304, _, b304 = self._req(lan, "/", tok=tok_boss, headers={"Accept-Encoding": "gzip", "If-None-Match": hd1["etag"]})
                        self.assertEqual((st304, b304), (304, b""))
                        st200, hd2, b2 = self._req(lan, "/", tok=tok_boss, headers={"Accept-Encoding": "gzip"})
                        self.assertEqual((st200, hd2["etag"], b2), (200, hd1["etag"], b1))

                    # 2. GET /p/<id>/ 命中缓存后 304 零重算、零读盘
                    st_p, hd_p, b_p = self._req(lan, f"/p/{pid}/", tok=tok_boss, headers={"Accept-Encoding": "gzip"})
                    self.assertEqual(st_p, 200)
                    html_p = gzip.decompress(b_p).decode("utf-8")
                    self.assertIn("<title>首屏缓存</title>", html_p)
                    self.assertIn(r"\u003c/script>", html_p)
                    with mock.patch.object(C, "render_page_raw", side_effect=AssertionError("命中项目 HTML 缓存不应重渲染")), \
                            mock.patch.object(Path, "read_bytes", side_effect=AssertionError("命中项目 HTML 缓存不应读盘")):
                        st_p3, _, b_p3 = self._req(lan, f"/p/{pid}/", tok=tok_boss, headers={"Accept-Encoding": "gzip", "If-None-Match": hd_p["etag"]})
                        self.assertEqual((st_p3, b_p3), (304, b""))

                    # 3. 切换用户（amy vs boss）与切换入口（lan vs public）严格隔离，绝不串缓存
                    st_u, hd_u, b_u = self._req(lan, "/", tok=tok_amy, headers={"Accept-Encoding": "gzip"})
                    self.assertEqual(st_u, 200)
                    self.assertNotEqual(hd_u["etag"], hd1["etag"])
                    html_u = gzip.decompress(b_u).decode("utf-8")
                    self.assertIn('"role": "user"', html_u)
                    self.assertNotIn("s1", html_u)

                    st_pub, hd_pub, b_pub = self._req(pub, "/", tok=tok_boss, headers={"Accept-Encoding": "gzip"})
                    self.assertEqual(st_pub, 200)
                    self.assertNotEqual(hd_pub["etag"], hd1["etag"])
                    self.assertIn('"entry": "public"', gzip.decompress(b_pub).decode("utf-8"))

                    # 4. 修改个人 Colab / 权限或模板签名后立即失效
                    EP.save_colab("boss", {"balance": 88.0}, t=now)
                    st_c, hd_c, _ = self._req(lan, "/", tok=tok_boss, headers={"Accept-Encoding": "gzip", "If-None-Match": hd1["etag"]})
                    self.assertEqual(st_c, 200)
                    self.assertNotEqual(hd_c["etag"], hd1["etag"])

                    with mock.patch.object(C, "asset_sig", return_value=("fake-shell-v2",)), \
                            mock.patch.object(C, "render_page_raw", wraps=C.render_page_raw) as spy_render:
                        st_s, _, _ = self._req(lan, "/", tok=tok_boss, headers={"Accept-Encoding": "gzip", "If-None-Match": hd_c["etag"]})
                        self.assertIn(st_s, (200, 304))
                        self.assertEqual(spy_render.call_count, 1)  # 模板签名变化必然触发缓存失效并重渲染
                    # 5. 切换 LABMON_STATE 不串缓存
                    _, env2, _ = self._setup_board(td2)
                    with mock.patch.dict(os.environ, env2):
                        self.assertIsNone(S._overview_packed(U.Ident("boss", "admin", frozenset({"read"}), "token", "t1")))
                finally:
                    srv_pub.shutdown()
                    srv_pub.server_close()
                    srv_lan.shutdown()
                    srv_lan.server_close()

    def test_records_and_events_exact_sig_cache_304(self):
        import gzip
        from labmon import records as RC
        from labmon import state as ST
        with tempfile.TemporaryDirectory() as td:
            _, env, PJ = self._setup_board(td)
            with mock.patch.dict(os.environ, env):
                fixtures.add_account("boss", "admin", "test", t=1700000000, person="Alice")
                fixtures.add_account("amy", "user", "test", t=1700000000, person="Amy")
                tok_boss, _ = U.token_add("boss", "t", ["read", "project", "admin"])
                tok_amy, _ = U.token_add("amy", "t", ["read", "project"])
                pid = "proj-ev"
                PJ.put_config(pid, f'id = "{pid}"\ntitle = "事件缓存"\n', owner="boss", by="test")
                now = time.time()
                snap_ov = {
                    "generated": now - 5,
                    "hosts": [{"id": "h1", "label": "H1", "status": {"t": now - 5, "info": {"gpus": [{"i": 0, "uuid": "G0"}]}, "running": [], "plan": {"lanes": []}}}],
                    "projects": [{"id": pid, "title": "事件缓存"}],
                    "colors": {pid: "#378ADD", "other": "#D85A30"},
                    "notices": [],
                    "wake": [],
                    "occ": {"h1": [{"p": "other", "n": "j1", "lane": None, "t0": now - 3600, "t1": now - 600, "g": [0], "st": "done"}]},
                }
                save_json(state_dir() / "snapshot.json", snap_ov)
                save_json(PJ.out_dir(pid) / "snapshot.json", {
                    "id": pid, "title": "事件缓存", "generated": now - 5,
                    "hosts": [{"id": "h1"}], "lanes": [], "jobs": [], "groups": [], "alerts": [],
                })
                RC.log_events([{"kind": "config", "host": "h1", "msg": "改配置1"}, {"kind": "op_done", "msg": "仅管理员可见"}], t=now - 60)

                proj = S.Project(pid)
                srv = S.Server(("127.0.0.1", 0), [proj])
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                try:
                    # 1. /records.json 命中缓存后 304 零扫描短路，新事件写入立即失效，用户严格隔离
                    st_r, hd_r, _ = self._req(base, "/records.json?limit=50&cats=1", tok=tok_boss, headers={"Accept-Encoding": "gzip"})
                    self.assertEqual(st_r, 200)
                    with mock.patch.object(S, "records", side_effect=AssertionError("命中 /records.json 缓存不应重扫")):
                        st_r3, _, b_r3 = self._req(base, "/records.json?limit=50&cats=1", tok=tok_boss,
                                                   headers={"Accept-Encoding": "gzip", "If-None-Match": hd_r["etag"]})
                        self.assertEqual((st_r3, b_r3), (304, b""))
                    st_ru, hd_ru, b_ru = self._req(base, "/records.json?limit=50&cats=1", tok=tok_amy)
                    self.assertEqual(st_ru, 200)
                    self.assertNotEqual(hd_ru["etag"], hd_r["etag"])
                    self.assertNotIn("仅管理员可见", b_ru.decode("utf-8"))
                    RC.log_events([{"kind": "config", "host": "h1", "msg": "改配置2"}], t=now - 10)
                    st_r2, hd_r2, b_r2 = self._req(base, "/records.json?limit=50&cats=1", tok=tok_boss,
                                                   headers={"Accept-Encoding": "gzip", "If-None-Match": hd_r["etag"]})
                    self.assertEqual(st_r2, 200)
                    self.assertNotEqual(hd_r2["etag"], hd_r["etag"])
                    dec_r2 = gzip.decompress(b_r2).decode("utf-8") if hd_r2.get("content-encoding") == "gzip" else b_r2.decode("utf-8")
                    self.assertIn("改配置2", dec_r2)

                    # 2. /p/<id>/events.json 精确签名缓存：超过原 15s TTL 后仍 304 零重算
                    st_e2, hd_e2, _ = self._req(base, f"/p/{pid}/events.json?days=2", tok=tok_boss, headers={"Accept-Encoding": "gzip"})
                    self.assertEqual(st_e2, 200)
                    st_e30, hd_e30, _ = self._req(base, f"/p/{pid}/events.json?days=30", tok=tok_boss, headers={"Accept-Encoding": "gzip"})
                    self.assertEqual(st_e30, 200)
                    with mock.patch.object(S.time, "time", return_value=now + 120), \
                            mock.patch.object(S, "proj_events", side_effect=AssertionError("底层未变不应重算 proj_events")):
                        st_e2_304, _, b_e2_304 = self._req(base, f"/p/{pid}/events.json?days=2", tok=tok_boss,
                                                           headers={"Accept-Encoding": "gzip", "If-None-Match": hd_e2["etag"]})
                        self.assertEqual((st_e2_304, b_e2_304), (304, b""))
                        st_e30_304, _, b_e30_304 = self._req(base, f"/p/{pid}/events.json?days=30", tok=tok_boss,
                                                             headers={"Accept-Encoding": "gzip", "If-None-Match": hd_e30["etag"]})
                        self.assertEqual((st_e30_304, b_e30_304), (304, b""))

                    # 3. days > 7 时新增主机 SQLite usage 记录 → 立即失效返回新占用
                    DB.keep_usage("h1", [{"s": round(now) - 10 * 86400 - 3600, "t": round(now) - 10 * 86400, "p": "other", "n": "old_job", "g": ["G0"], "gi": [0], "st": "done"}], keep_s=None, t=now)
                    st_e30_new, hd_e30_new, b_e30_new = self._req(base, f"/p/{pid}/events.json?days=30", tok=tok_boss,
                                                                  headers={"Accept-Encoding": "gzip", "If-None-Match": hd_e30["etag"]})
                    self.assertEqual(st_e30_new, 200)
                    self.assertNotEqual(hd_e30_new["etag"], hd_e30["etag"])
                    dec_e30 = json.loads(gzip.decompress(b_e30_new) if hd_e30_new.get("content-encoding") == "gzip" else b_e30_new)
                    self.assertGreaterEqual(len(dec_e30["occ"]["h1"]), 1)
                finally:
                    srv.shutdown()
                    srv.server_close()

    def test_collect_fresh_timeout_lan_vs_public_and_cache_reuse(self):
        import gzip
        with tempfile.TemporaryDirectory() as td:
            _, env, PJ = self._setup_board(td)
            with mock.patch.dict(os.environ, env):
                fixtures.add_account("boss", "admin", "test", t=1700000000, person="Alice")
                tok, _ = U.token_add("boss", "t", ["read", "project", "admin"])
                pid = "proj-col"
                PJ.put_config(pid, f'id = "{pid}"\ntitle = "采集超时"\n', owner="boss", by="test")
                now = time.time()
                save_json(state_dir() / "snapshot.json", {
                    "generated": now, "hosts": [], "projects": [], "colors": {}, "notices": [], "wake": [], "pad": "x" * 2048,
                })
                save_json(PJ.out_dir(pid) / "snapshot.json", {
                    "id": pid, "title": "采集超时", "generated": now, "hosts": [], "lanes": [], "jobs": [], "groups": [], "alerts": [],
                })
                proj = S.Project(pid)
                srv_lan = S.Server(("127.0.0.1", 0), [proj])
                srv_pub = S.Listener(("127.0.0.1", 0), srv_lan, "public")
                threading.Thread(target=srv_lan.serve_forever, daemon=True).start()
                threading.Thread(target=srv_pub.serve_forever, daemon=True).start()
                lan = f"http://127.0.0.1:{srv_lan.server_address[1]}"
                pub = f"http://127.0.0.1:{srv_pub.server_address[1]}"
                hd_js = {"Content-Type": "application/json", "Accept-Encoding": "gzip"}
                try:
                    # 1. 内网 fresh=1 用 90s，非 fresh 用 45s；公网无论是否 fresh 均 45s
                    with mock.patch.object(srv_lan.overview, "collect_now", return_value="done") as spy_ov:
                        st, _, _ = self._req(lan, "/collect?fresh", method="POST", tok=tok, headers=hd_js, body=b"{}")
                        self.assertEqual(st, 200)
                        spy_ov.assert_called_once_with(timeout=S.COLLECT_FRESH_LAN_TIMEOUT, fresh=True)
                    with mock.patch.object(srv_lan.overview, "collect_now", return_value="done") as spy_ov:
                        st, _, _ = self._req(lan, "/collect", method="POST", tok=tok, headers=hd_js, body=b"{}")
                        self.assertEqual(st, 200)
                        spy_ov.assert_called_once_with(timeout=S.COLLECT_HTTP_TIMEOUT, fresh=False)
                    with mock.patch.object(srv_lan.overview, "collect_now", return_value="done") as spy_ov:
                        st, _, _ = self._req(pub, "/collect?fresh", method="POST", tok=tok, headers=hd_js, body=b"{}")
                        self.assertEqual(st, 200)
                        spy_ov.assert_called_once_with(timeout=S.COLLECT_HTTP_TIMEOUT, fresh=True)

                    with mock.patch.object(proj, "collect_now", return_value="done") as spy_p:
                        self._req(lan, f"/p/{pid}/collect?fresh", method="POST", tok=tok, headers=hd_js, body=b"{}")
                        spy_p.assert_called_once_with(timeout=S.COLLECT_FRESH_LAN_TIMEOUT, fresh=True)
                    with mock.patch.object(proj, "collect_now", return_value="done") as spy_p:
                        self._req(pub, f"/p/{pid}/collect?fresh", method="POST", tok=tok, headers=hd_js, body=b"{}")
                        spy_p.assert_called_once_with(timeout=S.COLLECT_HTTP_TIMEOUT, fresh=True)

                    # 2. POST /collect 非 cached 直接复用 /overview.json 缓存与预压缩 gzip；cached 正确附带 cached=True
                    with mock.patch.object(srv_lan.overview, "collect_now", return_value="done"), \
                            mock.patch.object(U, "view", side_effect=AssertionError("命中 overview 缓存不应重跑 U.view")):
                        st_ok, hd_ok, b_ok = self._req(lan, "/collect?fresh", method="POST", tok=tok, headers=hd_js, body=b"{}")
                        self.assertEqual(st_ok, 200)
                        self.assertEqual(hd_ok.get("content-encoding"), "gzip")
                        self.assertNotIn("cached", json.loads(gzip.decompress(b_ok)))
                    with mock.patch.object(srv_lan.overview, "collect_now", return_value="cached"):
                        st_ca, hd_ca, b_ca = self._req(lan, "/collect", method="POST", tok=tok, headers=hd_js, body=b"{}")
                        self.assertEqual(st_ca, 200)
                        dec_ca = json.loads(gzip.decompress(b_ca) if hd_ca.get("content-encoding") == "gzip" else b_ca)
                        self.assertTrue(dec_ca.get("cached"))
                finally:
                    srv_pub.shutdown()
                    srv_pub.server_close()
                    srv_lan.shutdown()
                    srv_lan.server_close()


class ServePerf526Test(unittest.TestCase):
    """#526：全仓热路径统一复用 state.cached_rows 增量缓存（无重复全读/不污染缓存/删 disk._CACHE）、
    Project.once() 节流离线 out/index.html、Project.snapshot() 复用 state.cached_json 缓存，
    以及停机事件 shutdown_ev 即时唤醒在途 /api/wait 与 /api/agent/poll 长轮询。"""

    def _req(self, base, path, *, method="GET", tok=None, headers=None, body=None, timeout=10):
        hd = {"Accept-Encoding": "identity", **(headers or {})}
        if tok:
            hd["Authorization"] = f"Bearer {tok}"
        req = urllib.request.Request(base + path, data=body, method=method, headers=hd)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
        except urllib.error.HTTPError as e:
            return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()

    def test_hot_paths_reuse_cached_rows_without_mutation(self):
        from labmon import borrow as BW
        from labmon import disk as DK
        from labmon import ephemeral as EP
        from labmon import fleet as F
        from labmon import overview as O
        from labmon import state as ST
        from labmon import waits as WT

        self.assertFalse(hasattr(DK, "_CACHE"), "disk.py 不应保留独立 _CACHE 平行缓存")

        with tempfile.TemporaryDirectory() as td:
            hf = Path(td) / "hosts.toml"
            hf.write_text('[[hosts]]\nid = "h1"\nssh = "u@203.0.113.10"\nworker_home = "/data/labmon"\n', encoding="utf-8")
            env = {
                "LABMON_STATE": td, "LABMON_HOSTS": str(hf),
                "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1", "LABMON_LAN": "off",
            }
            with mock.patch.dict(os.environ, env):
                fixtures.add_account("boss", "admin", "test", t=1700000000, person="Alice")
                who_boss = U.Ident(name="boss", role="admin", scopes=("read", "project", "admin"), via="token", key="k")
                now = time.time()
                DB.keep_usage("h1", [
                    {"t": now - 60, "s": now - 180, "n": "j1", "p": "pa", "root": "/r", "queue": "q.txt",
                     "g": ["G0"], "gi": [0], "st": "done", "u": 80.0, "min": 2.0, "ngpu": 1},
                    {"t": now - 30, "s": now - 120, "n": "j2", "p": "pa", "root": "/r", "queue": "q.txt",
                     "g": ["G0"], "gi": [0], "st": "failed", "u": 50.0, "min": 1.5, "ngpu": 1},
                ], keep_s=None, t=now)
                sf = F.state_dir() / "series" / "s1.jsonl"
                ST.append_rows(sf, [{"t": round(now) - 60, "st": "idle", "vr": 1024, "ma": 2.0, "cr": 1.0}])
                df = F.state_file("disk/hours.jsonl")
                ST.append_rows(df, [{"t": round(now) - 3600, "total": 100, "used": 40, "free": 60, "own": {"Alice": 40}}])

                # #530/#511 分层读取：series / disk 走低频纯 JSONL 流式读不钉进 _ROWS_CACHE；
                # usage / events 已迁入 SQLite，gpu_mine / _attempts / usage_summary / JobWatch / _keep_usage 均不占 _ROWS_CACHE
                with ST._ROWS_CACHE_LOCK:
                    ST._ROWS_CACHE.clear()
                self.assertEqual(len(DK._rows("hours.jsonl")), 1)
                self.assertEqual(BW.reserve_for("s1", now)["n"], 1)
                EP.usage_summary(who_boss, now=now)
                jw = WT.JobWatch({"id": "pa"}, Path(td) / "out", ["j1"])
                with mock.patch.object(jw, "_snap", return_value=({"id": "pa", "generated": now, "jobs": [], "lanes": []}, None)):
                    jw.check()
                O._keep_usage(ST.state_dir(), "h1", [
                    {"t0": now - 180, "t1": now - 60, "name": "j1", "project": "pa", "root": "/r", "queue": "q.txt", "rc": "0"},
                ], now, {})
                self.assertIsNotNone(C.gpu_mine("pa", ["h1"], {"hosts": []}, now))
                snap_pa = {"id": "pa", "lanes": [{"id": "l1", "host": "h1", "root": "/r", "queue": "q.txt"}], "jobs": []}
                self.assertEqual(len(C._attempts(snap_pa, "pa", now)), 1)
                with ST._ROWS_CACHE_LOCK:
                    self.assertEqual(len(ST._ROWS_CACHE), 0, f"SQLite 与低频 JSONL 均不应钉进 _ROWS_CACHE: {list(ST._ROWS_CACHE)}")

                # 剩余纯 JSONL 热文件（tell.jsonl）仍走 cached_rows 增量 seek 追读（offset > 0）
                tellf = ST.state_dir() / "tell.jsonl"
                n0 = len(ST.cached_rows(tellf))
                ST.append_rows(tellf, [{"t": now - 60, "kind": "lease", "msg": "m1"}])
                self.assertEqual(len(ST.cached_rows(tellf)), n0 + 1)
                offsets: list[int] = []
                real_read = ST._read_jsonl_from

                def spy_read(path, offset=0, expect_ino=None):
                    if path == tellf:
                        offsets.append(offset)
                    return real_read(path, offset=offset, expect_ino=expect_ino)

                ST.append_rows(tellf, [{"t": now - 10, "kind": "lease", "msg": "m2"}])
                with mock.patch.object(ST, "_read_jsonl_from", side_effect=spy_read):
                    self.assertEqual(len(ST.cached_rows(tellf)), n0 + 2)
                self.assertTrue(offsets and offsets[0] > 0, f"热文件应走增量 seek 追读，实际 offsets={offsets}")

                # 追加 SQLite usage 后立即可见（不丢数据）
                DB.keep_usage("h1", [
                    {"t": now - 10, "s": now - 40, "n": "j3", "p": "pa", "root": "/r", "queue": "q.txt",
                     "g": ["G0"], "gi": [0], "st": "done", "u": 90.0, "min": 0.5, "ngpu": 1},
                ], keep_s=None, t=now)
                gm = C.gpu_mine("pa", ["h1"], {"hosts": []}, now)
                self.assertEqual(gm["n"], 3)

    def test_project_html_throttle_and_snapshot_cache(self):
        from labmon import projects as PJ
        from labmon import state as ST

        with tempfile.TemporaryDirectory() as td:
            hf = Path(td) / "hosts.toml"
            hf.write_text("", encoding="utf-8")
            env = {
                "LABMON_STATE": td, "LABMON_HOSTS": str(hf),
                "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1", "LABMON_LAN": "off",
            }
            with mock.patch.dict(os.environ, env):
                pid = "proj-thr"
                PJ.put_config(pid, f'id = "{pid}"\ntitle = "节流测试"\n', owner="", by="test")
                cfg = PJ.load_cfg(pid)

                # 1. 默认 collect.collect() 仍写 out/index.html；write_html=False 仅写 snapshot.json
                out_cli = Path(td) / "cli_out"
                C.collect(cfg, out_cli, use_ssh=False)
                self.assertTrue((out_cli / "snapshot.json").is_file())
                self.assertTrue((out_cli / "index.html").is_file())

                out_nohtml = Path(td) / "nohtml_out"
                C.collect(cfg, out_nohtml, use_ssh=False, write_html=False)
                self.assertTrue((out_nohtml / "snapshot.json").is_file())
                self.assertFalse((out_nohtml / "index.html").exists())

                # 2. Project.once() 首轮写 index.html，间隔 < HTML_WRITE_EVERY_S 跳过渲染，满间隔或删文件后再写
                proj = S.Project(pid)
                t_base = [1700000000.0]
                render_calls: list[int] = []
                real_render = C.render

                def spy_render(snap, out_dir):
                    render_calls.append(1)
                    return real_render(snap, out_dir)

                with mock.patch.object(C, "render", side_effect=spy_render), \
                        mock.patch.object(S.time, "time", side_effect=lambda: t_base[0]):
                    proj.once()  # 首轮写盘
                    self.assertEqual(len(render_calls), 1)
                    self.assertTrue((proj.out / "index.html").is_file())

                    t_base[0] += 60.0
                    proj.once()  # 未满 600s：跳过 index.html 渲染
                    self.assertEqual(len(render_calls), 1)

                    t_base[0] += S.HTML_WRITE_EVERY_S
                    proj.once()  # 满 600s：重新写盘
                    self.assertEqual(len(render_calls), 2)

                    t_base[0] += 30.0
                    (proj.out / "index.html").unlink()
                    proj.once()  # 文件被删：兜底重写
                    self.assertEqual(len(render_calls), 3)

                # 3. Project.snapshot() 复用 state.cached_json：命中缓存不重读、顶层浅拷贝防污染、改文件失效
                s1 = proj.snapshot()
                self.assertIsNotNone(s1)
                self.assertEqual(s1["id"], pid)
                s1["mutated_by_caller"] = True
                with mock.patch.object(ST, "load_json", side_effect=AssertionError("命中 cached_json 不应重读磁盘")):
                    s2 = proj.snapshot()
                    self.assertEqual(s2["id"], pid)
                    self.assertNotIn("mutated_by_caller", s2)
                save_json(proj.out / "snapshot.json", {**s2, "title": "已更新"})
                s3 = proj.snapshot()
                self.assertEqual(s3["title"], "已更新")

    def test_shutdown_ev_wakes_long_polls_immediately(self):
        from labmon import agent as AG
        from labmon import projects as PJ

        with tempfile.TemporaryDirectory() as td:
            hf = Path(td) / "hosts.toml"
            hf.write_text('[[hosts]]\nid = "ag1"\ntransport = "agent"\nworker_home = "/data/labmon"\n', encoding="utf-8")
            env = {
                "LABMON_STATE": td, "LABMON_HOSTS": str(hf),
                "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1", "LABMON_LAN": "off",
            }
            with mock.patch.dict(os.environ, env):
                fixtures.add_account("boss", "admin", "test", t=1700000000, person="Alice")
                tok, _ = U.token_add("boss", "t", ["read", "project", "admin"])
                ag_tok, _ = AG.issue_token("ag1", by="boss")
                pid = "proj-sd"
                PJ.put_config(pid, f'id = "{pid}"\ntitle = "停机测试"\n', owner="boss", by="test")
                now = time.time()
                save_json(state_dir() / "snapshot.json", {
                    "generated": now, "hosts": [], "projects": [], "colors": {}, "notices": [], "wake": [],
                })
                save_json(PJ.out_dir(pid) / "snapshot.json", {
                    "id": pid, "title": "停机测试", "generated": now, "hosts": [], "lanes": [], "jobs": [], "groups": [], "alerts": [],
                })
                proj = S.Project(pid)
                srv = S.Server(("127.0.0.1", 0), [proj])
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                results: dict[str, tuple] = {}

                def run_wait():
                    t0 = time.monotonic()
                    body = json.dumps({"project": pid, "hold": 30, "session": "s-sd", "wid": "w-sd"}).encode()
                    st, hd, raw = self._req(base, "/api/wait", method="POST", tok=tok,
                                            headers={"Content-Type": "application/json"}, body=body, timeout=15)
                    results["wait"] = (st, hd, raw, time.monotonic() - t0)

                def run_agent_poll():
                    t0 = time.monotonic()
                    st, hd, raw = self._req(base, "/api/agent/poll?timeout=25", tok=ag_tok, timeout=15)
                    results["agent"] = (st, hd, raw, time.monotonic() - t0)

                try:
                    t_wait = threading.Thread(target=run_wait, daemon=True)
                    t_ag = threading.Thread(target=run_agent_poll, daemon=True)
                    t_wait.start()
                    t_ag.start()
                    # 等两个长轮询都进入服务端等待态
                    deadline = time.monotonic() + 3.0
                    while time.monotonic() < deadline:
                        if AG.is_online("ag1") and not results:
                            time.sleep(0.15)
                            break
                        time.sleep(0.05)

                    t_sd = time.monotonic()
                    srv.begin_shutdown()
                    t_wait.join(timeout=3.0)
                    t_ag.join(timeout=3.0)
                    elapsed = time.monotonic() - t_sd

                    self.assertFalse(t_wait.is_alive(), "/api/wait 应在停机时立即唤醒返回")
                    self.assertFalse(t_ag.is_alive(), "/api/agent/poll 应在停机时立即唤醒返回")
                    self.assertLess(elapsed, 2.0, f"停机唤醒耗时过长：{elapsed:.2f}s")
                    self.assertEqual(results["wait"][0], 503)
                    self.assertEqual(results["wait"][1].get("connection"), "close")
                    self.assertEqual(results["agent"][0], 503)
                    self.assertEqual(results["agent"][1].get("connection"), "close")

                    # 停机状态下新来的长轮询请求也立即回 503
                    st_w2, _, _ = self._req(base, "/api/wait", method="POST", tok=tok,
                                            headers={"Content-Type": "application/json"},
                                            body=json.dumps({"project": pid, "hold": 20}).encode(), timeout=5)
                    st_a2, _, _ = self._req(base, "/api/agent/poll?timeout=20", tok=ag_tok, timeout=5)
                    self.assertEqual(st_w2, 503)
                    self.assertEqual(st_a2, 503)
                finally:
                    srv.shutdown()
                    srv.server_close()


class ServeLazyOverview528Test(unittest.TestCase):
    """#528：总览 HTTP 轻量化视图（lite=True）裁剪 hosts[].series、近 48h occ 与 disk 明细，
    三个按需只读 ETag/304 接口（/api/host/<id>/series.json、/api/overview/occ.json、/api/disk/detail.json）
    复用 users.py 唯一权限与脱敏投影，并保持离线 file:// 导出全量零破坏。"""

    def _req(self, base, path, *, method="GET", tok=None, headers=None, body=None, timeout=10):
        hd = {"Accept-Encoding": "identity", **(headers or {})}
        if tok:
            hd["Authorization"] = f"Bearer {tok}"
        req = urllib.request.Request(base + path, data=body, method=method, headers=hd)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
        except urllib.error.HTTPError as e:
            return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()

    def _rich_snap(self, now: float) -> dict:
        """构造贴近生产结构的合成快照（含 24h series、7 天 occ 与含 units/hist 的共享盘）。"""
        ser_pub1 = [
            {"t": round(now - i * 300), "mem": 40.5, "lim": 128.0, "anon": 32.0,
             "gpu": [[12000, 24576, 85, 82], [8000, 24576, 60, 58]], "cpu": 6.4, "thr": 0.0, "nfs": 1.2, "busy": 15.0}
            for i in range(120, 0, -1)
        ]
        ser_pub2 = [
            {"t": round(now - i * 300), "mem": 22.0, "lim": 64.0, "anon": 18.0,
             "gpu": [[4000, 24576, 30, 28]], "cpu": 2.1}
            for i in range(100, 0, -1)
        ]
        ser_alice = [{"t": round(now - 600), "mem": 10.0, "lim": 32.0, "gpu": [[2000, 16384, 20, 15]]}]
        ser_colab = [{"t": round(now - 300), "mem": 8.0, "lim": 16.0, "gpu": [[1000, 16384, 10, 10]]}]
        # 7 天跨度 occ：覆盖 6 天前、3 天前、24h 前、正在跑、未来推演、无 t1 条目以及他人项目
        occ_pub1 = [
            {"p": "p-boss", "n": "old_6d", "lane": "L1", "t0": now - 6 * 86400, "t1": now - 5.8 * 86400, "g": [0], "st": "done"},
            {"p": "p-boss", "n": "old_3d", "lane": "L1", "t0": now - 3.2 * 86400, "t1": now - 3.0 * 86400, "g": [0], "st": "failed"},
            {"p": "p-boss", "n": "recent_24h", "lane": "L1", "t0": now - 26 * 3600, "t1": now - 24 * 3600, "g": [0], "st": "done"},
            {"p": "p-boss", "n": "running_now", "lane": "L1", "t0": now - 3600, "t1": now + 3600, "g": [0], "st": "run"},
            {"p": "p-boss", "n": "planned_next", "lane": "L1", "t0": now + 3600, "t1": now + 7200, "g": [0], "st": "plan"},
            {"p": "p-boss", "n": "open_no_t1", "lane": "L1", "t0": now - 5 * 86400, "t1": None, "g": [0], "st": "done"},
            {"p": "p-alice", "n": "alice_secret_recent", "lane": "秘密车道", "t0": now - 10 * 3600, "t1": now - 8 * 3600, "g": [1], "st": "done"},
            {"p": "p-alice", "n": "alice_secret_5d", "lane": "秘密车道", "t0": now - 5 * 86400, "t1": now - 4.9 * 86400, "g": [1], "st": "done"},
        ] + [
            {"p": "p-boss", "n": f"bulk_old_{i}", "lane": "L1", "t0": now - (3 + i * 0.04) * 86400,
             "t1": now - (2.9 + i * 0.04) * 86400, "g": [0], "st": "done"}
            for i in range(60)
        ]
        units_alice = [
            {"u": f"/data/alice/exp_{i}", "name": f"exp_{i}", "b": (i + 1) * 1024 ** 3, "m": round(now - i * 3600),
             "cold": i > 10, "d24": 1024 ** 2, "d7": 5 * 1024 ** 2, "s": "done"}
            for i in range(30)
        ]
        units_bob = [
            {"u": f"/data/bob/run_{i}", "name": f"run_{i}", "b": (i + 2) * 1024 ** 3, "m": round(now - i * 7200),
             "cold": False, "d24": 0, "d7": 0, "s": "done"}
            for i in range(30)
        ]
        hist = [
            [round(now - i * 3600), (1200 + i) * 1024 ** 3]
            for i in range(180)
        ]
        return {
            "generated": now,
            "lan": {"ok": True},
            "event_kinds": {"done": "跑完"},
            "event_cats": [["link", "连接"], ["op", "平台操作"]],
            "hosts": [
                {"id": "pub-1", "label": "公共机 1", "worker_up": True, "series": ser_pub1, "status": {"running": [], "waiting": []}},
                {"id": "pub-2", "label": "公共机 2", "worker_up": True, "series": ser_pub2, "status": {"running": [], "waiting": []}},
                {"id": "pub-empty", "label": "空曲线机", "worker_up": True, "series": [], "status": {"running": [], "waiting": []}},
                {"id": "ext-alice", "label": "Alice 私有", "standalone": True, "share": "private", "owner": "alice",
                 "worker_up": True, "series": ser_alice, "status": {"running": [], "waiting": []}},
                {"id": "colab-alice", "label": "Alice 云机", "ephemeral": True, "project": "p-alice",
                 "worker_up": True, "series": ser_colab, "status": {"running": [], "waiting": []}},
            ],
            "projects": [{"id": "p-boss", "title": "Boss 项目"}, {"id": "p-alice", "title": "Alice 项目"}],
            "archived": [],
            "colors": {"p-boss": "#2f6fdd", "p-alice": "#d97706"},
            "regs": [],
            "occ": {
                "pub-1": occ_pub1,
                "pub-2": [{"p": "p-boss", "n": "pub2_5d", "lane": "L2", "t0": now - 5 * 86400, "t1": now - 4.8 * 86400, "g": [0], "st": "done"}],
                "pub-empty": [{"p": "p-boss", "n": "cpu_old_4d", "lane": "CPU", "t0": now - 4 * 86400, "t1": now - 3.8 * 86400, "g": [], "st": "done"}],
                "ext-alice": [{"p": "p-alice", "n": "ext_job", "lane": "L3", "t0": now - 3600, "t1": now - 1800, "g": [0], "st": "done"}],
            },
            "disk": {
                "root": "/data", "warn_gb": 200, "eta": 14.5, "pending": 0, "scanner": "pub-1",
                "df": {"total": 2000 * 1024 ** 3, "used": 1200 * 1024 ** 3, "free": 800 * 1024 ** 3},
                "colors": {"ALICE": "#2f6fdd", "BOB": "#16a34a"},
                "alerts": [{"key": "burst:ALICE", "msg": "ALICE 涨得快"}],
                "owners_set": ["ALICE", "BOB"],
                "owners": [
                    {"name": "ALICE", "b": 400 * 1024 ** 3, "d24": 2 * 1024 ** 3, "d7": 10 * 1024 ** 3,
                     "cold": 100 * 1024 ** 3, "n": 30, "m": round(now - 3600), "t0": round(now - 10 * 86400),
                     "pending": 0, "limit": 600, "over": False, "spark": [380, 390, 400], "units": units_alice},
                    {"name": "BOB", "b": 500 * 1024 ** 3, "d24": 1 * 1024 ** 3, "d7": 4 * 1024 ** 3,
                     "cold": 50 * 1024 ** 3, "n": 30, "m": round(now - 7200), "t0": round(now - 20 * 86400),
                     "pending": 0, "limit": None, "over": False, "spark": [495, 498, 500], "units": units_bob},
                ],
                "ours": {
                    "b": 30 * 1024 ** 3,
                    "dirs": [
                        {"u": "/data/boss/p", "name": "p-boss", "b": 10 * 1024 ** 3, "p": "p-boss"},
                        {"u": "/data/alice/p", "name": "p-alice", "b": 20 * 1024 ** 3, "p": "p-alice"},
                    ],
                    "projects": {"p-boss": {"b": 10 * 1024 ** 3}, "p-alice": {"b": 20 * 1024 ** 3}},
                },
                "hist": hist,
            },
            "notices": [],
            "wake": [],
        }

    def test_lite_view_cropping_and_full_offline_compatibility(self):
        with tempfile.TemporaryDirectory() as td:
            hf = Path(td) / "hosts.toml"
            hf.write_text(
                '[[hosts]]\nid = "pub-1"\nssh = "u@203.0.113.10"\nworker_home = "/data/labmon"\nusers = ["alice"]\n\n'
                '[[hosts]]\nid = "pub-2"\nssh = "u@203.0.113.11"\nworker_home = "/data/labmon"\n\n'
                '[[hosts]]\nid = "pub-empty"\nssh = "u@203.0.113.12"\nworker_home = "/data/labmon"\n\n'
                '[[hosts]]\nid = "ext-alice"\nssh = "u@203.0.113.13"\nworker_home = "/data/labmon"\n'
                'standalone = true\nshare = "private"\nowner = "alice"\n',
                encoding="utf-8",
            )
            env = {
                "LABMON_STATE": td, "LABMON_HOSTS": str(hf),
                "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1", "LABMON_LAN": "off",
            }
            with mock.patch.dict(os.environ, env):
                fixtures.add_account("boss", "admin", "test", t=1700000000, person="BOSS")
                fixtures.add_account("alice", "user", "boss", t=1700000000, person="ALICE")
                PJ.put_config("p-boss", 'id = "p-boss"\n', owner="boss")
                PJ.put_config("p-alice", 'id = "p-alice"\n', owner="alice")
                boss = U.Ident("boss", "admin", U.ROLE_SCOPES["admin"], "session", "k1")
                alice = U.Ident("alice", "user", frozenset({"read", "project"}), "session", "k2")
                now = 1700600000.0
                snap = self._rich_snap(now)

                # 1. 默认 lite=False 完整保留 series、7 天 occ 与 disk 明细（供离线导出与旧单测）
                full_adm = U.view(boss, snap)
                self.assertNotIn("occ_days", full_adm)
                h_pub1_full = next(h for h in full_adm["hosts"] if h["id"] == "pub-1")
                self.assertEqual(len(h_pub1_full["series"]), 120)
                self.assertNotIn("series_omitted", h_pub1_full)
                self.assertIn("old_6d", [x["n"] for x in full_adm["occ"]["pub-1"]])
                self.assertEqual(len(full_adm["disk"]["hist"]), 180)
                self.assertEqual(len(full_adm["disk"]["owners"][0]["units"]), 30)
                self.assertNotIn("detail_omitted", full_adm["disk"])

                # 离线单文件 HTML 渲染同样保持全量数据，不含 HTTP 轻量化标记
                offline_html = C.render_page("overview.html", full_adm)
                self.assertNotIn('"series_omitted":true', offline_html)
                self.assertNotIn('"detail_omitted":true', offline_html)
                self.assertIn('"old_6d"', offline_html)

                # 2. lite=True（管理员）：剥离 series、48h occ、disk 明细，压缩体积显著（> 70%）
                lite_adm = U.view(boss, snap, lite=True)
                self.assertEqual(lite_adm["occ_days"], U.VIEW_LITE_OCC_DAYS)
                by_id = {h["id"]: h for h in lite_adm["hosts"]}
                self.assertEqual(set(by_id), {"pub-1", "pub-2", "pub-empty"})
                self.assertNotIn("series", by_id["pub-1"])
                self.assertTrue(by_id["pub-1"]["series_omitted"])
                self.assertNotIn("series_omitted", by_id["pub-empty"], "原本无 series 的主机不应标 series_omitted")
                self.assertTrue(by_id["pub-empty"].get("occ_cpu_omitted"), "仅有较早纯 CPU 历史的主机应标 occ_cpu_omitted 保留时间线入口")
                self.assertNotIn("occ_cpu_omitted", by_id["pub-2"], "仅 GPU 历史被裁的主机不标 occ_cpu_omitted")
                names_pub1 = [x["n"] for x in lite_adm["occ"]["pub-1"]]
                self.assertIn("recent_24h", names_pub1)
                self.assertIn("running_now", names_pub1)
                self.assertIn("planned_next", names_pub1)
                self.assertIn("open_no_t1", names_pub1)
                self.assertIn("alice_secret_recent", names_pub1, "#550 管理员在公共机近期占用保留真实任务名")
                self.assertNotIn("old_6d", names_pub1)
                self.assertNotIn("old_3d", names_pub1)
                self.assertIn("proj_meta", lite_adm)
                self.assertEqual(lite_adm["occ"]["pub-2"], [], "pub-2 仅 5 天前历史应被裁空")
                dk_adm = lite_adm["disk"]
                self.assertTrue(dk_adm["detail_omitted"])
                self.assertNotIn("hist", dk_adm)
                self.assertEqual(dk_adm["df"]["free"], 800 * 1024 ** 3)
                self.assertEqual(list(dk_adm["ours"]["projects"]), ["p-boss"])
                self.assertEqual([o["name"] for o in dk_adm["owners"]], ["ALICE", "BOB"])
                for o in dk_adm["owners"]:
                    self.assertNotIn("units", o)
                    self.assertIn("b", o)
                    self.assertIn("spark", o)

                sz_full = len(json.dumps(full_adm, ensure_ascii=False, separators=(",", ":")).encode())
                sz_lite = len(json.dumps(lite_adm, ensure_ascii=False, separators=(",", ":")).encode())
                ratio = 1.0 - sz_lite / sz_full
                self.assertGreater(ratio, 0.70, f"lite=True 载荷压缩比应 >70%，实际 {ratio:.1%} ({sz_full} -> {sz_lite})")

                # 3. lite=True（普通用户）：同样裁剪且严守个人可见边界
                lite_u = U.view(alice, snap, lite=True)
                self.assertEqual(lite_u["occ_days"], 2)
                self.assertEqual({h["id"] for h in lite_u["hosts"]}, {"pub-1", "ext-alice", "colab-alice"})
                self.assertTrue(all("series" not in h for h in lite_u["hosts"]))
                self.assertEqual([o["name"] for o in lite_u["disk"]["owners"]], ["ALICE"])
                self.assertNotIn("units", lite_u["disk"]["owners"][0])
                self.assertTrue(lite_u["disk"]["detail_omitted"])
                self.assertNotIn("hist", lite_u["disk"])

                # 4. 真实上游构造器集成断言（disk.absorb + disk.update）：确认 view_disk 与 view(lite=False) 严格等价
                from labmon import disk as DK
                G = 2 ** 30
                (Path(td) / "overview" / "fleet").mkdir(parents=True, exist_ok=True)
                save_json(Path(td) / "overview" / "fleet" / "people.json", {"BOB": {}, "ALICE": {}})
                u_item = lambda b, t: {"b": b * G, "n": 2, "m": t, "age": [b * G, 0, 0, 0, 0], "t": t, "s": 3}
                ix = {"root": "/r", "host": "pub-1", "t": now, "listed": now, "split": [],
                      "units": {"/r/bob/ckpt": u_item(80, now), "/r/alice/run": u_item(20, now), "/r/.": u_item(0, now)}}
                DK.absorb("10\n" + json.dumps(ix), now)
                real_hosts = [{"id": "pub-1", "status": {"t": now, "info": {"disk": [{"path": "/r/alice", "free": 500, "total": 1000}]}}}]
                real_dk, _ = DK.update(real_hosts, now, {"servers": [], "disk": {}})
                real_snap = {**snap, "disk": real_dk}
                self.assertEqual(U.view_disk(boss, real_snap, lite=False), U.view(boss, real_snap, lite=False)["disk"])
                self.assertEqual(U.view_disk(alice, real_snap, lite=False), U.view(alice, real_snap, lite=False)["disk"])
                real_lite_adm = U.view(boss, real_snap, lite=True)["disk"]
                self.assertTrue(real_lite_adm["detail_omitted"])
                self.assertNotIn("hist", real_lite_adm)
                self.assertTrue(all("units" not in o for o in real_lite_adm["owners"]))
                real_lite_u = U.view(alice, real_snap, lite=True)["disk"]
                self.assertEqual([o["name"] for o in real_lite_u["owners"]], ["ALICE"])
                self.assertNotIn("units", real_lite_u["owners"][0])
                self.assertTrue(real_lite_u["detail_omitted"])

    def test_lazy_endpoints_permissions_etag_invalidation_and_collect_lite(self):
        import gzip
        with tempfile.TemporaryDirectory() as td:
            hf = Path(td) / "hosts.toml"
            hf.write_text(
                '[[hosts]]\nid = "pub-1"\nssh = "u@203.0.113.10"\nworker_home = "/data/labmon"\nusers = ["alice"]\n\n'
                '[[hosts]]\nid = "pub-2"\nssh = "u@203.0.113.11"\nworker_home = "/data/labmon"\n\n'
                '[[hosts]]\nid = "pub-empty"\nssh = "u@203.0.113.12"\nworker_home = "/data/labmon"\n\n'
                '[[hosts]]\nid = "ext-alice"\nssh = "u@203.0.113.13"\nworker_home = "/data/labmon"\n'
                'standalone = true\nshare = "private"\nowner = "alice"\n',
                encoding="utf-8",
            )
            env = {
                "LABMON_STATE": td, "LABMON_HOSTS": str(hf),
                "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1", "LABMON_LAN": "off",
            }
            with mock.patch.dict(os.environ, env):
                fixtures.add_account("boss", "admin", "test", t=1700000000, person="BOSS")
                fixtures.add_account("alice", "user", "boss", t=1700000000, person="ALICE")
                fixtures.add_account("bob", "user", "boss", t=1700000000)
                fixtures.add_account("carol", "user", "boss", t=1700000000)
                tok_boss = U.token_add("boss", "t-boss", ["read", "project", "admin"])[0]
                tok_alice = U.token_add("alice", "t-alice", ["read", "project"])[0]
                tok_bob = U.token_add("bob", "t-bob", ["read"])[0]
                tok_carol = U.token_add("carol", "t-carol", ["read"])[0]
                PJ.put_config("p-boss", 'id = "p-boss"\n', owner="boss")
                PJ.put_config("p-alice", 'id = "p-alice"\n', owner="alice")

                now = 1700600000.0
                snap = self._rich_snap(now)
                snap_path = state_dir() / "snapshot.json"
                save_json(snap_path, snap)

                srv_lan = S.Server(("127.0.0.1", 0), [])
                srv_pub = S.Listener(("127.0.0.1", 0), srv_lan, "public")
                threading.Thread(target=srv_lan.serve_forever, daemon=True).start()
                threading.Thread(target=srv_pub.serve_forever, daemon=True).start()
                lan = f"http://127.0.0.1:{srv_lan.server_address[1]}"
                pub = f"http://127.0.0.1:{srv_pub.server_address[1]}"
                try:
                    # 1. 未登录一律 401
                    for ep in ("/api/host/pub-1/series.json", "/api/overview/occ.json", "/api/disk/detail.json"):
                        st, _, _ = self._req(lan, ep)
                        self.assertEqual(st, 401, f"未登录访问 {ep} 应 401")

                    # 2. /overview.json 与 POST /collect（done 与 cached）均走 lite=True
                    st_ov, _, b_ov = self._req(lan, "/overview.json", tok=tok_boss)
                    self.assertEqual(st_ov, 200)
                    ov_d = json.loads(b_ov)
                    self.assertEqual(ov_d["occ_days"], 2)
                    self.assertTrue(ov_d["disk"]["detail_omitted"])
                    self.assertTrue(next(h for h in ov_d["hosts"] if h["id"] == "pub-1")["series_omitted"])

                    hd_js = {"Content-Type": "application/json"}
                    with mock.patch.object(srv_lan.overview, "collect_now", return_value="done"):
                        st_c1, _, b_c1 = self._req(lan, "/collect", method="POST", tok=tok_boss, headers=hd_js, body=b"{}")
                        self.assertEqual(st_c1, 200)
                        c1 = json.loads(b_c1)
                        self.assertEqual(c1["occ_days"], 2)
                        self.assertTrue(c1["disk"]["detail_omitted"])
                    with mock.patch.object(srv_lan.overview, "collect_now", return_value="cached"):
                        st_c2, _, b_c2 = self._req(lan, "/collect", method="POST", tok=tok_boss, headers=hd_js, body=b"{}")
                        self.assertEqual(st_c2, 200)
                        c2 = json.loads(b_c2)
                        self.assertTrue(c2["cached"])
                        self.assertEqual(c2["occ_days"], 2)
                        self.assertTrue(c2["disk"]["detail_omitted"])
                        self.assertTrue(next(h for h in c2["hosts"] if h["id"] == "pub-1")["series_omitted"])

                    # 3. GET /api/host/<id>/series.json：权限隔离 + 防枚举统一 404 + 公网可读
                    st, hd_s, b_s = self._req(pub, "/api/host/pub-1/series.json", tok=tok_boss)
                    self.assertEqual(st, 200)
                    self.assertEqual(hd_s.get("cache-control"), "private, no-cache")
                    et_s = hd_s.get("etag")
                    self.assertTrue(et_s and et_s.startswith('"'))
                    ds = json.loads(b_s)
                    self.assertEqual(ds["id"], "pub-1")
                    self.assertEqual(len(ds["series"]), 120)
                    self.assertEqual(ds["generated"], now)
                    # 管理员不可见他人私有主机与临时云主机，且与不存在主机同样返回 404
                    for hidden in ("ext-alice", "colab-alice", "no-such-host"):
                        st_h, _, _ = self._req(lan, f"/api/host/{hidden}/series.json", tok=tok_boss)
                        self.assertEqual(st_h, 404, f"管理员访问 {hidden} 应统一 404")
                    # 普通用户 alice 可见 pub-1、ext-alice、colab-alice；不可见 pub-2
                    for vis in ("pub-1", "ext-alice", "colab-alice"):
                        st_a, _, b_a = self._req(pub, f"/api/host/{vis}/series.json", tok=tok_alice)
                        self.assertEqual(st_a, 200, f"alice 应可见 {vis}")
                        self.assertGreaterEqual(len(json.loads(b_a)["series"]), 1)
                    self.assertEqual(self._req(lan, "/api/host/pub-2/series.json", tok=tok_alice)[0], 404)
                    # 普通用户 bob 对 pub-1 与 ext-alice 均 404
                    self.assertEqual(self._req(lan, "/api/host/pub-1/series.json", tok=tok_bob)[0], 404)
                    self.assertEqual(self._req(lan, "/api/host/ext-alice/series.json", tok=tok_bob)[0], 404)

                    # 4. GET /api/overview/occ.json?days=N：参数钳位、脱敏隔离与公网可读
                    st_o7, hd_o7, b_o7 = self._req(pub, "/api/overview/occ.json", tok=tok_boss)
                    self.assertEqual(st_o7, 200)
                    self.assertEqual(hd_o7.get("cache-control"), "private, no-cache")
                    et_o7 = hd_o7.get("etag")
                    do7 = json.loads(b_o7)
                    self.assertEqual(do7["days"], 7.0)
                    self.assertEqual(set(do7["occ"]), {"pub-1", "pub-2", "pub-empty"})
                    self.assertIn("old_6d", [x["n"] for x in do7["occ"]["pub-1"]])
                    self.assertIn("alice_secret_5d", [x["n"] for x in do7["occ"]["pub-1"]], "#550 管理员在公共机 7 天占用保留真实他人任务名")
                    self.assertNotIn("他人占用", [x["n"] for x in do7["occ"]["pub-1"]])
                    # days 钳位：0→1、99→7、NaN/abc/inf→7、3.5→3.5
                    self.assertEqual(json.loads(self._req(lan, "/api/overview/occ.json?days=0", tok=tok_boss)[2])["days"], 1.0)
                    self.assertEqual(json.loads(self._req(lan, "/api/overview/occ.json?days=99", tok=tok_boss)[2])["days"], 7.0)
                    for bad in ("NaN", "inf", "-inf", "abc"):
                        self.assertEqual(json.loads(self._req(lan, f"/api/overview/occ.json?days={bad}", tok=tok_boss)[2])["days"], 7.0)
                    d35 = json.loads(self._req(lan, "/api/overview/occ.json?days=3.5", tok=tok_boss)[2])
                    self.assertEqual(d35["days"], 3.5)
                    n35 = [x["n"] for x in d35["occ"]["pub-1"]]
                    self.assertIn("old_3d", n35)
                    self.assertNotIn("old_6d", n35)
                    # alice 只见 pub-1 与 ext-alice，不见 pub-2，且 pub-1 中 boss 项目被脱敏
                    da_occ = json.loads(self._req(lan, "/api/overview/occ.json?days=7", tok=tok_alice)[2])
                    self.assertEqual(set(da_occ["occ"]), {"pub-1", "ext-alice"})
                    self.assertIn("alice_secret_5d", [x["n"] for x in da_occ["occ"]["pub-1"]])
                    self.assertNotIn("old_6d", [x["n"] for x in da_occ["occ"]["pub-1"]])

                    # 5. GET /api/disk/detail.json：管理员全量 vs 普通用户仅本人 person_storage
                    st_da, hd_da, b_da = self._req(pub, "/api/disk/detail.json", tok=tok_boss)
                    self.assertEqual(st_da, 200)
                    self.assertEqual(hd_da.get("cache-control"), "private, no-cache")
                    et_da = hd_da.get("etag")
                    dk_a = json.loads(b_da)["disk"]
                    self.assertNotIn("detail_omitted", dk_a)
                    self.assertEqual(len(dk_a["hist"]), 180)
                    self.assertEqual([o["name"] for o in dk_a["owners"]], ["ALICE", "BOB"])
                    self.assertEqual(len(dk_a["owners"][0]["units"]), 30)
                    self.assertEqual(list(dk_a["ours"]["projects"]), ["p-boss"])

                    st_du, _, b_du = self._req(pub, "/api/disk/detail.json", tok=tok_alice)
                    self.assertEqual(st_du, 200)
                    dk_u = json.loads(b_du)["disk"]
                    self.assertNotIn("detail_omitted", dk_u)
                    self.assertEqual([o["name"] for o in dk_u["owners"]], ["ALICE"])
                    self.assertEqual(len(dk_u["owners"][0]["units"]), 30)
                    self.assertEqual(len(dk_u["hist"]), 180)
                    self.assertNotIn("BOB", b_du.decode("utf-8"))
                    # bob 按账号名匹配本人 BOB，绝不泄露 ALICE；carol 无对应人员名，owners 为空且不泄露任何人目录明细
                    st_db, _, b_db = self._req(lan, "/api/disk/detail.json", tok=tok_bob)
                    self.assertEqual(st_db, 200)
                    self.assertEqual([o["name"] for o in json.loads(b_db)["disk"]["owners"]], ["BOB"])
                    self.assertNotIn("ALICE", b_db.decode("utf-8"))
                    st_dc, _, b_dc = self._req(lan, "/api/disk/detail.json", tok=tok_carol)
                    self.assertEqual(st_dc, 200)
                    self.assertEqual(json.loads(b_dc)["disk"]["owners"], [])
                    self.assertNotIn("ALICE", b_dc.decode("utf-8"))
                    self.assertNotIn("BOB", b_dc.decode("utf-8"))

                    # 6. 强 ETag / 304 命中 LRU 缓存（绝不重算 view_*）+ gzip 独立 ETag
                    # （前序测试中多账号令牌首次使用触发了 users.json seen 落盘，此处预热 boss 稳定签名）
                    et_s = self._req(lan, "/api/host/pub-1/series.json", tok=tok_boss)[1].get("etag")
                    et_o7 = self._req(lan, "/api/overview/occ.json?days=7", tok=tok_boss)[1].get("etag")
                    et_da = self._req(lan, "/api/disk/detail.json", tok=tok_boss)[1].get("etag")
                    with mock.patch.object(U, "view_host_series", side_effect=AssertionError("命中缓存不应重算")), \
                            mock.patch.object(U, "view_occ", side_effect=AssertionError("命中缓存不应重算")), \
                            mock.patch.object(U, "view_disk", side_effect=AssertionError("命中缓存不应重算")):
                        self.assertEqual(self._req(lan, "/api/host/pub-1/series.json", tok=tok_boss,
                                                   headers={"If-None-Match": et_s})[0], 304)
                        self.assertEqual(self._req(lan, "/api/overview/occ.json?days=7", tok=tok_boss,
                                                   headers={"If-None-Match": et_o7})[0], 304)
                        self.assertEqual(self._req(lan, "/api/disk/detail.json", tok=tok_boss,
                                                   headers={"If-None-Match": et_da})[0], 304)
                        st_gz, hd_gz, b_gz = self._req(lan, "/api/disk/detail.json", tok=tok_boss,
                                                       headers={"Accept-Encoding": "gzip"})
                        self.assertEqual(st_gz, 200)
                        self.assertEqual(hd_gz.get("content-encoding"), "gzip")
                        et_gz = hd_gz.get("etag")
                        self.assertTrue(et_gz and et_gz.endswith('-gzip"'))
                        self.assertEqual(len(json.loads(gzip.decompress(b_gz))["disk"]["hist"]), 180)
                        self.assertEqual(self._req(lan, "/api/disk/detail.json", tok=tok_boss,
                                                   headers={"Accept-Encoding": "gzip", "If-None-Match": et_gz})[0], 304)

                    # 7. snapshot.json 与 hosts.toml 更新后缓存自动失效，旧 ETag 返回 200 新数据
                    snap2 = json.loads(json.dumps(snap))
                    snap2["generated"] = now + 60
                    snap2["hosts"][0]["series"].append({"t": round(now + 60), "mem": 50.0, "lim": 128.0, "gpu": [[1000, 24576, 10, 10]]})
                    save_json(snap_path, snap2)
                    st_s2, hd_s2, b_s2 = self._req(lan, "/api/host/pub-1/series.json", tok=tok_boss,
                                                   headers={"If-None-Match": et_s})
                    self.assertEqual(st_s2, 200)
                    self.assertNotEqual(hd_s2.get("etag"), et_s)
                    self.assertEqual(len(json.loads(b_s2)["series"]), 121)
                    # hosts.toml 授予 bob 对 pub-1 的权限后，bob 立即可见 pub-1 的 series 与 occ
                    hf.write_text(hf.read_text(encoding="utf-8").replace('users = ["alice"]', 'users = ["alice", "bob"]'), encoding="utf-8")
                    self.assertEqual(self._req(lan, "/api/host/pub-1/series.json", tok=tok_bob)[0], 200)
                    bob_occ = json.loads(self._req(lan, "/api/overview/occ.json?days=7", tok=tok_bob)[2])
                    self.assertIn("pub-1", bob_occ["occ"])

                    # 8. 无 snapshot.json 时 3 个按需接口统一回 503
                    snap_path.unlink()
                    for ep in ("/api/host/pub-1/series.json", "/api/overview/occ.json", "/api/disk/detail.json"):
                        self.assertEqual(self._req(lan, ep, tok=tok_boss)[0], 503, f"缺快照时 {ep} 应 503")
                finally:
                    srv_pub.shutdown()
                    srv_pub.server_close()
                    srv_lan.shutdown()
                    srv_lan.server_close()

    def test_admin_user_no_cache_cross_contamination_550(self):
        """#550：同进程同快照 HTTP 端到端双向防串缓存与防污染回归（先管理员后普通用户 + 先普通用户后管理员）：
        - 管理员在 /overview.json、/api/overview/occ.json、pool、sched 中均看到公共/池主机他人项目细节与 proj_meta；
        - 紧接着请求的普通用户在 /overview.json、/api/overview/occ.json、pool、sched 中绝对不含任何他人项目 ID/标题/任务名/proj_meta；
        - 进程内共享 state.snapshot() 全程零原地修改。"""
        import copy
        from labmon import state as ST
        now = time.time()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hf = root / "hosts.toml"
            hf.write_text(
                '[[hosts]]\nid = "pool-1"\nssh = "u@192.0.2.1"\nworker_home = "/data/labmon"\n\n'
                '[[hosts]]\nid = "ext-bob"\nssh = "u@203.0.113.20"\nstandalone = true\nshare = "private"\nowner = "bob"\nusers = ["bob"]\n\n'
                '[pools.a100]\nlabel = "A100 池"\nhosts = ["pool-1"]\nmembers = ["alice", "bob"]\n',
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"LABMON_STATE": str(root / "state"), "LABMON_HOSTS": str(hf)}):
                S._OVERVIEW_CACHE.clear()
                S._OVERVIEW_OCC_CACHE.clear()
                fixtures.add_account("boss", "admin", "local", person="OWNER")
                fixtures.add_account("alice", "user", "boss", person="ALICE")
                fixtures.add_account("bob", "user", "boss", person="BOB")
                tok_boss, _ = U.token_add("boss", "t-boss", ["admin"])
                tok_alice, _ = U.token_add("alice", "t-alice", ["read", "project"])
                tok_bob, _ = U.token_add("bob", "t-bob", ["read", "project"])
                PJ.put_config("p-boss", 'id = "p-boss"\ntitle = "老板实验"\n', owner="boss")
                PJ.put_config("p-alice", 'id = "p-alice"\ntitle = "爱丽丝视觉"\n', owner="alice")
                PJ.put_config("p-bob", 'id = "p-bob"\ntitle = "鲍勃语音"\n', owner="bob")
                snap = {
                    "generated": now, "lan": {"ok": True},
                    "hosts": [
                        {
                            "id": "pool-1", "label": "池机 1", "worker_up": True, "pool_id": "a100",
                            "status": {
                                "running": [
                                    {"project": "p-boss", "name": "boss_run", "gpus": ["G0"]},
                                    {"project": "p-alice", "name": "alice_secret_run", "gpus": ["G1"]},
                                ],
                                "waiting": [{"project": "p-bob", "name": "bob_secret_wait", "why": "等卡"}],
                                "share": {"use": {"p-boss": 3.0, "p-alice": 7.0, "p-bob": 5.0},
                                          "weight": {"p-boss": 1, "p-alice": 1, "p-bob": 1},
                                          "run": [["p-boss", 1.0], ["p-alice", 1.0]], "wait_cap_min": 30, "half_life_h": 24},
                            },
                        },
                        {"id": "ext-bob", "label": "鲍勃私有机", "standalone": True, "share": "private", "owner": "bob",
                         "status": {"running": [{"project": "p-bob", "name": "bob_priv_only", "gpus": ["G0"]}]}},
                    ],
                    "projects": [
                        {"id": "p-boss", "title": "老板实验", "owner": "boss"},
                        {"id": "p-alice", "title": "爱丽丝视觉", "owner": "alice"},
                        {"id": "p-bob", "title": "鲍勃语音", "owner": "bob"},
                    ],
                    "colors": {"p-boss": "#111", "p-alice": "#222", "p-bob": "#333"},
                    "occ": {
                        "pool-1": [
                            {"p": "p-boss", "n": "boss_run", "lane": "L0", "t0": now - 600, "t1": now + 600, "g": [0], "st": "run"},
                            {"p": "p-alice", "n": "alice_secret_run", "lane": "L1", "t0": now - 600, "t1": now + 600, "g": [1], "st": "run"},
                            {"p": "p-bob", "n": "bob_old_5d", "lane": "L2", "t0": now - 5 * 86400 - 300, "t1": now - 5 * 86400, "g": [1], "st": "done"},
                        ],
                        "ext-bob": [{"p": "p-bob", "n": "bob_priv_only", "lane": "LP", "t0": now - 600, "t1": now + 600, "g": [0], "st": "run"}],
                    },
                    "sched": {
                        "cap_min": 30, "hl_h": 24, "use_sum": 15.0,
                        "projects": [
                            {"id": "p-boss", "person": "OWNER", "pk": "pk-boss", "pw": 1, "w": 1, "use": 3.0, "cards": 1},
                            {"id": "p-alice", "person": "ALICE", "pk": "pk-alice", "pw": 1, "w": 1, "use": 7.0, "cards": 1},
                            {"id": "p-bob", "person": "BOB", "pk": "pk-bob", "pw": 1, "w": 1, "use": 5.0, "cards": 0, "queued": 1},
                        ],
                    },
                    "pool": {
                        "pools": [{"id": "a100", "host_id": "pool:a100", "members": ["alice", "bob"],
                                   "queue": {"lists": 2, "claims": {}, "backlog": 3}}],
                    },
                }
                snap_path = S.state_dir() / "snapshot.json"
                save_json(snap_path, snap)
                srv = S.Server(("127.0.0.1", 0), [], S.Overview([]))
                th = threading.Thread(target=srv.serve_forever, daemon=True)
                th.start()
                base = f"http://127.0.0.1:{srv.server_address[1]}"
                try:
                    orig = copy.deepcopy(ST.snapshot())
                    # 顺序 A：先管理员，紧接着普通用户 alice
                    ov_a = json.loads(self._req(base, "/overview.json", tok=tok_boss)[2])
                    occ_a = json.loads(self._req(base, "/api/overview/occ.json?days=7", tok=tok_boss)[2])
                    ov_u = json.loads(self._req(base, "/overview.json", tok=tok_alice)[2])
                    occ_u = json.loads(self._req(base, "/api/overview/occ.json?days=7", tok=tok_alice)[2])
                    # 顺序 B：先普通用户 bob，紧接着管理员（命中缓存或独立缓存）
                    ov_b = json.loads(self._req(base, "/overview.json", tok=tok_bob)[2])
                    occ_b = json.loads(self._req(base, "/api/overview/occ.json?days=7", tok=tok_bob)[2])
                    ov_a2 = json.loads(self._req(base, "/overview.json", tok=tok_boss)[2])
                    occ_a2 = json.loads(self._req(base, "/api/overview/occ.json?days=7", tok=tok_boss)[2])

                    # 原始共享 snapshot 零原地修改
                    self.assertEqual(ST.snapshot(), orig)

                    # 管理员断言（两次请求一致）
                    for ov, occ in ((ov_a, occ_a), (ov_a2, occ_a2)):
                        self.assertEqual([h["id"] for h in ov["hosts"]], ["pool-1"])
                        self.assertEqual([p["id"] for p in ov["projects"]], ["p-boss"])
                        self.assertEqual(ov["proj_meta"]["p-alice"], {"title": "爱丽丝视觉", "person": "ALICE"})
                        self.assertEqual(ov["proj_meta"]["p-bob"], {"title": "鲍勃语音", "person": "BOB"})
                        self.assertEqual(ov["pool"]["pools"][0]["members"], ["alice", "bob"])
                        self.assertEqual([p["id"] for p in ov["sched"]["projects"]], ["p-boss", "p-alice", "p-bob"])
                        self.assertIn("alice_secret_run", [x["n"] for x in ov["occ"]["pool-1"]])
                        self.assertIn("bob_old_5d", [x["n"] for x in occ["occ"]["pool-1"]])
                        self.assertNotIn("bob_priv_only", json.dumps(ov, ensure_ascii=False))

                    # 普通用户 alice 断言（紧接管理员请求后零泄露、无 proj_meta）
                    self.assertNotIn("proj_meta", ov_u)
                    self.assertEqual(ov_u["pool"]["pools"][0]["queue"]["lists"], 2)
                    self.assertNotIn("members", ov_u["pool"]["pools"][0])
                    self.assertEqual([p["id"] for p in ov_u["sched"]["projects"]], ["p-alice"])
                    dump_u = json.dumps({"ov": ov_u, "occ": occ_u}, ensure_ascii=False)
                    for leak in ("p-boss", "老板实验", "boss_run", "p-bob", "鲍勃语音", "bob_secret_wait", "bob_old_5d", "bob_priv_only", "ext-bob", "proj_meta"):
                        self.assertNotIn(leak, dump_u, f"普通用户 alice 绝不可收到 {leak}")

                    # 普通用户 bob 断言（反向请求零泄露、无 proj_meta）
                    self.assertNotIn("proj_meta", ov_b)
                    self.assertEqual(ov_b["pool"]["pools"][0]["queue"]["backlog"], 3)
                    self.assertEqual([p["id"] for p in ov_b["sched"]["projects"]], ["p-bob"])
                    dump_b = json.dumps({"ov": ov_b, "occ": occ_b}, ensure_ascii=False)
                    for leak in ("p-boss", "老板实验", "boss_run", "p-alice", "爱丽丝视觉", "alice_secret_run", "proj_meta"):
                        self.assertNotIn(leak, dump_b, f"普通用户 bob 绝不可收到 {leak}")
                finally:
                    srv.shutdown()
                    srv.server_close()


class ServeMemCache530Test(unittest.TestCase):
    """#530：响应缓存逻辑键原地覆写、_pack_response 单存 gz + _packed_raw、移除 _EVENTS_CACHE、
    Server.sync() 清理已退出 leaving、disk.view() 签名缓存与深拷贝防污染。"""

    def _req(self, base, path, *, method="GET", tok=None, headers=None, body=None, timeout=10):
        hd = {"Accept-Encoding": "identity", **(headers or {})}
        if tok:
            hd["Authorization"] = f"Bearer {tok}"
        req = urllib.request.Request(base + path, data=body, method=method, headers=hd)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
        except urllib.error.HTTPError as e:
            return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()

    def test_pack_response_gz_only_and_packed_raw(self):
        """#530：_pack_response 对大响应仅常驻 gz（raw=None），小响应仅常驻 raw，_packed_raw 逐字节一致。"""
        import gzip
        from labmon import serve as SV

        small = b'{"ok":true}'
        ps = SV._pack_response(small)
        self.assertEqual(ps[0], small)
        self.assertIsNone(ps[1])
        self.assertIsNone(ps[3])
        self.assertEqual(SV._packed_raw(ps), small)

        big = ("{\"pad\":\"" + "内存缓存回归测试" * 300 + "\"}").encode("utf-8")
        self.assertGreaterEqual(len(big), SV.GZIP_MIN_BYTES)
        pb = SV._pack_response(big)
        self.assertIsNone(pb[0], "大响应不应常驻未压缩 raw 字节")
        self.assertIsNotNone(pb[1])
        self.assertTrue(pb[2].startswith('"') and pb[3] and pb[3].endswith('-gzip"'))
        self.assertEqual(SV._packed_raw(pb), big)
        self.assertEqual(gzip.decompress(pb[1]), big)

    def test_response_caches_overwrite_in_place_and_gz_zero_decompress(self):
        """#530：多轮 snap_sig/ps_sig/rec_sig 变化后各响应缓存槽位原地覆写不增长；
        移除 _EVENTS_CACHE；304 与 gzip 200 零解压，非 gzip 200 逐字节一致，且多用户/内公网隔离。"""
        import gzip
        from labmon import projects as PJ, records as RC, serve as SV

        self.assertFalse(hasattr(SV, "_EVENTS_CACHE"), "_EVENTS_CACHE 应已彻底移除")

        with tempfile.TemporaryDirectory() as td:
            hf = Path(td) / "hosts.toml"
            hf.write_text(
                '[[hosts]]\nid = "pub-1"\nssh = "u@203.0.113.10"\nworker_home = "/data/labmon"\nusers = ["alice"]\n',
                encoding="utf-8",
            )
            env = {
                "LABMON_STATE": td, "LABMON_HOSTS": str(hf),
                "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1", "LABMON_LAN": "off",
            }
            with mock.patch.dict(os.environ, env):
                fixtures.add_account("boss", "admin", "test", t=1700000000, person="Boss")
                fixtures.add_account("alice", "user", "test", t=1700000001, person="Alice")
                tok_boss = U.token_add("boss", "admin-tok", ["read", "project", "admin"])[0]
                tok_alice = U.token_add("alice", "alice-tok", ["read", "project"])[0]

                # 登记项目 pa 并写初始项目快照（>= 1 KiB 触发单存 gz）
                pdir = PJ.root() / "pa"
                pdir.mkdir(parents=True, exist_ok=True)
                (pdir / "monitor.toml").write_text('id = "pa"\ntitle = "项目A"\n', encoding="utf-8")
                save_json(pdir / "meta.json", {"since": 1700000000, "owner": "alice"})
                proj = SV.Project("pa")

                now = time.time()
                snap_path = Path(td) / "overview" / "snapshot.json"
                psnap_path = proj.out / "snapshot.json"

                def write_round(i: int):
                    series = [{"t": round(now - (40 - k) * 60), "mem": 10.0 + i, "lim": 64.0, "gpu": [[1000, 24576, 10, 10]]} for k in range(40)]
                    occ = [{"p": "pa", "n": f"j{i}-{k}", "t0": now - 3600 + k * 10, "t1": now - 3500 + k * 10, "g": [0], "st": "done"} for k in range(25)]
                    snap = {
                        "generated": now + i * 60,
                        "lan": False,
                        "hosts": [{"id": "pub-1", "label": "pub-1", "series": series, "status": {"t": now + i * 60, "info": {"gpus": [{"i": 0, "uuid": "GPU-0"}]}}}],
                        "projects": [{"id": "pa", "title": "项目A", "lanes": []}],
                        "occ": {"pub-1": occ},
                        "colors": {"pa": "#3b82f6"},
                        "disk": {
                            "root": "/r", "df": {"total": 1000, "used": 200 + i, "free": 800 - i, "t": now + i * 60},
                            "owners": [{"name": "Alice", "person": True, "public": False, "b": 200 + i,
                                        "units": [{"u": f"alice/d{k}", "b": 10 + k} for k in range(25)], "spark": []}],
                            "hist": [[round(now - k * 3600), 100 + k + i] for k in range(40)],
                            "alerts": [],
                        },
                    }
                    save_json(snap_path, snap)
                    psnap = {
                        "schema": 1, "id": "pa", "title": f"项目A-{i}", "generated": now + i * 60,
                        "hosts": [{"id": "pub-1", "label": "pub-1"}], "lanes": [], "jobs": [{"id": f"j{i}-{k}", "status": "done"} for k in range(30)],
                        "groups": [], "alerts": [], "markers": {},
                    }
                    save_json(psnap_path, psnap)
                    RC.log_events([{"kind": "config", "host": "pub-1", "project": "pa", "msg": f"轮次-{i}-" + "日志" * 30}], t=now + i * 60)

                srv_lan = SV.Server(("127.0.0.1", 0), projects=[proj])
                srv_pub = SV.Listener(("127.0.0.1", 0), srv_lan, "public")
                lan = f"http://127.0.0.1:{srv_lan.server_address[1]}"
                pub = f"http://127.0.0.1:{srv_pub.server_address[1]}"
                threading.Thread(target=srv_lan.serve_forever, daemon=True).start()
                threading.Thread(target=srv_pub.serve_forever, daemon=True).start()

                all_caches = (
                    SV._OVERVIEW_CACHE, SV._PROJ_SNAP_CACHE, SV._HTML_CACHE, SV._RECORDS_CACHE,
                    SV._EVENTS_RESP_CACHE, SV._HOST_SERIES_CACHE, SV._OVERVIEW_OCC_CACHE, SV._DISK_DETAIL_CACHE,
                )
                try:
                    with SV._RESP_CACHE_LOCK:
                        for c in all_caches:
                            c.clear()

                    # 连续 5 轮采集（每轮 snap_sig / ps_sig / rec_sig 均变化）：所有单用户单路由缓存 len 恒保持为 1（_HTML_CACHE 覆盖 / 与 /p/pa/ 恒为 2）
                    for r in range(5):
                        write_round(r)
                        self.assertEqual(self._req(lan, "/overview.json", tok=tok_boss)[0], 200)
                        self.assertEqual(self._req(lan, "/", tok=tok_boss)[0], 200)
                        self.assertEqual(self._req(lan, "/p/pa/", tok=tok_boss)[0], 200)
                        self.assertEqual(self._req(lan, "/p/pa/snapshot.json", tok=tok_boss)[0], 200)
                        self.assertEqual(self._req(lan, "/p/pa/events.json?days=7", tok=tok_boss)[0], 200)
                        self.assertEqual(self._req(lan, "/records.json?limit=50", tok=tok_boss)[0], 200)
                        self.assertEqual(self._req(lan, "/api/overview/occ.json?days=7", tok=tok_boss)[0], 200)
                        self.assertEqual(self._req(lan, "/api/disk/detail.json", tok=tok_boss)[0], 200)
                        self.assertEqual(self._req(lan, "/api/host/pub-1/series.json", tok=tok_boss)[0], 200)

                    with SV._RESP_CACHE_LOCK:
                        self.assertEqual(len(SV._OVERVIEW_CACHE), 1)
                        self.assertEqual(len(SV._PROJ_SNAP_CACHE), 1)
                        self.assertEqual(len(SV._HTML_CACHE), 2)   # overview + page
                        self.assertEqual(len(SV._RECORDS_CACHE), 1)
                        self.assertEqual(len(SV._EVENTS_RESP_CACHE), 1)
                        self.assertEqual(len(SV._HOST_SERIES_CACHE), 1)
                        self.assertEqual(len(SV._OVERVIEW_OCC_CACHE), 1)
                        self.assertEqual(len(SV._DISK_DETAIL_CACHE), 1)
                        # 验证大响应在缓存中确实仅存 gz（raw=None）
                        ov_packed = next(iter(SV._OVERVIEW_CACHE.values()))[1]
                        self.assertIsNone(ov_packed[0])
                        self.assertIsNotNone(ov_packed[1])

                    # 验证 304 零解压、gzip 200 零解压、非 gzip 200 逐字节一致
                    st_gz, hd_gz, b_gz = self._req(lan, "/overview.json", tok=tok_boss, headers={"Accept-Encoding": "gzip"})
                    self.assertEqual(st_gz, 200)
                    self.assertEqual(hd_gz.get("content-encoding"), "gzip")
                    expected_raw = gzip.decompress(b_gz)
                    etag_gz = hd_gz["etag"]

                    st_id, hd_id, b_id = self._req(lan, "/overview.json", tok=tok_boss, headers={"Accept-Encoding": "identity"})
                    self.assertEqual(st_id, 200)
                    self.assertEqual(b_id, expected_raw)
                    etag_raw = hd_id["etag"]

                    with mock.patch.object(SV.gzip, "decompress", side_effect=AssertionError("304 与 gzip 200 不得触发解压")):
                        self.assertEqual(self._req(lan, "/overview.json", tok=tok_boss,
                                                   headers={"Accept-Encoding": "gzip", "If-None-Match": etag_gz})[0], 304)
                        self.assertEqual(self._req(lan, "/overview.json", tok=tok_boss,
                                                   headers={"Accept-Encoding": "identity", "If-None-Match": etag_raw})[0], 304)
                        st_gz2, _, b_gz2 = self._req(lan, "/overview.json", tok=tok_boss, headers={"Accept-Encoding": "gzip"})
                        self.assertEqual(st_gz2, 200)
                        self.assertEqual(b_gz2, b_gz)

                    # 多用户隔离与内/公网入口 HTML 隔离
                    st_al, _, b_al = self._req(lan, "/overview.json", tok=tok_alice)
                    self.assertEqual(st_al, 200)
                    self.assertNotEqual(b_al, b_id)
                    st_pub, _, b_pub = self._req(pub, "/", tok=tok_boss)
                    st_lan, _, b_lan = self._req(lan, "/", tok=tok_boss)
                    self.assertEqual((st_pub, st_lan), (200, 200))
                    self.assertIn(b'"entry": "public"', b_pub)
                    self.assertIn(b'"entry": "lan"', b_lan)
                    with SV._RESP_CACHE_LOCK:
                        self.assertEqual(len(SV._OVERVIEW_CACHE), 2)   # boss + alice
                        self.assertEqual(len(SV._HTML_CACHE), 3)       # boss-lan-ov + boss-lan-page + boss-pub-ov
                finally:
                    srv_pub.shutdown()
                    srv_pub.server_close()
                    srv_lan.shutdown()
                    srv_lan.server_close()

    def test_server_sync_cleans_dead_leaving_projects(self):
        """#530：Server.sync() 自动清理 self.leaving 中 not p.alive 的已退出项目引用，保留仍在收尾的线程。"""
        from labmon import serve as SV

        with tempfile.TemporaryDirectory() as td:
            hf = Path(td) / "hosts.toml"
            hf.write_text("", encoding="utf-8")
            env = {
                "LABMON_STATE": td, "LABMON_HOSTS": str(hf),
                "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1", "LABMON_LAN": "off",
            }
            with mock.patch.dict(os.environ, env):
                srv = SV.Server(("127.0.0.1", 0))
                try:
                    dead_p = SV._Collector()
                    dead_p.alive = False
                    live_p = SV._Collector()
                    live_p.alive = True
                    srv.leaving["p-dead"] = dead_p
                    srv.leaving["p-live"] = live_p
                    srv.sync()
                    self.assertNotIn("p-dead", srv.leaving)
                    self.assertIn("p-live", srv.leaving)
                finally:
                    srv.server_close()

    def test_disk_view_sig_cache_invalidation_and_deep_safety(self):
        """#530：disk.view() 按输入文件 file_sig 缓存轻量聚合结果、返回深拷贝防污染、输入变化即失效且不把 scans/hours 钉入 _ROWS_CACHE。"""
        from labmon import disk as DK, state as ST

        G = 2 ** 30
        with tempfile.TemporaryDirectory() as td:
            hf = Path(td) / "hosts.toml"
            hf.write_text('[[hosts]]\nid = "h"\ndata_root = "/r/alice"\n', encoding="utf-8")
            env = {
                "LABMON_STATE": td, "LABMON_HOSTS": str(hf),
                "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1", "LABMON_LAN": "off",
            }
            with mock.patch.dict(os.environ, env):
                with ST._ROWS_CACHE_LOCK:
                    ST._ROWS_CACHE.clear()
                with DK._VIEW_CACHE_LOCK:
                    DK._VIEW_CACHE.clear()
                t0 = 1_800_000_000
                (Path(td) / "overview" / "fleet").mkdir(parents=True)
                save_json(Path(td) / "overview" / "fleet" / "people.json", {"ALICE": {}})
                cfg = {"servers": [], "disk": {}}
                u = lambda b, t: {"b": b * G, "n": 2, "m": t, "age": [b * G, 0, 0, 0, 0], "t": t, "s": 1}
                ix1 = {"root": "/r", "host": "h", "t": t0, "listed": t0, "split": [], "units": {"/r/alice/a": u(50, t0)}}
                DK.absorb("1\n" + json.dumps(ix1), t0)
                hosts = [{"id": "h", "status": {"t": t0, "info": {"disk": [{"path": "/r/alice", "free": 500, "total": 1000}]}}}]

                v1 = DK.view(hosts, t0, cfg)
                self.assertEqual(round(v1["owners"][0]["b"] / G), 50)
                # scans.jsonl / hours.jsonl 不得进入 _ROWS_CACHE
                with ST._ROWS_CACHE_LOCK:
                    self.assertEqual(len(ST._ROWS_CACHE), 0)

                # 同输入二次调用命中 _VIEW_CACHE（不再扫描 _series）
                with mock.patch.object(DK, "_series", side_effect=AssertionError("命中 disk._VIEW_CACHE 不应重扫 scans.jsonl")):
                    v2 = DK.view(hosts, t0, cfg)
                self.assertEqual(round(v2["owners"][0]["b"] / G), 50)

                # 深拷贝防污染：修改嵌套 list/dict 不影响缓存
                v2["owners"][0]["b"] = 0
                v2["owners"][0]["units"][0]["b"] = 0
                v2["owners"].clear()
                v3 = DK.view(hosts, t0, cfg)
                self.assertEqual(round(v3["owners"][0]["b"] / G), 50)
                self.assertEqual(round(v3["owners"][0]["units"][0]["b"] / G), 50)

                # 输入变化（index/scans 更新或 owners.json 改归属）立即失效并原地覆写同一逻辑键
                ix2 = {**ix1, "t": t0 + 600, "listed": t0 + 600, "units": {"/r/alice/a": u(80, t0 + 600)}}
                DK.absorb("2\n" + json.dumps(ix2), t0 + 600)
                v4 = DK.view(hosts, t0, cfg)
                self.assertEqual(round(v4["owners"][0]["b"] / G), 80)
                DK.set_owner("alice", "公共")
                v5 = DK.view(hosts, t0, cfg)
                self.assertEqual(v5["owners"][0]["name"], "公共")
                with DK._VIEW_CACHE_LOCK:
                    self.assertEqual(len(DK._VIEW_CACHE), 1)
                with ST._ROWS_CACHE_LOCK:
                    self.assertNotIn(str(DK._f("scans.jsonl")), ST._ROWS_CACHE)
                    self.assertNotIn(str(DK._f("hours.jsonl")), ST._ROWS_CACHE)


class UiVersionHeader559Test(unittest.TestCase):
    """#559：前端版本指纹（12 位短哈希）、已登录响应头 X-Labmon-UI-Version（含 304）与首屏 meta 基准。"""

    def _req(self, base: str, path: str, *, method: str = "GET", tok: str | None = None,
             cookie: str | None = None, headers: dict | None = None, body: dict | None = None):
        hd = dict(headers or {})
        if tok:
            hd["Authorization"] = "Bearer " + tok
        if cookie:
            hd["Cookie"] = f"{U.COOKIE}={cookie}"
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            hd.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(base + path, data=data, method=method, headers=hd)

        class _NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None

        opener = urllib.request.build_opener(_NoRedirect)
        try:
            with opener.open(req, timeout=10) as r:
                return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
        except urllib.error.HTTPError as e:
            return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()

    def test_ui_version_hash_stability_and_sensitivity(self):
        v1 = C.ui_version()
        self.assertRegex(v1, r"^[0-9a-f]{12}$")
        self.assertEqual(v1, C.ui_version())
        # 仅覆盖前端静态资源与页面模板，不含 .py 后端文件
        srcs = C._asset_sources()
        self.assertTrue(all(p.suffix in (".html", ".js", ".css") for p in srcs))
        self.assertIn(C.HERE / "common.js", srcs)
        self.assertIn(C.HERE / "overview.html", srcs)
        self.assertIn(C.HERE / "page.html", srcs)
        # 任意前端源文件变化时指纹改变
        with tempfile.TemporaryDirectory() as td:
            f1 = Path(td) / "a.js"
            f2 = Path(td) / "b.html"
            f1.write_text("console.log(1);", encoding="utf-8")
            f2.write_text("<p>v1</p>", encoding="utf-8")
            h1 = C._compute_ui_version([f1, f2])
            h2 = C._compute_ui_version([f1, f2])
            self.assertEqual(h1, h2)
            self.assertRegex(h1, r"^[0-9a-f]{12}$")
            f1.write_text("console.log(2);", encoding="utf-8")
            h3 = C._compute_ui_version([f1, f2])
            self.assertNotEqual(h1, h3)

    def test_ui_version_header_on_authed_200_304_and_omitted_when_unauthed(self):
        from labmon import fleetboot as FB
        from labmon.config import UI_VERSION_HEADER
        hdr_key = UI_VERSION_HEADER.lower()
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {
            "LABMON_STATE": td + "/state",
            "LABMON_HOSTS": str(ROOT / "tests" / "_no_user_hosts.toml"),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
        }):
            d = Path(td)
            pid = register(write_config(d, d / "proj", d / "out"))
            FB.set_person("OWNER", create=True, roster_only=True)
            U.add("boss", "admin", "test", person="OWNER")
            sid, _ = U.setup("boss", U.reset("boss", "test"), "boss-secret-pw", "lan")
            tok, _ = U.token_add("boss", "t", ["read", "project", "admin"])
            proj = Project(pid, interval=3600)
            snap_ov = {
                "generated": 1700000000, "hosts": [], "notices": [], "colors": {},
                "projects": [{"id": pid, "title": "测试项目", "alerts": 0, "lanes": []}],
            }
            snap_pj = {
                "id": pid, "title": "测试项目", "generated": 1700000000,
                "hosts": [{"id": "h1"}], "lanes": [], "jobs": [], "groups": [], "alerts": [],
            }
            save_json(state_dir() / "snapshot.json", snap_ov)
            save_json(proj.out / "snapshot.json", snap_pj)

            srv = Server(("127.0.0.1", 0), [proj])
            expected = C.ui_version()
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                # 1. 未登录请求（/login、/healthz、未授权 /、/overview.json）一律不带 X-Labmon-UI-Version
                for path in ("/login", "/healthz", "/", "/overview.json", f"/p/{pid}/"):
                    _, hd, _ = self._req(base, path)
                    self.assertNotIn(hdr_key, hd, f"未登录不应暴露 {UI_VERSION_HEADER}: {path}")

                # 2. 已登录页面 / 与 /p/<id>/：private, no-cache + X-Labmon-UI-Version + <meta name="labmon-ui-version">，且 304 同样带头；带 _ui 参数强制 200 + no-store（#823）
                for path in ("/", f"/p/{pid}/"):
                    st, hd, bd = self._req(base, path, cookie=sid)
                    self.assertEqual(st, 200, path)
                    self.assertEqual(hd.get("cache-control"), "private, no-cache", path)
                    self.assertEqual(hd.get(hdr_key), expected, path)
                    html = bd.decode("utf-8")
                    self.assertIn(f'<meta name="labmon-ui-version" content="{expected}">', html, path)
                    st304, hd304, b304 = self._req(base, path, cookie=sid, headers={"If-None-Match": hd["etag"]})
                    self.assertEqual(st304, 304, path)
                    self.assertEqual(b304, b"")
                    self.assertEqual(hd304.get(hdr_key), expected, f"304 响应必须带 {UI_VERSION_HEADER}: {path}")
                    st_b, hd_b, bd_b = self._req(base, f"{path}?_ui={expected}-1", cookie=sid, headers={"If-None-Match": hd["etag"]})
                    self.assertEqual(st_b, 200, f"带 _ui 强制刷新不得返回 304: {path}")
                    self.assertEqual(hd_b.get("cache-control"), "no-store", path)
                    self.assertNotIn("etag", hd_b, path)
                    self.assertEqual(hd_b.get(hdr_key), expected, path)
                    self.assertIn(f'<meta name="labmon-ui-version" content="{expected}">', bd_b.decode("utf-8"), path)

                # 3. 已登录 JSON 轮询接口与轻量 HEAD /api/me：200 与 304 均带 X-Labmon-UI-Version
                for path in ("/overview.json", f"/p/{pid}/snapshot.json"):
                    st, hd, _ = self._req(base, path, tok=tok)
                    self.assertEqual(st, 200, path)
                    self.assertEqual(hd.get(hdr_key), expected, path)
                    st304, hd304, _ = self._req(base, path, tok=tok, headers={"If-None-Match": hd["etag"]})
                    self.assertEqual(st304, 304, path)
                    self.assertEqual(hd304.get(hdr_key), expected, path)

                st_h, hd_h, b_h = self._req(base, "/api/me", method="HEAD", cookie=sid)
                self.assertEqual(st_h, 200)
                self.assertEqual(b_h, b"")
                self.assertEqual(hd_h.get(hdr_key), expected)

                # 4. 模拟部署 pull → restart 窗口内前端资源包刷新：响应头直接跟随 C.ui_version()（与 HTML meta 同源），即使 304 也带新指纹
                with mock.patch.object(C, "ui_version", return_value="abcdef123456"):
                    _, hd_ov, _ = self._req(base, "/overview.json", tok=tok)
                    st304, hd304, _ = self._req(base, "/overview.json", tok=tok, headers={"If-None-Match": hd_ov["etag"]})
                    self.assertEqual(st304, 304)
                    self.assertEqual(hd304.get(hdr_key), "abcdef123456")
            finally:
                srv.shutdown()
                srv.server_close()

    def test_intro_html_route_auth_cache_404_and_not_inlined(self):
        """#757：GET /intro.html 须登录、按需读取 docs/intro.html（不内联主页）、支持 ETag/304、文件缺失 404。"""
        from labmon import fleetboot as FB
        r = S.route_of("GET", "/intro.html")
        self.assertEqual(r.scope, "read")
        self.assertFalse(r.admin)
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {
            "LABMON_STATE": td + "/state",
            "LABMON_HOSTS": str(ROOT / "tests" / "_no_user_hosts.toml"),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
        }):
            d = Path(td)
            pid = register(write_config(d, d / "proj", d / "out"))
            FB.set_person("OWNER", create=True, roster_only=True)
            U.add("boss", "admin", "test", person="OWNER")
            FB.set_person("ALICE", create=True, roster_only=True)
            U.add("alice", "user", "test", person="ALICE")
            sid, _ = U.setup("alice", U.reset("alice", "test"), "alice-secret-pw", "lan")
            proj = Project(pid, interval=3600)
            snap_ov = {
                "generated": 1700000000, "hosts": [], "notices": [], "colors": {},
                "projects": [{"id": pid, "title": "测试项目", "alerts": 0, "lanes": []}],
            }
            save_json(state_dir() / "snapshot.json", snap_ov)

            srv = Server(("127.0.0.1", 0), [proj])
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                # 1. 未登录访问 GET /intro.html 被拦截并 302 跳转登录页（相对路径兼容反代前缀）
                st0, hd0, bd0 = self._req(base, "/intro.html")
                self.assertEqual(st0, 302)
                self.assertEqual(hd0.get("location"), "login?next=intro.html")
                self.assertNotIn("3 分钟看懂怎么用", bd0.decode("utf-8", errors="ignore"))

                # 2. 已登录普通用户返回 200 + text/html; charset=utf-8，包含分层导览、架构图与算法锚点
                st1, hd1, bd1 = self._req(base, "/intro.html", cookie=sid)
                self.assertEqual(st1, 200)
                self.assertIn("text/html", hd1.get("content-type", ""))
                self.assertEqual(hd1.get("cache-control"), "private, no-cache")
                intro_text = bd1.decode("utf-8")
                self.assertIn("3 分钟看懂怎么用", intro_text)
                self.assertIn('id="arch"', intro_text)
                self.assertIn('id="algo"', intro_text)
                self.assertIn("<svg", intro_text)

                # 3. 带 If-None-Match 命中 304
                st304, _, b304 = self._req(base, "/intro.html", cookie=sid, headers={"If-None-Match": hd1["etag"]})
                self.assertEqual(st304, 304)
                self.assertEqual(b304, b"")

                # 4. 主页 GET / 绝未内联 docs/intro.html
                st_home, _, bd_home = self._req(base, "/", cookie=sid)
                self.assertEqual(st_home, 200)
                home_text = bd_home.decode("utf-8")
                self.assertNotIn("3 分钟看懂怎么用", home_text)
                self.assertNotIn('id="a-place"', home_text)

                # 5. 文件缺失时优雅返回 404
                with mock.patch.object(S, "_INTRO_HTML_PATH", d / "missing-intro.html"):
                    st404, _, _ = self._req(base, "/intro.html", cookie=sid)
                    self.assertEqual(st404, 404)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_pool_holds_stripped_in_both_view_orders(self):
        """#798：status.pool_holds 属内部预约协调字段，管理员与普通用户双序视图均经 VIEW_INTERNAL 剥离、零外泄且不污染共享 snap。"""
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {
            "LABMON_STATE": td + "/state",
            "LABMON_HOSTS": td + "/hosts.toml",
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
        }):
            d = Path(td)
            (d / "hosts.toml").write_text(
                '[[hosts]]\nid = "h1"\nlabel = "机 1"\nssh = "h1"\nusers = ["alice"]\n\n'
                '[pools.p1]\nhosts = ["h1"]\nmembers = ["alice"]\nexclusive = false\n',
                encoding="utf-8",
            )
            tok_admin = make_token("boss", role="admin", scopes=("admin", "read"))
            tok_alice = make_token("alice", role="user", scopes=("read",))
            PJ.put_config("pa", 'id = "pa"\ntitle = "A"\n[[hosts]]\nid = "h1"\n', {}, owner="alice")
            id_admin = U.check({"Authorization": "Bearer " + tok_admin}, "read")
            id_alice = U.check({"Authorization": "Bearer " + tok_alice}, "read")
            snap = {
                "generated": 1700000000,
                "hosts": [{
                    "id": "h1", "label": "机 1", "worker_up": True,
                    "status": {
                        "t": 1700000000, "host": "h1",
                        "pool_holds": [["/root/data1/secret_proj/jobs/q.txt", "bench_host"]],
                        "running": [], "waiting": [], "queues": [], "todo": [], "plan": {"lanes": []},
                    },
                }],
                "projects": [], "notices": [], "colors": {},
            }
            # 双序验证：先管理员后普通用户 + 先普通用户后管理员
            for first, second in ((id_admin, id_alice), (id_alice, id_admin)):
                v1 = U.view(first, snap, lite=True)
                v2 = U.view(second, snap, lite=True)
                for v in (v1, v2):
                    st = v["hosts"][0]["status"]
                    self.assertNotIn("pool_holds", st)
                # 绝不原地修改共享 snap
                self.assertIn("pool_holds", snap["hosts"][0]["status"])

    def test_onboard_guide_dual_urls_and_users_summary(self):
        """#822/#861/#865 真实上游集成断言：serve.board_urls、管理员二选一 ssh_setup 开关路由与门禁、/api/me 双入口与受 ssh_setup 门禁且按权限严格过滤的 ssh_hosts（防串缓存/未登录 401/配置态与快照态分类等价）、以及 /api/users 返回 ssh_setup 与只读 has_lab_ssh。"""
        from labmon import fleetboot as FB
        from labmon import overview as OV
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {
            "LABMON_STATE": td + "/state",
            "LABMON_HOSTS": td + "/hosts.toml",
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
        }):
            d = Path(td)
            ca_path = d / "ca.crt"
            ca_path.write_text("-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----\n", encoding="utf-8")
            (d / "hosts.toml").write_text(
                '[server]\n'
                'lan_hosts = ["192.0.2.10:8443"]\n'
                'public_hosts = ["board.example"]\n'
                f'ca_cert = "{ca_path.as_posix()}"\n\n'
                '[[hosts]]\nid = "srv-p1"\nlabel = "池机 1"\nssh = "root@192.0.2.11"\nport = 15155\nworker_home = "/data/share/labmon"\n\n'
                '[[hosts]]\nid = "srv-open-pool"\nlabel = "开放池单配机"\nssh = "root@192.0.2.12"\nport = 15156\nworker_home = "/data/share/labmon"\nusers = ["amy"]\n\n'
                '[[hosts]]\nid = "srv-other"\nlabel = "未分配公用机"\nssh = "root@192.0.2.13"\nport = 15157\nworker_home = "/data/share/labmon"\n\n'
                '[[hosts]]\nid = "srv-pub"\nlabel = "公用独立机"\nssh = "ubuntu@192.0.2.20"\nport = 22\nstandalone = true\ndata_root = "/opt/work"\nusers = ["amy"]\nuser_root_prefix = "/opt/work/u/{user_lower}"\n\n'
                '[[hosts]]\nid = "srv-member-amy"\nlabel = "成员自有机"\nssh = "root@192.0.2.25"\nport = 15158\nworker_home = "/data/share/labmon"\nmember_auto = true\nmember_account = "amy"\n\n'
                '[[hosts]]\nid = "srv-priv"\nlabel = "他人私有机"\nssh = "alice@192.0.2.30"\nport = 22\nstandalone = true\nowner = "amy"\n\n'
                '[[hosts]]\nid = "srv-shared-priv"\nlabel = "共享个人机"\nssh = "alice@192.0.2.31"\nport = 22\nstandalone = true\nowner = "amy"\nusers = ["bob"]\n\n'
                '[[hosts]]\nid = "srv-agent"\nlabel = "出站机"\ntransport = "agent"\nstandalone = true\n\n'
                '[[hosts]]\nid = "srv-ret"\nlabel = "已归还"\nssh = "root@192.0.2.40"\nport = 22\nworker_home = "/data/share/labmon"\nreturned = 1700000000\n\n'
                '[[hosts]]\nid = "srv-borrow"\nlabel = "借用机"\nssh = "root@192.0.2.41"\nport = 15159\nworker_home = "/data/share/labmon"\n[hosts.borrow]\nholder = "OWNER"\nsince = 1700000000\nuntil = 1700086400\n\n'
                '[[hosts]]\nid = "srv-local"\nlabel = "看板本机"\nssh = ""\n\n'
                '[[hosts]]\nid = "srv-loop"\nlabel = "回环 SSH"\nssh = "root@127.0.0.1"\nport = 22\n\n'
                '[pools.gpu]\nlabel = "GPU 池"\nhosts = ["srv-p1", "srv-ret"]\nmembers = ["amy"]\nexclusive = true\nuser_root_prefix = "/data/share/{user_lower}"\n\n'
                '[pools.secret_pool]\nlabel = "内部池"\nhosts = ["srv-open-pool"]\nmembers = []\nexclusive = false\n',
                encoding="utf-8",
            )
            # 1. serve.board_urls 单元测试（HTTP / HTTPS / 空配置 / 显式 public_url 含子路径前缀）
            u_http = S.board_urls({"lan_hosts": ["192.0.2.10:8765"], "public_hosts": ["board.example"], "ca_cert": str(ca_path)}, lan_secure=False)
            self.assertEqual(u_http, {"lan": "http://192.0.2.10:8765", "public": "https://board.example", "public_exact": False, "has_ca": True})
            u_https = S.board_urls({"lan_hosts": ["192.0.2.10:8443"], "public_hosts": ["board.example"], "ca_cert": None}, lan_secure=True)
            self.assertEqual(u_https, {"lan": "https://192.0.2.10:8443", "public": "https://board.example", "public_exact": False, "has_ca": False})
            u_exact = S.board_urls({"lan_hosts": ["192.0.2.10:8443"], "public_hosts": ["board.example"], "public_url": "https://board.example.com/prefix/", "ca_cert": str(ca_path)}, lan_secure=True)
            self.assertEqual(u_exact, {"lan": "https://192.0.2.10:8443", "public": "https://board.example.com/prefix", "public_exact": True, "has_ca": True})
            self.assertEqual(S.board_urls({}), {"lan": None, "public": None, "public_exact": False, "has_ca": False})

            # 1b. 真实上游配置态与 overview._host_entry() 快照态实验室 SSH 主机分类 100% 等价
            pm = K.pools()
            for raw_h in K.user_hosts():
                if raw_h["id"] in ("srv-local", "srv-loop"):
                    self.assertFalse(U.is_lab_ssh_host(raw_h, pool_map=pm), f"{raw_h['id']} 本机/回环应排除")
                    continue
                entry = OV._host_entry(raw_h, None, None, False, None, d, 1700000000.0, pool_map=pm)
                if raw_h.get("returned"):
                    entry["returned"] = raw_h["returned"]
                self.assertEqual(
                    U.is_lab_ssh_host(raw_h, pool_map=pm),
                    U.is_lab_ssh_host(entry),
                    f"{raw_h['id']} 配置态与快照态 is_lab_ssh_host 判定应严格一致",
                )

            FB.set_person("BOSS", create=True, roster_only=True)
            U.add("boss", "admin", "test", person="BOSS")
            boss_sid, _ = U.setup("boss", U.reset("boss", "test", self_ok=True), "boss-secret-pw", "lan")
            FB.set_person("AMY", create=True, roster_only=True)
            U.add("amy", "user", "test", person="AMY")
            amy_sid, _ = U.setup("amy", U.reset("amy", "test"), "amy-secret-pw", "lan")
            FB.set_person("BOB", create=True, roster_only=True)
            U.add("bob", "user", "test", person="BOB")
            bob_sid, _ = U.setup("bob", U.reset("bob", "test"), "bob-secret-pw", "lan")

            srv = Server(("127.0.0.1", 0), [], conf={"lan_hosts": ["192.0.2.10:8443"], "public_hosts": ["board.example"]})
            pub = Listener(("127.0.0.1", 0), srv, ["board.example"])
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            threading.Thread(target=pub.serve_forever, daemon=True).start()
            lan_base = f"http://127.0.0.1:{srv.server_address[1]}"
            pub_base = f"http://127.0.0.1:{pub.server_address[1]}"
            try:
                # 2. 未登录访问 /api/me 回 401 且零泄露
                st_unauth, _, bd_unauth = self._req(lan_base, "/api/me")
                self.assertEqual(st_unauth, 401)
                unauth_txt = bd_unauth.decode("utf-8", "replace")
                for secret_tok in ("srv-p1", "192.0.2.11", "srv-pub", "ssh_hosts"):
                    self.assertNotIn(secret_tok, unauth_txt)

                # 2b. 默认 ssh_setup=False 时，即使用户有权使用实验室 SSH 主机，/api/me 仍返回 ssh_setup=False 且 ssh_hosts=[]
                for sid in (boss_sid, amy_sid, bob_sid):
                    st0, _, b0 = self._req(lan_base, "/api/me", cookie=sid)
                    self.assertEqual(st0, 200)
                    m0 = json.loads(b0)
                    self.assertFalse(m0["ssh_setup"])
                    self.assertEqual(m0["ssh_hosts"], [])

                # 2c. POST /api/users/ssh-setup 与 POST /api/users/add 的 ssh_setup 权限门禁与校验
                # 普通用户 403；只读令牌 403；公网管理员（即便开启 public_ops）404；非布尔 400；内网管理员 200
                st_forb_ss, _, _ = self._req(lan_base, "/api/users/ssh-setup", method="POST", body={"name": "amy", "enabled": True}, cookie=amy_sid)
                self.assertEqual(st_forb_ss, 403)
                ro_tok, _ = U.token_add("boss", "ro", ["read"])
                st_ro_ss, _, _ = self._req(lan_base, "/api/users/ssh-setup", method="POST", body={"name": "amy", "enabled": True}, tok=ro_tok)
                self.assertEqual(st_ro_ss, 403)
                U.set_public_ops("boss", True, "boss")
                st_pub_ss, _, _ = self._req(pub_base, "/api/users/ssh-setup", method="POST", body={"name": "amy", "enabled": True}, cookie=boss_sid)
                self.assertEqual(st_pub_ss, 404)
                st_bad_ss, _, _ = self._req(lan_base, "/api/users/ssh-setup", method="POST", body={"name": "amy", "enabled": "yes"}, cookie=boss_sid)
                self.assertEqual(st_bad_ss, 400)
                for target_u in ("boss", "amy", "bob"):
                    st_ok_ss, _, bd_ok_ss = self._req(lan_base, "/api/users/ssh-setup", method="POST", body={"name": target_u, "enabled": True}, cookie=boss_sid)
                    self.assertEqual(st_ok_ss, 200)
                    self.assertIn("要（需配固定私钥）", json.loads(bd_ok_ss)["msg"])

                # POST /api/users/add 支持可选 ssh_setup（默认 False、True 生效、非布尔 400）
                FB.set_person("DAVE", create=True, roster_only=True)
                st_bad_add, _, _ = self._req(lan_base, "/api/users/add", method="POST", body={"name": "dave", "person": "DAVE", "admin": False, "ssh_setup": "yes"}, cookie=boss_sid)
                self.assertEqual(st_bad_add, 400)
                st_add, _, bd_add = self._req(lan_base, "/api/users/add", method="POST", body={"name": "dave", "person": "DAVE", "admin": False, "ssh_setup": True}, cookie=boss_sid)
                self.assertEqual(st_add, 200)
                self.assertTrue(json.loads(bd_add).get("code"))

                # 3. 开启 ssh_setup 后，/api/me 双序集成断言（先管理员后普通用户 + 先普通用户后管理员），验证 board_urls、has_ca、ssh_setup=True 与权限严格隔离的 ssh_hosts
                for first_sid, second_sid in ((boss_sid, amy_sid), (amy_sid, boss_sid)):
                    s1, _, b1 = self._req(lan_base, "/api/me", cookie=first_sid)
                    s2, _, b2 = self._req(lan_base, "/api/me", cookie=second_sid)
                    self.assertEqual((s1, s2), (200, 200))
                    m1, m2 = json.loads(b1), json.loads(b2)
                    by_name = {m1["name"]: m1, m2["name"]: m2}
                    self.assertTrue(by_name["boss"]["admin"])
                    self.assertFalse(by_name["amy"]["admin"])
                    for m in (m1, m2):
                        self.assertTrue(m["ssh_setup"])
                        self.assertEqual(m["board_urls"], {"lan": "http://192.0.2.10:8443", "public": "https://board.example", "public_exact": False})
                        self.assertTrue(m["has_ca"])
                        self.assertNotIn(str(ca_path), json.dumps(m))
                        for row in m["ssh_hosts"]:
                            self.assertEqual(set(row.keys()), {"id", "label", "ssh", "port", "pool", "tier", "tag"})

                    # 管理员可见全部活跃公共实验室 SSH 主机，绝不含他人 member_auto / 个人机 / 共享个人机 / Agent / 归还 / 借用 / 本机 / 回环
                    boss_ids = [h["id"] for h in by_name["boss"]["ssh_hosts"]]
                    self.assertEqual(boss_ids, ["srv-open-pool", "srv-p1", "srv-other", "srv-pub"])
                    for bad_id in ("srv-member-amy", "srv-priv", "srv-shared-priv", "srv-agent", "srv-ret", "srv-borrow", "srv-local", "srv-loop"):
                        self.assertNotIn(bad_id, boss_ids, f"管理员 ssh_hosts 绝不可包含 {bad_id}")

                    # 普通用户 amy 仅见所属池 + 已分配公共机 + 本人 member_auto，绝不含未分配公共机/私有机/他人机，且不泄露无权池名 secret_pool
                    amy_rows = {h["id"]: h for h in by_name["amy"]["ssh_hosts"]}
                    self.assertEqual([h["id"] for h in by_name["amy"]["ssh_hosts"]], ["srv-p1", "srv-member-amy", "srv-open-pool", "srv-pub"])
                    self.assertEqual((amy_rows["srv-p1"]["ssh"], amy_rows["srv-p1"]["port"], amy_rows["srv-p1"]["pool"], amy_rows["srv-p1"]["tier"], amy_rows["srv-p1"]["tag"]),
                                     ("root@192.0.2.11", 15155, "gpu", 0, "所属算力池"))
                    self.assertIsNone(amy_rows["srv-open-pool"]["pool"], "普通用户绝不可通过 ssh_hosts 获知无权所属的池名")
                    self.assertEqual(amy_rows["srv-member-amy"]["tag"], "可用主机")
                    for bad_id in ("srv-other", "srv-priv", "srv-shared-priv", "srv-agent", "srv-ret", "srv-borrow", "srv-local", "srv-loop"):
                        self.assertNotIn(bad_id, amy_rows, f"普通用户 amy ssh_hosts 绝不可包含 {bad_id}")

                # 无实验室 SSH 权限的普通用户 bob（即便 ssh_setup=True 且被共享了个人机 srv-shared-priv）返回 ssh_setup=True 与空列表
                st_bob, _, bd_bob = self._req(lan_base, "/api/me", cookie=bob_sid)
                self.assertEqual(st_bob, 200)
                bob_me = json.loads(bd_bob)
                self.assertTrue(bob_me["ssh_setup"])
                self.assertEqual(bob_me["ssh_hosts"], [])

                # 关闭 amy 的 ssh_setup 后，/api/me 立刻恢复 ssh_setup=False 与 ssh_hosts=[]
                st_off, _, _ = self._req(lan_base, "/api/users/ssh-setup", method="POST", body={"name": "amy", "enabled": False}, cookie=boss_sid)
                self.assertEqual(st_off, 200)
                st_amy_off, _, bd_amy_off = self._req(lan_base, "/api/me", cookie=amy_sid)
                self.assertEqual(st_amy_off, 200)
                amy_off = json.loads(bd_amy_off)
                self.assertFalse(amy_off["ssh_setup"])
                self.assertEqual(amy_off["ssh_hosts"], [])

                # 4. GET /api/users（管理员内网）：透出 board、pools（仅活跃机）、ssh_setup、只读 has_lab_ssh 与 root_prefixes，且旧 ssh_hosts 已同提交删净
                st_u, _, bd_u = self._req(lan_base, "/api/users", cookie=boss_sid)
                self.assertEqual(st_u, 200)
                data = json.loads(bd_u)
                self.assertEqual(data["board"], {"lan": "http://192.0.2.10:8443", "public": "https://board.example", "public_exact": False, "has_ca": True})
                self.assertEqual(data["pools"]["gpu"]["hosts"], ["srv-p1"])
                self.assertEqual(data["pools"]["gpu"]["host_id"], "pool:gpu")
                self.assertNotIn("ssh_hosts", data, "#861 管理员端移除 SSH 下拉后 /api/users 不应保留死字段 ssh_hosts")
                by_u = {u["name"]: u for u in data["users"]}
                self.assertEqual((by_u["boss"]["ssh_setup"], by_u["boss"]["has_lab_ssh"]), (True, True))
                self.assertEqual((by_u["amy"]["ssh_setup"], by_u["amy"]["has_lab_ssh"]), (False, True))
                self.assertEqual((by_u["bob"]["ssh_setup"], by_u["bob"]["has_lab_ssh"]), (True, False))
                self.assertEqual((by_u["dave"]["ssh_setup"], by_u["dave"]["has_lab_ssh"]), (True, False))
                for u_item in data["users"]:
                    self.assertNotIn("ssh_hosts", u_item, "/api/users 列表项只给布尔 has_lab_ssh，绝不暴露主机明细")
                self.assertEqual(by_u["boss"]["root_prefixes"], [])
                self.assertEqual(
                    [(r["target"], r["prefix"]) for r in by_u["amy"]["root_prefixes"]],
                    [("pool:gpu", "/data/share/amy"), ("srv-pub", "/opt/work/u/amy")],
                )

                # 5. 权限边界：普通用户 403，公网管理员 404
                st_forb, _, _ = self._req(lan_base, "/api/users", cookie=amy_sid)
                self.assertEqual(st_forb, 403)
                st_pub, _, _ = self._req(pub_base, "/api/users", cookie=boss_sid)
                self.assertEqual(st_pub, 404)
            finally:
                pub.shutdown()
                pub.server_close()
                srv.shutdown()
                srv.server_close()

    def test_public_url_prefix_and_unauth_boundary(self):
        """#852：[server].public_url 带反代子路径前缀在 /api/me、/api/users、install.sh 完整透传，且未登录接口与 403 报错绝不泄露。"""
        from labmon import fleetboot as FB
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            hosts_f = root / "hosts.toml"
            secret_pfx = "secret-pfx-852"
            pub_url = f"https://board.example.com/{secret_pfx}"
            hosts_f.write_text(
                '[server]\n'
                'lan_hosts = ["192.0.2.10:8443"]\n'
                'public_hosts = ["board.example.com"]\n'
                f'public_url = "{pub_url}/"\n',
                encoding="utf-8",
            )
            with mock.patch.dict(os.environ, {"LABMON_STATE": str(root / "state"), "LABMON_HOSTS": str(hosts_f)}):
                FB.set_person("BOSS", create=True, roster_only=True)
                U.add("boss", "admin", "test", person="BOSS")
                boss_sid, _ = U.setup("boss", U.reset("boss", "test", self_ok=True), "boss-secret-pw", "lan")

                conf = K.server()
                srv = Server(("127.0.0.1", 0), [], conf=conf)
                pub = Listener(("127.0.0.1", 0), srv, conf["public_hosts"])
                threading.Thread(target=srv.serve_forever, daemon=True).start()
                threading.Thread(target=pub.serve_forever, daemon=True).start()
                lan_base = f"http://127.0.0.1:{srv.server_address[1]}"
                pub_base = f"http://127.0.0.1:{pub.server_address[1]}"
                try:
                    # 1. 已登录 /api/me（内网与公网）与 /api/users 均透出完整 public_url 与 public_exact=True
                    st_me, _, bd_me = self._req(lan_base, "/api/me", cookie=boss_sid)
                    self.assertEqual(st_me, 200)
                    self.assertEqual(json.loads(bd_me)["board_urls"], {"lan": "http://192.0.2.10:8443", "public": pub_url, "public_exact": True})

                    st_pm, _, bd_pm = self._req(pub_base, "/api/me", cookie=boss_sid)
                    self.assertEqual(st_pm, 200)
                    self.assertEqual(json.loads(bd_pm)["board_urls"], {"lan": "http://192.0.2.10:8443", "public": pub_url, "public_exact": True})

                    st_u, _, bd_u = self._req(lan_base, "/api/users", cookie=boss_sid)
                    self.assertEqual(st_u, 200)
                    self.assertEqual(json.loads(bd_u)["board"], {"lan": "http://192.0.2.10:8443", "public": pub_url, "public_exact": True, "has_ca": False})

                    # 2. 内网下载离线安装脚本：内嵌 client.toml 完整保留公网路径前缀
                    q = urllib.parse.urlencode({"base": f"{lan_base}/"})
                    with mock.patch.object(S.DI, "wheel", return_value=("labmon.whl", b"wheel", "a" * 40)):
                        st_sh, _, bd_sh = self._req(lan_base, f"/api/client/install.sh?{q}", cookie=boss_sid)
                    self.assertEqual(st_sh, 200)
                    sh_txt = bd_sh.decode("utf-8")
                    self.assertIn(f'url = "{pub_url}"', sh_txt)

                    # 3. 安全边界：未登录 /login、/、/healthz、/api/me 与 403 Host 错误绝不泄露 public_url 或其路径前缀
                    for base_u in (lan_base, pub_base):
                        for path in ("/login", "/", "/healthz", "/api/me"):
                            st_x, hd_x, bd_x = self._req(base_u, path)
                            raw = bd_x.decode("utf-8", errors="replace") + "\n" + "\n".join(f"{k}:{v}" for k, v in hd_x.items())
                            self.assertNotIn(secret_pfx, raw, f"未登录 {base_u}{path}（状态 {st_x}）不得泄露 public_url 前缀")
                            self.assertNotIn(pub_url, raw, f"未登录 {base_u}{path}（状态 {st_x}）不得泄露 public_url")
                        # 403 Host 不认错误回显同样绝不泄露 public_url
                        req = urllib.request.Request(base_u + "/healthz", headers={"Host": "evil.example"})
                        try:
                            urllib.request.urlopen(req, timeout=5)
                            self.fail("预期 403")
                        except urllib.error.HTTPError as e:
                            self.assertEqual(e.code, 403)
                            err_txt = e.read().decode("utf-8", errors="replace")
                            self.assertNotIn(secret_pfx, err_txt)
                            self.assertNotIn(pub_url, err_txt)
                finally:
                    pub.shutdown()
                    pub.server_close()
                    srv.shutdown()
                    srv.server_close()

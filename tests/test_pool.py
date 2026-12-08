"""共有型算力池（#212 PR 2）与旧借用池防回归（PR 1）离线测试：
- 旧借用推广型算力池字段（lend / lend_hours / borrow_pool）与旧路由彻底移除；
- `[pools.<id>]` 多池配置强校验（非法 id、重名、非 share_host、独立机、借用机、跨 worker_home、单机双池互斥、默认池解析、exclusive 缺省 true）；
- 权限与隐私隔离（池成员 / 通配 * / 非成员 / 管理员、pool.summary 脱敏、kind=pool 归 sched 分类且按本人项目过滤、exclusive=true 拦截直投单台）；
- 池只用共享队列（#671 PR4a）：pool.tick 不落机不搬，只记失联、出池卡共享队列统计；
- 多池共存、worker status/fit --list/add/rm 路由、借来主机认领与失联跟踪。
不连服务器：ssh 打桩，主机清单与状态目录都在临时目录。

    python -m unittest tests.test_pool -v
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import make_token  # noqa: E402
from labmon import api as A  # noqa: E402
from labmon import config as CF  # noqa: E402
from labmon import fleet as F  # noqa: E402
from labmon import fleetview as FV  # noqa: E402
from labmon import lease as LS  # noqa: E402
from labmon import pool as P  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon import records as RC  # noqa: E402
from labmon import serve as S  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon import workerctl as W  # noqa: E402
from labmon.state import load_json, save_json, state_dir  # noqa: E402

HOSTS = """[[hosts]]
id = "here"
data_root = "/data/me"
platform_holder = "AA"
platform_job = "AA"
platform_pool = "P"

[fleet]
interval = 600

[[fleet.servers]]
id = "a"
holder = "AA"
ssh = "root@h"
port = 1
pool = "P"
{extra}
[[fleet.servers]]
id = "b"
holder = "BB"
ssh = "root@h"
port = 2
pool = "Q"
"""

SHARED_HOSTS = """[[hosts]]
id = "h1"
ssh = "root@10.0.0.1"
data_root = "/data/lab"
worker_home = "/data/lab/labmon"
share_host = true
label = "A100-1"

[[hosts]]
id = "h2"
ssh = "root@10.0.0.2"
data_root = "/data/lab"
worker_home = "/data/lab/labmon"
share_host = true
label = "A100-2"

[[hosts]]
id = "h3"
ssh = "root@10.0.0.3"
data_root = "/data/lab"
worker_home = "/data/lab/labmon"
share_host = true
label = "4090-1"

[[hosts]]
id = "solo"
ssh = "root@10.0.0.4"
data_root = "/data/lab"
worker_home = "/data/lab/labmon"
users = ["alice"]
label = "自用机"

{pools}
"""


def who(name: str, role: str = "user") -> U.Ident:
    return U.Ident(name, role, frozenset({"read", "project"}), "token", "k")


def make_host_entry(hid: str, *, gpus: int = 2, busy_gpus: int = 0, running: list | None = None,
                    waiting: list | None = None, overrides: list | None = None,
                    share: dict | None = None,
                    worker_up: bool = True, error: str | None = None, t: float = 1_700_000_000.0) -> dict:
    run = list(running or [])
    for i in range(busy_gpus):
        if i >= len(run):
            run.append({"name": f"busy_{i}", "project": "other", "root": "/r/o", "queue": "jobs/o.txt",
                        "gpus": [f"GPU-{hid}-{i}"], "t0": t - 600})
    gs = [{"i": i, "uuid": f"GPU-{hid}-{i}", "name": "A100", "total": 40000.0,
           "used": 20000.0 if i < busy_gpus else 200.0, "free": 20000.0 if i < busy_gpus else 39800.0,
           "util": 90.0 if i < busy_gpus else 0.0} for i in range(gpus)]
    st = {
        "t": t, "pid": 1000, "host": hid,
        "info": {"gpus": gs, "nproc": 32, "cpu_quota": 16.0, "cpu_used": 2.0,
                 "mem": {"limit": 128.0, "used": 10.0, "anon": 4.0}},
        "running": run, "external": [], "waiting": list(waiting or []),
        "overrides": list(overrides or []),
        "share": share or {"use": {}, "weight": {}, "run": [], "half_life_h": 24.0},
        "plan": {"t": t, "lanes": []},
    }
    return {"id": hid, "label": hid, "error": error, "status_error": None,
            "status": None if error else st, "worker_up": worker_up and not error,
            "lease_end": t + 86400}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name).resolve()
        self.env = mock.patch.dict(os.environ, {"LABMON_HOSTS": str(self.d / "hosts.toml"), "LABMON_STATE": str(self.d / "state")})
        self.env.start()
        self.write()
        for name in ("boss", "AA", "BB", "alice", "bob", "carol"):
            make_token(name, role="admin" if name == "boss" else "user", scopes=("read", "project"))

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def write(self, extra: str = ""):
        (self.d / "hosts.toml").write_text(HOSTS.format(extra=extra))


class LegacyPoolRemovedTest(Base):
    def test_legacy_pool_fields_rejected(self):
        """残留旧借用型算力池字段（lend / lend_hours / borrow_pool）时，config.user_hosts 与 fleet.conf 均给出清晰报错提示移除。"""
        for extra, field in (
            ("lend = true\n", "lend"),
            ('lend_hours = "22:00-09:00"\n', "lend_hours"),
            ("borrow_pool = true\n", "borrow_pool"),
        ):
            self.write(extra)
            for fn in (F.conf, CF.user_hosts, CF.active_hosts):
                with self.assertRaises(CF.ConfigError) as e:
                    fn()
                self.assertIn(field, str(e.exception))
                self.assertIn("移除", str(e.exception))
        (self.d / "hosts.toml").write_text(HOSTS.format(extra="").replace('id = "here"\n', 'id = "here"\nlend = true\n'))
        for fn in (F.conf, CF.user_hosts):
            with self.assertRaises(CF.ConfigError) as e:
                fn()
            self.assertIn("lend", str(e.exception))

    def test_legacy_pool_borrow_never_reaches_overview_or_relaunch(self):
        """升级时若残留未归还的 borrow_since + borrow_pool=true，overview.collect 在读取主机清单即拒绝，绝不放进 active_hosts 或触发 relaunch。"""
        from labmon import overview as O
        self.write('borrow_since = "2026-11-20 10:00"\nborrow_pool = true\n')
        with self.assertRaises(CF.ConfigError) as e:
            O.collect([])
        self.assertIn("borrow_pool", str(e.exception))

    def test_legacy_pool_hours_bw_filtered_from_holders(self):
        """历史 hours/*.jsonl 若仍含 30 天内的 bw["算力池"]，人员页统计不把“算力池”当成真人加入 holders，同时保留原持有人的借出小时数。"""
        t = 1_700_000_000.0
        h0 = int(t // 3600 * 3600) - 3600
        hdir = F.state_dir() / "hours"
        hdir.mkdir(parents=True, exist_ok=True)
        row = {"h": h0, "holder": "AA", "n": 4, "sh": 0, "uj": 80, "vj": 4000, "cr": 4, "mr": 8, "nr": 4,
               "c": {"job": 4}, "bw": {CF.POOL_LABEL: {"n": 4, "uj": 80, "vj": 4000, "cr": 4, "mr": 8, "nr": 4, "c": {"job": 4}}}}
        (hdir / "a.jsonl").write_text(json.dumps(row, ensure_ascii=False) + "\n")
        by = FV._by_person(t - 30 * 86400)
        self.assertNotIn(CF.POOL_LABEL, by)
        self.assertIn("AA", by)
        v = FV.view([], t)
        names = [x["holder"] for x in v["holders"]]
        self.assertNotIn(CF.POOL_LABEL, names)
        aa = next(x for x in v["holders"] if x["holder"] == "AA")
        self.assertEqual(aa["lent"], [{"id": "a", "to": CF.POOL_LABEL, "h": 1.0}])

    def test_pool_reserved_id_rejected(self):
        for bad in ("pool", "pool:a100"):
            (self.d / "hosts.toml").write_text(HOSTS.format(extra="").replace('id = "b"', f'id = "{bad}"'))
            with self.assertRaises(CF.ConfigError):
                F.conf()
            (self.d / "hosts.toml").write_text(HOSTS.format(extra="").replace('id = "here"', f'id = "{bad}"'))
            with self.assertRaises(CF.ConfigError):
                CF.user_hosts()

    def test_legacy_routes_removed_and_shared_pool_present(self):
        """旧入池/收回路由已从 serve.ROUTES 移除；PR 2 恢复共有池引擎 pool.tick 与 pool.summary。"""
        for path in ("/api/pool/lend", "/api/pool/reclaim"):
            self.assertFalse(any(r.path.fullmatch(path) for r in S.ROUTES), f"旧路由仍存在：{path}")
        self.assertNotIn("holder", S.OWN)
        v = FV.view([], 1700000000.0)
        for s in v["servers"]:
            self.assertNotIn("lend", s)
        self.assertNotIn("servers", U.me(who("AA"), "lan"))
        self.assertFalse(hasattr(P, "set_lend"))
        self.assertFalse(hasattr(P, "reclaim"))
        self.assertFalse(hasattr(P, "need_holder"))
        self.assertTrue(hasattr(P, "tick"))
        self.assertTrue(hasattr(P, "summary"))

    def test_need_holder_in_users(self):
        """users.need_holder 支持组内服务器与自用主机的持有人鉴权，他人或不存在的服务器一律拒绝（403）。"""
        self.assertEqual(U.need_holder(who("AA"), "a")["id"], "a")
        self.assertEqual(U.need_holder(who("AA"), "here")["id"], "here")
        for u, sid in ((who("BB"), "a"), (who("BB"), "here"), (who("AA"), "b"), (who("AA"), "nope"), (who("nobody"), "a")):
            with self.assertRaises(U.Denied) as e:
                U.need_holder(u, sid)
            self.assertEqual(e.exception.code, 403)


class PoolConfigValidationTest(Base):
    def write_shared(self, pools_toml: str):
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools=pools_toml))

    def test_single_and_multi_pool_resolution(self):
        # 单命名池时，pool 自动指向该池；default 池直接叫 pool
        self.write_shared("""
[pools.a100]
label = "A100 共有池"
hosts = ["h1", "h2"]
members = ["alice", "bob"]
""")
        pm = CF.pools()
        self.assertEqual(list(pm), ["a100"])
        self.assertEqual(pm["a100"]["host_id"], "pool:a100")
        self.assertTrue(pm["a100"]["exclusive"])
        self.assertEqual(CF.resolve_pool("pool")["id"], "a100")
        self.assertEqual(CF.resolve_pool("pool:a100")["id"], "a100")
        self.assertEqual(CF.host_pool("h1")["id"], "a100")
        self.assertIsNone(CF.host_pool("solo"))

        # 多池且无 default 时，pool 必须明确报错提示 pool:<id>
        self.write_shared("""
[pools.a100]
label = "A100 池"
hosts = ["h1", "h2"]
members = ["alice"]

[pools.rtx4090]
label = "4090 池"
hosts = ["h3"]
members = ["bob"]
exclusive = false
""")
        pm = CF.pools()
        self.assertEqual(set(pm), {"a100", "rtx4090"})
        self.assertFalse(pm["rtx4090"]["exclusive"])
        self.assertEqual(CF.resolve_pool("pool:rtx4090")["id"], "rtx4090")
        with self.assertRaises(CF.ConfigError) as e:
            CF.resolve_pool("pool")
        self.assertIn("pool:a100", str(e.exception))
        self.assertIn("pool:rtx4090", str(e.exception))

        # 多池含 [pools.pool] 默认池时，pool 指向默认池
        self.write_shared("""
[pools.pool]
label = "默认共有池"
hosts = ["h1", "h2"]
members = ["*"]

[pools.rtx4090]
label = "4090 池"
hosts = ["h3"]
members = ["bob"]
""")
        self.assertEqual(CF.resolve_pool("pool")["id"], "pool")
        self.assertEqual(CF.resolve_pool("pool")["host_id"], "pool")

    def test_shared_key_rejected_and_agent_host_rejected(self):
        # #671 PR4a：池只用共享队列。旧的 [pools.<id>] shared 开关 #671 PR4b 起按“不认识”报错；
        # 池里有出站 Agent 主机一律报错（不再只在开共享时拒），原因与池编辑页候选主机的说法同一句
        base = '[pools.a100]\nhosts = ["h1", "h2"]\nmembers = ["alice"]\n'
        self.write_shared(base)
        self.assertNotIn("shared", CF.pools()["a100"])
        for extra in ("shared = false\n", "shared = true\n"):
            self.write_shared(base + extra)
            with self.assertRaises(CF.ConfigError) as e:
                CF.pools()
            self.assertIn("不认识 shared", str(e.exception))
        ag = '[[hosts]]\nid = "ag1"\ntransport = "agent"\nstandalone = false\nworker_home = "/data/lab/labmon"\ndata_root = "/data/lab"\nshare_host = true\n\n'
        self.write_shared(ag + '[pools.a100]\nhosts = ["h1", "ag1"]\nmembers = ["alice"]\n')
        with self.assertRaises(CF.ConfigError) as e:
            CF.pools()
        self.assertIn("ag1", str(e.exception))
        self.assertIn(CF.supports(CF.host_caps({"id": "ag1", "transport": "agent", "standalone": True}), "pool_join")[1], str(e.exception))

    def test_validation_rejects_bad_configs(self):
        cases = [
            # 非法池 id
            ('[pools."Bad!"]\nhosts = ["h1"]\nmembers = ["alice"]\n', "不合法"),
            # 与主机重名
            ('[pools.h1]\nhosts = ["h2"]\nmembers = ["alice"]\n', "重名"),
            # 未知键
            ('[pools.a100]\nhosts = ["h1"]\nmembers = ["alice"]\nextra = 1\n', "不认识"),
            # 本机/回环主机（非 share_host）
            ('[pools.a100]\nhosts = ["local1"]\nmembers = ["alice"]\n', "本机或回环"),
            # 单机双池互斥
            ('[pools.a100]\nhosts = ["h1"]\nmembers = ["alice"]\n[pools.b]\nhosts = ["h1"]\nmembers = ["bob"]\n', "同时出现"),
            # 不存在的主机
            ('[pools.a100]\nhosts = ["nope"]\nmembers = ["alice"]\n', "不在 [[hosts]]"),
        ]
        for toml, expect in cases:
            self.write_shared(toml + '\n[[hosts]]\nid = "local1"\n')
            with self.assertRaises(CF.ConfigError, msg=toml) as e:
                CF.pools()
            self.assertIn(expect, str(e.exception))

        # 独立主机与不同 worker_home 混池
        (self.d / "hosts.toml").write_text("""
[[hosts]]
id = "h1"
ssh = "root@10.0.0.1"
worker_home = "/data/a/labmon"
share_host = true

[[hosts]]
id = "h2"
ssh = "root@10.0.0.2"
worker_home = "/data/b/labmon"
share_host = true

[pools.mix]
hosts = ["h1", "h2"]
members = ["alice"]
""")
        with self.assertRaises(CF.ConfigError) as e:
            CF.pools()
        self.assertIn("worker_home", str(e.exception))

        (self.d / "hosts.toml").write_text("""
[[hosts]]
id = "ind1"
ssh = "root@10.0.0.1"
standalone = true
share_host = true

[pools.s]
hosts = ["ind1"]
members = ["alice"]
""")
        with self.assertRaises(CF.ConfigError) as e:
            CF.pools()
        self.assertIn(CF.supports(CF.host_caps({"id": "ind1", "standalone": True}), "pool_join")[1], str(e.exception))

        # 借用机不能加入共有池
        (self.d / "hosts.toml").write_text("""
[[hosts]]
id = "b1"
ssh = "root@10.0.0.1"
share_host = true
[hosts.borrow]
holder = "bob"
since = 1

[pools.s]
hosts = ["b1"]
members = ["alice"]
""")
        with self.assertRaises(CF.ConfigError) as e:
            CF.pools()
        self.assertIn("借用", str(e.exception))


class PoolAuthAndExclusiveTest(Base):
    def setUp(self):
        super().setUp()
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools="""
[pools.a100]
label = "A100 共有池"
hosts = ["h1", "h2"]
members = ["alice"]
exclusive = true

[pools.rtx4090]
label = "4090 开放池"
hosts = ["h3"]
members = ["*"]
exclusive = false
"""))
        PJ.put_config("pa", 'id = "pa"\n', owner="alice")
        PJ.put_config("pb", 'id = "pb"\n', owner="bob")

    def test_membership_and_may_host(self):
        alice, bob, carol, boss = who("alice"), who("bob"), who("carol"), who("boss", "admin")
        self.assertTrue(P.member(alice, "a100"))
        self.assertFalse(P.member(bob, "a100"))
        self.assertTrue(P.member(bob, "rtx4090"))          # 通配 *
        self.assertTrue(P.member(boss, "a100"))
        # 池入口与池内主机只读权限
        self.assertTrue(U.may_host(alice, "pool:a100"))
        self.assertTrue(U.may_host(alice, "h1"))
        self.assertFalse(U.may_host(bob, "pool:a100"))
        self.assertFalse(U.may_host(bob, "h1"))
        self.assertTrue(U.may_host(carol, "pool:rtx4090"))
        self.assertTrue(U.may_host(carol, "h3"))
        # users.me 暴露 pools 与 pool_member
        me_a = U.me(alice, "lan")
        self.assertTrue(me_a["pool_member"])
        self.assertEqual(set(me_a["pools"]), {"pool:a100", "pool:rtx4090"})

    def test_exclusive_blocks_direct_add_move_compute(self):
        # exclusive=true 的 h1：管理员与普通用户均不能直接 worker add h1 / reg_move h1 / set_compute(["h1"])
        for caller in (who("boss", "admin"), who("alice")):
            r = A.worker("add", "h1", ["/data/lab/pa", "jobs/q.txt"], project="pa", who=caller)
            self.assertEqual(r["rc"], 2)
            self.assertIn("pool:a100", r["err"])
        with self.assertRaises(CF.ConfigError) as e:
            S.reg_move("h1", [{"host": "solo", "project": "pa", "root": "/data/lab/pa", "jobs": "jobs/q.txt"}])
        self.assertIn("pool:a100", str(e.exception))
        with mock.patch.object(LS, "need"), self.assertRaises(CF.ConfigError) as e:
            PJ.set_compute("pa", ["h1"], "boss")
        self.assertIn("pool:a100", str(e.exception))

        # 搬到池入口 pool:a100（#671 PR4a：进池的共享队列，不再有池引擎落机到单台）；开放池 h3（exclusive=false）允许直接 add
        with mock.patch.object(W, "run_out", return_value=(0, "ok\n")) as run:
            S.reg_move("pool:a100", [{"host": "solo", "project": "pa", "root": "/data/lab/pa", "jobs": "jobs/q.txt"}], who=who("boss", "admin"))
            self.assertEqual(run.call_args.args[1], "pool:a100")
            self.assertNotIn("pool", run.call_args.kwargs)
            r = A.worker("add", "h3", ["/data/lab/pa", "jobs/q.txt"], project="pa", who=who("alice"))
            self.assertEqual(r["rc"], 0)

    def test_summary_and_records_privacy(self):
        # 仅给 alice 分配 a100，去掉 rtx4090 的通配以测非成员
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools="""
[pools.a100]
label = "A100 共有池"
hosts = ["h1", "h2"]
members = ["alice"]
"""))
        snap_pool = {
            "pools": [{"id": "a100", "host_id": "pool:a100", "label": "A100 共有池", "exclusive": True,
                       "members": ["alice"], "hosts": [{"id": "h1", "online": True}], "online": 1, "total": 2,
                       "gpus": 2, "free_gpus": 1, "running": 1, "queued": 0,
                       "queue": {"lists": 2, "claims": {"h1": 1}, "backlog": 3}}],
        }
        # #550：管理员保留完整池管理（含 members）；#671 PR4a：池卡只有共享队列统计（不带清单路径与项目），成员与管理员看到一样的数
        adm = P.summary(snap_pool, who("boss", "admin"))
        self.assertEqual(adm["pools"][0]["members"], ["alice"])
        self.assertEqual(adm["pools"][0]["queue"]["backlog"], 3)
        self.assertNotIn("lists", adm)
        # 池成员 alice：看不到 members，共享队列统计照看
        mem = P.summary(snap_pool, who("alice"))
        self.assertNotIn("members", mem["pools"][0])
        self.assertEqual(mem["pools"][0]["queue"], {"lists": 2, "claims": {"h1": 1}, "backlog": 3})
        self.assertNotIn("/data/lab", json.dumps(mem, ensure_ascii=False))
        # 非池成员 bob：返回 None
        self.assertIsNone(P.summary(snap_pool, who("bob")))

        # #479：manage_data 自动排除他人个人私有独立机
        CF.hosts_file().write_text(
            '[[hosts]]\nid = "h1"\nssh = "u@h1"\nworker_home = "/data/lab/labmon"\n'
            '[[hosts]]\nid = "ext-alice"\nssh = "u@203.0.113.55"\nstandalone = true\nshare = "private"\nowner = "alice"\nusers = ["alice"]\n'
            '[[hosts]]\nid = "pub-sa"\nssh = "u@203.0.113.56"\nstandalone = true\nshare = "private"\n'
        )
        md = P.manage_data({}, who=who("boss", "admin"))
        md_ids = [h["id"] for h in md["hosts"]]
        self.assertIn("h1", md_ids)
        self.assertIn("pub-sa", md_ids)
        self.assertNotIn("ext-alice", md_ids)

        # kind="pool" 事件归入 sched 分类，且普通池成员仅见自己项目的迁移记录，不因能看池内主机 h1 而泄露他人 pb
        self.assertEqual(RC.cat_of("pool"), "sched")
        ev_a = {"kind": "pool", "hosts": ["h1", "pool:a100"], "project": "pa", "msg": "pa 搬到 h1"}
        ev_b = {"kind": "pool", "hosts": ["h1", "pool:a100"], "project": "pb", "msg": "pb 搬到 h1"}
        vis_alice = U.visible(who("alice"), U.Access({"pa"}, {"solo"}, {"solo", "h1", "h2"}))
        self.assertTrue(vis_alice(ev_a))
        self.assertFalse(vis_alice(ev_b))

    def test_remove_user_clears_pool_member(self):
        """Codex P1：删除账号时同步清理 [pools.*].members 显式成员；重建同名账号绝不继承旧池权限。"""
        self.assertTrue(P.member(who("alice"), "a100"))
        self.assertTrue(U.may_host(who("alice"), "h1"))
        self.assertTrue(U.may_host(who("alice"), "pool:a100"))
        # 删除 alice 后为新人重新开通同名账号 alice
        with mock.patch.object(U, "_check_bind"):
            U.remove("alice", "boss")
            U.add("alice", "user", "boss", person="NewAlice")
        self.assertNotIn("alice", CF.pools()["a100"]["members"])
        self.assertFalse(P.member(who("alice"), "a100"))
        self.assertFalse(U.may_host(who("alice"), "h1"))
        self.assertFalse(U.may_host(who("alice"), "pool:a100"))
        # 不影响其他池成员 bob
        self.assertTrue(P.member(who("bob"), "rtx4090"))


class PoolSchedulingTest(Base):
    def setUp(self):
        super().setUp()
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools="""
[pools.a100]
label = "A100 共有池"
hosts = ["h1", "h2", "h3"]
members = ["alice", "bob"]
"""))
        PJ.put_config("pa", 'id = "pa"\n', owner="alice")
        PJ.put_config("pb", 'id = "pb"\n', owner="bob")
        self.t = 1_700_000_000.0
        self.sw = {"owner": {"pa": "k-alice", "pb": "k-bob"}, "weight": {}, "focus": {}, "pause": {}}

    def test_tick_only_counts_shared_regs(self):
        # #671：池只用共享队列。tick 不落机、不搬、不迁；池卡只统计共享登记，旧的整条登记不算，也不出 migrate；状态只存失联
        hosts = [make_host_entry(h, gpus=2, busy_gpus=0, t=self.t) for h in ("h1", "h2", "h3")]
        regs = [{"host": "pool:a100", "state": "pool", "queues": [
                    {"root": "/data/lab/pa", "jobs": "jobs/s.txt", "project": "pa", "shared": "a100"},
                    {"root": "/data/lab/pb", "jobs": "jobs/w.txt", "project": "pb"}]}]
        with mock.patch.object(LS, "primary", return_value=True):
            pc = P.tick(hosts, regs, self.t)["pools"][0]
        self.assertEqual(pc["queue"]["lists"], 1)
        self.assertNotIn("migrate", pc)
        self.assertEqual(set(load_json(P.state_file(), {})), {"t", "down_state"})

    def test_api_fit_fallback_and_reg_move_pool_alias(self):
        """Codex P2：① worker fit pool:<id> --list 首台不可达时自动回退下一台可用池主机；② reg_move('pool', ...) 规范化为实际池入口 pool:a100。"""
        tried = []

        def fake_fit(cmd, via, args, *p, **kw):
            tried.append((cmd, via, kw.get("hosts")))
            if via == "h1":
                return (255, "ssh: connect failed\n")
            return (0, "ok from " + via + "\n")

        with mock.patch.object(W, "run_out", side_effect=fake_fit):
            r = A.worker("fit", "pool:a100", ["/data/lab/pa", "jobs/q.txt"], project="pa", lst=True)
        self.assertEqual(r["rc"], 0, r)
        self.assertEqual([v for _, v, _ in tried][:2], ["h1", "h2"])

        moved_to = []
        with mock.patch.object(W, "run_out", side_effect=lambda cmd, to, *a, **k: moved_to.append(to) or (0, "已登记")):
            S.reg_move("pool", [{"host": "h1", "root": "/data/lab/pa", "jobs": "jobs/q.txt", "project": "pa"}])
        self.assertEqual(moved_to, ["pool:a100"])

    def test_overview_regs_fallback_when_first_host_down(self):
        """Codex 第五轮 P2：同共享域首台 h1 失联时，overview.collect 当轮立即回退到可达的 h2 补读登记；下轮直接选 h2 读取。"""
        from labmon import overview as OV
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools="""
[pools.a100]
label = "双机池"
hosts = ["h1", "h2"]
members = ["alice"]
"""))
        import time
        now = time.time()
        st_h2 = make_host_entry("h2", gpus=1, busy_gpus=0,
                                share={"wait_cap_min": 180, "half_life_h": 24, "use": {}, "weight": {}}, t=now)["status"]
        reg_line = f"{OV.REG} pool:a100 q1.json {int(now)}\n" + json.dumps({"root": "/data/lab/pa", "jobs": "jobs/q.txt", "project": "pa"})
        calls = []

        def fake_fetch(h):
            calls.append((h["id"], h.get("regs") is not None))
            if h["id"] == "h1":
                return (None, "ssh: connect failed")
            reg_part = reg_line if h.get("regs") is not None else ""
            raw = ("\n" + OV.SEP + "\n").join([json.dumps(st_h2), "", "", str(int(now)), "", "", "", reg_part, ""])
            return (raw, None)

        with mock.patch.object(OV, "fetch", side_effect=fake_fetch), \
                mock.patch.object(LS, "decide", return_value="primary"), \
                mock.patch.object(LS, "primary", return_value=True), \
                mock.patch.object(OV.L, "gather", side_effect=lambda items, fn, *a: ({"ok": True, "since": None}, {k: fn(v) for k, v in items.items()})):
            snap1 = OV.collect(use_ssh=True)
            self.assertIsNotNone(snap1)
            pool_reg = next((r for r in snap1["regs"] if r["host"] == "pool:a100"), None)
            self.assertIsNotNone(pool_reg, snap1["regs"])
            self.assertEqual(len(pool_reg["queues"]), 1)
            # 第二轮：old_hosts 已知 h1 失败，直接选 h2 读 regs，不再补采
            calls.clear()
            snap2 = OV.collect(use_ssh=True)
            self.assertIsNotNone(snap2)
            self.assertEqual([c for c in calls if c[1]], [("h2", True)])

    def test_collect_reads_shared_regs_and_tick_leaves_them(self):
        """#581：看板代读把 hosts/<池>/shared 的登记归到池伪主机下并标 shared（_reg_cmd → _parse_regs → _regs），同轮 pool.tick 不迁它、池卡记一条共享清单。
        走真实上游：overview.collect 的代读与解析，不手写登记视图。"""
        from labmon import overview as OV
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools="""
[pools.a100]
label = "双机池"
hosts = ["h1", "h2"]
members = ["alice"]
"""))
        import time
        now = time.time()
        sh = {"wait_cap_min": 180, "half_life_h": 24, "use": {}, "weight": {}}
        st = {h: make_host_entry(h, gpus=2, busy_gpus=0, share=sh, t=now)["status"] for h in ("h1", "h2", "h3", "solo")}
        reg_part = (f"{OV.REG} pool:a100\n"
                    f"{OV.REG} pool:a100/shared s.json {int(now)}\n" + json.dumps({"root": "/data/lab/pa", "jobs": "jobs/s.txt", "project": "pa"}) + "\n"
                    f"{OV.REG} h9/other x.json {int(now)}\n" + json.dumps({"root": "/data/lab/px", "jobs": "jobs/x.txt", "project": "px"}) + "\n")
        def fake_fetch(h):
            raw = ("\n" + OV.SEP + "\n").join([json.dumps(st[h["id"]]), "", "", str(int(now)), "", "", "",
                                                  reg_part if h.get("regs") is not None else "", ""])
            return (raw, None)

        with mock.patch.object(OV, "fetch", side_effect=fake_fetch), \
                mock.patch.object(LS, "decide", return_value="primary"), \
                mock.patch.object(LS, "primary", return_value=True), \
                mock.patch.object(OV.L, "gather", side_effect=lambda items, fn, *a: ({"ok": True, "since": None}, {k: fn(v) for k, v in items.items()})):
            snap = OV.collect(use_ssh=True)
        self.assertIsNotNone(snap)
        pool_reg = next(r for r in snap["regs"] if r["host"] == "pool:a100")
        self.assertEqual([(q["jobs"], q.get("shared")) for q in pool_reg["queues"]], [("jobs/s.txt", "a100")])
        self.assertNotIn("h9/other", {r["host"] for r in snap["regs"]})       # 别的子目录不当主机
        self.assertEqual(snap["pool"]["pools"][0]["queue"]["lists"], 1)
        self.assertNotIn("migrate", snap["pool"]["pools"][0])

    def test_borrowed_host_claims_via_real_collect(self):
        """#671 真实上游：overview.collect 读到的登记视图（snap regs）与 worker 状态（caps）→ overview._to_worker → pool.claim_sources：
        同共享盘借来的组内服务器 fb（borrow_for 限 pa、pc）的 sched.json 带 claim，只列借给它（pd 不在内）、项目可用范围也允许它（pa 归普通账号 alice、fb 不归她，不列）、
        池里有共享清单的项目；池内成员领整池；独立主机与池外自用机不带。进入归还阶段（borrow.json returning）或 worker 没报 shq2 时不再领。
        池卡统计把借来的主机认领的行另算（aid：只给台数与行数）；借来的主机进入失联跟踪（失联满门槛时它认领的行冻结、收得回）。"""
        from labmon import overview as OV
        from labmon.state import load_json, save_json, state_dir
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools="""
[pools.a100]
label = "双机池"
hosts = ["h1", "h2"]
members = ["alice"]
""") + """
[fleet]
interval = 600

[[fleet.servers]]
id = "fb"
holder = "BB"
ssh = "root@10.0.0.11"
port = 15003
borrow_since = "2026-11-30 10:00"
borrow_for = ["pa", "pc"]
""")
        PJ.put_config("pc", 'id = "pc"\n', owner="boss")
        PJ.put_config("pd", 'id = "pd"\n', owner="boss")
        import time
        now = time.time()
        sh = {"wait_cap_min": 180, "half_life_h": 24, "use": {}, "weight": {}}
        st = {h: make_host_entry(h, gpus=2, busy_gpus=0, share=sh, t=now)["status"] for h in ("h1", "h2", "h3", "solo", "fb")}
        sl = {"root": "/data/lab/pc", "jobs": "jobs/s.txt", "project": "pc", "pool": "a100", "par": 2}
        for h in ("h1", "h2", "fb"):
            st[h].update(caps=["shq1", "shq2"], shared_pools=["a100"], shared_lists=[dict(sl, fc=h == "h1", next=int(now))],
                         todo=[{"project": "pc", "root": "/data/lab/pc", "queue": "jobs/s.txt", "jobs": ["s1", "s2", "s3"], "shared": "a100"}])
        st["fb"]["running"] = [{"name": "s1", "project": "pc", "root": "/data/lab/pc", "queue": "jobs/s.txt", "gpus": ["GPU-fb-0"], "t0": now - 60, "attempt": 1}]
        reg_part = "".join(f"{OV.REG} pool:a100/shared {p}.json {int(now)}\n" + json.dumps({"root": f"/data/lab/{p}", "jobs": "jobs/s.txt", "project": p}) + "\n"
                           for p in ("pa", "pc", "pd"))

        lost = set()

        def fake_fetch(h):
            if h["id"] in lost:
                return (None, "连不上")
            raw = ("\n" + OV.SEP + "\n").join([json.dumps(st[h["id"]]), "", "", str(int(now)), "", "", "",
                                                  reg_part if h.get("regs") is not None else "", ""])
            return (raw, None)

        def collect():
            with mock.patch.object(OV, "fetch", side_effect=fake_fetch), \
                        mock.patch.object(LS, "decide", return_value="primary"), \
                    mock.patch.object(LS, "primary", return_value=True), \
                    mock.patch.object(OV.L, "gather", side_effect=lambda items, fn, *a: ({"ok": True, "since": None}, {k: fn(v) for k, v in items.items()})):
                return OV.collect(use_ssh=True)
        snap = collect()
        hosts = {str(h["id"]): h for h in CF.user_hosts()}
        self.assertTrue(hosts["fb"]["borrow"])

        def claims(snap):
            _, for_host = OV._to_worker([], now, {}, snap, pool_map=CF.pools())
            return {hid: for_host(h)["sched.json"].get("claim") for hid, h in hosts.items()}
        self.assertEqual(claims(snap), {"h1": [{"pool": "a100", "projects": None}], "h2": [{"pool": "a100", "projects": None}],
                                        "h3": None, "solo": None, "fb": [{"pool": "a100", "projects": ["pc"]}]})
        pm = snap["pool"]["pools"][0]
        self.assertEqual((pm["queue"]["lists"], pm["queue"]["claims"], pm["queue"]["aid"], pm["queue"]["backlog"]), (3, {}, {"n": 1, "rows": 1}, 2))
        self.assertIn("借来的卡 1 台认领 1 行", P.queue_text(pm))
        st["fb"]["caps"] = ["shq1"]                                                    # 旧版 worker：不下发借用来源
        self.assertIsNone(claims(collect())["fb"])
        st["fb"]["caps"] = ["shq1", "shq2"]
        save_json(state_dir() / "borrow.json", {"fb": {"warned": [], "returning": round(now)}})
        self.assertIsNone(claims(collect())["fb"])                                     # 进入归还阶段：不再领
        lost.add("fb")
        collect()
        self.assertTrue(load_json(P.state_file(), {})["down_state"]["fb"].get("fails"))   # 借来的主机也跟踪失联（满门槛时它认领的行冻结）

    def test_real_collect_shared_empty_and_member_gate(self):
        """#671 PR4a（Codex 审查）真实上游：overview.collect 代读的共享登记 → _regs → pool 卡与 pool_activity；_to_worker → claim_sources。
        - 登记文件本身没有 empty：领这个池的各台状态 shared_lists 都报空的清单算跑完（池卡 lists、删池与换共享域不再被它挡住），有一台报没空就照算；
        - 项目主人已不是池成员（迁移前就被移出、或之后被移出）：池内各台不领它（claim 只列成员的项目），车道写明原因、不报队列进程不在；
          全是成员的项目时照旧不限（projects 为 None，新交的清单不等下一轮）。"""
        from labmon import overview as OV
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools="""
[pools.a100]
label = "双机池"
hosts = ["h1", "h2"]
members = ["alice", "bob"]
"""))
        PJ.put_config("pc", 'id = "pc"\n', owner="carol")                          # carol 是普通账号、不是池成员
        import time
        now = time.time()
        sh = {"wait_cap_min": 180, "half_life_h": 24, "use": {}, "weight": {}}
        st = {h: make_host_entry(h, gpus=2, busy_gpus=0, share=sh, t=now)["status"] for h in ("h1", "h2", "h3", "solo")}
        lists = {p: {"root": f"/data/lab/{p}", "jobs": "jobs/s.txt", "project": p, "pool": "a100", "par": 1} for p in ("pa", "pb")}
        for h in ("h1", "h2"):
            st[h].update(caps=["shq1", "shq2"], shared_pools=["a100"],
                         shared_lists=[dict(lists["pa"], empty=True), dict(lists["pb"], empty=h == "h1")])
        reg_part = "".join(f"{OV.REG} pool:a100/shared {p}.json {int(now)}\n" + json.dumps({"root": f"/data/lab/{p}", "jobs": "jobs/s.txt", "project": p}) + "\n"
                           for p in ("pa", "pb", "pc"))

        def fake_fetch(h):
            raw = ("\n" + OV.SEP + "\n").join([json.dumps(st[h["id"]]), "", "", str(int(now)), "", "", "",
                                                  reg_part if h.get("regs") is not None else "", ""])
            return (raw, None)
        with mock.patch.object(OV, "fetch", side_effect=fake_fetch), \
                mock.patch.object(LS, "decide", return_value="primary"), \
                mock.patch.object(LS, "primary", return_value=True), \
                mock.patch.object(OV.L, "gather", side_effect=lambda items, fn, *a: ({"ok": True, "since": None}, {k: fn(v) for k, v in items.items()})):
            snap = OV.collect(use_ssh=True)
        pool_reg = next(r for r in snap["regs"] if r["host"] == "pool:a100")
        self.assertEqual({q["project"]: bool(q.get("empty")) for q in pool_reg["queues"]}, {"pa": True, "pb": False, "pc": False})
        self.assertEqual(snap["pool"]["pools"][0]["queue"]["lists"], 2)             # pa 各台都报空：不算；pb 有一台没空、pc 没人报：照算
        self.assertEqual(P.pool_activity("a100", snap=snap), {"lists": 2})
        hosts = {str(h["id"]): h for h in CF.user_hosts()}
        _, for_host = OV._to_worker([], now, {}, snap, pool_map=CF.pools())
        self.assertEqual(for_host(hosts["h1"])["sched.json"].get("claim"), [{"pool": "a100", "projects": ["pa", "pb"]}])
        self.assertEqual(P.member_block("a100", "pc"), P.POOL_NOT_MEMBER)
        self.assertIsNone(P.member_block("a100", "pa"))
        self.assertIsNone(P.member_block("gone", "pc"))                            # 池已删：不在这里另说
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools='[pools.a100]\nlabel = "双机池"\nhosts = ["h1", "h2"]\nmembers = ["*"]\n'))
        _, for_host = OV._to_worker([], now, {}, snap, pool_map=CF.pools())
        self.assertEqual(for_host(hosts["h1"])["sched.json"].get("claim"), [{"pool": "a100", "projects": None}])

    def test_reg_cmd_reads_shared_dir_in_shell(self):
        """#581：代读登记的那段 shell 真跑一遍：只有 shared/ 的池伪主机目录也读回，归到池下带 shared；有状态的在用主机照旧跳过。"""
        import subprocess
        from labmon import overview as OV
        home = self.d / "wh"
        for sub, name, reg in (("pool:a100/shared", "s.json", {"root": "/data/lab/pa", "jobs": "jobs/s.txt", "project": "pa"}),
                               ("pool:a100/queues", "w.json", {"root": "/data/lab/pa", "jobs": "jobs/w.txt", "project": "pa"}),
                               ("h1/queues", "a.json", {"root": "/data/lab/pb", "jobs": "jobs/a.txt", "project": "pb"}),
                               ("h9/shared", "x.json", {"root": "/data/lab/px", "jobs": "jobs/x.txt", "project": "px"})):
            (home / "hosts" / sub).mkdir(parents=True, exist_ok=True)
            (home / "hosts" / sub / name).write_text(json.dumps(reg))
        (home / "hosts" / "h1" / "status.json").write_text("{}")
        cmd = OV._reg_cmd({"id": "h1", "worker_home": str(home), "regs": ["h1"]})
        out = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, check=True).stdout
        regs = OV._parse_regs(out)
        self.assertEqual(sorted(regs), ["pool:a100"])                  # h1 在用、有状态：跳过；h9 不是池，只有 shared 子目录的不认
        self.assertEqual(sorted((q["jobs"], q.get("shared")) for q in regs["pool:a100"]), [("jobs/s.txt", "a100"), ("jobs/w.txt", None)])

class DomainSharedTest(Base):
    """同盘域 domain（#671 B4）：项目可用算力里同一共享盘上的几台一起逐行领的共享清单。走真实上游：overview.collect 代读 hosts/domain/shared →
    _regs（每块盘一项）→ _to_worker → pool.claim_sources；worker add domain 经 api.worker 定盘、带 home 代办；check_compute_target 与 domain_home 判能不能用。"""

    def setUp(self):
        super().setUp()
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools="""
[pools.a100]
label = "双机池"
hosts = ["h1", "h2"]
members = ["alice", "bob"]
"""))
        PJ.put_config("pa", 'id = "pa"\n', owner="boss")
        PJ.put_config("pb", 'id = "pb"\n', owner="boss")

    def collect(self, st, reg_part, now):
        from labmon import overview as OV

        def fake_fetch(h):
            raw = ("\n" + OV.SEP + "\n").join([json.dumps(st[h["id"]]), "", "", str(int(now)), "", "", "",
                                                  reg_part if h.get("regs") is not None else "", ""])
            return (raw, None)
        with mock.patch.object(OV, "fetch", side_effect=fake_fetch), \
                mock.patch.object(LS, "decide", return_value="primary"), \
                mock.patch.object(LS, "primary", return_value=True), \
                mock.patch.object(OV.L, "gather", side_effect=lambda items, fn, *a: ({"ok": True, "since": None}, {k: fn(v) for k, v in items.items()})):
            return OV.collect(use_ssh=True)

    def test_domain_consumer_down_freezes_claims(self):
        # Codex 审查：领域清单的自用主机（不在池里、不是借来的）失联满 POOL_DOWN_S，它认领着的行也要冻结、retry --force 收得回；没配池时同样要记
        for pm in ({}, CF.pools()):
            save_json(P.state_file(), {})
            t0 = 1_700_000_000.0
            with mock.patch.object(LS, "primary", return_value=True):
                for dt in (0, 300, P.POOL_DOWN_S + 100):
                    down = dict(make_host_entry("h3", gpus=2, busy_gpus=0, t=t0 + dt), error="连不上")
                    P.tick([make_host_entry("h1", gpus=2, busy_gpus=0, t=t0 + dt), down], [], t0 + dt, pool_map=pm)
            self.assertNotIn("h3", P.live_hosts(), pm)
            self.assertTrue(P.frozen_claim("h3"), pm)
            self.assertFalse(P.frozen_claim("h1"), pm)

    def test_real_collect_domain_claims(self):
        from labmon import overview as OV
        import time
        now = time.time()
        sh = {"wait_cap_min": 180, "half_life_h": 24, "use": {}, "weight": {}}
        st = {h: make_host_entry(h, gpus=2, busy_gpus=0, share=sh, t=now)["status"] for h in ("h1", "h2", "h3", "solo")}
        for h in ("h1", "h2", "h3"):
            st[h]["caps"] = ["shq1", "shq2", "dom1"]
        st["solo"]["caps"] = ["shq1", "shq2"]                                        # 旧版 worker：没报 dom1，不领域
        reg_part = f"{OV.REG} domain/shared pa.json {int(now)}\n" + json.dumps({"root": "/data/lab/pa", "jobs": "jobs/s.txt", "project": "pa"}) + "\n"
        snap = self.collect(st, reg_part, now)
        dom = [r for r in snap["regs"] if r["host"] == "domain"]
        self.assertEqual([(r["state"], r["home"], [(q["jobs"], q.get("shared")) for q in r["queues"]]) for r in dom],
                         [("pool", "/data/lab/labmon", [("jobs/s.txt", "domain")])])
        self.assertEqual(dom[0]["label"], CF.DOMAIN_LABEL)
        sc = PJ.compute_scope("pa")
        self.assertTrue({"h3"} <= set(sc["static_hosts"]), sc)
        hosts = {str(h["id"]): h for h in CF.user_hosts()}
        _, for_host = OV._to_worker([], now, {}, snap, pool_map=CF.pools())
        claims = {hid: for_host(h)["sched.json"].get("claim") for hid, h in hosts.items()}
        want_dom = {hid: ({"pool": "domain", "projects": ["pa"]} if hid in sc["static_hosts"] else None) for hid in ("h1", "h2", "h3")}
        self.assertEqual(claims["h3"], [want_dom["h3"]])                           # 池外自用机：只领域
        for hid in ("h1", "h2"):                                                     # 池内成员：领自己的池，可用算力含它时另领域
            self.assertEqual(claims[hid], [{"pool": "a100", "projects": None}] + ([want_dom[hid]] if want_dom[hid] else []))
        self.assertIsNone(claims["solo"])
        self.assertEqual(P.domain_home("pa"), "/data/lab/labmon")
        self.assertIsNone(PJ.check_compute_target("pa", "domain"))

    def test_reg_cmd_reads_domain_dir_in_shell(self):
        import subprocess
        from labmon import overview as OV
        home = self.d / "wh"
        (home / "hosts" / "domain" / "shared").mkdir(parents=True)
        (home / "hosts" / "domain" / "shared" / "d.json").write_text(json.dumps({"root": "/data/lab/pa", "jobs": "jobs/d.txt", "project": "pa"}))
        cmd = OV._reg_cmd({"id": "h1", "worker_home": str(home), "regs": ["h1"]})
        regs = OV._parse_regs(subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, check=True).stdout)
        self.assertEqual([(q["jobs"], q.get("shared")) for q in regs["domain"]], [("jobs/d.txt", "domain")])

    def test_domain_home_needs_one_shared_disk(self):
        txt = (self.d / "hosts.toml").read_text().replace('id = "h3"\nssh = "root@10.0.0.3"\ndata_root = "/data/lab"\nworker_home = "/data/lab/labmon"',
                                                         'id = "h3"\nssh = "root@10.0.0.3"\ndata_root = "/data/other"\nworker_home = "/data/other/labmon"')
        (self.d / "hosts.toml").write_text(txt)
        with self.assertRaises(CF.ConfigError) as cm:
            P.domain_home("pa")
        self.assertIn("几个共享盘", str(cm.exception))
        self.assertIn("几个共享盘", PJ.check_compute_target("pa", "domain") or "")
        with mock.patch.object(LS, "need", return_value=None):
            PJ.set_compute("pa", ["h3"], "boss")
            self.assertEqual(P.domain_home("pa"), "/data/other/labmon")
            PJ.set_compute("pa", ["pool:a100"], "boss")                                # 只勾了池：池内各台按池领，域里没有它能用的自用主机
        self.assertIn("没有共享盘上的主机", PJ.check_compute_target("pa", "domain") or "")

    def test_domain_keeps_pool_user_root_fence(self):
        # Codex 审查：项目能用的主机在配了 user_root_prefix 的池里时，换成 domain 入口也要守那个池的目录围栏（新建、worker add、搬登记同一口径）；
        # 只有不在这种池里的主机时不设围栏，管理员照旧豁免
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools="""
[pools.a100]
label = "双机池"
hosts = ["h1", "h2"]
members = ["alice", "bob"]
user_root_prefix = "/data/lab/{user}"
"""))
        from labmon import queuectl as QC
        alice = who("alice")
        sc = {"static_hosts": ["h1", "h3"], "borrowed_hosts": []}
        with mock.patch.object(P.PJ, "compute_scope", return_value=sc):
            self.assertEqual([p["id"] for p in QC.domain_fence_pools("pa")], ["a100"])
            with self.assertRaises(QC.QueueError) as e:
                QC.check_user_root_fence(alice, "/data/lab/pa", hid="domain", project="pa")
            self.assertEqual(e.exception.code, 403)
            QC.check_user_root_fence(alice, "/data/lab/alice/pa", hid="domain", project="pa")
            QC.check_user_root_fence(who("boss", "admin"), "/data/lab/pa", hid="domain", project="pa")
            self.assertEqual(QC.user_root_prefix_for(alice, hid="domain", project="pa")[0], "/data/lab/alice")
            calls = []
            with mock.patch.object(W, "run_out", side_effect=lambda sub, hid, args, **kw: calls.append((sub, hid, kw.get("home"))) or (0, "已登记")), \
                    mock.patch.object(LS, "need", return_value=None):
                with self.assertRaises(QC.QueueError):
                    A.worker("add", "domain", ["/data/lab/pa", "jobs/d.txt"], project="pa", who=alice)
                self.assertEqual(calls, [])
                with self.assertRaisesRegex(CF.ConfigError, "清单目录位于 /data/lab/alice/ 下"):
                    S.reg_move("domain", [{"host": "h1", "project": "pa", "root": "/data/lab/pa", "jobs": "jobs/q.txt"}], who=alice)
                self.assertEqual(calls, [])
        with mock.patch.object(P.PJ, "compute_scope", return_value={"static_hosts": ["h3"], "borrowed_hosts": []}):
            self.assertEqual(QC.domain_fence_pools("pa"), [])
            QC.check_user_root_fence(alice, "/data/lab/pa", hid="domain", project="pa")

    def test_worker_add_domain_goes_to_project_disk(self):
        calls = []

        def fake_run_out(sub, hid, args, gpus=None, home=None, **kw):
            calls.append((sub, hid, args, home))
            return 0, "已登记"
        with mock.patch.object(W, "run_out", side_effect=fake_run_out), mock.patch.object(LS, "need", return_value=None):
            res = A.worker("add", "domain", ["/data/lab/pa", "jobs/d.txt"], project="pa")
            self.assertEqual(res["rc"], 0, res)
            res = A.worker("rm", "domain", ["/data/lab/pa", "jobs/d.txt"], project="pa")
            self.assertEqual(res["rc"], 0, res)
            res = A.worker("status", "domain", [])
        self.assertEqual(calls, [("add", "domain", ["/data/lab/pa", "jobs/d.txt"], "/data/lab/labmon"),
                                 ("rm", "domain", ["/data/lab/pa", "jobs/d.txt"], "/data/lab/labmon")])
        self.assertNotEqual(res["rc"], 0)
        cands = W.via_candidates("domain", "/data/lab/labmon")
        self.assertTrue({c["id"] for c in cands} <= {"h1", "h2", "h3", "solo"} and cands, cands)
        with self.assertRaises(CF.ConfigError):
            W.via_candidates("domain", None)


    def _two_disks(self, *static):
        """h3 挪到另一块盘 /data/other，项目 pa 的可用算力换成 static 这几台。"""
        txt = (self.d / "hosts.toml").read_text().replace('id = "h3"\nssh = "root@10.0.0.3"\ndata_root = "/data/lab"\nworker_home = "/data/lab/labmon"',
                                                         'id = "h3"\nssh = "root@10.0.0.3"\ndata_root = "/data/other"\nworker_home = "/data/other/labmon"')
        (self.d / "hosts.toml").write_text(txt)
        with mock.patch.object(LS, "need", return_value=None):
            PJ.set_compute("pa", list(static), "boss")

    def test_domain_stays_on_registered_disk(self):
        # #699 方向 A：一个项目的域登记只在一块盘上。已有登记时一律用它所在的盘：可用算力换到别的盘后新建被拒（409，先撤掉或搬走），
        # 已有清单照样只在它那块盘上撤；可用算力跨两块盘、其中一块是登记所在的盘时，新建落在登记那块
        A_HOME = "/data/lab/labmon"
        reg = {"root": "/data/lab/pa", "jobs": "jobs/d.txt", "project": "pa", "shared": "domain"}
        save_json(state_dir() / "snapshot.json", {"regs": [{"host": "domain", "home": A_HOME, "queues": [reg]}]})
        self._two_disks("h3")
        calls = []

        def fake_run_out(sub, hid, args, gpus=None, home=None, **kw):
            calls.append((sub, hid, home))
            return 0, "已登记"
        with mock.patch.object(W, "run_out", side_effect=fake_run_out), mock.patch.object(LS, "need", return_value=None):
            self.assertEqual(P.domain_home("pa"), A_HOME)                                     # 看、调已有清单：登记所在的盘
            with self.assertRaisesRegex(CF.ConfigError, "已登记在 /data/lab/labmon"):
                P.domain_home("pa", new=True)
            self.assertIn("已登记在", PJ.check_compute_target("pa", "domain") or "")
            res = A.worker("add", "domain", ["/data/other/pa", "jobs/n.txt"], project="pa")
            self.assertNotEqual(res["rc"], 0, res)
            self.assertEqual(calls, [])                                                       # 换盘后新建被拒，没连上去
            res = A.worker("rm", "domain", ["/data/lab/pa", "jobs/d.txt"])                     # 没带 --project：按这条登记的项目定盘
            self.assertEqual(res["rc"], 0, res)
            self.assertEqual(calls, [("rm", "domain", A_HOME)])
            calls.clear()
            self._two_disks("solo", "h3")                                                       # 可用算力跨两块盘：新建落在登记所在的那块
            res = A.worker("add", "domain", ["/data/lab/pa", "jobs/n.txt"], project="pa")
            self.assertEqual(res["rc"], 0, res)
            self.assertEqual(calls, [("add", "domain", A_HOME)])
        save_json(state_dir() / "snapshot.json", {"regs": []})
        self.assertIn("几个共享盘", PJ.check_compute_target("pa", "domain") or "")              # 还没有登记：可用算力要在一块盘上

    def test_domain_lane_reads_current_disk(self):
        # #699（Codex 审查）：读侧按本轮看到的登记定域盘，不让缓存的旧车道决定。先撤掉 A 盘上的、再在 B 盘新建以后，
        # 经真实的 reg_queues → with_queues：合成的域主机在 B 盘、新清单由 B 盘上的主机代读；旧车道过了 REG_GONE_S 不因别的盘上有慢主机而算“暂时看不到”
        from labmon import collect as C
        self._two_disks("h3")
        cfg = PJ.load_cfg("pa")
        sd = self.d / "out" / ".labmon"
        sd.mkdir(parents=True)
        t = 1_700_000_000.0
        reg = lambda home, root, jobs: {"host": "domain", "state": "pool", "home": home, "stale": False,  # noqa: E731
                                        "queues": [{"root": root, "jobs": jobs, "project": "pa", "shared": "domain"}]}
        C.lanes_cfg(cfg, {"regs": [reg("/data/lab/labmon", "/data/lab/pa", "jobs/old.txt")]}, sd, t)
        cur = {"regs": [reg("/data/other/labmon", "/data/other/pa", "jobs/new.txt")]}
        e = C.lanes_cfg(cfg, cur, sd, t + 30)
        dom = next(h for h in e["hosts"] if h["id"] == "domain")
        self.assertEqual(dom["worker_home"].rstrip("/"), "/data/other/labmon")
        lanes = {q["jobs"]: q for q in e["queues"] if q["host"] == "domain"}
        self.assertEqual(set(lanes), {"jobs/old.txt", "jobs/new.txt"})                    # 旧车道还在 REG_KEEP_S 里
        self.assertEqual(lanes["jobs/new.txt"]["read_via"], "h3")
        h3 = {"host": "h3", "state": "active", "home": "/data/other/labmon", "stale": False, "queues": []}
        qs, _ = C.reg_queues(cfg, cur["regs"] + [h3], load_json(sd / "reg_lanes.json", {}), t + C.REG_GONE_S + 60, {"h3"})   # B 盘上的 h3 慢：只影响 B 盘上的域车道
        live = {q["jobs"]: q["reg_live"] for q in qs if q.get("host") == "domain"}
        self.assertEqual(live, {"jobs/old.txt": False, "jobs/new.txt": True})

    def test_project_idle_checks_only_own_domain_disk(self):
        # #699 扫查：删项目前核收尾，域按本项目那一项（有本项目清单的）定盘；登记视图里别的项目在另一块盘上的域项不顶掉它，
        # 那块盘上没有在用主机也不该挡住本项目
        from labmon import overview as OV
        dom = lambda home, pid: {"host": "domain", "state": "pool", "home": home, "queues": [{"root": "/x/" + pid, "jobs": "j.txt", "project": pid, "shared": "domain"}]}  # noqa: E731
        glob = {"hosts": [], "regs": [dom("/data/lab/labmon", "pa"), dom("/data/nowhere/labmon", "pb")]}
        seen = []

        class Stop(Exception):
            pass

        def fake_gather(targets, fn, *a):
            seen.append(sorted(targets))
            raise Stop
        with mock.patch.object(OV.L, "gather", side_effect=fake_gather), self.assertRaises(Stop):
            OV.check_project_idle("pa", {"regs": []}, {"hosts": []}, {"hosts": [], "lanes": []}, glob)
        self.assertEqual(seen, [[("shared", "/data/lab/labmon")]])

    def test_domain_regs_on_two_disks_not_merged(self):
        # #699：登记分在两块盘上（快照没跟上时两次新建撞了）不猜：同一路径两块盘都有的拒绝，只在一块盘上的清单可以单独撤，新建一律拒
        A_HOME, B_HOME = "/data/lab/labmon", "/data/other/labmon"
        same = {"root": "/data/lab/pa", "jobs": "jobs/d.txt", "project": "pa", "shared": "domain"}
        only_b = {"root": "/data/lab/pa", "jobs": "jobs/b.txt", "project": "pa", "shared": "domain"}
        save_json(state_dir() / "snapshot.json", {"regs": [{"host": "domain", "home": B_HOME, "queues": [same, only_b]},
                                                                {"host": "domain", "home": A_HOME, "queues": [same]}]})
        self._two_disks("solo", "h3")
        calls = []
        with mock.patch.object(W, "run_out", side_effect=lambda sub, hid, args, gpus=None, home=None, **kw: calls.append((sub, home)) or (0, "ok")), \
                mock.patch.object(LS, "need", return_value=None):
            res = A.worker("rm", "domain", ["/data/lab/pa", "jobs/d.txt"], project="pa")
            self.assertNotEqual(res["rc"], 0, res)
            self.assertEqual(calls, [])
            res = A.worker("rm", "domain", ["/data/lab/pa", "jobs/b.txt"], project="pa")
            self.assertEqual(res["rc"], 0, res)
            self.assertEqual(calls, [("rm", B_HOME)])
            with self.assertRaisesRegex(CF.ConfigError, "分在几块共享盘上"):
                P.domain_home("pa", new=True, root="/data/lab/pa", jobs="jobs/b.txt")


class PoolInfraTest(Base):
    def test_locate_and_worker_rm(self):
        """池里的清单只登记在池入口（共享队列，#671 PR4a）：pool.locate 只在池入口的登记里找（含命名池），找不到落回池入口；普通主机登记不被误认。"""
        snap = {"regs": [
            {"host": "pool", "state": "pool", "queues": [{"root": "/r/x", "jobs": "jobs/x.txt", "project": "p", "shared": "pool"}]},
            {"host": "pool:a100", "state": "pool", "queues": [{"root": "/r/m", "jobs": "jobs/m.txt", "project": "p", "shared": "a100"}]},
            {"host": "here", "state": "active", "queues": [{"root": "/r/z", "jobs": "jobs/z.txt", "project": "p"}]},
        ]}
        self.assertEqual(P.locate("/r/x/", "jobs/x.txt", snap), "pool")
        self.assertEqual(P.locate("/r/m", "jobs/m.txt", snap, pid="a100"), "pool:a100")
        self.assertEqual(P.locate("/r/m", "jobs/m.txt", snap), "pool:a100")
        self.assertEqual(P.locate("/r/z", "jobs/z.txt", snap), "pool")
        self.assertEqual(P.locate("/r/z", "jobs/z.txt", snap, pid="a100"), "pool:a100")
        self.assertEqual(P.locate("/r/none", "jobs/none.txt", snap), "pool")
        self.assertEqual(W.via("pool")["id"], "here")
        got = []
        with mock.patch.object(W, "run_out", side_effect=lambda *a, **k: got.append(a) or (0, "ok\n")), \
                mock.patch.object(P, "locate", return_value="here"), \
                mock.patch.object(A, "resolve_pool", return_value={"id": "pool", "host_id": "pool", "label": "算力池", "hosts": ["here"], "active_hosts": ["here"]}):
            r = A.worker("rm", "pool", ["/r/y", "jobs/y.txt"])
        self.assertEqual(r["rc"], 0)
        self.assertEqual(got[0][:2], ("rm", "here"))


class PoolGuiManagementTest(Base):
    """Issue #240：管理员 GUI 可视化新建/编辑/删除共有型算力池，含原子写入、强校验与安全红线。"""

    def setUp(self):
        super().setUp()
        self.hosts_toml = """# 保留顶部注释
[[hosts]]
id = "h1"
ssh = "root@10.0.0.1"
data_root = "/data/lab"
worker_home = "/data/lab/labmon"
label = "A100-1"

[[hosts]]
id = "h2"
ssh = "root@10.0.0.2"
data_root = "/data/lab"
worker_home = "/data/lab/labmon"
label = "A100-2"

[[hosts]]
id = "h3"
ssh = "root@10.0.0.3"
data_root = "/data/other"
worker_home = "/data/other/labmon"
label = "异域机"

[[hosts]]
id = "ind1"
ssh = "root@10.0.0.4"
standalone = true
label = "独立机"

[[hosts]]
id = "local1"
label = "看板本机"

[[hosts]]
id = "ret1"
ssh = "root@10.0.0.5"
data_root = "/data/lab"
worker_home = "/data/lab/labmon"
returned = "2026-11-20"
label = "已归还机"

[[hosts]]
id = "swp1"
ssh = "root@10.0.0.6"
data_root = "/data/lab"
worker_home = "/data/lab/labmon"
borrow_until = "2026-12-01 18:00"
borrow_from = "AA"
label = "借用机"

[fleet]
interval = 600

[[fleet.servers]]
id = "fsrv1"
holder = "AA"
ssh = "root@10.0.0.9"
port = 15001
pool = "P"
"""
        (self.d / "hosts.toml").write_text(self.hosts_toml)

    def test_save_edit_remove_pool_atomic_and_events(self):
        """save_pool / remove_pool 原子改写 hosts.toml，保留原注释与其他段，记录 config 事件。"""
        res = CF.save_pool("a100", label="A100 共有池", hosts=["h1", "h2"], members=["alice", "Bob"],
                           exclusive=True, create=True, by="boss")
        self.assertTrue(res["changed"])
        self.assertEqual(res["pool"]["host_id"], "pool:a100")
        self.assertEqual(res["pool"]["members"], ["alice", "bob"])
        text = (self.d / "hosts.toml").read_text()
        self.assertIn("# 保留顶部注释", text)
        self.assertIn("[pools.a100]", text)
        # 无变动编辑短路不重写
        res_same = CF.save_pool("a100", label="A100 共有池", hosts=["h1", "h2"], members=["alice", "bob"],
                                exclusive=True, create=False, by="boss")
        self.assertFalse(res_same["changed"])
        # 编辑改开放模式、通配成员、移出 h2（提示它不再认领本池的行）
        res2 = CF.save_pool("a100", label="A100 开放池", hosts=["h1"], members=["alice", "*"],
                            exclusive=False, create=False, by="boss")
        self.assertTrue(res2["changed"])
        self.assertFalse(res2["pool"]["exclusive"])
        self.assertEqual(res2["pool"]["members"], ["*"])
        self.assertEqual(res2["pool"]["hosts"], ["h1"])
        self.assertIn("h2", res2["msg"])
        self.assertIn("不再认领", res2["msg"])
        # 支持默认池 [pools.pool] 与命名池共存
        res_def = CF.save_pool("pool", label="默认池", hosts=["h2"], members=[], exclusive=True, create=True, by="boss")
        self.assertEqual(res_def["pool"]["host_id"], "pool")
        self.assertEqual(set(CF.pools()), {"a100", "pool"})
        # 删除两个池
        msg1 = CF.remove_pool("a100", by="boss", snap={"regs": [], "pool": {"lists": {}}})
        self.assertIn("已删除", msg1)
        self.assertEqual(list(CF.pools()), ["pool"])
        CF.remove_pool("pool", by="boss", snap={"regs": [], "pool": {"lists": {}}})
        self.assertEqual(CF.pools(), {})
        self.assertIn("# 保留顶部注释", (self.d / "hosts.toml").read_text())
        evs = RC.records(cat="config")
        self.assertTrue(any("新建了共有算力池" in e["msg"] for e in evs), evs)
        self.assertTrue(any("删除了共有算力池" in e["msg"] for e in evs), evs)

    def test_save_pool_validation_rejects_invalid_inputs(self):
        """save_pool 复用 pools() 强校验并拦截非法 id、保留名、重名、异域、互斥、独立/借用/本机/归还机与未知账号。"""
        CF.save_pool("a100", label="已有池", hosts=["h1"], members=["alice"], create=True, by="boss")
        bad_cases = [
            # 非法 id / 保留名 / 重名 / 已存在 / 不存在
            (dict(pid="Bad!", hosts=["h2"], create=True), "不合法"),
            (dict(pid="new", hosts=["h2"], create=True), "保留名"),
            (dict(pid="edit", hosts=["h2"], create=True), "保留名"),
            (dict(pid="h1", hosts=["h2"], create=True), "重名"),
            (dict(pid="fsrv1", hosts=["h2"], create=True), "重名"),
            (dict(pid="a100", hosts=["h2"], create=True), "已存在"),
            (dict(pid="nope", hosts=["h2"], create=False), "找不到"),
            # 非法主机组合
            (dict(pid="p2", hosts=[], create=True), "至少选择"),
            (dict(pid="p2", hosts=["nohost"], create=True), "不在 [[hosts]]"),
            (dict(pid="p2", hosts=["h1"], create=True), "同时出现"),
            (dict(pid="p2", hosts=["h2", "h3"], create=True), "worker_home"),
            (dict(pid="p2", hosts=["ind1"], create=True), "不可加入共有算力池"),
            (dict(pid="p2", hosts=["local1"], create=True), "本机或回环"),
            (dict(pid="p2", hosts=["swp1"], create=True), "借用"),
            (dict(pid="p2", hosts=["ret1"], create=True), "已归还"),
            (dict(pid="p2", hosts=["fsrv1"], create=True), "组内服务器"),
            # 成员账号不存在 / 名称超长
            (dict(pid="p2", hosts=["h2"], members=["ghost"], create=True), "账号不存在"),
            (dict(pid="p2", hosts=["h2"], label="x" * 41, create=True), "最多"),
        ]
        before = (self.d / "hosts.toml").read_text()
        for kw, expect in bad_cases:
            with self.assertRaises(CF.ConfigError, msg=str(kw)) as e:
                CF.save_pool(**kw, by="boss")
            self.assertIn(expect, str(e.exception))
        # 所有失败校验均未污染 hosts.toml
        self.assertEqual((self.d / "hosts.toml").read_text(), before)

    def test_remove_pool_guards_active_lists(self):
        """共享队列里还有清单时默认阻止删除并提示条数（旧的整条登记不算），force=True 可强制删除。"""
        CF.save_pool("a100", label="A100 池", hosts=["h1", "h2"], members=["alice"], create=True, by="boss")
        snap = {
            "regs": [
                {"host": "pool:a100", "state": "pool", "queues": [
                    {"root": "/data/lab/pa", "jobs": "jobs/q1.txt", "project": "pa", "shared": "a100"},
                    {"root": "/data/lab/pa", "jobs": "jobs/q0.txt", "project": "pa", "shared": "a100", "empty": True},
                    {"root": "/data/lab/pa", "jobs": "jobs/q3.txt", "project": "pa", "shared": "a100"},
                    {"root": "/data/lab/pa", "jobs": "jobs/q2.txt", "project": "pa"},
                ]},
            ],
        }
        with self.assertRaises(CF.ConfigError) as e:
            CF.remove_pool("a100", force=False, by="boss", snap=snap)
        self.assertIn("2 条没跑完的清单", str(e.exception))
        msg = CF.remove_pool("a100", force=True, by="boss", snap=snap)
        self.assertIn("已删除", msg)
        self.assertIn("不受中断", msg)
        self.assertEqual(CF.pools(), {})

    def test_manage_data_structure(self):
        """pool.manage_data 准确返回候选主机（含 worker_home / pool_id / 不可入池原因）与普通用户列表（不含管理员）。"""
        CF.save_pool("a100", label="A100 池", hosts=["h1"], members=["alice"], create=True, by="boss")
        data = P.manage_data({"regs": [], "pool": {"lists": {}}})
        by_id = {h["id"]: h for h in data["hosts"]}
        self.assertTrue(by_id["h1"]["eligible"])
        self.assertEqual(by_id["h1"]["pool_id"], "a100")
        self.assertTrue(by_id["h2"]["eligible"])
        self.assertIsNone(by_id["h2"]["pool_id"])
        self.assertEqual(by_id["h3"]["worker_home"], "/data/other/labmon")
        self.assertFalse(by_id["ind1"]["eligible"])
        self.assertEqual(by_id["ind1"]["why"], CF.supports(CF.host_caps({"id": "ind1", "standalone": True}), "pool_join")[1])
        self.assertFalse(by_id["local1"]["eligible"])
        self.assertFalse(by_id["ret1"]["eligible"])
        self.assertFalse(by_id["swp1"]["eligible"])
        self.assertNotIn("fsrv1", by_id)
        # #330：未接入 [[hosts]] 的 [[fleet.servers]] 应出现在 fleet_servers 列表
        fs_by_id = {f["id"]: f for f in data["fleet_servers"]}
        self.assertIn("fsrv1", fs_by_id)
        self.assertEqual(fs_by_id["fsrv1"]["holder"], "AA")
        self.assertEqual(fs_by_id["fsrv1"]["pool"], "P")
        self.assertEqual(fs_by_id["fsrv1"]["state"], "member")
        self.assertTrue(fs_by_id["fsrv1"]["can_promote"])
        self.assertIn("尚未登记为常驻主机", fs_by_id["fsrv1"]["why"])
        self.assertNotIn("请先在 hosts.toml 登记", fs_by_id["fsrv1"]["why"])
        unames = [u["name"] for u in data["users"]]
        self.assertIn("alice", unames)
        self.assertNotIn("boss", unames)

    def test_multiuser_user_root_prefix_and_fleet_servers_visibility(self):
        """#330：save_pool 读写/清除 user_root_prefix、异域报错清晰指引、manage_data 返回未入池组内服务器及原因并去重已入 [[hosts]] 机器。"""
        # 1. save_pool 支持新建/保留/修改/清除 user_root_prefix，拦截非法路径
        res = CF.save_pool("a100", label="多用户池", hosts=["h1", "h2"], members=["alice"],
                           exclusive=True, user_root_prefix="/root/data1/{user}", create=True, by="boss")
        self.assertEqual(res["pool"]["user_root_prefix"], "/root/data1/{user}")
        # 未传 user_root_prefix 时保持原值
        res_keep = CF.save_pool("a100", label="多用户池2", hosts=["h1", "h2"], members=["alice"],
                                exclusive=True, create=False, by="boss")
        self.assertEqual(res_keep["pool"]["user_root_prefix"], "/root/data1/{user}")
        # 改为 {person} 占位符
        res_p = CF.save_pool("a100", label="多用户池2", hosts=["h1", "h2"], members=["alice"],
                             exclusive=True, user_root_prefix="/root/data1/{person}", create=False, by="boss")
        self.assertEqual(res_p["pool"]["user_root_prefix"], "/root/data1/{person}")
        # 传空字符串清除
        res_clr = CF.save_pool("a100", label="多用户池2", hosts=["h1", "h2"], members=["alice"],
                               exclusive=True, user_root_prefix="", create=False, by="boss")
        self.assertIsNone(res_clr["pool"]["user_root_prefix"])
        # 非法相对路径 / .. 拦截
        for bad_urp in ("relative/dir", "/root/../etc", "/root/a\nb"):
            with self.assertRaises(CF.ConfigError):
                CF.save_pool("a100", label="多用户池2", hosts=["h1", "h2"], members=["alice"],
                             exclusive=True, user_root_prefix=bad_urp, create=False, by="boss")

        # 2. 不同 worker_home 报错应明确区分调度元数据目录并提示如何统一
        with self.assertRaises(CF.ConfigError) as cm:
            CF.save_pool("a100", label="多用户池2", hosts=["h1", "h3"], members=["alice"], create=False, by="boss")
        self.assertIn("调度元数据目录", str(cm.exception))
        self.assertIn("user_root_prefix", str(cm.exception))
        self.assertIn("重启对应 worker", str(cm.exception))

        # 3. manage_data 返回 pools[].user_root_prefix 与各类未接入 [[hosts]] 的 [[fleet.servers]]，并去重已入 [[hosts]] 项
        CF.save_pool("a100", label="多用户池2", hosts=["h1"], members=["alice"],
                     exclusive=True, user_root_prefix="/root/data1/{user}", create=False, by="boss")
        extra_fleet = """
[[fleet.servers]]
id = "fsrv_hosted"
holder = "AA"
ssh = "root@10.0.0.1"
pool = "P"

[[fleet.servers]]
id = "fsrv_optout"
holder = "AA"
ssh = "root@10.0.0.10"
port = 15002
pool = "P"
manage = false

[[fleet.servers]]
id = "fsrv_borrow"
holder = "BB"
ssh = "root@10.0.0.11"
port = 15003
pool = "P"
borrow_since = "2026-11-30 10:00"

[[fleet.servers]]
id = "fsrv_noacct"
holder = "DD"
ssh = "root@10.0.0.13"
port = 15005
pool = "P2"
"""
        (self.d / "hosts.toml").write_text((self.d / "hosts.toml").read_text() + extra_fleet)
        data = P.manage_data({"regs": [], "pool": {"lists": {}}})
        p_a100 = next(x for x in data["pools"] if x["id"] == "a100")
        self.assertEqual(p_a100["user_root_prefix"], "/root/data1/{user}")
        fs_map = {x["id"]: x for x in data["fleet_servers"]}
        # fsrv_hosted 与 [[hosts]] h1 的 ssh+port 相同，应被 member_manage_state(hosted=True) 去重
        self.assertNotIn("fsrv_hosted", fs_map)
        self.assertEqual(fs_map["fsrv1"]["state"], "member")
        self.assertIn("仅本人调度", fs_map["fsrv1"]["status"])
        self.assertEqual(fs_map["fsrv_optout"]["state"], "monitor_only")
        self.assertIn("仅监控", fs_map["fsrv_optout"]["why"])
        self.assertEqual(fs_map["fsrv_borrow"]["state"], "borrowed")
        self.assertEqual(
            fs_map["fsrv_borrow"]["why"],
            CF.supports(CF.host_caps({"id": "fsrv_borrow", "borrow": {"holder": "BB", "since": 1}}, pool_map={}), "pool_join")[1],
        )
        self.assertEqual(fs_map["fsrv_noacct"]["state"], "no_account")
        self.assertIn("未开通看板账号", fs_map["fsrv_noacct"]["why"])

    def test_http_routes_security_lan_user_standby(self):
        """HTTP 接口安全红线：内网管理员读写正常并唤醒采集；普通用户 403；公网（含开启 public_ops 管理员）一律 404；备用机写操作 409。"""
        import threading
        import urllib.error
        import urllib.request
        from fixtures import board

        srv = board(self, scopes=("admin",), name="boss", role="admin")
        pub = S.Listener(("127.0.0.1", 0), srv)
        threading.Thread(target=pub.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(pub.server_close)
        self.addCleanup(pub.shutdown)

        # 开启 boss 的公网平台操作，验证池管理仍严格 lan=True 绝不随 public_ops 开放
        U.set_public_ops("boss", True, "test")
        admin_tok = make_token("boss", role="admin", scopes=("admin",))
        user_tok = make_token("alice", role="user", scopes=("read", "project"))
        lan_base = f"http://127.0.0.1:{srv.server_address[1]}"
        pub_base = f"http://127.0.0.1:{pub.server_address[1]}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def call(base: str, method: str, path: str, tok: str, body: dict | None = None):
            data = json.dumps(body).encode() if body is not None else None
            hdr = {"Authorization": f"Bearer {tok}"}
            if method == "POST":
                hdr["Content-Type"] = "application/json"
            req = urllib.request.Request(base + path, data=data, method=method, headers=hdr)
            try:
                with opener.open(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode())

        with mock.patch.object(LS, "primary", return_value=True):
            # 1. 内网管理员读取 options、新建、编辑、删除
            st, data = call(lan_base, "GET", "/api/pools/options", admin_tok)
            self.assertEqual(st, 200, data)
            self.assertTrue(any(h["id"] == "h1" for h in data["hosts"]))
            self.assertTrue(any(f["id"] == "fsrv1" for f in data["fleet_servers"]))
            self.assertTrue(any(u["name"] == "alice" for u in data["users"]))

            srv.overview.wake.clear()
            st, out = call(lan_base, "POST", "/api/pools/save", admin_tok,
                           {"id": "a100", "label": "A100 池", "hosts": ["h1", "h2"], "members": ["alice"],
                            "exclusive": True, "user_root_prefix": "/root/data1/{user}", "create": True})
            self.assertEqual(st, 200, out)
            self.assertTrue(srv.overview.wake.is_set())
            self.assertIn("a100", CF.pools())
            self.assertEqual(CF.pools()["a100"]["user_root_prefix"], "/root/data1/{user}")
            # #671 PR4a：池只用共享队列，没有调度方式开关；旧客户端带的 shared 不认、不写进 hosts.toml
            st, out = call(lan_base, "POST", "/api/pools/save", admin_tok,
                           {"id": "a100", "label": "A100 池", "hosts": ["h1", "h2"], "members": ["alice"], "shared": True})
            self.assertEqual(st, 200, out)
            self.assertNotIn("shared", CF.pools()["a100"])
            self.assertNotIn("shared", (self.d / "hosts.toml").read_text())

            # 2. 普通用户一律 403
            for method, path, body in (
                ("GET", "/api/pools/options", None),
                ("POST", "/api/pools/save", {"id": "p2", "hosts": ["h3"], "members": [], "create": True}),
                ("POST", "/api/pools/remove", {"id": "a100"}),
                ("POST", "/api/fleet/promote", {"id": "fsrv1", "confirmed": True}),
                ("POST", "/api/fleet/demote", {"id": "fsrv1"}),
            ):
                st, err = call(lan_base, method, path, user_tok, body)
                self.assertEqual(st, 403, f"普通用户应 403：{method} {path} → {st} {err}")

            # 3. 公网入口（即使管理员开启了 public_ops）一律 404
            for method, path, body in (
                ("GET", "/api/pools/options", None),
                ("POST", "/api/pools/save", {"id": "p2", "hosts": ["h3"], "members": [], "create": True}),
                ("POST", "/api/pools/remove", {"id": "a100"}),
                ("POST", "/api/fleet/promote", {"id": "fsrv1", "confirmed": True}),
                ("POST", "/api/fleet/demote", {"id": "fsrv1"}),
            ):
                st, err = call(pub_base, method, path, admin_tok, body)
                self.assertEqual(st, 404, f"公网入口应 404：{method} {path} → {st} {err}")

            # 4. 校验失败返回 409（含未确认 confirmed=false）
            st, err = call(lan_base, "POST", "/api/pools/save", admin_tok,
                           {"id": "bad_mix", "hosts": ["h1", "h3"], "members": [], "create": True})
            self.assertEqual(st, 409, err)
            st, err = call(lan_base, "POST", "/api/fleet/promote", admin_tok,
                           {"id": "fsrv1", "confirmed": False})
            self.assertEqual(st, 409, err)
            st, err = call(lan_base, "POST", "/api/fleet/promote", admin_tok,
                           {"id": "fsrv1", "confirmed": "yes"})
            self.assertEqual(st, 400, err)

            # 4b. 内网管理员一键 promote 与 demote（均唤醒采集并写 config 审计）
            srv.overview.wake.clear()
            st, out = call(lan_base, "POST", "/api/fleet/promote", admin_tok,
                           {"id": "fsrv1", "confirmed": True})
            self.assertEqual(st, 200, out)
            self.assertTrue(srv.overview.wake.is_set())
            self.assertEqual(out["id"], "fsrv1")
            st, opts2 = call(lan_base, "GET", "/api/pools/options", admin_tok)
            self.assertEqual(st, 200, opts2)
            self.assertTrue(any(h["id"] == "fsrv1" and h["from_fleet"] and h["can_demote"] for h in opts2["hosts"]))
            self.assertFalse(any(f["id"] == "fsrv1" for f in opts2["fleet_servers"]))

            srv.overview.wake.clear()
            st, out = call(lan_base, "POST", "/api/fleet/demote", admin_tok, {"id": "fsrv1"})
            self.assertEqual(st, 200, out)
            self.assertTrue(srv.overview.wake.is_set())
            st, opts3 = call(lan_base, "GET", "/api/pools/options", admin_tok)
            self.assertEqual(st, 200, opts3)
            self.assertFalse(any(h["id"] == "fsrv1" for h in opts3["hosts"]))
            self.assertTrue(any(f["id"] == "fsrv1" and f["can_promote"] for f in opts3["fleet_servers"]))

            # 5. 内网管理员正常删除
            srv.overview.wake.clear()
            st, out = call(lan_base, "POST", "/api/pools/remove", admin_tok, {"id": "a100"})
            self.assertEqual(st, 200, out)
            self.assertTrue(srv.overview.wake.is_set())
            self.assertEqual(CF.pools(), {})

        # 6. 备用机拦截写操作返回 409（含 standby=True）
        with mock.patch.object(LS, "primary", return_value=False):
            st, err = call(lan_base, "POST", "/api/pools/save", admin_tok,
                           {"id": "sb", "hosts": ["h1"], "members": [], "create": True})
            self.assertEqual(st, 409, err)
            self.assertTrue(err.get("standby"))
            st, err = call(lan_base, "POST", "/api/pools/remove", admin_tok, {"id": "sb"})
            self.assertEqual(st, 409, err)
            self.assertTrue(err.get("standby"))
            st, err = call(lan_base, "POST", "/api/fleet/promote", admin_tok, {"id": "fsrv1", "confirmed": True})
            self.assertEqual(st, 409, err)
            self.assertTrue(err.get("standby"))
            st, err = call(lan_base, "POST", "/api/fleet/demote", admin_tok, {"id": "fsrv1"})
            self.assertEqual(st, 409, err)
            self.assertTrue(err.get("standby"))

    def test_promote_and_demote_fleet_server_lifecycle(self):
        """#434：promote/demote 继承字段、拦截各类边界条件（未确认/借用中/已登记/入池中/有活跃任务/非组内来源）并记审计（关了机的已删掉登记，#632）。"""
        from labmon.state import load_rows, state_dir

        extra = """
[[fleet.servers]]
id = "fsrv_borrow"
holder = "BB"
ssh = "root@10.0.0.21"
port = 15021
pool = "P"
borrow_since = "2026-11-30 10:00"

[[fleet.servers]]
id = "fsrv_custom"
holder = "DD"
label = "DD-A100"
ssh = "root@10.0.0.23"
port = 15023
pool = "P"
worker_home = "/data/lab/labmon"
ka_bin = "/data/lab/ka/bin"
"""
        (self.d / "hosts.toml").write_text((self.d / "hosts.toml").read_text() + extra)

        with mock.patch.object(LS, "primary", return_value=True):
            # 未确认拒绝
            with self.assertRaises(CF.ConfigError):
                P.promote_fleet_server("fsrv_custom", confirmed=False, by="boss")
            # 不存在（含关机删掉了登记的）、借用中拒绝
            with self.assertRaises(CF.ConfigError):
                P.promote_fleet_server("no_such", confirmed=True, by="boss")
            with self.assertRaises(CF.ConfigError):
                P.promote_fleet_server("fsrv_borrow", confirmed=True, by="boss")

            # 正常 promote：继承 label/ssh/port/worker_home/ka_bin，写入 worker=auto、share=pool
            res = P.promote_fleet_server("fsrv_custom", confirmed=True, by="boss")
            self.assertEqual(res["id"], "fsrv_custom")
            raw = CF._read_toml(self.d / "hosts.toml")
            h_ent = next(h for h in raw["hosts"] if h["id"] == "fsrv_custom")
            self.assertEqual(h_ent["label"], "DD-A100")
            self.assertEqual(h_ent["ssh"], "root@10.0.0.23")
            self.assertEqual(h_ent["port"], 15023)
            self.assertEqual(h_ent["worker_home"], "/data/lab/labmon")
            self.assertEqual(h_ent["ka_bin"], "/data/lab/ka/bin")
            self.assertEqual(h_ent["worker"], "auto")
            self.assertEqual(h_ent["share"], "pool")
            self.assertIn("known_hosts", h_ent)

            # 重复 promote 拒绝
            with self.assertRaises(CF.ConfigError):
                P.promote_fleet_server("fsrv_custom", confirmed=True, by="boss")

            # 非源自组内服务器的常驻主机不能 demote
            with self.assertRaises(CF.ConfigError):
                P.demote_fleet_server("h1", by="boss", snap={"hosts": [], "regs": []})

            # 入池后不可 demote
            CF.save_pool("p_test", label="测试池", hosts=["fsrv_custom"], members=["alice"], create=True, by="boss")
            with self.assertRaises(CF.ConfigError) as cm:
                P.demote_fleet_server("fsrv_custom", by="boss", snap={"hosts": [], "regs": []})
            self.assertIn("测试池", str(cm.exception))
            CF.remove_pool("p_test", by="boss", snap={"regs": [], "pool": {"lists": {}}})

            # 有在跑任务、排队任务或活跃登记队列时不可 demote，且 manage_data 标 can_demote=False
            snap_run = {"hosts": [{"id": "fsrv_custom", "status": {"running": [{"name": "j1"}], "waiting": []}}], "regs": []}
            data_run = P.manage_data(snap_run)
            hc = next(h for h in data_run["hosts"] if h["id"] == "fsrv_custom")
            self.assertTrue(hc["from_fleet"])
            self.assertFalse(hc["can_demote"])
            self.assertIn("1 个在跑", hc["demote_why"])
            with self.assertRaises(CF.ConfigError):
                P.demote_fleet_server("fsrv_custom", by="boss", snap=snap_run)

            snap_wait = {"hosts": [{"id": "fsrv_custom", "status": {"running": [], "waiting": [{"name": "j2"}]}}], "regs": []}
            with self.assertRaises(CF.ConfigError):
                P.demote_fleet_server("fsrv_custom", by="boss", snap=snap_wait)

            snap_reg = {"hosts": [], "regs": [{"host": "fsrv_custom", "queues": [{"root": "/r", "jobs": "q.txt", "empty": False}]}]}
            with self.assertRaises(CF.ConfigError):
                P.demote_fleet_server("fsrv_custom", by="boss", snap=snap_reg)

            # 空闲且未入池时正常 demote，移除 [[hosts]] 块并记审计
            res_d = P.demote_fleet_server("fsrv_custom", by="boss", snap={"hosts": [], "regs": []})
            self.assertEqual(res_d["id"], "fsrv_custom")
            raw2 = CF._read_toml(self.d / "hosts.toml")
            self.assertFalse(any(h["id"] == "fsrv_custom" for h in raw2["hosts"]))
            from labmon.records import records
            evs = records()
            msgs = [e.get("msg", "") for e in evs if e.get("kind") == "config" and e.get("host") == "fsrv_custom"]
            self.assertTrue(any("登记为常驻主机" in m for m in msgs), msgs)
            self.assertTrue(any("撤回组内服务器" in m for m in msgs), msgs)

    def test_promote_demote_codex_fixes(self):
        """#434 审查回归：受限 worker 权限模式切换、唯一显示名复用、常驻机禁止个人借用、状态不可读拒撤回。"""
        from labmon import borrow as B
        from labmon import fleet as F

        # 1. 受限 member_auto（fsrv1，持有人 AA 对应普通用户 alice）promote/demote 均平滑停止旧模式 worker
        stopped: list[tuple[str, str, bool]] = []

        def fake_stop(h, reason):
            stopped.append((h["id"], reason, bool(h.get("member_restrict"))))
            return 0, ""

        with mock.patch.object(LS, "primary", return_value=True):
            # 验证 config.fleet_host_label 与 member_host 同口径（含持有人前后空白）
            s_ws = {"id": "fsrv_ws", "ssh": "root@10.0.0.99", "holder": " AA ", "label": " AA "}
            self.assertEqual(CF.fleet_host_label(s_ws), "99（AA）")
            self.assertEqual(CF.member_host(s_ws, [], "alice")["label"], CF.fleet_host_label(s_ws))

            snap_up = {"hosts": [{"id": "fsrv1", "worker_up": True, "status": {"running": [], "waiting": []}}], "regs": []}
            # promote 旧 member_auto 在跑或状态不可读时，若停旧 worker 失败须中止且不写 [[hosts]]
            for fail_snap in (snap_up, {"hosts": [{"id": "fsrv1", "error": "ssh timeout", "status": None}], "regs": []}):
                with self.assertRaises(CF.ConfigError) as cm_pf:
                    P.promote_fleet_server("fsrv1", confirmed=True, by="boss", snap=fail_snap, stop_fn=lambda h, r: (255, "ssh timeout"))
                self.assertIn("已中止操作", str(cm_pf.exception))
                self.assertFalse(any(h["id"] == "fsrv1" for h in CF._read_toml(self.d / "hosts.toml")["hosts"]))

            res_p = P.promote_fleet_server("fsrv1", confirmed=True, by="boss", snap=snap_up, stop_fn=fake_stop)
            self.assertEqual(res_p["id"], "fsrv1")
            self.assertEqual(stopped, [("fsrv1", "promote", True)])

            # 2. 已登记常驻的服务器禁止再进入个人借用流程
            with self.assertRaises(CF.ConfigError) as cm:
                B.begin("fsrv1", account="boss")
            self.assertIn("已登记为常驻主机", str(cm.exception))

            # 3. 无法读取任务状态（error / status=None / stale）或队列未知（queues=None / stale）一律拒撤回
            bad_snaps = [
                {"hosts": [{"id": "fsrv1", "error": "ssh timeout", "status": None}], "regs": []},
                {"hosts": [{"id": "fsrv1", "status": None}], "regs": []},
                {"hosts": [{"id": "fsrv1", "stale": True, "status": {"running": [], "waiting": []}}], "regs": []},
                {"hosts": [{"id": "fsrv1", "status": {"running": [], "waiting": []}}], "regs": [{"host": "fsrv1", "queues": None, "stale": True}]},
            ]
            for bs in bad_snaps:
                data = P.manage_data(bs)
                hf = next(h for h in data["hosts"] if h["id"] == "fsrv1")
                self.assertFalse(hf["can_demote"], f"不可读状态应禁止撤回：{bs}")
                self.assertIn("无法读取", hf["demote_why"])
                with self.assertRaises(CF.ConfigError):
                    P.demote_fleet_server("fsrv1", by="boss", snap=bs, stop_fn=fake_stop)

            # 4. 回落普通用户 member_auto 且 worker 在跑时，停旧 worker 失败须中止且保留 [[hosts]]；成功后才撤回
            with self.assertRaises(CF.ConfigError) as cm_df:
                P.demote_fleet_server("fsrv1", by="boss", snap=snap_up, stop_fn=lambda h, r: (255, "ssh timeout"))
            self.assertIn("已中止操作", str(cm_df.exception))
            self.assertTrue(any(h["id"] == "fsrv1" for h in CF._read_toml(self.d / "hosts.toml")["hosts"]))
            stopped.clear()
            res_d = P.demote_fleet_server("fsrv1", by="boss", snap=snap_up, stop_fn=fake_stop)
            self.assertEqual(res_d["id"], "fsrv1")
            self.assertEqual(stopped, [("fsrv1", "demote", False)])

            # 5. 撤回后回到仅监控（manage=false / 未开账号）时同样必须停止遗留常驻 worker
            (self.d / "hosts.toml").write_text((self.d / "hosts.toml").read_text() + """
[[fleet.servers]]
id = "fsrv_mon"
holder = "NOACCT"
ssh = "root@10.0.0.88"
port = 15088
pool = "P"
manage = false
""")
            P.promote_fleet_server("fsrv_mon", confirmed=True, by="boss", snap={"hosts": [], "regs": []}, stop_fn=fake_stop)

            # 6. 已登记常驻的组内服务器在换节点/换人/关机前应被拦截，提示先移出池并撤回常驻登记
            from labmon import fleetops as FO, platform as PL
            cfg_f = F.conf(self.d / "hosts.toml")
            for op_kind, op_kw in (("move", {"spec": "A100"}), ("swap", {"person": "AA"}), ("off", {})):
                with self.assertRaises(PL.PlatformError) as cm_op:
                    FO._check_start(op_kind, cfg_f, ["fsrv_mon"], dict(op_kw))
                self.assertIn("撤回常驻登记", str(cm_op.exception))

            # 7. 存在在途平台操作（fleetops.busy）时拒绝登记与撤回
            with mock.patch.object(FO, "busy", return_value={"fsrv_mon": "move"}):
                with self.assertRaises(CF.ConfigError) as cm_busy:
                    P.demote_fleet_server("fsrv_mon", by="boss", snap={"hosts": [], "regs": []}, stop_fn=fake_stop)
                self.assertIn("平台操作", str(cm_busy.exception))
            stopped.clear()
            snap_mon = {"hosts": [{"id": "fsrv_mon", "worker_up": True, "status": {"running": [], "waiting": []}}], "regs": []}
            # 8. 撤回为仅监控且旧 worker 在跑时，若停止失败必须中止撤回并保留 [[hosts]]
            with self.assertRaises(CF.ConfigError) as cm_stopfail:
                P.demote_fleet_server("fsrv_mon", by="boss", snap=snap_mon, stop_fn=lambda h, r: (255, "ssh timeout"))
            self.assertIn("已中止操作", str(cm_stopfail.exception))
            self.assertTrue(any(h["id"] == "fsrv_mon" for h in CF._read_toml(self.d / "hosts.toml")["hosts"]))

            # 停止成功后才真正移除 [[hosts]]
            P.demote_fleet_server("fsrv_mon", by="boss", snap=snap_mon, stop_fn=fake_stop)
            self.assertEqual(stopped, [("fsrv_mon", "demote", False)])
            self.assertFalse(any(h["id"] == "fsrv_mon" for h in CF._read_toml(self.d / "hosts.toml")["hosts"]))

            # 9. 管理员本人持有的 member_auto（member_restrict=False 但带 LABMON_NO_KA=1）升格/撤回同样须先严格停旧 worker
            (self.d / "hosts.toml").write_text((self.d / "hosts.toml").read_text() + """
[[fleet.servers]]
id = "fsrv_adm"
holder = "BOSS_P"
ssh = "root@10.0.0.89"
port = 15089
pool = "P"
""")
            with mock.patch.object(U, "people_of", return_value={"boss": ("BOSS_P", None), "alice": ("AA", None)}):
                stopped.clear()
                snap_adm = {"hosts": [{"id": "fsrv_adm", "worker_up": True, "status": {"running": [], "waiting": []}}], "regs": []}
                P.promote_fleet_server("fsrv_adm", confirmed=True, by="boss", snap=snap_adm, stop_fn=fake_stop)
                self.assertEqual(stopped, [("fsrv_adm", "promote", False)])
                with self.assertRaises(CF.ConfigError) as cm_admf:
                    P.demote_fleet_server("fsrv_adm", by="boss", snap=snap_adm, stop_fn=lambda h, r: (255, "ssh timeout"))
                self.assertIn("已中止操作", str(cm_admf.exception))
                self.assertTrue(any(h["id"] == "fsrv_adm" for h in CF._read_toml(self.d / "hosts.toml")["hosts"]))
                stopped.clear()
                P.demote_fleet_server("fsrv_adm", by="boss", snap=snap_adm, stop_fn=fake_stop)
                self.assertEqual(stopped, [("fsrv_adm", "demote", False)])
            with mock.patch.object(FO, "busy", return_value={"fsrv_mon": "move"}):
                with self.assertRaises(CF.ConfigError) as cm_pbusy:
                    P.promote_fleet_server("fsrv_mon", confirmed=True, by="boss", snap={"hosts": [], "regs": []}, stop_fn=fake_stop)
                self.assertIn("平台操作", str(cm_pbusy.exception))

    def test_save_pool_blocks_domain_switch_with_active_lists(self):
        """Codex P2-1：池的共享队列里还有清单时，拒绝编辑切换到另一 worker_home 共享域；清单清空后才允许切换。"""
        CF.save_pool("a100", label="A100 池", hosts=["h1"], members=["alice"], create=True, by="boss")
        before = (self.d / "hosts.toml").read_text()
        snap_shared = {
            "regs": [{"host": "pool:a100", "state": "pool", "home": "/data/lab/labmon", "queues": [{"root": "/data/lab/pa", "jobs": "jobs/q1.txt", "project": "pa", "shared": "a100"}]}],
        }
        for label, sn in (("共享", snap_shared),):
            with self.assertRaises(CF.ConfigError, msg=label) as e:
                CF.save_pool("a100", label="A100 池", hosts=["h3"], members=["alice"], create=False, by="boss", snap=sn)
            self.assertIn("共享域", str(e.exception))
            self.assertEqual((self.d / "hosts.toml").read_text(), before)
        # 清单清空后允许切换到新共享域
        res = CF.save_pool("a100", label="A100 池", hosts=["h3"], members=["alice"], create=False, by="boss",
                           snap={"regs": []})
        self.assertTrue(res["changed"])
        self.assertEqual(res["pool"]["worker_home"], "/data/other/labmon")

    def test_pool_activity_counts_shared_only(self):
        """池还没跑完的清单（#671 PR4a）：共享队列里没空、没休眠的；空的、休眠的、别的池的、旧的整条登记不算，不阻断删池或切域。"""
        CF.save_pool("a100", label="A100 池", hosts=["h1"], members=["alice"], create=True, by="boss")
        snap_done = {"regs": [
            {"host": "pool:a100", "state": "pool", "home": "/data/lab/labmon", "queues": [
                {"root": "/data/lab/pa", "jobs": "jobs/done.txt", "project": "pa", "shared": "a100", "empty": True},
                {"root": "/data/lab/pa", "jobs": "jobs/zz.txt", "project": "pa", "shared": "a100", "sleeping": True},
            ]},
            {"host": "h1", "state": "active", "queues": [{"root": "/data/lab/pa", "jobs": "jobs/x.txt", "project": "pa", "pool": "other"}]},
        ]}
        self.assertEqual(P.pool_activity("a100", snap=snap_done), {"lists": 0})
        res = CF.save_pool("a100", label="A100 池", hosts=["h3"], members=["alice"], create=False, by="boss", snap=snap_done)
        self.assertEqual(res["pool"]["worker_home"], "/data/other/labmon")
        snap_live = {"regs": snap_done["regs"] + [
            {"host": "pool:a100", "state": "pool", "queues": [{"root": "/data/other/pa", "jobs": "jobs/new.txt", "project": "pa", "shared": "a100"},
                                                              {"root": "/data/other/pa", "jobs": "jobs/old.txt", "project": "pa"}]}]}
        self.assertEqual(P.pool_activity("a100", snap=snap_live), {"lists": 1})
        msg = CF.remove_pool("a100", force=False, by="boss", snap=snap_done)
        self.assertIn("已删除", msg)

    def test_worker_rm_deleted_named_pool_pending_list(self):
        """Codex P2-2：强制删除命名池后，仍可经 worker rm pool:<id> 按快照 home 精准撤回共享清单（含普通用户撤自己项目），而未知池名仍报错。"""
        import urllib.error
        import urllib.request
        from fixtures import board
        from labmon import projects as PJ
        from labmon.state import save_json, state_dir

        CF.save_pool("p1", label="默认域池", hosts=["h1"], members=["alice"], create=True, by="boss")
        CF.save_pool("a100", label="他域池", hosts=["h3"], members=["alice"], create=True, by="boss")
        PJ.put_config("pa", 'id = "pa"\n', owner="alice")
        snap = {
            "hosts": [make_host_entry("h1", gpus=1, busy_gpus=0), make_host_entry("h3", gpus=1, busy_gpus=0)],
            "pool": {"lists": {"a100|/data/other/pa|jobs/q1.txt": {"pool": "a100", "root": "/data/other/pa", "jobs": "jobs/q1.txt", "done": False}}},
            "regs": [
                {"host": "pool:a100", "state": "pool", "home": "/data/other/labmon", "queues": [
                    {"root": "/data/other/pa", "jobs": "jobs/q1.txt", "project": "pa", "shared": "a100"},
                ]},
            ],
        }
        save_json(state_dir() / "snapshot.json", snap)
        msg = CF.remove_pool("a100", force=True, by="boss", snap=snap)
        self.assertIn("labmon worker rm pool:a100", msg)
        self.assertNotIn("a100", CF.pools())

        # ① CLI / api.worker 撤回已删命名池的共享清单：必须携带 /data/other/labmon 并通过 h3 执行，而不是误连 h1
        seen_ssh = []
        with mock.patch.object(LS, "primary", return_value=True), \
                mock.patch.object(W, "ssh", side_effect=lambda h, cmd, *a, **k: seen_ssh.append((h["id"], h["worker_home"], cmd)) or (0, "已移除\n")):
            r = A.worker("rm", "pool:a100", ["/data/other/pa", "jobs/q1.txt"])
        self.assertEqual(r["rc"], 0, r)
        self.assertEqual(seen_ssh[0][0], "h3")
        self.assertEqual(seen_ssh[0][1], "/data/other/labmon")
        self.assertIn("--host pool:a100", seen_ssh[0][2])

        # ② 乱写从未存在且快照无残留的命名池仍报找不到算力池，不误连别的共享域
        r_bad = A.worker("rm", "pool:ghost", ["/data/other/pa", "jobs/q1.txt"])
        self.assertEqual(r_bad["rc"], 3)
        self.assertIn("找不到算力池", r_bad["err"])

        # ③ 普通用户经 HTTP API 撤回已删命名池里自己项目的共享清单：按 need_reg 核准放行
        srv = board(self, scopes=("admin",), name="boss", role="admin")
        save_json(state_dir() / "snapshot.json", snap)
        user_tok = make_token("alice", role="user", scopes=("read", "project"))
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(
            base + "/api/worker/rm",
            data=json.dumps({"host": "pool:a100", "args": ["/data/other/pa", "jobs/q1.txt"]}).encode(),
            method="POST",
            headers={"Authorization": f"Bearer {user_tok}", "Content-Type": "application/json"},
        )
        seen_ssh.clear()
        with mock.patch.object(LS, "primary", return_value=True), \
                mock.patch.object(W, "ssh", side_effect=lambda h, cmd, *a, **k: seen_ssh.append((h["id"], cmd)) or (0, "已移除\n")):
            with opener.open(req, timeout=5) as resp:
                self.assertEqual(resp.status, 200)
                body = json.loads(resp.read().decode())
        self.assertEqual(body["rc"], 0, body)
        self.assertEqual(seen_ssh[0][0], "h3")

    def test_project_snapshot_host_pool_badge_and_isolation(self):
        """项目快照 hosts[] 透传 pool_id/pool_label（#251）：管理员与池成员可见，非池成员不泄露池名，未入池/临时/已归还主机不设。"""
        from labmon import collect as CL
        from labmon import projects as PJ
        from labmon.state import save_json

        CF.save_pool("a100", label="A100 共有池", hosts=["h1"], members=["alice"], create=True, by="boss")
        for pid, owner in (("p-admin", "boss"), ("p-alice", "alice"), ("p-bob", "bob"), ("p-anon", None)):
            f = PJ.cfg_file(pid)
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(f'[project]\nid = "{pid}"\n')
            if owner:
                save_json(f.parent / "meta.json", {"owner": owner})

        def run_hosts(pid: str) -> dict[str, dict]:
            cfg = {
                "id": pid,
                "hosts": [
                    {"id": "h1", "label": "h1（A100）", "ssh": None, "returned": None, "mounts": [], "checks": []},
                    {"id": "h2", "label": "h2（未入池）", "ssh": None, "returned": None, "mounts": [], "checks": []},
                    {"id": "eph1", "label": "colab-t4", "ephemeral": True, "returned": None, "mounts": [], "checks": []},
                    {"id": "ret1", "label": "已归还", "ssh": None, "returned": 1700000000, "mounts": [], "checks": []},
                ],
                "queues": [],
            }
            probes = {
                "h1": ({"t": 1700001000, "gpu": [], "cgroup": {}, "mounts": {}, "checks": {}}, None),
                "h2": ({"t": 1700001000, "gpu": [], "cgroup": {}, "mounts": {}, "checks": {}}, None),
                "eph1": ({"online": True, "instance_id": "inst-1", "gpu": [], "cgroup": {}, "storage": []}, None),
                "ret1": (None, None),
            }
            snap: dict = {"hosts": [], "alerts": []}
            sd = Path(self.tmp.name) / f"sd_{pid}"
            sd.mkdir(parents=True, exist_ok=True)
            CL._hosts(cfg, probes, False, {"hosts": []}, snap, {}, [], sd, 1700001000.0)
            return {h["id"]: h for h in snap["hosts"]}

        # 管理员名下项目、无主项目与池成员 alice 项目均透传 pool_id / pool_label
        for pid in ("p-admin", "p-anon", "p-alice"):
            by = run_hosts(pid)
            self.assertEqual(by["h1"].get("pool_id"), "a100", pid)
            self.assertEqual(by["h1"].get("pool_label"), "A100 共有池", pid)
            for other in ("h2", "eph1", "ret1"):
                self.assertNotIn("pool_id", by[other], f"{pid}/{other}")
                self.assertNotIn("pool_label", by[other], f"{pid}/{other}")

        # 非池成员 bob 的项目不泄露池名
        by_bob = run_hosts("p-bob")
        self.assertNotIn("pool_id", by_bob["h1"])
        self.assertNotIn("pool_label", by_bob["h1"])


class PoolMemberWeightsTest(Base):
    """#455：按算力池独立配置多用户调度权重 [[pools]].member_weights（配置解析/校验/写回/删人清理/pool.tick 挑机/sched.json 下发/HTTP 权限）。"""

    def setUp(self):
        super().setUp()
        (self.d / "hosts.toml").write_text(
            '[[hosts]]\nid = "h1"\nlabel = "主机 1"\nssh = "root@10.0.0.1"\nworker_home = "/data/lab/labmon"\n\n'
            '[[hosts]]\nid = "h2"\nlabel = "主机 2"\nssh = "root@10.0.0.2"\nworker_home = "/data/lab/labmon"\n\n'
            '[[hosts]]\nid = "h3"\nlabel = "池外共享机"\nssh = "root@10.0.0.3"\nworker_home = "/data/lab/labmon"\n'
        )

    def test_parse_validate_save_subtable_and_remove_user(self):
        # 1. save_pool 校验、归一化（移除非池成员 carol 与等于 1 的默认项 bob，保留池成员 alice 与管理员 boss）并原子写回
        res = CF.save_pool(
            "a100", label="A100 池", hosts=["h1", "h2"], members=["alice", "bob"],
            member_weights={"Alice": 2.0, "bob": 1, "carol": 5, "boss": 1.5},
            create=True, by="boss",
        )
        self.assertTrue(res["changed"])
        self.assertEqual(res["pool"]["member_weights"], {"alice": 2, "boss": 1.5})
        self.assertEqual(CF.pools()["a100"]["member_weights"], {"alice": 2, "boss": 1.5})
        # 2. 非法 member_weights 被强校验拒绝（非 dict、*、<=0、>1000、bool、大小写重复）
        for bad in (
            "not-a-dict",
            {"*": 2},
            {"alice": 0},
            {"alice": -1},
            {"alice": 1000.1},
            {"alice": True},
            {"alice": float("nan")},
            {"Alice": 2, "alice": 3},
            {"": 2},
        ):
            with self.assertRaises(CF.ConfigError, msg=f"应拒绝非法 member_weights={bad!r}"):
                CF.save_pool("a100", label="A100 池", hosts=["h1", "h2"], members=["alice", "bob"],
                             member_weights=bad, create=False, by="boss")
        # 3. 编辑移出成员 alice 且未传 member_weights 时，自动裁剪已不在池内的普通成员权重（保留管理员 boss）
        res2 = CF.save_pool("a100", label="A100 池", hosts=["h1", "h2"], members=["bob"], create=False, by="boss")
        self.assertEqual(res2["pool"]["member_weights"], {"boss": 1.5})
        # 4. 手写 TOML 子表 [pools.a100.member_weights] 也能正常解析，经 save_pool 写回时自动清理子表不出现重复键
        hf = self.d / "hosts.toml"
        hf.write_text(hf.read_text().replace("member_weights = { boss = 1.5 }\n", "") + "\n[pools.a100.member_weights]\nbob = 3\n")
        self.assertEqual(CF.pools()["a100"]["member_weights"], {"bob": 3})
        res3 = CF.save_pool("a100", label="A100 池", hosts=["h1", "h2"], members=["alice", "bob"],
                            member_weights={"alice": 2.5, "bob": 0.5}, create=False, by="boss")
        self.assertEqual(res3["pool"]["member_weights"], {"alice": 2.5, "bob": 0.5})
        self.assertNotIn("[pools.a100.member_weights]", hf.read_text())
        # 5. 恢复均分（传 {}）删掉 member_weights 行
        res4 = CF.save_pool("a100", label="A100 池", hosts=["h1", "h2"], members=["alice", "bob"],
                            member_weights={}, create=False, by="boss")
        self.assertEqual(res4["pool"]["member_weights"], {})
        self.assertNotIn("member_weights", hf.read_text())
        # 6. 删除账号同步清理 member_weights（即使在 members = ["*"] 池中）
        CF.save_pool("a100", label="A100 池", hosts=["h1", "h2"], members=["*"],
                     member_weights={"alice": 3, "bob": 2}, create=False, by="boss")
        U.remove("alice", "boss")
        self.assertEqual(CF.pools()["a100"]["member_weights"], {"bob": 2})

    def test_weights_to_worker_sched_json_and_pool_card(self):
        from labmon import fleet as F
        from labmon import overview as O
        CF.save_pool("a100", label="A100 池", hosts=["h1"], members=["alice", "bob"],
                     member_weights={"alice": 2}, create=True, by="boss")
        t = 1764000000.0
        pk_alice = F.share_key(F.account_person("alice"))
        pk_bob = F.share_key(F.account_person("bob"))
        # 1. overview._to_worker 仅给池内主机 h1 下发 person_weight，池外主机 h3 不下发
        sw = {"owner": {"pa": pk_alice, "pb": pk_bob}}
        _, put = O._to_worker([], t, sw)
        h1_cfg = CF.host_defaults({"id": "h1", "ssh": "root@10.0.0.1", "worker_home": "/data/lab/labmon"})
        h3_cfg = CF.host_defaults({"id": "h3", "ssh": "root@10.0.0.3", "worker_home": "/data/lab/labmon"})
        self.assertEqual(put(h1_cfg)["sched.json"].get("person_weight"), {pk_alice: 2})
        self.assertNotIn("person_weight", put(h3_cfg)["sched.json"])
        # 池的份额只算池成员主机（#683）：成员名单随 pool 只写给池成员，池外 h3 不写
        self.assertEqual((put(h1_cfg)["sched.json"]["pool"], put(h1_cfg)["sched.json"]["pool_hosts"]), ("a100", ["h1"]))
        self.assertNotIn("pool_hosts", put(h3_cfg)["sched.json"])
        # 2. 池卡带成员权重与份额（#671 PR4a：看板不再挑机落清单，按人公平份额由池内各台认领时按 person_weight 排）
        hosts = [{"id": "h1", "label": "主机 1", "worker_up": True, "error": None,
                  "status": {"t": t, "info": {"gpus": [{"i": 0, "uuid": "g0"}, {"i": 1, "uuid": "g1"}]},
                             "running": [], "external": [], "gpu_procs": [], "waiting": [], "overrides": []}}]
        regs = [{"host": "pool:a100", "queues": [{"root": "/data/pa", "jobs": "q.txt", "project": "pa", "shared": "a100"}]}]
        with mock.patch.object(P.LS, "primary", return_value=True):
            res = P.tick(hosts, regs, t, lan_ok=True)
        self.assertEqual(res["pools"][0]["member_weights"], {"alice": 2})
        self.assertEqual([(r["user"], r["weight"]) for r in res["pools"][0]["shares"]], [("alice", 2), ("bob", 1)])
        # 3. 恢复均分后，_to_worker 不再下发 person_weight
        CF.save_pool("a100", label="A100 池", hosts=["h1"], members=["alice", "bob"],
                     member_weights={}, create=False, by="boss")
        _, put2 = O._to_worker([], t, sw)
        self.assertNotIn("person_weight", put2(h1_cfg)["sched.json"])

    def test_http_save_member_weights_security_and_manage_data(self):
        import threading
        import urllib.error
        import urllib.request
        from fixtures import board

        srv = board(self, scopes=("admin",), name="boss", role="admin")
        pub = S.Listener(("127.0.0.1", 0), srv)
        threading.Thread(target=pub.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(pub.server_close)
        self.addCleanup(pub.shutdown)

        admin_tok = make_token("boss", role="admin", scopes=("admin",))
        user_tok = make_token("alice", role="user", scopes=("read", "project"))
        lan_base = f"http://127.0.0.1:{srv.server_address[1]}"
        pub_base = f"http://127.0.0.1:{pub.server_address[1]}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def call(base: str, method: str, path: str, tok: str, body: dict | None = None):
            data = json.dumps(body).encode() if body is not None else None
            hdr = {"Authorization": f"Bearer {tok}"}
            if method == "POST":
                hdr["Content-Type"] = "application/json"
            req = urllib.request.Request(base + path, data=data, method=method, headers=hdr)
            try:
                with opener.open(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode())
            except urllib.error.HTTPError as e:
                return e.code, json.loads(e.read().decode())

        # 内网管理员带 member_weights 新建池成功，manage_data 返回 member_weights 与 admins
        code, body = call(lan_base, "POST", "/api/pools/save", admin_tok, {
            "id": "a100", "label": "A100 池", "hosts": ["h1", "h2"],
            "members": ["alice", "bob"], "member_weights": {"alice": 3, "bob": 1}, "exclusive": True, "create": True,
        })
        self.assertEqual(code, 200, body)
        self.assertEqual(body["pool"]["member_weights"], {"alice": 3})
        code_o, opts = call(lan_base, "GET", "/api/pools/options", admin_tok)
        self.assertEqual(code_o, 200)
        self.assertEqual(opts["pools"][0]["member_weights"], {"alice": 3})
        self.assertEqual([a["name"] for a in opts["admins"]], ["boss"])
        # 普通用户 POST /api/pools/save 返回 403，公网管理员返回 404，非法类型返回 400
        c_u, _ = call(lan_base, "POST", "/api/pools/save", user_tok, {
            "id": "a100", "hosts": ["h1"], "members": ["alice"], "member_weights": {"alice": 5}, "create": False,
        })
        self.assertEqual(c_u, 403)
        c_p, _ = call(pub_base, "POST", "/api/pools/save", admin_tok, {
            "id": "a100", "hosts": ["h1"], "members": ["alice"], "member_weights": {"alice": 5}, "create": False,
        })
        self.assertEqual(c_p, 404)
        c_bad, _ = call(lan_base, "POST", "/api/pools/save", admin_tok, {
            "id": "a100", "hosts": ["h1"], "members": ["alice"], "member_weights": [1, 2], "create": False,
        })
        self.assertEqual(c_bad, 400)

    def test_gpu_owners_project_and_clean_host_same_name_jobs(self):
        """#548 Codex P1 回归：真实上游 gpu_owners() 透传 project 区分同卡多项目同名任务，且 _clean_host 对非本人任务严格脱敏。"""
        from labmon.worker import keepalive as WK
        from labmon import users as U

        apps = [
            (9001, 16384, "GPU-0"),
            (9002, 24576, "GPU-0"),
            (9003, 20480, "GPU-0"),
        ]
        procs = {
            101: {"hpid": 9001, "comm": "python"},
            102: {"hpid": 9002, "comm": "python"},
            103: {"hpid": 9003, "comm": "python"},
        }
        j_a = {"project": "proj-a", "name": "train", "gpus": ["GPU-0"], "pid": 101}
        j_b = {"project": "proj-b", "name": "train", "gpus": ["GPU-0"], "pid": 102}
        j_s = {"project": "proj-secret", "name": "train", "gpus": ["GPU-0"], "pid": 103}
        gp_raw = WK.gpu_owners(apps, procs, {101: j_a, 102: j_b, 103: j_s})
        gp_pub = [{k: v for k, v in g.items() if k != "_j"} for g in gp_raw]

        # 上游 gpu_owners() 必须准确携带每个进程的真实 project 归属
        self.assertEqual([(g["pid"], g["project"], g["job"], g["mb"]) for g in gp_pub], [
            (101, "proj-a", "train", 16384),
            (102, "proj-b", "train", 24576),
            (103, "proj-secret", "train", 20480),
        ])

        # 经 users._clean_host 投影后：普通成员仅见 proj-a 的 project/job，其余同名任务一律脱敏为 other_job（零泄露）
        host = {
            "id": "h1", "label": "h1", "worker_up": True,
            "status": {"running": [j_a, j_b, j_s], "gpu_procs": gp_pub},
        }
        cleaned = U._clean_host(host, {"proj-a"})
        cgp = cleaned["status"]["gpu_procs"]
        self.assertEqual(len(cgp), 3)
        self.assertEqual(cgp[0]["owner"], "job")
        self.assertEqual(cgp[0]["project"], "proj-a")
        self.assertEqual(cgp[0]["mb"], 16384)
        for item, exp_mb in ((cgp[1], 24576), (cgp[2], 20480)):
            self.assertEqual(item, {"uuid": "GPU-0", "mb": exp_mb, "owner": "other_job"})

    def test_project_collect_shared_pool_and_borrowed_host_history(self):
        """#732 真实上游集成：项目使用算力池共享清单且池外借用机一同认领时，collect.lanes_cfg + collect.build
        完整带回池成员与池外借用机的 snap['hosts']（含 caps / borrow / pool_id）、snap['history'] 与 jobs[].host。"""
        import time
        from labmon import collect as CO

        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools="""
[pools.a100]
label = "A100 池"
hosts = ["h1", "h2"]
members = ["boss"]
exclusive = true

[fleet]
[fleet.people]
BB = "组员乙"

[[fleet.servers]]
id = "fb"
holder = "BB"
ssh = "root@10.0.0.11"
port = 15003
borrow_since = "2026-11-30 10:00"
borrow_for = ["pc"]
"""))
        PJ.put_config("pc", 'id = "pc"\ntitle = "共享测试项目"\n', owner="boss")
        cfg0 = PJ.load_cfg("pc")
        now = time.time()
        sh = {"wait_cap_min": 180, "half_life_h": 24, "use": {}, "weight": {}}
        sl = {"root": "/data/lab/pc", "jobs": "jobs/s.txt", "project": "pc", "pool": "a100", "par": 2}
        st_h1 = make_host_entry("h1", gpus=1, busy_gpus=1, share=sh, t=now)
        st_fb = make_host_entry("fb", gpus=1, busy_gpus=1, share=sh, t=now)
        for ent in (st_h1, st_fb):
            ent["busy"] = [{"i": 0, "m10": 75.0}]
            ent["status"].update(
                caps=["shq1", "shq2"], shared_pools=["a100"],
                shared_lists=[dict(sl, fc=ent["id"] == "h1", next=int(now))],
                plan={"lanes": [{"root": "/data/lab/pc", "queue": "jobs/s.txt", "jobs": [
                    {"name": "s3", "t0": now + 600, "t1": now + 1800},
                ]}]},
            )
        st_h1["status"]["running"] = [{"name": "s1", "project": "pc", "root": "/data/lab/pc", "queue": "jobs/s.txt", "gpus": ["GPU-0"], "t0": now - 120}]
        st_fb["status"]["running"] = [{"name": "s2", "project": "pc", "root": "/data/lab/pc", "queue": "jobs/s.txt", "gpus": ["GPU-0"], "t0": now - 90}]
        glob_snap = {
            "generated": now,
            "hosts": [st_h1, st_fb],
            "regs": [{"host": "pool:a100", "queues": [{"project": "pc", "root": "/data/lab/pc", "jobs": "jobs/s.txt", "shared": "a100"}]}],
        }
        out_dir = self.d / "proj_pc"
        out_dir.mkdir(parents=True, exist_ok=True)
        cfg = CO.lanes_cfg(cfg0, glob_snap, out_dir / ".labmon", now)
        hids = [h["id"] for h in cfg["hosts"]]
        self.assertIn("h1", hids)
        self.assertIn("fb", hids)
        self.assertIn("pool:a100", hids)

        q_obj = next(q for q in cfg["queues"] if q["host"] == "pool:a100")
        q_id, reader_hid = q_obj["id"], q_obj.get("read_via") or "h1"
        q_raw = {
            "jobs": [{"name": "s1", "est_min": 30}, {"name": "s2", "est_min": 30}, {"name": "s3", "est_min": 20}],
            "marks": {},
            "current": [
                {"name": "s1", "alive": True, "host": "h1", "t0": now - 120},
                {"name": "s2", "alive": True, "host": "fb", "t0": now - 90},
            ],
            "log_tail": [],
            "lock_alive": True,
        }
        base_probe = lambda qmap=None: {
            "t": now,
            "gpu": [{"index": 0, "name": "A100", "util": 80, "mem_used": 10240, "mem_total": 40960, "temp": 55, "power": 220, "power_limit": 400}],
            "gpu_procs": [],
            "cgroup": {"cpu_usage_ns": 10_000_000_000, "cpu_quota": 8.0, "mem_rss": 2 * (1 << 30), "mem_used": 4 * (1 << 30)},
            "mounts": [],
            "checks": [],
            "queues": qmap or {},
        }
        probes = {h["id"]: (base_probe({q_id: q_raw} if h["id"] == reader_hid else {}), None) for h in cfg["hosts"] if not h.get("pool")}
        probes["pool:a100"] = (None, "算力池")
        snap = CO.build(cfg, probes, out_dir, {"ok": True, "since": None}, glob_snap)

        by_host = {h["id"]: h for h in snap["hosts"]}
        self.assertIn("h1", by_host)
        self.assertIn("fb", by_host)
        self.assertIn("pool:a100", by_host)
        self.assertEqual(by_host["h1"]["caps"]["pool"], "a100")
        self.assertIsNone(by_host["fb"]["caps"]["pool"])
        self.assertTrue(by_host["fb"].get("borrow"))
        hist_hosts = {r["host"] for r in snap["history"] if r.get("ok")}
        self.assertTrue({"h1", "fb"}.issubset(hist_hosts), f"快照 history 缺少池成员或池外借用机: {hist_hosts}")
        by_job = {j["id"]: j for j in snap["jobs"]}
        self.assertEqual(by_job["s1"].get("host"), "h1")
        self.assertEqual(by_job["s2"].get("host"), "fb")
        self.assertIsNone(by_job["s3"].get("host"))

    def test_borrow_host_aiding_pool_syncs_person_weight_without_pool_scope(self):
        """#800：直接借用机外援共有算力池共享清单时同步下发外援池 person_weight（单池直取、多池按 GPU 数加权），
        绝不下发 pool 与 pool_hosts（保留 #683 借用机用量不计入池内份额的既有设计），归还阶段自动移除。"""
        import time
        from labmon import caps as CP, fleet as F, overview as OV, projects as PJ, state as ST
        from labmon.worker.common import CLAIM_CAP

        now = time.time()
        (self.d / "hosts.toml").write_text(
            '[[hosts]]\nid = "h1"\nssh = "root@198.51.100.1"\nworker_home = "/data/lab/labmon"\n\n'
            '[[hosts]]\nid = "h2"\nssh = "root@198.51.100.2"\nworker_home = "/data/lab/labmon"\n\n'
            '[[hosts]]\nid = "fb"\nssh = "root@198.51.100.9"\nworker_home = "/data/lab/labmon"\n'
            'borrow = { from = "CAROL", until = "2099-01-01 00:00", for = ["pa", "pb"] }\n\n'
            '[pools.a100]\nhosts = ["h1"]\nmembers = ["alice", "bob"]\nmember_weights = { alice = 3 }\n\n'
            '[pools.h100]\nhosts = ["h2"]\nmembers = ["alice", "bob"]\n'
        )
        pm = CF.pools()
        pk_alice = F.share_key(F.account_person("alice", {}))
        h_map = {h["id"]: h for h in CF.user_hosts()}
        gpus = lambda hid, n: [{"i": i, "uuid": f"GPU-{hid}-{i}"} for i in range(n)]  # noqa: E731
        sd = ST.state_dir()
        snap_hosts = [
            OV._host_entry(h_map["h1"], {"status": {"t": now, "info": {"gpus": gpus("h1", 4)}, "caps": [CLAIM_CAP]}}, None, False, None, sd, now, pool_map=pm),
            OV._host_entry(h_map["h2"], {"status": {"t": now, "info": {"gpus": gpus("h2", 2)}, "caps": [CLAIM_CAP]}}, None, False, None, sd, now, pool_map=pm),
            OV._host_entry(h_map["fb"], {"status": {"t": now, "info": {"gpus": gpus("fb", 1)}, "caps": [CLAIM_CAP]}}, None, False, None, sd, now, pool_map=pm),
        ]
        for e in snap_hosts:
            self.assertEqual(CP.host_caps(h_map[e["id"]], pool_map=pm), CP.caps_of_entry(e))
        snap_base = {
            "hosts": snap_hosts,
            "regs": [
                {"host": "pool:a100", "queues": [{"project": "pa", "root": "/data/lab/pa", "jobs": "q.txt", "shared": "a100"}]},
            ],
        }
        scope_map = {
            "pa": {"borrowed_hosts": {"fb"}, "static_hosts": set()},
            "pb": {"borrowed_hosts": {"fb"}, "static_hosts": set()},
        }
        with mock.patch.object(PJ, "compute_scope", side_effect=lambda p, **kw: scope_map[p]):
            # 1. 外援单池 a100：fb 收到 claim 与 a100 的 person_weight，但绝无 pool / pool_hosts
            _, for_host = OV._to_worker([], now, {"weight": {}, "owner": {"pa": pk_alice}}, snap=snap_base, pool_map=pm, fcfg={})
            sh_fb = for_host(h_map["fb"])["sched.json"]
            self.assertEqual(sh_fb.get("claim"), [{"pool": "a100", "projects": ["pa"]}])
            self.assertEqual(sh_fb.get("person_weight"), {pk_alice: 3.0})
            self.assertNotIn("pool", sh_fb)
            self.assertNotIn("pool_hosts", sh_fb)
            # 池成员 h1 照旧带 pool / pool_hosts / person_weight
            sh_h1 = for_host(h_map["h1"])["sched.json"]
            self.assertEqual(sh_h1.get("pool"), "a100")
            self.assertEqual(sh_h1.get("pool_hosts"), ["h1"])
            self.assertEqual(sh_h1.get("person_weight"), {pk_alice: 3.0})

            # 2. 同时外援 a100（4 卡，alice=3）和 h100（2 卡，均分 1）：按 GPU 数加权 (4*3+2*1)/6 = 2.333，仍无 pool / pool_hosts
            snap_multi = {
                **snap_base,
                "regs": [
                    {"host": "pool:a100", "queues": [{"project": "pa", "root": "/data/lab/pa", "jobs": "q.txt", "shared": "a100"}]},
                    {"host": "pool:h100", "queues": [{"project": "pb", "root": "/data/lab/pb", "jobs": "q.txt", "shared": "h100"}]},
                ],
            }
            _, for_host2 = OV._to_worker([], now, {"weight": {}, "owner": {"pa": pk_alice}}, snap=snap_multi, pool_map=pm, fcfg={})
            sh_fb2 = for_host2(h_map["fb"])["sched.json"]
            self.assertEqual(len(sh_fb2.get("claim") or []), 2)
            self.assertEqual(sh_fb2.get("person_weight"), {pk_alice: 2.333})
            self.assertNotIn("pool", sh_fb2)
            self.assertNotIn("pool_hosts", sh_fb2)

            # 3. 进入归还阶段（returning=True）：不再外援，自动移除 claim 与 person_weight
            ST.save_json(ST.state_dir() / "borrow.json", {"fb": {"returning": True}})
            _, for_host3 = OV._to_worker([], now, {"weight": {}, "owner": {"pa": pk_alice}}, snap=snap_base, pool_map=pm, fcfg={})
            sh_fb3 = for_host3(h_map["fb"])["sched.json"]
            self.assertNotIn("claim", sh_fb3)
            self.assertNotIn("person_weight", sh_fb3)

    def test_pool_queue_items_dedup_backlog_and_perf(self):
        """#859：4 台池成员机共享清单队头去重只留 1 行、融合积压推演机 fc、排除 running/frozen/verify、混排直投单机及最坏规模性能截断。"""
        import time
        from labmon import config as CF
        from labmon import overview as OV
        from labmon import pool as P
        from labmon import users as U

        now = 1_760_000_000.0
        hosts_toml = """
[pools.a100]
label = "A100 开放池"
hosts = ["h1", "h2", "h3", "h4"]
members = ["alice", "bob"]
exclusive = false
""" + "\n".join(
            f'[[hosts]]\nid = "{hid}"\nlabel = "节点 {hid}"\nssh = "root@10.0.0.{i}"\nworker_home = "/data/lab/labmon"\n'
            for i, hid in enumerate(("h1", "h2", "h3", "h4", "b_aid"), 1)
        )
        (self.d / "hosts.toml").write_text(hosts_toml)
        pm = CF.pools()
        h_map = {h["id"]: h for h in CF.active_hosts()}
        sd = self.d / "state" / "overview"
        sd.mkdir(parents=True, exist_ok=True)

        # 构造真实 _host_entry：4 台池成员机同报共享清单队头 s_head（h2 是 fc 积压推演机，h1 预约排空，h3/h4 报 pool_hold_other）
        # 外加 b_aid 同盘借用机在跑 s_running、todo 中含 frozen/verify 与未进 waiting 的 s_b1/s_b2，以及 h4 直投任务 direct_1 与阻塞项 blocked_1
        sh_list = {"root": "/data/alice/pa", "jobs": "jobs/s.txt", "project": "pa", "pool": "a100", "par": 2, "empty": False, "take": True}
        todo_entry = {
            "project": "pa", "root": "/data/alice/pa", "queue": "jobs/s.txt", "shared": "a100",
            "jobs": ["s_running", "s_frozen", "s_verify", "s_head", "s_b1", "s_b2"],
            "frozen": ["s_frozen"], "verify": ["s_verify"],
        }
        plan_fc = {"t": now, "lanes": [{
            "project": "pa", "root": "/data/alice/pa", "queue": "jobs/s.txt", "shared": "a100", "kind": "queue",
            "jobs": [
                {"name": "s_head", "t0": now + 600, "t1": now + 3600, "gpus": [], "host": "h1", "gpu_n": 2, "excl": "gpu"},
                {"name": "s_b1", "t0": now + 1800, "t1": now + 5400, "gpus": [], "host": "h3", "gpu_n": 1},
            ],
        }]}

        def mk_st(hid, *, fc=False, waiting=(), running=(), plan=None):
            return {
                "t": now, "info": {"gpus": [{"i": 0, "uuid": f"G-{hid}-0"}, {"i": 1, "uuid": f"G-{hid}-1"}]},
                "shared_pools": ["a100"], "shared_scope": {"a100": None},
                "shared_lists": [{**sh_list, "fc": fc}],
                "todo": [todo_entry], "running": list(running), "external": [], "gpu_procs": [],
                "waiting": list(waiting), "overrides": [], "plan": plan or {"t": now, "lanes": []},
            }

        w_h1 = {"kind": "queue", "project": "pa", "name": "s_head", "root": "/data/alice/pa", "queue": "jobs/s.txt",
                "gpu_n": 2, "excl": "gpu", "code": "xgpu_wait", "why": "独占：等卡 0 腾空", "since": now - 2400,
                "start": now + 900, "pos": {"n": 1, "barrier": True}}
        w_h2 = {"kind": "queue", "project": "pa", "name": "s_head", "root": "/data/alice/pa", "queue": "jobs/s.txt",
                "gpu_n": 2, "excl": "gpu", "code": "vram", "why": "显存不够", "since": now - 1800,
                "start": now + 600, "pos": {"n": 1, "barrier": False}}
        w_other = {"kind": "queue", "project": "pa", "name": "s_head", "root": "/data/alice/pa", "queue": "jobs/s.txt",
                   "gpu_n": 2, "excl": "gpu", "code": "pool_hold_other", "why": "由主机 h1 预约排空", "since": now - 1200,
                   "pos": {"n": 1, "barrier": False}}
        w_direct = {"kind": "queue", "project": "pb", "name": "direct_1", "root": "/data/bob/pb", "queue": "jobs/d.txt",
                    "gpu_n": 1, "code": "vram", "why": "显存不够 24 GiB", "since": now - 600,
                    "start": now + 1200, "pos": {"n": 2, "barrier": False}}
        w_blocked = {"kind": "queue", "project": "pb", "name": "blocked_1", "root": "/data/bob/pb", "queue": "jobs/d.txt",
                     "gpu_n": 1, "dep": "failed", "why": "等 pb/prep 跑成功，但它失败了", "since": now - 300}
        r_aid = {"project": "pa", "name": "s_running", "root": "/data/alice/pa", "queue": "jobs/s.txt", "gpus": ["G-b_aid-0"], "t0": now - 100}

        def mk_entry(hid, st):
            e = OV._host_entry(h_map[hid], {"status": st, "clock": int(now)}, None, False, None, sd, now, pool_map=pm)
            OV._annotate(e, h_map[hid], [], {}, {}, now)
            return e

        entries = [
            mk_entry("h1", mk_st("h1", waiting=[w_h1])),
            mk_entry("h2", mk_st("h2", fc=True, waiting=[w_h2], plan=plan_fc)),
            mk_entry("h3", mk_st("h3", waiting=[w_other])),
            mk_entry("h4", mk_st("h4", waiting=[w_other, w_direct, w_blocked])),
            mk_entry("b_aid", mk_st("b_aid", running=[r_aid])),
        ]
        regs = [{"host": "pool:a100", "queues": [{"root": "/data/alice/pa", "jobs": "jobs/s.txt", "project": "pa", "shared": "a100"}]}]
        with mock.patch.object(P.LS, "primary", return_value=True), mock.patch.object(U, "_read", return_value={"users": {"alice": {"role": "user"}, "bob": {"role": "user"}}}):
            res = P.tick(entries, regs, now, lan_ok=True, pool_map=pm)

        q = res["pools"][0]["queue"]
        # 原有字段向后兼容
        self.assertEqual(q["lists"], 1)
        self.assertEqual(q["aid"], {"n": 1, "rows": 1})
        self.assertEqual(q["backlog"], 3)
        items = q["items"]
        names = [x["name"] for x in items]
        # 4 台共享队头 s_head 严格去重只保留 1 行；running/frozen/verify 均被排除；s_b1/s_b2、direct_1、blocked_1 全部合入
        self.assertEqual(names.count("s_head"), 1)
        for excluded in ("s_running", "s_frozen", "s_verify"):
            self.assertNotIn(excluded, names)
        self.assertEqual(names, ["s_head", "direct_1", "s_b1", "s_b2", "blocked_1"])
        # s_head 取屏障代表行 + 最小 since + fc 推演的 start/est_host
        head = items[0]
        self.assertEqual((head["shared"], head["host"], head["est_host"]), ("a100", None, "h1"))
        self.assertEqual((head["since"], head["start"], head["gpu_n"], head["excl"], head["state"]), (now - 2400, now + 600, 2, "gpu", "excl"))
        self.assertTrue(head["pos"]["barrier"])
        self.assertEqual(head["pool_rank"], 1)
        # direct_1 标明绑定主机 h4
        self.assertEqual((items[1]["host"], items[1]["shared"], items[1]["pool_rank"]), ("h4", None, 2))
        # s_b1 取 fc 预计落机 h3 与推演 start；s_b2 无推演时刻走 todo 积压兜底
        self.assertEqual((items[2]["backlog"], items[2]["est_host"], items[2]["start"], items[2]["state"], items[2]["pool_rank"]), (True, "h3", now + 1800, "backlog", 3))
        self.assertEqual((items[3]["backlog"], items[3]["est_host"], items[3]["start"], items[3]["state"], items[3]["pool_rank"]), (True, None, None, "backlog", 4))
        # blocked_1 排在末尾、无 pool_rank、状态为 dep_fail
        self.assertEqual((items[4]["state"], items[4]["pool_rank"]), ("dep_fail", None))

        # 性能与截断回归：超 POOL_QUEUE_ITEMS_MAX（3000 积压行 × 4 机）正常截断且耗时远低于 1 秒
        big_todo = {**todo_entry, "jobs": [f"bulk_{i}" for i in range(3000)], "frozen": [], "verify": []}
        big_entries = [mk_entry(hid, {**mk_st(hid), "todo": [big_todo]}) for hid in ("h1", "h2", "h3", "h4")]
        t0 = time.monotonic()
        with mock.patch.object(P.LS, "primary", return_value=True), mock.patch.object(U, "_read", return_value={"users": {}}):
            res_big = P.tick(big_entries, regs, now, lan_ok=True, pool_map=pm)
        dt = time.monotonic() - t0
        qb = res_big["pools"][0]["queue"]
        self.assertEqual(len(qb["items"]), P.POOL_QUEUE_ITEMS_MAX)
        self.assertEqual(qb["items_total"], 3000)
        self.assertTrue(qb["items_truncated"])
        self.assertLess(dt, 1.0, f"3000 行池去重耗时过长：{dt:.3f}s")

    def test_pool_queue_items_paused_todo_and_aid_host(self):
        """#859 复审回归：todo 中 held='paused' 清单保留暂停状态且不占正常顺位；单机 drain 不误判全池暂停；池外代领机共享 waiting 合并去重且不吞其直投任务。"""
        from labmon import config as CF
        from labmon import overview as OV
        from labmon import pool as P
        from labmon import users as U

        now = 1_760_000_000.0
        hosts_toml = """
[pools.a100]
label = "A100 开放池"
hosts = ["h1", "h2"]
members = ["alice", "bob"]
exclusive = false

[[hosts]]
id = "h1"
label = "节点 1"
ssh = "root@10.0.0.1"
worker_home = "/data/lab/labmon"

[[hosts]]
id = "h2"
label = "节点 2"
ssh = "root@10.0.0.2"
worker_home = "/data/lab/labmon"

[[hosts]]
id = "b_aid"
label = "借来代领机"
ssh = "root@10.0.0.9"
worker_home = "/data/lab/labmon"
"""
        (self.d / "hosts.toml").write_text(hosts_toml)
        pm = CF.pools()
        h_map = {h["id"]: h for h in CF.active_hosts()}
        sd = self.d / "state" / "overview"
        sd.mkdir(parents=True, exist_ok=True)

        sh_active = {"root": "/data/alice/pa", "jobs": "jobs/active.txt", "project": "pa", "pool": "a100", "par": 1, "empty": False, "take": True}
        sh_paused = {"root": "/data/alice/pa", "jobs": "jobs/paused.txt", "project": "pa", "pool": "a100", "par": 1, "empty": False, "take": True}

        def mk_entry(hid, st):
            e = OV._host_entry(h_map[hid], {"status": st, "clock": int(now)}, None, False, None, sd, now, pool_map=pm)
            OV._annotate(e, h_map[hid], [], {}, {}, now)
            return e

        # h1 处于单机 drain（held='drain'），h2 正常（held=None）→ active.txt 仍可由 h2 认领，不算全池暂停；
        # paused.txt 状态目录有 paused 文件（held='paused'）→ 必须标 state='paused'、backlog=False、pool_rank=None 且排在末尾；
        # 池外借来代领机 b_aid 同时报告共享等待 aid_shared_head 与自己的非共享任务 aid_local_only
        st_h1 = {
            "t": now, "info": {"gpus": [{"i": 0, "uuid": "G1"}]}, "shared_pools": ["a100"], "shared_scope": {"a100": None},
            "shared_lists": [sh_active, sh_paused],
            "todo": [
                {"project": "pa", "root": "/data/alice/pa", "queue": "jobs/active.txt", "shared": "a100", "jobs": ["act_1", "aid_shared_head"], "held": "drain"},
                {"project": "pa", "root": "/data/alice/pa", "queue": "jobs/paused.txt", "shared": "a100", "jobs": ["paused_1"], "held": "paused"},
            ],
            "running": [], "external": [], "gpu_procs": [], "waiting": [], "overrides": [], "plan": {"t": now, "lanes": []},
        }
        st_h2 = {
            "t": now, "info": {"gpus": [{"i": 0, "uuid": "G2"}]}, "shared_pools": ["a100"], "shared_scope": {"a100": None},
            "shared_lists": [sh_active, sh_paused],
            "todo": [
                {"project": "pa", "root": "/data/alice/pa", "queue": "jobs/active.txt", "shared": "a100", "jobs": ["act_1", "aid_shared_head"], "held": None},
                {"project": "pa", "root": "/data/alice/pa", "queue": "jobs/paused.txt", "shared": "a100", "jobs": ["paused_1"], "held": "paused"},
            ],
            "running": [], "external": [], "gpu_procs": [], "waiting": [], "overrides": [], "plan": {"t": now, "lanes": []},
        }
        st_aid = {
            "t": now, "info": {"gpus": [{"i": 0, "uuid": "GA"}]}, "shared_pools": ["a100"], "shared_scope": {"a100": None},
            "shared_lists": [sh_active],
            "todo": [
                {"project": "pa", "root": "/data/alice/pa", "queue": "jobs/active.txt", "shared": "a100", "jobs": ["act_1", "aid_shared_head"], "held": None},
            ],
            "running": [], "external": [], "gpu_procs": [],
            "waiting": [
                {"kind": "queue", "project": "pa", "name": "aid_shared_head", "root": "/data/alice/pa", "queue": "jobs/active.txt",
                 "shared": "a100", "gpu_n": 1, "code": "pool_hold_other", "why": "由主机 h1 预约排空", "since": now - 500, "pos": {"n": 1, "barrier": False}},
                {"kind": "queue", "project": "pb", "name": "aid_local_only", "root": "/data/bob/pb", "queue": "jobs/local.txt",
                 "gpu_n": 1, "code": "vram", "why": "显存不够", "since": now - 200, "pos": {"n": 2, "barrier": False}},
            ],
            "overrides": [], "plan": {"t": now, "lanes": []},
        }
        regs = [{"host": "pool:a100", "queues": [
            {"root": "/data/alice/pa", "jobs": "jobs/active.txt", "project": "pa", "shared": "a100"},
            {"root": "/data/alice/pa", "jobs": "jobs/paused.txt", "project": "pa", "shared": "a100"},
        ]}]
        entries = [mk_entry("h1", st_h1), mk_entry("h2", st_h2), mk_entry("b_aid", st_aid)]
        with mock.patch.object(P.LS, "primary", return_value=True), mock.patch.object(U, "_read", return_value={"users": {}}):
            res = P.tick(entries, regs, now, lan_ok=True, pool_map=pm)

        items = res["pools"][0]["queue"]["items"]
        by_name = {x["name"]: x for x in items}
        # 池外代领机的共享等待项进入池列表并排在首位，但它的非共享本地任务绝不混入池列表
        self.assertIn("aid_shared_head", by_name)
        self.assertNotIn("aid_local_only", by_name)
        # 顺序：已排位 aid_shared_head (#1) -> 正常积压 act_1 (#2，单机 drain 不误判暂停) -> 暂停清单 paused_1 (无顺位)
        self.assertEqual([x["name"] for x in items], ["aid_shared_head", "act_1", "paused_1"])
        self.assertEqual((by_name["aid_shared_head"]["pool_rank"], by_name["aid_shared_head"]["shared"]), (1, "a100"))
        self.assertEqual((by_name["act_1"]["state"], by_name["act_1"]["backlog"], by_name["act_1"]["pool_rank"]), ("backlog", True, 2))
        self.assertEqual((by_name["paused_1"]["state"], by_name["paused_1"]["held"], by_name["paused_1"]["backlog"], by_name["paused_1"]["pool_rank"]),
                         ("paused", "paused", False, None))

        # 回归：正式成员机 h1 处于单机 drain（held='drain', pos=None），池外代领机 b_aid 正常参与认领（pos={n:1}, start=now+300）
        # 必须选中可认领的 b_aid 记录，绝不因成员机优先把单机 drain 误升为全池 paused；
        # 且若只有 drain 成员机上报了 waiting（另一个活跃成员机 h2 在 todo 里 held=None），也不误判为全池 paused。
        st_h1_drain = {
            **st_h1,
            "waiting": [
                {"kind": "queue", "project": "pa", "name": "aid_shared_head", "root": "/data/alice/pa", "queue": "jobs/active.txt",
                 "shared": "a100", "gpu_n": 1, "held": "drain", "why": "已暂停：本机正在排空（drain）", "since": now - 10, "pos": None},
                {"kind": "queue", "project": "pa", "name": "act_1", "root": "/data/alice/pa", "queue": "jobs/active.txt",
                 "shared": "a100", "gpu_n": 1, "held": "drain", "why": "已暂停：本机正在排空（drain）", "since": now - 10, "pos": None},
            ],
        }
        st_aid_live = {
            **st_aid,
            "waiting": [
                {"kind": "queue", "project": "pa", "name": "aid_shared_head", "root": "/data/alice/pa", "queue": "jobs/active.txt",
                 "shared": "a100", "gpu_n": 1, "code": "vram", "why": "显存不够", "since": now - 500, "start": now + 300,
                 "pos": {"n": 1, "barrier": False}},
            ],
        }
        entries_drain = [mk_entry("h1", st_h1_drain), mk_entry("h2", st_h2), mk_entry("b_aid", st_aid_live)]
        with mock.patch.object(P.LS, "primary", return_value=True), mock.patch.object(U, "_read", return_value={"users": {}}):
            res_drain = P.tick(entries_drain, regs, now, lan_ok=True, pool_map=pm)
        by_d = {x["name"]: x for x in res_drain["pools"][0]["queue"]["items"]}
        self.assertEqual((by_d["aid_shared_head"]["state"], by_d["aid_shared_head"]["held"], by_d["aid_shared_head"]["pool_rank"],
                          by_d["aid_shared_head"]["since"], by_d["aid_shared_head"]["start"]),
                         ("vram", None, 1, now - 500, now + 300))
        self.assertEqual((by_d["act_1"]["state"], by_d["act_1"]["held"], by_d["act_1"]["backlog"], by_d["act_1"]["pool_rank"]),
                         ("backlog", None, True, 2))
        self.assertEqual((by_d["paused_1"]["state"], by_d["paused_1"]["held"], by_d["paused_1"]["pool_rank"]),
                         ("paused", "paused", None))

        # 预审回归 1（P2）：开放池成员机同时认领同盘域共享清单（shared='domain'），绝不误归为本池 direct_items 重复计入；
        # 预审回归 2（P2）：单机 pause 覆盖（仅 h1 held='pause'，h2 活跃 held=None）不得将同清单队头/队身误升为全池暂停；
        # 预审回归 3（P3）：同项目多清单含同名任务时，仅按 pk 隔离跳过 running，不误杀另一清单同名任务。
        sh_dom = {"root": "/data/alice/pa", "jobs": "jobs/dom.txt", "project": "pa", "pool": "domain", "par": 1, "empty": False, "take": True}
        sh_b = {"root": "/data/alice/pa", "jobs": "jobs/other_pool.txt", "project": "pa", "pool": "a100", "par": 1, "empty": False, "take": True}
        w_dom_explicit = {"kind": "queue", "project": "pa", "name": "dom_job", "root": "/data/alice/pa", "queue": "jobs/dom.txt",
                          "shared": "domain", "gpu_n": 1, "code": "vram", "why": "显存不够", "since": now - 90, "pos": {"n": 1, "barrier": False}}
        w_dom_legacy = {"kind": "queue", "project": "pa", "name": "dom_job_old", "root": "/data/alice/pa", "queue": "jobs/dom.txt",
                        "gpu_n": 1, "code": "vram", "why": "显存不够", "since": now - 80, "pos": {"n": 2, "barrier": False}}
        st_h1_pause = {
            "t": now, "info": {"gpus": [{"i": 0, "uuid": "G1"}]}, "shared_pools": ["a100", "domain"], "shared_scope": {"a100": None, "domain": ["pa"]},
            "shared_lists": [sh_active, sh_b, sh_dom],
            "todo": [
                {"project": "pa", "root": "/data/alice/pa", "queue": "jobs/active.txt", "shared": "a100", "jobs": ["same_name", "tail_1"], "held": "pause"},
                {"project": "pa", "root": "/data/alice/pa", "queue": "jobs/other_pool.txt", "shared": "a100", "jobs": ["same_name"], "held": None},
                {"project": "pa", "root": "/data/alice/pa", "queue": "jobs/dom.txt", "shared": "domain", "jobs": ["dom_job", "dom_job_old"], "held": None},
            ],
            "running": [
                {"project": "pa", "name": "same_name", "root": "/data/alice/pa", "queue": "jobs/active.txt", "gpus": ["G1"], "t0": now - 60},
            ],
            "external": [], "gpu_procs": [],
            "waiting": [
                {"kind": "queue", "project": "pa", "name": "tail_1", "root": "/data/alice/pa", "queue": "jobs/active.txt",
                 "shared": "a100", "gpu_n": 1, "held": "pause", "why": "已暂停：项目在本机暂停", "since": now - 20, "pos": None},
                w_dom_explicit, w_dom_legacy,
            ],
            "overrides": [], "plan": {"t": now, "lanes": []},
        }
        st_h2_live = {
            "t": now, "info": {"gpus": [{"i": 0, "uuid": "G2"}]}, "shared_pools": ["a100", "domain"], "shared_scope": {"a100": None, "domain": ["pa"]},
            "shared_lists": [sh_active, sh_b, sh_dom],
            "todo": [
                {"project": "pa", "root": "/data/alice/pa", "queue": "jobs/active.txt", "shared": "a100", "jobs": ["same_name", "tail_1", "tail_2"], "held": None},
                {"project": "pa", "root": "/data/alice/pa", "queue": "jobs/other_pool.txt", "shared": "a100", "jobs": ["same_name"], "held": None},
                {"project": "pa", "root": "/data/alice/pa", "queue": "jobs/dom.txt", "shared": "domain", "jobs": ["dom_job", "dom_job_old"], "held": None},
            ],
            "running": [], "external": [], "gpu_procs": [],
            "waiting": [w_dom_explicit, w_dom_legacy],
            "overrides": [], "plan": {"t": now, "lanes": []},
        }
        regs_dom = regs + [
            {"host": "pool:a100", "queues": [{"root": "/data/alice/pa", "jobs": "jobs/other_pool.txt", "project": "pa", "shared": "a100"}]},
            {"host": "domain", "queues": [{"root": "/data/alice/pa", "jobs": "jobs/dom.txt", "project": "pa", "shared": "domain"}]},
        ]
        entries_dom = [mk_entry("h1", st_h1_pause), mk_entry("h2", st_h2_live)]
        with mock.patch.object(P.LS, "primary", return_value=True), mock.patch.object(U, "_read", return_value={"users": {}}):
            res_dom = P.tick(entries_dom, regs_dom, now, lan_ok=True, pool_map=pm)
        by_dom = {x["name"]: x for x in res_dom["pools"][0]["queue"]["items"]}
        self.assertNotIn("dom_job", by_dom)
        self.assertNotIn("dom_job_old", by_dom)
        # 单机 pause 下，同清单队头 tail_1 与队身 tail_2 均保持正常待认领且获正常顺位
        self.assertEqual((by_dom["tail_1"]["state"], by_dom["tail_1"]["held"], by_dom["tail_1"]["backlog"]), ("backlog", None, True))
        self.assertIsNotNone(by_dom["tail_1"]["pool_rank"])
        self.assertEqual((by_dom["tail_2"]["state"], by_dom["tail_2"]["held"], by_dom["tail_2"]["backlog"]), ("backlog", None, True))
        self.assertIsNotNone(by_dom["tail_2"]["pool_rank"])
        # 同项目另一条清单 other_pool.txt 的同名任务 same_name 不因 active.txt 的 running 被误跳过
        self.assertIn("same_name", by_dom)
        self.assertEqual(by_dom["same_name"]["queue"], "jobs/other_pool.txt")

        # 终审回归（P2）：状态过期的开放池成员机（worker_up=False）仍保留其最后已知非共享直投等待任务并标 stale=True，
        # 不将其过时共享等待掺入活跃共享队列，且同机曾领过的 domain 共享等待也不误归直投。
        st_h1_stale = {
            "t": now - 3600, "info": {"gpus": [{"i": 0, "uuid": "G1"}]},
            "shared_pools": ["a100", "domain"], "shared_scope": {"a100": None, "domain": ["pa"]},
            "shared_lists": [sh_active, sh_dom],
            "todo": [{"project": "pa", "root": "/data/alice/pa", "queue": "jobs/dom.txt", "shared": "domain", "jobs": ["dom_job"], "held": None}],
            "running": [], "external": [], "gpu_procs": [],
            "waiting": [
                {"kind": "queue", "project": "pb", "name": "stale_direct_job", "root": "/data/bob/pb", "queue": "jobs/direct.txt",
                 "gpu_n": 1, "code": "vram", "why": "显存不够", "since": now - 4000, "pos": {"n": 1, "barrier": False}},
                {"kind": "queue", "project": "pa", "name": "stale_pool_shared", "root": "/data/alice/pa", "queue": "jobs/active.txt",
                 "shared": "a100", "gpu_n": 1, "code": "vram", "why": "显存不够", "since": now - 4000, "pos": {"n": 2, "barrier": False}},
                w_dom_explicit,
            ],
            "overrides": [], "plan": {"t": now - 3600, "lanes": []},
        }
        e_h1_stale = mk_entry("h1", st_h1_stale)
        self.assertFalse(e_h1_stale["worker_up"])
        e_h2_empty = mk_entry("h2", {**st_h2_live, "shared_lists": [], "todo": [], "waiting": []})
        with mock.patch.object(P.LS, "primary", return_value=True), mock.patch.object(U, "_read", return_value={"users": {}}):
            res_stale = P.tick([e_h1_stale, e_h2_empty], regs_dom, now, lan_ok=True, pool_map=pm)
        q_stale = res_stale["pools"][0]["queue"]
        by_st = {x["name"]: x for x in q_stale["items"]}
        self.assertEqual(list(by_st), ["stale_direct_job"])
        self.assertEqual((by_st["stale_direct_job"]["host"], by_st["stale_direct_job"]["stale"], by_st["stale_direct_job"]["pool_rank"]),
                         ("h1", True, 1))

    def test_shared_consumers_includes_unclaimed_borrow_and_proj_events(self):
        """#875 真实上游端到端集成（collect.build → serve.proj_events → page.html）：
        验证 pool.shared_consumer_view 复用 claim_sources + consumes 并纳入同池/同盘已归还借用机及 [since, returned] 窗口，
        经 collect.build() 真实产出 lane["consumers"] / lane["consumer_spans"]，直接喂给 serve.proj_events() 与 page.html 扫描线。"""
        import re
        import shutil
        import subprocess
        from labmon import collect as CL
        from labmon import serve as SV

        t_now = 1700010000.0
        h_sec = 3600.0
        ret_since = t_now - 5 * h_sec
        ret_at = t_now - 1.3 * h_sec
        brw_since = t_now - 0.5 * h_sec
        hosts_cfg = [
            {"id": "h1", "label": "h1（池成员）", "worker_home": "/data/labmon"},
            {"id": "h-brw", "label": "h-brw（同盘借用）", "worker_home": "/data/labmon",
             "borrow": {"holder": "PEER", "since": brw_since, "for": ["pa"]}},
            {"id": "h-ret", "label": "h-ret（已归还借用）", "worker_home": "/data/labmon", "users": ["alice"],
             "returned": ret_at, "borrow": {"holder": "PEER2", "since": ret_since, "for": ["pa"]}},
            {"id": "h-other", "label": "h-other（别处）", "worker_home": "/other/labmon"},
        ]
        pm = {"p1": {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["h1"], "members": ["alice"], "worker_home": "/data/labmon"}}
        regs = [{"host": "pool:p1", "state": "pool", "home": "/data/labmon", "queues": [
            {"root": "/data/pa", "jobs": "jobs/s.txt", "project": "pa", "shared": "p1"},
        ]}]
        # h1 掉线（无 status）、h-brw 在线带 CLAIM_CAP 但尚未认领过任务、h-ret 已归还、h-other 不在同盘
        glob_snap = {
            "hosts": [
                {"id": "h1", "error": "SSH 超时", "worker_up": False, "status": None},
                {"id": "h-brw", "error": None, "worker_up": True,
                 "status": {"caps": [P.CLAIM_CAP], "shared_pools": [], "shared_lists": []}},
            ],
            "regs": regs,
            "projects": [],
            "colors": {},
        }
        cfg = {
            "id": "pa", "title": "项目 A", "refresh": 60, "interval": 60, "history_hours": 24,
            "markers": [], "groups": [], "auto_groups": False, "alerts": {"stale_min": 5, "disk_gb": 10, "gpu_idle_min": 15, "noprogress_min": 30, "log_silent_min": 30},
            "hosts": [
                {"id": "pool:p1", "label": "池1", "pool": True, "ssh": None, "returned": None, "mounts": [], "checks": []},
                {"id": "h1", "label": "h1（池成员）", "ssh": None, "returned": None, "mounts": [], "checks": []},
                {"id": "h-brw", "label": "h-brw（同盘借用）", "reader_only": True, "ssh": None, "returned": None, "mounts": [], "checks": []},
            ],
            "queues": [
                {"id": "ps/jobs/s.txt", "host": "pool:p1", "read_via": "h-brw", "type": "gpu_queue", "root": "/data/pa", "jobs": "jobs/s.txt",
                 "label": "车道 1", "discover": False, "project": "pa", "reg_shared": "p1", "state_dir": "state", "logs_dir": "logs", "par": 2},
            ],
        }
        probes = {
            "pool:p1": (None, None),
            "h-brw": ({"t": t_now, "gpu": [], "cgroup": {}, "mounts": {}, "checks": {},
                       "queues": {"ps/jobs/s.txt": {"jobs": [{"name": "j1", "est": 60, "done": False, "failed": False}],
                                                    "current": None, "activity": t_now - 100}}}, None),
            "h1": (None, "SSH 超时"),
        }
        scope = lambda p: {"static_hosts": [], "pool_hosts": ["h1"], "borrowed_hosts": ["h-brw"], "pools": ["p1"]}  # noqa: E731
        out_dir = Path(self.tmp.name) / "out_build_875"
        out_dir.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(P.CF, "pools", return_value=pm), \
                mock.patch.object(P.CF, "active_hosts", return_value=[h for h in hosts_cfg if not h.get("returned")]), \
                mock.patch.object(P.CF, "all_hosts", return_value=hosts_cfg), \
                mock.patch.object(P.PJ, "compute_scope", side_effect=scope), \
                mock.patch.object(P, "_member_projects", return_value=None), \
                mock.patch.object(CL, "pools", return_value=pm), \
                mock.patch.object(CL, "user_hosts", return_value=hosts_cfg):
            snap = CL.build(cfg, probes, out_dir, lan={"ok": True}, glob_snap=glob_snap)

        snap_host_ids = [h["id"] for h in snap["hosts"]]
        self.assertNotIn("h-brw", snap_host_ids)
        self.assertNotIn("h-ret", snap_host_ids)
        sh_lane = next((ln for ln in snap["lanes"] if ln.get("id") == "ps/jobs/s.txt"), None)
        self.assertIsNotNone(sh_lane, snap["lanes"])
        self.assertEqual(sh_lane.get("consumers"), ["h-brw", "h-ret", "h1"])
        self.assertEqual(sh_lane.get("consumer_spans"), {
            "h-brw": [brw_since, None],
            "h-ret": [ret_since, ret_at],
        })

        # 直接把真实 collect.build() 产出的 snap 喂给 serve.proj_events()
        fake_proj = mock.MagicMock()
        fake_proj.id = "pa"
        fake_proj.snapshot.return_value = snap
        captured = {}
        with mock.patch.object(SV.U, "owner_of", return_value="alice"), \
                mock.patch.object(SV, "snapshot", return_value=glob_snap), \
                mock.patch.object(SV, "user_hosts", return_value=hosts_cfg), \
                mock.patch.object(SV, "project_host_events", side_effect=lambda pid, hs, *a, **k: captured.setdefault("hs", list(hs)) and {}):
            SV.proj_events(fake_proj, days=7)
        for hid in ("h-brw", "h-ret", "h1"):
            self.assertIn(hid, captured["hs"])

        # 直接把真实 collect.build() 产出的 snap 渲染进 page.html，在 node DOM 桩中验证已归还借用机归还前不误标全池掉线、归还后精准归因
        if shutil.which("node"):
            snap["generated"] = t_now
            page_html = CL.render_page("page.html", snap)
            pg_js = re.search(r"<script>([\s\S]*)</script>", page_html).group(1)
            js_path = out_dir / "page.js"
            snap_path = out_dir / "snap.json"
            ev_path = out_dir / "ev.json"
            js_path.write_text(pg_js, encoding="utf-8")
            snap_path.write_text(json.dumps(snap), encoding="utf-8")
            ev_path.write_text(json.dumps({
                "colors": {}, "occ": {},
                "events": {
                    "h1": [{"t": t_now - 1.9 * h_sec, "kind": "host_down", "host": "h1", "msg": "h1 掉线"},
                           {"t": t_now - 1.0 * h_sec, "kind": "host_up", "host": "h1", "msg": "h1 恢复"}],
                    "h-ret": [], "h-brw": [],
                },
            }), encoding="utf-8")
            dom_js = Path(__file__).resolve().parent / "pages" / "dom.js"
            node_code = (
                "const fs=require('fs'),{mkCtx,run,freezeClock}=require(process.argv[1]);"
                "const snap=JSON.parse(fs.readFileSync(process.argv[3],'utf8'));"
                "const ev=JSON.parse(fs.readFileSync(process.argv[4],'utf8'));"
                "freezeClock(snap.generated*1000);"
                "const C=mkCtx(fs.readFileSync(process.argv[2],'utf8'),snap,{filename:'page.js'});"
                "C.EV0=ev; run(C,'EV=EV0; render();');"
                "const w=run(C,`gapWhy(D.lanes.find(l=>l.id==='ps/jobs/s.txt'),${Number(process.argv[5])},${Number(process.argv[6])},hostBands('pool:p1'))`);"
                "console.log(JSON.stringify(w));"
            )
            out = subprocess.check_output(
                ["node", "-e", node_code, str(dom_js), str(js_path), str(snap_path), str(ev_path),
                 str(t_now - 2.0 * h_sec), str(t_now - 0.8 * h_sec)],
                text=True, encoding="utf-8",
            )
            why = json.loads(out)
            self.assertEqual(len(why), 1, why)
            self.assertEqual(why[0]["short"], "全池掉线", why)
            self.assertAlmostEqual(why[0]["t0"], ret_at, places=1)
            self.assertAlmostEqual(why[0]["t1"], t_now - 1.0 * h_sec, places=1)

        # hosts.toml 池配置异常（ConfigError）时不中断采集，温和降级从 wst 的 consumes 汇总在线消费机
        wst_fallback = {"h2": {"id": "h2", "status": {"shared_pools": ["p1"]}}}
        with mock.patch.object(P.CF, "pools", side_effect=P.CF.ConfigError("bad pool")), \
                mock.patch.object(P.CF, "active_hosts", side_effect=P.CF.ConfigError("bad hosts")), \
                mock.patch.object(P.CF, "all_hosts", side_effect=P.CF.ConfigError("bad hosts")):
            self.assertEqual(P.shared_consumers("p1", "pa", wst_fallback), ["h2"])

        # 独立兜底复核 P1-1 + P2-1 回归：
        # 1) 管理员归还 borrow_for=None 的私借机（users=[]）不得泄露到普通用户 alice 的项目 consumers/consumer_spans；
        # 2) 非池成员项目不得看到已归还池成员；
        # 3) returned=True（无有限时间戳）的归还机即使 wst 仍残留 shared_pools，也不得进入 consumers/consumer_spans
        alice_ident = U.Ident("alice", "user", frozenset({"read", "project"}), "session", "k")
        bob_ident = U.Ident("bob", "user", frozenset({"read", "project"}), "session", "k")
        sec_hosts = [
            {"id": "h1", "label": "h1（池成员）", "worker_home": "/data/labmon"},
            {"id": "h-admin-ret", "label": "h-admin-ret（管理员私借已还）", "worker_home": "/data/labmon",
             "users": [], "returned": ret_at, "borrow": {"holder": "PEER", "since": ret_since, "for": None}},
            {"id": "h-bool-ret", "label": "h-bool-ret（无时间戳归还）", "worker_home": "/data/labmon",
             "users": ["alice"], "returned": True, "borrow": {"holder": "PEER", "since": ret_since, "for": ["pa"]}},
            {"id": "h-pool-ret", "label": "h-pool-ret（已归还池成员）", "worker_home": "/data/labmon",
             "returned": ret_at},
        ]
        pm_sec = {"p1": {"id": "p1", "host_id": "pool:p1", "label": "池1", "hosts": ["h1", "h-pool-ret"], "members": ["alice"], "worker_home": "/data/labmon"}}
        wst_sec = {"h-bool-ret": {"id": "h-bool-ret", "status": {"shared_pools": ["p1"]}}}
        with mock.patch.object(P.CF, "pools", return_value=pm_sec), \
                mock.patch.object(P.CF, "all_hosts", return_value=sec_hosts), \
                mock.patch.object(P.PJ, "_scope_actor", return_value=alice_ident), \
                mock.patch.object(P, "_proj_member", side_effect=lambda proj, pcfg: proj == "pa"):
            c_alice, sp_alice = P.shared_consumer_view("p1", "pa", wst_sec, regs=regs, include_returned=True)
            self.assertNotIn("h-admin-ret", c_alice)
            self.assertNotIn("h-admin-ret", sp_alice)
            self.assertNotIn("h-bool-ret", c_alice)
            self.assertNotIn("h-bool-ret", sp_alice)
            self.assertIn("h-pool-ret", c_alice)
        with mock.patch.object(P.CF, "pools", return_value=pm_sec), \
                mock.patch.object(P.CF, "all_hosts", return_value=sec_hosts), \
                mock.patch.object(P.PJ, "_scope_actor", return_value=bob_ident), \
                mock.patch.object(P, "_proj_member", return_value=False):
            c_bob, sp_bob = P.shared_consumer_view("p1", "p-outsider", wst_sec, regs=regs, include_returned=True)
            self.assertNotIn("h-pool-ret", c_bob)
            self.assertNotIn("h-admin-ret", c_bob)
            self.assertNotIn("h-bool-ret", c_bob)


if __name__ == "__main__":
    unittest.main()

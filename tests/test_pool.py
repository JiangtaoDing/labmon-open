"""共有型算力池（#212 PR 2）与旧借用池防回归（PR 1）离线测试：
- 旧借用推广型算力池字段（lend / lend_hours / borrow_pool）与旧路由彻底移除；
- `[pools.<id>]` 多池配置强校验（非法 id、重名、非 share_host、独立机、借用机、跨 worker_home、单机双池互斥、默认池解析、exclusive 缺省 true）；
- 权限与隐私隔离（池成员 / 通配 * / 非成员 / 管理员、pool.summary 脱敏、kind=pool 归 sched 分类且按本人项目过滤、exclusive=true 拦截直投单台）；
- 即时落机、全池忙选台、按人公平份额与内存扣减防单人霸占、Work-Stealing 空闲窃取与 10 分钟冷却防抖、异常自动撤离、依赖与 elsewhere 暂留、全池 nofit 告警；
- 多池共存、worker status/fit --list/add/rm 路由、pool._heads 读错不误标 done（#99 PR #93）。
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
from labmon import collect as C  # noqa: E402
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
                    share: dict | None = None, pool_heads: dict | None = None,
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
        "pool_heads": pool_heads or {},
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

    def test_shared_switch(self):
        # #581：[pools.<id>] shared 是池级共享队列开关（缺省 false），只认布尔值；池里有出站 Agent 主机的不能开
        base = '[pools.a100]\nhosts = ["h1", "h2"]\nmembers = ["alice"]\n'
        self.write_shared(base)
        self.assertFalse(CF.pools()["a100"]["shared"])
        self.write_shared(base + "shared = false\n")
        self.assertFalse(CF.pools()["a100"]["shared"])
        self.write_shared(base + "shared = 1\n")
        with self.assertRaises(CF.ConfigError) as e:
            CF.pools()
        self.assertIn("true 或 false", str(e.exception))
        self.write_shared(base + "shared = true\n")
        self.assertTrue(CF.pools()["a100"]["shared"])
        ag = '[[hosts]]\nid = "ag1"\ntransport = "agent"\nstandalone = false\nworker_home = "/data/lab/labmon"\ndata_root = "/data/lab"\nshare_host = true\n\n'
        self.write_shared(ag + '[pools.a100]\nhosts = ["h1", "ag1"]\nmembers = ["alice"]\n')
        self.assertFalse(CF.pools()["a100"]["shared"])
        self.write_shared(ag + '[pools.a100]\nhosts = ["h1", "ag1"]\nmembers = ["alice"]\nshared = true\n')
        with self.assertRaises(CF.ConfigError) as e:
            CF.pools()
        self.assertIn("出站 Agent 主机（ag1）", str(e.exception))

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
        self.assertIn("独立主机", str(e.exception))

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

        # 共有池引擎内部传 pool="a100" 允许落机到 h1；开放池 h3（exclusive=false）允许直接 add
        with mock.patch.object(W, "run_out", return_value=(0, "ok\n")) as run:
            S.reg_move("h1", [{"host": "pool:a100", "project": "pa", "root": "/data/lab/pa", "jobs": "jobs/q.txt"}],
                       pool="a100", pool_reason="测试落机")
            self.assertEqual(run.call_args.kwargs.get("pool"), "a100")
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
                       "gpus": 2, "free_gpus": 1, "running": 1, "queued": 0, "pending": 2, "placed": 1}],
            "lists": {
                "/data/lab/pa|jobs/a.txt": {"pool": "a100", "project": "pa", "root": "/data/lab/pa", "jobs": "jobs/a.txt"},
                "/data/lab/pb|jobs/b.txt": {"pool": "a100", "project": "pb", "root": "/data/lab/pb", "jobs": "jobs/b.txt"},
            },
        }
        # #550：管理员保留完整池管理（含 members、聚合 pending/nofit 与各人待放清单明细 lists）；普通成员与非成员隔离 100% 不变
        snap_pool["lists"]["/data/lab/pb|jobs/b.txt"]["nofit"] = True
        adm = P.summary(snap_pool, who("boss", "admin"))
        self.assertEqual(set(adm["lists"]), {"/data/lab/pa|jobs/a.txt", "/data/lab/pb|jobs/b.txt"})
        self.assertEqual(adm["pools"][0]["members"], ["alice"])
        self.assertEqual(adm["pools"][0]["pending"], 2)
        self.assertEqual(adm["pools"][0]["nofit"], 1)
        # 池成员 alice：看不到 members，lists 只留本人 pa
        mem = P.summary(snap_pool, who("alice"))
        self.assertNotIn("members", mem["pools"][0])
        self.assertEqual(list(mem["lists"]), ["/data/lab/pa|jobs/a.txt"])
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

    def test_view_filters_cross_pool_heads(self):
        """Codex P1：同 worker_home 两个不同成员池，普通用户经可见主机 status.pool_heads 绝不能读到未加入池或他人项目的待放清单。"""
        k_a = "pool:a100|/data/lab/pa|jobs/secret_a.txt"
        k_b = "pool:rtx4090|/data/lab/pb|jobs/my_b.txt"
        k_b_other = "pool:rtx4090|/data/lab/pa|jobs/other_in_4090.txt"
        ph = {
            k_a: {"pool": "pool:a100", "pool_id": "a100", "head": "secret_a1", "n": 2},
            k_b: {"pool": "pool:rtx4090", "pool_id": "rtx4090", "head": "my_b1", "n": 1},
            k_b_other: {"pool": "pool:rtx4090", "pool_id": "rtx4090", "head": "other_a1", "n": 1},
        }
        snap = {
            "generated": 1_700_000_000.0, "lan": {"ok": True}, "event_kinds": {}, "event_cats": [],
            "hosts": [make_host_entry("h1", pool_heads=ph), make_host_entry("h3", pool_heads=ph)],
            "projects": [{"id": "pa"}, {"id": "pb"}], "archived": [], "rebalance": {}, "colors": {},
            "regs": [
                {"host": "pool:a100", "state": "pool", "queues": [{"root": "/data/lab/pa", "jobs": "jobs/secret_a.txt", "project": "pa"}]},
                {"host": "pool:rtx4090", "state": "pool", "queues": [
                    {"root": "/data/lab/pb", "jobs": "jobs/my_b.txt", "project": "pb"},
                    {"root": "/data/lab/pa", "jobs": "jobs/other_in_4090.txt", "project": "pa"},
                ]},
            ],
            "occ": {}, "pool": None,
        }
        # bob 仅属于 rtx4090（h3），无权访问 a100（h1）与 pa；且前端零消费的 status.pool_heads 在视图层彻底剔除（#518）
        v_bob = U.view(who("bob"), snap)
        self.assertEqual([h["id"] for h in v_bob["hosts"]], ["h3"])
        self.assertNotIn("pool_heads", v_bob["hosts"][0]["status"])
        self.assertNotIn("secret_a1", json.dumps(v_bob, ensure_ascii=False))
        self.assertNotIn("other_a1", json.dumps(v_bob, ensure_ascii=False))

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

    def test_immediate_placement_fairness_and_load_ranking(self):
        # 场景：alice 已用 20 卡·时、bob 已用 1 卡·时；三人份清单同时入待放（pa 两条、pb 一条）；h1 有 2 空卡、h2 有 1 空卡、h3 满载
        # 期望：按人公平先给 bob 落最空台 h1，再给 alice 的第一条落 h2，第二条全池忙即时落到预计最快空出机 h3；每台同轮最多落 1 条
        heads = {
            "pool:a100|/data/lab/pa|jobs/a1.txt": {"pool": "pool:a100", "pool_id": "a100", "head": "a1", "n": 2},
            "pool:a100|/data/lab/pa|jobs/a2.txt": {"pool": "pool:a100", "pool_id": "a100", "head": "a2", "n": 2},
            "pool:a100|/data/lab/pb|jobs/b1.txt": {"pool": "pool:a100", "pool_id": "a100", "head": "b1", "n": 2},
        }
        sh = {"use": {"pa": 20.0, "pb": 1.0}, "weight": {}, "run": [], "half_life_h": 24.0}
        hosts = [
            make_host_entry("h1", gpus=2, busy_gpus=0, share=sh, pool_heads=heads, t=self.t),
            make_host_entry("h2", gpus=2, busy_gpus=1, share=sh, pool_heads=heads, t=self.t),
            make_host_entry("h3", gpus=1, busy_gpus=1, share=sh, pool_heads=heads, t=self.t),
        ]
        regs = [{
            "host": "pool:a100", "state": "pool", "queues": [
                {"root": "/data/lab/pa", "jobs": "jobs/a1.txt", "project": "pa"},
                {"root": "/data/lab/pa", "jobs": "jobs/a2.txt", "project": "pa"},
                {"root": "/data/lab/pb", "jobs": "jobs/b1.txt", "project": "pb"},
            ],
        }]
        moves = []

        def fake_fit(pcfg, it, cands):
            table = {
                "h1": {"ok": True, "nofit": False, "free_cards": 2, "free_vram": 80000, "same_proj": False, "load": {"run": 0, "wait": 0, "until": 0}},
                "h2": {"ok": True, "nofit": False, "free_cards": 1, "free_vram": 40000, "same_proj": False, "load": {"run": 1, "wait": 0, "until": self.t + 600}},
                "h3": {"ok": False, "nofit": False, "why": "显存不够", "free_cards": 0, "free_vram": 1000, "same_proj": False,
                       "load": {"run": 1, "wait": 0, "until": self.t + 300}},
            }
            return {"head": it["head"], "need": {"ngpu": 1, "est_min": 120}, "hosts": {h: table[h] for h in cands if h in table}}

        with mock.patch.object(LS, "primary", return_value=True):
            res = P.tick(hosts, regs, self.sw, self.t, move_fn=lambda to, it, pid, rsn: moves.append((to, it["project"], it["jobs"], rsn)), fit_fn=fake_fit)
        self.assertEqual([(m[0], m[1]) for m in moves], [("h1", "pb"), ("h2", "pa"), ("h3", "pa")])
        self.assertEqual(res["pools"][0]["pending"], 0)
        self.assertEqual(res["pools"][0]["placed"], 3)

    def test_shared_list_not_placed_by_tick(self):
        # #581 协议边界：共享队列的登记（overview 标 shared）由池内各台逐行认领，pool.tick 不整条落机、不窃取、不撤离
        k = "pool:a100|/data/lab/pa|jobs/s.txt"
        heads = {k: {"pool": "pool:a100", "pool_id": "a100", "head": "s1", "n": 3}}
        hosts = [make_host_entry(h, gpus=2, busy_gpus=0, pool_heads=heads, t=self.t) for h in ("h1", "h2", "h3")]
        regs = [{"host": "pool:a100", "state": "pool", "queues": [
            {"root": "/data/lab/pa", "jobs": "jobs/s.txt", "project": "pa", "shared": "a100"}]}]
        moves, fits = [], []

        def fake_fit(pcfg, it, cands):
            fits.append(it["jobs"])
            return {"head": it["head"], "need": {"ngpu": 1, "est_min": 60}, "hosts": {
                h: {"ok": True, "nofit": False, "free_cards": 2, "free_vram": 80000, "same_proj": False, "load": {"run": 0, "wait": 0, "until": 0}}
                for h in cands}}

        with mock.patch.object(LS, "primary", return_value=True):
            P.tick(hosts, regs, self.sw, self.t, move_fn=lambda to, it, pid, rsn: moves.append((to, it["jobs"])), fit_fn=fake_fit)
        self.assertEqual((moves, fits), ([], []))
        # 对照：同一条不带 shared（整条交给池）照常落机
        regs[0]["queues"][0].pop("shared")
        with mock.patch.object(LS, "primary", return_value=True):
            P.tick(hosts, regs, self.sw, self.t + 1, move_fn=lambda to, it, pid, rsn: moves.append((to, it["jobs"])), fit_fn=fake_fit)
        self.assertEqual([m[1] for m in moves], ["jobs/s.txt"])

    def test_work_stealing_and_cooldown(self):
        # h2 上 pa 的池清单正在排队（无在跑任务），此时 h1 空闲 → 立刻空闲窃取搬到 h1
        hosts = [
            make_host_entry("h1", gpus=1, busy_gpus=0, t=self.t),
            make_host_entry("h2", gpus=1, busy_gpus=1,
                            waiting=[{"name": "a1", "project": "pa", "root": "/data/lab/pa", "queue": "jobs/a1.txt",
                                      "since": self.t - 60, "why": "显存不够"}], t=self.t),
        ]
        regs = [{"host": "h2", "state": "active", "queues": [
            {"root": "/data/lab/pa", "jobs": "jobs/a1.txt", "project": "pa", "pool": "a100"},
        ]}]
        moves = []

        def fake_fit(pcfg, it, cands):
            return {"head": "a1", "need": {"ngpu": 1, "est_min": 60}, "hosts": {
                h: {"ok": h == "h1", "nofit": False, "free_cards": 1 if h == "h1" else 0,
                    "free_vram": 40000 if h == "h1" else 0, "same_proj": False, "load": {"run": 0 if h == "h1" else 1, "wait": 0, "until": 0}}
                for h in cands
            }}

        with mock.patch.object(LS, "primary", return_value=True):
            P.tick(hosts, regs, self.sw, self.t, move_fn=lambda to, it, pid, rsn: moves.append((to, it["src"])), fit_fn=fake_fit)
        self.assertEqual(moves, [("h1", "h2")])

        # 冷却期（600 秒）内即使反过来 h2 空闲也不来回乒乓
        moves.clear()
        hosts2 = [
            make_host_entry("h1", gpus=1, busy_gpus=1,
                            waiting=[{"name": "a1", "project": "pa", "root": "/data/lab/pa", "queue": "jobs/a1.txt",
                                      "since": self.t + 60, "why": "显存不够"}], t=self.t + 120),
            make_host_entry("h2", gpus=1, busy_gpus=0, t=self.t + 120),
        ]
        regs2 = [{"host": "h1", "state": "active", "queues": [
            {"root": "/data/lab/pa", "jobs": "jobs/a1.txt", "project": "pa", "pool": "a100"},
        ]}]
        with mock.patch.object(LS, "primary", return_value=True):
            P.tick(hosts2, regs2, self.sw, self.t + 120, move_fn=lambda to, it, pid, rsn: moves.append((to, it["src"])), fit_fn=fake_fit)
        self.assertEqual(moves, [])

    def test_evacuation_on_drain_and_down_10min(self):
        # h1 处于 drain，h2 连续失联：先在 t0 记失联起点（不立刻撤离），满 10 分钟后自动撤离到 h3
        regs = [
            {"host": "h1", "state": "active", "queues": [{"root": "/data/lab/pa", "jobs": "jobs/a1.txt", "project": "pa", "pool": "a100"}]},
            {"host": "h2", "state": "active", "queues": [{"root": "/data/lab/pb", "jobs": "jobs/b1.txt", "project": "pb", "pool": "a100"}]},
        ]
        hosts = [
            make_host_entry("h1", overrides=[{"kind": "drain", "until": None}], t=self.t),
            make_host_entry("h2", worker_up=False, error="ssh timeout", t=self.t),
            make_host_entry("h3", gpus=2, busy_gpus=0, t=self.t),
        ]
        moves = []

        def fake_fit(pcfg, it, cands):
            return {"head": "x", "need": {"ngpu": 1, "est_min": 30},
                    "hosts": {h: {"ok": True, "nofit": False, "free_cards": 2, "free_vram": 80000, "same_proj": False, "load": {"run": 0, "wait": 0, "until": 0}} for h in cands}}

        with mock.patch.object(LS, "primary", return_value=True):
            P.tick(hosts, regs, self.sw, self.t, move_fn=lambda to, it, pid, rsn: moves.append((it["src"], to, rsn)), fit_fn=fake_fit)
        self.assertEqual(len(moves), 1)
        self.assertEqual(moves[0][:2], ("h1", "h3"))
        self.assertIn("drain", moves[0][2])

        # 过 601 秒后 h2 仍失联 → 撤离 h2 上的 pb 到 h3
        moves.clear()
        regs_after = [{"host": "h2", "state": "active", "queues": [{"root": "/data/lab/pb", "jobs": "jobs/b1.txt", "project": "pb", "pool": "a100"}]}]
        with mock.patch.object(LS, "primary", return_value=True):
            P.tick(hosts, regs_after, self.sw, self.t + P.POOL_DOWN_S + 1,
                   move_fn=lambda to, it, pid, rsn: moves.append((it["src"], to, rsn)), fit_fn=fake_fit)
        self.assertEqual(len(moves), 1)
        self.assertEqual(moves[0][:2], ("h2", "h3"))
        self.assertIn("失联", moves[0][2])

    def test_down_evacuation_resets_across_lan_offline(self):
        """Codex P1：首次失败后离网超过 10 分钟再回内网，不把离网时间算成主机失联；需回网后连续有效探测失联满 10 分钟才撤离。"""
        regs = [{"host": "h2", "state": "active", "queues": [{"root": "/data/lab/pb", "jobs": "jobs/b1.txt", "project": "pb", "pool": "a100"}]}]
        hosts = [
            make_host_entry("h2", worker_up=False, error="ssh timeout", t=self.t),
            make_host_entry("h3", gpus=2, busy_gpus=0, t=self.t),
        ]
        moves = []

        def fake_fit(pcfg, it, cands):
            return {"head": "x", "need": {"ngpu": 1, "est_min": 30},
                    "hosts": {h: {"ok": True, "nofit": False, "free_cards": 2, "free_vram": 80000, "same_proj": False, "load": {"run": 0, "wait": 0, "until": 0}} for h in cands}}

        with mock.patch.object(LS, "primary", return_value=True):
            # 1. t0 内网首次失败：不撤离
            P.tick(hosts, regs, self.sw, self.t, lan_ok=True, move_fn=lambda to, it, pid, rsn: moves.append(to), fit_fn=fake_fit)
            self.assertEqual(moves, [])
            # 2. t0 + 60 离网（lan_ok=False）：重置未判掉线的连续失联计数
            P.tick(hosts, regs, self.sw, self.t + 60, lan_ok=False, move_fn=lambda to, it, pid, rsn: moves.append(to), fit_fn=fake_fit)
            self.assertEqual(moves, [])
            # 3. t0 + 700（离网满 10 分钟后）回内网首次失败：应重新起算，绝不能立刻撤离
            P.tick(hosts, regs, self.sw, self.t + P.POOL_DOWN_S + 100, lan_ok=True, move_fn=lambda to, it, pid, rsn: moves.append(to), fit_fn=fake_fit)
            self.assertEqual(moves, [])
            # 4. 回网后持续失联满 10 分钟（t0 + 700 + 601）再次有效探测失败：此刻才撤离到 h3
            P.tick(hosts, regs, self.sw, self.t + P.POOL_DOWN_S * 2 + 101, lan_ok=True, move_fn=lambda to, it, pid, rsn: moves.append(to), fit_fn=fake_fit)
            self.assertEqual(moves, ["h3"])

    def test_dep_wait_elsewhere_and_nofit_alert(self):
        # 队首等依赖（#98）与 elsewhere 暂留待放不落机；全池 nofit 标记 nofit=True 并由 collect._lane 立即报 pool_wait:...:nofit
        heads = {
            "pool:a100|/data/lab/pa|jobs/dep.txt": {"pool": "pool:a100", "pool_id": "a100", "head": "d1", "n": 1,
                                                    "dep": ["wait", "等 prep 跑完"], "dep_end": self.t + 1800},
            "pool:a100|/data/lab/pa|jobs/ew.txt": {"pool": "pool:a100", "pool_id": "a100", "head": "e2", "n": 1,
                                                   "elsewhere": ["h2", "e1"]},
            "pool:a100|/data/lab/pa|jobs/big.txt": {"pool": "pool:a100", "pool_id": "a100", "head": "big1", "n": 1},
        }
        hosts = [make_host_entry("h1", gpus=1, busy_gpus=0, pool_heads=heads, t=self.t)]
        regs = [{"host": "pool:a100", "state": "pool", "queues": [
            {"root": "/data/lab/pa", "jobs": "jobs/dep.txt", "project": "pa"},
            {"root": "/data/lab/pa", "jobs": "jobs/ew.txt", "project": "pa"},
            {"root": "/data/lab/pa", "jobs": "jobs/big.txt", "project": "pa"},
        ]}]
        moves = []

        def nofit_all(pcfg, it, cands):
            return {"head": it["head"], "need": {"ngpu": 8, "est_min": 60},
                    "hosts": {h: {"ok": False, "nofit": True, "why": "要 8 张卡，只有 1 张"} for h in cands}}

        with mock.patch.object(LS, "primary", return_value=True):
            res = P.tick(hosts, regs, self.sw, self.t, move_fn=lambda *a: moves.append(a), fit_fn=nofit_all)
        self.assertEqual(moves, [])
        self.assertIn("等 prep 跑完", res["lists"][P.key("/data/lab/pa", "jobs/dep.txt", "a100")]["why"])
        self.assertIn("h2", res["lists"][P.key("/data/lab/pa", "jobs/ew.txt", "a100")]["why"])
        big = res["lists"][P.key("/data/lab/pa", "jobs/big.txt", "a100")]
        self.assertTrue(big["nofit"])
        self.assertIn("要 8 张卡", big["why"])

        # collect._lane 收到 nofit=True 立即产出 pool_wait:...:nofit 告警（不用等 POOL_TELL_S）
        qcfg = {"id": "big", "name": "车道 1", "host": "pool:a100", "type": "gpu_queue", "discover": False,
                "root": "/data/lab/pa", "jobs": "jobs/big.txt"}
        h_pool = {"id": "pool:a100", "label": "A100 共有池", "returned": None, "pool": True}
        cfg = {"id": "pa", "groups": [], "auto_groups": False, "alerts": {"log_silent_min": 0}, "hosts": [h_pool]}
        raw_by_host = {"pool:a100": {"t": self.t, "queues": {"big": {
            "jobs": [{"name": "big1", "est_min": 60.0}], "done": [], "failed": [], "current": [], "lock_alive": False,
        }}}}
        snap = {"hosts": [{"id": "pool:a100", "ok": True}], "lanes": [], "jobs": [], "alerts": [], "pool": res["lists"]}
        work = {"running": set(), "hcfg": {"pool:a100": h_pool}, "ratios": {}, "multi": set(), "wst": {}}
        C._lane(qcfg, cfg, snap, raw_by_host, work, self.t + 10)
        self.assertTrue(any("pool_wait:" in a["key"] and a["key"].endswith(":nofit") for a in snap["alerts"]), snap["alerts"])

    def test_heads_merge_prefers_readable_and_status_text(self):
        # #99 PR #93：某台读失败带 err，另一台读得到 → 合并取读得到的那份，不误丢也不误标 done
        k = "pool:a100|/data/lab/pa|jobs/q.txt"
        h1 = make_host_entry("h1", pool_heads={k: {"pool": "pool:a100", "pool_id": "a100", "head": None, "n": 0, "err": "清单读不到"}}, t=self.t + 5)
        h2 = make_host_entry("h2", pool_heads={k: {"pool": "pool:a100", "pool_id": "a100", "head": "j1", "n": 2}}, t=self.t)
        all_h = {str(h["id"]): h for h in CF.all_hosts()}
        merged = P._heads([h1, h2], "/data/lab/labmon", all_h)
        self.assertEqual(merged[("pool:a100", "/data/lab/pa|jobs/q.txt")]["head"], "j1")

        # status_text：管理员看全部待放，普通用户脱敏仅看本人项目
        pcfg = CF.resolve_pool("pool:a100")
        snap = {
            "hosts": [h1, h2],
            "pool": {"pools": [], "lists": {
                "/data/lab/pa|jobs/a.txt": {"pool": "a100", "project": "pa", "root": "/data/lab/pa", "jobs": "jobs/a.txt", "head": "a1", "since": self.t - 120, "why": "等空卡"},
                "/data/lab/pb|jobs/b.txt": {"pool": "a100", "project": "pb", "root": "/data/lab/pb", "jobs": "jobs/b.txt", "head": "b1", "since": self.t - 120, "why": "等空卡"},
            }},
            "sched": {"half_life_h": 24.0, "projects": [
                {"id": "pa", "person": "alice", "use": 5.0, "cards": 1.0},
                {"id": "pb", "person": "bob", "use": 8.0, "cards": 1.0},
            ]},
        }
        adm_txt = P.status_text(pcfg, snap, own=False, now=self.t)
        self.assertIn("pa /data/lab/pa/jobs/a.txt", adm_txt)
        self.assertIn("pb /data/lab/pb/jobs/b.txt", adm_txt)
        usr_txt = P.status_text(pcfg, snap, own=True, projects={"pa"}, now=self.t)
        self.assertIn("pa /data/lab/pa/jobs/a.txt", usr_txt)
        self.assertNotIn("pb", usr_txt)

    def test_picked_host_does_not_mark_next_list_nofit(self):
        """Codex P2：异构池大显存机 h1 本轮已落 1 条进入 picked 后，下一条仅评小显存机 h2 返回 nofit，绝不标全池 nofit=True。"""
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools="""
[pools.a100]
label = "异构池"
hosts = ["h1", "h2"]
members = ["alice", "bob"]
"""))
        k1 = "pool:a100|/data/lab/pa|jobs/big1.txt"
        k2 = "pool:a100|/data/lab/pb|jobs/big2.txt"
        heads = {
            k1: {"pool": "pool:a100", "pool_id": "a100", "head": "a1", "n": 1},
            k2: {"pool": "pool:a100", "pool_id": "a100", "head": "b1", "n": 1},
        }
        hosts = [
            make_host_entry("h1", gpus=1, busy_gpus=0, pool_heads=heads, t=self.t),
            make_host_entry("h2", gpus=1, busy_gpus=0, pool_heads=heads, t=self.t),
        ]
        regs = [{"host": "pool:a100", "state": "pool", "queues": [
            {"root": "/data/lab/pa", "jobs": "jobs/big1.txt", "project": "pa"},
            {"root": "/data/lab/pb", "jobs": "jobs/big2.txt", "project": "pb"},
        ]}]
        moves = []

        def fake_fit(pcfg, item, eval_hosts):
            # h1 放得下，h2 显存太小放不下
            res = {}
            for h in eval_hosts:
                if h == "h1":
                    res[h] = {"ok": True, "nofit": False, "load": {"running": 0, "queued": 0, "until": None}, "free_cards": 1, "free_vram": 80000}
                else:
                    res[h] = {"ok": False, "nofit": True, "why": "单卡显存不够（要 60 GiB）"}
            return {"head": "x", "need": {"ngpu": 1}, "dur": 60, "hosts": res}

        out = P.tick(hosts, regs, self.sw, self.t, lan_ok=True,
                     move_fn=lambda to, it, pid, rsn: moves.append((to, it["project"])),
                     fit_fn=fake_fit)
        # 两条清单里第一条落到 h1；第二条只评估了 h2 放不下，不得被标为全池 nofit=True
        self.assertEqual(len(moves), 1)
        self.assertEqual(moves[0][0], "h1")
        remain = list(out["lists"].values())
        self.assertEqual(len(remain), 1)
        self.assertFalse(remain[0]["nofit"], remain[0])
        self.assertIn("下一轮", remain[0]["why"])

    def test_fit_read_failure_falls_back_and_not_marked_done(self):
        """Codex P2：_default_fit 首台读失败返回非 0 时自动回退下一台健康机；全员读失败不标 done=True 且保留 wait_since。"""
        pcfg = CF.resolve_pool("pool:a100")
        item = {"root": "/data/lab/pa", "jobs": "jobs/q.txt", "project": "pa"}
        tried = []

        def fake_run_out(cmd, via, args, **kw):
            tried.append(via)
            if via == "h1":
                return (2, "读不到清单 /data/lab/pa/jobs/q.txt\n")
            return (0, '{"head": "j1", "need": {"ngpu": 1}, "dur": 30, "hosts": {"h2": {"ok": true}}}\n')

        with mock.patch.object(W, "run_out", side_effect=fake_run_out):
            got = P._default_fit(pcfg, item, ["h1", "h2"])
        self.assertEqual(tried, ["h1", "h2"])
        self.assertIsNotNone(got)
        self.assertEqual(got["head"], "j1")

        # 若所有候选机拟合均返回 None（读失败），tick 绝不误标 done=True，且保留 wait_since
        k = "pool:a100|/data/lab/pa|jobs/q.txt"
        heads = {k: {"pool": "pool:a100", "pool_id": "a100", "head": "j1", "n": 1}}
        hosts = [make_host_entry("h1", gpus=1, busy_gpus=0, pool_heads=heads, t=self.t)]
        regs = [{"host": "pool:a100", "state": "pool", "queues": [{"root": "/data/lab/pa", "jobs": "jobs/q.txt", "project": "pa"}]}]
        out = P.tick(hosts, regs, self.sw, self.t, lan_ok=True, move_fn=lambda *a: None, fit_fn=lambda *a: None)
        lk = P.key("/data/lab/pa", "jobs/q.txt", "a100")
        self.assertFalse(out["lists"][lk].get("done"))
        self.assertIn(lk, P.load_json(P.state_file(), {}).get("wait_since", {}))

    def test_cross_domain_same_path_lists_isolated(self):
        """Codex P2：两个不同 worker_home 的共有池存在同名 ROOT/JOBS 时，状态键带池 id，互不覆盖 lists/wait_since。"""
        (self.d / "hosts.toml").write_text("""
[[hosts]]
id = "h1"
ssh = "u@10.0.0.1"
worker_home = "/data/cluster_a/.labmon"

[[hosts]]
id = "h2"
ssh = "u@10.0.0.2"
worker_home = "/data/cluster_b/.labmon"

[pools.pa_pool]
label = "A 域池"
hosts = ["h1"]
members = ["alice"]

[pools.pb_pool]
label = "B 域池"
hosts = ["h2"]
members = ["bob"]
""")
        k1 = "pool:pa_pool|/projects/demo|jobs.txt"
        k2 = "pool:pb_pool|/projects/demo|jobs.txt"
        hosts = [
            make_host_entry("h1", gpus=1, busy_gpus=0, pool_heads={k1: {"pool": "pool:pa_pool", "pool_id": "pa_pool", "head": "j_a", "n": 1}}, t=self.t),
            make_host_entry("h2", gpus=1, busy_gpus=0, pool_heads={k2: {"pool": "pool:pb_pool", "pool_id": "pb_pool", "head": "j_b", "n": 1}}, t=self.t),
        ]
        regs = [
            {"host": "pool:pa_pool", "state": "pool", "queues": [{"root": "/projects/demo", "jobs": "jobs.txt", "project": "pa"}]},
            {"host": "pool:pb_pool", "state": "pool", "queues": [{"root": "/projects/demo", "jobs": "jobs.txt", "project": "pb"}]},
        ]
        out = P.tick(hosts, regs, self.sw, self.t, lan_ok=True, use_ssh=False)
        lk1 = P.key("/projects/demo", "jobs.txt", "pa_pool")
        lk2 = P.key("/projects/demo", "jobs.txt", "pb_pool")
        self.assertIn(lk1, out["lists"])
        self.assertIn(lk2, out["lists"])
        self.assertEqual(out["lists"][lk1]["pool"], "pa_pool")
        self.assertEqual(out["lists"][lk2]["pool"], "pb_pool")
        self.assertEqual(out["lists"][lk1]["head"], "j_a")
        self.assertEqual(out["lists"][lk2]["head"], "j_b")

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

    def test_host_view_deadline_single_host_nofit_and_via_fallback(self):
        """Codex 第四轮 P2：① _host_view 投影 deadline 与 lease_end；② 单健康机池 orig_nofit 退回待放；③ workerctl.run_out 对池入口 SSH 255 自动切下一台可达同域代办主机。"""
        # ① _host_view 传递 deadline、lease_end 与只读聚合显存 vram_used_mb / vram_total_mb
        h_dl = make_host_entry("h1", gpus=1, busy_gpus=0,
                               overrides=[{"kind": "deadline", "target": "renew", "until": self.t + 7200}], t=self.t)
        h_dl["lease_end"] = self.t + 86400
        out0 = P.tick([h_dl], [], self.sw, self.t, lan_ok=True, use_ssh=False)
        hv = next(h for h in out0["pools"][0]["hosts"] if h["id"] == "h1")
        self.assertTrue(hv["deadline"])
        self.assertEqual(hv["lease_end"], self.t + 86400)
        self.assertEqual(hv["vram_total_mb"], 40000)
        self.assertEqual(hv["vram_used_mb"], 200)
        hv_off = next(h for h in out0["pools"][0]["hosts"] if h["id"] == "h2")
        self.assertEqual(hv_off["vram_total_mb"], 0)
        self.assertEqual(hv_off["vram_used_mb"], 0)
        # #665：util 与页面 utilText 大字同口径，取近 10 分钟（m10），样本不够退回 1 小时、此刻
        h_dl["busy"] = [{"i": 0, "now": 95.0, "m10": 80.0, "h1": 20.0, "cov": 3600}]
        hv = next(h for h in P.tick([h_dl], [], self.sw, self.t, lan_ok=True, use_ssh=False)["pools"][0]["hosts"] if h["id"] == "h1")
        self.assertEqual(hv["util"], 80.0)
        h_dl["busy"] = [{"i": 0, "now": 95.0, "m10": None, "h1": 20.0, "cov": 3600}]
        hv = next(h for h in P.tick([h_dl], [], self.sw, self.t, lan_ok=True, use_ssh=False)["pools"][0]["hosts"] if h["id"] == "h1")
        self.assertEqual(hv["util"], 20.0)

        # ② 单健康机池原机已 nofit：退回待放以便下一轮标 nofit=True 并告警
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools="""
[pools.a100]
label = "单机池"
hosts = ["h1"]
members = ["alice"]
"""))
        h1 = make_host_entry("h1", gpus=1, busy_gpus=0,
                             waiting=[{"name": "big1", "project": "pa", "root": "/data/lab/pa", "queue": "jobs/big.txt",
                                       "since": self.t - 60, "why": "单卡显存放不下"}], t=self.t)
        regs = [{"host": "h1", "state": "active", "queues": [
            {"root": "/data/lab/pa", "jobs": "jobs/big.txt", "project": "pa", "pool": "a100"},
        ]}]
        moves = []
        fit_nofit = lambda pcfg, it, hs: {"head": "big1", "need": {"ngpu": 1}, "hosts": {h: {"ok": False, "nofit": True, "why": "显存放不下"} for h in hs}}
        P.tick([h1], regs, self.sw, self.t, lan_ok=True,
               move_fn=lambda to, it, pid, rsn: moves.append((to, it["src"])), fit_fn=fit_nofit)
        self.assertEqual(moves, [("pool:a100", "h1")])

        # ③ workerctl.run_out("add", "pool:a100", ...) 首台 h1 SSH 255 时自动回退到同域可达主机 h2
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools="""
[pools.a100]
label = "双机池"
hosts = ["h1", "h2"]
members = ["alice"]
"""))
        tried = []

        def fake_ssh(hc, cmd, *a, **k):
            tried.append(hc["id"])
            return (255, "ssh: connect failed") if hc["id"] == "h1" else (0, "已登记")

        with mock.patch.object(W, "ssh", side_effect=fake_ssh):
            rc, out = W.run_out("add", "pool:a100", ["/data/lab/pa", "jobs/q.txt"], project="pa")
        self.assertEqual(rc, 0, out)
        self.assertEqual(tried[:2], ["h1", "h2"])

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
        k = "pool:a100|/data/lab/pa|jobs/q.txt"
        st_h2 = make_host_entry("h2", gpus=1, busy_gpus=0,
                                share={"wait_cap_min": 180, "half_life_h": 24, "use": {}, "weight": {}},
                                pool_heads={k: {"pool": "pool:a100", "pool_id": "a100", "head": "j1", "n": 1}}, t=now)["status"]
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
                mock.patch.object(P, "_default_fit", return_value=None), \
                mock.patch.object(LS, "decide", return_value="primary"), \
                mock.patch.object(LS, "primary", return_value=True), \
                mock.patch.object(OV.L, "gather", side_effect=lambda items, fn, *a: ({"ok": True, "since": None}, {k: fn(v) for k, v in items.items()})):
            snap1 = OV.collect(use_ssh=True)
            self.assertIsNotNone(snap1)
            pool_reg = next((r for r in snap1["regs"] if r["host"] == "pool:a100"), None)
            self.assertIsNotNone(pool_reg, snap1["regs"])
            self.assertEqual(len(pool_reg["queues"]), 1)
            self.assertEqual(snap1["pool"]["pools"][0]["pending"], 1)
            # 第二轮：old_hosts 已知 h1 失败，直接选 h2 读 regs，不再补采
            calls.clear()
            snap2 = OV.collect(use_ssh=True)
            self.assertIsNotNone(snap2)
            self.assertEqual([c for c in calls if c[1]], [("h2", True)])

    def test_collect_reads_shared_regs_and_tick_leaves_them(self):
        """#581：看板代读把 hosts/<池>/shared 的登记归到池伪主机下并标 shared（_reg_cmd → _parse_regs → _regs），同轮 pool.tick 不搬它。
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
        heads = {"pool:a100|/data/lab/pa|jobs/s.txt": {"pool": "pool:a100", "pool_id": "a100", "head": "s1", "n": 3}}   # 就算哪台报了队首也不整条搬
        st = {h: make_host_entry(h, gpus=2, busy_gpus=0, share=sh, pool_heads=heads, t=now)["status"] for h in ("h1", "h2", "h3", "solo")}
        reg_part = (f"{OV.REG} pool:a100\n"
                    f"{OV.REG} pool:a100/shared s.json {int(now)}\n" + json.dumps({"root": "/data/lab/pa", "jobs": "jobs/s.txt", "project": "pa"}) + "\n"
                    f"{OV.REG} h9/other x.json {int(now)}\n" + json.dumps({"root": "/data/lab/px", "jobs": "jobs/x.txt", "project": "px"}) + "\n")
        moves = []

        def fake_fetch(h):
            raw = ("\n" + OV.SEP + "\n").join([json.dumps(st[h["id"]]), "", "", str(int(now)), "", "", "",
                                                  reg_part if h.get("regs") is not None else "", ""])
            return (raw, None)

        ok_fit = {"head": "s1", "need": {"ngpu": 1, "est_min": 60}, "hosts": {
            h: {"ok": True, "nofit": False, "free_cards": 2, "free_vram": 80000, "same_proj": False, "load": {"run": 0, "wait": 0, "until": 0}}
            for h in ("h1", "h2")}}
        with mock.patch.object(OV, "fetch", side_effect=fake_fetch), \
                mock.patch.object(P, "_default_fit", return_value=ok_fit), \
                mock.patch.object(P, "_default_move", side_effect=lambda *a: moves.append(a)), \
                mock.patch.object(LS, "decide", return_value="primary"), \
                mock.patch.object(LS, "primary", return_value=True), \
                mock.patch.object(OV.L, "gather", side_effect=lambda items, fn, *a: ({"ok": True, "since": None}, {k: fn(v) for k, v in items.items()})):
            snap = OV.collect(use_ssh=True)
        self.assertIsNotNone(snap)
        pool_reg = next(r for r in snap["regs"] if r["host"] == "pool:a100")
        self.assertEqual([(q["jobs"], q.get("shared")) for q in pool_reg["queues"]], [("jobs/s.txt", "a100")])
        self.assertNotIn("h9/other", {r["host"] for r in snap["regs"]})       # 别的子目录不当主机
        self.assertEqual(moves, [])

    def _mode_hosts(self, caps=("shq1", "shq1"), pools=("a100", "a100")):
        return {h: {"id": h, "worker_up": True, "status": {"t": 1, "caps": [c] if c else [], "shared_pools": [p] if p else []}}
                for h, c, p in zip(("h1", "h2"), caps, pools)}

    def test_mode_step_gates_cools_and_tells(self):
        """#581 PR3：整条 / 共享对账。池内读到状态的主机都报了 shq1、shared_pools 里有这个池才切；只在持主租约、内网（can_act）时调 pool-mode，
        调过没对上的隔 POOL_MODE_COOL_S 再调；切动了告诉这几条清单的项目会话；返回这一轮刚搬过的清单（tick 这一轮不按整条动它们）。"""
        pcfg = {"host_id": "pool:a100", "label": "双机池", "shared": True, "active_hosts": ["h1", "h2"]}
        whole = [{"host": "pool:a100", "queues": [{"root": "/data/lab/pa", "jobs": "jobs/s.txt", "project": "pa"}]}]
        calls = []

        def fn(pc, want):
            calls.append(want)
            return {"ok": True, "moved": [{"project": "pa", "root": "/data/lab/pa", "jobs": "jobs/s.txt"}], "skipped": []}
        mode_at = {}
        m, on = P._mode_step("a100", pcfg, whole, self._mode_hosts(caps=("shq1", None)), 1000.0, can_act=True, mode_at=mode_at, mode_fn=fn)
        self.assertEqual((calls, on, m["now"]), ([], set(), "whole"))                # h2 的 worker 还没升级：不切，留在整条调度
        self.assertIn("h2 的 worker 还没升级", m["why"])
        m, on = P._mode_step("a100", pcfg, whole, self._mode_hosts(pools=("a100", None)), 1000.0, can_act=True, mode_at=mode_at, mode_fn=fn)
        self.assertIn("h2 不消费这个池的共享清单", m["why"])
        m, on = P._mode_step("a100", pcfg, whole, self._mode_hosts(), 1000.0, can_act=False, mode_at=mode_at, mode_fn=fn)
        self.assertEqual((calls, on), ([], set()))                                   # 备用节点：不调
        self.assertIn("备用节点", m["why"])
        with mock.patch.object(P, "tell") as tl:
            m, on = P._mode_step("a100", pcfg, whole, self._mode_hosts(), 1000.0, can_act=True, mode_at=mode_at, mode_fn=fn)
        self.assertEqual((calls, on, m["now"], m["lists"]), (["shared"], {P.path_key(P.list_path("/data/lab/pa", "jobs/s.txt"))}, "shared", 1))
        (proj, cat, msg), _ = tl.call_args
        self.assertEqual((proj, cat), ("pa", "pool"))
        self.assertIn("after=", msg)
        P._mode_step("a100", pcfg, whole, self._mode_hosts(), 1000.0 + P.POOL_MODE_COOL_S - 1, can_act=True, mode_at=mode_at, mode_fn=fn)
        self.assertEqual(calls, ["shared"])                                          # 冷却内不再调
        # 关掉开关：共享登记搬回整条（期望变了立即调）
        shared = [{"host": "pool:a100", "queues": [dict(whole[0]["queues"][0], shared="a100")]}]
        with mock.patch.object(P, "tell"):
            m, on = P._mode_step("a100", dict(pcfg, shared=False), shared, self._mode_hosts(), 1001.0, can_act=True, mode_at=mode_at, mode_fn=fn)
        self.assertEqual((calls[-1], on), ("whole", {P.path_key(P.list_path("/data/lab/pa", "jobs/s.txt"))}))
        # 跳过的清单只写归类后的原因，不写原因原文（带别人的清单路径与系统报错；池卡对池成员可见）；旧 worker 没给 kind 的写“其它原因”
        sk = [{"jobs": "jobs/s.txt", "kind": "state", "why": "状态目录的 current 读不了：[Errno 13] Permission denied: '/data/lab/bob/private/state/current'"},
              {"jobs": "jobs/t.txt", "kind": "host", "why": "主机 h3 worker 还没升级（状态里没有 shq1）"},
              {"jobs": "jobs/u.txt", "why": "登记读不了：/data/lab/bob/x.json"}]
        with mock.patch.object(P, "log") as lg:
            m, _ = P._mode_step("a100", pcfg, whole, self._mode_hosts(), 5000.0, can_act=True, mode_at={}, mode_fn=lambda pc, w: {"moved": [], "skipped": sk})
        self.assertEqual(m["why"], "3 条清单这次先不搬：清单的状态目录读不了；有主机还不能按共享规矩收尾（worker 没升级，或读不到这条共享清单）；其它原因")
        self.assertNotIn("/data/lab", m["why"])
        logged = "\n".join(c.args[0] for c in lg.call_args_list)                    # 原因原文只进服务日志（管理员看），排查用
        self.assertIn("Permission denied: '/data/lab/bob/private/state/current'", logged)
        self.assertIn("登记读不了：/data/lab/bob/x.json", logged)

        def boom(pc, w):
            raise OSError("[Errno 5] Input/output error: '/data/lab/bob/private/q.txt'")
        with mock.patch.object(P, "log") as lg:
            m, _ = P._mode_step("a100", pcfg, whole, self._mode_hosts(), 9000.0, can_act=True, mode_at={}, mode_fn=boom)
        self.assertEqual(m["why"], "切换出错，稍后再试")
        self.assertIn("Input/output error: '/data/lab/bob/private/q.txt'", lg.call_args.args[0])
        self.assertEqual(P.mode_text({"now": "shared", "claims": {"h1": 2}, "backlog": 3}, shared=True),
                         "共享队列（池内各台逐行认领）；认领中 h1 2 行；积压 3 行")
        self.assertEqual(P.mode_text({"now": "whole"}, shared=True), "整条调度，正切到共享队列")
        self.assertEqual(P.mode_text({"now": "shared", "claims": {"h1": 2}, "aid": {"n": 1, "rows": 1}, "backlog": 3}, shared=True),   # 与页面 poolModeText 同一说法
                         "共享队列（池内各台逐行认领）；认领中 h1 2 行；借来的卡 1 台认领 1 行；积压 3 行")

    def test_collect_shared_mode_reconciles_and_skips_whole_tick(self):
        """#581 PR3：走真实上游 overview.collect → pool.tick：开了 shared 的池对账调 pool-mode，刚转成共享的清单同轮不再按整条落机；
        snap.pool.pools[].mode 带认领数与积压（各台 todo 列的同一份积压只算一次，冻结的不算）。"""
        from labmon import overview as OV
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools="""
[pools.a100]
label = "双机池"
hosts = ["h1", "h2"]
members = ["alice"]
shared = true
"""))
        import time
        now = time.time()
        sh = {"wait_cap_min": 180, "half_life_h": 24, "use": {}, "weight": {}}
        st = {h: make_host_entry(h, gpus=2, busy_gpus=0, share=sh, t=now)["status"] for h in ("h1", "h2", "h3", "solo")}
        sl = {"root": "/data/lab/pa", "jobs": "jobs/s.txt", "project": "pa", "pool": "a100", "par": 2}
        for h in ("h1", "h2"):
            st[h].update(caps=["shq1"], shared_pools=["a100"],
                         shared_lists=[dict(sl, fc=h == "h1", next=int(now))],
                         todo=[{"project": "pa", "root": "/data/lab/pa", "queue": "jobs/s.txt", "jobs": ["s1", "s2", "s3", "s4"], "shared": "a100",
                                **({"frozen": ["s4"]} if h == "h2" else {})}])
        st["h1"]["running"] = [{"name": "s1", "project": "pa", "root": "/data/lab/pa", "queue": "jobs/s.txt", "gpus": ["GPU-h1-0"], "t0": now - 60, "attempt": 1}]
        reg_part = (f"{OV.REG} pool:a100 w.json {int(now)}\n" + json.dumps({"root": "/data/lab/pa", "jobs": "jobs/w.txt", "project": "pa"}) + "\n")

        def fake_fetch(h):
            raw = ("\n" + OV.SEP + "\n").join([json.dumps(st[h["id"]]), "", "", str(int(now)), "", "", "",
                                                  reg_part if h.get("regs") is not None else "", ""])
            return (raw, None)
        modes, moves = [], []
        with mock.patch.object(OV, "fetch", side_effect=fake_fetch), \
                mock.patch.object(P, "_default_mode", side_effect=lambda pc, w: modes.append(w) or {
                    "moved": [{"root": "/data/lab/pa", "jobs": "jobs/w.txt", "project": "pa"}], "skipped": []}), \
                mock.patch.object(P, "_default_fit", side_effect=AssertionError("这一轮刚转成共享的清单不再按整条落机")), \
                mock.patch.object(P, "_default_move", side_effect=lambda *a: moves.append(a)), \
                mock.patch.object(LS, "decide", return_value="primary"), \
                mock.patch.object(LS, "primary", return_value=True), \
                mock.patch.object(OV.L, "gather", side_effect=lambda items, fn, *a: ({"ok": True, "since": None}, {k: fn(v) for k, v in items.items()})):
            snap = OV.collect(use_ssh=True)
        self.assertEqual((modes, moves), (["shared"], []))
        pm = snap["pool"]["pools"][0]
        self.assertTrue(pm["shared"])
        self.assertEqual((pm["mode"]["want"], pm["mode"]["now"], pm["mode"]["claims"], pm["mode"]["backlog"]), ("shared", "shared", {"h1": 1}, 2))
        self.assertIn("调度方式：", P.status_text(CF.pools()["a100"], snap))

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
shared = true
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
                    mock.patch.object(P, "_default_mode", return_value={"moved": [], "skipped": []}), \
                    mock.patch.object(P, "_default_fit", side_effect=AssertionError("共享清单不整条落机")), \
                    mock.patch.object(P, "_default_move", side_effect=AssertionError("不搬")), \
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
        self.assertEqual((pm["mode"]["claims"], pm["mode"]["aid"], pm["mode"]["backlog"]), ({}, {"n": 1, "rows": 1}, 2))
        self.assertIn("借来的卡 1 台认领 1 行", P.mode_text(pm["mode"], shared=True))
        st["fb"]["caps"] = ["shq1"]                                                    # 旧版 worker：不下发借用来源
        self.assertIsNone(claims(collect())["fb"])
        st["fb"]["caps"] = ["shq1", "shq2"]
        save_json(state_dir() / "borrow.json", {"fb": {"warned": [], "returning": round(now)}})
        self.assertIsNone(claims(collect())["fb"])                                     # 进入归还阶段：不再领
        lost.add("fb")
        collect()
        self.assertTrue(load_json(P.state_file(), {})["down_state"]["fb"].get("fails"))   # 借来的主机也跟踪失联（满门槛时它认领的行冻结）

    def test_shared_mode_schedules_unconverted_whole_lists(self):
        """#581 PR3 生命周期：开了 shared 的池，pool-mode 这轮没能转换的整条登记（某台没升级、主机出池或失联、状态目录读不了）照整条的规矩调度：
        落在已出池主机上的照原规则撤离并落到池内健康主机，池入口里先不搬的照样落机，不会因为切了模式就没人放、卡住（以前共享模式下整段跳过，
        持清单的主机 worker 停了又是旧版状态时清单一直滞留）；这一轮刚转成共享的那条（读到的登记还是搬之前的）这一轮不再按整条动。"""
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools="""
[pools.a100]
label = "双机池"
hosts = ["h1", "h3"]
members = ["alice"]
shared = true
"""))
        t = 1_700_000_000.0
        hosts = [make_host_entry(h, gpus=1, busy_gpus=0, t=t) for h in ("h1", "h2", "h3")]
        for e in hosts[0], hosts[2]:                       # 池内两台都已升级、消费这个池：对账走得到 pool-mode
            e["status"].update(caps=[P.SHARED_CAP], shared_pools=["a100"])
        regs = [
            {"host": "h2", "state": "active", "queues": [{"root": "/data/lab/pa", "jobs": "jobs/q2.txt", "project": "pa", "pool": "a100"}]},
            {"host": "pool:a100", "state": "active", "queues": [{"root": "/data/lab/pa", "jobs": "jobs/q3.txt", "project": "pa"},
                                                                {"root": "/data/lab/pa", "jobs": "jobs/q4.txt", "project": "pa"}]},
        ]
        hm = {("pool:a100", P.key("/data/lab/pa", j)): {"head": "a1", "n": 2} for j in ("jobs/q3.txt", "jobs/q4.txt")}

        def run(rg):
            moved, modes = [], []
            with mock.patch.object(LS, "primary", return_value=True), mock.patch.object(P, "_heads", return_value=hm):
                P.tick(hosts, rg, {}, t, lan_ok=True,
                       mode_fn=lambda pc, w: modes.append(w) or {"moved": [{"root": "/data/lab/pa", "jobs": "jobs/q4.txt", "project": "pa"}],
                                                                 "skipped": [{"kind": "host", "why": "h2 没升级"}]},
                       move_fn=lambda to, it, pid, rsn: moved.append((to, it["src"], it["jobs"], rsn)),
                       fit_fn=lambda pcfg, item, hs, **kw: {"head": "a1", "hosts": {h: {"ok": True} for h in hs}})
            self.assertEqual(modes, ["shared"])
            return {m[2]: m for m in moved}
        got = run(regs[:1])
        self.assertEqual(list(got), ["jobs/q2.txt"])
        self.assertEqual(got["jobs/q2.txt"][1], "h2")
        self.assertIn(got["jobs/q2.txt"][0], ("h1", "h3"))                            # 出池主机上的照原规则撤到池内
        self.assertIn("已移出算力池", got["jobs/q2.txt"][3])
        P.state_file().unlink()
        got = run(regs[1:])
        self.assertEqual(list(got), ["jobs/q3.txt"])                                  # 池入口里先不搬的照样落机；q4 这一轮刚转成共享，不再按整条落机
        self.assertEqual((got["jobs/q3.txt"][1], got["jobs/q3.txt"][0] in ("h1", "h3")), ("pool:a100", True))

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

    def test_steal_probe_limit_cooldown_vram_shortcut_and_idle_bypass(self):
        """#554：全池忙时已落机普通窃取候选按显存余量短路、单轮上限与探测冷却防 SSH fit 风暴；
        新空卡出现立即绕过冷却及时窃取；pending / back / orig_nofit 始终零延迟立即评估。"""
        # 构造 6 条已落机到 h2 且等满 POOL_WAIT_S（700s）的普通排队清单
        lists_n = 6
        waiting_h2 = [
            {"name": f"j{i}", "project": f"p{i}", "root": f"/data/lab/p{i}", "queue": f"jobs/j{i}.txt",
             "since": self.t - 700 - i * 10, "why": "显存不够"}
            for i in range(lists_n)
        ]
        regs_h2 = [{"host": "h2", "state": "active", "queues": [
            {"root": f"/data/lab/p{i}", "jobs": f"jobs/j{i}.txt", "project": f"p{i}", "pool": "a100"}
            for i in range(lists_n)
        ]}]

        # A. 全池无空卡且其他健康主机每张卡剩余显存均 < POOL_ROOM_VRAM_MB：显存受限清单直接 0 次 do_fit 短路
        h1_full_vram = make_host_entry("h1", gpus=2, busy_gpus=2, t=self.t)
        for g in h1_full_vram["status"]["info"]["gpus"]:
            g["total"], g["used"], g["free"] = 40000.0, 39500.0, 500.0
        h2_full_vram = make_host_entry("h2", gpus=2, busy_gpus=2, waiting=waiting_h2, t=self.t)
        for g in h2_full_vram["status"]["info"]["gpus"]:
            g["total"], g["used"], g["free"] = 40000.0, 39500.0, 500.0
        fit_calls = []

        def busy_fit(pcfg, it, cands):
            fit_calls.append(it["jobs"])
            return {"head": it["head"] or "j", "need": {"ngpu": 1, "est_min": 60}, "hosts": {
                h: {"ok": False, "nofit": False, "free_cards": 0, "free_vram": 500, "same_proj": False,
                    "load": {"running": 2, "queued": 1, "until": self.t + 3600}}
                for h in cands
            }}

        with mock.patch.object(LS, "primary", return_value=True):
            P.tick([h1_full_vram, h2_full_vram], regs_h2, self.sw, self.t, move_fn=lambda *a: None, fit_fn=busy_fit)
        self.assertEqual(fit_calls, [])

        # A2. 纯 CPU 清单（gpus=0 或等待「等独占整机的任务」）在全池满显存时不被显存短路，可正常探测并搬到有 CPU 空位的 h1（Codex P2）
        h2_cpu_wait = make_host_entry(
            "h2", gpus=2, busy_gpus=2, t=self.t,
            waiting=[
                {"name": "c0", "project": "pc", "root": "/data/lab/pc", "queue": "jobs/cpu0.txt",
                 "since": self.t - 700, "gpus": 0, "why": "等独占整机的任务"},
                {"name": "c1", "project": "pc", "root": "/data/lab/pc", "queue": "jobs/cpu1.txt",
                 "since": self.t - 700, "why": "等独占整机的任务"},
            ],
        )
        for g in h2_cpu_wait["status"]["info"]["gpus"]:
            g["total"], g["used"], g["free"] = 40000.0, 39500.0, 500.0
        regs_cpu = [{"host": "h2", "state": "active", "queues": [
            {"root": "/data/lab/pc", "jobs": "jobs/cpu0.txt", "project": "pc", "pool": "a100"},
            {"root": "/data/lab/pc", "jobs": "jobs/cpu1.txt", "project": "pc", "pool": "a100"},
        ]}]
        cpu_calls = []

        def cpu_fit(pcfg, it, cands):
            cpu_calls.append(it["jobs"])
            return {"head": it["head"], "need": {"ngpu": 0, "est_min": 30}, "hosts": {
                h: {"ok": False, "nofit": False, "free_cards": 0, "free_vram": 500, "same_proj": False,
                    "load": {"running": 2, "queued": 0, "until": self.t + 1800}}
                for h in cands
            }}

        with mock.patch.object(LS, "primary", return_value=True):
            P.tick([h1_full_vram, h2_cpu_wait], regs_cpu, self.sw, self.t, move_fn=lambda *a: None, fit_fn=cpu_fit)
        self.assertEqual(set(cpu_calls), {"jobs/cpu0.txt", "jobs/cpu1.txt"})

        # B. 全池无空卡但其他健康主机仍有显存余量（20000 MiB）：每轮最多探测 POOL_STEAL_PROBE_MAX 条，失败后进 180s 冷却
        h1_busy = make_host_entry("h1", gpus=2, busy_gpus=2, t=self.t)
        h2_busy = make_host_entry("h2", gpus=2, busy_gpus=2, waiting=waiting_h2, t=self.t)
        probed_all = []
        for step in range(4):
            fit_calls.clear()
            now = self.t + step * 30
            with mock.patch.object(LS, "primary", return_value=True):
                P.tick([h1_busy, h2_busy], regs_h2, self.sw, now, move_fn=lambda *a: None, fit_fn=busy_fit)
            if step < 3:
                self.assertEqual(len(fit_calls), P.POOL_STEAL_PROBE_MAX, f"step={step} calls={fit_calls}")
                probed_all.extend(fit_calls)
            else:
                # 6 条均已入 180s 冷却：第 4 轮（t+90）0 次 SSH fit
                self.assertEqual(fit_calls, [])
        self.assertEqual(len(set(probed_all)), lists_n)

        # C. 仍在 180s 冷却期内（t+100），h1 突然空出 1 张卡 → 立即绕过冷却并免受单轮限额，及时窃取搬到 h1
        fit_calls.clear()
        moves = []
        h1_idle = make_host_entry("h1", gpus=2, busy_gpus=1, t=self.t + 100)
        h2_busy2 = make_host_entry("h2", gpus=2, busy_gpus=2, waiting=waiting_h2, t=self.t + 100)

        def idle_fit(pcfg, it, cands):
            fit_calls.append(it["jobs"])
            return {"head": it["head"] or "j", "need": {"ngpu": 1, "est_min": 60}, "hosts": {
                h: {"ok": h == "h1", "nofit": False, "free_cards": 1 if h == "h1" else 0,
                    "free_vram": 39800 if h == "h1" else 20000, "same_proj": False,
                    "load": {"running": 1 if h == "h1" else 2, "queued": 0, "until": self.t + 1800}}
                for h in cands
            }}

        with mock.patch.object(LS, "primary", return_value=True):
            P.tick([h1_idle, h2_busy2], regs_h2, self.sw, self.t + 100,
                   move_fn=lambda to, it, pid, rsn: moves.append((to, it["jobs"])), fit_fn=idle_fit)
        self.assertEqual(len(moves), 1)
        self.assertEqual(moves[0][0], "h1")

        # D. 冷却到期后（t + 60 + POOL_PROBE_COOL_S + 10）全池仍忙但有余量：恢复按上限探测
        fit_calls.clear()
        t_after = self.t + 60 + P.POOL_PROBE_COOL_S + 10
        with mock.patch.object(LS, "primary", return_value=True):
            P.tick([h1_busy, h2_busy], regs_h2, self.sw, t_after, move_fn=lambda *a: None, fit_fn=busy_fit)
        self.assertEqual(len(fit_calls), P.POOL_STEAL_PROBE_MAX)

        # E. pending 新清单、back 撤离、orig_nofit 在全池满卡且无显存余量时仍零延迟立即评估
        fit_calls.clear()
        moves.clear()
        h1_full2 = make_host_entry(
            "h1", gpus=2, busy_gpus=2, t=t_after + 10,
            pool_heads={"pool:a100|/data/lab/pn|jobs/new.txt": {"head": "n1", "n": 1}},
        )
        for g in h1_full2["status"]["info"]["gpus"]:
            g["total"], g["used"], g["free"] = 40000.0, 39500.0, 500.0
        h2_nofit = make_host_entry(
            "h2", gpus=2, busy_gpus=2, t=t_after + 10,
            waiting=[{"name": "nf1", "project": "pnf", "root": "/data/lab/pnf", "queue": "jobs/nf.txt",
                      "since": t_after, "why": "显存放不下"}],
        )
        for g in h2_nofit["status"]["info"]["gpus"]:
            g["total"], g["used"], g["free"] = 40000.0, 39500.0, 500.0
        regs_mixed = [
            {"host": "pool:a100", "state": "pool", "queues": [
                {"root": "/data/lab/pn", "jobs": "jobs/new.txt", "project": "pn"},
            ]},
            {"host": "h2", "state": "active", "queues": [
                {"root": "/data/lab/pnf", "jobs": "jobs/nf.txt", "project": "pnf", "pool": "a100"},
            ]},
        ]
        with mock.patch.object(LS, "primary", return_value=True):
            P.tick([h1_full2, h2_nofit], regs_mixed, self.sw, t_after + 10,
                   move_fn=lambda to, it, pid, rsn: moves.append((to, it["jobs"])), fit_fn=busy_fit)
        self.assertIn("jobs/new.txt", fit_calls)
        self.assertIn("jobs/nf.txt", fit_calls)

    def test_steal_probe_rotates_all_same_project_candidates_without_starvation(self):
        """#554 Codex P2：8 条同项目已落机清单在 60s 采集间隔、每轮限探 2 条、冷却 180s 下，
        按上次探测时刻轮转，第 4 轮（t+180，前 2 条冷却到期）仍优先探测尚未评估的第 7、8 条，绝不饿死尾部。"""
        n_lists = 8
        waiting_h2 = [
            {"name": f"s{i}", "project": "pa", "root": "/data/lab/pa", "queue": f"jobs/s{i}.txt",
             "since": self.t - 1000 + i * 10, "why": "显存不够"}
            for i in range(n_lists)
        ]
        regs_h2 = [{"host": "h2", "state": "active", "queues": [
            {"root": "/data/lab/pa", "jobs": f"jobs/s{i}.txt", "project": "pa", "pool": "a100"}
            for i in range(n_lists)
        ]}]
        h1_busy = make_host_entry("h1", gpus=2, busy_gpus=2, t=self.t)
        h2_busy = make_host_entry("h2", gpus=2, busy_gpus=2, waiting=waiting_h2, t=self.t)

        probed_rounds: list[list[str]] = []

        def busy_fit(pcfg, it, cands):
            probed_rounds[-1].append(it["jobs"])
            return {"head": it["head"] or "s", "need": {"ngpu": 1, "est_min": 60}, "hosts": {
                h: {"ok": False, "nofit": False, "free_cards": 0, "free_vram": 20000, "same_proj": False,
                    "load": {"running": 2, "queued": 1, "until": self.t + 3600}}
                for h in cands
            }}

        # 按 60s 采集间隔连续跑 4 轮（t, t+60, t+120, t+180）：第 4 轮时 s0/s1 冷却已满 180s，但必须先轮到从未探测的 s6/s7
        for step in range(4):
            probed_rounds.append([])
            now = self.t + step * 60
            with mock.patch.object(LS, "primary", return_value=True):
                P.tick([h1_busy, h2_busy], regs_h2, self.sw, now, move_fn=lambda *a: None, fit_fn=busy_fit)
            self.assertEqual(len(probed_rounds[-1]), P.POOL_STEAL_PROBE_MAX, f"step={step} rounds={probed_rounds}")

        self.assertEqual(probed_rounds[0], ["jobs/s0.txt", "jobs/s1.txt"])
        self.assertEqual(probed_rounds[1], ["jobs/s2.txt", "jobs/s3.txt"])
        self.assertEqual(probed_rounds[2], ["jobs/s4.txt", "jobs/s5.txt"])
        self.assertEqual(probed_rounds[3], ["jobs/s6.txt", "jobs/s7.txt"])
        # 第 5 轮（t+240）：全员都探过一遍，轮回最久未探的 s0/s1
        probed_rounds.append([])
        with mock.patch.object(LS, "primary", return_value=True):
            P.tick([h1_busy, h2_busy], regs_h2, self.sw, self.t + 240, move_fn=lambda *a: None, fit_fn=busy_fit)
        self.assertEqual(probed_rounds[4], ["jobs/s0.txt", "jobs/s1.txt"])

    def test_steal_backoff_when_moved_head_not_started(self):
        """#592：搬过去队首还没起（仍在那台排着、被挡），冷却翻倍（20、40 分钟…），不在 10 分钟后立刻又搬去别处；
        队首换了（起过行）照常 10 分钟冷却；那台放不下（nofit）的照旧重新选台。"""
        lst = {"root": "/data/lab/pa", "jobs": "jobs/a1.txt", "project": "pa", "pool": "a100"}

        def on(host, head, since, why="让位：他项任务已等 31 分钟"):
            return [make_host_entry(h, gpus=1, busy_gpus=0 if h != host else 1, t=self.t,
                                    waiting=[{"name": head, "project": "pa", "root": "/data/lab/pa", "queue": "jobs/a1.txt",
                                              "since": since, "why": why}] if h == host else None) for h in ("h1", "h2", "h3")], \
                [{"host": host, "state": "active", "queues": [dict(lst)]}]

        def fit(pcfg, it, cands):
            return {"head": it["head"], "need": {"ngpu": 1, "est_min": 60}, "hosts": {
                h: {"ok": h != it["src"], "nofit": False, "free_cards": 1, "free_vram": 40000, "same_proj": False,
                    "load": {"running": 0, "queued": 0, "until": 0}} for h in cands}}

        moves = []

        def tick(at, host, head, **kw):
            hosts, regs = on(host, head, self.t - 3600, **kw)
            with mock.patch.object(LS, "primary", return_value=True):
                P.tick(hosts, regs, self.sw, at, move_fn=lambda to, it, pid, rsn: moves.append((it["src"], to)), fit_fn=fit)
            return moves.pop() if moves else None

        self.assertEqual(tick(self.t, "h2", "a1"), ("h2", "h1"))                    # 第一次搬：h2 → h1
        self.assertIsNone(tick(self.t + 11 * 60, "h1", "a1"))                        # a1 在 h1 上没起：20 分钟内不再搬（旧代码 10 分钟后就搬）
        self.assertEqual(tick(self.t + 21 * 60, "h1", "a1"), ("h1", "h2"))           # 满 20 分钟再搬；接连第 2 次
        self.assertIsNone(tick(self.t + 21 * 60 + 39 * 60, "h2", "a1"))              # 又没起：40 分钟内不搬
        self.assertEqual(tick(self.t + 21 * 60 + 41 * 60, "h2", "a1"), ("h2", "h1"))
        st = json.loads(P.state_file().read_text())
        self.assertEqual({k: v for k, v in st["moved_at"]["a100|/data/lab/pa|jobs/a1.txt"].items() if k != "t"},
                         {"host": "h1", "head": "a1", "n": 3})
        self.assertEqual(tick(self.t + 62 * 60 + 11 * 60, "h1", "a2"), ("h1", "h2"))  # 起过行（队首换成 a2）：照常 10 分钟冷却
        self.assertEqual(tick(self.t + 73 * 60 + 11 * 60, "h2", "a2", why="放不下：要 2 张 GPU"), ("h2", "h1"))  # 这台放不下：重新选台，不翻倍

    def test_steal_skips_target_with_barrier_real_fit(self):
        """#592 多主机：目标机 h2 的 worker（真 tick）上有等满 wait_cap 的屏障，空着的卡是给它腾的；池问的 fit 与真放行同一个 admit，
        不把 h1 上排着的清单搬过去（旧代码按资源判“立刻可放行”就搬，h2 那台让位，下一轮又搬走）。"""
        import contextlib
        import io
        from fixtures import Hosts
        hs = Hosts(self.d / "w")
        m = hs.m
        try:
            w2 = hs.worker("h2")
            qr, qbig, ql = hs.queues({"r": ["r1|sleep 30   # vram=30 est_min=30"], "big": ["big1|true   # gpus=2 vram=30 est_min=60"],
                                      "L": ["s1|true   # vram=10 est_min=120"]})
            qr["project"], qbig["project"], ql["project"] = "pa", "pb", "pa"
            os.environ["LABMON_GPUS"] = "GPU-aaa:40000:40000,GPU-bbb:40000:40000"
            try:
                w2.tick([qr], True)
                w2.wsince = {qbig["key"]: ("big1", hs.now() - 31 * 60, False)}
                w2.tick([qr, qbig], False)
            finally:
                os.environ.pop("LABMON_GPUS", None)
            now = hs.now()
            hs.register("h1", "L", "pa")
            hs.status("h1", info={"gpus": [{"i": 0, "uuid": "GPU-h1", "total": 40000.0, "free": 1000.0}], "mem": {}, "disk": [], "started": now - 3600},
                      room={"ram": 50.0, "margin": 8.0, "gpus": {"GPU-h1": 1000.0}, "cpu": 6.0, "cpu_cap": 8},
                      running=[{"kind": "queue", "name": "o1", "project": "pc", "gpus": ["GPU-h1"], "pid": 1, "t0": now - 600, "root": "/o", "queue": "jobs/o.txt"}],
                      waiting=[{"kind": "queue", "name": "s1", "project": "pa", "root": str(self.d / "w" / "L"), "queue": "jobs/q.txt",
                                "since": now - 20 * 60, "why": "没有可用显存够 10 GiB 的卡", "pos": {"n": 1}}])

            def entry(h):
                st = json.loads((hs.home / "hosts" / h / "status.json").read_text())
                return {"id": h, "label": h, "error": None, "status_error": None, "status": st, "worker_up": True, "lease_end": None}
            st2 = entry("h2")["status"]
            self.assertTrue(next(w for w in st2["waiting"] if w["name"] == "big1")["pos"]["barrier"])
            fits = []

            def real_fit(pcfg, it, cands):            # 同 _default_fit：在一台上跑 worker fit --list --json，只是不经 ssh
                out = io.StringIO()
                with contextlib.redirect_stdout(out):
                    m.fit_list(m.Paths(cands[0]), it["root"], it["jobs"], it["project"], list(cands), True)
                fits.append(json.loads(out.getvalue().strip().splitlines()[-1]))
                return fits[-1]
            regs = [{"host": "h1", "state": "active", "queues": [{"root": str(self.d / "w" / "L"), "jobs": "jobs/q.txt", "project": "pa", "pool": "a100"}]}]
            moves = []
            with mock.patch.object(LS, "primary", return_value=True):
                P.tick([entry("h1"), entry("h2")], regs, self.sw, now, move_fn=lambda to, it, pid, rsn: moves.append((to, rsn)), fit_fn=real_fit)
            self.assertEqual(moves, [])
            self.assertEqual(len(fits), 1)
            self.assertFalse(fits[0]["hosts"]["h2"]["ok"])
            self.assertIn("等了 30 分钟以上的不再被越过", fits[0]["hosts"]["h2"]["why"])
        finally:
            hs.close()


class PoolInfraTest(Base):
    def test_locate_and_worker_rm(self):
        """池待放与带 pool 标记的登记可被 pool.locate 定位（含命名池）；普通主机登记不被误认。"""
        snap = {"regs": [
            {"host": "pool", "state": "pool", "queues": [{"root": "/r/x", "jobs": "jobs/x.txt", "project": "p"}]},
            {"host": "pool:a100", "state": "pool", "queues": [{"root": "/r/m", "jobs": "jobs/m.txt", "project": "p"}]},
            {"host": "here", "state": "active", "queues": [
                {"root": "/r/y", "jobs": "jobs/y.txt", "project": "p", "pool": "pool"},
                {"root": "/r/n", "jobs": "jobs/n.txt", "project": "p", "pool": "a100"},
                {"root": "/r/z", "jobs": "jobs/z.txt", "project": "p"},
            ]},
        ]}
        self.assertEqual(P.locate("/r/x/", "jobs/x.txt", snap), "pool")
        self.assertEqual(P.locate("/r/y", "jobs/y.txt", snap), "here")
        self.assertEqual(P.locate("/r/m", "jobs/m.txt", snap, pid="a100"), "pool:a100")
        self.assertEqual(P.locate("/r/n", "jobs/n.txt", snap, pid="a100"), "here")
        self.assertEqual(P.locate("/r/z", "jobs/z.txt", snap), "pool")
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
        # 编辑改开放模式、通配成员、移出 h2（提示下一轮自动撤离）
        res2 = CF.save_pool("a100", label="A100 开放池", hosts=["h1"], members=["alice", "*"],
                            exclusive=False, create=False, by="boss")
        self.assertTrue(res2["changed"])
        self.assertFalse(res2["pool"]["exclusive"])
        self.assertEqual(res2["pool"]["members"], ["*"])
        self.assertEqual(res2["pool"]["hosts"], ["h1"])
        self.assertIn("h2", res2["msg"])
        self.assertIn("自动撤离", res2["msg"])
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
            (dict(pid="p2", hosts=["ind1"], create=True), "独立主机"),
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

    def test_remove_pool_guards_active_and_pending_lists(self):
        """有待放或已落机池清单时默认阻止删除并提示条数，force=True 可强制删除；编辑移出主机后下一轮自动撤离。"""
        CF.save_pool("a100", label="A100 池", hosts=["h1", "h2"], members=["alice"], create=True, by="boss")
        snap = {
            "pool": {"lists": {
                "a100|/data/lab/pa|jobs/q1.txt": {
                    "pool": "a100", "root": "/data/lab/pa", "jobs": "jobs/q1.txt", "done": False,
                },
            }},
            "regs": [
                {"host": "pool:a100", "state": "pool", "queues": [
                    {"root": "/data/lab/pa", "jobs": "jobs/q1.txt", "project": "pa"},
                ]},
                {"host": "h2", "state": "active", "queues": [
                    {"root": "/data/lab/pa", "jobs": "jobs/q2.txt", "project": "pa", "pool": "a100"},
                ]},
            ],
        }
        with self.assertRaises(CF.ConfigError) as e:
            CF.remove_pool("a100", force=False, by="boss", snap=snap)
        self.assertIn("1 条待放清单", str(e.exception))
        self.assertIn("1 条已落机清单", str(e.exception))

        # 编辑态移出 h2 后，pool.tick 自动撤离 h2 上已落机的本池清单
        CF.save_pool("a100", label="A100 池", hosts=["h1"], members=["alice"], create=False, by="boss")
        t = 1_700_000_000.0
        h1 = make_host_entry("h1", gpus=1, busy_gpus=0, t=t)
        h2 = make_host_entry("h2", gpus=1, busy_gpus=0,
                             waiting=[{"name": "j2", "project": "pa", "root": "/data/lab/pa", "queue": "jobs/q2.txt", "since": t - 60}], t=t)
        moved = []
        fit_ok = lambda pcfg, it, hs: {"head": "j2", "need": {"ngpu": 1}, "hosts": {h: {"ok": True, "free_cards": 1, "free_vram": 40000, "load": {}} for h in hs}}
        with mock.patch.object(LS, "primary", return_value=True):
            P.tick([h1, h2], snap["regs"], {}, t, lan_ok=True,
                   move_fn=lambda to, it, pid, rsn: moved.append((to, it["src"], rsn)), fit_fn=fit_ok)
        self.assertTrue(any(src == "h2" and to == "h1" and "移出算力池" in rsn for to, src, rsn in moved), moved)

        # force=True 强制删除成功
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
        self.assertIn("独立主机", by_id["ind1"]["why"])
        self.assertFalse(by_id["local1"]["eligible"])
        self.assertFalse(by_id["ret1"]["eligible"])
        self.assertFalse(by_id["swp1"]["eligible"])
        self.assertNotIn("fsrv1", by_id)
        # #330：未接入 [[hosts]] 的 [[fleet.servers]] 应出现在 fleet_servers 列表
        fs_by_id = {f["id"]: f for f in data["fleet_servers"]}
        self.assertIn("fsrv1", fs_by_id)
        self.assertEqual(fs_by_id["fsrv1"]["holder"], "AA")
        self.assertEqual(fs_by_id["fsrv1"]["pool"], "P")
        self.assertEqual(fs_by_id["fsrv1"]["state"], "member_auto")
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
        self.assertEqual(fs_map["fsrv1"]["state"], "member_auto")
        self.assertIn("仅本人调度", fs_map["fsrv1"]["status"])
        self.assertEqual(fs_map["fsrv_optout"]["state"], "monitor_only")
        self.assertIn("仅监控", fs_map["fsrv_optout"]["why"])
        self.assertEqual(fs_map["fsrv_borrow"]["state"], "borrowed")
        self.assertIn("借用中，不可入池", fs_map["fsrv_borrow"]["why"])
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
            self.assertFalse(CF.pools()["a100"]["shared"])
            # 共享队列开关（#581）：只认布尔值，开了写 shared = true，关掉删掉这一行；不带这个键的编辑保持原样
            st, out = call(lan_base, "POST", "/api/pools/save", admin_tok,
                           {"id": "a100", "label": "A100 池", "hosts": ["h1", "h2"], "members": ["alice"], "shared": "yes"})
            self.assertEqual(st, 400, out)
            st, out = call(lan_base, "POST", "/api/pools/save", admin_tok,
                           {"id": "a100", "label": "A100 池", "hosts": ["h1", "h2"], "members": ["alice"], "shared": True})
            self.assertEqual(st, 200, out)
            self.assertTrue(CF.pools()["a100"]["shared"])
            self.assertIn("shared = true", (self.d / "hosts.toml").read_text())
            st, out = call(lan_base, "POST", "/api/pools/save", admin_tok,
                           {"id": "a100", "label": "A100 池", "hosts": ["h1", "h2"], "members": ["alice"]})
            self.assertTrue(CF.pools()["a100"]["shared"])
            st, out = call(lan_base, "POST", "/api/pools/save", admin_tok,
                           {"id": "a100", "label": "A100 池", "hosts": ["h1", "h2"], "members": ["alice"], "shared": False})
            self.assertFalse(CF.pools()["a100"]["shared"])
            self.assertNotIn("shared =", (self.d / "hosts.toml").read_text())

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
        """Codex P2-1：池仍有待放或已落机清单时，拒绝编辑切换到另一 worker_home 共享域；清单清空后才允许切换。"""
        CF.save_pool("a100", label="A100 池", hosts=["h1"], members=["alice"], create=True, by="boss")
        before = (self.d / "hosts.toml").read_text()
        snap_pend = {
            "pool": {"lists": {"a100|/data/lab/pa|jobs/q1.txt": {"pool": "a100", "root": "/data/lab/pa", "jobs": "jobs/q1.txt", "done": False}}},
            "regs": [{"host": "pool:a100", "state": "pool", "home": "/data/lab/labmon", "queues": [{"root": "/data/lab/pa", "jobs": "jobs/q1.txt", "project": "pa"}]}],
        }
        snap_placed = {
            "pool": {"lists": {}},
            "regs": [{"host": "h1", "state": "active", "home": "/data/lab/labmon", "queues": [{"root": "/data/lab/pa", "jobs": "jobs/q2.txt", "project": "pa", "pool": "a100"}]}],
        }
        for label, sn in (("待放", snap_pend), ("已落机", snap_placed)):
            with self.assertRaises(CF.ConfigError, msg=label) as e:
                CF.save_pool("a100", label="A100 池", hosts=["h3"], members=["alice"], create=False, by="boss", snap=sn)
            self.assertIn("共享域", str(e.exception))
            self.assertEqual((self.d / "hosts.toml").read_text(), before)
        # 清单清空后允许切换到新共享域
        res = CF.save_pool("a100", label="A100 池", hosts=["h3"], members=["alice"], create=False, by="boss",
                           snap={"regs": [], "pool": {"lists": {}}})
        self.assertTrue(res["changed"])
        self.assertEqual(res["pool"]["worker_home"], "/data/other/labmon")

    def test_pool_activity_excludes_done_pending_regs(self):
        """Codex 第 2 轮 P2：pool.lists 已确认 done=True 的待放登记（regs 文件本身无 empty/sleeping 字段）不计入待放数，不阻断删池或切域。"""
        CF.save_pool("a100", label="A100 池", hosts=["h1"], members=["alice"], create=True, by="boss")
        snap_done = {
            "pool": {"lists": {
                "a100|/data/lab/pa|jobs/done.txt": {
                    "pool": "a100", "root": "/data/lab/pa", "jobs": "jobs/done.txt", "done": True, "sleeping": False,
                },
            }},
            "regs": [
                {"host": "pool:a100", "state": "pool", "home": "/data/lab/labmon", "queues": [
                    {"root": "/data/lab/pa", "jobs": "jobs/done.txt", "project": "pa"},
                ]},
            ],
        }
        self.assertEqual(P.pool_activity("a100", snap=snap_done), {"pending": 0, "placed": 0})
        # 允许无阻碍切共享域与非强制删除
        res = CF.save_pool("a100", label="A100 池", hosts=["h3"], members=["alice"], create=False, by="boss", snap=snap_done)
        self.assertEqual(res["pool"]["worker_home"], "/data/other/labmon")
        # 尚未被 worker 读到的新登记（不在 pool.lists 中）仍保守计入待放
        snap_unread = {
            "pool": {"lists": snap_done["pool"]["lists"]},
            "regs": [
                {"host": "pool:a100", "state": "pool", "home": "/data/other/labmon", "queues": [
                    {"root": "/data/lab/pa", "jobs": "jobs/done.txt", "project": "pa"},
                    {"root": "/data/other/pa", "jobs": "jobs/new.txt", "project": "pa"},
                ]},
            ],
        }
        self.assertEqual(P.pool_activity("a100", snap=snap_unread), {"pending": 1, "placed": 0})
        # done-only 快照允许非强制删除
        msg = CF.remove_pool("a100", force=False, by="boss", snap=snap_done)
        self.assertIn("已删除", msg)

    def test_worker_rm_deleted_named_pool_pending_list(self):
        """Codex P2-2：强制删除命名池后，仍可经 worker rm pool:<id> 按快照 home 精准撤回待放清单（含普通用户撤自己项目），而未知池名仍报错。"""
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
                    {"root": "/data/other/pa", "jobs": "jobs/q1.txt", "project": "pa"},
                ]},
            ],
        }
        save_json(state_dir() / "snapshot.json", snap)
        msg = CF.remove_pool("a100", force=True, by="boss", snap=snap)
        self.assertIn("labmon worker rm pool:a100", msg)
        self.assertNotIn("a100", CF.pools())

        # ① CLI / api.worker 撤回已删命名池的待放清单：必须携带 /data/other/labmon 并通过 h3 执行，而不是误连 h1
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

        # ③ 普通用户经 HTTP API 撤回已删命名池里自己项目的待放清单：按 need_reg 核准放行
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


class PoolLeasePreferenceTest(Base):
    """算力池落机租期软偏好（#272）：
    - 档 1（ok）与档 2（busy）：两台同类机中优先选剩余租期够跑完队首（lease_end - MARGIN_S >= t + dur）的那台；
    - 两台均短于 dur（均撞租期）时仍照常落机，绝不硬挡、不饿死；
    - 无估时（dur=None）时退回原排序逻辑。"""

    def setUp(self):
        super().setUp()
        self.t = 1_700_000_000.0
        pools_toml = """
[pools.a100]
label = "A100 池"
hosts = ["h1", "h2"]
members = ["alice"]
"""
        (self.d / "hosts.toml").write_text(SHARED_HOSTS.format(pools=pools_toml))

    def _run_tick(self, h1_lease: float | None, h2_lease: float | None, fit_res: dict) -> list[tuple[str, dict, str, str]]:
        h1 = make_host_entry("h1", t=self.t, pool_heads={
            "pool:a100|/r/p1|jobs/q1.txt": {"pool": "pool:a100", "pool_id": "a100", "head": "j1", "n": 2},
        })
        h2 = make_host_entry("h2", t=self.t)
        h1["lease_end"] = h1_lease
        h2["lease_end"] = h2_lease
        regs = [{"host": "pool:a100", "queues": [{"root": "/r/p1", "jobs": "jobs/q1.txt", "project": "p1"}]}]
        moves: list[tuple[str, dict, str, str]] = []
        with mock.patch.object(P, "LS") as mls:
            mls.primary.return_value = True
            P.tick([h1, h2], regs, {"owner": {"p1": "alice"}}, self.t,
                   move_fn=lambda to, it, pid, rsn: moves.append((to, it, pid, rsn)),
                   fit_fn=lambda pcfg, it, hs: fit_res)
        return moves

    def test_ok_prefers_host_with_enough_lease(self):
        # 队首估时 180 分钟（3h），需要剩余租期 >= 3h + 1h(MARGIN_S) = 4h
        # h1 仅剩 2h（撞租期），h2 剩 10h（充裕），尽管 h1 id 靠前且更空，仍优先选 h2
        fit_res = {
            "head": "j1", "need": {"ngpu": 1}, "dur": 180,
            "hosts": {
                "h1": {"ok": True, "load": {"running": 0, "queued": 0, "until": 0}, "free_cards": 2, "free_vram": 80000},
                "h2": {"ok": True, "load": {"running": 1, "queued": 0, "until": self.t + 600}, "free_cards": 1, "free_vram": 40000},
            },
        }
        moves = self._run_tick(self.t + 2 * 3600, self.t + 10 * 3600, fit_res)
        self.assertEqual(len(moves), 1)
        self.assertEqual(moves[0][0], "h2")

        # 无租期限制（lease_end=None）的主机视作够跑完，优先于撞租期主机
        moves_none = self._run_tick(self.t + 2 * 3600, None, fit_res)
        self.assertEqual(len(moves_none), 1)
        self.assertEqual(moves_none[0][0], "h2")

    def test_busy_prefers_host_with_enough_lease(self):
        # 全池忙（档 2）：h1 更快空出但撞租期（剩 2h < 4h），h2 稍晚空出但租期充裕（剩 12h），优先选 h2
        fit_res = {
            "head": "j1", "need": {"ngpu": 1}, "dur": 180,
            "hosts": {
                "h1": {"ok": False, "nofit": False, "load": {"running": 1, "queued": 0, "until": self.t + 300}, "free_cards": 0},
                "h2": {"ok": False, "nofit": False, "load": {"running": 1, "queued": 0, "until": self.t + 900}, "free_cards": 0},
            },
        }
        moves = self._run_tick(self.t + 2 * 3600, self.t + 12 * 3600, fit_res)
        self.assertEqual(len(moves), 1)
        self.assertEqual(moves[0][0], "h2")

    def test_all_short_lease_still_places_without_blocking(self):
        # 两台均短于 dur + MARGIN_S（都只剩 2h < 4h）：绝不硬挡、照常按原排序落到 h1
        fit_res = {
            "head": "j1", "need": {"ngpu": 1}, "dur": 180,
            "hosts": {
                "h1": {"ok": True, "load": {"running": 0, "queued": 0, "until": 0}, "free_cards": 2, "free_vram": 80000},
                "h2": {"ok": True, "load": {"running": 1, "queued": 0, "until": self.t + 600}, "free_cards": 1, "free_vram": 40000},
            },
        }
        moves = self._run_tick(self.t + 2 * 3600, self.t + 2 * 3600, fit_res)
        self.assertEqual(len(moves), 1)
        self.assertEqual(moves[0][0], "h1")

        # 档 2 两台均撞租期同样照常落到预计最快空出的 h1
        fit_busy = {
            "head": "j1", "need": {"ngpu": 1}, "dur": 180,
            "hosts": {
                "h1": {"ok": False, "nofit": False, "load": {"running": 1, "queued": 0, "until": self.t + 300}, "free_cards": 0},
                "h2": {"ok": False, "nofit": False, "load": {"running": 1, "queued": 0, "until": self.t + 900}, "free_cards": 0},
            },
        }
        moves_b = self._run_tick(self.t + 2 * 3600, self.t + 2 * 3600, fit_busy)
        self.assertEqual(len(moves_b), 1)
        self.assertEqual(moves_b[0][0], "h1")

    def test_no_dur_falls_back_to_original_order(self):
        # 无估时（dur=None）：不触发租期软偏好，按原拥挤度选 h1
        fit_res = {
            "head": "j1", "need": {"ngpu": 1}, "dur": None,
            "hosts": {
                "h1": {"ok": True, "load": {"running": 0, "queued": 0, "until": 0}, "free_cards": 2, "free_vram": 80000},
                "h2": {"ok": True, "load": {"running": 1, "queued": 0, "until": self.t + 600}, "free_cards": 1, "free_vram": 40000},
            },
        }
        moves = self._run_tick(self.t + 2 * 3600, self.t + 10 * 3600, fit_res)
        self.assertEqual(len(moves), 1)
        self.assertEqual(moves[0][0], "h1")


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

    def test_tick_weighted_fair_pick_and_to_worker_sched_json(self):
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
        # 2. pool.tick 挑机：alice 已用 3.0（权重 2 → 1.5）< bob 已用 2.0（权重 1 → 2.0），仅 1 台健康机 h1，应优先落 alice 的清单 pa
        hosts = [{
            "id": "h1", "label": "主机 1", "worker_up": True, "error": None,
            "status": {
                "t": t,
                "info": {"gpus": [{"i": 0, "uuid": "g0"}, {"i": 1, "uuid": "g1"}]},
                "running": [], "external": [], "gpu_procs": [], "waiting": [], "overrides": [],
                "share": {"use": {"pa": 3.0, "pb": 2.0}, "weight": {}, "run": []},
                "pool_t": t,
                "pool_heads": {
                    "pool:a100|/data/pa|q.txt": {"pool": "pool:a100", "head": "ja", "n": 1},
                    "pool:a100|/data/pb|q.txt": {"pool": "pool:a100", "head": "jb", "n": 1},
                },
            },
        }]
        regs = [{"host": "pool:a100", "queues": [
            {"root": "/data/pa", "jobs": "q.txt", "project": "pa"},
            {"root": "/data/pb", "jobs": "q.txt", "project": "pb"},
        ]}]
        moves = []
        fit_ok = lambda pcfg, item, eval_h: {"head": item["head"], "need": {"ngpu": 1}, "dur": 60,
                                             "hosts": {"h1": {"ok": True, "load": {"running": 0, "queued": 0, "until": 0}, "free_cards": 2, "free_vram": 80000}}}
        with mock.patch.object(P.LS, "primary", return_value=True), \
                mock.patch.object(P, "_proj_member", return_value=True):
            res = P.tick(hosts, regs, sw, t, lan_ok=True, use_ssh=True,
                         move_fn=lambda to, it, pid, rsn: moves.append((to, it["project"])), fit_fn=fit_ok)
        self.assertEqual(moves, [("h1", "pa")])
        self.assertEqual(res["pools"][0]["member_weights"], {"alice": 2})
        self.assertEqual([(r["user"], r["weight"]) for r in res["pools"][0]["shares"]], [("alice", 2), ("bob", 1)])
        # 3. 恢复均分后，_to_worker 不再下发 person_weight，同场景下 bob(2.0) 优先于 alice(3.0)
        CF.save_pool("a100", label="A100 池", hosts=["h1"], members=["alice", "bob"],
                     member_weights={}, create=False, by="boss")
        _, put2 = O._to_worker([], t, sw)
        self.assertNotIn("person_weight", put2(h1_cfg)["sched.json"])
        moves2 = []
        with mock.patch.object(P.LS, "primary", return_value=True), \
                mock.patch.object(P, "_proj_member", return_value=True):
            P.tick(hosts, regs, sw, t, lan_ok=True, use_ssh=True,
                   move_fn=lambda to, it, pid, rsn: moves2.append((to, it["project"])), fit_fn=fit_ok)
        self.assertEqual(moves2, [("h1", "pb")])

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

    def test_busy_rank_respects_fair_key_multigpu_paused_and_fallback(self):
        """#544：全池忙选台 _eff_busy_load + _rank_busy 复用 fair_key 忽略低优排队、尊重在跑与多卡需求、跳过暂停清单并兼容无 plan 回退。"""
        t = 1_700_000_000.0
        pol = {"own": {"proj-a": "alice", "proj-b": "bob"}, "w": {}, "pw": {"alice": 2.0, "bob": 1.0}}
        use = {"proj-a": 4.0, "proj-b": 4.0}
        tot = P.person_use(pol, use)
        # node-2：1 个在跑任务 30 分钟结束，后面排 3 个低权 bob 任务直到 10h
        st_n2 = {
            "todo": [{"project": "proj-b", "root": "/r", "queue": "qb.txt", "jobs": ["b1", "b2", "b3"], "held": None}],
            "waiting": [{"project": "proj-b", "root": "/r", "queue": "qb.txt", "name": "b2", "since": t - 600}],
            "plan": {"lanes": [{"project": "proj-b", "root": "/r", "queue": "qb.txt", "jobs": [
                {"name": "b1", "t0": t - 60, "t1": t + 1800, "run": True},
                {"name": "b2", "t0": t + 1800, "t1": t + 18000},
                {"name": "b3", "t0": t + 18000, "t1": t + 36000},
            ]}]},
        }
        # node-4：1 个在跑任务 3h 结束，后面排 1 个高权 alice 任务直到 5h
        st_n4 = {
            "todo": [{"project": "proj-a", "root": "/r", "queue": "qa.txt", "jobs": ["a1", "a2"], "held": None}],
            "waiting": [{"project": "proj-a", "root": "/r", "queue": "qa.txt", "name": "a2", "since": t - 600}],
            "plan": {"lanes": [{"project": "proj-a", "root": "/r", "queue": "qa.txt", "jobs": [
                {"name": "a1", "t0": t - 60, "t1": t + 10800, "run": True},
                {"name": "a2", "t0": t + 10800, "t1": t + 18000},
            ]}]},
        }
        # 1) 高权 alice：node-2 有效可接 t+1800（仅计在跑 b1），node-4 有效可接 t+18000（计 a1+a2）
        eu2_a, aq2_a = P._eff_busy_load(st_n2, "proj-a", t, set(), pol, use, tot)
        eu4_a, aq4_a = P._eff_busy_load(st_n4, "proj-a", t, set(), pol, use, tot)
        self.assertEqual((eu2_a, aq2_a), (t + 1800, 1))
        self.assertEqual((eu4_a, aq4_a), (t + 18000, 2))
        info2 = {"load": {"running": 1, "queued": 2, "until": t + 36000}, "free_cards": 0}
        info4 = {"load": {"running": 1, "queued": 1, "until": t + 18000}, "free_cards": 0}
        self.assertLess(
            P._rank_busy("node-2", info2, t=t, eff_until=eu2_a, eff_ahead=aq2_a),
            P._rank_busy("node-4", info4, t=t, eff_until=eu4_a, eff_ahead=aq4_a),
        )
        # 2) 低权 bob：在 node-2 要排在已有 bob（since 更早）后面，有效可接 t+36000 > node-4 的 t+18000
        eu2_b, aq2_b = P._eff_busy_load(st_n2, "proj-b", t, set(), pol, use, tot)
        eu4_b, aq4_b = P._eff_busy_load(st_n4, "proj-b", t, set(), pol, use, tot)
        self.assertEqual((eu2_b, aq2_b), (t + 36000, 3))
        self.assertEqual((eu4_b, aq4_b), (t + 18000, 2))
        self.assertLess(
            P._rank_busy("node-4", info4, t=t, eff_until=eu4_b, eff_ahead=aq4_b),
            P._rank_busy("node-2", info2, t=t, eff_until=eu2_b, eff_ahead=aq2_b),
        )
        # 3) 暂停清单的未开跑任务不拉长 eff_until
        st_paused = {
            "todo": [{"project": "proj-a", "root": "/r", "queue": "qa.txt", "jobs": ["a1", "a2"], "held": "paused"}],
            "plan": st_n4["plan"],
        }
        self.assertEqual(P._eff_busy_load(st_paused, "proj-a", t, set(), pol, use, tot), (t + 10800, 1))
        # 4) 多卡任务（ngpu=2, free_cards=0）按实际 GPU 释放时刻计
        st_2gpu = {"plan": {"lanes": [{"project": "proj-b", "root": "/r", "queue": "q.txt", "jobs": [
            {"name": "r1", "t1": t + 600, "run": True, "gpus": [0]},
            {"name": "r2", "t1": t + 3600, "run": True, "gpus": [1]},
        ]}]}}
        self.assertEqual(P._eff_busy_load(st_2gpu, "proj-a", t, set(), pol, use, tot, need_ngpu=1, free_cards=0)[0], t + 600)
        self.assertEqual(P._eff_busy_load(st_2gpu, "proj-a", t, set(), pol, use, tot, need_ngpu=2, free_cards=0)[0], t + 3600)
        # 5) 混跑纯 CPU 短任务（gpus=[]）+ GPU 长任务：缺 GPU 卡时纯 CPU 短任务不算释放 GPU；
        #    纯 CPU 待落机项（need_ngpu=0）或不缺 GPU 卡（free_cards >= need_ngpu，如被内存/CPU 阻塞）时，
        #    保守返回 (None, None) 回退整机 load.until，避免被 1 分钟小任务误导落到大内存长任务所在机
        st_mix = {"plan": {"lanes": [
            {"project": "proj-b", "root": "/r", "queue": "qc.txt", "jobs": [
                {"name": "cpu_short", "t1": t + 60, "run": True, "gpus": []},
                {"name": "cpu_q", "t1": t + 50000, "gpus": []},
            ]},
            {"project": "proj-b", "root": "/r", "queue": "qg.txt", "jobs": [
                {"name": "gpu_long", "t1": t + 36000, "run": True, "gpus": [0]},
            ]},
        ]}}
        self.assertEqual(P._eff_busy_load(st_mix, "proj-a", t, set(), pol, use, tot, need_ngpu=1, free_cards=0), (t + 36000, 1))
        self.assertEqual(P._eff_busy_load(st_mix, "proj-a", t, set(), pol, use, tot, need_ngpu=0, free_cards=0), (None, None))
        self.assertEqual(P._eff_busy_load(st_mix, "proj-a", t, set(), pol, use, tot, need_ngpu=1, free_cards=1), (None, None))
        # 验证非缺卡大内存阻塞场景下 _rank_busy 比较：A（1m 小任务 + 10h 大内存任务）回退 until=10h，B（1h 任务）回退 until=1h → 选 B
        eu_a, aq_a = P._eff_busy_load(st_mix, "proj-a", t, set(), pol, use, tot, need_ngpu=0, free_cards=1)
        eu_b, aq_b = P._eff_busy_load({"plan": {"lanes": [{"project": "proj-b", "root": "/r", "queue": "qb.txt",
                                                           "jobs": [{"name": "big_1h", "t1": t + 3600, "run": True, "gpus": []}]}]}},
                                      "proj-a", t, set(), pol, use, tot, need_ngpu=0, free_cards=1)
        info_a = {"load": {"running": 2, "queued": 0, "until": t + 36000}, "free_cards": 1}
        info_b = {"load": {"running": 1, "queued": 0, "until": t + 3600}, "free_cards": 1}
        self.assertLess(
            P._rank_busy("node-b", info_b, t=t, eff_until=eu_b, eff_ahead=aq_b),
            P._rank_busy("node-a", info_a, t=t, eff_until=eu_a, eff_ahead=aq_a),
        )
        # 6) 同卡并发多条任务：卡 0 上跑两项（t+600 与 t+7200），卡 1 上跑一项（t+3600）
        #    要 1 张卡最早等卡 1（t+3600），绝不是卡 0 的短任务（t+600）；要 2 张卡需等卡 0 两条都完（t+7200）
        st_coloc = {"plan": {"lanes": [
            {"project": "proj-b", "root": "/r", "queue": "q1.txt", "jobs": [
                {"name": "c0_short", "t1": t + 600, "run": True, "gpus": [0]},
                {"name": "c0_long", "t1": t + 7200, "run": True, "gpus": [0]},
            ]},
            {"project": "proj-b", "root": "/r", "queue": "q2.txt", "jobs": [
                {"name": "c1_mid", "t1": t + 3600, "run": True, "gpus": [1]},
            ]},
        ]}}
        self.assertEqual(P._eff_busy_load(st_coloc, "proj-a", t, set(), pol, use, tot, need_ngpu=1, free_cards=0)[0], t + 3600)
        self.assertEqual(P._eff_busy_load(st_coloc, "proj-a", t, set(), pol, use, tot, need_ngpu=2, free_cards=0)[0], t + 7200)
        # 7) 单个多卡在跑任务（gpus=[0, 1]）结束时一次性释放 2 张卡
        st_multi_job = {"plan": {"lanes": [{"project": "proj-b", "root": "/r", "queue": "qm.txt", "jobs": [
            {"name": "m2", "t1": t + 1800, "run": True, "gpus": [0, 1]},
        ]}]}}
        self.assertEqual(P._eff_busy_load(st_multi_job, "proj-a", t, set(), pol, use, tot, need_ngpu=2, free_cards=0)[0], t + 1800)
        # 8) 卡 0 上有一项未知 t1 的在跑任务时，不得把卡 0 判成提前释放
        st_unk = {"plan": {"lanes": [{"project": "proj-b", "root": "/r", "queue": "qu.txt", "jobs": [
            {"name": "u1", "t1": t + 600, "run": True, "gpus": [0]},
            {"name": "u2", "t1": None, "run": True, "gpus": [0]},
            {"name": "u3", "t1": t + 3600, "run": True, "gpus": [1]},
        ]}]}}
        self.assertEqual(P._eff_busy_load(st_unk, "proj-a", t, set(), pol, use, tot, need_ngpu=1, free_cards=0)[0], t + 3600)
        self.assertEqual(P._eff_busy_load(st_unk, "proj-a", t, set(), pol, use, tot, need_ngpu=2, free_cards=0), (None, None))
        # 9) 无 plan 时返回 (None, None)，_rank_busy 自动回退整机 load.until
        self.assertEqual(P._eff_busy_load({}, "proj-a", t, set(), pol, use, tot), (None, None))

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

    def test_probe_at_records_picked_host_idle_no_cooldown_bypass(self):
        """#569：目标机 h2 本轮刚落入新清单进入 picked 后，后续窃取候选写入 probe_at[lk]['idle'] 必须包含 h2 的空卡数，
        防止下一轮前一条尚未开跑时 idle_by_host['h2'] > prev_idle.get('h2', 0) 误触发 idle_improved=True 绕过 180s 冷却。"""
        wh = str(self.d / "home")
        (self.d / "hosts.toml").write_text(
            '[pools.p1]\nhosts = ["h1", "h2", "h3"]\nexclusive = true\n'
            + "".join(f'[[hosts]]\nid = "{hid}"\nssh = "root@192.0.2.{20+i}"\nworker_home = "{wh}"\n'
                      for i, hid in enumerate(("h1", "h2", "h3")))
        )
        pm = {
            "p1": {
                "id": "p1", "host_id": "pool:p1", "label": "P1", "worker_home": wh,
                "hosts": ["h1", "h2", "h3"], "active_hosts": ["h1", "h2", "h3"],
                "members": ["*"], "exclusive": True, "member_weights": {},
            },
        }
        t0 = 1_700_000_000.0

        def mk_hosts(*, h3_free=False):
            return [
                {
                    "id": "h1", "label": "h1", "worker_up": True,
                    "status": {
                        "t": t0,
                        "info": {"gpus": [{"i": 0, "uuid": "G1", "total": 46000.0, "used": 20000.0}]},
                        "running": [{"name": "r1", "root": "/r", "queue": "busy1.txt", "gpus": ["G1"]}],
                        "waiting": [{"name": "s0", "root": "/r", "queue": "steal.txt", "since": t0 - 1200, "why": "显存不够"}],
                        "pool_heads": {"pool:p1|/r|new.txt": {"head": "n0", "n": 1}},
                    },
                },
                {
                    "id": "h2", "label": "h2", "worker_up": True,
                    "status": {
                        "t": t0,
                        "info": {"gpus": [{"i": 0, "uuid": "G2", "total": 46000.0, "used": 0.0}]},
                        "running": [], "waiting": [],
                    },
                },
                {
                    "id": "h3", "label": "h3", "worker_up": True,
                    "status": {
                        "t": t0,
                        "info": {"gpus": [{"i": 0, "uuid": "G3", "total": 46000.0, "used": 0.0 if h3_free else 20000.0}]},
                        "running": [] if h3_free else [{"name": "r3", "root": "/r", "queue": "busy3.txt", "gpus": ["G3"]}],
                        "waiting": [],
                    },
                },
            ]

        regs_r1 = [
            {"host": "pool:p1", "queues": [{"root": "/r", "jobs": "new.txt", "project": "pa", "pool": "p1"}]},
            {"host": "h1", "queues": [{"root": "/r", "jobs": "steal.txt", "project": "pa", "pool": "p1"}]},
        ]
        fit_calls = []
        moved = []

        def fake_fit(pcfg, it, ev):
            fit_calls.append((it["jobs"], list(ev)))
            if it["jobs"] == "new.txt":
                return {
                    "head": "n0", "dur": 60, "need": {"ngpu": 1},
                    "hosts": {
                        "h1": {"ok": False, "nofit": False, "free_cards": 0, "load": {"running": 1, "queued": 1, "until": t0 + 3600}},
                        "h2": {"ok": True, "nofit": False, "free_cards": 1, "free_vram": 46000.0, "load": {"running": 0, "queued": 0, "until": 0}},
                        "h3": {"ok": False, "nofit": False, "free_cards": 0, "load": {"running": 1, "queued": 0, "until": t0 + 3600}},
                    },
                }
            # steal.txt 探测：h2 已被 picked 排除，只剩 h3 且忙
            return {
                "head": "s0", "dur": 60, "need": {"ngpu": 1},
                "hosts": {
                    h: {"ok": False, "nofit": False, "free_cards": 0, "load": {"running": 1, "queued": 0, "until": t0 + 3600}}
                    for h in ev
                },
            }

        with mock.patch.object(LS, "primary", return_value=True):
            P.tick(mk_hosts(), regs_r1, {}, t0, pool_map=pm, fcfg={}, fit_fn=fake_fit, move_fn=lambda to, it, pid, rsn: moved.append((it["jobs"], to)))
            self.assertEqual(moved, [("new.txt", "h2")])
            pst = P.load_json(P.state_file(), {})
            lk = P.key("/r", "steal.txt", "p1")
            # 必须完整记录含 picked 主机 h2 的空卡数
            self.assertEqual((pst.get("probe_at") or {}).get(lk, {}).get("idle"), {"h2": 1})

            # 第 2 轮（+30s，冷却窗内，new.txt 尚未在 h2 开跑故 h2 仍空 1 卡）：不得误判 idle_improved 绕过 180s 冷却
            fit_calls.clear()
            regs_r2 = [
                {"host": "h2", "queues": [{"root": "/r", "jobs": "new.txt", "project": "pa", "pool": "p1"}]},
                {"host": "h1", "queues": [{"root": "/r", "jobs": "steal.txt", "project": "pa", "pool": "p1"}]},
            ]
            P.tick(mk_hosts(), regs_r2, {}, t0 + 30, pool_map=pm, fcfg={}, fit_fn=fake_fit, move_fn=lambda to, it, pid, rsn: moved.append((it["jobs"], to)))
            self.assertEqual(fit_calls, [])

            # 第 3 轮（+60s，h3 真正腾出 1 张空卡）：idle_improved=True 立即唤醒探测
            P.tick(mk_hosts(h3_free=True), regs_r2, {}, t0 + 60, pool_map=pm, fcfg={}, fit_fn=fake_fit, move_fn=lambda to, it, pid, rsn: moved.append((it["jobs"], to)))
            self.assertEqual(len(fit_calls), 1)
            self.assertEqual(fit_calls[0][0], "steal.txt")


if __name__ == "__main__":
    unittest.main()

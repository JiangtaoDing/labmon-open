"""Issue #357：项目级「可用算力范围」三层动态求值、硬约束与全链路联动测试。"""
from __future__ import annotations

import io
import json
import os
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from labmon import __main__ as CLI
from labmon import api as A
from labmon import config as C
from labmon import fleetboot as FB
from labmon import projects as PJ
from labmon import queuectl as QCTL
from labmon import rebalance as RB
from labmon import serve as S
from labmon import users as U
from labmon import workerctl as W
from labmon.records import told
from labmon.state import save_json, state_dir, write_atomic
from tests import fixtures as FX


_PINNED_NS = 1_700_000_000 * 10**9


def _write_hosts(hf: Path, text: str) -> None:
    """照看板改清单的写法整份原子替换（新 inode），再把修改时刻钉成同一个值：模拟同一时间戳粒度里连改、
    且改前改后大小相同的最坏情况（#628），配置缓存只能靠 inode 认出变了；原地 write_text 在这里必然读到旧内容。"""
    write_atomic(hf, text)
    os.utime(hf, ns=(_PINNED_NS, _PINNED_NS))


class ComputeScopeTest(unittest.TestCase):
    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.addCleanup(self.td.cleanup)
        self.root = Path(self.td.name)
        self.hf = self.root / "hosts.toml"
        self.env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(self.root / "state"),
            "LABMON_HOSTS": str(self.hf),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.lease_patch = mock.patch("labmon.lease.primary", return_value=True)
        self.lease_patch.start()
        self.addCleanup(self.lease_patch.stop)
        for p in ("BOSS", "AMY", "BOB"):
            FB.set_person(p, create=True, roster_only=True)
        U.add("boss", "admin", "test", person="BOSS")
        U.add("amy", "user", "test", person="AMY")
        U.add("bob", "user", "test", person="BOB")
        self.admin_id = U.Ident("boss", "admin", frozenset(U.SCOPES), "session", "")
        self.amy_id = U.Ident("amy", "user", frozenset({"read", "project"}), "session", "")
        self.bob_id = U.Ident("bob", "user", frozenset({"read", "project"}), "session", "")
        PJ.put_config("p1", 'id = "p1"\ntitle = "项目一"\n', owner="amy")
        PJ.put_config("p2", 'id = "p2"\ntitle = "项目二"\n', owner="boss")

    def tearDown(self):
        pass

    def _base_hosts_toml(self, *, pool_hosts: str = '["p-1", "p-2"]', borrow_extra: str = "", extra_hosts: str = "") -> str:
        return f"""
[[hosts]]
id = "srv-a"
ssh = "u@192.0.2.1"
users = ["amy"]

[[hosts]]
id = "srv-b"
ssh = "u@192.0.2.2"
users = ["amy", "bob"]

[[hosts]]
id = "ext-1"
ssh = "u@203.0.113.10"
standalone = true
platform_kind = "none"
share = "private"
owner = "amy"
users = ["amy"]

[[hosts]]
id = "p-1"
ssh = "u@192.0.2.11"

[[hosts]]
id = "p-2"
ssh = "u@192.0.2.12"

[[hosts]]
id = "p-3"
ssh = "u@192.0.2.13"

{extra_hosts}

[pools.gpu]
label = "公共 GPU 池"
hosts = {pool_hosts}
members = ["amy"]
exclusive = true

[fleet]
interval = 60

[[fleet.servers]]
id = "lent-p1"
holder = "CARL"
ssh = "u@192.0.2.50"
port = 22
borrow_since = "2026-12-01 08:00"
borrow_for = ["p1"]
{borrow_extra}

[[fleet.servers]]
id = "lent-any"
holder = "DAVE"
ssh = "u@192.0.2.51"
port = 22
borrow_since = "2026-12-01 08:00"

[[fleet.servers]]
id = "lent-p2"
holder = "ERIN"
ssh = "u@192.0.2.52"
port = 22
borrow_since = "2026-12-01 08:00"
borrow_for = ["p2"]
"""

    def test_three_layer_dynamic_evaluation_and_zero_zombie(self):
        # 1. 默认 compute=None（不限）：继承账号全部静态主机、共有池与命中本项目的借用机（排除限定他人的借用机）
        _write_hosts(self.hf, self._base_hosts_toml())
        sc_p2 = PJ.compute_scope("p2", who=self.admin_id)
        self.assertFalse(sc_p2["restricted"])
        self.assertEqual(set(sc_p2["pools"]), {"gpu"})
        self.assertEqual(set(sc_p2["pool_hosts"]), {"p-1", "p-2"})
        self.assertIn("srv-a", sc_p2["static_hosts"])
        self.assertNotIn("p-1", sc_p2["static_hosts"])  # 独占池主机归第二层，不重复进第一层
        self.assertEqual(set(sc_p2["borrowed_hosts"]), {"lent-any", "lent-p2"})
        self.assertNotIn("lent-p1", sc_p2["hosts"])  # lent-p1 仅限 p1，即使 p2 不限也不纳入

        # 2. 显式指定范围：静态机 + 逻辑池 pool:gpu，自动叠加第三层借用机
        PJ.set_compute("p1", ["srv-a", "ext-1", "pool:gpu"], "amy", who=self.amy_id)
        sc = PJ.compute_scope("p1", who=self.amy_id)
        self.assertTrue(sc["restricted"])
        self.assertEqual(sc["configured"], ["srv-a", "ext-1", "pool:gpu"])
        self.assertEqual(sc["static_hosts"], ["srv-a", "ext-1"])
        self.assertEqual(sc["pools"], ["gpu"])
        self.assertEqual(sc["pool_hosts"], ["p-1", "p-2"])
        # 普通用户无借用机 users 授权时，按账号权限交集不越权；给管理员视角则自动关联 lent-p1 / lent-any
        sc_adm = PJ.compute_scope("p1", who=self.admin_id)
        self.assertEqual(set(sc_adm["borrowed_hosts"]), {"lent-p1", "lent-any"})
        self.assertNotIn("srv-b", sc_adm["hosts"])

        # 3. 共有算力池动态扩缩容/换机：p-1 换出、p-3 扩入，compute 无需修改即可实时跟随
        _write_hosts(self.hf, self._base_hosts_toml(pool_hosts='["p-2", "p-3"]'))
        sc_scaled = PJ.compute_scope("p1", who=self.amy_id)
        self.assertEqual(sc_scaled["pool_hosts"], ["p-2", "p-3"])
        self.assertNotIn("p-1", sc_scaled["hosts"])
        self.assertIn("p-3", sc_scaled["hosts"])

        # 4. 借用机归还即消（零僵尸），静态机归还与删池自动忽略放入 stale 不报错
        _write_hosts(self.hf, """
[[hosts]]
id = "srv-a"
ssh = "u@192.0.2.1"
users = ["amy"]
returned = "2026-12-01 09:00"

[[hosts]]
id = "ext-1"
ssh = "u@203.0.113.10"
standalone = true
platform_kind = "none"
share = "private"
owner = "amy"
users = ["amy"]

[fleet]
interval = 60

[[fleet.servers]]
id = "lent-p1"
holder = "CARL"
ssh = "u@192.0.2.50"
port = 22
borrow_since = "2026-12-01 08:00"
borrow_returned = "2026-12-01 09:30"
borrow_for = ["p1"]
""")
        sc_stale = PJ.compute_scope("p1", who=self.amy_id)
        self.assertEqual(sc_stale["static_hosts"], ["ext-1"])
        self.assertEqual(sc_stale["pools"], [])
        self.assertEqual(sc_stale["borrowed_hosts"], [])
        self.assertEqual(sc_stale["stale"], ["srv-a", "pool:gpu"])
        self.assertEqual(sc_stale["hosts"], {"ext-1"})
        # #479：管理员视角不可见也不得使用他人私有独立主机 ext-1
        sc_adm_stale = PJ.compute_scope("p1", who=self.admin_id)
        self.assertEqual(sc_adm_stale["static_hosts"], [])
        self.assertNotIn("ext-1", sc_adm_stale["hosts"])
        self.assertIsNotNone(PJ.check_compute_target("p2", "ext-1", who=self.admin_id))
        with self.assertRaises(C.ConfigError):
            PJ.set_compute("p2", ["ext-1"], "boss", who=self.admin_id)

        # 5. 一键清理失效项（仅传有效项）成功落盘并清空 stale
        PJ.set_compute("p1", ["ext-1"], "amy", who=self.amy_id)
        self.assertEqual(PJ.compute_scope("p1", who=self.amy_id)["stale"], [])

    def test_set_compute_validation_and_empty_list(self):
        _write_hosts(self.hf, self._base_hosts_toml())
        # 禁止写入直接借用机与独占池单机
        with self.assertRaises(C.ConfigError) as e1:
            PJ.set_compute("p2", ["lent-p2"], "boss", who=self.admin_id)
        self.assertIn("借用", str(e1.exception))
        with self.assertRaises(C.ConfigError) as e2:
            PJ.set_compute("p2", ["p-1"], "boss", who=self.admin_id)
        self.assertIn("独占共有算力池", str(e2.exception))
        # 普通非成员不能将无权池加入 compute
        PJ.put_config("pbob", 'id = "pbob"\n', owner="bob")
        with self.assertRaises(C.ConfigError) as e3:
            PJ.set_compute("pbob", ["pool:gpu"], "bob", who=self.bob_id)
        self.assertIn("成员", str(e3.exception))
        # 空列表允许保存：仅自动关联命中本项目的借用机
        PJ.set_compute("p2", [], "boss", who=self.admin_id)
        sc = PJ.compute_scope("p2", who=self.admin_id)
        self.assertTrue(sc["restricted"])
        self.assertEqual(sc["static_hosts"], [])
        self.assertEqual(sc["pools"], [])
        self.assertEqual(set(sc["borrowed_hosts"]), {"lent-any", "lent-p2"})

    def test_stale_moved_into_exclusive_pool_and_multi_pool_resolve(self):
        # Codex P1/P2 回归：
        # 1. 原静态主机 srv-a 后来转入独占共有池后成为 stale，保留原项同时勾选 srv-b 保存不报 409，同时仍拒绝新增独占池单机 p-1
        _write_hosts(self.hf, self._base_hosts_toml())
        PJ.set_compute("p2", ["srv-a"], "boss", who=self.admin_id)
        # srv-a 被移入独占共有池 gpu，同时新增第二个池 gpu2 以测试多池下裸写 "pool" 复用 config.resolve_pool 的歧义报错
        _write_hosts(self.hf, self._base_hosts_toml(pool_hosts='["srv-a", "p-1"]', extra_hosts="""
[pools.gpu2]
label = "第二共有池"
hosts = ["p-2"]
members = ["amy"]
exclusive = true
"""))
        sc = PJ.compute_scope("p2", who=self.admin_id)
        self.assertEqual(sc["stale"], ["srv-a"])
        self.assertEqual(sc["static_hosts"], [])
        # 保留原失效项 srv-a 并勾选正常静态机 srv-b，应允许保存（srv-a 仍为 stale 不参与求值）
        PJ.set_compute("p2", ["srv-a", "srv-b"], "boss", who=self.admin_id)
        sc2 = PJ.compute_scope("p2", who=self.admin_id)
        self.assertEqual(sc2["stale"], ["srv-a"])
        self.assertEqual(sc2["static_hosts"], ["srv-b"])
        self.assertNotIn("srv-a", sc2["hosts"])
        # 新增独占池单机 p-1 依然严格拒绝
        with self.assertRaises(C.ConfigError) as e_ex:
            PJ.set_compute("p2", ["srv-a", "srv-b", "p-1"], "boss", who=self.admin_id)
        self.assertIn("独占共有算力池", str(e_ex.exception))
        # 多池下新增裸 "pool" 直接复用 config.resolve_pool 的明确歧义报错
        with self.assertRaises(C.ConfigError) as e_amb:
            PJ.set_compute("p2", ["pool"], "boss", who=self.admin_id)
        self.assertIn("多个算力池", str(e_amb.exception))

    def test_hard_constraints_across_worker_add_queue_new_and_reg_move(self):
        _write_hosts(self.hf, self._base_hosts_toml())
        PJ.set_compute("p2", ["srv-a", "pool:gpu"], "boss", who=self.admin_id)

        # 1. api.worker("add")：范围外单机 srv-b 被拒，范围内 srv-a / pool:gpu 与命中借用机 lent-p2 放行，限定他人的 lent-p1 被拒
        with mock.patch.object(W, "run_out", return_value=(0, "ok")) as m_run:
            r_bad = A.worker("add", "srv-b", ["/data/p2", "q.txt"], project="p2", who=self.admin_id)
            self.assertEqual(r_bad["rc"], 2)
            self.assertIn("可用算力范围", r_bad["err"])
            self.assertIn("管理 → 主机与队列 → 可用算力", r_bad["err"])
            m_run.assert_not_called()

            r_other_bor = A.worker("add", "lent-p1", ["/data/p2", "q.txt"], project="p2", who=self.admin_id)
            self.assertEqual(r_other_bor["rc"], 2)
            self.assertIn("仅限项目 p1", r_other_bor["err"])
            m_run.assert_not_called()

            r_ok_static = A.worker("add", "srv-a", ["/data/p2", "q.txt"], project="p2", who=self.admin_id)
            self.assertEqual(r_ok_static["rc"], 0)
            r_ok_pool = A.worker("add", "pool:gpu", ["/data/p2", "q2.txt"], project="p2", who=self.admin_id)
            self.assertEqual(r_ok_pool["rc"], 0)
            r_ok_bor = A.worker("add", "lent-p2", ["/data/p2", "q3.txt"], project="p2", who=self.admin_id)
            self.assertEqual(r_ok_bor["rc"], 0)
            self.assertEqual(m_run.call_count, 3)

        # 2. queuectl.new_queue：在创建远端文件前即硬拦截范围外主机（绝不触发 ssh_fn）
        ssh_mock = mock.MagicMock()
        with self.assertRaises(QCTL.QueueError) as qe:
            QCTL.new_queue(self.admin_id, "p2", "srv-b", "q_new.txt", root="/data/p2", snap={"regs": []}, ssh_fn=ssh_mock)
        self.assertEqual(qe.exception.code, 403)
        self.assertIn("可用算力范围", qe.exception.msg)
        ssh_mock.assert_not_called()

        # 3. serve.reg_move：人工搬移拒绝范围外主机 srv-b，放行范围内 srv-a / lent-p2；算力池引擎自动撤离（pool 非 None）即使缩小范围仍放行
        it = {"host": "srv-a", "root": "/data/p2", "jobs": "q.txt", "project": "p2"}
        with mock.patch.object(W, "run_out", return_value=(0, "已搬")) as m_mv:
            with self.assertRaises(C.ConfigError) as me:
                S.reg_move("srv-b", [it], who=self.admin_id)
            self.assertIn("可用算力范围", str(me.exception))
            m_mv.assert_not_called()

            S.reg_move("lent-p2", [it], who=self.admin_id)
            self.assertEqual(m_mv.call_count, 1)

            # 缩小 p2 范围去掉 pool:gpu 后，池引擎紧急撤离已落机清单仍应放行以免困死故障机
            PJ.set_compute("p2", ["srv-a"], "boss", who=self.admin_id)
            S.reg_move("p-2", [dict(it, host="p-1")], pool="gpu", pool_reason="p-1 drain")
            self.assertEqual(m_mv.call_count, 2)

    def test_api_hosts_and_cli_host_list_project_filter(self):
        _write_hosts(self.hf, self._base_hosts_toml())
        PJ.set_compute("p2", ["srv-a", "pool:gpu"], "boss", who=self.admin_id)
        got = A.hosts(who=self.admin_id, project="p2")
        ids = [h["id"] for h in got["hosts"]]
        # 静态 srv-a + 池展开 p-1/p-2 + 借用 lent-any/lent-p2，绝不含 srv-b、p-3、lent-p1
        self.assertEqual(set(ids), {"srv-a", "p-1", "p-2", "lent-any", "lent-p2"})
        self.assertEqual([p["id"] for p in got["pools"]], ["gpu"])
        self.assertEqual(got["project"], "p2")
        self.assertTrue(got["compute_scope"]["restricted"])
        # home_with 仅保留也在当前项目范围内的对等主机
        srv_a = next(h for h in got["hosts"] if h["id"] == "srv-a")
        self.assertNotIn("srv-b", srv_a["home_with"])

        # CLI `labmon host list --project p2` 调用 /api/hosts?project=p2 并打印范围摘要
        buf = io.StringIO()
        with mock.patch.object(CLI, "_call", return_value=got) as m_call, redirect_stdout(buf):
            rc = CLI.cmd_host(["list", "--project", "p2"])
        self.assertEqual(rc, 0)
        m_call.assert_called_once_with("GET", "/api/hosts?project=p2")
        out = buf.getvalue()
        self.assertIn("项目 p2 可用算力范围（指定范围）", out)
        self.assertIn("srv-a", out)
        self.assertNotIn("srv-b", out)

    def test_rebalance_respects_compute_scope_with_multihost_fixture(self):
        # 使用多主机夹具 tests/fixtures.Hosts 构造多台共享 worker_home 的主机状态并验证 rebalance.suggest
        _write_hosts(self.hf, self._base_hosts_toml())
        PJ.set_compute("p2", ["srv-a", "pool:gpu"], "boss", who=self.admin_id)
        mh = FX.Hosts(self.root / "mh")
        self.addCleanup(mh.close)
        now = mh.now()
        # 模拟三台目标机（srv-b 在范围外、p-2 在逻辑池内、lent-p2 为借用机）都对 p2 给出大幅提前的 offer
        def _make_entry(hid: str, *, borrow: dict | None = None, pool_id: str | None = None):
            st_path = mh.status(hid, offers=[{
                "project": "p2", "lane": None, "free": now,
                "ends": {"srv-a|/data/p2|q.txt": now + 10800},
                "jobs": [{"host": "srv-a", "root": "/data/p2", "queue": "q.txt", "name": "j1",
                          "there": now + 10800, "rest": now + 600, "end": now + 1800, "own": now}],
            }])
            st = json.loads(st_path.read_text())
            e = {"id": hid, "label": hid, "worker_up": True, "lan_off": False, "stopped": None, "status": st}
            if borrow:
                e["borrow"] = borrow
            if pool_id:
                e["pool_id"] = pool_id
                e["pool_exclusive"] = True
            return e

        # 仅 srv-b 给出 offer 时：因 srv-b 不在 p2 的 compute_scope 内，rebalance 必须过滤掉不推荐
        e_b = _make_entry("srv-b")
        res_blocked = RB.suggest([e_b], {}, now)
        self.assertNotIn("p2", res_blocked)

        # 池内主机 p-2 给出 offer 时：通过第二层池展开在范围内，正常产出推荐
        e_p2 = _make_entry("p-2", pool_id="gpu")
        res_pool = RB.suggest([e_b, e_p2], {}, now)
        self.assertIn("p2", res_pool)
        self.assertEqual(res_pool["p2"]["target"], "p-2")

        # 命中借用机 lent-p2 给出 offer 时：通过第三层借用派生在范围内，正常产出推荐
        e_bor = _make_entry("lent-p2", borrow={"holder": "ERIN", "since": now - 600, "for": ["p2"]})
        res_bor = RB.suggest([e_b, e_bor], {}, now)
        self.assertIn("p2", res_bor)
        self.assertEqual(res_bor["p2"]["target"], "lent-p2")

        # 限定给 p1 的借用机 lent-p1 即使给出 offer，也绝不推荐给 p2
        e_other_bor = _make_entry("lent-p1", borrow={"holder": "CARL", "since": now - 600, "for": ["p1"]})
        res_other = RB.suggest([e_other_bor], {}, now)
        self.assertNotIn("p2", res_other)

    def test_admin_edit_preserves_owner_member_auto(self):
        # 管理员编辑普通用户项目 compute 时，自动保留原配置中属于该项目主人的不可见 member_auto 主机，防误删
        _write_hosts(self.hf, """
[[hosts]]
id = "srv-a"
ssh = "u@192.0.2.1"
users = ["amy"]

[[hosts]]
id = "srv-b"
ssh = "u@192.0.2.2"
users = ["amy"]

[fleet]
interval = 60

[[fleet.servers]]
id = "amy-auto"
holder = "AMY"
ssh = "u@192.0.2.99"
port = 22
""")
        # amy 本人勾选自己的 srv-a 与 amy-auto
        PJ.set_compute("p1", ["srv-a", "amy-auto"], "amy", who=self.amy_id)
        self.assertEqual(PJ.compute("p1"), ["srv-a", "amy-auto"])
        # 管理员视角 compute_view 不暴露他人 member_auto（#236）
        v_adm = PJ.compute_view("p1", who=self.admin_id)
        self.assertNotIn("amy-auto", v_adm["configured"])
        # 管理员从界面提交 ["srv-a", "srv-b"] 时，后端自动保留原配置里的 amy-auto
        PJ.set_compute("p1", ["srv-a", "srv-b"], "boss", who=self.admin_id)
        self.assertEqual(PJ.compute("p1"), ["srv-a", "srv-b", "amy-auto"])
        # amy 视角依然完整可用
        sc_amy = PJ.compute_scope("p1", who=self.amy_id)
        self.assertEqual(set(sc_amy["static_hosts"]), {"srv-a", "srv-b", "amy-auto"})
        # 管理员保存后记录了 tell 通知
        self.assertTrue(any(x["key"].startswith("page:compute:p1:") for x in told()))
        # 快照投影 users.view 对普通用户不泄露管理员私有机
        snap = {
            "generated": time.time(), "lan": {"ok": True}, "event_kinds": [],
            "hosts": [{"id": "srv-a"}, {"id": "srv-secret"}],
            "projects": [{"id": "p1", "compute": {
                "restricted": True, "configured": ["srv-a", "srv-secret", "srv-gone"],
                "static_hosts": ["srv-a", "srv-secret"], "pools": [], "pool_hosts": [],
                "borrowed_hosts": [], "hosts": ["srv-a", "srv-secret"], "stale": ["srv-gone"],
            }}],
            "archived": [], "rebalance": {}, "colors": {}, "regs": [], "occ": {},
        }
        save_json(state_dir() / "snapshot.json", snap)
        uv = U.view(self.amy_id, snap)
        pc = uv["projects"][0]["compute"]
        self.assertNotIn("srv-secret", pc["configured"])
        self.assertNotIn("srv-secret", pc["hosts"])
        self.assertIn("srv-gone", pc["configured"])

    def test_project_page_hosts_follow_compute_scope(self):
        """#417：项目页服务器列表统一按项目可用算力范围展示，彻底移除历史使用/僵尸主机，范围外活跃任务标 out_of_scope，兼容池/借用/Agent/临时主机。"""
        from labmon import agent as AG, collect as CO, ephemeral as EP
        lan_on = mock.patch.dict(os.environ, {"LABMON_LAN": "on"})
        lan_on.start()
        self.addCleanup(lan_on.stop)
        now = time.time()
        _write_hosts(self.hf, """
[[hosts]]
id = "srv-a"
label = "A 机"
ssh = "u@192.0.2.1"
users = ["amy"]
worker_home = "/data/labmon"
shared = ["/data"]

[[hosts]]
id = "srv-b"
label = "B 机"
ssh = "u@192.0.2.2"
users = ["amy"]
worker_home = "/data/labmon"
shared = ["/data"]

[[hosts]]
id = "srv-c"
label = "C 机（管理员私有）"
ssh = "u@192.0.2.3"
worker_home = "/data/labmon"
shared = ["/data"]

[[hosts]]
id = "pool-1"
label = "池机 1"
ssh = "u@192.0.2.4"
worker_home = "/data/labmon"
shared = ["/data"]

[[hosts]]
id = "ag-1"
label = "Agent 机"
transport = "agent"
users = ["amy"]
standalone = true
data_root = "/work"

[[hosts]]
id = "srv-old"
label = "历史已归还机"
ssh = "u@192.0.2.9"
returned = "2026-11-20 10:00"
worker_home = "/data/labmon"
shared = ["/data"]

[pools.gpu]
label = "GPU 池"
hosts = ["pool-1"]
members = ["amy"]
exclusive = true

[fleet]
interval = 60

[[fleet.servers]]
id = "bor-1"
holder = "CARL"
ssh = "u@192.0.2.5"
port = 22
borrow_since = "2026-11-29 10:00"
borrow_for = ["p2"]
""")
        # 模拟 monitor.toml 历史遗留了 srv-a 与 srv-old，但尚未提交任何队列
        (PJ.cfg_file("p1")).write_text(
            'id = "p1"\ntitle = "项目一"\n'
            '[[hosts]]\nid = "srv-a"\n'
            '[[hosts]]\nid = "srv-old"\n'
        )
        save_json(state_dir() / "snapshot.json", {"generated": now, "hosts": [], "regs": []})
        ok_probe = {"t": now, "gpu": [], "gpu_procs": [], "cgroup": {}, "mounts": {}, "checks": [], "queues": {}}

        def _fake_probe(cfg, h):
            return (dict(ok_probe), None)

        # 1. 不限模式：按项目主人 amy 权限展开 srv-a、srv-b、ag-1、pool-1；不含管理员私有 srv-c、未授权借用机 bor-1 与历史已归还 srv-old
        with mock.patch.object(CO, "run_probe", side_effect=_fake_probe), \
                mock.patch.object(AG, "probe_for_project", return_value=(dict(ok_probe), None)):
            snap_all = CO.collect(PJ.load_cfg("p1"), out_dir=PJ.out_dir("p1"), use_ssh=True)
        self.assertEqual([h["id"] for h in snap_all["hosts"]], ["srv-a", "srv-b", "ag-1", "pool-1"])
        self.assertTrue(all(not h.get("out_of_scope") for h in snap_all["hosts"]))

        # 1b. 管理员项目 p2 指定空静态范围，但命中第三层借用机 bor-1，自动在项目页出现
        PJ.set_compute("p2", [], "boss", who=self.admin_id)
        with mock.patch.object(CO, "run_probe", side_effect=_fake_probe):
            snap_p2 = CO.collect(PJ.load_cfg("p2"), out_dir=PJ.out_dir("p2"), use_ssh=True)
        self.assertEqual([h["id"] for h in snap_p2["hosts"]], ["bor-1"])
        self.assertFalse(snap_p2["hosts"][0].get("out_of_scope"))

        # 2. 指定范围 ["srv-b", "pool:gpu", "ag-1"]：无队列的旧主机 srv-a 彻底消失，新配置池主机/Agent 全在
        PJ.set_compute("p1", ["srv-b", "pool:gpu", "ag-1"], "amy", who=self.amy_id)
        probed: list[str] = []
        with mock.patch.object(CO, "run_probe", side_effect=lambda cfg, h: (probed.append(h["id"]), (dict(ok_probe), None))[1]), \
                mock.patch.object(AG, "probe_for_project", return_value=(dict(ok_probe), None)):
            snap_pick = CO.collect(PJ.load_cfg("p1"), out_dir=PJ.out_dir("p1"), use_ssh=True)
        self.assertEqual([h["id"] for h in snap_pick["hosts"]], ["srv-b", "ag-1", "pool-1"])
        self.assertNotIn("srv-a", probed)
        self.assertNotIn("srv-old", probed)

        # 3. 范围外主机 srv-a 当前仍有在跑任务：保留在 snap["hosts"] 且标 out_of_scope=True
        save_json(state_dir() / "snapshot.json", {
            "generated": now, "hosts": [],
            "regs": [{"host": "srv-a", "state": "active", "queues": [
                {"project": "p1", "root": "/data/p1", "jobs": "jobs.txt", "added_t": now - 60}
            ]}],
        })
        q_running = {
            "p1/jobs.txt": {
                "jobs": [{"name": "j1", "cmd": "python train.py"}],
                "marks": {}, "log_tail": [], "lock_alive": True,
                "current": [{"name": "j1", "pid": 1234, "alive": True, "start": now - 30}],
                "activity": now - 10,
            }
        }
        q_done = {
            "p1/jobs.txt": {
                "jobs": [{"name": "j1", "cmd": "python train.py"}],
                "marks": {"j1.done": now - 5}, "log_tail": [], "lock_alive": False,
                "current": [], "activity": now - 5,
            }
        }
        with mock.patch.object(CO, "run_probe", side_effect=lambda cfg, h: (dict(ok_probe, queues=q_running if h["id"] == "srv-a" else {}), None)), \
                mock.patch.object(AG, "probe_for_project", return_value=(dict(ok_probe), None)):
            snap_oos = CO.collect(PJ.load_cfg("p1"), out_dir=PJ.out_dir("p1"), use_ssh=True)
        by_id = {h["id"]: h for h in snap_oos["hosts"]}
        self.assertIn("srv-a", by_id)
        self.assertTrue(by_id["srv-a"].get("out_of_scope"))
        self.assertFalse(by_id["srv-b"].get("out_of_scope"))

        # 4. srv-a 任务跑完（unfinished == 0）后下一轮采集自动消失，且不会留下 ssh_fail / disk_low 僵尸告警
        with mock.patch.object(CO, "run_probe", side_effect=lambda cfg, h: (dict(ok_probe, queues=q_done if h["id"] == "srv-a" else {}), None)), \
                mock.patch.object(AG, "probe_for_project", return_value=(dict(ok_probe), None)):
            snap_clean = CO.collect(PJ.load_cfg("p1"), out_dir=PJ.out_dir("p1"), use_ssh=True)
        self.assertEqual([h["id"] for h in snap_clean["hosts"]], ["srv-b", "ag-1", "pool-1"])
        self.assertFalse(any("srv-a" in a["key"] for a in snap_clean["alerts"]))

        # 4b. 范围外在用主机 srv-a 仍有活跃登记但尚无缓存探针且连续探测失败（missing=True）：不得误判已完成，须保留主机与 ssh_fail 告警
        lp_a = PJ.out_dir("p1") / ".labmon" / "last_probe_srv-a.json"
        if lp_a.exists():
            lp_a.unlink()
        save_json(state_dir() / "snapshot.json", {
            "generated": now + 100, "hosts": [],
            "regs": [
                {"host": "srv-a", "state": "active", "queues": [{"project": "p1", "root": "/data/p1", "jobs": "jobs.txt", "added_t": now - 60}]},
                {"host": "srv-b", "state": "active", "queues": [{"project": "p1", "root": "/data/p1b", "jobs": "jobs_b.txt", "added_t": now - 30}]},
            ],
        })
        q_b_run = {
            "p1b/jobs_b.txt": {
                "jobs": [{"name": "jb1", "cmd": "python train.py"}],
                "marks": {}, "log_tail": [], "lock_alive": True,
                "current": [{"name": "jb1", "pid": 2222, "alive": True, "start": now - 20}],
                "activity": now - 5,
            }
        }
        with mock.patch.object(CO, "run_probe", side_effect=lambda cfg, h: (None, "连接超时") if h["id"] == "srv-a" else (dict(ok_probe, queues=q_b_run if h["id"] == "srv-b" else {}), None)), \
                mock.patch.object(AG, "probe_for_project", return_value=(dict(ok_probe), None)):
            with mock.patch.object(CO.time, "time", return_value=now + 100):
                CO.collect(PJ.load_cfg("p1"), out_dir=PJ.out_dir("p1"), use_ssh=True)
            with mock.patch.object(CO.time, "time", return_value=now + 300):
                snap_miss = CO.collect(PJ.load_cfg("p1"), out_dir=PJ.out_dir("p1"), use_ssh=True)
        by_miss = {h["id"]: h for h in snap_miss["hosts"]}
        self.assertIn("srv-a", by_miss)
        self.assertTrue(by_miss["srv-a"].get("out_of_scope"))
        self.assertIn("ssh_fail:srv-a", {a["key"] for a in snap_miss["alerts"]})

        # 4c. 登记已从范围外主机 srv-a 搬到范围内主机 srv-b，但原主机 srv-a 上仍有本项目跨机在跑任务（current.host == "srv-a"）：
        #     须将 srv-a 纳入候选探测并以 out_of_scope=True 保留至该跨机任务结束
        save_json(state_dir() / "snapshot.json", {
            "generated": now + 320,
            "hosts": [{"id": "srv-a", "worker_up": True, "status": {"running": [{"project": "p1", "name": "j_away"}]}}],
            "regs": [{"host": "srv-b", "state": "active", "queues": [
                {"project": "p1", "root": "/data/p1", "jobs": "jobs.txt", "added_t": now + 310}
            ]}],
        })
        q_away = {
            "p1/jobs.txt": {
                "jobs": [{"name": "j_away", "cmd": "python train.py"}],
                "marks": {}, "log_tail": [], "lock_alive": True,
                "current": [{"name": "j_away", "pid": 4321, "alive": True, "start": now + 305, "host": "srv-a"}],
                "activity": now + 310,
            }
        }
        probed_away: list[str] = []
        with mock.patch.object(CO, "run_probe", side_effect=lambda cfg, h: (probed_away.append(h["id"]), (dict(ok_probe, queues=q_away if h["id"] == "srv-b" else {}), None))[1]), \
                mock.patch.object(AG, "probe_for_project", return_value=(dict(ok_probe), None)):
            snap_away = CO.collect(PJ.load_cfg("p1"), out_dir=PJ.out_dir("p1"), use_ssh=True)
        self.assertIn("srv-a", probed_away)
        by_away = {h["id"]: h for h in snap_away["hosts"]}
        self.assertIn("srv-a", by_away)
        self.assertTrue(by_away["srv-a"].get("out_of_scope"))

        # 4d. 范围外主机 srv-a 上无队列车道但有单元申请（kind="slot"）在跑：须保留在 snap["hosts"] 并标 out_of_scope=True
        save_json(state_dir() / "snapshot.json", {
            "generated": now + 340,
            "hosts": [{"id": "srv-a", "worker_up": True, "status": {"running": [{"project": "p1", "kind": "slot", "name": "slot-1"}]}}],
            "regs": [],
        })
        rl_f0 = PJ.out_dir("p1") / ".labmon" / "reg_lanes.json"
        if rl_f0.exists():
            rl_f0.unlink()
        with mock.patch.object(CO, "run_probe", side_effect=_fake_probe), \
                mock.patch.object(AG, "probe_for_project", return_value=(dict(ok_probe), None)):
            snap_slot = CO.collect(PJ.load_cfg("p1"), out_dir=PJ.out_dir("p1"), use_ssh=True)
        by_slot = {h["id"]: h for h in snap_slot["hosts"]}
        self.assertIn("srv-a", by_slot)
        self.assertTrue(by_slot["srv-a"].get("out_of_scope"))

        # 5. 清空可用算力范围（compute=[]）且无活跃静态任务时，临时主机仍正常展示且不标 out_of_scope
        PJ.set_compute("p1", [], "amy", who=self.amy_id)
        rl_f = PJ.out_dir("p1") / ".labmon" / "reg_lanes.json"
        if rl_f.exists():
            rl_f.unlink()
        save_json(state_dir() / "snapshot.json", {"generated": now, "hosts": [], "regs": []})
        EP.push({
            "host_id": "colab-1", "label": "Colab T4", "instance_id": "i1", "project": "p1",
            "ttl_s": 180, "client_t": now, "gpus": [], "jobs": [{"id": "c1", "status": "running", "start_ts": now - 10}],
        }, who="amy", t=now)
        with mock.patch.object(CO, "run_probe", side_effect=_fake_probe), \
                mock.patch.object(EP.time, "time", return_value=now), \
                mock.patch.object(CO.time, "time", return_value=now):
            snap_eph = CO.collect(PJ.load_cfg("p1"), out_dir=PJ.out_dir("p1"), use_ssh=True)
        self.assertEqual([h["id"] for h in snap_eph["hosts"]], ["colab-1"])
        self.assertTrue(all(not h.get("out_of_scope") for h in snap_eph["hosts"]))

    def test_post_project_compute_wakes_project_collector(self):
        """#417：POST /project/compute 与 POST /project/owner 保存后同步唤醒对应项目采集线程。"""
        _write_hosts(self.hf, """
[[hosts]]
id = "srv-a"
ssh = "u@192.0.2.1"
users = ["amy"]
""")
        srv = FX.board(self, scopes=("admin",), name="boss", role="admin")
        srv.sync()
        tok = os.environ["LABMON_TOKEN"]
        op = FX.bearer_opener(tok)
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        srv.projects["p1"].wake.clear()
        with op.open(FX.post_req(f"{base}/project/compute", json.dumps({"project": "p1", "compute": ["srv-a"]}).encode())) as r:
            self.assertEqual(r.status, 200)
        self.assertTrue(srv.projects["p1"].wake.is_set())
        srv.projects["p1"].wake.clear()
        with op.open(FX.post_req(f"{base}/project/owner", json.dumps({"project": "p1", "owner": ""}).encode())) as r:
            self.assertEqual(r.status, 200)
        self.assertTrue(srv.projects["p1"].wake.is_set())


if __name__ == "__main__":
    unittest.main()

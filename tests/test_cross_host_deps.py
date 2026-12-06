"""Issue #731（X1）：看板中转跨主机依赖状态 deps_board 完整集成测试。

覆盖范围：
1. 纯函数与协议边界（parse_deps_board / merge_dep_state：陈旧 fail-closed、时间戳胜出、本机 pending 优先、兼容旧 6 参）；
2. 真实上游聚合与下发（waits.board_deps_snapshot / overview._deps_board_payload / _to_worker / queuectl._dep_status_context）：
   同共享盘零写盘、跨形态过滤、多用户权限隔离与撤回清空、单轮 SSH 瞬断防退回旧 done、时钟整分钟换算与 5 分钟保活零抖动、2000 条封顶；
3. 多形态端到端跨主机 after=/afterany=（共享盘 ↔ 独立 SSH ↔ 出站 Agent ↔ Colab 推模式上游）、跨项目成环检测、跨主机 ETA 推演、fit_deps；
4. 陈旧快照 fail-closed（900s 后陈旧 done 不放行、陈旧 failed 仍阻断 after= 且拒放行 afterany= 并与 forecast 一致、24h 内 pending 不误报 missing、本机依赖不受断连影响）；
5. 主备租约门控（SSHLink.put / AgentLink.put 备机拦截）、caps 配置态与快照态等价性；
6. Worker Python 3.8 语法/依赖静态守门与 2500 条规模性能回归。
"""
from __future__ import annotations

import ast
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HERE = os.path.join(ROOT, "tests")
for _p in (ROOT, HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ.setdefault("LABMON_NO_NOTIFY", "1")
os.environ.setdefault("LABMON_NO_KEYCHAIN", "1")
os.environ.setdefault("LABMON_LAN", "off")

from fixtures import add_account, worker_module  # noqa: E402
from labmon import agent as AG  # noqa: E402
from labmon import caps as CP  # noqa: E402
from labmon import config as CF  # noqa: E402
from labmon import ephemeral as EP  # noqa: E402
from labmon import lease as LS  # noqa: E402
from labmon import link as LK  # noqa: E402
from labmon import overview as OV  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon import queuectl as QC  # noqa: E402
from labmon import state as ST  # noqa: E402
from labmon import store as DB  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon import waits as WA  # noqa: E402
from labmon.worker import pure as WP  # noqa: E402


def _make_worker(root: Path, hid: str, *, standalone: bool = True, data_root: Path | None = None,
                 home: Path | None = None):
    """在隔离目录构造真实 Worker（不走真实 GPU/进程扫描，只用本地假快照）。"""
    dr = data_root or (root / f"data_{hid}")
    wh = home or (root / f"home_{hid}")
    loc = dr / ".tmp"
    dr.mkdir(parents=True, exist_ok=True)
    wh.mkdir(parents=True, exist_ok=True)
    loc.mkdir(parents=True, exist_ok=True)
    env = {
        "LABMON_LOCAL": str(loc),
        "LABMON_DATA_ROOT": str(dr),
        "LABMON_STANDALONE": "1" if standalone else "0",
    }
    m = worker_module(wh, **env)
    w = m.Worker(hid, standalone=standalone)
    return m, w, dr, wh


def _reg_project(pid: str, owner: str = "alice") -> None:
    """在当前 LABMON_STATE 下用真实 PJ.put_config 注册项目。"""
    PJ.put_config(pid, f'id = "{pid}"\ntitle = "{pid}"\n', {}, None, owner=owner)


def _make_queue(root: Path, name: str, lines: list[str], project: str = "pa") -> dict:
    """创建一个真实的最小清单目录与 .env/state/logs，返回 worker 队列字典。"""
    qroot = root / "projects" / project / name
    qstate = qroot / "state"
    qlogs = qroot / "logs"
    qroot.mkdir(parents=True, exist_ok=True)
    qstate.mkdir(parents=True, exist_ok=True)
    qlogs.mkdir(parents=True, exist_ok=True)
    qfile = qroot / "jobs.txt"
    qfile.write_text("\n".join(lines) + "\n", encoding="utf-8")
    (qroot / "jobs.env").write_text(f"QUEUE_STATE={qstate}\nQUEUE_LOGS={qlogs}\n", encoding="utf-8")
    return {
        "key": f"{project}:{qroot}:jobs.txt",
        "root": str(qroot),
        "jobs": "jobs.txt",
        "jobs_path": str(qfile),
        "project": project,
        "state": str(qstate),
        "logs": str(qlogs),
        "par": 1,
        "gpus": None,
        "stop": "term",
    }


def _put_usage(hid: str, rows: list[dict], now: float) -> None:
    """经真实 overview._keep_usage 写入 SQLite usage 表（与真实采集 100% 同源）。"""
    OV._keep_usage(ST.state_dir(), hid, rows, now, {})


def _host_entry_from_status(h: dict, st: dict | None, sd: Path, now: float, *,
                            err: str | None = None, prev: dict | None = None,
                            usage: list[dict] | None = None,
                            clock: int | None = None) -> dict:
    """用真实 overview._host_entry 从 worker 状态字典构造主机快照项（Agent/结构化字典格式）。"""
    if st is not None:
        raw: dict | None = {"status": st, "events": [], "usage": list(usage or []), "host_time": now}
        if clock is not None:
            raw["clock"] = int(clock)
    else:
        raw = None
    return OV._host_entry(h, raw, err, False, prev, sd, now)


def _fake_info() -> dict:
    """单机空闲硬件信息（同 worker.measure.host_info 结构，供 Worker.forecast 离线测试用）。"""
    return {
        "gpus": [{"i": 0, "uuid": "GPU-0", "name": "RTX 4090", "total": 24576, "used": 0, "free": 24576, "util": 0}],
        "mem": {"limit": 64.0, "used": 4.0, "anon": 2.0, "src": "cgroup"},
        "cpu": {"quota": 8.0, "src": "cgroup"},
        "nproc": 8,
    }


class DepsBoardPureTest(unittest.TestCase):
    """纯函数 parse_deps_board 与 merge_dep_state 协议边界与陈旧安全语义。"""

    def test_parse_deps_board_fresh_stale_and_expired(self):
        now = 1_760_000_000.0
        raw = {
            "v": 1,
            "t": now - 60,
            "jobs": {
                "pa": {
                    "a": {"s": "d", "h": "srv-a", "t1": now - 120},
                    "b": {"s": "p", "h": "srv-a", "e": now + 600, "st": now - 65, "held": "paused"},
                    "bad": {"s": "unknown"},
                },
            },
            "lanes": [
                {"p": "pa", "h": "srv-a", "jobs": ["b", "c"], "deps": {"c": [["pa", "b"]]}, "par": 1, "held": "paused"},
            ],
        }
        # 新鲜（60s < 900s）
        p1 = WP.parse_deps_board(raw, now)
        self.assertTrue(p1["valid"])
        self.assertFalse(p1["stale"])
        self.assertFalse(p1["expired"])
        self.assertAlmostEqual(p1["t"], now - 60)
        self.assertEqual(p1["jobs"][("pa", "a")]["st"], "done")
        self.assertEqual(p1["jobs"][("pa", "b")]["eta"], now + 600)
        self.assertEqual(p1["jobs"][("pa", "b")]["held"], "paused")
        self.assertNotIn(("pa", "bad"), p1["jobs"])
        self.assertEqual(len(p1["lanes"]), 1)
        self.assertEqual(p1["lanes"][0]["jobs"], ["b", "c"])

        # 陈旧（1200s > 900s 且 < 86400s）
        p2 = WP.parse_deps_board(dict(raw, t=now - 1200), now)
        self.assertTrue(p2["valid"])
        self.assertTrue(p2["stale"])
        self.assertFalse(p2["expired"])
        self.assertIn(("pa", "a"), p2["jobs"])
        self.assertIn(("pa", "b"), p2["jobs"])
        self.assertEqual(len(p2["lanes"]), 1)

        # 超出 24h 上限（90000s > 86400s）：pending 与 lanes 彻底过期丢弃
        p3 = WP.parse_deps_board(dict(raw, t=now - 90000), now)
        self.assertTrue(p3["stale"])
        self.assertTrue(p3["expired"])
        self.assertNotIn(("pa", "b"), p3["jobs"])
        self.assertEqual(p3["lanes"], [])

        # 非法输入安全回退
        p_none = WP.parse_deps_board(None, now)
        self.assertFalse(p_none["valid"])
        self.assertEqual(p_none["jobs"], {})
        p_badv = WP.parse_deps_board({"v": 99, "t": now, "jobs": {"pa": {"a": {"s": "d"}}}}, now)
        self.assertFalse(p_badv["valid"])

    def test_merge_dep_state_compat_and_fail_closed(self):
        now = 1_760_000_000.0
        # 1. 原 6 位置参数向后兼容（queuectl / worker.ops 用法）
        idx_old = WP.merge_dep_state(
            [("pa", "b_ok")], [("pa", "b_fail")], [("pa", "b_pend")],
            [("pa", "d_ok"), ("pa", "b_fail")], [("pa", "d_fail")], [("pa", "d_pend")],
        )
        self.assertEqual(idx_old[("pa", "b_ok")], "done")
        self.assertEqual(idx_old[("pa", "b_fail")], "done")      # 实盘标记盖过旧快照
        self.assertEqual(idx_old[("pa", "d_pend")], "pending")

        # 2. 新鲜 board_jobs 合并 + 时间戳胜出 + 本机 pending 优先 + 同盘 peer 跳过
        board_jobs = {
            ("pa", "r_done"): {"st": "done", "host": "srv-a", "t1": now - 50},
            ("pa", "r_fail"): {"st": "failed", "host": "srv-a", "t1": now - 40},
            ("pa", "r_pend"): {"st": "pending", "host": "colab-1", "eta": now + 300, "st_t": now - 10},
            ("pa", "rerun_fail"): {"st": "failed", "host": "srv-a", "t1": now - 30},  # 更新于本机旧 done
            ("pa", "local_pend"): {"st": "done", "host": "srv-a", "t1": now - 1},     # 本机在跑永远优先
            ("pa", "peer_dup"): {"st": "failed", "host": "srv-b", "t1": now - 5},     # 同盘 peer 跳过
        }
        idx = WP.merge_dep_state(
            None, None, None,
            [("pa", "rerun_fail")], [], [("pa", "local_pend")],
            board_jobs=board_jobs,
            board_t=now - 10,
            board_stale=False,
            local_ts={("pa", "rerun_fail"): now - 300},
            local_marks=set(),
            self_host="ext-1",
            peer_hosts={"srv-b"},
        )
        self.assertEqual(idx[("pa", "r_done")], "done")
        self.assertEqual(idx[("pa", "r_fail")], "failed")
        self.assertEqual(idx[("pa", "r_pend")], "pending")
        self.assertEqual(idx[("pa", "rerun_fail")], "failed")   # 远端新失败盖过本机旧成功
        self.assertEqual(idx[("pa", "local_pend")], "pending")  # 本机 pending 压过远端 done
        self.assertNotIn(("pa", "peer_dup"), idx)               # 同盘 peer 来源跳过

        # 3. board_stale=True 时 fail-closed 语义
        idx_s = WP.merge_dep_state(
            None, None, None, [], [], [],
            board_jobs=board_jobs,
            board_t=now - 1200,
            board_stale=True,
        )
        # 陈旧 done 降级为 stale（绝不放行）
        self.assertEqual(idx_s[("pa", "r_done")], "stale")
        # 陈旧 failed 保留 failed（after= 仍阻断；afterany= 由 Worker.dep_state 结合 stale 拒放行）
        self.assertEqual(idx_s[("pa", "r_fail")], "failed")
        # 陈旧 pending 保留 pending（24h 内不误报 missing）
        self.assertEqual(idx_s[("pa", "r_pend")], "pending")


class BoardDepsSnapshotAndPayloadTest(unittest.TestCase):
    """看板侧 board_deps_snapshot、_deps_board_payload、_to_worker、权限隔离与 caps 等价性。"""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)
        self._old_state = os.environ.get("LABMON_STATE")
        self._old_hosts = os.environ.get("LABMON_HOSTS")
        os.environ["LABMON_STATE"] = str(self.td / "state")
        os.environ["LABMON_HOSTS"] = str(self.td / "hosts.toml")
        ST.state_dir().mkdir(parents=True, exist_ok=True)
        DB.close_all()
        LS.set_marker(True, "test-primary")
        OV._SENT.clear()
        OV._CLOCK.clear()

    def tearDown(self):
        DB.close_all()
        OV._SENT.clear()
        OV._CLOCK.clear()
        if self._old_state is None:
            os.environ.pop("LABMON_STATE", None)
        else:
            os.environ["LABMON_STATE"] = self._old_state
        if self._old_hosts is None:
            os.environ.pop("LABMON_HOSTS", None)
        else:
            os.environ["LABMON_HOSTS"] = self._old_hosts
        self._td.cleanup()

    def test_caps_config_vs_entry_equivalence_for_deps_cross_host(self):
        """配置态 host_caps(cfg) 与快照态 caps_of_entry(_host_entry(cfg)) 对 deps_cross_host 100% 等价。"""
        now = 1_760_000_000.0
        sd = ST.state_dir()
        cfgs = [
            {"id": "srv-a", "ssh": "a@10.0.0.1", "worker_home": "/shared/labmon"},
            {"id": "ext-ssh", "ssh": "u@10.0.0.2", "standalone": True, "data_root": "/work"},
            {"id": "ext-ag", "transport": "agent", "standalone": True, "data_root": "/work"},
            {"id": "priv-bob", "transport": "agent", "standalone": True, "owner": "bob", "users": ["bob"], "data_root": "/work"},
            {"id": "mem-1", "ssh": "m@10.0.0.3", "member_auto": True, "owner": "alice", "worker_home": "/shared/labmon"},
        ]
        for cfg in cfgs:
            c_cfg = CP.host_caps(cfg)
            entry = _host_entry_from_status(cfg, None, sd, now)
            c_ent = CP.caps_of_entry(entry)
            self.assertEqual(c_cfg, c_ent, f"配置态与快照态不一致: {cfg['id']}")
            ok_cfg, _ = CP.supports(c_cfg, "deps_cross_host")
            ok_ent, _ = CP.supports(c_ent, "deps_cross_host")
            self.assertTrue(ok_cfg)
            self.assertEqual(ok_cfg, ok_ent)

        # Colab 推模式临时实例：runner=external，作为下游返回 False 并给出中文原因（可作上游）
        _reg_project("pa", owner="alice")
        EP.push({"host_id": "colab-1", "instance_id": "inst-1", "project": "pa", "accel": "T4",
                 "jobs": [{"id": "pre", "status": "running"}]}, who="alice", t=now)
        ehs, _ = EP.overview_hosts([{"id": "pa", "owner": "alice"}], {}, {}, now)
        self.assertEqual(len(ehs), 1)
        c_col = CP.caps_of_entry(ehs[0])
        ok_col, why_col = CP.supports(c_col, "deps_cross_host")
        self.assertFalse(ok_col)
        self.assertIn("上游", why_col)

    def test_board_deps_snapshot_transient_error_and_queuectl_reuse(self):
        """单轮 SSH 瞬断沿用 prev_snap todo 不退回旧 done；queuectl._dep_status_context 复用同源快照。"""
        now = 1_760_000_000.0
        sd = ST.state_dir()
        h_srv = {"id": "srv-a", "ssh": "a@10.0.0.1", "worker_home": "/shared/labmon"}
        # 在 SQLite 写一条较旧的 done（历史跑过一次）
        _put_usage("srv-a", [{
            "host": "srv-a", "project": "pa", "name": "step1", "rc": "0",
            "t0": now - 7200, "t1": now - 3600, "kind": "queue", "min": 60.0,
        }], now)
        # 上一轮快照里 srv-a 正在重跑 step1（pending）
        prev_st = {
            "t": now - 35,
            "todo": [{"project": "pa", "root": "/r", "queue": "q.txt", "jobs": ["step1"], "deps": {}}],
            "plan": {"lanes": [{"project": "pa", "jobs": [{"name": "step1", "t0": now - 40, "t1": now + 600}]}]},
        }
        prev_snap = {"generated": now - 30, "hosts": [_host_entry_from_status(h_srv, prev_st, sd, now - 30)]}
        # 本轮 srv-a 出现单轮 SSH 瞬断（error != None, status = None, 非 stopped/returned）
        cur_entry = _host_entry_from_status(h_srv, None, sd, now, err="ssh timeout", prev=None)
        cur_snap = {"generated": now, "hosts": [cur_entry]}

        bd = WA.board_deps_snapshot(
            cur_snap,
            prev_snap=prev_snap,
            ephemeral_recs=[],
            t=now,
            since_t=now - OV.USAGE_KEEP_S,
            host_homes={"srv-a": CP.host_caps(h_srv).home},
        )
        # 必须沿用 prev_snap 的 pending，绝不退回 SQLite 里的旧 done！
        ent = bd["jobs"][("pa", "step1")]
        self.assertEqual(ent["st"], "pending")
        self.assertEqual(ent["host"], "srv-a")
        self.assertIsNone(ent["st_t"])  # 状态仍新鲜（35s <= STALE_S），不写 st_t 防签名抖动

        # 当瞬断持续超过 STALE_S（240s）但仍在 DEP_STALE_S（24h）内时，仍沿用 pending 并带 st_t 供下游展示过期分钟数
        bd_stale = WA.board_deps_snapshot(
            cur_snap,
            prev_snap=prev_snap,
            ephemeral_recs=[],
            t=now + 240,
            since_t=now - OV.USAGE_KEEP_S,
            host_homes={"srv-a": CP.host_caps(h_srv).home},
        )
        ent_s = bd_stale["jobs"][("pa", "step1")]
        self.assertEqual(ent_s["st"], "pending")
        self.assertIsNotNone(ent_s["st_t"])

        # 验证 queuectl._dep_status_context 复用了同源 board_deps_snapshot（传真实当前时刻的快照）
        real_now = time.time()
        real_prev = {
            "generated": real_now - 10,
            "hosts": [_host_entry_from_status(h_srv, {
                "t": real_now - 15,
                "todo": [{"project": "pa", "root": "/r", "queue": "q.txt", "jobs": ["step1"], "deps": {}}],
                "plan": {},
            }, sd, real_now - 10)],
        }
        ctx = QC._dep_status_context({"host": "srv-a", "project": "pa", "root": "/r", "jobs": "q.txt"}, real_prev)
        self.assertIn(["pa", "step1"], ctx["board_pending"])
        self.assertNotIn(["pa", "step1"], ctx["board_done"])

    def test_pure_single_shared_cluster_emits_no_deps_board(self):
        """纯单共享盘集群无外部主机/Colab 时 _deps_board_payload 返回 None，零写盘零开销。"""
        now = 1_760_000_000.0
        sd = ST.state_dir()
        h1 = {"id": "srv-a", "ssh": "a@10.0.0.1", "worker_home": "/shared/labmon"}
        h2 = {"id": "srv-b", "ssh": "b@10.0.0.2", "worker_home": "/shared/labmon"}
        snap = {
            "t": now,
            "hosts": [
                _host_entry_from_status(h1, {"t": now - 5, "todo": [{"project": "pa", "jobs": ["j1"], "deps": {}}]}, sd, now),
                _host_entry_from_status(h2, {"t": now - 5, "todo": [{"project": "pa", "jobs": ["j2"], "deps": {"j2": [["pa", "j1"]]}}]}, sd, now),
            ],
        }
        homes = {h["id"]: CP.host_caps(h).home for h in (h1, h2)}
        bd = WA.board_deps_snapshot(snap, t=now, since_t=now - OV.USAGE_KEEP_S, host_homes=homes)
        projects = [{"id": "pa", "owner": "alice"}]
        self.assertIsNone(OV._deps_board_payload(h1, bd, projects, now, snap))
        self.assertIsNone(OV._deps_board_payload(h2, bd, projects, now, snap))

    def test_permission_isolation_revoke_zero_jitter_and_skew(self):
        """多用户权限隔离、撤回清盘、时钟整分钟换算、5 分钟刷新桶防抖。"""
        now = 1_760_000_100.0
        sd = ST.state_dir()
        h_srv = {"id": "srv-a", "ssh": "a@10.0.0.1", "worker_home": "/shared/labmon"}
        h_priv = {"id": "priv-bob", "transport": "agent", "standalone": True, "owner": "bob", "users": ["bob"], "data_root": "/w"}
        add_account("boss", role="admin")
        add_account("alice", role="user")
        add_account("bob", role="user")
        add_account("carol", role="user")
        _reg_project("p_alice", owner="alice")
        _reg_project("p_bob", owner="bob")
        projects = [
            {"id": "p_alice", "owner": "alice"},
            {"id": "p_bob", "owner": "bob"},
        ]
        _put_usage("srv-a", [
            {"host": "srv-a", "project": "p_alice", "name": "secret_job", "rc": "0", "t0": now - 200, "t1": now - 100, "kind": "queue", "min": 1.5},
            {"host": "srv-a", "project": "p_bob", "name": "bob_prep", "rc": "0", "t0": now - 200, "t1": now - 100, "kind": "queue", "min": 1.5},
        ], now)
        snap = {
            "t": now,
            "hosts": [
                _host_entry_from_status(h_srv, {"t": now - 5, "todo": []}, sd, now),
                _host_entry_from_status(h_priv, {
                    "t": now - 5,
                    "todo": [{"project": "p_bob", "jobs": ["bob_train"], "deps": {"bob_train": [["p_bob", "bob_prep"]]}}],
                    "queues": [{"project": "p_bob", "root": "/w/projects/p_bob", "jobs": "q.txt"}],
                }, sd, now),
            ],
        }
        homes = {h["id"]: CP.host_caps(h).home for h in (h_srv, h_priv)}
        bd = WA.board_deps_snapshot(snap, t=now, since_t=now - OV.USAGE_KEEP_S, host_homes=homes)

        # 1. priv-bob 只能看到 p_bob，绝不能泄露 p_alice 的 secret_job
        p1 = OV._deps_board_payload(h_priv, bd, projects, now, snap)
        self.assertIsNotNone(p1)
        self.assertIn("bob_prep", p1["jobs"].get("p_bob", {}))
        self.assertNotIn("p_alice", p1["jobs"])

        # 2. 零抖动：同一 300s 桶内 ±20s skew 抖动 _sig 完全不变；跨 300s 桶后 r 变化触发保活刷新
        OV._CLOCK["priv-bob"] = 18.0
        p2 = OV._deps_board_payload(h_priv, bd, projects, now + 10, snap)
        self.assertEqual(OV._sig(p1), OV._sig(p2))

        p3 = OV._deps_board_payload(h_priv, bd, projects, now + 310, snap)
        self.assertNotEqual(OV._sig(p1), OV._sig(p3))

        # 3. 时钟偏差 >= 60s 时按整分钟 skew_m 换算时间戳
        OV._CLOCK["priv-bob"] = 125.0  # skew_m = round(125/60)*60 = 120s
        p_skew = OV._deps_board_payload(h_priv, bd, projects, now, snap)
        self.assertAlmostEqual(p_skew["t"] - p1["t"], 120.0, delta=0.1)
        self.assertAlmostEqual(p_skew["jobs"]["p_bob"]["bob_prep"]["t1"] - p1["jobs"]["p_bob"]["bob_prep"]["t1"], 120.0, delta=0.1)

        # 4. 权限撤回后（priv-bob 仅保留给 alice，不再对 bob 授权），若之前发过文件，应下发空 jobs 清空远端旧 deps_board.json
        OV._CLOCK.pop("priv-bob", None)
        OV._SENT[("priv-bob", "deps_board.json")] = OV._sig(p1)
        h_revoked = dict(h_priv, owner="carol", users=["carol"])
        p_empty = OV._deps_board_payload(h_revoked, bd, projects, now, snap)
        self.assertIsNotNone(p_empty)
        self.assertEqual(p_empty["jobs"], {})
        self.assertEqual(p_empty["lanes"], [])

    def test_to_worker_emits_deps_board_and_dedups_via_sent_cache(self):
        """真实 overview._to_worker 输出 deps_board.json 到目标机 put，5 分钟同桶去重，跨桶刷新。"""
        now = 1_760_000_100.0
        sd = ST.state_dir()
        h_srv = {"id": "srv-a", "ssh": "a@10.0.0.1", "worker_home": "/shared/labmon"}
        h_ext = {"id": "ext-1", "ssh": "e@10.0.0.2", "standalone": True, "data_root": "/w"}
        _reg_project("pa", owner="alice")
        _put_usage("srv-a", [{"host": "srv-a", "project": "pa", "name": "prep", "rc": "0",
                              "t0": now - 200, "t1": now - 100, "kind": "queue", "min": 1.5}], now)
        snap = {
            "generated": now,
            "hosts": [
                _host_entry_from_status(h_srv, {"t": now - 5, "todo": []}, sd, now),
                _host_entry_from_status(h_ext, {
                    "t": now - 5,
                    "todo": [{"project": "pa", "jobs": ["train"], "deps": {"train": [["pa", "prep"]]}}],
                    "queues": [{"project": "pa", "root": "/w/projects/pa", "jobs": "q.txt"}],
                }, sd, now),
            ],
        }
        homes = {h["id"]: CP.host_caps(h).home for h in (h_srv, h_ext)}
        bd = WA.board_deps_snapshot(snap, t=now, since_t=now - OV.USAGE_KEEP_S, host_homes=homes)
        projects = [{"id": "pa", "owner": "alice", "lanes": []}]
        with mock.patch.object(OV, "user_hosts", return_value=[h_srv, h_ext]):
            _, for_host1 = OV._to_worker(projects, now, {}, snap, board_deps=bd)
            put1 = for_host1(h_ext)
        self.assertIn("deps_board.json", put1)
        self.assertIn("prep", put1["deps_board.json"]["jobs"]["pa"])
        # 模拟首轮成功下发写缓存后，同 300s 桶内签名完全一致
        sig1 = OV._sig(put1["deps_board.json"])
        OV._SENT[("ext-1", "deps_board.json")] = sig1
        with mock.patch.object(OV, "user_hosts", return_value=[h_srv, h_ext]):
            _, for_host2 = OV._to_worker(projects, now + 30, {}, snap, board_deps=bd)
            put2 = for_host2(h_ext)
        self.assertEqual(OV._sig(put2["deps_board.json"]), sig1)
        # 跨 300s 桶后保活刷新改变签名
        with mock.patch.object(OV, "user_hosts", return_value=[h_srv, h_ext]):
            _, for_host3 = OV._to_worker(projects, now + 310, {}, snap, board_deps=bd)
            put3 = for_host3(h_ext)
        self.assertNotEqual(OV._sig(put3["deps_board.json"]), sig1)

    def test_to_worker_preserves_pending_across_multi_round_ssh_timeout_and_hides_dep_last(self):
        """回归 P1 #1：上游重跑期间连续 SSH 超时，实际 _to_worker 下发路径不退回历史 done，且 dep_last 不泄露至 HTTP 视图。"""
        now = 1_760_000_000.0
        sd = ST.state_dir()
        h_srv = {"id": "srv-a", "ssh": "a@10.0.0.1", "worker_home": "/shared/labmon"}
        h_ext = {"id": "ext-1", "ssh": "e@10.0.0.2", "standalone": True, "data_root": "/w"}
        _reg_project("pa", owner="alice")
        _put_usage("srv-a", [{"host": "srv-a", "project": "pa", "name": "step1", "rc": "0",
                              "t0": now - 7200, "t1": now - 3600, "kind": "queue", "min": 60.0}], now)
        # 正常轮：srv-a 正在重跑 step1
        st_ok = {"t": now - 5, "todo": [{"project": "pa", "root": "/r", "queue": "q.txt", "jobs": ["step1"], "deps": {}}], "plan": {}}
        e_ok = _host_entry_from_status(h_srv, st_ok, sd, now, clock=int(now))
        e_ext = _host_entry_from_status(h_ext, {
            "t": now - 5,
            "todo": [{"project": "pa", "jobs": ["downstream"], "deps": {"downstream": [["pa", "step1"]]}}],
            "queues": [{"project": "pa", "root": "/w/projects/pa", "jobs": "q.txt"}],
        }, sd, now)

        # 第 1 轮与第 2 轮连续 SSH 超时（status=None，通过 prev 链继承 dep_last）
        e_to1 = _host_entry_from_status(h_srv, None, sd, now + 30, err="ssh timeout", prev=e_ok)
        e_to2 = _host_entry_from_status(h_srv, None, sd, now + 60, err="ssh timeout", prev=e_to1)
        self.assertIsNone(e_to1["status"])
        self.assertIsNone(e_to2["status"])

        projects = [{"id": "pa", "owner": "alice", "lanes": []}]
        for idx_r, ent_srv in enumerate((e_to1, e_to2), start=1):
            snap_r = {"generated": now + 30 * idx_r, "hosts": [ent_srv, e_ext]}
            with mock.patch.object(OV, "user_hosts", return_value=[h_srv, h_ext]):
                _, for_host = OV._to_worker(projects, now + 30 * idx_r, {}, snap_r)
                put = for_host(h_ext)
            self.assertEqual(put["deps_board.json"]["jobs"]["pa"]["step1"]["s"], "p", f"第 {idx_r} 轮超时误退回 done")

        # HTTP 视图投影（管理员与普通用户）均必须剥离内部字段 dep_last 与 clock_skew
        for adm in (False, True):
            cleaned = U._clean_host(e_to1, own=set(), admin=adm)
            self.assertNotIn("dep_last", cleaned)
            self.assertNotIn("clock_skew", cleaned)

    def test_clock_skew_ahead_normalizes_usage_vs_todo_and_converts_once(self):
        """回归 P1 #2：上游主机时钟快于看板 120s 时，旧 usage 不盖过当前重跑 todo，且下发给目标机只换算一次时钟。"""
        now = 1_760_000_000.0
        sd = ST.state_dir()
        h_srv = {"id": "srv-a", "ssh": "a@10.0.0.1", "worker_home": "/shared/labmon"}
        h_ext = {"id": "ext-1", "ssh": "e@10.0.0.2", "standalone": True, "data_root": "/w"}
        _reg_project("pa", owner="alice")

        # 上游比看板快 +120s：上次实际完成于 60s 前（来源机时钟 t1 = now + 60），当前状态 5s 前（来源机时钟 t = now + 115）且仍在重跑 step1
        st_srv = {
            "t": now + 115,
            "todo": [{"project": "pa", "root": "/r", "queue": "q.txt", "jobs": ["step1"], "deps": {}}],
            "plan": {},
        }
        e_srv = _host_entry_from_status(
            h_srv, st_srv, sd, now, clock=int(now + 120),
            usage=[{"host": "srv-a", "project": "pa", "name": "step1", "rc": "0",
                    "t0": now + 30, "t1": now + 60, "kind": "queue", "min": 0.5}],
        )
        e_ext = _host_entry_from_status(h_ext, {
            "t": now + 175,
            "todo": [{"project": "pa", "jobs": ["downstream"], "deps": {"downstream": [["pa", "step1"]]}}],
            "queues": [{"project": "pa", "root": "/w/projects/pa", "jobs": "q.txt"}],
        }, sd, now, clock=int(now + 180))  # 目标机比看板快 +180s

        snap = {"generated": now, "hosts": [e_srv, e_ext]}
        projects = [{"id": "pa", "owner": "alice", "lanes": []}]
        with mock.patch.object(OV, "user_hosts", return_value=[h_srv, h_ext]):
            _, for_host = OV._to_worker(projects, now, {}, snap)
            put = for_host(h_ext)
        # 绝不能因来源机时钟快 120s 把 60s 前的旧 done 误判成比 5s 前的 todo 更新！
        self.assertEqual(put["deps_board.json"]["jobs"]["pa"]["step1"]["s"], "p")

        # 随后 step1 在真实 10s 前完成（来源机 t1 = now + 110 -> 看板时钟 now - 10），todo 已无 step1
        e_srv2 = _host_entry_from_status(
            h_srv, {"t": now + 118, "todo": [], "plan": {}}, sd, now, clock=int(now + 120),
            usage=[{"host": "srv-a", "project": "pa", "name": "step1", "rc": "0",
                    "t0": now + 90, "t1": now + 110, "kind": "queue", "min": 0.3}],
        )
        snap2 = {"generated": now, "hosts": [e_srv2, e_ext]}
        with mock.patch.object(OV, "user_hosts", return_value=[h_srv, h_ext]):
            _, for_host2 = OV._to_worker(projects, now, {}, snap2)
            put2 = for_host2(h_ext)
        item = put2["deps_board.json"]["jobs"]["pa"]["step1"]
        self.assertEqual(item["s"], "d")
        # 看板时钟 (now - 10) + 目标机整分钟偏移 (+180) = now + 170（绝无 +120 与 +180 双重偏移！）
        self.assertAlmostEqual(item["t1"], round((now - 10) + 180), delta=1.5)


class CrossHostDepsEndToEndTest(unittest.TestCase):
    """多形态端到端跨主机 after=/afterany=、Colab 上游、成环检测、陈旧 fail-closed 与 fit_deps。"""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)
        self._old_state = os.environ.get("LABMON_STATE")
        self._old_hosts = os.environ.get("LABMON_HOSTS")
        os.environ["LABMON_STATE"] = str(self.td / "state")
        os.environ["LABMON_HOSTS"] = str(self.td / "hosts.toml")
        ST.state_dir().mkdir(parents=True, exist_ok=True)
        DB.close_all()
        LS.set_marker(True, "test-primary")
        OV._SENT.clear()
        OV._CLOCK.clear()

    def tearDown(self):
        DB.close_all()
        OV._SENT.clear()
        OV._CLOCK.clear()
        if self._old_state is None:
            os.environ.pop("LABMON_STATE", None)
        else:
            os.environ["LABMON_STATE"] = self._old_state
        if self._old_hosts is None:
            os.environ.pop("LABMON_HOSTS", None)
        else:
            os.environ["LABMON_HOSTS"] = self._old_hosts
        self._td.cleanup()

    def _relay_board(self, hosts_cfg: list[dict], workers: dict, projects: list[dict],
                     now: float, *, prev_snap: dict | None = None,
                     extra_usage: list[dict] | None = None,
                     ephemeral_recs: list[dict] | None = None) -> tuple[dict, dict]:
        """用真实 board_deps_snapshot + _deps_board_payload 模拟看板一轮采集并落盘各机 deps_board.json。"""
        if extra_usage:
            by_h: dict[str, list[dict]] = {}
            for r in extra_usage:
                by_h.setdefault(r["host"], []).append(r)
            for uh, urows in by_h.items():
                _put_usage(uh, urows, now)
        sd = ST.state_dir()
        entries = []
        for h in hosts_cfg:
            hid = h["id"]
            w = workers.get(hid)
            st = json.loads(Path(w.p.status).read_text(encoding="utf-8")) if (w and Path(w.p.status).exists()) else None
            entries.append(_host_entry_from_status(h, st, sd, now))
        snap = {"t": now, "hosts": entries}
        homes = {h["id"]: CP.host_caps(h).home for h in hosts_cfg}
        ep_recs = ephemeral_recs if ephemeral_recs is not None else list(EP._load_all_cached())
        bd = WA.board_deps_snapshot(
            snap, prev_snap=prev_snap, ephemeral_recs=ep_recs,
            t=now, since_t=now - OV.USAGE_KEEP_S, host_homes=homes,
        )
        sent = {}
        for h in hosts_cfg:
            hid = h["id"]
            payload = OV._deps_board_payload(h, bd, projects, now, snap)
            sent[hid] = payload
            w = workers.get(hid)
            if w and payload is not None:
                Path(w.p.deps_board).parent.mkdir(parents=True, exist_ok=True)
                Path(w.p.deps_board).write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        return snap, sent

    def _sync_qlists(self, m, w, qs: list[dict]) -> None:
        for q in qs:
            w.qlists[q["key"]] = (None, [(n, m.hints(c)) for n, c in m.list_jobs(q)])

    def _write_worker_status(self, m, w, qs: list[dict], now: float, *, plan_lanes: list[dict] | None = None):
        """把 worker 当前真实 list_state 写入其 status.json（供看板采集读取）。"""
        self._sync_qlists(m, w, qs)
        w.list_state(qs)
        st = {
            "t": now,
            "caps": sorted(m.CAPS),
            "todo": w.todo,
            "plan": {"lanes": plan_lanes or []},
            "queues": [{"project": q["project"], "root": q["root"], "jobs": q["jobs"]} for q in qs],
        }
        Path(w.p.status).parent.mkdir(parents=True, exist_ok=True)
        Path(w.p.status).write_text(json.dumps(st, ensure_ascii=False), encoding="utf-8")

    def _run_dep_check(self, m, w, qs: list[dict], now: float) -> tuple[dict, dict]:
        """在离线环境中对 Worker 执行 dep_state + prep + forecast + dep_block，返回 (blocks, plan_map)。"""
        self._sync_qlists(m, w, qs)
        w.info = _fake_info()
        w.reload_hist()
        w.dep_state(qs, now)
        reqs = []
        blocks = {}
        for q in qs:
            todo = m.next_jobs(q, [])
            if not todo:
                continue
            r = w.prep(m.queue_req(q, todo[0]), now, {})
            reqs.append(r)
        # 跑一次 forecast 填充 self.ends 与 self.plan
        w.forecast(qs, reqs, {}, now, w.policy())
        plan_map = {}
        for ln in (w.plan or {}).get("lanes") or []:
            for j in ln.get("jobs") or []:
                plan_map[(ln["project"], j["name"])] = j
        for r in reqs:
            blocks[r["name"]] = w.dep_block(r, now)
        return blocks, plan_map

    def test_shared_and_standalone_bidirectional_after_eta_and_pause(self):
        """共享盘 srv-a ↔ 独立 SSH ext-1 双向 after=：暂停透传、ETA 推演、完赛放行与反向依赖。"""
        now = 1_760_000_000.0
        shared_home = self.td / "shared_home"
        m_a, w_a, dr_a, _ = _make_worker(self.td, "srv-a", standalone=False, home=shared_home)
        m_e, w_e, dr_e, _ = _make_worker(self.td, "ext-1", standalone=True)
        hosts_cfg = [
            {"id": "srv-a", "ssh": "a@10.0.0.1", "worker_home": str(shared_home)},
            {"id": "ext-1", "ssh": "e@10.0.0.2", "standalone": True, "data_root": str(dr_e)},
        ]
        projects = [{"id": "pa", "owner": "alice"}]

        qa = _make_queue(dr_a, "qa", ["prep|echo ok   # gpus=0 est_min=10", "eval|echo ok   # gpus=0 after=train"])
        qe = _make_queue(dr_e, "qe", ["train|echo ok   # gpus=0 est_min=20 after=prep"])

        # 阶段 1：srv-a 上 prep 所在清单暂停，ext-1 等 prep 应显示暂停提示
        Path(qa["state"], "paused").write_text("", encoding="utf-8")
        self._write_worker_status(m_a, w_a, [qa], now)
        self._write_worker_status(m_e, w_e, [qe], now)

        snap1, sent1 = self._relay_board(hosts_cfg, {"srv-a": w_a, "ext-1": w_e}, projects, now)
        self.assertIn("deps1", m_a.CAPS)
        self.assertIn("prep", sent1["ext-1"]["jobs"].get("pa", {}))
        self.assertEqual(sent1["ext-1"]["jobs"]["pa"]["prep"]["held"], "paused")

        blocks_e, _ = self._run_dep_check(m_e, w_e, [qe], now)
        self.assertEqual(blocks_e["train"][0], "wait")
        self.assertIn("暂停中", blocks_e["train"][1])

        # 阶段 2：解除暂停，srv-a 给出 prep 预计结束时刻 -> ext-1 推演与等待文案带 ETA
        os.remove(Path(qa["state"], "paused"))
        now += 30
        prep_eta = now + 600
        self._write_worker_status(
            m_a, w_a, [qa], now,
            plan_lanes=[{"project": "pa", "root": qa["root"], "queue": qa["jobs"],
                         "jobs": [{"name": "prep", "t0": now, "t1": prep_eta}]}],
        )
        snap2, _ = self._relay_board(hosts_cfg, {"srv-a": w_a, "ext-1": w_e}, projects, now, prev_snap=snap1)

        blocks_e2, plan_e2 = self._run_dep_check(m_e, w_e, [qe], now)
        self.assertEqual(blocks_e2["train"][0], "wait")
        self.assertIn("预计", blocks_e2["train"][1])
        self.assertGreaterEqual(plan_e2[("pa", "train")]["t0"], prep_eta - 60)

        # 阶段 3：srv-a 跑完 prep（写 .done 与 usage）-> 看板中转后 ext-1 放行 train！
        now += 610
        Path(qa["state"], "prep.done").write_text("", encoding="utf-8")
        self._write_worker_status(m_a, w_a, [qa], now)
        snap3, _ = self._relay_board(
            hosts_cfg, {"srv-a": w_a, "ext-1": w_e}, projects, now, prev_snap=snap2,
            extra_usage=[{"host": "srv-a", "project": "pa", "name": "prep", "rc": "0",
                          "t0": now - 600, "t1": now - 5, "kind": "queue", "min": 10.0}],
        )
        blocks_e3, _ = self._run_dep_check(m_e, w_e, [qe], now)
        self.assertIsNone(blocks_e3["train"])  # 放行！

        # 阶段 4：反向：srv-a 上 eval 等 ext-1 的 train -> 未完阻断，train 完赛后 srv-a 放行 eval
        blocks_a1, _ = self._run_dep_check(m_a, w_a, [qa], now)
        self.assertEqual(blocks_a1["eval"][0], "wait")

        now += 300
        Path(qe["state"], "train.done").write_text("", encoding="utf-8")
        self._write_worker_status(m_e, w_e, [qe], now)
        self._relay_board(
            hosts_cfg, {"srv-a": w_a, "ext-1": w_e}, projects, now, prev_snap=snap3,
            extra_usage=[{"host": "ext-1", "project": "pa", "name": "train", "rc": "0",
                          "t0": now - 250, "t1": now - 5, "kind": "queue", "min": 4.0}],
        )
        blocks_a2, _ = self._run_dep_check(m_a, w_a, [qa], now)
        self.assertIsNone(blocks_a2["eval"])  # 反向放行！

    def test_agent_link_delivery_failed_retry_afterany_and_colab_upstream(self):
        """出站 Agent 下发（真实 AgentLink.put + agent.sync）、上游失败/重跑/afterany= 与 Colab 推模式上游。"""
        now = 1_760_000_000.0
        m_e, w_e, dr_e, _ = _make_worker(self.td, "ext-1", standalone=True)
        m_g, w_g, dr_g, _ = _make_worker(self.td, "ag-1", standalone=True)
        hosts_cfg = [
            {"id": "ext-1", "ssh": "e@10.0.0.2", "standalone": True, "data_root": str(dr_e)},
            {"id": "ag-1", "transport": "agent", "standalone": True, "data_root": str(dr_g)},
        ]
        projects = [{"id": "pa", "owner": "alice"}]

        qe = _make_queue(dr_e, "qe", ["bad_prep|false   # gpus=0"])
        qg1 = _make_queue(dr_g, "qg1", ["use_ok|echo ok   # gpus=0 after=bad_prep"])
        qg2 = _make_queue(dr_g, "qg2", ["use_any|echo ok   # gpus=0 afterany=bad_prep"])
        qg3 = _make_queue(dr_g, "qg3", ["use_col|echo ok   # gpus=0 after=colab_pre"])

        # 1. Colab 推模式上报 colab_pre 在跑；ext-1 上 bad_prep 失败
        _reg_project("pa", owner="alice")
        EP.push({"host_id": "colab-1", "instance_id": "inst-1", "project": "pa", "accel": "T4",
                 "jobs": [{"id": "colab_pre", "status": "running", "est_min": 15}]}, who="alice", t=now)
        Path(qe["state"], "bad_prep.failed").write_text("rc=1\n", encoding="utf-8")
        self._write_worker_status(m_e, w_e, [qe], now)
        self._write_worker_status(m_g, w_g, [qg1, qg2, qg3], now)

        snap, sent = self._relay_board(
            hosts_cfg, {"ext-1": w_e, "ag-1": w_g}, projects, now,
            extra_usage=[{"host": "ext-1", "project": "pa", "name": "bad_prep", "rc": "1",
                          "t0": now - 100, "t1": now - 10, "kind": "queue", "min": 1.5}],
        )
        # 写入临时 hosts.toml 使真实 AG.sync 认得 ag-1
        Path(os.environ["LABMON_HOSTS"]).write_text(
            f'[[hosts]]\nid = "ag-1"\ntransport = "agent"\nstandalone = true\ndata_root = "{dr_g}"\n',
            encoding="utf-8",
        )
        # 经真实 AgentLink.put + agent.sync 把 deps_board.json 投递给 ag-1
        ag_link = LK.link_for(hosts_cfg[1])
        self.assertIsInstance(ag_link, LK.AgentLink)
        ag_link.put({"deps_board.json": sent["ag-1"]}, now=False)
        resp, _, _ = AG.sync("ag-1", {"status": json.loads(Path(w_g.p.status).read_text(encoding="utf-8"))}, t=now)
        self.assertIn("deps_board.json", resp["put"])
        Path(w_g.p.deps_board).parent.mkdir(parents=True, exist_ok=True)
        Path(w_g.p.deps_board).write_text(json.dumps(resp["put"]["deps_board.json"], ensure_ascii=False), encoding="utf-8")

        blocks, _ = self._run_dep_check(m_g, w_g, [qg1, qg2, qg3], now)
        self.assertEqual(blocks["use_ok"][0], "failed")     # bad_prep 失败阻断 after=
        self.assertIsNone(blocks["use_any"])                # bad_prep 失败放行 afterany=
        self.assertEqual(blocks["use_col"][0], "wait")      # colab_pre 在跑等待

        # 2. Colab 上报 colab_pre 失败 -> use_col 立即阻断；再重跑成功 -> use_col 放行
        now += 60
        EP.push({"host_id": "colab-1", "instance_id": "inst-1", "project": "pa", "accel": "T4",
                 "jobs": [{"id": "colab_pre", "status": "failed", "rc": 1, "end_ts": now - 2}]}, who="alice", t=now)
        self._relay_board(hosts_cfg, {"ext-1": w_e, "ag-1": w_g}, projects, now, prev_snap=snap)
        blocks2, _ = self._run_dep_check(m_g, w_g, [qg3], now)
        self.assertEqual(blocks2["use_col"][0], "failed")

        now += 60
        EP.push({"host_id": "colab-1", "instance_id": "inst-1", "project": "pa", "accel": "T4",
                 "jobs": [{"id": "colab_pre", "status": "done", "rc": 0, "end_ts": now - 2}]}, who="alice", t=now)
        # 同时 ext-1 删掉 .failed 重跑 bad_prep（进 todo pending 覆盖旧 failed）
        os.remove(Path(qe["state"], "bad_prep.failed"))
        self._write_worker_status(m_e, w_e, [qe], now)
        self._relay_board(hosts_cfg, {"ext-1": w_e, "ag-1": w_g}, projects, now, prev_snap=snap)
        blocks3, _ = self._run_dep_check(m_g, w_g, [qg1, qg3], now)
        self.assertEqual(blocks3["use_ok"][0], "wait")      # 重跑 pending 覆盖旧 failed，切回等待
        self.assertIsNone(blocks3["use_col"])               # colab_pre 成功放行！

    def test_cross_project_cross_host_cycle_detection(self):
        """跨项目跨主机成环（ext-1 pa/A 等 pb/B，srv-a pb/B 等 pa/A）经 deps_board.lanes 双方判 cycle。"""
        now = 1_760_000_000.0
        shared_home = self.td / "shared_home"
        m_a, w_a, dr_a, _ = _make_worker(self.td, "srv-a", standalone=False, home=shared_home)
        m_e, w_e, dr_e, _ = _make_worker(self.td, "ext-1", standalone=True)
        hosts_cfg = [
            {"id": "srv-a", "ssh": "a@10.0.0.1", "worker_home": str(shared_home)},
            {"id": "ext-1", "ssh": "e@10.0.0.2", "standalone": True, "data_root": str(dr_e)},
        ]
        projects = [{"id": "pa", "owner": "alice"}, {"id": "pb", "owner": "alice"}]

        qa = _make_queue(dr_a, "qb", ["B|echo ok   # gpus=0 after=pa/A"], project="pb")
        qe = _make_queue(dr_e, "qa", ["A|echo ok   # gpus=0 after=pb/B"], project="pa")
        self._write_worker_status(m_a, w_a, [qa], now)
        self._write_worker_status(m_e, w_e, [qe], now)

        self._relay_board(hosts_cfg, {"srv-a": w_a, "ext-1": w_e}, projects, now)
        blocks_a, _ = self._run_dep_check(m_a, w_a, [qa], now)
        blocks_e, _ = self._run_dep_check(m_e, w_e, [qe], now)
        self.assertEqual(blocks_a["B"][0], "cycle")
        self.assertEqual(blocks_e["A"][0], "cycle")

    def test_stale_deps_board_fail_closed_forecast_consistency_and_local_unaffected(self):
        """看板失联超过 900s：陈旧 done/afterany 均拒放行且与 forecast 一致；本机同机依赖照常放行；恢复后立放。"""
        now = 1_760_000_000.0
        m_e, w_e, dr_e, _ = _make_worker(self.td, "ext-1", standalone=True)
        q_done = _make_queue(dr_e, "q1", ["w_done|echo ok   # gpus=0 after=r_done"])
        q_fail = _make_queue(dr_e, "q2", ["w_fail|echo ok   # gpus=0 after=r_fail"])
        q_any = _make_queue(dr_e, "q3", ["w_any|echo ok   # gpus=0 afterany=r_fail"])
        q_pend = _make_queue(dr_e, "q4", ["w_pend|echo ok   # gpus=0 after=r_pend"])
        q_loc = _make_queue(dr_e, "q5", ["loc_a|echo ok   # gpus=0", "loc_b|echo ok   # gpus=0 after=loc_a"])
        Path(q_loc["state"], "loc_a.done").write_text("", encoding="utf-8")

        # 写入一份 1200s 前（> 900s 陈旧）的 deps_board.json
        stale_board = {
            "v": 1,
            "t": now - 1200,
            "r": int((now - 1200) // 300),
            "jobs": {
                "pa": {
                    "r_done": {"s": "d", "h": "srv-a", "t1": now - 1500},
                    "r_fail": {"s": "f", "h": "srv-a", "t1": now - 1500},
                    "r_pend": {"s": "p", "h": "srv-a", "e": now + 300, "st": now - 1210},
                },
            },
            "lanes": [],
        }
        Path(w_e.p.deps_board).parent.mkdir(parents=True, exist_ok=True)
        Path(w_e.p.deps_board).write_text(json.dumps(stale_board), encoding="utf-8")

        qs = [q_done, q_fail, q_any, q_pend, q_loc]
        blocks, plan_map = self._run_dep_check(m_e, w_e, qs, now)
        # 1. 陈旧 done 降级 stale：不放行，dep="wait" 且说明看板依赖状态已未更新
        self.assertEqual(blocks["w_done"][0], "wait")
        self.assertIn("未更新", blocks["w_done"][1])
        # 2. 陈旧 failed 对 after= 仍阻断 failed
        self.assertEqual(blocks["w_fail"][0], "failed")
        # 3. 陈旧 failed 对 afterany= 拒放行，且 forecast 也不应把它排成立刻开跑（必须一致！）
        self.assertEqual(blocks["w_any"][0], "wait")
        self.assertIn("未更新", blocks["w_any"][1])
        self.assertIsNone((plan_map.get(("pa", "w_any")) or {}).get("t0"))
        # 4. 陈旧 pending 在 24h 内保持 wait 附未更新提示，不误报 missing
        self.assertEqual(blocks["w_pend"][0], "wait")
        self.assertIn("未更新", blocks["w_pend"][1])
        # 5. 本机同机依赖完全不受看板断连影响
        self.assertIsNone(blocks["loc_b"])

        # 6. 看板恢复刷新（t = now - 5）：w_done 与 w_any 下一轮立刻放行
        fresh_board = dict(stale_board, t=now - 5, r=int(now // 300))
        Path(w_e.p.deps_board).write_text(json.dumps(fresh_board), encoding="utf-8")
        blocks_ok, _ = self._run_dep_check(m_e, w_e, [q_done, q_any], now)
        self.assertIsNone(blocks_ok["w_done"])
        self.assertIsNone(blocks_ok["w_any"])

        # 7. 容器重启缺失 deps_board.json 时 DEP_MISS_S 内为 wait，不立报 missing
        os.remove(w_e.p.deps_board)
        w_e.dep_miss.clear()
        blocks_miss, _ = self._run_dep_check(m_e, w_e, [q_done], now)
        self.assertEqual(blocks_miss["w_done"][0], "wait")

    def test_stale_external_failed_overriding_local_done_blocks_afterany_and_forecast(self):
        """回归 P1 #3：本地历史保留旧 done，陈旧外部快照记录更新的 failed 覆盖后，afterany= 与 forecast 同样拒放行。"""
        now = 1_760_000_000.0
        m_e, w_e, dr_e, _ = _make_worker(self.td, "ext-1", standalone=True)
        # 本地 usage.jsonl 记录 pa/up 在 1 小时前曾跑成功
        Path(w_e.p.usage).parent.mkdir(parents=True, exist_ok=True)
        m_e.append_jsonl(w_e.p.usage, {
            "host": "ext-1", "project": "pa", "name": "up", "rc": "0", "kind": "queue",
            "t0": now - 4000, "t1": now - 3600, "min": 6.0, "gpus": [],
            "root": str(dr_e / "projects/pa/old"), "queue": "q.txt",
        })
        q_ok = _make_queue(dr_e, "q_ok", ["w_ok|echo ok   # gpus=0 after=up"])
        q_any = _make_queue(dr_e, "q_any", ["w_any|echo ok   # gpus=0 afterany=up"])

        # 陈旧外部快照（1200s 前 > 900s）记录 srv-a 上更新的失败（t1 = now - 1500 > now - 3600）
        stale_board = {
            "v": 1, "t": now - 1200, "r": int((now - 1200) // 300),
            "jobs": {"pa": {"up": {"s": "f", "h": "srv-a", "t1": now - 1500}}},
            "lanes": [],
        }
        Path(w_e.p.deps_board).parent.mkdir(parents=True, exist_ok=True)
        Path(w_e.p.deps_board).write_text(json.dumps(stale_board), encoding="utf-8")

        blocks, plan_map = self._run_dep_check(m_e, w_e, [q_ok, q_any], now)
        self.assertEqual(w_e.dep_idx.get(("pa", "up")), "failed")
        self.assertIn(("pa", "up"), w_e.dep_board_stale)
        self.assertEqual(blocks["w_ok"][0], "failed")        # after= 仍按失败阻断
        self.assertEqual(blocks["w_any"][0], "wait")         # afterany= 绝不能依据陈旧外部失败放行
        self.assertIn("未更新", blocks["w_any"][1])
        self.assertIsNone((plan_map.get(("pa", "w_any")) or {}).get("t0"))  # forecast 同步不排

    def test_upstream_only_host_populates_dep_board_lanes_and_dep_waiters_cross_project(self):
        """回归 P2 #4：本机仅含无依赖上游任务时，dep_state 不提前清空 dep_board_lanes，dep_waiters 识别同项目与跨项目远程等待者。"""
        now = 1_760_000_000.0
        shared_home = self.td / "shared_home"
        m_a, w_a, dr_a, _ = _make_worker(self.td, "srv-a", standalone=False, home=shared_home)
        m_e, w_e, dr_e, _ = _make_worker(self.td, "ext-1", standalone=True)
        hosts_cfg = [
            {"id": "srv-a", "ssh": "a@10.0.0.1", "worker_home": str(shared_home)},
            {"id": "ext-1", "ssh": "e@10.0.0.2", "standalone": True, "data_root": str(dr_e)},
        ]
        projects = [{"id": "pa", "owner": "alice"}, {"id": "pb", "owner": "alice"}]

        # ext-1 只有无依赖的上游任务 up
        qe = _make_queue(dr_e, "qe", ["up|echo ok   # gpus=0 est_min=10"], project="pa")
        # srv-a 有同项目 down_same 与跨项目 pb/down_other 依赖 pa/up
        qa1 = _make_queue(dr_a, "qa1", ["down_same|echo ok   # gpus=0 after=up"], project="pa")
        qa2 = _make_queue(dr_a, "qa2", ["down_other|echo ok   # gpus=0 after=pa/up"], project="pb")
        self._write_worker_status(m_e, w_e, [qe], now)
        self._write_worker_status(m_a, w_a, [qa1, qa2], now)

        _, sent = self._relay_board(hosts_cfg, {"srv-a": w_a, "ext-1": w_e}, projects, now)
        # 看板给 ext-1 的 deps_board.json 应双向包含同项目与跨项目等待车道
        lane_projs = {ln["p"] for ln in sent["ext-1"]["lanes"]}
        self.assertEqual(lane_projs, {"pa", "pb"})

        self._sync_qlists(m_e, w_e, [qe])
        w_e.dep_state([qe], now)
        self.assertTrue(w_e.dep_board_lanes)
        waiters = w_e.dep_waiters()
        self.assertIn(("pa", "up"), waiters)
        self.assertIn(("pa", "down_same"), waiters[("pa", "up")])
        self.assertIn(("pb", "down_other"), waiters[("pa", "up")])

    def test_fit_deps_consumes_deps_board(self):
        """fit_deps 能通过 w.p.deps_board 正确识别跨主机前置满足与等待。"""
        now = 1_760_000_000.0
        m_e, w_e, dr_e, _ = _make_worker(self.td, "ext-1", standalone=True)
        q = _make_queue(dr_e, "qf", ["go|echo ok   # gpus=0 after=r_done", "hold|echo ok   # gpus=0 after=r_pend"])
        Path(w_e.p.deps_board).parent.mkdir(parents=True, exist_ok=True)
        Path(w_e.p.deps_board).write_text(json.dumps({
            "v": 1, "t": now - 5, "r": int(now // 300),
            "jobs": {
                "pa": {
                    "r_done": {"s": "d", "h": "srv-a", "t1": now - 60},
                    "r_pend": {"s": "p", "h": "srv-a", "e": now + 600},
                },
            },
            "lanes": [],
        }), encoding="utf-8")
        rows = m_e.list_jobs(q)
        fw = m_e.fit_deps(w_e.p, q, rows, [], now)
        req_go = m_e.queue_req(q, m_e.job_of(rows[0][0], rows[0][1]))
        req_hold = m_e.queue_req(q, m_e.job_of(rows[1][0], rows[1][1]))
        self.assertIsNone(fw.dep_block(req_go, now))
        blk = fw.dep_block(req_hold, now)
        self.assertIsNotNone(blk)
        self.assertEqual(blk[0], "wait")


class DepsLeaseGateTest(unittest.TestCase):
    """主备租约门控：备用看板严禁经 SSHLink.put / AgentLink.put 写远端文件。"""

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.td = Path(self._td.name)
        self._old_state = os.environ.get("LABMON_STATE")
        os.environ["LABMON_STATE"] = str(self.td / "state")
        ST.state_dir().mkdir(parents=True, exist_ok=True)
        DB.close_all()

    def tearDown(self):
        LS.set_marker(True, "restore")
        DB.close_all()
        if self._old_state is None:
            os.environ.pop("LABMON_STATE", None)
        else:
            os.environ["LABMON_STATE"] = self._old_state
        self._td.cleanup()

    def test_standby_blocks_ssh_and_agent_link_put(self):
        LS.set_marker(False, "这台看板服务是备用")
        h_ssh = {"id": "ext-1", "ssh": "u@10.0.0.2", "standalone": True, "data_root": "/w"}
        h_ag = {"id": "ag-1", "transport": "agent", "standalone": True, "data_root": "/w"}
        with self.assertRaises(CF.ConfigError):
            LK.link_for(h_ssh).put({"deps_board.json": {"v": 1, "t": 1, "jobs": {}}})
        with self.assertRaises(CF.ConfigError):
            LK.link_for(h_ag).put({"deps_board.json": {"v": 1, "t": 1, "jobs": {}}})


class WorkerPy38AndPerfTest(unittest.TestCase):
    """Worker Python 3.8 语法/纯标准库静态守门，以及 2500 条跨主机任务性能回归。"""

    def test_worker_python38_compatibility_and_no_labmon_imports(self):
        worker_dir = Path(ROOT) / "labmon" / "worker"
        files = sorted(worker_dir.glob("*.py")) + [Path(ROOT) / "labmon" / "labmon_worker.py"]
        for fp in files:
            src = fp.read_text(encoding="utf-8")
            tree = ast.parse(src, filename=str(fp))
            for node in ast.walk(tree):
                if hasattr(ast, "Match") and isinstance(node, ast.Match):
                    self.fail(f"{fp.name} 使用了 Python 3.10+ match 语法")
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    ann_nodes = [a.annotation for a in node.args.args + node.args.kwonlyargs if a.annotation]
                    if node.returns:
                        ann_nodes.append(node.returns)
                    for ann in ann_nodes:
                        for sub in ast.walk(ann):
                            if isinstance(sub, ast.BinOp) and isinstance(sub.op, ast.BitOr):
                                self.fail(f"{fp.name}:{node.lineno} 注解含 Python 3.10+ 联合类型 '|'")
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        self.assertFalse(alias.name.startswith("labmon"), f"{fp.name} 导入了 {alias.name}")
                elif isinstance(node, ast.ImportFrom):
                    if node.level == 0 and (node.module or "").startswith("labmon"):
                        self.fail(f"{fp.name} 导入了 {node.module}")

    def test_perf_and_cap_with_2500_cross_host_jobs(self):
        """2500 条跨主机任务 + 50 条活跃车道下聚合、裁剪与 worker 消费均高效且严守 DEPS_BOARD_MAX 封顶。"""
        with tempfile.TemporaryDirectory() as td_s:
            td = Path(td_s)
            old_state = os.environ.get("LABMON_STATE")
            os.environ["LABMON_STATE"] = str(td / "state")
            ST.state_dir().mkdir(parents=True, exist_ok=True)
            DB.close_all()
            try:
                now = 1_760_000_000.0
                sd = ST.state_dir()
                rows = [
                    {"host": "srv-a", "project": "pa", "name": f"job_{i}", "rc": "0" if i % 7 else "1",
                     "t0": now - 5000 + i, "t1": now - 4000 + i, "kind": "queue", "min": 1.0}
                    for i in range(2500)
                ]
                _put_usage("srv-a", rows, now)
                todo_a = [
                    {"project": "pa", "root": f"/r/{k}", "queue": "q.txt",
                     "jobs": [f"live_{k}_{j}" for j in range(4)], "deps": {}}
                    for k in range(50)
                ]
                h_srv = {"id": "srv-a", "ssh": "a@10.0.0.1", "worker_home": "/shared/labmon"}
                h_ext = {"id": "ext-1", "ssh": "e@10.0.0.2", "standalone": True, "data_root": str(td / "ext")}
                snap = {
                    "t": now,
                    "hosts": [
                        _host_entry_from_status(h_srv, {"t": now - 5, "todo": todo_a, "plan": {}}, sd, now),
                        _host_entry_from_status(h_ext, {
                            "t": now - 5,
                            "todo": [{"project": "pa", "jobs": ["wait_end"], "deps": {"wait_end": [["pa", "job_2499"]]}}],
                            "queues": [{"project": "pa", "root": str(td / "ext"), "jobs": "q.txt"}],
                        }, sd, now),
                    ],
                }
                homes = {h["id"]: CP.host_caps(h).home for h in (h_srv, h_ext)}
                projects = [{"id": "pa", "owner": "alice"}]

                t0 = time.perf_counter()
                bd = WA.board_deps_snapshot(snap, t=now, since_t=now - OV.USAGE_KEEP_S, host_homes=homes)
                t1 = time.perf_counter()
                payload = OV._deps_board_payload(h_ext, bd, projects, now, snap)
                t2 = time.perf_counter()

                self.assertIsNotNone(payload)
                total_jobs = sum(len(v) for v in payload["jobs"].values())
                self.assertLessEqual(total_jobs, WP.DEPS_BOARD_MAX)
                # 活跃 pending 必须优先保留，不被历史完赛挤掉
                self.assertIn("live_0_0", payload["jobs"].get("pa", {}))
                self.assertIn("job_2499", payload["jobs"].get("pa", {}))

                m_e, w_e, dr_e, _ = _make_worker(td, "ext-1", standalone=True)
                q_wait = _make_queue(dr_e, "qw", ["wait_end|echo ok   # gpus=0 after=job_2499"])
                w_e.qlists[q_wait["key"]] = (None, [(n, m_e.hints(c)) for n, c in m_e.list_jobs(q_wait)])
                Path(w_e.p.deps_board).parent.mkdir(parents=True, exist_ok=True)
                Path(w_e.p.deps_board).write_text(json.dumps(payload), encoding="utf-8")
                t3 = time.perf_counter()
                w_e.dep_state([q_wait], now)
                t4 = time.perf_counter()

                self.assertEqual(w_e.dep_idx.get(("pa", "job_2499")), "failed")
                self.assertEqual(w_e.dep_idx.get(("pa", "job_2498")), "done")
                self.assertLess(t1 - t0, 2.0, f"board_deps_snapshot 过慢: {(t1 - t0)*1000:.1f}ms")
                self.assertLess(t2 - t1, 1.0, f"_deps_board_payload 过慢: {(t2 - t1)*1000:.1f}ms")
                self.assertLess(t4 - t3, 1.0, f"Worker.dep_state 过慢: {(t4 - t3)*1000:.1f}ms")
            finally:
                DB.close_all()
                if old_state is None:
                    os.environ.pop("LABMON_STATE", None)
                else:
                    os.environ["LABMON_STATE"] = old_state


if __name__ == "__main__":
    unittest.main()

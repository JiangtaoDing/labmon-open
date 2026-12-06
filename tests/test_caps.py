"""主机能力模型 labmon/caps.py 单测、CAP_PROFILES 矩阵元测试与真实上游等价集成断言（#690 U1 / #704）。"""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from labmon import agent as AG
from labmon import borrow as BR
from labmon import caps as CP
from labmon import config as CF
from labmon import ephemeral as EP
from labmon import overview as OV
from labmon import projects as PJ

T0 = 1765000000.0

# 显式能力矩阵期望：CAP_PROFILES 的 10 个档案 × FEATURE_NEEDS 全部 24 项功能。
# 元测试强制要求：新增 FEATURE_NEEDS 项或新增 CAP_PROFILES 档案都必须在此表补全期望，防遗漏。
EXPECTED_MATRIX: dict[str, dict[str, bool]] = {
    "queue": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": True, "colab_ephemeral": False,
    },
    "deps_local": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": True, "colab_ephemeral": False,
    },
    "deps_cross_host": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": False, "personal_agent_mac": False, "personal_agent_win": False,
        "leased_other": False, "pool_member": True, "colab_ephemeral": False,
    },
    "needs_local": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": True, "colab_ephemeral": False,
    },
    "gang_local": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": True, "colab_ephemeral": False,
    },
    "gang_cross_host": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": False, "personal_agent_mac": False, "personal_agent_win": False,
        "leased_other": False, "pool_member": False, "colab_ephemeral": False,
    },
    "pool_claim": {
        "scm_self": True, "member_auto": False, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": False, "personal_agent_mac": False, "personal_agent_win": False,
        "leased_other": False, "pool_member": True, "colab_ephemeral": False,
    },
    "pool_join": {
        "scm_self": True, "member_auto": False, "guest_borrow": False, "swap_borrow": False,
        "pub_standalone_ssh": False, "personal_agent_mac": False, "personal_agent_win": False,
        "leased_other": False, "pool_member": True, "colab_ephemeral": False,
    },
    "pause": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": True, "colab_ephemeral": False,
    },
    "job_kill": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": True, "colab_ephemeral": False,
    },
    "job_retry": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": True, "colab_ephemeral": False,
    },
    "job_log": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": True, "colab_ephemeral": False,
    },
    "admit_resource": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": True, "colab_ephemeral": False,
    },
    "deadline_admit": {
        "scm_self": False, "member_auto": False, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": False, "personal_agent_mac": False, "personal_agent_win": False,
        "leased_other": True, "pool_member": False, "colab_ephemeral": False,
    },
    "fair_share": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": False, "personal_agent_mac": False, "personal_agent_win": False,
        "leased_other": False, "pool_member": True, "colab_ephemeral": False,
    },
    "platform_renew": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": False, "personal_agent_mac": False, "personal_agent_win": False,
        "leased_other": False, "pool_member": True, "colab_ephemeral": False,
    },
    "lease_remind": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": False, "personal_agent_mac": False, "personal_agent_win": False,
        "leased_other": True, "pool_member": True, "colab_ephemeral": True,
    },
    "keepalive": {
        "scm_self": True, "member_auto": False, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": False, "personal_agent_mac": False, "personal_agent_win": False,
        "leased_other": False, "pool_member": True, "colab_ephemeral": False,
    },
    "disk_scan_shared": {
        "scm_self": True, "member_auto": False, "guest_borrow": False, "swap_borrow": True,
        "pub_standalone_ssh": False, "personal_agent_mac": False, "personal_agent_win": False,
        "leased_other": False, "pool_member": True, "colab_ephemeral": False,
    },
    "disk_scan_work": {
        "scm_self": False, "member_auto": False, "guest_borrow": False, "swap_borrow": False,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": False, "colab_ephemeral": False,
    },
    "worker_ctrl": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": True, "colab_ephemeral": False,
    },
    "compute_scope": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": True, "colab_ephemeral": False,
    },
    "fleet_usage": {
        "scm_self": True, "member_auto": False, "guest_borrow": False, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": False, "personal_agent_win": False,
        "leased_other": True, "pool_member": True, "colab_ephemeral": False,
    },
    "task_env": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": True, "colab_ephemeral": True,
    },
    "gpu_idle_tight": {
        "scm_self": False, "member_auto": False, "guest_borrow": False, "swap_borrow": False,
        "pub_standalone_ssh": False, "personal_agent_mac": False, "personal_agent_win": False,
        "leased_other": False, "pool_member": False, "colab_ephemeral": True,
    },
}


class HostCapsTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state"
        self.hosts_path = Path(self.tmp.name) / "hosts.toml"
        self.hosts_path.write_text("", encoding="utf-8")
        self.env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(self.state),
            "LABMON_HOSTS": str(self.hosts_path),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
            "LABMON_LAN": "off",
        })
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_config_reexports(self):
        """config.py 转发导出的能力模型接口与 labmon.caps 为同一对象，无重复实现。"""
        for name in (
            "host_caps", "caps_of_entry", "host_runtime", "host_tags", "supports",
            "FEATURE_NEEDS", "CAP_PROFILES", "HostCaps", "HostRuntime",
            "caps_to_dict", "caps_from_dict",
        ):
            self.assertIs(getattr(CF, name), getattr(CP, name), name)
        with self.assertRaises(AttributeError):
            getattr(CF, "nonexistent_caps_symbol_xyz")

    def test_ops_constants_aligned_with_agent(self):
        """AGENT_OPS 必须覆盖 agent.ALLOWED_OPS 全集，SSH_OPS 是 AGENT_OPS 超集，防止漂移。"""
        self.assertTrue(AG.ALLOWED_OPS.issubset(CP.AGENT_OPS), f"缺少：{sorted(AG.ALLOWED_OPS - CP.AGENT_OPS)}")
        self.assertTrue(CP.AGENT_OPS.issubset(CP.SSH_OPS))
        self.assertIn("stop", CP.PUSH_OPS)
        self.assertNotIn("queue_kill", CP.PUSH_OPS)

    def test_cap_profiles_cover_all_orthogonal_axes(self):
        """元测试：CAP_PROFILES 必须覆盖全部枚举值（source/link/runner/disk_scan/lifetime/billing/platform_ops/tenancy/keepalive）。"""
        seen: dict[str, set] = {
            "source": set(), "link": set(), "runner": set(), "disk_scan": set(),
            "lifetime": set(), "billing": set(), "platform_ops": set(),
            "tenancy": set(), "keepalive": set(),
        }
        has_pool = False
        has_deadline_true = False
        has_deadline_false = False
        for prof in CP.CAP_PROFILES.values():
            cfg = dict(prof.cfg)
            if not cfg.get("ephemeral"):
                cfg = CF.host_defaults(cfg)
            c = CP.host_caps(cfg, pool_map=prof.pool_map)
            for field in seen:
                seen[field].add(getattr(c, field))
            has_pool = has_pool or (c.pool is not None)
            has_deadline_true = has_deadline_true or c.deadline
            has_deadline_false = has_deadline_false or (not c.deadline)

        self.assertEqual(seen["source"], set(CP.SOURCES))
        self.assertEqual(seen["link"], set(CP.LINKS))
        self.assertEqual(seen["runner"], set(CP.RUNNERS))
        self.assertEqual(seen["disk_scan"], set(CP.DISK_SCANS))
        self.assertEqual(seen["lifetime"], set(CP.LIFETIMES))
        self.assertEqual(seen["billing"], set(CP.BILLINGS))
        self.assertEqual(seen["platform_ops"], set(CP.PLATFORM_OPS))
        self.assertEqual(seen["tenancy"], set(CP.TENANCIES))
        self.assertEqual(seen["keepalive"], set(CP.KEEPALIVES))
        self.assertTrue(has_pool)
        self.assertTrue(has_deadline_true and has_deadline_false)

    def test_feature_needs_matrix_meta(self):
        """元测试：FEATURE_NEEDS 每项功能与 CAP_PROFILES 每个档案必须两两核对，不支持必有非空自然中文原因。"""
        self.assertEqual(set(EXPECTED_MATRIX), set(CP.FEATURE_NEEDS), "FEATURE_NEEDS 与 EXPECTED_MATRIX 键集合不一致")
        all_profiles = set(CP.CAP_PROFILES)
        for feat, row in EXPECTED_MATRIX.items():
            self.assertEqual(set(row), all_profiles, f"功能 {feat} 未覆盖全部 CAP_PROFILES")

        for pname, prof in CP.CAP_PROFILES.items():
            cfg = dict(prof.cfg)
            if not cfg.get("ephemeral"):
                cfg = CF.host_defaults(cfg)
            caps = CP.host_caps(cfg, pool_map=prof.pool_map)
            fake_entry = {**cfg, "status": prof.runtime_status}
            rt = CP.host_runtime(fake_entry)
            for feat in CP.FEATURE_NEEDS:
                ok, why = CP.supports(caps, feat, runtime=rt)
                with self.subTest(profile=pname, feature=feat):
                    self.assertEqual(ok, EXPECTED_MATRIX[feat][pname], f"{pname} × {feat}: got ({ok}, {why!r})")
                    if ok:
                        self.assertEqual(why, "")
                    else:
                        self.assertTrue(why.strip(), f"{pname} 不支持 {feat} 时缺少中文原因")

        # 动态 queue_ops:<op> 与未知功能报错
        ssh_caps = CP.host_caps(CF.host_defaults(dict(CP.CAP_PROFILES["scm_self"].cfg)))
        ag_caps = CP.host_caps(CF.host_defaults(dict(CP.CAP_PROFILES["personal_agent_mac"].cfg)))
        eph_caps = CP.host_caps(dict(CP.CAP_PROFILES["colab_ephemeral"].cfg))
        self.assertEqual(CP.supports(ssh_caps, "queue_ops:queue_add"), (True, ""))
        self.assertEqual(CP.supports(ssh_caps, "queue_ops:ssh_direct"), (True, ""))
        self.assertEqual(CP.supports(ag_caps, "queue_ops:queue_add"), (True, ""))
        ok_sd, why_sd = CP.supports(ag_caps, "queue_ops:ssh_direct")
        self.assertFalse(ok_sd)
        self.assertIn("出站 Agent", why_sd)
        ok_ep, why_ep = CP.supports(eph_caps, "queue_ops:queue_add")
        self.assertFalse(ok_ep)
        self.assertIn("推模式心跳", why_ep)
        self.assertEqual(CP.supports(eph_caps, "queue_ops:stop"), (True, ""))
        with self.assertRaises(KeyError):
            CP.supports(ssh_caps, "no_such_feature")
        with self.assertRaises(KeyError):
            CP.supports(ssh_caps, "queue_ops:")

    def test_config_vs_snapshot_real_upstream_equivalence(self):
        """真实上游集成断言：全部非临时档案经 config.host_defaults → overview._host_entry 后，
        无论离线无状态还是在线带 OS/GPU 状态，均严格满足 host_caps(cfg) == caps_of_entry(_host_entry(cfg))。"""
        sd = self.state / "overview"
        sd.mkdir(parents=True, exist_ok=True)
        for pname, prof in CP.CAP_PROFILES.items():
            if prof.cfg.get("ephemeral"):
                continue
            cfg = CF.host_defaults(dict(prof.cfg))
            expected = CP.host_caps(cfg, pool_map=prof.pool_map)
            e_offline = OV._host_entry(cfg, None, None, False, None, sd, T0)
            e_online = OV._host_entry(cfg, {"status": prof.runtime_status}, None, False, None, sd, T0)
            with self.subTest(profile=pname):
                self.assertNotIn("users", e_offline, "快照条目绝不能泄露 users 白名单")
                self.assertNotIn("users", e_online, "快照条目绝不能泄露 users 白名单")
                self.assertEqual(CP.caps_of_entry(e_offline, pool_map=prof.pool_map), expected)
                self.assertEqual(CP.caps_of_entry(e_online, pool_map=prof.pool_map), expected)
                # 序列化往返严格一致
                d = CP.caps_to_dict(expected)
                d_json = json.loads(json.dumps(d, ensure_ascii=False))
                self.assertEqual(CP.caps_from_dict(d_json), expected)
                self.assertEqual(CP.caps_of_entry({"caps": d_json}), expected)

        # 自定义 worker_home（不等于 data_root + "/labmon"）两态等价
        custom_cfg = CF.host_defaults({
            "id": "srv-custom-wh",
            "ssh": "u@10.0.0.9",
            "platform_kind": "scm",
            "data_root": "/data/labmon",
            "worker_home": "/shared/custom-home/labmon",
        })
        custom_e = OV._host_entry(custom_cfg, None, None, False, None, sd, T0)
        self.assertEqual(CP.host_caps(custom_cfg), CP.caps_of_entry(custom_e))
        self.assertEqual(CP.host_caps(custom_cfg).home, ("shared", "/shared/custom-home/labmon"))

        # overview.collect 补写 pool_id 后无需传 pool_map 也能匹配
        pool_prof = CP.CAP_PROFILES["pool_member"]
        pool_cfg = CF.host_defaults(dict(pool_prof.cfg))
        pool_e = OV._host_entry(pool_cfg, None, None, False, None, sd, T0)
        pool_e["pool_id"] = "main"
        self.assertEqual(CP.caps_of_entry(pool_e), CP.host_caps(pool_cfg, pool_map=pool_prof.pool_map))

        # 换给自己的借用（borrow.swap=True）：source="hosts", tenancy="borrowed", deadline=True，且不允许入池（对齐 config.pools）
        swap_cfg = CF.host_defaults(dict(CP.CAP_PROFILES["swap_borrow"].cfg))
        swap_e = OV._host_entry(swap_cfg, None, None, False, None, sd, T0)
        swap_caps = CP.host_caps(swap_cfg, pool_map={"p": {"id": "p", "hosts": [swap_cfg["id"]]}})
        self.assertEqual(swap_caps, CP.caps_of_entry(swap_e, pool_map={"p": {"id": "p", "hosts": [swap_cfg["id"]]}}))
        self.assertEqual((swap_caps.source, swap_caps.tenancy, swap_caps.deadline, swap_caps.pool), ("hosts", "borrowed", True, None))
        ok_pj, why_pj = CP.supports(swap_caps, "pool_join")
        self.assertFalse(ok_pj)
        self.assertIn("换人借用", why_pj)
        # 真实上游 config.pools() 同样拒绝换人借用主机入池
        self.hosts_path.write_text(
            '[[hosts]]\nid = "srv-swap"\nssh = "u@10.0.0.5"\nplatform_kind = "scm"\n'
            'data_root = "/data/labmon"\nborrow_from = "Dave"\nborrow_until = "2026-12-20 18:00"\n\n'
            '[pools.p]\nhosts = ["srv-swap"]\nmembers = ["*"]\n',
            encoding="utf-8",
        )
        with self.assertRaisesRegex(CF.ConfigError, "借用主机，不能配入共有池"):
            CF.pools()
        self.hosts_path.write_text("", encoding="utf-8")

        # 真实上游 overview._host_entry() -> overview.health() 链路等价性（回归 P2 #1）：
        # 只写 lease_days、未写 lease_until 的非 SCM 主机经 health() 补写 lease_end 后，deadline 仍须保持 False
        rel_other_cfg = CF.host_defaults({
            "id": "rent-days-only",
            "ssh": "u@203.0.113.22",
            "standalone": True,
            "platform_kind": "other",
            "lease_days": 7,
        })
        rel_e = OV._host_entry(rel_other_cfg, {"status": {"t": T0, "info": {"started": T0 - 3600, "gpus": []}}}, None, False, None, sd, T0)
        abs_other_cfg = CF.host_defaults(dict(CP.CAP_PROFILES["leased_other"].cfg))
        abs_e = OV._host_entry(abs_other_cfg, {"status": {"t": T0, "info": {"started": T0 - 3600, "gpus": []}}}, None, False, None, sd, T0)
        scm_cfg = CF.host_defaults(dict(CP.CAP_PROFILES["scm_self"].cfg))
        scm_e = OV._host_entry(scm_cfg, {"status": {"t": T0, "info": {"started": T0 - 3600, "gpus": []}}}, None, False, None, sd, T0)
        OV.health(
            [rel_e, abs_e, scm_e],
            {rel_other_cfg["id"]: rel_other_cfg, abs_other_cfg["id"]: abs_other_cfg, scm_cfg["id"]: scm_cfg},
            T0,
            fleet_ids=set(),
        )
        self.assertIsNotNone(rel_e.get("lease_end"), "health() 应为 lease_days 主机补写 lease_end")
        self.assertEqual(CP.caps_of_entry(rel_e), CP.host_caps(rel_other_cfg))
        self.assertFalse(CP.caps_of_entry(rel_e).deadline)
        self.assertFalse(CP.supports(CP.caps_of_entry(rel_e), "deadline_admit")[0])
        self.assertEqual(CP.caps_of_entry(abs_e), CP.host_caps(abs_other_cfg))
        self.assertTrue(CP.caps_of_entry(abs_e).deadline)
        self.assertEqual(CP.caps_of_entry(scm_e), CP.host_caps(scm_cfg))
        self.assertFalse(CP.caps_of_entry(scm_e).deadline)

        # 外平台租用但未写 lease_until：platform_ops="remind", lifetime="leased", deadline=False
        other_no_until = CF.host_defaults({
            "id": "rent-open",
            "ssh": "u@203.0.113.21",
            "standalone": True,
            "platform_kind": "other",
        })
        other_e = OV._host_entry(other_no_until, None, None, False, None, sd, T0)
        other_caps = CP.host_caps(other_no_until)
        self.assertEqual(other_caps, CP.caps_of_entry(other_e))
        self.assertEqual((other_caps.platform_ops, other_caps.lifetime, other_caps.deadline), ("remind", "leased", False))

        # 老快照缺 worker_home / lease_until，仅带 data_root / lease_end 仍正确推导；若显式带 lease_days 且缺 lease_until 也不误判
        legacy_other = {
            "id": "rent-legacy", "transport": "ssh", "standalone": True, "platform_kind": "other",
            "host_kind": "public", "data_root": "/root/labmon", "lease_end": T0 + 7200,
        }
        self.assertTrue(CP.caps_of_entry(legacy_other).deadline)
        legacy_other_days = {
            "id": "rent-legacy-days", "transport": "ssh", "standalone": True, "platform_kind": "other",
            "host_kind": "public", "data_root": "/root/labmon", "lease_days": 7, "lease_end": T0 + 7200,
        }
        self.assertFalse(CP.caps_of_entry(legacy_other_days).deadline)
        legacy_scm = {
            "id": "scm-legacy", "transport": "ssh", "standalone": False, "platform_kind": "scm",
            "host_kind": "public", "data_root": "/data/labmon", "lease_end": T0 + 7200,
        }
        self.assertFalse(CP.caps_of_entry(legacy_scm).deadline)
        self.assertEqual(CP.caps_of_entry(legacy_scm).home, ("shared", "/data/labmon/labmon"))

    def test_ephemeral_real_upstream_overview_hosts(self):
        """真实上游 ephemeral.push → ephemeral.overview_hosts 与 CAP_PROFILES["colab_ephemeral"] 能力严格等价。"""
        PJ.put_config("proj-a", 'id = "proj-a"\ntitle = "A"\n')
        EP.push({
            "host_id": "colab-l4-1",
            "label": "Colab L4",
            "project": "proj-a",
            "instance_id": "inst-1",
            "started_at": T0 - 120,
            "accel": "L4",
            "cu_rate": 1.96,
            "cpu_count": 12,
            "mem": {"used_gb": 4.0, "limit_gb": 53.0},
            "gpus": [{"index": 0, "uuid": "GPU-C", "name": "NVIDIA L4", "mem_total": 23034, "mem_used": 1000, "util": 50}],
            "jobs": [],
        }, t=T0)
        entries, ended = EP.overview_hosts([{"id": "proj-a", "title": "A"}], {}, {}, T0 + 1)
        self.assertEqual(ended, [])
        self.assertEqual(len(entries), 1)
        e = entries[0]
        prof_caps = CP.host_caps(dict(CP.CAP_PROFILES["colab_ephemeral"].cfg))
        self.assertEqual(CP.caps_of_entry(e), prof_caps)
        self.assertEqual(CP.host_runtime(e), CP.HostRuntime(os="linux", accel="cuda"))

    def test_host_tags_order_limit_and_default_empty(self):
        """Q11：服务端 host_tags 顺序固定、最多 4 个、常见默认“共享盘常驻自用机”返回 []。"""
        order_idx = {k: i for i, k in enumerate(CP.TAG_ORDER)}

        # 常见默认共享盘常驻自用机：无标签
        scm_prof = CP.CAP_PROFILES["scm_self"]
        scm_caps = CP.host_caps(CF.host_defaults(dict(scm_prof.cfg)))
        scm_rt = CP.host_runtime({"status": scm_prof.runtime_status})
        self.assertEqual(CP.host_tags(scm_caps, runtime=scm_rt), [])

        # 全量档案校验：<= 4 个、顺序严格递增、字段非空
        for pname, prof in CP.CAP_PROFILES.items():
            cfg = dict(prof.cfg)
            if not cfg.get("ephemeral"):
                cfg = CF.host_defaults(cfg)
            caps = CP.host_caps(cfg, pool_map=prof.pool_map)
            rt = CP.host_runtime({**cfg, "status": prof.runtime_status})
            tags = CP.host_tags(caps, runtime=rt, pool_label=prof.pool_label, holder=prof.holder)
            with self.subTest(profile=pname):
                self.assertLessEqual(len(tags), CP.MAX_HOST_TAGS)
                ks = [tg["k"] for tg in tags]
                self.assertEqual(ks, sorted(ks, key=lambda k: order_idx[k]))
                for tg in tags:
                    self.assertTrue(tg["text"].strip())
                    self.assertTrue(tg["tip"].strip())

        # 具体关键标签核对
        pool_tags = CP.host_tags(
            CP.host_caps(CF.host_defaults(dict(CP.CAP_PROFILES["pool_member"].cfg)), pool_map=CP.CAP_PROFILES["pool_member"].pool_map),
            pool_label="公共池",
        )
        self.assertEqual([t["text"] for t in pool_tags], ["池·公共池"])

        mac_prof = CP.CAP_PROFILES["personal_agent_mac"]
        mac_tags = CP.host_tags(
            CP.host_caps(CF.host_defaults(dict(mac_prof.cfg))),
            runtime=CP.host_runtime({"status": mac_prof.runtime_status}),
        )
        self.assertEqual([t["text"] for t in mac_tags], ["个人", "本机盘", "仅出站", "Mac MPS"])

        win_prof = CP.CAP_PROFILES["personal_agent_win"]
        win_tags = CP.host_tags(
            CP.host_caps(CF.host_defaults(dict(win_prof.cfg))),
            runtime=CP.host_runtime({"status": win_prof.runtime_status}),
        )
        self.assertEqual([t["text"] for t in win_tags], ["个人·共享", "本机盘", "仅出站", "Windows"])

        colab_tags = CP.host_tags(
            CP.host_caps(dict(CP.CAP_PROFILES["colab_ephemeral"].cfg)),
            runtime=CP.HostRuntime(os="linux", accel="tpu"),
        )
        self.assertEqual([t["text"] for t in colab_tags], ["临时实例", "限时计费", "临时盘", "推模式"])

        # 5 轴全触发时截断为 4 个（归属 → 期限 → 盘 → 连通，舍弃最后一项 sys）
        five_cfg = CF.host_defaults({
            "id": "five-axes",
            "transport": "agent",
            "standalone": True,
            "platform_kind": "other",
            "lease_until": "2026-12-20 18:00",
            "owner": "bob",
            "users": ["bob"],
        })
        five_tags = CP.host_tags(CP.host_caps(five_cfg), runtime=CP.HostRuntime(os="windows", accel="cpu"))
        self.assertEqual([t["k"] for t in five_tags], ["tenancy", "lifetime", "disk", "link"])
        self.assertEqual(len(five_tags), 4)

    def test_borrow_auto_return_clears_entry_borrow(self):
        """_host_entry 透传 borrow 后，borrow.check 自动归还时须清空 e['borrow'] 保持行为不变。"""
        self.hosts_path.write_text(
            '[[hosts]]\nid = "self-1"\nssh = "u@10.0.0.1"\ndata_root = "/data/labmon"\n\n'
            '[fleet]\nservers = [{id = "brw-1", holder = "Carol", ssh = "u@10.0.0.3", '
            'borrow_since = "2025-12-01 08:00"}]\n',
            encoding="utf-8",
        )
        sd = self.state / "overview"
        sd.mkdir(parents=True, exist_ok=True)
        h = next(x for x in CF.active_hosts() if x["id"] == "brw-1")
        e = OV._host_entry(h, {"status": {"t": T0, "running": [], "todo": [], "info": {"gpus": []}}}, None, False, None, sd, T0)
        e["worker_up"] = True
        self.assertIsInstance(e["borrow"], dict)
        self.assertEqual((e["caps"]["source"], e["caps"]["tenancy"]), ("guest", "borrowed"))
        self.assertIn("借自 Carol", [tg["text"] for tg in e["tags"]])
        BR._update(lambda st: st.__setitem__("brw-1", {"returning": T0 - 60}))
        with mock.patch.object(BR, "finish", return_value="已归还"):
            BR.check([e], T0, cfg={"servers": [{"id": "brw-1", "holder": "Carol"}]}, finish_fn=lambda *a, **kw: "已归还")
        self.assertIsNone(e["borrow"])
        re_derived = CP.caps_of_entry({k: v for k, v in e.items() if k != "caps"})
        self.assertEqual(CP.caps_of_entry(e), re_derived)
        self.assertEqual((e["caps"]["source"], e["caps"]["tenancy"]), ("hosts", "public"))
        self.assertNotIn("借自 Carol", [tg["text"] for tg in e["tags"]])
        self.assertNotIn("限时归还", [tg["text"] for tg in e["tags"]])

        # 另一条自动归还路径（borrow.py:663：掉线 + 平台确认作业已停）：同样清空 borrow 并同步刷新 caps/tags
        from labmon import fleetops as FO
        e2 = OV._host_entry(h, None, "ssh timeout", False, None, sd, T0)
        e2["health"] = {"state": "down", "since": T0 - 300}
        self.assertEqual((e2["caps"]["source"], e2["caps"]["tenancy"]), ("guest", "borrowed"))
        with mock.patch.object(FO, "job_stopped", return_value=(True, "stopped")):
            BR.check([e2], T0, cfg={"servers": [{"id": "brw-1", "holder": "Carol"}]}, finish_fn=lambda *a, **kw: "已归还")
        self.assertIsNone(e2["borrow"])
        self.assertEqual(CP.caps_of_entry(e2), CP.caps_of_entry({k: v for k, v in e2.items() if k != "caps"}))
        self.assertEqual((e2["caps"]["source"], e2["caps"]["tenancy"]), ("hosts", "public"))
        self.assertNotIn("借自 Carol", [tg["text"] for tg in e2["tags"]])

    def test_perf_50_hosts_caps_and_matrix(self):
        """第 17 维性能回归：50 台主机 × 全量 FEATURE_NEEDS × host_tags 计算耗时远低于阈值且零外部 I/O。"""
        profs = list(CP.CAP_PROFILES.values())
        hosts = []
        for i in range(50):
            p = profs[i % len(profs)]
            cfg = dict(p.cfg, id=f"{p.cfg['id']}-{i}")
            if not cfg.get("ephemeral"):
                cfg = CF.host_defaults(cfg)
            hosts.append((cfg, p.pool_map, CP.host_runtime({**cfg, "status": p.runtime_status})))

        t0 = time.perf_counter()
        total_checks = 0
        for cfg, pm, rt in hosts:
            c = CP.host_caps(cfg, pool_map=pm)
            CP.host_tags(c, runtime=rt)
            for feat in CP.FEATURE_NEEDS:
                CP.supports(c, feat, runtime=rt)
                total_checks += 1
        elapsed = time.perf_counter() - t0
        self.assertEqual(total_checks, 50 * len(CP.FEATURE_NEEDS))
        self.assertLess(elapsed, 0.5, f"50 台全量能力评估过慢：{elapsed:.3f}s")

    def test_u2_snapshot_emits_caps_tags_stable_and_users_preserved(self):
        """#690 U2：_host_entry 与 ephemeral.overview_hosts 稳定输出 caps/tags、零时间戳抖动，且 users._clean_host 完整保留。"""
        from labmon import users as U

        sd = self.state / "overview"
        sd.mkdir(parents=True, exist_ok=True)
        for pname, prof in CP.CAP_PROFILES.items():
            if prof.cfg.get("ephemeral"):
                continue
            cfg = CF.host_defaults(dict(prof.cfg))
            expected = CP.host_caps(cfg, pool_map=prof.pool_map)
            e1 = OV._host_entry(cfg, {"status": prof.runtime_status}, None, False, None, sd, T0, pool_map=prof.pool_map)
            e2 = OV._host_entry(cfg, {"status": prof.runtime_status}, None, False, None, sd, T0 + 3600, pool_map=prof.pool_map)
            e_off = OV._host_entry(cfg, None, "timeout", False, None, sd, T0, pool_map=prof.pool_map)
            with self.subTest(profile=pname):
                self.assertIn("caps", e1)
                self.assertIn("tags", e1)
                self.assertEqual(e1["caps"], CP.caps_to_dict(expected))
                self.assertEqual(CP.caps_of_entry(e1), expected)
                # 序列化往返与时间稳定性（不引入时间戳抖动，不打穿 ETag / 304）
                j1 = json.dumps({"caps": e1["caps"], "tags": e1["tags"]}, ensure_ascii=False, sort_keys=True)
                j2 = json.dumps({"caps": e2["caps"], "tags": e2["tags"]}, ensure_ascii=False, sort_keys=True)
                self.assertEqual(j1, j2)
                self.assertEqual(CP.caps_of_entry(json.loads(json.dumps(e1, ensure_ascii=False))), expected)
                # 离线路径同样输出完整 caps / tags
                self.assertEqual(e_off["caps"], CP.caps_to_dict(expected))
                self.assertIsInstance(e_off["tags"], list)
                # users._clean_host 管理员与普通用户视图均完整保留 caps / tags
                for adm in (True, False):
                    cleaned = U._clean_host(e1, {"proj-a"}, admin=adm, lite=True)
                    self.assertEqual(cleaned["caps"], e1["caps"])
                    self.assertEqual(cleaned["tags"], e1["tags"])

        # 池成员标签含池名
        pool_prof = CP.CAP_PROFILES["pool_member"]
        pool_e = OV._host_entry(
            CF.host_defaults(dict(pool_prof.cfg)),
            {"status": pool_prof.runtime_status},
            None, False, None, sd, T0, pool_map=pool_prof.pool_map,
        )
        self.assertEqual([t["text"] for t in pool_e["tags"]], ["池·公共池"])

        # 临时实例 overview_hosts 同样输出稳定 caps / tags
        PJ.put_config("proj-u2", 'id = "proj-u2"\ntitle = "U2"\n')
        EP.push({
            "host_id": "colab-u2-1",
            "label": "Colab L4",
            "project": "proj-u2",
            "instance_id": "inst-u2",
            "started_at": T0 - 60,
            "accel": "L4",
            "cu_rate": 1.96,
            "cpu_count": 12,
            "mem": {"used_gb": 4.0, "limit_gb": 53.0},
            "gpus": [{"index": 0, "uuid": "GPU-U2", "name": "NVIDIA L4", "mem_total": 23034, "mem_used": 1000, "util": 50}],
            "jobs": [],
        }, t=T0)
        ep1, _ = EP.overview_hosts([{"id": "proj-u2", "title": "U2"}], {}, {}, T0 + 1)
        ep2, _ = EP.overview_hosts([{"id": "proj-u2", "title": "U2"}], {}, {}, T0 + 20)
        self.assertEqual(len(ep1), 1)
        self.assertEqual(ep1[0]["caps"], CP.caps_to_dict(CP.host_caps(ep1[0])))
        self.assertEqual(
            json.dumps({"caps": ep1[0]["caps"], "tags": ep1[0]["tags"]}, ensure_ascii=False, sort_keys=True),
            json.dumps({"caps": ep2[0]["caps"], "tags": ep2[0]["tags"]}, ensure_ascii=False, sort_keys=True),
        )
        self.assertEqual([t["text"] for t in ep1[0]["tags"]], ["临时实例", "限时计费", "临时盘", "推模式"])

    def test_host_env_profiles_equivalence_and_agent_pipeline(self):
        """U5a 真实上游集成断言：CAP_PROFILES 全部档案的 host_env / host_env_sh / _host_cfg_payload / labmon_agent._build_worker_env 严格等价。"""
        import shlex
        from labmon import labmon_agent as LA

        # 转发导出一致
        self.assertIs(CF.host_env, CP.host_env)
        self.assertIs(CF.host_env_sh, CP.host_env_sh)
        self.assertIs(CF.ENV_PATH_KEYS, CP.ENV_PATH_KEYS)

        def legacy_env(h: dict) -> dict[str, str]:
            """改前旧口径参考实现（仅测试对照，验证行为 100% 不变）。"""
            out: dict[str, str] = {}
            if not h.get("member_auto") and h.get("ka_bin"):
                out["KA_BIN"] = str(h["ka_bin"])
            if h.get("data_root"):
                out["LABMON_DATA_ROOT"] = str(h["data_root"])
            if h.get("local_dir"):
                out["LABMON_LOCAL"] = str(h["local_dir"])
            if h.get("member_auto"):
                out["LABMON_NO_KA"] = "1"
            if h.get("member_restrict") or (CF.is_personal_host(h) and CF.is_standalone(h)):
                out["LABMON_RESTRICT_PROJECTS"] = "1"
            if CF.is_standalone(h):
                out["LABMON_STANDALONE"] = "1"
                if h.get("allow_outside_root"):
                    out["LABMON_ALLOW_OUTSIDE_ROOT"] = "1"
                if h.get("user_root_prefix"):
                    out["LABMON_USER_ROOT_PREFIX"] = str(h["user_root_prefix"])
            if h.get("allow_shared_gpu"):
                out["LABMON_ALLOW_SHARED_GPU"] = "1"
            for field, key in (
                ("cpu_quota", "LABMON_CPU_QUOTA"),
                ("mem_quota_gb", "LABMON_MEM_QUOTA_GB"),
                ("vram_quota_gb", "LABMON_VRAM_QUOTA_GB"),
                ("mps_vram_gb", "LABMON_MPS_VRAM_GB"),
            ):
                if h.get(field) is not None:
                    out[key] = str(h[field])
            return out

        for pname, prof in CP.CAP_PROFILES.items():
            cfg = dict(prof.cfg)
            if not cfg.get("ephemeral"):
                cfg = CF.host_defaults(cfg)
            with self.subTest(profile=pname):
                got = CP.host_env(cfg)
                self.assertEqual(got, legacy_env(cfg))

                # host_env_sh 与 host_env 一致（无 ~/ 路径时 shlex.split 逐项相等）
                sh_str = CP.host_env_sh(cfg)
                expected_sh = " ".join(
                    f"{k}={CF.shell_path(v) if k in CP.ENV_PATH_KEYS else shlex.quote(v)}"
                    for k, v in got.items()
                )
                self.assertEqual(sh_str, expected_sh)

                if not cfg.get("ephemeral"):
                    payload = AG._host_cfg_payload(cfg)
                    self.assertEqual(payload["worker_env"], got)
                    self.assertEqual(payload["standalone"], CF.is_standalone(cfg))
                    self.assertNotIn("member_auto", payload)
                    self.assertEqual(payload["restrict_projects"], "LABMON_RESTRICT_PROJECTS" in got)

                    ag = LA.LabmonAgent(
                        host_id=str(cfg["id"]), urls=["http://127.0.0.1:1"], token="lma_test",
                        worker_home=str(self.state / "wh"), data_root=str(self.state / "dr"),
                    )
                    ag._host_cfg = payload
                    built = ag._build_worker_env()
                    for k, v in got.items():
                        exp_v = LA._expand(v) if k in CP.ENV_PATH_KEYS else v
                        self.assertEqual(built.get(k), exp_v)
                    for absent in ("KA_BIN", "LABMON_NO_KA", "LABMON_RESTRICT_PROJECTS", "LABMON_STANDALONE", "LABMON_ALLOW_SHARED_GPU"):
                        if absent not in got:
                            self.assertNotIn(absent, built)

        # 全字段 + user_fence + member_auto 屏蔽 KA_BIN 回归
        rich = CF.host_defaults({
            "id": "ext-rich",
            "transport": "agent",
            "standalone": True,
            "platform_kind": "none",
            "owner": "alice",
            "users": ["alice", "bob"],
            "data_root": "~/labmon work",
            "allow_outside_root": True,
            "user_root_prefix": "~/team/{user}",
            "allow_shared_gpu": True,
            "cpu_quota": 8,
            "mem_quota_gb": 32,
            "vram_quota_gb": 12.5,
            "mps_vram_gb": 10.0,
            "ka_bin": "/opt/ka/bin",
        })
        env_rich = CP.host_env(rich, user_fence="~/team/bob", user_fence_child=True)
        self.assertEqual(env_rich["KA_BIN"], "/opt/ka/bin")
        self.assertEqual(env_rich["LABMON_STANDALONE"], "1")
        self.assertEqual(env_rich["LABMON_RESTRICT_PROJECTS"], "1")
        self.assertEqual(env_rich["LABMON_ALLOW_OUTSIDE_ROOT"], "1")
        self.assertEqual(env_rich["LABMON_USER_ROOT_PREFIX"], "~/team/{user}")
        self.assertEqual(env_rich["LABMON_ALLOW_SHARED_GPU"], "1")
        self.assertEqual(env_rich["LABMON_CPU_QUOTA"], "8")
        self.assertEqual(env_rich["LABMON_MEM_QUOTA_GB"], "32")
        self.assertEqual(env_rich["LABMON_VRAM_QUOTA_GB"], "12.5")
        self.assertEqual(env_rich["LABMON_MPS_VRAM_GB"], "10.0")
        self.assertEqual(env_rich["LABMON_USER_FENCE"], "~/team/bob")
        self.assertEqual(env_rich["LABMON_USER_FENCE_CHILD"], "1")
        sh_rich = CP.host_env_sh(rich, user_fence="~/team/bob", user_fence_child=True)
        self.assertIn('LABMON_DATA_ROOT="$HOME"/\'labmon work\'', sh_rich)
        self.assertIn('LABMON_USER_FENCE="$HOME"/team/bob', sh_rich)
        self.assertIn("LABMON_USER_FENCE_CHILD=1", sh_rich)

        # member_auto 即使配置了 ka_bin 也必须屏蔽 KA_BIN 并下发 LABMON_NO_KA=1
        ma = CF.host_defaults({
            **CP.CAP_PROFILES["member_auto"].cfg,
            "ka_bin": "/data/labmon/keepalive/bin",
            "member_restrict": True,
        })
        env_ma = CP.host_env(ma)
        self.assertNotIn("KA_BIN", env_ma)
        self.assertEqual(env_ma["LABMON_NO_KA"], "1")
        self.assertEqual(env_ma["LABMON_RESTRICT_PROJECTS"], "1")
        self.assertNotIn("LABMON_STANDALONE", env_ma)

    def test_workerctl_start_flags_from_caps(self):
        """workerctl.run_out(start) 的 --shared 与 --standalone 参数消费 caps.disk_scan / caps.home。"""
        from labmon import workerctl as WCTL
        cases = [
            ("scm_self", True, False),
            ("member_auto", False, False),
            ("guest_borrow", False, False),
            ("swap_borrow", True, False),
            ("pub_standalone_ssh", False, True),
        ]
        for pname, want_shared, want_sa in cases:
            cfg = CF.host_defaults({**CP.CAP_PROFILES[pname].cfg, "shared": ["/data/labmon"]})
            with self.subTest(profile=pname):
                with mock.patch.object(WCTL, "host_conf", return_value=cfg), \
                        mock.patch.object(WCTL.LS, "need"), \
                        mock.patch.object(WCTL, "worker_bundle", return_value=("e30=", [])), \
                        mock.patch.object(WCTL, "ssh", return_value=(0, "ok")) as m_ssh, \
                        mock.patch.object(WCTL.subprocess, "run", return_value=mock.Mock(returncode=0)):
                    WCTL.run_out("start", str(cfg["id"]), [])
                cmd = m_ssh.call_args.args[1]
                if want_shared:
                    self.assertIn("--shared /data/labmon", cmd)
                else:
                    self.assertNotIn("--shared", cmd)
                if want_sa:
                    self.assertIn("--standalone", cmd)
                else:
                    self.assertNotIn("--standalone", cmd)


class BackendCapsMigrationIntegrationTest(unittest.TestCase):
    """U5b（#730）真实上游构造器集成断言：验证 10 类 CAP_PROFILES 经真实上游
    overview._host_entry() / ephemeral.overview_hosts() 产出的快照条目与配置态在迁移后的后端模块上严格等价。"""

    def _build_real_entries(self, td: str) -> tuple[dict[str, dict], dict[str, dict]]:
        """返回 (cfgs, entries)：9 类常驻/借用主机走 overview._host_entry，临时主机走 ephemeral.overview_hosts。"""
        from labmon import ephemeral as EP
        from labmon import overview as OV

        cfgs: dict[str, dict] = {}
        entries: dict[str, dict] = {}
        now = 1700001000.0
        for pname, prof in CP.CAP_PROFILES.items():
            if pname == "colab_ephemeral":
                cfg = dict(prof.cfg)
                cfgs[pname] = cfg
                payload = {
                    "host_id": cfg["id"],
                    "label": cfg["label"],
                    "project": cfg["project"],
                    "accel": cfg["accel"],
                    "cu_rate": cfg["cu_rate"],
                    "started_at": cfg["started_at"],
                    "ttl_end": cfg["ttl_end"],
                    "ttl_s": 180,
                    "instance_id": "inst-u5b-1",
                    "gpus": [{"i": 0, "name": "NVIDIA L4"}],
                    "storage": [{"path": "/tmp", "kind": "local", "label": "本地盘", "total_gb": 100.0, "avail_gb": 80.0}],
                }
                with mock.patch.object(EP.LS, "need"), mock.patch.object(EP.PJ, "require"):
                    EP.push(payload, t=now)
                online, _ended = EP.overview_hosts([], {}, {}, t=now)
                self.assertEqual(len(online), 1)
                entries[pname] = online[0]
            else:
                cfg = CF.host_defaults(dict(prof.cfg))
                cfgs[pname] = cfg
                raw = {
                    "status": {
                        "t": now,
                        "info": {
                            **(prof.runtime_status or {}).get("info", {}),
                            "disk": [{"path": "/data", "total": 1000.0, "free": 600.0}],
                        },
                    },
                    "log": [],
                    "usage": [],
                    "events": [],
                    "clock": int(now),
                    "stopped": "1700000000",
                }
                e = OV._host_entry(
                    cfg, raw, None, False, None, Path(td), now,
                    pool_map=prof.pool_map,
                )
                entries[pname] = e
        return cfgs, entries

    def test_ten_profiles_upstream_caps_and_backend_modules_equivalence(self):
        from labmon import disk as DK
        from labmon import lease as LS
        from labmon import overview as OV
        from labmon import pool as PO
        from labmon import users as U

        with tempfile.TemporaryDirectory() as td:
            old_state = os.environ.get("LABMON_STATE")
            os.environ["LABMON_STATE"] = td
            try:
                cfgs, entries = self._build_real_entries(td)
                self.assertEqual(set(cfgs), set(CP.CAP_PROFILES))

                # 1. 配置态 host_caps(cfg) 与真实上游快照态 caps_of_entry(entry) 严格等价
                for pname, prof in CP.CAP_PROFILES.items():
                    with self.subTest(step="caps_eq", profile=pname):
                        c_cfg = CP.host_caps(cfgs[pname], pool_map=prof.pool_map)
                        c_ent = CP.caps_of_entry(entries[pname])
                        self.assertEqual(c_cfg, c_ent)

                # 2. disk._shared_hosts / host_work_disk 与 caps.home 严格一致
                hc_map = {str(c["id"]): c for pname, c in cfgs.items() if pname != "colab_ephemeral"}
                shared_ids = {e["id"] for e in DK._shared_hosts(list(entries.values()), hc=hc_map)}
                for pname, e in entries.items():
                    c = CP.caps_of_entry(e)
                    with self.subTest(step="disk", profile=pname):
                        # _shared_hosts 仅排除本机工作盘（home[0] == "local"）
                        self.assertEqual(e["id"] in shared_ids, c.home[0] != "local")
                        wd = DK.host_work_disk(e, hc_map.get(e["id"]), t=1700001000.0)
                        if c.home[0] == "local":
                            self.assertIsNotNone(wd)
                        else:
                            self.assertIsNone(wd)

                # 3. pool.may_claim 与 host_caps.claim 严格一致
                for pname, c in cfgs.items():
                    with self.subTest(step="pool_may_claim", profile=pname):
                        self.assertEqual(PO.may_claim(c), CP.host_caps(c, pool_map=CP.CAP_PROFILES[pname].pool_map).claim)

                # 4. users.is_external_host 对全部 10 类档案精确分类
                expected_ext = {"pub_standalone_ssh", "personal_agent_mac", "personal_agent_win", "leased_other"}
                for pname, c in cfgs.items():
                    with self.subTest(step="is_external_host", profile=pname):
                        self.assertEqual(U.is_external_host(c), pname in expected_ext)

                # 5. lease.homes 对真实配置排除 agent、优先非 member_auto 共享盘
                non_eph = [c for pname, c in cfgs.items() if pname != "colab_ephemeral"]
                homes = LS.homes(non_eph)
                picked_ids = {h["id"] for grp in homes.values() for h in grp}
                self.assertNotIn("mac-bob", picked_ids)
                self.assertNotIn("win-bob", picked_ids)
                self.assertNotIn("srv-member", picked_ids)
                self.assertIn("srv-self", picked_ids)
                # 纯独立 SSH 主机（去掉全部共享盘主机）按主机隔离分组
                sa_only = [cfgs["pub_standalone_ssh"], cfgs["leased_other"], cfgs["personal_agent_mac"]]
                sa_homes = LS.homes(sa_only)
                sa_picked = {h["id"] for grp in sa_homes.values() for h in grp}
                self.assertEqual(sa_picked, {"ext-pub", "rent-a"})

                # 6. overview._host_entry 的 stopped_blocks 与 stopped_blocks_relaunch(is_member=...) 一致
                self.assertFalse(entries["member_auto"]["stopped_blocks"])
                self.assertTrue(entries["scm_self"]["stopped_blocks"])
                self.assertTrue(CF.stopped_blocks_relaunch("manual:1700000000", is_member=True))
                self.assertFalse(CF.stopped_blocks_relaunch("auto:borrow_return", is_member=False))

                # 7. overview._member_allowed_projects 与 _host_allowed_projects 对 member_auto 档案一致
                with mock.patch.object(OV, "_projects_for_accounts", side_effect=lambda accts: {f"p:{a}" for a in accts}):
                    self.assertEqual(
                        OV._member_allowed_projects("bob"),
                        OV._host_allowed_projects(cfgs["member_auto"]),
                    )
            finally:
                if old_state is None:
                    os.environ.pop("LABMON_STATE", None)
                else:
                    os.environ["LABMON_STATE"] = old_state

    def test_worker_local_home_semantics(self):
        """Worker.local_home() 与 standalone / _sched_standalone 标志一致。"""
        from labmon.worker.core import Worker

        w = object.__new__(Worker)
        w.standalone = False
        w._sched_standalone = False
        self.assertFalse(w.local_home())
        w._sched_standalone = True
        self.assertTrue(w.local_home())
        w._sched_standalone = False
        w.standalone = True
        self.assertTrue(w.local_home())


if __name__ == "__main__":
    unittest.main()

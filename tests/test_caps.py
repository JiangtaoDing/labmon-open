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

# 显式能力矩阵期望：CAP_PROFILES 的 11 个档案 × FEATURE_NEEDS 全部 25 项功能。
# 元测试强制要求：新增 FEATURE_NEEDS 项或新增 CAP_PROFILES 档案都必须在此表补全期望，防遗漏。
EXPECTED_MATRIX: dict[str, dict[str, bool]] = {
    "queue": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": True, "colab_ephemeral": False, "colab_agent": True,
    },
    "deps_local": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": True, "colab_ephemeral": False, "colab_agent": True,
    },
    "deps_cross_host": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": True, "colab_ephemeral": False, "colab_agent": True,
    },
    "needs_local": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": True, "colab_ephemeral": False, "colab_agent": True,
    },
    "gang_local": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": True, "colab_ephemeral": False, "colab_agent": True,
    },
    "gang_cross_host": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": False, "personal_agent_mac": False, "personal_agent_win": False,
        "leased_other": False, "pool_member": False, "colab_ephemeral": False, "colab_agent": False,
    },
    "pool_claim": {
        "scm_self": True, "member_auto": False, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": False, "personal_agent_mac": False, "personal_agent_win": False,
        "leased_other": False, "pool_member": True, "colab_ephemeral": False, "colab_agent": False,
    },
    "pool_join": {
        "scm_self": True, "member_auto": False, "guest_borrow": False, "swap_borrow": False,
        "pub_standalone_ssh": False, "personal_agent_mac": False, "personal_agent_win": False,
        "leased_other": False, "pool_member": True, "colab_ephemeral": False, "colab_agent": False,
    },
    "pause": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": True, "colab_ephemeral": False, "colab_agent": True,
    },
    "job_kill": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": True, "colab_ephemeral": False, "colab_agent": True,
    },
    "job_retry": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": True, "colab_ephemeral": False, "colab_agent": True,
    },
    "job_log": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": True, "colab_ephemeral": False, "colab_agent": True,
    },
    "admit_resource": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": True, "colab_ephemeral": False, "colab_agent": True,
    },
    "deadline_admit": {
        "scm_self": False, "member_auto": False, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": False, "personal_agent_mac": False, "personal_agent_win": False,
        "leased_other": True, "pool_member": False, "colab_ephemeral": False, "colab_agent": True,
    },
    "fair_share": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": False, "personal_agent_mac": False, "personal_agent_win": False,
        "leased_other": False, "pool_member": True, "colab_ephemeral": False, "colab_agent": False,
    },
    "platform_renew": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": False, "personal_agent_mac": False, "personal_agent_win": False,
        "leased_other": False, "pool_member": True, "colab_ephemeral": False, "colab_agent": False,
    },
    "lease_remind": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": False, "personal_agent_mac": False, "personal_agent_win": False,
        "leased_other": True, "pool_member": True, "colab_ephemeral": True, "colab_agent": True,
    },
    "keepalive": {
        "scm_self": True, "member_auto": False, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": False, "personal_agent_mac": False, "personal_agent_win": False,
        "leased_other": False, "pool_member": True, "colab_ephemeral": False, "colab_agent": False,
    },
    "disk_scan_shared": {
        "scm_self": True, "member_auto": False, "guest_borrow": False, "swap_borrow": True,
        "pub_standalone_ssh": False, "personal_agent_mac": False, "personal_agent_win": False,
        "leased_other": False, "pool_member": True, "colab_ephemeral": False, "colab_agent": False,
    },
    "disk_scan_work": {
        "scm_self": False, "member_auto": False, "guest_borrow": False, "swap_borrow": False,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": False, "colab_ephemeral": False, "colab_agent": False,
    },
    "worker_ctrl": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": True, "colab_ephemeral": False, "colab_agent": True,
    },
    "compute_scope": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": True, "colab_ephemeral": False, "colab_agent": False,
    },
    "fleet_usage": {
        "scm_self": True, "member_auto": False, "guest_borrow": False, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": False, "personal_agent_win": False,
        "leased_other": True, "pool_member": True, "colab_ephemeral": False, "colab_agent": False,
    },
    "task_env": {
        "scm_self": True, "member_auto": True, "guest_borrow": True, "swap_borrow": True,
        "pub_standalone_ssh": True, "personal_agent_mac": True, "personal_agent_win": True,
        "leased_other": True, "pool_member": True, "colab_ephemeral": False, "colab_agent": True,
    },
    "gpu_idle_tight": {
        "scm_self": False, "member_auto": False, "guest_borrow": False, "swap_borrow": False,
        "pub_standalone_ssh": False, "personal_agent_mac": False, "personal_agent_win": False,
        "leased_other": False, "pool_member": False, "colab_ephemeral": True, "colab_agent": True,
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
        with self.assertRaisesRegex(CF.ConfigError, "换人借用的主机不可加入共有算力池"):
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

        # 真实上游 ephemeral.register_agent → ephemeral.overview_hosts 与 CAP_PROFILES["colab_agent"] 能力严格等价（#739）
        EP.register_agent({
            "host_id": "colab-a100-1",
            "label": "Colab A100（worker）",
            "project": "proj-a",
            "instance_id": "inst-ag-1",
            "started_at": T0 - 60,
            "accel": "A100",
            "cu_rate": 11.77,
            "worker_home": "/tmp/labmon/colab-a100-1/labmon",
            "data_root": "/tmp/labmon/colab-a100-1",
        }, who="admin", t=T0)
        entries2, _ = EP.overview_hosts([{"id": "proj-a", "title": "A"}], {}, {}, T0 + 1)
        e_ag = next(x for x in entries2 if x["id"] == "colab-a100-1")
        prof_ag_caps = CP.host_caps(dict(CP.CAP_PROFILES["colab_agent"].cfg))
        self.assertEqual(CP.caps_of_entry(e_ag), prof_ag_caps)
        self.assertEqual(CP.supports(prof_ag_caps, "queue_ops:queue_add"), (True, ""))
        self.assertEqual(CP.supports(prof_ag_caps, "queue_ops:stop"), (True, ""))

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
                if pname == "colab_agent":
                    self.assertEqual(got, {
                        "LABMON_DATA_ROOT": "/tmp/labmon/colab-a100-1",
                        "LABMON_NO_KA": "1",
                        "LABMON_RESTRICT_PROJECTS": "1",
                        "LABMON_STANDALONE": "1",
                        "LABMON_ALLOW_OUTSIDE_ROOT": "1",
                    })
                else:
                    self.assertEqual(got, legacy_env(cfg))

                # host_env_sh 与 host_env 一致（无 ~/ 路径时 shlex.split 逐项相等）
                sh_str = CP.host_env_sh(cfg)
                expected_sh = " ".join(
                    f"{k}={CF.shell_path(v) if k in CP.ENV_PATH_KEYS else shlex.quote(v)}"
                    for k, v in got.items()
                )
                self.assertEqual(sh_str, expected_sh)

                if not cfg.get("ephemeral") or pname == "colab_agent":
                    payload = AG._host_cfg_payload(cfg)
                    self.assertEqual(payload["worker_env"], got)
                    self.assertEqual(payload["standalone"], CP.host_caps(cfg).home[0] != "shared")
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

    def test_collect_project_hosts_attach_caps_and_pool_visibility(self):
        """真实上游 collect._hosts() 为项目快照常规机、已归还机与临时机下发 caps/tags，并对不可见池严格隔离 pool_label。"""
        from labmon import collect as CL

        sd = Path(self.tmp.name) / "proj_sd"
        sd.mkdir(parents=True, exist_ok=True)
        pool_cfg = CF.host_defaults({
            "id": "srv-pool-a", "ssh": "u@198.51.100.10", "label": "池机 A",
            "worker_home": "/data/labmon/labmon", "platform": "job-pool-a", "platform_kind": "scm",
            "returned": None, "mounts": [], "checks": [],
        })
        ret_cfg = CF.host_defaults({
            "id": "srv-ret", "ssh": "u@198.51.100.11", "label": "已还机",
            "returned": T0 - 3600, "mounts": [], "checks": [],
        })
        eph_cfg = {"id": "colab-1", "label": "Colab T4", "ephemeral": True, "accel": "T4", "returned": None, "mounts": [], "checks": []}
        pool_map = {"a6000": {"id": "a6000", "label": "A6000 共有池", "hosts": ["srv-pool-a"], "members": ["alice"]}}

        def _run_hosts(owner_admin: bool, pool_member: bool):
            cfg = {"id": "proj-x", "hosts": [pool_cfg, ret_cfg, eph_cfg], "queues": []}
            probes = {
                "srv-pool-a": ({"gpus": [{"index": 0, "name": "NVIDIA RTX A6000", "util": 20, "mem_used": 1000, "mem_total": 46000}], "mounts": [], "checks": []}, None),
                "srv-ret": (None, "已归还"),
                "colab-1": ({"gpus": [{"index": 0, "name": "Tesla T4", "util": 50, "mem_used": 4000, "mem_total": 15000}], "mounts": [], "checks": [], "ephemeral": True, "ok": True, "instance_id": "inst-c1", "started_at": T0 - 600, "accel": "T4"}, None),
            }
            snap = {"hosts": [], "alerts": []}
            state = {}
            with mock.patch.object(CL, "pools", return_value=pool_map), \
                    mock.patch.object(CL, "_owner_is_admin", return_value=owner_admin), \
                    mock.patch.object(CL, "_owner_can_see_pool", return_value=owner_admin or pool_member), \
                    mock.patch.object(CL.FO, "busy_ops", return_value={}):
                CL._hosts(cfg, probes, False, {"hosts": []}, snap, state, [], sd, T0)
            return {e["id"]: e for e in snap["hosts"]}

        # 管理员或池成员可见池标签，且全部主机均带合法 caps / tags
        vis = _run_hosts(owner_admin=True, pool_member=False)
        for hid in ("srv-pool-a", "srv-ret", "colab-1"):
            self.assertIn("caps", vis[hid], f"{hid} 缺少 caps")
            self.assertIn("tags", vis[hid], f"{hid} 缺少 tags")
        self.assertEqual(vis["srv-pool-a"]["pool_id"], "a6000")
        self.assertTrue(any(tg["text"] == "池·A6000 共有池" for tg in vis["srv-pool-a"]["tags"]))
        self.assertEqual(vis["colab-1"]["caps"]["source"], "ephemeral")
        self.assertTrue(any(tg["text"] == "临时实例" for tg in vis["colab-1"]["tags"]))

        # 非池成员普通用户：绝不泄露 pool_id / pool_label 到 caps 或 tags
        hid_map = _run_hosts(owner_admin=False, pool_member=False)
        self.assertNotIn("pool_id", hid_map["srv-pool-a"])
        self.assertNotIn("pool_label", hid_map["srv-pool-a"])
        self.assertIsNone(hid_map["srv-pool-a"]["caps"]["pool"])
        self.assertFalse(any("A6000" in tg["text"] for tg in hid_map["srv-pool-a"]["tags"]))

    def test_ephemeral_ended_entry_caps_and_frontend_render(self):
        """回归（#723 Codex P1）：真实 ephemeral._ended_entry() 必须附带 caps/tags，经前端 hostState/ephEndedRows 正确渲染「已释放」而非「worker 不在」。"""
        import subprocess
        from labmon import users as U

        PJ.put_config("proj-end", 'id = "proj-end"\ntitle = "Ended"\n')
        # 1) 正常释放的临时实例
        EP.push({
            "host_id": "colab-end-rel", "label": "Colab L4 释放", "project": "proj-end",
            "instance_id": "inst-rel-1", "started_at": T0 - 3600, "accel": "L4", "cu_rate": 4.82,
            "closing": True, "release_reason": "任务完成并释放（--unassign）",
            "gpus": [{"index": 0, "uuid": "GPU-REL", "name": "NVIDIA L4", "mem_total": 23034, "mem_used": 0, "util": 0}],
            "jobs": [],
        }, t=T0 - 60)
        # 2) 心跳超时意外掉线的临时实例（带运行中任务）
        EP.push({
            "host_id": "colab-end-down", "label": "Colab T4 掉线", "project": "proj-end",
            "instance_id": "inst-down-1", "started_at": T0 - 3600, "accel": "T4", "cu_rate": 1.96,
            "ttl_s": 90,
            "gpus": [{"index": 0, "uuid": "GPU-DN", "name": "Tesla T4", "mem_total": 15360, "mem_used": 8000, "util": 80}],
            "jobs": [{"id": "job_lost_1", "status": "running", "t0": T0 - 2000, "artifact_dir": "/content/drive/MyDrive/labmon/proj-end/runs/job_lost_1"}],
        }, t=T0 - 600)
        EP.tick(T0)
        live, ended = EP.overview_hosts([{"id": "proj-end", "title": "Ended"}], {}, {}, T0)
        self.assertEqual(live, [])
        by_id = {e["id"]: e for e in ended}
        self.assertEqual(set(by_id), {"colab-end-rel", "colab-end-down"})
        for eid, entry in by_id.items():
            self.assertIn("caps", entry, f"_ended_entry({eid}) 缺少 caps")
            self.assertIn("tags", entry, f"_ended_entry({eid}) 缺少 tags")
            self.assertEqual(entry["caps"]["source"], "ephemeral")
            self.assertEqual(CP.caps_of_entry(entry), CP.host_caps(entry))

        # 经 users._ended_view 透传不丢 caps / tags
        vis_ended = U._ended_view({"ephemeral_ended": ended}, {"proj-end"})
        self.assertEqual(len(vis_ended), 2)
        self.assertTrue(all(e.get("caps", {}).get("source") == "ephemeral" for e in vis_ended))

        # 真实上游输出直接喂给完整渲染的工作台页面（tests/pages/dom.js 真实脚本环境）端到端验证
        import re
        from labmon import collect as CL
        repo = Path(__file__).resolve().parents[1]
        snap = {
            "generated": T0, "lan": {"ok": True}, "hosts": [], "projects": [{"id": "proj-end", "title": "Ended"}],
            "archived": [], "ephemeral_ended": vis_ended, "colors": {"proj-end": "#3b82f6"}, "regs": [],
            "occ": {}, "notices": [], "wake": [], "event_cats": [], "event_kinds": {},
        }
        html = CL.render_page("overview.html", snap, "test")
        m = re.search(r"<script>([\s\S]*?)</script>", html)
        self.assertIsNotNone(m)
        script_file = Path(self.tmp.name) / "ov_ended_script.js"
        script_file.write_text(m.group(1), encoding="utf-8")
        js = (
            "const fs = require('fs'), path = require('path');"
            "const {mkCtx, run, freezeClock} = require(path.join(process.argv[1], 'tests/pages/dom.js'));"
            "const snap = JSON.parse(process.argv[2]);"
            "const script = fs.readFileSync(process.argv[3], 'utf8');"
            "freezeClock(snap.generated * 1000);"
            "const C = mkCtx(script, snap, {hash: '#/'});"
            "const out = run(C, '(() => {"
            "  const rel = D.ephemeral_ended.find(e => e.id === \"colab-end-rel\");"
            "  const down = D.ephemeral_ended.find(e => e.id === \"colab-end-down\");"
            "  return {"
            "    relState: hostState(rel, D.generated),"
            "    downState: hostState(down, D.generated),"
            "    relHtml: ephEndedRows([rel], \"home\"),"
            "    downHtml: ephEndedRows([down], \"home\"),"
            "    homeHtml: home(),"
            "  };"
            "})()');"
            "process.stdout.write(JSON.stringify(out));"
        )
        proc = subprocess.run(
            ["node", "-e", js, str(repo), json.dumps(snap, ensure_ascii=False), str(script_file)],
            capture_output=True, text=True, check=True,
        )
        res = json.loads(proc.stdout)
        self.assertEqual(res["relState"]["detail"], "已释放")
        self.assertEqual(res["relState"]["cls"], "b-mute")
        self.assertIn("任务完成并释放（--unassign）", res["relState"]["tip"])
        self.assertIn(">已释放</span>", res["relHtml"])
        self.assertNotIn("worker 不在", res["relHtml"])
        self.assertNotIn("b-bad", res["relHtml"])
        self.assertIn(">已释放</span>", res["homeHtml"])
        self.assertNotIn("worker 不在", res["homeHtml"])
        self.assertEqual(res["downState"]["detail"], "已离线")
        self.assertIn("意外掉线", res["downHtml"])

    def test_host_state_overview_and_project_snapshot_equivalence(self):
        """回归（#723 Codex P1）：真实 overview._host_entry() 与 collect._hosts() / ephemeral.as_probe() 在 8 种运行态下经 common.js hostState() 返回完全一致的状态词，且项目快照零隐私泄露。"""
        import re
        import subprocess
        from labmon import collect as CL

        ov_sd = self.state / "overview"
        ov_sd.mkdir(parents=True, exist_ok=True)
        pj_sd = Path(self.tmp.name) / "proj_state_eq"
        pj_sd.mkdir(parents=True, exist_ok=True)

        def mk_cfg(hid: str) -> dict:
            return CF.host_defaults({
                "id": hid, "ssh": f"u@198.51.100.{abs(hash(hid)) % 200 + 10}", "label": f"机 {hid}",
                "worker_home": "/data/labmon/labmon", "returned": None, "mounts": [], "checks": [],
            })

        def mk_probe(gpu_procs=None) -> dict:
            return {"t": T0, "gpus": [{"index": 0, "name": "NVIDIA RTX A6000", "util": 0, "mem_used": 200, "mem_total": 46000}],
                    "gpu_procs": gpu_procs or [], "mounts": [], "checks": []}

        # 构造 7 种常规主机真实工作台条目（经 overview._host_entry）
        secret_task = "secret_other_project_job_xyz"
        secret_path = "/root/private/other_user/secret_dir"
        cases = [
            # (hid, fetch_data, probe_gpu_procs, expected_code, expected_label, expected_detail_sub)
            ("h-cpu", {"clock": T0, "status": {"t": T0 - 5, "pid": 101, "running": [{"project": "other-p", "name": secret_task, "gpus": []}], "external": [], "overrides": []}}, [], "running", "在跑", "运行 1"),
            ("h-drain", {"clock": T0, "status": {"t": T0 - 5, "pid": 102, "running": [{"project": "other-p", "name": secret_task, "gpus": []}], "external": [], "overrides": [{"kind": "drain", "why": secret_task}]}}, [], "draining", "暂停接新", "drain"),
            ("h-mgate", {"clock": T0, "status": {"t": T0 - 5, "pid": 103, "running": [], "external": [], "overrides": [], "gate": {"on": True}}}, [], "draining", "暂停接新", "内存闸门"),
            ("h-dgate", {"clock": T0, "status": {"t": T0 - 5, "pid": 104, "running": [], "external": [], "overrides": [], "disk_gate": {"on": True, "why": f"本地工作盘不足（{secret_path}）"}}}, [], "draining", "暂停接新", "本地工作盘"),
            ("h-slow", {"clock": int(T0), "worker_alive": True, "status": {"t": T0 - 900, "pid": 105, "running": [], "external": [], "overrides": []}}, [], "prep", "准备中", "worker 慢"),
            ("h-none", {"clock": T0, "status": None}, [], "down", "掉线", "无 worker"),
            ("h-idle", {"clock": T0, "status": {"t": T0 - 5, "pid": 107, "running": [], "external": [], "overrides": []}}, [{"pid": 999, "cmd": "ka.sh"}], "idle", "空闲", "空闲"),
        ]

        ov_entries = {}
        cfgs = []
        probes = {}
        for hid, fdata, gprocs, *_ in cases:
            cfg = mk_cfg(hid)
            cfgs.append(cfg)
            st0 = dict(fdata["status"], waiting=[]) if isinstance(fdata.get("status"), dict) else fdata.get("status")
            fdata = dict(fdata, clock=int(fdata["clock"]), status=st0)
            e = OV._host_entry(cfg, fdata, None, False, None, ov_sd, T0)
            OV._annotate(e, cfg, [], {}, {}, T0)
            ov_entries[hid] = e
            probes[hid] = (mk_probe(gprocs), None)

        # 另加 2 种在线临时实例（空闲态 + want_stop 态）
        PJ.put_config("proj-eq", 'id = "proj-eq"\ntitle = "Eq"\n')
        EP.push({
            "host_id": "colab-eq-idle", "label": "Colab T4 空闲", "project": "proj-eq",
            "instance_id": "inst-eq-1", "started_at": T0 - 600, "accel": "T4",
            "gpus": [{"index": 0, "uuid": "GPU-EQ1", "name": "Tesla T4", "mem_total": 15360, "mem_used": 0, "util": 0}],
            "jobs": [],
        }, t=T0 - 10)
        EP.push({
            "host_id": "colab-eq-stop", "label": "Colab T4 停机中", "project": "proj-eq",
            "instance_id": "inst-eq-2", "started_at": T0 - 600, "accel": "T4",
            "gpus": [{"index": 0, "uuid": "GPU-EQ2", "name": "Tesla T4", "mem_total": 15360, "mem_used": 0, "util": 0}],
            "jobs": [],
        }, t=T0 - 10)
        EP.request_stop("colab-eq-stop", who="boss", t=T0 - 5)
        ep_live, _ = EP.overview_hosts([{"id": "proj-eq", "title": "Eq"}], {}, {}, T0)
        for e in ep_live:
            ov_entries[e["id"]] = e
        for eid in ("colab-eq-idle", "colab-eq-stop"):
            cfgs.append({"id": eid, "label": eid, "ephemeral": True, "returned": None, "mounts": [], "checks": []})
            probes[eid] = EP.as_probe(eid, T0)

        glob_snap = {"generated": T0, "hosts": list(ov_entries.values())}
        snap = {"hosts": [], "alerts": []}
        with mock.patch.object(CL, "pools", return_value={}), \
                mock.patch.object(CL, "_owner_is_admin", return_value=False), \
                mock.patch.object(CL, "_owner_can_see_pool", return_value=False), \
                mock.patch.object(CL.FO, "busy_ops", return_value={}):
            CL._hosts({"id": "proj-eq", "hosts": cfgs, "queues": []}, probes, False, glob_snap, snap, {}, [], pj_sd, T0)
        pj_entries = {e["id"]: e for e in snap["hosts"]}

        # 严守隐私隔离：项目快照 hosts[] 绝不出现他人任务名或本机敏感路径
        pj_blob = json.dumps(snap["hosts"], ensure_ascii=False)
        self.assertNotIn(secret_task, pj_blob)
        self.assertNotIn(secret_path, pj_blob)

        # 用真实渲染脚本里的 common.js hostState() 逐一比对工作台条目 vs 项目快照条目
        repo = Path(__file__).resolve().parents[1]
        html = CL.render_page("overview.html", {
            "generated": T0, "lan": {"ok": True}, "hosts": [], "projects": [], "archived": [],
            "ephemeral_ended": [], "colors": {}, "regs": [], "occ": {}, "notices": [], "wake": [],
            "event_cats": [], "event_kinds": {},
        }, "test")
        m = re.search(r"<script>([\s\S]*?)</script>", html)
        self.assertIsNotNone(m)
        script_file = Path(self.tmp.name) / "ov_state_eq.js"
        script_file.write_text(m.group(1), encoding="utf-8")
        pairs = [{"id": hid, "ov": ov_entries[hid], "pj": pj_entries[hid]} for hid in list(ov_entries)]
        js = (
            "const fs = require('fs'), path = require('path');"
            "const {mkCtx, run, freezeClock} = require(path.join(process.argv[1], 'tests/pages/dom.js'));"
            "const pairs = JSON.parse(process.argv[2]);"
            "const now = Number(process.argv[3]);"
            "const script = fs.readFileSync(process.argv[4], 'utf8');"
            "freezeClock(now * 1000);"
            "const C = mkCtx(script, {generated: now, lan: {ok: true}, hosts: [], projects: [], archived: [], ephemeral_ended: [], colors: {}, regs: [], occ: {}, notices: [], wake: [], event_cats: [], event_kinds: {}}, {hash: '#/'});"
            "C.__PAIRS = pairs; C.__NOW = now;"
            "const out = run(C, '__PAIRS.map(p => ({id: p.id, ov: hostState(p.ov, __NOW), pj: hostState(p.pj, __NOW)}))');"
            "process.stdout.write(JSON.stringify(out));"
        )
        proc = subprocess.run(
            ["node", "-e", js, str(repo), json.dumps(pairs, ensure_ascii=False), str(T0), str(script_file)],
            capture_output=True, text=True, check=True,
        )
        results = {r["id"]: r for r in json.loads(proc.stdout)}

        expected_all = [
            *[(hid, code, lbl, sub) for hid, _, _, code, lbl, sub in cases],
            ("colab-eq-idle", "idle", "空闲", "空闲"),
            ("colab-eq-stop", "draining", "暂停接新", "已下发停止"),
        ]
        for hid, exp_code, exp_lbl, exp_sub in expected_all:
            with self.subTest(host=hid):
                r = results[hid]
                self.assertEqual(r["ov"]["code"], exp_code, f"{hid} 工作台 code 不符：{r['ov']}")
                self.assertEqual(r["pj"]["code"], exp_code, f"{hid} 项目快照 code 不符：{r['pj']}")
                self.assertEqual(r["ov"]["label"], exp_lbl)
                self.assertEqual(r["pj"]["label"], exp_lbl)
                self.assertIn(exp_sub, r["ov"]["detail"])
                self.assertIn(exp_sub, r["pj"]["detail"])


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
                        # _shared_hosts 仅纳入共享集群盘主机（home[0] == "shared"，排除独立本机盘与临时盘，#739）
                        self.assertEqual(e["id"] in shared_ids, c.home[0] == "shared")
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

    def test_u4_ten_profiles_upstream_unsupported_and_frontend_drawer_equivalence(self):
        """#690 U4 真实上游集成断言：全部 10 类 CAP_PROFILES 经真实上游构造器（_host_entry / ephemeral.overview_hosts）
        下发 unsupported，经 users._clean_host 保留，且前端 common.js hostSupports/hostFeatures 与 hostDrawer
        「这台能做什么」块和后端 caps.supports() 100% 逐字等价。"""
        import json
        import re
        import shutil
        import subprocess
        from labmon import collect as COL
        from labmon import ephemeral as EP
        from labmon import overview as OV
        from labmon import users as U

        self.assertIsNotNone(shutil.which("node"), "需要 node 运行真实前端脚本断言")
        now = 1700003600.0
        with tempfile.TemporaryDirectory() as td:
            old_state = os.environ.get("LABMON_STATE")
            os.environ["LABMON_STATE"] = td
            try:
                entries: list[dict] = []
                expected_by_id: dict[str, dict[str, tuple[bool, str]]] = {}
                for pname, prof in CP.CAP_PROFILES.items():
                    if pname == "colab_ephemeral":
                        from labmon import projects as PJ
                        PJ.put_config("proj-a", 'id = "proj-a"\ntitle = "A"\n')
                        EP.push({
                            "host_id": prof.cfg["id"],
                            "project": prof.cfg["project"],
                            "label": prof.cfg["label"],
                            "instance_id": "inst-u4-1",
                            "accel": prof.cfg["accel"],
                            "cu_rate": prof.cfg["cu_rate"],
                            "started_at": now - 1200,
                            "cpu_count": prof.runtime_status["info"]["nproc"],
                            "mem": {"used_gb": 4.0, "limit_gb": 53.0},
                            "gpus": [{"index": 0, "uuid": "GPU-C", "name": "NVIDIA L4", "mem_total": 23034, "mem_used": 1000, "util": 50}],
                            "jobs": [],
                        }, t=now)
                        eph_list, _ = EP.overview_hosts([{"id": "proj-a", "title": "A"}], {}, {}, now + 1)
                        entry = next(e for e in eph_list if e["id"] == prof.cfg["id"])
                    else:
                        cfg = CF.host_defaults(dict(prof.cfg))
                        raw = {"status": prof.runtime_status, "log": [], "usage": [], "events": [], "clock": int(now), "stopped": ""}
                        entry = OV._host_entry(cfg, raw, None, False, None, Path(td), now, pool_map=prof.pool_map)
                        # #690 U4：_host_entry 不再产出过渡兼容字段 member_auto
                        self.assertNotIn("member_auto", entry, f"{pname}: _host_entry 不应再残留 member_auto 字段")
                        # 同步验证 config 权限/分类函数对配置态与无 member_auto 快照态 100% 等价
                        self.assertEqual(CF.member_owner(cfg), CF.member_owner(entry), pname)
                        self.assertEqual(CF.is_personal_host(cfg), CF.is_personal_host(entry), pname)
                        self.assertEqual(CF.host_kind(cfg), CF.host_kind(entry), pname)
                        self.assertEqual(CF.is_other_member_auto(cfg, "bob"), CF.is_other_member_auto(entry, "bob"), pname)
                        self.assertEqual(CF.is_other_private_host(cfg, "bob"), CF.is_other_private_host(entry, "bob"), pname)
                        self.assertEqual(CF.is_other_private_host(cfg, "carol"), CF.is_other_private_host(entry, "carol"), pname)

                    # 真实上游 unsupported 必须与 host_unsupported() 严格相等
                    c = CP.caps_of_entry(entry, pool_map=prof.pool_map)
                    rt = CP.host_runtime(entry)
                    self.assertEqual(entry.get("unsupported"), CP.host_unsupported(c, runtime=rt), pname)
                    # users._clean_host 在管理员与普通用户视图均完整保留 unsupported
                    for adm in (True, False):
                        cleaned = U._clean_host(entry, ["proj-a"], admin=adm)
                        self.assertEqual(cleaned.get("unsupported"), entry["unsupported"], f"{pname} admin={adm}")

                    entries.append(entry)
                    expected_by_id[entry["id"]] = {
                        fk: CP.supports(c, fk, runtime=rt) for fk in CP.FEATURE_NEEDS
                    }

                # 渲染真实 overview.html（含 _py_consts 注入的 FEATURE_META），在 Node 中逐一核对 10 档案 × 全量 FEATURE_NEEDS
                snap = {
                    "generated": now,
                    "hosts": entries,
                    "projects": [],
                    "regs": [],
                    "fleet": None,
                    "disk": None,
                    "ephemeral_ended": [],
                }
                html_text = COL.render_page("overview.html", snap, title="测试工作台")
                m = re.search(r"<script>([\s\S]*?)</script>", html_text)
                self.assertIsNotNone(m)
                js_code = m.group(1)
                probe_js = (
                    "const vm = require('vm');\n"
                    "const exp = " + json.dumps(expected_by_id, ensure_ascii=False) + ";\n"
                    "const featKeys = " + json.dumps(list(CP.FEATURE_NEEDS.keys()), ensure_ascii=False) + ";\n"
                    "const sandbox = {\n"
                    "  console, Date, Math, JSON, Object, Array, Map, Set, RegExp, Number, String, Boolean, Error, Promise, URL, URLSearchParams,\n"
                    "  encodeURIComponent, decodeURIComponent, setTimeout: () => 0, clearTimeout: () => {}, setInterval: () => 0, clearInterval: () => {},\n"
                    "  matchMedia: () => ({matches: false}), getComputedStyle: () => ({overflowY: 'auto'}),\n"
                    "  localStorage: {getItem: () => null, setItem: () => {}},\n"
                    "  sessionStorage: {getItem: () => null, setItem: () => {}},\n"
                    "  location: {protocol: 'file:', hash: '#/', pathname: '/', href: 'file:///overview.html', search: ''},\n"
                    "  history: {state: null, replaceState: () => {}, pushState: () => {}},\n"
                    "  document: {\n"
                    "    title: '', hidden: false, activeElement: null,\n"
                    "    body: {classList: {contains: () => false, toggle: () => {}, add: () => {}, remove: () => {}}, appendChild: () => {}},\n"
                    "    documentElement: {dataset: {}, style: {setProperty: () => {}}, addEventListener: () => {}, classList: {contains: () => false, toggle: () => {}, add: () => {}, remove: () => {}}},\n"
                    "    getElementById: () => ({innerHTML: '', children: [], offsetHeight: 48, style: {}, classList: {contains: () => false, toggle: () => {}, add: () => {}, remove: () => {}}, querySelector: () => null, querySelectorAll: () => [], addEventListener: () => {}, setAttribute: () => {}}),\n"
                    "    querySelector: () => null, querySelectorAll: () => [],\n"
                    "    addEventListener: () => {},\n"
                    "    createElement: () => ({style: {}, classList: {add: () => {}, remove: () => {}}, setAttribute: () => {}, appendChild: () => {}}),\n"
                    "  },\n"
                    "  addEventListener: () => {},\n"
                    "};\n"
                    "sandbox.window = sandbox; sandbox.self = sandbox; sandbox.top = sandbox; sandbox.globalThis = sandbox;\n"
                    "sandbox.__exp = exp; sandbox.__featKeys = featKeys;\n"
                    "vm.createContext(sandbox);\n"
                    "vm.runInContext(" + json.dumps(js_code) + ", sandbox);\n"
                    "const res = vm.runInContext(`(() => {\n"
                    "  const errs = [];\n"
                    "  if (FEATURE_META.length !== __featKeys.length) errs.push('FEATURE_META length mismatch');\n"
                    "  for (const h of D.hosts) {\n"
                    "    const ex = __exp[h.id];\n"
                    "    const feats = hostFeatures(h);\n"
                    "    if (feats.length !== __featKeys.length) errs.push(h.id + ': hostFeatures len');\n"
                    "    for (const fk of __featKeys) {\n"
                    "      const [eOk, eWhy] = ex[fk];\n"
                    "      const got = hostSupports(h, fk);\n"
                    "      if (got.ok !== eOk || got.why !== eWhy) errs.push(h.id + '.' + fk + ': got=' + JSON.stringify(got) + ' exp=' + JSON.stringify([eOk, eWhy]));\n"
                    "    }\n"
                    "    const drw = hostDrawer(h.id);\n"
                    "    if (!drw.includes('这台能做什么')) errs.push(h.id + ': drawer missing 这台能做什么');\n"
                    "    const noCount = feats.filter(x => !x.ok).length;\n"
                    "    if (!drw.includes('支持 ' + (feats.length - noCount) + ' · 不支持 ' + noCount)) errs.push(h.id + ': drawer summary mismatch');\n"
                    "    for (const f of feats.filter(x => !x.ok)) {\n"
                    "      if (!drw.includes(esc(f.why))) errs.push(h.id + ': drawer missing why for ' + f.key);\n"
                    "    }\n"
                    "  }\n"
                    "  return {errs, n: D.hosts.length};\n"
                    "})()`, sandbox);\n"
                    "if (res.errs.length) { console.error(res.errs.join('\\n')); process.exit(1); }\n"
                    "console.log('OK:' + res.n);\n"
                )
                r = subprocess.run(["node"], input=probe_js, capture_output=True, text=True, timeout=20)
                self.assertEqual(r.returncode, 0, f"前端 10 档案单源校验失败：\n{r.stderr}\n{r.stdout}")
                self.assertIn(f"OK:{len(CP.CAP_PROFILES)}", r.stdout)
            finally:
                if old_state is None:
                    os.environ.pop("LABMON_STATE", None)
                else:
                    os.environ["LABMON_STATE"] = old_state

    def test_u4_docs_caps_matrix_anti_drift(self):
        """#690 U4 文档防漂移断言：docs/workbench.md 主机能力对照表必须与 caps.render_caps_matrix_md() 严格一致，
        文档四件套与 docs/concepts.md 必须同步登记单源能力机制。"""
        root = Path(__file__).resolve().parent.parent
        self.assertEqual(set(CP.CAP_PROFILE_SHORT.keys()), set(CP.CAP_PROFILES.keys()))
        wb = (root / "docs" / "workbench.md").read_text(encoding="utf-8")
        begin = "<!-- BEGIN:HOST_CAPS_MATRIX -->"
        end = "<!-- END:HOST_CAPS_MATRIX -->"
        self.assertIn(begin, wb, "docs/workbench.md 缺少 HOST_CAPS_MATRIX 起始标记")
        self.assertIn(end, wb, "docs/workbench.md 缺少 HOST_CAPS_MATRIX 结束标记")
        doc_table = wb.split(begin, 1)[1].split(end, 1)[0].strip()
        expected = CP.render_caps_matrix_md().strip()
        self.assertEqual(
            doc_table,
            expected,
            "docs/workbench.md 主机能力对照表已与 labmon/caps.py FEATURE_NEEDS / CAP_PROFILES 漂移，请用 caps.render_caps_matrix_md() 同步更新",
        )
        for rel, needle in (
            ("docs/workbench.md", "这台能做什么"),
            ("docs/api.md", "pool_join"),
            ("docs/intro.html", "这台能做什么"),
            ("labmon/overview_js/help.js", "这台能做什么"),
            ("docs/schema.md", "unsupported"),
            ("docs/concepts.md", "host_unsupported"),
            ("docs/concepts.md", "render_caps_matrix_md"),
        ):
            txt = (root / rel).read_text(encoding="utf-8")
            self.assertIn(needle, txt, f"{rel} 缺少单源能力说明关键字：{needle}")

    def test_u4_ratchet_baseline_is_zero(self):
        """#690 U4：tests/caps_ratchet.json 非白名单文件基线须彻底清零。"""
        import json

        root = Path(__file__).resolve().parent.parent
        raw = json.loads((root / "tests" / "caps_ratchet.json").read_text(encoding="utf-8"))
        self.assertEqual(raw.get("files"), {}, "tests/caps_ratchet.json 的 files 基线应已彻底清零为空字典")


if __name__ == "__main__":
    unittest.main()

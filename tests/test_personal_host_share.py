"""Issue #481 PR 1 端到端集成测试：三类独立主机唯一分类、配置/快照等价性、管理权与使用权解耦、目录围栏不豁免管理员与 worker 硬隔离。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests import fixtures

T0 = 1_760_000_000.0


class PersonalHostShareP1Test(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.state = self.base / "state"
        self.hosts_path = self.base / "hosts.toml"
        self.env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(self.state),
            "LABMON_HOSTS": str(self.hosts_path),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
            "LABMON_LAN": "off",
        })
        self.env.start()
        from labmon import config as CF, overview as OV, projects as PJ, users as U
        self.CF, self.OV, self.PJ, self.U = CF, OV, PJ, U
        self.OV._SENT.clear()
        fixtures.add_account("boss", "admin", "init", t=T0)
        fixtures.add_account("boss2", "admin", "boss", t=T0)
        fixtures.add_account("bob", "user", "boss", t=T0)
        fixtures.add_account("alice", "user", "boss", t=T0)
        fixtures.add_account("carol", "user", "boss", t=T0)

    def tearDown(self):
        self.OV._SENT.clear()
        self.env.stop()
        self.tmp.cleanup()

    def _ident(self, name: str, role: str):
        scopes = frozenset({"read", "project", "admin", "deploy"}) if role == "admin" else frozenset({"read", "project"})
        return self.U.Ident(name, role, scopes, "token", f"tok-{name}")

    def test_config_vs_snapshot_classification_equivalence_matrix(self):
        """矩阵 1：全类型主机配置态 vs 真实 overview._host_entry() 快照态分类 100% 等价，无 public_standalone 过渡键且不泄露 users。"""
        CF, OV = self.CF, self.OV
        sd = self.state / "overview"
        sd.mkdir(parents=True, exist_ok=True)
        cases = [
            # (描述, 原始主机配置, 期望 host_owner, is_personal, is_public_standalone, host_kind, shared_count)
            ("公共固定独立机(无users)", {"id": "pub-empty", "ssh": "u@203.0.113.1", "standalone": True},
             None, False, True, "public", 0),
            ("公共固定独立机(有users)", {"id": "pub-users", "ssh": "u@203.0.113.2", "standalone": True, "users": ["alice", "bob"]},
             None, False, True, "public", 0),
            ("公共固定独立机(有urp)", {"id": "pub-urp", "transport": "agent", "standalone": True, "user_root_prefix": "/srv/u/{user}"},
             None, False, True, "public", 0),
            ("个人私有独立机(普通用户)", {"id": "bob-priv", "ssh": "u@203.0.113.10", "standalone": True, "owner": "bob", "users": ["bob"]},
             "bob", True, False, "personal", 0),
            ("个人私有独立机(管理员)", {"id": "boss-priv", "transport": "agent", "standalone": True, "owner": "boss", "users": ["boss"]},
             "boss", True, False, "personal", 0),
            ("个人已共享独立机(共享给普通用户)", {"id": "bob-sh-u", "ssh": "u@203.0.113.11", "standalone": True, "owner": "bob", "users": ["bob", "alice"]},
             "bob", True, False, "owner_shared", 1),
            ("个人已共享独立机(共享给普通用户+管理员)", {"id": "bob-sh-ua", "transport": "agent", "standalone": True, "owner": "bob", "users": ["bob", "alice", "boss"]},
             "bob", True, False, "owner_shared", 2),
            ("自动接入组员服务器(普通用户)", {"id": "ma-bob", "ssh": "u@10.0.0.5", "platform_kind": "scm", "member_auto": True, "member_account": "bob", "users": ["bob"]},
             "bob", True, False, "personal", 0),
            ("自动接入组员服务器(管理员)", {"id": "ma-boss", "ssh": "u@10.0.0.6", "platform_kind": "scm", "member_auto": True, "member_account": "boss", "users": ["boss"]},
             "boss", True, False, "personal", 0),
            ("SCM集群公共机", {"id": "scm-1", "ssh": "u@10.0.0.1", "platform_kind": "scm", "users": ["alice"]},
             None, False, False, "public", 0),
            ("借用机", {"id": "brw-1", "ssh": "u@10.0.0.2", "platform_kind": "scm", "borrow": {"holder": "张三", "since": T0}},
             None, False, False, "public", 0),
        ]
        for desc, raw, exp_owner, exp_personal, exp_pub_sa, exp_kind, exp_sc in cases:
            cfg = CF.host_defaults(dict(raw))
            snap_e = OV._host_entry(cfg, None, None, False, None, sd, T0)
            with self.subTest(case=desc):
                self.assertNotIn("public_standalone", snap_e)
                self.assertNotIn("users", snap_e, "快照条目绝不能暴露 users 白名单")
                self.assertEqual(snap_e["host_kind"], exp_kind)
                self.assertEqual(snap_e["shared_count"], exp_sc)
                # 配置态与快照态全部唯一原语严格等价
                self.assertEqual(CF.host_owner(cfg), exp_owner)
                self.assertEqual(CF.host_owner(snap_e), exp_owner)
                self.assertEqual(CF.is_personal_host(cfg), exp_personal)
                self.assertEqual(CF.is_personal_host(snap_e), exp_personal)
                self.assertEqual(CF.is_public_standalone(cfg), exp_pub_sa)
                self.assertEqual(CF.is_public_standalone(snap_e), exp_pub_sa)
                self.assertEqual(CF.host_kind(cfg), exp_kind)
                self.assertEqual(CF.host_kind(snap_e), exp_kind)
                self.assertEqual(CF.is_other_private_host(cfg, None), exp_personal)
                self.assertEqual(CF.is_other_private_host(snap_e, None), exp_personal)
                self.assertEqual(len(CF.host_shared_users(cfg)), exp_sc)

    def test_permissions_projection_and_http_zero_manage_matrix(self):
        """矩阵 2：3 类独立机 × 5 种身份的可见性、脱敏、零管理权（含被共享管理员 HTTP 全路由 403）与 set_host_users 保护。"""
        from labmon import api as API, serve as SV
        CF, OV, PJ, U = self.CF, self.OV, self.PJ, self.U

        self.hosts_path.write_text(
            '[[hosts]]\nid = "pub-fix"\nlabel = "公共固定机"\nssh = "u@203.0.113.1"\nstandalone = true\nshare = "private"\nssh_key = "managed"\nusers = ["alice", "bob"]\n\n'
            '[[hosts]]\nid = "bob-priv"\nlabel = "Bob私有"\nssh = "u@203.0.113.2"\nstandalone = true\nshare = "private"\nssh_key = "managed"\nowner = "bob"\nusers = ["bob"]\n\n'
            '[[hosts]]\nid = "bob-shared"\nlabel = "Bob共享"\nssh = "u@203.0.113.3"\nstandalone = true\nshare = "private"\nssh_key = "managed"\nowner = "bob"\nusers = ["bob", "alice", "boss"]\n\n'
            '[[hosts]]\nid = "bob-ag"\nlabel = "BobAgent共享"\ntransport = "agent"\nstandalone = true\nshare = "private"\nowner = "bob"\nusers = ["bob", "boss"]\n'
        )
        PJ.put_config("p-bob", 'id = "p-bob"\ntitle = "Bob项目"\n', owner="bob")
        PJ.put_config("p-alice", 'id = "p-alice"\ntitle = "Alice项目"\n', owner="alice")
        PJ.put_config("p-boss", 'id = "p-boss"\ntitle = "Boss项目"\n', owner="boss")
        PJ.put_config("p-carol", 'id = "p-carol"\ntitle = "Carol项目"\n', owner="carol")

        bob = self._ident("bob", "user")
        alice = self._ident("alice", "user")
        boss = self._ident("boss", "admin")
        boss2 = self._ident("boss2", "admin")
        carol = self._ident("carol", "user")

        raw_map = {h["id"]: h for h in CF.active_hosts()}
        # 1. is_other_private_host / may_host / can_manage_host 3×5 矩阵
        # pub-fix: 公共固定机（alice/bob/boss/boss2 可用，carol 未列入 users 不可用；仅管理员可管）
        self.assertTrue(U.may_host(bob, "pub-fix"))
        self.assertTrue(U.may_host(alice, "pub-fix"))
        self.assertTrue(U.may_host(boss, "pub-fix"))
        self.assertTrue(U.may_host(boss2, "pub-fix"))
        self.assertFalse(U.may_host(carol, "pub-fix"))
        self.assertTrue(U.can_manage_host(boss, raw_map["pub-fix"]))
        self.assertFalse(U.can_manage_host(bob, raw_map["pub-fix"]))

        # bob-priv: 个人私有（仅 bob 可用可管，连 boss/boss2 均不可用不可管）
        self.assertTrue(U.may_host(bob, "bob-priv"))
        for other in (alice, boss, boss2, carol):
            self.assertFalse(U.may_host(other, "bob-priv"), other.name)
            self.assertFalse(U.can_manage_host(other, raw_map["bob-priv"]), other.name)
        self.assertTrue(U.can_manage_host(bob, raw_map["bob-priv"]))

        # bob-shared: 个人已共享给 alice 与 boss（bob/alice/boss 可用，boss2/carol 不可用；仅 bob 本人可管，boss 零管理权！）
        for u_ok in (bob, alice, boss):
            self.assertTrue(U.may_host(u_ok, "bob-shared"), u_ok.name)
        for u_no in (boss2, carol):
            self.assertFalse(U.may_host(u_no, "bob-shared"), u_no.name)
        self.assertTrue(U.can_manage_host(bob, raw_map["bob-shared"]))
        for non_owner in (alice, boss, boss2, carol):
            self.assertFalse(U.can_manage_host(non_owner, raw_map["bob-shared"]), non_owner.name)
            with self.assertRaises(U.Denied) as cm:
                U.need_external_host(non_owner, "bob-shared")
            self.assertEqual(cm.exception.code, 403)
            with self.assertRaises(U.Denied) as cm2:
                U.need_host_manage(non_owner, "bob-shared")
            self.assertEqual(cm2.exception.code, 403)

        # 2. 真实 _host_entry() + users.view() 快照投影脱敏矩阵
        sd = self.state / "overview"
        sd.mkdir(parents=True, exist_ok=True)
        shared_st = {
            "t": T0,
            "info": {"gpus": [{"i": 0, "uuid": "GPU-0", "name": "RTX 4090", "mem_mb": 24576, "used_mb": 8000, "util": 50}]},
            "running": [
                {"project": "p-bob", "name": "bob_secret_job", "pid": 1001, "gpus": ["GPU-0"], "t0": T0 - 60, "use": {"vram": 4096}},
                {"project": "p-boss", "name": "boss_job", "pid": 1002, "gpus": ["GPU-0"], "t0": T0 - 30, "use": {"vram": 2048}},
                {"project": "p-alice", "name": "alice_job", "pid": 1003, "gpus": ["GPU-0"], "t0": T0 - 10, "use": {"vram": 1024}},
            ],
            "waiting": [
                {"project": "p-bob", "name": "bob_wait", "why": "显存不够"},
                {"project": "p-boss", "name": "boss_wait", "why": "显存不够"},
            ],
            "queues": [
                {"project": "p-bob", "root": "/work/projects/p-bob", "jobs": "q.txt"},
                {"project": "p-boss", "root": "/work/users/boss/projects/p-boss", "jobs": "q.txt"},
            ],
        }
        e_pub = OV._host_entry(raw_map["pub-fix"], None, None, False, None, sd, T0)
        e_priv = OV._host_entry(raw_map["bob-priv"], None, None, False, None, sd, T0)
        e_sh = OV._host_entry(raw_map["bob-shared"], {"status": shared_st}, None, False, None, sd, T0)
        e_sh["worker_up"] = True
        full_snap = {
            "generated": T0, "lan": {"ok": True},
            "hosts": [e_pub, e_priv, e_sh],
            "projects": [{"id": "p-bob"}, {"id": "p-alice"}, {"id": "p-boss"}, {"id": "p-carol"}],
            "regs": [
                {"host": "bob-shared", "queues": [
                    {"project": "p-bob", "root": "/work/projects/p-bob", "jobs": "q.txt"},
                    {"project": "p-boss", "root": "/work/users/boss/projects/p-boss", "jobs": "q.txt"},
                ]},
            ],
        }
        from labmon import state as ST
        ST.save_json(sd / "snapshot.json", full_snap)

        # 未共享管理员 boss2：只能看到 pub-fix，彻底看不到 bob-priv 与 bob-shared
        v_boss2 = U.view(boss2, full_snap)
        self.assertEqual([h["id"] for h in v_boss2["hosts"]], ["pub-fix"])

        # 被共享管理员 boss：可见 pub-fix 与 bob-shared（不可见 bob-priv），且 bob-shared 上 bob/alice 的任务严格匿名脱敏
        v_boss = U.view(boss, full_snap)
        self.assertEqual([h["id"] for h in v_boss["hosts"]], ["pub-fix", "bob-shared"])
        vh_sh_boss = next(h for h in v_boss["hosts"] if h["id"] == "bob-shared")
        self.assertEqual(vh_sh_boss["host_kind"], "owner_shared")
        self.assertEqual(vh_sh_boss["shared_count"], 2)
        self.assertNotIn("users", vh_sh_boss)
        boss_blob = json.dumps(vh_sh_boss, ensure_ascii=False)
        self.assertIn("boss_job", boss_blob)
        self.assertNotIn("bob_secret_job", boss_blob)
        self.assertNotIn("alice_job", boss_blob)
        self.assertNotIn("bob_wait", boss_blob)
        self.assertNotIn("/work/projects/p-bob", boss_blob)
        self.assertEqual(sum(1 for j in vh_sh_boss["status"]["running"] if j.get("other")), 2)

        # 被共享普通成员 alice：可见 pub-fix 与 bob-shared，看不到 bob-priv，bob/boss 任务脱敏
        v_alice = U.view(alice, full_snap)
        self.assertEqual(sorted(h["id"] for h in v_alice["hosts"]), ["bob-shared", "pub-fix"])
        vh_sh_alice = next(h for h in v_alice["hosts"] if h["id"] == "bob-shared")
        alice_blob = json.dumps(vh_sh_alice, ensure_ascii=False)
        self.assertIn("alice_job", alice_blob)
        self.assertNotIn("bob_secret_job", alice_blob)
        self.assertNotIn("boss_job", alice_blob)

        # 未共享普通用户 carol：三台都不可见
        v_carol = U.view(carol, full_snap)
        self.assertEqual(v_carol["hosts"], [])

        # 3. GET /api/hosts 脱敏：仅机主与公共机管理员看到 users 和 ssh_key_fp
        with mock.patch("labmon.api.PF.ssh_key_info", return_value={"fingerprint": "SHA256:secretfp"}):
            h_boss = {h["id"]: h for h in API.hosts(who=boss)["hosts"]}
            self.assertEqual(set(h_boss), {"pub-fix", "bob-shared", "bob-ag"})
            self.assertEqual(h_boss["pub-fix"]["ssh_key_fp"], "SHA256:secretfp")
            self.assertEqual(h_boss["pub-fix"]["users"], ["alice", "bob"])
            self.assertEqual(h_boss["pub-fix"]["host_kind"], "public")
            # boss 看 bob-shared：被共享管理员不看 users 也不看 ssh_key_fp！
            self.assertIsNone(h_boss["bob-shared"]["ssh_key_fp"])
            self.assertNotIn("users", h_boss["bob-shared"])
            self.assertEqual(h_boss["bob-shared"]["host_kind"], "owner_shared")
            self.assertEqual(h_boss["bob-shared"]["shared_count"], 2)
            # bob 看自己的 bob-shared：机主本人看到 users 和 ssh_key_fp
            h_bob = {h["id"]: h for h in API.hosts(who=bob)["hosts"]}
            self.assertEqual(h_bob["bob-shared"]["ssh_key_fp"], "SHA256:secretfp")
            self.assertEqual(h_bob["bob-shared"]["users"], ["bob", "alice", "boss"])
            self.assertIsNone(h_bob["pub-fix"]["ssh_key_fp"])
            self.assertNotIn("users", h_bob["pub-fix"])

        # 4. api.worker("status") 对被共享管理员走脱敏 _worker_status_text
        res_st = API.worker("status", "bob-shared", [], own=False, who=boss)
        self.assertEqual(res_st["rc"], 0)
        self.assertIn("boss_job", res_st["out"])
        self.assertNotIn("bob_secret_job", res_st["out"])
        self.assertNotIn("alice_job", res_st["out"])

        # 5. HTTP 端到端零管理权矩阵（被共享管理员 boss 对 bob-shared / bob-ag 一律 403）
        tok_boss = fixtures.make_token("boss", role="admin", scopes=("admin", "deploy", "project", "read"))
        tok_bob = fixtures.make_token("bob", role="user", scopes=("project", "read"))
        with mock.patch.object(SV.LS, "primary", return_value=True):
            srv = SV.Server(("127.0.0.1", 0), [])
            import threading
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                def call(method, path, body=None, tok=tok_boss):
                    import urllib.error
                    import urllib.request
                    data = None if body is None else json.dumps(body).encode()
                    hdrs = {"Authorization": f"Bearer {tok}"}
                    if data is not None:
                        hdrs["Content-Type"] = "application/json"
                    req = urllib.request.Request(base + path, data=data, headers=hdrs, method=method)
                    try:
                        with urllib.request.urlopen(req, timeout=5) as r:
                            return r.status, json.loads(r.read().decode())
                    except urllib.error.HTTPError as e:
                        return e.code, json.loads(e.read().decode())

                # 外部机编辑/删除/测连通/换钥/换令牌：被共享管理员一律 403
                self.assertEqual(call("PUT", "/api/hosts/external/bob-shared", {"label": "hack"})[0], 403)
                self.assertEqual(call("DELETE", "/api/hosts/external/bob-shared", {})[0], 403)
                self.assertEqual(call("POST", "/api/hosts/external/bob-shared/test", {})[0], 403)
                self.assertEqual(call("POST", "/api/hosts/external/bob-shared/key", {})[0], 403)
                self.assertEqual(call("POST", "/api/hosts/external/bob-ag/token", {})[0], 403)
                # worker start/stop/limit 与整机 drain/undrain 与 host return/restore：被共享管理员一律 403
                for p, b in (
                    ("/api/worker/start", {"host": "bob-shared"}),
                    ("/api/worker/stop", {"host": "bob-shared"}),
                    ("/api/worker/limit", {"host": "bob-shared", "args": ["t=1"]}),
                    ("/api/override/drain", {"target": "bob-shared"}),
                    ("/api/override/undrain", {"target": "bob-shared"}),
                    ("/api/host/return", {"id": "bob-shared"}),
                    ("/api/host/restore", {"id": "bob-shared"}),
                ):
                    st, r = call("POST", p, b)
                    self.assertEqual(st, 403, (p, r))
                # worker clean 在他人共享个人机上：不带 --project 或指定机主项目均 403；指定管理员自己项目才放行
                self.assertEqual(call("POST", "/api/worker/clean", {"host": "bob-shared"})[0], 403)
                self.assertEqual(call("POST", "/api/worker/clean", {"host": "bob-shared", "project": "p-bob"})[0], 403)
                with mock.patch.object(SV.W, "run_out", return_value=(0, "dry ok\n")):
                    st_ok, r_ok = call("POST", "/api/worker/clean", {"host": "bob-shared", "project": "p-boss"})
                    self.assertEqual(st_ok, 200, r_ok)
                # 受控队列 API 在他人共享个人机上：查看/编辑机主项目一律 403
                self.assertEqual(call("GET", "/api/queue/ls?project=p-bob&host=bob-shared")[0], 403)
                self.assertEqual(call("POST", "/api/queue/add", {"project": "p-bob", "host": "bob-shared", "jobs": "q.txt", "lines": ["a | echo 1"]})[0], 403)
                # 机主 bob 编辑自己已共享主机 label 时，不误清空 users 白名单
                with mock.patch("labmon.exthost.PF.ensure_ssh_key", return_value={"pubkey": "ssh-ed25519 AAA", "fingerprint": "SHA256:fp", "auth_cmd": "ok"}), \
                     mock.patch("labmon.exthost.PF.ssh_key_info", return_value={"fingerprint": "SHA256:fp"}):
                    st_e, r_e = call("PUT", "/api/hosts/external/bob-shared", {"label": "Bob新名"}, tok=tok_bob)
                    self.assertEqual(st_e, 200, r_e)
                    self.assertEqual(r_e["host"]["users"], ["bob", "alice", "boss"])
            finally:
                srv.shutdown()
                srv.server_close()

        # 6. set_host_users(removing=False) 跳过个人机，绝不误删共享授权；removing=True 删号照常清理
        with self.assertRaises(CF.ConfigError):
            CF.set_host_users("carol", ["bob-shared"], "boss")
        CF.set_host_users("alice", [], "boss")
        after_pub = {h["id"]: h for h in CF.user_hosts()}
        self.assertEqual(after_pub["bob-shared"].get("users"), ["bob", "alice", "boss"], "改公共机分配绝不能误删他人共享授权")
        self.assertNotIn("alice", after_pub["pub-fix"].get("users") or [])
        U.remove("alice", "boss")
        after_rm = {h["id"]: h for h in CF.user_hosts()}
        self.assertEqual(after_rm["bob-shared"].get("users"), ["bob", "boss"], "删号 removing=True 须清理被删账号在他人共享机的授权")

    def test_fence_no_admin_exemption_and_no_allow_outside_exemption(self):
        """矩阵 3：个人共享独立机目录围栏不豁免管理员，且非机主绝不受机主 allow_outside_root 豁免。"""
        from labmon import queuectl as QCTL, workerctl as WCTL
        CF, PJ = self.CF, self.PJ

        work = self.base / "bob_work"
        work.mkdir(parents=True, exist_ok=True)
        self.hosts_path.write_text(
            f'[[hosts]]\nid = "bob-sh"\nlabel = "Bob共享机"\nssh = "u@203.0.113.10"\nstandalone = true\nshare = "private"\n'
            f'owner = "bob"\nusers = ["bob", "alice", "boss"]\ndata_root = "{work}"\nallow_outside_root = true\n\n'
            f'[[hosts]]\nid = "bob-urp"\nlabel = "Bob自定义围栏"\ntransport = "agent"\nstandalone = true\nshare = "private"\n'
            f'owner = "bob"\nusers = ["bob", "boss"]\ndata_root = "{work}"\nuser_root_prefix = "{work}/guests/{{user}}"\n\n'
            f'[[hosts]]\nid = "pub-sa"\nlabel = "公共独立机"\nssh = "u@203.0.113.20"\nstandalone = true\nshare = "private"\n'
            f'users = ["alice"]\ndata_root = "{work}"\n'
        )
        PJ.put_config("p-bob", 'id = "p-bob"\n', owner="bob")
        PJ.put_config("p-boss", 'id = "p-boss"\n', owner="boss")
        PJ.put_config("p-alice", 'id = "p-alice"\n', owner="alice")

        bob = self._ident("bob", "user")
        alice = self._ident("alice", "user")
        boss = self._ident("boss", "admin")
        h_map = {h["id"]: h for h in CF.active_hosts()}

        # 1. 机主本人不受围栏约束，且享受 allow_outside_root
        self.assertEqual(QCTL.user_root_prefix_for(bob, host_cfg=h_map["bob-sh"]), (None, "", False))
        QCTL.check_user_root_fence(bob, str(work / "projects" / "p-bob"), host_cfg=h_map["bob-sh"])
        QCTL.check_user_root_fence(bob, "/tmp/bob-git-repo", host_cfg=h_map["bob-sh"])
        self.assertIsNone(WCTL._check_standalone_root(h_map["bob-sh"], "/tmp/bob-git-repo", who=bob))

        # 2. 被共享管理员 boss：强制围栏至 <data_root>/users/boss/projects/<项目>/，绝不受机主 allow_outside_root 豁免！
        pref_boss, desc_boss, req_child = QCTL.user_root_prefix_for(boss, host_cfg=h_map["bob-sh"])
        self.assertEqual(pref_boss, str(work / "users" / "boss" / "projects"))
        self.assertIn("Bob共享机", desc_boss)
        self.assertTrue(req_child)
        QCTL.check_user_root_fence(boss, str(work / "users" / "boss" / "projects" / "p-boss"), host_cfg=h_map["bob-sh"])
        for bad_dir in (
            work / "projects" / "p-boss",
            work / "projects" / "p-bob",
            work / "users" / "bob" / "projects" / "p-boss",
            work / "users" / "boss" / "projects",
            Path("/tmp/boss-outside"),
        ):
            with self.assertRaises(QCTL.QueueError) as cm:
                QCTL.check_user_root_fence(boss, str(bad_dir), host_cfg=h_map["bob-sh"])
            self.assertEqual(cm.exception.code, 403, bad_dir)
        # workerctl._check_standalone_root 对非机主也不豁免 allow_outside_root
        self.assertIsNotNone(WCTL._check_standalone_root(h_map["bob-sh"], "/tmp/boss-outside", who=boss))
        # queuectl.new_queue 对被共享管理员同样拦截越界目录（即使 allow_outside_root=True）
        with self.assertRaises(QCTL.QueueError) as cm_nq:
            QCTL.new_queue(boss, "p-boss", "bob-sh", "q1.txt", root=str(work / "projects" / "p-boss"))
        self.assertEqual(cm_nq.exception.code, 403)
        with self.assertRaises(QCTL.QueueError) as cm_nq2:
            QCTL.new_queue(boss, "p-boss", "bob-sh", "q1.txt", root="/tmp/boss-outside")
        self.assertEqual(cm_nq2.exception.code, 403)

        # 3. 显式 user_root_prefix 同样对被共享管理员生效
        pref_urp, _, rc_urp = QCTL.user_root_prefix_for(boss, host_cfg=h_map["bob-urp"])
        self.assertEqual(pref_urp, str(work / "guests" / "boss"))
        self.assertFalse(rc_urp)
        QCTL.check_user_root_fence(boss, str(work / "guests" / "boss" / "p-boss"), host_cfg=h_map["bob-urp"])
        with self.assertRaises(QCTL.QueueError):
            QCTL.check_user_root_fence(boss, str(work / "projects" / "p-boss"), host_cfg=h_map["bob-urp"])

        # 4. 被共享普通用户 alice 同样受强围栏且不受 allow_outside_root 豁免
        pref_alice, _, _ = QCTL.user_root_prefix_for(alice, host_cfg=h_map["bob-sh"])
        self.assertEqual(pref_alice, str(work / "users" / "alice" / "projects"))
        self.assertIsNotNone(WCTL._check_standalone_root(h_map["bob-sh"], "/tmp/alice-outside", who=alice))

        # 5. project_init 对被共享管理员建到 users/boss/projects/<项目>/，而非机主 projects/
        captured: list[str] = []
        with mock.patch.object(WCTL, "ssh", side_effect=lambda h, cmd, stdin="": (captured.append(cmd), (0, "ok"))[1]), \
             mock.patch.object(WCTL, "committed", return_value="# readme"):
            rc, _ = WCTL.project_init("bob-sh", "p-boss", who=boss)
            self.assertEqual(rc, 0)
            self.assertIn("users/boss/projects/p-boss/code", captured[-1])
            self.assertNotIn(" projects/p-boss", captured[-1])

        # 6. 公共固定独立机（owner 留空）仍对管理员豁免、对普通用户围栏
        self.assertEqual(QCTL.user_root_prefix_for(boss, host_cfg=h_map["pub-sa"]), (None, "", False))
        self.assertEqual(QCTL.user_root_prefix_for(alice, host_cfg=h_map["pub-sa"])[0], str(work / "users" / "alice" / "projects"))

    def test_worker_allowed_projects_restrict_env_rebalance_and_notify_isolation(self):
        """矩阵 4：_host_allowed_projects / sched.json allowed_projects / LABMON_RESTRICT_PROJECTS / rebalance / miss 通知隔离。"""
        from labmon import agent as AG, labmon_agent as LA, rebalance as RB, serve as SV, workerctl as WCTL
        CF, OV, PJ = self.CF, self.OV, self.PJ

        self.hosts_path.write_text(
            '[[hosts]]\nid = "bob-sh"\nlabel = "Bob共享"\nssh = "u@203.0.113.10"\nstandalone = true\nshare = "private"\nowner = "bob"\nusers = ["bob", "alice", "boss"]\n\n'
            '[[hosts]]\nid = "boss-priv"\nlabel = "Boss私有"\ntransport = "agent"\nstandalone = true\nshare = "private"\nowner = "boss"\nusers = ["boss"]\n\n'
            '[[hosts]]\nid = "pub-sa"\nlabel = "公共独立机"\nssh = "u@203.0.113.20"\nstandalone = true\nshare = "private"\nusers = ["alice", "carol"]\n'
        )
        PJ.put_config("p-bob", 'id = "p-bob"\n', owner="bob")
        PJ.put_config("p-alice", 'id = "p-alice"\n', owner="alice")
        PJ.put_config("p-boss", 'id = "p-boss"\n', owner="boss")
        PJ.put_config("p-carol", 'id = "p-carol"\n', owner="carol")
        PJ.put_config("p-legacy", 'id = "p-legacy"\n', owner=None)

        h_map = {h["id"]: h for h in CF.active_hosts()}
        # 1. _host_allowed_projects 覆盖机主 + 全部被共享成员（含普通与管理员），绝不含未共享成员 carol
        self.assertEqual(OV._host_allowed_projects(h_map["bob-sh"]), {"p-bob", "p-alice", "p-boss", "p-legacy"})
        self.assertEqual(OV._host_allowed_projects(h_map["boss-priv"]), {"p-boss", "p-legacy"})
        self.assertIsNone(OV._host_allowed_projects(h_map["pub-sa"]))

        # 2. _to_worker 为所有个人独立机下发 sched.json allowed_projects，并过滤 eta.json
        _, for_host = OV._to_worker(
            [
                {"id": "p-bob", "running": [{"id": "j1", "eta_ts": T0 + 600}]},
                {"id": "p-alice", "running": [{"id": "j2", "eta_ts": T0 + 600}]},
                {"id": "p-carol", "running": [{"id": "j3", "eta_ts": T0 + 600}]},
            ],
            T0,
            {"weight": {"p-bob": 1, "p-alice": 1, "p-carol": 1}, "pause": {}, "focus": {}, "owner": {}},
        )
        out_sh = for_host(h_map["bob-sh"])
        self.assertEqual(out_sh["sched.json"]["allowed_projects"], ["p-alice", "p-bob", "p-boss", "p-legacy"])
        self.assertIn("p-bob|j1", out_sh["eta.json"]["jobs"])
        self.assertIn("p-alice|j2", out_sh["eta.json"]["jobs"])
        self.assertNotIn("p-carol|j3", out_sh["eta.json"]["jobs"])
        out_boss = for_host(h_map["boss-priv"])
        self.assertEqual(out_boss["sched.json"]["allowed_projects"], ["p-boss", "p-legacy"])
        out_pub = for_host(h_map["pub-sa"])
        self.assertIn("allowed_projects", out_pub["sched.json"])
        self.assertIsNone(out_pub["sched.json"]["allowed_projects"])

        # 3. 启动环境变量 LABMON_RESTRICT_PROJECTS=1（SSH + Agent + labmon_agent 客户端三处一致）
        self.assertIn("LABMON_RESTRICT_PROJECTS=1", WCTL.worker_env(h_map["bob-sh"]))
        self.assertIn("LABMON_RESTRICT_PROJECTS=1", WCTL.worker_env(h_map["boss-priv"]))
        self.assertNotIn("LABMON_RESTRICT_PROJECTS=1", WCTL.worker_env(h_map["pub-sa"]))

        self.assertEqual(AG._worker_env_dict(h_map["bob-sh"]).get("LABMON_RESTRICT_PROJECTS"), "1")
        self.assertEqual(AG._worker_env_dict(h_map["boss-priv"]).get("LABMON_RESTRICT_PROJECTS"), "1")
        self.assertNotIn("LABMON_RESTRICT_PROJECTS", AG._worker_env_dict(h_map["pub-sa"]))

        cfg_p = AG._host_cfg_payload(h_map["boss-priv"])
        self.assertTrue(cfg_p["restrict_projects"])
        self.assertTrue(cfg_p["member_restrict"])
        self.assertFalse(AG._host_cfg_payload(h_map["pub-sa"])["restrict_projects"])

        ag = LA.LabmonAgent(
            host_id="boss-priv", urls=["http://127.0.0.1:1"], token="lma_test",
            worker_home=str(self.base / "wh"), data_root=str(self.base / "dr"),
        )
        ag._host_cfg = cfg_p
        self.assertEqual(ag._build_worker_env().get("LABMON_RESTRICT_PROJECTS"), "1")

        # 4. 撤回 alice 共享后 allowed_projects 立即剔除 p-alice
        h_revoked = dict(h_map["bob-sh"], users=["bob", "boss"])
        self.assertEqual(OV._host_allowed_projects(h_revoked), {"p-bob", "p-boss", "p-legacy"})

        # 5. rebalance 放行机主与被共享成员、拦截未共享成员 carol
        self.assertTrue(RB._priv_host_allows_project(h_map["bob-sh"], "p-bob", self.U.owner_of))
        self.assertTrue(RB._priv_host_allows_project(h_map["bob-sh"], "p-alice", self.U.owner_of))
        self.assertTrue(RB._priv_host_allows_project(h_map["bob-sh"], "p-boss", self.U.owner_of))
        self.assertTrue(RB._priv_host_allows_project(h_map["bob-sh"], "p-legacy", self.U.owner_of))
        self.assertFalse(RB._priv_host_allows_project(h_map["bob-sh"], "p-carol", self.U.owner_of))
        self.assertFalse(RB._priv_host_allows_project(h_map["boss-priv"], "p-alice", self.U.owner_of))

        # 6. overview.health + push_host_users：个人共享机上被共享成员项目缺文件告警仅推给该项目主人，不泄露给机主
        per_host: dict[str, list[str]] = {}
        per_user: dict[str, list[str]] = {}
        global_msgs = OV.health(
            [{
                "id": "bob-sh", "label": "Bob共享", "error": None,
                "status": {
                    "info": {"started": T0 - 3600},
                    "waiting": [{"project": "p-alice", "name": "alice_secret_task", "miss": True, "why": "缺少 data.bin"}],
                },
            }],
            h_map, T0, per_host=per_host, per_user=per_user,
        )
        self.assertEqual(global_msgs, [])
        self.assertEqual(per_host, {}, "被共享成员项目的缺文件告警绝不能经 per_host 泄露给机主")
        self.assertIn("alice", per_user)
        self.assertTrue(any("alice_secret_task" in m for m in per_user["alice"]))
        sent: list[tuple[list[str], list[str] | None, str]] = []
        with mock.patch.object(SV, "notify", side_effect=lambda msgs, to=None, cat="": sent.append((list(msgs), list(to) if to else None, cat))):
            SV.push_host_users(per_host, per_user)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0][1], ["alice"])

    def test_codex_review_regressions_queue_reg_public_convert_and_unowned_notify(self):
        """回归验证（PR #500 复审 4 项）：
        1. GET /api/queue/ls 省略 host 时不绕过他人共享个人机项目隔离；
        2. POST /reg/rm 伪造顶层 project 删除机主队列返回 403，删本人真实登记强绑 expect_project；
        3. 个人独立机转公共固定独立机时 sched.json 显式下发 allowed_projects=None，旧 LABMON_RESTRICT_PROJECTS=1 worker 免重启解限；
        4. 个人共享机上活跃无主项目掉线通知推给已获共享授权管理员（不推未共享管理员），缺文件 miss 仅推给该管理员不泄露给普通机主。"""
        from labmon import api as API, queuectl as QCTL, serve as SV, state as ST
        from labmon.worker import core as WCORE
        CF, OV, PJ = self.CF, self.OV, self.PJ

        self.hosts_path.write_text(
            '[[hosts]]\nid = "pub-fix"\nlabel = "公共固定机"\nssh = "u@203.0.113.1"\nstandalone = true\nshare = "private"\nusers = ["bob"]\n\n'
            '[[hosts]]\nid = "bob-shared"\nlabel = "Bob共享"\nssh = "u@203.0.113.3"\nstandalone = true\nshare = "private"\nowner = "bob"\nusers = ["bob", "boss"]\ndata_root = "/work"\n'
        )
        PJ.put_config("p-bob", 'id = "p-bob"\n', owner="bob")
        PJ.put_config("p-boss", 'id = "p-boss"\n', owner="boss")
        PJ.put_config("p-boss2", 'id = "p-boss2"\n', owner="boss")
        PJ.put_config("p-legacy", 'id = "p-legacy"\n', owner=None)

        sd = self.state / "overview"
        sd.mkdir(parents=True, exist_ok=True)
        snap = {
            "generated": T0, "lan": {"ok": True},
            "hosts": [
                {"id": "bob-shared", "label": "Bob共享", "standalone": True, "owner": "bob", "host_kind": "owner_shared", "shared_count": 1,
                 "status": {"running": [{"project": "p-legacy", "name": "leg_job", "pid": 42, "t0": T0 - 10}]}},
                {"id": "pub-fix", "label": "公共固定机", "standalone": True, "owner": None, "host_kind": "public", "shared_count": 0, "status": {}},
            ],
            "regs": [
                {"host": "bob-shared", "standalone": True, "state": "active", "queues": [
                    {"project": "p-bob", "root": "/work/projects/p-bob", "jobs": "q_bob.txt"},
                    {"project": "p-boss", "root": "/work/users/boss/projects/p-boss", "jobs": "q_boss.txt"},
                ]},
                {"host": "pub-fix", "standalone": True, "state": "active", "queues": [
                    {"project": "p-boss2", "root": "/work/users/boss/projects/p-boss", "jobs": "q_same_path.txt"},
                ]},
            ],
        }
        ST.save_json(sd / "snapshot.json", snap)

        tok_boss = fixtures.make_token("boss", role="admin", scopes=("admin", "deploy", "project", "read"))
        with mock.patch.object(SV.LS, "primary", return_value=True), \
             mock.patch.object(SV.L, "check", return_value={"ok": True}):
            srv = SV.Server(("127.0.0.1", 0), [])
            import threading
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                def call(method, path, body=None, tok=tok_boss):
                    import urllib.error
                    import urllib.request
                    data = None if body is None else json.dumps(body).encode()
                    hdrs = {"Authorization": f"Bearer {tok}"}
                    if data is not None:
                        hdrs["Content-Type"] = "application/json"
                    req = urllib.request.Request(base + path, data=data, headers=hdrs, method=method)
                    try:
                        with urllib.request.urlopen(req, timeout=5) as r:
                            return r.status, json.loads(r.read().decode())
                    except urllib.error.HTTPError as e:
                        return e.code, json.loads(e.read().decode())

                # 1. GET /api/queue/ls 省略 host 查机主项目 p-bob（仅在 bob-shared 上）：返回 403 不泄露明细
                st_ls, r_ls = call("GET", "/api/queue/ls?project=p-bob")
                self.assertEqual(st_ls, 403, r_ls)
                # 若 p-bob 同时在公共机 pub-fix 与 bob-shared 有登记，省略 host 时仅返回 pub-fix 绝不查 bob-shared
                snap_both = {
                    **snap,
                    "regs": snap["regs"] + [{"host": "pub-fix", "standalone": True, "state": "active", "queues": [
                        {"project": "p-bob", "root": "/work/users/bob/projects/p-bob", "jobs": "q_pub.txt"},
                    ]}],
                }
                boss_ident = self._ident("boss", "admin")
                seen_hosts: list[str] = []
                with mock.patch.object(QCTL, "_run_remote", side_effect=lambda h, *a, **kw: (seen_hosts.append(h), {"items": []})[1]):
                    res_both = QCTL.ls_queues(boss_ident, "p-bob", snap=snap_both)
                    self.assertEqual(seen_hosts, ["pub-fix"])
                    self.assertEqual([q["host"] for q in res_both["queues"]], ["pub-fix"])

                # 2. POST /reg/rm 伪造顶层 project="p-boss" 删除机主登记 q_bob.txt：403 且绝不调 W.run_out
                with mock.patch.object(SV.W, "run_out", return_value=(0, "ok\n")) as ro:
                    st_rm_bad, r_rm_bad = call("POST", "/reg/rm", {
                        "host": "bob-shared",
                        "project": "p-boss",
                        "items": [{"root": "/work/projects/p-bob", "jobs": "q_bob.txt"}],
                    })
                    self.assertEqual(st_rm_bad, 403, r_rm_bad)
                    self.assertEqual(ro.call_count, 0)
                    # 移除本人真实登记 q_boss.txt：200 且强制传 expect_project="p-boss"
                    st_rm_ok, r_rm_ok = call("POST", "/reg/rm", {
                        "host": "bob-shared",
                        "project": "p-boss",
                        "items": [{"root": "/work/users/boss/projects/p-boss", "jobs": "q_boss.txt"}],
                    })
                    self.assertEqual(st_rm_ok, 200, r_rm_ok)
                    self.assertEqual(ro.call_count, 1)
                    self.assertEqual(ro.call_args.kwargs.get("expect_project"), "p-boss")

                # 2b. POST /api/worker/reset-hist host="all" 与 POST /api/override/* 聚合展开鉴权
                # 当同时存在公共机 pub-fix 与他人共享机 bob-shared 时，boss 重置机主项目 p-bob 只能触达 pub-fix
                with mock.patch.object(API.W, "reset_hist", return_value=[{"hosts": ["pub-fix"], "via": "pub-fix", "home": "/tmp/lm", "rc": 0, "out": "ok", "t": T0}]) as rh:
                    st_rh, r_rh = call("POST", "/api/worker/reset-hist", {"host": "all", "project": "p-bob", "tag": "exp"})
                    self.assertEqual(st_rh, 200, r_rh)
                    self.assertEqual(rh.call_count, 1)
                    self.assertEqual([h["id"] for h in rh.call_args.args[0]], ["pub-fix"])
                # 若重置本人项目 p-boss，则 targets 正常包含 bob-shared
                with mock.patch.object(API.W, "reset_hist", return_value=[{"hosts": ["bob-shared"], "via": "bob-shared", "home": "/tmp/lm", "rc": 0, "out": "ok", "t": T0}]) as rh:
                    st_rh_own, r_rh_own = call("POST", "/api/worker/reset-hist", {"host": "all", "project": "p-boss", "tag": "exp"})
                    self.assertEqual(st_rh_own, 200, r_rh_own)
                    self.assertIn("bob-shared", [h["id"] for h in rh.call_args.args[0]])
                # 仅存在他人共享个人机（无公共机）时，reset-hist host="all" 对机主项目返回 403 且绝不调 W.reset_hist
                only_shared = [h for h in CF.active_hosts() if h["id"] == "bob-shared"]
                with mock.patch.object(API, "own_hosts", return_value=only_shared), \
                     mock.patch.object(API.W, "reset_hist") as rh:
                    st_rh_deny, r_rh_deny = call("POST", "/api/worker/reset-hist", {"host": "all", "project": "p-bob", "tag": "exp"})
                    self.assertEqual(st_rh_deny, 403, r_rh_deny)
                    self.assertEqual(rh.call_count, 0)
                # override/pause 省略 hosts 带 now=True：对 p-bob 下发立即暂停时不得波及 bob-shared
                with mock.patch.object(API.W, "override_each", return_value=[{"host": "pub-fix", "rc": 0, "out": "ok"}]) as oe:
                    st_ov, r_ov = call("POST", "/api/override/pause", {"target": "p-bob", "now": True})
                    self.assertEqual(st_ov, 200, r_ov)
                    self.assertEqual(oe.call_count, 1)
                    self.assertEqual(oe.call_args.args[3], ["pub-fix"])
                # override/focus 显式指定 bob-shared 操作机主项目 p-bob：业务层拦 403
                with mock.patch.object(API.W, "override_each") as oe:
                    st_foc, r_foc = call("POST", "/api/override/focus", {"target": "p-bob", "hosts": ["bob-shared"]})
                    self.assertEqual(st_foc, 403, r_foc)
                    self.assertEqual(oe.call_count, 0)

                # 2c. 独立主机作用域清单互斥（复用 queuectl.check_cross_project，QueueError 显式转 U.Denied 不 500）：
                # pub-fix（另一台独立机）上已有同路径登记在 p-boss2 名下，在 bob-shared 上登记/评估 p-boss 绝不误拒
                with mock.patch.object(API.W, "run_out", return_value=(0, "ok\n")) as ro:
                    st_add_ok, r_add_ok = call("POST", "/api/worker/add", {
                        "host": "bob-shared", "project": "p-boss",
                        "args": ["/work/users/boss/projects/p-boss", "q_same_path.txt"],
                    })
                    self.assertEqual(st_add_ok, 200, r_add_ok)
                    self.assertEqual(ro.call_count, 1)
                    st_fit_ok, r_fit_ok = call("POST", "/api/worker/fit", {
                        "host": "bob-shared", "project": "p-boss", "list": True,
                        "args": ["/work/users/boss/projects/p-boss", "q_same_path.txt"],
                    })
                    self.assertEqual(st_fit_ok, 200, r_fit_ok)
                    self.assertEqual(ro.call_count, 2)
                    # fit --list 必须将 user_fence / user_fence_child 透传至 worker 端做真实路径校验
                    self.assertEqual(ro.call_args.kwargs.get("user_fence"), "/work/users/boss/projects")
                    self.assertTrue(ro.call_args.kwargs.get("user_fence_child"))
                # 同一独立机 bob-shared 上已有 p-bob 登记的同路径：worker add 拦 409、worker fit --list 拦 403，非法相对路径拦 400
                # 指向机主目录下未登记清单的 worker fit --list：被目录围栏拦截 403 且绝不调用 worker
                with mock.patch.object(API.W, "run_out", return_value=(0, "ok\n")) as ro:
                    st_add_dup, r_add_dup = call("POST", "/api/worker/add", {
                        "host": "bob-shared", "project": "p-boss",
                        "args": ["/work/projects/p-bob", "q_bob.txt"],
                    })
                    self.assertEqual(st_add_dup, 409, r_add_dup)
                    st_fit_dup, r_fit_dup = call("POST", "/api/worker/fit", {
                        "host": "bob-shared", "project": "p-boss", "list": True,
                        "args": ["/work/projects/p-bob", "q_bob.txt"],
                    })
                    self.assertEqual(st_fit_dup, 403, r_fit_dup)
                    st_fit_unreg, r_fit_unreg = call("POST", "/api/worker/fit", {
                        "host": "bob-shared", "project": "p-boss", "list": True,
                        "args": ["/work/projects/bob-private", "unregistered.txt"],
                    })
                    self.assertEqual(st_fit_unreg, 403, r_fit_unreg)
                    st_fit_bad, r_fit_bad = call("POST", "/api/worker/fit", {
                        "host": "bob-shared", "project": "p-boss", "list": True,
                        "args": ["rel/path", "q.txt"],
                    })
                    self.assertEqual(st_fit_bad, 400, r_fit_bad)
                    self.assertEqual(ro.call_count, 0)

                # 2d. 被共享管理员在他人共享个人机上对本人项目执行 override：响应必须脱敏过滤机主项目的暂停/优先回显
                ovr_raw = "生效中：暂停 p-bob-private，无期限；优先 p-boss，无期限\n"
                with mock.patch.object(API.W, "override_each", return_value=[{"host": "bob-shared", "rc": 0, "out": ovr_raw}]):
                    st_foc_own, r_foc_own = call("POST", "/api/override/focus", {"target": "p-boss", "hosts": ["bob-shared"]})
                    self.assertEqual(st_foc_own, 200, r_foc_own)
                    self.assertIn("p-boss", r_foc_own["out"])
                    self.assertNotIn("p-bob-private", r_foc_own["out"])
            finally:
                srv.shutdown()
                srv.server_close()

        # 3. 个人独立机转公共固定独立机：_to_worker 显式下发 allowed_projects=None，旧带 LABMON_RESTRICT_PROJECTS=1 的 worker 免重启解限
        h_pub = CF.host_defaults({"id": "conv-1", "ssh": "u@203.0.113.5", "standalone": True, "users": ["bob"]})
        _, for_host = OV._to_worker([], T0, {"weight": {}, "pause": {}, "focus": {}, "owner": {}})
        sched_pub = for_host(h_pub)["sched.json"]
        self.assertIn("allowed_projects", sched_pub)
        self.assertIsNone(sched_pub["allowed_projects"])
        # 真实 Worker 对象（restrict_projects=True 模拟尚未重启的旧进程）消费该 sched.json 后解除限制返回 None
        w_stub = object.__new__(WCORE.Worker)
        w_stub.restrict_projects = True
        self.assertEqual(w_stub.allowed_projects({}), set(), "未收到 sched.json 前应 fail-closed")
        self.assertIsNone(w_stub.allowed_projects(sched_pub), "收到 allowed_projects=None 后应立即解除限制")

        # 4. 个人共享机上活跃无主项目 p-legacy：掉线通知给机主 bob 与被共享管理员 boss（不给未共享 boss2）；miss 告警定向给 boss 不泄露给 bob
        h_map = {h["id"]: h for h in CF.active_hosts()}
        sent_down: list[tuple[list[str], list[str] | None, str]] = []
        with mock.patch.object(SV, "notify", side_effect=lambda msgs, to=None, cat="": sent_down.append((list(msgs), list(to) if to else None, cat))):
            SV.push_host_users({"bob-shared": ["Bob共享 掉线"]}, snap=snap)
        self.assertEqual(len(sent_down), 1)
        self.assertEqual(sent_down[0][1], ["bob", "boss"])
        self.assertNotIn("boss2", sent_down[0][1])

        per_host2: dict[str, list[str]] = {}
        per_user2: dict[str, list[str]] = {}
        OV.health(
            [{
                "id": "bob-shared", "label": "Bob共享", "error": None,
                "status": {
                    "info": {"started": T0 - 3600},
                    "waiting": [{"project": "p-legacy", "name": "leg_miss_job", "miss": True, "why": "缺少 cfg.yaml"}],
                },
            }],
            h_map, T0, per_host=per_host2, per_user=per_user2,
        )
        self.assertEqual(per_host2, {})
        self.assertIn("boss", per_user2)
        self.assertNotIn("bob", per_user2)
        self.assertNotIn("boss2", per_user2)

        # 5. worker 端真实 fit --list 围栏校验：禁止通过未登记路径或符号链接读取机主私有清单
        import contextlib
        import io
        from labmon.worker import cli as WCLI
        w_root = self.base / "w_fs"
        boss_fence = w_root / "users" / "boss" / "projects"
        boss_proj = boss_fence / "p-boss"
        bob_priv = w_root / "projects" / "bob-private"
        boss_proj.mkdir(parents=True)
        bob_priv.mkdir(parents=True)
        bob_list = bob_priv / "unregistered.txt"
        bob_list.write_text("bob_secret_job | python train_secret.py\n")
        evil_link = boss_proj / "evil_link.txt"
        evil_link.symlink_to(bob_list)
        wh = self.base / "w_home"
        wh.mkdir(parents=True)
        with mock.patch.dict(os.environ, {
            "LABMON_HOME": str(wh),
            "LABMON_HOST": "bob-shared",
            "LABMON_USER_FENCE": str(boss_fence),
            "LABMON_USER_FENCE_CHILD": "1",
        }):
            # 5a. 直接指向机主目录：返回退出码 2，绝不输出机主私有任务名
            buf_out, buf_err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
                rc_dir = WCLI.main(["fit", str(bob_priv), "unregistered.txt", "--host", "bob-shared", "--list", "--project", "p-boss"])
            self.assertEqual(rc_dir, 2)
            self.assertNotIn("bob_secret_job", buf_out.getvalue())
            self.assertIn("受控用户目录", buf_err.getvalue())
            # 5b. 伪造符号链接指向机主清单：realpath 校验同样拦截退出码 2，绝不泄露内容
            buf_out2, buf_err2 = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(buf_out2), contextlib.redirect_stderr(buf_err2):
                rc_sym = WCLI.main(["fit", str(boss_proj), "evil_link.txt", "--host", "bob-shared", "--list", "--project", "p-boss"])
            self.assertEqual(rc_sym, 2)
            self.assertNotIn("bob_secret_job", buf_out2.getvalue())
            self.assertIn("受控用户目录", buf_err2.getvalue())


if __name__ == "__main__":
    unittest.main()

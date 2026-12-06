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
                self.assertEqual(call("PATCH", "/api/hosts/external/bob-shared", {"users": ["bob"]})[0], 403)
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

    def test_worker_allowed_projects_restrict_env_depchain_and_notify_isolation(self):
        """矩阵 4：_host_allowed_projects / sched.json allowed_projects / LABMON_RESTRICT_PROJECTS / depchain / miss 通知隔离。"""
        from labmon import agent as AG, labmon_agent as LA, depchain as DC, serve as SV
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
        # 1. _host_allowed_projects 覆盖机主 + 全部被共享成员（含普通与管理员），绝不含未共享成员；公共固定独立机按管理员 + 授权 users 收紧白名单（users=["*"] 不限）
        self.assertEqual(OV._host_allowed_projects(h_map["bob-sh"]), {"p-bob", "p-alice", "p-boss", "p-legacy"})
        self.assertEqual(OV._host_allowed_projects(h_map["boss-priv"]), {"p-boss", "p-legacy"})
        self.assertEqual(OV._host_allowed_projects(h_map["pub-sa"]), {"p-alice", "p-carol", "p-boss", "p-legacy"})
        self.assertIsNone(OV._host_allowed_projects({**h_map["pub-sa"], "users": ["*"]}))

        # 2. _to_worker 为个人独立机与受白名单约束的公共固定独立机下发 sched.json allowed_projects，并过滤 eta.json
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
        self.assertEqual(out_pub["sched.json"]["allowed_projects"], ["p-alice", "p-boss", "p-carol", "p-legacy"])
        out_pub_star = for_host({**h_map["pub-sa"], "users": ["*"]})
        self.assertIn("allowed_projects", out_pub_star["sched.json"])
        self.assertIsNone(out_pub_star["sched.json"]["allowed_projects"])

        # 3. 启动环境变量 LABMON_RESTRICT_PROJECTS=1（caps.host_env / host_env_sh + Agent + labmon_agent 客户端三处一致）
        from labmon import caps as CP
        self.assertIn("LABMON_RESTRICT_PROJECTS=1", CP.host_env_sh(h_map["bob-sh"]))
        self.assertIn("LABMON_RESTRICT_PROJECTS=1", CP.host_env_sh(h_map["boss-priv"]))
        self.assertNotIn("LABMON_RESTRICT_PROJECTS=1", CP.host_env_sh(h_map["pub-sa"]))

        self.assertEqual(CP.host_env(h_map["bob-sh"]).get("LABMON_RESTRICT_PROJECTS"), "1")
        self.assertEqual(CP.host_env(h_map["boss-priv"]).get("LABMON_RESTRICT_PROJECTS"), "1")
        self.assertNotIn("LABMON_RESTRICT_PROJECTS", CP.host_env(h_map["pub-sa"]))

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

        # 5. 依赖链唤醒（depchain）放行机主与被共享成员、拦截未共享成员 carol
        self.assertTrue(DC._priv_host_allows_project(h_map["bob-sh"], "p-bob", self.U.owner_of))
        self.assertTrue(DC._priv_host_allows_project(h_map["bob-sh"], "p-alice", self.U.owner_of))
        self.assertTrue(DC._priv_host_allows_project(h_map["bob-sh"], "p-boss", self.U.owner_of))
        self.assertTrue(DC._priv_host_allows_project(h_map["bob-sh"], "p-legacy", self.U.owner_of))
        self.assertFalse(DC._priv_host_allows_project(h_map["bob-sh"], "p-carol", self.U.owner_of))
        self.assertFalse(DC._priv_host_allows_project(h_map["boss-priv"], "p-alice", self.U.owner_of))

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

        # 3. 个人独立机转公共固定独立机：配置具体 users=["bob"] 时下发精确白名单；配置 users=["*"] 时显式下发 allowed_projects=None，旧带 LABMON_RESTRICT_PROJECTS=1 的 worker 免重启解限
        h_pub_lim = CF.host_defaults({"id": "conv-1", "ssh": "u@203.0.113.5", "standalone": True, "users": ["bob"]})
        h_pub_all = CF.host_defaults({"id": "conv-2", "ssh": "u@203.0.113.6", "standalone": True, "users": ["*"]})
        _, for_host = OV._to_worker([], T0, {"weight": {}, "pause": {}, "focus": {}, "owner": {}})
        sched_pub_lim = for_host(h_pub_lim)["sched.json"]
        self.assertEqual(sched_pub_lim["allowed_projects"], ["p-bob", "p-boss", "p-boss2", "p-legacy"])
        sched_pub = for_host(h_pub_all)["sched.json"]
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


class PersonalHostShareP2Test(unittest.TestCase):
    """Issue #481 PR 2 端到端集成测试：候选人接口脱敏、PATCH/PUT 更新共享、温和收尾与可选强停、CLI --users/--stop-revoked、owner_projects 下发。"""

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
        from labmon import api as API, config as CF, exthost as EH, overview as OV, projects as PJ, records as RC, state as ST, users as U
        self.API, self.CF, self.EH, self.OV, self.PJ, self.RC, self.ST, self.U = API, CF, EH, OV, PJ, RC, ST, U
        self.OV._SENT.clear()
        fixtures.add_account("boss", "admin", "init", t=T0)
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

    def _reg_proj(self, pid: str, owner: str | None):
        self.PJ.put_config(pid, f'id = "{pid}"\ntitle = "{pid}"\n', {}, None, owner=owner, by="test")

    def _write_hosts(self, text: str):
        self.hosts_path.write_text(text)

    def test_candidates_api_auth_and_redaction(self):
        """GET /api/hosts/external/candidates：未登录 401；普通用户与管理员均可读，返回排序且零敏感字段。"""
        self._write_hosts('[[hosts]]\nid = "bob-pc"\ntransport = "agent"\nstandalone = true\nowner = "bob"\nusers = ["bob"]\n')
        tok_bob = self.U.token_add("bob", "测试", ["project"])[0]
        tok_boss = self.U.token_add("boss", "测试", ["admin"])[0]
        # 给 alice 设置自定义头像（验证 avatar_v 透传）
        png_1x1 = (
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01\x08\x06\x00\x00\x00\x1f\x15\xc4\x89"
            b"\x00\x00\x00\nIDATx\x9cc\x00\x01\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        self.U.set_avatar("alice", png_1x1)

        from labmon import serve as SV
        import threading
        import urllib.error
        import urllib.request
        with mock.patch.object(SV.LS, "primary", return_value=True):
            srv = SV.Server(("127.0.0.1", 0), [])
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                def get_json(path, tok=None):
                    hdrs = {"Authorization": f"Bearer {tok}"} if tok else {}
                    req = urllib.request.Request(base + path, headers=hdrs, method="GET")
                    try:
                        with urllib.request.urlopen(req, timeout=5) as r:
                            return r.status, json.loads(r.read().decode())
                    except urllib.error.HTTPError as e:
                        return e.code, json.loads(e.read().decode())

                # 未登录 401
                code0, _ = get_json("/api/hosts/external/candidates")
                self.assertEqual(code0, 401)
                # 普通用户与管理员均可访问
                for tok in (tok_bob, tok_boss):
                    code, body = get_json("/api/hosts/external/candidates", tok=tok)
                    self.assertEqual(code, 200)
                    cands = body["candidates"]
                    names = [c["name"] for c in cands]
                    self.assertEqual(names, ["alice", "bob", "boss", "carol"])
                    for c in cands:
                        self.assertEqual(set(c.keys()), {"name", "person", "avatar_v"})
                    alice_c = next(c for c in cands if c["name"] == "alice")
                    self.assertTrue(alice_c["avatar_v"])
            finally:
                srv.shutdown()
                srv.server_close()

    def test_patch_share_revoke_graceful_and_force_stop(self):
        """个人机共享修改 + 撤回温和收尾（records.tell + 清 sent 缓存）+ 勾选 force_stop_revoked 精准强停（绝不误伤机主与其他成员）。"""
        self._write_hosts(
            '[[hosts]]\nid = "bob-pc"\nlabel = "Bob个人机"\ntransport = "agent"\nstandalone = true\n'
            'data_root = "/work"\nowner = "bob"\nusers = ["bob", "alice", "boss"]\n'
        )
        self._reg_proj("p-bob", "bob")
        self._reg_proj("p-alice", "alice")
        self._reg_proj("p-boss", "boss")
        self._reg_proj("p-carol", "carol")

        snap = {
            "generated": T0,
            "hosts": [{
                "id": "bob-pc", "label": "Bob个人机", "standalone": True, "owner": "bob",
                "host_kind": "owner_shared", "shared_count": 2, "worker_up": True, "error": None,
                "status": {
                    "running": [
                        {"project": "p-bob", "name": "bob_train", "pid": 1001, "t0": T0 - 60, "root": "/work/projects/p-bob", "queue": "q.txt"},
                        {"project": "p-alice", "name": "alice_secret_run", "pid": 2002, "t0": T0 - 50, "root": "/work/users/alice/projects/p-alice", "queue": "q.txt"},
                        {"project": "p-boss", "name": "boss_run", "pid": 3003, "t0": T0 - 40, "root": "/work/users/boss/projects/p-boss", "queue": "q.txt"},
                    ],
                    "waiting": [
                        {"project": "p-alice", "name": "alice_wait_1"},
                    ],
                    "queues": [
                        {"project": "p-alice", "root": "/work/users/alice/projects/p-alice", "jobs": "q.txt"},
                    ],
                },
            }],
            "regs": [],
        }
        self.ST.save_json(self.ST.state_dir() / "snapshot.json", snap)

        bob_id = self._ident("bob", "user")
        boss_id = self._ident("boss", "admin")
        alice_id = self._ident("alice", "user")

        # 1. GET /api/hosts：仅机主 bob 收到纯数字 user_activity（零项目名/任务名），被共享者（alice 与 boss）均不可见 users/user_activity
        h_bob = self.API.hosts(bob_id)["hosts"][0]
        self.assertEqual(h_bob["user_activity"], {
            "bob": {"running": 1, "queued": 0, "queues": 0},
            "alice": {"running": 1, "queued": 1, "queues": 1},
            "boss": {"running": 1, "queued": 0, "queues": 0},
        })
        self.assertNotIn("p-alice", json.dumps(h_bob))
        self.assertNotIn("alice_secret_run", json.dumps(h_bob))
        for other in (alice_id, boss_id):
            ho = self.API.hosts(other)["hosts"][0]
            self.assertNotIn("users", ho)
            self.assertNotIn("user_activity", ho)

        # 2. 不存在账号拒绝 400
        with self.assertRaises(self.U.Denied) as cm:
            self.EH.edit_external("bob-pc", {"users": ["alice", "ghost-user"]}, bob_id)
        self.assertEqual(cm.exception.code, 400)

        # 3. 撤回 alice（温和收尾，默认 force_stop_revoked=False）：同步推 sched.json、发 records.tell、不调 kill_job、回执脱敏零泄露
        self.OV._SENT[("bob-pc", "sched.json")] = "old-sig"
        with mock.patch.object(self.OV, "push_host_sched", return_value=(True, "")) as mpush, \
                mock.patch("labmon.queuectl.kill_job") as mkill:
            res = self.EH.edit_external("bob-pc", {"users": ["BOB", "Boss"]}, bob_id, snap=snap)
            mpush.assert_called_once()
            mkill.assert_not_called()
        self.assertNotIn(("bob-pc", "sched.json"), self.OV._SENT, "撤回共享必须清 _SENT 缓存以立即下发新 sched.json")
        # 机主自身自动去重保留在首位，大小写规范化为账号库大小写
        self.assertEqual(res["host"]["users"], ["bob", "boss"])
        self.assertEqual(res["host"]["host_kind"], "owner_shared")
        self.assertEqual(res["host"]["shared_count"], 1)
        rev = res["revoked_summary"]
        self.assertEqual(rev["revoked"], ["alice"])
        self.assertEqual(rev["mode"], "graceful")
        self.assertTrue(rev["sched_synced"])
        self.assertEqual(rev["graceful_running_count"], 1)
        self.assertEqual(rev["stopped_count"], 0)
        self.assertNotIn("p-alice", json.dumps(res, ensure_ascii=False))
        self.assertNotIn("alice_secret_run", json.dumps(res, ensure_ascii=False))
        # records.tell 已写入给 p-alice，未误发给 p-bob / p-boss
        told = self.RC.told()
        self.assertTrue(any(x["projects"] == ["p-alice"] and "host_share" in x["key"] and "自然跑完" in x["msg"] for x in told))
        self.assertFalse(any(x["projects"] == ["p-bob"] or x["projects"] == ["p-boss"] for x in told))

        # 4. 重新共享给 alice 后，再次撤回 alice 并勾选 force_stop_revoked=True：先推 sched.json 再精准只停 p-alice 的在跑任务，绝不误伤 p-bob 与 p-boss！
        self.EH.edit_external("bob-pc", {"users": ["alice", "boss"]}, bob_id, snap=snap)
        events_order: list[str] = []
        killed_calls: list[tuple] = []

        def fake_push(h, **kw):
            events_order.append("push_sched")
            return True, ""

        def fake_kill(who, project, host, job, **kw):
            events_order.append(f"kill:{project}:{job}")
            killed_calls.append((who, project, host, job, kw.get("actor_override")))
            return {"ok": True}

        with mock.patch.object(self.OV, "push_host_sched", side_effect=fake_push), \
                mock.patch("labmon.queuectl.kill_job", side_effect=fake_kill):
            res2 = self.EH.edit_external("bob-pc", {"users": ["boss"], "force_stop_revoked": True}, bob_id, snap=snap)
        self.assertEqual(events_order, ["push_sched", "kill:p-alice:alice_secret_run"])
        self.assertEqual(len(killed_calls), 1)
        self.assertEqual(killed_calls[0], (None, "p-alice", "bob-pc", "alice_secret_run", "bob"))
        self.assertEqual(res2["revoked_summary"]["mode"], "force_stop")
        self.assertTrue(res2["revoked_summary"]["sched_synced"])
        self.assertEqual(res2["revoked_summary"]["stopped_count"], 1)
        self.assertNotIn("alice_secret_run", json.dumps(res2, ensure_ascii=False))
        told2 = self.RC.told()
        self.assertTrue(any(x["projects"] == ["p-alice"] and "alice_secret_run" in x["msg"] and "受控终止" in x["msg"] for x in told2))

        # 5. 清空共享（传空串 ""）：还原为 personal
        with mock.patch.object(self.OV, "push_host_sched", return_value=(True, "")):
            res3 = self.EH.edit_external("bob-pc", {"users": ""}, bob_id, snap=snap)
        self.assertEqual(res3["host"]["users"], ["bob"])
        self.assertEqual(res3["host"]["host_kind"], "personal")
        self.assertEqual(res3["host"]["shared_count"], 0)

    def test_owner_projects_in_to_worker_and_cli_host_edit_users(self):
        """overview._to_worker 为个人共享机下发 owner_projects（取消共享/公共机显式清 None）+ CLI labmon host edit --users / --stop-revoked。"""
        self._write_hosts(
            '[[hosts]]\nid = "bob-pc"\nlabel = "Bob个人机"\ntransport = "agent"\nstandalone = true\n'
            'owner = "bob"\nusers = ["bob", "alice"]\n\n'
            '[[hosts]]\nid = "pub-fix"\nlabel = "实验室公共机"\ntransport = "agent"\nstandalone = true\n'
            'users = ["alice"]\n'
        )
        self._reg_proj("p-bob", "bob")
        self._reg_proj("p-bob-2", "bob")
        self._reg_proj("p-alice", "alice")

        # 1. 真实上游 overview._to_worker：个人共享机下发 owner_projects = ["p-bob", "p-bob-2"]，公共机显式下发 None
        _, for_host = self.OV._to_worker([], T0, {"weight": {}, "pause": {}, "focus": {}, "owner": {}})
        hs = {h["id"]: h for h in self.CF.active_hosts()}
        sh_shared = for_host(hs["bob-pc"])["sched.json"]
        self.assertEqual(sh_shared["owner_projects"], ["p-bob", "p-bob-2"])
        self.assertEqual(sh_shared["allowed_projects"], ["p-alice", "p-bob", "p-bob-2"])
        sh_pub = for_host(hs["pub-fix"])["sched.json"]
        self.assertIn("owner_projects", sh_pub)
        self.assertIsNone(sh_pub["owner_projects"])

        # 2. HTTP PATCH + CLI `labmon host edit --users` 与 `--stop-revoked`
        tok_bob = self.U.token_add("bob", "测试", ["project"])[0]
        from labmon import __main__ as CLI, client as CL, serve as SV
        import contextlib
        import io
        import threading
        with mock.patch.object(SV.LS, "primary", return_value=True):
            srv = SV.Server(("127.0.0.1", 0), [])
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            url = f"http://127.0.0.1:{srv.server_address[1]}"
            try:
                with mock.patch.object(CL, "servers", return_value=[{"url": url, "ctx": None}]), \
                     mock.patch.object(CL, "token", return_value=tok_bob):
                    # 用 CLI 清空共享（--users ""）并携带 --stop-revoked
                    buf = io.StringIO()
                    with contextlib.redirect_stdout(buf):
                        rc = CLI.cmd_host(["edit", "bob-pc", "--users", "", "--stop-revoked"])
                    self.assertEqual(rc, 0, buf.getvalue())
                    self.assertIn("已撤回共享：alice", buf.getvalue())
                    self.assertIn("同时强停在跑任务", buf.getvalue())
            finally:
                srv.shutdown()
                srv.server_close()

        # 清空共享后，_to_worker 显式下发 owner_projects=None 清除残留，allowed_projects 仅剩机主项目
        _, for_host2 = self.OV._to_worker([], T0, {"weight": {}, "pause": {}, "focus": {}, "owner": {}})
        h_bob_priv = next(h for h in self.CF.active_hosts() if h["id"] == "bob-pc")
        sh_priv = for_host2(h_bob_priv)["sched.json"]
        self.assertIsNone(sh_priv["owner_projects"])
        self.assertEqual(sh_priv["allowed_projects"], ["p-bob", "p-bob-2"])

    def test_public_standalone_revoke_enforces_allowed_projects_in_worker(self):
        """Codex 审查回归（P2）：公共固定独立机撤回成员时，sched.json 下发精确 allowed_projects 且同步落盘，worker 立即拦下被撤回者的待跑队列。"""
        w_root = self.base / "w_pub"
        wh = w_root / "home"
        (wh / "hosts" / "pub-fix").mkdir(parents=True)
        self._write_hosts(
            f'[[hosts]]\nid = "pub-fix"\nlabel = "实验室公共机"\ntransport = "agent"\nstandalone = true\nshare = "private"\n'
            f'worker_home = "{wh}"\ndata_root = "{self.base / "pub_data"}"\n'
            f'users = ["alice", "carol", "boss"]\n'
        )
        self._reg_proj("p-alice", "alice")
        self._reg_proj("p-carol", "carol")
        self._reg_proj("p-boss", "boss")
        self._reg_proj("p-unowned", None)

        boss_id = self._ident("boss", "admin")
        # 1. 撤回前：allowed_projects 含管理员项目、无主项目及 alice/carol
        _, for_host0 = self.OV._to_worker([], T0, {"weight": {}, "pause": {}, "focus": {}, "owner": {}})
        h0 = self.CF.active_hosts()[0]
        self.assertEqual(
            for_host0(h0)["sched.json"]["allowed_projects"],
            ["p-alice", "p-boss", "p-carol", "p-unowned"],
        )

        # 2. 管理员移出 alice 与 boss：仅 alice 被计入 revoked（管理员始终对公共机有权），且经 Agent sync_put 同步写盘 sched.json 移除 p-alice
        snap = {
            "generated": T0,
            "hosts": [{
                "id": "pub-fix", "standalone": True, "worker_up": True, "error": None,
                "status": {
                    "running": [],
                    "waiting": [{"project": "p-alice", "name": "a_wait"}],
                    "queues": [{"project": "p-alice", "root": "/work/users/alice/projects/p-alice", "jobs": "q.txt"}],
                },
            }],
            "regs": [],
        }
        from labmon import agent as AG, labmon_agent as LA
        ag_pub = LA.LabmonAgent(
            urls=["https://127.0.0.1:9"], host_id="pub-fix", token="lma_dummy",
            worker_home=str(wh), data_root=str(self.base / "pub_data"),
        )
        with mock.patch.object(AG, "is_online", return_value=True), \
                mock.patch.object(AG, "dispatch", side_effect=lambda hid, op, payload, **kw: ag_pub.execute_op(op, payload)):
            res = self.EH.edit_external("pub-fix", {"users": ["carol"]}, boss_id, snap=snap)
        rev = res["revoked_summary"]
        self.assertEqual(rev["revoked"], ["alice"])
        self.assertTrue(rev["sched_synced"])
        sched_path = wh / "hosts" / "pub-fix" / "sched.json"
        self.assertTrue(sched_path.is_file())
        written = json.loads(sched_path.read_text())
        self.assertEqual(written["allowed_projects"], ["p-boss", "p-carol", "p-unowned"])
        self.assertNotIn("p-alice", written["allowed_projects"])

        # 3. 真实 worker 读取刚落盘的 sched.json：allowed_projects 立刻排除 p-alice，允许 p-carol 与 p-boss
        w_mod = fixtures.worker_module(w_root, LABMON_STANDALONE="1")
        w = w_mod.Worker("pub-fix", standalone=True)
        ap = w.allowed_projects()
        self.assertEqual(ap, {"p-boss", "p-carol", "p-unowned"})
        self.assertNotIn("p-alice", ap)

        # 4. 公共固定机配 users = ["*"] 时不限项目（allowed_projects = None）
        self._write_hosts(
            f'[[hosts]]\nid = "pub-fix"\nlabel = "实验室公共机"\ntransport = "agent"\nstandalone = true\nshare = "private"\n'
            f'worker_home = "{wh}"\nusers = ["*"]\n'
        )
        _, for_host_star = self.OV._to_worker([], T0, {"weight": {}, "pause": {}, "focus": {}, "owner": {}})
        self.assertIsNone(for_host_star(self.CF.active_hosts()[0])["sched.json"]["allowed_projects"])

    def test_force_stop_revoked_pushes_sched_before_kill_and_skips_when_unreachable(self):
        """Codex 审查回归（P1）：强停前必先同步写盘新 sched.json，确保强停 j1 释放槽位后 worker 绝不放行被撤回者的后续任务 j2；不可达时跳过强停。"""
        w_root = self.base / "w_pers"
        wh = w_root / "home"
        hdir = wh / "hosts" / "bob-pc"
        qdir = hdir / "queues"
        qdir.mkdir(parents=True)
        # 预写旧 sched.json（仍允许 p-alice）
        (hdir / "sched.json").write_text(json.dumps({
            "allowed_projects": ["p-alice", "p-bob"],
            "owner_projects": ["p-bob"],
            "standalone": True,
        }))
        # 为 p-alice 登记含 j1 + j2 的本地清单，模拟 j1 在跑、j2 待跑
        proj_dir = self.base / "data" / "users" / "alice" / "projects" / "p-alice"
        st_dir = proj_dir / "state"
        st_dir.mkdir(parents=True)
        (proj_dir / "q.txt").write_text("j1 | echo 1\nj2 | echo 2\n")
        (proj_dir / "q.env").write_text(f"QUEUE_STATE={st_dir}\nQUEUE_LOGS={proj_dir / 'logs'}\n")
        (qdir / "q1.json").write_text(json.dumps({
            "root": str(proj_dir), "jobs": "q.txt", "project": "p-alice", "stop": "boundary",
        }))

        self._write_hosts(
            f'[[hosts]]\nid = "bob-pc"\nlabel = "Bob个人机"\ntransport = "agent"\nstandalone = true\nshare = "private"\n'
            f'worker_home = "{wh}"\ndata_root = "{self.base / "data"}"\n'
            f'owner = "bob"\nusers = ["bob", "alice"]\n'
        )
        self._reg_proj("p-bob", "bob")
        self._reg_proj("p-alice", "alice")
        bob_id = self._ident("bob", "user")

        snap = {
            "generated": T0,
            "hosts": [{
                "id": "bob-pc", "standalone": True, "owner": "bob",
                "host_kind": "owner_shared", "shared_count": 1, "worker_up": True, "error": None,
                "status": {
                    "running": [
                        {"project": "p-alice", "name": "j1", "pid": 43210, "t0": T0 - 30, "root": str(proj_dir), "queue": "q.txt"},
                    ],
                    "waiting": [{"project": "p-alice", "name": "j2"}],
                    "queues": [{"project": "p-alice", "root": str(proj_dir), "jobs": "q.txt"}],
                },
            }],
            "regs": [],
        }

        # 场景 A：可达 Agent 主机，真实经 sync_put 落盘 sched.json 后再发 kill_job，验证 worker 强停 j1 后 settle()+requests() 绝不放行 j2
        observed_sched_at_kill: list[dict] = []
        from labmon import agent as AG, labmon_agent as LA
        ag_bob = LA.LabmonAgent(
            urls=["https://127.0.0.1:9"], host_id="bob-pc", token="lma_dummy",
            worker_home=str(wh), data_root=str(self.base / "data"),
        )

        def check_kill_order(who, project, host, job, **kw):
            # 此时磁盘上的 sched.json 必须已经更新完毕（不含 p-alice）
            cur_sched = json.loads((hdir / "sched.json").read_text())
            observed_sched_at_kill.append(cur_sched)
            return {"ok": True}

        with mock.patch.object(AG, "is_online", return_value=True), \
                mock.patch.object(AG, "dispatch", side_effect=lambda hid, op, payload, **kw: ag_bob.execute_op(op, payload)), \
                mock.patch("labmon.queuectl.kill_job", side_effect=check_kill_order):
            res = self.EH.edit_external("bob-pc", {"users": ["bob"], "force_stop_revoked": True}, bob_id, snap=snap)

        self.assertTrue(res["revoked_summary"]["sched_synced"])
        self.assertEqual(res["revoked_summary"]["stopped_count"], 1)
        self.assertEqual(len(observed_sched_at_kill), 1)
        self.assertEqual(observed_sched_at_kill[0]["allowed_projects"], ["p-bob"])
        self.assertNotIn("p-alice", observed_sched_at_kill[0]["allowed_projects"])

        # 模拟 j1 已被杀（写 .failed），worker 读取最新 sched.json 并执行 registry() + settle() + requests()：p-alice 队列已被硬隔离过滤，j2 绝不会放行
        (st_dir / "j1.failed").write_text("人工终止\n")
        w_mod = fixtures.worker_module(w_root, LABMON_STANDALONE="1", LABMON_RESTRICT_PROJECTS="1")
        w = w_mod.Worker("bob-pc", standalone=True)
        self.assertEqual(w.allowed_projects(), {"p-bob"})
        queues = w.registry()
        w.settle(queues)
        waiting, reqs = w.requests(queues, False)
        self.assertEqual(queues, [], "强停 j1 后，被撤回者 p-alice 的队列必须被新 allowed_projects 硬隔离过滤")
        self.assertEqual(reqs, [], "强停 j1 后，被撤回者 p-alice 的后续任务 j2 绝不能进入放行队列")

        # 场景 B：主机不可达（push_host_sched 失败）时，force_stop_revoked=True 必须跳过 kill_job，避免误放后续任务
        self.EH.edit_external("bob-pc", {"users": ["bob", "alice"]}, bob_id, snap=snap)
        with mock.patch.object(self.OV, "push_host_sched", return_value=(False, "Agent 主机 bob-pc 当前离线")), \
                mock.patch("labmon.queuectl.kill_job") as mkill:
            res_off = self.EH.edit_external("bob-pc", {"users": ["bob"], "force_stop_revoked": True}, bob_id, snap=snap)
            mkill.assert_not_called()
        rev_off = res_off["revoked_summary"]
        self.assertFalse(rev_off["sched_synced"])
        self.assertEqual(rev_off["stopped_count"], 0)
        self.assertEqual(rev_off["stop_failed_count"], 1)
        self.assertIn("离线", rev_off.get("sched_error", ""))
        self.assertIn("未能终止", res_off["msg"])

    def test_agent_push_put_now_and_op_sync_put(self):
        """Agent 通道同步落盘（sync_put）：在线时立即原子写盘并更新 _put_sig，离线时保留持久 put 缓存并返回失败。"""
        from labmon import agent as AG, labmon_agent as LA
        self._write_hosts(
            '[[hosts]]\nid = "ag-1"\nlabel = "Agent机"\ntransport = "agent"\nstandalone = true\n'
            'owner = "bob"\nusers = ["bob"]\n'
        )
        h = self.CF.active_hosts()[0]
        wh = self.base / "ag_wh"
        wh.mkdir(parents=True)
        # 1. Agent 侧 _op_sync_put 原子落盘 sched.json 并同步 _put_sig
        ag_cli = LA.LabmonAgent(
            urls=["https://127.0.0.1:9"], host_id="ag-1", token="lma_dummy",
            worker_home=str(wh), data_root=str(self.base / "ag_data"),
        )
        r_op = ag_cli.execute_op("sync_put", {
            "files": {"sched.json": {"allowed_projects": ["p-bob"], "owner_projects": None}},
            "put_sig": "sig-123",
        })
        self.assertTrue(r_op["ok"])
        sp = wh / "hosts" / "ag-1" / "sched.json"
        self.assertTrue(sp.is_file())
        self.assertEqual(json.loads(sp.read_text())["allowed_projects"], ["p-bob"])
        self.assertEqual(ag_cli._put_sig, "sig-123")

        # 2. 服务端 push_put_now：离线返回 (False, ...)，但已写入持久 put 文件
        with mock.patch.object(AG, "is_online", return_value=False):
            ok_off, err_off = AG.push_put_now(h, {"sched.json": {"allowed_projects": ["p-bob"]}})
        self.assertFalse(ok_off)
        self.assertIn("离线", err_off)
        saved_put, _ = AG._load_put("ag-1")
        self.assertEqual(saved_put["sched.json"]["allowed_projects"], ["p-bob"])

        # 3. 服务端 push_put_now：在线时派发 sync_put 并返回 (True, "")
        with mock.patch.object(AG, "is_online", return_value=True), \
                mock.patch.object(AG, "dispatch", side_effect=lambda hid, op, payload, **kw: ag_cli.execute_op(op, payload)) as mdisp:
            ok_on, err_on = AG.push_put_now(h, {"sched.json": {"allowed_projects": ["p-bob", "p-carol"]}})
        self.assertTrue(ok_on, err_on)
        mdisp.assert_called_once()
        self.assertEqual(mdisp.call_args[0][1], "sync_put")
        self.assertEqual(json.loads(sp.read_text())["allowed_projects"], ["p-bob", "p-carol"])


if __name__ == "__main__":
    unittest.main()

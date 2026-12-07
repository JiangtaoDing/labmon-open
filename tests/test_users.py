"""看板账号、会话与令牌（labmon/users.py，#160）的离线测试：口令只存哈希、连着输错锁定、设置码、作用域与角色取交集、吊销立即生效、最后一个管理员。

    python -m unittest tests.test_users -v
"""
from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fixtures  # noqa: E402,F401  （设好测试环境：不发通知、不碰钥匙串）

from labmon import users as U  # noqa: E402
from labmon.records import records  # noqa: E402

T0 = 1_800_000_000.0


def hdr(token=None, cookie=None) -> dict:
    """请求头：令牌走 Authorization，会话走 Cookie。"""
    h = {}
    if token:
        h["Authorization"] = f"Bearer {token}"
    if cookie:
        h["Cookie"] = f"{U.COOKIE}={cookie}"
    return h


class UsersBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {"LABMON_STATE": str(Path(self.tmp.name) / "state"), "LABMON_HOSTS": str(Path(self.tmp.name) / "hosts.toml")})
        self.env.start()
        self.iters = mock.patch.object(U, "ITER", 1000)       # 测试里 PBKDF2 少算几轮
        self.iters.start()
        U._GHOST.clear()

    def tearDown(self):
        self.iters.stop()
        self.env.stop()
        self.tmp.cleanup()

    def admin(self, name="boss", pw="correct horse", t=T0) -> str:
        """建一个设好口令的管理员，返回会话原文。"""
        code = fixtures.add_account(name, "admin", "本机命令行", t=t)
        raw, _ = U.setup(name, code, pw, "lan", t=t)
        return raw


class StoreTest(UsersBase):
    def test_local_bootstrap_requires_roster_then_opens_admin(self):
        import contextlib
        import io
        from labmon.__main__ import cmd_user
        from labmon import fleet as F
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            add = ["add", "boss", "--person", "Owner", "--admin"]
            self.assertEqual(cmd_user(add), 3)
            self.assertIsNone(U.account("boss"))
            self.assertEqual(cmd_user(["person", "Owner"]), 0)
            self.assertIn("Owner", F.registered_people())
            self.assertEqual(cmd_user(add), 0)
        self.assertIn("设置码", out.getvalue())
        self.assertEqual(U.listing(directory=True)["users"][0]["fleet_person"], "Owner")

    def test_account_directory_keeps_registered_people_when_config_is_unreadable(self):
        from labmon import fleetboot as FB
        self.admin()
        FB.set_person("Pending", create=True, roster_only=True)
        Path(os.environ["LABMON_HOSTS"]).write_text("[fleet\n")
        listing = U.listing(directory=True)
        self.assertEqual(listing["people"], ["boss", "Pending"])
        self.assertEqual(listing["users"][0]["fleet_person"], "boss")
        self.assertIn("hosts_error", listing)
        self.assertIn("people_error", listing)
        self.assertNotIn("person_choices", listing)

    def test_only_one_account_can_open_for_registered_person(self):
        import concurrent.futures
        from labmon import fleetboot as FB
        self.admin()
        FB.set_person("Owner", create=True, roster_only=True)

        def add(name):
            try:
                return U.add(name, "user", "boss", person="Owner")
            except U.Denied as e:
                return e.code

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(add, ("amy", "bob")))
        self.assertEqual(results.count(409), 1)
        self.assertEqual(sum(isinstance(v, str) for v in results), 1)

    def test_no_plaintext_and_mode_600(self):
        code = fixtures.add_account("boss", "admin", "本机命令行", t=T0)
        raw, who = U.setup("boss", code.lower().replace("-", " "), "correct horse", "lan", "Safari", t=T0)   # 设置码不分大小写、不管空格与连字符
        self.assertEqual(who, "boss")
        tok, _ = U.token_add("boss", "部署", ["deploy"], t=T0)
        text = U.path().read_text()
        for secret in ("correct horse", code, code.replace("-", ""), raw, tok):
            self.assertNotIn(secret, text)
        d = json.loads(text)
        self.assertRegex(d["users"]["boss"]["pw"], r"^pbkdf2_sha256\$1000\$[A-Za-z0-9+/=]+\$[A-Za-z0-9+/=]+$")
        self.assertIsNone(d["users"]["boss"]["setup"])                   # 用过的设置码作废
        self.assertEqual(stat.S_IMODE(U.path().stat().st_mode), 0o600)
        self.assertTrue(tok.startswith("lm_"))

    def test_pw_hash_salted_and_checked(self):
        a, b = U.hash_pw("same pw 123"), U.hash_pw("same pw 123")
        self.assertNotEqual(a, b)                                          # 随机盐
        self.assertTrue(U._pw_ok(a, "same pw 123"))
        self.assertFalse(U._pw_ok(a, "same pw 124"))
        self.assertFalse(U._pw_ok(None, "anything"))
        self.assertFalse(U._pw_ok("garbage", "anything"))
        self.assertTrue(U._pw_ok(U.hash_pw("x" * 8, it=500), "x" * 8))     # 轮数随哈希存：以后加轮数旧口令照样认

    def test_corrupt_file_means_nobody(self):
        sid = self.admin()
        U.path().write_text("{坏了")
        with self.assertRaises(U.Denied) as e:
            U.check(hdr(cookie=sid), "read")
        self.assertEqual(e.exception.code, 401)
        self.assertFalse(U.any_user())


class LoginTest(UsersBase):
    def test_login_and_wrong_pw(self):
        self.admin()
        raw, who = U.login("BOSS", "correct horse", "public", t=T0 + 5)     # 名字不分大小写
        self.assertEqual(who, "boss")
        w = U.check(hdr(cookie=raw), "admin", admin=True, t=T0 + 6)
        self.assertEqual((w.name, w.role, w.via), ("boss", "admin", "session"))
        self.assertIn(U.ACCOUNT, w.scopes)
        with self.assertRaises(U.Denied) as e:
            U.login("boss", "wrong", "lan", t=T0 + 7)
        self.assertEqual((e.exception.code, e.exception.msg), (401, "登录名或口令不对"))

    def test_lock_after_five_failures_then_unlock(self):
        self.admin()
        for i in range(U.FAIL_MAX):
            with self.assertRaises(U.Denied) as e:
                U.login("boss", f"wrong{i}", "lan", t=T0 + 10 + i)
            self.assertEqual(e.exception.code, 401)
        with self.assertRaises(U.Denied) as e:                             # 锁着时对的口令也不行
            U.login("boss", "correct horse", "lan", t=T0 + 20)
        self.assertEqual(e.exception.code, 429)
        self.assertIn("15 分钟", e.exception.msg)
        self.assertTrue(any("连着输错 5 次" in r["msg"] for r in records(cat="config")))
        raw, _ = U.login("boss", "correct horse", "lan", t=T0 + 20 + U.LOCK_S)    # 15 分钟后解锁
        self.assertTrue(raw)
        self.assertNotIn("fails", json.loads(U.path().read_text())["users"]["boss"])   # 登录成功清零

    def test_lock_rechecked_before_write(self):
        # 并发的几次登录都在第一次失败落盘前过了开头的锁检查、排在 PBKDF2 上（PR #176 审查）：写之前按最新的账号状态再查锁，
        # 锁了的对的口令也不收、不清锁；错的不再记次数、不延长锁
        self.admin()
        lock = T0 + 30 + U.LOCK_S
        real = U._pw_ok

        def racing(stored, pw):
            with U._edit() as d:                                           # 验口令的这段时间里，别的请求输错满 5 次、把账号锁上了
                d["users"]["boss"]["lock"] = lock
            return real(stored, pw)
        for pw in ("correct horse", "wrong"):
            with U._edit() as d:
                d["users"]["boss"].pop("lock", None)
            with mock.patch.object(U, "_pw_ok", racing), self.assertRaises(U.Denied) as e:
                U.login("boss", pw, "lan", t=T0 + 30)
            self.assertEqual(e.exception.code, 429, pw)
            d = json.loads(U.path().read_text())
            self.assertEqual(len(d["sessions"]), 1, pw)                    # 只有 admin() 设口令时那一个，没开新会话
            self.assertEqual((d["users"]["boss"].get("lock"), d["users"]["boss"].get("fails")), (lock, None), pw)

    def test_unknown_name_same_answer_and_lock(self):
        self.admin()
        for i in range(U.FAIL_MAX):
            with self.assertRaises(U.Denied) as e:
                U.login("ghost", "whatever", "lan", t=T0 + i)
            self.assertEqual((e.exception.code, e.exception.msg), (401, "登录名或口令不对"))
        with self.assertRaises(U.Denied) as e:
            U.login("ghost", "whatever", "lan", t=T0 + 10)
        self.assertEqual(e.exception.code, 429)
        self.assertNotIn("ghost", U.path().read_text())                    # 不存在的名字不落盘
        with mock.patch.object(U, "_pw_ok", wraps=U._pw_ok) as kdf:        # 不存在的名字照样算一次 PBKDF2
            with self.assertRaises(U.Denied):
                U.login("nobody", "whatever", "lan", t=T0)
            self.assertEqual(kdf.call_count, 1)

    def test_setup_code_single_use_and_expiry(self):
        code = fixtures.add_account("boss", "admin", "本机命令行", t=T0)
        with self.assertRaises(U.Denied) as e:
            U.setup("boss", code, "short", "lan", t=T0)
        self.assertEqual(e.exception.code, 400)                            # 口令太短：不算一次输错
        with self.assertRaises(U.Denied) as e:
            U.setup("boss", "AAAA-BBBB-CCCC", "long enough", "lan", t=T0)
        self.assertEqual((e.exception.code, e.exception.msg), (401, "登录名或设置码不对"))
        U.setup("boss", code, "long enough", "lan", t=T0 + 1)
        with self.assertRaises(U.Denied):                                  # 用过就作废
            U.setup("boss", code, "another one", "lan", t=T0 + 2)
        code2 = fixtures.add_account("amy", "user", "boss", t=T0)
        with self.assertRaises(U.Denied) as e:
            U.setup("amy", code2, "long enough", "lan", t=T0 + U.SETUP_S + 1)
        self.assertEqual(e.exception.code, 400)
        self.assertIn("过期", e.exception.msg)
        self.assertIn("人员与账号", e.exception.msg)

    def test_login_setup_code_fallback_and_security(self):
        # #841：误将真实设置码当口令填进 login，经完整 PBKDF2 失败 + 锁内复核后精准返回 409 need_setup / 400 setup_expired，
        # 不累加 fails、不消耗码、不回传原文；输错任意 1 位、不存在账号、已设口令账号或并发失效均统一 401，已锁仍 429
        self.admin()
        code = fixtures.add_account("amy", "user", "boss", t=T0)
        # 先输错 4 次，再输真实设置码（含小写/去连字符/首尾空格）：409 need_setup，fails 保持 4（既不锁号也不清零），不消耗设置码
        for i in range(U.FAIL_MAX - 1):
            with self.assertRaises(U.Denied) as e:
                U.login("amy", f"wrong-pw-{i}", "lan", t=T0 + i)
            self.assertEqual((e.exception.code, e.exception.msg, e.exception.extra), (401, "登录名或口令不对", {}))
        variant = f"  {code.lower().replace('-', ' ')}  "
        with mock.patch.object(U, "_pw_ok", wraps=U._pw_ok) as kdf:
            with self.assertRaises(U.Denied) as e:
                U.login("AMY", variant, "lan", t=T0 + 10)
            self.assertEqual(kdf.call_count, 1)                            # 必须完整跑完 PBKDF2，零时序捷径
        self.assertEqual(e.exception.code, 409)
        self.assertEqual(e.exception.extra, {"need_setup": True})
        self.assertNotIn(code, e.exception.msg)
        d = json.loads(U.path().read_text())
        self.assertEqual(d["users"]["amy"].get("fails"), U.FAIL_MAX - 1)   # 不累加也不清零
        self.assertIsNotNone(d["users"]["amy"].get("setup"))               # 不消耗设置码

        # 差 1 位设置码：零枚举面，仍 401 并触发第 5 次锁定
        last = code[-1]
        bad_code = code[:-1] + ("2" if last != "2" else "3")
        with mock.patch.object(U, "_pw_ok", wraps=U._pw_ok) as kdf:
            with self.assertRaises(U.Denied) as e:
                U.login("amy", bad_code, "lan", t=T0 + 11)
            self.assertEqual(kdf.call_count, 1)
        self.assertEqual((e.exception.code, e.exception.msg, e.exception.extra), (401, "登录名或口令不对", {}))

        # 已锁定账号传入真实未过期设置码：仍严格 429，不泄露设置码有效
        with self.assertRaises(U.Denied) as e:
            U.login("amy", code, "lan", t=T0 + 12)
        self.assertEqual(e.exception.code, 429)
        self.assertEqual(e.exception.extra, {})

        # 解锁后同一设置码仍可正常完成 setup 激活，且激活后该码不再触发 need_setup
        sid, who = U.setup("amy", code, "amy new password", "lan", t=T0 + 12 + U.LOCK_S)
        self.assertTrue(sid and who == "amy")
        with self.assertRaises(U.Denied) as e:
            U.login("amy", code, "lan", t=T0 + 20 + U.LOCK_S)
        self.assertEqual((e.exception.code, e.exception.msg, e.exception.extra), (401, "登录名或口令不对", {}))

        # 已过期设置码：400 setup_expired，不累加 fails、不消耗 setup、不回传原文
        code_exp = fixtures.add_account("carol", "user", "boss", t=T0)
        with self.assertRaises(U.Denied) as e:
            U.login("carol", code_exp, "lan", t=T0 + U.SETUP_S + 5)
        self.assertEqual(e.exception.code, 400)
        self.assertEqual(e.exception.extra, {"setup_expired": True})
        self.assertIn("人员与账号", e.exception.msg)
        self.assertNotIn(code_exp, e.exception.msg)
        d = json.loads(U.path().read_text())
        self.assertIsNone(d["users"]["carol"].get("fails"))
        self.assertIsNotNone(d["users"]["carol"].get("setup"))

        # 不存在的账号输入合法设置码形态：401 且完整算 PBKDF2
        with mock.patch.object(U, "_pw_ok", wraps=U._pw_ok) as kdf:
            with self.assertRaises(U.Denied) as e:
                U.login("nonexistent", code_exp, "lan", t=T0 + 5)
            self.assertEqual(kdf.call_count, 1)
        self.assertEqual((e.exception.code, e.exception.msg, e.exception.extra), (401, "登录名或口令不对", {}))

    def test_login_setup_code_race_conditions(self):
        # 并发竞争：在验口令 PBKDF2 期间发生锁定、设置码被消费、被重置换码或账号被删，锁内复核均能安全拦截
        self.admin()
        real = U._pw_ok

        # 1. 并发被锁 → 429
        code1 = fixtures.add_account("r1", "user", "boss", t=T0)
        def race_lock(stored, pw):
            with U._edit() as d:
                d["users"]["r1"]["lock"] = T0 + 10 + U.LOCK_S
            return real(stored, pw)
        with mock.patch.object(U, "_pw_ok", race_lock), self.assertRaises(U.Denied) as e:
            U.login("r1", code1, "lan", t=T0 + 10)
        self.assertEqual((e.exception.code, e.exception.extra), (429, {}))

        # 2. 并发设置码已被 setup 消费 → 401
        code2 = fixtures.add_account("r2", "user", "boss", t=T0)
        def race_consumed(stored, pw):
            with U._edit() as d:
                d["users"]["r2"]["setup"] = None
            return real(stored, pw)
        with mock.patch.object(U, "_pw_ok", race_consumed), self.assertRaises(U.Denied) as e:
            U.login("r2", code2, "lan", t=T0 + 10)
        self.assertEqual((e.exception.code, e.exception.extra), (401, {}))

        # 3. 并发管理员重置换了新码 → 401
        code3 = fixtures.add_account("r3", "user", "boss", t=T0)
        def race_reset(stored, pw):
            with U._edit() as d:
                _, d["users"]["r3"]["setup"] = U._new_code(T0 + 10)
            return real(stored, pw)
        with mock.patch.object(U, "_pw_ok", race_reset), self.assertRaises(U.Denied) as e:
            U.login("r3", code3, "lan", t=T0 + 10)
        self.assertEqual((e.exception.code, e.exception.extra), (401, {}))

        # 4. 并发账号被删 → 401
        code4 = fixtures.add_account("r4", "user", "boss", t=T0)
        def race_del(stored, pw):
            with U._edit() as d:
                d["users"].pop("r4", None)
            return real(stored, pw)
        with mock.patch.object(U, "_pw_ok", race_del), self.assertRaises(U.Denied) as e:
            U.login("r4", code4, "lan", t=T0 + 10)
        self.assertEqual((e.exception.code, e.exception.extra), (401, {}))

    def test_change_pw_logs_out_other_browsers(self):
        a = self.admin()
        b, _ = U.login("boss", "correct horse", "public", t=T0 + 1)
        tok, _ = U.token_add("boss", "读", ["read"], t=T0)
        who = U.check(hdr(cookie=a), U.ACCOUNT, t=T0 + 2)
        with self.assertRaises(U.Denied) as e:
            U.change_pw(who, "wrong", "brand new pw", t=T0 + 3)
        self.assertEqual((e.exception.code, e.exception.msg), (403, "原口令不对"))    # 不是 401：会话还有效，页面不该跳登录页（PR #176 审查）
        self.assertIn("别的 1 个浏览器", U.change_pw(who, "correct horse", "brand new pw", t=T0 + 3))
        U.check(hdr(cookie=a), "read", t=T0 + 4)                            # 这个浏览器留着
        with self.assertRaises(U.Denied):
            U.check(hdr(cookie=b), "read", t=T0 + 4)
        U.check(hdr(token=tok), "read", t=T0 + 4)                           # 令牌不动
        U.login("boss", "brand new pw", "lan", t=T0 + 5)


class ScopeTest(UsersBase):
    def test_public_ops_changes_existing_credentials(self):
        sid = self.admin()
        self.admin("other")
        token, _ = U.token_add("boss", "admin", ["admin"], t=T0)
        narrow, _ = U.token_add("boss", "project", ["project"], t=T0)
        for enabled in (True, False, True):
            U.set_public_ops("boss", enabled, "other")
            for headers in (hdr(cookie=sid), hdr(token=token)):
                who = U.check(headers, "read", t=T0)
                self.assertEqual(U.me(who, "public")["ops"], enabled)
            self.assertFalse(U.can_ops(U.check(hdr(token=narrow), "read", t=T0), "public"))
        U.set_role("boss", "user", "other")
        self.assertFalse(U.can_ops(U.check(hdr(cookie=sid), "read", t=T0), "public"))
        U.set_role("boss", "admin", "other")
        self.assertFalse(U.can_ops(U.check(hdr(cookie=sid), "read", t=T0), "public"))
        with self.assertRaises(U.Denied):
            U.set_public_ops("boss", "yes", "other")

    def test_ssh_setup_default_toggle_and_legacy_records(self):
        """#865：ssh_setup 缺省与历史缺失记录默认 False，支持开通指定与管理员切换，非布尔拒绝，变更入 config 审计，且不随降级清除。"""
        Path(self.tmp.name, "hosts.toml").write_text(
            '[[hosts]]\nid = "srv-lab"\nlabel = "实验室机"\nssh = "root@192.0.2.11"\nport = 15155\nworker_home = "/data/share/labmon"\nusers = ["amy"]\n',
            encoding="utf-8",
        )
        boss_sid = self.admin()
        self.admin("other")
        # 1. 缺省 False：开通后 users.json 落盘 False，/api/me 返回 ssh_setup=False 且 ssh_hosts=[]
        code_amy = fixtures.add_account("amy", "user", "boss", t=T0)
        amy_sid, _ = U.setup("amy", code_amy, "amy password", "lan", t=T0)
        amy_who = U.check(hdr(cookie=amy_sid), "read", t=T0)
        me0 = U.me(amy_who, "lan")
        self.assertFalse(me0["ssh_setup"])
        self.assertEqual(me0["ssh_hosts"], [])

        # 2. 历史账号 users.json 中没有 ssh_setup 键时，同样默认解析为 False（无需迁移）
        raw = json.loads(U.path().read_text(encoding="utf-8"))
        raw["users"]["amy"].pop("ssh_setup", None)
        U.path().write_text(json.dumps(raw), encoding="utf-8")
        me_legacy = U.me(amy_who, "lan")
        self.assertFalse(me_legacy["ssh_setup"])
        self.assertEqual(me_legacy["ssh_hosts"], [])

        # 3. 开通时显式传 ssh_setup=True；非布尔值拒绝 400
        from labmon import fleetboot as FB
        FB.set_person("CAROL", create=True, roster_only=True)
        with self.assertRaises(U.Denied) as bad_add:
            U.add("carol", "user", "boss", t=T0, person="CAROL", ssh_setup="yes")  # type: ignore[arg-type]
        self.assertEqual(bad_add.exception.code, 400)
        code_carol = U.add("carol", "user", "boss", t=T0, person="CAROL", ssh_setup=True)
        carol_sid, _ = U.setup("carol", code_carol, "carol password", "lan", t=T0)
        carol_me = U.me(U.check(hdr(cookie=carol_sid), "read", t=T0), "lan")
        self.assertTrue(carol_me["ssh_setup"])
        self.assertEqual(carol_me["ssh_hosts"], [])  # carol 无实验室 SSH 主机

        # 4. set_ssh_setup 切换普通用户与管理员（管理员降级不清除），非布尔 400，不存在 404，变更入 config 审计
        U.set_ssh_setup("amy", True, "boss")
        me_on = U.me(amy_who, "lan")
        self.assertTrue(me_on["ssh_setup"])
        self.assertEqual([h["id"] for h in me_on["ssh_hosts"]], ["srv-lab"])

        U.set_ssh_setup("boss", True, "other")
        boss_who = U.check(hdr(cookie=boss_sid), "read", t=T0)
        self.assertTrue(U.me(boss_who, "lan")["ssh_setup"])
        self.assertEqual([h["id"] for h in U.me(boss_who, "lan")["ssh_hosts"]], ["srv-lab"])
        U.set_role("boss", "user", "other")
        self.assertTrue(U.me(U.check(hdr(cookie=boss_sid), "read", t=T0), "lan")["ssh_setup"])
        U.set_role("boss", "admin", "other")

        U.set_ssh_setup("amy", False, "boss")
        me_off = U.me(amy_who, "lan")
        self.assertFalse(me_off["ssh_setup"])
        self.assertEqual(me_off["ssh_hosts"], [])

        for bad_v in ("yes", 1, None):
            with self.assertRaises(U.Denied) as e:
                U.set_ssh_setup("amy", bad_v, "boss")  # type: ignore[arg-type]
            self.assertEqual(e.exception.code, 400)
        with self.assertRaises(U.Denied) as e404:
            U.set_ssh_setup("nobody", True, "boss")
        self.assertEqual(e404.exception.code, 404)

        # 5. listing() 真实上游集成：ssh_setup 与只读 has_lab_ssh 准确
        rows = {u["name"]: u for u in U.listing(t=T0)["users"]}
        self.assertEqual((rows["boss"]["ssh_setup"], rows["boss"]["has_lab_ssh"]), (True, True))
        self.assertEqual((rows["amy"]["ssh_setup"], rows["amy"]["has_lab_ssh"]), (False, True))
        self.assertEqual((rows["carol"]["ssh_setup"], rows["carol"]["has_lab_ssh"]), (True, False))

        # 6. 审计日志记入「配置改动」分类
        msgs = [r.get("msg") or "" for r in records(cat="config", limit=50)]
        self.assertTrue(any("把 amy 的配本机 SSH 设为「要（需配固定私钥）」" in m for m in msgs))
        self.assertTrue(any("把 amy 的配本机 SSH 设为「不要（已配好）」" in m for m in msgs))

    def test_token_scopes_and_role(self):
        sid = self.admin()
        ro, _ = U.token_add("boss", "只读", ["read"], t=T0)
        dep, _ = U.token_add("boss", "部署", ["deploy"], t=T0)
        pj, _ = U.token_add("boss", "会话", ["project"], t=T0)
        self.assertEqual(U.check(hdr(token=dep), ("project", "deploy"), t=T0).scopes, {"deploy", "read"})
        for tok, need in ((ro, "project"), (dep, "admin"), (pj, "admin"), (ro, U.ACCOUNT)):
            with self.assertRaises(U.Denied) as e:
                U.check(hdr(token=tok), need, t=T0)
            self.assertEqual(e.exception.code, 403)
        self.assertTrue(U.can_ops(U.check(hdr(cookie=sid), "admin", t=T0), "lan"))
        self.assertFalse(U.can_ops(U.check(hdr(cookie=sid), "admin", t=T0), "public"))
        self.assertFalse(U.can_ops(U.check(hdr(token=pj), "read", t=T0), "lan"))     # project 令牌做不了平台操作
        code = fixtures.add_account("amy", "user", "boss", t=T0)
        amy, _ = U.setup("amy", code, "amy password", "lan", t=T0)
        w = U.check(hdr(cookie=amy), "read", t=T0)
        self.assertEqual(w.scopes, {"read", "project", U.ACCOUNT})
        for need, admin in (("admin", False), ("read", True)):
            with self.assertRaises(U.Denied) as e:
                U.check(hdr(cookie=amy), need, admin=admin, t=T0)
            self.assertEqual(e.exception.code, 403)
        project, _ = U.token_add("amy", "实验", ["project"], t=T0)
        self.assertEqual(U.check(hdr(token=project), "project", t=T0).scopes, {"read", "project"})
        with self.assertRaises(U.Denied) as e:
            U.token_add("amy", "x", ["admin"], t=T0)
        self.assertEqual(e.exception.code, 403)
        me = U.me(w, "lan")
        self.assertEqual((me["admin"], me["ops"], me["write"], me["token_scopes"]), (False, False, True, ["read", "project"]))

    def test_admin_token_expires_in_an_hour(self):
        self.admin()
        tok, v = U.token_add("boss", "临时", ["admin"], t=T0)
        self.assertEqual(v["until"], T0 + U.ADMIN_TOKEN_S)
        U.check(hdr(token=tok), "admin", admin=True, t=T0 + 3599)
        with self.assertRaises(U.Denied) as e:
            U.check(hdr(token=tok), "read", t=T0 + 3601)
        self.assertEqual(e.exception.code, 401)

    def test_demoted_admin_loses_admin_at_once(self):
        self.admin()
        code = fixtures.add_account("amy", "admin", "boss", t=T0)
        amy, _ = U.setup("amy", code, "amy password", "lan", t=T0)
        tok, _ = U.token_add("amy", "临时", ["admin"], t=T0)
        U.check(hdr(token=tok), "admin", admin=True, t=T0)
        U.set_role("amy", "user", "boss")
        for h in (hdr(token=tok), hdr(cookie=amy)):
            with self.assertRaises(U.Denied) as e:
                U.check(h, "admin", admin=True, t=T0 + 1)
            self.assertEqual(e.exception.code, 403)
        self.assertEqual(U.check(hdr(token=tok), "read", t=T0 + 1).scopes, {"read", "project"})     # 令牌作用域 ∩ 角色

    def test_bad_auth_header_and_missing(self):
        with self.assertRaises(U.Denied) as e:
            U.check({}, "read")
        self.assertEqual(e.exception.code, 401)
        with self.assertRaises(U.Denied) as e:
            U.check({"Authorization": "Basic abc"}, "read")
        self.assertEqual(e.exception.code, 401)


class AdminTest(UsersBase):
    def test_last_admin_cannot_be_demoted(self):
        self.admin()
        with self.assertRaises(U.Denied) as e:
            U.set_role("boss", "user", "boss")
        self.assertEqual(e.exception.code, 409)
        self.assertIn("最后一个管理员", e.exception.msg)
        fixtures.add_account("amy", "admin", "boss", t=T0)
        self.assertEqual(U.set_role("boss", "user", "amy"), "boss 现在是普通用户")
        with self.assertRaises(U.Denied):
            U.set_role("amy", "user", "amy")

    def test_remove(self):
        """删账号（人不再用看板）：连同会话与令牌立即失效；删不了自己，也删不了最后一个管理员（本机命令行同样）。"""
        self.admin()
        fixtures.add_account("amy", "user", "boss", t=T0)
        tok, _ = U.token_add("amy", "读", ["read"], t=T0)
        U.check(hdr(token=tok), "read", t=T0)
        with self.assertRaises(U.Denied) as e:
            U.remove("boss", "boss")
        self.assertEqual(e.exception.code, 409)
        with self.assertRaises(U.Denied) as e:
            U.remove("boss", "本机命令行")
        self.assertIn("最后一个管理员", e.exception.msg)
        self.assertEqual(U.remove("AMY", "boss"), "删了账号 amy，它的会话与令牌都已失效")
        with self.assertRaises(U.Denied):
            U.check(hdr(token=tok), "read", t=T0)
        self.assertEqual([u["name"] for u in U.listing(t=T0)["users"]], ["boss"])
        self.assertFalse([r for r in U._read()["tokens"].values() if r["user"] == "amy"])
        with self.assertRaises(U.Denied) as e:
            U.remove("amy", "boss")
        self.assertEqual(e.exception.code, 404)

    def test_remove_then_same_name_does_not_inherit_person(self):
        """删账号时人员绑定随账号一起删（#19：主机清单的 [fleet.account_people] 不再读，删账号也不再改主机清单）；同名新账号要重新选人。"""
        hosts = Path(os.environ["LABMON_HOSTS"])
        text = '[fleet]\n\n[fleet.account_people]\namy = "AMY"\n'
        hosts.write_text(text)
        self.admin()
        fixtures.add_account("amy", "user", "boss", t=T0, person="Amy")
        U.remove("amy", "boss")
        self.assertEqual(hosts.read_text(), text)
        fixtures.add_account("amy", "user", "boss", t=T0, person="Other")
        self.assertEqual(U.person_of("amy"), ("Other", None))

    def test_first_account_must_be_admin(self):
        with self.assertRaises(U.Denied) as e:
            fixtures.add_account("amy", "user", "本机命令行", t=T0)
        self.assertIn("--admin", e.exception.msg)
        for bad in ("", "1abc", "a b", "张三", "x" * 33):
            with self.assertRaises(U.Denied):
                U.add(bad, "admin", "本机命令行", t=T0, person="boss")
        fixtures.add_account("boss", "admin", "本机命令行", t=T0)
        with self.assertRaises(U.Denied) as e:
            U.add("Boss", "user", "boss", t=T0, person="boss")
        self.assertEqual(e.exception.code, 409)

    def test_revoke_takes_effect_immediately(self):
        sid = self.admin()
        tok, v = U.token_add("boss", "读", ["read"], t=T0)
        tok2, _ = U.token_add("boss", "部署", ["deploy"], t=T0)
        U.check(hdr(token=tok), "read", t=T0)
        self.assertIn("1 个令牌", U.revoke("boss", "boss", ids=[v["id"]], t=T0))
        with self.assertRaises(U.Denied) as e:
            U.check(hdr(token=tok), "read", t=T0)
        self.assertEqual(e.exception.code, 401)
        U.check(hdr(token=tok2), "read", t=T0)
        with self.assertRaises(U.Denied):
            U.revoke("boss", "boss", ids=[v["id"]], t=T0)
        msg = U.revoke("boss", "管理员 amy ", t=T0)
        self.assertIn("1 个会话、1 个令牌", msg)
        for h in (hdr(cookie=sid), hdr(token=tok2)):
            with self.assertRaises(U.Denied):
                U.check(h, "read", t=T0)
        self.assertTrue(any("吊销了账号 boss" in r["msg"] for r in records(cat="config")))

    def test_reset_logs_out_and_new_code(self):
        sid = self.admin()
        fixtures.add_account("amy", "user", "boss", t=T0)
        amy, _ = U.setup("amy", U.reset("amy", "boss", t=T0), "amy password", "lan", t=T0)
        tok, _ = U.token_add("amy", "读", ["read"], t=T0)
        boss_tok, _ = U.token_add("boss", "部署", ["deploy"], t=T0)
        code = U.reset("amy", "boss", t=T0 + 1)
        with self.assertRaises(U.Denied):
            U.check(hdr(cookie=amy), "read", t=T0 + 2)
        with self.assertRaises(U.Denied):
            U.login("amy", "amy password", "lan", t=T0 + 2)
        with self.assertRaises(U.Denied) as e:                             # 令牌一并吊销（#18：口令泄露时重置要把令牌也收回）
            U.check(hdr(token=tok), "read", t=T0 + 2)
        self.assertEqual(e.exception.code, 401)
        U.check(hdr(token=boss_tok), "read", t=T0 + 2)                     # 别人的令牌不动
        self.assertTrue(any("1 个令牌" in r["msg"] for r in records(cat="config") if "重置了账号 amy" in r["msg"]))
        U.setup("amy", code, "new amy pw", "lan", t=T0 + 3)
        tok2, _ = U.token_add("amy", "读", ["read"], t=T0 + 3)
        U.reset("amy", "本机命令行", self_ok=True, keep_tokens=True, t=T0 + 4)   # 本机命令行找回口令：可留着令牌
        U.check(hdr(token=tok2), "read", t=T0 + 5)
        U.setup("amy", U.reset("amy", "boss", t=T0 + 5), "new amy pw", "lan", t=T0 + 6)
        with self.assertRaises(U.Denied) as e:                             # 页面上不能重置自己
            U.reset("boss", "boss", t=T0)
        self.assertEqual(e.exception.code, 409)
        U.reset("boss", "本机命令行", self_ok=True, t=T0)
        with self.assertRaises(U.Denied):
            U.check(hdr(cookie=sid), "read", t=T0)

    def test_session_sliding_renewal(self):
        sid = self.admin()
        w = U.check(hdr(cookie=sid), "read", t=T0 + 60)
        self.assertIsNone(w.cookie)                                        # 一小时内不落盘、不重发
        w = U.check(hdr(cookie=sid), "read", t=T0 + U.TOUCH_S + 1)
        self.assertEqual(w.cookie, sid)
        late = T0 + U.SESSION_S + U.TOUCH_S                                # 续过期：从上次用起再算 30 天
        U.check(hdr(cookie=sid), "read", t=late)
        with self.assertRaises(U.Denied):
            U.check(hdr(cookie=sid), "read", t=late + U.SESSION_S + 1)

    def test_listing_has_no_secrets(self):
        sid = self.admin()
        tok, _ = U.token_add("boss", "部署", ["deploy"], t=T0)
        text = json.dumps(U.listing(t=T0))
        self.assertNotIn(tok, text)
        self.assertNotIn(sid, text)
        L = U.listing(t=T0)
        self.assertEqual([(u["name"], u["role"], u["pw"], len(u["sessions"]), len(u["tokens"])) for u in L["users"]], [("boss", "admin", True, 1, 1)])

    def test_local_ok_refuses_other_owner(self):
        self.admin()
        U.local_ok()
        with mock.patch("os.getuid", return_value=os.getuid() + 1):
            with self.assertRaises(U.Denied):
                U.local_ok()


class PeopleTest(UsersBase):
    """#19：账号对应的组内人员只认账号库的显式绑定（fleet_person）；#70 之前的账号由 migrate_people 一次迁过来。项目主人只经 owner_of 判。"""

    def legacy(self, *names, role="user"):
        """直接写几条 #70 之前的账号（没有 fleet_person 键）。"""
        with U._edit() as d:
            for n in names:
                d["users"][n] = {"role": role, "pw": None, "setup": None, "t": T0, "by": "旧版"}

    def test_migrate_legacy_accounts_once(self):
        from labmon import fleetboot as FB
        from labmon.state import file_sig, save_json, state_dir
        self.admin()                                                 # 已有绑定的：不动
        for p in ("ALICE", "Bob", "Eve"):
            FB.set_person(p, create=True, roster_only=True)
        hosts = Path(os.environ["LABMON_HOSTS"])
        hosts.write_text('[fleet]\n\n[fleet.account_people]\n"admin.a" = "ALICE"\ne2 = "Eve"\n')
        save_json(state_dir() / "snapshot.json", {"fleet": {"holders": [{"holder": "Carol"}]}})
        self.legacy("admin.a", role="admin")
        self.legacy("bob", "carol", "dave", "eve", "e2")
        notes = U.migrate_people()
        got = {n: u.get("fleet_person", "没有") for n, u in U._read()["users"].items()}
        self.assertEqual(got, {"boss": "boss", "admin.a": "ALICE",        # 主机清单里写了对应
                               "bob": "Bob", "carol": "Carol",             # 与组内人员、快照历史同名（沿用那边的拼写）
                               "dave": None,                               # 只能落到账号名本身：不关联，留给 labmon user bind
                               "eve": None, "e2": None})                   # 两个账号对上同一人：都不关联
        self.assertEqual(len(notes), 7)                                    # 迁了的 6 个各一句，外加主机清单那段可以手删
        self.assertTrue(any("labmon user bind dave" in n for n in notes))
        self.assertIn("[fleet.account_people]", notes[-1])
        self.assertEqual(len([r for r in records() if r.get("kind") == "account" and "迁移（#19）" in r["msg"]]), 6)
        # 迁完不再读主机清单的对应与快照历史：拿掉它们，结果不变
        hosts.write_text('[fleet]\n')
        save_json(state_dir() / "snapshot.json", {})
        self.assertEqual({n: U.person_of(n) for n in ("admin.a", "bob", "carol", "dave", "eve")},
                         {"admin.a": ("ALICE", None), "bob": ("Bob", None), "carol": ("Carol", None), "dave": (None, None), "eve": (None, None)})
        sig = file_sig(U.path())
        self.assertEqual(U.migrate_people(), [])                           # 第二次：什么都不做、不写文件
        self.assertEqual(file_sig(U.path()), sig)
        FB.set_person("Dave", create=True, roster_only=True)
        U.bind_person("dave", "Dave", "本机命令行")                          # 迁成不关联的照样能补绑定
        self.assertEqual(U.person_of("dave"), ("Dave", None))

    def test_unbound_account_not_guessed_by_name(self):
        """迁完之后没有绑定的账号（手改过账号库的）不再按同名猜：与组内人员同名也不关联。"""
        from labmon import fleetboot as FB
        self.admin()
        FB.set_person("Amy", create=True, roster_only=True)
        self.legacy("amy")
        self.assertEqual(U.person_of("amy"), (None, None))
        self.assertEqual(U.person_of("boss"), ("boss", None))
        self.assertEqual(U.person_of("nobody"), (None, None))
        self.assertIn("Amy", U.free_people())

    def test_bound_conflict_reported_and_rebindable(self):
        from labmon import fleetboot as FB
        self.admin()
        FB.set_person("Pat", create=True, roster_only=True)
        with U._edit() as d:                                               # 手改出两个账号绑同一人
            d["users"]["x1"] = {"role": "user", "fleet_person": "Pat"}
            d["users"]["x2"] = {"role": "user", "fleet_person": "pat"}
        self.assertIsNone(U.person_of("x1")[0])
        self.assertIn("对应多个账号", U.person_of("x2")[1])
        FB.set_person("Kim", create=True, roster_only=True)
        U.bind_person("x2", "Kim", "本机命令行")
        self.assertEqual((U.person_of("x1"), U.person_of("x2")), (("Pat", None), ("Kim", None)))
        with self.assertRaises(U.ConfigError):
            U.bind_person("x2", "Pat", "本机命令行")                       # 已关联别人的不能改绑

    def test_owner_of_one_rule(self):
        """项目主人只经 owner_of 判（#19）：大小写与账号不同的认作那个账号，账号已删的归管理员；owns、access、need_room、listing 同一结论。"""
        from labmon import projects as PJ
        self.admin()
        fixtures.add_account("amy", "user", "boss", t=T0)
        PJ.put_config("p1", 'id = "p1"\n', owner="AMY")
        PJ.put_config("p2", 'id = "p2"\n', owner="ghost")
        PJ.put_config("p3", 'id = "p3"\n')
        self.assertEqual([U.owner_of(p) for p in ("p1", "p2", "p3", "bad/id")], ["amy", None, None, None])
        amy = U.Ident("amy", "user", frozenset({"read", "project"}), "token", "k")
        self.assertEqual([U.owns(amy, p) for p in ("p1", "p2", "p3")], [True, False, False])
        self.assertEqual(U.access(amy, {}).projects, {"p1"})
        self.assertEqual({u["name"]: u["projects"] for u in U.listing(t=T0)["users"]}, {"boss": [], "amy": ["p1"]})
        with mock.patch.object(U, "USER_PROJECTS", 1), self.assertRaises(U.Denied) as e:
            U.need_room(amy, "p4")
        self.assertIn("1 个", e.exception.msg)

    def test_two_client_versions_on_one_token_do_not_write_every_request(self):
        """读请求不每次写账号库（#19）：同一令牌被两个版本的客户端交替用，版本变化至多每 CLIENT_TOUCH_S 记一次。"""
        from labmon.config import CLIENT_HEADER
        from labmon.state import file_sig
        self.admin()
        tok, _ = U.token_add("boss", "t", ["read"], t=T0)
        a, b = "a" * 40, "b" * 40
        U.ident({**hdr(token=tok), CLIENT_HEADER: a}, t=T0)
        sig = file_sig(U.path())
        for i, v in enumerate((b, a, b, a, b)):
            U.ident({**hdr(token=tok), CLIENT_HEADER: v}, t=T0 + 10 + i)
        self.assertEqual(file_sig(U.path()), sig)
        U.ident({**hdr(token=tok), CLIENT_HEADER: b}, t=T0 + U.CLIENT_TOUCH_S + 1)
        self.assertEqual(next(iter(U._read()["tokens"].values()))["client_commit"], b)


class ViewTest(UsersBase):
    def test_user_view_strips_fleet(self):
        self.admin()
        fixtures.add_account("amy", "user", "boss", t=T0)
        amy = U.Ident("amy", "user", frozenset({"read"}), "session", "k")
        boss = U.Ident("boss", "admin", U.ROLE_SCOPES["admin"], "session", "k")
        snap = {"fleet": {"servers": [1]}, "notices": ["x"], "wake": [{"key": "a"}], "hosts": [{"id": "h"}], "hostcheck": {"t": T0},
                "event_cats": [["link", "连接"], ["op", "平台操作"], ["queue", "队列"]],
                "disk": {"df": {"free": 1}, "owners": [{"name": "zz"}], "names": ["zz"], "owners_set": {}, "colors": {"zz": "#000"},
                         "alerts": [{"key": "low"}, {"key": "burst:zz"}, {"key": "over:zz"}]}}
        va = U.view(boss, snap)
        self.assertEqual(va["fleet"], snap["fleet"])
        self.assertEqual(va["notices"], snap["notices"])
        self.assertEqual(va["wake"], snap["wake"])
        self.assertEqual(va["hostcheck"], snap["hostcheck"])
        self.assertNotIn("access", va)
        acc = U.Access({"p"}, {"h"}, {"h"})
        v = U.view(amy, snap, acc)
        self.assertEqual((v["fleet"], v["notices"], v["wake"], v["hosts"]), (None, [], [], [{"id": "h"}]))
        self.assertIsNone(v["hostcheck"])                                  # 看板服务所在机的体检（#166）也只给管理员
        self.assertEqual(v["disk"], {"df": {"free": 1}, "person": "amy", "owners": [], "alerts": [{"key": "low"}]})
        self.assertIsNone(v["pool"])
        self.assertEqual([c[0] for c in v["event_cats"]], ["link", "queue"])
        see = U.visible(amy, acc)
        see_boss = U.visible(boss)
        self.assertIsNotNone(see_boss)
        rows = [{"kind": "host_down", "host": "h"}, {"kind": "fleet_down"}, {"kind": "fleet_renew"}, {"kind": "guard_start"}, {"kind": "borrow"},
                {"kind": "disk"}, {"kind": "account"}, {"kind": "hostcheck"}, {"kind": "config", "who": "zz"}, {"kind": "config"}, {"kind": "config", "host": "h"}, {"kind": "done", "project": "p"}]
        self.assertEqual([r["kind"] for r in rows if see(r)], ["host_down", "config", "done"])
        # 管理员保留全部运维/系统记录，仅过滤非本人项目记录（p 未登记给 boss）
        self.assertEqual([r["kind"] for r in rows if see_boss(r)],
                         ["host_down", "fleet_down", "fleet_renew", "guard_start", "borrow", "disk", "account", "hostcheck", "config", "config", "config"])

    def test_user_view_drops_old_pool_observed(self):
        # #12 删了算力池，但部署前写的 snapshot.json 里还有 pool_observed（各项目的节点观测与尝试回执）；
        # 备用机不重新采集、照读旧快照，普通用户的视图不能把它带出去
        amy = U.Ident("amy", "user", frozenset({"read"}), "session", "k")
        snap = {"hosts": [{"id": "h"}], "pool_observed": {"hosts": {"x": {"tail": "别人的日志"}}}}
        v = U.view(amy, snap, U.Access({"p"}, {"h"}, {"h"}))
        self.assertNotIn("pool_observed", v)

    def test_user_view_is_allowlist(self):
        # #17：普通用户的快照只取列出的字段，新加的字段默认不给；colors 只留自己的项目，server 不给主是谁，disk 不给正在扫的路径、别人的目录
        amy = U.Ident("amy", "user", frozenset({"read"}), "session", "k")
        snap = {"generated": T0, "lan": {"ok": True}, "event_kinds": {"done": "跑完"}, "sched": {"rows": []}, "future_secret": {"x": 1},
                "pool_observed": {"x": 1}, "host_notices": {"h": ["掉线"]}, "cached": True,
                "hosts": [{"id": "h", "status": {"running": [{"project": "q", "cmd": "python train.py"}]}}, {"id": "z"}],
                "projects": [{"id": "p"}, {"id": "q"}], "archived": [{"id": "p"}, {"id": "q"}],
                "colors": {"p": "#111", "q": "#222", "某人": "#333"},
                "server": {"role": "standby", "id": "srv-main", "holder": "srv-other", "renew": T0, "until": T0, "bad": None, "home": "/h", "say": "主是 srv-other"},
                "disk": {"root": "/data", "df": {"free": 1}, "eta": 3, "hist": [[T0, 1]], "warn_gb": 9, "at": T0, "units": 4, "pending": 1, "yield": None,
                         "scanner": "z", "now": "/data/别人/私有目录", "colors": {"某人": "#000"}, "unscanned": 5, "new_field": 1,
                         "ours": {"base": "/data/mine", "dirs": [{"u": "/data/mine/a", "name": "a", "b": 1, "p": "p"}, {"u": "/data/mine/b", "name": "b", "b": 2, "p": "q"},
                                                                 {"u": "/data/mine/c", "name": "c", "b": 3, "p": None}],
                                  "projects": {"p": {"b": 1, "jobs": []}, "q": {"b": 2, "jobs": [{"name": "别人的任务"}]}}},
                         "alerts": [{"key": "low"}, {"key": "soon"}, {"key": "burst:zz"}, {"key": "x"}]}}
        v = U.view(amy, snap, U.Access({"p"}, {"h"}, {"h"}))
        self.assertEqual(set(v), {"generated", "lan", "event_kinds", "event_cats", "sched", "hosts", "projects", "archived", "regs", "occ",
                                  "colors", "server", "disk", "fleet", "pool", "notices", "wake", "hostcheck", "access",
                                  "ephemeral_ended"})
        self.assertEqual(len(v["hosts"]), 1)
        self.assertEqual(v["hosts"][0]["id"], "h")
        self.assertEqual(v["hosts"][0]["status"]["running"], [{
            "other": True, "kind": "queue", "project": None, "name": None,
            "gpus": [], "gpu_n": 0, "t0": None, "hold": False, "excl": None, "use": {}, "acct": None, "vrel": None,
        }])
        self.assertNotIn("python train.py", json.dumps(v["hosts"], ensure_ascii=False))
        self.assertEqual(v["colors"], {"p": "#111"})
        self.assertEqual(v["server"], {"role": "standby", "say": U.STANDBY_SAY})
        self.assertEqual(set(v["disk"]), {"root", "df", "eta", "hist", "warn_gb", "at", "units", "pending", "yield", "owners", "ours", "alerts"})
        self.assertEqual(v["disk"]["owners"], [])
        self.assertEqual(v["disk"]["ours"], {"dirs": [snap["disk"]["ours"]["dirs"][0]], "projects": {"p": {"b": 1, "jobs": []}}})   # 按项目的汇总只留自己的（#53）
        self.assertEqual(v["disk"]["alerts"], [{"key": "low"}, {"key": "soon"}])
        self.assertIsNone(v["pool"])
        snap["disk"]["scanner"] = "h"
        self.assertEqual(U.view(amy, snap, U.Access({"p"}, {"h"}, {"h"}))["disk"]["scanner"], "h")   # 扫盘的主机他看得见时才给
        snap["server"] = None
        self.assertIsNone(U.view(amy, snap, U.Access({"p"}, {"h"}, {"h"}))["server"])
        snap["server"] = {"role": "primary", "id": "srv-main", "say": ""}
        self.assertEqual(U.view(amy, snap, U.Access({"p"}, {"h"}, {"h"}))["server"], {"role": "primary", "say": ""})

    def test_user_view_member_disk_self_fleet_and_pool(self):
        """#211：普通用户只看到本人共享盘、自己持有的服务器（借出保留借用人名并脱敏对方进程）和所属算力池聚合概况（非成员为 None）。"""
        from labmon import fleetboot as FB, pool as PO
        self.admin()
        FB.set_person("OWNER", create=True, roster_only=True)
        fixtures.add_account("amy", "user", "boss", t=T0, person="OWNER")
        amy = U.Ident("amy", "user", frozenset({"read", "project"}), "session", "k")
        snap = {
            "generated": T0,
            "hosts": [
                {"id": "srv-mine", "worker_up": True, "status": {
                    "info": {"gpus": [{"i": 0, "util": 80, "used": 20000, "total": 46068}]},
                    "running": [
                        {"project": "p1", "name": "my_job", "root": "/data/owner/p1", "queue": "jobs/a.txt", "hold": False, "gpus": ["g0"]},
                        {"project": "p2", "name": "secret_other_job", "root": "/data/other/p2", "queue": "jobs/b.txt", "hold": False, "gpus": ["g0"]},
                    ],
                }},
                {"id": "srv-pool", "borrow": {"pool": True}, "worker_up": True, "status": {
                    "info": {"gpus": [{"i": 0, "util": 90, "used": 30000, "total": 46068}, {"i": 1, "util": 0, "used": 0, "total": 46068}]},
                    "running": [{"project": "p2", "name": "other_pool_job", "hold": False, "gpus": ["g0"]}],
                }},
            ],
            "disk": {
                "root": "/data/share", "df": {"total": 1000, "used": 700, "free": 300}, "eta": 10.5, "eta7": 12.0,
                "warn_gb": 30, "soon_days": 3, "burst_gb": 30, "at": T0, "units": 10, "pending": 0,
                "names": ["OWNER", "OTHER"], "owners_set": {"x": "OTHER"}, "now": "/data/share/other/secret",
                "colors": {"OWNER": "#1D9E75", "OTHER": "#D85A30"},
                "owners": [
                    {"name": "OWNER", "public": False, "b": 100, "units": [{"u": "owner/a", "b": 100}]},
                    {"name": "OTHER", "public": False, "b": 200, "units": [{"u": "other/secret", "b": 200}]},
                    {"name": "公共", "public": True, "b": 50, "units": [{"u": "envs", "b": 50}]},
                ],
                "alerts": [
                    {"key": "low", "msg": "总盘剩余不足"},
                    {"key": "burst:OWNER", "msg": "OWNER 涨得快"},
                    {"key": "over:owner", "msg": "owner 超提醒线"},
                    {"key": "burst:OTHER", "msg": "OTHER 涨得快"},
                    {"key": "over:OTHER", "msg": "OTHER 超提醒线"},
                ],
            },
            "fleet": {
                "ops": {"boot": {"srv-b": {"image": "secret-img"}}, "people": {"OTHER": {}}},
                "holders": [{"holder": "OWNER"}, {"holder": "OTHER"}],
                "quota": {"private": 1, "public": 2},
                "interval": 600, "share": {"vram": 0.3}, "names": {"job": "实验"},
                "servers": [
                    {
                        "id": "srv-b", "holder": "OWNER", "job": "OWNER", "label": "OWNER", "pool": "pool-public", "public": True,
                        "state": "job", "last": T0 - 60, "lease_end": T0 + 86400, "lease_cut": T0 + 80000,
                        "reserve": {"vram": 2.0}, "using": "VS Code 远程连着",
                        "borrow": {"since": T0 - 3600, "until": T0 + 3600, "by": "ME", "for": ["secret-proj"], "away": T0 + 3600, "returned": None},
                        "lend": {"on": True, "open": True, "lent": False, "say": "入池，全天"},
                        "strip": [["job", 0.0, ["ME"]], ["keepalive", 0.8]],
                        "sample": {
                            "state": "job", "util": 80,
                            "work": [
                                {"kind": "keepalive", "label": "keep_alive.py", "mb": 700, "n": 1, "etime": 100},
                                {"kind": "job", "label": "python secret_train.py", "mb": 20000, "n": 2, "etime": 500,
                                 "cwd": "/data/share/other/secret_repo", "chain": ["bash secret.sh"], "args": "--token xyz", "owner": "ME", "pid": 999},
                                {"kind": "job", "label": "owner_tool.py", "mb": 1000, "n": 1, "etime": 50, "owner": "OWNER", "cwd": "/data/share/owner/work"},
                            ],
                        },
                    },
                    {"id": "srv-other", "holder": "OTHER", "state": "job", "lend": {"on": True, "open": True, "lent": True, "say": "算力池借着"}},
                ],
                "mine": [
                    {
                        "id": "srv-mine", "holder": "OWNER", "mine": True, "state": "job",
                        "lend": {"on": True, "open": True, "mine": True, "placed": 1, "say": "入池，全天；跑着池里 1 条清单"},
                        "work": [
                            {"kind": "job", "label": "my_job", "mb": 10000},
                            {"kind": "job", "label": "secret_other_job", "mb": 12000},
                        ],
                        "sample": {"work": [
                            {"kind": "job", "label": "my_job", "mb": 10000, "n": 1, "etime": 100, "cwd": "/data/owner/p1"},
                            {"kind": "job", "label": "secret_other_job", "mb": 12000, "n": 1, "etime": 200, "cwd": "/data/other/p2"},
                        ]},
                    },
                    {"id": "srv-other-mine", "holder": "OTHER", "mine": True, "state": "job"},
                ],
                "unknown": [
                    {"id": "srv-b", "holder": "OWNER", "kind": "unknown", "label": "proc", "mb": 500, "n": 1, "cwd": "/secret/path", "chain": ["secret"]},
                    {"id": "srv-other", "holder": "OTHER", "kind": "unknown", "label": "other_proc", "mb": 500, "n": 1},
                ],
            },
            "regs": [
                {"host": "pool", "state": "pool", "queues": [{"root": "/data/owner/p1", "jobs": "jobs/a.txt", "project": "p1"}]},
                {"host": "srv-mine", "state": "active", "queues": [
                    {"root": "/data/owner/p1", "jobs": "jobs/a.txt", "project": "p1"},
                    {"root": "/data/other/p2", "jobs": "jobs/b.txt", "project": "p2", "pool": True},
                ]},
            ],
            "pool": {"pools": []},
        }
        acc = U.Access({"p1"}, {"srv-mine"}, {"srv-mine"})
        v0 = U.view(amy, snap, acc)
        self.assertIsNone(v0["pool"])                                        # PR 1 清理旧借用池后安全降级为 None
        # 共享盘：仅总盘 + 本人 OWNER，屏蔽他人与公共、names/owners_set/now
        self.assertEqual([o["name"] for o in v0["disk"]["owners"]], ["OWNER"])
        self.assertEqual(v0["disk"]["colors"], {"OWNER": "#1D9E75"})
        self.assertEqual([a["key"] for a in v0["disk"]["alerts"]], ["low", "burst:OWNER", "over:owner"])
        for forbidden in ("names", "owners_set", "now"):
            self.assertNotIn(forbidden, v0["disk"])
        # 本人服务器：仅 OWNER 持有的 srv-b 与 srv-mine，屏蔽 ops/holders/quota/他人服务器与旧 lend
        fl = v0["fleet"]
        self.assertEqual((fl["scope"], fl["ops"], fl["holders"], fl["quota"]), ("self", None, [], None))
        self.assertEqual([s["id"] for s in fl["servers"]], ["srv-b"])
        self.assertEqual([s["id"] for s in fl["mine"]], ["srv-mine"])
        sb = fl["servers"][0]
        self.assertEqual(sb["borrow"], {"since": T0 - 3600, "until": T0 + 3600, "by": "ME", "returned": None})
        for forbidden in ("reserve", "using", "lease_cut", "lend"):
            self.assertNotIn(forbidden, sb)
        self.assertEqual([w["label"] for w in sb["sample"]["work"]], ["keep_alive.py", "借用方任务", "owner_tool.py"])
        self.assertNotIn("secret_train.py", json.dumps(sb, ensure_ascii=False))
        self.assertNotIn("secret_repo", json.dumps(sb, ensure_ascii=False))
        self.assertEqual(fl["unknown"], [{"id": "srv-b", "holder": "OWNER", "kind": "unknown", "label": "proc", "mb": 500, "n": 1}])
        # 自用主机跑他人任务：脱敏他人项目名与 cwd
        sm = fl["mine"][0]
        self.assertEqual([w["label"] for w in sm["work"]], ["my_job", "他人任务"])
        self.assertEqual([w["label"] for w in sm["sample"]["work"]], ["my_job", "他人任务"])
        self.assertNotIn("secret_other_job", json.dumps(sm, ensure_ascii=False))
        self.assertNotIn("lend", sm)

    def test_user_view_isolates_sched_and_host_share(self):
        """#441/#442：普通用户的 sched.projects 仅保留本人项目，附纯匿名活跃人数 people_n；可见主机 status.share 仅留本人项目 + 匿名分母 use_total。"""
        amy = U.Ident("amy", "user", frozenset({"read", "project"}), "session", "k")
        carol = U.Ident("carol", "user", frozenset({"read"}), "session", "k")
        boss = U.Ident("boss", "admin", U.ROLE_SCOPES["admin"], "session", "k")
        snap = {
            "generated": T0,
            "hosts": [{
                "id": "srv-a",
                "status": {
                    "running": [{"project": "p1", "name": "j1"}],
                    "share": {"use": {"p1": 6.0, "secret-other": 14.0}, "weight": {"p1": 1, "secret-other": 3},
                              "run": [["p1", 1.0], ["secret-other", 2.0]], "wait_cap_min": 30, "half_life_h": 24},
                },
            }],
            "sched": {
                "cap_min": 30.0, "hl_h": 24.0, "use_sum": 20.0,
                "projects": [
                    {"id": "p1", "person": "AMY", "pk": "pk-amy", "puse": 6.0, "w": 1, "use": 6.0,
                     "cards": 1.0, "queued": 1, "waiting": 0, "wait_avg": 5.0, "wait_n": 1, "focus": None, "paused": None},
                    {"id": "secret-other", "person": "BOB", "pk": "pk-bob", "puse": 14.0, "w": 3, "use": 14.0,
                     "cards": 2.0, "queued": 3, "waiting": 1, "wait_avg": 12.0, "wait_n": 2,
                     "focus": {"until": None, "hosts": None}, "paused": {"until": None, "hosts": None, "by": "boss"}},
                    {"id": "idle-third", "person": "DAVE", "pk": "pk-dave", "puse": 0.0, "w": 1, "use": 0.0,
                     "cards": 0, "queued": 0, "waiting": 0, "wait_avg": None, "wait_n": 0, "focus": None, "paused": None},
                    {"id": "unlisted-proj", "person": None, "pk": None, "puse": 0.0, "w": 1, "use": 0.0,
                     "cards": 0, "queued": 0, "waiting": 1, "wait_avg": None, "wait_n": 0, "focus": None, "paused": None},
                ],
            },
        }
        # #550：管理员在公平份额表与公共主机 status.share 中看到各人各项目细节，同时保留 people_n=3
        va = U.view(boss, snap)
        self.assertEqual([p["id"] for p in va["sched"]["projects"]], ["p1", "secret-other", "idle-third", "unlisted-proj"])
        self.assertEqual(va["sched"]["people_n"], 3)
        self.assertIn("secret-other", va["hosts"][0]["status"]["share"]["use"])
        self.assertIn("proj_meta", va)
        self.assertEqual(va["proj_meta"]["secret-other"]["person"], "BOB")

        # 有项目的普通用户：仅留本人项目，绝不含他人项目 ID/状态；people_n = 3（pk-amy, pk-bob, None；idle-third 不活跃不计入）
        vu = U.view(amy, snap, U.Access({"p1"}, {"srv-a"}, {"srv-a"}))
        self.assertEqual([p["id"] for p in vu["sched"]["projects"]], ["p1"])
        self.assertEqual(vu["sched"]["people_n"], 3)
        self.assertEqual(vu["sched"]["use_sum"], 20.0)
        sched_json = json.dumps(vu["sched"], ensure_ascii=False)
        for leaked in ("secret-other", "idle-third", "unlisted-proj", "BOB", "pk-bob", "DAVE"):
            self.assertNotIn(leaked, sched_json)
        # 可见主机的 status.share 仅留本人项目与匿名汇总分母，绝不泄露全集群他人项目名
        self.assertEqual(vu["hosts"][0]["status"]["share"], {
            "wait_cap_min": 30, "half_life_h": 24,
            "weight": {"p1": 1}, "use": {"p1": 6.0}, "use_total": 20.0, "run": [["p1", 1.0]],
        })
        self.assertNotIn("secret-other", json.dumps(vu["hosts"], ensure_ascii=False))

        # 名下无任何项目的普通用户：projects 为空，people_n 仍为纯匿名数字 3，绝不泄露任何他人项目
        ve = U.view(carol, snap, U.Access(set(), set(), set()))
        self.assertEqual(ve["sched"]["projects"], [])
        self.assertEqual(ve["sched"]["people_n"], 3)
        self.assertNotIn("secret-other", json.dumps(ve, ensure_ascii=False))

    def test_user_view_weighted_sched_and_pool_shares_readonly(self):
        """#455：普通用户调度卡带匿名总权重分母 people_w 且不泄露他人；本池成员只读可见本池权重分布 shares/member_weights，非成员不可见。"""
        from labmon import config as CF
        amy = U.Ident("amy", "user", frozenset({"read", "project"}), "session", "k")
        carol = U.Ident("carol", "user", frozenset({"read"}), "session", "k")
        boss = U.Ident("boss", "admin", U.ROLE_SCOPES["admin"], "session", "k")
        snap = {
            "generated": T0,
            "hosts": [{
                "id": "srv-a",
                "status": {
                    "running": [{"project": "p1", "name": "j1"}],
                    "share": {"use": {"p1": 6.0, "secret-other": 14.0}, "weight": {"p1": 1, "secret-other": 3},
                              "person_weight": {"pk-amy": 2.0, "pk-bob": 1.0},
                              "run": [["p1", 1.0], ["secret-other", 2.0]], "wait_cap_min": 30, "half_life_h": 24},
                },
            }],
            "sched": {
                "cap_min": 30.0, "hl_h": 24.0, "use_sum": 20.0,
                "projects": [
                    {"id": "p1", "person": "AMY", "pk": "pk-amy", "puse": 6.0, "pw": 2, "w": 1, "use": 6.0,
                     "cards": 1.0, "queued": 0, "waiting": 0, "wait_avg": None, "wait_n": 0, "focus": None, "paused": None},
                    {"id": "secret-other", "person": "BOB", "pk": "pk-bob", "puse": 14.0, "pw": 1, "w": 1, "use": 14.0,
                     "cards": 1.0, "queued": 0, "waiting": 0, "wait_avg": None, "wait_n": 0, "focus": None, "paused": None},
                ],
            },
            "pool": {
                "pools": [{
                    "id": "a100", "host_id": "pool:a100", "label": "A100 池", "exclusive": True,
                    "members": ["amy", "bob"],
                    "member_weights": {"amy": 2},
                    "shares": [
                        {"user": "amy", "name": "AMY", "weight": 2, "pct": 66.7, "admin": False},
                        {"user": "bob", "name": "BOB", "weight": 1, "pct": 33.3, "admin": False},
                    ],
                    "hosts": [{"id": "srv-a", "online": True, "gpus": 4, "free_gpus": 2}],
                    "online": 1, "total": 1, "gpus": 4, "free_gpus": 2, "running": 2, "queued": 0,
                    "queue": {"lists": 2, "claims": {"srv-a": 2}, "backlog": 1},
                }],
            },
        }
        pm = {"a100": {"id": "a100", "host_id": "pool:a100", "label": "A100 池", "hosts": ["srv-a"], "active_hosts": ["srv-a"],
                       "members": ["amy", "bob"], "member_weights": {"amy": 2}, "exclusive": True, "worker_home": "/data/labmon"}}
        with mock.patch.object(CF, "pools", return_value=pm):
            va = U.view(boss, snap)
            vu = U.view(amy, snap, U.Access({"p1"}, {"srv-a"}, {"srv-a"}))
            vc = U.view(carol, snap, U.Access(set(), set(), set()))
        # 1. #550：管理员保留完整池管理（members/member_weights/shares/共享队列统计），并在 sched 中看到各人项目
        self.assertEqual(va["pool"]["pools"][0]["member_weights"], {"amy": 2})
        self.assertEqual(va["pool"]["pools"][0]["members"], ["amy", "bob"])
        self.assertEqual(va["pool"]["pools"][0]["queue"]["lists"], 2)
        self.assertEqual(va["sched"]["people_w"], 3.0)
        self.assertEqual([p["id"] for p in va["sched"]["projects"]], ["p1", "secret-other"])
        self.assertIn("proj_meta", va)
        self.assertNotIn("proj_meta", vu)
        self.assertNotIn("proj_meta", vc)
        # 2. 本池普通成员 amy：调度卡带纯匿名 people_w=3.0、绝不含他人项目；主机 status.share 剥离 person_weight；
        #    本池 pool 只读保留 shares、member_weights 与共享队列统计（只有数），剥离原始 members
        self.assertEqual([p["id"] for p in vu["sched"]["projects"]], ["p1"])
        self.assertEqual((vu["sched"]["people_n"], vu["sched"]["people_w"]), (2, 3.0))
        self.assertNotIn("secret-other", json.dumps(vu["sched"], ensure_ascii=False))
        self.assertNotIn("person_weight", vu["hosts"][0]["status"]["share"])
        self.assertNotIn("members", vu["pool"]["pools"][0])
        self.assertEqual(vu["pool"]["pools"][0]["member_weights"], {"amy": 2})
        self.assertEqual([s["user"] for s in vu["pool"]["pools"][0]["shares"]], ["amy", "bob"])
        self.assertEqual(vu["pool"]["pools"][0]["queue"], {"lists": 2, "claims": {"srv-a": 2}, "backlog": 1})
        self.assertNotIn("secret-other", json.dumps(vu["pool"], ensure_ascii=False))
        # 3. 非池成员 carol：pool 严格为 None，彻底不可见池权重与成员
        self.assertIsNone(vc["pool"])
        self.assertEqual(vc["sched"]["people_w"], 3.0)
        self.assertNotIn("a100", json.dumps(vc, ensure_ascii=False))

    def test_clean_sched_contended_people_anonymized_and_solo_excluded(self):
        """#832：_clean_sched 下发纯匿名竞争期活跃人数 cpeople_n 与总权重 cpeople_w，排除纯独用人员且不泄露他人身份。"""
        amy = U.Ident("amy", "user", frozenset({"read", "write"}), "session", "s1")
        boss = U.Ident("boss", "admin", frozenset({"read", "write", "admin"}), "session", "s0")
        sc = {
            "cap_min": 30.0, "hl_h": 24.0, "use_sum": 154.0, "cuse_sum": 4.0, "contended": False, "pool_only": True,
            "projects": [
                {"id": "p-amy", "person": "AMY", "pk": "pk-amy", "puse": 2.0, "pw": 2, "w": 1, "use": 102.0, "cards": 0, "queued": 0, "waiting": 0},
                {"id": "p-bob", "person": "BOB", "pk": "pk-bob", "puse": 2.0, "pw": 1, "w": 1, "use": 2.0, "cards": 0, "queued": 0, "waiting": 0},
                {"id": "p-solo", "person": "CAROL", "pk": "pk-carol", "puse": 0.0, "pw": 3, "w": 1, "use": 50.0, "cards": 0, "queued": 0, "waiting": 0},
                {"id": "p-dave", "person": "DAVE", "pk": "pk-dave", "puse": 0.0, "pw": 1.5, "w": 1, "use": 0.0, "cards": 0, "queued": 1, "waiting": 1},
            ],
        }
        snap = {"generated": 1000.0, "hosts": [], "projects": [], "sched": sc}
        # 1. 非竞争态（contended=False）：仅 AMY/BOB 有竞争期用量（puse > 0.005），CAROL(独用) 与 DAVE(puse=0) 不计入 cpeople
        vu = U.view(amy, snap, U.Access({"p-amy"}, set(), set()))
        va = U.view(boss, snap)
        self.assertEqual((vu["sched"]["people_n"], vu["sched"]["people_w"]), (4, 7.5))
        self.assertEqual((vu["sched"]["cpeople_n"], vu["sched"]["cpeople_w"]), (2, 3.0))
        self.assertEqual((va["sched"]["cpeople_n"], va["sched"]["cpeople_w"]), (2, 3.0))
        self.assertEqual([p["id"] for p in vu["sched"]["projects"]], ["p-amy"])
        dumped = json.dumps(vu["sched"], ensure_ascii=False)
        for secret in ("p-bob", "p-solo", "p-dave", "BOB", "CAROL", "DAVE"):
            self.assertNotIn(secret, dumped)
        # 2. 竞争态（contended=True）：正在排队的 DAVE 同步计入竞争期分母（2 + 1 + 1.5 = 4.5），仅曾独用未在跑/排队的 CAROL 仍不计入
        sc_cont = {**sc, "contended": True}
        vu_cont = U.view(amy, {**snap, "sched": sc_cont}, U.Access({"p-amy"}, set(), set()))
        self.assertEqual((vu_cont["sched"]["cpeople_n"], vu_cont["sched"]["cpeople_w"]), (3, 4.5))
        # 3. 无人有竞争期用量且非竞争态：cpeople_n = 0, cpeople_w = 0.0
        sc_zero = {
            "cap_min": 30.0, "hl_h": 24.0, "use_sum": 50.0, "cuse_sum": 0.0, "contended": False, "pool_only": True,
            "projects": [{"id": "p-amy", "person": "AMY", "pk": "pk-amy", "puse": 0.0, "pw": 2, "w": 1, "use": 50.0, "cards": 1, "queued": 0, "waiting": 0}],
        }
        vu_zero = U.view(amy, {**snap, "sched": sc_zero}, U.Access({"p-amy"}, set(), set()))
        self.assertEqual((vu_zero["sched"]["cpeople_n"], vu_zero["sched"]["cpeople_w"]), (0, 0.0))

    def test_user_view_clean_host_full_isolation(self):
        """#442：普通用户共享主机快照经唯一 _clean_host 彻底隔离他人项目/任务/命令/路径/日志/份额/存储/进程明细。"""
        from labmon.worker.pure import other_load
        from labmon.worker.queue import qslug
        amy = U.Ident("amy", "user", frozenset({"read", "project"}), "session", "k")
        boss = U.Ident("boss", "admin", U.ROLE_SCOPES["admin"], "session", "k")
        own_qkey = qslug("/data/amy/my-proj", "jobs/a.txt")
        oth_qkey = qslug("/data/bob/secret-proj", "jobs/b.txt")
        snap = {
            "generated": T0,
            "hosts": [{
                "id": "shared-1",
                "label": "共享机 1",
                "worker_up": True,
                "log": ["[10:00] launch secret-proj secret_train_job python secret_train.py --lr 1e-4"],
                "done": [
                    {"project": "my-proj", "name": "my_done", "t1": T0 - 10, "min": 5, "rc": "0",
                     "with_gpu": ["GPU 保活", "secret_train_job", "my_run"], "with_host": ["secret_other_done"]},
                    {"project": "secret-proj", "name": "secret_done_job", "t1": T0 - 5, "min": 8, "rc": "0",
                     "cmd": "python secret_done.py", "root": "/data/bob/secret-proj"},
                ],
                "work_disk": {
                    "root": "/work", "total": 1000, "free": 400, "used": 600, "work_b": 500,
                    "warn_gb": 50, "stop_gb": 10, "quota_gb": 800, "low": False, "quota_warn": False,
                    "projects": {
                        "my-proj": {"b": 100, "dir": "projects/my-proj"},
                        "secret-proj": {"b": 300, "dir": "projects/secret-proj"},
                    },
                    "dirs": [
                        {"u": "projects/my-proj", "name": "my-proj", "p": "my-proj", "b": 100},
                        {"u": "projects/secret-proj", "name": "secret-proj", "p": "secret-proj", "b": 300},
                        {"u": "datasets", "name": "datasets", "p": None, "b": 50},
                        {"u": "secret_unreg_dir", "name": "secret_unreg_dir", "p": None, "b": 50},
                    ],
                    "reclaimable": [
                        {"u": "projects/my-proj", "project": "my-proj", "b": 100},
                        {"u": "projects/secret-proj", "project": "secret-proj", "b": 300},
                    ],
                },
                "borrow": {
                    "holder": "OWNER", "since": T0 - 3600, "until": T0 + 3600, "by": "boss",
                    "for": ["my-proj", "secret-proj"], "away": T0 + 3600,
                    "back": ["PID 9999 (python secret_user_proc.py)"],
                    "late": [
                        {"project": "my-proj", "root": "/data/amy/my-proj", "queue": "jobs/a.txt", "n": 1, "why": "来不及"},
                        {"project": "secret-proj", "root": "/data/bob/secret-proj", "queue": "jobs/b.txt", "n": 2, "why": "来不及"},
                    ],
                },
                "lw": {
                    "total": 100.0, "used": 10.0, "own": 2.0, "user": 8.0, "shm": 0.0, "ok": True, "risk": True,
                    "scan": {"b": 8.0, "since": T0 - 3600, "t": T0 - 60,
                             "top": [["/tmp/bob_secret_cache", 6.0, T0 - 120]], "more": [1, 2.0]},
                },
                "status": {
                    "t": T0,
                    "info": {"gpus": [{"i": 0, "uuid": "G0", "used": 20000, "total": 46068},
                                      {"i": 1, "uuid": "G1", "used": 15000, "total": 46068}]},
                    "running": [
                        {"project": "my-proj", "name": "my_run", "pid": 1001, "gpus": ["G0"], "t0": T0 - 100,
                         "root": "/data/amy/my-proj", "queue": "jobs/a.txt", "cmd": "python my_train.py",
                         "log": "logs/my_run.log", "tail": ["step 10"], "link": "my-proj",
                         "use": {"vram": 8000, "ram": 4.0, "cores": 2.0, "with_gpu": ["secret_train_job", "GPU 保活"],
                                 "with_host": ["secret_train_job"]},
                         "acct": {"ram": 6.0, "vram": 10000, "cpu": 4.0}},
                        {"project": "secret-proj", "name": "secret_train_job", "pid": 2002, "gpus": ["G0", "G1"], "t0": T0 - 200,
                         "root": "/data/bob/secret-proj", "queue": "jobs/b.txt", "cmd": "python secret_train.py --key xyz",
                         "log": "logs/secret.log", "tail": ["secret_loss=0.1"], "link": "secret-proj",
                         "tag": "secret-tag", "stop": "term", "excl": "gpu", "est_min": 60,
                         "use": {"vram": 16000, "vram_peak": 18000, "ram": 12.0, "ram_peak": 14.0, "cores": 4.0,
                                 "with_gpu": ["my_run"], "with_host": ["my_run"]},
                         "acct": {"ram": 16.0, "vram": 20000, "cpu": 4.0}},
                        {"project": "secret-proj", "name": "hold_secret", "pid": 2003, "gpus": [], "t0": T0 - 50,
                         "cmd": "sleep 3600", "root": "/data/bob/secret-proj"},
                    ],
                    "external": [
                        {"project": "secret-proj", "name": "secret_ext_job", "pid": 2004, "gpus": ["G1"], "t0": T0 - 80,
                         "root": "/data/bob/secret-proj", "queue": "old.txt", "cmd": "bash secret_ext.sh",
                         "log": "secret_ext.log", "tail": ["ext secret"], "link": "secret-proj",
                         "use": {"vram": 4000, "ram": 2.0, "cores": 1.0}},
                    ],
                    "waiting": [
                        {"project": "my-proj", "name": "my_wait", "root": "/data/amy/my-proj", "queue": "jobs/a.txt",
                         "why": "显存不够", "since": T0 - 60,
                         "pos": {"n": 2, "ratio": 1.2, "barrier": False, "behind": ["secret-proj", "secret_wait_job"]}},
                        {"project": "secret-proj", "name": "secret_wait_job", "root": "/data/bob/secret-proj", "queue": "jobs/b.txt",
                         "why": "等 secret-proj/prev_secret", "since": T0 - 300,
                         "pos": {"n": 1, "ratio": 0.5, "barrier": True}},
                    ],
                    "queues": [
                        {"project": "my-proj", "root": "/data/amy/my-proj", "jobs": "jobs/a.txt", "empty": False},
                        {"project": "secret-proj", "root": "/data/bob/secret-proj", "jobs": "jobs/b.txt", "empty": False},
                    ],
                    "todo": [
                        {"project": "my-proj", "root": "/data/amy/my-proj", "queue": "jobs/a.txt", "jobs": ["my_run", "my_wait"]},
                        {"project": "secret-proj", "root": "/data/bob/secret-proj", "queue": "jobs/b.txt",
                         "jobs": ["secret_train_job", "secret_wait_job", "secret_q2"]},
                    ],
                    "plan": {"t": T0, "lanes": [
                        {"project": "my-proj", "root": "/data/amy/my-proj", "queue": "jobs/a.txt",
                         "jobs": [{"name": "my_wait", "t0": T0 + 100, "t1": T0 + 500, "gpus": [0],
                                   "after": [["secret-proj", "secret_train_job"], ["my-proj", "my_run"]]}]},
                        {"project": "secret-proj", "root": "/data/bob/secret-proj", "queue": "jobs/b.txt",
                         "jobs": [{"name": "secret_wait_job", "t0": T0 + 200, "t1": T0 + 900, "gpus": [1]}]},
                    ]},
                    "voided": [
                        {"project": "my-proj", "name": "my_void", "why": "打扰", "t": T0 - 10},
                        {"project": "secret-proj", "name": "secret_void", "why": "打扰", "t": T0 - 10},
                    ],
                    # 算力池共享清单（#581）：每项带项目名与清单路径，普通用户只留本人项目的
                    "shared_lists": [
                        {"root": "/data/amy/my-proj", "jobs": "jobs/s.txt", "project": "my-proj", "pool": "gpu", "par": 2, "next": T0, "fc": True},
                        {"root": "/data/bob/secret-proj", "jobs": "jobs/secret_shared.txt", "project": "secret-proj", "pool": "gpu", "par": 1},
                    ],
                    "dep_miss": [["my-proj", "my_dep", int(T0)], ["secret-proj", "secret_dep", int(T0)]],
                    "offers": [
                        {"project": "my-proj", "jobs": ["my_wait"]},
                        {"project": "secret-proj", "jobs": ["secret_wait_job"]},
                    ],
                    "reg_idle": {
                        own_qkey: {"since": int(T0 - 60), "sleep": False},
                        oth_qkey: {"since": int(T0 - 120), "sleep": True},
                    },
                    "throttle": {
                        "thr": 35.0, "for": 600, "alert": True, "other": 0.2,
                        "over": [
                            {"project": "my-proj", "name": "my_run", "cores": 5.0, "give": 4},
                            {"project": "secret-proj", "name": "secret_train_job", "cores": 8.0, "give": 4},
                        ],
                    },
                    "overrides": [
                        {"kind": "drain", "target": "shared-1", "by": "boss"},
                        {"kind": "pause", "target": "my-proj", "by": "amy"},
                        {"kind": "pause", "target": "secret-proj", "by": "bob"},
                        {"kind": "focus", "target": "secret-proj", "by": "boss"},
                        {"kind": "guest", "target": "my-proj,secret-proj", "by": "boss"},
                    ],
                    "local": {"t": T0, "jobs": [
                        {"project": "my-proj", "job": "my_wait", "files": ["/tmp/my.bin"], "bytes": 100, "heal": True},
                        {"project": "secret-proj", "job": "secret_wait_job", "files": ["/tmp/secret_weights.pt"], "bytes": 999, "heal": False},
                    ]},
                    "share": {
                        "wait_cap_min": 30, "half_life_h": 24,
                        "weight": {"my-proj": 1.0, "secret-proj": 2.0, "third-proj": 1.5},
                        "use": {"my-proj": 10.5, "secret-proj": 20.0, "third-proj": 5.5},
                        "run": {"my-proj": 1.0, "secret-proj": 2.0},
                    },
                    "storage": {
                        "t": T0, "own": 1024,
                        "local": {"my-proj": {"cache": 10, "scratch": 5}, "secret-proj": {"cache": 99, "scratch": 88}},
                        "projects": {"/data/amy/my-proj": "my-proj", "/data/bob/secret-proj": "secret-proj"},
                        "work": {"root": "/work", "t": T0, "b": 500, "pending": 0, "common": {"datasets": {"b": 50}},
                                 "projects": {"my-proj": {"b": 100}, "secret-proj": {"b": 300}}},
                        "wrote": {"since": T0 - 3600, "b": 8000, "n": 10, "pending": 0, "t": T0,
                                  "top": [["/tmp/bob_secret_cache", 6000, T0 - 120]], "more": [1, 2000]},
                    },
                    "disk": {"root": "/data", "units": 10, "pending": 1, "now": "/data/bob/secret-proj/checkpoints"},
                    "gpu_procs": [
                        {"uuid": "G0", "mb": 500, "owner": "keepalive", "hpid": 100, "pid": 10, "t0": T0 - 1000},
                        {"uuid": "G0", "mb": 8000, "owner": "job", "project": "my-proj", "job": "my_run", "hpid": 10010, "pid": 1001, "comm": "python"},
                        {"uuid": "G0", "mb": 9000, "owner": "job", "project": "secret-proj", "job": "secret_train_job", "hpid": 20020, "pid": 2002, "comm": "secret_bin"},
                        {"uuid": "G1", "mb": 3000, "owner": "job", "project": "secret-proj", "job": "my_run", "hpid": 20021, "pid": 2099, "comm": "collision_bin"},
                        {"uuid": "G1", "mb": 2000, "owner": "other", "hpid": 30030, "pid": 3003, "comm": "secret_manual_proc"},
                    ],
                    "watchdogs": {"frozen": [{"pid": 4242, "cmd": "bash /data/bob/secret_ka_watch.sh", "cwd": "/data/bob"}], "seen": []},
                    "guest": {"keep": {"vram": 4096}, "back": ["PID 8888 (secret_owner_proc)"]},
                },
            }],
            "occ": {
                "shared-1": [
                    {"p": "my-proj", "n": "my_run", "lane": "车道 1", "t0": T0 - 100, "t1": T0 + 100, "g": [0], "st": "run"},
                    {"p": "secret-proj", "n": "secret_train_job", "lane": "秘密车道", "t0": T0 - 200, "t1": T0 + 200,
                     "g": [1], "st": "plan", "after": ["secret-proj/prev_secret"]},
                ],
            },
            "colors": {"my-proj": "#111", "secret-proj": "#222"},
        }
        # #550：管理员在可见公共主机视图保留各人各项目运行/时间线明细（绝不含 access），普通用户 100% 脱敏不变
        v_boss = U.view(boss, snap)
        self.assertNotIn("access", v_boss)
        self.assertIn("secret_train_job", json.dumps(v_boss["hosts"], ensure_ascii=False))
        self.assertIn("secret_train_job", json.dumps(v_boss["occ"], ensure_ascii=False))
        self.assertIn("secret-proj", v_boss["colors"])
        self.assertIn("secret-proj", v_boss["proj_meta"])

        acc = U.Access({"my-proj"}, {"shared-1"}, {"shared-1"})
        v = U.view(amy, snap, acc)
        host = v["hosts"][0]
        st = host["status"]

        # 1. 全文序列化零泄露断言（严禁包含任何他人项目 ID、任务名、命令、路径、日志或进程名）
        dumped = json.dumps({"hosts": v["hosts"], "occ": v["occ"], "colors": v["colors"]}, ensure_ascii=False)
        for secret in (
            "secret-proj", "third-proj", "secret_train_job", "secret_train.py", "secret_ext_job", "secret_ext.sh",
            "secret_wait_job", "prev_secret", "secret_done_job", "secret_done.py", "secret_void", "secret_dep",
            "secret_q2", "hold_secret", "secret-tag", "secret_loss", "secret_unreg_dir", "secret_weights.pt",
            "secret_bin", "collision_bin", "secret_manual_proc", "secret_ka_watch", "secret_owner_proc",
            "secret_user_proc", "bob_secret_cache", "/data/bob", "秘密车道", "checkpoints", "secret_other_done",
        ):
            self.assertNotIn(secret, dumped, f"泄露了敏感串: {secret}")

        # 2. 正向验证：匿名资源占位与本人明细完整可用
        self.assertEqual(host["log"], [])
        self.assertEqual([r["name"] for r in host["done"]], ["my_done"])
        self.assertEqual(host["done"][0]["with_gpu"], ["GPU 保活", "他人任务", "my_run"])
        self.assertEqual(host["done"][0]["with_host"], ["他人任务"])
        self.assertEqual(host["borrow"]["for"], ["my-proj"])
        self.assertNotIn("away", host["borrow"])
        self.assertEqual(len(host["borrow"]["late"]), 1)
        self.assertEqual(host["borrow"]["back"], ["对方正在使用"])
        self.assertEqual(list(host["work_disk"]["projects"]), ["my-proj"])
        self.assertEqual([d["name"] for d in host["work_disk"]["dirs"]], ["my-proj", "datasets"])
        self.assertEqual([r["project"] for r in host["work_disk"]["reclaimable"]], ["my-proj"])

        # running / external
        self.assertEqual(len(st["running"]), 3)
        self.assertEqual(st["running"][0]["name"], "my_run")
        self.assertEqual(st["running"][0]["use"]["with_gpu"], ["他人任务", "GPU 保活"])
        anon = st["running"][1]
        self.assertTrue(anon["other"])
        self.assertIsNone(anon["project"])
        self.assertIsNone(anon["name"])
        self.assertEqual((anon["gpus"], anon["gpu_n"], anon["excl"], anon["hold"]), (["G0", "G1"], 2, "gpu", False))
        self.assertEqual(anon["use"]["vram"], 16000)
        self.assertEqual(anon["acct"]["cpu"], 4.0)
        self.assertTrue(st["running"][2]["hold"])
        self.assertTrue(st["external"][0]["other"])
        self.assertIsNone(st["external"][0]["project"])

        # waiting（#859：非本人等待项改为严格白名单匿名占位）/ queues / todo / plan / voided / throttle / overrides / local；前端零消费的后端内部字段彻底剔除（#518）
        self.assertEqual([w["name"] for w in st["waiting"]], ["my_wait", None])
        self.assertEqual(st["waiting"][0]["pos"]["behind"], [None, "他人任务"])
        aw = st["waiting"][1]
        self.assertTrue(aw["other"])
        self.assertIsNone(aw["project"])
        self.assertIsNone(aw["name"])
        self.assertEqual(aw["pos"], {"n": 1, "barrier": True})
        self.assertEqual(aw["state"], "dep")
        self.assertEqual(aw["why"], "等待前置依赖完成")
        for forbidden in ("root", "queue", "est", "cmd", "link", "miss", "dep", "held", "cpu_wait"):
            self.assertNotIn(forbidden, aw)
        self.assertEqual([q["project"] for q in st["queues"]], ["my-proj"])
        self.assertEqual([t["project"] for t in st["todo"]], ["my-proj"])
        self.assertEqual([l["project"] for l in st["plan"]["lanes"]], ["my-proj"])
        self.assertEqual(st["plan"]["lanes"][0]["jobs"][0]["after"], [[None, "他人任务"], ["my-proj", "my_run"]])
        self.assertEqual([x["project"] for x in st["voided"]], ["my-proj"])
        self.assertEqual([x["jobs"] for x in st["shared_lists"]], ["jobs/s.txt"])
        for internal_key in ("dep_miss", "offers", "reg_idle"):
            self.assertNotIn(internal_key, st, internal_key)
        self.assertEqual([o["project"] for o in st["throttle"]["over"]], ["my-proj"])
        self.assertEqual([(o["kind"], o.get("target")) for o in st["overrides"]],
                         [("drain", "shared-1"), ("pause", "my-proj"), ("guest", "my-proj")])
        self.assertEqual([r["project"] for r in st["local"]["jobs"]], ["my-proj"])

        # share / storage / disk / gpu_procs / watchdogs / guest
        self.assertEqual(st["share"]["use"], {"my-proj": 10.5})
        self.assertEqual(st["share"]["use_total"], 36.0)
        self.assertEqual(st["share"]["weight"], {"my-proj": 1.0})
        self.assertEqual(st["share"]["run"], {"my-proj": 1.0})
        self.assertEqual(list(st["storage"]["local"]), ["my-proj"])
        self.assertEqual(list(st["storage"]["projects"].values()), ["my-proj"])
        self.assertEqual(list(st["storage"]["work"]["projects"]), ["my-proj"])
        self.assertNotIn("top", st["storage"]["wrote"])
        self.assertIsNone(st["disk"]["now"])
        self.assertEqual([(p["owner"], p.get("job"), p.get("mb")) for p in st["gpu_procs"]], [
            ("keepalive", None, 500),
            ("job", "my_run", 8000),
            ("other_job", None, 9000),
            ("other_job", None, 3000),
            ("other", None, 2000),
        ])
        self.assertIsNone(st["watchdogs"])
        self.assertEqual(st["guest"]["back"], ["对方正在使用"])

        # other_load 经脱敏状态仍能准确汇总他项 1 跑/2 排（排除 hold_secret）
        self.assertEqual(other_load(st, "my-proj"), {"running": 1, "queued": 2, "until": float(T0 + 900)})

        # occ 经 clean_occ 脱敏
        self.assertEqual(len(v["occ"]["shared-1"]), 2)
        self.assertEqual(v["occ"]["shared-1"][0]["p"], "my-proj")
        self.assertEqual(v["occ"]["shared-1"][1], {
            "p": None, "n": "他人占用", "lane": None, "t0": T0 - 200, "t1": T0 + 200,
            "g": [1], "st": "plan", "other": True,
        })

    def test_clean_occ_isolates_other_projects(self):
        """#442：唯一 clean_occ 保留本人条（脱敏其中非本人 after）、脱敏他人条（GPU 与纯 CPU 均保留区间与卡位，剥离 p/n/lane/after）。"""
        raw = {
            "h1": [
                {"p": "mine", "n": "j1", "lane": "车道 1", "t0": 100, "t1": 200, "g": [0], "st": "plan",
                 "after": [["other", "sec_gpu"], ["mine", "j0"]]},
                {"p": "other", "n": "sec_gpu", "lane": "他车道", "t0": 150, "t1": 300, "g": [0, 1], "st": "run", "after": [["other", "pre"]]},
                {"p": "other", "n": "sec_cpu", "lane": "纯CPU车道", "t0": 200, "t1": 400, "g": [], "st": "plan"},
            ],
        }
        got = U.clean_occ(raw, {"mine"})
        self.assertEqual(got["h1"][0]["after"], [[None, "他人任务"], ["mine", "j0"]])
        self.assertEqual(got["h1"][1], {"p": None, "n": "他人占用", "lane": None, "t0": 150, "t1": 300, "g": [0, 1], "st": "run", "other": True})
        self.assertEqual(got["h1"][2], {"p": None, "n": "他人占用", "lane": None, "t0": 200, "t1": 400, "g": [], "st": "plan", "other": True})
        self.assertEqual(U.clean_occ(None, {"mine"}), {})

    def test_related_blocks_other_project_events_on_shared_host(self):
        """#442：_related 对带项目归属的记录强制校验命中 acc.projects，严禁仅凭 host in acc.hosts 放行他人事件。"""
        amy = U.Ident("amy", "user", frozenset({"read"}), "session", "k")
        acc = U.Access({"mine"}, {"shared-1"}, {"shared-1"})
        see = U.visible(amy, acc)
        rows = [
            # 纯主机事件：无项目归属，按 acc.hosts 放行
            {"kind": "host_down", "host": "shared-1", "msg": "shared-1 掉线"},
            {"kind": "host_up", "host": "shared-1", "msg": "shared-1 恢复"},
            {"kind": "container_new", "host": "shared-1", "msg": "换了新容器"},
            {"kind": "gate", "host": "shared-1", "msg": "内存闸门关闭"},
            {"kind": "worker", "host": "shared-1", "msg": "worker 启动"},
            # 本人项目事件：放行
            {"kind": "start", "host": "shared-1", "project": "mine", "msg": "开始 my_job"},
            {"kind": "done", "host": "shared-1", "project": "mine", "msg": "完成 my_job"},
            {"kind": "override", "okind": "pause", "target": "mine", "host": "shared-1", "msg": "暂停 mine"},
            {"kind": "config", "host": "shared-1", "projects": ["other", "mine"], "msg": "多项目配置"},
            # 他人项目事件（即便在共享主机 shared-1 上也必须拦截）
            {"kind": "start", "host": "shared-1", "project": "other", "msg": "开始 secret_job"},
            {"kind": "done", "host": "shared-1", "project": "other", "msg": "完成 secret_job"},
            {"kind": "failed", "host": "shared-1", "project": "other", "msg": "失败 secret_job"},
            {"kind": "kill", "host": "shared-1", "project": "other", "msg": "终止 secret_job"},
            {"kind": "queue_edit", "host": "shared-1", "project": "other", "msg": "改队列 secret_job"},
            {"kind": "worker", "host": "shared-1", "project": "other", "msg": "跳过 secret_job"},
            {"kind": "override", "okind": "pause", "target": "other", "host": "shared-1", "msg": "暂停 other"},
            {"kind": "override", "okind": "focus", "target": "other", "host": "shared-1", "msg": "优先 other"},
            {"kind": "override", "okind": "guest", "target": "other", "host": "shared-1", "msg": "借用 guest other"},
            {"kind": "config", "host": "shared-1", "projects": ["other"], "msg": "仅他人项目配置"},
        ]
        kept = [r["msg"] for r in rows if see(r)]
        self.assertEqual(kept, [
            "shared-1 掉线", "shared-1 恢复", "换了新容器", "内存闸门关闭", "worker 启动",
            "开始 my_job", "完成 my_job", "暂停 mine", "多项目配置",
        ])


def _make_png(w: int, h: int, *, extra_tail: bytes = b"", drop_iend: bool = False, extra_chunks: list[tuple[bytes, bytes]] | None = None) -> bytes:
    import struct
    import zlib

    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xffffffff
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00\x00\x00\x00")
    mid = b"".join(chunk(ct, dt) for ct, dt in (extra_chunks or ()))
    out = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + mid + chunk(b"IDAT", idat)
    if not drop_iend:
        out += chunk(b"IEND", b"")
    return out + extra_tail


def _make_jpeg(w: int, h: int, *, sof: int = 0xc0, drop_eoi: bool = False) -> bytes:
    import struct
    sof_body = struct.pack(">BHHB", 8, h, w, 1) + b"\x01\x11\x00"
    sof_seg = bytes([0xff, sof]) + struct.pack(">H", len(sof_body) + 2) + sof_body
    sos_seg = b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00\x00"
    return b"\xff\xd8" + sof_seg + sos_seg + (b"" if drop_eoi else b"\xff\xd9")


def _make_webp_vp8(w: int, h: int) -> bytes:
    import struct
    payload = b"\x00\x00\x00\x9d\x01\x2a" + struct.pack("<HH", w & 0x3fff, h & 0x3fff)
    chunk = b"VP8 " + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


def _make_webp_vp8l(w: int, h: int) -> bytes:
    import struct
    bits = ((w - 1) & 0x3fff) | (((h - 1) & 0x3fff) << 14)
    payload = b"\x2f" + struct.pack("<I", bits)
    chunk = b"VP8L" + struct.pack("<I", len(payload)) + payload + (b"\x00" if len(payload) % 2 else b"")
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


def _make_webp_vp8x(w: int, h: int, *, anim: bool = False) -> bytes:
    import struct
    flags = bytes([0x02 if anim else 0x00, 0, 0, 0])
    payload = flags + (w - 1).to_bytes(3, "little") + (h - 1).to_bytes(3, "little")
    chunk = b"VP8X" + struct.pack("<I", len(payload)) + payload
    return b"RIFF" + struct.pack("<I", 4 + len(chunk)) + b"WEBP" + chunk


class AvatarTest(unittest.TestCase):
    """#458：纯标准库头像纵深校验、哈希路径隔离、删号清理与多用户投影隔离。"""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.old_state = os.environ.get("LABMON_STATE")
        self.old_hosts = os.environ.get("LABMON_HOSTS")
        self.old_iter = U.ITER
        os.environ["LABMON_STATE"] = self.td.name
        os.environ["LABMON_HOSTS"] = str(Path(self.td.name) / "hosts.toml")
        U.ITER = 1000
        U._CACHE[:] = [None, U._blank()]

    def tearDown(self):
        U.ITER = self.old_iter
        if self.old_state is None:
            os.environ.pop("LABMON_STATE", None)
        else:
            os.environ["LABMON_STATE"] = self.old_state
        if self.old_hosts is None:
            os.environ.pop("LABMON_HOSTS", None)
        else:
            os.environ["LABMON_HOSTS"] = self.old_hosts
        U._CACHE[:] = [None, U._blank()]
        self.td.cleanup()

    def test_parse_avatar_valid_formats(self):
        self.assertEqual(U.parse_avatar(_make_png(160, 160)), ("png", 160, 160))
        self.assertEqual(U.parse_avatar(_make_jpeg(256, 128, sof=0xc0)), ("jpg", 256, 128))
        self.assertEqual(U.parse_avatar(_make_jpeg(512, 512, sof=0xc2)), ("jpg", 512, 512))
        self.assertEqual(U.parse_avatar(_make_webp_vp8(160, 160)), ("webp", 160, 160))
        self.assertEqual(U.parse_avatar(_make_webp_vp8l(64, 96)), ("webp", 64, 96))
        self.assertEqual(U.parse_avatar(_make_webp_vp8x(320, 320)), ("webp", 320, 320))

    def test_parse_avatar_rejects_malicious_and_invalid(self):
        bad_cases = [
            (b"", 400),
            (b"<svg xmlns='http://www.w3.org/2000/svg'><script>alert(1)</script></svg>", 400),
            (b"<html><body>hi</body></html>", 400),
            (b"GIF89a\x01\x00\x01\x00\x00\x00\x00;", 400),
            (b"plain text file", 400),
            (_make_png(160, 160, drop_iend=True), 400),
            (_make_png(160, 160, extra_tail=b"<script>x</script>"), 400),
            (_make_png(160, 160, extra_chunks=[(b"acTL", b"\x00\x00\x00\x02\x00\x00\x00\x00")]), 400),
            (_make_png(160, 160, extra_chunks=[(b"fcTL", b"\x00" * 26)]), 400),
            (_make_png(160, 160, extra_chunks=[(b"fdAT", b"\x00\x00\x00\x01data")]), 400),
            (_make_png(513, 160), 400),
            (_make_png(0, 160), 400),
            (_make_jpeg(600, 160), 400),
            (_make_jpeg(160, 160, drop_eoi=True), 400),
            (_make_webp_vp8x(160, 160, anim=True), 400),
            (_make_webp_vp8l(513, 100), 400),
            (b"\x89PNG\r\n\x1a\n" + b"0" * (U.AVATAR_MAX_BYTES + 1), 413),
        ]
        for raw, code in bad_cases:
            with self.assertRaises(U.Denied) as cm:
                U.parse_avatar(raw)
            self.assertEqual(cm.exception.code, code)

    def test_avatar_lifecycle_isolation_and_cleanup(self):
        from labmon import fleetboot as FB, lease as LS
        from labmon.config import ConfigError
        for p in ("Boss", "Alice", "Bob"):
            FB.set_person(p, create=True, roster_only=True)
        U.add("boss", "admin", "cli", person="Boss")
        U.add("alice", "user", "cli", person="Alice")
        U.add("bob", "user", "cli", person="Bob")

        png = _make_png(160, 160)
        jpg = _make_jpeg(128, 128)
        res = U.set_avatar("boss", png)
        self.assertEqual((res["ext"], res["width"], res["height"]), ("png", 160, 160))
        p_png = U.avatar_path("boss", "png")
        self.assertTrue(p_png.is_file())
        self.assertNotIn("boss", p_png.name)  # 哈希文件名，不含原始账号名

        # 替换格式时自动清理旧扩展名文件
        res2 = U.set_avatar("boss", jpg)
        self.assertEqual(res2["ext"], "jpg")
        self.assertFalse(p_png.exists())
        self.assertTrue(U.avatar_path("boss", "jpg").is_file())

        # 账号与人员跨命名空间碰撞（alice -> Carol, bob -> Alice）无歧义映射与读取
        for p in ("Carol",):
            FB.set_person(p, create=True, roster_only=True)
        U.add("carol_acct", "user", "cli", person="Carol")
        U.set_avatar("alice", png)
        U.set_avatar("carol_acct", jpg)
        admin_id = U.Ident("boss", "admin", frozenset({"read", "admin"}), "session", "k1")
        alice_id = U.Ident("alice", "user", frozenset({"read", "project"}), "session", "k2")
        bob_id = U.Ident("bob", "user", frozenset({"read", "project"}), "session", "k3")
        self.assertEqual(U.read_avatar("boss", viewer=admin_id)[1], "image/jpeg")
        self.assertEqual(U.read_avatar("alice", viewer=admin_id)[1], "image/png")
        self.assertEqual(U.read_avatar("alice", viewer=alice_id)[1], "image/png")
        # 所有已登录用户共享已设头像，且按账号名大小写不敏感解析（#487）
        self.assertEqual(U.read_avatar("boss", viewer=alice_id)[1], "image/jpeg")
        self.assertEqual(U.read_avatar("BOSS", viewer=alice_id)[1], "image/jpeg")
        self.assertIsNone(U.read_avatar("bob", viewer=alice_id))  # 未设头像返回 None
        self.assertIsNone(U.read_avatar("../users.json", viewer=admin_id))

        # avatars_map 显式区分 users 与 people，普通用户与管理员一致可见全站已设头像映射（#487）
        amap_admin = U.avatars_map(admin_id)
        self.assertEqual(set(amap_admin["users"]), {"boss", "alice", "carol_acct"})
        self.assertEqual(amap_admin["people"]["Boss"][0], "boss")
        self.assertEqual(amap_admin["people"]["Alice"][0], "alice")
        self.assertEqual(amap_admin["people"]["Carol"][0], "carol_acct")
        amap_alice = U.avatars_map(alice_id)
        self.assertEqual(amap_alice, amap_admin)
        self.assertEqual(U.avatars_map(bob_id), amap_admin)

        # 进一步验证真实跨命名空间碰撞：账号 dave -> 人员 Bob（而账号 bob 存在且绑定人员 Bob2）
        FB.set_person("Eve", create=True, roster_only=True)
        U.add("eve", "user", "cli", person="Eve")
        FB.set_person("Dave", create=True, roster_only=True)
        U.add("dave", "user", "cli", person="Dave")
        # 模拟账号名与另一账号绑定的组内人员名重合：账号 bob2 绑定人员 eve（与账号 eve 同名）
        U.remove("eve", "boss")
        FB.set_person("eve_person", create=True, roster_only=True)
        U.add("eve", "user", "cli", person="eve_person")
        U.add("bob2", "user", "cli", person="Eve")
        U.set_avatar("eve", png)
        U.set_avatar("bob2", jpg)
        amap_col = U.avatars_map(admin_id)
        self.assertEqual(amap_col["people"]["Eve"][0], "bob2")
        self.assertEqual(U.read_avatar(amap_col["people"]["Eve"][0], viewer=admin_id)[1], "image/jpeg")
        self.assertEqual(U.read_avatar("eve", viewer=admin_id)[1], "image/png")
        bob2_id = U.Ident("bob2", "user", frozenset({"read", "project"}), "session", "k4")
        amap_bob2 = U.avatars_map(bob2_id)
        self.assertEqual(amap_bob2["people"]["Eve"][0], "bob2")
        self.assertEqual(U.read_avatar(amap_bob2["people"]["Eve"][0], viewer=bob2_id)[1], "image/jpeg")

        # 备用机拒写（过 lease.need）
        with mock.patch.object(LS, "need", side_effect=ConfigError("standby")):
            with self.assertRaises(ConfigError):
                U.set_avatar("alice", png)
            with self.assertRaises(ConfigError):
                U.clear_avatar("alice")

        # 清除头像清理文件；删号清理文件
        U.clear_avatar("boss")
        self.assertFalse(U.avatar_path("boss", "jpg").exists())
        self.assertIsNone(U.read_avatar("boss", viewer=admin_id))

        self.assertTrue(U.avatar_path("alice", "png").is_file())
        U.remove("alice", "boss")
        self.assertFalse(U.avatar_path("alice", "png").exists())


class AdminIsolation479Test(UsersBase):
    """#479：多用户与管理员视角彻底隔离 + 他人个人私有主机默认即便管理员也不可见、不可用。"""

    def test_is_other_private_host_and_admin_projects_and_view_projection(self):
        from labmon import config as CF, overview as OV, projects as PJ, serve as SV
        self.admin()
        fixtures.add_account("alice", "user", "boss", t=T0)
        fixtures.add_account("bob", "user", "boss", t=T0)
        fixtures.add_account("boss2", "admin", "boss", t=T0)
        boss = U.Ident("boss", "admin", U.ROLE_SCOPES["admin"], "session", "k1")
        alice = U.Ident("alice", "user", frozenset({"read", "project"}), "session", "k2")

        # 1. is_other_private_host 唯一判定
        h_alice = {"id": "ext-a", "standalone": True, "share": "private", "owner": "alice", "ssh": "u@203.0.113.10"}
        h_boss = {"id": "ext-boss", "standalone": True, "share": "private", "owner": "boss", "ssh": "u@203.0.113.11"}
        h_pub = {"id": "pub-sa", "standalone": True, "share": "private", "ssh": "u@203.0.113.12"}
        h_ma = {"id": "ma-a", "member_auto": True, "member_account": "alice", "users": ["alice"]}
        self.assertTrue(CF.is_other_private_host(h_alice, boss))
        self.assertFalse(CF.is_other_private_host(h_alice, alice))
        self.assertTrue(CF.is_other_private_host(h_alice, None))
        self.assertFalse(CF.is_other_private_host(h_boss, boss))
        self.assertTrue(CF.is_other_private_host(h_boss, None))
        self.assertFalse(CF.is_other_private_host(h_pub, boss))
        self.assertFalse(CF.is_other_private_host(h_pub, None))
        self.assertTrue(CF.is_other_private_host(h_ma, boss))
        self.assertFalse(CF.is_other_private_host(h_ma, alice))

        # 2. admin_projects：本人 + 历史无主，排除 alice / bob / boss2
        PJ.put_config("p-boss", 'id = "p-boss"\n', owner="boss")
        PJ.put_config("p-legacy", 'id = "p-legacy"\n', owner=None)
        PJ.put_config("p-alice", 'id = "p-alice"\n', owner="alice")
        PJ.put_config("p-boss2", 'id = "p-boss2"\n', owner="boss2")
        self.assertEqual(U.admin_projects(boss), {"p-boss", "p-legacy"})

        # 3. users.view 管理员分支全字段隔离 + 严禁写 access + 保留运维字段
        snap = {
            "generated": T0, "lan": {"ok": True}, "event_kinds": {"done": "跑完"}, "event_cats": [["link", "连接"], ["op", "平台操作"]],
            "fleet": {"servers": [{"id": "s1", "holder": "ALICE"}], "mine": []},
            "hostcheck": {"t": T0}, "server": {"role": "primary", "id": "main"},
            "hosts": [
                {"id": "pub-1", "label": "公共机 1", "worker_up": True, "status": {
                    "running": [
                        {"project": "p-boss", "name": "boss_run", "gpus": ["G0"], "cmd": "python boss.py"},
                        {"project": "p-alice", "name": "alice_secret_job", "gpus": ["G1"], "cmd": "python alice_secret.py"},
                    ],
                    "waiting": [{"project": "p-alice", "name": "alice_wait"}],
                }},
                h_alice,
                h_boss,
                h_ma,
                {"id": "colab-alice", "ephemeral": True, "project": "p-alice"},
                {"id": "colab-boss", "ephemeral": True, "project": "p-boss"},
            ],
            "projects": [
                {"id": "p-boss", "compute": {"hosts": ["pub-1", "ext-a"], "static_hosts": ["pub-1", "ext-a"], "configured": ["pub-1", "ext-a"]}},
                {"id": "p-legacy"},
                {"id": "p-alice"},
            ],
            "archived": [{"id": "p-boss"}, {"id": "p-alice"}],
            "colors": {"p-boss": "#111", "p-alice": "#222"},
            "regs": [
                {"host": "pub-1", "state": "active", "queues": [
                    {"project": "p-boss", "root": "/d/b", "jobs": "q.txt"},
                    {"project": "p-alice", "root": "/d/a", "jobs": "secret.txt"},
                ]},
                {"host": "ext-a", "state": "active", "queues": [{"project": "p-alice", "root": "/a", "jobs": "q.txt"}]},
            ],
            "occ": {
                "pub-1": [
                    {"p": "p-boss", "n": "boss_run", "lane": "L1", "t0": T0 - 10, "t1": T0 + 10, "g": [0], "st": "run"},
                    {"p": "p-alice", "n": "alice_secret_job", "lane": "秘密", "t0": T0 - 10, "t1": T0 + 10, "g": [1], "st": "run"},
                ],
                "ext-a": [{"p": "p-alice", "n": "alice_ext", "lane": "L", "t0": T0 - 10, "t1": T0 + 10, "g": [0], "st": "run"}],
            },
            "sched": {
                "cap_min": 30, "hl_h": 24, "use_sum": 10.0,
                "projects": [
                    {"id": "p-boss", "pk": "pk-boss", "pw": 1, "use": 4.0, "cards": 1},
                    {"id": "p-alice", "pk": "pk-alice", "pw": 2, "use": 6.0, "cards": 1},
                ],
            },
            "disk": {
                "df": {"free": 100}, "owners": [{"name": "ALICE", "b": 10}],
                "ours": {"dirs": [{"p": "p-boss", "b": 1}, {"p": "p-alice", "b": 2}],
                         "projects": {"p-boss": {"b": 1}, "p-alice": {"b": 2}}},
            },
            "pool": {
                "pools": [{"id": "gpu", "host_id": "pool:gpu", "members": ["alice"], "queue": {"lists": 2, "claims": {}, "backlog": 4}}],
            },
            "notices": ["公共机 1 掉线", "ext-a 掉线"],
            "host_notices": {"ext-a": ["ext-a 掉线"], "pub-1": ["公共机 1 掉线"]},
            "wake": [
                {"key": "k1", "projects": ["p-boss"], "msg": "boss wake"},
                {"key": "k2", "projects": ["p-alice"], "msg": "alice wake"},
                {"key": "k3", "host": "ext-a", "msg": "ext-a wake"},
                {"key": "k4", "msg": "sys wake"},
            ],
        }
        va = U.view(boss, snap)
        self.assertNotIn("access", va, "管理员快照绝不可写 access，否则触发 app.js 无限刷新")
        self.assertNotIn("host_notices", va)
        self.assertEqual([h["id"] for h in va["hosts"]], ["pub-1", "ext-boss", "colab-boss"])
        self.assertEqual([p["id"] for p in va["projects"]], ["p-boss", "p-legacy"])
        self.assertEqual(va["projects"][0]["compute"]["hosts"], ["pub-1"])
        self.assertEqual([a["id"] for a in va["archived"]], ["p-boss"])
        # #550：公共机 pub-1 上的他人项目 p-alice 保留在 colors / proj_meta / hosts / occ / regs / sched 中，
        #       而他人私有主机 ext-a / ma-a / colab-alice 与日常防打扰边界（projects/archived/notices/wake/disk.ours）仍严格隔离
        self.assertEqual(set(va["colors"]), {"p-boss", "p-alice"})
        self.assertIn("p-alice", va["proj_meta"])
        self.assertEqual([x["host"] for x in va["regs"]], ["pub-1"])
        self.assertEqual([q["project"] for q in va["regs"][0]["queues"]], ["p-boss", "p-alice"])
        self.assertEqual(list(va["occ"]), ["pub-1"])
        self.assertEqual(va["occ"]["pub-1"][1]["n"], "alice_secret_job")
        self.assertEqual(va["occ"]["pub-1"][1]["p"], "p-alice")
        self.assertEqual([p["id"] for p in va["sched"]["projects"]], ["p-boss", "p-alice"])
        self.assertEqual((va["sched"]["people_n"], va["sched"]["people_w"]), (2, 3.0))
        self.assertEqual(va["fleet"]["servers"][0]["id"], "s1")
        self.assertEqual(va["disk"]["owners"][0]["name"], "ALICE")
        self.assertEqual(list(va["disk"]["ours"]["projects"]), ["p-boss"])
        self.assertEqual(va["pool"]["pools"][0]["members"], ["alice"])
        self.assertEqual(va["pool"]["pools"][0]["queue"]["backlog"], 4)
        self.assertEqual(va["notices"], ["公共机 1 掉线"])
        self.assertEqual([w["key"] for w in va["wake"]], ["k1", "k4"])
        dumped_work = json.dumps({k: va[k] for k in ("hosts", "projects", "archived", "colors", "regs", "occ", "sched", "notices", "wake", "proj_meta")}, ensure_ascii=False)
        for secret in ("ext-a", "ma-a", "colab-alice"):
            self.assertNotIn(secret, dumped_work)

        # 4. listing / set_host_users / 无主项目前后台一致 / remove 清理个人独立主机（公共固定独立机一律 owner 留空，#481）
        hf = CF.hosts_file()
        hf.write_text(
            '[[hosts]]\nid = "pub-1"\nssh = "u@192.0.2.1"\nusers = ["alice"]\n\n'
            '[[hosts]]\nid = "pub-sa-multi"\nssh = "u@203.0.113.12"\nstandalone = true\nshare = "private"\nusers = ["alice", "bob"]\n\n'
            '[[hosts]]\nid = "ext-a"\nssh = "u@203.0.113.10"\nstandalone = true\nshare = "private"\nowner = "alice"\nusers = ["alice"]\n\n'
            '[[hosts]]\nid = "ext-a-shared"\nssh = "u@203.0.113.13"\nstandalone = true\nshare = "private"\nowner = "alice"\nusers = ["alice", "bob"]\n\n'
            '[[hosts]]\nid = "ext-boss"\nssh = "u@203.0.113.11"\nstandalone = true\nshare = "private"\nowner = "boss"\nusers = ["boss"]\n'
        )
        # 4a. 归档项目在 U.listing() 中仍可查到（含 revision 及历史无 revision 回退 t，供管理员在人员管理中恢复/永久删除），绝不进工作台 D.archived
        PJ.put_config("p-a-arch", 'id = "p-a-arch"\ntitle = "A归档"\n', owner="alice")
        PJ.put_config("p-a-old", 'id = "p-a-old"\ntitle = "A旧归档"\n', owner="alice")
        PJ._save({
            "p-a-arch": {"id": "p-a-arch", "title": "A归档", "t": T0, "revision": "rev123"},
            "p-a-old": {"id": "p-a-old", "title": "A旧归档", "t": T0},
        })
        lst = U.listing()
        self.assertEqual([h["id"] for h in lst["hosts"]], ["pub-1", "pub-sa-multi"])
        u_alice = next(u for u in lst["users"] if u["name"] == "alice")
        self.assertEqual(u_alice["hosts"], ["pub-1", "pub-sa-multi"])
        self.assertEqual(u_alice["archived"], [
            {"id": "p-a-arch", "title": "A归档", "revision": "rev123"},
            {"id": "p-a-old", "title": "A旧归档", "revision": str(T0)},
        ])
        # 4b. 历史无主项目 p-legacy 在前台管理员身份与后台无身份（who=None）下对 ext-boss/ext-a 权限判定完全一致，且 config.load 不崩溃
        sc_fg = PJ.compute_scope("p-legacy", who=boss)
        sc_bg = PJ.compute_scope("p-legacy", who=None)
        self.assertIn("ext-boss", sc_fg["hosts"])
        self.assertIn("ext-boss", sc_bg["hosts"])
        self.assertNotIn("ext-a", sc_fg["hosts"])
        self.assertNotIn("ext-a", sc_bg["hosts"])
        raw_map = {h["id"]: h for h in CF.active_hosts()}
        self.assertFalse(CF.project_host_for_owner(raw_map["ext-boss"], None).get("returned"))
        self.assertTrue(CF.project_host_for_owner(raw_map["ext-a"], None).get("returned"))
        PJ.put_config("p-legacy-h", 'id = "p-legacy-h"\n[[hosts]]\nid = "ext-boss"\n', owner=None)
        cfg_leg = CF.load(PJ.cfg_file("p-legacy-h"), owner=None)
        self.assertEqual([h["id"] for h in cfg_leg["hosts"]], ["ext-boss"])
        self.assertFalse(cfg_leg["hosts"][0].get("returned"))
        # 4c. 公共固定独立机（owner 留空）与个人已共享独立机（owner 非空 + users 含他人）配置态 vs _host_entry 真实快照输出等价（#481）
        pub_multi = {"id": "pub-sa", "ssh": "u@203.0.113.12", "standalone": True, "share": "private",
                     "users": ["alice", "bob"]}
        self.assertTrue(CF.is_public_standalone(pub_multi))
        self.assertFalse(CF.is_personal_host(pub_multi))
        self.assertFalse(CF.is_other_private_host(pub_multi, boss))
        self.assertFalse(CF.is_other_private_host(pub_multi, "bob"))
        self.assertIs(CF.project_host_for_owner(pub_multi, "bob"), pub_multi)
        he_pub = OV._host_entry(pub_multi, None, None, False, None, Path(self.tmp.name), T0)
        self.assertNotIn("public_standalone", he_pub)
        self.assertEqual(he_pub.get("host_kind"), "public")
        self.assertEqual(he_pub.get("shared_count"), 0)
        self.assertTrue(CF.is_public_standalone(he_pub))
        self.assertFalse(CF.is_other_private_host(he_pub, None))
        self.assertFalse(CF.is_other_private_host(he_pub, "bob"))
        va_pub_sa = U.view(boss, {
            "generated": T0, "lan": {"ok": True}, "projects": [],
            "hosts": [
                OV._host_entry(raw_map["pub-sa-multi"], None, None, False, None, Path(self.tmp.name), T0),
                OV._host_entry(raw_map["ext-a"], None, None, False, None, Path(self.tmp.name), T0),
                OV._host_entry(raw_map["ext-a-shared"], None, None, False, None, Path(self.tmp.name), T0),
            ],
        })
        self.assertEqual([h["id"] for h in va_pub_sa["hosts"]], ["pub-sa-multi"])

        with self.assertRaises(CF.ConfigError):
            CF.set_host_users("bob", ["ext-a"], "boss")
        # 管理员保存公共机分配时，一律跳过个人主机（不得误删 ext-a 本人或 ext-a-shared 对 bob 的共享授权）
        CF.set_host_users("alice", [], "boss")
        CF.set_host_users("bob", ["pub-sa-multi"], "boss")
        raw_after = {h["id"]: h for h in CF.user_hosts()}
        self.assertEqual(raw_after["ext-a"].get("users"), ["alice"])
        self.assertEqual(raw_after["ext-a-shared"].get("users"), ["alice", "bob"])
        # 删号 users.remove 同步移除遗留个人独立主机 ext-a 与 ext-a-shared，但不误删公共固定独立主机 pub-sa-multi
        U.remove("alice", "boss")
        self.assertNotIn("alice", U._read()["users"])
        rem_map = {h["id"]: h for h in CF.user_hosts()}
        self.assertNotIn("ext-a", rem_map)
        self.assertNotIn("ext-a-shared", rem_map)
        self.assertIn("pub-1", rem_map)
        self.assertIn("ext-boss", rem_map)
        self.assertIn("pub-sa-multi", rem_map)
        self.assertEqual(rem_map["pub-sa-multi"].get("users"), ["bob"])

        # 5. overview.health() 与 serve.push_host_users()：个人私有机租期提醒只进 per_host 推机主本人，公共主机租期提醒只进全局 notices 不进 per_host
        fixtures.add_account("carol", "user", "boss", t=T0)
        hf.write_text(
            '[[hosts]]\nid = "ext-c"\nlabel = "Carol私有机"\nssh = "u@203.0.113.20"\nstandalone = true\nshare = "private"\nowner = "carol"\nusers = ["carol"]\nlease_until = "2026-12-03 12:00"\n\n'
            '[[hosts]]\nid = "ext-boss"\nlabel = "Boss私有机"\nssh = "u@203.0.113.21"\nstandalone = true\nshare = "private"\nowner = "boss"\nusers = ["boss"]\nlease_until = "2026-12-03 12:00"\n\n'
            '[[hosts]]\nid = "pub-lease"\nlabel = "公共机"\nssh = "u@192.0.2.30"\nusers = ["carol"]\nlease_until = "2026-12-03 12:00"\n'
        )
        t_due = CF.parse_time("2026-12-03 10:00")
        cfg_map = {h["id"]: h for h in CF.active_hosts()}
        per_host: dict[str, list[str]] = {}
        global_msgs = OV.health(
            [{"id": "ext-c", "label": "Carol私有机", "error": None, "status": {"info": {"started": t_due - 3600}}},
             {"id": "ext-boss", "label": "Boss私有机", "error": None, "status": {"info": {"started": t_due - 3600}}},
             {"id": "pub-lease", "label": "公共机", "error": None, "status": {"info": {"started": t_due - 3600}}}],
            cfg_map, t_due, per_host=per_host,
        )
        self.assertEqual(len(global_msgs), 1, "仅公共机租期提醒进全局 notices，个人私有机绝不进")
        self.assertIn("公共机", global_msgs[0])
        self.assertNotIn("pub-lease", per_host, "公共主机租期提醒不得写进 per_host 推给无权续租的普通成员")
        self.assertTrue(per_host.get("ext-c") and per_host.get("ext-boss"))
        pushed: list[tuple] = []
        with mock.patch.object(SV, "notify", side_effect=lambda msgs, to=None, cat=None: pushed.append((tuple(to or ()), msgs, cat))):
            SV.push_host_users(per_host)
        by_to = {to: msgs for to, msgs, _ in pushed}
        self.assertIn(("carol",), by_to)
        self.assertIn(("boss",), by_to)
        # 5b. 公共主机上普通用户项目的缺文件任务告警绝不进全局 notices / notice_groups，改为经 per_user 定向推给项目主人
        PJ.put_config("p-carol", 'id = "p-carol"\n', owner="carol")
        per_user: dict[str, list[str]] = {}
        miss_msgs = OV.health(
            [{"id": "pub-lease", "label": "公共机", "error": None, "status": {
                "info": {"started": t_due - 3600},
                "waiting": [{"name": "carol-secret-train", "project": "p-carol", "miss": True, "why": "缺少 /data/carol/private/model.pt"}],
            }}],
            cfg_map, t_due + 10, per_host={}, per_user=per_user,
        )
        self.assertFalse(any("carol-secret-train" in m for m in miss_msgs), miss_msgs)
        self.assertEqual(list(per_user), ["carol"])
        self.assertTrue(any("carol-secret-train" in m for m in per_user["carol"]))
        pushed_u: list[tuple] = []
        with mock.patch.object(SV, "notify", side_effect=lambda msgs, to=None, cat=None: pushed_u.append((tuple(to or ()), msgs, cat))):
            SV.push_host_users({}, per_user)
        self.assertEqual(len(pushed_u), 1)
        self.assertEqual(pushed_u[0][0], ("carol",))
        va_miss = U.view(boss, {
            "generated": T0, "lan": {"ok": True},
            "hosts": [{"id": "pub-lease", "label": "公共机", "status": {
                "waiting": [{"name": "carol-secret-train", "project": "p-carol", "miss": True, "why": "缺少 /data/carol/private/model.pt"}],
            }}],
            "projects": [],
            "notices": ["公共机 掉线", "公共机 的 carol-secret-train 缺少 /data/carol/private/model.pt"],
            "notice_groups": {"host_lease": ["公共机 掉线", "公共机 的 carol-secret-train 缺少 /data/carol/private/model.pt"]},
            "user_notices": per_user,
        })
        self.assertEqual(va_miss["notices"], ["公共机 掉线"])
        self.assertNotIn("notice_groups", va_miss)
        self.assertNotIn("user_notices", va_miss)

    def test_view_trims_queue_dur_and_done_without_mutating_snapshot(self):
        """#518：users.view() 仅保留在跑本人任务的 queues[].dur、截留最近 20 条 done，且不原地修改落盘快照对象。"""
        self.admin()
        boss = U.Ident("boss", "admin", U.ROLE_SCOPES["admin"], "session", "k")
        fixtures.add_account("amy", "user", "boss", t=T0)
        amy = U.Ident("amy", "user", frozenset({"read"}), "session", "k")
        # 构造 25 条本人 done + 10 条他人 done，以及包含非在跑任务的大 dur 字典
        raw_done = [{"project": "my-proj", "name": f"j{i}", "t1": int(T0) + i} for i in range(25)]
        raw_done += [{"project": "other-proj", "name": f"o{i}", "t1": int(T0) + 100 + i} for i in range(10)]
        raw_dur = {"run_now": 12.5, "old_done": 30.0, "queued_1": 45.0}
        snap = {
            "generated": T0, "lan": {"ok": True},
            "projects": [{"id": "my-proj"}],
            "hosts": [{
                "id": "h1",
                "done": raw_done,
                "status": {
                    "running": [{"project": "my-proj", "name": "run_now", "gpus": ["G0"]}],
                    "queues": [{"project": "my-proj", "root": "/r", "jobs": "j.txt", "dur": dict(raw_dur)}],
                    "offers": [{"project": "my-proj"}],
                    "shared_room": {"cards": [[0, int(T0), 40960, 0]], "jobs": [[int(T0) + 60, None, "secret-tag"]], "tags": {"secret-tag": 1}},
                    "reg_idle": {"k": {"since": int(T0)}},
                    "dep_miss": [["my-proj", "d1", int(T0)]],
                },
            }],
            "notice_groups": {"host_lease": ["通知"]},
        }
        v_user = U.view(amy, snap, U.Access({"my-proj"}, {"h1"}, {"h1"}))
        h = v_user["hosts"][0]
        self.assertEqual(len(h["done"]), 20)
        self.assertEqual([r["name"] for r in h["done"]], [f"j{i}" for i in range(5, 25)])
        self.assertEqual(h["status"]["queues"][0]["dur"], {"run_now": 12.5})
        for k in ("offers", "reg_idle", "dep_miss", "shared_room"):
            self.assertNotIn(k, h["status"])
        # 原始快照未被原地修改
        self.assertEqual(len(snap["hosts"][0]["done"]), 35)
        self.assertEqual(snap["hosts"][0]["status"]["queues"][0]["dur"], raw_dur)
        self.assertIn("offers", snap["hosts"][0]["status"])
        # 管理员视图同样剔除 notice_groups 与后端内部字段
        v_adm = U.view(boss, snap)
        self.assertNotIn("notice_groups", v_adm)
        for k in ("offers", "reg_idle", "dep_miss", "shared_room"):
            self.assertNotIn(k, v_adm["hosts"][0]["status"])

    def test_admin_pool_vis_550_no_cross_contamination_and_immutable_snap(self):
        """#550：同进程同快照下管理员与普通用户交替调用 view() / view_occ()（正反两序）：
        - 管理员看到公共/算力池主机他人项目明细 + colors + proj_meta，隐藏他人私有主机，日常防打扰边界不变；
        - 普通用户严格脱敏为「他人占用」、绝不含他人项目 ID/标题/任务名/proj_meta；
        - 共享 snap 全程零原地修改。"""
        import copy
        from labmon import config as CF, projects as PJ
        self.admin()
        fixtures.add_account("alice", "user", "boss", t=T0, person="ALICE")
        fixtures.add_account("bob", "user", "boss", t=T0, person="BOB")
        boss = U.Ident("boss", "admin", U.ROLE_SCOPES["admin"], "session", "k-boss")
        alice = U.Ident("alice", "user", frozenset({"read", "project"}), "session", "k-alice")
        bob = U.Ident("bob", "user", frozenset({"read", "project"}), "session", "k-bob")
        PJ.put_config("p-boss", 'id = "p-boss"\ntitle = "老板实验"\n', owner="boss")
        PJ.put_config("p-alice", 'id = "p-alice"\ntitle = "爱丽丝视觉"\n', owner="alice")
        PJ.put_config("p-bob", 'id = "p-bob"\ntitle = "鲍勃语音"\n', owner="bob")
        CF.hosts_file().write_text(
            '[[hosts]]\nid = "pool-1"\nssh = "u@192.0.2.10"\nworker_home = "/data/labmon"\n\n'
            '[[hosts]]\nid = "ext-bob"\nssh = "u@203.0.113.20"\nstandalone = true\nshare = "private"\nowner = "bob"\nusers = ["bob"]\n\n'
            '[pools.a100]\nlabel = "A100 池"\nhosts = ["pool-1"]\nmembers = ["alice", "bob"]\n'
        )
        snap = {
            "generated": T0, "lan": {"ok": True},
            "hosts": [
                {
                    "id": "pool-1", "label": "池机 1", "worker_up": True, "pool_id": "a100",
                    "series": [{"t": T0 - 60, "u": 50}],
                    "done": [
                        {"project": "p-boss", "name": "boss_done", "t1": T0 - 100},
                        {"project": "p-alice", "name": "alice_done", "t1": T0 - 50},
                    ],
                    "status": {
                        "running": [
                            {"project": "p-boss", "name": "boss_run", "gpus": ["G0"], "use": {"vram": 8192}},
                            {"project": "p-alice", "name": "alice_run_secret", "gpus": ["G1"], "use": {"vram": 12288}},
                        ],
                        "waiting": [
                            {"project": "p-bob", "name": "bob_wait_secret", "why": "等卡", "pos": {"rank": 1}},
                        ],
                        "queues": [
                            {"project": "p-alice", "root": "/a", "jobs": "q.txt", "dur": {"alice_run_secret": 12.0, "old": 5.0}},
                        ],
                        "plan": {"lanes": [{"project": "p-bob", "jobs": [{"name": "bob_wait_secret", "t0": T0, "t1": T0 + 60}]}]},
                        "gpu_procs": [
                            {"uuid": "G1", "mb": 12288, "owner": "job", "project": "p-alice", "job": "alice_run_secret"},
                        ],
                        "share": {"use": {"p-boss": 4.0, "p-alice": 8.0, "p-bob": 2.0}, "weight": {"p-boss": 1, "p-alice": 1, "p-bob": 1},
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
            "archived": [{"id": "p-boss"}, {"id": "p-alice"}],
            "colors": {"p-boss": "#111", "p-alice": "#222", "p-bob": "#333"},
            "regs": [
                {"host": "pool-1", "queues": [
                    {"project": "p-boss", "root": "/b", "jobs": "q.txt"},
                    {"project": "p-alice", "root": "/a", "jobs": "q.txt"},
                ]},
                {"host": "ext-bob", "queues": [{"project": "p-bob", "root": "/p", "jobs": "q.txt"}]},
            ],
            "occ": {
                "pool-1": [
                    {"p": "p-boss", "n": "boss_run", "lane": "L1", "t0": T0 - 60, "t1": T0 + 60, "g": [0], "st": "run"},
                    {"p": "p-alice", "n": "alice_run_secret", "lane": "LA", "t0": T0 - 60, "t1": T0 + 60, "g": [1], "st": "run"},
                ],
                "ext-bob": [{"p": "p-bob", "n": "bob_priv_only", "lane": "LB", "t0": T0 - 60, "t1": T0 + 60, "g": [0], "st": "run"}],
            },
            "sched": {
                "cap_min": 30, "hl_h": 24, "use_sum": 14.0,
                "projects": [
                    {"id": "p-boss", "person": "OWNER", "pk": "pk-boss", "pw": 1, "w": 1, "use": 4.0, "cards": 1},
                    {"id": "p-alice", "person": "ALICE", "pk": "pk-alice", "pw": 1, "w": 1, "use": 8.0, "cards": 1},
                    {"id": "p-bob", "person": "BOB", "pk": "pk-bob", "pw": 1, "w": 1, "use": 2.0, "cards": 0, "queued": 1},
                ],
            },
            "pool": {
                "pools": [{"id": "a100", "host_id": "pool:a100", "members": ["alice", "bob"], "queue": {"lists": 2, "claims": {}, "backlog": 0}}],
            },
        }
        orig = copy.deepcopy(snap)

        # 顺序 1：先管理员后普通用户（lite=True 与 lite=False + view_occ）
        va = U.view(boss, snap, lite=True)
        vo_a = U.view_occ(boss, snap, days=7)
        vu = U.view(alice, snap, lite=True)
        vo_u = U.view_occ(alice, snap, days=7)
        # 顺序 2：先普通用户后管理员
        vb = U.view(bob, snap, lite=False)
        va2 = U.view(boss, snap, lite=False)

        # 原始共享 snap 全程零原地修改
        self.assertEqual(snap, orig, "共享 snap 绝不可被 view / view_occ 原地修改")

        # 管理员断言：公共/池主机保留他人细节 + proj_meta + colors，隐藏他人私有主机，日常防打扰边界不变
        for v in (va, va2):
            self.assertNotIn("access", v)
            self.assertEqual([h["id"] for h in v["hosts"]], ["pool-1"])
            self.assertEqual([p["id"] for p in v["projects"]], ["p-boss"])
            self.assertEqual([a["id"] for a in v["archived"]], ["p-boss"])
            self.assertEqual(set(v["colors"]), {"p-boss", "p-alice", "p-bob"})
            self.assertEqual(v["proj_meta"]["p-alice"], {"title": "爱丽丝视觉", "person": "ALICE"})
            self.assertEqual(v["proj_meta"]["p-bob"], {"title": "鲍勃语音", "person": "BOB"})
            self.assertEqual([j["name"] for j in v["hosts"][0]["status"]["running"]], ["boss_run", "alice_run_secret"])
            self.assertEqual([w["name"] for w in v["hosts"][0]["status"]["waiting"]], ["bob_wait_secret"])
            self.assertEqual([p["id"] for p in v["sched"]["projects"]], ["p-boss", "p-alice", "p-bob"])
            self.assertEqual(v["pool"]["pools"][0]["members"], ["alice", "bob"])
            self.assertNotIn("bob_priv_only", json.dumps(v, ensure_ascii=False))
        self.assertEqual(set(vo_a["occ"]), {"pool-1"})
        self.assertEqual([x["n"] for x in vo_a["occ"]["pool-1"]], ["boss_run", "alice_run_secret"])

        # 普通用户 alice 断言：绝对不含他人项目 ID/标题/任务名/proj_meta
        self.assertNotIn("proj_meta", vu)
        self.assertNotIn("proj_meta", vb)
        self.assertEqual([p["id"] for p in vu["sched"]["projects"]], ["p-alice"])
        self.assertNotIn("members", vu["pool"]["pools"][0])
        vu_dump = json.dumps(vu, ensure_ascii=False)
        vo_u_dump = json.dumps(vo_u, ensure_ascii=False)
        for leak in ("p-boss", "老板实验", "boss_run", "boss_done", "p-bob", "鲍勃语音", "bob_wait_secret", "bob_priv_only", "ext-bob", "proj_meta"):
            self.assertNotIn(leak, vu_dump, f"普通用户 view 绝不能泄露 {leak}")
            self.assertNotIn(leak, vo_u_dump, f"普通用户 view_occ 绝不能泄露 {leak}")
        self.assertEqual([x["n"] for x in vo_u["occ"]["pool-1"]], ["他人占用", "alice_run_secret"])

    def test_admin_shared_personal_host_desensitized_and_sched_occ_scope_550(self):
        """#550 复审回归：
        1. 他人显式共享给管理员的个人独立主机（bob-shared）仍按仅本人项目脱敏（hosts / occ / view_occ / regs）；
        2. 仅在他人私有主机运行的项目及 paused.hosts=['ext-priv'] 绝不漏进管理员 sched.projects 与 proj_meta，且扣减私有主机 cards/queued；
        3. lite=True 裁剪 48h occ 后，3-7 天历史中出现在公共/池主机上的他人项目仍保留在 colors 与 proj_meta 中。"""
        from labmon import config as CF, projects as PJ
        self.admin()
        fixtures.add_account("alice", "user", "boss", t=T0, person="ALICE")
        fixtures.add_account("bob", "user", "boss", t=T0, person="BOB")
        boss = U.Ident("boss", "admin", U.ROLE_SCOPES["admin"], "session", "k-boss")
        PJ.put_config("p-boss", 'id = "p-boss"\ntitle = "老板项目"\n', owner="boss")
        PJ.put_config("p-priv", 'id = "p-priv"\ntitle = "纯私有秘密"\n', owner="alice")
        PJ.put_config("p-sh-bob", 'id = "p-sh-bob"\ntitle = "共享私有机秘密"\n', owner="bob")
        PJ.put_config("p-old5d", 'id = "p-old5d"\ntitle = "五天前池项目"\n', owner="alice")
        CF.hosts_file().write_text(
            '[[hosts]]\nid = "pub-1"\nssh = "u@192.0.2.10"\nworker_home = "/data/labmon"\n\n'
            '[[hosts]]\nid = "ext-priv"\nssh = "u@203.0.113.10"\nstandalone = true\nshare = "private"\nowner = "alice"\nusers = ["alice"]\n\n'
            '[[hosts]]\nid = "bob-shared"\nssh = "u@203.0.113.20"\nstandalone = true\nshare = "private"\nowner = "bob"\nusers = ["bob", "boss"]\n',
            encoding="utf-8",
        )
        snap = {
            "generated": T0, "lan": {"ok": True},
            "hosts": [
                {"id": "pub-1", "label": "公共机 1", "worker_up": True, "status": {
                    "running": [{"project": "p-boss", "name": "boss_pub", "gpus": ["G0"]}],
                    # 模拟与私有机共享 worker_home 时公共机 status.share 汇总进来的纯私有项目 p-priv
                    "share": {"use": {"p-boss": 2.0, "p-priv": 5.0}, "weight": {"p-boss": 1, "p-priv": 2},
                              "owner": {"p-boss": "pk-boss", "p-priv": "pk-alice"},
                              "run": [["p-boss", 1.0], ["p-priv", 1.0]], "wait_cap_min": 30, "half_life_h": 24},
                }},
                {"id": "ext-priv", "label": "爱丽丝私有机", "standalone": True, "share": "private", "owner": "alice", "status": {
                    "running": [{"project": "p-priv", "name": "priv_secret_job", "gpus": ["G0"]}],
                    "plan": {"lanes": [{"project": "p-priv", "jobs": [{"name": "priv_q1"}]}]},
                    "share": {"use": {"p-priv": 5.0}, "run": [["p-priv", 1.0]]},
                }},
                {"id": "bob-shared", "label": "鲍勃共享机", "standalone": True, "share": "private", "owner": "bob", "users": ["bob", "boss"], "status": {
                    "running": [
                        {"project": "p-boss", "name": "boss_on_shared", "gpus": ["G0"]},
                        {"project": "p-sh-bob", "name": "bob_shared_secret", "gpus": ["G1"]},
                    ],
                    "share": {"use": {"p-sh-bob": 3.0}, "run": [["p-sh-bob", 1.0]]},
                }},
            ],
            "projects": [
                {"id": "p-boss", "title": "老板项目", "owner": "boss"},
                {"id": "p-priv", "title": "纯私有秘密", "owner": "alice"},
                {"id": "p-sh-bob", "title": "共享私有机秘密", "owner": "bob"},
                {"id": "p-old5d", "title": "五天前池项目", "owner": "alice"},
            ],
            "colors": {"p-boss": "#111", "p-priv": "#222", "p-sh-bob": "#333", "p-old5d": "#444"},
            "regs": [
                {"host": "bob-shared", "queues": [
                    {"project": "p-boss", "root": "/b", "jobs": "q.txt"},
                    {"project": "p-sh-bob", "root": "/secret/bob", "jobs": "q.txt"},
                ]},
            ],
            "occ": {
                "pub-1": [
                    {"p": "p-boss", "n": "boss_pub", "t0": T0 - 60, "t1": T0 + 60, "g": [0], "st": "run"},
                    {"p": "p-old5d", "n": "old5d_job", "t0": T0 - 5 * 86400 - 600, "t1": T0 - 5 * 86400, "g": [0], "st": "done"},
                ],
                "bob-shared": [
                    {"p": "p-boss", "n": "boss_on_shared", "t0": T0 - 60, "t1": T0 + 60, "g": [0], "st": "run"},
                    {"p": "p-sh-bob", "n": "bob_shared_secret", "t0": T0 - 60, "t1": T0 + 60, "g": [1], "st": "run"},
                ],
                "ext-priv": [{"p": "p-priv", "n": "priv_secret_job", "t0": T0 - 60, "t1": T0 + 60, "g": [0], "st": "run"}],
            },
            "sched": {
                "cap_min": 30, "hl_h": 24, "use_sum": 10.0,
                "projects": [
                    {"id": "p-boss", "person": "OWNER", "pk": "pk-boss", "pw": 1, "w": 1, "use": 2.0, "cards": 1, "queued": 0, "waiting": 0,
                     "paused": {"until": T0 + 600, "hosts": ["pub-1", "ext-priv"], "by": {"pub-1": "boss", "ext-priv": "alice"}}},
                    {"id": "p-priv", "person": "ALICE", "pk": "pk-alice", "pw": 1, "w": 1, "use": 5.0, "cards": 1, "queued": 1, "waiting": 0,
                     "paused": {"until": T0 + 600, "hosts": ["ext-priv"]}},
                    {"id": "p-sh-bob", "person": "BOB", "pk": "pk-bob", "pw": 1, "w": 1, "use": 3.0, "cards": 1, "queued": 0, "waiting": 0,
                     "paused": {"until": T0 + 600, "hosts": ["bob-shared"]}},
                ],
            },
        }

        va = U.view(boss, snap, lite=True)
        vo7 = U.view_occ(boss, snap, days=7)

        # 1. bob-shared 对被共享管理员严格脱敏（hosts / occ / view_occ / regs）
        by_id = {h["id"]: h for h in va["hosts"]}
        self.assertEqual(set(by_id), {"pub-1", "bob-shared"})
        sh_blob = json.dumps(by_id["bob-shared"], ensure_ascii=False)
        self.assertIn("boss_on_shared", sh_blob)
        self.assertNotIn("bob_shared_secret", sh_blob)
        self.assertNotIn("p-sh-bob", sh_blob)
        self.assertEqual([x["n"] for x in va["occ"]["bob-shared"]], ["boss_on_shared", "他人占用"])
        self.assertEqual([x["n"] for x in vo7["occ"]["bob-shared"]], ["boss_on_shared", "他人占用"])
        self.assertEqual([q["project"] for q in va["regs"][0]["queues"]], ["p-boss"])

        # 2. sched 排除纯私有/个人共享机项目 p-priv、p-sh-bob，且过滤 paused.hosts 中的 ext-priv；
        #    同时共享 worker_home 的公共机 pub-1.status.share 也不得泄露纯私有项目 p-priv（且不原地改原 snap）
        self.assertEqual([p["id"] for p in va["sched"]["projects"]], ["p-boss"])
        self.assertEqual(va["sched"]["projects"][0]["paused"]["hosts"], ["pub-1"])
        self.assertEqual(va["sched"]["projects"][0]["paused"]["by"], {"pub-1": "boss"})
        pub_share = by_id["pub-1"]["status"]["share"]
        self.assertEqual(pub_share["use"], {"p-boss": 2.0})
        self.assertEqual(pub_share["weight"], {"p-boss": 1})
        self.assertEqual(pub_share["owner"], {"p-boss": "pk-boss"})
        self.assertEqual(pub_share["run"], [["p-boss", 1.0]])
        self.assertIn("p-priv", snap["hosts"][0]["status"]["share"]["use"], "原 snap 不得被原地修改")
        self.assertNotIn("p-priv", va["proj_meta"])
        self.assertNotIn("p-sh-bob", va["proj_meta"])
        self.assertNotIn("p-priv", json.dumps(va, ensure_ascii=False))
        self.assertNotIn("ext-priv", json.dumps(va, ensure_ascii=False))

        # 3. lite=True 裁掉 5 天前 occ 条目后，p-old5d 仍保留在 colors 与 proj_meta 中，切到 7 天按需加载有色有标题
        self.assertEqual([x["n"] for x in va["occ"]["pub-1"]], ["boss_pub"])
        self.assertIn("old5d_job", [x["n"] for x in vo7["occ"]["pub-1"]])
        self.assertEqual(va["colors"].get("p-old5d"), "#444")
        self.assertEqual(va["proj_meta"].get("p-old5d"), {"title": "五天前池项目", "person": "ALICE"})

    def test_view_host_op_projection_and_dual_order_isolation(self):
        """真实上游 overview._host_entry() + overview.health() 构造在途操作主机：普通用户仅见可见算力池主机通用状态，双序调用零串缓存零污染（#562）。"""
        from labmon import overview as O
        from fixtures import fake_op

        hosts_toml = """
[pools.shared]
label = "共有池"
hosts = ["pool-a"]
members = ["alice"]

[[hosts]]
id = "pool-a"
label = "池节点 A"
ssh = "pool-a"
worker_home = "/data/w"

[[hosts]]
id = "other-b"
label = "其他节点 B"
ssh = "other-b"
worker_home = "/data/w"
"""
        (Path(self.tmp.name) / "hosts.toml").write_text(hosts_toml)
        boss = U.Ident("boss", "admin", frozenset({"read", "project", "admin"}), "session", "kb")
        alice = U.Ident("alice", "user", frozenset({"read", "project"}), "session", "ka")
        with mock.patch("labmon.users._read", return_value={"users": {
            "boss": {"role": "admin"},
            "alice": {"role": "user"},
        }}):
            from labmon import config as CF
            hcfg = {h["id"]: h for h in CF.active_hosts()}
            raw = {"pool-a": (None, "ssh 超时"), "other-b": (None, "ssh 超时")}
            sd = Path(self.tmp.name) / "state" / "overview"
            sd.mkdir(parents=True, exist_ok=True)
            entries = [O._host_entry(hcfg[k], raw[k][0], raw[k][1], False, None, sd, T0) for k in ("pool-a", "other-b")]
            with fake_op(["pool-a", "other-b"], kind="swap"):
                O.health(entries, hcfg, T0, fleet_ids=set())
            snap = {
                "generated": T0, "hosts": entries, "projects": [], "archived": [],
                "colors": {}, "regs": [], "occ": {}, "sched": None,
                "disk": None, "fleet": None, "pool": None, "notices": [], "wake": [],
                "lan": {"ok": True}, "server": {"role": "primary"},
            }
            # 序 1：先管理员后普通用户
            va1 = U.view(boss, snap)
            vu1 = U.view(alice, snap)
            # 序 2：先普通用户后管理员
            vu2 = U.view(alice, snap)
            va2 = U.view(boss, snap)

        for va in (va1, va2):
            by_a = {h["id"]: h for h in va["hosts"]}
            self.assertEqual(set(by_a), {"pool-a", "other-b"})
            self.assertEqual((by_a["pool-a"]["op_kind"], by_a["pool-a"]["op_label"]), ("swap", "换人中"))
            self.assertEqual(by_a["pool-a"]["health"]["why"], "正在换人")
        for vu in (vu1, vu2):
            by_u = {h["id"]: h for h in vu["hosts"]}
            self.assertEqual(set(by_u), {"pool-a"})  # 不可见的 other-b 不得泄露
            self.assertEqual((by_u["pool-a"]["op_kind"], by_u["pool-a"]["op_label"]), ("maint", "维护中"))
            self.assertEqual(by_u["pool-a"]["health"]["why"], "维护中")
        # 共享 snap 原对象未被原地修改
        self.assertEqual((snap["hosts"][0]["op_kind"], snap["hosts"][0]["op_label"]), ("swap", "换人中"))
        self.assertEqual(snap["hosts"][0]["health"]["why"], "正在换人")

    def test_pool_queue_privacy_zero_leak_dual_order_and_cli_compat(self):
        """#859：普通用户看他人等待/池排队严格走 _anon_waiting 零泄露白名单（含不可见 est_host 裁剪）、双序防串缓存防原地修改，且不误伤 other_load 与 format_status。"""
        import copy
        from labmon import config as CF
        from labmon import overview as O
        from labmon.worker import cli as WC
        from labmon.worker import pure as WP

        T0 = 1_760_000_000.0
        hosts_toml = """
[pools.a100]
label = "A100 共有池"
hosts = ["h1", "h2"]
members = ["alice", "bob"]
exclusive = true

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
id = "secret-borrow"
label = "隐藏借用机"
ssh = "root@10.0.0.9"
worker_home = "/data/lab/labmon"
"""
        (Path(self.tmp.name) / "hosts.toml").write_text(hosts_toml)
        boss = U.Ident("boss", "admin", frozenset({"read", "project", "admin"}), "session", "kb")
        alice = U.Ident("alice", "user", frozenset({"read", "project"}), "session", "ka")

        secret_tokens = [
            "bob-secret-proj", "bob_secret_job", "/data/bob/ultra-secret",
            "jobs/bob_hidden.txt", "bob_upstream_model_v9", "secret-borrow",
            "bob_blocked_queue",
        ]
        raw_waiting = [
            {"kind": "queue", "project": "bob-secret-proj", "name": "bob_secret_job",
             "root": "/data/bob/ultra-secret", "queue": "jobs/bob_hidden.txt", "link": "bob-secret-proj",
             "gpu_n": 2, "excl": "gpu", "code": "xgpu_wait", "est": {"vram": 40, "ram": 32, "src": "bob_hist"},
             "why": "独占：等 bob-secret-proj/bob_upstream_model_v9 腾空", "since": T0 - 2400, "start": T0 + 600,
             "pos": {"n": 1, "ratio": 0.1, "puse": 0.5, "barrier": True, "behind": ["bob-secret-proj", "bob_upstream_model_v9"]}},
            {"kind": "queue", "project": "bob-secret-proj", "name": None,
             "root": "/data/bob/ultra-secret", "queue": "jobs/bob_blocked_queue.txt",
             "why": "目录不存在：/data/bob/ultra-secret"},
            {"kind": "queue", "project": "alice-proj", "name": "alice_job_1",
             "root": "/data/alice/p1", "queue": "jobs/a.txt", "link": "alice-proj",
             "gpu_n": 1, "code": "vram", "why": "显存不够", "since": T0 - 300, "start": T0 + 1800,
             "pos": {"n": 2, "ratio": 1.2, "barrier": False, "behind": ["bob-secret-proj", "bob_secret_job"]}},
        ]
        pool_items = [
            {**raw_waiting[0], "shared": "a100", "host": None, "est_host": "secret-borrow", "state": "excl", "pool_rank": 1},
            {**raw_waiting[2], "shared": "a100", "host": None, "est_host": "secret-borrow", "state": "vram", "pool_rank": 2},
            {"kind": "queue", "project": "bob-secret-proj", "name": "bob_backlog_secret",
             "root": "/data/bob/ultra-secret", "queue": "jobs/bob_hidden.txt",
             "shared": "a100", "backlog": True, "host": None, "est_host": "h2",
             "gpu_n": 4, "excl": None, "state": "backlog", "why": "等 /data/bob/ultra-secret 待认领",
             "since": None, "start": T0 + 3600, "pos": None, "pool_rank": 3},
        ]
        hcfg = {h["id"]: h for h in CF.active_hosts()}
        pm = CF.pools()
        sd = Path(self.tmp.name) / "state" / "overview"
        sd.mkdir(parents=True, exist_ok=True)
        st1 = {"t": T0, "info": {"gpus": [{"i": 0, "uuid": "G0"}]}, "running": [], "external": [], "gpu_procs": [],
               "waiting": copy.deepcopy(raw_waiting), "queues": [], "todo": [], "overrides": [], "plan": {"t": T0, "lanes": []}}
        h1_e = O._host_entry(hcfg["h1"], {"status": st1}, None, False, None, sd, T0, pool_map=pm)
        h2_e = O._host_entry(hcfg["h2"], {"status": {**st1, "waiting": []}}, None, False, None, sd, T0, pool_map=pm)
        snap = {
            "generated": T0, "hosts": [h1_e, h2_e],
            "projects": [{"id": "alice-proj", "title": "Alice 项目", "owner": "alice"}],
            "archived": [], "colors": {"alice-proj": "#111111", "bob-secret-proj": "#222222"},
            "regs": [], "occ": {}, "sched": None, "disk": None, "fleet": None,
            "pool": {"pools": [{
                "id": "a100", "host_id": "pool:a100", "label": "A100 共有池", "exclusive": True,
                "members": ["alice", "bob"], "member_weights": {}, "shares": [],
                "hosts": [{"id": "h1", "label": "节点 1", "online": True, "gpus": 1, "free_gpus": 0, "running": 0, "queued": 2},
                          {"id": "h2", "label": "节点 2", "online": True, "gpus": 1, "free_gpus": 0, "running": 0, "queued": 0}],
                "online": 2, "total": 2, "gpus": 2, "free_gpus": 0, "running": 0, "queued": 2,
                "queue": {"lists": 2, "claims": {}, "backlog": 1, "items": copy.deepcopy(pool_items)},
            }]},
            "notices": [], "wake": [], "lan": {"ok": True}, "server": {"role": "primary"},
        }
        snap_before = json.dumps(snap, ensure_ascii=False, sort_keys=True)

        with mock.patch("labmon.users._read", return_value={"users": {"boss": {"role": "admin"}, "alice": {"role": "user"}, "bob": {"role": "user"}}}), \
             mock.patch("labmon.users.owner_of", side_effect=lambda p, *_: "alice" if p == "alice-proj" else ("bob" if p == "bob-secret-proj" else None)), \
             mock.patch("labmon.projects.registered", return_value={"alice-proj": {}, "bob-secret-proj": {}}):
            # 同进程双序调用：先管理员后普通用户，再先普通用户后管理员
            va1 = U.view(boss, snap)
            vu1 = U.view(alice, snap)
            vu2 = U.view(alice, snap)
            va2 = U.view(boss, snap)

        # 1. 原始共享 snap 零原地修改
        self.assertEqual(json.dumps(snap, ensure_ascii=False, sort_keys=True), snap_before)

        # 2. 管理员全量明细（且 colors/proj_meta 自动覆盖仅排队项目 bob-secret-proj）
        for va in (va1, va2):
            pitems = va["pool"]["pools"][0]["queue"]["items"]
            self.assertEqual([x["name"] for x in pitems], ["bob_secret_job", "alice_job_1", "bob_backlog_secret"])
            self.assertEqual(pitems[0]["est_host"], "secret-borrow")
            self.assertIn("bob-secret-proj", va["colors"])
            self.assertIn("bob-secret-proj", va["proj_meta"])

        # 3. 普通用户严苛零泄露断言（整个 JSON 序列化后不含任何他人敏感词与不可见主机名）
        for vu in (vu1, vu2):
            blob = json.dumps(vu, ensure_ascii=False)
            for tok in secret_tokens:
                self.assertNotIn(tok, blob, f"普通用户视图泄露了敏感串：{tok}")
            self.assertNotIn("bob_backlog_secret", blob)
            # status.waiting：他人任务匿名占位 + 本人任务保留完整明细 + 他人队列级受阻（name=None）被丢弃
            ws = vu["hosts"][0]["status"]["waiting"]
            self.assertEqual(len(ws), 2)
            self.assertEqual((ws[0]["other"], ws[0]["name"], ws[0]["project"], ws[0]["gpu_n"], ws[0]["excl"], ws[0]["state"], ws[0]["pos"]),
                             (True, None, None, 2, "gpu", "excl", {"n": 1, "barrier": True}))
            self.assertEqual((ws[1]["name"], ws[1]["pos"]["behind"]), ("alice_job_1", [None, "他人任务"]))
            # pool.queue.items：3 条都在，本人 1 条 + 他人匿名 2 条，不可见 est_host secret-borrow 均被裁为 None，可见 h2 保留
            pitems = vu["pool"]["pools"][0]["queue"]["items"]
            self.assertEqual(len(pitems), 3)
            self.assertTrue(pitems[0]["other"] and "est_host" not in pitems[0])
            self.assertEqual((pitems[1]["name"], pitems[1].get("est_host")), ("alice_job_1", None))
            self.assertEqual((pitems[2]["other"], pitems[2]["gpu_n"], pitems[2]["est_host"], pitems[2]["state"]),
                             (True, 4, "h2", "backlog"))

            # 4. other_load 与 format_status 不被 other=True 匿名等待行误伤或重复计数
            st_u = vu["hosts"][0]["status"]
            ol_orig = WP.other_load(st1, {"alice-proj"})
            ol_view = WP.other_load(st_u, {"alice-proj"})
            self.assertEqual(ol_view["queued"], ol_orig["queued"])
            txt = WC.format_status(st_u, up=True, pid=100, projects={"alice-proj"}, now=T0)
            self.assertIn("alice_job_1", txt)
            self.assertNotIn("None", txt)
            self.assertNotIn("bob_secret_job", txt)

        # 5. 旧版 worker（waiting 未写 shared）自动按 shared_lists 推断 shared；不可见池 id 在匿名行中收紧为 True 不泄露
        st_infer = {
            "t": T0, "info": {"gpus": []}, "running": [], "external": [], "gpu_procs": [],
            "shared_lists": [
                {"root": "/data/bob/ultra-secret", "jobs": "jobs/vis.txt", "project": "bob-secret-proj", "pool": "a100"},
                {"root": "/data/bob/ultra-secret", "jobs": "jobs/hid.txt", "project": "bob-secret-proj", "pool": "secret-pool-id"},
            ],
            "waiting": [
                {"kind": "queue", "project": "bob-secret-proj", "name": "j_vis", "root": "/data/bob/ultra-secret", "queue": "jobs/vis.txt",
                 "gpu_n": 1, "why": "显存不够", "since": T0 - 60, "pos": {"n": 1, "barrier": False}},
                {"kind": "queue", "project": "bob-secret-proj", "name": "j_hid", "root": "/data/bob/ultra-secret", "queue": "jobs/hid.txt",
                 "gpu_n": 1, "why": "显存不够", "since": T0 - 30, "pos": {"n": 2, "barrier": False}},
            ],
            "queues": [], "todo": [], "overrides": [], "plan": {"t": T0, "lanes": []},
        }
        cleaned_u = U._clean_host({"id": "b_aid", "status": st_infer}, {"alice-proj"}, admin=False, vis_hosts={"h1", "b_aid"}, vis_pools={"a100"})
        w_u = cleaned_u["status"]["waiting"]
        self.assertEqual(w_u[0]["shared"], "a100")
        self.assertIs(w_u[1]["shared"], True)
        self.assertNotIn("secret-pool-id", json.dumps(cleaned_u, ensure_ascii=False))

        # 6. 池排队截断（items_total=3000, items_truncated=True）对普通池成员原样透传纯数字总数，同时继续保持零泄露与不可见池裁剪
        from labmon import pool as PO
        snap_trunc_pool = copy.deepcopy(snap["pool"])
        snap_trunc_pool["pools"][0]["queue"]["items_total"] = 3000
        snap_trunc_pool["pools"][0]["queue"]["items_truncated"] = True
        with mock.patch("labmon.users._read", return_value={"users": {"alice": {"role": "user"}, "bob": {"role": "user"}}}), \
             mock.patch("labmon.users.owner_of", side_effect=lambda p, *_: "alice" if p == "alice-proj" else "bob"), \
             mock.patch("labmon.projects.registered", return_value={"alice-proj": {}, "bob-secret-proj": {}}):
            ps_u = PO.summary(snap_trunc_pool, alice)
        pq_u = ps_u["pools"][0]["queue"]
        self.assertEqual((pq_u["items_total"], pq_u["items_truncated"], len(pq_u["items"])), (3000, True, 3))
        blob_p = json.dumps(ps_u, ensure_ascii=False)
        for tok in secret_tokens:
            self.assertNotIn(tok, blob_p)

        # 7. _anon_waiting 保留 stale=True 标记且零泄露；collect._normalize_overview_waiting 对旧快照非原地补齐 state/gpu_n
        from labmon import collect as C
        anon_stale = U._anon_waiting({**raw_waiting[0], "stale": True}, vis_hosts={"h1"}, vis_pools={"a100"})
        self.assertIs(anon_stale.get("stale"), True)
        self.assertNotIn("bob_secret_job", json.dumps(anon_stale, ensure_ascii=False))
        legacy_snap = {"hosts": [{"id": "h1", "status": {"waiting": [
            {"kind": "queue", "project": "alice-proj", "name": "old_w", "why": "要 2 张 GPU，显存不够", "pos": {"n": 1}},
        ]}}]}
        norm_snap = C._normalize_overview_waiting(legacy_snap)
        self.assertNotIn("state", legacy_snap["hosts"][0]["status"]["waiting"][0])
        nw0 = norm_snap["hosts"][0]["status"]["waiting"][0]
        self.assertEqual((nw0["state"], nw0["gpu_n"]), ("vram", 2))


if __name__ == "__main__":
    unittest.main()

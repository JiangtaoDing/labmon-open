"""通知推到手机的离线测试（#159）：service.notify 的推送后端（Bark、ntfy）打桩，不连真服务、不弹真通知。

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import ROOT  # noqa: E402,F401

from labmon import push as P  # noqa: E402
from labmon import service as S  # noqa: E402
from labmon.config import ConfigError  # noqa: E402
from labmon import lease as LS  # noqa: E402
from labmon.__main__ import main  # noqa: E402

ENC_KEY = "0123456789abcdef"                         # 测试用的 16 位加密密钥（不是谁的真密钥）


class _Resp:
    def __init__(self, body: bytes = b'{"code":200,"message":"success"}', status: int = 200):
        self.body, self.status = body, status

    def read(self):
        return self.body

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class NotifyBase(unittest.TestCase):
    """推送配置写在临时目录；去掉 LABMON_NO_NOTIFY；弹窗与推送请求打桩，记下发了什么。"""

    REAL_USERS = False

    def setUp(self):
        from labmon import users as U
        self.tmp = tempfile.TemporaryDirectory()
        self.conf = Path(self.tmp.name) / "notify.toml"
        env = {k: v for k, v in os.environ.items() if k != "LABMON_NO_NOTIFY"}
        env["LABMON_NOTIFY_CONF"] = str(self.conf)
        self.popups, self.reqs, self.logs = [], [], []
        self.resp = lambda req, timeout: _Resp()
        opener = mock.Mock()
        opener.open.side_effect = self._urlopen
        self.opener = opener
        patches = [
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.object(LS, "primary", return_value=True),
            mock.patch.object(S, "_popup", lambda msgs: self.popups.extend(msgs)),
            mock.patch.object(S, "log", lambda m: self.logs.append(m)),
            mock.patch("urllib.request.urlopen", self._urlopen),
        ]
        if not self.REAL_USERS:
            patches.append(mock.patch.object(U, "admins", return_value=["boss"]))
        self._op_patch = mock.patch.object(P.urllib.request, "build_opener", return_value=opener)
        self.build_opener = self._op_patch.start()
        self.addCleanup(self._op_patch.stop)
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        self.addCleanup(self.tmp.cleanup)

    def _urlopen(self, req, timeout=None):
        self.reqs.append((req, timeout))
        return self.resp(req, timeout)

    def write(self, text: str, mode: int = 0o600, user: str = "boss") -> Path:
        p = S.user_push_file(user)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)
        os.chmod(p, mode)
        return p

    def send(self, msgs):
        th = S.notify(msgs)
        if th is not None:
            th.join(5)
        return th


class NotifyTest(NotifyBase):
    def test_no_config_only_popup(self):
        # 管理员没配个人推送：只弹窗，不推
        self.assertIsNone(self.send(["a 掉线"]))
        self.assertEqual(self.popups, ["a 掉线"])
        self.assertEqual(self.reqs, [])

    def test_legacy_global_notify_toml_is_ignored(self):
        # 即使存在旧的全局 notify.toml，看板服务也不再读取（#405 单一配置源）
        self.conf.write_text('push = "bark"\n[bark]\nkey = "LEGACY"\n')
        os.chmod(self.conf, 0o600)
        self.assertIsNone(self.send(["a 掉线"]))
        self.assertEqual(self.popups, ["a 掉线"])
        self.assertEqual(self.reqs, [])

    def test_notify_dir_env_override(self):
        alt = Path(self.tmp.name) / "alt_cfg"
        with mock.patch.dict(os.environ, {"LABMON_NOTIFY_DIR": str(alt)}):
            self.assertEqual(S.user_push_file("Boss"), alt / "notify.d" / "boss.toml")
            self.assertEqual(S.cn_holidays_file(), alt / "cn_holidays.toml")

    def test_no_notify_env_sends_nothing(self):
        # LABMON_NO_NOTIFY 一并管推送：弹窗、推送都不发
        self.write('push = "bark"\n[bark]\nkey = "K"\n')
        with mock.patch.dict(os.environ, {"LABMON_NO_NOTIFY": "1"}):
            self.assertIsNone(S.notify(["a 掉线"]))
        self.assertEqual((self.popups, self.reqs), ([], []))

    def test_empty_sends_nothing(self):
        self.write('push = "bark"\n[bark]\nkey = "K"\n')
        self.assertIsNone(S.notify([]))
        self.assertEqual((self.popups, self.reqs), ([], []))

    def test_bark_plain(self):
        self.write('push = "bark"\n[bark]\nkey = "DEVKEY"\n')
        self.send(["a 掉线", "b 恢复"])
        self.assertEqual(self.popups, ["a 掉线", "b 恢复"])             # 配了推送照样弹窗
        self.assertEqual(len(self.reqs), 2)                              # 一条消息一次推送
        req, timeout = self.reqs[0]
        self.assertEqual(req.full_url, "https://api.day.app/push")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(timeout, P.TIMEOUT_S)
        body = json.loads(req.data)
        self.assertEqual(body, {"device_key": "DEVKEY", "title": "labmon", "body": "a 掉线", "group": "labmon"})
        self.assertEqual(json.loads(self.reqs[1][0].data)["body"], "b 恢复")
        self.assertEqual(self.logs, [])

    def test_bark_server_override(self):
        # 宿主机上管理员个人配置文件可写自建 Bark 地址
        self.write('push = "bark"\n[bark]\nkey = "K"\nserver = "https://bark.example.org/"\n')
        self.send(["x"])
        self.assertEqual(self.reqs[0][0].full_url, "https://bark.example.org/push")

    def test_bark_encrypted(self):
        # 推送加密：AES-128-CBC 加密参数 JSON，base64 后以表单 ciphertext + iv POST 到 /<设备 key>；用 openssl 解回来核对
        self.write(f'push = "bark"\n[bark]\nkey = "DEVKEY"\nencrypt_key = "{ENC_KEY}"\n')
        self.send(["租期剩 6 小时"])
        req = self.reqs[0][0]
        self.assertEqual(req.full_url, "https://api.day.app/DEVKEY")
        form = urllib.parse.parse_qs(req.data.decode())
        self.assertEqual(set(form), {"ciphertext", "iv"})
        iv = form["iv"][0]
        self.assertEqual(len(iv), 16)
        self.assertNotIn("租期", req.data.decode())
        plain = subprocess.run(["openssl", "enc", "-d", "-aes-128-cbc", "-K", ENC_KEY.encode().hex(), "-iv", iv.encode().hex()],
                               input=base64.b64decode(form["ciphertext"][0]), capture_output=True, check=True).stdout
        self.assertEqual(json.loads(plain), {"title": "labmon", "body": "租期剩 6 小时", "group": "labmon"})
        self.send(["再一条"])                                             # iv 每条随机
        self.assertNotEqual(urllib.parse.parse_qs(self.reqs[1][0].data.decode())["iv"][0], iv)

    def test_ntfy(self):
        self.write('push = "ntfy"\n[ntfy]\ntopic = "labmon-abc"\ntoken = "tk_test"\n')
        self.send(["共享盘快满"])
        req = self.reqs[0][0]
        self.assertEqual(req.full_url, "https://ntfy.sh/")
        self.assertEqual(req.get_header("Authorization"), "Bearer tk_test")
        self.assertEqual(json.loads(req.data), {"topic": "labmon-abc", "title": "labmon", "message": "共享盘快满"})

    def test_ntfy_self_hosted_no_token(self):
        self.write('push = "ntfy"\n[ntfy]\ntopic = "t"\nserver = "https://ntfy.example.org"\n')
        self.send(["x"])
        req = self.reqs[0][0]
        self.assertEqual(req.full_url, "https://ntfy.example.org/")
        self.assertIsNone(req.get_header("Authorization"))

    def test_slow_push_does_not_block(self):
        # 推送卡住（连不上、超时）：notify 马上返回，采集线程不等；之后失败只记一行日志
        gate = threading.Event()

        def stuck(req, timeout):
            gate.wait(5)
            raise TimeoutError("timed out")
        self.resp = stuck
        self.write('push = "ntfy"\n[ntfy]\ntopic = "t"\n')
        t0 = time.monotonic()
        th = S.notify(["a 掉线"])
        self.assertLess(time.monotonic() - t0, 1)
        self.assertTrue(th.is_alive())
        gate.set()
        th.join(5)
        self.assertEqual(len(self.reqs), 1)                              # 不重试
        self.assertEqual(len(self.logs), 1)
        self.assertIn("推送失败", self.logs[0])

    def test_failure_logged_no_retry(self):
        self.resp = lambda req, timeout: _Resp(b'{"code":400,"message":"failed to get device token"}')
        self.write('push = "bark"\n[bark]\nkey = "SECRETKEY"\n')
        self.send(["a", "b"])
        self.assertEqual(len(self.reqs), 2)                              # 每条一次，不重试
        self.assertEqual(len(self.logs), 2)
        self.assertIn("推送失败", self.logs[0])
        self.assertNotIn("SECRETKEY", "".join(self.logs))                 # 日志里不写密钥

    def test_bad_config_still_popup(self):
        # 配错：弹窗照弹、不推，记一行日志说错在哪
        for text, word in (('push = "slack"\n', "push"), ('push = "bark"\n', "key"), ('push = "ntfy"\n[ntfy]\n', "topic"),
                           ('push = "bark"\n[bark]\nkey = "K"\nencrypt_key = "short"\n', "encrypt_key"), ('push = \n', "boss.toml")):
            with self.subTest(text=text):
                self.popups.clear(), self.reqs.clear(), self.logs.clear()
                self.write(text)
                self.assertIsNone(self.send(["a"]))
                self.assertEqual((self.popups, self.reqs), (["a"], []))
                self.assertEqual(len(self.logs), 1)
                self.assertIn(word, self.logs[0])

    def test_no_push_key_only_popup(self):
        # 文件在、没写 push（比如两段都写好了还没选）：只弹窗
        self.write('[bark]\nkey = "K"\n')
        self.assertIsNone(self.send(["a"]))
        self.assertEqual((self.popups, self.reqs, self.logs), (["a"], [], []))

    def test_notify_recipient_dedup_case_insensitive(self):
        """notify(to=...) 按账号名大小写不敏感与去空白去重，只推 1 条（#486）。"""
        self.write('push = "ntfy"\n[ntfy]\ntopic = "alice-topic"\n', user="alice")
        th = S.notify(["重复收件人测试"], to=["Alice", "alice", " ALICE ", "", "  "])
        if th:
            th.join(5)
        self.assertEqual(len(self.reqs), 1)
        self.assertEqual(json.loads(self.reqs[0][0].data)["topic"], "alice-topic")


class PersonalNotifyTest(NotifyBase):
    def test_personal_push_rejects_unknown_server_and_malformed_kind(self):
        for who in ("amy", "boss"):
            for form in ({"push": {"bad": "secret"}},
                         {"push": "ntfy", "ntfy": {"topic": "secret", "server": "http://127.0.0.1:9000"}}):
                with self.assertRaises(ConfigError) as cm:
                    S.set_user_push(who, form)
                self.assertNotIn("secret", str(cm.exception))
            self.assertFalse(S.user_push_file(who).exists())
        self.build_opener.assert_not_called()

    def test_admin_self_hosted_server_allowlist_and_ssrf_boundary(self):
        # 宿主机上管理员配置文件声明自建 ntfy 地址（如旧 notify.toml 迁移而来）
        self.write('push = "ntfy"\n[ntfy]\ntopic = "boss-t"\nserver = "https://ntfy.example.org"\n', user="boss")
        # 管理员自己可正常读取与改 mute/keep_credentials，且保留 personal=True 防重定向
        cur = S.user_push("boss")
        self.assertEqual(cur["server"], "https://ntfy.example.org")
        self.assertTrue(cur.get("personal"))
        S.set_user_push("boss", {"mute": ["service"]})
        self.assertEqual(S.user_push("boss")["server"], "https://ntfy.example.org")
        # 普通用户同渠道可使用管理员自建地址，但跨渠道或内网地址仍被拦截
        S.set_user_push("amy", {"push": "ntfy", "ntfy": {"topic": "amy-t", "server": "https://ntfy.example.org"}})
        self.assertEqual(S.user_push("amy")["server"], "https://ntfy.example.org")
        with self.assertRaises(ConfigError):
            S.set_user_push("amy", {"push": "bark", "bark": {"key": "k", "server": "https://ntfy.example.org"}})
        with self.assertRaises(ConfigError):
            S.set_user_push("amy", {"push": "ntfy", "ntfy": {"topic": "amy-t", "server": "http://127.0.0.1:9000"}})
        # 管理员也不能经网页 API 把地址改成未授权内网地址
        with self.assertRaises(ConfigError):
            S.set_user_push("boss", {"push": "ntfy", "ntfy": {"topic": "boss-t", "server": "http://127.0.0.1:9000"}})

    def test_personal_push_is_private_and_targeted(self):
        form = {"push": "ntfy", "ntfy": {"topic": "topicsecret", "token": "token-secret"}}
        S.set_user_push("amy", form)
        S.set_user_push("bob", {"push": "bark", "bark": {"key": "other"}})
        self.assertEqual(S.user_push_file("amy").stat().st_mode & 0o777, 0o600)
        self.assertNotIn("topicsecret", str(S.push_view("amy")))
        self.assertNotIn("token-secret", str(S.push_view("amy")))
        S.notify(["一条消息"], to=["amy"]).join(5)
        self.assertEqual([r.full_url for r, _ in self.reqs], ["https://ntfy.sh/"])
        self.assertEqual(json.loads(self.reqs[0][0].data)["topic"], "topicsecret")
        self.assertEqual(self.popups, [])
        self.assertIsInstance(self.build_opener.call_args.args[0](), P.urllib.request.HTTPRedirectHandler)
        self.assertIsNone(self.build_opener.call_args.args[0]().redirect_request(None, None, None, None, None, None))

    def test_admin_target_is_not_pushed_twice(self):
        from labmon import users as U
        S.set_user_push("boss1", {"push": "bark", "bark": {"key": "same"}})
        S.set_user_push("boss2", {"push": "bark", "bark": {"key": "same"}})
        with mock.patch.object(U, "admins", return_value=["boss1", "boss2"]):
            self.send(["一条消息"])
        self.assertEqual(len(self.reqs), 1)

    def test_mute_validation_and_roundtrip(self):
        # 未知类别或非列表拒绝落盘
        for bad in ("host_lease", ["unknown_cat"], [123]):
            with self.assertRaises(ConfigError):
                S.set_user_push("amy", {"push": "ntfy", "ntfy": {"topic": "t1"}, "mute": bad})
        self.assertFalse(S.user_push_file("amy").exists())
        # 合法 mute 归一化并可读写往返
        S.set_user_push("amy", {"push": "ntfy", "ntfy": {"topic": "secret-topic-99", "token": "tk-secret-1"}, "mute": ["host_lease", "host_lease"]})
        self.assertEqual(S.user_push("amy")["mute"], ["host_lease"])
        v_user = S.push_view("amy", admin=False)
        v_admin = S.push_view("amy", admin=True)
        self.assertEqual(v_user["mute"], ["host_lease"])
        self.assertEqual([c["id"] for c in v_user["cats"]], ["project_alert", "host_lease", "session_action"])
        self.assertEqual([c["id"] for c in v_admin["cats"]], ["project_alert", "host_lease", "session_action", "fleet_ops", "service"])
        self.assertNotIn("secret-topic-99", str(v_user))
        self.assertNotIn("tk-secret-1", str(v_user))

    def test_update_mute_only_keeps_credentials(self):
        # 未配推送时仅改 mute 拒绝
        with self.assertRaises(ConfigError):
            S.set_user_push("amy", {"mute": ["host_lease"]})
        # 先保存带加密密钥的 Bark 配置
        S.set_user_push("amy", {"push": "bark", "bark": {"key": "DEVKEY999", "encrypt_key": ENC_KEY}})
        # 仅改 mute：旧 key 与 encrypt_key 完整保留，且 push_view 不暴露原文
        msg = S.set_user_push("amy", {"mute": ["project_alert"]})
        self.assertIn("测试推送", msg)
        cur = S.user_push("amy")
        self.assertEqual(cur["key"], "DEVKEY999")
        self.assertEqual(cur["encrypt_key"], ENC_KEY)
        self.assertEqual(cur["mute"], ["project_alert"])
        # 同渠道 keep_credentials=True 留空 key 但更换 encrypt_key
        S.set_user_push("amy", {"push": "bark", "keep_credentials": True, "bark": {"encrypt_key": "fedcba9876543210"}, "mute": []})
        cur2 = S.user_push("amy")
        self.assertEqual(cur2["key"], "DEVKEY999")
        self.assertEqual(cur2["encrypt_key"], "fedcba9876543210")
        self.assertEqual(cur2["mute"], [])
        self.assertNotIn("DEVKEY999", str(S.push_view("amy")))
        self.assertNotIn("fedcba9876543210", str(S.push_view("amy")))

    def test_notify_filters_by_category_and_test_push_bypasses(self):
        from labmon import users as U
        S.set_user_push("amy", {"push": "ntfy", "ntfy": {"topic": "amy-t"}, "mute": ["host_lease"]})
        S.set_user_push("boss", {"push": "ntfy", "ntfy": {"topic": "boss-t"}, "mute": ["fleet_ops", "service"]})
        # amy 关闭了 host_lease，收不到 host_lease，但照收 project_alert
        self.assertIsNone(S.notify(["主机 g1 掉线"], to=["amy"], cat="host_lease"))
        self.assertEqual(self.reqs, [])
        S.notify(["项目 p1 磁盘告警"], to=["amy"], cat="project_alert").join(5)
        self.assertEqual(len(self.reqs), 1)
        self.assertEqual(json.loads(self.reqs[0][0].data)["message"], "项目 p1 磁盘告警")
        # boss 关闭了 fleet_ops 和 service，收不到这两类，但照收 host_lease
        self.reqs.clear()
        with mock.patch.object(U, "admins", return_value=["boss"]):
            self.assertIsNone(S.notify(["续租完成"], cat="fleet_ops"))
            self.assertIsNone(S.notify(["宿主机待重启"], cat="service"))
            self.assertEqual(self.reqs, [])
            S.notify(["srv-a 租期剩 6 小时"], cat="host_lease").join(5)
        self.assertEqual(len(self.reqs), 1)
        self.assertEqual(json.loads(self.reqs[0][0].data)["message"], "srv-a 租期剩 6 小时")
        # 即使把全部类别都静音，测试推送 POST /api/push/test 依然正常发出
        self.reqs.clear()
        S.set_user_push("amy", {"mute": ["project_alert", "host_lease", "session_action", "fleet_ops", "service"]})
        out = S.user_push_test("amy")
        self.assertIn("已推到", out)
        self.assertEqual(len(self.reqs), 1)
        self.assertIn("试推", json.loads(self.reqs[0][0].data)["message"])


class AudienceTest(NotifyBase):
    """只推给用户的那份（#142）：工作台一轮的 notices 推，只给实验会话的 wake 不推。"""

    def test_overview_once(self):
        from labmon import serve as SV
        self.write('push = "bark"\n[bark]\nkey = "K"\n')
        snap = {"notices": ["srv-a 掉线"], "wake": [{"key": "borrow:x", "msg": "借到卡了：给会话的", "hosts": ["g1"]}]}
        threads = []
        real = S.notify

        def spy(msgs, **kw):
            th = real(msgs, **kw)
            threads.append(th)
            return th
        with mock.patch.object(SV.O, "collect", lambda projects, **kw: snap), mock.patch.object(SV.O, "relaunch", lambda s: []), \
                mock.patch.object(SV, "notify", spy), mock.patch.object(SV, "log", lambda m: None):
            SV.Overview([]).once()
        for th in threads:
            if th is not None:
                th.join(5)
        self.assertEqual([json.loads(r.data)["body"] for r, _ in self.reqs], ["srv-a 掉线"])


class NotifyTestCommand(NotifyBase):
    """labmon notify test [--user 账号] [文字]：测试指定账号（缺省为唯一管理员）的个人推送配置。"""

    def run_cli(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            rc = main(["notify", "test", *args])
        return rc, out.getvalue()

    def test_ok(self):
        self.write('push = "bark"\n[bark]\nkey = "DEVKEY123456"\nencrypt_key = "' + ENC_KEY + '"\n')
        rc, out = self.run_cli()
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(self.reqs), 1)
        self.assertIn("boss", out)
        self.assertIn("Bark", out)
        self.assertIn("已发出", out)
        self.assertNotIn("DEVKEY123456", out)                           # 密钥打码
        self.assertNotIn(ENC_KEY, out)
        self.assertEqual(len(self.popups), 1)

    def test_custom_text(self):
        self.write('push = "ntfy"\n[ntfy]\ntopic = "t"\n')
        rc, out = self.run_cli("你好")
        self.assertEqual(rc, 0, out)
        self.assertEqual(json.loads(self.reqs[0][0].data)["message"], "你好")

    def test_explicit_user_flag(self):
        self.write('push = "ntfy"\n[ntfy]\ntopic = "amy-t"\n', user="amy")
        rc, out = self.run_cli("--user", "amy", "测试指定账号")
        self.assertEqual(rc, 0, out)
        self.assertIn("amy", out)
        self.assertEqual(json.loads(self.reqs[0][0].data)["topic"], "amy-t")
        self.assertEqual(json.loads(self.reqs[0][0].data)["message"], "测试指定账号")

    def test_multiple_admins_requires_user_flag(self):
        from labmon import users as U
        self.write('push = "ntfy"\n[ntfy]\ntopic = "b2"\n', user="boss2")
        with mock.patch.object(U, "admins", return_value=["boss1", "boss2"]):
            rc, out = self.run_cli()
            self.assertEqual(rc, 1)
            self.assertIn("--user", out)
            self.assertEqual(self.reqs, [])
            rc2, out2 = self.run_cli("--user", "boss2")
            self.assertEqual(rc2, 0, out2)
            self.assertEqual(len(self.reqs), 1)

    def test_no_admin_returns_error(self):
        from labmon import users as U
        with mock.patch.object(U, "admins", return_value=[]):
            rc, out = self.run_cli()
        self.assertEqual(rc, 1)
        self.assertIn("初始化管理员", out)
        self.assertEqual(self.reqs, [])

    def test_not_configured(self):
        rc, out = self.run_cli()
        self.assertEqual(rc, 1)
        self.assertIn("我的账号", out)
        self.assertIn(str(S.user_push_file("boss")), out)
        self.assertEqual(self.reqs, [])
        # 若宿主机仍有旧 notify.toml，给出一次性 mv 迁移提示且不发送
        self.conf.write_text('push = "ntfy"\n[ntfy]\ntopic = "legacy"\n')
        rc2, out2 = self.run_cli()
        self.assertEqual(rc2, 1)
        self.assertIn("chmod 600", out2)
        self.assertIn(str(self.conf), out2)
        self.assertEqual(self.reqs, [])

    def test_bad_config(self):
        self.write('push = "bark"\n')
        rc, out = self.run_cli()
        self.assertEqual(rc, 3)
        self.assertIn("key", out)

    def test_send_failed(self):
        def boom(req, timeout):
            raise OSError("connection refused")
        self.resp = boom
        self.write('push = "ntfy"\n[ntfy]\ntopic = "t"\n')
        rc, out = self.run_cli()
        self.assertEqual(rc, 1)
        self.assertIn("connection refused", out)

    def test_loose_permission_warned(self):
        self.write('push = "ntfy"\n[ntfy]\ntopic = "t"\n', mode=0o644)
        rc, out = self.run_cli()
        self.assertEqual(rc, 0, out)
        self.assertIn("chmod 600", out)

    def test_no_notify_env(self):
        self.write('push = "ntfy"\n[ntfy]\ntopic = "t"\n')
        with mock.patch.dict(os.environ, {"LABMON_NO_NOTIFY": "1"}):
            rc, out = self.run_cli()
        self.assertEqual(rc, 1)
        self.assertIn("LABMON_NO_NOTIFY", out)
        self.assertEqual(self.reqs, [])


def _cn_ts(year: int, month: int, day: int, hour: int, minute: int = 0) -> float:
    from datetime import datetime, timedelta, timezone
    return datetime(year, month, day, hour, minute, tzinfo=timezone(timedelta(hours=8))).timestamp()


class SessionPushRuleTest(NotifyBase):
    """Issue #370：实验会话主动推送规则解析、跨午夜、中国节假日/调休/跨年退化与局部保密钥更新。"""

    def test_session_parse_dump_roundtrip_and_validation(self):
        # 旧配置无 [session] 时 dump 不输出 [session]，不污染 notify.toml
        plain = P.parse({"push": "ntfy", "ntfy": {"topic": "t1"}})
        self.assertNotIn("session", plain)
        self.assertNotIn("[session]", P.dump(plain))
        # 完整 [session] 序列化并回读往返一致
        sess = {
            "projects": ["proj-a", "proj-b", "proj-a"],
            "tz": "Asia/Shanghai",
            "cn_holidays": True,
            "windows": [
                {"days": [5, 1, 2, 3, 4, 1], "start": "18:30", "end": "09:00"},
                {"days": [7, 6], "start": "00:00", "end": "24:00"},
            ],
        }
        parsed = P.parse({"push": "bark", "bark": {"key": "DEVK"}, "session": sess})
        self.assertEqual(parsed["session"]["projects"], ["proj-a", "proj-b"])
        self.assertEqual(parsed["session"]["windows"][0]["days"], [1, 2, 3, 4, 5])
        dumped = P.dump(parsed)
        self.assertIn("[session]", dumped)
        self.assertIn("[[session.windows]]", dumped)
        import tomllib
        reloaded = P.parse(tomllib.loads(dumped))
        self.assertEqual(reloaded["session"], parsed["session"])
        # projects 含 "*" 归一化为 ["*"]
        star = P.parse_session({"projects": ["proj-a", "*"]})
        self.assertEqual(star["projects"], ["*"])
        # 非法配置全部拒绝
        bad_cases = [
            "not-a-dict",
            {"unknown_key": 1},
            {"projects": "proj-a"},
            {"projects": [""]},
            {"tz": "Invalid/NoSuchZone"},
            {"cn_holidays": "yes"},
            {"windows": [{"days": [1], "start": "09:00", "end": "10:00"}] * 9},
            {"windows": [{"days": [], "start": "09:00", "end": "10:00"}]},
            {"windows": [{"days": [True], "start": "09:00", "end": "10:00"}]},
            {"windows": [{"days": [8], "start": "09:00", "end": "10:00"}]},
            {"windows": [{"days": [1], "start": "24:00", "end": "24:00"}]},
            {"windows": [{"days": [1], "start": "09:00", "end": "09:00"}]},
            {"windows": [{"days": [1], "start": "25:00", "end": "10:00"}]},
        ]
        for bad in bad_cases:
            with self.subTest(bad=bad), self.assertRaises(P.ConfError):
                P.parse_session(bad)

    def test_allow_session_overnight_holidays_makeup_and_expiry(self):
        base_conf = {"push": "ntfy", "server": "https://ntfy.sh", "topic": "t1", "mute": []}
        # 1. 未配置通道 / 默认关闭 / 静音 / 项目白名单
        self.assertEqual(P.allow_session(None, "proj-a", now=_cn_ts(2026, 3, 2, 20, 0))["code"], "no_push")
        self.assertEqual(P.allow_session(base_conf, "proj-a", now=_cn_ts(2026, 3, 2, 20, 0))["code"], "disabled")
        conf = {
            **base_conf,
            "session": {
                "projects": ["proj-a"],
                "tz": "Asia/Shanghai",
                "cn_holidays": True,
                "windows": [
                    {"days": [1, 2, 3, 4, 5], "start": "18:30", "end": "09:00"},
                    {"days": [6, 7], "start": "00:00", "end": "24:00"},
                ],
            },
        }
        self.assertEqual(P.allow_session({**conf, "mute": ["session_action"]}, "proj-a", now=_cn_ts(2026, 3, 2, 20, 0))["code"], "muted")
        self.assertEqual(P.allow_session(conf, "proj-b", now=_cn_ts(2026, 3, 2, 20, 0))["code"], "project_not_allowed")

        # 2. 普通工作日白天拦截并给出下次窗口，晚间放行
        r_day = P.allow_session(conf, "proj-a", now=_cn_ts(2026, 3, 2, 14, 0))     # 周一 14:00
        self.assertFalse(r_day["allowed"])
        self.assertEqual(r_day["code"], "outside_window")
        self.assertEqual(r_day["next_window_text"], "今日 18:30")
        self.assertTrue(P.allow_session(conf, "proj-a", now=_cn_ts(2026, 3, 2, 19, 0))["allowed"])

        # 3. 跨午夜按前一天日类型：2026-02-14（周六）是春节调休补班日，前一天 2026-02-13（周五）是普通工作日
        # 周六凌晨 02:00 按前一天周五命中跨午夜尾部 -> 允许
        r_sat_am = P.allow_session(conf, "proj-a", now=_cn_ts(2026, 2, 14, 2, 0))
        self.assertTrue(r_sat_am["allowed"])
        self.assertEqual(r_sat_am["day_kind"], "workday_makeup")
        # 周六白天 10:00 是调休补班日，按工作日计，不命中周末窗口 -> 拦截且下次窗口今日 18:30
        r_sat_day = P.allow_session(conf, "proj-a", now=_cn_ts(2026, 2, 14, 10, 0))
        self.assertFalse(r_sat_day["allowed"])
        self.assertEqual(r_sat_day["next_window_text"], "今日 18:30")
        # 周六晚间 19:00 调休补班日按工作日命中 18:30–09:00 -> 允许
        self.assertTrue(P.allow_session(conf, "proj-a", now=_cn_ts(2026, 2, 14, 19, 0))["allowed"])

        # 4. 中国法定节假日全天允许：2026-10-01（周四国庆节）白天 14:00 -> 允许；关闭 cn_holidays 后拦截
        r_hol = P.allow_session(conf, "proj-a", now=_cn_ts(2026, 10, 1, 14, 0))
        self.assertTrue(r_hol["allowed"])
        self.assertEqual(r_hol["day_kind"], "holiday")
        conf_no_hol = {**conf, "session": {**conf["session"], "cn_holidays": False}}
        self.assertFalse(P.allow_session(conf_no_hol, "proj-a", now=_cn_ts(2026, 10, 1, 14, 0))["allowed"])

        # 5. 前一天是节假日（2026-05-05 周二劳动节）时，次日 2026-05-06（周三）02:00 不触发仅工作日的跨午夜尾部
        conf_wd_only = {**conf, "session": {**conf["session"], "windows": [{"days": [1, 2, 3, 4, 5], "start": "22:00", "end": "06:00"}]}}
        self.assertFalse(P.allow_session(conf_wd_only, "proj-a", now=_cn_ts(2026, 5, 6, 2, 0))["allowed"])

        # 5b. 2027 年国务院放假表校验（国办发明电〔2026〕10号）：春节含 2/13、1/31 补班、端午仅 6/9、中秋仅 9/15
        conf_hol_only = {**conf, "session": {**conf["session"], "windows": []}}
        self.assertTrue(P.allow_session(conf_hol_only, "proj-a", now=_cn_ts(2027, 2, 13, 12, 0))["allowed"])
        self.assertTrue(P.allow_session(conf_hol_only, "proj-a", now=_cn_ts(2027, 6, 9, 12, 0))["allowed"])
        self.assertFalse(P.allow_session(conf_hol_only, "proj-a", now=_cn_ts(2027, 6, 10, 12, 0))["allowed"])
        self.assertTrue(P.allow_session(conf_hol_only, "proj-a", now=_cn_ts(2027, 9, 15, 12, 0))["allowed"])
        self.assertFalse(P.allow_session(conf_hol_only, "proj-a", now=_cn_ts(2027, 9, 16, 12, 0))["allowed"])
        r_2027_makeup = P.allow_session(conf, "proj-a", now=_cn_ts(2027, 1, 31, 14, 0))
        self.assertFalse(r_2027_makeup["allowed"])
        self.assertEqual(r_2027_makeup["day_kind"], "workday_makeup")

        # 6. 跨年超期（2028 年无覆写）：平滑退化为普通星期，并带 expired warning
        r_exp = P.allow_session(conf, "proj-a", now=_cn_ts(2028, 10, 1, 14, 0))    # 2028-10-01 是周日
        self.assertTrue(r_exp["allowed"])                                         # 退化为周日命中周末窗口
        self.assertEqual(r_exp["day_kind"], "weekend")
        self.assertTrue(r_exp["holiday_status"]["expired"])
        self.assertIn("2028", r_exp["holiday_status"]["warning"])

        # 7. 本地 cn_holidays.toml 覆写 2028 年（把 2028-10-01 设为调休补班，把 2028-03-01 周三设为节假日）
        ov = Path(self.tmp.name) / "cn_holidays.toml"
        ov.write_text('[2028]\nholidays = ["2028-03-01..2028-03-02"]\nworkdays = ["2028-10-01"]\n')
        r_ov_hol = P.allow_session(conf, "proj-a", now=_cn_ts(2028, 3, 1, 14, 0), holiday_file=ov)
        self.assertTrue(r_ov_hol["allowed"])
        self.assertEqual(r_ov_hol["day_kind"], "holiday")
        self.assertEqual(r_ov_hol["holiday_status"]["source"], "override")
        self.assertFalse(r_ov_hol["holiday_status"]["expired"])
        r_ov_wd = P.allow_session(conf, "proj-a", now=_cn_ts(2028, 10, 1, 14, 0), holiday_file=ov)
        self.assertFalse(r_ov_wd["allowed"])
        self.assertEqual(r_ov_wd["day_kind"], "workday_makeup")

        # 8. 覆写文件损坏时平滑回退内置表并带告警提示，不崩
        ov.write_text('[bad\n')
        r_bad = P.allow_session(conf, "proj-a", now=_cn_ts(2026, 10, 1, 14, 0), holiday_file=ov)
        self.assertTrue(r_bad["allowed"])
        self.assertIn("回退内置表", r_bad["holiday_status"]["warning"])

    def test_set_user_push_partial_session_preserves_credentials_and_vice_versa(self):
        # 未配通道时仅保存 session 拒绝
        with self.assertRaises(ConfigError):
            S.set_user_push("amy", {"session": {"projects": ["*"], "windows": [{"days": [1], "start": "00:00", "end": "24:00"}]}})
        S.set_user_push("amy", {"push": "bark", "bark": {"key": "SECRET_KEY_1", "encrypt_key": ENC_KEY}})
        sess = {"projects": ["proj-a"], "tz": "Asia/Shanghai", "cn_holidays": True,
                "windows": [{"days": [1, 2, 3, 4, 5], "start": "18:30", "end": "09:00"}]}
        msg = S.set_user_push("amy", {"session": sess})
        self.assertIn("保存", msg)
        cur = S.user_push("amy")
        self.assertEqual(cur["key"], "SECRET_KEY_1")
        self.assertEqual(cur["encrypt_key"], ENC_KEY)
        self.assertEqual(cur["session"], sess)
        # 仅改 mute 或更换密钥不清空已保存的 session
        S.set_user_push("amy", {"mute": ["host_lease"]})
        self.assertEqual(S.user_push("amy")["session"], sess)
        S.set_user_push("amy", {"push": "ntfy", "ntfy": {"topic": "new-topic-secret"}})
        self.assertEqual(S.user_push("amy")["session"], sess)
        view = S.push_view("amy", now=_cn_ts(2026, 3, 2, 14, 0))
        self.assertEqual(view["session"], sess)
        self.assertFalse(view["session_status"]["allowed"])
        self.assertEqual(view["session_status"]["next_window_text"], "今日 18:30")
        self.assertNotIn("new-topic-secret", str(view))


class SessionNotifyAPITest(NotifyBase):
    """Issue #370：POST /api/notify/send、NotifyQuota 限流、接收对象路由、主备拦截、审计隔离与 labmon notify send CLI。"""

    REAL_USERS = True

    def setUp(self):
        super().setUp()
        from labmon import projects as PJ, records as RC, state as ST, users as U
        self.root = Path(self.tmp.name) / "state"
        self.root.mkdir()
        p_st = mock.patch.dict(os.environ, {"LABMON_STATE": str(self.root)})
        p_st.start()
        self.addCleanup(p_st.stop)
        RC._NOTIFY_INFLIGHT.clear()
        self.addCleanup(RC._NOTIFY_INFLIGHT.clear)
        # 初始化账号：管理员 boss1、boss2，普通用户 amy、bob
        with mock.patch("labmon.fleet.registered_people", return_value={"BOSS1": {}, "BOSS2": {}, "AMY": {}, "BOB": {}}):
            c1 = U.add("boss1", "admin", "cli", person="BOSS1")
            U.setup("boss1", c1, "pass12345", "lan", "ua")
            c2 = U.add("boss2", "admin", "boss1", person="BOSS2")
            U.setup("boss2", c2, "pass12345", "lan", "ua")
            c3 = U.add("amy", "user", "boss1", person="AMY")
            U.setup("amy", c3, "pass12345", "lan", "ua")
            c4 = U.add("bob", "user", "boss1", person="BOB")
            U.setup("bob", c4, "pass12345", "lan", "ua")
        # 登记项目：amy 的 proj-amy、bob 的 proj-bob、管理员的 proj-adm
        for pid, owner in (("proj-amy", "amy"), ("proj-bob", "bob"), ("proj-adm", "boss1")):
            PJ.put_config(pid, f'title = "{pid}"\nid = "{pid}"\n', {}, None, owner=owner, by="test", ops=True)
        self.U, self.RC, self.ST = U, RC, ST
        self.always_sess = {"projects": ["*"], "tz": "Asia/Shanghai", "cn_holidays": True,
                            "windows": [{"days": [1, 2, 3, 4, 5, 6, 7], "start": "00:00", "end": "24:00"}]}

    def _ident(self, name: str):
        a = self.U.account(name)
        return self.U.Ident(name, name.lower(), a["role"], frozenset({"project", "read"}), "token")

    def test_recipient_routing_admin_does_not_broadcast_and_user_goes_to_owner(self):
        S.set_user_push("boss1", {"push": "ntfy", "ntfy": {"topic": "boss1-topic"}, "session": self.always_sess})
        S.set_user_push("boss2", {"push": "ntfy", "ntfy": {"topic": "boss2-topic"}, "session": self.always_sess})
        S.set_user_push("amy", {"push": "ntfy", "ntfy": {"topic": "amy-topic"}, "session": self.always_sess})
        # 管理员项目由 boss1 触发：只推给 boss1，不群发 boss2
        r1 = S.send_session_push(self._ident("boss1"), "proj-adm", "需确认下一步实验", now=_cn_ts(2026, 3, 2, 20, 0))
        self.assertTrue(r1["sent"])
        self.assertEqual(r1["to"], "boss1")
        self.assertEqual([json.loads(req.data)["topic"] for req, _ in self.reqs], ["boss1-topic"])
        # 普通用户项目即使管理员触发也推给项目主人 amy
        self.reqs.clear()
        r2 = S.send_session_push(self._ident("boss1"), "proj-amy", "需要输入验证码", now=_cn_ts(2026, 3, 2, 20, 1))
        self.assertTrue(r2["sent"])
        self.assertEqual(r2["to"], "amy")
        self.assertEqual([json.loads(req.data)["topic"] for req, _ in self.reqs], ["amy-topic"])

    def test_suppression_does_not_consume_quota_and_writes_isolated_audit(self):
        S.set_user_push("amy", {"push": "ntfy", "ntfy": {"topic": "amy-secret-topic"},
                                "session": {"projects": ["proj-amy"], "tz": "Asia/Shanghai", "cn_holidays": True,
                                            "windows": [{"days": [1, 2, 3, 4, 5], "start": "18:30", "end": "24:00"}]}})
        S.set_user_push("bob", {"push": "ntfy", "ntfy": {"topic": "bob-secret-topic"}, "session": self.always_sess})
        # 白天 14:00 触发 -> 策略拦截，返回 rc=0, suppressed=True，不发 HTTP，不消耗配额
        r_sup = S.send_session_push(self._ident("amy"), "proj-amy", "白天阻塞", now=_cn_ts(2026, 3, 2, 14, 0))
        self.assertEqual(r_sup["rc"], 0)
        self.assertTrue(r_sup["suppressed"])
        self.assertFalse(r_sup["sent"])
        self.assertEqual(r_sup["code"], "outside_window")
        self.assertEqual(self.reqs, [])
        # 紧接着进入窗口（18:31，距刚才不足 10 分钟但因为刚才被拦截不耗配额）应成功发出
        r_ok = S.send_session_push(self._ident("amy"), "proj-amy", "晚间阻塞", now=_cn_ts(2026, 3, 2, 18, 31))
        self.assertTrue(r_ok["sent"])
        self.assertEqual(len(self.reqs), 1)
        # bob 也发一条用于检验审计隔离
        S.send_session_push(self._ident("bob"), "proj-bob", "bob 的消息", now=_cn_ts(2026, 3, 2, 18, 32))
        # 校验审计：amy 只能看到自己项目的 2 条（1 拦截 + 1 发送），看不到 bob 的，且绝不含推送密钥
        amy_rows = self.RC.records(see=self.U.visible(self._ident("amy")))
        self.assertEqual(len([r for r in amy_rows if r["kind"] == "session_notify"]), 2)
        self.assertTrue(all(r["project"] == "proj-amy" for r in amy_rows if r["kind"] == "session_notify"))
        raw_ev = (self.ST.state_dir() / "events.jsonl").read_text()
        self.assertNotIn("amy-secret-topic", raw_ev)
        self.assertNotIn("bob-secret-topic", raw_ev)

    def test_cooldown_and_daily_quota_user_30_admin_100(self):
        t0 = _cn_ts(2026, 3, 2, 20, 0)
        # 1. 同项目 10 分钟冷却，不同项目互不干扰
        tok1 = self.RC.reserve_session_notify("amy", "proj-amy", admin=False, now=t0)
        self.RC.commit_session_notify("proj-amy", "amy", "amy", sent=True, token=tok1, now=t0)
        with self.assertRaises(self.RC.NotifyQuota) as cm:
            self.RC.reserve_session_notify("amy", "proj-amy", admin=False, now=t0 + 599)
        self.assertIn("10 分钟", str(cm.exception))
        # 另一个项目立刻可发
        tok2 = self.RC.reserve_session_notify("amy", "proj-other", admin=False, now=t0 + 10)
        self.RC.release_session_notify(tok2)
        # 满 10 分钟后同项目放行
        tok3 = self.RC.reserve_session_notify("amy", "proj-amy", admin=False, now=t0 + 600)
        self.RC.release_session_notify(tok3)

        # 2. 普通用户 24 小时上限 30 条（已有 1 条，再补 29 条达 30 条，第 31 条拒）
        for i in range(29):
            ts = t0 + 700 + i * 10
            self.RC.commit_session_notify(f"p-{i}", "amy", "amy", sent=True, now=ts)
        with self.assertRaises(self.RC.NotifyQuota) as cm2:
            self.RC.reserve_session_notify("amy", "p-new", admin=False, now=t0 + 4000)
        self.assertIn("30", str(cm2.exception))

        # 3. 管理员 24 小时上限 100 条（写 100 条，第 101 条拒）
        for i in range(100):
            self.RC.commit_session_notify(f"pa-{i}", "boss1", "boss1", sent=True, now=t0 + i * 10)
        with self.assertRaises(self.RC.NotifyQuota) as cm3:
            self.RC.reserve_session_notify("boss1", "pa-101", admin=True, now=t0 + 2000)
        self.assertIn("100", str(cm3.exception))

    def test_http_api_and_cli_notify_send(self):
        import urllib.request
        from labmon import serve as SV
        self._op_patch.stop()
        with mock.patch.object(SV.Project, "start", lambda self, name: None), \
                mock.patch.object(SV, "log", lambda msg: None):
            srv = SV.Server(("127.0.0.1", 0))
            threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            tok_amy, _ = self.U.token_add("amy", "cli", ["project"])
            tok_boss, _ = self.U.token_add("boss1", "cli", ["project"])
            local_open = urllib.request.build_opener(urllib.request.ProxyHandler({})).open

            def post(path: str, body: dict, tok: str):
                req = urllib.request.Request(
                    base + path,
                    data=json.dumps(body, ensure_ascii=False).encode(),
                    headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}"},
                    method="POST",
                )
                try:
                    with local_open(req, timeout=5) as r:
                        return r.status, json.loads(r.read())
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read())

            sent_calls = []
            with mock.patch.object(P, "one", side_effect=lambda c, m, title="labmon": sent_calls.append((c["topic"], title, m))):
                # 1. 普通用户跨项目越权 -> 403
                code, js = post("/api/notify/send", {"project": "proj-bob", "message": "hi"}, tok_amy)
                self.assertEqual(code, 403)
                # 2. 管理员调用未登记项目 -> 404
                code, js = post("/api/notify/send", {"project": "no-such-proj", "message": "hi"}, tok_boss)
                self.assertEqual(code, 404)
                # 3. amy 未配推送 -> 200 + suppressed: true
                code, js = post("/api/notify/send", {"project": "proj-amy", "message": "需要登录"}, tok_amy)
                self.assertEqual(code, 200)
                self.assertEqual(js["rc"], 0)
                self.assertTrue(js["suppressed"])
                self.assertEqual(sent_calls, [])
                # 4. 配好推送并开启白名单 -> 200 + sent: true
                S.set_user_push("amy", {"push": "ntfy", "ntfy": {"topic": "amy-live"}, "session": self.always_sess})
                code, js = post("/api/notify/send", {"project": "proj-amy", "message": "请确认重跑", "title": "需拍板"}, tok_amy)
                self.assertEqual(code, 200)
                self.assertTrue(js["sent"])
                self.assertEqual(sent_calls, [("amy-live", "需拍板", "请确认重跑")])
                # 5. 同项目 10 分钟内再发 -> 429
                code, js = post("/api/notify/send", {"project": "proj-amy", "message": "再发一条"}, tok_amy)
                self.assertEqual(code, 429)
                self.assertIn("10 分钟", js["error"])
                # 6. 备用看板节点 -> 409 standby
                with mock.patch.object(LS, "primary", return_value=False):
                    code, js = post("/api/notify/send", {"project": "proj-amy", "message": "备用机"}, tok_amy)
                    self.assertEqual(code, 409)
                    self.assertTrue(js.get("standby"))
                # 7. CLI labmon notify send：从 monitor.toml 读项目 id 并走看板接口
                cdir = Path(self.tmp.name) / "cli_proj"
                cdir.mkdir()
                (cdir / "monitor.toml").write_text('title = "A"\nid = "proj-amy"\n')
                cconf = Path(self.tmp.name) / "client.toml"
                cconf.write_text(f'[[servers]]\nurl = "{base}"\n')
                # 关闭 amy 的项目白名单验证 CLI 返回 rc 0 并打出拦截原因
                S.set_user_push("amy", {"session": {**self.always_sess, "projects": []}})
                out = io.StringIO()
                with mock.patch.dict(os.environ, {"LABMON_CLIENT": str(cconf), "LABMON_TOKEN": tok_amy}), \
                        contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                    rc = main(["notify", "send", "请确认数据路径", "-c", str(cdir / "monitor.toml")])
                self.assertEqual(rc, 0, out.getvalue())
                self.assertIn("已按规则拦截", out.getvalue())
                # 8. 通道发送失败 -> HTTP 200 + rc=1（不触发 client 重试，不耗配额）
                S.set_user_push("boss1", {"push": "ntfy", "ntfy": {"topic": "boss1-fail"}, "session": self.always_sess})
                with mock.patch.object(P, "one", side_effect=OSError("boom")):
                    code, js = post("/api/notify/send", {"project": "proj-adm", "message": "失败测试"}, tok_boss)
                self.assertEqual(code, 200)
                self.assertEqual(js["rc"], 1)
                self.assertFalse(js["sent"])
                self.assertFalse(js["suppressed"])
                # 刚才发送失败未消耗冷却配额，立刻重发成功
                code, js = post("/api/notify/send", {"project": "proj-adm", "message": "恢复发送"}, tok_boss)
                self.assertEqual(code, 200)
                self.assertTrue(js["sent"])


if __name__ == "__main__":
    unittest.main()

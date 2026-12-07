"""通知推到手机的离线测试（#159）：service.notify 的推送后端（Bark、ntfy）打桩，不连真服务、不弹真通知。

    python -m unittest discover -s tests -v
"""
from __future__ import annotations

import ast
import base64
import contextlib
import io
import json
import os
import re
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
        from labmon import store as DB, users as U
        self.tmp = tempfile.TemporaryDirectory()
        self.conf = Path(self.tmp.name) / "notify.toml"
        env = {k: v for k, v in os.environ.items() if k != "LABMON_NO_NOTIFY"}
        env["LABMON_NOTIFY_CONF"] = str(self.conf)
        env["LABMON_STATE"] = str(Path(self.tmp.name) / "state")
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
        self.addCleanup(DB.close_all)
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

    def send(self, msgs, cat: str = "host_lease"):
        th = S.notify(msgs, cat=cat)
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
            self.assertIsNone(S.notify(["a 掉线"], cat="host_lease"))
        self.assertEqual((self.popups, self.reqs), ([], []))

    def test_empty_sends_nothing(self):
        self.write('push = "bark"\n[bark]\nkey = "K"\n')
        self.assertIsNone(S.notify([], cat="host_lease"))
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
        self.assertEqual(len(self.logs), 2)                              # 推成功也记一行：账号与正文开头，不带设备 key（#702）
        self.assertIn("boss", self.logs[0])
        self.assertIn("a 掉线", self.logs[0])
        self.assertNotIn("DEVKEY", "".join(self.logs))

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
        self.assertEqual(set(form), {"ciphertext", "iv", "title", "body"})
        self.assertEqual((form["title"], form["body"]), (["labmon"], [P.SEALED]))   # 外层只有不含内容的说明：扩展没解开时显示它，不是 Empty Message（#702）
        iv = form["iv"][0]
        self.assertEqual(len(iv), 16)
        self.assertNotIn("租期", req.data.decode())
        plain = subprocess.run(["openssl", "enc", "-d", "-aes-128-cbc", "-K", ENC_KEY.encode().hex(), "-iv", iv.encode().hex()],
                               input=base64.b64decode(form["ciphertext"][0]), capture_output=True, check=True).stdout
        self.assertEqual(json.loads(plain), {"title": "labmon", "body": "租期剩 6 小时", "group": "labmon"})
        self.send(["再一条"])                                             # iv 每条随机
        self.assertNotEqual(urllib.parse.parse_qs(self.reqs[1][0].data.decode())["iv"][0], iv)

    def test_blank_messages_not_sent(self):
        # 空串、纯空白不弹窗、不推，记一行说是哪个类别、哪里来的（#702）；同一批里有内容的照推
        self.write(f'push = "bark"\n[bark]\nkey = "DEVKEY"\nencrypt_key = "{ENC_KEY}"\n')
        self.assertIsNone(S.notify(["", "  \n "], cat="fleet_ops"))
        self.assertEqual((self.popups, self.reqs), ([], []))
        self.assertEqual(len(self.logs), 1)
        self.assertIn("空推送", self.logs[0])
        self.assertIn("fleet_ops", self.logs[0])
        self.logs.clear()
        self.send(["", "a 掉线\n"])
        self.assertEqual(self.popups, ["a 掉线"])
        self.assertEqual(len(self.reqs), 1)
        conf = P.parse({"push": "bark", "bark": {"key": "K"}})
        with self.assertRaises(ValueError):                              # 推送的汇合处同样不发空的（看门狗、会话推送也走它）
            P.one(conf, " \t")
        self.assertEqual(len(self.reqs), 1)

    def test_long_message_cut_to_fit_apns(self):
        # 太长的截短并注明“详见看板”：加密后连同 bark-server 的外层仍在 APNs 4096 字节以内（#702）；
        # 标题取会话推送允许的最长 80 字，正文全是汉字和换行（JSON 里最占地方）
        long = ("共享盘净增很多，大头在运行目录\n" * 400).strip()
        title = "标" * 80
        for enc in (ENC_KEY, None):
            with self.subTest(encrypted=bool(enc)):
                self.reqs.clear()
                conf = P.parse({"push": "bark", "bark": {"key": "DEVKEY", **({"encrypt_key": enc} if enc else {})}})
                P.one(conf, long, title)
                req = self.reqs[0][0]
                if enc:
                    form = urllib.parse.parse_qs(req.data.decode())
                    iv, ct = form["iv"][0], form["ciphertext"][0]
                    plain = subprocess.run(["openssl", "enc", "-d", "-aes-128-cbc", "-K", ENC_KEY.encode().hex(), "-iv", iv.encode().hex()],
                                           input=base64.b64decode(ct), capture_output=True, check=True).stdout
                    fields = json.loads(plain)
                    aps = {"aps": {"alert": {"title": form["title"][0], "body": form["body"][0]}, "sound": "1107.caf",
                                   "category": "myNotificationCategory", "mutable-content": 1}, "ciphertext": ct, "iv": iv}
                else:
                    fields = json.loads(req.data)
                    aps = {"aps": {"alert": {"title": fields["title"], "body": fields["body"]}, "sound": "1107.caf",
                                   "category": "myNotificationCategory", "mutable-content": 1, "thread-id": "labmon"}, "group": "labmon"}
                self.assertTrue(fields["body"].endswith("…（详见看板）"))
                self.assertTrue(long.startswith(fields["body"][:-len("…（详见看板）")]))
                self.assertLessEqual(len(json.dumps(aps, ensure_ascii=False, separators=(",", ":")).encode()), 4096)
        self.assertEqual(P.body("短的 \n"), "短的")                      # 不长的原样（只去首尾空白）
        self.assertEqual(P.body(P.body(long)), P.body(long))             # 截过的再过一遍不变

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
        th = S.notify(["a 掉线"], cat="host_lease")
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
        th = S.notify(["重复收件人测试"], to=["Alice", "alice", " ALICE ", "", "  "], cat="host_lease")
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
        S.notify(["一条消息"], to=["amy"], cat="host_lease").join(5)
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

    def test_same_channel_key_swap_keeps_secret_server_mute_and_clear_secret(self):
        from labmon import users as U
        # 宿主机上管理员配置了自建 Bark server + 加密密钥 + mute + session
        custom_srv = "https://bark.lab.example/sub"
        sess = {"projects": ["p1"], "tz": "Asia/Shanghai", "cn_holidays": True,
                "windows": [{"days": [1, 2, 3, 4, 5], "start": "18:30", "end": "09:00"}]}
        f = S.user_push_file("boss")
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(P.dump({
            "push": "bark", "server": custom_srv, "key": "OLDKEY111", "encrypt_key": ENC_KEY,
            "mute": ["service"], "session": sess,
        }), encoding="utf-8")
        with mock.patch.object(U, "admins", return_value=["boss"]):
            # 1. 同渠道换新 key、留空加密密钥且不传 server/mute/session：全部保留不清空
            S.set_user_push("boss", {"push": "bark", "keep_credentials": True, "bark": {"key": "NEWKEY222"}})
            cur = S.user_push("boss")
            self.assertEqual(cur["key"], "NEWKEY222")
            self.assertEqual(cur["encrypt_key"], ENC_KEY)
            self.assertEqual(cur["server"], custom_srv)
            self.assertEqual(cur["mute"], ["service"])
            self.assertEqual(cur["session"], sess)
            # 2. 勾选 clear_secret=True 单独清除加密密钥，保留 key、自建 server、mute、session
            S.set_user_push("boss", {"push": "bark", "keep_credentials": True, "clear_secret": True, "bark": {}})
            cur2 = S.user_push("boss")
            self.assertEqual(cur2["key"], "NEWKEY222")
            self.assertIsNone(cur2.get("encrypt_key"))
            self.assertEqual(cur2["server"], custom_srv)
            self.assertEqual(cur2["mute"], ["service"])
            self.assertEqual(cur2["session"], sess)
            v = S.push_view("boss", admin=True)
            self.assertFalse(v["encrypted"])
            self.assertEqual(v["server"], custom_srv)
            # 3. ntfy 同渠道换 topic 保 token，再 clear_secret 清 token
            S.set_user_push("amy", {"push": "ntfy", "ntfy": {"topic": "old-t", "token": "tk-123"}, "mute": ["host_lease"]})
            S.set_user_push("amy", {"push": "ntfy", "keep_credentials": True, "ntfy": {"topic": "new-t"}})
            ac = S.user_push("amy")
            self.assertEqual(ac["topic"], "new-t")
            self.assertEqual(ac["token"], "tk-123")
            self.assertEqual(ac["mute"], ["host_lease"])
            S.set_user_push("amy", {"push": "ntfy", "keep_credentials": True, "clear_secret": True, "ntfy": {"token": "ignored"}})
            ac2 = S.user_push("amy")
            self.assertEqual(ac2["topic"], "new-t")
            self.assertIsNone(ac2.get("token"))
            self.assertEqual(ac2["mute"], ["host_lease"])

    def test_bark_url_normalize_and_reject_mismatched_server(self):
        from labmon import users as U
        # 1. 官方服自动提取完整链接中的设备 key
        S.set_user_push("amy", {"push": "bark", "bark": {"key": "https://api.day.app/AbCdEf123456/测试标题/测试正文?sound=minuet"}})
        self.assertEqual(S.user_push("amy")["key"], "AbCdEf123456")
        self.assertEqual(S.user_push("amy")["server"], "https://api.day.app")
        # 2. 官方服拒绝贴入其他服务器地址、缺 key、/push 路径与含斜杠非 URL
        for bad_key in (
            "https://other-bark.example/AbCdEf123456/test",
            "https://api.day.app/",
            "https://api.day.app/push",
            "api.day.app/AbCdEf123456",
            "AbCdEf123456/正文",
            "AbCd Ef",
        ):
            with self.assertRaises(ConfigError, msg=f"应拒绝非法 Bark key: {bad_key!r}"):
                S.set_user_push("amy", {"push": "bark", "bark": {"key": bad_key}})
        # 3. 管理员自建服（含路径前缀）：同服链接自动提取，官方服链接明确拦截不误提取
        custom_srv = "https://bark.lab.example/sub"
        f = S.user_push_file("boss")
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(P.dump({"push": "bark", "server": custom_srv, "key": "INITKEY"}), encoding="utf-8")
        with mock.patch.object(U, "admins", return_value=["boss"]):
            S.set_user_push("boss", {"push": "bark", "keep_credentials": True,
                                     "bark": {"key": f"{custom_srv}/SelfHostedKey9/hello"}})
            self.assertEqual(S.user_push("boss")["key"], "SelfHostedKey9")
            self.assertEqual(S.user_push("boss")["server"], custom_srv)
            with self.assertRaises(ConfigError) as cm:
                S.set_user_push("boss", {"push": "bark", "keep_credentials": True,
                                         "bark": {"key": "https://api.day.app/WrongServerKey/hello"}})
            self.assertIn(custom_srv, str(cm.exception))

    def test_push_view_session_quota_matches_records_and_include_flag(self):
        from labmon import records as RC
        t0 = _cn_ts(2026, 3, 2, 12, 0)
        # 2 条 24h 内已发送、1 条拦截、1 条失败、1 条超过 24h 的旧发送
        RC.commit_session_notify("p1", "amy", "amy", sent=True, suppressed=False, code="ok", text="m1", now=t0 - 3600)
        RC.commit_session_notify("p2", "amy", "amy", sent=True, suppressed=False, code="ok", text="m2", now=t0 - 600)
        RC.commit_session_notify("p1", "amy", "amy", sent=False, suppressed=True, code="outside_window", text="m3", now=t0 - 300)
        RC.commit_session_notify("p1", "amy", "amy", sent=False, suppressed=False, code="send_failed", text="m4", now=t0 - 120)
        RC.commit_session_notify("p1", "amy", "amy", sent=True, suppressed=False, code="ok", text="old", now=t0 - 90000)
        v_user = S.push_view("amy", admin=False, now=t0)
        self.assertEqual(v_user["session_quota"], {"used": 2, "limit": RC.NOTIFY_DAY_USER})
        self.assertEqual(v_user["session_quota"], RC.session_notify_usage("amy", admin=False, now=t0))
        v_adm = S.push_view("boss", admin=True, now=t0)
        self.assertEqual(v_adm["session_quota"], {"used": 0, "limit": RC.NOTIFY_DAY_ADMIN})
        v_noq = S.push_view("amy", admin=False, now=t0, include_quota=False)
        self.assertNotIn("session_quota", v_noq)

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
        payload = json.loads(self.reqs[0][0].data)
        self.assertEqual(payload["title"], "labmon 试推")
        self.assertIn("已连通", payload["message"])

    def test_split_notice_and_batch_dedup(self):
        """#808：split_notice 按首个中文冒号拆锁屏标题与正文，不拆 ASCII 冒号；单批重复消息只推 1 次。"""
        self.assertEqual(P.split_notice("h1 掉线：10:12 起连不上，租期已到"), ("h1 掉线", "10:12 起连不上，租期已到"))
        self.assertEqual(P.split_notice("10:30 访问 https://example.com 失败"), ("labmon", "10:30 访问 https://example.com 失败"))
        self.assertEqual(P.split_notice("超" * 40 + "：正文"), ("labmon", "超" * 40 + "：正文"))
        self.assertEqual(P.split_notice("第一行\n第二行：正文"), ("labmon", "第一行\n第二行：正文"))
        self.assertEqual(P.split_notice("h1 掉线："), ("labmon", "h1 掉线："))
        self.assertEqual(P.split_notice("   "), ("labmon", ""))
        # 端到端验证 Bark 与 ntfy 均拆出短标题，且同批重复消息去重只发 1 次
        S.set_user_push("amy", {"push": "bark", "bark": {"key": "K1", "encrypt_key": ENC_KEY}})
        S.notify(["h1 掉线：10:12 起连不上", "h1 掉线：10:12 起连不上", ""], to=["amy"], cat="host_lease").join(5)
        self.assertEqual(len(self.reqs), 1)
        form = urllib.parse.parse_qs(self.reqs[0][0].data.decode())
        self.assertEqual((form["title"], form["body"]), (["labmon"], [P.SEALED]))  # 加密外层不泄露标题与正文
        plain = subprocess.run(["openssl", "enc", "-d", "-aes-128-cbc", "-K", ENC_KEY.encode().hex(),
                                "-iv", form["iv"][0].encode().hex()],
                               input=base64.b64decode(form["ciphertext"][0]), capture_output=True, check=True).stdout
        self.assertEqual(json.loads(plain), {"title": "h1 掉线", "body": "10:12 起连不上", "group": "labmon"})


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
        raw_ev = json.dumps(self.RC.records(), ensure_ascii=False)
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


class NotifyMatrixIntegrationTest(NotifyBase):
    """Issue #489：普通成员与管理员全站推送矩阵端到端集成测试（真实上游 fleet.tick / disk.update / overview._notices / serve 入口）。"""

    REAL_USERS = True

    def setUp(self):
        super().setUp()
        from labmon import projects as PJ, users as U
        self.root = Path(self.tmp.name) / "state"
        self.root.mkdir()
        self.hf = Path(self.tmp.name) / "hosts.toml"
        p_env = mock.patch.dict(os.environ, {"LABMON_STATE": str(self.root), "LABMON_HOSTS": str(self.hf)})
        p_env.start()
        self.addCleanup(p_env.stop)
        self.U, self.PJ = U, PJ
        with mock.patch("labmon.fleet.registered_people", return_value={"BOSS1": {}, "BOSS2": {}, "AMY": {}, "BOB": {}}):
            for name, role, by, person in (
                ("boss1", "admin", "cli", "BOSS1"),
                ("boss2", "admin", "boss1", "BOSS2"),
                ("amy", "user", "boss1", "AMY"),
                ("bob", "user", "boss1", "BOB"),
            ):
                code = U.add(name, role, by, person=person)
                U.setup(name, code, "pass12345", "lan", "ua")
        for u in ("boss1", "boss2", "amy", "bob"):
            S.set_user_push(u, {"push": "ntfy", "ntfy": {"topic": f"{u}-topic"}})

    def _sent_topics_msgs(self) -> list[tuple[str, str]]:
        out = []
        for req, _ in self.reqs:
            d = json.loads(req.data)
            out.append((d["topic"], d["message"]))
        return out

    def test_unpooled_fleet_lease_and_link_dedup_and_guard_category(self):
        from labmon import fleet as F, serve as SV
        from fixtures import KA_PROBE, probe_out
        t0 = 1_800_000_000
        # 4 台组内服务器：
        # s_off_mgr: AMY 未入池且 manage=false（不在 active_hosts）
        # s_auto:    BOB 未入池且 member_auto 开启（在 active_hosts）
        # s_pool:    AMY 已入共有算力池
        # s_boss:    BOSS1 管理员本人未入池
        self.hf.write_text(
            '[fleet]\ninterval = 600\nlease_days = 7\nguard_idle_min = 60\nkeepalive_cmd = "bash /fake/ka.sh"\n\n'
            '[[hosts]]\nid = "s_pool"\nlabel = "池机"\nssh = "root@192.0.2.10"\nport = 15010\n\n'
            '[[fleet.servers]]\nid = "s_off_mgr"\nholder = "AMY"\nssh = "root@192.0.2.11"\nport = 15011\npool = "pub"\nmanage = false\n\n'
            '[[fleet.servers]]\nid = "s_auto"\nholder = "BOB"\nssh = "root@192.0.2.12"\nport = 15012\npool = "pub"\n\n'
            '[[fleet.servers]]\nid = "s_pool"\nholder = "AMY"\nssh = "root@192.0.2.10"\nport = 15010\npool = "pub"\n\n'
            '[[fleet.servers]]\nid = "s_boss"\nholder = "BOSS1"\nssh = "root@192.0.2.13"\nport = 15013\npool = "pub"\nmanage = false\n\n'
            '[pools.gpu]\nlabel = "共有池"\nhosts = ["s_pool"]\nmembers = ["*"]\n'
        )
        cfg = F.conf()
        # 1. 常规租期提醒（24h 档）：未入池机按单台定向推给非管理员持有人，已入池与管理员本人不进 per_user
        started = t0 - 6 * 86400 - 6 * 3600
        sts = {sid: {"started": started, "warned": []} for sid in ("s_off_mgr", "s_auto", "s_pool", "s_boss")}
        per_user: dict[str, list[str]] = {}
        admin_msgs = F.lease_notices(cfg, sts, t0, per_user=per_user)
        self.assertEqual(len(admin_msgs), 1)
        self.assertEqual(sorted(per_user), ["amy", "bob"])
        # amy 只收到未入池的 s_off_mgr 1 条（不收到 s_pool，且消息绝不含 BOB / s_auto）
        self.assertEqual(len(per_user["amy"]), 1)
        self.assertIn("s_off_mgr", per_user["amy"][0])
        self.assertNotIn("s_pool", per_user["amy"][0])
        self.assertNotIn("BOB", per_user["amy"][0])
        # bob 收到未入池的 member_auto 机 s_auto 1 条（overview.health 跳过 in_fleet 租期，不重不漏）
        self.assertEqual(len(per_user["bob"]), 1)
        self.assertIn("s_auto", per_user["bob"][0])
        self.assertNotIn("boss1", per_user)

        # 2. 掉线与恢复去重：
        #    - s_off_mgr（未入池 manage=false）：fleet.tick 推给管理员 + 定向推给 amy
        #    - s_auto（未入池 member_auto）：fleet.tick 只推管理员，不进 per_user（避免与 overview.health 重复）
        #    - s_pool（已入池）：fleet.tick 只推管理员，不进 per_user
        F._save_state({sid: {"started": started, "warned": [24, 6]} for sid in ("s_off_mgr", "s_auto", "s_pool", "s_boss")})
        for sid, want_user in (("s_off_mgr", "amy"), ("s_auto", None), ("s_pool", None)):
            g_down, u_down = {}, {}
            F.tick(t0, lambda s: (None, "timeout"), cfg, force=sid, groups=g_down, per_user=u_down)
            F.tick(t0 + 200, lambda s: (None, "timeout"), cfg, force=sid, groups=g_down, per_user=u_down)
            self.assertEqual(len(g_down.get("host_lease") or []), 1)
            if want_user:
                self.assertEqual(list(u_down), [want_user])
                self.assertIn(sid, u_down[want_user][0])
            else:
                self.assertEqual(u_down, {})
            # 恢复连接
            g_up, u_up = {}, {}
            F.tick(t0 + 400, lambda s: (KA_PROBE, None), cfg, force=sid, groups=g_up, per_user=u_up)
            self.assertEqual(len(g_up.get("host_lease") or []), 1)
            if want_user:
                self.assertEqual(list(u_up), [want_user])
                self.assertIn("恢复连接", u_up[want_user][0])
            else:
                self.assertEqual(u_up, {})

        # 3. 保活守护失败拆回 fleet_ops，不再归在 host_lease
        idle_raw = probe_out(clock=t0 + 5000, started=started)
        F._save_state({"s_off_mgr": {"started": started, "warned": [24, 6], "idle_since": t0 + 1000, "last": t0 + 4900}})
        g_guard, u_guard = {}, {}
        ret = F.tick(t0 + 5000, lambda s: (idle_raw, None), cfg, force="s_off_mgr",
                     ssh_fn=lambda s, cmd, input=None, timeout=60: (0, "fail ka.sh 启动失败", ""),
                     groups=g_guard, per_user=u_guard)
        self.assertTrue(any("开保活失败" in m for m in ret))
        self.assertEqual(g_guard.get("host_lease", []), [])
        self.assertEqual(len(g_guard.get("fleet_ops") or []), 1)
        self.assertIn("开保活失败", g_guard["fleet_ops"][0])
        self.assertEqual(u_guard, {})
        # 通过真实 notify_tick 验证：boss1 静音 fleet_ops 后收不到保活守护告警，boss2 正常收到
        S.set_user_push("boss1", {"mute": ["fleet_ops"]})
        threads = []
        orig_notify = S.notify
        with mock.patch.object(S, "notify", side_effect=lambda *a, **kw: (th := orig_notify(*a, **kw), threads.append(th))[0]):
            F.notify_tick(g_guard, u_guard)
        for th in threads:
            if th:
                th.join(5)
        self.assertEqual([t for t, _ in self._sent_topics_msgs()], ["boss2-topic"])
        # serve.Fleet.tick 同样走 notify_tick 分发
        with mock.patch.object(SV.F, "tick", side_effect=lambda **kw: (
            kw["groups"].setdefault("fleet_ops", []).append("保活守护失败测试"),
            kw["per_user"].setdefault("amy", []).append("未入池租期测试"),
            ["保活守护失败测试"],
        )[2]), mock.patch.object(SV, "log", lambda m: None):
            self.reqs.clear()
            threads.clear()
            with mock.patch.object(S, "notify", side_effect=lambda *a, **kw: (th := orig_notify(*a, **kw), threads.append(th))[0]):
                SV.Fleet().tick()
            for th in threads:
                if th:
                    th.join(5)
        sent = self._sent_topics_msgs()
        self.assertIn(("boss2-topic", "保活守护失败测试"), sent)
        self.assertNotIn(("boss1-topic", "保活守护失败测试"), sent)
        self.assertIn(("amy-topic", "未入池租期测试"), sent)

    def test_shared_disk_personal_over_and_burst_alerts(self):
        from labmon import disk as DK, overview as O, serve as SV
        from labmon.state import save_json
        G = 2 ** 30
        t0 = 1_800_000_000
        (self.root / "overview" / "fleet").mkdir(parents=True, exist_ok=True)
        save_json(self.root / "overview" / "fleet" / "people.json", {"AMY": {}, "BOSS1": {}})
        self.hf.write_text('[fleet]\ninterval = 600\n\n[[hosts]]\nid = "h1"\nlabel = "共享机"\nssh = "u@192.0.2.20"\n')
        cfg = {"servers": [], "disk": {}}
        u = lambda b, t, **k: {"b": b * G, "n": 2, "m": t, "age": [b * G, 0, 0, 0, 0], "t": t, "s": 5, **k}
        hosts = lambda free, t: [{"id": "h1", "label": "共享机", "status": {"t": t, "info": {"disk": [{"path": "/r/amy", "free": free, "total": 1000}]}}}]

        # 初始扫描：amy 10 GiB，boss1 10 GiB
        ix0 = {"root": "/r", "host": "h1", "t": t0, "listed": t0, "split": [],
               "units": {"/r/amy/d1": u(10, t0), "/r/boss1/d1": u(10, t0)}}
        DK.absorb("100\n" + json.dumps(ix0), t0)
        DK.set_limit("AMY", 20)
        DK.set_limit("BOSS1", 20)
        pu0: dict[str, list[str]] = {}
        _, m0 = DK.update(hosts(200, t0), t0, cfg, per_user=pu0)
        self.assertEqual((m0, pu0), ([], {}))

        # 1. AMY 与 BOSS1 同时越过个人提醒线（25 > 20）：管理员全局 msgs 为空，仅非管理员 amy 收到 over 提醒
        t1 = t0 + 600
        ix1 = {**ix0, "t": t1, "listed": t1, "units": {"/r/amy/d1": u(25, t1), "/r/boss1/d1": u(25, t1)}}
        DK.absorb("101\n" + json.dumps(ix1), t1)
        pu1: dict[str, list[str]] = {}
        _, m1 = DK.update(hosts(200, t1), t1, cfg, per_user=pu1)
        self.assertEqual(m1, [])
        self.assertEqual(list(pu1), ["amy"])
        self.assertIn("提醒线 20 GiB", pu1["amy"][0])

        # 2. 持续超线下一轮（15 秒后）不重复推送
        pu2: dict[str, list[str]] = {}
        DK.update(hosts(200, t1 + 15), t1 + 15, cfg, per_user=pu2)
        self.assertEqual(pu2, {})

        # 3. 边界抖动：先降到提醒线以下再立刻涨回（< 6 小时冷却），不重复轰炸；满 6 小时后恢复再越线才重新推送
        t2 = t1 + 60
        DK.absorb("102\n" + json.dumps({**ix0, "t": t2, "listed": t2, "units": {"/r/amy/d1": u(15, t2), "/r/boss1/d1": u(15, t2)}}), t2)
        DK.update(hosts(200, t2), t2, cfg, per_user={})
        t3 = t2 + 60
        DK.absorb("103\n" + json.dumps({**ix0, "t": t3, "listed": t3, "units": {"/r/amy/d1": u(25, t3), "/r/boss1/d1": u(25, t3)}}), t3)
        pu3: dict[str, list[str]] = {}
        DK.update(hosts(200, t3), t3, cfg, per_user=pu3)
        self.assertEqual(pu3, {}, "冷却期内边界抖动不得重复推送")

        t4 = t1 + DK.USER_ALERT_COOL_S + 120
        DK.absorb("104\n" + json.dumps({**ix0, "t": t4, "listed": t4, "units": {"/r/amy/d1": u(15, t4), "/r/boss1/d1": u(15, t4)}}), t4)
        DK.update(hosts(200, t4), t4, cfg, per_user={})
        t5 = t4 + 60
        DK.absorb("105\n" + json.dumps({**ix0, "t": t5, "listed": t5, "units": {"/r/amy/d1": u(25, t5), "/r/boss1/d1": u(25, t5)}}), t5)
        pu5: dict[str, list[str]] = {}
        DK.update(hosts(200, t5), t5, cfg, per_user=pu5)
        self.assertEqual(list(pu5), ["amy"])

        # 4. burst 集成（经 overview._notices -> user_notice_groups -> serve.push_host_users）：
        #    AMY 与 BOSS1 24h 各暴涨 +60 GiB（剩余 100 GiB）：管理员在 fleet_ops 收到两条，amy 在 project_alert 收到本人 1 条，boss1 不重复
        t6 = t5 + 3600
        DK.absorb("106\n" + json.dumps({**ix0, "t": t6, "listed": t6, "units": {"/r/amy/d1": u(85, t6), "/r/boss1/d1": u(85, t6)}}), t6)
        groups, user_groups = {}, {}
        O._notices(hosts(100, t6), {"h1": {"id": "h1", "label": "共享机"}}, t6, groups=groups, user_groups=user_groups)
        self.assertTrue(any("AMY 共享盘暴涨：近 24 小时" in m for m in groups.get("fleet_ops") or []))
        self.assertTrue(any("BOSS1 共享盘暴涨：近 24 小时" in m for m in groups.get("fleet_ops") or []))
        self.assertEqual(list((user_groups.get("project_alert") or {}).keys()), ["amy"])
        self.assertIn("AMY 共享盘暴涨：近 24 小时", user_groups["project_alert"]["amy"][0])
        # 端到端推送校验：amy 收到 project_alert（静音后不收）
        threads = []
        orig_notify = S.notify
        with mock.patch.object(S, "notify", side_effect=lambda *a, **kw: (th := orig_notify(*a, **kw), threads.append(th))[0]):
            SV.push_host_users({}, {}, user_groups=user_groups)
        for th in threads:
            if th:
                th.join(5)
        self.assertEqual([t for t, _ in self._sent_topics_msgs()], ["amy-topic"])
        # users.view() 剔除 user_notice_groups，不泄露到前端快照
        ident_boss = self.U.Ident("boss1", "admin", frozenset(self.U.SCOPES), "session", "k")
        v_adm = self.U.view(ident_boss, {"generated": t6, "lan": {"ok": True}, "hosts": [], "projects": [], "user_notice_groups": user_groups})
        self.assertNotIn("user_notice_groups", v_adm)

    def test_public_and_pool_host_on_demand_push(self):
        from labmon import serve as SV
        self.hf.write_text(
            '[[hosts]]\nid = "pub1"\nlabel = "公共机"\nssh = "u@192.0.2.30"\nusers = ["amy", "bob"]\n\n'
            '[[hosts]]\nid = "pool1"\nlabel = "池物理机"\nssh = "u@192.0.2.31"\n\n'
            '[[hosts]]\nid = "priv_bob"\nlabel = "Bob私有机"\nssh = "u@203.0.113.32"\nstandalone = true\nshare = "private"\nowner = "bob"\nusers = ["bob"]\n\n'
            '[pools.gpu]\nlabel = "共有池"\nhosts = ["pool1"]\nmembers = ["*"]\n'
        )
        self.PJ.put_config("p-amy", 'title = "Amy实验"\nid = "p-amy"\n', {}, None, owner="amy", by="test", ops=True)
        self.PJ.put_config("p-bob", 'title = "Bob实验"\nid = "p-bob"\n', {}, None, owner="bob", by="test", ops=True)
        self.PJ.put_config("p-boss", 'title = "Boss实验"\nid = "p-boss"\n', {}, None, owner="boss1", by="test", ops=True)

        # 场景 A：掉线当轮 hosts[].status=None，靠 regs（未完成队列）与 projects[].lanes 精准识别在跑/排队成员
        snap_down = {
            "hosts": [
                {"id": "pub1", "label": "公共机", "error": "timeout", "status": None},
                {"id": "pool1", "label": "池物理机", "error": "timeout", "status": None},
                {"id": "priv_bob", "label": "Bob私有机", "error": "timeout", "status": None},
            ],
            "regs": [
                {"host": "pub1", "queues": [
                    {"project": "p-amy", "empty": False, "sleeping": False},
                    {"project": "p-bob", "empty": True, "sleeping": False},     # bob 已跑完的空队列不算活跃
                    {"project": "p-boss", "empty": False, "sleeping": False},   # 管理员项目走全局 notices，不重推
                ]},
                {"host": "pool1", "queues": [{"project": "p-amy", "empty": False, "sleeping": False}]},
            ],
            "projects": [],
        }
        pushed = []
        with mock.patch.object(SV, "notify", side_effect=lambda msgs, to=None, cat=None: pushed.append((tuple(to or ()), list(msgs), cat))):
            SV.push_host_users({"pub1": ["公共机 掉线"], "pool1": ["池物理机 掉线"], "priv_bob": ["Bob私有机 掉线"]}, snap=snap_down)
        self.assertEqual(pushed, [
            (("amy",), ["公共机 掉线"], "host_lease"),
            (("amy",), ["池物理机 掉线"], "host_lease"),
            (("bob",), ["Bob私有机 掉线"], "host_lease"),
        ])

        # 场景 B：恢复连接时 hosts[].status 有 running/waiting，无活跃任务的公共机与池机不打扰任何人
        snap_up = {
            "hosts": [
                {"id": "pub1", "label": "公共机", "status": {"running": [], "waiting": [], "queues": []}},
                {"id": "pool1", "label": "池物理机", "status": {"running": [{"project": "p-bob", "name": "j1"}], "waiting": [], "queues": []}},
            ],
            "regs": [],
            "projects": [],
        }
        pushed.clear()
        with mock.patch.object(SV, "notify", side_effect=lambda msgs, to=None, cat=None: pushed.append((tuple(to or ()), list(msgs), cat))):
            SV.push_host_users({"pub1": ["公共机 恢复连接"], "pool1": ["池物理机 恢复连接"]}, snap=snap_up)
        self.assertEqual(pushed, [(("bob",), ["池物理机 恢复连接"], "host_lease")])

        # 场景 C（Codex P2 回归）：仅通过 labmon_worker.py slot 运行实验（无 regs 登记、无项目清单车道），
        # 主机连续多轮失联触发掉线时 hosts[].status=None，经 health.json -> host_active_projects 仍精准推给该成员，且 users.view() 不外泄
        from labmon import config as CF, overview as O
        hcfg = {h["id"]: CF.host_defaults(h) for h in CF.active_hosts()}
        t_slot = 1_800_005_000
        # 第 1 轮在线：amy 在 pool1 上仅跑一个 slot 任务（无 queues/regs）
        ha1: dict[str, list[str]] = {}
        O.health([{"id": "pool1", "label": "池物理机", "error": None,
                   "status": {"running": [{"project": "p-amy", "name": "slot-1", "kind": "slot"}], "waiting": [], "queues": []}}],
                 hcfg, t_slot, host_active=ha1)
        self.assertEqual(ha1.get("pool1"), ["p-amy"])
        # 第 2、3 轮连续失联（status=None）：第 3 轮触发掉线，host_active 仍保留掉线前的 ["p-amy"]
        ph_down, ha_down = {}, {}
        O.health([{"id": "pool1", "label": "池物理机", "error": "timeout", "status": None}], hcfg, t_slot + 60, per_host=ph_down, host_active=ha_down)
        self.assertEqual(ph_down, {})
        O.health([{"id": "pool1", "label": "池物理机", "error": "timeout", "status": None}], hcfg, t_slot + 240, per_host=ph_down, host_active=ha_down)
        self.assertEqual(len(ph_down.get("pool1") or []), 1)
        self.assertEqual(ha_down.get("pool1"), ["p-amy"])
        snap_slot_down = {
            "hosts": [{"id": "pool1", "label": "池物理机", "error": "timeout", "status": None}],
            "host_active_projects": ha_down,
            "regs": [],
            "projects": [],
        }
        pushed.clear()
        with mock.patch.object(SV, "notify", side_effect=lambda msgs, to=None, cat=None: pushed.append((tuple(to or ()), list(msgs), cat))):
            SV.push_host_users(ph_down, snap=snap_slot_down)
        self.assertEqual(len(pushed), 1)
        self.assertEqual(pushed[0][0], ("amy",))
        self.assertIn("掉线", pushed[0][1][0])
        ident_boss = self.U.Ident("boss1", "admin", frozenset(self.U.SCOPES), "session", "k")
        v_adm = self.U.view(ident_boss, {"generated": t_slot + 240, "lan": {"ok": True}, **snap_slot_down})
        self.assertNotIn("host_active_projects", v_adm)

    def test_wait_gone_push_grace(self):
        """#669：wait_gone 页面照 15 分钟出，推手机等满 WAIT_GONE_PUSH_S（起点同 gone_since：max(上次来等, 看板启动)）；宽限内回来就不推。"""
        from labmon import deploy as DP
        from labmon import serve as SV
        from labmon import waits as WT
        self.PJ.put_config("p-amy", 'title = "成员项目"\nid = "p-amy"\n', {}, None, owner="amy", by="test", ops=True)
        sent = []
        last = 100000.0
        gone = [{"key": f"wait_gone:{round(last)}", "to": "user", "msg": "会话没在等"}]
        with mock.patch.object(SV, "notify", side_effect=lambda msgs, to=None, cat=None: sent.append(list(msgs))), \
                mock.patch.dict(DP.RUNNING, {"started": 1000.0}):
            p = SV.Project("p-amy")
            p.push_owner([], t=last)                                              # 首轮基线
            self.assertEqual(p.push_owner(gone, t=last + WT.WAIT_GONE_S), [])    # 页面已出，手机先不响
            self.assertEqual(p.push_owner(gone, t=last + WT.WAIT_GONE_PUSH_S - 1), [])
            self.assertEqual(p.push_owner(gone, t=last + WT.WAIT_GONE_PUSH_S), ["会话没在等"])   # 满宽限还没回来才推
            self.assertEqual(p.push_owner(gone, t=last + WT.WAIT_GONE_PUSH_S + 60), [])         # 不重推
            back = [{"key": f"wait_gone:{round(last + 3000)}", "to": "user", "msg": "又断了"}]
            p.push_owner([], t=last + 3000 + 60)                                  # 重挂后告警消失
            self.assertEqual(p.push_owner(back, t=last + 3000 + WT.WAIT_GONE_S), [])
            self.assertEqual(p.push_owner([], t=last + 3000 + WT.WAIT_GONE_S + 60), [])   # 宽限内回来：这一件一次也不推
        self.assertEqual(sent, [["成员项目：会话没在等"]])
        with mock.patch.dict(DP.RUNNING, {"started": last + 7200}):             # 看板重启：起点取启动时刻，不一出页面告警就推
            self.assertTrue(WT.push_held(f"wait_gone:{round(last)}", t=last + 7200 + WT.WAIT_GONE_S))
            self.assertFalse(WT.push_held(f"wait_gone:{round(last)}", t=last + 7200 + WT.WAIT_GONE_PUSH_S))
        self.assertFalse(WT.push_held("disk_low:h1", t=last))
        self.assertFalse(WT.push_held("wait_gone:w1", t=last))

    def test_admin_project_alert_real_switch_and_frontend_cats_sync(self):
        from labmon import serve as SV
        self.PJ.put_config("p-boss1", 'title = "管理员项目"\nid = "p-boss1"\n', {}, None, owner="boss1", by="test", ops=True)
        self.PJ.put_config("p-unowned", 'title = "无主项目"\nid = "p-unowned"\n', {}, None, owner=None, by="test", ops=True)
        self.PJ.put_config("p-amy", 'title = "成员项目"\nid = "p-amy"\n', {}, None, owner="amy", by="test", ops=True)

        orig_notify = S.notify
        threads = []

        def run_push(proj, alerts, t):
            with mock.patch.object(SV, "notify", side_effect=lambda *a, **kw: (th := orig_notify(*a, **kw), threads.append(th))[0]):
                res = proj.push_owner(alerts, t=t)
            for th in threads:
                if th:
                    th.join(5)
            threads.clear()
            return res

        # 1. 管理员本人项目：开启 project_alert 时收到推送，不群发 boss2；标题拆出项目名，正文不复读项目名
        p1 = SV.Project("p-boss1")
        p1.push_owner([], t=1000)                                            # 首轮基线
        self.assertEqual(run_push(p1, [{"key": "disk_low:h1", "msg": "磁盘不足"}], 1060), ["磁盘不足"])
        self.assertEqual(self._sent_topics_msgs(), [("boss1-topic", "磁盘不足")])
        self.assertEqual(json.loads(self.reqs[0][0].data)["title"], "管理员项目")

        # 2. 管理员静音 project_alert 后静默不发
        self.reqs.clear()
        S.set_user_push("boss1", {"mute": ["project_alert"]})
        self.assertEqual(run_push(p1, [{"key": "wait_gone:w1", "msg": "等待会话断开"}], 1120), ["等待会话断开"])
        self.assertEqual(self.reqs, [])

        # 3. 无主项目：推给所有未静音的管理员（boss1 静音不收，boss2 正常收）；恢复 boss1 且配置同端点时去重只发 1 条
        p_u = SV.Project("p-unowned")
        p_u.push_owner([], t=1000)
        self.assertEqual(run_push(p_u, [{"key": "host_down:e1:i1", "to": "both", "msg": "临时机掉线"}], 1060), ["临时机掉线"])
        self.assertEqual(self._sent_topics_msgs(), [("boss2-topic", "临时机掉线")])
        self.assertEqual(json.loads(self.reqs[0][0].data)["title"], "无主项目")
        self.reqs.clear()
        S.set_user_push("boss1", {"push": "ntfy", "ntfy": {"topic": "shared-adm-topic"}, "mute": []})
        S.set_user_push("boss2", {"push": "ntfy", "ntfy": {"topic": "shared-adm-topic"}, "mute": []})
        self.assertEqual(run_push(p_u, [{"key": "disk_low:h2", "msg": "空间告急"}], 1120), ["空间告急"])
        self.assertEqual(self._sent_topics_msgs(), [("shared-adm-topic", "空间告急")])
        self.assertEqual(json.loads(self.reqs[0][0].data)["title"], "无主项目")

        # 4. 校验前端由 collect._py_consts 统一注入 push_cats（account.js 不再手写重复列表，#812）
        from labmon import collect as C
        acc_js = (ROOT / "labmon" / "overview_js" / "account.js").read_text(encoding="utf-8")
        self.assertNotIn("const PUSH_CATS_DEF =", acc_js)
        com_js = (ROOT / "labmon" / "common.js").read_text(encoding="utf-8")
        self.assertIn("/*__PY:push_cats__*/null", com_js)
        injected = json.loads(C._py_consts()["push_cats"])
        self.assertEqual(injected, P.all_cats_meta())
        self.assertEqual(
            [(c["id"], c["label"], c["desc"], c["admin"]) for c in injected if c["configurable"]],
            list(P.EVENT_CATS),
        )


class NotifyAuditAndTagGuardTest(NotifyBase):
    """#812：全仓推送类别强制校验与 AST 守卫、全量轻量审计入库（含 429 限流与 30 天保留）、角色隐私隔离与 /records.json 筛选。"""

    REAL_USERS = True

    def setUp(self):
        super().setUp()
        import fixtures
        from labmon import fleetboot as FB, projects as PJ, records as RC, serve as SV, users as U
        self.U, self.RC, self.PJ, self.SV = U, RC, PJ, SV
        U.ITER = 1000
        self.hfile = Path(self.tmp.name) / "hosts.toml"
        self.hfile.write_text('[[hosts]]\nid = "g1"\nlabel = "G1"\nworker_home = "/tmp/labmon"\nusers = ["amy", "bob"]\n')
        ep = mock.patch.dict(os.environ, {"LABMON_HOSTS": str(self.hfile)})
        ep.start()
        self.addCleanup(ep.stop)
        for name, role, person in (("boss", "admin", "BOSS"), ("amy", "user", "AMY"), ("bob", "user", "BOB")):
            FB.set_person(person, create=True, roster_only=True)
            fixtures.add_account(name, role, "test", person=person)
        PJ.put_config("proj-amy", 'title = "Amy项目"\nid = "proj-amy"\n', {}, None, owner="amy", by="test", ops=True)
        PJ.put_config("proj-bob", 'title = "Bob项目"\nid = "proj-bob"\n', {}, None, owner="bob", by="test", ops=True)
        PJ.put_config("proj-boss", 'title = "Boss项目"\nid = "proj-boss"\n', {}, None, owner="boss", by="test", ops=True)

    def _ident(self, name: str):
        acc = self.U.account(name)
        role = acc["role"]
        return self.U.Ident(acc["name"], role, self.U.ROLE_SCOPES[role], "session", "k-" + name)

    def test_mandatory_category_validation_and_no_escape(self):
        # 缺 cat 直接 TypeError；空串、None、野字符串、非业务类 test 即使在 LABMON_NO_NOTIFY=1 或空消息列表下也立即 ValueError
        with self.assertRaises(TypeError):
            S.notify(["未分类消息"])  # type: ignore[call-arg]
        for bad in (None, "", "unknown_cat", "host", "test", 123):
            with self.subTest(bad=bad):
                with mock.patch.dict(os.environ, {"LABMON_NO_NOTIFY": "1"}):
                    with self.assertRaises(ValueError):
                        S.notify([], cat=bad)  # type: ignore[arg-type]
                    with self.assertRaises(ValueError):
                        S.notify(["msg"], cat=bad)  # type: ignore[arg-type]
                with self.assertRaises(ValueError):
                    S._push_all([], ["msg"], bad)  # type: ignore[arg-type]
        conf = P.parse({"push": "ntfy", "ntfy": {"topic": "t"}, "mute": ["host_lease"]})
        self.assertFalse(P.enabled(conf, "host_lease"))
        self.assertTrue(P.enabled(conf, "test"))
        for bad in (None, "", "wild_cat"):
            with self.assertRaises(ValueError):
                P.enabled(conf, bad)  # type: ignore[arg-type]

    def test_repo_wide_ast_guard_all_notify_calls_bound_to_valid_cat(self):
        """静态 AST 守卫：全仓 labmon/ 所有 notify(...) 调用必须显式传合法 cat=，且业务模块不得绕过 service.py 直调 push.one。"""
        pkg = ROOT / "labmon"
        allowed_dynamic_notify = {"serve.py", "fleet.py"}
        for py in sorted(pkg.rglob("*.py")):
            rel = py.relative_to(pkg).as_posix()
            tree = ast.parse(py.read_text(encoding="utf-8"), filename=rel)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                fname = fn.id if isinstance(fn, ast.Name) else (fn.attr if isinstance(fn, ast.Attribute) else "")
                # 1. 除 service.py 唯一推送出口外，禁止任何业务模块直接调用 push.one / P.one
                if fname == "one" and isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name) and fn.value.id in ("P", "push"):
                    self.assertEqual(rel, "service.py", f"{rel}:{node.lineno} 绕过 service.py 直调 push.one")
                # 2. 全仓所有 notify(...) 调用必须显式绑定 cat=
                if fname == "notify":
                    # 排除与推送无关的其它对象方法（如 threading.Condition.notify）
                    if isinstance(fn, ast.Attribute) and not (isinstance(fn.value, ast.Name) and fn.value.id in ("S", "SV", "service")):
                        continue
                    cat_kw = next((kw for kw in node.keywords if kw.arg == "cat"), None)
                    self.assertIsNotNone(cat_kw, f"{rel}:{node.lineno} 调用 notify() 未显式传 cat=")
                    if isinstance(cat_kw.value, ast.Constant):
                        self.assertIn(cat_kw.value.value, P.EVENT_CAT_IDS,
                                      f"{rel}:{node.lineno} notify(cat={cat_kw.value.value!r}) 不在 push.EVENT_CAT_IDS")
                    else:
                        self.assertIn(rel, allowed_dynamic_notify,
                                      f"{rel}:{node.lineno} 使用非常量 cat= 且不在受审计动态分发白名单中")
        # 3. 校验 overview.py 写入 notice_groups / user_notice_groups 的所有类别键均为合法 EVENT_CAT_IDS
        ov_src = (pkg / "overview.py").read_text(encoding="utf-8")
        for m in re.finditer(r"(?:notice_groups|user_groups|groups)\.setdefault\(\s*['\"]([^'\"]+)['\"]", ov_src):
            self.assertIn(m.group(1), P.EVENT_CAT_IDS, f"overview.py 写入未知推送类别 {m.group(1)!r}")

    def test_system_push_audit_sent_muted_failed_bad_config_and_test_push_zero_secrets(self):
        import urllib.error
        S.set_user_push("boss", {"push": "bark", "bark": {"key": "BARK-SECRET-KEY-999", "encrypt_key": ENC_KEY}})
        S.set_user_push("amy", {"push": "ntfy", "ntfy": {"topic": "AMY-SECRET-TOPIC", "token": "AMY-SECRET-TOKEN"}, "mute": ["host_lease"]})
        S.set_user_push("bob", {"push": "ntfy", "ntfy": {"topic": "BOB-SECRET-TOPIC", "token": "BOB-SECRET-TOKEN"}})
        # 1. boss 推送成功（Bark）
        S.notify(["srv-a 掉线：10:12 起连不上"], to=["boss"], cat="host_lease").join(5)
        # 2. amy 静音 host_lease -> notify 返回 None，但写入 suppressed/muted 审计
        self.assertIsNone(S.notify(["srv-a 掉线：10:12 起连不上"], to=["amy"], cat="host_lease"))
        # 3. bob 推送失败（模拟 HTTP 500）
        def fail_http(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 500, "err", {}, None)
        self.resp = fail_http
        S.notify(["项目异常：磁盘空间不足"], to=["bob"], cat="project_alert").join(5)
        # 4. user_push_test 失败 + 恢复后成功，均记 category="test"
        with self.assertRaises(ConfigError):
            S.user_push_test("boss")
        self.resp = lambda req, timeout: _Resp()
        S.user_push_test("boss")
        # 5. 直接调 _push_all 传已静音配置也记录 suppressed/muted
        S._push_all([("amy", S.user_push("amy"))], ["直调静音测试"], "host_lease")

        rows = self.RC.records(cat="notify")
        self.assertGreaterEqual(len(rows), 6)
        # 零密钥校验
        blob = json.dumps(rows, ensure_ascii=False)
        for sec in ("BARK-SECRET-KEY-999", ENC_KEY, "AMY-SECRET-TOPIC", "AMY-SECRET-TOKEN", "BOB-SECRET-TOPIC", "BOB-SECRET-TOKEN"):
            self.assertNotIn(sec, blob)
        by_key = {(r["to"], r["category"], r["result"], r.get("code")): r for r in rows}
        self.assertIn(("boss", "host_lease", "sent", "ok"), by_key)
        self.assertEqual(by_key[("boss", "host_lease", "sent", "ok")]["channel"], "bark")
        self.assertIn(("amy", "host_lease", "suppressed", "muted"), by_key)
        self.assertEqual(by_key[("amy", "host_lease", "suppressed", "muted")]["channel"], "ntfy")
        self.assertIn(("bob", "project_alert", "failed", "send_failed"), by_key)
        self.assertEqual(by_key[("bob", "project_alert", "failed", "send_failed")]["error"], "HTTP 500")
        self.assertIn(("boss", "test", "sent", "ok"), by_key)
        self.assertIn(("boss", "test", "failed", "send_failed"), by_key)

    def test_429_notify_quota_logged_and_does_not_consume_quota(self):
        from labmon import serve as SV
        always = {"projects": ["*"], "tz": "Asia/Shanghai", "cn_holidays": True,
                  "windows": [{"days": [1, 2, 3, 4, 5, 6, 7], "start": "00:00", "end": "24:00"}]}
        S.set_user_push("amy", {"push": "ntfy", "ntfy": {"topic": "amy-429-secret"}, "session": always})
        t0 = _cn_ts(2026, 3, 2, 20, 0)
        # 第 1 条正常发出
        r1 = S.send_session_push(self._ident("amy"), "proj-amy", "第一条请求操作", title="阻塞1", now=t0)
        self.assertTrue(r1["sent"])
        # 第 2 条命中 10 分钟冷却 -> 抛 NotifyQuota(code="cooldown") 且落库 suppressed 审计、不消耗配额
        with self.assertRaises(self.RC.NotifyQuota) as cm:
            S.send_session_push(self._ident("amy"), "proj-amy", "第二条触发冷却", title="阻塞2", now=t0 + 60)
        self.assertEqual(cm.exception.code, "cooldown")
        self.assertEqual(self.RC.session_notify_usage("amy", admin=False, now=t0 + 61)["used"], 1)
        rows = self.RC.records(cat="notify", to="amy", nres="suppressed")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["kind"], "session_notify")
        self.assertEqual(rows[0]["category"], "session_action")
        self.assertEqual(rows[0]["channel"], "ntfy")
        self.assertEqual(rows[0]["code"], "cooldown")
        self.assertFalse(rows[0]["sent"])
        self.assertTrue(rows[0]["suppressed"])
        self.assertNotIn("amy-429-secret", json.dumps(rows, ensure_ascii=False))
        # 走真实 HTTP POST /api/notify/send 验证 429 响应与审计落库（用 http.client 绕开 NotifyBase 对 urllib 的打桩）
        import http.client
        srv = SV.Server(("127.0.0.1", 0), [])
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        port = srv.server_address[1]
        tok, _ = self.U.token_add("amy", "cli", ["project"])
        # mock time.time 到 t0 + 120 让服务里命中同一冷却窗口
        with mock.patch("time.time", return_value=t0 + 120):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("POST", "/api/notify/send",
                         body=json.dumps({"project": "proj-amy", "message": "HTTP 冷却测试"}).encode(),
                         headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json"})
            resp = conn.getresponse()
            resp.read()
            conn.close()
        self.assertEqual(resp.status, 429)
        rows2 = self.RC.records(cat="notify", to="amy", nres="suppressed")
        self.assertEqual(len(rows2), 2)

    def test_30_day_retention_prunes_only_notify_kinds(self):
        now = 1800000000.0
        old_t = now - 31 * 86400
        self.RC.log_events([{"kind": "lease", "host": "g1", "msg": "31 天前租期"}], t=old_t)
        self.RC.log_notify("amy", "host_lease", result="sent", channel="bark", code="ok", text="31 天前系统推送", now=old_t)
        self.RC.commit_session_notify("proj-amy", "amy", "amy", sent=True, code="ok", channel="ntfy", text="31 天前会话推送", now=old_t)
        # 写入新推送审计时自动清理超过 30 天的 notify / session_notify，但保留 31 天前的普通 lease 事件
        self.RC.log_notify("amy", "host_lease", result="sent", channel="bark", code="ok", text="今日推送", now=now)
        n_rows = self.RC.records(cat="notify")
        self.assertEqual([r["detail"] for r in n_rows], ["今日推送"])
        lease_rows = self.RC.records(cat="lease")
        self.assertEqual([r["msg"] for r in lease_rows], ["31 天前租期"])

    def test_role_visibility_privacy_isolation_and_http_filters(self):
        from collections import Counter
        from labmon import serve as SV
        now = time.time()
        self.RC.log_events([{"kind": "host_down", "host": "g1", "msg": "g1 掉线"}], t=now - 50)
        self.RC.log_notify("boss", "fleet_ops", result="sent", channel="bark", code="ok", title="续租完成", text="boss 运维消息", now=now - 40)
        self.RC.log_notify("amy", "host_lease", result="suppressed", channel="ntfy", code="muted", reason="已关闭", title="g1 掉线", text="amy 静音消息", now=now - 30)
        self.RC.commit_session_notify("proj-amy", "amy", "amy", sent=True, code="ok", channel="ntfy", title="需拍板", text="amy 会话消息", now=now - 20)
        self.RC.commit_session_notify("proj-bob", "bob", "bob", sent=False, suppressed=False, code="send_failed", error="HTTP 502", channel="bark", title="bob 阻塞", text="bob 机密内容", now=now - 10)

        # 1. 普通用户 amy：严格只能看到 to == amy 的 2 条，看不到 boss 与 bob；_cat_counts 增量计数与逐行完全一致
        amy_see = self.U.visible(self._ident("amy"))
        amy_cats_fast, amy_cats_slow = Counter(), Counter()
        amy_rows = self.RC.records(cat="notify", see=amy_see, out_cats=amy_cats_fast)
        self.RC.records(cat="notify", see=lambda e: amy_see(e), out_cats=amy_cats_slow)
        self.assertEqual(amy_cats_fast, amy_cats_slow)
        self.assertEqual(amy_cats_fast["notify"], 2)
        self.assertEqual({r["to"] for r in amy_rows}, {"amy"})
        self.assertNotIn("bob 机密内容", json.dumps(amy_rows, ensure_ascii=False))
        # 普通用户显式传 ?to=bob 或 ?to=boss 必须返回空集
        self.assertEqual(self.RC.records(cat="notify", to="bob", see=amy_see), [])
        self.assertEqual(self.RC.records(cat="notify", to="boss", see=amy_see), [])
        # 普通用户按类别与状态子筛选正常
        self.assertEqual(len(self.RC.records(cat="notify", ncat="session_action", see=amy_see)), 1)
        self.assertEqual(len(self.RC.records(cat="notify", nres="suppressed", see=amy_see)), 1)

        # 2. 管理员 boss：可见全部成员的 4 条推送（含普通用户 bob 的 session_notify），支持 to/ncat/nres 筛选且 out_cats 保留其它分类
        boss_see = self.U.visible(self._ident("boss"))
        boss_cats = Counter()
        boss_all = self.RC.records(cat="notify", see=boss_see, out_cats=boss_cats)
        self.assertEqual(len(boss_all), 4)
        self.assertEqual({r["to"] for r in boss_all}, {"boss", "amy", "bob"})
        self.assertEqual(boss_cats["notify"], 4)
        self.assertEqual(boss_cats["link"], 1)
        boss_bob_cats = Counter()
        boss_bob = self.RC.records(cat="notify", to="bob", nres="failed", see=boss_see, out_cats=boss_bob_cats)
        self.assertEqual(len(boss_bob), 1)
        self.assertEqual(boss_bob[0]["to"], "bob")
        self.assertEqual(boss_bob_cats["link"], 1)  # 推送子筛选不影响顶栏其它分类计数

        # 3. 真实 HTTP /records.json 缓存键隔离与 accounts 下发边界
        import http.client
        srv = SV.Server(("127.0.0.1", 0), [])
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        port = srv.server_address[1]
        tok_boss, _ = self.U.token_add("boss", "r-boss", ["read"])
        tok_amy, _ = self.U.token_add("amy", "r-amy", ["read"])

        def get_json(path: str, tok: str) -> dict:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", path, headers={"Authorization": f"Bearer {tok}"})
            resp = conn.getresponse()
            raw = resp.read()
            conn.close()
            self.assertEqual(resp.status, 200, (path, raw))
            return json.loads(raw)

        j_boss_all = get_json("/records.json?cat=notify&cats=1", tok_boss)
        j_boss_amy = get_json("/records.json?cat=notify&to=amy&cats=1", tok_boss)
        j_boss_fail = get_json("/records.json?cat=notify&nres=failed", tok_boss)
        j_amy_all = get_json("/records.json?cat=notify&cats=1", tok_amy)
        j_amy_bob = get_json("/records.json?cat=notify&to=bob", tok_amy)
        self.assertEqual(len(j_boss_all["rows"]), 4)
        self.assertEqual(len(j_boss_amy["rows"]), 2)
        self.assertEqual([r["to"] for r in j_boss_fail["rows"]], ["bob"])
        self.assertEqual(len(j_amy_all["rows"]), 2)
        self.assertEqual({r["to"] for r in j_amy_all["rows"]}, {"amy"})
        self.assertEqual(j_amy_bob["rows"], [])
        # users.view：管理员快照含 accounts（仅 name/person），普通用户不含 accounts
        base_snap = {"generated": now, "hosts": [], "projects": [], "colors": {}, "lan": {"ok": True},
                     "event_cats": self.RC.EVENT_CATS, "event_kinds": self.RC.EVENT_KINDS}
        v_boss = self.U.view(self._ident("boss"), base_snap)
        v_amy = self.U.view(self._ident("amy"), base_snap)
        self.assertEqual([a["name"] for a in v_boss["accounts"]], ["amy", "bob", "boss"])
        self.assertNotIn("accounts", v_amy)
        self.assertIn(("notify", "推送"), v_amy["event_cats"])

    def test_shared_endpoint_dedup_audits_all_recipients_and_distinct_nid(self):
        """回归（#812 Codex P2）：多账号共用推送端点时网络只发 1 次但每个账号均留审计；同秒同标题不同正文生成独立 nid。"""
        import urllib.error
        S.set_user_push("amy", {"push": "ntfy", "ntfy": {"topic": "shared-team-topic"}})
        S.set_user_push("bob", {"push": "ntfy", "ntfy": {"topic": "shared-team-topic"}})
        # 1. 成功发送：网络只发 1 次，amy 与 bob 均留 sent 审计
        S.notify(["项目告警：任务 A 失败", "项目告警：任务 B 磁盘不足"], to=["amy", "bob"], cat="project_alert").join(5)
        self.assertEqual(len(self.reqs), 2)  # 2 条消息 × 1 次共用端点
        amy_sent = self.RC.records(cat="notify", to="amy", nres="sent")
        bob_sent = self.RC.records(cat="notify", to="bob", nres="sent")
        self.assertEqual(len(amy_sent), 2)
        self.assertEqual(len(bob_sent), 2)
        self.assertEqual({r["detail"] for r in amy_sent}, {"任务 A 失败", "任务 B 磁盘不足"})
        self.assertEqual({r["detail"] for r in bob_sent}, {"任务 A 失败", "任务 B 磁盘不足"})
        # 同秒同标题不同正文必须有互异的 nid
        self.assertEqual(len({r["nid"] for r in amy_sent}), 2)
        self.assertEqual(len({r["nid"] for r in bob_sent}), 2)
        # 2. 失败发送：网络只发 1 次，amy 与 bob 均留 failed 审计
        self.reqs.clear()
        def fail_http(req, timeout):
            raise urllib.error.HTTPError(req.full_url, 503, "err", {}, None)
        self.resp = fail_http
        S.notify(["节点异常：连接断开"], to=["amy", "bob"], cat="host_lease").join(5)
        self.assertEqual(len(self.reqs), 1)
        self.assertEqual(len(self.RC.records(cat="notify", to="amy", nres="failed")), 1)
        self.assertEqual(len(self.RC.records(cat="notify", to="bob", nres="failed")), 1)
        # 3. amy 静音 host_lease、bob 未静音：amy 记 suppressed/muted，bob 照发并记 sent
        self.reqs.clear()
        self.resp = lambda req, timeout: _Resp()
        S.set_user_push("amy", {"mute": ["host_lease"]})
        S.notify(["节点恢复：已重新上线"], to=["amy", "bob"], cat="host_lease").join(5)
        self.assertEqual(len(self.reqs), 1)
        self.assertEqual(len(self.RC.records(cat="notify", to="amy", nres="suppressed")), 1)
        self.assertEqual(len(self.RC.records(cat="notify", to="bob", nres="sent")), 3)

    def test_explicit_to_no_push_writes_suppressed_audit_and_broadcast_skips(self):
        # 1. 显式指定收件人 amy（完全未配置推送通道）与 bob（配置文件存在但未选 push）-> 每条消息写入 suppressed/no_push
        self.write('[bark]\nkey = "UNUSED-KEY"\n', user="bob")
        self.assertIsNone(S.notify(["主机掉线：g1 连不上", "租期提醒：明天到期"], to=["amy", "bob"], cat="host_lease"))
        self.assertEqual(self.reqs, [])
        for who in ("amy", "bob"):
            rows = self.RC.records(cat="notify", to=who, nres="suppressed")
            self.assertEqual(len(rows), 2)
            self.assertEqual({r["code"] for r in rows}, {P.NO_PUSH_CODE})
            self.assertEqual({r["reason"] for r in rows}, {P.NO_PUSH_REASON})
            self.assertTrue(all(r["kind"] == "notify" and r.get("channel") is None and r["suppressed"] and not r["sent"] for r in rows))
            self.assertTrue(all("已拦截" in r["msg"] for r in rows))
            self.assertEqual({r["title"] for r in rows}, {"主机掉线", "租期提醒"})
            self.assertEqual({r["detail"] for r in rows}, {"g1 连不上", "明天到期"})
        # 关键字搜索与按权限隔离均能命中 no_push 审计，且不泄漏未选中的密钥
        amy_see = self.U.visible(self._ident("amy"))
        hit_q = self.RC.records(cat="notify", nres="suppressed", q="未配置", see=amy_see)
        self.assertEqual(len(hit_q), 2)
        self.assertTrue(all(r["to"] == "amy" for r in hit_q))
        self.assertNotIn("UNUSED-KEY", json.dumps(self.RC.records(cat="notify"), ensure_ascii=False))

        # 2. 混合场景：amy 已配通道、bob 未配通道 -> amy 正常发送并记 sent，bob 记 suppressed/no_push
        S.set_user_push("amy", {"push": "ntfy", "ntfy": {"topic": "amy-ok-topic"}})
        S.notify(["主机恢复：g1 已上线"], to=["amy", "bob"], cat="host_lease").join(5)
        self.assertEqual(len(self.reqs), 1)
        self.assertEqual(len(self.RC.records(cat="notify", to="amy", nres="sent")), 1)
        self.assertEqual(len(self.RC.records(cat="notify", to="bob", nres="suppressed")), 3)

        # 3. 管理员广播（to=None）：boss 未配置推送通道时不写入 no_push 审计（避免刷屏）
        import fixtures
        from labmon import fleetboot as FB
        FB.set_person("BOSS2", create=True, roster_only=True)
        fixtures.add_account("boss2", "admin", "test", person="BOSS2")
        self.assertIsNone(S.notify(["服务提醒：全员管理员均未配通道"], cat="service"))
        self.assertEqual(self.RC.records(cat="notify", to="boss"), [])
        self.assertEqual(self.RC.records(cat="notify", to="boss2"), [])
        # 仅部分管理员配了通道时：已配的 boss2 正常发出并记 sent，未配的 boss 跳过不写 no_push
        S.set_user_push("boss2", {"push": "ntfy", "ntfy": {"topic": "boss2-topic"}})
        S.notify(["运维提醒：仅已配管理员收到"], cat="fleet_ops").join(5)
        self.assertEqual(len(self.RC.records(cat="notify", to="boss2", nres="sent")), 1)
        self.assertEqual(self.RC.records(cat="notify", to="boss"), [])

    def test_tell_deployed_no_push_writes_audit_and_query_hits(self):
        # 真实上游流程：amy 提报问题报告 -> 标为 fixed -> advance_reports("deployed") 触发 _tell_deployed
        rid = self.RC.report("amy", "推送审计漏记复现", "现象与证据", "proj-amy", "g1", None)
        self.RC.triage_report(rid, "fixed", by="boss", issue=847)
        res = self.RC.advance_reports("deployed", by="deploy", before=time.time() + 10)
        self.assertIn(rid, res["advanced"])
        rows = self.RC.records(cat="notify", to="amy", nres="suppressed")
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["kind"], "notify")
        self.assertEqual(r["category"], "project_alert")
        self.assertEqual(r["result"], "suppressed")
        self.assertEqual(r["code"], P.NO_PUSH_CODE)
        self.assertEqual(r["reason"], P.NO_PUSH_REASON)
        self.assertIsNone(r.get("channel"))
        self.assertEqual(r["title"], "问题报告已部署")
        self.assertIn(rid, r["detail"])
        self.assertIn("#847", r["detail"])
        # 按 cat=notify + ncat=project_alert + nres=suppressed 组合筛选正常命中
        filtered = self.RC.records(cat="notify", to="amy", ncat="project_alert", nres="suppressed")
        self.assertEqual(len(filtered), 1)
        self.assertEqual(filtered[0]["nid"], r["nid"])


if __name__ == "__main__":
    unittest.main()

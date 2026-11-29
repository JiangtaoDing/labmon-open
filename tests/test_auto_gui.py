"""看板 GUI 自动续租与异常停机自动拉起配置（#323）：
- config.set_fleet_auto 原子写回 hosts.toml（原地覆盖、缺键插入、缺段追加、保留注释与其他配置）；
- 参数类型、范围与 force_renew_min <= force_warn_min 严格校验；
- POST /fleet/op/auto_config 权限（非管理员 / 公网无 ops 403、管理员+ops 200、参数非法 400、备用节点 409）、审计日志与免重启热生效。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
import tomllib
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import bearer_opener, make_token, post_req  # noqa: E402

from labmon import config as K  # noqa: E402
from labmon import fleet as F  # noqa: E402
from labmon import fleetops as FO  # noqa: E402
from labmon import lease as LS  # noqa: E402
from labmon import records as RC  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon.serve import Listener, Server  # noqa: E402
from labmon.state import save_json, state_dir  # noqa: E402


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


SAMPLE_HOSTS = """# 顶部注释保留
[server]
lan_port = 8765  # 端口注释

[[hosts]]
id = "h-demo"
ssh = "root@198.51.100.10"

# fleet 注释保留
[fleet]
url = "http://192.0.2.10/"
user = "demo-user"
interval = 600  # 探测间隔注释
auto_renew = false  # 已有键行尾注释
force_warn_min = 60

[[fleet.servers]]
id = "srv-demo"
holder = "ALICE"
ssh = "root@198.51.100.11"
port = 15001
pool = "pool-private"
"""


class TestSetFleetAuto(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(Path(self.tmp.name) / "state"),
            "LABMON_HOSTS": str(Path(self.tmp.name) / "hosts.toml"),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
        })
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def test_in_place_insert_and_preserve_comments(self):
        """已有键原地替换并保留行尾注释，缺键插入 [fleet] 顶层，其余段与注释原样保留。"""
        hf = K.hosts_file()
        hf.write_text(SAMPLE_HOSTS)
        out = K.set_fleet_auto({
            "auto_renew": True,
            "auto_renew_h": 12,
            "force_warn_min": 90,
            "force_renew_min": 45,
            "auto_renew_ignore_mine_lw": True,
            "auto_recover": True,
            "auto_recover_min": 5,
            "auto_recover_cool_min": 40,
        }, by="boss")
        self.assertEqual(out, {
            "auto_renew": True, "auto_renew_h": 12, "force_warn_min": 90, "force_renew_min": 45,
            "auto_renew_ignore_mine_lw": True,
            "auto_recover": True, "auto_recover_min": 5, "auto_recover_cool_min": 40,
        })
        txt = hf.read_text()
        self.assertIn("# 顶部注释保留", txt)
        self.assertIn("# fleet 注释保留", txt)
        self.assertIn("auto_renew = true  # 已有键行尾注释", txt)
        self.assertIn('url = "http://192.0.2.10/"', txt)
        self.assertIn('user = "demo-user"', txt)
        self.assertIn("interval = 600  # 探测间隔注释", txt)
        self.assertIn('[[fleet.servers]]', txt)
        parsed = tomllib.loads(txt)
        self.assertEqual(parsed["fleet"]["auto_renew"], True)
        self.assertEqual(parsed["fleet"]["auto_renew_h"], 12)
        self.assertEqual(parsed["fleet"]["force_warn_min"], 90)
        self.assertEqual(parsed["fleet"]["force_renew_min"], 45)
        self.assertEqual(parsed["fleet"]["auto_renew_ignore_mine_lw"], True)
        self.assertEqual(parsed["fleet"]["auto_recover"], True)
        self.assertEqual(parsed["fleet"]["auto_recover_min"], 5)
        self.assertEqual(parsed["fleet"]["auto_recover_cool_min"], 40)
        self.assertEqual(parsed["fleet"]["servers"][0]["id"], "srv-demo")
        self.assertEqual(parsed["hosts"][0]["id"], "h-demo")

    def test_append_missing_fleet_section(self):
        """hosts.toml 缺少 [fleet] 段（甚至末尾无换行）时安全追加 [fleet] 块并保留原内容。"""
        hf = K.hosts_file()
        hf.write_text('# 无 fleet 段\n[[hosts]]\nid = "h1"\nssh = "root@198.51.100.20"')
        out = K.set_fleet_auto({"auto_renew": True, "auto_renew_h": 18}, by="boss")
        self.assertTrue(out["auto_renew"])
        self.assertEqual(out["auto_renew_h"], 18)
        txt = hf.read_text()
        self.assertIn("# 无 fleet 段", txt)
        parsed = tomllib.loads(txt)
        self.assertEqual(parsed["hosts"][0]["id"], "h1")
        self.assertEqual(parsed["fleet"]["auto_renew"], True)
        self.assertEqual(parsed["fleet"]["auto_renew_h"], 18)

    def test_validation_rejects_invalid_values(self):
        """非法类型、越界值、未知键、空更新及 force_renew_min > force_warn_min 均抛 ConfigError。"""
        hf = K.hosts_file()
        hf.write_text(SAMPLE_HOSTS)
        bad_cases = [
            {},
            {"unknown_key": 1},
            {"auto_renew": "yes"},
            {"auto_renew_ignore_mine_lw": "yes"},
            {"auto_recover": 1},
            {"auto_renew_h": 0},
            {"auto_renew_h": 73},
            {"auto_renew_h": True},
            {"auto_renew_h": float("nan")},
            {"force_warn_min": -1},
            {"force_warn_min": 361},
            {"force_renew_min": -1},
            {"force_renew_min": 181},
            {"force_warn_min": 20, "force_renew_min": 30},
            {"force_renew_min": 90},  # 现有 force_warn_min=60，部分更新也应拦截
            {"auto_recover_min": 0},
            {"auto_recover_min": 61},
            {"auto_recover_cool_min": 4},
            {"auto_recover_cool_min": 241},
        ]
        for case in bad_cases:
            with self.subTest(case=case):
                with self.assertRaises(K.ConfigError):
                    K.set_fleet_auto(case)
        self.assertEqual(hf.read_text(), SAMPLE_HOSTS)


class TestAutoConfigEndpoint(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(Path(self.tmp.name) / "state"),
            "LABMON_HOSTS": str(Path(self.tmp.name) / "hosts.toml"),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
        })
        self.env.start()
        self.iters = mock.patch.object(U, "ITER", 1000)
        self.iters.start()
        U._GHOST.clear()
        K.hosts_file().write_text(SAMPLE_HOSTS)
        save_json(state_dir() / "snapshot.json", {"generated": time.time(), "hosts": [], "projects": [], "colors": {}, "lan": {"ok": True}})
        self.srv = Server(("127.0.0.1", 0), [])
        self.pub = Listener(("127.0.0.1", 0), self.srv)
        for s in (self.srv, self.pub):
            threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.lan = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.wan = f"http://127.0.0.1:{self.pub.server_address[1]}"

    def tearDown(self):
        for s in (self.srv, self.pub):
            s.shutdown()
            s.server_close()
        self.iters.stop()
        self.env.stop()
        self.tmp.cleanup()

    def post(self, base: str, body: dict, tok: str | None = None):
        req = post_req(f"{base}/fleet/op/auto_config", json.dumps(body).encode())
        op = bearer_opener(tok, _NoRedirect) if tok else urllib.request.build_opener(_NoRedirect)
        try:
            r = op.open(req, timeout=10)
            return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            return e.code, json.loads(raw) if raw else {}

    def test_auth_validation_audit_and_hot_reload(self):
        admin_tok = make_token("boss", role="admin", scopes=("admin",))
        user_tok = make_token("amy", role="user", scopes=("read", "project"))
        payload = {
            "auto_renew": True,
            "auto_renew_h": 16,
            "force_warn_min": 80,
            "force_renew_min": 25,
            "auto_renew_ignore_mine_lw": True,
            "auto_recover": True,
            "auto_recover_min": 4,
            "auto_recover_cool_min": 45,
        }

        # 未登录 401
        code, _ = self.post(self.lan, payload)
        self.assertEqual(code, 401)
        # 普通用户 403
        code, _ = self.post(self.lan, payload, tok=user_tok)
        self.assertEqual(code, 403)
        # 公网管理员默认无 public_ops 权限 -> 403
        code, _ = self.post(self.wan, payload, tok=admin_tok)
        self.assertEqual(code, 403)

        # 非法参数 -> 400
        code, err = self.post(self.lan, {**payload, "force_warn_min": 20, "force_renew_min": 30}, tok=admin_tok)
        self.assertEqual(code, 400)
        self.assertIn("不能大于", err.get("error", ""))
        code, err = self.post(self.lan, {"auto_renew_h": 99}, tok=admin_tok)
        self.assertEqual(code, 400)
        self.assertIn("1–72", err.get("error", ""))

        # 备用节点写盘 -> 409，不落盘
        with mock.patch.object(LS, "primary", return_value=False):
            code, _ = self.post(self.lan, payload, tok=admin_tok)
            self.assertEqual(code, 409)
        self.assertFalse(F.conf()["auto_renew"])

        # 内网管理员正常提交 -> 200，返回最新 config 与完整摘要
        code, res = self.post(self.lan, payload, tok=admin_tok)
        self.assertEqual(code, 200, res)
        self.assertEqual(res["config"], payload)
        self.assertEqual(res["auto_renew"]["enabled"], True)
        self.assertEqual(res["auto_renew"]["window_h"], 16)
        self.assertEqual(res["auto_renew"]["force_warn_min"], 80)
        self.assertEqual(res["auto_renew"]["force_renew_min"], 25)
        self.assertEqual(res["auto_recover"]["enabled"], True)
        self.assertEqual(res["auto_recover"]["down_min"], 4)
        self.assertEqual(res["auto_recover"]["cool_min"], 45)

        # 审计事件写入 records
        rows = RC.records(cat="config", limit=20)
        hit = [r for r in rows if r.get("kind") == "config" and "自动运维设置" in r.get("msg", "")]
        self.assertTrue(hit, f"未找到自动运维设置审计记录：{rows}")
        self.assertEqual(hit[0].get("who"), "boss")

        # 热生效：无需重启，F.conf() / FO.view() / 下一轮 auto_tick() 立即读到新值
        cfg = F.conf()
        self.assertTrue(cfg["auto_renew"])
        self.assertEqual(cfg["auto_renew_h"], 16)
        self.assertTrue(cfg["auto_recover"])
        self.assertEqual(cfg["auto_recover_min"], 4)
        self.assertEqual(FO.view()["auto_renew"]["force_renew_min"], 25)

        now = time.time()
        with mock.patch.object(FO, "probe_session"), \
             mock.patch.object(FO, "auto_renew_tick", return_value=[]) as m_rn, \
             mock.patch.object(FO, "auto_recover_tick", return_value=[]) as m_rc:
            FO.auto_tick({"hosts": [], "lan": {"ok": True}}, t=now)
        self.assertTrue(m_rn.call_args.args[0]["auto_renew"])
        self.assertEqual(m_rn.call_args.args[0]["auto_renew_h"], 16)
        self.assertTrue(m_rc.call_args.args[0]["auto_recover"])
        self.assertEqual(m_rc.call_args.args[0]["auto_recover_min"], 4)


if __name__ == "__main__":
    unittest.main()

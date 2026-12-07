"""命令行走看板接口（#162）：client.call 的几个地址依次试、退避、会改东西的不在半路重试、备用的接着试下一个；
令牌只在 Authorization 头里；project 令牌做不了借卡、整台主机的操作；labmon wait 的长轮询不漏接连发生的事（含回话丢了按请求号重给）、
连不上看板不退出、连回来报 server_back，连着满 1 小时才以 server_unreachable 退出（#154）。

    python -m unittest tests.test_client -v
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import NO_HOSTS, board, make_token, register  # noqa: E402

from labmon import __main__ as M  # noqa: E402
from labmon import backup  # noqa: E402
from labmon import client  # noqa: E402
from labmon import config  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon import waits as W  # noqa: E402
from labmon.state import save_json  # noqa: E402


def closed_port() -> int:
    """一个现在没人听的端口（连上去被拒：请求没送到）。"""
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name).resolve()
        self.env = mock.patch.dict(os.environ, {"LABMON_STATE": str(self.d / "state"), "LABMON_HOSTS": NO_HOSTS, "LABMON_LAN": "on",
                                                "LABMON_CLIENT": str(self.d / "client.toml"), "LABMON_TOKEN": "t0k"})
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def servers(self, *urls):
        (self.d / "client.toml").write_text("".join(f'[[servers]]\nurl = "{u}"\n' for u in urls))

    def fake(self, replies):
        """起一个假看板：第 i 个请求按 replies[i]（最后一个重复用）回 (状态码, JSON[, "short"])；None 是收了请求不回、直接断开。返回 (地址, 收到的请求)。"""
        hits = []

        class H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _do(self):
                n = int(self.headers.get("Content-Length") or 0)
                hits.append((self.command, self.path, dict(self.headers), self.rfile.read(n) if n else b""))
                r = replies[min(len(hits), len(replies)) - 1]
                if r is None:
                    self.close_connection = True
                    return
                data = json.dumps(r[1]).encode()
                self.send_response(r[0])
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data) + (100 if r[2:] == ("short",) else 0)))     # short：说好的回话体没发完就断开
                self.close_connection = r[2:] == ("short",)
                self.end_headers()
                self.wfile.write(data)
            do_GET = do_POST = do_PUT = _do
        srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        return f"http://127.0.0.1:{srv.server_address[1]}", hits


class CallTest(_Base):
    def test_ca_hint_only_on_cert_failure(self):
        """连不上时只在证书校验没过才说向谁要 CA、写到哪（#96）。"""
        self.assertEqual("", client.ca_hint(["Connection refused", "HTTP 503"]))
        hint = client.ca_hint(["[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed"])
        self.assertIn("向看板管理员要签发内网入口证书的 CA 公钥", hint)
        self.assertIn(str(client.conf_file()), hint)
        with mock.patch.dict(os.environ, {"LABMON_CLIENT": str(self.d / "alt" / "client.toml")}):   # 存到哪与 ca 写什么是同一个路径（自定义 LABMON_CLIENT 时也是）
            ca = self.d / "alt" / "ca" / "ca.crt"
            self.assertIn(f'ca = "{ca}"', client.ca_hint(["CERTIFICATE_VERIFY_FAILED"]))

    def test_report_and_watcher_cli(self):
        base, hits = self.fake([(201, {"rc": 0, "out": "已提交报告"}), (201, {"rc": 0, "out": "已提交分类报告"}),
                                (200, {"reports": []}), (200, {"rc": 0, "out": "已更新处置"})])
        self.servers(base)
        watcher = self.d / "reports.token"
        watcher.write_text("watcher-token\n")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(M.main(["report", "异常", "--evidence", "日志", "--project", "p", "--host", "h"]), 0)
            self.assertEqual(M.main(["report", "摩擦", "--kind", "friction", "--evidence", "说明", "--project", "p"]), 0)
            self.assertEqual(M.main(["report", "--list", "--token-file", str(watcher)]), 0)
            self.assertEqual(M.main(["report", "triage", "R-abc", "accepted", "--issue", "379", "--note", "已采纳"]), 0)
        self.assertEqual((hits[0][0], hits[0][1], hits[0][2]["Authorization"]), ("POST", "/api/report", "Bearer t0k"))
        self.assertEqual(json.loads(hits[0][3]), {"title": "异常", "evidence": "日志", "project": "p", "host": "h", "occurred": None})
        self.assertEqual(json.loads(hits[1][3]), {"title": "摩擦", "evidence": "说明", "project": "p", "host": None, "occurred": None, "kind": "friction"})
        self.assertEqual((hits[2][0], hits[2][1], hits[2][2]["Authorization"]), ("GET", "/api/reports", "Bearer watcher-token"))
        self.assertEqual((hits[3][0], hits[3][1], hits[3][2]["Authorization"]), ("POST", "/api/report/triage", "Bearer t0k"))
        self.assertEqual(json.loads(hits[3][3]), {"report_id": "R-abc", "status": "accepted", "issue": 379, "note": "已采纳"})
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as e:
            M.main(["report", "triage", "R-abc", "accepted", "--issue", "0"])
        self.assertEqual(e.exception.code, 2)
        # 未设 LABMON_TOKEN 时，labmon report triage 优先使用 admin.token
        (self.d / "client.token").write_text("user-tok\n")
        (self.d / "admin.token").write_text("admin-tok\n")
        base2, hits2 = self.fake([(200, {"rc": 0, "out": "已更新处置"})])
        self.servers(base2)
        with mock.patch.dict(os.environ, {"LABMON_TOKEN": ""}), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(M.main(["report", "triage", "R-abc", "duplicate", "--note", "重复"]), 0)
        self.assertEqual(hits2[0][2]["Authorization"], "Bearer admin-tok")

    def test_report_list_exit_codes_split_auth_from_network(self):
        """labmon report --list：令牌不认（401）、作用域不够（403）、令牌文件读不了退出码 4；连不上、备用看板退出码 3（#658）。"""
        watcher = self.d / "reports.token"
        watcher.write_text("watcher-token\n")
        argv = ["report", "--list", "--token-file", str(watcher)]
        cases = [((401, {"error": "令牌无效、已过期或已吊销"}), 4, "令牌无效、已过期或已吊销"),
                 ((403, {"error": "这个令牌没有报告权限"}), 4, "没有报告权限"),
                 ((409, {"error": "看板服务是备用", "standby": True}), 3, "备用")]
        for reply, rc, said in cases:
            base, _ = self.fake([reply])
            self.servers(base)
            with contextlib.redirect_stderr(io.StringIO()) as err:
                self.assertEqual(M.main(argv), rc, reply)
            self.assertIn(said, err.getvalue())
            self.assertNotIn("watcher-token", err.getvalue())
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(M.main(["report", "--list", "--token-file", str(self.d / "没有这个文件")]), 4)
        self.assertIn("读不了令牌文件", err.getvalue())
        self.servers(f"http://127.0.0.1:{closed_port()}")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(M.main(argv), 3)
        self.assertIn("连不上看板服务", err.getvalue())

    def test_report_triage_batch_and_fixed_cli(self):
        """#657：labmon report triage 一次给多个编号走 report_ids；labmon report fixed 用等待的令牌交已关闭单号，只打条数。"""
        base, hits = self.fake([(200, {"rc": 0, "out": "已更新"}), (200, {"rc": 0, "advanced": 2, "pending": 1, "stale": 0, "out": "x"})])
        self.servers(base)
        watcher = self.d / "reports.token"
        watcher.write_text("watcher-token\n")
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(M.main(["report", "triage", "R-a", "R-b", "R-c", "closed", "--note", "上线前的报告"]), 0)
            self.assertEqual(M.main(["report", "fixed", "--token-file", str(watcher), "12", "655"]), 0)
        self.assertEqual(json.loads(hits[0][3]), {"report_ids": ["R-a", "R-b", "R-c"], "status": "closed", "issue": None, "note": "上线前的报告"})
        self.assertEqual((hits[1][1], hits[1][2]["Authorization"]), ("/api/report/fixed", "Bearer watcher-token"))
        self.assertEqual(json.loads(hits[1][3]), {"issues": [12, 655]})
        self.assertIn('"advanced": 2', out.getvalue())
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            M.main(["report", "triage", "R-a", "R-b", "fixd"])           # 状态写错照样被 choices 拦下
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            M.main(["report", "fixed", "0"])

    def test_report_triage_token_file(self):
        """#782：labmon report triage --token-file 使用专用 reports 令牌，不受过期 admin.token 拦截，403 不误导提示 login --admin。"""
        base, hits = self.fake([
            (200, {"rc": 0, "out": "已更新单条\n"}),
            (200, {"rc": 0, "out": "已更新批量\n"}),
            (403, {"error": "这个令牌没有「问题报告」权限"}),
        ])
        self.servers(base)
        watcher = self.d / "reports.token"
        watcher.write_text("watcher-triage-tok\n")
        # 放一份已过期的 admin.token + admin.token.meta，确认 --token-file 不被误拦
        adm = self.d / "admin.token"
        adm.write_text("expired-admin-tok\n")
        client._save_admin_meta(adm, time.time() - 60)
        with mock.patch.dict(os.environ, {"LABMON_TOKEN": ""}), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(M.main(["report", "triage", "R-1", "accepted", "--issue", "782", "--note", "收口", "--token-file", str(watcher)]), 0)
            self.assertEqual(M.main(["report", "triage", "R-1", "R-2", "closed", "--token-file", str(watcher)]), 0)
        self.assertEqual((hits[0][0], hits[0][1], hits[0][2]["Authorization"]), ("POST", "/api/report/triage", "Bearer watcher-triage-tok"))
        self.assertEqual(json.loads(hits[0][3]), {"report_id": "R-1", "status": "accepted", "issue": 782, "note": "收口"})
        self.assertEqual((hits[1][1], hits[1][2]["Authorization"]), ("/api/report/triage", "Bearer watcher-triage-tok"))
        self.assertEqual(json.loads(hits[1][3]), {"report_ids": ["R-1", "R-2"], "status": "closed", "issue": None, "note": None})
        # 传 --token-file 返回 403 时不追加 labmon login --admin 提示，也不泄露令牌原文
        with mock.patch.dict(os.environ, {"LABMON_TOKEN": ""}), contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(M.main(["report", "triage", "R-1", "closed", "--token-file", str(watcher)]), 3)
        self.assertIn("没有「问题报告」权限", err.getvalue())
        self.assertNotIn("labmon login --admin", err.getvalue())
        self.assertNotIn("watcher-triage-tok", err.getvalue())
        # 令牌文件读不了返回退出码 3 且打中文错误
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(M.main(["report", "triage", "R-1", "closed", "--token-file", str(self.d / "missing.token")]), 3)
        self.assertIn("读不了令牌文件", err.getvalue())

    def test_fallback_and_backoff(self):
        # 第一个地址连不上、第二个先 503 两次：做两遍也没事的 GET 依次试、退避 1、2 秒后拿到
        url, hits = self.fake([(503, {"error": "忙"}), (503, {}), (200, {"ok": 1})])
        self.servers(f"http://127.0.0.1:{closed_port()}", url)
        slept = []
        with mock.patch.object(client.time, "sleep", slept.append):
            self.assertEqual(client.call("GET", "/x", patience=30), {"ok": 1})
        self.assertEqual((slept, len(hits)), ([1.0, 2.0], 3))
        self.assertEqual(hits[0][2]["Authorization"], "Bearer t0k")              # 令牌只在头里
        self.assertEqual(hits[0][1], "/x")
        with mock.patch.object(client.time, "sleep", slept.append), self.assertRaises(client.Unreachable) as e:
            self.servers(f"http://127.0.0.1:{closed_port()}")
            client.call("GET", "/x", patience=0)                               # patience 0：各试一遍就算
        self.assertIn("连不上看板服务（试过 http://127.0.0.1:", str(e.exception))

    def test_write_not_retried_after_sent(self):
        # 会改东西的：503（没进到处理）重试；发出去之后回话断了不重试，照实报不知道做成没有
        url, hits = self.fake([(503, {}), (200, {"rc": 0})])
        self.servers(url)
        with mock.patch.object(client.time, "sleep", lambda s: None):
            self.assertEqual(client.call("POST", "/api/x", {"a": 1}), {"rc": 0})
        self.assertEqual([h[3] for h in hits], [b'{"a": 1}'] * 2)
        url, hits = self.fake([None, (200, {"rc": 0})])
        self.servers(url)
        with mock.patch.object(client.time, "sleep", lambda s: None), self.assertRaises(client.Unreachable) as e:
            client.call("POST", "/api/x", {"a": 1})
        self.assertTrue(e.exception.lost)
        self.assertIn("不知道做成没有", str(e.exception))
        self.assertEqual(len(hits), 1)

    def test_error_body_cut(self):
        # 回了 503 的头、回话体没收全就断了：当 503 退避重试（不带着 IncompleteRead 逃出 call，wait 照样按门槛报 server_unreachable）
        url, hits = self.fake([(503, {"error": "忙"}, "short"), (200, {"ok": 1})])
        self.servers(url)
        with mock.patch.object(client.time, "sleep", lambda s: None):
            self.assertEqual(client.call("GET", "/x"), {"ok": 1})
        self.assertEqual(len(hits), 2)

    def test_standby_and_errors(self):
        # 备用的看板服务（#163）回 409 standby：接着试下一个；都是备用当场报 409、不退避；别的 4xx 抛 Failed 带原因
        sb, _ = self.fake([(409, {"error": "这台是备用：主是 b-1", "standby": True})])
        ok, hits = self.fake([(200, {"rc": 0})])
        self.servers(sb, ok)
        self.assertEqual(client.call("POST", "/api/x"), {"rc": 0})
        self.servers(sb)
        with mock.patch.object(client.time, "sleep", lambda s: self.fail("不该退避")), self.assertRaises(client.Failed) as e:
            client.call("POST", "/api/x")
        self.assertEqual((e.exception.code, e.exception.msg), (409, "这台是备用：主是 b-1"))
        bad, _ = self.fake([(403, {"error": "这个令牌没有「管理员」权限"})])
        self.servers(bad)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(client.run("POST", "/api/borrow", {}, admin=True), 3)
        self.assertIn("这个令牌没有「管理员」权限；这类事要管理员在内网入口做", err.getvalue())

    def test_admin_401_says_login_admin(self):
        # 要管理员的命令 401（admin.token 过期、吊销）：那句指到 labmon login --admin，不是只更新 client.token 的两条路（#191，PR #192 审查）
        os.environ.pop("LABMON_TOKEN")
        (self.d / "admin.token").write_text("old\n")
        url, _ = self.fake([(401, {"error": "令牌无效、已过期或已吊销"})])
        self.servers(url)
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(client.run("POST", "/api/borrow", {}, admin=True), 3)
        self.assertIn("令牌无效、已过期或已吊销；这条命令要管理员令牌", err.getvalue())
        self.assertIn(f"labmon login --admin（1 小时的 admin 令牌，写到 {self.d / 'admin.token'}）", err.getvalue())
        self.assertNotIn("--scope project", err.getvalue())

    def test_admin_login_meta_and_expired_hint(self):
        # labmon login --admin 旁记到期时刻（不落盘令牌原文），过期后要管理员的命令直接提示过期时刻与重跑，不发请求（#136）
        os.environ.pop("LABMON_TOKEN")
        t0 = 1795000000
        until = t0 + 3600
        secret_tok = "adm-secret-token-value"
        url, _ = self.fake([
            (200, {"ok": 1}),
            (200, {"token": secret_tok, "name": "命令行（管理员）", "scopes": ["admin"], "until": until}),
            (200, {"ok": 1}),
        ])
        self.servers(url)
        with mock.patch("getpass.getpass", return_value="pw"), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(client.login(name="boss", admin=True), 0)
        meta_path = client.admin_meta_file()
        self.assertTrue(meta_path.is_file())
        self.assertEqual(meta_path.stat().st_mode & 0o777, 0o600)
        raw_meta = meta_path.read_text()
        self.assertNotIn(secret_tok, raw_meta)
        self.assertEqual(json.loads(raw_meta)["until"], until)

        url2, hits = self.fake([(200, {"rc": 0})])
        self.servers(url2)

        # 未过期：正常发请求
        with mock.patch.object(client.time, "time", return_value=until - 10):
            self.assertEqual(client.call("POST", "/api/borrow", {}, admin=True), {"rc": 0})
        self.assertEqual(len(hits), 1)
        hits.clear()

        # 已过期：直接抛 401，不发请求，提示具体过期时刻与重跑命令
        err = io.StringIO()
        with mock.patch.object(client.time, "time", return_value=until + 1), contextlib.redirect_stderr(err):
            self.assertEqual(client.run("POST", "/api/borrow", {}, admin=True), 3)
        self.assertEqual(hits, [])
        self.assertIn(f"admin.token 已于 {client.config.fmt_time(until)} 过期", err.getvalue())
        self.assertIn("labmon login --admin", err.getvalue())
        self.assertNotIn(secret_tok, err.getvalue())

        # 非管理员命令不受 admin.token 过期影响
        (self.d / "client.token").write_text("proj-tok\n")
        with mock.patch.object(client.time, "time", return_value=until + 1):
            self.assertEqual(client.call("GET", "/api/hosts", admin=False), {"rc": 0})
        self.assertEqual(len(hits), 1)
        hits.clear()

        # 设了 LABMON_TOKEN 或外部替换了 admin.token：不误拦
        with mock.patch.dict(os.environ, {"LABMON_TOKEN": "override"}), mock.patch.object(client.time, "time", return_value=until + 1):
            self.assertEqual(client.call("POST", "/api/borrow", {}, admin=True), {"rc": 0})
        self.assertEqual(len(hits), 1)
        hits.clear()

        adm_file = client.token_file(True)
        adm_file.write_text("fresh-manual-token\n")
        st = adm_file.stat()
        os.utime(adm_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000_000))
        with mock.patch.object(client.time, "time", return_value=until + 1):
            self.assertEqual(client.call("POST", "/api/borrow", {}, admin=True), {"rc": 0})
        self.assertEqual(len(hits), 1)

    def test_env_proxy_ignored(self):
        # 环境里配了代理（Claude 应用里 HTTPS_PROXY 指向 Clash，NO_PROXY 没有看板的地址，#195）：连看板一律直连，代理一个请求也收不到。
        # 命令行（call、login）、部署脚本的远端模式、冷备的 pull 都经 client.opener
        proxy, via = self.fake([(502, {"error": "代理断了"})])
        url, hits = self.fake([(200, {"ok": 1, "token": "t1", "name": "命令行", "scopes": ["project"]})])
        self.servers(url)
        for k in ("no_proxy", "NO_PROXY"):
            os.environ.pop(k, None)
        os.environ.update({k: proxy for k in ("http_proxy", "HTTP_PROXY", "https_proxy", "HTTPS_PROXY", "all_proxy", "ALL_PROXY")})
        self.assertEqual(client.call("GET", "/x", patience=0)["ok"], 1)
        with mock.patch("getpass.getpass", return_value="pw"), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(client.login(name="u"), 0)
        spec = importlib.util.spec_from_file_location("deploy_195", Path(__file__).resolve().parents[1] / "tools" / "deploy.py")
        DP = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(DP)
        with mock.patch.dict(DP.TARGET, {"url": url, "ca": None}):
            self.assertEqual(DP.http("GET", "/y")[0], 200)
        with mock.patch.dict(os.environ, {"LABMON_BACKUPS": str(self.d / "bk")}):
            backup.pull(url)                                                      # 回的不是备份包：只看请求去了哪
        self.assertEqual(via, [])
        self.assertEqual([h[1] for h in hits], ["/x", "/api/login", "/api/tokens/add", "/api/logout", "/y", "/api/admin/backup"])

    def test_login_need_setup_and_expired_hints(self):
        # #841：labmon login 收到 409 need_setup 打印中文提示与 /login?setup&name= 链接（绝不含设置码）；
        # 收到 400 setup_expired 提示找管理员重发；且 client.call 不把无 standby 的 409 当备用重试
        code_raw = "ABCD-EFGH-JKLM"
        u1, hits1 = self.fake([(409, {"error": "你输入的是设置码，不是登录口令；请先用它设置个人口令", "need_setup": True})])
        self.servers(u1)
        err = io.StringIO()
        with mock.patch("getpass.getpass", return_value=code_raw), contextlib.redirect_stderr(err):
            self.assertEqual(client.login(name="amy"), 3)
        out = err.getvalue()
        self.assertIn(f"{u1}/login?setup&name=amy", out)
        self.assertIn("未计入错误次数", out)
        self.assertNotIn(code_raw, out)
        self.assertEqual(len(hits1), 1)

        # client.call 对无 standby:true 的 409 直接抛 Failed，不轮换备用地址
        u2, hits2 = self.fake([(200, {"ok": 1})])
        self.servers(u1, u2)
        with self.assertRaises(client.Failed) as e:
            client.call("POST", "/api/login", {"name": "amy", "password": code_raw}, patience=0)
        self.assertEqual((e.exception.code, e.exception.data.get("need_setup")), (409, True))
        self.assertEqual(hits2, [])

        # setup_expired 清晰提示找管理员重发
        u3, _ = self.fake([(400, {"error": "你输入的是已过期的设置码（24 小时有效），请管理员在「人员与账号」里重新生成", "setup_expired": True})])
        self.servers(u3)
        err2 = io.StringIO()
        with mock.patch("getpass.getpass", return_value=code_raw), contextlib.redirect_stderr(err2):
            self.assertEqual(client.login(name="amy"), 3)
        self.assertIn("已过期", err2.getvalue())
        self.assertIn("人员与账号", err2.getvalue())
        self.assertNotIn(code_raw, err2.getvalue())

    def test_token_files(self):
        # 没有 LABMON_TOKEN：client.token；要管理员的先 admin.token
        os.environ.pop("LABMON_TOKEN")
        self.servers("http://127.0.0.1:1")
        (self.d / "client.token").write_text("proj\n")
        self.assertEqual((client.token(), client.token(admin=True)), ("proj", "proj"))
        (self.d / "admin.token").write_text("adm\n")
        self.assertEqual((client.token(), client.token(admin=True)), ("proj", "adm"))
        self.assertEqual(client.urls("p1"), ["http://127.0.0.1:1/p/p1/"])
        self.assertEqual(client.urls(), ["http://127.0.0.1:1/"])


class SessionIdTest(unittest.TestCase):
    def test_env_then_ancestor_skipping_shells(self):
        # 会话标识（#142）：环境变量优先；没有就从父进程往上跳过 shell 与包装，取第一个别的祖先；只发哈希、同一祖先一样
        tree = {10: (9, "zsh", "t10"), 9: (8, "-bash", "t9"), 8: (1, "claude", "t8"), 20: (8, "nohup", "t20")}
        with mock.patch.dict(os.environ, {"LABMON_SESSION": "", "CLAUDE_CODE_SESSION_ID": ""}), mock.patch.object(client, "_proc", tree.get):
            with mock.patch.object(client.os, "getppid", return_value=10):
                a = client.session_id()
            with mock.patch.object(client.os, "getppid", return_value=20):
                b = client.session_id()
            with mock.patch.object(client.os, "getppid", return_value=99):
                none = client.session_id()
            os.environ["CLAUDE_CODE_SESSION_ID"] = "abc"
            c = client.session_id()
            os.environ["LABMON_SESSION"] = "mine"
            d = client.session_id()
        self.assertEqual(a, b)
        self.assertEqual(len(a), 16)
        self.assertIsNone(none)
        self.assertNotIn(c, (a, d))


class BoardTest(_Base):
    """经临时看板服务（fixtures.board）。"""

    def setUp(self):
        super().setUp()
        (self.d / "proj").mkdir()
        self.cfg = self.d / "proj" / "monitor.toml"
        self.cfg.write_text('id = "p1"\n')
        register(self.cfg)
        self.snap([])

    def snap(self, alerts):
        save_json(PJ.out_dir("p1") / "snapshot.json", {"id": "p1", "generated": time.time(), "alerts": alerts, "hosts": [], "lanes": [], "jobs": []})

    def test_project_token_cannot_borrow_or_touch_hosts(self):
        board(self)
        for argv in (["borrow", "s1", "--until", "+1h"], ["drain", "h1"], ["worker", "stop", "h1"], ["host", "return", "h1"]):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(M.main(argv), 3, argv)
            self.assertIn("labmon login --admin", err.getvalue(), argv)

    def test_long_poll_events_and_rid(self):
        # 看板那边挂着：快照里出了告警就回（不等满）；回话丢了带同一个请求号再来，回上次那份（已记成报过的不漏）；接着来的下一件照样报
        board(self)
        a1, a2 = {"key": "a1", "msg": "一"}, {"key": "a2", "msg": "二"}
        threading.Timer(0.5, self.snap, [[a1]]).start()
        t0 = time.time()
        r = client.call("POST", "/api/wait", {"project": "p1", "hold": 10, "rid": "r1"}, timeout=30, idem=True)
        self.assertEqual(r["new"], {"a1": "一"})
        self.assertLess(time.time() - t0, 5)
        self.assertEqual(client.call("POST", "/api/wait", {"project": "p1", "hold": 0, "rid": "r1"}, idem=True)["new"], {"a1": "一"})
        self.assertEqual(client.call("POST", "/api/wait", {"project": "p1", "hold": 0, "rid": "r2"}, idem=True)["new"], {})
        threading.Timer(0.5, self.snap, [[a1, a2]]).start()
        self.assertEqual(client.call("POST", "/api/wait", {"project": "p1", "hold": 10, "rid": "r3"}, timeout=30, idem=True)["new"], {"a2": "二"})
        with self.assertRaises(client.Failed) as e:
            client.call("POST", "/api/wait", {"project": "nope", "hold": 0}, idem=True)
        self.assertEqual(e.exception.code, 404)

    def test_one_reply_per_request(self):
        # 命令行的接口回一次就完：不在 200 之后再补一个 404（原始 socket 收全部字节，只有一个状态行）
        board(self)
        port = int(client.servers()[0]["url"].rsplit(":", 1)[1])
        body = json.dumps({"project": "p1", "hold": 0}).encode()
        with socket.create_connection(("127.0.0.1", port), timeout=10) as s:
            s.sendall(b"POST /api/wait HTTP/1.1\r\nHost: 127.0.0.1:%d\r\nAuthorization: Bearer %s\r\nContent-Type: application/json\r\n"
                      b"Content-Length: %d\r\nConnection: close\r\n\r\n" % (port, os.environ["LABMON_TOKEN"].encode(), len(body)) + body)
            raw = b""
            while True:
                b = s.recv(65536)
                if not b:
                    break
                raw += b
        self.assertRegex(raw[:20], rb"^HTTP/1\.[01] 200 ")
        self.assertEqual(raw.count(b"HTTP/1."), 1, raw)

    def test_wait_one_session_per_project(self):
        # 一个项目只让一个会话等（#142）：别的会话来回 409、不领告警（告警留给正在等的那个）；同一会话重连、同时挂的照常；
        # --take 接手后原来那个正挂着的那次下一轮就被挡；正在等的满 WAIT_GONE_S 没来就让出；不带标识的（旧客户端）不挡也不占
        board(self)
        go = lambda sess, **kw: client.call("POST", "/api/wait", {"project": "p1", "hold": 0, "session": sess, **kw}, idem=True)   # noqa: E731
        self.assertEqual(go("A")["new"], {})
        self.snap([{"key": "a1", "msg": "一"}])
        with self.assertRaises(client.Failed) as e:
            go("B")
        self.assertEqual(e.exception.code, 409)
        self.assertIn("已有另一个会话在挂 labmon wait", e.exception.msg)
        self.assertIn("--take", e.exception.msg)
        out = PJ.out_dir("p1")
        self.assertEqual(W.dup_refused(out)["a"], "boss")                        # 给用户的 wait_dup 按它出
        self.assertEqual(go("A")["new"], {"a1": "一"})                          # 被挡的那次没领走告警
        self.assertEqual(go(None)["new"], {})                                   # 旧客户端：不挡
        self.assertEqual(W.load_json(W.state_file(out), {})["holder"]["s"], "A")  # 也不占
        # --take：B 接手；A 正挂着的那次下一轮被挡，说法是“改由另一个会话等了”
        res = {}
        held = threading.Thread(target=lambda: res.update(r=self._catch(lambda: client.call(
            "POST", "/api/wait", {"project": "p1", "hold": 10, "session": "A"}, timeout=30, idem=True))))
        with mock.patch.object(W, "POLL_S", 0.5):
            held.start()
            time.sleep(0.8)
            self.assertEqual(go("B", take=True)["new"], {})
            held.join()
        self.assertEqual(res["r"].code, 409)
        self.assertIn("改由另一个会话等了", res["r"].msg)
        with self.assertRaises(client.Failed) as e:
            go("A")                                                               # A 再挂：同样挡下，不当成“另有人想等”
        self.assertIn("改由另一个会话等了", e.exception.msg)
        # B 满 WAIT_GONE_S 没来：让出，C 直接接上
        st = W.load_json(W.state_file(out), {})
        st["holder"]["t"] -= W.WAIT_GONE_S + 1
        W.save_json(W.state_file(out), st)
        self.assertIsNone(W.dup_refused(out))                                    # 正在等的不在了：不再说“被拦下”
        self.assertEqual(go("C")["new"], {})

    def test_wait_same_session_replaces_plain_wait(self):
        # 同一会话只留一个普通 wait（#165）：新普通 wait 直接接替，旧的下一轮 409 退出、不领告警、不记 refused（不出 wait_dup）；
        # wait --job 与旧客户端（不带 wid）可并存；跨会话仍按 #142 挡下
        board(self)
        go = lambda sess, **kw: client.call("POST", "/api/wait", {"project": "p1", "hold": 0, "session": sess, **kw}, idem=True)   # noqa: E731
        out = PJ.out_dir("p1")
        self.assertEqual(go("A", wid="w1")["new"], {})
        # W1 长轮询挂着期间，同会话起了新普通 wait W2 接替；新告警出现时 W1 被 409 挡下且不领告警，告警留给 W2
        res = {}
        held = threading.Thread(target=lambda: res.update(r=self._catch(lambda: client.call(
            "POST", "/api/wait", {"project": "p1", "hold": 10, "session": "A", "wid": "w1"}, timeout=30, idem=True))))
        with mock.patch.object(W, "POLL_S", 0.5):
            held.start()
            time.sleep(0.3)
            self.assertEqual(go("A", wid="w2")["new"], {})
            self.snap([{"key": "a1", "msg": "一"}])
            held.join()
        self.assertEqual(res["r"].code, 409)
        self.assertIn("已由本会话的新 wait 接替", res["r"].msg)
        self.assertIsNone(W.dup_refused(out))                                    # 同会话接替不记 refused，不出 wait_dup
        self.assertEqual(go("A", wid="w2")["new"], {"a1": "一"})                 # 被挡的 W1 没领走告警
        with self.assertRaises(client.Failed) as e:
            go("A", wid="w1")                                                    # W1 下一轮/重连再来仍被挡，不反踢 W2
        self.assertEqual(e.exception.code, 409)
        self.assertIn("已由本会话的新 wait 接替", e.exception.msg)
        self.assertIsNone(W.dup_refused(out))
        # 再来第三个普通 wait W3：W1 与 W2 再来均被挡
        self.assertEqual(go("A", wid="w3")["new"], {})
        for old_wid in ("w1", "w2"):
            with self.assertRaises(client.Failed) as e:
                go("A", wid=old_wid)
            self.assertEqual(e.exception.code, 409)
            self.assertIn("已由本会话的新 wait 接替", e.exception.msg)
        # wait --job（即使带了 wid 也忽略）与旧客户端（不带 wid）均可与 W3 并存，且不覆盖 holder.w
        self.assertEqual(go("A", jobs=["x"], wid="wj")["new"], {})
        self.assertEqual(go("A")["new"], {})
        self.assertEqual(W.load_json(W.state_file(out), {})["holder"]["w"], "w3")
        self.assertEqual(go("A", wid="w3")["new"], {})
        # 跨会话仍按 #142 挡下（普通 wait 与 wait --job 均挡），并记 refused
        for extra in ({"wid": "wb1"}, {"jobs": ["x"]}):
            with self.assertRaises(client.Failed) as e:
                go("B", **extra)
            self.assertEqual(e.exception.code, 409)
            self.assertIn("已有另一个会话在挂 labmon wait", e.exception.msg)
        self.assertEqual(W.dup_refused(out)["a"], "boss")
        # 先挂 wait --job 再挂普通 wait：--take 接手后同会话普通 wait 照样互斥，wait --job 不受影响
        self.assertEqual(go("C", jobs=["x"], take=True)["new"], {})
        self.assertEqual(go("C", wid="wc1")["new"], {})
        self.assertEqual(go("C", wid="wc2")["new"], {})
        with self.assertRaises(client.Failed) as e:
            go("C", wid="wc1")
        self.assertEqual(e.exception.code, 409)
        self.assertIn("已由本会话的新 wait 接替", e.exception.msg)
        self.assertEqual(go("C", jobs=["x"])["new"], {})

    @staticmethod
    def _catch(f):
        try:
            return f()
        except client.Failed as e:
            return e

    def test_wait_busy(self):
        # 同时挂着的满了：503，客户端退避
        with mock.patch.object(W, "_SLOTS", threading.BoundedSemaphore(1)):
            W._SLOTS.acquire()
            with self.assertRaises(W.Busy):
                W.wait("p1")

    def test_wait_slots_per_account(self):
        # 一个普通账号同时挂着的 wait 最多 ACCOUNT_SLOTS 个（#18）：再来回 429（是他自己挂多了，不当看板忙退避）；挂着的回了就让出；管理员只受全局 SLOTS 限
        board(self, name="amy", role="user")
        PJ.set_owner("p1", "amy", "测试")
        with mock.patch.object(W, "ACCOUNT_SLOTS", 1):
            held = threading.Thread(target=client.call, args=("POST", "/api/wait", {"project": "p1", "hold": 3}), kwargs={"timeout": 30, "idem": True})
            held.start()
            time.sleep(0.5)
            with self.assertRaises(client.Failed) as e:
                client.call("POST", "/api/wait", {"project": "p1", "hold": 0}, idem=True, patience=0)
            self.assertEqual(e.exception.code, 429)
            self.assertIn("这个账号同时挂着", e.exception.msg)
            boss = threading.Thread(target=W.wait, args=("p1",), kwargs={"hold": 0, "account": None})   # 管理员（account=None）不按账号数
            boss.start()
            boss.join()
            held.join()
            self.assertEqual(client.call("POST", "/api/wait", {"project": "p1", "hold": 0}, idem=True)["new"], {})
        self.assertEqual(W._HELD, {})

    def test_wait_first_round_config_error(self):
        # 第一轮推上去就被看板拒（配置不对，400）：同以前读配置出错，退出 3
        board(self)
        self.cfg.write_text('id = "p1"\nalerts = 5\n')
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(M.cmd_wait(str(self.cfg)), 3)
        self.assertIn("配置错误：", err.getvalue())

    def test_no_token_says_what_to_do(self):
        # 命令行没有令牌（或令牌不认）：看板回 401，wait 退出 3，那句话写明交给用户、跑哪条（#191；以前只有「要先登录」）
        board(self)
        os.environ.pop("LABMON_TOKEN")
        err = io.StringIO()
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
            self.assertEqual(M.cmd_wait(str(self.cfg)), 3)
        msg = err.getvalue()
        self.assertIn("要先登录；命令行要一个令牌，这步交给用户做", msg)
        self.assertIn("labmon login", msg)
        self.assertIn(f"labmon user token <看板账号> --scope project --out {client.token_file()}", msg)
        os.environ["LABMON_TOKEN"] = "bad"
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.assertEqual(M.main(["check", "-c", str(self.cfg)]), 3)
        self.assertIn("令牌无效、已过期或已吊销；环境变量 LABMON_TOKEN 里的令牌看板不认", err.getvalue())

    def test_wait_server_unreachable(self):
        # 连不上看板：退避重试；过了门槛（config.stale_limit，测试换成 0.5 秒）只往 stderr 提示一次、不退出（#154）；
        # 连着满 WAIT_OFFLINE_MAX_S（测试换成 1.5 秒）才以 server_unreachable 告警退出 1，写着马上重挂
        self.servers(f"http://127.0.0.1:{closed_port()}")
        out, err, slept = io.StringIO(), io.StringIO(), []
        real = time.sleep
        with mock.patch.object(M, "stale_limit", lambda *a: 0.5), mock.patch.object(M, "WAIT_OFFLINE_MAX_S", 1.5), \
                mock.patch.object(M.time, "sleep", lambda s: (slept.append(s), real(0.3))), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(M.cmd_wait(str(self.cfg)), 1)
        self.assertIn("[server_unreachable] 连不上看板服务已", out.getvalue())
        self.assertIn("马上重挂 labmon wait", out.getvalue())
        self.assertEqual(err.getvalue().count("接着重试，连回来报 server_back"), 1)
        self.assertGreater(len(slept), 3)                                       # 过了 0.5 秒的门槛还在重试
        self.assertEqual(slept[:2], [1.0, 2.0])

    def test_wait_server_back(self):
        # 断网过了门槛又连上（#154）：不退出，连回来那一轮报 server_back（退出 1），请求号接得上（断着时同一个号重试）；短暂闪断不报
        clock = [1000.0]
        fake = mock.Mock(wraps=time)
        fake.time.side_effect = lambda: clock[0]
        fake.sleep.side_effect = lambda s: clock.__setitem__(0, clock[0] + 60)
        down = client.Unreachable("连不上")
        calls = [down, down, down, down, {"new": {}, "watch": None}]
        with mock.patch.object(M, "_sync", return_value={"act": "same"}), mock.patch.object(M.client, "call", side_effect=calls) as http, \
                mock.patch.object(M, "stale_limit", lambda *a: 120), mock.patch.object(M, "time", fake), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(M.cmd_wait(str(self.cfg)), 1)
        self.assertIn("[server_back] 看板服务又连上了", out.getvalue())
        self.assertEqual(len({c.args[2]["rid"] for c in http.call_args_list}), 1)
        calls = [down, {"new": {}}, {"new": {"a": "一"}}]                         # 闪断（没过门槛）：不报
        with mock.patch.object(M, "_sync", return_value={"act": "same"}), mock.patch.object(M.client, "call", side_effect=calls), \
                mock.patch.object(M, "stale_limit", lambda *a: 120), mock.patch.object(M, "time", fake), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(M.cmd_wait(str(self.cfg)), 1)
        self.assertNotIn("server_back", out.getvalue())
        self.assertIn("[a] 一", out.getvalue())


class EphemeralUrlsTest(unittest.TestCase):
    """#435：[server].ephemeral_urls 校验、GET /api/me 下发与 labmon url 自动拼接展示及离线降级。"""

    def setUp(self):
        self.d = Path(tempfile.mkdtemp(prefix="labmon_ephemeral_urls_"))
        self.old = dict(os.environ)
        os.environ["LABMON_STATE"] = str(self.d / "state")
        os.environ["LABMON_HOSTS"] = str(self.d / "hosts.toml")
        os.environ["LABMON_CLIENT"] = str(self.d / "client.toml")
        os.environ.pop("LABMON_TOKEN", None)

    def tearDown(self):
        os.environ.clear()
        os.environ.update(self.old)
        shutil.rmtree(self.d, ignore_errors=True)

    def _write_hosts(self, text: str):
        (self.d / "hosts.toml").write_text(text, encoding="utf-8")

    def _write_client(self, *urls: str):
        (self.d / "client.toml").write_text("".join(f'[[servers]]\nurl = "{u}"\n' for u in urls), encoding="utf-8")

    def test_config_server_ephemeral_urls(self):
        # 1. 未写时默认空列表
        self._write_hosts("[server]\n")
        self.assertEqual(config.server()["ephemeral_urls"], [])

        # 2. 合法 https:// URL：去尾斜杠、保留路径前缀、保序去重
        self._write_hosts(
            '[server]\n'
            'ephemeral_urls = [\n'
            '  "https://edge1.example.com/",\n'
            '  "https://edge2.example.com/pfx///",\n'
            '  "https://edge1.example.com",\n'
            '  "https://203.0.113.9:8443/ep",\n'
            ']\n'
        )
        self.assertEqual(
            config.server()["ephemeral_urls"],
            ["https://edge1.example.com", "https://edge2.example.com/pfx", "https://203.0.113.9:8443/ep"],
        )

        # 3. 各类非法输入均抛 ConfigError
        bad_cases = [
            'ephemeral_urls = "https://edge.example.com"\n',                 # 非列表
            'ephemeral_urls = [123]\n',                                      # 非字符串元素
            'ephemeral_urls = [""]\n',                                       # 空串
            'ephemeral_urls = ["http://edge.example.com"]\n',                # 非 https
            'ephemeral_urls = [" https://edge.example.com"]\n',              # 含空白
            'ephemeral_urls = ["https://edge.example.com/a b"]\n',           # 含空格
            'ephemeral_urls = ["https://edge.example.com\\n"]\n',            # 含控制字符
            'ephemeral_urls = ["https://a.example.com,https://b.example.com"]\n',  # 含逗号
            'ephemeral_urls = ["https://user:pass@edge.example.com"]\n',     # 含凭据
            'ephemeral_urls = ["https://edge.example.com?a=1"]\n',           # 含 query
            'ephemeral_urls = ["https://edge.example.com/pfx?"]\n',          # 含空 query 分隔符
            'ephemeral_urls = ["https://edge.example.com#frag"]\n',          # 含 fragment
            'ephemeral_urls = ["https://edge.example.com/pfx#"]\n',          # 含空 fragment 分隔符
            'ephemeral_urls = ["https://edge.example.com:70000"]\n',         # 端口越界
            'ephemeral_urls = ["https://"]\n',                               # 缺主机名
        ]
        for body in bad_cases:
            with self.subTest(body=body.strip()):
                self._write_hosts("[server]\n" + body)
                with self.assertRaises(config.ConfigError):
                    config.server()

    def test_api_me_ephemeral_urls(self):
        from labmon import serve as SV

        self._write_hosts(
            '[server]\n'
            'ephemeral_urls = ["https://edge.example.com/", "https://edge2.example.com/pfx"]\n'
        )
        boss_tok = make_token("boss", role="admin", scopes=("read",))
        amy_tok = make_token("amy", role="user", scopes=("read",))

        def start_srv(conf):
            srv = SV.Server(("127.0.0.1", 0), conf=conf)
            threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            return f"http://127.0.0.1:{srv.server_address[1]}"

        with mock.patch.object(SV, "log", lambda msg: None):
            # 配置了 ephemeral_urls：管理员与普通用户均可获取，未登录拒 401
            base = start_srv(config.server())
            self._write_client(base)
            for tok in (boss_tok, amy_tok):
                os.environ["LABMON_TOKEN"] = tok
                me = client.call("GET", "/api/me", patience=0)
                self.assertEqual(me["ephemeral_urls"], ["https://edge.example.com", "https://edge2.example.com/pfx"])
            os.environ.pop("LABMON_TOKEN", None)
            with self.assertRaises(client.Failed) as ctx:
                client.call("GET", "/api/me", patience=0)
            self.assertEqual(ctx.exception.code, 401)

            # 未配置 ephemeral_urls：返回 []
            base_empty = start_srv({})
            self._write_client(base_empty)
            os.environ["LABMON_TOKEN"] = boss_tok
            me_empty = client.call("GET", "/api/me", patience=0)
            self.assertEqual(me_empty["ephemeral_urls"], [])

    def test_labmon_url_ephemeral_and_json(self):
        # 服务端下发 ephemeral_urls，客户端同时配了内网入口与公网入口：
        # 边缘入口在前、原公网入口根地址在后，排除内网入口并去重
        self._write_client(
            "https://10.0.0.5:8443",
            "https://dashboard-host.lab:8443",
            "https://edge.example.com",
            "https://tx.example/pfx",
            "https://203.0.113.7/lab",
        )
        os.environ["LABMON_TOKEN"] = "tok"
        fake_me = {"ephemeral_urls": ["https://edge.example.com/", "https://edge2.example.com"]}
        with mock.patch.object(client, "call", return_value=fake_me):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(M.main(["url", "proj-a"]), 0)
            lines = out.getvalue().strip().splitlines()
            self.assertEqual(lines[0], "https://10.0.0.5:8443/p/proj-a/")
            self.assertEqual(lines[3], "https://tx.example/pfx/p/proj-a/")
            self.assertEqual(
                lines[-1],
                "推模式入口（Colab LABMON_URL）：https://edge.example.com,https://edge2.example.com,https://tx.example/pfx,https://203.0.113.7/lab",
            )

            # 省略 project 且使用 --json
            out_j = io.StringIO()
            with contextlib.redirect_stdout(out_j):
                self.assertEqual(M.main(["url", "--json"]), 0)
            data = json.loads(out_j.getvalue())
            self.assertIsNone(data["project"])
            self.assertEqual(data["urls"][0], "https://10.0.0.5:8443/")
            self.assertEqual(data["ephemeral_urls"], ["https://edge.example.com", "https://edge2.example.com"])
            self.assertEqual(
                data["labmon_url"],
                "https://edge.example.com,https://edge2.example.com,https://tx.example/pfx,https://203.0.113.7/lab",
            )

        # 服务端未配置 ephemeral_urls：文本不打印推模式行，--json 仍给出原公网入口
        with mock.patch.object(client, "call", return_value={"ephemeral_urls": []}):
            out2 = io.StringIO()
            with contextlib.redirect_stdout(out2):
                self.assertEqual(M.main(["url", "proj-a"]), 0)
            self.assertNotIn("推模式入口", out2.getvalue())

            out2_j = io.StringIO()
            with contextlib.redirect_stdout(out2_j):
                self.assertEqual(M.main(["url", "proj-a", "--json"]), 0)
            data2 = json.loads(out2_j.getvalue())
            self.assertEqual(data2["project"], "proj-a")
            self.assertEqual(data2["ephemeral_urls"], [])
            self.assertEqual(data2["labmon_url"], "https://edge.example.com,https://tx.example/pfx,https://203.0.113.7/lab")

    def test_labmon_url_offline_degrade(self):
        # 1. 连不上看板：静默降级、退出码 0、stderr 为空
        self._write_client(f"http://127.0.0.1:{closed_port()}", "https://tx.example/pfx")
        os.environ["LABMON_TOKEN"] = "tok"
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(client, "call", side_effect=client.Unreachable("连不上")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(M.main(["url", "p1"]), 0)
        self.assertEqual(err.getvalue(), "")
        self.assertIn("https://tx.example/pfx/p/p1/", out.getvalue())
        self.assertNotIn("推模式入口", out.getvalue())

        # 2. 令牌 401：同样静默降级
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(client, "call", side_effect=client.Failed(401, "未登录")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(M.main(["url", "p1", "--json"]), 0)
        self.assertEqual(err.getvalue(), "")
        data = json.loads(out.getvalue())
        self.assertEqual(data["ephemeral_urls"], [])
        self.assertEqual(data["labmon_url"], "https://tx.example/pfx")

        # 3. 无令牌：不发请求直接离线返回
        os.environ.pop("LABMON_TOKEN", None)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(client, "call", side_effect=AssertionError("无令牌不应发起网络请求")), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(M.main(["url", "p1"]), 0)
        self.assertEqual(err.getvalue(), "")
        self.assertIn("https://tx.example/pfx/p/p1/", out.getvalue())

    def test_labmon_url_merges_board_urls_public_and_filters_unsafe(self):
        """#851：client.url_info() 自动合并 /api/me 的合法公网 board_urls.public，保序去重并过滤私网/非法 URL。"""
        # 1. 本机仅配内网入口，/api/me 下发带子路径前缀的合法公网 board_urls.public
        self._write_client("https://10.0.0.5:8443", "https://dashboard.local:8443")
        os.environ["LABMON_TOKEN"] = "tok"
        fake_me = {
            "ephemeral_urls": [],
            "board_urls": {"lan": "https://10.0.0.5:8443", "public": "https://board.example.com/prefix/"},
        }
        with mock.patch.object(client, "call", return_value=fake_me):
            info = client.url_info("proj-a")
            self.assertEqual(info["ephemeral_urls"], [])
            self.assertEqual(info["labmon_url"], "https://board.example.com/prefix")
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(M.main(["url", "proj-a"]), 0)
            self.assertIn("推模式入口（Colab LABMON_URL）：https://board.example.com/prefix", out.getvalue())

        # 2. 保序去重：ephemeral_urls → 本地公网 servers() → board_urls.public
        self._write_client("https://10.0.0.5:8443", "https://local-pub.example.com/p/", "https://edge.example.com")
        fake_me2 = {
            "ephemeral_urls": ["https://edge.example.com/", "https://edge2.example.com"],
            "board_urls": {"lan": "https://10.0.0.5:8443", "public": "https://board.example.com/prefix"},
        }
        with mock.patch.object(client, "call", return_value=fake_me2):
            info2 = client.url_info("proj-a")
            self.assertEqual(
                info2["labmon_url"],
                "https://edge.example.com,https://edge2.example.com,https://local-pub.example.com/p,https://board.example.com/prefix",
            )
        # board_urls.public 与本地公网重复时去重
        fake_me_dup = {
            "ephemeral_urls": [],
            "board_urls": {"lan": "https://10.0.0.5:8443", "public": "https://local-pub.example.com/p/"},
        }
        with mock.patch.object(client, "call", return_value=fake_me_dup):
            info_dup = client.url_info("proj-a")
            self.assertEqual(info_dup["labmon_url"], "https://local-pub.example.com/p,https://edge.example.com")

        # 3. 过滤非法、私网、非 https、含凭据/查询串/逗号/空白/越界端口的 board_urls.public
        self._write_client("https://10.0.0.5:8443")
        bad_pubs = [
            None,
            123,
            "",
            "http://board.example.com",
            "https://127.0.0.1:8443",
            "https://10.0.0.5:8443",
            "https://192.168.1.9",
            "https://172.16.0.1",
            "https://100.64.0.1",
            "https://localhost:8443",
            "https://board.local",
            "https://board.internal",
            "https://user:pass@board.example.com",
            "https://board.example.com?a=1",
            "https://board.example.com#frag",
            "https://a.example.com,https://b.example.com",
            "https://board.example.com/a b",
            "https://board.example.com\n",
            "https://board.example.com/../etc",
            "https://board.example.com/./pfx",
            "https://board.example.com:70000",
            "https://",
        ]
        for bad in bad_pubs:
            with mock.patch.object(client, "call", return_value={"ephemeral_urls": [], "board_urls": {"public": bad}}):
                self.assertEqual(client.url_info("proj-a")["labmon_url"], "", f"应拒收非法/私网公网地址：{bad!r}")

        # 4. 真实上游集成断言：仅配置内网入口 client.toml + 真实 serve.Server 下发 /api/me board_urls.public（含 #852 带路径前缀 public_url）
        self._write_hosts(
            '[server]\n'
            'lan_hosts = ["127.0.0.1"]\n'
            'public_hosts = ["board.example.com"]\n'
            'public_url = "https://board.example.com/prefix/"\n'
        )
        board(self, scopes=("read", "project"), name="alice", role="user")
        real_info = client.url_info("proj-a")
        self.assertEqual(real_info["labmon_url"], "https://board.example.com/prefix")

    def test_url_info_skips_inexact_public_url_when_local_has_same_host_prefix(self):
        """#863：board_urls.public_exact 为假且本地 client.toml 已有同主机带路径前缀公网入口时，不拼残缺无前缀地址（含真实上游断言）。"""
        os.environ["LABMON_TOKEN"] = "tok"

        # 1. 同域名（含大小写与显式 :443 归一化）且本地已有前缀：不拼入无前缀残缺地址
        for local_pub in (
            "https://board.example.com/prefix/",
            "https://Board.Example.Com:443/prefix",
        ):
            self._write_client("https://10.0.0.5:8443", local_pub)
            fake_me = {
                "ephemeral_urls": ["https://edge.example.com"],
                "board_urls": {"lan": "https://10.0.0.5:8443", "public": "https://board.example.com", "public_exact": False},
            }
            with mock.patch.object(client, "call", return_value=fake_me):
                info = client.url_info("proj-a")
            self.assertEqual(info["labmon_url"], f"https://edge.example.com,{local_pub.rstrip('/')}")

        # 2. 同 IPv6 且本地已有前缀：同样不拼入无前缀残缺地址
        self._write_client("https://10.0.0.5:8443", "https://[2001:db8::10]/pfx")
        fake_v6 = {
            "ephemeral_urls": [],
            "board_urls": {"lan": "https://10.0.0.5:8443", "public": "https://[2001:db8::10]", "public_exact": False},
        }
        with mock.patch.object(client, "call", return_value=fake_v6):
            self.assertEqual(client.url_info("proj-a")["labmon_url"], "https://[2001:db8::10]/pfx")

        # 3. 不同端口或不同主机或本地无公网入口：仍正常合入 board_urls.public
        self._write_client("https://10.0.0.5:8443", "https://board.example.com:8443/prefix")
        fake_port = {
            "ephemeral_urls": [],
            "board_urls": {"lan": "https://10.0.0.5:8443", "public": "https://board.example.com", "public_exact": False},
        }
        with mock.patch.object(client, "call", return_value=fake_port):
            self.assertEqual(
                client.url_info("proj-a")["labmon_url"],
                "https://board.example.com:8443/prefix,https://board.example.com",
            )
        self._write_client("https://10.0.0.5:8443", "https://other.example.com/prefix")
        with mock.patch.object(client, "call", return_value=fake_port):
            self.assertEqual(
                client.url_info("proj-a")["labmon_url"],
                "https://other.example.com/prefix,https://board.example.com",
            )

        # 4. public_exact 为真时（服务端显式配置完整 public_url）：照常合并
        self._write_client("https://10.0.0.5:8443", "https://board.example.com/old")
        fake_exact = {
            "ephemeral_urls": [],
            "board_urls": {"lan": "https://10.0.0.5:8443", "public": "https://board.example.com/new", "public_exact": True},
        }
        with mock.patch.object(client, "call", return_value=fake_exact):
            self.assertEqual(
                client.url_info("proj-a")["labmon_url"],
                "https://board.example.com/old,https://board.example.com/new",
            )

        # 5. 真实上游集成断言：serve.Server 仅配 public_hosts（无 public_url => public_exact=False），
        #    本地 client.toml 含内网入口 + 同主机带前缀公网入口，labmon_url 绝不拼入残缺 https://board.example.com
        self._write_hosts(
            '[server]\n'
            'lan_hosts = ["127.0.0.1"]\n'
            'public_hosts = ["board.example.com"]\n'
        )
        board(self, scopes=("read", "project"), name="alice", role="user")
        cf = client.conf_file()
        cf.write_text(
            cf.read_text(encoding="utf-8") + '\n[[servers]]\nurl = "https://board.example.com/secret-prefix/"\n',
            encoding="utf-8",
        )
        real_info = client.url_info("proj-a")
        self.assertEqual(real_info["labmon_url"], "https://board.example.com/secret-prefix")

    def test_update_no_false_warning_when_path_entry_equals_fixed(self):
        """#824：Windows 下 path_entry == fixed（非符号链接）时 labmon update 不应误报「仍指向原来的安装」。"""
        from labmon import dist
        fixed = self.d / "bin" / "labmon.exe"
        fixed.parent.mkdir(parents=True, exist_ok=True)
        fixed.write_text("exe", encoding="utf-8")
        other = self.d / "local_bin" / "labmon"
        other.parent.mkdir(parents=True, exist_ok=True)
        other.write_text("old", encoding="utf-8")
        # Windows：path_entry == fixed，无误报
        got_win = dist.Installed(fixed=fixed, path_entry=fixed, skill=None, notes=[])
        out = io.StringIO()
        with (mock.patch.object(dist, "installed", return_value=True),
              mock.patch.object(client, "install_update", return_value=("a" * 40, got_win)),
              mock.patch.object(dist, "skill_status_lines", return_value=[]),
              contextlib.redirect_stdout(out)):
            self.assertEqual(client.update(), 0)
        self.assertNotIn("仍指向原来的安装", out.getvalue())
        # POSIX：path_entry != fixed 且非指向 fixed 的软链，照常提醒
        got_posix = dist.Installed(fixed=fixed, path_entry=other, skill=None, notes=[])
        out2 = io.StringIO()
        with (mock.patch.object(dist, "installed", return_value=True),
              mock.patch.object(client, "install_update", return_value=("a" * 40, got_posix)),
              mock.patch.object(dist, "skill_status_lines", return_value=[]),
              contextlib.redirect_stdout(out2)):
            self.assertEqual(client.update(), 0)
        self.assertIn("仍指向原来的安装", out2.getvalue())


class SyncPublicServerTest(unittest.TestCase):
    """#867：client.sync_public_server 与 wait/update 自动无损同步精确公网入口到本地 client.toml（含真实上游集成断言）。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name).resolve()
        self.hosts_path = self.d / "hosts.toml"
        self.hosts_path.write_text("", encoding="utf-8")
        self.client_path = self.d / "client.toml"
        self.env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(self.d / "state"),
            "LABMON_HOSTS": str(self.hosts_path),
            "LABMON_LAN": "on",
            "LABMON_CLIENT": str(self.client_path),
            "LABMON_TOKEN": "tok",
        })
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def _mode(self, p: Path) -> int:
        return p.stat().st_mode & 0o777

    def test_append_idempotent_preserve_comments_ca_and_600(self):
        """首次追加精确公网入口：保留内网入口在前、ca、自定义 Tunnel 与注释、0o600 权限，等价地址幂等不刷盘。"""
        orig = (
            "# 客户端入口配置\n"
            "[[servers]]\n"
            'url = "https://10.0.0.5:8443"   # 内网主入口\n'
            'ca = "~/.config/labmon/ca.crt"\n'
            "\n"
            "[[servers]]\n"
            'url = "https://tunnel.example.net/custom"   # 自建隧道\n'
        )
        self.client_path.write_text(orig, encoding="utf-8")
        os.chmod(self.client_path, 0o644)

        b_urls = {"lan": "https://10.0.0.5:8443", "public": "https://board.example.com/pfx/", "public_exact": True}
        res = client.sync_public_server(b_urls)
        self.assertEqual(res, ("added", "https://board.example.com/pfx"))
        if os.name != "nt":
            self.assertEqual(self._mode(self.client_path), 0o600)

        text = self.client_path.read_text(encoding="utf-8")
        self.assertIn("# 客户端入口配置", text)
        self.assertIn("# 内网主入口", text)
        self.assertIn('ca = "~/.config/labmon/ca.crt"', text)
        self.assertIn("# 自建隧道", text)
        # servers() 无缓存，立即可读到内网在前、新增公网在末尾
        with mock.patch.object(config, "pinned", return_value=None):
            srvs = client.servers()
        self.assertEqual(
            [s["url"] for s in srvs],
            ["https://10.0.0.5:8443", "https://tunnel.example.net/custom", "https://board.example.com/pfx"],
        )

        # 幂等：精确相同 / 尾斜杠 / 主机大小写 / 显式 :443 均不写盘
        from labmon import dist
        before_stat = self.client_path.stat()
        with mock.patch.object(dist, "write_atomic", side_effect=AssertionError("幂等命中不应写盘")):
            for same in (
                "https://board.example.com/pfx",
                "https://board.example.com/pfx/",
                "https://Board.Example.Com/pfx",
                "https://board.example.com:443/pfx/",
            ):
                self.assertIsNone(client.sync_public_server({"public": same, "public_exact": True}))
        self.assertEqual(self.client_path.read_text(encoding="utf-8"), text)
        self.assertEqual(self.client_path.stat().st_mtime_ns, before_stat.st_mtime_ns)

    def test_upgrade_bare_same_host_preserves_fields_comments_and_crlf(self):
        """同主机无路径前缀残缺条目原地升级，保留 cert/key/行尾注释/CRLF/其他条目，不覆盖已有其他自定义前缀。"""
        orig = (
            "# 头部注释\r\n"
            "[[servers]]\r\n"
            'url = "https://10.0.0.5:8443"\r\n'
            'ca = "~/.config/labmon/ca.crt"\r\n'
            "\r\n"
            "[[servers]]\r\n"
            'url = "https://203.0.113.10/"   # 旧残缺公网\r\n'
            'cert = "~/.config/labmon/client.crt"\r\n'
            'key = "~/.config/labmon/client.key"\r\n'
        )
        self.client_path.write_bytes(orig.encode("utf-8"))

        res = client.sync_public_server({"public": "https://203.0.113.10/labmon-pfx/", "public_exact": True})
        self.assertEqual(res, ("upgraded", "https://203.0.113.10/labmon-pfx"))
        if os.name != "nt":
            self.assertEqual(self._mode(self.client_path), 0o600)

        raw_bytes = self.client_path.read_bytes()
        text = raw_bytes.decode("utf-8")
        self.assertIn("\r\n", text)
        self.assertNotIn("\n\n", text.replace("\r\n", ""))
        self.assertIn("# 头部注释", text)
        self.assertIn('url = "https://203.0.113.10/labmon-pfx"   # 旧残缺公网', text)
        self.assertIn('cert = "~/.config/labmon/client.crt"', text)
        self.assertIn('key = "~/.config/labmon/client.key"', text)
        self.assertEqual(text.count("[[servers]]"), 2)
        # 二次调用幂等
        self.assertIsNone(client.sync_public_server({"public": "https://203.0.113.10/labmon-pfx", "public_exact": True}))

        # 同主机已有其他非空路径前缀时：绝不覆盖，走末尾追加
        self.client_path.write_text(
            '[[servers]]\nurl = "https://10.0.0.5:8443"\n\n[[servers]]\nurl = "https://board.example.com/custom"\n',
            encoding="utf-8",
        )
        res2 = client.sync_public_server({"public": "https://board.example.com/official", "public_exact": True})
        self.assertEqual(res2, ("added", "https://board.example.com/official"))
        with mock.patch.object(config, "pinned", return_value=None):
            self.assertEqual(
                [s["url"] for s in client.servers()],
                ["https://10.0.0.5:8443", "https://board.example.com/custom", "https://board.example.com/official"],
            )

    def test_reject_inexact_private_http_missing_file_and_unsafe_toml(self):
        """安全边界：public_exact 非 True、私网/回环/HTTP/非法 URL、无 client.toml、非法/非标 TOML 与写盘失败均安全拒收或降级。"""
        # 1. 无 client.toml 绝不新建，且 from_board 短路零请求
        self.assertFalse(self.client_path.exists())
        self.assertIsNone(client.sync_public_server({"public": "https://board.example.com/pfx", "public_exact": True}))
        self.assertFalse(self.client_path.exists())
        with mock.patch.object(client, "call", side_effect=AssertionError("无 client.toml 不应请求 /api/me")):
            self.assertIsNone(client.sync_public_server_from_board())

        # 2. public_exact 必须严格为 True，且 URL 必须为合法公网 https://
        base = '[[servers]]\nurl = "https://10.0.0.5:8443"\n'
        self.client_path.write_text(base, encoding="utf-8")
        bad_payloads = [
            None,
            "https://board.example.com/pfx",
            {"public": "https://board.example.com/pfx", "public_exact": False},
            {"public": "https://board.example.com/pfx"},
            {"public": "https://board.example.com/pfx", "public_exact": 1},
            {"public": "https://board.example.com/pfx", "public_exact": "true"},
            {"public": "http://board.example.com/pfx", "public_exact": True},
            {"public": "https://127.0.0.1:8443/pfx", "public_exact": True},
            {"public": "https://10.0.0.8/pfx", "public_exact": True},
            {"public": "https://192.168.1.9/pfx", "public_exact": True},
            {"public": "https://172.16.0.1/pfx", "public_exact": True},
            {"public": "https://100.64.0.2/pfx", "public_exact": True},
            {"public": "https://[::1]/pfx", "public_exact": True},
            {"public": "https://localhost/pfx", "public_exact": True},
            {"public": "https://board/pfx", "public_exact": True},
            {"public": "https://board.local/pfx", "public_exact": True},
            {"public": "https://user:pw@board.example.com/pfx", "public_exact": True},
            {"public": "https://board.example.com/pfx?a=1", "public_exact": True},
            {"public": "https://board.example.com/pfx#h", "public_exact": True},
            {"public": "https://board.example.com/../etc", "public_exact": True},
        ]
        for payload in bad_payloads:
            self.assertIsNone(client.sync_public_server(payload), f"应拒绝：{payload!r}")
        self.assertEqual(self.client_path.read_text(encoding="utf-8"), base)

        # 3. 罕见内联数组 / 多行三引号 / 损坏 TOML：双重校验拦下，绝不改坏原文件
        for tricky in (
            'servers = [{ url = "https://203.0.113.10" }]\n',
            '[[servers]]\nurl = """https://203.0.113.10"""\n',
            '[[servers]]\nurl = "unterminated\n',
            '# 空配置\n',
        ):
            self.client_path.write_text(tricky, encoding="utf-8")
            self.assertIsNone(client.sync_public_server({"public": "https://203.0.113.10/pfx", "public_exact": True}))
            self.assertEqual(self.client_path.read_text(encoding="utf-8"), tricky)

        # 4. 写盘失败（只读文件系统/权限错）静默降级不抛异常
        from labmon import dist
        self.client_path.write_text(base, encoding="utf-8")
        with mock.patch.object(dist, "write_atomic", side_effect=PermissionError("read-only")):
            self.assertIsNone(client.sync_public_server({"public": "https://board.example.com/pfx", "public_exact": True}))
        self.assertEqual(self.client_path.read_text(encoding="utf-8"), base)

    def test_upstream_board_urls_update_and_wait_e2e(self):
        """真实上游集成断言：serve.board_urls() / users.me() / serve.Server 驱动 labmon update 与 labmon wait 自动同步公网入口。"""
        from labmon import dist, serve as SV, users as U

        # 1. 真实 serve.board_urls() 与 users.me() 构造器集成断言
        self.client_path.write_text('[[servers]]\nurl = "https://10.0.0.5:8443"\n', encoding="utf-8")
        inexact_b = SV.board_urls({"lan_hosts": ["10.0.0.5:8443"], "public_hosts": ["board.example.com"]}, lan_secure=True)
        self.assertFalse(inexact_b["public_exact"])
        self.assertIsNone(client.sync_public_server(inexact_b))
        exact_b = SV.board_urls(
            {"lan_hosts": ["10.0.0.5:8443"], "public_hosts": ["board.example.com"], "public_url": "https://board.example.com/pfx/"},
            lan_secure=True,
        )
        self.assertTrue(exact_b["public_exact"])
        self.assertEqual(client.sync_public_server(exact_b), ("added", "https://board.example.com/pfx"))
        # 核对真实 users.me() 结构与 serve._me 合并口径
        me_base = U.me(U.Ident("alice", "user", frozenset({"read", "project"}), "tok", None, "t1"), "lan")
        self.assertEqual(me_base["name"], "alice")

        # 2. 真实 serve.Server 端到端测试 labmon update（已是最新版 + 新版安装 + 写盘失败降级）
        self.hosts_path.write_text(
            '[server]\n'
            'lan_hosts = ["127.0.0.1"]\n'
            'public_hosts = ["board.example.com"]\n'
            'public_url = "https://board.example.com/pfx/"\n',
            encoding="utf-8",
        )
        board(self, scopes=("read", "project"), name="alice", role="user")
        cf = client.conf_file()
        lan_only = cf.read_text(encoding="utf-8")
        out_u, err_u = io.StringIO(), io.StringIO()
        with (mock.patch.object(dist, "installed", return_value=True),
              mock.patch.object(client, "install_update", return_value=("a" * 40, None)),
              mock.patch.object(dist, "ensure_skill", return_value=[]),
              mock.patch.object(dist, "skill_status_lines", return_value=[]),
              contextlib.redirect_stdout(out_u), contextlib.redirect_stderr(err_u)):
            self.assertEqual(client.update(), 0)
        self.assertIn(f"已自动补齐公网入口到 {cf}", out_u.getvalue())
        self.assertNotIn("board.example.com/pfx", out_u.getvalue())   # 输出脱敏，不回显带前缀公网 URL
        self.assertEqual(err_u.getvalue(), "")
        self.assertIn("https://board.example.com/pfx", [s["url"] for s in client.servers()])

        # update 写盘失败或 /api/me 失败时退出码仍为 0
        cf.write_text(lan_only, encoding="utf-8")
        with (mock.patch.object(dist, "installed", return_value=True),
              mock.patch.object(client, "install_update", return_value=("a" * 40, None)),
              mock.patch.object(dist, "ensure_skill", return_value=[]),
              mock.patch.object(dist, "skill_status_lines", return_value=[]),
              mock.patch.object(dist, "write_atomic", side_effect=OSError("disk full")),
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(client.update(), 0)

        # 3. 真实 serve.Server 端到端测试 labmon wait（首轮连上主看板经 /api/wait 直推同步且后续轮询去重）
        cf.write_text(lan_only, encoding="utf-8")
        proj_cfg = self.d / "monitor.toml"
        proj_cfg.write_text('id = "p867"\ninterval = 60\n', encoding="utf-8")
        PJ.put_config("p867", proj_cfg.read_text(encoding="utf-8"), {}, owner="alice")
        out_dir = PJ.out_dir("p867")
        out_dir.mkdir(parents=True, exist_ok=True)
        save_json(out_dir / "snapshot.json", {"id": "p867", "generated": time.time(), "alerts": []})
        polls_n = [0]

        def step_sleep(_s):
            polls_n[0] += 1
            if polls_n[0] >= 2:
                save_json(out_dir / "snapshot.json", {
                    "id": "p867", "generated": time.time(),
                    "alerts": [{"key": "a1", "msg": "测试告警", "to": "both"}],
                })

        sync_calls = []
        orig_sync = client.sync_public_server

        def spy_sync(*a, **kw):
            sync_calls.append(a[0])
            return orig_sync(*a, **kw)

        out_w, err_w = io.StringIO(), io.StringIO()
        with (mock.patch.object(M, "HOLD_MAX", 0),
              mock.patch.object(M.time, "sleep", side_effect=step_sleep),
              mock.patch.object(client, "sync_public_server", side_effect=spy_sync),
              contextlib.redirect_stdout(out_w), contextlib.redirect_stderr(err_w)):
            rc = M.cmd_wait(str(proj_cfg))
        self.assertEqual(rc, 1)
        self.assertEqual(len(sync_calls), 1)                           # 进程内去重：3 轮轮询只同步 1 次
        self.assertIn(f"已自动补齐公网入口到 {cf}", out_w.getvalue())
        self.assertNotIn("board.example.com/pfx", out_w.getvalue())
        self.assertEqual([s["url"] for s in client.servers()][-1], "https://board.example.com/pfx")

        # 4. 兼容旧看板（/api/wait 响应不含 board_urls）：进程内兜底调一次 GET /api/me，后续轮询不再重复调
        cf.write_text(lan_only, encoding="utf-8")
        calls_seen = []

        def legacy_call(method, path, *a, **kw):
            calls_seen.append((method, path))
            if path.startswith("/api/me"):
                return {"board_urls": {"lan": "http://127.0.0.1:8765", "public": "https://board.example.com/legacy", "public_exact": True}}
            return {"new": {}} if len([p for _, p in calls_seen if p == "/api/wait"]) == 1 else {"new": {"k1": "收尾"}}

        out_l = io.StringIO()
        with (mock.patch.object(M, "_sync", return_value={"act": "same"}),
              mock.patch.object(M.client, "call", side_effect=legacy_call),
              mock.patch.object(M.time, "sleep"),
              contextlib.redirect_stdout(out_l), contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(M.cmd_wait(str(proj_cfg)), 1)
        self.assertEqual(calls_seen.count(("GET", "/api/me?primary=1")), 1)
        self.assertIn("https://board.example.com/legacy", [s["url"] for s in client.servers()])

        # 5. update 新版本安装成功分支同样触发同步
        cf.write_text(lan_only, encoding="utf-8")
        fixed_bin = self.d / "bin" / "labmon"
        fixed_bin.parent.mkdir(parents=True, exist_ok=True)
        fixed_bin.write_text("bin", encoding="utf-8")
        got_new = dist.Installed(fixed=fixed_bin, path_entry=fixed_bin, skill=None, notes=[])
        out_u2, err_u2 = io.StringIO(), io.StringIO()
        with (mock.patch.object(dist, "installed", return_value=True),
              mock.patch.object(client, "install_update", return_value=("b" * 40, got_new)),
              mock.patch.object(dist, "skill_status_lines", return_value=[]),
              contextlib.redirect_stdout(out_u2), contextlib.redirect_stderr(err_u2)):
            self.assertEqual(client.update(), 0)
        self.assertIn(f"已自动补齐公网入口到 {cf}", out_u2.getvalue())
        self.assertEqual(err_u2.getvalue(), "")
        self.assertIn("https://board.example.com/pfx", [s["url"] for s in client.servers()])

        # 6. wait 自动更新成功路径：execve 前已完成同步并通过 WAIT_RESUME 传递 pub_synced，新进程不再重复写盘
        cf.write_text(lan_only, encoding="utf-8")
        commit_new = "c" * 40
        bin_new = self.d / commit_new / "bin" / "labmon"
        pub_payload = {"lan": "http://127.0.0.1:8765", "public": "https://board.example.com/auto", "public_exact": True}
        with (mock.patch.object(M, "_sync", return_value={"act": "same"}),
              mock.patch.object(M.client, "call", side_effect=[
                  {"commit": commit_new, "client_status": "outdated", "board_urls": pub_payload},
                  {"new": {"done_k": "ok"}, "board_urls": pub_payload},
              ]),
              mock.patch.object(M.dist, "installed", return_value=True),
              mock.patch.object(M.client, "install_update", return_value=(commit_new, dist.Installed(bin_new, bin_new, None, []))),
              mock.patch.object(M.os, "execve", side_effect=InterruptedError) as exec_mock,
              mock.patch.object(M.time, "sleep"),
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(M.cmd_wait(str(proj_cfg)), 1)
        self.assertIn("https://board.example.com/auto", [s["url"] for s in client.servers()])
        resume_env = exec_mock.call_args.args[2][M.WAIT_RESUME]
        self.assertEqual(json.loads(resume_env)["pub_synced"], ["https://board.example.com/auto", True])
        # 新进程拿到相同 pub_synced 时不再重复调用 sync_public_server
        with (mock.patch.dict(os.environ, {M.WAIT_RESUME: resume_env}),
              mock.patch.object(M, "_sync", return_value={"act": "same"}),
              mock.patch.object(M.client, "call", return_value={"new": {"a": "二"}, "board_urls": pub_payload}),
              mock.patch.object(M.client, "sync_public_server", side_effect=AssertionError("相同 pub_synced 不应重复同步")),
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(M.cmd_wait(str(proj_cfg)), 1)

    def test_upsert_and_sync_share_same_url_equivalence(self):
        """#867 Codex P1 回归：dist.upsert_client_toml 与 client.sync_public_server 共用 dist.merge_client_servers / dist.server_url_key。"""
        from labmon import dist

        # 1. 默认端口 :443 + 主机大小写等价去重；路径大小写严格保留不被折叠
        self.client_path.write_text('[[servers]]\nurl = "https://Board.Example.Com:443/SecretPfx/"\n', encoding="utf-8")
        notes_same = dist.upsert_client_toml(public_url="https://board.example.com/SecretPfx", conf_path=self.client_path)
        self.assertTrue(any("已包含" in n for n in notes_same), notes_same)
        self.assertEqual(len(client.servers()), 1)
        self.assertIsNone(client.sync_public_server({"public": "https://board.example.com/SecretPfx", "public_exact": True}))

        # 不同路径大小写视为不同入口，两侧口径完全一致
        notes_case = dist.upsert_client_toml(public_url="https://board.example.com/secretpfx", conf_path=self.client_path)
        self.assertTrue(any("已增量更新" in n for n in notes_case), notes_case)
        self.assertEqual(
            [s["url"] for s in client.servers()],
            ["https://Board.Example.Com:443/SecretPfx", "https://board.example.com/secretpfx"],
        )

        # 2. 同主机无路径前缀残缺条目：upsert_client_toml 同样走唯一核心原地升级并保留 cert 字段
        self.client_path.write_text(
            '[[servers]]\nurl = "https://203.0.113.10"\ncert = "~/.config/labmon/tx.crt"\n',
            encoding="utf-8",
        )
        dist.upsert_client_toml(public_url="https://203.0.113.10/pfx/", conf_path=self.client_path)
        updated = self.client_path.read_text(encoding="utf-8")
        self.assertIn('url = "https://203.0.113.10/pfx"', updated)
        self.assertIn('cert = "~/.config/labmon/tx.crt"', updated)
        self.assertEqual(updated.count("[[servers]]"), 1)

    def test_standby_first_binds_primary_for_legacy_wait_and_me_primary(self):
        """#867 Codex P2 回归：client.toml 备节点在前、主节点在后时，旧看板 wait 兜底与新版 /api/me?primary=1 均绝不读取备用节点配置。"""
        from labmon import lease as LS

        standby_hits: list[tuple[str, str]] = []
        primary_hits: list[tuple[str, str]] = []

        def make_node(hits: list, *, is_standby: bool):
            class H(BaseHTTPRequestHandler):
                def log_message(self, *a):
                    pass

                def _handle(self):
                    n = int(self.headers.get("Content-Length") or 0)
                    if n:
                        self.rfile.read(n)
                    hits.append((self.command, self.path))
                    if self.path == "/api/wait":
                        code, body = (
                            (409, {"error": "备用看板", "standby": True})
                            if is_standby
                            else (200, {"new": {"a1": "到齐"}, "watch": None})  # 模拟旧版主看板：不含 board_urls
                        )
                    elif self.path.startswith("/api/me"):
                        # 模拟旧版备/主看板：均忽略 ?primary=1 并返回 200（备节点故意给出陈旧错误公网地址）
                        pub = "https://stale-standby.example.com/old" if is_standby else "https://primary-board.example.com/pfx"
                        code, body = 200, {"board_urls": {"lan": "http://127.0.0.1:8765", "public": pub, "public_exact": True}}
                    else:
                        code, body = 404, {"error": "not found"}
                    raw = json.dumps(body).encode("utf-8")
                    self.send_response(code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)

                do_GET = do_POST = _handle

            srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
            threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
            return f"http://127.0.0.1:{srv.server_address[1]}"

        # 1. 旧版双看板：client.toml 中备节点排在第 1 位、主节点排在第 2 位
        standby_url = make_node(standby_hits, is_standby=True)
        primary_url = make_node(primary_hits, is_standby=False)
        self.client_path.write_text(
            f'[[servers]]\nurl = "{standby_url}"\n\n[[servers]]\nurl = "{primary_url}"\n',
            encoding="utf-8",
        )
        proj_cfg = self.d / "m_standby.toml"
        proj_cfg.write_text('id = "p_sb"\ninterval = 60\n', encoding="utf-8")
        with mock.patch.object(M, "_sync", return_value={"act": "same"}), \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(M.cmd_wait(str(proj_cfg)), 1)
        # 备节点只收到过被拒的 /api/wait，绝不应收到 /api/me；主节点收到 /api/wait 与 /api/me?primary=1
        self.assertFalse(any(p.startswith("/api/me") for _, p in standby_hits), standby_hits)
        self.assertIn(("GET", "/api/me?primary=1"), primary_hits)
        urls_now = [s["url"] for s in client.servers()]
        self.assertIn("https://primary-board.example.com/pfx", urls_now)
        self.assertNotIn("https://stale-standby.example.com/old", urls_now)

        # 1b. 同理验证 labmon update（_download_wheel 跳过备节点 409、命中主节点 200 后，只向主节点查 /api/me?primary=1）
        from labmon import dist
        standby_hits.clear()
        primary_hits.clear()
        self.client_path.write_text(
            f'[[servers]]\nurl = "{standby_url}"\n\n[[servers]]\nurl = "{primary_url}"\n',
            encoding="utf-8",
        )
        wheel_commit = "e" * 40

        def fake_wheel_download():
            client._LAST_SERVER = primary_url
            return f"labmon-0.1.0+g{wheel_commit[:7]}-py3-none-any.whl", b"", wheel_commit

        with (mock.patch.object(dist, "installed", return_value=True),
              mock.patch.object(dist, "version", return_value=wheel_commit),
              mock.patch.object(dist, "ensure_skill", return_value=[]),
              mock.patch.object(dist, "skill_status_lines", return_value=[]),
              mock.patch.object(client, "_download_wheel", side_effect=fake_wheel_download),
              contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(client.update(), 0)
        self.assertFalse(any(p.startswith("/api/me") for _, p in standby_hits), standby_hits)
        self.assertIn(("GET", "/api/me?primary=1"), primary_hits)
        urls_u = [s["url"] for s in client.servers()]
        self.assertIn("https://primary-board.example.com/pfx", urls_u)
        self.assertNotIn("https://stale-standby.example.com/old", urls_u)

        # 2. 真实新版 serve.Server 备用态集成断言：GET /api/me 仍返回 200（页面正常），GET /api/me?primary=1 返回 409 standby
        self.hosts_path.write_text(
            '[server]\n'
            'lan_hosts = ["127.0.0.1"]\n'
            'public_hosts = ["board.example.com"]\n'
            'public_url = "https://board.example.com/real-standby"\n',
            encoding="utf-8",
        )
        board(self, scopes=("read", "project"), name="alice", role="user")
        cf = client.conf_file()
        before_cf = cf.read_text(encoding="utf-8")
        with mock.patch.object(LS, "primary", return_value=False):
            me_ok = client.call("GET", "/api/me", patience=0)
            self.assertEqual(me_ok["name"], "alice")
            with self.assertRaises(client.Failed) as cm:
                client.call("GET", "/api/me?primary=1", patience=0)
            self.assertEqual(cm.exception.code, 409)
            self.assertTrue(cm.exception.data.get("standby"))
            self.assertIsNone(client.sync_public_server_from_board())
        self.assertEqual(cf.read_text(encoding="utf-8"), before_cf)


if __name__ == "__main__":
    unittest.main()

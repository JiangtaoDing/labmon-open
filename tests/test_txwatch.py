"""TX 看门狗（tools/tx/labmon-watch.py，#165）：假的 /healthz、假的推送、拨动的时钟。不连 TX、dashboard-host 与推送服务。

    python -m unittest tests.test_txwatch -v
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("labmon_watch", ROOT / "tools" / "tx" / "labmon-watch.py")
W = importlib.util.module_from_spec(spec)
spec.loader.exec_module(W)

T0 = 1_800_000_000


def ok(t, **kw):
    return {"ok": True, "primary": None, "last_collect": t - 60, "maint_until": None, **kw}


class WatchTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = str(Path(self.tmp.name) / "state.json")
        self.sent, self.fail = [], False

    def tearDown(self):
        self.tmp.cleanup()

    def send(self, msg, title):
        if self.fail:
            raise OSError("连不上 api.day.app")
        self.sent.append((title, msg))

    def run_at(self, t, h):
        """在时刻 t 跑一轮，/healthz 回 h（None 为连不上）。"""
        with contextlib.redirect_stdout(io.StringIO()):
            W.main(["--url", "http://127.0.0.1:9/healthz", "--state", self.state, "--name", "DASHBOARD-HOST 看板"], now=t, fetch=lambda url: h, send=self.send)
        return json.loads(Path(self.state).read_text())

    def test_down_15_min_then_recover(self):
        self.run_at(T0, ok(T0))
        for m in (0, 5, 10):                                                         # 连不上满 15 分钟才推
            self.run_at(T0 + 60 + m * 60, None)
        self.assertEqual(self.sent, [])
        self.run_at(T0 + 60 + 15 * 60, None)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.sent[0][0], "DASHBOARD-HOST 看板")
        self.assertIn("连不上", self.sent[0][1])
        self.run_at(T0 + 60 + 20 * 60, {**ok(T0 + 60 + 20 * 60), "primary": False})   # 中途换了种类：不重推
        self.run_at(T0 + 60 + 25 * 60, None)
        self.assertEqual(len(self.sent), 1)
        st = self.run_at(T0 + 60 + 30 * 60, ok(T0 + 60 + 30 * 60))
        self.assertEqual(len(self.sent), 2)
        self.assertIn("已恢复", self.sent[1][1])
        self.assertEqual((st["bad"], st["alerted"]), (None, False))
        self.run_at(T0 + 60 + 35 * 60, ok(T0 + 60 + 35 * 60))
        self.assertEqual(len(self.sent), 2)

    def test_short_blip_not_pushed(self):
        self.run_at(T0, None)
        self.run_at(T0 + 600, None)
        self.run_at(T0 + 900 - 1, ok(T0 + 900))
        self.run_at(T0 + 3600, ok(T0 + 3600))
        self.assertEqual(self.sent, [])

    def test_stale_counts_from_last_collect(self):
        h = ok(T0, last_collect=T0 - 10 * 60)                                         # 10 分钟前采集的：还不算停
        self.run_at(T0, h)
        self.run_at(T0 + 6 * 60, h)                                                   # 16 分钟没采集：算停了，从最后一次采集起已满 15 分钟
        self.assertEqual(len(self.sent), 1)
        self.assertIn("采集停了", self.sent[0][1])
        self.run_at(T0 + 7 * 60, ok(T0 + 7 * 60, last_collect=None))                  # 换成从没采集过：不重推
        self.assertEqual(len(self.sent), 1)

    def test_primary_null_is_fine_false_is_bad(self):
        for m in range(0, 30, 5):
            self.run_at(T0 + m * 60, ok(T0 + m * 60))
        self.assertEqual(self.sent, [])
        for m in range(30, 50, 5):
            self.run_at(T0 + m * 60, ok(T0 + m * 60, primary=False))
        self.assertEqual(len(self.sent), 1)
        self.assertIn("不是主", self.sent[0][1])

    def test_maint_silences_then_counts_from_end(self):
        end = T0 + 3600
        self.run_at(T0, ok(T0, maint_until=end))                                     # 开了维护，接着服务停了
        for m in range(5, 60, 5):
            self.run_at(T0 + m * 60, None)
        self.assertEqual(self.sent, [])
        self.run_at(end + 10 * 60, None)                                              # 维护结束 10 分钟：还不推
        self.assertEqual(self.sent, [])
        self.run_at(end + 15 * 60, None)                                              # 维护结束起满 15 分钟
        self.assertEqual(len(self.sent), 1)

    def test_maint_floor_kept_after_expiry(self):
        """维护到期后服务回的 maint_until 已是 null：照旧从维护结束起再算 15 分钟，不在结束后第一次探到就推（Codex 审查 #182）。"""
        end = T0 + 3600
        self.run_at(T0, ok(T0, maint_until=end))
        self.run_at(end + 60, ok(end + 60, last_collect=T0))                          # 服务回来了、采集还没恢复（上次采集远早于维护结束）
        self.assertEqual(self.sent, [])
        self.run_at(end + 10 * 60, ok(end + 10 * 60, last_collect=T0))
        self.assertEqual(self.sent, [])
        self.run_at(end + 15 * 60, ok(end + 15 * 60, last_collect=T0))
        self.assertEqual(len(self.sent), 1)

    def test_maint_cancelled_counts_from_cancel(self):
        self.run_at(T0, ok(T0, maint_until=T0 + 7200))
        self.run_at(T0 + 600, None)                                                   # 维护中停了
        self.run_at(T0 + 1200, ok(T0 + 1200, last_collect=T0 - 3600))                 # 提前结束（服务回 null）：从这一刻起算
        self.run_at(T0 + 1200 + 14 * 60, ok(T0 + 1200 + 14 * 60, last_collect=T0 - 3600))
        self.assertEqual(self.sent, [])
        self.run_at(T0 + 1200 + 15 * 60, ok(T0 + 1200 + 15 * 60, last_collect=T0 - 3600))
        self.assertEqual(len(self.sent), 1)

    def test_push_fail_retries_next_round(self):
        self.run_at(T0, None)
        self.fail = True
        st = self.run_at(T0 + 15 * 60, None)
        self.assertEqual((self.sent, st.get("alerted")), ([], None))                      # 推失败不算推过
        self.fail = False
        self.run_at(T0 + 20 * 60, None)
        self.assertEqual(len(self.sent), 1)
        self.fail = True
        self.run_at(T0 + 25 * 60, ok(T0 + 25 * 60))                                   # 恢复那条推失败：下一轮再推
        self.fail = False
        self.run_at(T0 + 30 * 60, ok(T0 + 30 * 60))
        self.assertEqual(len(self.sent), 2)
        self.assertIn("已恢复", self.sent[1][1])

    def test_probe_shape(self):
        self.assertIsNone(W.probe("http://127.0.0.1:9/healthz"))                     # 连不上
        self.assertEqual(W.judge({"ok": True, "primary": None, "last_collect": None, "maint_until": None}, T0)[0], "stale")

    def test_templates_agree(self):
        """模板之间对得上：隧道单元的名字是体检看的那个；各模板只用约定的占位，端口不写死（dashboard-host 上 8765 被别的程序占着，#168）。"""
        sys.path.insert(0, str(ROOT))
        from labmon import hostcheck as HC
        self.assertTrue((ROOT / "tools" / "wsl" / HC.TUNNEL_UNIT).exists())
        for f in ["tools/wsl/labmon-tunnel.service", *(str(p.relative_to(ROOT)) for p in (ROOT / "tools" / "tx").iterdir() if p.suffix in (".service", ".timer", ".conf"))]:
            s = (ROOT / f).read_text(encoding="utf-8")
            self.assertNotRegex(s, r":8765\b", f)
        svc = (ROOT / "tools/tx/labmon-watch.service").read_text(encoding="utf-8")
        self.assertIn("127.0.0.1:LABMON_PORT/healthz", svc)
        self.assertIn("--tls-target 127.0.0.1:443", svc)
        self.assertIn("-R 127.0.0.1:LABMON_PORT:127.0.0.1:LABMON_PORT", (ROOT / "tools/wsl/labmon-tunnel.service").read_text(encoding="utf-8"))
        ng = (ROOT / "tools/tx/nginx-labmon.conf").read_text(encoding="utf-8")
        for p in (
            "/LABMON_PREFIX/api/ephemeral/push",
            "/LABMON_PREFIX/api/ephemeral/colab",
            "/LABMON_PREFIX/api/client/ephemeral.py",
            "/LABMON_PREFIX/api/ephemeral/register",
            "/LABMON_PREFIX/api/agent/sync",
            "/LABMON_PREFIX/api/agent/poll",
            "/LABMON_PREFIX/api/agent/ack",
            "/LABMON_PREFIX/api/agent/bundle",
        ):
            self.assertIn(f"location = {p} {{", ng, f"nginx 模板缺少免 mTLS 精确路径：{p}")
        self.assertIn("client_max_body_size 16m;", ng)

    def test_push_lib_found_in_repo(self):
        self.assertEqual(W._default_push(), ROOT / "labmon" / "push.py")
        P = W._push_mod(W._default_push())
        self.assertTrue(callable(P.one) and callable(P.load))

    def run_tls_at(self, t, h, tls_res, extra=()):
        """在时刻 t 跑带 TLS 证书巡检的一轮。"""
        with contextlib.redirect_stdout(io.StringIO()):
            W.main(
                [
                    "--url", "http://127.0.0.1:9/healthz",
                    "--state", self.state,
                    "--name", "DASHBOARD-HOST 看板",
                    "--tls-target", "127.0.0.1:443",
                    "--tls-sni", "198.51.100.10",
                    *extra,
                ],
                now=t,
                fetch=lambda url: h,
                send=self.send,
                fetch_tls=lambda target, sni=None, ca=None: tls_res,
            )
        return json.loads(Path(self.state).read_text(encoding="utf-8"))

    def test_tls_not_configured_is_backward_compatible(self):
        """未传 --tls-target 时不触发 TLS 探针，保持原有行为与状态结构不变。"""
        called = []
        with contextlib.redirect_stdout(io.StringIO()):
            W.main(
                ["--url", "http://127.0.0.1:9/healthz", "--state", self.state, "--name", "DASHBOARD-HOST 看板"],
                now=T0,
                fetch=lambda url: ok(T0),
                send=self.send,
                fetch_tls=lambda *a, **kw: called.append((a, kw)),
            )
        self.assertEqual(called, [])
        self.assertEqual(self.sent, [])
        st = json.loads(Path(self.state).read_text(encoding="utf-8"))
        self.assertNotIn("tls", st)

    def test_tls_ok_expiring_dedup_upgrade_expired_and_recover(self):
        """#863：TLS 证书正常 -> 临期提醒 -> 12h 防刷屏去重 -> 超 12h 补提醒 -> 过期紧急告警 -> 续期恢复。"""
        # 1. 证书正常（6 天短周期刚签发，剩余 5 天 > 36h）：不推
        self.run_tls_at(T0, ok(T0), {"ok": True, "expired": False, "not_after": T0 + 5 * 86400, "error": None})
        self.assertEqual(self.sent, [])

        # 2. 进入临期（剩余 20h <= 36h）：首次推临期提醒
        exp = T0 + 20 * 3600
        self.run_tls_at(T0, ok(T0), {"ok": True, "expired": False, "not_after": exp, "error": None})
        self.assertEqual(len(self.sent), 1)
        self.assertIn("TLS 证书临期", self.sent[0][1])

        # 3. 防刷屏去重：5 分钟、2 小时、11 小时后同一张证书仍临期不重推
        for dt in (300, 2 * 3600, 11 * 3600):
            self.run_tls_at(T0 + dt, ok(T0 + dt), {"ok": True, "expired": False, "not_after": exp, "error": None})
        self.assertEqual(len(self.sent), 1)

        # 4. 超过 12 小时仍未续期（剩余 8h）：补发一次提醒
        self.run_tls_at(T0 + 12 * 3600, ok(T0 + 12 * 3600), {"ok": True, "expired": False, "not_after": exp, "error": None})
        self.assertEqual(len(self.sent), 2)
        self.assertIn("TLS 证书临期", self.sent[1][1])

        # 5. 证书已过期（升级紧急异常，不受 12h 临期去重限制）：立即推紧急告警，后续 5 分钟持续过期不刷屏
        self.run_tls_at(exp + 60, ok(exp + 60), {"ok": False, "expired": True, "not_after": None, "error": "certificate has expired"})
        self.assertEqual(len(self.sent), 3)
        self.assertIn("TLS 证书已过期", self.sent[2][1])
        self.run_tls_at(exp + 360, ok(exp + 360), {"ok": False, "expired": True, "not_after": None, "error": "certificate has expired"})
        self.assertEqual(len(self.sent), 3)

        # 6. 续期并 reload nginx 恢复正常（新证书 6 天有效）：推恢复通知并清状态
        t_rec = exp + 600
        st = self.run_tls_at(t_rec, ok(t_rec), {"ok": True, "expired": False, "not_after": t_rec + 6 * 86400, "error": None})
        self.assertEqual(len(self.sent), 4)
        self.assertIn("TLS 证书已恢复正常", self.sent[3][1])
        self.assertIn("6.0 天", self.sent[3][1])
        self.assertIsNone(st["tls"]["alerted"])
        # 恢复后再次巡检不重推
        self.run_tls_at(t_rec + 300, ok(t_rec + 300), {"ok": True, "expired": False, "not_after": t_rec + 6 * 86400, "error": None})
        self.assertEqual(len(self.sent), 4)

    def test_tls_handshake_error_dedup_push_retry_and_maint_silence(self):
        """#863：TLS 握手失败立即报、同状态不刷屏、推送失败下一轮重推、maint_until 静默维护期间告警。"""
        # 1. maint_until 计划维护期间：临期、过期、握手失败一律静默不推
        end = T0 + 3600
        self.run_tls_at(T0, ok(T0, maint_until=end), {"ok": True, "expired": False, "not_after": T0 + 10 * 3600, "error": None})
        self.run_tls_at(T0 + 300, None, {"ok": False, "expired": True, "not_after": None, "error": "certificate has expired"})
        self.run_tls_at(T0 + 600, None, {"ok": False, "expired": False, "not_after": None, "error": "Connection refused"})
        self.assertEqual(self.sent, [])

        # 2. 维护结束后握手仍失败，且本轮推送失败：不记 alerted，下一轮重试成功
        self.fail = True
        st = self.run_tls_at(end + 60, ok(end + 60), {"ok": False, "expired": False, "not_after": None, "error": "Connection refused"})
        self.assertEqual(self.sent, [])
        self.assertIsNone(st["tls"].get("alerted"))

        self.fail = False
        st = self.run_tls_at(end + 360, ok(end + 360), {"ok": False, "expired": False, "not_after": None, "error": "Connection refused"})
        self.assertEqual(len(self.sent), 1)
        self.assertIn("TLS 握手/证书校验失败", self.sent[0][1])
        self.assertEqual(st["tls"]["alerted"], "crit")

        # 3. 持续握手失败不重复刷屏
        self.run_tls_at(end + 660, ok(end + 660), {"ok": False, "expired": False, "not_after": None, "error": "Connection refused"})
        self.assertEqual(len(self.sent), 1)

        # 4. 恢复推送失败时下一轮重试
        self.fail = True
        self.run_tls_at(end + 960, ok(end + 960), {"ok": True, "expired": False, "not_after": end + 960 + 5 * 86400, "error": None})
        self.assertEqual(len(self.sent), 1)
        self.fail = False
        st = self.run_tls_at(end + 1260, ok(end + 1260), {"ok": True, "expired": False, "not_after": end + 1260 + 5 * 86400, "error": None})
        self.assertEqual(len(self.sent), 2)
        self.assertIn("TLS 证书已恢复正常", self.sent[1][1])
        self.assertIsNone(st["tls"]["alerted"])

    def test_tls_target_and_args_validation(self):
        """#863：校验 --tls-target 与 --tls-warn-hours 边界与常见格式。"""
        self.assertEqual(W._parse_tls_target("127.0.0.1:443"), ("127.0.0.1", 443))
        self.assertEqual(W._parse_tls_target("board.example.com"), ("board.example.com", 443))
        self.assertEqual(W._parse_tls_target("https://board.example.com:8443/pfx"), ("board.example.com", 8443))
        self.assertEqual(W._parse_tls_target("[::1]:8443"), ("::1", 8443))
        for bad in ("", "http://127.0.0.1:443", "127.0.0.1:99999", "user@board.example.com:443", "bad host:443"):
            with self.assertRaises(ValueError, msg=f"应拒收非法 --tls-target：{bad!r}"):
                W._parse_tls_target(bad)
        for bad_argv in (
            ["--url", "http://127.0.0.1:9/healthz", "--state", self.state, "--tls-target", "http://127.0.0.1:443"],
            ["--url", "http://127.0.0.1:9/healthz", "--state", self.state, "--tls-target", "127.0.0.1:443", "--tls-warn-hours", "0"],
            ["--url", "http://127.0.0.1:9/healthz", "--state", self.state, "--tls-target", "127.0.0.1:443", "--tls-warn-hours", "-1"],
        ):
            with contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit):
                    W.main(bad_argv, now=T0, fetch=lambda url: ok(T0), send=self.send)

    def test_probe_tls_real_local_handshake_and_sni(self):
        """#863：本地临时自签 CA + IP SAN 真实 TLS socket 离线握手测试（验证 not_after 解析、SNI 校验与失败归因）。"""
        import shutil
        import socket
        import ssl
        import subprocess
        import threading
        import time

        openssl = shutil.which("openssl")
        if not openssl:
            self.skipTest("当前环境缺少 openssl，跳过本地 TLS 握手测试")

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            ca_key, ca_crt = d / "ca.key", d / "ca.crt"
            srv_key, srv_csr, srv_crt = d / "srv.key", d / "srv.csr", d / "srv.crt"
            ext = d / "ext.cnf"
            ext.write_text(
                "basicConstraints=CA:FALSE\n"
                "keyUsage=digitalSignature,keyEncipherment\n"
                "extendedKeyUsage=serverAuth\n"
                "subjectAltName=IP:198.51.100.10\n",
                encoding="utf-8",
            )
            subprocess.run(
                [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                 "-keyout", str(ca_key), "-out", str(ca_crt), "-days", "6", "-subj", "/CN=watch-test-ca"],
                check=True, capture_output=True,
            )
            subprocess.run(
                [openssl, "req", "-newkey", "rsa:2048", "-nodes",
                 "-keyout", str(srv_key), "-out", str(srv_csr), "-subj", "/CN=198.51.100.10"],
                check=True, capture_output=True,
            )
            subprocess.run(
                [openssl, "x509", "-req", "-in", str(srv_csr), "-CA", str(ca_crt), "-CAkey", str(ca_key),
                 "-CAcreateserial", "-out", str(srv_crt), "-days", "6", "-extfile", str(ext)],
                check=True, capture_output=True,
            )

            sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            sctx.load_cert_chain(certfile=str(srv_crt), keyfile=str(srv_key))
            srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv_sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv_sock.bind(("127.0.0.1", 0))
            srv_sock.listen(8)
            srv_sock.settimeout(0.2)
            port = srv_sock.getsockname()[1]
            stop = threading.Event()

            def _serve():
                while not stop.is_set():
                    try:
                        conn, _ = srv_sock.accept()
                    except socket.timeout:
                        continue
                    except OSError:
                        break
                    try:
                        with sctx.wrap_socket(conn, server_side=True) as ss:
                            ss.settimeout(0.5)
                            try:
                                ss.recv(1)
                            except OSError:
                                pass
                    except OSError:
                        pass
                    finally:
                        try:
                            conn.close()
                        except OSError:
                            pass

            th = threading.Thread(target=_serve, daemon=True)
            th.start()
            try:
                now = time.time()
                # 1. 连接本机 127.0.0.1:<port>，指定匹配 IP SAN 的 --tls-sni：握手成功并解析出约 6 天后的 not_after
                r_ok = W.probe_tls(f"127.0.0.1:{port}", sni="198.51.100.10", ca=str(ca_crt), timeout=5)
                self.assertTrue(r_ok["ok"], r_ok)
                self.assertFalse(r_ok["expired"])
                self.assertIsNotNone(r_ok["not_after"])
                rem_days = (r_ok["not_after"] - now) / 86400.0
                self.assertTrue(5.5 <= rem_days <= 6.5, f"6 天证书剩余天数异常：{rem_days}")

                # 2. SNI 不匹配 IP SAN：握手校验失败
                r_bad_sni = W.probe_tls(f"127.0.0.1:{port}", sni="198.51.100.99", ca=str(ca_crt), timeout=5)
                self.assertFalse(r_bad_sni["ok"])
                self.assertFalse(r_bad_sni["expired"])

                # 3. 不提供自签 CA：系统信任库校验拒绝
                r_untrusted = W.probe_tls(f"127.0.0.1:{port}", sni="198.51.100.10", timeout=5)
                self.assertFalse(r_untrusted["ok"])
            finally:
                stop.set()
                srv_sock.close()
                th.join(timeout=3)

        # 4. 目标端口不可达：返回握手/连接失败
        r_down = W.probe_tls("127.0.0.1:9", sni="198.51.100.10", timeout=2)
        self.assertFalse(r_down["ok"])
        self.assertFalse(r_down["expired"])


if __name__ == "__main__":
    unittest.main()

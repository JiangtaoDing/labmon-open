"""Issue #319 两段式自动续租、平台登录态低频探活与纯补登、续租完成唤醒实验会话的离线测试。

    LABMON_NO_NOTIFY=1 LABMON_NO_KEYCHAIN=1 python3.11 -m unittest tests.test_auto_renew -v
"""
from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import NO_HOSTS, board, make_token, post_req, register  # noqa: E402
from test_fleetops import FleetPlat, PRIV, cfg as plat_fleet_cfg  # noqa: E402
from labmon import serve as SV  # noqa: E402

os.environ["LABMON_LAN"] = "on"
os.environ["LABMON_HOSTS"] = NO_HOSTS
os.environ["LABMON_NO_NOTIFY"] = "1"
os.environ["LABMON_NO_KEYCHAIN"] = "1"

from labmon import fleet as F  # noqa: E402
from labmon import fleetops as FO  # noqa: E402
from labmon import lease as LS  # noqa: E402
from labmon import platform as P  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon import renew as R  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon import waits as WT  # noqa: E402
from labmon.records import records  # noqa: E402
from labmon.state import save_json, state_dir  # noqa: E402


def _post(url: str, body: dict, token: str) -> tuple[int, dict]:
    import urllib.error
    import urllib.request
    req = post_req(url, json.dumps(body).encode())
    req.add_header("Authorization", f"Bearer {token}")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read())


def _jwt_with_exp(exp: float) -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"HS256"}').decode().rstrip("=")
    pay = base64.urlsafe_b64encode(json.dumps({"exp": round(exp)}).encode()).decode().rstrip("=")
    return f"{hdr}.{pay}.sig"


class AutoRenewTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name).resolve()
        self.plat = FleetPlat(lag=0)
        self.addCleanup(self.plat.srv.shutdown)
        self.addCleanup(self.plat.srv.server_close)
        self.addCleanup(self.tmp.cleanup)
        self.env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(self.d / "state"),
            "LABMON_SECRETS": str(self.d / "secrets"),
            "LABMON_HOSTS": NO_HOSTS,
            "LABMON_LAN": "on",
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        FO.SESS.update(cli=None, at=None, user=None, pending=None, captcha_at=0.0, tried=True)
        self.addCleanup(lambda: FO.SESS.update(cli=None, at=None, user=None, pending=None, captcha_at=0.0, tried=False))

    def _cfg(self, **extra) -> dict:
        c = plat_fleet_cfg(self.plat.url)
        c.update(extra)
        return c

    def _login_sess(self, now: float, ttl_s: float = 40 * 3600) -> P.Client:
        cli = P.Client(self.plat.url)
        code = cli.captcha()
        cli.login("u", "pw", code)
        tok = _jwt_with_exp(now + ttl_s)
        self.plat.tokens.add(tok)
        cli.token = tok
        FO.SESS.update(cli=cli, at=round(now), user="u", pending=None, tried=True)
        P.save_session(cli, "u", now)
        FO._mark_session_ok(now)
        return cli

    def _set_fleet_state(self, sid: str, *, lease_end: float, state: str = "keepalive", work=None, down: bool = False, extra_sample: dict | None = None):
        started = lease_end - 7 * 86400
        sts = F._load_state()
        smp = {"state": state, "work": work or [], "started": started, "share": state in ("idle", "keepalive")}
        if extra_sample:
            smp.update(extra_sample)
        sts[sid] = {
            "started": started,
            "last": lease_end - 3600,
            "down": "连不上" if down else None,
            "fails": 3 if down else 0,
            "sample": smp,
        }
        F._save_state(sts)

    # ---------- 模块 A：低频探活、提前 12h 预警、纯补登与推送节制 ----------
    def test_probe_session_lifecycle(self):
        now = 1_800_000_000.0
        cfg = self._cfg()
        self._login_sess(now, ttl_s=40 * 3600)

        # 未满 5 小时：跳过不请求平台
        self.plat.calls.clear()
        r = FO.probe_session(cfg, hosts=[], t=now + 3600)
        self.assertEqual(r["action"], "skip")
        self.assertEqual(self.plat.calls, [])

        # 满 5 小时：调一次只读 pools() 成功
        r = FO.probe_session(cfg, hosts=[], t=now + FO.PROBE_INTERVAL_S + 10)
        self.assertEqual(r["action"], "ok")
        self.assertEqual(len(self.plat.calls), 1)
        self.assertIn("/submitWork/getResourcePool/1", self.plat.calls[0][0])
        self.assertEqual(FO.session(now + FO.PROBE_INTERVAL_S + 10)["state"], "ok")

        # 5xx / 网络失败：仅记 probe_err，不清登录态、绝不重试
        self.plat.calls.clear()
        self.plat.fail["/submitWork/getResourcePool/1"] = "临时超时"
        r = FO.probe_session(cfg, hosts=[], t=now + 2 * FO.PROBE_INTERVAL_S + 20)
        self.assertEqual(r["action"], "error")
        self.assertEqual(len(self.plat.calls), 1)
        s = FO.session(now + 2 * FO.PROBE_INTERVAL_S + 20)
        self.assertTrue(s["logged_in"])
        self.assertIn("临时超时", s["probe_err"])
        self.plat.fail.pop("/submitWork/getResourcePool/1")

        # JWT 距到期 ≤ 12h 标 expiring
        near_exp = now + 40 * 3600 - 10 * 3600
        self.assertEqual(FO.session(near_exp)["state"], "expiring")

        # 认证失效（被网页顶下线）：立即 drop_session、标 expired，之后不再探活
        self.plat.kick()
        self.plat.calls.clear()
        r = FO.probe_session(cfg, hosts=[], t=now + 3 * FO.PROBE_INTERVAL_S + 30)
        self.assertEqual(r["action"], "auth_failed")
        self.assertEqual(len(self.plat.calls), 1)
        s = FO.session(now + 3 * FO.PROBE_INTERVAL_S + 30)
        self.assertFalse(s["logged_in"])
        self.assertEqual(s["state"], "expired")
        self.assertIsNone(P.secret("platform-token", "u"))

        # 再次调用探活：已停探，不再请求平台
        self.plat.calls.clear()
        r2 = FO.probe_session(cfg, hosts=[], t=now + 4 * FO.PROBE_INTERVAL_S + 40)
        self.assertEqual(r2["action"], "skip")
        self.assertEqual(self.plat.calls, [])

    def test_pre_renew_probe_and_session_notices_throttle(self):
        now = 1_800_000_000.0
        cfg = self._cfg(auto_renew=True, auto_renew_h=24)
        self._login_sess(now, ttl_s=10 * 3600)
        # 主机在 27 小时后到期 → 3 小时后进入 24h 温和窗口（≤ 6h 预探窗口）
        self._set_fleet_state("a", lease_end=now + 27 * 3600)
        self.plat.calls.clear()
        r = FO.probe_session(cfg, hosts=[], t=now + FO.PRE_RENEW_MIN_GAP_S + 10)
        self.assertEqual(r["action"], "ok")
        self.assertEqual(r["pre"], ["a"])
        # 同窗口不重复预探
        self.plat.calls.clear()
        r2 = FO.probe_session(cfg, hosts=[], t=now + FO.PRE_RENEW_MIN_GAP_S + 100)
        self.assertEqual(r2["action"], "skip")
        self.assertEqual(self.plat.calls, [])

        # 无 ≤ 24h 临期主机：处于 expiring 时仍应按 until 去重推送一次（#748）
        msgs0 = FO.session_notices(cfg, hosts=[], t=now + 2000)
        self.assertEqual(len(msgs0), 1)
        self.assertIn("续登", msgs0[0])
        self.assertIn("自动续租", msgs0[0])
        self.assertNotIn("临期主机", msgs0[0])
        self.assertEqual(FO.session_notices(cfg, hosts=[], t=now + 2100), [])

        # 新会话且改为 ≤ 24h 临期主机：推送一次并附带临期主机明细，二次调用去重
        self._login_sess(now + 2200, ttl_s=10 * 3600)
        self._set_fleet_state("a", lease_end=now + 12 * 3600)
        msgs = FO.session_notices(cfg, hosts=[], t=now + 2300)
        self.assertEqual(len(msgs), 1)
        self.assertIn("续登", msgs[0])
        self.assertIn("临期主机：", msgs[0])
        self.assertEqual(FO.session_notices(cfg, hosts=[], t=now + 2400), [])

    def test_session_notices_without_due_and_auto_modes(self):
        """Issue #748：expiring 无须临期主机即推；auto_renew/auto_recover 下 expired/none 无须临期主机即推；未开自动化且无临期主机保持静默。"""
        now = 1_800_000_000.0
        # 所有主机距到期 > 24h（无临期主机）
        self._set_fleet_state("a", lease_end=now + 48 * 3600)

        # 1. 未开启任何自动运维 + expiring + 无临期主机：照样推送且同 until 去重
        self._login_sess(now, ttl_s=8 * 3600)
        cfg_plain = self._cfg(auto_renew=False, auto_recover=False)
        m1 = FO.session_notices(cfg_plain, hosts=[], t=now + 60)
        self.assertEqual(len(m1), 1)
        self.assertIn("续登", m1[0])
        self.assertIn("免中断平台操作", m1[0])
        self.assertNotIn("临期主机", m1[0])
        self.assertEqual(FO.session_notices(cfg_plain, hosts=[], t=now + 120), [])

        # 2. 同时开启 auto_renew + auto_recover + expiring + 无临期主机：文案覆盖两者
        self._login_sess(now + 200, ttl_s=8 * 3600)
        cfg_both = self._cfg(auto_renew=True, auto_recover=True)
        m2 = FO.session_notices(cfg_both, hosts=[], t=now + 260)
        self.assertEqual(len(m2), 1)
        self.assertIn("免中断自动续租与自动拉起", m2[0])

        # 3. 仅开启 auto_recover + expiring + 无临期主机：文案写自动拉起
        self._login_sess(now + 400, ttl_s=8 * 3600)
        cfg_rec = self._cfg(auto_renew=False, auto_recover=True)
        m3 = FO.session_notices(cfg_rec, hosts=[], t=now + 460)
        self.assertEqual(len(m3), 1)
        self.assertIn("免中断自动拉起", m3[0])

        # 4. expired + 无临期主机：未开自动化保持静默；开启 auto_recover 推送且去重
        FO.logout("会话已失效", mark_expired=True, lost_why="token expired", t=now + 500)
        self.assertEqual(FO.session_notices(cfg_plain, hosts=[], t=now + 560), [])
        m4 = FO.session_notices(cfg_rec, hosts=[], t=now + 560)
        self.assertEqual(len(m4), 1)
        self.assertIn("自动拉起已暂停", m4[0])
        self.assertIn("立即登录", m4[0])
        self.assertNotIn("临期主机", m4[0])
        self.assertEqual(FO.session_notices(cfg_rec, hosts=[], t=now + 620), [])

        # 5. expired + 有临期主机 + 未开自动化：仍推送并附带临期主机明细
        F.edit_state("session_probe.json", lambda d: d.pop("notified", None))
        self._set_fleet_state("a", lease_end=now + 10 * 3600)
        m5 = FO.session_notices(cfg_plain, hosts=[], t=now + 660)
        self.assertEqual(len(m5), 1)
        self.assertIn("临期主机：", m5[0])
        self.assertIn("立即登录", m5[0])

        # 6. none（从未登录）：未开自动化即使有临期主机仍静默；开 auto_recover 无临期主机即推并去重
        FO.SESS.update(cli=None, at=None, user=None, pending=None, tried=True)
        F.edit_state("session_probe.json", lambda d: d.clear())
        self.assertEqual(FO.session_notices(cfg_plain, hosts=[], t=now + 700), [])
        self._set_fleet_state("a", lease_end=now + 48 * 3600)
        self.assertEqual(FO.session_notices(cfg_plain, hosts=[], t=now + 700), [])
        m6 = FO.session_notices(cfg_rec, hosts=[], t=now + 700)
        self.assertEqual(len(m6), 1)
        self.assertIn("自动拉起已暂停", m6[0])
        self.assertIn("立即登录", m6[0])
        self.assertNotIn("临期主机", m6[0])
        self.assertEqual(FO.session_notices(cfg_rec, hosts=[], t=now + 760), [])

        # 7. none + 开启 auto_recover + 有临期主机：推送并附带临期主机明细
        F.edit_state("session_probe.json", lambda d: d.pop("notified", None))
        self._set_fleet_state("a", lease_end=now + 10 * 3600)
        m7 = FO.session_notices(cfg_rec, hosts=[], t=now + 800)
        self.assertEqual(len(m7), 1)
        self.assertIn("临期主机：", m7[0])
        self.assertIn("立即登录", m7[0])

    def test_pure_login_and_skip_renew_routes_and_permissions(self):
        hosts_toml = self.d / "hosts.toml"
        hosts_toml.write_text(
            f'[fleet]\nplatform = "{self.plat.url}"\nplatform_user = "u"\n'
            f'private_pools = ["{PRIV}"]\nauto_renew = true\n'
            f'[[fleet.servers]]\nid = "s1"\nholder = "AA"\nssh = "root@192.0.2.29"\nport = 15001\npool = "{PRIV}"\n'
        )
        with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hosts_toml)}):
            P.set_secret("platform", "u", "pw")
            self._set_fleet_state("s1", lease_end=time.time() + 12 * 3600)
            srv = board(self, scopes=("admin",))
            import threading
            pub = SV.Listener(("127.0.0.1", 0), srv)
            threading.Thread(target=pub.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
            self.addCleanup(pub.server_close)
            self.addCleanup(pub.shutdown)
            lan_url = f"http://127.0.0.1:{srv.server_address[1]}"
            pub_url = f"http://127.0.0.1:{pub.server_address[1]}"
            admin_tok = os.environ["LABMON_TOKEN"]
            # 1. 普通用户调用纯补登 / 本期不续一律 403
            u_bearer = make_token("amy", "user", ("read", "project"))
            st, _ = _post(lan_url + "/fleet/op/login", {"code": "1234"}, u_bearer)
            self.assertEqual(st, 403)
            st, _ = _post(lan_url + "/fleet/op/skip_renew", {"id": "s1", "skip": True}, u_bearer)
            self.assertEqual(st, 403)

            # 2. 公网入口未开 public_ops 的管理员 403
            st, _ = _post(pub_url + "/fleet/op/login", {"code": "1234"}, admin_tok)
            self.assertEqual(st, 403)
            st, _ = _post(pub_url + "/fleet/op/skip_renew", {"id": "s1", "skip": True}, admin_tok)
            self.assertEqual(st, 403)

            # 3. 管理员内网取验证码并纯补登：不产生后台 op，只刷新登录态
            st, cap = _post(lan_url + "/fleet/op/captcha", {}, admin_tok)
            self.assertEqual(st, 200)
            st, res = _post(lan_url + "/fleet/op/login", {"code": cap["code"], "tok": cap["tok"]}, admin_tok)
            self.assertEqual(st, 200)
            self.assertTrue(res["session"]["logged_in"])
            self.assertEqual(res["session"]["state"], "ok")
            self.assertIsNone(res["op"])
            self.assertIsNotNone(P.secret("platform-token", "u"))

            # 4. 管理员内网设置并取消「本期不续」
            st, res = _post(lan_url + "/fleet/op/skip_renew", {"id": "s1", "skip": True}, admin_tok)
            self.assertEqual(st, 200)
            self.assertIn("s1", res["auto_renew"]["skip"])
            st, res = _post(lan_url + "/fleet/op/skip_renew", {"id": "s1", "skip": False}, admin_tok)
            self.assertEqual(st, 200)
            self.assertNotIn("s1", res["auto_renew"]["skip"])

    # ---------- 模块 B：两段式自动续租、豁免、熔断与串行 ----------
    def test_auto_renew_disabled_by_default(self):
        now = 1_800_000_000.0
        cfg = self._cfg()  # 默认 auto_renew=False
        self._login_sess(now)
        self._set_fleet_state("a", lease_end=now + 10 * 60, state="keepalive")
        called = []
        msgs = FO.auto_renew_tick(cfg, hosts=[], t=now, start_fn=lambda *a, **kw: called.append((a, kw)))
        self.assertEqual(called, [])
        self.assertEqual(msgs, [])

    def test_gentle_auto_renew_idle_vs_busy_and_trip_no_retry(self):
        now = 1_800_000_000.0
        cfg = self._cfg(auto_renew=True, auto_renew_h=24, force_warn_min=60, force_renew_min=30)
        self._login_sess(now)
        # a 正在跑实验（不满足第一段温和空闲），b 只有保活（满足第一段）
        self._set_fleet_state("a", lease_end=now + 10 * 3600, state="job", work=[{"kind": "job", "label": "train.py"}])
        self._set_fleet_state("b", lease_end=now + 12 * 3600, state="keepalive")
        called = []
        FO.auto_renew_tick(cfg, hosts=[], t=now, start_fn=lambda *a, **kw: called.append((a, kw)))
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0][1]["ids"], ["b"])
        self.assertEqual(called[0][1]["ack"], [])
        self.assertEqual(called[0][1]["auto_mode"], "gentle")

        # 同一期号已尝试（熔断），再次 tick 绝不重试
        called.clear()
        FO.auto_renew_tick(cfg, hosts=[], t=now + 120, start_fn=lambda *a, **kw: called.append((a, kw)))
        self.assertEqual(called, [])

        # 模拟启动失败立即熔断，下一轮也不重试
        self._set_fleet_state("a", lease_end=now + 10 * 3600, state="idle")
        def boom(*a, **kw):
            raise P.PlatformError("模拟平台拒绝")
        msgs = FO.auto_renew_tick(cfg, hosts=[], t=now + 240, start_fn=boom)
        self.assertTrue(any("不再重试" in m for m in msgs))
        called.clear()
        FO.auto_renew_tick(cfg, hosts=[], t=now + 360, start_fn=lambda *a, **kw: called.append((a, kw)))
        self.assertEqual(called, [])

    def test_force_warn_force_renew_skip_and_auth_lost(self):
        now = 1_800_000_000.0
        cfg = self._cfg(auto_renew=True, auto_renew_h=24, force_warn_min=60, force_renew_min=30)
        # 给 AA 绑定账号以测试通知持有人
        save_json(F.state_file("people.json"), {"AA": {}, "BB": {}})
        with mock.patch.object(F, "conf", return_value=cfg):
            U.add("boss", "admin", "init", person="BB")
            U.add("aa_user", "user", by="boss", person="AA")
        self._login_sess(now)
        end1 = now + 45 * 60  # 剩 45 分钟 → 命中 60 分钟高优预警
        self._set_fleet_state("a", lease_end=end1, state="job", work=[{"kind": "job", "label": "exp_run"}])
        sent_to = []
        msgs = FO.auto_renew_tick(cfg, hosts=[], t=now, notify_fn=lambda ms, to=None: sent_to.append((ms, to)))
        self.assertEqual(len(msgs), 1)
        self.assertIn("即将强续", msgs[0])
        self.assertTrue(any(to == ["aa_user"] for _, to in sent_to))
        # 同一期号不重复发 60 分钟预警
        self.assertEqual(FO.auto_renew_tick(cfg, hosts=[], t=now + 60), [])

        # 标记「本期不续」后，即使到 20 分钟也不强续
        FO.set_skip_renew("a", True, cfg=cfg, hosts=[], account="boss", t=now + 100)
        called = []
        msgs = FO.auto_renew_tick(cfg, hosts=[], t=end1 - 20 * 60, start_fn=lambda *a, **kw: called.append((a, kw)))
        self.assertEqual(called, [])
        self.assertEqual(msgs, [])

        # 取消「本期不续」，但登录态失效 → 绝不自动登录，推紧急告警
        FO.set_skip_renew("a", False, cfg=cfg, hosts=[], account="boss", t=now + 200)
        FO.logout("顶掉", mark_expired=True, t=now + 200)
        msgs = FO.auto_renew_tick(cfg, hosts=[], t=end1 - 20 * 60, start_fn=lambda *a, **kw: called.append((a, kw)))
        self.assertEqual(called, [])
        self.assertEqual(len(msgs), 1)
        self.assertIn("强续受阻", msgs[0])
        self.assertIn("登录已失效", msgs[0])

        # 恢复登录态 → 触发临期强续保卡（ack=["a"] + auto_force_renew 审计）
        self._login_sess(end1 - 20 * 60)
        msgs = FO.auto_renew_tick(cfg, hosts=[], t=end1 - 20 * 60, start_fn=lambda *a, **kw: called.append((a, kw)))
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0][1]["ids"], ["a"])
        self.assertEqual(called[0][1]["ack"], ["a"])
        self.assertEqual(called[0][1]["auto_mode"], "force")
        evs = records(host="a")
        self.assertTrue(any(e["kind"] == "auto_force_renew" and "exp_run" in e["msg"] for e in evs))

        # 换期后（新 lease_end 偏移 > 600s），旧豁免/熔断自动失效
        FO.set_skip_renew("a", True, cfg=cfg, hosts=[], account="boss", t=end1 - 10 * 60)
        new_end = end1 + 7 * 86400
        self._set_fleet_state("a", lease_end=new_end, state="idle")
        self._login_sess(new_end - 12 * 3600)
        called.clear()
        FO.auto_renew_tick(cfg, hosts=[], t=new_end - 12 * 3600, start_fn=lambda *a, **kw: called.append((a, kw)))
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0][1]["auto_mode"], "gentle")

    def test_priority_shortest_lease_first_and_standby_noop(self):
        now = 1_800_000_000.0
        cfg = self._cfg(auto_renew=True, auto_renew_h=24, force_warn_min=60, force_renew_min=30)
        self._login_sess(now)
        self._set_fleet_state("a", lease_end=now + 10 * 3600, state="idle")
        self._set_fleet_state("b", lease_end=now + 2 * 3600, state="idle")
        # 备用节点：零动作
        with mock.patch.object(LS, "primary", return_value=False):
            called = []
            FO.auto_renew_tick(cfg, hosts=[], t=now, start_fn=lambda *a, **kw: called.append((a, kw)))
            self.assertEqual(called, [])
        # 主节点：按剩余时间最短排序，单轮只触发 1 台（b）
        called = []
        FO.auto_renew_tick(cfg, hosts=[], t=now, start_fn=lambda *a, **kw: called.append((a, kw)))
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0][1]["ids"], ["b"])

    # ---------- 模块 C：续租完成后唤醒实验会话恢复排任务 ----------
    def test_renew_after_wakes_labmon_wait_only_for_using_projects(self):
        now = 1_800_000_000.0
        (self.d / "p1").mkdir()
        (self.d / "p2").mkdir()
        c1 = self.d / "p1" / "monitor.toml"
        c2 = self.d / "p2" / "monitor.toml"
        c1.write_text('id = "p1"\ntitle = "项目一"\n')
        c2.write_text('id = "p2"\ntitle = "项目二"\n')
        register(c1)
        register(c2)
        save_json(PJ.out_dir("p1") / "snapshot.json", {"id": "p1", "generated": time.time(), "hosts": [{"id": "h1"}], "alerts": []})
        save_json(PJ.out_dir("p2") / "snapshot.json", {"id": "p2", "generated": time.time(), "hosts": [{"id": "h2"}], "alerts": []})

        # 1. 有 fatal 本地文件依赖：after() 保持 drain，不发 renew_ready
        R._update(lambda st: st["renewing"].__setitem__("h1", {"t": round(now), "loss": {"fatal": ["j1"], "copy": [], "heal": [], "dirs": ["/tmp/x"]}}))
        R.after("h1", "主机1", now + 7 * 86400, start_worker=lambda h: (0, "ok"), ovr=lambda *a: 0, t=now)
        self.assertEqual(R.wakes(now + 10), [])
        # 维护者点「恢复放行」（cancel）：此时发出 renew_ready
        R.cancel("h1", now + 7 * 86400, ovr=lambda *a: 0, t=now + 60)
        ws = R.wakes(now + 120)
        self.assertEqual(len(ws), 1)
        self.assertTrue(ws[0]["key"].startswith("renew_ready:h1:"))

        # 2. 正常预备后续租完成：after() 解除预备并写入 renew_ready
        R.reserve("h1", now + 3600, auto=True, ovr=lambda *a: 0)
        R.after("h1", "主机1", now + 7 * 86400, start_worker=lambda h: (0, "ok"), ovr=lambda *a: 0, t=now + 300)
        ov_path = state_dir() / "snapshot.json"
        save_json(ov_path, {"generated": now + 300, "wake": R.wakes(now + 310)})

        # p1 使用 h1：收到 renew_ready 唤醒；再次 wait_check 去重不重复唤醒
        got1 = WT.wait_check(PJ.load_cfg("p1"), PJ.out_dir("p1"), WT.state_file(PJ.out_dir("p1")), overview=ov_path)
        self.assertTrue(any(k.startswith("renew_ready:h1:") for k in got1), got1)
        self.assertTrue(any("可恢复安排任务" in v for v in got1.values()))
        got1_again = WT.wait_check(PJ.load_cfg("p1"), PJ.out_dir("p1"), WT.state_file(PJ.out_dir("p1")), overview=ov_path)
        self.assertEqual(got1_again, {})

        # p2 只用 h2：不被误唤醒
        got2 = WT.wait_check(PJ.load_cfg("p2"), PJ.out_dir("p2"), WT.state_file(PJ.out_dir("p2")), overview=ov_path)
        self.assertEqual(got2, {})

    def test_gentle_skips_high_cpu_or_mem_load_on_fleet_server(self):
        """阻塞 2 回归：组内他人机仅保活但纯 CPU/内存高负载（share=False 或 cpu_real/mem_anon 超阈值）不触发第一段温和续租。"""
        now = 1_800_000_000.0
        cfg = self._cfg(auto_renew=True, auto_renew_h=24, force_warn_min=60, force_renew_min=30)
        self._login_sess(now)
        # a 只有保活但纯 CPU 跑满（share=False）；b 只有保活但内存超阈值（share 未设，按 cpu_real/mem_anon 兜底拦截）
        self._set_fleet_state("a", lease_end=now + 8 * 3600, state="keepalive",
                              extra_sample={"share": False, "cpu_real": 12.0, "cpu_quota": 16.0})
        self._set_fleet_state("b", lease_end=now + 10 * 3600, state="keepalive",
                              extra_sample={"share": None, "mem_anon": 80.0, "mem_limit": 100.0})
        called = []
        FO.auto_renew_tick(cfg, hosts=[], t=now, start_fn=lambda *a, **kw: called.append((a, kw)))
        self.assertEqual(called, [])

    def test_gentle_failure_does_not_swallow_force_warn_and_force_renew(self):
        """阻塞 3 回归：第一段温和续租失败或安全中止后，本段熔断不重试，但绝不吞掉 60m 高优预警与 30m 强续保卡；force 失败后本段熔断。"""
        now = 1_800_000_000.0
        cfg = self._cfg(auto_renew=True, auto_renew_h=24, force_warn_min=60, force_renew_min=30)
        end = now + 10 * 3600
        self._login_sess(now)
        self._set_fleet_state("a", lease_end=end, state="idle")
        # 1. 第一段 gentle 失败 → gentle 段熔断，同窗口内不重试
        def fail_gentle(*a, **kw):
            raise P.PlatformError("现场复核发现新任务，安全中止")
        msgs1 = FO.auto_renew_tick(cfg, hosts=[], t=now, start_fn=fail_gentle)
        self.assertTrue(any("不再重试" in m for m in msgs1))
        called = []
        FO.auto_renew_tick(cfg, hosts=[], t=now + 600, start_fn=lambda *a, **kw: called.append((a, kw)))
        self.assertEqual(called, [])

        # 2. 进入到期前 45 分钟 → 60 分钟前哨预警仍正常发出（不被 gentle 失败吞掉）
        msgs2 = FO.auto_renew_tick(cfg, hosts=[], t=end - 45 * 60, start_fn=lambda *a, **kw: called.append((a, kw)))
        self.assertEqual(len(msgs2), 1)
        self.assertIn("即将强续", msgs2[0])
        self.assertEqual(called, [])

        # 3. 进入到期前 20 分钟 → 30 分钟临期强续保卡仍正常触发，且若失败则 force 段熔断不再重试
        self._login_sess(end - 20 * 60)
        force_calls = []
        def fail_force(*a, **kw):
            force_calls.append(kw)
            raise P.PlatformError("模拟平台异常")
        msgs3 = FO.auto_renew_tick(cfg, hosts=[], t=end - 20 * 60, start_fn=fail_force)
        self.assertEqual(len(force_calls), 1)
        self.assertEqual(force_calls[0]["auto_mode"], "force")
        self.assertEqual(force_calls[0]["ack"], ["a"])
        self.assertTrue(any("不再重试" in m for m in msgs3))
        # 再次 tick：force 段已熔断，绝不重试
        force_calls.clear()
        FO.auto_renew_tick(cfg, hosts=[], t=end - 15 * 60, start_fn=fail_force)
        self.assertEqual(force_calls, [])

    def test_probe_session_auth_error_does_not_logout_newer_session(self):
        """并发加固回归：探活旧 cli 返回 AuthError 时若 SESS['cli'] 已被补登换成新会话，不误清刚登录的新会话。"""
        now = 1_800_000_000.0
        cfg = self._cfg()
        old_cli = self._login_sess(now, ttl_s=40 * 3600)
        new_cli = P.Client(self.plat.url)
        new_cli.token = _jwt_with_exp(now + 48 * 3600)
        def fake_pools():
            # 模拟探活在途时首页完成了纯补登，换上了 new_cli
            FO.SESS["cli"] = new_cli
            raise P.AuthError("旧令牌被顶掉")
        old_cli.pools = fake_pools
        r = FO.probe_session(cfg, hosts=[], t=now + FO.PROBE_INTERVAL_S + 10, client=old_cli)
        self.assertEqual(r["action"], "auth_failed")
        self.assertIs(FO.SESS["cli"], new_cli)
        self.assertTrue(FO.session(now + FO.PROBE_INTERVAL_S + 10)["logged_in"])

    def test_check_auto_releases_stale_reserve_on_new_lease_end(self):
        """自愈逻辑：旧预备/drain 残留但 lease_end 已换新租期（> old_end + 600）时 check() 自动解除并唤醒实验会话；state=='held' 不自动解除。"""
        now = 1_800_000_000.0
        old_end = now + 3600
        new_end = old_end + 7 * 86400
        cfg = {"h1": {"id": "h1", "platform": self.plat.url, "lease_days": 7},
               "h2": {"id": "h2", "platform": self.plat.url, "lease_days": 7}}

        # 1. h1 处于普通预备（带 end）且换上了新租期 → check() 自动 _release、清 res、发 renew_ready
        R.reserve("h1", old_end, auto=False, ovr=lambda *a: 0)
        self.assertEqual(R.state()["res"]["h1"]["end"], round(old_end))
        released = []
        hosts = [{"id": "h1", "label": "主机1", "lease_end": new_end, "status": {"running": [], "waiting": []}}]
        R.check(hosts, cfg, now + 60, ovr=lambda act, kind, hid, *a: released.append((act, kind, hid)) or 0)
        self.assertIsNone(hosts[0]["renew"])
        self.assertNotIn("h1", R.state()["res"])
        self.assertIn(("rm", "drain", "h1"), released)
        self.assertIn(("rm", "deadline", "h1"), released)
        self.assertTrue(any(w["key"].startswith("renew_ready:h1:") for w in R.wakes(now + 120)))

        # 2. h2 处于 state=='held'（fatal 本地文件缺失保持不放行）即使 lease_end 更新也绝不自动解除
        R._update(lambda st: st["res"].__setitem__("h2", {
            "t": round(now), "auto": False, "mode": "drain", "state": "held", "end": round(old_end), "why": "本地文件清空"
        }))
        released.clear()
        hosts2 = [{"id": "h2", "label": "主机2", "lease_end": new_end, "status": {"running": [], "waiting": []}}]
        R.check(hosts2, cfg, now + 60, ovr=lambda act, kind, hid, *a: released.append((act, kind, hid)) or 0)
        self.assertEqual(hosts2[0]["renew"]["state"], "held")
        self.assertIn("h2", R.state()["res"])
        self.assertEqual(released, [])

    # ---------- 模块 C：#326 未触发原因透出、自用机本地盘忽略开关、预警窗空闲放行 ----------
    def test_view_blocked_reasons_and_priority(self):
        """窗口内未触发原因按优先级透出：未登录 > 温和段已熔断 > 现场状态阻断；窗口外/跳过/已空闲不计入。"""
        now = 1_800_000_000.0
        cfg = self._cfg(auto_renew=False, auto_renew_h=24, force_warn_min=60, force_renew_min=30)
        self._set_fleet_state("a", lease_end=now + 10 * 3600, state="job", work=[{"kind": "job", "label": "train.py"}])
        self._set_fleet_state("b", lease_end=now + 12 * 3600, state="keepalive",
                              extra_sample={"root": {"used": 4.5, "total": 50.0, "ok": True}})
        # 关闭 auto_renew 时 blocked 为空
        self.assertEqual(FO.view(cfg, hosts=[], t=now)["auto_renew"]["blocked"], {})

        cfg = self._cfg(auto_renew=True, auto_renew_h=24, force_warn_min=60, force_renew_min=30)
        # 未登录时优先级最高
        v_no = FO.view(cfg, hosts=[], t=now)["auto_renew"]
        self.assertEqual(v_no["blocked"]["a"], "平台未登录")
        self.assertEqual(v_no["blocked"]["b"], "平台未登录")

        # 登录后按现场阻断原因透出：a 在跑实验，b 本地盘写入 4.5 GiB
        self._login_sess(now)
        v1 = FO.view(cfg, hosts=[], t=now)["auto_renew"]
        self.assertIn("在跑实验", v1["blocked"]["a"])
        self.assertIn("train.py", v1["blocked"]["a"])
        self.assertEqual(v1["blocked"]["b"], "本地盘写入 4.5 GiB")

        # CPU/内存高负载
        self._set_fleet_state("b", lease_end=now + 12 * 3600, state="keepalive",
                              extra_sample={"share": False, "cpu_real": 12.0, "cpu_quota": 16.0})
        self.assertEqual(FO.view(cfg, hosts=[], t=now)["auto_renew"]["blocked"]["b"], "CPU/内存高负载")

        # 温和段已熔断优先于现场状态
        FO._finish_auto_try("a", round(now + 10 * 3600), "gentle", ok=False, err="平台拒绝", t=now)
        self.assertIn("温和段已熔断", FO.view(cfg, hosts=[], t=now)["auto_renew"]["blocked"]["a"])

        # 标为「本期不续」后不再出现在 blocked 中
        FO.set_skip_renew("a", True, cfg=cfg, hosts=[], account="boss", t=now)
        self.assertNotIn("a", FO.view(cfg, hosts=[], t=now)["auto_renew"]["blocked"])

        # 窗口外（> 24h）与已空闲可触发均不出现在 blocked 中
        self._set_fleet_state("b", lease_end=now + 30 * 3600, state="job", work=[{"kind": "job", "label": "long.py"}])
        self.assertNotIn("b", FO.view(cfg, hosts=[], t=now)["auto_renew"]["blocked"])
        self._set_fleet_state("b", lease_end=now + 10 * 3600, state="keepalive")
        self.assertNotIn("b", FO.view(cfg, hosts=[], t=now)["auto_renew"]["blocked"])

        # 自用机 worker 状态不可用
        mine_slot = {"id": "m1", "label": "自用1", "holder": "ME", "ssh": "n3", "port": 2222,
                     "pool": "priv", "job": "me1", "mine": True}
        with mock.patch.object(FO.FB, "slots", return_value=[mine_slot]):
            hosts = [{"id": "m1", "lease_end": now + 8 * 3600, "status": None, "worker_up": False}]
            v_m = FO.view(cfg, hosts=hosts, t=now)["auto_renew"]
            self.assertEqual(v_m["blocked"]["m1"], "worker 状态不可用")

    def test_ignore_mine_lw_safety_boundary(self):
        """auto_renew_ignore_mine_lw=True 仅放行自用机 lw.risk；现场复核有在跑任务仍严格拦截；借用机与他人机完全不受影响。"""
        now = 1_800_000_000.0
        self._login_sess(now)
        mine_slot = {"id": "m1", "label": "自用1", "holder": "ME", "ssh": "n3", "port": 2222,
                     "pool": "priv", "job": "me1", "mine": True}
        other_slot = {"id": "a", "label": "AA", "holder": "AA", "ssh": "n1", "port": 1111,
                      "pool": "priv", "job": "AA"}
        borrow_slot = {"id": "b", "label": "BB", "holder": "BB", "ssh": "n2", "port": 2222,
                       "pool": "priv", "job": "BB"}
        lw_big = {"user": 5.2, "shm": 0.0, "ok": True, "risk": True, "scan": {"top": [["/tmp/cache", 5.2]]}}
        mine_host = {"id": "m1", "lease_end": now + 10 * 3600, "worker_up": True,
                     "status": {"t": now, "running": [], "info": {"gpus": [{"i": 0, "procs": []}]}},
                     "lw": lw_big}
        borrow_host = {"id": "b", "lease_end": now + 10 * 3600, "worker_up": True,
                       "status": {"t": now, "running": [], "info": {"gpus": [{"i": 0, "procs": []}]}},
                       "lw": lw_big}
        self._set_fleet_state("a", lease_end=now + 10 * 3600, state="keepalive",
                              extra_sample={"root": {"used": 5.2, "total": 50.0, "ok": True}})

        # 1. 默认关闭时：自用机 m1 因本地盘写入风险被拦住，blocked 透出 5.2 GiB
        cfg_off = self._cfg(auto_renew=True, auto_renew_h=24, auto_renew_ignore_mine_lw=False)
        with mock.patch.object(FO.FB, "slots", return_value=[mine_slot, other_slot, borrow_slot]), \
             mock.patch.object(F, "borrowed", side_effect=lambda s: s["id"] == "b"):
            self.assertEqual(FO.view(cfg_off, hosts=[mine_host, borrow_host], t=now)["auto_renew"]["blocked"]["m1"], "本地盘写入 5.2 GiB")
            called = []
            FO.auto_renew_tick(cfg_off, hosts=[mine_host, borrow_host], t=now, start_fn=lambda *a, **kw: called.append(kw))
            self.assertEqual(called, [])

        # 2. 开启 auto_renew_ignore_mine_lw=True：仅放行自用机 m1（ack=[], ignore_lw=True），他人机 a 与借用机 b 依然被拦
        cfg_on = self._cfg(auto_renew=True, auto_renew_h=24, auto_renew_ignore_mine_lw=True)
        with mock.patch.object(FO.FB, "slots", return_value=[mine_slot, other_slot, borrow_slot]), \
             mock.patch.object(F, "borrowed", side_effect=lambda s: s["id"] == "b"):
            v = FO.view(cfg_on, hosts=[mine_host, borrow_host], t=now)["auto_renew"]
            self.assertTrue(v["ignore_mine_lw"])
            self.assertNotIn("m1", v["blocked"])
            self.assertEqual(v["blocked"]["a"], "本地盘写入 5.2 GiB")
            self.assertEqual(v["blocked"]["b"], "本地盘写入 5.2 GiB")

            called = []
            FO.auto_renew_tick(cfg_on, hosts=[mine_host, borrow_host], t=now, start_fn=lambda *a, **kw: called.append(kw))
            self.assertEqual(len(called), 1)
            self.assertEqual(called[0]["ids"], ["m1"])
            self.assertEqual(called[0]["ack"], [])
            self.assertTrue(called[0]["ignore_lw"])

            # 即使 m1 已试过，再次 tick 也绝不放行他人机 a 或借用机 b
            called.clear()
            FO.auto_renew_tick(cfg_on, hosts=[mine_host, borrow_host], t=now + 60, start_fn=lambda *a, **kw: called.append(kw))
            self.assertEqual(called, [])

        # 3. _need_ack 现场复核硬安全边界：
        #    - 自用机空闲 + lw_big + ignore_lw=True → 放行
        FO._need_ack("renew", mine_slot, "keepalive", "", ack=[], tail="哪台都没动", lw=lw_big, ignore_lw=True)
        #    - 自用机启动瞬间新上来在跑任务 / 外部占卡 / 没探到 → 即使 ignore_lw=True 也严格拒绝
        for bad_st, bad_what in (("job", "train.py"), ("unknown", "python3"), (None, "没探到")):
            with self.assertRaises(P.PlatformError):
                FO._need_ack("renew", mine_slot, bad_st, bad_what, ack=[], tail="哪台都没动", lw=lw_big, ignore_lw=True)
        #    - 组内他人机与借用机即使误传 ignore_lw=True 也严格拦截 lw_big
        with mock.patch.object(F, "borrowed", side_effect=lambda s: s["id"] == "b"):
            for non_mine in (other_slot, borrow_slot):
                with self.assertRaises(P.PlatformError):
                    FO._need_ack("renew", non_mine, "keepalive", "", ack=[], tail="哪台都没动", lw=lw_big, ignore_lw=True)

    def test_warn_window_idle_triggers_gentle_immediately(self):
        """30–60 分钟预警窗内发完预警后不阻断温和续租：主机变空闲立刻触发 gentle，不必干等到 30 分钟强续。"""
        now = 1_800_000_000.0
        cfg = self._cfg(auto_renew=True, auto_renew_h=24, force_warn_min=60, force_renew_min=30)
        self._login_sess(now)
        end = now + 45 * 60  # 距到期 45 分钟，位于 30–60 分钟预警窗

        # 1. 45m 时仍在跑实验 → 发 60m 高优预警，不触发温和续租
        self._set_fleet_state("a", lease_end=end, state="job", work=[{"kind": "job", "label": "exp.py"}])
        called = []
        msgs1 = FO.auto_renew_tick(cfg, hosts=[], t=now, start_fn=lambda *a, **kw: called.append(kw))
        self.assertEqual(len(msgs1), 1)
        self.assertIn("即将强续", msgs1[0])
        self.assertEqual(called, [])

        # 2. 5 分钟后（剩 40 分钟，仍在预警窗内）任务结束变空闲 → 立刻触发温和自动续租
        self._set_fleet_state("a", lease_end=end, state="keepalive")
        msgs2 = FO.auto_renew_tick(cfg, hosts=[], t=now + 5 * 60, start_fn=lambda *a, **kw: called.append(kw))
        self.assertEqual(msgs2, [])
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0]["ids"], ["a"])
        self.assertEqual(called[0]["auto_mode"], "gentle")
        self.assertEqual(called[0]["ack"], [])

        # 3. 另一台 b 在预警窗（剩 45 分钟）一开始就空闲 → 同轮发完预警后立刻触发温和续租
        self._set_fleet_state("b", lease_end=end, state="idle")
        called.clear()
        msgs3 = FO.auto_renew_tick(cfg, hosts=[], t=now + 6 * 60, start_fn=lambda *a, **kw: called.append(kw))
        self.assertEqual(len(msgs3), 1)
        self.assertIn("即将强续", msgs3[0])
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0]["ids"], ["b"])
        self.assertEqual(called[0]["auto_mode"], "gentle")

    def test_pooled_server_skips_member_notify_and_admin_holder_dedup(self):
        """入池服务器续租预警/强续完成只推管理员、不推普通成员；未入池服务器仍推普通持有人；持有人即管理员不重推（#486）。"""
        now = 1_800_000_000.0
        cfg = self._cfg(auto_renew=True, auto_renew_h=24, force_warn_min=60, force_renew_min=30)
        self.plat.jobs.append({**self.plat.jobs[-1], "id": "job-cc", "taskName": "CC", "port": "15003", "runningCount": 1})
        hf = self.d / "hosts.toml"
        hf.write_text(
            '[fleet]\ninterval = 600\n\n'
            '[[hosts]]\nid = "a"\nssh = "root@192.0.2.29"\nport = 15001\n\n'
            '[[fleet.servers]]\nid = "a"\nholder = "AA"\nssh = "root@192.0.2.29"\nport = 15001\npool = "P"\n\n'
            '[[fleet.servers]]\nid = "b"\nholder = "BB"\nssh = "root@192.0.2.30"\nport = 15002\npool = "P"\n\n'
            '[[fleet.servers]]\nid = "c"\nholder = "CC"\nssh = "root@192.0.2.31"\nport = 15003\npool = "P"\n\n'
            '[pools.pool]\nlabel = "共有池"\nhosts = ["a"]\n'
        )
        save_json(F.state_file("people.json"), {"AA": {}, "BB": {}, "CC": {}})
        with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hf)}):
            with mock.patch.object(F, "conf", return_value=cfg):
                U.add("boss", "admin", "init", person="BB")       # BB 持有人本身是管理员
                U.add("aa_user", "user", by="boss", person="AA") # AA 是已入池服务器 a 的普通持有人
                U.add("cc_user", "user", by="boss", person="CC") # CC 是未入池服务器 c 的普通持有人
            cli = self._login_sess(now)
            self.assertIsNotNone(cli)
            end = now + 45 * 60
            self._set_fleet_state("a", lease_end=end, state="job", work=[{"kind": "job", "label": "exp_a"}])
            self._set_fleet_state("b", lease_end=end, state="job", work=[{"kind": "job", "label": "exp_b"}])
            self._set_fleet_state("c", lease_end=end, state="job", work=[{"kind": "job", "label": "exp_c"}])
            sent_to = []
            msgs = FO.auto_renew_tick(cfg, hosts=[], t=now, notify_fn=lambda ms, to=None: sent_to.append((ms, to)))
            # 三台都发管理员全局通知
            self.assertEqual(len(msgs), 3)
            # 只有未入池普通持有人 cc_user 收到定向推送；已入池 aa_user 不打扰，管理员持有人 boss 不重推
            self.assertEqual([to for _, to in sent_to], [["cc_user"]])
            # 普通成员文案不含管理员专有操作提示（「请在看板标为「本期不续」」），改为联系管理员
            self.assertIn("联系管理员", sent_to[0][0][0])
            self.assertNotIn("本期不续", sent_to[0][0][0])
            self.assertTrue(any("本期不续" in m for m in msgs))

            # 校验 run_renew(auto_mode="force") 完成后同样遵守：已入池 a 不推 aa_user，未入池管理员 b 不重推 boss，未入池普通 c 推 cc_user
            pushed = []
            def fake_notify(ms, force=False, to=None, cat=None):
                pushed.append((ms, to, cat))
            def run_force(sid):
                pushed.clear()
                with mock.patch.object(FO, "notify", side_effect=fake_notify):
                    FO.start("renew", cfg, None, ids=[sid], ack=[sid], pace=0, poll=0.01, wait_s=5,
                             ssh_poll=0.01, ssh_wait_s=5, probe=lambda x: ("idle", None), ssh_fn=lambda *a, **k: (0, "ok", ""),
                             forget_fn=lambda s: None, auto_mode="force", auto_end=round(end))
                    # 等操作线程本身退出，而不是等 op.json 的 active 变 False：r.done() 先清 active，
                    # 线程随后才发收尾的 fleet_ops 通知，只看 active 会在通知发出前就断言（#615）。
                    for th in threading.enumerate():
                        if th.name == "fleet-renew":
                            th.join(10)
                self.assertFalse(FO.op().get("active"))
                self.assertIsNone(FO.op().get("error"), FO.op())

            run_force("a")
            # a 已入池：只有 1 条管理员 fleet_ops 通知，没有推给 aa_user 的定向通知
            self.assertFalse(any(to for _, to, _ in pushed), pushed)
            self.assertEqual(sum(1 for _, to, cat in pushed if to is None and cat == "fleet_ops"), 1)

            run_force("b")
            # b 未入池但持有人 boss 本身是管理员：同样只推 1 条管理员通知，不重复定向推 boss
            self.assertFalse(any(to for _, to, _ in pushed), pushed)
            self.assertEqual(sum(1 for _, to, cat in pushed if to is None and cat == "fleet_ops"), 1)

            run_force("c")
            # c 未入池且持有人为普通成员 cc_user：管理员收到 1 条 fleet_ops，cc_user 收到 1 条 host_lease
            self.assertEqual([to for _, to, cat in pushed if to], [["cc_user"]])
            self.assertEqual(sum(1 for _, to, cat in pushed if to is None and cat == "fleet_ops"), 1)


if __name__ == "__main__":
    unittest.main()

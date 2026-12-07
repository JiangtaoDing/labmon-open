"""Issue #321 平台异常停机自动核对并重新开机保卡的离线测试。

    LABMON_NO_NOTIFY=1 LABMON_NO_KEYCHAIN=1 python3.11 -m unittest tests.test_auto_recover -v
"""
from __future__ import annotations

import base64
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import NO_HOSTS, board, make_token, post_req  # noqa: E402
from test_fleetops import FleetPlat, PRIV, PUB, cfg as plat_fleet_cfg  # noqa: E402

os.environ["LABMON_LAN"] = "on"
os.environ["LABMON_HOSTS"] = NO_HOSTS
os.environ["LABMON_NO_NOTIFY"] = "1"
os.environ["LABMON_NO_KEYCHAIN"] = "1"

from labmon import config as C  # noqa: E402
from labmon import fleet as F  # noqa: E402
from labmon import fleetops as FO  # noqa: E402
from labmon import lease as LS  # noqa: E402
from labmon import platform as P  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon.records import records  # noqa: E402
from labmon.state import save_json  # noqa: E402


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


def _clone_cfg(job_name: str, port: int, pool_id: str = "p1") -> dict:
    return {
        "taskName": job_name,
        "poolId": pool_id,
        "machineAmount": 1,
        "envMap": {},
        "cloneStorageVolumeVOList": [{"mountPath": "/root/data1", "perm": "rw", "storagePath": "/nfs/team"}],
        "cloneTaskRoleVOList": [{
            "taskRoleName": "taskRole1",
            "imageName": "reg/ubuntu:aa",
            "specificationId": "s",
            "runCmd": "/etc/init.d/ssh restart && sleep infinity",
            "cloneTaskHostPortDTOList": [{"containerPort": 22, "hostPort": port}],
        }],
    }


class AutoRecoverTest(unittest.TestCase):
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
        c.update(auto_recover=True, auto_recover_min=3, auto_recover_cool_min=30)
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

    def _save_boot(self, sid: str, job: str, port: int, *, pool: str = PRIV, dropped: dict | None = None):
        b = FO.boot()
        e = {"holder": job, "job": job, "pool": pool, "ports": {"22": str(port)}, "clone": _clone_cfg(job, port)}
        if dropped is not None:
            e["dropped"] = dropped
        b[sid] = e
        save_json(F.state_file("boot.json"), b)

    def _set_fleet_down(self, sid: str, *, fails: int, since: float | None, down: str | None = "连不上"):
        sts = F._load_state()
        sts[sid] = {
            "started": (since or 1_800_000_000) - 86400,
            "last": (since or 1_800_000_000) - 60,
            "fails": fails,
            "since": since,
            "down": down,
            "sample": {"state": "keepalive", "work": []},
        }
        F._save_state(sts)

    def _set_fleet_online(self, sid: str, now: float):
        sts = F._load_state()
        sts[sid] = {
            "started": now - 86400,
            "last": now - 10,
            "fails": 0,
            "since": None,
            "down": None,
            "sample": {"state": "keepalive", "work": []},
        }
        F._save_state(sts)

    def test_single_blip_and_threshold_not_triggered(self):
        """单次瞬断（fails=1）或失联不足门槛（< 3m）绝不触发、不查平台。"""
        now = 1_800_000_000.0
        cfg = self._cfg()
        self._login_sess(now)
        self._save_boot("a", "AA", 15001)
        self.plat.jobs[0]["runningCount"] = 0

        # fails=1 即使时间够也不触发
        self._set_fleet_down("a", fails=1, since=now - 600, down=None)
        self.plat.calls.clear()
        FO.auto_recover_tick(cfg, hosts=[], t=now)
        self.assertEqual(self.plat.calls, [])

        # fails=2 但持续仅 120s (< 180s) 不触发
        self._set_fleet_down("a", fails=2, since=now - 120, down=None)
        self.plat.calls.clear()
        FO.auto_recover_tick(cfg, hosts=[], t=now)
        self.assertEqual(self.plat.calls, [])

    def test_platform_still_running_adds_30m_cooldown(self):
        """SSH 连续失联但平台核对作业仍在运行/排队中：不动平台，加 30 分钟冷却避免反复查平台。"""
        now = 1_800_000_000.0
        cfg = self._cfg()
        self._login_sess(now)
        self._save_boot("a", "AA", 15001)
        self.plat.jobs[0]["runningCount"] = 1
        self._set_fleet_down("a", fails=3, since=now - 300)

        started = []
        self.plat.calls.clear()
        FO.auto_recover_tick(cfg, hosts=[], t=now, start_fn=lambda *a, **kw: started.append((a, kw)))
        self.assertEqual(started, [])
        self.assertEqual([c[0] for c in self.plat.calls], ["/workManage/list"])
        ar = FO.auto_recover_state()
        self.assertIn("a", ar["cooldown"])
        self.assertEqual(ar["cooldown"]["a"]["until"], round(now + 30 * 60))

        # 冷却期内（10 分钟后）不再查平台
        self.plat.calls.clear()
        FO.auto_recover_tick(cfg, hosts=[], t=now + 600, start_fn=lambda *a, **kw: started.append((a, kw)))
        self.assertEqual(self.plat.calls, [])

        # 平台返回排队中（runningCount=0, status="pending"）同样视为活跃、不动平台
        self.plat.jobs[0]["runningCount"] = 0
        self.plat.jobs[0]["status"] = "pending"
        self.plat.calls.clear()
        FO.auto_recover_tick(cfg, hosts=[], t=now + 31 * 60, start_fn=lambda *a, **kw: started.append((a, kw)))
        self.assertEqual(started, [])
        self.assertEqual([c[0] for c in self.plat.calls], ["/workManage/list"])

    def test_platform_stopped_recovers_fleet_and_keeps_alive(self):
        """平台确认已停机：自动按 boot.json 克隆配置提交新作业，组内他人机只拉起保活并通知持有人与管理员。"""
        now = 1_800_000_000.0
        cfg = self._cfg()
        cli = self._login_sess(now)
        self._save_boot("a", "AA", 15001)
        self.plat.jobs[0]["runningCount"] = 0
        self._set_fleet_down("a", fails=3, since=now - 300)

        # 绑定人员 AA → 账号 alice 以便校验持有人通知
        save_json(F.state_file("people.json"), {"AA": {}, "BB": {}})
        U.add("boss", "admin", "init", person="BB")
        U.add("alice", "user", by="boss", person="AA")
        called = []
        FO.auto_recover_tick(cfg, hosts=[], t=now, start_fn=lambda kind, c, code, **kw: called.append((kind, kw)))
        self.assertEqual(len(called), 1)
        self.assertEqual(called[0][0], "recover")
        self.assertEqual(called[0][1]["ids"], ["a"])

        # 执行 run_recover 完整提交流程（用假 ssh 与 ka_start）
        save_json(F.state_file("op.json"), {"kind": "recover", "active": True, "ids": ["a"], "servers": {"a": {}},
                                            "steps": [{"name": n, "state": "wait", "note": None} for n in FO.steps_of("recover", cfg, ["a"])]})
        notified = []
        ka_called = []
        with mock.patch.object(FO, "notify", side_effect=lambda msgs, **kw: notified.append((msgs, kw))), \
             mock.patch.object(F, "ka_start", side_effect=lambda s, c, who, fn: (ka_called.append(s["id"]), ("ok", "started"))[1]):
            FO.run_recover(cfg, cli, None, ["a"], pace=0, poll=0.01, ssh_poll=0.01,
                           probe=lambda sid: ("keepalive", ""), ssh_fn=lambda s, cmd, timeout=60: (0, "", ""),
                           forget_fn=lambda s: None, t=now, down_since=round(now - 300))
        op = FO.op()
        self.assertFalse(op.get("active"))
        self.assertIsNone(op.get("error"), op)
        self.assertEqual(ka_called, ["a"])
        # 管理员通知 + 持有人 alice 通知
        self.assertTrue(any(not kw.get("to") for _, kw in notified))
        self.assertTrue(any(kw.get("to") == ["alice"] for _, kw in notified))
        # boot.json 已更新为新作业，src="自动拉起"
        b = FO.boot()["a"]
        self.assertEqual(b["src"], "自动拉起")
        # 审计事件记入 auto_recover
        evs = [e for e in records(host="a", cat="op") if e.get("kind") == "auto_recover"]
        self.assertTrue(any("自动拉起" in e["msg"] for e in evs))

    def test_mine_host_recover_launches_worker(self):
        """自用主机异常停机：自动拉起后走 mine_up 拉起 worker（不走 keepalive）。"""
        now = 1_800_000_000.0
        hf = self.d / "hosts.toml"
        hf.write_text(f"""
[[hosts]]
id = "29"
label = "29（自用）"
ssh = "root@192.0.2.29"
port = 15155
platform = "{self.plat.url}"
platform_user = "u"
platform_job = "ALICE"
platform_holder = "ALICE"
platform_pool = "{PRIV}"
lease_days = 7

[fleet]
platform = "{self.plat.url}"
platform_user = "u"
private_pools = ["{PRIV}"]
auto_recover = true
auto_recover_min = 3
auto_recover_cool_min = 30
""")
        with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hf)}):
            cfg = F.conf()
            cli = self._login_sess(now)
            self._save_boot("29", "ALICE", 15155)
            for j in self.plat.jobs:
                if j["taskName"] == "ALICE":
                    j["runningCount"] = 0
            hosts = [{"id": "29", "health": {"state": "down", "fails": 3, "since": now - 300}}]
            called = []
            FO.auto_recover_tick(cfg, hosts=hosts, t=now, start_fn=lambda kind, c, code, **kw: called.append((kind, kw)))
            self.assertEqual(len(called), 1)
            self.assertEqual(called[0][1]["ids"], ["29"])

            save_json(F.state_file("op.json"), {"kind": "recover", "active": True, "ids": ["29"], "servers": {"29": {}},
                                                "steps": [{"name": n, "state": "wait", "note": None} for n in FO.steps_of("recover", cfg, ["29"])]})
            worker_started = []
            with mock.patch.object(FO, "notify"), \
                 mock.patch.object(FO.R, "begin"), \
                 mock.patch.object(FO.R, "after", side_effect=lambda hid, label, end, **kw: (worker_started.append(hid), "worker 已拉起")[1]):
                FO.run_recover(cfg, cli, None, ["29"], pace=0, poll=0.01, ssh_poll=0.01,
                               ssh_fn=lambda s, cmd, timeout=60: (0, "", ""), forget_fn=lambda s: None,
                               t=now, down_since=round(now - 300))
            self.assertEqual(worker_started, ["29"])
            self.assertIsNone(FO.op().get("error"))

    def test_circuit_breaker_and_reset_after_online(self):
        """同一次掉线失败即熔断绝不重试；重新上线后再次掉线可触发新一轮。"""
        now = 1_800_000_000.0
        cfg = self._cfg()
        self._login_sess(now)
        self._save_boot("a", "AA", 15001)
        self.plat.jobs[0]["runningCount"] = 0
        self._set_fleet_down("a", fails=3, since=now - 300)

        # 第一次启动失败 -> 立刻熔断
        def boom(*a, **kw):
            raise P.PlatformError("卡位已满")
        msgs = FO.auto_recover_tick(cfg, hosts=[], t=now, start_fn=boom)
        self.assertTrue(any("不再重试" in m for m in msgs))
        self.assertIs(FO.auto_recover_state()["tried"]["a"]["ok"], False)

        # 同一次掉线（since 不变）再次 tick：绝不再查平台、绝不重试
        self.plat.calls.clear()
        called = []
        FO.auto_recover_tick(cfg, hosts=[], t=now + 600, start_fn=lambda *a, **kw: called.append(a))
        self.assertEqual(self.plat.calls, [])
        self.assertEqual(called, [])

        # 主机重新上线 -> 清除旧熔断记录
        self._set_fleet_online("a", now + 1200)
        FO.auto_recover_tick(cfg, hosts=[], t=now + 1200, start_fn=lambda *a, **kw: called.append(a))
        self.assertNotIn("a", FO.auto_recover_state()["tried"])

        # 再次发生新掉线 -> 允许触发新一轮
        self._set_fleet_down("a", fails=3, since=now + 1800)
        FO.auto_recover_tick(cfg, hosts=[], t=now + 2100, start_fn=lambda *a, **kw: called.append(a))
        self.assertEqual(len(called), 1)

    def test_auth_lost_never_logs_in_and_dedupes_alert(self):
        """登录态失效或核对遇 AuthError：绝不尝试登录，按掉线事件去重推 1 次紧急告警，且并发核对 SESS['cli']。"""
        now = 1_800_000_000.0
        cfg = self._cfg()
        self._save_boot("a", "AA", 15001)
        self._set_fleet_down("a", fails=3, since=now - 300)

        # 未登录状态：不调平台，发 1 次紧急告警
        self.plat.calls.clear()
        msgs1 = FO.auto_recover_tick(cfg, hosts=[], t=now)
        self.assertEqual(self.plat.calls, [])
        self.assertEqual(len(msgs1), 1)
        self.assertIn("补登", msgs1[0])

        # 同次掉线再次 tick：去重不再刷屏
        msgs2 = FO.auto_recover_tick(cfg, hosts=[], t=now + 120)
        self.assertEqual(msgs2, [])

        # 已登录但服务端令牌被顶掉 -> 查 jobs 遇 AuthError -> logout + 发 1 次紧急告警
        self._set_fleet_online("a", now + 300)
        FO.auto_recover_tick(cfg, hosts=[], t=now + 300)
        self._set_fleet_down("a", fails=3, since=now + 600)
        self._login_sess(now + 600)
        self.plat.tokens.clear()
        self.plat.calls.clear()
        msgs3 = FO.auto_recover_tick(cfg, hosts=[], t=now + 900)
        self.assertEqual([c[0] for c in self.plat.calls], ["/workManage/list"])
        self.assertEqual(len(msgs3), 1)
        self.assertIsNone(FO.SESS["cli"])
        self.assertEqual(FO.session(now + 900)["state"], "expired")

        # 并发保护：核对途中 SESS["cli"] 已被首页补登换成新会话，绝不误清它
        self._set_fleet_online("a", now + 1200)
        FO.auto_recover_tick(cfg, hosts=[], t=now + 1200)
        self._set_fleet_down("a", fails=3, since=now + 1500)
        old_cli = self._login_sess(now + 1500)
        new_cli = P.Client(self.plat.url)
        new_cli.token = _jwt_with_exp(now + 40 * 3600)

        def swap_and_raise(name=""):
            FO.SESS["cli"] = new_cli
            raise P.AuthError("旧令牌失效")

        with mock.patch.object(old_cli, "jobs", side_effect=swap_and_raise):
            FO.auto_recover_tick(cfg, hosts=[], t=now + 1800)
        self.assertIs(FO.SESS["cli"], new_cli)

    def test_skip_recover_and_off_and_standby_and_route_auth(self):
        """单台豁免、已关机（#632 起关机即删掉登记，只剩 boot.json 的开机参数与 dropped）、备用节点均跳过；POST /fleet/op/skip_recover 需 admin+ops 权限。"""
        now = 1_800_000_000.0
        cfg = self._cfg()
        cfg["servers"] = [s for s in cfg["servers"] if s["id"] != "b"]
        self._login_sess(now)
        self._save_boot("a", "AA", 15001)
        self._save_boot("b", "BB", 15002, pool=PUB, dropped={"t": round(now - 600), "holder": "BB", "port": 15002, "pool": PUB})
        self.plat.jobs[0]["runningCount"] = 0
        self.plat.jobs[5]["runningCount"] = 0
        self._set_fleet_down("a", fails=3, since=now - 300)
        self._set_fleet_down("b", fails=3, since=now - 300)

        # 单台豁免 a：a 跳过，b 已删掉登记 -> 均不查平台
        FO.set_skip_recover("a", True, cfg=cfg, account="boss", t=now)
        self.plat.calls.clear()
        FO.auto_recover_tick(cfg, hosts=[], t=now)
        self.assertEqual(self.plat.calls, [])

        # b 关了机、登记还没删成（dropped.pending，finish_drops 下一轮再删；#638 审查）：还登记着也不当异常停机拉起
        self._save_boot("b", "BB", 15002, pool=PUB, dropped={"t": round(now - 600), "holder": "BB", "port": 15002, "pool": PUB, "pending": True})
        FO.auto_recover_tick(self._cfg(), hosts=[], t=now)
        self.assertEqual(self.plat.calls, [])

        # 取消豁免但在备用节点：同样跳过
        FO.set_skip_recover("a", False, cfg=cfg, account="boss", t=now)
        with mock.patch.object(LS, "primary", return_value=False):
            FO.auto_recover_tick(cfg, hosts=[], t=now)
            self.assertEqual(self.plat.calls, [])

        # HTTP 路由鉴权校验：普通用户 403，管理员+ops 200
        hf = self.d / "hosts.toml"
        hf.write_text(f"""
[fleet]
platform = "{self.plat.url}"
platform_user = "u"
private_pools = ["{PRIV}"]
auto_recover = true

[[fleet.servers]]
id = "a"
holder = "AA"
ssh = "root@192.0.2.29"
port = 15001
pool = "{PRIV}"
""")
        with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hf)}):
            save_json(F.state_file("people.json"), {"AA": {}, "BB": {}})
            srv = board(self, scopes=("admin",))
            lan_url = f"http://127.0.0.1:{srv.server_address[1]}"
            t_admin = os.environ["LABMON_TOKEN"]
            t_member = make_token("amy", "user", ("read", "project"))
            code1, _ = _post(f"{lan_url}/fleet/op/skip_recover", {"id": "a", "skip": True}, t_member)
            self.assertEqual(code1, 403)
            code2, body2 = _post(f"{lan_url}/fleet/op/skip_recover", {"id": "a", "skip": True}, t_admin)
            self.assertEqual(code2, 200)
            self.assertIn("a", body2["auto_recover"]["skip"])

    def test_fleet_low_load_mem_limit_fallback_and_conf_validation(self):
        """顺带校验 _fleet_low_load 支持 mem.limit 与 mem_limit，以及 [fleet] 新配置边界校验。"""
        cfg = self._cfg()
        # mem.limit 嵌套结构高占用应被拦截
        self.assertFalse(FO._fleet_low_load({"mem_anon": 40, "mem": {"limit": 100}}, cfg))
        self.assertTrue(FO._fleet_low_load({"mem_anon": 10, "mem": {"limit": 100}}, cfg))
        self.assertFalse(FO._fleet_low_load({"mem_anon": 40, "mem_limit": 100}, cfg))

        bad = self.d / "bad.toml"
        bad.write_text("[fleet]\nauto_recover = 'yes'\n")
        with self.assertRaises(C.ConfigError):
            F.conf(bad)
        bad.write_text("[fleet]\nauto_recover = true\nauto_recover_min = 0\n")
        with self.assertRaises(C.ConfigError):
            F.conf(bad)
        bad.write_text("[fleet]\nauto_recover = true\nauto_recover_cool_min = 1\n")
        with self.assertRaises(C.ConfigError):
            F.conf(bad)

    def test_admin_holder_dedup_on_auto_recover(self):
        """异常停机自动拉起通知：持有人即管理员不重推，已入池服务器不推普通成员，未入池普通持有人文案改写为联系管理员（#486）。"""
        now = 1_800_000_000.0
        cfg = self._cfg()
        hf = self.d / "hosts.toml"
        hf.write_text(
            '[fleet]\ninterval = 600\n\n'
            '[[hosts]]\nid = "c"\nssh = "root@198.51.100.27"\nport = 15003\n\n'
            '[[fleet.servers]]\nid = "a"\nholder = "AA"\nssh = "root@198.51.100.29"\nport = 15001\npool = "P"\n\n'
            '[[fleet.servers]]\nid = "b"\nholder = "BB"\nssh = "root@198.51.100.27"\nport = 15002\npool = "P"\n\n'
            '[[fleet.servers]]\nid = "c"\nholder = "CC"\nssh = "root@198.51.100.27"\nport = 15003\npool = "P"\n\n'
            '[pools.pool]\nlabel = "共有池"\nhosts = ["c"]\n'
        )
        save_json(F.state_file("people.json"), {"AA": {}, "BB": {}, "CC": {}})
        with mock.patch.dict(os.environ, {"LABMON_HOSTS": str(hf)}):
            with mock.patch.object(F, "conf", return_value=cfg):
                U.add("boss", "admin", "init", person="AA")        # a 的持有人本身是管理员
                U.add("bb_user", "user", by="boss", person="BB")   # b 未入池，普通持有人
                U.add("cc_user", "user", by="boss", person="CC")   # c 已入池，普通持有人
            self._save_boot("a", "AA", 15001)
            self._save_boot("b", "BB", 15002, pool=PUB)
            self._save_boot("c", "CC", 15003, pool=PUB)
            self._set_fleet_down("a", fails=3, since=now - 300)
            self._set_fleet_down("b", fails=3, since=now - 300)
            self._set_fleet_down("c", fails=3, since=now - 300)
            # 未登录时三台触发登录失效紧急告警：管理员只走全局 out，定向 notify_fn 只含未入池普通持有人 bb_user
            sent_to = []
            msgs = FO.auto_recover_tick(cfg, hosts=[], t=now, notify_fn=lambda ms, to=None: sent_to.append((ms, to)))
            self.assertEqual(len(msgs), 3)
            self.assertEqual([to for _, to in sent_to], [["bb_user"]])
            self.assertIn("联系管理员处理", sent_to[0][0][0])
            self.assertNotIn("去首页补登", sent_to[0][0][0])
            self.assertTrue(any("去首页补登" in m for m in msgs))

    def test_probe_suppress_up_keeps_other_host_lease_and_fleet_ops(self):
        """#808：_probe(suppress_up=True) 仅抑制当前主机的恢复连接推送，仍记 fleet_up 并清 down，且不吞掉其他主机的租期提醒与保活异常。"""
        from labmon import records as RC
        from test_fleet import probe_out
        now = 1_800_000_000.0
        cfg = self._cfg()
        # a 此前已掉线；b 正常在线但刚进入 6h 租期提醒窗
        F._save_state({
            "a": {"fails": 3, "since": now - 600, "down": "连不上", "started": now - 86400, "warned": []},
            "b": {"fails": 0, "down": None, "started": now - 7 * 86400 + 3 * 3600, "warned": []},
        })
        save_json(F.state_file("people.json"), {"AA": {}, "BB": {}})
        with mock.patch.object(F, "conf", return_value=cfg):
            U.add("boss", "admin", "init", person="AA")
            U.add("bb_user", "user", by="boss", person="BB")
        raw_a = probe_out(clock=now, started=now - 60)
        groups, per_user = {}, {}
        ret = F.tick(now, fetch_fn=lambda s: (raw_a, None), cfg=cfg, force="a",
                     groups=groups, per_user=per_user, suppress_up=True)
        # a 的恢复连接被抑制，但 b 的租期提醒完整保留在管理员与持有人通道
        self.assertFalse(any("恢复连接" in m for m in ret), ret)
        self.assertTrue(any("BB" in m and "租期将到" in m for m in groups.get("host_lease") or []), groups)
        self.assertIn("bb_user", per_user)
        self.assertTrue(any("租期将到" in m for m in per_user["bb_user"]), per_user)
        # a 的 down 状态已清除，且 fleet_up 事件仍落库
        self.assertIsNone(F._load_state()["a"].get("down"))
        evs = [e for e in RC.records(since=now - 60) if e.get("kind") == "fleet_up" and e.get("host") == "a"]
        self.assertEqual(len(evs), 1)
        # _probe(suppress_up=True) 会把 suppress_up 透传给 F.tick 并照常调 notify_tick
        pushed = []
        with mock.patch.object(FO.F, "tick", side_effect=lambda **kw: (
            self.assertTrue(kw.get("suppress_up")),
            kw["groups"].setdefault("host_lease", []).append("租期将到：BB 剩 3 小时"),
            kw["per_user"].setdefault("bb_user", []).append("BB（b）租期将到：剩 3 小时"),
            [],
        )[-1]), mock.patch.object(FO.F, "notify_tick", side_effect=lambda g, u: pushed.append((g, u))):
            FO._probe("a", suppress_up=True)
        self.assertEqual(pushed, [({"host_lease": ["租期将到：BB 剩 3 小时"]}, {"bb_user": ["BB（b）租期将到：剩 3 小时"]})])


if __name__ == "__main__":
    unittest.main()

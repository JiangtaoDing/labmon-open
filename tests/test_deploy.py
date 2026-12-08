"""部署脚本（tools/deploy.py，Issue #75、#164）与服务端收部署（labmon/deploy.py）：git、launchctl、HTTP、子进程与时钟都打桩，不碰 8765、launchctl、ssh；
远端模式起一个端口 0 的真看板服务，服务端 checkout 与本地主 checkout 都是临时 git 仓库。

    python -m unittest tests.test_deploy -v
"""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("deploy", ROOT / "tools" / "deploy.py")
DP = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(DP)
sys.path.insert(0, str(ROOT / "tests"))
from fixtures import no_git_env  # noqa: E402


def setUpModule():
    """临时仓库上的 git（sh_git 与被测的部署代码）不认继承来的 GIT_DIR 之类：整个模块都去掉。"""
    unittest.addModuleCleanup(no_git_env().stop)


def real_env():
    """部署时的环境：没有把状态目录、主机清单、内网状态指到别处的测试变量（整套测试带着 LABMON_STATE 跑）。"""
    env = {k: v for k, v in os.environ.items() if k not in DP.TEST_ENV}
    return mock.patch.dict(os.environ, env, clear=True)


class PythonTest(unittest.TestCase):
    def test_wrong_interpreter(self):
        import io
        err = io.StringIO()
        with mock.patch.object(sys, "stderr", err), self.assertRaises(SystemExit) as c:
            DP.need_python((3, 8))
        self.assertEqual(c.exception.code, 2)
        self.assertIn("python3.11", err.getvalue())
        DP.need_python((3, 11))

    def test_help_names_interpreter(self):
        import io
        out = io.StringIO()
        with mock.patch.object(sys, "stdout", out), self.assertRaises(SystemExit):
            DP.main(["--help"])
        self.assertIn("python3.11", out.getvalue())


class Rig:
    """一次部署的假环境：git 的回答、看板服务、日志文件、时钟。calls 记下做过的外部动作。"""

    def __init__(self, tmp: Path, files=(), commits=None, hosts=None, busy=None, up=True):
        self.t = 1_000_000.0
        self.head, self.pulled = "aaa1111", False
        self.files = list(files)
        self.commits = commits if commits is not None else ([f"bbb222{i} 提交 {i}" for i in range(2)] if files else [])
        self.hosts = hosts if hosts is not None else [{"id": "a", "auto": True, "status": {"t": 1}, "worker_up": True, "age": 5}]
        self.busy = list(busy or [])
        self.up = up
        self.calls: list = []
        self.gitdir = (".git", ".git")
        self.branch, self.dirty = "main", ""
        self.log = tmp / "labmon.log"
        self.pending = tmp / "deploy_pending.json"
        self.log.write_text("[labmon] 11-09 10:00:00 服务启动：http://127.0.0.1:8765/ ；项目 a\n")
        self.age_after_start = 3        # 拉起之后的采集里，worker 状态的 age
        self.lag = 0                    # 拉起之后还有几次采集读到的是旧 worker 的状态（新 worker 还没写出第一份，#70）
        self.timeouts = 0               # 接下来几次采集超时（504，看板上还是旧快照）
        self.tok, self.me = "lm_部署令牌", 200   # 部署令牌（#160）与看板认不认它（/api/me 的状态码）
        self.tells: list[dict] = []             # 记下发给 POST /api/deploy/tell 的请求体
        self.tell_resp: tuple[int, bytes] = (200, json.dumps({"notified": ["p1"], "skipped": [], "msg": "已通知 1 个活跃项目"}).encode())
        self.reports: list[dict] = []           # 记下发给 POST /api/report/deployed 的请求体（#657）
        self.reports_resp: tuple[int, bytes] = (200, json.dumps({"advanced": 0, "pending": 0, "stale": 0}).encode())

    # ---- 假的外部动作 ----
    def git(self, *a):
        if a[:1] == ("pull",):
            self.calls.append("pull")
            self.pulled = True
            return ""
        if a == ("rev-parse", "--git-dir", "--git-common-dir"):
            return "\n".join(self.gitdir)
        if a == ("rev-parse", "--abbrev-ref", "HEAD"):
            return self.branch
        if a[:1] == ("status",):
            return self.dirty
        if a == ("rev-parse", "--short", "HEAD"):
            return "ccc3333" if self.pulled and self.commits else self.head
        if a[:1] == ("log",):
            return "\n".join(self.commits)
        if a[:1] == ("diff",):
            return "\n".join(self.files)
        raise AssertionError(f"没想到的 git {a}")

    def snap(self, stale=False):
        hs = []
        for h in self.hosts:
            h = dict(h)
            if h["id"] in self.started:
                h["age"] = self.t - self.started[h["id"]] + 1 if stale else self.age_after_start
            hs.append(h)
        return {"generated": self.t, "hosts": hs, "projects": []}

    def http(self, method, path, timeout=30, body=None):
        self.calls.append(f"{method} {path}")
        if path == "/api/me":
            return (self.me, b"{}") if self.up else (0, b"")
        if method == "POST" and path == "/collect?fresh":
            self.t += 5
            if self.timeouts:
                self.timeouts -= 1
                return 504, '{"error": "采集超时"}'.encode()
            stale = bool(self.started) and self.lag > 0
            self.lag -= stale
            self.last = self.snap(stale)
            return 200, json.dumps(self.last).encode()
        if path == "/overview.json":                     # 看板上的是最后一次采完的那份
            return 200, json.dumps(self.last).encode()
        if method == "POST" and path == "/api/deploy/tell":
            self.tells.append(dict(body or {}))
            return self.tell_resp
        if method == "POST" and path == "/api/report/deployed":
            self.reports.append(dict(body or {}))
            return self.reports_resp
        raise AssertionError(f"没想到的请求 {method} {path}")

    def kickstart(self):
        self.calls.append("kickstart")
        if self.up:
            with self.log.open("a") as f:
                f.write("[labmon] 11-09 10:05:00 服务启动：http://127.0.0.1:8765/ ；项目 a\n")

    def worker_start(self, hid):
        self.calls.append(f"start {hid}")
        self.t += 2
        return 0, "已拉起\n"

    def get_busy(self):
        return self.busy.pop(0) if self.busy else {}

    def sleep(self, s):
        self.t += s

    def run(self, wait=30, *, notify=True, tell_projects=None):
        self.started = {}
        self.last = self.snap()
        orig = self.worker_start

        def ws(hid):
            self.started[hid] = self.t
            return orig(hid)
        with real_env(), mock.patch.multiple(DP, git=self.git, http=self.http, kickstart=self.kickstart, worker_start=ws, busy=self.get_busy, token=lambda: self.tok,
                                             _now=lambda: self.t, _sleep=self.sleep, LOG=self.log, say=lambda m: None, PENDING_FILE=self.pending,
                                             page_check=lambda snap: (True, "页面过了")):
            try:
                return DP.deploy(wait, notify=notify, tell_projects=tell_projects)
            except DP.Stop as e:
                return 2, [f"没部署：{e}"]


class DeployTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def rig(self, **kw):
        return Rig(self.dir, **kw)

    def test_docs_tests_tools_only_no_restart(self):
        """只改了文档、测试、工具：不重启、不采集、不拉 worker，照样核对。"""
        r = self.rig(files=["docs/workbench.md", "AGENTS.md", "tests/test_x.py", "tools/deploy.py", ".github/x.yml", "skills/a/SKILL.md", ".claude/settings.json"])
        rc, out = r.run()
        self.assertEqual(rc, 0, out)
        self.assertNotIn("kickstart", r.calls)
        self.assertFalse([c for c in r.calls if "collect" in c or c.startswith("start")], r.calls)
        self.assertTrue(any(l.startswith("重启看板：否") for l in out), out)

    def test_code_change_restarts_and_collects_twice_fresh(self):
        """改了看板代码：重启、等服务起来、带 fresh 采集两次；没改 worker 不拉起。"""
        r = self.rig(files=["labmon/serve.py", "README.md"])
        rc, out = r.run()
        self.assertEqual(rc, 0, out)
        self.assertEqual(r.calls.count("kickstart"), 1)
        self.assertEqual(r.calls.count("POST /collect?fresh"), 2)
        self.assertLess(r.calls.index("pull"), r.calls.index("kickstart"))
        self.assertFalse([c for c in r.calls if c.startswith("start")])
        self.assertFalse([l for l in out if l.startswith("✗")], out)

    def test_worker_change_starts_live_hosts_only(self):
        """改了 worker：没 stop 过、连得上、有 worker 的主机拉起，再采集一次；stop 过的、没 worker 的不拉，连不上的记为不过。"""
        hosts = [{"id": "a", "auto": True, "status": {"t": 1}, "worker_up": True, "age": 5},
                 {"id": "b", "auto": True, "stopped": "11-09 09:00", "status": {"t": 1}, "worker_up": False, "age": 900},
                 {"id": "c", "auto": False, "status": None},
                 {"id": "d", "auto": True, "error": "ssh: connect timed out", "status": {"t": 1}, "worker_up": False, "age": 900}]
        r = self.rig(files=["labmon/labmon_worker.py"], hosts=hosts)
        rc, out = r.run()
        self.assertEqual([c for c in r.calls if c.startswith("start")], ["start a"])
        self.assertEqual(r.calls.count("POST /collect?fresh"), 3)
        self.assertEqual(rc, 1, out)
        text = "\n".join(out)
        self.assertIn("d 连不上、worker 没拉起（ssh: connect timed out）", text)
        self.assertIn("a 在写状态（3 秒前，晚于拉起）", text)
        self.assertIn("b stop 过、不查", text)

    def test_worker_pkg_change_also_starts_hosts(self):
        """#168：只改 labmon/worker/ 下的子模块（不动入口 labmon_worker.py）也要触发拉起 worker。"""
        r = self.rig(files=["labmon/worker/sched.py"])
        rc, out = r.run()
        self.assertEqual(rc, 0, out)
        self.assertEqual([c for c in r.calls if c.startswith("start")], ["start a"])
        self.assertIn("worker：改了，拉起 a", "\n".join(out))
        self.assertTrue(DP.D.has_worker(["labmon/worker/pure.py"]))
        self.assertTrue(DP.D.has_worker(["labmon/worker/sched.py"]))
        self.assertTrue(DP.D.has_worker(["labmon/labmon_worker.py"]))
        self.assertFalse(DP.D.has_worker(["labmon/serve.py"]))

    def test_deploy_tell_triggers_and_skips(self):
        """#275：改了 labmon/ 或 skills/ 且全部验活通过时自动通知；纯文档/测试/工具、无新提交、--no-notify 或验活不过时不发。"""
        # 1. 代码改动且验活全过 → 自动发 POST /api/deploy/tell
        r = self.rig(files=["labmon/serve.py", "labmon/__main__.py"])
        rc, out = r.run()
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(r.tells), 1)
        self.assertEqual(r.tells[0]["commit"], "ccc3333")
        self.assertTrue(r.tells[0]["restart"])
        self.assertFalse(r.tells[0]["worker"])
        self.assertNotIn("projects", r.tells[0])
        self.assertTrue(any("已通知 1 个活跃项目" in l for l in out), out)

        # 2. 只改 skill（不重启看板）照样通知
        r_skill = self.rig(files=["skills/lab-experiments/SKILL.md"])
        rc, out = r_skill.run()
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(r_skill.tells), 1)
        self.assertFalse(r_skill.tells[0]["restart"])

        # 3. 纯文档/测试/工具改动不骚扰
        r_doc = self.rig(files=["docs/deploy.md", "tests/test_deploy.py", "tools/deploy.py", "README.md"])
        rc, out = r_doc.run()
        self.assertEqual(rc, 0, out)
        self.assertEqual(r_doc.tells, [])

        # 4. 无新提交不发
        r_empty = self.rig(files=[], commits=[])
        rc, out = r_empty.run()
        self.assertEqual(rc, 0, out)
        self.assertEqual(r_empty.tells, [])

        # 5. notify=False (--no-notify) 不发
        r_off = self.rig(files=["labmon/serve.py"])
        rc, out = r_off.run(notify=False)
        self.assertEqual(rc, 0, out)
        self.assertEqual(r_off.tells, [])

        # 6. 验活失败（rc=1）不发
        r_bad = self.rig(files=["labmon/serve.py"], hosts=[{"id": "a", "auto": True, "status": {"t": 1}, "worker_up": False, "age": 500}])
        rc, out = r_bad.run()
        self.assertEqual(rc, 1, out)
        self.assertEqual(r_bad.tells, [])

    def test_reports_deployed_after_checks_pass(self):
        """#657：核对全部通过才推进问题报告（没新提交、--no-notify 也推进），before 是拉代码前的时刻；积压写进结论；失败只写一行、不改结论；核对没过不推进。"""
        r = self.rig(files=["labmon/serve.py"])
        r.reports_resp = (200, json.dumps({"advanced": 2, "pending": 3, "stale": 1}).encode())
        t0 = r.t
        rc, out = r.run(notify=False)
        self.assertEqual(rc, 0, out)
        self.assertEqual(r.reports, [{"before": t0}])
        self.assertLess(r.calls.index("pull"), r.calls.index("POST /api/report/deployed"))
        self.assertIn("问题报告：2 份推进为已部署并已告诉报告人；待处理 3 份（超过 2 天 1 份，总控补写处置回执）", out)
        self.assertTrue(out[-1].startswith("结论：核对全部通过"), out)

        r_none = self.rig(files=[], commits=[])
        rc, out = r_none.run()
        self.assertEqual((rc, len(r_none.reports)), (0, 1))
        self.assertIn("问题报告：没有要推进为已部署的；待处理 0 份", out)      # #686：没推进、没积压也写一行，总控分得清没调接口

        r_fail = self.rig(files=["labmon/serve.py"])
        r_fail.reports_resp = (404, b'{"error": "not found"}')
        rc, out = r_fail.run()
        self.assertEqual(rc, 0, out)
        self.assertIn("问题报告：推进为已部署失败（不影响部署）：not found", out)

        r_bad = self.rig(files=["labmon/serve.py"], hosts=[{"id": "a", "auto": True, "status": {"t": 1}, "worker_up": False, "age": 500}])
        rc, out = r_bad.run()
        self.assertEqual((rc, r_bad.reports), (1, []))

    def test_deploy_tell_projects_and_failure_warning(self):
        """#275：支持 --tell 定向过滤与 --no-notify；通知接口失败只打警告，不把成功的部署标为失败。"""
        r = self.rig(files=["labmon/serve.py"])
        rc, out = r.run(tell_projects=["p-alpha", "p-beta"])
        self.assertEqual(rc, 0, out)
        self.assertEqual(r.tells[0]["projects"], ["p-alpha", "p-beta"])

        r_fail = self.rig(files=["labmon/serve.py"])
        r_fail.tell_resp = (500, b'{"error": "boom"}')
        rc, out = r_fail.run()
        self.assertEqual(rc, 0, out)
        self.assertTrue(any("通知会话失败，不影响部署" in l for l in out), out)

        # CLI 参数解析：--no-notify 与 --tell
        captured = {}

        def fake_deploy(wait_min, *, notify=True, tell_projects=None):
            captured.update(wait=wait_min, notify=notify, tell_projects=tell_projects)
            return 0, ["ok"]

        with mock.patch.object(DP, "remote_conf", return_value={}), mock.patch.object(DP, "deploy", fake_deploy), \
                mock.patch("builtins.print"):
            self.assertEqual(DP.main(["--no-notify", "--tell", "p1,p2", "--tell", "p3"]), 0)
        self.assertEqual(captured, {"wait": 30, "notify": False, "tell_projects": ["p1", "p2", "p3"]})

    def test_overview_js_change_restarts_and_prompts_browser_check(self):
        """#168 第 3 步：只改 labmon/overview_js/*.js 触发看板重启与浏览器核对，不误判为 doc 或 worker。"""
        f = "labmon/overview_js/fleet.js"
        self.assertFalse(DP.D.is_doc(f))
        self.assertFalse(DP.D.is_worker(f))
        self.assertFalse(DP.D.has_worker([f]))
        self.assertTrue(DP.D.is_page(f))
        self.assertTrue(DP.D.is_page("labmon/common.js"))
        self.assertTrue(DP.D.is_page("labmon/overview.html"))
        self.assertFalse(DP.D.is_page("labmon/serve.py"))
        self.assertFalse(DP.D.is_page("docs/intro.html"))
        r = self.rig(files=[f])
        rc, out = r.run()
        self.assertEqual(rc, 0, out)
        self.assertIn("kickstart", r.calls)
        self.assertEqual([c for c in r.calls if c.startswith("start")], [])
        text = "\n".join(out)
        self.assertIn("worker：没改，不拉起", text)
        self.assertIn(f"在内置浏览器里核对改动处（{f}；", text)

    def test_worker_status_older_than_start_fails(self):
        """拉起之后 worker 状态的时刻（generated − age）早于拉起时刻：新 worker 没写状态，不过。"""
        r = self.rig(files=["labmon/labmon_worker.py"])
        r.lag = 10 ** 6                  # 状态一直停在拉起之前
        with mock.patch.object(DP, "SETTLE_S", 0):          # 不等：采一次就核对（旧状态还不到 AGE_OK）
            rc, out = r.run()
        self.assertEqual(rc, 1, out)
        self.assertIn("早于拉起：新 worker 没写状态", "\n".join(out))

    def test_waits_for_new_worker_state(self):
        """拉起之后头两次采集读到的还是旧 worker 的状态：再采、等到新状态才核对，核对通过（#70）。"""
        r = self.rig(files=["labmon/labmon_worker.py"])
        r.lag = 2
        rc, out = r.run()
        self.assertEqual(rc, 0, out)
        self.assertEqual(r.calls.count("POST /collect?fresh"), 5)
        self.assertIn("a 在写状态（3 秒前，晚于拉起）", "\n".join(out))

    def test_waits_for_collect_after_timeout(self):
        """拉起之后那次采集超时（看板上还是拉起前的快照）：再采一次，拿到新快照再核对（#70）。"""
        r = self.rig(files=["labmon/labmon_worker.py"])
        orig = r.worker_start
        r.worker_start = lambda hid: (setattr(r, "timeouts", 1), orig(hid))[1]
        rc, out = r.run()
        self.assertEqual(rc, 0, out)
        self.assertNotIn("不是新的", "\n".join(out))

    def test_wait_for_new_state_is_bounded(self):
        """新 worker 一直不写状态：最多等 SETTLE_S 秒，之后照样核对、报不过。"""
        r = self.rig(files=["labmon/labmon_worker.py"])
        r.lag = 10 ** 6
        t0 = r.t
        rc, out = r.run()
        self.assertEqual(rc, 1, out)
        self.assertIn("✗ worker：a 不在", "\n".join(out))
        self.assertLess(r.t - t0, DP.SETTLE_S + 120)
        self.assertGreater(r.calls.count("POST /collect?fresh"), 3)

    def test_stale_worker_fails(self):
        """worker 不在（age 太大）：不过，写出停了多久。"""
        r = self.rig(hosts=[{"id": "a", "auto": True, "status": {"t": 1}, "worker_up": False, "age": 600}])
        rc, out = r.run()
        self.assertEqual(rc, 1, out)
        self.assertIn("a 不在（状态停在 10 分钟 前）", "\n".join(out))

    def test_ephemeral_hosts_do_not_block_deploy_or_tell(self):
        """#383：临时主机已释放或心跳超时仅提示、不阻断常驻部署与 deploy/tell；在线临时主机正常显示；常驻主机异常仍阻断。"""
        hosts = [
            {"id": "a", "auto": True, "status": {"t": 1}, "worker_up": True, "age": 5},
            {"id": "colab-ok", "ephemeral": True, "released": False, "auto": False, "status": {"t": 1}, "worker_up": True, "age": 12},
            {"id": "colab-rel", "ephemeral": True, "released": True, "auto": False, "status": {"t": 1}, "worker_up": False, "age": 600},
            {"id": "colab-down", "ephemeral": True, "released": False, "auto": False, "error": "临时主机已离线", "status": {"t": 1}, "worker_up": False, "age": 900},
        ]
        r = self.rig(files=["labmon/serve.py"], hosts=hosts)
        rc, out = r.run()
        self.assertEqual(rc, 0, out)
        self.assertEqual(len(r.tells), 1)
        text = "\n".join(out)
        self.assertNotIn("✗ worker：", text)
        self.assertIn("✓ worker：", text)
        self.assertIn("a 在写状态（5 秒前）", text)
        self.assertIn("colab-ok 在写状态（12 秒前）", text)
        self.assertIn("colab-rel 临时主机已释放", text)
        self.assertIn("colab-down 临时主机未在线（临时主机已离线，不阻断）", text)

        # 常驻主机异常时仍按原逻辑标 ✗、退出码 1、不发 deploy/tell
        bad_hosts = [
            {"id": "a", "auto": True, "status": {"t": 1}, "worker_up": False, "age": 600},
            {"id": "colab-down", "ephemeral": True, "released": False, "auto": False, "error": "临时主机已离线", "status": {"t": 1}, "worker_up": False, "age": 900},
        ]
        r_bad = self.rig(files=["labmon/serve.py"], hosts=bad_hosts)
        rc, out = r_bad.run()
        self.assertEqual(rc, 1, out)
        self.assertEqual(r_bad.tells, [])
        text_bad = "\n".join(out)
        self.assertIn("✗ worker：", text_bad)
        self.assertIn("a 不在（状态停在 10 分钟 前）", text_bad)
        self.assertIn("colab-down 临时主机未在线（临时主机已离线，不阻断）", text_bad)

    def test_worker_change_skips_ephemeral_hosts(self):
        """#383：改了 worker 代码时跳过临时主机（不调 worker_start、不写入 deploy_pending），不阻断部署与 deploy/tell。"""
        hosts = [
            {"id": "a", "auto": True, "status": {"t": 1}, "worker_up": True, "age": 5},
            {"id": "colab-ok", "ephemeral": True, "released": False, "auto": False, "status": {"t": 1}, "worker_up": True, "age": 10},
            {"id": "colab-down", "ephemeral": True, "released": False, "auto": False, "error": "临时主机已离线", "status": {"t": 1}, "worker_up": False, "age": 900},
        ]
        r = self.rig(files=["labmon/labmon_worker.py"], hosts=hosts)
        rc, out = r.run()
        self.assertEqual(rc, 0, out)
        self.assertEqual([c for c in r.calls if c.startswith("start")], ["start a"])
        self.assertFalse(r.pending.exists())
        self.assertEqual(len(r.tells), 1)

    def test_host_check_ephemeral_stale_heartbeat_only_hints(self):
        """#383：临时主机心跳超过 AGE_OK 时仅提示不失败；常驻主机同条件仍失败。"""
        good, text = DP.host_check({"generated": 1000, "hosts": [
            {"id": "colab-slow", "ephemeral": True, "released": False, "worker_up": True, "age": 120, "status": {"t": 880}},
        ]}, {})
        self.assertTrue(good, text)
        self.assertIn("colab-slow 临时主机未在线（状态停在 2 分钟 前，不阻断）", text)

        good_perm, text_perm = DP.host_check({"generated": 1000, "hosts": [
            {"id": "perm-slow", "worker_up": True, "age": 120, "status": {"t": 880}},
        ]}, {})
        self.assertFalse(good_perm, text_perm)
        self.assertIn("perm-slow 不在（状态停在 2 分钟 前）", text_perm)

    def test_waits_for_platform_op_then_pulls(self):
        """平台操作在做：等它做完再 pull。"""
        r = self.rig(files=["labmon/serve.py"], busy=[{"srv": "renew"}, {"srv": "renew"}])
        rc, out = r.run()
        self.assertEqual(rc, 0, out)
        self.assertIn("pull", r.calls)
        self.assertGreaterEqual(r.t, 1_000_000 + 2 * DP.POLL_S)

    def test_platform_op_never_ends_no_pull(self):
        """平台操作一直在做：等满就停，不 pull、不重启，退出码 2。"""
        r = self.rig(files=["labmon/serve.py"], busy=[{"srv": "renew"}] * 1000)
        rc, out = r.run(wait=1)
        self.assertEqual(rc, 2, out)
        self.assertNotIn("pull", r.calls)
        self.assertNotIn("kickstart", r.calls)
        self.assertIn("平台操作还在做（srv renew）", out[0])

    def test_preconditions(self):
        """worktree 里、不在 main、有没提交的改动：什么都不动，退出码 2。"""
        for attr, val, words in (("gitdir", (".git/worktrees/x", ".git"), "worktree"), ("branch", "deploy-75", "不在 main"),
                                 ("dirty", " M labmon/serve.py", "没提交的改动")):
            r = self.rig(files=["labmon/serve.py"])
            setattr(r, attr, val)
            rc, out = r.run()
            self.assertEqual(rc, 2, attr)
            self.assertIn(words, out[0])
            self.assertEqual([c for c in r.calls if c in ("pull", "kickstart")], [], attr)

    def test_service_not_up_after_restart(self):
        """重启后日志里没有新的「服务启动」、服务也答不上：记为不过，不采集。"""
        r = self.rig(files=["labmon/serve.py"], up=False)
        with mock.patch.object(Rig, "http", lambda self, m, p, timeout=30: (self.calls.append(f"{m} {p}"), (0, b""))[1]):
            rc, out = r.run()
        self.assertEqual(rc, 1, out)
        self.assertIn("没起来", "\n".join(out))
        self.assertNotIn("POST /collect?fresh", r.calls)

    def test_no_new_commits_only_checks(self):
        r = self.rig(files=[])
        rc, out = r.run()
        self.assertEqual(rc, 0, out)
        self.assertIn("main 没有新提交", out[0])
        self.assertNotIn("kickstart", r.calls)

    def test_summary_at_most_15_lines(self):
        """很多提交、几台主机、改了页面与流程图：结论仍不超过 15 行。"""
        hosts = [{"id": h, "auto": True, "status": {"t": 1}, "worker_up": True, "age": 5} for h in "abc"]
        r = self.rig(files=["labmon/labmon_worker.py", "labmon/overview.html", "labmon/common.js", "docs/workflow.html", "docs/intro.html"],
                     commits=[f"ddd{i:04d} 提交 {i}" for i in range(12)], hosts=hosts)
        rc, out = r.run()
        self.assertEqual(rc, 0, out)
        self.assertLessEqual(len(out), 15, "\n".join(out))
        text = "\n".join(out)
        self.assertIn("另 7 个", text)                 # 「问题报告」一行总在（#686），提交少列一个
        self.assertIn("问题报告：", text)
        self.assertIn("核对 HTML 文档 docs/workflow.html", text)
        self.assertIn("在内置浏览器里核对改动处（labmon/overview.html、labmon/common.js；", text)

    def test_summary_at_most_15_lines_when_much_fails(self):
        """核对大多没过（拉起失败、连不上、日志有 Traceback、快照不新、页面不过）：提交让出行数，结论仍不超过 15 行、至少列一个提交。"""
        hosts = [{"id": "a", "auto": True, "status": {"t": 1}, "worker_up": True, "age": 5},
                 {"id": "d", "auto": True, "error": "ssh: x", "status": {"t": 1}, "worker_up": False, "age": 900}]
        r = self.rig(files=["labmon/labmon_worker.py", "labmon/overview.html", "docs/workflow.html"], commits=[f"e{i} 提交" for i in range(20)], hosts=hosts)
        r.worker_start = lambda hid: (r.calls.append(f"start {hid}"), (1, "ssh: 失败\n"))[1]
        r.log.write_text(LogTest.TB)
        with mock.patch.object(DP, "page_check", lambda snap: (False, "1/9 处不过")):
            r.started = {}
            with real_env(), mock.patch.multiple(DP, git=r.git, http=r.http, kickstart=r.kickstart, worker_start=r.worker_start, busy=r.get_busy,
                                                 _now=lambda: r.t, _sleep=r.sleep, LOG=r.log, say=lambda m: None, token=lambda: r.tok, PENDING_FILE=r.pending):
                rc, out = DP.deploy(30)
        self.assertEqual(rc, 1, out)
        self.assertLessEqual(len(out), 15, "\n".join(out))
        self.assertIn("e0 提交", "\n".join(out))
        self.assertIn("个（git log --oneline", "\n".join(out))

    def test_waits_for_platform_op_before_restart(self):
        """pull 那几秒里有人发起了平台操作：重启前再问一次，等它做完再 kickstart（不然会被杀在半路）。"""
        r = self.rig(files=["labmon/serve.py"], busy=[{}, {"srv": "renew"}, {"srv": "renew"}])
        seen = []
        orig = r.kickstart
        r.kickstart = lambda: (seen.append(list(r.busy)), orig())
        rc, out = r.run()
        self.assertEqual(rc, 0, out)
        self.assertEqual(seen, [[]], "kickstart 时平台操作还没做完")
        self.assertLess(r.calls.index("pull"), r.calls.index("kickstart"))
        self.assertGreaterEqual(r.t, 1_000_000 + 2 * DP.POLL_S)

    def test_platform_op_before_restart_never_ends(self):
        """重启前平台操作一直在做：等满不重启、不采集，记为不过（已 pull，退出码 1），说清要手动做什么。"""
        r = self.rig(files=["labmon/serve.py"], busy=[{}] + [{"srv": "renew"}] * 1000)
        rc, out = r.run(wait=1)
        self.assertEqual(rc, 1, out)
        self.assertIn("pull", r.calls)
        self.assertNotIn("kickstart", r.calls)
        self.assertNotIn("POST /collect?fresh", r.calls)
        text = "\n".join(out)
        self.assertIn("没重启", text)
        self.assertIn("平台操作还在做（srv renew）", text)

    def test_refuses_test_env(self):
        """带着测试用的 LABMON_STATE（或 LABMON_HOSTS、LABMON_LAN）跑：平台操作会从临时目录判断，什么都不动，退出码 2。"""
        for k in ("LABMON_STATE", "LABMON_HOSTS", "LABMON_LAN"):
            r = self.rig(files=["labmon/serve.py"])
            buf = []
            # main 会读 ~/.config/labmon/deploy.toml 填 TARGET：笔记本上 11-11 起写着它，不打桩就成了远端模式、还漏给后面的用例（#197）
            with mock.patch.dict(os.environ, {k: "/tmp/x"}), mock.patch.dict(DP.TARGET), \
                    mock.patch.multiple(DP, git=r.git, http=r.http, kickstart=r.kickstart, busy=r.get_busy, _now=lambda: r.t,
                                        _sleep=r.sleep, LOG=r.log, say=lambda m: None, remote_conf=lambda: {}), \
                    mock.patch("builtins.print", lambda *a, **kw: buf.append(a[0])):
                rc = DP.main([])
            self.assertEqual(rc, 2, k)
            self.assertIn(k, buf[0])
            self.assertEqual(r.calls, [], k)

    def test_needs_deploy_token(self):
        """看板要登录（#160）：没有部署令牌、看板不认它时不 pull，退出码 2，说清怎么建；看板没起来（0）或还是旧服务（404）时照常部署。"""
        r = self.rig(files=["labmon/serve.py"])
        r.tok = None
        rc, out = r.run()
        self.assertEqual(rc, 2, out)
        self.assertIn("labmon user token <你的名字> --scope deploy", out[0])
        self.assertNotIn("pull", r.calls)
        for code in (401, 403):
            r = self.rig(files=["labmon/serve.py"])
            r.me = code
            rc, out = r.run()
            self.assertEqual(rc, 2, out)
            self.assertIn(f"看板不认部署令牌（{code}）", out[0])
            self.assertNotIn("pull", r.calls)
        r = self.rig(files=["labmon/serve.py"])
        r.me = 404
        self.assertEqual(r.run()[0], 1)                     # 旧服务（不认 /api/me）：照常 pull、重启；重启后等不到 /api/me 记为没起来
        self.assertIn("pull", r.calls)

    def test_token_file_and_env(self):
        """部署令牌：LABMON_TOKEN 优先，否则 ~/.config/labmon/deploy.token；http 带 Authorization: Bearer。"""
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "deploy.token"
            with mock.patch.object(DP, "TOKEN_FILE", f), mock.patch.dict(os.environ, {}, clear=False):
                os.environ.pop("LABMON_TOKEN", None)
                self.assertIsNone(DP.token())
                f.write_text("lm_from_file\n")
                self.assertEqual(DP.token(), "lm_from_file")
                os.environ["LABMON_TOKEN"] = "lm_from_env"
                self.assertEqual(DP.token(), "lm_from_env")

    def test_failed_worker_start_retried_next_run(self):
        """改了 worker、有一台拉起失败（旧 worker 还在写状态）：记下来，下次跑脚本（main 没有新提交）补拉起这台，成了才清掉（Codex 审查）。"""
        hosts = [{"id": "a", "auto": True, "status": {"t": 1}, "worker_up": True, "age": 5},
                 {"id": "b", "auto": True, "status": {"t": 1}, "worker_up": True, "age": 5}]
        r = self.rig(files=["labmon/labmon_worker.py"], hosts=hosts)
        orig = r.worker_start
        r.worker_start = lambda hid: (r.calls.append(f"start {hid}"), (3, "传输失败\n"))[1] if hid == "a" else orig(hid)
        rc, out = r.run()
        self.assertEqual(rc, 1, out)
        self.assertIn("下次跑部署脚本补上", "\n".join(out))
        r = self.rig(files=[], hosts=hosts)
        rc, out = r.run()
        self.assertEqual(rc, 0, out)
        self.assertEqual([c for c in r.calls if c.startswith("start")], ["start a"])
        self.assertIn("补拉起上次没成的 a", "\n".join(out))
        self.assertFalse(r.pending.exists())
        r = self.rig(files=[], hosts=hosts)
        r.run()
        self.assertFalse([c for c in r.calls if c.startswith("start")], "补上了就不再拉")

    def test_reports_advanced_on_retry_after_failed_run(self):
        """#686：上次改了 worker、拉起没过（不推进问题报告）；这次 main 没有新提交、只补拉起与核对，全部通过：照样推进，
        before 取这次拉代码前的时刻（晚于上次那批的拉取，那批里已修复的都在），结论里有「问题报告」一行。"""
        hosts = [{"id": "a", "auto": True, "status": {"t": 1}, "worker_up": True, "age": 5}]
        r = self.rig(files=["labmon/labmon_worker.py"], hosts=hosts)
        r.worker_start = lambda hid: (r.calls.append(f"start {hid}"), (3, "worker：未运行\n"))[1]
        rc, out = r.run()
        self.assertEqual((rc, r.reports), (1, []), out)
        self.assertFalse([l for l in out if l.startswith("问题报告")], out)
        r = self.rig(files=[], hosts=hosts)
        r.reports_resp = (200, json.dumps({"advanced": 1, "pending": 0, "stale": 0}).encode())
        t0 = r.t
        rc, out = r.run()
        self.assertEqual(rc, 0, out)
        self.assertIn("main 没有新提交（aaa1111），只核对", out)
        self.assertEqual(r.reports, [{"before": t0}])
        self.assertIn("问题报告：1 份推进为已部署并已告诉报告人；待处理 0 份", out)

    def test_collect_failed_worker_update_kept(self):
        """改了 worker、重启了但采集没完成（504）：一台也没拉起，记下全部要补；下次跑（main 没有新提交）补拉起（Codex 审查）。"""
        r = self.rig(files=["labmon/labmon_worker.py"])
        orig = r.http
        r.http = lambda m, p, timeout=30, body=None: (r.calls.append(f"{m} {p}"), (504, b"{}"))[1] if p == "/collect?fresh" else orig(m, p, timeout, body)
        rc, out = r.run()
        self.assertEqual(rc, 1, out)
        self.assertFalse([c for c in r.calls if c.startswith("start")])
        r = self.rig(files=[])
        rc, out = r.run()
        self.assertEqual(rc, 0, out)
        self.assertEqual([c for c in r.calls if c.startswith("start")], ["start a"])
        self.assertFalse(r.pending.exists())

    def test_skew_only_from_quick_replies(self):
        """时钟差只用很快回来的请求校准：立即采集、上传要等服务端做完，Date 头是做完时的，算进去会以为服务端快了（Codex 审查）。"""
        date = "Tue, 10 Nov 2026 15:00:00 GMT"
        srv = 1794322800.0
        with mock.patch.dict(DP.TARGET, {"url": "http://x/"}), mock.patch.object(DP, "SKEW", [0.0]):
            with mock.patch.object(DP, "_now", lambda: srv + 4.0):
                DP._skew(date, srv)                      # 采集用了 4 秒：不校准
            self.assertEqual(DP.SKEW[0], 0.0)
            with mock.patch.object(DP, "_now", lambda: srv + 0.2):
                DP._skew(date, srv)
            self.assertAlmostEqual(DP.SKEW[0], 0.4, places=3)        # 那一秒的中点 − 请求前后的中点

    def test_age_zero_is_fresh(self):
        """worker 状态刚写（age 恰好为 0）算在写，不算太旧。"""
        good, text = DP.host_check({"generated": 100, "hosts": [{"id": "a", "worker_up": True, "age": 0, "status": {"t": 100}}]}, {})
        self.assertTrue(good, text)
        self.assertIn("a 在写状态（0 秒前）", text)

    def test_head_fits_room(self):
        """剩下的行数很少时，带上去的提交一段也不超过它（“另 N 个”那行算在里面），至少一行。"""
        commits = [f"c{i} 提交" for i in range(20)]
        for room in range(-2, 8):
            lines = DP.head("aaa", "bbb", commits, room)
            self.assertLessEqual(len(lines), max(room, 1), (room, lines))
            self.assertIn("20 个提交", lines[0])
        text = "\n".join(DP.head("aaa", "bbb", commits, 2))
        self.assertIn("c0 提交", text)
        self.assertIn("另 19 个", text)


class HttpTest(unittest.TestCase):
    def test_collect_retries_incomplete_response_once(self):
        """响应体不足 Content-Length 时重试一次，第二次也断了就交给部署核对。"""
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        for replies, expected in (([b"{", b"{}"], {}), ([b"{", b"{"], None)):
            with self.subTest(replies=replies):
                seen = []

                class Handler(BaseHTTPRequestHandler):
                    def do_POST(self):
                        self.rfile.read(int(self.headers["Content-Length"]))
                        body = replies[len(seen)]
                        seen.append(self.path)
                        self.send_response(200)
                        self.send_header("Content-Length", "2")
                        self.end_headers()
                        self.wfile.write(body)

                    def log_message(self, *_args):
                        pass

                with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as srv:
                    worker = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
                    worker.start()
                    try:
                        target = {"url": f"http://127.0.0.1:{srv.server_port}", "ca": None}
                        with mock.patch.dict(DP.TARGET, target), mock.patch.object(DP, "token", return_value=None):
                            self.assertEqual(DP.collect(), expected)
                    finally:
                        srv.shutdown()
                        worker.join()
                self.assertEqual(seen, ["/collect?fresh"] * 2)

    def test_collect_504_polls_overview_until_fresh(self):
        """#524：POST /collect?fresh 返回 504 时，轮询 GET /overview.json 直到 generated > req_t0 即返回新快照。"""
        now = [1000.0]
        sleeps: list[float] = []
        polls = [0]
        fresh_snap = {"generated": 1007.0, "hosts": [{"id": "a"}], "projects": []}

        def fake_http(method, path, timeout=30, body=None):
            if method == "POST" and path == "/collect?fresh":
                return 504, b'{"error": "\xe9\x87\x87\xe9\x9b\x86\xe8\xb6\x85\xe6\x97\xb6"}'
            if method == "GET" and path == "/overview.json":
                polls[0] += 1
                if polls[0] < 3:
                    return 200, json.dumps({"generated": 999.0, "hosts": []}).encode()
                return 200, json.dumps(fresh_snap).encode()
            raise AssertionError(f"unexpected {method} {path}")

        def fake_sleep(s):
            sleeps.append(s)
            now[0] += s

        with mock.patch.object(DP, "_now", side_effect=lambda: now[0]), \
                mock.patch.object(DP, "_sleep", side_effect=fake_sleep), \
                mock.patch.object(DP, "http", side_effect=fake_http), \
                mock.patch.object(DP, "say"):
            got = DP.collect()
        self.assertEqual(got, fresh_snap)
        self.assertEqual(polls[0], 3)
        self.assertEqual(sleeps, [DP.COLLECT_POLL_S, DP.COLLECT_POLL_S])

    def test_collect_504_poll_times_out_after_max_s(self):
        """#524：POST /collect?fresh 返回 504 后若 /overview.json 一直不前进，最多轮询 COLLECT_POLL_MAX_S 秒后返回 None。"""
        now = [2000.0]

        def fake_http(method, path, timeout=30, body=None):
            if method == "POST" and path == "/collect?fresh":
                return 504, b"{}"
            if method == "GET" and path == "/overview.json":
                return 200, json.dumps({"generated": 1995.0, "hosts": []}).encode()
            raise AssertionError(f"unexpected {method} {path}")

        with mock.patch.object(DP, "_now", side_effect=lambda: now[0]), \
                mock.patch.object(DP, "_sleep", side_effect=lambda s: now.__setitem__(0, now[0] + s)), \
                mock.patch.object(DP, "http", side_effect=fake_http), \
                mock.patch.object(DP, "say"):
            got = DP.collect()
        self.assertIsNone(got)
        self.assertGreaterEqual(now[0] - 2000.0, DP.COLLECT_POLL_MAX_S)
        self.assertLessEqual(now[0] - 2000.0, DP.COLLECT_POLL_MAX_S + DP.COLLECT_POLL_S)

    def test_post_passes_serve_gate(self):
        """deploy.http 的 POST 过得了看板的防跨站检查（#158：只认 application/json 的 POST）：起一个没有项目的看板服务（端口 0），不碰 8765。"""
        import threading
        from labmon.serve import COLLECT_FRESH_LAN_TIMEOUT, Server
        with tempfile.TemporaryDirectory() as td, mock.patch.dict(os.environ, {"LABMON_STATE": td}):
            from fixtures import make_token
            os.environ["LABMON_TOKEN"] = make_token(scopes=("deploy",))      # 部署令牌（#160）：deploy.http 带上它
            srv = Server(("127.0.0.1", 0), [])
            threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
            try:
                with mock.patch.object(DP.config, "PORT", srv.server_address[1]), \
                        mock.patch.object(srv.overview, "collect_now", return_value=None) as go:
                    self.assertEqual(DP.http("POST", "/collect?fresh", timeout=10)[0], 504)      # 进了路由（桩回“采集超时”），没被 415 挡掉
                    go.assert_called_once_with(timeout=COLLECT_FRESH_LAN_TIMEOUT, fresh=True)
                    self.assertEqual(DP.http("GET", "/fleet/op.json", timeout=10)[0], 200)
            finally:
                srv.shutdown()
                srv.server_close()


def sh_git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@x", "-c", "init.defaultBranch=main", *args],
                       capture_output=True, text=True, check=True)
    return r.stdout.strip()


def commit(repo: Path, path: str, text: str, msg: str) -> str:
    f = repo / path
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(text)
    sh_git(repo, "add", path)
    sh_git(repo, "commit", "-q", "-m", msg)
    return sh_git(repo, "rev-parse", "HEAD")


class RemoteTest(unittest.TestCase):
    """远端模式（#164）：本地主 checkout 打 bundle、经 POST /api/admin/deploy 传给看板服务，服务端快进它那份 checkout、要重启的交给 restart_later。
    看板服务真起（端口 0，内网入口；公网入口另起 Listener），服务端 checkout、本地主 checkout、GitHub 都是临时 git 仓库。"""

    def setUp(self):
        from labmon import deploy as LD
        from labmon import serve as SV
        from fixtures import make_token
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.up, self.cli, self.srv = d / "up.git", d / "cli", d / "srv"
        sh_git(d, "init", "-q", "--bare", str(self.up))
        sh_git(d, "clone", "-q", str(self.up), str(self.cli))
        sh_git(self.cli, "checkout", "-q", "-b", "main")
        self.c1 = commit(self.cli, "labmon/serve.py", "v1\n", "c1")
        sh_git(self.cli, "push", "-q", "origin", "main")
        sh_git(d, "clone", "-q", "-b", "main", str(self.up), str(self.srv))      # 常驻机上的那份（第一次从 bundle 克隆，这里直接克隆）
        self.LD, self.restarts = LD, []
        log = d / "labmon.log"
        log.write_text("[labmon] 服务启动：x\n")

        def restart_later(delay=2):            # 服务管理重启：新进程启动时 mark_start
            self.restarts.append(delay)
            LD.RUNNING.update(commit=LD.head(), started=LD.RUNNING["started"] + 1)

        def collect_now(timeout=None, fresh=False):
            from labmon.state import save_json, state_dir
            save_json(state_dir() / "snapshot.json", {"generated": time.time(), "hosts": [], "projects": []})
            return True
        self.ps = [mock.patch.dict(os.environ, {"LABMON_STATE": str(d / "state")}), mock.patch.dict(LD.RUNNING), mock.patch.dict(LD.RESTART),
                   mock.patch.object(LD, "ROOT", self.srv), mock.patch.object(LD.S, "LOG", log),
                   mock.patch.object(LD.S, "restart_later", restart_later),
                   mock.patch.object(DP, "ROOT", self.cli), mock.patch.object(DP, "TEST_ENV", ()), mock.patch.dict(DP.TARGET),
                   mock.patch.object(DP, "say", lambda m: None), mock.patch.object(DP, "page_check", lambda snap: (True, "页面过了")),
                   mock.patch.object(DP, "SKEW", [0.0]), mock.patch.object(DP, "PENDING_FILE", d / "deploy_pending.json")]
        for p in self.ps:
            p.start()
        LD.mark_start()
        collect_now()                          # 已有一份快照（/overview.json 有得读）
        self.tok = make_token(scopes=("deploy",))
        os.environ["LABMON_TOKEN"] = self.tok
        self.server = SV.Server(("127.0.0.1", 0), [])
        self.pub = SV.Listener(("127.0.0.1", 0), self.server)
        self.ps.append(mock.patch.object(self.server.overview, "collect_now", collect_now))
        self.ps[-1].start()
        for s in (self.server, self.pub):
            threading.Thread(target=s.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        DP.TARGET.update(url=f"http://127.0.0.1:{self.server.server_address[1]}/", ca=None)

    def run_deploy(self):
        try:
            return DP.deploy(1)
        except DP.Stop as e:
            return 2, [f"没部署：{e}"]

    def tearDown(self):
        for s in (self.server, self.pub):
            s.shutdown()
            s.server_close()
        for p in reversed(self.ps):
            p.stop()
        self.tmp.cleanup()

    def test_bundle_fast_forwards_and_restarts(self):
        """两个提交（代码与文档）推到 GitHub 后部署：服务端 checkout 快进到同一个提交、重启一次，/api/me 报出新提交，核对全过。"""
        commit(self.cli, "labmon/serve.py", "v2\n", "c2 改代码")
        c3 = commit(self.cli, "docs/a.md", "x\n", "c3 改文档")
        sh_git(self.cli, "push", "-q", "origin", "main")
        rc, out = self.run_deploy()
        self.assertEqual(rc, 0, out)
        self.assertEqual(sh_git(self.srv, "rev-parse", "HEAD"), c3)
        self.assertEqual(self.restarts, [2])
        text = "\n".join(out)
        self.assertIn(f"部署 {self.c1[:7]} → {c3[:7]}（2 个提交", text)
        self.assertIn("重启看板：是", text)
        self.assertEqual(self.LD.RUNNING["commit"], c3)

    def test_checkout_ahead_of_running_restarts(self):
        """上次快进了、重启没成（restart_later 失败、等平台操作等满）：checkout 已是新的、在跑的还是旧的，再部署要补上重启，不能报“没有新提交”（Codex 审查）。"""
        c2 = commit(self.cli, "labmon/serve.py", "v2\n", "c2 改代码")
        sh_git(self.cli, "push", "-q", "origin", "main")
        sh_git(self.srv, "pull", "-q", "--ff-only")                 # checkout 快进了，服务没重启：RUNNING 还是 c1
        self.assertEqual(self.LD.RUNNING["commit"], self.c1)
        rc, out = self.run_deploy()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.restarts, [2])
        self.assertEqual(self.LD.RUNNING["commit"], c2)
        text = "\n".join(out)
        self.assertIn(f"部署 {self.c1[:7]} → {c2[:7]}（1 个提交", text)
        self.assertIn("重启看板：是", text)

    def test_docs_only_no_restart_and_up_to_date(self):
        """只改文档：快进、不重启；再部署一次：服务端已是这个提交，只核对。"""
        c2 = commit(self.cli, "docs/a.md", "x\n", "c2 改文档")
        sh_git(self.cli, "push", "-q", "origin", "main")
        rc, out = self.run_deploy()
        self.assertEqual(rc, 0, out)
        self.assertEqual(sh_git(self.srv, "rev-parse", "HEAD"), c2)
        self.assertEqual(self.restarts, [])
        self.assertIn("重启看板：否", "\n".join(out))
        rc, out = self.run_deploy()
        self.assertEqual(rc, 0, out)
        self.assertIn("main 没有新提交", out[0])

    def test_not_fast_forward_refused(self):
        """服务端的 main 有别处来的提交：bundle 不是快进，服务端 409、checkout 不动，脚本没动手（退出码 2）。"""
        stray = commit(self.srv, "labmon/x.py", "y\n", "常驻机上直接改的")
        commit(self.cli, "labmon/serve.py", "v2\n", "c2")
        sh_git(self.cli, "push", "-q", "origin", "main")
        rc, out = self.run_deploy()
        self.assertEqual(rc, 2, out)
        self.assertIn("不是快进", out[0])
        self.assertEqual(sh_git(self.srv, "rev-parse", "HEAD"), stray)
        self.assertEqual(self.restarts, [])

    def test_local_main_not_pushed_refused(self):
        """本地 main 有没推的提交：只部署推到 GitHub 的 main，不上传。"""
        commit(self.cli, "labmon/serve.py", "v2\n", "c2 没推")
        rc, out = self.run_deploy()
        self.assertEqual(rc, 2, out)
        self.assertIn("不一致", out[0])
        self.assertEqual(sh_git(self.srv, "rev-parse", "HEAD"), self.c1)

    def test_dirty_server_checkout_refused(self):
        (self.srv / "labmon" / "serve.py").write_text("改了没提交\n")
        commit(self.cli, "labmon/serve.py", "v2\n", "c2")
        sh_git(self.cli, "push", "-q", "origin", "main")
        rc, out = self.run_deploy()
        self.assertEqual(rc, 2, out)
        self.assertIn("没提交的改动", out[0])

    def post(self, port, path, tok, body):
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method="POST", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json", "Authorization": f"Bearer {tok}"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read() or b"{}")

    def get(self, port, path, tok=None):
        hdrs = {"Authorization": f"Bearer {tok}"} if tok else {}
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method="GET", headers=hdrs)
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, dict(r.headers.items()), json.loads(r.read())
        except urllib.error.HTTPError as e:
            return e.code, dict(e.headers.items()), json.loads(e.read() or b"{}")

    def test_route_guards(self):
        """部署只在内网入口（公网入口 404）、只认管理员的 deploy 令牌；坏请求体 409。"""
        from fixtures import make_token
        lan, pub = self.server.server_address[1], self.pub.server_address[1]
        b = {"bundle": base64_of(b"x")}
        self.assertEqual(self.post(pub, "/api/admin/deploy", self.tok, b)[0], 404)
        self.assertEqual(self.post(lan, "/api/admin/deploy", make_token("ann", "user", scopes=("read",)), b)[0], 403)
        self.assertEqual(self.post(lan, "/api/admin/deploy", make_token("bob", scopes=("read",)), b)[0], 403)
        code, d = self.post(lan, "/api/admin/deploy", self.tok, {"bundle": "不是 base64"})
        self.assertEqual(code, 409)
        self.assertIn("base64", d["error"])
        code, d = self.post(lan, "/api/admin/deploy", self.tok, b)
        self.assertEqual(code, 409)                 # 是 base64、不是 bundle：git bundle verify 不过
        self.assertEqual(sh_git(self.srv, "rev-parse", "HEAD"), self.c1)

    def test_get_deploy_diag_and_guards(self):
        """#536：GET /api/admin/deploy 仅内网管理员 deploy 作用域可用；默认不含 diag 且零额外开销；?diag=1 附加只读自诊。"""
        from fixtures import make_token
        lan, pub = self.server.server_address[1], self.pub.server_address[1]

        # 公网入口一律 404，未登录 401，普通用户与缺 deploy 作用域管理员 403
        self.assertEqual(self.get(pub, "/api/admin/deploy", self.tok)[0], 404)
        self.assertEqual(self.get(pub, "/api/admin/deploy?diag=1", self.tok)[0], 404)
        self.assertEqual(self.get(lan, "/api/admin/deploy?diag=1")[0], 401)
        self.assertEqual(self.get(lan, "/api/admin/deploy?diag=1", make_token("ann", "user", scopes=("read",)))[0], 403)
        self.assertEqual(self.get(lan, "/api/admin/deploy?diag=1", make_token("bob", scopes=("read",)))[0], 403)

        # 默认无参数及 diag=0：不调 deploy.diag()，返回不含 diag
        with mock.patch.object(self.LD, "diag", side_effect=AssertionError("默认不应调用 diag")):
            code, hdrs, body = self.get(lan, "/api/admin/deploy", self.tok)
            self.assertEqual(code, 200)
            self.assertEqual(hdrs.get("Cache-Control"), "no-store")
            self.assertNotIn("diag", body)
            self.assertEqual(body["commit"], self.c1)
            code0, _, body0 = self.get(lan, "/api/admin/deploy?diag=0", self.tok)
            self.assertEqual(code0, 200)
            self.assertNotIn("diag", body0)

        # 带 ?diag=1：原状态字段不变，附加完整只读 diag 结构
        code, hdrs, body = self.get(lan, "/api/admin/deploy?diag=1", self.tok)
        self.assertEqual(code, 200)
        self.assertEqual(hdrs.get("Cache-Control"), "no-store")
        self.assertEqual(body["commit"], self.c1)
        diag = body["diag"]
        self.assertIn("rss_mb", diag)
        self.assertTrue(diag["rss_mb"] is None or isinstance(diag["rss_mb"], float))
        self.assertIsInstance(diag["gc_counts"], list)
        self.assertEqual(len(diag["gc_counts"]), 3)
        self.assertIsInstance(diag["threads"], list)
        self.assertGreaterEqual(len(diag["threads"]), 1)
        for th in diag["threads"]:
            self.assertTrue({"name", "tid", "ident", "daemon", "cpu_s", "stack"} <= set(th))
            self.assertLessEqual(len(th["stack"]), self.LD.DIAG_STACK_DEPTH)
            for fr in th["stack"]:
                self.assertNotIn(os.sep, fr)
        caches = diag["caches"]
        self.assertTrue({"rows", "snap", "sqlite", "disk_view", "serve"} <= set(caches))
        self.assertTrue({"overview", "proj_snap", "html", "records", "events", "host_series", "overview_occ", "disk_detail", "total_bytes"} <= set(caches["serve"]))
        self.assertIsInstance(diag["top_files"], list)
        # snapshot.json 在 state_root 下，应被 top_files 扫描到相对路径
        self.assertTrue(any(it["path"] == "overview/snapshot.json" for it in diag["top_files"]))

    def test_deploy_tell_route_and_wait_delivery(self):
        """#275：POST /api/deploy/tell 鉴权（公网 404、非 deploy 令牌 403、备用看板 409）、仅发未归档活跃项目、--tell 过滤及 labmon wait 接收。"""
        from fixtures import make_token, register
        from labmon import lease as LS, projects as PJ, records as RC, waits as WT

        lan, pub = self.server.server_address[1], self.pub.server_address[1]
        payload = {
            "commit": "abcdef1234567",
            "commits": [f"c{i} 提交标题 {i}" for i in range(1, 7)],
            "files": ["labmon/serve.py", "labmon/worker/sched.py", "labmon/__main__.py", "skills/lab-experiments/SKILL.md"],
            "restart": True,
            "worker": True,
        }
        # 权限校验：公网 404，普通用户/非 deploy 令牌 403，非法参数 400
        self.assertEqual(self.post(pub, "/api/deploy/tell", self.tok, payload)[0], 404)
        self.assertEqual(self.post(lan, "/api/deploy/tell", make_token("ann", "user", scopes=("project",)), payload)[0], 403)
        self.assertEqual(self.post(lan, "/api/deploy/tell", make_token("bob", scopes=("read",)), payload)[0], 403)
        self.assertEqual(self.post(lan, "/api/deploy/tell", make_token("bob", scopes=("project",)), payload)[0], 403)
        self.assertEqual(self.post(lan, "/api/deploy/tell", self.tok, {"commit": ""})[0], 400)
        self.assertEqual(self.post(lan, "/api/deploy/tell", self.tok, {"commit": "abc1234", "worker": "yes"})[0], 400)

        # 备用看板拒绝（409 standby）
        with mock.patch.object(LS, "primary", return_value=False):
            code, d = self.post(lan, "/api/deploy/tell", self.tok, payload)
        self.assertEqual(code, 409)
        self.assertTrue(d.get("standby"))

        # 登记两个活跃项目和一个已归档项目
        tmp_dir = Path(self.tmp.name)
        for pid in ("p-active-1", "p-active-2", "p-archived"):
            cfg = tmp_dir / f"{pid}.toml"
            cfg.write_text(f'id = "{pid}"\ntitle = "项目 {pid}"\n')
            register(cfg)
        PJ._save({"p-archived": {"id": "p-archived", "title": "项目 p-archived", "t": time.time(), "by": "测试"}})

        # 1. 不指定 projects → 通知全部未归档活跃项目，跳过已归档项目
        code, d = self.post(lan, "/api/deploy/tell", self.tok, payload)
        self.assertEqual(code, 200, d)
        self.assertEqual(set(d["notified"]), {"p-active-1", "p-active-2"})
        self.assertEqual(d["skipped"], [])
        self.assertIn("abcdef1", d["text"])
        self.assertIn("已重启看板", d["text"])
        self.assertIn("已更新 worker", d["text"])
        self.assertIn("已更新 skill", d["text"])
        self.assertIn("；skill 已更新（改了 SKILL.md），请重读对应文件", d["text"])
        self.assertIn("labmon update", d["text"])
        self.assertIn("c5 提交标题 5", d["text"])
        self.assertNotIn("c6 提交标题 6", d["text"])
        self.assertIn("等共 6 条", d["text"])

        # 验证 records.told() 与 waits.wait_check() 天然接收且只报一次
        wakes = RC.told()
        self.assertEqual({w["projects"][0] for w in wakes}, {"p-active-1", "p-active-2"})
        ov = tmp_dir / "ov.json"
        ov.write_text(json.dumps({"generated": time.time(), "wake": wakes}))
        cfg1 = PJ.load_cfg("p-active-1")
        out1 = PJ.out_dir("p-active-1")
        out1.mkdir(parents=True, exist_ok=True)
        (out1 / "snapshot.json").write_text(json.dumps({"generated": time.time(), "alerts": [], "hosts": []}))
        sf1 = WT.state_file(out1)
        got1 = WT.wait_check(cfg1, out1, sf1, overview=ov)
        deploy_keys = [k for k in got1 if k.startswith("page:deploy:p-active-1:")]
        self.assertEqual(len(deploy_keys), 1, got1)
        self.assertIn("部署 ", got1[deploy_keys[0]])
        self.assertIn("abcdef1", got1[deploy_keys[0]])
        self.assertIn("skill 已更新（改了 SKILL.md），请重读对应文件", got1[deploy_keys[0]])
        # 第二轮不重报
        self.assertEqual(WT.wait_check(cfg1, out1, sf1, overview=ov), {})

        # 2. 指定 projects 定向过滤：只发指定活跃项目，已归档/不存在的进 skipped
        code, d = self.post(lan, "/api/deploy/tell", self.tok, {
            "commit": "fedcba9",
            "commits": ["fedcba9 fix: 定向通知"],
            "files": ["labmon/serve.py"],
            "projects": ["p-active-2", "p-archived", "no-such"],
        })
        self.assertEqual(code, 200, d)
        self.assertEqual(d["notified"], ["p-active-2"])
        self.assertEqual(d["skipped"], ["p-archived", "no-such"])
        self.assertEqual(d["text"], "看板已部署到 fedcba9（已重启看板）：fedcba9 fix: 定向通知")
        self.assertNotIn("请重读对应文件", d["text"])

    def test_worker_start_route(self):
        """部署后拉起 worker 经 POST /api/worker/start（服务端 workerctl.run_out）。"""
        from labmon import serve as SV
        with mock.patch.object(SV.W, "run_out", return_value=(0, "已拉起\n")) as ro:
            self.assertEqual(DP.worker_start("a"), (0, "已拉起\n"))
        ro.assert_called_once_with("start", "a", [], None, project=None, stop=None)
        self.assertEqual(self.post(self.pub.server_address[1], "/api/worker/start", self.tok, {"host": "a"})[0], 404)

    def test_busy_waits_then_restart(self):
        """服务端收部署时平台操作在做：拒绝（409）；收下后才开始的平台操作，重启等它做完（_restart 经 _claim 问）。"""
        with mock.patch.object(self.LD, "busy", return_value={"srv": "renew"}):
            with self.assertRaises(self.LD.Refused):
                self.LD.apply(base64_of(b"x"))
        seq = [{"srv": "renew"}, {"srv": "renew"}, {}]
        slept = []
        with mock.patch.object(self.LD, "_claim", lambda: seq.pop(0)):
            self.LD._restart(sleep=slept.append, now=lambda: 0)
        self.assertEqual(self.restarts, [2])
        self.assertEqual(len(slept), 2)
        self.restarts.clear()
        with mock.patch.object(self.LD, "_claim", return_value={"srv": "renew"}):
            t = [0]
            self.LD._restart(sleep=lambda s: t.__setitem__(0, t[0] + s), now=lambda: t[0])
        self.assertEqual(self.restarts, [], "等满了还在做：不重启")

    def test_no_platform_op_after_restart_scheduled(self):
        """安排了重启（restart_later 延迟几秒才重启）之后，平台操作不再开始：不然会被重启杀在半路（Codex 审查）。
        判定与 fleetops.start 开新操作在 op.json 的同一把锁里；restart_later 失败就放开。"""
        from labmon import fleetops as FO
        ran = []
        with mock.patch.multiple(FO, _check_start=lambda *a: None, _restore=lambda: None, steps_of=lambda *a: ["开保活"],
                                 run_ka=lambda *a, **kw: ran.append(1), _op_event=lambda *a: None), \
                mock.patch.object(FO.FB, "slots", lambda cfg: []), mock.patch.dict(self.LD.RESTART):
            self.LD._restart(sleep=lambda s: None)
            self.assertEqual(self.restarts, [2])
            with self.assertRaises(FO.P.PlatformError) as c:
                FO.start("ka", {"servers": []}, ids=["s1"])
            self.assertIn("马上要重启", str(c.exception))
            self.assertFalse(FO.op().get("active"))
            with mock.patch.object(self.LD.S, "restart_later", side_effect=OSError("no bus")):
                self.LD._restart(sleep=lambda s: None)
            self.assertFalse(self.LD.restarting())
            FO.start("ka", {"servers": []}, ids=["s1"])          # 重启没安排成：平台操作照常
            for th in [t for t in threading.enumerate() if t.name == "fleet-ka"]:
                th.join(5)
        self.assertEqual(ran, [1])

    def test_client_clock_ahead(self):
        """笔记本时钟比常驻机快一小时：快照与 worker 状态的先后按服务端的时钟（回话的 Date 头）比，不误报“快照早于采集”（Codex 审查）。"""
        commit(self.cli, "labmon/serve.py", "v2\n", "c2 改代码")
        sh_git(self.cli, "push", "-q", "origin", "main")
        with mock.patch.object(DP, "_now", lambda: time.time() + 3600):
            rc, out = self.run_deploy()
        self.assertEqual(rc, 0, out)
        self.assertLess(DP.SKEW[0], -3500)

    def test_remote_conf(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "deploy.toml"
            self.assertEqual(DP.remote_conf(f), {})
            f.write_text('url = "https://dashboard-host:8443/"\nca = "~/.config/labmon/ca.pem"\n')
            self.assertEqual(DP.remote_conf(f), {"url": "https://dashboard-host:8443/", "ca": "~/.config/labmon/ca.pem"})


def base64_of(b: bytes) -> str:
    return base64.b64encode(b).decode()


class LogTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.log = Path(self.tmp.name) / "labmon.log"
        self.p = mock.patch.object(DP.service, "LOG", self.log)     # labmon.deploy.log_text 缺省读 service.LOG
        self.p.start()

    def tearDown(self):
        self.p.stop()
        self.tmp.cleanup()

    TB = ("[labmon] 11-09 10:00:01 全局页：采集出错\nTraceback (most recent call last):\n  File \"x.py\", line 1, in f\n    g()\n"
          "KeyError: 'hosts'\n")

    def test_only_after_last_start(self):
        """没重启：只看最后一次「服务启动」之后的；之前的 Traceback 不算。"""
        self.log.write_text(self.TB + "[labmon] 11-09 10:05:00 服务启动：x\n[labmon] 11-09 10:05:10 全局页：好\n")
        self.assertEqual(DP.D.tracebacks(DP.D.log_text(None)), [])
        with self.log.open("a") as f:
            f.write(self.TB)
        self.assertEqual(DP.D.tracebacks(DP.D.log_text(None)), ["KeyError: 'hosts'"])

    def test_since_offset_and_rotation(self):
        """重启：看重启前记下的长度之后的；文件变短（轮转过）时连 .1 一起看。"""
        self.log.write_text("旧的一行\n" + self.TB)
        off = self.log.stat().st_size
        with self.log.open("a") as f:
            f.write("[labmon] 服务启动：x\n")
        self.assertEqual(DP.D.tracebacks(DP.D.log_text(off)), [])
        shutil.copyfile(self.log, self.log.with_name("labmon.log.1"))
        self.log.write_text(self.TB.replace("KeyError: 'hosts'", "ValueError: x"))     # 轮转后从头写，比记下的长度短
        self.assertEqual(DP.D.tracebacks(DP.D.log_text(off)), ["ValueError: x"])

    def test_chained_exception_line(self):
        text = ("Traceback (most recent call last):\n  File \"a\"\nOSError: a\n\nDuring handling of the above exception, another exception occurred:\n\n"
                "Traceback (most recent call last):\n  File \"b\"\nRuntimeError: b\n")
        self.assertEqual(DP.D.tracebacks(text), ["OSError: a", "RuntimeError: b"])


@unittest.skipUnless(shutil.which("node"), "没有 node，页面冒烟检查跳过")
class SmokeTest(unittest.TestCase):
    """tests/pages/smoke.js：对 preview.build 渲染出的目录（布局同看板服务）全过；漏了 NaN、页面脚本出错都抓得到。"""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.site = Path(cls.tmp.name) / "site"
        env = {"LABMON_STATE": str(Path(cls.tmp.name) / "state"), "LABMON_HOSTS": str(ROOT / "tests" / "_no_user_hosts.toml")}
        sys.path[:0] = [p for p in (str(ROOT), str(ROOT / "tests")) if p not in sys.path]
        with mock.patch.dict(os.environ, env):
            from pages import preview
            cls.ids = preview.build(cls.site, "normal")

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_clean_site_passes(self):
        res = DP.smoke(self.site)
        self.assertTrue(res and all(x["ok"] for x in res), [x for x in res or [] if not x["ok"]])
        ws = {x["w"] for x in res}
        self.assertIn("工作台 #/", ws)
        self.assertIn("工作台 #/hosts", ws)
        self.assertIn("工作台 #/hosts/scm", ws)
        self.assertIn("工作台 #/disk", ws)
        for i in self.ids:
            self.assertIn("项目页 " + i, ws)

    def test_leak_and_error_caught(self):
        bad = Path(self.tmp.name) / "bad"
        shutil.copytree(self.site, bad)
        ov = json.loads((bad / "overview.json").read_text())
        ov["hosts"][0]["label"] = "NaN"                       # 页面上漏出的 NaN
        (bad / "overview.json").write_text(json.dumps(ov))
        (bad / "p" / self.ids[0] / "index.html").write_text("<script>let D = null;\nthrow new Error('页面脚本出错')</script>")
        res = DP.smoke(bad)
        fails = {x["w"] for x in res if not x["ok"]}
        self.assertIn("工作台 #/", fails)
        self.assertIn("项目页 " + self.ids[0], fails)

    def test_external_assets_site_and_page_check(self):
        """#460：smoke.js 与 deploy.page_check 兼容 HTTP 外链静态资源模式（assets/<name>）。"""
        from labmon import collect as C
        ov = json.loads((self.site / "overview.json").read_text())
        rec = (self.site / "records.json").read_bytes()
        assets = C.static_assets()
        pages = {
            "/": C.render_page("overview.html", ov, asset_prefix="assets/").encode(),
            "/overview.json": json.dumps(ov, ensure_ascii=False).encode(),
            "/records.json?cats": rec,
        }
        for pid in self.ids:
            ps = json.loads((self.site / "p" / pid / "snapshot.json").read_text())
            pages[f"/p/{pid}/"] = C.render_page("page.html", ps, title=ps.get("title"), asset_prefix="../../assets/").encode()
            pages[f"/p/{pid}/snapshot.json"] = (self.site / "p" / pid / "snapshot.json").read_bytes()
            pages[f"/p/{pid}/events.json"] = (self.site / "p" / pid / "events.json").read_bytes()
        for name, (raw, _, _) in assets.items():
            pages[f"/assets/{name}"] = raw
        seen = []

        def fake_http(method, path, **kw):
            seen.append(path)
            return (200, pages[path]) if path in pages else (404, b"")

        with mock.patch.object(DP, "http", side_effect=fake_http):
            ok, msg = DP.page_check(ov)
        self.assertTrue(ok, msg)
        self.assertTrue(any(p.startswith("/assets/common.") for p in seen), seen)
        self.assertTrue(any(p.startswith("/assets/overview.") for p in seen), seen)
        self.assertTrue(any(p.startswith("/assets/page.") for p in seen), seen)


class AutoCleanBranchesTest(unittest.TestCase):
    """自动清理已合并/已失效分支与过期 worktree 纯函数及清理流程测试（Issue #246）。"""

    def test_parse_worktree_branches(self):
        sample = """worktree /Users/alice/Projects/labmon
HEAD ce51f631075caa10d8f08b74c63bafff6e5b2de7
branch refs/heads/main

worktree /Users/alice/Projects/labmon/.claude/worktrees/agent-1
HEAD a2a11faa8817bb589fc01c5c160b536a4f2dddfe
branch refs/heads/feature/active-worktree

worktree /Users/alice/Projects/labmon/.claude/worktrees/detached
HEAD deadbeef
detached
"""
        branches = DP.parse_worktree_branches(sample)
        self.assertEqual(branches, {"main", "feature/active-worktree"})

    def test_parse_merged_branches(self):
        sample = """* chore/current
+ feat/in-wt
  fix/merged-1
  feature/merged-2
"""
        branches = DP.parse_merged_branches(sample)
        self.assertEqual(branches, {"chore/current", "feat/in-wt", "fix/merged-1", "feature/merged-2"})

    def test_parse_gone_branches(self):
        sample = """main|[ahead 1]
feat/active|[gone]
fix/gone-branch|[gone]
feature/ahead-gone|[gone, ahead 1]
feat/alive|[behind 2]
feature/with-gone-in-title-normal-upstream|[ahead 1]
feature/untracked|
"""
        branches = DP.parse_gone_branches(sample)
        self.assertEqual(branches, {"feat/active", "fix/gone-branch", "feature/ahead-gone"})
        self.assertNotIn("feature/with-gone-in-title-normal-upstream", branches)
        self.assertNotIn("feature/untracked", branches)

    def test_filter_cleanup_branches_safety(self):
        # 绝不误删 main/master、当前 HEAD、活跃 worktree 分支
        gone = {"fix/gone-branch", "feat/active", "main", "feature/unmerged-gone"}
        merged = {"fix/merged-branch", "chore/current-head", "feat/active", "master"}
        active = {"feat/active", "feature/another-active"}
        head_br = "chore/current-head"

        candidates = DP.filter_cleanup_branches(gone, merged, active, head_branch=head_br)
        self.assertEqual(candidates, ["feature/unmerged-gone", "fix/gone-branch", "fix/merged-branch"])
        self.assertNotIn("main", candidates)
        self.assertNotIn("master", candidates)
        self.assertNotIn("chore/current-head", candidates)
        self.assertNotIn("feat/active", candidates)

    def test_auto_clean_branches_execution(self):
        calls = []

        def fake_git(*args):
            calls.append(args)
            if args == ("worktree", "list", "--porcelain"):
                return "worktree /tmp/wt\nbranch refs/heads/main\n\nworktree /tmp/wt2\nbranch refs/heads/active-wt\n"
            if args == ("rev-parse", "--abbrev-ref", "HEAD"):
                return "main"
            if args == ("branch", "--merged", "origin/main"):
                return "  main\n  active-wt\n  merged-branch\n"
            if args == ("for-each-ref", "--format=%(refname:short)|%(upstream:track)", "refs/heads"):
                return "main|\ngone-branch|[gone]\nalive-branch|[ahead 1]\n"
            if args[:2] == ("branch", "-D"):
                return "Deleted branch"
            return ""

        with mock.patch.object(DP, "git", fake_git):
            del_count = DP.auto_clean_branches()
            self.assertEqual(del_count, 2)
            del_args = [args[2] for args in calls if args[:2] == ("branch", "-D")]
            self.assertEqual(del_args, ["gone-branch", "merged-branch"])
            self.assertIn(("fetch", "--prune", "origin"), calls)
            self.assertIn(("worktree", "prune"), calls)

    def test_auto_clean_branches_handles_errors_gracefully(self):
        def bad_git(*args):
            raise Exception("git 权限或网络故障")

        errs = []
        with mock.patch.object(DP, "git", bad_git), mock.patch.object(DP, "say", errs.append):
            del_count = DP.auto_clean_branches()
            self.assertEqual(del_count, 0)
            self.assertTrue(any("自动清理分支跳过（不影响部署）" in e for e in errs))

    def test_parse_ls_remote_and_stale_remote_refs(self):
        ls_out = (
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\trefs/heads/main\n"
            "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\trefs/heads/feat/alive\n"
            "cccccccccccccccccccccccccccccccccccccccc\trefs/tags/v1.0\n"
        )
        remote_heads = DP.parse_ls_remote_heads(ls_out)
        self.assertEqual(remote_heads, {"main", "feat/alive"})

        local_refs = "\n".join([
            "refs/remotes/origin/HEAD",
            "refs/remotes/origin/main",
            "refs/remotes/origin/feat/alive",
            "refs/remotes/origin/fix/stale-1",
            "refs/remotes/origin/feat/stale-2",
        ])
        self.assertEqual(
            DP.parse_remote_refs(local_refs),
            {
                "main": "refs/remotes/origin/main",
                "feat/alive": "refs/remotes/origin/feat/alive",
                "fix/stale-1": "refs/remotes/origin/fix/stale-1",
                "feat/stale-2": "refs/remotes/origin/feat/stale-2",
            },
        )
        self.assertEqual(
            DP.find_stale_remote_refs(local_refs, remote_heads),
            ["refs/remotes/origin/feat/stale-2", "refs/remotes/origin/fix/stale-1"],
        )

        # 自定义 fetch refspec（如 PR 引用映射 + 单分支 refspec）：按真实源引用核对，绝不误删合法 PR 跟踪引用
        ls_all = (
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\tHEAD\n"
            "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\trefs/heads/main\n"
            "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\trefs/pull/7/head\n"
            "cccccccccccccccccccccccccccccccccccccccc\trefs/tags/v1.0\n"
            "dddddddddddddddddddddddddddddddddddddddd\trefs/tags/v1.0^{}\n"
        )
        remote_all = DP.parse_ls_remote_refs(ls_all)
        self.assertEqual(remote_all, {"refs/heads/main", "refs/pull/7/head", "refs/tags/v1.0"})
        local_custom = "\n".join([
            "refs/remotes/origin/HEAD\trefs/remotes/origin/main",
            "refs/remotes/origin/alias\trefs/remotes/origin/main",
            "refs/remotes/origin/main\t",
            "refs/remotes/origin/pr/7\t",
            "refs/remotes/origin/pr/9\t",
            "refs/remotes/origin/fix/stale-1\t",
        ])
        specs = [
            "+refs/heads/main:refs/remotes/origin/main",
            "+refs/pull/*/head:refs/remotes/origin/pr/*",
        ]
        self.assertEqual(
            DP.find_stale_remote_refs(local_custom, remote_all, fetch_refspecs=specs),
            ["refs/remotes/origin/fix/stale-1", "refs/remotes/origin/pr/9"],
        )

    def test_filter_cleanup_branches_squashed_and_remote_keep(self):
        candidates = DP.filter_cleanup_branches(
            gone_branches={"fix/gone"},
            merged_branches={"fix/merged", "feat/remote-alive"},
            active_branches={"feat/in-wt"},
            head_branch="main",
            keep_branches={"main", "feat/remote-alive", "feat/remote-squashed"},
            squashed_branches={"feat/squashed", "feat/in-wt", "feat/remote-squashed", "master"},
        )
        self.assertEqual(candidates, ["feat/squashed", "fix/gone", "fix/merged"])


class AutoCleanBranchesRepoTest(unittest.TestCase):
    """Issue #874：在隔离临时 git 仓库中验证单分支 refspec 悬空远端引用清理、squash merge 识别、防误删护栏与离线降级。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="labmon-clean-br-")
        d = Path(self.tmp.name)
        self.up = d / "up.git"
        self.cli = d / "cli"
        self.wt_dir = d / "wt-active"
        sh_git(d, "init", "-q", "--bare", str(self.up))
        sh_git(d, "clone", "-q", str(self.up), str(self.cli))
        sh_git(self.cli, "checkout", "-q", "-b", "main")
        commit(self.cli, "base.txt", "v1\n", "init main")
        sh_git(self.cli, "push", "-q", "-u", "origin", "main")

    def tearDown(self):
        if self.wt_dir.exists():
            subprocess.run(["git", "-C", str(self.cli), "worktree", "remove", "--force", str(self.wt_dir)],
                           capture_output=True)
        self.tmp.cleanup()

    def _local_branches(self) -> set[str]:
        out = sh_git(self.cli, "for-each-ref", "--format=%(refname:short)", "refs/heads")
        return {line.strip() for line in out.splitlines() if line.strip()}

    def _remote_refs(self) -> set[str]:
        out = sh_git(self.cli, "for-each-ref", "--format=%(refname)", "refs/remotes/origin")
        return {line.strip() for line in out.splitlines() if line.strip() and line.strip() != "refs/remotes/origin/HEAD"}

    def test_single_branch_refspec_squash_and_safety_guards(self):
        """单分支 refspec 下：清理悬空 refs/remotes/origin/*、普通 merge、有/无 upstream 的 squash 分支；严格保留未合并/活跃 worktree/远端仍存在/main。"""
        # 1. 普通 merge 分支（合并后删远端）
        sh_git(self.cli, "checkout", "-q", "-b", "feat/merged-normal", "main")
        commit(self.cli, "merged.txt", "m1\n", "normal merge commit")
        sh_git(self.cli, "push", "-q", "-u", "origin", "feat/merged-normal")
        sh_git(self.cli, "checkout", "-q", "main")
        sh_git(self.cli, "merge", "-q", "--no-ff", "feat/merged-normal", "-m", "merge normal")
        sh_git(self.cli, "push", "-q", "origin", "main")
        sh_git(self.cli, "push", "-q", "origin", "--delete", "feat/merged-normal")

        # 2. 有 upstream 的 squash-merged 分支（模拟单分支 refspec 残留悬空 refs/remotes/origin/*）
        sh_git(self.cli, "checkout", "-q", "-b", "feat/squashed-tracked", "main")
        commit(self.cli, "sq1.txt", "a\n", "sq1 part 1")
        commit(self.cli, "sq1.txt", "a\nb\n", "sq1 part 2")
        sh_git(self.cli, "push", "-q", "-u", "origin", "feat/squashed-tracked")
        sh_git(self.cli, "checkout", "-q", "main")
        sh_git(self.cli, "merge", "-q", "--squash", "feat/squashed-tracked")
        sh_git(self.cli, "commit", "-q", "-m", "squash tracked")
        sh_git(self.cli, "push", "-q", "origin", "main")
        # 模拟外部（如 GitHub PR 合并）直接从远端删掉分支，本地仍留着 refs/remotes/origin/feat/squashed-tracked
        sh_git(self.cli, "--git-dir", str(self.up), "update-ref", "-d", "refs/heads/feat/squashed-tracked")

        # 3. 仅有悬空远端跟踪引用（本地分支已不存在）
        sh_git(self.cli, "checkout", "-q", "-b", "feat/stale-ref-only", "main")
        commit(self.cli, "stale.txt", "s\n", "stale ref")
        sh_git(self.cli, "push", "-q", "origin", "feat/stale-ref-only")
        sh_git(self.cli, "checkout", "-q", "main")
        sh_git(self.cli, "branch", "-D", "feat/stale-ref-only")
        sh_git(self.cli, "--git-dir", str(self.up), "update-ref", "-d", "refs/heads/feat/stale-ref-only")

        # 4. 无 upstream 的 squash-merged 分支
        sh_git(self.cli, "checkout", "-q", "-b", "feat/squashed-no-upstream", "main")
        commit(self.cli, "sq2.txt", "x\n", "sq2 commit")
        sh_git(self.cli, "checkout", "-q", "main")
        sh_git(self.cli, "merge", "-q", "--squash", "feat/squashed-no-upstream")
        sh_git(self.cli, "commit", "-q", "-m", "squash no-upstream")
        sh_git(self.cli, "push", "-q", "origin", "main")

        # 5. 活跃 worktree 检出的分支（即便已被 squash-merged 也严禁删除）
        sh_git(self.cli, "worktree", "add", "-q", "-b", "feat/active-wt", str(self.wt_dir), "main")
        commit(self.wt_dir, "wt.txt", "w\n", "wt commit")
        sh_git(self.cli, "merge", "-q", "--squash", "feat/active-wt")
        sh_git(self.cli, "commit", "-q", "-m", "squash active-wt")
        sh_git(self.cli, "push", "-q", "origin", "main")

        # 6. 远端仍存在的分支（即使已与 main 同提交 / 在 --merged 中也严禁误删）
        sh_git(self.cli, "checkout", "-q", "-b", "feat/remote-alive", "main")
        sh_git(self.cli, "push", "-q", "-u", "origin", "feat/remote-alive")
        sh_git(self.cli, "checkout", "-q", "main")

        # 7. 未合并的本地开发分支（无 upstream）
        sh_git(self.cli, "checkout", "-q", "-b", "feat/unmerged-local", "main")
        commit(self.cli, "wip.txt", "work in progress\n", "local wip")
        sh_git(self.cli, "checkout", "-q", "main")

        # 切换为单分支 fetch refspec（复现 git fetch --prune origin 漏清悬空跟踪引用）
        sh_git(self.cli, "config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/main")
        sh_git(self.cli, "fetch", "--prune", "origin")
        self.assertIn("refs/remotes/origin/feat/squashed-tracked", self._remote_refs())
        self.assertIn("refs/remotes/origin/feat/stale-ref-only", self._remote_refs())

        logs: list[str] = []
        with mock.patch.object(DP, "ROOT", self.cli), mock.patch.object(DP, "say", logs.append):
            deleted = DP.auto_clean_branches()

        self.assertEqual(deleted, 3, logs)
        self.assertEqual(
            self._local_branches(),
            {"main", "feat/active-wt", "feat/remote-alive", "feat/unmerged-local"},
        )
        self.assertEqual(
            self._remote_refs(),
            {"refs/remotes/origin/main", "refs/remotes/origin/feat/remote-alive"},
        )
        self.assertTrue(any("悬空远端跟踪引用" in msg for msg in logs), logs)

    def test_squash_branch_with_extra_local_commit_is_kept(self):
        """分支在 squash merge 后又新增了未合入的本地提交时，必须保留不误删。"""
        sh_git(self.cli, "checkout", "-q", "-b", "feat/sq-plus-wip", "main")
        commit(self.cli, "part1.txt", "p1\n", "part 1")
        sh_git(self.cli, "checkout", "-q", "main")
        sh_git(self.cli, "merge", "-q", "--squash", "feat/sq-plus-wip")
        sh_git(self.cli, "commit", "-q", "-m", "squash part 1")
        sh_git(self.cli, "push", "-q", "origin", "main")

        # 在原分支继续开发新提交
        sh_git(self.cli, "checkout", "-q", "feat/sq-plus-wip")
        commit(self.cli, "part2.txt", "p2\n", "unmerged part 2")
        sh_git(self.cli, "checkout", "-q", "main")

        with mock.patch.object(DP, "ROOT", self.cli), mock.patch.object(DP, "say", lambda m: None):
            deleted = DP.auto_clean_branches()

        self.assertEqual(deleted, 0)
        self.assertIn("feat/sq-plus-wip", self._local_branches())

    def test_squash_branch_with_whitespace_indent_change_is_kept(self):
        """squash 合入后仅修改 Python 缩进（改变控制流语义）的分支，即使 git cherry 忽略空白判为等价，也必须保留不误删。"""
        commit(self.cli, "mod.py", "def f(x):\n    pass\n", "add mod.py")
        sh_git(self.cli, "push", "-q", "origin", "main")

        sh_git(self.cli, "checkout", "-q", "-b", "feat/sq-indent", "main")
        commit(self.cli, "mod.py", "def f(x):\n    if x:\n        return 1\n    return 2\n", "impl f")
        sh_git(self.cli, "checkout", "-q", "main")
        sh_git(self.cli, "merge", "-q", "--squash", "feat/sq-indent")
        sh_git(self.cli, "commit", "-q", "-m", "squash impl f")
        sh_git(self.cli, "push", "-q", "origin", "main")

        # 将 return 2 缩进移入 if 块：仅空白变化但 f(False) 从 2 变为 None
        sh_git(self.cli, "checkout", "-q", "feat/sq-indent")
        commit(self.cli, "mod.py", "def f(x):\n    if x:\n        return 1\n        return 2\n", "indent return 2")
        sh_git(self.cli, "checkout", "-q", "main")

        with mock.patch.object(DP, "ROOT", self.cli), mock.patch.object(DP, "say", lambda m: None):
            self.assertFalse(DP.is_squashed_into("feat/sq-indent", "origin/main"))
            deleted = DP.auto_clean_branches()

        self.assertEqual(deleted, 0)
        self.assertIn("feat/sq-indent", self._local_branches())

    def test_custom_fetch_refspec_pr_tracking_branch_is_kept(self):
        """配置 +refs/pull/*/head:refs/remotes/origin/pr/* 时，远端仍存在的 PR 跟踪引用及其本地跟踪分支绝不误删，已消失的 PR 引用才清理。"""
        sh_git(self.cli, "checkout", "-q", "-b", "tmp/pr7", "main")
        pr7_sha = commit(self.cli, "pr7.txt", "pr7\n", "pr 7 commit")
        sh_git(self.cli, "checkout", "-q", "main")
        sh_git(self.cli, "branch", "-D", "tmp/pr7")

        # 在裸仓创建 refs/pull/7/head 与 refs/pull/9/head
        sh_git(self.cli, "push", "-q", "origin", f"{pr7_sha}:refs/pull/7/head")
        sh_git(self.cli, "push", "-q", "origin", f"{pr7_sha}:refs/pull/9/head")

        # 配置单分支 main + PR refspec 并拉取
        sh_git(self.cli, "config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/main")
        sh_git(self.cli, "config", "--add", "remote.origin.fetch", "+refs/pull/*/head:refs/remotes/origin/pr/*")
        sh_git(self.cli, "fetch", "-q", "origin")

        # 本地分支跟踪 origin/pr/7 并带有未推送提交
        sh_git(self.cli, "checkout", "-q", "-b", "review/pr-7", "--track", "origin/pr/7")
        commit(self.cli, "pr7_local.txt", "local edit\n", "unpushed local edit")
        sh_git(self.cli, "checkout", "-q", "main")

        # 模拟远端删掉 PR 9（保留 PR 7）
        sh_git(self.cli, "--git-dir", str(self.up), "update-ref", "-d", "refs/pull/9/head")

        with mock.patch.object(DP, "ROOT", self.cli), mock.patch.object(DP, "say", lambda m: None):
            deleted = DP.auto_clean_branches()

        self.assertEqual(deleted, 0)
        self.assertIn("review/pr-7", self._local_branches())
        self.assertIn("refs/remotes/origin/pr/7", self._remote_refs())
        self.assertNotIn("refs/remotes/origin/pr/9", self._remote_refs())

    def test_squash_branch_same_patch_different_hunk_position_is_kept(self):
        """分支改 left() 0->1 而 main 改同文件相同上下文的 right() 0->1 时，patch-id 相同但合入结果不同，必须保留不误删。"""
        base_code = (
            "def left():\n    # ctx1\n    # ctx2\n    # ctx3\n    # ctx4\n    return 0\n    # end1\n    # end2\n    # end3\n\n\n"
            "def right():\n    # ctx1\n    # ctx2\n    # ctx3\n    # ctx4\n    return 0\n    # end1\n    # end2\n    # end3\n"
        )
        commit(self.cli, "pair.py", base_code, "add pair.py")
        sh_git(self.cli, "push", "-q", "origin", "main")

        # 分支只改 left()
        sh_git(self.cli, "checkout", "-q", "-b", "feat/change-left", "main")
        left_code = base_code.replace("def left():\n    # ctx1\n    # ctx2\n    # ctx3\n    # ctx4\n    return 0",
                                      "def left():\n    # ctx1\n    # ctx2\n    # ctx3\n    # ctx4\n    return 1", 1)
        commit(self.cli, "pair.py", left_code, "change left to 1")

        # main 只改 right()
        sh_git(self.cli, "checkout", "-q", "main")
        right_code = base_code.replace("def right():\n    # ctx1\n    # ctx2\n    # ctx3\n    # ctx4\n    return 0",
                                       "def right():\n    # ctx1\n    # ctx2\n    # ctx3\n    # ctx4\n    return 1", 1)
        commit(self.cli, "pair.py", right_code, "change right to 1")
        sh_git(self.cli, "push", "-q", "origin", "main")

        with mock.patch.object(DP, "ROOT", self.cli), mock.patch.object(DP, "say", lambda m: None):
            self.assertFalse(DP.is_squashed_into("feat/change-left", "origin/main"))
            deleted = DP.auto_clean_branches()

        self.assertEqual(deleted, 0)
        self.assertIn("feat/change-left", self._local_branches())

    def test_non_head_remote_symref_is_not_dereferenced_or_deleted(self):
        """单分支 fetch 下存在非 HEAD 符号引用（如 refs/remotes/origin/alias -> refs/remotes/origin/main）时，绝不解引用误删 origin/main。"""
        main_sha = sh_git(self.cli, "rev-parse", "origin/main")
        sh_git(self.cli, "config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/main")
        sh_git(self.cli, "symbolic-ref", "refs/remotes/origin/alias", "refs/remotes/origin/main")

        with mock.patch.object(DP, "ROOT", self.cli), mock.patch.object(DP, "say", lambda m: None):
            deleted = DP.auto_clean_branches()

        self.assertEqual(deleted, 0)
        self.assertEqual(sh_git(self.cli, "rev-parse", "origin/main"), main_sha)
        self.assertEqual(sh_git(self.cli, "symbolic-ref", "refs/remotes/origin/alias"), "refs/remotes/origin/main")

    def test_offline_remote_unreachable_degrades_gracefully(self):
        """远端不可达/离线时温和降级不阻断部署，不删本地已知远端跟踪引用，也不误删对应分支或未合并分支。"""
        # 远端仍存在的分支（与 main 同提交，易被 --merged 命中，离线时须靠本地 refs/remotes/origin/* 保护）
        sh_git(self.cli, "checkout", "-q", "-b", "feat/remote-known", "main")
        sh_git(self.cli, "push", "-q", "-u", "origin", "feat/remote-known")
        sh_git(self.cli, "checkout", "-q", "main")

        # 本地无远端已 squash-merged 分支
        sh_git(self.cli, "checkout", "-q", "-b", "feat/sq-offline", "main")
        commit(self.cli, "off.txt", "o1\n", "offline sq")
        sh_git(self.cli, "checkout", "-q", "main")
        sh_git(self.cli, "merge", "-q", "--squash", "feat/sq-offline")
        sh_git(self.cli, "commit", "-q", "-m", "squash offline")
        sh_git(self.cli, "push", "-q", "origin", "main")

        # 本地未合并分支
        sh_git(self.cli, "checkout", "-q", "-b", "feat/wip-offline", "main")
        commit(self.cli, "wip_off.txt", "w\n", "wip offline")
        sh_git(self.cli, "checkout", "-q", "main")

        # 将 origin 指向不存在路径模拟离线/不可达
        sh_git(self.cli, "remote", "set-url", "origin", str(Path(self.tmp.name) / "missing-remote.git"))

        logs: list[str] = []
        with mock.patch.object(DP, "ROOT", self.cli), mock.patch.object(DP, "say", logs.append):
            deleted = DP.auto_clean_branches()

        self.assertEqual(deleted, 1, logs)
        self.assertEqual(self._local_branches(), {"main", "feat/remote-known", "feat/wip-offline"})
        self.assertIn("refs/remotes/origin/feat/remote-known", self._remote_refs())
        self.assertTrue(any("离线降级" in msg for msg in logs), logs)


class TellSkillTest(unittest.TestCase):
    """#373：deploy/tell 含 skills/lab-experiments/ 改动时列出具体变更文件并提醒重读，不含时保持原样。"""

    def test_tell_text_with_skill_files(self):
        from labmon import deploy as LD, dist as DI

        files = [
            "labmon/serve.py",
            "skills/lab-experiments/references/guide.md",
            "skills/lab-experiments/SKILL.md",
            "skills/lab-experiments/SKILL.md",
            "skills/lab-experiments/",
        ]
        self.assertEqual(DI.skill_files(files), ["SKILL.md", "references/guide.md"])

        text = LD.tell_text("abcdef1234567", ["abcdef1 feat: 更新 skill"], files, restart=True, worker=False)
        self.assertEqual(
            text,
            "看板已部署到 abcdef1（已重启看板、已更新 skill）：abcdef1 feat: 更新 skill；"
            "skill 已更新（改了 SKILL.md、references/guide.md），请重读对应文件",
        )

        # 无 commits 摘要且仅改 skill 文件（不重启看板）
        only_skill = LD.tell_text("abcdef1", [], ["skills/lab-experiments/SKILL.md"], restart=False, worker=False)
        self.assertEqual(
            only_skill,
            "看板已部署到 abcdef1（已更新 skill）；skill 已更新（改了 SKILL.md），请重读对应文件",
        )

        # 超过 12 个文件时复用 dist.skill_changes_text 截断
        many = [f"skills/lab-experiments/f{i:02d}.md" for i in range(13)]
        many_text = LD.tell_text("abcdef1", [], many, restart=False, worker=False)
        self.assertIn("等 13 处），请重读对应文件", many_text)

    def test_tell_text_without_skill_files(self):
        from labmon import deploy as LD

        text = LD.tell_text("fedcba9876543", ["fedcba9 fix: 常规修复"], ["labmon/serve.py"], restart=True, worker=False)
        self.assertEqual(text, "看板已部署到 fedcba9（已重启看板）：fedcba9 fix: 常规修复")
        self.assertNotIn("skill 已更新", text)
        self.assertNotIn("请重读对应文件", text)

        # 仅含其他 skills/ 子目录时，不附带空的重读文件提示
        other = LD.tell_text("fedcba9", [], ["skills/other-skill/README.md"], restart=False, worker=False)
        self.assertEqual(other, "看板已部署到 fedcba9（已更新 skill）")
        self.assertNotIn("请重读对应文件", other)


class DiagTest(unittest.TestCase):
    """#536：deploy.diag() 与 /proc 解析、缓存汇总、大文件扫描及脱敏边界单测。"""

    def test_rss_and_thread_stat_parsing(self):
        from labmon import deploy as LD

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            st = d / "status"
            st.write_text("Name:\tpython3\nVmSize:\t524288 kB\nVmRSS:\t262144 kB\nThreads:\t4\n", encoding="utf-8")
            self.assertEqual(LD._rss_mb(st), 256.0)
            self.assertIsNone(LD._rss_mb(d / "missing"))
            st.write_text("Name:\tpython3\nVmRSS:\tnot-a-number kB\n", encoding="utf-8")
            self.assertIsNone(LD._rss_mb(st))

            # comm 含空格与括号：必须用 rfind(')') 定位后解析第 14/15 字段（utime + stime）
            task_dir = d / "task"
            (task_dir / "101").mkdir(parents=True)
            (task_dir / "101" / "stat").write_text(
                "101 (worker (pool) 1) S 1 2 3 4 5 6 7 8 9 10 150 50 0 0 20 0 1 0 999\n",
                encoding="utf-8",
            )
            (task_dir / "102").mkdir(parents=True)
            (task_dir / "102" / "stat").write_text(
                "102 (idle) S 1 2 3 4 5 6 7 8 9 10 10 5 0 0 20 0 1 0 999\n",
                encoding="utf-8",
            )
            self.assertEqual(LD._thread_cpu_s(101, task_dir=task_dir, clk_tck=100), 2.0)
            self.assertEqual(LD._thread_cpu_s(102, task_dir=task_dir, clk_tck=100), 0.15)
            self.assertIsNone(LD._thread_cpu_s(999, task_dir=task_dir, clk_tck=100))
            self.assertIsNone(LD._thread_cpu_s(None, task_dir=task_dir, clk_tck=100))

            # 验证 _diag_threads 按 cpu_s 降序，且栈帧不含局部变量值
            ev_ready = threading.Event()
            ev_stop = threading.Event()

            def _holder_worker():
                secret_local = "TOP_SECRET_LOCAL_VALUE_999"  # noqa: F841
                ev_ready.set()
                ev_stop.wait(5)

            t = threading.Thread(target=_holder_worker, name="diag-secret-thread", daemon=True)
            t.start()
            self.assertTrue(ev_ready.wait(2))
            try:
                cur_nid = getattr(threading.current_thread(), "native_id", None)
                t_nid = getattr(t, "native_id", None)
                if cur_nid is not None and t_nid is not None:
                    for nid, ut, st_v in ((cur_nid, 30, 10), (t_nid, 500, 100)):
                        (task_dir / str(nid)).mkdir(parents=True, exist_ok=True)
                        (task_dir / str(nid) / "stat").write_text(
                            f"{nid} (py (t)) R 1 2 3 4 5 6 7 8 9 10 {ut} {st_v} 0 0 20 0 1 0 999\n",
                            encoding="utf-8",
                        )
                rows = LD._diag_threads(task_dir=task_dir, clk_tck=100)
                if cur_nid is not None and t_nid is not None:
                    self.assertEqual(rows[0]["name"], "diag-secret-thread")
                    self.assertEqual(rows[0]["cpu_s"], 6.0)
                target = next(r for r in rows if r["name"] == "diag-secret-thread")
                self.assertLessEqual(len(target["stack"]), LD.DIAG_STACK_DEPTH)
                self.assertNotIn("TOP_SECRET_LOCAL_VALUE_999", json.dumps(target, ensure_ascii=False))
                self.assertTrue(any("_holder_worker" in f for f in target["stack"]))
            finally:
                ev_stop.set()
                t.join(timeout=2)

    def test_caches_and_top_files(self):
        from labmon import deploy as LD, disk as DK, records as RC, serve as SV, state as ST

        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "state"
            ov = root / "overview"
            ov.mkdir(parents=True)
            ext = Path(td) / "outside_huge.bin"
            ext.write_bytes(b"X" * (4 * 1024 * 1024))

            # 创建 18 个常规文件 + 1 个超大 .lock + 1 个指向外部大文件的符号链接 + 含密钥内容的 users.json
            for i in range(18):
                (ov / f"f{i:02d}.dat").write_bytes(b"a" * ((i + 1) * 100 * 1024))
            (ov / "huge.lock").write_bytes(b"L" * (5 * 1024 * 1024))
            (ov / "link_outside.bin").symlink_to(ext)
            (root / "users.json").write_text('{"secret": "SUPER_SECRET_CRED_123"}', encoding="utf-8")

            top = LD._top_files(root)
            self.assertEqual(len(top), LD.DIAG_TOP_FILES)
            self.assertEqual(top[0]["path"], "overview/f17.dat")
            self.assertGreaterEqual(top[0]["mb"], top[-1]["mb"])
            paths = {it["path"] for it in top}
            self.assertNotIn("overview/huge.lock", paths)
            self.assertNotIn("overview/link_outside.bin", paths)
            self.assertNotIn("SUPER_SECRET_CRED_123", json.dumps(top, ensure_ascii=False))

            # 真实写入各进程内缓存与 SQLite，核对 _diag_caches 汇总与路径脱敏
            with mock.patch.dict(os.environ, {"LABMON_STATE": str(root)}):
                tell_path = ov / "tell.jsonl"
                tell_path.write_text('{"t":1,"text":"提醒1"}\n{"t":2,"text":"提醒2"}\n', encoding="utf-8")
                tri_st = next(iter(RC.REPORT_TRIAGE_LABELS))
                RC.log_events([
                    {"t": 1, "kind": "report", "report_id": "r1", "msg": "问题1"},
                    {"t": 2, "kind": "report_triage", "report_id": "r1", "status": tri_st, "msg": "已处理"},
                ], t=2)
                snap_path = ov / "snapshot.json"
                snap_path.write_text('{"generated":1,"hosts":[]}', encoding="utf-8")

                def _clear_all():
                    with ST._ROWS_CACHE_LOCK:
                        ST._ROWS_CACHE.clear()
                    with ST._SNAP_CACHE_LOCK:
                        ST._SNAP_CACHE.clear()
                    with DK._VIEW_CACHE_LOCK:
                        DK._VIEW_CACHE.clear()
                    with SV._RESP_CACHE_LOCK:
                        for attr in ("_OVERVIEW_CACHE", "_PROJ_SNAP_CACHE", "_HTML_CACHE", "_RECORDS_CACHE",
                                     "_EVENTS_RESP_CACHE", "_HOST_SERIES_CACHE", "_OVERVIEW_OCC_CACHE", "_DISK_DETAIL_CACHE"):
                            getattr(SV, attr).clear()

                _clear_all()
                try:
                    with DK._VIEW_CACHE_LOCK:
                        DK._VIEW_CACHE[str(ov / "fleet/disk")] = ((1,), {"ok": True})
                    ST.cached_rows(tell_path)
                    ST.snapshot()
                    packed_small = SV._pack_response(b'{"a":1}')
                    packed_big = SV._pack_response(b'{"x":"' + b"z" * 2048 + b'"}')
                    SV._ver_cache_put(SV._OVERVIEW_CACHE, ("k",), (1,), packed_big, 4)
                    SV._lru_put(SV._PROJ_SNAP_CACHE, str(snap_path), ((1, 1, 1), packed_small, "t", ()), 4)

                    c = LD._diag_caches(root)
                    self.assertEqual(c["rows"]["count"], 1)
                    self.assertEqual(c["rows"]["raw_bytes"], tell_path.stat().st_size)
                    self.assertEqual(c["rows"]["top"][0]["file"], "overview/tell.jsonl")
                    self.assertEqual(c["rows"]["top"][0]["rows"], 2)
                    self.assertNotIn(str(root), json.dumps(c, ensure_ascii=False))
                    self.assertEqual(c["snap"]["count"], 1)
                    self.assertEqual(c["snap"]["raw_bytes"], snap_path.stat().st_size)
                    self.assertTrue(c["sqlite"]["exists"])
                    self.assertEqual(c["sqlite"]["journal_mode"], "wal")
                    self.assertEqual(c["sqlite"]["rows"]["events"], 2)
                    self.assertEqual(c["disk_view"]["count"], 1)
                    expected_ov = len(packed_big[1])
                    expected_ps = len(packed_small[0])
                    self.assertEqual(c["serve"]["overview"], {"count": 1, "bytes": expected_ov})
                    self.assertEqual(c["serve"]["proj_snap"], {"count": 1, "bytes": expected_ps})
                    self.assertEqual(c["serve"]["total_bytes"], expected_ov + expected_ps)
                finally:
                    _clear_all()


if __name__ == "__main__":
    unittest.main()

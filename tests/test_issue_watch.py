"""总控的常驻等待（tools/issue_watch.py，Issue #44）：gh 打桩，不连网。

    python -m unittest tests.test_issue_watch -v
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_P = Path(__file__).resolve().parent.parent / "tools" / "issue_watch.py"
_spec = importlib.util.spec_from_file_location("issue_watch", _P)
IW = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(IW)


def issue(n, title="t", labels=(), who="someone"):
    return {"number": n, "title": title, "labels": [{"name": l} for l in labels],
            "author": {"login": who}, "createdAt": "2026-11-09T00:00:00Z",
            "url": f"https://github.com/SmallSpider0/labmon-open/issues/{n}"}


class Stop(Exception):
    pass


class WaitTest(unittest.TestCase):
    """gh 每一轮的返回值按 rounds 给（列表或异常）；rounds 用完时 sleep 抛 Stop，表示一直没退出。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "issue_watch.json"
        self.t = 1000.0

    def tearDown(self):
        self.tmp.cleanup()

    def run_wait(self, rounds):
        rounds = list(rounds)
        calls = []

        def gh():
            r = rounds.pop(0)
            calls.append(r)
            if callable(r):                    # 这一轮查的同时有人做了别的事（如 mark）
                r = r()
            if isinstance(r, Exception):
                raise r
            return r

        def sleep(s):
            if not rounds:
                raise Stop
            self.t += s

        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(IW, "gh_issues", gh), mock.patch.object(IW, "_sleep", sleep), \
                mock.patch.object(IW, "_now", lambda: self.t), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = IW.wait(300, self.path)
            except Stop:
                rc = None
        return rc, out.getvalue(), err.getvalue(), len(calls)

    def test_reports_do_not_wait_for_github_or_repeat(self):
        token = self.path.with_name("reports.token")
        report = {"report_id": "R-" + "f" * 32, "reporter": "reporter", "t": 1000, "detail": "不回显"}
        with mock.patch.object(IW, "gh_issues", side_effect=RuntimeError("EOF")), \
                mock.patch.object(IW, "board_reports", return_value=[report]) as board, \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(IW.wait(300, self.path, token), 0)
            self.assertIn(report["report_id"], out.getvalue())
            self.assertNotIn(report["detail"], out.getvalue())
            self.assertIn("gh 这一路仍在失败", err.getvalue())
            board.assert_called_once_with(token)
            with mock.patch.object(IW, "_sleep", side_effect=Stop), self.assertRaises(Stop):
                IW.wait(300, self.path, token)
        self.assertEqual(out.getvalue().count(report["report_id"]), 1)

    def test_closed_issues_go_to_board_every_round(self):
        """#657：有令牌时，以 completed 关闭的单号每轮都交给看板（not planned 不算）；集合没变也交：
        管理员事后把报告归并到早已关闭的单，下一轮就推进。这一路失败不挡新报告，下轮重交。"""
        token = self.path.with_name("reports.token")
        IW.save_seen(self.path, {1, 2, 3})
        done = dict(issue(1), state="CLOSED", stateReason="COMPLETED")
        skip = dict(issue(2), state="CLOSED", stateReason="NOT_PLANNED")
        later = dict(issue(3), state="CLOSED", stateReason="COMPLETED")
        rounds = [[done, skip, issue(3)], [done, skip, issue(3)], [done, skip, later], [done, skip, later]]
        sent, report = [], {"report_id": "R-" + "e" * 32, "reporter": "amy", "t": 1}
        fail = [True]

        def fixed(tok, closed):
            sent.append(sorted(closed))
            if fail[0]:
                fail[0] = False
                raise RuntimeError("旧版 labmon 不认 report fixed")

        def gh():
            if not rounds:
                raise Stop
            return rounds.pop(0)
        boards = [[], [report]]
        with mock.patch.object(IW, "gh_issues", gh), mock.patch.object(IW, "board_fixed", fixed), \
                mock.patch.object(IW, "board_reports", lambda tok: boards[0] if len(boards) == 1 else boards.pop(0)), \
                mock.patch.object(IW, "_sleep", lambda s: None), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(IW.wait(300, self.path, token), 0)       # 第二轮报了新报告就退出
        self.assertIn(report["report_id"], out.getvalue())
        self.assertEqual(sent, [[1], [1]])                            # 第一轮失败、第二轮重交
        with mock.patch.object(IW, "gh_issues", gh), mock.patch.object(IW, "board_fixed", fixed), \
                mock.patch.object(IW, "board_reports", lambda tok: [report]), \
                mock.patch.object(IW, "_sleep", lambda s: None), self.assertRaises(Stop):
            IW.wait(300, self.path, token)
        self.assertEqual(sent, [[1], [1], [1, 3], [1, 3]])            # 重挂后每轮照交（#3 这时已关），集合没变也交

    def test_first_run_reports_nothing(self):
        rc, out, err, n = self.run_wait([[issue(1), issue(2)], [issue(1), issue(2)]])
        self.assertIsNone(rc)                  # 一直等着
        self.assertEqual((out, err), ("", ""))
        self.assertEqual(IW.load_seen(self.path), {1, 2})
        self.assertEqual(n, 2)

    def test_new_issue_exits_and_is_marked_seen(self):
        IW.save_seen(self.path, {1, 2})
        old = [issue(1), issue(2)]
        rc, out, err, n = self.run_wait([old, old, old + [issue(43, "估显存不看 tag", ["from-experiment"], "SmallSpider0")]])
        self.assertEqual(rc, 0)
        self.assertEqual(n, 3)
        self.assertIn("#43 [from-experiment] 估显存不看 tag — SmallSpider0 https://github.com/SmallSpider0/labmon-open/issues/43", out)
        self.assertNotIn("#2", out)
        self.assertEqual(IW.load_seen(self.path), {1, 2, 43})
        rc, out, _, _ = self.run_wait([old + [issue(43)]])     # 再挂上：已报过的不再报
        self.assertIsNone(rc)
        self.assertEqual(out, "")

    def test_gh_errors_retry_silently(self):
        IW.save_seen(self.path, {1})
        rc, out, err, n = self.run_wait([RuntimeError("EOF")] * 5 + [[issue(1)]])
        self.assertIsNone(rc)
        self.assertEqual((out, err), ("", ""))
        self.assertEqual(n, 6)

    def test_long_failure_says_one_line_and_keeps_waiting(self):
        IW.save_seen(self.path, {1})
        rounds = [RuntimeError("网络不通")] * 14 + [[issue(1), issue(5)]]   # 13 × 300 秒 = 65 分钟
        rc, out, err, n = self.run_wait(rounds)
        self.assertEqual(rc, 0)                # 恢复后照常报新的
        self.assertIn("#5", out)
        self.assertEqual(len(err.strip().splitlines()), 1)
        self.assertIn("网络不通", err)

    def test_first_run_empty_repository_reports_first_issue(self):
        """新公开库初始无 Issue，第一条新增 Issue 仍会唤醒等待。"""
        rc, out, err, n = self.run_wait([[], [issue(1)]])
        self.assertEqual(rc, 0)
        self.assertIn("#1", out)
        self.assertEqual(err, "")
        self.assertEqual(IW.load_seen(self.path), {1})
        self.assertEqual(n, 2)

    def test_marked_meanwhile_not_reported_nor_overwritten(self):
        """wait 运行中别人 mark 的号：不报，存已见列表时也不把它冲掉（Issue #50）。"""
        IW.save_seen(self.path, {1})

        def mark(nums, rows):
            def f():
                self.assertEqual(IW.main(["--state", str(self.path), "mark", *map(str, nums)]), 0)
                return rows
            return f

        rounds = [[issue(1)],
                  mark([5], [issue(1)]),                       # 总控开了 #5 并 mark，这一轮 gh 还没看到它
                  [issue(1), issue(5)],                        # 下一轮看到了 #5：不报
                  mark([7], [issue(1), issue(5), issue(6)])]   # 报 #6 这一轮又有人 mark 了 #7：存的时候不冲掉
        rc, out, err, n = self.run_wait(rounds)
        self.assertEqual(rc, 0)
        self.assertEqual(n, 4)
        self.assertIn("#6", out)
        self.assertNotIn("#5", out)
        self.assertEqual(IW.load_seen(self.path), {1, 5, 6, 7})

    def test_closed_unseen_issues_are_marked_not_reported(self):
        """停久了重挂：没见过的已关 Issue 直接记为已见、不报，只报还开着的（#658）。"""
        IW.save_seen(self.path, {1})
        closed = [dict(issue(n), state="CLOSED") for n in range(2, 200)]
        rc, out, _, _ = self.run_wait([[issue(1), *closed, dict(issue(200), state="OPEN")]])
        self.assertEqual(rc, 0)
        self.assertEqual(out.splitlines(), ["1 个新 Issue：", "#200 [无标签] t — someone https://github.com/SmallSpider0/labmon-open/issues/200"])
        self.assertEqual(IW.load_seen(self.path), set(range(1, 201)))

    def test_only_closed_unseen_keeps_waiting(self):
        IW.save_seen(self.path, {1})
        rc, out, err, n = self.run_wait([[issue(1), dict(issue(2), state="CLOSED")], [issue(1), dict(issue(2), state="CLOSED")]])
        self.assertIsNone(rc)
        self.assertEqual((out, err), ("", ""))
        self.assertEqual(IW.load_seen(self.path), {1, 2})

    def test_triaged_unseen_reports_are_marked_not_reported(self):
        """停久了或换机重挂：未见但已处置（status 非空）的报告静默记入已见、不报，仅报待处理的（#708）。"""
        IW.save_seen(self.path, {1})
        token = self.path.with_name("reports.token")
        triaged = [
            {"report_id": f"R-{i:032x}", "reporter": "amy", "t": 1000 + i, "status": st}
            for i, st in enumerate(IW.REPORT_TRIAGE_STATUSES, 1)
        ]
        pending = {"report_id": "R-" + "9" * 32, "reporter": "bob", "t": 2000, "status": ""}
        rows = [pending, *reversed(triaged)]
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(IW, "gh_issues", return_value=[issue(1)]), \
                mock.patch.object(IW, "board_reports", return_value=rows), \
                mock.patch.object(IW, "_sleep", side_effect=Stop), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(IW.wait(300, self.path, token), 0)
        self.assertEqual(err.getvalue(), "")
        self.assertEqual(out.getvalue().splitlines(), [
            "1 个新问题报告（到看板「记录」按编号查阅）：",
            f"{pending['report_id']} — bob，提交时间戳 2000",
        ])
        seen_file = self.path.with_name(self.path.stem + "-reports.json")
        self.assertEqual(set(IW.load_json(seen_file, {})["seen"]), {r["report_id"] for r in rows})
        # 重挂后不再报任何一条
        out2 = io.StringIO()
        with mock.patch.object(IW, "gh_issues", return_value=[issue(1)]), \
                mock.patch.object(IW, "board_reports", return_value=rows), \
                mock.patch.object(IW, "_sleep", side_effect=Stop), \
                contextlib.redirect_stdout(out2), self.assertRaises(Stop):
            IW.wait(300, self.path, token)
        self.assertEqual(out2.getvalue(), "")

    def test_only_triaged_unseen_reports_keep_waiting(self):
        """未见报告全部已处置时静默记为已见、不打印不退出（#708）。"""
        IW.save_seen(self.path, {1})
        token = self.path.with_name("reports.token")
        rows = [
            {"report_id": "R-" + "a" * 32, "reporter": "amy", "t": 1001, "status": "deployed"},
            {"report_id": "R-" + "b" * 32, "reporter": "bob", "t": 1002, "status": "closed"},
        ]
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(IW, "gh_issues", return_value=[issue(1)]), \
                mock.patch.object(IW, "board_reports", return_value=rows), \
                mock.patch.object(IW, "_sleep", side_effect=Stop), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err), \
                self.assertRaises(Stop):
            IW.wait(300, self.path, token)
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))
        seen_file = self.path.with_name(self.path.stem + "-reports.json")
        self.assertEqual(set(IW.load_json(seen_file, {})["seen"]), {r["report_id"] for r in rows})

    def test_report_headers_upstream_integration(self):
        """真实上游集成：records.report + triage_report -> report_headers -> board_reports / new_reports（#708）。"""
        from labmon import lease, records, store
        token = self.path.with_name("reports.token")
        seen_file = self.path.with_name("seen-reports.json")
        with mock.patch.dict("os.environ", {"LABMON_STATE": self.tmp.name}), \
                mock.patch.object(lease, "primary", return_value=True):
            try:
                rid_done = records.report("amy", "旧问题", "敏感日志内容", None, None, None)
                records.triage_report(rid_done, "deployed", by="boss", note="内部备注", issue=708)
                rid_pend = records.report("bob", "新问题", "待查证据", None, None, None)
                payload = json.dumps({"reports": records.report_headers()}, ensure_ascii=False)
            finally:
                store.close_all()
        self.assertNotIn("敏感日志内容", payload)
        self.assertNotIn("内部备注", payload)
        ok = subprocess.CompletedProcess([], 0, payload, "")
        with mock.patch.object(IW.subprocess, "run", return_value=ok):
            got = IW.new_reports(seen_file, token)
        self.assertEqual([r["report_id"] for r in got], [rid_pend])
        self.assertEqual(set(IW.load_json(seen_file, {})["seen"]), {rid_done, rid_pend})

    def test_report_token_denied_exits_at_once(self):
        """看板不认报告令牌：不静默重试，打完本轮新 Issue 再说原因与重建办法，退出码 AUTH_RC（#658）。"""
        IW.save_seen(self.path, {1})
        token = self.path.with_name("reports.token")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(IW, "gh_issues", return_value=[issue(1), issue(9)]), \
                mock.patch.object(IW, "board_reports", side_effect=IW.AuthFailed("[labmon] 令牌无效、已过期或已吊销")), \
                mock.patch.object(IW, "_sleep", side_effect=Stop), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(IW.wait(300, self.path, token), IW.AUTH_RC)
        self.assertNotEqual(IW.AUTH_RC, 0)
        self.assertIn("#9", out.getvalue())
        self.assertIn("令牌无效、已过期或已吊销", err.getvalue())
        self.assertIn("--scope reports", err.getvalue())
        self.assertEqual(len(err.getvalue().strip().splitlines()), 1)

    def test_exit_mentions_source_still_failing(self):
        """因新 Issue 退出时，报告这一路还在失败要说一句，不被新 Issue 吞掉（#658）。"""
        IW.save_seen(self.path, {1})
        token = self.path.with_name("reports.token")
        rounds = [[issue(1)], [issue(1)], [issue(1), issue(4)]]

        def sleep(s):
            self.t += s
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(IW, "gh_issues", side_effect=rounds), \
                mock.patch.object(IW, "board_reports", side_effect=RuntimeError("读取报告退出码 3：[labmon] 连不上看板服务")), \
                mock.patch.object(IW, "_sleep", sleep), mock.patch.object(IW, "_now", lambda: self.t), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(IW.wait(300, self.path, token), 0)
        self.assertIn("#4", out.getvalue())
        self.assertEqual(err.getvalue().strip(), "issue_watch：看板 这一路仍在失败（已 10 分钟）：读取报告退出码 3：[labmon] 连不上看板服务")

    def test_corrupt_state_counts_as_first_run(self):
        self.path.write_text("{not json")
        rc, out, _, _ = self.run_wait([[issue(1), issue(2)]])
        self.assertIsNone(rc)
        self.assertEqual(out, "")
        self.assertEqual(IW.load_seen(self.path), {1, 2})
        self.path.write_text(json.dumps({"seen": "x"}))
        self.assertIsNone(IW.load_seen(self.path))


class GhTest(unittest.TestCase):
    def test_gh_failures_raise_runtime_error(self):
        bad = [subprocess.CompletedProcess([], 1, "", "error connecting to api.github.com\n"),
               subprocess.CompletedProcess([], 0, "not json", ""),
               subprocess.TimeoutExpired("gh", 60), FileNotFoundError("gh")]
        for b in bad:
            run = mock.Mock(side_effect=b) if isinstance(b, Exception) else mock.Mock(return_value=b)
            with mock.patch.object(IW.subprocess, "run", run), self.assertRaises(RuntimeError):
                IW.gh_issues()

    def test_board_reports_splits_auth_from_other_failures(self):
        """labmon report --list 退出码 4 是令牌被拒（AuthFailed），别的非零是可重试的 RuntimeError，带 stderr 最后一行（#658）。"""
        token = Path("/nonexistent/reports.token")
        denied = subprocess.CompletedProcess([], 4, "", "[labmon] 令牌无效、已过期或已吊销\n")
        with mock.patch.object(IW.subprocess, "run", return_value=denied), self.assertRaises(IW.AuthFailed) as e:
            IW.board_reports(token)
        self.assertIn("令牌无效", str(e.exception))
        down = subprocess.CompletedProcess([], 3, "", "[labmon] 连不上看板服务（试过 x）\n")
        with mock.patch.object(IW.subprocess, "run", return_value=down), self.assertRaises(RuntimeError) as e:
            IW.board_reports(token)
        self.assertNotIsInstance(e.exception, IW.AuthFailed)
        self.assertIn("连不上看板服务", str(e.exception))

    def test_board_reports_validates_status_and_allows_legacy_omitted(self):
        """board_reports 校验 status 枚举并兼容旧服务端缺省 status 按待处理兜底（#708）。"""
        token = Path("/nonexistent/reports.token")
        base = {"report_id": "R-" + "a" * 32, "reporter": "amy", "t": 1000}
        # 旧服务端未返回 status，以及空串、所有合法状态均放行
        for extra in ({}, {"status": ""}, *({"status": s} for s in IW.REPORT_TRIAGE_STATUSES)):
            ok = subprocess.CompletedProcess([], 0, json.dumps({"reports": [{**base, **extra}]}), "")
            with mock.patch.object(IW.subprocess, "run", return_value=ok):
                rows = IW.board_reports(token)
            self.assertEqual(len(rows), 1)
        # 非法 status 拒绝
        for bad in ("unknown", None, 123, ["fixed"]):
            r = subprocess.CompletedProcess([], 0, json.dumps({"reports": [{**base, "status": bad}]}), "")
            with mock.patch.object(IW.subprocess, "run", return_value=r), self.assertRaises(RuntimeError):
                IW.board_reports(token)

    def test_gh_ok(self):
        r = subprocess.CompletedProcess([], 0, json.dumps([issue(3)]), "")
        with mock.patch.object(IW.subprocess, "run", return_value=r):
            self.assertEqual([x["number"] for x in IW.gh_issues()], [3])


class WaitHintHookTest(unittest.TestCase):
    """SessionStart hook：启动、续接、压缩之后查本机等待在不在跑，只读进程表（#658）。pgrep 打桩，不看本机真进程。"""
    ROOT = _P.parent.parent

    def hook(self):
        hooks = json.loads((self.ROOT / ".claude" / "settings.json").read_text(encoding="utf-8"))["hooks"]["SessionStart"]
        found = [h["command"] for e in hooks for h in e["hooks"] if "wait_hint.sh" in h["command"]]
        self.assertEqual(len(found), 1)
        matcher = next(e["matcher"] for e in hooks for h in e["hooks"] if "wait_hint.sh" in h["command"])
        for src in ("startup", "resume", "compact"):
            self.assertRegex(src, f"^(?:{matcher})$")
        return found[0]

    def run_hook(self, pgrep: str | None) -> str:
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "sh").symlink_to("/bin/sh")       # PATH 只放 sh 与打桩的 pgrep：不看本机真进程
            if pgrep is not None:
                stub = Path(d) / "pgrep"
                stub.write_text("#!/bin/sh\n" + pgrep + "\n")
                stub.chmod(0o755)
            env = {"PATH": d, "CLAUDE_PROJECT_DIR": str(self.ROOT)}
            r = subprocess.run(["/bin/sh", "-c", self.hook()], env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        return r.stdout

    def test_not_running_says_how_to_rehang(self):
        out = self.run_hook("exit 1")
        self.assertIn("没有 tools/issue_watch.py wait 在跑", out)
        self.assertIn("python3 -I tools/issue_watch.py wait --reports-token ~/.config/labmon/reports.token", out)

    def test_running_names_pids(self):
        out = self.run_hook("[ \"$1\" = -f ] && [ \"$2\" = '^[^ ]*python[^ ]* .*issue_watch[.]py wait' ] && echo 4242 && echo 4343")
        self.assertIn("在跑（进程 4242 4343）", out)

    def test_no_pgrep(self):
        self.assertIn("查不了", self.run_hook(None))


class StatePathTest(unittest.TestCase):
    def test_state_file_uses_labmon_state_root(self):
        """状态根目录只在 labmon.state 解析一处（AGENTS.md「一个概念只有一处实现」）。"""
        from labmon import state
        with mock.patch.object(state, "state_root", lambda: Path("/x/root")):
            self.assertEqual(IW.state_file(), Path("/x/root/issue_watch/smallspider0--labmon-open.json"))
        with mock.patch.dict("os.environ", {"LABMON_STATE": "/y"}):
            self.assertEqual(state.state_dir(), Path("/y/overview"))
            self.assertEqual(IW.state_file(), Path("/y/issue_watch/smallspider0--labmon-open.json"))

    def test_repositories_never_share_seen_numbers(self):
        with mock.patch.object(IW.state, "state_root", return_value=Path("/state")):
            with mock.patch.object(IW, "REPO", "owner/first"):
                first = IW.state_file()
            with mock.patch.object(IW, "REPO", "owner/second"):
                second = IW.state_file()
        self.assertNotEqual(first, second)


class CliTest(unittest.TestCase):
    def test_seen_and_forget(self):
        with tempfile.TemporaryDirectory() as d:
            p = str(Path(d) / "w.json")
            IW.save_seen(Path(p), {1, 2, 3})
            self.assertEqual(IW.main(["--state", p, "forget", "2"]), 0)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                IW.main(["--state", p, "seen"])
            self.assertEqual(out.getvalue().strip(), "#1 #3")
            IW.main(["--state", p, "forget", "1", "3"])
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                IW.main(["--state", p, "seen"])
            self.assertEqual(out.getvalue().strip(), "已见列表是空的")

    def test_mark(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "w.json"
            IW.save_seen(p, {1, 2})
            self.assertEqual(IW.main(["--state", str(p), "mark", "48", "49", "2"]), 0)
            self.assertEqual(IW.load_seen(p), {1, 2, 48, 49})

    def test_mark_before_first_wait_writes_nothing(self):
        """还没有已见列表时 mark 不写：只写这几个号的话，首次 wait 会把其余现有 Issue 全当新的报。"""
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "w.json"
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(IW.main(["--state", str(p), "mark", "5"]), 0)
            self.assertIn("首次 wait", out.getvalue())
            self.assertFalse(p.exists())


class TriageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.env = mock.patch.dict("os.environ", {"LABMON_STATE": self.tmp.name})
        self.env.start()
        self.t = 1700000000.0

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def _run_cli(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(IW, "_now", lambda: self.t), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = IW.main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_triage_file_uses_labmon_state_root(self):
        self.assertEqual(IW.triage_file(), Path(self.tmp.name) / "issue_watch" / "triage.jsonl")
        custom = Path(self.tmp.name) / "custom" / "seen.json"
        self.assertEqual(IW.triage_file(custom), Path(self.tmp.name) / "custom" / "triage.jsonl")

    def test_empty_list_and_find(self):
        rc, out, _ = self._run_cli(["triage", "list"])
        self.assertEqual(rc, 0)
        self.assertIn("暂无分诊记录", out)
        rc, out, _ = self._run_cli(["triage", "find", "调度"])
        self.assertEqual(rc, 0)
        self.assertIn("未找到匹配的分诊记录", out)

    def test_add_list_find_and_dedup(self):
        rid = "R-" + "a" * 32
        rc, out, _ = self._run_cli([
            "triage", "add",
            "--report", rid,
            "--decision", "ACCEPT_AUTO",
            "--issue", "#380",
            "--reporter", "alice",
            "--summary", "单卡显存估计偏高",
        ])
        self.assertEqual(rc, 0)
        self.assertIn("已记录", out)
        self.assertIn("ACCEPT_AUTO", out)
        self.assertIn("-> #380", out)

        # 完全相同的记录再次写入应幂等跳过
        self.t += 60
        rc, out, _ = self._run_cli([
            "triage", "add",
            "--report", rid,
            "--decision", "ACCEPT_AUTO",
            "--issue", "380",
            "--reporter", "alice",
            "--summary", "单卡显存估计偏高",
        ])
        self.assertEqual(rc, 0)
        self.assertIn("已存在相同分诊记录", out)

        # 外部 Issue 越界拦截记录
        self.t += 120
        rc, out, _ = self._run_cli([
            "triage", "add",
            "--ext-issue", "99",
            "--decision", "OUT_OF_SCOPE",
            "--reporter", "bob",
            "--summary", "希望内置 Conda 环境自动同步",
        ])
        self.assertEqual(rc, 0)
        self.assertIn("ext#99", out)

        # 同一报告裁决变更允许追加新行
        self.t += 120
        rc, out, _ = self._run_cli([
            "triage", "add",
            "--report", rid,
            "--decision", "DUPLICATE",
            "--issue", "380",
            "--reporter", "alice",
            "--summary", "确认与 #380 重复",
        ])
        self.assertEqual(rc, 0)
        self.assertIn("已记录", out)

        # list 默认倒序、支持 --decision 与 --limit 与 --json
        rc, out, _ = self._run_cli(["triage", "list", "--json"])
        self.assertEqual(rc, 0)
        rows = json.loads(out)
        self.assertEqual(len(rows), 3)
        self.assertEqual([r["decision"] for r in rows], ["DUPLICATE", "OUT_OF_SCOPE", "ACCEPT_AUTO"])

        rc, out, _ = self._run_cli(["triage", "list", "--decision", "OUT_OF_SCOPE", "--limit", "5"])
        self.assertEqual(rc, 0)
        self.assertIn("ext#99", out)
        self.assertNotIn("ACCEPT_AUTO", out)

        rc, out, _ = self._run_cli(["triage", "list", "--limit", "1", "--json"])
        self.assertEqual(rc, 0)
        self.assertEqual(len(json.loads(out)), 1)

        # find 大小写不敏感、多词全部命中、支持按编号/人/摘要查
        rc, out, _ = self._run_cli(["triage", "find", "conda", "bob", "--json"])
        self.assertEqual(rc, 0)
        found = json.loads(out)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["ext_issue"], 99)

        rc, out, _ = self._run_cli(["triage", "find", "#380", "--decision", "ACCEPT_AUTO", "--json"])
        self.assertEqual(rc, 0)
        found = json.loads(out)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0]["report_id"], rid)

    def test_add_allows_state_revert_after_intermediate_decision(self):
        """A→B→A 裁决回转且沿用原摘要时必须追加落账，仅对同一来源最新记录做幂等去重。"""
        rid = "R-" + "c" * 32
        rc, out, _ = self._run_cli([
            "triage", "add", "--report", rid, "--decision", "NEED_INFO", "--summary", "缺少复现步骤",
        ])
        self.assertEqual(rc, 0)
        self.assertIn("已记录", out)

        self.t += 60
        rc, out, _ = self._run_cli([
            "triage", "add", "--report", rid, "--decision", "ACCEPT_AUTO", "--issue", "385", "--summary", "已补复现并确认 bug",
        ])
        self.assertEqual(rc, 0)
        self.assertIn("已记录", out)

        # 撤回为 NEED_INFO 并沿用原摘要：应追加新行而非命中历史 A 跳过
        self.t += 60
        rc, out, _ = self._run_cli([
            "triage", "add", "--report", rid, "--decision", "NEED_INFO", "--summary", "缺少复现步骤",
        ])
        self.assertEqual(rc, 0)
        self.assertIn("已记录", out)

        rc, out, _ = self._run_cli(["triage", "list", "--limit", "1", "--json"])
        self.assertEqual(rc, 0)
        latest = json.loads(out)
        self.assertEqual(len(latest), 1)
        self.assertEqual(latest[0]["decision"], "NEED_INFO")

        # 紧接着再提交一次完全相同的最新裁决，才幂等跳过
        self.t += 60
        rc, out, _ = self._run_cli([
            "triage", "add", "--report", rid, "--decision", "NEED_INFO", "--summary", "缺少复现步骤",
        ])
        self.assertEqual(rc, 0)
        self.assertIn("已存在相同分诊记录", out)

    def test_triage_validation_errors(self):
        bad_argvs = [
            # 缺少 --report / --ext-issue
            ["triage", "add", "--decision", "NEED_INFO", "--summary", "缺少来源"],
            # 同时传 --report 和 --ext-issue
            ["triage", "add", "--report", "R-" + "b" * 32, "--ext-issue", "12", "--decision", "NEED_INFO", "--summary", "冲突"],
            # 非法裁决
            ["triage", "add", "--ext-issue", "12", "--decision", "UNKNOWN", "--summary", "非法"],
            # 空摘要
            ["triage", "add", "--ext-issue", "12", "--decision", "NEED_INFO", "--summary", "   "],
            # 非正整数单号
            ["triage", "add", "--ext-issue", "0", "--decision", "NEED_INFO", "--summary", "零号"],
            ["triage", "add", "--ext-issue", "12", "--issue", "-1", "--decision", "DUPLICATE", "--summary", "负号"],
            # 空白关键词
            ["triage", "find", "   "],
        ]
        for argv in bad_argvs:
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                with self.assertRaises(SystemExit) as cm:
                    IW.main(argv)
            self.assertNotEqual(cm.exception.code, 0, argv)

    def test_state_append_row_without_keep_does_not_prune(self):
        from labmon import state
        p = Path(self.tmp.name) / "issue_watch" / "triage.jsonl"
        state.append_row(p, {"ts": 100, "summary": "old"})
        state.append_row(p, {"ts": 2000000000, "summary": "new"})
        rows = state.load_rows(p)
        self.assertEqual([r["summary"] for r in rows], ["old", "new"])

    def test_issue_templates_have_boundary_and_needs_triage(self):
        tpl_dir = Path(__file__).resolve().parent.parent / ".github" / "ISSUE_TEMPLATE"
        for name in ("bug.yml", "feature.yml", "from-experiment.yml"):
            text = (tpl_dir / name).read_text(encoding="utf-8")
            self.assertIn("needs-triage", text, name)
            self.assertIn("职责边界", text, name)
            self.assertIn("算力调度", text, name)


if __name__ == "__main__":
    unittest.main()

"""Windows 非 UTF-8 默认编码回归、全仓 AST 编码静态守卫与 report --at 纯日期解析单测（#854）。"""
from __future__ import annotations

import ast
import contextlib
import datetime as dt
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import labmon.__main__ as M
import labmon.collect as CL
import labmon.config as K
import labmon.projsync as PS


REPO = Path(__file__).resolve().parent.parent
LABMON_DIR = REPO / "labmon"

# 仅豁免“确属纯跨进程文件锁、且路径变量名不含 lock 字样”的 open()（精准到文件与上下文表达式）
_LOCK_OPEN_WHITELIST: frozenset[tuple[str, str]] = frozenset({
    ("labmon/labmon_agent.py", "open(self._path, 'a+')"),
    ("labmon/worker/ops.py", "open(self._path, 'a+')"),
})


def _is_proc_expr(expr: str) -> bool:
    return "/proc/" in expr or "PROC" in expr


def _is_lock_expr(expr: str) -> bool:
    low = expr.lower()
    return ".lock" in low or "'lock'" in low or '"lock"' in low


def _is_non_text_file_open(node: ast.Call) -> bool:
    """过滤非文本文件 I/O 调用（tarfile.open、os.open、HTTP opener.open、collect.write_text）。"""
    func = node.func
    if not isinstance(func, ast.Attribute):
        return False
    attr = func.attr
    owner = ast.unparse(func.value)
    if attr == "write_text" and owner == "C":
        return True
    if attr == "open":
        if owner in ("tarfile", "os"):
            return True
        # urllib OpenerDirector.open（如 opener(...).open(req, ...)、self._opener.open(...)、self.http.open(...)）
        if "opener" in owner.lower() or owner.endswith(".http"):
            return True
    return False


def _has_explicit_encoding(node: ast.Call, is_builtin_open: bool) -> bool:
    if any(k.arg == "encoding" for k in node.keywords):
        return True
    # builtin open(file, mode, buffering, encoding, ...) -> >= 4 positional args
    # Path.open(mode, buffering, encoding, ...) -> >= 3 positional args
    return len(node.args) >= (4 if is_builtin_open else 3)


def _is_binary_mode(node: ast.Call, is_builtin_open: bool) -> bool:
    mode_node = next((k.value for k in node.keywords if k.arg == "mode"), None)
    if mode_node is None:
        idx = 1 if is_builtin_open else 0
        if len(node.args) > idx:
            mode_node = node.args[idx]
    if isinstance(mode_node, ast.Constant) and isinstance(mode_node.value, str):
        return "b" in mode_node.value
    return False


class TestUtf8EncodingGuard(unittest.TestCase):
    """全仓 AST 静态守卫：禁止 labmon/ 下新增未显式指定 encoding 的文本文件读写。"""

    def test_labmon_no_unencoded_text_io(self) -> None:
        violations: list[str] = []
        used_whitelist: set[tuple[str, str]] = set()
        for py_file in sorted(LABMON_DIR.rglob("*.py")):
            rel = py_file.relative_to(REPO).as_posix()
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=rel)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                is_builtin_open = isinstance(func, ast.Name) and func.id == "open"
                is_method = isinstance(func, ast.Attribute) and func.attr in ("read_text", "write_text", "open")
                if not (is_builtin_open or is_method):
                    continue
                if is_method and _is_non_text_file_open(node):
                    continue
                if _has_explicit_encoding(node, is_builtin_open):
                    continue
                if (is_builtin_open or (isinstance(func, ast.Attribute) and func.attr == "open")) and _is_binary_mode(node, is_builtin_open):
                    continue
                call_src = ast.unparse(node)
                # /proc/*（Linux procfs）与纯锁文件（无文本内容读写）豁免
                target_expr = ast.unparse(node.args[0]) if is_builtin_open and node.args else ast.unparse(func.value)
                if _is_proc_expr(target_expr):
                    continue
                if (is_builtin_open or (isinstance(func, ast.Attribute) and func.attr == "open")) and _is_lock_expr(target_expr):
                    continue
                key = (rel, call_src)
                if key in _LOCK_OPEN_WHITELIST:
                    used_whitelist.add(key)
                    continue
                violations.append(f"{rel}:{node.lineno}: {call_src}")

        self.assertEqual(
            violations,
            [],
            "发现未显式指定 encoding=\"utf-8\" 的文本读写调用，在 Windows GBK 环境下会导致 UnicodeDecodeError：\n" + "\n".join(violations),
        )
        # 防止白名单残留已删除或已修改的过期条目
        self.assertEqual(used_whitelist, _LOCK_OPEN_WHITELIST, "编码守卫白名单存在已失效条目，请及时清理")


@contextlib.contextmanager
def _force_gbk_default_encoding():
    """模拟 Windows 中文系统默认 locale 为 GBK（cp936）：任何未显式传 encoding 的文本读写强制按 GBK 执行。"""
    orig_read_text = Path.read_text
    orig_write_text = Path.write_text

    def gbk_read_text(self: Path, encoding=None, errors=None, newline=None):
        enc = "gbk" if encoding is None else encoding
        kwargs = {"encoding": enc, "errors": errors}
        if newline is not None:
            kwargs["newline"] = newline
        return orig_read_text(self, **kwargs)

    def gbk_write_text(self: Path, data: str, encoding=None, errors=None, newline=None):
        enc = "gbk" if encoding is None else encoding
        return orig_write_text(self, data, encoding=enc, errors=errors, newline=newline)

    with mock.patch.object(Path, "read_text", gbk_read_text), mock.patch.object(Path, "write_text", gbk_write_text):
        yield


class TestNonUtf8DefaultLocale(unittest.TestCase):
    """在模拟 Windows GBK 默认编码下，验证读取含 UTF-8 中文的 monitor.toml 与 done_when 不会触发 UnicodeDecodeError。"""

    SAMPLE_TOML = (
        "# 中文注释：用于复现 Windows GBK 解码崩溃的 UTF-8 配置\n"
        'id = "win-utf8-demo"\n'
        'title = "中文实验项目"\n'
        '[[groups]]\n'
        'id = "A"\n'
        'prefix = "a_"\n'
        '[groups.done_when]\n'
        'file = "done.txt"\n'
        'pattern = "训练完成"\n'
    )
    SAMPLE_DONE = "# 状态记录：本轮训练完成（中文 UTF-8 内容）\n"

    def test_sample_triggers_gbk_decode_error_without_utf8(self) -> None:
        """先确认测试夹具本身在裸 GBK 解码下必抛 UnicodeDecodeError，确保回归测试有效。"""
        with self.assertRaises(UnicodeDecodeError):
            self.SAMPLE_TOML.encode("utf-8").decode("gbk")
        with self.assertRaises(UnicodeDecodeError):
            self.SAMPLE_DONE.encode("utf-8").decode("gbk")

    def test_projsync_and_cmd_check_read_utf8_under_gbk_default(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = root / "monitor.toml"
            done = root / "done.txt"
            cfg.write_bytes(self.SAMPLE_TOML.encode("utf-8"))
            done.write_bytes(self.SAMPLE_DONE.encode("utf-8"))

            with _force_gbk_default_encoding():
                # 裸 read_text 必崩
                with self.assertRaises(UnicodeDecodeError):
                    cfg.read_text()

                # 1) projsync.status / _local 读取含中文 UTF-8 的 monitor.toml 与 done_when 文件
                with mock.patch.object(PS, "_get", return_value=None):
                    st = PS.status(cfg)
                self.assertEqual(st["id"], "win-utf8-demo")
                self.assertEqual(st["state"], "unregistered")
                local_files = PS._local(st["cfg"])
                self.assertEqual(local_files.get("done.txt"), self.SAMPLE_DONE)

                # 2) projsync.push 在 GBK 默认编码下正常推送并写 .labmon/.gitignore
                pushed: dict = {}

                def fake_put(pid, text, files, base, patience=0, admin=False):
                    pushed.update(pid=pid, text=text, files=files)
                    return {"ver": "v1", "created": True, "archived": False, "changed": []}

                with mock.patch.object(PS, "_put", side_effect=fake_put):
                    msg = PS.push(cfg)
                self.assertIn("win-utf8-demo", msg)
                self.assertEqual(pushed["text"], self.SAMPLE_TOML)
                self.assertEqual(pushed["files"].get("done.txt"), self.SAMPLE_DONE)

                # 3) cmd_check 读取含中文 UTF-8 的 monitor.toml 并提交校验
                sent: dict = {}

                def fake_call(method, path, body=None, **kw):
                    sent.update(method=method, path=path, body=body)
                    return {"id": "win-utf8-demo", "title": "中文实验项目", "hosts": [], "queues": [], "notes": []}

                buf = io.StringIO()
                with mock.patch.object(M.client, "call", side_effect=fake_call), \
                     mock.patch.object(PS, "status", return_value={"state": "same", "id": "win-utf8-demo"}), \
                     contextlib.redirect_stdout(buf):
                    rc = M.cmd_check(str(cfg))
                self.assertEqual(rc, 0)
                self.assertEqual(sent["body"]["text"], self.SAMPLE_TOML)

                # 4) 经真实上游 config.load() 构造 cfg，再由 collect._groups 读取含中文 UTF-8 的 done_when 文件并判为“完成”
                snap = {"jobs": [], "groups": []}
                CL._groups(K.load(cfg), snap, {}, {})
                self.assertEqual(snap["groups"][0]["status"], "完成")


class TestParseTimeDayEndAndReportAt(unittest.TestCase):
    """验证 parse_time(..., day_end=...) 与 labmon report --at 纯日期解析语义（#854）。"""

    def test_parse_time_day_end_true_and_false(self) -> None:
        now = dt.datetime(2026, 12, 7, 15, 30, 0).timestamp()

        # 既有到期日语义（day_end=True 缺省）保持 23:59:59 零变动
        self.assertEqual(K.parse_time("2026-12-07", t=now), dt.datetime(2026, 12, 7, 23, 59, 59).timestamp())
        self.assertEqual(K.parse_time("12-07", t=now), dt.datetime(2026, 12, 7, 23, 59, 59).timestamp())

        # day_end=False：纯日期按当天 00:00:00 解析
        self.assertEqual(K.parse_time("2026-12-07", t=now, day_end=False), dt.datetime(2026, 12, 7, 0, 0, 0).timestamp())
        self.assertEqual(K.parse_time("12-07", t=now, day_end=False), dt.datetime(2026, 12, 7, 0, 0, 0).timestamp())

        # 跨年场景：年初写去年底纯日期仍按去年 00:00:00
        jan1 = dt.datetime(2026, 1, 1, 10, 0, 0).timestamp()
        self.assertEqual(K.parse_time("12-31", t=jan1, day_end=False), dt.datetime(2025, 12, 31, 0, 0, 0).timestamp())

        # 带时分或相对时间（今天 / HH:MM）不受 day_end 影响
        self.assertEqual(K.parse_time("12-07 09:15", t=now, day_end=False), dt.datetime(2026, 12, 7, 9, 15, 0).timestamp())
        self.assertEqual(K.parse_time("今天 09:15", t=now, rel=True, day_end=False), dt.datetime(2026, 12, 7, 9, 15, 0).timestamp())
        self.assertEqual(K.parse_time("09:15", t=now, rel=True, day_end=False), dt.datetime(2026, 12, 7, 9, 15, 0).timestamp())

    def test_cmd_report_at_today_date_only_not_future(self) -> None:
        today = dt.datetime.now()
        md = today.strftime("%m-%d")
        ymd = today.strftime("%Y-%m-%d")
        day_start = dt.datetime(today.year, today.month, today.day, 0, 0, 0).timestamp()

        for arg in (md, ymd):
            captured: dict = {}

            def fake_run(method, path, body=None, **kw):
                captured.update(method=method, path=path, body=body)
                return 0

            with tempfile.TemporaryDirectory() as td:
                orig_cwd = os.getcwd()
                try:
                    os.chdir(td)
                    with mock.patch.object(M.client, "run", side_effect=fake_run):
                        rc = M.cmd_report(["测试现象", "--evidence", "日志片段", "--at", arg])
                finally:
                    os.chdir(orig_cwd)
            self.assertEqual(rc, 0)
            self.assertEqual(captured["path"], "/api/report")
            occ = captured["body"]["occurred"]
            self.assertEqual(occ, day_start)
            # 满足 /api/report 服务端校验：occurred <= now + 300
            self.assertLessEqual(occ, dt.datetime.now().timestamp() + 300)

    def test_cmd_report_at_with_hhmm_preserved(self) -> None:
        today = dt.datetime.now()
        md_hm = f"{today.strftime('%m-%d')} 08:20"
        expected = dt.datetime(today.year, today.month, today.day, 8, 20, 0).timestamp()
        captured: dict = {}

        def fake_run(method, path, body=None, **kw):
            captured.update(body=body)
            return 0

        with tempfile.TemporaryDirectory() as td:
            orig_cwd = os.getcwd()
            try:
                os.chdir(td)
                with mock.patch.object(M.client, "run", side_effect=fake_run):
                    rc = M.cmd_report(["测试现象", "--evidence", "日志片段", "--at", md_hm])
            finally:
                os.chdir(orig_cwd)
        self.assertEqual(rc, 0)
        self.assertEqual(captured["body"]["occurred"], expected)


if __name__ == "__main__":
    unittest.main()

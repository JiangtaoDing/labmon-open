"""主机能力模型防回退棘轮测试与工作流契约校验（#690 U1 / #704）。

- 逐文件统计 labmon/ 下非注释/非文档字符串代码行里 6 个旧谓词模式的出现次数：
  `is_standalone(`、`is_agent(`、`.get("ephemeral")`、`h.ephemeral`、`member_auto`、`isColabHost`；
- 基线存在 tests/caps_ratchet.json，只许降不许升（未入表文件基线视为 0）；
- 白名单仅含 labmon/config.py、labmon/caps.py、labmon/link.py；
- 校验 docs/concepts.md、AGENTS.md、.github/pull_request_template.md、docs/workflow.html、README.md 静态契约。
"""
from __future__ import annotations

import ast
import io
import json
import re
import tokenize
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BASELINE_PATH = Path(__file__).resolve().parent / "caps_ratchet.json"

WHITELIST: frozenset[str] = frozenset({
    "labmon/config.py",
    "labmon/caps.py",
    "labmon/link.py",
})

PATTERNS: dict[str, re.Pattern[str]] = {
    "is_standalone(": re.compile(r"\bis_standalone\("),
    "is_agent(": re.compile(r"\bis_agent\("),
    '.get("ephemeral")': re.compile(r"""\.get\(\s*["']ephemeral["']"""),
    "h.ephemeral": re.compile(r"\b[A-Za-z_]\w*\.ephemeral\b"),
    "member_auto": re.compile(r"\bmember_auto\b"),
    "isColabHost": re.compile(r"\bisColabHost\b"),
}


def _py_code_lines(src: str) -> list[str]:
    """剥离 Python 注释与模块/类/函数 docstring，保留真实代码行（供棘轮统计）。"""
    doc_lines: set[int] = set()
    try:
        tree = ast.parse(src)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.body and isinstance(node.body[0], ast.Expr):
                    val = node.body[0].value
                    if isinstance(val, ast.Constant) and isinstance(val.value, str):
                        end = getattr(node.body[0], "end_lineno", node.body[0].lineno)
                        doc_lines.update(range(node.body[0].lineno, end + 1))
    except SyntaxError:
        pass

    comment_col: dict[int, int] = {}
    try:
        for tok in tokenize.generate_tokens(io.StringIO(src).readline):
            if tok.type == tokenize.COMMENT:
                lineno, col = tok.start
                if lineno not in comment_col or col < comment_col[lineno]:
                    comment_col[lineno] = col
    except tokenize.TokenError:
        pass

    out: list[str] = []
    for idx, line in enumerate(src.splitlines(), start=1):
        if idx in doc_lines:
            continue
        if idx in comment_col:
            line = line[:comment_col[idx]]
        if line.strip():
            out.append(line)
    return out


def _strip_js_html_comments(src: str, *, is_html: bool = False) -> str:
    """剥离 JS/HTML 注释（保留字符串字面量与换行），避免注释里的示例文本误报。"""
    if is_html:
        src = re.sub(r"<!--.*?-->", lambda m: "\n" * m.group(0).count("\n"), src, flags=re.S)
    out: list[str] = []
    i, n = 0, len(src)
    quote: str | None = None
    while i < n:
        ch = src[i]
        nxt = src[i + 1] if i + 1 < n else ""
        if quote is not None:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(nxt)
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "/" and nxt == "/":
            while i < n and src[i] != "\n":
                i += 1
            continue
        if ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (src[i] == "*" and src[i + 1] == "/"):
                if src[i] == "\n":
                    out.append("\n")
                i += 1
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def count_in_text(src: str, suffix: str) -> dict[str, int]:
    """统计单份源码中各旧谓词模式的出现次数（忽略注释与 Python docstring）。"""
    if suffix == ".py":
        lines = _py_code_lines(src)
    else:
        cleaned = _strip_js_html_comments(src, is_html=(suffix == ".html"))
        lines = [ln for ln in cleaned.splitlines() if ln.strip()]
    counts: dict[str, int] = {}
    for ln in lines:
        for key, rx in PATTERNS.items():
            hits = len(rx.findall(ln))
            if hits:
                counts[key] = counts.get(key, 0) + hits
    return counts


def scan_repo(root: Path = ROOT) -> dict[str, dict[str, int]]:
    """扫描 labmon/ 下所有非白名单 .py / .js / .html 文件的旧谓词计数。"""
    pkg = root / "labmon"
    result: dict[str, dict[str, int]] = {}
    for p in sorted(pkg.rglob("*")):
        if not p.is_file() or p.suffix not in (".py", ".js", ".html"):
            continue
        rel = p.relative_to(root).as_posix()
        if rel in WHITELIST:
            continue
        counts = count_in_text(p.read_text(encoding="utf-8"), p.suffix)
        if counts:
            result[rel] = {k: counts[k] for k in sorted(counts)}
    return result


def check_ratchet(actual: dict[str, dict[str, int]], baseline: dict[str, dict[str, int]]) -> list[str]:
    """比较实际计数与基线，返回所有超限项（actual > baseline）的错误说明。"""
    errors: list[str] = []
    for rel in sorted(set(actual) | set(baseline)):
        if rel in WHITELIST:
            continue
        act_f = actual.get(rel, {})
        base_f = baseline.get(rel, {})
        for key in sorted(set(act_f) | set(base_f)):
            a = int(act_f.get(key, 0))
            b = int(base_f.get(key, 0))
            if a > b:
                errors.append(
                    f"{rel}: 模式 {key!r} 出现 {a} 次，超过棘轮基线 {b} 次"
                    "（请改用 labmon.caps.host_caps / caps_of_entry / supports）"
                )
    return errors


class CapsRatchetTest(unittest.TestCase):
    """防回退棘轮与工作流静态契约校验。"""

    def test_baseline_schema_valid(self):
        raw = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
        self.assertIsInstance(raw, dict)
        files = raw.get("files")
        self.assertIsInstance(files, dict, "caps_ratchet.json 缺少 files 字典")
        for rel, counts in files.items():
            self.assertNotIn(rel, WHITELIST, f"白名单文件不应出现在基线中：{rel}")
            self.assertTrue((ROOT / rel).is_file(), f"基线中引用的文件不存在：{rel}")
            self.assertIsInstance(counts, dict)
            for key, val in counts.items():
                self.assertIn(key, PATTERNS, f"未知模式键：{key}")
                self.assertIsInstance(val, int)
                self.assertGreaterEqual(val, 0)

    def test_ratchet_no_regressions(self):
        baseline = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))["files"]
        actual = scan_repo(ROOT)
        errors = check_ratchet(actual, baseline)
        self.assertEqual(
            errors,
            [],
            "检测到新增旧主机类别条件判断（违反 #690 U1 棘轮红线）：\n  - " + "\n  - ".join(errors),
        )

    def test_ratchet_scanner_semantics(self):
        # 1. Python 注释与 docstring 不应触发计数，真实代码行必须触发
        py_src = '''"""文档里提到 is_standalone(h) 与 member_auto 不算数。"""

def f(h):
    """docstring: is_agent(h) h.get("ephemeral")"""
    # 注释里的 is_standalone(h) 与 member_auto 不算数
    if is_standalone(h) and not is_agent(h):  # 行尾注释里的 is_standalone(h) 也不算数
        return h.get("ephemeral") or h.get("member_auto")
    return False
'''
        c_py = count_in_text(py_src, ".py")
        self.assertEqual(
            c_py,
            {
                "is_standalone(": 1,
                "is_agent(": 1,
                '.get("ephemeral")': 1,
                "member_auto": 1,
            },
        )

        # 2. JS 注释与 HTML 注释不应触发计数，真实 JS 表达式必须触发
        js_src = '''
// 注释里的 h.ephemeral 和 isColabHost 不算数
/* 块注释
   x.ephemeral isColabHost(h)
*/
const url = "https://example.test/a";
if (h.ephemeral && isColabHost(h) && !cur.member_auto) {
  return x.ephemeral;
}
'''
        c_js = count_in_text(js_src, ".js")
        self.assertEqual(c_js, {"h.ephemeral": 2, "isColabHost": 1, "member_auto": 1})

        html_src = '<!-- h.ephemeral isColabHost --><script>if (h.ephemeral) isColabHost(h);</script>'
        c_html = count_in_text(html_src, ".html")
        self.assertEqual(c_html, {"h.ephemeral": 1, "isColabHost": 1})

        # 3. 升高必败、降低通过、未入表文件新增必败、白名单豁免
        base = {"labmon/foo.py": {"is_standalone(": 2}}
        self.assertEqual(check_ratchet({"labmon/foo.py": {"is_standalone(": 1}}, base), [])
        self.assertEqual(check_ratchet({"labmon/foo.py": {"is_standalone(": 2}}, base), [])
        self.assertTrue(check_ratchet({"labmon/foo.py": {"is_standalone(": 3}}, base))
        self.assertTrue(check_ratchet({"labmon/new_file.py": {"is_agent(": 1}}, base))
        self.assertEqual(check_ratchet({"labmon/caps.py": {"is_standalone(": 99}}, base), [])

    def test_workflow_and_concepts_contract(self):
        """校验 Q8 工作流红线与 docs/concepts.md 唯一实现表登记同步。"""
        concepts = (ROOT / "docs" / "concepts.md").read_text(encoding="utf-8")
        for sym in ("labmon/caps.py", "host_caps", "caps_of_entry", "FEATURE_NEEDS", "supports", "host_tags", "CAP_PROFILES"):
            self.assertIn(sym, concepts, f"docs/concepts.md 未登记 {sym}")

        for rel in ("AGENTS.md", ".github/pull_request_template.md", "docs/workflow.html"):
            txt = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn("FEATURE_NEEDS", txt, f"{rel} 缺少 FEATURE_NEEDS 核对要求（#690 Q8）")
            self.assertIn("test_caps_ratchet.py", txt, f"{rel} 缺少 test_caps_ratchet.py 棘轮核对要求")

        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("labmon/caps.py", readme, "README.md 模块列表未登记 labmon/caps.py")


if __name__ == "__main__":
    unittest.main()

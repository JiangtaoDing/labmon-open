"""两个页面（overview.html、page.html）的渲染测试：用 collect.write_page 渲染，抽出脚本编译，再在 node 里装进最小 DOM 桩按路由渲染并断言。

快照由 tests/pages/snapshots.py 构造（正常、恶意字符串、字段大量缺省），DOM 桩在 tests/pages/dom.js，断言在 tests/pages/check.js：
node 只起一个进程，所有断言跑完后把结果以 JSON 回给这里，按分组落到各个测试方法（subTest 是每条断言）。
没有 node 时整组跳过。
"""
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HERE = os.path.join(ROOT, "tests")
os.environ.setdefault("LABMON_NO_NOTIFY", "1")
os.environ.setdefault("LABMON_NO_KEYCHAIN", "1")
os.environ.setdefault("LABMON_LAN", "on")
os.environ.setdefault("LABMON_HOSTS", os.path.join(HERE, "_no_user_hosts.toml"))
for p in (ROOT, HERE):
    if p not in sys.path:
        sys.path.insert(0, p)

from labmon import collect as C  # noqa: E402
from pages import preview  # noqa: E402
from pages import snapshots as S  # noqa: E402

NODE = shutil.which("node")
SCRIPT = re.compile(r"<script>(.*?)</script>", re.S)


class PagesTest(unittest.TestCase):
    """渲染一次、node 跑一次，结果按分组分到各测试方法。"""

    @classmethod
    def setUpClass(cls):
        if not NODE:
            raise unittest.SkipTest("没有 node，页面的行为测试跳过")
        t0 = time.time()
        cls.tmp = tempfile.TemporaryDirectory()
        w = cls.tmp.name
        # 用恶意快照渲染：数据里带 </script> 与 <!--，页面必须仍只有一个 <script>；脚本本身与数据无关（第一行 let D 由桩替换）
        C.write_page("overview.html", S.overview_evil(), Path(w, "overview.html"), title="调度总览")
        C.write_page("page.html", S.project_evil(), Path(w, "page.html"), title="题" + S.BAD)
        cls.html = {}
        for name in ("overview", "page"):
            with open(os.path.join(w, name + ".html"), encoding="utf-8") as f:
                cls.html[name] = f.read()
            m = SCRIPT.findall(cls.html[name])
            if len(m) != 1:
                raise AssertionError(f"{name}.html 渲染后有 {len(m)} 个 <script>，应是 1 个")
            with open(os.path.join(w, name + ".js"), "w", encoding="utf-8") as f:
                f.write(m[0])
        with open(os.path.join(w, "login.html"), "w", encoding="utf-8") as f:          # 登录页（#160）：数据由看板服务填，这里只要脚本
            f.write(C.render_page("login.html", {"empty": False, "entry": "lan", "entry_name": "内网入口", "next": "", "pw_min": 8, "lock_min": 15, "fails": 5}))
        with open(os.path.join(w, "login.html"), encoding="utf-8") as f:
            m = SCRIPT.findall(f.read())
        with open(os.path.join(w, "login.js"), "w", encoding="utf-8") as f:
            f.write(m[0])
        for name, fn in {**S.ALL, **S.EXTRA}.items():
            with open(os.path.join(w, name + ".json"), "w", encoding="utf-8") as f:
                json.dump(fn(), f, ensure_ascii=False)
        r = subprocess.run([NODE, os.path.join(HERE, "pages", "check.js"), w], capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            raise AssertionError(f"check.js 跑挂了（返回 {r.returncode}）：\n{r.stderr[-3000:]}")
        cls.results = json.loads(r.stdout)
        cls.elapsed = time.time() - t0

    @classmethod
    def tearDownClass(cls):
        if getattr(cls, "tmp", None):
            cls.tmp.cleanup()

    def _group(self, g):
        rows = [x for x in self.results if x["g"] == g]
        self.assertTrue(rows, f"check.js 没有分组 {g} 的结果")
        for x in rows:
            with self.subTest(x["n"]):
                self.assertTrue(x["ok"], x.get("d"))

    def _one(self, g, n):
        x = next((x for x in self.results if x["g"] == g and x["n"] == n), None)
        self.assertIsNotNone(x, f"check.js 没有 {g} / {n}")
        self.assertTrue(x["ok"], x.get("d"))

    # ---- 渲染（Python 侧） ----
    def _page_sources(self):
        pkg = Path(ROOT, "labmon")
        js = sorted(p.relative_to(pkg).as_posix() for p in (pkg / "overview_js").glob("*.js"))
        return ["overview.html", "page.html", "login.html", "common.js", *js]

    def test_write_page_escapes_data_and_title(self):
        """数据里的 < 转成 \\u003c、标题转义：恶意字符串进不了页面结构。"""
        for name, h in self.html.items():                                   # 只有一个 <script>：check.js 的 syntax 组数过
            self.assertNotIn("<i id=x>", h, name)
            self.assertNotIn("<!--<script>", h, name)
            self.assertNotIn("/*__DATA__*/null", h, name)
            self.assertNotRegex(h, r"/\*__(?:COMMON|JS:[^*]+)__\*/", name)
            self.assertNotRegex(h, r"<script\b[^>]*\bsrc=", name)
        self.assertTrue("<title>题&lt;i id=x&gt;" in self.html["page"], "项目页标题没转义")   # 工作台的 <title> 是固定的，write_page 只换项目页的

    def test_external_assets_render_and_offline_inline_unchanged(self):
        """#460：HTTP 模式按相对前缀拆出带哈希静态 JS/CSS 且数据里的占位符不被误替换；file:// 默认模式保持单文件内联。"""
        assets = C.static_assets()
        common_js = next(k for k in assets if k.startswith("common.") and k.endswith(".js"))
        ov_js = next(k for k in assets if k.startswith("overview.") and k.endswith(".js"))
        ov_css = next(k for k in assets if k.startswith("overview.") and k.endswith(".css"))
        pg_js = next(k for k in assets if k.startswith("page.") and k.endswith(".js"))
        pg_css = next(k for k in assets if k.startswith("page.") and k.endswith(".css"))
        sentinel = "__LABMON_ASSET_PREFIX__keep"
        ov_ext = C.render_page("overview.html", {**S.overview(), "sentinel": sentinel}, asset_prefix="assets/")
        pg_ext = C.render_page("page.html", {**S.project(), "sentinel": sentinel}, title="项目页", asset_prefix="../../assets/")
        self.assertIn(f'href="assets/{ov_css}"', ov_ext)
        self.assertIn(f'src="assets/{common_js}"', ov_ext)
        self.assertIn(f'src="assets/{ov_js}"', ov_ext)
        self.assertIn(sentinel, ov_ext)
        self.assertIn(f'href="../../assets/{pg_css}"', pg_ext)
        self.assertIn(f'src="../../assets/{common_js}"', pg_ext)
        self.assertIn(f'src="../../assets/{pg_js}"', pg_ext)
        self.assertIn(sentinel, pg_ext)
        self.assertLess(len(ov_ext), len(self.html["overview"]) // 3)
        self.assertLess(len(pg_ext), len(self.html["page"]) // 2)
        # #519：<head> 预加载顺序（CSS + defer JS 均在 </head> 与 application/json DATA 之前）+ 紧凑 JSON
        for label, html, css_n, js_n in (
            ("overview", ov_ext, f"assets/{ov_css}", f"assets/{ov_js}"),
            ("page", pg_ext, f"../../assets/{pg_css}", f"../../assets/{pg_js}"),
        ):
            head_end = html.index("</head>")
            data_pos = html.index('<script id="labmon-data" type="application/json">')
            css_pos = html.index(f'href="{css_n}"')
            c_pos = html.index(f'src="{css_n.rsplit("/", 1)[0]}/{common_js}" defer')
            j_pos = html.index(f'src="{js_n}" defer')
            self.assertTrue(css_pos < c_pos < j_pos < head_end < data_pos, f"{label} <head> 预加载顺序不对")
            self.assertIn('JSON.parse(document.getElementById("labmon-data").textContent)', html)
        # #519：HTTP 拆分模式 fill(..., compact=True) 输出紧凑 JSON（无冗余空格）且 login.html 保持内联并复用内存模板缓存
        compact = C.fill("/*__DATA__*/null", "DATA", {"a": 1, "b": ["x", "<tag>"]}, compact=True)
        self.assertEqual(compact, '{"a":1,"b":["x","\\u003ctag>"]}')
        self.assertIn(f'"sentinel":"{sentinel}"', ov_ext)
        self.assertNotIn("login.", " ".join(assets))
        lg1 = C._inline_template("login.html")
        lg2 = C._inline_template("login.html")
        self.assertIs(lg1, lg2)

    def test_overview_js_split_and_inlining(self):
        """#168 第 3 步：overview_js/*.js 全部内联进 overview.html、可单独通过语法检查，且数据里的占位符不被二次展开。"""
        pkg = Path(ROOT, "labmon")
        ov_tpl = (pkg / "overview.html").read_text(encoding="utf-8")
        js_files = sorted((pkg / "overview_js").glob("*.js"))
        self.assertTrue(js_files, "labmon/overview_js 下没有拆出的脚本")
        for p in js_files:
            rel = p.relative_to(pkg).as_posix()
            self.assertIn(f"/*__JS:{rel}__*/", ov_tpl, f"overview.html 漏内联 {rel}")
            r = subprocess.run([NODE, "--check", str(p)], capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, f"{rel} 语法错误：\n{r.stderr}")
        # 数据里带 /*__JS:common.js__*/ 时不能触发内联（_inline_js 先于 fill 执行）
        sentinel = "/*__JS:common.js__*/"
        rendered = C.render_page("login.html", {"empty": False, "entry": "lan", "entry_name": sentinel, "next": "", "pw_min": 8, "lock_min": 15, "fails": 5})
        self.assertIn(json.dumps(sentinel), rendered)
        # 路径越界或不存在的脚本立即报错
        for bad in ("/*__JS:../tests/pages/dom.js__*/", "/*__JS:overview_js/missing.js__*/"):
            with self.assertRaises(FileNotFoundError, msg=bad):
                C._inline_js(bad)

    def test_snapshots_have_no_real_names(self):
        """构造的快照里只许假名：没有真实网段、真人名字、真作业名。"""
        blob = json.dumps([fn() for fn in {**S.ALL, **S.EXTRA}.values()], ensure_ascii=False)
        self.assertNotRegex(blob, r"10\.12\.\d+\.\d+")
        for s in ("ME", "OWNER", "srv-a", "srv-b", "proj-a", "proj-b"):
            self.assertIn(s, blob)

    def test_posts_go_through_post_json(self):
        """页面上的写请求都经 common.js 的 postJSON（带 JSON 类型；看板只认 application/json 的 POST，漏了的那个按钮会被拒，#158）：
        模板里不另写 POST 的 fetch，也不用 XMLHttpRequest、sendBeacon 发请求。表单（登录页、账号详情，#160）只用来接回车与让口令管理认出来：
        提交由页面拦下改经 postJSON；都写 method="post"、不写 action，脚本没跑起来时浏览器自己提交也是表单类型的 POST（看板回 415），口令不会进地址栏。"""
        for f in self._page_sources():
            with open(os.path.join(ROOT, "labmon", f), encoding="utf-8") as fh:
                s = fh.read()
            self.assertEqual(len(re.findall(r"""method\s*:\s*["'`]post""", s, re.I)), int(f == "common.js"), f)
            self.assertNotRegex(s, r"XMLHttpRequest|sendBeacon", f)
            for m in re.finditer(r"<form\b[^>]*>", s):
                self.assertIn('method="post"', m[0], f)
                self.assertNotIn("action=", m[0], f)
            self.assertEqual(len(re.findall(r"<form\b", s)), {"overview_js/account.js": 2, "overview_js/fleetops.js": 1, "login.html": 1}.get(f, 0), f)
            if f == "common.js":
                self.assertRegex(s, r'const postJSON = \(url, body = \{\}, how\) => api\(url, \{method: "POST", headers: \{"Content-Type": "application/json"\}')
            # 请求都经 api（连不上时说人话、按需重试，#177）：模板里不另写 fetch；“看板服务连不上”的说法只在 common.js 的 netText
            self.assertEqual(len(re.findall(r"\bfetch\(", s)), int(f == "common.js"), f)
            self.assertEqual(s.count("看板服务连不上"), int(f == "common.js"), f)

    def test_urls_relative(self):
        """页面上的请求、链接与 iframe 都写相对地址（#165）：TX 的 nginx 把公网入口挂在 /<前缀>/ 下，以 / 开头的会跑出前缀。
        node 里的「路径前缀」那组按 /pfx/ 实际跑一遍；这里把模板里的写法全扫一遍，免得新加的按钮漏掉。"""
        for f in self._page_sources():
            with open(os.path.join(ROOT, "labmon", f), encoding="utf-8") as fh:
                s = fh.read()
            bad = re.findall(r"""\b(?:api|postJSON|fetch)\(\s*["'`]/|\b(?:href|src|action)\s*=\s*\\?["'`]/(?!/)|\.src\s*=\s*["'`]/|location(?:\.href)?\s*=\s*["'`]/""", s)
            self.assertEqual(bad, [], f)

    # ---- node 里的断言，按分组 ----
    def test_syntax(self):
        """抽出的脚本能编译（与 node --check 同一件事）、页面只有一个 <script>、k5 样式还在。"""
        self._group("syntax")

    def test_overview(self):
        """工作台：所有路由与记录卡渲染不报错、不漏 NaN/undefined；第 1、2 批修复的回归断言。"""
        self._group("overview")

    def test_escape(self):
        """恶意字符串：两个页面所有路由、抽屉、提示、日志末尾、时间线都转义。"""
        self._group("escape")

    def test_sparse(self):
        """字段大量缺省：worker 没部署、worker 停着、不在内网、组内与共享盘读不了、项目页探针失败与已归还。"""
        self._group("sparse")

    def test_project(self):
        """项目页：各块、GiB、KPI、任务明细的时刻与时长、hostBands、ovrOf、cached、刷新不冲掉选区、时间线范围。"""
        self._group("project")

    def test_compact(self):
        """大量小规模并行（Issue #69）：计划项多时完成的全收起，在跑的多时运行中按计划项分组、一个任务一行，可切回详细。"""
        self._group("compact")

    def test_gsq(self):
        """项目页「已完成 N 项」收起行的小方块（Issue #115）：每格自己的悬停、按跑完时刻排且与展开列表同序、多于上限只画最近的、点一格定位、触屏先看悬停。"""
        self._group("gsq")

    def test_timeline(self):
        """时间线的近景按现在前后的任务定宽（Issue #49）：高并行短任务放大、长尾不拉宽、暂时没实验取 24 小时（#85）、滞回、拖过不重算、窄屏。"""
        self._group("timeline")

    def test_manage(self):
        """项目的「管理」抽屉（Issue #93）：路由与顶栏按钮、主机与队列按登记分组（已归还、没读到、只显示、下一轮采集后显示）、调度可改（#121）、项目配置可在页面上改（#122）、转义与缺省。"""
        self._group("manage")

    def test_archive(self):
        """项目的归档与恢复（Issue #97）：管理抽屉的「归档」节（按 archive_block 置灰写原因、确认弹窗）、侧栏「已归档 N 个」与已归档的抽屉（恢复弹窗、回执）、转义。"""
        self._group("archive")

    def test_reg(self):
        """搬、移除队列登记与接上原来的项目（Issue #95）：主机页「队列」与抽屉的按钮、能搬去的主机、弹窗、接上卡的排序与默认勾选、转义、file:// 没有按钮。"""
        self._group("reg")

    def test_auth(self):
        """看板账号（Issue #160）：普通用户看不到组内服务器与写按钮、公网入口的管理员看不到平台操作按钮、「我的账号」「管理 → 账号」、会话失效回登录页、登录页。"""
        self._group("auth")

    def test_common(self):
        """第 4 批：悬停提示外壳、租期文字、主机短名、车道名、本机存储只在 common.js 一份（源码上两页同一行，行为上各一条）。"""
        self._group("common")

    def test_mobile_layout_and_overflow_guards(self):
        """移动端防溢出与首屏优先级回归（Issue #354）：全局 overflow-x: clip、.rchip 截断、所有表格包裹 .scroll、核心表格卡片化与主机表首屏顺序。"""
        self._group("mobile")

    def test_help(self):
        """看板两层内嵌使用说明（Issue #456）：问号微提示、#/help 抽屉、路由有效性与普通用户权限隔离。"""
        self._group("help")

    def test_help_source_contract(self):
        """#456 防过时静态契约：页面所有 helpTip(key) 引用与 help.js 字典双向匹配（零死 key、零孤儿 key），且登记进 docs/concepts.md 与 AGENTS.md。"""
        pkg = Path(ROOT, "labmon")
        help_src = (pkg / "overview_js" / "help.js").read_text(encoding="utf-8")
        m = re.search(r"const HELP_TIPS\s*=\s*\{(.*?)\n\};", help_src, re.S)
        self.assertIsNotNone(m, "help.js 缺少 HELP_TIPS 字典定义")
        defined = set(re.findall(r"^\s{2}([a-zA-Z0-9_]+)\s*:\s*\{", m.group(1), re.M))
        self.assertTrue(defined, "HELP_TIPS 不应为空")

        used = set()
        for p in sorted((pkg / "overview_js").glob("*.js")):
            if p.name == "help.js":
                continue
            src = p.read_text(encoding="utf-8")
            used.update(re.findall(r"""\bhelpTip\(\s*["']([a-zA-Z0-9_]+)["']\s*\)""", src))

        dead = sorted(used - defined)
        orphan = sorted(defined - used)
        self.assertEqual(dead, [], f"页面引用了未在 help.js 定义的微提示 key：{dead}")
        self.assertEqual(orphan, [], f"help.js 中存在未被页面引用的孤儿微提示 key：{orphan}")

        # 校验 HELP_TIPS 中的 deep 字段均指向有效的 HELP_DEEP_SPECS，且对应 sec/userSec 章节包含该展开块，
        # 同时校验全仓所有手写 data-help-go + data-help-deep 链接与目标章节匹配，且 help.js 不再跳新标签打开 intro.html（#769）
        dm = re.search(r"const HELP_DEEP_SPECS\s*=\s*\{(.*?)\n\};", help_src, re.S)
        self.assertIsNotNone(dm, "help.js 缺少 HELP_DEEP_SPECS 定义")
        deep_ids = set(re.findall(r"^\s{2}([a-zA-Z0-9_]+)\s*:\s*\{", dm.group(1), re.M))
        used_deeps = set(re.findall(r'\bdeep:\s*"([a-zA-Z0-9_]+)"', m.group(1)))
        self.assertEqual(sorted(used_deeps - deep_ids), [], f"HELP_TIPS.deep 引用了不存在的展开规格：{sorted(used_deeps - deep_ids)}")
        sec_deeps = {}
        sm = re.search(r"const HELP_SECTIONS\s*=\s*\[(.*?)\n\];", help_src, re.S)
        self.assertIsNotNone(sm, "help.js 缺少 HELP_SECTIONS 定义")
        for blk in re.split(r"\n  \{\n", sm.group(1)):
            im = re.search(r'^\s+id:\s*"([a-zA-Z0-9_]+)"', blk, re.M)
            if not im:
                continue
            dsm = re.search(r'\bdeeps:\s*\[([^\]]*)\]', blk)
            sec_deeps[im.group(1)] = set(re.findall(r'"([a-zA-Z0-9_]+)"', dsm.group(1))) if dsm else set()
        for tip_blk in re.split(r"\n  (?=[a-zA-Z0-9_]+\s*:\s*\{)", m.group(1)):
            km = re.match(r"\s*([a-zA-Z0-9_]+)\s*:\s*\{", tip_blk)
            dkm = re.search(r'\bdeep:\s*"([a-zA-Z0-9_]+)"', tip_blk)
            if not km or not dkm:
                continue
            dk = dkm.group(1)
            for field in ("sec", "userSec"):
                fm = re.search(rf'\b{field}:\s*"([a-zA-Z0-9_]+)"', tip_blk)
                if fm:
                    sid = fm.group(1)
                    self.assertTrue(
                        dk == "full" or dk in sec_deeps.get(sid, set()),
                        f"HELP_TIPS.{km.group(1)}.{field}={sid} 缺少对应的展开块 {dk}",
                    )
        for p in sorted((pkg / "overview_js").glob("*.js")):
            src = p.read_text(encoding="utf-8")
            for sid, dk in re.findall(r'data-help-go="([a-zA-Z0-9_]+)"[^>]*data-help-deep="([a-zA-Z0-9_]+)"', src):
                self.assertIn(sid, sec_deeps, f"{p.name} 的 data-help-go 指向不存在的章节：{sid}")
                self.assertTrue(
                    dk == "full" or dk in sec_deeps[sid],
                    f"{p.name} 的 data-help-go={sid} 缺少展开块 data-help-deep={dk}",
                )
        self.assertNotIn("helpIntroLink", help_src, "help.js 不得再保留跳出独立页面的 helpIntroLink")
        self.assertNotRegex(help_src, r'href="[^"]*intro\.html', "help.js 不得再生成跳去 intro.html 的外链")

        # 校验项目页 page.html 的 PAGE_HELP_TIPS 双向匹配（零死 key、零孤儿 key，#769）
        page_html = (pkg / "page.html").read_text(encoding="utf-8")
        pm = re.search(r"const PAGE_HELP_TIPS\s*=\s*\{(.*?)\n\};", page_html, re.S)
        self.assertIsNotNone(pm, "page.html 缺少 PAGE_HELP_TIPS 定义")
        p_defined = set(re.findall(r"^\s{2}([a-zA-Z0-9_]+)\s*:\s*\{", pm.group(1), re.M))
        p_used = set(re.findall(r"""\bhelpTip\(\s*["']([a-zA-Z0-9_]+)["']\s*\)""", page_html))
        self.assertEqual(sorted(p_used - p_defined), [], f"page.html 引用了未定义的微提示 key：{sorted(p_used - p_defined)}")
        self.assertEqual(sorted(p_defined - p_used), [], f"page.html 存在未引用的孤儿微提示 key：{sorted(p_defined - p_used)}")

        # 校验全仓所有 DH.help("...") 均命中 HELP_SECTIONS 有效章节（#757）
        sec_ids = set(re.findall(r'^\s+id:\s*"([a-zA-Z0-9_]+)"', help_src, re.M))
        dh_refs = set()
        for p in sorted((pkg / "overview_js").glob("*.js")):
            dh_refs.update(re.findall(r"""\bDH\.help\(\s*["']([a-zA-Z0-9_]+)["']\s*\)""", p.read_text(encoding="utf-8")))
        self.assertEqual(sorted(dh_refs - sec_ids), [], f"DH.help 引用了不存在的帮助章节：{sorted(dh_refs - sec_ids)}")

        # 校验 docs/intro.html 锚点完整且未内联进 overview.html / help.js（#757）
        intro_html = Path(ROOT, "docs", "intro.html").read_text(encoding="utf-8")
        intro_ids = set(re.findall(r'\bid="([^"]+)"', intro_html))
        intro_hrefs = set(re.findall(r'\bhref="#([^"]+)"', intro_html))
        self.assertIn("arch", intro_ids, "docs/intro.html 缺少 #arch 锚点")
        self.assertIn("algo", intro_ids, "docs/intro.html 缺少 #algo 锚点")
        self.assertIn("push-guide", intro_ids, "docs/intro.html 缺少 #push-guide 锚点")
        self.assertIn("colab-guide", intro_ids, "docs/intro.html 缺少 #colab-guide 锚点")
        self.assertEqual(sorted(intro_hrefs - intro_ids), [], f"docs/intro.html 存在死锚点：{sorted(intro_hrefs - intro_ids)}")
        ov_html = (pkg / "overview.html").read_text(encoding="utf-8")
        self.assertNotIn("3 分钟看懂怎么用", ov_html, "overview.html 不得内联 docs/intro.html")
        self.assertNotIn("3 分钟看懂怎么用", help_src, "help.js 不得内联 docs/intro.html")

        concepts = Path(ROOT, "docs", "concepts.md").read_text(encoding="utf-8")
        self.assertIn("overview_js/help.js", concepts, "docs/concepts.md 唯一实现表未登记 overview_js/help.js")
        self.assertIn("helpTip", concepts, "docs/concepts.md 唯一实现表未登记 helpTip")
        agents = Path(ROOT, "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("help.js", agents, "AGENTS.md 审查清单未写入同步核对 help.js 的约束")

    def test_u3b_source_contract(self):
        """#690 U3b / #736 静态源码契约：唯一 aiOnboardPrompt/aiPromptBox、共享盘与 Drive 共用唯一存储组件、无网页直建项目后端写接口。"""
        pkg = Path(ROOT, "labmon")
        js_sources = {p.name: p.read_text(encoding="utf-8") for p in sorted((pkg / "overview_js").glob("*.js"))}
        js_sources["common.js"] = (pkg / "common.js").read_text(encoding="utf-8")

        # 1. aiOnboardPrompt 与 aiPromptBox 全仓唯一定义（不出现第二份实现）
        for fn in ("aiOnboardPrompt", "aiPromptBox"):
            defs = [name for name, src in js_sources.items() if re.search(rf"\bfunction\s+{fn}\s*\(", src)]
            self.assertEqual(defs, ["account.js"], f"{fn} 应仅在 overview_js/account.js 定义一次，实际：{defs}")

        # 2. 统一存储展示组件（storageBar / storageTrendSvg / storageOverviewCard）在 storage.js 唯一定义，共享盘与 Colab Drive 共用
        sto = js_sources["storage.js"]
        for fn in ("storageBar", "storageTrendSvg", "storageOverviewCard", "colabDriveSec"):
            defs = [name for name, src in js_sources.items() if re.search(rf"\bfunction\s+{fn}\s*\(", src)]
            self.assertEqual(defs, ["storage.js"], f"{fn} 应仅在 overview_js/storage.js 定义一次，实际：{defs}")
        self.assertIn("storageOverviewCard(", sto.split("function diskTab()", 1)[1].split("function personDiskLine", 1)[0])
        self.assertIn("storageOverviewCard(", sto.split("function colabDriveSec", 1)[1].split("function diskTab()", 1)[0])
        self.assertIn("storageBar(", sto.split("function diskBar(", 1)[1].split("function diskBarSelf", 1)[0])
        self.assertIn("storageBar(", sto.split("function colabDriveSec", 1)[1].split("function diskTab()", 1)[0])
        self.assertIn("storageTrendSvg(", sto.split("const mini =", 1)[1].splitlines()[0])

        # 3. 严禁新增网页直接建项目的后端写接口
        serve_src = (pkg / "serve.py").read_text(encoding="utf-8")
        self.assertNotRegex(serve_src, r"/project/new|/api/project/create|/api/projects/new")

        # 4. docs/concepts.md 同步登记唯一实现
        concepts = Path(ROOT, "docs", "concepts.md").read_text(encoding="utf-8")
        for tok in ("aiOnboardPrompt", "aiPromptBox", "storageBar", "storageTrendSvg", "storageOverviewCard", "colabDriveSec"):
            self.assertIn(tok, concepts, f"docs/concepts.md 漏登记 {tok}")

    def test_drive_only_colab_upstream_to_frontend_e2e(self):
        """回归（#736 Codex P2）：真实 save_colab(仅 drive) → colab_view → users.view 注入 my_colab → 前端 syncColabFromSnap 与渲染不清空。"""
        from labmon import ephemeral as EP
        from labmon import users as U

        now = float(S.NOW)
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"LABMON_STATE": d}):
            EP.save_colab(
                "alice",
                {
                    "drive": {
                        "remote": "gdrive",
                        "total_gb": 100.0,
                        "used_gb": 45.5,
                        "trash_gb": 3.5,
                        "free_gb": 54.5,
                        "scan": {
                            "at": now - 120,
                            "scope": "full",
                            "projects": {"proj-a": 20.0},
                            "shared": {"datasets": 5.0},
                            "other_drive_gb": 17.0,
                            "trashed_gb": 3.5,
                        },
                    }
                },
                t=now,
            )
            cv = EP.colab_view("alice")
            self.assertIsNotNone(cv, "仅保存 Drive 额度时服务端 colab_view 不得返回 None")
            self.assertEqual(cv["drive"]["used_gb"], 45.5)
            self.assertEqual(EP.colab_sig("alice")[0], "file")

            ident = U.Ident(name="alice", role="user", scopes=frozenset({"read", "project", "account"}), via="session", key="k1")
            base_snap = S.overview()
            base_snap["my_colab"] = None
            with mock.patch.object(U, "user_hosts", return_value=[]):
                acc = U.access(ident, base_snap)
                viewed = U.view(ident, base_snap, acc)
                me_obj = U.me(ident, "lan")
            self.assertIsNotNone(viewed.get("my_colab"), "users.view 必须为仅含 Drive 额度的本人注入 my_colab")
            self.assertEqual(viewed["my_colab"]["drive"]["total_gb"], 100.0)
            self.assertEqual(EP.get_colab("alice")["drive"]["used_gb"], 45.5)

            # 注入真实前端渲染与 syncColabFromSnap()，确认轮询同步后不清空 Drive 存储块（初始 ME 不带 colab，由 viewed.my_colab 注入）
            ov_js = Path(self.tmp.name, "overview.js")
            snap_f = Path(d, "viewed.json")
            me_f = Path(d, "me.json")
            snap_f.write_text(json.dumps(viewed, ensure_ascii=False), encoding="utf-8")
            me_f.write_text(json.dumps(me_obj, ensure_ascii=False), encoding="utf-8")
            js_check = r"""
const fs = require("fs");
const {mkCtx, run, leak} = require("./tests/pages/dom.js");
const src = fs.readFileSync(process.argv[1], "utf8");
const snap = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const me = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const C = mkCtx(src, snap, {hash: "#/hosts/colab", filename: "overview.js", me});
run(C, "ACC.at.me = 1; ACC.me = ME; ACC.colabUsageLoad = true; syncColabFromSnap(); render(true);");
const html = C.document.getElementById("view").innerHTML;
if (leak(html)) throw new Error("leak: " + JSON.stringify(leak(html)));
if (!run(C, "ME.colab && ME.colab.drive && ME.colab.drive.used_gb === 45.5")) throw new Error("syncColabFromSnap 清空了 ME.colab.drive");
if (!html.includes("45.5<small> / 100 GiB</small>") || !html.includes("全盘扫描") || !html.includes("回收站占用 <b>3.5 GiB</b>")) {
  throw new Error("页面未渲染真实上游注入的 Drive 存储块");
}
"""
            r = subprocess.run([NODE, "-e", js_check, str(ov_js), str(snap_f), str(me_f)], capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, f"真实上游 Drive-only 端到端渲染失败：\n{r.stderr}")

    def test_colab_subscription_upstream_to_frontend_e2e(self):
        """#742：真实 save_colab(subscription + balance) → colab_view → users.view → 前端精确批次与订阅表单交互。"""
        from labmon import ephemeral as EP
        from labmon import users as U

        now = float(time.time())
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"LABMON_STATE": d}):
            EP.save_colab("alice", {"subscription": {"grant_day": 15, "monthly_cu": 100.0, "start_date": None}}, t=now)
            EP.save_colab("alice", {"balance": 145.0, "rate": 2.5}, t=now)
            cv = EP.colab_view("alice")
            self.assertIsNotNone(cv)
            self.assertEqual(cv["subscription"]["grant_day"], 15)
            self.assertEqual(len(cv["lots"]), 2)
            self.assertFalse(cv["pre_open"])

            ident = U.Ident(name="alice", role="user", scopes=frozenset({"read", "project", "account"}), via="session", key="k1")
            base_snap = S.overview()
            base_snap["generated"] = now
            base_snap["my_colab"] = None
            with mock.patch.object(U, "user_hosts", return_value=[]):
                acc = U.access(ident, base_snap)
                viewed = U.view(ident, base_snap, acc)
                me_obj = U.me(ident, "lan")
            self.assertIsNotNone(viewed.get("my_colab"))

            ov_js = Path(self.tmp.name, "overview.js")
            snap_f = Path(d, "viewed.json")
            me_f = Path(d, "me.json")
            snap_f.write_text(json.dumps(viewed, ensure_ascii=False), encoding="utf-8")
            me_f.write_text(json.dumps(me_obj, ensure_ascii=False), encoding="utf-8")
            js_check = r"""
const fs = require("fs");
const {mkCtx, run, leak} = require("./tests/pages/dom.js");
const src = fs.readFileSync(process.argv[1], "utf8");
const snap = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const me = JSON.parse(fs.readFileSync(process.argv[3], "utf8"));
const C = mkCtx(src, snap, {hash: "#/hosts/colab", filename: "overview.js", me});
run(C, "ACC.at.me = 1; ACC.me = ME; ACC.colabUsageLoad = true; syncColabFromSnap(); render(true);");
const html = C.document.getElementById("view").innerHTML;
if (leak(html)) throw new Error("leak: " + JSON.stringify(leak(html)));
if (!html.includes("额度到期") || !html.includes("按月度订阅推算：每月 <b>15</b> 日发放 <b>100</b> CU")) {
  throw new Error("页面未渲染月度订阅摘要");
}
if (!html.includes("按 FIFO 消耗顺序：") || !html.includes("45 CU") || !html.includes("100 CU")) {
  throw new Error("页面未渲染多期 FIFO 批次明细");
}
if (html.includes("记账前余额到期日")) {
  throw new Error("已配订阅且无超额余额时不应显示记账前余额手填框");
}
// 展开编辑态，验证表单控件、快捷填入与独立草稿在校验失败/重绘后不被覆盖（#742 PR #779 P2-3）
run(C, "accAct('colab-sub-toggle', {});");
const editHtml = C.document.getElementById("view").innerHTML;
if (!editHtml.includes("accolabsubday") || !editHtml.includes("accolabsubcu") || !editHtml.includes("Pro+ 500 CU")) {
  throw new Error("订阅编辑表单缺少预期控件");
}
run(C, "ACC.colabSubDraft.grant_day = '99'; ACC.colabSubDraft.monthly_cu = '500'; ACC.colabSubDraft.start_date = '2026-02-01'; accAct('colab-sub-save', {});");
const afterErrHtml = C.document.getElementById("view").innerHTML;
if (!afterErrHtml.includes("每月发放日须为 1–31 的整数")) throw new Error("未展示订阅校验错误");
if (!afterErrHtml.includes('value="99"') || !afterErrHtml.includes('value="500"') || !afterErrHtml.includes('value="2026-02-01"')) {
  throw new Error("校验失败重绘后订阅表单草稿被清空或覆盖");
}
"""
            r = subprocess.run([NODE, "-e", js_check, str(ov_js), str(snap_f), str(me_f)], capture_output=True, text=True, timeout=30)
            self.assertEqual(r.returncode, 0, f"真实上游 Colab 订阅端到端渲染失败：\n{r.stderr}")

    def test_overview_profiles_snapshot_contract(self):
        """#690 U2 + S5：全档案快照覆盖 CAP_PROFILES 全部 10 类主机，且各工作台快照主机均带合法 caps 与 tags。"""
        from labmon import caps as CP
        from labmon import config as CF

        order_idx = {k: i for i, k in enumerate(CP.TAG_ORDER)}
        ovp = S.overview_profiles()
        by_id = {h["id"]: h for h in ovp["hosts"]}
        self.assertEqual(len(ovp["hosts"]), len(CP.CAP_PROFILES), "overview_profiles 必须覆盖全部 CAP_PROFILES 档案")
        for pname, prof in CP.CAP_PROFILES.items():
            hid = prof.cfg["id"]
            self.assertIn(hid, by_id, f"overview_profiles 缺少档案 {pname}（{hid}）")
            h = by_id[hid]
            cfg = dict(prof.cfg)
            if not cfg.get("ephemeral"):
                cfg = CF.host_defaults(cfg)
            expected = CP.host_caps(cfg, pool_map=prof.pool_map)
            with self.subTest(profile=pname):
                self.assertEqual(h.get("caps"), CP.caps_to_dict(expected))
                self.assertEqual(CP.caps_of_entry(h, pool_map=prof.pool_map), expected)
                tags = h.get("tags")
                self.assertIsInstance(tags, list)
                self.assertLessEqual(len(tags), CP.MAX_HOST_TAGS)
                ks = [tg["k"] for tg in tags]
                self.assertEqual(ks, sorted(ks, key=lambda k: order_idx[k]))
                for tg in tags:
                    self.assertTrue(tg["text"].strip())
                    self.assertTrue(tg["tip"].strip())
                if pname == "scm_self":
                    self.assertEqual(tags, [])

        for snap_name, fn in (("overview", S.overview), ("overview_sparse", S.overview_sparse), ("overview_ephemeral", S.overview_ephemeral)):
            snap = fn()
            for h in snap["hosts"]:
                with self.subTest(snap=snap_name, host=h["id"]):
                    self.assertIsInstance(h.get("caps"), dict)
                    self.assertIsInstance(h.get("tags"), list)
                    self.assertLessEqual(len(h["tags"]), CP.MAX_HOST_TAGS)
                    self.assertEqual(CP.caps_from_dict(h["caps"]), CP.caps_of_entry(h))

    def test_custom_hosts_work_disk_quota_warn_upstream(self):
        """#775 真实上游集成断言：由 disk.host_work_disk() 构造 95/100 GiB 软配额预警（磁盘剩 500 GiB），验证 #/hosts/custom 摘要与告警正文一致。"""
        from labmon import caps as CP, collect, disk as DK
        from tests.pages import snapshots as SN
        gib = 1024 ** 3
        hcfg = {
            "id": "ext-up-1", "label": "EXT-UP1", "standalone": True, "transport": "agent",
            "owner": "alice", "data_root": "/data/work", "disk_warn_gb": 20, "disk_stop_gb": 10, "disk_quota_gb": 100,
        }
        entry = {
            "id": "ext-up-1", "label": "EXT-UP1", "worker_up": True, "standalone": True, "transport": "agent",
            "owner": "alice", "data_root": "/data/work", "log": [],
            "status": {
                "t": SN.NOW, "running": [], "waiting": [], "queues": [],
                "info": {"nproc": 8, "gpus": [], "disk": [{"path": "/data/work", "total": 600.0, "free": 500.0}]},
                "storage": {"work": {"root": "/data/work", "b": 95 * gib, "projects": {"proj-a": {"b": 95 * gib}}, "dirs": []}},
            },
        }
        wd = DK.host_work_disk(entry, hcfg, t=SN.NOW)
        self.assertIsNotNone(wd)
        self.assertFalse(wd["low"])
        self.assertTrue(wd["quota_warn"])
        entry["work_disk"] = wd
        c = CP.caps_of_entry(entry)
        entry["caps"] = CP.caps_to_dict(c)
        entry["tags"] = CP.host_tags(c, runtime=CP.host_runtime(entry))
        ov = SN.overview()
        ov["hosts"] = [entry]
        src = collect.render_page("overview.html", ov)
        js = (
            "const fs=require('fs'), {mkCtx, run}=require('./tests/pages/dom.js');\n"
            "const payload=JSON.parse(fs.readFileSync(0,'utf8'));\n"
            "const m=payload.html.match(/<script>([\\s\\S]*)<\\/script>/);\n"
            "const w=mkCtx(m[1], payload.ov, {hash: '#/hosts/custom', filename: 'overview.js'});\n"
            "const out=w.document.getElementById('view').innerHTML;\n"
            "const st=run(w, 'workDiskAlertState(D.hosts[0])');\n"
            "console.log(JSON.stringify({st, hasWarn: out.includes('1 台接近软配额'), hasCls: out.includes('class=\"fs warn\"'), hasAlert: out.includes('接近软配额 100 GiB')}));\n"
        )
        p = subprocess.run(["node", "-e", js], input=json.dumps({"html": src, "ov": ov}), capture_output=True, text=True, cwd=ROOT)
        self.assertEqual(p.returncode, 0, p.stderr)
        res = json.loads(p.stdout.strip())
        self.assertEqual(res["st"]["kind"], "quota")
        self.assertEqual(res["st"]["level"], "warn")
        self.assertTrue(res["hasWarn"], res)
        self.assertTrue(res["hasCls"], res)
        self.assertTrue(res["hasAlert"], res)

    def test_zz_report_elapsed(self):
        """整组用时（渲染 + node 一个进程）控制在几秒内。"""
        self.assertLess(self.elapsed, 20, f"test_pages 用了 {self.elapsed:.1f} 秒")


class PreviewTest(unittest.TestCase):
    """离线预览（tests/pages/preview.py）：快照改名后它不会悄悄坏掉；退出时删掉自己的临时目录。不需要 node。"""

    def test_build_writes_pages_and_json(self):
        for kind in preview.KINDS:
            with self.subTest(kind), tempfile.TemporaryDirectory() as d:
                ids = preview.build(Path(d), kind)
                self.assertTrue(ids)
                for f in ("index.html", "overview.json", "records.json"):
                    self.assertTrue(Path(d, f).is_file(), f)
                for i in ids:
                    for f in ("index.html", "snapshot.json", "events.json"):
                        self.assertTrue(Path(d, "p", i, f).is_file(), f"p/{i}/{f}")

    def test_build_as_accounts(self):
        """--as（#160）：ME 照看板服务填进两页，/api/me 与登录页写出来；管理员另有 /api/users，普通用户的快照没有组内服务器。"""
        for who in preview.AS:
            with self.subTest(who), tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"LABMON_STATE": d + "/st"}):
                out = Path(d, "site")
                ids = preview.build(out, "normal", preview.accounts(who))
                me = json.loads(Path(out, "api", "me.json").read_text())
                self.assertEqual((me["name"], me["entry"], me["ops"]), {"admin": ("boss", "lan", True), "public": ("boss", "public", False), "user": ("amy", "lan", False), "empty": ("carol", "lan", False)}[who])
                self.assertEqual(Path(out, "api", "users.json").exists(), who in ("admin", "public"))
                self.assertIn("用设置码设口令", Path(out, "login.html").read_text())
                for f in [Path(out, "index.html")] + [Path(out, "p", i, "index.html") for i in ids]:
                    self.assertNotIn("/*__ME__*/null", f.read_text(), f)
                ov = json.loads(Path(out, "overview.json").read_text())
                if who == "empty":
                    self.assertIsNone(ov["fleet"])
                elif who == "user":
                    self.assertEqual(ov["fleet"]["scope"], "self")
                    self.assertEqual([s["id"] for s in ov["fleet"]["servers"]], ["srv-b"])
                    self.assertEqual([o["name"] for o in ov["disk"]["owners"]], ["OWNER"])
                    self.assertTrue(Path(out, "fleet", "srv-b.json").is_file())
                else:
                    self.assertIsNotNone(ov["fleet"])
                if who in ("user", "empty"):
                    self.assertEqual(ids, ["proj-a"] if who == "user" else [])
                else:       # 管理员只看本人与无主项目（users.admin_projects，#479）：预览得给 boss 留一个，项目页才打得开
                    self.assertEqual(ids, ["proj-b"])
                self.assertEqual(sorted(ids), sorted(p["id"] for p in ov.get("projects") or []))
                for i in ids:
                    self.assertTrue(Path(out, "p", i, "index.html").is_file(), f"p/{i}/index.html")
                self.assertNotIn("假口令", json.dumps(me, ensure_ascii=False))

    def test_main_removes_tmp_dir(self):
        """Ctrl-C 正常退出、端口被占给一句中文提示退出，临时目录都删掉；SIGTERM、SIGHUP 都接住；环境变量只在 main 里改。"""
        made = []
        real = tempfile.mkdtemp

        def mkdtemp(**kw):
            made.append(real(**kw))
            return made[-1]

        for err in (KeyboardInterrupt, OSError):
            srv = mock.Mock()
            srv.return_value.serve_forever.side_effect = KeyboardInterrupt
            if err is OSError:
                srv.side_effect = OSError("Address already in use")
            with self.subTest(err.__name__), mock.patch.dict(os.environ), mock.patch.object(sys, "argv", ["preview.py", "--port", "8798"]), \
                    mock.patch.object(preview.tempfile, "mkdtemp", mkdtemp), mock.patch.object(preview, "ThreadingHTTPServer", srv), \
                    mock.patch.object(preview.signal, "signal") as sig, redirect_stdout(StringIO()):
                if err is OSError:
                    with self.assertRaises(SystemExit) as cm:
                        preview.main()
                    self.assertIn("端口 8798 用不了", str(cm.exception.code))
                else:
                    preview.main()
                self.assertEqual({c.args[0] for c in sig.call_args_list}, {signal.SIGTERM, signal.SIGHUP})
                self.assertTrue(Path(made[-1]).name.startswith("labmon-preview-"))
                self.assertFalse(os.path.exists(made[-1]), "临时目录没删")


if __name__ == "__main__":
    unittest.main()

"""看板客户端分发与安装的离线测试。"""
import io
import os
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import tomllib
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import no_git_env  # noqa: E402
from labmon import dist  # noqa: E402


SKILL_MD = """---
name: lab-experiments
---
# 实验
## 红线
不扫盘。
## 跑和盯
挂 wait。
```sh
# 不是标题
```
"""


class GitEnvTest(unittest.TestCase):
    def test_setup_ignores_inherited_git_env(self):
        """带着 GIT_DIR、GIT_WORK_TREE 跑整套测试（在 worktree 里 export 过）：建临时仓库的 git 不能改到那个仓库。诱饵是临时仓库，不拿真仓库试。"""
        with tempfile.TemporaryDirectory() as td:
            decoy = Path(td) / "decoy"
            decoy.mkdir()
            clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            git = lambda *a: subprocess.run(["git", "-C", str(decoy), "-c", "user.name=d", "-c", "user.email=d@x", *a],  # noqa: E731
                                            env=clean, capture_output=True, text=True, check=True).stdout.strip()
            git("init", "-q", "-b", "main")
            (decoy / "a.txt").write_text("诱饵\n")
            git("add", ".")
            git("commit", "-qm", "诱饵")
            (decoy / "untracked.txt").write_text("没跟踪\n")
            before = ((decoy / ".git/config").read_text(), git("rev-parse", "HEAD"), git("status", "--porcelain"))
            case = ClientDistTest("test_client_status_uses_history")
            with patch.dict(os.environ, {"GIT_DIR": str(decoy / ".git"), "GIT_WORK_TREE": str(decoy)}):
                try:
                    case.setUp()
                    log = subprocess.run(["git", "-C", str(case.repo), "log", "--format=%s"], env=clean, capture_output=True, text=True).stdout
                    self.assertEqual(log.strip(), "初版")
                finally:
                    case.doCleanups()
            self.assertEqual(before, ((decoy / ".git/config").read_text(), git("rev-parse", "HEAD"), git("status", "--porcelain")))


class ClientDistTest(unittest.TestCase):
    def setUp(self):
        no_git_env(self)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.package = self.repo / "labmon"
        self.package.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "测试")
        self.git("config", "user.email", "test@example.invalid")
        (self.repo / "pyproject.toml").write_text('[project]\nversion = "0.1.0"\n')
        source = dist.HERE
        for p in (*source.glob("*.py"), *source.glob("*.html"), *source.glob("*.js")):
            shutil.copy(p, self.package / p.name)
        shutil.copytree(source / "worker", self.package / "worker", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copytree(source / "overview_js", self.package / "overview_js")
        self.skill = self.repo / "skills/lab-experiments"
        self.skill.mkdir(parents=True)
        (self.skill / "SKILL.md").write_text(SKILL_MD)
        (self.repo / "docs/sub").mkdir(parents=True)
        (self.repo / "docs/api.md").write_text("# 接口\n")
        (self.repo / "docs/intro.html").write_text("<p>页面</p>")
        (self.repo / "docs/sub/deep.md").write_text("# 子目录\n")
        (self.repo / "README.md").write_text("# labmon\n")
        (self.repo / "examples").mkdir()
        (self.repo / "examples/monitor.toml").write_text('title = "例子"\n')
        (self.repo / "skills/other").mkdir()
        (self.repo / "skills/other/SKILL.md").write_text("别的 skill\n")
        self.commit = self.save("初版")
        loc = patch.object(dist, "HERE", self.package)
        loc.start()
        self.addCleanup(loc.stop)
        cache = patch.object(dist, "_CACHE", {})
        cache.start()
        self.addCleanup(cache.stop)

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True).strip()

    def save(self, msg):
        self.git("add", ".")
        self.git("commit", "-qm", msg)
        return self.git("rev-parse", "HEAD")

    def test_builds_running_commit_even_after_main_moves(self):
        (self.package / "later.txt").write_text("新提交")
        later = self.save("更新")
        (self.package / "uncommitted.txt").write_text("未提交")
        name, data, commit = dist.wheel(self.commit)
        self.assertEqual(self.commit, commit)
        self.assertTrue(dist.wheel_name_ok(name, commit))
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            # #57：skill 与它链接到的文档照仓库的相对位置放进包目录（../../docs/… 打得开），别的 skill、网页、子目录不带
            names = set(z.namelist())
            self.assertLessEqual({"labmon/skills/lab-experiments/SKILL.md", "labmon/docs/api.md", "labmon/README.md",
                                  "labmon/examples/monitor.toml", "labmon/worker/__init__.py", "labmon/worker/pure.py", "labmon/worker/core.py",
                                  "labmon/overview.html", "labmon/common.js", "labmon/overview_js/core.js", "labmon/overview_js/app.js"}, names)
            self.assertFalse({"labmon/docs/intro.html", "labmon/docs/sub/deep.md", "labmon/skills/other/SKILL.md"} & names)
            self.assertEqual(SKILL_MD.encode(), z.read("labmon/skills/lab-experiments/SKILL.md"))
            self.assertIn("labmon/skills/lab-experiments/SKILL.md,sha256=", z.read(next(n for n in names if n.endswith("RECORD"))).decode())
            self.assertNotIn("labmon/later.txt", z.namelist())
            self.assertNotIn("labmon/uncommitted.txt", z.namelist())
            self.assertIn(commit.encode(), z.read("labmon/_build.py"))
        self.assertNotEqual(data, dist.wheel(later)[1])
        self.git("switch", "-qc", "dev")
        (self.package / "dev.txt").touch()
        branch = self.save("开发版")
        with self.assertRaises(dist.Unavailable):
            dist.wheel(branch)

    def test_client_status_uses_history(self):
        (self.package / "middle.txt").touch()
        minimum = self.save("最低版")
        (self.package / "latest.txt").touch()
        current = self.save("当前版")
        self.assertEqual(dist.client_status(self.commit, current, minimum), "below_minimum")
        self.assertEqual(dist.client_status(minimum, current, minimum), "outdated")
        self.assertEqual(dist.client_status(current, current, minimum), "current")
        self.assertEqual(dist.client_status(self.commit, current, None), "outdated")
        self.assertEqual(dist.client_status("0" * 40, current, minimum), "unknown")

    def test_install_update_and_failed_install(self):
        home = self.root / "home with spaces"
        config = home / ".config/labmon"
        config.mkdir(parents=True)
        (config / "client.toml").write_text("# 保留\n")
        env = dict(os.environ, HOME=str(home), XDG_DATA_HOME=str(home / "data"), PYTHON=sys.executable)
        fixed = home / "data/labmon/bin/labmon"
        old = home / ".local/bin/labmon"
        old.parent.mkdir(parents=True)
        old.write_text("旧安装")
        (home / ".claude").mkdir()                     # 装了 Claude Code：建 skill 入口
        codex = home / ".agents/skills/lab-experiments"
        codex.parent.mkdir(parents=True)
        codex.symlink_to(self.skill)                   # 指向仓库的软链：不覆盖、只提示
        name, script = dist.install_sh("https://tx.example/labmon/", b"private", True, self.commit)
        f = self.root / name
        f.write_text(script)
        out = subprocess.run(["sh", str(f)], env=env, capture_output=True, check=True, text=True).stdout
        claude = home / ".claude/skills/lab-experiments"
        entry = home / "data/labmon/skills/lab-experiments"
        self.assertEqual(entry, claude.readlink())
        self.assertEqual(SKILL_MD, (claude / "SKILL.md").read_text())
        self.assertTrue(str(entry.resolve()).startswith(str(home / "data/labmon/versions" / self.commit)))
        self.assertTrue((claude / "../../docs/api.md").resolve().is_file())   # SKILL 里的相对链接打得开
        self.assertEqual(self.skill, codex.readlink())
        self.assertIn(f"已把 skill 装到 {claude}", out)
        self.assertIn(f"{codex} 已有（指向 {self.skill}），没改", out)
        self.assertEqual("# 保留\n", (config / "client.toml").read_text())
        new_config = (config / "client.toml.new").read_text()
        self.assertIn('url = "https://tx.example/labmon"', new_config)
        self.assertIn("# cert =", new_config)
        self.assertNotIn("ca =", new_config)
        self.assertEqual("旧安装", old.read_text())
        self.assertTrue(fixed.is_symlink())
        original = fixed.resolve()

        (self.package / "next.txt").touch()
        (self.skill / "SKILL.md").write_text(SKILL_MD.replace("挂 wait。", "挂 wait，换版本后重读。"))
        (self.skill / "alerts.md").write_text("# 告警\n")
        next_commit = self.save("下一版")
        wheel_name, wheel, _ = dist.wheel(next_commit)
        wheel_file = self.root / wheel_name
        wheel_file.write_bytes("无效包".encode())
        requests = []
        response = {"data": wheel_file.read_bytes(), "redirect": True}

        class Board(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append((self.path, self.headers.get("X-Labmon-Client"), self.headers.get("Authorization")))
                if response["redirect"]:
                    self.send_response(302)
                    self.send_header("Location", "/unexpected")
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Disposition", f'attachment; filename="{wheel_name}"')
                self.send_header("X-Labmon-Commit", next_commit)
                self.end_headers()
                self.wfile.write(response["data"])

            def log_message(self, *_args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Board) as server:
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
            thread.start()
            try:
                local_config = config / "test.toml"
                local_config.write_text(f'[[servers]]\nurl = "http://127.0.0.1:{server.server_port}"\n')
                env.update(LABMON_CLIENT=str(local_config), LABMON_TOKEN="test-token")
                def update():
                    return subprocess.run([str(fixed), "update"], env=env, capture_output=True, text=True)

                refused = update()
                self.assertEqual(3, refused.returncode, refused.stderr)
                self.assertEqual([("/api/client/wheel", self.commit, "Bearer test-token")], requests)
                response["redirect"] = False
                failed = update()
                self.assertEqual(3, failed.returncode, failed.stderr)
                self.assertEqual(original, fixed.resolve())
                response["data"] = wheel
                self.assertEqual(SKILL_MD, (claude / "SKILL.md").read_text())    # 没装成：skill 也留在原来那版
                succeeded = update()
                self.assertEqual(0, succeeded.returncode, succeeded.stderr)
                self.assertIn("skill 已更新", succeeded.stdout)
                self.assertIn("改了 SKILL.md「跑和盯」、新增 alerts.md", succeeded.stdout)
                self.assertNotIn("「红线」", succeeded.stdout)
                self.assertIn("换版本后重读", (claude / "SKILL.md").read_text())
            finally:
                server.shutdown()
                thread.join()
        self.assertIn(next_commit, str(fixed.resolve()))
        self.assertIn(next_commit, str(entry.resolve()))
        self.assertEqual(entry, claude.readlink())
        self.assertTrue(original.is_file())

    def test_install_prunes_old_versions(self):
        # 装好新版、切换入口后删掉没有入口指着的旧版本目录（#18）；切换前那版（别的会话里还在跑的旧 wait 要跑完这一轮）与当前进程这版留着
        home, data = self.root / "home", self.root / "data"
        versions = data / "labmon/versions"
        def version(c, ready=True):
            venv = versions / c
            pkg = venv / "lib/python3.11/site-packages/labmon"
            pkg.mkdir(parents=True)
            (venv / "bin").mkdir()
            for f in ("python", "labmon"):
                (venv / "bin" / f).touch()
            if ready:
                (venv / "ready").touch()
            return venv, pkg
        old, mine, prev, new = "1" * 40, "2" * 40, "3" * 40, "4" * 40
        version(old)
        _, pkg = version(mine)
        version(prev)
        version(new)
        version("5" * 40, ready=False)                  # 装到一半断了的
        fixed = data / "labmon/bin/labmon"
        fixed.parent.mkdir(parents=True)
        fixed.symlink_to(versions / prev / "bin/labmon")
        running = "6" * 40                              # 别的会话里还在跑的更旧一版（不是切换前那版）：它一起来就持着共享锁
        _, run_pkg = version(running)
        shutil.copytree(Path(dist.__file__).parent, run_pkg, dirs_exist_ok=True, ignore=shutil.ignore_patterns("__pycache__", "_build.py"))
        (run_pkg / "_build.py").write_text(f'COMMIT = "{running}"\n')
        holder = subprocess.Popen([sys.executable, "-c", "import sys, time\nfrom labmon import dist\ndist.hold_version()\nprint('held', flush=True)\ntime.sleep(30)\n"],
                                  cwd=str(self.root), stdout=subprocess.PIPE, text=True,
                                  env=dict(os.environ, PYTHONPATH=str(run_pkg.parent), XDG_DATA_HOME=str(data)))
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        self.assertEqual("held", holder.stdout.readline().strip())
        with patch.dict(os.environ, {"HOME": str(home), "XDG_DATA_HOME": str(data)}), patch.object(dist, "HERE", pkg):
            dist.install_wheel(self.root / f"labmon-0.1.0+g{new[:7]}-py3-none-any.whl", new)
        self.assertEqual(versions / new / "bin/labmon", fixed.readlink())
        self.assertEqual(sorted(p.name for p in versions.iterdir()), [mine, prev, new, running])
        holder.kill()
        holder.wait()
        holder.stdout.close()
        with patch.dict(os.environ, {"HOME": str(home), "XDG_DATA_HOME": str(data)}), patch.object(dist, "HERE", pkg):
            dist.install_wheel(self.root / f"labmon-0.1.0+g{new[:7]}-py3-none-any.whl", new)
        self.assertNotIn(running, [p.name for p in versions.iterdir()])        # 那个进程退出了：下一次更新就删

    def test_auto_update_backs_off_after_failed_install(self):
        # 装不上（venv、pip 出错，装出来的版本不对）：自动更新（wait）同一个提交过一阵才再试、不先下载（#18；以前每 5 分钟重下一次）；
        # 手动 labmon update 照常试，装成了清掉标记
        from labmon import client
        data = self.root / "data"
        new = "4" * 40
        name = f"labmon-0.1.0+g{new[:7]}-py3-none-any.whl"
        got = []
        def download():
            got.append(1)
            return name, b"wheel", new
        broken = patch.object(dist, "install_wheel", side_effect=dist.Unavailable("安装后的客户端版本不对"))
        with patch.dict(os.environ, {"XDG_DATA_HOME": str(data)}), patch.object(client, "_download_wheel", download), \
                patch.object(dist, "version", lambda: "0" * 40):
            with broken, self.assertRaises(dist.Unavailable):
                client.install_update(new, auto=True)
            self.assertEqual(len(got), 1)
            with self.assertRaises(dist.Unavailable) as e:
                client.install_update(new, auto=True)
            self.assertEqual(len(got), 1)                                     # 没再下载
            self.assertIn("安装后的客户端版本不对", str(e.exception))
            self.assertIn("labmon update", str(e.exception))
            t0 = dist._failed()["t"]
            with broken, patch("labmon.dist.time.time", return_value=t0 + 3700), self.assertRaises(dist.Unavailable):
                client.install_update(new, auto=True)                       # 过了 1 小时再试一次，又没装成：下一次要等 2 小时
            self.assertEqual((len(got), dist._failed()["n"]), (2, 2))
            with patch("labmon.dist.time.time", return_value=t0 + 3700 + 3600), self.assertRaises(dist.Unavailable):
                client.install_update(new, auto=True)
            self.assertEqual(len(got), 2)
            ok = dist.Installed(Path("/x"), Path("/x"), None, [])
            with patch.object(dist, "install_wheel", return_value=ok):
                self.assertEqual(client.install_update(), (new, ok))            # 手动不看标记
            self.assertEqual(len(got), 3)
            self.assertIsNone(dist._failed())

    def test_skill_changes_by_section(self):
        old, new = self.root / "old", self.root / "new"
        for d in (old, new):
            d.mkdir()
        (old / "SKILL.md").write_text(SKILL_MD + "## 结束\n归档。\n")
        (new / "SKILL.md").write_text(SKILL_MD.replace("# 不是标题", "# 代码块里的改动") + "## 新节\n新的。\n")
        (old / "lists.md").write_text("# 清单\n")
        (new / "lists.md").write_text("# 清单\n")
        (old / "gone.md").write_text("# 删掉的\n")
        (new / "alerts.md").write_text("# 告警\n")
        self.assertEqual(["SKILL.md「跑和盯」「新节」（删了「结束」）", "新增 alerts.md", "删了 gone.md"], dist.skill_changes(old, new))
        self.assertEqual([], dist.skill_changes(old, old))
        note = dist.skill_note(["SKILL.md「跑和盯」"], "a" * 40, "b" * 40, "先重挂 labmon wait")
        self.assertIn("skill 已更新（aaaaaaa → bbbbbbb）：改了 SKILL.md「跑和盯」；先重挂 labmon wait，重读", note)

    def test_ensure_skill_only_for_current_version(self):
        # 旧版本的代码换上这一版时没建 skill 入口：这一版的命令补上；固定命令已指着别的版本时不动（skill 与命令不分家）
        home, data = self.root / "home", self.root / "data"
        (home / ".claude").mkdir(parents=True)
        def version(c):
            venv = data / "labmon/versions" / c
            pkg = venv / "lib/python3.11/site-packages/labmon"
            (pkg / "skills/lab-experiments").mkdir(parents=True)
            (pkg / "_build.py").write_text(f'COMMIT = "{c}"\n')
            (pkg / "skills/lab-experiments/SKILL.md").write_text(SKILL_MD)
            (venv / "bin").mkdir()
            (venv / "bin/labmon").touch()
            return venv, pkg
        mine, pkg = version("a" * 40)
        other, _ = version("b" * 40)
        fixed = data / "labmon/bin/labmon"
        fixed.parent.mkdir(parents=True)
        fixed.symlink_to(other / "bin/labmon")
        entry = data / "labmon/skills/lab-experiments"
        with patch.dict(os.environ, {"HOME": str(home), "XDG_DATA_HOME": str(data)}), patch.object(dist, "HERE", pkg):
            self.assertEqual([], dist.ensure_skill())
            self.assertFalse(os.path.lexists(entry))
            fixed.unlink()
            fixed.symlink_to(mine / "bin/labmon")
            self.assertEqual([f"已把 skill 装到 {home / '.claude/skills/lab-experiments'}（指向 {entry}，随命令行更新）"], dist.ensure_skill())
            self.assertEqual(pkg / "skills/lab-experiments", entry.readlink())
            self.assertEqual([], dist.ensure_skill())       # 第二次：都已就位，不再提示
            # 智能体的入口建不了（skills 是个文件）：只提示，固定入口照样切换，不让已切换好的命令被报成装失败
            (entry.parent / "x").mkdir()
            (entry.parent / "x/SKILL.md").write_text(SKILL_MD)
            claude = home / ".claude/skills"
            (claude / "lab-experiments").unlink()
            claude.rmdir()
            claude.write_text("")
            with patch.object(dist, "_skill_entries", lambda: [claude / "lab-experiments"]):
                notes = dist._link_skill(entry.parent / "x")
            self.assertEqual(entry.parent / "x", entry.readlink())
            self.assertEqual(1, len(notes))
            self.assertIn(f"{claude / 'lab-experiments'} 建不了", notes[0])

    def test_multi_client_skill_status_broken_autofix_and_force_overwrite(self):
        """#335：无本地仓库用户客户端——多客户端（含 ~/.gemini/config/skills）检测、断链自动修复、旧副本告警与 --force-skill / skill sync --force 一键覆盖。"""
        from labmon import __main__ as M

        home, data = self.root / "no-repo-home", self.root / "no-repo-data"
        (home / ".claude").mkdir(parents=True)
        (home / ".agents").mkdir(parents=True)
        (home / ".gemini").mkdir(parents=True)

        c = "a" * 40
        venv = data / "labmon/versions" / c
        pkg = venv / "lib/python3.11/site-packages/labmon"
        (pkg / "skills/lab-experiments").mkdir(parents=True)
        (pkg / "_build.py").write_text(f'COMMIT = "{c}"\n')
        (pkg / "skills/lab-experiments/SKILL.md").write_text(SKILL_MD)
        (venv / "bin").mkdir()
        (venv / "bin/labmon").touch()
        fixed_bin = data / "labmon/bin/labmon"
        fixed_bin.parent.mkdir(parents=True)
        fixed_bin.symlink_to(venv / "bin/labmon")
        entry = data / "labmon/skills/lab-experiments"

        # 构造各种异常状态：
        # 1) claude 缺失
        # 2) agents 是断链（指向已清理的旧版本目录）
        agents = home / ".agents/skills/lab-experiments"
        agents.parent.mkdir(parents=True)
        agents.symlink_to(self.root / "deleted-old-version/skills/lab-experiments")
        # 3) gemini 是旧静态副本目录
        gemini = home / ".gemini/config/skills/lab-experiments"
        gemini.mkdir(parents=True)
        (gemini / "SKILL.md").write_text("# 旧静态副本\n")

        with patch.dict(os.environ, {"HOME": str(home), "XDG_DATA_HOME": str(data)}), patch.object(dist, "HERE", pkg):
            st0 = dist.skill_status()
            self.assertFalse(st0["ok"])
            self.assertEqual(st0["fixed"]["status"], "missing")
            by_path = {x["path"]: x["status"] for x in st0["entries"]}
            self.assertEqual(by_path[str(home / ".claude/skills/lab-experiments")], "missing")
            self.assertEqual(by_path[str(agents)], "broken")
            self.assertEqual(by_path[str(gemini)], "stale_copy")
            hint0 = dist.skill_problem_hint(st0)
            self.assertIsNotNone(hint0)
            self.assertIn("--force-skill", hint0)

            # 默认 ensure_skill：自动补建 claude、自动修复 agents 断链；gemini 旧副本不覆盖并输出醒目告警
            notes = dist.ensure_skill()
            self.assertEqual(entry, (home / ".claude/skills/lab-experiments").readlink())
            self.assertEqual(entry, agents.readlink())
            self.assertTrue(any("已自动修复断链" in n and str(agents) in n for n in notes))
            self.assertTrue(any("告警" in n and str(gemini) in n and "--force-skill" in n for n in notes))
            self.assertFalse(gemini.is_symlink())

            st1 = dist.skill_status()
            self.assertFalse(st1["ok"])
            self.assertEqual(st1["fixed"]["status"], "ok")
            by_path1 = {x["path"]: x["status"] for x in st1["entries"]}
            self.assertEqual(by_path1[str(home / ".claude/skills/lab-experiments")], "ok")
            self.assertEqual(by_path1[str(agents)], "ok")
            self.assertEqual(by_path1[str(gemini)], "stale_copy")

            # labmon skill sync --force：一键覆盖旧静态副本指向当前固定入口
            buf = io.StringIO()
            with patch("sys.stdout", buf):
                rc = M.main(["skill", "sync", "--force"])
            self.assertEqual(rc, 0)
            self.assertIn("已强制覆盖", buf.getvalue())
            self.assertTrue(gemini.is_symlink())
            self.assertEqual(entry, gemini.readlink())
            self.assertEqual(SKILL_MD, (gemini / "SKILL.md").read_text())

            st2 = dist.skill_status()
            self.assertTrue(st2["ok"])
            self.assertIsNone(dist.skill_problem_hint(st2))

            # 固定入口目标缺少 SKILL.md 时体检为 no_skill
            empty_dir = self.root / "empty-skill"
            empty_dir.mkdir()
            entry.unlink()
            entry.symlink_to(empty_dir)
            st3 = dist.skill_status()
            self.assertEqual(st3["fixed"]["status"], "no_skill")

    def test_update_prints_skill_status_and_force_skill_flag(self):
        """#335：labmon update 结尾显式打印各客户端 skill 入口体检结果，并支持 --force-skill。"""
        from labmon import __main__ as M, client

        home, data = self.root / "upd-home", self.root / "upd-data"
        (home / ".gemini").mkdir(parents=True)
        gemini = home / ".gemini/config/skills/lab-experiments"
        gemini.mkdir(parents=True)
        (gemini / "SKILL.md").write_text("# 旧副本\n")

        c = "c" * 40
        venv = data / "labmon/versions" / c
        pkg = venv / "lib/python3.11/site-packages/labmon"
        (pkg / "skills/lab-experiments").mkdir(parents=True)
        (pkg / "_build.py").write_text(f'COMMIT = "{c}"\n')
        (pkg / "skills/lab-experiments/SKILL.md").write_text(SKILL_MD)
        (venv / "bin").mkdir()
        (venv / "bin/labmon").touch()
        fixed_bin = data / "labmon/bin/labmon"
        fixed_bin.parent.mkdir(parents=True)
        fixed_bin.symlink_to(venv / "bin/labmon")
        entry = data / "labmon/skills/lab-experiments"

        with patch.dict(os.environ, {"HOME": str(home), "XDG_DATA_HOME": str(data)}), \
                patch.object(dist, "HERE", pkg), \
                patch.object(client, "install_update", return_value=(c, None)):
            buf1 = io.StringIO()
            with patch("sys.stdout", buf1):
                rc1 = M.main(["update"])
            self.assertEqual(rc1, 0)
            out1 = buf1.getvalue()
            self.assertIn("skill 固定入口", out1)
            self.assertIn(str(gemini), out1)
            self.assertIn("旧副本/外部软链", out1)
            self.assertIn("--force-skill", out1)

            buf2 = io.StringIO()
            with patch("sys.stdout", buf2):
                rc2 = M.main(["update", "--force-skill"])
            self.assertEqual(rc2, 0)
            out2 = buf2.getvalue()
            self.assertIn("已强制覆盖", out2)
            self.assertIn("[正常]", out2)
            self.assertTrue(gemini.is_symlink())
            self.assertEqual(entry, gemini.readlink())

    def test_skill_diff_commits_and_drift_hint(self):
        """#335：服务端按 commit 比对 skill 变更（复用 skill_changes），客户端 stale_hint / wait 给出防刷屏提醒。"""
        from labmon import __main__ as M, client

        # 仅改普通文件：skill_diff_commits 返回空
        (self.package / "unrelated.txt").write_text("无 skill 改动\n")
        c_no_skill = self.save("无 skill 改动")
        self.assertEqual([], dist.skill_diff_commits(self.commit, c_no_skill))

        # 改 SKILL.md 某一节：精确返回该节
        (self.skill / "SKILL.md").write_text(SKILL_MD.replace("挂 wait。", "挂 wait 并重读。"))
        c_skill = self.save("更新 skill 跑和盯")
        changes = dist.skill_diff_commits(self.commit, c_skill)
        self.assertEqual(["SKILL.md「跑和盯」"], changes)

        # stale_hint 在有 skill_changes 时点出变更并提醒重读 SKILL.md
        with patch.object(dist, "installed", return_value=True), patch.object(dist, "version", return_value=self.commit):
            hint = client.stale_hint(c_skill, changes)
            self.assertIsNotNone(hint)
            self.assertIn("SKILL.md「跑和盯」", hint)
            self.assertIn("labmon update", hint)
            self.assertIn("SKILL.md", hint)

        # wait 在未能自动更新但收到 skill_changes 时防刷屏（同一 commit 仅提醒一次）
        cfg = self.root / "m.toml"
        cfg.write_text('id = "demo"\ninterval = 60\n')
        calls = [
            {"watch": None, "new": {}, "jobs": [], "done": False, "commit": c_skill, "client_status": "outdated", "skill_changes": changes},
            {"watch": None, "new": {}, "jobs": [], "done": False, "commit": c_skill, "client_status": "outdated", "skill_changes": changes},
            {"watch": None, "new": {"a": "测试告警"}, "jobs": [], "done": False, "commit": c_skill, "client_status": "outdated", "skill_changes": changes},
        ]
        err = io.StringIO()
        out = io.StringIO()
        with patch.object(M, "_sync", return_value={"act": "ok"}), \
                patch.object(client, "call", side_effect=calls), \
                patch.object(dist, "installed", return_value=False), \
                patch.object(dist, "version", return_value=self.commit), \
                patch.object(dist, "skill_problem_hint", return_value=None), \
                patch.object(M, "GAP", 0), \
                patch("sys.stderr", err), patch("sys.stdout", out):
            rc = M.cmd_wait(str(cfg))
        self.assertEqual(rc, 1)
        self.assertEqual(err.getvalue().count("含 skill 变更"), 1)

    def test_install_address_and_secret(self):
        for base in ("https://user@example.com/", "https://example.com/a/../b", "https://example.com/?a=b",
                     "https://example.com:99999", "https://example.com:0", "https://example.com/\""):
            with self.subTest(base=base):
                self.assertIsNone(dist.parse_base(base))
        self.assertEqual(("https", "dashboard-host:8443"), dist.parse_base("https://dashboard-host:8443/"))
        self.assertEqual(("https", "[2001:db8::1]:443"), dist.parse_base("https://[2001:db8::1]:443/path/"))
        with self.assertRaises(dist.Unavailable):
            dist.install_sh("https://dashboard-host:8443/", b"-----BEGIN PRIVATE KEY-----", False, self.commit)

    @unittest.skipUnless(shutil.which("openssl"), "要 openssl 生成测试 CA 和入口证书")
    def test_lan_install_first_connection(self):
        def openssl(*args):
            subprocess.run(["openssl", *args], cwd=self.root, check=True, capture_output=True)

        for ca in ("ca", "other"):
            openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", f"/CN={ca}", "-keyout", f"{ca}.key", "-out", f"{ca}.crt",
                    "-addext", "basicConstraints=critical,CA:TRUE", "-addext", "keyUsage=critical,keyCertSign,cRLSign",
                    "-addext", "subjectKeyIdentifier=hash")
        openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=localhost",
                "-keyout", "board.key", "-out", "board.csr")
        (self.root / "board.ext").write_text(
            "basicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature,keyEncipherment\n"
            "authorityKeyIdentifier=keyid:always\nsubjectAltName=IP:127.0.0.1\nextendedKeyUsage=serverAuth\n")
        openssl("x509", "-req", "-in", "board.csr", "-CA", "ca.crt", "-CAkey", "ca.key",
                "-CAcreateserial", "-days", "1", "-extfile", "board.ext", "-out", "board.crt")

        requests = []

        class Board(BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                authorized = self.headers.get("Authorization") == "Bearer test-token"
                self.send_response(200 if authorized else 401)
                self.end_headers()
                if authorized:
                    self.wfile.write(b'{"hosts": []}')

            def log_message(self, *_args):
                pass

        home = self.root / "home"
        home.mkdir()
        env = dict(os.environ, HOME=str(home), XDG_DATA_HOME=str(home / "data"), PYTHON=sys.executable)
        env.pop("LABMON_TOKEN", None)
        env.pop("LABMON_CLIENT", None)
        config = home / ".config/labmon/client.toml"
        cli = home / ".local/bin/labmon"
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(self.root / "board.crt", self.root / "board.key")
        with ThreadingHTTPServer(("127.0.0.1", 0), Board) as server:
            server.socket = ctx.wrap_socket(server.socket, server_side=True)
            thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
            thread.start()
            try:
                url = f"https://127.0.0.1:{server.server_port}/"

                def install(pem):
                    name, script = dist.install_sh(url, pem, False, self.commit)
                    installer = self.root / name
                    installer.write_text(script)
                    return subprocess.run(["sh", str(installer)], env=env, capture_output=True, text=True, check=True).stdout

                def connect():
                    return subprocess.run([str(cli), "host", "list"], env=env, capture_output=True, text=True, timeout=25)

                def strict_connect():
                    python = cli.resolve().with_name("python")
                    command = """import ssl
from labmon.__main__ import main
default_context = ssl.create_default_context
def strict_context(*args, **kwargs):
    ctx = default_context(*args, **kwargs)
    ctx.verify_flags |= ssl.VERIFY_X509_STRICT
    return ctx
ssl.create_default_context = strict_context
raise SystemExit(main(["host", "list"]))
"""
                    return subprocess.run([str(python), "-Ic", command], env=env, capture_output=True, text=True, timeout=25)

                hint = install(None)
                self.assertIn("未附 CA", hint)
                self.assertIn("向看板管理员领取", hint)
                self.assertIn(str(config), hint)
                self.assertNotIn("ca", tomllib.loads(config.read_text())["servers"][0])
                failed = connect()
                self.assertEqual(2, failed.returncode, failed.stderr)
                self.assertIn("CERTIFICATE_VERIFY_FAILED", failed.stderr)
                self.assertIn("向看板管理员要签发内网入口证书的 CA 公钥", failed.stderr)    # 装好以后连不上时也说清向谁要哪张、写到哪（#96）
                self.assertIn(str(config), failed.stderr)
                self.assertEqual([], requests)

                hint = install(None)
                self.assertIn(str(config.with_suffix(".toml.new")), hint)
                self.assertIn("合并", hint)
                config.unlink()
                pem = (self.root / "ca.crt").read_bytes()
                self.assertNotIn("未附 CA", install(pem))
                cert = tomllib.loads(config.read_text())["servers"][0]["ca"]
                saved = home / cert.removeprefix("~/")
                self.assertEqual(pem, saved.read_bytes())
                unauthenticated = connect()
                self.assertEqual(3, unauthenticated.returncode, unauthenticated.stderr)
                self.assertIn("labmon login", unauthenticated.stderr)
                self.assertEqual(["/api/hosts"], requests)
                config.with_name("client.token").write_text("test-token\n")
                authenticated = strict_connect()
                self.assertEqual(0, authenticated.returncode, authenticated.stderr)
                self.assertEqual(["/api/hosts"] * 2, requests)

                saved.write_bytes((self.root / "other.crt").read_bytes())
                failed = connect()
                self.assertEqual(2, failed.returncode, failed.stderr)
                self.assertIn("CERTIFICATE_VERIFY_FAILED", failed.stderr)
                self.assertEqual(["/api/hosts"] * 2, requests)
            finally:
                server.shutdown()
                thread.join()

    @unittest.skipUnless(shutil.which("openssl"), "要 openssl 生成测试 CA")
    def test_dual_entry_order_ca_and_validation(self):
        subprocess.run(
            ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
             "-subj", "/CN=dual-ca", "-keyout", "dual.key", "-out", "dual.crt",
             "-addext", "basicConstraints=critical,CA:TRUE"],
            cwd=self.root, check=True, capture_output=True,
        )
        pem = (self.root / "dual.crt").read_bytes()

        def extract_toml(script: str) -> str:
            head = "cat > \"$D/client.toml\" <<'LABMON_TOML'\n"
            body = script.split(head, 1)[1].split("LABMON_TOML\n", 1)[0]
            return body

        # 从公网下载，带内网 peer_base：内网排前且绑定 CA，公网排后不钉内网 CA
        _, pub_sh = dist.install_sh(
            "https://tx.example/labmon/", pem, True, self.commit,
            peer_base="https://192.0.2.10:8443",
        )
        self.assertIn("<<'LABMON_CA'", pub_sh)
        pub_toml = extract_toml(pub_sh)
        pub_servers = tomllib.loads(pub_toml)["servers"]
        self.assertEqual(
            ["https://192.0.2.10:8443", "https://tx.example/labmon"],
            [s["url"] for s in pub_servers],
        )
        self.assertTrue(pub_servers[0]["ca"].startswith("~/.config/labmon/ca/labmon-ca-"))
        self.assertNotIn("ca", pub_servers[1])
        self.assertIn("# cert =", pub_toml)

        # 从内网下载，带公网 peer_base：同样内网排前带 CA，公网排后不带 CA
        _, lan_sh = dist.install_sh(
            "https://192.0.2.10:8443/", pem, False, self.commit,
            peer_base="https://tx.example",
        )
        self.assertIn("<<'LABMON_CA'", lan_sh)
        lan_servers = tomllib.loads(extract_toml(lan_sh))["servers"]
        self.assertEqual(
            ["https://192.0.2.10:8443", "https://tx.example"],
            [s["url"] for s in lan_servers],
        )
        self.assertTrue(lan_servers[0]["ca"].startswith("~/.config/labmon/ca/labmon-ca-"))
        self.assertNotIn("ca", lan_servers[1])

        # 去重：规范化后同地址只写一条
        _, dedup_sh = dist.install_sh(
            "https://tx.example/", pem, True, self.commit,
            peer_base="https://TX.EXAMPLE",
        )
        dedup_servers = tomllib.loads(extract_toml(dedup_sh))["servers"]
        self.assertEqual(["https://tx.example"], [s["url"] for s in dedup_servers])
        self.assertNotIn("<<'LABMON_CA'", dedup_sh)

        # 单入口回退：公网单入口不附内网 CA
        _, single_pub = dist.install_sh("https://tx.example/labmon/", pem, True, self.commit)
        self.assertEqual(["https://tx.example/labmon"], [s["url"] for s in tomllib.loads(extract_toml(single_pub))["servers"]])
        self.assertNotIn("<<'LABMON_CA'", single_pub)

        # peer_base 校验：公网必须 https、路径不能含 ..
        for bad_peer, is_pub in (
            ("http://tx.example", False),
            ("https://tx.example/a/../b", False),
            ("https://192.0.2.10:8443/\"", True),
        ):
            with self.subTest(bad_peer=bad_peer, is_pub=is_pub):
                with self.assertRaises(dist.Unavailable):
                    dist.install_sh("https://192.0.2.10:8443/" if not is_pub else "https://tx.example/",
                                    None, is_pub, self.commit, peer_base=bad_peer)

    def test_cli_version_flag(self):
        import contextlib
        import io
        from unittest import mock
        from labmon import __main__ as cli_main

        with mock.patch.object(dist, "version", return_value=self.commit):
            for flag in ("--version", "-V"):
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    rc = cli_main.main([flag])
                self.assertEqual(0, rc)
                self.assertEqual(f"labmon {self.commit}\n", buf.getvalue())

    def test_skill_header_codec_and_limit(self):
        """#432：X-Labmon-Skill-Changed 头只含 ASCII 安全、去重保序的相对文件名且受长度上限保护。"""
        changes = [
            "SKILL.md「排任务」「告警」",
            "新增 colab.md",
            "删了 old.md",
            "SKILL.md（删了「旧节」）",
            "docs/中文,名.md「一节」",
        ]
        encoded = dist.encode_skill_header(changes)
        encoded.encode("ascii")
        self.assertEqual("SKILL.md,colab.md,old.md,docs/%E4%B8%AD%E6%96%87%2C%E5%90%8D.md", encoded)
        self.assertEqual(["SKILL.md", "colab.md", "old.md", "docs/中文,名.md"], dist.decode_skill_header(encoded))
        self.assertEqual([], dist.decode_skill_header(""))
        self.assertEqual([], dist.decode_skill_header(None))

        # 超过上限时按项截断，不产生超长头
        many = [f"file_{i:03d}.md" for i in range(200)]
        capped = dist.encode_skill_header(many, limit=64)
        self.assertLessEqual(len(capped), 64)
        self.assertTrue(capped.startswith("file_000.md,"))
        self.assertEqual(dist.decode_skill_header(capped)[0], "file_000.md")

    def test_ca_cert_validation_and_root_install_scripts(self):
        """#477：dist.ca_cert 仅放行纯 PEM 公钥；根目录 install.sh 语法与参数解析正确，install.ps1 与 client.toml 路径一致。"""
        repo_root = Path(__file__).resolve().parent.parent
        sh_path = repo_root / "install.sh"
        ps_path = repo_root / "install.ps1"
        self.assertTrue(sh_path.is_file(), "缺少根目录 install.sh")
        self.assertTrue(ps_path.is_file(), "缺少根目录 install.ps1")
        # bash -n 语法检查与 --help 参数解析
        subprocess.run(["bash", "-n", str(sh_path)], check=True, capture_output=True)
        h = subprocess.run(["bash", str(sh_path), "--help"], check=True, capture_output=True, text=True)
        self.assertIn("--url", h.stdout)
        self.assertIn("--ca-file", h.stdout)
        bad = subprocess.run(["bash", str(sh_path), "--unknown-flag"], capture_output=True, text=True)
        self.assertEqual(bad.returncode, 2)
        # install.ps1 关键跨平台契约核对（保留 UTF-8 BOM 兼容 powershell -File，一键命令剥离 BOM 兼容 PS 5.1，JSON 传参并复用唯一 labmon.dist --bootstrap-json）
        ps_raw = ps_path.read_bytes()
        self.assertTrue(ps_raw.startswith(b"\xef\xbb\xbf"), "install.ps1 必须保留 UTF-8 BOM 以兼容 PS 5.1 powershell -File 中文读取")
        ps_text = ps_raw.decode("utf-8-sig")
        for kw in ("[string]$Url", "[string]$CaFile", "ConvertTo-Json", "--bootstrap-json", "labmon.dist", "labmon login", ".TrimStart([char]0xFEFF)", '@("py", "-3")', "-ExecutionPolicy Bypass"):
            self.assertIn(kw, ps_text)
        sh_text = sh_path.read_text(encoding="utf-8")
        self.assertIn("python3.14", sh_text)
        self.assertIn("import venv, ensurepip", sh_text)
        # #818：全仓 [scriptblock]::Create 一键命令均须剥离 UTF-8 BOM
        for rel in ("install.ps1", "labmon/overview_js/account.js", "docs/api.md"):
            txt = (repo_root / rel).read_text(encoding="utf-8-sig")
            self.assertIn("[scriptblock]::Create((irm ", txt, rel)
            self.assertIn(".TrimStart([char]0xFEFF)))", txt, rel)
            self.assertNotIn("install.ps1)))", txt, f"{rel} 存在未剥离 BOM 的旧版一键安装命令")
        # 端到端执行 install.sh：验证复用 dist.wheel + dist.install_wheel 后 installed() == True、version() == commit、skill sync 成功、已有 client.toml 不被覆盖
        home = self.root / "sh_home"
        (home / ".claude").mkdir(parents=True)
        (home / ".cursor").mkdir(parents=True)
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update({"HOME": str(home), "XDG_DATA_HOME": str(home / ".local/share"),
                    "SHELL": "/bin/zsh", "PATH": "/usr/bin:/bin",
                    "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1", "PYTHON": sys.executable})
        env.pop("LABMON_CLIENT", None)
        res = subprocess.run(
            ["bash", str(sh_path), "--repo", str(self.repo), "--url", "https://192.0.2.10:8443/"],
            env=env, capture_output=True, text=True, check=True,
        )
        self.assertIn(f"labmon {self.commit}", res.stdout)
        # #824：PATH 不含 ~/.local/bin 时按 $SHELL 输出可复制写入 ~/.zshrc 命令与绝对路径登录兜底
        self.assertIn(">> $HOME/.zshrc && source $HOME/.zshrc", res.stdout)
        self.assertIn("~/.local/bin/labmon login", res.stdout)
        # #824：缺 python3-venv（ensurepip）时输出清晰中文安装提示而非 traceback
        fake_py = self.root / "no_venv_py.sh"
        fake_py.write_text(
            f'#!/bin/sh\nif [ "$1" = "-Ic" ]; then exit 1; fi\nexec "{sys.executable}" "$@"\n',
            encoding="utf-8",
        )
        fake_py.chmod(0o755)
        no_venv = subprocess.run(
            ["bash", str(sh_path), "--repo", str(self.repo), "--url", "https://192.0.2.10:8443/"],
            env={**env, "PYTHON": str(fake_py)}, capture_output=True, text=True,
        )
        self.assertEqual(no_venv.returncode, 1)
        self.assertIn("python3-venv", no_venv.stderr)
        self.assertNotIn("Traceback", no_venv.stderr)
        cli = home / ".local/bin/labmon"
        self.assertTrue(cli.is_symlink())
        chk = subprocess.run(
            [str(cli.resolve().parent / "python"), "-Ic",
             "from labmon import dist; print(dist.installed(), dist.version())"],
            env=env, capture_output=True, text=True, check=True,
        )
        self.assertEqual(chk.stdout.strip(), f"True {self.commit}")
        self.assertTrue((home / ".claude/skills/lab-experiments/SKILL.md").is_file())
        self.assertTrue((home / ".cursor/skills/lab-experiments/SKILL.md").is_file())
        conf = home / ".config/labmon/client.toml"
        self.assertIn('url = "https://192.0.2.10:8443"', conf.read_text(encoding="utf-8"))
        # 已有证书配置时二次运行增量保留，绝不覆盖
        conf.write_text('[[servers]]\nurl = "https://192.0.2.10:8443"\ncert = "/tmp/my.crt"\nkey = "/tmp/my.key"\n', encoding="utf-8")
        subprocess.run(
            ["bash", str(sh_path), "--repo", str(self.repo), "--url", "https://192.0.2.10:8443/", "--public-url", "https://board.example/pfx/"],
            env=env, capture_output=True, text=True, check=True,
        )
        merged = tomllib.loads(conf.read_text(encoding="utf-8"))
        self.assertEqual(len(merged["servers"]), 2)
        self.assertEqual(merged["servers"][0]["cert"], "/tmp/my.crt")
        self.assertEqual(merged["servers"][1]["url"], "https://board.example/pfx")
        # 模拟 Windows 无 fcntl 环境：labmon.__main__ 可导入且 --version 正常返回 0
        win_probe = subprocess.run(
            [sys.executable, "-c",
             "import builtins, io, contextlib\n"
             "orig = builtins.__import__\n"
             "def hook(name, *a, **kw):\n"
             "    if name == 'fcntl': raise ImportError('no fcntl on win')\n"
             "    return orig(name, *a, **kw)\n"
             "builtins.__import__ = hook\n"
             "import labmon.__main__ as m\n"
             "buf = io.StringIO()\n"
             "with contextlib.redirect_stdout(buf): rc = m.main(['--version'])\n"
             "assert rc == 0 and buf.getvalue().startswith('labmon ')\n"],
            env={**env, "PYTHONPATH": str(repo_root)}, capture_output=True, text=True, check=True,
        )
        self.assertEqual(win_probe.returncode, 0)
        # dist.resolve_fixed 解析 Windows 历史 .cmd 与新版原生 .exe 固定入口均返回实际版本可执行文件
        fake_exe = self.root / "versions" / self.commit / "Scripts" / "labmon.exe"
        fake_exe.parent.mkdir(parents=True, exist_ok=True)
        fake_exe.write_text("exe", encoding="utf-8")
        bin_dir = self.root / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        fake_cmd = bin_dir / "labmon.cmd"
        fake_cmd.write_text(f'@echo off\r\n"{fake_exe}" %*\r\n', encoding="utf-8")
        resolved = dist.resolve_fixed(fake_cmd)
        self.assertEqual(resolved, fake_exe.resolve())
        self.assertEqual(resolved.parent.parent.name, self.commit)
        # #824：Windows 优先放置原生 labmon.exe（清理旧 labmon.cmd），无软链权限时走硬链/复制并经 .labmon-target 精确定位
        with patch.object(Path, "symlink_to", side_effect=OSError("no symlink privilege")):
            win_fixed = dist._install_win_entry(bin_dir, fake_exe)
        self.assertEqual(win_fixed, bin_dir / "labmon.exe")
        self.assertTrue(win_fixed.is_file())
        self.assertFalse(fake_cmd.exists())
        self.assertEqual(dist.resolve_fixed(win_fixed), fake_exe.resolve())
        self.assertTrue(dist.path_entry_points_to_fixed(win_fixed, win_fixed))
        # 原生 .exe 无法放置时回退加固后的 labmon.cmd（含 DisableDelayedExpansion）
        fb_dir = self.root / "bin_fb"
        fb_dir.mkdir(parents=True, exist_ok=True)
        with (patch.object(Path, "symlink_to", side_effect=OSError("no symlink")),
              patch.object(os, "link", side_effect=OSError("no hardlink")),
              patch.object(shutil, "copy2", side_effect=OSError("blocked exe copy"))):
            fb_fixed = dist._install_win_entry(fb_dir, fake_exe)
        self.assertEqual(fb_fixed, fb_dir / "labmon.cmd")
        self.assertIn("setlocal DisableDelayedExpansion", fb_fixed.read_text(encoding="utf-8"))
        self.assertEqual(dist.resolve_fixed(fb_fixed), fake_exe.resolve())
        # 已有旧 labmon.exe 且替换与改名均报 PermissionError 时，明确抛 Unavailable 而不静默写 labmon.cmd 假报成功
        locked_dir = self.root / "bin_locked"
        locked_dir.mkdir(parents=True, exist_ok=True)
        old_exe = self.root / "versions" / ("0" * 40) / "Scripts" / "labmon.exe"
        old_exe.parent.mkdir(parents=True, exist_ok=True)
        old_exe.write_text("old-exe", encoding="utf-8")
        with patch.object(Path, "symlink_to", side_effect=OSError("no symlink")):
            dist._install_win_entry(locked_dir, old_exe)
        with (patch.object(Path, "symlink_to", side_effect=OSError("no symlink")),
              patch.object(Path, "replace", side_effect=PermissionError("locked by running process"))):
            with self.assertRaises(dist.Unavailable):
                dist._install_win_entry(locked_dir, fake_exe)
        self.assertFalse((locked_dir / "labmon.cmd").exists(), "旧 exe 仍在时不应写入被遮蔽的 labmon.cmd")
        self.assertEqual(dist.resolve_fixed(locked_dir / "labmon.exe"), old_exe.resolve())
        # 未检测到任何 AI 客户端时，skill_status_lines 列出 ~/.cursor 并提醒 labmon skill sync
        empty_home = self.root / "empty_ai_home"
        empty_home.mkdir()
        with patch.object(Path, "home", return_value=empty_home), patch.dict(os.environ, {"XDG_DATA_HOME": str(empty_home / "data")}):
            empty_lines = "\n".join(dist.skill_status_lines())
        self.assertIn("~/.cursor", empty_lines)
        self.assertIn("labmon skill sync", empty_lines)
        # Windows 无软链权限回退复制：托管副本随版本自动更新、保留相对文档引用、不覆盖非托管固定入口，且漂移时 skill_status 报 stale_copy
        win_home = self.root / "win_home"
        (win_home / ".claude").mkdir(parents=True)
        pkg1 = self.root / "pkg_v1"
        pkg2 = self.root / "pkg_v2"
        for pkg, tag in ((pkg1, "v1"), (pkg2, "v2")):
            (pkg / "skills/lab-experiments").mkdir(parents=True)
            (pkg / "docs").mkdir(parents=True)
            (pkg / "README.md").write_text(f"# README {tag}\n", encoding="utf-8")
            (pkg / "docs/api.md").write_text(f"# API {tag}\n", encoding="utf-8")
            (pkg / "skills/lab-experiments/SKILL.md").write_text(
                f"# {tag}\n参见 [接口](../../docs/api.md) 与 [总览](../../README.md)\n", encoding="utf-8"
            )
        v1 = pkg1 / "skills/lab-experiments"
        v2 = pkg2 / "skills/lab-experiments"
        with (patch.object(dist, "_is_win", return_value=True),
              patch.object(Path, "home", return_value=win_home),
              patch.dict(os.environ, {"XDG_DATA_HOME": str(win_home / "data")}),
              patch.object(Path, "symlink_to", side_effect=OSError("no symlink privilege"))):
            # 非托管固定入口在未传 force 时绝不被覆盖
            fixed_dir = win_home / "data/labmon/skills/lab-experiments"
            fixed_dir.mkdir(parents=True)
            (fixed_dir / "custom.txt").write_text("user-owned", encoding="utf-8")
            warn_notes = dist._link_skill(v1)
            self.assertTrue(any("已被占用" in n for n in warn_notes))
            self.assertTrue((fixed_dir / "custom.txt").is_file())
            shutil.rmtree(fixed_dir)
            # 正常安装与自动更新
            dist._link_skill(v1)
            client_skill = win_home / ".claude/skills/lab-experiments"
            self.assertIn("_refs/docs/api.md", (client_skill / "SKILL.md").read_text(encoding="utf-8"))
            self.assertTrue((client_skill / "_refs/docs/api.md").is_file())
            self.assertTrue((client_skill / "_refs/README.md").is_file())
            self.assertTrue(dist.skill_status()["ok"])
            # 更新为 v2：无需 force 自动同步刷新固定入口与客户端托管副本
            dist._link_skill(v2)
            self.assertIn("# v2", (client_skill / "SKILL.md").read_text(encoding="utf-8"))
            self.assertIn("# API v2", (client_skill / "_refs/docs/api.md").read_text(encoding="utf-8"))
            self.assertTrue(dist.skill_status()["ok"])
            # 若客户端副本停留在旧版本，skill_status 报告 stale_copy
            (client_skill / dist.MANAGED_SKILL_MARK).write_text("outdated-sig\n", encoding="utf-8")
            st_drift = dist.skill_status()
            self.assertFalse(st_drift["ok"])
            self.assertEqual(st_drift["entries"][0]["status"], "stale_copy")
        # 模拟 Windows 无 os.fchmod：write_atomic(..., mode=0o600) 与 upsert_client_toml 正常写入
        import types
        from labmon import state as ST
        win_conf = self.root / "win_conf/client.toml"
        fake_os = types.SimpleNamespace(**{k: getattr(os, k) for k in dir(os) if k != "fchmod"})
        with patch.object(ST, "os", fake_os):
            dist.upsert_client_toml(url="https://board.example/pfx/", conf_path=win_conf, source="install.ps1")
        self.assertIn('url = "https://board.example/pfx"', win_conf.read_text(encoding="utf-8"))
        # client.servers() 显式按 UTF-8 读取含中文注释的 client.toml（即使默认 locale 非 UTF-8）
        from labmon import client as CL
        with patch.dict(os.environ, {"LABMON_CLIENT": str(win_conf)}):
            self.assertEqual([s["url"] for s in CL.servers()], ["https://board.example/pfx"])
        # dist.ca_cert 拒绝私钥与非法内容
        with self.assertRaises(dist.Unavailable):
            dist.ca_cert(b"-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n")
        if shutil.which("openssl"):
            ca_crt = self.root / "ca_only.crt"
            ca_key = self.root / "ca_only.key"
            subprocess.run(
                ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                 "-subj", "/CN=test-ca", "-keyout", str(ca_key), "-out", str(ca_crt)],
                check=True, capture_output=True,
            )
            pem = ca_crt.read_bytes()
            self.assertEqual(dist.ca_cert(pem), pem)
            # 相对路径 --ca-file ./ca_only.crt 在切换目录前正确解析
            rel_home = self.root / "rel_ca_home"
            rel_env = {**env, "HOME": str(rel_home), "XDG_DATA_HOME": str(rel_home / ".local/share")}
            subprocess.run(
                ["bash", str(sh_path), "--repo", str(self.repo), "--url", "https://192.0.2.10:8443/", "--ca-file", "./ca_only.crt"],
                cwd=str(self.root), env=rel_env, capture_output=True, text=True, check=True,
            )
            rel_conf = tomllib.loads((rel_home / ".config/labmon/client.toml").read_text(encoding="utf-8"))
            self.assertTrue(Path(rel_conf["servers"][0]["ca"]).is_file())

    def test_skill_probe_handles_untrusted_mount_oserror(self):
        """#499：Windows 下遇到不受信任装入点（如 WinError 448）或 EACCES OSError 时，skill 体检与同步不中断主命令。"""
        import errno

        home, data = self.root / "win448-home", self.root / "win448-data"
        (home / ".claude/skills").mkdir(parents=True)
        (home / ".agents/skills").mkdir(parents=True)
        (home / ".gemini/config/skills").mkdir(parents=True)

        c = "d" * 40
        venv = data / "labmon/versions" / c
        pkg = venv / "lib/python3.11/site-packages/labmon"
        src = pkg / "skills/lab-experiments"
        src.mkdir(parents=True)
        (pkg / "_build.py").write_text(f'COMMIT = "{c}"\n', encoding="utf-8")
        (src / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")
        fixed = data / "labmon/skills/lab-experiments"
        fixed.parent.mkdir(parents=True)
        fixed.symlink_to(src)

        err_448 = OSError(errno.EACCES, "无法遍历不受信任的装入点")
        err_perm = OSError(errno.EACCES, "权限不足")

        # 1) _entry_state：软链 exists() 抛 OSError -> broken + error
        claude_link = home / ".claude/skills/lab-experiments"
        claude_link.symlink_to(fixed)
        orig_exists = Path.exists

        def bad_exists(p):
            if p == claude_link:
                raise err_448
            return orig_exists(p)

        with patch.object(Path, "exists", bad_exists):
            st = dist._entry_state(claude_link, fixed)
        self.assertEqual(st["status"], "broken")
        self.assertEqual(st["target"], str(fixed))
        self.assertIn("无法遍历不受信任的装入点", st["error"])

        # 2) _entry_state：软链子文件 SKILL.md 的 is_file() 抛 OSError -> broken + error
        orig_is_file = Path.is_file

        def bad_skill_is_file(p):
            if p == claude_link / "SKILL.md":
                raise err_perm
            return orig_is_file(p)

        with patch.object(Path, "is_file", bad_skill_is_file):
            st = dist._entry_state(claude_link, fixed)
        self.assertEqual(st["status"], "broken")
        self.assertIn("权限不足", st["error"])

        # 3) _entry_state：非软链 NTFS Junction（is_symlink=False）上 is_dir() 抛 OSError -> broken + error
        bad_junc = home / ".agents/skills/lab-experiments"
        bad_junc.mkdir()
        orig_is_dir = Path.is_dir

        def bad_junc_is_dir(p):
            if p == bad_junc:
                raise err_448
            return orig_is_dir(p)

        with patch.object(Path, "is_dir", bad_junc_is_dir):
            st = dist._entry_state(bad_junc, fixed)
        self.assertEqual(st["status"], "broken")
        self.assertIsNone(st["target"])
        self.assertIn("无法遍历不受信任的装入点", st["error"])

        # 4) _entry_state：Windows 托管副本在 _managed_sig() 读取/遍历抛 OSError -> broken + error
        win_copy = home / ".gemini/config/skills/lab-experiments"
        win_copy.mkdir()
        (win_copy / dist.MANAGED_SKILL_MARK).write_text("sig\n", encoding="utf-8")
        (win_copy / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")
        with patch.object(dist, "_is_win", return_value=True), \
                patch.object(dist, "_managed_sig", side_effect=err_perm):
            st = dist._entry_state(win_copy, fixed)
        self.assertEqual(st["status"], "broken")
        self.assertEqual(st["target"], str(fixed))
        self.assertIn("权限不足", st["error"])

        # 5) _skill_entries：单个客户端目录 is_dir() 抛 OSError 时跳过，不影响其余客户端
        def bad_claude_root(p):
            if p == home / ".claude":
                raise err_448
            return orig_is_dir(p)

        with patch.object(Path, "home", return_value=home), patch.object(Path, "is_dir", bad_claude_root):
            found = dist._skill_entries()
        self.assertNotIn(claude_link, found)
        self.assertIn(win_copy, found)

        # 6) _link_skill：单入口 OSError 隔离——软链 exists() 抛 OSError 按断链自动修复，非软链坏装入点输出可读提示并继续同步其余入口
        shutil.rmtree(win_copy)
        claude_link.unlink()
        claude_link.symlink_to(self.root / "untrusted-target")
        repaired = {"done": False}

        def bad_link_exists(p):
            if p == claude_link and not repaired["done"]:
                raise err_448
            return orig_exists(p)

        orig_sync_dir = dist._sync_dir

        def track_sync(dst, s):
            if dst == claude_link:
                repaired["done"] = True
            return orig_sync_dir(dst, s)

        with patch.dict(os.environ, {"HOME": str(home), "XDG_DATA_HOME": str(data)}), \
                patch.object(Path, "home", return_value=home), \
                patch.object(Path, "exists", bad_link_exists), \
                patch.object(Path, "is_dir", bad_junc_is_dir), \
                patch.object(dist, "_sync_dir", track_sync):
            notes = dist._link_skill(src)
        self.assertEqual(claude_link.readlink(), fixed)
        self.assertTrue(any("已自动修复断链" in n and str(claude_link) in n and "无法遍历不受信任的装入点" in n for n in notes))
        self.assertTrue(any("无法访问" in n and str(bad_junc) in n and "无法遍历不受信任的装入点" in n for n in notes))
        self.assertEqual(win_copy.readlink(), fixed)

        # 7) skill_status_lines / skill_problem_hint 透出简短 error 原因，且外层对意外 OSError 兜底不抛出
        sample = {
            "fixed": {"path": str(fixed), "status": "ok", "target": str(src)},
            "entries": [{"path": str(bad_junc), "status": "broken", "target": None, "error": "无法遍历不受信任的装入点"}],
            "ok": False,
        }
        lines = dist.skill_status_lines(sample)
        self.assertTrue(any("断链：无法遍历不受信任的装入点" in line for line in lines))
        with patch.object(dist, "installed", return_value=True):
            hint_inst = dist.skill_problem_hint(sample)
        self.assertIn("断链：无法遍历不受信任的装入点", hint_inst)
        with patch.object(dist, "installed", return_value=False):
            hint_dev = dist.skill_problem_hint(sample)
        self.assertIn("无法遍历不受信任的装入点", hint_dev)

        with patch.object(dist, "skill_status", side_effect=err_448):
            fb_lines = dist.skill_status_lines()
            fb_hint = dist.skill_problem_hint()
        self.assertTrue(any("体检失败" in line and "无法遍历不受信任的装入点" in line for line in fb_lines))
        self.assertIn("无法遍历不受信任的装入点", fb_hint)

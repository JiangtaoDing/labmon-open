"""客户端分发（#167）：使用者从看板下载命令行，版本与当前看板服务保持一致。

    GET /api/client/install.sh?base=<看板根地址>   一个 sh 脚本，嵌着 wheel、填好地址的 client.toml 与（[server] 配了 ca_cert 时）CA 证书：
                                                  sh labmon-install.sh 一条命令装好（用独立虚拟环境安装，不连 PyPI）
    GET /api/client/wheel                          只要 wheel（labmon update 用）

- wheel 只用 main 上已提交的文件（workerctl.DEPLOY_REF，同部署到服务器上的 worker）：git archive 取本包目录，标准库 zipfile 拼成纯 Python 的 wheel，
  不要 setuptools；版本 <pyproject 的版本>+g<提交前 7 位>，另放 labmon/_build.py（COMMIT 是完整提交号）。按提交缓存在内存里。
- 客户端的版本（version）：装的 wheel 里 _build.COMMIT；从仓库直接跑的是那个 checkout 的 HEAD。命令行每个请求带 X-Labmon-Client: <version>（client.HEADER），
  给 #199（看板认最低客户端版本、wait 自动更新）用；看板的版本是 /api/me 的 commit（在跑的代码）。
- skill 随客户端分发（#57、#335）：wheel 里照仓库的相对位置带上 skills/lab-experiments，连同它链接到的 README.md、docs/*.md、examples/（MIRROR，放在包目录下，
  SKILL 里的 ../../docs/… 在装好的那份里也打得开）。装好后固定入口 <数据目录>/skills/lab-experiments（skill_entry）指到这一版的那份、跟着命令一起切换；
  ~/.claude/skills、~/.codex/skills（或 ~/.agents/skills）、~/.gemini/config/skills、~/.cursor/skills 下的入口指着固定入口（_skill_entries、_link_skill），缺失与断链自动补修，
  已有旧副本或外部软链默认告警不覆盖，支持 force=True 一键覆盖；skill_status 统一体检各入口状态。wait 换版本及服务端/客户端版本漂移比对均复用 skill_changes。
"""
from __future__ import annotations

import base64
import contextlib
try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]
import functools
import hashlib
import io
import json
import os
import re
import shutil
import ssl
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import tomllib
import zipfile
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote, unquote, urlsplit

from .config import COMMIT_RE, ConfigError, _blocks, _set_keys, _toml_val, fmt_time, host_pair
from .state import load_json, save_json, write_atomic
from .worker import osutil
from .workerctl import DEPLOY_REF

HERE = Path(__file__).resolve().parent
NAME = "labmon"
SKILL = "lab-experiments"
SKILL_REL = f"skills/{SKILL}"
MIRROR = ("README.md", "docs", "examples", SKILL_REL)   # 照仓库的相对位置放进包目录；docs 只取一级的 .md
_CACHE: dict = {}
_LOCK = threading.Lock()


class Unavailable(Exception):
    """取不到 main 上的代码（不是 git checkout、git 出错）：看板回 503 与这句。"""


def installed() -> bool:
    """这份命令行是不是看板发的 wheel 装的（有 _build.py）；仓库里直接跑的不是（更新靠 git pull，不用 labmon update）。"""
    return (HERE / "_build.py").is_file()


@functools.cache
def version() -> str:
    """这份命令行是哪个提交：wheel 装的取 _build.COMMIT；仓库里直接跑的取 HEAD；都没有是 dev。一个进程里只算一次。"""
    try:
        from . import _build      # type: ignore[attr-defined]  # 只在看板发的 wheel 里有
        return str(_build.COMMIT)
    except ImportError:
        pass
    try:
        r = subprocess.run(["git", "-C", str(HERE), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return "dev"
    return r.stdout.strip() if r.returncode == 0 and r.stdout.strip() else "dev"


def short(c: str | None) -> str:
    return (c or "?")[:7]


def _git(*args: str, binary: bool = False, cwd: str | None = None):
    try:
        r = subprocess.run(["git", "-C", cwd or str(HERE), *args], capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        raise Unavailable(f"读不了代码：{e}") from e
    if r.returncode:
        raise Unavailable(f"git {args[0]} 失败：{r.stderr.decode(errors='replace').strip()[-200:] or r.returncode}")
    return r.stdout if binary else r.stdout.decode().strip()


@functools.lru_cache(maxsize=4)
def history(commit: str) -> frozenset[str]:
    """运行提交的祖先（含自身）。部署更新分支指针时，正在运行的提交历史不变。"""
    if not COMMIT_RE.fullmatch(commit):
        return frozenset()
    return frozenset(_git("rev-list", commit).splitlines())


@functools.lru_cache(maxsize=4)
def supported_history(running: str, minimum: str) -> frozenset[str]:
    """最低版本与从它走到运行版本的提交。每个部署版本对只读一次 Git。"""
    if minimum not in history(running):
        return frozenset()
    return frozenset(_git("rev-list", "--ancestry-path", f"{minimum}..{running}").splitlines()) | {minimum}


def client_status(commit: str | None, running: str | None, minimum: str | None) -> str | None:
    """令牌版本的状态与最低版本门槛。未知或较新的提交不会触发自动换包。"""
    if not commit or not running:
        return None
    try:
        if commit not in history(running):
            return "unknown"
        if minimum and commit not in supported_history(running, minimum):
            return "below_minimum"
        return "current" if commit == running else "outdated"
    except Unavailable:
        return "unknown"


def _dist_version(commit: str) -> str:
    try:
        ver = tomllib.loads(_git("show", f"{commit}:pyproject.toml"))["project"]["version"]
    except (KeyError, tomllib.TOMLDecodeError) as e:
        raise Unavailable("提交里的 pyproject.toml 没有项目版本") from e
    if not isinstance(ver, str) or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)+", ver):
        raise Unavailable("提交里的项目版本格式不对")
    return f"{ver}+g{commit[:7]}"


def wheel_name_ok(name: str, commit: str) -> bool:
    return bool(COMMIT_RE.fullmatch(commit) and re.fullmatch(
        rf"{NAME}-[0-9]+(?:\.[0-9]+)+\+g{commit[:7]}-py3-none-any\.whl", name
    ))


def _hash(data: bytes) -> str:
    return "sha256=" + base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()


def _tar_files(tar: bytes) -> list[tuple[str, bytes]]:
    with tarfile.open(fileobj=io.BytesIO(tar)) as tf:
        return [(f"{NAME}/{m.name.removeprefix('./')}", tf.extractfile(m).read())
                for m in tf.getmembers() if m.isfile() and "__pycache__" not in m.name]


def wheel(commit: str | None) -> tuple[str, bytes, str]:
    """从服务启动的同一个已提交版本打包。该提交必须在 main 上。"""
    if not commit or not COMMIT_RE.fullmatch(commit):
        raise Unavailable("看板没有已提交的运行版本")
    with _LOCK:
        if _CACHE.get("commit") == commit:
            return _CACHE["name"], _CACHE["data"], commit
        try:
            _git("merge-base", "--is-ancestor", commit, DEPLOY_REF)
        except Unavailable as e:
            raise Unavailable("看板的运行版本不在 main 上") from e
        prefix = _git("rev-parse", "--show-prefix")
        top = _git("rev-parse", "--show-toplevel")
        tar = _git("archive", "--format=tar", f"{commit}:{prefix}", binary=True, cwd=top)
        ver = _dist_version(commit)
        di = f"{NAME}-{ver}.dist-info"
        files = _tar_files(tar)
        names = [n for n in _git("ls-tree", "-rz", "--name-only", commit, "--", *MIRROR, cwd=top).split("\0")
                 if n and (not n.startswith("docs/") or (n.endswith(".md") and n.count("/") == 1))]
        if names:
            files += _tar_files(_git("archive", "--format=tar", commit, "--", *names, binary=True, cwd=top))
        files.append((f"{NAME}/_build.py", f'"""看板发的客户端是哪个提交（dist.wheel 写的）。"""\nCOMMIT = "{commit}"\n'.encode()))
        files += [(f"{di}/METADATA", f"Metadata-Version: 2.1\nName: {NAME}\nVersion: {ver}\nSummary: labmon 命令行（看板发的）\nRequires-Python: >=3.11\n".encode()),
                  (f"{di}/WHEEL", b"Wheel-Version: 1.0\nGenerator: labmon.dist\nRoot-Is-Purelib: true\nTag: py3-none-any\n"),
                  (f"{di}/entry_points.txt", f"[console_scripts]\n{NAME} = {NAME}.__main__:main\n".encode())]
        rec = "".join(f"{n},{_hash(d)},{len(d)}\n" for n, d in files) + f"{di}/RECORD,,\n"
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            for n, d in files + [(f"{di}/RECORD", rec.encode())]:
                z.writestr(zipfile.ZipInfo(n, (1980, 1, 1, 0, 0, 0)), d, zipfile.ZIP_DEFLATED)
        name = f"{NAME}-{ver}-py3-none-any.whl"
        _CACHE.update(commit=commit, name=name, data=buf.getvalue())
        return name, _CACHE["data"], commit


BASE_RE = re.compile(r"https?://(?:[a-zA-Z0-9.-]+|\[[a-fA-F0-9:.]+\])(?::[0-9]+)?(?:/[a-zA-Z0-9_.~/-]*)?")
CERT_RE = re.compile(rb"-----BEGIN CERTIFICATE-----[A-Za-z0-9+/=\r\n]+-----END CERTIFICATE-----")


def parse_base(base: str) -> tuple[str, str] | None:
    """安装配置只接受能写进 TOML 的根地址，具体入口与 Host 由看板核对。"""
    if not BASE_RE.fullmatch(base):
        return None
    try:
        url = urlsplit(base)
        if not url.hostname or url.port == 0 or {".", ".."} & set(url.path.split("/")):
            return None
    except ValueError:
        return None
    return url.scheme, url.netloc


def _ca_name(pem: bytes) -> str:
    """只附可读的公钥证书。文件名按内容定，避免覆盖已有配置正在用的证书。"""
    if CERT_RE.sub(b"", pem).strip() or not CERT_RE.search(pem):
        raise Unavailable("[server] ca_cert 要是 PEM 公钥证书")
    try:
        ssl.create_default_context(cadata=pem.decode("ascii"))
    except (ssl.SSLError, UnicodeError) as e:
        raise Unavailable("[server] ca_cert 读不了 PEM 公钥证书") from e
    return f"labmon-ca-{hashlib.sha256(pem).hexdigest()[:16]}.crt"


def ca_cert(pem: bytes) -> bytes:
    """校验并返回纯 PEM 公钥证书字节（/api/client/ca.crt 与离线脚本共用唯一校验规则，绝不含私钥）。"""
    _ca_name(pem)
    return pem


def server_url_key(raw: object) -> tuple[str, tuple[str, int], str] | None:
    """将 client.toml 入口根地址规范为 (scheme, (host, port), path)（全仓唯一 URL 等价与同主机匹配口径，#867）。
    主机名不区分大小写、默认端口归一（https->443、http->80）、去除尾斜杠、保留路径大小写；拒绝含 userinfo/query/fragment 或非法主机/端口。"""
    if not isinstance(raw, str) or not raw:
        return None
    u = raw.strip().rstrip("/")
    sp = urlsplit(u)
    scheme = sp.scheme.lower()
    if scheme not in ("http", "https") or sp.username is not None or sp.password is not None or sp.query or sp.fragment:
        return None
    hp = host_pair(sp.netloc, 443 if scheme == "https" else 80)
    if hp is None or not (1 <= hp[1] <= 65535):
        return None
    return scheme, hp, sp.path


def _server_entries(base: str, public: bool, peer_base: str | None = None) -> list[tuple[str, bool]]:
    """把当前入口与可选另一入口排成 [(url, is_public), ...]：内网在前、公网在后，按唯一 server_url_key 去重。"""
    if not parse_base(base) or (public and not base.startswith("https://")):
        raise Unavailable("看板的根地址不对")
    cur = base.rstrip("/")
    out: list[tuple[str, bool]] = [(cur, public)]
    if peer_base:
        peer_public = not public
        if not parse_base(peer_base) or (peer_public and not peer_base.startswith("https://")):
            raise Unavailable("看板的另一入口地址不对")
        peer = peer_base.rstrip("/")
        cur_k, peer_k = server_url_key(cur), server_url_key(peer)
        if cur_k is None or peer_k is None or peer_k != cur_k:
            out = [(peer, False), (cur, True)] if public else [(cur, False), (peer, True)]
    return out


def client_toml(base: str, ca_name: str | None, public: bool, t: float, *, peer_base: str | None = None) -> str:
    """按下载时用的入口（及可选另一入口）生成 client.toml：同时配了双入口时内网排前、公网排后。"""
    entries = _server_entries(base, public, peer_base)
    hint = "内网入口在前、公网入口在后，内网连不上自动回退公网。" if len(entries) > 1 else "有别的入口可再加一节 [[servers]]，内网写在前面。"
    lines = [f"# labmon 命令行连哪个看板（{base} 发的，{time.strftime('%Y-%m-%d %H:%M', time.localtime(t))}）。{hint}"]
    for i, (url, is_pub) in enumerate(entries):
        if i:
            lines.append("")
        lines += ["[[servers]]", f'url = "{url}"']
        if is_pub:
            lines += ['# cert = "~/.config/labmon/ca/<设备名>.crt"   # 公网入口的客户端证书由管理员签发',
                      '# key = "~/.config/labmon/ca/<设备名>.key"']
        elif url.startswith("https://"):
            if ca_name:
                lines.append(f'ca = "~/.config/labmon/ca/{ca_name}"')
            else:
                lines.append('# ca = "~/.config/labmon/ca/ca.crt"   # 私有 CA：向看板管理员领取签发内网入口证书的 CA 公钥后启用')
    return "\n".join(lines) + "\n"


def _heredoc(tag: str, data: bytes) -> str:
    b = base64.b64encode(data).decode()
    return "\n".join(b[i:i + 76] for i in range(0, len(b), 76)) + f"\n{tag}\n"


class Installed(NamedTuple):
    fixed: Path                 # 固定的命令入口
    path_entry: Path            # PATH 里的入口（~/.local/bin/labmon，可能是别的安装）
    skill: Path | None          # 这一版的 skill 目录（包里没带的旧版本是 None）
    notes: list[str]            # skill 入口的提示（已有的没改、新建了哪个）


def _is_win() -> bool:
    return os.name == "nt" or sys.platform == "win32"


def _data_root() -> Path:
    if os.environ.get("XDG_DATA_HOME"):
        return Path(os.environ["XDG_DATA_HOME"]) / NAME
    if _is_win():
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData/Local"))
        return base / NAME
    return Path.home() / ".local/share" / NAME


def _venv_root(pkg: Path) -> Path | None:
    """从包目录（HERE）反推所属 versions/<commit> 目录，兼容 POSIX 与 Windows venv 布局。"""
    p = pkg.resolve()
    for idx in (2, 3):
        if len(p.parents) > idx and (p.parents[idx] / "ready").exists():
            return p.parents[idx]
    idx = 2 if _is_win() else 3
    return p.parents[idx] if len(p.parents) > idx else None


def skill_entry() -> Path:
    """skill 的固定入口：软链（Windows 无软链权限时为目录副本），指着当前版本里的那份（随命令一起切换）。"""
    return _data_root() / "skills" / SKILL


def skill_of(pkg: Path) -> Path:
    return pkg / "skills" / SKILL


@contextlib.contextmanager
def _install_lock(root: Path):
    root.mkdir(parents=True, exist_ok=True)
    with (root / "install.lock").open("a") as lock:
        tok = osutil.lock_file(lock)
        try:
            yield
        finally:
            osutil.unlock_file(tok)


def _swap(link: Path, target: Path) -> None:
    """先建好再改名：别的进程看到的入口要么是旧的、要么是新的。"""
    pending = link.with_name(f".{link.name}.next")
    pending.unlink(missing_ok=True)
    pending.symlink_to(target, target_is_directory=target.is_dir())
    pending.replace(link)


MANAGED_SKILL_MARK = ".labmon-managed"
WIN_TARGET_MARK = ".labmon-target"


def path_entry_points_to_fixed(path_entry: Path, fixed: Path) -> bool:
    """判定 PATH 入口是否已指向固定命令入口：Windows 下两者本就是同一路径，POSIX 下须为指向 fixed 的软链。"""
    if path_entry == fixed:
        return True
    return path_entry.is_symlink() and path_entry.readlink() == fixed


def _win_fixed_entry(bin_dir: Path) -> Path | None:
    """查找 Windows 固定命令入口：优先原生 labmon.exe，兼容历史 labmon.cmd。"""
    for suffix in (".exe", ".cmd"):
        p = bin_dir / f"{NAME}{suffix}"
        if p.is_file() or p.is_symlink():
            return p
    return None


def _win_cmd_content(cmd: Path) -> str:
    """生成回退用 Windows .cmd 包装（仅在原生 .exe 入口无法创建时使用），关闭延迟展开。"""
    s = str(cmd)
    if any(ch in s for ch in ('"', "\r", "\n")):
        raise Unavailable(f"命令路径含非法字符：{s}")
    return f'@echo off\r\nsetlocal DisableDelayedExpansion\r\n"{s}" %*\r\n'


def _install_win_entry(bin_dir: Path, cmd: Path) -> Path:
    """在 Windows bin 目录原子放置固定命令入口：优先原生 labmon.exe（彻底绕开 cmd.exe 对 |/&/% 的二次转义）。
    若目录内尚无 labmon.exe 且无法创建 .exe，安全回退 labmon.cmd；若已有旧 labmon.exe 但无法替换或改名，明确抛 Unavailable 避免新 .cmd 被旧 .exe 遮蔽。"""
    exe = bin_dir / f"{NAME}.exe"
    old_cmd = bin_dir / f"{NAME}.cmd"
    mark = bin_dir / WIN_TARGET_MARK
    backup = bin_dir / f".{NAME}.exe.old"
    try:
        backup.unlink(missing_ok=True)
    except OSError:
        pass
    try:
        _swap(exe, cmd)
    except OSError:
        pending = bin_dir / f".{NAME}.exe.next"
        moved_old = False
        try:
            pending.unlink(missing_ok=True)
            try:
                os.link(cmd, pending)
            except OSError:
                shutil.copy2(cmd, pending)
            try:
                pending.replace(exe)
            except OSError:
                try:
                    backup.unlink(missing_ok=True)
                except OSError:
                    pass
                if os.path.lexists(exe):
                    exe.replace(backup)
                    moved_old = True
                pending.replace(exe)
                moved_old = False
        except OSError as err:
            if moved_old and not os.path.lexists(exe) and os.path.lexists(backup):
                try:
                    backup.replace(exe)
                except OSError:
                    pass
            try:
                pending.unlink(missing_ok=True)
            except OSError:
                pass
            if os.path.lexists(exe):
                raise Unavailable(
                    f"无法更新固定命令入口 {exe}（可能正被占用或权限不足）：{_os_err(err)}；请关闭其他正在运行的 labmon 终端后重试"
                ) from err
            write_atomic(old_cmd, _win_cmd_content(cmd))
            try:
                mark.unlink(missing_ok=True)
            except OSError:
                pass
            return old_cmd
    write_atomic(mark, str(cmd) + "\n")
    try:
        old_cmd.unlink(missing_ok=True)
    except OSError:
        pass
    return exe


def resolve_fixed(fixed: Path) -> Path:
    """解析固定命令入口对应的实际可执行文件（POSIX 软链 / Windows 原生 .exe 或回退 .cmd 统一返回 versions/<commit>/{bin,Scripts}/labmon）。"""
    if fixed.is_symlink():
        return fixed.resolve()
    if fixed.suffix.lower() == ".exe" and fixed.is_file():
        mark = fixed.parent / WIN_TARGET_MARK
        if mark.is_file():
            raw = mark.read_text(encoding="utf-8", errors="ignore").strip()
            if raw:
                return Path(raw).resolve()
    if fixed.suffix.lower() == ".cmd" and fixed.is_file():
        text = fixed.read_text(encoding="utf-8", errors="ignore")
        m = re.search(r'"([^"]+(?:labmon(?:\.exe)?))"', text, re.IGNORECASE)
        if m:
            return Path(m.group(1)).resolve()
    return fixed.resolve()


def _managed_sig(src: Path) -> str:
    """生成 skill 目录的托管签名（用于 Windows 无软链权限回退复制后的版本比对与自动刷新）。"""
    mark = src / MANAGED_SKILL_MARK
    if mark.is_file():
        return mark.read_text(encoding="utf-8", errors="ignore").strip()
    h = hashlib.sha256()
    for p in sorted(src.rglob("*")):
        if not p.is_file() or p.name == MANAGED_SKILL_MARK:
            continue
        rel = p.relative_to(src).as_posix()
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(p.read_bytes())
        h.update(b"\0")
    return h.hexdigest()


_DOC_LINK_RE = re.compile(r"\.\./\.\./(README\.md|docs/|examples/)")


def _materialize_refs(dst: Path, src: Path) -> None:
    """Windows 回退复制 skill 目录时，一并保留 SKILL.md 引用的 README/docs/examples 相对文档布局。"""
    if (dst / "_refs").is_dir():
        return
    pkg = src.parent.parent
    refs = dst / "_refs"
    copied = False
    for name in ("README.md", "docs", "examples"):
        item = pkg / name
        if not item.exists():
            continue
        refs.mkdir(parents=True, exist_ok=True)
        out = refs / name
        if item.is_dir():
            shutil.copytree(item, out, dirs_exist_ok=True)
        else:
            shutil.copy2(item, out)
        copied = True
    if not copied:
        return
    for md in dst.rglob("*.md"):
        if "_refs" in md.relative_to(dst).parts:
            continue
        text = md.read_text(encoding="utf-8")
        rewritten = _DOC_LINK_RE.sub(r"_refs/\1", text)
        if rewritten != text:
            md.write_text(rewritten, encoding="utf-8")


def _sync_dir(dst: Path, src: Path) -> None:
    """尽量原子软链 dst -> src；Windows 无目录软链权限时安全回退为受托管目录复制（带 .labmon-managed 签名与 _refs 文档）。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    try:
        _swap(dst, src)
    except OSError:
        if not _is_win():
            raise
        sig = _managed_sig(src)
        if os.path.lexists(dst):
            _remove_path(dst)
        shutil.copytree(src, dst)
        _materialize_refs(dst, src)
        (dst / MANAGED_SKILL_MARK).write_text(sig + "\n", encoding="utf-8")


SKILL_STATUS_TEXT = {
    "ok": "正常",
    "missing": "缺失",
    "broken": "断链",
    "stale_copy": "旧副本/外部软链",
    "no_skill": "缺少 SKILL.md",
}


def _os_err(err: OSError) -> str:
    return err.strerror or str(err)


def _probe(path: Path, attr: str):
    """安全调用 Path 探测方法（exists/is_dir/is_file/is_symlink/readlink），捕获 Windows WinError 448/1920 或 EACCES 等 OSError。"""
    try:
        return getattr(path, attr)(), None
    except OSError as err:
        return None, err


def _path_is(path: Path, attr: str) -> bool:
    return bool(_probe(path, attr)[0])


def _entry_label(info: dict) -> str:
    text = SKILL_STATUS_TEXT.get(info["status"], info["status"])
    return f"{text}：{info['error']}" if info.get("error") else text


def _skill_entries() -> list[Path]:
    """各客户端的 skill 入口：装了 Claude Code（~/.claude）、Codex（~/.agents 或 ~/.codex）、Gemini/Antigravity（~/.gemini）、Cursor（~/.cursor）的才建；已有 ~/.codex/skills 下的就只认那个。"""
    home = Path.home()
    out = [home / ".claude/skills" / SKILL] if _path_is(home / ".claude", "is_dir") else []
    codex = home / ".codex/skills" / SKILL
    if os.path.lexists(codex):
        out.append(codex)
    elif _path_is(home / ".agents", "is_dir") or _path_is(home / ".codex", "is_dir"):
        out.append(home / ".agents/skills" / SKILL)
    if _path_is(home / ".gemini", "is_dir"):
        out.append(home / ".gemini/config/skills" / SKILL)
    if _path_is(home / ".cursor", "is_dir"):
        out.append(home / ".cursor/skills" / SKILL)
    return out


def _remove_path(p: Path) -> None:
    if _path_is(p, "is_symlink") or not _path_is(p, "is_dir"):
        p.unlink()
    else:
        shutil.rmtree(p)


def _entry_state(path: Path, fixed: Path | None) -> dict:
    """核对单个入口状态：fixed 为 None 时测固定入口本身，否则测客户端入口。"""
    is_fixed = fixed is None
    if not os.path.lexists(path):
        st = "no_skill" if (is_fixed and installed() and not _path_is(skill_of(HERE) / "SKILL.md", "is_file")) else "missing"
        return {"path": str(path), "status": st, "target": None}
    is_link, err = _probe(path, "is_symlink")
    if err is not None:
        return {"path": str(path), "status": "broken", "target": None, "error": _os_err(err)}
    if is_link:
        target, err = _probe(path, "readlink")
        if err is not None:
            return {"path": str(path), "status": "broken", "target": None, "error": _os_err(err)}
        exists, err = _probe(path, "exists")
        if err is not None:
            return {"path": str(path), "status": "broken", "target": str(target), "error": _os_err(err)}
        if not exists:
            return {"path": str(path), "status": "broken", "target": str(target)}
        if not is_fixed and target != fixed:
            return {"path": str(path), "status": "stale_copy", "target": str(target)}
        has_skill, err = _probe(path / "SKILL.md", "is_file")
        if err is not None:
            return {"path": str(path), "status": "broken", "target": str(target), "error": _os_err(err)}
        if not has_skill:
            return {"path": str(path), "status": "no_skill", "target": str(target)}
        return {"path": str(path), "status": "ok", "target": str(target)}
    is_dir, err = _probe(path, "is_dir")
    if err is not None:
        return {"path": str(path), "status": "broken", "target": None, "error": _os_err(err)}
    if _is_win() and is_dir:
        has_mark, err = _probe(path / MANAGED_SKILL_MARK, "is_file")
        if err is not None:
            return {"path": str(path), "status": "broken", "target": None, "error": _os_err(err)}
        has_skill, err = _probe(path / "SKILL.md", "is_file")
        if err is not None:
            return {"path": str(path), "status": "broken", "target": None, "error": _os_err(err)}
        if has_mark and has_skill:
            if is_fixed:
                return {"path": str(path), "status": "ok", "target": None}
            if fixed is not None:
                fixed_ok, err = _probe(fixed, "exists")
                if err is not None:
                    return {"path": str(path), "status": "broken", "target": str(fixed), "error": _os_err(err)}
                if fixed_ok:
                    try:
                        same = _managed_sig(path) == _managed_sig(fixed)
                    except OSError as err:
                        return {"path": str(path), "status": "broken", "target": str(fixed), "error": _os_err(err)}
                    if same:
                        return {"path": str(path), "status": "ok", "target": str(fixed)}
    return {"path": str(path), "status": "stale_copy", "target": None}


def skill_status() -> dict:
    """唯一 skill 入口体检：核对固定入口 skill_entry() 与各已安装客户端入口状态。"""
    fixed = skill_entry()
    fixed_info = _entry_state(fixed, None)
    entries = [_entry_state(e, fixed) for e in _skill_entries()]
    ok = fixed_info["status"] == "ok" and all(x["status"] == "ok" for x in entries)
    return {"fixed": fixed_info, "entries": entries, "ok": ok}


def skill_status_lines(st: dict | None = None) -> list[str]:
    """把 skill_status() 排成可读的体检摘要行（labmon update、labmon skill status/sync 共用）。"""
    try:
        st = skill_status() if st is None else st
    except OSError as err:
        return [f"提示：skill 入口体检失败（{_os_err(err)}），不影响主命令执行"]
    f = st["fixed"]
    lines = [f"skill 固定入口：{f['path']} [{_entry_label(f)}]" +
             (f" -> {f['target']}" if f.get("target") else "")]
    if not st["entries"]:
        lines.append("客户端入口：未检测到 ~/.claude、~/.agents、~/.codex、~/.gemini 或 ~/.cursor；后续新装 AI 客户端后运行 labmon skill sync 自动落位")
    for e in st["entries"]:
        extra = f" -> {e['target']}" if e.get("target") else ""
        lines.append(f"客户端入口：{e['path']} [{_entry_label(e)}]{extra}")
    has_stale = f["status"] == "stale_copy" or any(e["status"] == "stale_copy" for e in st["entries"])
    has_missing_or_broken = (f["status"] in ("missing", "broken") or
                             any(e["status"] in ("missing", "broken") for e in st["entries"]))
    if has_stale:
        lines.append("告警：检测到旧副本或指向其他位置的 skill 入口，运行 labmon update --force-skill（或 labmon skill sync --force）一键覆盖为随命令行更新的入口")
    elif has_missing_or_broken:
        lines.append("提示：检测到缺失或断链的 skill 入口，运行 labmon skill sync（或 labmon update）自动修复")
    return lines


def skill_problem_hint(st: dict | None = None) -> str | None:
    """本地 skill 入口有异常时返回一句简短提示；正常返回 None。
    仓库直跑模式（not installed()）下不要求走固定入口，只对客户端断链给出提醒。"""
    try:
        st = skill_status() if st is None else st
        if not installed():
            broken = [f"{e['path']}（{e['error']}）" if e.get("error") else e["path"]
                      for e in st["entries"] if e["status"] == "broken"]
            if not broken:
                return None
            return f"检测到断链的 skill 入口（{', '.join(broken)}），请检查软链目标并重读 SKILL.md"
        bad = []
        if st["fixed"]["status"] != "ok":
            bad.append(f"固定入口 {st['fixed']['path']}（{_entry_label(st['fixed'])}）")
        for e in st["entries"]:
            if e["status"] != "ok":
                bad.append(f"{e['path']}（{_entry_label(e)}）")
        if not bad:
            return None
        need_force = st["fixed"]["status"] == "stale_copy" or any(e["status"] == "stale_copy" for e in st["entries"])
        fix = "labmon update --force-skill（或 labmon skill sync --force）" if need_force else "labmon skill sync（或 labmon update）"
        return f"本地 skill 入口异常：{'；'.join(bad)}；运行 {fix} 修复并重读 {skill_entry()}/SKILL.md"
    except OSError as err:
        return f"本地 skill 入口体检失败（{_os_err(err)}），请检查客户端 skills 目录权限或装入点"


def _link_skill(src: Path, *, force: bool = False) -> list[str]:
    """固定入口指到 src；各客户端入口缺失或断链时自动建/修，已有旧副本或指向别处时默认告警不覆盖、force=True 一键覆盖。持 install.lock 调。"""
    if not _path_is(src / "SKILL.md", "is_file"):
        return []
    fixed = skill_entry()
    fixed_link, err = _probe(fixed, "is_symlink")
    if err is not None:
        return [f"skill 固定入口 {fixed} 检查失败（{_os_err(err)}）"]
    if os.path.lexists(fixed) and not fixed_link:
        fixed_dir, dir_err = _probe(fixed, "is_dir")
        if dir_err is not None and not force:
            return [f"告警：skill 固定入口 {fixed} 无法访问（{_os_err(dir_err)}），没有更新；请检查装入点或权限，或运行 labmon update --force-skill（或 labmon skill sync --force）尝试覆盖"]
        managed_fixed = _is_win() and bool(fixed_dir) and _path_is(fixed / MANAGED_SKILL_MARK, "is_file")
        if not force and not managed_fixed:
            return [f"告警：skill 固定入口 {fixed} 已被占用，没有更新；运行 labmon update --force-skill（或 labmon skill sync --force）一键覆盖，或移开后跑 labmon update"]
        try:
            _remove_path(fixed)
        except OSError as err:
            return [f"skill 固定入口 {fixed} 没能覆盖（{_os_err(err)}）"]
    try:
        fixed.parent.mkdir(parents=True, exist_ok=True)
        _sync_dir(fixed, src)
    except OSError as err:
        return [f"skill 固定入口 {fixed} 没能更新（{_os_err(err)}）"]
    entries, notes = _skill_entries(), []
    for e in entries:
        is_link, link_err = _probe(e, "is_symlink")
        if link_err is not None:
            notes.append(f"告警：{e} 检查失败（{_os_err(link_err)}），已跳过")
            continue
        if is_link:
            target, target_err = _probe(e, "readlink")
            exists, exists_err = _probe(e, "exists")
            if target_err is None and target == fixed and exists_err is None and exists:
                continue
            if target_err is not None or exists_err is not None or not exists:          # 断链或目标不可访问：默认自动修复
                if target_err is not None:
                    old_desc = f"原链接异常：{_os_err(target_err)}"
                elif exists_err is not None:
                    old_desc = f"原指向 {target}，{_os_err(exists_err)}"
                else:
                    old_desc = f"原指向 {target}"
                try:
                    _sync_dir(e, fixed)
                except OSError as err:
                    notes.append(f"{e} 断链没能修复（{_os_err(err)}），把 {fixed} 软链到所用客户端的 skills 目录")
                    continue
                notes.append(f"已自动修复断链 {e}（{old_desc} → 现指向 {fixed}）")
                continue
            now = f"指向 {target}"
        elif os.path.lexists(e):
            is_dir, dir_err = _probe(e, "is_dir")
            if dir_err is not None:
                if not force:
                    notes.append(f"告警：{e} 无法访问（{_os_err(dir_err)}），没改；请检查装入点或权限，或运行 labmon update --force-skill（或 labmon skill sync --force）尝试覆盖")
                    continue
                now = f"无法访问：{_os_err(dir_err)}"
            else:
                if _is_win() and is_dir:
                    has_mark, mark_err = _probe(e / MANAGED_SKILL_MARK, "is_file")
                    if mark_err is not None:
                        if not force:
                            notes.append(f"告警：{e} 无法访问（{_os_err(mark_err)}），没改；请检查装入点或权限，或运行 labmon update --force-skill（或 labmon skill sync --force）尝试覆盖")
                            continue
                        now = f"无法访问：{_os_err(mark_err)}"
                    elif has_mark:
                        try:
                            _sync_dir(e, fixed)
                        except OSError as err:
                            notes.append(f"{e} 同步更新失败（{_os_err(err)}）")
                        continue
                    else:
                        now = "是旧副本目录或文件"
                else:
                    now = "是旧副本目录或文件"
        else:
            try:
                _sync_dir(e, fixed)
            except OSError as err:                     # 建不了只提示：命令已切换好，不能因此报成装失败
                notes.append(f"{e} 建不了（{_os_err(err)}），把 {fixed} 软链到所用客户端的 skills 目录")
                continue
            notes.append(f"已把 skill 装到 {e}（指向 {fixed}，随命令行更新）")
            continue
        if not force:
            notes.append(f"告警：{e} 已有（{now}），没改；运行 labmon update --force-skill（或 labmon skill sync --force）一键覆盖为随命令行更新的入口")
            continue
        try:
            _remove_path(e)
            _sync_dir(e, fixed)
        except OSError as err:
            notes.append(f"{e} 强制覆盖失败（{_os_err(err)}）")
            continue
        notes.append(f"已强制覆盖 {e}（原为 {now} → 现指向 {fixed}，随命令行更新）")
    if not entries:
        notes.append(f"skill 在 {fixed}（随命令行更新）：未检测到 ~/.claude、~/.agents、~/.codex、~/.gemini 或 ~/.cursor；后续新装 AI 客户端后运行 labmon skill sync 自动落位，或把它软链到所用客户端的 skills 目录")
    return notes


def ensure_skill(*, force: bool = False) -> list[str]:
    """命令入口指着这一版时，把 skill 入口也指到这一版：旧版本换过来的那次是旧代码装的、没建 skill 入口（labmon update、wait 换版本、labmon skill sync 调）。"""
    if not installed():
        return []
    root = _data_root()
    try:
        with _install_lock(root):
            cur = _venv_root(HERE)
            if cur is None:
                return []
            if _is_win():
                shim = _win_fixed_entry(root / "bin")
                if shim is None or resolve_fixed(shim).parent.parent != cur:
                    return []
            elif resolve_fixed(root / "bin" / NAME).parent.parent != cur:
                return []
            return _link_skill(skill_of(HERE), force=force)
    except (OSError, IndexError):
        return []


def install_wheel(wheel_path: Path, commit: str, *, force_skill: bool = False) -> Installed:
    """把 wheel 装进独立环境，验证通过后原子切换命令与 skill 的固定入口（兼容 POSIX 与 Windows）。"""
    wheel_path = wheel_path.resolve()
    if not wheel_name_ok(wheel_path.name, commit):
        raise Unavailable("安装包文件名或版本不对")
    home = Path.home()
    root = _data_root()
    versions = root / "versions"
    versions.mkdir(parents=True, exist_ok=True)
    win = _is_win()
    fixed = root / "bin" / (f"{NAME}.exe" if win else NAME)
    short_path = fixed if win else (home / ".local/bin" / NAME)
    fixed.parent.mkdir(parents=True, exist_ok=True)
    short_path.parent.mkdir(parents=True, exist_ok=True)
    with _install_lock(root):
        if not win and fixed.exists() and not fixed.is_symlink():
            raise Unavailable(f"命令入口 {fixed} 已被占用，请先移开原文件")
        venv = versions / commit
        ready = venv / "ready"
        python = venv / ("Scripts/python.exe" if win else "bin/python")
        cmd = venv / ("Scripts" if win else "bin") / (f"{NAME}.exe" if win else NAME)
        if not (ready.is_file() and python.is_file() and cmd.is_file()):
            if venv.exists():
                shutil.rmtree(venv)
            try:
                subprocess.run([sys.executable, "-Im", "venv", str(venv)], check=True)
                subprocess.run([str(python), "-Im", "pip", "--isolated", "install", "--no-deps", "--no-index", str(wheel_path)], check=True)
                actual = subprocess.check_output(
                    [str(python), "-Ic", "from labmon._build import COMMIT; print(COMMIT)"], text=True
                ).strip()
                if actual != commit or not cmd.is_file():
                    raise Unavailable("安装后的客户端版本不对")
                ready.touch()
            except (OSError, subprocess.SubprocessError, Unavailable):
                shutil.rmtree(venv, ignore_errors=True)
                raise
        prev = None
        if win:
            prev_entry = _win_fixed_entry(root / "bin")
            prev = _version_dir(resolve_fixed(prev_entry), versions) if prev_entry else None
            fixed = _install_win_entry(root / "bin", cmd)
            short_path = fixed
            pkg = venv / "Lib/site-packages" / NAME
        else:
            prev = _version_dir(fixed, versions)
            _swap(fixed, cmd)
            pkg = next(venv.glob(f"lib/python*/site-packages/{NAME}"), None)
        skill = skill_of(pkg) if pkg and (skill_of(pkg) / "SKILL.md").is_file() else None
        notes = _link_skill(skill, force=force_skill) if skill else []
        if not win:
            try:
                short_path.symlink_to(fixed)
            except FileExistsError:
                pass
        _prune(versions, {commit, prev, _version_dir(skill_entry(), versions), _version_dir(HERE, versions)})
    return Installed(fixed, short_path, skill, notes)


def _version_dir(p: Path, versions: Path) -> str | None:
    """p（入口软链，或包目录）落在 versions/<提交>/ 下的哪一版；不在下面为 None。"""
    try:
        rel = p.resolve().relative_to(versions.resolve())
    except (OSError, ValueError):
        return None
    return rel.parts[0] if rel.parts else None


_HOLD = None


def hold_version() -> None:
    """看板装的命令行一起来就对自己这版的 ready 加共享锁，持到进程结束（exec 换版本时随 O_CLOEXEC 放掉；__main__.main 调）：
    清旧版本（_prune）跳过有进程在用的，别的会话里退避中的旧 wait 不会被删掉自己那版（#18）。加不上（ready 正被删）就算了。"""
    global _HOLD
    if _HOLD is not None or not installed() or fcntl is None:
        return
    vr = _venv_root(HERE)
    if vr is None:
        return
    try:
        fh = open(vr / "ready", "rb")
    except OSError:
        return
    try:
        fcntl.flock(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except OSError:
        fh.close()
        return
    _HOLD = fh


def _prune(versions: Path, keep: set) -> None:
    """删掉 versions/ 下的旧版本目录（#18：每装一版留一个 venv，以前从不删）；持 install.lock 调。
    keep：这次装的、切换前命令入口指着的、skill 入口指着的、当前进程这版；此外有进程持着 ready 共享锁的（hold_version：还在跑的旧 wait）也留着，
    试着加排它锁加上了才删（删的时候持着，起来的进程加不上共享锁）。没有 ready 的是装到一半断了的，一并删。"""
    for d in versions.iterdir():
        if not d.is_dir() or d.is_symlink() or d.name in keep:
            continue
        try:
            fh = open(d / "ready", "rb")
        except OSError:
            shutil.rmtree(d, ignore_errors=True)
            continue
        with fh:
            if fcntl is not None:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError:
                    continue
            shutil.rmtree(d, ignore_errors=True)


FAIL_FILE = "update_failed.json"
FAIL_FIRST_S, FAIL_MAX_S = 3600, 86400      # 装不上的同一版：自动更新隔 1 小时再试，每再失败一次翻倍，最多隔 1 天（#18）


def _failed() -> dict | None:
    d = load_json(_data_root() / FAIL_FILE, None)
    return d if isinstance(d, dict) and isinstance(d.get("t"), (int, float)) and isinstance(d.get("n"), int) else None


def note_failure(commit: str, err: Exception, t: float | None = None) -> None:
    """记下这一版装不上（数据根下的 update_failed.json：{commit, t, n 连着失败几次, err}）；同一版接着失败的 n 加一。"""
    t = time.time() if t is None else t
    old = _failed()
    n = old["n"] + 1 if old and old.get("commit") == commit else 1
    _data_root().mkdir(parents=True, exist_ok=True)
    save_json(_data_root() / FAIL_FILE, {"commit": commit, "t": round(t), "n": n, "err": str(err)[:300]})


def clear_failure() -> None:
    (_data_root() / FAIL_FILE).unlink(missing_ok=True)


def failed_wait(commit: str | None, t: float | None = None) -> str | None:
    """自动更新下载前查：这一版（commit 为 None 时不论哪版）最近装不上、还没到再试的时候，回那句原因；否则 None。手动 labmon update 不查。"""
    d = _failed()
    if not d or (commit and d.get("commit") != commit):
        return None
    t = time.time() if t is None else t
    again = d["t"] + min(FAIL_FIRST_S * 2 ** (d["n"] - 1), FAIL_MAX_S)
    if t >= again:
        return None
    return (f"{short(d.get('commit'))} 上次没装成（{d.get('err') or '原因没记下'}），{fmt_time(again)} 再自动试；"
            "要现在重试跑 labmon update")


HEAD_RE = re.compile(r"#{1,6}\s+(.+?)\s*")


def _sections(text: str) -> dict[str, str]:
    """按 Markdown 标题切成节（代码块里的 # 不算）：{节名: 正文}，标题前的叫“开头”，同名的接在一起。"""
    out: dict[str, list[str]] = {}
    name, fence = "开头", False
    for line in text.splitlines():
        if line.startswith("```"):
            fence = not fence
        m = None if fence else HEAD_RE.fullmatch(line)
        if m:
            name = m[1]
            out.setdefault(name, [])
        else:
            out.setdefault(name, []).append(line)
    return {k: "\n".join(v).strip() for k, v in out.items()}


def skill_changes(old: Path, new: Path) -> list[str]:
    """两版 skill 哪里不同：每个文件一项，.md 列出改了、新增、删了的节（「节名」），SKILL.md 排第一。"""
    def files(d: Path) -> dict[str, Path]:
        return {p.relative_to(d).as_posix(): p for p in d.rglob("*") if p.is_file()} if d.is_dir() else {}
    a, b = files(old), files(new)
    out = []
    for name in sorted(a.keys() | b.keys(), key=lambda n: (n != "SKILL.md", n)):
        if name not in a or name not in b:
            out.append(f"{'新增' if name in b else '删了'} {name}")
            continue
        x, y = a[name].read_bytes(), b[name].read_bytes()
        if x == y:
            continue
        if not name.endswith(".md"):
            out.append(name)
            continue
        sx, sy = _sections(x.decode(errors="replace")), _sections(y.decode(errors="replace"))
        changed = "".join(f"「{k}」" for k in sy if sx.get(k) != sy[k])
        gone = "".join(f"「{k}」" for k in sx if k not in sy)
        out.append(name + changed + (f"（删了{gone}）" if gone else ""))
    return out


def skill_files(files: list[str]) -> list[str]:
    """从仓库相对路径列表里提取 skill 目录下的相对文件，去重且 SKILL.md 排第一。"""
    prefix = f"{SKILL_REL}/"
    seen = {f[len(prefix):] for f in files if isinstance(f, str) and f.startswith(prefix) and f[len(prefix):]}
    return sorted(seen, key=lambda n: (n != "SKILL.md", n))


def skill_changes_text(changes: list[str]) -> str:
    return "、".join(changes[:12]) + (f" 等 {len(changes)} 处" if len(changes) > 12 else "")


SKILL_HEADER_MAX = 512


def encode_skill_header(changes: list[str] | None, *, limit: int = SKILL_HEADER_MAX) -> str:
    """把 skill_changes 项压成 ASCII 安全、逗号分隔的相对文件名列表（#432）：去重保序，总长不超过 limit 字节。"""
    if not changes or limit <= 0:
        return ""
    seen: set[str] = set()
    parts: list[str] = []
    total = 0
    for item in changes:
        if not isinstance(item, str):
            continue
        name = item.strip()
        for prefix in ("新增 ", "删了 "):
            if name.startswith(prefix):
                name = name[len(prefix):]
                break
        for sep in ("「", "（"):
            idx = name.find(sep)
            if idx != -1:
                name = name[:idx]
        name = name.strip()
        if not name or name in seen:
            continue
        seen.add(name)
        enc = quote(name, safe="/._-")
        add_len = len(enc) + (1 if parts else 0)
        if total + add_len > limit:
            break
        parts.append(enc)
        total += add_len
    return ",".join(parts)


def decode_skill_header(raw: str | None) -> list[str]:
    """解析服务端 X-Labmon-Skill-Changed 响应头，还原为相对文件名列表（#432）。"""
    if not raw or not isinstance(raw, str):
        return []
    out: list[str] = []
    for part in raw.split(","):
        p = unquote(part.strip()).strip()
        if p and p not in out:
            out.append(p)
    return out


def skill_note(changes: list[str], old: str, new: str, then: str) -> str:
    """skill 改了的那一句（wait 叫醒会话、labmon update 都打它）。"""
    return f"skill 已更新（{short(old)} → {short(new)}）：改了 {skill_changes_text(changes)}；{then}，重读 {skill_entry()}/ 里的这几处"


@functools.lru_cache(maxsize=32)
def _skill_diff_cached(old_commit: str, new_commit: str, repo_key: str) -> tuple[str, ...]:
    skill_rel = SKILL_REL
    try:
        top = _git("rev-parse", "--show-toplevel")
        changed_files = _git("diff", "--name-only", f"{old_commit}..{new_commit}", "--", skill_rel, cwd=top)
    except Unavailable:
        return ()
    if not changed_files.strip():
        return ()
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        dirs = []
        for tag, c in (("old", old_commit), ("new", new_commit)):
            d = root / tag
            d.mkdir()
            try:
                raw = _git("archive", "--format=tar", f"{c}:{skill_rel}", binary=True, cwd=top)
                with tarfile.open(fileobj=io.BytesIO(raw)) as tf:
                    for m in tf.getmembers():
                        if not m.isfile():
                            continue
                        rel = m.name.removeprefix("./")
                        if not rel or rel.startswith("/") or ".." in Path(rel).parts:
                            continue
                        dest = d / rel
                        dest.parent.mkdir(parents=True, exist_ok=True)
                        dest.write_bytes(tf.extractfile(m).read())
            except Unavailable:
                pass
            dirs.append(d)
        return tuple(skill_changes(dirs[0], dirs[1]))


def skill_diff_commits(old_commit: str | None, new_commit: str | None) -> list[str]:
    """比较仓库中两个提交间的 skill 变更（复用 skill_changes）：无改动或非 git 环境返回空列表。"""
    if not old_commit or not new_commit or old_commit == new_commit:
        return []
    if not (COMMIT_RE.fullmatch(old_commit) and COMMIT_RE.fullmatch(new_commit)):
        return []
    return list(_skill_diff_cached(old_commit, new_commit, str(HERE)))


def install_sh(base: str, ca_pem: bytes | None, public: bool, commit: str | None, *, t: float | None = None,
               peer_base: str | None = None) -> tuple[str, str]:
    """生成离线安装脚本。命令行装进独立虚拟环境，已有配置另存为 client.toml.new。"""
    entries = _server_entries(base, public, peer_base)
    t = time.time() if t is None else t
    has_lan_https = any(not is_pub and url.startswith("https://") for url, is_pub in entries)
    ca_pem = ca_pem if has_lan_https else None
    ca_name = _ca_name(ca_pem) if ca_pem is not None else None
    needs_ca_help = has_lan_https and ca_name is None
    name, data, commit = wheel(commit)
    toml = client_toml(base, ca_name, public, t, peer_base=peer_base)
    dec = "\"$PY\" -c 'import base64,sys; open(sys.argv[1],\"wb\").write(base64.b64decode(sys.stdin.read()))'"
    sh = f"""#!/bin/sh
# labmon 命令行安装脚本：看板 {base} 发的，提交 {short(commit)}。
set -eu
umask 077
PY="${{PYTHON:-python3}}"
if ! "$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 11) else 1)' 2>/dev/null; then
  echo "[labmon] 需要 Python 3.11 或更新版本。可用 PYTHON=/路径/python3 sh $0 指定。" >&2
  exit 1
fi
D=$(mktemp -d)
trap 'rm -rf "$D"' EXIT
{dec} "$D/{name}" <<'LABMON_WHEEL'
{_heredoc("LABMON_WHEEL", data)}cat > "$D/client.toml" <<'LABMON_TOML'
{toml}LABMON_TOML
"""
    if ca_name:
        sh += f"""{dec} "$D/{ca_name}" <<'LABMON_CA'
{_heredoc("LABMON_CA", ca_pem)}"""
    sh += f"""\"$PY\" -I - "$D/{name}" "{commit}" "{ca_name or ''}" <<'LABMON_INSTALL'
import fcntl
import subprocess
import sys
from pathlib import Path

wheel = Path(sys.argv[1])
sys.path.insert(0, str(wheel))
from labmon.dist import Unavailable, install_wheel, path_entry_points_to_fixed
from labmon.state import write_atomic

try:
    got = install_wheel(wheel, sys.argv[2])
    fixed, path_entry = got.fixed, got.path_entry
    for note in got.notes:
        print(f"[labmon] {{note}}")
    c = Path.home() / ".config/labmon"
    c.mkdir(parents=True, exist_ok=True)
    with (c / ".client-install.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        ca = sys.argv[3]
        if ca:
            write_atomic(c / "ca" / ca, (wheel.parent / ca).read_text(encoding="utf-8"), mode=0o600)
        target = c / "client.toml"
        if target.exists() or target.is_symlink():
            target = c / "client.toml.new"
            print(f"[labmon] 已有 client.toml。这次的配置写在 {{target}}，可对照着合并。")
        write_atomic(target, (wheel.parent / "client.toml").read_text(encoding="utf-8"), mode=0o600)
        if {needs_ca_help!r}:
            print("[labmon] 此内网安装包未附 CA。若内网入口使用私有 CA，请向看板管理员领取签发入口证书的 CA 公钥（ca.crt）。")
            print(f"[labmon] 将公钥保存到 {{c / 'ca' / 'ca.crt'}}，取消 {{target}} 中 ca 那行的注释。")
            if target.name == "client.toml.new":
                print(f"[labmon] 把对应入口的 ca 设置合并到 {{c / 'client.toml'}}，再运行 labmon login。")
except (OSError, subprocess.SubprocessError, Unavailable) as exc:
    sys.exit(f"[labmon] 安装失败：{{exc}}")
if not path_entry_points_to_fixed(path_entry, fixed):
    print(f"[labmon] {{path_entry}} 已有其他安装。请直接运行 {{fixed}}，或移开旧命令后重新安装。")
else:
    print(f"[labmon] 已安装 {{path_entry}}。若找不到命令，把 {{path_entry.parent}} 加到 PATH 前面。")
LABMON_INSTALL
echo "[labmon] 安装完成（提交 {short(commit)}）。下一步：labmon login。"
"""
    return "labmon-install.sh", sh


def _upgrade_client_server_url(old_text: str, old_servers: list, pub: str, target_idx: int, path: Path) -> str | None:
    """在保留目标块其他字段、行尾注释、原换行风格与其他 [[servers]] 条目的前提下，将 target_idx 对应块的 url 原地升级为 pub。"""
    lines = old_text.splitlines(keepends=True)
    blocks = _blocks(lines, "[[servers]]")
    if len(blocks) != len(old_servers):
        return None
    s, end, _ = blocks[target_idx]
    try:
        blk_parsed = tomllib.loads("".join(lines[s:end]))
    except tomllib.TOMLDecodeError:
        return None
    blk_srvs = blk_parsed.get("servers")
    if not isinstance(blk_srvs, list) or len(blk_srvs) != 1 or blk_srvs[0] != old_servers[target_idx]:
        return None
    body = lines[s + 1:end]
    top = next((i for i, ln in enumerate(body) if ln.lstrip().startswith("[")), len(body))
    url_line = next((ln for ln in body[:top] if re.match(r"\s*url\s*=", ln)), None)
    if url_line is None or url_line.split("=", 1)[1].lstrip().startswith(('"""', "'''")):
        return None
    eol = "\r\n" if "\r\n" in old_text else "\n"
    norm_body = [ln.replace("\r\n", "\n") for ln in body]
    try:
        updated_body = _set_keys(norm_body, {"url": pub}, path)
    except (ConfigError, AttributeError):
        return None
    if eol == "\r\n":
        updated_body = [ln[:-1] + "\r\n" if ln.endswith("\n") and not ln.endswith("\r\n") else ln for ln in updated_body]
    return "".join(lines[:s + 1] + updated_body + lines[end:])


def _client_toml_intact(old_parsed: dict, new_text: str, expected_servers: list) -> bool:
    """写盘前双重校验：确保新文本经 tomllib.loads 合法解析，且顶层非 servers 键与全部 [[servers]] 条目严格符合预期。"""
    try:
        new_parsed = tomllib.loads(new_text)
    except tomllib.TOMLDecodeError:
        return False
    new_srvs = new_parsed.get("servers")
    if not isinstance(new_srvs, list) or new_srvs != expected_servers:
        return False
    return {k: v for k, v in new_parsed.items() if k != "servers"} == {k: v for k, v in old_parsed.items() if k != "servers"}


def merge_client_servers(path: Path, entries: list[tuple[str, str | None]], *, create: bool = False, source: str = "install",
                         upgrade_bare: bool = False, backup: bool = False, require_existing_servers: bool = False) -> list[tuple[str, str, str | None]]:
    """全仓唯一的 client.toml 增量编辑核心（upsert_client_toml 与 client.sync_public_server 共用，#867）：
    - 统一按 server_url_key() 做 URL 等价去重（主机小写、默认端口归一、去尾斜杠、保留路径大小写）；
    - create=False 时绝不为不存在的 client.toml 新建文件；
    - upgrade_bare=True 且无 ca 变更时，对同主机（同 scheme + host_pair）且无路径前缀的残缺条目原地升级并保留其他字段、注释与 CRLF；
    - 写盘前经 tomllib.loads + 条目完整度双重校验，0o600 原子写入；返回 [(act, url, ca), ...]，act 为 created/added/upgraded/skipped。"""
    deduped: list[tuple[str, str | None, tuple[str, tuple[str, int], str]]] = []
    seen_in: set[tuple[str, tuple[str, int], str]] = set()
    for raw_u, ca_p in entries:
        u = str(raw_u or "").strip().rstrip("/")
        key = server_url_key(u)
        if not u or key is None or key in seen_in:
            continue
        seen_in.add(key)
        deduped.append((u, ca_p, key))
    if not deduped:
        return []

    target = path.expanduser()
    if not target.is_file():
        if not create or target.exists():
            return []
        target.parent.mkdir(parents=True, exist_ok=True)
        lines = [f"# labmon 命令行看板配置（由 {source} 生成）"]
        for i, (u, ca_p, _) in enumerate(deduped):
            if i:
                lines.append("")
            lines += ["[[servers]]", f"url = {_toml_val(u)}"]
            if ca_p:
                lines.append(f"ca = {_toml_val(ca_p)}")
        text = "\n".join(lines) + "\n"
        write_atomic(target, text.encode("utf-8"), mode=0o600)
        return [("created", u, ca_p) for u, ca_p, _ in deduped]

    old_text = target.read_bytes().decode("utf-8")
    try:
        old_parsed = tomllib.loads(old_text)
    except tomllib.TOMLDecodeError as exc:
        raise Unavailable(f"现有配置 {target} 解析失败（未改动）：{exc}") from exc
    raw_servers = old_parsed.get("servers")
    if raw_servers is None:
        if require_existing_servers:
            return []
        old_servers: list = []
    elif isinstance(raw_servers, list):
        if require_existing_servers and not raw_servers:
            return []
        old_servers = list(raw_servers)
    else:
        return []

    eol = "\r\n" if "\r\n" in old_text else "\n"
    cur_text = old_text
    cur_servers = [dict(s) if isinstance(s, dict) else s for s in old_servers]
    actions: list[tuple[str, str, str | None]] = []
    changed = False

    for u, ca_p, key in deduped:
        existing_keys = {server_url_key(s.get("url")) for s in cur_servers if isinstance(s, dict)}
        if key in existing_keys:
            actions.append(("skipped", u, ca_p))
            continue
        bare_key = (key[0], key[1], "")
        bare_idx = (
            next((i for i, s in enumerate(cur_servers) if isinstance(s, dict) and server_url_key(s.get("url")) == bare_key), None)
            if (upgrade_bare and ca_p is None and key[2]) else None
        )
        if bare_idx is not None:
            cand = _upgrade_client_server_url(cur_text, cur_servers, u, bare_idx, target)
            exp = [({**s, "url": u} if i == bare_idx else s) for i, s in enumerate(cur_servers)]
            if cand is None or not _client_toml_intact(old_parsed, cand, exp):
                continue
            cur_text, cur_servers = cand, exp
            actions.append(("upgraded", u, ca_p))
            changed = True
            continue
        blk = ["[[servers]]", f"url = {_toml_val(u)}"]
        if ca_p:
            blk.append(f"ca = {_toml_val(ca_p)}")
        if not cur_text:
            prefix = ""
        elif cur_text.endswith(eol + eol) or cur_text.endswith("\n\n"):
            prefix = ""
        elif cur_text.endswith("\n"):
            prefix = eol
        else:
            prefix = eol + eol
        cand = cur_text + prefix + eol.join(blk) + eol
        exp = [*cur_servers, {"url": u, **({"ca": ca_p} if ca_p else {})}]
        if not _client_toml_intact(old_parsed, cand, exp):
            continue
        cur_text, cur_servers = cand, exp
        actions.append(("added", u, ca_p))
        changed = True

    if changed:
        if backup:
            write_atomic(target.with_name(target.name + ".bak"), old_text.encode("utf-8"), mode=0o600)
        write_atomic(target, cur_text.encode("utf-8"), mode=0o600)
    return actions


def upsert_client_toml(*, url: str = "", public_url: str = "", ca_file: str = "",
                       conf_path: Path | None = None, source: str = "install") -> list[str]:
    """唯一客户端安装增量配置写入（install.sh / install.ps1 共用）：复用 parse_base、ca_cert、_ca_name 与 merge_client_servers，
    不覆盖已有证书/私钥及其他 [[servers]] 条目，按唯一 server_url_key 去重并自动升级同主机无前缀残缺条目。"""
    board_url = str(url or "").strip()
    pub_url = str(public_url or "").strip()
    ca_arg = str(ca_file or "").strip()
    if not board_url and not pub_url:
        return []
    for label, u in (("url", board_url), ("public_url", pub_url)):
        if u and not parse_base(u):
            raise Unavailable(f"{label} 不是合法的看板根地址：{u}")
    target = (conf_path or Path(os.environ.get("LABMON_CLIENT") or "~/.config/labmon/client.toml")).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    notes: list[str] = []
    ca_dest: Path | None = None
    if ca_arg:
        src_ca = Path(ca_arg).expanduser()
        if not src_ca.is_file():
            raise Unavailable(f"找不到 CA 证书文件：{src_ca}")
        pem = ca_cert(src_ca.read_bytes())
        ca_name = _ca_name(pem)
        ca_dest = target.parent / "ca" / ca_name
        ca_dest.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(ca_dest, pem.decode("ascii"), mode=0o600)
        notes.append(f"已保存 CA 公钥证书：{ca_dest}")

    new_items: list[tuple[str, str | None]] = []
    if board_url:
        new_items.append((board_url.rstrip("/"), str(ca_dest) if (ca_dest and board_url.startswith("https://")) else None))
    if pub_url:
        new_items.append((pub_url.rstrip("/"), None))

    actions = merge_client_servers(target, new_items, create=True, source=source, upgrade_bare=True, backup=True)
    if any(act == "created" for act, _, _ in actions):
        notes.append(f"已写入客户端配置：{target}")
        return notes
    for act, u, ca_p in actions:
        if act == "skipped":
            if ca_p:
                notes.append(f"提示：{target} 已包含 {u}；如需启用新 CA，请确认该段 ca = {json.dumps(ca_p)}")
            else:
                notes.append(f"客户端配置已包含 {u}，保留现有配置（未覆盖证书/私钥）。")
    if any(act in ("added", "upgraded") for act, _, _ in actions):
        bak = target.with_name(target.name + ".bak")
        notes.append(f"已增量更新客户端配置：{target}（原配置已备份至 {bak}，未覆盖已有条目）")
    return notes


def bootstrap_install(commit: str, *, url: str = "", public_url: str = "", ca_file: str = "",
                      fixed_out: Path | None = None, source: str = "install") -> Installed:
    """跨平台一键引导安装入口（install.sh / install.ps1 共用）：复用 wheel + install_wheel + upsert_client_toml。"""
    whl_name, whl_bytes, built_commit = wheel(commit)
    with tempfile.TemporaryDirectory() as td:
        whl_path = Path(td) / whl_name
        whl_path.write_bytes(whl_bytes)
        got = install_wheel(whl_path, built_commit)
    for note in got.notes:
        print(f"[labmon] {note}", file=sys.stderr)
    for note in upsert_client_toml(url=url, public_url=public_url, ca_file=ca_file, source=source):
        print(f"[labmon] {note}", file=sys.stderr)
    if fixed_out is not None:
        Path(fixed_out).write_text(str(got.fixed), encoding="utf-8")
    return got


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--bootstrap-json":
        cfg = json.loads(Path(sys.argv[2]).read_text(encoding="utf-8-sig"))
        try:
            bootstrap_install(
                str(cfg.get("commit") or "").strip(),
                url=str(cfg.get("url") or ""),
                public_url=str(cfg.get("public_url") or ""),
                ca_file=str(cfg.get("ca_file") or ""),
                fixed_out=Path(cfg["fixed_out"]) if cfg.get("fixed_out") else None,
                source=str(cfg.get("source") or "install"),
            )
        except (Unavailable, OSError, subprocess.SubprocessError) as exc:
            sys.exit(f"[labmon] 安装失败：{exc}")
    else:
        sys.exit("用法：python -m labmon.dist --bootstrap-json <json>")

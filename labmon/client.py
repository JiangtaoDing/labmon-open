"""看板接口的客户端（#162）：命令行里会动东西的命令（wait、check、collect、worker、pause 等、project、borrow、host）都经 call 发到看板服务，
不再读写本机状态、不直接写主机清单、不直接 ssh。只用标准库。

    ~/.config/labmon/client.toml（LABMON_CLIENT 可改）    [[servers]] 依次试：url（内网入口在前；公网入口带 TX 上的路径前缀），可选 ca（内网入口的证书，钉住）、
                                                         cert + key（TX 要的客户端证书）。没有这个文件时连本机的内网入口（config.lan_url：看板服务就在这台时不用写）
    client.token（client.toml 旁边，600）                  命令行的令牌（labmon login 建的 project 令牌）；环境变量 LABMON_TOKEN 优先
    admin.token（同上）                                    labmon login --admin 建的 1 小时 admin 令牌：要管理员的命令（borrow、host、drain、worker start|stop|limit）先用它

重试：做两遍也没事的请求（读、长轮询）连不上（含 502/503/504）就退避重试（1、2、4…最多 15 秒一次），直到 patience 秒；会改东西的只在请求根本没送到
（连接被拒、找不到主机、502/503）时重试，回话断在半路的不重试、照实报“不知道做成没有”。备用的看板服务（#163）回 409 standby：没做，接着试下一个地址。
几个地址都不通抛 Unreachable。
令牌只放在 Authorization 头里，不打印、不进地址。
每个请求带 X-Labmon-Client: <这份命令行的提交>（HEADER，dist.version，#167）：看板据此说“该 labmon update 了”，#199 的最低客户端版本也按它认。
labmon update（update）：从看板取与它同一版本的 wheel 装上（GET /api/client/wheel，dist.py）。
"""
from __future__ import annotations

import contextlib
import getpass
import hashlib
import http.client
import http.cookiejar
import ipaddress
import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
from pathlib import Path
from urllib.parse import quote, urlsplit

from . import config
from . import dist
from .state import write_atomic

PATIENCE = 15        # 一次性命令连不上最多再试这么久（秒），之后退出码 2
BACKOFF_MAX = 15     # 退避最长一次
NOT_SENT = (502, 503)          # 网关说后端不在、服务说忙：请求没进到看板的处理，会改东西的也能重试
RETRY = (502, 503, 504)        # 做两遍也没事的请求：这几个都重试
ADMIN_HINT = "这类事要管理员在内网入口做（看板页面上，或 labmon login --admin 后再跑）"
HEADER = config.CLIENT_HEADER
COMMIT_HEADER = config.COMMIT_HEADER
SKILL_CHANGED_HEADER = config.SKILL_CHANGED_HEADER

_STALE_HINTED = False          # 同一进程内经响应头自动提示客户端/skill 落后最多打印一次（#432）
_SUPPRESS_STALE = 0            # wait / check / update 等显式处理更新提示的入口嵌套抑制计数
_LAST_SERVER: str | None = None   # 最近一次 call() / _download_wheel() 成功响应 2xx 的入口 URL（由主节点调用方读取以绑定 /api/me，零路由硬编码，#867）

CLIENT_OUTDATED = 426
CLIENT_OUTDATED_RC = 5
CLIENT_OUTDATED_REASON = "client_outdated"


SHELLS = {"sh", "bash", "zsh", "dash", "fish", "ksh", "mksh", "tcsh", "csh", "login", "env", "nohup", "timeout", "setsid", "sudo", "su", "script", "xargs", "time"}
SESSION_ENV = ("LABMON_SESSION", "CLAUDE_CODE_SESSION_ID")     # 依次取：自己指定的、Claude Code 给命令的会话号


def _proc(pid: int) -> tuple[int, str, str] | None:
    """(父进程, 命令名, 启动时刻的文字)；读不到为 None。Linux 读 /proc，别处问 ps（macOS 的 comm 是完整路径，取末段）。"""
    try:
        st = Path(f"/proc/{pid}/stat").read_text()
        name, rest = st[st.index("(") + 1:st.rindex(")")], st[st.rindex(")") + 2:].split()
        return int(rest[1]), name, rest[19]
    except (OSError, ValueError, IndexError):
        pass
    try:
        out = subprocess.run(["ps", "-o", "ppid=,lstart=,comm=", "-p", str(pid)], capture_output=True, text=True, timeout=5).stdout.split()
        return int(out[0]), Path(" ".join(out[6:])).name, " ".join(out[1:6])
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return None


def session_id() -> str | None:
    """这条命令属于哪个会话（labmon wait 带给看板，一个项目只让一个会话等，#142）：只发 16 位哈希。
    依次取 SESSION_ENV；都没有时从父进程往上跳过 shell 与 nohup 之类的包装，取第一个别的祖先（Codex 的进程、用户的终端），
    按 (主机名, PID, 启动时刻) 算：同一会话每次重挂、自动更新后 exec 都一样，同时挂的 wait 与 wait --job 也一样。取不出为 None（看板不挡也不占）。"""
    raw = next((f"env:{os.environ[k]}" for k in SESSION_ENV if os.environ.get(k)), None)
    pid = os.getppid()
    for _ in range(12) if raw is None else ():
        p = _proc(pid)
        if p is None or pid <= 1:
            break
        if p[1].lstrip("-") not in SHELLS:
            raw = f"proc:{socket.gethostname()}:{pid}:{p[2]}"
            break
        pid = p[0]
    return hashlib.sha256(raw.encode()).hexdigest()[:16] if raw else None


def login_hint(admin: bool = False) -> str:
    """看板回 401（没带令牌、令牌不认）时接在原因后面的那句：下一步谁做、跑哪条（#191）。经 call 进 Failed.msg，命令行各处打原因时都带上。
    admin：要管理员的命令（先用 admin.token，1 小时过期），指到 labmon login --admin。"""
    if os.environ.get("LABMON_TOKEN"):
        return "环境变量 LABMON_TOKEN 里的令牌看板不认：换一个有效的，或去掉它改用 " + str(token_file(admin))
    if admin:
        return f"这条命令要管理员令牌，这步交给用户做：用户在这台跑 labmon login --admin（1 小时的 admin 令牌，写到 {token_file(True)}）后再跑"
    return (f"命令行要一个令牌，这步交给用户做（实验会话不输口令、不建账号）：用户在这台跑 labmon login 输看板账号的口令；"
            f"或在看板那台机器上以看板服务的账号跑 labmon user token <看板账号> --scope project --out {token_file()}"
            f"（账号名见 labmon user list；看板不在这台时把这个文件拷到这台同一路径、权限 600）。有了令牌再重跑这条命令")


class Unreachable(Exception):
    """几个地址都连不上（或会改东西的请求回话断在半路：lost 为真，不知道做成没有）。"""

    def __init__(self, msg: str, lost: bool = False):
        super().__init__(msg)
        self.lost = lost


class Failed(Exception):
    """看板回了错（4xx、别的 5xx）：code 是状态码，msg 是它说的原因，data 是回话的 JSON。"""

    def __init__(self, code: int, msg: str, data: dict | None = None):
        super().__init__(msg)
        self.code, self.msg, self.data = code, msg, data or {}


def ca_hint(reasons) -> str:
    """连不上的原因里有证书校验没过（CERTIFICATE_VERIFY_FAILED）时接在后面的那句（#96）：向谁要哪张证书、写到哪。call、login、取更新包共用；别的原因回空串。"""
    if not any("CERTIFICATE_VERIFY_FAILED" in str(r) for r in reasons):
        return ""
    ca = conf_file().parent / "ca" / "ca.crt"    # 存到哪与 ca 写什么同一个路径（LABMON_CLIENT 改了目录时也对得上）
    return (f"。证书校验没过：内网入口用私有 CA 时，向看板管理员要签发内网入口证书的 CA 公钥（ca.crt，不是私钥），存到 {ca}，"
            f"在 {conf_file()} 那个入口的 [[servers]] 里写 ca = \"{ca}\"；已写了 ca 的，核对它是不是签发这个入口证书的那张")


def conf_file() -> Path:
    return Path(os.environ.get("LABMON_CLIENT") or "~/.config/labmon/client.toml").expanduser()


def token_file(admin: bool = False) -> Path:
    return conf_file().parent / ("admin.token" if admin else "client.token")


def admin_meta_file() -> Path:
    """admin.token 的旁记元数据路径（权限 600，只记到期时刻与对应 admin.token 的 mtime_ns，绝不存令牌原文）。"""
    return token_file(True).with_name("admin.token.meta")


def _save_admin_meta(tok_path: Path, until: float | int | None) -> None:
    meta = admin_meta_file()
    if until is None:
        meta.unlink(missing_ok=True)
        return
    try:
        mtime = tok_path.stat().st_mtime_ns
    except OSError:
        return
    write_atomic(meta, json.dumps({"until": until, "mtime": mtime}) + "\n", mode=0o600)


def admin_expired_hint(now: float | None = None) -> str | None:
    """admin.token 已过期时返回明确提示；未过期、无旁记、或 admin.token 已被外部替换（mtime_ns 不一致）返回 None。"""
    f = token_file(True)
    try:
        if not f.read_text(encoding="utf-8").strip():
            return None
        mtime = f.stat().st_mtime_ns
        meta = json.loads(admin_meta_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(meta, dict) or meta.get("mtime") != mtime:
        return None
    until = meta.get("until")
    if not isinstance(until, (int, float)):
        return None
    if (time.time() if now is None else now) < until:
        return None
    return f"admin.token 已于 {config.fmt_time(until)} 过期，重跑 labmon login --admin（1 小时的 admin 令牌，写到 {f}）后再跑"


def has_valid_admin_token(now: float | None = None) -> bool:
    """本地是否存在非空且未过期的 admin.token（供 worker start/stop/limit 等双路径命令自动兼容管理员习惯，不误拦普通用户）。"""
    if os.environ.get("LABMON_TOKEN"):
        return False
    f = token_file(True)
    try:
        if not f.read_text(encoding="utf-8").strip():
            return False
    except OSError:
        return False
    return admin_expired_hint(now) is None


def servers() -> list[dict]:
    """要试的地址 [{url, ctx}]，按 client.toml 的顺序；没有 client.toml 时是本机的内网入口。写错抛 config.ConfigError。"""
    f = conf_file()
    if not f.is_file():
        url, ctx = config.lan_url(config.PORT)
        return [{"url": url, "ctx": ctx}]
    try:
        d = tomllib.loads(f.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as e:
        raise config.ConfigError(f"读不了 {f}：{e}") from e
    out = []
    for s in d.get("servers") or []:
        if not isinstance(s, dict) or not str(s.get("url") or "").startswith(("http://", "https://")):
            raise config.ConfigError(f"{f} 的 [[servers]] 每项要有 url（http:// 或 https:// 开头），写的是 {s!r}")
        ctx = None
        if s["url"].startswith("https://"):
            ctx = config.pinned(str(Path(s["ca"]).expanduser())) if s.get("ca") else ssl.create_default_context()
            if s.get("cert"):
                ctx.load_cert_chain(str(Path(s["cert"]).expanduser()), str(Path(s["key"]).expanduser()) if s.get("key") else None)
        out.append({"url": s["url"].rstrip("/"), "ctx": ctx})
    if not out:
        raise config.ConfigError(f"{f} 里没有 [[servers]]")
    return out


def token(admin: bool = False) -> str | None:
    """这次用哪个令牌：LABMON_TOKEN；要管理员的先 admin.token，再 client.token。"""
    if os.environ.get("LABMON_TOKEN"):
        return os.environ["LABMON_TOKEN"].strip()
    for f in ([token_file(True)] if admin else []) + [token_file()]:
        try:
            t = f.read_text(encoding="utf-8").strip()
        except OSError:
            continue
        if t:
            return t
    return None


def opener(ctx: ssl.SSLContext | None = None, *handlers) -> urllib.request.OpenerDirector:
    """连看板服务的 opener（命令行、tools/deploy.py、冷备 backup pull 共用，#195）：一律直连，不走环境变量（HTTPS_PROXY、HTTP_PROXY、ALL_PROXY）
    与 macOS 系统设置里的代理。看板的地址是内网入口或 TX 上的公网入口，都不该经本机的代理（Claude 应用里 HTTPS_PROXY 指向 Clash、NO_PROXY 没有
    10.x 时，连内网入口握手被代理断掉）。ctx：HTTPS 用的证书上下文（None 按系统的 CA）；handlers 另加的（登录时的 Cookie）。"""
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), *([urllib.request.HTTPSHandler(context=ctx)] if ctx else []), *handlers)


def _once(srv: dict, method: str, path: str, body, headers: dict, timeout: float, op=None):
    """发一次：返回 (状态码, JSON 或 None, 响应头)；请求没送到抛 _Down(sent=False)，发出去之后回话断了、超时了抛 _Down(sent=True)。"""
    hd = {"Accept": "application/json", HEADER: dist.version(), **headers}
    data = None
    if method in ("POST", "PUT", "PATCH", "DELETE"):
        hd["Content-Type"] = "application/json"
        data = json.dumps(body if body is not None else {}, ensure_ascii=False).encode()
    req = urllib.request.Request(srv["url"] + path, data=data, method=method, headers=hd)
    try:
        with (op or opener(srv["ctx"])).open(req, timeout=timeout) as r:
            raw, code, rh = r.read(), r.status, r.headers
    except urllib.error.HTTPError as e:
        code, rh = e.code, e.headers or {}
        try:
            raw = e.read()
        except (http.client.HTTPException, OSError):    # 错误的回话体没收全：状态码已经拿到，照它处理（502/503 退避重试），只是没有原因那句
            raw = b""
    except urllib.error.URLError as e:                 # 连接、握手、发送时出的错：请求没送到
        raise _Down(False, str(e.reason)) from e
    except (http.client.HTTPException, OSError) as e:  # 发出去之后等回话时断了、超时了
        raise _Down(True, repr(e)) from e
    try:
        js = json.loads(raw) if raw else None
    except ValueError:
        js = None
    return code, js, rh


@contextlib.contextmanager
def suppress_stale_hint():
    """在已显式处理更新提示的入口（wait / check / update）内抑制 call() 的自动 stderr 提示，避免重复打印两遍（#432）。"""
    global _SUPPRESS_STALE
    _SUPPRESS_STALE += 1
    try:
        yield
    finally:
        _SUPPRESS_STALE -= 1


def _maybe_stale_hint(headers) -> None:
    """从服务端统一响应头检测版本与 skill 落后，复用 stale_hint() 仅在 stderr 打印一次（绝不污染 stdout）。"""
    global _STALE_HINTED
    if _STALE_HINTED or _SUPPRESS_STALE > 0 or not headers:
        return
    commit = headers.get(COMMIT_HEADER)
    if not commit:
        return
    changes = dist.decode_skill_header(headers.get(SKILL_CHANGED_HEADER))
    if hint := stale_hint(commit, changes):
        _STALE_HINTED = True
        print(f"[labmon] {hint}", file=sys.stderr)


class _Down(Exception):
    def __init__(self, sent: bool, why: str):
        super().__init__(why)
        self.sent, self.why = sent, why


def call(method: str, path: str, body=None, *, admin: bool = False, timeout: float = 60, patience: float = PATIENCE, idem: bool | None = None,
         headers: dict | None = None, token_path: Path | None = None, only: str | None = None, auth_token: str | None = None) -> dict:
    """发到看板接口，回 JSON。几个地址依次试；连不上按模块说明退避重试到 patience 秒（0 是各试一遍就算）。
    idem：做两遍也没事（缺省 GET 是）；4xx 与别的 5xx 抛 Failed，都不通抛 Unreachable。
    only：只发到 client.toml 里这一个地址（调用方自己轮换入口时用，如 colab relay 的心跳交给 EphemeralTracker 轮换，#577）。
    auth_token：显式覆盖本次请求的 Bearer 令牌（如临时 Agent 预注册失败回滚时使用绑定单实例的 agent_token），绝不打印、不落盘。"""
    idem = method == "GET" if idem is None else idem
    global _LAST_SERVER
    _LAST_SERVER = None
    hd = dict(headers or {})
    if auth_token is None and admin and token_path is None and not os.environ.get("LABMON_TOKEN"):
        if expired := admin_expired_hint():
            raise Failed(401, expired)
    try:
        if auth_token is not None:
            tok = auth_token.strip()
        else:
            tok = token(admin) if token_path is None else token_path.read_text(encoding="utf-8").strip()
    except OSError as e:     # 指定的令牌文件读不了，和看板不认令牌一样是凭据问题（401），调用方按认证失败处理（#658）
        raise Failed(401, f"读不了令牌文件 {token_path}：{e.strerror}") from e
    if tok:
        hd["Authorization"] = f"Bearer {tok}"
    try:
        srvs = servers()
    except config.ConfigError as e:
        raise Failed(0, str(e)) from e
    if only is not None:
        srvs = [s for s in srvs if s["url"] == only]
        if not srvs:
            raise Failed(0, f"client.toml 里没有这个地址：{only}")
    t0, wait, why = time.time(), 1.0, {}
    while True:
        standby = None
        for s in srvs:
            try:
                code, js, rh = _once(s, method, path, body, hd, timeout)
            except _Down as d:
                if d.sent and not idem:
                    raise Unreachable(f"请求发到了 {s['url']}，回话断在半路（{d.why}）：不知道做成没有，看一眼再决定要不要重做", lost=True) from d
                why[s["url"]] = d.why
                continue
            if code == 409 and isinstance(js, dict) and js.get("standby"):     # 备用的看板服务（#163）：没做、照下一个地址试（会改东西的也行）
                why[s["url"]] = f"备用：{js.get('error')}"
                standby = standby or js
                continue
            if code in (RETRY if idem else NOT_SENT):
                why[s["url"]] = f"HTTP {code}" + (f"：{js.get('error')}" if isinstance(js, dict) and js.get("error") else "")
                continue
            if 200 <= code < 300:
                _LAST_SERVER = s["url"]
                _maybe_stale_hint(rh)
                return js if isinstance(js, dict) else {}
            msg = js.get("error") if isinstance(js, dict) and js.get("error") else f"HTTP {code}"
            if code == 401 and token_path is None and auth_token is None:
                msg += "；" + login_hint(admin)
            raise Failed(code, msg, js if isinstance(js, dict) else None)
        if standby and len(why) == len(srvs) and all(w.startswith("备用：") for w in why.values()):   # 都连上了、都是备用：再试也一样
            raise Failed(409, standby.get("error") or "看板服务是备用", standby)
        if time.time() - t0 + wait > patience:
            raise Unreachable("连不上看板服务（试过 " + "；".join(f"{u}：{w}" for u, w in why.items()) + "）" + ca_hint(why.values()))
        time.sleep(wait)
        wait = min(wait * 2, BACKOFF_MAX)


def run(method: str, path: str, body=None, *, admin: bool = False, ap=None, timeout: float = 600, as_json: bool = False,
        token_path: Path | None = None) -> int:
    """命令行一条命令走接口：回话 {rc, out, err} 原样打出、按 rc 退出；usage 是参数错（ap.error，退出码 2）。
    as_json：标准输出改打回话的 data（只读命令的 --json，#52），err 照打。看板回了错打它的原因、退出 3（要管理员的命令未指定 token_path 且 403 时加一句该怎么办）；连不上退出 2。"""
    try:
        r = call(method, path, body, admin=admin, timeout=timeout, token_path=token_path)
    except Failed as e:
        print(f"[labmon] {e.msg}" + (f"；{ADMIN_HINT}" if admin and token_path is None and e.code == 403 else ""), file=sys.stderr)
        return 3
    except Unreachable as e:
        print(f"[labmon] {e}", file=sys.stderr)
        return 2
    if r.get("usage") and ap is not None:
        ap.error(r["usage"])
    sys.stdout.write(json.dumps(r.get("data"), ensure_ascii=False, indent=1) + "\n" if as_json else r.get("out") or "")
    sys.stdout.flush()
    sys.stderr.write(r.get("err") or "")
    return int(r.get("rc") or 0)


def login(name: str | None = None, admin: bool = False) -> int:
    """labmon login：问名字与口令（不回显、不进参数），在第一个连得上的入口登录、建一个令牌、退出；令牌原文只写进令牌文件（600）。
    缺省建 project 令牌（client.token）；--admin 建 1 小时的 admin 令牌（admin.token，不覆盖 client.token）。"""
    try:
        srvs = servers()
    except config.ConfigError as e:
        print(f"[labmon] {e}", file=sys.stderr)
        return 3
    try:
        name = name or input("看板登录名：").strip()
        pw = getpass.getpass("口令（自设口令，不是设置码）：")
    except (KeyboardInterrupt, EOFError):
        print("\n[labmon] 取消了", file=sys.stderr)
        return 3
    why = []
    for s in srvs:
        jar = http.cookiejar.CookieJar()
        op = opener(s["ctx"], urllib.request.HTTPCookieProcessor(jar))
        try:
            code, js, _ = _once(s, "POST", "/api/login", {"name": name, "password": pw}, {}, 30, op)
        except _Down as d:
            why.append(f"{s['url']}：{d.why}")
            continue
        if code != 200:
            if isinstance(js, dict) and js.get("need_setup"):
                setup_url = f"{s['url']}/login?setup&name={quote(name, safe='')}"
                print(
                    f"[labmon] {js.get('error') or '你输入的是设置码，不是登录口令'}\n"
                    f"[labmon] 请先在浏览器打开以下链接，用设置码设好个人口令（本次未计入错误次数）：\n"
                    f"  {setup_url}\n"
                    f"[labmon] 设好口令后再重新运行 labmon login{' --admin' if admin else ''}。",
                    file=sys.stderr,
                )
                return 3
            if isinstance(js, dict) and js.get("setup_expired"):
                print(
                    f"[labmon] {js.get('error') or '你输入的是已过期的设置码（24 小时有效），请管理员在「人员与账号」里重新生成'}",
                    file=sys.stderr,
                )
                return 3
            print(f"[labmon] 登录不上 {s['url']}：{(js or {}).get('error') or f'HTTP {code}'}", file=sys.stderr)
            return 3
        try:
            label = f"命令行（{socket.gethostname()}）" + ("（管理员）" if admin else "")
            code, js, _ = _once(s, "POST", "/api/tokens/add", {"name": label, "scopes": ["admin" if admin else "project"]}, {}, 30, op)
            if code != 200:
                print(f"[labmon] 建令牌没成：{(js or {}).get('error') or f'HTTP {code}'}", file=sys.stderr)
                return 3
            f = token_file(admin)
            write_atomic(f, js["token"] + "\n", mode=0o600)
            if admin:
                _save_admin_meta(f, js.get("until"))
        except _Down as d:
            print(f"[labmon] 建令牌时连接断了（{d.why}）：再跑一次 labmon login", file=sys.stderr)
            return 2
        try:
            _once(s, "POST", "/api/logout", {}, {}, 5, op)
        except _Down:
            pass
        until = f"，{config.fmt_time(js['until'])} 过期" if js.get("until") else ""
        print(f"[labmon] 已在 {s['url']} 登录 {name}，建了令牌「{js['name']}」（{'、'.join(js['scopes'])}{until}），原文写在 {f}（权限 600）；在看板「我的账号」里能吊销")
        hint = stale_hint(js.get("commit"))
        if hint:
            print(f"[labmon] {hint}")
        return 0
    print("[labmon] 连不上看板服务（试过 " + "；".join(why) + "）" + ca_hint(why), file=sys.stderr)
    return 2


def stale_hint(server_commit: str | None, skill_changes: list[str] | None = None) -> str | None:
    """看板在跑的提交与这份命令行不同时的那句（labmon login、labmon check、labmon wait 共用）：
    看板发的 wheel 装的叫它 labmon update；含 skill 变更时点出变更节并提醒重读 SKILL.md（仓库直跑模式仅在有 skill 变更时提示）。"""
    mine = dist.version()
    if not server_commit or server_commit == mine:
        return None
    changes = [c for c in (skill_changes or []) if isinstance(c, str) and c]
    if changes:
        shown = dist.skill_changes_text(changes)
        if dist.installed():
            return (f"看板已更新到 {dist.short(server_commit)}，这份命令行是 {dist.short(mine)}"
                    f"（含 skill 变更：{shown}）：跑 labmon update 更新并重读 {dist.skill_entry()}/SKILL.md")
        return (f"看板已更新到 {dist.short(server_commit)}，本地版本是 {dist.short(mine)}"
                f"（含 skill 变更：{shown}）：请更新代码并重读 SKILL.md")
    if not dist.installed():
        return None
    return f"看板已更新到 {dist.short(server_commit)}，这份命令行是 {dist.short(mine)}：跑 labmon update 换成同一版本"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _download_wheel() -> tuple[str, bytes, str]:
    """从首个能用的入口读取更新包。备用入口回 409 standby 时接着试。"""
    global _LAST_SERVER
    _LAST_SERVER = None
    try:
        srvs = servers()
    except (config.ConfigError, OSError) as e:
        raise Failed(0, str(e)) from e
    why = []
    tok = token()
    for srv in srvs:
        req = urllib.request.Request(srv["url"] + "/api/client/wheel", headers={HEADER: dist.version()})
        if tok:
            req.add_unredirected_header("Authorization", f"Bearer {tok}")
        try:
            with opener(srv["ctx"], _NoRedirect()).open(req, timeout=60) as r:
                name = r.headers.get_filename() or ""
                commit = r.headers.get(COMMIT_HEADER) or ""
                if not dist.wheel_name_ok(name, commit):
                    raise Failed(0, "看板给的更新包文件名或版本不对")
                _LAST_SERVER = srv["url"]
                return name, r.read(), commit
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise Failed(401, login_hint()) from e
            if e.code not in (409, *RETRY):
                raise Failed(e.code, f"看板拒绝发更新包：HTTP {e.code}") from e
            why.append(f"{srv['url']}：HTTP {e.code}")
        except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
            why.append(f"{srv['url']}：{getattr(e, 'reason', e)}")
    raise Unreachable("取不到客户端（试过 " + "；".join(why) + "）" + ca_hint(why))


def install_update(expected: str | None = None, auto: bool = False, *, force_skill: bool = False) -> tuple[str, dist.Installed | None]:
    """从看板安装更新包。自动更新时下载必须与刚收到的主看板响应同一版本。已是这一版时回 None（labmon update、wait 共用）。
    auto（wait 的自动更新）：这一版最近装不上、还没到再试的时候（dist.failed_wait），不下载、抛 Unavailable（#18）。装不上记下、装成清掉。"""
    global _LAST_SERVER
    _LAST_SERVER = None
    if auto and (why := dist.failed_wait(expected)):
        raise dist.Unavailable(why)
    name, data, commit = _download_wheel()
    if expected and commit != expected:
        raise dist.Unavailable("下载的版本与刚收到的看板版本不同，等下一轮再试")
    if commit == dist.version():
        return commit, None
    with tempfile.TemporaryDirectory() as d:
        wheel_path = Path(d) / name
        wheel_path.write_bytes(data)
        try:
            got = dist.install_wheel(wheel_path, commit, force_skill=force_skill)
        except (OSError, subprocess.SubprocessError, dist.Unavailable) as e:
            dist.note_failure(commit, e)
            raise
    dist.clear_failure()
    return commit, got


def update(*, force_skill: bool = False) -> int:
    """从看板取更新包。只在新版本安装成功后切换命令，并在结尾显式打印各客户端 skill 入口体检结果并自动同步精确公网入口（#867）。"""
    if not dist.installed():
        print("[labmon] 请先在看板的「我的 → 账号与安装」下载安装脚本。仓库里的版本用 git 更新。", file=sys.stderr)
        return 3
    global _LAST_SERVER
    _LAST_SERVER = None
    with suppress_stale_hint():
        try:
            commit, got = install_update(force_skill=force_skill)
        except Unreachable as e:
            print(f"[labmon] {e}", file=sys.stderr)
            return 2
        except Failed as e:
            print(f"[labmon] {e.msg}", file=sys.stderr)
            return 3
        except (OSError, subprocess.SubprocessError, dist.Unavailable) as e:
            print(f"[labmon] 安装更新失败：{e}", file=sys.stderr)
            return 3
    wheel_srv = _LAST_SERVER
    if got is None:
        print(f"[labmon] 已是看板的版本（{dist.short(commit)}）")
        for note in dist.ensure_skill(force=force_skill):       # 补齐缺失/修断链；--force-skill 一键覆盖旧副本
            print(f"[labmon] {note}")
    else:
        print(f"[labmon] 已安装看板的版本 {dist.short(commit)}")
        for note in got.notes:
            print(f"[labmon] {note}")
        mine = dist.skill_of(dist.HERE)
        if got.skill and mine.is_dir() and (changes := dist.skill_changes(mine, got.skill)):
            print(f"[labmon] {dist.skill_note(changes, dist.version(), commit, '在跑的会话请先重挂 labmon wait')}")
        if not dist.path_entry_points_to_fixed(got.path_entry, got.fixed):
            print(f"[labmon] 请使用 {got.fixed}，{got.path_entry} 仍指向原来的安装")
    for line in dist.skill_status_lines():
        print(f"[labmon] {line}")
    if note := public_sync_note(sync_public_server_from_board(only=wheel_srv)):
        print(f"[labmon] {note}")
    return 0


_PRIVATE_NETS = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("fc00::/7"),
)
_LOCAL_SUFFIXES = (".local", ".lan", ".lab", ".internal", ".home.arpa")


def _is_public_url(url: str) -> bool:
    """判断 client.toml 中的入口根地址是否为公网 HTTPS 入口（供 labmon url 拼接 Colab LABMON_URL 兜底，排除回环/私网/内网主机名）。"""
    if not url.startswith("https://"):
        return False
    host = (urlsplit(url).hostname or "").strip().lower().rstrip(".")
    if not host or host == "localhost":
        return False
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return "." in host and not host.endswith(_LOCAL_SUFFIXES)
    return not (ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast or any(ip in net for net in _PRIVATE_NETS))


def _clean_push_url(raw: object, *, require_public: bool = False) -> str | None:
    """校验并规范化可用于 Colab LABMON_URL 的 https:// 入口根地址：
    拒绝非字符串、空白/控制字符、逗号、query/fragment、userinfo 凭据与非法主机/端口；
    require_public=True 时另复用 _is_public_url() 排除回环/私网/内网主机名。"""
    if not isinstance(raw, str) or not raw:
        return None
    if any(ord(c) < 0x20 or ord(c) == 0x7F or c.isspace() for c in raw) or "," in raw or "?" in raw or "#" in raw:
        return None
    u = raw.rstrip("/")
    if not u.startswith("https://"):
        return None
    sp = urlsplit(u)
    if sp.scheme != "https" or sp.username is not None or sp.password is not None or sp.query or sp.fragment:
        return None
    if {"..", "."} & set(sp.path.split("/")):
        return None
    if config.host_pair(sp.netloc, 443) is None:
        return None
    try:
        port = sp.port
    except ValueError:
        return None
    if port is not None and not (1 <= port <= 65535):
        return None
    if require_public and not _is_public_url(u):
        return None
    return u


def _has_same_host_prefixed(pub: str, local_urls: list[str]) -> bool:
    """判断 local_urls 中是否已有与 pub 同 scheme + 同 (host, port) 且带非空路径前缀的入口（复用 dist.server_url_key，#863、#867）。"""
    pub_k = dist.server_url_key(pub)
    if pub_k is None or pub_k[2]:
        return False
    for u in local_urls:
        k = dist.server_url_key(u)
        if k is not None and k[0] == pub_k[0] and k[1] == pub_k[1] and k[2]:
            return True
    return False


def sync_public_server(board_urls: object, *, path: Path | None = None) -> tuple[str, str] | None:
    """将已认证主看板返回的精确公网入口无损同步到本地 client.toml（安全门槛层；读写、URL 归一、残缺升级与双重校验统一复用 dist.merge_client_servers，#867）。
    安全边界：仅信任 board_urls.public_exact is True 且通过 _clean_push_url(..., require_public=True) 的合法公网 https:// 地址；
    仅当目标 client.toml 已存在且含 [[servers]] 时更新（绝不为宿主机新建文件）；异常一律静默降级返回 None。"""
    if not isinstance(board_urls, dict) or board_urls.get("public_exact") is not True:
        return None
    pub = _clean_push_url(board_urls.get("public"), require_public=True)
    if pub is None:
        return None
    f = conf_file() if path is None else Path(path)
    try:
        actions = dist.merge_client_servers(
            f, [(pub, None)],
            create=False, upgrade_bare=True, backup=False, require_existing_servers=True,
        )
    except (dist.Unavailable, OSError, UnicodeError):
        return None
    for act, url, _ in actions:
        if act in ("added", "upgraded"):
            return act, url
    return None


def public_sync_note(res: tuple[str, str] | None, *, path: Path | None = None) -> str | None:
    """生成脱敏的本地公网入口同步提示（仅输出文件路径，不回显带路径前缀的公网 URL）。"""
    if not res:
        return None
    f = conf_file() if path is None else Path(path)
    verb = "更新" if res[0] == "upgraded" else "补齐"
    return f"已自动{verb}公网入口到 {f}"


def sync_public_server_from_board(*, timeout: float = 3, path: Path | None = None, only: str | None = None) -> tuple[str, str] | None:
    """短超时（patience=0）拉取一次主看板 GET /api/me?primary=1 并同步精确公网入口到本地 client.toml（update 与旧看板 wait 共用，#867）。
    - 新版看板对 GET /api/me?primary=1 在备用节点回 409 standby，自动轮转至主节点；
    - 配合调用方传入 only（来自刚响应 /api/wait 或 /api/client/wheel 的主节点 URL），即使面对忽略查询串的旧版看板也能精准绑定主节点；
    - 本机无 client.toml 或无令牌直接短路不发请求；网络/鉴权/写盘失败静默降级返回 None。"""
    f = conf_file() if path is None else Path(path)
    try:
        if not f.is_file() or not token():
            return None
    except OSError:
        return None
    target = only
    if target is not None:
        try:
            if not any(s["url"] == target for s in servers()):
                target = None
        except (config.ConfigError, OSError):
            return None
    with suppress_stale_hint():
        try:
            me = call("GET", "/api/me?primary=1", timeout=timeout, patience=0, only=target)
        except (Unreachable, Failed):
            return None
    return sync_public_server(me.get("board_urls") if isinstance(me, dict) else None, path=f)


def urls(pid: str | None = None, *, srvs: list[dict] | None = None) -> list[str]:
    """看板入口链接的唯一生成实现（每个入口一个，按 client.toml 顺序）：传入 pid 返回项目页链接，省略则返回看板根地址。"""
    items = servers() if srvs is None else srvs
    return [f"{s['url']}/p/{pid}/" for s in items] if pid else [f"{s['url']}/" for s in items]


def url_info(pid: str | None = None) -> dict:
    """labmon url [project] 的完整入口信息（#435、#851、#863）：复用 urls() 生成本地入口链接，再合并服务端下发的推模式边缘入口与公网入口。
    若本机有令牌，以短超时（patience=0）拉取 GET /api/me 读取 ephemeral_urls 与 board_urls；连不上或未登录时静默降级，保持离线可用。
    当 board_urls.public_exact 为假（仅域名/IP 缺子路径前缀）且本地 client.toml 已有同主机（同 scheme+netloc）带路径前缀的公网入口时，
    不将缺前缀的残缺地址拼入 labmon_url。
    labmon_url 按「ephemeral_urls → 本地公网 HTTPS 入口 → board_urls.public（合法公网 https://）」保序去重拼接。"""
    srvs = servers()
    page_urls = urls(pid, srvs=srvs)
    pub_urls = [u for s in srvs if (u := _clean_push_url(s["url"], require_public=True)) is not None]
    ephemeral: list[str] = []
    board_pub: list[str] = []
    if token():
        try:
            me = call("GET", "/api/me", timeout=3, patience=0)
        except (Unreachable, Failed):
            me = {}
        if isinstance(me, dict):
            raw = me.get("ephemeral_urls")
            if isinstance(raw, list):
                ephemeral = list(dict.fromkeys(
                    u for x in raw if (u := _clean_push_url(x)) is not None
                ))
            b_urls = me.get("board_urls")
            if isinstance(b_urls, dict):
                if (pub := _clean_push_url(b_urls.get("public"), require_public=True)) is not None:
                    pub_exact = bool(b_urls.get("public_exact"))
                    if pub_exact or not _has_same_host_prefixed(pub, pub_urls):
                        board_pub = [pub]
    merged = list(dict.fromkeys([*ephemeral, *pub_urls, *board_pub]))
    return {"project": pid, "urls": page_urls, "ephemeral_urls": ephemeral, "labmon_url": ",".join(merged)}

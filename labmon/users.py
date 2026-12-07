"""看板的账号、会话与令牌（#160）：谁能打开看板、能做什么。请求的鉴权只经 check（serve.Handler._allow 按路由表 serve.ROUTES 调）。

文件：状态根目录下的 users.json（权限 600）。口令只存 PBKDF2 哈希，设置码、会话与令牌只存 SHA-256，原文不落盘、不打印、不进日志：
    {"users": {名字: {"role": "admin"|"user", "pw": "pbkdf2_sha256$轮数$盐$哈希" 或 null（还没设、被重置了）,
                      "setup": {"h": 设置码的 SHA-256, "until": epoch 秒} 或 null, "fails": 连着输错几次, "lock": 锁到何时,
                      "t": 建于, "by": 谁建的, "fleet_person": 绑着的组内人员名 或 null（暂不关联；#19 起每个账号都有这个键，people_of）}},
     "sessions": {SHA-256: {"user", "t", "seen", "until", "entry", "ua"}},
     "tokens":   {SHA-256: {"user", "name", "scopes", "t", "seen", "until"（admin 令牌 1 小时，其余 null）}}}
读改写整段互斥（_edit：进程内锁 + 旁边 users.lock 上的 flock；看板服务与命令行 labmon user 会同时改）；读按 inode、修改时刻、大小缓存（_read），
每次请求都查、改了就重读，所以吊销、撤管理员下一次请求就生效。

作用域（SCOPES）：read 只读；project 项目的写操作（立即采集、调度、登记、归档、改配置），含 read；deploy 部署核对（读与立即采集，核对通过后推进问题报告为已部署，#657），含 read；
backup 备份（#163），含 read；reports 总控的等待：读问题报告元数据（#200），按已关闭的公开单号把回执推进为已修复（#657）；admin 全部，1 小时过期。另有只给浏览器会话的 account：改自己的口令、管自己的令牌（令牌不能再造令牌）。
实际权限 = 令牌的作用域（会话取角色的全部）∩ 角色能做的（ROLE_SCOPES：管理员全部，普通用户只读与项目）。
普通用户的项目写操作另按对象核（#167）：只能动自己是主人的项目（owns，owner_of），只能用主机清单里列着他的主机（may_host，config.host_users），
清单登记按全局快照的 regs 认是谁的（need_reg、need_list）；serve.Handler._own 按路由表的 own 列调这几个。看的也只有自己的（access、view、visible）。
入口（ENTRIES）：lan 内网入口，public 公网入口（管理员可按账号允许平台操作）（只绑回环，给隧道接）。
"""
from __future__ import annotations

import base64
try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]
import hashlib
import hmac
import json
import math
import os
import posixpath
import re
import secrets
import struct
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from http.cookies import CookieError, SimpleCookie
from pathlib import Path

from . import caps as CP
from . import disk as DK
from . import lease as LS
from . import projects as PJ
from .config import CLIENT_HEADER, COMMIT_RE, ConfigError, active_hosts, all_hosts, host_owner, host_users, is_entry, is_other_private_host, is_personal_host, member_owner, pause_by, pools, remove_pool_member, resolve_pool, sched, set_host_users, share_host, user_hosts
from .records import EVENT_CATS, RAW_DETAIL_KINDS, cat_of, log_events, schedule_project
from .state import file_sig, snapshot, state_root, write_atomic
from .worker.pure import DOMAIN, WAIT_STATE_MAP, is_hold, list_path, other_load, path_key, same_list, wait_state, waiting_gpu_n  # noqa: F401 — 与 worker 共用唯一实现

CLIENT_RECENT_S = 30 * 86400

ITER = 600_000                 # PBKDF2-SHA256 的轮数：随哈希存，以后加轮数旧口令照样认（测试里调低）
SESSION_S = 30 * 86400         # 会话 30 天，滑动续期
TOUCH_S = 3600                 # 会话、令牌的“最后用”至多每小时落盘一次（会话同时续期、重发 Cookie）
CLIENT_TOUCH_S = 300           # 令牌报来的客户端版本变了至多每 5 分钟落盘一次（#19：同一令牌被两个版本交替用时不每次写账号库）
SETUP_S = 86400                # 设置码 24 小时有效，用一次作废
ADMIN_TOKEN_S = 3600           # admin 令牌 1 小时过期
USER_PROJECTS = 20             # 普通用户名下最多几个项目（含已归档的，#18；need_room）
FAIL_MAX, LOCK_S = 5, 900      # 同一名字连着输错 5 次（口令、设置码一起算）锁 15 分钟
PW_MIN = 8
COOKIE = "labmon_s"
SCOPES = {"read": "只读", "project": "项目", "deploy": "部署", "backup": "备份", "reports": "问题报告", "admin": "管理员"}
SCOPE_HELP = {"read": "看页面与数据（GET）", "project": "项目的写操作：立即采集、调度的优先与暂停、搬与移除登记、项目配置、归档与恢复、提交问题报告",
              "deploy": "部署脚本：读数据、立即采集、核对通过后把已修复的问题报告推进为已部署", "backup": "备份脚本：读数据、取冷备（GET /api/admin/backup，#163）", "reports": "总控等待与分诊：读报告编号、报告人、提交时间与处置状态，写入分诊回执，按已关闭的公开单号把已采纳的报告推进为已修复", "admin": "全部，含账号与平台操作；1 小时过期"}
IMPLIES = {"read": {"read"}, "project": {"project", "read"}, "deploy": {"deploy", "read"}, "backup": {"backup", "read"}, "reports": {"reports"}, "admin": set(SCOPES)}
ACCOUNT = "account"
ROLES = {"admin": "管理员", "user": "普通用户"}
ROLE_SCOPES = {"admin": frozenset(SCOPES), "user": frozenset({"read", "project"})}
ENTRIES = {"lan": "内网入口", "public": "公网入口"}
NAME_RE = re.compile(r"[A-Za-z][A-Za-z0-9_.-]{0,31}")
NAME_RULE = "登录名要字母开头，只用字母、数字与 _ . -，最多 32 个"
CODE_ABC = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"      # 设置码去掉易混的 0 O 1 I
FLEET_CATS = {"op", "keepalive", "borrow", "disk"}  # 普通用户看不到的记录分类（平台操作、保活、借用、共享盘：都是组内服务器的事）
AVATAR_MAX_BYTES = 128 * 1024                        # 头像文件体积上限（128 KiB，#458）
AVATAR_MAX_DIM = 512                                 # 头像宽高硬上限（1..512 像素，防像素炸弹）
AVATAR_MIME = {"png": "image/png", "jpg": "image/jpeg", "webp": "image/webp"}
_PNG_SIG = b"\x89PNG\r\n\x1a\n"


class Denied(Exception):
    """不让做：code 是 HTTP 状态码（401 没登录或凭据失效、403 没权限或改口令时原口令不对、400/404/409 输入不对或不能做、429 锁着），
    msg 是给人看的一句；extra 为可选附加字段（如 need_setup / setup_expired，绝不含凭据原文）。"""

    def __init__(self, code: int, msg: str, extra: dict | None = None):
        super().__init__(msg)
        self.code, self.msg, self.extra = code, msg, dict(extra) if extra else {}


@dataclass
class Ident:
    """这次请求是谁：name、role、scopes（实际权限，会话另含 account）、via（session / token）、key（会话或令牌的 SHA-256）。
    cookie：会话这次续了期，要把 Cookie 原文重发给这个浏览器（只在内存里）。"""
    name: str
    role: str
    scopes: frozenset
    via: str
    key: str
    cookie: str | None = None


def path() -> Path:
    return state_root() / "users.json"


def _blank() -> dict:
    return {"users": {}, "sessions": {}, "tokens": {}}


def _parse(text: str) -> dict:
    try:
        d = json.loads(text)
    except ValueError:
        return _blank()
    return {k: d[k] if isinstance(d, dict) and isinstance(d.get(k), dict) else {} for k in _blank()}


_LOCK = threading.Lock()
_CACHE: list = [None, _blank()]          # [(inode, 修改时刻, 大小), 数据]：一次换整个列表项，线程间不会读到对不上的一对


def _read() -> dict:
    """当前的账号数据（只读，别改它）：文件没变就用缓存。没有或写坏了是空的：没有账号，谁也进不来（只能在本机 labmon user add 重建）。"""
    p = path()
    try:
        sig = file_sig(p)
        c = _CACHE
        if c[0] != sig:
            c[:] = [sig, _parse(p.read_text(encoding="utf-8"))]
        return c[1]
    except OSError:
        return _blank()


@contextmanager
def _edit(*, write=True):
    """users.json 读 → 改 → 写的整段互斥（同 projects._locked）：给出现读的数据，改完原子写回（600）；里面抛错就不写。"""
    with _LOCK:
        p = path()
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p.with_suffix(".lock"), "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            try:
                d = _parse(p.read_text(encoding="utf-8"))
            except OSError:
                d = _blank()
            yield d
            if write:
                write_atomic(p, json.dumps(d, ensure_ascii=False, indent=1), mode=0o600)


def _h(raw: str) -> str:
    return hashlib.sha256(raw.encode()).hexdigest()


def _b64(b: bytes) -> str:
    return base64.b64encode(b).decode()


_KDF = threading.Lock()                 # PBKDF2 一次约 0.3 秒，进程内一次只算一个：挡住并发登录把 CPU 吃满


def hash_pw(pw: str, it: int | None = None) -> str:
    """口令的存法：pbkdf2_sha256$轮数$盐$哈希（盐 16 字节随机，Base64）。"""
    it, salt = it or ITER, secrets.token_bytes(16)
    with _KDF:
        dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, it)
    return f"pbkdf2_sha256${it}${_b64(salt)}${_b64(dk)}"


def _pw_ok(stored: str | None, pw: str) -> bool:
    """口令对不对：按存着的轮数与盐重算，常数时间比较。没设口令的也算一遍（不让人从耗时看出来）。"""
    try:
        algo, it, salt, want = (stored or "").split("$")
        it, salt, want = int(it), base64.b64decode(salt), base64.b64decode(want)
        assert algo == "pbkdf2_sha256" and it > 0
    except (ValueError, AssertionError):
        it, salt, want = ITER, b"labmon-no-such-pw", b""
    with _KDF:
        dk = hashlib.pbkdf2_hmac("sha256", pw.encode(), salt, it)
    return hmac.compare_digest(dk, want)


def _canon(code: str) -> str:
    """设置码不分大小写、不管空格与连字符。"""
    return re.sub(r"[^0-9A-Z]", "", (code or "").upper())


_DUMMY_SETUP_H = hashlib.sha256(b"000000000000").hexdigest()


def _setup_code_ok(u: dict | None, code: str) -> bool:
    """设置码校验的唯一实现（setup 与 login 误填设置码兜底共用）：恒定执行规范化、SHA-256 与常数时间比对。"""
    setup_rec = (u or {}).get("setup")
    want = setup_rec.get("h") if isinstance(setup_rec, dict) else None
    got = _h(_canon(code))
    matched = hmac.compare_digest(got, want or _DUMMY_SETUP_H)
    return bool(want) and matched


def _new_code(t: float) -> tuple[str, dict]:
    c = "".join(secrets.choice(CODE_ABC) for _ in range(12))
    return f"{c[:4]}-{c[4:8]}-{c[8:]}", {"h": _h(c), "until": round(t + SETUP_S)}


def _check_pw(pw: str) -> None:
    if len(pw or "") < PW_MIN:
        raise Denied(400, f"口令至少 {PW_MIN} 个字符")


def _key(users: dict, name: str) -> str | None:
    """按名字找账号（不分大小写）；没有返回 None。"""
    name = (name or "").strip()
    if name in users:
        return name
    low = [k for k in users if k.lower() == name.lower()]
    return low[0] if len(low) == 1 else None


def _admins(d: dict) -> list[str]:
    return [k for k, u in d["users"].items() if u.get("role") == "admin"]


def admins() -> list[str]:
    """各管理员的名字（service.notify：给管理员的提醒另推到他们自己填的推送，#167）。"""
    return _admins(_read())


def account(name: str | None) -> dict | None:
    """有没有这个账号（不分大小写）：{name 账号库里的写法, role}；没有返回 None（换主人、开主机、推给项目主人前查）。"""
    users = _read()["users"]
    k = _key(users, name) if name else None
    return {"name": k, "role": users[k].get("role")} if k else None


def _prune(d: dict, t: float) -> None:
    """改文件时顺手去掉过期的会话与令牌、账号已不在的。"""
    for kind in ("sessions", "tokens"):
        d[kind] = {k: r for k, r in d[kind].items() if r.get("user") in d["users"] and not (r.get("until") and r["until"] < t)}


def _log(msg: str) -> None:
    log_events([{"kind": "account", "msg": msg}])


# ---------- 登录、设置码、改口令：连着输错 FAIL_MAX 次锁 LOCK_S ----------
_GHOST: dict[str, list] = {}            # 不存在的名字：在内存里同样计数（[连着错几次, 锁到何时]），回话与真账号一样，不让人试出哪些名字存在


def _locked(name: str, u: dict | None, t: float) -> None:
    until = (u.get("lock") or 0) if u else (_GHOST.get(name.lower()) or [0, 0])[1]
    if until > t:
        raise Denied(429, f"连着输错 {FAIL_MAX} 次，已锁定，约 {math.ceil((until - t) / 60)} 分钟后再试")


def _attempt(name: str, t: float, verify, apply, fail_msg: str, prep=None, slow: bool = True, fail_code: int = 401, on_fail=None):
    """一次要验口令或设置码的尝试：先看锁没锁，再验（verify(账号) 返回对不对，在文件锁外算），
    对了在同一次读改写里清零计数、apply(数据, 名字, prep 的结果)；错了记一次、满 FAIL_MAX 锁 LOCK_S，抛 Denied(fail_code, fail_msg)。
    写之前按文件里最新的账号再查一次锁：并发的几次都在第一次失败落盘前过了开头那次检查、排在 PBKDF2 上，
    别的已经把账号锁上时，对的也不收、不清锁，错的不再记次数。
    验与写之间口令或设置码被别处改了的，按错算（验的是旧的）。slow：验的是口令，不存在的名字照样算一次 PBKDF2，耗时上看不出名字在不在。
    fail_code：登录、设置码错了是 401；已登录的人改口令时原口令错了是 403（会话还有效，页面不该当作掉了登录跳登录页）。
    on_fail：可选锁内失败兜底回调 on_fail(cur, snap_u)，仅在 verify 失败、锁内复核 cur 存在且未锁定时调用；抛 Denied 时直接退出，不落盘、不累加 fails。"""
    d = _read()
    k = _key(d["users"], name)
    u = d["users"].get(k) if k else None
    _locked(name, u, t)
    ok = bool(u) and verify(u)
    if not u:
        if slow:
            _pw_ok(None, "-")
        if len(_GHOST) > 5000:
            _GHOST.clear()
        g = _GHOST.setdefault(name.lower(), [0, 0])
        g[0] += 1
        if g[0] >= FAIL_MAX:
            _GHOST[name.lower()] = [0, t + LOCK_S]
        raise Denied(fail_code, fail_msg)
    extra = prep() if ok and prep else None
    with _edit() as d:
        cur = d["users"].get(k)
        if cur is None:
            raise Denied(fail_code, fail_msg)
        _locked(name, cur, t)
        if ok and all(cur.get(f) == u.get(f) for f in ("pw", "setup")):
            cur.pop("fails", None)
            cur.pop("lock", None)
            _prune(d, t)
            return apply(d, k, extra)
        if not ok and on_fail is not None:
            on_fail(cur, u)
        cur["fails"] = (cur.get("fails") or 0) + 1
        lock = cur["fails"] >= FAIL_MAX
        if lock:
            cur["fails"], cur["lock"] = 0, round(t + LOCK_S)
    if lock:
        _log(f"账号 {k} 连着输错 {FAIL_MAX} 次，锁 {LOCK_S // 60} 分钟")
    raise Denied(fail_code, fail_msg)


def _session(d: dict, name: str, entry: str, ua: str, t: float) -> str:
    raw = secrets.token_urlsafe(32)
    d["sessions"][_h(raw)] = {"user": name, "t": round(t), "seen": round(t), "until": round(t + SESSION_S), "entry": entry, "ua": (ua or "")[:160]}
    return raw


def login(name: str, pw: str, entry: str, ua: str = "", t: float | None = None) -> tuple[str, str]:
    """用口令登录：返回 (会话原文（放进 Cookie）, 账号名)。
    跑完锁定检查与完整 PBKDF2 校验失败后，在锁内复核最新快照未锁定且 setup 未变更，
    仅当「真实登录名 + 60-bit 真实设置码」同时常数时间匹配时返回 409 need_setup（未过期）或 400 setup_expired（已过期），
    不累加失败次数、不消耗设置码、不回传原文。"""
    t = time.time() if t is None else t
    raw_pw = pw or ""

    def on_fail(cur: dict, snap_u: dict) -> None:
        if cur.get("setup") != snap_u.get("setup"):
            return
        if not _setup_code_ok(cur, raw_pw):
            return
        if (cur.get("setup") or {}).get("until", 0) < t:
            raise Denied(400, "你输入的是已过期的设置码（24 小时有效），请管理员在「人员与账号」里重新生成", {"setup_expired": True})
        raise Denied(409, "你输入的是设置码，不是登录口令；请先用它设置个人口令", {"need_setup": True})

    return _attempt(name, t, lambda u: _pw_ok(u.get("pw"), raw_pw),
                    lambda d, k, _: (_session(d, k, entry, ua, t), k), "登录名或口令不对", on_fail=on_fail)


def setup(name: str, code: str, pw: str, entry: str, ua: str = "", t: float | None = None) -> tuple[str, str]:
    """用设置码设口令（新加的账号、被重置的）并登录：返回 (会话原文, 账号名)。设置码用一次就作废。"""
    t = time.time() if t is None else t
    _check_pw(pw)

    def apply(d, k, new):
        u = d["users"][k]
        if (u.get("setup") or {}).get("until", 0) < t:
            raise Denied(400, "设置码已过期（24 小时有效），请管理员在「人员与账号」里重新生成")
        u.update(pw=new, setup=None)
        _log(f"账号 {k} 用设置码设了口令")
        return _session(d, k, entry, ua, t), k
    return _attempt(name, t, lambda u: _setup_code_ok(u, code),
                    apply, "登录名或设置码不对", prep=lambda: hash_pw(pw), slow=False)


def change_pw(who: Ident, old: str, new: str, t: float | None = None) -> str:
    """改自己的口令（要原口令）：别的浏览器都要重新登录，这个浏览器的会话留着；令牌不动。"""
    t = time.time() if t is None else t
    _check_pw(new)

    def apply(d, k, h):
        d["users"][k]["pw"] = h
        n = len(d["sessions"])
        d["sessions"] = {s: r for s, r in d["sessions"].items() if r["user"] != k or s == who.key}
        return "口令改好了" + (f"；别的 {n - len(d['sessions'])} 个浏览器要重新登录" if n > len(d["sessions"]) else "")
    msg = _attempt(who.name, t, lambda u: _pw_ok(u.get("pw"), old or ""), apply, "原口令不对", prep=lambda: hash_pw(new), fail_code=403)
    _log(f"账号 {who.name} 改了口令")
    return msg


def logout(headers, t: float | None = None) -> None:
    """退出：删掉这个浏览器的会话（没有、已过期的也算退出了）。"""
    raw = cookie_of(headers)
    if raw and _h(raw) in _read()["sessions"]:
        with _edit() as d:
            d["sessions"].pop(_h(raw), None)


# ---------- 自定义头像（#458）：纯标准库纵深校验 + 哈希路径隔离存储 ----------
def avatar_dir() -> Path:
    return state_root() / "avatars"


def avatar_path(name: str, ext: str) -> Path:
    """头像磁盘路径：用账号名小写 SHA-256 拼文件名，绝不用原始用户名拼路径（防路径遍历）。"""
    if ext not in AVATAR_MIME:
        raise Denied(400, "不支持的头像格式")
    return avatar_dir() / f"{_h(name.lower())}.{ext}"


def _remove_avatar_files(name: str) -> None:
    for ext in AVATAR_MIME:
        try:
            avatar_path(name, ext).unlink()
        except FileNotFoundError:
            pass
        except OSError:
            pass


def _parse_png(raw: bytes) -> tuple[int, int]:
    if len(raw) < 33 or raw[:8] != _PNG_SIG:
        raise Denied(400, "头像不是有效的 PNG 图片")
    ihdr_len = struct.unpack(">I", raw[8:12])[0]
    if ihdr_len != 13 or raw[12:16] != b"IHDR":
        raise Denied(400, "PNG 头部（IHDR）无效或已损坏")
    w, h = struct.unpack(">II", raw[16:24])
    pos, n, seen_iend = 8, len(raw), False
    while pos < n:
        if pos + 12 > n:
            raise Denied(400, "PNG 图片数据已截断或损坏")
        clen = struct.unpack(">I", raw[pos:pos + 4])[0]
        ctype = raw[pos + 4:pos + 8]
        if ctype in (b"acTL", b"fcTL", b"fdAT"):
            raise Denied(400, "不支持动态 PNG（APNG）头像，请上传静态图片")
        end = pos + 12 + clen
        if end > n:
            raise Denied(400, "PNG 数据块越界或已截断")
        pos = end
        if ctype == b"IEND":
            if clen != 0 or pos != n:
                raise Denied(400, "PNG 结尾无效")
            seen_iend = True
            break
    if not seen_iend:
        raise Denied(400, "PNG 缺少 IEND 结束块")
    return w, h


def _parse_jpeg(raw: bytes) -> tuple[int, int]:
    n = len(raw)
    if n < 4 or raw[:2] != b"\xff\xd8":
        raise Denied(400, "头像不是有效的 JPEG 图片")
    pos, dims = 2, None
    while pos < n:
        if raw[pos] != 0xff:
            raise Denied(400, "JPEG 结构无效")
        while pos < n and raw[pos] == 0xff:
            pos += 1
        if pos >= n:
            raise Denied(400, "JPEG 数据已截断")
        marker = raw[pos]
        pos += 1
        if marker == 0xd9:
            break
        if marker == 0xda:
            break
        if marker == 0x01 or 0xd0 <= marker <= 0xd7:
            continue
        if pos + 2 > n:
            raise Denied(400, "JPEG 分段已截断")
        seg_len = struct.unpack(">H", raw[pos:pos + 2])[0]
        if seg_len < 2 or pos + seg_len > n:
            raise Denied(400, "JPEG 分段长度越界")
        if marker in (0xc0, 0xc1, 0xc2):
            if seg_len < 7:
                raise Denied(400, "JPEG 帧头（SOF）无效")
            h, w = struct.unpack(">HH", raw[pos + 3:pos + 7])
            dims = (w, h)
        pos += seg_len
    if dims is None:
        raise Denied(400, "JPEG 缺少有效的帧头（SOF0/SOF1/SOF2）")
    if not raw.rstrip(b"\x00").endswith(b"\xff\xd9"):
        raise Denied(400, "JPEG 数据不完整（缺少 EOI）")
    return dims


def _parse_webp(raw: bytes) -> tuple[int, int]:
    n = len(raw)
    if n < 20 or raw[:4] != b"RIFF" or raw[8:12] != b"WEBP":
        raise Denied(400, "头像不是有效的 WebP 图片")
    riff_size = struct.unpack("<I", raw[4:8])[0]
    if riff_size < 12 or 8 + riff_size != n:
        raise Denied(400, "WebP 文件长度与头部不符")
    fourcc = raw[12:16]
    csize = struct.unpack("<I", raw[16:20])[0]
    if 20 + csize > n:
        raise Denied(400, "WebP 数据块越界或已截断")
    payload = raw[20:20 + csize]
    if fourcc == b"VP8 ":
        if csize < 10 or (payload[0] & 1) != 0 or payload[3:6] != b"\x9d\x01\x2a":
            raise Denied(400, "WebP（VP8）帧头无效")
        w = struct.unpack("<H", payload[6:8])[0] & 0x3fff
        h = struct.unpack("<H", payload[8:10])[0] & 0x3fff
    elif fourcc == b"VP8L":
        if csize < 5 or payload[0] != 0x2f:
            raise Denied(400, "WebP（VP8L）帧头无效")
        bits = struct.unpack("<I", payload[1:5])[0]
        w = (bits & 0x3fff) + 1
        h = ((bits >> 14) & 0x3fff) + 1
    elif fourcc == b"VP8X":
        if csize < 10:
            raise Denied(400, "WebP（VP8X）头部无效")
        if payload[0] & 0x02:
            raise Denied(400, "不支持动态 WebP 头像，请上传静态图片")
        w = int.from_bytes(payload[4:7], "little") + 1
        h = int.from_bytes(payload[7:10], "little") + 1
        pos = 20 + csize + (csize & 1)
        while pos < n:
            if pos + 8 > n:
                raise Denied(400, "WebP 扩展块已截断")
            sub_cc = raw[pos:pos + 4]
            if sub_cc in (b"ANIM", b"ANMF"):
                raise Denied(400, "不支持动态 WebP 头像，请上传静态图片")
            sub_sz = struct.unpack("<I", raw[pos + 4:pos + 8])[0]
            end = pos + 8 + sub_sz
            if end > n:
                raise Denied(400, "WebP 扩展块长度越界")
            pos = end + (sub_sz & 1)
    else:
        raise Denied(400, "不支持的 WebP 子格式")
    return w, h


def parse_avatar(raw: bytes) -> tuple[str, int, int]:
    """自定义头像的唯一纵深安全校验（纯标准库，不信任客户端扩展名与 MIME，#458）：
    限制体积 <= 128 KiB，按魔数与内部帧头仅放行静态 PNG / JPEG / WebP，强制 1 <= width, height <= 512。"""
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        raise Denied(400, "头像图片不能为空")
    raw = bytes(raw)
    if len(raw) > AVATAR_MAX_BYTES:
        raise Denied(413, f"头像图片不能超过 {AVATAR_MAX_BYTES // 1024} KiB")
    if raw.startswith(_PNG_SIG):
        ext, (w, h) = "png", _parse_png(raw)
    elif raw.startswith(b"\xff\xd8"):
        ext, (w, h) = "jpg", _parse_jpeg(raw)
    elif len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        ext, (w, h) = "webp", _parse_webp(raw)
    else:
        raise Denied(400, "仅支持 PNG、JPEG 或 WebP 格式的静态图片")
    if not (1 <= w <= AVATAR_MAX_DIM and 1 <= h <= AVATAR_MAX_DIM):
        raise Denied(400, f"头像尺寸须在 1×1 到 {AVATAR_MAX_DIM}×{AVATAR_MAX_DIM} 像素之间（当前 {w}×{h}）")
    return ext, w, h


def set_avatar(name: str, raw: bytes) -> dict:
    """上传或更新本人自定义头像（#458）：受 lease.need 保护，经 parse_avatar 校验后原子落盘并记录 avatar_v / avatar_ext。"""
    LS.need("更新头像")
    ext, w, h = parse_avatar(raw)
    raw = bytes(raw)
    ver = hashlib.sha256(raw).hexdigest()[:12]
    with _edit() as d:
        k = _key(d["users"], name)
        if not k:
            raise Denied(404, f"没有账号 {name}")
        u = d["users"][k]
        old_ext = u.get("avatar_ext")
        write_atomic(avatar_path(k, ext), raw, mode=0o600)
        if old_ext in AVATAR_MIME and old_ext != ext:
            try:
                avatar_path(k, old_ext).unlink()
            except OSError:
                pass
        u["avatar_v"] = ver
        u["avatar_ext"] = ext
    _log(f"账号 {k} 更新了头像（{ext.upper()} {w}×{h}）")
    return {"avatar_v": ver, "ext": ext, "width": w, "height": h, "msg": "头像已更新"}


def clear_avatar(name: str) -> dict:
    """清除本人自定义头像并恢复默认文字缩写（#458）：受 lease.need 保护，同步清理磁盘文件。"""
    LS.need("清除头像")
    with _edit() as d:
        k = _key(d["users"], name)
        if not k:
            raise Denied(404, f"没有账号 {name}")
        u = d["users"][k]
        u.pop("avatar_v", None)
        u.pop("avatar_ext", None)
        _remove_avatar_files(k)
    _log(f"账号 {k} 恢复了默认头像")
    return {"avatar_v": None, "msg": "已恢复默认头像"}


def avatar_meta(name: str) -> tuple[str, str, str, Path] | None:
    """只读查内存 users._read() 返回账号头像元数据 (canonical_name, mime, ver, path)，零磁盘文件读取（#518）；
    不存在或未设头像返回 None，供 /api/avatar/<name> 优先判 304 与 read_avatar 共用。"""
    users = _read()["users"]
    k = _key(users, name)
    if not k:
        return None
    u = users.get(k) or {}
    ver, ext = u.get("avatar_v"), u.get("avatar_ext")
    if not ver or ext not in AVATAR_MIME:
        return None
    return k, AVATAR_MIME[ext], str(ver), avatar_path(k, ext)


def read_avatar(name: str, viewer: Ident | None = None) -> tuple[bytes, str, str] | None:
    """按账号名读取头像字节与真实 MIME（前端人员头像经 avatars.people 映射为明确账号名，消除账号/人员同名歧义，#458、#487）；
    所有已登录用户共享读取已设头像（按账号名大小写不敏感解析），不存在或未设头像返回 None（路由层回 404）。"""
    _ = viewer
    meta = avatar_meta(name)
    if meta is None:
        return None
    _, mime, ver, fpath = meta
    try:
        data = fpath.read_bytes()
    except OSError:
        return None
    return data, mime, ver


def avatars_map(who: Ident | None = None) -> dict:
    """下发给前端的头像版本映射 {"users": {账号名: avatar_v}, "people": {人员名: [账号名, avatar_v]}}（无头像时返回空字典）：
    显式区分账号名与组内人员名，彻底消除跨命名空间碰撞；
    对所有已登录用户（普通用户与管理员一致）统一返回全站已设头像用户的映射（#487）。"""
    _ = who
    users = _read()["users"]
    links = people_of(users)
    u_map: dict[str, str] = {}
    p_map: dict[str, list[str]] = {}
    for k, u in users.items():
        ver = u.get("avatar_v")
        if not ver or u.get("avatar_ext") not in AVATAR_MIME:
            continue
        v = str(ver)
        u_map[k] = v
        person, err = links.get(k, (None, None))
        if person and not err:
            p_map[person] = [k, v]
    if not u_map and not p_map:
        return {}
    return {"users": u_map, "people": p_map}


def share_candidates() -> dict:
    """只读返回所有已登记账号的精简脱敏列表（GET /api/hosts/external/candidates，唯一实现，#481）：
    仅包含 {"name", "person", "avatar_v"} 并按账号名排序，供普通用户与管理员的统一可视化选人 UI 使用；
    绝不暴露 role、public_ops、pw、setup、lock、sessions、tokens 等任何管理或敏感字段。"""
    users = _read()["users"]
    links = people_of(users)
    items: list[dict] = []
    for k, u in sorted(users.items(), key=lambda x: x[0].lower()):
        person, err = links.get(k, (None, None))
        ver = u.get("avatar_v")
        av = str(ver) if (ver and u.get("avatar_ext") in AVATAR_MIME) else None
        items.append({
            "name": k,
            "person": person if (person and not err) else None,
            "avatar_v": av,
        })
    return {"candidates": items}


# ---------- 每次请求：是谁、能不能做 ----------
def cookie_of(headers) -> str | None:
    c = SimpleCookie()
    try:
        c.load(headers.get("Cookie") or "")
    except CookieError:
        return None
    m = c.get(COOKIE)
    return m.value if m and m.value else None


def ident(headers, t: float | None = None) -> Ident:
    """这次请求是谁：Authorization: Bearer <令牌>，或 Cookie 里的会话。没带、无效、过期、吊销都抛 Denied(401)。
    会话用满 TOUCH_S 续期一次（Ident.cookie 要重发），令牌记最后用。"""
    t = time.time() if t is None else t
    auth = (headers.get("Authorization") or "").strip()
    if auth:
        kind, _, raw = auth.partition(" ")
        if kind.lower() != "bearer" or not raw.strip():
            raise Denied(401, "Authorization 头要写成 Bearer <令牌>")
        via, raw = "token", raw.strip()
    else:
        via, raw = "session", cookie_of(headers)
        if not raw:
            raise Denied(401, "要先登录")
    d, k = _read(), _h(raw)
    rec = d["sessions" if via == "session" else "tokens"].get(k)
    u = d["users"].get(rec.get("user")) if rec else None
    if not u or (rec.get("until") and rec["until"] < t):
        raise Denied(401, "登录已过期或已退出，请重新登录" if via == "session" else "令牌无效、已过期或已吊销")
    role = u.get("role") if u.get("role") in ROLES else "user"
    if via == "session":
        scopes = ROLE_SCOPES[role] | {ACCOUNT}
    else:
        scopes = frozenset(set().union(*(IMPLIES.get(s, set()) for s in rec.get("scopes") or [])) & ROLE_SCOPES[role])
    who = Ident(rec["user"], role, frozenset(scopes), via, k)
    version = headers.get(CLIENT_HEADER, "") if via == "token" else ""
    version = version if COMMIT_RE.fullmatch(version) else None
    touch = t - (rec.get("seen") or 0) >= TOUCH_S
    if touch or _observe(rec, version, t):
        with _edit() as d:
            r = d["sessions" if via == "session" else "tokens"].get(k)
            if r:
                if t - (r.get("seen") or 0) >= TOUCH_S:
                    r["seen"] = round(t)
                    if via == "session":
                        r["until"] = round(t + SESSION_S)
                        who.cookie = raw
                if _observe(r, version, t):
                    r.update(client_commit=version, client_seen=round(t))
    return who


def _observe(r: dict, version: str | None, t: float) -> bool:
    """令牌报来的客户端版本要不要记（账号详情的“最近报告的版本”）：同一版本每 TOUCH_S 记一次，换了版本隔 CLIENT_TOUCH_S 就记；
    读请求不必每次写账号库（#19：同一令牌被没更新的 labmon wait 与新装的命令行交替用时，不每个请求都写）。"""
    seen = r.get("client_seen") or 0
    return bool(version) and t >= seen and t - seen >= (TOUCH_S if version == r.get("client_commit") else CLIENT_TOUCH_S)


def check(headers, need, admin: bool = False, t: float | None = None) -> Ident:
    """看板的唯一鉴权入口（serve.Handler._allow 按路由表调）：need 是要的作用域（字符串，或几个里有一个就行的元组；None 只要登录），
    admin 只给管理员。不过时抛 Denied（401 没登录或凭据失效、403 没权限）。入口的限制由路由表和 can_ops 管。"""
    who = ident(headers, t)
    if admin and who.role != "admin":
        raise Denied(403, "只有管理员能做")
    needs = (need,) if isinstance(need, str) else need or ()
    if needs and not who.scopes & set(needs):
        names = "或".join(f"「{SCOPES.get(n, '账号')}」" for n in needs)
        raise Denied(403, f"这个令牌没有{names}权限" if who.via == "token" else
                     "要在浏览器里登录后做" if needs == (ACCOUNT,) else f"这个账号没有{names}权限")
    return who


def can_ops(who: Ident, entry: str) -> bool:
    """平台操作（续租、关机、换人、开机、借卡、保活守护、探测……）：管理员、admin 作用域；公网另需账号许可。"""
    return who.role == "admin" and "admin" in who.scopes and (entry == "lan" or
        entry == "public" and _read()["users"].get(who.name, {}).get("public_ops") is True)


def _sess_view(k: str, r: dict) -> dict:
    return {"id": k[:12], **{f: r.get(f) for f in ("t", "seen", "until", "entry", "ua")}, "entry_name": ENTRIES.get(r.get("entry"), r.get("entry"))}


def _tok_view(k: str, r: dict) -> dict:
    return {"id": k[:12], **{f: r.get(f) for f in ("name", "scopes", "t", "seen", "until", "client_commit", "client_seen")}}


def scope_info() -> dict:
    """页面上的作用域：{键: [名字, 能做什么]}（「我的账号」建令牌的选项、令牌的小签）。"""
    return {s: [SCOPES[s], SCOPE_HELP[s]] for s in SCOPES}


def is_lab_ssh_host(h: dict | None, *, pool_map: dict | None = None) -> bool:
    """主机是否为活跃实验室 SSH 主机（配置态与 overview._host_entry() 快照态严格等价的唯一判定，#861）：
    仅放行未归还、非借用、SSH 通道且归属 public 或自动接入组员机（source == 'member'）的主机；
    排除个人电脑/个人独立机（personal / owner_shared）、借用机、出站 Agent 机与临时机。
    配置态另有 ssh 键时，同步核验远端非回环 SSH 地址（share_host）。"""
    if not h or h.get("returned") or h.get("borrow"):
        return False
    if "ssh" in h and not share_host(h):
        return False
    hcaps = CP.caps_of_entry(h) if isinstance(h.get("caps"), dict) else CP.host_caps(h, pool_map=pool_map)
    return hcaps.link == "ssh" and (hcaps.tenancy == "public" or hcaps.source == "member")


def accessible_ssh_hosts(who: Ident, *, hosts: list[dict] | None = None, pool_map: dict | None = None) -> list[dict]:
    """返回当前登录用户 who 有权使用的活跃实验室 SSH 主机轻量列表（唯一实现，#861）：
    - 仅放行通过 is_lab_ssh_host 门禁且具有有效非回环远端 SSH 地址的活跃主机；
    - 管理员可见全部活跃公共实验室 SSH 主机及本人持有的组员自动接入主机（不含他人组员机）；
    - 普通用户仅可见所属共有算力池主机、已显式分配给本人的公共主机（host_users）及本人持有的组员自动接入主机；
    - 不泄露无权池名、他人 member_owner 或任何私钥路径/凭据。"""
    from . import pool as PO
    hs = user_hosts() if hosts is None else hosts
    pm = pools() if pool_map is None else pool_map
    who_low = who.name.lower()
    is_admin = who.role == "admin"
    u_pools = PO.user_pools(who, pm)
    u_pool_ids = set(u_pools)
    pool_host_ids = {
        str(hid)
        for pcfg in u_pools.values()
        for hid in (pcfg.get("hosts") or [])
        if str(hid)
    }
    out = []
    for h in hs:
        hid = str(h.get("id") or "")
        ssh_str = str(h.get("ssh") or "").strip()
        if not hid or not ssh_str or not is_lab_ssh_host(h, pool_map=pm):
            continue
        hcaps = CP.host_caps(h, pool_map=pm)
        if hcaps.source == "member":
            if member_owner(h) != who_low:
                continue
            tier, tag, visible_pool = 1, "可用主机", None
        else:
            in_pool = hid in pool_host_ids or bool(hcaps.pool and hcaps.pool in u_pool_ids)
            assigned = who_low in host_users(h)
            if not is_admin and not in_pool and not assigned:
                continue
            visible_pool = hcaps.pool if (is_admin or (hcaps.pool and hcaps.pool in u_pool_ids)) else None
            if in_pool:
                tier, tag = 0, "所属算力池"
            elif assigned:
                tier, tag = 1, "可用主机"
            elif hcaps.home[0] == "shared":
                tier, tag = 2, "实验室主机"
            else:
                tier, tag = 3, "SSH 主机"
        try:
            port = int(h.get("port") or 22)
        except (TypeError, ValueError):
            port = 22
        if not (1 <= port <= 65535):
            port = 22
        out.append({
            "id": hid,
            "label": str(h.get("label") or hid),
            "ssh": ssh_str,
            "port": port,
            "pool": visible_pool,
            "tier": tier,
            "tag": tag,
        })
    out.sort(key=lambda x: (x["tier"], x["id"]))
    return out


def me(who: Ident, entry: str) -> dict:
    """GET /api/me 与页面上的 ME（看板服务发页面时填进去）：谁、角色、实际作用域、从哪个入口来、能不能做平台操作（ops）与项目的写操作（write）；
    浏览器会话另给自己的会话与令牌（「我的账号」页），并按管理员开关 ssh_setup 下发权限过滤后的活跃实验室 SSH 入口 ssh_hosts（#861、#865）。"""
    d = _read()
    u = d["users"].get(who.name) or {}
    ssh_setup = u.get("ssh_setup") is True
    out = {"name": who.name, "role": who.role, "role_name": ROLES[who.role], "scopes": sorted(who.scopes - {ACCOUNT}), "via": who.via,
           "entry": entry, "entry_name": ENTRIES.get(entry, entry), "admin": who.role == "admin",
           "ops": can_ops(who, entry), "write": "project" in who.scopes, "account": ACCOUNT in who.scopes,
           "avatar_v": u.get("avatar_v"), "ssh_setup": ssh_setup}
    if who.role != "admin":                           # 普通用户：自己的项目与能用的主机（#167；页面上按项目判能不能改，canWrite(pid)）
        acc = access(who)
        out["own"], out["hosts"] = sorted(acc.projects), sorted(acc.allowed)
    from .pool import member, user_pools             # pool 在顶层 import 本模块
    from . import queuectl as QCTL
    pm: dict[str, dict] = {}
    try:
        pm = pools()
        u_pools = user_pools(who, pm)
        my_pools = [p["host_id"] for p in u_pools.values() if p.get("hosts")]
        out["pools"] = my_pools
        out["pool_info"] = [
            {
                "host_id": p["host_id"],
                "label": p.get("label") or p["id"],
                "user_root": QCTL.user_root_prefix_for(who, pool_cfg=p)[0],
            }
            for p in u_pools.values()
        ]
        out["pool_member"] = member(who, pool_map=pm) if who.role == "admin" else bool(my_pools)
    except ConfigError:
        out["pools"] = []
        out["pool_info"] = []
        out["pool_member"] = who.role == "admin"
    if ssh_setup:
        try:
            out["ssh_hosts"] = accessible_ssh_hosts(who, pool_map=pm)
        except ConfigError:
            out["ssh_hosts"] = []
    else:
        out["ssh_hosts"] = []
    if out["account"]:
        out["sessions"] = sorted(({**_sess_view(k, r), "this": k == who.key} for k, r in d["sessions"].items() if r.get("user") == who.name),
                                 key=lambda x: -(x["seen"] or 0))
        out["tokens"] = sorted((_tok_view(k, r) for k, r in d["tokens"].items() if r.get("user") == who.name), key=lambda x: -(x["t"] or 0))
        out["token_scopes"] = [s for s in SCOPES if s in ROLE_SCOPES[who.role]]
        out["scope_info"] = scope_info()
    return out


# ---------- 令牌 ----------
def token_add(user: str, name: str, scopes: list, t: float | None = None) -> tuple[str, dict]:
    """给 user 建一个令牌：返回 (原文, 摘要)。原文只在这里出现一次（页面上显示一次，命令行写进文件），文件里只存哈希。
    作用域只能是这个角色能做的（普通用户可建 read、project）；含 admin 的 1 小时过期。"""
    t = time.time() if t is None else t
    scopes = {str(s) for s in scopes or []}
    sc = [s for s in SCOPES if s in scopes]
    if not sc or len(sc) != len(scopes):
        raise Denied(400, "作用域要从 " + "、".join(SCOPES) + " 里选")
    name = (name or "").strip()[:40] or "令牌"
    raw = "lm_" + secrets.token_urlsafe(32)
    with _edit() as d:
        k = _key(d["users"], user)
        if not k:
            raise Denied(404, f"没有账号 {user}")
        role = d["users"][k].get("role")
        bad = [s for s in sc if s not in ROLE_SCOPES.get(role, ())]
        if bad:
            raise Denied(403, f"{ROLES.get(role, role)}不能建「{'、'.join(bad)}」令牌")
        _prune(d, t)
        rec = {"user": k, "name": name, "scopes": sc, "t": round(t), "seen": None, "until": round(t + ADMIN_TOKEN_S) if "admin" in sc else None}
        d["tokens"][_h(raw)] = rec
    _log(f"账号 {k} 建了令牌「{name}」（{'、'.join(sc)}）")
    return raw, _tok_view(_h(raw), rec)


def revoke(user: str, by: str, ids: list | None = None, kinds: tuple = ("sessions", "tokens"), t: float | None = None) -> str:
    """吊销 user 的会话与令牌：ids 给了只吊销这几个（会话、令牌的 id，页面上列的前 12 位），否则 kinds 里的全部。下一次请求就失效。"""
    t = time.time() if t is None else t
    n = {"sessions": 0, "tokens": 0}
    with _edit() as d:
        k = _key(d["users"], user)
        if not k:
            raise Denied(404, f"没有账号 {user}")
        for kind in kinds:
            keep = {}
            for h, r in d[kind].items():
                if r.get("user") == k and (h[:12] in ids if ids else True):
                    n[kind] += 1
                else:
                    keep[h] = r
            d[kind] = keep
        if ids and not sum(n.values()):
            raise Denied(404, "没有这个会话或令牌（可能已吊销或过期）")
        _prune(d, t)
    what = "、".join(f"{v} 个{'会话' if kind == 'sessions' else '令牌'}" for kind, v in n.items() if v) or "（本来就没有）"
    _log(f"{by} 吊销了账号 {k} 的 {what}")
    return f"吊销了 {k} 的 {what}"


# ---------- 管理员：加人、改角色、重置口令、删人、列表 ----------
def add(name: str, role: str, by: str, t: float | None = None, *, person: str, ssh_setup: bool = False) -> str:
    """给已登记的组内人员开通账号，返回一次性设置码。ssh_setup=False 表示本机 SSH 已配好（默认），True 表示尚未配好、需管理员私下发固定私钥协助配通。"""
    if not isinstance(person, str) or not person:
        raise Denied(400, "请先登记组内人员，再开通账号")
    if not isinstance(ssh_setup, bool):
        raise Denied(400, "请选择是否需要配本机 SSH")
    t = time.time() if t is None else t
    name = (name or "").strip()
    if not NAME_RE.fullmatch(name):
        raise Denied(400, NAME_RULE)
    if role not in ROLES:
        raise Denied(400, "角色只有 " + "、".join(ROLES))
    with _edit() as d:
        if any(k.lower() == name.lower() for k in d["users"]):
            raise Denied(409, f"已经有账号 {name}")
        if role != "admin" and not _admins(d):
            raise Denied(409, "还没有管理员：第一个账号必须加 --admin")
        try:
            _check_bind(d["users"], name, person)
        except ConfigError as e:
            raise Denied(409, str(e)) from e
        code, st = _new_code(t)
        d["users"][name] = {"role": role, "pw": None, "setup": st, "t": round(t), "by": by, "fleet_person": person, "ssh_setup": ssh_setup}
    _wake_member_hosts(name)
    _log(f"{by} 加了账号 {name}（{ROLES[role]}），关联组内人员 {person}，配本机 SSH：{'要（需配固定私钥）' if ssh_setup else '不要（已配好）'}，设置码 24 小时内有效")
    return code


def bind_person(name: str, person: str, by: str) -> str:
    """给还没关联组内人员的账号补绑定（本机命令行 labmon user bind；绑着的人认不出、与别的账号冲突的也算没关联），与新建账号共用写入锁。"""
    with _edit() as d:
        k = _key(d["users"], name)
        if not k:
            raise Denied(404, f"没有账号 {name}")
        if d["users"][k].get("fleet_person") == person:
            return f"{k} 已关联组内人员 {person}"
        _check_bind(d["users"], k, person, existing=True)
        d["users"][k]["fleet_person"] = person
    _wake_member_hosts(k)
    msg = f"{k} 已关联组内人员 {person}"
    _log(f"{by} 把账号 {k} 关联到组内人员 {person}")
    return msg


@contextmanager
def removing_person(person: str):
    """从组内名册删人时（fleetboot.set_person）：这人已开通账号就拒绝。与账号开通串行，防止删了名册留下孤立账号。"""
    with _edit(write=False) as d:
        if _bound_to(d["users"], person):
            raise Denied(409, f"{person} 已开通账号，请先在「账号与权限」处理账号")
        yield


# ---------- 账号对应的组内人员（#19：只认账号库的显式绑定） ----------
def _bound_to(users: dict, person: str, skip: str | None = None) -> list[str]:
    """账号库里绑着这个人员名（不分大小写）的账号（skip 除外）。"""
    return [n for n, u in users.items() if n != skip and isinstance(u.get("fleet_person"), str) and u["fleet_person"].casefold() == person.casefold()]


def people_of(users: dict | None = None) -> dict[str, tuple[str | None, str | None]]:
    """各账号对应的组内人员：{账号: (人员名, 认不出时的说明)}。只看账号库里的 fleet_person（#70 起开通时必填，#19 把以前的账号迁了过来）：
    是合法的人员名就是这人；null（明确暂不关联）或没有这个键是 (None, None)；两个账号绑到同一个人时两边都不算、都报错。
    users：账号库里的 users（缺省现读）。"""
    from .platform import NAME_RE
    users = _read()["users"] if users is None else users
    out = {}
    for name, u in users.items():
        p = u.get("fleet_person")
        if p is None:
            out[name] = (None, None)
        elif not isinstance(p, str) or not NAME_RE.fullmatch(p):
            out[name] = (None, f"账号 {name} 关联的人员名不能作平台作业名：在看板主机上 labmon user bind {name} <人员名> 重新关联")
        elif len(both := [name, *_bound_to(users, p, skip=name)]) > 1:
            out[name] = (None, f"人员 {p} 对应多个账号（{'、'.join(sorted(both))}）：在看板主机上用 labmon user bind 把其中一个改关联别人")
        else:
            out[name] = (p, None)
    return out


def person_of(name: str | None) -> tuple[str | None, str | None]:
    """这个账号在组内人员表里是谁：(人员名, 认不出时的说明)；没有这个账号、没关联的是 (None, None)（people_of）。
    平台操作认“我”、借用记借用人、算力池成员、页面上的 ME 都经它。"""
    users = _read()["users"]
    k = _key(users, name) if name else None
    return people_of(users)[k] if k else (None, None)


def person_notify_accounts(person: str | None) -> list[str]:
    """组内人员名 → 需定向推送的非管理员账号列表（唯一实现，fleet / fleetops / disk 共用，#486/#489）：
    - 经 people_of() 不分大小写匹配人员名；
    - 排除管理员账号（role == admin），避免「持有人/当事人即管理员」收到两份推送；
    - 按账号名小写去重返回原账号名。"""
    if not person or not isinstance(person, str) or not person.strip():
        return []
    want = person.strip().casefold()
    users = _read()["users"]
    adm = {k.lower() for k, u in users.items() if u.get("role") == "admin"}
    seen, out = set(), []
    for acct, (p, _) in people_of(users).items():
        if not p or p.casefold() != want:
            continue
        low = acct.strip().lower()
        if not low or low in adm or low in seen:
            continue
        seen.add(low)
        out.append(acct)
    return out


def _wake_member_hosts(acct: str) -> None:
    """新开通账号或补绑定持有人后（#224），清除其名下自动接入组员服务器的 relaunch 冷却与已下发缓存，
    避免此前删账号留下的冷却或缓存拖延自动恢复拉起（auto:account_removed 由 overview.relaunch 自动放行）。"""
    try:
        from . import overview as O
        for h in user_hosts():
            if CP.host_caps(h).source == "member" and acct.lower() in host_users(h):
                hid = str(h["id"])
                O.clear_relaunch(hid)
                O.clear_sent(hid)
    except ConfigError:
        pass


def free_people(users: dict | None = None) -> list[str]:
    """开通账号时可选的人：组内名册里还没有账号绑着的（「账号与权限」的选项；真开通时 _check_bind 再核一次）。"""
    from . import fleet as F
    users = _read()["users"] if users is None else users
    return sorted((n for n in F.registered_people() if not _bound_to(users, n)), key=str.casefold)


def _check_bind(users: dict, account: str, person: str, existing: bool = False) -> None:
    """把 account 绑到 person 之前核：人员在组内名册里、没有别的账号绑着这人；existing（补绑）时这个账号还没关联上别人。不过抛 ConfigError。"""
    from . import fleet as F
    from .platform import NAME_RE
    if not isinstance(person, str) or not NAME_RE.fullmatch(person) or person not in F.registered_people():
        raise ConfigError(f"人员 {person} 已不在组内名单，请刷新后重试")
    if existing and (cur := people_of(users).get(account, (None, None))[0]):
        raise ConfigError(f"{account} 已关联组内人员 {cur}")
    if other := _bound_to(users, person, skip=account):
        raise ConfigError(f"人员 {person} 已开通账号 {other[0]}，每名人员最多开通一个账号")


def migrate_people() -> list[str]:
    """可删（#19 迁移）：部署后主与备用的看板服务各启动过一次就删，连同下面的 _legacy_people 与 serve.serve 里调它的那几行。
    #70 之前开的账号没有 fleet_person 键，以前按主机清单 [fleet.account_people]、与组内人员或快照 fleet.holders 里的名字同名认人。
    这里按那套规则认一次：认得出的写进账号库，只能落到账号名本身或当时就认不出的写 null（明确暂不关联，之后可 labmon user bind 补）。
    已有这个键的账号不动，所以第二次起什么都不做。主机清单读不了时抛 ConfigError（不迁，下次启动再迁）。返回记下的话（也记进记录页）。"""
    from . import fleet as F
    users = _read()["users"]
    if all("fleet_person" in u for u in users.values()):
        return []
    cfg = F.conf() or {}
    got = _legacy_people(cfg, users)
    notes = []
    with _edit() as d:
        for n, u in d["users"].items():
            if "fleet_person" in u:
                continue
            person, why = got.get(n, (None, "迁移时还没有这个账号"))
            u["fleet_person"] = person
            notes.append(f"账号 {n} 迁移（#19）：关联组内人员 {person}" if person else
                         f"账号 {n} 迁移（#19）：没有关联组内人员（{why}），要关联在看板主机上 labmon user bind {n} <人员名>")
    if notes and cfg.get("account_people"):
        notes.append("主机清单里的 [fleet.account_people] 已迁进账号库，看板不再读它，可以手删（#19）")
    for m in notes:
        _log(m)
    return notes


def _legacy_people(cfg: dict, users: dict) -> dict[str, tuple[str | None, str | None]]:
    """可删（#19 迁移，同 migrate_people）：#19 之前 fleet.account_people 的规则，只给迁移用。依次看账号库的 fleet_person、
    主机清单 [fleet.account_people]、与组内人员（fleet.known_people）同名、与快照 fleet.holders 里的名字同名（都不分大小写）；
    两个账号对上同一人时都不算。与以前不同的只有一处：只能落到账号名本身的（以前就当这是人员名）这里算认不出。"""
    from . import fleet as F
    from .platform import NAME_RE
    names = F.known_people(cfg)
    by_name, historic = {}, {}
    for name in sorted(n for n in names if n):
        by_name.setdefault(name.casefold(), []).append(name)
    for row in (snapshot().get("fleet") or {}).get("holders", []):
        if isinstance(row.get("holder"), str):
            historic.setdefault(row["holder"].casefold(), []).append(row["holder"])
    mapping = cfg.get("account_people", {})
    if not isinstance(mapping, dict):
        return {a: (None, "主机清单的 [fleet.account_people] 不是账号到人员名的表") for a in users}
    explicit = {}
    for key, name in mapping.items():
        explicit.setdefault(key.casefold(), []).append(name)
    for key, u in users.items():
        if "fleet_person" in u:
            explicit[key.casefold()] = [u["fleet_person"]]
    owners = {}
    for key, values in explicit.items():
        for name in values:
            if isinstance(name, str) and NAME_RE.fullmatch(name):
                owners.setdefault(name.casefold(), set()).add(key)
    out, guess = {}, set()
    for account in users:
        key = account.casefold()
        choices = explicit.get(key, [])
        if len(choices) > 1:
            out[account] = (None, "[fleet.account_people] 里有多条对应")
            continue
        name = choices[0] if choices else account
        if not isinstance(name, str) or not NAME_RE.fullmatch(name):
            out[account] = (None, "对应的人员名不能作平台作业名")
            continue
        same = by_name.get(name.casefold()) or historic.get(name.casefold(), [])
        if choices and name in names:
            person = name
        elif len(same) > 1:
            out[account] = (None, "对应多个人员名")
            continue
        else:
            person = same[0] if same else name
            if not same and not choices:
                guess.add(account)
        owners.setdefault(person.casefold(), set()).add(key)
        out[account] = (person, None)
    for account, (person, _) in out.items():
        if person and len(owners[person.casefold()]) > 1:
            out[account] = (None, f"人员 {person} 对应多个账号")
        elif account in guess:
            out[account] = (None, "主机清单里没写对应，组内人员里也没有同名的")
    return out


def set_public_ops(name: str, enabled: bool, by: str) -> str:
    """按账号设置公网平台操作；角色和作用域仍在每次请求时核对。"""
    if not isinstance(enabled, bool):
        raise Denied(400, "请选择开启或关闭")
    with _edit() as d:
        k = _key(d["users"], name)
        if not k:
            raise Denied(404, "账号不存在")
        if d["users"][k].get("role") != "admin":
            raise Denied(400, "只有管理员账号可以开启公网平台操作")
        d["users"][k]["public_ops"] = enabled
    msg = f"{by} {'开启' if enabled else '关闭'}了 {k} 的公网平台操作"
    _log(msg)
    return msg


def set_ssh_setup(name: str, enabled: bool, by: str) -> str:
    """按账号设置「配本机 SSH」管理员二选一开关（#865）：False 表示本机 SSH 已配好（省略配 SSH 步骤），True 表示需私下发固定私钥协助配通。"""
    if not isinstance(enabled, bool):
        raise Denied(400, "请选择要或不要")
    with _edit() as d:
        k = _key(d["users"], name)
        if not k:
            raise Denied(404, "账号不存在")
        d["users"][k]["ssh_setup"] = enabled
    msg = f"{by} 把 {k} 的配本机 SSH 设为「{'要（需配固定私钥）' if enabled else '不要（已配好）'}」"
    _log(msg)
    return msg


def set_role(name: str, role: str, by: str) -> str:
    """改角色（设为或撤销管理员）：最后一个管理员撤不掉。撤掉后它的会话与令牌下一次请求就只剩普通用户的权限。"""
    if role not in ROLES:
        raise Denied(400, "角色只有 " + "、".join(ROLES))
    with _edit() as d:
        k = _key(d["users"], name)
        if not k:
            raise Denied(404, f"没有账号 {name}")
        u = d["users"][k]
        if u.get("role") == role:
            return f"{k} 本来就是{ROLES[role]}"
        if u.get("role") == "admin" and _admins(d) == [k]:
            raise Denied(409, f"{k} 是最后一个管理员，撤不掉：先把别人设为管理员")
        u["role"] = role
        if role != "admin":
            u.pop("public_ops", None)
    _log(f"{by} 把账号 {k} {'设为管理员' if role == 'admin' else '改成普通用户'}")
    return f"{k} 现在是{ROLES[role]}"


def reset(name: str, by: str, self_ok: bool = False, keep_tokens: bool = False, t: float | None = None) -> str:
    """重置口令：原口令立即失效、这人已登录的浏览器都要重新登录，令牌一并吊销（口令泄露时一次收回，#18）；返回新的设置码（24 小时）。
    页面上管理员不能重置自己（self_ok=False：改自己的口令在「我的账号」）；本机命令行能（忘了口令时的找回办法），那时可 keep_tokens 留着令牌。"""
    t = time.time() if t is None else t
    with _edit() as d:
        k = _key(d["users"], name)
        if not k:
            raise Denied(404, f"没有账号 {name}")
        if k == by and not self_ok:
            raise Denied(409, "改自己的口令在「我的账号」里")
        code, st = _new_code(t)
        d["users"][k].update(pw=None, setup=st, fails=0, lock=0)
        d["sessions"] = {s: r for s, r in d["sessions"].items() if r.get("user") != k}
        n = 0 if keep_tokens else sum(r.get("user") == k for r in d["tokens"].values())
        if not keep_tokens:
            d["tokens"] = {h: r for h, r in d["tokens"].items() if r.get("user") != k}
    _log(f"{by} 重置了账号 {k} 的口令，设置码 24 小时内有效；" + ("令牌留着" if keep_tokens else f"吊销了 {n} 个令牌"))
    return code


def remove(name: str, by: str, *, stop_fn=None) -> str:
    """删掉一个账号（这人不再用看板）：删人时唯一的清理入口（#19）。连同它的会话与令牌（下一次请求就失效）、人员绑定（随账号一起删）、
    能用的主机（主机清单的 users）、共有池显式成员（[pools.*].members，#212）、项目归属（meta.json 的 owner）与推送配置。
    若该账号名下存在自动接入的组员服务器（member_auto，#224）且当前 worker 在线，锁外尽力停掉其 worker 后撤出受管列表。
    暂停是谁下的（[sched.pause_by]、worker 指令的 by）不动：同名新账号要管理员再把项目交给它才用得上。删不了自己，也删不了最后一个管理员。"""
    from .config import HOSTS_LOCK, host_defaults
    auto_hosts: list[dict] = []
    with HOSTS_LOCK, PJ._reg_locked(), _edit() as d:
        k = _key(d["users"], name)
        if not k:
            raise Denied(404, f"没有账号 {name}")
        if k == by:
            raise Denied(409, "不能删自己的账号")
        if d["users"][k].get("role") == "admin" and _admins(d) == [k]:
            raise Denied(409, f"{k} 是最后一个管理员，删不掉：先把别人设为管理员")
        try:
            auto_hosts = [host_defaults(h) for h in user_hosts() if CP.host_caps(h).source == "member" and k.lower() in host_users(h)]
        except ConfigError:
            auto_hosts = []
        from . import ephemeral as EP
        from .service import set_user_push
        set_host_users(k, [], by, removing=True)
        remove_pool_member(k, by)
        for pid in PJ.registered():
            PJ._set_owner(pid, None, by, previous=k)
        set_user_push(k, None)
        EP.remove_user_colab(k)
        _remove_avatar_files(k)
        del d["users"][k]
        for kind in ("sessions", "tokens"):
            d[kind] = {h: r for h, r in d[kind].items() if r.get("user") != k}
    from . import exthost as EH
    EH.cleanup_user_private_hosts(k, by)
    if auto_hosts:
        from . import lease as LS
        from . import overview as O
        from . import workerctl as W
        snap_up = {str(e.get("id")) for e in (snapshot() or {}).get("hosts") or [] if e.get("worker_up")}
        for h in auto_hosts:
            hid = str(h["id"])
            O.clear_sent(hid)
            if stop_fn is not None:
                try:
                    stop_fn(h)
                except Exception:  # noqa: BLE001 — 停 worker 失败不阻塞删账号
                    pass
            elif hid in snap_up and LS.primary():
                from . import link as LK
                if LK.ensure_lan(h)["ok"]:
                    try:
                        W.stop_managed_worker(h, "account_removed", timeout=10)
                    except Exception:  # noqa: BLE001 — 停 worker 失败不阻塞删账号
                        pass
    _log(f"{by} 删了账号 {k}（连同它的会话与令牌）")
    return f"删了账号 {k}，它的会话与令牌都已失效"


def listing(t: float | None = None, *, directory=False) -> dict:
    """人员详情的「账号与权限」（管理员）：各账号的角色、口令设了没有、设置码到何时、锁到何时、最后用，会话与令牌（只有 id 与摘要）。"""
    t = time.time() if t is None else t
    d = _read()
    from . import pool as PO
    from . import queuectl as QC
    out, host_error = [], None
    try:
        hs = user_hosts()
    except ConfigError as e:
        if not directory:
            raise
        hs, host_error = [], str(e)
    try:
        pm = pools()
    except ConfigError:
        pm = {}
    hs_by_id = {str(h["id"]): h for h in hs if h.get("id")}
    owners = {pid: owner_of(pid, d["users"]) for pid in PJ.registered()}
    arch_by_owner: dict[str, list[dict]] = {}
    for pid, e in PJ.archived().items():
        own = owner_of(pid, d["users"])
        if pid and own and isinstance(e, dict):
            arch_by_owner.setdefault(own, []).append({
                "id": pid, "title": str(e.get("title") or pid),
                "revision": str(e.get("revision") or e.get("t") or ""),
            })
    for k, u in sorted(d["users"].items(), key=lambda x: (x[1].get("role") != "admin", x[0].lower())):
        ss = [_sess_view(h, r) for h, r in d["sessions"].items() if r.get("user") == k and not (r.get("until") and r["until"] < t)]
        ts = [_tok_view(h, r) for h, r in d["tokens"].items() if r.get("user") == k and not (r.get("until") and r["until"] < t)]
        setup_until = (u.get("setup") or {}).get("until")
        u_ident = Ident(name=k, role=u.get("role") or "user", scopes=frozenset(), via="", key="")
        u_hosts = [str(h["id"]) for h in hs if not is_personal_host(h) and k.lower() in host_users(h)] if u.get("role") != "admin" else None
        u_pools_map = PO.user_pools(u_ident, pm)
        root_prefixes: list[dict] = []
        if u.get("role") != "admin":
            seen_rp: set[tuple[str, str]] = set()
            for pid, pcfg in u_pools_map.items():
                pref, _, req_child = QC.user_root_prefix_for(u_ident, pool_cfg=pcfg)
                if pref:
                    rp_key = (str(pcfg.get("host_id") or pid), pref)
                    if rp_key not in seen_rp:
                        seen_rp.add(rp_key)
                        root_prefixes.append({
                            "target": str(pcfg.get("host_id") or pid),
                            "label": str(pcfg.get("label") or pid),
                            "prefix": pref,
                            "require_child": bool(req_child),
                        })
            for hid in u_hosts or []:
                hc = hs_by_id.get(hid)
                if not hc:
                    continue
                pref, _, req_child = QC.user_root_prefix_for(u_ident, host_cfg=hc, hid=hid)
                if pref:
                    rp_key = (hid, pref)
                    if rp_key not in seen_rp:
                        seen_rp.add(rp_key)
                        root_prefixes.append({
                            "target": hid,
                            "label": str(hc.get("label") or hid),
                            "prefix": pref,
                            "require_child": bool(req_child),
                        })
        out.append({"name": k, "role": u.get("role"), "public_ops": u.get("public_ops") is True,
                    "ssh_setup": u.get("ssh_setup") is True,
                    "has_lab_ssh": bool(accessible_ssh_hosts(u_ident, hosts=hs, pool_map=pm)),
                    "t": u.get("t"), "by": u.get("by"), "pw": bool(u.get("pw")),
                    "avatar_v": u.get("avatar_v"),
                    "setup": setup_until, "lock": u["lock"] if (u.get("lock") or 0) > t else None,
                    "seen": max([x["seen"] or 0 for x in ss + ts] or [0]) or None,
                    "sessions": sorted(ss, key=lambda x: -(x["seen"] or 0)), "tokens": sorted(ts, key=lambda x: -(x["t"] or 0)),
                    # 能用的主机（主机清单 [[hosts]] 里列着这人的，#167/#479/#481；排除所有个人主机与自动接入组员服务器，避免暴露私有机或分配保存时误改他人共享）
                    "hosts": u_hosts,
                    "member_hosts": [str(h["id"]) for h in hs if CP.host_caps(h).source == "member" and k.lower() in host_users(h)],
                    "pools": list(u_pools_map),
                    "root_prefixes": root_prefixes,
                    "projects": sorted(p for p, o in owners.items() if o == k),
                    "archived": sorted(arch_by_owner.get(k, []), key=lambda x: x["id"])})
    pick = [{"id": str(h["id"]), "label": h.get("label") or str(h["id"]), "returned": bool(h.get("returned"))}
            for h in hs if "id" in h and share_host(h) and not h.get("borrow") and not is_personal_host(h)]
    active_ids = {str(h["id"]) for h in hs if h.get("id") and not h.get("returned")}
    pool_summary = {
        pid: {
            "id": pid,
            "host_id": str(pcfg.get("host_id") or (pid if pid == "pool" else f"pool:{pid}")),
            "label": str(pcfg.get("label") or pid),
            "hosts": [str(hid) for hid in (pcfg.get("hosts") or []) if str(hid) in active_ids],
        }
        for pid, pcfg in pm.items()
    }
    result = {"users": out, "admins": len(_admins(d)), "roles": ROLES, "scope_info": scope_info(), "hosts": pick,
              "pools": pool_summary}
    if directory:
        from . import fleet as F
        roster = set(F.registered_people())
        links = people_of(d["users"])
        linked = {person for person, _ in links.values() if person}
        if host_error:
            result["hosts_error"] = host_error
        try:
            people = roster | (linked & F.known_people(F.conf() or {}))
            result["person_choices"] = free_people(d["users"])
        except ConfigError as e:
            result["people_error"] = str(e)
            people = roster | linked                 # 主机清单坏了：认不出谁占着服务器，账号绑着的人都列上
        result["people"] = sorted(people, key=str.casefold)
        for u in out:
            u["fleet_person"], u["fleet_person_error"] = links.get(u["name"], (None, None))
    return result


def any_user() -> bool:
    """有没有账号（登录页据此说怎么在本机建第一个管理员）。"""
    return bool(_read()["users"])


# ---------- 本机命令行（labmon user）：直接改文件，只认看板服务的账号本人 ----------
def local_ok() -> None:
    """命令行改账号前查：users.json（或它所在的状态根目录）属于跑命令的这个系统账号，否则拒绝。"""
    p = path()
    q = p if p.exists() else p.parent
    if q.exists() and q.stat().st_uid != os.getuid():
        raise Denied(403, f"{q} 不属于当前系统账号：只能以看板服务的账号本人改账号")


# ---------- 普通用户：按对象核（#167） ----------
def _is(a: str | None, b: str | None) -> bool:
    return bool(a) and bool(b) and a.lower() == b.lower()


def owner_of(pid: str, users: dict | None = None) -> str | None:
    """项目主人在账号库里的写法（#19：项目主人只在这里判）：meta.json 的 owner（projects.owner）按不分大小写对上的现有账号；
    没主人（命令行推的、迁移来的）、主人的账号已删的是 None，即归管理员。users：账号库里的 users（缺省现读；逐个项目判时传一份）。"""
    o = PJ.owner(pid) if PJ.ID_RE.fullmatch(pid or "") else None
    return _key(_read()["users"] if users is None else users, o) if o else None


def admin_projects(who: Ident, users: dict | None = None) -> set[str]:
    """管理员日常工作台可见的项目集合（唯一实现，#479）：
    仅包含本人名下项目（owner_of == who.name）与历史无主项目（owner_of is None），
    绝不包含其他用户（含其他管理员）名下的私人项目。"""
    u_map = _read()["users"] if users is None else users
    return {pid for pid in PJ.registered() if owner_of(pid, u_map) in (None, who.name)}


def owns(who: Ident, pid: str) -> bool:
    """能不能动这个项目：管理员都能；普通用户要是它的主人（owner_of）。"""
    return who.role == "admin" or owner_of(pid) == who.name


def may_host(who: Ident, hid: str) -> bool:
    """能不能用这台主机（worker add、status、fit、project init，只给某几台的暂停与优先，队列 API）：
    - 管理员可用公共/算力池/本人主机，但不可使用他人个人私有主机（is_other_private_host，#479）；
    - 普通用户要主机清单里这台的 users 列着他，或是该主机所属共有型算力池的成员；
    - 保留池入口 pool / pool:<id> 按 pool.member(who, pid) 判定；
    - 域入口 domain（#671 B4）不是一台主机：谁能往里登记、改清单按项目判（need_project、项目可用算力里有共享盘上的主机：pool.domain_home），这里放行。"""
    if hid == DOMAIN:
        return True
    if who.role == "admin":
        if is_entry(str(hid)):
            return True
        raw = next((h for h in user_hosts() if str(h.get("id")) == str(hid)), None)
        return not is_other_private_host(raw, who)
    from .pool import member, user_pool_hosts         # pool 在顶层 import 本模块
    if is_entry(str(hid)):
        try:
            p = resolve_pool(str(hid), who=who)
        except ConfigError:
            return False
        return bool(p) and member(who, p["id"])
    if any(str(h.get("id")) == str(hid) and who.name.lower() in host_users(h) for h in user_hosts()):
        return True
    from . import ephemeral as EP
    eph = EP.active_agent_host(str(hid))
    if eph is not None:
        return owns(who, str(eph.get("project") or ""))
    try:
        return str(hid) in user_pool_hosts(who)
    except ConfigError:
        return False


def need_holder(who: Ident, sid: str, cfg: dict | None = None) -> dict:
    """核对 who 是不是服务器 sid（组内服务器或非借用的在用自用主机）的持有人本人（#211、#212）；不是抛 Denied(403)。"""
    from . import fleet as F
    cfg = F.conf() if cfg is None else cfg
    if not cfg:
        raise Denied(403, f"{sid} 不是你的服务器")
    person, _ = person_of(who.name)
    s = next((x for x in cfg.get("servers", []) if x["id"] == sid), None)
    if s is None:
        h = next((x for x in active_hosts() if not x.get("borrow") and x.get("platform_job") and str(x.get("id")) == sid), None)
        if h is not None:
            s = {**h, "holder": F.host_holder(h, cfg), "mine": True}
    if s is None or not s.get("holder") or s["holder"] != person:
        raise Denied(403, f"{sid} 不是你的服务器")
    return s


@dataclass
class Access:
    """普通用户能看、能动的：projects 他是主人的项目（含已归档的），allowed 主机清单里列着他的主机，hosts 是页面上给他看的主机（allowed 加上他的项目有车道的）。"""
    projects: set
    allowed: set
    hosts: set


def access(who: Ident, snap: dict | None = None) -> Access:
    """普通用户的 Access（管理员不用它：调用方先看 role）。snap：全局快照（缺省现读），取他的项目有车道的主机；
    另并入其所属共有型算力池内的主机（供只读查看主机状态与队列）。"""
    from .pool import user_pool_hosts                 # pool 在顶层 import 本模块
    me, users = who.name.lower(), _read()["users"]
    projects = {pid for pid in PJ.registered() if owner_of(pid, users) == who.name}
    allowed = {str(h["id"]) for h in user_hosts() if "id" in h and me in host_users(h)}
    try:
        pool_hosts = user_pool_hosts(who)
    except ConfigError:
        pool_hosts = set()
    snap = snapshot() if snap is None else snap
    lanes = {str(ln.get("host")) for p in (snap or {}).get("projects") or [] if p.get("id") in projects for ln in p.get("lanes") or [] if ln.get("host")}
    ephs = {str(h["id"]) for h in (snap or {}).get("hosts") or [] if CP.caps_of_entry(h).source == "ephemeral" and h.get("project") in projects}
    return Access(projects, allowed, allowed | pool_hosts | lanes | ephs)


def need_project(who: Ident, pid: str, new_ok: bool = False) -> None:
    """要动项目 pid：不是主人抛 Denied(403)。new_ok：还没登记的也放（第一次推就登记，主人是推的人）。"""
    if who.role == "admin" or owns(who, pid) or (new_ok and not PJ.cfg_file(pid).is_file() if PJ.ID_RE.fullmatch(pid or "") else False):
        return
    raise Denied(403, f"项目 {pid} 不是你的：只有它的主人与管理员能动它（要接手找管理员在项目「管理」里换主人）")


def need_room(who: Ident, pid: str) -> None:
    """普通用户第一次推、要登记新项目 pid 时：名下（projects.owner 是他）已有 USER_PROJECTS 个（含已归档的：登记目录与看板缓存还占着）抛 Denied(409)。
    已登记的、管理员不核。调用方持 projects._reg_locked（put_config 的 check_owner），数与登记之间别人加不进来。"""
    if who.role == "admin" or PJ.cfg_file(pid).is_file():
        return
    users = _read()["users"]
    n = sum(owner_of(p, users) == who.name for p in PJ.registered())
    if n >= USER_PROJECTS:
        raise Denied(409, f"你名下已有 {n} 个项目（含已归档的，上限 {USER_PROJECTS} 个）：用不着的先归档，再找管理员永久删除，或请管理员登记")


def need_host(who: Ident, hid: str) -> None:
    if not may_host(who, hid):
        if who.role == "admin":
            raise Denied(403, f"主机 {hid} 是他人的个人私有主机，仅归机主本人独占使用")
        raise Denied(403, f"主机 {hid} 没开给你用：找管理员在「人员与账号」里给你开（主机清单这台的 users）")


USER_EXT_HOSTS = 3      # 普通用户名下私有外部主机的数量上限（#114，防刷爆采集线程）


def is_external_host(h: dict | None) -> bool:
    """是否属于可经外部主机接口管理的非 SCM / 非借用 / 非自动接入组员主机（唯一判定）。"""
    if not h or h.get("borrow") or h.get("platform_job") or h.get("platform") or h.get("platform_pool") or h.get("platform_holder"):
        return False
    c = CP.host_caps(h)
    return c.source not in ("member", "guest", "ephemeral") and c.platform_ops != "scm" and c.home[0] == "local"


def can_manage_host(who: Ident | None, h: dict | None) -> bool:
    """主机管理权唯一判定（管理权与使用权彻底解耦，#481）：
    - 临时 Agent 主机（source == 'ephemeral'）：项目主人或管理员可管理；
    - 个人主机（is_personal_host，含已共享的个人独立机与 member_auto）：严格仅机主本人（host_owner == who.name）可管理，
      即便管理员被机主显式列入 users 白名单也一律无管理权；
    - 非个人主机（公共固定独立机、集群机、借用机）：仅管理员可管理。"""
    if who is None:
        return True
    if h is not None and CP.host_caps(h).source == "ephemeral":
        return who.role == "admin" or owns(who, str(h.get("project") or ""))
    if is_personal_host(h):
        return _is(host_owner(h), who.name)
    return who.role == "admin"


def is_non_owner_personal(who: Ident | str | None, h: dict | None) -> bool:
    """who 是否为某台个人主机的非机主使用者（含被共享普通成员与被共享管理员，唯一判定，#481）。
    接受 Ident 或账号名字符串；who 为空或 h 非个人主机时返回 False。"""
    if who is None or h is None or not is_personal_host(h):
        return False
    if isinstance(who, str):
        name = who.strip()
        return bool(name) and not _is(host_owner(h), name)
    return not can_manage_host(who, h)


def can_host_project(who: Ident | None, h: dict | None, pid: str, *, own_projs: set[str] | None = None) -> bool:
    """who 在主机 h 上是否允许操作项目 pid（唯一判定，#481）：
    - 临时 Agent 主机（source == 'ephemeral'）：严格只允许操作该实例所属单个项目（含管理员亦禁止跨项目混跑）；
    - 非个人主机、who 为 None 或 who 为该机机主本人：返回 True；
    - who 为该个人主机的非机主使用者（含被共享管理员）：仅当 pid 归属 who 本人项目（管理员为 admin_projects，普通用户为 access.projects）返回 True。"""
    if h is not None and CP.host_caps(h).source == "ephemeral":
        ep_pid = str(h.get("project") or "")
        return bool(pid) and str(pid) == ep_pid and (who is None or who.role == "admin" or owns(who, ep_pid))
    if who is None or not is_non_owner_personal(who, h):
        return True
    allowed = own_projs if own_projs is not None else (admin_projects(who) if who.role == "admin" else access(who).projects)
    return bool(pid) and pid in allowed


def need_host_project(who: Ident | None, hid: str, pid: str, *, host_cfg: dict | None = None,
                      own_projs: set[str] | None = None,
                      msg: str = "在他人共享的个人主机上只能操作你自己名下的项目") -> None:
    """在他人共享的个人主机或单项目临时主机上，强制要求操作对象 pid 归属合法项目（复用 can_host_project，唯一实现，#481/#739）。
    非个人常驻主机或机主本人不额外限制。"""
    if who is None:
        return
    h = host_cfg if host_cfg is not None else next((x for x in user_hosts() if str(x.get("id")) == str(hid)), None)
    if h is None:
        from . import ephemeral as EP
        h = EP.active_agent_host(str(hid))
    if not can_host_project(who, h, pid, own_projs=own_projs):
        if h is not None and CP.host_caps(h).source == "ephemeral":
            raise Denied(403, f"临时主机 {hid} 仅归属项目 {h.get('project')}，禁止操作其他项目")
        raise Denied(403, msg)


def need_host_manage(who: Ident, hid: str) -> None:
    """要求 who 对主机 hid 拥有管理权（worker start/stop/limit、整机 drain/undrain、host return/restore 共用，#481/#739）：
    临时 Agent 主机放行项目主人与管理员；个人主机严格仅放行 owner 本人（含被共享管理员在内一律 403）；非个人主机仅放行管理员。"""
    raw = next((h for h in user_hosts() if str(h.get("id")) == str(hid)), None)
    if raw is None:
        from . import ephemeral as EP
        eph = EP.active_agent_host(str(hid))
        if eph is not None:
            if not can_manage_host(who, eph):
                raise Denied(403, f"临时主机 {hid} 不属于你的项目，无权管理")
            return
        if who.role != "admin":
            raise Denied(403, f"主机 {hid} 不属于你管理")
        return
    if not can_manage_host(who, raw):
        if is_personal_host(raw):
            raise Denied(403, f"主机 {hid} 是他人的个人主机，仅归机主本人独占管理")
        raise Denied(403, f"主机 {hid} 仅限管理员管理")


def need_external_host(who: Ident, hid: str) -> dict:
    """外部主机改、删、测、换钥的对象鉴权（唯一实现，#114/#479/#481）：
    普通用户仅可管理本人名下（host_owner == who.name）的外部主机（越权或不存在统一 403，不暴露他人主机名）；
    管理员仅可管理公共外部主机（owner 为空）或本人名下外部主机，他人个人独立主机（即便已共享给该管理员）一律 403，
    且不可经外部机接口改删 SCM 平台或借用主机。返回补全后的主机配置字典。"""
    from .config import host_defaults
    raw = next((h for h in user_hosts() if str(h.get("id")) == str(hid)), None)
    if who.role != "admin":
        if not raw or not is_external_host(raw) or not _is(host_owner(raw), who.name):
            raise Denied(403, "只能管理你自己名下的外部主机")
        return host_defaults(raw)
    if not raw:
        raise Denied(404, f"主机清单里没有主机 {hid}")
    if not can_manage_host(who, raw):
        raise Denied(403, f"主机 {hid} 是他人的个人主机，仅归机主本人独占管理")
    if not is_external_host(raw):
        raise Denied(409, f"{hid} 不是独立外部主机（属于集群或借用主机），不能经外部主机接口修改或删除")
    return host_defaults(raw)


def pause_ok(who: Ident, pid: str, host: str | None = None, snap: dict | None = None) -> bool:
    """能不能加、改或撤项目 pid 的暂停：管理员都能；普通用户只能动自己下的，已有别人下的（管理员、没记是谁的）还没到期的暂停时不能，
    免得重下一次把管理员的暂停改成自己的再撤（#16）。项目是不是他的另由 need_project 核。
    host 为空：项目级的（主机清单 [sched.pause]、[sched.pause_by]；调用方持 HOSTS_LOCK，判断与写入之间别人改不了）。
    host 给了：只在那台单独下的（--host，那台的 overrides.json，#27），按全局快照 snap（缺省现读）里那台 worker 状态的 overrides 认（projects.host_ovr）；
    快照可能晚一轮、读不到的当没有，所以普通用户写那台时另带 expect_by，worker 在锁里再核一次现状。归档挑撤哪些也只经它。"""
    if who.role == "admin":
        return True
    if host is None:
        return pid not in (sched().get("pause") or {}) or _is(pause_by().get(pid), who.name)
    return all(_is(by, who.name) for h, kind, by in PJ.host_ovr(pid, snapshot() if snap is None else snap) if h == host and kind == "pause")


def need_pause(who: Ident, pid: str, host: str | None = None, snap: dict | None = None) -> None:
    """pause_ok 不过就抛 Denied(403)：页面调度卡、命令行 pause / resume（带不带 --host）都经它。"""
    if not pause_ok(who, pid, host, snap):
        where = "" if host is None else f"在 {host} 上单独下"
        raise Denied(403, f"{pid} {where}的暂停不是你下的（管理员或之前的主人下的）：恢复、改到期都找管理员")


def _nrm(root: str) -> str:
    return posixpath.normpath(str(root or ""))


def reg_projects(snap: dict, root: str, jobs: str, host: str | None = None) -> set:
    """全局快照的 regs 里这条清单（ROOT、JOBS，按 same_list 认）登记在哪些项目名下；host 给了只看那一台（不然换个写法就绕过 need_list）。"""
    return {q.get("project") for x in snap.get("regs") or [] if host is None or x.get("host") == host
            for q in x.get("queues") or [] if same_list(q, root, jobs)}


def need_list(who: Ident, root: str, jobs: str, pid: str, snap: dict | None = None) -> None:
    """worker add、搬登记（普通用户）：同一条清单已登记在别的项目名下时拒绝（worker add 会把别处的登记搬过来、改成这个项目）。"""
    if who.role == "admin":
        return
    if not posixpath.isabs(root):
        raise Denied(400, "清单目录 ROOT 要用绝对路径")
    other = reg_projects(snapshot() if snap is None else snap, root, jobs) - {pid}
    if other:
        raise Denied(403, f"{_nrm(root)}/{_nrm(jobs)} 已登记在别的项目名下：换一条清单，或找管理员")


def need_reg(who: Ident, hid: str, root: str, jobs: str, pid: str | None = None, snap: dict | None = None) -> str | None:
    """worker rm、移除与搬走登记（普通用户）：看板上 hid 这台的这条登记要属于他的项目（pid 给了还要正是 pid）；看板还没看到的拒绝，下一轮采集后再试。"""
    if who.role == "admin":
        return
    ps = reg_projects(snapshot() if snap is None else snap, root, jobs, hid)
    if not ps:
        raise Denied(403, f"看板上 {hid} 还没有 {_nrm(root)}/{_nrm(jobs)} 这条登记（刚登记的等下一轮采集，约 1 分钟后再试）")
    if len(ps) != 1 or (pid and ps != {pid}) or not all(p and owns(who, p) for p in ps):
        raise Denied(403, f"{hid} 上的 {_nrm(root)}/{_nrm(jobs)} 登记归属不一致或不属于你的项目")
    return next(iter(ps))


# ---------- 视角投影与记录隔离（#160、#167、#442、#479） ----------
def _event_projects(e: dict) -> list[str]:
    """提取一条记录携带的全部非空项目归属（project、schedule_project、projects 及 override.guest 目标列表），供 _related 与 visible 共用。"""
    ps = [p for p in [e.get("project"), schedule_project(e), *(e.get("projects") or [])] if p]
    if e.get("kind") == "override" and e.get("okind") == "guest":
        gt = e.get("target")
        if isinstance(gt, str) and gt.strip():
            ps.extend(x.strip() for x in gt.split(",") if x.strip())
    return ps


def _related(e: dict, acc: Access) -> bool:
    """一条记录与普通用户有没有关系：
    - 共有池事件（kind=pool）严格按 project 归属本人项目过滤，绝不经池主机泄露他人迁移；
    - 凡带有非空项目归属的记录，必须至少命中一个 acc.projects 才放行，严禁仅凭 host in acc.hosts 放行他人项目事件（#442）；
    - 无项目归属的纯主机事件（如 host_down/host_up/container_new/gate 等）继续按 host/hosts 命中 acc.hosts 放行。"""
    if e.get("kind") == "pool":
        return e.get("project") in acc.projects
    ps = _event_projects(e)
    if ps:
        return any(p in acc.projects for p in ps)
    hs = [h for h in [e.get("host"), *(e.get("hosts") or [])] if h]
    return any(h in acc.hosts for h in hs)


def _admin_hidden_hosts(who: Ident, snap: dict | None, adm_projs: set[str]) -> set[str]:
    """管理员视角下需要隐藏的主机 ID 集合（唯一实现，#479）：
    他人个人私有主机（member_auto 与 standalone+private+他人 owner）+ 非管理员项目的临时主机（ephemeral）。
    对已知存在于主机清单的主机优先使用完整配置判定，避免快照条目省略 users/user_root_prefix 误伤公共固定独立机。"""
    hidden: set[str] = set()
    cfg_by_id: dict[str, dict] = {}
    try:
        for h in user_hosts():
            if h.get("id"):
                hid = str(h["id"])
                cfg_by_id[hid] = h
                if is_other_private_host(h, who):
                    hidden.add(hid)
    except ConfigError:
        pass
    for h in (snap or {}).get("hosts") or []:
        if not isinstance(h, dict) or not h.get("id"):
            continue
        hid = str(h["id"])
        if CP.caps_of_entry(h).source == "ephemeral" and h.get("project") not in adm_projs:
            hidden.add(hid)
        elif hid not in cfg_by_id and is_other_private_host(h, who):
            hidden.add(hid)
    return hidden


def event_view(who: Ident):
    """记录行给看的人的样子（唯一实现）：管理员与本机直调（who=None）原样；普通用户去掉 RAW_DETAIL_KINDS 的 detail。与 visible 配对用（先筛再投影）。"""
    if who is None or who.role == "admin":
        return lambda e: e
    return lambda e: {k: v for k, v in e.items() if k != "detail"} if e.get("kind") in RAW_DETAIL_KINDS else e


_ADMIN_OPS_KINDS = frozenset({"report", "report_triage", "account", "hostcheck", "maint", "server", "disk", "notify", "session_notify"})
_ADMIN_OPS_CATS = frozenset({"op", "keepalive", "borrow"})


# visible 给出的筛选只读记录的这几个字段（records 的分类计数按它们的投影分组、每个投影只筛一次，#639）；筛选要读新字段时一并加进来
SEE_FIELDS = ("kind", "host", "hosts", "project", "projects", "okind", "target", "reporter", "who", "to")


def visible(who: Ident, acc: Access | None = None):
    """给 records(see=…) 的筛选（#167、#379、#479、#812）：
    - 普通用户看不到平台操作、保活、借用、共享盘、账号、hostcheck/maint/server/report_triage、组内服务器掉线恢复及带 who 的记录；
      问题报告（report）仅看本人提交；推送审计（notify / session_notify）严格仅看推给本人（to == who.name，大小写不敏感）；
      其余仅留与本人主机或项目有关的（_related）。
    - 管理员保留运维/系统/组内/平台/账号/报告/共享盘/全部成员推送审计类事件；凡带项目归属的队列/调度/池/配置事件仅放行 admin_projects，
      他人个人私有主机与他人临时主机的事件一律过滤。"""
    if who.role == "admin":
        adm_projs = admin_projects(who)
        hidden = _admin_hidden_hosts(who, snapshot(), adm_projs)

        def _see_admin(e: dict) -> bool:
            k = e.get("kind")
            if k in _ADMIN_OPS_KINDS or cat_of(k) in _ADMIN_OPS_CATS or str(k or "").startswith("fleet_"):
                return True
            hs = [str(h) for h in [e.get("host"), *(e.get("hosts") or [])] if h]
            if any(h in hidden for h in hs):
                return False
            if k == "pool":
                return e.get("project") in adm_projs
            ps = _event_projects(e)
            if ps:
                return any(p in adm_projs for p in ps)
            return True
        _see_admin.fields = SEE_FIELDS
        return _see_admin
    acc = acc or access(who)
    me_low = who.name.lower()

    def _see(e: dict) -> bool:
        k = e.get("kind")
        if k == "report":
            return e.get("reporter") == who.name
        if k in ("notify", "session_notify"):
            to_u = e.get("to")
            return isinstance(to_u, str) and to_u.lower() == me_low
        return not (cat_of(k) in FLEET_CATS or str(k or "").startswith("fleet_")
                    or k in ("account", "hostcheck", "maint", "server", "report_triage") or e.get("who")) and _related(e, acc)
    _see.fields = SEE_FIELDS
    return _see


# 普通用户的全局快照只取这些（#17、#211）：VIEW_KEYS 原样给，下面 view 里再按 access 与本人绑定过滤几项；不在白名单里的（以后新加的字段也一样）不给。
VIEW_KEYS = ("generated", "lan", "event_kinds")
# 共享盘白名单统一定义在 disk.py（VIEW_DISK、VIEW_DISK_ALERTS、disk.person_storage），这里保留同名导出
VIEW_DISK = DK.VIEW_DISK
VIEW_DISK_ALERTS = DK.VIEW_DISK_ALERTS
# 本人持有服务器的字段白名单（#211、#224）：剥离 lease_cut、using、reserve、known_hosts 等平台/借用内部字段
SELF_FLEET_KEYS = ("id", "holder", "job", "label", "ssh", "port", "pool", "public", "mine",
                   "last", "error", "down", "fails", "since", "started",
                   "lease_end", "last_job", "state", "lw",
                   "strip", "h0", "idle_h", "s7", "s30", "guard", "manage")
SELF_BORROW_KEYS = ("since", "until", "returning", "returned", "by")
STANDBY_SAY = "这台看板服务是备用：页面上的数据可能不是最新的，要动东西到主看板做"


_COMMON_WORK_DIRS = frozenset({"envs", "datasets", "weights", "archive", "labmon"})
_ANON_USE_KEYS = ("vram", "vram_peak", "ram", "ram_peak", "cores", "cores_peak", "nproc")
_WORK_DISK_SUMMARY_KEYS = ("root", "total", "free", "used", "work_b", "warn_gb", "stop_gb", "quota_gb",
                           "low", "quota_warn", "disk_gate", "pending", "t")


def _clean_with(items: list | None, own_names: set[str]) -> list:
    """脱敏 with_gpu / with_host 列表：保留本人任务名与系统固定文案，其余（他人任务名）统一替换为「他人任务」并保序去重。"""
    out: list = []
    for x in items or []:
        if not isinstance(x, str):
            continue
        if x in own_names or x == "GPU 保活" or x.startswith(("labmon 之外", "外部（")):
            v = x
        else:
            v = "他人任务"
        if v not in out:
            out.append(v)
    return out


def _anon_job(j: dict) -> dict:
    """将非本人项目的 running/external 条目脱敏为匿名资源占位（#442）：
    保留卡位、资源用量、记账（含显存让出时刻 vrel）、起跑时刻与独占/占位标记，彻底剥离 project/name/root/queue/cmd/log/tail/link/pid 等明细。"""
    u = j.get("use") if isinstance(j.get("use"), dict) else {}
    clean_u = {k: u[k] for k in _ANON_USE_KEYS if k in u}
    gpus = list(j.get("gpus") or [])
    out = {
        "other": True,
        "kind": j.get("kind", "queue"),
        "project": None,
        "name": None,
        "gpus": gpus,
        "gpu_n": j.get("gpu_n") if j.get("gpu_n") is not None else len(gpus),
        "t0": j.get("t0"),
        "hold": bool(j.get("hold") or is_hold(j.get("name"))),
        "excl": j.get("excl"),
        "use": clean_u,
        "acct": dict(j["acct"]) if isinstance(j.get("acct"), dict) else None,
        "vrel": j.get("vrel"),                # 显存已让出的时刻（#582）：只是时刻，不带任务明细
    }
    if j.get("est_min") is not None:
        out["est_min"] = j["est_min"]
    if j.get("t1") is not None:
        out["t1"] = j["t1"]
    return out


def _clean_own_job(j: dict, own_names: set[str]) -> dict:
    """本人项目运行中任务保留全量字段，仅清洗 use.with_gpu / use.with_host 中的他人任务名。"""
    u = j.get("use")
    if not isinstance(u, dict) or ("with_gpu" not in u and "with_host" not in u):
        return j
    nu = dict(u)
    if "with_gpu" in u:
        nu["with_gpu"] = _clean_with(u.get("with_gpu"), own_names)
    if "with_host" in u:
        nu["with_host"] = _clean_with(u.get("with_host"), own_names)
    return {**j, "use": nu}


def _clean_done_row(r: dict, own_names: set[str]) -> dict:
    """本人项目已完成任务保留全量字段，仅清洗 with_gpu / with_host 中的他人任务名。"""
    if "with_gpu" not in r and "with_host" not in r:
        return r
    nr = dict(r)
    if "with_gpu" in r:
        nr["with_gpu"] = _clean_with(r.get("with_gpu"), own_names)
    if "with_host" in r:
        nr["with_host"] = _clean_with(r.get("with_host"), own_names)
    return nr


def _clean_after(after: list | None, own: set) -> list:
    """脱敏推演 after 列表（[[项目, 任务]]）：非本人前置任务替换为 [None, '他人任务'] 并保序去重，
    供 _clean_host（status.plan.lanes[].jobs[].after）与 clean_occ（本人 occ[].after）共用（#442）。"""
    out: list = []
    for item in after or []:
        if isinstance(item, (list, tuple)) and len(item) >= 2:
            v = [item[0], item[1]] if item[0] in own else [None, "他人任务"]
        elif isinstance(item, str):
            p = item.split("/", 1)[0] if "/" in item else None
            v = item if p in own else [None, "他人任务"]
        else:
            continue
        if v not in out:
            out.append(v)
    return out


def _clean_plan_lane(ln: dict, own: set) -> dict:
    """本人项目推演车道清洗每条 job 的 after 字段，防止经推演让位列表泄露同机他人任务名。"""
    jobs = ln.get("jobs")
    if not isinstance(jobs, list):
        return ln
    clean_jobs = [{**j, "after": _clean_after(j["after"], own)} if isinstance(j, dict) and j.get("after") else j for j in jobs]
    return {**ln, "jobs": clean_jobs}


def _enrich_waiting_row(w: dict) -> dict:
    """管理员可见等待/排队条目浅拷贝并补齐唯一短状态 state 与所需卡数 gpu_n（不原地修改共享快照）。"""
    out = dict(w)
    if out.get("state") not in WAIT_STATE_MAP:
        out["state"] = wait_state(out)
    if out.get("gpu_n") is None:
        gn = waiting_gpu_n(out)
        if gn is not None:
            out["gpu_n"] = gn
    if isinstance(out.get("pos"), dict):
        out["pos"] = dict(out["pos"])
    return out


def _shared_pool_map(st: dict | None) -> dict[str, str]:
    """从单台主机 status 的 shared_lists / todo 推导共享清单路径 -> 池 id 映射，
    兼容旧版 worker（status.waiting 尚未直接携带 shared 字段）与池外代领借用机去重。"""
    if not isinstance(st, dict):
        return {}
    out: dict[str, str] = {}
    for sl in st.get("shared_lists") or []:
        if isinstance(sl, dict) and sl.get("pool") and sl.get("root") and sl.get("jobs"):
            out[path_key(list_path(sl["root"], sl["jobs"]))] = str(sl["pool"])
    for ln in st.get("todo") or []:
        if isinstance(ln, dict) and ln.get("shared") and ln.get("root") and ln.get("queue"):
            out.setdefault(path_key(list_path(ln["root"], ln["queue"])), str(ln["shared"]))
    return out


def _with_shared_pool(w: dict, sp_map: dict[str, str]) -> dict:
    if w.get("shared") or not sp_map or not w.get("root") or not w.get("queue"):
        return w
    pid = sp_map.get(path_key(list_path(w["root"], w["queue"])))
    if not pid:
        return w
    return {**w, "shared": pid}


def _anon_waiting(w: dict, *, vis_hosts: set[str] | frozenset[str] | None = None,
                  vis_pools: set[str] | frozenset[str] | None = None) -> dict:
    """将非本人项目的等待/排队条目脱敏为匿名占位（唯一实现，与 _anon_job 同口径，#859）：
    严格白名单仅保留排位/屏障、所需卡数、独占标记、安全通用短状态码与短文案、已等起始与预计开跑；
    彻底剥离 project/name/root/queue/cmd/link/est/behind/after/miss/dep/cpu_wait/held/elsewhere/stuck 与原始 why。"""
    st_code = wait_state(w)
    st_meta = WAIT_STATE_MAP.get(st_code) or WAIT_STATE_MAP["other"]
    raw_pos = w.get("pos")
    pos_out = None
    if isinstance(raw_pos, dict) and raw_pos.get("n") is not None:
        pos_out = {"n": raw_pos["n"], "barrier": bool(raw_pos.get("barrier"))}
    est_host = w.get("est_host")
    if est_host and vis_hosts is not None and str(est_host) not in vis_hosts:
        est_host = None
    host = w.get("host")
    if host and vis_hosts is not None and str(host) not in vis_hosts:
        host = None
    out: dict = {
        "other": True,
        "kind": w.get("kind") or "queue",
        "project": None,
        "name": None,
        "gpu_n": waiting_gpu_n(w),
        "excl": w.get("excl"),
        "state": st_code,
        "why": st_meta["why"],
        "since": w.get("since"),
        "start": w.get("start"),
        "pos": pos_out,
    }
    raw_sh = w.get("shared")
    if raw_sh:
        if isinstance(raw_sh, str):
            out["shared"] = raw_sh if (vis_pools is None or raw_sh in vis_pools) else True
        else:
            out["shared"] = True
    if w.get("backlog"):
        out["backlog"] = True
    if host:
        out["host"] = host
    if est_host:
        out["est_host"] = est_host
    if w.get("pool_rank") is not None:
        out["pool_rank"] = w["pool_rank"]
    if w.get("stale"):
        out["stale"] = True
    return out


def _clean_waiting_row(w: dict, own: set, *, vis_hosts: set[str] | frozenset[str] | None = None) -> dict:
    """本人项目等待/排队条目清洗：补齐 state 与 gpu_n，脱敏他人屏障 pos.behind，裁剪不可见 est_host（不原地改原对象）。"""
    out = _enrich_waiting_row(w)
    pos = out.get("pos")
    if isinstance(pos, dict) and isinstance(pos.get("behind"), (list, tuple)) and pos["behind"]:
        if pos["behind"][0] not in own:
            out["pos"] = {**pos, "behind": [None, "他人任务"]}
    if vis_hosts is not None and out.get("est_host") and str(out["est_host"]) not in vis_hosts:
        out["est_host"] = None
    return out


def _clean_overrides(ovrs: list, own: set) -> list:
    """裁剪主机 overrides：保留主机级指令（drain/deadline）与本人 pause/focus；过滤他人 pause/focus；guest 仅留本人项目目标。"""
    out = []
    for o in ovrs:
        if not isinstance(o, dict):
            continue
        k = o.get("kind")
        if k in ("pause", "focus"):
            if o.get("target") in own:
                out.append(o)
        elif k == "guest":
            no = {fk: fv for fk, fv in o.items() if fk != "by"}
            tgt = no.get("target")
            if isinstance(tgt, str) and tgt.strip():
                kept = [p.strip() for p in tgt.split(",") if p.strip() in own]
                no["target"] = ",".join(kept) if kept else None
            out.append(no)
        else:
            out.append({fk: fv for fk, fv in o.items() if fk != "by"} if o.get("by") and o.get("target") not in own else o)
    return out


def _clean_work_disk(wd: dict, own: set) -> dict:
    """裁剪独立主机本地工作盘：保留总盘/阈值汇总，projects/dirs/reclaimable 仅留本人项目与公共目录。"""
    out = {k: wd[k] for k in _WORK_DISK_SUMMARY_KEYS if k in wd}
    if isinstance(wd.get("projects"), dict):
        out["projects"] = {k: v for k, v in wd["projects"].items() if k in own}
    if isinstance(wd.get("dirs"), list):
        out["dirs"] = [d for d in wd["dirs"]
                       if isinstance(d, dict) and (d.get("p") in own or (not d.get("p") and d.get("name") in _COMMON_WORK_DIRS))]
    if isinstance(wd.get("reclaimable"), list):
        out["reclaimable"] = [r for r in wd["reclaimable"] if isinstance(r, dict) and r.get("project") in own]
    return out


def _clean_host_borrow(b: dict, own: set, *, admin: bool = False) -> dict:
    """裁剪快照主机项上的 borrow：管理员在可见主机上保留完整借用上下文（away / back / for / late）；
    普通用户剔除 away、脱敏 back 进程明细，for/late 仅留本人项目。"""
    if admin:
        return dict(b)
    out = {k: v for k, v in b.items() if k != "away"}
    if isinstance(out.get("for"), list):
        kept = [p for p in out["for"] if p in own]
        if kept:
            out["for"] = kept
        else:
            out.pop("for", None)
    if isinstance(out.get("late"), list):
        out["late"] = [w for w in out["late"] if isinstance(w, dict) and w.get("project") in own]
    if isinstance(out.get("back"), list) and out["back"]:
        out["back"] = ["对方正在使用"]
    return out


VIEW_DONE_MAX = 20          # 视图层每台主机最多下发最近 20 条已完成记录（覆盖首页 10 条与主机页 15 条，不改落盘快照，#518）
# 视图层剥离的 worker 状态内部字段（前端零消费，#518；shared_room 是给积压推演机的容量快照，带本机 plan 各行的名称、记账、tag 与时刻，#671 PR2）：管理员与成员视图共用
# offers：#671 PR4b 起 worker 不再写（挪法删了）；部署前那版 worker 的状态里还带着（含别的项目队尾的行名），各台按新代码拉起、写过一轮状态后可删，最晚 2026-12-19
VIEW_INTERNAL = ("dep_miss", "reg_idle", "offers", "shared_room", "pool_holds")
VIEW_LITE_OCC_DAYS = 2      # HTTP 轻量化总览视图默认内联近 48 小时占用（完整 7 天经 /api/overview/occ.json 按需拉取，#528）


def _trim_done(rows: list[dict]) -> list[dict]:
    """截留最近 VIEW_DONE_MAX 条已完成记录，不原地修改入参列表。"""
    if len(rows) <= VIEW_DONE_MAX:
        return list(rows)
    if all((rows[i].get("t1") or 0) <= (rows[i + 1].get("t1") or 0) for i in range(len(rows) - 1)):
        return list(rows[-VIEW_DONE_MAX:])
    return sorted(rows, key=lambda r: r.get("t1") or 0)[-VIEW_DONE_MAX:]


def _lite_plan_todo(nst: dict) -> None:
    """lite 视图（HTTP）把推演与还会跑的清单换成页面用到的汇总（#603，管理员与普通用户共用，在各自脱敏之后做）：
    plan.lanes[] 留车道字段、加 end（全部行最晚的 t1），jobs 只留在跑的行（按名找在跑任务的预计结束、共享清单按主机只算在跑的）；
    todo[] 去掉逐行的 jobs、deps、gang，加 n（这条清单还会跑几行，在跑的在内）。原地改 nst（已是 _clean_host 的拷贝），不动 snap。"""
    pl = nst.get("plan")
    if isinstance(pl, dict) and isinstance(pl.get("lanes"), list):
        lanes = []
        for ln in pl["lanes"]:
            if not isinstance(ln, dict):
                continue
            jobs = [j for j in ln.get("jobs") or [] if isinstance(j, dict)]
            lanes.append({**{k: v for k, v in ln.items() if k != "jobs"},
                          "end": max((j.get("t1") or 0 for j in jobs), default=0), "jobs": [j for j in jobs if j.get("run")]})
        nst["plan"] = {**pl, "lanes": lanes}
    if isinstance(nst.get("todo"), list):
        nst["todo"] = [{**{k: v for k, v in t.items() if k not in ("jobs", "deps", "gang")}, "n": len(t.get("jobs") or [])}
                       for t in nst["todo"] if isinstance(t, dict)]


def _clean_host(h: dict, own, *, admin: bool = False, lite: bool = False,
                keep_others: bool | None = None, exclude_projs: set[str] | None = None,
                vis_hosts: set[str] | frozenset[str] | None = None,
                vis_pools: set[str] | frozenset[str] | None = None) -> dict:
    """共享/算力池/公共主机快照的唯一投影函数（#442/#479/#518/#528/#550，管理员与普通用户共用）：
    - 普通用户（admin=False）或被共享管理员查看他人个人独立机（admin=True, keep_others=False）：
      彻底裁剪快照中的他人项目名、任务名、命令、路径、日志与目录明细，保留匿名资源占位与他项聚合数（other_load）；
    - 管理员查看可见的公共/算力池/本人主机（admin=True 且 keep_others 不为 False）：
      保留各人各项目的真实在跑/排队/等待/推演/已完成/gpu_procs/share/overrides/work_disk/borrow 明细，不脱敏为他人占用；
      若传入 exclude_projs（仅在隐藏私有主机/他人个人共享机上运行的项目），从跨主机汇总的 status.share 中裁剪这些私有项目记账；
    - 两者均在视图层剥离前端零消费的后端内部字段（VIEW_INTERNAL：status.reg_idle / dep_miss / shared_room，旧版 worker 的 offers）、置空 log、截留最近 VIEW_DONE_MAX 条 done；
    - lite=True（HTTP 视图）剥离单机 24h 曲线 series（原非空时标 series_omitted=True，由 /api/host/<id>/series.json 按需拉取），
      status.plan / status.todo 换成汇总（_lite_plan_todo，#603）；
    - 绝不原地修改共享 snap 及其嵌套结构。"""
    own_set = set(own or ())
    show_others = bool(admin) if keep_others is None else bool(admin and keep_others)
    nh = dict(h)
    nh.pop("dep_last", None)
    nh.pop("clock_skew", None)
    if lite and "series" in nh:
        raw_ser = nh.pop("series", None)
        if isinstance(raw_ser, list) and raw_ser:
            nh["series_omitted"] = True
    st = h.get("status")
    is_admin_borrow = admin and isinstance(h.get("borrow"), dict)
    raw_run = [j for j in (st.get("running") or []) if isinstance(j, dict)] if isinstance(st, dict) else []
    raw_ext = [j for j in (st.get("external") or []) if isinstance(j, dict)] if isinstance(st, dict) else []
    raw_done = [r for r in (h.get("done") or []) if isinstance(r, dict)]

    if "log" in nh:
        nh["log"] = []
    if show_others:
        if "done" in nh and isinstance(nh["done"], list):
            nh["done"] = _trim_done(raw_done)
        if isinstance(nh.get("work_disk"), dict):
            nh["work_disk"] = dict(nh["work_disk"])
        if isinstance(nh.get("borrow"), dict):
            nh["borrow"] = _clean_host_borrow(nh["borrow"], own_set, admin=True)
        if not isinstance(st, dict):
            return nh
        nst = dict(st)
        nst.pop("other_load", None)
        all_run_names = {j["name"] for j in raw_run + raw_ext if j.get("name")}
        if isinstance(st.get("running"), list):
            nst["running"] = list(raw_run)
        if isinstance(st.get("external"), list):
            nst["external"] = list(raw_ext)
        if isinstance(st.get("waiting"), list):
            sp_map = _shared_pool_map(st)
            nst["waiting"] = [_enrich_waiting_row(_with_shared_pool(w, sp_map)) for w in st["waiting"] if isinstance(w, dict)]
        if isinstance(st.get("queues"), list):
            all_qs = []
            for q in st["queues"]:
                if not isinstance(q, dict):
                    continue
                if isinstance(q.get("dur"), dict):
                    all_qs.append({**q, "dur": {k: v for k, v in q["dur"].items() if k in all_run_names}})
                else:
                    all_qs.append(q)
            nst["queues"] = all_qs
        if isinstance(st.get("todo"), list):
            nst["todo"] = [t for t in st["todo"] if isinstance(t, dict)]
        if isinstance(st.get("plan"), dict):
            nst["plan"] = dict(st["plan"])
        if isinstance(st.get("voided"), list):
            nst["voided"] = [v for v in st["voided"] if isinstance(v, dict)]
        for k in VIEW_INTERNAL:
            nst.pop(k, None)
        if isinstance(st.get("disk"), dict):
            nst["disk"] = {**st["disk"], "now": None}
        if exclude_projs and isinstance(st.get("share"), dict):
            sh = st["share"]
            nsh = dict(sh)
            for dk in ("weight", "use", "cuse", "owner"):
                if isinstance(sh.get(dk), dict):
                    nsh[dk] = {k: v for k, v in sh[dk].items() if str(k) not in exclude_projs}
            if isinstance(sh.get("wait"), list):
                nsh["wait"] = [p for p in sh["wait"] if str(p) not in exclude_projs]
            if isinstance(sh.get("run"), list):
                nsh["run"] = [r for r in sh["run"] if not (isinstance(r, (list, tuple)) and r and str(r[0]) in exclude_projs)]
            elif isinstance(sh.get("run"), dict):
                nsh["run"] = {k: v for k, v in sh["run"].items() if str(k) not in exclude_projs}
            nst["share"] = nsh
        if "watchdogs" in nst and not is_admin_borrow:
            nst["watchdogs"] = None
        if not is_admin_borrow and isinstance(st.get("guest"), dict) and isinstance(st["guest"].get("back"), list) and st["guest"]["back"]:
            nst["guest"] = {**st["guest"], "back": ["对方正在使用"]}
        if lite:
            _lite_plan_todo(nst)
        nh["status"] = nst
        return nh

    own_run_names = {j["name"] for j in raw_run + raw_ext if j.get("project") in own_set and j.get("name")}
    other_run_names = {j["name"] for j in raw_run + raw_ext if j.get("project") not in own_set and j.get("name")}
    own_run_pids = {j["pid"] for j in raw_run + raw_ext if j.get("project") in own_set and j.get("pid") is not None}
    own_all_names = own_run_names | {r["name"] for r in raw_done if r.get("project") in own_set and r.get("name")}

    if "done" in nh and isinstance(nh["done"], list):
        own_done = [_clean_done_row(r, own_all_names) for r in raw_done if r.get("project") in own_set]
        nh["done"] = _trim_done(own_done)
    if isinstance(nh.get("work_disk"), dict):
        nh["work_disk"] = _clean_work_disk(nh["work_disk"], own_set)
    if isinstance(nh.get("borrow"), dict):
        nh["borrow"] = _clean_host_borrow(nh["borrow"], own_set, admin=admin)
    if not admin and not nh.get("standalone") and isinstance(nh.get("lw"), dict) and isinstance(nh["lw"].get("scan"), dict):
        sc = nh["lw"]["scan"]
        nh["lw"] = {**nh["lw"], "scan": {k: ([] if k == "top" else v) for k, v in sc.items() if k != "more"}}
    if not admin:
        has_op = bool(nh.get("op_kind") or nh.get("op_label"))
        hl = nh.get("health")
        is_renew_hl = isinstance(hl, dict) and hl.get("state") == "renew"
        if has_op or is_renew_hl:
            from .fleetops import op_view
            ov = op_view(str(nh.get("op_kind") or ""), admin=False)
            if has_op:
                nh["op_kind"], nh["op_label"] = ov["kind"], ov["label"]
            if is_renew_hl:
                nh["health"] = {**hl, "why": ov["label"]}

    if not isinstance(st, dict):
        return nh

    nst = dict(st)
    # 预先通过唯一实现 worker.pure.other_load 算出他项纯数字聚合（queued/until），供普通用户 labmon status 零泄露汇总
    ol = other_load(st, own_set)
    if ol["queued"] > 0 or ol["until"] is not None:
        nst["other_load"] = {"queued": ol["queued"], "until": ol["until"]}
    else:
        nst.pop("other_load", None)

    if isinstance(st.get("running"), list):
        nst["running"] = [_clean_own_job(j, own_all_names) if j.get("project") in own_set else _anon_job(j) for j in raw_run]
    if isinstance(st.get("external"), list):
        nst["external"] = [_clean_own_job(j, own_all_names) if j.get("project") in own_set else _anon_job(j) for j in raw_ext]
    if isinstance(st.get("waiting"), list):
        sp_map = _shared_pool_map(st)
        clean_wait: list[dict] = []
        for w in st["waiting"]:
            if not isinstance(w, dict):
                continue
            w2 = _with_shared_pool(w, sp_map)
            if w2.get("project") in own_set:
                clean_wait.append(_clean_waiting_row(w2, own_set, vis_hosts=vis_hosts))
            elif w2.get("name") or w2.get("other"):
                clean_wait.append(_anon_waiting(w2, vis_hosts=vis_hosts, vis_pools=vis_pools))
        nst["waiting"] = clean_wait
    if isinstance(st.get("queues"), list):
        own_qs = []
        for q in st["queues"]:
            if not isinstance(q, dict) or q.get("project") not in own_set:
                continue
            if isinstance(q.get("dur"), dict):
                own_qs.append({**q, "dur": {k: v for k, v in q["dur"].items() if k in own_run_names}})
            else:
                own_qs.append(q)
        nst["queues"] = own_qs
    if isinstance(st.get("todo"), list):
        nst["todo"] = [t for t in st["todo"] if isinstance(t, dict) and t.get("project") in own_set]
    if isinstance(st.get("plan"), dict):
        pl = dict(st["plan"])
        if isinstance(pl.get("lanes"), list):
            pl["lanes"] = [_clean_plan_lane(ln, own_set) for ln in pl["lanes"] if isinstance(ln, dict) and ln.get("project") in own_set]
        nst["plan"] = pl
    if isinstance(st.get("voided"), list):
        nst["voided"] = [v for v in st["voided"] if isinstance(v, dict) and v.get("project") in own_set]
    if isinstance(st.get("shared_lists"), list):   # 算力池共享清单（#581）每项带项目名与清单路径：只留本人项目的
        nst["shared_lists"] = [x for x in st["shared_lists"] if isinstance(x, dict) and x.get("project") in own_set]
    # 前端零消费的后端内部字段在视图层彻底剔除（落盘 snapshot.json 不受影响，#518）
    for k in VIEW_INTERNAL:
        nst.pop(k, None)
    if isinstance(st.get("throttle"), dict):
        th = dict(st["throttle"])
        if isinstance(th.get("over"), list):
            th["over"] = [o for o in th["over"] if isinstance(o, dict) and o.get("project") in own_set]
        nst["throttle"] = th
    if isinstance(st.get("overrides"), list):
        nst["overrides"] = _clean_overrides(st["overrides"], own_set)
    if isinstance(st.get("local"), dict):
        loc = dict(st["local"])
        if isinstance(loc.get("jobs"), list):
            loc["jobs"] = [r for r in loc["jobs"] if isinstance(r, dict) and r.get("project") in own_set]
        nst["local"] = loc
    if isinstance(st.get("share"), dict):
        sh = st["share"]
        nsh = {k: sh[k] for k in ("wait_cap_min", "half_life_h", "contended") if k in sh}
        if isinstance(sh.get("weight"), dict):
            nsh["weight"] = {k: v for k, v in sh["weight"].items() if k in own_set}
        if isinstance(sh.get("use"), dict):
            nsh["use"] = {k: v for k, v in sh["use"].items() if k in own_set}
            nsh["use_total"] = round(sum(v for v in sh["use"].values() if isinstance(v, (int, float)) and not isinstance(v, bool)), 3)
        if isinstance(sh.get("cuse"), dict):
            nsh["cuse"] = {k: v for k, v in sh["cuse"].items() if k in own_set}
            nsh["cuse_total"] = round(sum(v for v in sh["cuse"].values() if isinstance(v, (int, float)) and not isinstance(v, bool)), 3)
        if isinstance(sh.get("wait"), list):
            nsh["wait"] = [p for p in sh["wait"] if p in own_set]
        if isinstance(sh.get("run"), list):
            nsh["run"] = [r for r in sh["run"] if isinstance(r, (list, tuple)) and r and r[0] in own_set]
        elif isinstance(sh.get("run"), dict):
            nsh["run"] = {k: v for k, v in sh["run"].items() if k in own_set}
        nst["share"] = nsh
    if isinstance(st.get("storage"), dict):
        sg = st["storage"]
        nsg = {k: sg[k] for k in ("t", "own") if k in sg}
        if isinstance(sg.get("local"), dict):
            nsg["local"] = {k: v for k, v in sg["local"].items() if k in own_set}
        if isinstance(sg.get("projects"), dict):
            nsg["projects"] = {k: v for k, v in sg["projects"].items() if v in own_set}
        if isinstance(sg.get("work"), dict):
            wk = sg["work"]
            nwk = {k: wk[k] for k in ("root", "t", "b", "pending", "common") if k in wk}
            if isinstance(wk.get("projects"), dict):
                nwk["projects"] = {k: v for k, v in wk["projects"].items() if k in own_set}
            nsg["work"] = nwk
        if isinstance(sg.get("wrote"), dict):
            wr = sg["wrote"]
            nsg["wrote"] = {k: wr[k] for k in ("since", "b", "n", "pending", "t") if k in wr}
        nst["storage"] = nsg
    if isinstance(st.get("disk"), dict):
        nst["disk"] = {**st["disk"], "now": None}
    if isinstance(st.get("gpu_procs"), list):
        clean_gp = []
        for p in st["gpu_procs"]:
            if not isinstance(p, dict):
                continue
            owner = p.get("owner")
            if owner == "keepalive":
                clean_gp.append(p)
            elif owner == "job":
                proj = p.get("project")
                jname = p.get("job")
                is_own = (proj in own_set) if proj else (
                    bool(jname) and jname in own_run_names and (jname not in other_run_names or p.get("pid") in own_run_pids)
                )
                if is_own:
                    clean_gp.append(p)
                else:
                    clean_gp.append({"uuid": p.get("uuid"), "mb": p.get("mb"), "owner": "other_job"})
            else:
                item = {"uuid": p.get("uuid"), "mb": p.get("mb"), "owner": "other"}
                if p.get("ka"):
                    item["ka"] = True
                    for kf in ("hpid", "pid", "t0"):
                        if kf in p:
                            item[kf] = p[kf]
                clean_gp.append(item)
        nst["gpu_procs"] = clean_gp
    if "watchdogs" in nst and not is_admin_borrow:
        nst["watchdogs"] = None
    if not is_admin_borrow and isinstance(st.get("guest"), dict) and isinstance(st["guest"].get("back"), list) and st["guest"]["back"]:
        nst["guest"] = {**st["guest"], "back": ["对方正在使用"]}
    if lite:
        _lite_plan_todo(nst)
    nh["status"] = nst
    return nh


def clean_occ(occ: dict | None, own_projects, *, since: float | None = None,
              keep_others: bool | set[str] | frozenset[str] = False) -> dict:
    """时间线占卡/纯 CPU 占用投影的唯一实现（#442/#528/#550，/overview.json、/api/overview/occ.json 与 /p/<id>/events.json 共用）：
    - keep_others=False（普通用户缺省）：本人项目条目原样保留；非本人项目条目仅保留时间区间、卡位与状态供时间线画占位，
      将 p/n/lane 脱敏为 None/「他人占用」/None 并剥离 after 等依赖明细，绝不泄露他人项目/任务/车道名。
    - keep_others=True 或集合（仅命中的公共/算力池主机）：保留各人各项目的真实色块、项目名与任务名；未命中的他人个人共享机继续脱敏。
    since 非空时裁剪掉已结束且 t1 < since 的历史条目，始终保留在跑（run）、推演（plan）与无 t1 的条目。"""
    if not isinstance(occ, dict):
        return {}
    own = set(own_projects or ())
    keep_set = keep_others if isinstance(keep_others, (set, frozenset)) else None
    out: dict = {}
    for hid, rows in occ.items():
        if not isinstance(rows, list):
            continue
        keep_this = (str(hid) in keep_set) if keep_set is not None else bool(keep_others)
        cleaned = []
        for r in rows:
            if not isinstance(r, dict):
                continue
            if since is not None:
                st = r.get("st")
                t1 = r.get("t1")
                if st not in ("run", "plan") and t1 is not None:
                    if not (isinstance(t1, (int, float)) and not isinstance(t1, bool) and t1 >= since):
                        continue
            if keep_this:
                cleaned.append(dict(r))
            elif r.get("p") in own:
                cleaned.append({**r, "after": _clean_after(r["after"], own)} if r.get("after") else r)
            else:
                cleaned.append({
                    "p": None,
                    "n": "他人占用",
                    "lane": None,
                    "t0": r.get("t0"),
                    "t1": r.get("t1"),
                    "g": list(r.get("g") or []),
                    "st": r.get("st"),
                    "other": True,
                })
        out[hid] = cleaned
    return out


def _is_other_work(w: dict, person: str, borrowed: bool, other_jobs: set[str]) -> bool:
    """这条 sample.work 是否属于借用方/他人池任务（需脱敏）。保留 keepalive 与本人进程。"""
    if w.get("kind") == "keepalive":
        return False
    if w.get("label") in other_jobs:
        return True
    owner = w.get("owner")
    if owner and owner != person:
        return True
    if borrowed:
        if not owner:
            return True
        if any("labmon" in str(c) for c in (w.get("chain") or [])) or str(w.get("cwd") or "").startswith("/tmp/labmon"):
            return True
    return False


def _sanitize_work(w: dict, borrowed: bool) -> dict:
    """脱敏借用方/他人任务：仅保留 kind/mb/n/etime 与通用标签，剥离 names/cwd/chain/owner/rule/pid。"""
    return {"kind": w.get("kind"), "label": "借用方任务" if borrowed else "他人任务",
            "mb": w.get("mb"), "n": w.get("n"), "etime": w.get("etime")}


def _clean_srv(x: dict, person: str, snap: dict, acc: Access) -> dict:
    """一台本人持有的服务器按白名单投影（#211）：保留实时资源、保活守护、租期、逐小时条与借用人名；
    剥离 reserve/using/lease_cut/borrow.for/away；借用中与自用主机上的他人任务脱敏。"""
    out = {k: x[k] for k in SELF_FLEET_KEYS if k in x}
    b = x.get("borrow")
    active_borrow = isinstance(b, dict) and bool(b.get("since")) and not b.get("returned")
    if isinstance(b, dict):
        cb = {k: b[k] for k in SELF_BORROW_KEYS if k in b}
        if active_borrow and "returning" not in cb:
            he = next((h for h in snap.get("hosts") or [] if h.get("id") == x.get("id")), None)
            ret = ((he or {}).get("borrow") or {}).get("returning")
            if ret:
                cb["returning"] = ret
        out["borrow"] = cb
    else:
        out["borrow"] = None
    # 自用主机上跑着他人项目时，认出这些任务名并脱敏顶层 work 与 sample.work
    other_jobs: set[str] = set()
    if x.get("mine"):
        he = next((h for h in snap.get("hosts") or [] if h.get("id") == x.get("id")), None)
        other_jobs = {j.get("name") for j in ((he or {}).get("status") or {}).get("running") or []
                      if j.get("name") and j.get("project") and j.get("project") not in acc.projects}
        if "work" in x and isinstance(x["work"], list):
            out["work"] = [{"kind": "job", "label": "他人任务", "mb": w.get("mb")}
                           if w.get("kind") == "job" and w.get("label") in other_jobs else w
                           for w in x["work"]]
    smp = x.get("sample")
    if isinstance(smp, dict):
        ws = smp.get("work")
        if isinstance(ws, list) and (active_borrow or other_jobs):
            ws = [_sanitize_work(w, active_borrow) if _is_other_work(w, person, active_borrow, other_jobs) else w for w in ws]
            out["sample"] = {**smp, "work": ws}
        else:
            out["sample"] = smp
    else:
        out["sample"] = None
    return out


def _self_fleet(fl: dict | None, person: str | None, snap: dict, acc: Access) -> dict | None:
    """普通用户看到的本人持有服务器视图（#211）：仅保留 holder == person 的 servers 与 mine，
    顶层 ops=None、holders=[]、quota=None、scope="self"，unknown 仅留本人服务器项。未绑人员或名下无服务器返回 None。"""
    if not isinstance(fl, dict) or not person or fl.get("error"):
        return None
    servers = [_clean_srv(x, person, snap, acc) for x in fl.get("servers") or [] if isinstance(x, dict) and x.get("holder") == person]
    mine = [_clean_srv(x, person, snap, acc) for x in fl.get("mine") or [] if isinstance(x, dict) and x.get("holder") == person]
    if not servers and not mine:
        return None
    own_ids = {x["id"] for x in servers + mine}
    borrowed_ids = {x["id"] for x in servers if isinstance(x.get("borrow"), dict) and x["borrow"].get("since") and not x["borrow"].get("returned")}
    unknown = []
    for u in fl.get("unknown") or []:
        if u.get("id") not in own_ids:
            continue
        if u.get("id") in borrowed_ids:
            unknown.append({"id": u["id"], "holder": u.get("holder"), "kind": u.get("kind", "unknown"),
                            "label": u.get("label"), "mb": u.get("mb"), "n": u.get("n")})
        else:
            unknown.append(u)
    return {"scope": "self", "ops": None, "servers": servers, "mine": mine, "holders": [], "quota": None,
            "unknown": unknown, "interval": fl.get("interval"), "share": fl.get("share"), "names": fl.get("names")}


def _clean_proj_compute(p: dict, *, hidden: set[str] | None = None, acc: Access | None = None, my_pools: set[str] | None = None) -> dict:
    """按查看者权限裁剪快照 projects[] 中的 compute 摘要（#357）：
    管理员仅隐藏他人 member_auto（#236）；普通用户仅保留本人有权/可见的主机、所属共有池与 stale，不泄露他人私有主机。"""
    c = p.get("compute")
    if not isinstance(c, dict):
        return p
    if hidden is not None:
        nc = dict(c)
        for k in ("static_hosts", "pool_hosts", "borrowed_hosts", "hosts"):
            if isinstance(nc.get(k), list):
                nc[k] = [x for x in nc[k] if str(x) not in hidden]
        if isinstance(nc.get("configured"), list):
            nc["configured"] = [x for x in nc["configured"] if str(x) not in hidden]
        return {**p, "compute": nc}
    if acc is None:
        return p
    mp = my_pools or set()
    nc = dict(c)
    nc["static_hosts"] = [x for x in c.get("static_hosts") or [] if str(x) in acc.allowed]
    nc["pools"] = [x for x in c.get("pools") or [] if str(x) in mp]
    nc["pool_hosts"] = [x for x in c.get("pool_hosts") or [] if str(x) in acc.hosts]
    nc["borrowed_hosts"] = [x for x in c.get("borrowed_hosts") or [] if str(x) in acc.hosts]
    nc["hosts"] = [x for x in c.get("hosts") or [] if str(x) in acc.hosts]
    if isinstance(c.get("configured"), list):
        keep = set(nc["static_hosts"]) | {f"pool:{x}" for x in nc["pools"]} | set(nc["pools"]) | set(c.get("stale") or [])
        if len(mp) == 1 and nc["pools"]:
            keep.add("pool")
        nc["configured"] = [x for x in c["configured"] if str(x) in keep]
    return {**p, "compute": nc}


def _admin_detail_hosts(who: Ident, snap: dict | None, vis_hosts: set[str]) -> set[str]:
    """管理员视角下允许保留各人项目占用明细的主机 ID 集合（唯一实现，#550）：
    严格限定为管理员具有管理权的可见公共主机、算力池主机与本人主机（复用 can_manage_host，配置优先于快照）；
    他人显式共享给管理员的个人独立主机（owner 非空且非当前管理员）不在其中，继续按仅本人项目脱敏。"""
    cfg_by_id: dict[str, dict] = {}
    try:
        for h in user_hosts():
            if h.get("id"):
                cfg_by_id[str(h["id"])] = h
    except ConfigError:
        pass
    snap_by_id = {
        str(h["id"]): h
        for h in ((snap or {}).get("hosts") or [])
        if isinstance(h, dict) and h.get("id")
    }
    out: set[str] = set()
    for hid in vis_hosts:
        ref = cfg_by_id.get(hid) or snap_by_id.get(hid)
        if ref is None or can_manage_host(who, ref):
            out.add(hid)
    return out


def _host_projects(h: dict) -> set[str]:
    """提取单台主机快照上本机实际出现的项目 ID（不含跨主机汇总的 status.share，防止共享 worker_home 串入纯私有项目，#550）。"""
    pids: set[str] = set()
    for r in h.get("done") or []:
        if isinstance(r, dict) and r.get("project"):
            pids.add(str(r["project"]))
    st = h.get("status")
    if not isinstance(st, dict):
        return pids
    for key in ("running", "external", "waiting", "queues", "todo", "voided"):
        for item in st.get(key) or []:
            if isinstance(item, dict) and item.get("project"):
                pids.add(str(item["project"]))
    for ln in (st.get("plan") or {}).get("lanes") or []:
        if isinstance(ln, dict) and ln.get("project"):
            pids.add(str(ln["project"]))
    for gp in st.get("gpu_procs") or []:
        if isinstance(gp, dict) and gp.get("project"):
            pids.add(str(gp["project"]))
    return pids


def _admin_private_projects(snap: dict | None, own_projects: set[str], detail_hosts: set[str]) -> set[str]:
    """计算仅在非 detail_hosts（隐藏私有主机 + 他人个人共享机）上出现的纯私有项目集合（唯一实现，#550），
    供 _clean_host（裁剪共享 worker_home 公共机的 status.share）与 _clean_sched 共用。"""
    if not isinstance(snap, dict):
        return set()
    pub_projs: set[str] = set()
    priv_projs: set[str] = set()
    for h in snap.get("hosts") or []:
        if not isinstance(h, dict) or not h.get("id"):
            continue
        if str(h["id"]) in detail_hosts:
            pub_projs |= _host_projects(h)
        else:
            priv_projs |= _host_projects(h)
    for hid, rows in (snap.get("occ") or {}).items():
        if not isinstance(rows, list):
            continue
        target = pub_projs if str(hid) in detail_hosts else priv_projs
        for r in rows:
            if isinstance(r, dict) and r.get("p"):
                target.add(str(r["p"]))
    for x in snap.get("regs") or []:
        if not isinstance(x, dict):
            continue
        target = pub_projs if str(x.get("host")) in detail_hosts else priv_projs
        for q in x.get("queues") or []:
            if isinstance(q, dict) and q.get("project"):
                target.add(str(q["project"]))
    return priv_projs - pub_projs - own_projects


def _clean_sched_flag(flag, allowed_hosts: set[str]):
    """过滤调度项 focus / paused 中不可见主机的 hosts 与 by 引用（#550）。"""
    if not isinstance(flag, dict):
        return flag
    hs = flag.get("hosts")
    if not isinstance(hs, list):
        return dict(flag)
    kept = [h for h in hs if str(h) in allowed_hosts]
    if not kept:
        return None
    nf = {**flag, "hosts": kept}
    if isinstance(flag.get("by"), dict):
        nf["by"] = {k: v for k, v in flag["by"].items() if str(k) in allowed_hosts}
    return nf


def _clean_sched(sc: dict | None, own_projects: set[str], *, keep_others: bool = False,
                 detail_hosts: set[str] | None = None, vis_hosts: set[str] | None = None,
                 snap: dict | None = None, exclude_projs: set[str] | None = None) -> dict | None:
    """调度卡投影的唯一实现（#441/#455/#479/#550/#832，管理员与普通用户共用）：
    - 普通用户（keep_others=False）：projects 仅保留 id in own_projects，并基于全站活跃人员附纯匿名 people_n（有自定义权重时附 people_w）及竞争期活跃人数 cpeople_n / 竞争期活跃总权重 cpeople_w，不泄露他人身份与明细；
    - 管理员（keep_others=True）：按可见公共/算力池主机范围（detail_hosts）保留各人各项目的权重、卡·时与排队明细，
      排除仅在他人私有主机或他人个人共享机上运行的项目，扣减非 detail_hosts 的 cards/queued/waiting 贡献，并裁剪 focus/paused 中不可见主机引用。"""
    if not isinstance(sc, dict):
        return sc
    all_ps = [p for p in (sc.get("projects") or []) if isinstance(p, dict)]
    contended = bool(sc.get("contended"))
    act_pw: dict = {}
    cact_pw: dict = {}
    for p in all_ps:
        pk = p.get("pk")
        v = p.get("pw", 1)
        pw = float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0 else 1.0
        busy = bool(p.get("cards") or p.get("queued") or p.get("waiting"))
        if ((p.get("use") or 0) > 0.005 or busy) and pk not in act_pw:
            act_pw[pk] = pw
        if ((p.get("puse") or 0) > 0.005 or (contended and busy)) and pk not in cact_pw:
            cact_pw[pk] = pw
    people_n = len(act_pw)
    has_pw = any(abs(v - 1.0) >= 1e-6 for v in act_pw.values())
    cpeople_n = len(cact_pw)
    cpeople_w = round(sum(cact_pw.values()), 3)
    extra_sc = {
        **({"people_w": round(sum(act_pw.values()), 3)} if has_pw else {}),
        "cpeople_n": cpeople_n,
        "cpeople_w": cpeople_w,
    }
    if not keep_others:
        return {**sc, "projects": [p for p in all_ps if p.get("id") in own_projects], "people_n": people_n, **extra_sc}
    if detail_hosts is None or snap is None:
        return {**sc, "projects": [dict(p) for p in all_ps], "people_n": people_n, **extra_sc}

    exclude = _admin_private_projects(snap, own_projects, detail_hosts) if exclude_projs is None else exclude_projs
    pool_only = bool(sc.get("pool_only"))
    priv_cards: dict[str, float] = {}
    priv_queued: dict[str, int] = {}
    priv_waiting: dict[str, int] = {}
    for h in snap.get("hosts") or []:
        if not isinstance(h, dict) or not h.get("id") or str(h["id"]) in detail_hosts or CP.caps_of_entry(h).source == "ephemeral":
            continue
        st = h.get("status")
        if not isinstance(st, dict):
            continue
        if pool_only and not (h.get("pool_id") or (st.get("share") or {}).get("pool")):
            continue
        for r in (st.get("share") or {}).get("run") or []:
            if isinstance(r, (list, tuple)) and len(r) >= 2 and r[0]:
                pid = str(r[0])
                priv_cards[pid] = priv_cards.get(pid, 0.0) + float(r[1] or 0)
        for ln in (st.get("plan") or {}).get("lanes") or []:
            if isinstance(ln, dict) and ln.get("project"):
                pid = str(ln["project"])
                n_q = sum(1 for j in (ln.get("jobs") or []) if isinstance(j, dict) and not j.get("run"))
                if n_q:
                    priv_queued[pid] = priv_queued.get(pid, 0) + n_q
        for w in st.get("waiting") or []:
            if isinstance(w, dict) and w.get("project") and w.get("pos"):
                pid = str(w["project"])
                priv_waiting[pid] = priv_waiting.get(pid, 0) + 1

    own_hosts = vis_hosts if vis_hosts is not None else detail_hosts
    kept_ps = []
    for p in all_ps:
        pid = str(p.get("id") or "")
        if not pid or pid in exclude:
            continue
        np = dict(p)
        allowed_h = own_hosts if pid in own_projects else detail_hosts
        if "focus" in np:
            np["focus"] = _clean_sched_flag(np.get("focus"), allowed_h)
        if "paused" in np:
            np["paused"] = _clean_sched_flag(np.get("paused"), allowed_h)
        if pid not in own_projects:
            if pid in priv_cards and isinstance(np.get("cards"), (int, float)):
                np["cards"] = round(max(0.0, float(np["cards"]) - priv_cards[pid]), 2)
            if pid in priv_queued and isinstance(np.get("queued"), int):
                np["queued"] = max(0, np["queued"] - priv_queued[pid])
            if pid in priv_waiting and isinstance(np.get("waiting"), int):
                np["waiting"] = max(0, np["waiting"] - priv_waiting[pid])
        kept_ps.append(np)
    return {**sc, "projects": kept_ps, "people_n": people_n, **extra_sc}


def _clean_admin_wake(wake: list | None, adm_projs: set[str], hidden: set[str]) -> list:
    """管理员快照 wake 裁剪：仅保留系统级及命中 admin_projects 且不在隐藏主机上的唤醒消息。"""
    out: list = []
    for w in wake or []:
        if not isinstance(w, dict):
            continue
        if w.get("host") and str(w["host"]) in hidden:
            continue
        job = w.get("job")
        if isinstance(job, (list, tuple)) and job and job[0] and job[0] not in adm_projs:
            continue
        ps = w.get("projects")
        if isinstance(ps, list) and ps:
            kept = [p for p in ps if p in adm_projs]
            if not kept:
                continue
            out.append({**w, "projects": kept})
        else:
            out.append(w)
    return out


def _occ_since(snap: dict | None, days: float) -> float:
    """按快照 generated 计算 occ 时间窗起点，保证同一快照与同一 days 产物与 ETag 确定一致（#528）。"""
    gen = (snap or {}).get("generated")
    now = float(gen) if isinstance(gen, (int, float)) and not isinstance(gen, bool) and math.isfinite(gen) else time.time()
    return now - float(days) * 86400.0


def _view_scope(who: Ident, snap: dict | None, acc: Access | None = None) -> tuple[set[str], set[str], set[str], Access | None, set[str]]:
    """计算当前查看者在全局快照中的唯一可见范围（#528，view / view_host_series / view_occ 共用）：
    返回 (own_projects, vis_hosts, occ_hosts, acc_or_none, hidden_or_empty)。"""
    if who.role == "admin":
        adm_projs = admin_projects(who)
        hidden = _admin_hidden_hosts(who, snap, adm_projs)
        vis_hosts = {str(h.get("id")) for h in (snap or {}).get("hosts") or []
                     if isinstance(h, dict) and h.get("id") and str(h.get("id")) not in hidden}
        return adm_projs, vis_hosts, vis_hosts, None, hidden
    acc = acc or access(who, snap)
    vis_hosts = {str(h.get("id")) for h in (snap or {}).get("hosts") or []
                 if isinstance(h, dict) and h.get("id") and str(h.get("id")) in acc.hosts}
    return acc.projects, vis_hosts, acc.hosts, acc, set()


def _view_disk(who: Ident, snap: dict | None, own_projs: set[str], *, acc: Access | None = None,
               person: str | None = None, lite: bool = False) -> dict | None:
    """共享盘视图投影的唯一内部实现（#528，view 与 view_disk 共用）：
    管理员保留完整共享盘（ours 按 own_projs 过滤）；普通用户经 disk.person_storage 仅留本人部分与可见 scanner/ours；
    lite=True 且存在 hist 或 owners[].units 时剥离重型明细并标 detail_omitted=True。"""
    if not snap:
        return None
    dk = snap.get("disk")
    if who.role == "admin":
        if not isinstance(dk, dict):
            return dk
        if isinstance(dk.get("ours"), dict):
            ours = dk["ours"]
            d = {
                **dk,
                "ours": {
                    **ours,
                    "dirs": [x for x in ours.get("dirs") or [] if isinstance(x, dict) and x.get("p") in own_projs],
                    "projects": {k: v for k, v in (ours.get("projects") or {}).items() if k in own_projs},
                },
            }
        else:
            d = dict(dk)
    else:
        acc = acc or access(who, snap)
        d = DK.person_storage(person, snap, user=who.name)
        if isinstance(d, dict) and isinstance(dk, dict):
            if dk.get("scanner") in acc.hosts:
                d["scanner"] = dk["scanner"]
            if isinstance(dk.get("ours"), dict):
                d["ours"] = {
                    "dirs": [x for x in dk["ours"].get("dirs") or [] if x.get("p") in acc.projects],
                    "projects": {k: v for k, v in (dk["ours"].get("projects") or {}).items() if k in acc.projects},
                }
    if lite and isinstance(d, dict):
        has_hist = "hist" in d
        has_units = isinstance(d.get("owners"), list) and any(isinstance(o, dict) and "units" in o for o in d["owners"])
        if has_hist or has_units:
            d = dict(d)
            d.pop("hist", None)
            if has_units:
                d["owners"] = [
                    {k: v for k, v in o.items() if k != "units"} if isinstance(o, dict) else o
                    for o in d["owners"]
                ]
            d["detail_omitted"] = True
    return d


def view_disk(who: Ident, snap: dict | None, acc: Access | None = None, *, lite: bool = False) -> dict | None:
    """共享盘视图的唯一公开投影（GET /api/disk/detail.json 与 users.view 共用，#528）。"""
    if not snap:
        return None
    if who.role == "admin":
        return _view_disk(who, snap, admin_projects(who), lite=lite)
    acc = acc or access(who, snap)
    person, _ = person_of(who.name)
    return _view_disk(who, snap, acc.projects, acc=acc, person=person, lite=lite)


def view_host_series(who: Ident, snap: dict | None, hid: str, acc: Access | None = None) -> dict | None:
    """单机 24h 资源曲线按需投影（GET /api/host/<id>/series.json，#528）：
    与 users.view() 共享 _view_scope 可见主机判定，不可见或不存在统一返回 None（路由层回 404 防枚举）。"""
    if not snap or not hid:
        return None
    _, vis_hosts, _, _, _ = _view_scope(who, snap, acc)
    shid = str(hid)
    if shid not in vis_hosts:
        return None
    h = next((x for x in snap.get("hosts") or [] if isinstance(x, dict) and str(x.get("id")) == shid), None)
    if h is None:
        return None
    ser = h.get("series")
    return {"id": shid, "series": list(ser) if isinstance(ser, list) else [], "generated": snap.get("generated")}


def view_occ(who: Ident, snap: dict | None, days: float = 7, acc: Access | None = None) -> dict:
    """总览时间线占用按需投影（GET /api/overview/occ.json?days=N，#528/#550）：
    days 钳位 [1, 7]，复用 _view_scope 与 clean_occ 同口径投影（管理员仅对公共/算力池/本人主机保留他人项目明细，他人个人共享机与普通用户脱敏）。"""
    try:
        d = float(days)
        if not math.isfinite(d):
            d = 7.0
    except (TypeError, ValueError):
        d = 7.0
    d = max(1.0, min(7.0, d))
    days_out: int | float = int(d) if d == int(d) else round(d, 3)
    if not snap:
        return {"occ": {}, "days": days_out, "generated": None}
    own_projs, vis_hosts, occ_hosts, _, _ = _view_scope(who, snap, acc)
    raw_occ = snap.get("occ")
    keep_others: bool | set[str] = _admin_detail_hosts(who, snap, vis_hosts) if who.role == "admin" else False
    cleaned = clean_occ({k: v for k, v in raw_occ.items() if str(k) in occ_hosts}, own_projs,
                        since=_occ_since(snap, d), keep_others=keep_others) if isinstance(raw_occ, dict) else {}
    return {"occ": cleaned, "days": days_out, "generated": snap.get("generated")}


def _collect_view_projects(out: dict, base: set[str], *, raw_occ: dict | None = None) -> set[str]:
    """收集管理员可见资源视图（hosts / occ（含裁剪前完整 7 天公共/池主机 occ） / sched / pool / regs）中出现的所有项目 ID，供 colors 与 proj_meta 补齐（#550）。"""
    pids = set(base)
    for h in out.get("hosts") or []:
        if not isinstance(h, dict):
            continue
        pids |= _host_projects(h)
        b = h.get("borrow")
        if isinstance(b, dict):
            for p in b.get("for") or []:
                if p:
                    pids.add(str(p))
            for w in b.get("late") or []:
                if isinstance(w, dict) and w.get("project"):
                    pids.add(str(w["project"]))
    for occ_src in (out.get("occ"), raw_occ):
        if isinstance(occ_src, dict):
            for rows in occ_src.values():
                if isinstance(rows, list):
                    for r in rows:
                        if isinstance(r, dict) and r.get("p"):
                            pids.add(str(r["p"]))
    for p in (out.get("sched") or {}).get("projects") or []:
        if isinstance(p, dict) and p.get("id"):
            pids.add(str(p["id"]))
    for x in out.get("regs") or []:
        if isinstance(x, dict):
            for q in x.get("queues") or []:
                if isinstance(q, dict) and q.get("project"):
                    pids.add(str(q["project"]))
    for p in (out.get("pool") or {}).get("pools") or []:
        if isinstance(p, dict):
            for w in (p.get("queue") or {}).get("items") or []:
                if isinstance(w, dict) and w.get("project"):
                    pids.add(str(w["project"]))
    return pids


def _admin_proj_meta(snap: dict, pids: set[str]) -> dict[str, dict]:
    """构造仅下发给管理员的轻量项目元数据 {pid: {title, person}}（零额外磁盘 I/O，普通用户绝不返回，#550）。"""
    if not pids:
        return {}
    snap_projs = {str(p["id"]): p for p in (snap.get("projects") or []) if isinstance(p, dict) and p.get("id")}
    sched_person = {
        str(p["id"]): p["person"]
        for p in ((snap.get("sched") or {}).get("projects") or [])
        if isinstance(p, dict) and p.get("id") and p.get("person")
    }
    users_dict = _read()["users"]
    links = people_of(users_dict)
    meta: dict[str, dict] = {}
    for pid in sorted(pids):
        sp = snap_projs.get(pid)
        title = (sp.get("title") if isinstance(sp, dict) else None) or pid
        person = sched_person.get(pid)
        if not person:
            own_acc = (sp.get("owner") if isinstance(sp, dict) else None) or owner_of(pid)
            if own_acc:
                ak = _key(users_dict, own_acc)
                p_name, p_err = links.get(ak, (None, None)) if ak else (None, None)
                person = p_name if (p_name and not p_err) else own_acc
        meta[pid] = {"title": title, "person": person}
    return meta


def _mark_omitted_cpu_occ(hosts: list[dict], raw_occ: dict, lite_occ: dict) -> None:
    """lite 裁剪 occ 为 48h 后，若某可见主机在 7 天原始 occ 中存在纯 CPU 历史且裁剪后无纯 CPU 条目，
    标记 occ_cpu_omitted=True，防止纯 CPU 主机隐藏时间线入口导致无法触发 7 天按需加载（#528）。"""
    for h in hosts:
        hid = str(h.get("id") or "")
        if not hid:
            continue
        if any(isinstance(x, dict) and not x.get("g") for x in (lite_occ.get(hid) or [])):
            continue
        if any(isinstance(x, dict) and not x.get("g") for x in (raw_occ.get(hid) or [])):
            h["occ_cpu_omitted"] = True


def _ended_view(snap: dict, projects) -> list[dict]:
    """刚结束的临时实例记录（#677，ephemeral.overview_hosts 出）只给看得到它所属项目的人：管理员按 admin_projects，普通用户按本人项目。"""
    return [e for e in snap.get("ephemeral_ended") or [] if isinstance(e, dict) and e.get("project") in projects]


def view(who: Ident, snap: dict, acc: Access | None = None, *, lite: bool = False) -> dict:
    """看的人能看到的全局快照（#17、#211、#236、#442、#479、#528）：
    - lite=False（缺省）：返回完整权限投影（兼容既有单测、file:// 离线导出与 CLI）；
    - lite=True（HTTP /、/overview.json、POST /collect）：剥离 hosts[].series（非空时标 series_omitted=True）、hosts[].status.plan / todo 换成汇总（#603）、
      将 occ 裁剪为近 48 小时（VIEW_LITE_OCC_DAYS=2，附 occ_days=2）、剥离 disk.owners[].units 与 disk.hist
      （标 detail_omitted=True），由 3 个带签名 LRU 与强 ETag/304 的只读按需接口补全。
    - 管理员保留运维管理字段（fleet、disk（仅 ours 按本人/无主项目裁剪）、pool（保留全池架构/成员/权重/主机水位与共享队列统计）、
      hostcheck、server、event_cats、event_kinds、lan、generated、avatars、my_colab），
      日常工作台数据严格按 admin_projects(who) 与可见主机（排除他人个人私有主机与非管理员项目 ephemeral 主机）投影脱敏：
      projects / archived / colors / regs / sched / occ / wake / notices 均收口，剩余公共/池主机经 _clean_host 脱敏他人任务；
      管理员快照严禁写入 access 字段（与 overview_js/app.js 角色切换判定严格对应，避免无限刷新）。
    - 普通用户按白名单取（VIEW_KEYS 原样；主机只留给他看的并经 _clean_host 投影；occ 经 clean_occ 脱敏；
      共享盘经 disk.person_storage；服务器经 _self_fleet；共有池经 pool.summary；调度卡经 _clean_sched）。"""
    if not snap:
        return snap
    from . import ephemeral as EP
    from . import pool as PO
    my_colab = EP.colab_view(who.name)
    av_map = avatars_map(who)
    occ_since = _occ_since(snap, VIEW_LITE_OCC_DAYS) if lite else None
    if who.role == "admin":
        adm_projs, vis_hosts, _, _, hidden = _view_scope(who, snap)
        detail_hosts = _admin_detail_hosts(who, snap, vis_hosts)
        exclude_projs = _admin_private_projects(snap, adm_projs, detail_hosts)
        pool_view = PO.summary(snap.get("pool"), who)

        out = {k: v for k, v in snap.items() if k not in ("access", "host_notices", "notice_groups")}
        if av_map:
            out["avatars"] = av_map
        if my_colab is not None:
            out["my_colab"] = my_colab
        out["hosts"] = [
            _clean_host(h, adm_projs, admin=True, lite=lite,
                        keep_others=(str(h.get("id")) in detail_hosts), exclude_projs=exclude_projs,
                        vis_hosts=vis_hosts)
            for h in snap.get("hosts") or []
            if isinstance(h, dict) and str(h.get("id")) not in hidden
        ]
        if isinstance(snap.get("projects"), list):
            out["projects"] = [_clean_proj_compute(p, hidden=hidden) for p in snap["projects"]
                               if isinstance(p, dict) and p.get("id") in adm_projs]
        if isinstance(snap.get("archived"), list):
            out["archived"] = [a for a in snap["archived"] if isinstance(a, dict) and a.get("id") in adm_projs]
        out["ephemeral_ended"] = _ended_view(snap, adm_projs)
        if isinstance(snap.get("regs"), list):
            out["regs"] = [
                {
                    **x,
                    "queues": None if x.get("queues") is None else (
                        list(x["queues"]) if str(x.get("host")) in detail_hosts
                        else [q for q in x["queues"] if q.get("project") in adm_projs]
                    ),
                }
                for x in snap["regs"]
                if isinstance(x, dict) and str(x.get("host")) not in hidden
            ]
        raw_detail_occ: dict | None = None
        if isinstance(snap.get("occ"), dict):
            raw_detail_occ = {k: v for k, v in snap["occ"].items() if str(k) in detail_hosts}
            out["occ"] = clean_occ({k: v for k, v in snap["occ"].items() if str(k) in vis_hosts}, adm_projs,
                                   since=occ_since, keep_others=detail_hosts)
            if lite:
                out["occ_days"] = VIEW_LITE_OCC_DAYS
                _mark_omitted_cpu_occ(out["hosts"], snap["occ"], out["occ"])
        if "sched" in snap:
            out["sched"] = _clean_sched(snap.get("sched"), adm_projs, keep_others=True,
                                        detail_hosts=detail_hosts, vis_hosts=vis_hosts, snap=snap,
                                        exclude_projs=exclude_projs)
        if "pool" in snap:
            out["pool"] = pool_view
        vis_projs = _collect_view_projects(out, adm_projs, raw_occ=raw_detail_occ)
        if isinstance(snap.get("colors"), dict):
            out["colors"] = {k: v for k, v in snap["colors"].items() if k in vis_projs}
        out["proj_meta"] = _admin_proj_meta(snap, vis_projs)
        users_dict = _read()["users"]
        if users_dict:
            links = people_of(users_dict)
            out["accounts"] = [
                {"name": k, "person": p if (p and not err) else None}
                for k in sorted(users_dict, key=str.lower)
                for p, err in (links.get(k, (None, None)),)
            ]
        if "disk" in snap:
            out["disk"] = _view_disk(who, snap, adm_projs, lite=lite)
        hidden_msgs = {m for hid, ms in (snap.get("host_notices") or {}).items()
                       if str(hid) in hidden for m in (ms or [])}
        # 过滤可见公共/算力池主机上属于他人项目的缺文件任务告警，避免在 notices/notice_groups 泄露他人任务名与路径（#479）
        for h in (snap.get("hosts") or []):
            if not isinstance(h, dict):
                continue
            hlbl = h.get("label") or h.get("id") or ""
            for w in ((h.get("status") or {}).get("waiting") or []):
                if isinstance(w, dict) and w.get("miss") and w.get("name") and w.get("project") and w.get("project") not in adm_projs:
                    hidden_msgs.add(f"{hlbl} 的 {w['name']} {w.get('why') or ''}")
        if isinstance(snap.get("notices"), list):
            out["notices"] = [m for m in snap["notices"] if m not in hidden_msgs]
        out.pop("notice_groups", None)
        out.pop("host_notices", None)
        out.pop("host_active_projects", None)
        out.pop("user_notices", None)
        out.pop("user_notice_groups", None)
        if isinstance(snap.get("wake"), list):
            out["wake"] = _clean_admin_wake(snap["wake"], adm_projs, hidden)
        return out
    _, _, _, acc, _ = _view_scope(who, snap, acc)
    assert acc is not None
    person, _ = person_of(who.name)
    try:
        u_pools = PO.user_pools(who)
        my_pool_ids = set(u_pools)
        my_pools = sorted(p["host_id"] for p in u_pools.values() if p.get("hosts"))
        pool_view = PO.summary(snap.get("pool"), who, acc)
    except ConfigError:
        my_pool_ids, my_pools, pool_view = set(), [], None
    out = {k: snap[k] for k in VIEW_KEYS if k in snap}
    out.update(notices=[], wake=[], hostcheck=None,
               event_cats=[c for c in snap.get("event_cats") or EVENT_CATS if c[0] not in FLEET_CATS],
               access={"own": sorted(acc.projects), "hosts": sorted(acc.allowed), "pools": my_pools})
    out["hosts"] = [_clean_host(h, acc.projects, lite=lite, vis_hosts=acc.hosts, vis_pools=my_pool_ids) for h in snap.get("hosts") or [] if h.get("id") in acc.hosts]
    out["projects"] = [_clean_proj_compute(p, acc=acc, my_pools=my_pool_ids) for p in snap.get("projects") or [] if p.get("id") in acc.projects]
    out["archived"] = [a for a in snap.get("archived") or [] if a.get("id") in acc.projects]
    out["ephemeral_ended"] = _ended_view(snap, acc.projects)
    out["colors"] = {k: v for k, v in (snap.get("colors") or {}).items() if k in acc.projects}
    out["regs"] = [{**x, "queues": None if x.get("queues") is None else [q for q in x["queues"] if q.get("project") in acc.projects]}
                   for x in snap.get("regs") or [] if x.get("host") in acc.hosts or any(q.get("project") in acc.projects for q in x.get("queues") or [])]
    occ = snap.get("occ")
    if isinstance(occ, dict):
        out["occ"] = clean_occ({k: v for k, v in occ.items() if str(k) in acc.hosts}, acc.projects, since=occ_since)
        if lite:
            out["occ_days"] = VIEW_LITE_OCC_DAYS
            _mark_omitted_cpu_occ(out["hosts"], occ, out["occ"])
    else:
        out["occ"] = {}
    sv = snap.get("server")
    out["server"] = {"role": sv.get("role"), "say": STANDBY_SAY if sv.get("role") == "standby" else ""} if isinstance(sv, dict) else None
    if isinstance(snap.get("sched"), dict):
        out["sched"] = _clean_sched(snap.get("sched"), acc.projects)
    out["disk"] = _view_disk(who, snap, acc.projects, acc=acc, person=person, lite=lite)
    out["fleet"] = _self_fleet(snap.get("fleet"), person, snap, acc)
    out["pool"] = pool_view
    if av_map:
        out["avatars"] = av_map
    if my_colab is not None:
        out["my_colab"] = my_colab
    return out


def visible_ephemeral(who: Ident | None, snap: dict | None, project: str | None = None) -> list[dict]:
    """返回当前用户可见的在线临时实例快照条目（唯一实现，#690 U9 / S4）：
    - who is None：返回全部在线临时实例；
    - 管理员：仅返回所属项目在 admin_projects(who) 内的在线临时实例；
    - 普通用户：仅返回所属项目在 access(who).projects 内的在线临时实例；
    - 传了 project 时进一步限定为该项目的在线临时实例。"""
    raw = (snap or {}).get("hosts") or []
    ephs = [e for e in raw if isinstance(e, dict) and e.get("id") and CP.caps_of_entry(e).source == "ephemeral"]
    if not ephs:
        return []
    if who is not None:
        projs = admin_projects(who) if who.role == "admin" else access(who).projects
        ephs = [e for e in ephs if e.get("project") in projs]
    if project:
        ephs = [e for e in ephs if e.get("project") == project]
    return ephs


def check_host_feature(hid: str, feature: str, *, who: Ident | None = None, snap: dict | None = None) -> str | None:
    """检查目标主机是否支持能力 feature（唯一实现，#690 U9）：
    - 仅当目标不在 hosts.toml 但在快照中为当前用户可见的在线临时实例，或已在 hosts.toml 中时，
      经 caps.supports(caps, feature, runtime=...) 返回自然中文不支持原因；
    - 支持或目标未知/无权查看时返回 None（交由原有不存在/权限逻辑处理，绝不泄露他人临时实例）。"""
    sid = str(hid or "").strip()
    if not sid:
        return None
    snap = snapshot() if snap is None else snap
    cfg_host = next((h for h in all_hosts() if str(h.get("id")) == sid), None)
    if cfg_host is not None:
        se = next((e for e in (snap or {}).get("hosts") or [] if isinstance(e, dict) and str(e.get("id")) == sid), None)
        ok, why = CP.supports(CP.host_caps(cfg_host), feature, runtime=CP.host_runtime(se))
        return None if ok else why
    eph = next((e for e in visible_ephemeral(who, snap) if str(e.get("id")) == sid), None)
    if eph is not None:
        ok, why = CP.supports(CP.caps_of_entry(eph), feature, runtime=CP.host_runtime(eph))
        return None if ok else why
    return None

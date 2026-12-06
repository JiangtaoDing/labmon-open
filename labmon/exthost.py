"""外部主机（外租 Linux / WSL2 / 本机 Mac 等独立主机）的配置、密钥与连通性管理（唯一实现，#114）。

REST API（/api/hosts/external*）、CLI（labmon host add/edit/test/rm/key）与工作台右侧抽屉共用本模块：
- 统一落盘 ~/.config/labmon/hosts.toml（过 HOSTS_LOCK + lease.need）；
- 零私钥上传路线：看板按 (owner, host_id) 在 LABMON_SECRETS/ssh_keys/ 下生成专用 Ed25519 密钥对，
  接口仅回显公钥、指纹与一行 authorized_keys 授权命令，绝不接受或回显私钥；
- 多用户安全边界：
  * 普通用户仅可自助增删改查本人名下私有外部机（上限 users.USER_EXT_HOSTS = 3 台），强制 standalone=true、
    share="private"、ssh_key="managed"、owner=who.name、users=[who.name]，对其他普通用户完全不可见；
  * 严禁普通用户使用 ssh=""（本机直连）、ssh_key="system"（宿主机默认密钥）、回环/链路本地/未指定/组播地址，
    以及与现有 SCM 主机、组内服务器或本机看板入口重叠的 (host, port)；
  * 删机同步检查在跑/排队任务（非 force 拒绝）、销毁专用私钥、断开 ControlMaster 与清理独立 known_hosts。
"""
from __future__ import annotations

import ipaddress
import json
import re
import shlex
import socket
import subprocess

from . import agent as AG
from . import caps as CP
from . import fleet as F
from . import lan
from . import lease as LS
from . import platform as PF
from . import records as RC
from . import users as U
from .config import (
    DISK_STOP_GB, DISK_WARN_GB, HOSTS_LOCK, LABEL_MAX, PLATFORM_KINDS,
    STANDALONE_DATA_ROOT, TRANSPORT_MODES, ConfigError, add_host, check_user_root_prefix,
    edit_host, fmt_time, host_defaults, host_kind, host_owner, host_platform, host_shared_users,
    host_ssh_key, host_transport, host_users, is_personal_host, parse_time, remove_host,
    server as server_conf, shell_path, user_hosts,
)
from .state import snapshot
from .worker.pure import is_wsl_mnt, norm_path, path_parts, wsl_mnt_warn

HOST_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
RESERVED_IDS = frozenset({"pool", "new", "all", "local-reserved", "candidates"})
SSH_TARGET_RE = re.compile(r"^(?:([A-Za-z0-9._][A-Za-z0-9._-]{0,63})@)?([A-Za-z0-9._][A-Za-z0-9._-]{0,252}|\[[0-9A-Fa-f:.]+\])$")
PYTHON_RE = re.compile(r"^[A-Za-z0-9._/~@-]+$")
WIN_PYTHON_RE = re.compile(r"^[A-Za-z]:[\\/][A-Za-z0-9._/\\@-]*[A-Za-z0-9._@-]$")
_WIN_ABS_PATH_RE = re.compile(r"^[A-Za-z]:[\\/]")
_WIN_BAD_CHARS = frozenset('<>:"|?*')
FORBIDDEN_KEY_FIELDS = frozenset({"private_key", "ssh_private_key", "identity_file", "key_pem", "pem", "key_content", "key_file"})
EXT_PLATFORM_KINDS = tuple(k for k in PLATFORM_KINDS if k != "scm")
TEST_TIMEOUT_S = 15

# 只读连通性探测脚本：返回一行 JSON（os、is_wsl、py、gpus、data_root、free_gb、writable）
_TEST_PY = (
    "import json,os,platform,shutil,subprocess,sys;"
    "dr=os.path.expanduser(sys.argv[1]);"
    "os.makedirs(dr,exist_ok=True);"
    "st=os.statvfs(dr);"
    "free_gb=round(st.f_bavail*st.f_frsize/(1024**3),1);"
    "wr=os.access(dr,os.W_OK);"
    "rel=platform.release().lower();"
    "is_wsl=('microsoft' in rel or 'wsl' in rel);"
    "gpus=[];"
    "nvs=shutil.which('nvidia-smi');"
    "\ntry:\n"
    " if nvs:\n"
    "  out=subprocess.check_output([nvs,'--query-gpu=name,memory.total','--format=csv,noheader'],text=True,timeout=6)\n"
    "  gpus=[x.strip() for x in out.splitlines() if x.strip()]\n"
    " elif sys.platform=='darwin' and platform.machine()=='arm64':\n"
    "  gpus=['Apple Silicon (MPS)']\n"
    "except Exception:\n pass\n"
    "print(json.dumps({'os':platform.system(),'release':platform.release(),'arch':platform.machine(),"
    "'is_wsl':is_wsl,'py':'.'.join(map(str,sys.version_info[:3])),'gpus':gpus,'data_root':dr,'free_gb':free_gb,'writable':wr}))"
)


def _reject_private_key_upload(data: dict) -> None:
    """零私钥上传红线：拒绝请求体携带任何私钥内容或宿主机私钥路径字段。"""
    hit = sorted(k for k in data if k in FORBIDDEN_KEY_FIELDS and data.get(k) not in (None, "", False))
    if hit:
        raise U.Denied(400, f"仅支持零私钥上传（看板自动生成专用公钥），拒绝字段：{'、'.join(hit)}")
    km = data.get("ssh_key") or data.get("key_mode")
    if isinstance(km, str) and km.strip().lower() == "uploaded":
        raise U.Denied(400, "看板只走零私钥上传路线，不支持上传私钥（请使用 managed 自动生成专用公钥）")


def _clean_host(host: str) -> str:
    return host.strip().strip("[]").lower().rstrip(".")


def parse_ssh_target(ssh: str) -> tuple[str | None, str]:
    """解析 [user@]host，拒绝前导 -（防 SSH 选项注入）、空白与控制符；返回 (user, clean_host)。"""
    s = str(ssh or "").strip()
    m = SSH_TARGET_RE.fullmatch(s)
    if not m:
        raise U.Denied(400, f"SSH 地址格式不对：{ssh!r}（写法如 user@203.0.113.10 或 user@gpu.example.com，不能含空格或以 - 开头）")
    user, host = m.group(1), m.group(2)
    clean = _clean_host(host)
    if not clean or clean.startswith("-"):
        raise U.Denied(400, f"SSH 主机名不合法：{ssh!r}")
    return user, clean


def _bad_ip(addr: str) -> str | None:
    """检查 IP 是否属于禁止普通用户探测的回环/链路本地/未指定/组播段；安全返回 None，否则返回原因。"""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return None
    if ip.is_loopback:
        return f"禁止指向回环地址（{addr}）"
    if ip.is_link_local:
        return f"禁止指向链路本地地址（{addr}）"
    if ip.is_unspecified:
        return f"禁止指向未指定地址（{addr}）"
    if ip.is_multicast:
        return f"禁止指向组播地址（{addr}）"
    return None


def _existing_endpoints(exclude_id: str | None = None) -> set[tuple[str, int]]:
    """已有 [[hosts]] 与 [[fleet.servers]] 占用的 (clean_host, port) 集合（用于防撞机接管）。"""
    out: set[tuple[str, int]] = set()
    for h in user_hosts():
        hid = str(h.get("id") or "")
        if exclude_id is not None and hid == exclude_id:
            continue
        if CP.host_caps(h).link == "agent":
            continue
        raw_ssh = str(h.get("ssh") or "").strip()
        if raw_ssh:
            host = _clean_host(raw_ssh.rsplit("@", 1)[-1])
            out.add((host, int(h.get("port") or 22)))
        else:
            out.add(("", 0))
    try:
        fcfg = F.conf()
    except ConfigError:
        fcfg = None
    for s in (fcfg or {}).get("servers") or []:
        raw_ssh = str(s.get("ssh") or "").strip()
        if raw_ssh:
            host = _clean_host(raw_ssh.rsplit("@", 1)[-1])
            out.add((host, int(s.get("port") or 22)))
    return out


def validate_target(ssh: str | None, port, *, is_admin: bool, exclude_id: str | None = None) -> tuple[str, int]:
    """校验外部机 SSH 目标与端口（防 SSRF / 选项注入 / 撞机接管）：
    - port 须为 1..65535 的整数（ssh="" 本机直连时固定 22）；
    - 普通用户严禁 ssh=""（本机直连）、回环/链路本地/未指定/组播地址（含 DNS 解析结果）；
    - 严禁与现有主机或组内服务器使用相同 (host, port)。返回标准化后的 (ssh, port)。"""
    raw_ssh = "" if ssh is None else str(ssh).strip()
    if not raw_ssh:
        if not is_admin:
            raise U.Denied(403, "普通用户不能添加本机直连主机（ssh 不能为空）")
        if ("", 0) in _existing_endpoints(exclude_id):
            raise U.Denied(409, "主机清单里已经有一台本机直连主机（ssh 为空）")
        return "", 22
    if isinstance(port, bool) or port is None or port == "":
        p = 22
    else:
        try:
            p = int(port)
        except (TypeError, ValueError):
            raise U.Denied(400, f"端口要写 1–65535 的整数，写的是 {port!r}") from None
    if not (1 <= p <= 65535):
        raise U.Denied(400, f"端口要在 1–65535 之间，写的是 {p}")
    user, clean = parse_ssh_target(raw_ssh)
    if not is_admin:
        if clean in ("localhost", "ip6-localhost") or clean.endswith(".localhost"):
            raise U.Denied(403, f"普通用户不能指向本机地址（{clean}）")
        if why := _bad_ip(clean):
            raise U.Denied(403, f"普通用户外部主机地址被拒绝：{why}")
        try:
            lan_bind = _clean_host(server_conf().get("lan_bind") or "")
        except ConfigError:
            lan_bind = ""
        if lan_bind and lan_bind not in ("0.0.0.0", "127.0.0.1") and clean == lan_bind:
            raise U.Denied(403, "普通用户不能把外部主机指向看板宿主机地址")
        # 若非字面 IP，尝试解析一次以拦截指向回环/链路本地的域名（离线 DNS 无法解析时不误拦）
        try:
            ipaddress.ip_address(clean)
        except ValueError:
            try:
                infos = socket.getaddrinfo(clean, p, type=socket.SOCK_STREAM)
            except OSError:
                infos = []
            for info in infos:
                addr = info[4][0]
                if why := _bad_ip(addr):
                    raise U.Denied(403, f"域名 {clean} 解析到受限地址（{addr}）：{why}")
    if (clean, p) in _existing_endpoints(exclude_id):
        raise U.Denied(409, f"目标 {clean}:{p} 与已有主机或组内服务器冲突：请核对地址与端口")
    norm_ssh = f"{user}@{clean}" if user else clean
    return norm_ssh, p


def _norm_num(data: dict, key: str, what: str, *, lo: float = 0.0, hi: float = 1e6, allow_zero: bool = False):
    v = data.get(key)
    if v is None or v == "":
        return None
    if isinstance(v, bool):
        raise U.Denied(400, f"{what}要填数字")
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise U.Denied(400, f"{what}要填数字，写的是 {v!r}") from None
    if (x < lo if allow_zero else x <= lo) or x > hi:
        raise U.Denied(400, f"{what}范围不对：{v!r}")
    return int(x) if x.is_integer() else round(x, 2)


def _norm_path(raw, what: str, *, allow_win: bool = False) -> str | None:
    if raw is None or str(raw).strip() == "":
        return None
    s = str(raw).strip()
    if any(ord(c) < 32 or c == "\x7f" for c in s):
        raise U.Denied(400, f"{what}不能包含换行或控制字符：{raw!r}")
    if _WIN_ABS_PATH_RE.match(s):
        if not allow_win:
            raise U.Denied(400, f"{what}必须是绝对路径或以 ~/ 开头（SSH 主机不支持 Windows 盘符路径）：{raw!r}")
        if any(c in _WIN_BAD_CHARS for c in s[2:]):
            raise U.Denied(400, f"{what}包含非法字符：{raw!r}")
        if ".." in path_parts(s):
            raise U.Denied(400, f"{what}不能包含 ..：{raw!r}")
        return norm_path(s)
    if not (s.startswith("/") or s == "~" or s.startswith("~/")):
        hint = "或 Windows 盘符绝对路径（如 D:/labmon-work）" if allow_win else ""
        raise U.Denied(400, f"{what}必须是绝对路径、以 ~/ 开头{hint}（不能含换行）：{raw!r}")
    if ".." in path_parts(s):
        raise U.Denied(400, f"{what}不能包含 ..：{raw!r}")
    return norm_path(s)


def _norm_python(raw, *, allow_win: bool = False) -> str | None:
    if raw is None or str(raw).strip() == "":
        return None
    s = str(raw).strip()
    if PYTHON_RE.fullmatch(s):
        return s
    if allow_win and WIN_PYTHON_RE.fullmatch(s):
        if ".." in path_parts(s):
            raise U.Denied(400, f"python 路径不能包含 ..：{raw!r}")
        return norm_path(s)
    raise U.Denied(400, f"python 路径格式不对：{raw!r}")


def _norm_lease(raw) -> str | None:
    if raw is None or str(raw).strip() == "":
        return None
    ts = parse_time(str(raw).strip(), future=True, rel=True)
    if ts is None:
        raise U.Denied(400, f"到期时间看不懂：{raw!r}（用 YYYY-MM-DD HH:MM 或 MM-DD HH:MM）")
    return fmt_time(ts, year=True)


def _norm_bool_flag(data: dict, key: str, *, default: bool = False) -> bool:
    if key not in data:
        return default
    raw = data.get(key)
    if raw is None or raw == "":
        return False
    if isinstance(raw, bool):
        return raw
    raise U.Denied(400, f"{key} 必须是布尔值（true 或 false）")


def _norm_users_field(raw_u, owner: str | None) -> list[str] | None:
    """校验并规范化外部主机 users 字段（机主共享与管理员公共固定机共用，唯一实现，#481）：
    - 支持 None、逗号分隔字符串（兼容中文逗号）或账号名列表；
    - 每个候选账号须存在于账号库并规范化为账号库大小写（允许管理员与普通用户作为共享对象）；
    - 个人主机（owner 非空）：自动保留机主本人在首位并剔除重复（含机主自身时不重复；传空串/空列表即清空共享只留 [owner]）；
    - 公共固定机（owner 为空）：返回规范化去重列表，空列表返回 None。"""
    if raw_u is None:
        items: list[str] = []
    elif isinstance(raw_u, str):
        items = [x.strip() for x in raw_u.replace("，", ",").split(",") if x.strip()]
    elif isinstance(raw_u, list):
        items = [str(x).strip() for x in raw_u if str(x or "").strip()]
    else:
        raise U.Denied(400, "users 要是账号名列表")
    out: list[str] = []
    seen: set[str] = set()
    if owner:
        out.append(owner)
        seen.add(owner.lower())
    for x in items:
        acc = U.account(x)
        if not acc:
            raise U.Denied(400, f"授权账号 {x} 不存在")
        nm = acc["name"]
        low = nm.lower()
        if low not in seen:
            out.append(nm)
            seen.add(low)
    if owner:
        return out
    return out or None


def _norm_fields(data: dict, who: U.Ident, *, existing: dict | None = None) -> dict:
    """校验并规范化外部主机字段（新增与修改共用）。"""
    _reject_private_key_upload(data)
    is_admin = who.role == "admin"
    hid = str(existing["id"]) if existing else str(data.get("id") or "").strip().lower()
    if not existing:
        if not HOST_ID_RE.fullmatch(hid) or hid in RESERVED_IDS:
            raise U.Denied(400, "主机 id 要由小写字母、数字、- 或 _ 组成（1–32 位，字母或数字开头，不能用保留词）")

    tr_in = data.get("transport") if "transport" in data else (host_transport(existing) if existing else "ssh")
    tr = str(tr_in or "ssh").strip().lower()
    if tr not in TRANSPORT_MODES:
        raise U.Denied(400, f"transport 只能选 {' / '.join(TRANSPORT_MODES)}，写的是 {tr_in!r}")

    if tr == "agent":
        ssh, port = "", 22
    else:
        ssh_in = data["ssh"] if "ssh" in data else (existing.get("ssh") if existing else "")
        port_in = data["port"] if "port" in data else (existing.get("port", 22) if existing else 22)
        ssh, port = validate_target(ssh_in, port_in, is_admin=is_admin, exclude_id=hid if existing else None)

    pk_in = data.get("platform_kind") if "platform_kind" in data else (host_platform(existing) if existing else None)
    if pk_in is None or pk_in == "":
        pk = "other" if data.get("lease_until") else "none"
    else:
        pk = str(pk_in).strip().lower()
        if pk not in EXT_PLATFORM_KINDS:
            raise U.Denied(400, f"外部主机 platform_kind 只能选 {' / '.join(EXT_PLATFORM_KINDS)}，写的是 {pk_in!r}")

    share_in = data.get("share")
    if share_in is not None and share_in != "":
        sh = str(share_in).strip().lower()
        if sh != "private":
            raise U.Denied(403 if not is_admin else 400, "独立外部主机目前只支持 private（私有）模式")
    sh = "private"

    if tr == "agent":
        ssh_key = None
    else:
        key_in = data.get("ssh_key") if "ssh_key" in data else data.get("key_mode")
        if key_in == "generate":
            key_in = "managed"
        if not ssh:
            ssh_key = "system"
        elif key_in is None or key_in == "":
            ssh_key = host_ssh_key(existing) if existing and existing.get("ssh") else "managed"
        else:
            ssh_key = str(key_in).strip().lower()
            if ssh_key not in ("managed", "system"):
                raise U.Denied(400, f"ssh_key 只能是 managed（看板专用密钥）或 system（宿主机默认密钥），写的是 {key_in!r}")
    # 确定最终字段后统一执行普通用户权限边界校验（覆盖继承自已有配置的值，防止省略 ssh_key 继承 system 绕过）
    if not is_admin:
        if tr != "agent":
            if not ssh:
                raise U.Denied(403, "普通用户只能添加远端 SSH 或出站 Agent 外部主机，不能将 ssh 留空")
            if ssh_key != "managed":
                raise U.Denied(403, "普通用户只能使用看板生成的专用密钥（managed），不能修改使用宿主机默认密钥（system）的主机")
        if sh != "private":
            raise U.Denied(403, "普通用户外部主机强制为私有模式（private）")

    if not is_admin:
        owner = who.name
        if "users" in data:
            users = _norm_users_field(data.get("users"), owner)
        elif existing and isinstance(existing.get("users"), list):
            cur_u = [str(x).strip() for x in existing["users"] if str(x).strip()]
            if not any(x.lower() == who.name.lower() for x in cur_u):
                cur_u.insert(0, who.name)
            users = cur_u
        else:
            users = [who.name]
    else:
        if "owner" in data:
            o = str(data.get("owner") or "").strip()
            if o:
                acc = U.account(o)
                if not acc:
                    raise U.Denied(400, f"归属账号 {o} 不存在")
                owner = acc["name"]
            else:
                owner = None
        else:
            owner = existing.get("owner") if existing else None
        if "users" in data:
            users = _norm_users_field(data.get("users"), owner)
        elif existing:
            # 管理员修改或清空 owner 且未显式传 users 时，按新 owner 同步重置授权（清空 owner 收回管理员名下后原用户不再可见）
            if "owner" in data and (existing.get("owner") or "") != (owner or ""):
                users = [owner] if owner else None
            else:
                users = existing.get("users")
        else:
            users = [owner] if owner else None

    label_in = data["label"] if "label" in data else (existing.get("label") if existing else hid)
    label = str(label_in or "").strip() or hid
    if len(label) > LABEL_MAX:
        raise U.Denied(400, f"显示名最多 {LABEL_MAX} 个字")

    win_ok = tr == "agent"
    raw_dr = data["data_root"] if "data_root" in data else (existing.get("data_root") if existing else None)
    raw_py = data["python"] if "python" in data else (existing.get("python") if existing else None)
    data_root = _norm_path(raw_dr, "data_root", allow_win=win_ok)
    python = _norm_python(raw_py, allow_win=win_ok)
    lease_until = _norm_lease(data["lease_until"]) if "lease_until" in data else (existing.get("lease_until") if existing else None)

    warn_gb = _norm_num(data, "disk_warn_gb", "磁盘预警线", lo=0, hi=100000, allow_zero=True) if "disk_warn_gb" in data else (existing.get("disk_warn_gb") if existing else None)
    stop_gb = _norm_num(data, "disk_stop_gb", "磁盘停止线", lo=0, hi=100000, allow_zero=True) if "disk_stop_gb" in data else (existing.get("disk_stop_gb") if existing else None)
    quota_gb = _norm_num(data, "disk_quota_gb", "磁盘软配额", lo=0, hi=100000) if "disk_quota_gb" in data else (existing.get("disk_quota_gb") if existing else None)
    cpu_quota = _norm_num(data, "cpu_quota", "CPU 核数配额", lo=0, hi=4096) if "cpu_quota" in data else (existing.get("cpu_quota") if existing else None)
    mem_quota_gb = _norm_num(data, "mem_quota_gb", "内存上限", lo=0, hi=65536) if "mem_quota_gb" in data else (existing.get("mem_quota_gb") if existing else None)
    vram_quota_gb = _norm_num(data, "vram_quota_gb", "单卡显存上限", lo=0, hi=4096) if "vram_quota_gb" in data else (existing.get("vram_quota_gb") if existing else None)
    mps_vram_gb = _norm_num(data, "mps_vram_gb", "Apple Silicon 显存上限", lo=0, hi=4096) if "mps_vram_gb" in data else (existing.get("mps_vram_gb") if existing else None)
    allow_shared_gpu = _norm_bool_flag(
        data, "allow_shared_gpu",
        default=bool(existing.get("allow_shared_gpu")) if existing else False,
    )
    is_personal = is_personal_host({"standalone": True, "owner": owner})
    if "allow_outside_root" in data:
        allow_outside_root = _norm_bool_flag(data, "allow_outside_root")
    elif existing:
        was_personal = is_personal_host(existing)
        # 管理员将原个人独立主机改为公共固定独立主机（清空 owner）且未显式开启时，自动复位为关闭
        allow_outside_root = False if (was_personal and not is_personal) else bool(existing.get("allow_outside_root"))
    else:
        allow_outside_root = False
    if allow_outside_root and not is_admin and not is_personal:
        raise U.Denied(403, "公共固定独立主机默认关闭 allow_outside_root，仅管理员可配置")

    if is_admin and "user_root_prefix" in data:
        raw_urp = data.get("user_root_prefix")
        if raw_urp is None or (isinstance(raw_urp, str) and not raw_urp.strip()):
            user_root_prefix = None
        else:
            try:
                user_root_prefix = check_user_root_prefix(raw_urp, f"主机 {hid} 的", allow_tilde=True)
            except ConfigError as e:
                raise U.Denied(400, str(e)) from e
    else:
        user_root_prefix = existing.get("user_root_prefix") if existing else None

    eff_warn = DISK_WARN_GB if warn_gb is None else warn_gb
    eff_stop = DISK_STOP_GB if stop_gb is None else stop_gb
    if eff_stop > 0 and eff_warn > 0 and eff_stop >= eff_warn:
        raise U.Denied(400, f"磁盘停止线（{eff_stop} GiB）要小于预警线（{eff_warn} GiB）")

    if "worker" in data:
        raw_wk = data.get("worker")
        if raw_wk is None or str(raw_wk).strip() == "":
            worker_mode = "auto" if tr == "agent" else None
        else:
            worker_mode = str(raw_wk).strip().lower()
            if worker_mode not in ("auto", "manual"):
                raise U.Denied(400, f"worker 只能写 auto 或 manual，写的是 {raw_wk!r}")
    elif existing and existing.get("worker"):
        worker_mode = existing.get("worker")
    elif tr == "agent":
        worker_mode = "auto"
    else:
        worker_mode = None

    return {
        "id": hid,
        "label": label,
        "transport": "agent" if tr == "agent" else None,
        "worker": worker_mode,
        "ssh": ssh if tr != "agent" else None,
        "port": port if tr != "agent" else None,
        "platform_kind": pk,
        "standalone": True,
        "share": sh,
        "ssh_key": ssh_key if (tr != "agent" and ssh) else None,
        "owner": owner,
        "users": users or None,
        "user_root_prefix": user_root_prefix,
        "data_root": data_root or STANDALONE_DATA_ROOT,
        "python": python,
        "lease_until": lease_until,
        "disk_warn_gb": warn_gb,
        "disk_stop_gb": stop_gb,
        "disk_quota_gb": quota_gb,
        "cpu_quota": cpu_quota,
        "mem_quota_gb": mem_quota_gb,
        "vram_quota_gb": vram_quota_gb,
        "mps_vram_gb": mps_vram_gb,
        "allow_shared_gpu": True if allow_shared_gpu else None,
        "allow_outside_root": True if allow_outside_root else None,
    }


def _host_view(h: dict, key_info: dict | None = None) -> dict:
    """对外返回的脱敏主机对象（绝不含私钥路径、私钥原文或 Agent 令牌原文）。"""
    d = host_defaults(h)
    tr = host_transport(d)
    info = key_info
    if tr != "agent" and info is None and d.get("ssh") and host_ssh_key(d) == "managed":
        try:
            info = PF.ssh_key_info(d.get("owner"), d["id"])
        except PF.PlatformError:
            info = None
    out = {
        "id": d["id"],
        "label": d.get("label") or d["id"],
        "transport": tr,
        "ssh": "" if tr == "agent" else (d.get("ssh") or ""),
        "port": d.get("port", 22),
        "platform_kind": d["platform_kind"],
        "standalone": True,
        "host_kind": host_kind(d),
        "shared_count": len(host_shared_users(d)),
        "share": d["share"],
        "ssh_key": None if tr == "agent" else d["ssh_key"],
        "owner": d.get("owner"),
        "users": d.get("users") or [],
        "user_root_prefix": d.get("user_root_prefix"),
        "data_root": d["data_root"],
        "worker_home": d["worker_home"],
        "local_dir": d.get("local_dir"),
        "python": d.get("python", "python3"),
        "lease_until": d.get("lease_until"),
        "disk_warn_gb": d.get("disk_warn_gb"),
        "disk_stop_gb": d.get("disk_stop_gb"),
        "disk_quota_gb": d.get("disk_quota_gb"),
        "cpu_quota": d.get("cpu_quota"),
        "mem_quota_gb": d.get("mem_quota_gb"),
        "vram_quota_gb": d.get("vram_quota_gb"),
        "mps_vram_gb": d.get("mps_vram_gb"),
        "allow_shared_gpu": bool(d.get("allow_shared_gpu")),
        "allow_outside_root": bool(d.get("allow_outside_root")),
        "ssh_key_fp": info.get("fingerprint") if info else None,
    }
    if tr == "agent":
        out["agent"] = AG.host_runtime_view(d["id"])
    return out


def _user_ext_count(username: str) -> int:
    low = username.strip().lower()
    return sum(1 for h in user_hosts() if U.is_external_host(h) and (str(h.get("owner") or "").strip().lower() == low))


def add_external(data: dict, who: U.Ident, *, base_url: str | None = None) -> dict:
    """新增外部主机（过 lease.need 与 HOSTS_LOCK）；SSH 托管模式生成专用 Ed25519 公钥，Agent 模式颁发绑定单台主机的受限令牌。"""
    LS.need()
    with HOSTS_LOCK:
        if who.role != "admin":
            n = _user_ext_count(who.name)
            if n >= U.USER_EXT_HOSTS:
                raise U.Denied(409, f"你名下已有 {n} 台外部主机（上限 {U.USER_EXT_HOSTS} 台）：删掉不用的再加")
        entry = _norm_fields(data, who)
        hid = entry["id"]
        is_ag = entry.get("transport") == "agent"
        created_key = False
        key_info = None
        agent_tok = None
        agent_tok_info = None
        if not is_ag and entry.get("ssh") and entry.get("ssh_key") == "managed":
            try:
                had = PF.ssh_key_info(entry.get("owner"), hid) is not None
                key_info = PF.ensure_ssh_key(entry.get("owner"), hid)
                created_key = not had
            except PF.PlatformError as e:
                raise U.Denied(409, str(e)) from e
        try:
            where = "出站 Agent" if is_ag else f"{entry.get('ssh') or '本机'}:{entry.get('port') or 22}"
            add_host(entry, f"{who.name} 添加了外部主机 {hid}（{where}）")
        except ConfigError as e:
            if created_key:
                PF.del_ssh_key(entry.get("owner"), hid)
            raise U.Denied(409, str(e)) from e
        if is_ag:
            agent_tok, agent_tok_info = AG.issue_token(hid, who.name)
    out = {
        "host": _host_view(entry, key_info),
        "pubkey": key_info["pubkey"] if key_info else None,
        "fingerprint": key_info["fingerprint"] if key_info else None,
        "auth_cmd": key_info["auth_cmd"] if key_info else None,
        "msg": (
            f"已添加出站 Agent 主机 {hid}；请保存一次性主机令牌并在目标机运行启动命令"
            if is_ag else
            f"已添加外部主机 {hid}" + ("；请复制授权命令到目标机执行后再点「测试连通」" if key_info else "")
        ),
    }
    if is_ag:
        out["agent_token"] = agent_tok
        out["agent_token_info"] = agent_tok_info
        out["agent_guide"] = AG.start_guide(hid, token=agent_tok, base_url=base_url)
    return out


def _host_projects_snapshot(hid: str, snap: dict | None = None) -> dict[str, dict]:
    """从全局快照中统计主机 hid 上各项目的在跑任务与排队/已登记队列（唯一实现，#481）：
    返回 {project_id: {"running": [job_dict, ...], "queued": int, "registered": bool}}。"""
    s = snapshot() if snap is None else snap
    if not isinstance(s, dict):
        return {}
    he = next((x for x in s.get("hosts") or [] if isinstance(x, dict) and str(x.get("id")) == str(hid)), None)
    st = (he or {}).get("status") if isinstance((he or {}).get("status"), dict) else {}
    by_proj: dict[str, dict] = {}

    def _slot(pid: str) -> dict:
        return by_proj.setdefault(pid, {"running": [], "run_names": set(), "pend_names": set(), "registered": False})

    for j in st.get("running") or []:
        if isinstance(j, dict) and j.get("project") and not j.get("other"):
            p = str(j["project"])
            sl = _slot(p)
            sl["running"].append(j)
            if j.get("name"):
                sl["run_names"].add(str(j["name"]))
    for w in st.get("waiting") or []:
        if isinstance(w, dict) and w.get("project") and not w.get("other"):
            sl = _slot(str(w["project"]))
            nm = str(w.get("name") or "")
            if nm:
                sl["pend_names"].add(nm)
            else:
                sl["registered"] = True
    for td in st.get("todo") or []:
        if isinstance(td, dict) and td.get("project"):
            sl = _slot(str(td["project"]))
            for nm in td.get("jobs") or []:
                if nm:
                    sl["pend_names"].add(str(nm))
    for q in st.get("queues") or []:
        if isinstance(q, dict) and q.get("project"):
            _slot(str(q["project"]))["registered"] = True
    for r in s.get("regs") or []:
        if isinstance(r, dict) and str(r.get("host")) == str(hid):
            for q in r.get("queues") or []:
                if isinstance(q, dict) and q.get("project"):
                    _slot(str(q["project"]))["registered"] = True

    out: dict[str, dict] = {}
    for pid, sl in by_proj.items():
        queued = len(sl["pend_names"] - sl["run_names"])
        out[pid] = {
            "running": sl["running"],
            "queued": queued,
            "registered": bool(sl["registered"]),
        }
    return out


def host_user_activity(hid: str, snap: dict | None = None) -> dict[str, dict[str, int]]:
    """按账号汇总主机 hid 上的在跑任务与排队/队列纯数字计数（零项目名/任务名泄露，唯一实现，#481）：
    仅供 GET /api/hosts 面向主机管理人返回，驱动撤回共享前的轻量确认提示。"""
    by_proj = _host_projects_snapshot(hid, snap=snap)
    out: dict[str, dict[str, int]] = {}
    for pid, info in by_proj.items():
        owner = U.owner_of(pid)
        if not owner:
            continue
        cur = out.setdefault(owner, {"running": 0, "queued": 0, "queues": 0})
        cur["running"] += len(info["running"])
        cur["queued"] += int(info["queued"])
        if info["registered"]:
            cur["queues"] += 1
    return {k: v for k, v in out.items() if v["running"] or v["queued"] or v["queues"]}


def _handle_revoked_users(hid: str, revoked: list[str], who: U.Ident, *,
                          force_stop: bool = False, snap: dict | None = None, ssh_fn=None,
                          sched_synced: bool = True, sched_err: str = "") -> dict:
    """撤回共享/授权后的收尾处理（唯一实现，#481）：
    - 调用前须先经 overview.push_host_sched 将最新 sched.json（更新后的 allowed_projects）落盘到目标机；
    - 仅匹配当前快照中该主机上明确归属被撤回账号的项目（绝不误伤机主、其他成员或无主项目）；
    - 若 force_stop=True 且 sched_synced=True，对这些项目的在跑任务走 queuectl.kill_job 受控终止；
      若 sched_synced=False，跳过强停以防释放槽位后 worker 按旧白名单继续放行后续任务，并如实计为失败；
    - 逐受影响项目经 records.tell(pid, "host_share", ...) 发送脱敏通知；
    - 返回结构化回执字典（含模式、白名单是否已同步落盘、受影响项目、已发终止与失败明细）。"""
    revoked_low = {u.lower() for u in revoked if u}
    s = snapshot() if snap is None else snap
    by_proj = _host_projects_snapshot(hid, snap=s)
    affected: list[tuple[str, dict]] = []
    for pid in sorted(by_proj):
        po = U.owner_of(pid)
        if po and po.lower() in revoked_low:
            affected.append((pid, by_proj[pid]))

    stopped_count = 0
    stop_failed_count = 0
    graceful_running_count = 0
    by_user: dict[str, dict[str, int]] = {}
    from . import queuectl as QCTL
    sync_note = "已立即停止在该机放行新任务" if sched_synced else f"配置已更新，主机暂不可达（{sched_err or '同步失败'}），将在重连同步后停止放行新任务"

    for pid, info in affected:
        po = U.owner_of(pid) or ""
        u_stat = by_user.setdefault(po, {"stopped": 0, "failed": 0, "graceful_running": 0})
        runs = info["running"]
        proj_stopped: list[str] = []
        proj_failed: list[str] = []
        if force_stop and runs:
            if not sched_synced:
                reason = f"放行白名单尚未同步落盘（{sched_err or '主机暂不可达'}），已跳过强停以防误放后续任务"
                for j in runs:
                    jname = str(j.get("name") or "")
                    if not jname:
                        continue
                    stop_failed_count += 1
                    u_stat["failed"] += 1
                    proj_failed.append(f"{jname}（{reason}）")
            else:
                for j in runs:
                    jname = str(j.get("name") or "")
                    if not jname:
                        continue
                    try:
                        QCTL.kill_job(
                            None, pid, hid, jname,
                            root=j.get("root"), snap=s, ssh_fn=ssh_fn,
                            actor_override=who.name,
                        )
                        stopped_count += 1
                        u_stat["stopped"] += 1
                        proj_stopped.append(jname)
                    except QCTL.QueueError as e:
                        stop_failed_count += 1
                        u_stat["failed"] += 1
                        proj_failed.append(f"{jname}（{e.msg}）")
        elif runs:
            for j in runs:
                if j.get("name"):
                    graceful_running_count += 1
                    u_stat["graceful_running"] += 1

        if proj_stopped:
            names_s = "、".join(proj_stopped[:5]) + (" 等" if len(proj_stopped) > 5 else "")
            extra_fail = f"；另有 {len(proj_failed)} 个未能发停（{'；'.join(proj_failed[:3])}）" if proj_failed else ""
            text = (
                f"主机 {hid} 已撤回对你的共享授权，并已向本项目在该机运行中的 {len(proj_stopped)} 个任务（{names_s}）"
                f"发送受控终止请求{extra_fail}；{sync_note}，请将其余任务迁往其他可用主机"
            )
        elif proj_failed:
            text = (
                f"主机 {hid} 已撤回对你的共享授权（{sync_note}）；尝试终止运行中任务时失败："
                f"{'；'.join(proj_failed[:3])}，请尽快手动处理或迁往其他可用主机"
            )
        elif runs:
            text = (
                f"主机 {hid} 已撤回对你的共享授权：{sync_note}，当前运行中的 {len(runs)} 个任务将自然跑完，"
                f"请勿再向该机提交新队列，待跑任务请迁往其他可用主机"
            )
        else:
            text = (
                f"主机 {hid} 已撤回对你的共享授权：{sync_note}，请将已登记队列或待跑任务迁往其他可用主机"
            )
        RC.tell(pid, "host_share", text, src=f"{who.name} 撤回主机共享")

    out = {
        "revoked": list(revoked),
        "mode": "force_stop" if force_stop else "graceful",
        "sched_synced": bool(sched_synced),
        "affected_count": len(affected),
        "stopped_count": stopped_count,
        "stop_failed_count": stop_failed_count,
        "graceful_running_count": graceful_running_count,
        "by_user": by_user,
    }
    if not sched_synced and sched_err:
        out["sched_error"] = sched_err
    return out


def edit_external(hid: str, data: dict, who: U.Ident, *, base_url: str | None = None,
                  snap: dict | None = None, ssh_fn=None) -> dict:
    """修改外部主机配置；改 ssh/port 自动断开旧 ControlMaster 并清旧 known_hosts；切换 transport 同步处理 SSH 密钥与 Agent 令牌；
    变更共享/授权名单时立即刷新 sched.json，撤回共享默认温和收尾并经 records.tell 通知受影响项目，显式 force_stop_revoked 时受控终止被撤回者在跑任务。"""
    LS.need()
    force_stop = _norm_bool_flag(data, "force_stop_revoked", default=False)
    revoked: list[str] = []
    with HOSTS_LOCK:
        old = U.need_external_host(who, hid)
        new = _norm_fields(data, who, existing=old)
        old_ag = CP.host_caps(old).link == "agent"
        new_ag = new.get("transport") == "agent"
        old_managed = (not old_ag) and bool(old.get("ssh")) and host_ssh_key(old) == "managed"
        new_managed = (not new_ag) and bool(new.get("ssh")) and new.get("ssh_key") == "managed"
        conn_changed = (old_ag != new_ag) or (old.get("ssh") or "") != (new.get("ssh") or "") or int(old.get("port") or 22) != int(new.get("port") or 22)
        dir_changed = (old.get("data_root") or "") != (new.get("data_root") or "") or (old.get("worker_home") or "") != (new.get("worker_home") or "")
        owner_changed = (old.get("owner") or "") != (new.get("owner") or "")
        old_other = set(host_shared_users(old)) if is_personal_host(old) else set(host_users(old))
        new_other = set(host_shared_users(new)) if is_personal_host(new) else set(host_users(new))
        new_owner_low = host_owner(new)
        new_is_pers = is_personal_host(new)
        admin_lows = set() if new_is_pers else {a.lower() for a in U.admins()}
        revoked = sorted(
            u for u in (old_other - new_other)
            if u and u != "*" and u.lower() != new_owner_low and u.lower() not in admin_lows
        )
        users_changed = (set(host_users(old)) != set(host_users(new))) or owner_changed
        key_info = None
        if new_managed:
            try:
                key_info = PF.ensure_ssh_key(new.get("owner"), hid)
            except PF.PlatformError as e:
                raise U.Denied(409, str(e)) from e
        updates = {k: v for k, v in new.items() if k != "id"}
        try:
            edit_host(hid, updates, f"{who.name} 修改了外部主机 {hid} 的配置")
        except ConfigError as e:
            raise U.Denied(409, str(e)) from e
        if conn_changed or dir_changed or owner_changed or users_changed:
            from . import overview as OV
            OV.clear_sent(hid)
        if (not old_ag) and (conn_changed or owner_changed or (old_managed and not new_managed)):
            lan.close_host_ssh(old, drop_known_hosts=conn_changed)
        if old_managed and (not new_managed or owner_changed):
            PF.del_ssh_key(old.get("owner"), hid)
        agent_tok = None
        agent_tok_info = None
        if old_ag and not new_ag:
            AG.revoke_token(hid, who.name)
            AG.clear_host(hid)
        elif new_ag and (not old_ag or owner_changed or AG.token_info(hid) is None):
            # 切入 Agent 或变更归属时立即吊销旧令牌并颁发新令牌，防止旧持有人继续访问新主人配置
            agent_tok, agent_tok_info = AG.issue_token(hid, who.name)
    revoked_summary = None
    if revoked:
        from . import overview as OV
        # 必须先将更新后的 sched.json（收紧 allowed_projects）同步落盘到目标机，再发送任何受控终止请求，
        # 防止 worker 强停当前任务腾出槽位后按旧白名单立即放行被撤回者的后续排队任务（#481）
        saved_host = next((h for h in user_hosts() if str(h.get("id")) == hid), new)
        sched_ok, sched_err = OV.push_host_sched(saved_host, ssh_fn=ssh_fn)
        revoked_summary = _handle_revoked_users(
            hid, revoked, who, force_stop=force_stop, snap=snap, ssh_fn=ssh_fn,
            sched_synced=sched_ok, sched_err=sched_err,
        )
    msg_parts = [f"已更新外部主机 {hid}"]
    if agent_tok:
        msg_parts.append("已自动颁发新 Agent 令牌，请复制保存")
    if revoked_summary:
        rev_names = "、".join(revoked_summary["revoked"])
        synced = bool(revoked_summary.get("sched_synced", True))
        sync_tail = "并停止放行新任务" if synced else f"（主机暂不可达：{revoked_summary.get('sched_error') or '同步失败'}，重连后将停止放行新任务）"
        if revoked_summary["stopped_count"]:
            msg_parts.append(
                f"已撤回 {rev_names} 的共享并向 {revoked_summary['stopped_count']} 个在跑任务发送受控终止请求"
                + (f"（另有 {revoked_summary['stop_failed_count']} 个终止失败）" if revoked_summary["stop_failed_count"] else "")
            )
        elif revoked_summary["stop_failed_count"]:
            msg_parts.append(
                f"已撤回 {rev_names} 的共享{sync_tail}，但 {revoked_summary['stop_failed_count']} 个在跑任务未能终止"
            )
        elif revoked_summary["graceful_running_count"]:
            if synced:
                msg_parts.append(
                    f"已撤回 {rev_names} 的共享（温和收尾：已停放新任务，{revoked_summary['graceful_running_count']} 个在跑任务将自然跑完）"
                )
            else:
                msg_parts.append(
                    f"已撤回 {rev_names} 的共享（配置已更新，{revoked_summary['graceful_running_count']} 个在跑任务将自然跑完；主机重连后停止放行新任务）"
                )
        else:
            msg_parts.append(f"已撤回 {rev_names} 的共享{sync_tail}")
    out = {
        "host": _host_view(new, key_info),
        "pubkey": key_info["pubkey"] if key_info else None,
        "fingerprint": key_info["fingerprint"] if key_info else None,
        "auth_cmd": key_info["auth_cmd"] if key_info else None,
        "msg": "；".join(msg_parts),
    }
    if revoked_summary is not None:
        out["revoked_summary"] = revoked_summary
    if new_ag:
        out["agent_token_info"] = agent_tok_info or AG.token_info(hid)
        out["agent_guide"] = AG.start_guide(hid, token=agent_tok, base_url=base_url)
        if agent_tok:
            out["agent_token"] = agent_tok
    return out


def _cleanup_host_resources(h: dict, by: str) -> tuple[bool, bool]:
    """清理外部主机关联的发送缓存、Agent 令牌/状态或 SSH 长连接/专用密钥，返回 (key_removed, token_removed)。"""
    hid = str(h["id"])
    from . import overview as OV
    OV.clear_sent(hid)
    if CP.host_caps(h).link == "agent":
        token_removed = AG.revoke_token(hid, by)
        AG.clear_host(hid)
        return False, token_removed
    lan.close_host_ssh(h, drop_known_hosts=True)
    key_removed = PF.del_ssh_key(h.get("owner"), hid) if host_ssh_key(h) == "managed" else False
    return key_removed, False


def cleanup_user_private_hosts(user: str, by: str) -> list[str]:
    """删除账号时清理其名下遗留的个人私有独立主机（#479），避免残留无人可管的孤儿主机配置。"""
    low = str(user or "").strip().lower()
    if not low:
        return []
    removed: list[str] = []
    with HOSTS_LOCK:
        try:
            hs = user_hosts()
        except ConfigError:
            return []
        targets = [
            h for h in hs
            if CP.host_caps(h).source != "member" and is_personal_host(h)
            and host_owner(h) == low
        ]
        for h in targets:
            hid = str(h["id"])
            try:
                remove_host(hid, f"{by} 删账号 {low} 同步移除个人私有主机 {hid}")
            except ConfigError:
                continue
            try:
                _cleanup_host_resources(h, by)
            except Exception:  # noqa: BLE001 — 资源清理失败不阻塞删号
                pass
            removed.append(hid)
    return removed


def remove_external(hid: str, who: U.Ident, *, force: bool = False) -> dict:
    """移除外部主机：核无在跑/排队任务（非 force 拒删）、从 hosts.toml 移除、清 SSH 连接/密钥或吊销 Agent 令牌。"""
    LS.need()
    with HOSTS_LOCK:
        h = U.need_external_host(who, hid)
        if not force:
            snap = snapshot() or {}
            he = next((x for x in snap.get("hosts") or [] if x.get("id") == hid), None)
            st = (he or {}).get("status") or {}
            runs = st.get("running") or []
            waits = st.get("waiting") or []
            todos = st.get("todo") or []
            run_keys = {(j.get("project"), j.get("name")) for j in runs if isinstance(j, dict) and j.get("name")}
            pend_keys = {(w.get("project"), w.get("name")) for w in waits if isinstance(w, dict) and w.get("name")}
            for ln in todos:
                if isinstance(ln, dict):
                    p_id = ln.get("project")
                    for nm in ln.get("jobs") or []:
                        pend_keys.add((p_id, nm))
            running = len(runs)
            queued = max(len(waits), len(pend_keys - run_keys))
            if running or queued:
                raise U.Denied(409, f"主机 {hid} 还有 {running} 个在跑、{queued} 个待跑任务：先停下任务，或加 --force 强制删除")
        try:
            remove_host(hid, f"{who.name} 删除了外部主机 {hid}")
        except ConfigError as e:
            raise U.Denied(409, str(e)) from e
        key_removed, token_removed = _cleanup_host_resources(h, who.name)
    return {
        "id": hid,
        "key_removed": key_removed,
        "token_removed": token_removed,
        "msg": f"已删除外部主机 {hid}" + (
            "（已同步吊销 Agent 令牌并清理状态）" if token_removed else
            "（已同步销毁专用私钥并断开 SSH 连接）" if key_removed else ""
        ),
    }


def key_external(hid: str, who: U.Ident, *, rotate: bool = False) -> dict:
    """查看或轮换外部机专用 Ed25519 公钥（零私钥上传：只回显公钥、指纹与授权命令）。"""
    LS.need()
    h = U.need_external_host(who, hid)
    if CP.host_caps(h).link == "agent":
        raise U.Denied(409, f"主机 {hid} 使用出站 Agent 通道，请使用令牌管理（/token）而非 SSH 公钥")
    if not h.get("ssh") or host_ssh_key(h) != "managed":
        raise U.Denied(409, f"主机 {hid} 当前不是托管专用密钥模式（ssh_key=managed），无需生成专用公钥")
    try:
        info = PF.ensure_ssh_key(h.get("owner"), hid, rotate=rotate)
    except PF.PlatformError as e:
        raise U.Denied(409, str(e)) from e
    if rotate:
        lan.close_host_ssh(h, drop_known_hosts=False)
    return {
        "id": hid,
        "rotated": rotate,
        "pubkey": info["pubkey"],
        "fingerprint": info["fingerprint"],
        "auth_cmd": info["auth_cmd"],
        "msg": f"已轮换 {hid} 的专用密钥，请将新公钥授权到目标机 ~/.ssh/authorized_keys" if rotate else f"已读取 {hid} 的专用公钥",
    }


def token_external(hid: str, who: U.Ident, *, rotate: bool = False, base_url: str | None = None) -> dict:
    """查看或轮换出站 Agent 主机的专用受限令牌：非轮换只返回脱敏摘要与接入模板，绝不回显已落盘旧明文；轮换返回一次性新明文。"""
    LS.need()
    h = U.need_external_host(who, hid)
    if CP.host_caps(h).link != "agent":
        raise U.Denied(409, f"主机 {hid} 当前不是出站 Agent 模式（transport=agent），无需 Agent 令牌")
    raw = None
    if rotate or AG.token_info(hid) is None:
        raw, info = AG.issue_token(hid, who.name, rotate=rotate)
        rotated = True
    else:
        info = AG.token_info(hid)
        rotated = False
    out = {
        "id": hid,
        "rotated": rotated,
        "token_info": info,
        "agent": AG.host_runtime_view(hid),
        "agent_guide": AG.start_guide(hid, token=raw, base_url=base_url),
        "msg": f"已为 {hid} 轮换 Agent 令牌（旧令牌立即失效，请更新目标机配置）" if rotated else f"已读取 {hid} 的 Agent 令牌状态",
    }
    if raw is not None:
        out["agent_token"] = raw
    return out


def _format_probe_result(hid: str, dr: str, info: dict) -> dict:
    gpus = info.get("gpus") or []
    os_name = "WSL2 (Linux)" if info.get("is_wsl") else f"{info.get('os', '?')} ({info.get('arch', '?')})"
    dr_eff = info.get("data_root") or dr
    warn = wsl_mnt_warn(dr_eff, hid) if info.get("is_wsl") and is_wsl_mnt(dr_eff) else None
    msg = (f"连通正常：{os_name}，Python {info.get('py', '?')}，"
           f"GPU：{('、'.join(gpus) if gpus else '无 / 未检测到')}，"
           f"工作目录 {dr_eff} 可用 {info.get('free_gb')} GiB"
           + ("" if info.get("writable", True) else "（警告：不可写！）")
           + (f"\n提示：{warn}" if warn else ""))
    return {"ok": bool(info.get("writable", True)), "id": hid, "info": info, "msg": msg,
            **({"warn": warn} if warn else {}),
            **({} if info.get("writable", True) else {"error": f"工作目录 {dr_eff} 不可写"})}


def test_external(hid: str, who: U.Ident) -> dict:
    """单次测试外部机连通性、OS/GPU、Python 版本与 data_root 可写性（SSH / Agent 统一实现，绝不重试）。"""
    LS.need()
    h = U.need_external_host(who, hid)
    dr = h.get("data_root") or STANDALONE_DATA_ROOT
    if CP.host_caps(h).link == "agent":
        res = AG.ping_host(h)
        if not res.get("ok"):
            return res
        return _format_probe_result(hid, dr, res["info"])
    # 发起连接前再次做 SSRF/目标校验（防 DNS 重绑定）
    validate_target(h.get("ssh") or "", h.get("port", 22), is_admin=who.role == "admin", exclude_id=hid)
    py = h.get("python") or "python3"
    try:
        if not h.get("ssh"):
            r = subprocess.run([py, "-c", _TEST_PY, dr], capture_output=True, text=True, timeout=TEST_TIMEOUT_S)
        else:
            argv = lan.host_ssh_argv(h, "-o", f"ConnectTimeout={TEST_TIMEOUT_S}")
            remote_cmd = f"{shell_path(py)} -c {shlex.quote(_TEST_PY)} {shell_path(dr)}"
            r = lan.ssh_run(argv + [remote_cmd], capture_output=True, text=True, timeout=TEST_TIMEOUT_S + 5)
    except ConfigError as e:
        return {"ok": False, "id": hid, "error": str(e), "hint": "请先生成专用公钥并授权到目标机"}
    except subprocess.TimeoutExpired:
        return {"ok": False, "id": hid, "error": f"连接超时（{TEST_TIMEOUT_S} 秒）", "hint": "核对主机地址、端口与防火墙"}
    except OSError as e:
        return {"ok": False, "id": hid, "error": f"本机执行探测失败：{e}", "hint": "核对 ssh / python 可执行文件"}
    if r.returncode != 0:
        err = (r.stderr or r.stdout or f"退出码 {r.returncode}").strip()
        hint = "请检查目标机 ~/.ssh/authorized_keys 是否已写入看板专用公钥" if ("Permission denied" in err or "publickey" in err) else (
            "目标机主机指纹变化：可删除后重新添加或在编辑里保存重连" if "REMOTE HOST IDENTIFICATION HAS CHANGED" in err else "核对地址、端口与远端 python 路径"
        )
        return {"ok": False, "id": hid, "error": err[:300], "hint": hint}
    try:
        info = json.loads((r.stdout or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {"ok": False, "id": hid, "error": f"探测返回无法解析：{(r.stdout or '')[:200]}", "hint": "检查远端 shell 启动脚本是否打印了额外输出"}
    return _format_probe_result(hid, dr, info)

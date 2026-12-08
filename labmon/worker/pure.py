"""看板与 worker 共用的纯常量与纯函数（只用 Python 3.8 标准库，不 import 本包其余模块）。

随 labmon/worker/ 一起单连接打包发到服务器，看板侧直接 `from .worker.pure import ...` 复用，
消除“worker 不 import 本包，各一份、口径相同”的重复实现。
"""
import datetime
import hashlib
import heapq
import json
import math
import os
import posixpath
import re
import time

# ---------- 共用常量 ----------
GIB = 2 ** 30                  # 容量单位（字节 → GiB）
STALE_S = 180                  # status.json 这么久没更新（按里面的 t）就算那台 worker 不在
DEPS_BOARD_STALE_S = 900       # 看板中转依赖状态 deps_board.json 超过 15 分钟未刷新即判陈旧（fail-closed 不放行跨主机依赖，#731）
DEPS_BOARD_REFRESH_S = 300     # 看板对非空 deps_board.json 的保活刷新周期（5 分钟，随既有轮询顺带刷新、零额外连接，#731）
DEPS_BOARD_MAX = 2000          # 单台主机 deps_board.json 最大任务条目数（优先保留全部 pending 与本机显式依赖，#731）
DEAD_DEPS = ("cycle", "failed", "missing")  # 不可自愈依赖种类（唯一权威定义，严重度由高到低：cycle > failed > missing，#869）
IDLE_REG_S = 2 * 86400         # 跑空的登记满这么久自动休眠（只看清单 file_sig，不再读状态目录与 .env；#164）
POOL = "pool"                  # 算力池的保留主机 id：默认池的共享清单登记在 hosts/pool/shared/
POOL_PREFIX = "pool:"          # 命名共有池的伪主机 id 前缀：pool:<id> 对应 hosts/pool:<id>/queues/
POOL_ID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")
DOMAIN = "domain"              # 域的伪主机 id，也是认领来源 id（#671 B4）：不在算力池里、同一共享盘（worker_home）上多台一起跑的项目把清单登记在
                               # hosts/domain/shared/（每个 worker_home 一份），这个项目能用的主机（可用算力里的自用主机、借给它的主机）逐行认领；
                               # 与池的共享清单同一套协议（认领、收尾、积压推演），只是认领者按项目定（pool.claim_sources）。池 id 与主机 id 不许叫这个名字
SHARED_SUB = "shared"          # 共享队列（#581）：池开了共享模式后清单登记在 hosts/<池伪主机 id>/shared/，池内各台逐行认领；
                               # 旧代码只扫 hosts/*/queues/，看不到这个目录（协议边界：旧 worker 与旧 pool.tick 不会把它当普通队列放行或整条搬）
VERIFY_EXT = ".verify"         # 共享行待核验标记（#581）：接管时进程已不在、没有本次退出码，不自动重跑，等项目方 labmon queue retry
_ATTEMPT_RE = re.compile(r"^a(\d{1,9})$")


def pool_host_id(pid):
    """共有池 id → 伪主机 id（唯一实现）：默认池 "pool" → "pool"，命名池 "a100" → "pool:a100"。"""
    pid = str(pid or "").strip()
    if not POOL_ID_RE.fullmatch(pid):
        raise ValueError("算力池 id 不合法：%r（需字母开头，含字母/数字/_/-，最多 32 位）" % (pid,))
    return POOL if pid == POOL else POOL_PREFIX + pid


def is_pool_id(hid):
    """主机 id 是否为共有池伪主机 id（"pool" 或合法的 "pool:<id>"，唯一实现）。"""
    if not isinstance(hid, str):
        return False
    if hid == POOL:
        return True
    return hid.startswith(POOL_PREFIX) and bool(POOL_ID_RE.fullmatch(hid[len(POOL_PREFIX):]))


def pool_id_of(hid):
    """伪主机 id → 共有池 id（唯一实现）："pool" → "pool"，"pool:a100" → "a100"，非池返回 None。"""
    if not is_pool_id(hid):
        return None
    return POOL if hid == POOL else hid[len(POOL_PREFIX):]


def is_shared_host(hid):
    """主机 id 是不是共享清单的登记入口（唯一实现，#671 B4）：算力池伪主机（is_pool_id）或域 DOMAIN。登记在它下面的清单只进 hosts/<入口>/shared，
    由几台逐行认领；worker add/rm、看板的登记视图、共享车道、queue 各命令都按它分“共享清单”与“登记在某一台”。"""
    return hid == DOMAIN or is_pool_id(hid)


def is_source(sid):
    """认领来源 id 合不合法（sched.json 的 claim[].pool、状态 shared_pools、行的 shared）：池 id（POOL_ID_RE）或域 DOMAIN（#671 B4）。"""
    return isinstance(sid, str) and (sid == DOMAIN or bool(POOL_ID_RE.fullmatch(sid)))


def source_host(sid):
    """认领来源 id → 登记入口（伪主机 id）：域是 DOMAIN 本身，池走 pool_host_id（唯一实现，#671 B4）。"""
    return DOMAIN if sid == DOMAIN else pool_host_id(sid)


def source_of(hid):
    """登记入口（伪主机 id）→ 认领来源 id：域是 DOMAIN，池走 pool_id_of；都不是为 None（唯一实现，#671 B4）。"""
    return DOMAIN if hid == DOMAIN else pool_id_of(hid)


def shared_key(phid):
    """共享清单入口（池伪主机 id 或域 DOMAIN）→ 它的共享登记目录（hosts/<phid>/shared）在各主机登记目录表（worker reg_dirs、看板 regs）里的键：
    "pool:a100/shared"、"domain/shared"（唯一实现，#581、#671 B4）。"""
    if not is_shared_host(phid):
        raise ValueError("不是共享清单入口：%r" % (phid,))
    return "%s/%s" % (phid, SHARED_SUB)


def shared_host_of(key):
    """登记目录表的键是共享登记目录（shared_key 的写法）时返回入口（池伪主机 id 或 DOMAIN），否则 None（#581、#671 B4）。"""
    if not isinstance(key, str) or not key.endswith("/" + SHARED_SUB):
        return None
    base = key[:-len(SHARED_SUB) - 1]
    return base if is_shared_host(base) else None


def attempt_tok(n):
    """current 一行第 6 段：共享认领是这一行的第几次（attempt），写成 a<N>（#581）；普通清单不写这一段。"""
    return "a%d" % int(n)


def parse_attempt(tok):
    """状态目录 current 一行的第 6 段 a<N> → 共享认领是这一行的第几次（attempt）；没写（普通清单、旧版写的）或写坏了为 None（#581）。"""
    m = _ATTEMPT_RE.match(tok or "")
    return int(m.group(1)) if m else None


# 占位任务（清单里插的“等条件再放行”的 hold / pause）：按词认，不占卡、不独占、不进估时比值与等待统计
HOLD_RE = re.compile(r"(?i)(?:^|[_.\-\d])(?:hold|pause)(?:$|[_.\-\d])")

# 名字前缀（第一个 _ 或 - 及之前）：看板自动归组（config.AUTO_GROUP_RE）与 worker 借同前缀估时比值同一条正则
GROUP_RE = re.compile(r"([^_-]+)[_-]")

# 剩余时长说不准时（超了预计；看板还有进度刚开始、没估时或已超估时）按已跑的这么多比例估、至少这么多秒
OVER_FRAC, OVER_MIN_S = 0.2, 600

# 只看 shell 与 python 跑的脚本（script_arg 与看门狗、组内保活归类共用）
INTERP = re.compile(r"^(?:ba|da|z|k)?sh$|^python[\d.]*$")

# WSL2 Windows 9p 挂载盘路径（/mnt/c、/mnt/d 等单字母盘符，不含 /mnt/data 等正常 Linux 数据盘；#114）
WSL_MNT_RE = re.compile(r"^/mnt/[a-zA-Z](?:/|$)")


def is_wsl_mnt(path):
    """路径是否落在 WSL2 的 Windows 9p 挂载盘（/mnt/[a-z]/）下（唯一实现，worker 与看板共用，#114）。"""
    s = str(path or "").strip()
    if not s or not s.startswith("/"):
        return False
    return bool(WSL_MNT_RE.match(posixpath.normpath(s)))


def wsl_mnt_warn(path, host=None):
    """WSL2 工作目录落在 Windows 9p 挂载盘时的性能风险提示（不硬阻断；不命中返回 None）。"""
    if not is_wsl_mnt(path):
        return None
    who = ("主机 %s 的 " % host) if host else ""
    return ("%sdata_root（%s）位于 Windows 9p 挂载盘（/mnt/[a-z]/），I/O 极慢且文件锁语义不完整；"
            "强烈建议改配到 WSL2 Linux ext4 目录（如 ~/.local/share/labmon/work）" % (who, path))


USER_PREFIX_PLACEHOLDERS = ("{user}", "{user_lower}", "{person}", "{disk_dir}")


def _match_user_prefix_tmpl(rt, tmpl):
    """判定已规整路径 rt 是否落在用户目录围栏模板 tmpl 下（支持 {user}/{user_lower}/{person}/{disk_dir} 占位符或无占位符父目录）。"""
    nt = norm_path(tmpl)
    has_ph = any(ph in nt for ph in USER_PREFIX_PLACEHOLDERS)
    if not has_ph:
        return path_key(rt) != path_key(nt) and path_under(rt, nt)
    t_segs = path_parts(nt)
    r_segs = path_parts(rt)
    if not t_segs or len(r_segs) < len(t_segs):
        return False
    win = bool(WIN_DRIVE_RE.match(rt) or WIN_DRIVE_RE.match(nt))
    for i, ts in enumerate(t_segs):
        rs = r_segs[i]
        if any(ph in ts for ph in USER_PREFIX_PLACEHOLDERS):
            pat = re.escape(ts)
            for ph in USER_PREFIX_PLACEHOLDERS:
                pat = pat.replace(re.escape(ph), ".+")
            flags = re.I if win else 0
            if not rs or not re.fullmatch(pat, rs, flags):
                return False
        else:
            if (rs.lower() != ts.lower()) if win else (rs != ts):
                return False
    return True


def realpath_user_prefix(tmpl):
    """将 user_root_prefix 的静态父目录部分做 realpath（防符号链接越界），保留占位符段原样（唯一实现）。"""
    if not isinstance(tmpl, str) or not tmpl.strip():
        return None
    raw = os.path.expanduser(tmpl.strip())
    nt = norm_path(raw)
    segs = path_parts(nt)
    if not segs:
        return None
    cut = len(segs)
    for i, s in enumerate(segs):
        if any(ph in s for ph in USER_PREFIX_PLACEHOLDERS):
            cut = i
            break
    if cut == 0:
        return None
    if WIN_DRIVE_RE.match(nt):
        static_base = segs[0] + "/" + "/".join(segs[1:cut])
    else:
        static_base = "/" + "/".join(segs[:cut])
    real_base = os.path.realpath(static_base)
    rest = segs[cut:]
    return list_path(real_base, "/".join(rest)) if rest else norm_path(real_base)


def user_fence_inside(root, user_fence, require_child=False):
    """远端真实路径校验：目标目录经 realpath 解析符号链接后是否位于当前用户的受控前缀 user_fence 内（唯一实现）。"""
    if not isinstance(user_fence, str) or not user_fence.strip():
        return True
    rf = os.path.realpath(os.path.expanduser(user_fence.strip()))
    target = os.path.realpath(os.path.expanduser(root))
    try:
        return os.path.commonpath((rf, target)) == rf and (not require_child or target != rf)
    except ValueError:
        return False


def standalone_root_inside(root, data_root, user_root_prefix=None, *, resolve=False):
    """判定目录 root 是否位于独立主机合法项目边界内（<data_root>/projects/<项目>/、公共独立机 <data_root>/users/<账号>/projects/<项目>/ 或显式 user_root_prefix，唯一实现）。
    resolve=True 时对目标与基目录均做 os.path.realpath(expanduser) 解析以防符号链接越界。"""
    if resolve:
        dr_exp = os.path.expanduser(data_root)
        rt = norm_path(os.path.realpath(os.path.expanduser(root)))
        proj_base = norm_path(os.path.realpath(os.path.join(dr_exp, "projects")))
        users_base = norm_path(os.path.realpath(os.path.join(dr_exp, "users")))
        urp_eff = realpath_user_prefix(user_root_prefix) if (isinstance(user_root_prefix, str) and user_root_prefix.strip()) else None
    else:
        dr = norm_path(data_root)
        rt = norm_path(root)
        proj_base = list_path(dr, "projects")
        users_base = list_path(dr, "users")
        urp_raw = user_root_prefix.strip() if isinstance(user_root_prefix, str) and user_root_prefix.strip() else None
        urp_eff = urp_raw if (urp_raw and not urp_raw.startswith("~")) else None
    if path_key(rt) != path_key(proj_base) and path_under(rt, proj_base):
        return True
    if path_key(rt) != path_key(users_base) and path_under(rt, users_base):
        ub_pref = users_base if users_base.endswith("/") else users_base + "/"
        rel = rt[len(ub_pref):] if len(rt) > len(ub_pref) else ""
        segs = path_parts(rel)
        if len(segs) >= 3 and segs[1] == "projects":
            return True
    if urp_eff and _match_user_prefix_tmpl(rt, urp_eff):
        return True
    return False


def standalone_project_root(root, data_root, user_root_prefix=None):
    """解析队列目录 root 所属项目根路径（唯一实现，供 worker.common.project_dir/project_of 与 WorkDisk 共用）：
    兼容 <data_root>/projects/<项目>、<data_root>/users/<账号>/projects/<项目> 与显式 user_root_prefix（如 /srv/work/team/{user}）。"""
    if not path_under(root, data_root):
        return None
    r_norm, d_norm = norm_path(root), norm_path(data_root)
    base = data_root.rstrip("/\\")
    sep = "\\" if ("\\" in data_root and "/" not in data_root) else "/"
    prefix = d_norm if d_norm.endswith("/") else d_norm + "/"
    rel = r_norm[len(prefix):] if len(r_norm) > len(prefix) else ""
    parts = path_parts(rel)
    if not parts:
        return None
    if isinstance(user_root_prefix, str) and user_root_prefix.strip():
        urp = norm_path(os.path.expanduser(user_root_prefix.strip()))
        if path_under(urp, d_norm) and _match_user_prefix_tmpl(r_norm, urp):
            u_rel = urp[len(prefix):] if len(urp) > len(prefix) else ""
            u_segs = path_parts(u_rel)
            has_ph = any(ph in urp for ph in USER_PREFIX_PLACEHOLDERS)
            n = len(u_segs) if has_ph else (len(u_segs) + 1)
            if len(parts) > n:
                if parts[n] == "projects" and len(parts) > n + 1:
                    return base + sep + sep.join(parts[:n + 2])
                return base + sep + sep.join(parts[:n + 1])
            return base + sep + sep.join(parts[:n])
    if parts[0] == "users" and len(parts) >= 4 and parts[2] == "projects":
        sub = parts[:4]
    elif parts[0] == "projects" and len(parts) > 1:
        sub = parts[:2]
    else:
        sub = parts[:1]
    return base + sep + sep.join(sub)


def external_run_dirs(data_root, project, root, jobs):
    """独立主机与临时 Agent 主机原地直跑外置运行目录（唯一实现，#422/#739）：
    返回 (<data_root>/runs/<project>/<slug>/state, <data_root>/runs/<project>/<slug>/logs, <slug>)，
    其中 slug = <stem>_<hash6>（按规整后的清单全路径取 6 位 sha1 摘要，避免同名清单撞目录且与 queue log 访问围栏 100% 一致）。"""
    j_str = str(jobs or "")
    stem_src = j_str[:-4] if j_str.lower().endswith(".txt") else j_str
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", stem_src).strip("_") or "queue"
    digest = hashlib.sha1(path_key(list_path(root, j_str)).encode("utf-8")).hexdigest()[:6]
    slug = "%s_%s" % (stem, digest)
    base = list_path(data_root, "runs/%s/%s" % (project, slug))
    return list_path(base, "state"), list_path(base, "logs"), slug


def detect_started_at(now=None):
    """估算容器/临时实例真实启动时刻（唯一实现，供 labmon_ephemeral 与 labmon_agent 共用，#739）：
    优先读 Linux 容器 /proc/1 ctime，其次 /proc/uptime，失败回退当前时刻。"""
    cur = time.time() if now is None else float(now)
    try:
        st = os.stat("/proc/1")
        ct = float(st.st_ctime)
        if 0 < cur - ct < 30 * 86400:
            return round(ct, 3)
    except OSError:
        pass
    try:
        with open("/proc/uptime", "r", encoding="utf-8") as fh:
            up = float(fh.readline().split()[0])
        if 0 <= up < 30 * 86400:
            return round(cur - up, 3)
    except (OSError, ValueError, IndexError):
        pass
    return round(cur, 3)


# ---------- 文件签名与 JSONL ----------
def file_sig(path, *, strict=False):
    """文件变没变的签名 (inode, 修改时刻纳秒, 大小)。按文件缓存读出内容的都拿它比：
    只比 st_mtime 时同一时间戳粒度里连写两次会漏读第二次（#31）。
    同一粒度里原地改写且大小不变时三项都不变，所以程序（含测试）改写缓存读的文件一律用 state.write_atomic：
    临时文件在旧文件还在时分配，inode 必与缓存里的不同（#628）。
    strict=False 时读不到返回 None（看板侧）；strict=True 时抛 OSError（worker 侧 fsig）。"""
    try:
        st = os.stat(path)
    except OSError:
        if strict:
            raise
        return None
    return st.st_ino, st.st_mtime_ns, st.st_size


def parse_jsonl(text):
    """JSONL 文本逐行解析，写坏的行（如写到一半被打断）跳过。"""
    out = []
    for line in (text or "").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def read_jsonl_from(path, offset=0, expect_ino=None):
    """以二进制模式从 offset 起读取 JSONL 字节块（唯一实现；看板 state.cached_rows_state 与 scan_jsonl 共用），返回 (sig, chunk, stable)：
    - 读不到返回 (None, None, False)；
    - expect_ino 指定且打开后 inode 变化或文件小于 offset 时，返回 (sig, None, False) 指示回退全量重读；
    - stable 为真表示读前读后 fstat 一致，可安全写入缓存。"""
    try:
        with open(path, "rb") as f:
            st1 = os.fstat(f.fileno())
            sig1 = (st1.st_ino, st1.st_mtime_ns, st1.st_size)
            if expect_ino is not None and (st1.st_ino != expect_ino or st1.st_size < offset):
                return sig1, None, False
            if offset > 0:
                f.seek(offset)
            chunk = f.read()
            st2 = os.fstat(f.fileno())
            sig2 = (st2.st_ino, st2.st_mtime_ns, st2.st_size)
            return sig2, chunk, (sig1 == sig2)
    except OSError:
        return None, None, False


def scan_jsonl(path, offset=0, expect_ino=None):
    """只追加的 JSONL 按字节偏移增量读（唯一实现，#609；worker 的用量历史增量读用，#612）：从 offset 起读到最后一个完整行，
    返回 (sig, 读完的完整行末尾偏移, [(行首偏移, 行)], stable)，前三项与 stable 的含义同 read_jsonl_from。
    读不到或 expect_ino 指定而 inode 变了、文件比 offset 短（被整理重写过）时行为 None，调用方从头重读。
    末尾没写完的半行不读、偏移不越过它；坏行与非字典行跳过。文件只追加时已读到的偏移一直有效，下次从它接着读。"""
    sig, chunk, stable = read_jsonl_from(path, offset, expect_ino)
    if sig is None or chunk is None:
        return sig, offset, None, False
    last = chunk.rfind(b"\n")
    out = []
    if last < 0:
        return sig, offset, out, stable
    pos = offset
    for line in chunk[:last].split(b"\n"):
        at = pos
        pos += len(line) + 1
        if not line.strip():
            continue
        try:
            r = json.loads(line.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        if isinstance(r, dict):
            out.append((at, r))
    return sig, offset + last + 1, out, stable


# ---------- 清单与任务名 ----------
WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:(?:[\\/]|$)")


def is_abs_path(path):
    """跨平台绝对路径判定（唯一实现）：POSIX `/...`、Windows 盘符 `C:/...`/`C:\\...` 或 UNC `//...`/`\\\\...`。"""
    s = str(path or "").strip()
    if not s:
        return False
    return s.startswith("/") or s.startswith("\\") or bool(WIN_DRIVE_RE.match(s))


def norm_path(path):
    """跨平台路径规整（唯一实现）：
    - 纯 POSIX 路径（不含反斜杠、无 Windows 盘符）：按 posixpath.normpath 原样规整，保持既有语义 100% 不变；
    - Windows 盘符路径（如 C:\\work\\proj、c:/work/proj/）与 UNC 路径（\\\\srv\\share\\a）：
      统一分隔符为 `/`、盘符字母大写、保留盘符根（C:/）与 UNC 前导（//），再经 posixpath.normpath 规整。"""
    s = str(path or "")
    if not s:
        return ""
    if "\\" not in s and not WIN_DRIVE_RE.match(s):
        return posixpath.normpath(s)
    unc = s.startswith("\\\\") or s.startswith("//")
    p = s.replace("\\", "/")
    if unc:
        rest = p.lstrip("/")
        norm = posixpath.normpath("/" + rest) if rest else "/"
        return "/" + norm if norm.startswith("/") else "//" + norm
    if WIN_DRIVE_RE.match(p):
        drv = p[0].upper() + ":"
        tail = p[2:]
        if not tail or tail == "/":
            return drv + "/"
        norm = posixpath.normpath("/" + tail.lstrip("/"))
        return drv + (norm if norm.startswith("/") else "/" + norm)
    return posixpath.normpath(p)


def path_parts(path):
    """将相对或绝对路径按 `/` 或 `\\` 拆为非空路径段（忽略 `.`）。"""
    return [x for x in re.split(r"[\\/]+", str(path or "")) if x and x != "."]


def path_key(path, *, casefold=None):
    """跨平台路径比较键（唯一实现）：
    - 先经 norm_path 统一分隔符与盘符大写；
    - 当 casefold=True，或 casefold=None 且处于 Windows 运行时（os.name == "nt"）或路径本身是 Windows 盘符/UNC 路径时，
      按大小写不敏感转小写，使 Windows 上不同大小写的同一路径正确判等。"""
    p = norm_path(path)
    if not p:
        return ""
    fold = (os.name == "nt" or bool(WIN_DRIVE_RE.match(p)) or p.startswith("//")) if casefold is None else bool(casefold)
    return p.lower() if fold else p


def path_under(path, base):
    """判断 path 是否等于 base 或位于 base 目录之下（兼容 POSIX 与 Windows 盘符/反斜杠及大小写语义）。"""
    p = path_key(path)
    b = path_key(base)
    if not p or not b:
        return False
    if p == b:
        return True
    prefix = b if b.endswith("/") else b + "/"
    return p.startswith(prefix)


def on_shared_disk(root, shared, data_root):
    """清单（目录 root、登记的共享来源 shared）是不是同盘几台读到的同一份物理文件（唯一实现，#870：worker._dedup_dep_lanes 与 waits.board_deps_snapshot
    跨机去重同一清单的多份 todo 只认它）：算力池/域共享清单（shared 有值）一定是；其余要在共享盘工作根 data_root 之下——
    同共享盘 HOME 的几台各自登记的容器本地盘私有清单路径相同也各是各的；data_root 为空（独立主机）的都不算。"""
    return bool(shared) or bool(data_root and root and path_under(root, data_root))


def list_path(root, jobs):
    """认清单：目录 + 清单路径按跨平台规则规整后拼起来（兼容 POSIX 与 Windows 盘符/反斜杠路径）。"""
    r = norm_path(root)
    j = str(jobs or "").replace("\\", "/")
    if not r:
        return norm_path(j)
    if not j:
        return r
    if WIN_DRIVE_RE.match(j) or j.startswith("//"):
        return norm_path(j)
    return norm_path(posixpath.join(r, j))


def pool_backlog(ln, run=False):
    """一条车道（worker 状态 todo 或 plan.lanes 的一项）里的这些行是不是算力池共享清单还没认领的积压（#581）：
    共享清单的积压只在池里那台积压推演机的推演里排一次、各成员 todo 里都列着，由哪台认领还不定，不算任何一台主机的负载与占用；
    按主机算的（主机页占用、主机负载 other_load、池放行的忙闲估计、租期前跑不完）只算本机在跑的（run 为真）。"""
    return bool(ln.get("shared")) and not run


def consumes(st, pid, project=None, whole=False):
    """一台 worker 的状态 st 里报的是不是在按共享协议领、收尾算力池 pid 的共享清单（#581、#671，唯一判定）：状态 shared_pools 列着它。
    池内成员与借来认领这个池的主机都算；worker 的积压推演机候选、add 到共享清单入口的核对、看板池卡与共享车道都按它认。
    给了 project 时另问这台会不会读这个项目在这个池里的共享登记（Worker.shared_regs 的口径）：状态 shared_scope {池: 项目名单或 None 不限}
    是认领来源（shared_sources）与这台允许的项目（allowed_projects）的交集；来源已撤、只剩手上的认领行在收尾的池不在里面。
    借来的主机只领借用项目的，领着同一个池的别的项目不算（迁共享、add 到池、共享车道有没有人管、孤儿认领代收都按清单的项目问）。
    whole=True 时问这台是不是读这个池全部项目的共享登记（shared_scope 里这个池不限项目）：积压推演机要推池里每一条清单，按它选候选（forecast.pool_cands）。"""
    if pid not in (st.get("shared_pools") or ()):
        return st.get("shared_pool") == pid      # 兼容：2026-12-04 以前的 worker 只报一个 shared_pool（池内成员领整池）；全部 worker 按新代码重拉起后不再产生，2026-12-18 可删
    sc = st.get("shared_scope")
    if (project is None and not whole) or sc is None:   # 没有 shared_scope 的只有同一版之前的 worker：池内成员领整池（同上，2026-12-18 可删）
        return True
    if pid not in sc:
        return False
    return sc[pid] is None or (not whole and project in sc[pid])


def event_clock(now, tick, ev=(), end=None):
    """离散事件时钟推进的唯一纯核心（Python 3.8）：按最小堆只停在事件时刻（同一时刻只停一次）。
    - now：起始时刻；ev：初始已知未来事件时刻（忽略 None 与 <= now）；end：截止时刻（None 不限）；
    - tick(t, push)：在时刻 t 执行一轮调度，可通过 push(e) 登记后续事件时刻（仅接受 > t）；
      返回 False 表示全部待排工作已完成、提前结束，返回 True 表示继续推进到下一事件。
    返回值：True 表示因下一事件超过 end 而截断（horizon 截断），False 表示已排完或无后续事件。"""
    heap = [e for e in set(ev) if e is not None and e > now]
    heapq.heapify(heap)
    t = now

    def push(e):
        if e is not None and e > t:
            heapq.heappush(heap, e)

    while True:
        if not tick(t, push):
            return False
        while heap and heap[0] <= t:
            heapq.heappop(heap)
        if not heap:
            return False
        if end is not None and heap[0] > end:
            return True
        t = heapq.heappop(heap)


def event_sched(now, lists, step, ev=(), end=None):
    """“按固定清单顺序轮流领一行”离散事件推进（Graham 列表调度）的唯一实现（复用 event_clock）：
    供调 par 提示的单时刻轮流放行（forecast.par_more，end=now）等场景使用；worker 本机推演（forecast.simulate）与算力池积压推演（forecast.backlog_sched，#799）均直接复用 event_clock。
    时钟从 now 起只停在事件时刻（堆里，同一时刻只停一次）：每个时刻按 lists 的顺序轮流让各条领一行（step(L, t, push) 领到返回 True），
    直到这一时刻谁都领不到，再跳到下一个事件；push(时刻) 登记以后要再看的时刻（领到的那行跑完、依赖满足、资源空出）。
    ev：开始时已知的事件时刻（在跑的跑完、各台空出）。lists 各项的 left 为还没排的（空了不再让它领）；都排完、没有事件或下一个超过 end 为止。"""
    def tick(t, push):
        moved = True
        while moved:
            moved = False
            for L in lists:
                if L["left"] and step(L, t, push):
                    moved = True
        return any(L["left"] for L in lists)
    return event_clock(now, tick, ev, end)


def backlog_host(cands, hyst):
    """算力池（#581）由哪台把各条共享清单还没认领的行推演进自己的 plan（积压推演机，按池选一台、全池只推一次；它合上各消费者的容量快照用 forecast.backlog_sched 一起推，#671）。
    cands：{主机: (这台最早能接一行的时刻或 None, 上一轮是不是它)}，forecast.pool_cands 从各台上一轮写在状态 shared_lists 里本池各条的 next（forecast.backlog_next）与 fc 拼（本机取自己上一轮的）。取最早能起的那台，同时刻按主机 id；
    现任（fc 为真的，几台都说是取最早的）比最早的晚不过 hyst 秒就不换（滞回防抖）；都说不出何时能起时留现任，没有现任取 id 最小的。cands 为空返回 None。
    各成员按同一份状态算，结果一致；状态晚一轮时可能有一轮两台都推或都不推，看板合并时同名的取最早的一条（collect._shared_view）。"""
    if not cands:
        return None
    have = {h: n for h, (n, _) in cands.items() if n is not None}
    best = min(have, key=lambda h: (have[h], h)) if have else None
    cur = sorted((h for h, (_, f) in cands.items() if f), key=lambda h: (have.get(h, float("inf")), h))
    keep = cur[0] if cur else None
    if keep is not None and (best is None or (keep in have and have[keep] <= have[best] + hyst)):
        return keep
    return best if best is not None else min(cands)


def pool_hold_key(q, name):
    """共享清单单条任务的跨主机规范预约键 [list_pk, name]（#798）：按清单规整路径键 + 任务名认，不受各机 qslug 差异影响。"""
    if not isinstance(q, dict) or not q.get("root") or not q.get("jobs") or not name:
        return None
    return [path_key(list_path(q["root"], q["jobs"])), str(name)]


def pool_hold_pick(cands, cur_holders=(), hyst=120, bucket=60):
    """共有算力池/域共享清单单点预约排空（#798，参考 Slurm 单节点排空预约 + 回填）的唯一确定性选举纯函数（Python 3.8）。

    - cands：{host_id: (kind, val)}，只含健康且硬件/外部条件/截止均可承接该任务的候选主机：
      - (0, wait_s)：已知预计等待秒数（wait_s >= 0.0，0 表示此刻立即可满足）；
      - (1, unk_n)：硬件与外部条件满足、仅被 unk_n 个未知时长（t1 is None）在跑任务挡住。
    - 排序规则：已知等待档 (0) 严格优于未知时长档 (1)；已知档按 bucket 秒向上分桶（0 保持 0），同桶按 host_id 字典序确定性 tie-break；
      未知档按 (unk_n, host_id) 确定性 tie-break。
    - 现任防抖：从仍在 cands 中的 cur_holders 取最优现任 keep（并发初态双现任时 1 轮收敛到单台）：
      - 若 best 已立即可放行（(0, 0)）而 keep 仍在等待（val > 0 或未知档），不滞回、立即切给 best；
      - 否则若同为已知档且 keep 真实等待 <= best 真实等待 + hyst，或同为未知档，保持 keep 不换；
      - 原机掉线/满盘/闸门/被挡退出 cands 后自动落到剩余最快候选。
    无候选返回 None。"""
    if not cands:
        return None
    b_s = max(1, int(bucket or 60))

    def _score(h):
        kind, val = cands[h]
        if kind == 0:
            w = float(val)
            b = 0 if w <= 0.0 else int(math.ceil(w / b_s)) * b_s
            return (0, b, h)
        return (1, int(val), h)

    best = min(cands, key=_score)
    active_cur = [h for h in (cur_holders or ()) if h in cands]
    if active_cur:
        keep = min(active_cur, key=_score)
        k_kind, k_val = cands[keep]
        b_kind, b_val = cands[best]
        if b_kind == 0 and float(b_val) <= 0.0 and (k_kind != 0 or float(k_val) > 0.0):
            return best
        if k_kind == 0 and b_kind == 0 and float(k_val) <= float(b_val) + float(hyst or 0):
            return keep
        if k_kind == 1 and b_kind == 1:
            return keep
    return best


def same_list(q, root, jobs):
    """登记 q（dict，含 root/jobs）是不是这条清单（ROOT、JOBS）：拼起来规整后是同一个清单文件就算
    （./q.txt、a/../q.txt 与 q.txt 是同一条，#18；ROOT/JOBS 从哪里断开都一样，#77；Windows 路径不区分大小写，#403）。"""
    return bool(q.get("root") and q.get("jobs")) and path_key(list_path(q["root"], q["jobs"])) == path_key(list_path(root, jobs))


_SENSITIVE_POSIX_ROOTS = (
    "/etc", "/private/etc", "/proc", "/sys", "/dev", "/boot",
    "/bin", "/sbin", "/usr", "/lib", "/lib64",
    "/run", "/var/run", "/private/var/run",
    "/system", "/library", "/applications", "/private/var/db",
)
_SENSITIVE_WIN_TAILS = (
    "/windows", "/program files", "/program files (x86)",
    "/programdata", "/system volume information", "/$recycle.bin",
)
_SENSITIVE_SEGMENTS = frozenset({".ssh", ".gnupg"})


def sensitive_root_reason(path):
    """独立主机与受控队列的清单目录安全底线校验（唯一实现，#422）：
    即使开启 allow_outside_root，仍禁止控制字符、.. 路径穿越、根目录、系统敏感目录与 .ssh/.gnupg 凭据目录。
    安全返回 None，拒绝返回中文原因。"""
    if not isinstance(path, str) or not path.strip():
        return "清单目录路径无效"
    raw = path.strip()
    if any(ord(c) < 32 or c == "\x7f" for c in raw):
        return "清单目录不能包含换行或控制字符"
    if ".." in path_parts(raw):
        return "清单目录不允许包含 .. 路径穿越：%s" % raw
    norm = norm_path(raw)
    if not norm or norm in (".", "/"):
        return "禁止直接使用系统根目录作为清单目录：%s" % raw
    if norm.startswith("//") and not path_parts(norm):
        return "禁止直接使用网络根目录作为清单目录：%s" % raw
    if WIN_DRIVE_RE.match(norm):
        tail = norm[2:].lower()
        if not tail or tail == "/":
            return "禁止直接使用盘符根目录作为清单目录：%s" % raw
        for bad in _SENSITIVE_WIN_TAILS:
            if tail == bad or tail.startswith(bad + "/"):
                return "禁止在敏感系统目录（%s）下运行清单" % norm
    else:
        low = norm.lower()
        for bad in _SENSITIVE_POSIX_ROOTS:
            if low == bad or low.startswith(bad + "/"):
                return "禁止在敏感系统目录（%s）下运行清单" % norm
    for seg in path_parts(norm):
        if seg.lower() in _SENSITIVE_SEGMENTS:
            return "禁止在敏感凭据目录（%s）下运行清单" % seg
    return None


def rewrite_queue_env(base_env, state_dir, logs_dir):
    """重写清单配套 .env 中的 QUEUE_STATE 与 QUEUE_LOGS（看板、SSH 远端脚本与 Agent 共用唯一实现，#422）：
    - 路径先经 norm_path 统一转为正斜杠，彻底避免 Windows 反斜杠在双引号中被 parse_dotenv 解码为 \\r/\\t 等控制字符；
    - 路径含空白字符时用双引号包裹并转义双引号；
    - 保留 base_env 其余变量行，原位替换首次出现的 QUEUE_STATE/QUEUE_LOGS、去除重复项并在缺失时补齐。
    返回 (env_text, norm_state, norm_logs)。"""
    st = norm_path(state_dir)
    lg = norm_path(logs_dir)

    def _fmt(val):
        if any(c.isspace() for c in val) or '"' in val:
            return '"%s"' % val.replace("\\", "\\\\").replace('"', '\\"')
        return val

    if not base_env:
        return "QUEUE_STATE=%s\nQUEUE_LOGS=%s\n" % (_fmt(st), _fmt(lg)), st, lg

    lines, seen_st, seen_lg = [], False, False
    for ln in str(base_env).splitlines():
        if re.match(r"^(?:export\s+)?QUEUE_STATE=", ln):
            if not seen_st:
                lines.append("QUEUE_STATE=" + _fmt(st))
                seen_st = True
            continue
        if re.match(r"^(?:export\s+)?QUEUE_LOGS=", ln):
            if not seen_lg:
                lines.append("QUEUE_LOGS=" + _fmt(lg))
                seen_lg = True
            continue
        lines.append(ln)
    if not seen_st:
        lines.append("QUEUE_STATE=" + _fmt(st))
    if not seen_lg:
        lines.append("QUEUE_LOGS=" + _fmt(lg))
    return "\n".join(lines) + "\n", st, lg


def is_hold(name):
    """占位任务认定：名字里按词认 hold / pause——开头、结尾，或被 _ . - 或数字隔开。"""
    return bool(HOLD_RE.search(name or ""))


def job_key(name, project):
    """任务名（可带 项目/ 前缀）→ (项目, 任务)；不带前缀的是 project。
    清单 after= / afterany=（worker 的 dep_keys）与看板 labmon wait --job 共用。"""
    if "/" in name:
        p, n = name.split("/", 1)
        return p, n
    return project, name


# 清单声明的并行数 `# labmon: par=N`（list_par，#147）与 worker 单条清单并行上限
PAR_RE = re.compile(r"^[ \t]*#[ \t]*labmon:.*?(?<![\w-])par=(\d+)", re.M)
PAR_MAX = 32
NAME_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def list_par(text, max_par=PAR_MAX):
    """清单声明的并行数（唯一实现，#147、#706）：清单里一行 `# labmon: par=N`（位置不限，取第一处），
    限制在 1..max_par；没写或写错返回 1。worker 与队列工具共用唯一实现。"""
    m = PAR_RE.search(text or "")
    return min(int(max_par), max(1, int(m.group(1)))) if m else 1


def parse_job_lines(text):
    """解析清单正文中所有有效任务行（唯一实现，#725）：跳过空行、# 注释行与没有 | 的行。
    返回 [(行下标, 任务名, 原始命令含行尾提示, 原始整行), ...]，供 parse_jobs 与 worker.ops 共用。"""
    out = []
    for idx, line in enumerate((text or "").splitlines()):
        if line.strip() and not line.lstrip().startswith("#") and "|" in line:
            name, cmd = line.split("|", 1)
            out.append((idx, name.strip(), cmd, line))
    return out


def parse_jobs(text):
    """解析清单正文为 [(名称, 原始命令含行尾提示)]（唯一实现，#706）：直接委托 parse_job_lines。
    worker 与队列工具共用唯一实现。"""
    return [(nm, cmd) for _, nm, cmd, _ in parse_job_lines(text)]


def job_body(cmd):
    """清单行的命令正文（去掉行尾 # 提示，唯一实现，#706）：worker 与队列工具共用。"""
    return re.split(r"\s#", cmd or "", 1)[0]


def job_hints(cmd):
    """清单行尾（或单元申请）的资源提示（唯一实现，#706）：gpus=（缺省 1；未写 gpus= 且显式写 vram=0 时按 0 不用卡处理）
    vram=（每张卡 GiB）ram=（GiB）tag= exclusive= est_min=，以及 needs=、after=/afterany=（记在 deps/deps_any）、
    cpus=、io=heavy|light、gang=组名:人数（记在 gang/gn）。
    提示键前面不能是 - 或单词字符：命令自己的参数 --gpus=0、--ram=64 不算；needs=、after=、gang= 只认 # 之后。
    worker 与队列工具共用唯一实现。"""
    s = cmd or ""
    f = lambda k: re.search(r"(?<![\w-])%s=(\d+(?:\.\d+)?)" % k, s)
    g, v, r, e, c = f("gpus"), f("vram"), f("ram"), f("est_min"), f("cpus")
    t, x = re.search(r"(?<![\w-])tag=([\w.-]+)", s), re.search(r"(?<![\w-])exclusive=(gpu|host)\b", s)
    io = re.search(r"(?<![\w-])io=(heavy|light)\b", s)
    tail = s[len(job_body(s)):]
    gg = re.search(r"(?<![\w-])gang=([\w.-]+)(?::(\d+))?", tail)
    vram = float(v.group(1)) if v else 0.0
    ngpu = int(float(g.group(1))) if g else (0 if v and vram == 0.0 else 1)
    return {"ngpu": ngpu, "vram": vram, "ram": float(r.group(1)) if r else 0.0,
            "tag": t.group(1) if t else None, "excl": x.group(1) if x else None, "est_min": float(e.group(1)) if e else None,
            "cpus": float(c.group(1)) if c else None, "io": io.group(1) if io else None,
            "needs": [p for v in re.findall(r"\bneeds=(\S+)", tail) for p in v.split(",") if p],
            "deps": [a for v in re.findall(r"(?<![\w-])after=(\S+)", tail) for a in v.split(",") if a],
            "deps_any": [a for v in re.findall(r"(?<![\w-])afterany=(\S+)", tail) for a in v.split(",") if a],
            "gang": gg.group(1) if gg else None, "gn": int(gg.group(2)) if gg and gg.group(2) else None}


PAR_WIN_DEADLOCK_MARK = "窗口内任务均在等窗口外靠后的任务"   # 并行窗口死锁（#334）的唯一文案标记（deps.dep_cycle 与 waits._job_state_core 共用）


def par_window_blocks(lanes, active, gangs=None, skip_dead=None):
    """并行清单（par > 1）窗口死锁判定（唯一实现：worker/deps.py 与 queuectl.py 共用，Python 3.8 纯函数）。

    参数：
    - lanes：[(project, jobs, deps, par), ...]
      - jobs：该清单未完成任务列表（在跑的在前，其余按清单顺序）
      - deps：{任务名: [(依赖项目, 依赖任务), ...]}（只列仍有未满足依赖的任务；在跑任务不列）
      - par：清单并行数（>= 1）
    - active：{(项目, 任务), ...}，当前所有仍在排/在跑的活跃任务集合（仅关心落在此集合内的依赖）
    - gangs：可选 {(项目, 任务): {(项目, 任务), ...}}，同组成组任务集合
    - skip_dead：可选 {(项目, 任务), ...}，固有不可自愈死依赖集合（#870，由 deps.dead_dep_closure 唯一计算）：
      在 par > 1 车道中不占窗口槽位（避免因死依赖占格对正常等待行误报窗口死锁），且自身永不可放行（不进入 ok）。

    通过可放行性不动点迭代：每轮将「所有 active 内依赖已解、且在所在每条清单剩余未完成列表中下标 < par
    （成组时同组活跃成员须同时满足）」的任务移入可解集 ok；收敛后，凡 par > 1 且剩余未完成数 > par 的清单，
    其前 par 格（窗口）已全部卡住、窗口外任务（索引 >= par）永远无法滑入窗口，返回 {清单下标: (win, outside)}。
    """
    act = set(active or ())
    gang_map = gangs or {}
    dead_set = set(skip_dead or ())
    rems = [[n for n in jobs if not (par and par > 1 and (proj, n) in dead_set)]
            for proj, jobs, _, par in lanes]
    node_deps = {}
    node_lanes = {}
    for i, (proj, jobs, deps, _par) in enumerate(lanes):
        dmap = deps or {}
        for n in jobs:
            k = (proj, n)
            node_lanes.setdefault(k, []).append(i)
            ds = node_deps.setdefault(k, set())
            for dep in dmap.get(n) or ():
                dk = (dep[0], dep[1])
                if dk in act:
                    ds.add(dk)
    nodes = set(node_lanes)
    ok = set()
    changed = True
    while changed:
        changed = False
        in_win = []
        for i, (proj, _jobs, _deps, par) in enumerate(lanes):
            p_eff = par if par and par > 1 else 1
            in_win.append({(proj, n) for n in rems[i][:p_eff]})
        ready = set()
        for k in nodes - ok:
            if k in dead_set:
                continue
            if not node_deps.get(k, set()).issubset(ok):
                continue
            if all(k in in_win[i] for i in node_lanes[k]):
                ready.add(k)
        if not ready:
            break
        add = set()
        for k in ready:
            mates = gang_map.get(k)
            if mates:
                grp = (set(mates) | {k}) & nodes
                if grp.issubset(ready | ok):
                    add.add(k)
            else:
                add.add(k)
        if not add:
            break
        ok |= add
        changed = True
        for i, (proj, _jobs, _deps, _par) in enumerate(lanes):
            rems[i] = [n for n in rems[i] if (proj, n) not in ok]
    out = {}
    for i, (_proj, _jobs, _deps, par) in enumerate(lanes):
        p_eff = par if par and par > 1 else 1
        if p_eff > 1 and len(rems[i]) > p_eff:
            out[i] = (rems[i][:p_eff], rems[i][p_eff:])
    return out


def cycle_wake_key(host, root, queue, names):
    """项目级依赖死锁（cycle）告警的唯一去重键（overview._cycle_wakes 与 waits.wait_check 共用）。"""
    uniq = sorted({str(n) for n in (names or ()) if n})
    loc = list_path(root, queue) if root and queue else (uniq[0] if uniq else "")
    return "cycle:%s:%s:%s" % (host or "", loc, ",".join(uniq))


def list_dep_marks(names, done, failed, running=()):
    """按清单正文中仍存在的任务名筛选实盘标记（与 worker.deps.Worker.list_state 同口径，排除孤立残留标记）。
    返回 (done_names, failed_names, pending_names)。"""
    present = set(names or ())
    d_set = set(done or ())
    f_set = set(failed or ())
    r_set = set(running or ())
    m_done = {n for n in present if n in d_set}
    m_failed = {n for n in present if n not in d_set and n in f_set}
    m_pending = {n for n in present if n not in d_set and n not in f_set} | r_set
    return m_done, m_failed, m_pending


def after_closure(parsed, project, roots, done=()):
    """计算同清单未完成行中经 after= 依赖传递指向 roots 的全部下游任务名（Python 3.8 纯标准库，唯一实现，#871）。

    严格规则：
    - 仅追踪强依赖 after=（job_hints(cmd)["deps"]），严格排除 afterany=（deps_any）；
    - 仅匹配同项目（dp == project）的依赖目标；
    - 跳过已完成行（nm in done）；
    - 按清单原有行顺序返回新增的下游任务名列表（不含 roots 自身，去重）。
    """
    proj = project or ""
    root_set = set(roots or ())
    done_set = set(done or ())
    order = []
    seen = set()
    deps_of = {}
    for _, nm, cmd, _ in (parsed or ()):
        if nm in done_set:
            continue
        if nm not in seen:
            seen.add(nm)
            order.append(nm)
        h = job_hints(cmd)
        ds = deps_of.setdefault(nm, set())
        for a in h["deps"]:
            dp, dn = job_key(a, proj)
            if dp == proj:
                ds.add(dn)
    closure = set(root_set)
    changed = True
    while changed:
        changed = False
        for nm in order:
            if nm in closure:
                continue
            if deps_of.get(nm) & closure:
                closure.add(nm)
                changed = True
    return [nm for nm in order if nm in closure and nm not in root_set]


def parse_deps_board(raw, now, *, stale_s=DEPS_BOARD_STALE_S, max_stale_s=86400):
    """解析看板下发的跨主机依赖状态快照 deps_board.json（Python 3.8 纯函数，唯一实现，#731）。

    输入格式（compact JSON）：
      {"v": 1, "t": <epoch>, "jobs": {proj: {name: {"s": "d"|"f"|"p", "h": hid, "t1"?: ts, "e"?: eta, "held"?: str, "st"?: st_t}}},
       "lanes": [{"p": proj, "h": hid, "jobs": [...], "deps"?: {name: [[dp, dn], ...]}, "par"?: int, "held"?: str}]}

    返回规整结构：
      {"valid": bool, "t": float, "age": float, "stale": bool, "expired": bool,
       "jobs": {(proj, name): {"st": "done"|"failed"|"pending", "host": str, "t1": float|None, "eta": float|None, "held": str|None, "st_t": float|None}},
       "lanes": [{"project": str, "host": str, "jobs": [...], "deps": {...}, "par": int, "held": str|None}]}
    """
    empty = {"valid": False, "t": 0.0, "age": 0.0, "stale": False, "expired": False, "jobs": {}, "lanes": []}
    if not isinstance(raw, dict):
        return empty
    if raw.get("v") not in (None, 1):
        return empty
    bt = raw.get("t")
    if not isinstance(bt, (int, float)) or isinstance(bt, bool):
        return empty
    bt = float(bt)
    age = max(0.0, float(now) - bt)
    stale = age > float(stale_s)
    expired = age > float(max_stale_s)
    st_map = {"d": "done", "f": "failed", "p": "pending", "done": "done", "failed": "failed", "pending": "pending"}
    jobs_out = {}
    raw_jobs = raw.get("jobs")
    if isinstance(raw_jobs, dict):
        for proj, pmap in raw_jobs.items():
            if not isinstance(proj, str) or not proj or not isinstance(pmap, dict):
                continue
            for nm, item in pmap.items():
                if not isinstance(nm, str) or not nm or not isinstance(item, dict):
                    continue
                st = st_map.get(item.get("s"))
                if not st:
                    continue
                if st == "pending" and expired:
                    continue
                h = item.get("h")
                host = str(h) if isinstance(h, str) and h else ""
                t1 = item.get("t1")
                t1 = float(t1) if isinstance(t1, (int, float)) and not isinstance(t1, bool) else None
                eta = item.get("e")
                eta = float(eta) if isinstance(eta, (int, float)) and not isinstance(eta, bool) else None
                st_t = item.get("st")
                st_t = float(st_t) if isinstance(st_t, (int, float)) and not isinstance(st_t, bool) else None
                held = item.get("held")
                held = str(held) if isinstance(held, str) and held else None
                jobs_out[(proj, nm)] = {
                    "st": st,
                    "host": host,
                    "t1": t1,
                    "eta": eta,
                    "held": held,
                    "st_t": st_t,
                }
    lanes_out = []
    raw_lanes = raw.get("lanes")
    if not expired and isinstance(raw_lanes, list):
        for ln in raw_lanes:
            if not isinstance(ln, dict):
                continue
            proj = ln.get("p") or ln.get("project")
            jlist = ln.get("jobs")
            if not isinstance(proj, str) or not proj or not isinstance(jlist, list) or not jlist:
                continue
            clean_jobs = [str(x) for x in jlist if isinstance(x, str) and x]
            if not clean_jobs:
                continue
            h = ln.get("h") or ln.get("host")
            host = str(h) if isinstance(h, str) and h else ""
            raw_deps = ln.get("deps") if isinstance(ln.get("deps"), dict) else {}
            deps_out = {}
            for dn, ds in raw_deps.items():
                if isinstance(dn, str) and isinstance(ds, list):
                    clean_ds = [[str(x[0]), str(x[1])] for x in ds if isinstance(x, (list, tuple)) and len(x) >= 2 and x[0] and x[1]]
                    if clean_ds:
                        deps_out[dn] = clean_ds
            raw_any = ln.get("deps_any") if isinstance(ln.get("deps_any"), dict) else {}
            deps_any_out = {}
            for dn, ds in raw_any.items():
                if isinstance(dn, str) and isinstance(ds, list):
                    clean_ds = [[str(x[0]), str(x[1])] for x in ds if isinstance(x, (list, tuple)) and len(x) >= 2 and x[0] and x[1]]
                    if clean_ds:
                        deps_any_out[dn] = clean_ds
            par = ln.get("par")
            par = int(par) if isinstance(par, int) and not isinstance(par, bool) and par > 1 else 1
            held = ln.get("held")
            held = str(held) if isinstance(held, str) and held else None
            row_out = {
                "project": proj,
                "host": host,
                "jobs": clean_jobs,
                "deps": deps_out,
                "par": par,
                "held": held,
                # 可删（#870 滚动升级兼容）：未带 da 与 deps_any 的旧版看板/worker 元数据视为边类型未知；
                # 各台 worker 与主备看板升级并写过一轮状态后不再触发，2026-12-22 后可删（见 docs/concepts.md「现有的兼容代码」）
                "deps_typed": bool(ln.get("da")) or ("deps_any" in ln),
            }
            if deps_any_out:
                row_out["deps_any"] = deps_any_out
            lanes_out.append(row_out)
    return {
        "valid": True,
        "t": bt,
        "age": age,
        "stale": stale,
        "expired": expired,
        "jobs": jobs_out,
        "lanes": lanes_out,
    }


def merge_dep_state(
    board_done,
    board_failed,
    board_pending,
    disk_done,
    disk_failed,
    disk_pending,
    *,
    board_jobs=None,
    board_t=0.0,
    board_stale=False,
    local_ts=None,
    local_marks=None,
    self_host=None,
    peer_hosts=None,
    board_used=None,
):
    """合并看板快照（含 deps_board 中转状态）与本地/同盘实盘的依赖状态表 {(project, name): 'done'|'failed'|'pending'|'stale'}（Python 3.8 纯函数）。

    - 兼容既有 6 位置参数（queuectl / worker.ops）：实盘标记覆盖旧快照（冲突按 failed 保守），实盘 pending 盖过历史结果；
    - 传入 board_jobs（来自 parse_deps_board，Worker.dep_state 消费）时：
      1. 跳过来源为本机（self_host）或同盘在用同伴（peer_hosts）的条目；
      2. 本机/同盘 pending（disk_pending）始终优先；
      3. 外部 pending 盖过本机旧终态，除非本机用量记录结束时刻 local_ts[k] 严格晚于 board_t；
      4. 双侧均为终态时按时间戳 t1 较新者胜出（非陈旧且存在明确更新 t1 时允许外部覆盖本机）；
      5. 陈旧边界（board_stale=True，fail-closed）：看板中转的 done 降级为 'stale'（不放行），
         failed 仍保留 'failed' 阻断 after=（afterany= 由调用方结合 board_stale 拒绝放行）；
      6. 若传入集合 board_used，凡最终状态由 board_jobs 决定或覆盖的键均写入 board_used，供调用方精确区分陈旧外部来源与本地来源。"""
    if board_jobs is None:
        idx = {}
        for x in (board_done or ()):
            idx[(x[0], x[1])] = "done"
        for x in (board_failed or ()):
            idx[(x[0], x[1])] = "failed"
        for x in (board_pending or ()):
            idx[(x[0], x[1])] = "pending"
        for x in (disk_done or ()):
            idx[(x[0], x[1])] = "done"
        for x in (disk_failed or ()):
            idx[(x[0], x[1])] = "failed"
        for x in (disk_pending or ()):
            idx[(x[0], x[1])] = "pending"
        return idx

    idx = {}
    for x in (disk_done or ()):
        idx[(x[0], x[1])] = "done"
    for x in (disk_failed or ()):
        idx[(x[0], x[1])] = "failed"
    d_pend = {(x[0], x[1]) for x in (disk_pending or ())}
    for k in d_pend:
        idx[k] = "pending"

    skip_hosts = set(peer_hosts or ())
    if self_host:
        skip_hosts.add(self_host)
    lts = local_ts or {}
    lmarks = set(local_marks or ())
    bt = float(board_t or 0.0)

    def _set_from_board(key, val):
        idx[key] = val
        if board_used is not None:
            board_used.add(key)

    for k, bj in (board_jobs or {}).items():
        if not isinstance(bj, dict):
            continue
        bh = bj.get("host") or ""
        if bh and bh in skip_hosts:
            continue
        bst = bj.get("st")
        if bst not in ("done", "failed", "pending"):
            continue
        if k in d_pend:
            continue
        cur = idx.get(k)
        if bst == "pending":
            lt = lts.get(k)
            if cur in ("done", "failed") and lt is not None and bt > 0.0 and lt > bt:
                continue
            _set_from_board(k, "pending")
            continue
        if cur is None:
            if board_stale:
                _set_from_board(k, "failed" if bst == "failed" else "stale")
            else:
                _set_from_board(k, bst)
            continue
        bt1 = bj.get("t1")
        lt1 = lts.get(k)
        if board_stale:
            if bst == "failed" and bt1 is not None and (lt1 is None or bt1 > lt1) and k not in lmarks:
                _set_from_board(k, "failed")
            continue
        if bt1 is not None and lt1 is not None and bt1 > lt1:
            _set_from_board(k, bst)
        elif bt1 is not None and lt1 is None and k not in lmarks:
            _set_from_board(k, bst)
    return idx


# ---------- 调度与资源计算 ----------
def overrun_left(el):
    """剩余时长说不准时的估计（秒）：已跑 el 秒的 OVER_FRAC、至少 OVER_MIN_S，不当“马上结束”。"""
    return max(OVER_MIN_S, OVER_FRAC * el)


def merge_spans(spans, a, b):
    """合并一个竞争期时间切片 [a, b]（epoch 秒，整数取整）进有序不重叠区间表 [[s, e], ...]（#797）。
    只保留 b > a 的有效区间；与相邻或重叠区间（间隔 <= 1 秒，容忍四舍五入抖动）自动合并，返回新列表。"""
    s, e = round(a), round(b)
    out = [list(x) for x in (spans or ()) if isinstance(x, (list, tuple)) and len(x) == 2 and x[1] > x[0]]
    if e <= s:
        return out
    if out and out[-1][0] <= s <= out[-1][1] + 1:
        if e > out[-1][1]:
            out[-1][1] = e
        return out
    if not out or s > out[-1][1] + 1:
        out.append([s, e])
        return out
    out.append([s, e])
    out.sort(key=lambda x: (x[0], x[1]))
    merged = [out[0]]
    for x in out[1:]:
        if x[0] <= merged[-1][1] + 1:
            if x[1] > merged[-1][1]:
                merged[-1][1] = x[1]
        else:
            merged.append(x)
    return merged


def person_use(pol, use):
    """各人员键（pol["own"]）名下几个项目的用量之和 {人员键: 卡·时}；没写人员键的项目合在键 None 下。
    worker 放行顺序（fair_key）、算力池（pool.py）与看板调度卡（overview.sched_view）共用。"""
    own, out = pol.get("own") or {}, {}
    for q, v in use.items():
        out[own.get(q)] = out.get(own.get(q), 0.0) + v
    return out


def pick_share(sts, scope=None):
    """看板从几台 worker 状态里取一份公平份额 share（#683）：池成员算的只含池成员主机的用量（share 带 pool：池 id），
    池外主机算的含同一 worker_home 下所有主机（不带 pool），几处各取“最新一份”会在两种口径之间来回跳，所以按口径取。
    scope：池 id 取这个池的；None 取池外口径的；"*" 有池口径的取报的主机最多的那个池（相同按池 id），没有再取池外口径。
    同口径里取 t 最新的一份；没有同口径的（旧 worker 还没写 pool）退回全部里最新的一份；都没带 share 时为 {}。
    调度卡（overview.sched_view）用。"""
    sts = [s for s in sts if isinstance(s, dict) and isinstance(s.get("share"), dict)]
    if not sts:
        return {}
    if scope == "*":
        n = {}
        for s in sts:
            k = s["share"].get("pool")
            if k:
                n[k] = n.get(k, 0) + 1
        scope = min(n, key=lambda k: (-n[k], k)) if n else None
    hit = [s for s in sts if s["share"].get("pool") == scope] or sts
    return max(hit, key=lambda s: s.get("t") or 0)["share"]


def merge_pool_shares(sts):
    """合并多算力池的公平份额 share（#800，复用 pick_share）：
    - 若 sts 中存在带非空 share.pool 的主机，按池 id 去重取每个池最新一份 share，
      因单机单池互斥、各池 pool_hosts 两两不相交，各池 share.use 按项目累加得到全池聚合 use，
      wait_cap_min / half_life_h / weight 取这些池最新一份 share，返回 (merged_share, sorted_pool_ids, by_pool)；
    - 若没有任何带 share.pool 的主机，退回 pick_share(sts, None)，返回 (share, [], {})。"""
    sts = [s for s in sts if isinstance(s, dict) and isinstance(s.get("share"), dict)]
    if not sts:
        return {}, [], {}
    pids = sorted({str(s["share"]["pool"]) for s in sts if s["share"].get("pool")})
    if not pids:
        return pick_share(sts, None), [], {}
    by_pool = {pid: pick_share(sts, pid) for pid in pids}
    if len(pids) == 1:
        return dict(by_pool[pids[0]]), pids, by_pool
    pool_sts = [s for s in sts if str(s["share"].get("pool") or "") in by_pool]
    latest = max(pool_sts, key=lambda s: s.get("t") or 0)["share"]
    use, cuse = {}, {}
    any_cuse = False
    for pid in pids:
        ps = by_pool[pid]
        for proj, v in (ps.get("use") or {}).items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                use[proj] = use.get(proj, 0.0) + float(v)
        has_c = isinstance(ps.get("cuse"), dict)
        if has_c:
            any_cuse = True
        src_c = ps["cuse"] if has_c else (ps.get("use") or {})
        for proj, v in src_c.items():
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                cuse[proj] = cuse.get(proj, 0.0) + float(v)
    use = {k: round(v, 6) for k, v in use.items()}
    out = {**latest, "use": use, "pool": True, "contended": any(bool(by_pool[pid].get("contended")) for pid in pids)}
    if any_cuse:
        out["cuse"] = {k: round(v, 6) for k, v in cuse.items()}
    return out, pids, by_pool


def mem_unevictable(use, active_file, inactive_file):
    """容器里收不回的内存（字节）：cgroup 用量 − 文件页（活跃 + 不活跃页缓存）。
    v1 是 memory.usage_in_bytes − total_active_file − total_inactive_file，
    v2 是 memory.current − active_file − inactive_file。含匿名页、shmem 与记到 cgroup 的内核内存。
    worker 的 host_info 与看板组内服务器解析（fleet.parse）共用。"""
    return max(0, use - active_file - inactive_file)


def proc_tree(procs, roots, *, pgids=(), exclude=()):
    """roots 里的进程与它们的子孙（procs 进程表里有的；不在表里的根不算）。
    pgids 给了时，procs 里 pgid 在 pgids 里的进程也并作起点一起展开其子孙；
    exclude 里的进程及其子孙（遇到 roots 中不在 exclude 里的进程时停住，不误伤嵌套子任务）不纳入。
    worker 任务与保活进程树、看板组内服务器保活进程树（fleet.analyze）共用。"""
    kids = {}
    for pid, p in procs.items():
        kids.setdefault(p["ppid"], []).append(pid)
    excl = set()
    if exclude:
        excl_in = set(exclude)
        keep = set(roots) - excl_in
        etodo = list(excl_in)
        while etodo:
            x = etodo.pop()
            if x not in excl and x not in keep:
                excl.add(x)
                etodo += kids.get(x, [])
    pg = set(pgids) if pgids else set()
    todo = [pid for pid in roots if pid in procs and pid not in excl]
    if pg:
        todo += [pid for pid, p in procs.items() if p.get("pgid") in pg and pid not in excl]
    out, seen = [], set()
    while todo:
        x = todo.pop()
        if x not in seen and x not in excl:
            seen.add(x)
            out.append(x)
            todo += kids.get(x, [])
    return out


def script_arg(args, cwd):
    """shell 或 python 进程跑的脚本：(脚本路径（相对路径按工作目录 cwd 还原、normpath）、"-c"、"-s" 或 "-m 模块", 下一个参数的位置)；
    不是这两种解释器、交互 shell 与 REPL 为 None。
    worker 的看门狗（script_of）与 ka.sh 认保活（ka_owned）、看板组内服务器（fleet._abs_script）共用。"""
    if not args or not INTERP.match(os.path.basename(args[0])):
        return None
    py = os.path.basename(args[0]).startswith("python")
    takes = ("-W", "-X") if py else ("-o", "-O")       # 带一个参数的选项
    i = 1
    while i < len(args) and args[i].startswith("-") and args[i] != "-":
        a = args[i]
        if a == "--":
            i += 1
            break
        if not a.startswith("--") and a.endswith("c"):     # -c、bash -lc、python -uc：代码在下一个参数
            return "-c", i + 1
        if py and a == "-m":
            return "-m " + (args[i + 1] if i + 1 < len(args) else ""), i + 2
        if not py and a == "-s":                           # bash -s：脚本从标准输入来，只看得到命令行
            return "-s", i + 1
        i += 2 if a in takes else 1
    if i >= len(args):
        return None
    return posixpath.normpath(posixpath.join(cwd, args[i])), i + 1


# ---------- 他项聚合负载（#197：fit --list 与 labmon status 共用，绝不暴露他人项目名/任务名） ----------
def _match_proj(p, project):
    if p is None or project is None:
        return False
    if isinstance(project, (set, frozenset, tuple, list)):
        return p in project
    return p == project


def other_load(st, project):
    """统计一台主机 status.json 上除 project（单个项目 id、项目集合或 None）外其他项目的聚合负载：
    返回 {"running": 在跑数（不含占位）, "queued": 排队数（不含占位、不含暂停清单）, "until": 预计最晚忙到时刻（epoch 秒或 None）}。
    project 可为单个项目 id、None（统计全部）或项目 id 集合（供 users._clean_host / worker.cli.format_status 计算普通用户脱敏汇总）。
    支持读取已脱敏状态中的匿名聚合字段 status.other_load（仅含 queued/until 纯数字），绝不暴露他人项目名或任务名。"""
    if not isinstance(st, dict):
        return {"running": 0, "queued": 0, "until": None}
    run_n = 0
    run_lane, run_pn = {}, {}
    for j in st.get("running") or []:
        if not isinstance(j, dict):
            continue
        p, n = j.get("project"), j.get("name")
        if _match_proj(p, project) or j.get("hold") or is_hold(n):
            continue
        run_n += 1
        lk = (p, j.get("root"), j.get("queue"), n)
        run_lane[lk] = run_lane.get(lk, 0) + 1
        pk = (p, n)
        run_pn[pk] = run_pn.get(pk, 0) + 1
    q_todo = 0
    rem_lane, rem_pn = dict(run_lane), dict(run_pn)
    paused_lanes = set()
    for item in st.get("todo") or []:
        if not isinstance(item, dict):
            continue
        p = item.get("project")
        if _match_proj(p, project):
            continue
        if item.get("held") in ("paused", "pause"):
            paused_lanes.add((p, item.get("root"), item.get("queue")))
            continue
        if pool_backlog(item):                    # 共享清单的积压不算哪一台的（在跑的已按 running 计）
            continue
        root, queue = item.get("root"), item.get("queue")
        for n in item.get("jobs") or []:
            if is_hold(n):
                continue
            lk = (p, root, queue, n)
            pk = (p, n)
            if rem_lane.get(lk, 0) > 0:
                rem_lane[lk] -= 1
                if rem_pn.get(pk, 0) > 0:
                    rem_pn[pk] -= 1
                continue
            if root is not None and rem_lane.get((p, None, None, n), 0) > 0:
                rem_lane[(p, None, None, n)] -= 1
                if rem_pn.get(pk, 0) > 0:
                    rem_pn[pk] -= 1
                continue
            if root is None and rem_pn.get(pk, 0) > 0:
                rem_pn[pk] -= 1
                continue
            q_todo += 1
    q_plan, until = 0, None
    for ln in (st.get("plan") or {}).get("lanes") or []:
        if not isinstance(ln, dict):
            continue
        lp = ln.get("project")
        if _match_proj(lp, project):
            continue
        is_paused = (lp, ln.get("root"), ln.get("queue")) in paused_lanes
        for j in ln.get("jobs") or []:
            if not isinstance(j, dict) or is_hold(j.get("name")):
                continue
            if (is_paused and not j.get("run")) or pool_backlog(ln, j.get("run")):
                continue
            if not j.get("run"):
                q_plan += 1
            t1 = j.get("t1")
            if isinstance(t1, (int, float)) and not isinstance(t1, bool) and t1 > 0:
                until = float(t1) if until is None or float(t1) > until else until
    q_wait = 0
    for w in st.get("waiting") or []:
        if not isinstance(w, dict):
            continue
        p, n = w.get("project"), w.get("name")
        if not n or _match_proj(p, project) or w.get("held") in ("paused", "pause") or is_hold(n):
            continue
        if (p, w.get("root"), w.get("queue")) in paused_lanes:
            continue
        q_wait += 1
    queued = max(q_todo, q_plan, q_wait)
    agg = st.get("other_load")
    if isinstance(agg, dict):
        q_extra = int(agg.get("queued") or 0)
        if q_extra > 0:
            queued += q_extra
        au = agg.get("until")
        if isinstance(au, (int, float)) and not isinstance(au, bool) and au > 0:
            until = float(au) if until is None or float(au) > until else until
    return {"running": run_n, "queued": queued, "until": until}


def barrier_of(st):
    """一台主机的状态 st（status.json）里此刻的屏障：上一轮 admit 里卡在资源上又等满 wait_cap（或等满防饿死门槛排到最前）的那一格（waiting 里 pos.barrier），
    没有为 None。它在等的资源是为它腾的：新来的（算力池搬来的、挪来的）只有预计在它放行前（pos.until）跑完的才放，
    所以看板侧数“这台有空卡可接”时不把有屏障的主机算进去，能不能回填由 fit（FitHost.queue_block，同真放行的 admit）判（#592）。"""
    for w in (st or {}).get("waiting") or []:
        if isinstance(w, dict) and isinstance(w.get("pos"), dict) and w["pos"].get("barrier"):
            return w
    return None


def other_load_text(load, now=None, show_until=False):
    """把 other_load 的结果格式化成极短聚合提示（无他项负载时返回空串）。
    例：'他项 2 跑/8 排'；show_until=True 且有未来预计结束时：'他项 2 跑/8 排，忙至 23:40'（跨天附月-日）。"""
    if not isinstance(load, dict):
        return ""
    r, q = int(load.get("running") or 0), int(load.get("queued") or 0)
    if r <= 0 and q <= 0:
        return ""
    parts = []
    if r > 0:
        parts.append("%d 跑" % r)
    if q > 0:
        parts.append("%d 排" % q)
    s = "他项 " + "/".join(parts)
    until = load.get("until")
    if show_until and isinstance(until, (int, float)) and not isinstance(until, bool) and until > 0:
        if now is None or until > now:
            lt = time.localtime(until)
            same_day = now is not None and lt[:3] == time.localtime(now)[:3]
            s += "，忙至 " + time.strftime("%H:%M" if same_day else "%m-%d %H:%M", lt)
    return s


# ---------- Agent 同步两级内容哈希与清单级增量合并（#572，唯一实现，Python 3.8 纯函数） ----------
def sync_content_hash(obj, *, ignore_keys=()):
    """计算 JSON 对象的确定性内容 SHA-256 哈希（唯一实现，#572）。
    ignore_keys 非空且 obj 为 dict 时，剔除指定顶层易变键后再规范化序列化。"""
    if ignore_keys and isinstance(obj, dict):
        skip = set(ignore_keys)
        data = {k: v for k, v in obj.items() if k not in skip}
    else:
        data = obj
    raw = json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def probe_queue_hashes(probe):
    """probe['queues'] 各清单条目的确定性 SHA-256 映射 {queue_key: sha256}（唯一实现，#572）。"""
    qs = probe.get("queues") if isinstance(probe, dict) else None
    if not isinstance(qs, dict):
        return {}
    return {k: sync_content_hash(v) for k, v in qs.items() if isinstance(k, str)}


def probe_hashes(probe, queue_shas=None):
    """整份 probe 的哈希与各清单哈希 (probe_sha, {queue_key: sha256})（唯一实现，#572）；非 dict 返回 (None, {})。
    整份哈希 = 顶层除采集时刻 t 外的字段、queues 换成各清单哈希后的哈希：每条清单正文只序列化一次；
    增量合并时未变清单直接沿用已核对过的哈希（queue_shas），不再整份重算。"""
    if not isinstance(probe, dict):
        return None, {}
    if queue_shas is None:
        queue_shas = probe_queue_hashes(probe)
    top = {k: v for k, v in probe.items() if k != "t"}
    if isinstance(top.get("queues"), dict):
        top["queues"] = queue_shas
    return sync_content_hash(top), queue_shas


def build_probe_delta(probe, acked_queue_shas, queue_shas=None):
    """按清单键级摘要构造 probe 增量载荷（唯一实现，#572）。queue_shas 是本轮已算好的 probe_queue_hashes(probe)，不给就现算。
    返回 (payload_probe, unchanged_queues, is_delta)：
    - 至少有 1 条清单与 acked_queue_shas 一致时启用增量（is_delta=True）：payload_probe['queues'] 只留新增/变动清单正文，
      unchanged_queues 记 {queue_key: sha256}；已删除清单不在两者并集中，服务端合并时自动剔除；
    - 无可跳过清单或入参非 dict 时回退全量（is_delta=False）。"""
    if not isinstance(probe, dict) or not isinstance(acked_queue_shas, dict) or not acked_queue_shas:
        return probe, {}, False
    qs = probe.get("queues")
    if not isinstance(qs, dict) or not qs:
        return probe, {}, False
    if queue_shas is None:
        queue_shas = probe_queue_hashes(probe)
    changed = {}
    unchanged = {}
    for qk, qv in qs.items():
        qsha = queue_shas.get(qk) if isinstance(qk, str) else None
        if qsha is not None and acked_queue_shas.get(qk) == qsha:
            unchanged[qk] = qsha
        else:
            changed[qk] = qv
    if not unchanged:
        return probe, {}, False
    delta_probe = dict(probe)
    delta_probe["queues"] = changed
    return delta_probe, unchanged, True


def merge_probe_delta(prev_probe, delta_probe, unchanged_queues, *, expected_probe_sha=None, prev_queue_shas=None):
    """把客户端上报的清单级增量 probe 并到服务端上次落盘的 prev_probe 上并校验零漂移（唯一实现，#572）。
    返回 (merged_probe, probe_sha, queue_shas, error_reason)，出错时前三项为 None：
    - 合并后的 queues 键集严格等于 delta_probe['queues'] ∪ unchanged_queues，已删除清单自动剔除；
    - 每条 unchanged_queues 须在 prev_probe['queues'] 里且哈希一致（prev_queue_shas 是落盘时算好的，一致就不重算）；
    - 只对变动清单算哈希，整份哈希由各清单哈希合成（probe_hashes）；给了 expected_probe_sha 时须一致。"""
    if not isinstance(delta_probe, dict) or not isinstance(unchanged_queues, dict):
        return None, None, None, "probe_delta 格式非法"
    delta_qs = delta_probe.get("queues")
    if delta_qs is not None and not isinstance(delta_qs, dict):
        return None, None, None, "probe.queues 格式非法"
    merged_qs = dict(delta_qs) if isinstance(delta_qs, dict) else {}
    merged_shas = {k: sync_content_hash(v) for k, v in merged_qs.items() if isinstance(k, str)}
    if unchanged_queues:
        if not isinstance(prev_probe, dict) or not isinstance(prev_probe.get("queues"), dict):
            return None, None, None, "缺少上次落盘 probe 基线"
        prev_qs = prev_probe["queues"]
        cached_shas = prev_queue_shas if isinstance(prev_queue_shas, dict) else {}
        for qk, want_sha in unchanged_queues.items():
            if not isinstance(qk, str) or not isinstance(want_sha, str) or not want_sha:
                return None, None, None, "probe_unchanged_queues 项格式非法"
            if qk in merged_qs:
                return None, None, None, "清单键同时出现在变动集与未变集：%s" % qk
            if qk not in prev_qs:
                return None, None, None, "服务端缺失清单基线：%s" % qk
            if cached_shas.get(qk) != want_sha and sync_content_hash(prev_qs[qk]) != want_sha:
                return None, None, None, "清单哈希失配：%s" % qk
            merged_qs[qk] = prev_qs[qk]
            merged_shas[qk] = want_sha
    merged = dict(delta_probe)
    merged["queues"] = merged_qs
    probe_sha, _ = probe_hashes(merged, merged_shas)
    if expected_probe_sha is not None and probe_sha != expected_probe_sha:
        return None, None, None, "合并后 probe 整份哈希失配"
    return merged, probe_sha, merged_shas, None


# ---------- 统一任务只读环境变量（#690 E1 / #721，唯一实现，Python 3.8 纯函数） ----------
TASK_ENV_KEYS = ("LABMON_PROJ", "LABMON_SHARED")


def _abs_task_path(path):
    """将任务环境变量路径规整为绝对路径（兼容 POSIX / macOS / Windows 盘符与 UNC 路径）：
    - None 或全空白返回 ""；
    - Windows 盘符（C:/...、C:\\...）或 UNC（\\\\srv\\share）在非 Windows 宿主上直接按跨平台规则规整，
      避免在 POSIX 宿主离线测试或仿真路径时被 os.path.abspath 错拼 cwd；
    - 其余走 os.path.abspath(os.path.expanduser(...))。"""
    if path is None:
        return ""
    s = str(path).strip()
    if not s:
        return ""
    if os.name != "nt" and (WIN_DRIVE_RE.match(s) or s.startswith("\\\\")):
        return norm_path(s)
    return os.path.abspath(os.path.expanduser(s))


def task_env(proj_root, shared_root=None):
    """构造任务子进程只读环境变量（#690 E1 / #721，唯一实现，worker 与 labmon_ephemeral 共用）：
    - LABMON_PROJ：当前任务所属项目在本机上的项目工作目录绝对路径；
    - LABMON_SHARED：当前主机可访问的共享盘根路径（共享盘主机为共享盘根；独立本机盘主机为空字符串 ""；
      Colab 挂 --drive-root 时为挂载的 Drive 根绝对路径，否则为 ""）。绝不虚构不存在的共享路径。"""
    return {
        "LABMON_PROJ": _abs_task_path(proj_root),
        "LABMON_SHARED": _abs_task_path(shared_root),
    }


def apply_task_env(env, proj_root, shared_root=None, *, case_insensitive=False):
    """向任务子进程环境字典原地写入只读变量 LABMON_PROJ 与 LABMON_SHARED（唯一实现，#721）。
    - case_insensitive=True（Windows）时先清除大小写变体再写规范大写键，避免双键冲突；
    - 无共享盘时显式设为 ""，既覆盖外层残留脏值又兼容 bash `set -u` 下 `[ -n "$LABMON_SHARED" ]`。"""
    vals = task_env(proj_root, shared_root)
    if case_insensitive:
        want = {k.lower() for k in vals}
        for existing in list(env.keys()):
            if isinstance(existing, str) and existing.lower() in want:
                env.pop(existing, None)
    env.update(vals)
    return env


# ---------- 统一任务运行阶段（PHASE）解析与汇总（#576、#786，唯一实现，Python 3.8 纯函数） ----------
PHASES = ("provisioning", "staging", "running", "postprocess", "grace")
PHASE_SET = frozenset(PHASES)
PHASE_RE = re.compile(r"^PHASE\s+(provisioning|staging|running|postprocess|grace)(?:\s|$)")
LOG_START_RE = re.compile(r"===== .* 开始（")   # 任务日志里每次开跑的分隔行（与 worker / probe.py 同一口径）


def normalize_phase(raw, *, allow_none=True):
    """校验并规范化任务/实例运行阶段（唯一实现，Python 3.8 兼容）：
    允许 provisioning / staging / running / postprocess / grace（大小写不敏感）；非法抛出 ValueError。"""
    if raw is None:
        if allow_none:
            return None
        raise ValueError("phase 不能为空")
    if not isinstance(raw, str):
        raise ValueError("phase 须为字符串")
    s = raw.strip().lower()
    if not s:
        if allow_none:
            return None
        raise ValueError("phase 不能为空")
    if s not in PHASE_SET:
        raise ValueError("phase 无效（仅支持 %s）：%r" % ("/".join(PHASES), raw))
    return s


def parse_phase(line):
    """从单行日志解析行首 `PHASE <provisioning|staging|running|postprocess|grace>` 阶段切换标记（唯一实现）。"""
    if not isinstance(line, str):
        return None
    m = PHASE_RE.search(line)
    if not m:
        return None
    return m.group(1).lower()


def read_log_phase(path, *, block_bytes=65536, max_scan_bytes=64 * 1024 * 1024, end_pos=None):
    """从任务日志文件逆向分块读取最新一次开跑分隔行（LOG_START_RE）之后的最后一条合法 PHASE 行（唯一实现，#786）。

    - 逆向按 block_bytes 读盘，命中最后一条 PHASE 行或遇到最新一次开跑分隔行即立刻停止，内存恒定 O(block_bytes)；
    - 兼容 \\r 覆盖进度条与 \\n 换行；忽略 `grace`（grace 仅由实例失败保修 grace_until 派生）；
    - end_pos 可选：只扫描 [0, end_pos) 区间（供 read_log_phase_cached 首次建缓存跳过末尾未完成半行）；
    - 文件不存在、不可读或本次开跑尚未打印 PHASE 行时返回 None。"""
    if not path:
        return None
    try:
        size = os.path.getsize(path)
    except OSError:
        return None
    limit = size if end_pos is None else min(size, max(0, int(end_pos)))
    if limit <= 0:
        return None
    try:
        with open(path, "rb") as fh:
            pos = limit
            scanned = 0
            carry = b""
            while pos > 0 and scanned < max_scan_bytes:
                step = min(block_bytes, pos, max_scan_bytes - scanned)
                pos -= step
                scanned += step
                fh.seek(pos)
                chunk = fh.read(step)
                if not chunk:
                    break
                buf = chunk + carry
                if pos > 0:
                    nl = buf.find(b"\n")
                    if nl < 0:
                        nl = buf.find(b"\r")
                    if nl >= 0:
                        carry = buf[:nl + 1]
                        body = buf[nl + 1:]
                    else:
                        carry = buf
                        continue
                else:
                    carry = b""
                    body = buf
                text = body.decode("utf-8", errors="replace").replace("\r", "\n")
                for raw_line in reversed(text.splitlines()):
                    clean = raw_line.strip()
                    if not clean:
                        continue
                    if LOG_START_RE.match(clean):
                        return None
                    ph = parse_phase(clean)
                    if ph is not None and ph != "grace":
                        return ph
            if carry:
                text = carry.decode("utf-8", errors="replace").replace("\r", "\n")
                for raw_line in reversed(text.splitlines()):
                    clean = raw_line.strip()
                    if not clean:
                        continue
                    if LOG_START_RE.match(clean):
                        return None
                    ph = parse_phase(clean)
                    if ph is not None and ph != "grace":
                        return ph
    except OSError:
        return None
    return None


_PHASE_TAIL_MAX = 1024  # 末尾未换行短半行回退上限（PHASE 行极短；超过此长度的无换行行直接推进 offset 避免重复重读）


def _apply_phase_line(phase, raw_bytes):
    """按单行字节更新阶段（LOG_START_RE 重置为 None；合法非 grace PHASE 更新；其余保持原值）。"""
    clean = raw_bytes.decode("utf-8", errors="replace").strip()
    if not clean:
        return phase
    if LOG_START_RE.match(clean):
        return None
    ph = parse_phase(clean)
    if ph is not None and ph != "grace":
        return ph
    return phase


def _tail_unterminated(fh, size, max_pending=_PHASE_TAIL_MAX):
    """定位文件末尾最后一个 \\n/\\r 之后的未完成短半行，返回 (committed_off, partial_bytes)：
    - 若末尾为换行符或未完成行超过 max_pending（超长无换行行），推进 committed_off = size 且 partial = b""；
    - 否则 committed_off 停在该短半行行首，供下轮追加时从行首完整解析。"""
    if size <= 0:
        return 0, b""
    start = max(0, size - max_pending)
    fh.seek(start)
    tail = fh.read(size - start)
    sep = max(tail.rfind(b"\n"), tail.rfind(b"\r"))
    if sep >= 0:
        partial = tail[sep + 1:]
        return (start + sep + 1, partial) if partial else (size, b"")
    if start == 0 and len(tail) <= max_pending:
        return 0, tail
    return size, b""


def read_log_phase_cached(path, entry=None, *, block_bytes=65536, max_scan_bytes=64 * 1024 * 1024):
    """带文件签名缓存与追加增量解析的日志 PHASE 读取（唯一实现，#786）：
    统一状态不变式：
    - entry["phase"] 仅记录 offset 之前所有已完成换行行的阶段；
    - entry["offset"] 停在末尾未完成短半行（<= 1 KiB）的行首（超长无换行行直接推进至 size 防重复重读）；
    - entry["eff_phase"] 为含当前短半行即时判定的有效返回值；文件签名未变时直接命中缓存零读盘（含 None 负缓存）；
    - 纯追加时仅从 entry["offset"] 增量读取新增字节；首次建缓存、换 inode 或截断时同样保留末尾短半行，不漏分片写入的 PHASE 行。
    返回 (phase, new_entry)，文件不存在/不可读时返回 (None, None)。"""
    if not path:
        return None, None
    try:
        st = os.stat(path)
    except OSError:
        return None, None
    dev = getattr(st, "st_dev", 0)
    ino = getattr(st, "st_ino", 0)
    size = int(st.st_size)
    mtime_ns = int(getattr(st, "st_mtime_ns", int(st.st_mtime * 1e9)))
    if size <= 0:
        return None, {
            "dev": dev, "ino": ino, "size": 0, "mtime_ns": mtime_ns,
            "offset": 0, "phase": None, "eff_phase": None,
        }
    if (
        isinstance(entry, dict)
        and entry.get("dev") == dev
        and entry.get("ino") == ino
        and entry.get("size") == size
        and entry.get("mtime_ns") == mtime_ns
    ):
        return entry.get("eff_phase"), entry
    if (
        isinstance(entry, dict)
        and entry.get("dev") == dev
        and entry.get("ino") == ino
        and isinstance(entry.get("offset"), int)
        and 0 <= entry["offset"] <= size
    ):
        committed_off = entry["offset"]
        phase = entry.get("phase")
        try:
            with open(path, "rb") as fh:
                fh.seek(committed_off)
                pending = b""
                pending_start = committed_off
                while True:
                    chunk = fh.read(block_bytes)
                    if not chunk:
                        break
                    buf = pending + chunk
                    sep = max(buf.rfind(b"\n"), buf.rfind(b"\r"))
                    if sep >= 0:
                        complete = buf[:sep + 1]
                        for raw_line in complete.replace(b"\r", b"\n").splitlines():
                            phase = _apply_phase_line(phase, raw_line)
                        committed_off = pending_start + sep + 1
                        pending = buf[sep + 1:]
                        pending_start = committed_off
                    else:
                        pending = buf
                        if len(pending) > _PHASE_TAIL_MAX:
                            # 超长无换行行不可能是 PHASE 行，直接推进 offset 防每轮重读
                            committed_off = pending_start + len(pending)
                            pending = b""
                            pending_start = committed_off
            if pending and len(pending) <= _PHASE_TAIL_MAX:
                eff_phase = _apply_phase_line(phase, pending)
                next_off = pending_start
            else:
                eff_phase = phase
                next_off = pending_start + len(pending)
            return eff_phase, {
                "dev": dev, "ino": ino, "size": size, "mtime_ns": mtime_ns,
                "offset": next_off, "phase": phase, "eff_phase": eff_phase,
            }
        except OSError:
            return None, None
    try:
        with open(path, "rb") as fh:
            committed_off, partial = _tail_unterminated(fh, size)
    except OSError:
        return None, None
    phase = read_log_phase(path, block_bytes=block_bytes, max_scan_bytes=max_scan_bytes, end_pos=committed_off) if committed_off > 0 else None
    eff_phase = _apply_phase_line(phase, partial) if partial else phase
    return eff_phase, {
        "dev": dev, "ino": ino, "size": size, "mtime_ns": mtime_ns,
        "offset": committed_off, "phase": phase, "eff_phase": eff_phase,
    }


def aggregate_phases(phases):
    """把同一实例上多路在跑任务的阶段汇总为实例级阶段（唯一实现，#786）：
    - 无在跑任务或存在任意 running（含 None/空）时返回 "running"（绝不因一路收尾/准备误豁免另一路 running）；
    - 全部在跑任务均为非 running 阶段时：全部一致返回该阶段；混合且含 postprocess 时返回 "postprocess"（受硬时长上限约束）；
      否则返回首个合法阶段。"""
    items = []
    for p in (phases or ()):
        if p is None or p == "" or p == "running":
            return "running"
        if p in PHASE_SET and p != "grace":
            items.append(p)
        else:
            return "running"
    if not items:
        return "running"
    if "postprocess" in items:
        return "postprocess"
    return items[0]


# ---------- 跨时区时间戳解析与格式化（#843，唯一实现，Python 3.8 纯标准库） ----------
TZ_SUFFIX_RE = re.compile(r"^(?:([Zz])|([+-])(\d\d):?(\d\d))$")
ISO_TIME_RE = re.compile(
    r"^(\d{4})-(\d\d)-(\d\d)[ T](\d\d):(\d\d)(?::(\d\d))?(?:\.(\d+))?([Zz]|[+-]\d\d:?\d\d)?$"
)
_EPOCH_TOK_RE = re.compile(r"^t(\d{9,12})$")


def epoch_tok(t):
    """current 尾部的无歧义 UTC epoch 段 `t<整型秒>`（#843），旧版 strptime 与 parse_attempt 均安全忽略。"""
    return "t%d" % int(round(float(t)))


def parse_epoch_tok(tok):
    """解析 current 行尾部的 `t<整型秒>` → float epoch 秒；不匹配返回 None。"""
    m = _EPOCH_TOK_RE.match(tok or "")
    return float(int(m.group(1))) if m else None


def parse_tz_offset(tz_str):
    """解析 ISO 8601 时区偏移后缀（Z / z / ±HH:MM / ±HHMM）为带符号秒数；不合法返回 None。"""
    if not isinstance(tz_str, str):
        return None
    m = TZ_SUFFIX_RE.match(tz_str.strip())
    if not m:
        return None
    if m.group(1):
        return 0
    hh, mm = int(m.group(3)), int(m.group(4))
    if hh > 23 or mm > 59:
        return None
    sec = hh * 3600 + mm * 60
    return -sec if m.group(2) == "-" else sec


def tz_from_offset(tz_offset):
    """将可选秒级 UTC 偏移转为 (是否合法, timezone|None)（看板 config.parse_time 与 worker 共用唯一实现，#843）。"""
    if tz_offset is None:
        return True, None
    if isinstance(tz_offset, bool):
        return False, None
    try:
        off_s = int(round(float(tz_offset)))
    except (TypeError, ValueError):
        return False, None
    if abs(off_s) >= 86400:
        return False, None
    return True, datetime.timezone(datetime.timedelta(seconds=off_s))


def local_tz_offset(t=None):
    """本机在时刻 t（缺省当前）的 UTC 偏移秒数（带符号，如 UTC+8 为 28800、UTC-5 为 -18000；正确处理夏令时）。"""
    ts = time.time() if t is None else float(t)
    dt = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).astimezone()
    off = dt.utcoffset()
    return int(round(off.total_seconds())) if off is not None else 0


def fmt_tz_time(t=None):
    """时刻（epoch 秒，缺省当前）→ 带明确时区偏移的文字 `YYYY-MM-DD HH:MM:SS±HH:MM`（UTC 写 +00:00，兼容 Python 3.8）。"""
    ts = time.time() if t is None else float(t)
    dt = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).astimezone()
    off = dt.utcoffset()
    sec = int(round(off.total_seconds())) if off is not None else 0
    sign = "+" if sec >= 0 else "-"
    sec = abs(sec)
    hh, rem = divmod(sec, 3600)
    mm = rem // 60
    return "%s%s%02d:%02d" % (dt.strftime("%Y-%m-%d %H:%M:%S"), sign, hh, mm)


def parse_iso_time(s, tz_offset=None):
    """解析完整日期时刻 `YYYY-MM-DD[ T]HH:MM[:SS][.ffffff][Z|±HH:MM|±HHMM]` 为 epoch 秒；认不出或偏移非法返回 None。
    显式带时区偏移时严格按该偏移换算（忽略本机与 tz_offset）；无偏移时优先按 tz_offset（秒）换算，否则回退本机时区。"""
    if not s:
        return None
    m = ISO_TIME_RE.match(str(s).strip())
    if not m:
        return None
    y, mo, d, hh, mm, ss, frac, tz_raw = m.groups()
    us = int(frac[:6].ljust(6, "0")) if frac else 0
    if tz_raw is not None:
        off_s = parse_tz_offset(tz_raw)
        if off_s is None:
            return None
        tz = datetime.timezone(datetime.timedelta(seconds=off_s))
    else:
        ok_tz, tz = tz_from_offset(tz_offset)
        if not ok_tz:
            return None
    try:
        return datetime.datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss or 0), us, tzinfo=tz).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


# ---------- 等待状态唯一短码/短标签与所需卡数提取（#859，看板/脱敏/前端共用，Python 3.8 纯标准库） ----------
# 每项：(状态短码, 短标签, 色调 bad|warn|info|mute, 普通用户匿名占位安全短文案——绝不含项目名/任务名/路径/主机名)
WAIT_STATES = (
    ("dep_fail", "依赖失败", "bad", "前置依赖失败或成环"),
    ("miss", "缺文件", "bad", "缺少本地文件"),
    ("lease", "超租期", "bad", "截止前跑不完"),
    ("nofit", "规格不符", "bad", "当前主机资源规格不足"),
    ("paused", "已暂停", "mute", "已暂停或停止放行"),
    ("dep", "等依赖", "warn", "等待前置依赖完成"),
    ("excl", "等独占排空", "warn", "等待独占资源排空"),
    ("gang", "等成组齐备", "info", "等待成组任务齐备"),
    ("tag", "等并发上限", "info", "等待同类任务并发配额"),
    ("vram", "等显存", "info", "等待可用显存"),
    ("cpu", "等 CPU", "info", "等待可用 CPU"),
    ("ram", "等内存", "info", "等待可用内存"),
    ("fair", "公平排位", "info", "按公平份额排队等待"),
    ("backlog", "待认领", "mute", "共享队列待认领排队"),
    ("other", "资源等待", "info", "等待可用资源"),
)
WAIT_STATE_MAP = {k: {"code": k, "label": lab, "tone": tone, "why": safe} for k, lab, tone, safe in WAIT_STATES}
_NOFIT_CODES = frozenset(("nofit_ram", "nofit_gpu_count", "nofit_vram_count", "nofit_vram", "nofit_cpu", "xgpu_nofit", "no_gpu", "no_gpu_darwin"))
_EXCL_CODES = frozenset(("xhost_run", "xhost_hold", "xhost_theirs", "xhost_wait", "xgpu_none", "xgpu_theirs", "xgpu_wait", "pool_hold_other"))
_VRAM_CODES = frozenset(("vram", "mps_busy", "ext_gpu"))
_CPU_CODES = frozenset(("cpu", "cpu_est", "cpu_other"))
_GANG_CODES = frozenset(("gang_hold", "gang_unk"))
_WHY_NGPU_RE = re.compile(r"要\s*(\d+)\s*张\s*GPU|×\s*(\d+)\s*张")


def wait_states_meta():
    """导出给前端（collect._py_consts）的唯一等待状态规范列表 [[code, label, tone, safe_why], ...]。"""
    return [list(x) for x in WAIT_STATES]


def wait_state_info(code):
    """按短状态码取 {code, label, tone, why}；未知码安全回退 other。"""
    return WAIT_STATE_MAP.get(code) or WAIT_STATE_MAP["other"]


def wait_state(w):
    """等待/排队条目的唯一短状态分类函数（#859；pool._pool_queue_items 与 users._anon_waiting/_clean_waiting_row 共用）：
    优先读取结构化字段（dep / miss / held / code / backlog / pos），兼容旧版 worker 仅带 why 文案时按关键词安全归类。"""
    if not isinstance(w, dict):
        return "other"
    if w.get("other") and w.get("state") in WAIT_STATE_MAP:
        return w["state"]
    dep = w.get("dep")
    if dep in DEAD_DEPS:
        return "dep_fail"
    if w.get("miss"):
        return "miss"
    held = w.get("held")
    code = w.get("code") or ""
    why = str(w.get("why") or "")
    if held == "deadline" or code == "cut" or "截止前跑不完" in why or "前跑不完" in why:
        return "lease"
    if held in ("pause", "paused", "drain", "guest") or "已暂停" in why or "不放新任务" in why or "停止放行" in why:
        return "paused"
    if dep == "wait" or w.get("wait") or "等依赖" in why or (why.startswith("等 ") and ("跑完" in why or "跑成功" in why or ("/" in why and not why.startswith("等 /")))):
        return "dep"
    if w.get("backlog"):
        return "backlog"
    if code in _NOFIT_CODES or why.startswith("放不下") or "没有放得下的卡" in why or "看不到 GPU" in why or "本机无可用 GPU" in why:
        return "nofit"
    if code in _EXCL_CODES or "独占" in why or "预约排空" in why:
        return "excl"
    if code in _GANG_CODES or "成组" in why:
        return "gang"
    if code == "tag" or why.startswith("tag "):
        return "tag"
    if code in _VRAM_CODES or "显存" in why or "MPS" in why or "外部（如宿主机）占卡" in why:
        return "vram"
    if code in _CPU_CODES or w.get("cpu_wait") or "CPU" in why:
        return "cpu"
    if code == "ram" or "内存" in why:
        return "ram"
    pos = w.get("pos") if isinstance(w.get("pos"), dict) else None
    if pos and ((pos.get("n") or 1) > 1 or pos.get("behind")) or "屏障" in why or "让它先" in why:
        return "fair"
    if w.get("state") in WAIT_STATE_MAP:
        return w["state"]
    return "other"


def waiting_gpu_n(w):
    """从等待/排队条目提取所需 GPU 卡数（唯一实现，#859）：
    优先读新 worker 写的 gpu_n / ngpu；兼容旧版 worker 缺省时从 hold / excl / why / est 推断（未知返回 None）。"""
    if not isinstance(w, dict):
        return None
    for k in ("gpu_n", "ngpu"):
        v = w.get(k)
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            return v
    name = w.get("name")
    if name and is_hold(name):
        return 0
    why = str(w.get("why") or "")
    m = _WHY_NGPU_RE.search(why)
    if m:
        g = m.group(1) or m.group(2)
        if g and g.isdigit():
            return int(g)
    est = w.get("est")
    if isinstance(est, dict):
        vr = est.get("vram")
        if isinstance(vr, (int, float)) and not isinstance(vr, bool):
            if vr > 0:
                return 1
            if vr == 0 and not w.get("excl"):
                return 0
    if w.get("excl") == "gpu":
        return 1
    return None




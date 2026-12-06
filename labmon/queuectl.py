"""受控队列 API 与操作引擎（#304）：权限隔离、路径围栏、跨项目互斥、语法/环校验、远端 flock 原子读写与操作审计。

底层仍以共享盘/服务器上的 .txt 清单为唯一真相源（看板重启或断网时 worker 仍可独立运行）。
解析口径完全复用 labmon/worker/queue.py 与 labmon/worker/deps.py，SSH 复用 workerctl 共用长连接。
"""
from __future__ import annotations

import hashlib
import inspect
import json
import re
import shlex
import threading
import time
import uuid

from . import agent as AG
from . import config as CF
from . import lease as LS
from . import pool as PO
from . import projects as PJ
from . import state as ST
from . import store as DB
from . import users as U
from . import waits as WA
from . import workerctl as W
from .records import log_events
from .state import snapshot
from .worker import common as WC
from .worker import deps as WD
from .worker import osutil as WOS
from .worker import pure as WP
from .worker import queue as WQ

QUEUE_MAX_BYTES = 256 * 1024   # POST /api/queue/{add,rm,move,par,new,kill,retry} 请求体上限（256 KiB）
MAX_BATCH_LINES = 500          # 单次批量追加/移除/挪行上限
MAX_NAME_LEN = 128             # 单个任务名长度上限
_QUEUE_SEG_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_PAR_ASSIGN_RE = re.compile(r"(?<![\w-])par=\d+")


class QueueError(Exception):
    """队列受控操作拒绝或失败：code 为 HTTP 状态码（400/403/404/409/502），msg 为中文说明。"""

    def __init__(self, code: int, msg: str, *, maybe: bool = False):
        super().__init__(msg)
        self.code = code
        self.msg = msg
        self.maybe = maybe        # 前面有一台代办主机连接中途断了（ssh 255），那次可能已在远端做成：这个拒绝不算“明确没做”（move_jobs 的 _apply 按内容再核）


# ---------- 路径围栏、跨项目互斥与用户目录围栏 ----------
def check_queue_path(root: str, jobs: str) -> tuple[str, str]:
    """校验并规整 (root, jobs) 路径（复用 worker.pure 跨平台路径规则，防 .. 穿越、相对 root、绝对 jobs 与控制字符）。"""
    if not isinstance(root, str) or not root.strip():
        raise QueueError(400, "缺少清单目录 root")
    if not isinstance(jobs, str) or not jobs.strip():
        raise QueueError(400, "缺少清单文件 jobs")
    for label, val in (("root", root), ("jobs", jobs)):
        if "\x00" in val or "\r" in val or "\n" in val:
            raise QueueError(400, f"{label} 包含非法控制字符")
    r_raw, j_raw = root.strip(), jobs.strip()
    if not WP.is_abs_path(r_raw):
        raise QueueError(400, f"清单目录 root 必须是绝对路径：{r_raw}")
    if ".." in WP.path_parts(r_raw):
        raise QueueError(400, f"清单目录 root 不允许包含 .. 路径穿越：{r_raw}")
    if WP.is_abs_path(j_raw):
        raise QueueError(400, f"清单文件 jobs 必须是相对 root 的路径：{j_raw}")
    if ".." in WP.path_parts(j_raw):
        raise QueueError(400, f"清单文件 jobs 不允许包含 .. 路径穿越：{j_raw}")
    nr = WP.norm_path(r_raw)
    if bad := WP.sensitive_root_reason(nr):
        raise QueueError(400, bad)
    nj = WP.norm_path(j_raw)
    if nj in ("", ".", "/"):
        raise QueueError(400, f"清单文件 jobs 路径无效：{j_raw}")
    joined = WP.list_path(nr, nj)
    if not WP.path_under(joined, nr) or WP.path_key(joined) == WP.path_key(nr):
        raise QueueError(400, f"清单文件 {j_raw} 逃逸出目录 {nr}")
    return nr, nj


def check_cross_project(root: str, jobs: str, project: str, snap: dict | None = None, *,
                        home: str | None = None, host: str | None = None, standalone: bool = False) -> None:
    """跨项目互斥校验：同一文件系统作用域内同一规整 (root, jobs) 只允许归属一个项目，冲突抛 409。
    - 独立主机（standalone=True）：文件系统不共享，仅比对同一 host；
    - 共享盘主机（给了 home）：仅比对同一 worker_home（跳过独立主机与其他共享盘域）。"""
    nr, nj = check_queue_path(root, jobs)
    snap = snapshot() if snap is None else snap
    wh_norm = home.rstrip("/") if isinstance(home, str) and home else None
    others: list[str] = []
    for x in (snap or {}).get("regs") or []:
        xh = str(x.get("host") or "")
        x_sa = bool(x.get("standalone"))
        if standalone:
            if host and xh != str(host):
                continue
        elif wh_norm:
            if x_sa:
                continue
            xhome = x.get("home")
            if isinstance(xhome, str) and xhome and xhome.rstrip("/") != wh_norm:
                continue
        for q in x.get("queues") or []:
            if WP.same_list(q, nr, nj):
                qp = q.get("project")
                if qp and qp != project and qp not in others:
                    others.append(str(qp))
    if others:
        raise QueueError(409, f"清单 {nr}/{nj} 已登记在项目 {'、'.join(others)} 名下，禁止跨项目共用同一清单")


def raise_add_conflict(out: str) -> None:
    """将远端 worker add 锁内拒绝的状态目录冲突（#314）或跨项目登记冲突（#304）统一转为 HTTP 409。"""
    msg = (out or "").strip()
    if not msg:
        return
    if ("状态目录" in msg and "QUEUE_STATE" in msg) or "禁止跨项目登记同一清单" in msg:
        raise QueueError(409, msg)


def pool_for_target(hid: str, *, who=None) -> dict | None:
    """返回主机或池入口所属的共有池配置 dict；不属于共有池返回 None。"""
    if not hid:
        return None
    try:
        if CF.is_entry(hid):
            return CF.resolve_pool(str(hid), who=who)
        return CF.host_pool(str(hid))
    except CF.ConfigError:
        return None


def _host_cfg_for(hid: str | None) -> dict | None:
    if not hid or CF.is_entry(hid):
        return None
    for h in CF.all_hosts():
        if str(h.get("id")) == str(hid):
            return h
    return None


def _expand_user_prefix(tmpl: str, who: U.Ident) -> str:
    person, _ = U.person_of(who.name)
    if any(tok in tmpl for tok in WP.USER_PREFIX_PLACEHOLDERS):
        out = (tmpl.replace("{user}", who.name)
               .replace("{user_lower}", who.name.lower())
               .replace("{person}", person or who.name))
        if "{disk_dir}" in out:
            from . import disk as DK
            out = out.replace("{disk_dir}", DK.person_disk_dir(who.name, person))
        return out
    return WP.list_path(tmpl, who.name)


def _tilde_prefix_ok(nr: str, tilde_pref: str, require_child: bool) -> bool:
    """当受控前缀含 ~/（远端 HOME 未知）时按路径段严格比对，绝不用看板本机 HOME 展开远端路径。"""
    rel_segs = WP.path_parts(tilde_pref[2:])
    nr_segs = WP.path_parts(nr)
    if not rel_segs or len(nr_segs) < len(rel_segs) + 1:
        return False
    win = bool(WP.WIN_DRIVE_RE.match(nr))
    norm = (lambda s: s.lower()) if win else (lambda s: s)
    want = [norm(s) for s in rel_segs]
    got = [norm(s) for s in nr_segs]
    min_after = 1 if require_child else 0
    # 前置至少 1 段 HOME（如 /root、/home/lab、C:/Users/lab），且后置满足 require_child
    max_start = len(got) - len(want) - min_after
    for i in range(1, max_start + 1):
        if got[i:i + len(want)] == want:
            return True
    return False


def _standalone_user_fence(hc: dict, who: U.Ident, desc: str) -> tuple[str, str, bool]:
    """独立主机（公共固定独立机或个人共享独立机）受控目录前缀拼装唯一实现（#423/#481）。"""
    if hc.get("user_root_prefix"):
        expanded = _expand_user_prefix(str(hc["user_root_prefix"]), who)
        if expanded.startswith("~/"):
            pref = "~/" + WP.norm_path(expanded[2:]).lstrip("/")
        else:
            pref = WP.norm_path(expanded)
        return pref, desc, False
    dr = str(hc.get("data_root") or CF.STANDALONE_DATA_ROOT)
    if dr.startswith("~/") and CF.is_agent(hc):
        rep = AG.reported_data_root(str(hc["id"]))
        if rep and WP.is_abs_path(rep):
            dr = rep
    if dr.startswith("~/"):
        pref = "~/" + WP.list_path(WP.norm_path(dr[2:]).lstrip("/"), f"users/{who.name}/projects")
    else:
        pref = WP.norm_path(WP.list_path(dr, f"users/{who.name}/projects"))
    return pref, desc, True


def domain_fence_pools(project: str | None) -> list[dict]:
    """同盘域 domain（#671 B4）的目录围栏来源：域里会领这个项目的主机（pool.domain_hosts）所在、配了 user_root_prefix 的共有池（按池 id 排序）。
    清单交给域就会在这些主机上跑，它们所在池的围栏照样要守，不能因为换成逻辑入口就绕开（独立主机不进域，它们的围栏用不上）。"""
    if not project:
        return []
    try:
        pm = CF.pools()
        hs = PO.domain_hosts(project)
    except CF.ConfigError:
        return []
    fps = {p["id"]: p for p in (CF.host_pool(str(h["id"]), pm) for h in hs) if p and p.get("user_root_prefix")}
    return [fps[k] for k in sorted(fps)]


def user_root_prefix_for(who: U.Ident | None, *, pool_cfg: dict | None = None,
                         host_cfg: dict | None = None, hid: str | None = None, project: str | None = None) -> tuple[str | None, str, bool]:
    """解析用户在共有算力池、公共固定独立主机或他人共享个人独立主机上的受控目录前缀（唯一实现，#423/#481）。
    返回 (prefix_path, target_desc, require_child)：
    - 个人独立主机（is_personal_host 且 is_standalone）：按 who.name.lower() != host_owner(hc) 判定，不再豁免 admin；
      非机主（含被共享管理员）一律强制围栏至 <data_root>/users/<账号>/projects/<项目>/（或机主 user_root_prefix）；机主本人不受限。
    - 共有算力池与公共固定独立主机（is_public_standalone）：普通用户受围栏约束，管理员豁免。
    - 同盘域 domain（hid 为 DOMAIN，带 project）：按 domain_fence_pools 的第一个池（几个池都配了的由 check_user_root_fence 逐个核）。"""
    if who is None:
        return None, "", False
    if pool_cfg is None and hid == WP.DOMAIN:
        pool_cfg = next(iter(domain_fence_pools(project)), None)
    hc = host_cfg if host_cfg is not None else _host_cfg_for(hid)
    if hc and CF.is_personal_host(hc) and CF.is_standalone(hc):
        if U.is_non_owner_personal(who, hc):
            label = str(hc.get("label") or hc.get("id") or hid or "个人共享主机")
            return _standalone_user_fence(hc, who, f"个人共享主机「{label}」")
        return None, "", False
    if who.role == "admin":
        return None, "", False
    if pool_cfg and pool_cfg.get("user_root_prefix"):
        pref = WP.norm_path(_expand_user_prefix(str(pool_cfg["user_root_prefix"]), who))
        return pref, f"共有算力池「{pool_cfg['label']}」", False
    if hc and CF.is_public_standalone(hc):
        label = str(hc.get("label") or hc.get("id") or hid or "公共主机")
        return _standalone_user_fence(hc, who, f"公共固定主机「{label}」")
    return None, "", False


def check_user_root_fence(who: U.Ident | None, root: str, pool_cfg: dict | None = None, *,
                          host_cfg: dict | None = None, hid: str | None = None, project: str | None = None) -> None:
    """用户目录前缀围栏（唯一实现）：覆盖共有算力池 [pools.<id>].user_root_prefix、公共固定独立主机与个人共享独立机非机主（#423/#481）；
    同盘域 domain 按域里会领这个项目的主机所在池的围栏逐个核（domain_fence_pools，#671 B4）。越界抛 403。"""
    if pool_cfg is None and hid == WP.DOMAIN:
        for fp in domain_fence_pools(project):
            check_user_root_fence(who, root, fp)
        return
    pref, desc, req_child = user_root_prefix_for(who, pool_cfg=pool_cfg, host_cfg=host_cfg, hid=hid)
    if not pref:
        return
    nr = WP.norm_path(root)
    if pref.startswith("~/"):
        ok = _tilde_prefix_ok(nr, pref, req_child)
    else:
        ok = WP.path_under(nr, pref) and (not req_child or WP.path_key(nr) != WP.path_key(pref))
    if not ok:
        hint = f"{pref}/<项目>/" if req_child else f"{pref}/"
        who_label = "非机主成员" if (who is not None and who.role == "admin") else "普通用户"
        raise QueueError(403, f"{desc}要求{who_label}的清单目录位于 {hint} 下（当前：{nr}）")


# ---------- 写前强校验（复用 worker/queue.py 与 worker/deps.py） ----------
def validate_job_name(name: str) -> str:
    """校验单个任务名（复用 worker/common.py 的 NAME_RE 唯一合法字符集口径）。"""
    if not isinstance(name, str) or not name.strip():
        raise QueueError(400, "任务名不能为空")
    clean = name.strip()
    if "\x00" in clean or "\r" in clean or "\n" in clean:
        raise QueueError(400, "任务名包含非法控制字符")
    if len(clean) > MAX_NAME_LEN:
        raise QueueError(400, f"任务名超过 {MAX_NAME_LEN} 字符上限：{clean[:32]}…")
    if clean in (".", "..") or WC.NAME_RE.search(clean):
        raise QueueError(400, f"任务名「{clean}」含非法字符（仅允许字母、数字、_、.、-，且不能是 . 或 ..）")
    return clean


def validate_line(line: str, *, is_pool: bool = False) -> dict:
    """校验单条任务行（复用 worker.queue.parse_jobs 与 job_of / hints 唯一解析器）。"""
    if not isinstance(line, str):
        raise QueueError(400, "任务行必须是字符串")
    if "\r" in line or "\n" in line or "\x00" in line:
        raise QueueError(400, "任务行不允许包含换行符或空字节（请按条分别传入）")
    clean = line.strip()
    if not clean:
        raise QueueError(400, "不允许提交空行作为任务")
    if clean.startswith("#"):
        raise QueueError(400, f"不允许提交纯注释行作为任务：{clean[:60]}")
    if "|" not in clean:
        raise QueueError(400, f"任务行缺少分隔符 `|`（格式应为 `任务名 | 命令`）：{clean[:60]}")
    raw_name, raw_cmd = clean.split("|", 1)
    name = validate_job_name(raw_name)
    cmd = raw_cmd.strip()
    if not cmd:
        raise QueueError(400, f"任务「{name}」缺少执行命令")
    parsed = WQ.parse_jobs(clean)
    if len(parsed) != 1 or parsed[0][0] != name:
        raise QueueError(400, f"任务行语法无法被 worker 解析：{clean[:60]}")
    job = WQ.job_of(parsed[0][0], parsed[0][1])
    if is_pool and job.get("gang"):
        raise QueueError(400, f"共有算力池清单不支持成组任务（gang=）：{name}")
    return {"name": name, "cmd": cmd, "line": clean, "job": job}


def validate_par(par) -> int:
    """校验清单并行数 par：必须为 1..worker.common.PAR_MAX 的正整数。"""
    if isinstance(par, bool):
        raise QueueError(400, f"并行数 par 必须是 1..{WC.PAR_MAX} 的正整数")
    try:
        val = int(par)
    except (TypeError, ValueError):
        raise QueueError(400, f"并行数 par 必须是 1..{WC.PAR_MAX} 的正整数：{par!r}") from None
    if isinstance(par, float) and par != val:
        raise QueueError(400, f"并行数 par 必须是整数：{par!r}")
    if val < 1 or val > WC.PAR_MAX:
        raise QueueError(400, f"并行数 par 超出允许范围（1..{WC.PAR_MAX}）：{val}")
    return val


def rewrite_par_header(text: str, par: int) -> str:
    """原子更新清单头部 `# labmon: par=N`（无头部则插入首行，已有则就地替换第一处匹配）。"""
    lines = (text or "").splitlines()
    for i, line in enumerate(lines):
        if WC.PAR_RE.match(line):
            lines[i] = _PAR_ASSIGN_RE.sub(f"par={par}", line, count=1)
            return "\n".join(lines) + "\n"
    lines.insert(0, f"# labmon: par={par}")
    return "\n".join(lines) + "\n"


def validate_new_queue_name(jobs: str) -> str:
    """校验新建清单文件名：相对路径、无路径穿越与控制字符、段名安全、必须以 .txt 结尾。"""
    if not isinstance(jobs, str) or not jobs.strip():
        raise QueueError(400, "缺少新清单文件名")
    if "\x00" in jobs or "\r" in jobs or "\n" in jobs:
        raise QueueError(400, "清单文件名包含非法控制字符")
    raw = jobs.strip()
    if WP.is_abs_path(raw):
        raise QueueError(400, f"新清单文件名必须是相对路径：{raw}")
    parts = WP.path_parts(raw)
    if not parts or ".." in parts:
        raise QueueError(400, f"新清单文件名不允许包含 .. 路径穿越：{raw}")
    nj = WP.norm_path(raw)
    if nj in ("", ".", "/"):
        raise QueueError(400, f"新清单文件名无效：{raw}")
    for seg in WP.path_parts(nj):
        if seg in (".", "..") or not _QUEUE_SEG_RE.fullmatch(seg):
            raise QueueError(400, f"新清单文件名含非法字符「{seg}」（仅允许字母、数字、_、.、-）")
    if not nj.endswith(".txt") or nj == ".txt" or nj.endswith("/.txt"):
        raise QueueError(400, f"新清单文件名必须以 .txt 结尾：{nj}")
    return nj


def external_run_dirs(data_root: str, project: str, root: str, jobs: str) -> tuple[str, str, str]:
    """独立主机原地直跑外置运行目录（唯一实现，#422）：
    返回 (<data_root>/runs/<project>/<slug>/state, <data_root>/runs/<project>/<slug>/logs, <slug>)，
    其中 slug = <stem>_<hash6>（按规整后的清单全路径取 6 位摘要，避免同项目不同原地目录的同名清单撞目录）。"""
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", jobs[:-4]).strip("_") or "queue"
    digest = hashlib.sha1(WP.path_key(WP.list_path(root, jobs)).encode("utf-8")).hexdigest()[:6]
    slug = f"{stem}_{digest}"
    base = WP.list_path(data_root, f"runs/{project}/{slug}")
    return WP.list_path(base, "state"), WP.list_path(base, "logs"), slug


def build_env_text(jobs: str, base_env: str | None = None, *,
                   state_dir: str | None = None, logs_dir: str | None = None) -> tuple[str, str, str]:
    """生成新清单配套 .env 内容与独立的 QUEUE_STATE / QUEUE_LOGS 路径（复用唯一实现 worker.pure.rewrite_queue_env）。
    若提供 base_env（--env-from），复用其余环境变量并强制重写为与原清单隔离的新目录。"""
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", jobs[:-4]).strip("_") or "queue"
    state_rel = state_dir or f"results/_queue_{stem}"
    logs_rel = logs_dir or f"results/_logs_{stem}"
    if base_env:
        old_st_m = re.search(r'^(?:export\s+)?QUEUE_STATE=("[^"]*"|\'[^\']*\'|\S+)', base_env, re.M)
        old_lg_m = re.search(r'^(?:export\s+)?QUEUE_LOGS=("[^"]*"|\'[^\']*\'|\S+)', base_env, re.M)
        old_st = old_st_m.group(1).strip("\"'") if old_st_m else None
        old_lg = old_lg_m.group(1).strip("\"'") if old_lg_m else None
        if old_st and WP.path_key(old_st) == WP.path_key(state_rel):
            state_rel = f"{state_rel}_new"
        if old_lg and WP.path_key(old_lg) == WP.path_key(logs_rel):
            logs_rel = f"{logs_rel}_new"
    return WP.rewrite_queue_env(base_env, state_rel, logs_rel)


def check_local_cycle(text: str, project: str, *, done: set[str] | None = None, failed: set[str] | None = None,
                      running: set[str] | None = None) -> str | None:
    """检查单份清单内未完成任务的 after=/afterany= 依赖是否成环（串行清单含顺序边，并行清单含窗口占满死锁判定）。
    复用 worker.queue.parse_jobs / job_of / list_par、worker.deps.dep_keys 与 worker.pure.par_window_blocks。
    无环返回 None，成环或窗口死锁返回清晰环路与修正提示。"""
    done_set = set(done or ())
    fail_set = set(failed or ())
    run_set = set(running or ())
    rows = WQ.parse_jobs(text or "")
    par = WQ.list_par(text or "")
    run_order: list[str] = []
    wait_order: list[str] = []
    jobs_map: dict[str, dict] = {}
    for name, cmd in rows:
        if name in jobs_map:
            continue
        if name in done_set or name in fail_set:
            continue
        jobs_map[name] = WQ.job_of(name, cmd)
        if name in run_set:
            run_order.append(name)
        else:
            wait_order.append(name)
    order = run_order + wait_order
    active = set(order)
    adj: dict[str, list[str]] = {n: [] for n in order}
    deps_map: dict[str, list[tuple[str, str]]] = {}
    for n in wait_order:
        for p, dep_n, _ in WD.dep_keys(dict(jobs_map[n], project=project)):
            if p == project and dep_n == n:
                return f"{n} → {n}（自依赖成环）"
            if p == project and dep_n in active and dep_n not in adj[n]:
                adj[n].append(dep_n)
                deps_map.setdefault(n, []).append((p, dep_n))
    if par <= 1:
        for i in range(1, len(order)):
            u, v = order[i], order[i - 1]
            if v not in adj[u]:
                adj[u].append(v)

    def find_cycle(graph: dict[str, list[str]]) -> str | None:
        color: dict[str, int] = {}   # 0 未访，1 栈中，2 已完成
        stack: list[str] = []
        pos_in_stack: dict[str, int] = {}

        def dfs(u: str) -> str | None:
            color[u] = 1
            pos_in_stack[u] = len(stack)
            stack.append(u)
            for v in graph.get(u, ()):
                c = color.get(v, 0)
                if c == 1:
                    cycle = stack[pos_in_stack[v]:] + [v]
                    return " → ".join(cycle)
                if c == 0:
                    res = dfs(v)
                    if res:
                        return res
            stack.pop()
            pos_in_stack.pop(u, None)
            color[u] = 2
            return None

        for n in order:
            if color.get(n, 0) == 0:
                res = dfs(n)
                if res:
                    return res
        return None

    direct = find_cycle(adj)
    if direct:
        return direct
    if par > 1:
        win_blk = WP.par_window_blocks([(project, order, deps_map, par)], {(project, n) for n in order})
        if 0 in win_blk:
            win, outside = win_blk[0]
            w_adj = {n: list(vs) for n, vs in adj.items()}
            for o in outside:
                for w in win:
                    if w not in w_adj[o]:
                        w_adj[o].append(w)
            path = find_cycle(w_adj) or f"{win[0]} → {outside[0]} → {win[0]}"
            return (f"{path}（并行窗口 par={par} 被占满：窗口内任务 {'、'.join(win)} "
                    f"均在等窗口外靠后的任务，请将上游行挪到前面）")
    return None


# ---------- 已登记队列解析与远端执行 ----------
_RECENT_REG_TTL = 90.0
_RECENT_REGS_LOCK = threading.Lock()
_RECENT_REGS: dict[tuple[str, str, str], dict] = {}   # (state_dir, host, list_path_key) -> entry


def _merge_reg_into_regs(regs: list, entry: dict) -> None:
    """将单条新建队列登记原地合入快照 regs 列表（去重，不破坏既有条目）。"""
    hid = str(entry["host"])
    q = dict(entry["queue"])
    nr, nj = q["root"], q["jobs"]
    rk = CF.reg_key(hid, entry.get("home"))            # 域 domain 每个 worker_home 一项（config.reg_key）
    row = next((x for x in regs if isinstance(x, dict) and CF.reg_key(str(x.get("host") or ""), x.get("home")) == rk), None)
    if row is not None:
        qs = row.get("queues")
        if not isinstance(qs, list):
            qs = []
            row["queues"] = qs
        for i, cur in enumerate(qs):
            if isinstance(cur, dict) and WP.same_list(cur, nr, nj):
                qs[i] = {**cur, **q}
                return
        qs.append(q)
        return
    new_row: dict = {
        "host": hid,
        "label": entry.get("label") or hid,
        "state": "pool" if entry.get("is_pool") else "active",
        "returned": None,
        "home": entry.get("home"),
        "standalone": bool(entry.get("standalone")),
        "stale": False,
        "t": q.get("added_t"),
        "queues": [q],
    }
    if entry.get("is_pool") and entry.get("pool_id"):
        new_row["pool_id"] = entry["pool_id"]
    elif entry.get("platform_pool"):
        new_row["pool"] = entry["platform_pool"]
    regs.append(new_row)


def record_reg(snap: dict | None, *, host: str, root: str, jobs: str, project: str,
               home: str | None = None, standalone: bool = False, label: str | None = None,
               is_pool: bool = False, pool_id: str | None = None,
               platform_pool: str | None = None, stop: str | None = None,
               now: float | None = None) -> None:
    """worker add / queue new 登记成功后立即同步写入内存快照、磁盘 snapshot.json 与短期保护窗口（#471、#560），
    确保紧随其后的 queue add / par / rm / ls / move / log 零延迟命中，且不被远端未刷新前的旧采集覆盖。"""
    t = time.time() if now is None else float(now)
    nr, nj = WP.norm_path(root), WP.norm_path(jobs)
    q_entry: dict = {
        "root": nr,
        "jobs": nj,
        "project": project,
        "stop": stop,
        "gpus": None,
        "empty": True,
        "sleeping": False,
        "added_t": int(t),
    }
    if is_pool and pool_id:
        q_entry["shared"] = pool_id                 # 池里的清单只登记在共享队列（#671 PR4a），与采集到的共享登记同一个样子
    sd_key = str(ST.state_dir())
    entry = {
        "t": t,
        "host": str(host),
        "label": label or str(host),
        "home": home,
        "standalone": bool(standalone),
        "is_pool": bool(is_pool),
        "pool_id": pool_id,
        "platform_pool": platform_pool,
        "queue": q_entry,
    }
    k = (sd_key, CF.reg_key(str(host), home), WP.path_key(WP.list_path(nr, nj)))
    with _RECENT_REGS_LOCK:
        _RECENT_REGS[k] = entry

    if isinstance(snap, dict):
        regs = snap.get("regs")
        if not isinstance(regs, list):
            regs = []
            snap["regs"] = regs
        _merge_reg_into_regs(regs, entry)

    snap_path = ST.state_dir() / "snapshot.json"
    with ST._lock(snap_path):
        if snap_path.exists():
            disk = ST.load_json(snap_path, None)
            if isinstance(disk, dict):
                regs = disk.get("regs")
                if not isinstance(regs, list):
                    regs = []
                    disk["regs"] = regs
                _merge_reg_into_regs(regs, entry)
                ST.save_json(snap_path, disk)


def forget_reg(host: str, root: str, jobs: str, *, home: str | None = None, peer_only: bool = False) -> None:
    """撤登记（worker rm）或同共享盘搬移登记（worker add，peer_only=True）后清除短期保护窗口中的对应条目。
    清单身份复用 worker.pure.same_list（docs/concepts.md 第 33 项），主机/共享盘域严格隔离，不误伤独立主机。"""
    try:
        nr, nj = WP.norm_path(root), WP.norm_path(jobs)
    except Exception:
        return
    sd_key = str(ST.state_dir())
    h_norm = home.rstrip("/") if isinstance(home, str) and home else None
    with _RECENT_REGS_LOCK:
        for k, entry in list(_RECENT_REGS.items()):
            if k[0] != sd_key or not WP.same_list(entry["queue"], nr, nj):
                continue
            if peer_only:
                if not h_norm or entry.get("standalone"):
                    continue
                eh = entry.get("home")
                eh_norm = eh.rstrip("/") if isinstance(eh, str) and eh else None
                if eh_norm == h_norm and k[1] != str(host):
                    _RECENT_REGS.pop(k, None)
            elif k[1] == CF.reg_key(str(host), home):
                _RECENT_REGS.pop(k, None)


def merge_recent_regs(regs: list[dict], now: float | None = None, *, prune: bool = True) -> list[dict]:
    """供 overview 合并短期新登记：仅当 prune=True 且本轮非 stale 真实远端读取已确认该登记（本机已上报，
    或非独立共享盘清单已出现在同 worker_home 其他非独立主机）时清除保护项；stale 旧快照与落盘锁内 prune=False 均不提前消费。"""
    t = time.time() if now is None else float(now)
    sd_key = str(ST.state_dir())
    with _RECENT_REGS_LOCK:
        for k, entry in list(_RECENT_REGS.items()):
            if t - float(entry.get("t") or 0) > _RECENT_REG_TTL:
                _RECENT_REGS.pop(k, None)
                continue
            if k[0] != sd_key:
                continue
            hid = str(entry["host"])
            rk = CF.reg_key(hid, entry.get("home"))
            q = entry["queue"]
            nr, nj = q["root"], q["jobs"]
            e_sa = bool(entry.get("standalone"))
            eh = entry.get("home")
            eh_norm = eh.rstrip("/") if isinstance(eh, str) and eh else None
            already = False
            fresh = False
            moved_elsewhere = False
            for x in regs:
                if not isinstance(x, dict):
                    continue
                xh = str(x.get("host") or "")
                x_stale = bool(x.get("stale"))
                if CF.reg_key(xh, x.get("home")) == rk:
                    for cur in x.get("queues") or []:
                        if isinstance(cur, dict) and WP.same_list(cur, nr, nj):
                            already = True
                            if not x_stale:
                                fresh = True
                            break
                elif prune and not e_sa and eh_norm and not x_stale and not x.get("standalone"):
                    xhm = x.get("home")
                    if isinstance(xhm, str) and xhm and xhm.rstrip("/") == eh_norm:
                        for cur in x.get("queues") or []:
                            if isinstance(cur, dict) and WP.same_list(cur, nr, nj):
                                moved_elsewhere = True
                                break
            if already:
                if prune and fresh:
                    _RECENT_REGS.pop(k, None)
            elif moved_elsewhere:
                _RECENT_REGS.pop(k, None)
            else:
                _merge_reg_into_regs(regs, entry)
    return regs


def _reg_pool_id(reg_host: str, q: dict) -> str | None:
    """登记所属的算力池 id：池里的清单只登记在池入口下（共享队列的带 shared: <池 id>，#671 PR4a）；不在池入口下的、域 domain 的共享清单为 None。"""
    if q.get("shared") == WP.DOMAIN:
        return None
    return q.get("shared") or (WP.pool_id_of(reg_host) if WP.is_pool_id(reg_host) else None)


def _entry_target(who: U.Ident | None, project: str, hid: str, *, new: bool = False, root: str | None = None, jobs: str | None = None,
                  snap: dict | None = None) -> tuple[dict | None, str | None]:
    """命令里的 host 是共享清单入口时它指向哪（#671 B4）：(池配置, 域的 worker_home)。池走 resolve_pool（普通用户只解析到自己是成员的池，
    没有就 403，管理员 404）；域走 pool.domain_home（一个项目的域只在一块盘上：已有登记就是那块盘，new 新建也只能落在那里；定不了 409），
    root、jobs 只在域登记分在几块盘上时用来认这条清单在哪块。不是入口的为 (pool_for_target 所属的池, None)。"""
    if not CF.is_entry(hid):
        return pool_for_target(hid, who=who), None
    if hid == WP.DOMAIN:
        try:
            return None, PO.domain_home(project, new=new, root=root, jobs=jobs, snap=snap)
        except CF.ConfigError as e:
            raise QueueError(409, str(e)) from e
    try:
        pcfg = CF.resolve_pool(str(hid), who=who)
    except CF.ConfigError as e:
        raise QueueError(400, str(e)) from e
    if pcfg is None:
        if who is not None and who.role != "admin":
            raise QueueError(403, f"你没有使用算力池 {hid} 的权限或尚未配置可用算力池")
        raise QueueError(404, f"未配置算力池 {hid}")
    return pcfg, None


def _host_matches(reg_host: str, reg_q: dict, want_host: str, pcfg: dict | None, dom_home: str | None = None, reg_home: str | None = None) -> bool:
    if reg_host == WP.DOMAIN or want_host == WP.DOMAIN:   # 域每个 worker_home 一份，一个项目只在一块盘上（_entry_target 定的 dom_home）：只认那块盘上的
        return reg_host == want_host and bool(dom_home) and str(reg_home or "").rstrip("/") == str(dom_home).rstrip("/")
    if reg_host == want_host:
        return True
    if pcfg is not None:
        pid = pcfg["id"]
        phid = pcfg["host_id"]
        if reg_host == phid or (pid == WP.POOL and reg_host == WP.POOL):
            return True
    return False


def _resolve_reg(who: U.Ident | None, project: str, hid: str, jobs: str, *,
                 root: str | None = None, snap: dict | None = None) -> dict:
    """定位已登记队列并核对项目归属、路径围栏与用户目录围栏。"""
    if not project or not PJ.ID_RE.fullmatch(project):
        raise QueueError(400, "缺少或非法的项目 id")
    if not hid:
        raise QueueError(400, "缺少主机或算力池标识")
    if not jobs or not isinstance(jobs, str):
        raise QueueError(400, "缺少清单文件名 jobs")
    if root is not None:
        check_queue_path(root, jobs)
    elif "\x00" in jobs or "\r" in jobs or "\n" in jobs or WP.is_abs_path(jobs) or ".." in WP.path_parts(jobs):
        raise QueueError(400, f"清单文件 jobs 路径无效：{jobs}")

    snap = snapshot() if snap is None else snap
    want_pool_entry = CF.is_entry(hid)
    pcfg, dom_home = _entry_target(who, project, hid, root=root, jobs=jobs, snap=snap)
    if who is not None and not want_pool_entry:
        if who.role == "admin":
            try:
                U.need_host(who, hid)
                U.need_host_project(who, hid, project)
            except U.Denied as e:
                raise QueueError(e.code, e.msg) from e
        else:
            hc = next((h for h in CF.user_hosts() if str(h.get("id")) == str(hid)), None)
            if CF.is_other_private_host(hc, who):
                raise QueueError(403, f"主机 {hid} 是他人的个人私有主机，仅归机主本人独占使用")

    norm_j = WP.norm_path(jobs.strip())
    matches: list[dict] = []
    foreign: list[str] = []
    for x in (snap or {}).get("regs") or []:
        xh = str(x.get("host") or "")
        xhome = x.get("home") or None
        for q in x.get("queues") or []:
            qr, qj, qp = q.get("root"), q.get("jobs"), q.get("project")
            if not (qr and qj):
                continue
            if not _host_matches(xh, q, hid, pcfg if want_pool_entry else None, dom_home, xhome):
                continue
            hit = WP.same_list(q, root, jobs) if root else (WP.norm_path(str(qj)) == norm_j)
            if not hit:
                continue
            if qp == project:
                matches.append({
                    "host": xh, "root": str(qr), "jobs": str(qj), "project": project,
                    "pool": _reg_pool_id(xh, q), "home": xhome, "standalone": bool(x.get("standalone")),
                    "is_pool": bool(WP.is_shared_host(xh)),
                    "shared": q.get("shared") or None,   # 共享清单的登记（算力池或域，#581、#671 B4）：清单逐行由几台认领
                })
            elif qp:
                foreign.append(str(qp))

    if not matches:
        if foreign:
            if who is not None and who.role != "admin":
                raise QueueError(403, f"清单 {jobs} 不属于你的项目 {project}")
            raise QueueError(409, f"清单 {jobs} 已登记在项目 {'、'.join(sorted(set(foreign)))} 名下，与指定项目 {project} 不符")
        code = 403 if (who is not None and who.role != "admin") else 404
        raise QueueError(code, f"看板上未找到项目 {project} 在 {hid} 上的队列登记 {jobs}（请先 worker add 登记，或等下一轮采集）")

    # 同清单在池入口与某台主机上同时出现（登记刚搬、快照还没跟上）时优先取非池主机
    uniq: dict[tuple[str, str], dict] = {}
    for m in matches:
        k = (WP.path_key(m["root"]), WP.path_key(m["jobs"]))
        if k not in uniq or (WP.is_shared_host(uniq[k]["host"]) and not WP.is_shared_host(m["host"])):
            uniq[k] = m
    if len(uniq) > 1:
        dirs = "、".join(sorted({m["root"] for m in uniq.values()}))
        raise QueueError(400, f"匹配到多条同名清单 {jobs}（目录：{dirs}），请用 --root 明确指定目录")

    chosen = next(iter(uniq.values()))
    if who is not None and not WP.is_shared_host(chosen["host"]):
        if who.role == "admin":
            try:
                U.need_host(who, chosen["host"])
                U.need_host_project(who, chosen["host"], project)
            except U.Denied as e:
                raise QueueError(e.code, e.msg) from e
        else:
            hc = next((h for h in CF.user_hosts() if str(h.get("id")) == str(chosen["host"])), None)
            if CF.is_other_private_host(hc, who):
                raise QueueError(403, f"主机 {chosen['host']} 是他人的个人私有主机，仅归机主本人独占使用")
    nr, nj = check_queue_path(chosen["root"], chosen["jobs"])
    chosen["root"], chosen["jobs"] = nr, nj
    check_cross_project(nr, nj, project, snap, home=chosen["home"], host=chosen["host"], standalone=chosen.get("standalone", False))
    eff_pool = pcfg or (pool_for_target(f"pool:{chosen['pool']}", who=who) if chosen["pool"] else None)
    check_user_root_fence(who, nr, eff_pool, hid=chosen["host"], project=project)
    return chosen


def _snap_running_names(snap: dict | None, root: str, jobs: str, *,
                        host: str | None = None, home: str | None = None,
                        standalone: bool = False) -> set[str]:
    """从全局快照中查该清单此刻正在运行的任务名集合（用于写前快速拦截），按主机或共享盘域隔离。"""
    reg_meta: dict[str, tuple[str | None, bool]] = {}
    for x in (snap or {}).get("regs") or []:
        xh = str(x.get("host") or "")
        if xh:
            xhome = x.get("home")
            reg_meta[xh] = (xhome.rstrip("/") if isinstance(xhome, str) and xhome else None, bool(x.get("standalone")))

    wh_norm = home.rstrip("/") if isinstance(home, str) and home else None
    pool_hosts: set[str] | None = None
    if host and (CF.is_entry(host)):
        pcfg = pool_for_target(host)
        if pcfg:
            pool_hosts = set(pcfg.get("hosts") or ())

    out: set[str] = set()
    for e in (snap or {}).get("hosts") or []:
        eh = str(e.get("id") or "")
        ehome_raw = e.get("home")
        ehome = ehome_raw.rstrip("/") if isinstance(ehome_raw, str) and ehome_raw else reg_meta.get(eh, (None, False))[0]
        e_sa = bool(e.get("standalone")) or reg_meta.get(eh, (None, False))[1]
        if standalone:
            if host and eh != str(host):
                continue
        elif wh_norm:
            if e_sa:
                continue
            if ehome and ehome != wh_norm:
                continue
            if not ehome and host and eh != str(host) and (pool_hosts is None or eh not in pool_hosts):
                continue
        elif host:
            if pool_hosts is not None:
                if eh not in pool_hosts:
                    continue
            elif eh != str(host):
                continue
        st = e.get("status") or {}
        for j in (st.get("running") or []) + (st.get("external") or []):
            if j.get("name") and WP.same_list({"root": j.get("root"), "jobs": j.get("queue")}, root, jobs):
                out.add(str(j["name"]))
    return out


def _peer_queues(src: dict, snap: dict | None) -> list[list[str]]:
    """收集与 src 处于同一文件系统域的其他已登记清单列表，供远端抽取或重排扫描同域磁盘依赖状态。"""
    src_host = str(src.get("host") or "")
    src_sa = bool(src.get("standalone"))
    src_home = src.get("home").rstrip("/") if isinstance(src.get("home"), str) and src.get("home") else None
    src_r, src_j = WP.norm_path(str(src["root"])), WP.norm_path(str(src["jobs"]))

    peer_queues: list[list[str]] = []
    seen_peers: set[tuple[str, str, str]] = set()
    for x in (snap or {}).get("regs") or []:
        xh = str(x.get("host") or "")
        x_sa = bool(x.get("standalone"))
        xhome = x.get("home").rstrip("/") if isinstance(x.get("home"), str) and x.get("home") else None
        if src_sa:
            if xh != src_host:
                continue
        elif src_home:
            if x_sa or (xhome and xhome != src_home):
                continue
        elif xh != src_host:
            continue
        for q in x.get("queues") or []:
            qp, qr, qj = q.get("project"), q.get("root"), q.get("jobs")
            if not (qp and qr and qj):
                continue
            nr, nj = WP.norm_path(str(qr)), WP.norm_path(str(qj))
            if WP.path_key(nr) == WP.path_key(src_r) and WP.path_key(nj) == WP.path_key(src_j):
                continue
            k = (str(qp), nr, nj)
            if k not in seen_peers:
                seen_peers.add(k)
                peer_queues.append([str(qp), nr, nj])
    return peer_queues


def _dep_status_context(
    src: dict,
    snap: dict | None,
    *,
    projects: set[str] | list[str] | tuple[str, ...] | None = None,
) -> dict:
    """汇总项目级/跨项目依赖完成状态上下文（同域其他已登记清单 + 看板 waits.job_state 快照），
    供 --before 依赖护栏在跨清单/跨项目场景下与 worker.deps.Worker.dep_state 同口径判定。
    提供 projects 时仅按 (p, t) 复合索引查询目标项目 usage 与对应项目快照，避免全表扫描无关项目。"""
    peer_queues = _peer_queues(src, snap)

    proj_filter: list[str] | None = None
    if projects is not None:
        proj_filter = sorted({str(p) for p in projects if p})
        if not proj_filter:
            return {
                "peer_queues": peer_queues,
                "board_done": [],
                "board_failed": [],
                "board_pending": [],
            }

    # 按项目复用 waits.job_state（唯一实现表 #89）汇总看板已知的 done/failed/pending 任务
    usage_by_proj: dict[str, dict[str, list[tuple[str, dict]]]] = {}
    usage_rows = DB.query_usage(projects=proj_filter) if proj_filter is not None else DB.query_usage()
    for h, row in usage_rows:
        p = row.get("p") or row.get("project")
        nm = row.get("n") or row.get("name")
        if p and nm:
            usage_by_proj.setdefault(str(p), {}).setdefault(str(nm), []).append((h, row))

    proj_ids = set(proj_filter) if proj_filter is not None else (set(PJ.project_ids()) | set(usage_by_proj))
    board_done: list[list[str]] = []
    board_failed: list[list[str]] = []
    board_pending: list[list[str]] = []
    reg_pids = PJ.registered()
    for pid in sorted(proj_ids):
        psnap = ST.load_json(PJ.out_dir(pid) / "snapshot.json", None) if pid in reg_pids else None
        rows_map = usage_by_proj.get(pid) or {}
        names = {str(j["id"]) for j in (psnap or {}).get("jobs") or [] if j.get("id")} | set(rows_map)
        for nm in sorted(names):
            st = WA.job_state(psnap, nm, rows_map.get(nm) or []).get("st")
            if st == "done":
                board_done.append([pid, nm])
            elif st == "failed":
                board_failed.append([pid, nm])
            elif st in ("running", "queued"):
                board_pending.append([pid, nm])
    return {
        "peer_queues": peer_queues,
        "board_done": board_done,
        "board_failed": board_failed,
        "board_pending": board_pending,
    }


def _run_remote(hid: str, home: str | None, script: str, spec: dict, *, ssh_fn=None, op: str | None = None, who=None) -> dict:
    """经 workerctl 共用长连接（SSH 主机）或白名单结构化控制指令（Agent 主机，#402）执行远端受控队列原子操作。"""
    run = ssh_fn or W.ssh
    try:
        cands = W.via_candidates(hid, home, fallback_peers=True, who=who)
    except CF.ConfigError as e:
        raise QueueError(409, str(e)) from e
    payload = json.dumps(spec, ensure_ascii=False)
    last_err = ""
    # 前一台连接断了（rc 255）再换下一台：断在远端已执行之后的话，下一台看到的是做过之后的清单（剪过的行“找不到”、写过的行“已存在”），
    # 它给的拒绝不能当成“明确没做”，带上 maybe 交给调用方按内容核（move_jobs 的 _apply）；报错文字照常，交互操作再补一句提醒
    def refused(code: int, msg: str) -> QueueError:
        if not last_err:
            return QueueError(code, msg)
        return QueueError(code, f"{msg}（先前经 {last_err.split('：')[0]} 的那次连接中途断开，可能已经做成，请先核对清单）", maybe=True)
    for cand in cands:
        if ssh_fn is None and op and CF.is_agent(cand):
            return AG.queue_op(cand, op, spec)
        cmd = f"{shlex.quote(cand['python'])} -c {shlex.quote(script)}"
        rc, out = run(cand, cmd, stdin=payload)
        if rc == 255:
            last_err = f"{cand['id']}：{(out or '').strip() or 'SSH 连接失败'}"
            continue
        parsed = None
        for ln in reversed((out or "").splitlines()):
            ln = ln.strip()
            if ln.startswith("{"):
                try:
                    d = json.loads(ln)
                    if isinstance(d, dict) and ("ok" in d or "error" in d):
                        parsed = d
                        break
                except ValueError:
                    pass
        if parsed is not None:
            if parsed.get("ok"):
                return parsed
            code = int(parsed.get("code") or (400 if rc == 2 else 500))
            raise refused(code, str(parsed.get("error") or out.strip() or f"远端执行失败（退出码 {rc}）"))
        raise refused(502, f"远端执行失败（{cand['id']}，退出码 {rc}）：{(out or '').strip()[:300]}")
    raise QueueError(502, f"无法连接目标主机或代办主机：{last_err or hid}")


# ---------- 远端 Python 3.8+ 原子脚本 ----------
# 远端脚本共用的清单短锁（<清单>.lock，与 worker.queue.list_lock 同一个文件）：锁不上就不改（#581：共享清单几台同时认领、收尾都在这把锁里，没锁写会把别人刚写的行冲掉）
_LIST_LOCK_SRC = (
    "def _list_lock(lk):\n"
    "    try:\n"
    "        fcntl.flock(lk, fcntl.LOCK_EX)\n"
    "    except OSError as e:\n"
    "        print(json.dumps({'ok': False, 'code': 503, 'error': '清单锁不上（%s），没有改动：请稍后重试' % e}, ensure_ascii=False))\n"
    "        sys.exit(2)\n"
)

_REMOTE_COMMON = (
    "import fcntl, json, os, re, sys\n"
    "PAR_RE = re.compile(r'^[ \\t]*#[ \\t]*labmon:.*?(?<![\\w-])par=(\\d+)', re.M)\n"
    "PAR_ASSIGN_RE = re.compile(r'(?<![\\w-])par=\\d+')\n"
) + _LIST_LOCK_SRC + (
    "def _env_state(root, jobs):\n"
    "    envf = os.path.join(root, re.sub(r'\\.txt$', '.env', jobs))\n"
    "    txt = ''\n"
    "    if os.path.exists(envf):\n"
    "        try:\n"
    "            txt = open(envf, encoding='utf-8', errors='replace').read()\n"
    "        except OSError:\n"
    "            txt = ''\n"
    "    rel = (parse_dotenv(txt).get('QUEUE_STATE') or '').strip() or 'results/_queue'\n"
    "    return os.path.join(root, os.path.expanduser(rel))\n"
    "def _soft(e, strict):\n"
    "    # strict（锁内核对共享清单的认领，#581）：只有不存在才算没有，别的读错抛出，不把读不了当成没认领\n"
    "    if strict and not isinstance(e, FileNotFoundError):\n"
    "        raise e\n"
    "def _read_state(st_dir, strict=False):\n"
    "    cur, done, failed = set(), set(), set()\n"
    "    cf = os.path.join(st_dir, 'current')\n"
    "    if strict or os.path.exists(cf):\n"
    "        try:\n"
    "            for l in open(cf).read().splitlines():\n"
    "                p = l.split()\n"
    "                if p:\n"
    "                    cur.add(p[0])\n"
    "        except OSError as e:\n"
    "            _soft(e, strict)\n"
    "    try:\n"
    "        for fn in os.listdir(st_dir):\n"
    "            if fn.endswith('.done'):\n"
    "                done.add(fn[:-5])\n"
    "            elif fn.endswith('.failed'):\n"
    "                failed.add(fn[:-7])\n"
    "    except OSError as e:\n"
    "        _soft(e, strict)\n"
    "    return cur, done, failed\n"
    "def _read_claims(st_dir, strict=False):\n"
    "    # current 里每行的放行主机与第几次认领（共享清单逐行认领，#581）{任务: (主机, attempt 段)}；待核验 .verify 的行名\n"
    "    claims, verify = {}, set()\n"
    "    try:\n"
    "        for l in open(os.path.join(st_dir, 'current')).read().splitlines():\n"
    "            p = l.split()\n"
    "            if p:\n"
    "                claims[p[0]] = (p[4] if len(p) > 4 else '', p[5] if len(p) > 5 else '')\n"
    "    except OSError as e:\n"
    "        _soft(e, strict)\n"
    "    try:\n"
    "        verify = {fn[:-7] for fn in os.listdir(st_dir) if fn.endswith('.verify')}\n"
    "    except OSError as e:\n"
    "        _soft(e, strict)\n"
    "    return claims, verify\n"
    "def _locked_state(st_dir):\n"
    "    # 清单锁内改清单之前读这条清单的状态（#581 共享清单逐行认领）：只有不存在才算没有；读不了就不改，不把在跑、已认领、已标完的行当成没有\n"
    "    try:\n"
    "        return _read_state(st_dir, True) + _read_claims(st_dir, True)\n"
    "    except OSError as e:\n"
    "        print(json.dumps({'ok': False, 'code': 503, 'error': '读不了清单的状态目录（%s），这次不改' % e}, ensure_ascii=False))\n"
    "        sys.exit(2)\n"
    "def _parse_lines(text):\n"
    "    rows = []\n"
    "    for idx, line in enumerate(text.splitlines()):\n"
    "        if line.strip() and not line.lstrip().startswith('#') and '|' in line:\n"
    "            nm, cmd = line.split('|', 1)\n"
    "            rows.append((idx, nm.strip(), cmd, line))\n"
    "    return rows\n"
    "def _dep_keys_full(cmd, project):\n"
    "    tail = cmd[len(re.split(r'\\s#', cmd, 1)[0]):]\n"
    "    out = []\n"
    "    for k in ('after', 'afterany'):\n"
    "        for v in re.findall(r'(?<![\\w-])%s=(\\S+)' % k, tail):\n"
    "            for a in v.split(','):\n"
    "                if not a:\n"
    "                    continue\n"
    "                if '/' in a:\n"
    "                    p, n = a.split('/', 1)\n"
    "                else:\n"
    "                    p, n = project, a\n"
    "                out.append((p, n, k == 'afterany'))\n"
    "    return out\n"
    "def _dep_keys(cmd, project):\n"
    "    return [(p, n) for p, n, _ in _dep_keys_full(cmd, project)]\n"
    "def _collect_disk_deps(project, root, jobs, parsed, cur, done, failed, peer_queues):\n"
    "    m_done, m_failed, m_pending = list_dep_marks([nm for _, nm, _, _ in parsed], done, failed, cur)\n"
    "    d_done = {(project, n) for n in m_done}\n"
    "    d_failed = {(project, n) for n in m_failed}\n"
    "    d_pending = {(project, n) for n in m_pending}\n"
    "    for item in (peer_queues or ()):\n"
    "        qp, pr, pj = item[0], item[1], item[2]\n"
    "        p_cur, p_done, p_failed = _read_state(_env_state(pr, pj))\n"
    "        p_names = []\n"
    "        pjp = os.path.join(pr, pj)\n"
    "        if os.path.isfile(pjp):\n"
    "            try:\n"
    "                p_names = [pnm for _, pnm, _, _ in _parse_lines(open(pjp).read())]\n"
    "            except OSError:\n"
    "                p_names = []\n"
    "        pm_done, pm_failed, pm_pending = list_dep_marks(p_names, p_done, p_failed, p_cur)\n"
    "        d_done |= {(qp, n) for n in pm_done}\n"
    "        d_failed |= {(qp, n) for n in pm_failed}\n"
    "        d_pending |= {(qp, n) for n in pm_pending}\n"
    "    return d_done, d_failed, d_pending\n"
    "def _check_cycle(text, project, done, failed, running=()):\n"
    "    m = PAR_RE.search(text or '')\n"
    "    par = max(1, int(m.group(1))) if m else 1\n"
    "    run_set = set(running or ())\n"
    "    run_order, wait_order, cmds = [], [], {}\n"
    "    for _, nm, cmd, _ in _parse_lines(text):\n"
    "        if nm in cmds or nm in done or nm in failed:\n"
    "            continue\n"
    "        cmds[nm] = cmd\n"
    "        if nm in run_set:\n"
    "            run_order.append(nm)\n"
    "        else:\n"
    "            wait_order.append(nm)\n"
    "    order = run_order + wait_order\n"
    "    active = set(order)\n"
    "    adj = {n: [] for n in order}\n"
    "    deps_map = {}\n"
    "    for n in wait_order:\n"
    "        for p, dn in _dep_keys(cmds[n], project):\n"
    "            if p == project and dn == n:\n"
    "                return '%s → %s（自依赖成环）' % (n, n)\n"
    "            if p == project and dn in active and dn not in adj[n]:\n"
    "                adj[n].append(dn)\n"
    "                deps_map.setdefault(n, []).append((p, dn))\n"
    "    if par <= 1:\n"
    "        for i in range(1, len(order)):\n"
    "            u, v = order[i], order[i - 1]\n"
    "            if v not in adj[u]:\n"
    "                adj[u].append(v)\n"
    "    def find_cycle(graph):\n"
    "        color, stack, pos = {}, [], {}\n"
    "        def dfs(u):\n"
    "            color[u] = 1\n"
    "            pos[u] = len(stack)\n"
    "            stack.append(u)\n"
    "            for v in graph.get(u, ()):\n"
    "                c = color.get(v, 0)\n"
    "                if c == 1:\n"
    "                    return ' → '.join(stack[pos[v]:] + [v])\n"
    "                if c == 0:\n"
    "                    r = dfs(v)\n"
    "                    if r:\n"
    "                        return r\n"
    "            stack.pop()\n"
    "            pos.pop(u, None)\n"
    "            color[u] = 2\n"
    "            return None\n"
    "        for n in order:\n"
    "            if color.get(n, 0) == 0:\n"
    "                r = dfs(n)\n"
    "                if r:\n"
    "                    return r\n"
    "        return None\n"
    "    direct = find_cycle(adj)\n"
    "    if direct:\n"
    "        return direct\n"
    "    if par > 1:\n"
    "        win_blk = par_window_blocks([(project, order, deps_map, par)], {(project, n) for n in order})\n"
    "        if 0 in win_blk:\n"
    "            win, outside = win_blk[0]\n"
    "            w_adj = {n: list(vs) for n, vs in adj.items()}\n"
    "            for o in outside:\n"
    "                for w in win:\n"
    "                    if w not in w_adj[o]:\n"
    "                        w_adj[o].append(w)\n"
    "            path = find_cycle(w_adj) or ('%s → %s → %s' % (win[0], outside[0], win[0]))\n"
    "            return '%s（并行窗口 par=%d 被占满：窗口内任务 %s 均在等窗口外靠后的任务，请将上游行挪到前面）' % (path, par, '、'.join(win))\n"
    "    return None\n"
) + (
    f"_DOTENV_KEY_RE = re.compile({WOS._DOTENV_KEY_RE.pattern!r})\n"
    f"_VAR_EXP_RE = re.compile({WOS._VAR_EXP_RE.pattern!r})\n"
    + inspect.getsource(WOS.is_windows) + "\n"
    + inspect.getsource(WOS._env_get) + "\n"
    + inspect.getsource(WOS._env_set) + "\n"
    + inspect.getsource(WOS.merge_env) + "\n"
    + inspect.getsource(WOS._expand_dotenv_vars) + "\n"
    + inspect.getsource(WOS.parse_dotenv) + "\n"
    + inspect.getsource(WP.par_window_blocks) + "\n"
    + inspect.getsource(WP.list_dep_marks) + "\n"
    + inspect.getsource(WP.merge_dep_state) + "\n"
)

_REMOTE_LS = _REMOTE_COMMON + (
    "cfg = json.loads(sys.stdin.read())\n"
    "out = []\n"
    "for item in cfg['items']:\n"
    "    root, jobs = item['root'], item['jobs']\n"
    "    jp = os.path.join(root, jobs)\n"
    "    if not os.path.isfile(jp):\n"
    "        out.append({'root': root, 'jobs': jobs, 'error': '清单文件不存在：%s' % jp, 'rows': [], 'par': 1})\n"
    "        continue\n"
    "    try:\n"
    "        txt = open(jp).read()\n"
    "    except OSError as e:\n"
    "        out.append({'root': root, 'jobs': jobs, 'error': str(e), 'rows': [], 'par': 1})\n"
    "        continue\n"
    "    st_dir = _env_state(root, jobs)\n"
    "    cur, done, failed = _read_state(st_dir)\n"
    "    claims, verify = _read_claims(st_dir)\n"
    "    m = PAR_RE.search(txt or '')\n"
    "    par = max(1, int(m.group(1))) if m else 1\n"
    "    rows = []\n"
    "    for _, nm, _, raw in _parse_lines(txt):\n"
    "        st = 'running' if nm in cur else ('done' if nm in done else ('failed' if nm in failed else ('verify' if nm in verify else 'pending')))\n"
    "        row = {'name': nm, 'status': st, 'line': raw.strip()}\n"
    "        if st == 'running' and claims.get(nm, ('', ''))[0]:\n"
    "            row['host'] = claims[nm][0]\n"
    "        rows.append(row)\n"
    "    out.append({'root': root, 'jobs': jobs, 'par': par, 'rows': rows, 'done': sorted(done), 'failed': sorted(failed), 'running': sorted(cur)})\n"
    "print(json.dumps({'ok': True, 'items': out}, ensure_ascii=False))\n"
)

_REMOTE_ADD = _REMOTE_COMMON + (
    "cfg = json.loads(sys.stdin.read())\n"
    "root, jobs, project = cfg['root'], cfg['jobs'], cfg['project']\n"
    "new_items = cfg['items']\n"
    "before = cfg.get('before')\n"
    "jp = os.path.join(root, jobs)\n"
    "if not os.path.isfile(jp):\n"
    "    print(json.dumps({'ok': False, 'code': 404, 'error': '清单文件不存在：%s' % jp}, ensure_ascii=False))\n"
    "    sys.exit(2)\n"
    "lk_path = jp + '.lock'\n"
    "with open(lk_path, 'w') as lk:\n"
    "    _list_lock(lk)\n"
    "    txt = open(jp).read()\n"
    "    st_dir = _env_state(root, jobs)\n"
    "    cur, done, failed, _cl, _vf = _locked_state(st_dir)\n"
    "    parsed = _parse_lines(txt)\n"
    "    existing = {nm for _, nm, _, _ in parsed} | cur\n"
    "    # same_ok（queue move 写目标、写回源，#581）：同名且整行一字不差的已经在了，算这一行已写过（already），可以原样再发；同名但内容不同照旧拒\n"
    "    have = {}\n"
    "    for _, nm, _, raw in parsed:\n"
    "        have.setdefault(nm, raw.strip())\n"
    "    already = [it['name'] for it in new_items if cfg.get('same_ok') and have.get(it['name']) == it['line'].strip()]\n"
    "    dup = [it['name'] for it in new_items if it['name'] in existing and it['name'] not in already]\n"
    "    if dup:\n"
    "        print(json.dumps({'ok': False, 'code': 409, 'error': '清单中已存在同名任务：%s' % '、'.join(dup)}, ensure_ascii=False))\n"
    "        sys.exit(2)\n"
    "    new_items = [it for it in new_items if it['name'] not in already]\n"
    "    raw_lines = txt.splitlines()\n"
    "    ins_lines = [it['line'] for it in new_items]\n"
    "    if not new_items:\n"
    "        merged_lines = raw_lines\n"
    "    elif cfg.get('restore'):\n"
    "        # 写回剪下的行（queue move 的共享清单源，#581）：各插回原位置（item 的 before），那一行此刻在跑、已结束也照插（本来就在它前面）；找不到的放末尾\n"
    "        pos = {}\n"
    "        for idx, nm, _, _ in parsed:\n"
    "            pos.setdefault(nm, idx)\n"
    "        at, tail = {}, []\n"
    "        for it in new_items:\n"
    "            if it.get('before') in pos:\n"
    "                at.setdefault(pos[it['before']], []).append(it['line'])\n"
    "            else:\n"
    "                tail.append(it['line'])\n"
    "        merged_lines = []\n"
    "        for i, l in enumerate(raw_lines):\n"
    "            merged_lines += at.get(i, []) + [l]\n"
    "        merged_lines += tail\n"
    "    elif before:\n"
    "        hit_idx = None\n"
    "        for idx, nm, _, _ in parsed:\n"
    "            if nm == before:\n"
    "                hit_idx = idx\n"
    "                break\n"
    "        if hit_idx is None:\n"
    "            print(json.dumps({'ok': False, 'code': 404, 'error': '找不到插前目标任务：%s' % before}, ensure_ascii=False))\n"
    "            sys.exit(2)\n"
    "        if before in cur or before in done or before in failed:\n"
    "            print(json.dumps({'ok': False, 'code': 409, 'error': '任务 %s 已在运行或已结束，不能插在它前面' % before}, ensure_ascii=False))\n"
    "            sys.exit(2)\n"
    "        merged_lines = raw_lines[:hit_idx] + ins_lines + raw_lines[hit_idx:]\n"
    "    else:\n"
    "        merged_lines = raw_lines + ins_lines\n"
    "    merged_txt = '\\n'.join(merged_lines) + ('\\n' if merged_lines else '')\n"
    "    cyc = new_items and _check_cycle(merged_txt, project, done, failed, cur)\n"
    "    if cyc:\n"
    "        print(json.dumps({'ok': False, 'code': 400, 'error': '写入后依赖成环，已拒绝落盘：%s' % cyc}, ensure_ascii=False))\n"
    "        sys.exit(2)\n"
    "    if new_items:\n"
    "        tmp = '%s.tmp.%d' % (jp, os.getpid())\n"
    "        with open(tmp, 'w') as f:\n"
    "            f.write(merged_txt)\n"
    "        os.replace(tmp, jp)\n"
    "print(json.dumps({'ok': True, 'added': [it['name'] for it in new_items], 'already': already, 'total': len(_parse_lines(merged_txt)), 'before': before}, ensure_ascii=False))\n"
)

_REMOTE_RM = _REMOTE_COMMON + (
    "cfg = json.loads(sys.stdin.read())\n"
    "root, jobs = cfg['root'], cfg['jobs']\n"
    "names = cfg['names']\n"
    "want = set(names)\n"
    "jp = os.path.join(root, jobs)\n"
    "if not os.path.isfile(jp):\n"
    "    print(json.dumps({'ok': False, 'code': 404, 'error': '清单文件不存在：%s' % jp}, ensure_ascii=False))\n"
    "    sys.exit(2)\n"
    "lk_path = jp + '.lock'\n"
    "with open(lk_path, 'w') as lk:\n"
    "    _list_lock(lk)\n"
    "    txt = open(jp).read()\n"
    "    st_dir = _env_state(root, jobs)\n"
    "    cur, done, failed, _cl, _vf = _locked_state(st_dir)\n"
    "    busy = [n for n in names if n in cur]\n"
    "    if busy:\n"
    "        print(json.dumps({'ok': False, 'code': 409, 'error': '任务正在运行中，禁止删除：%s' % '、'.join(busy)}, ensure_ascii=False))\n"
    "        sys.exit(2)\n"
    "    parsed = _parse_lines(txt)\n"
    "    present = {nm for _, nm, _, _ in parsed}\n"
    "    expect = cfg.get('expect')\n"
    "    gone = []\n"
    "    if expect is not None:\n"
    "        # expect（queue move 删源，#581）：{任务: 整行}，只删一字不差的那几行；已经不在的算删过了（gone，可以原样再发）；同名但内容变了的不删\n"
    "        have = {}\n"
    "        for _, nm, _, raw in parsed:\n"
    "            have.setdefault(nm, raw.strip())\n"
    "        gone = [n for n in names if n not in present]\n"
    "        changed = [n for n in names if n in present and have[n] != (expect.get(n) or '').strip()]\n"
    "        if changed:\n"
    "            print(json.dumps({'ok': False, 'code': 409, 'error': '源清单里这几行刚被改过，没有删：%s' % '、'.join(changed)}, ensure_ascii=False))\n"
    "            sys.exit(2)\n"
    "        want = set(names) - set(gone)\n"
    "    missing = [n for n in names if n not in present and n not in gone]\n"
    "    if missing:\n"
    "        print(json.dumps({'ok': False, 'code': 404, 'error': '清单中找不到任务：%s' % '、'.join(missing)}, ensure_ascii=False))\n"
    "        sys.exit(2)\n"
    "    drop_idx = {idx for idx, nm, _, _ in parsed if nm in want}\n"
    "    raw_lines = txt.splitlines()\n"
    "    kept = [l for i, l in enumerate(raw_lines) if i not in drop_idx]\n"
    "    new_txt = '\\n'.join(kept) + ('\\n' if kept else '')\n"
    "    tmp = '%s.tmp.%d' % (jp, os.getpid())\n"
    "    with open(tmp, 'w') as f:\n"
    "        f.write(new_txt)\n"
    "    os.replace(tmp, jp)\n"
    "print(json.dumps({'ok': True, 'removed': [n for n in names if n not in gone], 'gone': gone, 'remaining': len(_parse_lines(new_txt))}, ensure_ascii=False))\n"
)

_REMOTE_RETRY = _REMOTE_COMMON + (
    "cfg = json.loads(sys.stdin.read())\n"
    "root, jobs, project = cfg['root'], cfg['jobs'], cfg['project']\n"
    "names = list(cfg.get('names') or [])\n"
    "all_failed = bool(cfg.get('all_failed'))\n"
    "force = bool(cfg.get('force'))\n"
    "shared = bool(cfg.get('shared'))\n"
    "alive = set(cfg.get('alive') or ())\n"
    "jp = os.path.join(root, jobs)\n"
    "if not os.path.isfile(jp):\n"
    "    print(json.dumps({'ok': False, 'code': 404, 'error': '清单文件不存在：%s' % jp}, ensure_ascii=False))\n"
    "    sys.exit(2)\n"
    "lk_path = jp + '.lock'\n"
    "with open(lk_path, 'w') as lk:\n"
    "    _list_lock(lk)\n"
    "    txt = open(jp).read()\n"
    "    st_dir = _env_state(root, jobs)\n"
    "    cur, done, failed, claims, verify = _locked_state(st_dir)\n"
    "    parsed = _parse_lines(txt)\n"
    "    present_order = list(dict.fromkeys(nm for _, nm, _, _ in parsed))\n"
    "    present = set(present_order)\n"
    "    forced = []\n"
    "    if all_failed:\n"
    "        targets = [nm for nm in present_order if nm in failed and nm not in cur and nm not in done]\n"
    "        if not targets:\n"
    "            print(json.dumps({'ok': True, 'retried': [], 'all_failed': True}, ensure_ascii=False))\n"
    "            sys.exit(0)\n"
    "    else:\n"
    "        missing = [n for n in names if n not in present]\n"
    "        if missing:\n"
    "            print(json.dumps({'ok': False, 'code': 404, 'error': '清单中找不到任务：%s' % '、'.join(missing)}, ensure_ascii=False))\n"
    "            sys.exit(2)\n"
    "        busy = [n for n in names if n in cur]\n"
    "        if busy and not force:\n"
    "            held = ['%s（主机 %s）' % (n, claims[n][0]) for n in busy if claims.get(n, ('', ''))[1] or (shared and claims.get(n, ('', ''))[0])]\n"
    "            tip = '；共享清单的行所在主机失联、确认那台不在跑了，可加 --force 收回：%s' % '、'.join(held) if held else ''\n"
    "            print(json.dumps({'ok': False, 'code': 409, 'error': '任务正在运行中，禁止重跑：%s%s' % ('、'.join(busy), tip)}, ensure_ascii=False))\n"
    "            sys.exit(2)\n"
    "        # --force 只收回共享清单的认领行（#581），且放它的主机已失联满 10 分钟或已归还（看板给的 alive 里没有它）\n"
    "        not_claim = [n for n in busy if not (claims.get(n, ('', ''))[1] or (shared and claims.get(n, ('', ''))[0]))]\n"
    "        if not_claim:\n"
    "            print(json.dumps({'ok': False, 'code': 409, 'error': '--force 只用于共享清单里所在主机失联的行，这些行不是共享认领的：%s' % '、'.join(not_claim)}, ensure_ascii=False))\n"
    "            sys.exit(2)\n"
    "        live = ['%s（主机 %s）' % (n, claims[n][0]) for n in busy if claims[n][0] in alive]\n"
    "        if live:\n"
    "            print(json.dumps({'ok': False, 'code': 409, 'error': '所在主机还在线，这些行可能还在跑，不能 --force：%s；要停先用 labmon queue kill' % '、'.join(live)}, ensure_ascii=False))\n"
    "            sys.exit(2)\n"
    "        already_done = [n for n in names if n in done]\n"
    "        if already_done:\n"
    "            print(json.dumps({'ok': False, 'code': 409, 'error': '任务已完成（.done），不能用 queue retry 重跑：%s' % '、'.join(already_done)}, ensure_ascii=False))\n"
    "            sys.exit(2)\n"
    "        not_failed = [n for n in names if n not in failed and n not in verify and n not in busy]\n"
    "        if not_failed:\n"
    "            print(json.dumps({'ok': False, 'code': 409, 'error': '任务不在失败或待核验状态（缺少 .failed / .verify）：%s' % '、'.join(not_failed)}, ensure_ascii=False))\n"
    "            sys.exit(2)\n"
    "        targets = names\n"
    "        forced = [{'name': n, 'host': claims[n][0], 'attempt': claims[n][1]} for n in busy]\n"
    "        for f in forced:\n"
    "            try:\n"
    "                f['rc'] = open(os.path.join(st_dir, '%s.%s.rc' % (f['name'], f['attempt']))).read().strip()\n"
    "            except OSError:\n"
    "                pass\n"
    "    new_failed = failed - set(targets)\n"
    "    cur = cur - {f['name'] for f in forced}\n"
    "    cyc = _check_cycle(txt, project, done, new_failed, cur)\n"
    "    if cyc:\n"
    "        print(json.dumps({'ok': False, 'code': 400, 'error': '恢复待跑后依赖成环，已拒绝重跑：%s' % cyc}, ensure_ascii=False))\n"
    "        sys.exit(2)\n"
    "    if forced:\n"
    "        # 收回认领行：删掉它在 current 里那一行（与 worker 同一把清单锁），旧 owner 回来时核不到自己的行，结果作废并停下（attempt 隔离）\n"
    "        cf = os.path.join(st_dir, 'current')\n"
    "        gone = {f['name'] for f in forced}\n"
    "        keep = [l for l in open(cf).read().splitlines() if l.split() and l.split()[0] not in gone]\n"
    "        if keep:\n"
    "            tmp = '%s.tmp.%d' % (cf, os.getpid())\n"
    "            with open(tmp, 'w') as f:\n"
    "                f.write('\\n'.join(keep) + '\\n')\n"
    "            os.replace(tmp, cf)\n"
    "        else:\n"
    "            os.remove(cf)\n"
    "    old_rc = []\n"
    "    try:\n"
    "        for fn in os.listdir(st_dir):\n"
    "            m = re.match(r'(.+)\\.a\\d+\\.rc$', fn)\n"
    "            if m and m.group(1) in targets:\n"
    "                old_rc.append(fn)\n"
    "    except OSError:\n"
    "        pass\n"
    "    for n in targets:\n"
    "        for ext in ('.rc', '.failed', '.verify'):\n"
    "            fp = os.path.join(st_dir, n + ext)\n"
    "            if os.path.exists(fp):\n"
    "                try:\n"
    "                    os.remove(fp)\n"
    "                except FileNotFoundError:\n"
    "                    pass\n"
    "    for fn in old_rc:\n"
    "        try:\n"
    "            os.remove(os.path.join(st_dir, fn))\n"
    "        except OSError:\n"
    "            pass\n"
    "    st0 = os.stat(jp)\n"
    "    os.utime(jp, None)\n"
    "    if os.stat(jp).st_mtime_ns == st0.st_mtime_ns:\n"
    "        os.utime(jp, ns=(st0.st_atime_ns, st0.st_mtime_ns + 1000000000))\n"
    "print(json.dumps({'ok': True, 'retried': targets, 'all_failed': all_failed, 'forced': forced}, ensure_ascii=False))\n"
)

_REMOTE_EXTRACT = _REMOTE_COMMON + (
    "cfg = json.loads(sys.stdin.read())\n"
    "root, jobs, names = cfg['root'], cfg['jobs'], cfg['names']\n"
    "jp = os.path.join(root, jobs)\n"
    "if not os.path.isfile(jp):\n"
    "    print(json.dumps({'ok': False, 'code': 404, 'error': '源清单文件不存在：%s' % jp}, ensure_ascii=False))\n"
    "    sys.exit(2)\n"
    "lk_path = jp + '.lock'\n"
    "with open(lk_path, 'w') as lk:\n"
    "    _list_lock(lk)\n"
    "    txt = open(jp).read()\n"
    "    st_dir = _env_state(root, jobs)\n"
    "    cur, done, failed, _cl, unsure = _locked_state(st_dir)\n"
    "    busy = [n for n in names if n in cur]\n"
    "    if busy:\n"
    "        print(json.dumps({'ok': False, 'code': 409, 'error': '源任务正在运行中，禁止挪行：%s' % '、'.join(busy)}, ensure_ascii=False))\n"
    "        sys.exit(2)\n"
    "    ended = [n for n in names if n in done or n in failed]\n"
    "    if ended:\n"
    "        print(json.dumps({'ok': False, 'code': 409, 'error': '源任务已结束（.done/.failed），不能挪行：%s' % '、'.join(ended)}, ensure_ascii=False))\n"
    "        sys.exit(2)\n"
    "    unsure = [n for n in names if n in unsure]\n"
    "    if unsure:\n"
    "        print(json.dumps({'ok': False, 'code': 409, 'error': '源任务待核验（.verify，上次中断、结果未知），先核对输出再 queue retry，不能挪行：%s' % '、'.join(unsure)}, ensure_ascii=False))\n"
    "        sys.exit(2)\n"
    "    parsed = _parse_lines(txt)\n"
    "    by_name = {}\n"
    "    for _, nm, _, raw in parsed:\n"
    "        by_name.setdefault(nm, raw.strip())\n"
    "    missing = [n for n in names if n not in by_name]\n"
    "    if missing:\n"
    "        print(json.dumps({'ok': False, 'code': 404, 'error': '源清单中找不到任务：%s' % '、'.join(missing)}, ensure_ascii=False))\n"
    "        sys.exit(2)\n"
    "    lines = [by_name[n] for n in names]\n"
    "    d_done, d_failed, d_pending = _collect_disk_deps(cfg.get('project') or '', root, jobs, parsed, cur, done, failed, cfg.get('peer_queues'))\n"
    "    # anchors：每一行原位置后面第一条不挪的行（剪下后写回时各插在它前面；None 是原来就在末尾），不连续的几行也能按原位写回\n"
    "    want = set(names)\n"
    "    drop_idx = {idx for idx, nm, _, _ in parsed if nm in want}\n"
    "    anchors = {nm: next((n2 for i2, n2, _, _ in parsed if i2 > idx and n2 not in want), None) for idx, nm, _, _ in parsed if nm in want}\n"
    "    if cfg.get('cut'):\n"
    "        # 算力池共享清单（#581）：核对与剪掉在同一把清单锁里，剪下的行池内各台再也认领不到；只剪预读时看到的原样（expect），这之间被改过就不剪\n"
    "        if cfg.get('expect') is not None and lines != cfg['expect']:\n"
    "            print(json.dumps({'ok': False, 'code': 409, 'error': '源清单里这几行刚被改过，没有挪：请重试'}, ensure_ascii=False))\n"
    "            sys.exit(2)\n"
    "        kept = [l for i, l in enumerate(txt.splitlines()) if i not in drop_idx]\n"
    "        tmp = '%s.tmp.%d' % (jp, os.getpid())\n"
    "        with open(tmp, 'w') as f:\n"
    "            f.write('\\n'.join(kept) + ('\\n' if kept else ''))\n"
    "        os.replace(tmp, jp)\n"
    "print(json.dumps({'ok': True, 'lines': lines, 'anchors': anchors, 'done': sorted(done), 'failed': sorted(failed), 'disk_done': [list(x) for x in d_done], 'disk_failed': [list(x) for x in d_failed], 'disk_pending': [list(x) for x in d_pending]}, ensure_ascii=False))\n"
)

_REMOTE_REORDER = _REMOTE_COMMON + (
    "cfg = json.loads(sys.stdin.read())\n"
    "root, jobs, project = cfg['root'], cfg['jobs'], cfg['project']\n"
    "names = cfg['names']\n"
    "before = cfg.get('before')\n"
    "want = set(names)\n"
    "jp = os.path.join(root, jobs)\n"
    "if not os.path.isfile(jp):\n"
    "    print(json.dumps({'ok': False, 'code': 404, 'error': '清单文件不存在：%s' % jp}, ensure_ascii=False))\n"
    "    sys.exit(2)\n"
    "lk_path = jp + '.lock'\n"
    "with open(lk_path, 'w') as lk:\n"
    "    _list_lock(lk)\n"
    "    txt = open(jp).read()\n"
    "    st_dir = _env_state(root, jobs)\n"
    "    cur, done, failed, _cl, _vf = _locked_state(st_dir)\n"
    "    busy = [n for n in names if n in cur]\n"
    "    if busy:\n"
    "        print(json.dumps({'ok': False, 'code': 409, 'error': '任务正在运行中，禁止重排：%s' % '、'.join(busy)}, ensure_ascii=False))\n"
    "        sys.exit(2)\n"
    "    ended = [n for n in names if n in done or n in failed]\n"
    "    if ended:\n"
    "        print(json.dumps({'ok': False, 'code': 409, 'error': '任务已结束（.done/.failed），不能重排：%s' % '、'.join(ended)}, ensure_ascii=False))\n"
    "        sys.exit(2)\n"
    "    parsed = _parse_lines(txt)\n"
    "    first_row = {}\n"
    "    for idx, nm, cmd, raw in parsed:\n"
    "        first_row.setdefault(nm, (idx, cmd, raw))\n"
    "    missing = [n for n in names if n not in first_row]\n"
    "    if missing:\n"
    "        print(json.dumps({'ok': False, 'code': 404, 'error': '清单中找不到任务：%s' % '、'.join(missing)}, ensure_ascii=False))\n"
    "        sys.exit(2)\n"
    "    before_idx = None\n"
    "    if before:\n"
    "        if before in want:\n"
    "            print(json.dumps({'ok': False, 'code': 400, 'error': '插前目标 %s 不能与被重排任务同名' % before}, ensure_ascii=False))\n"
    "            sys.exit(2)\n"
    "        if before not in first_row:\n"
    "            print(json.dumps({'ok': False, 'code': 404, 'error': '找不到插前目标任务：%s' % before}, ensure_ascii=False))\n"
    "            sys.exit(2)\n"
    "        if before in cur or before in done or before in failed:\n"
    "            print(json.dumps({'ok': False, 'code': 409, 'error': '任务 %s 已在运行或已结束，不能插在它前面' % before}, ensure_ascii=False))\n"
    "            sys.exit(2)\n"
    "        before_idx = first_row[before][0]\n"
    "        d_done, d_failed, d_pending = _collect_disk_deps(project, root, jobs, parsed, cur, done, failed, cfg.get('peer_queues'))\n"
    "        dep_idx = merge_dep_state(cfg.get('board_done'), cfg.get('board_failed'), cfg.get('board_pending'), d_done, d_failed, d_pending)\n"
    "        dep_blocked = []\n"
    "        for n in names:\n"
    "            for p, dn, anyok in _dep_keys_full(first_row[n][1], project):\n"
    "                st = dep_idx.get((p, dn))\n"
    "                satisfied = (st == 'done') or (anyok and st == 'failed')\n"
    "                if not satisfied:\n"
    "                    dep_blocked.append(n)\n"
    "                    break\n"
    "        if dep_blocked:\n"
    "            print(json.dumps({'ok': False, 'code': 400, 'error': '被重排任务 %s 带有未完成的 after=/afterany= 依赖，禁止使用 --before 插到 %s 前面（防止逆序阻塞或成环）' % ('、'.join(dep_blocked), before)}, ensure_ascii=False))\n"
    "            sys.exit(2)\n"
    "    move_idx = {idx for idx, nm, _, _ in parsed if nm in want}\n"
    "    raw_lines = txt.splitlines()\n"
    "    kept = [(i, l) for i, l in enumerate(raw_lines) if i not in move_idx]\n"
    "    moved_lines = [first_row[n][2] for n in names]\n"
    "    if before_idx is not None:\n"
    "        ins_pos = next(pos for pos, (i, _) in enumerate(kept) if i == before_idx)\n"
    "        new_lines = [l for _, l in kept[:ins_pos]] + moved_lines + [l for _, l in kept[ins_pos:]]\n"
    "    else:\n"
    "        new_lines = [l for _, l in kept] + moved_lines\n"
    "    changed = (new_lines != raw_lines)\n"
    "    if changed:\n"
    "        new_txt = '\\n'.join(new_lines) + ('\\n' if new_lines else '')\n"
    "        cyc = _check_cycle(new_txt, project, done, failed, cur)\n"
    "        if cyc:\n"
    "            print(json.dumps({'ok': False, 'code': 400, 'error': '重排后依赖成环或窗口死锁，已拒绝落盘：%s' % cyc}, ensure_ascii=False))\n"
    "            sys.exit(2)\n"
    "        tmp = '%s.tmp.%d' % (jp, os.getpid())\n"
    "        with open(tmp, 'w') as f:\n"
    "            f.write(new_txt)\n"
    "        os.replace(tmp, jp)\n"
    "print(json.dumps({'ok': True, 'reordered': names, 'changed': changed, 'total': len(_parse_lines('\\n'.join(new_lines)))}, ensure_ascii=False))\n"
)

_REMOTE_PAR = _REMOTE_COMMON + (
    "cfg = json.loads(sys.stdin.read())\n"
    "root, jobs, project, par = cfg['root'], cfg['jobs'], cfg['project'], int(cfg['par'])\n"
    "jp = os.path.join(root, jobs)\n"
    "if not os.path.isfile(jp):\n"
    "    print(json.dumps({'ok': False, 'code': 404, 'error': '清单文件不存在：%s' % jp}, ensure_ascii=False))\n"
    "    sys.exit(2)\n"
    "lk_path = jp + '.lock'\n"
    "with open(lk_path, 'w') as lk:\n"
    "    _list_lock(lk)\n"
    "    txt = open(jp).read()\n"
    "    m = PAR_RE.search(txt or '')\n"
    "    old_par = max(1, int(m.group(1))) if m else 1\n"
    "    raw_lines = (txt or '').splitlines()\n"
    "    replaced = False\n"
    "    for i, line in enumerate(raw_lines):\n"
    "        if PAR_RE.match(line):\n"
    "            raw_lines[i] = PAR_ASSIGN_RE.sub('par=%d' % par, line, count=1)\n"
    "            replaced = True\n"
    "            break\n"
    "    if not replaced:\n"
    "        raw_lines.insert(0, '# labmon: par=%d' % par)\n"
    "    new_txt = '\\n'.join(raw_lines) + '\\n'\n"
    "    st_dir = _env_state(root, jobs)\n"
    "    cur, done, failed, _cl, _vf = _locked_state(st_dir)\n"
    "    cyc = _check_cycle(new_txt, project, done, failed, cur)\n"
    "    if cyc:\n"
    "        print(json.dumps({'ok': False, 'code': 400, 'error': '调整并行数后依赖成环或窗口死锁，已拒绝落盘：%s' % cyc}, ensure_ascii=False))\n"
    "        sys.exit(2)\n"
    "    tmp = '%s.tmp.%d' % (jp, os.getpid())\n"
    "    with open(tmp, 'w') as f:\n"
    "        f.write(new_txt)\n"
    "    os.replace(tmp, jp)\n"
    "print(json.dumps({'ok': True, 'old_par': old_par, 'par': par}, ensure_ascii=False))\n"
)

_REMOTE_READ_ENV = (
    "import json, os, re, sys\n"
    "cfg = json.loads(sys.stdin.read())\n"
    "root, jobs = cfg['root'], cfg['jobs']\n"
    "envf = os.path.join(root, re.sub(r'\\.txt$', '.env', jobs))\n"
    "if not os.path.isfile(envf):\n"
    "    print(json.dumps({'ok': True, 'exists': False, 'text': ''}, ensure_ascii=False))\n"
    "    sys.exit(0)\n"
    "try:\n"
    "    txt = open(envf).read()\n"
    "except OSError as e:\n"
    "    print(json.dumps({'ok': False, 'code': 502, 'error': '读取源 .env 失败：%s' % e}, ensure_ascii=False))\n"
    "    sys.exit(2)\n"
    "print(json.dumps({'ok': True, 'exists': True, 'text': txt}, ensure_ascii=False))\n"
)

_REMOTE_NEW = "import fcntl, json, os, posixpath, re, sys\n" + _LIST_LOCK_SRC + (
    "WIN_DRIVE_RE = re.compile(r'^[A-Za-z]:(?:[\\\\/]|$)')\n"
    f"USER_PREFIX_PLACEHOLDERS = {WP.USER_PREFIX_PLACEHOLDERS!r}\n"
    f"_SENSITIVE_POSIX_ROOTS = {WP._SENSITIVE_POSIX_ROOTS!r}\n"
    f"_SENSITIVE_WIN_TAILS = {WP._SENSITIVE_WIN_TAILS!r}\n"
    f"_SENSITIVE_SEGMENTS = frozenset({sorted(WP._SENSITIVE_SEGMENTS)!r})\n"
) + "\n".join(inspect.getsource(fn) for fn in (
    WP.norm_path, WP.path_parts, WP.path_key, WP.path_under, WP.list_path,
    WP.sensitive_root_reason, WP.rewrite_queue_env,
    WP._match_user_prefix_tmpl, WP.realpath_user_prefix, WP.user_fence_inside, WP.standalone_root_inside,
)) + "\n" + (
    "cfg = json.loads(sys.stdin.read())\n"
    "root, jobs = cfg['root'], cfg['jobs']\n"
    "jobs_text, env_text = cfg['jobs_text'], cfg['env_text']\n"
    "data_root = cfg.get('data_root')\n"
    "user_root_prefix = cfg.get('user_root_prefix')\n"
    "user_fence = cfg.get('user_fence')\n"
    "user_fence_child = bool(cfg.get('user_fence_child'))\n"
    "ext_runs = cfg.get('external_runs')\n"
    "if not os.path.isdir(root):\n"
    "    print(json.dumps({'ok': False, 'code': 404, 'error': '清单目录不存在：%s（请先确认项目目录已初始化）' % root}, ensure_ascii=False))\n"
    "    sys.exit(2)\n"
    "real_root = os.path.realpath(os.path.expanduser(root))\n"
    "bad_root = sensitive_root_reason(real_root)\n"
    "if bad_root:\n"
    "    print(json.dumps({'ok': False, 'code': 400, 'error': bad_root}, ensure_ascii=False))\n"
    "    sys.exit(2)\n"
    "if isinstance(user_fence, str) and user_fence.strip():\n"
    "    if not user_fence_inside(root, user_fence, require_child=user_fence_child):\n"
    "        rf = os.path.realpath(os.path.expanduser(user_fence.strip()))\n"
    "        print(json.dumps({'ok': False, 'code': 403, 'error': '清单目录真实路径越出你的受控用户目录 %s（请检查是否存在指向他人目录的符号链接）' % rf}, ensure_ascii=False))\n"
    "        sys.exit(2)\n"
    "if data_root:\n"
    "    if not standalone_root_inside(root, data_root, user_root_prefix=user_root_prefix, resolve=True):\n"
    "        dr_disp = os.path.expanduser(data_root).rstrip('/\\\\')\n"
    "        print(json.dumps({'ok': False, 'code': 400, 'error': '独立主机须在 %s/projects/<项目>/（公共独立机普通用户在 %s/users/<账号>/projects/<项目>/）下创建清单，避免污染原代码仓库（如确需原地运行，可开启 allow_outside_root）' % (dr_disp, dr_disp)}, ensure_ascii=False))\n"
    "        sys.exit(2)\n"
    "final_state, final_logs = None, None\n"
    "if isinstance(ext_runs, dict) and ext_runs.get('data_root'):\n"
    "    dr_exp = os.path.expanduser(ext_runs['data_root'])\n"
    "    inside_proj = standalone_root_inside(root, dr_exp, user_root_prefix=user_root_prefix, resolve=True)\n"
    "    if inside_proj:\n"
    "        env_text = ext_runs.get('fallback_env_text', env_text)\n"
    "        final_state = ext_runs.get('fallback_state')\n"
    "        final_logs = ext_runs.get('fallback_logs')\n"
    "    else:\n"
    "        run_base = os.path.join(dr_exp, 'runs', ext_runs['project'], ext_runs['slug'])\n"
    "        env_text, final_state, final_logs = rewrite_queue_env(env_text, os.path.join(run_base, 'state'), os.path.join(run_base, 'logs'))\n"
    "jp = os.path.join(root, jobs)\n"
    "ep = os.path.join(root, re.sub(r'\\.txt$', '.env', jobs))\n"
    "parent = os.path.dirname(jp)\n"
    "if parent and not os.path.isdir(parent):\n"
    "    os.makedirs(parent, exist_ok=True)\n"
    "lk_path = jp + '.lock'\n"
    "with open(lk_path, 'w') as lk:\n"
    "    _list_lock(lk)\n"
    "    if os.path.exists(jp):\n"
    "        print(json.dumps({'ok': False, 'code': 409, 'error': '清单文件已存在，禁止覆盖：%s' % jp}, ensure_ascii=False))\n"
    "        sys.exit(2)\n"
    "    if os.path.exists(ep):\n"
    "        print(json.dumps({'ok': False, 'code': 409, 'error': '配套 .env 文件已存在，禁止覆盖：%s' % ep}, ensure_ascii=False))\n"
    "        sys.exit(2)\n"
    "    etmp = '%s.tmp.%d' % (ep, os.getpid())\n"
    "    with open(etmp, 'w') as f:\n"
    "        f.write(env_text)\n"
    "    os.replace(etmp, ep)\n"
    "    jtmp = '%s.tmp.%d' % (jp, os.getpid())\n"
    "    with open(jtmp, 'w') as f:\n"
    "        f.write(jobs_text)\n"
    "    os.replace(jtmp, jp)\n"
    "out = {'ok': True, 'jobs_path': jp, 'env_path': ep}\n"
    "if final_state:\n"
    "    out['queue_state'] = final_state\n"
    "if final_logs:\n"
    "    out['queue_logs'] = final_logs\n"
    "print(json.dumps(out, ensure_ascii=False))\n"
)

_REMOTE_ROLLBACK_NEW = (
    "import json, os, re, sys\n"
    "cfg = json.loads(sys.stdin.read())\n"
    "root, jobs = cfg['root'], cfg['jobs']\n"
    "for p in (os.path.join(root, jobs), os.path.join(root, re.sub(r'\\.txt$', '.env', jobs))):\n"
    "    try:\n"
    "        if os.path.isfile(p):\n"
    "            os.unlink(p)\n"
    "    except OSError:\n"
    "        pass\n"
    "print(json.dumps({'ok': True}, ensure_ascii=False))\n"
)

_REMOTE_KILL = (
    "import fcntl, json, os, sys\n"
    "cfg = json.loads(sys.stdin.read())\n"
    "wh = os.path.expanduser(cfg.get('worker_home') or '')\n"
    "host = str(cfg.get('host') or '')\n"
    "req = cfg.get('req') or {}\n"
    "if not wh or not host:\n"
    "    print(json.dumps({'ok': False, 'code': 409, 'error': '缺少目标主机的 worker_home 或主机 id'}, ensure_ascii=False))\n"
    "    sys.exit(2)\n"
    "hdir = os.path.join(wh, 'hosts', host)\n"
    "os.makedirs(hdir, exist_ok=True)\n"
    "kp = os.path.join(hdir, 'kills.json')\n"
    "with open(kp + '.lock', 'w') as lk:\n"
    "    try:\n"
    "        fcntl.flock(lk, fcntl.LOCK_EX)\n"
    "    except OSError:\n"
    "        pass\n"
    "    cur = []\n"
    "    if os.path.exists(kp):\n"
    "        try:\n"
    "            raw = json.loads(open(kp).read() or '[]')\n"
    "            if isinstance(raw, list):\n"
    "                cur = raw\n"
    "        except (OSError, ValueError):\n"
    "            cur = []\n"
    "    key = (req.get('project'), req.get('name'), req.get('pid'))\n"
    "    dup = any(isinstance(x, dict) and (x.get('project'), x.get('name'), x.get('pid')) == key for x in cur)\n"
    "    if not dup:\n"
    "        cur.append(req)\n"
    "        tmp = '%s.tmp.%d' % (kp, os.getpid())\n"
    "        with open(tmp, 'w') as f:\n"
    "            f.write(json.dumps(cur, ensure_ascii=False))\n"
    "        os.replace(tmp, kp)\n"
    "print(json.dumps({'ok': True, 'dedup': dup, 'path': kp}, ensure_ascii=False))\n"
)


# ---------- 四个受控队列操作 ----------
def ls_queues(who: U.Ident | None, project: str, *, host: str | None = None, jobs: str | None = None,
              root: str | None = None, snap: dict | None = None, ssh_fn=None) -> dict:
    """列出项目已登记队列及任务行状态（按共享域合并单条 SSH 读取）。"""
    if not project or not PJ.ID_RE.fullmatch(project):
        raise QueueError(400, "缺少或非法的项目 id")
    if root is not None and jobs is not None:
        check_queue_path(root, jobs)
    elif root is not None:
        if "\x00" in root or "\r" in root or "\n" in root or not WP.is_abs_path(root) or ".." in WP.path_parts(root):
            raise QueueError(400, f"清单目录 root 无效：{root}")
    elif jobs is not None:
        if "\x00" in jobs or "\r" in jobs or "\n" in jobs or WP.is_abs_path(jobs) or ".." in WP.path_parts(jobs):
            raise QueueError(400, f"清单文件 jobs 无效：{jobs}")

    snap = snapshot() if snap is None else snap
    want_pool = bool(host and (CF.is_entry(host)))
    pcfg, dom_home = _entry_target(who, project, host, root=root, jobs=jobs, snap=snap) if host else (None, None)
    if who is not None and host and not want_pool:
        if who.role == "admin":
            try:
                U.need_host(who, host)
                U.need_host_project(who, host, project)
            except U.Denied as e:
                raise QueueError(e.code, e.msg) from e
        else:
            hc = next((h for h in CF.user_hosts() if str(h.get("id")) == str(host)), None)
            if CF.is_other_private_host(hc, who):
                raise QueueError(403, f"主机 {host} 是他人的个人私有主机，仅归机主本人独占使用")

    norm_j = WP.norm_path(jobs.strip()) if jobs else None
    norm_r = WP.norm_path(root.strip()) if root else None
    cfg_by_id = {str(h.get("id")): h for h in CF.user_hosts() if h.get("id")} if who is not None else {}
    adm_projs = U.admin_projects(who) if (who is not None and who.role == "admin") else None
    blocked_personal = False
    found: list[dict] = []
    for x in (snap or {}).get("regs") or []:
        xh = str(x.get("host") or "")
        xhome = x.get("home") or None
        for q in x.get("queues") or []:
            if q.get("project") != project:
                continue
            qr, qj = q.get("root"), q.get("jobs")
            if not (qr and qj):
                continue
            if host and not _host_matches(xh, q, host, pcfg if want_pool else None, dom_home, xhome):
                continue
            if who is not None and not U.may_host(who, xh):
                qp = _reg_pool_id(xh, q)
                if who.role == "admin" or not (qp and PO.member(who, qp)):
                    continue
            if adm_projs is not None and not WP.is_shared_host(xh) and not U.can_host_project(who, cfg_by_id.get(xh), project, own_projs=adm_projs):
                blocked_personal = True
                continue
            if norm_r and norm_j:
                if not WP.same_list(q, norm_r, norm_j):
                    continue
            elif norm_r:
                if WP.path_key(str(qr)) != WP.path_key(norm_r):
                    continue
            elif norm_j:
                if WP.norm_path(str(qj)) != norm_j:
                    continue
            found.append({
                "host": xh, "root": WP.norm_path(str(qr)), "jobs": WP.norm_path(str(qj)),
                "project": project, "pool": _reg_pool_id(xh, q), "home": xhome,
                "standalone": bool(x.get("standalone")),
            })
    if blocked_personal and not found:
        raise QueueError(403, "在他人共享的个人主机上只能操作你自己名下的项目")

    # 按共享域/主机分组批量读，减少 SSH 次数
    groups: dict[tuple[str, str], list[dict]] = {}
    for it in found:
        gkey = ("home", it["home"].rstrip("/")) if it["home"] and not it.get("standalone") else ("host", it["host"])
        groups.setdefault(gkey, []).append(it)

    queues_out: list[dict] = []
    for _gk, items in groups.items():
        rep = items[0]
        res = _run_remote(rep["host"], rep["home"], _REMOTE_LS,
                          {"items": [{"root": it["root"], "jobs": it["jobs"]} for it in items]},
                          ssh_fn=ssh_fn, op="queue_ls", who=who)
        by_rj = {(r["root"], r["jobs"]): r for r in res.get("items") or []}
        for it in items:
            raw = by_rj.get((it["root"], it["jobs"])) or {}
            snap_run = _snap_running_names(
                snap, it["root"], it["jobs"],
                host=it["host"], home=it["home"], standalone=it.get("standalone", False),
            )
            rows = []
            counts = {"total": 0, "pending": 0, "running": 0, "done": 0, "failed": 0, "verify": 0}
            for row in raw.get("rows") or []:
                st = "running" if row["name"] in snap_run else row["status"]
                rows.append({"name": row["name"], "status": st, "line": row["line"],
                             **({"host": row["host"]} if st == "running" and row.get("host") else {})})
                counts["total"] += 1
                counts[st] = counts.get(st, 0) + 1
            queues_out.append({
                "host": it["host"], "root": it["root"], "jobs": it["jobs"],
                "project": project, "pool": it["pool"], "par": raw.get("par", 1),
                "error": raw.get("error"), "rows": rows, "counts": counts,
            })

    lines_out = []
    if not queues_out:
        lines_out.append(f"项目 {project} 当前没有匹配的已登记队列")
    else:
        for q in queues_out:
            tag = f" [pool:{q['pool']}]" if q.get("pool") else ""
            c = q["counts"]
            vtxt = f" / 待核验 {c['verify']}" if c.get("verify") else ""
            lines_out.append(f"[{q['host']}{tag}] {q['root']}/{q['jobs']}（共 {c['total']}：待跑 {c['pending']} / 在跑 {c['running']} / 完成 {c['done']} / 失败 {c['failed']}{vtxt}）")
            if q.get("error"):
                lines_out.append(f"  ! {q['error']}")
            for r in q["rows"]:
                at = f"@{r['host']}" if r.get("host") and WP.is_shared_host(q["host"]) else ""
                lines_out.append(f"  [{r['status']}{at}] {r['line']}")
    return {"ok": True, "project": project, "queues": queues_out, "out": "\n".join(lines_out) + "\n"}


def add_jobs(who: U.Ident | None, project: str, host: str, jobs: str, lines: list[str], *,
             root: str | None = None, before: str | None = None, snap: dict | None = None, ssh_fn=None) -> dict:
    """向已登记队列原子追加（或 --before 插前）任务行：语法/重名/成环全校验 + flock 原子替换 + 审计日志。"""
    try:
        LS.need("修改队列清单")
    except CF.ConfigError as e:
        raise QueueError(409, str(e)) from e
    if not isinstance(lines, list) or not lines:
        raise QueueError(400, "至少提供一条任务行")
    if len(lines) > MAX_BATCH_LINES:
        raise QueueError(400, f"单次最多追加 {MAX_BATCH_LINES} 条任务行")
    before_name = validate_job_name(before) if before else None

    target = _resolve_reg(who, project, host, jobs, root=root, snap=snap)
    parsed_items: list[dict] = []
    seen_names: set[str] = set()
    for ln in lines:
        it = validate_line(ln, is_pool=target["is_pool"])
        if it["name"] in seen_names:
            raise QueueError(409, f"本次提交内包含重名任务：{it['name']}")
        seen_names.add(it["name"])
        parsed_items.append(it)
    if before_name and before_name in seen_names:
        raise QueueError(400, f"插前目标 {before_name} 不能与本次新增任务同名")

    # 写前快速校验新行自身无自环/互环
    pre_cyc = check_local_cycle("\n".join(it["line"] for it in parsed_items), project)
    if pre_cyc:
        raise QueueError(400, f"新增任务之间存在依赖成环：{pre_cyc}")

    res = _run_remote(target["host"], target["home"], _REMOTE_ADD, {
        "root": target["root"], "jobs": target["jobs"], "project": project,
        "items": [{"name": it["name"], "line": it["line"]} for it in parsed_items],
        "before": before_name,
    }, ssh_fn=ssh_fn, op="queue_add", who=who)

    added = res.get("added") or [it["name"] for it in parsed_items]
    actor = who.name if who else "system"
    pos = f"（插在 {before_name} 前）" if before_name else ""
    msg = f"{actor} 向 {target['host']} 的 {target['jobs']} 追加 {len(added)} 条任务{pos}：{'、'.join(added[:5])}" + (f" 等 {len(added)} 条" if len(added) > 5 else "")
    log_events([{
        "kind": "queue_edit", "host": target["host"], "project": project,
        "action": "add", "actor": actor, "queue": f"{target['root']}/{target['jobs']}",
        "jobs": added, "msg": msg,
    }])
    return {
        "ok": True, "host": target["host"], "root": target["root"], "jobs": target["jobs"],
        "project": project, "added": added, "before": before_name, "total": res.get("total"),
        "out": f"[labmon] {msg}\n",
    }


def rm_jobs(who: U.Ident | None, project: str, host: str, jobs: str, job_names: list[str], *,
            root: str | None = None, snap: dict | None = None, ssh_fn=None) -> dict:
    """从已登记队列原子移除尚未运行的任务行（运行中硬拒 409）+ 审计日志。"""
    try:
        LS.need("修改队列清单")
    except CF.ConfigError as e:
        raise QueueError(409, str(e)) from e
    if not isinstance(job_names, list) or not job_names:
        raise QueueError(400, "至少指定一个要移除的任务名")
    if len(job_names) > MAX_BATCH_LINES:
        raise QueueError(400, f"单次最多移除 {MAX_BATCH_LINES} 条任务")
    clean_names = list(dict.fromkeys(validate_job_name(n) for n in job_names))

    snap = snapshot() if snap is None else snap
    target = _resolve_reg(who, project, host, jobs, root=root, snap=snap)
    snap_run = _snap_running_names(
        snap, target["root"], target["jobs"],
        host=target["host"], home=target["home"], standalone=target.get("standalone", False),
    )
    busy = [n for n in clean_names if n in snap_run]
    if busy:
        raise QueueError(409, f"任务正在运行中，禁止删除：{'、'.join(busy)}")

    res = _run_remote(target["host"], target["home"], _REMOTE_RM, {
        "root": target["root"], "jobs": target["jobs"], "names": clean_names,
    }, ssh_fn=ssh_fn, op="queue_rm", who=who)

    removed = res.get("removed") or clean_names
    actor = who.name if who else "system"
    msg = f"{actor} 从 {target['host']} 的 {target['jobs']} 移除 {len(removed)} 条任务：{'、'.join(removed[:5])}" + (f" 等 {len(removed)} 条" if len(removed) > 5 else "")
    log_events([{
        "kind": "queue_edit", "host": target["host"], "project": project,
        "action": "rm", "actor": actor, "queue": f"{target['root']}/{target['jobs']}",
        "jobs": removed, "msg": msg,
    }])
    return {
        "ok": True, "host": target["host"], "root": target["root"], "jobs": target["jobs"],
        "project": project, "removed": removed, "remaining": res.get("remaining"),
        "out": f"[labmon] {msg}\n",
    }


def retry_jobs(who: U.Ident | None, project: str, host: str, jobs: str,
               job_names: list[str] | None = None, *, all_failed: bool = False, force: bool = False,
               root: str | None = None, snap: dict | None = None, ssh_fn=None) -> dict:
    """受控重跑已登记队列中的失败任务（#409）：
    - 在远端清单 flock 内校验任务在清单中、未运行、未 .done 且存在 .failed 或待核验 .verify（all_failed=True 时只扫全表 .failed）；
    - force=True（只配具体任务名，#581）：算力池共享清单里所在主机失联满 POOL_DOWN_S 或已归还（不在 pool.live_hosts）的认领行，
      在锁内删掉它在 current 里那一行收回重排，旧 owner 回来时核不到自己的行、结果作废（attempt 隔离），另记 retry_force 审计；
    - 复用 _check_cycle 复核恢复待跑后的依赖无环；
    - 删除 .failed / .verify（及旧 .rc），随后 os.utime 触碰清单文件唤醒休眠队列并记审计日志。"""
    try:
        LS.need("修改队列清单")
    except CF.ConfigError as e:
        raise QueueError(409, str(e)) from e
    has_names = bool(job_names)
    if all_failed and has_names:
        raise QueueError(400, "不能同时指定任务名与 --all-failed")
    if force and all_failed:
        raise QueueError(400, "--force 只能和具体任务名一起用")
    clean_names: list[str] = []
    if not all_failed:
        if not isinstance(job_names, list) or not job_names:
            raise QueueError(400, "至少指定一个要重跑的任务名，或使用 --all-failed")
        if len(job_names) > MAX_BATCH_LINES:
            raise QueueError(400, f"单次最多重跑 {MAX_BATCH_LINES} 条任务")
        clean_names = list(dict.fromkeys(validate_job_name(n) for n in job_names))

    snap = snapshot() if snap is None else snap
    target = _resolve_reg(who, project, host, jobs, root=root, snap=snap)
    if force and not target.get("shared"):
        raise QueueError(409, f"--force 只用于算力池共享清单里所在主机失联的行；{target['jobs']} 不是共享清单")
    if clean_names and not force:              # --force 收回的行在失联主机的旧状态里还显示在跑：只按远端锁内的 current 与 live_hosts 判
        snap_run = _snap_running_names(
            snap, target["root"], target["jobs"],
            host=target["host"], home=target["home"], standalone=target.get("standalone", False),
        )
        busy = [n for n in clean_names if n in snap_run]
        if busy:
            raise QueueError(409, f"任务正在运行中，禁止重跑：{'、'.join(busy)}")

    res = _run_remote(target["host"], target["home"], _REMOTE_RETRY, {
        "root": target["root"], "jobs": target["jobs"], "project": project,
        "names": clean_names, "all_failed": bool(all_failed),
        **({"shared": True} if target.get("shared") else {}),
        **({"force": True, "alive": sorted(PO.live_hosts())} if force else {}),
    }, ssh_fn=ssh_fn, op="queue_retry", who=who)

    retried = list(res.get("retried") or [])
    forced = [f for f in res.get("forced") or [] if isinstance(f, dict)]
    actor = who.name if who else "system"
    if not retried:
        msg = f"{target['host']} 的 {target['jobs']} 当前没有可重跑的失败任务"
        return {
            "ok": True, "host": target["host"], "root": target["root"], "jobs": target["jobs"],
            "project": project, "retried": [], "all_failed": bool(all_failed),
            "out": f"[labmon] {msg}\n",
        }
    msg = (f"{actor} 重跑 {target['host']} 的 {target['jobs']} 中 {len(retried)} 条失败任务：{'、'.join(retried[:5])}"
           + (f" 等 {len(retried)} 条" if len(retried) > 5 else ""))
    if forced:                                 # 收回的认领行另写清楚从哪台、第几次认领收回，那台留没留下退出码
        msg += "；其中收回失联主机上的认领行：" + "、".join(
            f"{f.get('name')}（{f.get('host') or '?'}，{f.get('attempt') or '旧行'}" + (f"，留下退出码 {f['rc']}" if f.get("rc") else "") + "）"
            for f in forced)
    log_events([{
        "kind": "queue_edit", "host": target["host"], "project": project,
        "action": "retry_force" if forced else "retry", "actor": actor, "queue": f"{target['root']}/{target['jobs']}",
        "jobs": retried, "msg": msg, **({"forced": forced} if forced else {}),
    }])
    return {
        "ok": True, "host": target["host"], "root": target["root"], "jobs": target["jobs"],
        "project": project, "retried": retried, "all_failed": bool(all_failed), "forced": forced,
        "out": f"[labmon] {msg}\n",
    }


def move_jobs(who: U.Ident | None, project: str, from_host: str, from_jobs: str, to_host: str, to_jobs: str,
              job_names: list[str], *, from_root: str | None = None, to_root: str | None = None,
              before: str | None = None, snap: dict | None = None, ssh_fn=None) -> dict:
    """同项目跨清单安全挪行（如把被挡住的行挪进共享清单）与同清单内原子重排（#400）：
    - 当源/目标指向同一清单（或同共享盘文件）时，走单次远端 flock 原子重排（_REMOTE_REORDER）：
      核对未运行/未结束、--before 锚点与未完成依赖护栏、过 _check_cycle（含 par_window_blocks）后原子落盘并记审计；
    - 跨清单时：
      1. 校验源/目标同项目归属、权限与路径围栏；
      2. 在源清单锁内预检并抽取原行，核对均未跑/未结束；若指定 before 且被迁行带未完 after=/afterany= 依赖则硬拒 400（复用 #291 口径）；
      3. 只读预检目标清单（在不在、同名行按名称 + 整行核对、插前锚点），算力池共享清单的源接着在锁内剪掉；
      4. 原子写入目标清单（校验重名与成环；共享清单源写不进去就按原位置写回）；
      5. 再从源清单删掉原样的这几行；
      每一步写都按内容幂等（写入 same_ok、删除 expect），回包丢了原样再发一次、再按内容核，确定不了就报错带原行并记一条 move_unresolved，绝不静默丢任务或两边都跑；
      6. 记录看板审计日志。"""
    try:
        LS.need("修改队列清单")
    except CF.ConfigError as e:
        raise QueueError(409, str(e)) from e
    if not isinstance(job_names, list) or not job_names:
        raise QueueError(400, "至少指定一个要挪动的任务名")
    if len(job_names) > MAX_BATCH_LINES:
        raise QueueError(400, f"单次最多挪动 {MAX_BATCH_LINES} 条任务")
    clean_names = list(dict.fromkeys(validate_job_name(n) for n in job_names))
    before_name = validate_job_name(before) if before else None

    snap = snapshot() if snap is None else snap
    src = _resolve_reg(who, project, from_host, from_jobs, root=from_root, snap=snap)
    dst = _resolve_reg(who, project, to_host, to_jobs, root=to_root, snap=snap)
    same_file = (
        (src["host"] == dst["host"] and WP.same_list(src, dst["root"], dst["jobs"]))
        or (
            not src.get("standalone") and not dst.get("standalone")
            and bool(src["home"] and dst["home"])
            and src["home"].rstrip("/") == dst["home"].rstrip("/")
            and WP.same_list(src, dst["root"], dst["jobs"])
        )
    )
    if same_file:
        if before_name and before_name in clean_names:
            raise QueueError(400, f"插前目标 {before_name} 不能与被重排任务同名")
        snap_run = _snap_running_names(
            snap, src["root"], src["jobs"],
            host=src["host"], home=src["home"], standalone=src.get("standalone", False),
        )
        busy = [n for n in clean_names if n in snap_run]
        if busy:
            raise QueueError(409, f"任务正在运行中，禁止重排：{'、'.join(busy)}")
        if before_name and before_name in snap_run:
            raise QueueError(409, f"任务 {before_name} 已在运行，不能插在它前面")

        dep_ctx = _dep_status_context(src, snap) if before_name else {}
        res = _run_remote(src["host"], src["home"], _REMOTE_REORDER, {
            "root": src["root"], "jobs": src["jobs"], "project": project,
            "names": clean_names, "before": before_name,
            **dep_ctx,
        }, ssh_fn=ssh_fn, op="queue_reorder", who=who)
        changed = bool(res.get("changed"))
        actor = who.name if who else "system"
        pos = f"插到 {before_name} 前" if before_name else "移至清单末尾"
        summary = "、".join(clean_names[:5]) + (f" 等 {len(clean_names)} 条" if len(clean_names) > 5 else "")
        if changed:
            msg = f"{actor} 重排 {src['host']}:{src['jobs']} 的 {len(clean_names)} 条任务（{pos}）：{summary}"
            log_events([{
                "kind": "queue_edit", "host": src["host"], "project": project,
                "action": "reorder", "actor": actor,
                "queue": f"{src['root']}/{src['jobs']}",
                "jobs": clean_names, "before": before_name, "msg": msg,
            }])
        else:
            msg = f"{src['host']}:{src['jobs']} 任务顺序无变化（{pos}）：{summary}"
        return {
            "ok": True, "project": project,
            "from": {"host": src["host"], "root": src["root"], "jobs": src["jobs"]},
            "to": {"host": dst["host"], "root": dst["root"], "jobs": dst["jobs"]},
            "moved": clean_names, "before": before_name,
            "reordered": True, "changed": changed,
            "out": f"[labmon] {msg}\n",
        }

    snap_run = _snap_running_names(
        snap, src["root"], src["jobs"],
        host=src["host"], home=src["home"], standalone=src.get("standalone", False),
    )
    busy = [n for n in clean_names if n in snap_run]
    if busy:
        raise QueueError(409, f"源任务正在运行中，禁止挪行：{'、'.join(busy)}")

    peer_queues = _peer_queues(src, snap) if before_name else None

    # 步骤 1：在源清单锁内预检并抽取原行（只读）。算力池共享清单（#581）的源在校验都过了之后，再进同一把锁剪掉（步骤 1b）：
    # 池内各台随时在这把锁里认领，先写目标再删源的话，中间被认领的行会两边都跑
    cut = bool(src.get("shared"))
    ext_spec = {"root": src["root"], "jobs": src["jobs"], "names": clean_names, "project": project,
                **({"peer_queues": peer_queues} if peer_queues is not None else {})}
    ext = _run_remote(src["host"], src["home"], _REMOTE_EXTRACT, ext_spec, ssh_fn=ssh_fn, op="queue_extract", who=who)
    raw_lines = ext.get("lines") or []
    d_done = {(x[0], x[1]) for x in (ext.get("disk_done") or ())}
    d_failed = {(x[0], x[1]) for x in (ext.get("disk_failed") or ())}
    d_pending = {(x[0], x[1]) for x in (ext.get("disk_pending") or ())}

    actor = who.name if who else "system"
    where_src, where_dst = f"{src['host']}:{src['jobs']}", f"{dst['host']}:{dst['jobs']}"
    want = {n: (ln or "").strip() for n, ln in zip(clean_names, raw_lines)}   # 挪的每一行按内容认：名称 + 整行

    def _rows(reg: dict) -> dict | None:
        """只读读一份清单：{任务: (整行, 状态)}；连不上、读不了 None。"""
        try:
            res = _run_remote(reg["host"], reg["home"], _REMOTE_LS, {"items": [{"root": reg["root"], "jobs": reg["jobs"]}]},
                              ssh_fn=ssh_fn, op="queue_ls", who=who)
        except QueueError:
            return None
        it = (res.get("items") or [{}])[0]
        if it.get("error"):
            return None
        rows: dict = {}
        for r in it.get("rows") or []:
            rows.setdefault(r.get("name"), ((r.get("line") or "").strip(), r.get("status")))
        return rows

    def _seen(reg: dict, kind: str) -> str:
        """按内容只读核一份清单里这几行：写入（add）整行一字不差地都在算做成了、一行都没有（同名但内容不同的不是这次写的）算没做；
        删除（rm、剪）这几个名字都不在了算做成了、整行原样都还在算没做；其余（只有一部分、读不了）不知道。"""
        rows = _rows(reg)
        if rows is None:
            return "unknown"
        ident = sum(1 for n, ln in want.items() if n in rows and rows[n][0] == ln)
        named = sum(1 for n in want if n in rows)
        if kind == "add":
            return "done" if ident == len(want) else "refused" if not ident else "unknown"
        return "done" if not named else "refused" if ident == len(want) else "unknown"

    def _apply(reg: dict, script: str, spec: dict, op: str, kind: str) -> tuple[str, QueueError | None, dict]:
        """挪行的一步写（剪源、写目标、写回源、删源）：done 做成了、refused 没做（远端明确拒了，或核过没做）、unknown 不知道。
        写入带 same_ok、删除带 expect，都按内容幂等；回包丢了（502）原样再发一次，再发还不成就按内容只读核一遍
        （旧版 Agent 不认这两个参数时，再发会报同名已在或找不到，靠这一遍不误判）；核不清就是不知道。"""
        def call() -> dict:
            return _run_remote(reg["host"], reg["home"], script, spec, ssh_fn=ssh_fn, op=op, who=who)
        try:
            return "done", None, call()
        except QueueError as e:
            if e.code != 502 and not e.maybe:     # maybe：先前一台连接断了才换到这台拒的，那次可能已做成，同回包丢了一样再发、按内容核
                return "refused", e, {}
        try:
            return "done", None, call()
        except QueueError as e:
            return _seen(reg, kind), e, {}

    def _unresolved(msg: str, code: int = 502) -> QueueError:
        """挪到一半、这几行在哪确定不了（或两边都有）：报错带原行，同时记一条队列改动记录（原行、源与目标清单），
        不看返回值的调用方也能从「记录」里找回。"""
        log_events([{
            "kind": "queue_edit", "hosts": sorted({src["host"], dst["host"]}), "project": project,
            "action": "move_unresolved", "actor": actor,
            "from_queue": f"{src['root']}/{src['jobs']}", "to_queue": f"{dst['root']}/{dst['jobs']}",
            "jobs": clean_names, "msg": f"挪行没收尾，要人核对（{where_src} → {where_dst}）：{msg}", "detail": "\n".join(raw_lines),
        }])
        return QueueError(code, msg)

    def _restore(why: str, maybe: bool = False) -> QueueError:
        """共享清单源已剪掉（maybe：剪的那一步结果确定不了）、后面一步失败：按预读的原行写回源清单，各回原位置（anchors）。
        写回按内容幂等：整行原样已在的不重写（没剪）；写不回也核不清就把原行写进报错并记录，绝不静默丢任务。"""
        anchors = ext.get("anchors") or {}
        st, e, res = _apply(src, _REMOTE_ADD, {
            "root": src["root"], "jobs": src["jobs"], "project": project, "restore": True, "same_ok": True,
            "items": [{"name": n, "line": ln, "before": anchors.get(n)} for n, ln in zip(clean_names, raw_lines)],
        }, "queue_add", "add")
        code = 502 if maybe else 409
        if st == "done":
            if res.get("added"):
                return QueueError(code, f"{why}；已把剪下的行写回源清单 {where_src}（各回原位置）")
            return QueueError(code, f"{why}；按整行核对过，这几行都在源清单 {where_src} 原处，没有挪")
        return _unresolved(f"{why}；剪下的行写回源清单 {where_src} 时也出错（{e.msg if e else '结果确定不了'}）：请核对源清单，"
                           "没有这几行就按原位置补回：" + " | ".join(raw_lines))

    parsed_items: list[dict] = []
    for ln in raw_lines:
        parsed_items.append(validate_line(ln, is_pool=dst["is_pool"]))

    # 复用 #291 口径：若指定了 before 且被迁行自身带未完成 after=/afterany= 依赖，禁止插前
    if before_name:
        if before_name in clean_names:
            raise QueueError(400, f"插前目标 {before_name} 不能与被迁任务同名")
        item_deps = [(it["name"], WD.dep_keys(dict(it["job"], project=project))) for it in parsed_items]
        dep_projs = {p for _, keys in item_deps for p, _, _ in keys}
        if dep_projs:
            dep_ctx = _dep_status_context(src, snap, projects=dep_projs)
            dep_idx = WP.merge_dep_state(
                dep_ctx.get("board_done"), dep_ctx.get("board_failed"), dep_ctx.get("board_pending"),
                d_done, d_failed, d_pending,
            )
            dep_blocked = []
            for it_name, keys in item_deps:
                for p, dn, anyok in keys:
                    st = dep_idx.get((p, dn))
                    satisfied = (st == "done") or (anyok and st == "failed")
                    if not satisfied:
                        dep_blocked.append(it_name)
                        break
            if dep_blocked:
                raise QueueError(
                    400,
                    f"被迁任务 {'、'.join(dep_blocked)} 带有未完成的 after=/afterany= 依赖，禁止使用 --before 插到 {before_name} 前面（防止逆序阻塞或成环）",
                )

    # 步骤 1a：只读预检目标清单，动源之前把目标会拒的先拒掉：清单在不在、同名行（整行一字不差且还没跑的算上次已挪过，
    # 写入时不重写；内容不同、在跑、已结束的拒绝）、插前锚点。成环等只有写入时才知道的，写入拒了共享清单源照样写回
    rows = _rows(dst)
    if rows is None:
        raise QueueError(502, f"读不了目标清单 {where_dst}，没有挪：请确认清单存在、主机连得上后重试")
    clash = [n for n in clean_names if n in rows and rows[n] != (want[n], "pending")]
    if clash:
        raise QueueError(409, f"目标清单 {where_dst} 里已有同名任务（内容不同，或在跑、已结束），没有挪：{'、'.join(clash)}")
    if before_name and before_name not in rows:
        raise QueueError(404, f"找不到插前目标任务：{before_name}")
    if before_name and rows[before_name][1] != "pending":
        raise QueueError(409, f"任务 {before_name} 已在运行或已结束，不能插在它前面")

    # 步骤 1b：共享清单的源在清单锁内再核一遍（没被认领、没标完、没待核验，行文本还是预读的原样）后剪掉。
    # 远端明确拒了的没剪；回包丢了先原样再发、按内容核，还确定不了就按预读的原行写回（整行原样已在的不重写）
    if cut:
        st, e, _ = _apply(src, _REMOTE_EXTRACT, dict(ext_spec, cut=True, expect=raw_lines), "queue_extract", "rm")
        if st == "refused" and e.code == 502:
            raise QueueError(502, f"从源清单剪下这几行时出错（{e.msg}）；按整行核对过，源清单没动，没有挪") from e
        if st == "refused":
            raise e
        if st == "unknown":
            raise _restore(f"从源清单剪下这几行时出错（{e.msg}）", maybe=True) from e

    # 步骤 2：写入目标清单（整份原子替换；按内容幂等，回包丢了原样再发、按内容核）。明确没写进去：共享清单源写回，别的源本来没动；
    # 确定不了：不写回也不删源，报错带原行并记录，免得同一行两边都能放行
    st, e, _ = _apply(dst, _REMOTE_ADD, {
        "root": dst["root"], "jobs": dst["jobs"], "project": project, "same_ok": True,
        "items": [{"name": it["name"], "line": it["line"]} for it in parsed_items],
        "before": before_name,
    }, "queue_add", "add")
    if st == "refused":
        if cut:
            raise _restore(f"写入目标清单 {where_dst} 失败（{e.msg}）") from e
        raise e
    if st == "unknown":
        raise _unresolved(f"写入目标清单 {where_dst} 时回包丢了（{e.msg}），再发一次、按整行核对也确定不了写进去没有：" + (
            f"源清单 {where_src} 里这几行已剪下。请先核对目标清单：有这几行就不用管；没有就把它们补回源清单：" + " | ".join(raw_lines)
            if cut else "源清单没动。请先核对目标清单：有这几行就从源清单删掉它们（labmon queue rm），免得两边都跑；没有就重试")) from e

    # 步骤 3：从源清单删掉原样的这几行（共享清单源在步骤 1b 已剪掉）：只删整行一字不差的，已经不在的算删过；
    # 删不掉或确定不了就报错带原行并记录（任务已在目标清单，绝不静默两边都跑）
    if not cut:
        st, e, _ = _apply(src, _REMOTE_RM, {"root": src["root"], "jobs": src["jobs"], "names": clean_names, "expect": want},
                          "queue_rm", "rm")
        if st != "done":
            raise _unresolved(
                f"任务已写入目标清单 {where_dst}，但从源清单 {where_src} 移除{'失败' if st == 'refused' else '的结果确定不了'}（{e.msg}）；"
                f"请检查两份清单并清理重复行（任务：{'、'.join(clean_names)}）",
                e.code if st == "refused" and e.code < 500 else 502) from e

    # 步骤 4：审计日志
    pos = f"（插在 {before_name} 前）" if before_name else ""
    msg = (f"{actor} 将 {len(clean_names)} 条任务从 {src['host']}:{src['jobs']} 挪到 {dst['host']}:{dst['jobs']}{pos}："
           f"{'、'.join(clean_names[:5])}" + (f" 等 {len(clean_names)} 条" if len(clean_names) > 5 else ""))
    log_events([{
        "kind": "queue_edit", "hosts": sorted({src["host"], dst["host"]}), "project": project,
        "action": "move", "actor": actor,
        "from_queue": f"{src['root']}/{src['jobs']}", "to_queue": f"{dst['root']}/{dst['jobs']}",
        "jobs": clean_names, "msg": msg,
    }])
    return {
        "ok": True, "project": project,
        "from": {"host": src["host"], "root": src["root"], "jobs": src["jobs"]},
        "to": {"host": dst["host"], "root": dst["root"], "jobs": dst["jobs"]},
        "moved": clean_names, "before": before_name,
        "out": f"[labmon] {msg}\n",
    }


def parse_queue_target(spec: str) -> tuple[str, str]:
    """解析 <host|pool|pool:<id>>:<jobs> 目标写法（queue move 的 --from/--to 与 queue new 的 --env-from 共用）。"""
    s = (spec or "").strip()
    if s.startswith("pool:"):
        parts = s.split(":", 2)
        if len(parts) == 3 and parts[1] and parts[2]:
            return f"pool:{parts[1]}", parts[2]
        if len(parts) == 2 and parts[1]:
            p1 = parts[1].strip()
            try:
                pm = CF.pools()
            except CF.ConfigError:
                pm = {}
            if p1 in pm or (".txt" not in p1 and "/" not in p1):
                raise ValueError(f"目标缺少清单文件名：{spec}（命名池应写为 pool:<id>:<清单文件名>，如 {spec}:jobs.txt）")
            return "pool", p1
        raise ValueError(f"目标格式不对：{spec}（应为 <主机|pool|pool:<id>>:<清单文件名>）")
    host, sep, jobs = s.partition(":")
    if not sep or not host.strip() or not jobs.strip():
        raise ValueError(f"目标格式不对：{spec}（应为 <主机|pool|pool:<id>>:<清单文件名>）")
    return host.strip(), jobs.strip()


def set_par(who: U.Ident | None, project: str, host: str, jobs: str, par, *,
            root: str | None = None, snap: dict | None = None, ssh_fn=None) -> dict:
    """原子更新已登记清单头部 `# labmon: par=N`（走同一套死锁/并行窗口校验 + flock 原子替换 + 审计）。"""
    try:
        LS.need("修改队列清单")
    except CF.ConfigError as e:
        raise QueueError(409, str(e)) from e
    par_val = validate_par(par)
    target = _resolve_reg(who, project, host, jobs, root=root, snap=snap)

    res = _run_remote(target["host"], target["home"], _REMOTE_PAR, {
        "root": target["root"], "jobs": target["jobs"], "project": project, "par": par_val,
    }, ssh_fn=ssh_fn, op="queue_par", who=who)

    old_par = int(res.get("old_par") or 1)
    actor = who.name if who else "system"
    msg = f"{actor} 将 {target['host']} 的 {target['jobs']} 并行数调整为 par={par_val}（原 par={old_par}）"
    log_events([{
        "kind": "queue_edit", "host": target["host"], "project": project,
        "action": "par", "actor": actor, "queue": f"{target['root']}/{target['jobs']}",
        "old_par": old_par, "par": par_val, "msg": msg,
    }])
    return {
        "ok": True, "host": target["host"], "root": target["root"], "jobs": target["jobs"],
        "project": project, "old_par": old_par, "par": par_val,
        "out": f"[labmon] {msg}\n",
    }


def _resolve_env_source(who: U.Ident | None, project: str, env_from: str, *,
                        root: str | None = None, snap: dict | None = None) -> dict:
    """定位 --env-from 指定的同项目已有清单（支持 `<jobs>` 或 `<host|pool|pool:<id>>:<jobs>`）。"""
    raw = (env_from or "").strip()
    if not raw:
        raise QueueError(400, "--env-from 不能为空")
    if "\x00" in raw or "\r" in raw or "\n" in raw:
        raise QueueError(400, "--env-from 包含非法控制字符")
    snap = snapshot() if snap is None else snap
    if ":" in raw:
        try:
            sh, sj = parse_queue_target(raw)
        except ValueError as e:
            raise QueueError(400, str(e)) from e
        if who is not None and who.role != "admin":
            if CF.is_entry(sh) and sh != WP.DOMAIN:      # 域按项目判（上面 need_project 之外不再按主机核）
                try:
                    pcfg = CF.resolve_pool(sh, who=who)
                except CF.ConfigError as e:
                    raise QueueError(400, str(e)) from e
                if pcfg is None or not PO.member(who, pcfg["id"]):
                    raise QueueError(403, f"你没有使用源算力池 {sh} 的权限")
            elif not U.may_host(who, sh):
                raise QueueError(403, f"你没有使用源主机 {sh} 的权限")
        return _resolve_reg(who, project, sh, sj, root=root, snap=snap)

    if WP.is_abs_path(raw) or ".." in WP.path_parts(raw):
        raise QueueError(400, f"--env-from 清单路径无效：{raw}")
    norm_j = WP.norm_path(raw)
    norm_r = WP.norm_path(root.strip()) if root else None
    matches: list[dict] = []
    foreign: list[str] = []
    for x in (snap or {}).get("regs") or []:
        xh = str(x.get("host") or "")
        xhome = x.get("home") or None
        for q in x.get("queues") or []:
            qr, qj, qp = q.get("root"), q.get("jobs"), q.get("project")
            if not (qr and qj):
                continue
            if WP.norm_path(str(qj)) != norm_j:
                continue
            if qp == project:
                if who is not None and who.role != "admin" and not U.may_host(who, xh):
                    qpool = _reg_pool_id(xh, q)
                    if not (qpool and PO.member(who, qpool)):
                        continue
                matches.append({
                    "host": xh, "root": WP.norm_path(str(qr)), "jobs": WP.norm_path(str(qj)),
                    "project": project, "pool": _reg_pool_id(xh, q), "home": xhome,
                    "standalone": bool(x.get("standalone")),
                })
            elif qp:
                foreign.append(str(qp))
    if not matches:
        if foreign:
            if who is not None and who.role != "admin":
                raise QueueError(403, f"源清单 {raw} 不属于你的项目 {project}")
            raise QueueError(409, f"源清单 {raw} 登记在项目 {'、'.join(sorted(set(foreign)))} 名下，不能跨项目复用 .env")
        code = 403 if (who is not None and who.role != "admin") else 404
        raise QueueError(code, f"未找到项目 {project} 的源清单 {raw}（用于 --env-from）")

    uniq: dict[tuple[str, str], dict] = {}
    for m in matches:
        k = (WP.path_key(m["root"]), WP.path_key(m["jobs"]))
        if k not in uniq or (WP.is_shared_host(uniq[k]["host"]) and not WP.is_shared_host(m["host"])):
            uniq[k] = m
    if len(uniq) > 1 and norm_r:
        nr_k = WP.path_key(norm_r)
        filtered = {k: v for k, v in uniq.items() if k[0] == nr_k}
        if filtered:
            uniq = filtered
    if len(uniq) > 1:
        dirs = "、".join(sorted({m["root"] for m in uniq.values()}))
        raise QueueError(400, f"匹配到多条源清单 {raw}（目录：{dirs}），请用 --root 或 <主机>:<清单> 明确指定")
    chosen = next(iter(uniq.values()))
    eff_pool = pool_for_target(f"pool:{chosen['pool']}", who=who) if chosen["pool"] else pool_for_target(chosen["host"], who=who)
    check_user_root_fence(who, chosen["root"], eff_pool, hid=chosen["host"], project=project)
    return chosen


def new_queue(who: U.Ident | None, project: str, host: str, jobs: str, *,
              root: str | None = None, par: int = 1, env_from: str | None = None,
              stop: str | None = None, snap: dict | None = None,
              ssh_fn=None, worker_fn=None) -> dict:
    """受控新建清单与配套 .env 并自动完成 worker add 登记（防覆盖、路径围栏、跨项目互斥与失败回滚）。"""
    from . import api as API
    try:
        LS.need("修改队列清单")
    except CF.ConfigError as e:
        raise QueueError(409, str(e)) from e
    if not project or not PJ.ID_RE.fullmatch(project):
        raise QueueError(400, "缺少或非法的项目 id")
    if bad := API.unknown_project(project, require=True):
        raise QueueError(404 if "没有项目" in bad else 409, bad)
    if not host or not isinstance(host, str) or not host.strip():
        raise QueueError(400, "缺少目标主机或算力池标识")
    hid = host.strip()
    par_val = validate_par(par)
    if stop is not None and stop not in ("boundary", "term"):
        raise QueueError(400, f"非法的停止策略 stop：{stop}（仅支持 boundary 或 term）")
    nj_raw = validate_new_queue_name(jobs)

    snap = snapshot() if snap is None else snap
    want_pool = CF.is_entry(hid)
    data_root: str | None = None
    host_data_root: str | None = None
    allow_outside = False
    non_owner_personal = False
    eff_pool: dict | None = None
    if hid == WP.DOMAIN:                     # 域（#671 B4）：登记在项目的域盘（pool.domain_home new：已有登记的那块盘，没有时按可用算力）下的 hosts/domain/shared
        _, target_home = _entry_target(who, project, hid, new=True, snap=snap)
        target_hid, standalone = WP.DOMAIN, False
    elif want_pool:
        try:
            pcfg = CF.resolve_pool(hid, who=who)
        except CF.ConfigError as e:
            raise QueueError(400, str(e)) from e
        if pcfg is None:
            if who is not None and who.role != "admin":
                raise QueueError(403, f"你没有使用算力池 {hid} 的权限或尚未配置可用算力池")
            raise QueueError(404, f"未配置算力池 {hid}")
        if not pcfg.get("active_hosts"):
            raise QueueError(409, f"算力池「{pcfg['label']}」（{pcfg['host_id']}）目前没有在用主机")
        target_hid = pcfg["host_id"]
        target_home = pcfg.get("worker_home")
        standalone = False
        eff_pool = pcfg
    else:
        if ep := PO.exclusive_pool(hid):
            raise QueueError(
                400,
                f"主机 {hid} 属于独占共有算力池「{ep['label']}」（{ep['host_id']}），禁止直接新建登记到单台；"
                f"请改用：labmon queue new {ep['host_id']} {nj_raw} --project {project}",
            )
        hc = next((h for h in CF.active_hosts() if str(h["id"]) == hid), None)
        if hc is None:
            raise QueueError(404, f"主机清单中没有在用主机 {hid}")
        if CF.is_other_private_host(hc, who):
            holder = hc.get("member_holder") or CF.host_owner(hc) or "他人"
            raise QueueError(403, f"主机 {hid} 是 {holder} 的个人私有主机，不能给他人项目使用")
        try:
            U.need_host_project(who, hid, project, host_cfg=hc)
        except U.Denied as e:
            raise QueueError(e.code, e.msg) from e
        if CF.is_personal_host(hc):
            from . import overview as O
            allowed = O._host_allowed_projects(hc)
            if allowed is not None and project not in allowed:
                raise QueueError(403, f"主机 {hid} 仅限机主及已授权成员名下的项目使用，不能登记项目 {project}")
        target_hid = str(hc["id"])
        target_home = hc.get("worker_home")
        standalone = CF.is_standalone(hc)
        eff_pool = pool_for_target(target_hid, who=who)
        non_owner_personal = U.is_non_owner_personal(who, hc)
        if standalone and hc.get("data_root"):
            host_data_root = str(hc["data_root"])
            # 个人共享独立机上非机主（含被共享管理员）不受机主 allow_outside_root 豁免
            allow_outside = bool(hc.get("allow_outside_root")) and not non_owner_personal
            if not allow_outside:
                data_root = host_data_root

    if err := PJ.check_compute_target(project, target_hid, who=who, snap=snap):
        raise QueueError(403, err)

    src_reg = _resolve_env_source(who, project, env_from, root=root, snap=snap) if env_from else None

    eff_root = root.strip() if isinstance(root, str) and root.strip() else None
    if not eff_root and src_reg:
        eff_root = src_reg["root"]
    if not eff_root:
        cand_roots: set[str] = set()
        wh_norm = target_home.rstrip("/") if isinstance(target_home, str) and target_home else None
        for x in (snap or {}).get("regs") or []:
            xh = str(x.get("host") or "")
            x_sa = bool(x.get("standalone"))
            if standalone:
                if xh != target_hid:
                    continue
            elif wh_norm:
                if x_sa:
                    continue
                xhome = x.get("home")
                if isinstance(xhome, str) and xhome and xhome.rstrip("/") != wh_norm:
                    continue
            for q in x.get("queues") or []:
                if q.get("project") == project and q.get("root"):
                    cand_roots.add(WP.norm_path(str(q["root"])))
        if len(cand_roots) == 1:
            eff_root = next(iter(cand_roots))
        else:
            if cand_roots:
                hint = f"（当前有多个目录：{'、'.join(sorted(cand_roots))}）"
            else:
                u_pref, _, _ = user_root_prefix_for(who, pool_cfg=eff_pool, host_cfg=None if want_pool else hc, hid=target_hid, project=project)
                if u_pref:
                    base = u_pref.rstrip("/")
                    pbase = base if base.endswith("/projects") else f"{base}/projects"
                    sample_root = f"{pbase}/{project}"
                else:
                    dr = None
                    if not want_pool and hc and hc.get("data_root"):
                        dr = str(hc["data_root"])
                    elif eff_pool:
                        act_map = {str(h["id"]): h for h in CF.active_hosts()}
                        for ph in eff_pool.get("active_hosts") or []:
                            if ph in act_map and act_map[ph].get("data_root"):
                                dr = str(act_map[ph]["data_root"])
                                break
                    sample_root = f"{dr.rstrip('/')}/projects/{project}" if dr else None
                hint = (
                    f"（例如 --root {sample_root}；尚未建目录可先运行：labmon project init {target_hid} {project}）"
                    if sample_root else f"（尚未建目录可先运行：labmon project init {target_hid} {project}）"
                )
            raise QueueError(400, f"请用 --root 明确指定新清单所在目录{hint}")

    nr, nj = check_queue_path(eff_root, nj_raw)
    check_user_root_fence(who, nr, eff_pool, host_cfg=None if want_pool else hc, hid=target_hid, project=project)
    host_urp = (None if want_pool else (hc.get("user_root_prefix") if hc else None))
    if data_root and WP.is_abs_path(data_root):
        urp_chk = host_urp if (isinstance(host_urp, str) and not host_urp.strip().startswith("~")) else None
        if not (isinstance(host_urp, str) and host_urp.strip().startswith("~")):
            if not WP.standalone_root_inside(nr, data_root, user_root_prefix=urp_chk):
                dr_disp = WP.norm_path(data_root).rstrip("/")
                raise QueueError(
                    400,
                    f"独立主机须在 {dr_disp}/projects/<项目>/（公共独立机普通用户在 {dr_disp}/users/<账号>/projects/<项目>/）下创建清单，避免污染原代码仓库"
                    "（如确需原地运行，可在外部主机配置或执行 labmon host edit <主机> --allow-outside-root 开启 allow_outside_root）",
                )
    check_cross_project(nr, nj, project, snap, home=target_home, host=target_hid, standalone=standalone)

    base_env: str | None = None
    if src_reg:
        env_res = _run_remote(src_reg["host"], src_reg["home"], _REMOTE_READ_ENV, {
            "root": src_reg["root"], "jobs": src_reg["jobs"],
        }, ssh_fn=ssh_fn, op="queue_read_env", who=who)
        base_env = env_res.get("text") if env_res.get("exists") else None

    external_runs: dict | None = None
    if standalone and allow_outside and host_data_root:
        fb_env, fb_st, fb_lg = build_env_text(nj, base_env)
        ext_st, ext_lg, ext_slug = external_run_dirs(host_data_root, project, nr, nj)
        # 无论 data_root 是绝对路径还是 ~，一律交由执行端按 os.path.realpath 精确判定是否在 projects/ 之外（防符号链接误判）
        env_text, state_rel, logs_rel = build_env_text(nj, base_env, state_dir=ext_st, logs_dir=ext_lg)
        external_runs = {
            "data_root": host_data_root,
            "project": project,
            "slug": ext_slug,
            "fallback_env_text": fb_env,
            "fallback_state": fb_st,
            "fallback_logs": fb_lg,
        }
    else:
        env_text, state_rel, logs_rel = build_env_text(nj, base_env)
    jobs_text = f"# labmon: par={par_val}\n" if par_val > 1 else ""
    env_rel = re.sub(r"\.txt$", ".env", nj)

    user_fence, _, user_fence_child = user_root_prefix_for(who, pool_cfg=eff_pool, host_cfg=None if want_pool else hc, hid=target_hid, project=project)
    new_spec: dict = {
        "root": nr, "jobs": nj, "jobs_text": jobs_text, "env_text": env_text,
        "data_root": data_root, "user_root_prefix": host_urp,
        "user_fence": user_fence, "user_fence_child": bool(user_fence_child),
    }
    if external_runs is not None:
        new_spec["external_runs"] = external_runs
    new_res = _run_remote(target_hid, target_home, _REMOTE_NEW, new_spec, ssh_fn=ssh_fn, op="queue_new", who=who)
    if isinstance(new_res, dict):
        if new_res.get("queue_state"):
            state_rel = str(new_res["queue_state"])
        if new_res.get("queue_logs"):
            logs_rel = str(new_res["queue_logs"])

    def _rollback():
        try:
            _run_remote(target_hid, target_home, _REMOTE_ROLLBACK_NEW, {"root": nr, "jobs": nj}, ssh_fn=ssh_fn, op="queue_rollback_new", who=who)
        except Exception:
            pass

    wfn = worker_fn or API.worker
    try:
        wres = wfn("add", hid, [nr, nj], project=project, stop=stop,
                   own=bool(who and (who.role != "admin" or non_owner_personal)), who=who)
    except Exception:
        _rollback()
        raise
    if not isinstance(wres, dict) or int(wres.get("rc", 1)) != 0:
        _rollback()
        detail = (wres.get("usage") or wres.get("err") or wres.get("out") or "worker add 登记失败").strip() if isinstance(wres, dict) else "worker add 登记失败"
        raise_add_conflict(detail)
        code = 400 if (isinstance(wres, dict) and wres.get("usage")) else 409
        raise QueueError(code, f"新建清单后自动登记失败，已回滚清理新建文件：{detail}")

    record_reg(
        snap,
        host=target_hid,
        root=nr,
        jobs=nj,
        project=project,
        home=target_home,
        standalone=standalone,
        label=(CF.DOMAIN_LABEL if hid == WP.DOMAIN else eff_pool["label"] if want_pool else (hc.get("label") or target_hid)),
        is_pool=want_pool,
        pool_id=(WP.DOMAIN if hid == WP.DOMAIN else eff_pool["id"] if want_pool and eff_pool else None),
        platform_pool=(None if want_pool else (hc.get("platform_pool") if hc else None)),
        stop=stop,
    )

    actor = who.name if who else "system"
    src_desc = f"{src_reg['host']}:{src_reg['jobs']}" if src_reg else None
    extra = f"（复用 {src_desc} 的 .env，par={par_val}）" if src_desc else (f"（par={par_val}）" if par_val > 1 else "")
    msg = f"{actor} 在 {target_hid} 新建并登记清单 {nr}/{nj}{extra}（QUEUE_STATE={state_rel}，QUEUE_LOGS={logs_rel}）"
    log_events([{
        "kind": "queue_edit", "host": target_hid, "project": project,
        "action": "new", "actor": actor, "queue": f"{nr}/{nj}",
        "par": par_val, "env_from": src_desc, "msg": msg,
    }])
    return {
        "ok": True, "host": target_hid, "root": nr, "jobs": nj, "env": env_rel,
        "project": project, "par": par_val, "queue_state": state_rel, "queue_logs": logs_rel,
        "env_from": src_desc, "out": f"[labmon] {msg}\n",
    }


def _kill_down(hid: str, e: dict) -> str:
    """受控终止时这台的 worker 收不了请求的原因：进程在、只是这一轮慢（overview.worker_slow，#599）时状态里的在跑任务是旧的，等它写完状态再终止。"""
    if not e.get("error") and e.get("worker_slow"):
        return f"主机 {hid} 的 worker 这一轮慢、状态还没更新，请等它写完状态再试"
    return f"主机 {hid} 当前离线或 worker 未运行"


def kill_job(who: U.Ident | None, project: str, host: str, job: str, *,
             requeue: bool = False, root: str | None = None,
             snap: dict | None = None, ssh_fn=None, actor_override: str | None = None) -> dict:
    """受控终止单个正在运行的任务（#340）：校验主租约、权限隔离、快照定位运行实例（算力池共享清单的行定位到认领它的那台），
    向目标机 hosts/<host>/kills.json 写入控制请求，由 worker 按进程组优雅 SIGTERM → SIGKILL 终止并干净记账。"""
    try:
        LS.need("终止运行中任务")
    except CF.ConfigError as e:
        raise QueueError(409, str(e)) from e
    if not project or not PJ.ID_RE.fullmatch(project):
        raise QueueError(400, "缺少或非法的项目 id")
    if not host or not isinstance(host, str) or not host.strip():
        raise QueueError(400, "缺少目标主机或算力池标识")
    hid = host.strip()
    job_name = validate_job_name(job)
    norm_r: str | None = None
    if root is not None and str(root).strip():
        r_raw = str(root).strip()
        if "\x00" in r_raw or "\r" in r_raw or "\n" in r_raw or not WP.is_abs_path(r_raw) or ".." in WP.path_parts(r_raw):
            raise QueueError(400, f"清单目录 root 无效：{root}")
        norm_r = WP.norm_path(r_raw)

    want_pool = CF.is_entry(hid)
    pcfg: dict | None = None
    if hid == WP.DOMAIN:                       # 域（#671 B4）：在会领这个项目域清单的那几台上找：可用算力里、在它的域盘上（pool.domain_home、domain_hosts）
        # 再加上快照里在跑本项目域行、在这块盘上的主机：已从可用算力里去掉、还在收尾的主机上的行照样终止得了
        snap = snapshot() if snap is None else snap
        _, dom_home = _entry_target(who, project, hid, snap=snap)
        dk = CF.home_key({"id": WP.DOMAIN, "worker_home": dom_home})
        target_hosts = list(dict.fromkeys([str(h["id"]) for h in PO.domain_hosts(project, home=dom_home)] + [
            str(e["id"]) for e in (snap or {}).get("hosts") or [] if e.get("id") and e.get("home")
            and CF.home_key({"id": WP.DOMAIN, "worker_home": e["home"]}) == dk
            and any(isinstance(j, dict) and j.get("project") == project and j.get("shared") == WP.DOMAIN for j in (e.get("status") or {}).get("running") or [])]))
        if not target_hosts:
            raise QueueError(409, f"项目 {project} 的可用算力里没有 {dom_home} 这块盘上的主机，也没有在跑它的域任务的主机")
        target_label = CF.DOMAIN_LABEL
    elif want_pool:
        try:
            pcfg = CF.resolve_pool(hid, who=who)
        except CF.ConfigError as e:
            raise QueueError(400, str(e)) from e
        if pcfg is None:
            if who is not None and who.role != "admin":
                raise QueueError(403, f"你没有使用算力池 {hid} 的权限或尚未配置可用算力池")
            raise QueueError(404, f"未配置算力池 {hid}")
        target_hosts = [str(x) for x in (pcfg.get("active_hosts") or [])]
        if not target_hosts:
            raise QueueError(409, f"算力池「{pcfg['label']}」（{pcfg['host_id']}）目前没有在用主机")
        target_label = f"算力池「{pcfg['label']}」（{pcfg['host_id']}）"
    else:
        target_hosts = [hid]
        target_label = f"主机 {hid}"

    if who is not None:
        try:
            if who.role != "admin":
                U.need_project(who, project)
            if pcfg is not None:
                U.need_host(who, pcfg["host_id"])
            elif not want_pool:
                U.need_host(who, hid)
                U.need_host_project(who, hid, project)
        except U.Denied as e:
            raise QueueError(e.code, e.msg) from e

    snap = snapshot() if snap is None else snap
    snap_hosts = {str(e.get("id")): e for e in (snap or {}).get("hosts") or []}
    matches: list[dict] = []
    waiting_hosts: list[str] = []
    foreign_projs: set[str] = set()
    for th in target_hosts:
        e = snap_hosts.get(th)
        if not isinstance(e, dict):
            continue
        st = e.get("status") or {}
        for j in st.get("running") or []:
            if not isinstance(j, dict) or j.get("name") != job_name or (hid == WP.DOMAIN and j.get("shared") != WP.DOMAIN):   # 域只认域清单的行
                continue
            jr = WP.norm_path(str(j["root"])) if j.get("root") else None
            if norm_r and jr and WP.path_key(jr) != WP.path_key(norm_r):
                continue
            if j.get("project") == project:
                matches.append({"host": th, "entry": e, "job": j, "root": jr, "queue": j.get("queue")})
            elif j.get("project"):
                foreign_projs.add(str(j["project"]))
        for w in st.get("waiting") or []:
            if isinstance(w, dict) and w.get("project") == project and w.get("name") == job_name:
                if th not in waiting_hosts:
                    waiting_hosts.append(th)

    if not matches:
        if waiting_hosts:
            raise QueueError(409, f"任务 {job_name} 当前在 {'、'.join(waiting_hosts)} 排队中而非运行中；如需移除待跑任务请改用 labmon queue rm")
        if foreign_projs and (who is None or who.role == "admin"):
            raise QueueError(409, f"{target_label} 上运行中的任务 {job_name} 属于项目 {'、'.join(sorted(foreign_projs))}，不属于项目 {project}")
        if not want_pool:
            e0 = snap_hosts.get(hid)
            if e0 and (e0.get("error") or not e0.get("worker_up")):
                raise QueueError(409, f"{_kill_down(hid, e0)}，无法经 worker 受控终止任务 {job_name}")
        raise QueueError(404, f"{target_label} 上未找到项目 {project} 正在运行的任务 {job_name}")

    if len(matches) > 1:
        hints = "、".join(f"{m['host']}:{m['root'] or '?'}" for m in matches)
        raise QueueError(400, f"匹配到多个正在运行的同名任务 {job_name}（{hints}），请指定具体主机或 --root 消歧")

    chosen = matches[0]
    th = chosen["host"]
    e = chosen["entry"]
    j = chosen["job"]
    if e.get("error") or not e.get("worker_up"):
        raise QueueError(409, f"{_kill_down(th, e)}，无法经 worker 受控终止任务 {job_name}")
    pid = j.get("pid")
    if not isinstance(pid, int) or pid <= 1:
        raise QueueError(409, f"主机 {th} 上任务 {job_name} 缺少有效的运行进程 PID，无法下发终止")

    if chosen["root"]:
        eff_pool = pcfg or pool_for_target(th, who=who)
        check_user_root_fence(who, chosen["root"], eff_pool, hid=th, project=project)

    hc = next((CF.host_defaults(h) for h in CF.active_hosts() if str(h.get("id")) == th), None)
    target_home = (hc or {}).get("worker_home") or e.get("home") or (pcfg.get("worker_home") if pcfg else None)
    if not target_home:
        raise QueueError(409, f"无法确定主机 {th} 的 worker_home，无法写入终止请求")

    actor = actor_override or (who.name if who else "system")
    now = time.time()
    req = {
        "id": uuid.uuid4().hex[:12],
        "project": project,
        "name": job_name,
        "pid": pid,
        "t0": j.get("t0"),
        "root": chosen["root"],
        "queue": chosen["queue"],
        "requeue": bool(requeue),
        "by": actor,
        "t": now,
    }
    res = _run_remote(th, target_home, _REMOTE_KILL, {
        "worker_home": target_home, "host": th, "req": req,
    }, ssh_fn=ssh_fn, op="queue_kill", who=who)

    mode_txt = "按作废重排（不写 .failed）" if requeue else "记为人工终止（写 .failed，不自动重拉）"
    via_txt = f"（经 {pcfg['host_id']} 定位到主机 {th}）" if pcfg else ""
    dedup_txt = "（已有相同的待处理终止请求）" if res.get("dedup") else ""
    msg = f"{actor} 下发受控终止 {th}:{job_name}（项目 {project}，PID {pid}，{mode_txt}）{via_txt}{dedup_txt}"
    log_events([{
        "kind": "kill", "host": th, "project": project,
        "action": "kill", "actor": actor, "name": job_name,
        "pid": pid, "requeue": bool(requeue),
        "queue": f"{chosen['root']}/{chosen['queue']}" if chosen["root"] and chosen["queue"] else None,
        "msg": msg,
    }])
    return {
        "ok": True, "host": th, "project": project, "job": job_name,
        "pid": pid, "t0": j.get("t0"), "root": chosen["root"], "queue": chosen["queue"],
        "requeue": bool(requeue), "dedup": bool(res.get("dedup")),
        "out": f"[labmon] {msg}；worker 将向进程组发 SIGTERM（宽限 10s 未退再发 SIGKILL）\n",
    }


JOB_LOG_MAX_BYTES = 64 * 1024  # 读取受限任务日志单次字节上限（64 KiB）

_REMOTE_JOB_LOG = (
    "import json, os, re, sys\n"
    "cfg = json.loads(sys.stdin.read())\n"
    "root, jobs, job = cfg['root'], cfg['jobs'], cfg['job']\n"
    "lines_n = max(1, min(int(cfg.get('lines') or 200), 1000))\n"
    "max_bytes = max(1024, min(int(cfg.get('max_bytes') or 65536), 65536))\n"
    "root_real = os.path.realpath(root)\n"
    "jp = os.path.realpath(os.path.join(root_real, jobs))\n"
    "try:\n"
    "    jp_ok = os.path.commonpath((root_real, jp)) == root_real\n"
    "except ValueError:\n"
    "    jp_ok = False\n"
    "if not jp_ok or not os.path.isfile(jp):\n"
    "    print(json.dumps({'ok': False, 'code': 404, 'error': '清单文件不存在：%s' % jobs}, ensure_ascii=False))\n"
    "    sys.exit(2)\n"
    "envf = os.path.join(root_real, re.sub(r'\\.txt$', '.env', jobs))\n"
    "txt = ''\n"
    "if os.path.isfile(envf):\n"
    "    try:\n"
    "        txt = open(envf).read()\n"
    "    except OSError:\n"
    "        txt = ''\n"
    "def _env_rel(key, default):\n"
    "    m = re.search(r'^%s=(\"[^\"]*\"|\\'[^\\']*\\'|\\S+)' % key, txt, re.M)\n"
    "    return m.group(1).strip('\"\\'') if m else default\n"
    "ext_run_real = None\n"
    "if cfg.get('data_root') and cfg.get('ext_run_rel'):\n"
    "    rel_parts = [x for x in str(cfg['ext_run_rel']).replace('\\\\', '/').split('/') if x and x != '.']\n"
    "    if rel_parts and '..' not in rel_parts and rel_parts[0] == 'runs' and len(rel_parts) >= 3:\n"
    "        runs_base = os.path.realpath(os.path.join(os.path.expanduser(cfg['data_root']), 'runs'))\n"
    "        cand_run = os.path.realpath(os.path.join(os.path.expanduser(cfg['data_root']), *rel_parts))\n"
    "        try:\n"
    "            if cand_run != runs_base and os.path.commonpath((runs_base, cand_run)) == runs_base:\n"
    "                ext_run_real = cand_run\n"
    "        except ValueError:\n"
    "            pass\n"
    "def _dir_allowed(d):\n"
    "    try:\n"
    "        if os.path.commonpath((root_real, d)) == root_real:\n"
    "            return True\n"
    "    except ValueError:\n"
    "        pass\n"
    "    if ext_run_real:\n"
    "        try:\n"
    "            if d != ext_run_real and os.path.commonpath((ext_run_real, d)) == ext_run_real:\n"
    "                return True\n"
    "        except ValueError:\n"
    "            pass\n"
    "    return False\n"
    "# 强制核对 job 属于目标清单正文或该清单专属 QUEUE_STATE，防止同 root 共用 QUEUE_LOGS 时跨项目越权读日志\n"
    "allowed_jobs = set()\n"
    "try:\n"
    "    for ln in open(jp, encoding='utf-8', errors='replace'):\n"
    "        s = ln.strip()\n"
    "        if s and not s.startswith('#') and '|' in s:\n"
    "            allowed_jobs.add(s.split('|', 1)[0].strip())\n"
    "except OSError:\n"
    "    pass\n"
    "st_dir = os.path.realpath(os.path.join(root_real, os.path.expanduser(_env_rel('QUEUE_STATE', 'results/_queue'))))\n"
    "st_ok = _dir_allowed(st_dir)\n"
    "if st_ok and os.path.isdir(st_dir):\n"
    "    cf = os.path.join(st_dir, 'current')\n"
    "    if os.path.isfile(cf):\n"
    "        try:\n"
    "            for cl in open(cf, encoding='utf-8', errors='replace'):\n"
    "                ps = cl.split()\n"
    "                if ps:\n"
    "                    allowed_jobs.add(ps[0])\n"
    "        except OSError:\n"
    "            pass\n"
    "    try:\n"
    "        for fn in os.listdir(st_dir):\n"
    "            if fn.endswith('.done'):\n"
    "                allowed_jobs.add(fn[:-5])\n"
    "            elif fn.endswith('.failed'):\n"
    "                allowed_jobs.add(fn[:-7])\n"
    "    except OSError:\n"
    "        pass\n"
    "if job not in allowed_jobs:\n"
    "    print(json.dumps({'ok': False, 'code': 403, 'error': '任务 %s 不属于清单 %s，拒绝读取日志' % (job, jobs)}, ensure_ascii=False))\n"
    "    sys.exit(2)\n"
    "logs_dir = os.path.realpath(os.path.join(root_real, os.path.expanduser(_env_rel('QUEUE_LOGS', 'results/_logs'))))\n"
    "if not _dir_allowed(logs_dir):\n"
    "    print(json.dumps({'ok': False, 'code': 403, 'error': 'QUEUE_LOGS 越出队列目录边界'}, ensure_ascii=False))\n"
    "    sys.exit(2)\n"
    "lf = os.path.realpath(os.path.join(logs_dir, job + '.log'))\n"
    "try:\n"
    "    lf_ok = os.path.commonpath((logs_dir, lf)) == logs_dir\n"
    "except ValueError:\n"
    "    lf_ok = False\n"
    "if not lf_ok:\n"
    "    print(json.dumps({'ok': False, 'code': 403, 'error': '日志文件路径越界'}, ensure_ascii=False))\n"
    "    sys.exit(2)\n"
    "if not os.path.isfile(lf):\n"
    "    print(json.dumps({'ok': False, 'code': 404, 'error': '任务日志不存在：%s' % (job + '.log')}, ensure_ascii=False))\n"
    "    sys.exit(2)\n"
    "with open(lf, 'rb') as f:\n"
    "    f.seek(0, 2)\n"
    "    sz = f.tell()\n"
    "    f.seek(max(0, sz - max_bytes))\n"
    "    raw = f.read().decode('utf-8', 'replace')\n"
    "if sz > max_bytes and '\\n' in raw:\n"
    "    raw = raw.split('\\n', 1)[1]\n"
    "ls = raw.splitlines()[-lines_n:]\n"
    "print(json.dumps({'ok': True, 'path': lf, 'size': sz, 'truncated': sz > max_bytes, 'lines': ls}, ensure_ascii=False))\n"
)


def read_job_log(who: U.Ident | None, project: str, host: str, jobs: str, job: str, *,
                 root: str | None = None, lines: int = 200, snap: dict | None = None, ssh_fn=None) -> dict:
    """读取已登记队列下指定任务的受限日志尾部（SSH 与 Agent 统一实现，严守队列归属与日志目录围栏，#402）。"""
    job_name = validate_job_name(job)
    if isinstance(lines, bool) or not isinstance(lines, int) or lines < 1 or lines > 1000:
        raise QueueError(400, "lines 必须是 1..1000 之间的整数")
    target = _resolve_reg(who, project, host, jobs, root=root, snap=snap)
    log_spec: dict = {
        "root": target["root"], "jobs": target["jobs"], "job": job_name,
        "lines": lines, "max_bytes": JOB_LOG_MAX_BYTES,
    }
    hc = next((h for h in CF.all_hosts() if str(h.get("id")) == target["host"]), None)
    if hc and CF.is_standalone(hc) and hc.get("data_root"):
        _, _, slug = external_run_dirs(str(hc["data_root"]), project, target["root"], target["jobs"])
        log_spec["data_root"] = str(hc["data_root"])
        log_spec["ext_run_rel"] = f"runs/{project}/{slug}"
    res = _run_remote(target["host"], target["home"], _REMOTE_JOB_LOG, log_spec, ssh_fn=ssh_fn, op="job_log", who=who)
    out_lines = res.get("lines") if isinstance(res.get("lines"), list) else []
    return {
        "ok": True,
        "project": project,
        "host": target["host"],
        "root": target["root"],
        "jobs": target["jobs"],
        "job": job_name,
        "size": res.get("size", 0),
        "truncated": bool(res.get("truncated")),
        "lines": out_lines,
        "text": "\n".join(out_lines) + ("\n" if out_lines else ""),
    }

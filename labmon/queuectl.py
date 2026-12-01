"""受控队列 API 与操作引擎（#304）：权限隔离、路径围栏、跨项目互斥、语法/环校验、远端 flock 原子读写与操作审计。

底层仍以共享盘/服务器上的 .txt 清单为唯一真相源（看板重启或断网时 worker 仍可独立运行）。
解析口径完全复用 labmon/worker/queue.py 与 labmon/worker/deps.py，SSH 复用 workerctl 共用长连接。
"""
from __future__ import annotations

import inspect
import json
import posixpath
import shlex
from pathlib import PurePosixPath

from . import config as CF
from . import lease as LS
from . import pool as PO
from . import projects as PJ
from . import users as U
from . import workerctl as W
from .records import log_events
from .state import snapshot
from .worker import common as WC
from .worker import deps as WD
from .worker import pure as WP
from .worker import queue as WQ

QUEUE_MAX_BYTES = 256 * 1024   # POST /api/queue/{add,rm,move} 请求体上限（256 KiB）
MAX_BATCH_LINES = 500          # 单次批量追加/移除/挪行上限
MAX_NAME_LEN = 128             # 单个任务名长度上限


class QueueError(Exception):
    """队列受控操作拒绝或失败：code 为 HTTP 状态码（400/403/404/409/502），msg 为中文说明。"""

    def __init__(self, code: int, msg: str):
        super().__init__(msg)
        self.code = code
        self.msg = msg


# ---------- 路径围栏、跨项目互斥与用户目录围栏 ----------
def check_queue_path(root: str, jobs: str) -> tuple[str, str]:
    """校验并规整 (root, jobs) 路径（防 .. 穿越、相对 root、绝对 jobs 与空字节/换行注入）。"""
    if not isinstance(root, str) or not root.strip():
        raise QueueError(400, "缺少清单目录 root")
    if not isinstance(jobs, str) or not jobs.strip():
        raise QueueError(400, "缺少清单文件 jobs")
    for label, val in (("root", root), ("jobs", jobs)):
        if "\x00" in val or "\r" in val or "\n" in val:
            raise QueueError(400, f"{label} 包含非法控制字符")
    r_raw, j_raw = root.strip(), jobs.strip()
    if not posixpath.isabs(r_raw):
        raise QueueError(400, f"清单目录 root 必须是绝对路径：{r_raw}")
    if ".." in PurePosixPath(r_raw).parts:
        raise QueueError(400, f"清单目录 root 不允许包含 .. 路径穿越：{r_raw}")
    if posixpath.isabs(j_raw):
        raise QueueError(400, f"清单文件 jobs 必须是相对 root 的路径：{j_raw}")
    if ".." in PurePosixPath(j_raw).parts:
        raise QueueError(400, f"清单文件 jobs 不允许包含 .. 路径穿越：{j_raw}")
    nr = posixpath.normpath(r_raw)
    nj = posixpath.normpath(j_raw)
    if nj in ("", ".", "/"):
        raise QueueError(400, f"清单文件 jobs 路径无效：{j_raw}")
    joined = posixpath.normpath(posixpath.join(nr, nj))
    prefix = "/" if nr == "/" else nr + "/"
    if not joined.startswith(prefix):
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


def pool_for_target(hid: str) -> dict | None:
    """返回主机或池入口所属的共有池配置 dict；不属于共有池返回 None。"""
    if not hid:
        return None
    try:
        if WP.is_pool_id(hid) or str(hid).startswith("pool:"):
            return CF.resolve_pool(str(hid))
        return CF.host_pool(str(hid))
    except CF.ConfigError:
        return None


def check_user_root_fence(who: U.Ident | None, root: str, pool_cfg: dict | None) -> None:
    """共有池可选用户目录前缀围栏（[pools.<id>].user_root_prefix）：
    仅对普通用户且池配置了 user_root_prefix 时生效，支持 {user} 与 {person} 占位符；越界抛 403。"""
    if who is None or who.role == "admin" or not pool_cfg:
        return
    tmpl = pool_cfg.get("user_root_prefix")
    if not tmpl:
        return
    person, _ = U.person_of(who.name)
    if "{user}" in tmpl or "{person}" in tmpl:
        expanded = tmpl.replace("{user}", who.name).replace("{person}", person or who.name)
    else:
        expanded = posixpath.join(tmpl.rstrip("/"), who.name)
    pref = posixpath.normpath(expanded)
    nr = posixpath.normpath(root)
    if nr != pref and not nr.startswith(pref + "/"):
        raise QueueError(403, f"共有算力池「{pool_cfg['label']}」要求普通用户的清单目录位于 {pref}/ 下（当前：{nr}）")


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
def _reg_pool_id(q: dict) -> str | None:
    v = q.get("pool")
    if isinstance(v, str) and v:
        return v
    return WP.POOL if v else None


def _host_matches(reg_host: str, reg_q: dict, want_host: str, pcfg: dict | None) -> bool:
    if reg_host == want_host:
        return True
    if pcfg is not None:
        pid = pcfg["id"]
        phid = pcfg["host_id"]
        if reg_host == phid or (pid == WP.POOL and reg_host == WP.POOL):
            return True
        if _reg_pool_id(reg_q) == pid and reg_host in pcfg["hosts"]:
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
    elif "\x00" in jobs or "\r" in jobs or "\n" in jobs or posixpath.isabs(jobs) or ".." in PurePosixPath(jobs).parts:
        raise QueueError(400, f"清单文件 jobs 路径无效：{jobs}")

    snap = snapshot() if snap is None else snap
    pcfg = pool_for_target(hid)
    want_pool_entry = WP.is_pool_id(hid) or str(hid).startswith("pool:")
    if want_pool_entry and pcfg is None:
        raise QueueError(404, f"未配置算力池 {hid}")

    norm_j = posixpath.normpath(jobs.strip())
    matches: list[dict] = []
    foreign: list[str] = []
    for x in (snap or {}).get("regs") or []:
        xh = str(x.get("host") or "")
        xhome = x.get("home") or None
        for q in x.get("queues") or []:
            qr, qj, qp = q.get("root"), q.get("jobs"), q.get("project")
            if not (qr and qj):
                continue
            if not _host_matches(xh, q, hid, pcfg if want_pool_entry else None):
                continue
            hit = WP.same_list(q, root, jobs) if root else (posixpath.normpath(str(qj)) == norm_j)
            if not hit:
                continue
            if qp == project:
                matches.append({
                    "host": xh, "root": str(qr), "jobs": str(qj), "project": project,
                    "pool": _reg_pool_id(q), "home": xhome, "standalone": bool(x.get("standalone")),
                    "is_pool": bool(WP.is_pool_id(xh) or _reg_pool_id(q)),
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

    # 同清单既在待放又在落机瞬间重复时优先取已落机的非池主机
    uniq: dict[tuple[str, str], dict] = {}
    for m in matches:
        k = (posixpath.normpath(m["root"]), posixpath.normpath(m["jobs"]))
        if k not in uniq or (WP.is_pool_id(uniq[k]["host"]) and not WP.is_pool_id(m["host"])):
            uniq[k] = m
    if len(uniq) > 1:
        dirs = "、".join(sorted({m["root"] for m in uniq.values()}))
        raise QueueError(400, f"匹配到多条同名清单 {jobs}（目录：{dirs}），请用 --root 明确指定目录")

    chosen = next(iter(uniq.values()))
    nr, nj = check_queue_path(chosen["root"], chosen["jobs"])
    chosen["root"], chosen["jobs"] = nr, nj
    check_cross_project(nr, nj, project, snap, home=chosen["home"], host=chosen["host"], standalone=chosen.get("standalone", False))
    eff_pool = pcfg or (pool_for_target(f"pool:{chosen['pool']}") if chosen["pool"] else None)
    check_user_root_fence(who, nr, eff_pool)
    return chosen


def _snap_running_names(snap: dict | None, root: str, jobs: str) -> set[str]:
    """从全局快照中查该清单此刻正在运行的任务名集合（用于写前快速拦截）。"""
    out: set[str] = set()
    for e in (snap or {}).get("hosts") or []:
        st = e.get("status") or {}
        for j in (st.get("running") or []) + (st.get("external") or []):
            if j.get("name") and WP.same_list({"root": j.get("root"), "jobs": j.get("queue")}, root, jobs):
                out.add(str(j["name"]))
    return out


def _run_remote(hid: str, home: str | None, script: str, spec: dict, *, ssh_fn=None) -> dict:
    """经 workerctl 共用长连接在远端（或同共享域代办主机）执行一条 Python 3.8+ 原子脚本。"""
    run = ssh_fn or W.ssh
    try:
        cands = W.via_candidates(hid, home)
    except CF.ConfigError as e:
        raise QueueError(409, str(e)) from e
    payload = json.dumps(spec, ensure_ascii=False)
    last_err = ""
    for cand in cands:
        cmd = f"{shlex.quote(cand['python'])} -c {shlex.quote(script)} {shlex.quote(payload)}"
        rc, out = run(cand, cmd)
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
            raise QueueError(code, str(parsed.get("error") or out.strip() or f"远端执行失败（退出码 {rc}）"))
        raise QueueError(502, f"远端执行失败（{cand['id']}，退出码 {rc}）：{(out or '').strip()[:300]}")
    raise QueueError(502, f"无法连接目标主机或代办主机：{last_err or hid}")


# ---------- 远端 Python 3.8+ 原子脚本 ----------
_REMOTE_COMMON = (
    "import fcntl, json, os, re, sys\n"
    "PAR_RE = re.compile(r'^\\s*#\\s*labmon:\\s*par\\s*=\\s*(\\d+)', re.M)\n"
    "def _env_state(root, jobs):\n"
    "    envf = os.path.join(root, re.sub(r'\\.txt$', '.env', jobs))\n"
    "    txt = ''\n"
    "    if os.path.exists(envf):\n"
    "        try:\n"
    "            txt = open(envf).read()\n"
    "        except OSError:\n"
    "            txt = ''\n"
    "    m = re.search(r'^QUEUE_STATE=(\\S+)', txt, re.M)\n"
    "    rel = m.group(1).strip('\"\\'') if m else 'results/_queue'\n"
    "    return os.path.join(root, rel)\n"
    "def _read_state(st_dir):\n"
    "    cur, done, failed = set(), set(), set()\n"
    "    cf = os.path.join(st_dir, 'current')\n"
    "    if os.path.exists(cf):\n"
    "        try:\n"
    "            for l in open(cf).read().splitlines():\n"
    "                p = l.split()\n"
    "                if p:\n"
    "                    cur.add(p[0])\n"
    "        except OSError:\n"
    "            pass\n"
    "    try:\n"
    "        for fn in os.listdir(st_dir):\n"
    "            if fn.endswith('.done'):\n"
    "                done.add(fn[:-5])\n"
    "            elif fn.endswith('.failed'):\n"
    "                failed.add(fn[:-7])\n"
    "    except OSError:\n"
    "        pass\n"
    "    return cur, done, failed\n"
    "def _parse_lines(text):\n"
    "    rows = []\n"
    "    for idx, line in enumerate(text.splitlines()):\n"
    "        if line.strip() and not line.lstrip().startswith('#') and '|' in line:\n"
    "            nm, cmd = line.split('|', 1)\n"
    "            rows.append((idx, nm.strip(), cmd, line))\n"
    "    return rows\n"
    "def _dep_keys(cmd, project):\n"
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
    "                out.append((p, n))\n"
    "    return out\n"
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
) + inspect.getsource(WP.par_window_blocks) + "\n"

_REMOTE_LS = _REMOTE_COMMON + (
    "cfg = json.loads(sys.argv[1])\n"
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
    "    m = PAR_RE.search(txt or '')\n"
    "    par = max(1, int(m.group(1))) if m else 1\n"
    "    rows = []\n"
    "    for _, nm, _, raw in _parse_lines(txt):\n"
    "        st = 'running' if nm in cur else ('done' if nm in done else ('failed' if nm in failed else 'pending'))\n"
    "        rows.append({'name': nm, 'status': st, 'line': raw.strip()})\n"
    "    out.append({'root': root, 'jobs': jobs, 'par': par, 'rows': rows, 'done': sorted(done), 'failed': sorted(failed), 'running': sorted(cur)})\n"
    "print(json.dumps({'ok': True, 'items': out}, ensure_ascii=False))\n"
)

_REMOTE_ADD = _REMOTE_COMMON + (
    "cfg = json.loads(sys.argv[1])\n"
    "root, jobs, project = cfg['root'], cfg['jobs'], cfg['project']\n"
    "new_items = cfg['items']\n"
    "before = cfg.get('before')\n"
    "jp = os.path.join(root, jobs)\n"
    "if not os.path.isfile(jp):\n"
    "    print(json.dumps({'ok': False, 'code': 404, 'error': '清单文件不存在：%s' % jp}, ensure_ascii=False))\n"
    "    sys.exit(2)\n"
    "lk_path = jp + '.lock'\n"
    "with open(lk_path, 'w') as lk:\n"
    "    try:\n"
    "        fcntl.flock(lk, fcntl.LOCK_EX)\n"
    "    except OSError:\n"
    "        pass\n"
    "    txt = open(jp).read()\n"
    "    st_dir = _env_state(root, jobs)\n"
    "    cur, done, failed = _read_state(st_dir)\n"
    "    parsed = _parse_lines(txt)\n"
    "    existing = {nm for _, nm, _, _ in parsed} | cur\n"
    "    dup = [it['name'] for it in new_items if it['name'] in existing]\n"
    "    if dup:\n"
    "        print(json.dumps({'ok': False, 'code': 409, 'error': '清单中已存在同名任务：%s' % '、'.join(dup)}, ensure_ascii=False))\n"
    "        sys.exit(2)\n"
    "    raw_lines = txt.splitlines()\n"
    "    ins_lines = [it['line'] for it in new_items]\n"
    "    if before:\n"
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
    "    cyc = _check_cycle(merged_txt, project, done, failed, cur)\n"
    "    if cyc:\n"
    "        print(json.dumps({'ok': False, 'code': 400, 'error': '写入后依赖成环，已拒绝落盘：%s' % cyc}, ensure_ascii=False))\n"
    "        sys.exit(2)\n"
    "    tmp = '%s.tmp.%d' % (jp, os.getpid())\n"
    "    with open(tmp, 'w') as f:\n"
    "        f.write(merged_txt)\n"
    "    os.replace(tmp, jp)\n"
    "print(json.dumps({'ok': True, 'added': [it['name'] for it in new_items], 'total': len(_parse_lines(merged_txt)), 'before': before}, ensure_ascii=False))\n"
)

_REMOTE_RM = _REMOTE_COMMON + (
    "cfg = json.loads(sys.argv[1])\n"
    "root, jobs = cfg['root'], cfg['jobs']\n"
    "names = cfg['names']\n"
    "want = set(names)\n"
    "jp = os.path.join(root, jobs)\n"
    "if not os.path.isfile(jp):\n"
    "    print(json.dumps({'ok': False, 'code': 404, 'error': '清单文件不存在：%s' % jp}, ensure_ascii=False))\n"
    "    sys.exit(2)\n"
    "lk_path = jp + '.lock'\n"
    "with open(lk_path, 'w') as lk:\n"
    "    try:\n"
    "        fcntl.flock(lk, fcntl.LOCK_EX)\n"
    "    except OSError:\n"
    "        pass\n"
    "    txt = open(jp).read()\n"
    "    st_dir = _env_state(root, jobs)\n"
    "    cur, done, failed = _read_state(st_dir)\n"
    "    busy = [n for n in names if n in cur]\n"
    "    if busy:\n"
    "        print(json.dumps({'ok': False, 'code': 409, 'error': '任务正在运行中，禁止删除：%s' % '、'.join(busy)}, ensure_ascii=False))\n"
    "        sys.exit(2)\n"
    "    parsed = _parse_lines(txt)\n"
    "    present = {nm for _, nm, _, _ in parsed}\n"
    "    missing = [n for n in names if n not in present]\n"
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
    "print(json.dumps({'ok': True, 'removed': names, 'remaining': len(_parse_lines(new_txt))}, ensure_ascii=False))\n"
)

_REMOTE_EXTRACT = _REMOTE_COMMON + (
    "cfg = json.loads(sys.argv[1])\n"
    "root, jobs, names = cfg['root'], cfg['jobs'], cfg['names']\n"
    "jp = os.path.join(root, jobs)\n"
    "if not os.path.isfile(jp):\n"
    "    print(json.dumps({'ok': False, 'code': 404, 'error': '源清单文件不存在：%s' % jp}, ensure_ascii=False))\n"
    "    sys.exit(2)\n"
    "lk_path = jp + '.lock'\n"
    "with open(lk_path, 'w') as lk:\n"
    "    try:\n"
    "        fcntl.flock(lk, fcntl.LOCK_EX)\n"
    "    except OSError:\n"
    "        pass\n"
    "    txt = open(jp).read()\n"
    "    st_dir = _env_state(root, jobs)\n"
    "    cur, done, failed = _read_state(st_dir)\n"
    "    busy = [n for n in names if n in cur]\n"
    "    if busy:\n"
    "        print(json.dumps({'ok': False, 'code': 409, 'error': '源任务正在运行中，禁止挪行：%s' % '、'.join(busy)}, ensure_ascii=False))\n"
    "        sys.exit(2)\n"
    "    ended = [n for n in names if n in done or n in failed]\n"
    "    if ended:\n"
    "        print(json.dumps({'ok': False, 'code': 409, 'error': '源任务已结束（.done/.failed），不能挪行：%s' % '、'.join(ended)}, ensure_ascii=False))\n"
    "        sys.exit(2)\n"
    "    by_name = {}\n"
    "    for _, nm, _, raw in _parse_lines(txt):\n"
    "        by_name.setdefault(nm, raw.strip())\n"
    "    missing = [n for n in names if n not in by_name]\n"
    "    if missing:\n"
    "        print(json.dumps({'ok': False, 'code': 404, 'error': '源清单中找不到任务：%s' % '、'.join(missing)}, ensure_ascii=False))\n"
    "        sys.exit(2)\n"
    "    lines = [by_name[n] for n in names]\n"
    "print(json.dumps({'ok': True, 'lines': lines, 'done': sorted(done), 'failed': sorted(failed)}, ensure_ascii=False))\n"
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
        if "\x00" in root or "\r" in root or "\n" in root or not posixpath.isabs(root) or ".." in PurePosixPath(root).parts:
            raise QueueError(400, f"清单目录 root 无效：{root}")
    elif jobs is not None:
        if "\x00" in jobs or "\r" in jobs or "\n" in jobs or posixpath.isabs(jobs) or ".." in PurePosixPath(jobs).parts:
            raise QueueError(400, f"清单文件 jobs 无效：{jobs}")

    snap = snapshot() if snap is None else snap
    pcfg = pool_for_target(host) if host else None
    want_pool = bool(host and (WP.is_pool_id(host) or str(host).startswith("pool:")))
    if want_pool and pcfg is None:
        raise QueueError(404, f"未配置算力池 {host}")

    norm_j = posixpath.normpath(jobs.strip()) if jobs else None
    norm_r = posixpath.normpath(root.strip()) if root else None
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
            if host and not _host_matches(xh, q, host, pcfg if want_pool else None):
                continue
            if who is not None and who.role != "admin" and not U.may_host(who, xh):
                qp = _reg_pool_id(q)
                if not (qp and PO.member(who, qp)):
                    continue
            if norm_r and norm_j:
                if not WP.same_list(q, norm_r, norm_j):
                    continue
            elif norm_r:
                if posixpath.normpath(str(qr)) != norm_r:
                    continue
            elif norm_j:
                if posixpath.normpath(str(qj)) != norm_j:
                    continue
            found.append({
                "host": xh, "root": posixpath.normpath(str(qr)), "jobs": posixpath.normpath(str(qj)),
                "project": project, "pool": _reg_pool_id(q), "home": xhome,
            })

    # 按共享域/主机分组批量读，减少 SSH 次数
    groups: dict[tuple[str, str], list[dict]] = {}
    for it in found:
        gkey = ("home", it["home"].rstrip("/")) if it["home"] else ("host", it["host"])
        groups.setdefault(gkey, []).append(it)

    queues_out: list[dict] = []
    for _gk, items in groups.items():
        rep = items[0]
        res = _run_remote(rep["host"], rep["home"], _REMOTE_LS,
                          {"items": [{"root": it["root"], "jobs": it["jobs"]} for it in items]},
                          ssh_fn=ssh_fn)
        by_rj = {(r["root"], r["jobs"]): r for r in res.get("items") or []}
        for it in items:
            raw = by_rj.get((it["root"], it["jobs"])) or {}
            snap_run = _snap_running_names(snap, it["root"], it["jobs"])
            rows = []
            counts = {"total": 0, "pending": 0, "running": 0, "done": 0, "failed": 0}
            for row in raw.get("rows") or []:
                st = "running" if row["name"] in snap_run else row["status"]
                rows.append({"name": row["name"], "status": st, "line": row["line"]})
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
            lines_out.append(f"[{q['host']}{tag}] {q['root']}/{q['jobs']}（共 {c['total']}：待跑 {c['pending']} / 在跑 {c['running']} / 完成 {c['done']} / 失败 {c['failed']}）")
            if q.get("error"):
                lines_out.append(f"  ! {q['error']}")
            for r in q["rows"]:
                lines_out.append(f"  [{r['status']}] {r['line']}")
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
    }, ssh_fn=ssh_fn)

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
    snap_run = _snap_running_names(snap, target["root"], target["jobs"])
    busy = [n for n in clean_names if n in snap_run]
    if busy:
        raise QueueError(409, f"任务正在运行中，禁止删除：{'、'.join(busy)}")

    res = _run_remote(target["host"], target["home"], _REMOTE_RM, {
        "root": target["root"], "jobs": target["jobs"], "names": clean_names,
    }, ssh_fn=ssh_fn)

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


def move_jobs(who: U.Ident | None, project: str, from_host: str, from_jobs: str, to_host: str, to_jobs: str,
              job_names: list[str], *, from_root: str | None = None, to_root: str | None = None,
              before: str | None = None, snap: dict | None = None, ssh_fn=None) -> dict:
    """同项目跨清单安全挪行（服务 rebalance: 闭环）：
    1. 校验源/目标同项目归属、权限与路径围栏；
    2. 在源清单锁内预检并抽取原行，核对均未跑/未结束；若指定 before 且被迁行带未完 after=/afterany= 依赖则硬拒 400（复用 #291 口径）；
    3. 先原子写入目标清单（校验重名与成环；失败则源端毫发无损）；
    4. 再原子从源清单移除（若源端异常则明确报错并提示已写入目标，绝不静默丢任务）；
    5. 记录看板审计日志。"""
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
    if src["host"] == dst["host"] and WP.same_list(src, dst["root"], dst["jobs"]):
        raise QueueError(400, "源清单与目标清单是同一条清单，无需挪行")
    if src["home"] and dst["home"] and src["home"].rstrip("/") == dst["home"].rstrip("/") and WP.same_list(src, dst["root"], dst["jobs"]):
        raise QueueError(400, "源清单与目标清单指向同一共享盘文件，无需挪行")

    snap_run = _snap_running_names(snap, src["root"], src["jobs"])
    busy = [n for n in clean_names if n in snap_run]
    if busy:
        raise QueueError(409, f"源任务正在运行中，禁止挪行：{'、'.join(busy)}")

    # 步骤 1：在源清单锁内预检并抽取原行
    ext = _run_remote(src["host"], src["home"], _REMOTE_EXTRACT, {
        "root": src["root"], "jobs": src["jobs"], "names": clean_names,
    }, ssh_fn=ssh_fn)
    raw_lines = ext.get("lines") or []
    src_done = set(ext.get("done") or ())
    src_failed = set(ext.get("failed") or ())

    parsed_items: list[dict] = []
    for ln in raw_lines:
        parsed_items.append(validate_line(ln, is_pool=dst["is_pool"]))

    # 复用 #291 口径：若指定了 before 且被迁行自身带未完成 after=/afterany= 依赖，禁止插前
    if before_name:
        if before_name in clean_names:
            raise QueueError(400, f"插前目标 {before_name} 不能与被迁任务同名")
        dep_blocked = []
        for it in parsed_items:
            keys = WD.dep_keys(dict(it["job"], project=project))
            for p, dn, anyok in keys:
                satisfied = (p == project and (dn in src_done or (anyok and dn in src_failed)))
                if not satisfied:
                    dep_blocked.append(it["name"])
                    break
        if dep_blocked:
            raise QueueError(
                400,
                f"被迁任务 {'、'.join(dep_blocked)} 带有未完成的 after=/afterany= 依赖，禁止使用 --before 插到 {before_name} 前面（防止逆序阻塞或成环）",
            )

    # 步骤 2：先原子写入目标清单（若失败源清单毫发无损）
    _run_remote(dst["host"], dst["home"], _REMOTE_ADD, {
        "root": dst["root"], "jobs": dst["jobs"], "project": project,
        "items": [{"name": it["name"], "line": it["line"]} for it in parsed_items],
        "before": before_name,
    }, ssh_fn=ssh_fn)

    # 步骤 3：再原子从源清单移除（若此时源端异常，绝不静默丢任务，明确提示已写入目标）
    try:
        _run_remote(src["host"], src["home"], _REMOTE_RM, {
            "root": src["root"], "jobs": src["jobs"], "names": clean_names,
        }, ssh_fn=ssh_fn)
    except QueueError as e:
        raise QueueError(
            502 if e.code >= 500 else e.code,
            f"任务已写入目标清单 {dst['host']}:{dst['jobs']}，但从源清单 {src['host']}:{src['jobs']} 移除失败（{e.msg}）；"
            f"请检查两份清单并清理重复行（任务：{'、'.join(clean_names)}）",
        ) from e

    # 步骤 4：审计日志
    actor = who.name if who else "system"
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

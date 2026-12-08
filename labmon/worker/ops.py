"""唯一远端队列编辑与受限日志操作实现（#690 U6 / #725，只用 Python 3.8+ 标准库）。

SSH 通道（经 link.SSHLink）与出站 Agent 通道（经 labmon_agent._load_worker_ops）严格共用本模块，
彻底消除 queuectl._REMOTE_* 内联源码串与 labmon_agent._op_queue_* 手抄平行实现：
- 清单解析、依赖提示、并行窗口死锁、路径安全围栏与 .env 改写全部复用同包 worker.pure；
- 跨平台文件锁（POSIX flock / Windows LockFileEx）、原子替换与 .env 解析全部复用同包 worker.osutil；
- 不 import labmon 其余模块，自动随 worker_bundle 打包下发至远端 worker_home/worker/ops.py。
"""
import json
import os
import re
import threading

from . import osutil as _OS
from . import pure as _P

PAR_ASSIGN_RE = re.compile(r"(?<![\w-])par=\d+")
_ATTEMPT_RC_RE = re.compile(r"(.+)\.a\d+\.rc$")
JOB_LOG_MAX_BYTES = 64 * 1024


class _OpError(Exception):
    """操作受控拒绝或远端前置校验失败（映射为结构化 {ok: False, code, error}）。"""

    def __init__(self, code, error):
        super().__init__(error)
        self.code = int(code)
        self.error = str(error)


def _err(code, error):
    return {"ok": False, "code": int(code), "error": str(error)}


def _expand(path):
    return os.path.abspath(os.path.expanduser(str(path)))


def _write_atomic(path, text):
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp = "%s.tmp.%d.%d" % (path, os.getpid(), threading.get_ident())
    with open(tmp, "w", encoding="utf-8") as fh:
        fh.write(text)
    _OS.atomic_replace(tmp, path)


class _ListLock:
    """清单与状态文件的跨进程独占锁（复用 worker.osutil.lock_file / unlock_file）。

    strict=True 时锁不上（如共享盘没起 lockd）立即抛 503 拒绝落盘，绝不吞异常绕过锁。
    """

    def __init__(self, path, strict=True):
        self._path = path
        self._strict = bool(strict)
        self._fh = None
        self._tok = None

    def __enter__(self):
        parent = os.path.dirname(self._path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        try:
            self._fh = open(self._path, "a+")
            self._tok = _OS.lock_file(self._fh)
        except OSError as e:
            if self._fh is not None:
                try:
                    self._fh.close()
                except OSError:
                    pass
                self._fh = None
            if self._strict:
                raise _OpError(503, "清单锁不上（%s），没有改动：请稍后重试" % e)
        return self

    def __exit__(self, *exc):
        if self._fh is not None:
            try:
                if self._tok is not None:
                    _OS.unlock_file(self._tok)
            finally:
                try:
                    self._fh.close()
                except OSError:
                    pass
                self._fh = None
                self._tok = None


def _safe_list_paths(root, rel):
    """安全解析清单的 (真实目标路径, 锁文件路径, 逻辑路径)。

    - 真实目标路径与锁文件路径及其父目录均经 realpath + commonpath 校验位于 root 边界内，防止符号链接逃逸；
    - 当登记清单本身是指向 root 内另一文件的符号链接（如 q.txt -> actual.txt）时：
      锁路径保持 <realpath(root)>/<rel>.lock，与 worker.queue.list_lock() 锁住同一个 inode；
      读写目标返回真实路径，确保原子替换不破坏符号链接本身。
    """
    if not isinstance(root, str) or not isinstance(rel, str):
        return None
    if any(c in root or c in rel for c in ("\x00", "\r", "\n")):
        return None
    if _P.is_abs_path(rel) or ".." in _P.path_parts(rel):
        return None
    rr = os.path.realpath(os.path.expanduser(root))
    logical = os.path.normpath(os.path.join(rr, rel))
    target = os.path.realpath(logical)
    lock_path = logical + ".lock"
    lock_parent = os.path.realpath(os.path.dirname(logical))
    lock_real = os.path.realpath(lock_path)
    try:
        if os.path.commonpath((rr, target)) != rr:
            return None
        if os.path.commonpath((rr, lock_parent)) != rr:
            return None
        if os.path.commonpath((rr, lock_real)) != rr:
            return None
    except ValueError:
        return None
    return target, lock_path, logical


def _safe_join(root, rel):
    """在真实路径边界内安全拼接 (root, rel)，防止 .. 穿越、绝对路径、控制字符与符号链接逃逸。"""
    res = _safe_list_paths(root, rel)
    return res[0] if res else None


def _env_var(root, jobs, key, default):
    """读取清单配套 .env 中的变量（复用 worker.osutil.parse_dotenv）。"""
    env_rel = re.sub(r"\.txt$", ".env", jobs)
    envf = _safe_join(root, env_rel)
    txt = ""
    if envf and os.path.isfile(envf):
        try:
            with open(envf, "r", encoding="utf-8", errors="replace") as fh:
                txt = fh.read()
        except OSError:
            txt = ""
    rel = (_OS.parse_dotenv(txt).get(key) or "").strip() if txt else ""
    return os.path.join(os.path.expanduser(root), os.path.expanduser(rel or default))


def _soft(err, strict):
    """strict=True（锁内核对共享清单认领）时：只有文件/目录不存在算空，其它读错抛出，绝不把读不了当成没认领。"""
    if strict and not isinstance(err, FileNotFoundError):
        raise err


def _read_state(st_dir, strict=False):
    cur, done, failed = set(), set(), set()
    cf = os.path.join(st_dir, "current")
    if strict or os.path.exists(cf):
        try:
            with open(cf, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh.read().splitlines():
                    p = line.split()
                    if p:
                        cur.add(p[0])
        except OSError as e:
            _soft(e, strict)
    try:
        for fn in os.listdir(st_dir):
            if fn.endswith(".done"):
                done.add(fn[:-5])
            elif fn.endswith(".failed"):
                failed.add(fn[:-7])
    except OSError as e:
        _soft(e, strict)
    return cur, done, failed


def _read_claims(st_dir, strict=False):
    """读取 current 里每行的放行主机与 attempt 段（{任务: (主机, attempt)}）以及待核验 .verify 集合。"""
    claims, verify = {}, set()
    cf = os.path.join(st_dir, "current")
    if strict or os.path.exists(cf):
        try:
            with open(cf, "r", encoding="utf-8", errors="replace") as fh:
                for line in fh.read().splitlines():
                    p = line.split()
                    if p:
                        att_tok = p[5] if (len(p) > 5 and _P.parse_attempt(p[5]) is not None) else ""
                        claims[p[0]] = (p[4] if len(p) > 4 else "", att_tok)
        except OSError as e:
            _soft(e, strict)
    try:
        verify = {fn[:-7] for fn in os.listdir(st_dir) if fn.endswith(".verify")}
    except OSError as e:
        _soft(e, strict)
    return claims, verify


def _locked_state(st_dir):
    """清单锁内改清单前严格读取状态：只有不存在才算空，其余 I/O 错误返回 503 拒绝改动。"""
    try:
        cur, done, failed = _read_state(st_dir, strict=True)
        claims, verify = _read_claims(st_dir, strict=True)
        return cur, done, failed, claims, verify
    except OSError as e:
        raise _OpError(503, "读不了清单的状态目录（%s），这次不改" % e)


def dep_keys_full(cmd, project):
    """从清单命令提取 [(依赖项目, 依赖任务, 是否 afterany)]（唯一复用 worker.pure.job_hints / job_key）。"""
    h = _P.job_hints(cmd)
    out = []
    for a in h["deps"]:
        p, n = _P.job_key(a, project)
        out.append((p, n, False))
    for a in h["deps_any"]:
        p, n = _P.job_key(a, project)
        out.append((p, n, True))
    return out


def _collect_disk_deps(project, root, jobs, parsed, cur, done, failed, peer_queues):
    """收集本清单及同域其他已登记清单的实盘依赖状态（复用 worker.pure.list_dep_marks）。"""
    m_done, m_failed, m_pending = _P.list_dep_marks([nm for _, nm, _, _ in parsed], done, failed, cur)
    d_done = {(project, n) for n in m_done}
    d_failed = {(project, n) for n in m_failed}
    d_pending = {(project, n) for n in m_pending}
    for item in (peer_queues or ()):
        if not isinstance(item, (list, tuple)) or len(item) < 3:
            continue
        qp, pr, pj = item[0], item[1], item[2]
        p_cur, p_done, p_failed = _read_state(_env_var(pr, pj, "QUEUE_STATE", "results/_queue"))
        p_names = []
        pjp = _safe_join(pr, pj)
        if pjp and os.path.isfile(pjp):
            try:
                with open(pjp, "r", encoding="utf-8", errors="replace") as pfh:
                    p_names = [pnm for _, pnm, _, _ in _P.parse_job_lines(pfh.read())]
            except OSError:
                p_names = []
        pm_done, pm_failed, pm_pending = _P.list_dep_marks(p_names, p_done, p_failed, p_cur)
        d_done |= {(qp, n) for n in pm_done}
        d_failed |= {(qp, n) for n in pm_failed}
        d_pending |= {(qp, n) for n in pm_pending}
    return d_done, d_failed, d_pending


def rewrite_par_header(text, par):
    """原子更新清单头部 `# labmon: par=N`（无头部则插入首行，已有则就地替换第一处匹配，唯一实现）。"""
    val = int(par)
    lines = (text or "").splitlines()
    for i, line in enumerate(lines):
        if _P.PAR_RE.match(line):
            lines[i] = PAR_ASSIGN_RE.sub("par=%d" % val, line, count=1)
            return "\n".join(lines) + "\n"
    lines.insert(0, "# labmon: par=%d" % val)
    return "\n".join(lines) + "\n"


def check_cycle(text, project, done=(), failed=(), running=()):
    """检查单份清单内未完成任务的 after=/afterany= 依赖是否成环或并行窗口占满死锁（唯一实现）。

    复用 worker.pure.parse_job_lines / list_par / job_hints / job_key / par_window_blocks；
    看板写前校验（queuectl.check_local_cycle）、SSH 远端执行与 Agent 本地执行统一调用本函数。
    """
    par = _P.list_par(text or "")
    done_set = set(done or ())
    fail_set = set(failed or ())
    run_set = set(running or ())
    run_order, wait_order, cmds = [], [], {}
    for _, nm, cmd, _ in _P.parse_job_lines(text or ""):
        if nm in cmds or nm in done_set or nm in fail_set:
            continue
        cmds[nm] = cmd
        if nm in run_set:
            run_order.append(nm)
        else:
            wait_order.append(nm)
    order = run_order + wait_order
    active = set(order)
    adj = {n: [] for n in order}
    deps_map = {}
    for n in wait_order:
        for p, dn, _ in dep_keys_full(cmds[n], project):
            if p == project and dn == n:
                return "%s → %s（自依赖成环）" % (n, n)
            if p == project and dn in active and dn not in adj[n]:
                adj[n].append(dn)
                deps_map.setdefault(n, []).append((p, dn))
    if par <= 1:
        for i in range(1, len(order)):
            u, v = order[i], order[i - 1]
            if v not in adj[u]:
                adj[u].append(v)

    def find_cycle(graph):
        color, stack, pos = {}, [], {}

        def dfs(u):
            color[u] = 1
            pos[u] = len(stack)
            stack.append(u)
            for v in graph.get(u, ()):
                c = color.get(v, 0)
                if c == 1:
                    return " → ".join(stack[pos[v]:] + [v])
                if c == 0:
                    r = dfs(v)
                    if r:
                        return r
            stack.pop()
            pos.pop(u, None)
            color[u] = 2
            return None

        for n in order:
            if color.get(n, 0) == 0:
                r = dfs(n)
                if r:
                    return r
        return None

    direct = find_cycle(adj)
    if direct:
        return direct
    if par > 1:
        win_blk = _P.par_window_blocks([(project, order, deps_map, par)], {(project, n) for n in order})
        if 0 in win_blk:
            win, outside = win_blk[0]
            w_adj = {n: list(vs) for n, vs in adj.items()}
            for o in outside:
                for w in win:
                    if w not in w_adj[o]:
                        w_adj[o].append(w)
            path = find_cycle(w_adj) or ("%s → %s → %s" % (win[0], outside[0], win[0]))
            return "%s（并行窗口 par=%d 被占满：窗口内任务 %s 均在等窗口外靠后的任务，请将上游行挪到前面）" % (
                path, par, "、".join(win)
            )
    return None


# ---------------- 全部 12 个远端队列与受限日志操作 ----------------
def op_queue_ls(cfg, **_ctx):
    out = []
    for item in cfg.get("items") or ():
        root, jobs = item.get("root", ""), item.get("jobs", "")
        jp = _safe_join(root, jobs)
        if not jp or not os.path.isfile(jp):
            out.append({"root": root, "jobs": jobs, "error": "清单文件不存在：%s" % (jp or jobs), "rows": [], "par": 1})
            continue
        try:
            with open(jp, "r", encoding="utf-8", errors="replace") as fh:
                txt = fh.read()
        except OSError as e:
            out.append({"root": root, "jobs": jobs, "error": str(e), "rows": [], "par": 1})
            continue
        st_dir = _env_var(root, jobs, "QUEUE_STATE", "results/_queue")
        cur, done, failed = _read_state(st_dir)
        claims, verify = _read_claims(st_dir)
        par = _P.list_par(txt)
        rows = []
        for _, nm, _, raw in _P.parse_job_lines(txt):
            st = (
                "running" if nm in cur else
                ("done" if nm in done else
                 ("failed" if nm in failed else
                  ("verify" if nm in verify else "pending")))
            )
            row = {"name": nm, "status": st, "line": raw.strip()}
            if st == "running" and claims.get(nm, ("", ""))[0]:
                row["host"] = claims[nm][0]
            rows.append(row)
        out.append({
            "root": root, "jobs": jobs, "par": par, "rows": rows,
            "done": sorted(done), "failed": sorted(failed), "running": sorted(cur),
        })
    return {"ok": True, "items": out}


def op_queue_add(cfg, *, allow_shared=True, **_ctx):
    root, jobs, project = cfg["root"], cfg["jobs"], cfg["project"]
    new_items = list(cfg.get("items") or ())
    before = cfg.get("before")
    if cfg.get("restore") and not allow_shared:
        return _err(400, "Agent 主机上没有算力池共享清单，不支持 restore 写回")
    paths = _safe_list_paths(root, jobs)
    jp = paths[0] if paths else None
    if not jp or not os.path.isfile(jp):
        return _err(404, "清单文件不存在：%s" % (jp or jobs))
    with _ListLock(paths[1]):
        with open(jp, "r", encoding="utf-8", errors="replace") as fh:
            txt = fh.read()
        st_dir = _env_var(root, jobs, "QUEUE_STATE", "results/_queue")
        cur, done, failed, _cl, _vf = _locked_state(st_dir)
        parsed = _P.parse_job_lines(txt)
        existing = {nm for _, nm, _, _ in parsed} | cur
        have = {}
        for _, nm, _, raw in parsed:
            have.setdefault(nm, raw.strip())
        already = [it["name"] for it in new_items if cfg.get("same_ok") and have.get(it["name"]) == it["line"].strip()]
        dup = [it["name"] for it in new_items if it["name"] in existing and it["name"] not in already]
        if dup:
            return _err(409, "清单中已存在同名任务：%s" % "、".join(dup))
        new_items = [it for it in new_items if it["name"] not in already]
        raw_lines = txt.splitlines()
        ins_lines = [it["line"] for it in new_items]
        if not new_items:
            merged_lines = raw_lines
        elif cfg.get("restore"):
            pos = {}
            for idx, nm, _, _ in parsed:
                pos.setdefault(nm, idx)
            at, tail = {}, []
            for it in new_items:
                if it.get("before") in pos:
                    at.setdefault(pos[it["before"]], []).append(it["line"])
                else:
                    tail.append(it["line"])
            merged_lines = []
            for i, line in enumerate(raw_lines):
                merged_lines += at.get(i, []) + [line]
            merged_lines += tail
        elif before:
            hit_idx = None
            for idx, nm, _, _ in parsed:
                if nm == before:
                    hit_idx = idx
                    break
            if hit_idx is None:
                return _err(404, "找不到插前目标任务：%s" % before)
            if before in cur or before in done or before in failed:
                return _err(409, "任务 %s 已在运行或已结束，不能插在它前面" % before)
            merged_lines = raw_lines[:hit_idx] + ins_lines + raw_lines[hit_idx:]
        else:
            merged_lines = raw_lines + ins_lines
        merged_txt = "\n".join(merged_lines) + ("\n" if merged_lines else "")
        cyc = new_items and check_cycle(merged_txt, project, done, failed, cur)
        if cyc:
            return _err(400, "写入后依赖成环，已拒绝落盘：%s" % cyc)
        if new_items:
            _write_atomic(jp, merged_txt)
    return {
        "ok": True,
        "added": [it["name"] for it in new_items],
        "already": already,
        "total": len(_P.parse_job_lines(merged_txt)),
        "before": before,
    }


def _list_removable_marks(st_dir, targets, *, shared=False, keep_names=(), cur=()):
    """枚举目标任务在状态目录中可清理的残留标记文件名（仅 .rc / .a<N>.rc / .failed / .verify，绝不动 .done）。

    op_queue_rm（真删与 --dry-run）与 op_queue_retry 共用唯一实现（#871）。
    按完整任务名与队列类型区分归属：
    - .rc / .failed / .verify 严格按完整任务名精确匹配；
    - .a<N>.rc 仅在共享队列（shared=True 或状态目录存在 attempts.json）下生效，
      且其完整基名（去掉 .rc）不属于保留任务（keep_names）或正在运行任务（cur），
      避免清单中同时存在 train 与 train.a1 时误删 train.a1.rc。
    """
    tset = set(targets or ())
    if not tset or not st_dir or not os.path.isdir(st_dir):
        return []
    try:
        entries = os.listdir(st_dir)
    except OSError:
        return []
    is_shared = bool(shared) or ("attempts.json" in entries)
    protected = set(keep_names or ()) | set(cur or ())
    found = []
    for fn in sorted(entries):
        matched = False
        for ext in (".rc", ".failed", ".verify"):
            if fn.endswith(ext) and fn[:-len(ext)] in tset:
                found.append(fn)
                matched = True
                break
        if matched:
            continue
        if is_shared and fn.endswith(".rc"):
            base = fn[:-3]
            if base in protected:
                continue
            m = _ATTEMPT_RC_RE.match(fn)
            if m and m.group(1) in tset:
                found.append(fn)
    return found


def _remove_marks(st_dir, mark_files):
    """按安全顺序删除状态标记：先删 .rc / .a<N>.rc，后删 .failed / .verify（绝不动 .done）。"""
    rcs = [fn for fn in mark_files if fn.endswith(".rc")]
    others = [fn for fn in mark_files if not fn.endswith(".rc")]
    for fn in rcs + others:
        try:
            os.remove(os.path.join(st_dir, fn))
        except (FileNotFoundError, OSError):
            pass


def op_queue_rm(cfg, **_ctx):
    root, jobs = cfg["root"], cfg["jobs"]
    project = cfg.get("project") or ""
    names = list(dict.fromkeys(cfg.get("names") or ()))
    cascade_after = bool(cfg.get("cascade_after"))
    dry_run = bool(cfg.get("dry_run"))
    shared = bool(cfg.get("shared"))
    expect = cfg.get("expect")
    want = set(names)
    paths = _safe_list_paths(root, jobs)
    jp = paths[0] if paths else None
    if not jp or not os.path.isfile(jp):
        return _err(404, "清单文件不存在：%s" % (jp or jobs))
    with _ListLock(paths[1]):
        with open(jp, "r", encoding="utf-8", errors="replace") as fh:
            txt = fh.read()
        st_dir = _env_var(root, jobs, "QUEUE_STATE", "results/_queue")
        cur, done, _failed, _cl, _vf = _locked_state(st_dir)
        direct_busy = [n for n in names if n in cur]
        if direct_busy and not cascade_after:
            return _err(409, "任务正在运行中，禁止删除：%s" % "、".join(direct_busy))
        parsed = _P.parse_job_lines(txt)
        present = {nm for _, nm, _, _ in parsed}
        gone = []
        cascaded = []
        if expect is not None:
            if direct_busy:
                return _err(409, "任务正在运行中，禁止删除：%s" % "、".join(direct_busy))
            have = {}
            for _, nm, _, raw in parsed:
                have.setdefault(nm, raw.strip())
            gone = [n for n in names if n not in present]
            changed = [n for n in names if n in present and have[n] != (expect.get(n) or "").strip()]
            if changed:
                return _err(409, "源清单里这几行刚被改过，没有删：%s" % "、".join(changed))
            want = set(names) - set(gone)
            removed = [n for n in names if n not in gone]
        else:
            missing = [n for n in names if n not in present]
            if missing:
                return _err(404, "清单中找不到任务：%s" % "、".join(missing))
            downstream = _P.after_closure(parsed, project, want, done=done)
            if cascade_after:
                cascaded = downstream
                want = want | set(cascaded)
                removed = list(names) + [n for n in cascaded if n not in set(names)]
                cascade_busy = [n for n in cascaded if n in cur]
                if direct_busy or cascade_busy:
                    parts = []
                    if direct_busy:
                        parts.append("、".join(direct_busy))
                    if cascade_busy:
                        parts.append("级联展开命中：%s" % "、".join(cascade_busy))
                    return _err(409, "任务正在运行中，禁止删除（%s）" % "；".join(parts))
            else:
                if downstream:
                    return _err(
                        409,
                        "清单内仍有未完成任务通过 after= 依赖待删任务，禁止漏删下游：%s（如需一并移除失败任务及全部 after= 下游，请加 --cascade-after）"
                        % "、".join(downstream),
                    )
                removed = list(names)
        cleaned_marks = (
            _list_removable_marks(st_dir, want, shared=shared, keep_names=present - want, cur=cur)
            if expect is None else []
        )
        drop_idx = {idx for idx, nm, _, _ in parsed if nm in want}
        raw_lines = txt.splitlines()
        kept = [line for i, line in enumerate(raw_lines) if i not in drop_idx]
        new_txt = "\n".join(kept) + ("\n" if kept else "")
        if not dry_run:
            _write_atomic(jp, new_txt)
            if cleaned_marks:
                _remove_marks(st_dir, cleaned_marks)
    return {
        "ok": True,
        "dry_run": dry_run,
        "removed": removed,
        "cascaded": cascaded,
        "cleaned_marks": cleaned_marks,
        "gone": gone,
        "remaining": len(_P.parse_job_lines(new_txt)),
    }


def op_queue_retry(cfg, **_ctx):
    root, jobs, project = cfg["root"], cfg["jobs"], cfg["project"]
    names = list(cfg.get("names") or ())
    all_failed = bool(cfg.get("all_failed"))
    force = bool(cfg.get("force"))
    shared = bool(cfg.get("shared"))
    alive = set(cfg.get("alive") or ())
    paths = _safe_list_paths(root, jobs)
    jp = paths[0] if paths else None
    if not jp or not os.path.isfile(jp):
        return _err(404, "清单文件不存在：%s" % (jp or jobs))
    with _ListLock(paths[1]):
        with open(jp, "r", encoding="utf-8", errors="replace") as fh:
            txt = fh.read()
        st_dir = _env_var(root, jobs, "QUEUE_STATE", "results/_queue")
        cur, done, failed, claims, verify = _locked_state(st_dir)
        parsed = _P.parse_job_lines(txt)
        present_order = list(dict.fromkeys(nm for _, nm, _, _ in parsed))
        present = set(present_order)
        forced = []
        if all_failed:
            targets = [nm for nm in present_order if nm in failed and nm not in cur and nm not in done]
            if not targets:
                return {"ok": True, "retried": [], "all_failed": True, "forced": []}
        else:
            missing = [n for n in names if n not in present]
            if missing:
                return _err(404, "清单中找不到任务：%s" % "、".join(missing))
            busy = [n for n in names if n in cur]
            if busy and not force:
                held = [
                    "%s（主机 %s）" % (n, claims[n][0])
                    for n in busy
                    if claims.get(n, ("", ""))[1] or (shared and claims.get(n, ("", ""))[0])
                ]
                tip = "；共享清单的行所在主机失联、确认那台不在跑了，可加 --force 收回：%s" % "、".join(held) if held else ""
                return _err(409, "任务正在运行中，禁止重跑：%s%s" % ("、".join(busy), tip))
            not_claim = [n for n in busy if not (claims.get(n, ("", ""))[1] or (shared and claims.get(n, ("", ""))[0]))]
            if not_claim:
                return _err(409, "--force 只用于共享清单里所在主机失联的行，这些行不是共享认领的：%s" % "、".join(not_claim))
            live = ["%s（主机 %s）" % (n, claims[n][0]) for n in busy if claims[n][0] in alive]
            if live:
                return _err(409, "所在主机还在线，这些行可能还在跑，不能 --force：%s；要停先用 labmon queue kill" % "、".join(live))
            already_done = [n for n in names if n in done]
            if already_done:
                return _err(409, "任务已完成（.done），不能用 queue retry 重跑：%s" % "、".join(already_done))
            not_failed = [n for n in names if n not in failed and n not in verify and n not in busy]
            if not_failed:
                return _err(409, "任务不在失败或待核验状态（缺少 .failed / .verify）：%s" % "、".join(not_failed))
            targets = names
            forced = [{"name": n, "host": claims[n][0], "attempt": claims[n][1]} for n in busy]
            for f in forced:
                try:
                    with open(os.path.join(st_dir, "%s.%s.rc" % (f["name"], f["attempt"])), "r", encoding="utf-8", errors="replace") as rfh:
                        f["rc"] = rfh.read().strip()
                except OSError:
                    pass
        new_failed = failed - set(targets)
        cur_after = cur - {f["name"] for f in forced}
        cyc = check_cycle(txt, project, done, new_failed, cur_after)
        if cyc:
            return _err(400, "恢复待跑后依赖成环，已拒绝重跑：%s" % cyc)
        if forced:
            cf = os.path.join(st_dir, "current")
            gone = {f["name"] for f in forced}
            with open(cf, "r", encoding="utf-8", errors="replace") as cfh:
                keep = [line for line in cfh.read().splitlines() if line.split() and line.split()[0] not in gone]
            if keep:
                _write_atomic(cf, "\n".join(keep) + "\n")
            else:
                try:
                    os.remove(cf)
                except FileNotFoundError:
                    pass
        _remove_marks(
            st_dir,
            _list_removable_marks(st_dir, targets, shared=shared, keep_names=present - set(targets), cur=cur_after),
        )
        st0 = os.stat(jp)
        os.utime(jp, None)
        if os.stat(jp).st_mtime_ns == st0.st_mtime_ns:
            os.utime(jp, ns=(st0.st_atime_ns, st0.st_mtime_ns + 1000000000))
    return {"ok": True, "retried": targets, "all_failed": all_failed, "forced": forced}


def op_queue_extract(cfg, *, allow_shared=True, **_ctx):
    root, jobs = cfg["root"], cfg["jobs"]
    names = list(cfg.get("names") or ())
    if cfg.get("cut") and not allow_shared:
        return _err(400, "Agent 主机上没有算力池共享清单，不支持剪行")
    paths = _safe_list_paths(root, jobs)
    jp = paths[0] if paths else None
    if not jp or not os.path.isfile(jp):
        return _err(404, "源清单文件不存在：%s" % (jp or jobs))
    with _ListLock(paths[1]):
        with open(jp, "r", encoding="utf-8", errors="replace") as fh:
            txt = fh.read()
        st_dir = _env_var(root, jobs, "QUEUE_STATE", "results/_queue")
        cur, done, failed, _cl, verify = _locked_state(st_dir)
        busy = [n for n in names if n in cur]
        if busy:
            return _err(409, "源任务正在运行中，禁止挪行：%s" % "、".join(busy))
        ended = [n for n in names if n in done or n in failed]
        if ended:
            return _err(409, "源任务已结束（.done/.failed），不能挪行：%s" % "、".join(ended))
        unsure = [n for n in names if n in verify]
        if unsure:
            return _err(409, "源任务待核验（.verify，上次中断、结果未知），先核对输出再 queue retry，不能挪行：%s" % "、".join(unsure))
        parsed = _P.parse_job_lines(txt)
        by_name = {}
        for _, nm, _, raw in parsed:
            by_name.setdefault(nm, raw.strip())
        missing = [n for n in names if n not in by_name]
        if missing:
            return _err(404, "源清单中找不到任务：%s" % "、".join(missing))
        lines = [by_name[n] for n in names]
        d_done, d_failed, d_pending = _collect_disk_deps(
            cfg.get("project") or "", root, jobs, parsed, cur, done, failed, cfg.get("peer_queues"),
        )
        want = set(names)
        drop_idx = {idx for idx, nm, _, _ in parsed if nm in want}
        anchors = {
            nm: next((n2 for i2, n2, _, _ in parsed if i2 > idx and n2 not in want), None)
            for idx, nm, _, _ in parsed if nm in want
        }
        if cfg.get("cut"):
            if cfg.get("expect") is not None and lines != cfg["expect"]:
                return _err(409, "源清单里这几行刚被改过，没有挪：请重试")
            kept = [line for i, line in enumerate(txt.splitlines()) if i not in drop_idx]
            _write_atomic(jp, "\n".join(kept) + ("\n" if kept else ""))
    return {
        "ok": True,
        "lines": lines,
        "anchors": anchors,
        "done": sorted(done),
        "failed": sorted(failed),
        "disk_done": [list(x) for x in sorted(d_done)],
        "disk_failed": [list(x) for x in sorted(d_failed)],
        "disk_pending": [list(x) for x in sorted(d_pending)],
    }


def op_queue_reorder(cfg, **_ctx):
    root, jobs, project = cfg["root"], cfg["jobs"], cfg.get("project", "")
    names = list(cfg.get("names") or ())
    before = cfg.get("before")
    want = set(names)
    paths = _safe_list_paths(root, jobs)
    jp = paths[0] if paths else None
    if not jp or not os.path.isfile(jp):
        return _err(404, "清单文件不存在：%s" % (jp or jobs))
    with _ListLock(paths[1]):
        with open(jp, "r", encoding="utf-8", errors="replace") as fh:
            txt = fh.read()
        st_dir = _env_var(root, jobs, "QUEUE_STATE", "results/_queue")
        cur, done, failed, _cl, _vf = _locked_state(st_dir)
        busy = [n for n in names if n in cur]
        if busy:
            return _err(409, "任务正在运行中，禁止重排：%s" % "、".join(busy))
        ended = [n for n in names if n in done or n in failed]
        if ended:
            return _err(409, "任务已结束（.done/.failed），不能重排：%s" % "、".join(ended))
        parsed = _P.parse_job_lines(txt)
        first_row = {}
        for idx, nm, cmd, raw in parsed:
            first_row.setdefault(nm, (idx, cmd, raw))
        missing = [n for n in names if n not in first_row]
        if missing:
            return _err(404, "清单中找不到任务：%s" % "、".join(missing))
        before_idx = None
        if before:
            if before in want:
                return _err(400, "插前目标 %s 不能与被重排任务同名" % before)
            if before not in first_row:
                return _err(404, "找不到插前目标任务：%s" % before)
            if before in cur or before in done or before in failed:
                return _err(409, "任务 %s 已在运行或已结束，不能插在它前面" % before)
            before_idx = first_row[before][0]
            d_done, d_failed, d_pending = _collect_disk_deps(
                project, root, jobs, parsed, cur, done, failed, cfg.get("peer_queues"),
            )
            dep_idx = _P.merge_dep_state(
                cfg.get("board_done"), cfg.get("board_failed"), cfg.get("board_pending"),
                d_done, d_failed, d_pending,
            )
            dep_blocked = []
            for n in names:
                for dp, dn, anyok in dep_keys_full(first_row[n][1], project):
                    st = dep_idx.get((dp, dn))
                    satisfied = (st == "done") or (anyok and st == "failed")
                    if not satisfied:
                        dep_blocked.append(n)
                        break
            if dep_blocked:
                return _err(
                    400,
                    "被重排任务 %s 带有未完成的 after=/afterany= 依赖，禁止使用 --before 插到 %s 前面（防止逆序阻塞或成环）"
                    % ("、".join(dep_blocked), before),
                )
        move_idx = {idx for idx, nm, _, _ in parsed if nm in want}
        raw_lines = txt.splitlines()
        kept = [(i, line) for i, line in enumerate(raw_lines) if i not in move_idx]
        moved_lines = [first_row[n][2] for n in names]
        if before_idx is not None:
            ins_pos = next(pos for pos, (i, _) in enumerate(kept) if i == before_idx)
            new_lines = [line for _, line in kept[:ins_pos]] + moved_lines + [line for _, line in kept[ins_pos:]]
        else:
            new_lines = [line for _, line in kept] + moved_lines
        changed = (new_lines != raw_lines)
        if changed:
            new_txt = "\n".join(new_lines) + ("\n" if new_lines else "")
            cyc = check_cycle(new_txt, project, done, failed, cur)
            if cyc:
                return _err(400, "重排后依赖成环或窗口死锁，已拒绝落盘：%s" % cyc)
            _write_atomic(jp, new_txt)
    return {
        "ok": True,
        "reordered": names,
        "changed": changed,
        "total": len(_P.parse_job_lines("\n".join(new_lines))),
    }


def op_queue_par(cfg, **_ctx):
    root, jobs, project, par = cfg["root"], cfg["jobs"], cfg["project"], int(cfg["par"])
    paths = _safe_list_paths(root, jobs)
    jp = paths[0] if paths else None
    if not jp or not os.path.isfile(jp):
        return _err(404, "清单文件不存在：%s" % (jp or jobs))
    with _ListLock(paths[1]):
        with open(jp, "r", encoding="utf-8", errors="replace") as fh:
            txt = fh.read()
        old_par = _P.list_par(txt)
        new_txt = rewrite_par_header(txt, par)
        st_dir = _env_var(root, jobs, "QUEUE_STATE", "results/_queue")
        cur, done, failed, _cl, _vf = _locked_state(st_dir)
        cyc = check_cycle(new_txt, project, done, failed, cur)
        if cyc:
            return _err(400, "调整并行数后依赖成环或窗口死锁，已拒绝落盘：%s" % cyc)
        _write_atomic(jp, new_txt)
    return {"ok": True, "old_par": old_par, "par": par}


def op_queue_read_env(cfg, **_ctx):
    root, jobs = cfg["root"], cfg["jobs"]
    env_rel = re.sub(r"\.txt$", ".env", jobs)
    ep = _safe_join(root, env_rel)
    if not ep or not os.path.isfile(ep):
        return {"ok": True, "exists": False, "text": ""}
    try:
        with open(ep, "r", encoding="utf-8", errors="replace") as fh:
            txt = fh.read()
    except OSError as e:
        return _err(502, "读取源 .env 失败：%s" % e)
    return {"ok": True, "exists": True, "text": txt}


def op_queue_new(cfg, **_ctx):
    root, jobs = cfg["root"], cfg["jobs"]
    jobs_text, env_text = cfg.get("jobs_text", ""), cfg.get("env_text", "")
    data_root = cfg.get("data_root")
    user_root_prefix = cfg.get("user_root_prefix")
    user_fence = cfg.get("user_fence")
    user_fence_child = bool(cfg.get("user_fence_child"))
    ext_runs = cfg.get("external_runs")
    if not os.path.isdir(os.path.expanduser(root)):
        return _err(404, "清单目录不存在：%s（请先确认项目目录已初始化）" % root)
    real_root = os.path.realpath(os.path.expanduser(root))
    bad_root = _P.sensitive_root_reason(real_root)
    if bad_root:
        return _err(400, bad_root)
    if isinstance(user_fence, str) and user_fence.strip():
        if not _P.user_fence_inside(root, user_fence, require_child=user_fence_child):
            rf = os.path.realpath(os.path.expanduser(user_fence.strip()))
            return _err(403, "清单目录真实路径越出你的受控用户目录 %s（请检查是否存在指向他人目录的符号链接）" % rf)
    if data_root:
        if not _P.standalone_root_inside(root, data_root, user_root_prefix=user_root_prefix, resolve=True):
            dr_disp = os.path.expanduser(data_root).rstrip("/\\")
            return _err(
                400,
                "独立主机须在 %s/projects/<项目>/（公共独立机普通用户在 %s/users/<账号>/projects/<项目>/）下创建清单，避免污染原代码仓库（如确需原地运行，可开启 allow_outside_root）"
                % (dr_disp, dr_disp),
            )
    final_state, final_logs = None, None
    if isinstance(ext_runs, dict) and ext_runs.get("data_root"):
        dr_exp = os.path.expanduser(ext_runs["data_root"])
        inside_proj = _P.standalone_root_inside(root, dr_exp, user_root_prefix=user_root_prefix, resolve=True)
        if inside_proj:
            env_text = ext_runs.get("fallback_env_text", env_text)
            final_state = ext_runs.get("fallback_state")
            final_logs = ext_runs.get("fallback_logs")
        else:
            run_base = os.path.join(dr_exp, "runs", ext_runs["project"], ext_runs["slug"])
            env_text, final_state, final_logs = _P.rewrite_queue_env(
                env_text,
                os.path.join(run_base, "state"),
                os.path.join(run_base, "logs"),
            )
    jpaths = _safe_list_paths(root, jobs)
    epaths = _safe_list_paths(root, re.sub(r"\.txt$", ".env", jobs))
    if not jpaths or not epaths:
        return _err(400, "清单路径非法")
    jp, jlock, jlogical = jpaths
    ep, _, elogical = epaths
    parent = os.path.dirname(jlogical)
    if parent and not os.path.isdir(parent):
        os.makedirs(parent, exist_ok=True)
    with _ListLock(jlock):
        if os.path.exists(jp) or os.path.lexists(jlogical):
            return _err(409, "清单文件已存在，禁止覆盖：%s" % jp)
        if os.path.exists(ep) or os.path.lexists(elogical):
            return _err(409, "配套 .env 文件已存在，禁止覆盖：%s" % ep)
        _write_atomic(ep, env_text)
        _write_atomic(jp, jobs_text)
    out = {"ok": True, "jobs_path": jp, "env_path": ep}
    if final_state:
        out["queue_state"] = final_state
    if final_logs:
        out["queue_logs"] = final_logs
    return out


def op_queue_rollback_new(cfg, **_ctx):
    root, jobs = cfg["root"], cfg["jobs"]
    for rel in (jobs, re.sub(r"\.txt$", ".env", jobs)):
        target = _safe_join(root, rel)
        if target and os.path.isfile(target):
            try:
                os.unlink(target)
            except OSError:
                pass
    return {"ok": True}


def op_queue_kill(cfg, *, default_host=None, default_worker_home=None, **_ctx):
    wh_raw = cfg.get("worker_home") or default_worker_home or ""
    wh = os.path.expanduser(str(wh_raw)) if wh_raw else ""
    host = str(default_host or cfg.get("host") or "")
    req = cfg.get("req") if isinstance(cfg.get("req"), dict) else {}
    if not wh or not host:
        return _err(409, "缺少目标主机的 worker_home 或主机 id")
    hdir = os.path.join(wh, "hosts", host)
    os.makedirs(hdir, exist_ok=True)
    kp = os.path.join(hdir, "kills.json")
    with _ListLock(kp + ".lock", strict=False):
        cur = []
        if os.path.exists(kp):
            try:
                with open(kp, "r", encoding="utf-8") as fh:
                    raw = json.loads(fh.read() or "[]")
                if isinstance(raw, list):
                    cur = raw
            except (OSError, ValueError):
                cur = []
        key = (req.get("project"), req.get("name"), req.get("pid"))
        dup = any(isinstance(x, dict) and (x.get("project"), x.get("name"), x.get("pid")) == key for x in cur)
        if not dup:
            cur.append(req)
            _write_atomic(kp, json.dumps(cur, ensure_ascii=False))
    return {"ok": True, "dedup": dup, "path": kp}


def op_job_log(cfg, *, default_data_root=None, **_ctx):
    root = cfg.get("root", "")
    jobs = cfg.get("jobs", "")
    job = str(cfg.get("job") or "").strip()
    if not job or job in (".", "..") or _P.NAME_RE.search(job):
        return _err(400, "任务名非法")
    lines_n = max(1, min(int(cfg.get("lines") or 200), 1000))
    max_bytes = max(1024, min(int(cfg.get("max_bytes") or JOB_LOG_MAX_BYTES), JOB_LOG_MAX_BYTES))
    root_real = os.path.realpath(os.path.expanduser(root))
    jp = _safe_join(root_real, jobs)
    if not jp or not os.path.isfile(jp):
        return _err(404, "清单文件不存在：%s" % jobs)

    allowed_jobs = set()
    try:
        with open(jp, "r", encoding="utf-8", errors="replace") as jfh:
            for _, nm, _, _ in _P.parse_job_lines(jfh.read()):
                allowed_jobs.add(nm)
    except OSError:
        pass

    eff_dr = cfg.get("data_root") or default_data_root
    ext_run_real = None
    ext_run_rel = cfg.get("ext_run_rel")
    if eff_dr and ext_run_rel:
        rel_parts = [x for x in str(ext_run_rel).replace("\\", "/").split("/") if x and x != "."]
        if rel_parts and ".." not in rel_parts and rel_parts[0] == "runs" and len(rel_parts) >= 3:
            runs_base = os.path.realpath(os.path.join(_expand(eff_dr), "runs"))
            cand_run = os.path.realpath(os.path.join(_expand(eff_dr), *rel_parts))
            try:
                if cand_run != runs_base and os.path.commonpath((runs_base, cand_run)) == runs_base:
                    ext_run_real = cand_run
            except ValueError:
                pass

    def _dir_allowed(d):
        try:
            if os.path.commonpath((root_real, d)) == root_real:
                return True
        except ValueError:
            pass
        if ext_run_real:
            try:
                if d != ext_run_real and os.path.commonpath((ext_run_real, d)) == ext_run_real:
                    return True
            except ValueError:
                pass
        return False

    st_dir = os.path.realpath(_env_var(root_real, jobs, "QUEUE_STATE", "results/_queue"))
    if _dir_allowed(st_dir) and os.path.isdir(st_dir):
        cur_j, done_j, fail_j = _read_state(st_dir)
        allowed_jobs |= cur_j | done_j | fail_j
    if job not in allowed_jobs:
        return _err(403, "任务 %s 不属于清单 %s，拒绝读取日志" % (job, jobs))

    logs_dir = os.path.realpath(_env_var(root_real, jobs, "QUEUE_LOGS", "results/_logs"))
    if not _dir_allowed(logs_dir):
        return _err(403, "QUEUE_LOGS 越出队列目录边界")
    lf = os.path.realpath(os.path.join(logs_dir, job + ".log"))
    try:
        if os.path.commonpath((logs_dir, lf)) != logs_dir:
            return _err(403, "日志文件路径越界")
    except ValueError:
        return _err(403, "日志文件路径越界")
    if not os.path.isfile(lf):
        return _err(404, "任务日志不存在：%s.log" % job)

    with open(lf, "rb") as fh:
        fh.seek(0, 2)
        sz = fh.tell()
        fh.seek(max(0, sz - max_bytes))
        raw = fh.read().decode("utf-8", "replace")
    if sz > max_bytes and "\n" in raw:
        raw = raw.split("\n", 1)[1]
    ls = raw.splitlines()[-lines_n:]
    return {"ok": True, "path": lf, "size": sz, "truncated": sz > max_bytes, "lines": ls}


OPS = {
    "queue_ls": op_queue_ls,
    "queue_add": op_queue_add,
    "queue_rm": op_queue_rm,
    "queue_retry": op_queue_retry,
    "queue_extract": op_queue_extract,
    "queue_reorder": op_queue_reorder,
    "queue_par": op_queue_par,
    "queue_read_env": op_queue_read_env,
    "queue_new": op_queue_new,
    "queue_rollback_new": op_queue_rollback_new,
    "queue_kill": op_queue_kill,
    "job_log": op_job_log,
}

OPS_NAMES = frozenset(OPS.keys())


def run_op(op, cfg, *, allow_shared=True, default_host=None, default_worker_home=None, default_data_root=None):
    """唯一远端队列操作统一分发入口（SSH 通道与 Agent 通道共用）。"""
    fn = OPS.get(op)
    if fn is None:
        return _err(400, "不支持的远端队列操作：%s" % op)
    try:
        return fn(
            cfg or {},
            allow_shared=allow_shared,
            default_host=default_host,
            default_worker_home=default_worker_home,
            default_data_root=default_data_root,
        )
    except _OpError as e:
        return _err(e.code, e.error)

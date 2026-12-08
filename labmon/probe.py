"""labmon 探针：在被监控的主机上运行（经 ssh 送入标准输入，或本机直接运行），向标准输出打印一行 JSON。

只读：不改队列、不碰任何进程。只用标准库，兼容 Python 3.8（服务器镜像常只有系统自带的 python3）。
参数是一个 base64 编码的 JSON 规格（由 collect.py 按配置生成）：

    {"mounts": ["/data", "/tmp"],
     "checks": [{"id": "keepalive", "if": "test -x ka.sh", "cmd": "ka.sh running", "detail": ["tail -n1 ka.log"]}],
     "queues": [{"id": "q1", "type": "gpu_queue", "root": "/data/proj/code", "jobs": "jobs/q1.txt", ...}]}

新增队列类型：写一个 `queue_<type>(spec) -> dict` 函数并登记到 QUEUE_ADAPTERS，
返回的原始数据由本机 collect.py 里同名类型的解析函数转成统一的任务结构。
"""
import base64
import datetime
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time


def _hostname():
    if hasattr(os, "uname"):
        return os.uname().nodename
    return socket.gethostname()


_TS_RE = re.compile(r"^(\d{4})-(\d\d)-(\d\d)[ T](\d\d):(\d\d)(?::(\d\d))?(?:\.(\d+))?(?:([Zz])|([+-])(\d\d):?(\d\d))?$")
_QLOG_TS_RE = re.compile(r"(\d{4}-\d\d-\d\d[ T]\d\d:\d\d:\d\d(?:[Zz]|[+-]\d\d:?\d\d)?) ")
_NAIVE_QLOG_RE = re.compile(r"^(\d{4})-(\d\d)-(\d\d)([ T])(\d\d):(\d\d):(\d\d)( )")
_EPOCH_TOK_RE = re.compile(r"^t(\d{9,12})$")


def _local_tz_offset(t=None):
    """本机当前 UTC 偏移秒数（带符号，如 UTC-5 为 -18000、UTC+8 为 28800；探针不 import 本包，与 worker.pure.local_tz_offset 同口径）。"""
    ts = time.time() if t is None else float(t)
    dt = datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).astimezone()
    off = dt.utcoffset()
    return int(round(off.total_seconds())) if off is not None else 0


def _fmt_offset(sec):
    sign = "+" if sec >= 0 else "-"
    hh, rem = divmod(abs(sec), 3600)
    return "%s%02d:%02d" % (sign, hh, rem // 60)


def _attach_local_tz(line):
    """给旧版无时区偏移的 queue.log 行补上该历史时刻对应的本机时区偏移（按发生日期套用本地夏令时规则，#843）；
    已带明确偏移（Z/±HH:MM/±HHMM）或非时间戳行原样返回。"""
    m = _NAIVE_QLOG_RE.match(line)
    if not m:
        return line
    y, mo, d, sep, hh, mm, ss, sp = m.groups()
    try:
        dt = datetime.datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss)).astimezone()
        off = dt.utcoffset()
        if off is None:
            return line
        sec = int(round(off.total_seconds()))
    except (ValueError, OverflowError, OSError):
        return line
    return "%s-%s-%s%s%s:%s:%s%s%s%s" % (y, mo, d, sep, hh, mm, ss, _fmt_offset(sec), sp, line[m.end():])


def _parse_epoch_tok(tok):
    """解析 current 行尾部的 `t<整型秒>` → float epoch 秒；不匹配返回 None。"""
    m = _EPOCH_TOK_RE.match(tok or "")
    return float(int(m.group(1))) if m else None


def _parse_ts(s):
    """解析 queue.log / current 中的时间戳（兼容带时区偏移 ISO 8601 与旧版 naive 本机时间）为 epoch 秒；认不出返回 None。"""
    m = _TS_RE.match((s or "").strip())
    if not m:
        return None
    y, mo, d, hh, mm, ss, frac, z, sign, oh, om = m.groups()
    us = int(frac[:6].ljust(6, "0")) if frac else 0
    tz = None
    if z:
        tz = datetime.timezone.utc
    elif sign:
        off_h, off_m = int(oh), int(om)
        if off_h > 23 or off_m > 59:
            return None
        off_s = off_h * 3600 + off_m * 60
        tz = datetime.timezone(datetime.timedelta(seconds=-off_s if sign == "-" else off_s))
    try:
        return datetime.datetime(int(y), int(mo), int(d), int(hh), int(mm), int(ss or 0), us, tzinfo=tz).timestamp()
    except (ValueError, OverflowError, OSError):
        return None


OUT = {"t": time.time(), "tz_offset": _local_tz_offset(), "host": _hostname(), "errors": []}
START_RE = re.compile(r"===== .* 开始（")   # 任务日志里每次开跑的分隔行（worker 的 START_RE，同一条；本文件不 import worker）


def _no_window_kwargs():
    """Windows 下静默拉起子进程，避免桌面会话弹出控制台黑框（独立单文件薄辅助）。"""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


def sh(cmd, timeout=20):
    """运行 shell 命令，返回 (退出码, 标准输出)；出错记入 errors。"""
    try:
        r = subprocess.run(cmd, shell=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=timeout, universal_newlines=True, encoding="utf-8", errors="replace",
                           **_no_window_kwargs())
        return r.returncode, r.stdout
    except Exception as e:  # noqa: BLE001
        OUT["errors"].append("%s: %s" % (cmd.split()[0] if cmd.split() else cmd, e))
        return None, ""


def read(path, default=None):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except (OSError, UnicodeDecodeError):
        return default


def num(x):
    return float(x) if re.match(r"^[0-9.]+$", x or "") else None


# ---------------- 硬件 ----------------
def gpus():
    rc, txt = sh("nvidia-smi --query-gpu=index,name,utilization.gpu,memory.used,memory.total,temperature.gpu,"
                 "power.draw,power.limit --format=csv,noheader,nounits")
    out = []
    for line in txt.splitlines():
        p = [x.strip() for x in line.split(",")]
        if len(p) == 8:
            out.append({"index": int(p[0]), "name": p[1], "util": num(p[2]), "mem_used": num(p[3]),
                        "mem_total": num(p[4]), "temp": num(p[5]), "power": num(p[6]), "power_limit": num(p[7])})
    procs = []
    if out:
        _, txt = sh("nvidia-smi --query-compute-apps=pid,used_memory --format=csv,noheader,nounits")
        for line in txt.splitlines():
            p = [x.strip() for x in line.split(",")]
            if len(p) == 2 and p[0].isdigit():
                args = read("/proc/%s/cmdline" % p[0], "") or ""
                procs.append({"pid": int(p[0]), "mem": num(p[1]), "cmd": args.replace("\0", " ")[:200]})
    return out, procs


def cgroup():
    """容器的 CPU 累计时间、配额与内存（cgroup v1 / v2）；不在 Linux 时返回空。"""
    cg = {}
    u = read("/sys/fs/cgroup/cpuacct/cpuacct.usage")
    if u is not None:
        cg["cpu_usage_ns"] = int(u)
        q, per = read("/sys/fs/cgroup/cpu/cpu.cfs_quota_us"), read("/sys/fs/cgroup/cpu/cpu.cfs_period_us")
        if q and per and int(q) > 0:
            cg["cpu_quota"] = int(q) / int(per)
        cg["mem_used"] = int(read("/sys/fs/cgroup/memory/memory.usage_in_bytes", "0"))
        lim = int(read("/sys/fs/cgroup/memory/memory.limit_in_bytes", "0"))
        cg["mem_limit"] = lim if lim < 1 << 60 else None
        st = dict(l.split() for l in (read("/sys/fs/cgroup/memory/memory.stat", "") or "").splitlines()
                  if len(l.split()) == 2)
        cg["mem_rss"] = int(st.get("total_rss", st.get("rss", 0)))
    elif os.path.exists("/sys/fs/cgroup/cpu.stat"):
        st = dict(l.split() for l in (read("/sys/fs/cgroup/cpu.stat", "") or "").splitlines() if len(l.split()) == 2)
        if "usage_usec" in st:
            cg["cpu_usage_ns"] = int(st["usage_usec"]) * 1000
        m = (read("/sys/fs/cgroup/cpu.max", "") or "").split()
        if len(m) == 2 and m[0] != "max":
            cg["cpu_quota"] = int(m[0]) / int(m[1])
        cg["mem_used"] = int(read("/sys/fs/cgroup/memory.current", "0") or 0)
        mx = read("/sys/fs/cgroup/memory.max", "max")
        cg["mem_limit"] = int(mx) if mx and mx.isdigit() else None
        st = dict(l.split() for l in (read("/sys/fs/cgroup/memory.stat", "") or "").splitlines() if len(l.split()) == 2)
        cg["mem_rss"] = int(st.get("anon", 0)) or None
    if cg and not cg.get("cpu_quota"):
        cg["cpu_quota"] = float(os.cpu_count() or 1)
    return cg


def mounts(paths):
    out = {}
    for m in paths:
        try:
            if hasattr(os, "statvfs"):
                s = os.statvfs(m)
                out[m] = {"total": s.f_blocks * s.f_frsize, "avail": s.f_bavail * s.f_frsize,
                          "used": (s.f_blocks - s.f_bfree) * s.f_frsize}
            else:
                du = shutil.disk_usage(m)
                out[m] = {"total": du.total, "avail": du.free, "used": du.used}
        except OSError as e:
            OUT["errors"].append("statvfs %s: %s" % (m, e))
    return out


def checks(entries):
    """自定义检查：`if` 不成立记 na；`cmd` 退出码 0 记 ok，否则 fail；`detail` 各取输出最后一行。"""
    out = []
    for c in entries:
        r = {"id": c["id"]}
        if c.get("if") and sh(c["if"])[0] != 0:
            r["state"] = "na"
        else:
            rc, txt = sh(c["cmd"], c.get("timeout", 20))
            r["state"] = "ok" if rc == 0 else "fail"
            r["out"] = (txt.strip().splitlines() or [""])[-1][:300]
            r["detail"] = [((sh(d)[1].strip().splitlines() or [""])[-1])[:300] for d in c.get("detail", [])]
        out.append(r)
    return out


# ---------------- 队列适配器 ----------------
TAIL_BYTES = 32768
PROG_TAIL_MAX_BYTES = 262144   # 进度行被高频 \r 进度条刷出 32 KiB 窗口时的单次封顶回溯字节数（256 KiB）


def _tail(path, nbytes=TAIL_BYTES):
    """文件末尾 nbytes 字节的文字；从中间读起时丢掉开头那半行（按首个 \\r 或 \\n 切，兼容连续 \\r 进度条）。"""
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            n = f.tell()
            f.seek(max(0, n - nbytes))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return ""
    return re.split(r"[\r\n]", text, maxsplit=1)[-1] if n > nbytes else text


def _attempt_lines(raw_text):
    """把日志尾部文本按 \\r/\\n 拆行，只看最新一次开跑分隔行（START_RE）之后的非空行并逐字去重（只留第一次，与 worker 的 log_tail 同一口径）。
    常规 32 KiB 窗口与 256 KiB 回溯窗口共用此唯一实现；返回 (去重后的行列表, 是否命中 START_RE)。"""
    lines = [line.rstrip() for line in raw_text.replace("\r", "\n").splitlines() if line.strip()]
    k = max((i for i, line in enumerate(lines) if START_RE.match(line)), default=-1)
    seen = set()
    return [line for line in lines[k + 1:] if not (line in seen or seen.add(line))], k >= 0


def _pick_progress(lines, prog_re):
    """从本次运行去重后的日志行里取最后一条命中 prog_re 的进度行（最多 300 字），未命中返回 None。"""
    prog = [line for line in lines if prog_re.search(line)]
    return prog[-1][-300:] if prog else None


def _tree_stopped(pid):
    """pid 及其子孙进程里是否有被 SIGSTOP 挂起的（/proc/<pid>/stat 状态为 T）。没有 /proc 时返回 None。"""
    if not pid or not os.path.isdir("/proc"):
        return None
    kids, state = {}, {}
    for d in os.listdir("/proc"):
        if not d.isdigit():
            continue
        try:
            with open("/proc/%s/stat" % d) as f:
                s = f.read()
            rest = s[s.rfind(")") + 2:].split()
            state[int(d)] = rest[0]
            kids.setdefault(int(rest[1]), []).append(int(d))
        except (OSError, IndexError, ValueError):
            pass
    stack, seen = [pid], set()
    while stack:
        p = stack.pop()
        if p in seen:
            continue
        seen.add(p)
        if state.get(p) == "T":
            return True
        stack.extend(kids.get(p, []))
    return False


def _win_osutil():
    """原生 Windows 上按需复用同级 worker/osutil.py 的进程存活与命令行查询，不另写第二份 Win32 ctypes。"""
    if os.name != "nt":
        return None
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        if os.path.isfile(os.path.join(here, "worker", "osutil.py")):
            if here not in sys.path:
                sys.path.insert(0, here)
            from worker import osutil as _wos
            return _wos
    except Exception:  # noqa: BLE001
        return None
    return None


def _pid_alive(pid, match=None):
    if not pid:
        return False
    if os.name == "nt":
        wos = _win_osutil()
        alive = wos.is_pid_alive(pid) if wos is not None else _ps_alive(pid)
        if not alive:
            return False
        if match:
            args = wos.win_cmdline(pid) if (wos is not None and hasattr(wos, "win_cmdline")) else ""
            return match in (args or "")
        return True
    if not os.path.exists("/proc/%d" % pid) and not _ps_alive(pid):
        return False
    if match:
        args = read("/proc/%d/cmdline" % pid, None)
        if args is None:
            args = sh("ps -p %d -o args=" % pid)[1]
        return match in (args or "")
    return True


def _ps_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:         # 进程在，但属于别的用户
        return True
    except (OSError, SystemError):
        return False


def _fs_skew(qlog):
    """队列状态所在盘与本机的时钟差（秒，正数表示盘的时间偏快）。queue.log 每行开头是 worker 写的时间
    （新版带明确时区偏移，旧版为本机时间），文件修改时间却是盘（NFS 服务器）的时间，两者都对应最后一次追加，相减即偏差。差不到 5 秒当作没有。"""
    try:
        mt = os.path.getmtime(qlog)
    except OSError:
        return 0.0
    tail = [l for l in _tail(qlog, 4000).splitlines() if l.strip()]
    m = _QLOG_TS_RE.match(tail[-1]) if tail else None
    if not m:
        return 0.0
    t_log = _parse_ts(m.group(1))
    if t_log is None:
        return 0.0
    sk = mt - t_log
    return sk if 5 < abs(sk) < 86400 else 0.0


def queue_gpu_queue(q):
    """文件标记式队列（labmon worker，或 A1 原来的 scripts/gpu_queue.sh）：

    - 清单 `<root>/<jobs>`：每行 `名称|命令`，# 开头为注释；行内 `est_min=N` 为估时（分钟）；
    - 清单旁同名 .env 里的 QUEUE_STATE / QUEUE_LOGS 给出状态目录与日志目录（相对 root）；
    - 状态目录：lock（队列进程 PID）、current（一行一个在跑的任务，`名称 子进程PID 开始日期 开始时刻 [放行的主机 [a<attempt>]]`：放行的主机不是这台（q 的 me）时不查 PID、按在跑算；并行清单有几行，#147；attempt 只有共享队列写，#581）、<名称>.done / .failed / .verify、queue.log；
      paused（可选，内容为原因）：有意停掉队列时由人建，labmon 据此显示“已暂停”、不报队列进程不在；
      lock 只在 worker 跑这条队列的任务时才有：空着等资源的队列由 worker_view 认出（q 里带 worker），也不报；
    - 日志目录：<名称>.log，进度行形如 `PROGRESS i/N`。
    """
    root = q["root"]
    jpath = os.path.join(root, q["jobs"])
    wk = q.get("worker") or {}
    if q.get("sleep_skip") and wk.get("sleeping"):   # 仅只在登记里有的车道在 worker 休眠后短路（monitor.toml 显式配置的车道始终保留任务与统计，#164）
        return {"jobs": [], "marks": {}, "state_dir": None, "logs_dir": None, "worker": q.get("worker"),
                "lock_pid": None, "lock_alive": False, "paused": None, "activity": wk.get("empty_since"),
                "current": [], "log_tail": [], "sleeping": True}
    ro = q.get("readonly")                       # 队列在已归还的机器上：PID 属于那台机器，在这里查进程没有意义
    jsig = None
    if ro:
        try:
            st = os.stat(jpath)
            jsig = [st.st_ino, st.st_mtime_ns, st.st_size]
        except OSError:
            jsig = None
        if q.get("done_sig") and jsig == q["done_sig"]:   # 已归还且已确认全跑完的清单没变动：省掉状态目录与 .env 读取（#164）
            return {"jobs": [], "marks": {}, "state_dir": None, "logs_dir": None, "worker": None,
                    "lock_pid": None, "lock_alive": False, "paused": None, "activity": q.get("done_act"),
                    "current": [], "log_tail": [], "readonly_done": True}
    envf = os.path.join(root, re.sub(r"\.txt$", ".env", q["jobs"]))
    env_raw = read(envf, None)
    env_ok = env_raw is not None or not os.path.exists(envf)
    env_txt = env_raw or ""

    def env(key, default):
        m = re.search(r'^(?:export\s+)?%s=("[^"]*"|\'[^\']*\'|\S+)' % key, env_txt, re.M)
        return os.path.join(root, os.path.expanduser((m.group(1) if m else default).strip("\"'")))

    state = env("QUEUE_STATE", q.get("state", "results/_queue"))
    logs = env("QUEUE_LOGS", q.get("logs", "results/_logs"))
    out = {"jobs": [], "marks": {}, "state_dir": state, "logs_dir": logs, "worker": q.get("worker")}   # worker 在管这条队列时为 {"wait": 等待原因或 None}
    skew = _fs_skew(os.path.join(state, "queue.log"))
    out["fs_skew"] = round(skew, 1) if skew else None

    def mtime(f):                                # 文件修改时间换算成本机时钟
        return os.path.getmtime(f) - skew

    lock = read(os.path.join(state, "lock"))
    out["lock_pid"] = int(lock) if lock and lock.isdigit() else None
    out["lock_alive"] = False if ro else any(_pid_alive(out["lock_pid"], m) for m in (
        [q["lock_match"]] if q.get("lock_match") else ["gpu_queue", "labmon_worker"]))
    pf = os.path.join(state, "paused")
    out["paused"] = (read(pf, "") or "有意暂停")[:200] if os.path.exists(pf) else None
    # .verify：算力池共享队列里退出结果未知、等项目方重试的行（#581，worker.pure.VERIFY_EXT；探针不 import 本包，另写一份）
    for f in glob.glob(os.path.join(state, "*.done")) + glob.glob(os.path.join(state, "*.failed")) + glob.glob(os.path.join(state, "*.verify")):
        out["marks"][os.path.basename(f)] = mtime(f)
    # 最近一次活动（队列日志、锁、当前任务、完成标记的最晚修改时间）；从没启动过为 None
    ts = [mtime(os.path.join(state, f)) for f in ("queue.log", "lock", "current")
          if os.path.exists(os.path.join(state, f))] + list(out["marks"].values())
    out["activity"] = max(ts) if ts else None
    if "discovered" in q and not out["lock_alive"] and not out["worker"] and (
            out["activity"] is None or time.time() - out["activity"] > q.get("hide_done_hours", 24) * 3600):
        out["marks"] = {}
        out["skipped"] = True                    # 自动发现的清单久无活动：只报活动时间，省掉清单与日志
        return out
    out["current"] = []
    for cl in (read(os.path.join(state, "current"), "") or "").splitlines():   # 一行一个在跑的任务（并行清单有几行，#147）
        p = cl.split()
        if not p:
            continue
        t0 = None
        for tok in p[5:]:
            ep = _parse_epoch_tok(tok)
            if ep is not None:
                t0 = ep
                break
        if t0 is None and len(p) >= 4:
            t0 = _parse_ts(" ".join(p[2:4]))
        c = {"name": p[0], "pid": int(p[1]) if len(p) > 1 and p[1].isdigit() else None,
             "t0": t0}   # 优先尾部 t<epoch>，兼容带时区偏移 ISO 与旧版 naive 本机时刻 → epoch
        who = p[4] if len(p) > 4 else None       # 放行的主机（worker 11-10 起写，#88）
        # 别的主机放行的（清单刚搬到这台、那台还在跑，#95）：PID 属于那台容器，这里查不了；照 worker 的 run_elsewhere 按在跑算，进度照样从共享盘的日志读
        away = bool(who and q.get("me") and who != q["me"])
        if q.get("pool"):                        # 算力池里的（#78）：刚从借来的主机搬回池里，那台手上的那一格还在跑；是这台自己放行的才查 PID
            c["alive"] = away or (who == q.get("me") and _pid_alive(c["pid"]))
        else:                                    # 已归还主机的（readonly）都不算在跑
            c["alive"] = False if ro else True if away else _pid_alive(c["pid"])
        c["stopped"] = _tree_stopped(c["pid"]) if c["alive"] and not away else None
        if who:
            c["host"] = who                      # 在哪台跑：清单搬走后原主机接着跑完手上那一格，项目页画到那台（#100）
        am = re.match(r"^a(\d{1,9})$", p[5]) if len(p) > 5 else None
        if am:
            c["attempt"] = int(am.group(1))      # 共享队列认领的第几次（#581，worker.pure.parse_attempt 同一写法）
        lf = os.path.join(logs, p[0] + ".log")
        raw_tail = _tail(lf)
        lines, has_start = _attempt_lines(raw_tail)
        prog_re = re.compile(q.get("progress_re", r"PROGRESS (\d+)/(\d+)"))
        prog_line = _pick_progress(lines, prog_re)
        if prog_line is None and not has_start and "\r" in raw_tail.replace("\r\n", "\n"):
            try:
                fsize = os.path.getsize(lf)
            except OSError:
                fsize = 0
            if fsize > TAIL_BYTES:
                wlines, _ = _attempt_lines(_tail(lf, PROG_TAIL_MAX_BYTES))
                prog_line = _pick_progress(wlines, prog_re)
        c["progress_line"] = prog_line
        body = [l for l in lines if not l[:1].isspace() and "Warning" not in l and not l.startswith("warnings.warn")]
        last = (body or lines or [None])[-1]
        c["last_line"] = last[-300:] if last else None
        c["log_mtime"] = mtime(lf) if os.path.exists(lf) else None
        out["current"].append(c)
    est_re = re.compile(q.get("est_re", r"est_min=(\d+(?:\.\d+)?)"))
    jtxt = read(jpath, None)
    if jtxt is None:
        out["jobs_err"] = True                   # 清单正文读失败：不缓存 done_sig，看板不按空清单收起（#164）
    else:
        for line in jtxt.splitlines():
            if not line.strip() or line.lstrip().startswith("#") or "|" not in line:
                continue
            name, cmd = line.split("|", 1)
            m = est_re.search(cmd)
            out["jobs"].append({"name": name.strip(), "est_min": float(m.group(1)) if m else None, "cmd": cmd.strip()})
        if ro and jsig is not None and env_ok:
            try:
                st2 = os.stat(jpath)
                if [st2.st_ino, st2.st_mtime_ns, st2.st_size] == jsig:
                    out["jobs_sig"] = jsig       # 仅在正文与 .env 均成功读取且读前后签名一致时输出 jobs_sig
            except OSError:
                pass
    raw_lines = (read(os.path.join(state, "queue.log"), "") or "").splitlines()[-400:]
    out["log_tail"] = [_attach_local_tz(l) for l in raw_lines]
    return out


QUEUE_ADAPTERS = {"gpu_queue": queue_gpu_queue}


def _is_glob(q):
    return any(c in q["root"] + q.get("jobs", "") for c in "*?[")


def expand_queues(qs, explicit_jobs=()):
    """root 或 jobs 含通配符的队列在这里展开：每个匹配到的清单一条，id 为 `<队列 id>:<清单名>`。
    与显式登记的清单重复的跳过；root 匹配到多个目录时，清单名前加目录名。"""
    explicit = set(os.path.realpath(os.path.join(q["root"], q.get("jobs", ""))) for q in qs if not _is_glob(q))
    explicit |= set(os.path.realpath(p) for p in explicit_jobs)
    out = []
    for q in qs:
        if not _is_glob(q):
            out.append(q)
            continue
        roots = sorted(r for r in glob.glob(q["root"]) if os.path.isdir(r))
        for r in roots:
            for jf in sorted(glob.glob(os.path.join(r, q.get("jobs", "")))):
                if os.path.realpath(jf) in explicit or not os.path.isfile(jf):
                    continue
                name = os.path.splitext(os.path.basename(jf))[0]
                if len(roots) > 1:
                    name = os.path.basename(r.rstrip("/\\")) + "/" + name
                sub = dict(q, root=r, jobs=os.path.relpath(jf, r), id="%s:%s" % (q["id"], name))
                sub["discovered"] = {"from": q["id"], "name": name, "mtime": os.path.getmtime(jf)}
                out.append(sub)
    return out


DEAD_DEPS = ("cycle", "failed", "missing")   # 探针不 import 本包，与 worker.pure.DEAD_DEPS 同值（严重度由高到低：cycle > failed > missing，#869）
_DEAD_DEP_RANK = {d: i for i, d in enumerate(DEAD_DEPS)}


def aggregate_lane_waiting(items, ovt=None, shared=False):
    """把同一条车道的一组 waiting 条目规约为统一车道等待视图（probe.worker_view 与 collect._shared_view 唯一实现，#869、#870）：
    返回 {"wait", "held", "held_t", "dep", "head", "cpu", "bad", "cycles", "bad_deps", "win_deadlock", "active_wait"}。
    - 不可自愈依赖（dep in DEAD_DEPS）全部记入 bad 且优先于普通等待（None / "wait"）成为主项，严重度 cycle > failed > missing，
      其中 #334 窗口死锁（win_deadlock）优先于局部固有环；
    - cycles 独立保留排序后的真实 dep == "cycle" 任务名列表，供 waits._lane_cycle_alerts 与 overview._cycle_wakes 生成完全一致的 cycle_wake_key；
    - bad_deps 按内存态记录每个 bad 成员最严重的 dep 种类（{name: "cycle"|"failed"|"missing"}，不写入落盘快照 schema），供停摆恢复指引区分 failed 与 missing；
    - active_wait 标记本车道是否仍有非死依赖活跃等待项（含跳过死依赖滑入窗口等待资源/正常 after= 或仅被单机 deadline/drain/guest/pause 临时暂缓的健康具名行，#870），
      既保持单机 held 文案隔离，又供 par_dead_dep_stall 避免把健康行误判为 0/par 停摆与 blocked；
    - cpu 取各条里最大的 cpu_wait；
    - shared=True（算力池共享车道）：① 若存在非 held 条目则仅聚合非 held 条目，避免单机 drain/pause/deadline/guest 污染全池，
      即使全员被 held 也不透传单机 held/held_t；② 按严重度与任务名确定性选取主项，保证多成员机上报顺序无关；
      无 bad 时优先保留正常排队等待项（dep is None）再回退 dep == "wait"。"""
    out = {"wait": None, "held": None, "held_t": None, "dep": None, "head": None, "cpu": None,
           "bad": {}, "cycles": [], "bad_deps": {}, "win_deadlock": False, "active_wait": False}
    if not items:
        return out
    ovt = ovt or {}
    if shared:
        non_held = [w for w in items if not w.get("held")]
        pool = non_held if non_held else list(items)
    else:
        pool = list(items)
    # 汇总全部条目中的具名非死依赖行（含 shared=True 时因隔离单机文案从 pool 排除的 deadline/drain/guest/pause 暂缓健康行，#870）：
    # 防止单机临时暂缓导致 active_wait 丢失而把可自愈健康行误判为 0/par 整车道停摆与 blocked
    all_norm_names = {
        w.get("name") for w in items
        if w.get("dep") not in _DEAD_DEP_RANK and w.get("name") is not None
    }
    cpu = None
    bad = {}
    bad_rank = {}
    cycles = set()
    win_dl = False
    best_bad = None
    best_bad_key = None
    best_norm = None
    best_norm_key = None
    has_anon_norm = False
    for idx, w in enumerate(pool):
        cw = w.get("cpu_wait")
        if cw:
            cpu = max(cpu or 0, cw)
        dep = w.get("dep")
        name = w.get("name")
        why = w.get("why")
        # 单文件探针不导入本包，保留与 worker.pure.PAR_WIN_DEADLOCK_MARK 同文案副本以兼容未写 waiting[].win_deadlock 的旧版 worker；
        # 可删（#870 滚动升级兼容，各台 worker 升级并写过一轮状态即不再走文案回退，2026-12-22 后可删，见 docs/concepts.md「现有的兼容代码」）
        is_win_dl = bool(w.get("win_deadlock")) or (
            dep == "cycle" and "窗口内任务均在等窗口外靠后的任务" in str(why or "")
        )
        if is_win_dl:
            win_dl = True
        if dep in _DEAD_DEP_RANK:
            rk = _DEAD_DEP_RANK[dep]
            if name is not None:
                if dep == "cycle":
                    cycles.add(name)
                prev_rk = bad_rank.get(name)
                if prev_rk is None or rk < prev_rk or (rk == prev_rk and str(why or "") < str(bad.get(name) or "")):
                    bad[name] = why
                    bad_rank[name] = rk
            dl_rk = 0 if is_win_dl else 1
            bkey = (rk, dl_rk, str(name or ""), str(why or "")) if shared else (rk, dl_rk, idx)
            if best_bad_key is None or bkey < best_bad_key:
                best_bad = w
                best_bad_key = bkey
        else:
            if name is None:
                has_anon_norm = True
            if shared:
                nkey = (0 if dep is None else 1, str(name or ""), str(why or ""))
                if best_norm_key is None or nkey < best_norm_key:
                    best_norm = w
                    best_norm_key = nkey
            elif best_norm is None:
                best_norm = w
    pick = best_bad if best_bad is not None else best_norm
    if pick is not None:
        held = None if shared else pick.get("held")
        out.update(
            wait=pick.get("why"),
            held=held,
            held_t=None if shared else ovt.get(held),
            dep=pick.get("dep"),
            head=pick.get("name"),
        )
    out["cpu"] = cpu
    out["bad"] = bad
    out["cycles"] = sorted(cycles)
    out["bad_deps"] = {k: DEAD_DEPS[rk] for k, rk in bad_rank.items()}
    out["win_deadlock"] = win_dl
    # 仅当存在不属于 bad 集合的非死依赖等待项（含被单机 deadline/drain/guest/pause 临时暂缓的健康行）时才视为活跃等待：
    # 既避免共享车道多成员机对同一死依赖任务的视角差误判，又避免单机临时暂缓导致健康行被误判为 0/par 停摆与 blocked（#869、#870）
    out["active_wait"] = has_anon_norm or any(n not in bad for n in all_norm_names)
    return out


def par_dead_dep_stall(ln):
    """并行车道窗口被不可自愈依赖（DEAD_DEPS）占满致 0/par 停摆的唯一判定（collect._lane、api._lane_state、waits 共用，#869、#870）。
    当 par > 1、dep in DEAD_DEPS、running_n == 0 且 len(bad) >= par 时命中（若已有健康任务跳过死依赖滑入活跃窗口等待且非 #334 窗口死锁则不判停摆），
    返回 {"dep", "par", "bad_n", "behind", "running_n"}（兼容旧快照缺 unfinished / running_n 简写）；否则返回 None。"""
    if not isinstance(ln, dict):
        return None
    par = int(ln.get("par") or 1)
    dep = ln.get("dep")
    bad = ln.get("bad") or {}
    bad_n = len(bad)
    running_n = int(ln.get("running_n") or 0)
    if par <= 1 or dep not in _DEAD_DEP_RANK or running_n != 0 or bad_n < par:
        return None
    if ln.get("active_wait") and not ln.get("win_deadlock"):
        return None
    raw_unfin = ln.get("unfinished")
    unfinished = int(raw_unfin) if raw_unfin is not None else bad_n
    return {
        "dep": dep,
        "par": par,
        "bad_n": bad_n,
        "behind": max(0, unfinished - running_n - bad_n),
        "running_n": running_n,
    }


def worker_view(path, stale):
    """worker 的 status.json：worker 在跑（状态 stale 秒内更新过，与工作台判 worker 在不在同一口径）时返回
    {清单路径: {"wait": 等待原因或 None, "held": 挡住它的临时指令种类或 None, "held_t": 那种指令最晚下的时刻（overrides 的 t）或 None,
    "dep": 依赖没满足（wait、failed、missing、cycle）或 None, "head": 队首等待项的任务名或 None,
    "cpu": 一直因 CPU 被挡满 10 分钟后已挡的秒数（worker 的 cpu_wait）或 None,
    "dur": {任务: 预计时长}, "plan": {任务: {t0, t1, gpus, after, deps}}, "stuck": 推演里排不上的原因或 None,
    "par": 清单声明的并行数（#147，没写为 1）, "bad": {任务: 原因}（依赖等不来的行，没有不带）}}，即它在管的队列；不在跑返回 {}。
    等待原因等复用 aggregate_lane_waiting（并行清单窗口里有几条，免得重复报）：优先报不可自愈依赖（cycle > failed > missing）；cpu 取各条里最久的。
    队列的锁只在 worker 跑这条队列的任务时才有，空着等资源的队列靠这个认。预计时长是 worker 的 duration 算的；
    plan 是 worker 推演（forecast）出的预计开始与结束（同机各项目一起排），看板按它排预计时间。"""
    try:
        st = json.loads(read(path, "") or "{}") if path else {}
    except ValueError:
        return {}
    if not st.get("t") or time.time() - st["t"] >= stale:
        return {}

    def key(root, jobs):
        return os.path.normcase(os.path.normpath(os.path.join(root or "", jobs or "")))
    out = {key(q.get("root"), q.get("jobs")): {"wait": None, "held": None, "held_t": None, "dep": None, "head": None, "cpu": None,
                                               "dur": q.get("dur") or {}, "plan": {}, "stuck": None, "par": q.get("par") or 1,
                                               "win_deadlock": False,
                                               "sleeping": bool(q.get("sleeping")), "empty_since": q.get("empty_since")}
           for q in st.get("queues", [])}
    ovt = {}                                    # 各种临时指令最晚下的时刻：告警 key 带它（drain:，#129），同种同目标再下一次就是新的
    for o in st.get("overrides") or []:
        if o.get("t"):
            ovt[o.get("kind")] = max(ovt.get(o.get("kind")) or 0, int(o["t"]))
    for ln in (st.get("plan") or {}).get("lanes", []):
        k = key(ln.get("root"), ln.get("queue"))
        if ln.get("root") and k in out:
            out[k].update(plan={j["name"]: j for j in ln["jobs"]}, stuck=ln.get("stuck"))
    by_q = {}
    for w in st.get("waiting", []):
        k = key(w.get("root"), w.get("queue"))
        if w.get("root") and k in out:
            by_q.setdefault(k, []).append(w)
    for k, items in by_q.items():
        agg = aggregate_lane_waiting(items, ovt, shared=False)
        bad = agg.pop("bad", None)
        cycles = agg.pop("cycles", None)
        bad_deps = agg.pop("bad_deps", None)
        active_wait = agg.pop("active_wait", False)
        out[k].update(agg)
        if bad:                                 # 依赖等不来的行：并行清单窗口里别的行照跑，按行记（看板 wait --job 只把这一行判成不会再跑，#147）
            out[k]["bad"] = bad
        if cycles:
            out[k]["cycles"] = cycles
        if bad_deps:
            out[k]["bad_deps"] = bad_deps
        if active_wait:
            out[k]["active_wait"] = True
    return out


def main():
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:  # noqa: BLE001
            pass
    spec = json.loads(base64.b64decode(sys.argv[1]).decode()) if len(sys.argv) > 1 else {}
    OUT["t"] = time.time()
    OUT["tz_offset"] = _local_tz_offset(OUT["t"])
    OUT["gpu"], OUT["gpu_procs"] = gpus()
    OUT["cgroup"] = cgroup()
    la = read("/proc/loadavg", "")
    if la:
        OUT["loadavg"] = [float(x) for x in la.split()[:3]]
    elif hasattr(os, "getloadavg"):
        try:
            OUT["loadavg"] = list(os.getloadavg())
        except OSError:
            OUT["loadavg"] = []
    else:
        OUT["loadavg"] = []
    OUT["mounts"] = mounts(spec.get("mounts", []))
    OUT["checks"] = checks(spec.get("checks", []))
    OUT["queues"] = {}
    wv = worker_view(spec.get("worker_status"), spec.get("worker_stale", 180))
    for q in expand_queues(spec.get("queues", []), spec.get("explicit_jobs", [])):
        fn = QUEUE_ADAPTERS.get(q.get("type"))
        if fn is None:
            OUT["errors"].append("未知队列类型 %s" % q.get("type"))
            continue
        k = os.path.normcase(os.path.normpath(os.path.join(q["root"], q.get("jobs", ""))))
        if not q.get("readonly") and k in wv:
            q = dict(q, worker=wv[k])
        q = dict(q, me=spec.get("host"))         # 这台主机的 id：current 里放行的主机不是它时不查 PID
        try:
            OUT["queues"][q["id"]] = fn(q)
            if "discovered" in q:                # 带上实际的目录与清单：页面按它认 worker 事件属于哪条车道
                OUT["queues"][q["id"]]["discovered"] = dict(q["discovered"], root=q["root"], jobs=q["jobs"])
        except Exception as e:  # noqa: BLE001
            OUT["errors"].append("队列 %s: %s" % (q["id"], e))
    print(json.dumps(OUT, ensure_ascii=False))


if __name__ == "__main__":
    main()

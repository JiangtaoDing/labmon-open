#!/usr/bin/env python3
"""Google Colab 等无固定 SSH 算力节点的零依赖轻量推模式客户端（Python 3.8+ 标准库）。

仅做纯只读元数据上报与启动前防呆校验（os.statvfs 查云盘/本地盘余量、nvidia-smi、/proc、stdout PROGRESS i/N），
不做遍历云盘目录、不做文件同步或传输服务。

【客户端执行器范围冻结（#690 C1 / #706）】
本文件的执行器范围已冻结：仅保留单条 run、补挂 attach 与按 worker 清单格式执行的 batch --jobs（复用 worker/pure.py
解析“任务名 | 命令”、“# labmon: par=N”与行尾 est_min=）。禁止在本文件内新增任务依赖（after=/afterany=）、
成组（gang=）、本地依赖（needs=）、资源准入/放行（place/admit/vram=/ram=/cpus=/exclusive=/tag=）、
临时指令（pause/drain/deadline）或推演（simulate/forecast）等第二套调度执行器逻辑；后续待 C3 实测后再决定切
统一 worker 或最小执行面。

用法 1（CLI 包装）：
    python3 labmon_ephemeral.py run \\
        --url https://board.example.com \\
        --project proj-a --job exp1_seed0 \\
        --drive-root /content/drive/MyDrive/labmon \\
        --artifact-dir /content/drive/MyDrive/labmon/projects/proj-a/runs/exp1_seed0 \\
        -- python3 train.py --seed 0

用法 2（批量清单，复用 worker 清单语法）：
    python3 labmon_ephemeral.py batch \\
        --url https://board.example.com \\
        --project proj-a --host-id colab-a100-01 \\
        --jobs /content/proj-a/jobs.txt --unassign

用法 3（补挂已在跑的进程，零中断接入监控）：
    python3 labmon_ephemeral.py attach \\
        --url https://board.example.com \\
        --project proj-a --job exp1_seed0 \\
        --pid 12345 --log /tmp/train.log \\
        --unassign

用法 4（Notebook 上下文管理器）：
    import labmon_ephemeral
    with labmon_ephemeral.track(project="proj-a", job="exp1_seed0",
                                drive_root="/content/drive/MyDrive/labmon",
                                artifact_dir="/content/drive/MyDrive/labmon/projects/proj-a/runs/exp1_seed0") as tr:
        for step in range(1, 101):
            tr.progress(step, 100, f"loss={0.5 / step:.4f}")

令牌与地址读取顺序：命令行参数 > 环境变量（LABMON_TOKEN / LABMON_URL）> Colab Secrets（google.colab.userdata）。
`--url` 支持逗号分隔或多次传入主备地址（`LABMON_URL` 同支持逗号分隔），连接失败/超时/5xx 自动切换并记住当前健康入口。
严禁将令牌硬编码进 Notebook。
"""
from __future__ import annotations

import argparse
import contextlib
import inspect
import json
import queue
import math
import os
import re
import secrets
import shutil
import signal
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple, Union

GIB = float(1 << 30)
PROGRESS_RE = re.compile(r"PROGRESS\s+(\d+)/(\d+)")
PHASES = ("provisioning", "staging", "running", "grace")
PHASE_SET = frozenset(PHASES)
PHASE_RE = re.compile(r"^PHASE\s+(provisioning|staging|running|grace)(?:\s|$)")
DEFAULT_INTERVAL = 30
DEFAULT_SAMPLE_INTERVAL = 10.0
UTIL_WIN_S = 600.0
BUSY_WIN_S = 3600.0
WIN_MIN_SAMPLES = 3
CPU_MIN_DT_S = 0.5
DEFAULT_TTL = 180
DEFAULT_HANDOVER_GRACE = 600.0
HANDOVER_MAX_S = 3600.0
DEFAULT_MAX_HOURS = 24.0
DEFAULT_GRACE = 15
DEFAULT_ATTACH_POLL = 0.5
ATTACH_LOG_TAIL_BYTES = 32 * 1024
ATTACH_LOG_PENDING_MAX = 64 * 1024
ATTACH_LOG_READ_CHUNK = 64 * 1024
LAST_LINE_MAX = 200
STORAGE_MAX = 4
JOBS_MAX = 128
PAR_MAX = 16                          # batch --par 同一实例最多同时跑几路（与服务端 ephemeral.PAR_MAX 一致，#684）
PUSH_MAX_BYTES = 128 * 1024
DEFAULT_PUSH_TIMEOUT = 8.0
START_WAIT_S = 1.5
FINISH_TIMEOUT_S = 4.0
FINISH_BUDGET_S = 12.0
FINISH_LOCK_WAIT_S = 5.0
FINISH_RETRIES = 2
FINISH_BACKOFF_S = 1.0
# 同名重跑距上次结束的最小间隔（#578）。服务端一个实例内一条任务 id 一条记录，靠起点认出同一 id 的新一次运行，有两处口径：
# 用量去重键是（任务 id + 取整到秒的起点）；_norm_jobs 把“终态相同、起点不晚于上次结束 + 10 秒”当成上次终态的重发。
# 新一次运行的 running 心跳没送到时只剩起点能区分，所以客户端等到上次结束 10 秒之后再开跑，多留 0.5 秒给服务端
# 按每跳 client_t 校准起点时的网络时延抖动。按总控决定只在客户端绕开，不改服务端用量表与数据契约（见 #578）。
RERUN_AFTER_END_S = 10.5
DEGRADED_FAIL_STREAK = 2
DEGRADED_TIMEOUT_S = 2.0
DEGRADED_BUDGET_S = 4.0
DEGRADED_LOCK_WAIT_S = 1.5
# 第一次收到看板 200 时打到标准错误的上线标记（#675）：`labmon colab launch` 经短 exec 在远端日志里找它，确认这台已在看板在线
ONLINE_MARK = "LABMON_ONLINE"
LAUNCH_DIR = "/tmp/labmon"            # labmon colab launch 在远端放客户端与启动日志的目录（容器本地盘）
LAUNCH_TAIL_BYTES = 2048


def _colab_secret(name: str) -> Optional[str]:
    try:
        from google.colab import userdata  # type: ignore[import-not-found]
        val = userdata.get(name)
        return str(val).strip() if val else None
    except Exception:  # noqa: BLE001
        return None


def resolve_token(explicit: Optional[str] = None) -> str:
    """按参数 > 环境变量 > Colab Secrets 顺序解析令牌；绝不打印原文。"""
    tok = (explicit or os.environ.get("LABMON_TOKEN") or _colab_secret("LABMON_TOKEN") or "").strip()
    if not tok:
        raise RuntimeError("未找到令牌：请通过环境变量 LABMON_TOKEN、Colab Secrets（LABMON_TOKEN）或 --token 提供 project 令牌")
    return tok


def _parse_url_items(raw: Union[str, Sequence[str]]) -> List[str]:
    """解析单个或多个逗号分隔的看板根地址，去空白、去末尾斜杠、保序去重并校验协议。"""
    if isinstance(raw, str):
        parts = raw.split(",")
    else:
        parts = []
        for elem in raw:
            if elem is None:
                continue
            parts.extend(str(elem).split(","))
    items: List[str] = []
    seen = set()
    for p in parts:
        u = p.strip().rstrip("/")
        if not u:
            continue
        if not (u.startswith("https://") or u.startswith("http://")):
            raise RuntimeError("看板地址须以 https:// 或 http:// 开头：{}".format(u))
        if u not in seen:
            seen.add(u)
            items.append(u)
    return items


def resolve_urls(explicit: Optional[Union[str, Sequence[str]]] = None) -> List[str]:
    """按参数 > 环境变量 > Colab Secrets 顺序解析一个或多个看板根地址（支持逗号分隔与多次传入）。"""
    raw: Optional[Union[str, Sequence[str]]] = None
    if explicit is not None:
        if isinstance(explicit, str):
            if explicit.strip():
                raw = explicit
        else:
            non_empty = [str(x) for x in explicit if x is not None and str(x).strip()]
            if non_empty:
                raw = non_empty
    if raw is None:
        env_val = (os.environ.get("LABMON_URL") or "").strip()
        if env_val:
            raw = env_val
    if raw is None:
        sec_val = (_colab_secret("LABMON_URL") or "").strip()
        if sec_val:
            raw = sec_val
    if raw is None:
        raise RuntimeError("未找到看板地址：请通过环境变量 LABMON_URL、Colab Secrets（LABMON_URL）或 --url 提供")
    urls = _parse_url_items(raw)
    if not urls:
        raise RuntimeError("未找到看板地址：请通过环境变量 LABMON_URL、Colab Secrets（LABMON_URL）或 --url 提供")
    return urls


def resolve_url(explicit: Optional[Union[str, Sequence[str]]] = None) -> str:
    """按参数 > 环境变量 > Colab Secrets 顺序解析首个看板根地址（单地址向后兼容）。"""
    return resolve_urls(explicit)[0]


def resolve_ca(explicit: Optional[str] = None) -> Optional[str]:
    """按参数 > 环境变量 LABMON_CA > Colab Secrets 顺序解析自定义服务端 CA 证书路径。"""
    ca = (explicit or os.environ.get("LABMON_CA") or _colab_secret("LABMON_CA") or "").strip()
    if not ca:
        return None
    path = os.path.abspath(os.path.expanduser(ca))
    if not os.path.isfile(path):
        raise RuntimeError("找不到自定义 CA 证书文件：{}".format(path))
    return path


def check_drive_mount(drive_root: Optional[str], *, allow_unmounted: bool = False) -> None:
    """启动前只读防呆校验：确认 --drive-root 确为已挂载的云盘目录，防未挂载时产物写入容器本地盘被回收清空。"""
    if not drive_root or allow_unmounted:
        return
    path = os.path.abspath(os.path.expanduser(drive_root))
    if not os.path.exists(path):
        raise RuntimeError(
            "云盘路径不存在：{}。请先执行 drive.mount('/content/drive') 并确认目录已就绪（测试时可用 --allow-unmounted 跳过）".format(path)
        )
    # 沿路径向上检查是否经过非根挂载点（或设备号与 / 不同）
    mounted = False
    cur = path
    while cur and cur != "/":
        if os.path.ismount(cur):
            mounted = True
            break
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    if not mounted:
        try:
            mounted = os.stat(path).st_dev != os.stat("/").st_dev
        except OSError:
            mounted = False
    if not mounted:
        raise RuntimeError(
            "云盘路径 {} 似乎位于容器本地根盘而非已挂载的 Google Drive（未检测到挂载点）："
            "请先执行 drive.mount('/content/drive')，避免实例回收后产物全部丢失".format(path)
        )


def collect_gpus() -> List[Dict[str, Any]]:
    """调用 nvidia-smi 采集 GPU 状态；无 GPU 运行时返回 []。"""
    cmd = [
        "nvidia-smi",
        "--query-gpu=index,uuid,name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw,power.limit",
        "--format=csv,noheader,nounits",
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=8)
    except (OSError, subprocess.SubprocessError):
        return []
    if r.returncode != 0:
        return []

    def _f(s: str) -> Optional[float]:
        s = s.strip()
        if not s or s.upper() in ("N/A", "[N/A]", "[NOT SUPPORTED]"):
            return None
        try:
            return float(s)
        except ValueError:
            return None

    out: List[Dict[str, Any]] = []
    for line in r.stdout.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 6:
            continue
        try:
            idx = int(parts[0])
        except ValueError:
            continue
        out.append({
            "index": idx,
            "uuid": parts[1] or "GPU-{}".format(idx),
            "name": parts[2] or "GPU",
            "util": _f(parts[3]),
            "mem_used": _f(parts[4]) or 0.0,
            "mem_total": _f(parts[5]) or 0.0,
            "temp": _f(parts[6]) if len(parts) > 6 else None,
            "power": _f(parts[7]) if len(parts) > 7 else None,
            "power_limit": _f(parts[8]) if len(parts) > 8 else None,
        })
    return out


def _cg_root(explicit: Optional[str] = None) -> str:
    return explicit if explicit is not None else os.environ.get("LABMON_CGROUP", "/sys/fs/cgroup")


def _cg_read(root: str, *rels: str) -> Optional[str]:
    for rel in rels:
        path = os.path.join(root, rel)
        try:
            with open(path, "r", encoding="utf-8") as fh:
                txt = fh.read().strip()
            if txt:
                return txt
        except OSError:
            continue
    return None


def _cg_stat_dict(text: Optional[str]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    if not text:
        return out
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2:
            try:
                out[parts[0]] = int(parts[1])
            except ValueError:
                continue
    return out


def _proc_meminfo() -> Dict[str, int]:
    info: Dict[str, int] = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2 and parts[0].endswith(":"):
                    info[parts[0][:-1]] = int(parts[1]) * 1024
    except (OSError, ValueError):
        pass
    return info


def collect_cpu_count(cg_root: Optional[str] = None) -> Optional[float]:
    """优先读取容器 cgroup v2/v1 CPU 配额核数，读不到或无限额时回退 os.cpu_count()。"""
    root = _cg_root(cg_root)
    quota: Optional[float] = None
    # cgroup v2: cpu.max -> "<quota|max> <period>"
    cmax = _cg_read(root, "cpu.max")
    if cmax:
        parts = cmax.split()
        if parts and parts[0] != "max":
            try:
                q_us = int(parts[0])
                p_us = int(parts[1]) if len(parts) > 1 else 100000
                if q_us > 0 and p_us > 0:
                    quota = q_us / float(p_us)
            except ValueError:
                pass
    # cgroup v1: cpu.cfs_quota_us / cpu.cfs_period_us
    if quota is None:
        q_s = _cg_read(root, "cpu/cpu.cfs_quota_us", "cpu,cpuacct/cpu.cfs_quota_us")
        p_s = _cg_read(root, "cpu/cpu.cfs_period_us", "cpu,cpuacct/cpu.cfs_period_us")
        if q_s and p_s:
            try:
                q_us, p_us = int(q_s), int(p_s)
                if q_us > 0 and p_us > 0:
                    quota = q_us / float(p_us)
            except ValueError:
                pass
    host_n = os.cpu_count()
    if quota is not None:
        eff = min(quota, float(host_n)) if host_n else quota
        eff = round(eff, 4)
        if eff <= 0.0:
            eff = 0.0001
        return float(int(eff)) if eff == int(eff) else eff
    return float(host_n) if host_n else None


def _read_cg_cpu_s(cg_root: Optional[str] = None) -> Optional[float]:
    """容器 CPU 累计用时（秒）：cgroup v2 cpu.stat 的 usage_usec，或 v1 cpuacct.usage（纳秒）；都读不到返回 None。"""
    root = _cg_root(cg_root)
    st = _cg_stat_dict(_cg_read(root, "cpu.stat"))
    if "usage_usec" in st:
        return st["usage_usec"] / 1e6
    raw = _cg_read(root, "cpuacct/cpuacct.usage", "cpu,cpuacct/cpuacct.usage")
    if raw:
        try:
            return int(raw) / 1e9
        except ValueError:
            pass
    return None


def _read_proc_cpu() -> Optional[Tuple[int, int]]:
    """/proc/stat 首行的 (总 jiffies, 空闲 jiffies)；不可读返回 None。"""
    try:
        with open("/proc/stat", "r", encoding="utf-8") as fh:
            line = fh.readline()
        if not line.startswith("cpu "):
            return None
        vals = [int(x) for x in line.split()[1:]]
        idle = vals[3] + (vals[4] if len(vals) > 4 else 0)
        return sum(vals), idle
    except (OSError, ValueError, IndexError):
        return None


def read_cpu_raw(cg_root: Optional[str] = None) -> Dict[str, Any]:
    """读一次 CPU 原始累计值供 _CpuSampler 差分：cgroup 优先（cg 秒数，附配额核数 cap），读不到回退 /proc/stat（proc）。

    本机采样与 colab relay 的远端探测（#577）共用这一处读法；远端读回的值经 JSON 带回本机再差分。
    """
    cg = _read_cg_cpu_s(cg_root)
    if cg is not None:
        return {"cg": cg, "proc": None, "cap": collect_cpu_count(cg_root)}
    return {"cg": None, "proc": _read_proc_cpu(), "cap": None}


class _CpuSampler:
    """优先读容器 cgroup v2/v1 CPU 累计用时、回退 /proc/stat 两次采样差分计算 CPU 占用百分比。

    两次采样间隔小于 CPU_MIN_DT_S 时不更新基准并返回 None，避免极短 dt 产生 0%/100% 假值。
    raw 与 now_mono 缺省读本机；colab relay 传入远端 read_cpu_raw() 的结果与远端单调时钟（#577）。
    """

    def __init__(
        self,
        cg_root: Optional[str] = None,
        raw: Optional[Dict[str, Any]] = None,
        now_mono: Optional[float] = None,
    ) -> None:
        self._cg_root = cg_root
        self._prev_t: float = time.monotonic() if now_mono is None else float(now_mono)
        base = read_cpu_raw(cg_root) if raw is None else raw
        self._prev_cg: Optional[float] = base.get("cg")
        self._prev_proc: Optional[Sequence[int]] = None if self._prev_cg is not None else base.get("proc")

    def sample(self, now_mono: Optional[float] = None, raw: Optional[Dict[str, Any]] = None) -> Optional[float]:
        now = time.monotonic() if now_mono is None else float(now_mono)
        wall = now - self._prev_t
        if wall < CPU_MIN_DT_S:
            return None
        cur = read_cpu_raw(self._cg_root) if raw is None else raw
        cur_cg = cur.get("cg")
        if cur_cg is not None:
            prev_cg = self._prev_cg
            self._prev_cg = cur_cg
            self._prev_proc = None
            self._prev_t = now
            if prev_cg is None:
                return None
            du = cur_cg - prev_cg
            if du < 0:
                return None
            cap = cur.get("cap") or 1.0
            return round(max(0.0, min(100.0, du / (wall * cap) * 100.0)), 1)
        cur_proc = cur.get("proc")
        if cur_proc is None:
            return None
        prev_proc = self._prev_proc
        self._prev_proc = cur_proc
        self._prev_cg = None
        self._prev_t = now
        if prev_proc is None:
            return None
        dt = cur_proc[0] - prev_proc[0]
        di = cur_proc[1] - prev_proc[1]
        if dt <= 0:
            return None
        return round(max(0.0, min(100.0, (dt - di) / float(dt) * 100.0)), 1)


class LocalSampler:
    """EphemeralTracker 的缺省采样：读本机的 GPU、CPU、内存与盘。

    colab relay（#577）注入同样方法的远端采样（每轮经 colab exec 探测一次），payload、滑窗与峰值仍只在 EphemeralTracker 算。
    """

    def __init__(self) -> None:
        self._cpu = _CpuSampler()

    def gpus(self) -> List[Dict[str, Any]]:
        return collect_gpus()

    def cpu_pct(self) -> Optional[float]:
        return self._cpu.sample()

    def cpu_count(self) -> Optional[float]:
        return collect_cpu_count()

    def mem(self) -> Optional[Dict[str, float]]:
        return collect_mem()

    def storage(self, drive_root: Optional[str], local_paths: Optional[List[str]]) -> List[Dict[str, Any]]:
        return collect_storage(drive_root, local_paths)


def collect_mem(cg_root: Optional[str] = None) -> Optional[Dict[str, float]]:
    """优先读取容器 cgroup v2/v1 内存限额与工作集（扣除不活跃页缓存），读不到时回退 /proc/meminfo。"""
    root = _cg_root(cg_root)
    mi = _proc_meminfo()
    host_tot = mi.get("MemTotal")

    def _valid_lim(val: Optional[str]) -> Optional[int]:
        if not val or val == "max":
            return None
        try:
            n = int(val)
        except ValueError:
            return None
        if n <= 0 or n >= (1 << 50):
            return None
        if host_tot and n > host_tot:
            return None
        return n

    # cgroup v2
    lim_b = _valid_lim(_cg_read(root, "memory.max"))
    cur_s = _cg_read(root, "memory.current")
    if lim_b is not None and cur_s is not None:
        try:
            cur_b = int(cur_s)
            st = _cg_stat_dict(_cg_read(root, "memory.stat"))
            inact = st.get("inactive_file", 0)
            used_b = max(0, cur_b - inact)
            return {"used_gb": round(used_b / GIB, 2), "limit_gb": round(lim_b / GIB, 2)}
        except ValueError:
            pass
    # cgroup v1
    lim_b = _valid_lim(_cg_read(root, "memory/memory.limit_in_bytes"))
    cur_s = _cg_read(root, "memory/memory.usage_in_bytes")
    if lim_b is not None and cur_s is not None:
        try:
            cur_b = int(cur_s)
            st = _cg_stat_dict(_cg_read(root, "memory/memory.stat"))
            inact = st.get("total_inactive_file", st.get("inactive_file", 0))
            used_b = max(0, cur_b - inact)
            return {"used_gb": round(used_b / GIB, 2), "limit_gb": round(lim_b / GIB, 2)}
        except ValueError:
            pass
    # 回退 /proc/meminfo
    tot = mi.get("MemTotal")
    avail = mi.get("MemAvailable", mi.get("MemFree"))
    if tot and avail is not None:
        used = max(0, tot - avail)
        return {"used_gb": round(used / GIB, 2), "limit_gb": round(tot / GIB, 2)}
    return None


def _win_mean(w: List[Tuple[float, float]], t: float, span: float, n: int = WIN_MIN_SAMPLES) -> Optional[float]:
    """与 worker.measure.win_mean 同一口径：近 span 秒样本均值（一位小数），不足 n 个样本返回 None。"""
    vals = [x[1] for x in w if t - x[0] <= span]
    return round(sum(vals) / len(vals), 1) if len(vals) >= n else None


def _statvfs_entry(kind: str, label: str, path: str) -> Optional[Dict[str, Any]]:
    try:
        st = os.statvfs(path)
    except OSError:
        return None
    total = st.f_blocks * st.f_frsize
    avail = st.f_bavail * st.f_frsize
    if total <= 0:
        return None
    return {
        "kind": kind,
        "label": label,
        "path": path,
        "total_gb": round(total / GIB, 2),
        "avail_gb": round(avail / GIB, 2),
    }


def collect_storage(drive_root: Optional[str] = None, extra_local: Optional[List[str]] = None) -> List[Dict[str, Any]]:
    """仅用 os.statvfs 获取云盘与本地盘余量（零目录遍历），最多返回 4 项。"""
    out: List[Dict[str, Any]] = []
    seen: set = set()

    def _add(kind: str, label: str, path: str) -> None:
        if len(out) >= STORAGE_MAX or not path or path in seen or not os.path.exists(path):
            return
        entry = _statvfs_entry(kind, label, path)
        if entry:
            seen.add(path)
            out.append(entry)

    if drive_root:
        p = os.path.abspath(os.path.expanduser(drive_root))
        label = "Google Drive" if "/drive/" in p or "MyDrive" in p else "云盘"
        _add("cloud", label, p)
    local_candidates = list(extra_local or [])
    if not local_candidates:
        local_candidates = ["/content"] if os.path.isdir("/content") else ["/tmp"]
    for lp in local_candidates:
        _add("local", "本地盘 {}".format(lp), lp)
    return out


def detect_accel(gpus: List[Dict[str, Any]], env: Optional[Dict[str, str]] = None) -> str:
    """识别当前运行时硬件规格（GPU 简称 / TPU 型号 / CPU）；无 GPU 时不误报异常。"""
    if gpus:
        raw = str(gpus[0].get("name") or "GPU").strip()
        upper = raw.upper()
        for pat, short in (
            ("H100", "H100"),
            ("A100", "A100"),
            ("RTX PRO 6000", "G4"),
            ("L4", "L4"),
            ("V100", "V100"),
            ("T4", "T4"),
            ("P100", "P100"),
        ):
            if pat in upper:
                return "{}x{}".format(len(gpus), short) if len(gpus) > 1 else short
        clean = raw.replace("NVIDIA ", "").replace("Tesla ", "").strip()[:28] or "GPU"
        return "{}x{}".format(len(gpus), clean) if len(gpus) > 1 else clean
    e = os.environ if env is None else env
    tpu_type = (e.get("TPU_ACCELERATOR_TYPE") or "").strip()
    if tpu_type:
        return ("TPU " + tpu_type)[:32]
    if any((e.get(k) or "").strip() for k in ("TPU_NAME", "COLAB_TPU_ADDR", "XRT_TPU_CONFIG")) or os.path.exists("/dev/accel0"):
        return "TPU"
    return "CPU"


def detect_started_at(now: Optional[float] = None) -> float:
    """估算容器/实例启动时刻（委托唯一实现 worker.pure.detect_started_at，#739）。"""
    return float(_load_worker_pure().detect_started_at(now=now))


def remaining_seconds(
    started_at: Optional[float] = None,
    max_hours: float = DEFAULT_MAX_HOURS,
    now: Optional[float] = None,
) -> float:
    """估算当前临时实例距最长连续运行参考上限（默认 24h）的剩余秒数（下限 0.0）。

    供多任务/多 seed 循环脚本在开下一个任务前判断剩余窗口；不传 started_at 时自动调 detect_started_at()。
    """
    if isinstance(max_hours, bool):
        raise ValueError("max_hours 必须为非负数字")
    try:
        mh = float(max_hours)
    except (TypeError, ValueError) as exc:
        raise ValueError("max_hours 必须为非负数字") from exc
    if math.isnan(mh) or math.isinf(mh) or mh < 0.0:
        raise ValueError("max_hours 不能为负数或非有限数")
    if now is not None and isinstance(now, bool):
        raise ValueError("now 必须为有限数字")
    cur = time.time() if now is None else float(now)
    if math.isnan(cur) or math.isinf(cur):
        raise ValueError("now 必须为有限数字")
    if started_at is None:
        start = detect_started_at(cur)
    else:
        if isinstance(started_at, bool):
            raise ValueError("started_at 必须为有限数字")
        try:
            start = float(started_at)
        except (TypeError, ValueError) as exc:
            raise ValueError("started_at 必须为有限数字") from exc
        if math.isnan(start) or math.isinf(start):
            raise ValueError("started_at 必须为有限数字")
    return max(0.0, round(start + mh * 3600.0 - cur, 3))


def _validate_nonneg_seconds(value: Any, name: str = "unassign_delay") -> float:
    """校验非负有限秒数（用于 unassign_delay 与 fail_grace；拒绝 bool、负数、NaN 与 inf）。"""
    if isinstance(value, bool):
        raise ValueError("{} 必须为非负数字".format(name))
    try:
        delay = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("{} 必须为非负数字".format(name)) from exc
    if math.isnan(delay) or math.isinf(delay) or delay < 0.0:
        raise ValueError("{} 不能为负数或非有限数".format(name))
    return delay


def _fmt_delay_s(delay: float) -> str:
    if delay.is_integer():
        return str(int(delay))
    text = "{:.3f}".format(delay).rstrip("0").rstrip(".")
    return text if text and text != "0" else "{:g}".format(delay)


def unassign_runtime() -> bool:
    """尝试调用 google.colab.runtime.unassign() 释放当前 Colab 运行时，防空烧 CU。"""
    try:
        from google.colab import runtime  # type: ignore[import-not-found]
        runtime.unassign()
        print("[labmon-ephemeral] 已触发 Colab 运行时释放（unassign）", file=sys.stderr, flush=True)
        return True
    except Exception as exc:  # noqa: BLE001
        print("[labmon-ephemeral] 跳过 runtime.unassign()（非 Colab 运行时或不可用）：{}".format(exc), file=sys.stderr, flush=True)
        return False


def default_host_id(gpus: List[Dict[str, Any]], accel: Optional[str] = None) -> str:
    """根据硬件规格或主机名生成简洁的默认临时主机标识。"""
    acc = accel or detect_accel(gpus)
    if acc and acc != "CPU":
        slug = re.sub(r"[^a-z0-9]+", "-", acc.lower()).strip("-")[:16] or "accel"
        return "colab-{}-{}".format(slug, secrets.token_hex(2))
    if acc == "CPU":
        return "colab-cpu-{}".format(secrets.token_hex(2))
    hn = re.sub(r"[^a-zA-Z0-9_.-]+", "-", socket.gethostname()).strip("-")[:16] or "cpu"
    return "colab-{}-{}".format(hn.lower(), secrets.token_hex(2))


def default_label(host_id: str, gpus: List[Dict[str, Any]], accel: Optional[str] = None) -> str:
    acc = accel or detect_accel(gpus)
    if gpus:
        name = str(gpus[0].get("name") or acc or "GPU").replace("NVIDIA ", "").replace("Tesla ", "")
        return "Colab {} ({})".format(name, host_id)[:60]
    if acc:
        return "Colab {} ({})".format(acc, host_id)[:60]
    return "Colab ({})".format(host_id)[:60]


def parse_progress(line: str) -> Optional[List[int]]:
    m = PROGRESS_RE.search(line)
    if not m:
        return None
    cur, tot = int(m.group(1)), int(m.group(2))
    return [cur, tot] if tot > 0 else None


def normalize_phase(raw: Optional[str], *, allow_none: bool = True) -> Optional[str]:
    """校验并规范化临时主机心跳 phase（Python 3.8 兼容，#576）：允许 provisioning/staging/running/grace。"""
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
        raise ValueError("phase 无效（仅支持 {}）：{}".format("/".join(PHASES), raw))
    return s


def parse_phase(line: str) -> Optional[str]:
    """从日志行解析 PHASE <provisioning|staging|running|grace> 阶段切换标记。"""
    m = PHASE_RE.search(line)
    if not m:
        return None
    return m.group(1).lower()


_SESSION_FIELDS = ("project", "host_id", "instance_id", "started_at", "label", "task_total", "accel", "cu_rate", "job_ids")


def default_session_file(host_id: str) -> str:
    """跨进程 --keep-vm 复用同一 host_id 时的默认本地会话元数据路径（容器临时盘，绝不存令牌）。"""
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(host_id)).strip("._") or "default"
    return os.path.join(tempfile.gettempdir(), "labmon_ephemeral_{}.json".format(safe))


def _load_session_state(path: Optional[str], project: str, host_id: str) -> Optional[Dict[str, Any]]:
    if not path:
        return None
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    if data.get("project") != project or data.get("host_id") != host_id:
        return None
    iid = data.get("instance_id")
    if not isinstance(iid, str) or not iid.strip():
        return None
    return {k: data[k] for k in _SESSION_FIELDS if k in data}


def _save_session_state(path: Optional[str], data: Dict[str, Any]) -> None:
    """原子保存轻量会话元数据（严格白名单，绝不落盘 token）。"""
    if not path:
        return
    clean = {k: data[k] for k in _SESSION_FIELDS if k in data and data[k] is not None}
    parent = os.path.dirname(os.path.abspath(path))
    tmp = os.path.join(parent, ".labmon_eph_{}_{}.tmp".format(os.getpid(), secrets.token_hex(4)))
    try:
        os.makedirs(parent, exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(clean, fh, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass


def _clear_session_state(path: Optional[str]) -> None:
    if not path:
        return
    try:
        if os.path.exists(path):
            os.unlink(path)
    except OSError:
        pass


_PURE_MOD_CACHE: Dict[str, Any] = {}
_EMBEDDED_PURE_Z: Optional[str] = None  # 仅由服务端 GET /api/client/ephemeral.py 动态注入 worker/pure.py（zlib+base64，源码零重复）


def _load_worker_pure() -> Any:
    """加载唯一清单解析模块 worker/pure.py（#706，与常规 worker 100% 同源，绝不写第二份解析代码）：
    1. 包内导入时直接复用 labmon.worker.pure；
    2. 远端单文件运行时加载同级 worker/pure.py（由 labmon colab launch 自动下发）或 pure.py；
    3. 经 GET /api/client/ephemeral.py 下载的单文件版自带 _EMBEDDED_PURE_Z（动态注入自同一份 worker/pure.py）；
    4. 均不可得时 fail-closed 报错，不回退手写解析。"""
    if __package__:
        try:
            from .worker import pure as _pure  # type: ignore[import-not-found]
            return _pure
        except ImportError:
            pass
    import importlib.util
    base = os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(base, "worker", "pure.py"), os.path.join(base, "pure.py")):
        if not os.path.isfile(p):
            continue
        st = os.stat(p)
        key = "{}:{}:{}".format(p, st.st_mtime_ns, st.st_size)
        mod = _PURE_MOD_CACHE.get(key)
        if mod is not None:
            return mod
        spec = importlib.util.spec_from_file_location("_labmon_ephemeral_worker_pure", p)
        if spec and spec.loader:
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            _PURE_MOD_CACHE.clear()
            _PURE_MOD_CACHE[key] = mod
            return mod
    if _EMBEDDED_PURE_Z:
        cached = _PURE_MOD_CACHE.get("_embedded")
        if cached is not None:
            return cached
        import base64
        import types
        import zlib
        src = zlib.decompress(base64.b64decode(_EMBEDDED_PURE_Z)).decode("utf-8")
        mod = types.ModuleType("_labmon_ephemeral_worker_pure")
        mod.__file__ = "<embedded worker/pure.py>"
        exec(compile(src, mod.__file__, "exec"), mod.__dict__)
        _PURE_MOD_CACHE["_embedded"] = mod
        return mod
    raise RuntimeError(
        "未找到共用清单解析模块 worker/pure.py：请用 `labmon colab launch` 启动（会自动随客户端下发）、"
        "经看板 GET /api/client/ephemeral.py 下载，或将 labmon/worker/pure.py 放到与 labmon_ephemeral.py 同级的 worker/pure.py"
    )


def _shell_cmd(cmd_body: str) -> List[str]:
    """将 worker 清单行的命令正文包装为子 shell argv（兼容 && / 管道 / 重定向 / 环境变量）。"""
    if os.name == "nt":
        return ["cmd", "/c", cmd_body]
    return [shutil.which("bash") or "/bin/sh", "-c", cmd_body]


def parse_batch_jobs(jobs_file: str) -> Tuple[List[Dict[str, Any]], int]:
    """解析 batch --jobs 清单文件（#706，彻底复用 worker/pure.py，已删除旧 --task / --tasks-file 写法）。

    返回 (tasks, list_par)：
    - tasks：按清单顺序排列的任务列表，每项含 id、cmd（shell argv）与可选 est_min（来自行尾 # est_min=）；
    - list_par：清单中 `# labmon: par=N` 声明的并行数（经 pure.list_par 封顶 PAR_MAX=16，未写为 1）。
    - 执行器已冻结（#690 C1 / #706）：不执行 after=/afterany=/gang=/needs=/vram= 等 worker 调度逻辑；
      清单含依赖或成组提示时仅在 stderr 提醒。
    """
    if not jobs_file or not str(jobs_file).strip():
        raise ValueError("请通过 --jobs 提供清单文件路径")
    path = os.path.abspath(os.path.expanduser(str(jobs_file).strip()))
    with open(path, "r", encoding="utf-8") as fh:
        raw_text = fh.read()
    pure = _load_worker_pure()
    list_par = int(pure.list_par(raw_text, max_par=PAR_MAX))
    rows = pure.parse_jobs(raw_text)
    tasks: List[Dict[str, Any]] = []
    seen_ids = set()
    ignored_sched_ids: List[str] = []
    for raw_name, raw_cmd in rows:
        clean_id = str(raw_name or "").strip()
        if not clean_id:
            raise ValueError("任务 id 不能为空")
        if clean_id in seen_ids:
            raise ValueError("任务列表存在重复的任务 id：{}".format(clean_id))
        cmd_body = str(pure.job_body(raw_cmd) or "").strip()
        if not cmd_body:
            raise ValueError("任务 {} 缺少要执行的命令".format(clean_id))
        h = pure.job_hints(raw_cmd)
        if h.get("deps") or h.get("deps_any") or h.get("gang"):
            ignored_sched_ids.append(clean_id)
        seen_ids.add(clean_id)
        item: Dict[str, Any] = {"id": clean_id, "cmd": _shell_cmd(cmd_body)}
        if h.get("est_min") is not None:
            item["est_min"] = float(h["est_min"])
        if h.get("ngpu") == 0:
            item["gpus"] = []
        tasks.append(item)
    if not tasks:
        raise ValueError("清单 {} 中没有可执行的任务行（每行须为 '<任务名> | <命令>'）".format(jobs_file))
    if len(tasks) > JOBS_MAX:
        raise ValueError("任务总数 {} 超过服务端单实例上限 {} 条，请拆分批次".format(len(tasks), JOBS_MAX))
    if ignored_sched_ids:
        print(
            "[labmon-ephemeral] 提示：任务 {} 带有 after=/afterany=/gang= 提示；"
            "当前 Colab batch 仅按清单顺序/并行数执行，不解析依赖或成组约束".format(", ".join(ignored_sched_ids[:5])),
            file=sys.stderr,
            flush=True,
        )
    return tasks, list_par


def post_push(
    url: str,
    token: str,
    payload: Dict[str, Any],
    timeout: float = 15.0,
    ca: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """向看板 POST /api/ephemeral/push 上报一次心跳，返回 (HTTP 状态码, 响应 JSON)。"""
    endpoint = url.rstrip("/") + "/api/ephemeral/push"
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        endpoint,
        data=data,
        method="POST",
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "User-Agent": "labmon-ephemeral/1",
        },
    )
    ctx = ssl.create_default_context(cafile=ca) if ca else None
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ctx) as resp:
            body = json.loads(resp.read().decode("utf-8") or "{}")
            return resp.status, body if isinstance(body, dict) else {}
    except urllib.error.HTTPError as e:
        try:
            body = json.loads(e.read().decode("utf-8") or "{}")
        except Exception:  # noqa: BLE001
            body = {"error": str(e)}
        return e.code, body if isinstance(body, dict) else {"error": str(e)}
    except OSError as e:
        return 0, {"error": str(e)}


def _payload_bytes(obj: Any) -> int:
    return len(json.dumps(obj, ensure_ascii=False).encode("utf-8"))


def _fit_payload(payload: Dict[str, Any], *, active_ids: set, unacked: set, merged: bool) -> None:
    """把心跳载荷压到服务端 PUSH_MAX_BYTES 以内的唯一实现（#578），没超限不动。
    在跑任务与终态未确认的任务（unacked）绝不删，依次：已确认的 done、已确认的 failed 去掉末行与进度
    → 从队尾删排队声明（看板照 task_total 展示 k/N）→ 从最早删已确认的终态（只在 merged，即服务端按同实例合并保留历史时；
    否则删了看板就丢了这条，k/N 回退）→ 较早的未确认终态去掉末行与进度（保留最新一条）。
    batch 启动前已按最坏情况拒绝放不下的批次（check_batch_payload），最后一步只是兜底。"""
    size = _payload_bytes(payload)
    if size <= PUSH_MAX_BYTES:
        return
    jobs = payload["jobs"]

    def acked_terminal(it: Dict[str, Any]) -> bool:
        return it.get("id") not in active_ids and it.get("id") not in unacked and it.get("status") in ("done", "failed")

    def strip(items: List[Dict[str, Any]]) -> None:
        nonlocal size
        for it in items:
            before = _payload_bytes(it)
            it["last_line"] = None
            it["progress"] = None
            size -= before - _payload_bytes(it)

    def drop(idxs: List[int]) -> None:
        nonlocal size
        for i in idxs:
            if size <= PUSH_MAX_BYTES:
                return
            size -= _payload_bytes(jobs[i]) + 1        # 分隔符 ", " 少算 1 字节，宁可多删不超限
            jobs[i] = None

    for status in ("done", "failed"):
        strip([it for it in jobs if acked_terminal(it) and it.get("status") == status])
        if size <= PUSH_MAX_BYTES:
            return
    drop([i for i in range(len(jobs) - 1, -1, -1) if jobs[i].get("status") == "queued" and jobs[i].get("id") not in active_ids])
    if merged:
        drop([i for i in range(len(jobs)) if jobs[i] is not None and acked_terminal(jobs[i])])
    jobs[:] = [it for it in jobs if it is not None]
    if _payload_bytes(payload) > PUSH_MAX_BYTES:
        strip([it for it in jobs if it.get("id") in unacked and it.get("id") not in active_ids][:-1])


class _Job:
    """一路在跑任务的状态（#684）：tracker 里同时在跑的每一路一个，batch --par 时有几路，单路时只有一个。
    字段只在 tracker._lock 下读写；落终态归档只走 EphemeralTracker._settle_active_unlocked。"""

    def __init__(
        self,
        jid: str,
        *,
        gpus: List[int],
        est_min: Optional[float],
        artifact_dir: Optional[str],
        start_ts: float,
        gen: int,
        phase: str = "running",
    ) -> None:
        self.id = jid
        self.gpus = list(gpus)
        self.est_min = est_min
        self.artifact_dir = artifact_dir
        self.start_ts = start_ts
        self.end_ts: Optional[float] = None
        self.status = "running"
        self.rc: Optional[int] = None
        self.progress: Optional[List[int]] = None
        self.last_line: Optional[str] = None
        self.log_mtime: Optional[float] = None
        self.phase = phase
        self.gen = gen                 # 任务代次（#578）：这一路开跑时的序号，终态未确认表按它认
        self.util_s = 0.0
        self.util_wall = 0.0
        self.util_sum = 0.0
        self.util_cnt = 0
        self.util_prev_t: Optional[float] = None
        self.vram_peak: Optional[float] = None
        self.ram_peak: Optional[float] = None

    def util_mean(self) -> Optional[float]:
        if self.util_wall > 0.0:
            return round(self.util_s / self.util_wall, 1)
        if self.util_cnt > 0:
            return round(self.util_sum / self.util_cnt, 1)
        return None

    def switch_phase(self, phase: str) -> None:
        """切阶段：从准备阶段切回 running 时丢掉准备期留下的进度（如下载打的 PROGRESS 1/1），免得看板把它当成训练已有步进（#576）。"""
        if phase == "running" and self.phase != "running":
            self.progress = None
        self.phase = phase

    def snapshot(self) -> Dict[str, Any]:
        snap = {
            "id": self.id,
            "status": self.status,
            "gpus": list(self.gpus),
            "start_ts": round(self.start_ts, 3),
            "end_ts": round(self.end_ts, 3) if self.end_ts is not None else None,
            "rc": self.rc,
            "est_min": self.est_min,
            "progress": list(self.progress) if self.progress else None,
            "last_line": self.last_line,
            "log_mtime": round(self.log_mtime, 3) if self.log_mtime is not None else None,
            "artifact_dir": self.artifact_dir,
            "util_mean": self.util_mean(),
            "vram_peak": round(self.vram_peak, 1) if self.vram_peak is not None else None,
            "ram_peak": round(self.ram_peak, 2) if self.ram_peak is not None else None,
        }
        if self.status == "running":
            snap["phase"] = self.phase     # 每路各自的阶段（#684）：一路在下载、另一路在训练时看板分开判 noprogress 与 ETA
        return snap


class EphemeralTracker:
    """轻量心跳上报器，同时支撑 CLI 单任务/顺序多任务、batch --par 同实例多路并行（#684）、--keep-vm 交棒复用与 Notebook 上下文管理器。"""

    def __init__(
        self,
        *,
        url: Union[str, Sequence[str]],
        token: str,
        project: str,
        job: Optional[str] = None,
        host_id: Optional[str] = None,
        instance_id: Optional[str] = None,
        label: Optional[str] = None,
        est_min: Optional[float] = None,
        gpus: Optional[List[int]] = None,
        interval: float = DEFAULT_INTERVAL,
        sample_interval: float = DEFAULT_SAMPLE_INTERVAL,
        ttl_s: int = DEFAULT_TTL,
        drive_root: Optional[str] = None,
        artifact_dir: Optional[str] = None,
        local_paths: Optional[List[str]] = None,
        allow_unmounted: bool = False,
        ca: Optional[str] = None,
        unassign: bool = False,
        unassign_delay: float = 0.0,
        fail_grace: float = 0.0,
        phase: Optional[str] = None,
        keep_vm: bool = False,
        handover_grace: float = DEFAULT_HANDOVER_GRACE,
        merge_jobs: bool = False,
        task_total: Optional[int] = None,
        par: int = 1,
        queued_jobs: Optional[List[Dict[str, Any]]] = None,
        session_file: Optional[str] = None,
        started_at: Optional[float] = None,
        accel: Optional[str] = None,
        cu_rate: Optional[float] = None,
        job_ids_before: Optional[Sequence[str]] = None,
        push_timeout: float = DEFAULT_PUSH_TIMEOUT,
        start_wait: float = START_WAIT_S,
        finish_timeout: float = FINISH_TIMEOUT_S,
        finish_budget: float = FINISH_BUDGET_S,
        finish_lock_wait: float = FINISH_LOCK_WAIT_S,
        degraded_timeout: float = DEGRADED_TIMEOUT_S,
        degraded_budget: float = DEGRADED_BUDGET_S,
        degraded_lock_wait: float = DEGRADED_LOCK_WAIT_S,
        on_stop=None,
        poster=None,
        sampler=None,
        releaser=None,
    ) -> None:
        delay = _validate_nonneg_seconds(unassign_delay, "unassign_delay")
        fgrace = _validate_nonneg_seconds(fail_grace, "fail_grace")
        init_phase = normalize_phase(phase) or "running"
        hgrace = min(HANDOVER_MAX_S, _validate_nonneg_seconds(handover_grace, "handover_grace"))
        if task_total is not None:
            if isinstance(task_total, bool) or not isinstance(task_total, int) or task_total < 1 or task_total > JOBS_MAX:
                raise ValueError("task_total 必须为 1–{} 的正整数".format(JOBS_MAX))
        if isinstance(par, bool) or not isinstance(par, int) or par < 1 or par > PAR_MAX:
            raise ValueError("par 必须为 1–{} 的正整数".format(PAR_MAX))
        if queued_jobs is not None:
            q_cnt = sum(1 for qj in queued_jobs if isinstance(qj, dict) and qj.get("id") and qj.get("id") != job)
            if q_cnt + (1 if job else 0) > JOBS_MAX:
                raise ValueError("任务总数超过服务端单实例上限 {} 条".format(JOBS_MAX))
        check_drive_mount(drive_root, allow_unmounted=allow_unmounted)
        urls = _parse_url_items(url)
        if not urls:
            raise RuntimeError("未找到看板地址：请通过环境变量 LABMON_URL、Colab Secrets（LABMON_URL）或 --url 提供")
        self.urls: List[str] = urls
        self._url_idx: int = 0
        self.url: str = self.urls[0]
        self.token = token
        self.project = project
        self._poster = post_push if poster is None else poster
        self._poster_has_timeout, self._poster_has_ca = self._inspect_poster(self._poster)
        # 远程 stop 回调（#684 起可登记多个：batch --par 每路一个），只经 add_stop_hook / remove_stop_hook 增删
        self._stop_hooks: Tuple[Callable[[], None], ...] = (on_stop,) if on_stop is not None else ()
        self._hook_lock = threading.Lock()   # 增删在锁里换整个元组（并行各路线程同时登记/注销不互相覆盖）；调用时读快照不拿锁
        self._releaser = releaser   # 释放实例：缺省 unassign_runtime，colab relay 注入本机 colab stop（#577）
        self.ca = resolve_ca(ca) if ca is not None else None
        self.unassign_delay = delay
        self.unassign = bool(unassign) or (delay > 0.0)
        self.fail_grace = fgrace
        self.keep_vm = bool(keep_vm)
        self.handover_grace = hgrace
        self.merge_jobs = bool(merge_jobs)
        self.task_total: Optional[int] = int(task_total) if task_total is not None else None
        self.par = par
        self.session_file: Optional[str] = session_file
        self.cu_rate = cu_rate
        self.push_timeout = max(0.1, float(push_timeout))
        self.start_wait = max(0.0, float(start_wait))
        self.finish_timeout = max(0.1, float(finish_timeout))
        self.finish_budget = max(0.1, float(finish_budget))
        self.finish_lock_wait = max(0.0, float(finish_lock_wait))
        self.degraded_timeout = max(0.1, float(degraded_timeout))
        self.degraded_budget = max(0.1, float(degraded_budget))
        self.degraded_lock_wait = max(0.0, float(degraded_lock_wait))
        self._sampler = LocalSampler() if sampler is None else sampler
        init_gpus = self._sampler.gpus()
        self.accel = (accel or "").strip()[:32] or detect_accel(init_gpus)
        self.host_id = host_id or default_host_id(init_gpus, self.accel)
        self.instance_id = instance_id or ("run-" + secrets.token_hex(4))
        self.label = label or default_label(self.host_id, init_gpus, self.accel)
        self._default_gpus: List[int] = list(gpus) if gpus is not None else [g["index"] for g in init_gpus]
        self.interval = max(5.0, float(interval))
        self.sample_interval = max(1.0, min(float(sample_interval), self.interval))
        self.ttl_s = max(90, min(600, int(ttl_s)))
        self.drive_root = drive_root
        self.local_paths = local_paths

        self._lock = threading.Lock()
        self._push_lock = threading.Lock()
        self._inflight: Dict[str, threading.Thread] = {}   # 各入口超时放弃、还没返回的在线心跳请求（每个入口最多一个，#577）
        self._stop = threading.Event()
        self._remote_stop = threading.Event()
        self._delay_cancel = threading.Event()
        self._first_push_done = threading.Event()
        self.stop_reason: Optional[str] = None
        self._finished = False
        self._thread: Optional[threading.Thread] = None
        self._consec_fail: int = 0
        self._ever_ok: bool = False
        now0 = time.time()
        self.started_at = float(started_at) if started_at is not None else detect_started_at(now0)
        # 在跑的几路（#684）：单路时至多一个；构造时带了 job 的就是第一路
        self._active: List[_Job] = []
        if job:
            self._active.append(_Job(str(job), gpus=self._default_gpus, est_min=est_min, artifact_dir=artifact_dir,
                                     start_ts=now0, gen=1, phase=init_phase))
        self._released = False
        self._release_reason: Optional[str] = None
        self._grace_until: Optional[float] = None
        self._phase: str = init_phase
        self._handover_until: Optional[float] = None
        self._history_jobs: List[Dict[str, Any]] = []
        # 任务代次（#578）：每开跑一条任务加 1，记在那一路上（_Job.gen），终态未确认表按它认
        self._gen: int = 1 if job else 0
        # 终态已上报（#578）：已归档、还没被看板 200 确认的终态 {任务 id: 代次}；裁载荷时绝不删，确认后才按需裁
        self._unacked: Dict[str, int] = {}
        # 本实例（同 instance_id、含之前进程）开跑过的不同任务 id，与服务端按 id 计的 k/N 同一口径；续接时校正计划总数 N
        self.job_ids_before: List[str] = list(dict.fromkeys(str(x) for x in (job_ids_before or [])))[-JOBS_MAX:]
        self._job_ids: List[str] = list(self.job_ids_before)
        if job and str(job) not in self._job_ids:
            self._job_ids.append(str(job))
        self._queued_jobs: List[Dict[str, Any]] = []
        for qj in queued_jobs or []:
            if isinstance(qj, dict) and qj.get("id") and qj.get("id") != job:
                self._queued_jobs.append({
                    "id": str(qj["id"]),
                    "status": "queued",
                    "gpus": list(qj["gpus"]) if qj.get("gpus") is not None else list(self._default_gpus),
                    "est_min": qj.get("est_min"),
                    "artifact_dir": qj.get("artifact_dir"),
                })
        self._warned: set = set()
        # 10 秒高频轻采滑窗与运行期累计统计（均在 _lock 下维护；finish() 时冻结）
        self._bwin: Dict[str, List[Tuple[float, float]]] = {}
        self._last_gpus: List[Dict[str, Any]] = []
        self._last_cpu_pct: Optional[float] = None
        self._last_mem: Optional[Dict[str, float]] = None
        self._last_sample_t: Optional[float] = None
        self._last_push_mono: float = 0.0

    def _release(self) -> None:
        """释放实例的唯一入口：缺省 google.colab.runtime.unassign()，colab relay 换成本机 colab stop。"""
        if self._releaser is None:
            unassign_runtime()
        else:
            self._releaser()

    @property
    def stop_requested(self) -> bool:
        """是否已收到看板下发的单向远程安全停止指令（action == 'stop'）。"""
        return self._remote_stop.is_set()

    def cancel_unassign_delay(self) -> None:
        """中断当前宽限期等待并跳过自动释放（供外部信号或测试显式取消）。"""
        self._delay_cancel.set()

    def remaining_seconds(self, max_hours: float = DEFAULT_MAX_HOURS, now: Optional[float] = None) -> float:
        """返回当前实例距最长连续运行参考上限（默认 24h）的剩余秒数（下限 0.0）。"""
        return remaining_seconds(started_at=self.started_at, max_hours=max_hours, now=now)

    def add_stop_hook(self, fn: Callable[[], None]) -> None:
        """登记一个远程 stop 回调（每路在跑子进程一个，#684）；收到看板 stop 时逐个调用。"""
        with self._hook_lock:
            self._stop_hooks = self._stop_hooks + (fn,)

    def remove_stop_hook(self, fn: Callable[[], None]) -> None:
        with self._hook_lock:
            self._stop_hooks = tuple(h for h in self._stop_hooks if h is not fn)

    def _job_unlocked(self, job: Optional[_Job]) -> Optional[_Job]:
        """调用方没指明哪一路时取最早开跑、还在跑的那一路（单路时就是唯一那条）；指明的已结束则返回 None。"""
        if job is None:
            return self._active[0] if self._active else None
        return job if job in self._active else None

    @property
    def job_id(self) -> Optional[str]:
        """最早开跑、还在跑的那一路的任务 id（单路时即当前任务；没有在跑的为 None）。"""
        with self._lock:
            cur = self._job_unlocked(None)
            return cur.id if cur is not None else None

    def active_jobs(self) -> List[_Job]:
        with self._lock:
            return list(self._active)

    def progress(self, current: int, total: int, line: Optional[str] = None, *, job: Optional[_Job] = None) -> None:
        """手动更新一路任务的进度（Notebook 模式常用；不指明 job 时为最早那一路）。"""
        now = time.time()
        with self._lock:
            cur = self._job_unlocked(job)
            if cur is None:
                return
            if total > 0 and current >= 0:
                cur.progress = [int(current), int(total)]
            text = "PROGRESS {}/{}".format(int(current), int(total))
            if line:
                text = "{} {}".format(text, str(line).strip())
            cur.last_line = text[:LAST_LINE_MAX]
            cur.log_mtime = now

    def _phase_unlocked(self) -> str:
        """实例的阶段（#684）：有一路在 running 就是 running，否则取最早那一路的阶段；没有在跑的取实例自己的（交棒、保修）。"""
        if not self._active:
            return self._phase
        phs = [j.phase for j in self._active]
        return "running" if "running" in phs else phs[0]

    @property
    def phase(self) -> str:
        """返回当前运行阶段（provisioning/staging/running/grace）。"""
        with self._lock:
            return self._phase_unlocked()

    def set_phase(self, phase: str, *, push: bool = False, job: Optional[_Job] = None) -> str:
        """动态切换运行阶段（Notebook 或自定义脚本常用）：指明 job 时只切那一路，否则切实例与所有在跑的路；push=True 时立即触发一次在线心跳。"""
        norm = normalize_phase(phase, allow_none=False)
        assert norm is not None
        with self._lock:
            if job is None:
                self._phase = norm
                for jb in self._active:
                    jb.switch_phase(norm)
            elif job in self._active:
                job.switch_phase(norm)
        if push and not self._finished:
            self.heartbeat()
        return norm

    def feed_line(self, line: str, *, job: Optional[_Job] = None) -> None:
        """解析一行子进程输出，更新那一路的 PROGRESS、PHASE 与尾行（不指明 job 时为最早那一路；没有在跑的只认 PHASE 行切实例阶段）。"""
        clean = " ".join(str(line).splitlines()).strip()
        if not clean:
            return
        now = time.time()
        pr = parse_progress(clean)
        ph = parse_phase(clean)
        with self._lock:
            cur = self._job_unlocked(job)
            if cur is None:
                if ph is not None and job is None:
                    self._phase = ph
                return
            if ph is not None:                       # 先切阶段（切回 running 会清掉准备期进度），再记本行的进度：同一行带 PHASE 与 PROGRESS 时不丢（#576 审查）
                cur.switch_phase(ph)
            if pr is not None:
                cur.progress = pr
            cur.last_line = clean[:LAST_LINE_MAX]
            cur.log_mtime = now

    def _sample_once(self, now: Optional[float] = None, *, allow_grace: bool = False) -> None:
        """每 10 秒轻采 GPU/CPU/内存写入内存滑窗并累计各路运行期均值与峰值；finish() 后仅在失败保修期内刷新主机实时指标，任务统计始终冻结。
        同卡多路时每路记的是整卡显存与利用率（Colab 容器里看不到进程，没法按进程拆，#684）。"""
        if self._finished and not (allow_grace and self._grace_until is not None):
            return
        ts = time.time() if now is None else float(now)
        with self._lock:
            before = list(self._active)
        gpus = self._sampler.gpus()
        cpu_pct = self._sampler.cpu_pct()
        mem = self._sampler.mem()
        with self._lock:
            if self._finished and not (allow_grace and self._grace_until is not None):
                return
            self._last_gpus = [dict(g) for g in gpus]
            self._last_cpu_pct = cpu_pct
            self._last_mem = dict(mem) if mem is not None else None
            self._last_sample_t = ts
            for g in gpus:
                uid = str(g.get("uuid") or "GPU-{}".format(g.get("index", 0)))
                w = self._bwin.setdefault(uid, [])
                if g.get("util") is not None:
                    w.append((ts, float(g["util"])))
                w[:] = [x for x in w if ts - x[0] <= BUSY_WIN_S]
            # 采样途中开跑的那一路（采样前不在）不认这份样本；途中结束的已归档、不在 _active 里
            for jb in self._active:
                if not any(jb is b for b in before):
                    continue
                if jb.gpus:
                    gset = set(jb.gpus)
                    matched = [g for g in gpus if g.get("index") in gset]
                    utils = [float(g["util"]) for g in matched if g.get("util") is not None]
                    if utils:
                        u_avg = sum(utils) / float(len(utils))
                        jb.util_sum += u_avg
                        jb.util_cnt += 1
                        if jb.util_prev_t is not None and ts > jb.util_prev_t:
                            dt = ts - jb.util_prev_t
                            jb.util_s += u_avg * dt
                            jb.util_wall += dt
                        jb.util_prev_t = ts
                    if matched:
                        vram_now = sum(float(g.get("mem_used") or 0.0) for g in matched)
                        jb.vram_peak = max(jb.vram_peak or 0.0, vram_now)
                if mem is not None and mem.get("used_gb") is not None:
                    ram_now = float(mem["used_gb"])
                    jb.ram_peak = max(jb.ram_peak or 0.0, ram_now)

    def _archive_unlocked(self, jb: _Job) -> None:
        snap = jb.snapshot()
        self._history_jobs = [dict(x) for x in self._history_jobs if x.get("id") != snap["id"]]
        self._history_jobs.append(snap)
        if len(self._history_jobs) > JOBS_MAX:
            self._history_jobs = self._history_jobs[-JOBS_MAX:]
        if snap["status"] in ("done", "failed"):
            self._unacked[snap["id"]] = jb.gen
        kept = {x["id"] for x in self._history_jobs}
        self._unacked = {k: v for k, v in self._unacked.items() if k in kept}
        self._active = [x for x in self._active if x is not jb]

    def _settle_active_unlocked(self, *, ok: bool, rc: int, note: Optional[str], now: float, job: Optional[_Job] = None) -> None:
        """任务落终态并归档的唯一入口（finish_job / finish / 失败保修共用，#578）：归档后记为“终态未确认”。
        指明 job 时只落那一路，否则落所有还在跑的路（收尾时）。"""
        targets = [job] if job is not None else list(self._active)
        for jb in targets:
            if jb not in self._active:
                continue
            jb.status = "done" if ok else "failed"
            jb.rc = int(rc)
            jb.end_ts = now
            if note:
                jb.last_line = str(note)[:LAST_LINE_MAX]
                jb.log_mtime = now
            self._archive_unlocked(jb)

    def _save_session_unlocked(self) -> None:
        if not self.session_file:
            return
        _save_session_state(self.session_file, {
            "project": self.project,
            "host_id": self.host_id,
            "instance_id": self.instance_id,
            "started_at": round(self.started_at, 3),
            "label": self.label,
            "task_total": self.task_total,
            "accel": self.accel,
            "cu_rate": self.cu_rate,
            "job_ids": self._job_ids[-JOBS_MAX:],
        })

    def plan_jobs(self, job_ids: Sequence[str], *, batch: bool = False) -> None:
        """本进程要顺序跑这些任务时校正计划总数 N 的唯一实现（#578）。和服务端 k/N 一样按不同任务 id 计（同名重跑不算新任务）：
        续接时取 max(会话里或显式给的 N, 之前开跑过的 id ∪ 本次 id 的个数)；超过单实例上限 JOBS_MAX 直接拒绝。单任务 run 没声明 N 时不造 N。"""
        need = len(set(self.job_ids_before) | {str(x) for x in job_ids})
        if need > JOBS_MAX:
            raise ValueError("本实例已开跑 {} 条不同任务、加上本次共 {} 条，超过单实例上限 {} 条；请换新实例（release 后重开）".format(
                len(self.job_ids_before), need, JOBS_MAX))
        if self.task_total is not None or batch:
            self.task_total = max(self.task_total or 0, need)

    def begin_next_job(
        self,
        job: str,
        *,
        est_min: Optional[float] = None,
        gpus: Optional[List[int]] = None,
        artifact_dir: Optional[str] = None,
        phase: str = "running",
        push: bool = True,
    ) -> _Job:
        """在同一 host_id + instance_id 下开跑下一路任务并返回它（保留实例级 started_at 与 GPU 滑窗）。
        在跑的已满 par 路时顶掉最早那一路（单路时即原来的“切到下一条”，看板按“同实例已切换后续任务”结转它）。"""
        jid = str(job)
        with self._lock:
            pending_same = jid in self._unacked
            if self.par > 1 and any(jb.id == jid for jb in self._active):
                raise ValueError("任务 {} 正在这台实例上跑，不能同时再开一路同名任务".format(jid))
        # 同名重跑：服务端一个实例内一条 id 一条记录，靠“新 start_ts 晚于上次 end_ts”认出新一次运行，前提是上一次的终态已落下。
        # 先把上一次未确认的终态重发到看板确认；送不到就拒绝开跑，免得看板丢掉那次结果、新运行的耗时和峰值叠到旧记录上（#578）
        if pending_same and not self._push_until_acked({jid}, allow_finished=False):
            raise RuntimeError(
                "任务 {} 上一次运行的终态还没送到看板（收尾预算内重发未确认），同名重跑会让看板丢掉那次结果，已拒绝开跑；"
                "请检查看板地址与网络后重试，或换一个任务 id 再跑".format(jid)
            )
        with self._lock:
            prev = next((h for h in self._history_jobs if h.get("id") == jid), None)
        prev_ref = (prev.get("end_ts") or prev.get("start_ts")) if prev else None
        if prev_ref is not None:
            # 同名重跑太快：等到上次结束 RERUN_AFTER_END_S 之后再开跑，服务端才认得出这是新一次运行（见常量注释）
            wait = float(prev_ref) + RERUN_AFTER_END_S - time.time()
            if wait > 0.0:
                if wait > 1.0:
                    print("[labmon-ephemeral] 同名任务 {} 刚结束，等 {:.0f} 秒再重跑，让看板区分两次运行".format(jid, wait),
                          file=sys.stderr, flush=True)
                time.sleep(wait)
        norm_phase = normalize_phase(phase, allow_none=False)
        assert norm_phase is not None
        now = time.time()
        with self._lock:
            # 开跑前按服务端单次上报上限核对（不同任务 id：之前开跑过的 + 历史 + 排队 + 这条），超了就不开跑，不让任务体在心跳被 400 拒收时照跑（#578）
            ids = set(self._job_ids) | {h.get("id") for h in self._history_jobs} | {q.get("id") for q in self._queued_jobs} | {jid}
            if len(ids) > JOBS_MAX:
                raise ValueError("同一实例最多 {} 条不同任务，第 {} 条 {} 未开跑；请换新实例".format(JOBS_MAX, len(ids), jid))
            while len(self._active) >= self.par:
                self._active.pop(0)
            self._gen += 1
            if jid not in self._job_ids:
                self._job_ids.append(jid)
            jb = _Job(jid, gpus=list(gpus) if gpus is not None else list(self._default_gpus), est_min=est_min,
                      artifact_dir=artifact_dir, start_ts=now, gen=self._gen, phase=norm_phase)
            self._active.append(jb)
            self._queued_jobs = [q for q in self._queued_jobs if q.get("id") != jid]
            self._phase = norm_phase       # 新任务从 running 起，上一条留下的阶段（如 grace、staging）不带过来；要准备阶段就再打 PHASE 行（#576）
            self._grace_until = None
            self._handover_until = None
        if push and not self._finished:
            self.heartbeat()
        return jb

    def finish_job(
        self,
        *,
        ok: bool,
        rc: int = 0,
        note: Optional[str] = None,
        handover_grace: Optional[float] = None,
        push: bool = True,
        job: Optional[_Job] = None,
    ) -> None:
        """结束一路任务并归档（不指明 job 时为最早那一路），不关闭实例也不释放运行时，立即在线上报；没有别的路在跑时进入交棒待命。"""
        now = time.time()
        hgrace = None if handover_grace is None else min(HANDOVER_MAX_S, _validate_nonneg_seconds(handover_grace, "handover_grace"))
        with self._lock:
            cur = self._job_unlocked(job)
            if cur is not None:
                self._settle_active_unlocked(ok=ok, rc=rc, note=note, now=now, job=cur)
            self._grace_until = None
            self._handover_until = round(now + hgrace, 3) if (hgrace is not None and hgrace > 0.0) else None
        if push and not self._finished:
            self.heartbeat()

    def build_payload(self, *, closing: bool = False) -> Dict[str, Any]:
        return self._build_payload_acks(closing=closing)[0]

    def _build_payload_acks(self, *, closing: bool = False) -> Tuple[Dict[str, Any], Dict[str, int]]:
        """组一份心跳载荷，并返回其中带着的“终态未确认”任务 {id: 代次}，推送拿到 200 后据此确认（#578）。"""
        now = time.time()
        if not closing:
            need_sample = False
            in_grace = False
            with self._lock:
                in_grace = self._grace_until is not None and not self._active
                if in_grace or self._last_sample_t is None or (now - self._last_sample_t) >= min(2.0, self.sample_interval / 2.0):
                    need_sample = True
            if need_sample:
                self._sample_once(now=now, allow_grace=in_grace)
        storage = self._sampler.storage(self.drive_root, self.local_paths)
        with self._lock:
            ref_t = self._last_sample_t if (closing and self._last_sample_t is not None) else now
            gpus: List[Dict[str, Any]] = []
            for g in self._last_gpus:
                item = dict(g)
                uid = str(item.get("uuid") or "GPU-{}".format(item.get("index", 0)))
                w = self._bwin.get(uid) or []
                item["m10"] = _win_mean(w, ref_t, UTIL_WIN_S)
                item["h1"] = _win_mean(w, ref_t, BUSY_WIN_S)
                item["cov"] = int(round(max(0.0, ref_t - w[0][0]))) if w else 0
                gpus.append(item)
            cpu_pct = self._last_cpu_pct
            mem = dict(self._last_mem) if self._last_mem is not None else None
            active_snaps = [jb.snapshot() for jb in self._active]
            active_ids = {x["id"] for x in active_snaps}
            jobs_list: List[Dict[str, Any]] = [
                dict(j) for j in self._history_jobs if j.get("id") and j.get("id") not in active_ids
            ]
            jobs_list.extend(active_snaps)
            seen_ids = {j["id"] for j in jobs_list}
            for qj in self._queued_jobs:
                qid = qj.get("id")
                if qid and qid not in seen_ids:
                    seen_ids.add(qid)
                    jobs_list.append(dict(qj))
            has_running = any(j.get("status") == "running" for j in jobs_list)
            has_failed = any(j.get("status") == "failed" for j in jobs_list)
            grace_until = self._grace_until if (not closing and has_failed and not has_running) else None
            handover_until = self._handover_until if (not closing and grace_until is None and not has_running) else None
            merge_jobs = self.merge_jobs
            task_total = self.task_total
            phase = self._phase_unlocked() if not closing else None
            acks = {jid: g for jid, g in self._unacked.items() if jid not in active_ids}
        payload: Dict[str, Any] = {
            "project": self.project,
            "host_id": self.host_id,
            "instance_id": self.instance_id,
            "label": self.label,
            "ttl_s": self.ttl_s,
            "closing": closing,
            "client_t": round(now, 3),
            "started_at": round(self.started_at, 3),
            "accel": self.accel,
            "gpus": gpus,
            "cpu_pct": cpu_pct,
            "cpu_count": self._sampler.cpu_count(),
            "mem": mem,
            "storage": storage,
            "jobs": jobs_list,
        }
        if phase is not None:
            payload["phase"] = phase
        if merge_jobs:
            payload["merge_jobs"] = True
        if task_total is not None:
            payload["task_total"] = task_total
        payload["par"] = self.par          # 顺序也报 1：同实例先 --par 2 --keep-vm 再接顺序批次时，看板按这次的路数算（#684 审查）
        if grace_until is not None:
            payload["grace_until"] = round(grace_until, 3)
        if handover_until is not None:
            payload["handover_until"] = round(handover_until, 3)
        if closing:
            payload["released"] = bool(self._released)
            if self._release_reason:
                payload["release_reason"] = self._release_reason
        if self.cu_rate is not None:
            payload["cu_rate"] = self.cu_rate
        _fit_payload(payload, active_ids=active_ids, unacked=set(acks), merged=merge_jobs)
        return payload, acks

    @staticmethod
    def _inspect_poster(fn: Any) -> Tuple[bool, bool]:
        if fn is post_push:
            return True, True
        try:
            sig = inspect.signature(fn)
        except (TypeError, ValueError):
            return False, False
        params = sig.parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
        return (has_varkw or "timeout" in params), (has_varkw or "ca" in params)

    def _call_poster(self, target_url: str, payload: Dict[str, Any], timeout: float) -> Tuple[int, Dict[str, Any]]:
        kwargs: Dict[str, Any] = {}
        if self._poster_has_timeout:
            kwargs["timeout"] = max(0.1, float(timeout))
        if self.ca and self._poster_has_ca:
            kwargs["ca"] = self.ca
        return self._poster(target_url, self.token, payload, **kwargs)

    def _call_poster_bounded(
        self, target_url: str, payload: Dict[str, Any], timeout: float, *, one_inflight: bool = False
    ) -> Tuple[int, Dict[str, Any]]:
        """在独立 daemon 线程中执行上报并做墙钟截止时间等待，防止慢速流式响应或慢 DNS 绕过 socket timeout。

        one_inflight（在线心跳）：到期只放弃等待、线程不会被杀，所以每个入口最多留一个在途请求；上一个还没返回就不再发，
        按一次失败返回，由 push_once 转去下一个入口（#577）。在途请求返回后照常回收。终态上报不受此限，免得被卡住的旧心跳挡掉。
        """
        wait_s = max(0.05, float(timeout))
        if one_inflight:
            prev = self._inflight.get(target_url)
            if prev is not None and prev.is_alive():
                return 0, {"error": "上一个请求还在途，跳过这个入口"}
        done = threading.Event()
        box: List[Tuple[int, Dict[str, Any]]] = []

        def _worker() -> None:
            try:
                res = self._call_poster(target_url, payload, wait_s)
            except Exception as exc:  # noqa: BLE001
                res = (0, {"error": str(exc)})
            box.append(res)
            done.set()

        th = threading.Thread(target=_worker, name="labmon-ephemeral-post", daemon=True)
        th.start()
        if not done.wait(timeout=wait_s):
            if one_inflight:
                self._inflight[target_url] = th
            return 0, {"error": "request deadline exceeded"}
        if one_inflight:
            self._inflight.pop(target_url, None)
        return box[0] if box else (0, {"error": "empty response"})

    @staticmethod
    def _is_non_retryable_4xx(code: int, body: Optional[Dict[str, Any]] = None) -> bool:
        """4xx 鉴权/参数/冲突/载荷错误（除 429 限流外）不盲目切换其他入口或重试。

        备用看板回的 409（带 standby，#163）不算：请求没做，照下一个入口试（同 client.call 的切换语义，#577）。
        """
        if code == 409 and isinstance(body, dict) and body.get("standby"):
            return False
        return 400 <= code < 500 and code != 429

    def _is_degraded(self) -> bool:
        """运行期心跳已持续失联（连续失败达到门槛，或从未成功且已有失败）。"""
        return self._consec_fail >= DEGRADED_FAIL_STREAK or (not self._ever_ok and self._consec_fail >= 1)

    def heartbeat(self, *, within: Optional[float] = None, allow_finished: bool = False) -> Tuple[int, Dict[str, Any]]:
        """在线心跳（closing=False）的唯一发送入口（#577）：后台心跳循环、run / batch / attach 的立即上报（阶段切换、换任务、
        单条结束）、失败保修期、重发到确认与 colab relay 主循环都走这里。

        墙钟预算契约只在这里定（push_once 照办）：
        - 发送预算 B = push_timeout × 入口数（主备入口各轮得到一次）。从调用开始算，等锁用掉的从 B 里扣；
          载荷里的同步采样（nvidia-smi 慢时走满自身超时）不算进 B，采完 B 剩多少就还能发多久。
        - within（失败保修期、交棒确认、同名重跑前重发的剩余时间）是从调用开始算的绝对截止：等锁、采样、发送都从里面扣，
          上面按 B 算出的截止再被它封顶，所以采样慢时宁可这一跳不发也不越过调用方的截止；等完锁已没剩余时间就连采样也不做。
          采样一旦开始不中途打断，最多越过采样自身的超时（nvidia-smi 8 秒）。
        看板慢响应、慢 DNS 都不会卡住调用方（经 _call_poster_bounded）。换入口重发由 push_once 按 self.urls 轮换（备用看板的 409 照下一个入口试），
        relay 也把 client.toml 的各入口交给这里，不靠 client 自己的切换。
        """
        until = None if within is None else time.monotonic() + max(0.0, float(within))
        return self.push_once(
            closing=False, budget_s=self.push_timeout * max(1, len(self.urls)), until=until, allow_finished=allow_finished
        )

    def push_once(
        self,
        *,
        closing: bool = False,
        budget_s: Optional[float] = None,
        until: Optional[float] = None,
        allow_finished: bool = False,
    ) -> Tuple[int, Dict[str, Any]]:
        if not closing and budget_s is None:            # 在线心跳的墙钟上限只在 heartbeat 定（#577）：不带预算的调用也经它
            return self.heartbeat(allow_finished=allow_finished)
        trigger_stop = False
        code, body = 0, {}
        start_mono = time.monotonic()
        deadline: Optional[float] = None
        if closing:
            degraded_pre = self._is_degraded()
            eff_budget = budget_s if budget_s is not None else (self.degraded_budget if degraded_pre else self.finish_budget)
            deadline = start_mono + max(0.1, float(eff_budget))
            lock_cap = self.degraded_lock_wait if degraded_pre else self.finish_lock_wait
            lock_wait = min(lock_cap, max(0.0, deadline - time.monotonic()))
            if not self._push_lock.acquire(timeout=lock_wait):
                _clear_session_state(self.session_file)
                print(
                    "[labmon-ephemeral] 终态上报已降级跳过：在途心跳超时未返回，直接继续收尾",
                    file=sys.stderr,
                    flush=True,
                )
                return 0, {"error": "degraded_lock_timeout"}
        else:
            net_budget = max(0.05, float(budget_s))     # 在线心跳：契约见 heartbeat
            deadline = start_mono + net_budget if until is None else min(start_mono + net_budget, until)
            lock_wait = max(0.0, deadline - time.monotonic())
            if not self._push_lock.acquire(timeout=lock_wait):
                print(
                    "[labmon-ephemeral] 心跳已按墙钟预算跳过：在途心跳超时未返回",
                    file=sys.stderr,
                    flush=True,
                )
                return 0, {"error": "grace_lock_timeout"}

        try:
            if not closing and self._finished and not allow_finished:
                return 0, {}
            if until is not None and until - time.monotonic() <= 0.05:   # 等锁已用完调用方的剩余时间：不再采样、不发
                return 0, {"error": "调用方剩余时间已用完"}
            degraded = self._is_degraded()
            if closing and degraded and budget_s is None:
                deadline = min(deadline, time.monotonic() + self.degraded_budget) if deadline is not None else (
                    time.monotonic() + self.degraded_budget
                )
            build_t0 = time.monotonic()
            payload, acks = self._build_payload_acks(closing=closing)
            if not closing:                             # 同步采样不算发送预算（等锁已用的仍扣），再按调用方截止封顶
                deadline = start_mono + net_budget + (time.monotonic() - build_t0)
                if until is not None:
                    deadline = min(deadline, until)
            retries = (1 if degraded else FINISH_RETRIES) if closing else 1
            per_try_timeout = (self.degraded_timeout if degraded else self.finish_timeout) if closing else self.push_timeout
            n_urls = len(self.urls)
            succeeded = False
            non_retryable = False
            for attempt in range(retries):
                start_idx = self._url_idx
                for offset in range(n_urls):
                    rem = deadline - time.monotonic()
                    if rem <= 0.05:
                        break
                    req_timeout = min(per_try_timeout, rem)
                    idx = (start_idx + offset) % n_urls
                    target_url = self.urls[idx]
                    req_payload = dict(payload)
                    req_payload["client_t"] = round(time.time(), 3)
                    code, body = self._call_poster_bounded(target_url, req_payload, req_timeout, one_inflight=not closing)
                    if code == 200:
                        succeeded = True
                        if idx != self._url_idx:
                            print(
                                "[labmon-ephemeral] 已切换并记住健康入口：{}".format(target_url),
                                file=sys.stderr,
                                flush=True,
                            )
                        self._url_idx = idx
                        self.url = target_url
                        self._consec_fail = 0
                        if not self._ever_ok:
                            print("[labmon-ephemeral] {} 看板已收到心跳（project={}，host_id={}，instance_id={}）".format(
                                ONLINE_MARK, self.project, self.host_id, self.instance_id), file=sys.stderr, flush=True)
                        self._ever_ok = True
                        with self._lock:              # 终态已上报：只认这份载荷里带的那一代，期间同名重跑的新终态不被误确认
                            for jid, g in acks.items():
                                if self._unacked.get(jid) == g:
                                    del self._unacked[jid]
                        for w in body.get("warnings") or []:
                            if w not in self._warned:
                                self._warned.add(w)
                                print("[labmon-ephemeral] 警告：{}".format(w), file=sys.stderr, flush=True)
                        if not closing and body.get("action") == "stop":
                            if not self._remote_stop.is_set():
                                self._remote_stop.set()
                                self.stop_reason = "看板远程停止"
                                trigger_stop = True
                        break
                    if self._is_non_retryable_4xx(code, body):
                        non_retryable = True
                        print(
                            "[labmon-ephemeral] 上报被拒（HTTP {}）：{}".format(code, body.get("error") or body),
                            file=sys.stderr,
                            flush=True,
                        )
                        break
                    if code == 429:
                        break
                if succeeded or non_retryable:
                    break
                if attempt + 1 < retries:
                    if deadline is not None:
                        rem = deadline - time.monotonic()
                        if rem <= 0.2:
                            break
                        sleep_s = min(FINISH_BACKOFF_S * (attempt + 1), max(0.0, rem - 0.1))
                    else:
                        sleep_s = FINISH_BACKOFF_S * (attempt + 1)
                    if sleep_s > 0.0:
                        time.sleep(sleep_s)
            if not succeeded and not non_retryable:
                if code == 0 or code >= 500:
                    self._consec_fail += 1
                if closing:
                    print(
                        "[labmon-ephemeral] 终态上报未成功（HTTP {}，已按防阻塞预算降级）：{}".format(
                            code, body.get("error") or body
                        ),
                        file=sys.stderr,
                        flush=True,
                    )
                else:
                    print(
                        "[labmon-ephemeral] 上报未成功（HTTP {}）：{}".format(code, body.get("error") or body),
                        file=sys.stderr,
                        flush=True,
                    )
        finally:
            if closing:
                # 任何发出 closing=True 的路径统一清理本地交棒会话文件，防已关闭 instance_id 被后续进程续接导致静默吞心跳
                _clear_session_state(self.session_file)
            self._push_lock.release()
        if trigger_stop:
            print("[labmon-ephemeral] 收到看板远程停止指令，正在优雅终止并准备释放运行时…", file=sys.stderr, flush=True)
            for cb in self._stop_hooks:
                try:
                    cb()
                except Exception as exc:  # noqa: BLE001
                    print("[labmon-ephemeral] 执行远程停止回调失败：{}".format(exc), file=sys.stderr, flush=True)
        return code, body

    def start(self) -> None:
        self._finished = False
        self._first_push_done.clear()
        self._sample_once()
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="labmon-ephemeral-hb", daemon=True)
        self._thread.start()
        if self.start_wait > 0.0:
            self._first_push_done.wait(timeout=self.start_wait)

    def _loop(self) -> None:
        try:
            if not self._finished and not self._stop.is_set():
                self.heartbeat()
            self._last_push_mono = time.monotonic()
        finally:
            self._first_push_done.set()
        step = min(self.sample_interval, self.interval)
        while not self._stop.wait(step):
            if self._finished:
                break
            self._sample_once()
            now_m = time.monotonic()
            if now_m - self._last_push_mono >= self.interval - 1e-6:
                self.heartbeat()
                self._last_push_mono = time.monotonic()

    def _finish_fail_grace(self, *, rc: int, eff_note: Optional[str]) -> None:
        """非零退出且启用 --fail-grace：先在线上报 failed+grace_until 唤醒看板，再保持心跳等待接管/远程停止/超时自动释放。"""
        now = time.time()
        deadline_mono = time.monotonic() + self.fail_grace
        grace_until = round(now + self.fail_grace, 3)
        with self._lock:
            self._finished = True
            self._settle_active_unlocked(ok=False, rc=rc, note=eff_note, now=now)
            self._grace_until = grace_until
            self._phase = "grace"
            self._released = False
            self._release_reason = None
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=min(0.2, max(0.0, deadline_mono - time.monotonic())))
        # 立即发送一次受保修预算约束的 closing=False 在线心跳，触发任务失败告警唤醒 labmon wait 并携带 grace_until
        first_rem = deadline_mono - time.monotonic()
        if first_rem > 0.05:
            self.heartbeat(within=first_rem, allow_finished=True)
        d_str = _fmt_delay_s(self.fail_grace)
        print(
            "[labmon-ephemeral] 任务非零退出（rc={}），进入 {} 秒失败热停保修期"
            "（Ctrl+C/SIGTERM 可接管修 bug 保留实例；网页「停止实例」可提前止损；超时将自动释放运行时）…".format(
                int(rc), d_str
            ),
            file=sys.stderr,
            flush=True,
        )
        cancelled = self._delay_cancel.is_set()
        if not self.stop_requested and not cancelled:
            is_main = threading.current_thread() is threading.main_thread()
            prev_term = signal.getsignal(signal.SIGTERM) if is_main else None
            prev_int = signal.getsignal(signal.SIGINT) if is_main else None

            def _on_grace_sig(_signum: int, _frame: Any) -> None:
                self.cancel_unassign_delay()

            if is_main:
                signal.signal(signal.SIGTERM, _on_grace_sig)
                signal.signal(signal.SIGINT, _on_grace_sig)
            try:
                while not self.stop_requested and not self._delay_cancel.is_set():
                    rem = deadline_mono - time.monotonic()
                    if rem <= 0.0:
                        break
                    step = min(self.interval, rem)
                    if self._delay_cancel.wait(step):
                        break
                    if self.stop_requested or self._delay_cancel.is_set():
                        break
                    rem_push = deadline_mono - time.monotonic()
                    if rem_push <= 0.05:
                        break
                    self.heartbeat(within=rem_push, allow_finished=True)
            except KeyboardInterrupt:
                cancelled = True
            finally:
                if is_main:
                    signal.signal(signal.SIGTERM, prev_term)
                    signal.signal(signal.SIGINT, prev_int)
        cancelled = cancelled or self._delay_cancel.is_set()

        if self.stop_requested:
            rel_reason = "看板远程停止并释放"
            do_unassign = True
        elif cancelled:
            rel_reason = "失败保修期已接管，保留实例"
            do_unassign = False
        else:
            rel_reason = "失败保修期满自动释放（--fail-grace）"
            do_unassign = True

        if (not do_unassign) and self.keep_vm:
            now_end = time.time()
            with self._lock:
                self._grace_until = None
                self._handover_until = round(now_end + self.handover_grace, 3) if self.handover_grace > 0.0 else None
                self._released = False
                self._release_reason = None
                self._save_session_unlocked()
            self._push_handover()
            if self.stop_requested:
                self._release_on_remote_stop()
                return
            print("[labmon-ephemeral] 失败保修期已接管，保持在线交棒待命（--keep-vm），跳过自动释放", file=sys.stderr, flush=True)
            return

        with self._lock:
            self._grace_until = None
            self._handover_until = None
            self._released = True
            self._release_reason = rel_reason
        self.push_once(closing=True)
        if do_unassign:
            _clear_session_state(self.session_file)
            self._release()
        else:
            print("[labmon-ephemeral] 失败保修期已接管，跳过自动释放，保留实例", file=sys.stderr, flush=True)

    def _push_until_acked(self, ids: Optional[set] = None, *, allow_finished: bool = True) -> bool:
        """在收尾预算内（持续失联时用降级预算）重发在线心跳，直到这些任务（缺省全部）的终态都被看板确认的唯一实现（#578）。
        交棒最后一跳与同名重跑前都用它；至少发一跳。返回是否都已确认。"""
        deadline = time.monotonic() + (self.degraded_budget if self._is_degraded() else self.finish_budget)
        attempt = 0
        while True:
            code, body = self.heartbeat(within=deadline - time.monotonic(), allow_finished=allow_finished)
            with self._lock:
                pending = set(self._unacked) if ids is None else (ids & set(self._unacked))
            if code == 200 and not pending:
                return True
            if self.stop_requested or self._is_non_retryable_4xx(code, body):
                return not pending
            attempt += 1
            pause = min(FINISH_BACKOFF_S * attempt, deadline - time.monotonic() - 0.1)
            if pause <= 0.0:
                return not pending
            time.sleep(pause)

    def _push_handover(self) -> None:
        """进程收尾、实例留着交棒（--keep-vm）时的最后一跳：没送到看板就会把刚结束的任务当成失联结转 failed，所以重发到确认。"""
        self._push_until_acked()

    def _release_on_remote_stop(self) -> None:
        """交棒待命心跳才第一次带回远程 stop（--keep-vm）：补发 closing=True、released=True，清会话并释放实例（#578 审查）。"""
        with self._lock:
            self._grace_until = None
            self._handover_until = None
            self._released = True
            self._release_reason = "看板远程停止并释放"
        self.push_once(closing=True)
        _clear_session_state(self.session_file)
        self._release()

    def finish(
        self,
        *,
        ok: bool,
        rc: int = 0,
        note: Optional[str] = None,
        release_reason: Optional[str] = None,
    ) -> None:
        self._stop.set()
        eff_note = note if note is not None else self.stop_reason
        if (not ok) and self.fail_grace > 0.0 and not self.stop_requested:
            self._finish_fail_grace(rc=rc, eff_note=eff_note)
            return
        if self.keep_vm and not self.stop_requested:
            now = time.time()
            with self._lock:
                self._finished = True
                self._settle_active_unlocked(ok=ok, rc=rc, note=eff_note, now=now)
                self._grace_until = None
                self._handover_until = round(now + self.handover_grace, 3) if self.handover_grace > 0.0 else None
                self._released = False
                self._release_reason = None
                self._save_session_unlocked()
            self._push_handover()
            if self._thread and self._thread.is_alive():
                self._thread.join(timeout=0.2)
            if self.stop_requested:                  # 交棒心跳才带回远程 stop：转入关闭并释放，不留着空烧
                self._release_on_remote_stop()
                return
            g_str = _fmt_delay_s(self.handover_grace)
            print(
                "[labmon-ephemeral] 任务已结束（rc={}），已启用 --keep-vm 保持实例在线交棒待命（宽限 {} 秒，不释放实例；"
                "同 host_id={} 可直接续跑后续任务，或运行 release 收尾释放）".format(int(rc), g_str, self.host_id),
                file=sys.stderr,
                flush=True,
            )
            return
        if self.stop_requested:
            rel_reason = "看板远程停止并释放"
        elif release_reason:
            rel_reason = str(release_reason)
        elif self.unassign and self.unassign_delay > 0.0:
            d_str = _fmt_delay_s(self.unassign_delay)
            rel_reason = (
                "任务完成，将于 {} 秒后自动释放（--unassign-delay）".format(d_str)
                if ok
                else "任务退出，将于 {} 秒后自动释放（--unassign-delay）".format(d_str)
            )
        elif self.unassign:
            rel_reason = "任务完成并释放（--unassign）" if ok else "任务退出并释放（--unassign）"
        else:
            rel_reason = "任务正常结束" if ok else "任务已退出结束"
        with self._lock:
            self._finished = True
            self._settle_active_unlocked(ok=ok, rc=rc, note=eff_note, now=time.time())
            self._grace_until = None
            self._handover_until = None
            self._released = True
            self._release_reason = rel_reason
        # _push_lock 在防阻塞预算内等待在途普通心跳返回后，再发送最终 closing=True 状态
        self.push_once(closing=True)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=0.2)
        _clear_session_state(self.session_file)
        if self.stop_requested:
            self._release()
        elif self.unassign:
            if self.unassign_delay > 0.0:
                d_str = _fmt_delay_s(self.unassign_delay)
                print(
                    "[labmon-ephemeral] 终态已上报，等待 {} 秒宽限期供拉取产物（超时将自动释放运行时，Ctrl+C/SIGTERM 可中断跳过释放）…".format(d_str),
                    file=sys.stderr,
                    flush=True,
                )
                try:
                    cancelled = self._delay_cancel.wait(self.unassign_delay)
                except KeyboardInterrupt:
                    print("[labmon-ephemeral] 宽限等待已中断，跳过自动释放", file=sys.stderr, flush=True)
                    return
                if cancelled:
                    print("[labmon-ephemeral] 宽限等待已取消，跳过自动释放", file=sys.stderr, flush=True)
                    return
            self._release()


@contextlib.contextmanager
def track(
    *,
    project: str,
    job: str,
    url: Optional[Union[str, Sequence[str]]] = None,
    token: Optional[str] = None,
    host_id: Optional[str] = None,
    instance_id: Optional[str] = None,
    label: Optional[str] = None,
    est_min: Optional[float] = None,
    gpus: Optional[List[int]] = None,
    interval: float = DEFAULT_INTERVAL,
    ttl_s: int = DEFAULT_TTL,
    drive_root: Optional[str] = None,
    artifact_dir: Optional[str] = None,
    local_paths: Optional[List[str]] = None,
    allow_unmounted: bool = False,
    ca: Optional[str] = None,
    unassign: bool = False,
    unassign_delay: float = 0.0,
    fail_grace: float = 0.0,
    phase: Optional[str] = None,
    keep_vm: bool = False,
    handover_grace: float = DEFAULT_HANDOVER_GRACE,
    merge_jobs: bool = False,
    task_total: Optional[int] = None,
    session_file: Optional[str] = None,
    started_at: Optional[float] = None,
    accel: Optional[str] = None,
    cu_rate: Optional[float] = None,
    poster=None,
):
    """Notebook 上下文管理器：自动启动后台心跳并在退出或异常时上报终态。"""
    tr = EphemeralTracker(
        url=resolve_urls(url),
        token=resolve_token(token),
        project=project,
        job=job,
        host_id=host_id,
        instance_id=instance_id,
        label=label,
        est_min=est_min,
        gpus=gpus,
        interval=interval,
        ttl_s=ttl_s,
        drive_root=drive_root,
        artifact_dir=artifact_dir,
        local_paths=local_paths,
        allow_unmounted=allow_unmounted,
        ca=resolve_ca(ca),
        unassign=unassign,
        unassign_delay=unassign_delay,
        fail_grace=fail_grace,
        phase=phase,
        keep_vm=keep_vm,
        handover_grace=handover_grace,
        merge_jobs=merge_jobs,
        task_total=task_total,
        session_file=session_file,
        started_at=started_at,
        accel=accel,
        cu_rate=cu_rate,
        poster=poster,
    )
    tr.start()
    try:
        yield tr
    except BaseException as exc:
        tr.finish(ok=False, rc=1, note="{}: {}".format(type(exc).__name__, exc))
        raise
    else:
        tr.finish(ok=True, rc=0)


class EphemeralSession:
    """同一 host_id / instance_id 上顺序运行多条任务的上下文会话（Notebook/Python 模式，#578）。"""

    def __init__(self, tracker: EphemeralTracker) -> None:
        self.tracker = tracker
        # 按任务 id 记最终结果（与看板 k/N 同口径）：失败后同名重试成功就不再算失败
        self._failed_ids: set = set()

    @property
    def stop_requested(self) -> bool:
        return self.tracker.stop_requested

    @contextlib.contextmanager
    def job(
        self,
        job_id: str,
        *,
        est_min: Optional[float] = None,
        gpus: Optional[List[int]] = None,
        artifact_dir: Optional[str] = None,
    ):
        self.tracker.begin_next_job(job_id, est_min=est_min, gpus=gpus, artifact_dir=artifact_dir, push=True)
        try:
            yield self.tracker
        except BaseException as exc:
            self._failed_ids.add(str(job_id))
            self.tracker.finish_job(
                ok=False,
                rc=1,
                note="{}: {}".format(type(exc).__name__, exc),
                handover_grace=self.tracker.handover_grace,
                push=True,
            )
            raise
        else:
            self._failed_ids.discard(str(job_id))
            self.tracker.finish_job(
                ok=True,
                rc=0,
                handover_grace=self.tracker.handover_grace,
                push=True,
            )


@contextlib.contextmanager
def session(
    *,
    project: str,
    url: Optional[Union[str, Sequence[str]]] = None,
    token: Optional[str] = None,
    host_id: Optional[str] = None,
    instance_id: Optional[str] = None,
    label: Optional[str] = None,
    gpus: Optional[List[int]] = None,
    interval: float = DEFAULT_INTERVAL,
    ttl_s: int = DEFAULT_TTL,
    drive_root: Optional[str] = None,
    local_paths: Optional[List[str]] = None,
    allow_unmounted: bool = False,
    ca: Optional[str] = None,
    unassign: bool = False,
    unassign_delay: float = 0.0,
    fail_grace: float = 0.0,
    keep_vm: bool = False,
    handover_grace: float = DEFAULT_HANDOVER_GRACE,
    task_total: Optional[int] = None,
    queued_jobs: Optional[List[Dict[str, Any]]] = None,
    started_at: Optional[float] = None,
    accel: Optional[str] = None,
    cu_rate: Optional[float] = None,
    poster=None,
):
    """Notebook 多任务会话上下文：全程保持单一 host_id 心跳，交棒期不掉线，退出块统一释放。"""
    tr = EphemeralTracker(
        url=resolve_urls(url),
        token=resolve_token(token),
        project=project,
        job=None,
        host_id=host_id,
        instance_id=instance_id,
        label=label,
        gpus=gpus,
        interval=interval,
        ttl_s=ttl_s,
        drive_root=drive_root,
        local_paths=local_paths,
        allow_unmounted=allow_unmounted,
        ca=resolve_ca(ca),
        unassign=unassign,
        unassign_delay=unassign_delay,
        fail_grace=fail_grace,
        keep_vm=keep_vm,
        handover_grace=handover_grace,
        merge_jobs=True,                # 多任务：已确认的旧终态可从心跳里裁掉，看板按同实例合并保留（#578）
        task_total=task_total,
        queued_jobs=queued_jobs,
        started_at=started_at,
        accel=accel,
        cu_rate=cu_rate,
        poster=poster,
    )
    sess = EphemeralSession(tr)
    tr.start()
    try:
        yield sess
    except BaseException as exc:
        tr.finish(ok=False, rc=1, note="{}: {}".format(type(exc).__name__, exc))
        raise
    else:
        tr.finish(ok=(not sess._failed_ids), rc=(1 if sess._failed_ids else 0))


class _SignalRelay:
    """本地 SIGINT/SIGTERM 的唯一中转（run 与 batch 共用，#578）：整段只装一次处理器。
    有在跑子进程时转给它们（batch --par 时每路一个，全部转，#684；子进程刚起、心跳还在起步时到的信号也一样）；进了统一收尾就改为取消自动释放（宽限期 Ctrl+C 跳过释放）；
    其余时刻（任务之间）只记下，由批次循环在开下一条前检查。处理器本身不拿锁（信号在主线程任意字节码之间到达），子进程终止函数用可重入锁。"""

    def __init__(self, tracker: EphemeralTracker) -> None:
        self.tracker = tracker
        self.sig = 0
        self.in_finish = False
        self._targets: Tuple[Callable[[int], None], ...] = ()
        self._reg_lock = threading.Lock()   # attach/detach 在锁里换整个元组（并行各路线程交错登记不丢）；处理器只读快照、不拿锁
        self._prev: Optional[Tuple[Any, Any]] = None

    def install(self) -> "_SignalRelay":
        if threading.current_thread() is threading.main_thread():
            self._prev = (signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT))
            signal.signal(signal.SIGTERM, self._on_signal)
            signal.signal(signal.SIGINT, self._on_signal)
        return self

    def restore(self) -> None:
        if self._prev is not None:
            signal.signal(signal.SIGTERM, self._prev[0])
            signal.signal(signal.SIGINT, self._prev[1])
            self._prev = None

    def _on_signal(self, signum: int, _frame: Any) -> None:
        self.sig = self.sig or signum
        targets = self._targets
        for target in targets:
            target(signum)
        if not targets and self.in_finish:
            self.tracker.cancel_unassign_delay()

    def attach(self, target: Callable[[int], None]) -> None:
        """登记一个在跑子进程的终止函数；登记前已经到的信号立刻补转。"""
        with self._reg_lock:
            self._targets = self._targets + (target,)
        if self.sig:
            target(self.sig)

    def detach(self, target: Optional[Callable[[int], None]] = None) -> None:
        """注销这个子进程的终止函数；不指明时全部注销。"""
        with self._reg_lock:
            self._targets = () if target is None else tuple(t for t in self._targets if t is not target)

    def finish(self, **kw: Any) -> None:
        """进统一收尾：之后的本地信号只取消宽限期里的自动释放。"""
        self.detach()
        self.in_finish = True
        self.tracker.finish(**kw)


_ECHO_LOCK = threading.Lock()      # batch --par 各路线程往终端透传输出时一行一锁，行不交错（#684）


def _exec_one_subproc(
    cmd: List[str],
    tracker: EphemeralTracker,
    *,
    relay: Optional[_SignalRelay] = None,
    log_file: Optional[str] = None,
    grace_s: float = DEFAULT_GRACE,
    start_tracker: bool = False,
    job: Optional[_Job] = None,
    echo_prefix: str = "",
) -> int:
    """单条实验子进程执行核（run 与 batch 共用唯一实现，batch --par 时每路在自己的线程里各跑一个）：透传输出、捕获 PROGRESS、转发本地信号与远程 stop。
    本地信号经 relay 转发，先登记终止函数再起心跳；收到的本地信号记在 relay.sig。不传 relay 时自己装一个、返回前还原。
    job 指明输出记到哪一路（缺省最早那一路）；echo_prefix 加在终端透传的每行前（并行时分得清是哪一路，日志文件不加）。"""
    if not cmd:
        raise RuntimeError("请提供要执行的命令（在 -- 之后）")
    own_relay = relay is None
    rl = relay if relay is not None else _SignalRelay(tracker).install()
    log_fh = None
    try:
        log_fh = open(log_file, "a", encoding="utf-8") if log_file else None
        sub_env = dict(os.environ)
        proj_root = (sub_env.get("LABMON_PROJ") or "").strip() or os.getcwd()
        _load_worker_pure().apply_task_env(
            sub_env,
            proj_root,
            tracker.drive_root,
            case_insensitive=(os.name == "nt"),
        )
        try:
            proc = subprocess.Popen(
                cmd,
                env=sub_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                errors="replace",          # 实验输出夹着非法字节时照常透传，不让监控本身出错（#684 审查）
                bufsize=1,
                start_new_session=(os.name == "posix"),
            )
        except OSError as e:
            # 命令不存在或没有执行权限：按任务失败（127/126）交回调用方，走统一收尾（finish / --continue-on-fail / 失败保修 / 释放），
            # 不让异常跳过收尾把实例留着空烧（#578 审查）
            msg = "命令启动失败：{}".format(e)
            print("[labmon-ephemeral] " + echo_prefix + msg, file=sys.stderr, flush=True)
            tracker.feed_line(msg, job=job)
            if log_fh:
                log_fh.write(msg + "\n")
            return 126 if isinstance(e, PermissionError) else 127

        sig_caught = [0]
        stop_deadline: List[Optional[float]] = [None]
        grace_timer: List[Optional[threading.Timer]] = [None]
        stop_lock = threading.RLock()      # 主线程的信号处理器可能在主线程持锁时重入

        def _pgroup_alive() -> bool:
            try:
                os.killpg(proc.pid, 0)
                return True
            except ProcessLookupError:
                return False
            except OSError:
                return False

        def _kill_proc() -> None:
            if os.name == "posix":
                # shell 包装（bash -c）先被 SIGTERM 退出时，子进程仍可能存活在同一进程组并持有 stdout 管道，
                # 不能因 proc.poll() 非空就跳过 SIGKILL（#706 审查 P1）
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    if proc.poll() is None:
                        try:
                            proc.kill()
                        except OSError:
                            pass
                return
            if proc.poll() is not None:
                return
            try:
                proc.kill()
            except OSError:
                pass

        def _wait_pgroup_and_kill() -> None:
            """POSIX 下 shell 已先退出但进程组仍有子进程（如输出重定向后正在写 checkpoint）时，
            等满剩余宽限期或直到进程组自然退出后再发 SIGKILL（#706 复审 P1）。"""
            if os.name != "posix" or not _pgroup_alive():
                return
            dl = stop_deadline[0]
            if dl is None:
                dl = time.monotonic() + max(0.05, float(grace_s))
            while _pgroup_alive():
                rem = dl - time.monotonic()
                if rem <= 0.0:
                    _kill_proc()
                    break
                time.sleep(min(0.05, rem))

        def _trigger_stop(signum: int) -> None:
            with stop_lock:
                sig_caught[0] = signum
                alive = proc.poll() is None
                signaled = False
                if os.name == "posix":
                    try:
                        os.killpg(proc.pid, signal.SIGTERM)
                        signaled = True
                    except OSError:
                        if alive:
                            try:
                                proc.terminate()
                                signaled = True
                            except OSError:
                                pass
                elif alive:
                    try:
                        proc.terminate()
                        signaled = True
                    except OSError:
                        pass
                if signaled and grace_timer[0] is None:
                    eff_g = max(0.05, float(grace_s))
                    stop_deadline[0] = time.monotonic() + eff_g
                    tm = threading.Timer(eff_g, _kill_proc)
                    tm.daemon = True
                    tm.start()
                    grace_timer[0] = tm

        def _remote_stop() -> None:
            _trigger_stop(signal.SIGTERM)

        tracker.add_stop_hook(_remote_stop)
        try:
            rl.attach(_trigger_stop)
            if start_tracker:
                tracker.start()
            if tracker.stop_requested:
                _trigger_stop(signal.SIGTERM)
            assert proc.stdout is not None
            for line in proc.stdout:
                with _ECHO_LOCK:
                    sys.stdout.write(echo_prefix + line if echo_prefix else line)
                    sys.stdout.flush()
                if log_fh is not None:
                    log_fh.write(line)
                    log_fh.flush()
                tracker.feed_line(line, job=job)
            try:
                rc = proc.wait(timeout=grace_s if sig_caught[0] else None)
            except subprocess.TimeoutExpired:
                _kill_proc()
                rc = proc.wait()
        except KeyboardInterrupt:          # 非主线程或处理器没装上时的兜底
            rl.sig = rl.sig or signal.SIGINT
            _trigger_stop(signal.SIGINT)
            try:
                rc = proc.wait(timeout=grace_s)
            except subprocess.TimeoutExpired:
                _kill_proc()
                rc = proc.wait()
        finally:
            if proc.poll() is None:
                # 监控本身出错（日志写不进去等）时异常照常往上抛，但先停下并回收子进程：
                # 否则调用方按这路已结束收尾或补位，原进程还占着卡（#684 审查）
                _trigger_stop(signal.SIGTERM)
                try:
                    proc.wait(timeout=grace_s)
                except subprocess.TimeoutExpired:
                    _kill_proc()
                    proc.wait()
            elif sig_caught[0] and os.name == "posix":
                _wait_pgroup_and_kill()
            rl.detach(_trigger_stop)
            tracker.remove_stop_hook(_remote_stop)
            if grace_timer[0] is not None:
                grace_timer[0].cancel()
            if proc.stdout is not None:
                proc.stdout.close()
    finally:
        if log_fh is not None:
            log_fh.close()
        if own_relay:
            rl.restore()

    if rc < 0:
        rc = 128 + abs(rc)
    return rc


def run_command_wrapped(
    cmd: List[str],
    tracker: EphemeralTracker,
    *,
    log_file: Optional[str] = None,
    grace_s: float = DEFAULT_GRACE,
) -> int:
    """运行实验子进程，实时透传输出、捕获 PROGRESS，并在收到 SIGTERM 或看板远程停止时透传并等待子进程回写 checkpoint。"""
    relay = _SignalRelay(tracker).install()
    try:
        rc = _exec_one_subproc(cmd, tracker, relay=relay, log_file=log_file, grace_s=grace_s, start_tracker=True)
        relay.finish(ok=(rc == 0), rc=rc)
    finally:
        relay.restore()
    return rc


_WORST_TS = 9999999999.999


def check_batch_payload(tasks: Sequence[Dict[str, Any]], tracker: EphemeralTracker) -> None:
    """batch 启动前的唯一校验（#578）：校正计划总数 N（续接时取 max(N, 之前已开跑数 + 本批条数)），并行路数 par 不超过本批条数（#684），
    再按最坏情况估算载荷：本批每条都已结束（终态未确认前绝不裁）且在跑的 par 路与最新一条终态带满末行，超 PUSH_MAX_BYTES 就不启动。
    这样运行中 _fit_payload 只删排队声明与已确认的终态就一定放得下，不必先跑实验再在心跳里发现超限。"""
    if not tasks:
        raise RuntimeError("顺序任务列表不能为空")
    if len(tasks) > JOBS_MAX:
        raise ValueError("顺序任务总数 {} 超过服务端单实例上限 {} 条".format(len(tasks), JOBS_MAX))
    tracker.plan_jobs([str(t["id"]) for t in tasks], batch=True)
    tracker.par = max(1, min(tracker.par, len(tasks)))
    tracker.merge_jobs = True      # 多任务：已确认的旧终态可从心跳里裁掉，看板按同实例合并保留（#578）
    payload = tracker.build_payload(closing=True)
    payload["gpus"] = [dict(g, m10=100.0, h1=100.0, cov=86400) for g in tracker._sampler.gpus()]
    first_dir = next((jb.artifact_dir for jb in tracker.active_jobs()), None)
    payload["jobs"] = [
        {
            "id": str(t["id"]), "status": "failed",
            "gpus": list(t["gpus"]) if t.get("gpus") is not None else list(tracker._default_gpus),
            "start_ts": _WORST_TS, "end_ts": _WORST_TS, "rc": -2147483648, "est_min": t.get("est_min"),
            "progress": None, "last_line": None, "log_mtime": _WORST_TS,
            "artifact_dir": t.get("artifact_dir") or first_dir,
            "util_mean": 100.0, "vram_peak": 9999999.9, "ram_peak": 99999.99, "phase": "provisioning",
        }
        for t in tasks
    ]
    full_text = _payload_bytes({"last_line": "字" * LAST_LINE_MAX, "progress": [2 ** 31, 2 ** 31]})
    est = _payload_bytes(payload) + (tracker.par + 1) * full_text
    if est > PUSH_MAX_BYTES:
        raise ValueError(
            "本批 {} 条任务的心跳载荷最坏约 {} KiB，超过看板单次上限 {} KiB：请缩短任务 id 与产物目录，或拆成几批".format(
                len(tasks), est // 1024 + 1, PUSH_MAX_BYTES // 1024
            )
        )


def _task_log(task: Dict[str, Any], idx: int, log_dir: Optional[str]) -> Optional[str]:
    """batch 每条任务的本地日志路径：条目自己写的优先，否则 --log-dir 下 <序号>_<任务 id>.log。"""
    t_log = task.get("log_file")
    if not t_log and log_dir:
        os.makedirs(log_dir, exist_ok=True)
        safe_j = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(task["id"])).strip("._") or "job"
        t_log = os.path.join(log_dir, "{:03d}_{}.log".format(idx + 1, safe_j))   # 带序号：非 ASCII 或含 / 的不同 id 不撞同一文件
    return t_log


def _batch_release_reason(tracker: EphemeralTracker, *, kind: str, done: int, failed: int, total: int) -> Optional[str]:
    """batch 整批结束、没写 --keep-vm / --unassign 时上报的结束原因（串行与并行共用）。"""
    if tracker.keep_vm or tracker.unassign:
        return None
    if failed == 0 and done == total:
        return "{}批次全部完成（{}/{}）".format(kind, done, total)
    return "{}批次结束（完成 {}/{}，失败 {}）".format(kind, done, total, failed)


def _run_batch_par(
    tasks: Sequence[Dict[str, Any]],
    tracker: EphemeralTracker,
    *,
    grace_s: float = DEFAULT_GRACE,
    continue_on_fail: bool = False,
    log_dir: Optional[str] = None,
) -> int:
    """batch --par N（#684；执行器范围已冻结，#690 C1 / #706：不再新增依赖/准入等第二套调度逻辑）：
    同一 host_id/instance_id 下最多 N 路同时跑，按清单顺序空出一路补一条；每路一个线程跑 _exec_one_subproc。
    一路失败且没写 --continue-on-fail、收到远程 stop 或本地信号时不再补位：信号与远程 stop 已转给所有在跑的路，
    其余路跑完（或被停下）后才统一收尾一次（--unassign / --fail-grace / --keep-vm 只在最后一路结束后触发）。"""
    par = tracker.par
    total = len(tasks)
    pending = list(enumerate(tasks))
    results: "queue.Queue[Tuple[_Job, int]]" = queue.Queue()
    running: Dict[int, threading.Thread] = {}
    first_fail_rc = 0
    done_cnt = 0
    failed_cnt = 0
    stop_launch = False
    relay = _SignalRelay(tracker).install()

    def _halt_rc() -> int:
        if tracker.stop_requested:
            return 143
        if relay.sig:
            return 128 + abs(relay.sig)
        return 0

    def _begin(idx: int, task: Dict[str, Any], *, push: bool) -> _Job:
        pre = tracker.active_jobs()
        if idx == 0 and pre and pre[0].id == str(task["id"]):
            return pre[0]                      # 构造 tracker 时已带首条（main 与旧调用方式），沿用
        return tracker.begin_next_job(str(task["id"]), est_min=task.get("est_min"), gpus=task.get("gpus"),
                                      artifact_dir=task.get("artifact_dir"), phase=tracker.phase if idx < par else "running",
                                      push=push)

    def _launch(idx: int, task: Dict[str, Any], jb: _Job) -> None:
        jid = str(task["id"])

        def body() -> None:
            rc = 1
            try:
                rc = _exec_one_subproc(list(task["cmd"]), tracker, relay=relay, log_file=_task_log(task, idx, log_dir),
                                       grace_s=grace_s, job=jb, echo_prefix="[{}] ".format(jid))
            except BaseException as exc:  # noqa: BLE001  一路出错按失败交回，不让线程悄悄死掉、主线程永远等
                print("[labmon-ephemeral] [{}] 执行出错：{}".format(jid, exc), file=sys.stderr, flush=True)
            finally:
                results.put((jb, rc))

        th = threading.Thread(target=body, name="labmon-ephemeral-par-{}".format(idx + 1), daemon=True)
        running[id(jb)] = th
        th.start()

    try:
        first_wave = []
        while pending and len(first_wave) < par:
            idx, task = pending.pop(0)
            first_wave.append((idx, task, _begin(idx, task, push=False)))   # 首轮几路一起进第一跳心跳
        if tracker._thread is None:
            tracker.start()
        for idx, task, jb in first_wave:
            _launch(idx, task, jb)
        while running:
            try:
                jb, rc = results.get(timeout=0.5)
            except queue.Empty:
                continue
            th = running.pop(id(jb), None)
            if th is not None:
                th.join()
            if rc == 0:
                done_cnt += 1
            else:
                failed_cnt += 1
                if first_fail_rc == 0:
                    first_fail_rc = rc
                if not continue_on_fail:
                    stop_launch = True
            if _halt_rc():
                stop_launch = True
            if not running and (stop_launch or not pending):
                tracker.finish_job(job=jb, ok=(rc == 0), rc=rc, push=False)     # 最后一路：下面统一收尾
                break
            tracker.finish_job(job=jb, ok=(rc == 0), rc=rc, handover_grace=tracker.handover_grace, push=True)
            while not stop_launch and pending and len(running) < par:
                if _halt_rc():
                    stop_launch = True
                    break
                idx, task = pending.pop(0)
                _launch(idx, task, _begin(idx, task, push=True))
        halt = _halt_rc()
        if halt:
            final_rc = first_fail_rc or halt
            relay.finish(ok=False, rc=final_rc)
            return final_rc
        final_rc = first_fail_rc if failed_cnt else 0
        relay.finish(ok=(failed_cnt == 0), rc=final_rc,
                     release_reason=_batch_release_reason(tracker, kind="并行", done=done_cnt, failed=failed_cnt, total=total))
        return final_rc
    except KeyboardInterrupt:                     # 非主线程或处理器没装上时的兜底：转给所有在跑的路，等它们退出再收尾
        relay.sig = relay.sig or signal.SIGINT
        for target in relay._targets:
            target(signal.SIGINT)
        deadline = time.monotonic() + max(1.0, float(grace_s) + 5.0)
        for th in list(running.values()):
            th.join(timeout=max(0.0, deadline - time.monotonic()))
        relay.finish(ok=False, rc=130)
        return 130
    finally:
        relay.restore()


def run_batch_wrapped(
    tasks: Sequence[Dict[str, Any]],
    tracker: EphemeralTracker,
    *,
    grace_s: float = DEFAULT_GRACE,
    continue_on_fail: bool = False,
    log_dir: Optional[str] = None,
) -> int:
    """同一 host_id/instance_id 下按清单顺序执行多条实验命令，任务交棒全程保活不掉线，全部结束/中止/远程 stop/本地中断时统一收尾。
    tracker.par > 1（batch --par，#684）时交给 _run_batch_par 同时跑几路。
    执行器范围已冻结（#690 C1 / #706）：不在此处新增依赖、准入、临时指令或推演等第二套调度逻辑。"""
    check_batch_payload(tasks, tracker)
    if tracker.par > 1:
        return _run_batch_par(tasks, tracker, grace_s=grace_s, continue_on_fail=continue_on_fail, log_dir=log_dir)
    total = len(tasks)
    first_fail_rc = 0
    done_cnt = 0
    failed_cnt = 0
    relay = _SignalRelay(tracker).install()

    def _halt_rc() -> int:
        """任务之间要不要停：远程 stop 优先，其次本地信号；0 表示接着跑。"""
        if tracker.stop_requested:
            return 143
        if relay.sig:
            return 128 + abs(relay.sig)
        return 0

    try:
        for idx, task in enumerate(tasks):
            halt = _halt_rc()
            if halt:
                relay.finish(ok=False, rc=halt)
                return halt
            jid = str(task["id"])
            cmd = list(task["cmd"])
            t_log = _task_log(task, idx, log_dir)
            if idx > 0:
                tracker.begin_next_job(
                    jid,
                    est_min=task.get("est_min"),
                    gpus=task.get("gpus"),
                    artifact_dir=task.get("artifact_dir"),
                    push=True,
                )
                halt = _halt_rc()
                if halt:
                    relay.finish(ok=False, rc=halt)
                    return halt
            rc = _exec_one_subproc(
                cmd,
                tracker,
                relay=relay,
                log_file=t_log,
                grace_s=grace_s,
                start_tracker=(tracker._thread is None),   # 首条启动失败时心跳还没起：交给下一条起，免得整批没有心跳（#578 审查）
            )
            if rc == 0:
                done_cnt += 1
            else:
                failed_cnt += 1
                if first_fail_rc == 0:
                    first_fail_rc = rc
            if tracker.stop_requested:
                relay.finish(ok=False, rc=(rc or 143))
                return rc or 143
            # 收到本地 SIGINT/SIGTERM 时无视 --continue-on-fail 立刻终止整批，沿用 run 的 finish / fail_grace 语义
            if relay.sig:
                sig_rc = rc if rc != 0 else (128 + abs(relay.sig))
                relay.finish(ok=False, rc=sig_rc)
                return sig_rc
            is_last = (idx == total - 1)
            if rc != 0 and not continue_on_fail:
                relay.finish(ok=False, rc=rc)
                return rc
            if not is_last:
                tracker.finish_job(ok=(rc == 0), rc=rc, handover_grace=tracker.handover_grace, push=True)
            else:
                all_ok = (failed_cnt == 0)
                final_rc = 0 if all_ok else first_fail_rc
                rel = _batch_release_reason(tracker, kind="顺序", done=done_cnt, failed=failed_cnt, total=total)
                if rc == 0:
                    # 末条成功时先按其自身退出码归档为完成；整批收尾看整批结果：--continue-on-fail 下前序有失败时整批退出码非 0，
                    # 照样进失败保修期（--fail-grace）供原地接管，不直接释放（#578 审查）
                    tracker.finish_job(ok=True, rc=0, push=False)
                    relay.finish(ok=all_ok, rc=final_rc, release_reason=rel)
                else:
                    relay.finish(ok=False, rc=rc, release_reason=rel)
                return final_rc
    except KeyboardInterrupt:
        relay.finish(ok=False, rc=130)
        return 130
    finally:
        relay.restore()
    return 0


def release_session(tracker: EphemeralTracker, *, reason: Optional[str] = None) -> int:
    """显式收尾释放一个处于 --keep-vm 交棒待命态的临时主机实例。"""
    tracker.keep_vm = False
    tracker.merge_jobs = True
    rel = reason or ("全部任务完成并释放（--unassign）" if tracker.unassign else "已手动释放")
    tracker.finish(ok=True, rc=0, release_reason=rel)
    return 0


def _proc_root(explicit: Optional[str] = None) -> str:
    return explicit if explicit is not None else os.environ.get("LABMON_PROC", "/proc")


def _read_proc_stat_fields(pid: int, proc_root: Optional[str] = None) -> Optional[Tuple[str, int, int]]:
    """读取 Linux /proc/<pid>/stat，返回 (state, pgrp, starttime)；不可读或格式异常返回 None。

    用 rfind(')') 跳过可能含空格或括号的 comm 字段，其后第 0 项为进程状态（字段 3）、
    第 2 项为进程组 ID pgrp（字段 5）、第 19 项为进程启动时钟 starttime（字段 22），
    与仓内 fleet_guard.sh / ka.sh 口径一致。
    """
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    root = _proc_root(proc_root)
    path = os.path.join(root, str(pid), "stat")
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            raw = fh.read()
    except OSError:
        return None
    rparen = raw.rfind(")")
    if rparen < 0:
        return None
    fields = raw[rparen + 1:].split()
    if len(fields) <= 19:
        return None
    state = fields[0]
    try:
        pgrp = int(fields[2])
        starttime = int(fields[19])
    except ValueError:
        return None
    return state, pgrp, starttime


def _read_proc_stat(pid: int, proc_root: Optional[str] = None) -> Optional[Tuple[str, int]]:
    """读取 Linux /proc/<pid>/stat，返回 (state, starttime)；复用 _read_proc_stat_fields。"""
    info = _read_proc_stat_fields(pid, proc_root=proc_root)
    if info is None:
        return None
    return info[0], info[2]


def _pid_alive_kill(pid: int) -> bool:
    """非 Linux 环境回退：通过 os.kill(pid, 0) 检查进程是否仍存在。"""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _is_target_alive(pid: int, expected_starttime: Optional[int], proc_root: Optional[str] = None) -> bool:
    """校验补挂目标进程是否仍存活且未被 PID 复用（Linux 校验同 starttime 且非僵尸态 Z）。"""
    if expected_starttime is not None:
        info = _read_proc_stat(pid, proc_root=proc_root)
        if info is None:
            return False
        state, st = info
        if state in ("Z", "X", "x") or st != expected_starttime:
            return False
        return True
    return _pid_alive_kill(pid)


def _is_isolated_pgroup_leader(pid: int) -> bool:
    """判断目标进程是否为独立于当前监控进程之外的进程组首进程（pgid == pid != my_pgid）。"""
    if os.name != "posix" or not hasattr(os, "getpgid") or not hasattr(os, "killpg"):
        return False
    try:
        pgid = os.getpgid(pid)
        my_pgid = os.getpgid(0)
        return pgid == pid and pgid != my_pgid
    except OSError:
        return False


def _is_pgroup_alive(
    pgid: int,
    expected_starttime: Optional[int] = None,
    proc_root: Optional[str] = None,
) -> bool:
    """校验独立进程组内是否仍有活跃成员（Linux 扫描 /proc 过滤僵尸态与早于组长的进程；非 Linux 回退 os.killpg(pgid, 0)）。"""
    if isinstance(pgid, bool) or not isinstance(pgid, int) or pgid <= 0:
        return False
    proot = _proc_root(proc_root)
    if os.path.isdir(proot):
        try:
            entries = os.listdir(proot)
        except OSError:
            entries = []
        for name in entries:
            if not name.isdigit():
                continue
            info = _read_proc_stat_fields(int(name), proc_root=proot)
            if info is None:
                continue
            state, pgrp, st = info
            if pgrp != pgid or state in ("Z", "X", "x"):
                continue
            if expected_starttime is not None and st < expected_starttime:
                continue
            return True
        return False
    if os.name == "posix" and hasattr(os, "killpg"):
        try:
            os.killpg(pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except OSError:
            return False
    return _pid_alive_kill(pgid)


def _signal_pgroup_remaining(
    pgid: int,
    sig: int,
    expected_starttime: Optional[int] = None,
    proc_root: Optional[str] = None,
) -> bool:
    """向已确认独立的进程组内残留成员发送信号（绝不向监控自身进程组发送）。"""
    if os.name != "posix" or not hasattr(os, "killpg"):
        return False
    if hasattr(os, "getpgid"):
        try:
            if os.getpgid(0) == pgid:
                return False
        except OSError:
            return False
    if not _is_pgroup_alive(pgid, expected_starttime=expected_starttime, proc_root=proc_root):
        return False
    try:
        os.killpg(pgid, sig)
        return True
    except OSError:
        return False


def _signal_attached(
    pid: int,
    sig: int,
    expected_starttime: Optional[int],
    proc_root: Optional[str] = None,
) -> bool:
    """安全向补挂目标进程发送信号：发送前复核 PID 身份防误杀复用进程；仅当其为独立进程组首进程
    （os.getpgid(pid) == pid 且与当前监控进程不在同一进程组）时才 killpg，绝不误杀宿主 Jupyter/shell 进程组。"""
    if not _is_target_alive(pid, expected_starttime, proc_root=proc_root):
        return False
    if _is_isolated_pgroup_leader(pid):
        try:
            os.killpg(pid, sig)
            return True
        except OSError:
            pass
    try:
        os.kill(pid, sig)
        return True
    except OSError:
        return False


def _log_open(
    path: str,
    inode: Optional[Tuple[int, int]] = None,
    offset: int = 0,
    *,
    tail_bytes: Optional[int] = None,
    max_bytes: Optional[int] = None,
) -> Optional[Tuple[Any, Tuple[int, int], int, bool, bool]]:
    """日志增量读取的上层（#577）：按 (st_dev, st_ino) 与偏移判定轮转、截断与截头，打开一次并定位到起读处。

    轮转（inode 变了）或截断（变短）从头读并要求清空半行缓冲；tail_bytes 只读末尾（首轮预读），
    max_bytes 一次最多带回这么多、多出的只留末尾（relay 远端用）；这两种截了头的返回被跳过区间的起点 skip_from（否则 None），
    由调用方丢掉被截断的半行、从跳过的区间里补回状态行（_state_lines）。
    返回 (fh, inode, 起读偏移, 是否清空半行缓冲, skip_from)；没有新增时 fh 为 None 且不打开文件；读不了返回 None。fh 由调用方关闭。
    """
    try:
        st = os.stat(path)
    except OSError:
        return None
    if tail_bytes is None and inode is not None and (st.st_dev, st.st_ino) == tuple(inode) and st.st_size == offset:
        return None, (st.st_dev, st.st_ino), int(offset), False, None
    try:
        fh = open(path, "rb")
    except OSError:
        return None
    try:
        fst = os.fstat(fh.fileno())
        cur = (fst.st_dev, fst.st_ino)
        size = fst.st_size
        reset = False
        start = 0 if tail_bytes is not None else int(offset)
        if tail_bytes is None and inode is not None and cur != tuple(inode):
            start, reset = 0, True
        elif size < start:
            start, reset = 0, True
        base = start
        if tail_bytes is not None and size - start > tail_bytes:
            start = size - int(tail_bytes)
        if max_bytes is not None and size - start > max_bytes:
            start, reset = size - int(max_bytes), True
        fh.seek(start)
    except OSError:
        fh.close()
        return None
    return fh, cur, start, reset, (base if start > base else None)


def _log_blocks(fh: Any, block: int = ATTACH_LOG_READ_CHUNK, limit: Optional[int] = None) -> Iterator[bytes]:
    """日志增量读取的底层（#577）：在同一个已打开的描述符上按块顺序读到它的末尾（limit 给定时最多读这么多）。

    整个积压都在这一个描述符上读完，读的途中日志被轮转也不会跳到新文件、丢掉旧文件余下的内容。
    """
    left = limit
    while left is None or left > 0:
        n = block if left is None else min(block, left)
        data = fh.read(n)
        if data:
            yield data
            if left is not None:
                left -= len(data)
        if len(data) < n:
            return


def _state_lines(blocks: Iterable[bytes]) -> bytes:
    """截头读取时被跳过的那段里最后一条阶段行与最后一条进度行（按原先后顺序，各一行带换行），没有就是空。

    PHASE 这类只出现一次的状态行不能随截头一起丢（#577）：判定只用 parse_phase / parse_progress，
    切行同 _LogTailer（按换行与 \\r 分段，超长无换行的段按 ATTACH_LOG_PENDING_MAX 截断处理），内存不随区间长度涨。
    """
    last: Dict[str, Tuple[int, bytes]] = {}
    pos = 0
    buf = b""

    def scan(raw: bytes) -> None:
        for seg in raw.split(b"\r"):
            text = seg.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            if parse_phase(text) is not None:
                last["phase"] = (pos, seg.strip())
            if parse_progress(text) is not None:
                last["progress"] = (pos, seg.strip())

    for block in blocks:
        buf += block
        while True:
            nl = buf.find(b"\n")
            if nl < 0:
                break
            scan(buf[:nl])
            pos += 1
            buf = buf[nl + 1:]
        if len(buf) > ATTACH_LOG_PENDING_MAX:
            scan(buf)
            pos += 1
            buf = b""
    if buf:
        scan(buf)
    picked = sorted(set(last.values()))
    return b"".join(seg + b"\n" for _, seg in picked)


def _read_log_chunk(
    path: str,
    inode: Optional[Tuple[int, int]] = None,
    offset: int = 0,
    *,
    tail_bytes: Optional[int] = None,
    max_bytes: Optional[int] = None,
) -> Optional[Tuple[Tuple[int, int], int, bytes, bool]]:
    """单次读取（attach 首轮预读、colab relay 远端每轮探测）：_log_open 打开定位，_log_blocks 读到末尾。

    截了头时（首轮只取末尾、relay 一轮超过 max_bytes）把跳过的那段在同一描述符上顺序读完，
    其中最后一条 PHASE 行与最后一条 PROGRESS 行（_state_lines）放在末尾数据之前一起返回，由同一个解析入口喂给 tracker。
    返回 (inode, 新偏移, 读到的字节, 是否要清空半行缓冲)；文件读不了返回 None。
    """
    opened = _log_open(path, inode, offset, tail_bytes=tail_bytes, max_bytes=max_bytes)
    if opened is None:
        return None
    fh, cur, start, reset, skip_from = opened
    if fh is None:
        return cur, start, b"", False
    try:
        with fh:
            data = b"".join(_log_blocks(fh, limit=max_bytes))
            new_off = fh.tell()
            if skip_from is not None:
                nl = data.find(b"\n")
                cut_to = start + nl + 1 if nl >= 0 else start        # 被截断的半行也算跳过的那段
                fh.seek(skip_from)
                head = _state_lines(_log_blocks(fh, limit=cut_to - skip_from))
                data = head + (data[nl + 1:] if nl >= 0 else data)
    except OSError:
        return None
    return cur, new_off, data, reset


class _LogTailer:
    """对目标进程日志做零扫盘增量追读：启动预读末尾最多 32 KiB 恢复已有 PROGRESS，
    随后按文件 inode 与字节偏移增量读取新行（读法见 _log_open / _log_blocks；这里只管按行切分与 \\r 覆盖进度行）。"""

    def __init__(self, path: str, tail_bytes: int = ATTACH_LOG_TAIL_BYTES) -> None:
        self.path = os.path.abspath(os.path.expanduser(path))
        self.tail_bytes = max(1, int(tail_bytes))
        self._inode: Optional[Tuple[int, int]] = None
        self._offset: int = 0
        self._pending: bytes = b""

    @staticmethod
    def _feed_text(text: str, tracker: EphemeralTracker) -> None:
        for seg in text.split("\r"):
            clean = seg.strip()
            if clean:
                tracker.feed_line(clean)

    def _consume_bytes(self, data: bytes, tracker: EphemeralTracker) -> None:
        if not data:
            return
        buf = self._pending + data
        if b"\n" in buf:
            parts = buf.split(b"\n")
            self._pending = parts[-1]
            for raw_line in parts[:-1]:
                self._feed_text(raw_line.decode("utf-8", errors="replace"), tracker)
        else:
            self._pending = buf
        # 兼容仅用 \r 刷新且不换行的进度输出
        if b"\r" in self._pending:
            rparts = self._pending.split(b"\r")
            self._pending = rparts[-1]
            for raw_seg in rparts[:-1]:
                self._feed_text(raw_seg.decode("utf-8", errors="replace"), tracker)
        if len(self._pending) > ATTACH_LOG_PENDING_MAX:
            self._feed_text(self._pending.decode("utf-8", errors="replace"), tracker)
            self._pending = b""

    def flush(self, tracker: EphemeralTracker) -> None:
        if self._pending:
            self._feed_text(self._pending.decode("utf-8", errors="replace"), tracker)
            self._pending = b""

    def apply(self, res: Optional[Tuple[Tuple[int, int], int, bytes, bool]], tracker: EphemeralTracker) -> None:
        """把一次 _read_log_chunk 的结果喂进行解析（colab relay 用远端读回的结果调它）。"""
        if res is None:
            return
        inode, offset, data, reset = res
        if reset:
            self._pending = b""
        self._inode = (int(inode[0]), int(inode[1]))
        self._offset = int(offset)
        self._consume_bytes(data, tracker)

    def read_args(self, *, first: bool = False) -> Dict[str, Any]:
        """下一次 _read_log_chunk 的参数（首轮预读末尾，之后从上次偏移续读）。"""
        if first:
            return {"inode": None, "offset": 0, "tail_bytes": self.tail_bytes}
        return {"inode": list(self._inode) if self._inode is not None else None, "offset": self._offset, "tail_bytes": None}

    def init_read(self, tracker: EphemeralTracker) -> None:
        """启动时预读末尾最多 tail_bytes 恢复已有 PROGRESS（文件尚未创建时静默等待）。"""
        a = self.read_args(first=True)
        self.apply(_read_log_chunk(self.path, a["inode"], a["offset"], tail_bytes=a["tail_bytes"]), tracker)

    def poll(self, tracker: EphemeralTracker, *, flush: bool = False) -> None:
        """仅凭 os.stat 元数据判断是否增量可读，处理日志轮转与截断回退；积压在同一描述符上按 64 KiB 分块读、逐块解析。

        这一轮途中日志被轮转时先把旧文件读完，下一轮再按 inode 变化从新文件开头接着读。
        """
        opened = _log_open(self.path, self._inode, self._offset)
        if opened is not None:
            fh, cur, off, reset, _skip = opened
            if fh is None:
                self.apply((cur, off, b"", reset), tracker)
            else:
                with fh:
                    try:
                        for data in _log_blocks(fh):
                            off += len(data)
                            self.apply((cur, off, data, reset), tracker)
                            reset = False
                    except OSError:
                        pass
                    if reset:
                        self.apply((cur, off, b"", reset), tracker)
        if flush:
            self.flush(tracker)


def _anchor_target(pid: int, proc_root: Optional[str] = None) -> Optional[int]:
    """补挂前核对目标进程在跑并记下启动时钟（防 PID 复用）；不在跑抛 RuntimeError。attach 与 colab relay 远端共用。"""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        raise RuntimeError("请提供合法的正整数目标进程 --pid")
    proot = _proc_root(proc_root)
    if os.path.isdir(proot):
        info = _read_proc_stat(pid, proc_root=proot)
        if info is None:
            raise RuntimeError("目标进程 PID {} 不存在或已退出".format(pid))
        state, starttime = info
        if state in ("Z", "X", "x"):
            raise RuntimeError("目标进程 PID {} 已退出（状态 {}）".format(pid, state))
        return starttime
    if not _pid_alive_kill(pid):
        raise RuntimeError("目标进程 PID {} 不存在或已退出".format(pid))
    return None


def _finish_attached_exit(tracker: EphemeralTracker, pid: int, *, kind: str = "补挂进程", flag: str = "--unassign") -> int:
    """补挂的目标自然退出后的收尾（attach 与 colab relay 共用）：拿不到非子进程退出码，按监控收尾上报 rc=0。"""
    if tracker.unassign and tracker.unassign_delay > 0.0:
        rel_reason = "{}已退出（非子进程无退出码），将于 {} 秒后自动释放（--unassign-delay）".format(
            kind, _fmt_delay_s(tracker.unassign_delay)
        )
    elif tracker.unassign:
        rel_reason = "{}已退出并释放（{}，非子进程无退出码）".format(kind, flag)
    else:
        rel_reason = "{}已退出（非子进程无退出码，按监控收尾）".format(kind)

    with tracker._lock:
        cur = tracker._job_unlocked(None)
        has_line = bool(cur is not None and cur.last_line)
    note = (
        None
        if has_line
        else "目标进程 PID {} 已退出（attach 模式无法获取非子进程退出码，按监控收尾上报）".format(pid)
    )
    print(
        "[labmon-ephemeral] 目标进程 PID {} 已退出（attach 模式无法获取非子进程的真实退出码，已按监控收尾上报 rc=0）".format(pid),
        file=sys.stderr,
        flush=True,
    )
    tracker.finish(ok=True, rc=0, note=note, release_reason=rel_reason)
    return 0


def attach_process(
    pid: int,
    tracker: EphemeralTracker,
    *,
    log_file: Optional[str] = None,
    grace_s: float = DEFAULT_GRACE,
    poll_interval: float = DEFAULT_ATTACH_POLL,
    proc_root: Optional[str] = None,
) -> int:
    """零中断补挂监控已在跑的外部进程，复用 EphemeralTracker 上报心跳、追读日志并响应远程 stop。

    边界：非子进程无法获取操作系统真实退出码，目标自然退出后按监控收尾上报 rc=0；
    监控期间收到本地 SIGINT/SIGTERM 仅脱离监控、不终止目标进程也不触发 unassign。
    """
    proot = _proc_root(proc_root)
    expected_starttime = _anchor_target(pid, proc_root=proot)

    tailer = _LogTailer(log_file) if log_file else None
    if tailer is not None:
        tailer.init_read(tracker)

    wake = threading.Event()
    local_abort = threading.Event()
    local_sig = [0]
    in_finish = [False]
    stop_lock = threading.Lock()
    detached_flag = [False]
    stop_sent_at: List[Optional[float]] = [None]
    stop_pgid: List[Optional[int]] = [None]
    force_killed = [False]

    def _trigger_remote_stop() -> None:
        with stop_lock:
            if detached_flag[0] or local_abort.is_set() or stop_sent_at[0] is not None:
                return
            is_pg = (
                _is_target_alive(pid, expected_starttime, proc_root=proot)
                and _is_isolated_pgroup_leader(pid)
            )
            stop_sent_at[0] = time.monotonic()
            if is_pg:
                stop_pgid[0] = pid
            _signal_attached(pid, signal.SIGTERM, expected_starttime, proc_root=proot)
            wake.set()

    def _on_local_sig(signum: int, _frame: Any) -> None:
        if in_finish[0]:
            tracker.cancel_unassign_delay()
            return
        local_sig[0] = signum
        local_abort.set()
        wake.set()

    tracker.add_stop_hook(_trigger_remote_stop)
    print(
        "[labmon-ephemeral] 已补挂监控 PID {}（project={}，job={}，host_id={}；"
        "注意：attach 模式无法获取非子进程的真实退出码）".format(
            pid, tracker.project, tracker.job_id, tracker.host_id
        ),
        file=sys.stderr,
        flush=True,
    )

    prev_term = signal.getsignal(signal.SIGTERM)
    prev_int = signal.getsignal(signal.SIGINT)
    if threading.current_thread() is threading.main_thread():
        signal.signal(signal.SIGTERM, _on_local_sig)
        signal.signal(signal.SIGINT, _on_local_sig)

    detached = False
    try:
        tracker.start()
        if tracker.stop_requested:
            _trigger_remote_stop()

        step = max(0.05, float(poll_interval))
        eff_grace = max(0.05, float(grace_s))
        kill_sent_at: Optional[float] = None

        while True:
            if tailer is not None:
                tailer.poll(tracker)
            with stop_lock:
                sent_at = stop_sent_at[0]
                active_pgid = stop_pgid[0]
            if active_pgid is not None:
                still_alive = (
                    _is_target_alive(pid, expected_starttime, proc_root=proot)
                    or _is_pgroup_alive(active_pgid, expected_starttime=expected_starttime, proc_root=proot)
                )
            else:
                still_alive = _is_target_alive(pid, expected_starttime, proc_root=proot)
            if local_sig[0]:                         # 本机中断先于退出判定：同一轮目标恰好退出也只脱离，不收尾、不释放（同 relay）
                with stop_lock:
                    if stop_sent_at[0] is None:
                        detached_flag[0] = True
                        tracker.remove_stop_hook(_trigger_remote_stop)
                        detached = True
                        break
            if not still_alive:
                with stop_lock:
                    if stop_sent_at[0] is None:
                        detached_flag[0] = True
                        tracker.remove_stop_hook(_trigger_remote_stop)
                break
            if sent_at is not None:
                now_m = time.monotonic()
                if kill_sent_at is None:
                    rem = (sent_at + eff_grace) - now_m
                    if rem <= 0.0:
                        if active_pgid is not None:
                            _signal_pgroup_remaining(
                                active_pgid, signal.SIGKILL, expected_starttime=expected_starttime, proc_root=proot
                            )
                        else:
                            _signal_attached(pid, signal.SIGKILL, expected_starttime, proc_root=proot)
                        force_killed[0] = True
                        kill_sent_at = now_m
                        wait_s = min(0.1, step)
                    else:
                        wait_s = min(step, rem, 0.2)
                else:
                    if now_m - kill_sent_at >= 2.0:
                        break
                    wait_s = min(0.1, step)
            else:
                wait_s = step
            wake.wait(timeout=wait_s)
            wake.clear()

        if detached:
            tracker._stop.set()
            if tracker._thread and tracker._thread.is_alive():
                tracker._thread.join(timeout=0.2)
            print(
                "[labmon-ephemeral] 收到中断信号，已脱离对 PID {} 的监控（未终止目标进程）".format(pid),
                file=sys.stderr,
                flush=True,
            )
            return 128 + abs(local_sig[0])

        if tailer is not None:
            tailer.poll(tracker, flush=True)

        in_finish[0] = True
        with stop_lock:
            remote_stopped = stop_sent_at[0] is not None
        if remote_stopped:
            rc = 137 if force_killed[0] else 143
            tracker.finish(ok=False, rc=rc)
            return rc

        return _finish_attached_exit(tracker, pid)
    finally:
        if threading.current_thread() is threading.main_thread():
            signal.signal(signal.SIGTERM, prev_term)
            signal.signal(signal.SIGINT, prev_int)


def relay_probe(args: Dict[str, Any]) -> Dict[str, Any]:
    """colab relay（#577）在远端 Colab kernel 里跑的一次只读探测：只调本文件现成的采样、进程核对与日志读取。

    args：first（首轮：核对云盘挂载与目标进程、记实例启动时刻与硬件）、drive_root、pid、starttime、pgid、
    log（路径）与 _LogTailer.read_args() 给的 inode/offset/tail_bytes、max_bytes。
    返回可 JSON 化的 dict；首轮核对不过时只带 error。不写盘、不遍历目录（停止宽限期内 pgid 存活核对除外，同 attach）。
    """
    import base64
    now = time.time()
    out: Dict[str, Any] = {"now": round(now, 3)}
    first = bool(args.get("first"))
    drive_root = args.get("drive_root")
    pid = args.get("pid")
    try:
        if first:
            check_drive_mount(drive_root)
            if pid:
                out["starttime"] = _anchor_target(int(pid))
    except RuntimeError as e:
        out["error"] = str(e)
        return out
    gpus = collect_gpus()
    if first:
        out["started_at"] = detect_started_at(now)
        out["accel"] = detect_accel(gpus)
    out["gpus"] = gpus
    out["mono"] = round(time.monotonic(), 3)            # 紧挨着读 CPU 累计值，差分的时间段与累计值同一段（nvidia-smi 慢也不偏）
    out["cpu"] = read_cpu_raw()
    out["cpu_count"] = collect_cpu_count()
    out["mem"] = collect_mem()
    out["storage"] = collect_storage(drive_root)
    if pid:
        st = out.get("starttime", args.get("starttime"))
        alive = _is_target_alive(int(pid), st)
        pgid = args.get("pgid")
        if not alive and pgid:
            alive = _is_pgroup_alive(int(pgid), expected_starttime=st)
        out["alive"] = alive
    log = args.get("log")
    if log:
        res = _read_log_chunk(
            os.path.abspath(os.path.expanduser(log)),
            args.get("inode"),
            int(args.get("offset") or 0),
            tail_bytes=args.get("tail_bytes"),
            max_bytes=args.get("max_bytes"),
        )
        if res is not None:
            out["log"] = [list(res[0]), res[1], base64.b64encode(res[2]).decode("ascii"), res[3]]
    return out


def relay_signal(args: Dict[str, Any]) -> Dict[str, Any]:
    """colab relay（#577）在远端发停止信号：与 attach 收到远程 stop 时同一套（核对启动时钟，只对独立进程组首进程 killpg）。

    args：pid、starttime、sig（TERM/KILL）、pgid（已按进程组停过时给，只清组内残留）。返回 {"sent": bool, "pgid": 进程组或 None}。
    """
    pid = int(args["pid"])
    st = args.get("starttime")
    sig = signal.SIGKILL if str(args.get("sig") or "").upper() == "KILL" else signal.SIGTERM
    pgid = args.get("pgid")
    if pgid:
        return {"sent": _signal_pgroup_remaining(int(pgid), sig, expected_starttime=st), "pgid": int(pgid)}
    is_pg = _is_target_alive(pid, st) and _is_isolated_pgroup_leader(pid)
    return {"sent": _signal_attached(pid, sig, st), "pgid": pid if is_pg else None}


def launch_detached(args: Dict[str, Any]) -> Dict[str, Any]:
    """`labmon colab launch`（#675）在远端 kernel 里跑的一次启动：脱离 kernel（新会话）拉起命令，立刻返回，不等它跑完。

    args：argv（命令；给了 client_path 时是 labmon_ephemeral 的子命令与参数）、log（标准输出与错误都写这里，覆盖）、cwd、
    env（只放进子进程环境，如本机带来的 LABMON_URL / LABMON_TOKEN；不进 kernel 的 os.environ、不写盘）、
    client_path 与 client_z（zlib 压缩再 base64 的客户端源码，给了就先原子写到 client_path）。
    返回 {pid, starttime, log}；起不来只带 error。
    """
    import base64
    import zlib
    log = os.path.abspath(os.path.expanduser(str(args["log"])))
    client = args.get("client_path")
    argv = [str(x) for x in args.get("argv") or []]
    cwd = args.get("cwd") or None
    try:
        os.makedirs(os.path.dirname(log), exist_ok=True)
        if args.get("zipapp_path"):
            zpath = os.path.abspath(os.path.expanduser(str(args["zipapp_path"])))
            if args.get("zipapp_z"):
                os.makedirs(os.path.dirname(zpath), exist_ok=True)
                tmp_z = zpath + ".tmp"
                with open(tmp_z, "wb") as fh:
                    fh.write(zlib.decompress(base64.b64decode(args["zipapp_z"])))
                os.replace(tmp_z, zpath)
            if not os.path.isfile(zpath):
                return {"error": "远端没有 labmon worker zipapp {}（去掉 --client 让 launch 自带一份）".format(zpath)}
            argv = [sys.executable, "-u", zpath] + argv
        elif client:
            client = os.path.abspath(os.path.expanduser(str(client)))
            if args.get("client_z"):
                os.makedirs(os.path.dirname(client), exist_ok=True)
                tmp = client + ".tmp"
                with open(tmp, "wb") as fh:
                    fh.write(zlib.decompress(base64.b64decode(args["client_z"])))
                os.replace(tmp, client)
            if args.get("pure_z"):
                pure_path = os.path.join(os.path.dirname(client), "worker", "pure.py")
                os.makedirs(os.path.dirname(pure_path), exist_ok=True)
                tmp_p = pure_path + ".tmp"
                with open(tmp_p, "wb") as fh:
                    fh.write(zlib.decompress(base64.b64decode(args["pure_z"])))
                os.replace(tmp_p, pure_path)
            if not os.path.isfile(client):
                return {"error": "远端没有 labmon 客户端 {}（去掉 --client 让 launch 自带一份）".format(client)}
            argv = [sys.executable, "-u", client] + argv
        if not argv:
            return {"error": "没有要启动的命令"}
        if cwd and not os.path.isdir(cwd):
            return {"error": "远端工作目录不存在：{}".format(cwd)}
        env = dict(os.environ)
        env.update({str(k): str(v) for k, v in (args.get("env") or {}).items()})
        env["PYTHONUNBUFFERED"] = "1"
        with open(log, "wb") as out:
            proc = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
                                    start_new_session=True, close_fds=True)
    except (OSError, ValueError) as e:
        return {"error": "远端启动失败：{}".format(e)}
    info = _read_proc_stat(proc.pid)
    return {"pid": proc.pid, "starttime": info[1] if info else None, "log": log}


def launch_check(args: Dict[str, Any]) -> Dict[str, Any]:
    """`labmon colab launch` 核对上线与 `labmon colab keepalive` 保活（#675）在远端跑的一次短查：进程还在不在、日志里有没有上线标记。

    args：pid、starttime（缺省现读，回给本机记住防 PID 复用）、log 与上一次的 inode/offset（增量读新内容找 ONLINE_MARK）、tail（要不要带日志末尾）。
    返回 {alive, starttime, online, inode, offset, tail}；不写盘、不动进程。
    """
    pid = int(args["pid"])
    st = args.get("starttime")
    if st is None:
        info = _read_proc_stat(pid)
        st = info[1] if info else None
    out: Dict[str, Any] = {"alive": _is_target_alive(pid, st), "starttime": st, "online": False}
    log = args.get("log")
    if log:
        log = os.path.abspath(os.path.expanduser(str(log)))
        mark = ONLINE_MARK.encode("ascii")
        # 新内容按块流式扫一遍找标记（不截头：标记之后写了再多也认得出），块与块、两次核对之间各留标记长度减一的重叠
        start = int(args.get("offset") or 0)
        opened = _log_open(log, args.get("inode"), max(0, start - len(mark) + 1) if args.get("inode") else start)
        if opened is not None:
            fh, cur, pos, _reset, _skip = opened
            out["inode"], out["offset"] = list(cur), pos
            if fh is not None:
                with fh:
                    carry = b""
                    for blk in _log_blocks(fh):
                        if mark in carry + blk:
                            out["online"] = True
                            break
                        carry = (carry + blk)[1 - len(mark):]
                    out["offset"] = fh.tell()
        if args.get("tail"):
            res = _read_log_chunk(log, tail_bytes=LAUNCH_TAIL_BYTES)
            out["tail"] = res[2].decode("utf-8", "replace") if res is not None else ""
    return out


def _parse_gpus(raw: Optional[str]) -> Optional[List[int]]:
    if raw is None:
        return None
    raw = raw.strip()
    if raw == "" or raw.lower() == "none":
        return []
    return [int(x.strip()) for x in raw.split(",") if x.strip() != ""]


def _add_track_args(parser: argparse.ArgumentParser, *, need_job: bool = True, need_host_id: bool = False) -> None:
    """run、batch、attach、release 与本机 `labmon colab relay`（#577）共用的任务与上报参数（唯一定义）。"""
    parser.add_argument("--project", required=True, help="项目 id（与 monitor.toml 一致）")
    if need_job:
        parser.add_argument("--job", required=True, help="任务 id")
    parser.add_argument(
        "--host-id", required=need_host_id, default=None,
        help="临时主机标识（缺省自动生成，不能与 hosts.toml 重名；同 host-id 可顺序复用多任务）",
    )
    parser.add_argument("--instance-id", default=None, help="本次实例唯一标识（缺省自动生成或复用本地 --keep-vm 会话）")
    parser.add_argument("--label", default=None, help="页面显示名")
    parser.add_argument("--est", type=float, default=None, help="预计时长（分钟）")
    parser.add_argument("--gpus", default=None, help="所用 GPU 序号，逗号分隔；纯 CPU 写 none")
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL, help="心跳间隔秒数（默认 30）")
    parser.add_argument("--ttl", type=int, default=DEFAULT_TTL, help="服务端失联超时秒数（90–600，默认 180）")
    parser.add_argument(
        "--grace", type=float, default=DEFAULT_GRACE,
        help="收到终止/远程停止指令后等待目标进程回写 checkpoint 的宽限秒数（默认 15）",
    )
    parser.add_argument(
        "--drive-root", default=None,
        help="云盘根目录（如 /content/drive/MyDrive/labmon），启动前校验挂载并只读 statvfs 上报余量",
    )
    parser.add_argument("--artifact-dir", default=None, help="本次任务的云盘持久产物目录（上限 256 字符）")
    parser.add_argument(
        "--phase", default=None, choices=PHASES,
        help="初始运行阶段（provisioning/staging/running/grace，缺省 running；非 running 阶段暂停 noprogress 告警与 ETA 推演，日志输出 PHASE <phase> 可动态切换）",
    )
    parser.add_argument("--accel", default=None, help="硬件规格标签（如 T4 / A100 / TPU v6e1 / CPU，缺省自动识别）")
    parser.add_argument("--cu-rate", type=float, default=None, help="可选估算 CU/hr 消耗速率")


def _add_target_args(parser: argparse.ArgumentParser, *, pid_required: bool = True) -> None:
    """attach 与 `labmon colab relay` 共用的补挂目标参数（relay 不给 --pid 时只报实例指标）。"""
    parser.add_argument("--pid", type=int, required=pid_required, default=None, help="要补挂监控的在跑目标进程 PID（正整数）")
    parser.add_argument(
        "--log", default=None,
        help="可选：目标进程正在写入的日志路径（启动预读末尾 32 KiB 并补回更早的最后一条 PHASE / PROGRESS 行，随后增量追读）",
    )


def _add_common_args(
    parser: argparse.ArgumentParser,
    *,
    need_job: bool = True,
    need_host_id: bool = False,
    allow_handover: bool = True,
) -> None:
    """run、batch、attach 与 release 子命令共用的唯一 CLI 参数定义：任务参数加上只在 Colab 实例里用的地址、令牌、释放与交棒参数。"""
    parser.add_argument(
        "--url", action="append", default=None,
        help="看板公网入口地址，支持逗号分隔或多次传入主备地址（缺省读 LABMON_URL 或 Colab Secrets）",
    )
    parser.add_argument("--token", default=None, help="project 令牌（缺省读 LABMON_TOKEN 或 Colab Secrets）")
    _add_track_args(parser, need_job=need_job, need_host_id=need_host_id)
    parser.add_argument("--ca", default=None, help="自定义服务端 CA 证书路径（缺省读 LABMON_CA）")
    parser.add_argument(
        "--unassign", action="store_true",
        help="目标进程结束并上报终态后自动尝试 google.colab.runtime.unassign()，防空烧 CU",
    )
    parser.add_argument(
        "--unassign-delay", type=float, default=0.0,
        help="目标进程结束并上报终态后延迟释放运行时的宽限秒数（非负，>0 隐含启用自动释放；收到远程 stop 跳过延迟，默认 0）",
    )
    parser.add_argument("--started-at", type=float, default=None, help="实例启动 Unix 时间戳（缺省自动估算）")
    parser.add_argument("--allow-unmounted", action="store_true", help="跳过 --drive-root 的挂载点防呆校验（仅用于离线测试）")
    parser.add_argument(
        "--session-file", default=None,
        help="跨进程 --keep-vm 复用同 host_id 时的本地会话元数据路径（绝不存令牌，缺省在系统临时目录按 host_id 自动派生）",
    )
    if allow_handover:
        parser.add_argument(
            "--keep-vm", action="store_true",
            help="任务结束后不释放实例，保持在线进入交棒待命供同 host_id 续跑后续任务（收到远程 stop 仍立刻释放）",
        )
        parser.add_argument(
            "--handover-grace", type=float, default=DEFAULT_HANDOVER_GRACE,
            help="开启 --keep-vm 后的交棒等待宽限秒数（默认 600，上限 3600；超时后服务端自动收尾标 released=true，不误报掉线）",
        )
        parser.add_argument(
            "--batch-total", type=int, default=None,
            help="可选：声明本次同 host_id 计划顺序执行的任务总数 N，供看板连续展示 k/N 进度",
        )


def build_parser() -> argparse.ArgumentParser:
    """构造 labmon_ephemeral.py 的命令行解析器（run / batch / attach / release 共用 _add_common_args）。"""
    ap = argparse.ArgumentParser(description="labmon 推模式轻量临时 worker 客户端（零第三方依赖）")
    sub = ap.add_subparsers(dest="sub", required=True)

    rp = sub.add_parser("run", help="包装执行一条实验命令并定期上报心跳与进度（支持 --keep-vm 同 host_id 交棒复用）")
    _add_common_args(rp, need_job=True)
    rp.add_argument(
        "--fail-grace", type=float, default=0.0,
        help="任务非零退出后的失败热停保修秒数（非负，>0 隐含超时自动释放；保修期内保持在线心跳支持原地接管或远程止损，正常退出忽略，默认 0）",
    )
    rp.add_argument("--log-file", default=None, help="本地实时日志路径（推荐 /tmp/labmon_<job>.log）")
    rp.add_argument("cmd", nargs=argparse.REMAINDER, help="在 -- 之后写要执行的实验命令")

    bp = sub.add_parser("batch", help="同一 host_id 单进程执行多条实验任务（顺序或 --par 多路并行），交棒期全程保活不掉线，结束统一释放")
    _add_common_args(bp, need_job=False)
    bp.add_argument(
        "--fail-grace", type=float, default=0.0,
        help="任务非零退出后的失败热停保修秒数（非负，>0 隐含超时自动释放；保修期内保持在线心跳支持原地接管或远程止损，正常退出忽略，默认 0）",
    )
    bp.add_argument(
        "--jobs", required=True,
        help="任务清单文件路径（与常规 worker 清单同一语法：每行 '<任务名> | <命令>  # est_min=...'，支持 '# labmon: par=N'）",
    )
    bp.add_argument("--continue-on-fail", action="store_true",
                    help="某条任务失败后继续执行后续任务（默认遇错停止：不再开新任务，--par 时其余在跑的跑完再收尾）")
    bp.add_argument(
        "--par", type=int, default=None,
        help="同一实例最多同时跑几路（1–{}；省略时读取清单里的 '# labmon: par=N'，未声明则为 1 即顺序）；按清单顺序空出一路补一条，全部跑完才统一收尾与 --unassign 释放".format(PAR_MAX),
    )
    bp.add_argument("--log-dir", default=None, help="可选：每条任务各写一个本地日志的目录，文件名为 <序号>_<任务 id>.log（默认不额外落盘）")

    at = sub.add_parser("attach", help="零中断补挂监控已在跑的进程并定期上报心跳与日志进度")
    _add_common_args(at, need_job=True)
    _add_target_args(at)

    rel = sub.add_parser("release", help="显式收尾释放处于 --keep-vm 交棒待命态的临时主机实例")
    _add_common_args(rel, need_job=False, need_host_id=True, allow_handover=False)
    rel.add_argument("--reason", default=None, help="可选：自定义释放原因说明")
    return ap


def _build_tracker_from_args(
    ap: argparse.ArgumentParser,
    args: argparse.Namespace,
    *,
    job_override: Optional[str] = None,
    queued_jobs: Optional[List[Dict[str, Any]]] = None,
    est_override: Optional[float] = None,
    gpus_override: Optional[List[int]] = None,
    artifact_override: Optional[str] = None,
    par_override: Optional[int] = None,
    force_merge: bool = False,
    require_instance: bool = False,
) -> EphemeralTracker:
    try:
        unassign_delay = _validate_nonneg_seconds(args.unassign_delay, "unassign_delay")
    except ValueError as e:
        ap.error("--unassign-delay 参数无效：{}".format(e))
    try:
        fail_grace = _validate_nonneg_seconds(getattr(args, "fail_grace", 0.0), "fail_grace")
    except ValueError as e:
        ap.error("--fail-grace 参数无效：{}".format(e))
    try:
        handover_grace = _validate_nonneg_seconds(getattr(args, "handover_grace", DEFAULT_HANDOVER_GRACE), "handover_grace")
    except ValueError as e:
        ap.error("--handover-grace 参数无效：{}".format(e))
    try:
        gpus = gpus_override if gpus_override is not None else _parse_gpus(args.gpus)
    except ValueError as e:
        ap.error("--gpus 参数无效：{}".format(e))
    try:
        phase = normalize_phase(getattr(args, "phase", None))
    except ValueError as e:
        ap.error("--phase 参数无效：{}".format(e))
    raw_par = par_override if par_override is not None else getattr(args, "par", None)
    par = 1 if raw_par is None else raw_par
    if isinstance(par, bool) or not isinstance(par, int) or par < 1 or par > PAR_MAX:
        ap.error("--par 必须为 1–{} 的正整数".format(PAR_MAX))
    batch_total = getattr(args, "batch_total", None)
    if batch_total is not None and (isinstance(batch_total, bool) or batch_total < 1 or batch_total > JOBS_MAX):
        raise ValueError("--batch-total 必须为 1–{} 的正整数".format(JOBS_MAX))

    keep_vm = bool(getattr(args, "keep_vm", False))
    host_id = args.host_id
    instance_id = args.instance_id
    started_at = args.started_at
    label = args.label
    accel = args.accel
    cu_rate = args.cu_rate
    sess_file = args.session_file or (default_session_file(host_id) if host_id else None)
    resumed = _load_session_state(sess_file, args.project, host_id) if (host_id and sess_file) else None
    merge_jobs = bool(force_merge)
    job_ids_before: List[str] = []
    if resumed is not None:
        if not instance_id:
            instance_id = resumed.get("instance_id")
        if instance_id == resumed.get("instance_id"):
            merge_jobs = True
            if started_at is None and resumed.get("started_at") is not None:
                started_at = float(resumed["started_at"])
            if not label and resumed.get("label"):
                label = str(resumed["label"])
            if batch_total is None and resumed.get("task_total") is not None:
                batch_total = int(resumed["task_total"])
            if isinstance(resumed.get("job_ids"), list):
                job_ids_before = [str(x) for x in resumed["job_ids"] if isinstance(x, str) and x][-JOBS_MAX:]
            if not accel and resumed.get("accel"):
                accel = str(resumed["accel"])
            if cu_rate is None and resumed.get("cu_rate") is not None:
                cu_rate = float(resumed["cu_rate"])
    elif keep_vm:
        merge_jobs = True
    if require_instance and not instance_id:
        raise RuntimeError(
            "未找到 host_id={} 的本地交棒会话且未指定 --instance-id，拒绝生成随机实例覆写看板记录；"
            "请传入 --instance-id 或 --session-file".format(host_id)
        )

    tr = EphemeralTracker(
        url=resolve_urls(args.url),
        token=resolve_token(args.token),
        project=args.project,
        job=job_override if job_override is not None else getattr(args, "job", None),
        host_id=host_id,
        instance_id=instance_id,
        label=label,
        est_min=est_override if est_override is not None else args.est,
        gpus=gpus,
        interval=args.interval,
        ttl_s=args.ttl,
        drive_root=args.drive_root,
        artifact_dir=artifact_override if artifact_override is not None else args.artifact_dir,
        allow_unmounted=args.allow_unmounted,
        ca=resolve_ca(args.ca),
        unassign=args.unassign,
        unassign_delay=unassign_delay,
        fail_grace=fail_grace,
        phase=phase,
        keep_vm=keep_vm,
        handover_grace=handover_grace,
        merge_jobs=merge_jobs,
        task_total=batch_total,
        par=par,
        queued_jobs=queued_jobs,
        session_file=sess_file or (default_session_file(host_id) if host_id else None),
        started_at=started_at,
        accel=accel,
        cu_rate=cu_rate,
        job_ids_before=job_ids_before,
    )
    if keep_vm and not tr.session_file:
        tr.session_file = default_session_file(tr.host_id)
    return tr


def main(argv: Optional[List[str]] = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.sub == "run":
        cmd = list(args.cmd)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        if not cmd:
            ap.error("请在 -- 之后提供要执行的命令")
        try:
            tracker = _build_tracker_from_args(ap, args)
            tracker.plan_jobs([tracker.job_id] if tracker.job_id else [])
        except (RuntimeError, ValueError) as e:
            print("[labmon-ephemeral] {}".format(e), file=sys.stderr)
            return 2
        return run_command_wrapped(cmd, tracker, log_file=args.log_file, grace_s=args.grace)
    if args.sub == "batch":
        if args.par is not None and (isinstance(args.par, bool) or not isinstance(args.par, int) or args.par < 1 or args.par > PAR_MAX):
            ap.error("--par 必须为 1–{} 的正整数".format(PAR_MAX))
        try:
            tasks, list_par = parse_batch_jobs(args.jobs)
            eff_par = args.par if args.par is not None else list_par
            for t in tasks:                  # --est、--artifact-dir 是整批默认，任务条目自己写的优先（#578）
                if t.get("est_min") is None and args.est is not None:
                    t["est_min"] = args.est
                if not t.get("artifact_dir") and args.artifact_dir:
                    t["artifact_dir"] = args.artifact_dir
            first = tasks[0]
            tracker = _build_tracker_from_args(
                ap,
                args,
                job_override=str(first["id"]),
                queued_jobs=tasks[1:],
                est_override=first.get("est_min"),
                artifact_override=first.get("artifact_dir"),
                par_override=eff_par,
            )
            # 实例默认卡集合（--gpus，缺省自动探测）留给后续任务与排队声明；首条任务自己写的 gpus 只覆盖首条（#578 审查）
            if first.get("gpus") is not None:
                with tracker._lock:
                    tracker._active[0].gpus = list(first["gpus"])
            check_batch_payload(tasks, tracker)
        except (RuntimeError, ValueError, OSError) as e:
            print("[labmon-ephemeral] {}".format(e), file=sys.stderr)
            return 2
        return run_batch_wrapped(
            tasks,
            tracker,
            grace_s=args.grace,
            continue_on_fail=bool(args.continue_on_fail),
            log_dir=args.log_dir,
        )
    if args.sub == "attach":
        if args.pid <= 0:
            ap.error("--pid 必须为正整数")
        try:
            tracker = _build_tracker_from_args(ap, args)
            tracker.plan_jobs([tracker.job_id] if tracker.job_id else [])
            return attach_process(args.pid, tracker, log_file=args.log, grace_s=args.grace)
        except (RuntimeError, ValueError) as e:
            print("[labmon-ephemeral] {}".format(e), file=sys.stderr)
            return 2
    if args.sub == "release":
        try:
            tracker = _build_tracker_from_args(ap, args, job_override=None, force_merge=True, require_instance=True)
        except (RuntimeError, ValueError) as e:
            print("[labmon-ephemeral] {}".format(e), file=sys.stderr)
            return 2
        return release_session(tracker, reason=args.reason)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

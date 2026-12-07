#!/usr/bin/env python3
"""Google Colab 等无固定 SSH 算力节点的零依赖最薄推模式客户端与启动胶水（Python 3.8+ 标准库）。

【已收薄（#690 C5 / #740）】
Colab 命令行运行任务与批量队列统一走 C4 临时 Agent 模式（`labmon colab launch worker`，运行统一 `labmon/worker/`）。
本文件不再包含任何子进程/批量队列执行器、清单解析或跨进程多任务状态机，仅保留最薄兜底入口与胶水：
1. Notebook 上下文管理器 `track()`（单任务进度、阶段与指标上报、远程停止、`fail_grace` 与 `unassign`）；
2. 单进程补挂 `attach`（零中断补挂已在跑的外部进程，追读日志并响应远程停止）；
3. 启动与中继胶水（`unassign_runtime`、`remaining_seconds`、`launch_detached`、`launch_check`、`relay_probe`、`relay_signal`）。

用法 1（单进程补挂，零中断接入监控）：
    python3 labmon_ephemeral.py attach \\
        --url https://board.example.com \\
        --project proj-a --job exp1_seed0 \\
        --pid 12345 --log /tmp/train.log \\
        --unassign

用法 2（Notebook 上下文管理器）：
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
import math
import os
import re
import secrets
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Callable, Dict, Iterable, Iterator, List, Optional, Sequence, Tuple, Union

GIB = float(1 << 30)
PROGRESS_RE = re.compile(r"PROGRESS\s+(\d+)/(\d+)")
DEFAULT_INTERVAL = 30
DEFAULT_SAMPLE_INTERVAL = 10.0
UTIL_WIN_S = 600.0
BUSY_WIN_S = 3600.0
WIN_MIN_SAMPLES = 3
CPU_MIN_DT_S = 0.5
DEFAULT_TTL = 180
DEFAULT_MAX_HOURS = 24.0
DEFAULT_GRACE = 15
DEFAULT_ATTACH_POLL = 0.5
ATTACH_LOG_TAIL_BYTES = 32 * 1024
ATTACH_LOG_PENDING_MAX = 64 * 1024
ATTACH_LOG_READ_CHUNK = 64 * 1024
LAST_LINE_MAX = 200
STORAGE_MAX = 4
PUSH_MAX_BYTES = 128 * 1024
DEFAULT_PUSH_TIMEOUT = 8.0
START_WAIT_S = 1.5
FINISH_TIMEOUT_S = 4.0
FINISH_BUDGET_S = 12.0
FINISH_LOCK_WAIT_S = 5.0
FINISH_RETRIES = 2
FINISH_BACKOFF_S = 1.0
DEGRADED_FAIL_STREAK = 2
DEGRADED_TIMEOUT_S = 2.0
DEGRADED_BUDGET_S = 4.0
DEGRADED_LOCK_WAIT_S = 1.5
# 第一次收到看板 200 时打到标准错误的上线标记（#675）：`labmon colab launch` 经短 exec 在远端日志里找它，确认这台已在看板在线
ONLINE_MARK = "LABMON_ONLINE"
LAUNCH_DIR = "/tmp/labmon"            # labmon colab launch 在远端放客户端与启动日志的目录（容器本地盘）
LAUNCH_TAIL_BYTES = 2048
BOOT_ID_PATH = "/proc/sys/kernel/random/boot_id"
_INSTANCE_ID_BAD_RE = re.compile(r"[^A-Za-z0-9_.:-]+")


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


def detect_boot_id(path: str = BOOT_ID_PATH) -> Optional[str]:
    """读取 Linux 内核每次启动生成的唯一 boot_id（只读单文件，读不到返回 None，#817）。"""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            val = fh.read().strip()
        return val or None
    except OSError:
        return None


def boot_instance_id(
    boot_id: Optional[str],
    *,
    pid: Optional[int] = None,
    starttime: Optional[int] = None,
) -> Optional[str]:
    """由远端内核 boot_id 与目标进程 (pid, starttime) 派生稳定 instance_id（#817）。

    仅当同时具备合法 boot_id、正整数 pid 与非负整数 starttime 时返回稳定标识：
    - 同台未重启 VM 上重连同一在跑进程保持相同 instance_id，不把在跑任务误结转为 failed；
    - 切换新进程/重跑同名任务、重启或新开 VM 均自然获得新 instance_id；
    - 未传 --pid 或拿不到 boot_id/starttime 时返回 None，回退随机 run-...。
    """
    if not isinstance(boot_id, str):
        return None
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return None
    if isinstance(starttime, bool) or not isinstance(starttime, int) or starttime < 0:
        return None
    clean = _INSTANCE_ID_BAD_RE.sub("", boot_id.strip().lower()).lstrip("_.:-")
    if not clean:
        return None
    suffix = "-p{}-{}".format(pid, starttime)
    head_max = 64 - 5 - len(suffix)
    if head_max < 8:
        import hashlib
        digest = hashlib.sha256("{}|{}|{}".format(clean, pid, starttime).encode("utf-8")).hexdigest()[:24]
        return "boot-" + digest
    if len(clean) > head_max:
        compact = clean.replace("-", "")
        if len(compact) <= head_max:
            clean = compact
        else:
            import hashlib
            clean = hashlib.sha256(clean.encode("utf-8")).hexdigest()[:min(24, head_max)]
    return "boot-" + clean + suffix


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
    """校验并规范化临时主机心跳 phase（唯一实现位于 worker/pure.py，#576、#786）。"""
    return _load_worker_pure().normalize_phase(raw, allow_none=allow_none)


def parse_phase(line: str) -> Optional[str]:
    """从日志行解析 PHASE <phase> 阶段切换标记（唯一实现位于 worker/pure.py，#576、#786）。"""
    return _load_worker_pure().parse_phase(line)


_PURE_MOD_CACHE: Dict[str, Any] = {}
_EMBEDDED_PURE_Z: Optional[str] = None  # 仅由服务端 GET /api/client/ephemeral.py 动态注入 worker/pure.py（供 detect_started_at / PHASE 解析单点复用，零源码重复）


def _load_worker_pure() -> Any:
    """加载共用纯模块 worker/pure.py（仅用于复用 detect_started_at 唯一实现，绝不复制第二份）：
    1. 包内导入时直接复用 labmon.worker.pure；
    2. 远端单文件运行时加载同级 worker/pure.py（由 labmon colab launch 自动下发）或 pure.py；
    3. 经 GET /api/client/ephemeral.py 下载的单文件版自带 _EMBEDDED_PURE_Z；
    4. 均不可得时 fail-closed 报错，不回退第二份手写实现。"""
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
        "未找到共用纯模块 worker/pure.py：请用 `labmon colab launch` 启动（会自动随客户端下发）、"
        "经看板 GET /api/client/ephemeral.py 下载，或将 labmon/worker/pure.py 放到与 labmon_ephemeral.py 同级的 worker/pure.py"
    )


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


def _fit_payload(payload: Dict[str, Any]) -> None:
    """单任务载荷安全兜底裁剪：超过 PUSH_MAX_BYTES 时依次裁掉末行文本与过长存储列表。"""
    if _payload_bytes(payload) <= PUSH_MAX_BYTES:
        return
    for it in payload.get("jobs") or []:
        it["last_line"] = None
    if _payload_bytes(payload) > PUSH_MAX_BYTES:
        payload["storage"] = (payload.get("storage") or [])[:STORAGE_MAX]


class _Job:
    """单条在跑任务的状态（字段在 tracker._lock 下读写）。"""

    def __init__(
        self,
        jid: str,
        *,
        gpus: List[int],
        est_min: Optional[float],
        artifact_dir: Optional[str],
        start_ts: float,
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
            snap["phase"] = self.phase
        return snap


class EphemeralTracker:
    """最薄单任务心跳上报器，支撑 Notebook track()、单进程 attach 与纯内网 colab relay。"""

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
        started_at: Optional[float] = None,
        accel: Optional[str] = None,
        cu_rate: Optional[float] = None,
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
        self._stop_hooks: Tuple[Callable[[], None], ...] = (on_stop,) if on_stop is not None else ()
        self._hook_lock = threading.Lock()
        self._releaser = releaser   # 释放实例：缺省 unassign_runtime，colab relay 注入本机 colab stop（#577）
        self.ca = resolve_ca(ca) if ca is not None else None
        self.unassign_delay = delay
        self.unassign = bool(unassign) or (delay > 0.0)
        self.fail_grace = fgrace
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
        self._job: Optional[_Job] = (
            _Job(str(job), gpus=self._default_gpus, est_min=est_min, artifact_dir=artifact_dir, start_ts=now0, phase=init_phase)
            if job else None
        )
        self._settled_job: Optional[Dict[str, Any]] = None
        self._released = False
        self._release_reason: Optional[str] = None
        self._grace_until: Optional[float] = None
        self._phase: str = init_phase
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
        with self._hook_lock:
            self._stop_hooks = self._stop_hooks + (fn,)

    def remove_stop_hook(self, fn: Callable[[], None]) -> None:
        with self._hook_lock:
            self._stop_hooks = tuple(h for h in self._stop_hooks if h is not fn)

    @property
    def job_id(self) -> Optional[str]:
        with self._lock:
            return self._job.id if self._job is not None else None

    def progress(self, current: int, total: int, line: Optional[str] = None) -> None:
        """手动更新当前任务的进度（Notebook 模式常用）。"""
        now = time.time()
        with self._lock:
            cur = self._job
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
        return self._job.phase if self._job is not None else self._phase

    @property
    def phase(self) -> str:
        """返回当前运行阶段（provisioning/staging/running/grace）。"""
        with self._lock:
            return self._phase_unlocked()

    def set_phase(self, phase: str, *, push: bool = False) -> str:
        """动态切换运行阶段（Notebook 或自定义脚本常用）；push=True 时立即触发一次在线心跳。"""
        norm = normalize_phase(phase, allow_none=False)
        assert norm is not None
        with self._lock:
            self._phase = norm
            if self._job is not None:
                self._job.switch_phase(norm)
        if push and not self._finished:
            self.heartbeat()
        return norm

    def feed_line(self, line: str) -> None:
        """解析一行日志输出，更新当前任务的 PROGRESS、PHASE 与尾行。"""
        clean = " ".join(str(line).splitlines()).strip()
        if not clean:
            return
        now = time.time()
        pr = parse_progress(clean)
        ph = parse_phase(clean)
        with self._lock:
            cur = self._job
            if cur is None:
                if ph is not None:
                    self._phase = ph
                return
            if ph is not None:                       # 先切阶段（切回 running 会清掉准备期进度），再记本行的进度（#576）
                cur.switch_phase(ph)
            if pr is not None:
                cur.progress = pr
            cur.last_line = clean[:LAST_LINE_MAX]
            cur.log_mtime = now

    def _sample_once(self, now: Optional[float] = None, *, allow_grace: bool = False) -> None:
        """每 10 秒轻采 GPU/CPU/内存写入内存滑窗并累计当前任务运行期均值与峰值；finish() 后仅在失败保修期内刷新主机实时指标，任务统计始终冻结。"""
        if self._finished and not (allow_grace and self._grace_until is not None):
            return
        ts = time.time() if now is None else float(now)
        with self._lock:
            before = self._job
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
            jb = self._job
            if jb is not None and jb is before:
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

    def _settle_active_unlocked(self, *, ok: bool, rc: int, note: Optional[str], now: float) -> None:
        """当前任务落终态并冻结。"""
        jb = self._job
        if jb is None:
            return
        jb.status = "done" if ok else "failed"
        jb.rc = int(rc)
        jb.end_ts = now
        if note:
            jb.last_line = str(note)[:LAST_LINE_MAX]
            jb.log_mtime = now
        self._settled_job = jb.snapshot()
        self._job = None

    def build_payload(self, *, closing: bool = False) -> Dict[str, Any]:
        """构造单任务心跳载荷。"""
        now = time.time()
        if not closing:
            need_sample = False
            in_grace = False
            with self._lock:
                in_grace = self._grace_until is not None and self._job is None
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
            jobs_list: List[Dict[str, Any]] = []
            if self._job is not None:
                jobs_list.append(self._job.snapshot())
            elif self._settled_job is not None:
                jobs_list.append(dict(self._settled_job))
            has_running = any(j.get("status") == "running" for j in jobs_list)
            has_failed = any(j.get("status") == "failed" for j in jobs_list)
            grace_until = self._grace_until if (not closing and has_failed and not has_running) else None
            phase = self._phase_unlocked() if not closing else None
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
        if grace_until is not None:
            payload["grace_until"] = round(grace_until, 3)
        if closing:
            payload["released"] = bool(self._released)
            if self._release_reason:
                payload["release_reason"] = self._release_reason
        if self.cu_rate is not None:
            payload["cu_rate"] = self.cu_rate
        _fit_payload(payload)
        return payload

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
        """在线心跳（closing=False）的唯一发送入口（#577）：后台心跳循环、track / attach 的立即上报（阶段切换、
        失败保修期）与 colab relay 主循环都走这里。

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
            payload = self.build_payload(closing=closing)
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

        with self._lock:
            self._grace_until = None
            self._released = True
            self._release_reason = rel_reason
        self.push_once(closing=True)
        if do_unassign:
            self._release()
        else:
            print("[labmon-ephemeral] 失败保修期已接管，跳过自动释放，保留实例", file=sys.stderr, flush=True)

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
            self._released = True
            self._release_reason = rel_reason
        # _push_lock 在防阻塞预算内等待在途普通心跳返回后，再发送最终 closing=True 状态
        self.push_once(closing=True)
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=0.2)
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
    started_at: Optional[float] = None,
    accel: Optional[str] = None,
    cu_rate: Optional[float] = None,
    poster=None,
):
    """Notebook 单任务上下文管理器：自动启动后台心跳并在退出或异常时上报终态。"""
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
        cur = tracker._job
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
        boot_id = detect_boot_id()
        if boot_id:
            out["boot_id"] = boot_id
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


def _add_track_args(
    parser: argparse.ArgumentParser,
    *,
    need_job: bool = True,
    need_host_id: bool = False,
    ttl_default: Optional[int] = DEFAULT_TTL,
    ttl_help: Optional[str] = None,
) -> None:
    """attach 与本机 `labmon colab relay`（#577）共用的任务与上报参数（唯一定义）。"""
    parser.add_argument("--project", required=True, help="项目 id（与 monitor.toml 一致）")
    if need_job:
        parser.add_argument("--job", required=True, help="任务 id")
    parser.add_argument(
        "--host-id", required=need_host_id, default=None,
        help="临时主机标识（缺省自动生成，不能与 hosts.toml 重名）",
    )
    parser.add_argument("--instance-id", default=None, help="本次实例唯一标识（relay 带 --pid 时缺省按远端 boot_id 与目标进程派生，其余自动生成）")
    parser.add_argument("--label", default=None, help="页面显示名")
    parser.add_argument("--est", type=float, default=None, help="预计时长（分钟）")
    parser.add_argument("--gpus", default=None, help="所用 GPU 序号，逗号分隔；纯 CPU 写 none")
    parser.add_argument("--interval", type=float, default=DEFAULT_INTERVAL, help="心跳间隔秒数（默认 30）")
    parser.add_argument("--ttl", type=int, default=ttl_default, help=ttl_help or "服务端失联超时秒数（90–600，默认 180）")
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
        "--phase", default=None, choices=_load_worker_pure().PHASES,
        help="初始运行阶段（provisioning/staging/running/postprocess/grace，缺省 running；非 running 阶段暂停 noprogress 告警与 ETA 推演，postprocess 享 20 分钟 gpu_idle 豁免，日志输出 PHASE <phase> 可动态切换）",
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
) -> None:
    """attach 子命令的公共上报与释放参数定义。"""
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


def build_parser() -> argparse.ArgumentParser:
    """构造 labmon_ephemeral.py 的最薄命令行解析器（仅保留单进程补挂 attach；执行任务统一走 `labmon colab launch worker`）。"""
    ap = argparse.ArgumentParser(
        description="labmon 推模式最薄临时客户端（仅保留单进程 attach 与 Notebook track()；运行队列统一用 `labmon colab launch worker`）"
    )
    sub = ap.add_subparsers(dest="sub", required=True)

    at = sub.add_parser("attach", help="零中断补挂监控已在跑的外部进程并定期上报心跳与日志进度")
    _add_common_args(at, need_job=True)
    _add_target_args(at)
    return ap


def _build_tracker_from_args(ap: argparse.ArgumentParser, args: argparse.Namespace) -> EphemeralTracker:
    try:
        unassign_delay = _validate_nonneg_seconds(args.unassign_delay, "unassign_delay")
    except ValueError as e:
        ap.error("--unassign-delay 参数无效：{}".format(e))
    try:
        gpus = _parse_gpus(args.gpus)
    except ValueError as e:
        ap.error("--gpus 参数无效：{}".format(e))
    try:
        phase = normalize_phase(getattr(args, "phase", None))
    except ValueError as e:
        ap.error("--phase 参数无效：{}".format(e))

    return EphemeralTracker(
        url=resolve_urls(args.url),
        token=resolve_token(args.token),
        project=args.project,
        job=args.job,
        host_id=args.host_id,
        instance_id=args.instance_id,
        label=args.label,
        est_min=args.est,
        gpus=gpus,
        interval=args.interval,
        ttl_s=args.ttl,
        drive_root=args.drive_root,
        artifact_dir=args.artifact_dir,
        allow_unmounted=args.allow_unmounted,
        ca=resolve_ca(args.ca),
        unassign=args.unassign,
        unassign_delay=unassign_delay,
        phase=phase,
        started_at=args.started_at,
        accel=args.accel,
        cu_rate=args.cu_rate,
    )


def main(argv: Optional[List[str]] = None) -> int:
    ap = build_parser()
    args = ap.parse_args(argv)
    if args.sub == "attach":
        if args.pid <= 0:
            ap.error("--pid 必须为正整数")
        try:
            tracker = _build_tracker_from_args(ap, args)
            return attach_process(args.pid, tracker, log_file=args.log, grace_s=args.grace)
        except (RuntimeError, ValueError) as e:
            print("[labmon-ephemeral] {}".format(e), file=sys.stderr)
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

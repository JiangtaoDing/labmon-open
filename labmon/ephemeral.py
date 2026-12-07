"""推模式轻量临时主机（Google Colab、Kaggle 等无固定 SSH 与实验室共享盘的算力节点，#213）。

状态存放在 <状态目录>/ephemeral/<host_id>.json，绝不写入 hosts.toml，也不写入 labmon/disk.py。
- 入口：POST /api/ephemeral/push（serve.ROUTES：project 作用域、归属校验、128 KiB 请求体上限、主备租约）。
- 生命周期：以服务端时钟与 last_seen 判定 online → down（重启宽限取 max(last_seen, deploy.RUNNING["started"])）；
  心跳超时或退出时若仍有 running 任务，自动结转为 failed 并经 overview._keep_usage 写入 SQLite usage 表；
  总览离线满 1 小时（无丢失任务）自动隐去卡片，离线满 7 天自动清理状态文件与曲线文件（usage 保留 30 天）。
- 协同与隔离：检测同项目多在线实例同时 running 相同 job_id 返回 warnings 并产 ephemeral_dup: 告警；
  云盘剩余低于 CLOUD_LOW_GB（1 GiB）标红并产项目级会话告警 disk_low:。
"""
from __future__ import annotations

import calendar
from collections import OrderedDict
import datetime
try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]
import json
import math
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from . import caps as CP
from . import deploy as DP
from . import lease as LS
from . import projects as PJ
from . import store as DB
from .config import GIB, POOL, all_hosts, fmt_dur, fmt_time, pick_color
from .records import log_events
from .state import file_sig, load_json, save_json, state_dir, state_root
from .worker import pure as WP
from .worker.pure import overrun_left

EPHEMERAL_QUEUE = "ephemeral"
HOST_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
INSTANCE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,63}$")
USER_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
RESERVED_HOSTS = frozenset({POOL, "__local__", "all"})

TTL_DEFAULT = 180
TTL_MIN = 90
TTL_MAX = 600
HANDOVER_DEFAULT_S = 600
HANDOVER_MAX_S = 3600
NEXT_HEARTBEAT_S = 30
PUSH_MAX_BYTES = 128 * 1024
COLAB_MAX_BYTES = 8 * 1024
CLEANUP_MAX_BYTES = 8 * 1024
MIN_PUSH_GAP_S = 5.0
MAX_ACTIVE_PER_PROJECT = 5
STORAGE_MAX = 4
GPUS_MAX = 16
JOBS_MAX = 128
LABEL_MAX = 60
ACCEL_MAX = 32
LAST_LINE_MAX = 200
RELEASE_REASON_MAX = 120
ARTIFACT_DIR_MAX = 256
CLOUD_LOW_GB = 1.0
MAX_RUN_HOURS = 24.0
MAX_RUN_S = int(MAX_RUN_HOURS * 3600)
TTL_WARN_LEFT_S = 2 * 3600
TTL_OVERRUN_MARGIN_S = 15 * 60
OVERVIEW_HIDE_S = 3600
OVERVIEW_LOST_HIDE_S = 24 * 3600
PURGE_S = 7 * 86400
COLAB_SYNC_STALE_S = 1800        # 个人 Colab 同步快照满 30 分钟算过时（colab_sync_stale，#520）
COLAB_LOW_CU = 20.0              # colab_budget：余额低于这么多 CU 算偏低（约 A100 1.5 小时、L4 4 小时，#700）
SPEC_RATE_DAYS = 30              # colab_budget：规格的 CU/hr 回看最近这么多天的用量行（spec_cu_rates，#700）
CU_LOT_TTL_DAYS = 90             # 一批 CU 发放后多久到期（天）：Colab 公开说明是 90 天（以 Colab 页面为准，#700、#742）
CU_LOT_TTL_S = CU_LOT_TTL_DAYS * 86400
SUB_MONTHLY_CU_MAX = 100_000.0   # 月度订阅单期赠额校验上限（#742）
CU_GRANT_TOL = 1.0               # 两次同步之间余额上升超过这么多 CU 才记一批发放（读数两位小数，期间消耗按速率估有误差）
CU_LOTS_MAX = 24                 # 批次账最多留几批（按月发放约两年），多了把最早的两批并成一批
DRIVE_FULL_PCT = 90.0            # labmon status：Drive 用量到这个百分比提示回收站占多少（#700）
RCLONE_TIMEOUT_S = 30
RCLONE_CLEANUP_TIMEOUT_S = 60                  # rclone cleanup 清空 Drive 回收站超时（秒，#768）
_DRIVE_REMOTE_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]{0,63}$")
DRIVE_SHARED_DIRS = ("datasets", "weights", "envs", "cache", "tmp-transfer")
DRIVE_SHARED_SET = frozenset(DRIVE_SHARED_DIRS)
DRIVE_SCAN_SCOPES = frozenset({"full", "labmon_only"})
DRIVE_SCAN_DELTA_BYTES = 64 * 1024 * 1024    # 64 MiB：live = used - trashed 变动满此门槛才触发重扫（#712）
DRIVE_SCAN_COOL_S = 45 * 60                  # 45 分钟默认扫描冷却（LABMON_DRIVE_SCAN_COOL_S 可覆盖，#712）
DRIVE_SCAN_TIMEOUT_S = 30                    # rclone lsjson 独立短超时（秒，#712）
DRIVE_SCAN_MAX_ENTRIES = 50_000              # 全盘条目上限，超出降级仅扫 labmon/（#712）
DRIVE_SCAN_MAX_OUT_BYTES = 32 * 1024 * 1024  # lsjson 输出字节上限，防超大盘打爆内存（#712）
DRIVE_PROJECTS_MAX = 64                      # 脱敏汇总最多保留的项目数，超出并入 other_drive_gb（#712）
DRIVE_HISTORY_KEEP_S = 30 * 86400            # Drive 走势保留 30 天（#712）
DRIVE_HISTORY_STEP_S = 3600                  # 常规每小时记 1 点（#712）
DRIVE_HISTORY_MIN_GAP_S = 300                # 显著变动时最短追加间隔 5 分钟（#712）
DRIVE_HISTORY_DELTA_GB = 0.06                # 约 64 MiB（#712）
DRIVE_HISTORY_MAX = 200                      # 最多保留 200 个走势点（#712）
COLAB_SYNC_EVERY_S = 900.0       # 本机长跑命令（keepalive、relay）顺带同步 CU 余额的间隔（PeriodicSync，#700）：小于判过时的 30 分钟
UNMONITORED_GAP_S = 600          # ephemeral_unmonitored：首次偏高后要再隔满 10 分钟的一次同步仍偏高才报（避开开卡空档与 --unassign-delay 300 宽限，#676）

JOB_STATUSES = frozenset({"running", "done", "failed"})
STORAGE_KINDS = frozenset({"cloud", "local"})
PHASES = WP.PHASES
PHASE_SET = WP.PHASE_SET
PHASE_LABELS = {
    "provisioning": "抢卡中",
    "staging": "准备中",
    "running": "运行中",
    "postprocess": "收尾中",
    "grace": "保修中",
}
POSTPROCESS_MAX_MIN = 20                     # postprocess 收尾阶段 gpu_idle 豁免硬时长上限（分钟，#786）：防忘切回或卡死无限空烧 CU
POSTPROCESS_MAX_S = POSTPROCESS_MAX_MIN * 60

_LOCK = threading.Lock()
_READ_CACHE_LOCK = threading.Lock()
_EP_DIR_CACHE: OrderedDict[str, tuple[tuple[int, int, int], tuple[tuple[str, tuple[int, int, int] | None], ...], tuple[dict, ...]]] = OrderedDict()
_EP_FILE_CACHE: OrderedDict[str, tuple[tuple[int, int, int], dict | None]] = OrderedDict()
_COLAB_FILE_CACHE: OrderedDict[str, tuple[tuple[int, int, int], dict]] = OrderedDict()


class EphemeralError(Exception):
    """临时主机上报校验或状态异常，带 HTTP 状态码。"""

    def __init__(self, code: int, msg: str):
        super().__init__(msg)
        self.code = code
        self.msg = msg


def _dir() -> Path:
    return state_dir() / "ephemeral"


def _file(hid: str) -> Path:
    return _dir() / f"{hid}.json"


def _root_for(hid: str) -> str:
    return f"ephemeral/{hid}"


@contextmanager
def _locked():
    """ephemeral 状态目录读改写的进程内与跨进程互斥锁。"""
    with _LOCK:
        d = _dir()
        d.mkdir(parents=True, exist_ok=True)
        with open(d / ".lock", "w") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX)
            yield


def normalize_phase(raw, *, allow_none: bool = True) -> str | None:
    """校验并规范化临时主机心跳 phase（唯一实现位于 worker.pure.normalize_phase，#576、#786）：
    允许 provisioning/staging/running/postprocess/grace，大小写不敏感。"""
    try:
        return WP.normalize_phase(raw, allow_none=allow_none)
    except ValueError as e:
        raise EphemeralError(400, str(e)) from None


def effective_phase(raw_phase: str | None, *, online: bool, grace_until: float | None = None) -> str | None:
    """统一判定临时主机有效 phase（唯一实现，#576）：离线为 None；grace 仅由有效 grace_until 派生；其余合法值透传，省略默认 running。"""
    if not online:
        return None
    if grace_until is not None:
        return "grace"
    if raw_phase in PHASE_SET and raw_phase != "grace":
        return raw_phase
    return "running"


def is_running_phase(phase: str | None) -> bool:
    """判断阶段是否处于正式运行态（唯一实现，#576）：省略或 running 视为运行态，非 running 阶段暂停 noprogress 与 ETA 推演。"""
    return phase is None or phase == "running"


def job_phase(j: dict, inst_phase: str | None) -> str | None:
    """一路在跑任务的有效阶段（唯一实现，#684）：实例离线为 None、失败保修（grace）随实例；
    任务行自报的合法阶段优先（grace 只由实例的 grace_until 派生，任务行报的不算），旧客户端不报的随实例。"""
    if inst_phase is None or inst_phase == "grace":
        return inst_phase
    ph = j.get("phase")
    return ph if ph in PHASE_SET and ph != "grace" else inst_phase


def phase_label(phase: str | None) -> str:
    """返回阶段的中文展示标签（唯一实现，#576）。"""
    return PHASE_LABELS.get(phase or "running", str(phase or "运行中"))


def phase_gpu_idle_mode(host_phase: str | None, running_gpu_jobs=()) -> str:
    """统一判定一台主机此刻对 gpu_idle 的阶段豁免模式（唯一实现，#786）：
    - "prep"：处于 provisioning / staging / grace 准备或保修阶段，豁免 gpu_idle；
    - "postprocess"：处于显式收尾阶段，仅在 POSTPROCESS_MAX_S 硬时长上限内豁免 gpu_idle，超时恢复告警；
    - "running"：正式运行态（含多路混排只要存在任意 running 要卡任务），绝不豁免 gpu_idle。"""
    if host_phase in ("provisioning", "staging", "grace"):
        return "prep"
    jobs = list(running_gpu_jobs or ())
    if jobs:
        if any(is_running_phase(j.get("phase")) for j in jobs):
            return "running"
        if any(j.get("phase") == "postprocess" for j in jobs):
            return "postprocess"
        return "prep"
    if host_phase == "postprocess":
        return "postprocess"
    return "running"


HIGH_RAM_GB = 40.0
SPEC_UNKNOWN = "未知规格"
_SPEC_VENDOR = re.compile(r"^(NVIDIA|Tesla)\s+", re.I)
HIGH_RAM_SUFFIX = " 高内存"

# S7（#690 Q14 / #726）：按时/按 CU 计费临时实例 gpu_idle 收紧分档（CU/hr 下限 → 收紧后空转门槛分钟数）
GPU_IDLE_TIERS: tuple[tuple[float, float], ...] = (
    (10.0, 5.0),    # 高耗档（A100 / H100 等 ≥10 CU/hr）
    (3.0, 8.0),     # 中耗档（L4 / V100 等 3–10 CU/hr）
    (0.0, 10.0),    # 常规档（T4 等 <3 CU/hr）
)
_HIGH_CU_ACCEL_RE = re.compile(r"(?:^|[^A-Za-z0-9]|\d+x)(H100|H200|B200|A100)\b", re.I)
_MID_CU_ACCEL_RE = re.compile(r"(?:^|[^A-Za-z0-9]|\d+x)(L4|V100|A10G|A10|L40S?|RTX\s*4090|RTX\s*5090)\b", re.I)
_RCLONE_REMOTE_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{1,31}:")
_DRIVE_MOUNT_PREFIXES = ("/content/drive", "/gdrive")


def effective_cu_rate(hd: dict | None, *, spec_rates: dict[str, float] | None = None) -> tuple[float | None, str]:
    """解析临时实例的有效 CU/hr 速率与展示说明（唯一实现，#690 S7 / #726）：
    1. 实例上报的 cu_rate（经 _valid_cu_rate 校验 > 0）；
    2. 未上报时取同规格最近观测速率（spec_rates[spec]）；
    3. 均缺失时返回 (None, 规格或加速器名)，绝不伪造实测速率数字。"""
    hd = hd or {}
    rate = _valid_cu_rate(hd.get("cu_rate"))
    if rate is not None:
        return rate, f"约 {rate:g} CU/hr"
    spec = str(hd.get("spec") or "").strip()
    if not spec:
        accel = rec_accel(hd)
        spec = spec_of(accel, rec_mem_gb(hd)) if accel else ""
    if spec and spec_rates:
        sr = _valid_cu_rate(spec_rates.get(spec))
        if sr is not None:
            return sr, f"约 {sr:g} CU/hr"
    label = spec or rec_accel(hd)
    return None, (label if label and label != SPEC_UNKNOWN else "")


def gpu_idle_threshold(
    hd: dict | None,
    base_min: float,
    *,
    spec_rates: dict[str, float] | None = None,
) -> tuple[float, float | None, str]:
    """按 CU/hr 速率收紧临时实例的 gpu_idle 空转门槛（唯一实现，#690 S7 / #726）：
    返回 (有效门槛分钟数, 有效 CU/hr 速率或 None, 速率/规格描述)。
    收紧后的门槛始终不超过项目配置的 base_min（且不低于 1 分钟）：
    - 高耗档（≥10 CU/hr，或 H100/A100/B200 等）：min(base_min, 5)；
    - 中耗档（≥3 CU/hr，或 L4/V100/A10G 等）：min(base_min, 8)；
    - 常规档（其余 GPU 临时实例）：min(base_min, 10)。"""
    hd = hd or {}
    rate, desc = effective_cu_rate(hd, spec_rates=spec_rates)
    tight = GPU_IDLE_TIERS[-1][1]
    if rate is not None:
        for lo, mins in GPU_IDLE_TIERS:
            if rate >= lo:
                tight = mins
                break
    else:
        gpu_names = [str(g.get("name") or "") for g in hd.get("gpus") or () if isinstance(g, dict)]
        accel = " ".join(filter(None, (str(hd.get("accel") or ""), str(hd.get("spec") or ""), rec_accel(hd), *gpu_names)))
        if _HIGH_CU_ACCEL_RE.search(accel):
            tight = GPU_IDLE_TIERS[0][1]
        elif _MID_CU_ACCEL_RE.search(accel):
            tight = GPU_IDLE_TIERS[1][1]
    eff = max(1.0, min(float(base_min), tight))
    return eff, rate, desc


def _norm_vol_path(p: str) -> str:
    s = p.strip().replace("\\", "/")
    while len(s) > 1 and s.endswith("/"):
        s = s[:-1]
    return s


def _path_under(path: str, prefix: str, *, case_insensitive: bool = False) -> bool:
    a = path.lower() if case_insensitive else path
    b = prefix.lower() if case_insensitive else prefix
    if b == "/":
        return a.startswith("/")
    return a == b or a.startswith(b + "/")


def artifact_vol(artifact_dir: str | None, storage: list[dict] | None = None) -> dict | None:
    """判定临时实例任务产物目录落在 Google Drive 还是容器本地盘（唯一实现，#690 S8 / #726）：
    - 优先按实例上报的 storage / mounts（{kind: "cloud"|"local", path}）做路径段边界最长前缀匹配；
    - 未传 storage 或未命中时按规则兜底：/content/drive（含子路径）或 rclone 远端前缀（如 gdrive:...）归为 "drive"，
      其余路径归为 "local"；
    - 返回 {vol: "drive"|"local", persistent: bool, label: str, hint: str}；空路径返回 None。"""
    if not isinstance(artifact_dir, str) or not artifact_dir.strip():
        return None
    raw = artifact_dir.strip()
    vol: str | None = None
    if _RCLONE_REMOTE_RE.match(raw):
        vol = "drive"
    else:
        norm = _norm_vol_path(raw)
        best_len = -1
        for item in storage or ():
            if not isinstance(item, dict):
                continue
            sp = item.get("path")
            sk = item.get("kind")
            if not isinstance(sp, str) or not sp.strip() or sk not in STORAGE_KINDS:
                continue
            snp = _norm_vol_path(sp)
            if _path_under(norm, snp) and len(snp) > best_len:
                best_len = len(snp)
                vol = "drive" if sk == "cloud" else "local"
        # 已知 Google Drive 子挂载路径（如 /content/drive/...）参与同一最长前缀比对，
        # 避免客户端未传 --drive-root 时默认上报的 /content 本地父目录覆盖真实 Drive 子路径（#726）
        for pfx in _DRIVE_MOUNT_PREFIXES:
            snp = _norm_vol_path(pfx)
            if _path_under(norm, snp, case_insensitive=True) and len(snp) >= best_len:
                best_len = len(snp)
                vol = "drive"
        if vol is None:
            vol = "local"
    if vol == "drive":
        return {
            "vol": "drive",
            "persistent": True,
            "label": "Google Drive",
            "hint": "实例释放后保留",
        }
    return {
        "vol": "local",
        "persistent": False,
        "label": "容器本地盘",
        "hint": "实例销毁即丢失，请先同步至 Drive 或拷回本机再释放",
    }


def artifact_vol_text(artifact_dir: str | None, storage: list[dict] | None = None, *, short: bool = False) -> str:
    """将产物目录与落盘位置格式化为统一中文说明（唯一实现，#690 S8 / #726）。"""
    info = artifact_vol(artifact_dir, storage)
    if info is None:
        return ""
    raw = str(artifact_dir).strip()
    if short:
        tag = "Drive · 释放后保留" if info["persistent"] else "本地盘 · 销毁即丢失"
        return f"{raw}（{tag}）"
    return f"{raw}（{info['label']}，{info['hint']}）"


def rec_mem_gb(rec: dict) -> float | None:
    """临时主机记录里的实例内存上限（GiB），没报或为 0 时为 None。"""
    mem = rec.get("mem") if isinstance(rec, dict) else None
    lim = mem.get("limit_gb") if isinstance(mem, dict) else None
    if isinstance(lim, bool) or not isinstance(lim, (int, float)) or not math.isfinite(float(lim)) or lim <= 0:
        return None
    return round(float(lim), 2)


def spec_of(accel, mem_gb=None) -> str:
    """临时实例的规格名（唯一实现，#677）：抢卡随机分配、关掉开不回来，历史与分组按规格不按实例名。
    规格 = 客户端上报的 accel（L4、2xT4、TPU v5e-1、CPU…，去掉 NVIDIA / Tesla 前缀、空白合一，空为“未知规格”），内存上限 ≥ HIGH_RAM_GB 时加“ 高内存”。"""
    a = _SPEC_VENDOR.sub("", " ".join(str(accel or "").split())) or SPEC_UNKNOWN
    if isinstance(mem_gb, (int, float)) and not isinstance(mem_gb, bool) and math.isfinite(float(mem_gb)) and float(mem_gb) >= HIGH_RAM_GB:
        return a + HIGH_RAM_SUFFIX
    return a


def rec_accel(rec: dict) -> str:
    """一条临时主机记录的加速器型号（唯一入口）：上报的 accel，旧客户端没报时取首卡型号；都没有为空串。
    规格（rec_spec）、实时用量与终态用量行（_record_usage）都经它取，实例结束后仍归同一规格。"""
    accel = str(rec.get("accel") or "").strip()
    if not accel:
        g0 = (rec.get("gpus") or [None])[0]
        accel = str(g0.get("name") or "").strip() if isinstance(g0, dict) else ""
    return accel


def rec_spec(rec: dict) -> str:
    """一条临时主机记录的规格名（spec_of 的记录入口）。"""
    return spec_of(rec_accel(rec), rec_mem_gb(rec))


def _clean_text(raw, label: str, limit: int, *, required: bool = False, truncate: bool = False) -> str | None:
    if raw is None:
        if required:
            raise EphemeralError(400, f"缺少 {label}")
        return None
    if not isinstance(raw, str):
        raise EphemeralError(400, f"{label} 须为字符串")
    if "\x00" in raw or any(0xD800 <= ord(c) <= 0xDFFF for c in raw):
        raise EphemeralError(400, f"{label} 含非法字符")
    text = " ".join(raw.replace("\r", "\n").splitlines()).strip()
    text = "".join(c for c in text if ord(c) >= 32)
    if required and not text:
        raise EphemeralError(400, f"{label} 不能为空")
    if len(text) > limit:
        if truncate:
            return text[:limit]
        raise EphemeralError(400, f"{label} 长度不能超过 {limit} 字符")
    return text or None


def _num(val, label: str, *, lo: float | None = None, hi: float | None = None, allow_none: bool = True) -> float | None:
    if val is None:
        if allow_none:
            return None
        raise EphemeralError(400, f"缺少 {label}")
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        raise EphemeralError(400, f"{label} 须为数字")
    x = float(val)
    if not math.isfinite(x):
        raise EphemeralError(400, f"{label} 须为有限数字")
    if lo is not None and x < lo:
        raise EphemeralError(400, f"{label} 不能小于 {lo}")
    if hi is not None and x > hi:
        raise EphemeralError(400, f"{label} 不能大于 {hi}")
    return x


def _norm_gpus(raw, hid: str) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > GPUS_MAX:
        raise EphemeralError(400, f"gpus 须为不超过 {GPUS_MAX} 项的列表")
    out: list[dict] = []
    seen: set[int] = set()
    for pos, g in enumerate(raw):
        if not isinstance(g, dict):
            raise EphemeralError(400, "gpus 列表项须为对象")
        idx_raw = g.get("index", g.get("i", pos))
        if isinstance(idx_raw, bool) or not isinstance(idx_raw, int) or idx_raw < 0 or idx_raw >= 64:
            raise EphemeralError(400, "GPU index 须为非负整数")
        if idx_raw in seen:
            continue
        seen.add(idx_raw)
        uuid = _clean_text(g.get("uuid"), "GPU uuid", 96) or f"ephemeral-{hid}-gpu-{idx_raw}"
        name = _clean_text(g.get("name"), "GPU name", 96, truncate=True) or "GPU"
        util = _num(g.get("util"), "GPU util", lo=0.0, hi=100.0)
        mem_used = _num(g.get("mem_used", g.get("used")), "GPU mem_used", lo=0.0)
        mem_total = _num(g.get("mem_total", g.get("total")), "GPU mem_total", lo=0.0)
        temp = _num(g.get("temp"), "GPU temp", lo=-50.0, hi=200.0)
        power = _num(g.get("power"), "GPU power", lo=0.0)
        power_limit = _num(g.get("power_limit"), "GPU power_limit", lo=0.0)
        m10 = _num(g.get("m10"), "GPU m10", lo=0.0, hi=100.0)
        h1 = _num(g.get("h1"), "GPU h1", lo=0.0, hi=100.0)
        cov = _num(g.get("cov"), "GPU cov", lo=0.0, hi=86400.0)
        out.append({
            "index": idx_raw, "uuid": uuid, "name": name, "util": util,
            "mem_used": mem_used or 0.0, "mem_total": mem_total or 0.0,
            "temp": temp, "power": power, "power_limit": power_limit,
            "m10": round(m10, 1) if m10 is not None else None,
            "h1": round(h1, 1) if h1 is not None else None,
            "cov": int(round(cov)) if cov is not None else 0,
        })
    return out


def _norm_mem(raw) -> dict | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise EphemeralError(400, "mem 须为对象")
    used = _num(raw.get("used_gb"), "mem.used_gb", lo=0.0)
    limit = _num(raw.get("limit_gb"), "mem.limit_gb", lo=0.0)
    if used is None and limit is None:
        return None
    return {"used_gb": round(used or 0.0, 2), "limit_gb": round(limit or 0.0, 2)}


def _norm_storage(raw) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise EphemeralError(400, "storage 须为列表")
    if len(raw) > STORAGE_MAX:
        raise EphemeralError(400, f"storage 最多上报 {STORAGE_MAX} 个挂载点")
    out: list[dict] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise EphemeralError(400, "storage 列表项须为对象")
        kind = item.get("kind")
        if kind not in STORAGE_KINDS:
            raise EphemeralError(400, "storage[].kind 只接受 cloud 或 local")
        path = _clean_text(item.get("path"), "storage[].path", 256, required=True)
        if path in seen:
            continue
        seen.add(path)
        label = _clean_text(item.get("label"), "storage[].label", LABEL_MAX, truncate=True) or path
        total_gb = _num(item.get("total_gb"), "storage[].total_gb", lo=0.0, allow_none=False)
        avail_gb = _num(item.get("avail_gb"), "storage[].avail_gb", lo=0.0, allow_none=False)
        out.append({
            "kind": kind, "label": label, "path": path,
            "total_gb": round(total_gb, 2), "avail_gb": round(avail_gb, 2),
        })
    return out


def _cal_ts(val, offset: float, t: float) -> float | None:
    x = _num(val, "时间戳")
    if x is None:
        return None
    cal = x + offset
    return min(cal, t + 5.0)


def _norm_jobs(raw, prev_jobs: dict[str, dict], offset: float, t: float) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise EphemeralError(400, "jobs 须为列表")
    if len(raw) > JOBS_MAX:
        raise EphemeralError(400, f"jobs 最多上报 {JOBS_MAX} 项")
    out: list[dict] = []
    seen: set[str] = set()
    for j in raw:
        if not isinstance(j, dict):
            raise EphemeralError(400, "jobs 列表项须为对象")
        jid = _clean_text(j.get("id"), "jobs[].id", 128, required=True)
        if jid in seen:
            raise EphemeralError(400, f"jobs[] 里任务 id 重复：{jid}")
        seen.add(jid)
        st = j.get("status")
        if st not in JOB_STATUSES:
            raise EphemeralError(400, f"任务 {jid} 的 status 须为 running/done/failed（排队队列请改用 `labmon colab launch worker`）")
        gpus_raw = j.get("gpus")
        if gpus_raw is None:
            gpus: list[int] = []
        elif isinstance(gpus_raw, list) and all(not isinstance(x, bool) and isinstance(x, int) and 0 <= x < 64 for x in gpus_raw):
            gpus = list(dict.fromkeys(gpus_raw))
        else:
            raise EphemeralError(400, f"任务 {jid} 的 gpus 须为非负整数列表")
        prev = prev_jobs.get(jid) or {}
        raw_start_ts = _cal_ts(j.get("start_ts"), offset, t)
        if raw_start_ts is None and j.get("elapsed_s") is not None:
            el = _num(j.get("elapsed_s"), "elapsed_s", lo=0.0)
            raw_start_ts = t - el
        # 同一 instance_id 的同一任务：仅在延续同一次运行（原非终态、超时误结转后重连、或同终态幂等重试）
        # 时锚定已落盘的 start_ts 与峰值；若原已正常终态而本次重新进入 running/queued，或同终态携带明显晚于上次 end_ts（加 10s 网络/时钟抖动容差）的 start_ts（未及报 running 的极短重跑），视为新一轮运行。
        prev_end = prev.get("end_ts")
        base_ts = prev_end if prev_end is not None else prev.get("start_ts")
        rerun_bound = (float(base_ts) + 10.0) if base_ts is not None else None
        same_terminal_retry = bool(
            prev.get("status") == st
            and (
                st not in ("done", "failed")
                or raw_start_ts is None
                or rerun_bound is None
                or raw_start_ts <= rerun_bound
            )
        )
        same_run = bool(
            prev and (
                prev.get("status") not in ("done", "failed")
                or prev.get("timeout_settled")
                or same_terminal_retry
            )
        )
        if same_run and prev.get("start_ts") is not None:
            start_ts = float(prev["start_ts"])
        else:
            start_ts = raw_start_ts
        if same_run and st in ("done", "failed") and prev.get("status") == st and prev.get("end_ts") is not None and not prev.get("timeout_settled"):
            end_ts = float(prev["end_ts"])
        else:
            end_ts = _cal_ts(j.get("end_ts"), offset, t)
        if st == "running":
            if start_ts is None:
                start_ts = t
            end_ts = None
        elif st in ("done", "failed"):
            if end_ts is None:
                end_ts = (prev.get("end_ts") if same_run else None) or t
            if start_ts is None:
                start_ts = end_ts
            if start_ts > end_ts:
                start_ts = end_ts
        rc = j.get("rc")
        if rc is not None and (isinstance(rc, bool) or not isinstance(rc, int)):
            raise EphemeralError(400, f"任务 {jid} 的 rc 须为整数或 null")
        est_min = _num(j.get("est_min"), "est_min", lo=0.0, hi=100800.0)
        prog_raw = j.get("progress")
        progress = None
        if prog_raw is not None:
            if (isinstance(prog_raw, list) and len(prog_raw) == 2
                    and all(not isinstance(x, bool) and isinstance(x, int) for x in prog_raw)
                    and prog_raw[0] >= 0 and prog_raw[1] > 0):
                progress = [prog_raw[0], prog_raw[1]]
            else:
                raise EphemeralError(400, f"任务 {jid} 的 progress 须为 [已完成步数, 总步数]")
        try:
            j_phase = normalize_phase(j.get("phase")) if st == "running" else None   # 每路自报的阶段（#684），只对在跑的行有意义
        except EphemeralError as e:
            raise EphemeralError(400, f"任务 {jid} 的 {e.msg}") from e
        last_line = _clean_text(j.get("last_line"), "last_line", LAST_LINE_MAX, truncate=True)
        log_mtime = _cal_ts(j.get("log_mtime"), offset, t)
        if same_run and st in ("done", "failed"):
            # 只给终态归档回填末行与进度；运行中缺省按客户端本轮为准（切回 running 时客户端会显式清掉准备期进度，#576/#578 审查）
            if progress is None and prev.get("progress") is not None:
                progress = list(prev["progress"])
            if last_line is None and prev.get("last_line") is not None:
                last_line = prev["last_line"]
                if log_mtime is None and prev.get("log_mtime") is not None:
                    log_mtime = float(prev["log_mtime"])
        artifact_dir = _clean_text(j.get("artifact_dir"), "artifact_dir", ARTIFACT_DIR_MAX)
        if artifact_dir is None:
            artifact_dir = prev.get("artifact_dir")
        util_mean = _num(j.get("util_mean"), "util_mean", lo=0.0, hi=100.0)
        if same_run and util_mean is None and st in ("done", "failed") and prev.get("util_mean") is not None:
            util_mean = float(prev["util_mean"])
        vram_peak = _num(j.get("vram_peak"), "vram_peak", lo=0.0)
        prev_vp = prev.get("vram_peak") if same_run else None
        if prev_vp is not None:
            vram_peak = max(float(prev_vp), vram_peak) if vram_peak is not None else float(prev_vp)
        ram_peak = _num(j.get("ram_peak"), "ram_peak", lo=0.0)
        prev_rp = prev.get("ram_peak") if same_run else None
        if prev_rp is not None:
            ram_peak = max(float(prev_rp), ram_peak) if ram_peak is not None else float(prev_rp)
        row = {
            "id": jid, "status": st, "gpus": gpus,
            "start_ts": round(start_ts, 3) if start_ts is not None else None,
            "end_ts": round(end_ts, 3) if end_ts is not None else None,
            "rc": rc, "est_min": est_min, "progress": progress,
            "last_line": last_line,
            "log_mtime": round(log_mtime, 3) if log_mtime is not None else None,
            "artifact_dir": artifact_dir,
            "util_mean": round(util_mean, 1) if util_mean is not None else None,
            "vram_peak": round(vram_peak, 1) if vram_peak is not None else None,
            "ram_peak": round(ram_peak, 2) if ram_peak is not None else None,
        }
        no_gpu_explicit = (len(gpus) == 0) if gpus_raw is not None else bool(same_run and prev.get("no_gpu"))
        if j_phase is not None:
            row["phase"] = j_phase
        if no_gpu_explicit:
            row["no_gpu"] = True
        # 可删（2026-12-20）：保留部署前旧 batch --par 落盘的共享主机/同卡标志，防终态心跳误记独占峰值
        if same_run and prev.get("with_host"):
            row["with_host"] = True
        if same_run and prev.get("with_gpu"):
            row["with_gpu"] = True
        out.append(row)
    return out


def _gpu_idx_map(rec: dict) -> tuple[dict[str, int], dict[int, str], dict[int, float]]:
    """从记录中取出 uuid→index、index→uuid、index→util 映射。"""
    hid = rec["host_id"]
    u2i, i2u, i2util = {}, {}, {}
    for g in rec.get("gpus") or []:
        idx = g["index"]
        uuid = g.get("uuid") or f"ephemeral-{hid}-gpu-{idx}"
        u2i[uuid] = idx
        i2u[idx] = uuid
        if g.get("util") is not None:
            i2util[idx] = float(g["util"])
    return u2i, i2u, i2util


def _drop_usage_rows(hid: str, keys: set[tuple[int, str, str, str]]) -> None:
    """从 SQLite usage 表中移除指定主机的 (round(s), n, root, queue) 行，供超时误结转后重连修正或更新终态。"""
    if not keys:
        return
    DB.drop_usage_rows(hid, keys)


def _legacy_shared_flags(j: dict, peers: list[dict], t: float) -> tuple[bool, bool]:
    """可删（2026-12-20）：识别部署前 7 天内落盘的旧 batch --par 并行记录的共享主机/同卡标志，
    避免超时结转、同 host 替换、终态上报或在线展示把整机内存/整卡显存峰值误归单任务并污染 worker 资源估计。"""
    with_host = bool(j.get("with_host"))
    with_gpu = bool(j.get("with_gpu"))
    if with_host and with_gpu:
        return True, True
    s0 = j.get("start_ts")
    if s0 is None:
        return with_host, with_gpu
    e0 = j.get("end_ts") if j.get("status") != "running" else None
    a0, b0 = float(s0), float(e0 if e0 is not None else t)
    if b0 < a0:
        b0 = a0
    jg = set(j.get("gpus") or [])
    jid = j.get("id")
    for o in peers:
        if not isinstance(o, dict) or o is j or o.get("status") == "queued":
            continue
        if o.get("id") == jid and o.get("start_ts") == s0:
            continue
        os0 = o.get("start_ts")
        if os0 is None:
            continue
        oe0 = o.get("end_ts") if o.get("status") != "running" else None
        a1, b1 = float(os0), float(oe0 if oe0 is not None else t)
        if b1 < a1:
            b1 = a1
        if min(b0, b1) - max(a0, a1) > 2.0:
            with_host = True
            if jg and (jg & set(o.get("gpus") or [])):
                with_gpu = True
                break
    return with_host, with_gpu


def _record_usage(rec: dict, jobs: list[dict], t: float, *, replace: bool = False) -> None:
    """将终态任务写入工作台 SQLite usage 表，完全复用 overview._keep_usage；replace=True 时在同一事务内原子替换同 key 旧行。"""
    from . import overview as O

    hid, pid = rec["host_id"], rec["project"]
    u2i, i2u, i2util = _gpu_idx_map(rec)
    root = _root_for(hid)
    mem_gb = rec_mem_gb(rec)
    peers = [x for x in (rec.get("jobs") or []) if isinstance(x, dict)] + [x for x in jobs if isinstance(x, dict)]
    rows: list[dict] = []
    rep_keys: set[tuple[int, str, str, str]] = set()
    for j in jobs:
        if j["status"] not in ("done", "failed"):
            continue
        with_host, with_gpu = _legacy_shared_flags(j, peers, t)
        s0 = j.get("start_ts") or j.get("end_ts") or t
        e1 = j.get("end_ts") or t
        if e1 < s0:
            s0 = e1
        g_uuids = []
        for gi in j.get("gpus") or []:
            u = i2u.get(gi) or f"ephemeral-{hid}-gpu-{gi}"
            u2i.setdefault(u, gi)
            g_uuids.append(u)
        utils = [i2util[gi] for gi in j.get("gpus") or [] if gi in i2util]
        gpu_util = None if with_gpu else (
            j["util_mean"] if j.get("util_mean") is not None else (round(sum(utils) / len(utils), 1) if utils else None)
        )
        rc_str = "0" if j["status"] == "done" else str(j["rc"] if j.get("rc") is not None else 1)
        t0_i = round(s0)
        rep_keys.add((t0_i, j["id"], root, EPHEMERAL_QUEUE))
        row: dict = {
            "t0": t0_i, "t1": round(e1), "name": j["id"], "project": pid,
            "root": root, "queue": EPHEMERAL_QUEUE, "gpus": g_uuids, "rc": rc_str,
            "wait": 0.0, "gpu_util": gpu_util,
        }
        if not with_gpu and j.get("vram_peak") is not None:
            row["vram_peak"] = j["vram_peak"]
        if not with_host and j.get("ram_peak") is not None:
            row["ram_peak"] = j["ram_peak"]
        if rec_accel(rec):
            row["accel"] = rec_accel(rec)
        if rec.get("cu_rate") is not None:
            row["cu_rate"] = rec["cu_rate"]
        if mem_gb is not None:
            row["mem_gb"] = mem_gb               # 规格的内存档位（#677，spec_of）
        if j.get("timeout_settled") and rec.get("instance_id"):
            row["timeout_inst"] = rec["instance_id"]
        rows.append(row)
    if rows:
        O._keep_usage(state_dir(), hid, rows, t, u2i, replace_keys=rep_keys if replace else None)


def _load_all_unlocked() -> list[dict]:
    d = _dir()
    if not d.is_dir():
        return []
    out: list[dict] = []
    for f in sorted(d.glob("*.json")):
        rec = load_json(f, None)
        if isinstance(rec, dict) and rec.get("host_id") and rec.get("project"):
            out.append(rec)
    return out


def _load_all_cached_with_sig() -> tuple[tuple | None, tuple[dict, ...]]:
    """无锁只读缓存（绝不争抢 flock 排他锁，#518）：
    写路径均经 write_atomic 原子替换，读路径仅按目录与单文件 file_sig 缓存，返回 (dir_and_files_sig, recs_tuple)。"""
    d = _dir()
    dkey = str(d)
    dsig = file_sig(d)
    if dsig is None or not d.is_dir():
        with _READ_CACHE_LOCK:
            _EP_DIR_CACHE.pop(dkey, None)
        return None, ()
    with _READ_CACHE_LOCK:
        hit = _EP_DIR_CACHE.get(dkey)
    if hit is not None and hit[0] == dsig:
        same = True
        for fname, fsig in hit[1]:
            if file_sig(d / fname) != fsig:
                same = False
                break
        if same:
            with _READ_CACHE_LOCK:
                if dkey in _EP_DIR_CACHE:
                    _EP_DIR_CACHE.move_to_end(dkey)
            return (dsig, hit[1]), hit[2]
    try:
        files = sorted(d.glob("*.json"))
    except OSError:
        return None, ()
    fsigs: list[tuple[str, tuple[int, int, int] | None]] = []
    recs: list[dict] = []
    for f in files:
        fkey = str(f)
        fsig = file_sig(f)
        fsigs.append((f.name, fsig))
        if fsig is None:
            continue
        with _READ_CACHE_LOCK:
            fhit = _EP_FILE_CACHE.get(fkey)
            if fhit is not None and fhit[0] == fsig:
                _EP_FILE_CACHE.move_to_end(fkey)
                rec = fhit[1]
            else:
                fhit = None
                rec = None
        if fhit is None:
            raw = load_json(f, None)
            rec = raw if isinstance(raw, dict) and raw.get("host_id") and raw.get("project") else None
            if file_sig(f) == fsig:
                with _READ_CACHE_LOCK:
                    _EP_FILE_CACHE[fkey] = (fsig, rec)
                    _EP_FILE_CACHE.move_to_end(fkey)
                    while len(_EP_FILE_CACHE) > 256:
                        _EP_FILE_CACHE.popitem(last=False)
        if rec is not None:
            recs.append(rec)
    fsigs_t = tuple(fsigs)
    recs_t = tuple(recs)
    if file_sig(d) == dsig:
        with _READ_CACHE_LOCK:
            _EP_DIR_CACHE[dkey] = (dsig, fsigs_t, recs_t)
            _EP_DIR_CACHE.move_to_end(dkey)
            while len(_EP_DIR_CACHE) > 16:
                _EP_DIR_CACHE.popitem(last=False)
    return (dsig, fsigs_t), recs_t


def _load_all_cached() -> tuple[dict, ...]:
    """只读读取全部临时主机记录（走目录与文件 file_sig 缓存，零 flock）。"""
    return _load_all_cached_with_sig()[1]


def _unlink_ephemeral_state(hid: str) -> None:
    """删除临时主机状态文件与曲线文件（含关联临时 Agent 令牌与通道），明确保留 SQLite usage 表中的用量历史。"""
    from . import agent as AG
    for p in (_file(hid), state_dir() / "series" / f"{hid}.jsonl"):
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass
    try:
        AG.revoke_token(hid)
        AG.clear_host(hid)
    except Exception:  # noqa: BLE001
        pass


def _is_agent_rec(rec: dict | None) -> bool:
    """判断临时主机记录是否以统一 worker 临时 Agent 模式运行（#690 C4 / #739）。"""
    if not isinstance(rec, dict):
        return False
    return str(rec.get("mode") or "").lower() == "agent" or str(rec.get("transport") or "").lower() == "agent"


def _agent_host_cfg(rec: dict) -> dict:
    """将临时 Agent 记录转为标准主机配置字典（绝不写入 hosts.toml，供 agent / workerctl / queuectl / overview / collect 共用）。"""
    hid = str(rec["host_id"])
    dr = str(rec.get("data_root") or f"/tmp/labmon/{hid}")
    wh = str(rec.get("worker_home") or f"{dr.rstrip('/')}/labmon")
    ld = str(rec.get("local_dir") or f"{dr.rstrip('/')}/local")
    started_at = rec.get("started_at") or rec.get("first_seen")
    return {
        "id": hid,
        "label": rec.get("label") or hid,
        "ephemeral": True,
        "transport": "agent",
        "mode": "agent",
        "project": str(rec["project"]),
        "instance_id": str(rec.get("instance_id") or ""),
        "worker_home": wh,
        "data_root": dr,
        "local_dir": ld,
        "started_at": started_at,
        "ttl_end": ttl_end(started_at),
        "accel": rec.get("accel"),
        "spec": rec_spec(rec),
        "cu_rate": rec.get("cu_rate"),
        "storage": list(rec.get("storage") or []),
        "artifact_dir": rec.get("artifact_dir"),
        "pushed_by": rec.get("pushed_by"),
        "python": rec.get("python") or "python3",
        "ssh": None,
        "returned": None,
        "allow_outside_root": True,
        "mounts": [],
        "checks": [],
        "shared": [],
    }


def active_agent_hosts(t: float | None = None) -> list[dict]:
    """返回当前在线且未超时的全部临时 Agent 主机配置字典（走无锁只读 file_sig 缓存）。"""
    t = time.time() if t is None else float(t)
    started = float(DP.RUNNING.get("started") or 0)
    out: list[dict] = []
    for rec in _load_all_cached():
        if rec.get("state") != "online" or not _is_agent_rec(rec):
            continue
        if t > _online_deadline(rec, started):
            continue
        out.append(_agent_host_cfg(rec))
    return out


def active_agent_host(hid: str, t: float | None = None) -> dict | None:
    """按 host_id 查找在线且未超时的临时 Agent 主机配置字典；不存在、非 Agent 模式、已超时或已释放返回 None。"""
    if not isinstance(hid, str) or not HOST_ID_RE.fullmatch(hid):
        return None
    rec = load_json(_file(hid), None)
    if not isinstance(rec, dict) or rec.get("state") != "online" or not _is_agent_rec(rec):
        return None
    t = time.time() if t is None else float(t)
    started = float(DP.RUNNING.get("started") or 0)
    if t > _online_deadline(rec, started):
        return None
    return _agent_host_cfg(rec)


def auth_agent_host(hid: str, *, instance_id: str | None = None) -> dict | None:
    """按 host_id 查找可鉴权并允许重新同步的临时 Agent 主机配置字典（#739）：
    与心跳在线判定解耦——只要未释放、未主动关闭、且（若指定）instance_id 匹配，
    即使因网络或看板中断超过心跳 TTL（180s）也允许凭有效未过期令牌重新同步恢复在线。"""
    if not isinstance(hid, str) or not HOST_ID_RE.fullmatch(hid):
        return None
    rec = load_json(_file(hid), None)
    if not isinstance(rec, dict) or not _is_agent_rec(rec):
        return None
    if rec.get("released") or rec.get("closing"):
        return None
    if instance_id and rec.get("instance_id") != instance_id:
        return None
    return _agent_host_cfg(rec)


def _clean_abs_dir(raw, label: str, default: str) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return default
    val = _clean_text(raw, label, 256, required=True)
    assert val is not None
    if ".." in val.replace("\\", "/").split("/"):
        raise EphemeralError(400, f"{label} 不能包含 .. 路径穿越")
    if not val.startswith("/"):
        raise EphemeralError(400, f"{label} 必须是绝对路径：{val}")
    return val.rstrip("/") or "/"


def register_agent(
    body: dict,
    *,
    who: str | None = None,
    who_role: str = "admin",
    t: float | None = None,
) -> tuple[dict, bool]:
    """处理 POST /api/ephemeral/register：注册临时 Colab Agent 主机并颁发绑定 (host_id, instance_id, project) 的临时 Agent 令牌（#690 C4 / #739）。

    - 严格过主备租约、项目存在/归档、host_id 命名与防重名/跨项目抢占、单项目活跃配额（MAX_ACTIVE_PER_PROJECT）；
    - 状态仅落盘在 ephemeral/<host_id>.json（mode='agent'），绝不写入 hosts.toml；
    - 预置初始 sched.json（allowed_projects=[pid]、standalone=True、lease_deadline=ttl_end），
      确保远端统一 worker 首轮即受项目隔离与 24h TTL 截止准入约束。"""
    from . import agent as AG
    LS.need("注册临时 Agent 主机")
    t = time.time() if t is None else float(t)
    if not isinstance(body, dict):
        raise EphemeralError(400, "请求体须为 JSON 对象")

    pid = _clean_text(body.get("project"), "project", 64, required=True)
    assert pid is not None
    try:
        PJ.require(pid)
    except PJ.Refused as e:
        raise EphemeralError(e.code, e.msg) from e
    if pid in PJ.archived():
        raise EphemeralError(409, f"项目 {pid} 已归档，不能注册临时 Agent 主机")

    hid = _clean_text(body.get("host_id"), "host_id", 64, required=True)
    assert hid is not None
    if not HOST_ID_RE.fullmatch(hid) or hid.lower() in RESERVED_HOSTS:
        raise EphemeralError(400, f"host_id {hid!r} 不合法：仅允许字母、数字及 _ . -，字母或数字开头，最长 64 字符且不能用保留名")
    if any(str(h.get("id")).lower() == hid.lower() for h in all_hosts()):
        if who_role != "admin":
            raise EphemeralError(409, f"临时主机标识 {hid} 不可用，请换一个标识")
        raise EphemeralError(409, f"host_id {hid} 与主机清单 hosts.toml 中的已有主机重名，请换一个临时主机标识")

    iid = _clean_text(body.get("instance_id"), "instance_id", 64, required=True)
    assert iid is not None
    if not INSTANCE_ID_RE.fullmatch(iid):
        raise EphemeralError(400, f"instance_id {iid!r} 不合法")

    label = _clean_text(body.get("label"), "label", LABEL_MAX, truncate=True) or hid
    ttl_raw = _num(body.get("ttl_s"), "ttl_s")
    ttl_s = int(max(TTL_MIN, min(TTL_MAX, round(ttl_raw)))) if ttl_raw is not None else TTL_DEFAULT
    client_t = _num(body.get("client_t"), "client_t", lo=0.0)
    offset = (t - client_t) if client_t is not None else 0.0
    raw_started_at = _cal_ts(body.get("started_at"), offset, t)
    eff_started_at = float(raw_started_at) if raw_started_at is not None else round(t, 3)

    data_root = _clean_abs_dir(body.get("data_root"), "data_root", f"/tmp/labmon/{hid}")
    worker_home = _clean_abs_dir(body.get("worker_home"), "worker_home", f"{data_root}/labmon")
    local_dir = _clean_abs_dir(body.get("local_dir"), "local_dir", f"{data_root}/local")
    py_bin = _clean_text(body.get("python"), "python", 256) or "python3"
    gpus = _norm_gpus(body.get("gpus"), hid)
    mem = _norm_mem(body.get("mem"))
    storage = _norm_storage(body.get("storage"))
    raw_accel = _clean_text(body.get("accel"), "accel", ACCEL_MAX, truncate=True)
    raw_cu_rate = _num(body.get("cu_rate"), "cu_rate", lo=0.0, hi=10_000.0)
    artifact_dir = _clean_text(body.get("artifact_dir"), "artifact_dir", ARTIFACT_DIR_MAX)
    raw_phase = normalize_phase(body.get("phase"))

    with _locked():
        recs = _expire_unlocked(t)
        old = next((r for r in recs if r["host_id"].lower() == hid.lower()), None)
        if old and old["host_id"] != hid:
            if old.get("project") != pid:
                if who_role != "admin":
                    from . import users as U
                    if U.owner_of(old["project"]) != who:
                        raise EphemeralError(409, f"临时主机标识 {hid} 不可用，请换一个标识")
                elif old.get("state") == "online":
                    raise EphemeralError(409, f"临时主机 {hid} 与项目 {old['project']} 在线主机 {old['host_id']} 标识冲突（大小写不同），不能重名注册")
            raise EphemeralError(409, f"临时主机标识 {hid} 与已有主机 {old['host_id']} 仅大小写不同，请保持一致或换一个标识")

        raw_old = old
        if old and old.get("project") != pid:
            if who_role != "admin":
                from . import users as U
                if U.owner_of(old["project"]) != who:
                    raise EphemeralError(409, f"临时主机标识 {hid} 不可用，请换一个标识")
            if old.get("state") == "online":
                raise EphemeralError(409, f"临时主机 {hid} 正归属项目 {old['project']} 在线使用，不能重名注册")
            old = None

        active_same = [r for r in recs if r.get("project") == pid and r.get("state") == "online" and r["host_id"].lower() != hid.lower()]
        if len(active_same) >= MAX_ACTIVE_PER_PROJECT:
            raise EphemeralError(429, f"项目 {pid} 活跃临时主机已达上限 {MAX_ACTIVE_PER_PROJECT} 台，请等待旧实例退出或离线后再接入")

        same_inst = bool(old and old.get("instance_id") == iid)
        if old and not same_inst:
            old_running = [j for j in old.get("jobs") or [] if j.get("status") == "running"]
            if old_running:
                finalized = [dict(j, status="failed", end_ts=round(t, 3), rc=-1,
                                  fail_reason="同名临时主机已被新实例接替") for j in old_running]
                _record_usage(old, finalized, t, replace=True)
        # 只要不是同项目同实例重连（含跨项目接替已离线同名 host_id），一律无条件清理旧通道与旧状态文件，
        # 防止旧项目的状态、日志、pending 指令、probe_specs 或在途 poll 跨实例/跨项目残留（#739）
        if not same_inst:
            if raw_old is not None or AG.token_info(hid) is not None:
                AG.revoke_token(hid)
            AG.clear_host(hid)

        first_seen = old.get("first_seen", round(t, 3)) if same_inst else round(t, 3)
        if same_inst and old.get("started_at") is not None:
            eff_started_at = float(old["started_at"])
        eff_accel = raw_accel if raw_accel is not None else (old.get("accel") if same_inst else None)
        eff_cu_rate = round(raw_cu_rate, 2) if raw_cu_rate is not None else (old.get("cu_rate") if same_inst else None)

        rec = {
            "host_id": hid,
            "project": pid,
            "instance_id": iid,
            "label": label,
            "mode": "agent",
            "transport": "agent",
            "worker_home": worker_home,
            "data_root": data_root,
            "local_dir": local_dir,
            "python": py_bin,
            "ttl_s": ttl_s,
            "state": "online",
            "synced_once": bool(old.get("synced_once")) if same_inst else False,
            "phase": effective_phase(raw_phase, online=True),
            "closing": False,
            "released": False,
            "release_reason": None,
            "grace_until": None,
            "handover_until": None,
            "want_stop": False,
            "stop_by": None,
            "stop_at": None,
            "down_at": None,
            "down_reason": None,
            "lost_jobs": [],
            "first_seen": first_seen,
            "started_at": round(eff_started_at, 3),
            "accel": eff_accel,
            "cu_rate": eff_cu_rate,
            "last_seen": round(t, 3),
            "last_push_t": round(t, 3),
            "client_offset": round(offset, 3),
            "gpus": gpus,
            "cpu_pct": None,
            "cpu_count": None,
            "mem": mem,
            "storage": storage,
            "artifact_dir": artifact_dir,
            "jobs": list(old.get("jobs") or []) if same_inst else [],
            "pushed_by": who,
        }
        save_json(_file(hid), rec)
        # 令牌颁发、通道停止标志重置与初始 sched.json 置于同一 ephemeral 锁临界区内，
        # 防止并发注册同一 host_id 时旧请求在锁外覆盖新实例的令牌与通道配置（#739）
        raw_tok, tok_sum = AG.issue_ephemeral_token(
            hid, project=pid, instance_id=iid, by=who or "ephemeral", t=t,
        )
        ch = AG._chan(hid)
        with ch.cond:
            ch.instance_id = iid
            ch.closed = False
            ch.stop_requested = False
        end_ts = ttl_end(eff_started_at)
        from . import overview as OV
        # 复用唯一 _build_sched_ctx + _to_worker 生成完整初始调度/历史载荷（含项目 pause/focus/weight/allowed_projects/lease_deadline/hist_shared），
        # 确保新临时实例在 worker 启动首轮 tick 前即遵守全局暂停与跨机历史修正（#739）
        sw, pm_init, fcfg_init, _ = OV._build_sched_ctx([], t)
        _, for_host = OV._to_worker([], t, sw, {}, pool_map=pm_init, fcfg=fcfg_init)
        init_put = for_host(_agent_host_cfg(rec))
        AG.set_put(hid, init_put)

    log_events([{
        "kind": "host_up",
        "host": hid,
        "project": pid,
        "ephemeral": True,
        "instance_id": iid,
        "same_inst": same_inst,
        "msg": f"临时 Agent 主机 {label}（{iid}）已注册接入统一 worker",
    }], t)
    resp = {
        "ok": True,
        "server_t": round(t, 3),
        "host_id": hid,
        "instance_id": iid,
        "project": pid,
        "label": label,
        "worker_home": worker_home,
        "data_root": data_root,
        "local_dir": local_dir,
        "ttl_end": end_ts,
        "sync_interval": AG.SYNC_INTERVAL_S,
        "agent_token": raw_tok,
        "token_prefix": tok_sum.get("prefix"),
        "cancel_unsynced": True,
        "init_put": init_put,
    }
    if "hist_shared.json" in init_put:
        resp["hist_shared"] = init_put["hist_shared.json"]
    return resp, True


def sync_agent_state(
    hid: str,
    *,
    status: dict | None = None,
    meta: dict | None = None,
    usage: list[dict] | None = None,
    client_clock: int | None = None,
    instance_id: str | None = None,
    t: float | None = None,
) -> dict | None:
    """将 /api/agent/sync 收到的统一 worker 状态与临时实例生命周期元数据同步至 ephemeral/<hid>.json（#690 C4 / #739）。
    传入 instance_id 时在锁内原子核对：若同名主机已被新实例接替，不覆写任何状态并返回 stale_instance=True。"""
    t = time.time() if t is None else float(t)
    meta = meta if isinstance(meta, dict) else {}
    with _locked():
        rec = load_json(_file(hid), None)
        if not isinstance(rec, dict) or not _is_agent_rec(rec):
            return None
        if instance_id and str(rec.get("instance_id") or "") != str(instance_id):
            return {"stale_instance": True, "project": str(rec.get("project") or ""), "want_stop": False, "closing": False, "wake": False}
        pid = str(rec["project"])
        offset = (t - float(client_clock)) if isinstance(client_clock, (int, float)) else float(rec.get("client_offset") or 0.0)
        closing = bool(meta.get("closing"))
        if closing and meta.get("cancel_if_unsynced") and rec.get("synced_once"):
            raise EphemeralError(409, f"临时主机 {hid} 已收到远端同步并可能已启动 worker，保留本次注册与令牌")
        released_raw = meta.get("released")
        release_reason_raw = _clean_text(meta.get("release_reason"), "release_reason", RELEASE_REASON_MAX, truncate=True) if meta.get("release_reason") else None

        # 从真实 worker status.json 同步 GPU / 内存 / CPU 与在跑任务摘要，供 running_for_project / duplicate_jobs / colab_budget / 超时结转共用
        gpus = list(rec.get("gpus") or [])
        mem = rec.get("mem")
        cpu_count = rec.get("cpu_count")
        cpu_pct = rec.get("cpu_pct")
        jobs = list(rec.get("jobs") or [])
        if isinstance(status, dict):
            info = status.get("info") if isinstance(status.get("info"), dict) else {}
            raw_gs = info.get("gpus") if isinstance(info.get("gpus"), list) else None
            if raw_gs is not None:
                gpus = [{
                    "index": int(g.get("i", idx)),
                    "uuid": str(g.get("uuid") or f"ephemeral-{hid}-gpu-{idx}"),
                    "name": str(g.get("name") or "GPU"),
                    "util": g.get("util"),
                    "mem_used": float(g.get("used") or 0.0),
                    "mem_total": float(g.get("total") or 0.0),
                    "temp": g.get("temp"),
                    "power": g.get("power"),
                    "power_limit": g.get("power_limit"),
                    "m10": None,
                    "h1": None,
                    "cov": 0,
                } for idx, g in enumerate(raw_gs) if isinstance(g, dict)]
            raw_mem = info.get("mem")
            if isinstance(raw_mem, dict) and raw_mem.get("limit"):
                mem = {
                    "used_gb": round(float(raw_mem.get("used") or 0.0), 2),
                    "limit_gb": round(float(raw_mem.get("limit") or 0.0), 2),
                }
            if isinstance(info.get("nproc"), (int, float)) and info["nproc"] > 0:
                cpu_count = info["nproc"]
            if isinstance(info.get("cpu_used"), (int, float)) and cpu_count:
                cpu_pct = round(min(100.0, max(0.0, float(info["cpu_used"]) / float(cpu_count) * 100.0)), 1)
            uuid_to_idx = {g["uuid"]: g["index"] for g in gpus}
            art_def = meta.get("artifact_dir") or rec.get("artifact_dir")
            run_map: dict[str, dict] = {}
            for rj in status.get("running") or []:
                if not isinstance(rj, dict) or not rj.get("name"):
                    continue
                if rj.get("project") and rj.get("project") != pid:
                    continue
                rname = str(rj["name"])
                r_gpus = [uuid_to_idx[u] for u in (rj.get("gpus") or []) if u in uuid_to_idx]
                run_map[rname] = {
                    "id": rname,
                    "status": "running",
                    "gpus": r_gpus,
                    "start_ts": round(float(rj.get("t0") or t) + offset, 3) if rj.get("t0") else round(t, 3),
                    "end_ts": None,
                    "rc": None,
                    "est_min": rj.get("est_min"),
                    "progress": None,
                    "last_line": (rj.get("tail") or [None])[-1] if isinstance(rj.get("tail"), list) and rj.get("tail") else None,
                    "log_mtime": None,
                    "artifact_dir": art_def,
                    "util_mean": None,
                    "vram_peak": None,
                    "ram_peak": None,
                }
            # 保留既有非 running 记录，已不在 running 列表里的旧 running 标记移除（终态已由 worker usage.jsonl 上报）
            kept_old = [j for j in jobs if j.get("status") != "running" and j.get("id") not in run_map]
            jobs = (kept_old + list(run_map.values()))[-JOBS_MAX:]

        # 将本轮 worker 上报的终态 usage 摘要合入 rec["jobs"]，确保关闭后 ephemeral_ended[].done 仍完整保留最近跑完记录（#739）
        if usage:
            uuid_to_idx = {g["uuid"]: g["index"] for g in gpus}
            art_def = meta.get("artifact_dir") or rec.get("artifact_dir")
            done_map: dict[tuple[str, int], dict] = {}
            other_jobs: list[dict] = []
            for j in jobs:
                if j.get("status") in ("done", "failed") and j.get("id"):
                    done_map[(str(j["id"]), round(float(j.get("start_ts") or j.get("end_ts") or 0)))] = j
                else:
                    other_jobs.append(j)
            for row in usage:
                if not isinstance(row, dict) or row.get("proxy") or row.get("requeued") or row.get("void"):
                    continue
                if row.get("project") and str(row.get("project")) != pid:
                    continue
                rname = str(row.get("name") or "").strip()
                t0_raw, t1_raw = row.get("t0"), row.get("t1")
                if not rname or t0_raw is None or t1_raw is None:
                    continue
                try:
                    s0 = round(float(t0_raw) + offset, 3)
                    e1 = round(float(t1_raw) + offset, 3)
                except (TypeError, ValueError):
                    continue
                rc_raw = row.get("rc")
                is_ok = (str(rc_raw) == "0") or (rc_raw is None and row.get("kind") == "slot")
                try:
                    rc_int = int(rc_raw) if rc_raw is not None else (0 if is_ok else 1)
                except (TypeError, ValueError):
                    rc_int = 0 if is_ok else 1
                r_gpus = [uuid_to_idx[u] for u in (row.get("gpus") or []) if u in uuid_to_idx]
                done_map[(rname, round(s0))] = {
                    "id": rname,
                    "status": "done" if is_ok else "failed",
                    "gpus": r_gpus,
                    "start_ts": s0,
                    "end_ts": e1,
                    "rc": rc_int,
                    "root": row.get("root"),
                    "queue": row.get("queue"),
                    "artifact_dir": row.get("artifact_dir") or art_def,
                    "util_mean": row.get("gpu_util"),
                    "vram_peak": row.get("vram_peak"),
                    "ram_peak": row.get("ram_peak"),
                }
            done_sorted = sorted(done_map.values(), key=lambda x: (float(x.get("end_ts") or 0), str(x.get("id") or "")))
            jobs = (done_sorted + other_jobs)[-JOBS_MAX:]

        storage = rec.get("storage") or []
        if "storage" in meta and isinstance(meta["storage"], list):
            try:
                storage = _norm_storage(meta["storage"])
            except EphemeralError:
                pass
        accel = rec.get("accel")
        if isinstance(meta.get("accel"), str) and meta["accel"].strip():
            accel = meta["accel"].strip()[:ACCEL_MAX]
        elif not accel and gpus:
            accel = gpus[0].get("name")
        cu_rate = rec.get("cu_rate")
        if meta.get("cu_rate") is not None:
            try:
                v = _num(meta.get("cu_rate"), "cu_rate", lo=0.0, hi=10_000.0)
                if v is not None:
                    cu_rate = round(v, 2)
            except EphemeralError:
                pass
        artifact_dir = rec.get("artifact_dir")
        if isinstance(meta.get("artifact_dir"), str) and meta["artifact_dir"].strip():
            artifact_dir = meta["artifact_dir"].strip()[:ARTIFACT_DIR_MAX]
        # 预颁发 --agent-token 场景下，客户端启动时可能指定自定义 --worker-dir/--worker-home：
        # 同步回服务端实例记录，确保后续 worker_run_out / override_one / queue_kill / stop 始终指向实际目录（#739）
        data_root = str(rec.get("data_root") or f"/tmp/labmon/{hid}")
        worker_home = str(rec.get("worker_home") or f"{data_root}/labmon")
        local_dir = str(rec.get("local_dir") or f"{data_root}/local")
        py_bin = str(rec.get("python") or "python3")
        for key, cur_val in (("data_root", data_root), ("worker_home", worker_home), ("local_dir", local_dir)):
            raw_dir = meta.get(key)
            if isinstance(raw_dir, str) and raw_dir.strip():
                try:
                    clean_dir = _clean_abs_dir(raw_dir, key, cur_val)
                except EphemeralError:
                    clean_dir = cur_val
                if key == "data_root":
                    data_root = clean_dir
                elif key == "worker_home":
                    worker_home = clean_dir
                else:
                    local_dir = clean_dir
        if isinstance(meta.get("python"), str) and meta["python"].strip():
            try:
                clean_py = _clean_text(meta["python"], "python", 256)
                if clean_py:
                    py_bin = clean_py
            except EphemeralError:
                pass

        raw_grace = meta.get("grace_until")
        grace_until: float | None = None
        if not closing and isinstance(raw_grace, (int, float)) and not isinstance(raw_grace, bool) and float(raw_grace) > 0:
            grace_until = round(min(float(raw_grace) + offset, t + MAX_RUN_S), 3)
        raw_ho = meta.get("handover_until")
        handover_until: float | None = None
        if not closing and grace_until is None and isinstance(raw_ho, (int, float)) and not isinstance(raw_ho, bool):
            cal_hu = float(raw_ho) + offset
            if cal_hu > t:
                handover_until = round(min(cal_hu, t + HANDOVER_MAX_S), 3)
        raw_phase = None
        if isinstance(meta.get("phase"), str) and meta["phase"].strip().lower() in PHASE_SET:
            raw_phase = meta["phase"].strip().lower()
        eff_phase = effective_phase(raw_phase, online=(not closing), grace_until=grace_until)

        old_started_at = rec.get("started_at")
        started_at = old_started_at
        if meta.get("started_at") is not None:
            try:
                cal_st = _cal_ts(meta.get("started_at"), offset, t)
            except EphemeralError:
                cal_st = None
            if cal_st is not None and (started_at is None or cal_st < float(started_at)):
                started_at = round(cal_st, 3)

        old_state = rec.get("state")
        old_down_at = rec.get("down_at")
        old_phase = rec.get("phase")
        old_grace = rec.get("grace_until") is not None
        old_ho = rec.get("handover_until") is not None
        was_down = old_state != "online" or old_down_at is not None
        recovered_from_down = (not closing) and was_down
        wake = (
            closing
            or recovered_from_down
            or (eff_phase != old_phase)
            or ((grace_until is not None) != old_grace)
            or ((handover_until is not None) != old_ho)
            or (started_at != old_started_at)
        )

        # 超时转 down 后同实例恢复同步（或直接发 closing=True 正常收尾）：撤销 _expire_unlocked 写入的 timeout_inst 合成失败用量行，
        # 防止真实 worker 上报的真实 root/queue 终态行与旧合成行并存造成双份统计（#739）
        if was_down and (not closing or released_raw is not False):
            iid = str(rec.get("instance_id") or "")
            root = _root_for(hid)
            settled_to_drop: set[tuple[int, str, str, str]] = set()
            for j in rec.get("jobs") or []:
                if isinstance(j, dict) and j.get("timeout_settled") and j.get("id") and j.get("start_ts") is not None:
                    settled_to_drop.add((round(float(j["start_ts"])), str(j["id"]), root, EPHEMERAL_QUEUE))
            if iid:
                for _, r in DB.query_usage(host=hid, project=pid, queue=EPHEMERAL_QUEUE, timeout_inst=iid):
                    if r.get("s") is not None and r.get("n"):
                        settled_to_drop.add((round(float(r["s"])), str(r["n"]), str(r.get("root") or root), EPHEMERAL_QUEUE))
            if settled_to_drop:
                DB.drop_usage_rows(hid, settled_to_drop)
            jobs = [j for j in jobs if not (isinstance(j, dict) and j.get("timeout_settled"))]

        state = "online"
        down_at = None
        down_reason = None
        lost_jobs: list[dict] = []
        released = False
        release_reason = None
        if closing:
            state = "down"
            down_at = round(t, 3)
            still_running = [j for j in jobs if j.get("status") == "running"]
            if still_running and released_raw is False:
                down_reason = "临时主机退出时仍有任务未完成"
                lost_jobs = [{"id": j["id"], "artifact_dir": j.get("artifact_dir")} for j in still_running]
                jobs = [
                    dict(j, status="failed", end_ts=down_at, rc=-1, fail_reason=down_reason)
                    if j.get("status") == "running" else j
                    for j in jobs
                ]
            else:
                released = released_raw is not False
                release_reason = release_reason_raw or ("已正常释放" if released else None)
                if not released:
                    down_reason = release_reason_raw or "守护进程已退出（未释放计费实例）"
                jobs = [j for j in jobs if j.get("status") != "running"]

        want_stop = bool(rec.get("want_stop")) and not closing
        rec = dict(rec)
        rec.update({
            "state": state,
            "synced_once": bool(rec.get("synced_once")) or (not closing),
            "phase": eff_phase,
            "closing": closing,
            "released": released,
            "release_reason": release_reason,
            "grace_until": grace_until,
            "handover_until": handover_until,
            "want_stop": want_stop,
            "stop_by": rec.get("stop_by") if want_stop else None,
            "stop_at": rec.get("stop_at") if want_stop else None,
            "down_at": down_at,
            "down_reason": down_reason,
            "lost_jobs": lost_jobs,
            "accel": accel,
            "cu_rate": cu_rate,
            "started_at": started_at,
            "last_seen": round(t, 3),
            "last_push_t": round(t, 3),
            "client_offset": round(offset, 3),
            "gpus": gpus,
            "cpu_pct": cpu_pct,
            "cpu_count": cpu_count,
            "mem": mem,
            "storage": storage,
            "artifact_dir": artifact_dir,
            "data_root": data_root,
            "worker_home": worker_home,
            "local_dir": local_dir,
            "python": py_bin,
            "jobs": jobs,
        })
        save_json(_file(hid), rec)
        if closing and down_at is not None:
            _record_colab_ended_unlocked(rec, float(down_at))
            if old_state == "online" and released and not lost_jobs:
                label = str(rec.get("label") or hid)
                iid = str(rec.get("instance_id") or "")
                close_tail = f"：{release_reason}" if release_reason and release_reason != "已正常释放" else ""
                log_events([{
                    "kind": "ephemeral_closed",
                    "host": hid,
                    "project": pid,
                    "ephemeral": True,
                    "instance_id": iid,
                    "msg": f"临时 Agent 主机 {label}（{iid}）已释放关机{close_tail}",
                }], float(down_at))
        if recovered_from_down:
            label = str(rec.get("label") or hid)
            iid = str(rec.get("instance_id") or "")
            log_events([{
                "kind": "host_up",
                "host": hid,
                "project": pid,
                "ephemeral": True,
                "instance_id": iid,
                "same_inst": True,
                "msg": f"临时 Agent 主机 {label}（{iid}）已恢复同步上线",
            }], t)
        return {
            "project": pid,
            "want_stop": want_stop,
            "closing": closing,
            "wake": wake,
        }


def finalize_closed_agent(
    hid: str,
    *,
    instance_id: str | None = None,
    token_hash: str | None = None,
) -> None:
    """在 ephemeral 锁内原子吊销已关闭临时 Agent 实例的令牌并清理通道（#739）：
    仅当磁盘当前记录仍属于本次关闭的 instance_id 且 closing=True 时执行清理，
    彻底杜绝旧实例关闭收尾误清并发新注册同名主机通道与令牌的竞态。"""
    from . import agent as AG

    with _locked():
        rec = load_json(_file(hid), None)
        if not isinstance(rec, dict) or not _is_agent_rec(rec):
            return
        if instance_id and str(rec.get("instance_id") or "") != str(instance_id):
            return
        if not rec.get("closing"):
            return
        AG.revoke_token(hid, token_hash=token_hash, instance_id=instance_id)
        AG.clear_host(hid)


def _online_deadline(rec: dict, started: float) -> float:
    """计算在线临时主机的有效心跳超时截止时刻（唯一实现，#578、#739）：
    普通运行中严格按 max(last_seen, started) + ttl_s；无 running 且临时 Agent 处于 --keep-vm 交棒待命期时延至 handover_until（上限 HANDOVER_MAX_S）。"""
    last_seen = float(rec.get("last_seen") or 0)
    ttl_s = float(rec.get("ttl_s") or TTL_DEFAULT)
    ref = max(last_seen, started) if started else last_seen
    base = ref + ttl_s
    hu = rec.get("handover_until")
    if hu is None or isinstance(hu, bool) or rec.get("grace_until") is not None:
        return base
    if any(j.get("status") == "running" for j in rec.get("jobs") or []):
        return base
    try:
        hu_f = float(hu)
    except (TypeError, ValueError):
        return base
    if not math.isfinite(hu_f):
        return base
    return max(base, min(hu_f, ref + HANDOVER_MAX_S))


def _strip_legacy_queued(jobs: list[dict] | None) -> list[dict]:
    """可删（2026-12-20）：过滤 C5 部署前 7 天内落盘的旧 batch queued 记录（满 PURGE_S 自动清理后可删）。"""
    return [j for j in (jobs or []) if isinstance(j, dict) and j.get("status") != "queued"]


def _expire_unlocked(t: float) -> list[dict]:
    """在持有锁的情况下推进状态机：TTL/交棒超时结转、满 7 天自动清理（保留 SQLite usage 表中的用量历史）。"""
    started = float(DP.RUNNING.get("started") or 0)
    kept: list[dict] = []
    for rec in _load_all_unlocked():
        hid = rec["host_id"]
        if rec.get("state") == "online":
            if t > _online_deadline(rec, started):
                was_handover = rec.get("handover_until") is not None
                rec = dict(rec)
                rec["state"] = "down"
                rec["released"] = False
                rec["release_reason"] = None
                rec["grace_until"] = None
                rec["phase"] = None
                rec["handover_until"] = None
                rec["down_at"] = round(t, 3)
                running = [j for j in rec.get("jobs") or [] if j.get("status") == "running"]
                if running:
                    rec["down_reason"] = "心跳超时（临时主机可能已失联或被回收）"
                    lost = []
                    new_jobs = []
                    for j in _strip_legacy_queued(rec.get("jobs")):
                        if j.get("status") == "running":
                            fj = dict(j, status="failed", end_ts=round(t, 3), rc=-1,
                                      timeout_settled=True,
                                      fail_reason="临时主机心跳超时（可能已失联或被回收）")
                            new_jobs.append(fj)
                            lost.append({"id": fj["id"], "artifact_dir": fj.get("artifact_dir")})
                        else:
                            new_jobs.append(j)
                    rec["jobs"] = new_jobs
                    rec["lost_jobs"] = lost
                    _record_usage(rec, [j for j in new_jobs if j["id"] in {x["id"] for x in lost}], t)
                    names = "、".join(x["id"] for x in lost)
                    log_events([{
                        "kind": "host_down", "host": hid, "project": rec["project"],
                        "ephemeral": True, "instance_id": rec.get("instance_id"),
                        "msg": f"临时主机 {rec.get('label') or hid} 心跳超时离线，中断任务：{names}",
                    }], t)
                elif was_handover:
                    rec["jobs"] = _strip_legacy_queued(rec.get("jobs"))
                    rec["released"] = True
                    rec["release_reason"] = "交棒等待超时：未收到后续任务，实例可能仍在计费，请确认已 colab stop"
                    rec["down_reason"] = None
                    rec["lost_jobs"] = []
                else:
                    rec["jobs"] = _strip_legacy_queued(rec.get("jobs"))
                    rec["down_reason"] = None
                    rec["lost_jobs"] = []
                save_json(_file(hid), rec)
                _record_colab_ended_unlocked(rec, rec["down_at"])
        if rec.get("state") == "down":
            down_t = float(rec.get("down_at") or rec.get("last_seen") or 0)
            if t - down_t >= PURGE_S:
                if down_t > 0:
                    _record_colab_ended_unlocked(rec, down_t)
                _unlink_ephemeral_state(hid)
                continue
        if rec.get("jobs"):
            rec["jobs"] = _strip_legacy_queued(rec.get("jobs"))
        kept.append(rec)
    return kept


def tick(t: float | None = None) -> list[dict]:
    """推进所有临时主机状态机（TTL 超时结转 + 7 天清理），返回仍保留的临时主机记录。"""
    t = time.time() if t is None else float(t)
    with _locked():
        return _expire_unlocked(t)


def _dup_running_unlocked(recs: list[dict], pid: str, cur_iid: str, cur_jobs: list[dict]) -> list[str]:
    """检测同一项目其他在线实例是否正在跑相同 job_id。"""
    running_ids = {j["id"] for j in cur_jobs if j.get("status") == "running"}
    if not running_ids:
        return []
    others: set[str] = set()
    for r in recs:
        if r.get("project") != pid or r.get("state") != "online" or r.get("instance_id") == cur_iid:
            continue
        for j in r.get("jobs") or []:
            if j.get("status") == "running":
                others.add(j["id"])
    return sorted(running_ids & others)


def duplicate_jobs(pid: str, t: float | None = None) -> dict[str, list[dict]]:
    """返回项目 pid 下被 >= 2 个在线临时实例同时 running 的任务：{job_id: [{host_id, label, instance_id, artifact_dir}]}。"""
    t = time.time() if t is None else float(t)
    by_job: dict[str, list[dict]] = {}
    for r in tick(t):
        if r.get("project") != pid or r.get("state") != "online":
            continue
        for j in r.get("jobs") or []:
            if j.get("status") == "running":
                by_job.setdefault(j["id"], []).append({
                    "host_id": r["host_id"], "label": r.get("label") or r["host_id"],
                    "instance_id": r["instance_id"], "artifact_dir": j.get("artifact_dir"),
                })
    return {jid: xs for jid, xs in by_job.items() if len({x["instance_id"] for x in xs}) > 1}


def push(body: dict, *, who: str | None = None, who_role: str = "admin", t: float | None = None) -> tuple[dict, bool]:
    """处理 POST /api/ephemeral/push 心跳上报。返回 (响应体含 project 键, 是否触发立即刷新)。"""
    LS.need("上报临时主机状态")
    t = time.time() if t is None else float(t)
    if not isinstance(body, dict):
        raise EphemeralError(400, "请求体须为 JSON 对象")

    pid = _clean_text(body.get("project"), "project", 64, required=True)
    try:
        PJ.require(pid)
    except PJ.Refused as e:
        raise EphemeralError(e.code, e.msg) from e
    if pid in PJ.archived():
        raise EphemeralError(409, f"项目 {pid} 已归档，不能上报临时主机状态")

    hid = _clean_text(body.get("host_id"), "host_id", 64, required=True)
    if not HOST_ID_RE.fullmatch(hid) or hid.lower() in RESERVED_HOSTS:
        raise EphemeralError(400, f"host_id {hid!r} 不合法：仅允许字母、数字及 _ . -，字母或数字开头，最长 64 字符且不能用保留名")
    if any(str(h.get("id")).lower() == hid.lower() for h in all_hosts()):
        if who_role != "admin":
            raise EphemeralError(409, f"临时主机标识 {hid} 不可用，请换一个标识")
        raise EphemeralError(409, f"host_id {hid} 与主机清单 hosts.toml 中的已有主机重名，请换一个临时主机标识")

    iid = _clean_text(body.get("instance_id"), "instance_id", 64, required=True)
    if not INSTANCE_ID_RE.fullmatch(iid):
        raise EphemeralError(400, f"instance_id {iid!r} 不合法")

    label = _clean_text(body.get("label"), "label", LABEL_MAX, truncate=True) or hid
    ttl_raw = _num(body.get("ttl_s"), "ttl_s")
    ttl_s = int(max(TTL_MIN, min(TTL_MAX, round(ttl_raw)))) if ttl_raw is not None else TTL_DEFAULT

    closing = body.get("closing", False)
    if not isinstance(closing, bool):
        raise EphemeralError(400, "closing 须为布尔值")
    released_raw = body.get("released")
    if released_raw is not None and not isinstance(released_raw, bool):
        raise EphemeralError(400, "released 须为布尔值")
    release_reason_raw = _clean_text(body.get("release_reason"), "release_reason", RELEASE_REASON_MAX, truncate=True)

    client_t = _num(body.get("client_t"), "client_t", lo=0.0)
    offset = (t - client_t) if client_t is not None else 0.0

    gpus = _norm_gpus(body.get("gpus"), hid)
    cpu_pct = _num(body.get("cpu_pct"), "cpu_pct", lo=0.0, hi=100.0)
    cpu_count = _num(body.get("cpu_count"), "cpu_count", lo=0.0, hi=1024.0)
    if cpu_count is not None and cpu_count <= 0.0:
        raise EphemeralError(400, "cpu_count 须大于 0")
    mem = _norm_mem(body.get("mem"))
    storage = _norm_storage(body.get("storage"))
    raw_started_at = _cal_ts(body.get("started_at"), offset, t)
    raw_grace_until = _num(body.get("grace_until"), "grace_until", lo=0.0)
    raw_phase = normalize_phase(body.get("phase"))
    raw_accel = _clean_text(body.get("accel"), "accel", ACCEL_MAX, truncate=True)
    raw_cu_rate = _num(body.get("cu_rate"), "cu_rate", lo=0.0, hi=10_000.0)

    with _locked():
        recs = _expire_unlocked(t)
        old = next((r for r in recs if r["host_id"].lower() == hid.lower()), None)
        # 按大小写不敏感语义检查标识冲突（兼容 macOS 大小写不敏感状态卷，防跨项目覆盖）
        if old and old["host_id"] != hid:
            if old.get("project") != pid:
                if who_role != "admin":
                    from . import users as U
                    if U.owner_of(old["project"]) != who:
                        raise EphemeralError(409, f"临时主机标识 {hid} 不可用，请换一个标识")
                elif old.get("state") == "online":
                    raise EphemeralError(409, f"临时主机 {hid} 与项目 {old['project']} 在线主机 {old['host_id']} 标识冲突（大小写不同），不能重名上报")
            raise EphemeralError(409, f"临时主机标识 {hid} 与已有主机 {old['host_id']} 仅大小写不同，请保持一致或换一个标识")

        # 防止跨项目抢占 host_id（记录 raw_old 以便后续接替已离线旧 agent 时清理旧令牌与通道）
        raw_old = old
        if old and old.get("project") != pid:
            if who_role != "admin":
                from . import users as U
                if U.owner_of(old["project"]) != who:
                    raise EphemeralError(409, f"临时主机标识 {hid} 不可用，请换一个标识")
            if old.get("state") == "online":
                raise EphemeralError(409, f"临时主机 {hid} 正归属项目 {old['project']} 在线使用，不能重名上报")
            old = None

        # 单项目活跃临时主机配额（5 台）
        active_same = [r for r in recs if r.get("project") == pid and r.get("state") == "online" and r["host_id"].lower() != hid.lower()]
        if not closing and len(active_same) >= MAX_ACTIVE_PER_PROJECT:
            raise EphemeralError(429, f"项目 {pid} 活跃临时主机已达上限 {MAX_ACTIVE_PER_PROJECT} 台，请等待旧实例退出或离线后再接入")

        same_inst = bool(old and old.get("instance_id") == iid)
        # 已优雅 closing=True 关闭的同一实例：忽略乱序迟到的非 closing 心跳，防止把已结束任务翻活
        if same_inst and old.get("closing") and not closing:
            return {
                "ok": True,
                "server_t": round(t, 3),
                "host_id": hid,
                "next_s": NEXT_HEARTBEAT_S,
                "warnings": [],
                "project": pid,
            }, False

        # 若为同一已关闭实例的 closing 重试，复用原 client_offset 保持时间戳完全幂等
        eff_offset = float(old["client_offset"]) if (same_inst and old.get("closing") and closing and old.get("client_offset") is not None) else offset
        prev_jobs = {j["id"]: j for j in (old.get("jobs") or [])} if same_inst else {}
        jobs = _norm_jobs(body.get("jobs"), prev_jobs, eff_offset, t)
        incoming_ids = {j["id"] for j in jobs}

        # 预计算保修截止与阶段，供节流放行与 wake 统一判定（#570、#576、#740）
        has_running = any(j["status"] == "running" for j in jobs)
        grace_until: float | None = None
        if not closing and raw_grace_until is not None and any(j["status"] == "failed" for j in jobs) and not has_running:
            grace_until = round(min(raw_grace_until + eff_offset, t + MAX_RUN_S), 3)
        eff_phase = effective_phase(raw_phase, online=(not closing), grace_until=grace_until)
        old_phase = effective_phase(
            old.get("phase"),
            online=(old.get("state") == "online"),
            grace_until=old.get("grace_until") if old.get("state") == "online" else None,
        ) if same_inst else None

        # 检查任务状态是否发生关键跃迁（终态跃迁、running 切换、阶段切换、保修进入或退出与 closing 均放行 5s 节流）
        terminal_changed = any(
            j["status"] in ("done", "failed") and (prev_jobs.get(j["id"]) or {}).get("status") != j["status"]
            for j in jobs
        )
        running_changed = {(j["id"], j.get("phase")) for j in jobs if j["status"] == "running"} != {
            (jid, pj.get("phase")) for jid, pj in prev_jobs.items() if pj.get("status") == "running"
        }
        prev_grace_on = (old.get("grace_until") is not None) if same_inst else False
        state_changed = (
            terminal_changed
            or running_changed
            or ((grace_until is not None) != prev_grace_on)
            or bool(same_inst and eff_phase != old_phase)
        )
        if same_inst and old.get("state") == "online" and not closing and not state_changed:
            if t - float(old.get("last_push_t") or 0) < MIN_PUSH_GAP_S:
                raise EphemeralError(429, f"上报过于频繁：单台临时主机最短间隔 {int(MIN_PUSH_GAP_S)} 秒")

        # 同名 host_id 换新 instance_id：先结转旧实例残留 running 任务为 failed；若原为临时 Agent 记录则同时吊销旧令牌并清通道（#739）
        wake = old is None or not same_inst or closing or state_changed
        if old and not same_inst:
            old_running = [j for j in old.get("jobs") or [] if j.get("status") == "running"]
            if old_running:
                finalized = [dict(j, status="failed", end_ts=round(t, 3), rc=-1,
                                  fail_reason="同名临时主机已被新实例接替") for j in old_running]
                _record_usage(old, finalized, t, replace=True)
        if not same_inst and _is_agent_rec(raw_old):
            from . import agent as AG
            AG.revoke_token(hid)
            AG.clear_host(hid)

        # 超时转 down 后重连或新实例复用同名 host_id 上线：允许在未 closing 时恢复 online；
        # 同 instance_id 重连时撤销此前超时误结转的 usage 记录；若超时后曾被清理（old is None），
        # 后续同任务重连或上报终态时亦从 usage.jsonl 识别同起点 rc=-1 误结转行并替换。
        came_up = old is not None and old.get("state") == "down" and not closing
        settled_to_drop: set[tuple[int, str, str, str]] = set()
        root = _root_for(hid)
        if same_inst:
            for j in jobs:
                if j["id"] not in incoming_ids:
                    continue
                pj = prev_jobs.get(j["id"]) or {}
                if pj.get("timeout_settled") and pj.get("start_ts") is not None:
                    settled_to_drop.add((round(float(pj["start_ts"])), j["id"], root, EPHEMERAL_QUEUE))
        elif old is None:
            existing = [
                r for _, r in DB.query_usage(host=hid, project=pid, queue=EPHEMERAL_QUEUE, timeout_inst=iid)
            ]
            if existing:
                for j in jobs:
                    js = j.get("start_ts")
                    if js is None:
                        continue
                    for r in existing:
                        if (r.get("n") == j["id"] and r.get("root") == root
                                and abs(float(r.get("s") or 0) - float(js)) <= 5.0):
                            settled_to_drop.add((round(float(r.get("s") or 0)), j["id"], root, EPHEMERAL_QUEUE))
        if settled_to_drop:
            _drop_usage_rows(hid, settled_to_drop)
        if came_up:
            wake = True
            up_msg = f"临时主机 {label}（{iid}）恢复心跳" if same_inst else f"临时主机 {label}（{iid}）新实例上线"
            log_events([{
                "kind": "host_up", "host": hid, "project": pid,
                "ephemeral": True, "instance_id": iid, "same_inst": same_inst,
                "msg": up_msg,
            }], t)

        down_at = None
        down_reason = None
        lost_jobs: list[dict] = []
        state = "online"
        released = False
        release_reason = None
        if closing:
            state = "down"
            down_at = old.get("down_at") if (same_inst and old.get("closing") and old.get("down_at")) else round(t, 3)
            still_running = [j for j in jobs if j["status"] == "running"]
            if still_running:
                down_reason = "临时主机退出时仍有任务未完成"
                new_jobs = []
                for j in jobs:
                    if j["status"] == "running":
                        fj = dict(j, status="failed", end_ts=round(t, 3), rc=-1, fail_reason=down_reason)
                        new_jobs.append(fj)
                        lost_jobs.append({"id": fj["id"], "artifact_dir": fj.get("artifact_dir")})
                    else:
                        new_jobs.append(j)
                jobs = new_jobs
            else:
                released = released_raw is not False
                if released:
                    prev_reason = old.get("release_reason") if (same_inst and old.get("closing")) else None
                    release_reason = release_reason_raw or prev_reason or "已正常释放"

        first_seen = old.get("first_seen", round(t, 3)) if same_inst else round(t, 3)
        if same_inst and old.get("started_at") is not None:
            eff_started_at = float(old["started_at"])
        elif raw_started_at is not None:
            eff_started_at = raw_started_at
        else:
            eff_started_at = float(first_seen)
        eff_accel = raw_accel if raw_accel is not None else (old.get("accel") if same_inst else None)
        eff_cu_rate = round(raw_cu_rate, 2) if raw_cu_rate is not None else (old.get("cu_rate") if same_inst else None)
        # 远程停止指令仅对同一在线 instance_id 生效；closing=True 或换新 instance_id 时自动清除
        want_stop = bool(old.get("want_stop")) if (same_inst and not closing) else False
        stop_by = old.get("stop_by") if want_stop else None
        stop_at = old.get("stop_at") if want_stop else None

        rec = {
            "host_id": hid,
            "project": pid,
            "instance_id": iid,
            "label": label,
            "ttl_s": ttl_s,
            "state": state,
            "phase": eff_phase,
            "closing": closing,
            "released": released,
            "release_reason": release_reason,
            "grace_until": grace_until,
            "handover_until": None,
            "want_stop": want_stop,
            "stop_by": stop_by,
            "stop_at": stop_at,
            "down_at": down_at,
            "down_reason": down_reason,
            "lost_jobs": lost_jobs,
            "first_seen": first_seen,
            "started_at": round(eff_started_at, 3),
            "accel": eff_accel,
            "cu_rate": eff_cu_rate,
            "last_seen": round(t, 3),
            "last_push_t": round(t, 3),
            "client_offset": round(eff_offset, 3),
            "gpus": gpus,
            "cpu_pct": round(cpu_pct, 1) if cpu_pct is not None else None,
            "cpu_count": (int(cpu_count) if cpu_count == int(cpu_count) else round(cpu_count, 4)) if cpu_count is not None else None,
            "mem": mem,
            "storage": storage,
            "jobs": jobs,
            "pushed_by": who,
        }
        save_json(_file(hid), rec)
        if closing and down_at is not None:
            _record_colab_ended_unlocked(rec, float(down_at))
            if old is not None and old.get("state") == "online" and same_inst and released and not lost_jobs:
                close_tail = f"：{release_reason}" if release_reason and release_reason != "已正常释放" else ""
                log_events([{
                    "kind": "ephemeral_closed", "host": hid, "project": pid,
                    "ephemeral": True, "instance_id": iid,
                    "msg": f"临时主机 {label}（{iid}）已释放关机{close_tail}",
                }], float(down_at))
        # merge_jobs 保留的历史终态（本轮没上报、状态也没变）已在 usage 表里：不再每轮整批交给 _keep_usage 开写事务（#578 适配 #625）
        _record_usage(rec, [j for j in jobs if j["id"] in incoming_ids or (prev_jobs.get(j["id"]) or {}).get("status") != j["status"]],
                      t, replace=bool(settled_to_drop))

        dups = _dup_running_unlocked([r for r in recs if r["host_id"].lower() != hid.lower()], pid, iid, jobs) if state == "online" else []
        warnings = [f"duplicate_job:{jid}" for jid in dups]

    resp: dict = {
        "ok": True,
        "server_t": round(t, 3),
        "host_id": hid,
        "next_s": NEXT_HEARTBEAT_S,
        "warnings": warnings,
        "project": pid,
    }
    if want_stop and state == "online":
        resp["action"] = "stop"
    return resp, wake


def ttl_end(started_at: float | None, *, max_hours: float = MAX_RUN_HOURS) -> float | None:
    """在线临时主机 24h 参考释放时刻（唯一实现，#561）：started_at + max_hours * 3600。"""
    if started_at is None or isinstance(started_at, bool) or isinstance(max_hours, bool):
        return None
    try:
        s = float(started_at)
        mh = float(max_hours)
    except (TypeError, ValueError):
        return None
    if not (math.isfinite(s) and math.isfinite(mh)) or s <= 0.0 or mh < 0.0:
        return None
    return round(s + mh * 3600.0, 3)


def _job_eta(j: dict, prog_map: dict, pid: str, t: float, *, phase: str | None = None) -> float:
    """为总览时间线计算临时主机上运行中任务的预计结束时刻；非 running 阶段（#576）不推演结束，占用条只画到现在。"""
    s0 = float(j.get("start_ts") or t)
    if not is_running_phase(phase):
        return max(t, s0)
    pj = prog_map.get((pid, j["id"]))
    if pj and pj.get("eta_ts"):
        return float(pj["eta_ts"])
    est = j.get("est_min")
    if est is not None and est > 0:
        el = max(0.0, t - s0)
        return s0 + est * 60.0 if est * 60.0 >= el else t + overrun_left(el)
    return max(t + 600.0, s0 + 600.0)


def _done_rows(rec: dict, proj_ids: set[str]) -> list[dict]:
    """一条临时主机记录里跑完（done/failed）的任务，做成工作台「最近跑完」的行（在线主机条目与结束记录共用，最多 60 条）。"""
    hid, pid = rec["host_id"], rec["project"]
    _, i2u, _ = _gpu_idx_map(rec)
    root = _root_for(hid)
    out: list[dict] = []
    for j in rec.get("jobs") or []:
        if j["status"] not in ("done", "failed"):
            continue
        s0 = j.get("start_ts") or j.get("end_ts") or rec["last_seen"]
        e1 = j.get("end_ts") or rec["last_seen"]
        out.append({
            "min": round(max(0.0, e1 - s0) / 60.0, 1), "kind": "ephemeral",
            "root": j.get("root") or root, "queue": j.get("queue") or EPHEMERAL_QUEUE, "project": pid, "name": j["id"],
            "rc": "0" if j["status"] == "done" else str(j["rc"] if j.get("rc") is not None else 1),
            "gpus": [i2u.get(gi) or f"ephemeral-{hid}-gpu-{gi}" for gi in j.get("gpus") or []],
            "link": pid if pid in proj_ids else None,
            "t0": round(s0), "t1": round(e1),
            "artifact_dir": j.get("artifact_dir"),
        })
    return out[-60:]


def _ended_entry(rec: dict, proj_ids: set[str]) -> dict:
    """已结束（已释放或心跳超时离线）的临时实例在工作台上的记录（#677）：关掉的实例开不回来，不再作为主机条目，
    只留规格、项目、结束原因、中断的任务与跑完的任务；进快照 ephemeral_ended，不进 hosts / occ / 可见主机集合。"""
    from . import caps as CP

    released = bool(rec.get("released"))
    # 字段名与项目快照的临时主机条目（collect 的 ephemeral 分支）一致，页面的 hostState / ephemeralUptime / ephemeralSpec 直接复用
    entry = {
        "id": rec["host_id"], "label": rec.get("label") or rec["host_id"], "project": rec["project"], "ephemeral": True,
        **({"transport": "agent", "mode": "agent"} if _is_agent_rec(rec) else {}),
        "spec": rec_spec(rec), "accel": rec.get("accel"), "instance_id": rec.get("instance_id"),
        "started_at": rec.get("started_at") or rec.get("first_seen"),
        "down_at": rec.get("down_at") or rec.get("last_seen"),
        "released": released,
        "release_reason": rec.get("release_reason") if released else None,
        "error": None if released else (rec.get("down_reason") or "临时主机已离线"),
        "lost_jobs": [] if released else list(rec.get("lost_jobs") or []),
        "cu_rate": rec.get("cu_rate"),
        "done": _done_rows(rec, proj_ids),
    }
    CP.attach_caps(entry)
    return entry


def _single_job_use(
    j: dict,
    *,
    gpus: list[dict],
    cpu_used,
    mem,
    t: float,
    shared_host: bool = False,
    shared_gpu: bool = False,
) -> dict:
    """推模式单任务在跑时的资源用量（#740：收薄后推模式仅单任务直报；shared_* 为 2026-12-20 可删的旧并行记录只读保护）。"""
    jg = set(j.get("gpus") or [])
    vram_now = sum(g["mem_used"] for g in gpus if g["index"] in jg) if jg else 0.0
    vram_pk = max(float(j["vram_peak"]), vram_now) if j.get("vram_peak") is not None else vram_now
    ram_now = mem["used_gb"] if mem else None
    ram_pk = (max(float(j["ram_peak"]), ram_now) if (j.get("ram_peak") is not None and ram_now is not None)
              else (float(j["ram_peak"]) if j.get("ram_peak") is not None else ram_now))
    return {
        "t": t, "nproc": None,
        "util_mean": None if shared_gpu else j.get("util_mean"),
        "cores": None if shared_host else cpu_used,
        "ram": None if shared_host else ram_now,
        "ram_peak": None if shared_host else (round(ram_pk, 2) if ram_pk is not None else None),
        "vram": None if shared_gpu else (vram_now if jg else 0.0),
        "vram_peak": None if shared_gpu else (round(vram_pk, 1) if jg else 0.0),
    }


def overview_hosts(
    projects: list[dict],
    prog: dict,
    colors: dict,
    t: float,
    *,
    put_fn=None,
    out_regs: list[dict] | None = None,
) -> tuple[list[dict], list[dict]]:
    """为 overview.collect 构造临时主机：返回 (在线实例的主机条目, 刚结束实例的记录)。
    - 推模式（mode != 'agent'）：构造同构精简 status、plan.lanes、series；
    - 临时 Agent 模式（mode == 'agent'，#690 C4 / #739）：直接复用 AG.fetch_overview、overview._host_entry 与 _annotate，
      输出真实统一 worker 状态，并可选将登记表并入 out_regs 供 queuectl / collect.lanes_cfg 发现。
    已结束的只在 OVERVIEW_HIDE_S（已释放）/ OVERVIEW_LOST_HIDE_S（中断了任务）内留一条 _ended_entry 记录，不再作为主机（#677）。"""
    from . import agent as AG
    from . import caps as CP
    from . import overview as O

    proj_ids = {p["id"] for p in projects}
    out: list[dict] = []
    ended: list[dict] = []
    sd = state_dir()
    for rec in tick(t):
        hid, pid = rec["host_id"], rec["project"]
        if rec["state"] != "online":
            down_t = float(rec.get("down_at") or rec.get("last_seen") or 0)
            limit = OVERVIEW_LOST_HIDE_S if rec.get("lost_jobs") else OVERVIEW_HIDE_S
            if t - down_t < limit:
                pick_color(colors, pid)
                ended.append(_ended_entry(rec, proj_ids))
            continue
        pick_color(colors, pid)
        started_at = rec.get("started_at") or rec.get("first_seen")
        eff_phase = effective_phase(rec.get("phase"), online=True, grace_until=rec.get("grace_until"))
        want_stop = bool(rec.get("want_stop"))

        if _is_agent_rec(rec):
            h_cfg = _agent_host_cfg(rec)
            put_map = put_fn(h_cfg) if put_fn is not None else None
            raw_ag, err_ag = AG.fetch_overview(h_cfg, put=put_map, t=t)
            entry = O._host_entry(h_cfg, raw_ag, err_ag, False, None, sd, t)
            O._annotate(entry, h_cfg, projects, prog, colors, t)
            entry.update({
                "ephemeral": True,
                "transport": "agent",
                "mode": "agent",
                "project": pid,
                "instance_id": rec["instance_id"],
                "started_at": started_at,
                "ttl_end": ttl_end(started_at),
                "accel": rec.get("accel"),
                "spec": rec_spec(rec),
                "cu_rate": rec.get("cu_rate"),
                "released": False,
                "release_reason": None,
                "grace_until": rec.get("grace_until"),
                "phase": eff_phase,
                "handover_until": rec.get("handover_until"),
                "want_stop": want_stop,
                "stop_by": rec.get("stop_by") if want_stop else None,
                "stop_at": rec.get("stop_at") if want_stop else None,
                "storage": rec.get("storage") or [],
                "home": h_cfg["worker_home"],
                "health": {"state": "ok", "fails": 0, "since": None, "why": None},
            })
            CP.attach_caps(entry, h_cfg)
            if out_regs is not None:
                q_rows: list[dict] = []
                st_cur = entry.get("status") if isinstance(entry.get("status"), dict) else {}
                for q in st_cur.get("queues") or []:
                    if isinstance(q, dict) and q.get("root") and q.get("jobs"):
                        q_rows.append({
                            "root": q["root"],
                            "jobs": q["jobs"],
                            "project": q.get("project") or pid,
                            "stop": q.get("stop"),
                            "gpus": q.get("gpus"),
                            "empty": bool(q.get("empty")),
                            "paused": q.get("paused"),
                            "sleeping": bool(q.get("sleeping")),
                        })
                if not q_rows and isinstance(raw_ag, dict):
                    for q in raw_ag.get("regs") or []:
                        if isinstance(q, dict) and q.get("root") and q.get("jobs"):
                            q_rows.append({
                                "root": q["root"],
                                "jobs": q["jobs"],
                                "project": q.get("project") or pid,
                                "stop": q.get("stop"),
                                "gpus": q.get("gpus"),
                            })
                if q_rows:
                    out_regs.append({
                        "host": hid,
                        "home": h_cfg["worker_home"],
                        "standalone": True,
                        "ephemeral": True,
                        "queues": q_rows,
                    })
            out.append(entry)
            continue

        gpus = rec.get("gpus") or []
        _, i2u, _ = _gpu_idx_map(rec)
        mem = rec.get("mem")
        cpu_pct = rec.get("cpu_pct")
        nproc = rec.get("cpu_count")
        cpu_used = round(cpu_pct / 100.0 * (nproc or 1), 2) if cpu_pct is not None else None
        info = {
            "gpus": [{
                "i": g["index"], "uuid": g["uuid"], "name": g["name"],
                "total": g["mem_total"], "used": g["mem_used"],
                "free": max(0.0, g["mem_total"] - g["mem_used"]), "util": g["util"],
            } for g in gpus],
            "nproc": nproc,
            "mem": {"used": mem["used_gb"], "limit": mem["limit_gb"], "anon": mem["used_gb"], "src": "ephemeral"} if mem else None,
            "cpu_quota": float(nproc) if nproc else None,
            "cpu_used": cpu_used,
            "started": started_at,
            "press": {"thr": None, "psi": None, "nfs": None, "disk": None},
        }
        root = _root_for(hid)
        running_rows = []
        plan_jobs = []
        prep = False
        clean_jobs = _strip_legacy_queued(rec.get("jobs"))
        for j in clean_jobs:
            if j["status"] == "running":
                jph = job_phase(j, eff_phase)
                prep = prep or not is_running_phase(jph)
                eta_ts = _job_eta(j, prog, pid, t, phase=jph)
                pj = prog.get((pid, j["id"]))
                g_uuids = [i2u.get(gi) or f"ephemeral-{hid}-gpu-{gi}" for gi in j.get("gpus") or []]
                sh_host, sh_gpu = _legacy_shared_flags(j, clean_jobs, rec["last_seen"])
                use = _single_job_use(
                    j, gpus=gpus, cpu_used=cpu_used, mem=mem, t=rec["last_seen"],
                    shared_host=sh_host, shared_gpu=sh_gpu,
                )
                running_rows.append({
                    "kind": "ephemeral", "root": root, "queue": EPHEMERAL_QUEUE, "project": pid,
                    "name": j["id"], "pid": 0, "gpus": g_uuids, "tag": None, "hold": False,
                    "stop": None, "cmd": None, "est": None, "acct": None, "log": None,
                    "tail": [j["last_line"]] if j.get("last_line") else [],
                    "est_min": j.get("est_min"), "excl": None, "wait": 0.0,
                    "link": pid if pid in proj_ids else None,
                    "t0": j.get("start_ts") or rec["last_seen"],
                    "artifact_dir": j.get("artifact_dir"),
                    "phase": jph,
                    "use": use,
                    **({"prog": {k: v for k, v in pj.items() if k != "id"}} if pj else {}),
                })
                plan_jobs.append({
                    "name": j["id"], "t0": round(j.get("start_ts") or rec["last_seen"]),
                    "t1": round(eta_ts), "gpus": list(j.get("gpus") or []), "run": True,
                })
        st = {
            "t": rec["last_seen"], "pid": 0, "host": hid, "ephemeral": True,
            "info": info, "gpu_procs": [], "overrides": [], "waiting": [], "external": [],
            "running": running_rows,
            "queues": [{"root": root, "jobs": EPHEMERAL_QUEUE, "project": pid, "empty": (not running_rows), "ephemeral": True}],
            "plan": {"t": rec["last_seen"], "lanes": [{"root": root, "queue": EPHEMERAL_QUEUE, "project": pid, "kind": "ephemeral",
                                                       "stuck": None, "stuck_dep": None, "jobs": plan_jobs,
                                                       "prep": prep}]} if plan_jobs else {"t": rec["last_seen"], "lanes": []},
            "gpu_busy": {
                g["uuid"]: {"now": g["util"], "m10": g.get("m10"), "h1": g.get("h1"), "cov": int(g.get("cov") or 0)}
                for g in gpus if g.get("util") is not None
            },
            "share": None, "disk": None, "storage": None, "keepalive": None, "kafight": None, "watchdogs": None, "throttle": None,
        }
        entry = {
            "id": hid, "label": rec.get("label") or hid, "ephemeral": True,
            "project": pid, "instance_id": rec["instance_id"],
            "started_at": started_at, "ttl_end": ttl_end(started_at),
            "accel": rec.get("accel"), "spec": rec_spec(rec), "cu_rate": rec.get("cu_rate"),
            "released": False, "release_reason": None,
            "grace_until": rec.get("grace_until"),
            "phase": eff_phase,
            "want_stop": want_stop,
            "stop_by": rec.get("stop_by") if want_stop else None,
            "stop_at": rec.get("stop_at") if want_stop else None,
            "error": None,
            "status_error": None, "status": st, "log": [], "done": _done_rows(rec, proj_ids),
            "lan_off": False, "auto": False, "platform": None, "borrow": None,
            "clock": round(t), "stopped": None, "age": round(max(0.0, t - rec["last_seen"]), 1),
            "worker_up": True,
            "storage": rec.get("storage") or [],
            "health": {"state": "ok", "fails": 0, "since": None, "why": None},
        }
        CP.attach_caps(entry)
        rows = O._series({"id": hid}, st, t)
        entry["series"] = O._thin(rows)
        if gpus:
            entry["busy"] = O.gpu_busy(st, rows)
        out.append(entry)
    return out, ended


def project_hosts(pid: str, t: float | None = None, hide_s: float = 24 * 3600) -> list[dict]:
    """返回项目 pid 应注入采集的临时主机记录（在线的，或离线未超过 hide_s 的）。"""
    t = time.time() if t is None else float(t)
    out: list[dict] = []
    for rec in tick(t):
        if rec.get("project") != pid:
            continue
        if rec["state"] == "online":
            out.append(rec)
        else:
            down_t = float(rec.get("down_at") or rec.get("last_seen") or 0)
            if t - down_t <= hide_s:
                out.append(rec)
    return out


def as_probe(hid: str, t: float | None = None) -> tuple[dict | None, str | None]:
    """将临时主机状态转换为与 probe.py 同构的原始探针字典，供 collect.build 复用。"""
    t = time.time() if t is None else float(t)
    recs = tick(t)
    rec = next((r for r in recs if r["host_id"] == hid), None)
    if rec is None:
        return None, "临时主机状态已清理"
    online = rec["state"] == "online"
    released = (not online) and bool(rec.get("released"))
    release_reason = rec.get("release_reason") if released else None
    mem = rec.get("mem")
    cgroup = {}
    if mem:
        used_b = int(mem["used_gb"] * GIB)
        lim_b = int(mem["limit_gb"] * GIB)
        cgroup = {"mem_rss": used_b, "mem_used": used_b, "mem_limit": lim_b}
    storage = rec.get("storage") or []
    mounts = {
        s["path"]: {
            "total": int(s["total_gb"] * GIB),
            "avail": int(s["avail_gb"] * GIB),
            "used": int(max(0.0, s["total_gb"] - s["avail_gb"]) * GIB),
        } for s in storage
    }
    started_at = rec.get("started_at") or rec.get("first_seen")
    eff_phase = effective_phase(rec.get("phase"), online=online, grace_until=rec.get("grace_until") if online else None)
    clean_jobs = _strip_legacy_queued(rec.get("jobs"))
    probe = {
        "t": rec["last_seen"],
        "ephemeral": True,
        "online": online,
        "released": released,
        "release_reason": release_reason,
        "grace_until": rec.get("grace_until") if online else None,
        "phase": eff_phase,
        "handover_until": rec.get("handover_until") if (online and _is_agent_rec(rec)) else None,
        "want_stop": bool(online and rec.get("want_stop")),
        "running_n": sum(1 for j in clean_jobs if j.get("status") == "running") if online else 0,
        "age": round(max(0.0, t - rec["last_seen"]), 1),
        "instance_id": rec["instance_id"],
        "started_at": started_at,
        "ttl_end": ttl_end(started_at) if online else None,
        "accel": rec.get("accel"),
        "spec": rec_spec(rec),
        "cu_rate": rec.get("cu_rate"),
        "down_at": rec.get("down_at"),
        "down_reason": None if released else rec.get("down_reason"),
        "lost_jobs": [] if released else (rec.get("lost_jobs") or []),
        "gpu": rec.get("gpus") or [],
        "gpu_procs": [],
        "cgroup": cgroup,
        "cpu_pct": rec.get("cpu_pct"),
        "cpu_count": rec.get("cpu_count"),
        "storage": storage,
        "mounts": mounts,
        "checks": [],
        "queues": {
            f"ephemeral:{hid}": {
                "ephemeral": True,
                "online": online,
                "released": released,
                "phase": eff_phase,
                "par": 1,
                "instance_id": rec["instance_id"],
                "activity": rec["last_seen"],
                "jobs": clean_jobs,
            }
        },
    }
    return probe, (None if (online or released) else (rec.get("down_reason") or "临时主机已离线"))


def is_ephemeral(hid: str) -> bool:
    """判断 host_id 是否为已落盘的临时主机。"""
    return bool(hid and HOST_ID_RE.fullmatch(hid) and _file(hid).is_file())


def online_for_project(pid: str, t: float | None = None) -> list[dict]:
    """返回项目 pid 当前在线的临时主机（归档前核对用）。"""
    t = time.time() if t is None else float(t)
    return [r for r in tick(t) if r.get("project") == pid and r.get("state") == "online"]


def running_for_project(pid: str, t: float | None = None) -> list[dict]:
    """返回项目 pid 当前在线且有 running 任务的临时主机（永久删除前 check_project_idle 核对用）。"""
    return [r for r in online_for_project(pid, t) if any(j.get("status") == "running" for j in r.get("jobs") or [])]


def remove_project(pid: str) -> None:
    """项目永久删除时清理该项目的已离线临时主机状态文件（不动 usage 历史）。"""
    with _locked():
        for rec in _load_all_unlocked():
            if rec.get("project") == pid and rec.get("state") != "online":
                end_t = float(rec.get("down_at") or rec.get("last_seen") or 0)
                if end_t > 0:
                    _record_colab_ended_unlocked(rec, end_t)
                _unlink_ephemeral_state(rec["host_id"])


def _user_colab_dir() -> Path:
    return _dir() / "users"


def _user_colab_file(user: str) -> Path:
    if not isinstance(user, str) or not USER_ID_RE.fullmatch(user):
        raise EphemeralError(400, f"用户名 {user!r} 不合法")
    return _user_colab_dir() / f"{user}.json"


def _blank_colab() -> dict:
    return {
        "balance": None,
        "rate": None,
        "active": None,
        "updated": None,
        "expire_at": None,
        "subscription": None,
        "last_ended_at": None,
        "active_at": None,
        "over_since": None,
        "over_project": None,
        "drive": None,
        "ledger": None,
    }


def _has_colab_data(d: dict) -> bool:
    """判断个人 Colab 摘要字典是否包含有效已同步数据、到期日或 Google Drive 额度。"""
    dr = d.get("drive")
    has_drive = isinstance(dr, dict) and any(dr.get(k) is not None for k in DRIVE_KEYS)
    return (
        d.get("balance") is not None
        or d.get("rate") is not None
        or (d.get("active") is not None and d["active"] > 0)
        or d.get("updated") is not None
        or bool(d.get("expire_at"))
        or bool(d.get("subscription"))
        or has_drive
    )


def _is_colab_rec(rec: dict) -> bool:
    """判断临时主机记录是否为 Colab 实例（供服务端个人 Colab 视图归集）。"""
    hid = str(rec.get("host_id") or rec.get("id") or "")     # 项目快照的主机条目用 id
    label = str(rec.get("label") or "")
    return hid.lower().startswith("colab") or "colab" in label.lower() or bool(rec.get("accel"))


DRIVE_KEYS = ("total_gb", "used_gb", "trash_gb", "free_gb")


def _norm_drive_scan(raw, *, max_at: float | None = None) -> dict | None:
    """校验脱敏后的 Google Drive 占用分布汇总（唯一实现，#712）：严格白名单，绝不接收非白名单目录或私有文件名。"""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise EphemeralError(400, "drive.scan 须为对象或 null")
    scope = raw.get("scope")
    if not isinstance(scope, str) or scope not in DRIVE_SCAN_SCOPES:
        raise EphemeralError(400, "drive.scan.scope 只接受 full 或 labmon_only")
    sat = _num(raw.get("at"), "drive.scan.at", lo=0.0, allow_none=False)
    if max_at is not None and sat > max_at:
        sat = max_at
    raw_proj = raw.get("projects")
    if raw_proj is None:
        raw_proj = {}
    if not isinstance(raw_proj, dict):
        raise EphemeralError(400, "drive.scan.projects 须为对象")
    if len(raw_proj) > DRIVE_PROJECTS_MAX:
        raise EphemeralError(400, f"drive.scan.projects 最多 {DRIVE_PROJECTS_MAX} 项")
    projects: dict[str, float] = {}
    for k, v in raw_proj.items():
        if not isinstance(k, str) or not HOST_ID_RE.fullmatch(k):
            raise EphemeralError(400, f"drive.scan.projects 项目名不合法：{k!r}")
        nv = _num(v, f"drive.scan.projects.{k}", lo=0.0, hi=1e9, allow_none=False)
        projects[k] = round(nv, 3)
    raw_shared = raw.get("shared")
    if raw_shared is None:
        raw_shared = {}
    if not isinstance(raw_shared, dict):
        raise EphemeralError(400, "drive.scan.shared 须为对象")
    for k in raw_shared:
        if not isinstance(k, str) or k not in DRIVE_SHARED_SET:
            raise EphemeralError(400, f"drive.scan.shared 仅支持白名单目录，不接受：{k!r}")
    shared: dict[str, float] = {}
    for k in DRIVE_SHARED_DIRS:
        if k in raw_shared and raw_shared[k] is not None:
            nv = _num(raw_shared[k], f"drive.scan.shared.{k}", lo=0.0, hi=1e9, allow_none=False)
            shared[k] = round(nv, 3)
        else:
            shared[k] = 0.0
    other_gb = _num(raw.get("other_drive_gb"), "drive.scan.other_drive_gb", lo=0.0, hi=1e9)
    trashed_gb = _num(raw.get("trashed_gb"), "drive.scan.trashed_gb", lo=0.0, hi=1e9)
    return {
        "at": round(sat, 3),
        "scope": scope,
        "projects": projects,
        "shared": shared,
        "other_drive_gb": round(other_gb, 3) if other_gb is not None else None,
        "trashed_gb": round(trashed_gb, 3) if trashed_gb is not None else None,
    }


def _norm_drive_history(raw) -> list[dict]:
    """宽容校验落盘的 Drive 历史走势点列表（丢弃损坏项，按时刻升序，最多保留 DRIVE_HISTORY_MAX 项，#712）。"""
    if not isinstance(raw, list):
        return []
    pts: list[dict] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        ts = _fnum(item.get("t"))
        if ts is None or ts <= 0:
            continue
        pt: dict = {"t": round(ts)}
        has_val = False
        for k in ("used_gb", "trash_gb", "free_gb", "total_gb"):
            v = _fnum(item.get(k))
            if v is not None and v >= 0:
                pt[k] = round(v, 2)
                has_val = True
            else:
                pt[k] = None
        if has_val:
            pts.append(pt)
    pts.sort(key=lambda x: x["t"])
    return pts[-DRIVE_HISTORY_MAX:]


def _append_drive_history(prev_hist: list[dict], dr: dict, t: float) -> list[dict]:
    """服务端维护个人 Drive 历史走势点（唯一实现，#712）：保留近 30 天、最多 DRIVE_HISTORY_MAX 点；
    每小时记 1 点，或 used/trash/total 变动 >= DRIVE_HISTORY_DELTA_GB（约 64 MiB）时追加/更新。"""
    cutoff = t - DRIVE_HISTORY_KEEP_S
    hist = [dict(p) for p in prev_hist if p["t"] >= cutoff]
    if dr.get("used_gb") is None and dr.get("total_gb") is None:
        return hist[-DRIVE_HISTORY_MAX:]
    pt = {
        "t": round(t),
        "used_gb": dr.get("used_gb"),
        "trash_gb": dr.get("trash_gb"),
        "free_gb": dr.get("free_gb"),
        "total_gb": dr.get("total_gb"),
    }
    if not hist:
        hist.append(pt)
        return hist
    last = hist[-1]
    dt = pt["t"] - last["t"]
    if dt < 0:
        return hist[-DRIVE_HISTORY_MAX:]
    changed = any(
        abs((pt[k] or 0.0) - (last.get(k) or 0.0)) >= DRIVE_HISTORY_DELTA_GB
        for k in ("used_gb", "trash_gb", "total_gb")
    )
    if dt >= DRIVE_HISTORY_STEP_S or (changed and dt >= DRIVE_HISTORY_MIN_GAP_S):
        hist.append(pt)
    elif changed:
        hist[-1] = pt
    return hist[-DRIVE_HISTORY_MAX:]


def _norm_drive(raw, *, at, prev: dict | None = None, keep_history: bool = False) -> dict | None:
    """个人 Drive 额度与脱敏占用分布（labmon colab sync 经本机 rclone 推来，#700、#712）：
    {remote, total_gb, used_gb, trash_gb, free_gb, at, scan?, history?}，GiB；null 清掉。
    prev：同远端旧记录，本次未带 scan 时沿用旧 scan；keep_history：读落盘文件时保留已存的 history。"""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise EphemeralError(400, "drive 须为对象或 null")
    out: dict = {"remote": _clean_text(raw.get("remote"), "drive.remote", 64)}
    for k in DRIVE_KEYS:
        v = _num(raw.get(k), f"drive.{k}", lo=0.0, hi=1e9)
        out[k] = round(v, 2) if v is not None else None
    if all(out[k] is None for k in DRIVE_KEYS):
        return None
    a = _num(at, "drive.at", lo=0.0) if at is not None else None
    out["at"] = round(a, 3) if a is not None else None
    max_at = (a + 60.0) if a is not None else None
    if raw.get("scan") is not None:
        out["scan"] = _norm_drive_scan(raw["scan"], max_at=max_at)
    elif isinstance(prev, dict) and prev.get("remote") == out["remote"] and isinstance(prev.get("scan"), dict):
        try:
            out["scan"] = _norm_drive_scan(prev["scan"])
        except EphemeralError:
            pass
    if keep_history:
        hist = _norm_drive_history(raw.get("history"))
        if hist:
            out["history"] = hist
    return out


def _fnum(v) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) else None


def _norm_ledger(raw) -> dict | None:
    """落盘的 CU 批次账（_ledger_apply 写的）读回来时校验：{since, bal, at, lots: [{t, cu, pre}]}，坏了当没开始记账。"""
    if not isinstance(raw, dict) or _fnum(raw.get("since")) is None or _fnum(raw.get("bal")) is None or _fnum(raw.get("at")) is None:
        return None
    lots = []
    for x in raw.get("lots") or []:
        if not isinstance(x, dict) or _fnum(x.get("cu")) is None or x["cu"] <= 0:
            continue
        pre = x.get("pre") is True
        lt = None if pre else _fnum(x.get("t"))
        if not pre and lt is None:
            continue
        item = {"t": lt, "cu": float(x["cu"]), "pre": pre}
        gap = _fnum(x.get("gap"))
        if not pre and gap is not None and gap >= 0:
            item["gap"] = round(gap)
        lots.append(item)
    return {"since": float(raw["since"]), "bal": float(raw["bal"]), "at": float(raw["at"]), "lots": lots[:CU_LOTS_MAX]}


def _take_cu(lots: list[dict], amount: float) -> None:
    """从最早的一批起扣 amount CU（先用最早的一批；记账前那批最早）。原地改。"""
    for x in lots:
        if amount <= 0:
            break
        d = min(x["cu"], amount)
        x["cu"] -= d
        amount -= d


def _ledger_apply(led: dict | None, bal: float, rate: float | None, prev_rate: float | None, t: float) -> dict:
    """按这次同步的余额记 CU 批次账（唯一实现，#700；Colab 没有查批次与到期日的接口，只能从余额变化推）：
    - 还没开始记账：现有余额来源不明，记成一批“记账前余额”（pre，到期日用手填的 expire_at），从此刻起记；
    - 两次同步之间余额上升超过 CU_GRANT_TOL：记一批发放，时刻取两次同步的中点，数额 = 升幅 + 这段时间的消耗
      （两端速率取小的乘时长，消耗先从旧批里扣）；同步间隔很长时发放日与数额都是约数；
    - 其余变化（消耗、到期作废、读数误差）按先用最早的一批扣减，最后把各批之和对齐到这次的余额。"""
    if not led:
        return {"since": t, "bal": bal, "at": t, "lots": [{"t": None, "cu": bal, "pre": True}] if bal > 0 else []}
    lots = [dict(x) for x in led["lots"]]
    burn = min(rate or 0.0, prev_rate or 0.0) * max(0.0, t - led["at"]) / 3600
    rise = bal - led["bal"]
    if rise > CU_GRANT_TOL:
        _take_cu(lots, burn)
        lots.append({"t": round((led["at"] + t) / 2), "cu": rise + burn, "pre": False, "gap": round(max(0.0, t - led["at"]))})
    total = sum(x["cu"] for x in lots)
    if total > bal:
        _take_cu(lots, total - bal)
    elif total < bal:
        if lots:
            lots[-1]["cu"] += bal - total
        else:
            lots.append({"t": round(t), "cu": bal, "pre": False})
    lots = [dict(x, cu=round(x["cu"], 2)) for x in lots if x["cu"] >= 0.005]
    while len(lots) > CU_LOTS_MAX:
        a, b = lots[0], lots[1]
        lots[:2] = [dict(a, cu=round(a["cu"] + b["cu"], 2))]
    return {"since": led["since"], "bal": bal, "at": t, "lots": lots}


def _legacy_colab_lots(d: dict, t: float) -> list[dict]:
    """未配置月度订阅（或订阅超额兜底）时的原 CU 批次账视图（#700）。"""
    led = d.get("ledger")
    if led:
        raw = led["lots"]
    else:
        raw = [{"t": None, "cu": d["balance"], "pre": True}] if d.get("balance") else []
    out = []
    for x in raw:
        exp = (_day_end(d["expire_at"]) if d.get("expire_at") else None) if x["pre"] else x["t"] + CU_LOT_TTL_S
        if exp is not None and exp <= t:
            continue
        out.append({"cu": x["cu"], "exp": exp, "exp_date": time.strftime("%Y-%m-%d", time.localtime(exp)) if exp is not None else None,
                    "pre": x["pre"]})
    return out


def _shift_month(year: int, month: int, delta: int) -> tuple[int, int]:
    total = year * 12 + (month - 1) + delta
    return divmod(total, 12)[0], divmod(total, 12)[1] + 1


def _sub_grant_dates_near(ref_today: datetime.date, grant_day: int) -> list[datetime.date]:
    """返回围绕 ref_today（前 5 个月到后 1 个月）的所有月度订阅发放日，供判定额外买包距离使用。"""
    out: list[datetime.date] = []
    for delta in range(-5, 2):
        y, m = _shift_month(ref_today.year, ref_today.month, delta)
        out.append(datetime.date(y, m, min(grant_day, calendar.monthrange(y, m)[1])))
    return out


def colab_lots(d: dict, t: float) -> list[dict]:
    """个人摘要里的 CU 各批（唯一实现，页面、labmon status、告警与续航共用，#700、#742）：
    按 FIFO 先用顺序返回 [{cu, exp, exp_date, pre, (sub?, grant_date?)}]，已过期的不列。
    - 已配置月度订阅（subscription）且 balance > 0：
      1) 以余额同步时刻 ref_t = min(updated, t)（无 updated 时取 t）为基准还原当时有效订阅期（避免跨发放日未同步时把旧余额错误延后到新一期），
         按每月发放日（短月/闰年自动对齐月末）、不早于 start_date、发放日 + 90 天 > ref_t 枚举；
      2) 若 ledger 中存在短间隔（<= 2 天）明确观测到且距所有订阅发放日均 > 2 天的非 pre 额外买包批次，一并纳入候选发放流保留其真实到期日；
      3) 按时间从新到旧 FIFO 逆序分配 min(rem, cap)，超出总量部分退回既有 ledger / expire_at 兜底不丢数额；
      4) 最后按查询时刻 t 过滤已过期批次，保证与 colab_budget() 口径一致。
    - 未配置订阅：沿用既有 ledger / expire_at 批次账逻辑。"""
    sub = d.get("subscription")
    if not isinstance(sub, dict) or not sub.get("grant_day") or not sub.get("monthly_cu"):
        return _legacy_colab_lots(d, t)
    bal = _fnum(d.get("balance"))
    if bal is None or bal < 0.005:
        return []
    grant_day = int(sub["grant_day"])
    monthly_cu = float(sub["monthly_cu"])
    start_s = sub.get("start_date")
    start_d = None
    if isinstance(start_s, str) and start_s:
        try:
            start_d = datetime.date.fromisoformat(start_s)
        except ValueError:
            start_d = None
    upd = _fnum(d.get("updated"))
    ref_t = min(upd, t) if (upd is not None and upd > 0) else t
    ref_today = datetime.datetime.fromtimestamp(ref_t).date()
    # 候选发放流元素：(sort_ts, cap_cu, lot_template)
    sources: list[tuple[float, float, dict]] = []
    # 往前枚举 5 个月：覆盖 2 月短月边界下 90 天窗口内最多 4 期同时有效的边界（如 1/31 + 90 天 = 5/1）
    for back in range(5):
        y, m = _shift_month(ref_today.year, ref_today.month, -back)
        gdate = datetime.date(y, m, min(grant_day, calendar.monthrange(y, m)[1]))
        if gdate > ref_today:
            continue
        if start_d is not None and gdate < start_d:
            continue
        exp_date = gdate + datetime.timedelta(days=CU_LOT_TTL_DAYS)
        exp = _day_end(exp_date.isoformat())
        if exp is None or exp <= ref_t:
            continue
        g_ts = datetime.datetime(gdate.year, gdate.month, gdate.day).timestamp()
        sources.append((g_ts, monthly_cu, {
            "exp": exp,
            "exp_date": exp_date.isoformat(),
            "grant_date": gdate.isoformat(),
            "pre": False,
            "sub": True,
        }))
    # 合并 ledger 中短间隔观测到且远离订阅发放日（> 2 天）的明确额外买包批次
    used_topup_ts: set[float] = set()
    led = d.get("ledger")
    if isinstance(led, dict) and isinstance(led.get("lots"), list):
        near_gdates = _sub_grant_dates_near(ref_today, grant_day)
        for x in led["lots"]:
            if not isinstance(x, dict) or x.get("pre"):
                continue
            lt = _fnum(x.get("t"))
            cu = _fnum(x.get("cu"))
            gap = _fnum(x.get("gap"))
            if lt is None or cu is None or cu < 0.005 or gap is None or gap > 2 * 86400:
                continue
            exp = lt + CU_LOT_TTL_S
            if exp <= ref_t or lt > ref_t + 60:
                continue
            lot_d = datetime.datetime.fromtimestamp(lt).date()
            if all(abs((lot_d - gd).days) > 2 for gd in near_gdates):
                used_topup_ts.add(lt)
                sources.append((lt, cu, {
                    "exp": exp,
                    "exp_date": time.strftime("%Y-%m-%d", time.localtime(exp)),
                    "pre": False,
                }))
    sources.sort(key=lambda item: item[0], reverse=True)
    rem = round(bal, 2)
    alloc_lots: list[dict] = []
    for _sort_ts, cap, tpl in sources:
        if rem < 0.005:
            break
        take = round(min(rem, cap), 2)
        if take < 0.005:
            continue
        alloc_lots.append(dict(tpl, cu=take))
        rem = round(rem - take, 2)
    alloc_lots.reverse()
    merged = alloc_lots
    if rem >= 0.005:
        # 余额超出有效订阅与已识别买包总额（如早于首期 start_date 或长间隔未同步期间另买加量包）：退回 ledger / expire_at 兜底不丢数额
        extra: list[dict] = []
        need = rem
        for x in _legacy_colab_lots(d, ref_t):
            if need < 0.005:
                break
            if not x["pre"] and x["exp"] is not None and (x["exp"] - CU_LOT_TTL_S) in used_topup_ts:
                continue
            take = round(min(need, float(x["cu"])), 2)
            if take < 0.005:
                continue
            extra.append(dict(x, cu=take))
            need = round(need - take, 2)
        if need >= 0.005:
            exp_s = d.get("expire_at")
            exp = _day_end(exp_s) if exp_s else None
            if exp is not None and exp <= ref_t:
                exp, exp_s = None, None
            extra.append({"cu": need, "exp": exp, "exp_date": exp_s if exp is not None else None, "pre": True})
        merged = extra + alloc_lots
    # 按查询时刻 t 滤掉 ref_t 到 t 之间已到期的批次；无到期日的兜底批置前，其余按到期时刻升序（FIFO）
    live = [x for x in merged if x["exp"] is None or x["exp"] > t]
    return sorted(live, key=lambda x: (0, 0.0) if x["exp"] is None else (1, x["exp"]))


def _norm_date_str(raw, field: str) -> str | None:
    """严格校验可选 YYYY-MM-DD 日期字符串（None 或空串返回 None）。"""
    if raw is None:
        return None
    if not isinstance(raw, str):
        raise EphemeralError(400, f"{field} 须为 YYYY-MM-DD 日期字符串")
    s = raw.strip()
    if not s:
        return None
    if not DATE_RE.fullmatch(s):
        raise EphemeralError(400, f"{field} 日期格式须为 YYYY-MM-DD")
    try:
        datetime.date.fromisoformat(s)
    except ValueError as e:
        raise EphemeralError(400, f"{field} 不是有效日期：{s}") from e
    return s


def _norm_subscription(raw) -> dict | None:
    """校验个人 Colab 月度订阅配置（唯一实现，#742）：{grant_day: 1–31, monthly_cu: >0, start_date?: YYYY-MM-DD} 或 null。"""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise EphemeralError(400, "subscription 须为对象或 null")
    gd = raw.get("grant_day")
    if isinstance(gd, bool) or not isinstance(gd, int) or gd < 1 or gd > 31:
        raise EphemeralError(400, "subscription.grant_day 须为 1–31 的整数")
    mcu = _num(raw.get("monthly_cu"), "subscription.monthly_cu", lo=0.0, hi=SUB_MONTHLY_CU_MAX, allow_none=False)
    if mcu is None or mcu <= 0:
        raise EphemeralError(400, "subscription.monthly_cu 须大于 0")
    sd = _norm_date_str(raw.get("start_date"), "subscription.start_date")
    return {"grant_day": gd, "monthly_cu": round(mcu, 2), "start_date": sd}


def _norm_expire_at(raw) -> str | None:
    """规范化用户填写的到期日/刷新日：接受 None、空串、YYYY-MM-DD 或 Unix 时间戳，统一存为 YYYY-MM-DD。"""
    if raw is None:
        return None
    if isinstance(raw, bool):
        raise EphemeralError(400, "expire_at 须为 YYYY-MM-DD 日期字符串或时间戳")
    if isinstance(raw, (int, float)):
        x = float(raw)
        if not math.isfinite(x) or x <= 0 or x >= 4102444800:
            raise EphemeralError(400, "expire_at 时间戳超出有效范围")
        return time.strftime("%Y-%m-%d", time.localtime(x))
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        if not DATE_RE.fullmatch(s):
            raise EphemeralError(400, "expire_at 日期格式须为 YYYY-MM-DD")
        try:
            datetime.date.fromisoformat(s)
        except ValueError as e:
            raise EphemeralError(400, f"expire_at 不是有效日期：{s}") from e
        return s
    raise EphemeralError(400, "expire_at 须为 YYYY-MM-DD 日期字符串或时间戳")


def _read_colab_file(user: str) -> dict:
    """按路径与 file_sig 无锁读取 ephemeral/users/<user>.json（返回浅拷贝防调用方原地污染；历史残留 enabled 字段安全忽略）。"""
    if not isinstance(user, str) or not USER_ID_RE.fullmatch(user):
        return _blank_colab()
    p = _user_colab_file(user)
    key = str(p)
    sig = file_sig(p)
    if sig is None:
        with _READ_CACHE_LOCK:
            _COLAB_FILE_CACHE.pop(key, None)
        return _blank_colab()
    with _READ_CACHE_LOCK:
        hit = _COLAB_FILE_CACHE.get(key)
        if hit is not None and hit[0] == sig:
            _COLAB_FILE_CACHE.move_to_end(key)
            return dict(hit[1])
    raw = load_json(p, None)
    if not isinstance(raw, dict):
        return _blank_colab()
    base = _blank_colab()
    for k in ("balance", "rate", "updated", "last_ended_at", "active_at", "over_since"):
        v = raw.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
            base[k] = float(v)
    act = raw.get("active")
    if isinstance(act, int) and not isinstance(act, bool) and act >= 0:
        base["active"] = act
    exp = raw.get("expire_at")
    if isinstance(exp, str) and DATE_RE.fullmatch(exp):
        base["expire_at"] = exp
    sub = raw.get("subscription")
    if isinstance(sub, dict):
        try:
            base["subscription"] = _norm_subscription(sub)
        except EphemeralError:
            base["subscription"] = None
    op = raw.get("over_project")
    if isinstance(op, str) and PJ.ID_RE.fullmatch(op):
        base["over_project"] = op
    base["ledger"] = _norm_ledger(raw.get("ledger"))
    dr = raw.get("drive")
    try:
        base["drive"] = _norm_drive(dr, at=dr.get("at"), keep_history=True) if isinstance(dr, dict) else None
    except EphemeralError:
        base["drive"] = None
    if file_sig(p) == sig:
        with _READ_CACHE_LOCK:
            _COLAB_FILE_CACHE[key] = (sig, base)
            _COLAB_FILE_CACHE.move_to_end(key)
            while len(_COLAB_FILE_CACHE) > 128:
                _COLAB_FILE_CACHE.popitem(last=False)
    return dict(base)


def _record_colab_ended_unlocked(rec: dict, ended_at: float) -> None:
    """在写锁内把已结束 Colab 实例的最大结束时间戳单调持久化到归属用户的 ephemeral/users/<user>.json（不改动 balance/rate/active）。"""
    if not _is_colab_rec(rec) or not isinstance(ended_at, (int, float)) or isinstance(ended_at, bool):
        return
    et = round(float(ended_at), 3)
    if not math.isfinite(et) or et <= 0:
        return
    pid = rec.get("project")
    if not pid:
        return
    from . import users as U
    cands: list[str] = []
    owner = U.owner_of(pid)
    if owner:
        cands.append(owner)
    pushed_by = rec.get("pushed_by")
    if isinstance(pushed_by, str) and pushed_by:
        cands.append(pushed_by)
    ud = _user_colab_dir()
    if ud.is_dir():
        for uf in ud.glob("*.json"):
            cands.append(uf.stem)
    seen: set[str] = set()
    targets: list[str] = []
    for cand in cands:
        acc = U.account(cand)
        if acc is None or acc["name"] in seen:
            continue
        seen.add(acc["name"])
        if _belongs_to_user(rec, acc):
            targets.append(acc["name"])
    for u in targets:
        if not isinstance(u, str) or not USER_ID_RE.fullmatch(u):
            continue
        p = _user_colab_file(u)
        cur = _read_colab_file(u)
        prev = cur.get("last_ended_at")
        if prev is not None and prev >= et:
            continue
        cur["last_ended_at"] = et
        p.parent.mkdir(parents=True, exist_ok=True)
        save_json(p, cur)


def _user_colab_hosts_info(user: str) -> tuple[bool, float | None, int]:
    """无锁扫描缓存中的临时主机记录，返回 (是否存在归属该用户的 Colab 实例, 已结束 Colab 实例的最大结束时间戳, 在线 Colab 实例数)。"""
    from . import users as U

    acc = U.account(user)
    if acc is None:
        return False, None, 0
    has_host = False
    max_ended: float | None = None
    live_n = 0
    for rec in _load_all_cached():
        if _is_colab_rec(rec) and _belongs_to_user(rec, acc):
            has_host = True
            if rec.get("state") == "online":
                live_n += 1
            else:
                end_t = rec.get("down_at") or rec.get("last_seen")
                if isinstance(end_t, (int, float)) and not isinstance(end_t, bool) and math.isfinite(float(end_t)) and float(end_t) > 0:
                    val = float(end_t)
                    if max_ended is None or val > max_ended:
                        max_ended = val
    return has_host, max_ended, live_n


def _user_used_colab_usage(user: str) -> bool:
    """无锁经 SQLite usage 复合索引检查是否存在归属该用户的 Colab 用量历史（全程无 flock，#511）。"""
    from . import users as U

    acc = U.account(user)
    if acc is None:
        return False
    is_admin = acc.get("role") == "admin"
    me = acc["name"]
    for pid in DB.colab_usage_projects(EPHEMERAL_QUEUE):
        owner = U.owner_of(pid)
        if owner == me or (owner is None and is_admin):
            return True
    return False


def colab_sync_stale(d: dict, live_n: int, t: float) -> dict | None:
    """个人 Colab 同步快照过时判定（唯一实现，#520、#676；页面 common.js colabSyncStale 只读这里算出的 sync_stale 拼文案）：
    只在快照记着非零速率或活跃数时判（已归零的静止快照不标过时）：
    - 条件 A（释机后未同步，reason="ended"）：本人在线 Colab 实例数为 0，且本人 Colab 实例最大结束时刻晚于上次同步；
    - 条件 B（时间兜底，reason="age"）：距上次同步已满 COLAB_SYNC_STALE_S。
    返回 {reason, age_s} 或 None。"""
    upd = d.get("updated")
    if upd is None or upd <= 0:
        return None
    if not ((d.get("rate") or 0) > 0 or (d.get("active") or 0) > 0):
        return None
    age = max(0.0, t - upd)
    if live_n == 0 and (d.get("last_ended_at") or 0) > upd:
        reason = "ended"
    elif age >= COLAB_SYNC_STALE_S:
        reason = "age"
    else:
        return None
    return {"reason": reason, "age_s": round(age)}


def _colab_with_context(user: str, t: float | None = None, *, keep_ledger: bool = False) -> tuple[dict, bool]:
    """get_colab() 与 colab_view() 共用的无锁只读内部实现（#520）：
    合并落盘与现存已结束 Colab 实例的最大结束时间戳，派生只读 last_ended_at（绝不覆写 rate/active），
    并按此刻派生只读 sync_stale（colab_sync_stale，#676）。keep_ledger：留着原始批次账（colab_budget 要按同步时刻推续航），对外的视图不带。"""
    if not isinstance(user, str) or not USER_ID_RE.fullmatch(user):
        return dict(_blank_colab(), sync_stale=None), False
    d = _read_colab_file(user)
    has_host, rec_ended, live_n = _user_colab_hosts_info(user)
    stored_end = d.get("last_ended_at")
    if rec_ended is not None:
        d["last_ended_at"] = round(max(stored_end, rec_ended), 3) if stored_end is not None else round(rec_ended, 3)
    t = time.time() if t is None else t
    d["sync_stale"] = colab_sync_stale(d, live_n, t)
    lots = colab_lots(d, t)                       # 批次账只给派生视图（#700）：各批、最近到期的一批、记账前余额还剩没剩
    d["lots"] = lots
    d["next_lot"] = next((x for x in lots if x["exp"] is not None), None)
    d["pre_open"] = any(x["pre"] for x in lots) or (not lots and not d.get("subscription"))
    if not keep_ledger:
        d.pop("ledger", None)
    return d, has_host


def get_colab(user: str) -> dict:
    """读取指定登录用户的个人 Colab 状态（ephemeral/users/<user>.json）并派生只读 last_ended_at；绝不写入 hosts.toml，全程无 flock。"""
    return _colab_with_context(user)[0]


def colab_sig(user: str) -> tuple:
    """个人 colab_view(user) 依赖状态与 SQLite usage 版本号的轻量签名（零 flock，供 /overview.json 响应缓存键精确失效，#511）。"""
    if not isinstance(user, str) or not USER_ID_RE.fullmatch(user):
        return ("invalid",)
    uf_sig = file_sig(_user_colab_file(user))
    ep_sig = _load_all_cached_with_sig()[0]
    if uf_sig is not None and _has_colab_data(_read_colab_file(user)):
        return ("file", uf_sig, ep_sig)
    return ("hosts", uf_sig, ep_sig, DB.usage_sig())


def colab_view(user: str) -> dict | None:
    """供 users.view 注入快照的个人 my_colab 字段：仅本人可见。
    自动判断该用户是否使用过 Colab（存在已保存的有效个人数据，或存在归属该用户的 Colab 临时主机/用量历史）；
    从未用过 Colab 的用户返回 None（总览自动隐藏）。"""
    d, has_host = _colab_with_context(user)
    if _has_colab_data(d) or has_host or _user_used_colab_usage(user):
        return d
    return None


def spec_cu_rates(t: float, days: int = SPEC_RATE_DAYS) -> dict[str, float]:
    """各规格最近观测到的 CU/hr（colab_budget 估排队任务用，#700）：最近 days 天 usage 里带 cu_rate 的 Colab 行，同规格取结束最晚的那条。
    只是 Google 的计价，不带项目与人，所以不按看的人筛。"""
    best: dict[str, tuple[float, float]] = {}
    for _hid, r in DB.query_usage(ephemeral_only=True, ephemeral_queue=EPHEMERAL_QUEUE, since_t=t - days * 86400):
        rate, e = _valid_cu_rate(r.get("cu_rate")), r.get("t")
        if not rate or isinstance(e, bool) or not isinstance(e, (int, float)):
            continue
        mem = r.get("mem_gb")
        sp = spec_of(r.get("accel"), mem if isinstance(mem, (int, float)) and not isinstance(mem, bool) else None)
        if sp not in best or e >= best[sp][0]:
            best[sp] = (float(e), rate)
    return {sp: v[1] for sp, v in best.items()}


def _day_end(date_s) -> float | None:
    """YYYY-MM-DD 当天本地 23:59:59 的时刻（到期日当天还能用，与页面 colabExpireInfo 同口径）。"""
    try:
        d = datetime.datetime.strptime(str(date_s), "%Y-%m-%d")
    except ValueError:
        return None
    return d.replace(hour=23, minute=59, second=59).timestamp()


def _burn_until(lots: list[dict], rate: float | None, upd: float | None) -> tuple[float | None, float]:
    """按当前速率从同步时刻起逐批用（先用最早的一批），到期还没用完的那部分作废（#700）：返回 (用完的时刻, 作废的 CU)；没在计费为 (None, 0)。
    lots 要是同步那一刻的各批（colab_lots(d, upd)）：同步后才到期的那批在到期前照样撑着，不能先按此刻滤掉再从同步时刻算。"""
    if not rate or not upd:
        return None, 0.0
    cur, waste = upd, 0.0
    for x in lots:
        end = cur + x["cu"] / rate * 3600
        if x["exp"] is not None and end > x["exp"]:
            waste += (end - max(cur, x["exp"])) / 3600 * rate if cur < x["exp"] else x["cu"]
            end = max(cur, x["exp"])
        cur = end
    return cur, round(waste, 1)


def colab_budget(pid: str, snap: dict, t: float, *, rates: bool = True) -> dict | None:
    """项目主人的 Colab 额度对本项目意味着什么（唯一实现，#700；labmon status 的「Colab 额度」段与 colab_budget 告警共用）。
    只在项目有主人、本项目用过 Colab（快照里有 Colab 临时主机，或 usage 里有本项目的 Colab 行）时返回，否则 None。数据全来自个人摘要
    （_colab_with_context，本机 labmon colab sync 推来）与项目快照，不另存：
    - until / waste：按当前速率从同步时刻起逐批用完的时刻与到期作废的 CU（_burn_until，批次账 colab_lots）；没在计费为 None；
    - next_lot：最近到期的一批 {cu, exp, exp_date, pre}；pre_open：账里还有来源不明的记账前余额；
    - run_end：本项目在线 Colab 实例上在跑任务的最晚预计结束（没估时的不算）；
    - queued_cu / queued_n / queued_unknown：排队的 Colab 任务要多花的 CU：按整台计费，每台取 worker 推演里排队任务的预计结束时间
      排队的最晚结束减去在跑的最晚结束（不早于此刻），乘 CU/hr；CU/hr 先取所在实例的 cu_rate，没有取同规格最近观测
      （spec_cu_rates，rates=False 时不查）；推演不出或没速率的列进 queued_unknown，不猜；
    - short / low：此刻本项目有在线 Colab 实例、速率 > 0、摘要没过时（colab_sync_stale）时，续航早于 run_end / 余额低于 COLAB_LOW_CU。"""
    from . import users as U

    owner = U.owner_of(pid)
    acc = U.account(owner) if owner else None
    if acc is None:
        return None
    hosts = {h["id"]: h for h in snap.get("hosts") or [] if CP.caps_of_entry(h).source == "ephemeral" and _is_colab_rec(h)}
    if not hosts and pid not in DB.colab_usage_projects(EPHEMERAL_QUEUE):
        return None
    d, _ = _colab_with_context(acc["name"], t, keep_ledger=True)
    bal, rate, upd = d.get("balance"), d.get("rate"), d.get("updated")
    until, waste = _burn_until(colab_lots(d, upd) if upd else [], rate, upd)   # 按同步时刻的各批推，展示的 lots 才按此刻滤
    d.pop("ledger", None)
    lane_host = {ln["id"]: ln.get("host") for ln in snap.get("lanes") or []}
    run_end, queued_cu, queued_n, unknown, by_spec = None, 0.0, 0, [], None
    per_host: dict[str, dict] = {}                # 每台：在跑的最晚结束、排队排得出的最晚结束、排不出的
    for j in snap.get("jobs") or []:
        hid = j.get("host") or lane_host.get(j.get("lane"))
        h = hosts.get(hid)
        if h is None or not h.get("ok"):
            continue
        ph = per_host.setdefault(hid, {"run": t, "end": None, "unk": []})
        if j.get("status") == "running":
            if j.get("eta_ts") is not None and j.get("eta_source") != "无估时":
                run_end = max(run_end or 0.0, float(j["eta_ts"]))
                ph["run"] = max(ph["run"], float(j["eta_ts"]))
        elif j.get("status") == "queued":
            queued_n += 1
            if j.get("plan_start_ts") is not None and j.get("eta_ts") is not None:
                ph["end"] = max(ph["end"] or 0.0, float(j["eta_ts"]))
            else:
                ph["unk"].append(j["id"])
    # 按整台计费（cu_rate 是整台每小时）：排队的要多花的是这台在跑的结束之后、到排队的推演最晚结束这段（由统一 worker 推演给出，
    # 几路同时跑不重复计）；推演不出的列进 queued_unknown，不猜
    for hid, ph in per_host.items():
        if ph["end"] is None:
            unknown += ph["unk"]
            continue
        h = hosts[hid]
        r = _valid_cu_rate(h.get("cu_rate"))
        if not r and rates:
            by_spec = spec_cu_rates(t) if by_spec is None else by_spec
            r = by_spec.get(h.get("spec") or spec_of(h.get("accel")))
        if r:
            queued_cu += max(0.0, ph["end"] - ph["run"]) / 3600 * r
            unknown += ph["unk"]
        else:
            unknown += [j["id"] for j in snap.get("jobs") or [] if j.get("status") == "queued"
                        and (j.get("host") or lane_host.get(j.get("lane"))) == hid]
    watch = bool(rate) and d.get("sync_stale") is None and any(h.get("ok") for h in hosts.values())
    return {
        "user": acc["name"], "balance": bal, "rate": rate, "updated": upd, "sync_stale": d.get("sync_stale"),
        "expire_at": d.get("expire_at"), "subscription": d.get("subscription"),
        "until": until, "waste": waste, "next_lot": d["next_lot"], "pre_open": d["pre_open"],
        "run_end": run_end,
        "queued_n": queued_n, "queued_cu": round(queued_cu, 1), "queued_unknown": unknown,
        "short": watch and run_end is not None and until is not None and until < run_end,
        "low": watch and bal is not None and bal < COLAB_LOW_CU,
        "drive": d.get("drive"),
    }


def colab_budget_text(b: dict, t: float) -> str:
    """colab_budget 的一句话：余额与同步时刻、速率、按速率约还能撑多久（status 与告警共用，#700）。"""
    if b.get("balance") is None:
        return "还没同步过余额（本机跑 labmon colab sync）"
    upd = b.get("updated")
    s = f"剩 {b['balance']:g} CU" + (f"（{fmt_time(upd)} 同步，{fmt_dur(max(0.0, t - upd))}前）" if upd else "")
    s += f"，速率 {b['rate']:g} CU/hr" if b.get("rate") else "，此刻没在计费"
    if b.get("until") is not None:
        left = b["until"] - t
        s += f"，约还能撑 {fmt_dur(left)}（到 {fmt_time(b['until'])}）" if left > 0 else "，已经撑不住了"
        if b.get("waste"):
            s += f"，其间约 {b['waste']:g} CU 来不及用就到期"
    nl = b.get("next_lot")
    if nl:
        tag = "（手填）" if nl["pre"] else ""
        approx = "" if nl.get("sub") else "约 "
        s += f"；最近一批{approx}{nl['cu']:g} CU {nl['exp_date']} 到期{tag}"
    return s


def drive_text(dr: dict | None) -> str | None:
    """Drive 额度的一行（labmon status，#700）：总、已用、回收站、剩余与读数时刻；用量到 DRIVE_FULL_PCT 提示回收站占多少。"""
    if not dr or dr.get("total_gb") is None:
        return None
    tot, used, trash, free = dr["total_gb"], dr.get("used_gb"), dr.get("trash_gb"), dr.get("free_gb")
    s = f"Drive（{dr.get('remote') or '?'}）：共 {tot:.1f} GiB" + (f"，已用 {used:.1f}" if used is not None else "") \
        + (f"（其中回收站 {trash:.1f}）" if trash else "") + (f"，剩 {free:.1f} GiB" if free is not None else "") \
        + (f"；{fmt_time(dr['at'])} 读数" if dr.get("at") else "")
    pct = (tot - free) / tot * 100 if tot and free is not None else None
    if pct is not None and pct >= DRIVE_FULL_PCT:
        s += f"；已用 {pct:.0f}%，快满了" + (f"，回收站占 {trash:.1f} GiB（清空可腾出）" if trash else "")
    return s


def _user_online(acc: dict, recs) -> list[dict]:
    """当前账号在线的临时主机记录（唯一实现：save_colab 回的 online_count 与 ephemeral_unmonitored 告警共用，#676）。"""
    return [r for r in recs if r.get("state") == "online" and _belongs_to_user(r, acc)]


def _rec_active_t(rec: dict) -> float:
    """临时主机记录最近一次活动的时刻（最后心跳、离线、开机里取最晚的），挑 ephemeral_unmonitored 挂哪个项目用。"""
    ts = [rec.get(k) for k in ("last_seen", "down_at", "started_at")]
    return max([float(x) for x in ts if isinstance(x, (int, float)) and not isinstance(x, bool)] + [0.0])


def _own_projects(acc: dict) -> list[str]:
    """这人能挂 ephemeral_unmonitored 的项目：名下的、没归档的（管理员含无主项目，与 _belongs_to_user 同口径），按 id 排。"""
    from . import users as U

    return sorted(p for p in PJ.project_ids() if U.owner_of(p) == acc["name"] or (U.owner_of(p) is None and acc.get("role") == "admin"))


def _home_project(acc: dict, recs) -> str | None:
    """ephemeral_unmonitored 挂在这人的哪个项目（#676）：Colab 实例记录里最近活动的那个；没有记录时取名下项目 id 最小的（管理员含无主项目）。
    save_colab 在一段偏高开始时算一次存进 over_project，这段期间不随心跳换项目。"""
    own = _own_projects(acc)
    mine = [r for r in recs if r.get("project") in own and _belongs_to_user(r, acc)]
    if mine:
        return max(mine, key=_rec_active_t)["project"]
    return own[0] if own else None


def unmonitored_colab(pid: str, t: float) -> list[dict]:
    """ephemeral_unmonitored 告警的判定（唯一实现，#676）：项目 pid 的主人（无主项目按各管理员）有没有 Colab 实例在计费却没接上看板。
    对每个账号要同时满足：
    - 至少两次带活跃数的 labmon colab sync 都是活跃数多于在线数：save_colab 记下首次偏高的 over_since 与最近一次带活跃数的 active_at，相隔满 UNMONITORED_GAP_S；
    - 此刻活跃数仍多于看板在线临时主机数（_user_online，补挂上了立刻不报）；
    - 活跃数那次观测没过时（colab_sync_stale 按 active_at 判，只同步了余额、速率不算新观测）；
    - pid 是这段偏高挂靠的项目（over_project；项目归档或换了主人、不再是这人的，按 _home_project 重挑），一人只挂一个项目。
    返回每个成立账号的 {user, active, online, since, updated}，没有就是空表。"""
    from . import users as U

    owner = U.owner_of(pid)
    names = [owner] if owner else U.admins()
    recs = _load_all_cached()
    out: list[dict] = []
    for name in names:
        acc = U.account(name)
        if acc is None:
            continue
        d, _ = _colab_with_context(acc["name"], t)
        since, seen, active = d.get("over_since"), d.get("active_at"), d.get("active")
        if since is None or seen is None or active is None or seen - since < UNMONITORED_GAP_S:
            continue
        if colab_sync_stale(dict(d, updated=seen), _user_colab_hosts_info(acc["name"])[2], t):
            continue
        online = len(_user_online(acc, recs))
        if active <= online:
            continue
        home = d.get("over_project")
        if home not in _own_projects(acc):
            home = _home_project(acc, recs)
        if home == pid:
            out.append({"user": acc["name"], "active": active, "online": online, "since": since, "updated": seen})
    return out


def _belongs_to_user(rec: dict, acc: dict) -> bool:
    """判断临时主机记录是否归属当前账号（按 users.owner_of 判定，绝不跨用户匹配他人项目）。"""
    pid = rec.get("project")
    if not pid:
        return False
    from . import users as U
    owner = U.owner_of(pid)
    me = acc["name"]
    if owner is not None:
        return owner == me
    # owner 为 None 表示归管理员的无主项目：仅管理员本人（pushed_by 为本人或未记录）匹配
    if acc.get("role") != "admin":
        return False
    pushed_by = rec.get("pushed_by")
    return pushed_by is None or pushed_by.lower() == me.lower()


def save_colab(user: str, body: dict, *, t: float | None = None, wake: list[str] | None = None) -> dict:
    """增量保存指定登录用户的个人 Colab 状态（走主备租约，存 ephemeral/users/<user>.json）。

    当本次同步携带 active == 1 且正数 rate > 0，且当前用户所属项目下恰好仅有 1 台在线（未释放、未超时）
    临时主机且其 cu_rate 为 None 时，自动将该实测 rate 回填为该实例的 cu_rate（不覆盖已有显式 cu_rate）。
    本次同步带 active 时顺带记 active_at（这次观测的时刻）与 over_since / over_project（#676）：活跃数多于在线数且还没记就记下这次时刻与挂靠项目，
    不多了清空；ephemeral_unmonitored 据此判“连续两次”。wake：要立刻重采的项目（回填了 cu_rate 的、偏高挂靠的），调用方唤醒。
    返回值附带只读字段 online_count（当前用户在线临时主机数，不落盘）。
    """
    LS.need("保存个人 Colab 状态")
    t = time.time() if t is None else float(t)
    if not isinstance(body, dict):
        raise EphemeralError(400, "请求体须为 JSON 对象")
    p = _user_colab_file(user)

    with _locked():
        cur = _read_colab_file(user)
        prev_rate = cur.get("rate")
        usage_touched = False
        if "balance" in body:
            v = _num(body["balance"], "balance", lo=0.0, hi=1_000_000.0)
            cur["balance"] = round(v, 2) if v is not None else None
            if v is not None:
                usage_touched = True
        if "rate" in body:
            v = _num(body["rate"], "rate", lo=0.0, hi=10_000.0)
            cur["rate"] = round(v, 2) if v is not None else None
            if v is not None:
                usage_touched = True
        if "active" in body:
            v = body["active"]
            if v is None:
                cur["active"] = None
            elif isinstance(v, bool) or not isinstance(v, int) or v < 0 or v > 100:
                raise EphemeralError(400, "active 须为 0–100 的整数或 null")
            else:
                cur["active"] = v
                usage_touched = True
        if "expire_at" in body:
            cur["expire_at"] = _norm_expire_at(body["expire_at"])
        if "subscription" in body:
            cur["subscription"] = _norm_subscription(body["subscription"])
        if "drive" in body:                       # Drive 额度与脱敏占用分布（rclone，#700、#712）：自带时刻，不动 updated
            prev_dr = cur.get("drive")
            dr = _norm_drive(body["drive"], at=t, prev=prev_dr)
            if dr is not None:
                same_remote = isinstance(prev_dr, dict) and prev_dr.get("remote") == dr.get("remote")
                prev_hist = _norm_drive_history(prev_dr.get("history")) if same_remote else []
                dr["history"] = _append_drive_history(prev_hist, dr, t)
            cur["drive"] = dr
        if "updated" in body:
            v = _num(body["updated"], "updated", lo=0.0)
            cur["updated"] = round(min(v, t + 60.0), 3) if v is not None else None
        elif usage_touched:
            cur["updated"] = round(t, 3)
        if "balance" in body and cur["balance"] is not None:    # CU 批次账（#700）：每次带余额的同步记一笔
            cur["ledger"] = _ledger_apply(cur.get("ledger"), cur["balance"], cur["rate"], prev_rate, cur["updated"] or round(t, 3))

        from . import users as U
        acc = U.account(user)
        mine_online: list[dict] = []
        if acc is not None:
            recs = _expire_unlocked(t)
            mine_online = _user_online(acc, recs)
        if "active" in body:
            seen = cur["updated"] or round(t, 3)
            cur["active_at"] = seen
            prev_home = cur.get("over_project")
            if acc is not None and cur["active"] is not None and cur["active"] > len(mine_online):
                if cur.get("over_since") is None or prev_home not in _own_projects(acc):
                    cur["over_since"] = cur.get("over_since") or seen
                    cur["over_project"] = _home_project(acc, recs)
            else:
                cur["over_since"] = cur["over_project"] = None
            if wake is not None:
                wake.extend(x for x in {prev_home, cur["over_project"]} if x)

        p.parent.mkdir(parents=True, exist_ok=True)
        save_json(p, cur)

        if acc is not None:
            if "active" in body and "rate" in body and cur["active"] == 1 and cur["rate"] is not None and cur["rate"] > 0:
                if len(mine_online) == 1 and mine_online[0].get("cu_rate") is None:
                    rec = dict(mine_online[0], cu_rate=cur["rate"])
                    save_json(_file(rec["host_id"]), rec)
                    if wake is not None and rec.get("project"):
                        wake.append(rec["project"])
    res = get_colab(user)
    res["online_count"] = len(mine_online)
    return res


def remove_user_colab(user: str) -> None:
    """删除账号时清理其个人 Colab 状态文件。"""
    if not isinstance(user, str) or not USER_ID_RE.fullmatch(user):
        return
    with _locked():
        p = _user_colab_file(user)
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass


def owner_project(hid: str) -> str | None:
    """读取已落盘临时主机所属的项目 id（供路由层权限校验使用）；不存在或标识非法时返回 None。"""
    if not isinstance(hid, str) or not HOST_ID_RE.fullmatch(hid):
        return None
    rec = load_json(_file(hid), None)
    if isinstance(rec, dict) and isinstance(rec.get("project"), str):
        return rec["project"]
    return None


def request_stop(hid: str, *, who: str, t: float | None = None) -> dict:
    """下发临时主机单向远程安全停止指令（走主备租约，等待下次心跳返回 action='stop' 生效）。"""
    LS.need("远程停止临时主机")
    t = time.time() if t is None else float(t)
    if not isinstance(hid, str) or not HOST_ID_RE.fullmatch(hid):
        raise EphemeralError(400, f"临时主机标识 {hid!r} 不合法")
    with _locked():
        recs = _expire_unlocked(t)
        rec = next((r for r in recs if r["host_id"] == hid), None)
        if rec is None:
            raise EphemeralError(404, f"找不到临时主机 {hid}")
        if rec.get("state") != "online":
            st_s = "已释放" if rec.get("released") else "已离线"
            raise EphemeralError(409, f"临时主机 {hid} 当前{st_s}，无需停止")
        already = bool(rec.get("want_stop"))
        if not already:
            rec = dict(rec)
            rec["want_stop"] = True
            rec["stop_by"] = who
            rec["stop_at"] = round(t, 3)
            save_json(_file(hid), rec)
            log_events([{
                "kind": "stop",
                "host": hid,
                "project": rec["project"],
                "who": who,
                "msg": f"{who} 下发临时主机 {rec.get('label') or hid} 远程停止指令（{'即时唤醒 Agent 通道' if _is_agent_rec(rec) else '等待下次心跳生效'}）",
            }], t)
        is_ag = _is_agent_rec(rec)
        if is_ag:
            from . import agent as AG
            AG.signal_ephemeral_stop(hid)
    return {
        "ok": True,
        "host_id": hid,
        "project": rec["project"],
        "want_stop": True,
        "stop_by": rec.get("stop_by"),
        "stop_at": rec.get("stop_at"),
        "msg": (
            "已下发停止指令并唤醒临时 Agent，将立即触发优雅终止并尝试释放实例"
            if is_ag
            else "已下发停止指令，将在下次心跳（≤30s）触发优雅终止并尝试释放实例"
        ),
    }


def cleanup(
    host_id: str | None = None,
    *,
    project: str | None = None,
    who: str,
    who_role: str = "member",
    owned_projects: set[str] | None = None,
    t: float | None = None,
) -> dict:
    """清理已结束（已释放或已离线）的临时主机记录（走主备租约，活跃在线实例拦截不删，保留 usage.jsonl）。"""
    LS.need("清理临时主机记录")
    t = time.time() if t is None else float(t)
    hid = _clean_text(host_id, "host_id", 64, required=True) if host_id is not None else None
    if hid is not None and not HOST_ID_RE.fullmatch(hid):
        raise EphemeralError(400, f"临时主机标识 {hid!r} 不合法")
    pid = _clean_text(project, "project", 64, required=True) if project is not None else None

    with _locked():
        recs = _expire_unlocked(t)
        if hid is not None:
            rec = next((r for r in recs if r["host_id"] == hid), None)
            if rec is None or (pid is not None and rec.get("project") != pid):
                raise EphemeralError(404, f"找不到临时主机 {hid}")
            if owned_projects is not None:
                if rec.get("project") not in owned_projects:
                    raise EphemeralError(403, f"无权清理项目 {rec.get('project')} 的临时主机 {hid}")
            elif who_role != "admin":
                raise EphemeralError(403, f"无权清理项目 {rec.get('project')} 的临时主机 {hid}")
            if rec.get("state") == "online":
                raise EphemeralError(409, f"临时主机 {hid} 当前仍在线，请先停止或等待释放后再清理")
            end_t = float(rec.get("down_at") or rec.get("last_seen") or t)
            _record_colab_ended_unlocked(rec, end_t)
            _unlink_ephemeral_state(hid)
            label = rec.get("label") or hid
            log_events([{
                "kind": "end",
                "host": hid,
                "project": rec["project"],
                "who": who,
                "msg": f"{who} 清理已结束临时主机 {label}（{hid}）的看板记录（保留用量历史）",
            }], t)
            return {
                "ok": True,
                "removed": [hid],
                "projects": [rec["project"]],
                "skipped_online": [],
                "msg": f"已清理临时主机 {label}（保留用量历史）",
            }

        removed: list[str] = []
        affected: set[str] = set()
        skipped_online: list[str] = []
        events: list[dict] = []
        for rec in recs:
            rpid = rec.get("project")
            if pid is not None and rpid != pid:
                continue
            if owned_projects is not None:
                if rpid not in owned_projects:
                    continue
            elif who_role != "admin":
                continue
            rhid = rec["host_id"]
            if rec.get("state") == "online":
                skipped_online.append(rhid)
                continue
            end_t = float(rec.get("down_at") or rec.get("last_seen") or t)
            _record_colab_ended_unlocked(rec, end_t)
            _unlink_ephemeral_state(rhid)
            removed.append(rhid)
            if rpid:
                affected.add(rpid)
            label = rec.get("label") or rhid
            events.append({
                "kind": "end",
                "host": rhid,
                "project": rpid,
                "who": who,
                "msg": f"{who} 清理已结束临时主机 {label}（{rhid}）的看板记录（保留用量历史）",
            })
        if events:
            log_events(events, t)
    if removed:
        msg = f"已清理 {len(removed)} 台已结束临时主机（保留用量历史）"
        if skipped_online:
            msg += f"，已跳过 {len(skipped_online)} 台在线实例"
    elif skipped_online:
        msg = f"没有可清理的已结束临时主机（{len(skipped_online)} 台仍在线，已跳过）"
    else:
        msg = "没有可清理的已结束临时主机记录"
    return {
        "ok": True,
        "removed": removed,
        "projects": sorted(affected),
        "skipped_online": skipped_online,
        "msg": msg,
    }


_ANSI_RE = re.compile(r"\x1b(?:\[[0-9;?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\))")
_COLAB_BALANCE_RE = re.compile(r"(?:current\s+)?balance(?:\s*\([^)]*\))?\s*[:=]?\s*~?\s*([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
_COLAB_RATE_RE = re.compile(
    r"(?:(?:usage|consumption|burn|compute|current)\s+rate(?:\s*\([^)]*\))?\s*[:=]?"
    r"|\brate(?:\s*\([^)]*\))?\s*[:=])\s*~?\s*([0-9]+(?:\.[0-9]+)?)",
    re.IGNORECASE,
)
_COLAB_RATE_UNIT_RE = re.compile(r"([0-9]+(?:\.[0-9]+)?)\s*(?:compute\s+units?|cu)\s*/\s*(?:hr|hour|h)\b", re.IGNORECASE)
_COLAB_ACTIVE_RE = re.compile(r"active\s+assignments(?:\s*\([^)]*\))?\s*[:=]?\s*([0-9]+)", re.IGNORECASE)
_COLAB_AUTH_ERR_RE = re.compile(
    r"not\s+logged\s+in|login\s+required|please\s+run\s+.*colab\s+login|oauth|unauthorized|unauthenticated|no\s+credentials|credentials\s+not\s+found|invalid_grant",
    re.IGNORECASE,
)


def find_colab_bin(explicit: str | None = None) -> str:
    """按 --colab-bin → PATH 中的 colab → ~/.local/bin/colab 顺序查找 google-colab-cli 可执行文件。"""
    if explicit:
        p = Path(explicit).expanduser()
        if p.is_file() and os.access(p, os.X_OK):
            return str(p)
        resolved = shutil.which(explicit)
        if resolved:
            return resolved
        raise FileNotFoundError(f"指定的 colab 可执行文件不存在或不可执行：{explicit}")
    found = shutil.which("colab")
    if found:
        return found
    local_bin = Path("~/.local/bin/colab").expanduser()
    if local_bin.is_file() and os.access(local_bin, os.X_OK):
        return str(local_bin)
    raise FileNotFoundError(
        "未找到 google-colab-cli（colab 命令）。请在本机安装并登录：\n"
        "  pip install google-colab-cli   # 或 pipx install google-colab-cli\n"
        "  colab login\n"
        "若已安装在其他路径，可用 --colab-bin /path/to/colab 指定。"
    )


def parse_colab_usage(text: str) -> dict:
    """解析 `colab usage` 输出中的 Current balance、Usage rate、Active assignments（先剥离 ANSI 转义码）。"""
    clean = _ANSI_RE.sub("", text or "")
    out: dict = {}
    m = _COLAB_BALANCE_RE.search(clean)
    if m:
        out["balance"] = round(float(m.group(1)), 2)
    m = _COLAB_RATE_RE.search(clean) or _COLAB_RATE_UNIT_RE.search(clean)
    if m:
        out["rate"] = round(float(m.group(1)), 2)
    m = _COLAB_ACTIVE_RE.search(clean)
    if m:
        out["active"] = int(m.group(1))
    return out


_RCLONE_ENV_LINE_RE = re.compile(r"^\s*(?:export\s+)?(RCLONE_CONFIG_[A-Za-z0-9_]+)\s*=\s*(.*)$")
_RCLONE_TYPE_KEY_RE = re.compile(r"^RCLONE_CONFIG_([A-Za-z0-9_]+)_TYPE$")


def _rclone_env_path() -> Path:
    """本机 rclone Drive env 凭据文件路径（#712；遵循 skills/lab-experiments/colab.md 约定，LABMON_RCLONE_ENV 可覆盖）。"""
    return Path(os.environ.get("LABMON_RCLONE_ENV") or "~/.config/labmon/rclone-gdrive.env").expanduser()


def _parse_env_val(raw: str) -> str:
    """解析单行 .env 赋值右侧值（支持单引号、双引号与无引号值，剥离行尾注释）。"""
    s = raw.strip()
    if not s:
        return ""
    if s[0] == "'":
        end = s.find("'", 1)
        return s[1:end] if end != -1 else s[1:]
    if s[0] == '"':
        out: list[str] = []
        i = 1
        while i < len(s):
            ch = s[i]
            if ch == "\\" and i + 1 < len(s):
                nxt = s[i + 1]
                out.append({'"': '"', "\\": "\\", "n": "\n", "t": "\t"}.get(nxt, "\\" + nxt))
                i += 2
                continue
            if ch == '"':
                break
            out.append(ch)
            i += 1
        return "".join(out)
    # 无引号值：剥离空白后的 # 注释
    for i, ch in enumerate(s):
        if ch == "#" and (i == 0 or s[i - 1].isspace()):
            return s[:i].rstrip()
    return s


def _load_rclone_env(path: Path | None = None) -> dict[str, str]:
    """只读解析 ~/.config/labmon/rclone-gdrive.env 中的 RCLONE_CONFIG_* 键（唯一实现，#712）。
    绝不修改 os.environ、绝不打印或落盘凭据原文，文件不存在或不可读时返回空字典；
    设了 LABMON_NO_KEYCHAIN 且未指定 path/LABMON_RCLONE_ENV 时不碰真实凭据文件（与 platform.py 同口径）。"""
    if path is None and os.environ.get("LABMON_NO_KEYCHAIN") and not os.environ.get("LABMON_RCLONE_ENV"):
        return {}
    p = _rclone_env_path() if path is None else Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except OSError:
        return {}
    out: dict[str, str] = {}
    for line in text.splitlines():
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        m = _RCLONE_ENV_LINE_RE.match(line)
        if m:
            out[m.group(1)] = _parse_env_val(m.group(2))
    return out


def _rclone_subprocess_env(env_path: Path | None = None) -> dict[str, str]:
    """构造仅传给本次 rclone 子进程的环境字典（#712）：合并 rclone-gdrive.env 的 RCLONE_CONFIG_*，当前进程已有同名变量优先。"""
    file_vars = _load_rclone_env(env_path)
    proc_env = dict(os.environ)
    for k, v in file_vars.items():
        proc_env.setdefault(k, v)
    return proc_env


def _drive_remotes(exe: str, *, env: dict[str, str] | None = None) -> list[str]:
    """本机 rclone 配置里的 drive 类型远端名（唯一实现，#700、#712）：合并 `rclone listremotes --long` 与子进程 env 中
    `RCLONE_CONFIG_<NAME>_TYPE=drive`（兼容 ~/.config/labmon/rclone-gdrive.env，按小写去重，只读本机配置、不连网）。"""
    out: list[str] = []
    seen: set[str] = set()
    try:
        proc = subprocess.run([exe, "listremotes", "--long"], capture_output=True, text=True, timeout=RCLONE_TIMEOUT_S, env=env)
    except (OSError, subprocess.SubprocessError):
        proc = None
    if proc is not None and proc.returncode == 0:
        for line in (proc.stdout or "").splitlines():
            name, sep, kind = line.partition(":")
            n = name.strip()
            if sep and n and kind.split()[:1] == ["drive"] and n.lower() not in seen:
                seen.add(n.lower())
                out.append(n)
    src_env = os.environ if env is None else env
    for k, v in sorted(src_env.items()):
        m = _RCLONE_TYPE_KEY_RE.fullmatch(k)
        if m and str(v).strip().lower() == "drive":
            n = m.group(1).lower()
            if n not in seen:
                seen.add(n)
                out.append(n)
    return out


def _nonneg_bytes(val) -> int | None:
    """将 rclone 返回的非负字节数字段转为 int；非法、bool 或负数返回 None。"""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    x = float(val)
    if not math.isfinite(x) or x < 0:
        return None
    return int(round(x))


def _drive_cache_file() -> Path:
    """客户端本机 Drive 门控扫描缓存文件（仅存脱敏汇总与门控水位，绝不存原始路径或凭据，#712）。"""
    return state_root() / "colab_drive_cache.json"


def _drive_scan_cool_s() -> float:
    raw = os.environ.get("LABMON_DRIVE_SCAN_COOL_S")
    if raw:
        try:
            v = float(raw)
            if math.isfinite(v) and v >= 0:
                return v
        except ValueError:
            pass
    return float(DRIVE_SCAN_COOL_S)


def _should_scan_drive(
    cache_entry: dict | None,
    live_bytes: int | None,
    *,
    now: float,
    force: bool = False,
    cool_s: float = DRIVE_SCAN_COOL_S,
    delta_bytes: int = DRIVE_SCAN_DELTA_BYTES,
) -> bool:
    """方案 D 门控扫描判定（唯一实现，#712）：
    1. 显式 --scan-drive（force=True）立即触发；
    2. 无 live_bytes 时不自动触发；
    3. 无有效本地缓存时触发首次扫描；
    4. |live - last_live| >= 64 MiB 且距上次扫描满冷却（默认 45 分钟）时触发。"""
    if force:
        return True
    if live_bytes is None:
        return False
    if not isinstance(cache_entry, dict) or not isinstance(cache_entry.get("scan"), dict):
        return True
    last_live = _nonneg_bytes(cache_entry.get("live_bytes"))
    last_at = _fnum(cache_entry.get("scanned_at"))
    if last_live is None or last_at is None:
        return True
    return abs(live_bytes - last_live) >= delta_bytes and (now - last_at) >= cool_s


def aggregate_drive_entries(
    entries: list[dict],
    *,
    scope: str = "full",
    at: float | None = None,
    trashed_bytes: int | None = None,
    live_bytes: int | None = None,
) -> dict:
    """本机内存脱敏聚合 rclone lsjson 条目（唯一实现，#712）：
    - 跳过 IsDir=True 的目录项；Size < 0（Google Docs/Sheets 等原生文档）按 0 计；
    - 严格白名单：仅输出 labmon/projects/<proj>（按体积降序最多 64 项）、共享层 datasets/weights/envs/cache/tmp-transfer、
      other_drive_gb 与 trashed_gb；非 labmon 真实目录名与所有文件名绝不离开本机内存；
    - scope == 'labmon_only' 时，条目路径视为相对 labmon/，other_drive_gb 按 max(0, live - labmon_total) 推算（无 live 则 None）。"""
    if scope not in DRIVE_SCAN_SCOPES:
        raise ValueError(f"非法 scope：{scope!r}")
    proj_b: dict[str, int] = {}
    shared_b: dict[str, int] = {k: 0 for k in DRIVE_SHARED_DIRS}
    other_b = 0
    for item in entries:
        if not isinstance(item, dict) or item.get("IsDir") is True:
            continue
        raw_sz = item.get("Size")
        if isinstance(raw_sz, bool) or not isinstance(raw_sz, (int, float)) or not math.isfinite(float(raw_sz)) or raw_sz < 0:
            sz = 0
        else:
            sz = int(raw_sz)
        raw_path = item.get("Path") if isinstance(item.get("Path"), str) else item.get("Name")
        parts = [p for p in str(raw_path or "").strip("/").split("/") if p]
        if scope == "labmon_only":
            sub = parts
        else:
            if not parts or parts[0] != "labmon":
                other_b += sz
                continue
            sub = parts[1:]
        # 只统计文件（IsDir 已过滤）：labmon/projects/<proj>/<file...> 须至少 3 段，避免 projects/ 下的直接文件名被当成项目名；
        # 共享目录 labmon/<shared>/<file...> 同理须至少 2 段，避免 labmon/ 下同名文件被归入共享目录。
        if len(sub) >= 3 and sub[0] == "projects" and HOST_ID_RE.fullmatch(sub[1]):
            proj_b[sub[1]] = proj_b.get(sub[1], 0) + sz
        elif len(sub) >= 2 and sub[0] in DRIVE_SHARED_SET:
            shared_b[sub[0]] += sz
        elif scope == "full":
            other_b += sz
    # 按体积降序截断项目列表，超上限项目并入 other_drive_gb
    sorted_projs = sorted(proj_b.items(), key=lambda kv: (-kv[1], kv[0]))
    kept_projs = sorted_projs[:DRIVE_PROJECTS_MAX]
    overflow_b = sum(b for _, b in sorted_projs[DRIVE_PROJECTS_MAX:])
    if scope == "labmon_only":
        categorized_b = sum(b for _, b in kept_projs) + sum(shared_b.values())
        other_gb = round(max(0, live_bytes - categorized_b) / GIB, 3) if live_bytes is not None else None
    else:
        other_gb = round((other_b + overflow_b) / GIB, 3)
    return {
        "at": round(time.time() if at is None else float(at), 3),
        "scope": scope,
        "projects": {k: round(b / GIB, 3) for k, b in kept_projs},
        "shared": {k: round(shared_b[k] / GIB, 3) for k in DRIVE_SHARED_DIRS},
        "other_drive_gb": other_gb,
        "trashed_gb": round(trashed_bytes / GIB, 3) if trashed_bytes is not None else None,
    }


def _run_rclone_lsjson(
    exe: str,
    target: str,
    *,
    env: dict[str, str] | None = None,
    timeout: float = DRIVE_SCAN_TIMEOUT_S,
    max_out_bytes: int = DRIVE_SCAN_MAX_OUT_BYTES,
) -> tuple[list[dict] | None, str | None]:
    """执行单次 `rclone lsjson -R --fast-list --no-modtime --no-mimetype <target>`，流式读取 stdout 并在超出
    max_out_bytes 或 timeout 时立即 kill 子进程，防止超大盘打爆客户端内存；返回 (条目列表, 失败原因)。"""
    argv = [exe, "lsjson", "-R", "--fast-list", "--no-modtime", "--no-mimetype", target]
    try:
        proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env)
    except (OSError, subprocess.SubprocessError):
        return None, "exec_error"
    timed_out = False
    too_large = False

    def _on_timeout() -> None:
        nonlocal timed_out
        timed_out = True
        try:
            proc.kill()
        except OSError:
            pass

    timer = threading.Timer(timeout, _on_timeout)
    timer.daemon = True
    timer.start()
    chunks: list[bytes] = []
    total = 0
    try:
        assert proc.stdout is not None
        while True:
            chunk = proc.stdout.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > max_out_bytes:
                too_large = True
                try:
                    proc.kill()
                except OSError:
                    pass
                break
            chunks.append(chunk)
    except OSError:
        if not timed_out and not too_large:
            return None, "exec_error"
    finally:
        timer.cancel()
        try:
            if proc.stdout is not None:
                proc.stdout.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except subprocess.SubprocessError:
                pass
        except subprocess.SubprocessError:
            pass
    if timed_out:
        return None, "timeout"
    if too_large:
        return None, "too_large"
    if proc.returncode != 0:
        return None, "rc"
    try:
        data = json.loads(b"".join(chunks).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, "json_error"
    if not isinstance(data, list):
        return None, "not_list"
    return data, None


def scan_drive_breakdown(
    exe: str,
    remote: str,
    *,
    env: dict[str, str] | None = None,
    at: float | None = None,
    trashed_bytes: int | None = None,
    live_bytes: int | None = None,
    timeout: float = DRIVE_SCAN_TIMEOUT_S,
    max_entries: int = DRIVE_SCAN_MAX_ENTRIES,
    max_out_bytes: int = DRIVE_SCAN_MAX_OUT_BYTES,
    quiet: bool = False,
) -> dict | None:
    """方案 D 门控扫描执行器（唯一实现，#712）：
    全盘 `rclone lsjson -R --fast-list --no-modtime --no-mimetype <remote>:`（独立短超时与流式字节上限）；
    超时、输出超限或条目 > max_entries 时自动降级仅扫 `<remote>:labmon` 并标 scope='labmon_only'；
    失败返回 None，由调用方静默沿用上次缓存。"""
    entries, err = _run_rclone_lsjson(exe, f"{remote}:", env=env, timeout=timeout, max_out_bytes=max_out_bytes)
    if err is None and entries is not None and len(entries) <= max_entries:
        return aggregate_drive_entries(entries, scope="full", at=at, trashed_bytes=trashed_bytes, live_bytes=live_bytes)
    if err in ("timeout", "too_large") or (err is None and entries is not None and len(entries) > max_entries):
        sub_entries, sub_err = _run_rclone_lsjson(exe, f"{remote}:labmon", env=env, timeout=timeout, max_out_bytes=max_out_bytes)
        if sub_err is None and sub_entries is not None and len(sub_entries) <= max_entries:
            return aggregate_drive_entries(sub_entries, scope="labmon_only", at=at, trashed_bytes=trashed_bytes, live_bytes=live_bytes)
        if not quiet:
            print(f"[labmon] rclone lsjson {remote}: 全盘过大/超时且降级扫描 labmon/ 失败，沿用上次缓存", file=sys.stderr)
        return None
    if not quiet:
        print(f"[labmon] rclone lsjson {remote}: 扫描失败，沿用上次缓存", file=sys.stderr)
    return None


def read_drive_quota(
    remote: str | None = None,
    *,
    quiet: bool = False,
    scan: bool = False,
    now: float | None = None,
    cool_s: float | None = None,
    env_path: Path | None = None,
    scan_timeout: float = DRIVE_SCAN_TIMEOUT_S,
    max_entries: int = DRIVE_SCAN_MAX_ENTRIES,
    max_out_bytes: int = DRIVE_SCAN_MAX_OUT_BYTES,
) -> dict | None:
    """本机 rclone 读 Google Drive 账号额度与门控占用分布（唯一实现，#700、#712）：
    1. 兼容 ~/.config/labmon/rclone-gdrive.env（仅传子进程 env，绝不打印/落盘凭据）；
    2. 跑 `rclone about <远端>: --json`，优先读 `trashed`（兼容 `trash`），算 `live = max(0, used - trashed)`；
    3. 仅当无本地缓存、`|live - last_live| >= 64 MiB` 且满冷却（默认 45 分钟）或 `scan=True`（--scan-drive）时，
       触发一次 `rclone lsjson` 并在本机内存脱敏聚合；失败静默沿用缓存，不阻塞主同步流程。"""
    exe = shutil.which("rclone")
    if exe is None:
        if remote and not quiet:
            print("[labmon] 本机没有 rclone，跳过 Drive 额度", file=sys.stderr)
        return None
    proc_env = _rclone_subprocess_env(env_path)
    if remote:
        remote = remote.rstrip(":")
    else:
        names = _drive_remotes(exe, env=proc_env)
        if len(names) > 1 and not quiet:
            print(f"[labmon] 本机配了多个 Drive 远端（{'、'.join(names)}），用 --drive-remote <名> 指定要看哪个；这次跳过 Drive 额度", file=sys.stderr)
        if len(names) != 1:
            return None
        remote = names[0]
    try:
        proc = subprocess.run([exe, "about", f"{remote}:", "--json"], capture_output=True, text=True, timeout=RCLONE_TIMEOUT_S, env=proc_env)
        raw = json.loads(proc.stdout) if proc.returncode == 0 else None
    except (OSError, subprocess.SubprocessError, ValueError):
        raw = None
    total_b = _nonneg_bytes(raw.get("total")) if isinstance(raw, dict) else None
    if not isinstance(raw, dict) or total_b is None:
        if not quiet:
            print(f"[labmon] rclone about {remote}: 没读到 Drive 额度，跳过", file=sys.stderr)
        return None
    used_b = _nonneg_bytes(raw.get("used"))
    trashed_b = _nonneg_bytes(raw.get("trashed"))
    if trashed_b is None:
        trashed_b = _nonneg_bytes(raw.get("trash"))
    free_b = _nonneg_bytes(raw.get("free"))
    live_b = max(0, used_b - (trashed_b or 0)) if used_b is not None else None
    out: dict = {
        "remote": remote,
        "total_gb": round(total_b / GIB, 2),
        "used_gb": round(used_b / GIB, 2) if used_b is not None else None,
        "trash_gb": round(trashed_b / GIB, 2) if trashed_b is not None else None,
        "free_gb": round(free_b / GIB, 2) if free_b is not None else None,
    }

    t = time.time() if now is None else float(now)
    cache_path = _drive_cache_file()
    cache_all = load_json(cache_path, {})
    if not isinstance(cache_all, dict):
        cache_all = {}
    cached_entry = cache_all.get(remote) if isinstance(cache_all.get(remote), dict) else None
    cached_scan: dict | None = None
    if isinstance(cached_entry, dict) and isinstance(cached_entry.get("scan"), dict):
        try:
            cached_scan = _norm_drive_scan(cached_entry["scan"])
        except EphemeralError:
            cached_entry = None
    eff_cool = _drive_scan_cool_s() if cool_s is None else float(cool_s)
    scan_res: dict | None = None
    if _should_scan_drive(cached_entry, live_b, now=t, force=scan, cool_s=eff_cool):
        scan_res = scan_drive_breakdown(
            exe, remote, env=proc_env, at=t, trashed_bytes=trashed_b, live_bytes=live_b,
            timeout=scan_timeout, max_entries=max_entries, max_out_bytes=max_out_bytes, quiet=quiet,
        )
        if scan_res is not None:
            cache_all[remote] = {
                "live_bytes": live_b,
                "scanned_at": round(t, 3),
                "scan": scan_res,
            }
            try:
                cache_path.parent.mkdir(parents=True, exist_ok=True)
                save_json(cache_path, cache_all)
            except OSError:
                pass
    if scan_res is None and cached_scan is not None:
        scan_res = dict(cached_scan)
        if trashed_b is not None:
            scan_res["trashed_gb"] = round(trashed_b / GIB, 3)
    if scan_res is not None:
        out["scan"] = scan_res
    return out


def drive_cleanup_cli(
    *,
    drive_remote: str | None = None,
    colab_bin: str | None = None,
    env_path: Path | None = None,
    timeout: float = RCLONE_CLEANUP_TIMEOUT_S,
) -> int:
    """本机 CLI `labmon colab drive-cleanup`（#768）：复用 `_rclone_subprocess_env()` 与 `_drive_remotes()`，
    在本机执行 `rclone cleanup <remote>:` 清空 Google Drive 回收站，成功后自动调用 `sync_colab_usage()` 刷新看板额度。
    全程纯本机执行，绝不上传 Google/rclone 凭据，且严格保持当前终端环境变量优先于 `~/.config/labmon/rclone-gdrive.env`。"""
    exe = shutil.which("rclone")
    if exe is None:
        print("[labmon] 本机未找到 rclone，请先安装并配置 rclone 后重试。", file=sys.stderr)
        return 3
    proc_env = _rclone_subprocess_env(env_path)
    if drive_remote is not None:
        remote = str(drive_remote).strip().rstrip(":")
        if not _DRIVE_REMOTE_RE.match(remote):
            print(f"[labmon] Drive 远端名不合法：{drive_remote!r}（仅允许字母、数字、点、下划线与连字符，且不能以连字符开头）", file=sys.stderr)
            return 2
    else:
        names = _drive_remotes(exe, env=proc_env)
        if not names:
            print("[labmon] 本机未找到 Drive 类型的 rclone 远端（请先配置 rclone 或 ~/.config/labmon/rclone-gdrive.env）。", file=sys.stderr)
            return 3
        if len(names) > 1:
            print(f"[labmon] 本机配了多个 Drive 远端（{'、'.join(names)}），请用 --drive-remote <名> 指定要清理哪个。", file=sys.stderr)
            return 2
        remote = names[0]
        if not _DRIVE_REMOTE_RE.match(remote):
            print(f"[labmon] 发现的 Drive 远端名不合法：{remote!r}", file=sys.stderr)
            return 2
    try:
        proc = subprocess.run([exe, "cleanup", f"{remote}:"], capture_output=True, text=True, timeout=timeout, env=proc_env)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"[labmon] 执行 `rclone cleanup {remote}:` 失败：{e}", file=sys.stderr)
        return 3
    if proc.returncode != 0:
        detail = _ANSI_RE.sub("", "\n".join(x for x in (proc.stderr, proc.stdout) if x)).strip()
        print(f"[labmon] `rclone cleanup {remote}:` 失败（退出码 {proc.returncode}）：{detail[:300] or '无输出'}", file=sys.stderr)
        return 3
    print(f"[labmon] 已清空 Google Drive 回收站（远端 {remote}:），正在同步最新额度…")
    return sync_colab_usage(colab_bin=colab_bin, drive_remote=remote)


def colab_subscription_cli(
    *,
    grant_day: int | None = None,
    monthly_cu: float | None = None,
    start_date: str | None = None,
    clear: bool = False,
) -> int:
    """本机 CLI `labmon colab subscription`：查看、设置或清除个人 Colab 月度订阅参数（#742）。"""
    from . import client

    try:
        if clear:
            resp = client.call("POST", "/api/ephemeral/colab", {"subscription": None})
            print("[labmon] 已清除个人 Colab 月度订阅配置，已回退原批次账/手动到期日模式。")
            return 0
        if grant_day is not None or monthly_cu is not None or start_date is not None:
            if grant_day is None or monthly_cu is None:
                print("[labmon] 设置订阅须同时提供 --grant-day（1–31）与 --monthly-cu（>0）。", file=sys.stderr)
                return 2
            sub = _norm_subscription({"grant_day": grant_day, "monthly_cu": monthly_cu, "start_date": start_date})
            resp = client.call("POST", "/api/ephemeral/colab", {"subscription": sub})
            c = resp.get("colab") if isinstance(resp, dict) else {}
        else:
            c = client.call("GET", "/api/ephemeral/colab")
    except EphemeralError as e:
        print(f"[labmon] 参数错误：{e.msg}", file=sys.stderr)
        return 2
    except Exception as e:
        print(f"[labmon] 请求看板失败：{e}", file=sys.stderr)
        return 3

    sub = c.get("subscription") if isinstance(c, dict) else None
    if sub:
        sd = f"，首期 {sub['start_date']}" if sub.get("start_date") else ""
        print(f"[labmon] 当前 Colab 月度订阅：每月 {sub['grant_day']} 日发放 {sub['monthly_cu']:g} CU{sd}")
    else:
        print("[labmon] 当前未配置 Colab 月度订阅（可用 --grant-day <1-31> --monthly-cu <CU> [--start-date YYYY-MM-DD] 设置）。")
    lots = (c.get("lots") or []) if isinstance(c, dict) else []
    for x in lots:
        gd = f"{x['grant_date']} 发放 · " if x.get("grant_date") else ""
        exp = f"{x['exp_date']} 到期" if x.get("exp_date") else "到期日未填"
        tag = "（订阅）" if x.get("sub") else ("（额外/记账前）" if x.get("pre") else "（批次账）")
        print(f"  - {gd}{x['cu']:g} CU · {exp}{tag}")
    return 0


def sync_colab_usage(*, colab_bin: str | None = None, dry_run: bool = False, after_stop: bool = False,
                     drive_remote: str | None = None, quiet_drive: bool = False, scan_drive: bool = False) -> int:
    """本机 CLI `labmon colab sync`：调用 `colab usage` 并推送个人 CU 摘要到看板（绝不上传 Google 凭据）。
    本机 rclone 配了 Drive 远端时顺带推 Drive 额度（read_drive_quota，#700；drive_remote 指定远端，quiet_drive 不打 Drive 的提示）。
    活跃数多于看板在线数时提示：平时提示用 `labmon colab launch … attach` 补挂监控；after_stop（`labmon colab stop` 收尾，#675）提示逐个停掉多出来的。"""
    from . import client

    try:
        exe = find_colab_bin(colab_bin)
    except FileNotFoundError as e:
        print(f"[labmon] {e}", file=sys.stderr)
        return 3
    try:
        proc = subprocess.run([exe, "usage"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError) as e:
        print(f"[labmon] 执行 `{exe} usage` 失败：{e}", file=sys.stderr)
        return 3
    combined = "\n".join(x for x in (proc.stdout, proc.stderr) if x).strip()
    clean_out = _ANSI_RE.sub("", combined).strip()
    if proc.returncode != 0:
        if _COLAB_AUTH_ERR_RE.search(clean_out):
            print(
                "[labmon] 本机 google-colab-cli 尚未登录 Google 账号或登录已过期。\n"
                "请先在本机终端执行 `colab login` 完成 OAuth 登录后重试（看板绝不托管个人 Google 凭据）。",
                file=sys.stderr,
            )
            if clean_out:
                print(f"[labmon] 原始输出：{clean_out[:300]}", file=sys.stderr)
            return 3
        print(f"[labmon] `{exe} usage` 退出码 {proc.returncode}：{clean_out[:300] or '无输出'}", file=sys.stderr)
        return 3
    parsed = parse_colab_usage(clean_out)
    if not parsed:
        if _COLAB_AUTH_ERR_RE.search(clean_out):
            print(
                "[labmon] 本机 google-colab-cli 尚未登录 Google 账号。请先执行 `colab login` 登录后重试。",
                file=sys.stderr,
            )
            return 3
        print(
            "[labmon] 无法从 `colab usage` 输出中解析 Current balance / Usage rate / Active assignments。\n"
            f"[labmon] 原始输出：{clean_out[:300] or '（空）'}",
            file=sys.stderr,
        )
        return 3
    if "rate" not in parsed:
        excerpt = " | ".join(line.strip() for line in clean_out.splitlines() if line.strip())[:240]
        print(
            "[labmon] 提示：未从 `colab usage` 输出中解析到消耗速率（CU/hr）；"
            f"若当前无活跃实例可忽略，否则请检查输出：{excerpt or '（空）'}",
            file=sys.stderr,
        )
    payload = dict(parsed)
    drive = read_drive_quota(drive_remote, quiet=quiet_drive, scan=True) if scan_drive else read_drive_quota(drive_remote, quiet=quiet_drive)
    if drive:
        payload["drive"] = drive
    if dry_run:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    try:
        resp = client.call("POST", "/api/ephemeral/colab", payload)
    except client.Failed as e:
        print(f"[labmon] 同步个人 Colab 摘要失败：{e.msg}", file=sys.stderr)
        return 3
    except client.Unreachable as e:
        print(f"[labmon] {e}", file=sys.stderr)
        return 2
    parts = []
    if "balance" in parsed:
        parts.append(f"剩余 {parsed['balance']} CU")
    if "rate" in parsed:
        parts.append(f"当前速率 {parsed['rate']} CU/hr")
    if "active" in parsed:
        parts.append(f"活跃 {parsed['active']} 台")
    if drive and drive.get("free_gb") is not None:
        parts.append(f"Drive 剩 {drive['free_gb']:g} GiB")
    summary = "，".join(parts)
    print(f"[labmon] 已同步个人 Colab 摘要（{summary}）。")
    active = parsed.get("active")
    online_count = None
    if isinstance(resp, dict):
        raw_oc = resp.get("online_count")
        if raw_oc is None and isinstance(resp.get("colab"), dict):
            raw_oc = resp["colab"].get("online_count")
        if isinstance(raw_oc, int) and not isinstance(raw_oc, bool):
            online_count = raw_oc
    if isinstance(active, int) and not isinstance(active, bool) and online_count is not None and active > online_count:
        if after_stop:
            print(
                f"[labmon] 提示：还有 {active} 台活跃 Colab 实例，看板仅在线 {online_count} 台；"
                "多出来的若不是别的会话在用，按各自的会话逐个执行 labmon colab stop [--colab-config <PATH>] -s <会话> 止损"
            )
        else:
            print(
                f"[labmon] 提示：当前检测到 {active} 台活跃 Colab 实例，看板仅在线 {online_count} 台；"
                "若训练已在跑但未接入监控，在本机执行："
                "labmon colab launch [-s <会话>] attach --pid <PID> [--log <PATH>] --project <项目ID> --host-id <主机> --job <任务ID>"
            )
    return 0


class PeriodicSync:
    """本机长跑的 Colab 命令顺带同步 CU 余额（唯一实现，#700）：`labmon colab keepalive` 与 `labmon colab relay` 每轮核对到远端还在时调 tick，
    距上次满 COLAB_SYNC_EVERY_S 就跑一次 sync_colab_usage（不打 Drive 的提示），实例在烧 CU 时看板上的余额与速率不过时；失败只打提示。
    首次在启动后一个间隔（launch 上线时已同步过一次）。"""

    def __init__(self, colab_bin: str | None, *, every: float = COLAB_SYNC_EVERY_S, clock=time.monotonic):
        self.colab_bin, self.every, self.clock = colab_bin, float(every), clock
        self.next = clock() + self.every

    def tick(self) -> bool:
        if self.clock() < self.next:
            return False
        self.next = self.clock() + self.every
        sync_colab_usage(colab_bin=self.colab_bin, quiet_drive=True)
        return True


def cleanup_cli(*, host_id: str | None = None, project: str | None = None, all_ended: bool = False) -> int:
    """本机 CLI `labmon colab cleanup`：复用 POST /api/ephemeral/cleanup 清理已结束临时主机记录（保留 usage.jsonl）。"""
    from . import client

    if not host_id and not project and not all_ended:
        print("[labmon] 请指定要清理的临时主机标识，或使用 --project <项目ID> / --all 清理已结束记录。", file=sys.stderr)
        return 2
    payload: dict = {}
    if host_id:
        payload["host_id"] = host_id
    if project:
        payload["project"] = project
    try:
        res = client.call("POST", "/api/ephemeral/cleanup", payload)
    except client.Failed as e:
        print(f"[labmon] 清理临时主机失败：{e.msg}", file=sys.stderr)
        return 3
    except client.Unreachable as e:
        print(f"[labmon] {e}", file=sys.stderr)
        return 2
    msg = res.get("msg") if isinstance(res, dict) else None
    print(f"[labmon] {msg or '已完成清理。'}")
    return 0


USAGE_DAYS_ALLOWED = frozenset({7, 30})


def _valid_cu_rate(val) -> float | None:
    if val is None or isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    x = float(val)
    return x if math.isfinite(x) and x >= 0.0 else None


def _merge_instance_cu_spans(spans: list[tuple[float, float, float | None]]) -> list[tuple[float, float, float | None]]:
    """对同一实例的 (start, end, cu_rate) 区间做扫描线去重，避免并发重叠任务重复计费 CU。"""
    if not spans:
        return []
    pts = sorted({p for s, e, _ in spans for p in (s, e)})
    out: list[tuple[float, float, float | None]] = []
    for a, b in zip(pts, pts[1:]):
        if b <= a:
            continue
        rates = [r for s, e, r in spans if s <= a and e >= b]
        if not rates:
            continue
        valid = [r for r in rates if r is not None]
        chosen = max(valid) if valid else None
        if out and out[-1][1] == a and out[-1][2] == chosen:
            out[-1] = (out[-1][0], b, chosen)
        else:
            out.append((a, b, chosen))
    return out


def usage_summary(who, *, days: int = 7, now: float | None = None) -> dict:
    """聚合近 days（7 或 30）天临时实例用量（#395、#677）：合并 SQLite usage 表中 queue == EPHEMERAL_QUEUE 的历史行与在线实时任务，
    严格按登录用户有权查看的项目过滤。明细按规格（spec_of）分组，不按实例名：抢卡随机分配、关掉的开不回来，实例名没有回看价值；
    每个规格给出被哪些项目用了多久、花了多少。纯 CPU 任务卡时为 0、时长照计；时长与 CU 按同一实例同一项目的运行区间并集算，
    避免并发任务重复计费；历史无 cu_rate 的单独计入 unrated_hours。
    缺内存上限的行（旧客户端、#677 前的用量行）：同一 accel 在窗口里报了内存的行全是高内存时并入高内存那组，否则归不带后缀的那组。"""
    from . import users as U

    if isinstance(days, bool) or days not in USAGE_DAYS_ALLOWED:
        raise EphemeralError(400, "days 只接受 7 或 30")
    t = float(time.time() if now is None else now)
    is_admin = getattr(who, "role", None) == "admin"
    allowed_projects = U.admin_projects(who) if is_admin else set(U.access(who).projects)

    today = datetime.datetime.fromtimestamp(t).date()
    start_day = today - datetime.timedelta(days=days - 1)
    buckets: list[tuple[float, float, str, str]] = []
    daily: list[dict] = []
    for i in range(days):
        d = start_day + datetime.timedelta(days=i)
        next_d = d + datetime.timedelta(days=1)
        # naive datetime.timestamp() 经本地 mktime 按各日期当天的本地时区规则（含夏令时切换）换算午夜边界
        d0 = datetime.datetime(d.year, d.month, d.day).timestamp()
        d1_ts = datetime.datetime(next_d.year, next_d.month, next_d.day).timestamp()
        ds = d.strftime("%Y-%m-%d")
        lb = d.strftime("%m-%d")
        buckets.append((d0, d1_ts, ds, lb))
        daily.append({"date": ds, "label": lb, "gpu_hours": 0.0, "cu": 0.0, "unrated_hours": 0.0, "jobs": 0})

    win_start = buckets[0][0]
    win_end = t

    # 1) 收齐窗口内的任务区间：(s0, e1, 卡数, cu_rate, 状态, 实例名, accel, 内存上限, 项目)
    spans: list[tuple[float, float, int, float | None, str, str, str, float | None, str]] = []
    for hid, r in DB.query_usage(ephemeral_only=True, ephemeral_queue=EPHEMERAL_QUEUE, projects=allowed_projects, since_t=win_start):
        pid = str(r.get("p") or "").strip()
        if not pid or (allowed_projects is not None and pid not in allowed_projects):
            continue
        s_raw, e_raw = r.get("s"), r.get("t")
        if isinstance(s_raw, bool) or isinstance(e_raw, bool) or not isinstance(s_raw, (int, float)) or not isinstance(e_raw, (int, float)):
            continue
        ngpu = r.get("ngpu")
        if isinstance(ngpu, bool) or not isinstance(ngpu, int) or ngpu < 0:
            ngpu = len(r.get("g") or [])
        mem_gb = r.get("mem_gb")
        mem_gb = float(mem_gb) if isinstance(mem_gb, (int, float)) and not isinstance(mem_gb, bool) and mem_gb > 0 else None
        spans.append((float(s_raw), float(e_raw), ngpu, _valid_cu_rate(r.get("cu_rate")), str(r.get("st") or "done"),
                      hid, str(r.get("accel") or "").strip(), mem_gb, pid))
    # 当前在线实例的实时任务（在线台数也按规格数，只数看的人有权看的项目）
    with _locked():
        live_recs = [rec for rec in _load_all_unlocked() if rec.get("state") == "online"]
    live_by_spec: dict[str, tuple[int, str]] = {}
    for rec in live_recs:
        pid = str(rec.get("project") or "").strip()
        if not pid or (allowed_projects is not None and pid not in allowed_projects):
            continue
        sp = rec_spec(rec)
        live_by_spec[sp] = (live_by_spec.get(sp, (0, ""))[0] + 1, rec_accel(rec))
        for j in rec.get("jobs") or []:
            if j.get("status") != "running":
                continue
            s_raw = j.get("start_ts")
            s0 = float(s_raw) if isinstance(s_raw, (int, float)) and not isinstance(s_raw, bool) else win_end
            spans.append((s0, win_end, len(j.get("gpus") or []), _valid_cu_rate(rec.get("cu_rate")), "running",
                          str(rec.get("host_id") or ""), rec_accel(rec), rec_mem_gb(rec), pid))

    # 2) 缺内存的行归到哪组：同一 accel 报了内存的全是高内存才并入高内存
    tiers: dict[str, set[bool]] = {}
    for x in spans:
        if x[7] is not None:
            tiers.setdefault(spec_of(x[6]), set()).add(x[7] >= HIGH_RAM_GB)

    def _spec(accel: str, mem_gb: float | None) -> str:
        if mem_gb is None and tiers.get(spec_of(accel)) == {True}:
            return spec_of(accel, HIGH_RAM_GB)
        return spec_of(accel, mem_gb)

    total_gpu_h = 0.0
    total_cu = 0.0
    unrated_h = 0.0
    jobs_done = jobs_failed = jobs_running = 0
    by_spec: dict[str, dict] = {}
    union_spans: dict[tuple[str, str, str], list[tuple[float, float, float | None]]] = {}
    st_key = {"done": "jobs_done", "failed": "jobs_failed", "running": "jobs_running"}

    def _blank(spec: str, accel: str) -> dict:
        return {"spec": spec, "accel": accel, "gpu_hours": 0.0, "hours": 0.0, "cu": 0.0, "unrated_hours": 0.0,
                "jobs_done": 0, "jobs_failed": 0, "jobs_running": 0, "last_active": 0.0, "projects": {}}

    def _proj(item: dict, pid: str) -> dict:
        pj = item["projects"].get(pid)
        if pj is None:
            pj = item["projects"][pid] = {"id": pid, "hours": 0.0, "gpu_hours": 0.0, "cu": 0.0, "unrated_hours": 0.0, "jobs": 0}
        return pj

    for s0, e1, cards, cu_rate, st, hid, accel, mem_gb, pid in spans:
        if e1 < s0:
            s0 = e1
        if e1 < win_start or s0 > win_end:
            continue
        cs, ce = max(s0, win_start), min(e1, win_end)
        n_cards = max(0, cards)
        gpu_h = max(0.0, ce - cs) / 3600.0 * n_cards
        total_gpu_h += gpu_h
        if st == "done":
            jobs_done += 1
        elif st == "failed":
            jobs_failed += 1
        elif st == "running":
            jobs_running += 1
        end_idx = days - 1
        for idx, (d0, d1_ts, _, _) in enumerate(buckets):
            if d0 <= ce < d1_ts:
                end_idx = idx
            if n_cards > 0:
                ov = min(ce, d1_ts) - max(cs, d0)
                if ov > 0:
                    daily[idx]["gpu_hours"] += (ov / 3600.0) * n_cards
        daily[end_idx]["jobs"] += 1

        spec = _spec(accel, mem_gb)
        item = by_spec.get(spec)
        if item is None:
            item = by_spec[spec] = _blank(spec, accel)
        item["gpu_hours"] += gpu_h
        if st in st_key:
            item[st_key[st]] += 1
        item["last_active"] = max(item["last_active"], ce)
        pj = _proj(item, pid)
        pj["gpu_hours"] += gpu_h
        pj["jobs"] += 1
        if ce > cs:
            union_spans.setdefault((spec, hid, pid), []).append((cs, ce, cu_rate))

    # 3) 时长与 CU：同一实例同一项目的运行区间取并集（并发任务不重复计），再记到规格、项目与每日
    for (spec, _hid, pid), xs in union_spans.items():
        item = by_spec[spec]
        pj = _proj(item, pid)
        for a, b, rate in _merge_instance_cu_spans(xs):
            seg_h = (b - a) / 3600.0
            item["hours"] += seg_h
            pj["hours"] += seg_h
            if rate is not None:
                total_cu += seg_h * rate
                item["cu"] += seg_h * rate
                pj["cu"] += seg_h * rate
            else:
                unrated_h += seg_h
                item["unrated_hours"] += seg_h
                pj["unrated_hours"] += seg_h
            for idx, (d0, d1_ts, _, _) in enumerate(buckets):
                ov = min(b, d1_ts) - max(a, d0)
                if ov > 0:
                    dh = ov / 3600.0
                    if rate is not None:
                        daily[idx]["cu"] += dh * rate
                    else:
                        daily[idx]["unrated_hours"] += dh

    for sp, (_n, accel) in live_by_spec.items():      # 在线但还没跑任务（准备中、待交棒）的规格也列出来
        if sp not in by_spec:
            by_spec[sp] = dict(_blank(sp, accel), last_active=win_end)

    for b in daily:
        b["gpu_hours"] = round(b["gpu_hours"], 2)
        b["cu"] = round(b["cu"], 2)
        b["unrated_hours"] = round(b["unrated_hours"], 2)

    r2 = lambda v: round(v, 2)  # noqa: E731
    specs = []
    for item in sorted(by_spec.values(), key=lambda x: (-x["cu"], -x["hours"], x["spec"])):
        specs.append({
            "spec": item["spec"], "accel": item["accel"],
            "hours": r2(item["hours"]), "gpu_hours": r2(item["gpu_hours"]),
            "cu": r2(item["cu"]), "unrated_hours": r2(item["unrated_hours"]),
            "jobs_done": item["jobs_done"], "jobs_failed": item["jobs_failed"], "jobs_running": item["jobs_running"],
            "online": live_by_spec.get(item["spec"], (0, ""))[0],
            "last_active": round(item["last_active"]),
            "projects": [{**pj, "hours": r2(pj["hours"]), "gpu_hours": r2(pj["gpu_hours"]), "cu": r2(pj["cu"]),
                          "unrated_hours": r2(pj["unrated_hours"])}
                         for pj in sorted(item["projects"].values(), key=lambda p: (-p["cu"], -p["hours"], p["id"]))],
        })

    return {
        "days": days,
        "since": round(win_start),
        "until": round(win_end),
        "total_hours": r2(sum(x["hours"] for x in by_spec.values())),
        "total_gpu_hours": r2(total_gpu_h),
        "total_cu": r2(total_cu),
        "unrated_hours": r2(unrated_h),
        "jobs_done": jobs_done,
        "jobs_failed": jobs_failed,
        "jobs_running": jobs_running,
        "daily": daily,
        "specs": specs,
    }

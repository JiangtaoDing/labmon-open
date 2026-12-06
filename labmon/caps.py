"""主机能力模型、功能需求声明与展示标签（唯一实现，#690 U1 / #704）。

核心约定：
- `HostCaps` 仅包含由配置/快照静态决定的冻结能力字段，不改 hosts.toml / monitor.toml 配置格式；
- `HostRuntime` 独立承载运行时探测特征（`os`、`accel`），与静态 `HostCaps` 严格分界，
  保证配置态与 `overview._host_entry()` 快照态 100% 等价：`host_caps(cfg) == caps_of_entry(_host_entry(cfg))`；
- `FEATURE_NEEDS` 与 `supports(caps, feature)` 集中登记每个主机功能所需能力及不支持时的自然中文原因；
- `host_tags(caps)` 服务端一处生成展示标签（至多 4 个，固定顺序：归属 → 期限 → 盘 → 连通 → 系统，
  常见默认“共享盘常驻自用机”返回空列表）；
- `CAP_PROFILES` 覆盖全部 10 类正交主机档案（含换人借用），供矩阵元测试与真实上游集成断言复用。
"""
from __future__ import annotations

import shlex
from dataclasses import dataclass
from typing import Callable

from . import config as CF

SOURCES = ("hosts", "member", "guest", "ephemeral")
LINKS = ("ssh", "agent", "push")
RUNNERS = ("worker", "external")
DISK_SCANS = ("shared", "work", "none")
LIFETIMES = ("owned", "leased", "ttl")
BILLINGS = ("none", "hourly")
PLATFORM_OPS = ("scm", "remind", "none")
TENANCIES = ("public", "personal", "owner_shared", "member_auto", "borrowed", "ephemeral")
KEEPALIVES = ("own", "none")

MAX_HOST_TAGS = 4
TAG_ORDER = ("tenancy", "lifetime", "disk", "link", "sys")

LINK_LABELS: dict[str, str] = {
    "ssh": "SSH 长连接",
    "agent": "出站 Agent",
    "push": "推模式心跳",
}

# 与 agent.ALLOWED_OPS 对齐的操作集合（tests/test_caps.py 断言 AGENT_OPS >= agent.ALLOWED_OPS 防漂移）
AGENT_OPS: frozenset[str] = frozenset({
    "fetch",
    "put",
    "probe",
    "ping",
    "probe_now",
    "worker_start",
    "worker_stop",
    "worker_cmd",
    "override",
    "reset_hist",
    "clear_stopped",
    "clear_overrides",
    "project_init",
    "queue_ls",
    "queue_add",
    "queue_rm",
    "queue_reorder",
    "queue_extract",
    "queue_par",
    "queue_read_env",
    "queue_new",
    "queue_rollback_new",
    "queue_kill",
    "queue_retry",
    "job_log",
    "project_worker_state",
    "sync_put",
})

SSH_OPS: frozenset[str] = AGENT_OPS | frozenset({"ssh_direct"})

# 推模式临时实例当前仅支持远程停止实例；临时 Agent 模式运行统一 worker，支持全部 AGENT_OPS 与远程停止实例（#690 C4 / #739）
PUSH_OPS: frozenset[str] = frozenset({"stop"})
EPHEMERAL_AGENT_OPS: frozenset[str] = AGENT_OPS | PUSH_OPS


@dataclass(frozen=True)
class HostCaps:
    """主机静态能力结构（冻结不可变，配置态与快照态严格等价）。"""
    source: str                 # "hosts" | "member" | "guest" | "ephemeral"
    link: str                   # "ssh" | "agent" | "push"
    ops: frozenset[str]         # 本通道支持的操作集合
    runner: str                 # "worker" | "external"
    home: tuple[str, str]       # ("shared", norm_wh) | ("local", hid) | ("ephemeral", hid)
    disk_scan: str              # "shared" | "work" | "none"
    claim: bool                 # 能否从算力池/同盘域共享清单逐行认领
    lifetime: str               # "owned" | "leased" | "ttl"
    deadline: bool              # 是否有自动/约定截止准入期限
    billing: str                # "none" | "hourly"
    platform_ops: str           # "scm" | "remind" | "none"
    tenancy: str                # "public" | "personal" | "owner_shared" | "member_auto" | "borrowed" | "ephemeral"
    keepalive: str              # "own" | "none"
    pool: str | None            # 所属共有算力池 id，不属于任何池为 None


@dataclass(frozen=True)
class HostRuntime:
    """主机运行时探测特征（独立于静态 HostCaps，随状态采集变化）。"""
    os: str | None = None       # "linux" | "darwin" | "windows" | None
    accel: str | None = None    # "cuda" | "mps" | "tpu" | "cpu" | None


def caps_to_dict(caps: HostCaps) -> dict:
    """将 HostCaps 转为稳定、可直接 JSON 序列化的字典（供快照与接口使用）。"""
    return {
        "source": caps.source,
        "link": caps.link,
        "ops": sorted(caps.ops),
        "runner": caps.runner,
        "home": list(caps.home),
        "disk_scan": caps.disk_scan,
        "claim": caps.claim,
        "lifetime": caps.lifetime,
        "deadline": caps.deadline,
        "billing": caps.billing,
        "platform_ops": caps.platform_ops,
        "tenancy": caps.tenancy,
        "keepalive": caps.keepalive,
        "pool": caps.pool,
    }


def caps_from_dict(d: dict) -> HostCaps:
    """从 caps_to_dict 产出的字典还原冻结 HostCaps。"""
    raw_home = d["home"]
    if not isinstance(raw_home, (list, tuple)) or len(raw_home) != 2:
        raise ValueError(f"非法 caps.home：{raw_home!r}")
    return HostCaps(
        source=str(d["source"]),
        link=str(d["link"]),
        ops=frozenset(str(x) for x in d["ops"]),
        runner=str(d["runner"]),
        home=(str(raw_home[0]), str(raw_home[1])),
        disk_scan=str(d["disk_scan"]),
        claim=bool(d["claim"]),
        lifetime=str(d["lifetime"]),
        deadline=bool(d["deadline"]),
        billing=str(d["billing"]),
        platform_ops=str(d["platform_ops"]),
        tenancy=str(d["tenancy"]),
        keepalive=str(d["keepalive"]),
        pool=str(d["pool"]) if d.get("pool") else None,
    )


def _norm_shared_home(h: dict) -> str:
    wh = h.get("worker_home")
    if isinstance(wh, str) and wh.strip():
        return CF._norm_win_path(wh.strip()).rstrip("/")
    dr = h.get("data_root")
    if isinstance(dr, str) and dr.strip():
        return CF._norm_win_path(dr.strip()).rstrip("/") + "/labmon"
    return "/data/labmon/labmon"


def _resolve_pool_id(hid: str, h: dict, pool_map: dict[str, dict] | None) -> str | None:
    raw_pid = h.get("pool_id")
    if isinstance(raw_pid, str) and raw_pid.strip():
        return raw_pid.strip()
    if not hid:
        return None
    if pool_map is not None:
        hp = CF.host_pool(hid, pool_map)
        return str(hp["id"]) if hp else None
    try:
        hp = CF.host_pool(hid)
    except CF.ConfigError:
        return None
    return str(hp["id"]) if hp else None


def _derive_caps(h: dict | None, *, from_entry: bool, pool_map: dict[str, dict] | None = None) -> HostCaps:
    h = h or {}
    hid = str(h.get("id") or h.get("host_id") or "")
    if h.get("ephemeral"):
        is_eph_agent = (
            str(h.get("transport") or "").strip().lower() == "agent"
            or str(h.get("mode") or "").strip().lower() == "agent"
        )
        return HostCaps(
            source="ephemeral",
            link="agent" if is_eph_agent else "push",
            ops=EPHEMERAL_AGENT_OPS if is_eph_agent else PUSH_OPS,
            runner="worker" if is_eph_agent else "external",
            home=("ephemeral", hid),
            disk_scan="none",
            claim=False,
            lifetime="ttl",
            deadline=True,
            billing="hourly",
            platform_ops="none",
            tenancy="ephemeral",
            keepalive="none",
            pool=None,
        )

    borrow = h.get("borrow") if isinstance(h.get("borrow"), dict) else None
    direct_borrow = bool(borrow and not borrow.get("swap"))
    raw_caps = h.get("caps") if isinstance(h.get("caps"), dict) else None
    is_ma = bool(h.get("member_auto")) or bool(from_entry and raw_caps and raw_caps.get("source") == "member")
    source = "member" if is_ma else "guest" if direct_borrow else "hosts"

    tr = CF.host_transport(h)
    ops = AGENT_OPS if tr == "agent" else SSH_OPS
    standalone = CF.is_standalone(h)
    pk = CF.host_platform(h)

    home = ("local", hid) if standalone else ("shared", _norm_shared_home(h))
    # 直接借来（guest）与组员自动接入机（member）不扫全组共享盘（workerctl.py:789）；独立机扫本机工作盘
    disk_scan = "work" if standalone else ("none" if (direct_borrow or is_ma) else "shared")
    claim = not (standalone or is_ma or tr == "agent")

    has_lease_days = bool(h.get("lease_days"))
    if "lease_until" in h:
        # 配置态或新快照显式携带 lease_until（含 None）时直接按它判，不把 health() 由 lease_days 算出的 lease_end 误当绝对截止
        has_lease_until = bool(h.get("lease_until"))
    else:
        # 仅兼容旧快照（缺 lease_until 键且无相对租期 lease_days）的非 SCM 租期截止回退
        has_lease_until = bool(from_entry and pk != "scm" and not has_lease_days and h.get("lease_end"))
    has_borrow_until = bool(borrow and (borrow.get("until") or borrow.get("cutoff")))

    lifetime = (
        "leased"
        if (pk in ("scm", "other") or direct_borrow or has_borrow_until or has_lease_until or has_lease_days)
        else "owned"
    )
    deadline = bool(direct_borrow or has_borrow_until or (pk != "scm" and has_lease_until))
    platform_ops = "scm" if pk == "scm" else "remind" if pk == "other" else "none"

    if is_ma:
        tenancy = "member_auto"
    elif borrow:
        tenancy = "borrowed"
    else:
        tenancy = CF.host_kind(h)

    keepalive = "own" if (not standalone and not is_ma and pk == "scm") else "none"
    # config.pools() 拒绝一切带 borrow 的主机（含直接借来与换人借用）入池
    pool = None if (standalone or is_ma or bool(borrow)) else _resolve_pool_id(hid, h, pool_map)

    return HostCaps(
        source=source,
        link=tr,
        ops=ops,
        runner="worker",
        home=home,
        disk_scan=disk_scan,
        claim=claim,
        lifetime=lifetime,
        deadline=deadline,
        billing="none",
        platform_ops=platform_ops,
        tenancy=tenancy,
        keepalive=keepalive,
        pool=pool,
    )


def host_caps(h: dict | None, *, pool_map: dict[str, dict] | None = None) -> HostCaps:
    """从主机配置字典（host_defaults 后或原始配置，以及临时主机条目）推出冻结静态能力结构（唯一实现）。"""
    return _derive_caps(h, from_entry=False, pool_map=pool_map)


_CAPS_DICT_KEYS = frozenset({
    "source", "link", "ops", "runner", "home", "disk_scan", "claim",
    "lifetime", "deadline", "billing", "platform_ops", "tenancy", "keepalive", "pool",
})


def caps_of_entry(entry: dict | None, *, pool_map: dict[str, dict] | None = None) -> HostCaps:
    """从快照主机条目（overview._host_entry / ephemeral.overview_hosts）推出等价静态能力结构（唯一实现）。
    若条目已携带结构化 caps 且未显式指定 pool_map（且未出现后补写的 pool_id 与 caps.pool 不一致），直接还原；
    否则按统一规则推导，保证与 host_caps(cfg) 严格等价。"""
    entry = entry or {}
    raw_caps = entry.get("caps")
    if isinstance(raw_caps, dict) and pool_map is None and _CAPS_DICT_KEYS.issubset(raw_caps):
        raw_pid = entry.get("pool_id")
        pid = raw_pid.strip() if isinstance(raw_pid, str) and raw_pid.strip() else None
        if pid is None or raw_caps.get("pool") == pid:
            return caps_from_dict(raw_caps)
    return _derive_caps(entry, from_entry=True, pool_map=pool_map)


# ---------------- 主机配置 → worker 环境变量（唯一实现，#690 U5a / #714） ----------------

ENV_PATH_KEYS: frozenset[str] = frozenset({
    "KA_BIN",
    "LABMON_DATA_ROOT",
    "LABMON_LOCAL",
    "LABMON_USER_ROOT_PREFIX",
    "LABMON_USER_FENCE",
})


def host_env(
    h: dict | None,
    *,
    user_fence: str | None = None,
    user_fence_child: bool = False,
    caps: HostCaps | None = None,
) -> dict[str, str]:
    """主机配置到 worker 环境变量的结构化唯一实现（#690 U5a / #714）：
    消费 host_caps(h) 推导路径、保活禁用、项目受限、独立机围栏与资源配额；
    SSH（host_env_sh）、Agent 通道（agent.py）与 Agent 客户端（labmon_agent.py）统一共用此口径。"""
    h = h or {}
    c = host_caps(h) if caps is None else caps
    env: dict[str, str] = {}
    is_member = c.source == "member"
    is_eph_worker = c.source == "ephemeral" and c.runner == "worker"
    is_local = c.home[0] == "local"
    is_non_shared = is_local or is_eph_worker
    if not is_member and not is_eph_worker and h.get("ka_bin"):
        env["KA_BIN"] = str(h["ka_bin"])
    if h.get("data_root"):
        env["LABMON_DATA_ROOT"] = str(h["data_root"])
    if h.get("local_dir"):
        env["LABMON_LOCAL"] = str(h["local_dir"])
    if is_member or is_eph_worker:
        env["LABMON_NO_KA"] = "1"
    if h.get("member_restrict") or is_eph_worker or (is_local and c.tenancy in ("personal", "owner_shared", "member_auto")):
        env["LABMON_RESTRICT_PROJECTS"] = "1"
    if is_non_shared:
        env["LABMON_STANDALONE"] = "1"
        if is_eph_worker or h.get("allow_outside_root"):
            env["LABMON_ALLOW_OUTSIDE_ROOT"] = "1"
        if is_local and h.get("user_root_prefix"):
            env["LABMON_USER_ROOT_PREFIX"] = str(h["user_root_prefix"])
    if h.get("allow_shared_gpu"):
        env["LABMON_ALLOW_SHARED_GPU"] = "1"
    if h.get("cpu_quota") is not None:
        env["LABMON_CPU_QUOTA"] = str(h["cpu_quota"])
    if h.get("mem_quota_gb") is not None:
        env["LABMON_MEM_QUOTA_GB"] = str(h["mem_quota_gb"])
    if h.get("vram_quota_gb") is not None:
        env["LABMON_VRAM_QUOTA_GB"] = str(h["vram_quota_gb"])
    if h.get("mps_vram_gb") is not None:
        env["LABMON_MPS_VRAM_GB"] = str(h["mps_vram_gb"])
    if isinstance(user_fence, str) and user_fence.strip():
        env["LABMON_USER_FENCE"] = user_fence.strip()
        if user_fence_child:
            env["LABMON_USER_FENCE_CHILD"] = "1"
    return env


def host_env_sh(
    h: dict | None,
    *,
    user_fence: str | None = None,
    user_fence_child: bool = False,
    caps: HostCaps | None = None,
) -> str:
    """将 host_env(...) 格式化为 SSH `env ...` 安全参数串（路径类键走 config.shell_path 支持 ~/ 展开，其余走 shlex.quote）。"""
    env = host_env(h, user_fence=user_fence, user_fence_child=user_fence_child, caps=caps)
    return " ".join(
        f"{k}={CF.shell_path(v) if k in ENV_PATH_KEYS else shlex.quote(v)}"
        for k, v in env.items()
    )


def host_runtime(entry: dict | None) -> HostRuntime:
    """从快照主机条目提取运行时特征（os / accel），与静态 HostCaps 严格解耦。"""
    if not isinstance(entry, dict):
        return HostRuntime()
    st = entry.get("status") if isinstance(entry.get("status"), dict) else {}
    info = st.get("info") if isinstance(st.get("info"), dict) else {}

    os_name: str | None = None
    raw_os = info.get("os")
    if isinstance(raw_os, str) and raw_os.lower() in ("linux", "darwin", "windows"):
        os_name = raw_os.lower()
    elif entry.get("ephemeral"):
        os_name = "linux"
    elif any(k in info for k in ("gpus", "nproc", "mem", "started")):
        os_name = "linux"

    accel: str | None = None
    gpus = info.get("gpus") if isinstance(info.get("gpus"), list) else None
    if entry.get("ephemeral"):
        raw_acc = str(entry.get("accel") or "").strip().lower()
        if "tpu" in raw_acc:
            accel = "tpu"
        elif gpus:
            accel = "cuda"
        elif raw_acc == "cpu":
            accel = "cpu"
        elif raw_acc:
            accel = "cuda"
    elif gpus is not None:
        if any(isinstance(g, dict) and g.get("backend") == "mps" for g in gpus):
            accel = "mps"
        elif gpus:
            accel = "cuda"
        elif info:
            accel = "cpu"

    return HostRuntime(os=os_name, accel=accel)


def host_tags(caps: HostCaps, *, runtime: HostRuntime | None = None,
              pool_label: str | None = None, holder: str | None = None) -> list[dict]:
    """服务端一处生成展示标签（Q11）：固定顺序（归属 → 期限 → 盘 → 连通 → 系统），至多 4 个。
    常见默认“共享盘常驻自用机”（public、无池、无外租/截止/计费、共享盘、SSH、Linux+CUDA 或未知系统）返回空列表。"""
    tags: list[dict] = []

    # 1. 归属（tenancy）
    if caps.pool:
        pl = (pool_label or caps.pool).strip()
        tags.append({
            "k": "tenancy",
            "text": f"池·{pl}",
            "tip": f"共有算力池「{pl}」成员，按池公平份额逐行认领共享清单",
        })
    elif caps.tenancy == "borrowed":
        who = (holder or "").strip()
        tags.append({
            "k": "tenancy",
            "text": f"借自 {who}" if who else "借来",
            "tip": f"借用{f' {who} ' if who else ''}的组内服务器，对方优先使用并在约定或对方租期前归还",
        })
    elif caps.tenancy == "member_auto":
        tags.append({
            "k": "tenancy",
            "text": "个人",
            "tip": "组员本人自动接入的服务器，仅运行本人项目，看板不接管保活",
        })
    elif caps.tenancy == "personal":
        tags.append({
            "k": "tenancy",
            "text": "个人",
            "tip": "个人私有主机，仅机主本人可见与使用",
        })
    elif caps.tenancy == "owner_shared":
        tags.append({
            "k": "tenancy",
            "text": "个人·共享",
            "tip": "机主共享给指定成员的个人主机，机主任务优先，非机主受目录围栏约束",
        })
    elif caps.tenancy == "ephemeral":
        tags.append({
            "k": "tenancy",
            "text": "临时实例",
            "tip": "个人付费临时实例，不计入组内公平份额",
        })

    # 2. 期限（lifetime）
    if caps.lifetime == "ttl" or caps.billing == "hourly":
        tags.append({
            "k": "lifetime",
            "text": "限时计费",
            "tip": "按时计费且有运行时长上限（如 24 小时），长任务请注意剩余时长与余额",
        })
    elif caps.platform_ops == "remind":
        tags.append({
            "k": "lifetime",
            "text": "外租限时" if caps.deadline else "外租",
            "tip": (
                "外平台租用主机，看板仅做租期提醒与到期前截止准入，不代操作平台续租；长任务请写 est_min"
                if caps.deadline
                else "外平台租用主机，看板仅做租期提醒，需前往外平台手动续租"
            ),
        })
    elif caps.deadline:
        tags.append({
            "k": "lifetime",
            "text": "限时归还",
            "tip": "有借用约定或到期截止，长任务请写 est_min，到期前跑不完的不放行",
        })

    # 3. 盘（disk）
    if caps.home[0] == "ephemeral":
        tags.append({
            "k": "disk",
            "text": "临时盘",
            "tip": "实例结束即清空本地盘，重要产物请及时写回云盘或取回",
        })
    elif caps.home[0] == "local":
        tags.append({
            "k": "disk",
            "text": "本机盘",
            "tip": "独立工作盘，产物仅留在本机，不支持共享清单与跨主机文件互通",
        })

    # 4. 连通（link）
    if caps.link == "agent":
        tags.append({
            "k": "link",
            "text": "仅出站",
            "tip": "经出站 Agent 连接看板，不支持入站 SSH，队列与日志经看板转发",
        })
    elif caps.link == "push":
        tags.append({
            "k": "link",
            "text": "推模式",
            "tip": "实例主动向看板推送心跳，仅支持监控与远程停止",
        })

    # 5. 系统提示（sys，来自运行时特征）
    if runtime is not None:
        if runtime.os == "windows":
            tags.append({
                "k": "sys",
                "text": "Windows",
                "tip": "原生 Windows 主机，不启用 GPU 保活，清单按本机路径写法",
            })
        elif runtime.os == "darwin" and runtime.accel == "mps":
            tags.append({
                "k": "sys",
                "text": "Mac MPS",
                "tip": "Apple Silicon 统一内存单卡互斥，不支持同卡多任务共享",
            })
        elif runtime.os == "darwin":
            tags.append({
                "k": "sys",
                "text": "macOS",
                "tip": "macOS 主机，默认保留桌面 CPU 核",
            })
        elif runtime.accel == "tpu":
            tags.append({
                "k": "sys",
                "text": "TPU",
                "tip": "TPU 加速实例",
            })
        elif runtime.accel == "cpu":
            tags.append({
                "k": "sys",
                "text": "纯 CPU",
                "tip": "无独立 GPU，仅运行纯 CPU 任务（gpus=0）",
            })

    return tags[:MAX_HOST_TAGS]


def attach_caps(entry: dict, src: dict | None = None, *,
                pool_map: dict[str, dict] | None = None,
                pool_label: str | None = None,
                holder: str | None = None) -> HostCaps:
    """将唯一静态能力 caps 与服务端展示标签 tags 写入/刷新到快照主机条目（唯一实现，#690 U2）。
    - 传入 src（原始配置字典）时按 host_caps(src, pool_map=...) 推导；
    - src 为 None（如 borrow.check 变更 borrow 或 collect 补写 pool_id 后就地刷新）时按 entry 当前字段重新推导，
      不复用 entry 上可能已陈旧的 caps。"""
    c = host_caps(src, pool_map=pool_map) if src is not None else _derive_caps(entry, from_entry=True, pool_map=pool_map)
    pl = pool_label or entry.get("pool_label")
    if not pl and c.pool:
        if pool_map is not None and c.pool in pool_map:
            pl = (pool_map[c.pool] or {}).get("label")
        else:
            try:
                hp = CF.host_pool(str(entry.get("id") or ""), pool_map)
            except CF.ConfigError:
                hp = None
            if hp:
                pl = hp.get("label")
    borrow = entry.get("borrow") if isinstance(entry.get("borrow"), dict) else None
    who = holder if holder is not None else (borrow.get("holder") if borrow else None)
    rt = host_runtime(entry)
    entry["caps"] = caps_to_dict(c)
    entry["tags"] = host_tags(c, runtime=rt, pool_label=pl, holder=who)
    entry["unsupported"] = host_unsupported(c, runtime=rt)
    return c


# ---------------- 功能需求表 FEATURE_NEEDS 与 supports ----------------

@dataclass(frozen=True)
class FeatureSpec:
    """单项功能的能力需求声明（供 supports、页面「这台能做什么」与文档核对共用）。"""
    label: str
    desc: str
    check: Callable[[HostCaps, HostRuntime | None], tuple[bool, str]]


def _need_worker(caps: HostCaps, msg: str) -> tuple[bool, str]:
    return (True, "") if caps.runner == "worker" else (False, msg)


def _check_deps_cross_host(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.runner != "worker":
        return False, "临时实例未运行 worker，暂不支持作为下游消费跨主机依赖（after=）；其运行/完成状态可作为上游被其他主机依赖"
    return True, ""


def _check_gang_cross_host(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.runner != "worker" or caps.source == "ephemeral":
        return False, "临时实例不支持跨主机成组起跑（gang=）"
    if caps.home[0] != "shared":
        return False, "本机盘主机不共享集群目录，不支持跨主机成组起跑（gang=）"
    if caps.pool is not None:
        return False, "共有算力池清单不支持成组起跑（gang=）"
    return True, ""


def _check_pool_claim(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.claim:
        return True, ""
    if caps.source == "ephemeral":
        return False, "临时实例不参与算力池与同盘域共享清单认领"
    if caps.link == "agent":
        return False, "出站 Agent 主机不支持共享清单认领"
    if caps.source == "member":
        return False, "组员本人自动接入主机仅运行本人项目，不认领共享清单"
    return False, "本机盘主机不共享集群目录，不支持算力池与同盘域共享清单认领"


def _check_pool_join(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.runner != "worker" or caps.source == "ephemeral":
        return False, "临时实例不可加入共有算力池"
    if caps.link == "agent":
        return False, "出站 Agent 主机不可加入共有算力池"
    if caps.home[0] != "shared":
        return False, "本机盘主机不共享集群目录，不可加入共有算力池"
    if caps.source == "member":
        return False, "组员本人自动接入主机不可直接加入共有算力池，需先由管理员登记为常驻主机"
    if caps.tenancy == "borrowed":
        if caps.source == "guest":
            return False, "借来的主机不可加入共有算力池（同共享盘下会自动代领借用项目的池清单）"
        return False, "换人借用的主机不可加入共有算力池"
    return True, ""


def _check_pause(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.runner != "worker" or "override" not in caps.ops:
        return False, "临时实例按时计费且未运行 worker，不支持暂停/优先临时指令（可直接停止实例）"
    return True, ""


def _check_job_kill(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.runner != "worker" or "queue_kill" not in caps.ops:
        return False, "临时实例当前仅支持停止整个实例，不支持单任务受控终止"
    return True, ""


def _check_job_retry(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.runner != "worker" or "queue_retry" not in caps.ops:
        return False, "临时实例未运行 worker 清单队列，不支持受控重跑"
    return True, ""


def _check_job_log(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if "job_log" not in caps.ops:
        return False, "推模式临时实例仅在心跳中携带末行日志，不支持在线拉取完整任务日志"
    return True, ""


def _check_deadline_admit(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.runner != "worker":
        return False, "临时实例未运行 worker，仅提供到期提醒，不做自动截止准入"
    if not caps.deadline:
        return False, "当前主机未配置到期截止时刻（如外租到期时间或借用约定），无需截止准入"
    return True, ""


def _check_fair_share(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.runner != "worker" or caps.tenancy == "ephemeral":
        return False, "临时实例为个人付费算力，不计入组内公平份额"
    if caps.home[0] != "shared":
        return False, "本机盘主机不共享集群用量历史，仅在本机内做公平份额调度"
    return True, ""


def _check_platform_renew(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.platform_ops == "scm":
        return True, ""
    if caps.platform_ops == "remind":
        return False, "外平台租用主机仅做租期提醒，需前往对应外平台手动续租"
    if caps.source == "ephemeral":
        return False, "临时实例不支持平台续租，到期后需重新创建实例"
    return False, "自有主机不归属 SCM 平台，无需平台续租与开关机"


def _check_lease_remind(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.lifetime in ("leased", "ttl"):
        return True, ""
    return False, "自有常驻主机无固定租期，不触发到期提醒"


def _check_keepalive(caps: HostCaps, rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.keepalive != "own":
        if caps.source == "member":
            return False, "组员本人自动接入主机不接管 GPU 保活，避免干扰持有人自开保活"
        if caps.source == "ephemeral":
            return False, "临时实例不使用集群 GPU 保活脚本（会话保活由客户端单独管理）"
        if caps.home[0] == "local":
            return False, "本机盘主机不依赖集群平台空闲回收机制，不启用 GPU 保活"
        return False, "当前主机不启用 worker 自动 GPU 保活"
    if rt is not None and rt.os == "windows":
        return False, "原生 Windows 主机不启用 GPU 保活脚本"
    if rt is not None and rt.accel == "mps":
        return False, "Apple Silicon MPS 主机无 CUDA 保活机制"
    return True, ""


def _check_disk_scan_shared(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.disk_scan == "shared":
        return True, ""
    if caps.source == "guest":
        return False, "借来的主机不扫描集群共享盘"
    if caps.source == "member":
        return False, "组员本人自动接入主机不扫描全组共享盘"
    if caps.disk_scan == "work":
        return False, "本机盘主机仅扫描本机工作盘，不扫描集群共享盘"
    return False, "临时实例不扫描集群共享盘"


def _check_disk_scan_work(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.disk_scan == "work":
        return True, ""
    if caps.source in ("guest", "member"):
        return False, "共享盘主机不启用独立工作盘扫描与闸门"
    if caps.disk_scan == "shared":
        return False, "共享盘主机走集群共享盘与根盘新写入监控，不启用独立工作盘闸门"
    return False, "临时实例不启用独立工作盘扫描"


def _check_worker_ctrl(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.runner != "worker" or "worker_start" not in caps.ops:
        return False, "临时实例未运行常驻 worker，不支持远程启停与限流 worker"
    return True, ""


def _check_fleet_usage(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.runner != "worker" or caps.tenancy == "ephemeral":
        return False, "临时实例为个人付费算力，不进入组内使用记录（用量按规格单独记在「我的 Colab」）"
    if caps.tenancy == "personal":
        return False, "个人私有主机严格隔离，不进入组内公开使用记录，仅机主本人可见"
    if caps.tenancy == "owner_shared":
        return False, "个人共享主机归属机主个人，不进入组内公开使用记录，仅机主本人可见"
    if caps.tenancy == "member_auto":
        return False, "组员自动接入主机由组内服务器探测单独记账，不按常规主机重复纳入"
    if caps.source == "guest":
        return False, "同盘借用中服务器由组内服务器探测按借用方记账，不重复按常规主机记入"
    return True, ""


def _check_gpu_idle_tight(caps: HostCaps, _rt: HostRuntime | None) -> tuple[bool, str]:
    if caps.billing == "hourly":
        return True, ""
    return False, "常驻主机不按小时/CU 计费，沿用项目默认 gpu_idle 门槛"


FEATURE_NEEDS: dict[str, FeatureSpec] = {
    "queue": FeatureSpec(
        "清单排队与多车道",
        "通过 worker 登记清单文件并按 par 并行调度",
        lambda c, _rt: _need_worker(c, "临时实例未运行 worker，请通过客户端任务命令提交运行"),
    ),
    "deps_local": FeatureSpec(
        "同机任务依赖（after=）",
        "在同一台主机上按 after= 依赖自动顺序放行",
        lambda c, _rt: _need_worker(c, "当前仅支持客户端顺序执行，不支持 worker 依赖图（after=）"),
    ),
    "deps_cross_host": FeatureSpec(
        "跨主机任务依赖（after=）",
        "跨多台主机（含共享盘、独立 SSH、出站 Agent 与临时实例上游）经共享盘或看板中转 deps_board 追踪 after= 前置任务状态",
        _check_deps_cross_host,
    ),
    "needs_local": FeatureSpec(
        "本地依赖缓存（needs=）",
        "开跑前将大文件拷贝到本地盘并校验完整性",
        lambda c, _rt: _need_worker(c, "临时实例无常驻本地缓存目录，不支持本地依赖（needs=）"),
    ),
    "gang_local": FeatureSpec(
        "同机成组起跑（gang=）",
        "同机多任务按 gang= 预留资源并同步起跑",
        lambda c, _rt: _need_worker(c, "临时实例不支持成组起跑（gang=）"),
    ),
    "gang_cross_host": FeatureSpec(
        "跨主机成组起跑（gang=）",
        "跨多台共享盘主机同步起跑与联动终止",
        _check_gang_cross_host,
    ),
    "pool_claim": FeatureSpec(
        "共享清单逐行认领",
        "从算力池或同盘域（domain）共享队列自动逐行认领任务",
        _check_pool_claim,
    ),
    "pool_join": FeatureSpec(
        "加入共有算力池",
        "作为常驻共享盘节点加入 [pools.*] 共有算力池",
        _check_pool_join,
    ),
    "pause": FeatureSpec(
        "暂停 / 优先 / drain 临时指令",
        "按项目或主机下发 pause / focus / drain 调度指令",
        _check_pause,
    ),
    "job_kill": FeatureSpec(
        "单任务受控终止（queue kill）",
        "通过看板或 CLI 终止单个运行中任务",
        _check_job_kill,
    ),
    "job_retry": FeatureSpec(
        "失败任务受控重跑（queue retry）",
        "清除失败/冻结标记使任务重新进入排队",
        _check_job_retry,
    ),
    "job_log": FeatureSpec(
        "在线查看任务日志（queue log）",
        "远程读取指定任务的完整或尾部日志",
        _check_job_log,
    ),
    "admit_resource": FeatureSpec(
        "显存 / 内存 / CPU 自动准入",
        "按历史用量估计与实时余量决定是否放行",
        lambda c, _rt: _need_worker(c, "临时实例未运行 worker，不做显存/内存/CPU 自动准入记账"),
    ),
    "deadline_admit": FeatureSpec(
        "到期前截止准入",
        "在租期或借用截止前自动拦截预计跑不完的任务",
        _check_deadline_admit,
    ),
    "fair_share": FeatureSpec(
        "跨主机公平份额",
        "按项目与人员权重跨主机衰减累计卡时并公平排位",
        _check_fair_share,
    ),
    "platform_renew": FeatureSpec(
        "平台续租与开关机",
        "经看板对 SCM 平台服务器执行续租、开关机与换人",
        _check_platform_renew,
    ),
    "lease_remind": FeatureSpec(
        "租期 / 时长到期提醒",
        "在到期前按阈值推送续租或保存产物提醒",
        _check_lease_remind,
    ),
    "keepalive": FeatureSpec(
        "worker 自动 GPU 保活",
        "空闲时自动启保活、任务要卡时自动停保活",
        _check_keepalive,
    ),
    "disk_scan_shared": FeatureSpec(
        "共享盘用量扫描",
        "按项目与人员周期扫描集群共享盘目录与增长告警",
        _check_disk_scan_shared,
    ),
    "disk_scan_work": FeatureSpec(
        "本机工作盘扫描与闸门",
        "扫描独立主机工作目录并在余量过低时暂停放行",
        _check_disk_scan_work,
    ),
    "worker_ctrl": FeatureSpec(
        "远程启停 / 限流 worker",
        "经看板或 CLI 部署、重启、停止或按 tag 限流 worker",
        _check_worker_ctrl,
    ),
    "compute_scope": FeatureSpec(
        "项目可用算力范围管控",
        "在项目「可用算力」中勾选或排除目标主机",
        lambda c, _rt: (
            (False, "临时实例按项目临时启动，不通过项目可用算力范围开关控制")
            if (c.runner != "worker" or c.source == "ephemeral")
            else (True, "")
        ),
    ),
    "fleet_usage": FeatureSpec(
        "纳入组内使用记录",
        "按小时采样记录整机与按人实验占比进组内使用记录（仅公共固定机与 SCM 自用机，严格排除个人机与临时实例）",
        _check_fleet_usage,
    ),
    "task_env": FeatureSpec(
        "统一任务环境变量（$LABMON_PROJ / $LABMON_SHARED）",
        "统一 worker 执行端为任务注入只读项目目录与共享盘根路径环境变量（推模式 Notebook track / attach 不拉起子进程）",
        lambda c, _rt: (
            (True, "")
            if c.runner == "worker"
            else (False, "该临时实例为推模式（Notebook track / attach），不经 worker 拉起子进程，不自动注入 $LABMON_PROJ / $LABMON_SHARED；需统一队列与环境变量请改用 `labmon colab launch worker`")
        ),
    ),
    "gpu_idle_tight": FeatureSpec(
        "按 CU 速率收紧 GPU 空转告警",
        "按时/按 CU 计费临时实例启用收紧版 gpu_idle 门槛并附止损释放建议",
        _check_gpu_idle_tight,
    ),
}


def supports(caps: HostCaps, feature: str, *, runtime: HostRuntime | None = None) -> tuple[bool, str]:
    """查询能力 caps 是否支持功能 feature（唯一实现）：返回 (是否支持, 不支持时的自然中文原因)。
    支持 FEATURE_NEEDS 登记项及动态操作键 `queue_ops:<op>`；未知功能名直接抛出 KeyError。"""
    if feature.startswith("queue_ops:"):
        op = feature.split(":", 1)[1].strip()
        if not op:
            raise KeyError(f"空队列操作名：{feature!r}")
        if op in caps.ops:
            return True, ""
        link_name = LINK_LABELS.get(caps.link, caps.link)
        return False, f"当前连通方式（{link_name}）不支持远程操作 {op}"
    spec = FEATURE_NEEDS.get(feature)
    if spec is None:
        raise KeyError(f"未在 FEATURE_NEEDS 登记的功能：{feature!r}")
    ok, why = spec.check(caps, runtime)
    if ok:
        return True, ""
    return False, why or f"当前主机不支持「{spec.label}」"


def host_features(caps: HostCaps, *, runtime: HostRuntime | None = None) -> list[dict]:
    """按 FEATURE_NEEDS 顺序生成主机能力明细列表（唯一实现，#690 U4）：
    每项为 {key, label, desc, ok, why}，供主机详情「这台能做什么」、API 与集成测试复用。"""
    out: list[dict] = []
    for key, spec in FEATURE_NEEDS.items():
        ok, why = supports(caps, key, runtime=runtime)
        out.append({
            "key": key,
            "label": spec.label,
            "desc": spec.desc,
            "ok": ok,
            "why": why,
        })
    return out


def host_unsupported(caps: HostCaps, *, runtime: HostRuntime | None = None) -> dict[str, str]:
    """仅返回不支持项的 {feature_key: 自然中文原因}（唯一实现，#690 U4）：
    随 attach_caps 写入快照主机条目（不含时间戳、零 ETag 抖动），前端结合 feature_meta() 还原完整能力清单与禁用提示。"""
    out: dict[str, str] = {}
    for key in FEATURE_NEEDS:
        ok, why = supports(caps, key, runtime=runtime)
        if not ok:
            out[key] = why
    return out


def feature_meta() -> list[dict]:
    """返回 FEATURE_NEEDS 的只读元数据列表 [{k, label, desc}, ...]（供 collect._py_consts 一次性注入前端 common.js）。"""
    return [
        {"k": key, "label": spec.label, "desc": spec.desc}
        for key, spec in FEATURE_NEEDS.items()
    ]


# 10 类正交主机档案在文档能力矩阵表头中的短名（顺序与 CAP_PROFILES 严格一致）
CAP_PROFILE_SHORT: dict[str, str] = {
    "scm_self": "自用集群机",
    "member_auto": "组员自动机",
    "guest_borrow": "同盘借来机",
    "swap_borrow": "换人借用机",
    "pub_standalone_ssh": "公共独立 SSH",
    "personal_agent_mac": "个人 Agent Mac",
    "personal_agent_win": "个人共享 Win",
    "leased_other": "外租独立机",
    "pool_member": "算力池成员",
    "colab_ephemeral": "Colab 临时机",
    "colab_agent": "Colab(Agent)",
}


def render_caps_matrix_md() -> str:
    """由 FEATURE_NEEDS + CAP_PROFILES + supports() 单源生成 Markdown 主机能力对照表（#690 U4 防漂移）。"""
    profiles = list(CAP_PROFILES.values())
    headers = ["功能（`FEATURE_NEEDS`）"] + [CAP_PROFILE_SHORT.get(p.name, p.label) for p in profiles]
    lines = [
        "| " + " | ".join(headers) + " |",
        "| --- | " + " | ".join([":---:"] * len(profiles)) + " |",
    ]
    prof_caps = [
        (
            host_caps(p.cfg, pool_map=p.pool_map),
            host_runtime({**p.cfg, "status": p.runtime_status}),
        )
        for p in profiles
    ]
    for key, spec in FEATURE_NEEDS.items():
        cells = [f"`{key}` {spec.label}"]
        for c, rt in prof_caps:
            ok, _ = supports(c, key, runtime=rt)
            cells.append("✓" if ok else "—")
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


# ---------------- 标准能力档案夹具 CAP_PROFILES ----------------

@dataclass(frozen=True)
class CapProfile:
    """正交主机能力档案（供矩阵元测试与真实上游集成断言复用）。"""
    name: str
    label: str
    cfg: dict
    pool_map: dict[str, dict] | None = None
    runtime_status: dict | None = None
    pool_label: str | None = None
    holder: str | None = None


_SAMPLE_POOL_MAP: dict[str, dict] = {
    "main": {
        "id": "main",
        "host_id": "pool:main",
        "label": "公共池",
        "hosts": ["srv-pool-1"],
        "active_hosts": ["srv-pool-1"],
        "members": ["*"],
        "exclusive": True,
        "worker_home": "/data/labmon/labmon",
        "member_weights": {},
    },
}

CAP_PROFILES: dict[str, CapProfile] = {
    "scm_self": CapProfile(
        name="scm_self",
        label="共享盘常驻自用机（常见默认）",
        cfg={
            "id": "srv-self",
            "label": "srv-self（A6000）",
            "ssh": "u@10.0.0.1",
            "platform_kind": "scm",
            "platform": "http://192.0.2.10/",
            "platform_job": "job-self",
            "lease_days": 7,
            "data_root": "/data/labmon",
            "worker_home": "/data/labmon/labmon",
        },
        runtime_status={"info": {"nproc": 16, "gpus": [{"i": 0, "uuid": "GPU-1", "name": "A6000"}]}},
    ),
    "member_auto": CapProfile(
        name="member_auto",
        label="组员本人自动接入机",
        cfg={
            "id": "srv-member",
            "label": "srv-member（Bob）",
            "ssh": "u@10.0.0.2",
            "platform_kind": "scm",
            "lease_days": 7,
            "share": "private",
            "users": ["bob"],
            "member_auto": True,
            "member_account": "bob",
            "member_holder": "Bob",
            "data_root": "/data/labmon",
            "worker_home": "/data/labmon/labmon",
        },
        runtime_status={"info": {"nproc": 16, "gpus": [{"i": 0, "uuid": "GPU-2", "name": "A6000"}]}},
    ),
    "guest_borrow": CapProfile(
        name="guest_borrow",
        label="同盘借来机",
        cfg={
            "id": "srv-borrow",
            "label": "srv-borrow（借 Carol）",
            "ssh": "u@10.0.0.3",
            "platform_kind": "scm",
            "lease_days": 7,
            "data_root": "/data/labmon",
            "worker_home": "/data/labmon/labmon",
            "borrow": {"holder": "Carol", "since": 1700000000.0, "until": 1700028800.0, "for": ["proj-a"], "light": False},
        },
        runtime_status={"info": {"nproc": 16, "gpus": [{"i": 0, "uuid": "GPU-3", "name": "A6000"}]}},
        holder="Carol",
    ),
    "swap_borrow": CapProfile(
        name="swap_borrow",
        label="换人方式借用的共享盘主机",
        cfg={
            "id": "srv-swap",
            "label": "srv-swap（换自 Dave）",
            "ssh": "u@10.0.0.5",
            "platform_kind": "scm",
            "platform": "http://192.0.2.10/",
            "platform_job": "job-swap",
            "lease_days": 7,
            "data_root": "/data/labmon",
            "worker_home": "/data/labmon/labmon",
            "borrow": {"holder": "Dave", "since": None, "until": 1700028800.0, "for": None, "swap": True},
        },
        runtime_status={"info": {"nproc": 16, "gpus": [{"i": 0, "uuid": "GPU-S", "name": "A6000"}]}},
        holder="Dave",
    ),
    "pub_standalone_ssh": CapProfile(
        name="pub_standalone_ssh",
        label="公共固定独立 SSH 主机",
        cfg={
            "id": "ext-pub",
            "label": "ext-pub（4090）",
            "ssh": "u@203.0.113.10",
            "standalone": True,
            "platform_kind": "none",
            "share": "private",
            "users": ["alice", "bob"],
            "data_root": "/srv/labmon",
        },
        runtime_status={"info": {"nproc": 32, "gpus": [{"i": 0, "uuid": "GPU-4", "name": "RTX 4090"}]}},
    ),
    "personal_agent_mac": CapProfile(
        name="personal_agent_mac",
        label="个人 Agent macOS（Apple Silicon MPS）",
        cfg={
            "id": "mac-bob",
            "label": "Bob Mac",
            "transport": "agent",
            "standalone": True,
            "platform_kind": "none",
            "share": "private",
            "owner": "bob",
            "users": ["bob"],
            "data_root": "~/.local/share/labmon/work",
        },
        runtime_status={
            "info": {
                "os": "darwin",
                "nproc": 12,
                "gpus": [{"i": 0, "uuid": "mps-0", "name": "Apple Silicon (MPS)", "backend": "mps"}],
            },
        },
    ),
    "personal_agent_win": CapProfile(
        name="personal_agent_win",
        label="个人共享 Agent Windows 主机",
        cfg={
            "id": "win-bob",
            "label": "Bob Win",
            "transport": "agent",
            "standalone": True,
            "platform_kind": "none",
            "share": "private",
            "owner": "bob",
            "users": ["bob", "alice"],
            "data_root": "D:/labmon",
        },
        runtime_status={
            "info": {
                "os": "windows",
                "nproc": 16,
                "gpus": [{"i": 0, "uuid": "GPU-W", "name": "RTX 4080"}],
            },
        },
    ),
    "leased_other": CapProfile(
        name="leased_other",
        label="外平台租用独立 SSH 主机",
        cfg={
            "id": "rent-a",
            "label": "外租 4090",
            "ssh": "u@203.0.113.20",
            "standalone": True,
            "platform_kind": "other",
            "lease_until": "2026-12-20 18:00",
            "share": "private",
            "data_root": "/root/labmon",
        },
        runtime_status={"info": {"nproc": 16, "gpus": [{"i": 0, "uuid": "GPU-R", "name": "RTX 4090"}]}},
    ),
    "pool_member": CapProfile(
        name="pool_member",
        label="共有算力池成员主机",
        cfg={
            "id": "srv-pool-1",
            "label": "srv-pool-1（A6000）",
            "ssh": "u@10.0.0.4",
            "platform_kind": "scm",
            "platform": "http://192.0.2.10/",
            "platform_job": "job-pool",
            "lease_days": 7,
            "share": "pool",
            "users": ["*"],
            "data_root": "/data/labmon",
            "worker_home": "/data/labmon/labmon",
        },
        pool_map=_SAMPLE_POOL_MAP,
        runtime_status={"info": {"nproc": 16, "gpus": [{"i": 0, "uuid": "GPU-P", "name": "A6000"}]}},
        pool_label="公共池",
    ),
    "colab_ephemeral": CapProfile(
        name="colab_ephemeral",
        label="Colab 推模式临时实例",
        cfg={
            "id": "colab-l4-1",
            "label": "Colab L4",
            "ephemeral": True,
            "project": "proj-a",
            "accel": "L4",
            "spec": "L4",
            "cu_rate": 1.96,
            "started_at": 1700000000.0,
            "ttl_end": 1700086400.0,
        },
        runtime_status={"info": {"nproc": 12, "gpus": [{"i": 0, "uuid": "GPU-C", "name": "NVIDIA L4"}]}},
    ),
    "colab_agent": CapProfile(
        name="colab_agent",
        label="Colab 临时 Agent 统一 worker 实例",
        cfg={
            "id": "colab-a100-1",
            "label": "Colab A100（worker）",
            "ephemeral": True,
            "transport": "agent",
            "mode": "agent",
            "project": "proj-a",
            "worker_home": "/tmp/labmon/colab-a100-1/labmon",
            "data_root": "/tmp/labmon/colab-a100-1",
            "accel": "A100",
            "spec": "A100",
            "cu_rate": 11.77,
            "started_at": 1700000000.0,
            "ttl_end": 1700086400.0,
        },
        runtime_status={"info": {"os": "linux", "nproc": 12, "gpus": [{"i": 0, "uuid": "GPU-CA", "name": "NVIDIA A100-SXM4-40GB"}]}},
    ),
}

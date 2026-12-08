"""worker 基础常量、环境变量路径、文件与锁、JSONL 与通用辅助函数（Python 3.8 标准库）。"""
import bisect
import contextlib
import glob
import json
import os
import re
import subprocess
import time
from pathlib import PurePosixPath

from . import osutil as _OS
from . import pure as _P
from .pure import (  # noqa: F401 — 经 common 与包顶层兼容导出
    DEPS_BOARD_STALE_S,
    GIB,
    GROUP_RE,
    HOLD_RE,
    IDLE_REG_S,
    NAME_RE,
    OVER_FRAC,
    OVER_MIN_S,
    PAR_MAX,
    PAR_RE,
    POOL,
    STALE_S as STATUS_STALE_S,
    fmt_tz_time,
    is_hold,
    local_tz_offset,
    overrun_left,
    parse_iso_time,
    parse_tz_offset,
)

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOME = os.path.expanduser(os.environ.get("LABMON_HOME") or BASE_DIR)


TICK = float(os.environ.get("LABMON_TICK", "10"))


TICK_SLOW_S = 60         # 一轮 tick 超过这么久就在 worker.log 记一行各阶段耗时（STALE_S 的三分之一：再慢看板就要等不到状态，#599）


class Laps:
    """一轮里各阶段的耗时（单调时钟）：lap("推演") 记下从上一个打点到现在；text() 按耗时从多到少写成一句，给 worker.log 定位慢在哪一段（#599）。"""

    def __init__(self):
        self.t0 = self.t = time.monotonic()
        self.parts = []

    def __call__(self, name):
        now = time.monotonic()
        self.parts.append((name, now - self.t))
        self.t = now

    def total(self):
        return self.t - self.t0

    def text(self):
        return "、".join("%s %.0f 秒" % (n, s) for n, s in sorted(self.parts, key=lambda x: -x[1]) if s >= 0.5) or "各阶段都不到 1 秒"


KA_CHECK_S = 3 * TICK    # 空闲时多久看一次要不要拉起保活


KA_BIN = os.environ.get("KA_BIN", os.path.join(HOME, "keepalive", "bin"))   # 保活的配置 ka.env 所在目录（主机清单的 ka_bin）


KA_ENV = os.path.join(KA_BIN, "ka.env")


KA_SH = os.environ.get("KA_SH") or os.path.join(BASE_DIR, "ka.sh")   # 停启保活的脚本：与 worker 一起发来的那份（#105）


PROC = os.environ.get("LABMON_PROC", "/proc")          # 只用于统计用量；测试时指向假目录


CG = os.environ.get("LABMON_CGROUP", "/sys/fs/cgroup")


DATA_ROOT = os.path.expanduser(os.environ.get("LABMON_DATA_ROOT") or os.path.dirname(HOME.rstrip("/\\")))  # 工作根目录（优先 LABMON_DATA_ROOT，兼容旧反推）


LOCAL = os.path.expanduser(os.environ.get("LABMON_LOCAL") or _OS.default_local_dir())   # 本地临时目录：单格临时、项目缓存、单元申请


ROOTFS = os.environ.get("LABMON_ROOTFS") or _OS.default_rootfs()           # 容器根盘（续租、容器重启会清空）：开机以来的新写入按它算、扫它（LocalDisk）；测试指到假目录


SLOTS = os.environ.get("LABMON_SLOTS", os.path.join(LOCAL, "slots"))   # 单元申请的交换目录：容器本地盘，不走 NFS


GATE = 0.9               # 容器里收不回的内存（mem.anon，不算页缓存）超过上限的这个比例就停止放行


FAILCNT_WIN_S = 300      # 高压期间容器 memory.failcnt 事件的聚合折叠时间窗（秒）：每窗最多记一条带累计增量的摘要（#262）


DISK_WARN_GB = 20.0      # 独立主机本地盘预警线（GiB）


DISK_STOP_GB = 10.0      # 独立主机本地盘准入停止线（GiB，0 关闭）


DISK_HYST_GB = 2.0       # 磁盘闸门滞回恢复带宽（GiB）：余量回升至 stop+2 且占用降至 quota-2 才自动解除


UNACCT_VRAM_MB = 512.0   # 未归因显存差额扣减门槛（MB，#114）：>= 512 MB 才扣进 other["vram"]，过滤驱动/桌面合成器底噪


UNACCT_BUSY_MB = 1536.0  # 外部活跃占卡显存触发门槛（MB，1.5 GiB，#114）：达到即视为外部活跃占卡，默认整卡暂停放新任务


UNACCT_CLEAR_MB = 1024.0 # 外部活跃占卡显存滞回解除门槛（MB，1.0 GiB，#114）：降至其下且利用率冷却才解除，防边缘抖动


UNACCT_UTIL_HOT = 15.0   # 无可见 GPU 进程时外部活跃占卡利用率触发门槛（%，#114）


UNACCT_UTIL_COOL = 5.0   # 外部活跃占卡利用率滞回解除门槛（%，#114）


MACOS_RESERVE_CPUS = 2   # macOS 桌面默认保留核数（#114）：避免实验把笔记本 CPU 吃死，可经 cpu_quota 覆盖


CFS_HEADROOM_FRAC = 0.08  # Linux CFS 容器 CPU 配额安全留白比例（#301）：吸收多任务 100ms 周期抖动与系统开销


CFS_HEADROOM_MIN = 1     # Linux CFS 容器 CPU 配额安全留白下限（核，低配容器记账上限仍保底 1 核，#301）


MPS_MEM_FRAC = 0.65      # Apple Silicon MPS 逻辑卡默认显存上限占统一内存比例（#114）


MPS_MEM_RESERVE_GIB = 4.0  # Apple Silicon MPS 逻辑卡默认至少为 macOS 系统保留的统一内存（GiB，#114）


WAIT_CAP_S = 1800        # 缺省：请求卡在资源上等了这么久，排在它后面的就不能再越过它，只能回填（预计在它放行前跑完的才放）；sched.json 的 wait_cap_min 可改


STARVE_S = 4 * 3600      # 防饿死：请求等了这么久（不少于 wait_cap），排到所有没等这么久的前面（公平份额更优先的也不例外）；还卡在资源上就成屏障，
                         # 前后的都只许回填（admit，#586）。只防长期饿死，等得短时仍按公平份额排


HALF_LIFE_S = 86400      # 缺省：项目之间比的 GPU 用量（卡·时）按这个半衰期衰减；sched.json 的 half_life_h 可改


DEFAULT_CHARGE_MIN = 30  # 无估时任务（dur is None）在公平份额放行预记（charge）与在跑未来预计段使用的保守默认时长（分钟，#797）


ONCE_HOLD_S = 1800       # 不带 --host 的 pause --now 下的“只停一次”：等全局暂停随 sched.json 送到才删，最多挡这么久（看板约 1 分钟一轮）


POLICY = {"cap": WAIT_CAP_S, "hl": HALF_LIFE_S, "w": {}, "own": {}}   # 调度设置的缺省（policy 读 sched.json 覆盖）：w 为各项目权重，不写为 1；own 为项目 → 人员键，没写的项目合起来算一个人


PEER_EVERY = 60          # 别的主机在跑的任务（各自状态里的 share.run，公平份额要算上）多久重读一次


PEER_EVERY_POOL = 15     # 共有算力池内跨主机状态重读周期（秒，复用 fsig 跳过未变文件，#797）


DEP_STALE_S = 86400      # 别的主机 worker 不在（状态没更新、也没 worker stop）这么久以内，它清单里没跑完的照样算还会跑：续租、重启时等它的不误报找不到


DEP_MISS_S = 120         # 依赖等的任务哪里都找不到要持续这么久才报找不到（#56）：两边清单同时加行时，被等的那台还没认出、或这台读别的主机状态的缓存（PEER_EVERY）还是旧的


MISS_NOTE = "还没在哪台主机的清单里见到它，刚加的行要等那台 worker 认出；%d 分钟后仍没有就报找不到" % (DEP_MISS_S // 60)   # 时限内的等待原因（dep_block）


# 成组（清单行尾 gang=组名:人数，#180）：几台主机上的成员都留好资源再一起开跑、一个失败或停下其余的跟着停。各台只经共享盘上各自的 gang.json 交换状态
GANG_FRESH_S = 60        # 同伴写的“资源已留好”（gang.json 的 ready，按文件里那台自己写的时刻）这么久以内才算此刻就绪：都就绪才一起开跑


GANG_JOIN_S = 90         # 同组成员开跑时刻相差这么久以内算同一次开跑：同伴已开跑这么久以内、这边留好了就跟上；一起停、结果都按同一次认


GANG_LATE_S = 180        # 开跑这么久同伴还没跟着开跑（它留的资源刚被占了、清单刚被暂停、worker 没了）：按停法停下、重新排队


GANG_SOON_S = 120        # 成员只在组里预计这么久内就能一起开跑时才算要卡（停保活）；等得久的保活照开


GANG_KEEP_S = 86400      # gang.json 里结束的记录留这么久：同伴按它认同一次开跑的结果（worker 重启时读回）


GUEST_QUIET_S = 600      # 借来的主机上对方的用量回到预留以内后，这么久内那部分（那张卡、内存、CPU）仍不放新任务（对方可能接着跑下一个）


GUEST_STUCK_S = 600      # 借来的主机上对方持续超出预留（含冷却期）满这么久后，纳入推演与依赖链唤醒（depchain）视作持续受阻（过滤短抖动，#333）


GUEST_RAM_HOT = 2        # 借来的主机：对方内存连着几轮超出滞回上限才算超出预留（与 cpu_hot >= 2 对称，挡住单轮抖动）


GUEST_RAM_HYST_MIN = 0.5 # 借来的主机：对方内存超出预留判定的最小滞回缓冲（GiB）


GUEST_RAM_HYST_FRAC = 0.1  # 借来的主机：对方内存超出预留判定的相对滞回比例（相对 keep["ram"]）


GUEST_CPU_HOT = 2        # 借来的主机：对方 CPU 连着几轮超出滞回上限才算超出预留（与 GUEST_RAM_HOT 对称，挡住刚停保活等单轮尖峰）


GUEST_CPU_HYST_MIN = 0.5 # 借来的主机：对方 CPU 超出预留判定的最小滞回缓冲（核）


GUEST_CPU_HYST_FRAC = 0.2  # 借来的主机：对方 CPU 超出预留判定的相对滞回比例（相对 keep["cpu"]）


GUEST_CPU_HEAVY_FRAC = 0.4  # 借来的主机：对方未占 GPU 时，单方 CPU 占容器记账上限达到此比例视为重载、触发整机退让


GUEST_CPU_TIGHT_FRAC = 0.8  # 借来的主机：整机 CPU 已用占容器记账上限达到此比例（或容器 CPU 限流）视为整机紧张、触发整机退让


TIGHT_FREE_MB = 1024     # 借来的主机：对方超出预留、某卡空闲显存不到这么多时算快撞上限（提醒，不停正在跑的）


TIGHT_MEM = 0.95         # 借来的主机：对方超出预留、容器里收不回的内存（不算页缓存）到上限的这个比例时算快撞上限


SHARED_CAP = "shq1"      # 认得算力池共享队列逐行认领协议（清单锁内认领、attempt 隔离、待核验，#581）的 worker 在状态 caps 里报它
CLAIM_CAP = "shq2"       # 认得 sched.json 的 claim（从哪几个池的共享清单、只领哪些项目的行，#671）：看板只给报了它的借来主机下发借用来源
DOMAIN_CAP = "dom1"      # 认得域的共享清单（hosts/domain/shared，认领来源 DOMAIN，#671 B4）：看板只给报了它的主机下发域来源
DEPS_BOARD_CAP = "deps1" # 认得看板中转跨主机依赖快照 deps_board.json（#690 X1 / #731）
DEPS_ANY_CAP = "deps2"   # 在 todo 中区分 after= 与 afterany=（存在纯 afterany= 时附 deps_any，#870）
CAPS = (SHARED_CAP, CLAIM_CAP, DOMAIN_CAP, DEPS_BOARD_CAP, DEPS_ANY_CAP)   # worker 状态的 caps：这版 worker 会的协议，add 到共享清单入口前核对
SHQ_FC_HYST_S = 600      # 共享清单的积压推演机（#581，按池选一台）：现任在本池各条里最早能接一行的时刻（shared_lists[].next）比最早的那台晚不过这么多就不换，免得每轮来回换（pure.backlog_host）
POOL_HOLD_BUCKET_S = 60  # 共有算力池多机单点预约排空（#798）：跨机预计等待秒数按 60 秒向上分桶（0 保持 0），消除 15s 同步差引起的微差乒乓
POOL_HOLD_HYST_S = 120   # 共有算力池多机单点预约排空滞回缓冲（秒，#798）：现任仍在候选中且预计等待不比最快候补晚超 2 分钟（且最快候补未立即可用）时不换机
SQUEEZE_MAX = 2          # 同一任务被挤掉（借来的主机上被对方挤掉、或同卡让出显存的任务回卡，#582）后重新排队的次数上限，再被挤掉就记失败


GUEST_ADJ = 1000         # 借来的主机上我们任务的 oom_score_adj：撞容器内存上限时内核先杀我们的，不杀对方的


CUDA_OOM = re.compile(r"CUDA out of memory|OutOfMemoryError|CUDA error: out of memory|CUBLAS_STATUS_ALLOC_FAILED|MPS backend out of memory")


VOID_CPU = 1.0           # 整机独占时 labmon 之外的进程占这么多核算打扰


IDLE_CORES = 0.2         # 不用卡、平均不到这么多核的任务（如等单元放行的监督进程）：整机独占不等它，也不算打扰


VOID_KEEP_S = 86400      # 作废记录在状态里留这么久（看板据此告诉实验会话）


KILL_GRACE_S = 10        # 受控人工终止（#340）：SIGTERM 后宽限秒数，超时仍存活再升级 SIGKILL


KILL_EXPIRE_S = 300      # 受控人工终止请求文件（kills.json）未消费条目的过期清理秒数


HIST_N = 5               # 估计值看同类任务最近几次


HIST_RESET_KEEP_S = 90 * 86400   # 历史峰值水印（hist_reset.json，#300）陈旧规则保留期（90 天）


OUTLIER_DROP_N = 3       # 内存/显存连续至少这么多次跑成功（ran_ok）且峰值均低于窗口最大值的 OUTLIER_DROP_FRAC 时，淘汰旧离群高点（peak_rows，#294）


OUTLIER_DROP_FRAC = 0.5  # 连续瘦身离群淘汰的比例门槛（严格低于窗口全量最大值的 50%，#294）


HINT_GUARD_MULT = 2.0    # 跨模型复用同 tag 且无自身 tag_name 精确历史时，显式 vram=/ram= 显著高于粗粒度旧历史估算值的倍率门槛（#785）


HINT_GUARD_VRAM_GB = 4.0 # 跨模型粗粒度历史显存保守保护的绝对差值门槛（GiB，#785）：vram >= 2×hist 且 vram − hist >= 4 GiB 时按显式 vram= 保守估算


HINT_GUARD_RAM_GB = 8.0  # 跨模型粗粒度历史内存保守保护的绝对差值门槛（GiB，#785）：ram >= 2×hist 且 ram − hist >= 8 GiB 时按显式 ram= 保守估算


RATIO_N = 20             # 借来的 实际/估时 比值（同 tag、同前缀、同一清单、本项目）各看最近这么多个跑成功的任务


RATIO_OK = (1 / 3, 3.0)  # 实际/估时 在这个范围里才算当时的估时可信：才拿它的比值折算改过的估时（#134：一次写错的 est_min=3 把比值抬到 ×11）；借给别的名字时不在里面的另看 borrowable（#139）


DUR_MARGIN = 1.2         # 回填与截止前（续租、约定归还）的准入：预计时长再乘这么多（估时偏一点是常事，跑不完这一格就白跑）；截止另与同类最长的一次取大（with_cut）


CUT_EST_MARGIN = 1.5     # 截止前的准入：时长只来自清单估时或别的型号的记录时乘这么多（更没把握，#139）


UTIL_WIN_S = 600         # 各卡利用率取近这么久的平均（状态的 util10，fit 列出来看；吃满程度 gpu_busy 的 m10 同一个长度）


BUSY_WIN_S = 3600        # 各卡「吃满程度」（只有保活时按 0）留近这么久的样本：状态 gpu_busy 的 h1（页面主数字，#51）


UTIL_LOW = 50            # 卡近 UTIL_WIN_S 的利用率低于这个 %，且上面在跑的被 CPU 卡住时，先加核、不在这张卡上开新车道（gpu_slack，#35、#37）


CPU_BOUND_FRAC = 0.9     # 在跑任务近 CPU_FIT_WARM_S 各 1 分钟窗口核数的平均不少于给它的核数的这么多，算被 CPU 卡住、可能给少了（cpu_fit 的 low）


CPU_SPARE_FRAC, CPU_SPARE_MIN = 0.5, 1.0   # cpu_fit 的 high 告警：写了 cpus= 的在跑任务整段 1 分钟峰值不到给的核数的这么多、且少至少这么多核，算给多了（#46）；cpu_shrink 也复用 CPU_SPARE_MIN（至少小 1 核才收敛，#292）


CPU_SHRINK_N = 1         # 写了 cpus= 的同类至少这么多条有效样本（完赛/跑满 5 分钟历史或满 CPU_LIVE_SHRINK_S 在跑轨迹）且按实测峰值加裕量至少少 CPU_SPARE_MIN 核时，没开跑的连续收敛记账（cpu_shrink，#91、#292）


UTIL_FULL = 90           # 卡近 UTIL_WIN_S 的利用率不低于这个 % 算吃满：并行清单往上加行、调 par 提示都不往它上面放（Worker.local_cards，#43；同卡 1 条车道常只到六七成，3–4 条才近满）
UTIL_FULL_CLEAR = 85     # 吃满的卡降到这个 % 以下才算又有余量（滞回，util_full，#579）：免得 10 分钟平均贴着 UTIL_FULL 摆动时加行门槛与推演的预计完工来回翻


PAR_GAIN_MIN_S = 900     # 调 par 提示（forecast.par_hints，#671 PR3）：清单还没开跑的行按推演至少早这么久跑完才提示（早得更少不值得叫醒会话改清单）；推不出早多少的照提示


NEAR_TOL = 0.25          # 按同卡并行数挑记录（near）：与 k 按比例的差 |c − k| / k 在最接近的那条再多这么多以内算同一档（#138：1 条与 2 条并行分开）


CONC_MAX = 12           # 按同卡并行数挑同类记录（duration 的 k）时封顶到这么多（推演里查表、缓存用）


FORECAST_S = 7 * 86400   # 推演（simulate）往后排多远


FORECAST_EVERY = 120     # 推演的输入没变时多久重算一次（在跑的超了预计，后面的跟着往后挪）


DURK_MAX = 20000         # dur_k 的缓存最多留几条（各条按用到的历史组自己失效，不随历史整份清；多了整份清一次）
FORECAST_BUDGET_S = 30   # 一轮推演（forecast）的时间预算（兜底，#598）：主推演做完一遍后已超过它，就不再做依赖收敛的后几遍、
                         # 先把这一轮的状态写出去（看板 3 分钟不见新状态就当 worker 不在）


PEAK_WIN = 60            # 任务的核数、读写峰值按这么长的窗口算（1 分钟峰值；窗口满了结一次，沿用每轮的采样）


PRESS_WIN = 60           # 主机的 CPU 限流、共享盘延迟、本地盘忙碌，“此刻”取近这么久的计数差


PRESS_EVERY = 300        # 多久往 press.jsonl 记一行这段时间的聚合值（共享盘延迟基线的历史）


PRESS_KEEP_S = 14 * 86400   # press.jsonl 留多久，也是基线看的范围


THR_HOT = 25.0           # 近 1 分钟被配额限流的周期占比（%）不低于它，算这台在限流（thr_step；状态的 throttle，#39）


THR_COOL = 10.0          # 限流中降到它以下才算缓过来（滞回，免得在门槛上来回跳）


THR_HOLD_S = 600         # 限流持续满这么久，状态的 throttle 标 alert（看板据此告警）


CPU_OVER_RATIO, CPU_OVER_MIN = 1.5, 1.0   # 任务 1 分钟窗口核数 ≥ 给的核数（LABMON_CPUS）× 这么多倍、且多出至少这么多核，算超核（cpu_over）


IO_SLOW_MS = 20          # 共享盘每次读写的执行时间（ms）：基线不低于它，历史不够时就用它（#4 维护者定）


IO_BASE_N = 288          # 基线至少要这么多个有读写的 5 分钟样本（约一天），不够时取 IO_SLOW_MS


IO_MIN_OPS = 2           # 共享盘每秒读写不到这么多次时不判慢、也不进基线：几个 worker 每 10 秒写一次状态（合计不到 1 次/秒）的延迟不决定慢不慢


IO_YIELD_MAX_S = 1800    # 共享盘慢时扫描与拷本地依赖推迟，同一件事连着推迟满这么久就照做一次（不能永远不扫、不拷）


IO_WHAT = {"scan": "共享盘扫描", "lscan": "本地盘扫描", "wscan": "本地工作盘扫描"}   # io_yield 推迟的事（键）在 worker.log 里的说法；别的键是拷本地依赖 (请求 key, 任务)


SLOW_RATIO = 1.5         # 运行中任务已跑过同类历史预计时长的这么多倍、同时共享盘慢：记一条“读写拥塞嫌疑”（只记录）


CPU_DEFAULT = 1          # 没写 cpus=、也没有同类历史时一个任务按几个核记账（#4 调研推荐、维护者定）


GPU_CPU_RESERVE_PER_CARD = 2   # 有 GPU 的主机每张卡为 GPU 任务预留的保底 CPU 核数（#225）


GPU_CPU_RESERVE_DIV = 4        # GPU 保底 CPU 核数最多占容器配额上限的 1/4（#225）


CPU_ONLY_NICE = 10             # GPU 主机上纯 CPU 任务启动时的 nice 增量（降低 OS 调度优先级，保障 GPU 进程时间片，#225）


CPU_ALERT_S = 600        # 请求一直因 CPU 被挡满这么久，等待项才写 cpu_wait（看板据此告警）


CPU_CODES = ("cpu", "cpu_est", "cpu_other", "nofit_cpu")   # 算“因 CPU 被挡”的原因代码（WHY 的键）：记账不够、记账比实测多挡住的、labmon 之外占着、要的比配额还多


CPU_ALERT_CODES = ("cpu_est", "cpu_other", "nofit_cpu")   # 其中要告警的（cpu_wait）：核真被我们自己的任务用着的（cpu）是正常排队，不报（#65 维护者定）


CPU_WARM_S = 180         # 运行中任务开跑（接管后从开始量起）满这么久，CPU 记账从估计改按近这么久的 1 分钟峰值（回收开头加载阶段之后没用上的核，#65、#292）


VRAM_REL_S = 180         # 运行中任务用卡的进程都退出、连续这么久没有显存（GPU 段结束、进了纯 CPU 尾段）后，显存记账按实测让出（Worker.vram_release，#582）
VRAM_REL_N = 2           # 让出要同类历史证明 GPU 段结束后不回卡：同类第一档带 v_back 的用量行至少这么多条，且都没回过卡（vram_tail_ok）
VRAM_REL_HIST = 5        # 只看同类最近这么多条带 v_back 的用量行


CPU_FIT_WARM_S = 600     # cpu_fit 核数给多/给少告警与 gpu_slack 的防误报观察窗（秒，与 UTIL_WIN_S 对齐，#46、#292）


CPU_LIVE_SHRINK_S = CPU_FIT_WARM_S   # 同变体在跑任务作为排队 cpu_shrink 实测峰值轨迹的稳定观察期（秒，#292）


MIB = 2 ** 20


PAR_STEP_S = 60          # 并行清单已有行在跑时，两次往上加行至少隔这么久：让卡的利用率来得及反映新加的那行（加行门槛 Worker.par_gate）


PAR_REFILL_S = UTIL_WIN_S   # 并行清单近这么久同时跑到过的行数（Worker.par_hi）：跑完一行后补回这个数不等 PAR_STEP_S、不看利用率（#176）


GPAR_TRANSIENT_S = 600   # 推演里瞬态限流（如 CFS 限流）收窄并行窗口（wpar / gpar）的恢复窗（秒）：过了此时刻自动解除，不外推至全队列（#297）


def now_str(t=None):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(t))


def now_tz(t=None):
    """带明确时区偏移的当前时刻文字（YYYY-MM-DD HH:MM:SS±HH:MM，#843）：经 common.time.time() 取当前时刻，兼容测试时钟打桩。"""
    return _P.fmt_tz_time(time.time() if t is None else t)


def read(p, default=None, strict=False):
    """文本文件的内容（去掉首尾空白）。读不了返回 default；strict 时只有文件不存在才返回 default，别的读错（共享盘一时出错）抛 OSError：
    锁内事务与结果提交（共享清单的认领、收尾、代收与接管，#581）不能把“读不了”当成“没有”。"""
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except FileNotFoundError:
        return default
    except OSError:
        if strict:
            raise
        return default


def write(p, s):
    tmp = (p + ".tmp.%d" % os.getpid()) if _OS.is_windows() else (p + ".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(s)
    _OS.atomic_replace(tmp, p)


def queue_stop_path(mode, root=None):
    """校验清单停法。HTTP 入口只校验语法，worker 在远端另核实际路径。"""
    if mode in (None, "", "boundary", "term"):
        return None
    if isinstance(mode, str) and mode.startswith("file:") and "\x00" not in mode:
        raw = mode[5:].replace("\\", "/")
        if _P.WIN_DRIVE_RE.match(raw) or raw.startswith("//"):
            raise ValueError("stop 要用 boundary、term，或 file: 加清单目录内的相对路径")
        path = PurePosixPath(raw)
        if path.parts and not path.is_absolute() and ".." not in path.parts:
            if root is None:
                return path
            base = os.path.realpath(root)
            parent = os.path.realpath(os.path.join(base, *path.parent.parts)) if path.parent.parts else base
            target = os.path.realpath(os.path.join(parent, path.name))
            if target != base and all(os.path.commonpath((base, p)) == base for p in (parent, target)):
                # 原有原子替换语义：最终一项是符号链接时，替换链接本身。
                return os.path.join(parent, path.name)
    raise ValueError("stop 要用 boundary、term，或 file: 加清单目录内的相对路径")


def queue_user_fence_ok(root, user_fence, require_child=False):
    """远端真实路径校验：直接复用 worker.pure.user_fence_inside 唯一实现。"""
    if not _P.user_fence_inside(root, user_fence, require_child=require_child):
        rf = os.path.realpath(os.path.expanduser(str(user_fence).strip()))
        raise ValueError("清单目录真实路径越出你的受控用户目录 %s（请检查是否存在指向他人目录的符号链接）" % rf)


def queue_root_ok(root, data_root=None, *, allow_outside=False, user_root_prefix=None):
    """校验独立主机登记的清单目录 ROOT（经 realpath 防符号链接越界）：
    - 无论是否开启 allow_outside_root，始终拦截敏感系统目录、根目录、.. 与控制字符（worker.pure.sensitive_root_reason）；
    - 默认（allow_outside=False）另经唯一 worker.pure.standalone_root_inside(resolve=True) 校验合法项目边界。"""
    bad_raw = _P.sensitive_root_reason(str(root or ""))
    if bad_raw:
        raise ValueError(bad_raw)
    target = os.path.realpath(os.path.expanduser(root))
    bad_real = _P.sensitive_root_reason(target)
    if bad_real:
        raise ValueError(bad_real)
    if allow_outside:
        return target
    dr = os.path.expanduser(data_root or DATA_ROOT)
    if not _P.standalone_root_inside(root, dr, user_root_prefix=user_root_prefix, resolve=True):
        dr_disp = dr.rstrip("/\\")
        raise ValueError(
            "独立主机须在 %s/projects/<项目>/（公共独立机普通用户在 %s/users/<账号>/projects/<项目>/）下运行，避免日志与产物污染原代码仓库"
            "（如确需原地运行，可在外部主机配置或执行 labmon host edit <主机> --allow-outside-root 开启 allow_outside_root）" % (dr_disp, dr_disp)
        )
    return target


def write_queue_stop(root, mode, text):
    """沿 ROOT 逐层打开解析后的目录，替换时不跟随符号链接（Windows 走安全路径校验与重解析点拦截）。"""
    target = queue_stop_path(mode, root)
    if _OS.is_windows() or not (hasattr(os, "O_DIRECTORY") and hasattr(os, "O_NOFOLLOW")):
        _OS.write_queue_stop_win(root, target, text)
        return
    folders, name = os.path.split(target)
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with contextlib.ExitStack() as stack:
        directory = os.open("/", flags)
        stack.callback(os.close, directory)
        for part in filter(None, folders.split("/")):
            directory = os.open(part, flags, dir_fd=directory)
            stack.callback(os.close, directory)
        tmp = ".labmon-stop-" + os.urandom(12).hex()
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666, dir_fd=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(text)
            os.replace(tmp, name, src_dir_fd=directory, dst_dir_fd=directory)
        except BaseException:
            os.unlink(tmp, dir_fd=directory)
            raise


def read_pid(p):
    """lock、worker.pid、保活登记里的 PID；没有文件或写坏了（不是数字）当作没有，返回 0。"""
    s = read(p, "") or ""
    return int(s) if s.isdigit() else 0


@contextlib.contextmanager
def flock(path, *, required=False):
    """同一文件读改写的互斥（锁在旁边的 .lock 上，write 是整体替换、锁不能加在文件自己上；跨平台经 osutil.lock_file）：
    overrides.json 被命令行 override add/rm 与 worker（到期清理、pause --now 记 applied）同时改，events.jsonl 启动时截断与随时追加。"""
    with open(path + ".lock", "a+") as f:
        tok = None
        try:
            tok = _OS.lock_file(f)
        except OSError:                           # 共享盘没起 lockd 时锁不上：已有操作沿用原口径
            if required:
                raise
        try:
            yield
        finally:
            _OS.unlock_file(tok)


def posix_fallback_ok():
    """无 /proc 时是否启用轻量 POSIX（macOS/BSD）采集回退（#114）：
    - 原生 Windows 绝不触发 POSIX 回退（走 win_probe_ok）；
    - LABMON_NO_POSIX=1 强制关闭；
    - LABMON_POSIX_PROBE=1 强制开启（单测显式测回退路径用）；
    - 缺省仅当 PROC 指向真实 "/proc" 且该目录不存在时启用（Linux 环境与指向假目录的测试夹具均不触发）。"""
    if _OS.is_windows():
        return False
    if os.environ.get("LABMON_NO_POSIX") == "1":
        return False
    if os.environ.get("LABMON_POSIX_PROBE") == "1":
        return True
    return PROC == "/proc" and not os.path.isdir(PROC)


def cmdline(pid):
    """进程命令行；不存在或已成僵尸/终结态返回 None。Windows 走 Win32 PEB/映像路径查询；POSIX 复用 osutil.is_pid_zombie / is_dead_proc_stat 唯一口径。"""
    if _OS.is_windows():
        return _OS.win_cmdline(pid)
    if not os.path.isdir("/proc"):
        try:
            r = subprocess.run(["ps", "-p", str(pid), "-o", "stat=,args="], capture_output=True, text=True, timeout=5).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            return None
        if not r:
            return None
        parts = r.split(None, 1)
        return None if _OS.is_dead_proc_stat(parts[0]) else parts[-1]
    if _OS.is_pid_zombie(pid):
        return None
    try:
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            return f.read().replace(b"\0", b" ").decode(errors="replace")
    except OSError:
        return None


def alive(pid, match):
    c = cmdline(pid) if pid else None
    return c is not None and any(m in c for m in match)


def proc_env(pid, key):
    """进程环境变量里的一项（接管时从 CUDA_VISIBLE_DEVICES 找回所用的卡）；读不到或没有为 None。"""
    try:
        with open(os.path.join(PROC, str(pid), "environ"), "rb") as f:
            env = dict(x.split(b"=", 1) for x in f.read().split(b"\0") if b"=" in x)
    except OSError:
        return None
    v = env.get(key.encode())
    return v.decode(errors="replace") if v is not None else None


class Paths:
    def __init__(self, host):
        self.host = host
        self.dir = os.path.join(HOME, "hosts", host)
        self.queues = os.path.join(self.dir, "queues")
        self.pid = os.path.join(self.dir, "worker.pid")
        self.log = os.path.join(self.dir, "worker.log")
        self.status = os.path.join(self.dir, "status.json")
        self.usage = os.path.join(self.dir, "usage.jsonl")
        self.events = os.path.join(self.dir, "events.jsonl")      # 放行、跑完、中断、闸门、临时指令等结构化事件
        self.limits = os.path.join(self.dir, "limits.json")       # {"tags": {"heavy": 2}}
        self.overrides = os.path.join(self.dir, "overrides.json")  # 临时指令：pause / focus / drain / deadline / guest
        self.kills = os.path.join(self.dir, "kills.json")          # 受控单任务终止请求队列（#340，经 flock 互斥读写）
        self.eta = os.path.join(self.dir, "eta.json")              # 看板写来的运行中任务预计结束（按日志进度算的），推演用
        self.sched = os.path.join(self.dir, "sched.json")          # 看板写来的调度设置（用户级主机清单的 [sched]）：policy 读
        self.returned = os.path.join(self.dir, "returned.json")    # 看板写来的已归还主机（含平台上关了机的自用主机）：peers 读，它们认领、放行的行由别的主机代收
        self.stopped = os.path.join(self.dir, "stopped")          # 手动停的标记：本机看板见到它就不自动拉起
        self.stop_req = os.path.join(self.dir, "stop.req")        # Windows 后台 worker 优雅退出请求（含目标 PID，#403）
        self.frozen = os.path.join(self.dir, "frozen.json")        # 借来的主机上暂停着的保活看门狗（还卡时 thaw 恢复）与可能的看门狗
        self.press = os.path.join(self.dir, "press.jsonl")         # 主机的 CPU 与 IO 压力每 5 分钟一行（Worker.press 写，留 14 天；共享盘延迟的基线 io_base 按它算）
        self.gang = os.path.join(self.dir, "gang.json")            # 本机成组成员此刻怎样（gang_publish 写，同组别的主机读；建了不删）
        self.hist_shared = os.path.join(self.dir, "hist_shared.json")  # 看板经 put 转送给独立主机的跨机同类历史（只供 estimate/duration，不进 share/dep_state/disk_ends）
        self.deps_board = os.path.join(self.dir, "deps_board.json")    # 看板中转的跨主机依赖状态快照（#690 X1 / #731，全类主机统一消费）
        self.scratch_lock = os.path.join(self.dir, "scratch.lock")     # Worker.start/grant 与 clean_local 互斥锁，防扫描到删除窗口误删新起任务
        self.active_scratch = os.path.join(self.dir, "active_scratch.json")  # 锁内登记的运行中单格临时 {proj/job: pid}


def project_dir(root, user_root_prefix=None):
    """队列所属项目在共享盘/工作盘上的目录（直接复用 worker.pure.standalone_project_root 唯一实现）。"""
    urp = user_root_prefix if user_root_prefix is not None else (os.environ.get("LABMON_USER_ROOT_PREFIX") or None)
    return _P.standalone_project_root(root, DATA_ROOT, user_root_prefix=urp)


def project_of(root, user_root_prefix=None):
    """队列目录属于哪个项目（复用 project_dir 唯一口径，兼容 Windows 路径、users/<账号>/projects/<项目> 与显式 user_root_prefix）。"""
    pd = project_dir(root, user_root_prefix=user_root_prefix)
    if pd:
        parts = _P.path_parts(_P.norm_path(pd))
        if parts:
            return parts[-1]
    rel = _P.norm_path(root)
    if _P.WIN_DRIVE_RE.match(rel):
        rel = rel[2:]
    parts = _P.path_parts(rel)
    if parts[:1] == ["users"] and len(parts) >= 4 and parts[2] == "projects":
        return parts[3]
    return parts[1] if parts[:1] == ["projects"] and len(parts) > 1 else (parts[0] if parts else root)


def idle_job(j):
    """不用卡、此刻几乎不占 CPU 的任务（如登记成清单任务、等单元放行的监督进程）；刚起来还没量到核数的不算。"""
    c = (j.get("use") or {}).get("cores")
    return j.get("ngpu", 1) == 0 and not j.get("gpus") and c is not None and c < IDLE_CORES


def gp_label(g):
    """GPU 进程在原因与记录里的叫法：任务名、GPU 保活，或 PID（命令名）。g 是 sample 认过归属的一条。"""
    return g["job"] or ("GPU 保活" if g["owner"] == "keepalive" else "对方的保活 PID %d（ka.sh 停不了）" % g["hpid"] if g["ka"] else
                        "PID %d（%s）" % (g["hpid"], g["comm"] or "labmon 之外"))


def intruders(scope, cards, jobs, gp, cpu, me=None, unacct=None):
    """独占任务会被谁打扰（scope 为 gpu 看 cards 这几张卡，host 看整台主机），分两类返回：
    labmon 的（别的任务、GPU 保活：会跑完或由 worker 停下，等腾空时值得留卡）与 labmon 之外的（借来的主机上多半是对方，留卡也不会走）。
    放行前（等腾空）与运行中（作废）共用：同卡（整机：同机）别的任务与 GPU 进程，未归因外部活跃占卡（unacct，#114），
    整机另算 labmon 之外的进程占 VOID_CPU 核以上（cpu）。
    gp 是 sample 认过归属的 GPU 进程，me 是这个任务自己。"""
    on = set(cards)
    ours = {o["name"] for o in jobs if o is not me and not is_hold(o["name"]) and not idle_job(o)
            and (scope == "host" or on & set(o["gpus"]))}
    theirs = set()
    for g in gp:
        if (me is None or g["_j"] is not me) and (scope == "host" or g["uuid"] in on):
            (theirs if g["owner"] == "other" else ours).add(gp_label(g))
    for uu, u in (unacct or {}).items():
        if u and u.get("busy") and (scope == "host" or uu in on):
            theirs.add(u.get("why") or "外部（如宿主机）占卡")
    if scope == "host" and cpu is not None and cpu > VOID_CPU:
        theirs.add("labmon 之外的进程占 %.1f 核" % cpu)
    return sorted(ours), sorted(theirs)


def base_name(name):
    """同类任务：去掉末尾的种子、重复编号（x4_s146_seed0 → x4_s146）。"""
    return re.sub(r"([_-](s|seed|rep)\d+)+$", "", name)


def parse_lstart(text):
    """解析 `LC_ALL=C ps -p <pid> -o lstart=` 输出（如 `Fri Nov 27 11:51:05 2026`）为整型 epoch 秒；失败返回 None。"""
    s = " ".join((text or "").split())
    if not s:
        return None
    try:
        return int(time.mktime(time.strptime(s, "%a %b %d %H:%M:%S %Y")))
    except (ValueError, OverflowError):
        return None


def parse_boottime(text):
    """解析 macOS/BSD `sysctl -n kern.boottime`（如 `{ sec = 1794381005, usec = 776306 } ...`）为 epoch 秒；失败返回 None。"""
    m = re.search(r"\bsec\s*=\s*(\d+)", text or "")
    if not m:
        return None
    sec = int(m.group(1))
    um = re.search(r"\busec\s*=\s*(\d+)", text or "")
    return sec + (int(um.group(1)) / 1e6 if um else 0.0)


def pstart(pid):
    """进程启动时刻（Linux 为时钟滴答，Windows/macOS 无 /proc 回退为整型 epoch 秒）：认 PID 有没有被复用；读不到为 None。"""
    try:
        with open(os.path.join(PROC, str(pid), "stat")) as f:
            return int(f.read().rsplit(")", 1)[1].split()[19])
    except (OSError, IndexError, ValueError):
        pass
    if _OS.win_probe_ok(PROC):
        return _OS.win_proc_start(pid)
    if not posix_fallback_ok():
        return None
    try:
        env = dict(os.environ, LC_ALL="C")
        r = subprocess.run(["ps", "-p", str(pid), "-o", "lstart="], capture_output=True, text=True, timeout=5, env=env)
        if r.returncode == 0:
            return parse_lstart(r.stdout)
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


def started_at(pid):
    """进程启动时刻（epoch 秒）= Linux `/proc/stat` btime + pstart / SC_CLK_TCK；
    Windows 无 /proc 时：pid == 1 读 `GetTickCount64`，其余读 `GetProcessTimes`；
    macOS/BSD 无 /proc 时：pid == 1 优先读 `sysctl -n kern.boottime`，其余回退 `pstart(pid)`（epoch 秒）；读不到为 None。
    容器/主机启动时刻（host_info 取 PID 1）、保活进程什么时候起来的（ka_groups）共用。"""
    try:
        with open(os.path.join(PROC, str(pid), "stat")) as f:
            t = int(f.read().rsplit(")", 1)[1].split()[19])
        btime = int(next(ln.split()[1] for ln in (read(os.path.join(PROC, "stat"), "") or "").splitlines() if ln.startswith("btime")))
        return btime + t / _OS.clk_tck()
    except (OSError, StopIteration, IndexError, ValueError):
        pass
    if _OS.win_probe_ok(PROC):
        if pid == 1:
            return _OS.win_boot_time(time.time())
        v = _OS.win_proc_start(pid)
        return float(v) if v is not None else None
    if not posix_fallback_ok():
        return None
    if pid == 1:
        try:
            r = subprocess.run(["sysctl", "-n", "kern.boottime"], capture_output=True, text=True, timeout=5)
            if r.returncode == 0:
                bt = parse_boottime(r.stdout)
                if bt is not None:
                    return bt
        except (OSError, subprocess.TimeoutExpired):
            pass
    v = pstart(pid)
    return float(v) if v is not None else None


def fsig(path):
    """文件变没变的签名 (inode, 修改时刻纳秒, 大小)；读不到抛 OSError（唯一实现在 pure.file_sig）。"""
    return _P.file_sig(path, strict=True)


def load_jsonl(path, strict=False):
    """JSONL 的全部行（用量记录、事件、主机压力历史共用；写坏的行跳过，解析唯一实现在 pure.parse_jsonl）。strict 同 read：文件读不了（不是不存在）抛 OSError。"""
    return _P.parse_jsonl(read(path, "", strict))


def append_jsonl(path, row, keep_s=None):
    """JSONL 续写一行（用量记录、事件、主机压力历史共用；要互斥的调用方自己加 flock）。
    keep_s：按行里的 t 修剪，第一行早于保留期一天以上时整份重写一次（不是每次追加都重写）。"""
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps(row, ensure_ascii=False) + "\n")
    if keep_s:
        now = time.time()
        try:
            with open(path, encoding="utf-8", errors="replace") as f:
                first = json.loads(f.readline()).get("t") or 0
        except (OSError, ValueError, AttributeError):
            first = 0
        if first < now - keep_s - 86400:
            write(path, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in load_jsonl(path) if (r.get("t") or 0) >= now - keep_s))


HIST_LOG_MAX = 256   # HistRows.log 最多留几批追加（索引与 worker 落后更多批时整份重建）


class HistRows(list):
    """worker 读的用量历史（load_hist 的结果）：按结束时刻排好的行，原地增量维护（#612）。
    v 每有变化加一；base 每次整份重建加一（换了一批行，按增量跟的都要重建）；log 是 base 之后各批追加 [(v, [行])]，
    索引（sched.hist_index）、份额、依赖完成表按它只处理新行（since）。ts 是与行一一对应的结束时刻，插入时二分用（Python 3.8 的 bisect 没有 key）。"""

    def __init__(self, rows=()):
        super().__init__(rows)
        self.ts = [h.get("t1") or 0 for h in self]
        self.v, self.base, self.log = 0, 0, []

    def reset(self, rows):
        self[:] = rows
        self.ts = [h.get("t1") or 0 for h in self]
        self.v += 1
        self.base += 1
        self.log = []

    def add(self, rows):
        """新行按结束时刻归并进来（同一时刻的排在已有的后面；大多是追加在末尾）。"""
        for h in rows:
            t = h.get("t1") or 0
            i = bisect.bisect_right(self.ts, t)
            self.ts.insert(i, t)
            self.insert(i, h)
        self.v += 1
        self.log.append((self.v, list(rows)))
        del self.log[:-HIST_LOG_MAX]

    def since(self, v, base):
        """(v, base) 之后追加的行；整份重建过或落后太多批（log 里已没有）返回 None：调用方整份重算。"""
        if len(self) != len(self.ts):             # 有人绕过 add 直接改了列表（测试里 append）：重排一遍、整份重建
            self.reset(sorted(self, key=lambda h: h.get("t1") or 0))
            return None
        if base != self.base:
            return None
        if v == self.v:
            return []
        if not self.log or self.log[0][0] > v + 1:
            return None
        return [h for u, rows in self.log if u > v for h in rows]


def _hist_tail(path, off, n=64):
    """文件里 off 之前的最后 n 个字节：增量读之前核对已读部分没被原地改写过（同一 inode、长度没变短的重写）。"""
    try:
        with open(path, "rb") as fh:
            fh.seek(max(0, off - n))
            return fh.read(min(n, off))
    except OSError:
        return None


def load_hist(cache, host=None, standalone=False):
    """各主机的 usage.jsonl（共享盘上同一个 HOME）：资源与时长都看所有主机的同类记录，借来的主机一上来就有历史。
    独立主机（standalone=True）只读本机 usage.jsonl，并一并读入看板经 put 转送的 hist_shared.json（标 shared_hist=True，同 (host, t0, name) 本机优先去重）。
    shared_hist 仅用于 estimate/duration，share()/dep_state()/disk_ends() 显式跳过它。
    cache 记各文件的读到哪（inode、偏移，#612）与合起来的 HistRows：usage.jsonl 只追加，按（inode, 偏移）只读新增的行（pure.scan_jsonl，同 tail -F），
    归并进 HistRows；换了 inode 或变短（整理重写过）、hist_shared.json 变了、新行与转送的跨机历史重了才整份重读、重排。
    有变化返回那个 HistRows（同一个对象，原地改；v、base、log 说明改了什么），没变返回 None。
    几秒内就结束、没量到用量的（ram_peak 为空）也留着：依赖要看到这次的结果（别的主机上起不来就失败的），资源估计（estimate）自己跳过它们。"""
    full, added = False, []
    usage_files = [os.path.join(HOME, "hosts", host, "usage.jsonl")] if (standalone and host) else glob.glob(os.path.join(HOME, "hosts", "*", "usage.jsonl"))
    shared_files = [os.path.join(HOME, "hosts", host, "hist_shared.json")] if host else glob.glob(os.path.join(HOME, "hosts", "*", "hist_shared.json"))
    files = cache.setdefault("files", {})        # usage.jsonl → [inode, 偏移, 签名, 行, 偏移前的末尾字节]；hist_shared.json → [签名, 行]
    live = set()
    for f in usage_files:
        c = files.get(f)
        try:
            st = os.stat(f)
        except OSError:
            continue
        live.add(f)
        if c is not None and c[2] == (st.st_ino, st.st_mtime_ns, st.st_size):
            continue
        hname = os.path.basename(os.path.dirname(f))
        if c is not None and c[0] == st.st_ino and st.st_size >= c[1] and _hist_tail(f, c[1]) == c[4]:
            sig, off, rows, stable = _P.scan_jsonl(f, c[1], expect_ino=c[0])
            if rows is not None:
                new = [dict(h, host=h.get("host") or hname) for _, h in rows]
                c[1], c[2], c[4] = off, sig if stable else None, _hist_tail(f, off) if off != c[1] else c[4]
                c[3].extend(new)
                added.extend(new)
                continue
        sig, off, rows, stable = _P.scan_jsonl(f)   # 头一次、换了 inode、变短或已读部分被改过（原地重写）：整份重读
        if rows is None:
            continue
        files[f] = [sig[0], off, sig if stable else None, [dict(h, host=h.get("host") or hname) for _, h in rows], _hist_tail(f, off)]
        full = True
    for sf in shared_files:
        try:
            m = fsig(sf)
        except OSError:
            if sf in files:
                files.pop(sf, None)
                full = True
            continue
        live.add(sf)
        if files.get(sf, (None,))[0] != m:
            try:
                raw = json.loads(read(sf, "") or "{}")
                rows = raw.get("rows") if isinstance(raw, dict) else []
                rows = [dict(r, shared_hist=True) for r in (rows or []) if isinstance(r, dict)]
            except ValueError:
                rows = []
            files[sf] = [m, rows]
            full = True
    for k in list(files):
        if k not in live and (k.endswith("hist_shared.json") or (standalone and k.endswith("usage.jsonl"))):
            files.pop(k, None)
            full = True
    hr = cache.get("rows")
    if hr is None:
        hr = cache["rows"] = HistRows()
        full = True
    if not full and added and any(k.endswith("hist_shared.json") for k in files):
        keys = {(h.get("host"), h.get("t0"), h.get("name")) for h in hr if h.get("shared_hist")}
        full = any((h.get("host"), h.get("t0"), h.get("name")) in keys for h in added)   # 新行盖掉转送来的同一条：整份重排去重
    if full:
        local_rows, shared_rows = [], []
        for k, c in files.items():
            if k.endswith("hist_shared.json"):
                shared_rows.extend(c[1])
            else:
                local_rows.extend(c[3])
        seen = {(h.get("host"), h.get("t0"), h.get("name")) for h in local_rows}
        merged = local_rows + [h for h in shared_rows if (h.get("host"), h.get("t0"), h.get("name")) not in seen]
        hr.reset(sorted(merged, key=lambda h: h.get("t1") or 0))
        return hr
    if added:
        hr.add(added)
        return hr
    return None


def hist_reset_path():
    """历史峰值水印文件路径（worker_home 下共享一份，独立主机各存一份，#300）。"""
    return os.path.join(HOME, "hist_reset.json")


def normalize_hist_resets(rules, now=None):
    """规整历史峰值水印规则：校验字段、name 经 base_name 归一化、按 (project, tag, name, all_tags) 去重留最新 t、清理超期旧规则（HIST_RESET_KEEP_S）。
    - 普通规则至少指定 tag 或 name；
    - 项目级全清规则必须显式带 all_tags=True 且 tag/name 为空（防止残缺规则误清全项目）。"""
    now = time.time() if now is None else now
    cutoff = now - HIST_RESET_KEEP_S
    best = {}
    for r in rules or ():
        if not isinstance(r, dict):
            continue
        proj = r.get("project")
        if not isinstance(proj, str) or not proj.strip():
            continue
        proj = proj.strip()
        tag = r.get("tag")
        tag = tag.strip() if isinstance(tag, str) and tag.strip() else None
        name = r.get("name")
        name = base_name(name.strip()) if isinstance(name, str) and name.strip() else None
        all_tags = r.get("all_tags") is True
        if all_tags:
            if tag or name:
                continue
        elif not tag and not name:
            continue
        try:
            t = float(r.get("t"))
        except (TypeError, ValueError):
            continue
        if t < cutoff:
            continue
        key = (proj, tag, name, all_tags)
        if key not in best or t > best[key]:
            best[key] = t
    return [
        {"project": k[0], "tag": k[1], "name": k[2], **({"all_tags": True} if k[3] else {}), "t": best[k]}
        for k in sorted(best, key=lambda x: (x[0], x[1] or "", x[2] or "", 1 if x[3] else 0))
    ]


def load_hist_resets(cache, host=None, standalone=False, now=None):
    """按 fsig 缓存加载历史峰值水印（hist_reset.json；独立主机一并合并 hist_shared.json 中的 resets，#300）。
    文件未变化返回 None；有变化（含首次加载或文件被删）返回规整后的规则列表。"""
    changed = False
    rf = hist_reset_path()
    files = [(rf, "rules")]
    if standalone and host:
        files.append((os.path.join(HOME, "hosts", host, "hist_shared.json"), "resets"))
    live = set()
    for path, field in files:
        try:
            m = fsig(path)
        except OSError:
            if path in cache:
                cache.pop(path, None)
                changed = True
            continue
        live.add(path)
        if cache.get(path, (None,))[0] != m:
            try:
                raw = json.loads(read(path, "") or "{}")
                rows = raw.get(field) if isinstance(raw, dict) else []
                rows = rows if isinstance(rows, list) else []
            except ValueError:
                rows = []
            cache[path] = (m, rows)
            changed = True
    for k in list(cache):
        if k not in live:
            cache.pop(k, None)
            changed = True
    if not changed:
        return None
    merged = []
    for _, rows in cache.values():
        merged.extend(rows)
    return normalize_hist_resets(merged, now=now)


# 任务日志里每次开跑的分隔行（launch 写「===== 时刻 labmon 开始（GPU …）=====」；11-07 前写的是「… 开始（可能是续跑；…）=====」，也认）。
# 探针 probe.py 不 import 本文件，另有一份同样的
START_RE = re.compile(r"===== .* 开始（")


OOM_SAY = {"vram": "CUDA 显存不够（OOM）", "ram": "容器内存撞上限被杀（OOM）"}   # 失败事件与队列日志句尾的说法（finish）


def log_tail(path, n=12, fold=True):
    """这一次运行的日志最后几行：读末尾 32 KB（截断的开头半行丢掉），进度条的回车也当换行。日志是追加写的，每次开跑先写一行分隔（START_RE），
    只取最后一行分隔之后的，上一次的输出（失败的回溯、OOM）不算进这一次。
    fold：这一次里逐字出现过的行算套话（库每次加载模型都打印的提示之类），连着的几行折成一行「…（N 行与前面重复，略）」；
    数字在变的行（进度、loss）每行都不一样，不受影响。OOM 判断要原文，传 fold=False。探针 probe.py 取最后一行与进度时同一口径。"""
    try:
        with open(path, "rb") as f:
            size = os.path.getsize(path)
            f.seek(max(0, size - 32768))
            text = f.read().decode("utf-8", "replace")
    except OSError:
        return []
    ls = [l.rstrip() for l in re.split(r"[\r\n]+", text)[1 if size > 32768 else 0:] if l.strip()]
    k = max((i for i, l in enumerate(ls) if START_RE.match(l)), default=-1)
    ls = ls[k + 1:]
    if fold:
        seen, out = set(), []
        for l in ls:
            if l not in seen:
                seen.add(l)
                out.append(l)
            elif out and isinstance(out[-1], int):
                out[-1] += 1
            else:
                out.append(1)
        ls = ["…（%d 行与前面重复，略）" % x if isinstance(x, int) else x for x in out]
    return [l[:300] for l in ls[-n:]]


THREAD_VARS = ("OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS")


def lane_key(j):
    """运行中任务或请求属于哪条车道：清单任务是它的队列 key（并行清单几行同一个，#147），单元是它自己的 key。"""
    return j["q"]["key"] if j.get("q") else j["key"]


HIST_KINDS = ("tag_name", "tag", "name", "queue")    # 同类记录的四种键（hist_keys）


def hist_keys(h, kinds=HIST_KINDS):
    """同类记录的键（estimate、duration、历史索引 HistIndex 与水印过滤用，唯一构造处）：按 kinds 的顺序给出元组，项目与同类名每行只算一次。
    没记 project 的旧行按目录名猜，只供估时；份额（share）不认它们。"""
    proj = h.get("project") or (project_of(h["root"]) if h.get("root") else None)
    bn = base_name(h.get("name") or "") if "name" in kinds or "tag_name" in kinds else None
    out = []
    for kind in kinds:
        if kind == "tag_name":
            out.append(("tag_name", proj, h.get("tag"), bn))
        elif kind == "tag":
            out.append(("tag", proj, h.get("tag")))
        elif kind == "name":
            out.append(("name", proj, bn))
        else:
            out.append(("queue", h.get("root"), h.get("queue")))
    return out


def hist_key(h, kind):
    """同类记录的一种键（hist_keys 取一个）。"""
    return hist_keys(h, (kind,))[0]


def ovr_fields(o, act):
    """临时指令事件的结构化字段（时间线按它画 drain / pause / 续租截止的区间）：act 为 add / rm / expire。"""
    return {"act": act, "okind": o["kind"], "target": o.get("target"), "until": o.get("until"), "at": o.get("at")}


def deadline_name(o):
    """截止指令的名字：续租的（无目标）、借用约定归还的（目标 borrow）、外租短租机租期到期的（目标 lease）。"""
    t = o.get("target")
    return "约定归还" if t == "borrow" else "租期截止" if t == "lease" else "续租截止"


def sched_ovr(path, now=None):
    """看板写来的 sched.json 里项目级的暂停、优先（主机清单的 [sched.pause]、[sched.focus]，所有主机生效，#96）与
    外租短租主机的租期截止（lease_deadline，#421）→ 同名的临时指令；
    到期的跳过（看板没开、没来得及重写时照样到期）。准入、推演与状态的 overrides 都按 self.ovr 认，和这台单独下的一样。"""
    try:
        d = json.loads(read(path, "{}") or "{}")
    except ValueError:
        d = {}
    now = time.time() if now is None else now
    out = [{"kind": k, "target": str(p), "until": u, "global": True}
           for k in ("pause", "focus") for p, u in sorted((d.get(k) or {}).items()) if not u or u > now]
    dl = d.get("lease_deadline")
    if isinstance(dl, (int, float)) and not isinstance(dl, bool) and dl > 0:
        out.append({"kind": "deadline", "target": "lease", "at": float(dl), "until": None})
    return out


def ovr_text(o):
    if o["kind"] == "deadline":
        return "%s %s：之前跑不完的不放行" % (deadline_name(o), now_str(o.get("at") or 0)[5:16])
    if o["kind"] == "guest":
        k = o.get("keep")
        return "借来的主机：只给 %s 用，%s" % ("、".join((o.get("target") or "").split(",")) if o.get("target") else "自己的项目",
                                         "对方说好 %s 前不用：不给对方留余量，对方有了新的 GPU 进程就恢复按预留" % now_str(k["away"])[5:16]
                                         if k and k.get("away") else
                                         "给对方留显存 %(vram).0f GiB、内存 %(ram).0f GiB、CPU %(cpu).0f 核，对方超出的部分不放新任务" % k
                                         if k and k.get("hold", True) else "对方有 GPU 进程的卡不放新任务"
                                         + ("，内存超过 %(ram).0f GiB、CPU 超过 %(cpu).0f 核整台不放" % k if k else ""))
    what = {"pause": "暂停 %s", "focus": "优先 %s", "drain": "drain 主机"}[o["kind"]]
    return (what % o.get("target") if "%s" in what else what) + ("，到 %s" % now_str(o["until"])[5:16] if o.get("until") else "，无期限") \
        + ("，立即停" if o.get("now") else "") + ("，所有主机" if o.get("global") else "")

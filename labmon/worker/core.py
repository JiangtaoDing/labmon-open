"""worker 主类 Worker：整合各职责 Mixin、临时指令、任务启停接管、单元申请与主循环。"""
import contextlib
import glob
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import traceback

from . import common as _C
from . import osutil as _OS
from . import pure as _P
from . import queue as _Q
from . import disk as _D
from . import measure as _M
from . import keepalive as _K
from . import deps as _DP
from . import sched as _S
from . import forecast as _FC

class Worker(_K.KeepaliveMixin, _DP.DepsMixin, _S.SchedMixin, _FC.ForecastMixin, _M.MeasureMixin):
    def __init__(self, host, shared=None, standalone=None):
        self.host = host
        self.standalone = (os.environ.get("LABMON_STANDALONE") == "1") if standalone is None else bool(standalone)
        self._sched_standalone = False
        self._allow_shared_gpu = os.environ.get("LABMON_ALLOW_SHARED_GPU") == "1"
        _mv = _M.num(os.environ.get("LABMON_MPS_VRAM_GB"))
        self._mps_vram_gb = _mv if _mv is not None and _mv > 0 else None
        self._host_cpu_prev = None
        self._proc_ticks_prev = None
        self.p = _C.Paths(host)
        self.disk = _D.Disk(shared, host) if (shared and not self.standalone) else None   # 共享盘用量（只有拿着租约的那台在扫）
        self.ldisk = _D.LocalDisk(host)          # 容器根盘开机以来的新写入与 labmon 目录的用量（每台扫自己的，#149）
        self.wdisk = _D.WorkDisk(host) if self.standalone else None   # 独立主机隔离工作盘（仅扫 <data_root>，不扫根盘 /，#114）
        self.disk_gate = {"on": False, "why": None, "free_gb": None, "stop_gb": None, "quota_gb": None, "work_gb": None}
        self.running = {}     # 请求 key（run_key：串行清单是队列 key、并行清单是 队列 key|任务名；单元是 slot:<id>）→ 运行中的任务或单元
        self._win_jobs = {}   # Windows 运行中清单任务 pid → osutil.WinJob（可靠强杀整棵子进程树；退出前 detach 防误杀，#403）
        self._procs = {}      # Windows Popen 引用表 pid → Popen（供 reap_children 及时回收句柄）
        self.cpu_aff = {}     # 运行中纯 CPU 任务 key → 绑定的逻辑核列表（Linux 未绑 cpuset 的 CFS 容器错峰绑核）
        self._aff_cursor = 0  # 纯 CPU 逻辑核槽位轮转游标
        self.par_t = {}       # 队列 key → 这条清单上次往上加行的时刻（并行清单两次加行至少隔 PAR_STEP_S，par_gate；补位不算，#176）
        self.par_hi = {}      # 队列 key → (近来同时跑到过的行数, 最后一次跑着这么多行的时刻)：补到它以内是补位（par_level、par_note，#176）
        self.active = set()   # 本次已写 lock、记过“队列启动”的队列
        self.noted = {}       # 请求 key → 上次写进 worker.log 的等待原因（只在变化时记）
        self.ext = {}         # 旧 gpu_queue.sh 正在跑的任务（只统计用量，不管）
        self.excl_hold = {}   # 请求 key → {cards: 为等腾空的独占任务留着的卡（UUID 列表；整机独占为 ["*"]），until: 预计腾空的时刻（hold_until）}
        self.pool_holds = []  # 本机当前承接预约排空（excl_hold 或 barrier）的共享任务规范键 [[list_pk, name], ...]（#798）
        self.wsince = {}      # 请求 key → (在等的任务, 开始等的时刻, 上一轮是不是被临时指令挡着)
        self.prev_since = {}  # 重启接管时上一个 worker 状态里清单行开始等的时刻 {(root, 清单, 任务): 时刻}（load_prev；prep 第一次见时沿用，#586）
        self.info, self.gprocs, self.gp, self.cpu_prev = {}, [], [], None   # gp：这一轮 sample 认过归属的 GPU 进程（带任务引用）
        self.cpu_n = 0                        # labmon 之外的进程连着几轮占 VOID_CPU 核以上（整机独占放行前看，一轮的尖峰不算）
        self.local, self.local_t = None, 0   # 待跑任务声明的本地依赖（续租前看会不会丢）
        self.envc = {}                        # 队列 key → (.env 的 fsig, 变量)
        self.storage = None                   # 本地盘：各项目的缓存与单格临时、labmon 之外的新写入（LocalDisk.summary）；共享盘上各项目目录（看板按它把共享盘用量分到项目）
        self.gate, self.failcnt, self.ovr, self.seen = False, None, [], set()
        self.failcnt_oom, self.failcnt_t, self.failcnt_pend, self.failcnt_peak, self.failcnt_last_fc = None, None, 0, None, None
        self.uwin = {}                        # 卡 UUID → 近 UTIL_WIN_S 秒的 (时刻, 利用率)：「在用时多高」，保活在的那几轮不记（util10，fit 用）
        self.bwin = {}                        # 卡 UUID → 近 BUSY_WIN_S 秒的 (时刻, 利用率)：「吃满程度」，只有保活的那几轮记 0（gpu_busy，页面用，#51）
        self.bka = {}                         # 卡 UUID → 这一轮只有保活时保活顶出来的原值（gpu_busy 的 ka）
        self.ufull = set()                    # 此刻算吃满的卡 UUID（local_cards 按 util_full 滞回更新，#579；不跨重启，uwin 也不跨）
        self.own_cpu = None                   # worker 自己的 CPU 用时（算 labmon 之外的 CPU 占用）
        self.other = {"vram": {}, "ram": None, "cpu": None, "ka": {}, "gid": {}, "ka_cpu": 0.0, "unacct": {}}   # labmon 之外的用量：各卡显存 MB、内存 GiB（收不回的，不算页缓存）、CPU 核
        # （内存与 CPU 不含任何保活的进程树：借来的主机上就是对方干活的用量，与算预留的组内探针同口径，#37）、各卡上 ka.sh 停不了的保活（宿主机 PID，只在借来的主机上认）、
        # 各卡上 labmon 之外的 GPU 进程（宿主机 PID）、ka.sh 停不了的保活进程树占的核（cpu_room 另扣；只在 worker 内存里，不写进状态）
        self.back, self.back_last, self.back_since = {}, {}, {}    # 借来的主机：对方此刻超出预留的几项（卡 UUID、ram、cpu → 说明），各项最近一次超出的时刻，各项这一段起算时刻（#333）
        self.cpu_hot = 0                      # 借来的主机：对方的 CPU 连着几轮超出预留（两轮才算超出，一轮的尖峰不算）
        self.ram_hot = 0                      # 借来的主机：对方的内存连着几轮超出滞回上限（两轮才算超出，贴线抖动不重置冷却窗）
        self.ka_ticks = {}                    # 上一轮保活进程树的 CPU 累计之和 {树: (时刻, ticks)}（ka_cores；"all" 所有保活合起来，(pid, 启动时刻) 各棵保活树分开记）
        self.ka_roots = {}                    # 上一轮认作保活的 GPU 进程 {pid: (启动时刻, 是不是 ka.sh 停不了的)}：这一轮没认出来（nvidia-smi 超时等）但还在的照样算保活
        self.tight = None                     # 借来的主机快撞上限的说明（guest_tight）
        self.away_end = None                  # 借来的主机上对方说好不用、却回来了：{until: 作废的是到几点的那次, t: 何时, why}（end_away）
        self.away_base = None                 # 这次说好不用：开始时刻、开始时对方已有的 GPU 进程、之后新进程连着出现的轮数 {until, t0, pids, n}（guest_scan）
        self.oom_n, self.oom_ours, self.hit = None, 0, None   # 容器 oom_kill 计数（上一轮）、其间被杀的我们的任务数、最近一次杀了别人进程的时刻
        self.squeezed = {}                    # 任务名 → 被挤掉（借来的主机上被对方挤掉、同卡让出显存的任务回卡）、重新排队的次数
        self.vback_keys = set()               # 显存让出后又回卡的同类键（hist_key 各档，#582）：本 worker 里同类不再让出（用量行收尾才写）
        self._vrel_ok = (None, {})            # 同类历史能不能让出显存的缓存 (hist_v, {(项目, tag, 去种子名): bool})
        self.gp_ok = False                    # 这一轮 sample 的 GPU 进程查询成功、各任务量完了（vram_release 只在这样的轮让出）
        self.hist_cache, self.hist, self.hist_v = {}, [], 0   # 各主机的用量记录（load_hist），hist_v 每次有变化加一
        self.hist_reset_cache, self.hist_resets = {}, []      # 历史峰值水印（load_hist_resets，#300）
        self.hinted, self.hint_v, self.hint_ix = set(), -1, None   # 已按跑完提前重扫过的用量行（disk_ends）、那时的 hist_v 与索引
        self.reload_hist()
        self.qlists, self.durs, self.durs_key = {}, {}, None   # 各清单的 (fsig, [(名称, 资源提示)])、预计时长（queue_durs）
        self.durk, self.durk_v = {}, None                     # (项目, 任务, 清单估时, tag, 清单 root, queue, 在跑同类的总长, 同卡任务数 k) → (索引编号, 用到的组, 版本, duration 的结果)（dur_k）
        self.durs_dep = (set(), set())                        # 上一次 queue_durs 用到的历史组（duration 的、estimate 的）：缓存键按它们的版本（#612）
        self.qest = {}                        # 队列 key → {任务: 资源估计（estimate）}（queue_durs 与预计时长一起算）
        self.plan, self.plan_key = {"t": 0, "lanes": []}, None   # 推演结果（forecast）与算它时的输入
        self.starts = {}                      # (请求 key, 任务) → 推演里预计何时开始（forecast 算，写进等待列表）
        self.ends = {}                        # (项目, 任务) → 预计结束（forecast 汇的，依赖查它，见 dep_end）
        self.dep_idx, self.dead = {}, set()   # 各任务的状态 {(项目, 任务): pending|done|failed|stale}（dep_state）、其中可触发 afterany 的失败集
        self.dead_deps, self._dead_deps_now, self._slot_deps = {}, None, {}   # 固有不可自愈死依赖传递闭包（#870，deps.dead_dep_closure）
        self._cycle_nodes, self._dep_in_lanes, self._lane_dep_edges = set(), set(), {}   # 本轮固有环、车道任务集与显式依赖边集（dep_block 无环快速路径）
        self._dep_next_cache = None           # 本轮 dep_next / par_window_blocks 单轮缓存
        self._par_ctx = {}                    # 本轮可刷新并行清单窗口的 (q, rows, busy) 缓存（供 tick 在 dep_state 后同轮同步窗口）
        self.marks, self.todo = {}, []        # 本机各清单标完的 {(项目, 任务): done|failed} 与还会跑的（list_state；todo 写进状态给别的主机）
        self.dep_where, self.dep_lanes = {}, []   # 还会跑的任务在哪 {(项目, 任务): (主机（本机为 None）, 状态已多久没更新, 清单暂停的种类)}；清单项（dep_cycle 找环）
        self.dep_miss = {}                    # 依赖等的、哪里都找不到的任务 {(项目, 任务): 起算时刻}：满 DEP_MISS_S 才报找不到（dep_block；写进状态，接管时找回）
        self.dep_miss_far = set()             # dep_miss 里只经远端多跳到达、按同伴上报计时的键（dep_state，#870）：参与判定但不写进状态
        self.dep_board_ends, self.dep_board_stale, self.dep_board_lanes = {}, {}, []   # 看板中转依赖的预计结束、陈旧任务过期秒数与外部车道（#731）
        self.deps_board_m, self.deps_board_raw, self.deps_board_ok = None, None, False  # deps_board.json 的 fsig 缓存与最近原始字典
        self.eta, self.eta_prog, self.eta_t, self.eta_m = {}, set(), 0, None   # 看板写来的运行中任务预计结束与其中按进度外推的（load_eta）
        self._lease_dl = None                 # 上一轮 sched.json 生效的外租机租期截止时刻（变了才记 override 事件，供项目页时间线画租期截止带，#421）
        self.hacc, self.hcacc, self.hacc_at = None, None, None  # 跑完的任务两层衰减用量的累加（hist_share 的项目层/人层 DecayAcc）与跟到的历史 (对象, (v, base))
        self.hlast, self.hlast_at = {}, None  # 各任务最近一次跑完的结果（hist_last）与跟到的历史位置
        self.peer, self.peer_t, self.peer_by = [], 0.0, {}      # 别的主机在跑的任务（peers；peer_by 按来源主机分开）
        self.peer_fcache, self.peer_ret_cache, self.peer_reg_cache = {}, (None, set()), {}   # peers 的 fsig 缓存（#797）
        self.peer_ends = {}                   # 别的主机 plan 里各任务的预计结束 {主机: {(项目, 任务): 时刻}}（peers 一起读）
        self.peer_todo = []                   # 别的主机还会跑的任务 [(主机, 状态已多久没更新, 状态时刻, 清单项)]（各自状态里的 todo，peers 一起读）
        self.peer_caps = {}                   # 别的主机状态里报出的协议能力 {主机: {cap, ...}}（peers 一起读，区分旧版无 deps2 元数据）
        self.elsewhere = {}                   # 别的主机放行、这台不动的清单任务 {队列: (主机, 任务)}（run_elsewhere）：变了才记事件
        self.gone = set()                     # 看板说已归还的主机（returned.json，peers 一起读）：它放行、认领着的行由别的主机代收
        self.peer_st = {}                     # 别的在用主机的状态 {主机: status.json}（没过期、没 worker stop 过的；peers 一起读）
        self.bad_reg = set()                  # 坏了的登记文件（registry 跳过，只记一次事件）
        self.reg_cache = {}                   # 本机登记文件 {路径: (fsig, st_mtime, reg 或 Exception)}：未变时不重读 JSON
        self.shared_cache = {}                # 本池共享登记目录的同样缓存（#581）
        self.shq = {}                         # 共享清单的积压推演（forecast 写，#581、#671 PR2）{队列 key: {take 本机领不领, next 本机最早何时能接一行, fc 是不是本机推这个池的积压, fch 推积压的那台, pool, project, pk 清单路径键, more 窗口占满时本机还能再放几行（PR3）}}
        self.shv = None                       # 本机给积压推演机的容量快照（forecast.shared_room，状态 shared_room）
        self.unsettled = {}                   # 共享清单收尾时清单锁不上、还没提交的结果 {(队列 key, 任务, attempt 或 PID): {j, marks, gang, done, mins, rec}}：drain_unsettled 每轮重试
        self.reg_idle = {}                    # 空置计时与休眠态 {队列 key: {since, sig, sleep}}（#164；重启经 load_prev 找回）
        self.sleep_marks = {}                 # 休眠队列的标记快照 {队列 key: {任务名: done|failed}}（转休眠时记，list_state 零 I/O 合入）
        self.peer_regs = {}                   # 别的在用主机（peer_st）登记的清单 {(目录, 清单): [(登记文件修改时间, 主机)]}（peers 一起读，registry 认同一条清单归谁，#95）
        self.yielded = {}                     # 本机登记着、但别的在用主机登记得更晚的清单 {队列 key: 那台主机}（registry 不交给 tick，变了才记事件）
        self.stagers = {}                     # (请求 key, 任务) → 后台拷本地依赖的线程与结果（stage_bg）
        self.pwin, self.plast = [], None      # 主机压力的计数（press_raw）：近 PRESS_WIN 秒的几份、上次记 press.jsonl 时的那份
        self.pfail = False                    # press.jsonl 上次写失败了（连续失败只记一次日志）
        self.pdev, self.pdev_t = None, -_C.PRESS_EVERY   # 本地盘的设备号（local_dev）与上次找它的时刻（没找到时隔 PRESS_EVERY 再找）
        self.slow = None                      # 共享盘此刻慢（nfs_slow）时为 info.press.nfs，否则 None（sample 定）
        self.thr_since = None                 # 这一段 CPU 限流从何时起（thr_step；没在限流为 None，load_prev 找回）
        self.defer = {}                       # 共享盘慢时推迟的事（扫描 "scan"、拷依赖 (请求 key, 任务)）→ 开始推迟的时刻（io_yield）
        self.cpu_block = {}                   # 请求 key → (任务, 开始一直因 CPU 被挡的时刻)：满 CPU_ALERT_S 才在等待项写 cpu_wait
        self.peer_box = []                    # 同一物理机（共享盘 clientaddr 相同）的别的主机在跑的任务 [(主机, 项目, 任务)]（peers 一起读）
        self.prows = [r for r in _C.load_jsonl(self.p.press) if (r.get("t") or 0) >= _C.time.time() - _C.PRESS_KEEP_S]   # 本机近 14 天的压力历史（io_base）
        self.ka_off, self.ka_stop_t, self.ka_hits, self.fight = False, 0.0, [], None   # 要卡的这段里保活已停着、上次停的时刻、近 FIGHT_S 秒被重开的时刻、最近一次被重开（load_prev 找回，#124）
        self.ka_mine = None                   # worker 自己用 ka.sh start 拉起、此刻还在的保活：{g 进程组, born 组长出生时钟, t 启动时刻}（ka_mark；状态的 keepalive.mine，归还时据此登记成看板保活，#102）
        self.ka_fail = None                   # 停保活没停成：{t0 起始, n 次数, why 原因, said 记过事件}，停下了或保活没了清掉（ka_note；load_prev 找回，#102）
        # 成组（gang=，#180）：
        self.gang_local = {}                  # 本机清单里还会跑的成员 {(项目, 任务): {key, gang, n, root, queue}}（list_state，含在跑的）
        self.gctx, self.gsim = {}, {}         # 本机有成员的组此刻怎样（gang_sync 每轮建）与给 place、推演的那份 {(项目, 组名): {at, local}}
        self.gang_hold = {}                   # 请求 key → 成员留着的资源 {key, gang, name, x, cards, until, t, seen, job}（place 记，gang_commit 一起放行）
        self.gang_eta = {}                    # (请求 key, 任务) → 推演里这个成员最早何时放得下（forecast；写进 gang.json 给同伴）
        self.gpeer = {}                       # 主机 → 那台的 gang.json（gang_sync 读；读不到、写到一半的沿用上次的）
        self.gang_ends = []                   # 本机成员跑完、停下的记录（gang.json 里留 GANG_KEEP_S；load_prev 读回）
        self.gang_miss = {}                   # (项目, 组名) → 凑不齐的起算时刻（gang_block：满 DEP_MISS_S 才报找不到）
        self.gang_known = {}                  # ((项目, 组名), (项目, 任务)) → (别的主机上的成员在哪台, 最近何时见到)：留 GANG_LATE_S（gang_lost；写进 gang.json 的 known，load_prev 读回）
        self.gang_doom = {}                   # (项目, 任务) → 本机没开跑、同一次开跑的同伴已失败的成员的原因（gang_lost 找、gang_doomed 记失败）
        self.gang_pub, self.gang_sig = None, None   # 上次写进 gang.json 的成员（没有成员后再写一次空的就停）、gang_poll 上次看到的同伴状态
        self.load_prev()
        self.ka_reg = None
        self.ka_checked, self.ka_idle, self.ka_why = 0.0, 0, None
        self.ka_wait = None                   # 保活被拉起、看门狗正持着平时不持的锁：{t0: 开始等的时刻, said: 满 LOCK_WAIT_S 记过事件}（#38）
        self.procs, self.mine = {}, set()     # 这一轮的进程表（scan_procs）与 labmon 任务的进程：找看门狗用
        self.watch_t, self.watch_seen = 0.0, set()   # 借来的主机上次找看门狗的时刻、记过事件的可能的看门狗
        self._contended = False               # 当前轮全池竞争态缓存，供 start/grant 放行新任务即刻初始化 c_spans 起点（#797）
        # 保活由 worker 管的前提：未禁用保活（LABMON_NO_KA!=1 且非原生 Windows，#224、#403）、有 ka.env（这台的保活配置）与随 worker 发来的 ka.sh（#105）；缺一样就当这台没配保活（keepalive.ctl 为假）
        self.no_ka = os.environ.get("LABMON_NO_KA") == "1" or _OS.is_windows()
        self.restrict_projects = os.environ.get("LABMON_RESTRICT_PROJECTS") == "1"
        self.foreign_reg = set()              # 已记过事件的不属于当前持有人允许范围的登记文件（#224）
        env = subprocess.run(["bash", "-c", '. "$1" 2>/dev/null; echo "${AGRI_ROOT:-}"; echo "${AGRI_KA_SCRIPT:+${AGRI_KA_DIR:-}/$AGRI_KA_SCRIPT}"', "_", _C.KA_ENV],
                             capture_output=True, text=True).stdout.split("\n") if (not self.no_ka) and os.path.exists(_C.KA_ENV) and os.path.exists(_C.KA_SH) else []
        keepalive_demo = env[0].strip() if env else ""
        self.ka_full = (env[1].strip() if len(env) > 1 else "") or None   # ka.sh 认的保活：python 跑这个脚本（完整路径）；别的保活它停不了
        if keepalive_demo:
            self.ka_reg = os.path.join(keepalive_demo, "queues", "labmon-" + host)
        elif self.no_ka:
            self.ka_why = "不接管保活（Windows 独立主机）" if _OS.is_windows() else "不接管保活（自动接入的组员服务器）"
        self.ka_ev = os.path.join(keepalive_demo, "keepalive", "events.log") if keepalive_demo else None   # ka.sh 记的停启与调用者

    def local_home(self):
        """当前 worker 是否运行在本机独立盘模式（环境变量 LABMON_STANDALONE=1、构造参数或 sched.json 下发）。"""
        return bool(getattr(self, "standalone", False) or getattr(self, "_sched_standalone", False))

    def shared_root(self):
        """当前主机对任务可见的共享盘根路径（唯一口径，#721/#739）：
        显式指定 LABMON_SHARED_ROOT（如 Colab 临时 Agent 的 --drive-root）时优先返回，保留本地盘 worker 状态隔离；
        否则独立本机盘主机返回空串，共享盘主机返回 DATA_ROOT。"""
        explicit = (os.environ.get("LABMON_SHARED_ROOT") or "").strip()
        if explicit:
            return explicit
        return "" if (getattr(self, "standalone", False) or getattr(self, "_sched_standalone", False)) else _C.DATA_ROOT

    def allow_shared_gpu(self):
        """是否允许外部活跃占卡时按剩余显存共享放行（缺省 False：默认整卡暂停放新任务，#114）。"""
        return bool(getattr(self, "_allow_shared_gpu", False))

    def allowed_projects(self, pol=None):
        """自动接入的组员服务器项目白名单硬隔离（#224）：
        - sched.json 下发了 allowed_projects 列表时仅放行列表内项目；显式下发 None（管理员持有人）时不限；
        - 启动带 LABMON_RESTRICT_PROJECTS=1 但尚未收到带 allowed_projects 的 sched.json 时 fail-closed（返回空集），
          防止借用归还/换人后的空窗期偷跑前任遗留队列。"""
        p = self.policy() if pol is None else pol
        if "allowed_projects" in p:
            ap = p.get("allowed_projects")
            return set(ap) if isinstance(ap, list) else None
        if getattr(self, "restrict_projects", False):
            return set()
        return None

    # ---- 日志与事件 ----
    def wlog(self, msg):
        d = os.path.dirname(self.p.log)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(self.p.log, "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (_C.now_str(), msg))

    def qlog(self, q, msg):
        with open(os.path.join(q["state"], "queue.log"), "a", encoding="utf-8") as f:
            f.write("%s %s\n" % (_C.now_tz(), msg))

    def event(self, kind, msg, **kw):
        """写 worker.log，同时记一条结构化事件（工作台的“最近事件”）。"""
        self.wlog(msg)
        with _C.flock(self.p.events):
            _C.append_jsonl(self.p.events, dict(kw, t=round(_C.time.time()), kind=kind, msg=msg))

    # ---- 临时指令 ----
    def load_overrides(self):
        """读 overrides.json，去掉过期的（并记事件）；pause --now 的按各自的停法停下这个项目正在跑的任务，只做一次（记 applied；
        带 once 的是命令行不带 --host 的 pause --now：停完照样当暂停挡着，等看板写来的 sched.json 里有了这个项目的全局暂停才删（全局的接着挡），
        最多留 ONCE_HOLD_S（看板一直没写来、或全局的还没送到就被 resume 了）。停完立刻删的话，sched.json 还没到，被停的任务下一轮就又放行了）。读改写在文件锁（flock）里：命令行 override add/rm 同时写也不丢。
        返回这些再接上看板写来的项目级暂停、优先（sched_ovr，所有主机生效）。"""
        with _C.flock(self.p.overrides):
            try:
                with open(self.p.overrides, encoding="utf-8") as f:
                    ovr = json.load(f)
            except (OSError, ValueError):
                ovr = []
            keep = [o for o in ovr if not o.get("until") or o["until"] > _C.time.time()]
            global_ovr = _C.sched_ovr(self.p.sched)
            for o in ovr:
                if o not in keep:
                    self.event("override", "临时指令到期：%s" % _C.ovr_text(o), **_C.ovr_fields(o, "expire"))
            now = [o for o in keep if o["kind"] == "pause" and o.get("now") and not o.get("applied")]
            for o in now:
                for j in self.running.values():
                    if j.get("project") == o.get("target") and not _C.is_hold(j["name"]):
                        self.stop_job(j)
                o["applied"] = True
            gp = {o["target"] for o in global_ovr if o["kind"] == "pause"}
            keep = [o for o in keep if not (o.get("once") and o.get("applied") and (o.get("target") in gp or _C.time.time() - (o.get("t") or 0) > _C.ONCE_HOLD_S))]
            if len(keep) != len(ovr) or now:
                _C.write(self.p.overrides, json.dumps(keep, ensure_ascii=False))
        lease_o = next((o for o in global_ovr if o["kind"] == "deadline" and o.get("target") == "lease" and o.get("at")), None)
        new_dl = float(lease_o["at"]) if lease_o else None
        if new_dl != self._lease_dl:
            if lease_o is not None:
                self.event("override", "临时指令生效：%s" % _C.ovr_text(lease_o), **_C.ovr_fields(lease_o, "add"))
            elif self._lease_dl is not None:
                prev_o = {"kind": "deadline", "target": "lease", "at": self._lease_dl, "until": None}
                self.event("override", "临时指令撤销：%s" % _C.ovr_text(prev_o), **_C.ovr_fields(prev_o, "rm"))
            self._lease_dl = new_dl
        return keep + global_ovr

    def gang_recheck(self, limits, gpus, apps, now):
        """admit 之后、gang_commit 之前：先放掉这一轮没重新留的（place 没在这一轮记过：让位给屏障、不再是队首），它们不再复核，
        否则复核一走 place 就把让位的旧预留刷成这一轮的，屏障一直被它挡着、同伴就绪后它还先开跑。
        再看这一轮留下的：在成员留资源之后放行的（回填：预计在留到的时刻之前跑完）可能用了它留着的资源，此刻它就开不了跑。
        按放行后的快照对它们再走一遍 place：还放得下的照留（就绪），放不下的放掉（gang.json 写 wait 与推演里何时放得下），
        免得同伴见它“已留好”先开跑、它跟不上。"""
        self.gang_hold = {k: h for k, h in self.gang_hold.items() if h["seen"] >= now}
        for k in sorted(self.gang_hold):
            h = self.gang_hold.get(k)              # 两组互让时可能已被前一个放掉
            if h:
                _S.place(h["x"], self.snapshot(limits, gpus, apps), _C.time.time())

    def override_hit(self, r, kinds=None, lasting=False):
        """挡住这个请求的临时指令：(指令种类, 原因)，没有为 None。看板据种类把车道标成暂停（drain 另报给同机各项目）。
        kinds 只看这几种（list_state 标清单暂停只看 pause、drain）。截止（续租、约定归还）不挡占位任务：它不占资源，
        续租、归还打断它也只是重开后接着等（推演里同样不挡，place 先放占位任务再看截止）。
        lasting：只看持久的挡法（截止、drain、pause、借来的主机只给别的项目用），跳过对方此刻超出预留（guest_block）：
        推演（forecast 排除哪些队列）用它，此刻才有的原因推演不模拟（#25）；真放行看全部。"""
        if not kinds:
            allowed = self.allowed_projects()
            if allowed is not None and r.get("project") not in allowed:
                return "owner", "项目 %s 不在当前持有人允许范围内，拒绝放行" % (r.get("project") or "?")
        deadlines = sorted((o for o in self.ovr if o["kind"] == "deadline" and o.get("at")),
                           key=lambda o: (o["at"], o.get("target") in ("borrow", "lease")))
        dl_idx = 0
        for o in self.ovr:
            if kinds and o["kind"] not in kinds:
                continue
            if o["kind"] == "drain":
                return "drain", "主机 drain 中（%s）" % _C.ovr_text(o)
            if o["kind"] == "guest":
                ps = [x for x in (o.get("target") or "").split(",") if x]
                if ps and r["project"] not in ps:
                    return "guest", "借来的主机只给 %s 用" % "、".join(ps)
                why = None if lasting else self.guest_block()
                if why:
                    return "guest", why
            if o["kind"] == "deadline" and o.get("at") and not _C.is_hold(r.get("name")):
                o = deadlines[dl_idx]
                dl_idx += 1
                (d, why), lab, at = self.req_dur(r, src=True, cut=True), _C.deadline_name(o), _C.now_str(o["at"])[5:16]
                if _C.time.time() >= o["at"]:
                    return "deadline", "%s %s 已到，不再放行" % (lab, at)
                if d is None:
                    if o.get("target") in ("borrow", "lease"):   # 约定归还与外租短租机到点前没估时的照常放，到点后一律不放（续租会重启容器，不放）
                        continue
                    return "deadline", "%s %s 前：没有估时，不放行" % (lab, at)
                if not _S.fits_before(_C.time.time(), d, o["at"], 1):
                    return "deadline", "%s %s 前跑不完（估 %.0f 分钟 = %s）" % (lab, at, d, why)
            if o["kind"] == "pause" and o.get("target") == r["project"]:
                return "pause", "项目 %s 暂停中（%s）" % (r["project"], _C.ovr_text(o))
        return None

    def stop_job(self, j):
        """按停法停下一个任务：boundary 等它跑完；term 发 SIGTERM；file:<路径> 写项目约定的停止请求文件。停下后重新排队，不记失败。"""
        mode = j.get("stop") or "boundary"
        if mode == "boundary":
            self.event("stop", "暂停：%s 按 boundary 等它跑完（这条队列登记的停法；要马上停就重新登记 --stop term 再 pause --now）" % j["name"],
                       name=j["name"], project=j.get("project"))
            return
        if not self.send_stop(j, mode):
            self.event("stop", "暂停：未能按 %s 停下 %s，原因见 worker 日志" % (mode, j["name"]),
                       name=j["name"], project=j.get("project"))
            return
        j["stopping"] = True
        self.event("stop", "暂停：按 %s 停下 %s" % (mode, j["name"]), name=j["name"], project=j.get("project"))

    def send_signal(self, j, sig):
        """向运行中任务发信号（POSIX 清单任务发给整个会话进程组，Windows 优雅停发 CTRL_BREAK_EVENT、强杀经 Win32 Job Object / 进程树）；严防误伤 worker 自身或 GPU 保活进程组。"""
        pid = j.get("pid")
        if not isinstance(pid, int) or pid <= 1 or pid == os.getpid():
            raise ValueError("非法的目标 PID：%r" % (pid,))
        ka_g = (self.ka_mine or {}).get("g")
        if ka_g and pid == ka_g:
            raise ValueError("拒绝向 GPU 保活进程组（PGID %d）发信号" % pid)
        force = sig == getattr(signal, "SIGKILL", 9)
        _OS.stop_process_tree(
            pid,
            is_slot=(j.get("kind") == "slot"),
            force=force,
            job=self._win_jobs.get(pid),
            procs=self.procs,
        )
        if force:
            self._win_jobs.pop(pid, None)

    def send_stop(self, j, mode):
        """发停止请求：term 发 SIGTERM（清单任务发给整个会话的进程组）；file:<路径> 写项目约定的停止请求文件。"""
        try:
            if isinstance(mode, str) and mode.startswith("file:"):
                text = "labmon：%s 停下 %s\n" % (_C.now_str(), j.get("project"))
                if j.get("kind") == "slot":
                    path = mode[5:] if os.path.isabs(mode[5:]) else os.path.join("/", mode[5:])
                    _C.write(path, text)
                else:
                    root = (j.get("q") or {}).get("root")
                    if not root:
                        raise ValueError("清单缺少 ROOT，无法写停止请求文件")
                    _C.write_queue_stop(root, mode, text)
            else:
                if j.get("kind") != "slot":
                    _C.queue_stop_path(mode)
                self.send_signal(j, signal.SIGTERM)
        except (OSError, ValueError) as e:
            self.wlog("停 %s 失败：%s" % (j["name"], e))
            return False
        return True

    def _match_kill_req(self, j, req):
        """核对终止请求是否精确命中运行中任务实例（project、name、pid、t0 及清单路径，防 PID 复用误杀）。"""
        if j.get("project") != req.get("project") or j.get("name") != req.get("name"):
            return False
        try:
            if int(j.get("pid") or 0) != int(req.get("pid") or 0):
                return False
        except (TypeError, ValueError):
            return False
        if req.get("t0") is not None:
            try:
                if abs(float(j.get("t0") or 0.0) - float(req["t0"])) > 2.0:
                    return False
            except (TypeError, ValueError):
                return False
        rq_root, rq_queue = req.get("root"), req.get("queue")
        if rq_root and rq_queue:
            q = j.get("q") or {}
            if not _P.same_list({"root": q.get("root"), "jobs": q.get("jobs")}, rq_root, rq_queue):
                return False
        return True

    def load_kills(self, now=None):
        """消费 hosts/<host>/kills.json 中的受控终止请求（#340）：锁内读并清空，精确核对运行中任务与进程身份后发 SIGTERM。"""
        if not os.path.exists(self.p.kills):
            return False
        now = _C.time.time() if now is None else now
        with _C.flock(self.p.kills):
            try:
                raw = json.loads(_C.read(self.p.kills, "[]") or "[]")
            except ValueError:
                raw = []
            reqs = raw if isinstance(raw, list) else []
            if not reqs:
                return False
            _C.write(self.p.kills, "[]")
        handled = False
        for req in reqs:
            if not isinstance(req, dict):
                continue
            rt = req.get("t")
            if isinstance(rt, (int, float)) and now - float(rt) > _C.KILL_EXPIRE_S:
                self.wlog("忽略已过期的终止请求：%s/%s（PID %s）" % (req.get("project"), req.get("name"), req.get("pid")))
                continue
            target = next((j for j in self.running.values() if self._match_kill_req(j, req)), None)
            if target is None:
                self.wlog("忽略未命中的终止请求：%s/%s（PID %s，任务已结束或实例不匹配）" % (req.get("project"), req.get("name"), req.get("pid")))
                continue
            if target.get("killing"):
                continue
            if not self.alive_job(target):
                self.wlog("忽略终止请求：%s（PID %d）进程已不在，等待本轮收尾" % (target["name"], target["pid"]))
                continue
            requeue = bool(req.get("requeue"))
            actor = str(req.get("by") or "user")
            mode_txt = "完成后重新排队" if requeue else "记为人工终止 .failed"
            if self.begin_kill(target, requeue, actor, now):
                handled = True
                if target.get("kind") != "slot" and not target.get("state_gone") and os.path.isdir(target["q"]["state"]):
                    self.qlog(target["q"], "人工终止 %s（操作人 %s，已向进程组 PID %d 发 SIGTERM，%s）" % (target["name"], actor, target["pid"], mode_txt))
                self.event("kill", "人工终止 %s（操作人 %s，已发 SIGTERM，%s）" % (target["name"], actor, mode_txt),
                           name=target["name"], project=target.get("project"), by=actor, requeue=requeue)
        return handled

    def begin_kill(self, j, requeue, actor, now):
        """向一个在跑的任务的进程组发 SIGTERM，记下终止状态（poll_kills 宽限 KILL_GRACE_S 后升级 SIGKILL，finish 按 killing 收尾）。
        受控终止（load_kills，#340）与共享清单被隔离的旧一格（fence_stop，#581）共用。发不出去时清掉 killing、记日志，返回 False。"""
        j["killing"] = {
            "requeue": requeue, "by": actor,
            "t_term": now, "t_kill": None,
            "pid": j["pid"], "pstart": _C.pstart(j["pid"]),
        }
        j["stopping"] = True
        try:
            self.send_signal(j, signal.SIGTERM)
            return True
        except (OSError, ValueError) as e:
            j.pop("killing", None)
            self.wlog("终止 %s（%s）发送 SIGTERM 失败：%s" % (j["name"], actor, e))
            return False

    def _pgrp_alive(self, j):
        """检查清单任务进程组/Job 进程树是否仍有存活成员（捕获/忽略优雅停信号的子进程在外层 shell 先退后仍可能活着）。"""
        if j.get("kind") == "slot":
            return False
        pid = j.get("pid")
        ka_g = (self.ka_mine or {}).get("g")
        if not isinstance(pid, int) or pid <= 1 or pid == os.getpid() or (ka_g and pid == ka_g):
            return False
        if not _OS.is_windows() and hasattr(os, "getpgrp") and pid == os.getpgrp():
            return False
        return _OS.is_pgrp_alive(pid, job=self._win_jobs.get(pid), procs=self.procs)

    def poll_kills(self, now=None):
        """异步非阻塞推进正在终止的任务：整棵进程组已退出则通知主循环立即收尾；超过 KILL_GRACE_S 仍存活则升级 SIGKILL。"""
        now = _C.time.time() if now is None else now
        wake = False
        for j in list(self.running.values()):
            ki = j.get("killing")
            if not ki:
                continue
            lead_up = self.alive_job(j)
            pgrp_up = self._pgrp_alive(j)
            if not lead_up and not pgrp_up:
                wake = True
                continue
            if ki.get("t_kill") is None and now - float(ki.get("t_term") or 0.0) >= _C.KILL_GRACE_S:
                if lead_up:
                    ps0 = ki.get("pstart")
                    if ps0 is not None:
                        cur_ps = _C.pstart(j["pid"])
                        if cur_ps is not None and cur_ps != ps0:
                            self.wlog("人工终止 %s：PID %d 启动时刻已变化，放弃升级 SIGKILL 防误杀" % (j["name"], j["pid"]))
                            ki["t_kill"] = now
                            continue
                try:
                    self.send_signal(j, getattr(signal, "SIGKILL", 9))
                    ki["t_kill"] = now
                    actor = ki.get("by") or "user"
                    if j.get("kind") != "slot" and not j.get("state_gone") and os.path.isdir(j["q"]["state"]):
                        self.qlog(j["q"], "人工终止 %s：SIGTERM 宽限 %ds 后仍未退出，已发 SIGKILL" % (j["name"], int(_C.KILL_GRACE_S)))
                    self.event("kill", "人工终止 %s（操作人 %s）：SIGTERM 宽限 %ds 后仍未退出，已发 SIGKILL" % (j["name"], actor, int(_C.KILL_GRACE_S)),
                               name=j["name"], project=j.get("project"), by=actor, requeue=bool(ki.get("requeue")))
                except (OSError, ValueError) as e:
                    ki["t_kill"] = now
                    self.wlog("人工终止 %s 升级 SIGKILL 失败：%s" % (j["name"], e))
        return wake

    def has_kills(self):
        """拍间快速检查是否有待消费的终止请求（避免每次都等满整个 TICK 周期）。"""
        if not os.path.exists(self.p.kills):
            return False
        raw = (_C.read(self.p.kills, "") or "").strip()
        return bool(raw and raw != "[]")

    def note_stop(self, j, why, how):
        """记下被停下重排的任务（how：void 独占被打扰作废、squeeze 被挤掉（对方或同卡回卡）、gang 跟着同组的停下），留 VOID_KEEP_S；看板据此告诉实验会话。"""
        t = _C.time.time()
        self.voided = [v for v in self.voided if v["t"] > t - _C.VOID_KEEP_S] + [
            {"t": round(t), "name": j["name"], "project": j.get("project"), "kind": j.get("kind", "queue"), "why": why, "how": how}]

    def void_job(self, j, why):
        """独占任务被打扰：结果不能用了，不管停法直接 SIGTERM；清单任务停下后重新排队，单元由申请方重新申请。
        成组的成员被作废记失败、不重排（finish），同组的跟着停下、也记失败（gang_watch）。"""
        j["stopping"], j["void"] = True, why
        self.send_stop(j, "term")
        if not j.get("gang"):
            self.note_stop(j, why, "void")
        self.event("void", "作废 %s：%s，结果不能用；%s" % (j["name"], why, "单元已停下" if j.get("kind") == "slot" else
                                                         "成组的任务记失败，同组的跟着停下" if j.get("gang") else "已停下、重新排队"),
                   name=j["name"], project=j.get("project"), why=why)

    # ---- 任务 ----
    def launch(self, r, gpus):
        """放行：gpus 是快照里选中的卡（place 给的）。从排到队首（单元：申请）到放行等了多久（分钟）记进运行中任务与用量记录，
        看板的调度卡算各项目平均等多久；占位任务不算。"""
        r["wait"] = None if _C.is_hold(r["name"]) or not r.get("since") else round((_C.time.time() - r["since"]) / 60, 1)
        return self.start(r["q"], r, gpus) if r["kind"] == "queue" else self.grant(r, gpus)

    @staticmethod
    def _cpu_affinity_pool():
        """返回适合纯 CPU 任务错峰绑核的 (逻辑核有序列表, 真实 cgroup CFS 配额)；不适用时返回 (None, None)。
        仅在以下条件同时满足时启用：
        1. Linux（非 macOS、非 WSL2）；
        2. 平台支持 os.sched_getaffinity / os.sched_setaffinity；
        3. 容器存在 cgroup CFS 配额（复用 measure.cpu_quota，不含配置软配额或 macOS 默认配额）；
        4. 当前进程可见逻辑核数大于 CFS 配额（未绑 cpuset）。"""
        if _M.is_darwin() or _M.is_wsl() or _OS.is_windows():
            return None, None
        ov = os.environ.get("LABMON_OS")
        if ov:
            if ov.lower() != "linux":
                return None, None
        elif not sys.platform.startswith("linux"):
            return None, None
        get_aff = getattr(os, "sched_getaffinity", None)
        set_aff = getattr(os, "sched_setaffinity", None)
        if not (callable(get_aff) and callable(set_aff)):
            return None, None
        quota = _M.cpu_quota()
        if not quota or quota <= 0:
            return None, None
        try:
            avail = sorted(get_aff(0))
        except OSError:
            return None, None
        if len(avail) <= quota:
            return None, None
        return avail, quota

    def _pick_cpu_affinity(self, job):
        """为纯 CPU 清单任务挑选互不重叠的逻辑核子集；返回 (核列表, 新游标) 或 (None, None)。
        仅对 gpus=0、非占位且显式声明 cpus>=1 的任务生效；GPU 任务与 cpus=0 轻量脚本不绑核。
        绑核数复用 sched.cpu_give 按纯 CPU 上限封顶（带 GPU 主机扣除 GPU 保底核），与 LABMON_CPUS 口径一致；
        若任务已触发 cpu_shrink 收小排队记账（est.cpus_set 存在且 est.cpus < est.cpus_set），再封顶到
        ceil(est.cpus) + 1（不超过原绑核上限与纯 CPU 上限），避免按低核放行后中途冲高顶爆容器（#301）；
        优先挑选未被其他运行中纯 CPU 任务占用的核，不足时按轮转游标补齐。"""
        if (job.get("ngpu", 1) or 0) > 0 or _C.is_hold(job.get("name")):
            return None, None
        cpus = job.get("cpus")
        if cpus is None or cpus < 1:
            return None, None
        avail, quota = self._cpu_affinity_pool()
        if not avail:
            return None, None
        q_info = self.info.get("cpu_quota")
        cap = _M.cpu_cap(q_info if q_info else quota, self.info.get("cpu_quota_src") if q_info else "cfs")
        eff = _S.cpu_give(int(math.ceil(cpus)), cap, 0, self.info.get("gpus") or ())
        est = job.get("est") or {}
        if est.get("cpus_set") and est.get("cpus") is not None and est["cpus"] < est["cpus_set"]:
            eff = min(eff, int(math.ceil(est["cpus"])) + 1)
        k = min(max(1, int(eff)), len(avail))
        used = {}
        for cores in self.cpu_aff.values():
            for c in cores:
                used[c] = used.get(c, 0) + 1
        n = len(avail)
        start = self._aff_cursor % n
        ring = avail[start:] + avail[:start]
        picked = sorted(ring, key=lambda c: used.get(c, 0))[:k]
        picked.sort()
        return picked, (start + k) % n

    def fail_unstarted(self, q, job, why, *, now=None):
        """未开跑任务的失败收尾唯一实现（供 start 启动异常与 deps.gang_doomed / gang_commit 共用）：
        写 .failed、qlog、failed 事件、0 分钟用量行（rc 为 null），成组任务同步写 gang_end("fail")。
        共享清单的一格（#581，shared_row）结果都在清单锁内提交：本机认领了的（启动失败）核对启动中的那一行还在才记 .failed 并删行（settle）；
        没认领过的（成组的同伴失败了、这一行还在队首等着）核对此刻没有主机认领、也没标完才记（mark_free）。没提交的（已被收回、已被别的主机认领或标完、锁不上：
        认领了的那一行留着，下一轮接管时记待核验）不记失败事件：用量行按停下重排记（requeued），成组按停下算，不让依赖与同伴当它失败了。"""
        st, name = q["state"], job["name"]
        shared = _Q.shared_row(q, job.get("attempt"))
        state_ok = shared or os.path.isdir(st)   # 共享清单的一格不靠 isdir（共享盘一时读不了会当成没有）：锁内提交自己核
        hit = True
        if state_ok:
            mk = [(".failed", "%s\n" % why)]
            try:
                if job.get("attempt"):
                    hit = _Q.settle(q, name, 0, self.host, job["attempt"], mk)
                elif shared:
                    hit = _Q.mark_free(q, name, mk)
                else:
                    open(os.path.join(st, name + ".failed"), "w", encoding="utf-8").close()
            except OSError:
                hit = not shared
            if hit:
                self.qlog(q, "失败 %s（%s）" % (name, why))
            else:
                self.qlog(q, "%s 没记失败（%s）：共享清单的这一格已被收回、已被别的主机认领或已标完，或清单锁不上，按停下算" % (name, why))
        if hit:
            self.event("failed", "失败 %s（%s）" % (name, why), name=name, project=q["project"])
        j = dict(job, kind="queue", q=q, project=q["project"],
                 t0=_C.time.time() if now is None else now,
                 gpus=[], use={}, est=None, excl=None, wait=job.get("wait"), void=None)
        if job.get("gang"):
            self.gang_end(j, "fail" if hit else "stop")
        self.usage_add(self.usage_rec(j, None, None, not hit))

    def _fail_start(self, q, job, err, *, log_written=False):
        """单条任务启动阶段（写临时脚本 / 打开日志 / Popen）遇 OSError 时的隔离收尾（#508）：
        不留僵尸 current、不进 running，补写任务日志后复用 fail_unstarted 记失败，
        让 worker 进程继续存活并调度同机其他正常任务。"""
        lg, name = q["logs"], job["name"]
        if not log_written:
            try:
                os.makedirs(lg, exist_ok=True)
                with open(os.path.join(lg, name + ".log"), "a", encoding="utf-8") as out:
                    out.write("===== %s labmon 启动失败：%s =====\n" % (_C.now_str(), err))
            except OSError:
                pass
        try:
            rel_lg = os.path.relpath(lg, q["root"])
            lg_disp = lg if rel_lg.startswith("..") else rel_lg
        except ValueError:
            lg_disp = lg
        log = "见 %s/%s.log" % (lg_disp.rstrip("/\\"), name)
        why = "启动失败：%s，%s" % (err, log)
        self.wlog("启动 %s 失败：%s" % (name, err))   # 记没记下 .failed 由 fail_unstarted 按提交结果写进清单日志
        self.fail_unstarted(q, job, why)
        return None

    def start(self, q, job, gpus):
        """开跑清单里的一个任务；返回 None。开跑前再核一次归属：这一轮收请求之后登记被 worker add 搬到别的主机或被移除（#95），
        或别的主机已放了这条清单（current 已在，#88），这次不放，返回 (等待原因, False)，下一轮按新的登记与 current 重来。
        核归属、起进程、写 current 在登记归属的锁里（reg_lock，与 worker add 同一把）。"""
        st, lg = q["state"], q["logs"]
        tmp_scripts = []
        with _Q.reg_lock(), contextlib.ExitStack() as stack:  # 核归属到写下 current 一气做完：搬登记（worker add）插不进来（Codex 审查 #120）
            if q.get("file") and not os.path.exists(q["file"]):
                return "这条清单的登记刚搬到别的主机或被移除，这次不放", False
            att = None
            if q.get("shared"):                      # 共享清单（#581）：清单锁内认领这一行（全池 par 核对、attempt 加一、写启动中的一行）
                try:
                    att, why, raced = _Q.claim_try(q, job["name"], self.host, _C.time.time())
                except OSError as e:
                    return "清单锁不上或状态读不了（%s），这次不放" % e, False
                if raced:                            # 多机并发认领撞车：静默跳过继续看下一行，不写 waiting 或发瞬态事件（#798）
                    self.excl_hold.pop(job["key"], None)
                    return _S.SKIP
                if why:
                    return why, False
            else:
                # 普通队列在同一把清单短锁（cur_lock）内完成：复核行仍在且未标完 → 起进程 → 写 current，
                # 既与 queue rm 删行清 .failed 原子互斥（#871），也保证开跑写 current 只进一次清单短锁
                stack.enter_context(_Q.cur_lock(q))
                mine = {(j["name"], j.get("pid")) for j in self.lane(q["key"])}
                if any(c[:2] not in mine for c in _Q.read_current(st)):   # 收请求之后别的主机已放了这条清单（两台都登记着，#88）：这次不放
                    return "这条清单的状态目录里已有别的主机放行的 current，这次不放", False
                if q.get("jobs_path"):
                    text = _C.read(q["jobs_path"], None)
                    if text is not None and job["name"] not in {n for n, _ in _Q.parse_jobs(text)}:
                        return "%s 已不在清单里，这次不放" % job["name"], False
                try:
                    ms = set(os.listdir(st))
                except OSError:
                    ms = set()
                if _Q.marked(ms, job["name"]):
                    return "%s 刚标完，这次不放" % job["name"], False
            if q["key"] not in self.active:
                _C.write(os.path.join(st, "lock"), str(os.getpid()))
                self.qlog(q, "队列启动 PID=%d 清单=%s（labmon worker）" % (os.getpid(), q["jobs"]))
                self.active.add(q["key"])
            rcf = _Q.rc_path(st, job["name"], att)
            if os.path.exists(rcf):
                os.remove(rcf)
            job = dict(job, attempt=att) if att else job
            sd, cd = _Q.scratch_dir(q["project"], job["name"]), _Q.cache_dir(q["project"])
            env = dict(os.environ, PYTHONUNBUFFERED="1", QUEUE_ROOT=q["root"], LABMON_SCRATCH=sd, LABMON_CACHE=cd)
            _P.apply_task_env(
                env,
                q["root"],
                self.shared_root(),
                case_insensitive=_OS.is_windows(),
            )
            env.pop("PYTHONPATH", None)
            _M.accel_env(env, gpus if job["ngpu"] > 0 else ())
            _M.cpu_env(env, self.cpus_for(job))     # 给它记账的核数：项目拿它设线程数、DataLoader 进程数（nproc 是宿主机的）；没设的 BLAS/OpenMP 线程数缺省同它
            # 命令放子 shell 里跑：清单行里的 exit 不会跳过写退出码。借来的主机上先调高自己的 oom_score_adj（子进程继承）
            nice_inc = _S.cpu_only_nice(job["ngpu"], self.info.get("gpus") or (), _C.is_hold(job["name"]))
            try:
                args, job_env, use_nice_cmd = _OS.build_job_command(
                    job["name"], job["cmd"], q["env"], rcf,
                    env=env, guest_adj=_C.GUEST_ADJ if self.guest() else None, nice_inc=nice_inc,
                    cleanup=tmp_scripts,
                )
            except OSError as e:
                _OS.cleanup_job_files(tmp_scripts)
                return self._fail_start(q, job, e)
            aff_cores, aff_next = self._pick_cpu_affinity(job)
            preexec = None
            if aff_cores:
                _mask = tuple(aff_cores)

                def _apply_aff():
                    try:
                        os.sched_setaffinity(0, _mask)
                    except OSError:
                        pass
                preexec = _apply_aff
            wj = None
            if _OS.is_windows():
                try:
                    wj = _OS.WinJob()
                    if not wj.handle:
                        wj.close()
                        wj = None
                except OSError as e:
                    self.wlog("创建 Windows Job Object 失败（将退回进程树终止）：%s" % e)
                    wj = None
            use_suspended = bool(wj is not None and wj.handle)
            popen_kw = _OS.job_popen_kwargs(preexec=preexec, nice_inc=nice_inc, suspended=use_suspended)
            # 与 clean_local 共用 scratch_lock：建单格临时目录、起进程并写 active_scratch 原子互斥，防止 clean 扫描到删除窗口误删新起任务
            start_err, log_written = None, False
            with _C.flock(self.p.scratch_lock):
                try:
                    for d in (sd, cd):
                        os.makedirs(d, exist_ok=True)
                    with open(os.path.join(lg, job["name"] + ".log"), "a", encoding="utf-8") as out:
                        g_lbl = ",".join("%d (MPS)" % c["i"] if c.get("backend") == "mps" else str(c["i"]) for c in gpus) or "无"
                        out.write("===== %s labmon 开始（GPU %s）=====\n" % (_C.now_str(), g_lbl))   # 分隔行，见 START_RE
                        out.flush()
                        try:
                            pr = subprocess.Popen(args,
                                                  cwd=q["root"], env=job_env, stdout=out, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                                  **popen_kw)
                        except OSError as e:
                            out.write("===== %s labmon 启动失败：%s =====\n" % (_C.now_str(), e))
                            out.flush()
                            start_err, log_written = e, True
                except OSError as e:
                    start_err = e
                except BaseException:
                    if wj is not None:
                        wj.close()
                    _OS.cleanup_job_files(tmp_scripts)
                    raise
                if start_err is not None:
                    if wj is not None:
                        wj.close()
                    _OS.cleanup_job_files(tmp_scripts)
                else:
                    if _OS.is_windows():
                        self._procs[pr.pid] = pr
                        if wj is not None:
                            try:
                                if wj.assign(proc_handle=getattr(pr, "_handle", None), pid=pr.pid):
                                    self._win_jobs[pr.pid] = wj
                                else:
                                    wj.close()
                            except OSError as e:
                                self.wlog("绑定 Windows Job Object 失败（PID %d，将退回进程树终止）：%s" % (pr.pid, e))
                                wj.close()
                            finally:
                                if use_suspended:
                                    _OS.resume_process_threads(pr.pid)
                    self._note_scratch(q["project"], job["name"], pr.pid)
            if start_err is not None:
                return self._fail_start(q, job, start_err, log_written=log_written)
            if not _OS.is_windows() and nice_inc and not use_nice_cmd:
                try:
                    cur_nice = os.getpriority(os.PRIO_PROCESS, pr.pid)
                    os.setpriority(os.PRIO_PGRP, pr.pid, min(19, cur_nice + nice_inc))
                except (AttributeError, OSError):
                    pass
            t0 = _C.time.time()
            if att:                                  # 启动握手：认领行的 PID 0 换成真 PID；行已被显式重试隔离（--force）就停掉刚起的进程，这次不算开跑
                fenced = False
                try:
                    fenced = not _Q.confirm_claim(q, job["name"], self.host, att, pr.pid)
                except OSError as e:
                    self.wlog("启动握手锁不上（%s）：认领行留着 PID 0，下一轮接管时记待核验" % e)
                if fenced:
                    try:
                        _OS.stop_process_tree(pr.pid, force=True)
                    except (OSError, ValueError):
                        pass
                    self.qlog(q, "认领的 %s（第 %d 次）已被重试隔离，刚起的进程已停" % (job["name"], att))
                    return "%s 刚被显式重试隔离，这次不放" % job["name"], False
            else:
                # 一行一个在跑的任务（并行清单有几行，#147）；放行的主机：别的主机据此不动它（run_elsewhere）
                # 已在上方通过 stack 持有 cur_lock(q)：current 读不了（不是没有）不能当成空的整份重写；写不下就停掉刚起的进程，这次不放
                cf = os.path.join(st, "current")
                try:
                    _C.write(cf, "".join(l + "\n" for l in (_C.read(cf, "", True) or "").splitlines() if l.split()) + _Q.cur_line(job["name"], pr.pid, t0, self.host) + "\n")
                except OSError as e:
                    try:
                        _OS.stop_process_tree(pr.pid, force=True)
                    except (OSError, ValueError):
                        pass
                    self.qlog(q, "%s 刚起，状态目录的 current 读写不了（%s），进程已停，这次不放" % (job["name"], e))
                    return "状态目录的 current 读写不了（%s），这次不放" % e, False
            self.par_note(q["key"], t0, 1)            # 往上加行的：加行门槛的间隔从这次开跑算；补位的不算（par_gate，#176）
        gtxt = "，".join("GPU %d %s" % (c["i"], c["uuid"]) for c in gpus)
        notes = ([gtxt] if gtxt else []) + ([job["flex"]] if job.get("flex") else []) + (["降优先级 nice +%d" % nice_inc] if nice_inc else []) + (["绑核 %d 个" % len(aff_cores)] if aff_cores else [])
        self.qlog(q, "开始 %s" % job["name"] + ("（%s）" % "；".join(notes) if notes else ""))
        k = _Q.run_key(q, job["name"])
        self.running[k] = dict(job, kind="queue", key=k, pid=pr.pid, t0=t0, q=q, gpus=[c["uuid"] for c in gpus], use={},
                                      project=q["project"], stop=q["stop"], oom0=_M.oom_kills(), fc0=_M.num(_M.cg("memory/memory.failcnt")),
                                      tmp_scripts=list(tmp_scripts))
        self._init_cspan(self.running[k])
        if aff_cores:
            self.cpu_aff[k] = aff_cores
            self._aff_cursor = aff_next
        ev_extra = ("；" + job["flex"] if job.get("flex") else "") + ("，降优先级 nice +%d" % nice_inc if nice_inc else "") + ("，绑核 %d 个" % len(aff_cores) if aff_cores else "")
        self.event("start", "开始 %s%s%s%s" % (job["name"], "（%s）" % gtxt if gtxt else "",
                                              "，独占%s" % {"gpu": "卡", "host": "整机"}[job["excl"]] if job.get("excl") else "", ev_extra),
                   name=job["name"], project=q["project"], queue=q["jobs"])
        return None

    def _note_scratch(self, project, name, pid):
        """在 scratch_lock 锁内记下刚放行任务的 (project, name) -> pid，供 clean_local 删除前复核防竞态。"""
        if not (project and name and isinstance(pid, int) and pid > 0):
            return
        try:
            cur = json.loads(_C.read(self.p.active_scratch, "{}") or "{}")
            if not isinstance(cur, dict):
                cur = {}
        except ValueError:
            cur = {}
        # 剔除已退出或不在 running 里的旧记录，防止 active_scratch.json 无限增长
        live = {k: v for k, v in cur.items() if isinstance(v, int) and v > 0 and self._pid_alive_fast(v)}
        key = "%s/%s" % (_C.NAME_RE.sub("_", project), _C.NAME_RE.sub("_", name))
        live[key] = pid
        _C.write(self.p.active_scratch, json.dumps(live, ensure_ascii=False))

    @staticmethod
    def _pid_alive_fast(pid):
        return _OS.is_pid_alive(pid)

    def _detach_win_jobs(self):
        """worker 正常退出（stop / --replace）前解绑全部 Windows Job Object，防止 KILL_ON_JOB_CLOSE 误杀在跑训练任务。"""
        for pid in list(self._win_jobs):
            wj = self._win_jobs.pop(pid, None)
            if wj is not None:
                wj.detach()

    def _init_cspan(self, j):
        """放行新任务（start / grant）时同步初始化竞争记账起点，确保两轮 tick 之间跑完的竞争期短任务也能经 usage_rec 补齐 c_spans（#797）。"""
        if _C.is_hold(j["name"]) or self.job_cards(j) <= 0:
            return
        j.setdefault("use", {}).update({"c_spans": [], "c_t": j["t0"], "c_on": bool(getattr(self, "_contended", False))})

    def grant(self, r, gpus):
        """放行一次单元申请：写 .ok（含选中的卡），申请方据此设 CUDA_VISIBLE_DEVICES 后 exec 原命令。"""
        base = os.path.join(_C.SLOTS, r["id"])
        nice_inc = _S.cpu_only_nice(r["ngpu"], self.info.get("gpus") or (), _C.is_hold(r["name"]))
        with _C.flock(self.p.scratch_lock):
            self._note_scratch(r.get("project"), r.get("name"), r.get("pid"))
            _C.write(base + ".ok", json.dumps({"gpus": [c["uuid"] for c in gpus], "accel": _M.accel_kind(gpus), "t": _C.time.time(), "cpus": self.cpus_for(r),
                                            "shared": self.shared_root(),
                                            **({"adj": _C.GUEST_ADJ} if self.guest() else {}),
                                            **({"nice": nice_inc} if nice_inc else {})}))
        if os.path.exists(base + ".why"):
            os.remove(base + ".why")
        self.running[r["key"]] = dict(r, t0=_C.time.time(), gpus=[c["uuid"] for c in gpus], use={}, pstart=_C.pstart(r["pid"]))
        self._init_cspan(self.running[r["key"]])
        extra = ("；" + r["flex"] if r.get("flex") else "") + ("，降优先级 nice +%d" % nice_inc if nice_inc else "")
        self.event("grant", "放行 %s 的单元 %s（%s）%s" % (r["project"], r["name"], "，".join("GPU %d" % c["i"] for c in gpus) or "不用 GPU", extra),
                   name=r["name"], project=r["project"])

    def lane(self, k):
        """这条清单（队列 key）此刻在跑的任务（并行清单有几个，#147），按开跑先后。"""
        return sorted((j for j in self.running.values() if _C.lane_key(j) == k), key=lambda j: j["t0"])

    def par_level(self, k, now):
        """这条清单（队列 key）近 PAR_REFILL_S 同时跑到过的行数（#176）：在跑的少于它时再放一行是补位（跑完空出的格），不是往上加；过期了为 0。"""
        n, t = self.par_hi.get(k, (0, 0))
        return n if now - t <= _C.PAR_REFILL_S else 0

    def par_note(self, k, now, add=0):
        """记下这条清单此刻同时跑着几行（#176）：不少于 par_level 的刷新它（达到过、这时还跑着这么多）。add=1 是 launch 刚放的那行（还没进 running）：
        超过 par_level 的是往上加，加行门槛的间隔（par_t）从它算；补位不动 par_t。一轮开头收尾之前（settle）、接管一行（adopt）也调，重启后在跑的行数就是达到过的。"""
        n, lv = len(self.lane(k)) + add, self.par_level(k, now)
        if add and n > lv:
            self.par_t[k] = now
        if n and n >= lv:
            self.par_hi[k] = (n, now)

    def par_gate(self, r, now, dry=False, running_n=None):
        """并行清单加行的门槛（#147）：这条清单已有行在跑时，再加一行要过它（第一行不过，同以前）。返回 (能放的卡号或 None 不限, 不加的原因或 None)。
        与 fit、调 par 提示同一条规则（local_cards：容器在限流不加；吃满了的卡（util_full 滞回，#579）、利用率低而上面在跑的被 CPU 卡住的卡不放），
        不用卡的行只看限流；要卡的另外同一条清单两次往上加行至少隔 PAR_STEP_S（利用率窗口来得及反映新加的那行）。
        补位（在跑的少于 par_level，#176）不等间隔、不因卡吃满不补：那个行数刚跑过、门槛没否掉它；只在有没吃满的卡时放在它们上面（同推演的 allowed）。
        容器在限流时补位也不补，记的行数降到此刻在跑的。真放行在 place 的 pre 里调；推演按此刻的结论当常量（forecast）。
        dry=True 时只读探测（不修改 par_hi），用于 gpu_dyn_reserve；running_n 可传入模拟快照里该清单已在跑的行数。"""
        k = r["q"]["key"] if r["kind"] == "queue" else None
        actual_n = len(self.lane(k)) if k else 0
        n = actual_n if running_n is None else running_n
        if not n:
            return None, None
        cards, why = self.local_cards()
        hot = why and self.throttle(now)
        if hot:                                   # 限流：补位也不补，记的行数降到此刻在跑的，之后往上加照间隔与利用率来
            if not dry:
                self.par_hi[k] = (n, now)
            return None, why
        if r["ngpu"] <= 0:                        # 不用卡的行：只看限流（CPU 记账另由 place 管），不等利用率
            return None, None
        if n < self.par_level(k, now):            # 补位：有这条清单能用的、没吃满的卡就只放它们，没有（卡都吃满）不限（同推演的 allowed 与 gpar）
            allowed = r["q"].get("gpus")
            return (cards if cards and [i for i in cards if allowed is None or i in allowed] else None), None
        if dry and n > actual_n:                  # 只读探测已往上模拟加过一行：再加需等 PAR_STEP_S，本轮不会再放
            return None, "这条清单本轮已往上加行，需等利用率窗口稳定后再加（并行 par=%d）" % (r["q"].get("par") or 1)
        left = _C.PAR_STEP_S - (now - self.par_t.get(k, 0))
        if left > 0:
            return None, "这条清单刚加过一行，%d 秒后看卡的利用率再决定加不加（并行 par=%d）" % (math.ceil(left), r["q"].get("par") or 1)
        return cards, why

    def alive_job(self, j):
        if j.get("kind") == "slot":
            return _C.cmdline(j["pid"]) is not None and (j.get("pstart") is None or _C.pstart(j["pid"]) == j["pstart"])
        return _C.alive(j["pid"], ("labmon-job:" + j["name"],))

    def finish(self, key):
        """收尾一个结束了的任务：单元清掉申请文件；清单任务按结果记 .done / .failed 或重新排队，记事件与用量行（requeued 按实际有没有重排）。
        清单任务依次：独占被打扰作废的重排；被挤掉的重排（借来的主机上被对方挤掉、同卡让出显存的任务回卡，至多 SQUEEZE_MAX 次）；跟着同组停下的（gang_stop）照它的 kind：stop 重排、fail 记失败；
        暂停时停下的重排；退出码 0 记完成；其余记失败。成组的成员被作废、跟着失败的同伴停下的都记失败（#180）；跑成功的（含 boundary 停法没停成、自己跑完的）照记完成。
        成组成员的结果记进 gang.json（gang_end），同伴按它决定跟不跟着停。
        记失败而进程自己退出码为 0 的（成组的跟着失败的同伴停下、被作废，收到停止请求后正常退出），用量行的 rc 记 null：
        依赖（dep_state）、估时与看板都只认 rc "0" 为跑成功，别的主机按用量行认它失败。"""
        j = self.running[key]
        rc = None
        if j.get("kind") != "slot" and not j.get("state_gone"):
            try:                                  # 退出码读不了（不是没有）：不当成没有（那会记失败），这一格留在 running，下一轮再收尾
                rc = _C.read(_Q.rc_path(j["q"]["state"], j["name"], j.get("attempt")), None, True)
            except OSError as e:
                if not j.get("rc_err"):
                    j["rc_err"] = True
                    self.wlog("%s 的退出码读不了，下一轮再收尾：%s" % (j["name"], e))
                return
        j = self.running.pop(key)
        self.cpu_aff.pop(key, None)
        wj = self._win_jobs.pop(j.get("pid"), None)
        if wj is not None:
            wj.close()
        self._procs.pop(j.get("pid"), None)
        _OS.cleanup_job_files(j.get("tmp_scripts"))
        name, oom, sq, requeue, failed, done_ok, pending = j["name"], None, None, False, False, False, None
        now = _C.time.time()
        mins = round(max(0.0, now - j["t0"] - _M.job_sus(j, now)) / 60, 1)
        if j.get("kind") == "slot":
            ki = j.get("killing")
            requeue = bool(ki.get("requeue")) if ki else bool(j.get("stopping"))     # 人工终止默认不重排；作废停下的单元由申请方重新申请
            for ext in (".req", ".ok", ".why"):
                f = os.path.join(_C.SLOTS, j["id"] + ext)
                if os.path.exists(f):
                    os.remove(f)
            if ki:
                self.event("kill", "人工终止单元 %s（操作人 %s，%s，%.0f 分钟）" % (name, ki.get("by") or "user", "重新排队" if requeue else "已结束", mins),
                           name=name, project=j["project"], by=ki.get("by"), requeue=requeue)
            else:
                self.event("end", "单元结束 %s（%s，%.0f 分钟）" % (name, j["project"], mins), name=name, project=j["project"])
        else:
            q = j["q"]
            state_ok = not j.get("state_gone") and os.path.isdir(q["state"])
            att = j.get("attempt")
            shared = _Q.shared_row(q, att)       # 共享清单的一格（#581）：标记攒着，最后在清单锁内核对行身份再写
            rcf = _Q.rc_path(q["state"], name, att)
            rc = rc if state_ok else None         # 开头已严格读过
            ki = j.get("killing")
            marks, notes = [], []

            def put(ext, text=""):
                if not state_ok:
                    return
                if shared:
                    marks.append((ext, text))
                else:
                    with open(os.path.join(q["state"], name + ext), "w", encoding="utf-8") as ff:
                        ff.write(text)

            def say(qmsg, kind=None, emsg=None, **kw):
                """这一格结果的清单日志 qmsg 与事件（kind、emsg）：攒着，结果提交之后由 after_commit 记；作废的不记（只记作废那条），锁不上的随 unsettled 等提交。"""
                notes.append((qmsg if state_ok else None, kind, emsg, dict(kw, name=name, project=j["project"])))
            if shared and state_ok and not _Q.holds(q, name, j["pid"], self.host, att):
                j["fenced"] = True                # 这一格已被显式重试隔离（queue retry --force）：结果作废，不写标记、不动 current
            oom = _M.oom_of(j, rc) if rc != "0" and not j.get("stopping") and not ki else None   # 停下的、作废的、人工终止的不认 OOM
            sq = self.squeezed_by(j, oom) if not ki else None
            if sq:
                self.squeezed[name] = self.squeezed.get(name, 0) + 1
            gs = j.get("gang_stop")
            if gs and not gs.get("sent") and rc == "0":   # boundary 停法没停成、自己跑成功了：照记完成
                gs = None
            if j.get("fenced"):                   # 退出码文件是这次认领自己的（a<N>），删掉；新的 attempt 写它自己的
                if state_ok and os.path.exists(rcf):
                    os.remove(rcf)
                self.void_note(j, rc)
            elif ki:                              # 受控人工终止（#340）：默认写 .failed 防死循环重拉，--requeue 按作废重排
                actor = ki.get("by") or "user"
                if ki.get("requeue"):
                    requeue = True
                    self.note_stop(j, "人工终止重排（%s）" % actor, "kill")
                    say("人工终止 %s（操作人 %s，退出码 %s），已清理并重新排队" % (name, actor, rc or "未知"),
                        "kill", "人工终止 %s（操作人 %s，已清理并重新排队）" % (name, actor), by=actor, requeue=True)
                else:
                    failed = True
                    put(".failed", "人工终止（操作人 %s）\n" % actor)
                    say("人工终止 %s（操作人 %s，退出码 %s，已记 .failed，不自动重拉）" % (name, actor, rc or "未知"),
                        "kill", "人工终止 %s（操作人 %s，已记 .failed，不自动重拉）" % (name, actor), by=actor, requeue=False)
            elif j.get("void") and not j.get("gang"):   # 独占被打扰作废的：重新排队（事件在作废时已记）；成组的记失败（下面）
                requeue = True
                say("作废 %s（%s），重新排队" % (name, j["void"]))
            elif sq and self.squeezed[name] <= _C.SQUEEZE_MAX:   # 被挤掉的（借来的主机上被对方、或同卡让出显存的任务回卡，squeezed_by）：不记失败，重新排队
                requeue, j["squeeze"] = True, sq
                self.note_stop(j, sq, "squeeze")
                say("被挤掉 %s（%s，退出码 %s），重新排队（第 %d 次）" % (name, sq, rc or "未知", self.squeezed[name]),
                    "squeeze", "被挤掉：%s（%s），重新排队（第 %d 次）" % (name, sq, self.squeezed[name]), why=sq)
            elif gs and gs["kind"] != "fail":     # 跟着同组的停下重排的（事件在 gang_stop 时已记）
                requeue = True
                self.note_stop(j, gs["why"], "gang")
                say("停下 %s（成组：%s，退出码 %s），重新排队" % (name, gs["why"], rc or "未知"))
            elif j.get("stopping") and not gs and not j.get("void"):   # 暂停时停下的：重新排队，恢复后重跑（续跑由项目自己负责）
                requeue = True
                say("停下 %s（暂停，退出码 %s），恢复后重跑" % (name, rc or "未知"), "stop", "已停下 %s，恢复后重跑" % name)
            elif rc == "0" and not gs and not j.get("void"):
                put(".done")
                done_ok = True                    # “完成”事件、写主副本、清单格临时（done_after）在结果提交之后：共享清单的锁内核对身份通过才做
            elif not state_ok and not gs and not j.get("void") and not sq and not oom:
                # 状态目录已被删除（孤儿接管或运行中途被删）：写不了 .rc 无法得知退出码，不重建已删目录、不误记失败，正常释放记账并记录结束（#310）
                shutil.rmtree(_Q.scratch_dir(j["project"], name), ignore_errors=True)
                (self.wdisk if self.local_home() and self.wdisk else self.ldisk).hint(os.path.dirname(_Q.scratch_dir(j["project"], name)))
                self.event("end", "结束 %s（状态目录已删除，退出码未知，%d 分钟）" % (name, int(mins)), name=name, project=j["project"])
            else:
                failed = True
                put(".failed")
                try:
                    rel_lg = os.path.relpath(q["logs"], q["root"])
                    lg_disp = q["logs"] if rel_lg.startswith("..") else rel_lg
                except ValueError:
                    lg_disp = q["logs"]
                log = "见 %s/%s.log" % (lg_disp.rstrip("/\\"), name)
                if gs:                            # 同组的失败了，按停法停下
                    why = "%s，已按停法停下（退出码 %s），%s" % (gs["why"], rc or "未知", log)
                elif j.get("void"):               # 成组的被作废：同伴跟着停下，两边都记失败
                    why = "作废：%s，成组的任务记失败，%s" % (j["void"], log)
                else:
                    why = "退出码 %s，%s" % (rc or "未知：进程被终止", log) \
                        + ("；%s，已重排 %d 次，不再重排" % (sq, _C.SQUEEZE_MAX) if sq else "；%s，同类下次估计抬高" % _C.OOM_SAY[oom] if oom else "")
                say("失败 %s（%s）" % (name, why), "failed", "失败 %s（%s）" % (name, why))
            committed = state_ok and not shared   # 整条清单的标记上面已写下；共享清单在锁内核对身份才算提交
            if state_ok and shared and not j.get("fenced"):
                try:
                    if _Q.settle(q, name, j["pid"], self.host, att, marks):
                        committed = True
                    else:                         # 写标记前一刻被隔离：作废
                        j["fenced"] = True
                        self.void_note(j, rc, "收尾时发现")
                except OSError as e:              # 锁不上：current 里的行留着，提交之后的事都交给 drain_unsettled 每轮重试（unsettled）
                    pending = (q["key"], name, att or j["pid"])
                    self.wlog("清单锁不上，%s 的收尾留到下一轮：%s" % (name, e))
            elif state_ok and not shared:         # 先删行再清退出码：删行写不下时接管还能按退出码收尾（同 queue.settle）
                with _Q.cur_lock(q):
                    _Q.drop_current(q["state"], name, j["pid"])
                if os.path.exists(rcf):
                    os.remove(rcf)
            gk = "stop" if requeue else "fail" if failed else "done"
            if not pending:                       # 提交了或确认作废：结果消息、成组结果、完成事件、主副本（after_commit）
                self.after_commit(j, gk, done_ok and committed, mins, notes)
        # 记失败而进程退出码为 0 的（成组的跟着同伴停下、被作废、人工终止）记 null：各处只认 "0" 为跑成功（#180、#340）；被对方挤掉或人工终止的不算 OOM
        # 被隔离的（fenced）照记用量（真用了卡），rc 记 null、requeued 记真（usage_rec）
        rec_rc = None if (j.get("killing") and not requeue) or (failed and rc == "0") or j.get("fenced") else rc
        rec = self.usage_rec(j, rec_rc, None if sq else oom, requeue)
        if pending:                               # 结果还没提交：结果消息、成组结果、完成事件、主副本与用量行都等 drain_unsettled 提交后按结果做
            self.unsettled[pending] = {"j": j, "marks": marks, "notes": notes, "gang": gk, "done": done_ok, "mins": mins, "rec": rec}
        else:
            self.usage_add(rec)

    def after_commit(self, j, gang_kind, done, mins, notes=()):
        """清单任务的结果提交（整条清单写下标记；共享清单在清单锁内核对行身份写下）或确认作废之后的事，finish 与 drain_unsettled 共用：
        这一格结果的清单日志与事件（notes：失败、人工终止、被挤掉、停下重排；被隔离作废的不记，作废时已另记一条）；
        成组同伴看到的结果（被隔离的按停下算）；跑成功、提交了的记“完成”事件，再写主副本、清本地临时（done_after）。"""
        q, name = j["q"], j["name"]
        if not j.get("fenced"):
            for qmsg, kind, emsg, kw in notes:
                if qmsg:
                    self.qlog(q, qmsg)
                if kind:
                    self.event(kind, emsg, **kw)
        if j.get("gang"):
            self.gang_end(j, "stop" if j.get("fenced") else gang_kind)
        if done and not j.get("fenced"):
            if not j.get("state_gone") and os.path.isdir(q["state"]):
                self.qlog(q, "完成 %s（%d 分钟）" % (name, int(mins)))
            self.event("done", "完成 %s（%d 分钟）" % (name, int(mins)), name=name, project=j["project"])
            self.done_after(j)

    def void_note(self, j, rc, when=""):
        """共享清单的一格结果作废（被 queue retry --force 收回，或主机被标归还后别的成员代收了，#581）：清单日志与事件各记一条，
        finish（收尾前预检、锁内提交时）与 drain_unsettled（补写时）共用；这一格别的结果消息都不记（after_commit）。"""
        q, name = j["q"], j["name"]
        msg = "%s（第 %s 次认领）%s已被隔离，这次结果作废（退出码 %s）" % (name, j.get("attempt") or 1, when, rc or "未知")
        if not j.get("state_gone") and os.path.isdir(q["state"]):
            self.qlog(q, msg)
        self.event("interrupt", msg, name=name, project=j["project"])

    def drain_unsettled(self):
        """共享清单收尾时清单锁不上、结果还没提交的几格（unsettled，#581）：每轮在收尾之后重试一次，不靠 current 里那一行还在。
        锁内核对身份还在就写下标记，接着做提交之后的事（after_commit：结果消息、成组结果、完成事件、主副本）并记用量行；身份已不在（被 queue retry --force 收回、被代收）的按作废记：
        不写标记，成组按停下算，用量行记 rc null、requeued、fenced（真用了卡，照记）。锁还是不上的留到下一轮。worker 重启时这份缓存没了：
        那一行还在 current 里的，接管时按退出码文件重新收尾一次。"""
        for uk, u in list(self.unsettled.items()):
            j = u["j"]
            try:
                hit = _Q.settle(j["q"], j["name"], j["pid"], self.host, j.get("attempt"), u["marks"])
            except OSError:
                continue
            del self.unsettled[uk]
            rec = u["rec"]
            if not hit:
                j["fenced"] = True
                self.void_note(j, rec.get("rc"), "补写标记时发现")
                rec = dict(rec, rc=None, requeued=True, fenced=True)
            self.after_commit(j, u["gang"], u["done"] and hit, u["mins"], u["notes"])
            self.usage_add(rec)

    def usage_add(self, rec):
        """用量行续写进本机 usage.jsonl（加锁；下一轮 reload_hist 读回来，各主机的记录都在共享盘上）。"""
        with _C.flock(self.p.usage):
            _C.append_jsonl(self.p.usage, rec)

    def done_after(self, j):
        """清单任务跑成功、结果已提交（整条清单写下 .done；共享清单在清单锁内核对行身份写下）之后：needs= 的本地文件写成共享盘主副本（publish），
        清掉这一格的本地盘临时。被隔离作废的一格不做：旧 attempt 的输出不当主副本（#581）。"""
        self.publish(j)
        sd = _Q.scratch_dir(j["project"], j["name"])
        shutil.rmtree(sd, ignore_errors=True)   # 失败的留着查
        (self.wdisk if self.local_home() and self.wdisk else self.ldisk).hint(os.path.dirname(sd))      # 本地盘上这个项目的单格临时少了一份

    def usage_rec(self, j, rc, oom, requeue):
        """一个结束了的任务的用量行（usage.jsonl 的一行，finish 与没开跑就跟着记失败的成组成员 gang_fail_unstarted 共用）：
        rc 退出码（字符串；记失败而退出码为 0 的由调用方传 None）、oom 失败是不是 OOM、requeue 有没有重新排队。"""
        u = j.get("use") or {}
        now = _C.time.time()
        gpu_used = u.get("v_last") is not None or (u.get("vram_peak") or 0) > 0
        sus = round(_M.job_sus(j, now))
        cards = round(self.job_cards(j), 3)
        c_spans = [list(s) for s in (u.get("c_spans") or ()) if isinstance(s, (list, tuple)) and len(s) == 2 and s[1] > s[0]]
        if cards > 0 and not _C.is_hold(j["name"]) and u.get("c_on"):
            c_t = u.get("c_t")
            if c_t is None:
                c_t = j["t0"]
            if now > c_t and now - c_t <= _C.STATUS_STALE_S:
                c_spans = _P.merge_spans(c_spans, c_t, now)
        return {"t0": round(j["t0"]), "t1": round(now), "min": round(max(0.0, now - j["t0"] - sus) / 60, 1), "sus": sus, "kind": j.get("kind", "queue"),   # 起止时刻（epoch 秒）；min 已扣 SIGSTOP 挂起，sus 另记挂起秒数（#149）
               "root": j["q"]["root"] if j.get("q") else None, "queue": j["q"]["jobs"] if j.get("q") else None,
               "project": j.get("project"), "name": j["name"], "tag": j.get("tag"), "rc": rc, "gpus": j["gpus"],
               "vram": j.get("vram"), "est": j.get("est"), "excl": j.get("excl"),
               # 失败是不是 OOM（oom_of："vram" / "ram"，不是为 None；被挤掉的不算）：estimate 不把它的峰值当历史，按 est 与峰值抬高同类的估计（#62）
               "oom": oom,
               "ram_peak": u.get("ram_peak"), "vram_peak": u.get("vram_peak"), "gpu_util": u.get("util_mean"),
               # GPU 段（#582，measure 记的）：v_back 离卡满 VRAM_REL_S 后又回卡几次（vram_tail_ok 据此判同类能不能让出显存），v_tail 最后一次离卡到结束几分钟；没用过卡的都为 None
               "v_back": u.get("v_back", 0) if gpu_used else None,
               "v_tail": round(max(0.0, now - u["v_off"]) / 60, 1) if gpu_used and u.get("v_off") is not None else 0.0 if gpu_used else None,
               "cores_mean": round(u["cpu_s"] / u["wall_s"], 2) if u.get("wall_s") else None,
               "conc": u.get("conc"),                  # 同卡平均几条 labmon 任务（含自己；不用卡的为 None）：duration 按它挑同类记录（#67）
               # 核数与读写的 1 分钟峰值（MiB/s）、累计读写字节（rchar / wchar，含共享盘与命中页缓存的），清单的 cpus=、io= 提示（cores_peak 是同类 CPU 估计的历史）
               "cores_peak": u.get("cores_peak"), "rd_peak": u.get("rd_peak"), "wr_peak": u.get("wr_peak"), "rd_b": u.get("rd_b"), "wr_b": u.get("wr_b"),
               "cpus": j.get("cpus"), "io": j.get("io"),
               # 那次开跑导出的 LABMON_CPUS（cpus_for：按这台配额封顶后的；没开跑的为 None）：cpu_shrink 按它认峰值是不是在这么多线程下跑出来的（#99）
               "give": self.cpus_for(j) if j.get("est") else None,
               # 运行期间同卡、同机有没有别的任务或进程：计时结果据此核对是否真的独占
               # void 只记重排了的作废（成组的作废记失败，不带 void：依赖与看板据此认失败）
               "with_gpu": u.get("with_gpu", []), "with_host": u.get("with_host", []), "void": j.get("void") if requeue else None,
               # 估时与 GPU 型号给 duration 算 实际/估时；停下重排的（暂停、作废、被挤掉）只跑了一段，不进时长
               "est_min": j.get("est_min"), "gpu": self.model() if j["gpus"] else None,
               "cards": cards,                         # 公平份额按它记用量
               "c_spans": c_spans if cards > 0 and not _C.is_hold(j["name"]) else [],   # 竞争期动态时间切片（#797；显式写 [] 区分无此字段的旧行）
               "wait": j.get("wait"),                 # 放行前等了多久（分钟，launch 记的；接管来的没有）
               "gang": j.get("gang"),                 # 成组的组名（#180；同组的另几条按 项目 + 组名 认）
               # 共享清单被显式重试隔离、结果作废的一格（fenced，#581）也记 requeued：这一行已交给新的 attempt，依赖（dep_state）、估时与看板
               # 都按停下重排的看，不拿它盖掉新 attempt 的结果
               "requeued": bool(requeue or j.get("fenced")),
               **({"attempt": j["attempt"]} if j.get("attempt") else {}),   # 共享清单的第几次认领（#581）：代收补记时据此认那台记没记过
               **({"fenced": True} if j.get("fenced") else {})}

    def load_prev(self):
        """读上一个 worker 的状态：接管任务时找回所用的卡、估计值与用量峰值（搬走的清单上手里的任务只靠它找，adopt_left），
        以及近一天的作废记录。构造时读一次；run --replace 等旧 worker 跑完最后一轮退出后再读一次，它最后一轮放的也接得上（Codex 审查 #120）。"""
        try:
            with open(self.p.status, encoding="utf-8") as f:
                old = json.load(f)
            self.prev = {(j.get("root"), j.get("queue"), j["name"], j["pid"]): j for j in old.get("running", [])}
            self._lease_dl = next((float(o["at"]) for o in old.get("overrides") or []
                                   if o.get("kind") == "deadline" and o.get("target") == "lease" and o.get("at")), None)
            self.voided = [v for v in old.get("voided") or [] if v.get("t", 0) > _C.time.time() - _C.VOID_KEEP_S]
            kf = old.get("kafight") or {}         # 保活被拉起的告警撑满 FIGHT_S，不因重启提前消失（#124）；两次读以后一次（旧 worker 最终的状态）为准
            hits = [t for t in kf.get("hits") or [] if t > _C.time.time() - _K.FIGHT_S]
            self.ka_hits, self.fight = (hits, {"t": kf.get("t"), "who": kf.get("who")}) if hits else ([], None)
            fresh = _C.time.time() - (old.get("t") or 0) <= _C.STATUS_STALE_S
            if fresh:                             # 停得不久（升级、重启接管）：找不到的起算时刻沿用；停久了别处的清单可能早变了，从头计时
                self.dep_miss = {(p, n): t for p, n, t in old.get("dep_miss") or []}
                # 清单行开始等的时刻同样沿用：不然每次部署重启都从头计时，屏障与防饿死门槛（STARVE_S）永远等不满（#586）；被挡着的本来就从解除时起算，不沿用
                self.prev_since = {(w.get("root"), w.get("queue"), w["name"]): float(w["since"]) for w in old.get("waiting") or []
                                   if w.get("kind", "queue") == "queue" and w.get("name") and isinstance(w.get("since"), (int, float))
                                   and not w.get("held") and not w.get("dep")}
                ph_old = old.get("pool_holds")
                if isinstance(ph_old, list):
                    self.pool_holds = [[str(x[0]), str(x[1])] for x in ph_old if isinstance(x, list) and len(x) == 2 and x[0] and x[1]]
            # 要卡时停着的保活：重启那段里被拉起，接管后第一轮照样记“保活被拉起”（#124）；停久了那段里怎样说不准，不沿用
            self.ka_off, self.ka_stop_t = (True, old["ka_stop"]) if fresh and old.get("ka_stop") else (False, 0.0)
            ks = (old.get("keepalive") or {}).get("stuck") if fresh else None   # 停不了的保活：接着算，不重复记事件（#102）
            self.ka_fail = dict(ks, said=True) if ks else None
            km = (old.get("keepalive") or {}).get("mine")   # 自己开的保活：停多久都沿用，按出生时钟认（ka_groups 对不上就清掉，换了容器不会认错）
            self.ka_mine = km if isinstance(km, dict) and {"g", "born"} <= set(km) else None
            self.thr_since = (old.get("throttle") or {}).get("since") if fresh else None   # 限流的起算时刻：升级、重启不从头计时
            g_old = old.get("guest") if fresh and isinstance(old.get("guest"), dict) else {}
            bs_old = g_old.get("back_since") if isinstance(g_old.get("back_since"), dict) else {}
            self.back_since = {str(k): float(v) for k, v in bs_old.items() if isinstance(v, (int, float))}
            dg = old.get("disk_gate")
            if fresh and isinstance(dg, dict):
                self.disk_gate = {k: dg.get(k) for k in ("on", "why", "free_gb", "stop_gb", "quota_gb", "work_gb")}
                self.disk_gate["on"] = bool(self.disk_gate.get("on"))
            if fresh:
                for g in (old.get("info") or {}).get("gpus") or []:
                    if isinstance(g, dict) and g.get("uuid") and g.get("unacct_busy"):
                        mb = float(g.get("unacct_mb") or 0.0)
                        self.other["unacct"][g["uuid"]] = {"mb": mb, "deduct": mb, "util": g.get("util"),
                                                           "busy": True, "why": g.get("unacct_why") or ""}
            # 跑空登记的空置起点与休眠态（#164）：重启照常沿用，不重置 2 天倒计时；记着休眠时的清单与登记 file_sig，停机期间变动也会醒来
            ri = old.get("reg_idle") if isinstance(old.get("reg_idle"), dict) else {}
            self.reg_idle = {str(k): {"since": float(v["since"]),
                                      "sig": tuple(v["sig"]) if isinstance(v.get("sig"), list) and len(v["sig"]) == 3 else None,
                                      "rsig": tuple(v["rsig"]) if isinstance(v.get("rsig"), list) and len(v["rsig"]) == 3 else None,
                                      "sleep": bool(v.get("sleep"))}
                             for k, v in ri.items() if isinstance(v, dict) and isinstance(v.get("since"), (int, float))}
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            self.prev, self.voided = {}, []
        # 成组成员近一天的结果（gang.json 里结束了的）：重启后照样告诉同伴（#180）
        g = _DP.gang_file(self.host) or {}
        self.gang_ends = [e for e in g.get("members") or [] if isinstance(e, dict) and e.get("state") in ("done", "fail", "stop")
                          and _C.time.time() - (e.get("t1") or 0) < _C.GANG_KEEP_S]
        self.gang_pub = g.get("members") or None
        self.gang_known = {((p, gn), (p, n)): (h, t) for p, gn, n, h, t in (k for k in g.get("known") or [] if isinstance(k, list) and len(k) == 5)
                           if _C.time.time() - (t or 0) <= _C.GANG_LATE_S}

    def adopt(self, q, cur, state_gone=False):
        """接管上一个 worker 留下的一个任务（current 的一行 cur，read_current；并行清单逐行调，#147；别的主机放行的不接管，requests 先过 run_elsewhere）：
        还在跑的继续盯；跑完了的按 .rc 记账；进程没了又没有 .rc 的（服务器重启）重跑。
        state_gone 为真或状态目录已不存在时，不写 lock、不重建已删状态目录，收尾时安全跳过状态目录写盘（#310）。"""
        name, pid, t0, who = cur[:4]
        att = cur[4] if len(cur) > 4 else None    # 共享认领的第几次（#581）；普通行为 None
        shared = _Q.shared_row(q, att)
        uk = (q["key"], name, att or pid)
        if uk in self.unsettled:                  # 这一格本 worker 已收过尾、只是结果还没提交：由 drain_unsettled 补写，不再接管、不再收尾一遍
            return
        local = not who or who == self.host       # 别的主机放的（那台已归还，run_elsewhere 才放过来）：PID 是另一个容器的，这里同号的进程不是它
        old = self.prev.get((q["root"], q["jobs"], name, pid), {})
        cmd = _Q.job_cmd(q, name) or old.get("cmd") or ""
        jh = _Q.hints(cmd)
        if not cmd:                               # 清单与 old["cmd"] 都缺失时从上一份状态兜底资源提示，避免记账与绑核恢复丢字段
            if old.get("gpus") == []:
                jh["ngpu"] = 0
            for fk in ("vram", "cpus", "est_min", "tag", "io", "gang", "gn"):
                if old.get(fk) is not None and not jh.get(fk):
                    jh[fk] = old[fk]
        gpus = old.get("gpus")
        if gpus is None:                          # 上一份状态里没有它（旧 worker 没写过状态）：从进程的 CUDA_VISIBLE_DEVICES 找回，只认此刻看得到的卡
            gtab = _M.gpu_table(mps_vram_gb=self._mps_vram_gb)
            known = {g["uuid"] for g in gtab}
            gpus = [u for u in (_C.proc_env(pid, "CUDA_VISIBLE_DEVICES") or "").split(",") if u in known] if local else []
            if not gpus and local and jh.get("ngpu", 1) > 0 and len(gtab) == 1 and gtab[0].get("backend") == "mps":
                gpus = [gtab[0]["uuid"]]          # macOS 无 /proc/<pid>/environ 且 MPS 下 CUDA_VISIBLE_DEVICES=""，单逻辑 MPS 卡按 ngpu>0 找回
        use = dict(old.get("use") or {})
        use.pop("sus_on", None)               # 接管时保留已确认的 sus_s，重建挂起观测基线，不把停机未观测时段计为挂起（#149）
        gone = bool(state_gone or not os.path.isdir(q["state"]))
        job = dict(jh, name=name, cmd=cmd, kind="queue", pid=pid, t0=t0, q=q, project=q["project"], stop=q["stop"],
                   gpus=gpus, use=use, oom0=old.get("oom0"), fc0=old.get("fc0"), owner_gpu=old.get("owner_gpu"), io_sus=old.get("io_sus"),
                   cpu_fit=old.get("cpu_fit"), gang_with=old.get("gang_with"), gang_stop=old.get("gang_stop"),
                   killing=old.get("killing"))
        if att:
            job["attempt"] = att
        if gone:
            job["state_gone"] = True
        job["excl"] = old.get("excl", job["excl"])
        if (job["gang_stop"] and job["gang_stop"].get("sent")) or job.get("killing"):   # 停止/人工终止请求已发：收尾照原规则记
            job["stopping"] = True
        job["est"] = old.get("est") or _S.estimate(self.hist, dict(job, root=q["root"], queue=q["jobs"]), resets=getattr(self, "hist_resets", None))
        try:                                      # 本次退出码：读不了（不是没有）的这一轮不接管，免得当成没留退出码记中断或待核验
            rc = None if gone else _C.read(_Q.rc_path(q["state"], name, att), None, True)
        except OSError as e:
            self.wlog("%s 的退出码读不了，这一轮不接管：%s" % (name, e))
            return
        k = job["key"] = self.free_key(q, name)
        if local and (_C.alive(pid, ("labmon-job:" + name,)) or (job.get("killing") and self._pgrp_alive(job))):
            self.running[k] = job
            if (job.get("ngpu", 1) or 0) == 0 and not _C.is_hold(name) and job.get("cpus") is not None and job["cpus"] >= 1:
                avail, _ = self._cpu_affinity_pool()
                if avail:
                    try:
                        cur_aff = sorted(os.sched_getaffinity(pid))
                        if cur_aff and len(cur_aff) < len(avail):
                            self.cpu_aff[k] = cur_aff
                    except OSError:
                        pass
            self.active.add(q["key"])
            self.par_note(q["key"], _C.time.time())  # 重启接管：上一个 worker 同时跑着的行数算达到过的，跑完补回不等间隔（#176）
            if not gone:
                _C.write(os.path.join(q["state"], "lock"), str(os.getpid()))   # lock 改指本进程，看板才认得队列还在
            self.wlog("接管运行中的 %s（PID %d%s）" % (name, pid, "，状态目录已删除" if gone else ""))
        elif rc is not None:
            self.running[k] = job
            self.finish(k)
        elif local and _C.alive(pid, ("gpu_queue",)) or (not gone and _C.alive(_C.read_pid(os.path.join(q["state"], "lock")), ("gpu_queue",))):
            pass                                  # 旧 gpu_queue.sh 还在管这条队列
        elif not gone and shared:                 # 共享清单（#581 契约 ③）：进程已不在、没有本次退出码，结果未知：记待核验，不自动重跑
            why = "启动握手没做完（worker 在起进程前后退出）" if not pid else "进程已不在、没有留下退出码（多半是容器重启或续租）"
            try:
                hit = _Q.settle(q, name, pid, who or self.host, att, [_Q.verify_mark(att, who or self.host, why)])
            except OSError as e:
                self.wlog("清单锁不上，%s 的待核验留到下一轮：%s" % (name, e))
                return
            if job.get("gang"):                   # 同伴按它停下重排（同整条清单的中断；已被收回的同样按停下算）
                self.gang_end(job, "stop")
            if hit:
                self.qlog(q, "中断 %s（%s），记待核验，等项目方 labmon queue retry" % (name, why))
                self.event("interrupt", "中断 %s（%s），记待核验，不自动重跑" % (name, why), name=name, project=q["project"])
        elif not gone:
            with _Q.cur_lock(q):
                _Q.drop_current(q["state"], name, pid)
            if job.get("gang"):                   # 同伴按它停下重排
                self.gang_end(job, "stop")
            self.qlog(q, "中断 %s（进程已不在，未留退出码：多半是服务器重启），重新排队" % name)
            self.event("interrupt", "中断 %s（进程已不在，多半是服务器重启），重新排队" % name, name=name, project=q["project"])

    def free_key(self, q, name):
        """接管、改记名下时给在跑的 name 用的 key：照 run_key；那个 key 已被这条清单另一个在跑的占着（运行中把 par 调小、删掉了声明，
        几行还在跑，#147）时用逐行的 `队列 key|任务名`，几行各自跟到收尾，不互相盖掉。"""
        k = _Q.run_key(q, name)
        return k if k not in self.running or self.running[k]["name"] == name else q["key"] + "|" + name

    def rekey(self, q):
        """这条清单换了登记文件名、手上在跑的还记在旧名下时（11-06 前不带目录哈希的登记搬走再搬回来，搬回来的用 qslug，#95）：
        沿用那一项、改记到新名下，不再按新名接管一次（同一个任务盯两份，收尾时一份成功一份失败）。状态目录一条清单一个，按它认。"""
        st = os.path.normpath(q["state"])
        for k, j in list(self.running.items()):
            if j.get("q") and j["q"]["key"] != q["key"] and os.path.normpath(j["q"]["state"]) == st:
                old = j["q"]["key"]
                nk = self.free_key(q, j["name"])
                if nk not in self.running:
                    self.running[nk] = dict(self.running.pop(k), key=nk, q=q)
                    if k in self.cpu_aff:
                        self.cpu_aff[nk] = self.cpu_aff.pop(k)
                if old in self.active:
                    self.active.discard(old)
                    self.active.add(q["key"])

    def adopt_left(self, queues):
        """登记已搬走（worker add 到别的主机，#95）或已摘除、上一个 worker 手上还在跑的任务：照样接管、盯到跑完收尾（.done、用量记录），
        登记着它的那台这期间按 current 里放行的主机等它（run_elsewhere）；进程没了的照旧记中断，由登记着它的那台重跑。
        只认 current 还是上一份状态里的那个任务（名称与 PID 对得上、是这台放的）：那台已经接着跑了的不动。
        若队列已被摘除且状态目录或 current 已删除，但本机该 PID 仍存活且命令行精确匹配 `"labmon-job:" + name`，
        仍将其接管纳入 self.running 继续记账与监控（标记 state_gone），避免沦为匿名外部进程导致超卖与限流（#310）；
        进程已死且无 current 时不误接管也不误报中断。第一轮在接管登记着的队列之前调。
        登记着的共享清单（#581）上一个 worker 放的、进程还在的也在这里接管：current 里已没有它（worker 停着时被 queue retry --force 收回、
        别的主机接着认领了）的，shared_round 只从 current 接管就找不到它；接进来后同一轮 shared_round 核对行身份，按隔离停下（fence_stop）。"""
        mine = {(os.path.normpath(q["root"]), q["jobs"]): q for q in queues}
        for j in list(self.prev.values()):
            root, jobs = j.get("root"), j.get("queue")
            if j.get("kind") != "queue" or not root or not jobs or not j.get("project"):
                continue
            sq = mine.get((os.path.normpath(root), jobs))
            if sq is not None and sq.get("shared"):  # 共享清单（#581）：进程还在的先接管，这一轮 shared_round 照常核对；current 里已没有它的（被 --force 收回）按隔离停下
                name, pid = j.get("name"), j.get("pid")
                if (name and pid and not any(r.get("name") == name and r.get("pid") == pid for r in self.running.values())
                        and _C.alive(pid, ("labmon-job:" + name,))):
                    t0 = j.get("t0") if isinstance(j.get("t0"), (int, float)) else _C.time.time()
                    self.adopt(sq, (name, pid, t0, self.host, j.get("attempt")))
                continue
            if sq is not None:
                continue
            q = _Q.load_queue({"_slug": _Q.qslug(root, jobs), "root": root, "jobs": jobs, "project": j["project"], "stop": j.get("stop")})
            _Q.list_jobs(q)                          # 并行数（q["par"]）：key 照它定
            matched = False
            for cur in _Q.read_current(q["state"]):
                if cur[:2] == (j["name"], j["pid"]) and cur[3] in (None, self.host):
                    self.adopt(q, cur)
                    matched = True
            if not matched:
                name, pid = j.get("name"), j.get("pid")
                if name and pid and not any(r.get("name") == name and r.get("pid") == pid for r in self.running.values()):
                    if _C.alive(pid, ("labmon-job:" + name,)):
                        t0 = j.get("t0") if isinstance(j.get("t0"), (int, float)) else _C.time.time()
                        self.adopt(q, (name, pid, t0, self.host), state_gone=not os.path.isdir(q["state"]))

    # ---- 单元申请 ----
    def slot_reqs(self):
        """容器本地 SLOTS 目录里的申请：已放行的接管（worker 重启后），申请方没了的清掉，其余是待放行的请求。"""
        out = []
        for f in sorted(glob.glob(os.path.join(_C.SLOTS, "*.req"))):
            rid = os.path.basename(f)[:-4]
            key, base = "slot:" + rid, f[:-4]
            if key in self.running:
                continue
            try:
                with open(f, encoding="utf-8") as fh:
                    r = json.load(fh)
            except (OSError, ValueError):
                continue
            pid = int(r.get("pid") or 0)
            req = _Q.new_req("slot", key, r.get("project") or "?", r.get("name") or rid, id=rid, pid=pid, ngpu=int(r.get("gpus", 1)),
                          vram=float(r.get("vram") or 0), ram=float(r.get("ram") or 0), tag=r.get("tag"), excl=r.get("excl"),
                          stop=r.get("stop") or "term", cmd=r.get("cmd", ""), log=r.get("log"), t=r.get("t") or _C.time.time(), est_min=r.get("est_min"),
                          cpus=r.get("cpus"), io=r.get("io"))
            if _C.cmdline(pid) is None:              # 申请方已经没了（含放行后跑完、崩溃）
                for ext in (".req", ".ok", ".why"):
                    if os.path.exists(base + ext):
                        os.remove(base + ext)
                continue
            ok = _C.read(base + ".ok")
            if ok:                                # 上一个 worker 放行过：接着盯
                old = self.prev.get((None, None, req["name"], pid), {})
                try:
                    gpus = json.loads(ok).get("gpus", [])
                except ValueError:
                    gpus = []
                use = dict(old.get("use") or {})
                use.pop("sus_on", None)
                self.running[key] = dict(req, t0=os.path.getmtime(base + ".ok"), gpus=gpus, use=use,
                                         est=old.get("est") or _S.estimate(self.hist, req, resets=getattr(self, "hist_resets", None)), pstart=_C.pstart(pid), io_sus=old.get("io_sus"),
                                         cpu_fit=old.get("cpu_fit"))
                continue
            out.append(req)
        return out

    # ---- 用量 ----
    def sample(self, queues):
        """主机现状与各任务用量：内存（任务进程 PSS 之和）、核数、读写、显存（按卡），以及运行期间同卡、同机还有谁。
        步骤：读主机（host_info、压力 press）→ 认旧 gpu_queue.sh 的任务（ext_jobs）→ 各任务的进程（job_procs）→ GPU 进程归属（gpu_owners）
        → 各卡利用率窗口（util_window）→ 逐任务量用量（measure）→ labmon 之外的用量、作废、借来主机的几项判定 → 内存闸门事件（mem_events）。"""
        t = _C.time.time()
        self.gp_ok = False                        # 这一轮的 GPU 进程量全了没有（量完各任务才置）：显存让出只信量全了的轮（vram_release，#582）
        procs, gpus = _M.scan_procs(), _M.gpu_table(mps_vram_gb=self._mps_vram_gb)
        apps, apps_ok = _M.gpu_procs(with_ok=True)
        h = _M.host_info(gpus, _C.DATA_ROOT)
        h["press"] = self.press(t)
        self.slow = h["press"]["nfs"] if (h["press"]["nfs"] or {}).get("slow") else None
        if h["cpu_ns"] is not None:
            if self.cpu_prev and t > self.cpu_prev[0]:
                h["cpu_used"] = round(max(0.0, (h["cpu_ns"] - self.cpu_prev[1]) / 1e9 / (t - self.cpu_prev[0])), 2)
            self.cpu_prev = (t, h["cpu_ns"])
        else:
            ht = _M.host_cpu_ticks()
            hz = _OS.clk_tck()
            if ht is not None:
                # Linux 无 cgroup CPU 计数时优先走 /proc/stat 全机非空闲计数，避免 /proc/<pid>/stat 的 cutime/cstime 在子进程回收时重复累计
                if self._host_cpu_prev and t > self._host_cpu_prev[0] and ht >= self._host_cpu_prev[1]:
                    cu = (ht - self._host_cpu_prev[1]) / hz / (t - self._host_cpu_prev[0])
                    if h.get("nproc"):
                        cu = min(float(h["nproc"]), cu)
                    h["cpu_used"] = round(max(0.0, cu), 2)
                self._host_cpu_prev = (t, ht)
                self._proc_ticks_prev = None
            elif procs and (h.get("os") == "darwin" or all(p.get("sid") is None for p in procs.values())):
                # macOS `ps -o time=` 只含进程自身 CPU 时间（不含已回收子进程），可安全按存活 PID 交集求差
                cur_ticks = {pid: p["ticks"] for pid, p in procs.items() if p.get("ticks") is not None}
                if self._proc_ticks_prev and t > self._proc_ticks_prev[0]:
                    pt, pm = self._proc_ticks_prev
                    dt = t - pt
                    dticks = sum(max(0, tk - pm[pid]) for pid, tk in cur_ticks.items() if pid in pm)
                    cu = dticks / hz / dt
                    if h.get("nproc"):
                        cu = min(float(h["nproc"]), cu)
                    h["cpu_used"] = round(max(0.0, cu), 2)
                self._proc_ticks_prev = (t, cur_ticks)
            else:
                self._proc_ticks_prev = None
        self.ext = self.ext_jobs(queues)
        jobs = list(self.running.values()) + list(self.ext.values())
        extra_pids = {pid: wj.pids() for pid, wj in self._win_jobs.items() if wj is not None and wj.handle} if self._win_jobs else None
        mine = _M.job_procs(procs, jobs, extra_pids=extra_pids)
        gp = _K.gpu_owners(apps, procs, {pid: j for j in jobs for pid in mine[id(j)]}, self.ka_full if self.guest() else None, no_ka=self.no_ka)
        self.util_window(gpus, gp, t)
        util = {g["uuid"]: g.get("util") for g in gpus}
        ovram, ogid = {}, {}                      # labmon 之外的进程各卡占的显存（MB）、各卡上它们的宿主机 PID
        for g in gp:
            if g["owner"] == "other":
                ovram[g["uuid"]] = ovram.get(g["uuid"], 0.0) + g["mb"]
                ogid.setdefault(g["uuid"], set()).add(g["hpid"])
        prev_unacct = self.other.get("unacct") or {}
        prev_busy = {u for u, v in prev_unacct.items() if v.get("busy")}
        run_cards = {u for j in jobs for u in (j.get("gpus") or [])}
        if apps_ok:
            unacct = _M.unacct_vram(gpus, gp, running_cards=run_cards, prev_busy=prev_busy)
        else:
            # compute-apps 查询超时/失败：跳过本轮差额判定并保守沿用上一轮，不把我方在跑任务误判成外部占卡
            cur_u = {g["uuid"] for g in gpus}
            unacct = {u: dict(v) for u, v in prev_unacct.items() if u in cur_u}
        for g in gpus:
            u = unacct.get(g["uuid"])
            if not u:
                continue
            if u["deduct"] > 0:
                g["unacct_mb"] = u["deduct"]
                ovram[g["uuid"]] = ovram.get(g["uuid"], 0.0) + u["deduct"]
            if u["busy"]:
                g["unacct_busy"] = True
                g["unacct_why"] = u["why"]
        now_busy = {u for u, v in unacct.items() if v.get("busy")}
        if apps_ok and now_busy != prev_busy:
            idx = {g["uuid"]: g["i"] for g in gpus}
            for u in sorted(now_busy - prev_busy):
                self.wlog("卡 %s 检测到%s%s" % (idx.get(u, u), unacct[u]["why"],
                                               "（已开启共享放行，按剩余显存调度）" if self.allow_shared_gpu() else "，暂停放新任务"))
            for u in sorted(prev_busy - now_busy):
                self.wlog("卡 %s 外部占卡已释放，恢复正常放行" % idx.get(u, u))
        cards_on = {}                             # 各任务此刻所用的卡（独占任务据此看同卡、同机有没有别的，作废）
        mps_cards = {g["uuid"] for g in gpus if g.get("backend") == "mps"}
        for j in jobs:
            if mine[id(j)]:
                cards_on[id(j)] = self.measure(j, mine[id(j)], procs, gp, util, ovram, jobs, t, unacct=unacct if apps_ok else None, mps_cards=mps_cards, gp_ok=apps_ok)
        self.gp_ok = apps_ok
        self.info = h
        for d in h.get("disk") or []:
            if isinstance(d, dict):
                d["kind"] = "local" if self.local_home() else "shared"
        extra = self.other_cpu(jobs, h, t)
        # 保活整棵进程树（DataLoader 等子进程也持着内存、占着核，只算 GPU 进程本身会把它们算到对方头上，#29）：
        # 内存扣各进程 PSS 之和（组内探针 fleet.analyze 同一口径），CPU 扣这一段里的核数。根是这一轮认作保活的 GPU 进程：ka.sh 管的（owner keepalive），
        # 和借来的主机上对方另起、ka.sh 停不了的（ka 为真，#37：保活只占位、不算对方干活，算预留的探针也扣它）；
        # 加上上一轮认过、这一轮没出现在 nvidia-smi 里但还在（PID 与启动时刻都对得上）的：刚拉起还没建上下文、nvidia-smi 超时都会漏认一轮，
        # 是不是停不了的沿用上一轮。这一轮 nvidia-smi 里有的按这一轮的归属，不沿用（漏读一轮 guest 指令时停不了的被认作 ka.sh 管的，读到后归回停不了的）
        seen = {g["pid"] for g in gp if g["pid"]}
        roots = {g["pid"]: g["ka"] for g in gp if (g["owner"] == "keepalive" or g["ka"]) and g["pid"]}
        roots.update({p: v[1] for p, v in self.ka_roots.items() if p not in seen and p in procs and v[0] is not None and _C.pstart(p) == v[0]})
        self.ka_roots = {p: (_C.pstart(p), x) for p, x in roots.items() if p in procs}
        ka_pids = _M.proc_tree(procs, roots)
        ka_ram = sum(_M.mem_of(p, procs) for p in ka_pids) / _C.GIB
        ka_cpu = self.ka_cores(procs, ka_pids, t, "all")
        # 停不了的那几棵另算核数（cpu_room 另扣）：各棵保活树（按根的 PID 与启动时刻）分开记累计，归类只决定加进哪一份。
        # 改类那一轮照常按这一段求差（合成一份记时，刚归进来的树会把启动以来的 CPU 一起算进来）；一棵退出不丢别的几棵这一段的核数；
        # 只看 /proc 的累计，不掺 labmon 之外的总量（那是容器用量减任务，有测量误差、会为负），各棵都不小于 0。新冒出来的树第一轮为 0（ka_cores）
        # 按启动时刻遍历（祖先一定在子孙前面）：嵌套的保活根（父、子都有 GPU 上下文）里父进程漏认一轮、补回来排在后面时，子树也不挪到子的键上
        own, ka_x = set(), 0.0
        for p, x in sorted(roots.items(), key=lambda r: ((self.ka_roots.get(r[0]) or (0,))[0] or 0, r[0])):
            tree = [q for q in _M.proc_tree(procs, [p]) if q not in own]
            own.update(tree)
            c = self.ka_cores(procs, tree, t, (p, self.ka_roots[p][0])) if p in self.ka_roots else 0.0
            ka_x += c if x else 0.0
        live = {(p, v[0]) for p, v in self.ka_roots.items()}
        self.ka_ticks = {k: v for k, v in self.ka_ticks.items() if k == "all" or k in live}
        self.cpu_n = self.cpu_n + 1 if extra is not None and extra - ka_cpu > _C.VOID_CPU else 0   # 保活不算 labmon 之外的零碎占用
        m = h.get("mem") or {}
        ka_ext = {}
        for g in gp:
            if g["ka"]:
                ka_ext.setdefault(g["uuid"], []).append(g["hpid"])
        self.other = {"vram": ovram, "cpu": None if extra is None else max(0.0, extra - ka_cpu), "ka": ka_ext, "gid": ogid, "ka_cpu": ka_x,
                      "unacct": unacct,
                      "ram": max(0.0, m["anon"] - sum((j.get("use") or {}).get("ram") or 0.0 for j in jobs) - ka_ram) if m else None}
        self.void_check(jobs, cards_on, gp, extra, unacct=unacct if apps_ok else None)
        self.guest_scan(t)
        self.oom_check(t)
        self.guest_tight(t)
        self.gp, self.procs, self.mine = gp, procs, {pid for v in mine.values() for pid in v}
        # 保活另记启动时刻（epoch 秒，状态的 gpu_procs[].t0：worker status 写“几点起”，#61）
        self.gprocs = [dict({k: v for k, v in g.items() if k != "_j"}, **({"t0": round(_C.started_at(g["pid"]) or 0) or None}
                                                                         if g["pid"] and (g["owner"] == "keepalive" or g["ka"]) else {})) for g in gp]
        self.mem_events(m, t)

    def void_check(self, jobs, cards_on, gp, extra, unacct=None):
        """独占任务运行中被打扰（intruders：同卡、整机独占时同机有别的，未归因外部活跃占卡，或 labmon 之外占了 VOID_CPU 核以上）连着两轮就作废。
        cards_on：各任务所用的卡；extra：other_cpu。借来的主机上正推迟暂停看门狗（ka_wait，还没满 LOCK_WAIT_S，#38）时 GPU 保活不算：
        推迟一般只多一两轮，sample 里先于 keepalive 跑，第一轮只计 1 次、第二轮起豁免；满 LOCK_WAIT_S 还停不下来的照旧算。"""
        if self.ka_wait and _C.time.time() - self.ka_wait["t0"] < _K.LOCK_WAIT_S:
            gp = [g for g in gp if g["owner"] != "keepalive"]
        for j in list(self.running.values()):
            if not j.get("excl") or j.get("stopping") or _C.is_hold(j["name"]) or id(j) not in cards_on:
                continue
            hit = sum(_C.intruders(j["excl"], cards_on[id(j)], jobs, gp, extra, j, unacct=unacct), [])
            j["void_n"] = j.get("void_n", 0) + 1 if hit else 0
            if j["void_n"] >= 2:
                self.void_job(j, "独占%s期间有 %s" % ({"gpu": "卡", "host": "整机"}[j["excl"]], "、".join(hit[:3])))

    # ---- 主循环 ----
    def registry(self):
        """这一轮交给 tick 的登记队列。坏了的登记文件（不是 JSON、缺 root / jobs）跳过并记一次事件，不让一个坏文件拖垮整个 worker。
        同一条清单只归一台（#95）：别的在用主机（peers 的 peer_st：worker 在、没 stop 过）也登记着它、登记文件比本机的新（共享盘上的修改时间，
        各台同一个时钟；一样新按主机 id 大的），这台不碰它（不接管、不放行，状态里不列，看板的车道与管理抽屉随之只在那台），变了才记一次事件。
        worker add 会把别处的登记搬走，两台都登记着的只有旧版留下的或两处同时登记的；那台不在了（归还、worker stop、状态过期）这台照常跑。
        这台手上已在跑的照样盯到跑完（running 不靠登记）。第一轮也先读一次别的主机（peers）再定。
        跑空满 IDLE_REG_S（2 天，#164）转休眠的登记：每轮只对清单文件做一次 file_sig（复用登记文件的 stat 判重登记），
        不读 .env、状态目录与标记；清单文件或登记文件一变立即醒来照常排。"""
        out, bad = [], []
        allowed = self.allowed_projects()
        seen_foreign = set()
        prev_q = {(os.path.normpath(j.get("root") or ""), j.get("queue")) for j in getattr(self, "prev", {}).values() if j.get("kind") == "queue"}
        for f, reg, rsig, mtime, changed in _Q.regs(self.p.queues, cache=self.reg_cache, with_meta=True):
            if isinstance(reg, Exception):
                bad.append((f, reg))
                continue
            try:
                key, root, jobs = reg["_slug"], reg["root"], reg["jobs"]
                proj = reg["project"]
            except (KeyError, TypeError, AttributeError) as e:
                bad.append((f, e))
                continue
            if allowed is not None and proj not in allowed:
                seen_foreign.add(f)
                if f not in self.foreign_reg:
                    self.foreign_reg.add(f)
                    self.event("worker", "跳过不属于当前持有人允许范围的登记队列：%s/%s（项目 %s）" % (root, jobs, proj),
                               project=proj, root=root, queue=jobs)
                continue
            idle = self.reg_idle.get(key)
            if changed or (idle and idle.get("rsig") and idle["rsig"] != rsig):   # 重新 worker add：立即唤醒
                self.reg_idle.pop(key, None)
                self.sleep_marks.pop(key, None)
                idle = None
            try:
                if idle and idle.get("sleep") and not self.lane(key) and (os.path.normpath(root), jobs) not in prev_q:
                    jsig = _P.file_sig(os.path.join(root, jobs))
                    if jsig == idle.get("sig"):
                        q = dict(_Q.load_queue(reg, read_env=False), file=f, _mtime=mtime, _rsig=rsig, _reg=reg,
                                 empty=True, sleeping=True, empty_since=round(idle["since"]), par=1)
                    else:
                        self.reg_idle.pop(key, None)
                        self.sleep_marks.pop(key, None)
                        self.wlog("清单 %s/%s 文件有变动，从休眠唤醒" % (root, jobs))
                        q = dict(_Q.load_queue(reg), file=f, _mtime=mtime, _rsig=rsig, _reg=reg)
                else:
                    q = dict(_Q.load_queue(reg), file=f, _mtime=mtime, _rsig=rsig, _reg=reg)
            except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
                bad.append((f, e))
                continue
            out.append(q)
        for f, e in bad:
            if f not in self.bad_reg:
                self.bad_reg.add(f)
                self.event("worker", "登记文件坏了，跳过这条队列：%s（%r）" % (f, e))
        self.foreign_reg &= seen_foreign
        self.peers(_C.time.time())
        keep, yielded = [], {}
        for q in out:
            mine = (q["_mtime"], self.host)
            win = max(self.peer_regs.get((os.path.normpath(q["root"]), q["jobs"]), []) + [mine])
            if win == mine:
                keep.append(q)
                continue
            yielded[q["key"]] = win[1]
            if self.yielded.get(q["key"]) != win[1]:
                self.event("worker", "清单 %s/%s 也登记在主机 %s、那边登记得更晚：这台不跑它（要在这台跑就再 labmon worker add 一次）"
                           % (q["root"], q["jobs"], win[1]), project=q["project"], root=q["root"], queue=q["jobs"])
        for k in set(self.yielded) - set(yielded):
            q = next((q for q in keep if q["key"] == k), None)
            if q:
                self.event("worker", "清单 %s/%s 不再被主机 %s 的登记挡着，这台接着跑" % (q["root"], q["jobs"], self.yielded[k]),
                           project=q["project"], root=q["root"], queue=q["jobs"])
        self.yielded = yielded
        keep += self.shared_regs(allowed, {q["key"] for q in keep})
        live = {q["key"] for q in keep}
        self.reg_idle = {k: v for k, v in self.reg_idle.items() if k in live}
        self.sleep_marks = {k: v for k, v in self.sleep_marks.items() if k in live}
        return keep

    def shared_sources(self, pol=None):
        """这台从哪几处共享清单逐行认领（#581、#671）：[(来源 id：池 id 或域 DOMAIN, 只领这些项目的行或 None 不限)]。看板按 pool.claim_sources 写进 sched.json 的 claim：
        池内成员领自己池的；同一共享盘上借来的主机领出借时说好的项目（borrow.for 与项目可用算力范围的交集）在各池里的共享清单，归还阶段起看板把它去掉；
        域（#671 B4）按项目列：这台在哪些项目的可用算力里（自用主机，或借给这个项目的），就领这些项目在域里的共享清单。
        独立主机不领；借来的主机与域只认带项目名单的来源（不放行名单之外的项目）。pol 是这一轮已读好的调度设置（write_status 传入；policy() 会重读 sched.json 并重设配额）。"""
        pol = self.policy() if pol is None else pol
        if self.local_home():
            return []
        if "claim" not in pol:                    # 兼容：2026-12-04 以前的看板只写 pool（池内成员领自己池的）；看板按新代码写过一轮就不再产生，2026-12-18 可删
            pid = pol.get("pool")
            return [(pid, None)] if pid and not self.guest() and _P.POOL_ID_RE.fullmatch(pid) else []
        out = []
        for c in pol.get("claim") or []:
            pid, ps = (c or {}).get("pool"), (c or {}).get("projects")
            if not _P.is_source(pid):
                continue
            if (ps is not None and not isinstance(ps, list)) or (ps is None and (self.guest() or pid == _P.DOMAIN)):
                continue
            out.append((pid, None if ps is None else {str(p) for p in ps}))
        return out

    def shared_scope(self, pol=None):
        """状态 shared_scope：{来源 id: 这台会读哪些项目在这个池（或域）里的共享登记（排好序）或 None 不限}，shared_sources 与 allowed_projects 的交集，
        与 shared_regs 读登记的口径一致；pure.consumes(st, 池, 项目) 按它认（add 到共享清单入口核对、看板共享车道、孤儿认领代收）。来源已撤、只在收尾的池不列。"""
        pol = self.policy() if pol is None else pol
        allowed = self.allowed_projects(pol)
        out = {}
        for pid, ps in self.shared_sources(pol):
            ps = ps if allowed is None else (set(allowed) if ps is None else ps & allowed)
            if pid in out and (out[pid] is None or ps is None):
                out[pid] = None
            else:
                out[pid] = None if ps is None else (out.get(pid) or set()) | ps
        return {pid: None if ps is None else sorted(ps) for pid, ps in sorted(out.items())}

    def shared_pools(self, pol=None):
        """状态 shared_pools：这台此刻按共享规矩领、收尾哪几处的清单（认领来源：池 id 或域 DOMAIN，加上来源已撤、手上还有认领行在跑的），排好序。
        别的成员（积压推演机候选、pure.consumes）与看板按它认这台是不是在领这个池。"""
        return sorted({pid for pid, _ in self.shared_sources(pol)}
                      | {j["q"]["shared"] for j in self.running.values() if (j.get("q") or {}).get("shared")})

    def shared_regs(self, allowed, taken):
        """各认领来源（shared_sources）的共享登记目录（hosts/<池伪主机 id 或 domain>/shared，#581、#671 B4）里的清单：每条带 shared 与 pool（来源 id），几台逐行认领，
        不参与“同一条清单只归一台”的比较（peer_regs），也不转休眠（几台各认各的行，空着的每轮只读标记）。taken 是本机登记已用的 key。
        来源撤了（借用进入归还阶段、改了给哪些项目用，#671）而本机手上还有这条清单的认领行在跑的，照旧带上、标 drain：
        在跑的照常核对身份、收尾，不再认领新行（shared_round），也不当积压推演机（forecast）。重启后还没接管时按上一份状态（running[].shared）
        认这样的行（进程还在的），adopt_left 才能按共享身份与 attempt 接管、被收回的按隔离停下，不当成普通清单记 .failed。"""
        out = []
        for pid, ps in self.shared_sources():
            out += self.shared_dir(pid, lambda reg, ps=ps: (allowed is None or reg["project"] in allowed) and (ps is None or reg["project"] in ps)
                                   and reg.get("_slug") not in taken)
        have = {q["key"] for q in out}
        for j in self.running.values():
            q = j.get("q") or {}
            if q.get("shared") and q["key"] not in have and q["key"] not in taken:
                have.add(q["key"])
                out.append(dict(q, drain=True))
        # 重启时（还没接管）上一份状态里共享清单的认领行进程还在、来源已撤的：照样带成收尾车道，adopt_left 按共享身份接管、核对 current
        left = {}
        for j in (getattr(self, "prev", None) or {}).values():
            sh, root, jobs = j.get("shared"), j.get("root"), j.get("queue")
            if (_P.is_source(sh) and root and jobs and not any(_P.same_list(q, root, jobs) for q in out)
                    and not any(r.get("name") == j.get("name") and r.get("pid") == j.get("pid") for r in self.running.values())
                    and j.get("pid") and _C.alive(j["pid"], ("labmon-job:" + str(j.get("name")),))):
                left.setdefault(sh, []).append((root, jobs))
        for pid, ls in sorted(left.items()):
            for q in self.shared_dir(pid, lambda reg, ls=ls: reg.get("_slug") not in taken and any(_P.same_list(reg, r, jb) for r, jb in ls)):
                if q["key"] not in have:
                    have.add(q["key"])
                    out.append(dict(q, drain=True))
        return out

    def shared_dir(self, pid, keep):
        """来源 pid（池 id 或域 DOMAIN）的共享登记目录（hosts/<入口>/shared）里 keep(登记) 为真、读得出的清单，每条带 shared 与 pool（来源 id）。"""
        d = os.path.join(_C.HOME, "hosts", _P.source_host(pid), _P.SHARED_SUB)
        if not os.path.isdir(d):
            return []
        out = []
        for f, reg, rsig, mtime, _changed in _Q.regs(d, cache=self.shared_cache, with_meta=True):
            if isinstance(reg, Exception) or not isinstance(reg, dict) or not (reg.get("root") and reg.get("jobs") and reg.get("project")) or not keep(reg):
                continue
            try:
                out.append(dict(_Q.load_queue(reg), file=f, _mtime=mtime, _rsig=rsig, _reg=reg, shared=pid, pool=pid))
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
        return out

    def publish(self, j):
        """跑成功了：needs= 写了来源、共享盘上还没有主副本的本地文件，拷上去当主副本（以后续租、换主机就拷，不用重算）。不删主副本。"""
        if not j.get("needs"):
            return
        try:
            pub = [m for c in _Q.check_needs(j, self.qenv(j["q"])) for m in c["publish"]]
            if pub:
                n, b = _Q.stage([(f, m) for m, f in pub])
                self.event("publish", "%s：%d 个本地依赖写成共享盘主副本（%.0f MB）" % (j["name"], n, b / 1e6), name=j["name"], project=j.get("project"))
        except OSError as x:
            self.wlog("写共享盘主副本失败（%s）：%s" % (j["name"], x))

    def missing(self, r):
        """缺本地文件又补不了（needs= 声明的，没有来源、命令也不会自己重算）：返回原因；没有为 None。"""
        if r["kind"] == "queue" and r.get("needs"):
            miss = [c["pat"] for c in _Q.check_needs(r, self.qenv(r["q"])) if not c["files"] and not c["heal"]]
            if miss:
                return "缺本地文件：%s（续租、容器重启会清空本地盘；补好文件，或在命令里先 [ -f 文件 ] || 重新生成）" % "、".join(miss[:3])
        return None

    def stalled(self, r, S):
        """与此刻 GPU 占用无关、等也等不来的原因：缺本地文件又补不了、labmon 的任务全停也放不下（nofit）、tag 到上限（tag_full）；没有为 None。
        prep 算一遍记在 r["stall"]，tick 据此不为这类请求停保活（否则卡空着、保活也不开）；place 里按放行时的快照再算。"""
        x = self.as_job(r)
        return self.missing(r) or _S.nofit(x, S) or _S.tag_full(x, S)

    def prep(self, r, now, limits, snap=None):
        """把一个请求（new_req）按主机现状补全，admit、place 与推演才认：资源估计 est、挡住它的临时指令 held、没满足的依赖 dep、预计时长 dur（分钟）、
        等不来的原因 stall（按此刻的快照）、开始等的时刻 since 与放行时先记的卡·时 charge。返回 r。
        等了多久（屏障、launch 记的 wait）只算没被临时指令、依赖挡住的时间：挡住期间不算，解除后从那时重新起算
        （否则 pause 半小时一 resume，队首立刻满 wait_cap 成屏障，别的项目全让位）；单元从申请时刻起算。"""
        old = self.wsince.get(r["key"])
        r["est"] = _S.estimate(self.hist, r, live=self.live_cpu(), resets=getattr(self, "hist_resets", None))
        r["held"] = self.override_hit(r)
        # 依赖没满足（dep_block）、成组的还不能排队（gang_block）：同被临时指令挡住。被临时指令挡着的也看依赖：
        # 等不来的（DEAD_DEPS）不让截止、drain、pause 等单机暂缓遮住，按依赖报（进车道 bad，并行窗口停摆与任务 blocked 才判得准，#870）
        if r["held"]:
            r["dep"] = self.dep_block(r, now)
            if r["dep"] and r["dep"][0] in _P.DEAD_DEPS:
                r["held"] = None
            else:
                r["dep"] = None
        else:
            r["dep"] = self.dep_block(r, now) or self.gang_block(r, now)
        g = r.get("gang") and self.gsim.get((r["project"], r["gang"]))
        if g and r["dep"] and r["dep"][0] == "cycle":
            g["at"] = None                        # 成环：推演里同组的都不排（停在同伴上，同依赖；凑不齐、说不出何时的 gang_sync 已置空）
        elif g and not r["held"] and not r["dep"] and (r["key"], r["name"]) in g["local"]:
            g["local"][(r["key"], r["name"])] = now   # 这一轮在队首、能排队：组里别的成员留资源按它此刻就能算（gang_until）
        r["dur"], r["cut"] = self.req_dur(r), self.req_dur(r, cut=True)
        r["stall"] = False if (r["held"] or r["dep"]) else self.stalled(r, snap if snap is not None else self.snapshot(limits))
        fresh = not old or old[0] != r["name"] or old[2]            # 第一次见、换了任务，或上一轮被挡着
        prev = None if old or r["kind"] != "queue" else self.prev_since.pop((r["q"]["root"], r["q"]["jobs"], r["name"]), None)   # 重启接管：沿用上一个 worker 记的（#586）
        r["since"] = now if r["held"] or r["dep"] else (r["t"] if r["kind"] == "slot" and not old else min(prev, now) if prev else now) if fresh else old[1]
        r["charge"] = _S.charge_hours(self.cards(r["ngpu"], r["est"]["vram"], r["excl"]), r["dur"])
        return r

    def stage_bg(self, r, cp):
        """本地缺、共享盘有主副本的依赖在后台线程里拷（大文件要很久，不拖住这一轮 tick）：没在拷就起线程（共享盘慢时先推迟，io_yield）；
        拷完收结果（记事件，失败返回原因、下一轮重拷）。别的请求正在拷同一个目标文件时不另起（同写一个 .part），等它拷完下一轮再看。
        返回这一轮的等待原因，拷好了为 None。"""
        key, out = (r["key"], r["name"]), {}
        s = self.stagers.get(key)
        if s is None:
            dst = {b for _, b in cp}
            busy = sorted(b for k2, o in self.stagers.items() if k2 != key and o["th"].is_alive() for b in o.get("dst") or () if b in dst)
            if busy:                              # 别的任务（并行清单的另一行、别的清单）正在拷同一个文件：同写一个 .part，等它拷完（#147）
                return "另一个任务正在拷同一个本地依赖（%s），等它拷完" % "、".join(os.path.basename(b) for b in busy[:3])
            slow = self.io_yield(key, _C.time.time())
            if slow:
                return "%s，推迟拷 %d 个本地依赖（最多推迟 %d 分钟）" % (slow, len(cp), _C.IO_YIELD_MAX_S / 60)

            def run():
                try:
                    out["r"] = _Q.stage(cp)
                except OSError as x:
                    out["err"] = str(x)
            th = threading.Thread(target=run, daemon=True)
            s = self.stagers[key] = {"th": th, "t0": _C.time.time(), "n": len(cp), "out": out, "dst": dst}
            th.start()
        if s["th"].is_alive():
            return "正在从共享盘拷 %d 个本地依赖（已 %.0f 秒）" % (s["n"], _C.time.time() - s["t0"])
        self.stagers.pop(key)
        if "err" in s["out"]:
            return "从共享盘拷本地依赖失败：%s" % s["out"]["err"]
        n, b = s["out"]["r"]
        self.event("stage", "%s：从共享盘拷了 %d 个本地依赖（%.0f MB，%.0f 秒）" % (r["name"], n, b / 1e6, _C.time.time() - s["t0"]),
                   name=r["name"], project=r.get("project"))
        return None

    def place(self, r, S, launch=None):
        """真放行：按快照 S 调准入核心 place；能放就放（launch）并返回 None，否则返回 (等待原因, 是否卡在资源上)。
        核心之外只有真放行要做的：缺本地文件（miss）、在看资源前拷本地依赖与内存闸门（pre），以及并行清单加行的门槛（par_gate，#147：只缩小能用的卡、不加就写原因）。原因代码（快照的 code）记进 r["code"]，
        note_waits 据此算一直因 CPU 被挡了多久。"""
        x = dict(self.as_job(r), miss=self.missing(r),
                 **({"no_hold": r["no_hold"], "hold_eta": r.get("hold_eta") or ""} if r.get("no_hold") else {}))
        r["miss"] = x["miss"] is not None            # 缺本地文件又补不了：等待项带着它（状态里的 miss），看板按字段认，不按文字
        ok, gate = self.par_gate(r, _C.time.time())      # 并行清单加行（已有行在跑）：只放在没吃满的卡上，限流、刚加过时不加（#147）
        if ok is not None:
            x["allowed"] = [i for i in ok if x["allowed"] is None or i in x["allowed"]]

        def pre():
            if gate:
                return gate
            # 磁盘闸门必须在启动 needs 本地依赖拷贝之前拦截，避免空间不足时 stage_bg 继续拷贝写满磁盘
            if (self.disk_gate or {}).get("on"):
                return self.disk_gate.get("why") or "磁盘闸门：本地盘空间不足，暂停放新任务；请运行 labmon disk 查看并清理缓存或旧运行目录"
            if r["kind"] == "queue" and r.get("needs"):
                cp = [m for c in _Q.check_needs(r, self.qenv(r["q"])) for m in c["copy"]]
                why = (cp or (r["key"], r["name"]) in self.stagers) and self.stage_bg(r, cp)   # 拷完的那一轮 cp 已空，也要收结果
                if why:
                    return why
            if self.gate:
                m = self.info["mem"]
                return "内存闸门：收不回的内存 %.0f / %.0f GiB 超过 %d%%，暂停放行" % (m["anon"], m["limit"], _C.GATE * 100)
            return None
        cards, why, res = _S.place(x, S, _C.time.time(), pre)
        r["code"] = S["code"]
        r["flex"] = S.get("flex")
        if cards is None:
            return why, res
        return (launch or self.launch)(r, cards)

    def _gpu_probe_spec(self, r, S_probe, now):
        """只读探测待跑 GPU 请求此刻是否满足除 CPU 核外的前置条件（供 gpu_dyn_reserve 使用，无副作用）。"""
        if self.missing(r) is not None or (self.disk_gate or {}).get("on") or self.gate:
            return None
        k = r["q"]["key"] if r["kind"] == "queue" else None
        lane_n = sum(1 for y in S_probe["jobs"] if (y.get("lane") or y["key"]) == k) if k else 0
        ok, gate = self.par_gate(r, now, dry=True, running_n=lane_n)
        if gate:
            return None
        if r["kind"] == "queue" and r.get("needs"):
            if (r["key"], r["name"]) in self.stagers or any(c["copy"] for c in _Q.check_needs(r, self.qenv(r["q"]))):
                return None
        x = self.as_job(r)
        if k:
            x["lane"] = k
        if ok is not None:
            x["allowed"] = [i for i in ok if x["allowed"] is None or i in x["allowed"]]
        return x

    def assign_pool_holds(self, admit_reqs, limits, now, pol):
        """共有算力池/域多机单点预约排空（#798，参考 Slurm 单节点排空预约 + 回填）：
        对可能触发 excl_hold 或 barrier 的共享清单请求，基于本机实时在跑快照与全池健康 peer 的 shared_room
        做确定性选举（pure.pool_hold_pick + host_ready_wait）：仅全池预计最早能满足它的 1 台主机承接预约排空，
        其余 M-1 台标记 r["no_hold"] = holder（不留卡、不成屏障、不闪停保活，但若此刻直接放得下仍照常抢跑）。
        被选主机中途掉线、满盘（disk_gate）、开内存闸门、drain/pause 或遇外部进程时自动切到次快主机。"""
        cands_reqs = [r for r in admit_reqs
                      if r.get("kind") == "queue" and (r.get("q") or {}).get("shared") and not r.get("stall")
                      and (r.get("excl") in ("gpu", "host") or now - r["since"] >= pol["cap"] or r["key"] in self.excl_hold)]
        if not cands_reqs:
            return
        me_ok = not (self.disk_gate or {}).get("on") and not self.gate
        S_me = None
        if me_ok:
            base = self.snapshot(limits)
            S_me = _FC.sim_snapshot(base, self.cutoff())
            ka_stuck = bool(self.ka_stuck())
            S_me["ext"] = list(self.ext.values())
            S_me["gp"] = [g for g in self.gp if g.get("owner") == "other" or (ka_stuck and g.get("owner") == "keepalive")]
            S_me["cpu"] = self.other["cpu"] if self.cpu_n >= 2 else None
        peer_snaps = {}
        peer_holds_map = {}
        wait_cache = {}
        my_holds = {(x[0], x[1]) for x in (getattr(self, "pool_holds", None) or ()) if isinstance(x, (list, tuple)) and len(x) == 2}
        for r in cands_reqs:
            q = r["q"]
            pid, proj = q["shared"], q["project"]
            pk_pair = _P.pool_hold_key(q, r["name"])
            list_pk = pk_pair[0] if pk_pair else None
            peers_ok = [h for h, st in sorted((self.peer_st or {}).items()) if _FC.host_can_hold(st, pid, proj, list_pk, r["name"])]
            if not peers_ok:
                continue                          # 单机池或无其他健康候选：本机直接承接，零模拟开销
            x = self.as_job(r)
            sk = _FC.spec_key({k: v for k, v in x.items() if k not in ("key", "project", "allowed")})
            cands = {}
            if me_ok and S_me is not None:
                ck = (self.host, sk)
                if ck not in wait_cache:
                    wait_cache[ck] = _FC.host_ready_wait(S_me, x, now)
                w_me = wait_cache[ck]
                if w_me is not None:
                    cands[self.host] = w_me
            cur_holders = []
            if pk_pair and (pk_pair[0], pk_pair[1]) in my_holds:
                cur_holders.append(self.host)
            for h in peers_ok:
                st = self.peer_st[h]
                if h not in peer_snaps:
                    t_h = float(st.get("t") or now)
                    peer_snaps[h] = (t_h, _FC.room_run_snap(st, t_h))
                    peer_holds_map[h] = {(p[0], p[1]) for p in (st.get("pool_holds") or ()) if isinstance(p, (list, tuple)) and len(p) == 2}
                t_h, S_h = peer_snaps[h]
                ck = (h, sk)
                if ck not in wait_cache:
                    wait_cache[ck] = _FC.host_ready_wait(S_h, x, t_h)
                w_h = wait_cache[ck]
                if w_h is not None:
                    cands[h] = w_h
                if pk_pair and (pk_pair[0], pk_pair[1]) in peer_holds_map[h]:
                    cur_holders.append(h)
            holder = _P.pool_hold_pick(cands, cur_holders, _C.POOL_HOLD_HYST_S, _C.POOL_HOLD_BUCKET_S)
            if holder is not None and holder != self.host:
                r["no_hold"] = holder
                hk, hv = cands[holder]
                r["hold_eta"] = "（预计约 %d 分钟后腾空）" % max(1, round(hv / 60)) if hk == 0 and hv > 0 else ""

    def tick(self, queues, first):
        """一轮：收尾跑完的、读指令与设置 → 收集各队列队首与单元申请 → 采样、补全请求 → 保活与 GPU 现状 → 按 admit 放行 → 推演 → 记等待 → 扫本地与共享盘 → 写状态。"""
        lap = _C.Laps()                           # 各阶段耗时：整轮超过 TICK_SLOW_S 记一行（#599）
        limits, pol = self.settle(queues)
        lap("收尾")
        waiting, reqs = self.requests(queues, first, pol=pol)
        lap("读请求")
        try:
            self.sample(queues)                   # 先读主机现状：准入要用当前的内存与各任务实测
            self.apply_cpu_quota(self.info, pol)  # 将外部主机配置的 cpu_quota 接入准入、推演与 fit 容量
            self.disk_events(self.info, pol)      # 独立主机低水位/软配额磁盘闸门（不杀在跑任务，仅 pre() 拦截新任务）
            self.watch(_C.time.time())               # 借来的主机：找看门狗（在停保活之前，看得到是谁拉起的）
        except Exception as e:  # noqa: BLE001 — 统计出错不能拖垮调度
            if self.noted.get("_sample") != str(e):
                self.wlog("用量统计出错：%r" % e)
                self.noted["_sample"] = str(e)
        lap("采样")
        self.queue_durs(queues)                   # 截止前的准入（req_dur）也要用各清单的估时
        now = _C.time.time()
        self.vram_release(now)                    # 用卡的进程已退出、同类不回卡的在跑任务让出显存（#582）：这一轮的快照、推演与状态都按它
        prev_dead = set(getattr(self, "dead_deps", None) or ())
        self.dep_state(queues, now, reqs)         # 本机各清单的状态（写进状态的 todo）与依赖等的任务各自的状态（prep 的 dep_block 与推演用）
        cur_dead = set(getattr(self, "dead_deps", None) or ())
        if cur_dead != prev_dead and getattr(self, "_par_ctx", None):
            reqs = self._refresh_par_reqs(reqs, cur_dead)
        self.gang_sync(now)                       # 成组：认组、读同伴的 gang.json，在跑的成员该停的跟着停（gang_watch）
        reqs = self.gang_doomed(reqs, now)        # 同一次开跑的同伴在这边跟上之前就失败了：没开跑的也记失败
        prep_snap = self.snapshot(limits) if reqs else None
        for r in reqs:
            self.prep(r, now, limits, snap=prep_snap)
        lap("依赖与预处理")
        admit_reqs = [r for r in reqs if not r["held"] and not r["dep"]]
        self.assign_pool_holds(admit_reqs, limits, now, pol)
        contended = self.is_contended(now, pol, admit_reqs)
        self._contended = contended
        self.update_cspans(now, contended)        # 按本轮全池竞争态推进在跑 GPU 任务的动态切片 c_spans（#797）
        gpus, apps = self.gpu_state(reqs, now)
        focus = {o.get("target") for o in self.ovr if o["kind"] == "focus"}
        use, cuse = self.share_pair(now, pol, contended=contended)
        self.io_suspect(now)                      # 只记录：已跑过同类历史 1.5 倍、共享盘又慢的任务记一条事件（用 share 里 peers 读的同机任务）
        waiting += [dict(r, why=(r["held"] or r["dep"])[1]) for r in reqs if r["held"] or r["dep"]]     # 被临时指令、依赖挡住的不参与排队（没有排位）
        rest_box = [()]

        def place_tick(r):
            S = self.snapshot(limits, gpus, apps)
            if _S.job_ngpu(r) == 0:
                S["gpu_cpu_dyn"] = _S.gpu_dyn_reserve(S, rest_box[0], now, lambda q, sp: self._gpu_probe_spec(q, sp, now))
            return self.place(r, S)

        admit_out = _S.admit(admit_reqs, focus, pol, use, now,
                             place_tick, lambda r: self.shadow(r, now, pol, focus, limits),
                             before=lambda r, rest: rest_box.__setitem__(0, rest),
                             cuse=cuse, contended=contended)
        pool_holds = []
        seen_ph = set()
        for r, why, pos in admit_out:
            waiting.append(dict(r, why=why, pos=pos))
            if pos.get("barrier") and "until" not in pos:     # 后面没有要它推的：照样推一次写进状态，fit 判新来的（算力池搬来的）能不能回填照它（#592）
                u = self.shadow(r, now, pol, focus, limits)
                pos["until"] = u and round(u)
            if r.get("kind") == "queue" and (r.get("q") or {}).get("shared") and (r["key"] in self.excl_hold or pos.get("barrier")):
                pk_pair = _P.pool_hold_key(r["q"], r["name"])
                if pk_pair and (pk_pair[0], pk_pair[1]) not in seen_ph:
                    seen_ph.add((pk_pair[0], pk_pair[1]))
                    pool_holds.append(pk_pair)
        self.pool_holds = sorted(pool_holds)
        self.gang_recheck(limits, gpus, apps, now)   # 成组：放掉这一轮没重新留的；这一轮回填的可能用了留着的资源，留着的成员按放行后的快照再看一遍
        self.gang_commit(reqs, waiting, now)      # 成组：本机成员都留好、别的主机的都此刻就能，一起放行
        lap("准入")
        self.forecast(queues, reqs, limits, now, pol)
        lap("推演")
        for w in waiting:                         # 同轮推演更新了 self.ends：用同一份最新口径刷新依赖等待原因，保证 why 与 start 一致（#166）
            if w.get("dep") and w["dep"][0] == "wait":
                d = self.dep_block(w, now)
                if d:
                    w["dep"], w["why"] = d, d[1]
        self.gang_publish(waiting, now)           # 推演之后：本机成员此刻怎样（eta 取这一轮推演的）写进 gang.json
        self.note_waits(waiting, reqs, now)
        lap("记等待")
        self.scan_local(queues, now)
        lap("扫本地盘")
        self.write_status(queues, waiting, limits, pol, use, now, cuse=cuse, contended=contended)
        lap("写状态")
        if lap.total() >= _C.TICK_SLOW_S:         # 看板那边会显示「worker 慢」：这里记下慢在哪一段
            self.wlog("这一轮用了 %.0f 秒（超过 %d 秒）：%s" % (lap.total(), _C.TICK_SLOW_S, lap.text()))

    def settle(self, queues):
        """一轮开头：原地转成共享的清单上在跑的行先换成共享的这份（shared_bind）、记下并行清单此刻跑着几行（par_note，收尾之前）、推进进行中的人工终止宽限、
        收尾不在了的任务（finish）、重读用量记录、停法以现在的登记为准、读临时指令与受控终止请求，返回 (limits, 调度设置)。"""
        now = _C.time.time()
        self.shared_bind(queues)
        for k in {_C.lane_key(j) for j in self.running.values() if j.get("kind") == "queue"}:
            self.par_note(k, now)
        self.poll_kills(now)
        for k, j in list(self.running.items()):
            if not self.alive_job(j) and not (j.get("killing") and self._pgrp_alive(j)):
                if self.vram_defer(j):            # 同卡让出显存的任务可能刚回卡把它挤掉：晚一轮收尾，等 vram_release 认出来（#582）
                    continue
                self.finish(k)
        self.drain_unsettled()                    # 共享清单收尾时锁不上的结果：每轮重试提交，不靠 current 里那一行还在（#581）
        self.reload_hist()                        # 本机刚跑完的与别的主机新记的
        stops = {q["key"]: q["stop"] for q in queues}
        for j in self.running.values():          # 停法以现在的登记为准：重新登记 --stop 对正在跑的也生效（以前沿用放行时的，pause --now 停不下）
            j["stop"] = stops.get(_C.lane_key(j), j.get("stop"))
        self.ovr = self.load_overrides()
        self.load_kills(now)
        try:
            limits = json.loads(_C.read(self.p.limits, "{}") or "{}")
        except ValueError:
            limits = {}
        return limits, self.policy()

    def shared_bind(self, queues):
        """在跑的清单任务所在清单这一轮已是共享清单（worker add 到共享清单入口原地转来的，#581、#671）：收尾前就换成共享的这份，
        finish 按共享的规矩在清单锁内核对行身份再写标记、删行，不再用整条清单不加锁的 drop_current 改 current（池内别的主机正在同一把锁里认领）。
        按状态目录认（同 rekey）；只往共享换。也管 worker add 把在跑的整条清单登记到池（池内成员原地接着跑）。"""
        sq = {os.path.normpath(q["state"]): q for q in queues if q.get("shared")}
        if not sq:
            return
        for j in self.running.values():
            q = j.get("q")
            if j.get("kind") == "queue" and q and not q.get("shared"):
                j["q"] = sq.get(os.path.normpath(q["state"]), q)

    def _idle_start(self, q, now, was_active=False):
        """首次见到空队列时推算空置起点（#164）：本轮刚跑完的从现在起算；重启或升级后首次见到的取登记时刻（added_t）与用量历史最晚结束（t1）
        的较晚者（均用容器时钟，不拿文件 mtime 比），都没有则从现在起算。"""
        if was_active:
            return now
        t_add = q.get("added_t") or 0
        rn = os.path.normpath(q["root"])
        t_hist = max((h.get("t1") or 0 for h in self.hist if not h.get("shared_hist") and h.get("queue") == q["jobs"] and os.path.normpath(h.get("root") or "") == rn), default=0)
        since = max(t_add, t_hist)
        return min(now, since) if since else now

    @staticmethod
    def _mark_snapshot(state, rows):
        """把状态目录里这条清单的 .done/.failed 标记拍成快照（转休眠时记一份，之后不读状态目录）。
        目录不存在返回 {}；遇到其他临时 I/O 异常返回 None，避免把空快照永久缓存进 sleep_marks（#164）。"""
        try:
            ms = set(os.listdir(state))
        except FileNotFoundError:
            return {}
        except OSError:
            return None
        m_done, m_failed, _ = _P.list_dep_marks(
            [n for n, _ in rows],
            {f[:-5] for f in ms if f.endswith(".done")},
            {f[:-7] for f in ms if f.endswith(".failed")},
        )
        out = {n: "done" for n in m_done}
        out.update({n: "failed" for n in m_failed})
        return out

    def requests(self, queues, first, pol=None):
        """各队列这一轮的请求：休眠中的跳过；目录不在、旧 gpu_queue.sh 还在跑、已暂停的直接进等待表；清单跑空的标 empty（项目暂时没实验）、收掉 lock，
        空满 IDLE_REG_S（2 天，#164）转休眠；其余取队首拼请求（new_req），加上单元申请（slot_reqs）。状态目录里有不是本机在盯的 current 时：
        别的主机放行的（run_elsewhere）不动、进等待表，其余接管（adopt：第一轮是上一个 worker 留下的；之后是那台被看板标成已归还以后留下的）。返回 (等待表, 请求)。"""
        waiting, reqs = [], []
        self._par_ctx = {}
        now = _C.time.time()
        self.peers(now, every=self.peer_every(pol))  # 第一轮也要知道看板说哪些主机已归还（gone）；池内按 15s 刷新
        elsewhere = {}
        if first:
            self.adopt_left(queues)
        for q in queues:
            if q.get("sleeping"):                    # 已休眠：每轮只由 registry 用 file_sig 查清单文件，不再读状态目录与标记
                continue
            if not os.path.isdir(q["root"]):
                self.reg_idle.pop(q["key"], None)
                self.sleep_marks.pop(q["key"], None)
                waiting.append({"key": q["key"], "q": q, "name": None, "why": "目录不存在：" + q["root"]})
                continue
            os.makedirs(q["state"], exist_ok=True)
            os.makedirs(q["logs"], exist_ok=True)
            jsig0 = _P.file_sig(q["jobs_path"])      # 读清单前的签名：进休眠前复核一致，避免读后追加的新行被旧判定吞掉（#164）
            rows = _Q.list_jobs(q)                   # 清单（每轮重读）与并行数 q["par"]：换名、接管来的任务 key 照它定（run_key）
            self.rekey(q)
            if q.get("shared"):                      # 算力池共享清单：逐行认领，不按整条归属等（#581）
                w, rq = self.shared_round(q, rows)
                waiting += [w] if w else []
                reqs += rq
                continue
            mine = {(j["name"], j.get("pid")) for j in self.lane(q["key"])}
            curs = [c for c in _Q.read_current(q["state"]) if c[:2] not in mine]   # 不是本机在盯的行
            cur, other = next(((c, h) for c in curs for h in [_Q.run_elsewhere(self.host, q, c, self.gone)] if h), (None, None))
            if other:
                self.reg_idle.pop(q["key"], None)
                self.sleep_marks.pop(q["key"], None)
                elsewhere[q["key"]] = (other, cur[0])
                if self.elsewhere.get(q["key"]) != (other, cur[0]):
                    self.event("worker", "清单 %s/%s 的 %s 是主机 %s 放行的，这台不接管、不重跑，等那台收尾" % (q["root"], q["jobs"], cur[0], other),
                               project=q["project"], root=q["root"], queue=q["jobs"], name=cur[0])
                waiting.append({"key": q["key"], "q": q, "name": None, "elsewhere": [other, cur[0]],
                                "why": "主机 %s 放行的 %s 还没收尾（这条清单也登记在那台），等那台跑完；那台已不在、任务确定没了，删掉状态目录里的 current 这台就接着跑" % (other, cur[0])})
                continue
            if curs:
                for c in curs:
                    self.adopt(q, c)
            run = self.lane(q["key"])
            if not run:
                lock = _C.read_pid(os.path.join(q["state"], "lock"))
                if _C.alive(lock, ("gpu_queue",)):
                    self.reg_idle.pop(q["key"], None)
                    self.sleep_marks.pop(q["key"], None)
                    waiting.append({"key": q["key"], "q": q, "name": None, "why": "旧 gpu_queue.sh（PID %d）还在跑这条队列" % lock})
                    continue
            if os.path.exists(os.path.join(q["state"], "paused")):
                self.reg_idle.pop(q["key"], None)
                self.sleep_marks.pop(q["key"], None)
                if not run:
                    waiting.append({"key": q["key"], "q": q, "name": None, "why": "已暂停（状态目录有 paused）"})
                continue
            busy_names = {j["name"] for j in run}
            dd = getattr(self, "dead_deps", None) or None
            jobs, dead_jobs = _Q.next_jobs(q, busy_names, rows, skip_dead=dd, return_dead=True)   # 窗口：串行清单在跑时为空，并行清单跳过固有死依赖不占格（#870）
            all_jobs = dead_jobs + jobs
            if (q.get("par") or 1) > 1 and (all_jobs or run):
                self._par_ctx[q["key"]] = (q, rows, busy_names)
            if run:
                self.reg_idle.pop(q["key"], None)
                self.sleep_marks.pop(q["key"], None)
                reqs += [_Q.queue_req(q, job) for job in all_jobs]
                continue
            if not all_jobs:
                if not q.get("_jobs_ok"):         # 清单正文临时读取失败：不能当成跑空，更不能把当前文件签名缓存进休眠（#164）
                    continue
                q["empty"] = True                 # 空着：清单里没有待办（项目暂时没实验），状态里标出来，别的项目不当它在抢卡
                was_active = q["key"] in self.active
                if was_active:
                    self.qlog(q, "队列结束（清单中已无待办任务）")
                    self.event("qend", "队列结束：%s 清单中已无待办任务" % q["jobs"], project=q["project"], root=q["root"], queue=q["jobs"])
                    self.active.discard(q["key"])
                    if _C.read(os.path.join(q["state"], "lock")) == str(os.getpid()):
                        os.remove(os.path.join(q["state"], "lock"))
                ent = self.reg_idle.get(q["key"])
                if ent is None:
                    ent = self.reg_idle[q["key"]] = {"since": self._idle_start(q, now, was_active), "sig": None, "rsig": q.get("_rsig"), "sleep": False}
                else:
                    ent["rsig"] = q.get("_rsig")
                q["empty_since"] = round(ent["since"])
                if now - ent["since"] >= _P.IDLE_REG_S and q.get("_env_ok", True) and jsig0 is not None and _P.file_sig(q["jobs_path"]) == jsig0:
                    sm = self._mark_snapshot(q["state"], rows)
                    if sm is not None:
                        ent["sig"] = jsig0
                        ent["sleep"] = True
                        q["sleeping"] = True
                        self.sleep_marks[q["key"]] = sm
                        self.wlog("清单 %s/%s 空满 %d 天，转为休眠（仅监听清单文件变动）" % (q["root"], q["jobs"], _P.IDLE_REG_S // 86400))
                continue
            self.reg_idle.pop(q["key"], None)
            self.sleep_marks.pop(q["key"], None)
            reqs += [_Q.queue_req(q, job) for job in all_jobs]
        self.elsewhere = elsewhere
        return waiting, reqs + self.slot_reqs()

    def _refresh_par_reqs(self, reqs, dead_set):
        """dep_state 算出本轮最新 dead_deps 后，当轮同步刷新活跃并行清单的窗口请求（消除 1-tick 滞后，#870）。"""
        par_ctx = getattr(self, "_par_ctx", None) or {}
        if not par_ctx:
            return reqs
        rebuilt = {}
        for k, (q, rows, busy_names) in par_ctx.items():
            jobs, dead_jobs = _Q.next_jobs(q, busy_names, rows, skip_dead=dead_set or None, return_dead=True)
            rebuilt[k] = [_Q.queue_req(q, job) for job in (dead_jobs + jobs)]
        out, placed = [], set()
        for r in reqs:
            lk = _C.lane_key(r) if r.get("kind") == "queue" else None
            if lk in rebuilt:
                if lk not in placed:
                    placed.add(lk)
                    out.extend(rebuilt[lk])
            else:
                out.append(r)
        for k, items in rebuilt.items():
            if k not in placed:
                out.extend(items)
        return out

    def shared_round(self, q, rows):
        """共享清单这一轮（requests 调，#581）：current 逐行看，本机留下的接管（adopt：worker 重启、启动握手没做完的），
        放它的主机看板已标归还（gone）的由这台在清单锁内代为收尾（settle_gone），别的主机正认领着的只排出窗口、不挡整条清单。
        窗口是前 par − 全池已认领行数 行没认领、没标完、没待核验的（next_jobs 的 busy 给全池在跑的行名）。返回 (等待项或 None, 请求)。
        别的成员认领着行在跑、本机领不到（剩下的行都已被认领，或全池已跑满 par）是这条清单在正常跑，同整条清单跑满窗口一样不报等待（#635）；
        只有暂停这种整条清单真被挡住的才回等待项。"""
        cur = _Q.read_current(q["state"])
        lane = self.lane(q["key"])
        for j in lane:                            # 车道里的清单换成这一轮的共享这份（原地转来的行 settle 开头的 shared_bind 已换过）
            j["q"] = q
            if not _Q.holds(q, j["name"], j["pid"], self.host, j.get("attempt")):
                self.fence_stop(j)
            elif any(c[1] == 0 and _Q.is_claim(c, j["name"], j["pid"], self.host, j.get("attempt")) for c in cur):
                try:                              # 启动握手上一轮锁不上：补做
                    _Q.confirm_claim(q, j["name"], self.host, j["attempt"], j["pid"])
                except OSError:
                    pass
        others = []
        for c in cur:
            if any(_Q.is_claim(c, j["name"], j["pid"], self.host, j.get("attempt")) for j in lane):
                continue
            if c[3] and c[3] != self.host and c[3] in self.gone:
                self.settle_gone(q, c)
            elif self.orphan_claim(q, c):
                self.settle_gone(q, c, "认领它的主机 %s 已不再领这条共享清单" % c[3])
            elif _Q.run_elsewhere(self.host, q, c, self.gone):
                others.append(c)
            else:
                self.adopt(q, c)
        run = self.lane(q["key"])
        if q.get("drain"):                        # 认领来源已撤（#671）：手上在跑的照常核对、收尾，不再认领新行
            return None, []
        if os.path.exists(os.path.join(q["state"], "paused")):
            return (None if run else {"key": q["key"], "q": q, "name": None, "why": "已暂停（状态目录有 paused）"}), []
        busy_names = {j["name"] for j in run} | {c[0] for c in others}
        dd = getattr(self, "dead_deps", None) or None
        jobs, dead_jobs = _Q.next_jobs(q, busy_names, rows, skip_dead=dd, return_dead=True)
        all_jobs = dead_jobs + jobs
        if (q.get("par") or 1) > 1 and (all_jobs or run or others):
            self._par_ctx[q["key"]] = (q, rows, busy_names)
        if all_jobs or run or others:
            return None, [_Q.queue_req(q, job) for job in all_jobs]
        if q.get("_jobs_ok"):
            q["empty"] = True
        return None, []

    def fence_stop(self, j):
        """共享清单里本机在跑的一格，current 里已没有它那一行（被 queue retry --force 隔离，或看板把这台标了归还、别的成员代收了）：
        这一格已交给新的 attempt，结果作废（finish 按 fenced 记），进程按人工终止的办法停下（SIGTERM，宽限后 SIGKILL），免得两次认领同时写同一份输出（#581）。"""
        if j.get("fenced"):
            return
        j["fenced"] = True
        q = j["q"]
        if j.get("killing") or not self.alive_job(j):
            return
        if self.begin_kill(j, True, "隔离", _C.time.time()):
            self.qlog(q, "%s（第 %s 次认领）已被隔离（current 里没有这一行了），已向进程组 PID %d 发 SIGTERM，结果作废" % (j["name"], j.get("attempt") or 1, j["pid"]))
            self.event("interrupt", "%s 已被隔离，停下本机这一份（结果作废）" % j["name"], name=j["name"], project=j.get("project"))

    def orphan_claim(self, q, c):
        """共享清单 current 里别的主机认领着的一格 c 是不是已没人管（#671）：那台此刻有新鲜状态（peers 读到的，没过期、没 worker stop），
        状态写在认领之后一分钟以上，却已不领这条清单（pure.consumes 按池与这条的项目问：不领这个池，或领着这个池却只领别的项目，
        借来的主机改了借给哪些项目时会这样）、在跑的任务里也没有这一行。借来的主机容器换了、归还后同一 id 换成持有人自己的 worker
        （看板不把它算归还）时也会这样：那一格的进程随旧容器没了，再没有 worker 会收它。同 settle_gone 由领这个池的任一台代收。"""
        name, _pid, t0, who = c[:4]
        st = self.peer_st.get(who) if who and who != self.host else None
        if not st or (st.get("t") or 0) < (t0 or 0) + 60 or _P.consumes(st, q["shared"], q["project"]):
            return False
        return not any(j.get("name") == name and _P.same_list(q, j.get("root"), j.get("queue")) for j in st.get("running") or [])

    def settle_gone(self, q, c, why=None):
        """共享清单里放它的主机已归还（容器没了）的一格（#581），或那台已不再领这个池、没人管的一格（orphan_claim，why 写原因，#671）：
        领这个池的任一台在清单锁内代为收尾，有本 attempt 的退出码按它记 .done / .failed，
        没有的记 .verify 等项目方重试；锁内重核这一行还在，几台同时做也只做一次。记下了结果的另补一行结果记录（proxy_usage），池外主机的依赖据此认它。"""
        name, pid, _t0, who, att = c
        try:                                      # 退出码与原主机的用量记录在提交之前读：读不了（不是没有）的这一轮不代收，不当成没留退出码记待核验
            rc = _C.read(_Q.rc_path(q["state"], name, att), None, True)
            px = self.proxy_usage(q, c, rc) if rc is not None else None
        except OSError as e:
            self.wlog("读不了 %s 的退出码或原主机的用量记录，这轮不代收：%s" % (name, e))
            return
        why = why or "放它的主机 %s 已归还" % who
        marks = _Q.outcome_marks(rc, "%s，退出码 %s（由 %s 代为收尾）" % (why, rc, self.host)) if rc is not None else [_Q.verify_mark(att, who, why + "，没有留下退出码")]
        try:
            done = _Q.settle(q, name, pid, who, att, marks)
        except OSError as e:
            self.wlog("清单锁不上，这轮不代收 %s：%s" % (name, e))
            return
        if done and px:
            with _C.flock(px[0]):
                _C.append_jsonl(*px)
        if done:
            res = ("完成" if rc == "0" else "失败（退出码 %s）" % rc) if rc is not None else "待核验（没有退出码，等项目方 queue retry）"
            self.qlog(q, "代收 %s：%s，记%s" % (name, why, res))
            self.event("interrupt" if rc is None else ("done" if rc == "0" else "failed"),
                       "代收共享清单的 %s：%s，记%s" % (name, why, res), name=name, project=q["project"], root=q["root"], queue=q["jobs"])

    def proxy_usage(self, q, c, rc):
        """代收要记下结果的一格（settle_gone，提交之前调）：放它的主机已归还，多半没来得及记用量行。按本次退出码拼一行结果记录，返回 (那台的 usage.jsonl, 这一行)，
        settle_gone 提交之后续写进去：各台 reload_hist 都读，池外主机的跨项目依赖（after=项目/任务，dep_state 认用量记录）据此认它跑完；那台已不在，看板也不会把它画到别的主机上。
        那台已记过这一格的（同项目、清单、任务、attempt，开始不早于认领）、那台目录不在的返回 None。那台的用量文件读不了（不是没有）抛 OSError（这一轮不代收）。
        峰值、卡与时长都不知道：min 0、gpus []、cards 0，估计与公平份额都不用它；结束时刻取本次退出码文件的修改时刻（提交时它被删掉，所以在提交之前读）。"""
        name, _pid, t0, who, att = c
        d = os.path.join(_C.HOME, "hosts", who)
        try:                                      # 那台目录不在才算没有；别的读错（共享盘一时出错）抛出，不当成不用补
            os.stat(d)
        except FileNotFoundError:
            return None
        f = os.path.join(d, "usage.jsonl")
        if any(h.get("project") == q["project"] and h.get("name") == name and h.get("root") == q["root"] and h.get("queue") == q["jobs"]
               and h.get("attempt") == att and (h.get("t0") or 0) >= t0 - 5 for h in _C.load_jsonl(f, strict=True)):
            return None
        try:
            t1 = os.path.getmtime(_Q.rc_path(q["state"], name, att))
        except OSError:
            t1 = _C.time.time()
        j = {"kind": "queue", "q": q, "project": q["project"], "name": name, "t0": t1, "gpus": [], "use": {}, "est": None, "excl": None, "attempt": att}
        return f, dict(self.usage_rec(j, rc, None, False), t0=round(t0), t1=round(t1), min=0, sus=0, cards=0, proxy=self.host)

    def gpu_state(self, reqs, now=None):
        """放行前的 GPU 现状：先按需要停保活，再查各卡空闲（有要卡的请求时）与此刻的 GPU 进程（有独占请求时）；清掉不再等的独占留卡与成组留的资源。
        被临时指令挡住的（暂停的项目、drain、续租截止、只给别人用）、依赖没满足的与等不来的（stall：放不下、缺文件、tag 到上限）不会放行，
        不为它们停保活，否则卡空着、保活也不开；成组的成员组里 GANG_SOON_S 内不能一起开跑的（gang_soon）同样不停；要看显存的请求照旧先停保活再看。
        独占任务的留卡与成组留的资源只给这一轮真去排队的：不再等了、被临时指令或依赖挡住的清掉（否则它的项目暂停期间那几张卡别人也用不上，
        留卡记的腾空时刻一过连回填都放不进）。返回 (各卡空闲, GPU 进程)。"""
        now = _C.time.time() if now is None else now
        need_gpu = (any(j.get("ngpu", 1) > 0 or j.get("excl") for j in self.running.values())
                    or any((r["ngpu"] > 0 or r["excl"]) and not r["held"] and not r.get("dep") and not r["stall"]
                           and not r.get("no_hold") and self.gang_soon(r, now) for r in reqs))
        self.keepalive(need_gpu)                  # 先停保活再看显存，否则保活占的显存会让任务以为没卡
        gpus = _M.query_gpus(mps_vram_gb=self._mps_vram_gb) if any(r["ngpu"] > 0 for r in reqs) else []
        apps = self.gpu_now() if any(r["excl"] for r in reqs) else []
        live = [r for r in reqs if not r["held"] and not r.get("dep")]
        excl = {r["key"] for r in live if r["excl"] and not r.get("no_hold")}
        self.excl_hold = {k: v for k, v in self.excl_hold.items() if k in excl}
        names = {r["key"]: r["name"] for r in live if r.get("gang")}
        self.gang_hold = {k: h for k, h in self.gang_hold.items() if names.get(k) == h["name"]}
        return gpus, apps

    def note_waits(self, waiting, reqs, now):
        """等待的记录：原因变了记事件（依赖等不来的记 dep，其余 wait；单元另写 .why 给申请方；因 CPU 被挡的几种原因算一类，来回换不再记），沿用开始等的时刻（wsince），收掉没人等的拷贝线程与推迟记录。
        一直因 CPU 被挡、而且该告警（place 的原因代码 CPU_ALERT_CODES：核真被我们自己的任务用着的 cpu 是正常排队，不算）从何时起记在 cpu_block：
        满 CPU_ALERT_S 才在等待项写 cpu_wait（秒），看板据此告警；
        中间换了原因、换了任务就重新计时。"""
        for w in waiting:                         # 原因里的数字（已等几分钟、剩几 GiB）每轮都变，按去掉数字后的类别去重
            # 因 CPU 被挡的算一类：可放核数随 labmon 之外的占用抖动，原因会在“按记账只剩”“labmon 之外占着”、带不带“封顶为”之间来回换
            cat = ("cpu" if w.get("code") in _C.CPU_CODES
                   else ("pool_hold:" + str((w.get("pos") or {}).get("hold_host") or "")) if w.get("code") == "pool_hold_other"
                   else re.sub(r"[\d.]+", "#", w["why"]))
            if self.noted.get(w["key"]) != cat:
                q = w.get("q") or {}
                bad = (w.get("dep") or [None])[0] in _P.DEAD_DEPS               # 依赖等不来（失败、找不到、成环）：另记一类，记录页标红
                self.event("dep" if bad else "wait", "等待 %s%s：%s" % (q.get("jobs") or "单元", " 的 " + w["name"] if w["name"] else "", w["why"]),
                           name=w["name"], project=w.get("project") or q.get("project"), root=w.get("root") or q.get("root"),
                           queue=q.get("jobs"), why=w["why"])
                self.noted[w["key"]] = cat
                if w.get("kind") == "slot":
                    _C.write(os.path.join(_C.SLOTS, w["id"] + ".why"), w["why"])
        keys = {w["key"] for w in waiting}
        self.noted = {k: v for k, v in self.noted.items() if k in keys or k.startswith("_")}
        for w in waiting:                         # 同一个任务一直在等就沿用开始等的时刻
            old = self.wsince.get(w["key"])
            w.setdefault("since", old[1] if old and old[0] == w["name"] else now)
        self.wsince = {w["key"]: (w["name"], w["since"], bool(w.get("held") or w.get("dep"))) for w in waiting}
        old = self.cpu_block
        self.cpu_block = {w["key"]: (w["name"], old[w["key"]][1] if old.get(w["key"], (None,))[0] == w["name"] else now)
                          for w in waiting if w.get("code") in _C.CPU_ALERT_CODES}
        for w in waiting:
            b = self.cpu_block.get(w["key"])
            w["cpu_wait"] = round(now - b[1]) if b and now - b[1] >= _C.CPU_ALERT_S else None
        live = {(r["key"], r["name"]) for r in reqs}
        self.stagers = {k: v for k, v in self.stagers.items() if v["th"].is_alive() or k in live}
        self.defer = {k: v for k, v in self.defer.items() if k in ("scan", "lscan") or k in live}

    def scan_local(self, queues, now):
        """每 LOCAL_EVERY 秒扫一次待跑任务的本地依赖（续租前看会不会丢）；本地盘（LocalDisk）与拿着租约时的共享盘（Disk）各走一步。
        本地盘的扫法：根盘测得准（info.rootfs 的 ok）且知道开机时刻时扫整个根盘、只进开机以后动过的目录；借来的主机上只数借来以后的
        （guest 指令的时刻；借用中指令重下时刻会变，取这次借用里最早的那个）。测不准时只扫 labmon 目录。"""
        if now - self.local_t >= _Q.LOCAL_EVERY:
            self.local_t = now
            try:
                # 只留 40 行：补不回来的排前面，几个项目的任务多了也不会把要紧的挤掉；休眠队列无待办，跳过不扫
                self.local = {"t": now, "jobs": sorted(_Q.local_deps([q for q in queues if not q.get("sleeping")], _C.DATA_ROOT, self.qenv), key=lambda r: r["heal"])[:40]}
            except Exception as e:  # noqa: BLE001 — 统计出错不能拖垮调度
                self.wlog("统计本地依赖出错：%r" % e)
        if self.local_home():
            def work():
                if self.wdisk is None:
                    self.wdisk = _D.WorkDisk(self.host)
                self.wdisk.want({p for q in queues for p in [_C.project_dir(q["root"])] if p})
                self.wdisk.step(now, self.io_yield)
                self.disk_ends(now)
                pmap = {p: q["project"] for q in queues for p in [_C.project_dir(q["root"])] if p}
                wk, loc = self.wdisk.summary(pmap)
                self.storage = {"t": wk.get("t"), "local": loc, "own": wk.get("b"), "wrote": None, "work": wk, "projects": pmap}
            self.disk_do("工作盘", work)
            return
        def local():
            d = self.ldisk
            st, g = self.info.get("started"), self.guest()
            prune = round(st) if st and (self.info.get("rootfs") or {}).get("ok") else None
            # 借来的时刻往下取整（#70）：四舍五入会把起点往后挪最多半秒，借来后半秒内写的文件（文件时刻按内核的粗时钟，还可能早几毫秒）就漏数了
            d.setup(prune, max(prune, int(g.get("t") or prune)) if g and prune else prune, bool(g))
            d.step(now, self.io_yield)
            self.storage = dict(d.summary(), projects={p: q["project"] for q in queues for p in [_C.project_dir(q["root"])] if p})
        self.disk_do("本地盘", local)
        if self.disk:
            def shared():
                # 项目根取本机登记的与别的主机状态里的（peers 读好的 peer_st，同一个 worker_home 才同一个扫描者）合起来（#53）
                self.disk.want({p for q in queues for p in [_C.project_dir(q["root"])] if p}
                               | {d for st in self.peer_st.values() for d in ((st.get("storage") or {}).get("projects") or {})})
                self.disk.step(now, self.io_yield)
                self.disk_ends(now)
            self.disk_do("共享盘", shared)

    def disk_ends(self, now):
        """有清单任务跑完（各主机的 usage.jsonl，load_hist 读的；成败都算；跳过看板转送的 shared_hist）：它的项目目录下的单位尽快重扫（Disk.hint）。
        看板拿跑完那次重扫与开跑前的扫描之差算任务写入量（disk.project_storage 的 jobs，#53）。只有拿着租约的那台有索引，hint 才起作用；
        只认近一小时结束的（worker 重启后不把一天的旧记录都重扫一遍），已提前过的不再提前。没拿着租约时不记“提前过”，接手（读进新索引）后重新看近一小时的。"""
        d = self.wdisk if self.local_home() else self.disk
        if not (d and d.mine and d.ix is not None):
            return
        if self.hint_ix is not d.ix:
            self.hint_ix, self.hinted, self.hint_v = d.ix, set(), -1
        if self.hint_v == self.hist_v:
            return
        self.hint_v = self.hist_v
        tail = []                                 # 历史按结束时刻排好：从末尾往前只看近一小时的（#612）
        for h in reversed(self.hist):
            if (h.get("t1") or 0) < now - 3600:
                break
            tail.append(h)
        cur = {(h.get("host"), h.get("root"), h.get("name"), h.get("t0")): h for h in reversed(tail) if not h.get("shared_hist") and h.get("root")}
        for k, h in cur.items():
            if k not in self.hinted and _C.project_dir(h["root"]):
                d.hint(_C.project_dir(h["root"]))
        self.hinted = set(cur)

    def scan_chain(self, now):
        """主循环拍与拍之间（每 0.5 秒）调：哪个扫描者的线程做完了一件，就马上收结果、开下一件，不等下一拍（#153）。
        开下一件照样经 step 的 defer（共享盘慢时让路）；限速按扫描者合起来算（Pace 的 rate）。"""
        pairs = (("工作盘", self.wdisk),) if self.local_home() else (("本地盘", self.ldisk), ("共享盘", self.disk))
        for name, d in pairs:
            if d and d.job and not d.job[0].is_alive():
                self.disk_do(name, lambda d=d: d.step(now, self.io_yield))

    def disk_do(self, name, fn):
        """跑一步共享盘或本地盘的统计：出错不能拖垮调度，同一个错只记一次 worker.log。"""
        try:
            fn()
        except Exception as e:  # noqa: BLE001
            if self.noted.get("_du" + name) != str(e):
                self.wlog("统计%s出错：%r" % (name, e))
                self.noted["_du" + name] = str(e)

    def write_status(self, queues, waiting, limits, pol, use, now, cuse=None, contended=False):
        """写 status.json（看板探针读；字段是看板 ↔ worker 的契约，tests/test_contract.py 守着）。"""
        S = self.snapshot(limits)
        u10 = self.util10(now)                # 各卡「在用时多高」：fit、cpu_fit 与并行清单加行门槛（local_cards）用
        self.cpu_hints(S, u10)
        hits = [round(t) for t in self.ka_hits if t > now - _K.FIGHT_S]   # 近 FIGHT_S 秒保活被拉起的时刻（kafight，重启后 load_prev 找回）
        wait_gpu = sorted(_S.wait_gpu_projs(waiting))
        _C.write(self.p.status, json.dumps({
            "t": _C.time.time(), "pid": os.getpid(), "host": self.host, "standalone": self.local_home(), "info": self.info, "gpu_procs": self.gprocs,
            "gate": {"on": self.gate, "at": _C.GATE},
            "disk_gate": self.disk_gate if (self.local_home() or (self.disk_gate or {}).get("on") or (self.disk_gate or {}).get("stop_gb") or (self.disk_gate or {}).get("quota_gb")) else None,
            "limits": limits, "overrides": self.ovr, "local": self.local, "storage": self.storage,
            "voided": self.voided,
            "kafight": dict(self.fight, n=len(hits), hits=hits) if hits else None,
            "throttle": self.throttle(now),       # 这一段 CPU 限流与超核的任务（Worker.throttle）；没在限流为 None
            "ka_stop": self.ka_stop_t if self.ka_off else None,   # 要卡的这段里 worker 停着保活：停它的时刻（接管时找回，load_prev）
            "keepalive": {"ctl": bool(self.ka_reg), "why": self.ka_why,   # worker 管不管这台的保活（有 ka.sh）、没任务要卡却不拉起的原因（ka_lines 用，#61）
                          "stuck": self.ka_stuck(),                           # 要卡时停不了它（#102）：ka_lines、看板告警、fit 照它说、照它占着算
                          "mine": self.ka_mine},                              # worker 自己开的、此刻还在的保活（#102）：归还时 borrow.finish 据此登记成看板保活
            "watchdogs": _K.load_frozen(self.p),
            "guest": (lambda gw, gg, gs: {"keep": self.keep(), "other": {"vram": self.other["vram"], "ram": self.other["ram"] and round(self.other["ram"], 2),
                                                     "cpu": self.other["cpu"] and round(self.other["cpu"], 2)},
                      "back": list(self.back.values()),
                      "back_kinds": sorted({("gpu" if k not in ("ram", "cpu") else k) for k in self.back}),
                      "back_since": {k: round(v) for k, v in sorted(self.back_since.items())},
                      "quiet": sorted(set(self.back_last) - set(self.back)), "tight": self.tight,
                      "hit": self.hit, "away": self.away_state(),
                      "block": self.guest_block(),
                      "stuck": bool(gw or gg),
                      "stuck_gpus": sorted(gg),
                      "stuck_since": round(gs) if gs is not None else None})(*self.guest_stuck(now)) if self.guest() else None,        # 整台不放新任务的原因（guest_block）：fit 照它挡整台；stuck 给推演与依赖链唤醒与看板识别持续受阻（#333）
            "util10": u10,                        # 「在用时多高」（fit 用）
            "gpu_busy": self.busy_view(now),      # 「吃满程度」（只有保活时按 0；页面上的利用率，#51）
            "disk": self.disk.brief() if self.disk else None,
            # 按记账还能放多少：内存 GiB、各卡 MB（整卡任务记账超过卡时写 0）、CPU 核（cpu_cap 是记账上限：配额向下取整；读不到配额都为 None）
            "room": {"ram": _S.ram_free(S), "margin": S["margin"], "gpus": {u: max(0.0, v) for u, v in _S.card_free(S).items()},
                     "cpu": _S.cpu_free(S), "cpu_cap": S["cpu_cap"], "other_cpu": S["cpu"],   # other_cpu：认得准的 labmon 之外的核数（fit 判整机独占，同 intruders）
                     "keep": {c["uuid"]: round(c["keep"]) for c in S["cards"] if c["keep"]},   # 各卡给对方留着的 MB（keep_left）：fit 的整卡封顶 card_need 照它
                     **({"vram_cap": {c["uuid"]: round(c["vram_cap"]) for c in S["cards"] if c.get("vram_cap")}}
                        if any(c.get("vram_cap") for c in S["cards"]) else {}),   # 各卡显存软上限 MB（vram_quota_gb，#402）：fit_snapshot 还原后与 place 同口径
                     "owner": sorted(S["owner"]),         # 不放的卡（对方超出预留或刚回落、有停不了的保活）：fit 的快照照它（fit_snapshot）
                     "unacct": sorted(S["unacct"]),       # 外部（如宿主机）活跃占卡暂停放行的卡（#114）：fit 与页面照它
                     # 独占任务留着的卡、成组成员留着的资源（excl_hold、gang_hold）：fit_snapshot 照它们还原，搬来的回填与真放行同口径（#592）
                     **({"holds": {k: {"cards": list(v["cards"]), "until": v["until"] and round(v["until"])} for k, v in self.excl_hold.items()}}
                        if self.excl_hold else {}),
                     **({"gholds": {k: {"gang": list(h["gang"]), "name": h["name"], "until": h["until"] and round(h["until"]), "job": h["job"]}
                                    for k, h in self.gang_hold.items()}} if self.gang_hold else {})},
            "queues": [{"root": q["root"], "jobs": q["jobs"], "gpus": q["gpus"], "project": q["project"], "stop": q["stop"],
                        "empty": q.get("empty", False), "sleeping": bool(q.get("sleeping")), "empty_since": q.get("empty_since"),
                        "added_t": q.get("added_t"), "dur": self.durs.get(q["key"], {}),
                        "par": q.get("par") or 1} for q in queues if not q.get("shared")],   # 清单声明的并行数（list_par，#147）：看板车道写“并行 k/N”
            # 这台在消费的本池共享清单（#581）：不是这台的登记（登记在池的 shared/），不进 queues，免得看板当成落到这台的池清单去搬
            # take：这台领不领这条（有要领的行、没被持久的临时指令挡住）：积压推演机只派给领的台，逐行能不能放由 place 判（#671 PR2）；
            # next：这台最早何时能接这条清单的一行（forecast.backlog_next，各类行经 place 判取最早），只用来挑积压推演机；
            # fc：这台是这个池的积压推演机，池里各条还没认领的行由它合上各消费者的容量快照（shared_room）一起推进自己的 plan（按池选一台，forecast.pool_cands、pure.backlog_host；forecast.backlog_sched 推）；
            # drain：认领来源已撤（借用进入归还阶段等，#671），只等手上在跑的行收尾，不再认领、不当积压推演机；
            # more：全池并行窗口占满、这台此刻还能再放几行（forecast.par_more，有才带）：积压推演机合各台的出调 par 提示（#671 PR3）
            "shared_lists": [{"root": q["root"], "jobs": q["jobs"], "project": q["project"], "pool": q["shared"], "par": q.get("par") or 1,
                              "empty": q.get("empty", False), "take": bool(sq.get("take")), "next": sq.get("next"),
                              "fc": bool(sq.get("fc")), **({"drain": True} if q.get("drain") else {}), **({"more": sq["more"]} if sq.get("more") else {})}
                             for q in queues if q.get("shared") for sq in [self.shq.get(q["key"]) or {}]],
            # 这台给积压推演机的容量快照（forecast.shared_room，#671 PR2）：place 要读的快照字段与本机 plan 还没跑完的各行记账，逐行原样报；
            # 积压推演机拼回快照交给准入核心 place 判（forecast.backlog_sched）。这一轮没有要领的共享清单为 null
            "shared_room": self.shv,
            **({"pool_holds": self.pool_holds} if getattr(self, "pool_holds", None) else {}),   # 本机当前承接预约排空的共享任务规范键 [[list_pk, name]]（#798，视图层 VIEW_INTERNAL 剥离）
            "caps": list(_C.CAPS),                # 这版 worker 认得的协议（登记进共享清单入口前核对在跑行所在的主机都有 SHARED_CAP，#581）
            "shared_pools": self.shared_pools(pol),  # 这台逐行认领哪几个池的共享清单（池内成员、同共享盘借来的主机，#671）：pure.consumes 认它，登记进池与迁移同样核对
            "shared_scope": self.shared_scope(pol),  # 各池会读哪些项目的共享登记（None 不限）：pure.consumes 按清单的项目问
            "reg_idle": {k: {"since": round(v["since"]), "sig": list(v["sig"]) if v.get("sig") else None,
                             "rsig": list(v["rsig"]) if v.get("rsig") else None, "sleep": bool(v.get("sleep"))}
                         for k, v in sorted(self.reg_idle.items())},   # 跑空登记的空置起点与休眠签名（#164；重启接管时找回）
            "plan": self.plan,                    # 推演（forecast）：各队列与单元每个任务的预计开始、结束、用哪几张卡
            "todo": self.todo,                    # 还会跑的任务（list_state）：别的主机的依赖按它认谁还会跑、排在谁后面
            # 依赖等的、哪里都找不到的任务与起算时刻（dep_block；接管时找回，取整往前不往后）；只写本机直连依赖自己计的，同伴转来的远端多跳缺失不写（dep_state，#870 防回声）
            "dep_miss": [[p, n, int(t)] for (p, n), t in sorted(self.dep_miss.items()) if (p, n) not in self.dep_miss_far],
            # 公平份额：生效的设置、这一轮开始时各项目全量与人层竞争期衰减 GPU 用量（卡·时）、此刻竞争态、本机在跑与在排 GPU 项目（别的主机读它算进用量与竞争态）
            "share": {"wait_cap_min": pol["cap"] / 60, "half_life_h": pol["hl"] / 3600, "weight": pol["w"],
                      **({"person_weight": pol["pw"]} if pol.get("pw") else {}),
                      **({"owner_projects": pol["owner_projects"]} if pol.get("owner_projects") else {}),
                      "use": {k: round(v, 3) for k, v in use.items()},
                      "cuse": {k: round(v, 3) for k, v in (use if cuse is None else cuse).items()},
                      "contended": bool(contended),
                      "wait": wait_gpu,
                      "run": self.own_runs(now),
                      **({"pool": pol["pool"]} if pol.get("pool_hosts") else {})},   # use 只算这个池的成员主机（#683）；池外主机不带
            "running": [dict(self.job_view(j), t0=j["t0"], vram=j.get("vram"), excl=j.get("excl"), est_min=j.get("est_min"),
                             oom0=j.get("oom0"), fc0=j.get("fc0"), owner_gpu=j.get("owner_gpu"), wait=j.get("wait"), cpus=j.get("cpus"), io=j.get("io"),
                             io_sus=j.get("io_sus"),   # 记过读写拥塞嫌疑的时刻（io_suspect；接管时找回，同一任务不重复记）
                             # 这一次运行判过的开跑核数给少、给多（cpu_hints，#46）：看板据此出只给实验会话的 cpu_low:、cpu_high:，按 cls 合并同类（#91）
                             cpu_fit=dict(j["cpu_fit"], **_S.cpu_cls(j)) if j.get("cpu_fit") else None,
                             # 成组（#180）：组名、人数、一起开跑的同伴 [[主机, 任务]]、跟着同伴停下的 {kind, why, sent}（接管时找回）
                             gang=j.get("gang"), gn=j.get("gn"), gang_with=j.get("gang_with"), gang_stop=j.get("gang_stop"),
                             # 受控人工终止进行中状态（#340，仅含 epoch 秒，接管时找回）
                             killing=j.get("killing"),
                             attempt=j.get("attempt"),   # 共享清单的第几次认领（#581）：重启接管时按它认这一格还在不在 current（adopt_left）
                             # 共享清单的池 id（#671）：来源已撤（借用进入归还阶段）时重启，shared_regs 按它把那条清单带成收尾车道，接管不丢共享身份
                             shared=(j.get("q") or {}).get("shared"))
                        for j in self.running.values()],
            "external": [dict(self.job_view(e), t0=e["t0"]) for e in self.ext.values()],   # 开始时刻同 running[]：epoch 秒 t0
            "waiting": [{"kind": w.get("kind", "queue"), "queue": w["q"]["jobs"] if w.get("q") else None, "root": w["q"]["root"] if w.get("q") else None,
                         "project": w.get("project") or (w["q"]["project"] if w.get("q") else None), "name": w["name"],
                         "shared": (w["q"].get("shared") if w.get("q") else None),
                         "gpu_n": (0 if _C.is_hold(w["name"]) else w.get("ngpu")) if w.get("name") else None,
                         "code": w.get("code"),
                         "excl": w.get("excl"), "est": w.get("est"), "why": w["why"], "since": w["since"], "cpus": w.get("cpus"), "io": w.get("io"),
                         "cpu_wait": w.get("cpu_wait"),          # 一直因 CPU 被挡满 CPU_ALERT_S 后写已挡了多少秒（note_waits），看板据此告警；没满为 None
                         "miss": bool(w.get("miss")),            # 缺本地文件又补不了（Worker.place 定的）：看板的提醒与主机页按它认
                         "held": (w.get("held") or [None])[0],   # 挡住它的临时指令种类（drain、pause、deadline、guest）：看板据此标暂停
                         "dep": (w.get("dep") or [None])[0],     # 依赖没满足（dep_block）：wait 在等；failed 等的跑失败了、missing 找不到、cycle 成环，这三种看板出告警
                         **({"win_deadlock": True} if w.get("win_deadlock") else {}),   # 并行窗口死锁（#334 / #870）：明确区分固有环与整窗口卡死
                         "pos": w.get("pos"),                     # 排位（admit）：等待表的“排第几”与解释
                         "elsewhere": w.get("elsewhere"),         # 整条清单在等别的主机放行的那一格收尾（run_elsewhere）：[主机, 任务]；算力池据此把它放回池里（#80）
                         "start": self.starts.get((w["key"], w["name"]))}   # 推演（plan）里它预计何时开始；推演里排不上的没有
                        for w in waiting]}, ensure_ascii=False, indent=1))

    def qenv(self, q):
        """队列的变量（读 .env 要起 bash，按修改时间与共享盘口径缓存）。"""
        try:
            mt = _C.fsig(q["env"]) if q["env"] else None
        except OSError:
            mt = None
        sr = self.shared_root()
        ck = (mt, sr)
        c = self.envc.get(q["key"])
        if not c or c[0] != ck:
            c = self.envc[q["key"]] = (ck, _Q.env_of(q, shared_root=sr))
        return c[1]

    def job_view(self, j):
        """运行中任务写进 status.json 的公共部分：命令与日志末尾供页面展开看，估计值与记账供核对准入。"""
        q = j.get("q")
        lg = os.path.join(q["logs"], j["name"] + ".log") if q else j.get("log")
        a = self.acct(j) if not j.get("ext") else None
        return {"kind": j.get("kind", "queue"), "queue": q["jobs"] if q else None, "root": q["root"] if q else None,
                "project": j.get("project"), "name": j["name"], "pid": j["pid"], "gpus": j["gpus"], "tag": j.get("tag"),
                "hold": _C.is_hold(j["name"]),
                "stop": j.get("stop"), "use": j.get("use", {}), "cmd": j.get("cmd", ""), "est": j.get("est"),
                "acct": {"ram": round(a["ram"], 2), "vram": round(sum(a["vram"].values())), "cpu": round(a["cpu"], 2)} if a else None,
                "vrel": j.get("vrel"),            # 显存已让出：GPU 段结束的时刻（#582，vram_release），没让出为 None
                "log": (os.path.relpath(lg, q["root"]) if q else lg) if lg else None, "tail": _C.log_tail(lg) if lg else []}

    def run(self, replace=False):
        os.makedirs(self.p.queues, exist_ok=True)
        old = _C.read_pid(self.p.pid)
        if replace and old != os.getpid() and _C.alive(old, ("labmon_worker",)):
            _OS.stop_worker_process(self.p, old, replace=True)          # 升级：旧 worker 这一轮 tick 结束就退、任务不动，由本进程接管
            while _C.alive(old, ("labmon_worker",)):   # 一直等到它退出（含 Windows 等待旧进程走完 finally 解绑 Job Object，绝不强杀以免误杀运行中任务）
                _C.time.sleep(0.5)
        if old != os.getpid() and _C.alive(old, ("labmon_worker",)):
            print("worker 已在运行（PID %d）" % old)
            return 0
        _C.write(self.p.pid, str(os.getpid()))
        _OS.clear_stop_request(self.p)
        self.load_prev()                          # 旧 worker 退出前最后一轮可能又放了任务、写了状态：按它最终的状态接管
        if os.path.exists(self.p.stopped):
            os.remove(self.p.stopped)
        with _C.flock(self.p.events):
            ev = (_C.read(self.p.events, "") or "").splitlines()
            if len(ev) > 4000:                    # 事件只留最近的
                _C.write(self.p.events, "\n".join(ev[-2000:]) + "\n")
        stop = []
        signal.signal(signal.SIGTERM, lambda *_: stop.append(1))
        signal.signal(signal.SIGINT, lambda *_: stop.append(1))
        if hasattr(signal, "SIGBREAK"):
            signal.signal(signal.SIGBREAK, lambda *_: stop.append(1))
        if hasattr(signal, "SIGHUP"):             # 与 nohup 等价：--daemon 独立会话后不受终端挂断影响
            signal.signal(signal.SIGHUP, signal.SIG_IGN)
        info = self.info or _M.host_info([], _C.DATA_ROOT)
        kind_s = "主机" if info.get("os") in ("darwin", "windows") else "容器"
        self.event("worker", "worker 启动 PID=%d 主机=%s（%s %s 启动）" % (os.getpid(), self.host, kind_s, _C.now_str(info["started"]) if info.get("started") else "?"))
        first = True
        guard = _OS.parent_guard_from_env()
        try:
            while not stop:
                guard_why = _OS.parent_guard_reason(guard)
                if guard_why:
                    self.wlog("worker 守卫退出：%s" % guard_why)
                    stop.append(1)
                    break
                _OS.reap_children(self._procs)    # 收掉已退出的子进程，免得留僵尸或泄漏 Windows 句柄
                try:
                    self.tick(self.registry(), first)
                except Exception:                     # 输出接的是 /dev/null：崩之前把出错位置记进 worker.log（主机页的 worker 日志），看板再拉起
                    self.wlog("worker 出错退出（运行中的任务继续跑，下次启动时接管）：\n" + traceback.format_exc().rstrip())
                    raise
                first = False
                guard_why = _OS.parent_guard_reason(guard)
                if guard_why:
                    self.wlog("worker 守卫退出：%s" % guard_why)
                    stop.append(1)
                    break
                if stop or _OS.stop_requested(self.p):
                    if not stop:
                        stop.append(1)
                    break
                for i in range(int(_C.TICK * 2)):
                    guard_why = _OS.parent_guard_reason(guard)
                    if guard_why:
                        self.wlog("worker 守卫退出：%s" % guard_why)
                        stop.append(1)
                        break
                    if stop or _OS.stop_requested(self.p):
                        if not stop:
                            stop.append(1)
                        break
                    _C.time.sleep(0.5)
                    t_now = _C.time.time()
                    self.scan_chain(t_now)              # 扫描做完一件就接着下一件，不等下一拍
                    if self.poll_kills(t_now):          # 被终止的任务已退出，立即进入下一轮收尾释放卡与槽位
                        break
                    if i % 4 == 3 and (self.has_kills() or self.new_slot() or self.gang_moved()):   # 受控终止请求、单元申请、成组同伴约 2 秒内处理
                        break
        finally:
            self._detach_win_jobs()               # 释放 Windows Job 句柄前清除 KILL_ON_JOB_CLOSE，保在跑任务继续运行
            _OS.clear_stop_request(self.p)
        self.wlog("worker 退出（运行中的任务继续跑，下次启动时接管）")
        if _C.read(self.p.pid) == str(os.getpid()):
            os.remove(self.p.pid)
        return 0

    def new_slot(self):
        ids = {os.path.basename(f)[:-4] for f in glob.glob(os.path.join(_C.SLOTS, "*.req"))}
        new = ids - self.seen
        self.seen = ids
        return bool(new)

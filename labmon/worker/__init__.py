"""labmon worker 包：服务器端统一的队列执行器，只用 Python 3.8 标准库，不 import labmon 其余模块。

对外统一导出全部公共函数、常量与类；对本包模块对象写入属性（如测试替换 time、PROC、host_info 等）时
由 _Facade 同步转发到归属子模块，确保各子模块看到的始终是同一份值。
"""
import sys
import types

from . import pure
from . import osutil
from . import ops
from . import common
from . import queue
from . import disk
from . import measure
from . import keepalive
from . import deps
from . import sched
from . import forecast
from . import core
from . import fit
from . import cli

_EXPORTS = (
    (pure, ['DEAD_DEPS', 'DEPS_BOARD_MAX', 'DEPS_BOARD_REFRESH_S', 'DEPS_BOARD_STALE_S', 'DOMAIN', 'GIB', 'GROUP_RE', 'HOLD_RE', 'IDLE_REG_S', 'INTERP', 'ISO_TIME_RE', 'NAME_RE', 'OVER_FRAC', 'OVER_MIN_S', 'PAR_MAX', 'PAR_RE', 'PAR_WIN_DEADLOCK_MARK', 'POOL', 'POOL_ID_RE', 'POOL_PREFIX', 'SHARED_SUB', 'STALE_S', 'TASK_ENV_KEYS', 'TZ_SUFFIX_RE', 'VERIFY_EXT', 'WIN_DRIVE_RE', 'WSL_MNT_RE', 'apply_task_env', 'attempt_tok', 'backlog_host', 'barrier_of', 'consumes', 'cycle_wake_key', 'epoch_tok', 'event_clock', 'event_sched', 'file_sig', 'fmt_tz_time', 'is_hold', 'is_pool_id', 'is_shared_host', 'is_source', 'is_wsl_mnt', 'job_body', 'job_hints', 'job_key', 'list_par', 'list_path', 'local_tz_offset', 'mem_unevictable', 'merge_dep_state', 'merge_spans', 'norm_path', 'on_shared_disk', 'other_load', 'other_load_text', 'overrun_left', 'par_window_blocks', 'parse_attempt', 'parse_deps_board', 'parse_epoch_tok', 'parse_iso_time', 'parse_job_lines', 'parse_jobs', 'parse_jsonl', 'parse_tz_offset', 'path_key', 'path_parts', 'path_under', 'person_use', 'pool_backlog', 'pool_hold_key', 'pool_hold_pick', 'pool_host_id', 'pool_id_of', 'proc_tree', 'rewrite_queue_env', 'same_list', 'script_arg', 'sensitive_root_reason', 'shared_host_of', 'shared_key', 'source_host', 'source_of', 'task_env', 'tz_from_offset', 'wsl_mnt_warn']),
    (osutil, ['BELOW_NORMAL_PRIORITY_CLASS', 'CREATE_NEW_PROCESS_GROUP', 'CREATE_NO_WINDOW', 'CREATE_SUSPENDED', 'DETACHED_PROCESS', 'JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE', 'LOCKFILE_EXCLUSIVE_LOCK', 'WinJob', 'atomic_replace', 'build_job_command', 'cleanup_job_files', 'clear_stop_request', 'clk_tck', 'daemon_popen_kwargs', 'default_local_dir', 'default_rootfs', 'find_nvidia_smi', 'inject_py_path', 'is_dead_proc_stat', 'is_pgrp_alive', 'is_pid_alive', 'is_pid_zombie', 'is_reparse_point', 'is_windows', 'job_popen_kwargs', 'lock_file', 'merge_env', 'no_window_kwargs', 'parent_guard_from_env', 'parent_guard_reason', 'parse_dotenv', 'reap_children', 'resume_process_threads', 'set_low_priority', 'stop_process_tree', 'stop_requested', 'stop_worker_process', 'unlock_file', 'win_boot_time', 'win_cmdline', 'win_host_cpu_ticks', 'win_mem_info', 'win_probe_ok', 'win_proc_start', 'win_scan_procs', 'win_shell_kind', 'write_queue_stop_win']),
    (ops, ['OPS', 'OPS_NAMES', 'check_cycle', 'dep_keys_full', 'rewrite_par_header', 'run_op']),
    (common, ['BASE_DIR', 'BUSY_WIN_S', 'CAPS', 'CLAIM_CAP', 'CFS_HEADROOM_FRAC', 'CFS_HEADROOM_MIN', 'CG', 'CONC_MAX', 'CPU_ALERT_CODES', 'CPU_ALERT_S', 'CPU_BOUND_FRAC', 'CPU_CODES', 'CPU_DEFAULT', 'CPU_FIT_WARM_S', 'CPU_LIVE_SHRINK_S', 'CPU_ONLY_NICE', 'CPU_OVER_MIN', 'CPU_OVER_RATIO', 'CPU_SHRINK_N', 'CPU_SPARE_FRAC', 'CPU_SPARE_MIN', 'CPU_WARM_S', 'CUDA_OOM', 'DEFAULT_CHARGE_MIN', 'DEPS_ANY_CAP', 'DEPS_BOARD_CAP', 'DOMAIN_CAP', 'CUT_EST_MARGIN', 'DATA_ROOT', 'DEP_MISS_S', 'DEP_STALE_S', 'DISK_HYST_GB', 'DISK_STOP_GB', 'DISK_WARN_GB', 'DURK_MAX', 'DUR_MARGIN', 'FAILCNT_WIN_S', 'FORECAST_BUDGET_S', 'FORECAST_EVERY', 'FORECAST_S', 'GANG_FRESH_S', 'GANG_JOIN_S', 'GANG_KEEP_S', 'GANG_LATE_S', 'GANG_SOON_S', 'GATE', 'GPAR_TRANSIENT_S', 'GPU_CPU_RESERVE_DIV', 'GPU_CPU_RESERVE_PER_CARD', 'GUEST_ADJ', 'GUEST_CPU_HEAVY_FRAC', 'GUEST_CPU_HOT', 'GUEST_CPU_HYST_FRAC', 'GUEST_CPU_HYST_MIN', 'GUEST_CPU_TIGHT_FRAC', 'GUEST_QUIET_S', 'GUEST_RAM_HOT', 'GUEST_RAM_HYST_FRAC', 'GUEST_RAM_HYST_MIN', 'GUEST_STUCK_S', 'HALF_LIFE_S', 'HINT_GUARD_MULT', 'HINT_GUARD_RAM_GB', 'HINT_GUARD_VRAM_GB', 'HIST_LOG_MAX', 'HistRows', 'HIST_N', 'HIST_RESET_KEEP_S', 'HOME', 'IDLE_CORES', 'IO_BASE_N', 'IO_MIN_OPS', 'IO_SLOW_MS', 'IO_WHAT', 'IO_YIELD_MAX_S', 'KA_BIN', 'KA_CHECK_S', 'KA_ENV', 'KA_SH', 'KILL_EXPIRE_S', 'KILL_GRACE_S', 'LOCAL', 'MACOS_RESERVE_CPUS', 'MIB', 'MISS_NOTE', 'MPS_MEM_FRAC', 'MPS_MEM_RESERVE_GIB', 'NEAR_TOL', 'ONCE_HOLD_S', 'OOM_SAY', 'OUTLIER_DROP_FRAC', 'OUTLIER_DROP_N', 'PAR_GAIN_MIN_S', 'PAR_REFILL_S', 'PAR_STEP_S', 'PEAK_WIN', 'PEER_EVERY', 'PEER_EVERY_POOL', 'POLICY', 'POOL_HOLD_BUCKET_S', 'POOL_HOLD_HYST_S', 'PRESS_EVERY', 'PRESS_KEEP_S', 'PRESS_WIN', 'PROC', 'Paths', 'RATIO_N', 'RATIO_OK', 'ROOTFS', 'SHARED_CAP', 'SLOTS', 'SLOW_RATIO', 'SQUEEZE_MAX', 'START_RE', 'STARVE_S', 'STATUS_STALE_S', 'THREAD_VARS', 'THR_COOL', 'THR_HOLD_S', 'THR_HOT', 'TICK', 'TIGHT_FREE_MB', 'TIGHT_MEM', 'UNACCT_BUSY_MB', 'UNACCT_CLEAR_MB', 'UNACCT_UTIL_COOL', 'UNACCT_UTIL_HOT', 'UNACCT_VRAM_MB', 'UTIL_FULL', 'UTIL_FULL_CLEAR', 'UTIL_LOW', 'UTIL_WIN_S', 'VOID_CPU', 'VOID_KEEP_S', 'WAIT_CAP_S', 'alive', 'append_jsonl', 'base_name', 'cmdline', 'deadline_name', 'flock', 'fsig', 'gp_label', 'hist_key', 'hist_keys', 'hist_reset_path', 'idle_job', 'intruders', 'lane_key', 'load_hist', 'load_hist_resets', 'load_jsonl', 'log_tail', 'normalize_hist_resets', 'now_str', 'now_tz', 'ovr_fields', 'ovr_text', 'parse_boottime', 'parse_lstart', 'posix_fallback_ok', 'proc_env', 'project_dir', 'project_of', 'pstart', 'queue_root_ok', 'queue_stop_path', 'queue_user_fence_ok', 'read', 'read_pid', 'sched_ovr', 'started_at', 'write', 'write_queue_stop', 'SHQ_FC_HYST_S']),
    (queue, ['ATTEMPTS', 'GUARD_RE', 'LOCAL_EVERY', 'body', 'cache_dir', 'check_needs', 'claim', 'claim_try', 'claimed', 'confirm_claim', 'cur_line', 'cur_lock', 'drop_current', 'env_of', 'env_path', 'expand', 'first_rows', 'hints', 'holds', 'is_claim', 'job_cmd', 'job_of', 'list_jobs', 'list_lock', 'list_par', 'load_queue', 'local_deps', 'mark_free', 'marked', 'masters', 'matching_regs', 'new_req', 'next_jobs', 'outcome_marks', 'parse_jobs', 'pick_window_indices', 'pool_refuse', 'qslug', 'queue_req', 'queue_state_conflict', 'rc_path', 'read_current', 'reg_added', 'reg_dirs', 'reg_files', 'reg_lock', 'registry', 'regs', 'rows_left', 'run_elsewhere', 'run_key', 'scratch_dir', 'settle', 'shared_row', 'stage', 'verify_mark', 'claims']),
    (disk, ['Disk', 'LOCAL_DRIFT', 'LOCAL_IOPS', 'LOCAL_SKIP', 'LOCAL_TOP', 'LocalDisk', 'Pace', 'SCAN_AGES', 'SCAN_COST', 'SCAN_DRIFT', 'SCAN_HOT_S', 'SCAN_IOPS', 'SCAN_LEASE_S', 'SCAN_LIST_S', 'SCAN_MAX_S', 'SCAN_SAVE_S', 'SCAN_SPLIT_S', 'WorkDisk', 'dot', 'scan_unit', 'scan_units']),
    (measure, ['accel_env', 'accel_kind', 'card_conc', 'cg', 'cpu_cap', 'cpu_env', 'cpu_over', 'cpu_quota', 'cpu_since', 'darwin_cpu_quota', 'darwin_mem_info', 'disk_counts', 'gpu_apps', 'gpu_procs', 'gpu_table', 'host_cpu_ticks', 'host_info', 'ints', 'io_base', 'is_apple_silicon', 'is_darwin', 'is_wsl', 'job_cpus', 'job_procs', 'job_sus', 'kv', 'local_dev', 'mem_of', 'mps_gpu', 'nfs_counts', 'nfs_slow', 'num', 'oom_kills', 'oom_of', 'parse_ps_procs', 'parse_ps_time', 'parse_vm_stat', 'press_rates', 'press_raw', 'proc_io', 'psi', 'query_gpus', 'rootfs_info', 'scan_procs', 'smi', 'sysctl_val', 'thr_step', 'unacct_lines', 'unacct_vram', 'util_full', 'win_mean', 'MeasureMixin']),
    (keepalive, ['CRON', 'FIGHT_S', 'GPU_RE', 'KA_LOG_LAG', 'KA_REF', 'KA_STUCK_S', 'LOCK_WAIT_S', 'LOOP_RE', 'SURE_WAIT', 'WATCH_EVERY', 'WATCH_SKIP', 'freeze', 'gpu_owners', 'guest_cpu_hi', 'guest_ram_hi', 'head', 'held_locks', 'ka_lines', 'ka_log_time', 'ka_owned', 'load_frozen', 'lock_base', 'lock_text', 'ours', 'proc_args', 'refs', 'script_of', 'thaw', 'watchdogs', 'wd_text', 'KeepaliveMixin']),
    (deps, ['dead_dep_closure', 'dep_end', 'dep_keys', 'dep_names', 'gang_bad', 'gang_cur', 'gang_file', 'gang_last', 'gang_peer', 'gang_until', 'DepsMixin']),
    (sched, ['SKIP', 'WHY', '_place', 'acct_job', 'admit', 'borrowable', 'card_free', 'card_need', 'card_share', 'charge_hours', 'conc_key', 'contended_from', 'cpu_budget', 'cpu_cls', 'cpu_fit', 'cpu_free', 'cpu_free_for', 'cpu_from_peak', 'cpu_give', 'cpu_held', 'cpu_higher_peak', 'cpu_hist_rows', 'cpu_limit', 'cpu_line', 'cpu_need', 'cpu_only_nice', 'cpu_room_for', 'cpu_shrink', 'cpu_threads', 'cpu_warm', 'cpus_export', 'cut_min', 'DecayAcc', 'duration', 'estimate', 'fair_key', 'fits_before', 'gpu_cpu_flex', 'gpu_cpu_reserve', 'gpu_dyn_reserve', 'gpu_slack', 'gpus_of', 'HistIndex', 'hist_after_reset', 'hist_index', 'hold_until', 'is_hint_src', 'job_ngpu', 'job_thread_cap', 'live_cpu_rows', 'near', 'need_mb', 'nofit', 'peak_rows', 'place', 'ram_free', 'ram_margin', 'ram_need', 'ran_ok', 'ratio_dur', 'rec_conc', 'run_tot', 'same_dur', 'shrunk_text', 'snap_ngpus', 'starve_s', 'tag_full', 'thread_cap', 'trusted', 'usage', 'usage_cuse', 'wait_gpu_projs', 'why_of', 'why_text', 'with_cut', 'SchedMixin']),
    (forecast, ['RESERVE_REUSE', 'ROOM_JOB', '_RoomHost', 'backlog_group', 'backlog_next', 'backlog_sched', 'card_cap_allowed', 'dur_on', 'host_can_hold', 'host_ready_wait', 'pool_cands', 'room_key', 'room_run_snap', 'shared_room', 'sim_snapshot', 'simulate', 'spec_key', 'ForecastMixin']),
    (core, ['Worker']),
    (fit, ['FitHost', 'fit', 'fit_deps', 'fit_eta', 'fit_list', 'fit_snapshot', 'fit_status', 'known_lists', 'list_row']),
    (cli, ['clean_local', 'format_status', 'main', 'slot_main']),
)

_OWNER = {"time": common}
__all__ = []
time = common.time

for _mod, _names in _EXPORTS:
    for _name in _names:
        _OWNER[_name] = _mod
        globals()[_name] = getattr(_mod, _name)
        __all__.append(_name)


class _Facade(types.ModuleType):
    """将包级属性覆盖/恢复同步到归属子模块（支持测试打桩与 Clock 注入）。"""

    def __setattr__(self, name, value):
        owner = self.__dict__.get("_OWNER", {}).get(name)
        if owner is not None:
            setattr(owner, name, value)
        super().__setattr__(name, value)

    def __delattr__(self, name):
        owner = self.__dict__.get("_OWNER", {}).get(name)
        if owner is not None and hasattr(owner, name):
            delattr(owner, name)
        super().__delattr__(name)


sys.modules[__name__].__class__ = _Facade

"""本机状态目录与状态文件的底层读写：别的模块都建在它上面（只复用 worker.pure 的纯函数，支持 Python 3.8）。

    状态根目录：$LABMON_STATE（缺省 ~/.local/state/labmon）（state_root；tools/issue_watch.py 的已见列表直接放这里）
    状态目录：<状态根目录>/overview/（state_dir）
        snapshot.json   工作台最近一次的全局快照（overview.collect 写，各处经 snapshot() 读）
        其余文件见 overview.py、fleet.py、records.py 的说明

- 按文件缓存读出的内容：file_sig 判文件变没变（来自 worker.pure）；
- JSON 状态文件：load_json、cached_json（按路径与 file_sig 缓存顶层字典并返回浅拷贝，防调用方污染）、save_json（原子写入 write_atomic：先写临时文件再改名，读的一方不会读到半截）、snapshot（委托 cached_json）；
- JSONL（逐行记录）：parse_rows（来自 worker.pure.parse_jsonl）、load_rows、cached_rows / cached_rows_state（按路径与 file_sig 缓存，同 inode 尾部追加经 seek(offset) 增量追读）、append_rows / append_row（按保留期修剪；续写的进程内互斥按路径）。
"""
from __future__ import annotations

from collections import OrderedDict
import json
import os
import secrets
import threading
from pathlib import Path

from .worker.pure import file_sig, parse_jsonl as parse_rows  # noqa: F401 — 与 worker 共用唯一实现

_SNAP_CACHE_LOCK = threading.Lock()
_SNAP_CACHE_MAX = 64
# path -> (sig, parsed_dict)
_SNAP_CACHE: OrderedDict[str, tuple[tuple[int, int, int], dict]] = OrderedDict()

_ROWS_CACHE_LOCK = threading.Lock()
_ROWS_CACHE_MAX = 256
# path -> (sig, offset, base_rows, all_rows)
# offset 恒落在最后一个 b"\n" 之后（或 0），base_rows 为 [0, offset) 完整行，all_rows 另含末尾未换行残片（若有）
_ROWS_CACHE: OrderedDict[str, tuple[tuple[int, int, int], int, tuple[dict, ...], tuple[dict, ...]]] = OrderedDict()


def state_root() -> Path:
    """本机状态的根目录；只在这里读 LABMON_STATE。"""
    return Path(os.environ.get("LABMON_STATE", "~/.local/state/labmon")).expanduser()


def state_dir() -> Path:
    return state_root() / "overview"


def usage_file(hid: str) -> Path:
    """一台主机跑完的任务的记录（overview._keep_usage 从 worker 的 usage.jsonl 续写来的，存 30 天）：
    工作台的时间线（occupancy）、调度卡的平均等待（sched_view）与项目页的失败尝试（collect）都读它。"""
    return state_dir() / "usage" / f"{hid}.jsonl"


def usage_hosts() -> list[str]:
    """存着用量记录的主机（usage_file 的那些文件）：不知道任务在哪台跑的时候各台都看（labmon wait --job、项目页池车道跑过的任务）。"""
    d = state_dir() / "usage"
    return sorted(f.stem for f in d.glob("*.jsonl")) if d.exists() else []


def load_json(path: Path, default):
    """读状态文件；没有或坏了返回 default。"""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


def cached_json(path: Path, default=None):
    """按完整路径与 file_sig 做进程内只读缓存的 JSON 字典读取（全局快照 snapshot() 与项目快照 Project.snapshot() 共用，#526）。
    返回顶层浅拷贝防止调用方顶层赋值污染缓存；文件不存在、损坏或顶层非 dict 时返回 default（且不缓存）。"""
    key = str(path)
    sig = file_sig(path)
    if sig is None:
        with _SNAP_CACHE_LOCK:
            _SNAP_CACHE.pop(key, None)
        return default
    with _SNAP_CACHE_LOCK:
        hit = _SNAP_CACHE.get(key)
        if hit is not None and hit[0] == sig:
            _SNAP_CACHE.move_to_end(key)
            return dict(hit[1])
    raw = load_json(path, None)
    if not isinstance(raw, dict):
        return default
    if file_sig(path) == sig:
        with _SNAP_CACHE_LOCK:
            _SNAP_CACHE[key] = (sig, raw)
            _SNAP_CACHE.move_to_end(key)
            while len(_SNAP_CACHE) > _SNAP_CACHE_MAX:
                _SNAP_CACHE.popitem(last=False)
    return dict(raw)


def snapshot() -> dict:
    """工作台的全局快照（overview.collect 上一轮写的）；还没有就是空字典。
    按完整路径与 file_sig 做进程内只读缓存，返回顶层浅拷贝防止 live_snapshot() 等调用方顶层赋值污染缓存。"""
    got = cached_json(state_dir() / "snapshot.json", None)
    return got if isinstance(got, dict) else {}


def write_atomic(path: Path, text: str | bytes, mode: int | None = None) -> None:
    """整文件覆盖写（状态文件、JSONL 修剪、主机清单、页面、头像等二进制文件）：先写临时文件再改名，读的一方不会读到半截，
    进程被杀在半途也不会丢整个文件。目录没有就建。mode：临时文件一建出来就是这个权限（账号文件 users.json、头像写 0o600，
    不先以缺省权限落盘再改）。临时文件名带随机串、以点开头：不占同目录里别的文件的名字（推上来的 done_when 文件可以叫 x.tmp，#161），
    两个线程同时写同一个文件也各用各的。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    raw = isinstance(text, (bytes, bytearray))
    if mode is None:
        if raw:
            tmp.write_bytes(text)
        else:
            tmp.write_text(text, encoding="utf-8")
    else:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        if hasattr(os, "fchmod"):
            os.fchmod(fd, mode)                   # umask 会削掉 os.open 给的权限，这里按 mode 定死（Windows 无 fchmod 时跳过）
        with os.fdopen(fd, "wb" if raw else "w", encoding=None if raw else "utf-8") as f:
            f.write(text)
    os.replace(tmp, path)


def save_json(path: Path, obj) -> None:
    """写状态文件（紧凑 JSON + 原子写入，见 write_atomic）。"""
    write_atomic(path, json.dumps(obj, ensure_ascii=False, separators=(",", ":")))


_LOCKS: dict[str, threading.Lock] = {}          # 续写 JSONL 的进程内锁，按路径（看板的几个线程会同时记事件）
_LOCKS_GUARD = threading.Lock()


def _lock(path: Path) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(str(path), threading.Lock())


def load_rows(path: Path) -> list[dict]:
    return parse_rows(path.read_text(encoding="utf-8")) if path.exists() else []


def _parse_jsonl_chunk(chunk: bytes, offset: int) -> tuple[int, tuple[dict, ...], tuple[dict, ...]]:
    """解析从字节偏移 offset 起读到的 JSONL 块，返回 (new_offset, complete_rows, tail_rows)。
    半行保护：若尾部不以 b"\\n" 结尾，new_offset 仅推进到最后一个 b"\\n" 之后，绝不越过半行；
    末尾残片仅临时解析进 tail_rows 参与本次返回，下轮追读仍从 new_offset 重读。"""
    if not chunk:
        return offset, (), ()
    last_nl = chunk.rfind(b"\n")
    if last_nl >= 0:
        new_offset = offset + last_nl + 1
        complete = tuple(parse_rows(chunk[:last_nl + 1].decode("utf-8", errors="replace")))
        rem = chunk[last_nl + 1:]
    else:
        new_offset = offset
        complete = ()
        rem = chunk
    tail = tuple(parse_rows(rem.decode("utf-8", errors="replace"))) if rem else ()
    return new_offset, complete, tail


def _read_jsonl_from(path: Path, offset: int = 0, expect_ino: int | None = None) -> tuple[tuple[int, int, int] | None, bytes | None, bool]:
    """以二进制模式从 offset 起读取 JSONL 字节块，返回 (sig, chunk, stable)。
    - expect_ino 指定且打开后 inode 变化或文件小于 offset 时，返回 (sig, None, False) 指示回退全量重读；
    - stable 为真表示读前读后 fstat 一致，可安全写入缓存。"""
    try:
        with open(path, "rb") as f:
            st1 = os.fstat(f.fileno())
            sig1 = (st1.st_ino, st1.st_mtime_ns, st1.st_size)
            if expect_ino is not None and (st1.st_ino != expect_ino or st1.st_size < offset):
                return sig1, None, False
            if offset > 0:
                f.seek(offset)
            chunk = f.read()
            st2 = os.fstat(f.fileno())
            sig2 = (st2.st_ino, st2.st_mtime_ns, st2.st_size)
            return sig2, chunk, (sig1 == sig2)
    except OSError:
        return None, None, False


def cached_rows_state(path: Path) -> tuple[tuple[int, int, int] | None, tuple[dict, ...], tuple[dict, ...], bool]:
    """JSONL 增量追读缓存唯一实现（#509/#518）：按路径与 file_sig 缓存已解析行，同 inode 尾部追加时经 seek(offset) 增量追读。
    返回 (sig, base_rows, all_rows, stable)；仅当 stable 为真时读取窗口内文件未发生并发变动，可安全缓存。
    注意：返回元组中的字典为只读共享视图，调用方绝不可原地修改。"""
    key = str(path)
    sig = file_sig(path)
    if sig is None:
        with _ROWS_CACHE_LOCK:
            _ROWS_CACHE.pop(key, None)
        return None, (), (), False
    with _ROWS_CACHE_LOCK:
        hit = _ROWS_CACHE.get(key)
        if hit is not None and hit[0] == sig:
            _ROWS_CACHE.move_to_end(key)
            return sig, hit[2], hit[3], True

    # 命中条件 2（安全尾部追加）：同 inode、size 增长、mtime_ns 非倒退且 offset 合法
    can_inc = (
        hit is not None
        and hit[0][0] == sig[0]
        and sig[2] > hit[0][2]
        and sig[1] >= hit[0][1]
        and hit[1] <= sig[2]
    )
    if can_inc:
        sig_now, chunk, stable = _read_jsonl_from(path, hit[1], expect_ino=hit[0][0])
        if sig_now is None:
            with _ROWS_CACHE_LOCK:
                _ROWS_CACHE.pop(key, None)
            return None, (), (), False
        if chunk is not None:
            new_offset, comp, tail = _parse_jsonl_chunk(chunk, hit[1])
            new_base = hit[2] + comp
            new_all = new_base + tail if tail else new_base
        else:
            can_inc = False

    if not can_inc:
        sig_now, chunk, stable = _read_jsonl_from(path, 0)
        if sig_now is None or chunk is None:
            with _ROWS_CACHE_LOCK:
                _ROWS_CACHE.pop(key, None)
            return None, (), (), False
        new_offset, new_base, tail = _parse_jsonl_chunk(chunk, 0)
        new_all = new_base + tail if tail else new_base

    cacheable = stable and file_sig(path) == sig_now
    if cacheable:
        with _ROWS_CACHE_LOCK:
            _ROWS_CACHE[key] = (sig_now, new_offset, new_base, new_all)
            _ROWS_CACHE.move_to_end(key)
            while len(_ROWS_CACHE) > _ROWS_CACHE_MAX:
                _ROWS_CACHE.popitem(last=False)
    return sig_now, new_base, new_all, cacheable


def cached_rows(path: Path) -> tuple[dict, ...]:
    """按路径与 file_sig 缓存 JSONL 已解析行（线程安全、支持尾部增量追读、文件改写/替换/删除立即失效）。
    返回只读元组，调用方不得原地修改其中元素。"""
    return cached_rows_state(path)[2]


def append_rows(path: Path, rows: list[dict], keep: float | None = None, t: float = 0, slack: float = 86400) -> None:
    """批量续写多行；rows 为空时直接返回。keep 不为 None 时按保留期整理（首行比保留期还早 slack 秒时去掉保留期以前的，按 t，小时累计按 h）。
    同一文件的续写与整理在进程内按路径互斥：整理是“读全文 → 修剪 → 覆盖”，不锁的话别的线程同时追加的行会丢。"""
    if not rows:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows)
    with _lock(path):
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)
        if keep is None:
            return
        with open(path, encoding="utf-8") as fh:
            r0 = parse_rows(fh.readline())
        t0 = r0[0].get("t", r0[0].get("h")) if r0 else None
        if t0 is None or t0 < t - keep - slack:
            kept = [r for r in load_rows(path) if r.get("t", r.get("h", 0)) >= t - keep]
            write_atomic(path, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in kept))


def append_row(path: Path, row: dict, keep: float | None = None, t: float = 0, slack: float = 86400) -> None:
    """续写一行（委托 append_rows）。"""
    append_rows(path, [row], keep=keep, t=t, slack=slack)

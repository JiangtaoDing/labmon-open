"""推到手机（#159、#405）：读推送配置（看板 notify.d/<账号>.toml 与看门狗 notify.toml 共用格式）、推一条（Bark 或 ntfy，Bark 可加密）。

只用标准库、不 import 本包：看板服务（service.notify、notify_test）与 TX 上的看门狗（tools/tx/labmon-watch.py，#165）共用这一个文件，
TX 上不装 labmon，只把它拷过去。所以出错抛自己的 ConfError（ValueError），由调用方转成各自的说法。
"""
from __future__ import annotations

from collections.abc import Iterable
import json
import re
import secrets
import subprocess
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

TIMEOUT_S = 10
KINDS = {"bark": "Bark", "ntfy": "ntfy"}
_SERVERS = {"bark": "https://api.day.app", "ntfy": "https://ntfy.sh"}
_CIPHERS = {16: "aes-128-cbc", 24: "aes-192-cbc", 32: "aes-256-cbc"}
# 正文上限（#702）：转成 JSON 后的 UTF-8 字节数。APNs 一条负载最多 4096 字节，Bark 加密时正文连同标题（会话推送最长 80 字）
# 经 JSON、AES 填充、base64（×4/3）后再加 bark-server 的外层（约 200 字节），2400 还在上限以内；不加密的 Bark 与 ntfy（4 KB）同样够。
BODY_MAX = 2400
MORE = "…（详见看板）"
# 加密推送的外层正文（#702）：只有手机上 Bark 的通知扩展没解开（被系统杀掉、崩溃、超时）时才显示，不含内容；
# 不带它时 bark-server 填的是 Empty Message，看着像空推送
SEALED = "有新通知（手机未解开加密内容），打开看板查看"
TITLE_MAX = 36
# 推送事件类别唯一实现（#352、#370）：按真实存在的 service.notify / 主动推送调用点归类，(id, 名称, 说明, 仅管理员可见)
EVENT_CATS: tuple[tuple[str, str, str, bool], ...] = (
    ("project_alert", "项目异常与告警", "项目任务、磁盘、等待会话等给用户的告警", False),
    ("host_lease", "主机掉线与租期", "可用主机与本人服务器的掉线、恢复、租期到期及保卡提醒", False),
    ("session_action", "实验会话请求操作", "实验会话遇到必须人工操作或拍板的阻塞事项时主动发起的推送", False),
    ("fleet_ops", "组内运维与平台操作", "续租、开关机、换节点、开机、借用、保活守护与共享盘告警", True),
    ("service", "看板服务与主备", "看板宿主机体检与主备服务租约切换", True),
)
# 非静音特殊推送类别（#812）：明确登记在唯一表供审计落盘与前端徽标映射，但不可经 mute 静音
EXTRA_CATS: tuple[tuple[str, str, str, bool], ...] = (
    ("test", "测试推送", "手动触发的推送连通性测试（不受类别开关静音影响）", False),
)
ALL_CATS: tuple[tuple[str, str, str, bool], ...] = EVENT_CATS + EXTRA_CATS
EVENT_CAT_IDS: frozenset[str] = frozenset(c[0] for c in EVENT_CATS)
ALL_CAT_IDS: frozenset[str] = frozenset(c[0] for c in ALL_CATS)
CAT_LABELS: dict[str, str] = {c[0]: c[1] for c in ALL_CATS}
# 未配置个人推送通道的唯一错误码与原因文案（#370、#847）：供 allow_session 与 service.notify 共用
NO_PUSH_CODE = "no_push"
NO_PUSH_REASON = "接收账号未配置个人推送通道"

SESSION_DEFAULT_TZ = "Asia/Shanghai"
SESSION_MAX_WINDOWS = 8
_SESSION_KEYS = frozenset(("projects", "tz", "cn_holidays", "windows"))
_WINDOW_KEYS = frozenset(("days", "start", "end"))
_HHMM_RE = re.compile(r"^(\d{2}):(\d{2})$")
_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})$")
_CN_TZ_FALLBACK = timezone(timedelta(hours=8))

# 内置 2026–2027 年中国法定节假日与调休补班精简表（纯标准库，#370；可用 ~/.config/labmon/cn_holidays.toml 覆盖或续年）
_CN_HOLIDAYS_RAW: dict[int, dict[str, tuple[str, ...]]] = {
    2026: {
        "holidays": (
            "2026-01-01..2026-01-03",  # 元旦
            "2026-02-15..2026-02-23",  # 春节
            "2026-04-04..2026-04-06",  # 清明节
            "2026-05-01..2026-05-05",  # 劳动节
            "2026-06-19..2026-06-21",  # 端午节
            "2026-09-25..2026-09-27",  # 中秋节
            "2026-10-01..2026-10-07",  # 国庆节
        ),
        "workdays": (
            "2026-01-04",
            "2026-02-14",
            "2026-02-28",
            "2026-05-09",
            "2026-09-20",
            "2026-10-10",
        ),
    },
    2027: {
        "holidays": (
            "2027-01-01..2027-01-03",  # 元旦（国办发明电〔2026〕10号）
            "2027-02-05..2027-02-13",  # 春节
            "2027-04-03..2027-04-05",  # 清明节
            "2027-05-01..2027-05-05",  # 劳动节
            "2027-06-09",              # 端午节
            "2027-09-15",              # 中秋节
            "2027-10-01..2027-10-07",  # 国庆节
        ),
        "workdays": (
            "2027-01-31",
            "2027-02-14",
            "2027-05-08",
            "2027-09-26",
            "2027-10-09",
        ),
    },
}


def _parse_iso_date(s: str) -> date:
    m = _DATE_RE.fullmatch(s.strip())
    if not m:
        raise ValueError(f"日期格式不对（要 YYYY-MM-DD）：{s!r}")
    return date(int(m[1]), int(m[2]), int(m[3]))


def _expand_dates(items, year: int | None = None) -> frozenset[str]:
    """展开单日 YYYY-MM-DD 或区间 YYYY-MM-DD..YYYY-MM-DD 为标准日期集合。"""
    if not isinstance(items, (list, tuple)):
        raise ValueError("节假日/调休日期列表要是数组")
    out: set[str] = set()
    for raw in items:
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(f"日期项要是字符串：{raw!r}")
        s = raw.strip()
        if ".." in s:
            a, b = s.split("..", 1)
            d0, d1 = _parse_iso_date(a), _parse_iso_date(b)
            if d1 < d0:
                raise ValueError(f"日期区间起止倒置：{s}")
            cur = d0
            while cur <= d1:
                if year is not None and cur.year != year:
                    raise ValueError(f"日期 {cur.isoformat()} 不属于 [{year}]")
                out.add(cur.isoformat())
                cur += timedelta(days=1)
        else:
            d = _parse_iso_date(s)
            if year is not None and d.year != year:
                raise ValueError(f"日期 {d.isoformat()} 不属于 [{year}]")
            out.add(d.isoformat())
    return frozenset(out)


CN_HOLIDAYS_BUILTIN: dict[int, dict[str, frozenset[str]]] = {
    y: {"holidays": _expand_dates(v["holidays"], y), "workdays": _expand_dates(v["workdays"], y)}
    for y, v in _CN_HOLIDAYS_RAW.items()
}


def load_cn_holidays(path: Path | None = None) -> tuple[dict[int, dict[str, frozenset[str]]], set[int], str | None]:
    """加载内置 2026–2027 中国法定节假日与调休表，并合并可选本地 cn_holidays.toml 覆写。
    覆写文件不存在时返回内置表；损坏时平滑回退内置表并在第三项返回告警原因。"""
    table = {y: dict(v) for y, v in CN_HOLIDAYS_BUILTIN.items()}
    if path is None or not path.exists():
        return table, set(), None
    try:
        with open(path, "rb") as f:
            raw = tomllib.load(f)
        if not isinstance(raw, dict):
            raise ValueError("顶层要是 TOML 表")
        ov_years: set[int] = set()
        for k, sec in raw.items():
            if not isinstance(k, str) or not re.fullmatch(r"\d{4}", k) or not isinstance(sec, dict):
                raise ValueError(f"年份节 [{k}] 格式不对（应为 4 位年份如 [2027]）")
            y = int(k)
            bad = set(sec) - {"holidays", "workdays"}
            if bad:
                raise ValueError(f"[{k}] 包含未知键：{', '.join(sorted(bad))}")
            hols = _expand_dates(sec.get("holidays") or [], y)
            wds = _expand_dates(sec.get("workdays") or [], y)
            if hols & wds:
                raise ValueError(f"[{k}] 存在同时列在 holidays 与 workdays 的日期")
            table[y] = {"holidays": hols, "workdays": wds}
            ov_years.add(y)
        return table, ov_years, None
    except (OSError, tomllib.TOMLDecodeError, ValueError) as e:
        return {y: dict(v) for y, v in CN_HOLIDAYS_BUILTIN.items()}, set(), str(e)


def _tzinfo(tz: str) -> tzinfo:
    if not isinstance(tz, str) or not tz.strip():
        raise ConfError("时区 tz 要是非空字符串")
    name = tz.strip()
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        if name == SESSION_DEFAULT_TZ:
            return _CN_TZ_FALLBACK
        raise ConfError(f"不认识的时区：{name}") from None
    except ValueError:
        raise ConfError(f"不认识的时区：{name}") from None


def _hhmm_to_min(val, label: str, *, allow_24: bool = False, src: str = "推送配置") -> tuple[str, int]:
    if not isinstance(val, str):
        raise ConfError(f"{src} 的 {label} 要是 HH:MM 字符串")
    s = val.strip()
    m = _HHMM_RE.fullmatch(s)
    if not m:
        raise ConfError(f"{src} 的 {label} 格式不对（应为 HH:MM）：{s!r}")
    hh, mm = int(m[1]), int(m[2])
    if allow_24 and hh == 24 and mm == 0:
        return "24:00", 1440
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise ConfError(f"{src} 的 {label} 超出范围：{s!r}")
    return f"{hh:02d}:{mm:02d}", hh * 60 + mm


def default_session() -> dict:
    """实验会话主动推送默认规则（默认关闭：projects 为空）。"""
    return {"projects": [], "tz": SESSION_DEFAULT_TZ, "cn_holidays": True, "windows": []}


def parse_session(val, src: str = "推送配置") -> dict | None:
    """校验并归一化 [session] 节；未提供返回 None（不写入配置文件，向后兼容）。"""
    if val is None:
        return None
    if not isinstance(val, dict):
        raise ConfError(f"{src} 的 [session] 要是一节")
    bad = set(val) - _SESSION_KEYS
    if bad:
        raise ConfError(f"{src} 的 [session] 包含未知键：{', '.join(sorted(bad))}")
    raw_projs = val.get("projects")
    if raw_projs is None:
        projects: list[str] = []
    elif not isinstance(raw_projs, list) or not all(isinstance(x, str) for x in raw_projs):
        raise ConfError(f"{src} 的 [session].projects 要是字符串列表")
    else:
        seen_p: list[str] = []
        for x in raw_projs:
            px = x.strip()
            if not px or len(px) > 64:
                raise ConfError(f"{src} 的 [session].projects 项不能为空且不超过 64 字符")
            if px not in seen_p:
                seen_p.append(px)
        projects = ["*"] if "*" in seen_p else seen_p
    tz_raw = val.get("tz", SESSION_DEFAULT_TZ)
    tz = SESSION_DEFAULT_TZ if tz_raw in (None, "") else str(tz_raw).strip()
    _tzinfo(tz)
    cn_hol = val.get("cn_holidays", True)
    if not isinstance(cn_hol, bool):
        raise ConfError(f"{src} 的 [session].cn_holidays 要是布尔值")
    raw_wins = val.get("windows")
    if raw_wins is None:
        windows: list[dict] = []
    elif not isinstance(raw_wins, list):
        raise ConfError(f"{src} 的 [session].windows 要是列表")
    elif len(raw_wins) > SESSION_MAX_WINDOWS:
        raise ConfError(f"{src} 的 [session].windows 最多配置 {SESSION_MAX_WINDOWS} 条时段")
    else:
        windows = []
        for idx, w in enumerate(raw_wins, 1):
            if not isinstance(w, dict):
                raise ConfError(f"{src} 的第 {idx} 条时段要是对象")
            wbad = set(w) - _WINDOW_KEYS
            if wbad:
                raise ConfError(f"{src} 的第 {idx} 条时段包含未知键：{', '.join(sorted(wbad))}")
            days = w.get("days")
            if not isinstance(days, list) or not days or not all(isinstance(x, int) and not isinstance(x, bool) and 1 <= x <= 7 for x in days):
                raise ConfError(f"{src} 的第 {idx} 条时段 days 要是 1–7 的非空整数列表")
            s_str, s_min = _hhmm_to_min(w.get("start"), f"第 {idx} 条时段 start", allow_24=False, src=src)
            e_str, e_min = _hhmm_to_min(w.get("end"), f"第 {idx} 条时段 end", allow_24=True, src=src)
            if s_min == e_min:
                raise ConfError(f"{src} 的第 {idx} 条时段起止时间不能相同（全天请填 00:00 到 24:00）")
            windows.append({"days": sorted(set(days)), "start": s_str, "end": e_str})
    return {"projects": projects, "tz": tz, "cn_holidays": cn_hol, "windows": windows}


def cn_day_kind(d: date, *, cn_holidays: bool, table: dict[int, dict[str, frozenset[str]]]) -> str:
    """判定某自然日的类型：holiday（法定节假日）/ workday_makeup（调休补班日）/ weekday / weekend。
    未启用节假日或年份超出表范围时平滑退化为普通星期。"""
    if cn_holidays and d.year in table:
        iso = d.isoformat()
        if iso in table[d.year]["holidays"]:
            return "holiday"
        if iso in table[d.year]["workdays"]:
            return "workday_makeup"
    return "weekday" if d.isoweekday() <= 5 else "weekend"


def _day_matches_window(day_kind: str, d: date, days: list[int]) -> bool:
    """日类型是否命中窗口的星期列表：调休补班日按工作日匹配（不命中纯周末窗口），法定节假日由上层全天放行。"""
    if day_kind == "holiday":
        return False
    if day_kind == "workday_makeup":
        return any(x <= 5 for x in days)
    return d.isoweekday() in days


def _holiday_status(year: int, table: dict[int, dict[str, frozenset[str]]], ov_years: set[int], err_msg: str | None) -> dict:
    years = sorted(table)
    covered = year in table
    warning = None
    if not covered:
        warning = f"{year} 年中国法定节假日表尚未配置，当前已平滑退化为普通星期判断（可在 ~/.config/labmon/cn_holidays.toml 补充）"
    elif err_msg:
        warning = f"本地节假日覆写表读取失败，已回退内置表：{err_msg}"
    return {
        "year": year,
        "covered": covered,
        "years": years,
        "max_year": years[-1] if years else None,
        "source": "override" if year in ov_years else ("builtin" if covered else "expired"),
        "expired": not covered,
        "warning": warning,
    }


def holiday_table_status(now: float | None = None, *, tz: str = SESSION_DEFAULT_TZ, holiday_file: Path | None = None) -> dict:
    """返回当前年份的中国法定节假日表覆盖状态，超期时给出温和退化提示。"""
    t = time.time() if now is None else now
    tzobj = _tzinfo(tz)
    y = datetime.fromtimestamp(t, tz=tzobj).year
    table, ov_years, err_msg = load_cn_holidays(holiday_file)
    return _holiday_status(y, table, ov_years, err_msg)


def _day_segments(d: date, windows: list[dict], *, cn_holidays: bool, table: dict[int, dict[str, frozenset[str]]]) -> list[tuple[int, int]]:
    """计算自然日 d 上所有允许推送的分钟区间 [start, end)（0..1440），跨午夜次日段按前一天日类型。"""
    dk = cn_day_kind(d, cn_holidays=cn_holidays, table=table)
    if dk == "holiday":
        return [(0, 1440)]
    prev_d = d - timedelta(days=1)
    prev_dk = cn_day_kind(prev_d, cn_holidays=cn_holidays, table=table)
    segs: list[tuple[int, int]] = []
    for w in windows:
        _, s_min = _hhmm_to_min(w["start"], "start")
        _, e_min = _hhmm_to_min(w["end"], "end", allow_24=True)
        if s_min < e_min:
            if _day_matches_window(dk, d, w["days"]):
                segs.append((s_min, e_min))
        else:
            if _day_matches_window(dk, d, w["days"]):
                segs.append((s_min, 1440))
            if e_min > 0 and _day_matches_window(prev_dk, prev_d, w["days"]):
                segs.append((0, e_min))
    return sorted(segs)


def _next_window(dt: datetime, windows: list[dict], *, cn_holidays: bool, table: dict[int, dict[str, frozenset[str]]]) -> tuple[float | None, str | None]:
    """从 dt 之后向前扫描最多 14 天，找到最早的下一个允许窗口起始时刻。"""
    cur_min = dt.hour * 60 + dt.minute
    base_d = dt.date()
    for offset in range(0, 15):
        d = base_d + timedelta(days=offset)
        segs = _day_segments(d, windows, cn_holidays=cn_holidays, table=table)
        cands = [s for s, e in segs if (s > cur_min if offset == 0 else True) and s < e and s < 1440]
        if cands:
            m = min(cands)
            nxt = datetime(d.year, d.month, d.day, m // 60, m % 60, tzinfo=dt.tzinfo)
            if offset == 0:
                label = f"今日 {m // 60:02d}:{m % 60:02d}"
            elif offset == 1:
                label = f"明日 {m // 60:02d}:{m % 60:02d}"
            else:
                label = f"{d.month:02d}-{d.day:02d} {m // 60:02d}:{m % 60:02d}"
            return nxt.timestamp(), label
    return None, None


def allow_session(conf: dict | None, project: str | None = None, now: float | None = None, *, holiday_file: Path | None = None) -> dict:
    """实验会话主动推送唯一判定函数（#370）：统一处理通道、session_action 类别、项目白名单、跨午夜时段与中国法定节假日/调休。
    project=None 时仅校验全局开关与当前时段（供 push_view 实时状态条复用）。"""
    t = time.time() if now is None else now
    sess = conf.get("session") if (conf and conf.get("session") is not None) else default_session()
    tz = sess.get("tz") or SESSION_DEFAULT_TZ
    tzobj = _tzinfo(tz)
    dt = datetime.fromtimestamp(t, tz=tzobj)
    table, ov_years, err_msg = load_cn_holidays(holiday_file)
    hol_status = _holiday_status(dt.year, table, ov_years, err_msg)
    cn_hol = bool(sess.get("cn_holidays", True))
    day_kind = cn_day_kind(dt.date(), cn_holidays=cn_hol, table=table)

    def _res(allowed: bool, code: str, reason: str, nxt: float | None = None, nxt_text: str | None = None) -> dict:
        return {
            "allowed": allowed,
            "code": code,
            "reason": reason,
            "next_window": nxt,
            "next_window_text": nxt_text,
            "day_kind": day_kind,
            "holiday_status": hol_status,
        }

    if not conf:
        return _res(False, NO_PUSH_CODE, NO_PUSH_REASON)
    if not enabled(conf, "session_action"):
        return _res(False, "muted", "已关闭「实验会话请求操作」推送类别")
    projs = sess.get("projects") or []
    if not projs:
        return _res(False, "disabled", "实验会话主动推送默认关闭（可在「我的账号 → 推送」开启）")
    if project is not None and "*" not in projs and project not in projs:
        return _res(False, "project_not_allowed", f"项目 {project} 不在实验会话推送白名单中")
    if day_kind == "holiday":
        return _res(True, "ok", "今日为中国法定节假日（全天允许）")
    windows = sess.get("windows") or []
    cur_min = dt.hour * 60 + dt.minute
    segs = _day_segments(dt.date(), windows, cn_holidays=cn_hol, table=table)
    if any(s <= cur_min < e for s, e in segs):
        return _res(True, "ok", "命中当前允许推送时段")
    nxt, nxt_text = _next_window(dt, windows, cn_holidays=cn_hol, table=table)
    if not windows and not cn_hol:
        return _res(False, "outside_window", "未配置任何允许推送时段")
    return _res(False, "outside_window", "当前不在允许推送时段内" + (f"（下次窗口：{nxt_text}）" if nxt_text else ""), nxt, nxt_text)


def event_cats(*, admin: bool = False) -> list[dict]:
    """返回可选推送类别元数据（普通用户只看与自己有关的类别，管理员额外见组内运维与服务类）。"""
    return [{"id": cid, "label": label, "desc": desc} for cid, label, desc, adm in EVENT_CATS if admin or not adm]


def all_cats_meta() -> list[dict]:
    """返回全部已登记推送类别元数据（含可静音类别与 test 特殊类别），供 collect._py_consts 一次性注入前端 common.js（#812）。"""
    return [
        {"id": cid, "label": label, "desc": desc, "admin": adm, "configurable": cid in EVENT_CAT_IDS}
        for cid, label, desc, adm in ALL_CATS
    ]


def require_cat(cat: str | None, *, allow_extra: bool = False) -> str:
    """强制校验推送类别合法性（唯一实现，#812）：禁止漏传、空串或未登记的野字符串逃逸类别开关。"""
    valid = ALL_CAT_IDS if allow_extra else EVENT_CAT_IDS
    if not isinstance(cat, str) or cat not in valid:
        allow_say = "、".join(c[0] for c in (ALL_CATS if allow_extra else EVENT_CATS))
        raise ValueError(f"推送类别无效（须为 {allow_say}）：{cat!r}")
    return cat


def parse_mute(val, src: str = "推送配置") -> list[str]:
    """校验并归一化静音类别列表：缺省为空（全部开启）；未知类别或非列表抛 ConfError。"""
    if val is None:
        return []
    if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
        raise ConfError(f"{src} 的 mute 要是字符串列表")
    bad = [x for x in val if x not in EVENT_CAT_IDS]
    if bad:
        raise ConfError(f"{src} 的 mute 包含未知类别：{', '.join(bad)}")
    picked = set(val)
    return [cid for cid, *_ in EVENT_CATS if cid in picked]


def enabled(conf: dict | None, cat: str) -> bool:
    """这份推送配置是否接收 cat 类别的事件：先强制校验 cat 合法性；test 不受 mute 影响；其余按 mute 列表过滤。"""
    require_cat(cat, allow_extra=True)
    if not conf:
        return False
    if cat not in EVENT_CAT_IDS:
        return True
    return cat not in (conf.get("mute") or ())


class ConfError(ValueError):
    """notify.toml 写错、读不了。"""


def load(path: Path) -> dict | None:
    """读推送配置：没有文件、没写 push 返回 None（只弹窗）；写错抛 ConfError。调用方每次发都重读，改了不用重启。
    返回 {push, server, key, encrypt_key}（bark）或 {push, server, topic, token}（ntfy）。"""
    try:
        with open(path, "rb") as f:
            d = tomllib.load(f)
    except FileNotFoundError:
        return None
    except (OSError, tomllib.TOMLDecodeError) as e:
        raise ConfError(f"{path} 读不了：{e}") from None
    return parse(d, str(path))


def normalize_bark_key(raw: str, server: str, src: str = "推送配置") -> str:
    """校验并规范化 Bark 设备 key（#811，唯一实现）：
    - 若误贴完整 http(s):// 链接：仅当协议、主机与路径前缀匹配当前生效 server 时自动提取首段路径作为设备 key，
      绝不静默提取其他服务器地址（兼容管理员配置的自建 server 且不误伤）；
    - 若包含 /、?、# 或空白（如漏协议的域名链接或 key/正文），明确报错引导只填域名后的设备 key。"""
    val = raw.strip()
    if re.match(r"https?://", val, re.IGNORECASE):
        u = urllib.parse.urlsplit(val)
        srv_norm = server.strip().rstrip("/")
        su = urllib.parse.urlsplit(srv_norm)
        srv_prefix = su.path.rstrip("/")
        same_host = u.scheme.lower() == su.scheme.lower() and u.netloc.lower() == su.netloc.lower()
        same_prefix = (not srv_prefix) or u.path == srv_prefix or u.path.startswith(srv_prefix + "/")
        if not (same_host and same_prefix):
            raise ConfError(
                f"{src} 的 [bark] key 贴入了其他服务器地址（当前生效地址为 {srv_norm}）；"
                "请只填域名后的设备 key，或先由管理员配置对应自建 server"
            )
        rest = u.path[len(srv_prefix):].lstrip("/")
        seg = urllib.parse.unquote(rest.split("/", 1)[0]).strip() if rest else ""
        if not seg:
            raise ConfError(f"{src} 的 [bark] 链接中缺少设备 key，请只填写域名后的随机字符段")
        if seg.lower() == "push":
            raise ConfError(f"{src} 的 [bark] 不能填 /push 接口路径，请填写域名后的设备 key")
        if re.search(r"[\s/?#]", seg):
            raise ConfError(f"{src} 的 [bark] 链接中的设备 key 格式无效，请只填写域名后的随机字符段")
        return seg
    if re.search(r"[\s/?#]", val):
        raise ConfError(
            f"{src} 的 [bark] key 不能包含 /、?、# 或空白；请只填写 Bark 链接域名后的设备 key（如 AbCdEf123456）"
        )
    return val


def parse(d: dict, src: str = "推送配置") -> dict | None:
    """一份推送配置（notify.toml 解析出的表，或页面上填的同形的表，#167）的校验：写法同 load；src 是报错里说的来源。"""
    kind = d.get("push")
    if kind is None or kind == "":
        return None
    if not isinstance(kind, str) or kind not in KINDS:
        raise ConfError(f"{src} 的 push 只能是 {' 或 '.join(KINDS)}")
    sec = d.get(kind) or {}
    if not isinstance(sec, dict):
        raise ConfError(f"{src} 的 [{kind}] 要是一节")
    need = "key" if kind == "bark" else "topic"
    if not isinstance(sec.get(need), str) or not sec[need].strip():
        raise ConfError(f"{src} 的 [{kind}] 缺 {need}")
    srv = sec.get("server")
    if srv is not None and (not isinstance(srv, str) or not re.fullmatch(r"https?://[^\s/?#]+(/[^\s?#]*)?", srv.strip())):
        raise ConfError(f"{src} 的 [{kind}] server 要是 http(s):// 开头的地址")
    srv_norm = str(srv or _SERVERS[kind]).strip().rstrip("/")
    need_val = normalize_bark_key(sec[need], srv_norm, src) if kind == "bark" else sec[need].strip()
    out = {"push": kind, "server": srv_norm, need: need_val}
    if kind == "bark":
        ek = sec.get("encrypt_key") or None
        if ek is not None and (not isinstance(ek, str) or len(ek.encode()) not in _CIPHERS):
            raise ConfError(f"{src} 的 [bark] encrypt_key 要 16、24 或 32 位（对应 AES-128、192、256），与 Bark App 里填的一样")
        out["encrypt_key"] = ek
    else:
        tok = sec.get("token") or None
        if tok is not None and not isinstance(tok, str):
            raise ConfError(f"{src} 的 [ntfy] token 要是字符串")
        out["token"] = tok
    out["mute"] = parse_mute(d.get("mute"), src)
    if "session" in d and d.get("session") is not None:
        out["session"] = parse_session(d.get("session"), src)
    return out


def dump(conf: dict) -> str:
    """parse 的结果写回成 notify.toml 的写法（页面上填的存成每人一份，#167）；字符串照 JSON 转义写（TOML 的基本字符串认同样的转义）。"""
    mute = parse_mute(conf.get("mute"), "推送配置")
    head = f"push = {json.dumps(conf['push'])}\n" + (f"mute = {json.dumps(mute, ensure_ascii=False)}\n" if mute else "")
    sec = {k: v for k, v in conf.items() if k not in ("push", "personal", "mute", "session") and v}
    body = f"{head}\n[{conf['push']}]\n" + "".join(f"{k} = {json.dumps(v, ensure_ascii=False)}\n" for k, v in sec.items())
    if conf.get("session") is not None:
        sess = parse_session(conf["session"], "推送配置")
        body += (f"\n[session]\n"
                 f"projects = {json.dumps(sess['projects'], ensure_ascii=False)}\n"
                 f"tz = {json.dumps(sess['tz'], ensure_ascii=False)}\n"
                 f"cn_holidays = {'true' if sess['cn_holidays'] else 'false'}\n")
        for w in sess["windows"]:
            body += (f"\n[[session.windows]]\n"
                     f"days = {json.dumps(w['days'])}\n"
                     f"start = {json.dumps(w['start'])}\n"
                     f"end = {json.dumps(w['end'])}\n")
    return body


def identity(conf: dict) -> tuple:
    """推送目标的去重键，配置端点不同则各推一次。"""
    key = "key" if conf["push"] == "bark" else "topic"
    return conf["push"], conf["server"], conf[key]


def target(conf: dict) -> str:
    """推到哪（命令行打印用，密钥打码）。"""
    if conf["push"] == "bark":
        k = conf["key"]
        return f"Bark {conf['server']}，设备 key {k[:3]}…{k[-2:] if len(k) > 6 else ''}" + ("，推送加密" if conf.get("encrypt_key") else "，未加密")
    return f"ntfy {conf['server']}，主题 {conf['topic'][:3]}…" + ("，带访问令牌" if conf.get("token") else "")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def personal(conf: dict, trusted: Iterable[str] | None = None) -> dict:
    """个人推送只能推给官方服务或宿主机管理员配置中声明的同渠道端点。"""
    kind = conf["push"]
    allowed = {_SERVERS[kind]}
    if trusted:
        allowed.update(s.strip().rstrip("/") for s in trusted if isinstance(s, str) and s.strip())
    if conf["server"] not in allowed:
        raise ConfError("个人推送只能使用该渠道的官方地址或管理员配置的地址")
    return {**conf, "personal": True}


def _json_len(s: str) -> int:
    return len(json.dumps(s, ensure_ascii=False).encode(errors="replace")) - 2


def body(msg) -> str:
    """推出去的正文（#702，唯一实现）：去掉首尾空白，空的回空串（不发）；转成 JSON 超过 BODY_MAX 字节的截短，末尾注明 MORE。截过的再过一遍不变。"""
    s = msg.strip() if isinstance(msg, str) else ""
    if _json_len(s) <= BODY_MAX:
        return s
    room, n, cut = BODY_MAX - _json_len(MORE), 0, 0
    for cut, ch in enumerate(s):
        n += _json_len(ch)
        if n > room:
            break
    return s[:cut].rstrip() + MORE


def split_notice(msg: str, default_title: str = "labmon") -> tuple[str, str]:
    """把一条通知拆成 (锁屏标题, 正文)（#808，唯一实现）：
    仅按首个中文全角冒号「：」拆分（不拆 ASCII 冒号，避免误切时刻与 URL）；
    前半段单行且长度在 1..TITLE_MAX、后半段非空时作为标题与正文，否则回退 (default_title, 正文)。"""
    s = body(msg)
    if not s:
        return default_title, ""
    if "：" in s:
        head, _, tail = s.partition("：")
        head, tail = head.strip(), tail.strip()
        if 1 <= len(head) <= TITLE_MAX and "\n" not in head and tail:
            return head, tail
    return default_title, s


def one(conf: dict, msg: str, title: str = "labmon") -> None:
    """推一条（同步，超时 TIMEOUT_S）；正文经 body 处理，空的抛 ValueError、不发。
    失败抛 OSError、ValueError 或 subprocess.SubprocessError，由调用方记下（err 给一句短的）。"""
    msg = body(msg)
    if not msg:
        raise ValueError("正文是空的，没推")
    if conf["push"] == "bark":
        fields = {"title": title, "body": msg, "group": "labmon"}
        if conf.get("encrypt_key"):           # 推送加密：参数 JSON 用 AES-CBC 加密、base64，以表单 ciphertext + iv 发到 /<设备 key>（Bark 文档）
            iv = secrets.token_hex(8)         # 16 位，每条随机，随请求带上
            ct = _aes_cbc(conf["encrypt_key"], iv, json.dumps(fields, ensure_ascii=False).encode())
            req = urllib.request.Request(f"{conf['server']}/{urllib.parse.quote(conf['key'], safe='')}",
                                         urllib.parse.urlencode({"ciphertext": ct, "iv": iv, "title": "labmon", "body": SEALED}).encode(),
                                         {"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
        else:
            req = urllib.request.Request(f"{conf['server']}/push", json.dumps({"device_key": conf["key"], **fields}, ensure_ascii=False).encode(),
                                         {"Content-Type": "application/json; charset=utf-8"}, method="POST")
    else:
        hd = {"Content-Type": "application/json; charset=utf-8"} | ({"Authorization": f"Bearer {conf['token']}"} if conf.get("token") else {})
        req = urllib.request.Request(f"{conf['server']}/", json.dumps({"topic": conf["topic"], "title": title, "message": msg}, ensure_ascii=False).encode(),
                                     hd, method="POST")
    open_url = urllib.request.build_opener(_NoRedirect).open if conf.get("personal") else urllib.request.urlopen
    with open_url(req, timeout=TIMEOUT_S) as r:
        reply = r.read()
    if conf["push"] == "bark":                # Bark 出错时 HTTP 也可能是 200，看回话里的 code
        try:
            code, why = (lambda j: (j.get("code"), j.get("message")))(json.loads(reply))
        except (ValueError, AttributeError):
            return
        if code not in (None, 200):
            if conf.get("personal"):
                raise ValueError("Bark 拒绝了这条推送，请核对设备密钥")
            raise ValueError(f"Bark 回 {code}：{why}")


ERRORS = (OSError, ValueError, subprocess.SubprocessError)       # one() 会抛的


def err(e: Exception) -> str:
    """推送失败的一句短话（日志、命令行用；不带密钥）。"""
    return (f"HTTP {e.code}" if isinstance(e, urllib.error.HTTPError) else str(getattr(e, "reason", None) or e))[:200]


def personal_error(e: Exception) -> str:
    """个人推送的错误只回状态或固定提示，避免远端回显推送密钥。"""
    if isinstance(e, urllib.error.HTTPError):
        return f"HTTP {e.code}"
    return "推送服务未接收，请核对配置"


def _aes_cbc(key: str, iv: str, data: bytes) -> str:
    """AES-CBC 加密后 base64（PKCS#7 填充）。标准库没有 AES，用系统的 openssl（macOS、Ubuntu 自带）。"""
    kb = key.encode()
    r = subprocess.run(["openssl", "enc", f"-{_CIPHERS[len(kb)]}", "-K", kb.hex(), "-iv", iv.encode().hex(), "-base64", "-A"],
                       input=data, capture_output=True, timeout=10)
    if r.returncode:
        raise ValueError(f"openssl 加密失败：{r.stderr.decode(errors='replace').strip()[:200]}")
    return r.stdout.decode().strip()

"""把 serve 交给系统的服务管理托管：登录（Linux 上开机，靠 linger）后自启、挂了自动拉起，不依赖任何终端或会话。
macOS 用 launchd（~/Library/LaunchAgents/com.labmon.serve.plist），Linux 用 systemd 用户单元（~/.config/systemd/user/labmon.service，#164）；
服务参数（端口、公网端口、采集间隔）就存在这份托管配置里，命令一样。项目不写在服务参数里：看板服务按登记加载
（labmon project push 登记、archive 收起，projects.py，#161）。

    labmon service install [--port 8765] [--public-port P] [--interval 秒]
                                                                  装上（或改参数后重装）服务并重启；--public-port 另起公网入口（只绑 127.0.0.1，给隧道接；写 0 去掉），
                                                                  --interval 改采集间隔，都不写则保持原样
    labmon service status                                         服务状态、项目与访问地址
    labmon service restart                                        重启服务（升级 labmon 代码后用）
    labmon service stop                                           停掉服务并删除托管配置

一台机器一个服务，多个项目共用（各有自己的 /p/<id>/）。日志（LOG）在 macOS 上是 ~/Library/Logs/labmon.log，Linux 上是 <状态根>/labmon.log，
超过 1 MB 挪成 labmon.log.1（只留一份旧的）。
系统通知也在这里（notify）：macOS 弹窗；在网页「我的账号 → 推送」配了个人推送（~/.config/labmon/notify.d/<账号>.toml）的同时推到手机（Bark 或 ntfy，#159、#167、#405，docs/workbench.md「系统通知与推送」）。
"""
from __future__ import annotations

try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]
import json
import os
import plistlib
import shlex
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

from . import push as P
from .config import PORT, ConfigError, fmt_time, server
from .state import state_root, write_atomic

MANAGER = "launchd" if sys.platform == "darwin" else "systemd"    # 谁托管看板服务（测试打桩）
LABEL = "com.labmon.serve"
PLIST = Path(f"~/Library/LaunchAgents/{LABEL}.plist").expanduser()
UNIT = "labmon.service"
UNIT_FILE = Path(f"~/.config/systemd/user/{UNIT}").expanduser()
LOG = Path("~/Library/Logs/labmon.log").expanduser() if MANAGER == "launchd" else state_root() / "labmon.log"
LOG_MAX = 1 << 20
_ROT = [0.0]


def log(msg: str) -> None:
    """服务日志的一行（带时刻；launchd 把 stdout 接在 labmon.log 上）：看板服务、借用与续租给 worker 下指令的回话都经它。"""
    if time.time() - _ROT[0] > 3600:                 # 一小时看一次日志要不要轮转
        _ROT[0] = time.time()
        rotate_log()
    print(f"[labmon] {fmt_time(time.time(), sec=True)} {msg}", flush=True)


def rotate_log() -> None:
    """日志超过 LOG_MAX 就复制成 labmon.log.1、原文件清空接着写。launchd 把 stdout、stderr 接在这个文件上，
    先给它们加上追加方式，清空后才会从头写，不留一段空洞。"""
    try:
        if LOG.stat().st_size <= LOG_MAX:
            return
        for fd in (1, 2):
            fcntl.fcntl(fd, fcntl.F_SETFL, fcntl.fcntl(fd, fcntl.F_GETFL) | os.O_APPEND)
        shutil.copyfile(LOG, LOG.with_name(LOG.name + ".1"))
        os.truncate(LOG, 0)
    except OSError:
        pass


def notify(msgs: list[str], force: bool = False, to: list[str] | None = None, *, cat: str) -> threading.Thread | None:
    """系统通知：只收给用户看的文字（掉线与恢复、租期、预备续租、借用、共享盘、平台操作结果；只给实验会话的项目告警与 wake 不进来，#142）。
    to 为空是给管理员的（现有的提醒都是）：macOS 上弹窗，推给已配置个人推送的管理员（#167、#405，同一个目标只推一次）；
    to 给了几个账号（#167：主机掉线恢复给能用它的人、普通用户项目的告警给主人），只推到他们各自在「我的账号」填的，不弹窗。
    cat 为必填推送事件类别（push.EVENT_CATS，#352/#812）：入口最前强制校验，禁止漏传或野字符串逃逸类别开关；
    按各配置的 mute 偏好过滤，关闭的类别静音跳过并写入轻量推送审计（30 天保留）；显式指定收件人（to 非空）但该账号未配置推送通道时
    同样写入 suppressed/no_push 审计（to 为空广播管理员时跳过未配通道者以免刷屏）；测试推送另经独立入口（category=test）不受静音影响。
    推送另起一个线程逐条推，不等它：失败只记服务日志与推送审计、不重试，不挡采集。返回推送线程（没推就是 None）。
    设了 LABMON_NO_NOTIFY（测试）就什么都不做（仅保留入口 cat 校验），配置也不读。
    这台看板服务是备用（服务租约，#163）时不发：主那台照样发，两台都发就重了；force 是租约自己的那条（“这台成了备用”）。
    正文经 push.body：空的、纯空白的不弹也不推，记一行类别与调用位置；太长的截短（#702）。推成功、失败各记一行（类别、账号、正文开头）。"""
    cat = P.require_cat(cat)
    if not msgs:
        return None
    from . import lease                                 # lease 在 decide 里延迟 import 本模块，这里同样延迟
    if not force and not lease.primary():
        return None
    if os.environ.get("LABMON_NO_NOTIFY"):
        return None
    cleaned = [P.body(m) for m in msgs]
    blank = sum(1 for b in cleaned if not b)
    if blank:
        f = sys._getframe(1)
        log(f"空推送没发（{cat}，{blank} 条，来自 {Path(f.f_code.co_filename).name}:{f.f_lineno}）")
    msgs = list(dict.fromkeys(b for b in cleaned if b))
    if not msgs:
        return None
    from . import users                                 # users 经 projects 间接 import 了 lease 等，延迟 import
    if to is None:
        _popup(msgs)
        names = users.admins()
    else:
        names = list(to)
    confs = []
    seen_names: set[str] = set()
    for raw_n in names:
        if not isinstance(raw_n, str) or not raw_n.strip():
            continue
        low = raw_n.strip().lower()
        if low in seen_names:
            continue
        seen_names.add(low)
        acc = users.account(raw_n)
        canon = acc["name"] if acc else low
        try:
            confs.append((canon, user_push(canon)))
        except ConfigError as e:
            log(f"推送没发给 {canon}：{e}")
            for m in msgs:
                title, content = P.split_notice(m)
                _audit_notify(canon, cat, result="failed", code="bad_config", reason=str(e), title=title, text=content)
    by_key: dict[tuple, tuple[list[str], dict]] = {}
    for n, c in confs:
        if not c:
            if to is not None:
                for m in msgs:
                    title, content = P.split_notice(m)
                    _audit_notify(n, cat, result="suppressed", code=P.NO_PUSH_CODE, reason=P.NO_PUSH_REASON,
                                  title=title, text=content)
            continue
        if not P.enabled(c, cat):
            why = f"已关闭「{P.CAT_LABELS[cat]}」推送类别"
            for m in msgs:
                title, content = P.split_notice(m)
                _audit_notify(n, cat, result="suppressed", channel=c["push"], code="muted", reason=why, title=title, text=content)
            continue
        k = P.identity(c)
        if k not in by_key:
            by_key[k] = ([n], c)
        else:
            by_key[k][0].append(n)
    uniq = [(ns[0] if len(ns) == 1 else tuple(ns), c) for ns, c in by_key.values()]
    if not uniq:
        return None
    th = threading.Thread(target=_push_all, args=(uniq, msgs, cat), name="labmon-push")   # 不设 daemon：命令行进程等它推完再退出
    th.start()
    return th


def _popup(msgs: list[str]) -> None:
    """弹 macOS 系统通知（不在 macOS 上什么都不做）。"""
    if os.uname().sysname != "Darwin":
        return
    for m in msgs:
        title, content = P.split_notice(m)
        script = (f"display notification {json.dumps(content, ensure_ascii=False)} "
                  f"with title {json.dumps(title, ensure_ascii=False)} sound name \"Glass\"")
        subprocess.run(["osascript", "-e", script], capture_output=True, timeout=10)


# ---------------- 推到手机（#159、#167、#405；推送本身在 push.py，TX 的看门狗共用） ----------------
def _notify_root() -> Path:
    """推送与本地节假日配置根目录（缺省 ~/.config/labmon）：优先读 LABMON_NOTIFY_DIR，
    兼容历史测试夹具设置的 LABMON_NOTIFY_CONF（取其父目录）。"""
    if d := os.environ.get("LABMON_NOTIFY_DIR"):
        return Path(d).expanduser()
    if p := os.environ.get("LABMON_NOTIFY_CONF"):
        return Path(p).expanduser().parent
    return Path("~/.config/labmon").expanduser()


def cn_holidays_file() -> Path:
    """可选本地中国法定节假日覆写表（~/.config/labmon/cn_holidays.toml，#370）；测试通过 LABMON_CN_HOLIDAYS / LABMON_NOTIFY_DIR / LABMON_NOTIFY_CONF 隔离。"""
    if p := os.environ.get("LABMON_CN_HOLIDAYS"):
        return Path(p).expanduser()
    return _notify_root() / "cn_holidays.toml"


def _audit_notify(to_user: str, category: str, *, result: str, channel: str | None = None,
                  code: str | None = None, reason: str | None = None, error: str | None = None,
                  title: str | None = None, text: str = "", project: str | None = None) -> None:
    """安全写入轻量推送审计记录（#812）：DB 异常仅记服务日志，绝不阻断推送投递。"""
    from . import records as RC
    try:
        RC.log_notify(to_user, category, result=result, channel=channel, code=code,
                      reason=reason, error=error, title=title, text=text, project=project)
    except (OSError, sqlite3.Error) as e:
        log(f"推送审计入库失败（{category}，{to_user}）：{e}")


def _push_all(targets: list[tuple[str | tuple[str, ...], dict]], msgs: list[str], cat: str) -> None:
    """推送线程：逐个唯一端点（单账号或共用端点的账号元组, 配置）逐条推，不重试；
    同一端点只发一次网络请求，但为该端点对应的每个接收账号分别写入轻量推送审计（成功、静音跳过与失败均留痕，不带密钥，#702/#812）。"""
    cat = P.require_cat(cat)
    for names_raw, conf in targets:
        names = (names_raw,) if isinstance(names_raw, str) else tuple(names_raw)
        who_say = "/".join(names)
        ch = conf.get("push")
        for m in msgs:
            title, content = P.split_notice(m)
            what = f"{P.KINDS[ch]}，{cat}，{who_say}"
            if not P.enabled(conf, cat):
                why = f"已关闭「{P.CAT_LABELS[cat]}」推送类别"
                log(f"推送静音跳过（{what}）：{m[:40]}")
                for nm in names:
                    _audit_notify(nm, cat, result="suppressed", channel=ch, code="muted", reason=why, title=title, text=content)
                continue
            try:
                P.one(conf, content, title=title)
            except P.ERRORS as e:
                error = P.personal_error(e) if conf.get("personal") else P.err(e)
                log(f"推送失败（{what}）：{error}；消息：{m[:80]}")
                perr = P.personal_error(e)
                for nm in names:
                    _audit_notify(nm, cat, result="failed", channel=ch, code="send_failed",
                                  error=perr, title=title, text=content)
            else:
                log(f"推送了（{what}）：{m[:40]}")
                for nm in names:
                    _audit_notify(nm, cat, result="sent", channel=ch, code="ok", title=title, text=content)


# 每人自己的推送（#167、#405）：「我的账号」里填，存在 ~/.config/labmon/notify.d/<账号>.toml（600，不进仓库与备份）
def user_push_file(name: str) -> Path:
    return _notify_root() / "notify.d" / f"{name.lower()}.toml"


def _trusted_servers(kind: str) -> set[str]:
    """宿主机上各管理员配置文件中声明的同渠道自建地址白名单（防网页 API 触发 SSRF）。"""
    from . import users
    out: set[str] = set()
    for admin in users.admins():
        try:
            c = P.load(user_push_file(admin))
        except P.ConfError:
            continue
        if c and c["push"] == kind:
            out.add(c["server"])
    return out


def user_push(name: str) -> dict | None:
    """这人填的推送（push.load）：没填返回 None；写坏了抛 ConfigError。"""
    try:
        c = P.load(user_push_file(name))
        return _personal_push(c) if c else None
    except P.ConfError as e:
        raise ConfigError(str(e)) from None


def _personal_push(conf: dict) -> dict:
    return P.personal(conf, _trusted_servers(conf["push"]))


def push_view(name: str, *, admin: bool = False, now: float | None = None, include_quota: bool = True) -> dict:
    """「我的账号」的推送一节：{set 填了没有, target 打码的目标（push.target）, kind, server, encrypted / token 有没有,
    mute 静音类别, cats 可选类别, session 实验会话主动推送规则, session_status 实时命中状态与节假日表状态,
    session_quota 24h 会话推送已用量与上限（include_quota=True 时）, error 写坏了的原因}；密钥不出。"""
    cats = P.event_cats(admin=admin)
    hfile = cn_holidays_file()
    quota = None
    if include_quota:
        from . import records as RC
        quota = RC.session_notify_usage(name, admin=admin, now=now)
    extra = {"session_quota": quota} if quota is not None else {}
    try:
        c = user_push(name)
    except ConfigError as e:
        st = P.allow_session(None, None, now=now, holiday_file=hfile)
        return {"set": False, "mute": [], "cats": cats, "session": P.default_session(), "session_status": st, "error": str(e), **extra}
    if not c:
        st = P.allow_session(None, None, now=now, holiday_file=hfile)
        return {"set": False, "mute": [], "cats": cats, "session": P.default_session(), "session_status": st, **extra}
    sess = c.get("session") if c.get("session") is not None else P.default_session()
    st = P.allow_session(c, None, now=now, holiday_file=hfile)
    return {"set": True, "target": P.target(c), "kind": c["push"], "server": c["server"],
            "encrypted": bool(c.get("encrypt_key")), "token": bool(c.get("token")),
            "mute": list(c.get("mute") or []), "cats": cats,
            "session": sess, "session_status": st, **extra}


def set_user_push(name: str, form: dict | None) -> str:
    """存、删这人的推送（POST /api/push）。form 同 notify.toml 解析出的表（{push, bark: {key, server?, encrypt_key?}, mute?, session?} 或 {push, ntfy: {topic, server?, token?}, mute?, session?}）；
    为空或显式传 push 为空是删掉；不含 push 仅含 mute / session、或同渠道带 keep_credentials=True 时保留已保存的密钥原文与自建 server，只更新对应字段；
    clear_secret=True 时清除已保存的 encrypt_key / token；更换通道或密钥未显式传 mute / session 时自动保留原有偏好，避免误清空。先照 push.parse 校验，不过抛 ConfigError、不写。"""
    f = user_push_file(name)
    if not form or ("push" in form and form.get("push") in (None, "")):
        f.unlink(missing_ok=True)
        return "删掉了你的推送：看板不再推给你"
    if "push" not in form and ("mute" in form or "session" in form):
        cur = user_push(name)
        if not cur:
            raise ConfigError("还没填推送：先填写推送方式与密钥")
        c = dict(cur)
        try:
            if "mute" in form:
                c["mute"] = P.parse_mute(form.get("mute"), "推送")
            if "session" in form:
                if form.get("session") is None:
                    c.pop("session", None)
                else:
                    c["session"] = P.parse_session(form.get("session"), "推送")
        except P.ConfError as e:
            raise ConfigError(str(e)) from None
        f.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(f, P.dump(c), mode=0o600)
        if "session" in form and "mute" not in form:
            return "已保存实验会话主动推送规则"
        return "已更新推送类别偏好；点「测试推送」看手机收不收得到"
    try:
        prev_cur = user_push(name)
    except ConfigError:
        prev_cur = None
    merged = dict(form)
    if form.get("keep_credentials"):
        kind = form.get("push")
        if prev_cur and prev_cur.get("push") == kind:
            sec = dict(form.get(kind) or {}) if isinstance(form.get(kind), dict) else {}
            need = "key" if kind == "bark" else "topic"
            opt = "encrypt_key" if kind == "bark" else "token"
            if not (isinstance(sec.get(need), str) and sec[need].strip()):
                sec[need] = prev_cur[need]
            if not sec.get("server") and prev_cur.get("server"):
                sec["server"] = prev_cur["server"]
            if form.get("clear_secret"):
                sec.pop(opt, None)
            elif not sec.get(opt) and prev_cur.get(opt):
                sec[opt] = prev_cur[opt]
            merged[kind] = sec
    if "mute" not in form and prev_cur and prev_cur.get("mute"):
        merged["mute"] = list(prev_cur["mute"])
    if "session" not in form and prev_cur and prev_cur.get("session") is not None:
        merged["session"] = prev_cur["session"]
    try:
        c = _personal_push(P.parse(merged, "推送"))
    except P.ConfError as e:
        raise ConfigError(str(e)) from None
    f.parent.mkdir(parents=True, exist_ok=True)
    write_atomic(f, P.dump(c), mode=0o600)
    return f"存好了：推到 {P.target(c)}；点「测试推送」看手机收不收得到"


def send_session_push(who, project: str, message: str, *, title: str | None = None, now: float | None = None) -> dict:
    """POST /api/notify/send（#370）：实验会话主动推送唯一入口。
    仅主节点发送（lease.need）；普通用户项目推给项目主人，管理员项目推给触发者本人（不群发全体管理员）；
    经 push.allow_session 判定：策略拦截回 {rc:0, sent:False, suppressed:True, reason} 不耗配额；
    放行则经 records.reserve_session_notify 核 10 分钟冷却与 24h 30/100 条限流后同步发一条（不重试），全量记 session_notify 审计。"""
    from . import lease, records as RC, users as U
    lease.need("发送实验会话推送")
    owner = U.owner_of(project)
    owner_acc = U.account(owner) if owner else None
    if owner_acc and owner_acc.get("role") != "admin":
        target_user = owner_acc["name"]
        target_admin = False
    else:
        target_user = who.name
        target_admin = (U.account(who.name) or {}).get("role") == "admin"
    push_title = title or f"labmon · {project}"
    try:
        conf = user_push(target_user)
    except ConfigError as e:
        reason = f"接收账号的推送配置有误：{e}"
        RC.commit_session_notify(project, who.name, target_user, sent=False, suppressed=True,
                                 code="bad_config", reason=reason, title=push_title, text=message, now=now)
        return {"rc": 0, "sent": False, "suppressed": True, "code": "bad_config", "reason": reason,
                "to": target_user, "project": project, "out": f"[labmon] 已按规则拦截（未发送）：{reason}\n"}
    verdict = P.allow_session(conf, project, now=now, holiday_file=cn_holidays_file())
    ch = conf["push"] if isinstance(conf, dict) else None
    if not verdict["allowed"]:
        RC.commit_session_notify(project, who.name, target_user, sent=False, suppressed=True,
                                 code=verdict["code"], reason=verdict["reason"], channel=ch,
                                 title=push_title, text=message, now=now)
        return {"rc": 0, "sent": False, "suppressed": True, "code": verdict["code"], "reason": verdict["reason"],
                "next_window": verdict["next_window"], "next_window_text": verdict["next_window_text"],
                "to": target_user, "project": project,
                "out": f"[labmon] 已按规则拦截（未发送）：{verdict['reason']}\n"}
    if os.environ.get("LABMON_NO_NOTIFY"):
        raise ConfigError("看板设着 LABMON_NO_NOTIFY，推送都不发")
    try:
        tok = RC.reserve_session_notify(target_user, project, admin=target_admin, now=now)
    except RC.NotifyQuota as e:
        RC.commit_session_notify(project, who.name, target_user, sent=False, suppressed=True,
                                 code=e.code, reason=str(e), channel=ch,
                                 title=push_title, text=message, now=now)
        raise
    try:
        P.one(conf, message, title=push_title)
    except P.ERRORS as e:
        err_msg = P.personal_error(e)
        log(f"会话推送失败（{target_user} / {project}）：{err_msg}")
        RC.commit_session_notify(project, who.name, target_user, sent=False, suppressed=False,
                                 code="send_failed", error=err_msg, channel=ch,
                                 title=push_title, text=message, token=tok, now=now)
        return {"rc": 1, "sent": False, "suppressed": False, "code": "send_failed", "error": err_msg,
                "to": target_user, "project": project, "err": f"[labmon] 推送未发出：{err_msg}\n"}
    except BaseException:
        RC.release_session_notify(tok)
        raise
    log(f"会话推送了（{target_user} / {project}）：{P.body(message)[:40]}")
    RC.commit_session_notify(project, who.name, target_user, sent=True, suppressed=False,
                             code="ok", channel=ch, title=push_title, text=message, token=tok, now=now)
    return {"rc": 0, "sent": True, "suppressed": False, "code": "ok",
            "to": target_user, "project": project, "out": f"[labmon] 已推给 {target_user}（{project}）\n"}


def user_push_test(name: str) -> str:
    """POST /api/push/test：同步推一条试推给这人自己（不弹窗），按 category=test 记审计；没填、写错、推不出去抛 ConfigError。"""
    if os.environ.get("LABMON_NO_NOTIFY"):
        raise ConfigError("看板设着 LABMON_NO_NOTIFY，推送都不发")
    c = user_push(name)
    if not c:
        raise ConfigError("还没填推送：先在上面填好、保存")
    msg = f"手机推送已连通（{fmt_time(time.time(), sec=True)}）"
    try:
        P.one(c, msg, title="labmon 试推")
    except P.ERRORS as e:
        err_msg = P.personal_error(e)
        _audit_notify(name, "test", result="failed", channel=c["push"], code="send_failed",
                      error=err_msg, title="labmon 试推", text=msg)
        raise ConfigError(f"没发出去：{err_msg}") from None
    _audit_notify(name, "test", result="sent", channel=c["push"], code="ok",
                  title="labmon 试推", text=msg)
    return f"已推到 {P.target(c)}，看手机有没有收到"


def notify_test(text: str | None = None, user: str | None = None) -> int:
    """labmon notify test [--user 账号] [文字]：在看板服务主机上测试指定账号（缺省为唯一管理员）的个人推送配置（也弹窗）。
    0 发出去了，1 没配推送/账号不明确或没发出去，3 配置写错。"""
    if os.environ.get("LABMON_NO_NOTIFY"):
        print("[labmon] 设着 LABMON_NO_NOTIFY，弹窗与推送都不发")
        return 1
    target_user = (user or "").strip()
    if not target_user:
        from . import users
        admins = users.admins()
        if len(admins) == 1:
            target_user = admins[0]
        elif len(admins) > 1:
            print(f"[labmon] 看板有多个管理员（{', '.join(admins)}），请用 --user <账号> 指定要测试的账号")
            return 1
        else:
            print("[labmon] 尚未初始化管理员账号：请先完成看板初始化并在网页「我的账号 → 推送」配置，或用 --user <账号> 指定")
            return 1
    path = user_push_file(target_user)
    try:
        conf = user_push(target_user)
    except ConfigError as e:
        print(f"[labmon] {e}", file=sys.stderr)
        return 3
    if conf is None:
        print(f"[labmon] 账号 {target_user} 还没配推送：请在看板网页「我的账号 → 推送」配置并测试（文件：{path}）")
        legacy = _notify_root() / "notify.toml"
        if legacy.is_file():
            print(f"[labmon] 检测到旧的全局配置 {legacy}，可执行：mkdir -p {path.parent} && mv {legacy} {path} && chmod 600 {path}")
        return 1
    if path.stat().st_mode & 0o077:
        print(f"[labmon] {path} 别人也能读，里面有推送密钥：chmod 600 {path}")
    msg = text or f"labmon 试推：手机推送已连通（{fmt_time(time.time(), sec=True)}）"
    title, content = P.split_notice(msg)
    _popup([msg])
    print(f"[labmon] 推给 {target_user}（{P.target(conf)}）")
    try:
        P.one(conf, content, title=title)
    except P.ERRORS as e:
        _audit_notify(target_user, "test", result="failed", channel=conf["push"], code="send_failed",
                      error=P.personal_error(e), title=title, text=content)
        print(f"[labmon] 没发出去：{P.err(e)}", file=sys.stderr)
        return 1
    _audit_notify(target_user, "test", result="sent", channel=conf["push"], code="ok",
                  title=title, text=content)
    print("[labmon] 已发出，看手机有没有收到")
    return 0


def _entries(st: dict) -> str:
    """两个入口的地址（命令行打印）：内网入口按主机清单的 [server]（绑哪、有没有证书，#165），写错了照缺省写、serve 起不来时日志里有原因。"""
    try:
        conf = server()
    except ConfigError:
        conf = {"lan_bind": "127.0.0.1", "tls_cert": None}
    lan = f"{'https' if conf['tls_cert'] else 'http'}://{conf['lan_bind']}:{st['port']}/"
    return f"内网入口 {lan}" + (f"，公网入口 127.0.0.1:{st['public_port']}（给隧道接）" if st.get("public_port") else "")


def _domain() -> str:
    return f"gui/{os.getuid()}"


def installed() -> bool:
    """装了服务没有（托管配置在不在）。"""
    return (PLIST if MANAGER == "launchd" else UNIT_FILE).exists()


def _args() -> list[str]:
    """托管配置里存的命令行（plist 的 ProgramArguments、单元的 ExecStart=）；没装是空的。"""
    if not installed():
        return []
    if MANAGER == "launchd":
        return plistlib.loads(PLIST.read_bytes()).get("ProgramArguments", [])
    line = next((x for x in UNIT_FILE.read_text(encoding="utf-8").splitlines() if x.startswith("ExecStart=")), "ExecStart=")
    return [a.replace("%%", "%").replace("$$", "$") for a in shlex.split(line[len("ExecStart="):])]


def _read() -> dict:
    """读出现有服务的参数：port、public_port（公网入口，None 为没开）、interval（None 为按各项目配置）；
    legacy 是以前托管配置里的 -c（可删：#161 迁移用，部署后跑过一次 labmon service install 就没有了，连同 install 里迁移的几行一起删）。"""
    st = {"legacy": [], "port": PORT, "public_port": None, "interval": None}
    args = _args()
    for i, a in enumerate(args):
        if a == "-c":
            st["legacy"].append(args[i + 1])
        elif a == "--port":
            st["port"] = int(args[i + 1])
        elif a == "--interval":
            st["interval"] = int(args[i + 1])
        elif a == "--public-port":
            st["public_port"] = int(args[i + 1])
    return st


def _launchctl(*args: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True, check=check)


def _systemctl(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["systemctl", "--user", *args], capture_output=True, text=True)


def _sd_arg(a: str) -> str:
    """ExecStart= 里的一个参数：有空白的加双引号，% 与 $ 写两遍（systemd 的说明符与变量展开）。
    引号与反斜杠不支持（解释器路径、配置路径、数字里没有），遇到就停下说清楚。"""
    if any(c in a for c in "\"'\\"):
        raise SystemExit(f"[labmon] 参数里有引号或反斜杠，写不进 systemd 单元：{a}")
    a = a.replace("%", "%%").replace("$", "$$")
    return f'"{a}"' if not a or any(c.isspace() for c in a) else a


def unit_text(args: list[str]) -> str:
    """systemd 用户单元（#164）：挂了 30 秒后拉起（同 launchd 的 ThrottleInterval），输出追加到 LOG（append: 要 systemd ≥ 240）；
    开机自启靠 linger。停服务时 systemd 发 SIGTERM，serve 等这一轮采集做完、释放服务租约（#163，lease.release 最多 RELEASE_S 秒，
    远小于缺省 90 秒的 TimeoutStopSec）；不用 ExecStop：那时服务还在采集，释放后这一轮又续上。"""
    return ("[Unit]\nDescription=labmon 看板服务\nAfter=network-online.target\n\n[Service]\n"
            f"ExecStart={' '.join(map(_sd_arg, args))}\nWorkingDirectory={Path.home()}\n"
            "Environment=PYTHONUNBUFFERED=1\nEnvironment=PATH=/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin\n"
            f"Restart=always\nRestartSec=30\nStandardOutput=append:{LOG}\nStandardError=append:{LOG}\n\n"
            "[Install]\nWantedBy=default.target\n")


def linger_hint() -> str | None:
    """Linux：这个账号没开 linger（没人登录时用户的 systemd 不起，服务就不在）就先试着自己开；开不了返回给维护者做的那句。"""
    user = os.environ.get("USER") or str(os.getuid())
    try:
        r = subprocess.run(["loginctl", "show-user", user, "--property=Linger"], capture_output=True, text=True, timeout=10)
        if r.stdout.strip() == "Linger=yes":
            return None
        if subprocess.run(["loginctl", "enable-linger", user], capture_output=True, text=True, timeout=10).returncode == 0:
            return None
    except (OSError, subprocess.TimeoutExpired):
        pass
    return f"这个账号没开 linger：没人登录时服务起不来。请维护者跑一次 sudo loginctl enable-linger {user}"


def _write_and_restart(st: dict) -> None:
    args = [sys.executable, "-u", "-m", "labmon", "serve", "--port", str(st["port"])]
    if st.get("interval"):
        args += ["--interval", str(st["interval"])]
    if st.get("public_port"):
        args += ["--public-port", str(st["public_port"])]
    LOG.parent.mkdir(parents=True, exist_ok=True)
    if MANAGER == "systemd":
        UNIT_FILE.parent.mkdir(parents=True, exist_ok=True)
        UNIT_FILE.write_text(unit_text(args), encoding="utf-8")
        for step in (("daemon-reload",), ("enable", UNIT), ("restart", UNIT)):
            r = _systemctl(*step)
            if r.returncode:
                raise SystemExit(f"[labmon] systemctl --user {' '.join(step)} 失败：{r.stderr.strip()}（单元 {UNIT_FILE}）")
        if (hint := linger_hint()):
            print(f"[labmon] {hint}")
        return
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    PLIST.write_bytes(plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": args,
        "WorkingDirectory": str(Path.home()),
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 30,                       # 反复崩溃时至少隔 30 秒再拉起
        "StandardOutPath": str(LOG),
        "StandardErrorPath": str(LOG),
        "EnvironmentVariables": {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "PYTHONUNBUFFERED": "1"},
    }))
    _launchctl("bootout", f"{_domain()}/{LABEL}")
    # bootout 返回时旧进程可能还没退完，紧接着 bootstrap 会报 “5: Input/output error”，服务就停在未加载：稍等重试
    for i in range(10):
        r = _launchctl("bootstrap", _domain(), str(PLIST))
        if r.returncode == 0:
            return
        time.sleep(1 + i)
    raise SystemExit(f"[labmon] launchctl bootstrap 失败：{r.stderr.strip()}（服务未加载，"
                     f"可手动 launchctl bootstrap {_domain()} {PLIST}）")


def install(port: int | None, interval: int | None = None, public_port: int | None = None) -> int:
    """装上服务（或改端口、公网入口、采集间隔后重装）并重启。项目不在参数里：看板服务按登记加载（projects.py）。"""
    from .projects import Refused, adopt, project_ids
    st = _read()
    for c in st.pop("legacy"):                        # 可删（#161 迁移）：以前托管配置里 -c 的项目先登记进来，再去掉 -c，免得重装后一个项目都没有
        try:
            note = adopt(c)
        except (ConfigError, OSError, Refused) as e:
            print(f"[labmon] {c} 没登记进来，服务没动（修好后再跑一次）：{e}", file=sys.stderr)
            return 3
        if note:
            print(f"[labmon] {note}")
    if port:
        st["port"] = port
    if public_port is not None:
        st["public_port"] = public_port or None
    if interval:
        st["interval"] = interval
    _write_and_restart(st)
    print(f"[labmon] 服务已（重新）启动：{len(project_ids())} 个项目，{_entries(st)}；日志 {LOG}")
    return 0


def restart() -> int:
    r = _launchctl("kickstart", "-k", f"{_domain()}/{LABEL}") if MANAGER == "launchd" else _systemctl("restart", UNIT)
    if r.returncode != 0:
        print(f"[labmon] 重启失败：{r.stderr.strip() or '服务没装？'}")
        return 1
    print("[labmon] 服务已重启")
    return 0


def restart_later(delay: int = 2) -> None:
    """过 delay 秒由服务管理重启看板服务（部署接口用，#164）。服务自己调 systemctl restart，停自己时会把调用者一起停掉，
    所以 Linux 上交给 systemd-run 起的临时单元；macOS 起一个脱离本进程组的 sleep + launchctl kickstart -k（launchd 停服务只杀它的进程组）。
    失败抛 OSError。"""
    if MANAGER == "systemd":
        r = subprocess.run(["systemd-run", "--user", f"--on-active={delay}", "--collect", f"--unit=labmon-restart-{int(time.time())}",
                            "systemctl", "--user", "restart", UNIT], capture_output=True, text=True)
        if r.returncode:
            raise OSError(f"systemd-run 失败：{r.stderr.strip()[:200]}")
        return
    subprocess.Popen(["/bin/sh", "-c", f"sleep {delay}; launchctl kickstart -k {_domain()}/{LABEL}"], start_new_session=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def stop() -> int:
    """停服务、删服务管理的配置。服务停时自己释放服务租约（serve 的 SIGTERM）；本机标记置为备用（#163）：
    停下的这台以后再起、又读不到租约时不自认是主（读得到时照租约定）。"""
    from . import lease
    if MANAGER == "launchd":
        _launchctl("bootout", f"{_domain()}/{LABEL}")
        PLIST.unlink(missing_ok=True)
    else:
        _systemctl("disable", "--now", UNIT)
        UNIT_FILE.unlink(missing_ok=True)
        _systemctl("daemon-reload")
    if lease.known():
        lease.set_marker(False, "labmon service stop")
    print(f"[labmon] 服务已停止，{MANAGER} 的配置已删除")
    return 0


def _state() -> tuple[str, str, str, bool]:
    """服务管理眼里的状态：(状态, PID, 上次退出码, 在跑)。"""
    if MANAGER == "launchd":
        info = {}
        for line in _launchctl("print", f"{_domain()}/{LABEL}").stdout.splitlines():
            k, _, v = line.strip().partition(" = ")
            if k in ("state", "pid", "last exit code") and k not in info:
                info[k] = v
        return info.get("state", "未加载"), info.get("pid", "—"), info.get("last exit code", "—"), info.get("state") == "running"
    out = _systemctl("show", UNIT, "-p", "ActiveState", "-p", "SubState", "-p", "MainPID", "-p", "ExecMainStatus").stdout
    info = dict(x.partition("=")[::2] for x in out.splitlines())
    act = info.get("ActiveState") or "未加载"
    return f"{act}（{info.get('SubState') or '—'}）", info.get("MainPID") or "—", info.get("ExecMainStatus") or "—", act == "active"


def status() -> int:
    if not installed():
        print("[labmon] 没有安装服务（labmon service install）")
        return 1
    st = _read()
    state, pid, code, up = _state()
    print(f"[labmon] 状态：{state}  PID {pid}  上次退出码 {code}（{MANAGER}）")
    print(f"  {_entries(st)}" + (f"，采集间隔 {st['interval']} 秒" if st["interval"] else "") + f"；日志 {LOG}")
    if MANAGER == "systemd" and (hint := linger_hint()):
        print(f"  {hint}")
    from .projects import archived, cfg_file, registered
    gone = archived()
    for pid in registered():
        print(f"  项目 {pid}：{cfg_file(pid)}" + ("（已归档：看板不采集，labmon project restore 加回）" if pid in gone else ""))
    if st["legacy"]:                                  # 可删（#161 迁移）
        print("  托管配置里还带着以前的 -c：跑一次 labmon service install 去掉（那几个项目看板服务启动时已登记进来）")
    print(f"  本机打开 http://127.0.0.1:{st['port']}/（要登录；还没有账号先 labmon user person <人员名>，再 labmon user add <账号> --person <人员名> --admin）")
    return 0 if up else 1

#!/usr/bin/env python3
"""TX 上的看门狗（#165、#863）：经隧道探 dashboard-host 看板服务的 /healthz，异常持续 15 分钟推到手机，恢复再推一条；
可选同时对公网 HTTPS / 本机 443 发起只读 TLS 握手，检查服务端证书 notAfter 剩余有效期（临期提前预警并去重，已过期或握手失败立即报警，恢复再推一条）。

由 systemd 定时器每 5 分钟跑一次（labmon-watch.timer → labmon-watch.service，装法见 docs/deploy.md「TX」）：

    python3 -I labmon-watch.py --url http://127.0.0.1:<公网入口端口>/healthz [--name "DASHBOARD-HOST 看板"] [--notify notify.toml] [--state state.json] [--tls-target 127.0.0.1:443 --tls-sni <公网IP或域名> --tls-warn-hours 36]

- 异常有三种：连不上（超时 10 秒、不是 200、回的不是那四项）、primary 是 false（服务租约在别的看板服务手里，lease.flag；还没跑过租约的 null 不算）、
  last_collect 为空或已过 STALE_S。从第一次看到异常起算（采集停了的从最后一次采集起算），满 AFTER_S 推一条：哪一种、从几点起；
  恢复时推一条：断了多久。异常中途换了种类不重推。
- 可选 TLS 证书巡检（--tls-target）：纯标准库 ssl + socket 只读握手，不触碰证书私钥或 ACME 签发；
  剩余有效期不超过 --tls-warn-hours（缺省 36 小时，兼容 6 天短周期证书）时推临期提醒（同证书 12 小时内防刷屏去重），
  已过期或握手/校验失败立即推紧急告警（同状态不重复刷屏），证书续期并 reload 恢复后推恢复通知；同样尊重 maint_until。
- 计划维护（labmon server maint）：记住最后一次探到的 maint_until（维护时服务多半连不上），这之前不推；
  维护结束后还异常的，从维护结束起再算 AFTER_S（TLS 异常/临期则在维护结束后按规则推）。
- 推送：import 同目录下拷来的 push.py（仓库里是 labmon/push.py，与看板服务同一份），读 notify.toml（与 dashboard-host 上那份同一种写法；
  systemd 经 LoadCredential 交给它，缺省取 $CREDENTIALS_DIRECTORY/notify.toml）。推送失败这一轮不算推过，下一轮再推；恢复那条同样。
- 状态记在 --state（缺省 $STATE_DIRECTORY/state.json，systemd 的 StateDirectory=labmon-watch 即 /var/lib/labmon-watch/）。
- 不推的时候也在标准输出打一行（进 journal：journalctl -u labmon-watch）。

只用标准库；要 Python 3.11 起（push.py 用 tomllib；TX 自带 3.12）。不 import labmon 包：TX 上不装 labmon。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import socket
import ssl
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

AFTER_S = 15 * 60                  # 异常持续这么久才推
STALE_S = 15 * 60                  # 最后一次采集超过这么久算采集停了
TIMEOUT_S = 10
TLS_WARN_HOURS = 36.0              # 默认临期预警阈值（小时）：兼容 6 天短周期证书
TLS_WARN_S = TLS_WARN_HOURS * 3600
TLS_WARN_REPEAT_S = 12 * 3600      # 同一张临期证书防刷屏去重间隔（12 小时）
KEYS = {"ok", "primary", "last_collect", "maint_until"}
WHAT = {"down": "连不上", "standby": "不是主（服务租约在别处）", "stale": "采集停了"}
TLS_WHAT = {"expiring": "证书临期", "expired": "证书已过期", "error": "握手/校验失败"}


def probe(url: str) -> dict | None:
    """GET /healthz：回四项的 JSON 就返回它，别的（连不上、超时、不是 200、形状不对）为 None。"""
    try:
        with urllib.request.urlopen(url, timeout=TIMEOUT_S) as r:
            d = json.loads(r.read())
    except (OSError, ValueError):
        return None
    return d if isinstance(d, dict) and set(d) == KEYS and d.get("ok") is True else None


def judge(h: dict | None, now: float) -> tuple[str | None, float]:
    """这一次探到的是哪种异常（None 为正常）与它从何时算起（采集停了的从最后一次采集起，别的从现在）。"""
    if h is None:
        return "down", now
    if h.get("primary") is False:
        return "standby", now
    lc = h.get("last_collect")
    if not isinstance(lc, (int, float)) or now - lc > STALE_S:
        return "stale", lc if isinstance(lc, (int, float)) else now
    return None, now


def step(st: dict, h: dict | None, now: float) -> tuple[dict, str | None]:
    """一轮：按上一轮的状态 st 与这次探到的 h，返回新状态与要推的一句话（None 为不推）。纯函数，便于离线测。
    st：bad（异常种类，正常为 None）、since（异常从何时算起）、alerted（已推过异常）、maint（最后一次探到的 maint_until）。
    推送成功后由调用方把 pending 那件事记上（commit），失败不记，下一轮再推。"""
    st = dict(st)
    old = st.get("maint") or 0
    if h is not None:
        m = h.get("maint_until")
        if m:
            st["maint"] = m
        elif old > now:                  # 提前结束（labmon server maint off）：从这一刻起算
            st["maint"] = now
        # 已经到期的照旧留着：维护结束后还异常的，从结束起再算 AFTER_S（服务回的已是 null）
    maint = st.get("maint") or 0
    kind, since = judge(h, now)
    if kind is None:
        if st.get("alerted"):
            took = now - (st.get("since") or now)
            return {**st, "pending": "ok"}, f"已恢复：历时约 {_dur(took)}（{WHAT.get(st.get('bad'), st.get('bad'))}）"
        return {**st, "bad": None, "since": None, "alerted": False, "pending": None}, None
    if not st.get("bad"):
        st["bad"], st["since"] = kind, since
    elif kind != st["bad"] and not st.get("alerted"):          # 还没推过：按最新的种类说；推过了不重推
        st["bad"] = kind
    st["pending"] = None
    if st.get("alerted") or now < maint:
        return st, None
    start = max(st["since"], maint)
    if now - start < AFTER_S:
        return st, None
    st["pending"] = "bad"
    return st, f"{WHAT[st['bad']]}：{time.strftime('%m-%d %H:%M', time.localtime(st['since']))} 起，已 {_dur(now - st['since'])}"


def commit(st: dict) -> dict:
    """推送成功：异常那条记成已推；恢复那条把状态清掉。"""
    if st.get("pending") == "bad":
        return {**st, "alerted": True, "pending": None}
    if st.get("pending") == "ok":
        return {**st, "bad": None, "since": None, "alerted": False, "pending": None}
    return st


def _dur(s: float) -> str:
    m = max(0, int(s // 60))
    if m < 120:
        return f"{m} 分钟"
    if m < 48 * 60:
        return f"{m / 60:.1f} 小时"
    return f"{m / 1440:.1f} 天"


def _parse_tls_target(raw: str) -> tuple[str, int]:
    """解析 --tls-target（HOST[:PORT]、[IPv6]:PORT 或 https://HOST[:PORT][/...]），返回 (host, port)。"""
    s = str(raw or "").strip()
    if not s or any(ord(c) < 0x20 or ord(c) == 0x7F or c.isspace() for c in s):
        raise ValueError(f"--tls-target 不合法：{raw!r}")
    if s.lower().startswith("http://"):
        raise ValueError(f"--tls-target 不能使用明文 http://：{raw!r}")
    probe_url = s if s.lower().startswith("https://") else f"https://{s}"
    sp = urllib.parse.urlsplit(probe_url)
    if sp.scheme != "https" or sp.username is not None or sp.password is not None or not sp.hostname:
        raise ValueError(f"--tls-target 格式不对（应为 HOST[:PORT] 或 https://HOST[:PORT]）：{raw!r}")
    try:
        port = sp.port or 443
    except ValueError:
        raise ValueError(f"--tls-target 端口不合法：{raw!r}") from None
    if not (1 <= port <= 65535):
        raise ValueError(f"--tls-target 端口越界：{port}")
    return sp.hostname, port


def probe_tls(target: str, *, sni: str | None = None, ca: str | None = None, timeout: float = TIMEOUT_S) -> dict:
    """只读 TLS 握手并解析对端服务端证书 notAfter（UTC epoch 秒）；不触碰证书私钥或 ACME 签发（#863）。"""
    try:
        host, port = _parse_tls_target(target)
        server_hostname = (sni or "").strip() or host
        if server_hostname.startswith("[") and server_hostname.endswith("]"):
            server_hostname = server_hostname[1:-1]
        if not server_hostname or any(ord(c) < 0x20 or ord(c) == 0x7F or c.isspace() for c in server_hostname):
            raise ValueError(f"--tls-sni 不合法：{sni!r}")
        ctx = ssl.create_default_context(cafile=ca) if ca else ssl.create_default_context()
        ctx.check_hostname = True
        ctx.verify_mode = ssl.CERT_REQUIRED
        with socket.create_connection((host, port), timeout=timeout) as sock:
            with ctx.wrap_socket(sock, server_hostname=server_hostname) as ssock:
                cert = ssock.getpeercert()
    except ssl.SSLCertVerificationError as e:
        msg = str(getattr(e, "verify_message", None) or e)
        expired = getattr(e, "verify_code", None) == 10 or "certificate has expired" in str(e).lower()
        return {"ok": False, "expired": expired, "not_after": None, "error": msg}
    except (ssl.SSLError, OSError, ValueError) as e:
        return {"ok": False, "expired": False, "not_after": None, "error": str(e)}
    not_after = cert.get("notAfter") if isinstance(cert, dict) else None
    if not isinstance(not_after, str) or not not_after:
        return {"ok": False, "expired": False, "not_after": None, "error": "服务端证书缺少 notAfter"}
    try:
        ts = float(ssl.cert_time_to_seconds(not_after))
    except ValueError as e:
        return {"ok": False, "expired": False, "not_after": None, "error": f"无法解析证书 notAfter：{e}"}
    return {"ok": True, "expired": False, "not_after": ts, "error": None}


def judge_tls(res: dict | None, now: float, warn_s: float = TLS_WARN_S) -> tuple[str | None, float | None, str | None]:
    """判定本次 TLS 巡检结果：(种类 None|expiring|expired|error, not_after_ts, 原因说明)。"""
    if not isinstance(res, dict):
        return "error", None, "无探针结果"
    if not res.get("ok"):
        na = res.get("not_after")
        na_f = float(na) if isinstance(na, (int, float)) else None
        if res.get("expired"):
            return "expired", na_f, str(res.get("error") or "证书已过期")
        return "error", None, str(res.get("error") or "握手失败")
    na = res.get("not_after")
    if not isinstance(na, (int, float)):
        return "error", None, "证书缺少 notAfter"
    rem = float(na) - now
    if rem <= 0:
        return "expired", float(na), "证书已过期"
    if rem <= warn_s:
        return "expiring", float(na), None
    return None, float(na), None


def step_tls(
    st: dict,
    res: dict | None,
    now: float,
    *,
    warn_s: float = TLS_WARN_S,
    repeat_s: float = TLS_WARN_REPEAT_S,
) -> tuple[dict, str | None]:
    """TLS 证书巡检一轮状态机（纯函数，#863）：
    - 正常（剩余 > warn_s）：曾推过告警则发恢复通知，成功 commit_tls 后清状态；
    - 临期（0 < 剩余 <= warn_s）：不在 maint_until 内时推临期提醒，同证书在 repeat_s（默认 12h）内防刷屏去重；
    - 已过期或握手/校验失败：不在 maint_until 内时立即推紧急告警（从临期升级立即补推，同类持续异常不刷屏）。"""
    st = dict(st)
    maint = st.get("maint") or 0
    tst = dict(st.get("tls") or {})
    kind, na, detail = judge_tls(res, now, warn_s)
    tst["kind"] = kind
    tst["not_after"] = na
    tst["detail"] = detail
    tst["pending"] = None
    tst.pop("pending_at", None)
    tst.pop("pending_na", None)
    tst.pop("pending_kind", None)

    if kind is None:
        if tst.get("alerted"):
            tst["pending"] = "ok"
            exp_s = time.strftime("%m-%d %H:%M", time.localtime(na)) if na else "未知"
            rem_s = _dur(na - now) if na else "未知"
            return {**st, "tls": tst}, f"TLS 证书已恢复正常：有效期至 {exp_s}（剩余约 {rem_s}）"
        clean = {"kind": None, "not_after": na, "detail": None, "alerted": None, "alert_at": None, "alert_na": None, "alert_kind": None, "pending": None}
        return {**st, "tls": clean}, None

    if now < maint:
        return {**st, "tls": tst}, None

    if kind == "expiring":
        if (
            tst.get("alerted") == "warn"
            and tst.get("alert_na") == na
            and (now - (tst.get("alert_at") or 0)) < repeat_s
        ):
            return {**st, "tls": tst}, None
        tst["pending"] = "warn"
        tst["pending_at"] = now
        tst["pending_na"] = na
        tst["pending_kind"] = "expiring"
        exp_s = time.strftime("%m-%d %H:%M", time.localtime(na)) if na else "未知"
        rem_s = _dur(na - now) if na else "未知"
        return {**st, "tls": tst}, f"TLS 证书临期：剩余约 {rem_s}（将于 {exp_s} 过期），请检查自动续期与 nginx reload"

    if tst.get("alerted") == "crit" and tst.get("alert_kind") == kind:
        return {**st, "tls": tst}, None
    tst["pending"] = "crit"
    tst["pending_at"] = now
    tst["pending_na"] = na
    tst["pending_kind"] = kind
    if kind == "expired":
        at = f"（已于 {time.strftime('%m-%d %H:%M', time.localtime(na))} 过期）" if na else ""
        return {**st, "tls": tst}, f"TLS 证书已过期{at}：{detail or '请立即续期并 reload nginx'}"
    return {**st, "tls": tst}, f"TLS 握手/证书校验失败：{detail or '请检查 443 端口与证书配置'}"


def commit_tls(st: dict) -> dict:
    """TLS 推送成功：记录告警状态或清除已恢复状态。"""
    tst = dict(st.get("tls") or {})
    pend = tst.get("pending")
    if pend == "ok":
        tst.update(alerted=None, alert_at=None, alert_na=None, alert_kind=None, pending=None)
        tst.pop("pending_at", None)
        tst.pop("pending_na", None)
        tst.pop("pending_kind", None)
        return {**st, "tls": tst}
    if pend in ("warn", "crit"):
        tst["alerted"] = pend
        tst["alert_at"] = tst.pop("pending_at", None)
        tst["alert_na"] = tst.pop("pending_na", None)
        tst["alert_kind"] = tst.pop("pending_kind", tst.get("kind"))
        tst["pending"] = None
        return {**st, "tls": tst}
    return st


def _push_mod(path: Path):
    spec = importlib.util.spec_from_file_location("labmon_push", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _default_push() -> Path:
    here = Path(__file__).resolve().parent
    for p in (here / "push.py", here.parent.parent / "labmon" / "push.py"):     # 装在 TX 上是同目录；在仓库里是 labmon/push.py
        if p.exists():
            return p
    return here / "push.py"


def _make_sender(push_lib: str, notify: str | None):
    P = _push_mod(Path(push_lib))

    def _send(m: str, title: str) -> None:
        conf = P.load(Path(notify)) if notify else None
        if conf is None:
            raise OSError(f"没配推送：{notify or '没给 --notify'} 里要写 push = \"bark\" 或 \"ntfy\"")
        try:
            P.one(conf, m, title)
        except P.ERRORS as e:
            raise OSError(P.err(e)) from None

    return _send


def main(argv: list[str] | None = None, now: float | None = None, fetch=probe, send=None, fetch_tls=probe_tls) -> int:
    ap = argparse.ArgumentParser(prog="labmon-watch", description="探看板服务的 /healthz 与可选 443 TLS 证书有效期，异常推到手机（#165、#863）")
    ap.add_argument("--url", required=True, help="http://127.0.0.1:<公网入口端口>/healthz：经隧道，两头同一个端口")
    ap.add_argument("--name", default="labmon 看板", help="推送标题里怎么称呼它")
    cred = os.environ.get("CREDENTIALS_DIRECTORY")
    ap.add_argument("--notify", default=str(Path(cred) / "notify.toml") if cred else None, help="notify.toml（缺省 $CREDENTIALS_DIRECTORY/notify.toml）")
    sd = os.environ.get("STATE_DIRECTORY")
    ap.add_argument("--state", default=str(Path(sd.split(":")[0]) / "state.json") if sd else None, help="状态文件（缺省 $STATE_DIRECTORY/state.json）")
    ap.add_argument("--push-lib", default=str(_default_push()), help="push.py 的路径（缺省同目录下的）")
    ap.add_argument("--tls-target", default=None, help="可选：要检查 TLS 证书的目标 HOST[:PORT]（如 127.0.0.1:443 或公网域名:443）")
    ap.add_argument("--tls-sni", default=None, help="可选：TLS 握手 SNI 与主机名/IP SAN 校验名（缺省取 --tls-target 的主机）")
    ap.add_argument("--tls-warn-hours", type=float, default=TLS_WARN_HOURS, help=f"TLS 证书临期预警阈值（小时，缺省 {int(TLS_WARN_HOURS)}，兼容短周期证书）")
    ap.add_argument("--tls-ca", default=None, help="可选：自定义信任 CA 公钥文件（缺省用系统信任库）")
    a = ap.parse_args(argv)
    if not a.state:
        ap.error("要给 --state（systemd 下由 StateDirectory 给）")
    if not math.isfinite(a.tls_warn_hours) or a.tls_warn_hours <= 0:
        ap.error("--tls-warn-hours 必须是大于 0 的数字")
    if a.tls_target:
        try:
            _parse_tls_target(a.tls_target)
        except ValueError as e:
            ap.error(str(e))
        if a.tls_sni is not None:
            sni = a.tls_sni.strip()
            if sni and any(ord(c) < 0x20 or ord(c) == 0x7F or c.isspace() for c in sni):
                ap.error(f"--tls-sni 不合法：{a.tls_sni!r}")
    now = time.time() if now is None else now
    sf = Path(a.state)
    try:
        st = json.loads(sf.read_text())
    except (OSError, ValueError):
        st = {}

    sender = send

    def _get_sender():
        nonlocal sender
        if sender is None:
            sender = _make_sender(a.push_lib, a.notify)
        return sender

    st, msg = step(st, fetch(a.url), now)
    if msg:
        try:
            _get_sender()(msg, a.name)
            st = commit(st)
            print(f"已推：{a.name} {msg}", flush=True)
        except (OSError, ValueError) as e:
            print(f"推送失败，下一轮再推：{a.name} {msg}（{e}）", flush=True)
    else:
        m = st.get("maint") or 0
        print(f"{a.name}：" + (f"异常（{WHAT[st['bad']]}），{'已推过' if st.get('alerted') else '还没到推的时候'}" if st.get("bad") else "正常")
              + (f"；计划维护到 {time.strftime('%m-%d %H:%M', time.localtime(m))}（不报）" if m > now else ""), flush=True)

    if a.tls_target:
        tls_res = fetch_tls(a.tls_target, sni=a.tls_sni, ca=a.tls_ca)
        st, tls_msg = step_tls(st, tls_res, now, warn_s=a.tls_warn_hours * 3600.0)
        if tls_msg:
            try:
                _get_sender()(tls_msg, a.name)
                st = commit_tls(st)
                print(f"已推：{a.name} {tls_msg}", flush=True)
            except (OSError, ValueError) as e:
                print(f"推送失败，下一轮再推：{a.name} {tls_msg}（{e}）", flush=True)
        else:
            tst = st.get("tls") or {}
            m = st.get("maint") or 0
            tk = tst.get("kind")
            na = tst.get("not_after")
            if tk is None:
                rem = f"（剩余约 {_dur(na - now)}）" if isinstance(na, (int, float)) else ""
                print(f"{a.name} TLS：正常{rem}", flush=True)
            else:
                lbl = TLS_WHAT.get(tk, tk)
                print(
                    f"{a.name} TLS：{lbl}，{'已推过' if tst.get('alerted') else '暂未推'}"
                    + (f"；计划维护到 {time.strftime('%m-%d %H:%M', time.localtime(m))}（不报）" if m > now else ""),
                    flush=True,
                )

    tmp = sf.with_suffix(".tmp")
    tmp.write_text(json.dumps(st))
    tmp.replace(sf)
    return 0


if __name__ == "__main__":
    if sys.version_info < (3, 11):
        sys.exit("labmon-watch 要 Python 3.11 起（push.py 用 tomllib）")
    sys.exit(main())

"""全局调度页的数据：读各在用主机上 worker 写的 status.json（主机现状、每个任务的用量与推演）、worker.log、usage.jsonl 与 events.jsonl。

每台主机一次 ssh（复用看板的连接）。只往服务器写两样（变了才写）：运行中任务的预计结束（项目看板按日志进度算的）写进 eta.json，
worker 推演时用它；用户级主机清单的 [sched]（config.sched）写进 sched.json，worker 排放行顺序用它。主机的分钟级曲线与占用记录存在本机状态目录，不占共享盘。

    状态目录（state.state_dir）：$LABMON_STATE（缺省 ~/.local/state/labmon）/overview/
        snapshot.json   最近一次的数据        index.html   渲染好的页面（数据内联）
        health.json     各主机连通状态、最近一次见到的容器启动时间、已发过的租期提醒
        series/<主机>.jsonl   每轮一行：内存工作集、各卡显存与利用率、CPU（保留 7 天）
        colors.json     项目配色（按出现先后取色，记住后不随顺序变）
        ../labmon.db    SQLite WAL 混合存储：events（保留一年）、hostlog（30 天）、usage（30 天，occupancy 用）与 history（见 store.py）

时刻：worker 写的都是 epoch 秒（running[].t0、usage 行的 t0 / t1），看板只认它们。
项目 id：只认 worker 状态里队列与任务的 project（worker add --project 写的，就是看板的项目 id），看板不按目录猜。
"""
from __future__ import annotations

import heapq
import json
import os
import re
import shlex
import subprocess
import threading
import time
import urllib.request
from pathlib import Path

from . import agent as AG
from . import borrow as B
from . import caps as CP
from . import disk as DK
from . import ephemeral as EP
from . import fleet as F
from . import fleetboot as FB
from . import fleetops as FO
from . import fleetview as FV
from . import hostcheck as HC
from . import lan as L
from . import lease as LS
from . import link as LK
from . import pool as PO
from . import depchain as DC
from . import renew as R
from . import store as DB
from . import projects as PJ
from . import users as U
from . import waits as WA
from .caps import caps_of_entry, host_caps
from .projects import archived_rows, registered
from .collect import eta_by_progress, write_page
from .config import DOMAIN_LABEL, POOL, POOL_LABEL, STALE_S, ConfigError, reg_key, active_hosts, all_hosts, expire_sched, fmt_time, home_host, home_key, host_kind, host_owner, host_platform, host_pool, host_share, host_shared_users, host_transport, host_users, is_personal_host, is_pool_id, is_public_standalone, member_owner, parse_time, pause_by, pick_color, pool_id_of, pools, relaunch_state, sched, shell_path, stopped_blocks_relaunch, user_hosts
from .health import container_step, host_down_event_msg, host_down_why, lease_deadline, lease_due, lease_end, link_step
from .records import EVENT_CATS, EVENT_KINDS, log_events, told
from .state import _lock as _state_lock, append_row, load_json, parse_rows, read_rows_since, save_json, snapshot, state_dir, write_atomic
from .store import USAGE_KEEP_S
from .service import log
from .worker import DEP_STALE_S, RATIO_N, base_name, normalize_hist_resets
from .worker.pure import DEPS_BOARD_MAX, DEPS_BOARD_REFRESH_S, DOMAIN, SHARED_SUB, WAIT_STATE_MAP, cycle_wake_key, is_hold, list_path, merge_pool_shares, path_key, person_use, pool_backlog, shared_host_of, source_host, source_of, wait_state, waiting_gpu_n
from .workerctl import run_out, ssh

KEEP_S = 7 * 86400
SHOW_S = 24 * 3600
SEP = "@@labmon@@"
REG = "@@labmon-reg@@"
HIST_SHARED_MAX = 300                # 转送给独立主机 hist_shared.json 的历史总条数封顶（#114）
_PUT_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def fetch(h: dict, timeout: int = 60) -> tuple[str | None, str | None]:
    """一次 ssh 读回状态、日志尾、用量历史尾，以及共享盘扫描索引（服务器上的修改时刻变了才传）；返回 (原文, 错误)。
    h["put"] 是给 worker 的文件 {文件名: 内容}（eta.json、sched.json、returned.json），与上次写的不同（不看写的时刻 t）才顺带写进这台的目录；
    目录还没有（worker 没 start 过）就写不进去，远端把真写成的文件名回显在输出末尾，只有这些才记成已发（_SENT），下一轮再写。
    本机还没存这台的占用记录时多取些用量历史补上。没有 ssh 的主机（测试）在本机读。
    h["regs"]（每个 worker_home 挑的那一台才有）：顺带读这个 worker_home 下别的主机目录里的登记文件（_reg_cmd），给登记的全局视图（_regs）。
    h["lease"]（collect 给的 "renew"）：先在这台的 worker_home 上续服务租约（lease.remote_sh），租约这一刻是这台看板服务的才写 put（#163）；
    读回的租约是倒数第二段（lease_part 取）。没给的（测试直接调）照旧写。"""
    d = shell_path(h["worker_home"].rstrip("/") + "/hosts/" + h["id"])
    ix = shell_path(h["worker_home"].rstrip("/") + "/disk/index.json")
    new = {n: v for n, v in (h.get("put") or {}).items()
           if _PUT_NAME_RE.fullmatch(str(n)) and _sig(v) != _SENT.get((h["id"], n))}
    # put 载荷经同一条 SSH 的 stdin 逐行（<文件名>\t<单行 JSON>）落盘，彻底避开远端命令行 ARG_MAX / MAX_ARG_STRLEN 限制（#114）
    if new:
        stdin_data = "".join(f"{n}\t{json.dumps(v, ensure_ascii=False, separators=(',', ':'))}\n" for n, v in new.items())
        put = (f"if [ \"$lok\" = 0 ] && [ -d {d} ]; then "
               f"while IFS='\t' read -r _pn _pv; do "
               f"[ -n \"$_pn\" ] || continue; "
               f"printf '%s\\n' \"$_pv\" > {d}/\"$_pn\".tmp && mv {d}/\"$_pn\".tmp {d}/\"$_pn\" && put=\"$put $_pn\"; "
               f"done; else cat >/dev/null; fi; ")
    else:
        stdin_data = None
        put = ""
    n = 60 if DB.has_usage(h["id"]) else 3000
    # 服务租约（#163）：先续约，$lok 为 0（这一刻租约是这台看板服务的）才写 put；读回的租约作为倒数第二段带回（collect 交给 lease.decide）
    lz = LS.remote_sh(h, h["lease"]) if h.get("lease") else "lease=; lok=0; "
    ix_cmd = "" if host_caps(h).home[0] == "local" else f"m=$(stat -c %Y {ix} 2>/dev/null || stat -f %m {ix} 2>/dev/null); echo \"$m\"; [ -n \"$m\" ] && [ \"$m\" != {DK.seen()} ] && cat {ix}; "
    remote = (f"{lz}put=; {put}cat {d}/status.json 2>/dev/null; echo; echo {SEP}; tail -n 40 {d}/worker.log 2>/dev/null; "
              f"echo {SEP}; tail -n {n} {d}/usage.jsonl 2>/dev/null; echo {SEP}; date +%s; {_alive_sh(d)}"
              f"echo {SEP}; tail -n 100 {d}/events.jsonl 2>/dev/null; echo {SEP}; cat {d}/stopped 2>/dev/null; echo; "
              f"echo {SEP}; {ix_cmd}echo; echo {SEP}; {_reg_cmd(h)}echo {SEP}; echo \"$lease\"; echo {SEP}; echo \"$put\"")
    if h.get("ssh"):
        try:
            cmd = L.host_ssh_argv(h) + [remote]
        except ConfigError as e:
            return None, str(e)
    else:
        cmd = ["bash", "-c", remote]
    try:
        kw = {"input": stdin_data} if stdin_data is not None else {"stdin": subprocess.DEVNULL}
        r = (L.ssh_run if h.get("ssh") else subprocess.run)(cmd, capture_output=True, text=True, timeout=timeout, **kw)
    except subprocess.TimeoutExpired:
        return None, "ssh 超时"
    if r.returncode != 0 and SEP not in r.stdout:
        return None, (r.stderr.strip().splitlines() or ["ssh 失败（退出码 %d）" % r.returncode])[-1]
    out, _, written = r.stdout.rpartition(SEP + "\n")                   # 末尾一段：这次真写成的文件名
    for n in written.split():
        if n in new:
            _SENT[(h["id"], n)] = _sig(new[n])
    return out, None


def _alive_sh(d: str) -> str:
    """fetch 时钟段里第二行 pid=<PID 或空>：这台的 worker 进程在不在（#599），与 worker.common.alive 同一口径——
    hosts/<id>/worker.pid 里的 PID 的命令行含 labmon_worker（没有 /proc 的 macOS 退回 ps；僵尸进程命令行为空，算不在）。
    只读一个几字节的文件和 /proc，跟在同一条 ssh 命令里，不另连。"""
    return (f"_wp=$(cat {d}/worker.pid 2>/dev/null); case \"$_wp\" in ''|*[!0-9]*) _wp=;; *) "
            f"if [ -d /proc/self ]; then tr '\\000' ' ' < /proc/$_wp/cmdline 2>/dev/null | grep -q labmon_worker || _wp=; "
            f"else ps -p \"$_wp\" -o args= 2>/dev/null | grep -q labmon_worker || _wp=; fi;; esac; echo \"pid=$_wp\"; ")


def _clock_alive(seg: str) -> tuple[int | None, bool | None]:
    """fetch 时钟段 → (主机时钟, worker 进程在不在)：第一行 date +%s，第二行 _alive_sh 的 pid=；没有那一行为 None（不知道）。"""
    lines = [ln.strip() for ln in (seg or "").splitlines() if ln.strip()]
    clock = int(lines[0]) if lines and lines[0].isdigit() else None
    pl = next((ln for ln in lines if ln.startswith("pid=")), None)
    return clock, (None if pl is None else pl[4:].isdigit())


def lease_part(raw: str | None) -> dict | None:
    """fetch 读回的原文里服务租约那一段（第 9 段）→ lease.parse 的结果；这一轮没读到为 None。"""
    parts = raw.split(SEP + "\n") if raw else []
    return LS.parse(parts[8]) if len(parts) > 8 else None


def reset_sent() -> None:
    """忘掉写给 worker 的文件记到哪了（_SENT）：这台当备用的那段时间主写过别的内容，重新当主后第一轮照写一遍。"""
    _SENT.clear()


def _reg_cmd(h: dict) -> str:
    """fetch 里读登记文件的那一段（只有 h["regs"] 的那一台有）：共享盘主机枚举这个 worker_home 下各主机目录；
    独立主机只读自身 hosts/<id>/queues，防止本机残留目录或与其他独立机同名路径串扰。"""
    if h.get("regs") is None:
        return ""
    home, act = shell_path(h["worker_home"].rstrip("/")), shlex.quote(" " + " ".join(h["regs"]) + " ")
    if host_caps(h).home[0] == "local":
        hd = shell_path(h["worker_home"].rstrip("/") + "/hosts/" + str(h["id"]))
        hid = shlex.quote(str(h["id"]))
        return (f"hd={hd}; if [ -d \"$hd/queues\" ]; then "
                f"case {act} in *\" {h['id']} \"*) [ -f \"$hd/status.json\" ] && hd=;; esac; "
                f"if [ -n \"$hd\" ]; then echo \"{REG} \"{hid}; "
                f"for f in \"$hd\"/queues/*.json; do [ -f \"$f\" ] || continue; "
                f"echo \"{REG} \"{hid}\" ${{f##*/}} $(stat -c %Y \"$f\" 2>/dev/null || stat -f %m \"$f\" 2>/dev/null)\"; cat \"$f\"; echo; done; fi; fi; ")
    # 共享清单的登记（hosts/<池伪主机 id 或 domain>/shared，#581、#671 B4）一并读回：只认池伪主机（pool、pool:*）与域 domain 下的，标成 `<入口>/shared`，
    # _parse_regs 归到那个入口下并带 shared
    return (f"for hd in {home}/hosts/*/; do hd=${{hd%/}}; id=${{hd##*/}}; sh=; "
            f"case $id in {POOL}|{POOL}:*|{DOMAIN}) [ -d \"$hd/{SHARED_SUB}\" ] && sh=1;; esac; [ -d \"$hd/queues\" ] || [ -n \"$sh\" ] || continue; "
            f"case {act} in *\" $id \"*) [ -f \"$hd/status.json\" ] && continue;; esac; echo \"{REG} $id\"; "
            f"for f in \"$hd\"/queues/*.json; do [ -f \"$f\" ] || continue; "
            f"echo \"{REG} $id ${{f##*/}} $(stat -c %Y \"$f\" 2>/dev/null || stat -f %m \"$f\" 2>/dev/null)\"; cat \"$f\"; echo; done; "
            f"[ -n \"$sh\" ] || continue; for f in \"$hd\"/{SHARED_SUB}/*.json; do [ -f \"$f\" ] || continue; "
            f"echo \"{REG} $id/{SHARED_SUB} ${{f##*/}} $(stat -c %Y \"$f\" 2>/dev/null || stat -f %m \"$f\" 2>/dev/null)\"; cat \"$f\"; echo; done; done; ")


REG_KEYS = ("root", "jobs", "project", "stop", "gpus")     # 登记的全局视图里一条登记带的字段（状态里的 queues 与登记文件共有的）


def _parse_regs(text: str, *, strict: bool = False) -> dict:
    """_reg_cmd 读回的那一段 → {主机: [登记]}（登记文件里的 REG_KEYS、added，added_t 是登记文件的修改时刻，key 是登记键：文件名去掉 .json）。
    读坏了的文件跳过（worker 那边记事件）。"""
    out: dict = {}
    for chunk in re.split("^" + re.escape(REG) + " ", text, flags=re.M)[1:]:
        head, _, body = chunk.partition("\n")
        hid, _, f = head.strip().partition(" ")
        f, _, mt = f.partition(" ")
        sh = shared_host_of(hid)                  # 共享队列登记（#581、#671 B4）：归到池伪主机或域下，每条带 shared: <来源 id>
        if sh:
            hid = sh
        elif "/" in hid:
            continue
        regs = out.setdefault(hid, [])
        if not f:
            continue
        try:
            reg = json.loads(body)
        except ValueError:
            if strict:
                raise
            continue
        if strict and not (isinstance(reg, dict) and isinstance(reg.get("project"), str)):
            raise ValueError("登记归属未核实")
        if isinstance(reg, dict):
            reg_at = reg.get("added_t")
            added_t = int(reg_at) if isinstance(reg_at, (int, float)) and not isinstance(reg_at, bool) else (int(mt) if mt.isdigit() else None)
            regs.append({**{k: reg.get(k) for k in REG_KEYS}, **({"shared": source_of(sh)} if sh else {}),
                         "added": reg.get("added"), "added_t": added_t,
                         "key": f[:-5] if f.endswith(".json") else f})
    return out


def _regs(hosts: list[dict], by: dict, got: dict, old: dict, t: float, fleet_cfg: dict | None = None) -> list[dict]:
    """登记的全局视图（全局快照的 regs）：各主机目录下登记的清单。在用主机取这一轮 worker 状态里的 queues；
    已归还的与主机清单里已没有的（state 为 returned、unlisted）取每个 worker_home 挑的那一台读回的登记文件（_reg_cmd），
    在用而 worker 从没写过状态的也取文件。这一轮没读到的沿用上一轮快照的那一项、标 stale（上一轮也没有的 queues 为 None）：代读的那台连不上、
    本机不在内网；在用主机这轮连不上（它有 status.json，代读时跳过了它，不能当成没有登记）；刚归还、代读的又连不上（上一轮还是在用，状态按主机清单改）。
    在用的在前（照主机清单顺序，带 pool（平台资源池名）与上一台 prev），再是共享清单入口（算力池 pool、pool:<id> 与域 domain，state 都是 pool，#24、#671 B4）、
    已归还的（归还晚的在前）、主机清单里没有的。域每个 worker_home 一份（各共享盘上各有 hosts/domain/shared），按 (domain, home) 分开（config.reg_key）。
    只读，不改登记。"""
    files, read = {}, set()                          # reg_key(主机, home) → (worker_home, 登记)；这一轮读到了的 home_key
    for hid, h in by.items():
        raw = got[hid][0] if h.get("regs") is not None else None
        if isinstance(raw, dict):
            if isinstance(raw.get("regs"), list):
                files[hid] = (h["worker_home"], [
                    {**{k: r.get(k) for k in REG_KEYS}, "added": r.get("added"),
                     "added_t": r.get("added_t"), "key": r.get("key")}
                    for r in raw["regs"] if isinstance(r, dict)
                ])
                read.add(home_key(h))
            continue
        parts = raw.split(SEP + "\n") if raw else []
        if len(parts) > 7:
            files.update({reg_key(k, h["worker_home"]): (h["worker_home"], v) for k, v in _parse_regs(parts[7]).items()})
            read.add(home_key(h))
    prev = {
        reg_key(x["host"], x.get("home")): x
        for x in old.get("regs") or []
        if isinstance(x, dict) and x.get("host")
        and caps_of_entry(x).source != "ephemeral"
        and not EP.is_ephemeral(str(x["host"]))
    }
    out = []
    for e in hosts:
        h, st = by[e["id"]], e.get("status") or {}
        standalone = host_caps(h).home[0] == "local"
        # pool、prev：自用主机的资源池与同池最近归还的那台（fleetboot.last_mine）：换了 id 的新主机页上「接上原来的项目」把 prev 的登记排第一
        pool = h.get("platform_pool")
        prev_host = FB.last_mine(pool, skip=e["id"], cfg=fleet_cfg, holder=F.host_holder(h, fleet_cfg)) if pool and not standalone else None
        x = {"host": e["id"], "label": e["label"], "state": "active", "returned": None, "home": h["worker_home"], "standalone": standalone,
             "stale": False, "pool": h.get("platform_pool"), "prev": (prev_host or {}).get("id")}
        if "queues" in st:                            # 不在内网时 status 是沿用上一次采到的
            x.update(t=st.get("t"), queues=[{**{k: q.get(k) for k in REG_KEYS}, "empty": bool(q.get("empty")),
                                             "sleeping": bool(q.get("sleeping")), "added_t": q.get("added_t")} for q in st["queues"]],
                     stale=bool(e.get("lan_off")))
        elif e["id"] in files or (home_key(h) in read and got[e["id"]][0] is not None and not st and not e.get("status_error")):
            # 代读读到了这台的目录，或这台连得上、没有 status.json（代读不会跳过它）而目录里没有登记
            x.update(t=t, queues=files.get(e["id"], (None, []))[1])
        elif e["id"] in prev:
            x.update(t=prev[e["id"]].get("t"), queues=prev[e["id"]].get("queues"), stale=True)
        else:
            x.update(t=None, queues=None)
        out.append(x)
    act, known = {e["id"] for e in hosts}, {str(h["id"]): h for h in all_hosts()}
    try:
        pm = pools()
    except ConfigError:
        pm = {}
    p_by_hid = {p["host_id"]: p for p in pm.values()}
    # 算力池（#24、#212、#671）：保留 id pool 与 pool:<id> 下的登记是交给池的清单（state 为 pool）：共享队列里的；
    # 域 domain 下的是同一共享盘上几台一起领的共享清单（#671 B4），同样标 pool，pool_id 是 DOMAIN
    def tag(hid):
        if hid == DOMAIN:
            return {"label": DOMAIN_LABEL, "state": "pool", "pool_id": DOMAIN, "returned": None, "standalone": False}
        if is_pool_id(hid):
            p = p_by_hid.get(hid)
            return {"label": p["label"] if p else (POOL_LABEL if hid == POOL else hid), "state": "pool",
                    "pool_id": p["id"] if p else pool_id_of(hid), "returned": None, "standalone": False}
        return {"label": known[hid]["label"] if hid in known else hid, "state": "returned" if hid in known else "unlisted",
                "standalone": host_caps(known[hid]).home[0] == "local" if hid in known else False,
                "returned": parse_time(str(known[hid]["returned"])) if hid in known and known[hid].get("returned") else None}
    rest = [{"host": hid, **tag(hid), "home": home, "stale": False, "t": t, "queues": qs}
            for k, (home, qs) in files.items() for hid in [k.partition("\t")[0]] if hid not in act]
    seen = {reg_key(x["host"], x["home"]) for x in rest}
    def _prev_key(hid: str, x: dict) -> tuple:
        wh = str(x.get("home") or "").rstrip("/")
        st_flag = x.get("standalone") if "standalone" in x else (host_caps(known[hid]).home[0] == "local" if hid in known else False)
        return ("host", hid, wh) if st_flag else ("shared", wh)
    rest += [{**x, **tag(x["host"]), "stale": True} for k, x in prev.items()
             if x["host"] not in act and k not in seen and _prev_key(x["host"], x) not in read and x.get("queues") is not None]
    rest.sort(key=lambda x: (x["state"] != "pool", x["state"] != "returned", -(x.get("returned") or 0), x["host"]))
    rest = _shared_empty(rest, hosts)
    return out + rest


def _shared_empty(rest: list[dict], hosts: list[dict]) -> list[dict]:
    """池共享登记（读回的是登记文件，没有 empty）合上领这个池的各台状态 shared_lists 报的 empty（worker 按清单算的，#581、#671 PR4a）：
    报了这条的都说空才算空，没有一台报的照旧当没跑完。池卡的共享清单数、pool_activity（删池、换共享域）、命令行与管理抽屉都读它。"""
    seen: dict = {}
    for e in hosts:
        for x in (e.get("status") or {}).get("shared_lists") or []:
            if isinstance(x, dict) and x.get("root") and x.get("jobs") and x.get("pool"):
                seen.setdefault((x["pool"], path_key(list_path(x["root"], x["jobs"]))), []).append(bool(x.get("empty")))
    if not seen:
        return rest
    out = []
    for r in rest:
        if r.get("state") == "pool" and r.get("queues"):
            r = {**r, "queues": [{**q, "empty": all(fl)} if q.get("shared") and q.get("root") and q.get("jobs")
                                 and (fl := seen.get((q["shared"], path_key(list_path(q["root"], q["jobs"]))))) else q
                                 for q in r["queues"]]}
        out.append(r)
    return out


def _project_worker_state(host: dict) -> tuple[str | None, str | None]:
    """即使有 status.json，也读实际的登记文件。共享盘主机读整个 worker 目录，独立主机只读自身目录。"""
    home = shell_path(host["worker_home"].rstrip("/"))
    if host_caps(host).home[0] == "local":
        hd = shell_path(host["worker_home"].rstrip("/") + "/hosts/" + str(host["id"]))
        remote = (f"set -e; if [ -e {hd} ]; then [ -d {hd} ] && [ -r {hd} ] && [ -x {hd} ] || exit 1; fi; "
                  f"{_reg_cmd({**host, 'regs': []})}echo {SEP}; "
                  f'for f in {hd}/status.json {hd}/overrides.json; do '
                  '[ -f "$f" ] || continue; printf "%s\\n" "$f"; cat "$f"; echo; ' + f'echo {SEP}; done')
    else:
        remote = (f"set -e; if [ -e {home}/hosts ]; then [ -d {home}/hosts ] && [ -r {home}/hosts ] && [ -x {home}/hosts ] || exit 1; fi; "
                  f"{_reg_cmd({**host, 'regs': []})}echo {SEP}; "
                  f'for f in {home}/hosts/*/status.json {home}/hosts/*/overrides.json; do '
                  '[ -f "$f" ] || continue; printf "%s\\n" "$f"; cat "$f"; echo; ' + f'echo {SEP}; done')
    try:
        rc, out = ssh(host, remote, timeout=20)
    except (OSError, subprocess.TimeoutExpired):
        return None, "读不到 worker 目录"
    return (out, None) if rc == 0 else (None, "读不到 worker 目录")


def check_project_idle(pid: str, entry: dict, cfg: dict, local: dict, glob: dict) -> None:
    """只核对与本项目相关的 worker 共享域（按 home_key 隔离）；快照提供线索，删除以本次读到的文件为准。
    已归还的独立主机没有共享盘代办机：若最后快照已无本项目在跑任务与未移除登记，直接放行，不永久阻断项目删除。
    已离线临时主机没有 worker_home，显式放行；仅当项目仍有在线且含 running 任务的临时主机时阻断（#213）。"""
    if live_eph := EP.running_for_project(pid):
        ids = "、".join(r["host_id"] for r in live_eph)
        raise ConfigError(f"临时主机 {ids} 仍有本项目在跑的任务，请先确认已收尾")
    eph_ids = {h["id"] for h in [*(local.get("hosts") or []), *(glob.get("hosts") or [])] if caps_of_entry(h).source == "ephemeral"}
    eph_ids.update(r["host"] for r in local.get("lanes", []) if r.get("type") == "ephemeral" and r.get("host"))
    known = {h["id"]: h for h in all_hosts()}
    configured = {h["id"]: h for h in cfg.get("hosts", [])}
    active = [h for h in [*known.values(), *configured.values()] if not h.get("returned")]
    associated = set(configured)
    associated.update(h["id"] for h in local.get("hosts", []))
    associated.update(r["host"] for r in entry.get("regs", []))
    associated.update(r.get("host", r.get("reader")) for r in local.get("lanes", []))
    states = ("running", "waiting", "external")
    associated.update(h["id"] for h in glob.get("hosts", [])
                      if caps_of_entry(h).source != "ephemeral" and any(j.get("project") == pid for key in (*states, "queues") for j in (h.get("status") or {}).get(key) or []))
    reg_by = {r["host"]: r for r in glob.get("regs", [])}
    snap_by = {h["id"]: h for h in glob.get("hosts", [])}
    related_keys: set[tuple] = {home_key(h) for h in configured.values() if not (h.get("returned") and host_caps(h).home[0] == "local")}
    for reg in glob.get("regs", []):
        if any(q.get("project") == pid for q in reg.get("queues") or []):
            associated.add(reg["host"])
            h = known.get(reg["host"]) or configured.get(reg["host"])
            if h and not (h.get("returned") and host_caps(h).home[0] == "local"):
                related_keys.add(home_key(h))
            elif reg.get("home") and not reg.get("standalone"):
                related_keys.add(("shared", reg["home"].rstrip("/")))
    active_ids = {h["id"] for h in active}
    for hid in associated - {None, ""}:
        if hid in eph_ids or EP.is_ephemeral(hid):
            continue
        if hid == DOMAIN:   # 域每块盘一项（config.reg_key）：本项目的域盘上面已按有本项目清单的那项加过，reg_by 按 host 只留得下一项
            continue
        h = known.get(hid) or configured.get(hid)
        if h and h.get("returned") and host_caps(h).home[0] == "local":
            # 已归还独立主机无共享盘代办：按最后快照核实，仍有在跑进程或未撤登记才阻断
            st = (snap_by.get(hid) or {}).get("status") or {}
            if any(j.get("project") == pid for key in ("running", "external") for j in st.get(key) or []):
                raise ConfigError(f"独立主机 {hid} 归还前的最后状态仍有本项目在跑任务，请先确认已收尾")
            if any(q.get("project") == pid for q in (reg_by.get(hid) or {}).get("queues") or []):
                raise ConfigError(f"独立主机 {hid} 归还前仍有本项目队列登记，请先移除或确认已清理")
            continue
        if h:
            related_keys.add(home_key(h))
            continue
        reg = reg_by.get(hid) or {}
        home = reg.get("home")
        if not home:
            raise ConfigError(f"主机 {hid} 的 worker 目录未知，暂时无法确认任务和登记已收尾")
        related_keys.add(("host", hid, home.rstrip("/")) if reg.get("standalone") else ("shared", home.rstrip("/")))
    targets = {}
    for key in sorted(related_keys):
        h = home_host(key, active)
        if h is None:
            home = key[-1]
            raise ConfigError(f"worker 目录 {home} 没有在用主机代读，暂时无法确认任务和登记已收尾")
        targets[key] = h
    ssh_targets = {k: v for k, v in targets.items() if host_caps(v).link != "agent"}
    agent_targets = {k: v for k, v in targets.items() if host_caps(v).link == "agent"}
    readings = {}
    if ssh_targets:
        _, ssh_readings = L.gather(ssh_targets, _project_worker_state, lambda key: bool(ssh_targets[key].get("ssh")))
        readings.update(ssh_readings)
    for key, h in agent_targets.items():
        data, err = AG.project_worker_state(h)
        home = key[-1]
        if err or not isinstance(data, dict):
            raise ConfigError(f"未能核实 Agent 主机 {h['id']}（{home}）的任务和登记（{err or '读不到状态'}），请恢复连接后重试")
        regs_list = data.get("regs") if isinstance(data.get("regs"), list) else []
        if any(isinstance(q, dict) and q.get("project") == pid for q in regs_list):
            raise ConfigError("项目仍有队列登记，请先移除登记")
        ovrs = data.get("overrides") if isinstance(data.get("overrides"), list) else []
        if any(isinstance(o, dict) and o.get("target") == pid and o.get("kind") in {"pause", "focus"}
               and (not o.get("until") or o["until"] > time.time()) for o in ovrs):
            raise ConfigError("项目仍有主机上的暂停或优先设置，请先撤销")
        st_row = data.get("status")
        if isinstance(st_row, dict):
            if any(j.get("project") == pid for skey in states for j in st_row.get(skey, []) if isinstance(j, dict)):
                raise ConfigError("worker 仍有本项目在跑或等待的任务，请先确认已收尾")
    for key, (raw, error) in readings.items():
        home = key[-1]
        try:
            if error or not raw:
                raise ValueError("读不到状态")
            registrations, *files = raw.split(SEP + "\n")
            if not files or files[-1].strip():
                raise ValueError("未收到完整的 worker 状态")
            regs = _parse_regs(registrations, strict=True)
            if any(q["project"] == pid for qs in regs.values() for q in qs):
                raise ConfigError("项目仍有队列登记，请先移除登记")
            for part in files[:-1]:
                path, _, body = part.partition("\n")
                hid, name = Path(path).parts[-2:]
                row = json.loads(body)
                if name == "overrides.json" and isinstance(row, list):
                    if any(o.get("target") == pid and o.get("kind") in {"pause", "focus"} and
                           (not o.get("until") or o["until"] > time.time()) for o in row):
                        raise ConfigError("项目仍有主机上的暂停或优先设置，请先撤销")
                elif name == "status.json" and isinstance(row, dict):
                    # 归还主机的等待表和旧字段不再参与调度；若仍记着项目进程，则保留阻断。
                    if hid in active_ids and not all(isinstance(row.get(key), list) for key in states):
                        raise ValueError("在用 worker 的任务列表不完整")
                    keys = states if hid in active_ids else ("running", "external")
                    if any(j.get("project") == pid for key in keys for j in row.get(key, [])):
                        raise ConfigError("worker 仍有本项目在跑或等待的任务，请先确认已收尾")
                else:
                    raise ValueError("无法识别的 worker 状态")
        except ConfigError:
            raise
        except (AttributeError, KeyError, TypeError, ValueError) as e:
            raise ConfigError(f"未能核实 worker 目录 {home} 的任务和登记，请恢复连接或检查状态后重试") from e


_SENT: dict = {}                     # (主机, 文件名) → 上次写给 worker 的内容（变了才写）
_sig = lambda v: {k: x for k, x in v.items() if k != "t"}    # 比内容时不看写的时刻
_CLOCK: dict = {}                    # 主机 → 它的时钟比本机快多少秒（上一轮 fetch 的 date +%s 与本机比）；写给 worker 的时刻按它换算


def clear_sent(hid: str) -> None:
    """清除主机 hid 的已下发缓存与时钟差（外部主机修改 SSH 目标或 data_root/worker_home 或删机时调用，确保新位置收到完整 sched.json 等）。"""
    for k in [k for k in _SENT if k[0] == hid]:
        _SENT.pop(k, None)
    _CLOCK.pop(hid, None)


def _series(h: dict, st: dict, t: float) -> list[dict]:
    """主机曲线（series/<主机>.jsonl，7 天）记这一轮一行，返回近 SHOW_S 的全部行（页面上的点由 _thin 抽稀，gpu_busy 的 24 小时平均用全部行）。"""
    info = st["info"]
    f = state_dir() / "series" / f"{h['id']}.jsonl"
    f.parent.mkdir(parents=True, exist_ok=True)
    mem, pr, busy = info.get("mem") or {}, info.get("press") or {}, st.get("gpu_busy") or {}
    # mem 是工作集，anon 是收不回的内存（放行与内存闸门看它；旧 worker 没有为 None）
    row = {"t": round(t), "mem": round(mem.get("used", 0), 2) if mem else None, "lim": round(mem.get("limit", 0), 2) if mem else None,
           "anon": round(mem["anon"], 2) if mem.get("anon") is not None else None,
           "cpu": info.get("cpu_used"),
           # 主机压力（worker 的 info.press；旧 worker 没有为 None）：CPU 被限流的周期 %、共享盘每次读写 ms、本地盘忙 %
           "thr": pr.get("thr"), "nfs": (pr.get("nfs") or {}).get("ms"), "busy": (pr.get("disk") or {}).get("busy"),
           # 各卡 [已用, 总量, 此刻利用率, 吃满程度近 10 分钟平均（worker 的 gpu_busy.m10，只有保活时按 0，#51）]
           "gpu": [[round(g.get("used") or 0), round(g.get("total") or 0), g.get("util"), (busy.get(g.get("uuid")) or {}).get("m10")]
                   for g in info.get("gpus", [])]}
    append_row(f, row, KEEP_S, t, 3600)                      # 一小时修剪一次
    return read_rows_since(f, t - SHOW_S, ts_key="t")


def _thin(rows: list[dict]) -> list[dict]:
    step = max(1, len(rows) // 360)                          # 页面上最多约 360 个点
    return rows[::step] + ([rows[-1]] if rows and (len(rows) - 1) % step else [])


def gpu_busy(st: dict, rows: list[dict]) -> list[dict]:
    """主机项的 busy（#51）：各卡（info.gpus 的顺序）的「吃满程度」，worker 给的 gpu_busy {now, m10, h1, cov, ka} 加上
    近 24 小时平均 d1 与它覆盖的秒数 d1cov（series 各行的 m10 求平均：每轮的 10 分钟窗口首尾相接，相当于全部 10 秒样本的平均）。
    页面上 utilText 出字；项目快照的主机项照搬（collect._hosts）。"""
    busy, out = st.get("gpu_busy") or {}, []
    for k, g in enumerate((st.get("info") or {}).get("gpus") or []):
        v = [(r["t"], r["gpu"][k][3]) for r in rows if len(r.get("gpu") or []) > k and len(r["gpu"][k]) > 3 and r["gpu"][k][3] is not None]
        out.append({"i": g.get("i", k), **(busy.get(g.get("uuid")) or {}),
                    "d1": round(sum(x[1] for x in v) / len(v), 1) if v else None, "d1cov": round(v[-1][0] - v[0][0]) if v else 0})
    return out


_EXPIRE_ERR = [None]


def _expire(t: float) -> None:
    """到期的项目级暂停、优先：删掉主机清单里那行、记一条（config.expire_sched；worker 自己也跳过过期的）。删不了（如手写成内联表）
    不挡这一轮采集：过期的 sched 本来就不下发，只在服务日志记一次（同一句不重复记）。"""
    try:
        expire_sched(t)
        _EXPIRE_ERR[0] = None
    except ConfigError as e:
        if str(e) != _EXPIRE_ERR[0]:
            _EXPIRE_ERR[0] = str(e)
            log(f"到期的暂停、优先没删掉（不影响生效）：{e}")


def _projects_for_accounts(accts: set[str]) -> set[str]:
    """解析给定账号集合名下全部已登记项目（唯一口径，#481）：
    普通账号取其名下项目；管理员账号含其名下项目与历史无主项目，绝不含未授权他人的私人项目。"""
    if not accts:
        return set()
    want_names: set[str] = set()
    allow_unowned = False
    for u in accts:
        acc = U.account(u)
        if acc:
            want_names.add(acc["name"])
            if acc.get("role") == "admin":
                allow_unowned = True
        else:
            want_names.add(u)
    want_low = {x.lower() for x in want_names}
    out: set[str] = set()
    for pid in registered():
        po = U.owner_of(pid)
        if po is None:
            if allow_unowned:
                out.add(pid)
        elif po in want_names or po.lower() in want_low:
            out.add(pid)
    return out


def _member_allowed_projects(acct: str | None) -> set[str]:
    """自动接入组员服务器持有人账号名下允许保留/放行的项目集合（唯一口径，供 _host_allowed_projects、borrow、fleetops 共用）。"""
    return _projects_for_accounts({acct}) if acct else set()


def _host_allowed_projects(h: dict) -> set[str] | None:
    """独立主机与自动接入组员服务器（#224/#479/#481）允许下发历史/eta/sched 及放行的项目集合：
    - 个人主机（个人独立主机或自动接入组员服务器）：
      - 自动接入组员服务器（member_auto）：仅限持有人本人名下项目；
      - 个人独立主机（含已共享给他人/管理员的个人机）：取机主本人与 host_users(h) 全部授权账号名下项目并集
        （普通账号含其名下项目；管理员账号含其名下与历史无主项目，绝不含未授权他人的私人项目）。
    - 公共固定独立机（is_public_standalone）：
      - 未启用账号库或 users 含 "*"：返回 None（不限）；
      - 否则取全部管理员账号与 host_users(h) 授权账号名下项目并集，确保撤权后 worker 立即停放被撤回成员的待跑队列。
    - 其他非独立公共主机（集群机、借用机）：返回 None（不限）。"""
    c = host_caps(h)
    if c.source == "ephemeral":
        pid = h.get("project")
        return {str(pid)} if pid else set()
    if is_personal_host(h):
        owner = host_owner(h)
        if c.source == "member":
            return _member_allowed_projects(owner)
        accts: set[str] = set()
        if owner:
            accts.add(owner)
        accts.update(host_users(h))
        return _projects_for_accounts(accts)
    if is_public_standalone(h):
        u = host_users(h)
        if "*" in u or not U.any_user():
            return None
        accts = set(U.admins()) | {x for x in u if x}
        return _projects_for_accounts(accts)
    return None


def _host_owner_projects(h: dict) -> list[str] | None:
    """个人共享独立主机上享有非抢占优先权的机主本人项目列表（唯一口径，#481）：
    - 仅对已共享给他人的个人独立主机（is_personal_host 且非 member_auto 且 host_shared_users 非空）返回机主本人名下项目排序列表；
    - 其余主机（纯个人私有机、member_auto、公共机、借用机）返回 None（不下发或显式清除残留）。"""
    if host_caps(h).source == "member" or not is_personal_host(h) or not host_shared_users(h):
        return None
    owner = host_owner(h)
    if not owner:
        return None
    return sorted(_projects_for_accounts({owner}))


def load_board_hist_resets(now: float | None = None) -> list[dict]:
    """读取看板本机保存的历史峰值水印副本（供独立主机 _hist_payload 透传兜底，#300）。"""
    raw = load_json(state_dir() / "hist_reset.json", {})
    rules = raw.get("rules") if isinstance(raw, dict) else []
    return normalize_hist_resets(rules, now=now)


def save_board_hist_reset(project: str, tag: str | None, name: str | None, t: float, *, all_tags: bool = False) -> list[dict]:
    """写入/更新看板本机历史峰值水印副本（与 worker_home/hist_reset.json 同口径去重与 90 天清理，#300/#784）。"""
    cur = load_board_hist_resets(now=t)
    rule = {"project": project, "tag": None if all_tags else tag, "name": None if all_tags else name, "t": t}
    if all_tags:
        rule["all_tags"] = True
    cur.append(rule)
    out = normalize_hist_resets(cur, now=t)
    save_json(state_dir() / "hist_reset.json", {"rules": out})
    return out


HIST_ROW_KEYS = ("min", "ram_peak", "vram_peak", "cores_peak", "oom")    # 用量行带了其中之一才转送（估时与资源峰值要用）
def _hist_key(r: dict) -> tuple:
    """独立机历史转送里的“同类”：(project, tag, base_name, gpu)，每类留最近 RATIO_N 条（#282）。"""
    return (r.get("p"), r.get("tag"), base_name(r.get("n") or ""), r.get("gpu"))


def _hist_add(idx: tuple, rows: list) -> None:
    """独立机历史转送的增量索引（store.usage_index 的 "hist"）：idx = (groups, flat, meta)。
    groups {(来源主机, 同类键): [(-t, 行 id)]} 每台每类只留最近 RATIO_N 条；flat {(来源主机, 项目): [(-t, 行 id, 同类键)]} 是该台该项目各类留下的合在一起、从新到旧排好；
    meta {"pruned": 上次按保留期淘汰的时刻}（_hist_prune）。"""
    groups, flat, _ = idx
    touched = set()
    for rid, src, r in rows:
        if not any(r.get(k) is not None for k in HIST_ROW_KEYS):
            continue
        key = (src, _hist_key(r))
        groups.setdefault(key, []).append((-(r.get("t") or 0), rid))
        touched.add(key)
    for key in touched:
        groups[key].sort()
        del groups[key][RATIO_N:]
    _hist_flat(idx, {(key[0], key[1][0]) for key in touched})


def _hist_flat(idx: tuple, pairs: set) -> None:
    """按 groups 重排这几个 (来源主机, 项目) 的 flat；一类都不剩的去掉。"""
    groups, flat, _ = idx
    for src, p in pairs:
        lst = sorted((nt, rid, key[1]) for key, g in groups.items() if key[0] == src and key[1][0] == p for nt, rid in g)
        if lst:
            flat[(src, p)] = lst
        else:
            flat.pop((src, p), None)


HIST_PRUNE_S = 3600     # 转送索引按保留期淘汰过期项的间隔：表里按保留期删最旧的行不让 usage_index 重建，不淘汰的话过期的类会一直留在内存里


def _hist_prune(idx: tuple, cut: float, t: float) -> None:
    """把结束时刻早于 cut（保留期外）的项从转送索引里去掉，一类都不剩的整类删掉；每 HIST_PRUNE_S 秒至多一次。"""
    groups, _, meta = idx
    if t - meta.get("pruned", 0.0) < HIST_PRUNE_S:
        return
    meta["pruned"] = t
    pairs = set()
    for key in list(groups):
        lst = groups[key]
        keep = [e for e in lst if -e[0] >= cut]
        if len(keep) != len(lst):
            pairs.add((key[0], key[1][0]))
            if keep:
                groups[key] = keep
            else:
                del groups[key]
    _hist_flat(idx, pairs)


def _hist_stream(flat: list, src: str):
    """归并用：给一台的 flat 每条带上来源主机，惰性地出（只走到挑够为止）。"""
    for nt, rid, key in flat:
        yield nt, src, rid, key


def _hist_pick(hid: str, target_pids: set, t: float) -> list[tuple[str, dict]]:
    """独立机 hid 要转送的历史行 [(来源主机, 用量行)]，从新到旧：别的主机上 target_pids 的、30 天内的，每类最近 RATIO_N 条，合计最多 HIST_SHARED_MAX 条。
    各来源的 flat 按（结束时刻从新到旧、主机名、行 id）归并着走，挑够就停，只取回被选中的那几行（store.usage_rows_by_id）；
    挑法与逐行全扫一致（一行能进某类的最近 RATIO_N 条，必在它那台的该类最近 RATIO_N 条里）。取回时行已被删（替换、修剪）就重建索引再挑一次。"""
    cut = t - USAGE_KEEP_S
    for attempt in (0, 1):
        with DB.USAGE_INDEX_LOCK:
            idx = DB.usage_index("hist", lambda: ({}, {}, {}), _hist_add)
            if idx is None:
                return []
            _hist_prune(idx, cut, t)
            flat = idx[1]
            streams = [_hist_stream(flat[(src, p)], src) for src, p in sorted(flat) if src != hid and p in target_pids and flat[(src, p)]]
            counts: dict[tuple, int] = {}
            chosen = []
            for nt, src, rid, key in heapq.merge(*streams):
                if -nt < cut:
                    break
                if counts.get(key, 0) >= RATIO_N:
                    continue
                counts[key] = counts.get(key, 0) + 1
                chosen.append((nt, src, rid))
                if len(chosen) >= HIST_SHARED_MAX:
                    break
        got = DB.usage_rows_by_id(rid for _, _, rid in chosen)
        if all(rid in got and -(got[rid][1].get("t") or 0) == nt for nt, _, rid in chosen):
            return [got[rid] for _, _, rid in chosen]
        DB.usage_index_drop("hist")
        if attempt:
            return [got[rid] for _, _, rid in chosen if rid in got]
    return []


def _hist_payload(h: dict, projects: list[dict], t: float, snap: dict | None = None) -> dict | None:
    """为独立主机裁剪并拼装跨机同类历史载荷 hist_shared.json（唯一实现，#114）：
    只筛选该机已登记队列所属项目（尚无登记时取当前活跃项目）；若该机归属普通用户，强制按其名下项目过滤，绝不泄露他人项目历史。
    按 (project, tag, base_name, gpu) 每类留最近 RATIO_N 条、整份封顶 HIST_SHARED_MAX 条；仅含估时与峰值所需字段。
    挑哪几行走增量索引（_hist_pick、store.usage_index 的 "hist"，#609）：用量表只插入时只读新行，项目过滤每次按本机 target_pids 现做。
    同步透传仅属 target_pids 的历史峰值水印 resets（#300），确保离线独立主机上线后同样尊重最新水印。"""
    c = host_caps(h)
    if c.runner != "worker" or c.home[0] == "shared":
        return None
    hid = str(h["id"])
    snap = snap or {}
    allowed = _host_allowed_projects(h)
    reg_pids = {q.get("project") for r in snap.get("regs") or [] if r.get("host") == hid for q in r.get("queues") or [] if q.get("project")}
    reg_pids.update(q.get("project") for e in snap.get("hosts") or [] if e.get("id") == hid
                    for q in (e.get("status") or {}).get("queues") or [] if q.get("project"))
    reg_pids.update(p["id"] for p in projects if any(ln.get("host") == hid for ln in p.get("lanes") or []))
    if c.source == "ephemeral" and h.get("project"):
        reg_pids.add(str(h["project"]))
    target_pids = reg_pids or {p["id"] for p in projects}
    if allowed is not None:
        target_pids = target_pids & allowed
    had_hist = (hid, "hist_shared.json") in _SENT or (c.link == "agent" and AG.has_put_file(hid, "hist_shared.json"))
    if not target_pids:
        return {"t": round(t), "rows": []} if had_hist else None
    resets = [r for r in load_board_hist_resets(now=t) if r.get("project") in target_pids]
    picked = _hist_pick(hid, target_pids, t)
    rows = []
    for src_hid, r in picked:
        row = {
            "host": src_hid, "t0": r["s"], "t1": r["t"], "project": r["p"], "name": r["n"],
            "min": r.get("min"), "est_min": r.get("est_min"), "tag": r.get("tag"),
            "gpu": r.get("gpu"), "conc": r.get("conc"), "ram_peak": r.get("ram_peak"),
            "vram_peak": r.get("vram_peak"), "cores_peak": r.get("cores_peak"),
            "give": r.get("give"), "oom": r.get("oom"), "rc": r.get("rc"),
            "kind": r.get("kind") or "queue", "gpus": r.get("g") or [],
        }
        if r.get("ngpu") is not None:
            row["ngpu"] = r["ngpu"]
        if r.get("est") is not None:
            row["est"] = r["est"]
        if r.get("cpus") is not None:
            row["cpus"] = r["cpus"]
        for k in ("v_back", "v_tail"):         # GPU 段（#582）：独立主机的 vram_tail_ok 按 v_back 判同类能不能让出显存
            if r.get(k) is not None:
                row[k] = r[k]
        if r.get("root"):
            row["root"] = r["root"]
        if r.get("queue"):
            row["queue"] = r["queue"]
        if r.get("st") == "stop":
            row["requeued"] = True
        rows.append(row)
    rows.sort(key=lambda x: (x.get("t1") or 0, x.get("host") or "", x.get("name") or ""))
    if not rows and not resets and not had_hist:
        return None
    payload = {"t": round(t), "rows": rows}
    if resets:
        payload["resets"] = resets
    return payload


def _deps_board_payload(
    h: dict,
    board_deps: dict | None,
    projects: list[dict],
    t: float,
    snap: dict | None = None,
    *,
    caps: CP.HostCaps | None = None,
) -> dict | None:
    """为目标主机裁剪并拼装看板中转跨主机依赖快照 deps_board.json（唯一实现，#690 X1 / #731）：
    - 按 host_caps(h).home 剔除同共享域任务（纯单共享盘集群零载荷零写盘；无共享盘主机接收全集群外部任务；共享盘主机接收独立/Agent/Colab/异域共享盘上游）；
    - 按本机已登记/在跑项目及 todo[].deps 跨项目依赖收口 target_pids，对 _host_allowed_projects(h) 非 None 主机强制交集过滤防隐私泄露；
    - 优先保留全部 pending 与本机显式依赖项，再按 t1 倒序填充终态至 DEPS_BOARD_MAX；
    - 全量时间字段用 _CLOCK 整分钟偏移 skew_m 换算至目标机时钟，eta 按 60s 取整，非空时附 5 分钟保活刷新桶 r。"""
    c = host_caps(h) if caps is None else caps
    if c.runner != "worker":
        return None
    hid = str(h["id"])
    snap = snap or {}
    board_deps = board_deps or {}
    all_jobs = board_deps.get("jobs") or {}
    all_lanes = board_deps.get("lanes") or []

    allowed = _host_allowed_projects(h)
    reg_pids: set[str] = {
        str(q["project"])
        for r in snap.get("regs") or []
        if str(r.get("host") or "") == hid
        for q in r.get("queues") or []
        if q.get("project")
    }
    dep_pids: set[str] = set()
    dep_keys: set[tuple[str, str]] = set()
    for e in snap.get("hosts") or []:
        if str(e.get("id") or "") != hid:
            continue
        st = e.get("status") or {}
        for q in st.get("queues") or []:
            if q.get("project"):
                reg_pids.add(str(q["project"]))
        for ln in st.get("todo") or []:
            if ln.get("project"):
                reg_pids.add(str(ln["project"]))
            for ds in (ln.get("deps") or {}).values():
                for d in ds or ():
                    if isinstance(d, (list, tuple)) and len(d) >= 2 and d[0] and d[1]:
                        dp, dn = str(d[0]), str(d[1])
                        dep_pids.add(dp)
                        dep_keys.add((dp, dn))
    reg_pids.update(str(p["id"]) for p in projects if any(str(ln.get("host") or "") == hid for ln in p.get("lanes") or []))

    target_pids = (reg_pids | dep_pids) or {str(p["id"]) for p in projects if p.get("id")}
    # 沿活跃外部车道扩展最多 2 跳跨项目依赖（正向找上游 + 反向找跨项目等待者），确保跨项目跨机成环与 dep_waiters 均完整可见
    for _ in range(2):
        added = set()
        for ln in all_lanes:
            lp = ln.get("project")
            if lp in target_pids:
                for ds in (ln.get("deps") or {}).values():
                    for d in ds or ():
                        if isinstance(d, (list, tuple)) and len(d) >= 2 and d[0]:
                            dp = str(d[0])
                            if dp not in target_pids:
                                added.add(dp)
            elif lp and lp not in target_pids:
                for ds in (ln.get("deps") or {}).values():
                    if any(isinstance(d, (list, tuple)) and len(d) >= 2 and str(d[0]) in target_pids for d in (ds or ())):
                        added.add(str(lp))
                        break
        if not added:
            break
        target_pids |= added

    if allowed is not None:
        target_pids = target_pids & allowed

    skew = _CLOCK.get(hid)
    if skew is None:
        skew = next((e.get("clock_skew") for e in snap.get("hosts") or []
                     if str(e.get("id") or "") == hid and isinstance(e.get("clock_skew"), (int, float))
                     and not isinstance(e.get("clock_skew"), bool)), 0)
    skew_m = round(skew / 60) * 60 if abs(skew) >= 60 else 0
    had_deps = (hid, "deps_board.json") in _SENT or (c.link == "agent" and AG.has_put_file(hid, "deps_board.json"))

    if not target_pids:
        return {"v": 1, "t": round(t + skew_m), "jobs": {}, "lanes": []} if had_deps else None

    pend_items: list[tuple[tuple[str, str], dict]] = []
    ref_done_items: list[tuple[tuple[str, str], dict]] = []
    other_done_items: list[tuple[tuple[str, str], dict]] = []
    for k, item in all_jobs.items():
        pid = k[0]
        if pid not in target_pids:
            continue
        if item.get("host") == hid or item.get("home") == c.home:
            continue
        st = item.get("st")
        if st == "pending":
            pend_items.append((k, item))
        elif st in ("done", "failed"):
            if k in dep_keys:
                ref_done_items.append((k, item))
            else:
                other_done_items.append((k, item))

    other_done_items.sort(key=lambda kv: (not kv[1].get("from_snap"), -(kv[1].get("t1") or 0.0), kv[0][0], kv[0][1]))
    chosen = pend_items + ref_done_items
    rem = max(0, DEPS_BOARD_MAX - len(chosen))
    if rem > 0 and other_done_items:
        chosen.extend(other_done_items[:rem])

    st_code = {"done": "d", "failed": "f", "pending": "p"}
    jobs_out: dict[str, dict[str, dict]] = {}
    selected_pending: set[tuple[str, str]] = set()
    for (pid, nm), item in sorted(chosen, key=lambda kv: kv[0]):
        st = item["st"]
        entry: dict = {"s": st_code[st], "h": item.get("host") or ""}
        if st == "pending":
            selected_pending.add((pid, nm))
            if item.get("eta") is not None:
                entry["e"] = round((float(item["eta"]) + skew_m) / 60) * 60
            if item.get("held"):
                entry["held"] = item["held"]
            if item.get("st_t") is not None:
                entry["st"] = round(float(item["st_t"]) + skew_m)
        else:
            if item.get("t1") is not None:
                entry["t1"] = round(float(item["t1"]) + skew_m)
        jobs_out.setdefault(pid, {})[nm] = entry

    lanes_out: list[dict] = []
    for ln in all_lanes:
        pid = ln.get("project")
        if pid not in target_pids or ln.get("host") == hid or ln.get("home") == c.home:
            continue
        jlist = ln.get("jobs") or []
        if not any((pid, n) in selected_pending for n in jlist):
            continue
        row: dict = {"p": pid, "h": ln.get("host") or "", "jobs": list(jlist)}
        if ln.get("deps"):
            row["deps"] = ln["deps"]
        if ln.get("deps_any"):
            row["deps_any"] = ln["deps_any"]
        if ln.get("deps_typed"):
            row["da"] = 1
        if (ln.get("par") or 1) > 1:
            row["par"] = int(ln["par"])
        if ln.get("held"):
            row["held"] = ln["held"]
        lanes_out.append(row)
    lanes_out.sort(key=lambda x: (x["p"], x["h"], tuple(x["jobs"])))

    if not jobs_out and not lanes_out:
        return {"v": 1, "t": round(t + skew_m), "jobs": {}, "lanes": []} if had_deps else None

    return {
        "v": 1,
        "t": round(t + skew_m),
        "r": int(t // DEPS_BOARD_REFRESH_S),
        "jobs": jobs_out,
        "lanes": lanes_out,
    }


def _to_worker(projects: list[dict], t: float, sw: dict, snap: dict | None = None, *,
               pool_map: dict[str, dict] | None = None, fcfg: dict | None = None,
               board_deps: dict | None = None):
    """给 worker 的文件（eta.json、sched.json、returned.json；独立机另带 hist_shared.json；overview.fetch 变了才写）：运行中任务的预计结束（项目看板按日志进度算的）给 worker 推演，
    整分钟取整，免得每轮都写。写的时刻 t 是 worker 拿来与任务开始时刻（服务器时钟）比的，按这台的时钟差换算（第一轮还不知道，按本机的）。
    returned.json 是主机清单里已归还的主机（host return，平台上关了机的自用主机也标成归还）：它们放行、认领着的行由别的主机代收（#25、#581）。
    sched.json 是这一轮读的调度设置 sw（config.sched：权重与项目级的暂停、优先；collect 加上 owner：各项目算在谁名下，#23）；
    属于共有算力池的主机另带该池标识 pool（#498，供 worker 区分池内/池外机）与成员主机 pool_hosts（份额只算它们的用量，#683），配了 member_weights 的另带 person_weight（键为 share_key 短哈希，与 owner 对齐，#455）；
    直接借用机外援共有算力池共享清单（claim 含池来源）时同步下发外援池的 person_weight（外援多池按池 GPU/主机数加权），但不下发 pool 与 pool_hosts，保留借用机用量不计入池内份额的既有设计（#683、#800）；其余池外主机维持均分且不下发 pool；
    要领共享清单的另带 claim：从哪几个池的共享清单逐行认领（pool.claim_sources，#671：池内成员领自己池的，同共享盘借来的主机领借用项目的，归还阶段起去掉）；
    独立主机（或配了磁盘水位/配额的主机）另随 sched.json 下发 standalone、disk_warn_gb、disk_stop_gb、disk_quota_gb（改配置免重启 worker 即时生效）。"""
    prog = {(p["id"], j["id"]): j for p in projects for j in p.get("running") or []}
    jobs = {f"{p}|{j}": round(x["eta_ts"] / 60) * 60 for (p, j), x in prog.items() if x.get("eta_ts")}
    by_prog = sorted(f"{p}|{j}" for (p, j), x in prog.items() if x.get("eta_ts") and eta_by_progress(x.get("eta_source")))
    all_h = user_hosts()
    gone_ids = sorted({str(h["id"]) for h in all_h if h.get("returned")})
    gone = {"hosts": gone_ids}
    if board_deps is None:
        host_homes = {str(h["id"]): host_caps(h, pool_map=pool_map).home for h in all_h if h.get("id")}
        board_deps = WA.board_deps_snapshot(
            snap, prog=prog, t=t, since_t=t - USAGE_KEEP_S,
            returned_ids=set(gone_ids), host_homes=host_homes, host_skews=dict(_CLOCK),
        )
    if pool_map is None:
        try:
            pool_map = pools()
        except ConfigError:
            pool_map = {}
    pw_by_pool = {pid: F.pool_person_weights(p.get("member_weights") or {}, fcfg)
                  for pid, p in (pool_map or {}).items() if p.get("member_weights")}
    caps = {str(e.get("id")): (e.get("status") or {}).get("caps") or () for e in (snap or {}).get("hosts") or []}
    regs = (snap or {}).get("regs") or []
    borrow_st: list = []                  # 借用的要还状态（borrow.json）与项目可用范围：有借来的主机时才读，一轮一次
    scopes: dict = {}

    def returning(hid: str) -> bool:
        if not borrow_st:
            borrow_st.append(load_json(state_dir() / "borrow.json", {}) or {})
        return bool((borrow_st[0].get(hid) or {}).get("returning"))

    def scope(p: str) -> dict:
        if p not in scopes:
            scopes[p] = PJ.compute_scope(p, pool_map=pool_map)
        return scopes[p]

    def for_host(h: dict) -> dict:
        sh = dict(sw)
        sh.pop("person_weight", None)
        sh.pop("pool", None)
        sh.pop("owner_projects", None)
        hc = host_caps(h, pool_map=pool_map)
        standalone = hc.home[0] != "shared"
        is_member = hc.source == "member"
        is_eph = hc.source == "ephemeral"
        hp = None
        if not standalone and not is_member:
            hp = host_pool(h["id"], pool_map)
            if hp:
                sh["pool"] = hp["id"]
                sh["pool_hosts"] = sorted(str(x) for x in hp["hosts"])   # 池的份额只算池成员主机（#683）
                if pw_by_pool.get(hp["id"]):
                    sh["person_weight"] = dict(pw_by_pool[hp["id"]])
        allowed = _host_allowed_projects(h)
        if allowed is not None:
            # 个人主机与受白名单约束的公共固定独立机：eta.json 与 sched.json 仅保留获准项目，并随 sched.json 下发 allowed_projects 硬隔离
            for k in ("weight", "pause", "focus", "owner"):
                if isinstance(sh.get(k), dict):
                    sh[k] = {p: v for p, v in sh[k].items() if p in allowed}
            h_jobs = {k: v for k, v in jobs.items() if k.partition("|")[0] in allowed}
            h_prog = [k for k in by_prog if k.partition("|")[0] in allowed]
            sh["allowed_projects"] = sorted(allowed)
        else:
            h_jobs, h_prog = jobs, by_prog
            if standalone or is_member:
                sh["allowed_projects"] = None
        owner_projs = _host_owner_projects(h)
        if owner_projs is not None:
            sh["owner_projects"] = owner_projs
        elif standalone:
            sh["owner_projects"] = None
        if standalone:
            sh["standalone"] = True
        is_borrow = PJ._is_direct_borrow(h)
        claim = PO.claim_sources(h, pool_map or {}, regs, caps=caps.get(str(h["id"])) or (),
                                 returning=is_borrow and returning(str(h["id"])), scope=scope)
        if claim:                         # 不领的不写：worker 没有 claim 又没有 pool 就不领（core.shared_sources）
            sh["claim"] = claim
            if not standalone and not is_member and not hp and is_borrow:
                claim_pids = [str(c["pool"]) for c in claim
                              if c.get("pool") and c["pool"] != PO.DOMAIN and c["pool"] in (pool_map or {})]
                if len(claim_pids) == 1:
                    if pw_by_pool.get(claim_pids[0]):
                        sh["person_weight"] = dict(pw_by_pool[claim_pids[0]])
                elif len(claim_pids) > 1 and any(pw_by_pool.get(pid) for pid in claim_pids):
                    sub_pm = {pid: pool_map[pid] for pid in claim_pids}
                    eff = _sched_person_weights((snap or {}).get("hosts") or [], sub_pm, fcfg, None)
                    pw_eff = {k: round(v, 3) for k, v in eff.items() if abs(v - 1.0) >= 1e-9}
                    if pw_eff:
                        sh["person_weight"] = pw_eff
        for k in ("disk_warn_gb", "disk_stop_gb", "disk_quota_gb"):
            if h.get(k) is not None:
                sh[k] = h[k]
        # 独立主机或配置了 cpu_quota/mem_quota_gb/vram_quota_gb 时显式下发（清空为 null 也能覆盖启动环境变量）
        if standalone or h.get("cpu_quota") is not None:
            sh["cpu_quota"] = h.get("cpu_quota")
        if standalone or h.get("mem_quota_gb") is not None:
            sh["mem_quota_gb"] = h.get("mem_quota_gb")
        if standalone or h.get("vram_quota_gb") is not None:
            sh["vram_quota_gb"] = h.get("vram_quota_gb")
        # 独立主机或显式配置了 allow_shared_gpu / mps_vram_gb 时随 sched.json 下发（改配置免重启 worker 即时生效，#114）
        if standalone or "allow_shared_gpu" in h:
            sh["allow_shared_gpu"] = bool(h.get("allow_shared_gpu"))
        if standalone or h.get("mps_vram_gb") is not None:
            sh["mps_vram_gb"] = h.get("mps_vram_gb")
        # 外租短租主机（配置了 lease_until 的非 SCM 主机）与临时 Agent 主机（24h TTL）自动下发到期前安全缓冲截止（#421/#739），复用唯一 deadline 准入机制；
        # 目标主机与看板存在分钟级时钟偏差（_CLOCK）时按整分钟换算到目标主机时钟，避免提前停放或放行跑不完的任务，同时防秒级抖动重写
        if is_eph:
            raw_te = h.get("ttl_end")
            if raw_te is None and h.get("started_at") is not None:
                raw_te = EP.ttl_end(h.get("started_at"))
            if isinstance(raw_te, (int, float)) and not isinstance(raw_te, bool):
                skew = _CLOCK.get(h["id"], 0)
                sh["lease_deadline"] = round(float(raw_te)) + (round(skew / 60) * 60 if abs(skew) >= 60 else 0)
        elif host_platform(h) != "scm" and h.get("lease_until"):
            dl = lease_deadline(h.get("lease_until"))
            if dl is not None:
                skew = _CLOCK.get(h["id"], 0)
                sh["lease_deadline"] = dl + (round(skew / 60) * 60 if abs(skew) >= 60 else 0)
        out = {"eta.json": {"t": round(t + _CLOCK.get(h["id"], 0)), "jobs": h_jobs, "prog": h_prog},
               "sched.json": sh, "returned.json": {"hosts": []} if standalone else gone}
        hp = _hist_payload(h, projects, t, snap)
        if hp is not None:
            out["hist_shared.json"] = hp
        dp = _deps_board_payload(h, board_deps, projects, t, snap)
        if dp is not None:
            out["deps_board.json"] = dp
        return out
    return prog, for_host


def _carry_dep_last(e: dict, prev: dict | None, t: float) -> None:
    """主机本轮超时或 status.json 暂不可读时，沿用 prev 中宽限期（DEP_STALE_S）内最后有效的 todo 与时钟偏差，
    防止跨轮采集与下发路径退回 SQLite 历史旧 done 提前放行跨主机下游（#731）；由 users._clean_host 剥离，绝不暴露到 HTTP 视图。"""
    if not isinstance(prev, dict):
        return
    if e.get("clock_skew") is None and isinstance(prev.get("clock_skew"), (int, float)) and not isinstance(prev.get("clock_skew"), bool):
        e["clock_skew"] = prev["clock_skew"]
    if e.get("status") is not None or e.get("stopped") or prev.get("stopped"):
        return
    pst = prev.get("status") if isinstance(prev.get("status"), dict) else None
    if pst is not None and pst.get("t"):
        pskew = prev.get("clock_skew")
        if not isinstance(pskew, (int, float)) or isinstance(pskew, bool):
            pskew = _CLOCK.get(e["id"], 0.0)
        st_t = float(pst["t"]) - float(pskew)
        todo = [ln for ln in (pst.get("todo") or []) if isinstance(ln, dict) and ln.get("project") and ln.get("jobs")]
        if todo and t - st_t <= DEP_STALE_S:
            dl_entry: dict = {"st_t": st_t, "todo": todo}
            if pst.get("caps"):
                dl_entry["caps"] = list(pst["caps"])
            e["dep_last"] = dl_entry
            return
    dl = prev.get("dep_last")
    if isinstance(dl, dict) and dl.get("todo") and isinstance(dl.get("st_t"), (int, float)):
        if t - float(dl["st_t"]) <= DEP_STALE_S:
            e["dep_last"] = dl


def _host_entry(h: dict, raw: str | dict | None, err: str | None, lan_off: bool, prev: dict | None, sd: Path, t: float,
                *, pool_map: dict[str, dict] | None = None) -> dict:
    """一台主机这轮采到的：拆 fetch 读回的几段（或 Agent 同步的结构化字典），事件与用量存进本机记录。
    error 是连不上（进掉线判定）；status_error 是连上了但 status.json 读不出（半行、坏文件），页面另标，不算掉线；
    lan_off 是这轮没连（远程主机、本机不在内网），error 里是给页面看的那句话，状态沿用上一次采到的 prev。"""
    hc = host_caps(h, pool_map=pool_map)
    pk, standalone = host_platform(h), hc.home[0] == "local"
    is_ma = hc.source == "member"
    e = {"id": h["id"], "label": h.get("label", h["id"]), "transport": host_transport(h), "error": err, "status_error": None, "status": None, "log": [], "done": [],
         "lan_off": lan_off, "worker_alive": None, "auto": h.get("worker") == "auto",
         "member_account": member_owner(h), "member_holder": h.get("member_holder"),
         "platform_kind": pk, "share": host_share(h), "standalone": standalone,
         "host_kind": host_kind(h), "shared_count": len(host_shared_users(h)),
         "owner": h.get("owner"), "data_root": h.get("data_root"), "worker_home": h.get("worker_home"),
         "borrow": dict(h["borrow"]) if isinstance(h.get("borrow"), dict) else None,
         "lease_until": h.get("lease_until"), "lease_days": h.get("lease_days"),
         "allow_outside_root": bool(h.get("allow_outside_root")),
         "disk_warn_gb": h.get("disk_warn_gb"), "disk_stop_gb": h.get("disk_stop_gb"), "disk_quota_gb": h.get("disk_quota_gb"),
         **({"cpu_quota": h.get("cpu_quota"), "mem_quota_gb": h.get("mem_quota_gb"), "vram_quota_gb": h.get("vram_quota_gb"),
             "mps_vram_gb": h.get("mps_vram_gb"), "allow_shared_gpu": bool(h.get("allow_shared_gpu"))} if standalone else {}),
         "platform": {"job": h.get("platform_job")} if pk == "scm" and h.get("platform") else None}
    if lan_off and prev:
        e.update({k: v for k, v in prev.items() if k in ("status", "log", "done", "clock", "clock_skew", "stopped", "series", "dep_last")})
    if raw is None:
        e["stopped_blocks"] = stopped_blocks_relaunch(e.get("stopped"), is_member=is_ma)
        _carry_dep_last(e, prev, t)
        CP.attach_caps(e, h, pool_map=pool_map)
        return e
    if isinstance(raw, dict):
        e["status"] = raw.get("status") if isinstance(raw.get("status"), dict) else None
        e["status_error"] = raw.get("status_error")
        e["log"] = [l for l in (raw.get("log") or []) if isinstance(l, str) and l.strip()]
        e["done"] = [r for r in (raw.get("usage") or []) if isinstance(r, dict)]
        clk = raw.get("clock")
        e["clock"] = int(clk) if isinstance(clk, int) and not isinstance(clk, bool) else None
        e["worker_alive"] = raw["worker_alive"] if isinstance(raw.get("worker_alive"), bool) else None   # Agent 只在状态过期时核对（#599），旧版 Agent 不带
        if e["clock"]:
            e["clock_skew"] = e["clock"] - round(t)
            _CLOCK[h["id"]] = e["clock_skew"]
        e["stopped"] = (raw.get("stopped") or "").strip() or None
        e["stopped_blocks"] = stopped_blocks_relaunch(e["stopped"], is_member=is_ma)
        _keep_log(sd, h["id"], [r for r in (raw.get("events") or []) if isinstance(r, dict)], t)
        _keep_usage(sd, h["id"], e["done"], t, {g["uuid"]: g["i"] for g in ((e["status"] or {}).get("info") or {}).get("gpus") or []})
        e["done"] = e["done"][-60:]
        _carry_dep_last(e, prev, t)
        CP.attach_caps(e, h, pool_map=pool_map)
        return e
    parts = raw.split(SEP + "\n")
    try:
        e["status"] = json.loads(parts[0]) if parts[0].strip() else None
    except ValueError:
        e["status_error"] = "status.json 解析不了"
    e["log"] = [l for l in (parts[1] if len(parts) > 1 else "").splitlines() if l.strip()]
    e["done"] = parse_rows(parts[2] if len(parts) > 2 else "")
    e["clock"], e["worker_alive"] = _clock_alive(parts[3] if len(parts) > 3 else "")
    if e["clock"]:
        e["clock_skew"] = e["clock"] - round(t)
        _CLOCK[h["id"]] = e["clock_skew"]
    e["stopped"] = (parts[5] if len(parts) > 5 else "").strip() or None   # 停用标记：是否阻断自动拉起统一由 stopped_blocks_relaunch 判定
    e["stopped_blocks"] = stopped_blocks_relaunch(e["stopped"], is_member=is_ma)
    if len(parts) > 6 and not standalone:
        DK.absorb(parts[6], t)
    _keep_log(sd, h["id"], parse_rows(parts[4] if len(parts) > 4 else ""), t)    # worker 的事件进记录（页面经 records 读）
    _keep_usage(sd, h["id"], e["done"], t, {g["uuid"]: g["i"] for g in ((e["status"] or {}).get("info") or {}).get("gpus") or []})
    e["done"] = e["done"][-60:]
    _carry_dep_last(e, prev, t)
    CP.attach_caps(e, h, pool_map=pool_map)
    return e


def worker_slow(e: dict) -> bool:
    """worker 慢的唯一判定（#599）：状态不新鲜（或还没有状态），但这一轮采集核实 worker 进程还在（worker_alive，fetch 的 _alive_sh 或 Agent 的 ls）。
    连不上、状态读不出、本机不在内网（沿用旧数据，没核实进程）都不算。worker_up 仍只表示状态新鲜（调度判断照旧不信旧状态）；
    慢的不自动拉起（config.relaunch_state 的 slow），页面写「worker 慢」不写「worker 不在」。"""
    return (e.get("worker_alive") is True and not e.get("worker_up") and not e.get("error")
            and not e.get("status_error") and not e.get("lan_off"))


def _annotate(e: dict, h: dict, projects: list[dict], prog: dict, colors: dict, t: float) -> None:
    """按 worker 状态补页面要的：状态新旧（按主机自己的时钟）、任务链到项目页与配色、运行中任务的进度、资源曲线、本地盘开机以来的新写入（lw）。"""
    st = e["status"]
    if not st:
        e["worker_slow"] = worker_slow(e)
        return
    sg = st.get("storage") or {}
    e["lw"] = None if host_caps(h).home[0] != "shared" else F.local_writes((st.get("info") or {}).get("rootfs"), sg.get("wrote"), sg.get("own"))   # 借来的主机上 scan 只数借来以后的（归还确认列它）
    e["work_disk"] = DK.host_work_disk(e, h, t) if e.get("standalone") else None
    now = e.get("clock") or t
    e["age"] = now - st.get("t", 0)
    e["worker_up"] = e["age"] < STALE_S
    e["worker_slow"] = worker_slow(e)
    ids = {p["id"] for p in projects}
    for j in st["running"] + st["external"] + st["waiting"] + e["done"]:
        if j.get("project"):                  # worker 写的项目 id（就是看板的）：看板上有这个项目就链到项目页
            j["link"] = j["project"] if j["project"] in ids else None
            pick_color(colors, j["project"])
    # 等待/排队条目的状态短码与所需卡数统一由唯一实现 worker.pure.wait_state / waiting_gpu_n 在服务端补齐（#859），前端不做平行推断
    for w in st["waiting"]:
        if isinstance(w, dict):
            if w.get("state") not in WAIT_STATE_MAP:
                w["state"] = wait_state(w)
            if w.get("gpu_n") is None:
                gn = waiting_gpu_n(w)
                if gn is not None:
                    w["gpu_n"] = gn
    for j in st["running"] + st["external"]:
        pj = prog.get((j.get("project"), j.get("name")))
        if pj:
            j["prog"] = {k: v for k, v in pj.items() if k != "id"}
    sg = st.get("storage") or {}
    for p in list((sg.get("projects") or {}).values()) + list(sg.get("local") or {}):
        pick_color(colors, p)
    if st.get("info") and not e["lan_off"]:   # 离线时沿用的旧状态不写进曲线，也不出平均利用率
        # worker 不在（状态过期，与 worker_up 同一门槛）：状态里的平均值是停机前的，不记进曲线、不出 busy（页面与 gpu_idle 退回探针此刻值，#54 审查）
        rows = _series(h, st if e["worker_up"] else dict(st, gpu_busy={}), t)
        e["series"] = _thin(rows)
        if e["worker_up"]:
            e["busy"] = gpu_busy(st, rows)


def _voided(hosts: list[dict], t: float) -> list[dict]:
    """停下重排的任务（作废、被挤掉（对方或同卡让出显存的任务回卡）、跟着成组的同伴停下）给 labmon wait 的消息（近一天的）；job 是 [项目, 任务]，labmon wait --job 按它认等的任务被作废。"""
    how = {"squeeze": "被挤掉", "gang": "跟着成组的同伴停下"}
    return [{"key": f"void:{e['id']}:{v['name']}:{v['t']}", "projects": [v["project"]] if v.get("project") else None, "job": [v.get("project"), v["name"]],
             "msg": f"{e['label']} 上的 {v['name']} " + how.get(v.get("how"), "作废") + f"：{v['why']}，"
             + ("已重新排队" if v.get("kind") != "slot" else "单元已停下，要重新申请")}
            for e in hosts for v in (e.get("status") or {}).get("voided") or [] if t - v["t"] < 86400]


def _cycle_wakes(hosts: list[dict]) -> list[dict]:
    """各在线主机中出现 dep == "cycle" 的死锁项，按 (项目, 逻辑主机, 清单) 聚合为项目级 wake 消息（#334、#869）。
    共享清单（status.shared_lists）统一归并到逻辑宿主 source_host(pool)（pool:<id> 或 domain），
    与项目快照及 waits._lane_cycle_alerts 生成完全一致的 cycle_wake_key，防止多成员机或全局/项目双链路重复唤醒。
    不限 host 过滤条件，确保无论 labmon wait 是否只盯住下游车道或末尾任务，只要项目任意已登记车道出现死锁都能主动唤醒。"""
    grouped: dict[tuple[str, str, str], dict] = {}
    for e in hosts:
        if not e.get("worker_up", True):
            continue
        st = e.get("status") or {}
        hid = str(e.get("id") or "")
        hlabel = e.get("label") or hid
        shared_src = {
            list_path(x.get("root"), x.get("jobs")): x.get("pool")
            for x in st.get("shared_lists") or []
            if x.get("root") and x.get("jobs") and x.get("pool")
        }
        for w in st.get("waiting") or []:
            if w.get("dep") != "cycle":
                continue
            proj = w.get("project")
            if not proj:
                continue
            root, queue, name = w.get("root"), w.get("queue"), w.get("name")
            loc = list_path(root, queue) if root and queue else (name or "")
            sid = shared_src.get(loc)
            if sid:
                lane_host = source_host(sid)
                lane_label = DOMAIN_LABEL if sid == DOMAIN else f"{POOL_LABEL} {sid}"
            else:
                lane_host = hid
                lane_label = hlabel
            gk = (proj, lane_host, loc)
            g = grouped.setdefault(gk, {"project": proj, "host": lane_host, "label": lane_label, "root": root, "queue": queue,
                                        "names": [], "why": w.get("why") or ""})
            if name and name not in g["names"]:
                g["names"].append(name)
            if not g["why"] and w.get("why"):
                g["why"] = w["why"]
    out: list[dict] = []
    for g in grouped.values():
        names = sorted(g["names"])
        who = "、".join(names[:3]) + (f" 等 {len(names)} 个任务" if len(names) > 3 else "")
        q_desc = g["queue"] or (names[0] if names else "队列")
        key = cycle_wake_key(g["host"], g["root"], g["queue"], names)
        out.append({
            "key": key,
            "projects": [g["project"]],
            "msg": f"{g['label']} 的 {q_desc} 出现依赖死锁" + (f"（{who}）" if who else "") + f"：{g['why']}",
        })
    return out


def _notices(hosts: list[dict], hcfg: dict, t: float, per_host: dict | None = None,
             groups: dict[str, list[str]] | None = None,
             per_user: dict[str, list[str]] | None = None,
             user_groups: dict[str, dict[str, list[str]]] | None = None,
             host_active: dict[str, list[str]] | None = None) -> tuple[list[str], list[dict], dict, dict, dict | None]:
    """采完各台后的判定：连通与租期（health）、预备续租、借用、共享盘、组内服务器。后三样出错不影响全局页。
    返回 (提醒, wake, 共享盘, 组内服务器, 组内配置)；wake 另有作废的任务（_voided）与页面上的改动（records.told）。per_host 见 health。
    groups（可选）：按推送类别拆分（host_lease / fleet_ops），供 serve.Overview.once 按类别推送。
    user_groups（可选）：按推送类别拆分的定向用户推送（如共享盘个人超线/暴涨归 project_alert，#489）。
    host_active（可选）：各主机最近一次在线时的活跃项目集合（含 slot 单元申请，供掉线当轮按需推送回退，#489）。"""
    cfg, cfg_err = None, None
    try:
        cfg = F.conf()
    except Exception as x:  # noqa: BLE001 — fleet 配置异常降级，不影响工作台主流程
        cfg_err = x
    fleet_ids = {str(s["id"]) for s in (cfg or {}).get("servers") or [] if s.get("id")}
    host_msgs = health(hosts, hcfg, t, per_host=per_host, fleet_ids=fleet_ids, per_user=per_user, host_active=host_active)
    host_msgs += R.check(hosts, hcfg, t, busy=set(FO.busy()))     # 预备续租：到期前自动预备、判断能否续租（正在做平台操作的不预备）
    ops_msgs: list[str] = []
    try:
        msgs, wake = B.check(hosts, t)                # 借来的主机：补齐指令、到点提醒、跑完归还；wake 给 labmon wait
    except Exception as x:  # noqa: BLE001
        msgs, wake = [f"借用的检查出错：{x}"], []
    ops_msgs += msgs
    disk_per_user: dict[str, list[str]] = {}
    try:
        disk, msgs = DK.update(hosts, t, per_user=disk_per_user if user_groups is not None else None)   # 共享盘：总量、按人与目录的用量、增量与告警
    except Exception as x:  # noqa: BLE001
        disk, msgs = {"error": f"共享盘数据读不了：{x}"}, []
    ops_msgs += msgs
    if user_groups is not None and disk_per_user:
        bucket = user_groups.setdefault("project_alert", {})
        for acct, umsgs in disk_per_user.items():
            if umsgs:
                bucket.setdefault(acct, []).extend(umsgs)
    try:
        if cfg_err is not None:
            raise cfg_err
        if cfg:
            F.record_mine(FB.usage_hosts(cfg, hosts), t, cfg)    # 自用主机与公共固定机的使用记录：样本取这一轮的 worker 状态（与组内服务器的小时行同一套）
    except Exception as x:  # noqa: BLE001
        ops_msgs.append(f"自用主机的使用记录没记上：{x}")
    if groups is not None:
        groups.setdefault("host_lease", []).extend(host_msgs)
        groups.setdefault("fleet_ops", []).extend(ops_msgs)
    notices = host_msgs + ops_msgs
    try:
        fleet = FV.view(hosts, t)                     # 组内服务器：fleet 线程探到的现状（这里不连 ssh）
    except Exception as x:  # noqa: BLE001
        fleet = {"error": f"组内服务器数据读不了：{x}", "servers": [], "mine": []}
    return notices, wake + R.wakes(t) + _voided(hosts, t) + told(t), disk, fleet, cfg     # told：页面上的改动（搬、移除登记，恢复、暂停项目；#121）；R.wakes：续租完成恢复排任务（#319）


def _build_sched_ctx(projects: list[dict], t: float) -> tuple[dict, dict, dict, dict]:
    """构造本轮调度设置上下文 (sw, pool_map, fcfg, people)，供 collect() 与 push_host_sched() 共用（唯一实现）。"""
    sw = sched(t)
    try:
        fcfg = F.conf() or {}
    except Exception:  # noqa: BLE001  [fleet] 写错了：_notices 照样报这条错；认人按没有 [fleet] 降级（账号库的绑定照用），不挡整轮采集与调度设置的下发
        fcfg = {}
    people = F.project_people(sorted({*registered(), *(p["id"] for p in projects)}), fcfg)
    sw = dict(sw, owner={p: F.share_key(n) for p, n in people.items()}) if people else sw
    pm_init: dict = {}
    try:
        pm_init = pools()
    except ConfigError:
        pm_init = {}
    return sw, pm_init, fcfg, people


def push_host_sched(h: dict, *, ssh_fn=None, timeout: int = 20) -> tuple[bool, str]:
    """立即计算并将单台主机的最新 sched.json（含 allowed_projects / owner_projects）同步落盘到目标机（#481）：
    确保撤回共享/授权并勾选强停时，worker 在处理 kills.json 之前已读到新白名单，绝不因释放槽位误放行被撤回者的后续排队任务。"""
    t = time.time()
    hid = str(h["id"])
    sw, pm_init, fcfg, _ = _build_sched_ctx([], t)
    old = snapshot()
    _, put_for = _to_worker([], t, sw, old, pool_map=pm_init, fcfg=fcfg)
    sh = put_for(h)["sched.json"]
    if ssh_fn is None and host_caps(h).link == "agent":
        ok, err = AG.push_put_now(h, {"sched.json": sh}, timeout=float(timeout))
        if ok:
            _SENT[(hid, "sched.json")] = _sig(sh)
        return ok, err
    payload = json.dumps(sh, ensure_ascii=False, separators=(",", ":")) + "\n"
    if ssh_fn is not None or h.get("ssh"):
        d = shell_path(str(h["worker_home"]).rstrip("/") + "/hosts/" + hid)
        remote = f"mkdir -p {d} && cat > {d}/sched.json.tmp && mv {d}/sched.json.tmp {d}/sched.json"
        run = ssh_fn or ssh
        try:
            rc, out = run(h, remote, stdin=payload)
        except Exception as e:  # noqa: BLE001
            return False, str(e)
        if rc != 0:
            err = (out or "").strip().splitlines()
            return False, (err[-1] if err else f"同步 sched.json 失败（退出码 {rc}）")
        _SENT[(hid, "sched.json")] = _sig(sh)
        return True, ""
    try:
        wh = Path(os.path.expanduser(str(h["worker_home"])))
        target = wh / "hosts" / hid / "sched.json"
        target.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(target, payload)
        _SENT[(hid, "sched.json")] = _sig(sh)
        return True, ""
    except OSError as e:
        return False, str(e)


def collect(projects: list[dict] | None = None, use_ssh: bool = True, *, write_html: bool = True) -> dict | None:
    """工作台的一轮采集：各台并行 fetch（本机不在内网：不连、不算连不上，页面沿用上一次采到的；顺带续服务租约）→ 按读回的租约定主备（lease.decide，#163），
    不是主就停在这里、返回 None（不写快照）→ 到期的暂停、优先（_expire）→ 拆读回的几段（_host_entry）→ 补页面要的（_annotate）→ 判定与提醒（_notices）→ 快照与页面。
    projects：看板里各项目的摘要（serve.Overview.proj_info：id、title、告警、车道、里程碑、计划项、cfg 等），用来把任务链到项目页、给车道起名，
    除 running（运行中任务的进度，写 eta.json）外原样进快照的 projects，页面（项目「管理」抽屉等）读。"""
    t = time.time()
    projects = projects or []
    sd = state_dir()
    sd.mkdir(parents=True, exist_ok=True)
    colors = load_json(sd / "colors.json", {})
    # 按人的公平份额（#23）：各项目算在谁名下（含已归档的：它们的用量还在半衰期里），随 sched.json 发给 worker（owner：人员名的短哈希）
    sw, pm_init, fcfg, people = _build_sched_ctx(projects, t)
    old = snapshot()                                  # 上一轮的全局快照：不在内网时沿用各台的状态；独立机历史筛选登记项目
    prog, put = _to_worker(projects, t, sw, old, pool_map=pm_init, fcfg=fcfg)
    hcfg = {h["id"]: h for h in active_hosts()}
    homes = LS.homes(list(hcfg.values()))
    lease_ids = {h["id"] for g in homes.values() for h in g}
    by = {}
    for h in hcfg.values():
        in_lease = h["id"] in lease_ids
        item = dict(h, put=put(h), **({"lease": "renew"} if in_lease else {}))
        if not use_ssh:
            item["ssh"] = None
        by[h["id"]] = item
    old_hosts = {x["id"]: x for x in old.get("hosts", [])}
    by_key: dict[tuple, list[dict]] = {}
    for h in by.values():
        by_key.setdefault(home_key(h), []).append(h)
    reg_pick: dict[tuple, dict] = {}
    for hk, group in by_key.items():                        # 每个共享域（home_key）挑一台（优先非 member_auto 且上一轮无错的）顺带读同域主机目录里的登记（_regs）
        pick = (group[0] if hk[0] == "host" else
                min(group, key=lambda x: (1 if host_caps(x).source == "member" else 0,
                                          0 if (old_hosts.get(x["id"]) and not old_hosts[x["id"]].get("error")) else 1)))
        pick["regs"] = [pick["id"]] if hk[0] == "host" else list(by)
        reg_pick[hk] = pick
    by_lease = {k: v for k, v in by.items() if k in lease_ids}
    by_other_ssh = {k: v for k, v in by.items() if k not in lease_ids and host_caps(v).link != "agent"}
    by_other_agent = {k: v for k, v in by.items() if k not in lease_ids and host_caps(v).link == "agent"}
    lan, got = L.gather(by_lease, fetch, lambda k: LK.needs_lan(by_lease[k]), t) if by_lease else ({"ok": True, "since": None}, {})
    readings = {home: [lease_part(got[h["id"]][0]) for h in g] for home, g in homes.items()}
    if LS.decide(readings, list(homes), t) != "primary":   # 租约在别人手里（#163）：这一轮到此为止，先确认主租约再碰不参与仲裁的独立主机
        reset_sent()
        return None
    if by_other_ssh:                                       # 已确认本轮持主租约后，再采集并向不参与仲裁的独立 SSH 主机下发 put（#114）
        lan2, got2 = L.gather(by_other_ssh, fetch, lambda k: LK.needs_lan(by_other_ssh[k]), t)
        got.update(got2)
        if not by_lease or (lan["ok"] and not lan2["ok"]):
            lan = lan2
    for hid, h in by_other_agent.items():                  # 出站 HTTPS Agent 主机（#402）：统一经 link.py 取同步状态并更新待下发 put
        put_map = h.get("put")
        got[hid] = LK.link_for(h).fetch(put=put_map, t=t)
        if isinstance(put_map, dict):
            for pn, pv in put_map.items():
                if _PUT_NAME_RE.fullmatch(str(pn)) and isinstance(pv, dict):
                    _SENT[(hid, pn)] = _sig(pv)
    if lan["ok"]:                                          # 共享域首选登记代读节点本轮失联时，立即切换到同域本轮可达节点补读登记（#212）
        for hk, group in by_key.items():
            if hk[0] == "host":
                continue
            pick = reg_pick[hk]
            if got.get(pick["id"], (None,))[0] is not None:
                continue
            alt = next((x for x in sorted(group, key=lambda z: 1 if host_caps(z).source == "member" else 0)
                        if x["id"] != pick["id"] and got.get(x["id"], (None,))[0] is not None), None)
            if alt is not None:
                r2 = fetch(dict(alt, regs=list(by), put=None, lease=None))
                if r2[0] is not None:
                    pick.pop("regs", None)
                    alt["regs"] = list(by)
                    got[alt["id"]] = r2
    _expire(t)
    prev = {} if lan["ok"] else {x["id"]: x for x in old.get("hosts", [])}
    hosts = []
    for h in by.values():
        e = _host_entry(h, *got[h["id"]], not lan["ok"] and LK.needs_lan(h), prev.get(h["id"]), sd, t)
        _annotate(e, h, projects, prog, colors, t)
        hosts.append(e)
    for p in projects:                                # 看板上的项目都有配色，还没跑过任务的也有（以前灰色，与“labmon 之外”分不开）
        pick_color(colors, p["id"])
    eph_regs: list[dict] = []
    eph_hosts, eph_ended = EP.overview_hosts(projects, prog, colors, t, put_fn=put, out_regs=eph_regs)     # 在线的是主机；刚结束的只留记录（#677/#739）
    save_json(sd / "colors.json", colors)
    per_host: dict[str, list[str]] = {}
    per_user: dict[str, list[str]] = {}
    user_notice_groups: dict[str, dict[str, list[str]]] = {}
    host_active: dict[str, list[str]] = {}
    notice_groups: dict[str, list[str]] = {}
    notices, wake, disk, fleet, fleet_cfg = _notices(hosts, hcfg, t, per_host, groups=notice_groups, per_user=per_user,
                                                     user_groups=user_notice_groups, host_active=host_active)
    from . import queuectl as QCTL
    regs = QCTL.merge_recent_regs(
        _regs(hosts, {k: v for k, v in by.items() if k in hcfg}, got, old, t, fleet_cfg) + eph_regs,
        t,
    )
    pm: dict = {}
    try:
        pm = pools()
        for e in hosts:
            hp = host_pool(e["id"], pm)
            if hp:
                e["pool_id"], e["pool_label"], e["pool_exclusive"] = hp["id"], hp["label"], bool(hp["exclusive"])
                CP.attach_caps(e, pool_map=pm)
        pool_data = PO.tick(hosts, regs, t, lan_ok=lan["ok"], pool_map=pm)
    except ConfigError as ex:
        msg = f"共有算力池配置错误：{ex}"
        notices.append(msg)
        notice_groups.setdefault("fleet_ops", []).append(msg)
        pool_data = {"error": str(ex), "pools": []}
    except Exception as ex:  # noqa: BLE001
        msg = f"共有算力池调度出错：{ex}"
        notices.append(msg)
        notice_groups.setdefault("fleet_ops", []).append(msg)
        pool_data = {"error": str(ex), "pools": []}
    wake = wake + _cycle_wakes(hosts)
    all_view_hosts = hosts + eph_hosts                # 临时主机（#213）：只进入快照主机表与时间线 occupancy，不碰 health/renew/borrow/disk/fleet/sched_view/regs
    if lan["ok"]:
        wake = wake + DC.dep_chain_wakes(hosts, t, scope_hosts=list(hcfg.values()), pool_map=pm)
    snap = {"generated": t, "hosts": all_view_hosts, "colors": colors, "notices": notices, "notice_groups": notice_groups, "lan": lan, "wake": wake,
            "host_notices": per_host,                 # 各主机这一轮的掉线、恢复（serve.Overview.once 另推给相关成员，#167/#489）
            "host_active_projects": host_active,      # 各主机最近在线活跃项目（含 slot，供掉线当轮按需推送回退，#489）
            "user_notices": per_user,                 # 公共主机上属于特定普通用户的任务告警（仅定向推给项目主人，#479）
            "user_notice_groups": user_notice_groups,  # 按推送类别拆分的定向用户通知（如共享盘个人超线/暴涨，#489）
            "event_kinds": EVENT_KINDS, "event_cats": EVENT_CATS,
            "ephemeral_ended": eph_ended,           # 刚结束的临时实例（#677）：关掉开不回来，不是主机；users.view 按项目权限过滤
            "fleet": fleet, "disk": disk, "pool": pool_data, "occ": occupancy(all_view_hosts, projects, t - KEEP_S),
            "sched": sched_view(hosts, projects, t, {**sw, "weight": sw.get("weight") or {}}, people, pool_map=pm, fcfg=fleet_cfg or fcfg),
            "regs": regs,   # 登记的全局视图：项目「管理」抽屉的主机与队列
            # 各项目的摘要：页面要的字段只在 serve.Overview.proj_info 一处定，这里照带；running 只给 _to_worker 写 eta.json，不进快照（#139）
            "projects": [{k: v for k, v in p.items() if k != "running"} for p in projects],
            "archived": archived_rows(),     # 已归档的项目（projects.json，新的在前）：侧栏「已归档」与它的抽屉
            "hostcheck": HC.view(t),                  # 看板服务所在机的体检（#166）：总览的「看板服务」小卡；不是 WSL 时 None
            "server": LS.view(t)}                     # 服务租约（#163）：这台是主还是备用；备用时不写快照，看板服务发页面时现填
    snap_path = sd / "snapshot.json"
    with _state_lock(snap_path):
        QCTL.merge_recent_regs(snap["regs"], t, prune=False)
        save_json(snap_path, snap)
    if write_html:
        write_page("overview.html", snap, sd / "index.html")
    # 本轮采完新状态与用量落盘后，若跨主机依赖快照有变化，立即经 link.AgentLink.put 唤醒在线 Agent（含临时 Agent）拉取（零额外 SSH 连接，#731/#739）
    eph_agent_map = {str(h["id"]): h for h in EP.active_agent_hosts(t)}
    all_agent_post = {**by_other_agent, **eph_agent_map}
    if all_agent_post and LS.primary():
        all_h_post = user_hosts()
        ret_ids_post = {str(h["id"]) for h in all_h_post if h.get("returned")}
        homes_post = {str(h["id"]): host_caps(h, pool_map=pm).home for h in all_h_post if h.get("id")}
        for ehid, eh in eph_agent_map.items():
            homes_post[ehid] = host_caps(eh).home
        board_deps_post = WA.board_deps_snapshot(
            snap, prev_snap=old, prog=prog, t=t, since_t=t - USAGE_KEEP_S,
            returned_ids=ret_ids_post, host_homes=homes_post, host_skews=dict(_CLOCK),
        )
        for hid, h in all_agent_post.items():
            dp = _deps_board_payload(h, board_deps_post, projects, t, snap)
            if dp is not None and _sig(dp) != _SENT.get((hid, "deps_board.json")):
                base_put = h.get("put") if hid in by_other_agent else put(h)
                merged_put = dict(base_put or {}, **{"deps_board.json": dp})
                LK.link_for(h).put(merged_put, now=False)
                _SENT[(hid, "deps_board.json")] = _sig(dp)
    return snap


WAIT_WINDOW_S = 86400


def _sched_person_weights(hosts: list[dict], pool_map: dict[str, dict] | None, fcfg: dict | None,
                          sh_pw: dict | None, *, by_pool_pw: dict[str, dict] | None = None) -> dict[str, float]:
    """计算全局调度卡展示用的一致人员权重 {pk: pw}（#455、#800）：
    优先读取 hosts.toml 的 [pools.*].member_weights（保存后立即所见即所得）；
    同一人员在全局调度卡所有项目中统一使用其跨参与聚合的算力池按在线 GPU 数（无在线按主机数）加权折算的唯一权重
    （所属池未显式设权时该池按默认 1.0 参与折算），保证分子/分母与 users.view 的 people_w 严格一致且与项目顺序无关；
    未配算力池权重时回退 worker 上报的 share.person_weight（多池按池容量加权，兼容单测夹具）。"""
    if pool_map is None:
        try:
            pool_map = pools()
        except ConfigError:
            pool_map = {}
    by_pool: dict[str, dict[str, float]] = {}
    mem_by_pool: dict[str, set[str]] = {}
    star_pools: set[str] = set()
    cap_by_pool: dict[str, float] = {}
    by_host = {h.get("id"): h for h in hosts if h.get("id")}
    has_any_mw = any(pcfg.get("member_weights") for pcfg in (pool_map or {}).values())
    users_map = (U._read().get("users") or {}) if has_any_mw else None
    names = U.people_of(users_map) if users_map is not None else None
    for pid, pcfg in (pool_map or {}).items():
        mw = pcfg.get("member_weights") or {}
        pw_map = F.pool_person_weights(mw, fcfg, users_map=users_map, names=names) if mw else {}
        by_pool[pid] = {k: float(v) for k, v in pw_map.items()}
        gpus = sum(len(((by_host.get(hid) or {}).get("status") or {}).get("info", {}).get("gpus") or [])
                   for hid in pcfg.get("hosts") or [])
        cap_by_pool[pid] = float(gpus or len(pcfg.get("active_hosts") or pcfg.get("hosts") or []) or 1)
        mems = pcfg.get("members") or []
        if "*" in mems:
            star_pools.add(pid)
            mem_by_pool[pid] = set(by_pool[pid])
        else:
            pks = set(by_pool[pid])
            if has_any_mw:
                for u in mems:
                    p = F.account_person(u, fcfg, users_map=users_map, names=names)
                    if p:
                        pks.add(F.share_key(p))
            mem_by_pool[pid] = pks
    if not any(by_pool.values()):
        if by_pool_pw and any(by_pool_pw.values()):
            p_caps: dict[str, float] = {}
            for pid in by_pool_pw:
                phs = [h for h in hosts if str(((h.get("status") or {}).get("share") or {}).get("pool") or "") == pid
                       or h.get("pool_id") == pid]
                gpus = sum(len(((h.get("status") or {}).get("info") or {}).get("gpus") or []) for h in phs)
                p_caps[pid] = float(gpus or len(phs) or 1)
            norm_bp = {
                pid: {str(k): float(v) for k, v in (pw or {}).items()
                      if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0}
                for pid, pw in by_pool_pw.items()
            }
            pks_fb = {pk for m in norm_bp.values() for pk in m}
            eff_fb: dict[str, float] = {}
            for pk in pks_fb:
                tot_c = sum(p_caps[pid] for pid in norm_bp)
                eff_fb[pk] = sum(norm_bp[pid].get(pk, 1.0) * p_caps[pid] for pid in norm_bp) / tot_c if tot_c > 0 else 1.0
            return eff_fb
        return {str(k): float(v) for k, v in (sh_pw or {}).items()
                if isinstance(v, (int, float)) and not isinstance(v, bool) and v > 0}
    pks = {pk for m in by_pool.values() for pk in m}
    eff: dict[str, float] = {}
    for pk in pks:
        hits = [(by_pool[pid].get(pk, 1.0), cap_by_pool[pid])
                for pid in by_pool if pk in mem_by_pool[pid] or pid in star_pools]
        if len(hits) == 1:
            eff[pk] = hits[0][0]
        elif hits:
            tot_c = sum(c for _, c in hits)
            eff[pk] = sum(w * c for w, c in hits) / tot_c if tot_c > 0 else hits[0][0]
    return eff


def sched_view(hosts: list[dict], projects: list[dict], t: float, sw: dict | None = None, people: dict | None = None,
               pool_map: dict[str, dict] | None = None, fcfg: dict | None = None) -> dict | None:
    """工作台的调度卡：生效的设置与各项目的用量经 merge_pool_shares 取（#683、#800）：
    有算力池口径（share.pool 非空）时聚合全部活跃算力池各自的池内用量（各池 pool_hosts 互斥不重复），
    cards/queued/waiting/近 1 天等待均值与 eff_pw 同步限定在这些池成员主机与池配置范围内（不含借用机与池外主机），
    pool_only 为真（不写池 id，普通用户也看得到这张卡）；没有池口径时取池外主机算的整盘口径；缺省值只在 worker）；
    各项目算在谁名下（people：fleet.project_people，缺省现算；#23 份额按人）：person 是名字、pk 是 sched.json 里的人员键（同一个 pk 的合起来算一份），
    看板上没有的项目两者都为 None（worker 里它们合起来算一份）；puse 是这人名下各项目的竞争期用量合计，优先取完整的 share.cuse（兼容旧 worker 回退 share.use，含已归档、卡上不列的项目，#797），
    pw 是这人当前生效的算力池调度权重（未配为 1，#455），
    与 worker 放行顺序共用 pure.person_use；use_sum 是 share.use 的总和，cuse_sum 是 share.cuse 的总和（人层竞争期占比分母），contended 表示此刻是否处于多人竞争态（#797/#832）；
    各项目此刻占几张卡（同口径主机 share.run 加起来）、排队几个（推演里还没开始的）、在等几个（有排位的）、
    近 1 天平均等多久（放行时记的 wait，按开始时刻取窗口：跑完的取本机存的用量记录 _keep_usage，在跑的取状态）、
    优先、暂停：null 或 {until（None 为无期限）, hosts}：项目级的（sw，主机清单 [sched.focus]、[sched.pause]，缺省现读）hosts 为 None，
    项目级的暂停另带 by（谁下的，config.pause_by；没记的为 None，当管理员下的，#16）；
    没有项目级的、只在几台单独下的（worker 状态 overrides 里不带 global 的）hosts 列出这几台，until 取最晚的；暂停另带 by：{主机: 谁下的}（不算 once，没记的为 None，#27）。
    项目取看板上的，另加此刻在跑、在等的别的项目名；没有 worker 状态带 share 时为 None。"""
    hosts = [h for h in hosts if caps_of_entry(h).source != "ephemeral"]
    cluster = [h["status"] for h in hosts if caps_of_entry(h).home[0] != "local" and (h.get("status") or {}).get("share")]
    sh, pool_ids, sh_by_pool = merge_pool_shares(cluster or [h.get("status") for h in hosts])
    if not sh:
        return None
    if pool_map is None:
        try:
            pool_map = pools()
        except ConfigError:
            pool_map = {}
    if pool_ids:
        pool_id_set = set(pool_ids)
        eff_pool_map = {pid: pool_map[pid] for pid in pool_ids if pid in pool_map}
        pm_host_ids = {str(hid) for pcfg in eff_pool_map.values() for hid in (pcfg.get("hosts") or [])}
        scope_hosts = [
            h for h in hosts
            if str(((h.get("status") or {}).get("share") or {}).get("pool") or "") in pool_id_set
            or (h.get("id") and str(h["id"]) in pm_host_ids)
        ]
    else:
        eff_pool_map = pool_map
        scope_hosts = hosts
    allst = [h.get("status") or {} for h in scope_hosts]
    ids = [p["id"] for p in projects]
    for st in allst:
        for j in st.get("running", []) + st.get("waiting", []):
            if j.get("project") and j.get("name") and j["project"] not in ids:
                ids.append(j["project"])
    host_ids = [h["id"] for h in scope_hosts]
    recent = [(r.get("p"), r.get("wait")) for _, r in DB.query_usage(hosts=host_ids, since_s=t - WAIT_WINDOW_S, require_wait=True)]
    recent += [(r.get("project"), r.get("wait")) for st in allst for r in st.get("running") or [] if (r.get("t0") or 0) >= t - WAIT_WINDOW_S]
    sw_given = sw is not None
    sw = sched(t) if sw is None else sw
    # 权重优先取主机清单最新落盘的 [sched.weight]（未写视为 1），让刷新/采集立刻所见即所得；
    # 仅在调用方显式传入 sw 且未带 "weight" 键时回退 worker 回报的 share.weight（兼容单测夹具）
    cfg_w = (sw.get("weight") or {}) if (not sw_given or "weight" in sw) else None
    by = pause_by()
    people = F.project_people(ids) if people is None else people
    def flag(kind, pid):
        if pid in (sw.get(kind) or {}):
            return {"until": sw[kind][pid], "hosts": None, **({"by": by.get(pid)} if kind == "pause" else {})}
        on = [(h["id"], o) for h in hosts for o in (h.get("status") or {}).get("overrides") or []
              if o["kind"] == kind and o.get("target") == pid and not o.get("global")]
        if not on:
            return None
        return {"until": max((o.get("until") for _, o in on), key=lambda u: u or float("inf")), "hosts": sorted({h for h, _ in on}),
                **({"by": {h: o.get("by") for h, o in on if not o.get("once")}} if kind == "pause" else {})}
    keys = {p: F.share_key(n) for p, n in people.items() if n}
    cuse_raw = sh.get("cuse") if isinstance(sh.get("cuse"), dict) else sh["use"]
    puse = person_use({"own": keys}, cuse_raw)
    by_pool_pw = {pid: s.get("person_weight") for pid, s in sh_by_pool.items()} if sh_by_pool else None
    eff_pw = _sched_person_weights(scope_hosts, eff_pool_map, fcfg, sh.get("person_weight"), by_pool_pw=by_pool_pw)
    out = []
    for pid in ids:
        waits = [w for p, w in recent if p == pid and w is not None]
        who, pk = people.get(pid), keys.get(pid)
        w = cfg_w.get(pid, 1) if cfg_w is not None else sh["weight"].get(pid, 1)
        pw_v = eff_pw.get(pk, 1.0) if pk is not None else 1.0
        pw_out = int(round(pw_v)) if abs(pw_v - round(pw_v)) < 1e-9 else round(pw_v, 3)
        out.append({"id": pid, "person": who, "pk": pk, "puse": round(puse.get(pk, 0.0), 3), "pw": pw_out, "w": w, "use": sh["use"].get(pid, 0.0),
                    "cards": round(sum(r[1] for st in allst for r in (st.get("share") or {}).get("run") or [] if r[0] == pid), 2),
                    "queued": sum(1 for st in allst for ln in (st.get("plan") or {}).get("lanes") or [] if ln.get("project") == pid
                                  for j in ln["jobs"] if not j.get("run")),
                    "waiting": sum(1 for st in allst for w in st.get("waiting") or [] if w.get("project") == pid and w.get("pos")),
                    "wait_avg": round(sum(waits) / len(waits), 1) if waits else None, "wait_n": len(waits),
                    "focus": flag("focus", pid), "paused": flag("pause", pid)})
    return {"cap_min": sh["wait_cap_min"], "hl_h": sh["half_life_h"], "use_sum": round(sum(sh["use"].values()), 3),
            "cuse_sum": round(sum(cuse_raw.values()), 3), "contended": bool(sh.get("contended")),
            "pool_only": bool(sh.get("pool")), "projects": out}


def platform_ok(url: str) -> bool:
    try:
        with urllib.request.urlopen(url, timeout=8) as r:
            return r.status < 500
    except OSError:
        return False


def status_active_projects(st: dict | None) -> set[str]:
    """从单台主机 worker status 提取当前有活跃任务（含 slot 单元申请）或未完成队列的项目集合（唯一实现，overview.health 与 serve._active_host_projects 共用，#489）。"""
    if not isinstance(st, dict):
        return set()
    pids: set[str] = set()
    for j in st.get("running") or []:
        if isinstance(j, dict) and j.get("project") and not j.get("hold"):
            pids.add(str(j["project"]))
    for j in st.get("waiting") or []:
        if isinstance(j, dict) and j.get("project"):
            pids.add(str(j["project"]))
    for q in st.get("queues") or []:
        if isinstance(q, dict) and q.get("project") and not q.get("empty") and not q.get("sleeping"):
            pids.add(str(q["project"]))
    for ln in (st.get("plan") or {}).get("lanes") or []:
        if isinstance(ln, dict) and ln.get("project") and ln.get("jobs"):
            pids.add(str(ln["project"]))
    return pids


def health(hosts: list[dict], cfg: dict, t: float, probe=platform_ok, per_host: dict | None = None,
           fleet_ids: set[str] | frozenset[str] | None = None,
           per_user: dict[str, list[str]] | None = None,
           host_active: dict[str, list[str]] | None = None) -> list[str]:
    """连通状态与租期：给每台主机填 e["health"] 与 e["lease_end"]，掉线、恢复、换了容器、租期将到都记进本机 SQLite events 表。
    返回要弹系统通知的消息。per_host 给了的，掉线、恢复的消息另按主机记进去（{主机: [消息]}：另推给主机清单里这台 users 列着的人，#167）。判定在 health.py（link_step、container_step、lease_due），与组内服务器、项目页共用。

    连不上持续 health.DOWN_S 秒才算掉线，再按租期与平台能否打开判断原因；本机不在内网（e["lan_off"]）时不计连不上，租期照常提醒。
    正在做平台操作（fleetops.busy：续租、换人、关机）的主机连不上是预期的，不算掉线。
    凡同时归属 [[fleet.servers]]（fleet_ids 或 member_auto）的主机，掉线/恢复/租期全局通知与 lease 事件统一由 fleet.tick 负责，
    本处不再重复推送给管理员或重复记 lease 事件（保留 host_down/host_up 事件供项目页时间线画掉线带，保留 per_host 供普通持有人接收掉线/恢复，#486）。
    租期（主机清单 lease_days）从容器启动时间算：
    这类平台到期后要停止再克隆作业，新容器的启动时间就是新租期的起点。"""
    sd = state_dir()
    sd.mkdir(parents=True, exist_ok=True)
    st = load_json(sd / "health.json", {})
    out, evs = [], []
    busy = FO.busy_ops()
    if fleet_ids is None:
        try:
            fcfg = F.conf()
            fids = {str(s["id"]) for s in (fcfg or {}).get("servers") or [] if s.get("id")}
        except Exception:  # noqa: BLE001 — fleet 配置异常降级为空集，不影响工作台主流程
            fids = set()
    else:
        fids = {str(x) for x in fleet_ids}
    for e in hosts:
        c, hs = cfg.get(e["id"], {}), st.setdefault(e["id"], {"fails": 0, "down": None, "warned": []})
        bop = busy.get(e["id"])
        if bop:
            e["op_kind"], e["op_label"] = bop["kind"], bop["label"]
        if e.get("error") and bop:                       # 正在续租（或换人、关机）：连不上是预期的，不算掉线
            e["health"] = {"state": "renew", "fails": 0, "since": None, "why": f"正在{FO.OP_NAMES.get(bop['kind'], bop['kind'])}"}
            continue
        started = ((e.get("status") or {}).get("info") or {}).get("started")
        label = e["label"]
        step = link_step(hs, None if e.get("lan_off") else not e.get("error"), t)
        in_fleet = host_caps(c).source == "member" or str(e["id"]) in fids
        pk = host_platform(c, fleet_ids=fids)
        is_priv = is_personal_host(c)
        if e.get("lan_off"):
            pass
        elif e.get("error"):
            if step == "down":
                ecaps = host_caps({**{k: v for k, v in e.items() if k != "caps"}, **c, "platform_kind": pk}) if c else caps_of_entry(e)
                end = lease_end(hs.get("started"), c.get("lease_days"), c.get("lease_until"))
                lease_exp = bool(end and t >= end - 3600)
                plat_up = probe(c["platform"]) if (not lease_exp and ecaps.platform_ops == "scm" and c.get("platform")) else None
                why = host_down_why(ecaps, lease_expired=lease_exp, platform_up=plat_up)
                hs["down"] = why
                msg = host_down_event_msg(ecaps, label, hs["since"], why)
                evs.append({"host": e["id"], "kind": "host_down", "msg": msg})
                if not in_fleet and not is_priv:     # 组内服务器由 fleet.tick 统一报给管理员（#486），个人私有主机只走 per_host 给机主本人（#479）
                    out.append(msg)
                if per_host is not None:
                    per_host.setdefault(e["id"], []).append(msg)
        else:
            if step == "up":
                msg = f"{label} 恢复连接：离线 {round((t - hs['since']) / 60)} 分钟"
                evs.append({"host": e["id"], "kind": "host_up", "msg": msg})
                if not in_fleet and not is_priv:
                    out.append(msg)
                if per_host is not None:
                    per_host.setdefault(e["id"], []).append(msg)
                clear_relaunch(e["id"])
            ev = container_step(hs, started, label)
            if ev:
                evs.append({"host": e["id"], **ev})
                clear_relaunch(e["id"])
        e["health"] = {"state": "lan", "fails": 0, "since": None, "why": None} if e.get("lan_off") else \
            {"state": "down" if hs["down"] else "suspect" if hs["fails"] else "ok", "fails": hs["fails"],
             "since": hs.get("since") if hs["fails"] else None, "why": hs["down"]}
        end = lease_end(hs.get("started"), c.get("lease_days"), c.get("lease_until"))
        if end:
            e["lease_end"] = end
            if not in_fleet and lease_due([(hs, end)], t):
                hint = "去外平台续租或迁移" if pk == "other" else "可在主机页点「预备续租」"
                msg = f"{label} 租期将到：剩 {(end - t) / 3600:.0f} 小时（{fmt_time(end)} 到期），{hint}"
                evs.append({"host": e["id"], "kind": "lease", "msg": msg})
                if not is_priv:
                    out.append(msg)
                elif per_host is not None:
                    per_host.setdefault(e["id"], []).append(msg)
        miss = {w["name"]: (w["why"], w.get("project")) for w in ((e.get("status") or {}).get("waiting") or []) if w.get("miss")}
        for n, (why, proj) in miss.items():               # 声明的本地依赖缺了：任务挡在队首不放行，通知一次
            if n not in hs.setdefault("miss", []):
                msg = f"{label} 缺本地文件：{n} {why}"
                ev = {"host": e["id"], "kind": "missing", "msg": msg}
                if proj:
                    ev["project"] = proj
                evs.append(ev)
                proj_owner = U.owner_of(str(proj)) if proj else None
                proj_is_user = bool(proj_owner and (U.account(proj_owner) or {}).get("role") != "admin")
                if not is_priv and not proj_is_user:
                    out.append(msg)
                elif proj_is_user and not is_priv:
                    if per_user is not None and proj_owner:
                        per_user.setdefault(proj_owner, []).append(msg)
                elif is_priv:
                    # 个人主机（含已共享个人机）的项目缺文件告警定向推给项目主人；无主项目归管理员，仅推给获权使用该机的管理员，绝不泄露给普通机主
                    if proj_owner and per_user is not None:
                        per_user.setdefault(proj_owner, []).append(msg)
                    elif proj_owner is None and per_user is not None:
                        adm_targets = [
                            acc["name"] for u in dict.fromkeys(x for x in [host_owner(c), *host_shared_users(c)] if x)
                            if (acc := U.account(u)) and acc.get("role") == "admin"
                        ]
                        if adm_targets:
                            for an in adm_targets:
                                per_user.setdefault(an, []).append(msg)
                        elif per_host is not None:
                            per_host.setdefault(e["id"], []).append(msg)
                    elif per_host is not None:
                        per_host.setdefault(e["id"], []).append(msg)
        if e.get("status") is not None:
            hs["miss"] = list(miss)
            hs["active_projects"] = sorted(status_active_projects(e["status"]))
        if host_active is not None and hs.get("active_projects"):
            host_active[str(e["id"])] = list(hs["active_projects"])
    log_events(evs, t)
    save_json(sd / "health.json", {k: {x: v[x] for x in HEALTH_KEYS if x in v} for k, v in st.items()})   # 只存还在用的键，不再认识的自然消失
    return out


TICK_SLOW_MARK = "这一轮用了"                          # worker 单轮慢时写进 worker.log 的那一行的开头（worker.core.Worker.tick，#599）
HEALTH_KEYS = ("fails", "down", "since", "warned", "started", "miss", "lease_end", "active_projects")
RELAUNCH_GAP = 600


def clear_relaunch(hid: str) -> None:
    """清除单台主机在 relaunch.json 中的拉起冷却时间（容器重启、换人/续租/开机、重新接入或借用归还后立即允许跟随拉起，#224）。"""
    f = state_dir() / "relaunch.json"
    last = load_json(f, {})
    if isinstance(last, dict) and hid in last:
        last.pop(hid, None)
        save_json(f, last)


def _relaunch_err(text: str) -> str:
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip() and not ln.strip().startswith("----")]
    return (lines[-1][:120] if lines else "")


def relaunch(snap: dict, start=None) -> list[str]:
    """主机清单里标了 worker = "auto" 的主机：能连上而 worker 不在（多半是容器重启），就拉起 worker（10 分钟内最多一次）。
    是否允许拉起与 config.member_manage_state 共用唯一判定 config.relaunch_state：
    - 手动 labmon worker stop 写下的 manual:* 标记不自动拉起，status.json 读不出的也不拉（worker 多半还在）；
    - 对自动接入的组员服务器（member_auto，#224/#236）：auto:* 生命周期停机与旧版历史纯时间戳 stopped 均自动放行，
      且默认走 deploy="if_missing"：共享盘已有 worker 代码时绝不覆盖代码或 --replace 运行中 worker。
    - worker 进程在、只是这一轮慢（relaunch_state 的 slow，#599）：不拉起（--replace 也要等它这一轮跑完），每次慢只记一条 worker_slow 事件，
      去重记在 relaunch.json 这台记录的 slow（那次慢的状态时刻），不动拉起冷却。
    拉起记在本机 SQLite events 表（输出放 detail），最近一次结果 {t, rc, err} 写入 relaunch.json 供 manage.why 展示；
    返回的消息带上输出，调用方记进服务日志。start(主机) 返回 (退出码, 输出)。"""
    sd = state_dir()
    sd.mkdir(parents=True, exist_ok=True)
    last = load_json(sd / "relaunch.json", {})
    if not isinstance(last, dict):
        last = {}
    out = []
    for h in snap["hosts"]:
        rs = relaunch_state(h)
        if rs["code"] == "slow":                     # 进程在、这一轮慢（#599）：不替换；同一次慢（按状态时刻认）只记一条
            rec = last.get(h["id"]) if isinstance(last.get(h["id"]), dict) else {}
            key = (h.get("status") or {}).get("t") or 0
            if rec.get("slow") != key:
                last[h["id"]] = {**rec, "slow": key}
                msg = f"{h['label']}：{rs['why']}"
                tl = next((ln for ln in reversed(h.get("log") or []) if TICK_SLOW_MARK in ln), None)   # 只带 worker 自己写的各阶段耗时那一行：别的日志行可能有别人的清单路径、任务名（同机普通用户看得到这条记录）
                log_events([{"kind": "worker_slow", "host": h["id"], "msg": msg, **({"detail": tl} if tl else {})}])
                out.append(msg)
            continue
        if not rs["can_relaunch"]:
            continue
        rec = last.get(h["id"])
        # 兼容 2026-11-27 #236 前旧版 relaunch.json 的纯浮点时间戳，下次拉起或清冷却即覆盖为 dict，2026-12-28 后可删
        prev_t = rec.get("t", 0) if isinstance(rec, dict) else (rec or 0)
        if time.time() - prev_t < RELAUNCH_GAP:
            continue
        if start is not None:
            rc, text = start(h["id"])
        elif host_caps(h).source == "member":
            rc, text = run_out("start", h["id"], [], deploy="if_missing")
        else:
            rc, text = run_out("start", h["id"], [])
        last[h["id"]] = {"t": round(time.time()), "rc": rc, "err": "" if rc == 0 else _relaunch_err(text)}
        msg = (f"{h['label']}：worker 不在" + (f"（状态停在 {fmt_time(h['status']['t'])}）" if h.get("status") else "")
               + ("，已重新拉起" if rc == 0 else f"，拉起失败（退出码 {rc}）"))
        log_events([{"kind": "relaunch", "host": h["id"], "msg": msg, "detail": text.strip()[-400:]}])
        out.append(msg + (f"\n{text.strip()}" if text.strip() else ""))
    save_json(sd / "relaunch.json", last)
    return out


LOG_KEEP_S = 30 * 86400
LOG_SKIP = {"start", "grant", "done", "end", "failed"}   # 这几类项目快照里已有（任务起止），不重复存
_KEEP_LOCK = threading.Lock()                            # Agent sync 线程与 overview 采集线程并发写 hostlog/usage 时的互斥锁


def _keep_log(sd: Path, hid: str, events: list[dict], t: float) -> None:
    """把 worker 事件去重写入内置 SQLite hostlog 表，存 30 天：
    worker 重启只留 2000 行、换容器会丢，项目页时间线要靠这里解释空档（drain、等待原因、队列结束等）。"""
    if not events:
        return
    with _KEEP_LOCK:
        DB.keep_hostlog(hid, events, t=t, keep_s=LOG_KEEP_S, skip_kinds=LOG_SKIP)


def _keep_usage(
    sd: Path,
    hid: str,
    rows: list[dict],
    t: float,
    idx: dict,
    *,
    replace_keys: set[tuple[int, str, str, str]] | None = None,
) -> None:
    """worker 的用量记录（任务结束时一行）去重写入内置 SQLite usage 表，存 30 天，只留时间线与调度卡要的几项：
    SSH 每次取最后 60 行，Agent 同步返回 200 前即直落库；唯一键 (host, s, n, root, queue) 防丢防重。
    起止 s、t 是 epoch 秒（worker 行的 t0、t1）。带 proxy 的（算力池共享清单代收补的结果记录，#581）不存。
    idx：这台此刻各卡 uuid → 序号；用的卡除了 uuid（g）也存下序号（gi），换容器后 uuid 全变了还能按序号画。"""
    if not rows and not replace_keys:
        return
    cutoff = t - USAGE_KEEP_S
    formatted: list[dict] = []
    for r in rows:
        if not isinstance(r, dict):
            continue
        s0, e = r.get("t0"), r.get("t1")
        if s0 is None or e is None or e < cutoff:
            continue
        if r.get("proxy"):                    # 共享清单代收补的结果记录（#581）：只给依赖认跑完，不是一次真实运行，时间线、估时与份额都不用
            continue
        st = "stop" if r.get("requeued") or r.get("void") else "done" if r.get("rc") == "0" or (r.get("rc") is None and r.get("kind") == "slot") else "failed"
        g = r.get("gpus") or []
        row = {"t": e, "s": s0, "n": r.get("name"), "p": r.get("project"), "root": r.get("root"), "queue": r.get("queue"),
               "g": g, "gi": [idx[u] for u in g if u in idx], "st": st, "wait": r.get("wait"),
               "u": r.get("gpu_util")}   # 所用卡的平均利用率（worker 的 util_mean）：项目近 24 小时的平均利用率（collect.gpu_mine）
        # 追加独立主机历史转送（_hist_payload → hist_shared.json）所需估时与资源峰值字段（#114，旧行缺字段安全跳过），以及临时主机 accel/cu_rate（#395）、规格内存档位 mem_gb（#677）与临时 Agent 标记 eph（#739）
        for k in ("min", "est_min", "tag", "gpu", "conc", "ram_peak", "vram_peak", "cores_peak", "give", "oom", "rc", "kind", "est", "cpus", "timeout_inst", "accel", "cu_rate", "mem_gb", "eph", "v_back", "v_tail"):
            if r.get(k) is not None:
                row[k] = r[k]
        row["ngpu"] = r["ngpu"] if r.get("ngpu") is not None else len(g)
        formatted.append(row)
    with _KEEP_LOCK:
        DB.keep_usage(hid, formatted, t=t, keep_s=USAGE_KEEP_S, replace_keys=replace_keys)


def occupancy(hosts: list[dict], projects: list[dict], since: float, skip: str | None = None, *, cpu: bool | None = None) -> dict:
    """各主机各卡（及非占位纯 CPU 任务）被谁占着（时间线用）：已跑的经 SQLite usage 的 (host, t) 索引逐台取窗口内的行（_keep_usage 存的），
    在跑的优先取实时 status.running（预计结束优先复用 status.plan 对应条目，无估时兜底至当前或起跑+60s，#305），
    排队的取 worker 推演（status.plan）；status.running 为空时兼容仅含 status.plan 的旧夹具。
    占位任务（is_hold）不画；skip：不给这个项目的（cpu 缺省随 skip is None；项目页经 serve.proj_events 传 cpu=True 以对称显示其他项目的纯 CPU 任务，#244）。
    返回 {主机: [{p 项目, n 任务, lane 车道名, t0, t1, g [卡序号，纯 CPU 为空列表], st done/failed/stop/run/plan, after}]}；
    车道名取登记它的项目看板定的（projects 的 lanes），单元申请没有。"""
    include_cpu = (skip is None) if cpu is None else cpu
    names = {(ln.get("host"), ln.get("root"), ln.get("queue")): ln.get("label") for p in projects for ln in p.get("lanes") or []}
    out = {}
    for h in hosts:
        st = h.get("status") or {}
        idx = {g["uuid"]: g["i"] for g in (st.get("info") or {}).get("gpus") or []}
        rows = []
        # 逐台按 (host, t) 索引取窗口内的行、用完即弃：40 台一次全取时 2.8 万个字典同时活着，分代 GC 反复扫它们，比解析本身还慢（#625 实测）
        for _, r in DB.query_usage(host=h["id"], since_t=since, exclude_project=skip):
            raw_g = r.get("g") or []
            gi = r.get("gi") or []
            if raw_g or gi:
                # 卡按 uuid 对到此刻的序号；换过容器的（uuid 全不在了）用记下时的序号 gi；11-07 前无 gi 的旧 GPU 记录仍跳过，不当纯 CPU
                g = [idx[u] for u in raw_g if u in idx] or gi
                if not g:
                    continue
            else:
                if not include_cpu or is_hold(r.get("n")):
                    continue
                g = []
            rows.append({"p": r.get("p"), "n": r["n"], "lane": names.get((h["id"], r.get("root"), r.get("queue"))), "t0": r["s"], "t1": r["t"], "g": g, "st": r["st"]})
        plan_lanes = (st.get("plan") or {}).get("lanes", [])
        # 先从 plan 索引各在跑条目的预计结束 t1，供实时 status.running 复用（#305）
        plan_run_t1: dict[tuple, float] = {}
        for ln in plan_lanes:
            for j in ln.get("jobs") or []:
                if j.get("run") and j.get("t1") is not None:
                    plan_run_t1[(ln.get("project"), ln.get("root"), ln.get("queue"), j.get("name"))] = j["t1"]
        has_live_running = isinstance(st.get("running"), list)
        live_running = st.get("running") or []
        seen_run: set[tuple] = set()
        now = st.get("t") or time.time()
        for j in live_running:
            key = (j.get("project"), j.get("root"), j.get("queue"), j.get("name"))
            seen_run.add(key)
            if j.get("project") == skip or j.get("hold") or is_hold(j.get("name")):
                continue
            raw_g = j.get("gpus") or []
            g = [u if isinstance(u, int) and not isinstance(u, bool) else idx[u]
                 for u in raw_g if (isinstance(u, int) and not isinstance(u, bool)) or u in idx]
            if not g:
                if raw_g or not include_cpu:
                    continue
            t0 = j.get("t0")
            if t0 is None:
                t0 = now
            pt1 = plan_run_t1.get(key)
            prep = not EP.is_running_phase(j.get("phase"))    # 临时主机准备阶段（#576）：不外推结束，只画到现在
            if prep:
                t1 = max(now, t0 + 60)
            elif pt1 is not None and pt1 > t0:
                t1 = pt1
            else:
                prog_eta = (j.get("prog") or {}).get("eta_ts")
                eta = j.get("eta")
                jt1 = j.get("t1")
                dur = j.get("dur") if j.get("dur") is not None else j.get("est_min")
                if prog_eta is not None and prog_eta > t0:
                    t1 = prog_eta
                elif eta is not None and eta > t0:
                    t1 = eta
                elif jt1 is not None and jt1 > t0:
                    t1 = jt1
                elif dur is not None and dur > 0:
                    t1 = t0 + dur * 60
                else:
                    t1 = max(now, t0 + 60)
            if t1 < now:
                t1 = max(now, t0 + 60)
            rows.append({"p": j.get("project"), "n": j["name"], "lane": names.get((h["id"], j.get("root"), j.get("queue"))),
                         "t0": t0, "t1": t1, "g": g, "st": "run", **({"ph": j["phase"]} if prep else {})})
        for ln in plan_lanes:
            if ln.get("project") == skip:
                continue
            lab = names.get((h["id"], ln.get("root"), ln.get("queue")))
            for j in ln.get("jobs") or []:
                key = (ln.get("project"), ln.get("root"), ln.get("queue"), j.get("name"))
                if key in seen_run:
                    continue
                if j.get("run") and has_live_running:
                    continue
                if pool_backlog(ln, j.get("run")):   # 共享清单的积压由池内哪台认领还不定，主机上只画本机在跑的（#581）
                    continue
                if not j.get("t1"):
                    continue
                raw_g = j.get("gpus") or []
                g = [i for i in raw_g if i is not None]
                if not g:
                    if raw_g or not include_cpu or is_hold(j.get("name")):
                        continue
                rows.append({"p": ln.get("project"), "n": j["name"], "lane": lab, "t0": j["t0"], "t1": j["t1"], "g": g, "st": "run" if j.get("run") else "plan", **({"after": j["after"]} if j.get("after") else {})})
        out[h["id"]] = rows
    return out

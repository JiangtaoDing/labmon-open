"""labmon wait 在看板服务这边的判定（#162：以前在命令行进程里读本机文件，现在由 POST /api/wait 在服务端做，逻辑不变）。

- wait_check：读一次项目快照与全局快照的 wake，返回新告警；“报过没有”记在项目输出目录的 .labmon/wait_state.json（同一项目几个会话共用这一份）。
- JobWatch：labmon wait --job 等某些任务跑完（#135）；内部状态（开始等的时刻、见过它在跑、确认了几份快照……）由 state() 交给客户端、restore() 带回，
  服务端不记会话。
- wait：长轮询（#157 方案 C）：有新告警、或等的任务都有了结果就回，否则最多挂 HOLD_MAX 秒；挂着时只在相关文件变了、或离上次判过 POLL_S 秒时再判。
  同时挂着的封顶 SLOTS 个（多了抛 Busy，接口回 503、客户端退避），一个普通账号封顶 ACCOUNT_SLOTS 个（多了抛 AccountBusy，回 429，#18）。请求号 rid：同一个号 RID_KEEP_S 秒内再来回上次那份（回话丢在半路时客户端带同一个号重试，
  已记成报过的告警不会漏）。
- 一个项目只让一个会话等（#142，_claim）：客户端带会话标识，wait_state.json 的 holder 记着此刻等的会话；别的会话来回 409、不领告警，换会话用 --take。
  同一会话内只留一个普通 wait（#165，不带 --job 的带实例标识 wid）：新普通 wait 直接接替，旧的下一轮回 409、不领告警、不记 refused；wait --job 可并存。
"""
from __future__ import annotations

import threading
import time
from pathlib import Path

from . import caps as CP
from . import deploy as DP
from . import ephemeral as EP
from . import projects as PJ
from . import store as DB
from .config import ConfigError, STALE_S, fmt_dur, fmt_time, stale_limit
from .probe import par_dead_dep_stall
from .state import cached_json, file_sig, load_json, save_json, snapshot, state_dir
from .store import USAGE_KEEP_S
from .worker.common import DEPS_ANY_CAP, DEP_STALE_S
from .worker.pure import DEAD_DEPS, PAR_WIN_DEADLOCK_MARK, cycle_wake_key, job_key, list_path, on_shared_disk, path_key  # noqa: F401 — 与 worker 共用唯一实现

JOB_CONFIRM = 2       # wait --job：没见过它在跑、排队就已结束、找不到、不会再跑的，要连着这么多份开始等之后写出的快照都这样才报（#135）
LIVE_SLACK_S = 600    # wait --job 见过它在跑或排队后，早于那份快照这么久以上结束的用量记录才算以前跑的（#614）：generated 是整轮采集结束时刻，记录的 t 是那台容器的时钟，留一轮采集与几分钟时钟差
JOB_BAD_RC = 4        # wait --job 都有了结果、但不全是成功（失败、作废、找不到、不会再跑）的退出码；1 是新告警，2、3 已被参数错、配置错占着
HOLD_MAX = 25         # 长轮询一次最多挂这么久（秒）：小于 TX 上 nginx 的 proxy_read_timeout（60 秒）
POLL_S = 30           # 挂着时文件没变也至少这么久再判一次（collector_stale 按时间判，同以前每 30 秒读一次）
SLOTS = 32            # 同时挂着的长轮询最多几个：每个占一个处理线程
ACCOUNT_SLOTS = 8     # 一个普通账号同时最多挂几个（#18）：一个人占不满 SLOTS，别人照样能等；管理员只受 SLOTS 限
RID_KEEP_S = 120      # 请求号记多久
REWAKE_S = 6 * 3600   # 报过的告警消失后这么久内再出现不再叫醒（#88：门槛两侧来回、清单回池重新计时、主机掉线又回来，会话不用再读一遍）；
                      # 同一处的第二件事靠 key 带“这一次”（开跑时刻、PID、归还时刻、借用起点、指令时刻、这一段的起点，#129）分开，不在这里另判
EACH_TIME = ("failed:",)      # 每次出现都是新的一次、不受 REWAKE_S 挡：删了 .failed 重跑又失败，会话要再处理
WAIT_GONE_S = 15 * 60         # 项目还有活、这么久没有 wait 来等：会话的 wait 断了，告诉用户（#141）；等这个项目的会话这么久没来就让出（#142）
WAIT_GONE_PUSH_S = 30 * 60    # wait_gone 推到手机的宽限（#669）：页面照 WAIT_GONE_S 出，会话常在 wait 退出后先和用户讨论一阵才重挂，这么久还没回来才推；
                              # holder 让出（_claim）仍按 WAIT_GONE_S，不随它延后
DUP_SHOW_S = 3600             # 别的会话被拦下后，这么久内给用户一条 wait_dup（#142）
OLD_WID_MAX = 32              # 同一会话里已被新普通 wait 接替的旧实例标识最多留这么多条（#165）


def _new_alerts(sf: Path, current: dict, t: float | None = None) -> list[str]:
    """与已报的告警比，返回新出现的 key 并记账（wait_state.json：reported 是此刻还在、报过的；last 是报过的各 key 最后一次在场的时刻）。
    条件消失的告警从 reported 去掉，REWAKE_S 内再出现（last 里还在）不再报、照样记成报过；过了 REWAKE_S 再出现才再报（#88）。EACH_TIME 的消失再出现照报。"""
    t = time.time() if t is None else t
    st = load_json(sf, {})
    last = {k: v for k, v in (st.get("last") or {}).items() if t - v < REWAKE_S}
    reported = set(st.get("reported", [])) & set(current)
    seen = reported | set(last)
    new = [k for k in current if k not in reported and (k not in seen or k.startswith(EACH_TIME))]
    keep = reported | set(current)                    # 此刻在场的都算报过：新报的与 REWAKE_S 内再出现的
    last.update({k: t for k in keep})
    save_json(sf, {**st, "reported": sorted(keep), "last": last, "t": t, "wait_t": t})     # wait_t 只在这里写（wait_check 判一次）：gone_since 看它；holder、refused（_claim）照留
    return new


def state_file(out: Path) -> Path:
    """“报过没有”与最后一次来等的时刻（wait_t；t 是记账的时刻，labmon check 也会改）记在这里：项目输出目录的 .labmon/wait_state.json，同一项目几个会话共用。"""
    return out / ".labmon" / "wait_state.json"


def gone_since(out: Path, t: float | None = None) -> float | None:
    """这个项目的 wait 断了（#141）：返回最后一次来等的时刻，没断为 None。
    wait 挂着时每 POLL_S 秒判一次 wait_check、写一次 wait_state.json 的 wait_t，所以它满 WAIT_GONE_S 没动就是没人在等。
    只认 wait_t：t 是记账的时刻，labmon check 列出页面改动时也会改（check_told），不是 wait 来过的证据。
    从没挂过 wait 的项目（没有这个文件）不算；只在看板服务里判（deploy.RUNNING 的 started：labmon collect 命令行没有），
    看板刚重启时从启动时刻起算，等会话的 wait 连回来。项目有没有活由调用方（collect._wait_gone）看。"""
    t = time.time() if t is None else t
    started = DP.RUNNING.get("started")
    last = load_json(state_file(out), {}).get("wait_t")
    if not started or not isinstance(last, (int, float)) or t - max(last, started) < WAIT_GONE_S:
        return None
    return last


def push_held(key: str, t: float | None = None) -> bool:
    """这条告警此刻先不推手机（#669）：wait_gone:<上次来等的时刻> 离 max(上次来等, 看板启动时刻)（与 gone_since 同一起点）不满 WAIT_GONE_PUSH_S。
    别的告警、key 里取不出时刻的都不压。压着的不算推过，满宽限那一轮作为新的一条推（serve.Project.push_owner）。"""
    if not key.startswith("wait_gone:"):
        return False
    try:
        last = float(key.split(":", 1)[1])
    except ValueError:
        return False
    t = time.time() if t is None else t
    return t - max(last, DP.RUNNING.get("started") or 0) < WAIT_GONE_PUSH_S


def _claim(pid: str, sf: Path, sess: str | None, who: str | None, take: bool, mine: bool, t: float, wid: str | None = None) -> None:
    """一个项目只让一个会话等（#142）：wait_state.json 的 holder 是此刻等这个项目的会话 {s: 会话标识, a: 账号, t0: 起始, t: 最后一次来等}。
    take 接手时记下被接手的会话（from），它再来时同样挡下、说法是“改由另一个会话等了”，不记 refused。
    来的就是 holder、没有 holder、holder 满 WAIT_GONE_S 没来（与 gone_since 同一门槛：会话不在了）或带了 take（labmon wait --take）：它成为或仍是 holder；
    否则抛 projects.Refused(409)，命令行以 3 退出、不领告警（在 wait_check 之前挡）。mine：这一次请求前几轮已是 holder（被 --take 或新 wait 接替时的说法不同）。
    被拦下的记进 refused {a, t}，项目快照据此给用户一条 wait_dup（dup_refused）。sess 为空（旧客户端、取不出会话标识）不挡也不占。
    同一会话只留一个普通 wait（#165）：不带 --job 的客户端带实例标识 wid，holder 另记 {w: 当前普通 wait, wt: 接替时刻, old: 已接替的旧 wid}；
    新普通 wait 直接接替，旧的（mine 且 w 已换，或 wid 在 old 里）抛 409“已由本会话的新 wait 接替”，不领告警、不记 refused；
    wid 为空（wait --job 或不带 wid 的旧客户端）保留原有 w/wt/old，不挡也不踢。调用方持着登记锁。"""
    if not sess:
        return
    st = load_json(sf, {})
    h = st.get("holder") or {}
    alive = t - (h.get("t") or 0) < WAIT_GONE_S
    if h.get("s") and h["s"] != sess and alive and not take:
        who_s = f"账号 {h['a']}，" if h.get("a") else ""
        if mine or h.get("from") == sess:
            raise PJ.Refused(409, f"项目 {pid} 改由另一个会话等了（{who_s}{fmt_time(h['t0'])} 用 labmon wait --take 接手）：本会话别再挂 labmon wait，"
                                  "要看状态用 labmon status")
        save_json(sf, {**st, "refused": {"a": who, "t": t}})
        raise PJ.Refused(409, f"项目 {pid} 已有另一个会话在挂 labmon wait（{who_s}{fmt_time(h['t0'])} 起，最后一次来等 {fmt_time(h['t'])}）。"
                              "一个项目只让一个会话等，告警才不会被分走：本会话别再挂 wait，要看状态用 labmon status。"
                              "确认那边已经停了（例如是本会话续接前挂的），或要改由本会话负责这个项目的实验，用 labmon wait --take 接手（那边下一轮就退出）；"
                              f"那边 {fmt_time(h['t'] + WAIT_GONE_S)} 前没再来等也会自动让出")
    same = h.get("s") == sess and alive
    w_info: dict = {}
    if same:
        cur_w = h.get("w")
        old_w = [x for x in (h.get("old") or []) if isinstance(x, str)]
        if wid:
            if (mine and cur_w and cur_w != wid) or wid in old_w:
                at = f"（{fmt_time(h['wt'])} 起）" if h.get("wt") else ""
                raise PJ.Refused(409, f"项目 {pid} 已由本会话的新 wait 接替{at}：本条 wait 退出，告警由新 wait 接收")
            if cur_w and cur_w != wid:
                old_w = (old_w + [cur_w])[-OLD_WID_MAX:]
                w_info = {"w": wid, "wt": t, "old": old_w}
            else:
                w_info = {"w": wid, "wt": h["wt"] if cur_w == wid and h.get("wt") else t, **({"old": old_w} if old_w else {})}
        else:
            w_info = {k: h[k] for k in ("w", "wt", "old") if k in h}
    elif wid:
        w_info = {"w": wid, "wt": t}
    took = {"from": h["s"]} if take and h.get("s") and h["s"] != sess and alive else {}      # 被接手的那个会话再来时说“改由别的会话等了”
    save_json(sf, {**st, "holder": {"s": sess, "a": who, "t0": h["t0"] if same else t, "t": t,
                                    **(took or {k: h[k] for k in ("from",) if same and k in h}), **w_info}})


def dup_refused(out: Path, t: float | None = None) -> dict | None:
    """别的会话想挂 wait 被拦下了（#142，_claim 记的 refused）：DUP_SHOW_S 内、holder 还在时返回 {a: 被拦的账号, t: 时刻}，否则 None。"""
    t = time.time() if t is None else t
    st = load_json(state_file(out), {})
    r, h = st.get("refused") or {}, st.get("holder") or {}
    if not r.get("t") or t - r["t"] >= DUP_SHOW_S or t - (h.get("t") or 0) >= WAIT_GONE_S:
        return None
    return r


def _wakes(pid: str, hosts: set | None, overview: Path | None = None) -> dict:
    """全局快照 wake 里给这个项目的 {key: msg}。projects：只报给这些项目（None 为都报）；host：只报给项目快照里有这台主机的项目（要还、已还、对方在用），
    hosts 为 None 时只取不带 host 的。overview：测试换一份全局快照用。"""
    return {w["key"]: w["msg"] for w in ((load_json(overview, None) if overview else snapshot()) or {}).get("wake") or []
            if (w.get("projects") is None or pid in w["projects"]) and (not w.get("host") or w["host"] in (hosts or ()))}


def check_told(cfg: dict, sf: Path, overview: Path | None = None, *, remember: bool = True) -> list[str]:
    """labmon check 末尾列的：项目已归档的那句，与 wait 还没报过的页面上的改动（wake 里 page: 开头的，records.tell 写的，#121）。
    列出的记进 wait 的已报列表（只加不删，别的告警的记账不动），之后 wait 不重报。"""
    gone = PJ.archived_msg(cfg["id"])
    st = load_json(sf, {})
    seen = set(st.get("reported", []))
    new = {k: m for k, m in _wakes(cfg["id"], None, overview).items() if k.startswith("page:") and k not in seen}
    if new and remember:
        t = time.time()
        save_json(sf, {**st, "reported": sorted(seen | set(new)), "last": {**(st.get("last") or {}), **{k: t for k in new}}, "t": t})
    return ([gone] if gone else []) + list(new.values())


def collector_stale(cfg: dict, snap: dict | None, out: Path) -> str | None:
    """项目的采集停了的那句（快照超过 max(3×interval, stale_min) + 1 分钟没更新（config.stale_limit），或没有快照），没停为 None。
    wait 报本项目的 collector_stale、wait --job 报被等的别的项目的 collector_stale:<项目> 都经它。"""
    age = time.time() - snap["generated"] if snap else None
    if age is not None and age <= stale_limit(cfg["interval"], cfg["alerts"]["stale_min"]):
        return None
    return (f"采集已停 {age / 60:.0f} 分钟：看板服务可能没在跑，告诉用户（看板那台机器上 labmon service status）"
            if age is not None else f"看板上还没有 {cfg['id']} 的快照：看板服务可能没在跑，告诉用户（看板那台机器上 labmon service status）")


def _lane_cycle_alerts(snap: dict | None) -> tuple[dict[str, str], set[str]]:
    """从项目快照 lanes 提取所有 dep == "cycle" 车道的规范告警 {cycle_wake_key: msg} 及车道 id 集合（#334）。
    与 overview._cycle_wakes 共用 cycle_wake_key，确保无论 overview/collect 谁先写快照都只唤醒一次。"""
    if not snap:
        return {}, set()
    labels = {h["id"]: h.get("label") or h["id"] for h in snap.get("hosts", [])}
    out: dict[str, str] = {}
    lids: set[str] = set()
    for ln in snap.get("lanes", []):
        if ln.get("dep") != "cycle":
            continue
        if ln.get("id") is not None:
            lids.add(str(ln["id"]))
        cycles = ln.get("cycles") or []
        bad = ln.get("bad") or {}
        names = sorted(cycles) if cycles else (sorted(bad.keys()) if bad else ([ln["head"]] if ln.get("head") else []))
        host = ln.get("host") or ""
        key = cycle_wake_key(host, ln.get("root"), ln.get("queue"), names)
        hlabel = labels.get(host, host)
        q_desc = ln.get("queue") or ln.get("label") or ln.get("id") or "队列"
        who = "、".join(names[:3]) + (f" 等 {len(names)} 个任务" if len(names) > 3 else "")
        why = ln.get("waiting") or (next(iter(bad.values())) if bad else "依赖成环")
        stall = par_dead_dep_stall(ln)
        stall_s = ""
        if stall:
            behind_s = f"，连带堵死后段 {stall['behind']} 行无法放行" if stall["behind"] else ""
            stall_s = f"（0/{stall['par']} 停摆{behind_s}）"
        out[key] = f"{hlabel} 的 {q_desc} 出现依赖死锁" + (f"（{who}）" if who else "") + f"{stall_s}：{why}"
    return out, lids


def wait_check(cfg: dict, out: Path, sf: Path, overview: Path | None = None, extra: dict | None = None) -> dict:
    """读一次快照，返回新告警 {key: msg}（只报给会话看的：to 为 agent、both 的；报过的消失后 REWAKE_S 内再出现不再报，_new_alerts）。快照太旧（采集停了）也算一条告警。
    全局快照的 wake（借到卡、到了约定时间、对方在用、已归还、独占任务作废、依赖死锁 cycle）里与本项目有关的也当告警报。overview：测试换一份全局快照用。
    extra：另外要一起报的 {key: msg}（wait --job 的被等项目采集停了/死锁 JobWatch.stale；客户端同步配置的冲突、推不上），同样只报一次。"""
    pid = cfg["id"]
    gone = PJ.archived_msg(pid)
    if gone:                                          # 已归档：每次都报、不记账（会话再跑 wait 也立刻知道），不报 collector_stale
        return {"archived": gone}
    snap = load_json(out / "snapshot.json", None)
    cycle_lanes, cycle_lids = _lane_cycle_alerts(snap)
    current = {
        a["key"]: a["msg"] for a in (snap or {}).get("alerts", [])
        if a.get("to") != "user" and not (
            a["key"].startswith("dep:") and a["key"].endswith(":cycle")
            and any(a["key"].startswith(f"dep:{lid}:") for lid in cycle_lids)
        )
    }   # 只给用户的（常驻主机 host_down:）不叫醒会话，labmon status 照列（#88、#715）；与 cycle_lanes 同一车道的 dep:...:cycle 归一到 cycle_wake_key 去重
    current.update(cycle_lanes)
    hosts = {h["id"] for h in (snap or {}).get("hosts", [])}     # 本项目的主机（与 serve.proj_events 同一口径）：登记所在的都算，车道跑完收起了也算（#117）
    current.update(_wakes(pid, hosts, overview))
    current.update(extra or {})
    stale = collector_stale(cfg, snap, out)
    if stale:
        current["collector_stale"] = stale
    return {k: current[k] for k in _new_alerts(sf, current)}


def _fresh_live(snap: dict | None, name: str) -> bool:
    """快照里 name 还在跑或排队，是这一轮真采到的（#614）：不是不在内网时的旧快照（lan），所在车道也不是探针失败沿用上一次的（stale）。"""
    snap = snap or {}
    if snap.get("lan"):
        return False
    stale = {ln["id"] for ln in snap.get("lanes", []) if ln.get("stale")}
    return not any(j["lane"] in stale for j in snap.get("jobs", []) if j["id"] == name and j["status"] in ("running", "queued"))


def _job_state_core(
    snap: dict | None,
    name: str,
    rows: list[tuple[str, dict]],
    *,
    lanes: dict[str, dict] | None = None,
    labels: dict[str, str] | None = None,
) -> dict:
    """看板侧判定单个任务此刻状态的唯一纯核心（job_state 与 board_deps_snapshot 共用）。
    返回 {st, host, t1, eta, job, lane, row, blocked_why, returned}。"""
    snap = snap or {}
    lanes = lanes if lanes is not None else {ln["id"]: ln for ln in snap.get("lanes", [])}
    labels = labels if labels is not None else {h["id"]: h.get("label") or h["id"] for h in snap.get("hosts", [])}
    where = lambda ln: f"{labels.get(ln.get('host'), ln.get('host'))} {ln.get('label') or ln.get('id')}"
    js = [j for j in snap.get("jobs", []) if j["id"] == name]

    def stuck(j):
        ln = lanes.get(j["lane"], {})
        if (ln.get("par") or 1) > 1:         # 并行清单（#147、#869、#870）：单行等不来时别的行照跑；仅窗口被不可自愈依赖占满停摆或显式触发 #334 窗口死锁时窗口外行判 blocked
            if name in (ln.get("bad") or {}):
                return f"不会再跑：{where(ln)} 卡在依赖上：{ln['bad'][name]}", False
            stall = par_dead_dep_stall(ln)
            if stall:
                if stall["dep"] == "cycle":
                    win_dl = ln.get("win_deadlock")
                    if win_dl is None:
                        # collect.parse_gpu_queue 仅在窗口死锁为真时写入 win_deadlock: True（非死锁车道省略该键）；
                        # 缺键时回退核对 PAR_WIN_DEADLOCK_MARK 以兼容未带 win_deadlock 的旧快照/合成夹具（可删：#870 部署后活跃项目采过一轮新快照且夹具迁完，2026-12-22 后可删，见 docs/concepts.md「现有的兼容代码」）
                        win_dl = PAR_WIN_DEADLOCK_MARK in str(ln.get("waiting") or "")
                    if win_dl:
                        return f"不会再跑：{where(ln)} 并行窗口已死锁：{ln.get('waiting')}", False
                else:
                    behind_s = f"，连带堵死后段 {stall['behind']} 行" if stall["behind"] else ""
                    return f"不会再跑：{where(ln)} 并行窗口已被 {stall['bad_n']} 行不可自愈依赖占满（0/{stall['par']} 停摆{behind_s}）：{ln.get('waiting')}", False
        elif ln.get("dep") in DEAD_DEPS:
            return f"不会再跑：{where(ln)} 卡在依赖上：{ln.get('waiting')}", False
        if ln.get("returned"):
            return f"不会再跑：{where(ln)} 所在主机已归还，清单没搬走（换到在用主机：labmon worker add）", True
        return None, False

    run = next((j for j in js if j["status"] == "running"), None)
    if run:
        ln = lanes.get(run["lane"], {"id": run["lane"]})
        hid = run.get("host") or ln.get("host")
        return {
            "st": "running", "host": hid, "t1": None, "eta": run.get("eta_ts"),
            "job": run, "lane": ln, "row": None, "blocked_why": None, "returned": bool(ln.get("returned")),
        }
    queued = [j for j in js if j["status"] == "queued"]
    if queued:
        j = next((x for x in queued if stuck(x)[0] is None), None)
        if j is None:
            why, ret = stuck(queued[0])
            ln = lanes.get(queued[0]["lane"], {"id": queued[0]["lane"]})
            return {
                "st": "blocked", "host": ln.get("host"), "t1": None, "eta": None,
                "job": queued[0], "lane": ln, "row": None, "blocked_why": why, "returned": ret,
            }
        ln = lanes.get(j["lane"], {"id": j["lane"]})
        return {
            "st": "queued", "host": ln.get("host"), "t1": None, "eta": j.get("eta_ts"),
            "job": j, "lane": ln, "row": None, "blocked_why": None, "returned": bool(ln.get("returned")),
        }
    # 排除从 usage 表回填仅供时间线展示的临时主机历史 done 行（from_usage，#816），
    # 避免旧实例成功记录抢先覆盖后续实例重跑失败的最新 usage 终态（交由下方 rows 按最新时刻判定）
    ends = [j for j in js if j["status"] in ("done", "failed") and not j.get("from_usage")]
    if ends:
        j = max(ends, key=lambda x: x.get("end_ts") or 0)
        ln = lanes.get(j["lane"], {"id": j["lane"]})
        return {
            "st": j["status"], "host": j.get("host") or ln.get("host"), "t1": j.get("end_ts"), "eta": None,
            "job": j, "lane": ln, "row": None, "blocked_why": None, "returned": bool(ln.get("returned")),
        }
    rs = [(h, r) for h, r in rows if r.get("st") in ("done", "failed")]
    if rs:
        h, r = max(rs, key=lambda x: x[1].get("t") or 0)
        return {
            "st": r["st"], "host": h, "t1": r.get("t"), "eta": None,
            "job": None, "lane": None, "row": (h, r), "blocked_why": None, "returned": False,
        }
    return {
        "st": "missing", "host": None, "t1": None, "eta": None,
        "job": None, "lane": None, "row": None, "blocked_why": None, "returned": False,
    }


def job_state(snap: dict | None, name: str, rows: list[tuple[str, dict]]) -> dict:
    """一个任务此刻的状态（labmon wait --job）：snap 是它所在项目的快照（None 为没有），rows 是工作台存的用量记录里
    这个项目这个任务的行 [(主机, 行)]（SQLite usage 表，30 天；车道收起后快照里没有它时才看）。返回 {st, text}：
    - running / queued：快照 jobs[] 里还会跑的（几条车道都有同名的：在跑的优先，再取排队里不卡住的；与 worker 的依赖判定“还会跑的盖过以前的结果”一致）；
    - blocked：排着、但不会再跑：所在车道队首的依赖等不来（车道的 dep 是 failed / missing / cycle，原因取 worker 的 waiting；并行清单只看这一行自己的，车道的 bad），或所在主机已归还、清单没搬走；
    - done / failed：快照里同名的取最晚结束的那条，带日志位置（车道的 logs_dir，探针给的）；快照里没有的取用量记录里最后一次（停下重排的不算）；
    - missing：都没有。
    作废（重新排队）不在这里认：看全局快照 wake 的 void:（JobWatch）。"""
    snap = snap or {}
    lanes = {ln["id"]: ln for ln in snap.get("lanes", [])}
    labels = {h["id"]: h.get("label") or h["id"] for h in snap.get("hosts", [])}
    where = lambda ln: f"{labels.get(ln.get('host'), ln.get('host'))} {ln.get('label') or ln.get('id')}"
    core = _job_state_core(snap, name, rows, lanes=lanes, labels=labels)
    st = core["st"]
    if st == "running":
        run, ln = core["job"], core["lane"]
        eta = f"，预计 {fmt_time(run['eta_ts'])} 跑完" if run.get("eta_ts") else ""
        if run.get("host"):                  # 清单搬走前那台放的、在那台跑完这一格（#100）：车道已跟着登记走
            return {"st": "running", "text": f"在 {labels.get(run['host'], run['host'])} 上跑{eta}（清单已搬到 {where(ln)}，这一格在原主机跑完）"}
        return {"st": "running", "text": f"在 {where(ln)} 上跑{eta}"}
    if st == "blocked":
        return {"st": "blocked", "text": core["blocked_why"]}
    if st == "queued":
        j, ln = core["job"], core["lane"]
        head = next((x for x in snap.get("jobs", []) if x["lane"] == j["lane"] and x["status"] == "queued"), None) is j
        why = f"（{ln['waiting']}）" if head and ln.get("waiting") else ""
        start = f"，预计 {fmt_time(j['plan_start_ts'])} 开始" if j.get("plan_start_ts") else ""
        return {"st": "queued", "text": f"在 {where(ln)} 排队{start}{why}"}
    if st in ("done", "failed") and core["job"] is not None:
        j, ln = core["job"], core["lane"]
        took = f"，用时 {fmt_dur(j['actual_min'] * 60)}" if j.get("actual_min") else ""
        at = f"，{fmt_time(j['end_ts'])} 跑完" if j.get("end_ts") else ""
        log = f"；日志 {ln.get('host')}:{ln['logs_dir']}/{name}.log" if ln.get("logs_dir") else ""
        host_entry = next((h for h in snap.get("hosts") or [] if h.get("id") == ln.get("host")), None)
        host_mounts = host_entry.get("mounts") if isinstance(host_entry, dict) else None
        is_eph_lane = ln.get("type") == "ephemeral" or (isinstance(host_entry, dict) and CP.caps_of_entry(host_entry).source == "ephemeral")
        if st == "done":
            art = (f"；产物目录 {EP.artifact_vol_text(j['artifact_dir'], host_mounts)}"
                   if is_eph_lane and j.get("artifact_dir") else "")
            return {"st": "done", "text": f"成功{at}{took}（{where(ln)}）{log}{art}"}
        how = f"被信号终止（退出码 {j['killed']}）" if j.get("killed") else "失败"
        can_retry = (
            CP.supports(CP.caps_of_entry(host_entry), "job_retry")[0]
            if isinstance(host_entry, dict) else (ln.get("type") != "ephemeral")
        )
        if ln.get("type") == "ephemeral" or not can_retry:
            if j.get("artifact_dir"):
                vol = EP.artifact_vol(j["artifact_dir"], host_mounts)
                art_t = EP.artifact_vol_text(j["artifact_dir"], host_mounts)
                art = (f"；产物目录 {art_t}（确认旧实例已离线后可在新实例从 ckpt/latest.pt 续跑）"
                       if (vol and vol["persistent"]) else f"；产物目录 {art_t}")
            else:
                art = ""
            return {"st": "failed", "text": f"{how}{at}{took}（{where(ln)}）{art}"}
        q_host = ln.get("host") or "<主机|pool>"
        q_file = ln.get("queue") or "<清单>"
        pid_arg = f" --project {snap['id']}" if snap.get("id") else ""
        redo = f"；要重跑请执行 labmon queue retry {q_host} {q_file}{pid_arg} --job {name}"
        art_s = f"；产物目录 {EP.artifact_vol_text(j['artifact_dir'], host_mounts)}" if (is_eph_lane and j.get("artifact_dir")) else ""
        return {"st": "failed", "text": f"{how}{at}{took}（{where(ln)}）{log}{redo}{art_s}"}
    if st in ("done", "failed") and core["row"] is not None:
        h, r = core["row"]
        ok = st == "done"
        return {"st": st, "text": f"{'成功' if ok else '失败'}，{fmt_time(r['t'])} 跑完，用时 {fmt_dur(r['t'] - r['s'])}"
                                   f"（{h} 上 {r.get('root')} 的 {r.get('queue')}；项目快照里已没有这一行：车道收起了或行删了）"}
    return {"st": "missing", "text": "找不到：项目的清单里没有这一行，近 30 天也没跑过（任务名写错了，或它所在的清单没登记）"}


def board_deps_snapshot(
    snap: dict | None = None,
    *,
    prev_snap: dict | None = None,
    ephemeral_recs: list[dict] | tuple[dict, ...] | None = None,
    prog: dict | None = None,
    projects: set[str] | list[str] | tuple[str, ...] | None = None,
    t: float | None = None,
    since_t: float | None = None,
    returned_ids: set[str] | None = None,
    host_homes: dict[str, tuple[str, str]] | None = None,
    host_skews: dict[str, float] | None = None,
) -> dict:
    """看板侧跨主机依赖状态聚合的唯一实现（#690 X1 / #731）：
    复用 _job_state_core（项目快照 + SQLite usage）并叠加实时临时实例与在线/宽限期内 worker todo/plan，
    供 overview._to_worker 下发 deps_board.json 与 queuectl._dep_status_context 共用。

    返回：
      {
        "t": float,
        "jobs": {(project, name): {"st": "done"|"failed"|"pending", "host": str, "home": (kind, key),
                                   "t1": float|None, "eta": float|None, "held": str|None, "st_t": float|None,
                                   "from_snap": bool}},
        "lanes": [{"project": str, "host": str, "home": (kind, key), "jobs": [...], "deps": {...}, "par": int, "held": str|None}],
      }
    """
    t = time.time() if t is None else float(t)
    snap = snap or {}
    prev_snap = prev_snap or {}
    prog = prog or {}
    ret_ids = set(returned_ids or ())
    proj_filter: set[str] | None = None
    if projects is not None:
        proj_filter = {str(p) for p in projects if p}
        if not proj_filter:
            return {"t": t, "jobs": {}, "lanes": []}

    # 1. 建立主机 -> home（共享域标识）与时钟偏差 skew（host_clk - board_t）映射，统一消费 caps.caps_of_entry
    homes: dict[str, tuple[str, str]] = dict(host_homes or {})
    skews: dict[str, float] = {
        str(k): float(v) for k, v in (host_skews or {}).items()
        if isinstance(v, (int, float)) and not isinstance(v, bool)
    }
    snap_hosts = [e for e in (snap.get("hosts") or []) if isinstance(e, dict) and e.get("id")]
    prev_hosts_map = {
        str(e["id"]): e for e in (prev_snap.get("hosts") or [])
        if isinstance(e, dict) and e.get("id")
    }
    snap_gen = float(snap.get("generated") or t)
    prev_gen = float(prev_snap.get("generated") or 0.0)
    for e, ref_t in (*((pe, prev_gen or t) for pe in prev_hosts_map.values()), *((ce, snap_gen) for ce in snap_hosts)):
        hid = str(e["id"])
        caps_e = CP.caps_of_entry(e)
        if hid not in homes:
            homes[hid] = caps_e.home
        if caps_e.source == "ephemeral" and caps_e.runner != "worker":
            skews[hid] = 0.0
        elif isinstance(e.get("clock_skew"), (int, float)) and not isinstance(e.get("clock_skew"), bool):
            skews[hid] = float(e["clock_skew"])
        elif hid not in skews and isinstance(e.get("clock"), (int, float)) and not isinstance(e.get("clock"), bool):
            skews[hid] = float(e["clock"]) - ref_t

    if ephemeral_recs is None:
        eph_recs = list(EP._load_all_cached())
    else:
        eph_recs = [r for r in ephemeral_recs if isinstance(r, dict) and r.get("host_id")]
    eph_ids: set[str] = set()
    for rec in eph_recs:
        ehid = str(rec["host_id"])
        homes.setdefault(ehid, ("ephemeral", ehid))
        if not EP._is_agent_rec(rec):
            eph_ids.add(ehid)
            skews[ehid] = 0.0

    def _home_of(hid: str | None) -> tuple[str, str]:
        if not hid:
            return ("unknown", "")
        return homes.get(hid, ("unknown", hid))

    def _to_board_ts(ts: float | None, hid: str | None) -> float | None:
        if not isinstance(ts, (int, float)) or isinstance(ts, bool):
            return None
        if not hid or hid in eph_ids:
            return float(ts)
        return float(ts) - skews.get(hid, 0.0)

    # 2. 解析各 worker 主机（含临时 Agent 统一 worker）的实时 todo / plan / 新鲜度（瞬断或读状态失败沿用 dep_last / prev_snap 中 DEP_STALE_S 内的 todo）
    live_worker: dict[str, dict] = {}
    fresh_worker_todos: dict[str, tuple[float, set[tuple[str, str]]]] = {}
    for e in snap_hosts:
        caps = CP.caps_of_entry(e)
        if caps.runner != "worker":
            continue
        hid = str(e["id"])
        if hid in ret_ids or e.get("stopped"):
            continue
        st = e.get("status") if isinstance(e.get("status"), dict) else None
        host_age: float | None = None
        host_st_t: float | None = None
        host_skew = skews.get(hid, 0.0)
        todo_list: list[dict] = []
        plan_ends: dict[tuple[str, str], float | None] = {}
        host_caps: set[str] = set()
        if st is not None and st.get("t"):
            host_st_t = float(st["t"]) - host_skew
            host_age = max(0.0, t - host_st_t)
            todo_list = [ln for ln in (st.get("todo") or []) if isinstance(ln, dict) and ln.get("project") and ln.get("jobs")]
            host_caps = {str(x) for x in (st.get("caps") or []) if isinstance(x, str)}
        else:
            dl = e.get("dep_last") if isinstance(e.get("dep_last"), dict) else None
            if dl and dl.get("todo") and isinstance(dl.get("st_t"), (int, float)):
                host_st_t = float(dl["st_t"])
                host_age = max(0.0, t - host_st_t)
                todo_list = [ln for ln in dl["todo"] if isinstance(ln, dict) and ln.get("project") and ln.get("jobs")]
                host_caps = {str(x) for x in (dl.get("caps") or []) if isinstance(x, str)}
            elif hid in prev_hosts_map and not prev_hosts_map[hid].get("stopped"):
                pe = prev_hosts_map[hid]
                pst = pe.get("status") if isinstance(pe.get("status"), dict) else None
                pdl = pe.get("dep_last") if isinstance(pe.get("dep_last"), dict) else None
                if pst is not None and pst.get("t"):
                    if pe.get("age") is not None:
                        base_age = float(pe["age"])
                    else:
                        base_clk = float(pe.get("clock") or prev_gen or t)
                        base_age = max(0.0, base_clk - float(pst["t"]))
                    delta = max(0.0, t - prev_gen) if prev_gen > 0 else 0.0
                    host_age = max(0.0, base_age + delta)
                    host_st_t = t - host_age
                    st = pst
                    todo_list = [ln for ln in (pst.get("todo") or []) if isinstance(ln, dict) and ln.get("project") and ln.get("jobs")]
                    host_caps = {str(x) for x in (pst.get("caps") or []) if isinstance(x, str)}
                elif pdl and pdl.get("todo") and isinstance(pdl.get("st_t"), (int, float)):
                    host_st_t = float(pdl["st_t"])
                    host_age = max(0.0, t - host_st_t)
                    todo_list = [ln for ln in pdl["todo"] if isinstance(ln, dict) and ln.get("project") and ln.get("jobs")]
                    host_caps = {str(x) for x in (pdl.get("caps") or []) if isinstance(x, str)}
        if host_age is None or host_age > DEP_STALE_S or (st is None and not todo_list):
            continue
        if st is not None and host_age <= STALE_S:
            for pln in (st.get("plan") or {}).get("lanes") or []:
                if not isinstance(pln, dict):
                    continue
                pp = pln.get("project")
                for pj in pln.get("jobs") or []:
                    if isinstance(pj, dict) and pp and pj.get("name"):
                        t1_v = pj.get("t1")
                        plan_ends[(str(pp), str(pj["name"]))] = (float(t1_v) - host_skew) if isinstance(t1_v, (int, float)) else None
        live_worker[hid] = {
            "age": host_age,
            "st_t": host_st_t,
            "stale": host_age > STALE_S,
            "plan_ends": plan_ends,
            "todo": todo_list,
            "home": _home_of(hid),
            "deps_typed": DEPS_ANY_CAP in host_caps,
        }
        if host_age <= STALE_S and host_st_t is not None:
            tkeys = {(str(ln["project"]), str(n)) for ln in todo_list for n in ln.get("jobs") or [] if n}
            fresh_worker_todos[hid] = (host_st_t, tkeys)

    # 3. 查询 SQLite usage（单次按项目索引查询，并将结束时刻 t 统一归一化到看板时钟），按 _job_state_core 汇总项目快照 + usage 基线
    usage_by_proj: dict[str, dict[str, list[tuple[str, dict]]]] = {}
    usage_rows = (
        DB.query_usage(projects=sorted(proj_filter), since_t=since_t)
        if proj_filter is not None
        else DB.query_usage(since_t=since_t)
    )
    for h, row in usage_rows:
        p = row.get("p") or row.get("project")
        nm = row.get("n") or row.get("name")
        if p and nm:
            hs = str(h)
            norm_t = _to_board_ts(row.get("t"), hs)
            nrow = dict(row, t=norm_t) if norm_t is not None and norm_t != row.get("t") else row
            usage_by_proj.setdefault(str(p), {}).setdefault(str(nm), []).append((hs, nrow))

    reg_pids = set(PJ.registered())
    if proj_filter is not None:
        proj_ids = set(proj_filter)
    else:
        proj_ids = set(PJ.project_ids()) | set(usage_by_proj)
        for lw in live_worker.values():
            for ln in lw["todo"]:
                proj_ids.add(str(ln["project"]))
        for rec in eph_recs:
            if rec.get("project"):
                proj_ids.add(str(rec["project"]))

    jobs_out: dict[tuple[str, str], dict] = {}
    for pid in sorted(proj_ids):
        psnap = cached_json(PJ.out_dir(pid) / "snapshot.json", None) if pid in reg_pids else None
        psnap_gen = float((psnap or {}).get("generated") or 0.0)
        lanes_map = {ln["id"]: ln for ln in (psnap or {}).get("lanes", [])}
        labels_map = {h["id"]: h.get("label") or h["id"] for h in (psnap or {}).get("hosts", [])}
        rows_map = usage_by_proj.get(pid) or {}
        names = {str(j["id"]) for j in (psnap or {}).get("jobs") or [] if j.get("id")} | set(rows_map)
        for nm in sorted(names):
            rlist = rows_map.get(nm) or []
            core = _job_state_core(psnap, nm, rlist, lanes=lanes_map, labels=labels_map)
            st = core["st"]
            if st == "missing":
                continue
            hid = str(core["host"]) if core.get("host") else ""
            if st in ("running", "queued", "blocked"):
                if core.get("returned") or (hid and hid in ret_ids):
                    continue
                # 若该主机已有比项目快照更新的新鲜 status 且 todo 已无此任务，且 SQLite usage 已落终态，采用最新终态防滞留
                fw = fresh_worker_todos.get(hid)
                if fw is not None and psnap_gen > 0 and fw[0] > psnap_gen and (pid, nm) not in fw[1]:
                    done_rows = [(rh, r) for rh, r in rlist if r.get("st") in ("done", "failed") and (r.get("t") or 0) >= psnap_gen - 60]
                    if done_rows:
                        rh, rr = max(done_rows, key=lambda x: x[1].get("t") or 0)
                        jobs_out[(pid, nm)] = {
                            "st": rr["st"], "host": rh, "home": _home_of(rh),
                            "t1": float(rr["t"]) if rr.get("t") is not None else None,
                            "eta": None, "held": None, "st_t": None, "from_snap": True,
                        }
                        continue
                eta_v = core.get("eta")
                pj = prog.get((pid, nm))
                if pj and pj.get("eta_ts"):
                    eta_v = float(pj["eta_ts"])
                jobs_out[(pid, nm)] = {
                    "st": "pending", "host": hid, "home": _home_of(hid),
                    "t1": None, "eta": float(eta_v) if isinstance(eta_v, (int, float)) else None,
                    "held": None, "st_t": None, "from_snap": True,
                }
            elif st in ("done", "failed"):
                t1_v = core.get("t1")
                # 来自项目快照非 ephemeral 主机的 end_ts 为来源机时钟，需归一化到看板时钟；来自 usage row 的已在上方归一化
                if core["job"] is not None:
                    t1_norm = _to_board_ts(t1_v, hid)
                else:
                    t1_norm = float(t1_v) if isinstance(t1_v, (int, float)) and not isinstance(t1_v, bool) else None
                jobs_out[(pid, nm)] = {
                    "st": st, "host": hid, "home": _home_of(hid),
                    "t1": t1_norm,
                    "eta": None, "held": None, "st_t": None, "from_snap": core["job"] is not None,
                }

    # 4. 叠加实时临时实例（Colab）：推模式直接来自 ephemeral 状态文件；临时 Agent 若已进入 live_worker 则以 worker todo/plan 为准
    for rec in eph_recs:
        pid = str(rec.get("project") or "")
        if not pid or (proj_filter is not None and pid not in proj_filter):
            continue
        hid = str(rec["host_id"])
        if EP._is_agent_rec(rec) and hid in live_worker:
            continue
        is_online = rec.get("state") == "online"
        last_seen = float(rec.get("last_seen") or 0.0)
        for j in rec.get("jobs") or []:
            if not isinstance(j, dict) or not j.get("id"):
                continue
            jid = str(j["id"])
            jst = j.get("status")
            k = (pid, jid)
            cur = jobs_out.get(k)
            if is_online and jst in ("running", "queued"):
                if cur and cur["st"] in ("done", "failed") and cur.get("t1") and cur["t1"] > last_seen + 5:
                    continue
                eta_v = None
                if jst == "running":
                    ph = EP.job_phase(rec, j)
                    if EP.is_running_phase(ph):
                        eta_v = EP._job_eta(j, prog, pid, t, phase=ph)
                elif cur and cur["st"] == "pending" and cur.get("host") == hid:
                    eta_v = cur.get("eta")
                jobs_out[k] = {
                    "st": "pending", "host": hid, "home": _home_of(hid),
                    "t1": None, "eta": float(eta_v) if isinstance(eta_v, (int, float)) else None,
                    "held": None, "st_t": None, "from_snap": True,
                }
            elif jst in ("done", "failed"):
                t1_v = j.get("end_ts") or rec.get("down_at") or last_seen
                t1_f = float(t1_v) if isinstance(t1_v, (int, float)) else None
                if cur and cur["st"] == "pending" and cur.get("host") != hid:
                    continue
                if cur and cur["st"] in ("done", "failed") and cur.get("t1") and t1_f is not None and cur["t1"] >= t1_f:
                    continue
                jobs_out[k] = {
                    "st": jst, "host": hid, "home": _home_of(hid),
                    "t1": t1_f, "eta": None, "held": None, "st_t": None, "from_snap": True,
                }

    # 5. 叠加实时 worker status.todo / plan（含 slot、held、st_t 及跨主机成环检测所需车道拓扑）
    # 同盘共享物理清单（同共享盘 HOME 且 pure.on_shared_disk：共享清单或在该盘工作根下）的几份副本先归组（lanes_out 里先放组键占位），
    # 循环后按新鲜度裁决唯一拓扑（同 worker.deps._dedup_dep_lanes）；容器本地盘私有清单与独立主机的各台各列，互不合并（#870）
    lanes_out: list = []
    lane_groups: dict[tuple, list[tuple[list[str], dict | None]]] = {}
    # 按新鲜度排序：更新鲜的主机优先占据同任务 pending 归属及同盘共享清单唯一拓扑（#870）
    for hid, lw in sorted(live_worker.items(), key=lambda item: (item[1]["age"], 0 if item[1].get("deps_typed") else 1, item[0])):
        st_t = lw["st_t"]
        is_stale = lw["stale"]
        plan_ends = lw["plan_ends"]
        for ln in lw["todo"]:
            pid = str(ln["project"])
            if proj_filter is not None and pid not in proj_filter:
                continue
            jnames = [str(n) for n in (ln.get("jobs") or []) if isinstance(n, str) and n]
            if not jnames:
                continue
            held = ln.get("held") if isinstance(ln.get("held"), str) and ln.get("held") else None
            raw_deps = ln.get("deps") if isinstance(ln.get("deps"), dict) else {}
            par = ln.get("par") if isinstance(ln.get("par"), int) and not isinstance(ln.get("par"), bool) and ln.get("par") > 1 else 1
            lroot, lqueue = ln.get("root"), ln.get("queue")
            home = lw["home"]
            lkey = None
            if lroot and lqueue and home[0] == "shared" and on_shared_disk(str(lroot), ln.get("shared"), str(home[1]).rsplit("/", 1)[0]):
                lkey = (home, pid, path_key(list_path(str(lroot), str(lqueue))))
            lane_row = None
            if raw_deps or len(jnames) > 1 or ln.get("gang"):
                clean_deps = {}
                for dn, ds in raw_deps.items():
                    if isinstance(dn, str) and isinstance(ds, list):
                        cds = [[str(x[0]), str(x[1])] for x in ds if isinstance(x, (list, tuple)) and len(x) >= 2 and x[0] and x[1]]
                        if cds:
                            clean_deps[dn] = cds
                raw_any = ln.get("deps_any") if isinstance(ln.get("deps_any"), dict) else {}
                clean_any = {}
                for dn, ds in raw_any.items():
                    if isinstance(dn, str) and isinstance(ds, list):
                        cds = [[str(x[0]), str(x[1])] for x in ds if isinstance(x, (list, tuple)) and len(x) >= 2 and x[0] and x[1]]
                        if cds:
                            clean_any[dn] = cds
                lane_row = {
                    "project": pid,
                    "host": hid,
                    "home": lw["home"],
                    "jobs": jnames,
                    "deps": clean_deps,
                    "par": par,
                    "held": held,
                }
                if clean_any:
                    lane_row["deps_any"] = clean_any
                if lw.get("deps_typed") or ("deps_any" in ln):
                    lane_row["deps_typed"] = True
            if lkey is None:
                if lane_row is not None:
                    lanes_out.append(lane_row)
            else:
                if lkey not in lane_groups:
                    lane_groups[lkey] = []
                    lanes_out.append(lkey)
                lane_groups[lkey].append((jnames, lane_row))
            for nm in jnames:
                k = (pid, nm)
                cur = jobs_out.get(k)
                # 若 SQLite/快照已有严格晚于该主机状态时刻的终态完成记录，则不被稍旧的 todo 覆盖（同 Worker.dep_state）
                if cur and cur["st"] in ("done", "failed") and cur.get("t1") and st_t is not None and cur["t1"] > st_t + 5:
                    continue
                eta_v = None
                pj = prog.get(k)
                if pj and pj.get("eta_ts"):
                    eta_v = float(pj["eta_ts"])
                elif k in plan_ends and plan_ends[k] is not None:
                    eta_v = float(plan_ends[k])
                # 若同任务已在另一台更新鲜的 worker 上 pending，保留更新鲜者的归属，只补全缺失的 eta/held
                if cur and cur["st"] == "pending" and cur.get("host") in live_worker and cur.get("host") != hid:
                    if cur.get("eta") is None and eta_v is not None:
                        cur["eta"] = eta_v
                    continue
                jobs_out[k] = {
                    "st": "pending",
                    "host": hid,
                    "home": lw["home"],
                    "t1": None,
                    "eta": eta_v,
                    "held": held,
                    "st_t": st_t if is_stale else None,
                    "from_snap": True,
                }

    # 同一共享清单取最新鲜的、产出拓扑的那份（只列在跑无依赖单行的副本不占位吞掉别的副本的未认领行与依赖边）；
    # 比它更新鲜的副本也列着的行以更新鲜的为准（那份没写依赖：清单改过或已开跑），去掉这份里的旧依赖
    lanes_res: list[dict] = []
    for item in lanes_out:
        if isinstance(item, dict):
            lanes_res.append(item)
            continue
        copies = lane_groups[item]
        pick = next((i for i, c in enumerate(copies) if c[1] is not None), None)
        if pick is None:
            continue
        row = copies[pick][1]
        fresher = {n for jn, _ in copies[:pick] for n in jn}
        if fresher:
            row = dict(row, deps={n: ds for n, ds in row["deps"].items() if n not in fresher})
            if "deps_any" in row:
                da = {n: ds for n, ds in row["deps_any"].items() if n not in fresher}
                if da:
                    row["deps_any"] = da
                else:
                    row.pop("deps_any")
        lanes_res.append(row)
    return {"t": t, "jobs": jobs_out, "lanes": lanes_res}


def _k(k: tuple[str, str]) -> str:
    return f"{k[0]}/{k[1]}"


class JobWatch:
    """labmon wait --job 的一次等待（#135）：每轮 check 读项目快照与全局快照，返回各任务 {(项目, 任务): {st, text, final}}。
    final 的条件（快照是上一轮采的，刚加的行、刚删掉 .done 重排的任务上一份快照里还是“找不到”“已跑完”，#56 同一教训）：
    - 这次等的过程中见过它在跑或排队、之后跑完了（done / failed）：当场算；
    - 其余的结束、找不到、不会再跑：要连着 JOB_CONFIRM 份开始等之后写出的快照都这样（看板那台不在内网的、有车道沿用上一次探针数据（stale）的那份不算：数据不是这一轮的）；
    - 开始等之后全局快照 wake 里新出现了它的 void:（作废、被挤掉，已重新排队）：当场算，st 为 voided；
    - 别的项目不在看板上（含已归档）：当场算 missing。
    快照里没有这一行、退到用量记录时，比最后一次真采到它在跑或排队的那份快照（live_g；不在内网、车道 stale 的不算）早 LIVE_SLACK_S 以上结束的记录
    不是这一次的结果（#614：搬家那一轮车道一度不在快照里，曾把前一日另一台同名任务的失败当成结果；留余量是因为 generated 是整轮采集结束时刻、记录的 t 是容器时钟）。
    被等的别的项目采集停了（collector_stale）记进 self.stale {collector_stale:<项目>: 那句}，wait 并进 wait_check 当告警报（本项目的 wait_check 自己报）。
    内部状态经 state() 交给客户端、下一次请求经 restore() 带回（#162：服务端不记会话）。overview：测试换一份全局快照用。"""

    def __init__(self, cfg: dict, out: Path, names: list[str], overview: Path | None = None):
        self.pid, self.out, self.ov, self.t0 = cfg["id"], out, overview, time.time()
        self.keys = list(dict.fromkeys(job_key(n, self.pid) for n in names))
        self.live, self.streak, self.final, self.voids0, self.void_keys, self.stale = set(), {}, {}, None, set(), {}
        self.live_g: dict = {}          # 最后一次见到它在跑或排队的那份快照的 generated

    def state(self) -> dict:
        """要交给客户端带回的内部状态（JSON）。"""
        return {"t0": self.t0, "live": sorted(_k(k) for k in self.live), "live_g": {_k(k): g for k, g in sorted(self.live_g.items())}, "streak": {_k(k): [s, sorted(g)] for k, (s, g) in self.streak.items()},
                "final": {_k(k): v for k, v in self.final.items()}, "voids0": None if self.voids0 is None else sorted(self.voids0),
                "void_keys": sorted(self.void_keys)}

    def restore(self, st: dict | None) -> "JobWatch":
        """接着上一次请求的状态等（st 是上一次 state() 的，客户端原样带回；没有是刚开始等）。"""
        if st:
            key = lambda s: tuple(s.split("/", 1))     # noqa: E731
            self.t0 = float(st.get("t0") or self.t0)
            self.live = {key(s) for s in st.get("live") or []}
            self.live_g = {key(s): float(g) for s, g in (st.get("live_g") or {}).items()}
            self.streak = {key(s): (v[0], set(v[1])) for s, v in (st.get("streak") or {}).items()}
            self.final = {key(s): v for s, v in (st.get("final") or {}).items()}
            self.voids0 = None if st.get("voids0") is None else set(st["voids0"])
            self.void_keys = set(st.get("void_keys") or [])
        return self

    def name(self, k: tuple[str, str]) -> str:
        return k[1] if k[0] == self.pid else f"{k[0]}/{k[1]}"

    def _snap(self, p: str) -> tuple[dict | None, str | None]:
        """项目 p 的快照，或它不在看板上的那句。本项目取 wait 的 out；别的项目取看板上登记的输出目录（projects.out_dir）。"""
        if p == self.pid:
            return load_json(self.out / "snapshot.json", None), None
        if p in PJ.archived():
            return None, f"项目 {p} 已归档"
        try:
            cfg = PJ.load_cfg(p) if p in PJ.registered() else None
        except ConfigError:
            cfg = None
        if not cfg:
            return None, f"看板上没有项目 {p}"
        out = PJ.out_dir(p)
        snap = load_json(out / "snapshot.json", None)
        stale = collector_stale(cfg, snap, out)
        if stale:
            self.stale[f"collector_stale:{p}"] = f"等的任务所在的项目 {p}：{stale}"
        cyc, _ = _lane_cycle_alerts(snap)
        for ck, cm in cyc.items():
            self.stale[ck] = f"等的任务所在的项目 {p}：{cm}"
        return snap, None

    def check(self) -> dict:
        glob = (load_json(self.ov, None) if self.ov else snapshot()) or {}
        keys = set(self.keys)
        voids = {w["key"]: w for w in glob.get("wake") or [] if tuple(w.get("job") or ()) in keys}
        if self.voids0 is None:
            self.voids0 = set(voids)
        rows, cur, self.stale = None, {}, {}
        for k in self.keys:
            if k in self.final:
                continue
            v = next((w for key, w in voids.items() if key not in self.voids0 and tuple(w["job"]) == k), None)
            if v:
                self.void_keys.add(v["key"])
                self.final[k] = {"st": "voided", "text": f"作废：{v['msg']}（要接着等就再挂 labmon wait --job {self.name(k)}）"}
                continue
            snap, gone = self._snap(k[0])
            if gone:
                self.final[k] = {"st": "missing", "text": gone}
                continue
            if rows is None and not any(j["id"] == k[1] for j in (snap or {}).get("jobs", [])):
                needed_projs = {x[0] for x in self.keys if x not in self.final}
                rows = DB.query_usage(projects=needed_projs, since_t=time.time() - USAGE_KEEP_S)
            seen_g = self.live_g.get(k, 0)
            st = cur[k] = job_state(snap, k[1], [(h, r) for h, r in rows or () if (r.get("p"), r.get("n")) == k and (r.get("t") or 0) > seen_g - LIVE_SLACK_S])
            gen = (snap or {}).get("generated") or 0
            if st["st"] in ("running", "queued"):
                self.live.add(k)
                if _fresh_live(snap, k[1]):              # 沿用旧数据的（不在内网、探针失败的车道）不推进：快照时刻新、数据却是旧的，会挡掉真在那之后结束的记录
                    self.live_g[k] = max(seen_g, gen)
                self.streak.pop(k, None)
                continue
            if k in self.live and st["st"] in ("done", "failed"):
                self.final[k] = st
                continue
            old = self.streak.get(k)
            seen = old[1] if old and old[0] == st["st"] else set()
            if gen > self.t0 and not (snap or {}).get("lan") and not any(ln.get("stale") for ln in (snap or {}).get("lanes", [])):
                seen = seen | {gen}
            self.streak[k] = (st["st"], seen)
            if len(seen) >= JOB_CONFIRM:
                self.final[k] = st
            else:
                cur[k] = dict(st, text="还在确认（快照里已是这样，等下一轮采集）：" + st["text"])
        return {k: dict(self.final[k], final=True) if k in self.final else dict(cur[k], final=False) for k in self.keys}


class Busy(Exception):
    """同时挂着的长轮询已满（SLOTS）：接口回 503，客户端退避再来。"""


class AccountBusy(Busy):
    """这个账号同时挂着的已有 ACCOUNT_SLOTS 个（#18）：是他自己挂多了，接口回 429，命令行照实报、不退避。"""


_SLOTS = threading.BoundedSemaphore(SLOTS)
_HELD: dict[str, int] = {}                     # 账号 → 此刻挂着几个（只记限了数的普通账号）
_RIDS: dict[str, tuple[float, dict]] = {}      # 请求号 → (回话的时刻, 回话)
_RID_LOCK = threading.Lock()


def _sig(out: Path, w: JobWatch | None) -> tuple:
    """判告警要读的文件的修改时刻：项目快照、全局快照（wake、页面上的改动）、projects.json（归档）、被等的别的项目的快照。变了才再判。"""
    others = sorted({k[0] for k in w.keys if k[0] != w.pid}) if w else []
    return tuple(file_sig(p) for p in [out / "snapshot.json", state_dir() / "snapshot.json", state_dir() / "projects.json"]
                 + [PJ.out_dir(p) / "snapshot.json" for p in others if PJ.ID_RE.fullmatch(p)])


def wait(pid: str, names: list[str] | None = None, watch: dict | None = None, hold: float = 0, extra: dict | None = None,
         rid: str | None = None, overview: Path | None = None, account: str | None = None,
         session: str | None = None, take: bool = False, who: str | None = None, wid: str | None = None,
         stop_ev: threading.Event | None = None) -> dict:
    """POST /api/wait（#162）：判一次，有新告警或等的任务都有结果就回，否则挂着（最多 hold 秒，不超过 HOLD_MAX）等相关文件变了再判。
    回 {new: {key: msg}, jobs: [{name, st, text, final}]（按等的顺序）, watch: JobWatch 的状态（客户端下次带回）, done: 等的任务是不是都有了结果}。
    session：会话标识（client.session_id 的哈希），who：账号名，take：labmon wait --take（_claim：一个项目只让一个会话等，别的会话来抛 Refused(409)），
    wid：普通 wait 的实例标识（同一会话只留一个普通 wait，新接替旧；wait --job 忽略它，#165）；stop_ev：服务端停机事件，置位时立刻抛 Busy（503）释放长轮询（#526）。
    项目没登记抛 projects.Refused(404)；挂着的满了抛 Busy；account（普通账号的名字，管理员不传）同时挂着的已满 ACCOUNT_SLOTS 个抛 AccountBusy。rid 见模块说明。"""
    if stop_ev is not None and stop_ev.is_set():
        raise Busy("看板服务正在重启，请稍后重试")
    now = time.time()
    with _RID_LOCK:
        for r in [r for r, (t, _) in _RIDS.items() if t < now - RID_KEEP_S]:
            del _RIDS[r]
        if rid and rid in _RIDS:
            return _RIDS[rid][1]
        if account and _HELD.get(account, 0) >= ACCOUNT_SLOTS:
            raise AccountBusy(f"你这个账号同时挂着的 labmon wait 已有 {ACCOUNT_SLOTS} 个（上限）：先停掉用不着的会话里的 wait，再挂这一个")
        if account:
            _HELD[account] = _HELD.get(account, 0) + 1
    try:
        PJ.require(pid)
        if not _SLOTS.acquire(blocking=False):
            raise Busy(f"看板上同时挂着的 labmon wait 已有 {SLOTS} 个，稍后再来")
        try:
            r = _wait(pid, names or [], watch, max(0.0, min(float(hold or 0), HOLD_MAX)), extra or {}, overview, session, take, who, wid, stop_ev=stop_ev)
        finally:
            _SLOTS.release()
    finally:
        if account:
            with _RID_LOCK:
                _HELD[account] -= 1
                if not _HELD[account]:
                    del _HELD[account]
    if rid:
        with _RID_LOCK:
            _RIDS[rid] = (time.time(), r)
    return r


def _wait(pid: str, names: list[str], watch: dict | None, hold: float, extra: dict, overview: Path | None,
          session: str | None = None, take: bool = False, who: str | None = None, wid: str | None = None,
          stop_ev: threading.Event | None = None) -> dict:
    with PJ._reg_locked():
        PJ.require(pid)
        cfg = PJ.load_cfg(pid)
        registration = PJ.meta(pid)
    out = PJ.out_dir(pid)
    sf = state_file(out)
    w = JobWatch(cfg, out, names, overview).restore(watch) if names else None
    plain_wid = None if names else wid
    end, sig, last, nap, mine = time.time() + hold, None, 0.0, stop_ev if stop_ev is not None else threading.Event(), False
    while True:
        if stop_ev is not None and stop_ev.is_set():
            raise Busy("看板服务正在重启，请稍后重试")
        now = time.time()
        s = _sig(out, w)
        if s != sig or now - last >= POLL_S or now >= end:
            sig, last = s, now
            st = w.check() if w else {}
            with PJ._reg_locked():
                PJ.require(pid)
                if PJ.meta(pid) != registration:
                    raise PJ.Refused(409, f"项目 {pid} 的登记已变化，请重新运行 labmon wait")
                _claim(pid, sf, session, who, take and not mine, mine, now, plain_wid)    # 别的会话在等、或本会话已被新普通 wait 接替就挡下，不领告警（#142、#165）
                mine = True
                new = wait_check(cfg, out, sf, overview, {**(w.stale if w else {}), **extra})
            if w:
                new = {k: m for k, m in new.items() if k not in w.void_keys}     # 等的任务的 void: 只在任务那段写
            done = bool(st) and all(x["final"] for x in st.values())
            if new or done or now >= end:
                return {"new": new, "jobs": [{"name": w.name(k), **x} for k, x in st.items()] if w else [],
                        "watch": w.state() if w else None, "done": done}
        nap.wait(min(1.0, max(0.0, end - now)))

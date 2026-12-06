"""本机 Colab 启动链命令（#675）：`labmon colab launch` / `keepalive` / `stop`。

把会话以前照 colab.md 手工做的几步固化下来，全部经短 `colab exec`（不用前台长连接附着）：
- launch：把本机这份 labmon_ephemeral 客户端写到远端 /tmp/labmon，脱离 kernel（新会话）拉起 `run|batch|attach`，
  再每 15 秒一次短 exec 核对“进程在、日志里出现上线标记 ONLINE_MARK（看板已回 200）”，没上线就报错、打日志末尾与止损命令；
  只给 `-- 命令` 时只脱离启动（纯内网看板接 `labmon colab relay`）。
- keepalive：每 5 分钟一次短 exec 查远端 labmon 进程在不在（这次 exec 本身就让 kernel 不被判空闲回收），进程退出或看板显示已释放就停；
  每 15 分钟顺带同步一次 CU 余额（ephemeral.PeriodicSync，与 relay 共用，#700）。
- stop：本机 `colab stop`，再走 `ephemeral.sync_colab_usage` 核对活跃数并同步看板。
远端只跑 labmon_ephemeral 里现成的 launch_detached / launch_check，经 colab_relay.exec_remote 同一套 stdin 机制送过去。
不做文件传输、环境安装或代码同步；令牌只放进远端子进程的环境变量，不进命令行、不写盘、不打印。
"""
from __future__ import annotations

import argparse
import base64
import os
import shlex
import sys
import time
import zlib
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from . import caps as CP
from . import client
from . import colab_relay as CR
from . import ephemeral as EP
from . import labmon_agent as LA
from . import labmon_ephemeral as LE
from . import workerctl as W

LAUNCH_SUBS = ("run", "batch", "attach", "worker")
DEFAULT_WAIT_S = 180.0          # 等上线的上限
FIRST_CHECK_S = 5.0             # 启动后第一次核对（首跳心跳在起来后约 1.5 秒内发出）
CHECK_EVERY_S = 15.0            # 之后每次核对的间隔：3 分钟约 12 次短 exec
SPAWN_TIMEOUT_S = 60.0          # 启动那次 exec 要写客户端，给宽些
CHECK_TIMEOUT_S = 30.0
DEFAULT_KEEPALIVE_S = 300.0     # Colab 约 20 分钟判空闲，5 分钟一次足够
MIN_KEEPALIVE_S = 60.0          # 下限：不许高频刷 exec
KEEPALIVE_MAX_FAILS = 3
STOP_TIMEOUT_S = 60.0

Sleep = Callable[[float], None]


def colab_flags(colab_config: Optional[str], server: Optional[str]) -> str:
    """提示里要带的 colab 会话参数（多实例时各写各的），已按 shell 转义。"""
    out = ""
    if colab_config:
        out += " --colab-config " + shlex.quote(colab_config)
    if server:
        out += " -s " + shlex.quote(server)
    return out


def stop_hint(colab_config: Optional[str], server: Optional[str]) -> str:
    return "labmon colab stop" + colab_flags(colab_config, server)


def add_colab_args(ap: argparse.ArgumentParser) -> None:
    """launch / keepalive / stop 共用的 colab 会话参数（与 relay 同名同义）。"""
    ap.add_argument("--colab-bin", default=None, help="指定 google-colab-cli 可执行文件路径（默认按 PATH → ~/.local/bin/colab 查找）")
    ap.add_argument("--colab-config", default=None, help="透传给 `colab --config <PATH>`（多实例状态文件隔离）")
    ap.add_argument("-s", "--session", "--server", dest="server", default=None, help="透传给 `colab exec/stop -s <SESSION>`（多实例会话隔离）")


def launch_parser() -> argparse.ArgumentParser:
    """launch 自己的参数（子命令之前的那段）的唯一定义。"""
    ap = argparse.ArgumentParser(
        prog="labmon colab launch",
        usage="labmon colab launch [选项] {worker,run,batch,attach} <子命令参数> | labmon colab launch [选项] -- <命令>",
        description="经短 colab exec 在远端脱离 kernel 启动并核对心跳上线；worker 走统一 labmon/worker/ 临时 Agent 模式，其余交给远端 labmon_ephemeral.py",
    )
    add_colab_args(ap)
    ap.add_argument("--client", default=None, help="用远端已有的 labmon_ephemeral.py（缺省把本机这份写到远端 {}/）".format(LE.LAUNCH_DIR))
    ap.add_argument("--log", default=None, help="远端启动日志路径（缺省 {}/<host-id>-<时刻>.log，容器本地盘）".format(LE.LAUNCH_DIR))
    ap.add_argument("--cwd", default=None, help="远端工作目录（缺省 kernel 的当前目录）")
    ap.add_argument("--wait", type=float, default=DEFAULT_WAIT_S, help="最多等多少秒确认上线（默认 180）")
    return ap


def split_launch_argv(argv: List[str]) -> Tuple[List[str], Optional[str], List[str]]:
    """launch 自己的参数 | 远端子命令（run/batch/attach，裸启动为 None）| 交给远端的其余参数。
    哪些选项要吃掉下一个值直接从 launch_parser() 读（含 --session、--server 等别名），不另列一份。"""
    valued = {o for act in launch_parser()._actions if act.nargs != 0 for o in act.option_strings}
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            return argv[:i], None, argv[i + 1:]
        if tok in LAUNCH_SUBS:
            return argv[:i], tok, argv[i + 1:]
        i += 2 if tok in valued else 1
    return argv, None, []


def _client_blob() -> str:
    """本机安装的这份 labmon_ephemeral.py（与看板 /api/client/ephemeral.py 发的是同一个文件），压缩后 base64。"""
    return base64.b64encode(zlib.compress(Path(LE.__file__).read_bytes(), 9)).decode("ascii")


def _pure_blob() -> str:
    """本机安装的共用纯模块 labmon/worker/pure.py（batch --jobs 清单解析唯一实现，#706），压缩后 base64。"""
    pure_file = Path(LE.__file__).resolve().parent / "worker" / "pure.py"
    return base64.b64encode(zlib.compress(pure_file.read_bytes(), 9)).decode("ascii")


def _worker_zipapp_blob() -> str:
    """统一 worker/agent 轻量零依赖 zipapp（唯一实现 workerctl.worker_zipapp_bytes，#690 C4 / #739），压缩后 base64。"""
    return base64.b64encode(zlib.compress(W.worker_zipapp_bytes(), 9)).decode("ascii")


def _print_tail(tail: str, log: str) -> None:
    lines = [ln for ln in (tail or "").splitlines() if ln.strip()][-15:]
    if not lines:
        print("[labmon] 远端日志 {} 还是空的".format(log), file=sys.stderr)
        return
    print("[labmon] 远端日志 {} 末尾：".format(log), file=sys.stderr)
    for ln in lines:
        print("    " + ln, file=sys.stderr)


def _subparser_of(ap: argparse.ArgumentParser, name: str) -> Optional[argparse.ArgumentParser]:
    """从含 subparsers 的 ArgumentParser 中取指定子命令解析器（供 _strip_secret_opts 核对可接受缩写）。"""
    for act in getattr(ap, "_actions", ()):
        if isinstance(act, argparse._SubParsersAction):
            sub_p = (act.choices or {}).get(name)
            if isinstance(sub_p, argparse.ArgumentParser):
                return sub_p
    return None


def _strip_secret_opts(
    argv: List[str],
    opts: Tuple[str, ...],
    *,
    parser: Optional[argparse.ArgumentParser] = None,
) -> List[str]:
    """从透传给远端的命令行参数中剥离显式令牌选项（含解析器允许的无歧义前缀缩写与 --opt=val 写法），
    确保明文令牌绝不会出现在远端进程命令行中。"""
    out: List[str] = []
    opt_set = set(opts)
    allow_abbrev = bool(parser is not None and getattr(parser, "allow_abbrev", True))
    all_long_opts: Tuple[str, ...] = ()
    if allow_abbrev and parser is not None:
        all_long_opts = tuple(
            o for act in getattr(parser, "_actions", ())
            for o in getattr(act, "option_strings", ())
            if o.startswith("--")
        )

    def _is_secret_opt(opt_name: str) -> bool:
        if opt_name in opt_set:
            return True
        if allow_abbrev and opt_name.startswith("--") and len(opt_name) > 2:
            matched = [o for o in all_long_opts if o.startswith(opt_name)]
            if len(matched) == 1 and matched[0] in opt_set:
                return True
        return False

    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok == "--":
            out.extend(argv[i:])
            break
        if tok.startswith("--"):
            opt_name, has_eq, _ = tok.partition("=")
            if _is_secret_opt(opt_name):
                i += 1 if has_eq else 2
                continue
        out.append(tok)
        i += 1
    return out


def _remote_env(ns: argparse.Namespace, *, sub: Optional[str] = None) -> Tuple[Optional[Dict[str, str]], Optional[str]]:
    """远端子进程要的 LABMON_TOKEN / LABMON_AGENT_TOKEN / LABMON_URL：
    - worker 子命令若提供 --agent-token 或本机 LABMON_AGENT_TOKEN，仅下发 LABMON_AGENT_TOKEN，不要求额外提供用户 project 令牌（#739）；
    - 令牌一律放进远端子进程环境变量，地址取参数、本机环境或 labmon url 现成拼的推模式入口。"""
    env: Dict[str, str] = {}
    ag_tok = ((getattr(ns, "agent_token", None) or os.environ.get("LABMON_AGENT_TOKEN") or "").strip()) if sub == "worker" else ""
    if ag_tok:
        env["LABMON_AGENT_TOKEN"] = ag_tok
    else:
        tok = ((getattr(ns, "token", None) or os.environ.get("LABMON_TOKEN") or "").strip())
        if not tok:
            hint = "（或为 worker 提供 --agent-token / LABMON_AGENT_TOKEN）" if sub == "worker" else ""
            return None, "本机没有 LABMON_TOKEN（project 令牌）{}，远端没法上报；先在本机 export LABMON_TOKEN 再 launch".format(hint)
        env["LABMON_TOKEN"] = tok
    if not ns.url:
        url = (os.environ.get("LABMON_URL") or "").strip()
        if not url:
            try:
                url = client.url_info(ns.project)["labmon_url"]
            except client.config.ConfigError as e:
                return None, str(e)
        if not url:
            return None, ("看板没有公网或推模式入口，Colab 连不到：纯内网看板改用裸启动 "
                          "`labmon colab launch -- <命令>` 再接 `labmon colab relay --pid … --log …`")
        env["LABMON_URL"] = url
    return env, None


def launch_cli(argv: List[str], *, runner: Optional[CR.Runner] = None, sleep: Sleep = time.sleep) -> int:
    """`labmon colab launch`。退出码：0 已上线（裸启动：已拉起）；2 参数不对；3 远端起不来、没上线或连不上远端。"""
    own, sub, rest = split_launch_argv(list(argv))
    ap = launch_parser()
    a = ap.parse_args(own)
    run = CR._default_runner if runner is None else runner
    bare = sub is None
    if bare and not rest:
        ap.error("要写远端子命令 run / batch / attach 及其参数，或用 -- 接要裸启动的命令")
    ns: Optional[argparse.Namespace] = None
    sub_parser: Optional[argparse.ArgumentParser] = None
    if not bare:
        if sub == "worker":
            sub_parser = LA.build_ephemeral_parser()
            ns = sub_parser.parse_args(rest)                       # 与远端临时 Agent 同一解析器：写错在本机就报，不白占卡
            if ns.par is not None and (ns.par < 1 or ns.par > LE.PAR_MAX):
                ap.error("--par 必须为 1–{} 的正整数".format(LE.PAR_MAX))
        else:
            lep = LE.build_parser()
            sub_parser = _subparser_of(lep, sub) if sub else None
            ns = lep.parse_args([sub, *rest])                      # 与远端同一个解析器：写错在本机就报，不白占卡
            if sub == "run" and not [x for x in ns.cmd if x != "--"]:
                ap.error("run 要在 -- 之后写要执行的命令")
            if sub == "batch":
                if not (ns.jobs or "").strip():
                    ap.error("batch 要写 --jobs <清单文件>")
                if ns.par is not None and (ns.par < 1 or ns.par > LE.PAR_MAX):
                    ap.error("--par 必须为 1–{} 的正整数".format(LE.PAR_MAX))
        if not ns.host_id:
            ap.error("launch 要写 --host-id（核对上线、保活与止损都按它认这台）")
    try:
        exe = EP.find_colab_bin(a.colab_bin)
    except FileNotFoundError as e:
        print("[labmon] {}".format(e), file=sys.stderr)
        return 3
    remote: Dict[str, Any] = {"cwd": a.cwd}
    if ns is None:
        remote.update(argv=rest, log=a.log or "{}/launch-{}.log".format(LE.LAUNCH_DIR, time.strftime("%Y%m%d-%H%M%S")))
    else:
        env, err = _remote_env(ns, sub=sub)
        if err:
            print("[labmon] {}".format(err), file=sys.stderr)
            return 2
        if sub == "worker":
            clean_rest = _strip_secret_opts(rest, ("--agent-token", "--token"), parser=sub_parser)
            secrets_to_hide = [v for v in (env.get("LABMON_AGENT_TOKEN"), env.get("LABMON_TOKEN")) if v]
            if any(s in arg for s in secrets_to_hide for arg in clean_rest):
                print("[labmon] 检测到明文令牌残留在远端参数中，已拒绝启动；请使用 --agent-token / --token 完整选项名或环境变量", file=sys.stderr)
                return 2
            remote.update(
                argv=["ephemeral", *clean_rest],
                env=env,
                log=a.log or "{}/{}-{}.log".format(LE.LAUNCH_DIR, ns.host_id, time.strftime("%Y%m%d-%H%M%S")),
                zipapp_path=a.client or "{}/labmon_colab.pyz".format(LE.LAUNCH_DIR),
                zipapp_z=None if a.client else _worker_zipapp_blob(),
            )
        else:
            clean_rest = _strip_secret_opts(rest, ("--token",), parser=sub_parser)
            tok_secret = env.get("LABMON_TOKEN") or ""
            if tok_secret and any(tok_secret in arg for arg in clean_rest):
                print("[labmon] 检测到明文令牌残留在远端参数中，已拒绝启动；请使用 --token 完整选项名或环境变量 LABMON_TOKEN", file=sys.stderr)
                return 2
            remote.update(argv=[sub, *clean_rest], env=env,
                          log=a.log or "{}/{}-{}.log".format(LE.LAUNCH_DIR, ns.host_id, time.strftime("%Y%m%d-%H%M%S")),
                          client_path=a.client or "{}/labmon_ephemeral.py".format(LE.LAUNCH_DIR),
                          client_z=None if a.client else _client_blob(),
                          pure_z=None if a.client else _pure_blob())
    hint = stop_hint(a.colab_config, a.server)
    kw = dict(colab_config=a.colab_config, server=a.server)
    try:
        started = CR.exec_remote(run, exe, "launch_detached", remote, timeout=SPAWN_TIMEOUT_S, **kw)
    except CR.ProbeError as e:
        print("[labmon] 远端启动没成：{}".format(e), file=sys.stderr)
        print("[labmon] 实例已分配却没人连上会一直计费：查好连接（代理要放行 wss://）再重试；不用了就止损：{}".format(hint), file=sys.stderr)
        return 3
    if started.get("error"):
        print("[labmon] {}".format(started["error"]), file=sys.stderr)
        print("[labmon] 实例还在计费；不用了就止损：{}".format(hint), file=sys.stderr)
        return 3
    pid, st, log = int(started["pid"]), started.get("starttime"), str(started["log"])
    print("[labmon] 已在远端脱离 kernel 启动（PID {}，日志 {}）".format(pid, log))
    flags = colab_flags(a.colab_config, a.server)
    if ns is None:
        print("[labmon] 纯内网看板接着在本机后台跑中继（它每轮的短 exec 同时保活）：labmon colab relay{} --pid {} --log <训练日志> "
              "--project <项目ID> --job <任务ID> --host-id <主机>".format(flags, pid))
        return 0
    check: Dict[str, Any] = {"pid": pid, "starttime": st, "log": log, "inode": None, "offset": 0, "tail": True}
    deadline = time.monotonic() + max(0.0, float(a.wait))
    gap, res, last_err = FIRST_CHECK_S, {}, None
    while True:
        sleep(min(gap, max(0.0, deadline - time.monotonic())))
        gap = CHECK_EVERY_S
        try:
            res = CR.exec_remote(run, exe, "launch_check", check, timeout=CHECK_TIMEOUT_S, **kw)
            last_err = None
            check.update(inode=res.get("inode"), offset=res.get("offset") or 0)
        except CR.ProbeError as e:
            last_err = str(e)
            print("[labmon] 这次核对没连上远端：{}".format(e), file=sys.stderr)
        if last_err is None and res.get("online"):
            break
        if last_err is None and not res.get("alive"):
            print("[labmon] {} 没在看板上线：远端 labmon 进程已退出".format(ns.host_id), file=sys.stderr)
            _print_tail(res.get("tail") or "", log)
            print("[labmon] 改好参数可在同一实例重新 launch；不用了就止损：{}".format(hint), file=sys.stderr)
            return 3
        if time.monotonic() >= deadline:
            print("[labmon] {} 等了 {:g} 秒还没在看板上线".format(ns.host_id, float(a.wait)), file=sys.stderr)
            if last_err:
                print("[labmon] 最后一次核对连不上远端：{}".format(last_err), file=sys.stderr)
            elif res.get("alive"):
                print("[labmon] 远端进程还在跑、会继续重试上报：多半是实例连不到看板（核对 LABMON_URL，见 labmon url {}；"
                      "纯内网看板改用裸启动加 labmon colab relay）。先别重复 launch 同一台".format(ns.project), file=sys.stderr)
            _print_tail(res.get("tail") or "", log)
            print("[labmon] 实例还在计费；不用了就止损：{}".format(hint), file=sys.stderr)
            return 3
    print("[labmon] {} 已在看板上线（远端 PID {}，日志 {}）".format(ns.host_id, pid, log))
    art_dir = getattr(ns, "artifact_dir", None)
    if art_dir:
        print("[labmon] 产物落盘：{}".format(EP.artifact_vol_text(art_dir)))
    EP.sync_colab_usage(colab_bin=exe)              # 顺手刷新个人余额与单实例速率（失败只打提示，不影响已上线）
    jobs = getattr(ns, "job", None) or "<各任务 id>"
    print("[labmon] 接着放后台：")
    print("  保活：labmon colab keepalive{} --pid {} --project {} --host-id {}".format(flags, pid, ns.project, ns.host_id))
    if sub == "worker":
        print("  队列与日志：labmon queue ls --project {} --host {} / labmon queue add {} ...".format(ns.project, ns.host_id, ns.host_id))
    print("  等任务：labmon wait --project {} --job {}".format(ns.project, jobs))
    return 0


def board_host_state(project: Optional[str], host_id: Optional[str]) -> Optional[str]:
    """看板快照里这台临时主机此刻的状态："released" / "online" / "down"；没写项目与主机、查不到或连不上为 None。"""
    if not project or not host_id:
        return None
    try:
        res = client.call("GET", f"/api/project/{project}/status", timeout=15, patience=0)
    except (client.Failed, client.Unreachable):
        return None
    snap = res.get("data") if isinstance(res, dict) else None
    h = next((x for x in (snap or {}).get("hosts") or [] if x.get("id") == host_id and CP.caps_of_entry(x).source == "ephemeral"), None)
    if h is None:
        return None
    return "online" if h.get("ok") else ("released" if h.get("released") else "down")


def keepalive_cli(
    *,
    pid: int,
    project: Optional[str] = None,
    host_id: Optional[str] = None,
    every: float = DEFAULT_KEEPALIVE_S,
    max_fails: int = KEEPALIVE_MAX_FAILS,
    colab_bin: Optional[str] = None,
    colab_config: Optional[str] = None,
    server: Optional[str] = None,
    runner: Optional[CR.Runner] = None,
    sleep: Sleep = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> int:
    """`labmon colab keepalive`。退出码：0 远端进程已退出或看板显示已释放；2 参数不对或一开始就没有这个进程；3 连续连不上远端；130 本机中断。
    核对到进程还在时经 ephemeral.PeriodicSync 每 15 分钟顺带同步一次 CU 余额；同步失败只打提示，不影响保活。"""
    if pid <= 0:
        print("[labmon] --pid 要写远端 labmon 进程的 PID（launch 打出来的那个）", file=sys.stderr)
        return 2
    if max_fails < 1:
        print("[labmon] --max-fails 至少 1", file=sys.stderr)
        return 2
    try:
        exe = EP.find_colab_bin(colab_bin)
    except FileNotFoundError as e:
        print("[labmon] {}".format(e), file=sys.stderr)
        return 3
    run = CR._default_runner if runner is None else runner
    every = max(MIN_KEEPALIVE_S, float(every))
    hint = stop_hint(colab_config, server)
    check: Dict[str, Any] = {"pid": pid, "starttime": None}
    fails, first = 0, True
    syncer = EP.PeriodicSync(exe, clock=clock)
    try:
        while True:
            try:
                res = CR.exec_remote(run, exe, "launch_check", check, timeout=CHECK_TIMEOUT_S, colab_config=colab_config, server=server)
            except CR.ProbeError as e:
                fails += 1
                print("[labmon] 保活没连上远端（连续第 {} 次）：{}".format(fails, e), file=sys.stderr, flush=True)
                if fails >= max_fails:
                    if board_host_state(project, host_id) == "released":
                        print("[labmon] 看板显示 {} 已释放，保活结束".format(host_id), flush=True)
                        return 0
                    print("[labmon] 连续 {} 次连不上远端：实例可能已被回收或连接断了。核对活跃数并止损：{}".format(fails, hint),
                          file=sys.stderr, flush=True)
                    return 3
                sleep(min(every, MIN_KEEPALIVE_S))
                continue
            fails = 0
            if check["starttime"] is None:
                check["starttime"] = res.get("starttime")
            if not res.get("alive"):
                if first:
                    print("[labmon] 远端 PID {} 不在跑（已结束或写错），不用保活".format(pid), file=sys.stderr, flush=True)
                    return 2
                print("[labmon] 远端 labmon 进程（PID {}）已退出，停止保活".format(pid), flush=True)
                return 0
            if first:
                print("[labmon] 保活中：每 {:g} 秒一次短 exec（PID {}），每 {:g} 分钟顺带同步 CU 余额".format(every, pid, syncer.every / 60), flush=True)
                first = False
            syncer.tick()
            sleep(every)
    except KeyboardInterrupt:
        print("[labmon] 已停止保活（远端进程与实例不动）", file=sys.stderr)
        return 130


def stop_cli(*, colab_bin: Optional[str] = None, colab_config: Optional[str] = None, server: Optional[str] = None,
             runner: Optional[CR.Runner] = None) -> int:
    """`labmon colab stop`：本机 colab stop，再核对活跃数并同步看板。退出码：0 已停且同步了；3 colab stop 或同步没成。"""
    try:
        exe = EP.find_colab_bin(colab_bin)
    except FileNotFoundError as e:
        print("[labmon] {}".format(e), file=sys.stderr)
        return 3
    run = CR._default_runner if runner is None else runner
    argv = CR.build_colab_argv(exe, "stop", colab_config=colab_config, server=server)
    try:
        rc, out, err = run(argv, STOP_TIMEOUT_S, None)
    except (OSError, CR.subprocess.SubprocessError) as e:
        rc, out, err = -1, "", str(e)
    if rc == 0:
        print("[labmon] 已执行 colab stop{}".format(colab_flags(colab_config, server)))
    else:
        msg = CR._ANSI_RE.sub("", "\n".join(x for x in (out, err) if x)).strip()[:300]
        print("[labmon] colab stop 返回 {}：{}".format(rc, msg or "无输出"), file=sys.stderr)
    synced = EP.sync_colab_usage(colab_bin=exe, after_stop=True)
    return 0 if rc == 0 and synced == 0 else 3


def add_keepalive_args(ap: argparse.ArgumentParser) -> None:
    add_colab_args(ap)
    ap.add_argument("--pid", type=int, required=True, help="远端 labmon 进程的 PID（launch 打出来的那个）")
    ap.add_argument("--project", default=None, help="项目 id：连不上远端时查看板这台是不是已释放（正常收尾）")
    ap.add_argument("--host-id", default=None, help="临时主机标识（同上）")
    ap.add_argument("--every", type=float, default=DEFAULT_KEEPALIVE_S, help="每隔多少秒一次短 exec（默认 300，下限 60）")
    ap.add_argument("--max-fails", type=int, default=KEEPALIVE_MAX_FAILS, help="连续连不上远端几次后退出（默认 3）")

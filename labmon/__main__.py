"""命令行入口。

会动东西的命令经看板接口由看板服务做（#162，client.py；服务端的做法在 api.py、waits.py）：在哪台电脑上跑都一样，要令牌（labmon login 一次）。
连哪个看板写在 ~/.config/labmon/client.toml（没有时连本机的内网入口），见 docs/api.md。输出与退出码与以前在本机做的一样；
连不上看板服务退出码 2，看板拒绝（没登录、令牌没这个权限、配置不对）退出码 3。

    labmon login [--name 名字] [--admin]                   输口令换一个令牌存进 client.token（--admin：1 小时的 admin 令牌，存 admin.token）
    labmon url [项目 id] [--json]                           看板链接（每个入口一行；服务端配置了推模式边缘入口时自动输出 Colab LABMON_URL）
    labmon report "现象" --evidence "证据" [--kind bug|friction|idea] [--project ID] [--host ID] [--at 时刻]  把 labmon 问题报给看板；管理员可用 triage 标定处置回执
    labmon notify send "消息" [--project ID] [--title 标题] [-c monitor.toml]      实验会话主动向用户发手机推送（受白名单、时段、中国节假日与限流约束）
    labmon update                                           换成看板在跑的同一版本（看板发的客户端装的才用；#167）
    labmon collect -c monitor.toml                          让看板立即采集这个项目一次，打出结果与链接
    labmon status  [项目 id] [-c monitor.toml] [--json]     项目现状（各主机与卡、车道、运行中、排队的预计开始、失败、计划项、告警；只读）
    labmon disk    [项目 id | --me] [-c monitor.toml] [--json] 磁盘用量：查项目存储，或 --me（及无 monitor.toml 时）查本人共享盘汇总与总盘余量（只读）
    labmon records [项目 id] [--host H] [--cat C] [-q 词] [-n 30] [--json]   项目的记录（拉起、掉线、续租、失败、临时指令……；只读）
    labmon check   -c monitor.toml [--probe]                 看板校验配置并输出紧凑摘要（--probe 打印完整探针规格 JSON）；末尾列出同步状态与待拉回消息
    labmon wait    -c monitor.toml                          等告警：每轮先与看板上的配置同步，再问看板（长轮询），出现新告警（含借到卡等全局消息）或采集停了即退出（退出码 1）
    labmon wait    -c monitor.toml --job 任务 [--job 项目/任务 …]   同时等这些任务跑完（问看板）：都有结果时退出，全成功 0、其余 4；告警照常退出 1；超过 5 个任务时打汇总并仅列变动/异常项；
                                                            连不上看板不退出、连回来报 server_back；连着 1 小时连不上才以 server_unreachable 告警退出（1）
                                                            一个项目只让一个会话等：已有别的会话在等时拒绝（退出码 3）；--take 改由本会话等（那边下一轮退出）
    labmon host list [--project <id>] | return <id> [--at 时间 | --now] | restore <id>  用户级主机清单：查看（可按项目可用算力范围过滤）、标记已归还（借来的：跑完就还）、恢复在用（借来的：撤销跑完就还）；改的要 admin 令牌
    labmon host add <id> --ssh user@host [--port 22] [--platform other|none] [--label 名称] [--until 到期] [--data-root 目录] [--disk-warn 20] [--disk-stop 10] [--disk-quota N]
    labmon host edit|test|rm|key <id> [...]                 外部主机双入口：增删改查、连通测试与专用公钥查看/轮换（零私钥上传）
    labmon borrow [<组内服务器> [--until "明天 18:30"] [--for a1,b] [--away]]   借来给自己的项目跑（见 borrow.py；--away 对方说好约定前不用；要 admin 令牌）；不给参数列出在借的
    labmon borrow <自用主机> --until … [--from 名字]             换给自己借来的：记下约定还的时间（--until none 去掉）
    labmon worker start|stop|status <id|pool[:<池id>]> | add|rm <id|pool[:<池id>]> ROOT JOBS [--gpus 0] [--project P] [--stop term] [--par N] | limit <id> tag=N
    labmon worker clean <主机|pool[:<池id>]> [--project P] [--cache] [--scratch] [--dry-run] [--yes]   仅清理本地自管缓存与已结束临时目录（默认预览，绝不动 projects/ 产物）
    labmon worker fit <id> 任务名… [--project P]               开并行车道前：放不放得下（与真放行同一份准入）、卡吃不满是不是 CPU 受限
    labmon worker fit <id|pool[:<池id>]> ROOT JOBS --list --project P  一条清单还会跑的行此刻能在共用 worker 目录（或该共有池）的几台上再开几条车道
                                                            服务器端队列执行器（见 workerctl.py；start、stop、limit 要 admin 令牌）
    labmon queue ls --project P [--host H] [--jobs J] [--root R] [--json]  查看已登记队列及任务行状态（只读）
    labmon queue add <host|pool> <jobs> --project P (--line "..." ... | --stdin) [--root R] [--before job]  受控原子追加任务行（强语法/重名/成环校验）
    labmon queue rm <host|pool> <jobs> --project P --job name [--job name2 ...] [--cascade-after] [--dry-run] [--root R]  受控原子移除未跑/失败任务行并清理残留状态标记（禁删运行中）
    labmon queue move --project P --from <host|pool>:<jobs> --to <host|pool>:<jobs> --job name [...] [--from-root R] [--to-root R] [--before job]  同项目跨清单安全挪行或同清单内原子重排（省 --before 置尾）
    labmon queue par <host|pool> <jobs> <N> [--project P] [--root R] [--json]  原子调整已登记清单头部并行数（# labmon: par=N，含窗口死锁校验）
    labmon queue new <host|pool> <jobs> [--env-from <existing_queue>] [--par N] [--root R] [--project P] [--stop boundary|term] [--json]  受控新建清单与配套 .env 并自动完成 worker add 登记
    labmon queue kill <host|pool> <job> [--project P] [--requeue] [--root R] [--json]  受控终止单个运行中任务（进程组优雅 SIGTERM→SIGKILL，默认写 .failed；--requeue 作废重排）
    labmon queue retry <host|pool> <jobs> --project P (--job name [...] [--force] | --all-failed) [--root R] [--json]  受控重跑失败或待核验任务（锁内校验无环、删 .failed/.verify/.rc 并唤醒休眠清单；--force 收回共享清单里所在主机失联的认领行）
    labmon pause|resume|focus|unfocus <项目> [--host id] [--until 11-10|+3h] [--now]  临时指令（项目的不带 --host 记在主机清单、所有主机生效；--now 只用于 pause）
    labmon drain|undrain <主机> [--until …]                  这台主机不再放行新任务（要 admin 令牌）
    labmon project init <主机|pool|pool:<id>> [项目名]      按共享盘/算力池/独立机目录规范建目录（给了项目名连项目目录一起建），列出可共用的环境与数据集
    labmon project push|pull [-c monitor.toml]               把项目目录里的配置推到看板上（第一次推就是登记）/ 拉回看板上的（页面上改的；见 projsync.py）
    labmon project push --admin [-c monitor.toml]            改了 [[hosts]]、[[queues]] 时：用 labmon login --admin 建的管理员令牌推
    labmon project archive|restore <项目 id>                 项目做完了收起（要求暂时没实验；移除登记、撤权重与指令、看板不再采集，不删数据）/ 加回（见 projects.py）
    labmon colab launch|keepalive|stop|sync|cleanup|relay [...]  个人 Colab 自助命令：脱离启动并核对上线、短 exec 会话/连接保活、停实例收尾（colab_launch.py）、
                                                             同步 CU 摘要、清理已结束记录、纯内网本机侧中继上报（colab_relay.py）

只在看板服务那台机器上用的（管的是那台机器上的状态与秘密，不经接口）：

    labmon serve   [--port P] [--public-port Q]             看板服务：按登记的项目定时采集 + HTTP，要登录（见 serve.py；Q 是给隧道接的公网入口）
    labmon service install|status|restart|stop              用 launchd（macOS）或 systemd 用户单元（Linux）托管 serve（见 service.py）
    labmon render  -c monitor.toml [--out DIR]              只用上次的 snapshot.json 重新渲染页面（改页面时用）
    labmon user person <人员名> | add <账号> --person <人员名> [--admin] | reset <登录名> | remove <登录名> | list | token <登录名> --scope S --out 文件   看板账号（见 users.py；在看板这台机器上直接改，
                                                            只认服务的账号本人；加人与重置打出设置码，令牌只写进文件。别的账号操作在页面「人员与账号」）
    labmon fleet [status [id]] | probe <id>                  组内服务器（只读监控，见 fleet.py）：各台现状；立即探一台并列出 GPU 进程与归类
    labmon fleet boot [id] | import <id> <Json 文件>         组内服务器的开机参数：查看；导入网页作业详情里复制的 Json 文件
    labmon secret set|rm platform [--user 账号]               平台密码：在看板服务这台机器上放一次（macOS 钥匙串，Linux 600 权限的文件；输入不回显，见 platform.py）
    labmon notify test [--user 账号] [文字]                  测试看板服务主机上指定账号（缺省为唯一管理员）的个人推送配置（Bark 或 ntfy，见 service.py）
    labmon hostcheck                                        看板服务跑在 WSL 里时：体检所在的 Windows 机（待装更新、待重启、开机时长、内存、隧道；见 hostcheck.py）
    labmon server maint [30m | 2h | 18:30 | 明天 9:00 | off]  看板服务的计划维护：期间 TX 的看门狗与体检不推提醒（最长 1 天；不给参数看现在；见 maint.py）
    labmon server lease [--take | --release]                服务租约：这台看板服务是主还是备用；强制拿到（租约文件写坏了时）；释放（见 lease.py）
    labmon server restore <备份> [--port P] [--public-port Q]   从冷备恢复成这台的看板服务（原来的状态挪到旁边，见 backup.py）
    labmon backup make [--out 文件] | pull --to 看板地址 [--ca 证书] | schedule --to … [--ca …] | list   冷备：在看板这台打包；笔记本经 API 取、留 14 份、每天定时取
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import re
import sys
import time
import unicodedata
import uuid
from pathlib import Path
from urllib.parse import quote, urlencode

from . import backup as BK
from . import client, dist
from . import collect as C
from . import fleet as F
from . import fleetops as FO
from . import fleetview as FV
from . import lease
from . import maint as MT
from . import projects as PJ
from . import projsync as PS
from . import service as S
from . import users as U
from .api import OVR, WORKER_ACTS, borrow_text
from .config import PORT, ConfigError, brief, check_future, fmt_time, parse_time, stale_limit
from .platform import PlatformError
from .serve import serve
from .state import load_json, write_atomic
from .worker.pure import PAR_MAX
from .waits import JOB_BAD_RC, HOLD_MAX

GAP = 0              # wait：一轮问下来没有消息时隔多久再问（长轮询已在看板那边等过，0；测试改它的 sleep 推进场景）


def _summary(snap: dict, where: str) -> None:
    hosts = "，".join(f"{h['label']}{'正常' if h['ok'] else '失败：' + str(h['error'])}" for h in snap["hosts"])
    print(f"[labmon] {fmt_time(snap['generated'])} {hosts}；告警 {len(snap['alerts'])} 条；页面 {where}", flush=True)
    for a in snap["alerts"]:
        print("  告警：" + a["msg"], flush=True)


def _call(method: str, path: str, body=None, **kw) -> dict | int:
    """一次性命令的一个请求：成了回 JSON；看板拒绝打原因回 3，连不上回 2（调用方原样返回这个退出码）。"""
    try:
        return client.call(method, path, body, **kw)
    except client.Failed as e:
        print(f"[labmon] {e.msg}" + (f"；{client.ADMIN_HINT}" if kw.get("admin") and e.code == 403 else ""), file=sys.stderr)
        return 3
    except client.Unreachable as e:
        print(f"[labmon] {e}", file=sys.stderr)
        return 2


def _disp_width(s: str) -> int:
    """计算终端等宽显示宽度（全角/宽字符按 2 计）。"""
    return sum(2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1 for ch in s)


def _pad_cell(s: str, width: int) -> str:
    pad = max(0, width - _disp_width(s))
    return s + (" " * pad)


def _tags_text(tags) -> str:
    if not isinstance(tags, list):
        return "-"
    parts = [str(t.get("text") or "").strip() for t in tags if isinstance(t, dict) and t.get("text")]
    return " · ".join(parts) if parts else "-"


def _render_host_table(rows: list[tuple[str, str, str, str]]) -> list[str]:
    """统一单表渲染：算力 | 状态 | 卡 | 标签（#690 U9 / S4）。"""
    headers = ("算力", "状态", "卡", "标签")
    widths = [_disp_width(h) for h in headers]
    for r in rows:
        for i, cell in enumerate(r):
            widths[i] = max(widths[i], _disp_width(cell))
    fmt = lambda cols: "  " + " | ".join(
        _pad_cell(cols[i], widths[i]) if i < len(cols) - 1 else cols[i]
        for i in range(len(cols))
    ).rstrip()
    sep = "  " + "-+-".join("-" * w for w in widths)
    out = [fmt(headers), sep]
    out.extend(fmt(r) for r in rows)
    return out


def cmd_host(argv: list[str]) -> int:
    """用户级主机清单与外部主机管理：
    - list / return / restore（查看、标记已归还与恢复在用）；
    - add / edit / test / rm / key（外部主机双入口，走 /api/hosts/external*，零私钥上传）。"""
    sub = argv[0] if argv and not argv[0].startswith("-") else "list"
    rest = argv[1:] if argv and not argv[0].startswith("-") else argv
    if sub == "list":
        ap = argparse.ArgumentParser(prog="labmon host list", description="查看可用算力统一单表（含固定/个人/借用/独立主机、共有算力池与在线临时实例）")
        ap.add_argument("-p", "--project", help="按项目可用算力范围过滤可用主机、共有算力池、借用机与在线临时实例")
        a = ap.parse_args(rest)
        path = f"/api/hosts?project={quote(a.project, safe='')}" if a.project else "/api/hosts"
        r = _call("GET", path)
        if isinstance(r, int):
            return r
        pools_list = r.get("pools") or []
        hosts_list = r.get("hosts") or []
        eph_list = r.get("ephemeral_hosts") or []
        if r.get("missing") and not eph_list:
            print(f"[labmon] 没有用户级主机清单 {r['missing']}")
            return 1
        cs = r.get("compute_scope") if a.project else None
        if isinstance(cs, dict):
            mode_s = "指定范围" if cs.get("restricted") else "不限"
            print(f"[labmon] 项目 {a.project} 可用算力范围（{mode_s}）：主机 {len(hosts_list)} 台，共有算力池 {len(pools_list)} 个"
                  + (f"，含借用机 {len(cs.get('borrowed_hosts') or [])} 台" if cs.get("borrowed_hosts") else "")
                  + (f"，在线临时实例 {len(eph_list)} 台" if eph_list else ""))
            if cs.get("stale"):
                print(f"[labmon] 注意：已自动忽略失效项 {'、'.join(cs['stale'])}（可在看板项目「管理 → 主机与队列 → 可用算力」清理）")
        table_rows: list[tuple[str, str, str, str]] = []
        for p in pools_list:
            act_hs = "、".join(p.get("active_hosts") or [])
            st_p = p.get("state_text") or (f"{len(p.get('active_hosts') or [])} 台在用" if act_hs else "暂无在用主机")
            if act_hs:
                st_p = f"{st_p}（{act_hs}）"
            p_tags = _tags_text(p.get("tags"))
            if p_tags == "-":
                p_tags = "共有池·独占" if p.get("exclusive", True) else "共有池·开放"
            if p.get("label") and p["label"] != p.get("id"):
                p_tags = f"{p_tags} · {p['label']}"
            table_rows.append((str(p["host_id"]), st_p, str(p.get("gpus_text") or "-"), p_tags))
        for h in hosts_list:
            st_parts = [str(h.get("state_text") or (f"已归还 {h['returned']}" if h.get("returned") else "在用"))]
            if not h.get("returned"):
                bt = borrow_text(h.get("borrow"))
                if bt:
                    st_parts.append(bt)
                if h.get("lease_end"):
                    st_parts.append(f"租期到 {fmt_time(h['lease_end'])}")
            table_rows.append((
                str(h["id"]),
                " · ".join(st_parts),
                str(h.get("gpus_text") or "-"),
                _tags_text(h.get("tags")),
            ))
        for e in eph_list:
            st_e = [str(e.get("state_text") or "在线")]
            if e.get("project"):
                st_e.append(f"项目 {e['project']}")
            if e.get("ttl_end"):
                st_e.append(f"24h线 {fmt_time(e['ttl_end'])}")
            table_rows.append((
                str(e["id"]),
                " · ".join(st_e),
                str(e.get("gpus_text") or e.get("spec") or "-"),
                _tags_text(e.get("tags")),
            ))
        if table_rows:
            for ln in _render_host_table(table_rows):
                print(ln)
        elif not a.project:
            print("[labmon] 当前账号暂无可用主机或共有算力池：请联系管理员分配主机或加入共有算力池，也可通过 labmon host add 接入个人主机或使用 Colab 临时实例。")
        groups: dict = {}                   # 共用 worker 目录的在用主机按目录分组（#35 A；旧看板没有 home_with 时不打）
        for h in hosts_list:
            if h.get("home_with") and not h.get("returned"):
                groups.setdefault(h.get("worker_home"), {str(h["id"])}).update(h["home_with"])
        for home, ids in groups.items():
            order = [str(h["id"]) for h in hosts_list if str(h["id"]) in ids]
            print(f"  共用 worker 目录 {home}（同一块共享盘，放在这块盘上的文件各台都读得到）：{'、'.join(order)}")
        for p in pools_list:
            u_root = p.get("user_root")
            d_root = p.get("data_root")
            if u_root:
                print(f"  {p['host_id']} 你的项目目录：{u_root}（共享盘同池各机互通；上传代码可经池内任一在线主机或入口机 SSH 写入，计算任务请提交到 {p['host_id']}）")
            elif d_root:
                print(f"  {p['host_id']} 共享盘目录：{str(d_root).rstrip('/')}/projects/（共享盘同池各机互通；上传代码可经池内任一在线主机或入口机 SSH 写入，计算任务请提交到 {p['host_id']}）")
        if a.project and not hosts_list and not pools_list and not eph_list:
            print(f"[labmon] 项目 {a.project} 当前范围内暂无可用主机或算力池：请前往看板项目「管理 → 主机与队列 → 可用算力」开启")
        return 0
    if sub in ("return", "restore"):
        ap = argparse.ArgumentParser(prog=f"labmon host {sub}")
        ap.add_argument("id", help="主机 id")
        if sub == "return":
            ap.add_argument("--at", help="归还时间（缺省现在）：2026-11-04 18:40、11-04 18:40、18:40、明天 9:00")
            ap.add_argument("--now", action="store_true", help="借来的组内服务器：正在跑的按各自的停法停下，不等跑完")
        a = ap.parse_args(rest)
        at = None
        if sub == "return" and a.at:
            at = parse_time(a.at, rel=True)
            if at is None:
                print(f"[labmon] 看不懂归还时间：{a.at}（用 2026-11-04 18:40、11-04 18:40、18:40 或 明天 9:00）", file=sys.stderr)
                return 3
        return client.run("POST", f"/api/host/{sub}", {"id": a.id, "at": at, "now": bool(getattr(a, "now", False))}, admin=True, ap=ap)
    if sub in ("add", "edit"):
        ap = argparse.ArgumentParser(prog=f"labmon host {sub}", description="新增或修改外部主机（支持入站 SSH 零私钥上传或出站 HTTPS Agent）")
        ap.add_argument("id", help="主机 id（小写字母/数字/-/_，如 ext-4090）")
        ap.add_argument("--transport", choices=["ssh", "agent"], help="接入方式：ssh（入站 SSH，缺省）或 agent（出站 HTTPS，免开入站 SSH）")
        ap.add_argument("--ssh", help="SSH 地址，如 user@203.0.113.10（transport=agent 时不填；管理员留空表示看板本机）")
        ap.add_argument("--port", type=int, help="SSH 端口（缺省 22）")
        ap.add_argument("--label", help="页面显示名称")
        ap.add_argument("--platform", dest="platform_kind", choices=["other", "none"], help="平台分类：other（外租平台）或 none（自有机器）")
        ap.add_argument("--key-mode", dest="ssh_key", choices=["managed", "system"], help="密钥模式：managed（看板专用密钥，缺省）或 system（仅管理员）")
        ap.add_argument("--owner", help="归属看板账号（仅管理员可代指；留空表示公共固定主机）")
        ap.add_argument("--users", help="共享/授权使用的账号列表，逗号分隔（传空串 \"\" 清空共享；个人独立机与公共固定机均适用）")
        if sub == "edit":
            ap.add_argument("--stop-revoked", dest="stop_revoked", action="store_true",
                            help="撤回共享时，同时受控终止被撤回账号在本机正在运行的任务（缺省温和收尾，在跑任务自然跑完）")
        ap.add_argument("--until", dest="lease_until", help="到期时间（外租平台提醒用，空串清除）")
        ap.add_argument("--data-root", dest="data_root", help="独立工作根目录（缺省 ~/.local/share/labmon/work）")
        ap.add_argument("--python", help="远端 python 路径（缺省 python3）")
        ap.add_argument("--disk-warn", dest="disk_warn_gb", type=float, help="磁盘低水位预警线 GiB（缺省 20）")
        ap.add_argument("--disk-stop", dest="disk_stop_gb", type=float, help="磁盘准入停止线 GiB（缺省 10，0 关闭）")
        ap.add_argument("--disk-quota", dest="disk_quota_gb", type=float, help="工作目录软配额 GiB")
        ap.add_argument("--cpu-quota", dest="cpu_quota", type=float, help="允许占用的 CPU 核数上限")
        ap.add_argument("--mem-quota", dest="mem_quota_gb", type=float, help="允许占用的内存上限 GiB（防卡顿）")
        ap.add_argument("--vram-quota", dest="vram_quota_gb", type=float, help="单卡显存上限 GiB（防卡顿）")
        ap.add_argument("--mps-vram", dest="mps_vram_gb", type=float, help="Apple Silicon 统一内存显存上限 GiB")
        ap.add_argument("--allow-shared-gpu", dest="allow_shared_gpu", action=argparse.BooleanOptionalAction, default=None,
                        help="检测到宿主机等外部活跃占卡时，允许按剩余显存共享放行而非默认整卡暂停（可用 --no-allow-shared-gpu 关闭）")
        ap.add_argument("--allow-outside-root", dest="allow_outside_root", action=argparse.BooleanOptionalAction, default=None,
                        help="允许在工作目录 <data_root>/projects/ 之外原地运行项目，queue new 自动将状态与日志外置到 data_root/runs/（可用 --no-allow-outside-root 关闭）")
        ap.add_argument("--admin", action="store_true", help="使用管理员令牌（管理员操作或内网管理他人/本机外部主机时使用）")
        a = ap.parse_args(rest)
        body: dict = {}
        if sub == "add":
            body["id"] = a.id
            if a.transport:
                body["transport"] = a.transport
            if a.ssh is not None:
                body["ssh"] = a.ssh
            elif a.transport != "agent" and not a.admin:
                ap.error("labmon host add 需要 --ssh user@host 或 --transport agent")
        else:
            if a.transport is not None:
                body["transport"] = a.transport
            if a.ssh is not None:
                body["ssh"] = a.ssh
        for k in ("port", "label", "platform_kind", "ssh_key", "owner", "users", "lease_until", "data_root", "python",
                  "disk_warn_gb", "disk_stop_gb", "disk_quota_gb", "cpu_quota", "mem_quota_gb", "vram_quota_gb",
                  "mps_vram_gb", "allow_shared_gpu", "allow_outside_root"):
            v = getattr(a, k)
            if v is not None:
                body[k] = v
        if sub == "edit" and getattr(a, "stop_revoked", False):
            body["force_stop_revoked"] = True
        path = "/api/hosts/external" if sub == "add" else f"/api/hosts/external/{quote(a.id, safe='')}"
        r = _call("POST" if sub == "add" else "PATCH", path, body, admin=a.admin)
        if isinstance(r, int):
            return r
        print(f"[labmon] {r.get('msg') or '已保存'}")
        rev = r.get("revoked_summary")
        if isinstance(rev, dict) and rev.get("revoked"):
            print(f"  已撤回共享：{', '.join(rev['revoked'])}（模式：{'同时强停在跑任务' if rev.get('mode') == 'force_stop' else '温和收尾'}）")
            if rev.get("stopped_count"):
                print(f"  已发受控终止：{rev['stopped_count']} 个在跑任务")
            if rev.get("stop_failed_count"):
                print(f"  终止失败：{rev['stop_failed_count']} 个在跑任务（可能主机离线或 worker 未运行）")
            if rev.get("graceful_running_count"):
                print(f"  温和收尾中：{rev['graceful_running_count']} 个在跑任务将自然跑完，不再放行新任务")
        if r.get("pubkey"):
            print(f"  公钥指纹：{r.get('fingerprint') or '-'}")
            print(f"  专用公钥：{r['pubkey']}")
            print(f"  目标机一行授权命令：\n    {r.get('auth_cmd')}")
        if r.get("agent_token"):
            print(f"  一次性 Agent 主机令牌（仅显示这一次，请妥善保存）：\n    {r['agent_token']}")
        if isinstance(r.get("agent_guide"), dict):
            g = r["agent_guide"]
            if g.get("install_cmd"):
                print(f"  目标机常驻安装命令（macOS / Linux）：\n    {g['install_cmd']}")
            if g.get("win_install_cmd"):
                print(f"  目标机常驻安装命令（Windows PowerShell）：\n    {g['win_install_cmd']}")
        return 0
    if sub == "token":
        ap = argparse.ArgumentParser(prog="labmon host token", description="查看或轮换出站 Agent 主机的专用受限令牌")
        ap.add_argument("id", help="Agent 主机 id")
        ap.add_argument("--rotate", action="store_true", help="轮换生成新 Agent 令牌（旧令牌立即失效）")
        ap.add_argument("--admin", action="store_true", help="使用管理员令牌")
        a = ap.parse_args(rest)
        r = _call("POST", f"/api/hosts/external/{quote(a.id, safe='')}/token", {"rotate": a.rotate}, admin=a.admin)
        if isinstance(r, int):
            return r
        print(f"[labmon] {r.get('msg') or 'Agent 令牌'}")
        if r.get("agent_token"):
            print(f"  一次性 Agent 主机令牌（仅显示这一次）：\n    {r['agent_token']}")
        elif isinstance(r.get("token_info"), dict):
            print(f"  当前令牌前缀：{r['token_info'].get('prefix') or '-'}…（明文不落盘，如需重新获取请加 --rotate）")
        if isinstance(r.get("agent_guide"), dict):
            g = r["agent_guide"]
            if g.get("install_cmd"):
                print(f"  目标机常驻安装命令（macOS / Linux）：\n    {g['install_cmd']}")
            if g.get("win_install_cmd"):
                print(f"  目标机常驻安装命令（Windows PowerShell）：\n    {g['win_install_cmd']}")
        return 0
    if sub == "test":
        ap = argparse.ArgumentParser(prog="labmon host test", description="单次测试外部主机 SSH 连通性、GPU、Python 与工作目录")
        ap.add_argument("id", help="外部主机 id")
        ap.add_argument("--admin", action="store_true", help="使用管理员令牌")
        a = ap.parse_args(rest)
        r = _call("POST", f"/api/hosts/external/{quote(a.id, safe='')}/test", {}, admin=a.admin, timeout=30)
        if isinstance(r, int):
            return r
        if r.get("ok"):
            print(f"[labmon] {r.get('msg') or '连通正常'}")
            return 0
        print(f"[labmon] 连通测试失败：{r.get('error') or '未知错误'}", file=sys.stderr)
        if r.get("hint"):
            print(f"  建议：{r['hint']}", file=sys.stderr)
        return 1
    if sub == "key":
        ap = argparse.ArgumentParser(prog="labmon host key", description="查看或轮换外部主机专用 Ed25519 公钥（零私钥上传）")
        ap.add_argument("id", help="外部主机 id")
        ap.add_argument("--rotate", action="store_true", help="轮换生成新密钥对（旧连接将被断开，需重新授权公钥）")
        ap.add_argument("--admin", action="store_true", help="使用管理员令牌")
        a = ap.parse_args(rest)
        r = _call("POST", f"/api/hosts/external/{quote(a.id, safe='')}/key", {"rotate": a.rotate}, admin=a.admin)
        if isinstance(r, int):
            return r
        print(f"[labmon] {r.get('msg') or '专用公钥'}")
        print(f"  公钥指纹：{r.get('fingerprint') or '-'}")
        print(f"  专用公钥：{r.get('pubkey')}")
        print(f"  目标机一行授权命令：\n    {r.get('auth_cmd')}")
        return 0
    if sub == "rm":
        ap = argparse.ArgumentParser(prog="labmon host rm", description="删除外部主机并销毁看板专用私钥")
        ap.add_argument("id", help="外部主机 id")
        ap.add_argument("--force", action="store_true", help="强制删除（即使仍有在跑或排队任务）")
        ap.add_argument("--admin", action="store_true", help="使用管理员令牌")
        a = ap.parse_args(rest)
        r = _call("DELETE", f"/api/hosts/external/{quote(a.id, safe='')}", {"force": a.force}, admin=a.admin)
        if isinstance(r, int):
            return r
        print(f"[labmon] {r.get('msg') or '已删除'}")
        return 0
    print("用法：labmon host list | return <id> [--at 时间 | --now] | restore <id> | add|edit|test|key|rm <id> ...", file=sys.stderr)
    return 2


def cmd_borrow(argv: list[str]) -> int:
    """借来用：组内服务器（直接借，拉起 worker）或换给自己的自用主机（只记约定时间），经 POST /api/borrow（api.borrow，要 admin 令牌）；不给参数列出在借的。"""
    ap = argparse.ArgumentParser(prog="labmon borrow")
    ap.add_argument("id", nargs="?", help="组内服务器 id（如 27-15152），或换给自己借来的自用主机 id")
    ap.add_argument("--until", help="约定还的时间，精确到分：11-08 18:30、明天 9:00、21:30（今天）、+90m、+6h、+2d；none 去掉（缺省不约定，只按对方租期到期前 1 小时截止）")
    ap.add_argument("--for", dest="projects", help="只给这些项目用（逗号分隔，缺省自己的项目都能用）")
    ap.add_argument("--from", dest="holder", help="换给自己借来的：原使用人")
    ap.add_argument("--away", action="store_true", help="对方说好约定时间前不用：不给对方留余量（要有 --until；改约定时不写就去掉）")
    a = ap.parse_args(argv)
    if not a.id:
        r = _call("GET", "/api/hosts")
        if isinstance(r, int):
            return r
        rows = [h for h in r["hosts"] if h.get("borrow") and not h.get("returned")]
        for h in rows:
            print(f"  {h['id']:<10} {h.get('ssh')}:{h.get('port')}  {borrow_text(h['borrow'])}")
        print(f"[labmon] 在借 {len(rows)} 台" if rows else "[labmon] 没有在借的主机")
        return 0
    until = None if (a.until or "").lower() == "none" else parse_until(a.until)
    return client.run("POST", "/api/borrow", {"id": a.id, "until": until, "for": a.projects, "from": a.holder, "away": a.away}, admin=True, ap=ap)



def cmd_user(argv: list[str]) -> int:
    """labmon user：看板账号（#160，users.py）。在看板服务这台机器上直接改 users.json，只认服务的账号本人（users.local_ok）：
    建第一个管理员、忘了口令时重置、给脚本建令牌。别的账号操作（加人、改角色、吊销）在页面「人员与账号」。"""
    ap = argparse.ArgumentParser(prog="labmon user", description="看板账号：在看板服务这台机器上直接改，只认服务的账号本人")
    sub = ap.add_subparsers(dest="act", required=True)
    p = sub.add_parser("add", help="加账号，打出设置码（24 小时有效）：打开看板登录页「用设置码激活」设口令")
    p.add_argument("name")
    p.add_argument("--admin", action="store_true", help="管理员（还没有管理员时第一个账号必须是）")
    p.add_argument("--person", required=True, help="已登记的组内人员")
    p.add_argument("--ssh-setup", action="store_true", help="尚未配好本机 SSH，需要管理员私下发固定私钥并协助配通（缺省为不要，即已配好）")
    p = sub.add_parser("person", help="在本机先登记组内人员，服务器设置可稍后填写")
    p.add_argument("name")
    p = sub.add_parser("bind", help="给未关联的存量账号补关联已登记的组内人员")
    p.add_argument("name")
    p.add_argument("person")
    p = sub.add_parser("reset", help="重置口令（忘了口令时用），打出新的设置码；这人已登录的浏览器都要重新登录，令牌一并吊销")
    p.add_argument("name")
    p.add_argument("--keep-tokens", action="store_true", help="令牌留着（只是忘了口令、令牌没泄露时：部署令牌与实验会话照常用）")
    p = sub.add_parser("remove", help="删账号：连同它的会话与令牌（最后一个管理员删不掉）")
    p.add_argument("name")
    p = sub.add_parser("public-ops", help="设置管理员公网平台操作")
    p.add_argument("name")
    p.add_argument("mode", choices=("on", "off"))
    p = sub.add_parser("ssh-setup", help="设置账号是否需要配本机 SSH（on=要/需配固定私钥，off=不要/已配好）")
    p.add_argument("name")
    p.add_argument("mode", choices=("on", "off"))
    sub.add_parser("list", help="列出账号")
    p = sub.add_parser("token", help="给这人建一个令牌：原文只写进 --out 文件（权限 600），不打到终端")
    p.add_argument("name")
    p.add_argument("--scope", required=True, help="作用域，逗号分隔：" + "、".join(f"{k}（{v}）" for k, v in U.SCOPES.items()) + "；admin 1 小时过期")
    p.add_argument("--name", dest="label", default="命令行", help="令牌的名称（「我的账号」里看得到，缺省“命令行”）")
    p.add_argument("--out", required=True, help="写到哪个文件（如部署脚本读的 ~/.config/labmon/deploy.token）")
    a = ap.parse_args(argv)
    try:
        U.local_ok()
        if a.act == "person":
            from . import fleetboot
            fleetboot.set_person(a.name, create=True, roster_only=True)
            print(f"[labmon] 已登记组内人员 {a.name}")
        elif a.act == "bind":
            print(f"[labmon] {U.bind_person(a.name, a.person, '本机命令行')}")
        elif a.act in ("add", "reset"):
            code = U.add(a.name, "admin" if a.admin else "user", "本机命令行", person=a.person, ssh_setup=bool(a.ssh_setup)) if a.act == "add" else U.reset(a.name, "本机命令行", self_ok=True, keep_tokens=a.keep_tokens)
            print(f"[labmon] {'加了' if a.act == 'add' else '重置了'} {a.name}。设置码 {code}（一次性激活码，不是登录口令，24 小时内有效，用一次作废）：\n"
                  f"  打开看板 http://127.0.0.1:{PORT}/login?setup&name={quote(a.name, safe='')}（登录页「用设置码激活」），填登录名、设置码与新口令（至少 {U.PW_MIN} 个字符）")
        elif a.act == "remove":
            print(f"[labmon] {U.remove(a.name, '本机命令行')}")
        elif a.act == "public-ops":
            print(U.set_public_ops(a.name, a.mode == "on", "本机命令行"))
        elif a.act == "ssh-setup":
            print(U.set_ssh_setup(a.name, a.mode == "on", "本机命令行"))
        elif a.act == "list":
            L = U.listing()
            for u in L["users"]:
                st = "口令已设" if u["pw"] else f"等设置码（到 {fmt_time(u['setup'])}）" if u["setup"] else "没有口令"
                print(f"  {u['name']:<16} {U.ROLES.get(u['role'], u['role'])}  {st}  会话 {len(u['sessions'])} 个  令牌 {len(u['tokens'])} 个"
                      + (f"  最后用 {fmt_time(u['seen'])}" if u["seen"] else "") + (f"  锁到 {fmt_time(u['lock'])}" if u["lock"] else ""))
            if not L["users"]:
                print("[labmon] 还没有账号：labmon user person <人员名>，再 labmon user add <账号> --person <人员名> --admin")
        else:
            raw, tok = U.token_add(a.name, a.label, [x.strip() for x in a.scope.split(",") if x.strip()])
            out = Path(a.out).expanduser()
            write_atomic(out, raw + "\n", mode=0o600)
            print(f"[labmon] 建了 {a.name} 的令牌「{tok['name']}」（{'、'.join(tok['scopes'])}"
                  + (f"，{fmt_time(tok['until'])} 过期" if tok["until"] else "") + f"），原文写在 {out}（权限 600）；在看板「我的账号」里能吊销")
    except U.Denied as e:
        print(f"[labmon] {e.msg}", file=sys.stderr)
        return 3
    except (PlatformError, ConfigError) as e:
        print(f"[labmon] {e}", file=sys.stderr)
        return 3
    return 0


def cmd_server(argv: list[str]) -> int:
    """labmon server maint：看板服务的计划维护（#165，maint.py）。装更新、重启常驻机之前开，期间 TX 的看门狗（经 /healthz 的 maint_until）与体检不推。
    labmon server lease：服务租约（#163，lease.py）；labmon server restore：从冷备恢复成这台的看板服务（backup.restore）。"""
    if argv[:1] == ["lease"]:
        return lease.cli(argv[1:])
    ap = argparse.ArgumentParser(prog="labmon server", description="看板服务这台机器上的事")
    sub = ap.add_subparsers(dest="act", required=True)
    p = sub.add_parser("maint", help="计划维护：期间 TX 的看门狗与所在机的体检不推提醒；到期自动结束")
    p.add_argument("until", nargs="?", help="开到何时：30m、2h、+30m、18:30、明天 9:00（最长 1 天）；off 提前结束；不给看现在")
    sub.add_parser("lease", help="服务租约：这台是主还是备用（--take 强制拿到，--release 释放；见 labmon server lease --help）")
    p = sub.add_parser("restore", help="从冷备恢复成这台的看板服务：状态根与主机清单换成备份里的，原来的挪到旁边，再装服务")
    p.add_argument("archive", help="备份文件（labmon backup make / pull 得到的 .tar.gz）")
    p.add_argument("--port", type=int, help="内网入口端口（缺省 8765）")
    p.add_argument("--public-port", type=int, help="公网入口端口（给隧道接；不给就不开）")
    a = ap.parse_args(argv)
    if a.act == "restore":
        try:
            print(f"[labmon] {BK.restore(a.archive)}", flush=True)
        except ConfigError as e:
            print(f"[labmon] {e}", file=sys.stderr)
            return 3
        return BK.install_service(a.port, a.public_port)
    try:
        if not a.until:
            print(f"[labmon] {MT.show()}")
        elif a.until == "off":
            print(f"[labmon] {MT.stop('本机命令行')}")
        else:
            w = a.until.strip()
            end = parse_until("+" + w if re.fullmatch(r"\d+(?:\.\d+)?[mhd]", w) else w)     # 30m、2h 不带 + 也认
            print(f"[labmon] {MT.start(end, '本机命令行')}")
    except ConfigError as e:
        print(f"[labmon] {e}", file=sys.stderr)
        return 3
    return 0


def cmd_secret(argv: list[str]) -> int:
    """labmon secret：看板服务这台机器上的秘密（#164，platform.secret）：平台密码由维护者放一次。macOS 存钥匙串，Linux 存 600 权限的文件；
    输入不回显、不进命令行参数，原文不打印、不写日志。账号缺省取主机清单里的平台账号（fleetops.platform_conf）。"""
    ap = argparse.ArgumentParser(prog="labmon secret", description="平台密码：在看板服务这台机器上放一次（macOS 钥匙串，Linux 600 权限的文件）")
    ap.add_argument("act", choices=["set", "rm"], help="set 输入并存起来（覆盖旧的）；rm 删掉（连同存着的平台登录令牌）")
    ap.add_argument("kind", choices=["platform"], help="platform：平台密码")
    ap.add_argument("--user", help="平台账号（缺省取主机清单 [fleet] 或自用主机的 platform_user）")
    a = ap.parse_args(argv)
    from . import platform as P
    try:
        user = a.user or FO.platform_conf(F.conf() or {})[1]
        if a.act == "set":
            print(f"[labmon] {P.prompt_secret(a.kind, user)}")
        else:
            P.del_secret(a.kind, user)
            P.drop_session(user)
            print(f"[labmon] 删了平台账号 {user} 存着的密码与登录令牌")
    except (PlatformError, ConfigError) as e:
        print(f"[labmon] {e}", file=sys.stderr)
        return 3
    except (KeyboardInterrupt, EOFError):
        print("\n[labmon] 取消了，什么都没存", file=sys.stderr)
        return 3
    return 0


def parse_until(s: str | None) -> float | None:
    """命令行写的到期时刻（借用的约定、临时指令的到期）：MM-DD（当天结束）、MM-DD HH:MM、YYYY-MM-DD[ HH:MM]、今天 / 明天 / 后天 HH:MM、
    只写 HH:MM（今天；以上经 config.parse_time，不写年份的早于现在半年以上才算明年：12 月底写 01-05）、+30m、+3h、+2d。已经过去的拒绝。"""
    if not s:
        return None
    s = s.strip()
    m = re.fullmatch(r"\+(\d+(?:\.\d+)?)([mhd])", s)
    ts = time.time() + float(m[1]) * {"m": 60, "h": 3600, "d": 86400}[m[2]] if m else parse_time(s, future=True, rel=True)
    if ts is None:
        raise SystemExit(f"[labmon] 看不懂到期时间：{s}（用 11-10、11-10 18:00、明天 18:00、+30m、+3h 或 +2d）")
    try:
        check_future(ts)
    except ConfigError as e:
        raise SystemExit(f"[labmon] {e}")
    return ts


def cmd_override(argv: list[str]) -> int:
    """临时指令经 POST /api/override/<动作>（api.override）；drain、undrain 要 admin 令牌；focus、unfocus 与 pause、resume 均允许项目主人操作本人项目（resume 只撤自己下的暂停，#16、#535）。"""
    ap = argparse.ArgumentParser(prog=f"labmon {argv[0]}")
    ap.add_argument("target", help="项目名（与 worker 里的项目名一致，见工作台）或主机 id（drain）")
    ap.add_argument("--host", action="append", help="只对这台主机（缺省：所有主机，含之后加入的：记在主机清单的 [sched.pause] / [sched.focus]）")
    ap.add_argument("--until", help="到期：11-10（当天结束）、11-10 18:30、明天 9:00、+30m、+3h、+2d；缺省无期限")
    ap.add_argument("--now", action="store_true", help="pause：立即按各自的停法停下正在跑的")
    a = ap.parse_args(argv[1:])
    kind = OVR[argv[0]][1]
    return client.run("POST", f"/api/override/{argv[0]}", {"target": a.target, "hosts": a.host, "until": parse_until(a.until), "now": a.now},
                      admin=kind == "drain", ap=ap)


def _sync(cfg_path: str) -> dict:
    """wait 每轮与看板上的配置同步（projsync.sync）；本地配置读不了、写不了、看板不收时当一条推不上报（键带那句话的哈希，同一个错只报一次）。
    令牌不认（401、403）的 act 是 denied；连不上看板抛 client.Unreachable。"""
    try:
        return PS.sync(cfg_path, patience=0)
    except PJ.Refused as e:
        if e.code in (401, 403):
            return {"act": "denied", "msg": e.msg}
        msg = f"项目目录里的 {cfg_path} 与看板同步不了：{e}（改好后 wait 下一轮自动接着同步）"
        return {"act": "error", "code": e.code, "key": f"sync_error:{PJ.ver_of(msg)}", "msg": msg}
    except (ConfigError, OSError) as e:
        msg = f"项目目录里的 {cfg_path} 与看板同步不了：{e}（改好后 wait 下一轮自动接着同步）"
        return {"act": "error", "code": 400, "key": f"sync_error:{PJ.ver_of(msg)}", "msg": msg}


WAIT_RESUME = "_LABMON_WAIT_RESUME"
WAIT_UPDATE_RETRY_S = 300
WAIT_OFFLINE_MAX_S = 3600   # wait 连着连不上看板这么久才退出一次（#154）；过了 stale_limit 只提示一次、接着退避重试
WAIT_JOB_BRIEF_N = 5        # wait --job 超过这么多任务时改打单行汇总 + 仅列变动/异常项（#200）
_WAIT_JOB_ST = (("queued", "排队"), ("running", "运行"), ("done", "成功"), ("failed", "失败"),
                ("blocked", "卡住"), ("missing", "找不到"), ("voided", "作废"))
_WAIT_JOB_BAD = frozenset({"blocked", "failed", "missing", "voided"})


def _jobs_tally(st: list[dict]) -> str:
    """批量任务的单行状态计数（如：95 排队、4 运行、1 成功）。"""
    cnt: dict[str, int] = {}
    for x in st:
        k = x.get("st") or ""
        cnt[k] = cnt.get(k, 0) + 1
    known = {k for k, _ in _WAIT_JOB_ST}
    parts = [f"{cnt[k]} {label}" for k, label in _WAIT_JOB_ST if cnt.get(k)]
    other = sum(v for k, v in cnt.items() if k not in known)
    if other:
        parts.append(f"{other} 其他")
    return "、".join(parts) or "无"


def _print_wait_jobs(st: list[dict], shown_st: dict[str, str | None], *, first: bool = False, done: bool = False) -> dict[str, str | None]:
    """打印 wait --job 的任务状态：任务数 <= 5 逐行打印；> 5 时打单行汇总并按场景只逐行列变动或异常项。"""
    if len(st) <= WAIT_JOB_BRIEF_N:
        if first:
            print(f"[labmon] 同时等 {len(st)} 个任务跑完（问看板）：", flush=True)
        else:
            print(f"[labmon] {fmt_time(time.time())} " + ("等的任务都有结果了：" if done else "等的任务："), flush=True)
        for x in st:
            print(f"  - {x['name']}：{x['text']}", flush=True)
        return {x["name"]: x.get("st") for x in st}
    if first:
        print(f"[labmon] 同时等 {len(st)} 个任务跑完（问看板）：{_jobs_tally(st)}", flush=True)
        for x in st:
            if x.get("st") in _WAIT_JOB_BAD:
                print(f"  - {x['name']}：{x['text']}", flush=True)
    elif done:
        if all(x.get("st") == "done" for x in st):
            print(f"[labmon] {fmt_time(time.time())} 等的任务都有结果了：{len(st)} 个任务全部成功", flush=True)
        else:
            print(f"[labmon] {fmt_time(time.time())} 等的任务都有结果了（{len(st)} 个）：{_jobs_tally(st)}", flush=True)
            for x in st:
                if x.get("st") != "done":
                    print(f"  - {x['name']}：{x['text']}", flush=True)
    else:
        print(f"[labmon] {fmt_time(time.time())} 等的任务（{len(st)} 个）：{_jobs_tally(st)}", flush=True)
        for x in st:
            cur = x.get("st")
            if cur in _WAIT_JOB_BAD or (shown_st and shown_st.get(x["name"]) != cur):
                print(f"  - {x['name']}：{x['text']}", flush=True)
    return {x["name"]: x.get("st") for x in st}


def _wait_resume(cfg_path: str, jobs: list[str]) -> dict:
    """exec 后一次性取回上轮状态；只认同一配置与同一任务列表。"""
    try:
        saved = json.loads(os.environ.pop(WAIT_RESUME, "{}"))
    except ValueError:
        return {}
    if not isinstance(saved, dict) or saved.get("config") != cfg_path or saved.get("jobs") != jobs:
        return {}
    return saved


def _wait_update(commit: str | None, cfg_path: str, jobs: list[str], watch: dict | None, take: bool = False, wid: str | None = None,
                 pub_synced: tuple[str, bool] | None = None) -> str | None:
    """装好才 exec（不返回）。commit：要装的版本（刚收到的看板回话给的；None 时取看板发的那份）。take：--take 还没生效（还没收到过回话），新版本接着带上（#142）。
    wid：普通 wait 的实例标识，exec 后原样带回（#165）。已是看板的版本返回 None；更新失败返回原因，由调用处决定继续等（可更新时）还是退出（426）。"""
    try:
        got, inst = client.install_update(commit, auto=True)
        if inst is None:
            return None
        executable = dist.resolve_fixed(inst.fixed)
        if executable.parent.parent.name != got:
            raise dist.Unavailable("另一条命令已换了客户端版本，等下一轮再试")
        env = dict(os.environ)
        resume = {"config": cfg_path, "jobs": jobs, "watch": watch}
        if wid:
            resume["wid"] = wid
        if (dist.skill_of(dist.HERE) / "SKILL.md").is_file():         # 新版本拿它与自己那份比，skill 改了就叫醒会话（_skill_woke，#57）
            resume["skill"] = [str(dist.skill_of(dist.HERE)), dist.version()]
        if pub_synced is not None:
            resume["pub_synced"] = [pub_synced[0], pub_synced[1]]
        env[WAIT_RESUME] = json.dumps(resume, separators=(",", ":"))
        args = [str(inst.fixed), "wait", "-c", cfg_path]
        for job in jobs:
            args.append(f"--job={job}")
        if take:
            args.append("--take")
        print(f"[labmon] 已安装 {dist.short(got)}，准备继续等待", flush=True)
        if dist._is_win():
            raise SystemExit(subprocess.call([str(executable), *args[1:]], env=env))
        os.execve(executable, args, env)
    except (client.Failed, client.Unreachable, dist.Unavailable, OSError, subprocess.SubprocessError) as e:
        return str(getattr(e, "msg", None) or e)
    return None


def _skill_woke(saved: dict) -> str | None:
    """wait 换了版本、exec 起来的这一轮：上一版带来的 skill 与这一版的不同时回那一句（叫醒会话一次，#57）。"""
    old = saved.get("skill")
    if not (isinstance(old, list) and len(old) == 2 and all(isinstance(x, str) for x in old)):
        return None
    changes = dist.skill_changes(Path(old[0]), dist.skill_of(dist.HERE))
    return dist.skill_note(changes, old[1], dist.version(), "先重挂 labmon wait") if changes else None


def _wait_outdated(msg: str, commit: str | None, cfg_path: str, jobs: list[str], watch: dict | None, take: bool = False, wid: str | None = None) -> int:
    """wait 被拦下（426，低于最低版本）：看板安装的客户端先自动更新一次（装好就 exec 接着等），装不成或不是看板装的以 5 退出（#17）。"""
    print(f"[labmon] [{client.CLIENT_OUTDATED_REASON}] {msg}", file=sys.stderr, flush=True)
    if dist.installed():
        err = _wait_update(commit if isinstance(commit, str) else None, cfg_path, jobs, watch, take, wid)
        if err:
            print(f"[labmon] 自动更新不成：{err}；跑 labmon update 后再挂等待", file=sys.stderr, flush=True)
    return client.CLIENT_OUTDATED_RC


def cmd_wait(cfg_path: str, jobs: list[str] | None = None, take: bool = False) -> int:
    """等告警；给了 jobs 时同时等这些任务跑完。判定在看板那边（waits.wait，POST /api/wait 长轮询）：有新告警或等的任务都有了结果就回，
    否则看板那边挂着等（最多 HOLD_MAX 秒）。告警照常唤醒（退出 1，另列各任务此刻的状态；同一轮任务也都有了结果时照样 1），
    任务都有了结果、没有新告警时退出：全部成功 0，否则 JOB_BAD_RC。
    每轮先与看板上的配置同步（_sync：推了、拉了打一行；两边都改了、推不上当告警报一次；看板上没登记的、第一轮配置就不对的退出 3）。
    连不上看板退避重试，不退出（#154）：连续连不上超过 config.stale_limit（按本地 monitor.toml 的采集间隔与 stale_min，与 collector_stale 同一门槛）往 stderr 提示一次，
    连回来的那一轮多报一条 server_back（退出 1）；连着满 WAIT_OFFLINE_MAX_S 才以 server_unreachable 告警退出 1。
    回话丢在半路时带同一个请求号重试（看板回上次那份，已记成报过的告警不会漏）；等的任务的内部状态（watch）每轮带回看板。
    每轮带会话标识（client.session_id）：一个项目只让一个会话等，别的会话已在等时看板回 409、以 3 退出；take（--take）只在第一轮带上，改由本会话等（#142）。
    普通 wait（无 --job）另带实例标识 wid（自动更新与重连保持不变）：同一会话新起的普通 wait 直接接替，旧的下一轮回 409、以 3 退出（#165）。"""
    try:
        b = brief(cfg_path)
    except ConfigError as e:
        print(f"[labmon] 配置错误：{e}", file=sys.stderr)
        return 3
    limit = stale_limit(b["interval"], b["stale_min"])
    jobs = jobs or []
    saved = _wait_resume(cfg_path, jobs)
    if saved:
        dist.ensure_skill()                            # 旧版本换过来的那次没建 skill 入口：补上
        if msg := _skill_woke(saved):
            print(f"[labmon] {fmt_time(time.time())} 新告警 1 条", flush=True)
            print(f"  - [skill_updated] {msg}", flush=True)
            return 1
    else:
        print(f"[labmon] 等告警：每轮先同步一次 {cfg_path}，再问看板 {b['id']} 有没有告警（看板那边最多挂 {HOLD_MAX}s）", flush=True)
    if prob := dist.skill_problem_hint():
        print(f"[labmon] {prob}", file=sys.stderr, flush=True)
    first, synced, watch = not saved, bool(saved), saved.get("watch")
    wid = None if jobs else (saved.get("wid") if isinstance(saved.get("wid"), str) and saved.get("wid") else uuid.uuid4().hex[:16])
    rid, down, back, sess, told = uuid.uuid4().hex, None, 1.0, client.session_id(), False
    retry_commit, retry_at, hinted, skill_drift_warned = None, 0.0, False, None
    saved_pub = saved.get("pub_synced")
    pub_synced: tuple[str, bool] | None = (
        (saved_pub[0], bool(saved_pub[1]))
        if isinstance(saved_pub, list) and len(saved_pub) == 2 and isinstance(saved_pub[0], str)
        else None
    )
    pub_fallback_tried = pub_synced is not None
    shown_st: dict[str, str | None] = {}
    while True:
        try:
            with client.suppress_stale_hint():
                r = _sync(cfg_path)
                if r.get("code") == client.CLIENT_OUTDATED:
                    return _wait_outdated(r["msg"], None, cfg_path, jobs, watch, take, wid)
                if r["act"] in ("unregistered", "denied"):
                    print(f"[labmon] {r['msg']}", file=sys.stderr)
                    return 3
                if r["act"] == "error" and not synced and r.get("code") == 400:     # 第一轮配置就不对：同以前读配置出错
                    print(f"[labmon] 配置错误：{r['msg']}", file=sys.stderr)
                    return 3
                synced = True
                if r["act"] in ("push", "pull"):
                    print(f"[labmon] {fmt_time(time.time())} {r['msg']}", flush=True)
                    b = brief(cfg_path)                    # 推上去、拉回来的采集间隔、stale_min 改了：连不上的门槛跟着变
                    limit = stale_limit(b["interval"], b["stale_min"])
                extra = {r["key"]: r["msg"]} if r.get("key") else {}
                client._LAST_SERVER = None
                res = client.call("POST", "/api/wait", {"project": b["id"], "jobs": jobs or [], "watch": watch, "hold": 0 if first else HOLD_MAX,
                                                        "extra": extra, "rid": rid, "session": sess, "wid": wid, "take": take}, timeout=HOLD_MAX + 20, patience=0, idem=True)
                wait_srv = client._LAST_SERVER
        except client.Failed as e:
            if e.code == client.CLIENT_OUTDATED:
                return _wait_outdated(e.msg, e.data.get("commit"), cfg_path, jobs, watch, take, wid)
            print(f"[labmon] {e.msg}", file=sys.stderr)
            return 3
        except client.Unreachable as e:
            now = time.time()
            down = down or now
            if now - down > WAIT_OFFLINE_MAX_S:
                print(f"[labmon] {fmt_time(now)} 新告警 1 条", flush=True)
                print(f"  - [server_unreachable] 连不上看板服务已 {(now - down) / 60:.0f} 分钟：{e}。告诉用户先看网络与看板服务（TX 隧道、看板那台机器），"
                      f"然后马上重挂 labmon wait（它自己退避重试，断网时不会退出，连着 {WAIT_OFFLINE_MAX_S // 60} 分钟连不上才退一次）；别绕开看板去直接操作服务器", flush=True)
                return 1
            if now - down > limit and not told:
                told = True
                print(f"[labmon] {fmt_time(now)} 连不上看板服务已 {(now - down) / 60:.0f} 分钟：{e}；接着重试，连回来报 server_back", file=sys.stderr, flush=True)
            time.sleep(back)
            back = min(back * 2, client.BACKOFF_MAX)
            continue
        watch, new, st, done = res.get("watch"), res.get("new") or {}, res.get("jobs") or [], bool(res.get("done"))
        if told:                                       # 这段断网过了门槛：连回来的这一轮叫醒会话，回头看有没有错过的事
            now = time.time()
            new = {"server_back": f"看板服务又连上了：{fmt_time(down)} 到 {fmt_time(now)} 连不上（{(now - down) / 60:.0f} 分钟）。这期间出现又消失的告警不会再报，"
                                  "用 labmon status、labmon check 看看有没有错过的事（任务失败、借到卡、页面上的改动）", **new}
        down, back, rid, take, told = None, 1.0, uuid.uuid4().hex, False, False
        b_urls = res.get("board_urls")
        if isinstance(b_urls, dict):
            pub_sig = (str(b_urls.get("public") or ""), b_urls.get("public_exact") is True)
            if pub_sig != pub_synced:
                pub_synced = pub_sig
                if note := client.public_sync_note(client.sync_public_server(b_urls)):
                    print(f"[labmon] {note}", flush=True)
        elif not pub_fallback_tried:
            pub_fallback_tried = True
            if pub_res := client.sync_public_server_from_board(only=wait_srv):
                pub_synced = (pub_res[1], True)
                if note := client.public_sync_note(pub_res):
                    print(f"[labmon] {note}", flush=True)
        if res.get("client_status") == "unknown" and not hinted:       # 比不出先后（比看板新、分支上跑）：不拦、不换包，提示一次（#17）
            hinted = True
            print(f"[labmon] 看板认不出这个命令行的版本（{dist.short(dist.version())}，看板在跑 {dist.short(res.get('commit'))}）："
                  "照常等；要与看板一致就跑 labmon update", file=sys.stderr, flush=True)
        if jobs and first:
            shown_st = _print_wait_jobs(st, shown_st, first=True)
        first = False
        if not new and not done:
            commit = res.get("commit")
            changes = res.get("skill_changes")
            if res.get("client_status") == "outdated" and isinstance(commit, str) and dist.installed():
                if commit != retry_commit or time.monotonic() >= retry_at:
                    if err := _wait_update(commit, cfg_path, jobs, watch, wid=wid, pub_synced=pub_synced):
                        print(f"[labmon] 暂时更新不了，继续等待：{err}", file=sys.stderr, flush=True)
                    retry_commit, retry_at = commit, time.monotonic() + WAIT_UPDATE_RETRY_S
            if changes and isinstance(commit, str) and commit != skill_drift_warned:
                if hint := client.stale_hint(commit, changes):
                    skill_drift_warned = commit
                    print(f"[labmon] {hint}", file=sys.stderr, flush=True)
            time.sleep(GAP)
            continue
        if (changes := res.get("skill_changes")) and isinstance(res.get("commit"), str) and res["commit"] != skill_drift_warned:
            if hint := client.stale_hint(res["commit"], changes):
                skill_drift_warned = res["commit"]
                print(f"[labmon] {hint}", file=sys.stderr, flush=True)
        if new:
            print(f"[labmon] {fmt_time(time.time())} 新告警 {len(new)} 条", flush=True)
            for k, m in new.items():
                print(f"  - [{k}] {m}", flush=True)
        if jobs:
            shown_st = _print_wait_jobs(st, shown_st, done=done)
        if new or not done:                            # 有新告警照旧 1：告警已记成报过，退出码不能让人以为不用处理
            return 1
        return 0 if all(x["st"] == "done" for x in st) else JOB_BAD_RC


def cmd_check(cfg_path: str, probe: bool = False) -> int:
    """labmon check：看板按它的用户级主机清单校验项目目录里这份（POST /api/project/<id>/check，api.check），默认打紧凑摘要（probe=True 打完整探针规格）；
    再打与看板上那份的同步状态，最后几行由看板给（不再生效的旧键、wait 还没报过的页面上的改动与归档）。"""
    try:
        b = brief(cfg_path)
        text = Path(cfg_path).expanduser().read_text(encoding="utf-8")
    except (ConfigError, OSError) as e:
        print(f"[labmon] 配置错误：{e}", file=sys.stderr)
        return 3
    with client.suppress_stale_hint():
        try:
            r = client.call("POST", f"/api/project/{quote(b['id'], safe='')}/check", {"text": text, **({"probe": True} if probe else {})})
        except client.Failed as e:
            print(f"[labmon] 配置错误：{e.msg}" if e.code == 400 else f"[labmon] {e.msg}", file=sys.stderr)
            return 3
        except client.Unreachable as e:
            print(f"[labmon] {e}", file=sys.stderr)
            return 2
        sys.stdout.write(r.get("out") or "")
        try:
            print(f"[labmon] {PS.say(PS.status(cfg_path), cfg_path)}")
        except (ConfigError, PJ.Refused, client.Unreachable) as e:
            print(f"[labmon] 与看板上那份比不了：{e}")
    for m in r.get("after") or []:
        print(m)
    hint = client.stale_hint(r.get("commit"), r.get("skill_changes"))
    if hint:
        print(f"[labmon] {hint}")
    if prob := dist.skill_problem_hint():
        print(f"[labmon] {prob}")
    return int(r.get("rc") or 0)


def cmd_collect(cfg_path: str) -> int:
    """labmon collect：让看板立即采集这个项目一次（POST /p/<id>/collect），打出结果与看板上的链接。"""
    try:
        pid = brief(cfg_path)["id"]
    except ConfigError as e:
        print(f"[labmon] 配置错误：{e}", file=sys.stderr)
        return 3
    snap = _call("POST", f"/p/{quote(pid, safe='')}/collect", timeout=600)
    if isinstance(snap, int):
        return snap
    _summary(snap, client.urls(pid)[0])
    return 0



def _cmd_report_triage(argv: list[str]) -> int:
    from .records import REPORT_BATCH, REPORT_TRIAGE, REPORT_TRIAGE_STATUSES
    ap = argparse.ArgumentParser(prog="labmon report triage", description="管理员标记问题报告的处置回执状态（一次可标多份）")
    ap.add_argument("report_ids", nargs="+", metavar="report_id", help=f"问题报告编号（如 R-...），可给多个，一次最多 {REPORT_BATCH} 个")
    ap.add_argument("status", choices=REPORT_TRIAGE_STATUSES, help="处置状态：" + "、".join(f"{k}（{lab}）" for k, lab, _ in REPORT_TRIAGE))
    ap.add_argument("--issue", type=int, help="关联公开 Issue 编号（正整数）")
    ap.add_argument("--note", help="一句话处置说明（最多 200 字；传空串可清空）")
    ap.add_argument("--token-file", type=Path, help="报告专用令牌文件（reports 作用域，如 ~/.config/labmon/reports.token）")
    a = ap.parse_args(argv)
    if a.issue is not None and a.issue < 1:
        ap.error("--issue 要是正整数")
    if len(a.report_ids) > REPORT_BATCH:
        ap.error(f"一次最多标 {REPORT_BATCH} 份报告")
    body = {"report_id": a.report_ids[0]} if len(a.report_ids) == 1 else {"report_ids": a.report_ids}
    return client.run("POST", "/api/report/triage", {**body, "status": a.status, "issue": a.issue, "note": a.note},
                      admin=a.token_file is None, token_path=a.token_file.expanduser() if a.token_file else None,
                      ap=ap, timeout=30)


def _cmd_report_fixed(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(prog="labmon report fixed",
                                 description="总控的等待用：给出已关闭（completed）的公开单号，看板把关联这些单号的已采纳报告推进为已修复")
    ap.add_argument("issues", nargs="*", type=int, help="已关闭的公开 Issue 编号")
    ap.add_argument("--token-file", type=Path, help="等待专用令牌文件（reports 作用域）")
    a = ap.parse_args(argv)
    if any(n < 1 for n in a.issues):
        ap.error("单号要是正整数")
    try:
        r = client.call("POST", "/api/report/fixed", {"issues": a.issues}, timeout=30, patience=0,
                        token_path=a.token_file.expanduser() if a.token_file else None)
    except client.Failed as e:          # 退出码与 --list 一致：认证失败 4，别的 3（#658）
        print(f"[labmon] {e}", file=sys.stderr)
        return 4 if e.code in (401, 403) else 3
    except client.Unreachable as e:
        print(f"[labmon] {e}", file=sys.stderr)
        return 3
    print(json.dumps({k: r.get(k) for k in ("advanced", "pending", "stale")}, ensure_ascii=False))
    return 0


def cmd_report(argv: list[str]) -> int:
    if argv[:1] == ["triage"] and "--evidence" not in argv:
        return _cmd_report_triage(argv[1:])
    if argv[:1] == ["fixed"] and "--evidence" not in argv:
        return _cmd_report_fixed(argv[1:])
    from .records import REPORT_KINDS
    ap = argparse.ArgumentParser(prog="labmon report", description="将 labmon 的问题提交给看板（管理员处置用 labmon report triage）")
    ap.add_argument("title", nargs="?", help="一句话现象")
    ap.add_argument("--evidence", help="实际与预期、对实验的影响及日志证据")
    ap.add_argument("--kind", choices=REPORT_KINDS, help="问题分类：bug（故障）/ friction（摩擦）/ idea（建议）")
    ap.add_argument("--project", help="项目 id，缺省取当前目录的 monitor.toml")
    ap.add_argument("--host", help="主机 id")
    ap.add_argument("--at", help="发生时刻，缺省只记录提交时间")
    ap.add_argument("--list", action="store_true", help="供总控的等待读取报告编号、报告人、时间和处置状态（JSON）；"
                                                        "退出码 4 是令牌不认或读不了（401/403），3 是连不上或看板别的拒绝")
    ap.add_argument("--token-file", type=Path, help="等待专用令牌文件，仅用于 --list")
    a = ap.parse_args(argv)
    if a.token_file and not a.list:
        ap.error("--token-file 只用于 --list")
    if a.list:
        if any(v is not None for v in (a.title, a.evidence, a.kind, a.project, a.host, a.at)):
            ap.error("--list 不能和提交报告的参数同用")
        try:
            print(json.dumps(client.call("GET", "/api/reports", timeout=8, patience=0, token_path=a.token_file.expanduser() if a.token_file else None), ensure_ascii=False))
        except client.Failed as e:      # 认证失败（令牌无效、过期、吊销、作用域不够、令牌文件读不了）退出码 4，等待脚本据此立刻停下（#658）
            print(f"[labmon] {e}", file=sys.stderr)
            return 4 if e.code in (401, 403) else 3
        except client.Unreachable as e:
            print(f"[labmon] {e}", file=sys.stderr)
            return 3
        return 0
    if not a.title or not a.evidence:
        ap.error("需要填写现象与 --evidence")
    try:
        project = a.project
        if project is None and Path("monitor.toml").is_file():
            project = brief("monitor.toml")["id"]
        occurred = parse_time(a.at, rel=True, day_end=False) if a.at else None
    except (ConfigError, OSError, ValueError, OverflowError) as e:
        ap.error(str(e))
    if a.at and occurred is None:
        ap.error("认不出发生时刻，请写月-日 时:分")
    payload = {"title": a.title, "evidence": a.evidence, "project": project, "host": a.host, "occurred": occurred}
    if a.kind:
        payload["kind"] = a.kind
    return client.run("POST", "/api/report", payload, ap=ap, timeout=30)


READS = {"status": "项目现状：各主机与卡、各车道、运行中（进度、预计结束、CPU、日志最后一行）、排队的预计开始、失败、计划项、告警",
         "disk": "项目的磁盘：共享盘上本项目各目录的大小与近 24 小时、7 天的增量，整块盘剩多少、几天满；各主机本地盘上本项目的缓存与单格临时",
         "records": "项目的记录（记录页里与本项目有关的：开始、失败、拉起、掉线、续租、临时指令……），新的在前"}


def cmd_notify(argv: list[str]) -> int:
    """labmon notify test [--user 账号] [文字]（本机试推）| labmon notify send <消息> [--project ID] [--title 标题] [-c monitor.toml]（实验会话主动推送，#370）。"""
    ap = argparse.ArgumentParser(prog="labmon notify", description="手机推送：本机试推（notify test）或实验会话主动推送（notify send）")
    sub = ap.add_subparsers(dest="sub", required=True)
    sp_t = sub.add_parser("test", help="在看板服务主机上测试指定账号（缺省为唯一管理员）的个人推送配置（也弹窗）")
    sp_t.add_argument("--user", help="要测试的看板账号名（缺省为唯一管理员账号）")
    sp_t.add_argument("text", nargs="?", help="试推文字（有空格加引号）")
    sp_s = sub.add_parser("send", help="实验会话主动向用户手机发一条推送（经看板接口，受项目/时段/中国节假日白名单与限流约束）")
    sp_s.add_argument("message", help="推送正文（简洁说明需要用户操作或拍板的阻塞事项）")
    sp_s.add_argument("--project", help="项目 id（缺省读当前目录 monitor.toml 的 id）")
    sp_s.add_argument("--title", help="可选推送标题（缺省为 labmon · <项目 id>）")
    sp_s.add_argument("-c", "--config", default="monitor.toml", help="项目配置文件（缺省 monitor.toml）")
    a = ap.parse_args(argv)
    if a.sub == "test":
        return S.notify_test(a.text, user=a.user)
    project = (a.project or "").strip()
    if not project:
        cfg_path = Path(a.config)
        if not cfg_path.is_file():
            ap.error("需要 --project <项目 id>，或在包含 monitor.toml 的目录运行")
        try:
            project = brief(str(cfg_path))["id"]
        except (ConfigError, OSError) as e:
            ap.error(str(e))
    body = {"project": project, "message": a.message, **({"title": a.title} if a.title else {})}
    return client.run("POST", "/api/notify/send", body, ap=ap, timeout=30)


def cmd_colab(argv: list[str]) -> int:
    """labmon colab sync / cleanup / relay / launch / keepalive / stop：个人 Colab 自助命令（同步个人 CU 摘要、清理已结束记录、本机侧中继上报、
    经短 colab exec 脱离启动并核对上线、低频保活、停实例收尾，#675 见 colab_launch.py）。"""
    from . import colab_launch as CL
    from . import colab_relay as CR
    from . import ephemeral as EP
    from . import labmon_ephemeral as LE

    if argv[:1] == ["launch"] and not {"-h", "--help"} & set(CL.split_launch_argv(argv[1:])[0]):
        return CL.launch_cli(argv[1:])           # 子命令之后的参数原样交给远端 labmon_ephemeral，不经这里的解析器
    ap = argparse.ArgumentParser(prog="labmon colab", description="个人 Google Colab 自助命令（绝不向看板上传 Google 凭据）")
    sub = ap.add_subparsers(dest="sub", required=True)
    sub.add_parser("launch", add_help=False,
                   help="经短 colab exec 在远端脱离 kernel 启动统一 worker 或 attach 补挂并核对心跳上线（或 -- 裸启动给 relay 用）")
    kp = sub.add_parser("keepalive", help="每 5 分钟一次短 colab exec 保活、每 15 分钟顺带同步 CU 余额，远端 labmon 进程退出或看板显示已释放就停")
    CL.add_keepalive_args(kp)
    stp = sub.add_parser("stop", help="本机 colab stop 释放实例，再核对活跃数并同步看板")
    CL.add_colab_args(stp)
    sp = sub.add_parser("sync", help="调用本机 `colab usage` 解析剩余 CU / 消耗速率 / 活跃数并同步到看板")
    sp.add_argument("--colab-bin", default=None, help="指定 google-colab-cli 可执行文件路径（默认按 PATH → ~/.local/bin/colab 查找）")
    sp.add_argument("--dry-run", action="store_true", help="仅打印解析结果，不向看板推送")
    sp.add_argument("--drive-remote", default=None, help="本机 rclone 的 Drive 远端名（只配了一个时自动找；顺带推 Drive 额度，没装 rclone 跳过）")
    sp.add_argument("--scan-drive", action="store_true", help="强制触发一次 Google Drive 占用分布脱敏扫描（忽略 64 MiB 变动与冷却门槛）")
    subp = sub.add_parser("subscription", help="查看、设置或清除个人 Colab 月度订阅参数，按每月发放日与实时余额精确推算 CU 到期日")
    subp.add_argument("--grant-day", type=int, default=None, help="每月发放日（1–31，遇短月自动对齐月末）")
    subp.add_argument("--monthly-cu", type=float, default=None, help="每期月度赠额 CU（如 Pro 为 100，Pro+ 为 500）")
    subp.add_argument("--start-date", default=None, help="可选首期订阅日（YYYY-MM-DD，不早于该日生成订阅批次）")
    subp.add_argument("--clear", action="store_true", help="清除月度订阅配置，回退原批次账/手动到期日模式")
    dcp = sub.add_parser("drive-cleanup", help="在本机调用 rclone cleanup 清空 Google Drive 回收站并同步最新额度（沿用本机凭据环境，看板不存凭据）")
    dcp.add_argument("--drive-remote", default=None, help="本机 rclone 的 Drive 远端名（只配了一个时自动找）")
    dcp.add_argument("--colab-bin", default=None, help="指定 google-colab-cli 可执行文件路径（清空后自动同步用）")
    cp = sub.add_parser("cleanup", help="清理已结束（已释放或已离线）的临时主机看板记录，保留 30 天用量历史")
    cp.add_argument("host_id", nargs="?", default=None, help="要清理的临时主机标识（省略时需指定 --project 或 --all）")
    cp.add_argument("--project", default=None, help="仅清理指定项目下已结束的临时主机")
    cp.add_argument("--all", action="store_true", dest="all_ended", help="清理当前账号有权清理的全部已结束临时主机（跳过在线实例）")
    rp = sub.add_parser("relay", help="纯内网看板中继模式：本机拉取远端 Colab 指标与日志增量并直连转发看板（绝不下发令牌到远端）")
    LE._add_track_args(
        rp,
        ttl_default=None,
        ttl_help="服务端失联超时秒数（90–600；缺省按 --interval 与 --probe-timeout 自动保底，上限 600）",
    )
    LE._add_target_args(rp, pid_required=False)
    CL.add_colab_args(rp)
    rp.add_argument("--stop-vm", action="store_true", help="目标自然退出后也在本机执行 `colab stop` 释放实例（收到看板远程停止时一律释放）")
    rp.add_argument("--probe-timeout", type=float, default=CR.DEFAULT_PROBE_TIMEOUT, help="单次远端探测超时秒数（同步透传给 `colab exec --timeout`，默认 30；首轮至少 45）")
    rp.add_argument("--max-probe-fails", type=int, default=CR.DEFAULT_MAX_PROBE_FAILS, help="远端连续探测失败达到此次数后退出中继（退出码 3，设 0 不限次，默认 10）")
    if argv[:1] == ["launch"]:
        return CL.launch_cli(["--help"])
    a = ap.parse_args(argv)
    if a.sub == "sync":
        return EP.sync_colab_usage(colab_bin=a.colab_bin, dry_run=a.dry_run, drive_remote=a.drive_remote, scan_drive=a.scan_drive)
    if a.sub == "subscription":
        return EP.colab_subscription_cli(grant_day=a.grant_day, monthly_cu=a.monthly_cu, start_date=a.start_date, clear=a.clear)
    if a.sub == "drive-cleanup":
        return EP.drive_cleanup_cli(drive_remote=a.drive_remote, colab_bin=a.colab_bin)
    if a.sub == "keepalive":
        return CL.keepalive_cli(pid=a.pid, project=a.project, host_id=a.host_id, every=a.every, max_fails=a.max_fails,
                                colab_bin=a.colab_bin, colab_config=a.colab_config, server=a.server)
    if a.sub == "stop":
        return CL.stop_cli(colab_bin=a.colab_bin, colab_config=a.colab_config, server=a.server)
    if a.sub == "cleanup":
        return EP.cleanup_cli(host_id=a.host_id, project=a.project, all_ended=a.all_ended)
    if a.sub == "relay":
        return CR.relay_cli(
            project=a.project,
            job=a.job,
            pid=a.pid,
            log_path=a.log,
            host_id=a.host_id,
            instance_id=a.instance_id,
            label=a.label,
            est_min=a.est,
            gpus=a.gpus,
            interval=a.interval,
            ttl_s=a.ttl,
            grace_s=a.grace,
            drive_root=a.drive_root,
            artifact_dir=a.artifact_dir,
            accel=a.accel,
            cu_rate=a.cu_rate,
            phase=a.phase,
            colab_bin=a.colab_bin,
            colab_config=a.colab_config,
            server=a.server,
            stop_vm=a.stop_vm,
            probe_timeout=a.probe_timeout,
            max_probe_fails=a.max_probe_fails,
        )
    return 2


def cmd_read(argv: list[str]) -> int:
    """实验会话的只读命令（#52）：labmon status|disk|records [项目 id]，经 GET /api/project/<id>/<命令>（api.status、api.disk、api.records），
    看板排好版、这里原样打出；--json 打原始数据。项目缺省取 -c 的 monitor.toml（缺省当前目录的）。
    labmon disk 另支持 --me（以及未传项目 id 且当前目录无 monitor.toml 时自动回退）经 GET /api/disk 查本人共享盘汇总（#211）。"""
    what = argv[0]
    ap = argparse.ArgumentParser(prog=f"labmon {what}", description=READS[what])
    ap.add_argument("project", nargs="?", help="项目 id（缺省取 -c 那份 monitor.toml 的 id）")
    ap.add_argument("-c", "--config", default=None, help="项目目录里的配置文件（缺省 monitor.toml）")
    ap.add_argument("--json", action="store_true", help="打原始数据（JSON）：status 是项目快照（docs/schema.md），disk 是存储数据，records 是记录行")
    if what == "disk":
        ap.add_argument("--me", action="store_true", help="查看本人在共享盘的用量汇总与总盘余量（经 GET /api/disk）")
    if what == "records":
        ap.add_argument("--host", help="只看这台主机的")
        ap.add_argument("--cat", help="只看这一类：link 连接、op 平台操作、config 配置改动、lease 租期、borrow 借用、sched 调度、disk 共享盘、queue 队列……")
        ap.add_argument("-q", help="按词搜（空格分开的几个词都要出现）")
        ap.add_argument("-n", type=int, default=30, help="最多几条（缺省 30）")
    a = ap.parse_args(argv[1:])
    if what == "disk" and a.me:
        if a.project or a.config:
            ap.error("--me 不能和项目 id 或 -c 同用")
        return client.run("GET", "/api/disk", ap=ap, timeout=60, as_json=a.json)
    pid = a.project
    if not pid:
        cfg = a.config or "monitor.toml"
        if what == "disk" and a.config is None and not Path(cfg).is_file():
            return client.run("GET", "/api/disk", ap=ap, timeout=60, as_json=a.json)
        try:
            pid = brief(cfg)["id"]
        except ConfigError as e:
            print(f"[labmon] 配置错误：{e}（在项目目录里跑，或写项目 id）", file=sys.stderr)
            return 3
    q = urlencode({k: v for k, v in (("host", getattr(a, "host", None)), ("cat", getattr(a, "cat", None)), ("q", getattr(a, "q", None)),
                                     ("limit", getattr(a, "n", None))) if v})
    return client.run("GET", f"/api/project/{quote(pid, safe='')}/{what}" + (f"?{q}" if q else ""), ap=ap, timeout=60, as_json=a.json)


from .queuectl import parse_queue_target


def _queue_project(pid: str | None, cfg: str | None) -> str | None:
    if pid:
        return pid.strip()
    try:
        return brief(cfg or "monitor.toml")["id"]
    except ConfigError as e:
        print(f"[labmon] 配置错误：{e}（请加 --project <项目 id>，或在含 monitor.toml 的项目目录里运行）", file=sys.stderr)
        return None


def cmd_queue(argv: list[str]) -> int:
    """受控队列操作命令行（#304、#336、#340、#409）：labmon queue ls|add|rm|move|par|new|kill|retry，经看板 /api/queue/* 原子校验与读写/受控终止/重跑。"""
    ap = argparse.ArgumentParser(prog="labmon queue", description="受控队列查看、追加、移除、跨清单挪行、调并行数、新建登记、终止与重跑失败任务（#304、#336、#340、#409）")
    sub = ap.add_subparsers(dest="sub", required=True)

    p_ls = sub.add_parser("ls", help="查看项目已登记队列与任务行状态")
    p_ls.add_argument("--project", help="项目 id（缺省取当前目录 monitor.toml 的 id）")
    p_ls.add_argument("-c", "--config", help="项目配置文件（缺省 monitor.toml）")
    p_ls.add_argument("--host", help="只看这台主机或共有池（如 29、pool、pool:gpu）")
    p_ls.add_argument("--jobs", help="只看这条清单文件名（如 jobs.txt）")
    p_ls.add_argument("--root", help="只看这个清单目录")
    p_ls.add_argument("--json", action="store_true", help="输出原始 JSON")

    p_add = sub.add_parser("add", help="向已登记队列原子追加（或 --before 插前）任务行")
    p_add.add_argument("host", help="目标主机 id 或共有池入口（如 29、pool、pool:gpu）")
    p_add.add_argument("jobs", help="清单文件名（相对 root，如 jobs.txt）")
    p_add.add_argument("--project", help="项目 id（缺省取当前目录 monitor.toml 的 id）")
    p_add.add_argument("-c", "--config", help="项目配置文件（缺省 monitor.toml）")
    p_add.add_argument("--line", action="append", dest="lines", help="要追加的任务行（格式：name | cmd，可多次指定）")
    p_add.add_argument("--stdin", action="store_true", help="从标准输入逐行读取任务行（跳过空行与 # 注释行）")
    p_add.add_argument("--root", help="清单所在目录（同主机多条同名清单时必写）")
    p_add.add_argument("--before", help="插在指定未跑任务名之前")
    p_add.add_argument("--json", action="store_true", help="输出原始 JSON")

    p_rm = sub.add_parser("rm", help="从已登记队列原子移除未跑/失败任务行并清理 .failed/.verify/.rc（禁删运行中，支持 --cascade-after 与 --dry-run）")
    p_rm.add_argument("host", help="目标主机 id 或共有池入口")
    p_rm.add_argument("jobs", help="清单文件名（相对 root）")
    p_rm.add_argument("--project", help="项目 id（缺省取当前目录 monitor.toml 的 id）")
    p_rm.add_argument("-c", "--config", help="项目配置文件（缺省 monitor.toml）")
    p_rm.add_argument("--job", action="append", dest="job_names", required=True, help="要移除的任务名（可多次指定）")
    p_rm.add_argument("--cascade-after", action="store_true", dest="cascade_after", help="在远端锁内级联移除同清单未完成的 after= 传递下游（不含 afterany= 与已完成 .done）")
    p_rm.add_argument("--dry-run", action="store_true", dest="dry_run", help="仅预览将移除的任务与状态标记，不写盘、不记审计")
    p_rm.add_argument("--root", help="清单所在目录（同主机多条同名清单时必写）")
    p_rm.add_argument("--json", action="store_true", help="输出原始 JSON")

    p_mv = sub.add_parser("move", help="同项目跨清单/跨主机安全挪行，或同清单内单锁原子重排（省 --before 置尾）")
    p_mv.add_argument("--project", help="项目 id（缺省取当前目录 monitor.toml 的 id）")
    p_mv.add_argument("-c", "--config", help="项目配置文件（缺省 monitor.toml）")
    p_mv.add_argument("--from", dest="src", required=True, help="源清单：<host|pool|pool:<id>>:<jobs>")
    p_mv.add_argument("--to", dest="dst", required=True, help="目标清单：<host|pool|pool:<id>>:<jobs>")
    p_mv.add_argument("--job", action="append", dest="job_names", required=True, help="要挪动的任务名（可多次指定）")
    p_mv.add_argument("--from-root", dest="from_root", help="源清单目录（同主机多条同名清单时必写）")
    p_mv.add_argument("--to-root", dest="to_root", help="目标清单目录（同主机多条同名清单时必写）")
    p_mv.add_argument("--before", help="插在目标清单指定未跑任务名之前")
    p_mv.add_argument("--json", action="store_true", help="输出原始 JSON")

    p_par = sub.add_parser("par", help="原子调整已登记清单头部并行数（# labmon: par=N）")
    p_par.add_argument("host", help="目标主机 id 或共有池入口（如 29、pool、pool:gpu）")
    p_par.add_argument("jobs", help="清单文件名（相对 root，如 jobs.txt）")
    p_par.add_argument("par", type=int, help="目标并行数（1..32 的正整数）")
    p_par.add_argument("--project", help="项目 id（缺省取当前目录 monitor.toml 的 id）")
    p_par.add_argument("-c", "--config", help="项目配置文件（缺省 monitor.toml）")
    p_par.add_argument("--root", help="清单所在目录（同主机多条同名清单时必写）")
    p_par.add_argument("--json", action="store_true", help="输出原始 JSON")

    p_new = sub.add_parser("new", help="受控新建清单与配套 .env 并自动完成 worker add 登记")
    p_new.add_argument("host", help="目标主机 id 或共有池入口（如 29、pool、pool:gpu）")
    p_new.add_argument("jobs", help="新清单文件名（相对 root，必须以 .txt 结尾，如 queues/gpu_29.txt）")
    p_new.add_argument("--env-from", dest="env_from", help="复用同项目已有清单的 .env（如 jobs.txt 或 29:jobs.txt），自动生成独立 QUEUE_STATE/QUEUE_LOGS")
    p_new.add_argument("--par", type=int, default=1, help="初始并行数（1..32，默认 1）")
    p_new.add_argument("--root", help="新清单所在项目根目录（未指定时优先继承 --env-from 或项目唯一目录）")
    p_new.add_argument("--project", help="项目 id（缺省取当前目录 monitor.toml 的 id）")
    p_new.add_argument("-c", "--config", help="项目配置文件（缺省 monitor.toml）")
    p_new.add_argument("--stop", choices=["boundary", "term"], help="登记时的停止策略（缺省 boundary）")
    p_new.add_argument("--json", action="store_true", help="输出原始 JSON")

    p_kill = sub.add_parser("kill", help="受控终止单个运行中任务（进程组 SIGTERM→SIGKILL，默认写 .failed；--requeue 作废重排）")
    p_kill.add_argument("host", help="目标主机 id 或共有池入口（如 29、pool、pool:gpu）")
    p_kill.add_argument("job", help="要终止的运行中任务名")
    p_kill.add_argument("--project", help="项目 id（缺省取当前目录 monitor.toml 的 id）")
    p_kill.add_argument("-c", "--config", help="项目配置文件（缺省 monitor.toml）")
    p_kill.add_argument("--requeue", action="store_true", help="按作废重排（不写 .failed，腾出槽位后重新排队）")
    p_kill.add_argument("--root", help="清单所在目录（同主机/池多条目录跑同名任务时消歧）")
    p_kill.add_argument("--json", action="store_true", help="输出原始 JSON")

    p_retry = sub.add_parser("retry", help="受控重跑失败或待核验任务（锁内校验无环、删 .failed/.verify/.rc 并唤醒休眠清单）")
    p_retry.add_argument("host", help="目标主机 id 或共有池入口（如 29、pool、pool:gpu）")
    p_retry.add_argument("jobs", help="清单文件名（相对 root，如 jobs.txt）")
    p_retry.add_argument("--project", help="项目 id（缺省取当前目录 monitor.toml 的 id）")
    p_retry.add_argument("-c", "--config", help="项目配置文件（缺省 monitor.toml）")
    p_retry.add_argument("--job", action="append", dest="job_names", help="要重跑的失败或待核验任务名（可多次指定）")
    p_retry.add_argument("--all-failed", action="store_true", dest="all_failed", help="重跑该清单中全部未运行、未完成的失败任务（不含待核验的：先核对输出再逐个 --job）")
    p_retry.add_argument("--force", action="store_true",
                         help="算力池共享清单里所在主机失联满 10 分钟或已归还的认领行：确认那台不在跑了，收回重排（那台回来时这份结果作废并停下）")
    p_retry.add_argument("--root", help="清单所在目录（同主机多条同名清单时必写）")
    p_retry.add_argument("--json", action="store_true", help="输出原始 JSON")

    p_log = sub.add_parser("log", help="读取已登记队列下指定任务的受限日志尾部")
    p_log.add_argument("host", help="目标主机 id 或共有池入口（如 mac-dev、29、pool）")
    p_log.add_argument("jobs", help="清单相对路径（如 jobs/gpu.txt）")
    p_log.add_argument("job", help="任务名")
    p_log.add_argument("--project", help="项目 id（缺省取当前目录 monitor.toml 的 id）")
    p_log.add_argument("-c", "--config", help="项目配置文件（缺省 monitor.toml）")
    p_log.add_argument("--root", help="清单目录绝对路径（同名清单歧义时指定）")
    p_log.add_argument("-n", "--lines", type=int, default=200, help="读取末尾行数（1..1000，缺省 200）")
    p_log.add_argument("--json", action="store_true", help="输出结构化 JSON")

    a = ap.parse_args(argv)
    pid = _queue_project(a.project, a.config)
    if not pid:
        return 3

    if a.sub == "ls":
        q = urlencode({k: v for k, v in (("project", pid), ("host", a.host), ("jobs", a.jobs), ("root", a.root)) if v})
        r = _call("GET", f"/api/queue/ls?{q}")
        if isinstance(r, int):
            return r
        if a.json:
            print(json.dumps(r, ensure_ascii=False, indent=2))
        else:
            sys.stdout.write(r.get("out") or "")
        return 0

    if a.sub == "add":
        if bool(a.lines) == bool(a.stdin):
            ap.error("queue add 必须二选一指定 --line \"...\" 或 --stdin")
        if a.stdin:
            lines = [ln.strip() for ln in sys.stdin.read().splitlines() if ln.strip() and not ln.lstrip().startswith("#")]
            if not lines:
                ap.error("--stdin 未读到有效任务行")
        else:
            lines = list(a.lines)
        body = {"project": pid, "host": a.host, "jobs": a.jobs, "lines": lines,
                **({"root": a.root} if a.root else {}), **({"before": a.before} if a.before else {})}
        r = _call("POST", "/api/queue/add", body)
        if isinstance(r, int):
            return r
        if a.json:
            print(json.dumps(r, ensure_ascii=False, indent=2))
        else:
            sys.stdout.write(r.get("out") or "")
        return 0

    if a.sub == "rm":
        body = {
            "project": pid, "host": a.host, "jobs": a.jobs, "names": a.job_names,
            **({"cascade_after": True} if a.cascade_after else {}),
            **({"dry_run": True} if a.dry_run else {}),
            **({"root": a.root} if a.root else {}),
        }
        r = _call("POST", "/api/queue/rm", body)
        if isinstance(r, int):
            return r
        if a.json:
            print(json.dumps(r, ensure_ascii=False, indent=2))
        else:
            sys.stdout.write(r.get("out") or "")
        return 0

    if a.sub == "move":
        try:
            fh, fj = parse_queue_target(a.src)
            th, tj = parse_queue_target(a.dst)
        except ValueError as e:
            ap.error(str(e))
        body = {
            "project": pid, "from_host": fh, "from_jobs": fj, "to_host": th, "to_jobs": tj,
            "names": a.job_names,
            **({"from_root": a.from_root} if a.from_root else {}),
            **({"to_root": a.to_root} if a.to_root else {}),
            **({"before": a.before} if a.before else {}),
        }
        r = _call("POST", "/api/queue/move", body)
        if isinstance(r, int):
            return r
        if a.json:
            print(json.dumps(r, ensure_ascii=False, indent=2))
        else:
            sys.stdout.write(r.get("out") or "")
        return 0

    if a.sub == "par":
        body = {"project": pid, "host": a.host, "jobs": a.jobs, "par": a.par,
                **({"root": a.root} if a.root else {})}
        r = _call("POST", "/api/queue/par", body)
        if isinstance(r, int):
            return r
        if a.json:
            print(json.dumps(r, ensure_ascii=False, indent=2))
        else:
            sys.stdout.write(r.get("out") or "")
        return 0

    if a.sub == "new":
        body = {
            "project": pid, "host": a.host, "jobs": a.jobs, "par": a.par,
            **({"env_from": a.env_from} if a.env_from else {}),
            **({"root": a.root} if a.root else {}),
            **({"stop": a.stop} if a.stop else {}),
        }
        r = _call("POST", "/api/queue/new", body)
        if isinstance(r, int):
            return r
        if a.json:
            print(json.dumps(r, ensure_ascii=False, indent=2))
        else:
            sys.stdout.write(r.get("out") or "")
        return 0

    if a.sub == "kill":
        body = {
            "project": pid, "host": a.host, "job": a.job,
            **({"requeue": True} if a.requeue else {}),
            **({"root": a.root} if a.root else {}),
        }
        r = _call("POST", "/api/queue/kill", body)
        if isinstance(r, int):
            return r
        if a.json:
            print(json.dumps(r, ensure_ascii=False, indent=2))
        else:
            sys.stdout.write(r.get("out") or "")
        return 0

    if a.sub == "retry":
        if bool(a.job_names) == bool(a.all_failed):
            ap.error("queue retry 必须二选一指定 --job <名> 或 --all-failed")
        if a.force and not a.job_names:
            ap.error("--force 只能和 --job 一起用")
        body = {
            "project": pid, "host": a.host, "jobs": a.jobs,
            **({"names": list(a.job_names)} if a.job_names else {"all_failed": True}),
            **({"force": True} if a.force else {}),
            **({"root": a.root} if a.root else {}),
        }
        r = _call("POST", "/api/queue/retry", body)
        if isinstance(r, int):
            return r
        if a.json:
            print(json.dumps(r, ensure_ascii=False, indent=2))
        else:
            sys.stdout.write(r.get("out") or "")
        return 0

    if a.sub == "log":
        qs = [f"project={quote(pid, safe='')}", f"host={quote(a.host, safe='')}",
              f"jobs={quote(a.jobs, safe='')}", f"job={quote(a.job, safe='')}", f"lines={int(a.lines)}"]
        if a.root:
            qs.append(f"root={quote(a.root, safe='')}")
        r = _call("GET", "/api/queue/log?" + "&".join(qs))
        if isinstance(r, int):
            return r
        if a.json:
            print(json.dumps(r, ensure_ascii=False, indent=2))
        else:
            sys.stdout.write(r.get("text") or "")
        return 0
    return 2


def cmd_skill(argv: list[str]) -> int:
    """labmon skill status|sync：体检或修复固定入口与各客户端的 lab-experiments skill 入口（#335）。"""
    ap = argparse.ArgumentParser(prog="labmon skill", description="检查或同步各客户端的 lab-experiments skill 入口")
    sub = ap.add_subparsers(dest="sub", required=True)
    sub.add_parser("status", help="只读体检固定入口与各客户端 skill 入口状态")
    sp = sub.add_parser("sync", help="补齐缺失入口并自动修复断链（--force 可一键覆盖旧副本或外部软链）")
    sp.add_argument("--force", action="store_true", help="一键覆盖旧副本目录或指向其他位置的软链，使其指向当前固定入口")
    a = ap.parse_args(argv)
    if a.sub == "status":
        if not dist.installed():
            print("[labmon] 当前为源码仓库直跑模式（未走看板 wheel 安装）；以下为各入口现状：")
        for line in dist.skill_status_lines():
            print(f"[labmon] {line}")
        return 0
    if not dist.installed():
        print("[labmon] 当前为源码仓库直跑模式，不经固定入口同步；请将客户端 skills 目录软链到仓库的 skills/lab-experiments。", file=sys.stderr)
        for line in dist.skill_status_lines():
            print(f"[labmon] {line}")
        return 3
    for note in dist.ensure_skill(force=a.force):
        print(f"[labmon] {note}")
    for line in dist.skill_status_lines():
        print(f"[labmon] {line}")
    return 0


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    dist.hold_version()                                # 看板装的：这版在用，别的命令更新时不删它（#18）
    if argv in (["--version"], ["-V"]):
        print(f"labmon {dist.version()}")
        return 0
    if argv[:1] and argv[0] in OVR:
        return cmd_override(argv)
    if argv[:1] == ["host"]:
        return cmd_host(argv[1:])
    if argv[:1] == ["borrow"]:
        return cmd_borrow(argv[1:])
    if argv[:1] == ["user"]:
        return cmd_user(argv[1:])
    if argv[:1] == ["server"]:
        return cmd_server(argv[1:])
    if argv[:1] == ["secret"]:
        return cmd_secret(argv[1:])
    if argv[:1] == ["backup"]:
        return BK.cli(argv[1:])
    if argv[:1] == ["login"]:
        lp = argparse.ArgumentParser(prog="labmon login", description="输看板账号的口令换一个令牌，存进 client.toml 旁边的 client.token（权限 600）")
        lp.add_argument("--name", help="看板账号（缺省现问）")
        lp.add_argument("--admin", action="store_true", help="另建 1 小时的 admin 令牌（admin.token）：借卡、归还主机、drain、worker start|stop|limit 用")
        la = lp.parse_args(argv[1:])
        return client.login(la.name, la.admin)
    if argv[:1] == ["report"]:
        return cmd_report(argv[1:])
    if argv[:1] == ["notify"]:
        return cmd_notify(argv[1:])
    if argv[:1] == ["colab"]:
        return cmd_colab(argv[1:])
    if argv[:1] == ["queue"]:
        return cmd_queue(argv[1:])
    if argv[:1] and argv[0] in READS:
        return cmd_read(argv)
    if argv[:1] == ["update"]:
        up = argparse.ArgumentParser(prog="labmon update", description="从看板下载新版并更新命令行")
        up.add_argument("--force-skill", action="store_true", help="一键覆盖旧副本或指向其他位置的客户端 skill 入口，使其指向当前固定入口")
        ua = up.parse_args(argv[1:])
        return client.update(force_skill=ua.force_skill)
    if argv[:1] == ["skill"]:
        return cmd_skill(argv[1:])
    if argv[:1] == ["url"]:
        up = argparse.ArgumentParser(prog="labmon url", description="看板入口链接（服务端配置了推模式边缘入口时一并输出 Colab LABMON_URL）")
        up.add_argument("project", nargs="?", help="项目 id（省略时输出看板根地址）")
        up.add_argument("--json", dest="as_json", action="store_true", help="以 JSON 输出 urls、ephemeral_urls 与 labmon_url")
        ua = up.parse_args(argv[1:])
        try:
            info = client.url_info(ua.project)
        except ConfigError as e:
            print(f"[labmon] {e}", file=sys.stderr)
            return 3
        if ua.as_json:
            print(json.dumps(info, ensure_ascii=False, indent=1))
        else:
            for u in info["urls"]:
                print(u)
            suf = f"/p/{ua.project}/" if ua.project else ""
            local_roots = {
                (u[:-len(suf)] if suf and u.endswith(suf) else u).rstrip("/")
                for u in info["urls"]
            }
            extra_pub = any(
                u not in local_roots
                for u in (info["labmon_url"].split(",") if info["labmon_url"] else [])
            )
            if info["ephemeral_urls"] or extra_pub:
                print(f"推模式入口（Colab LABMON_URL）：{info['labmon_url']}")
        return 0
    ap = argparse.ArgumentParser(prog="labmon", description="本机各项目在实验室 GPU 服务器上跑实验的统一工具（看板、worker、组内服务器）", epilog=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-V", "--version", action="version", version=f"labmon {dist.version()}", help="显示当前客户端版本并退出")
    # pause 等临时指令、borrow、user、server、secret、backup、login、url、update、skill、status、disk、records 有自己的参数解析（上面先截走），列在这里只为 --help 能看到
    ap.add_argument("cmd", choices=["collect", "render", "check", "serve", "wait", "service", "host", "worker", "queue", "project", "fleet", "notify", "hostcheck", *OVR, "borrow", "user",
                                    "server", "secret", "backup", "login", "url", "update", "skill", "report", "colab", *READS],
                    help="见下面的用法；pause / resume / focus / unfocus / drain / undrain / borrow / user / server / secret / backup / login / colab / status / disk / records 各有自己的 --help")
    ap.add_argument("sub", nargs="?", choices=["install", "add", "status", "restart", "stop", "list", "return", "restore", "start", "rm", "init", "limit", "probe", "boot", "import", "fit", "clean", "reset-hist",
                                               "archive", "push", "pull"],
                    help="service 的动作（install/status/restart/stop），host 的动作（list/return/restore/add/edit/test/key/rm），"
                         "worker 的动作（start/stop/status/add/rm/limit/fit/clean/reset-hist），project 的动作（push/pull/init/archive/restore），fleet 的动作（status/probe/boot/import）")
    ap.add_argument("target", nargs="?", help="host / worker / fleet 的主机 id；project init 的主机或算力池（<主机|pool|pool:<id>>）；project archive / restore 的项目 id；notify test 的文字")
    ap.add_argument("rest", nargs="*", help="worker add / rm 的 ROOT JOBS；worker fit 的任务名；project init 的项目名；fleet import 的 Json 文件")
    ap.add_argument("--gpus", help="worker add：这条队列只用这些卡（nvidia-smi 序号，逗号分隔）")
    ap.add_argument("--project", help="worker add / reset-hist 必写（worker clean 可选）：看板的项目 id（monitor.toml 里的 id；pause、focus、借卡的“只给谁用”都按它认）")
    ap.add_argument("--tag", help="worker reset-hist：按任务 tag 重置历史资源峰值与 OOM 下限（与 --all-tags 互斥）")
    ap.add_argument("--name", help="worker reset-hist：按任务名或去种子前缀重置历史资源峰值与 OOM 下限（与 --all-tags 互斥）")
    ap.add_argument("--all-tags", dest="all_tags", action="store_true", help="worker reset-hist：按项目一键重置全部历史资源峰值与 OOM 下限（与 --tag/--name 互斥）")
    ap.add_argument("--stop", help="worker add：暂停时怎么停：boundary（缺省）/ term / file:<相对 ROOT 的路径>")
    ap.add_argument("--par", type=int, help=f"worker add：登记后通过唯一 op_queue_par 写入清单头 # labmon: par=N（1..{PAR_MAX} 正整数，不读 .env）")
    ap.add_argument("--list", action="store_true", help="worker fit：位置参数是 ROOT JOBS，看这条清单还会跑的行能在共用 worker 目录的几台在用主机上再开几条车道（要 --project）")
    ap.add_argument("--cache", action="store_true", help="worker clean：仅清理自管缓存（<LOCAL>/cache）")
    ap.add_argument("--scratch", action="store_true", help="worker clean：仅清理已结束任务的临时目录（<LOCAL>/jobs）")
    ap.add_argument("--dry-run", dest="dry_run", action="store_true", help="worker clean：仅列出可清理项，不删文件（默认行为）")
    ap.add_argument("--yes", action="store_true", help="worker clean：显式确认实际删除自管缓存/临时目录（绝不碰 projects/ 产物）")
    ap.add_argument("--at", help="host return 的归还时间（缺省为现在）：2026-11-04 18:40、11-04 18:40、18:40、明天 9:00，写进清单的是带年份的")
    ap.add_argument("--now", action="store_true", help="host return 借来的组内服务器：正在跑的按各自的停法停下，不等跑完")
    ap.add_argument("-c", "--config", action="append", help="项目目录里的配置文件（缺省 monitor.toml）")
    ap.add_argument("--probe", action="store_true", help="check：打印各主机的完整探针规格 JSON")
    ap.add_argument("--out", help="render 的输出目录（缺省看板上这个项目的输出目录）")
    ap.add_argument("--admin", action="store_true", help="使用 labmon login --admin 建的管理员令牌（project push 改 [[hosts]]/[[queues]] 或管理员 worker start/stop/limit 时用）")
    ap.add_argument("--job", action="append", help="wait：同时等这个任务跑完（可多次、也可逗号分隔；写法同清单 after=，别的项目的写 项目/任务）")
    ap.add_argument("--take", action="store_true", help="wait：改由本会话等这个项目（另一个会话正挂着的 wait 下一轮退出，#142）")
    ap.add_argument("--interval", type=int, help="serve / service install 的采集间隔（秒，缺省取配置）")
    ap.add_argument("--port", type=int, help=f"serve 的端口（缺省 {PORT}）")
    ap.add_argument("--public-port", type=int, help="serve / service install：另起公网入口（只绑 127.0.0.1，给隧道接；平台操作不在这里做）；service install 写 0 去掉")
    a = ap.parse_args(argv)
    configs = a.config or ["monitor.toml"]
    if (a.job or a.take) and a.cmd != "wait":
        ap.error("--job、--take 只用于 wait")
    if a.probe and a.cmd != "check":
        ap.error("--probe 只用于 check")
    if a.out and a.cmd != "render":
        ap.error("--out 只用于 render（collect 由看板采，写看板上这个项目的输出目录）")
    if a.cmd == "hostcheck":
        if a.sub or a.target:
            ap.error("用法：labmon hostcheck")
        from . import hostcheck
        return hostcheck.cli()
    if a.cmd == "fleet":
        if a.sub not in (None, "status", "probe", "boot", "import") or (a.sub in ("probe", "import") and not a.target) \
                or (a.sub == "import" and len(a.rest) != 1):
            ap.error("用法：labmon fleet [status [id]] | probe <id> | boot [id] | import <id> <Json 文件>")
        try:
            if a.sub == "boot":
                return FO.show_boot(a.target)
            if a.sub == "import":
                e = FO.import_json(a.target, Path(a.rest[0]).expanduser().read_text(encoding="utf-8"))
                print(f"[labmon] 已存 {a.target} 的开机参数：{e.get('image')}，端口 {e.get('ports')}，{e.get('cpu')} 核 / {e.get('memory')} GB")
                return 0
            return FV.show(a.target, probe=a.sub == "probe")
        except PlatformError as e:
            print(f"[labmon] {e}", file=sys.stderr)
            return 2
        except ConfigError as e:
            print(f"[labmon] {e}", file=sys.stderr)
            return 3
    if a.cmd == "project":
        if a.sub in ("push", "pull"):
            if a.target or len(configs) > 1:
                ap.error(f"用法：labmon project {a.sub} [-c monitor.toml]")
            try:
                print("[labmon] " + (PS.push(configs[0], admin=a.admin) if a.sub == "push" else PS.pull(configs[0])), flush=True)
                return 0
            except (ConfigError, PJ.Refused) as e:
                print(f"[labmon] {e}", file=sys.stderr)
                return 3
            except client.Unreachable as e:
                print(f"[labmon] {e}", file=sys.stderr)
                return 2
        if a.sub not in ("init", "archive", "restore") or not a.target or len(a.rest) > (a.sub == "init"):
            ap.error("用法：labmon project push|pull [-c monitor.toml] | labmon project init <主机|pool|pool:<id>> [项目名] | labmon project archive|restore <项目 id>")
        if a.sub == "init":
            return client.run("POST", "/api/project/init", {"host": a.target, "name": a.rest[0] if a.rest else None}, ap=ap)
        r = _call("POST", f"/project/{a.sub}", {"project": a.target})
        if isinstance(r, int):
            return r
        print("[labmon] " + r["msg"], flush=True)
        return 0
    if a.cmd == "worker":
        if a.sub not in WORKER_ACTS or not a.target:
            ap.error("用法：labmon worker start|stop|status <主机> | labmon worker add <主机> ROOT JOBS --project <项目 id> [--gpus 0] [--par N]"
                     " | labmon worker rm <主机> ROOT JOBS | labmon worker limit <主机> tag=N | labmon worker fit <主机> 任务名… [--project <项目 id>]"
                     " | labmon worker fit <主机> ROOT JOBS --list --project <项目 id>"
                     " | labmon worker clean <主机|pool[:<池id>]> [--project <项目 id>] [--cache] [--scratch] [--dry-run] [--yes]"
                     " | labmon worker reset-hist <主机|pool|all> --project <项目 id> (--tag <tag> | --name <任务名或前缀> | --all-tags)")
        if a.list and (a.sub != "fit" or len(a.rest) != 2 or not a.project):
            ap.error("--list 只用于 worker fit：labmon worker fit <主机> ROOT JOBS --list --project <项目 id>")
        if (a.cache or a.scratch or a.dry_run or a.yes) and a.sub != "clean":
            ap.error("--cache、--scratch、--dry-run、--yes 只用于 worker clean")
        if (a.tag or a.name or a.all_tags) and a.sub != "reset-hist":
            ap.error("--tag、--name、--all-tags 只用于 worker reset-hist")
        if a.par is not None:
            if a.sub != "add":
                ap.error("--par 只用于 worker add")
            if a.par < 1 or a.par > PAR_MAX:
                ap.error(f"--par 必须是 1..{PAR_MAX} 的正整数")
        if a.sub == "clean" and a.rest:
            ap.error("worker clean 不接受额外位置参数：labmon worker clean <主机|pool[:<池id>]> [--project <项目 id>] [--cache] [--scratch] [--yes]")
        if a.sub == "reset-hist":
            if a.rest:
                ap.error("worker reset-hist 不接受额外位置参数：labmon worker reset-hist <主机|pool|all> --project <项目 id> (--tag <tag> | --name <任务名或前缀> | --all-tags)")
            if not a.project:
                ap.error("worker reset-hist 需要 --project <项目 id>（monitor.toml 里的 id）")
            if a.all_tags and (a.tag or a.name):
                ap.error("worker reset-hist 的 --all-tags 与 --tag / --name 互斥，请勿同时指定")
            if not (a.tag or a.name or a.all_tags):
                ap.error("worker reset-hist 需要指定 --tag、--name 或 --all-tags（防止误清全项目历史）")
            return client.run("POST", "/api/worker/reset-hist", {
                "host": a.target, "args": [], "project": a.project, "tag": a.tag, "name": a.name,
                **({"all_tags": True} if a.all_tags else {}),
            }, ap=ap)
        if a.sub == "fit" and not a.rest:
            ap.error("worker fit 需要任务名")
        if a.sub in ("add", "rm") and len(a.rest) != 2:
            ap.error(f"worker {a.sub} 需要 ROOT JOBS")
        if a.sub == "add" and not a.project:            # worker 缺省取共享盘目录名，与看板的项目 id 常不一样：暂停、优先、借卡的“只给谁用”就对不上
            ap.error("worker add 需要 --project <项目 id>（monitor.toml 里的 id）")
        use_admin = a.admin or (a.sub in ("start", "stop", "limit") and client.has_valid_admin_token())
        return client.run("POST", f"/api/worker/{a.sub}", {"host": a.target, "args": a.rest, "gpus": a.gpus, "project": a.project, "stop": a.stop,
                                                           **({"par": a.par} if a.par is not None else {}),
                                                           **({"list": True} if a.list else {}),
                                                           **({"cache": a.cache, "scratch": a.scratch, "dry_run": a.dry_run, "yes": a.yes} if a.sub == "clean" else {})},
                          admin=use_admin, ap=ap)
    if a.cmd == "serve":                              # -c 只给迁移用（可删：#161 部署后 labmon service install 去掉了 plist 里的 -c 就删）
        return serve(a.port or PORT, a.interval, a.public_port or None, legacy=a.config or [])
    if a.cmd == "service":
        if a.config:
            ap.error("service 不再带 -c：项目用 labmon project push 登记、labmon project archive 收起")
        fn = {"install": lambda: S.install(a.port, a.interval, a.public_port),
              "status": S.status, "restart": S.restart, "stop": S.stop}.get(a.sub or "status")
        if fn is None:
            ap.error("用法：labmon service install [--port P] [--public-port Q] [--interval 秒] | labmon service status|restart|stop")
        return fn()
    if len(configs) > 1:
        ap.error(f"{a.cmd} 只认一个 -c（给了 {len(configs)} 个）")
    if a.cmd == "check":
        return cmd_check(configs[0], probe=a.probe)
    if a.cmd == "collect":
        return cmd_collect(configs[0])
    if a.cmd == "render":                             # 看板服务那台机器上：只用上次的快照重新渲染（改页面时用）
        try:
            pid = brief(configs[0])["id"]
        except ConfigError as e:
            print(f"[labmon] 配置错误：{e}", file=sys.stderr)
            return 3
        out = Path(a.out or PJ.out_dir(pid)).expanduser()
        snap = load_json(out / "snapshot.json", None)
        if snap is None:
            print(f"[labmon] {out / 'snapshot.json'} 不存在，先跑一次 collect", file=sys.stderr)
            return 2
        print(C.render(snap, out))
        return 0
    return cmd_wait(configs[0], jobs=[x.strip() for v in a.job or [] for x in v.split(",") if x.strip()], take=a.take)


if __name__ == "__main__":
    sys.exit(main())

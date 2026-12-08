"""本地看板服务：一个进程里定时采集（每个项目一个线程），并用 HTTP 提供页面。

    labmon serve [--port 8765] [--public-port P]

- 项目从登记加载（<状态根>/projects/<id>/，projects.py，#161）：labmon project push 登记、archive 收起；运行中每轮全局采集前对齐（Server.sync），
  经接口推上来的当场加上。以前 launchd plist 里的 -c 只在升级那次迁移用（projects.adopt）。

- 两个入口（#160），都只绑 127.0.0.1：内网入口（--port，Server，持有项目、采集线程与组内服务器这些状态）；
  给了 --public-port 另起公网入口（Listener，给隧道接，共用内网入口的状态）。平台操作按账号许可，部署等纯内网路由用 ROUTES 的 lan，公网入口回 404。
- 一律要登录（users.py）：浏览器用账号口令换会话（Cookie labmon_s），命令行与脚本用令牌（Authorization: Bearer）；没有“来自本机就放行”。
  鉴权只经 Handler._allow：按路由表要的作用域、是否只给管理员调 users.check。没登录的页面 302 到 login?next=…，JSON 回 401。
- 普通用户（本单元只读）看不到组内服务器：/fleet/* 一律 403；/、/overview.json、/records.json 去掉组内相关的部分（users.view、users.visible）。
- 页面仍照常写到各项目输出目录（projects.out_dir）的 index.html，file:// 打开作为后备（只读）；看板服务发页面时把 ME（users.me）填进去。
- 配置文件改动后，下一轮采集自动重读（不用重启服务）。
- 防跨站（Handler._gate，#158）：Host 只认 127.0.0.1、localhost 加这个入口的端口，不认的 403；
  POST、PUT 都要 Content-Type: application/json（没请求体的也带，写 {}），否则 415；带了 Sec-Fetch-Site 的只认 same-origin、none，否则 403。

账号（JSON 进出，都过 _gate；详见 docs/api.md）：
    GET  /login             登录页（不要登录；已登录的直接回 next）
    GET  /healthz           探活（不要登录，#165）：只回 {ok, primary, last_collect, maint_until}，给 TX 的看门狗
    POST /api/login {"name", "password"}、/api/setup {"name", "code", "password"}（用设置码设口令）、/api/logout：成功种、清会话 Cookie
    GET  /api/me            我是谁：名字、角色、作用域、入口、能不能做平台操作（ops）与写操作（write）；浏览器会话另有自己的会话与令牌
    POST /api/password {"old", "new"}、/api/tokens/add {"name", "scopes"}（回原文，只这一次）、/api/revoke {"id"}（自己的会话或令牌）：只认浏览器会话
    GET  /api/users、POST /api/users/add {"name", "person", "admin", "ssh_setup"?}（person 是已登记的组内人员；回设置码）、role {"name", "admin"}、
                            ssh-setup {"name", "enabled"}、public-ops {"name", "enabled"}、
                            reset {"name"}（回设置码；这人的会话与令牌一并失效，#18）、revoke {"name", "id"?}、remove {"name"}：管理员，只在内网入口（#17）

部署（#164，deploy.py；管理员的 deploy 作用域）：
    GET  /api/admin/deploy[?diag=1]  只在内网入口：在跑的提交（commit）、checkout 现在的（head）、启动时刻、正在做的平台操作（busy）、这次启动以来日志里的 Traceback；带 diag=1 另附轻量只读进程自诊 diag（#536）
    POST /api/admin/deploy {"bundle": git bundle 的 base64}  只在内网入口：快进 checkout 的 main（不是快进、平台操作在做时 409），改了代码的等平台操作做完后重启
    POST /api/deploy/tell {"commit", "commits"?, "files"?, "restart"?, "worker"?, "projects"?}  只在内网入口（仅主服务，#275）：部署验收通过后经 records.tell 通知未归档活跃实验会话
    POST /api/report/deployed {"before"}  只在内网入口（仅主服务，#657）：部署核对通过后把 before 之前标为已修复的问题报告推进为已部署、告诉报告人，回待处理条数
    POST /api/worker/start {"host"}  双路径鉴权（#483）：管理员限内网入口 + deploy/admin 作用域，普通用户限本人名下独立外部主机（不限入口），回 {"rc", "out"}
    GET  /api/me 另带 commit、started：在跑的代码是哪个提交、何时启动

项目配置（#161，projects.py；docs/api.md）：
    GET  /api/project/<id>/config   看板上的配置 {id, ver, text, files, archived}，头里 ETag: "<ver>"（read）；没登记 404
    PUT  /api/project/<id>/config {"text", "files": {done_when 的路径: 内容或 null}}，头 If-Match: "<上次同步的版本>"（project）：
                            第一次推就是登记（不用 If-Match）；已登记的没带 428、对不上 412（回 {"error", "ver"}）、已归档 409、校验不过 400；
                            改了 [[hosts]]、[[queues]]（projects.GUARDED）要平台操作的权限（admin 作用域、入口获准），不然 403；成功回 {id, ver, created, changed, msg}
    GET  /api/project/<id>/status|disk|records[?host=&cat=&q=&limit=]   实验会话的只读命令（#52，api.status、api.disk、api.records；read，普通用户只看自己的项目）：
                            回 {rc, out, err, data}，命令行打 out，--json 打 data（status 是项目快照原样、disk 是 disk.project_storage、records 是记录行）；没登记 404

路由：
    /                       全局调度页：各主机现读的容量与各任务用量（读 worker 的状态，只读），并列出全部项目
    /intro.html             按需读取的图文版架构与算法介绍（复用仓库 docs/intro.html，须登录）
    /overview.json          全局页的数据，页面每 15 秒取一次
    POST /collect[?fresh]   立即重读一次各主机（project 或 deploy 作用域），返回全局快照；离上一轮不到 MIN_GAP 秒时不采，返回现有快照并带 "cached": true；
                            带 fresh（页面刚改了配置或状态）不受 MIN_GAP 限制，且等请求之后才开始的那一轮
    /p/<id>/                看板（id 是登记的项目 id）
    /p/<id>/snapshot.json   快照，页面每 15 秒取一次、原地更新
    /p/<id>/events.json     项目所用主机 30 天内的事件（时间线解释空档）与本项目的存储用量
    /records.json?cat=&host=&who=&q=&before=&limit=&cats=   记录（overview.records）：新的在前，before 往前翻页；返回 {"rows", "more", "cats"}
                                                       （带 cats 时 cats 是不分类、同样筛选下各分类的条数，记录页的选项卡用）
    POST /p/<id>/collect    立即采集一次，返回新快照；离上一轮不到 MIN_GAP 秒时不采，返回现有快照并带 "cached": true
    POST /renew/<主机>/<动作>  预备续租（见 renew.py；管理员、内网入口）：reserve、cancel（取消预备、恢复放行）。
                            续租本身与组内服务器一样走 POST /fleet/op/renew（ids 里放自用主机），「继续」走 ka
    /fleet/<id>.json        组内服务器一台（/fleet/* 只给管理员）近 7 天的探测曲线（打开这台的详情时取）
    /fleet/person/<名字>.json  人员详情：近 30 天逐日各状态的小时数、实验时利用率，按服务器的统计（打开这人的详情时取）
    POST /fleet/probe/<id>  立即探一次这一台（管理员、内网入口），返回新的组内服务器数据
    /fleet/op.json          组内服务器的平台操作：开机参数、上次核对结果、当前操作进度、人与池（操作时页面每 2 秒取一次）
    /fleet/plan.json?kind=&sid=&person=&pool=&spec= 开机/换人/换节点向导的预览：要提交的参数、挑出的端口、规格与本地能核对的各项（不连平台）
    POST /fleet/op/<动作>   平台操作（见 fleetops.py；管理员、入口获准）：captcha（取一张验证码，返回 {"code", "tok"}；要验证码的请求把输入的
                            code 与这张的 tok 一起带回，两个页面先后取过的不拿先取的那张去登录）、sync {"code", "tok"}、renew {"ids", "ack", "code", "tok"}、
                            ka {"ids"}（开保活，不碰平台）、off {"ids", "ack", "code", "tok"}（关机，可选自用主机）、
                            swap {"ids", "person", "ack", "code", "tok"}（换人，可选自用主机，也可换给自己）、
                            open {"pool", "person", "code", "tok"}（开机：在池里开新的；关了机的服务器已删掉登记，不收 ids，#632）、
                            person {"name", "image", "run_cmd", "note", "remove"}（存人的设置；镜像与启动命令都不给就是加入，不碰平台）、
                            defaults {"image", "run_cmd"}（新的人默认）、guard {"id", "on"} 或 {"idle_min", "watch_min"}（保活守护的开关与时间）、
                            disk {"dir", "owner"}（共享盘一级目录归给谁，owner 为空回到缺省）或 {"name", "limit"}（某人的提醒线，GiB；空去掉）、
                            keepalive {"id", "pid"}（把这台上这组负载认作保活：脚本写进主机清单，随后再探一次）、
                            borrow {"id", "until"（epoch 秒，可省）, "for"（项目列表，可省）, "ok"（已和对方说好）, "light"（对方在轻用也借）, "away"（对方说好约定时间前不用）, "from"}（借来用在后台跑、回操作进度，改约定直接回 {"msg"}，见 borrow.py；
                            id 是换给自己的自用主机时只记约定时间）、borrow_return {"id", "now", "cancel"}（要还：跑完就还，now 是正在跑的按停法停下；cancel 是撤销跑完就还）、
                            dismiss、logout
    POST /sched/<动作>      调度卡（project 作用域；改权重只给管理员）：weight {"project", "weight"（null 回到 1）}（写主机清单的 [sched.weight]）、
                            focus / pause {"project", "until"（epoch 秒，可省）}、unfocus / resume {"project"}（写主机清单的 [sched.focus] / [sched.pause]，
                            所有主机生效，同不带 --host 的 labmon focus / pause；暂停、恢复给那个项目的实验会话一条消息 records.tell）。成功回 {"msg"}；失败回 409 {"error"}
    POST /project/<动作>    项目的归档、恢复与配置（project 作用域，见 projects.py）：archive {"project"}（要求暂时没实验；移除登记、撤权重与指令、停止采集）、
                            restore {"project"}（加回采集，登记不恢复；告诉那个项目的实验会话）、
                            delete {"project", "revision"}（管理员，永久删除已确认的归档项目与看板缓存）、
                            config {"project", "set": {…}}（改项目的 monitor.toml 里页面能改的那几项，config.set_project；记一条配置改动、告诉实验会话，#122）、
                            compute {"project", "compute": null | [主机或 pool:<id>, …]}（设置项目级可用算力范围，projects.set_compute；写 meta.json 并经 records.tell 通知实验会话，#357）。
                            成功回 {"msg"}；不能做、没做完、校验不过回 409 {"error"}
    POST /reg/<动作>        队列登记（project 作用域，#95，#121 按主机成批）：move {"to", "items": [{"host", "root", "jobs", "project", "stop"}]}（逐条在 to 上 worker add：
                            别的主机上同一条清单的登记搬过来；--gpus 不带；尊重项目 compute_scope 硬约束）、rm {"host", "home", "project", "items": [{"root", "jobs"}]}（逐条 worker rm，已不在用的主机经在用主机代办；
                            有一条在这台上有任务在跑就整批拒绝）。成功回 {"msg"}；失败回 409 {"error"}（做了几条后失败的，error 里带已做的）。
                            做成的按项目给实验会话一条消息（records.tell → 全局快照的 wake）
"""
from __future__ import annotations

import base64
import gzip
import hashlib
import json
import math
import os
import re
import signal
import ssl
import sys
import threading
import time
import traceback
import zlib
from collections import Counter, OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import NamedTuple
from urllib.parse import parse_qs, quote, unquote, urlsplit

from . import agent as AG
from . import backup as BK
from . import borrow as B
from . import caps as CP
from . import collect as C
from . import deploy as DP
from . import disk as DK
from . import ephemeral as EP
from . import exthost as EH
from . import fleet as F
from . import fleetboot as FB
from . import fleetops as FO
from . import fleetview as FV
from . import hostcheck as HC
from . import lan as L
from . import lease as LS
from . import link as LK
from . import maint as MT
from . import overview as O
from . import platform as PF
from . import pool as PO
from . import projects as PJ
from . import queuectl as QCTL
from . import renew as R
from . import users as U
from . import waits as WT
from . import workerctl as W
from .worker import DOMAIN, queue_stop_path
from . import api as A
from . import client as CL
from .config import CLIENT_HEADER, COMMIT_HEADER, SKILL_CHANGED_HEADER, UI_VERSION_HEADER, server as server_conf
from . import dist as DI
from . import service as S
from .config import ALERT_KEYS, HOSTS_LOCK, ConfigError, active_hosts, all_hosts, cfg_spec, check_future, expand_pool_hosts, home_key, host_owner, host_pair, host_shared_users, hosts_file, is_entry, is_other_private_host, is_personal_host, is_pool_id, pool_home, pool_id_of, pools as list_pools, remove_pool, resolve_pool, save_pool, sched_ovr_text, set_fleet_auto, set_host_users, set_sched_ovr, set_weight, sources, \
    stale_limit, user_hosts, STALE_PAD_S, STALE_RUNS
from .records import (NotifyQuota, REPORT_BATCH, REPORT_KINDS, REPORT_TRIAGE_LABELS, REPORT_TRIAGE_STATUSES, ReportQuota, advance_reports,
                      log_events, project_host_events, records, records_sig, report, report_headers, tell, triage_report)
from .service import log, notify, rotate_log
from .state import cached_json, file_sig, snapshot, state_dir
from . import store as DB
from .store import usage_sig

OFFLINE = "本机不在内网：平台与各服务器都连不上，回到内网再操作"
MIN_GAP = 10                   # 两次“立即采集”至少相隔这么多秒，更频繁的请求直接返回现有快照（页面改了配置后的那次除外）
PUSH_AGAIN_S = 6 * 3600        # 推给项目主人的同一条告警，消失这么久以内又出现的不重推（#167）
GZIP_MIN_BYTES = 1024          # 小于此字节数不做 gzip 压缩（#460）
KEEP_ALIVE_TIMEOUT = 15        # HTTP/1.1 Keep-Alive 空闲连接读超时（秒，防闲置连接长期占死线程，#518）
COLLECT_HTTP_TIMEOUT = 45      # POST /collect 与 /p/<id>/collect 默认等待采集上限（秒，小于公网反代 60s 超时，#518）
COLLECT_FRESH_LAN_TIMEOUT = 90  # 内网入口 fresh=1 等待采集上限（秒，覆盖“当前轮 + 下一全新轮”，#524）
HTML_WRITE_EVERY_S = 600       # serve 常驻模式下离线 overview/index.html 与项目 out/index.html 节流写入间隔（秒，#518/#526）
_COMPRESSIBLE_TYPES = {"application/json", "application/javascript", "image/svg+xml"}
_ASSET_HASH_RE = re.compile(r"\.([0-9a-f]{12})\.(?:js|css)$")
_ASSETS_LOCK = threading.Lock()
_RESP_CACHE_LOCK = threading.Lock()
_OVERVIEW_CACHE_MAX = 24
_PROJ_SNAP_CACHE_MAX = 32
_HTML_CACHE_MAX = 24
_RECORDS_CACHE_MAX = 24
_EVENTS_RESP_CACHE_MAX = 32
_HOST_SERIES_CACHE_MAX = 48
_OVERVIEW_OCC_CACHE_MAX = 24
_DISK_DETAIL_CACHE_MAX = 16
# 预打包响应：(raw_or_none, gz_or_none, etag_raw, etag_gz_or_none)；>= GZIP_MIN_BYTES 时仅常驻 gz 省 ~88% 内存（#530）
_Packed = tuple[bytes | None, bytes | None, str, str | None]
# 全部响应缓存均按稳定逻辑键存储 (ver_sig, packed)，易变文件签名放进 ver_sig 原地覆写，杜绝过期快照堆积（#530）
_OVERVIEW_CACHE: OrderedDict[tuple, tuple[tuple, _Packed]] = OrderedDict()
# path -> (file_sig, packed, snap_title, hosts_tuple)
_PROJ_SNAP_CACHE: OrderedDict[str, tuple[tuple[int, int, int], _Packed, str | None, tuple[str, ...]]] = OrderedDict()
_HTML_CACHE: OrderedDict[tuple, tuple[tuple, _Packed]] = OrderedDict()
_RECORDS_CACHE: OrderedDict[tuple, tuple[tuple, _Packed]] = OrderedDict()
_EVENTS_RESP_CACHE: OrderedDict[tuple, tuple[tuple, _Packed]] = OrderedDict()
# 按需总览重字段只读响应缓存（#528/#530）：单机 24h 曲线、总览 7 天 occ、共享盘明细与趋势
_HOST_SERIES_CACHE: OrderedDict[tuple, tuple[tuple, _Packed]] = OrderedDict()
_OVERVIEW_OCC_CACHE: OrderedDict[tuple, tuple[tuple, _Packed]] = OrderedDict()
_DISK_DETAIL_CACHE: OrderedDict[tuple, tuple[tuple, _Packed]] = OrderedDict()
_INTRO_HTML_PATH = Path(__file__).resolve().parent.parent / "docs" / "intro.html"


def _intro_html_packed() -> _Packed | None:
    """按需读取并缓存仓库 docs/intro.html（单一来源，绝不内联进主看板，#757）。"""
    path = _INTRO_HTML_PATH
    if not path.is_file():
        return None
    sig = file_sig(path)
    if sig is None:
        return None
    key = ("intro_html", str(path))
    hit = _ver_cache_get(_HTML_CACHE, key, sig)
    if hit is not None:
        return hit
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    packed = _pack_response(raw)
    _ver_cache_put(_HTML_CACHE, key, sig, packed, _HTML_CACHE_MAX)
    return packed


def _lru_get(cache: OrderedDict, key):
    with _RESP_CACHE_LOCK:
        val = cache.get(key)
        if val is not None:
            cache.move_to_end(key)
        return val


def _lru_put(cache: OrderedDict, key, val, limit: int) -> None:
    with _RESP_CACHE_LOCK:
        cache[key] = val
        cache.move_to_end(key)
        while len(cache) > limit:
            cache.popitem(last=False)


def _ver_cache_get(cache: OrderedDict, key, ver_sig):
    """按稳定逻辑键与版本签名读取响应缓存（唯一实现，#530）：仅当版本签名一致时命中，避免易变签名进入 dict key。"""
    with _RESP_CACHE_LOCK:
        hit = cache.get(key)
        if hit is not None and hit[0] == ver_sig:
            cache.move_to_end(key)
            return hit[1]
        return None


def _ver_cache_put(cache: OrderedDict, key, ver_sig, val, limit: int) -> None:
    """按稳定逻辑键原地覆写 (ver_sig, val) 并维护 LRU 上限（唯一实现，#530）。"""
    with _RESP_CACHE_LOCK:
        cache[key] = (ver_sig, val)
        cache.move_to_end(key)
        while len(cache) > limit:
            cache.popitem(last=False)


def _pack_response(raw: bytes, *, etag_base: str | None = None) -> _Packed:
    """预计算强 ETag 与 gzip 压缩字节（#518/#530）：>= GZIP_MIN_BYTES 时仅常驻 gz（raw=None），小响应仅存 raw。"""
    base = etag_base or hashlib.sha256(raw).hexdigest()[:16]
    etag_raw = f'"{base}"'
    if len(raw) >= GZIP_MIN_BYTES:
        return None, gzip.compress(raw, compresslevel=5), etag_raw, f'"{base}-gzip"'
    return raw, None, etag_raw, None


def _packed_raw(packed: _Packed) -> bytes:
    """唯一解包辅助（#530）：小响应直接返回 raw，大响应按需解压 gz，供非 gzip 客户端 200 及未命中 HTML 缓存拼页使用。"""
    raw, gz = packed[0], packed[1]
    if raw is not None:
        return raw
    return gzip.decompress(gz) if gz is not None else b""


def _overview_cache_parts(who: U.Ident, snap_sig: tuple[int, int, int]) -> tuple[tuple, tuple]:
    """构造 /overview.json 响应缓存的 (稳定逻辑键, 易变版本签名)：覆盖所有影响 users.view(who, live_snapshot()) 的状态文件与权限维度。"""
    sd = state_dir()
    hf = hosts_file()
    lkey = (str(sd), str(hf), who.name, who.role)
    ver = (
        snap_sig,
        file_sig(hf),
        file_sig(U.path()),
        file_sig(PJ._file()),
        PJ.registry_sig(),
        EP.colab_sig(who.name),
        file_sig(LS._file()),
    )
    return lkey, ver


def _vis_cache_parts(who: U.Ident, snap_sig: tuple[int, int, int] | None = None) -> tuple[tuple, tuple]:
    """构造用户可见性的 (稳定逻辑键, 易变版本签名)（供 /records.json、/p/<id>/events.json 与总览按需只读接口共用，#524/#528/#530）。"""
    sd = state_dir()
    hf = hosts_file()
    ss = file_sig(sd / "snapshot.json") if snap_sig is None else snap_sig
    lkey = (str(sd), str(hf), who.name, who.role)
    ver = (
        ss,
        file_sig(hf),
        file_sig(U.path()),
        file_sig(PJ._file()),
        PJ.registry_sig(),
    )
    return lkey, ver


def _overview_packed(who: U.Ident) -> _Packed | None:
    """获取 /overview.json 轻量化预计算响应缓存（供 /overview.json、首屏 /、POST /collect 复用，#524/#528/#530）。"""
    f = state_dir() / "snapshot.json"
    snap_sig = file_sig(f)
    if snap_sig is None:
        return None
    lkey, ver = _overview_cache_parts(who, snap_sig)
    packed = _ver_cache_get(_OVERVIEW_CACHE, lkey, ver)
    if packed is None:
        raw = json.dumps(U.view(who, live_snapshot(), lite=True), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        packed = _pack_response(raw)
        if file_sig(f) == snap_sig:
            _ver_cache_put(_OVERVIEW_CACHE, lkey, ver, packed, _OVERVIEW_CACHE_MAX)
    return packed


def _proj_snap_entry(proj: "Project") -> tuple[tuple[int, int, int], _Packed, str | None, tuple[str, ...]] | None:
    """获取 /p/<id>/snapshot.json 预计算响应与轻量元数据（title、hosts），供 snapshot.json、首屏 /p/<id>/ 与 events.json 复用（#524）。"""
    f = proj.out / "snapshot.json"
    psig = file_sig(f)
    if psig is None:
        return None
    pkey = str(f)
    hit = _lru_get(_PROJ_SNAP_CACHE, pkey)
    if hit is not None and hit[0] == psig:
        return hit
    try:
        raw = f.read_bytes()
    except OSError:
        return None
    packed = _pack_response(raw)
    snap_title: str | None = None
    hosts: tuple[str, ...] = ()
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            snap_title = parsed.get("title") or None
            hosts = tuple(str(h["id"]) for h in parsed.get("hosts", []) if isinstance(h, dict) and h.get("id"))
    except ValueError:
        pass
    entry = (psig, packed, snap_title, hosts)
    if file_sig(f) == psig:
        _lru_put(_PROJ_SNAP_CACHE, pkey, entry, _PROJ_SNAP_CACHE_MAX)
    return entry


def _compressible(ctype: str) -> bool:
    """只对文本、HTML、JS、CSS、JSON、SVG 启用 gzip，不对已压缩或二进制流重复压缩（#460）。"""
    mt = (ctype or "").split(";", 1)[0].strip().lower()
    return mt.startswith("text/") or mt in _COMPRESSIBLE_TYPES


def _accepts_gzip(header: str | None) -> bool:
    """解析请求头 Accept-Encoding 是否接受 gzip（尊重 q=0，#460）。"""
    if not header:
        return False
    for part in header.split(","):
        tok, *params = [x.strip().lower() for x in part.split(";")]
        if tok != "gzip":
            continue
        q = 1.0
        for p in params:
            if p.startswith("q="):
                try:
                    q = float(p[2:])
                except ValueError:
                    q = 0.0
        if q > 0:
            return True
    return False


def _make_etag(body: bytes, *, encoded: str = "") -> str:
    """按原始响应体生成强 ETag；gzip 编码附 -gzip 后缀区分表示，严格符合 RFC 9110（#460）。"""
    digest = hashlib.sha256(body).hexdigest()[:16]
    return f'"{digest}-{encoded}"' if encoded else f'"{digest}"'


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    """RFC 9110 §13.1.2 弱比较：支持 *、多值逗号分隔、引号与 W/ 弱前缀（#460）。"""
    if not if_none_match:
        return False
    raw = if_none_match.strip()
    if raw == "*":
        return True
    target = etag[2:].strip() if etag.startswith("W/") else etag.strip()
    for part in raw.split(","):
        cand = part.strip()
        if cand.startswith("W/"):
            cand = cand[2:].strip()
        if cand == target:
            return True
    return False


def _add_vary(headers: dict[str, str], token: str) -> None:
    """在不覆盖已有 Vary 头的前提下幂等追加 token（如 Accept-Encoding）。"""
    for k in list(headers):
        if k.lower() == "vary":
            vals = [x.strip() for x in headers[k].split(",") if x.strip()]
            if not any(v.lower() == token.lower() for v in vals):
                vals.append(token)
            headers[k] = ", ".join(vals)
            return
    headers["Vary"] = token


_FAIL: dict[str, str] = {}


def trouble(who: str, err: str | None) -> None:
    """采集出错与恢复：traceback 每轮照旧进 labmon.log，记录里只在状态变了时记一条（err 取最后一行）。"""
    was = _FAIL.pop(who, None)
    if err:
        _FAIL[who] = err
        if not was:
            log_events([{"kind": "collect", "msg": f"{who}采集出错：{err.strip().splitlines()[-1][:200]}"}])
    elif was:
        log_events([{"kind": "collect", "msg": f"{who}采集恢复"}])


class _Collector:
    """定时采集的线程骨架：每轮 once()，轮与轮之间等 interval 秒；collect_now 叫醒它并等这一轮做完。"""
    TIMEOUT = COLLECT_HTTP_TIMEOUT

    def __init__(self):
        self.wake = threading.Event()
        self.cond = threading.Condition()
        self.started = 0             # 已开始的采集轮数
        self.runs = 0                # 已完成的采集轮数
        self.last_end = 0.0
        self._dirty_after = -1       # 最近一次配置/状态变更发生时的 started 轮次（需至少完成一轮在此之后开始的采集）
        self.stop = False            # 项目归档了：这一轮做完就退出线程（Server.sync）
        self.alive = False           # 采集线程起了、还没退出（start 置上，loop 退出时在 cond 里清掉）
        self.round = threading.Lock()  # 一轮采集在做时持着：停服务时等这一轮做完再释放服务租约（halt）

    def once(self) -> None:
        raise NotImplementedError

    def halt(self, timeout: float) -> bool:
        """不再开始新的一轮，等正在做的这一轮做完（最多 timeout 秒）：停服务时先这样，再释放服务租约，免得刚释放又被这一轮续上（#163）。"""
        with self.cond:
            self.stop = True
        return self.round.acquire(timeout=timeout)

    def start(self, name: str) -> None:
        self.alive = True
        threading.Thread(target=self.loop, name=name, daemon=True).start()

    def resume(self) -> bool:
        """撤销 stop（归档后又恢复）：线程还没退出就接着用它采、返回 True；已退出返回 False，由调用方另起。
        同一个输出目录不能有两个采集线程：collect.build 读改写 state.json 与 SQLite history 表，旧的一轮晚做完会覆盖新的。"""
        with self.cond:
            self.stop = False
            return self.alive

    def loop(self) -> None:
        while True:
            with self.cond:
                if self.stop:
                    self.alive = False
                    return
                self.started += 1
            with self.round:
                self.once()
            with self.cond:
                self.runs += 1
                self.last_end = time.time()
                self.cond.notify_all()
            self.wake.wait(self.interval)
            self.wake.clear()

    def wake_dirty(self) -> None:
        """配置或状态已变更：记下变更发生时的轮次并唤醒后台立即采一轮，供前端非 fresh /collect 复用该轮而不再触发第二轮。"""
        with self.cond:
            self._dirty_after = self.started
        self.wake.set()

    def collect_now(self, timeout: float | None = None, fresh: bool = False) -> str | None:
        """请求立即采集并等它完成：返回 "done"（这一轮做完了）、"cached"（离上一轮不到 MIN_GAP 秒，没采，拿现有快照）或 None（超时）。
        fresh：页面刚改了配置或状态，不受 MIN_GAP 限制，且要等请求之后才开始的那一轮（正在进行的那轮读的是改之前的）。"""
        with self.cond:
            dirty_pending = self._dirty_after >= self.runs
            if not fresh and not dirty_pending and time.time() - self.last_end < MIN_GAP:
                return "cached"
            n = self.started if fresh else (max(self.runs, self._dirty_after) if dirty_pending else self.runs)
            if self.started <= n:
                self.wake.set()
            return "done" if self.cond.wait_for(lambda: self.runs > n, timeout if timeout is not None else self.TIMEOUT) else None


class Project(_Collector):
    """一个登记了的项目（projects.py）：自己的采集线程，配置与输出目录都在登记目录里。"""
    TIMEOUT = COLLECT_HTTP_TIMEOUT

    def __init__(self, pid: str, interval: int | None = None):
        super().__init__()
        self.id = pid
        self.cfg_path = str(PJ.cfg_file(pid))
        self.cfg = PJ.load_cfg(pid)
        self.mtime = self._mtimes()
        self.out = PJ.out_dir(pid)
        self.out.mkdir(parents=True, exist_ok=True)
        self.interval_arg = interval
        self.alerts: list[str] = []
        self.pushed: dict[str, float] | None = None      # 推给项目主人的告警：key → 最后一次看到（None：重启后第一轮，只记不推）
        self._last_html = 0.0        # 上次写入离线 out/index.html 的时刻（每 HTML_WRITE_EVERY_S 写一次，#526）

    @property
    def interval(self) -> int:
        return self.interval_arg or self.cfg["interval"]

    def _mtimes(self) -> tuple:
        # 项目配置、用户级主机清单与项目主人（meta.json / users.owner_of，#244）任一改动都重读；主机清单是后来才建的也算
        return tuple(file_sig(p) for p in sources(self.cfg)) + (hosts_file().exists(), U.owner_of(self.id))

    def _reload(self) -> None:
        try:
            m = self._mtimes()
            if m != self.mtime:
                cfg = PJ.load_cfg(self.id)
                if cfg["id"] != self.id:                         # 推、页面都改不了 id（projects.check_config）；有人直接改了登记里的文件才会这样
                    raise ConfigError(f"登记目录里的配置 id 改成了 {cfg['id']}")
                self.cfg, self.mtime = cfg, m
                log(f"{self.id}：配置已改，重新读取")
        except Exception as e:  # noqa: BLE001 — 配置里的任何错（写错类型、缺字段）都只记日志、沿用旧配置，项目线程不退出
            log(f"{self.id}：配置读取失败，沿用旧配置：{e!r}")

    def once(self) -> None:
        if not LS.primary():                         # 备用（服务租约在别的看板服务手里，#163）：不采集，也不记“采集失败”（collect.collect 自己也挡）
            return
        self._reload()
        try:
            now_h = time.time()
            need_html = (
                self._last_html == 0.0
                or now_h - self._last_html >= HTML_WRITE_EVERY_S
                or not (self.out / "index.html").exists()
            )
            snap = C.collect(self.cfg, self.out, write_html=need_html)
            if need_html:
                self._last_html = now_h
            trouble(f"项目 {self.id} ", None)
            al = [a["msg"] for a in snap["alerts"]]
            if al != self.alerts:                     # 告警只在变了时记一行
                log(f"{self.id}：告警 {len(al)} 条" + ("：" + "；".join(al) if al else "，都已消失"))
                self.alerts = al
            self.push_owner(snap["alerts"])
        except Exception:  # noqa: BLE001 — 服务不因一次采集出错退出
            err = traceback.format_exc()
            trouble(f"项目 {self.id} ", err)
            log(f"{self.id}：采集出错\n{err}")

    def push_owner(self, alerts: list[dict], t: float | None = None) -> list[str]:
        """项目的给用户告警（collect.user_alerts，连不上主机的不算：掉线另推给相关成员）推给项目主人（#167/#489）。
        - 有明确主人的项目（含普通用户与管理员本人名下项目）推给主人本人，遵循其个人推送 mute 开关；
        - 无主项目（历史遗留或原主人账号已删）推给管理员（多管理员按各自 mute 与推送端点去重）；
        同一条（按 key）一直在、或消失不到 PUSH_AGAIN_S 又出现的不重推；服务重启后的第一轮只记不推。返回推了的文字（测试看）。
        wait_gone 在推送宽限内（waits.push_held，#669）的先不推也不记：页面上照样列出，满宽限还在才推。"""
        t = time.time() if t is None else t
        cur = [(k, m) for k, m in C.user_alerts([x for x in alerts if not C.is_host_link_down(x)], keys=True) if not WT.push_held(k, t)]
        first, seen = self.pushed is None, {k: v for k, v in (self.pushed or {}).items() if v > t - PUSH_AGAIN_S}
        new = [m for k, m in cur if k not in seen]
        self.pushed = seen | {k: t for k, _ in cur}
        if first or not new:
            return []
        a = U.account(U.owner_of(self.id))
        to = [a["name"]] if a else U.admins()
        if not to:
            return []
        notify([f"{self.cfg.get('title') or self.id}：{m}" for m in new], to=to, cat="project_alert")
        return new

    def snapshot(self) -> dict | None:
        return cached_json(self.out / "snapshot.json", None)


_MIGRATE_LOCK = threading.Lock()
_MIGRATE: dict = {"started": False}


def _migrate_all() -> None:
    """后台线程体：store.migrate_all 一次迁完，出错只记日志（下次启动再迁），不影响服务。"""
    try:
        n = DB.migrate_all()
    except Exception as e:  # noqa: BLE001 — 迁移出错只记下，服务照常跑，下次启动再迁
        log(f"旧 JSONL 这次没迁完（#511，下次启动再迁；读写时仍会按需迁）：{e!r}")
        return
    if any(n.values()):
        log("旧 JSONL 迁进 labmon.db：" + "，".join(f"{k} {v} 行" for k, v in n.items()))


def start_migrate() -> threading.Thread | None:
    """可删（#511 迁移，2027-01-15 后可删，连同 Overview.once 里调它的那行）：本进程第一次持服务租约时，
    后台起一个线程跑 store.migrate_all，把各项目的 history.jsonl（含已归档、不再采集的）也一次迁完（#641）。
    只由持租约之后调用：备用看板不迁，接管租约那一轮再迁。每个进程最多起一次；返回起的线程，已起过返回 None。"""
    with _MIGRATE_LOCK:
        if _MIGRATE["started"]:
            return None
        _MIGRATE["started"] = True
    th = threading.Thread(target=_migrate_all, name="migrate", daemon=True)
    th.start()
    return th


class Overview(_Collector):
    """全局调度页：一个线程定时读各在用主机的 worker 状态。"""

    def __init__(self, projects: list[Project], interval: int = 60):
        super().__init__()
        self.projects = projects
        self.interval = interval
        self.sync = None             # 每轮采集前按 projects.json 对齐项目（Server.sync，摘下归档的、加回恢复的）
        self.regs_seen: dict | None = None   # 上一轮各项目的登记在哪（collect.reg_sig）：变了的项目当场叫醒（wake_moved）
        self._last_html = 0.0        # 上次写入离线 overview/index.html 的时刻（每 HTML_WRITE_EVERY_S 写一次，避免每分钟渲染 2MB HTML 占满 GIL，#518）

    def proj_info(self) -> list[dict]:
        """各项目的摘要：给 overview.collect，除 running 外原样进全局快照的 projects（页面要的字段只在这里定，#139）。"""
        out, glob = [], snapshot()
        for p in self.projects:
            s = p.snapshot() or {}
            out.append({"id": p.id, "title": s.get("title") or p.cfg.get("title") or p.id,
                        "owner": U.owner_of(p.id),       # 项目主人（#167；为空、账号已删的归管理员）：「管理」抽屉的「主人」一行
                        # 给用户的告警（C.user_alerts：只给实验会话的不算，#142）；工作台总览列出、算进告警数，连不上工作台自己报，不重复
                        "alerts": len(C.user_alerts(s.get("alerts", []))),
                        "alert_msgs": C.user_alerts([x for x in s.get("alerts", []) if not C.is_host_link_down(x)])[:8],
                        "generated": s.get("generated"),
                        "no_work_since": s.get("no_work_since"),
                        # 运行中任务的进度与预计结束（项目看板按日志算好的），工作台按任务名对上
                        "running": [{k: j.get(k) for k in ("id", "progress", "eta_ts", "eta_source", "rate_per_min", "dur_min")}
                                    for j in s.get("jobs", []) if j.get("status") == "running"],
                        # 车道名（项目看板定的）与里程碑：工作台的时间线按主机、目录、清单认出 worker 推演里的任务属于哪条车道
                        # 项目「管理」抽屉按 主机 + root + 清单 对上登记（全局快照的 regs），另取未完成几个（unfinished）、在跑几个（run）、主机已归还（returned）；
                        # 项目探针没读到的车道（collect._lane 的 missing 占位）两个数写空值：说不出，页面退回 worker 状态，不当成空着
                        "lanes": [{**{k: ln.get(k) for k in ("host", "root", "queue", "label", "returned")},
                                   **({"unfinished": None, "run": None} if ln.get("missing") else
                                      {"unfinished": ln.get("unfinished"),
                                       "run": sum(1 for j in s.get("jobs", []) if j.get("lane") == ln.get("id") and j.get("status") == "running")})}
                                  for ln in s.get("lanes", []) if ln.get("root")],
                        "markers": [{"label": m.get("label"), "ts": m.get("ts")} for m in s.get("markers", []) if m.get("ts")],
                        # 计划项（写明的与自动归出来的）各有几个任务、跑完几个，没归进任何组的几个（占位任务不算）：「管理」抽屉看归组对不对（#133）
                        "groups": [{k: g.get(k) for k in ("id", "label", "color", "auto", "total", "done", "failed", "running", "queued")} for g in s.get("groups", [])],
                        "ungrouped": sum(1 for j in s.get("jobs", []) if not j.get("hold") and not j.get("group")),
                        # 项目页收起的只在登记里有的车道（跑完/休眠/已归还/已摘登记/空清单，collect._quiet）：管理抽屉的逐条清单不列（#121、#164）
                        "quiet": s.get("quiet") or [],
                        "cfg": self.cfg_info(p),
                        # 项目可用算力范围（#357）：唯一三层求值摘要，项目抽屉「主机与队列」上半区展示与校验用
                        "compute": PJ.compute_view(p.id),
                        # 能不能归档（null 能，否则一句原因）：项目「管理」抽屉的「归档」节照它置灰与写原因（#97）
                        "archive_block": PJ.archive_block(p.id, s, glob, p.interval)})
        return out

    @staticmethod
    def cfg_info(p: Project) -> dict:
        """项目配置的摘要（项目「管理」抽屉的「项目配置」节）：看板上那份配置的路径（登记目录里，#161）、输出目录、标题、采集与刷新间隔、车道收起时长、计划项、里程碑、告警阈值。
        页面上能改的那几项经 POST /project/config 写回看板上的 monitor.toml（#122，projects.set_config）；推上来的下一轮自动重读（Project._reload），实验会话的 labmon wait 拉回项目目录。
        interval_fixed：服务启动参数定了采集间隔，monitor.toml 里的不生效。spec：能改的项的说法、单位、范围、缺省（config.cfg_spec，页面按它画档位、当场校验，#133）。
        stale：数据过期的实际门槛（config.stale_limit）：s 按已保存的配置算好的秒数，runs、pad 是它的系数（草稿改了采集间隔或这项时页面拿它们当场套），iv 是它用的采集间隔（monitor.toml 的，#141）。"""
        c = p.cfg
        return {"path": p.cfg_path, "out_dir": str(p.out), "title": c.get("title"), "interval": p.interval, "interval_fixed": bool(p.interval_arg), "spec": cfg_spec(),
                "refresh": c.get("refresh"), "hide_done_hours": c.get("hide_done_hours"),
                "groups": [{"id": g.get("id"), "label": g.get("label"), "color": g.get("color")} for g in c.get("groups", [])], "auto_groups": c.get("auto_groups"),
                "markers": [{"date": m.get("date"), "label": m.get("label"), "ts": m.get("ts")} for m in c.get("markers", [])],   # ts：load 解析好的时刻，页面换成日期框的值（#136）
                "alerts": {k: (c.get("alerts") or {}).get(k) for k in ALERT_KEYS},
                "stale": {"s": stale_limit(c["interval"], c["alerts"]["stale_min"]), "runs": STALE_RUNS, "pad": STALE_PAD_S, "iv": c["interval"]}}

    def once(self) -> None:
        try:
            if self.sync:
                self.sync()
            if not LS.primary():                # 备用（#163）：只读一次租约、能拿就拿；拿到了接着采这一轮
                O.reset_sent()
                if LS.tick() != "primary":
                    trouble("工作台", None)
                    return
            start_migrate()                     # 可删（#511 迁移，2027-01-15 后可删）：持租约后后台一次迁完旧 JSONL（#641）
            now_h = time.time()
            need_html = (
                self._last_html == 0.0
                or now_h - self._last_html >= HTML_WRITE_EVERY_S
                or not (state_dir() / "index.html").exists()
            )
            snap = O.collect(self.proj_info(), write_html=need_html)
            if snap is None:                    # 这一轮读出租约在别人手里：已转为备用，什么都不做
                trouble("工作台", None)
                return
            if need_html:
                self._last_html = now_h
            self.wake_moved(snap)
            auto_msgs = FO.auto_tick(snap)      # 平台登录态低频探活、临期推送与两段式自动续租（#319，仅主节点且默认关闭自动续租）
            groups = snap.get("notice_groups")
            if isinstance(groups, dict):
                for cat, msgs in groups.items():
                    if msgs:
                        notify(msgs, cat=cat)
            elif snap.get("notices"):
                notify(snap["notices"], cat="host_lease")
            if auto_msgs:
                notify(auto_msgs, cat="fleet_ops")
            push_host_users(snap.get("host_notices") or {}, snap.get("user_notices") or {},
                            snap=snap, user_groups=snap.get("user_notice_groups") or {})
            for msg in snap["notices"] + auto_msgs + O.relaunch(snap):   # 容器重启后自动拉起 worker（主机清单 worker = "auto"）
                log("全局页：" + msg)
            trouble("工作台", None)
        except Exception:  # noqa: BLE001 — 服务不因一次采集出错退出
            trouble("工作台", traceback.format_exc())
            log(f"全局页：采集出错\n{traceback.format_exc()}")


    def wake_moved(self, snap: dict) -> list[str]:
        """登记变了的项目（collect.reg_sig 比上一轮：搬、登记、撤，算力池放到某台，#78）当场叫醒它的采集线程：车道按全局快照的 regs 拼，
        不叫醒要再等一个项目采集间隔（缺省 2 分钟）才跟过去，这期间会话已收到「放到某台」、项目页与 wait --job 还停在原处。
        服务起来后的第一轮只记不叫（各项目线程刚起，本来就在采）。返回叫醒了哪些（测试看）。"""
        sig, seen = C.reg_sig(snap.get("regs")), self.regs_seen
        self.regs_seen = sig
        if seen is None:
            return []
        woke = [p.id for p in self.projects if sig.get(p.id) != seen.get(p.id)]
        for p in self.projects:
            if p.id in woke:
                p.wake.set()
        return woke


def _active_host_projects(hid: str, snap: dict | None) -> set[str]:
    """公共主机或共有算力池物理机上当前有活跃任务（含 slot 单元申请）或未完成队列（含运行中/排队）的项目集合（唯一实现，#489）。
    同时结合 hosts[].status（在线/刚恢复）、host_active_projects（health.json 保留的掉线前最后一次在线活跃项目，覆盖无清单登记的 slot 任务）、
    regs（掉线时沿用的未完成登记队列）与 projects[].lanes（项目快照未完成/在跑车道），
    确保主机连续多轮连不上触发掉线时仍能精准定位正在该机跑实验的成员。"""
    if not isinstance(snap, dict):
        return set()
    pids: set[str] = set()
    has_live_status = False
    for e in snap.get("hosts") or []:
        if not isinstance(e, dict) or str(e.get("id")) != hid:
            continue
        st = e.get("status")
        if isinstance(st, dict):
            has_live_status = True
            pids.update(O.status_active_projects(st))
    if not has_live_status:
        # 掉线当轮 status 为 None：回退至 health.json 记录的掉线前最后一次在线活跃项目（含 slot 单元申请）
        cached = (snap.get("host_active_projects") or {}).get(hid)
        if isinstance(cached, list):
            pids.update(str(p) for p in cached if p)
    for r in snap.get("regs") or []:
        if not isinstance(r, dict) or str(r.get("host")) != hid:
            continue
        for q in r.get("queues") or []:
            if isinstance(q, dict) and q.get("project") and not q.get("empty") and not q.get("sleeping"):
                pids.add(str(q["project"]))
    for p in snap.get("projects") or []:
        if not isinstance(p, dict) or not p.get("id"):
            continue
        for ln in p.get("lanes") or []:
            if (isinstance(ln, dict) and str(ln.get("host")) == hid and not ln.get("returned")
                    and ((ln.get("run") or 0) > 0 or (ln.get("unfinished") or 0) > 0)):
                pids.add(str(p["id"]))
                break
    return pids


def push_host_users(per_host: dict[str, list[str]], per_user: dict[str, list[str]] | None = None,
                    snap: dict | None = None, user_groups: dict[str, dict[str, list[str]]] | None = None) -> None:
    """一台主机的掉线、恢复、租期提醒（overview.health 的 per_host）与定向用户告警（per_user / user_groups）另推给相关用户（#167/#479/#489）：
    - 个人私有主机（member_auto 与私人独立机）精准推给机主本人（不论其角色为 user 还是 admin，因不再进全局 notices）；
    - 公共主机与共有算力池物理机：不再按静态 users 全员广播，改为仅推给当前在该主机有活跃任务或未完成队列的非管理员成员（管理员照旧经全局 notices 收到）；
    - 公共主机上属于普通用户项目的缺文件任务告警（per_user）与共享盘个人超线/暴涨提醒（user_groups）按对应类别定向推给本人。"""
    hs = {str(h.get("id")): h for h in user_hosts()}
    cur_snap = snap
    for hid, msgs in (per_host or {}).items():
        if not msgs:
            continue
        h = hs.get(hid)
        if is_personal_host(h):
            who, seen = [], set()
            own_name = host_owner(h)
            if own_name and (acc := U.account(own_name)):
                seen.add(acc["name"].lower())
                who.append(acc["name"])
            shared_set = set(host_shared_users(h))
            if shared_set:
                if cur_snap is None:
                    cur_snap = snapshot()
                shared_admins = [acc["name"] for u in host_shared_users(h)
                                 if (acc := U.account(u)) and acc.get("role") == "admin"]
                for pid in sorted(_active_host_projects(str(hid), cur_snap)):
                    po = U.owner_of(pid)
                    if po is None:
                        for an in shared_admins:
                            if an.lower() not in seen:
                                seen.add(an.lower())
                                who.append(an)
                    else:
                        acc = U.account(po)
                        if acc and acc["name"].lower() in shared_set and acc["name"].lower() not in seen:
                            seen.add(acc["name"].lower())
                            who.append(acc["name"])
        else:
            if cur_snap is None:
                cur_snap = snapshot()
            who, seen = [], set()
            for pid in sorted(_active_host_projects(str(hid), cur_snap)):
                owner = U.owner_of(pid)
                acc = U.account(owner) if owner else None
                if acc and acc.get("role") == "user":
                    low = acc["name"].lower()
                    if low not in seen:
                        seen.add(low)
                        who.append(acc["name"])
        if who:
            notify(msgs, to=who, cat="host_lease")
    for uname, msgs in (per_user or {}).items():
        if not msgs:
            continue
        acc = U.account(uname)
        if acc:
            notify(msgs, to=[acc["name"]], cat="host_lease")
    for cat, by_user in (user_groups or {}).items():
        for uname, msgs in (by_user or {}).items():
            if not msgs:
                continue
            acc = U.account(uname)
            if acc:
                notify(msgs, to=[acc["name"]], cat=cat)


class Fleet:
    """组内服务器：一个线程每分钟最多只读探一台（见 fleet.py），与全局页的采集分开，免得 ssh 慢拖住全局页。"""

    def __init__(self):
        self.lock = threading.Lock()

    def loop(self) -> None:
        while True:
            try:
                self.tick()
                trouble("组内服务器", None)
            except Exception:  # noqa: BLE001 — 服务不因一次探测出错退出
                trouble("组内服务器", traceback.format_exc())
                log(f"组内服务器：探测出错\n{traceback.format_exc()}")
            time.sleep(F.TICK)

    def tick(self, force: str | None = None) -> None:
        groups: dict[str, list[str]] = {}
        per_user: dict[str, list[str]] = {}
        with self.lock:                              # 备用（#163）时 fleet.tick 什么都不做
            if LS.primary():                         # 关了机、登记还没删成的再删（#632）
                try:
                    FO.migrate_off()                 # 可删（#632 迁移）：部署后主看板跑过一轮就删这一行，最晚 2026-12-18
                    for m in FO.finish_drops():
                        log("组内服务器：" + m)
                except Exception as e:  # noqa: BLE001 — 删不成只记下，探测照常，下一轮再删
                    log(f"组内服务器：已关机的这轮没删成登记（下一轮再试）：{e!r}")
            msgs = F.tick(force=force, busy=FO.busy(), groups=groups, per_user=per_user)
        F.notify_tick(groups, per_user)              # 掉线/恢复/租期归 host_lease、保活守护归 fleet_ops，未入池机另推非管理员持有人
        for m in msgs:
            log("组内服务器：" + m)


def proj_events(proj: Project, days: int | float = 30) -> dict:
    """项目页时间线要的主机事件（30 天）、同机别的项目的占用（occupancy，已跑的、在跑的与推演的排队，含 GPU 与纯 CPU 任务，#244）与配色（本项目的存储在项目快照的 storage，#53）：
    主机按项目快照里的主机（monitor.toml 写的加上登记所在的，collect.lanes_cfg；他人 member_auto 主机不带入实时占用）。同机别的项目的事件（它的任务作废、被挤掉，对它的暂停、优先）不给：会画进本项目的事件带、被当成本项目空档的原因；
    它们占卡与纯 CPU 任务的情况画在“同机别的项目”一行。本项目的项目级暂停、优先（所有主机的，记录里没有 host）并进每台主机的事件，暂停区间照画（#96）。
    days <= 7 且全局快照已有完整 ov["occ"] 覆盖目标主机与时间窗时直接切片复用，跳过重算 O.occupancy()；外层 /p/<id>/events.json 由 _EVENTS_RESP_CACHE 保 304 零重算短路，此处不另存大字典树（#530）。"""
    now = time.time()
    since = now - days * 86400
    carry_since = now - 30 * 86400 if days < 30 else None
    ps = proj.snapshot() or {}
    hosts = [h["id"] for h in ps.get("hosts", [])]
    owner = U.owner_of(proj.id)
    ov = snapshot()
    cfg_by_id = {str(h["id"]): h for h in user_hosts() if h.get("id")}
    ev_hosts = list(hosts)
    ev_seen = set(ev_hosts)
    for ln in ps.get("lanes", []):
        for cid in ln.get("consumers") or ():
            cid_s = str(cid)
            if cid_s and cid_s not in ev_seen and not is_other_private_host(cfg_by_id.get(cid_s, {"id": cid_s}), owner):
                ev_seen.add(cid_s)
                ev_hosts.append(cid_s)
    vis_hosts = [h for h in ov.get("hosts", []) if h["id"] in hosts and not is_other_private_host(cfg_by_id.get(str(h["id"]), h), owner)]
    ov_occ = ov.get("occ")
    ov_gen = ov.get("generated")
    if (
        days <= 7
        and isinstance(ov_occ, dict)
        and isinstance(ov_gen, (int, float))
        and since >= ov_gen - O.KEEP_S
        and all(isinstance(ov_occ.get(h["id"]), list) for h in vis_hosts)
    ):
        occ = {
            h["id"]: [
                r for r in ov_occ[h["id"]]
                if isinstance(r, dict) and r.get("p") != proj.id and (r.get("st") in ("run", "plan") or (r.get("t1") or 0) >= since)
            ]
            for h in vis_hosts
        }
    else:
        occ = O.occupancy(vis_hosts, ov.get("projects", []), since, skip=proj.id, cpu=True)
    return {"events": project_host_events(proj.id, ev_hosts, since, carry_since=carry_since), "occ": occ, "colors": ov.get("colors") or {}}


def board_urls(conf: dict | None, *, lan_secure: bool = False) -> dict:
    """看板内网/公网双入口根地址与 CA 状态（唯一实现，#822、#852、#867）：
    供 GET /api/me、POST /api/wait、GET /api/users 与离线安装脚本（_client_dist）共用，只含公开入口地址与布尔标志，绝不含凭据或私钥路径。"""
    conf = conf or {}
    lan_hosts = conf.get("lan_hosts") or []
    pub_hosts = conf.get("public_hosts") or []
    lan_url = None
    if lan_hosts:
        cand = f"{'https' if lan_secure else 'http'}://{lan_hosts[0]}"
        if DI.parse_base(cand):
            lan_url = cand.rstrip("/")
    pub_url = None
    pub_exact = False
    raw_pub = conf.get("public_url")
    if isinstance(raw_pub, str) and raw_pub.startswith("https://") and DI.parse_base(raw_pub):
        pub_url = raw_pub.rstrip("/")
        pub_exact = True
    elif pub_hosts:
        cand = f"https://{pub_hosts[0]}"
        if DI.parse_base(cand):
            pub_url = cand.rstrip("/")
    return {"lan": lan_url, "public": pub_url, "public_exact": pub_exact, "has_ca": bool(conf.get("ca_cert"))}


class Server(ThreadingHTTPServer):
    """内网入口（#160）：持有项目、采集线程与组内服务器这些状态（board 是自己），平台操作由账号和入口许可控制。
    conf：主机清单的 [server]（config.server，#165）：配了证书就只说 HTTPS（tls_wrap），lan_hosts 是另认的 Host；绑哪由调用方按 lan_bind 给 addr。"""
    daemon_threads = True
    request_queue_size = 64
    entry = "lan"

    def __init__(self, addr, projects: list[Project] = (), interval: int | None = None, conf: dict | None = None):
        super().__init__(addr, Handler)
        conf = conf or {}
        self.board = self
        self.min_client_commit = conf.get("min_client_commit")
        self.ephemeral_urls = list(conf.get("ephemeral_urls") or [])
        self.secure = tls_wrap(self, conf.get("tls_cert"), conf.get("tls_key"))    # 有 TLS：会话 Cookie 加 Secure，Host 不带端口的按 443
        self.dport = 443 if self.secure else 80
        port, bind = self.server_address[1], conf.get("lan_bind") or "127.0.0.1"
        own = [] if bind == "0.0.0.0" else [f"{bind}:{port}"]           # 绑的那个地址本身（config.lan_url 经它连）
        self.hosts = allowed_hosts(port, [*(conf.get("lan_hosts") or []), *own], self.dport)   # Host 头认哪些（Handler._gate）
        self.projects = {p.id: p for p in projects}
        self.overview = Overview(list(projects))
        self.overview.sync = self.sync
        self.fleet = Fleet()
        self.held: set[str] = set()          # 登记了、因归档没在采集的项目（启动时跳过的、运行中摘下的）；恢复后 sync 加回
        self.leaving: dict[str, Project] = {}   # 运行中摘下的：id → 那个 Project（它的线程也许还在做最后一轮；恢复时先看它退出没有）
        self.bad: dict[str, float] = {}      # 配置加载不了的项目：id → 当时配置文件的修改时刻（文件改了再试，没改不重复报）
        self.interval = interval             # serve --interval（加上的项目同样按它）
        self.lock = threading.Lock()
        self.shutdown_ev = threading.Event() # 停机/重启信号：置位后立即唤醒在途长轮询并关闭 Keep-Alive（#526）
        C.ui_version()                       # 预热前端资源与版本指纹缓存（与 HTML meta 共用 collect._asset_bundle，#559）

    def begin_shutdown(self) -> None:
        """标记服务开始停机，立即唤醒所有在途长轮询（/api/wait、/api/agent/poll，#526）。"""
        self.shutdown_ev.set()
        AG.wake_pollers()

    def shutdown(self) -> None:
        self.begin_shutdown()
        super().shutdown()

    def sync(self) -> list[str]:
        """按登记与 projects.json 对齐看板服务里的项目（#97、#161）：启动时调一次加载全部，之后每轮全局采集前调（命令行推的、恢复的最迟一轮加上），
        页面上点的、经接口推上来的当场调。已归档的停掉采集线程、从项目表与工作台的列表拿掉（记在 held）；登记了、没归档、还没在采集的建 Project、起线程
        （摘下时那一轮没做完的接着用原来的线程）。配置加载不了的只跳过它、记一条，配置文件改了再试。返回做了什么（也记进服务日志）。"""
        with self.lock:
            for lid, old_p in list(self.leaving.items()):
                with old_p.cond:
                    if not old_p.alive:
                        self.leaving.pop(lid, None)
            gone, msgs = PJ.archived(), []
            for p in [p for p in self.projects.values() if p.id in gone]:
                p.stop = True
                p.wake.set()
                AG.unregister_project(p.id)
                self.held.add(p.id)
                self.leaving[p.id] = p
                self.projects = {k: v for k, v in self.projects.items() if k != p.id}
                msgs.append(f"{p.id}：已归档，停止采集")
            for pid in PJ.registered():
                if pid in self.projects:
                    continue
                if pid in gone:
                    if pid not in self.held:
                        self.held.add(pid)
                        msgs.append(f"项目 {pid} 已归档，不采集（labmon project restore {pid} 加回）")
                    continue
                back = pid in self.held
                self.held.discard(pid)
                old = self.leaving.pop(pid, None)
                if old and old.resume():                # 摘下时那一轮还没做完：接着用原来的线程，不另起（免得两个线程写同一个输出目录）
                    self.projects = {**self.projects, pid: old}
                    msgs.append(f"{pid}：已恢复，接着采集")
                    continue
                m = file_sig(PJ.cfg_file(pid))
                if self.bad.get(pid) == m:
                    continue
                try:
                    p = Project(pid, interval=self.interval)
                except Exception as e:  # noqa: BLE001 — 配置里写错类型、缺字段这类不是 ConfigError 的错同样只跳过这个项目，别的项目照常采集
                    self.bad[pid] = m
                    msg = f"项目 {pid} 的配置没加载，这个项目不采集：{e!r}"
                    msgs.append(msg)
                    log_events([{"kind": "collect", "msg": msg}])
                    continue
                self.bad.pop(pid, None)
                self.projects = {**self.projects, pid: p}
                p.start(f"collect-{pid}")
                msgs.append(f"{pid}：已恢复，接着采集" if back else f"{pid}：开始采集")
            if msgs:
                self.overview.projects = list(self.projects.values())
            for m in msgs:
                log(m)
            return msgs

    def delete_project(self, pid: str, revision: str, who: str) -> str:
        """同 sync 互斥；已经摘下的线程也要等它退出，避免最后一轮重建目录。"""
        def check_collector():
            if pid in self.projects:
                raise ConfigError("项目采集正在停止，请稍后重试")
            if old := self.leaving.get(pid):
                with old.cond:
                    if old.alive:
                        raise ConfigError("项目最后一轮采集正在收尾，请稍后重试")

        with self.lock:
            msg = PJ.delete(pid, revision, who, check_collector)
            AG.unregister_project(pid)
            self.held.discard(pid)
            self.leaving.pop(pid, None)
            self.bad.pop(pid, None)
        self.overview.wake.set()
        return msg

    def handle_error(self, request, client_address):
        """浏览器关页面、刷新时断开连接不算出错，不往日志里写 traceback；TLS 入口上用 http 打来的、握手失败与超时的同样不写（#165）；别的照常写。"""
        if not isinstance(sys.exc_info()[1], (ConnectionResetError, BrokenPipeError, ssl.SSLError, TimeoutError)):
            super().handle_error(request, client_address)


class Listener(ThreadingHTTPServer):
    """公网入口（#160）：只绑 127.0.0.1，给隧道接；状态与内网入口共用（board）。路由表里只在内网入口的（平台操作）在这里回 404，
    会话 Cookie 加 Secure（它只经 HTTPS 反代用）。hosts：另认的 Host（[server] 的 public_hosts，#165：nginx 用 Host $host 传进来的，
    不带端口的按 443）；127.0.0.1、localhost 加这个端口照旧认（TX 上的看门狗经隧道直接探 /healthz）。"""
    daemon_threads = True
    request_queue_size = 64
    entry = "public"
    secure = True
    dport = 443

    def __init__(self, addr, board: Server, hosts: list[str] | None = None):
        super().__init__(addr, Handler)
        self.board = board
        self.hosts = allowed_hosts(self.server_address[1], hosts, self.dport)

    handle_error = Server.handle_error


_GZIP_MAX_MEMBERS = 4


class _PayloadTooLarge(Exception):
    """请求体在流式解压过程中超过服务端字节上限（防 zip bomb）。"""


def _gunzip_limited(raw: bytes, limit: int) -> bytes:
    """流式安全解压 gzip 请求体：严格限制输出不超过 limit 字节（防 zip bomb），
    仅按块推进偏移（O(N) 零剩余切片拷贝，最多允许 4 个串联成员），损坏/截断/超成员数抛 ValueError。"""
    if not raw:
        raise ValueError("空的 gzip 请求体")
    out = bytearray()
    mv = memoryview(raw)
    total = len(mv)
    pos = 0
    chunk_in = 64 * 1024
    members = 0
    while pos < total:
        members += 1
        if members > _GZIP_MAX_MEMBERS:
            raise ValueError("gzip 串联成员过多")
        dec = zlib.decompressobj(16 + zlib.MAX_WBITS)
        while pos < total:
            end = min(total, pos + chunk_in)
            piece = mv[pos:end]
            rem = limit + 1 - len(out)
            if rem <= 0:
                raise _PayloadTooLarge()
            data = dec.decompress(piece, rem)
            out.extend(data)
            if len(out) > limit or dec.unconsumed_tail:
                raise _PayloadTooLarge()
            if dec.eof:
                # 精确回退到本成员结束后的下一个字节，不拷贝剩余切片
                pos = end - len(dec.unused_data)
                break
            pos = end
        if not dec.eof:
            tail = dec.flush()
            out.extend(tail)
            if len(out) > limit:
                raise _PayloadTooLarge()
            if not dec.eof:
                raise ValueError("gzip 数据不完整")
    return bytes(out)


class Handler(BaseHTTPRequestHandler):
    server: Server | Listener
    server_version = "labmon"
    protocol_version = "HTTP/1.1"
    timeout = KEEP_ALIVE_TIMEOUT

    @property
    def board(self) -> Server:
        """看板的状态（项目、采集线程、组内服务器）：两个入口共用内网入口那一份。"""
        return self.server.board

    @property
    def entry(self) -> str:
        return self.server.entry

    def setup(self):
        """有 TLS 的入口（#165）：握手在这个处理线程里做、限时 HANDSHAKE_S（tls_wrap 不让 accept 握手：一个不说话的连接会挡住所有请求）。
        握手失败抛出去，Server.handle_error 不记；握手完成后 super().setup() 会设置 KEEP_ALIVE_TIMEOUT。"""
        if isinstance(self.request, ssl.SSLSocket):
            self.request.settimeout(HANDSHAKE_S)
            self.request.do_handshake()
            self.request.settimeout(None)
        super().setup()

    def handle_one_request(self):
        """每轮 Keep-Alive 读新请求前恢复空闲超时（上一轮长轮询或采集可能放宽了超时，#518）。"""
        if self.timeout is not None:
            try:
                self.connection.settimeout(self.timeout)
            except OSError:
                pass
        super().handle_one_request()

    def log_message(self, fmt, *args):  # 只记出错的请求，带上回给页面的原因（请求行里没有口令与令牌：令牌只走 Authorization 头，登录走请求体）
        if len(args) >= 2 and str(args[1])[:1] in "45":
            log(f"{self.entry} {self.client_address[0]} {fmt % args}" + (f"：{self.why}" if getattr(self, "why", None) else ""))

    def _send(
        self,
        code: int,
        body: bytes | str,
        ctype: str = "text/html; charset=utf-8",
        extra: dict | None = None,
        *,
        cache: str = "no-store",
        etag: bool = False,
        gz_body: bytes | None = None,
        etag_val: str | None = None,
    ):
        if isinstance(body, str):
            body = body.encode()
        self.why = None
        if code >= 400 and ctype == "application/json":
            try:
                self.why = json.loads(body).get("error")
            except (ValueError, AttributeError):
                pass
        extra_out = dict(extra or {})
        existing = {k.lower() for k in extra_out}
        if self.board.shutdown_ev.is_set():
            self.close_connection = True
            if "connection" not in existing:
                extra_out["Connection"] = "close"
                existing.add("connection")
        # 写请求若在 _gate/_allow 提前拒绝且未读完请求体，关闭 Keep-Alive 连接防止未消费请求体错位为下个请求（#518）
        if self.command in ("POST", "PUT", "PATCH", "DELETE") and not getattr(self, "_got", False):
            cl = (self.headers.get("Content-Length") or "").strip() if self.headers else ""
            te = (self.headers.get("Transfer-Encoding") or "").strip() if self.headers else ""
            if te or (cl and cl != "0"):
                self.close_connection = True
                if "connection" not in existing:
                    extra_out["Connection"] = "close"
                    existing.add("connection")
        can_gz = code == 200 and "content-encoding" not in existing and _compressible(ctype) and (gz_body is not None or len(body) >= GZIP_MIN_BYTES)
        use_gz = can_gz and _accepts_gzip(self.headers.get("Accept-Encoding"))
        if can_gz or (etag and code == 200 and _compressible(ctype)):
            _add_vary(extra_out, "Accept-Encoding")
            existing.add("vary")
        not_modified = False
        if etag and code == 200:
            tag = etag_val or extra_out.get("ETag") or _make_etag(body, encoded="gzip" if use_gz else "")
            extra_out["ETag"] = tag
            existing.add("etag")
            if self.command in ("GET", "HEAD") and _etag_matches(self.headers.get("If-None-Match"), tag):
                not_modified = True
        if not_modified:
            self.send_response(304)
        else:
            if use_gz:
                body = gz_body if gz_body is not None else gzip.compress(body, compresslevel=5)
                extra_out["Content-Encoding"] = "gzip"
                existing.add("content-encoding")
            self.send_response(code)
            if code != 204:
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "SAMEORIGIN")         # 工作台把项目页嵌在 iframe 里；别的网站不能嵌（点击劫持）
        if getattr(self, "_authed", False):
            ui_ver = C.ui_version()
            if ui_ver and UI_VERSION_HEADER.lower() not in existing:
                extra_out[UI_VERSION_HEADER] = ui_ver
            if self.headers.get(CLIENT_HEADER):
                running = DP.RUNNING.get("commit")
                if running:
                    if COMMIT_HEADER.lower() not in existing:
                        extra_out[COMMIT_HEADER] = running
                    if SKILL_CHANGED_HEADER.lower() not in existing:
                        if changed := DI.encode_skill_header(self._client_skill_changes(running)):
                            extra_out[SKILL_CHANGED_HEADER] = changed
        for k, v in extra_out.items():
            self.send_header(k, v)
        for c in self.cookies:
            self.send_header("Set-Cookie", c)
        self.end_headers()
        if not not_modified and code != 204 and self.command != "HEAD":
            self.wfile.write(body)

    def _send_packed(
        self,
        packed: _Packed,
        ctype: str,
        *,
        cache: str = "private, no-cache",
        extra: dict | None = None,
        etag: bool = True,
    ):
        """发送预计算好的 (raw_or_none, gz_or_none, etag_raw, etag_gz)：
        命中 If-None-Match 零解压/零压缩/零哈希秒回 304；gzip 客户端 200 零解压直发 gz；非 gzip 客户端 200 按需解压（#518/#530）。"""
        _, gz, etag_raw, etag_gz = packed
        use_gz = gz is not None and _compressible(ctype) and _accepts_gzip(self.headers.get("Accept-Encoding"))
        tag = (etag_gz if (use_gz and etag_gz) else etag_raw) if etag else None
        if use_gz or (etag and self.command in ("GET", "HEAD") and _etag_matches(self.headers.get("If-None-Match"), tag)):
            raw_body = b""
        else:
            raw_body = _packed_raw(packed)
        return self._send(200, raw_body, ctype, extra=extra, cache=cache, etag=etag, gz_body=gz, etag_val=tag)

    def _json(self, code: int, obj, *, cache: str = "no-store", etag: bool = False):
        return self._send(code, json.dumps(obj, ensure_ascii=False, separators=(",", ":")), "application/json", cache=cache, etag=etag)

    def _gate(self) -> bool:
        """看板服务接受哪些请求（#158）；不接受时回了错、返回 False，请求不进路由。所有请求：
        - Host 只认 127.0.0.1、localhost 加这个入口的端口，与 [server] 里这个入口另认的（allowed_hosts，#165）：DNS 重绑定时浏览器带的是攻击者的域名，挡住它就读不到页面数据。
        POST 另要：
        - Content-Type 是 application/json：别的网站能用表单跨站 POST（text/plain 能拼出 JSON 请求体），而表单发不出 JSON 类型；
          网页用 fetch 带上这个类型跨站发，要先过预检（OPTIONS），本服务不答。页面上的写请求都经 common.js 的 postJSON。
        - 带了 Sec-Fetch-Site 的只认 same-origin 与 none（命令行不带）。不看 Origin：页面带 Referrer-Policy: no-referrer，同源 POST 的 Origin 是 null。
        登录、改口令也是 JSON POST，一样过这道。"""
        self.cookies: list[str] = []         # 这次回话要带的 Set-Cookie（登录、退出、会话续期）
        self._b, self._got = None, False     # 请求体只读一遍（_body）：_own 核对象时先读，路由里再用同一份
        self._authed = False                 # 仅 _allow 鉴权与对象校验通过后置 True，防连接复用串态与未鉴权泄露提交号（#432）
        h = self.headers.get("Host") or ""
        if not host_ok(h, self.server.dport, self.server.hosts):
            ok = "、".join(sorted(_host_text(x, self.server.dport) for x in self.server.hosts))
            self._json(403, {"error": f"不认这个 Host：{h or '（没带）'}；看板只认 {ok}（另认的写在主机清单 [server] 的 lan_hosts、public_hosts）"})
            return False
        if self.command not in ("POST", "PUT", "PATCH", "DELETE"):
            return True
        if self.headers.get_content_type() != "application/json":
            self._json(415, {"error": "写请求要带 Content-Type: application/json（防别的网站用表单跨站提交）"})
            return False
        site = (self.headers.get("Sec-Fetch-Site") or "none").lower()
        if site not in ("same-origin", "none"):
            self._json(403, {"error": f"不接受跨站请求（Sec-Fetch-Site: {site}）：只认看板自己页面上的操作与命令行"})
            return False
        return True

    # ---------- 鉴权（#160） ----------
    def _allow(self, path: str) -> U.Ident | None | bool:
        """按路由表 ROUTES 鉴权：返回 Ident（登录了、有权限）、None（不要登录的路由）或 False（已回了错，请求不进路由）。
        只在内网入口的路由在公网入口上回 404（视同没注册）；没登录的页面 302 到登录页，别的回 401；没权限 403。"""
        m = "GET" if self.command == "HEAD" else self.command
        r = route_of(m, path)
        self.guard = _NO_GUARD                           # 这个请求的对象检查（_own 定）；同一连接上的上一个请求留下的不算
        if r.lan and self.entry != "lan":
            self._json(404, {"error": "这项操作要在内网入口做"})
            return False
        if r.scope == OPEN:
            return None
        if r.scope == AGENT:
            if self._standby(path):
                return False
            if path in ("/api/agent/sync", "/api/agent/ack") and self.command == "POST":
                limit = AG.SYNC_MAX_BYTES if path == "/api/agent/sync" else AG.ACK_MAX_BYTES
                try:
                    size = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    size = -1
                if size < 0 or size > limit:
                    self._json(400 if size < 0 else 413, {"error": f"Agent 请求体长度无效或超过 {limit // 1024} KiB 上限"})
                    return False
                enc = (self.headers.get("Content-Encoding") or "").strip().lower()
                if enc and enc not in ("gzip", "identity"):
                    self._json(415, {"error": f"不支持的 Content-Encoding：{enc}"})
                    return False
            try:
                return AG.auth(self.headers)
            except U.Denied as x:
                self._json(x.code, {"error": x.msg})
                return False
        try:
            who = U.check(self.headers, r.scope, admin=r.admin)
        except U.Denied as x:
            if x.code == 401 and m == "GET" and not path.endswith(".json") and not path.startswith(("/api/", "/assets/")):
                self._redirect(login_url(path))
            else:
                self._json(x.code, {"error": x.msg})
            return False
        if r.ops and not U.can_ops(who, self.entry):
            self._json(403, {"error": "此账号尚未开启公网平台操作，请从内网入口设置"})
            return False
        if who.cookie:                                   # 会话续了期：重发 Cookie，浏览器里的过期时刻跟着往后挪
            self.cookies.append(self._cookie(who.cookie))
        # 备用的项目与主机权限可能落后于主看板，先让客户端切换入口。
        me_primary = (m == "GET" and path == "/api/me" and parse_qs(urlsplit(self.path).query).get("primary") == ["1"])
        needs_primary = (m in ("POST", "PUT", "PATCH", "DELETE") or (m == "GET" and CLI_READS.fullmatch(path)) or me_primary)
        if needs_primary and self._standby(path):
            return False
        minimum = self.board.min_client_commit
        commit = self.headers.get(CLIENT_HEADER, "")
        recovery = path in ("/api/client/wheel", "/api/me", "/api/users", "/api/reports", "/api/report/fixed", "/collect", "/api/worker/start") or path.startswith("/api/admin/")
        # 只拦确认低于最低版本的；比不出先后的（比看板新、分支上跑、冷备回退后：unknown）放行，账号详情与 wait 只提示（#17）
        if minimum and who.via == "token" and commit and not recovery:
            if DI.client_status(commit, DP.RUNNING["commit"], minimum) == "below_minimum":
                self._json(CL.CLIENT_OUTDATED, {"error": f"客户端低于最低版本 {minimum[:7]}：跑 labmon update",
                                               "reason": CL.CLIENT_OUTDATED_REASON, "minimum": minimum, "commit": DP.RUNNING["commit"]})
                return False
        if path == "/api/report":
            try:
                size = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                size = -1
            if size < 0 or size > 160 * 1024:
                self._json(400 if size < 0 else 413, {"error": "报告请求体长度无效或太大"})
                return False
        if path == "/api/notify/send":
            try:
                size = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                size = -1
            if size < 0 or size > 16 * 1024:
                self._json(400 if size < 0 else 413, {"error": "推送请求体长度无效或超过 16 KiB 上限"})
                return False
        if path in ("/api/ephemeral/push", "/api/ephemeral/register"):
            try:
                size = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                size = -1
            if size < 0 or size > EP.PUSH_MAX_BYTES:
                self._json(400 if size < 0 else 413, {"error": "临时主机上报请求体长度无效或超过 128 KiB 上限"})
                return False
        if path == "/api/ephemeral/colab" and self.command == "POST":
            try:
                size = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                size = -1
            if size < 0 or size > EP.COLAB_MAX_BYTES:
                self._json(400 if size < 0 else 413, {"error": "个人 Colab 状态请求体长度无效或超过 8 KiB 上限"})
                return False
        if path == "/api/ephemeral/cleanup" and self.command == "POST":
            try:
                size = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                size = -1
            if size < 0 or size > EP.CLEANUP_MAX_BYTES:
                self._json(400 if size < 0 else 413, {"error": "临时主机清理请求体长度无效或超过 8 KiB 上限"})
                return False
        if path == "/api/account/avatar" and self.command == "POST":
            try:
                size = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                size = -1
            if size < 0 or size > AVATAR_BODY_MAX_BYTES:
                self._json(400 if size < 0 else 413, {"error": f"头像上传请求体长度无效或超过 {AVATAR_BODY_MAX_BYTES // 1024} KiB 上限"})
                return False
        if path in ("/api/queue/add", "/api/queue/rm", "/api/queue/move", "/api/queue/par", "/api/queue/new", "/api/queue/kill", "/api/queue/retry") and self.command == "POST":
            try:
                size = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                size = -1
            if size < 0 or size > QCTL.QUEUE_MAX_BYTES:
                self._json(400 if size < 0 else 413, {"error": "队列操作请求体长度无效或超过 256 KiB 上限"})
                return False
        try:
            ok = self._own(r, path, who)
        except U.Denied as x:
            self._json(x.code, {"error": x.msg})
            return False
        if ok:
            self._authed = True
        return who if ok else False

    def _own(self, r: Route, path: str, who: U.Ident) -> bool:
        """普通用户按对象核（#167，路由表的 own 列）：项目要是他的（users.need_project）、主机要开给他（need_host）、清单登记要是他项目的（need_reg、need_list）。
        不行抛 users.Denied(403)；请求体不是 JSON 对象时已回 400、返回 False。管理员、读的路由（没写 own）不核；没写 own 的写路由普通用户一律 403。
        对象鉴权只在这里定（#19）：项目的主人、登记新项目的名额（need_room）、暂停是不是他下的（need_pause）当场核一次，同一份记成 self.guard(主机)，
        要在锁里再核的业务函数（推配置、改配置、归档、恢复的 check_owner，调度卡与命令行的暂停）都调它，不各自另写。"""
        if r.own == "ext_host":                        # 外部主机双入口（#114/#479）：管理员走 can_ops，且与普通用户一样经 need_external_host 拦截他人私有机
            if who.role == "admin" and not U.can_ops(who, self.entry):
                raise U.Denied(403, "管理员操作外部主机需在内网入口或开启公网平台操作（命令行需 admin 令牌）")
            m = EXT_HOST_PATH.fullmatch(path) or EXT_HOST_ACT.fullmatch(path)
            if m:
                U.need_external_host(who, unquote(m[1]))
            return True
        if r.own == "worker_ctrl":                     # worker start/stop/limit 双路径鉴权（#483/#481）：个人主机严格仅机主本人可管（被共享管理员一律 403）
            sub = path.rsplit("/", 1)[-1]
            body = self._body()
            if body is None:
                return False
            hid = str(body.get("host") or "").strip()
            if who.role == "admin":
                if sub == "start":
                    if self.entry != "lan":
                        raise U.Denied(404, "这项操作要在内网入口做")
                    if "deploy" not in who.scopes:
                        raise U.Denied(403, "这个令牌没有「部署」或「管理员」权限：请在内网入口使用管理员令牌（labmon login --admin）")
                elif "admin" not in who.scopes:
                    raise U.Denied(403, "这个令牌没有「管理员」权限：请使用管理员令牌（labmon login --admin）")
                if hid:
                    U.need_host_manage(who, hid)
                return True
            if sub in ("stop", "limit") and hid:
                eph = EP.active_agent_host(hid)
                if eph is not None and U.owns(who, str(eph.get("project") or "")):
                    return True
            U.need_external_host(who, hid)
            return True
        if r.own == "drain":                           # drain/undrain 双路径鉴权（#739）：管理员要求 admin 作用域+need_host_manage，普通用户仅限本人项目的活跃临时 Agent 主机
            body = self._body()
            if body is None:
                return False
            hid = str(body.get("target") or "").strip()
            if who.role == "admin":
                if "admin" not in who.scopes:
                    raise U.Denied(403, "这个令牌没有「管理员」权限：请使用管理员令牌（labmon login --admin）")
                if hid:
                    U.need_host_manage(who, hid)
                return True
            eph = EP.active_agent_host(hid) if hid else None
            if eph is not None and U.owns(who, str(eph.get("project") or "")):
                return True
            raise U.Denied(403, "这件事只有管理员能做（普通用户仅可 drain 本人项目的临时 Agent 主机）")
        if r.own == "fleet_manage":                    # 组员服务器切换接入调度 / 仅监控（#224）：持有人本人或具平台操作许可的管理员
            if who.role == "admin":
                if not U.can_ops(who, self.entry):
                    raise U.Denied(403, "管理员代切换组员服务器接入需在内网入口或开启公网平台操作（命令行需 admin 令牌）")
                return True
            body = self._body()
            if body is None:
                return False
            U.need_holder(who, str(body.get("id") or ""))
            return True
        if r.own == "ephemeral_stop":                  # 临时主机单向远程停止（#288、#444）：管理员或该实例所属项目的主人；不存在或非本人统一 403 防枚举
            if who.role == "admin":
                return True
            m = EPHEMERAL_STOP_PATH.fullmatch(path)
            hid = unquote(m[1]) if m else ""
            pid = EP.owner_project(hid)
            if pid is None:
                raise U.Denied(403, "只能停止自己项目的临时主机")
            U.need_project(who, pid)
            return True
        if r.own == "ephemeral_cleanup":               # 清理已结束临时主机记录（#366）：管理员或所属项目主人
            if who.role == "admin":
                return True
            body = self._body()
            if body is None:
                return False
            hid = body.get("host_id")
            if isinstance(hid, str) and hid.strip():
                pid = EP.owner_project(hid.strip())
                if pid is not None:
                    U.need_project(who, pid)
            proj = body.get("project")
            if isinstance(proj, str) and proj.strip():
                U.need_project(who, proj.strip())
            return True
        if who.role == "admin":
            # 管理员同样严禁使用他人未共享私有机（#479），且在被共享的他人个人主机上仅限操作本人项目（#481，全量委托 users 唯一判定与 queuectl.check_cross_project）
            _adm_projs_cache: list[set[str] | None] = [None]
            _uh_cache: list[dict[str, dict] | None] = [None]

            def _hcfg(hid_chk: str) -> dict | None:
                if not hid_chk or is_entry(hid_chk):
                    return None
                if _uh_cache[0] is None:
                    _uh_cache[0] = {str(h.get("id")): h for h in user_hosts() if h.get("id")}
                return _uh_cache[0].get(hid_chk) or EP.active_agent_host(hid_chk)

            def _own_projs() -> set[str]:
                if _adm_projs_cache[0] is None:
                    _adm_projs_cache[0] = U.admin_projects(who)
                return _adm_projs_cache[0]

            def _check_cross_in_scope(hid_t: str, root_t: str, jobs_t: str, pid_t: str, snap_t: dict, conflict_code: int = 409) -> None:
                tp = QCTL.pool_for_target(hid_t, who=who)
                if tp and (is_entry(hid_t)):
                    t_home, t_sa = tp.get("worker_home"), False
                else:
                    hc_t = _hcfg(hid_t)
                    t_home = hc_t.get("worker_home") if hc_t else None
                    t_sa = bool(hc_t and CP.host_caps(hc_t).home[0] != "shared")
                try:
                    QCTL.check_cross_project(root_t, jobs_t, pid_t, snap_t, home=t_home, host=hid_t, standalone=t_sa)
                except QCTL.QueueError as e:
                    raise U.Denied(conflict_code if e.code == 409 else e.code, e.msg) from e

            if r.own == "queue":
                if r.method == "GET":
                    qs = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
                    qh = (qs.get("host") or "").strip()
                    if qh and not (is_entry(qh)):
                        U.need_host(who, qh)
                        U.need_host_project(who, qh, (qs.get("project") or "").strip(), host_cfg=_hcfg(qh), own_projs=_own_projs())
                else:
                    body = self._body()
                    if body is None:
                        return False
                    hs_chk = [str(body.get("from_host") or "").strip(), str(body.get("to_host") or "").strip()] \
                        if path == "/api/queue/move" else [str(body.get("host") or "").strip()]
                    for qh in hs_chk:
                        if qh and not (is_entry(qh)):
                            U.need_host(who, qh)
                            U.need_host_project(who, qh, str(body.get("project") or "").strip(), host_cfg=_hcfg(qh), own_projs=_own_projs())
            elif r.own in ("worker", "init", "override", "reg"):
                body = self._body()
                if body is None:
                    return False
                s = lambda k: str(body.get(k) or "")   # noqa: E731
                if r.own == "worker":
                    sub = path.rsplit("/", 1)[-1]
                    hid = s("host")
                    if hid and not (sub == "reset-hist" and hid == "all") and not (is_entry(hid)):
                        U.need_host(who, hid)
                        hc = _hcfg(hid)
                        if U.is_non_owner_personal(who, hc):
                            args = _worker_args(sub, body)
                            if sub == "clean":
                                pid_c = s("project").strip()
                                if not pid_c:
                                    raise U.Denied(403, "在他人共享的个人主机上运行 worker clean 必须通过 --project 指定自己的项目")
                                U.need_host_project(who, hid, pid_c, host_cfg=hc, own_projs=_own_projs())
                            elif sub == "fit":
                                pid_f = s("project").strip()
                                if not pid_f:
                                    raise U.Denied(403, "在他人共享的个人主机上运行 worker fit 必须通过 --project 指定自己的项目")
                                U.need_host_project(who, hid, pid_f, host_cfg=hc, own_projs=_own_projs())
                                if body.get("list") and len(args) == 2:
                                    _check_cross_in_scope(hid, args[0], args[1], pid_f, snapshot(), conflict_code=403)
                            elif sub == "add":
                                pid_a = s("project").strip()
                                if not pid_a:
                                    raise U.Denied(403, "在他人共享的个人主机上运行 worker add 必须通过 --project 指定自己的项目")
                                U.need_host_project(who, hid, pid_a, host_cfg=hc, own_projs=_own_projs())
                                if len(args) == 2:
                                    _check_cross_in_scope(hid, args[0], args[1], pid_a, snapshot(), conflict_code=409)
                            elif sub == "rm":
                                if len(args) == 2:
                                    ps = U.reg_projects(snapshot(), args[0], args[1], hid)
                                    if not ps or len(ps) != 1 or not U.can_host_project(who, hc, next(iter(ps)), own_projs=_own_projs()):
                                        raise U.Denied(403, f"在他人共享的个人主机 {hid} 上只能移除你自己项目的队列登记")
                                    body["project"] = next(iter(ps))
                            elif sub == "reset-hist":
                                U.need_host_project(who, hid, s("project"), host_cfg=hc, own_projs=_own_projs())
                elif r.own == "init":
                    if s("host"):
                        U.need_host(who, s("host"))
                elif r.own == "override":
                    ov_hosts = _strings(body, "hosts")
                    for h in ov_hosts:
                        U.need_host(who, h)
                        U.need_host_project(who, h, s("target"), host_cfg=_hcfg(h), own_projs=_own_projs())
                elif r.own == "reg":
                    items = _reg_items(body, move=path.endswith("/move"))
                    snap_r = snapshot()
                    if path.endswith("/move"):
                        to_h = s("to")
                        to_cfg = None
                        if to_h and not (is_entry(to_h)):
                            U.need_host(who, to_h)
                            to_cfg = _hcfg(to_h)
                        for it in items:
                            fh = it.get("host") or ""
                            fh_cfg = None
                            if fh and not (is_entry(fh)):
                                U.need_host(who, fh)
                                fh_cfg = _hcfg(fh)
                            if U.is_non_owner_personal(who, to_cfg) or U.is_non_owner_personal(who, fh_cfg):
                                pid_r = str(it.get("project") or "")
                                if U.is_non_owner_personal(who, to_cfg):
                                    U.need_host_project(who, to_h, pid_r, host_cfg=to_cfg, own_projs=_own_projs())
                                if U.is_non_owner_personal(who, fh_cfg):
                                    U.need_host_project(who, fh, pid_r, host_cfg=fh_cfg, own_projs=_own_projs())
                                root_r, jobs_r = str(it.get("root") or ""), str(it.get("jobs") or "")
                                if fh and root_r and jobs_r:
                                    ps = U.reg_projects(snap_r, root_r, jobs_r, fh)
                                    if not ps or ps != {pid_r}:
                                        raise U.Denied(403, f"在他人共享的个人主机上只能搬移你自己项目的真实登记（{jobs_r}）")
                                if to_h and root_r and jobs_r:
                                    _check_cross_in_scope(to_h, root_r, jobs_r, pid_r, snap_r, conflict_code=409)
                    else:
                        hid_r = s("host")
                        hc_r = None
                        if hid_r and not (is_entry(hid_r)):
                            U.need_host(who, hid_r)
                            hc_r = _hcfg(hid_r)
                        if U.is_non_owner_personal(who, hc_r):
                            pid_r = s("project").strip()
                            U.need_host_project(who, hid_r, pid_r, host_cfg=hc_r, own_projs=_own_projs())
                            for it in items:
                                root_r, jobs_r = str(it.get("root") or ""), str(it.get("jobs") or "")
                                ps = U.reg_projects(snap_r, root_r, jobs_r, hid_r) if (root_r and jobs_r) else set()
                                if not ps or ps != {pid_r}:
                                    raise U.Denied(403, f"在他人共享的个人主机 {hid_r} 上只能移除你自己项目的真实登记")
            return True
        if r.own == "self" or (r.own is None and r.method == "GET"):
            return True
        if r.own is None:
            raise U.Denied(403, "这件事只有管理员能做：普通用户只能动自己的项目、用开给自己的主机")
        if r.own in ("path", "new"):
            m = PATH_PID.fullmatch(path)
            pid, new = unquote(m[1]) if m else "", r.own == "new"

            def guard(host=None):
                U.need_project(who, pid, new_ok=new)
                if new and r.method == "PUT":            # 第一次推就登记（#161）：名下项目的名额（#18）
                    U.need_room(who, pid)
            self._guard(guard)
            return True
        if r.own == "fleet_srv":                       # 本人持有服务器的曲线（#211）：非本人持有或不存在一律 403（防 ID 枚举）
            sid = unquote(path[len("/fleet/"):-len(".json")])
            try:
                cfg = F.conf()
                U.need_holder(who, sid, cfg)
                if not FV.known(sid, cfg):
                    raise U.Denied(403, "只有持有人本人和管理员能看这台服务器的曲线")
            except (U.Denied, ConfigError):
                raise U.Denied(403, "只有持有人本人和管理员能看这台服务器的曲线")
            return True
        if r.own == "queue":                           # 受控队列 API（#304）：普通用户只能读/改本人项目与有权使用的主机/池
            def _need_target_host(hid: str) -> None:
                if not hid:
                    return
                if is_entry(hid):
                    try:
                        p = resolve_pool(hid, who=who)
                    except ConfigError as e:
                        raise U.Denied(400, str(e)) from e
                    U.need_host(who, p["host_id"] if p else hid)
                else:
                    U.need_host(who, hid)
            if r.method == "GET":
                qs = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
                pid = (qs.get("project") or "").strip()
                if not pid:
                    raise U.Denied(400, "缺少 project 参数")
                U.need_project(who, pid)
                _need_target_host((qs.get("host") or "").strip())
                return True
            body = self._body()
            if body is None:
                return False
            pid = str(body.get("project") or "").strip()
            if not pid:
                raise U.Denied(400, "缺少 project 参数")
            U.need_project(who, pid)
            if path == "/api/queue/move":
                _need_target_host(str(body.get("from_host") or "").strip())
                _need_target_host(str(body.get("to_host") or "").strip())
            else:
                _need_target_host(str(body.get("host") or "").strip())
            return True
        body = self._body()
        if body is None:
            return False
        s = lambda k: str(body.get(k) or "")   # noqa: E731
        if r.own == "report":
            pid = _report_text(body, "project", "项目", 128)
            hid = _report_text(body, "host", "主机", 128)
            if pid:
                U.need_project(who, pid)
            if hid:
                if is_entry(hid):
                    try:
                        p = resolve_pool(hid, who=who)
                    except ConfigError as e:
                        raise U.Denied(400, str(e)) from e
                    if p is None:
                        raise U.Denied(403, "只能报告你可见的主机")
                elif hid not in U.access(who).hosts:
                    raise U.Denied(403, "只能报告你可见的主机")
        elif r.own == "body":                          # 调度卡、项目「管理」：暂停与恢复另核是不是他下的（项目级的，#16）
            pid, pause = s("project"), path in ("/sched/pause", "/sched/resume")

            def guard(host=None):
                U.need_project(who, pid)
                if pause:
                    U.need_pause(who, pid)
            self._guard(guard)
        elif r.own == "init":
            hid = s("host")
            if is_entry(hid):
                try:
                    p = resolve_pool(hid, who=who)
                except ConfigError as e:
                    raise U.Denied(400, str(e)) from e
                U.need_host(who, p["host_id"] if p else hid)
            else:
                U.need_host(who, hid)
        elif r.own == "wait":                          # 等的任务（项目/任务）也只许他自己项目的
            U.need_project(who, s("project"))
            for j in _strings(body, "jobs"):
                U.need_project(who, WT.job_key(j, s("project"))[0])
        elif r.own == "override":                      # 暂停与优先（#16、#27、#535）：项目是他的，--host 只许他能用的（支持 pool[:<id>] 展开）；暂停与恢复另核是不是他下的（users.need_pause）
            pid, pause, hosts = s("target"), path.rsplit("/", 1)[-1] in ("pause", "resume"), _strings(body, "hosts")
            if hosts:
                try:
                    hosts = expand_pool_hosts(hosts, who=who)
                except ConfigError as e:
                    raise U.Denied(400, str(e)) from e
            for h in hosts:
                U.need_host(who, h)

            def guard(host=None):
                U.need_project(who, pid)
                if pause:
                    U.need_pause(who, pid, host)
            self._guard(guard, hosts)
        elif r.own == "worker":
            sub = path.rsplit("/", 1)[-1]
            args = _worker_args(sub, body)
            hid = s("host")
            p, rm_checked = None, False
            if sub == "reset-hist" and hid == "all":
                pass
            elif hid == DOMAIN:                         # 域（#671 B4）不是主机：add 核项目与清单，rm 核这条域登记归他的项目（下面）
                pass
            elif is_entry(hid):
                res_err = None
                try:
                    p = resolve_pool(hid, who=who)
                except ConfigError as e:
                    res_err = e
                if sub == "rm" and p is None and len(args) == 2:
                    # 命名池已被强制删除时，允许普通用户经 need_reg 撤回自己项目在该池的残留登记
                    target_h = PO.locate(*args, pid=pool_id_of(hid))
                    if PO.reg_home(target_h, *args) or not is_pool_id(target_h):
                        body["project"] = U.need_reg(who, target_h, *args)
                        rm_checked = True
                    elif res_err is not None:
                        raise U.Denied(400, str(res_err)) from res_err
                    else:
                        U.need_host(who, hid)
                else:
                    if res_err is not None:
                        raise U.Denied(400, str(res_err)) from res_err
                    U.need_host(who, p["host_id"] if p else hid)
            else:
                U.need_host(who, hid)
            if sub == "add":
                U.need_project(who, s("project"))
                U.need_list(who, *args, s("project"))
            elif sub == "rm":                          # 共有池（#24、#212）：按清单此刻登记在哪核（池的共享队列或池入口；api.worker 同经 pool.locate）
                if not rm_checked:
                    target_h = PO.locate(*args, pid=p["id"] if p else None) if (is_pool_id(hid) and len(args) == 2) else hid
                    body["project"] = U.need_reg(who, target_h, *args)
            elif sub == "clean":
                pid_c = s("project").strip()
                if not pid_c:
                    raise U.Denied(403, "普通用户运行 worker clean 必须通过 --project 指定自己的项目")
                U.need_project(who, pid_c)
            elif sub == "fit":
                pid = s("project").strip()
                if not pid:
                    raise U.Denied(403, "普通用户运行 worker fit 必须通过 --project 指定自己的项目")
                U.need_project(who, pid)
                if body.get("list"):     # fit --list 读这条清单：别的项目名下的清单不给看
                    U.need_list(who, *args, pid)
            elif sub == "reset-hist":
                U.need_project(who, s("project"))
            elif body.get("project"):
                U.need_project(who, s("project"))
        elif r.own == "reg":                           # 页面上搬、移除登记：逐条核
            snap = snapshot()
            items = _reg_items(body, move=path.endswith("/move"))
            if path.endswith("/move"):
                to_h = s("to")
                if is_entry(to_h):
                    try:
                        p = resolve_pool(to_h, who=who)
                    except ConfigError as e:
                        raise U.Denied(400, str(e)) from e
                    U.need_host(who, p["host_id"] if p else to_h)
                else:
                    U.need_host(who, to_h)
                for it in items:
                    pid, root, jobs, host = (it[k] for k in ("project", "root", "jobs", "host"))
                    U.need_project(who, pid)
                    U.need_reg(who, host, root, jobs, pid, snap)
                    U.need_list(who, root, jobs, pid, snap)
            else:
                U.need_project(who, s("project"))
                U.need_host(who, s("host"))
                for it in items:
                    U.need_reg(who, s("host"), it["root"], it["jobs"], s("project"), snap)
                body["home"] = None   # 代办目录由这台主机的现行清单决定（域按项目的域盘，reg_rm 里定）
        return True

    def _guard(self, fn, hosts=()) -> None:
        """_own 定下的对象检查：当场核一次（给了 hosts 就逐台核，否则按项目级核），记成 self.guard 交给要在锁里再核的业务函数。"""
        for h in hosts or (None,):
            fn(h)
        self.guard = fn

    def _cookie(self, raw: str | None) -> str:
        """会话 Cookie：HttpOnly、SameSite=Strict；经 HTTPS 的入口另加 Secure：公网入口（只经 HTTPS 反代用）、配了证书的内网入口（#165）。
        没 TLS 的内网入口不加：Safari 不在 http://127.0.0.1 上存带 Secure 的 Cookie，加了就登录不上。Path 写 /：反代加了前缀时由 nginx 的
        proxy_cookie_path 改成前缀（服务不用知道前缀）。raw 为 None 是清掉。"""
        return (f"{U.COOKIE}={raw or ''}; Path=/; Max-Age={U.SESSION_S if raw else 0}; HttpOnly; SameSite=Strict"
                + ("; Secure" if self.server.secure else ""))

    def _body(self) -> dict | None:
        """POST 的 JSON 请求体；不是 JSON 对象时回 400、返回 None。只读一遍（_own 先读了的，路由里拿同一份）。"""
        if self._got:
            return self._b
        self._got = True
        length = self.headers.get("Content-Length", "0")
        try:
            n = int(length) if re.fullmatch(r"[0-9]+", length) else -1
        except ValueError:
            n = -1
        if n < 0:
            self._json(400, {"error": "Content-Length 要是非负整数"})
            return None
        path = urlsplit(self.path).path
        enc = (self.headers.get("Content-Encoding") or "").strip().lower()
        if path in ("/api/agent/sync", "/api/agent/ack") and enc == "gzip":
            limit = AG.SYNC_MAX_BYTES if path == "/api/agent/sync" else AG.ACK_MAX_BYTES
            if n > limit:
                self._json(413, {"error": f"Agent 请求体长度超过 {limit // 1024} KiB 上限"})
                return None
            raw = self.rfile.read(n) if n else b""
            if len(raw) != n:
                self._json(400, {"error": "请求体未读取完整"})
                return None
            try:
                raw = _gunzip_limited(raw, limit)
            except _PayloadTooLarge:
                self._json(413, {"error": f"Agent 请求体解压后超过 {limit // 1024} KiB 上限"})
                return None
            except (zlib.error, ValueError, EOFError):
                self._json(400, {"error": "gzip 请求体损坏或格式无效"})
                return None
            try:
                body = json.loads(raw)
            except (ValueError, OverflowError):
                body = None
        else:
            try:
                raw = self.rfile.read(n) if n else b"{}"
                body = json.loads(raw) if not n or len(raw) == n else None
            except (ValueError, OverflowError):
                body = None
        if not isinstance(body, dict):
            self._json(400, {"error": "请求体不是 JSON 对象"})
            return None
        self._b = body
        return body

    def _redirect(self, to: str):
        self._send(302, "", extra={"Location": to})

    def _route(self) -> tuple[str, Project | None, str]:
        path = urlsplit(self.path).path
        parts = [p for p in path.split("/") if p]
        if parts[:1] == ["p"] and len(parts) >= 2:
            return path, self.board.projects.get(parts[1]), "/".join(parts[2:])
        return path, None, ""

    def _client_tokens(self, tokens: list[dict]) -> None:
        now = time.time()
        for token in tokens:
            seen = token.get("client_seen")
            token["client_status"] = ("inactive" if seen and now - seen > U.CLIENT_RECENT_S else
                                      DI.client_status(token.get("client_commit"), DP.RUNNING["commit"], self.board.min_client_commit))

    def _client_skill_changes(self, running: str | None) -> list[str]:
        cli = self.headers.get(CLIENT_HEADER)
        if not cli or not running or cli == running:
            return []
        st = DI.client_status(cli, running, self.board.min_client_commit)
        return DI.skill_diff_commits(cli, running) if st in ("outdated", "below_minimum") else []

    def _board_urls_info(self) -> dict:
        """读取当前看板双入口与 CA 状态（复用唯一 serve.board_urls，配置异常时安全降级）。"""
        try:
            return board_urls(server_conf(), lan_secure=self.board.secure)
        except ConfigError:
            return {"lan": None, "public": None, "public_exact": False, "has_ca": False}

    def _me(self, who: U.Ident) -> dict:
        """GET /api/me 与页面上的 ME：users.me 加上在跑的代码是哪个提交、何时启动（deploy.RUNNING；部署脚本等它换成新提交，#164）。"""
        out = U.me(who, self.entry) | {"commit": DP.RUNNING["commit"], "started": DP.RUNNING["started"]}
        if changes := self._client_skill_changes(DP.RUNNING["commit"]):
            out["skill_changes"] = changes
        person, perr = U.person_of(who.name)
        out["fleet_person"] = person                   # 本人绑定的组内人员名（#19、#211）；错误详情含冲突账号名，仅给管理员
        if out["admin"]:
            out["fleet_person_error"] = perr
        if out["account"]:                             # 浏览器会话（「我的账号」）：自己的推送（只有打码的目标，#167）
            self._client_tokens(out["tokens"])
            out["push"] = S.push_view(who.name, admin=out["admin"])
        out["colab"] = EP.get_colab(who.name)          # 个人 Colab 额度状态（#281，仅本人可见）
        out["ephemeral_urls"] = list(self.board.ephemeral_urls)   # 可选海外推模式边缘入口（#435，不含凭据）
        b_urls = self._board_urls_info()
        out["has_ca"] = b_urls["has_ca"]                          # 是否配置了内网自签 CA 公钥（#477，不含路径）
        out["board_urls"] = {"lan": b_urls["lan"], "public": b_urls["public"], "public_exact": b_urls["public_exact"]}   # 内网/公网双入口根地址（#822、#852，不含凭据）
        return out

    def _me_packed(self, who: U.Ident) -> tuple[str, tuple]:
        """序列化当前请求的 ME 对象并生成精确缓存签名（覆盖账号、角色、内公网入口与全部 ME 字段，#524）。"""
        me_json = json.dumps(self._me(who), ensure_ascii=False)
        me_sig = (who.name, who.role, self.entry, hashlib.sha256(me_json.encode("utf-8")).hexdigest())
        return me_json, me_sig

    def _is_ui_bust(self) -> bool:
        """前端版本更新强制刷新（#823）：带 _ui 查询参数时强制 200 + no-store，跳过 304 与代理/浏览器缓存。"""
        q = urlsplit(self.path).query
        return bool(q) and "_ui" in parse_qs(q, keep_blank_values=True)

    def _page(self, html: str | bytes, who: U.Ident):
        """发一个页面：把 ME 填进去（_me，与 /api/me 同一份；页面按它藏平台操作与写按钮），下发 private, no-cache + ETag（#460）；带 _ui 时强制 no-store（#823）。"""
        html = html.decode() if isinstance(html, bytes) else html
        bust = self._is_ui_bust()
        return self._send(200, C.fill(html, "ME", self._me(who)), cache="no-store" if bust else "private, no-cache", etag=not bust)

    def _login_page(self):
        """登录页：已登录的直接回 next；还没有任何账号时页面上写怎么在本机建第一个管理员。"""
        nxt = safe_next(parse_qs(urlsplit(self.path).query).get("next", [""])[0])
        try:
            U.ident(self.headers)
            return self._redirect("./" + nxt)
        except U.Denied:
            pass
        return self._send(200, C.render_page("login.html", {"empty": not U.any_user(), "entry": self.entry, "entry_name": U.ENTRIES[self.entry], "next": nxt,
                                                            "pw_min": U.PW_MIN, "lock_min": U.LOCK_S // 60, "fails": U.FAIL_MAX}))

    # ---------- 请求 ----------
    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        if not self._gate():
            return
        path, proj, rest = self._route()
        who = self._allow(path)
        if who is False:
            return
        if path == "/login":
            return self._login_page()
        if path == "/favicon.ico":                     # 页面自带图标；浏览器照样来要，回个空的，不进日志
            return self._send(204, b"", "image/x-icon")
        if path.startswith("/assets/"):                # 带内容哈希的静态资源（#460/#518）：只查内存白名单，直接复用文件名 12 位哈希作 ETag 免重算 sha256
            name = path[len("/assets/"):]
            if "/" in name:
                asset = None
            else:
                with _ASSETS_LOCK:
                    asset = C.static_assets().get(name)
            if asset is None:
                return self._send(404, "not found", "text/plain; charset=utf-8")
            raw, gz, ctype = asset
            hm = _ASSET_HASH_RE.search(name)
            if hm:
                h12 = hm.group(1)
                packed = (raw, gz if len(raw) >= GZIP_MIN_BYTES else None, f'"{h12}"', f'"{h12}-gzip"' if len(raw) >= GZIP_MIN_BYTES else None)
                return self._send_packed(packed, ctype, cache="private, max-age=31536000, immutable")
            return self._send(200, raw, ctype, cache="private, max-age=31536000, immutable", etag=True, gz_body=gz)
        if path == "/healthz":
            return self._json(200, health())
        if path == "/api/reports":
            return self._json(200, {"reports": report_headers()})
        if path == "/api/me":
            return self._json(200, self._me(who))
        am = AVATAR_PATH.fullmatch(path)
        if am:
            # 先按内存 users._read() 的 avatar_v 判 304，未命中再 read_bytes() 避免多余读盘（#518）
            meta = U.avatar_meta(unquote(am[1]))
            if not meta:
                return self._json(404, {"error": "头像不存在"})
            _, mime, ver, fpath = meta
            tag = f'"{ver}"'
            av_extra = {"Content-Security-Policy": "default-src 'none'; sandbox", "ETag": tag}
            if self.command in ("GET", "HEAD") and _etag_matches(self.headers.get("If-None-Match"), tag) and fpath.is_file():
                return self._send(200, b"", mime, cache="private, max-age=86400", extra=av_extra, etag=True, etag_val=tag)
            try:
                data = fpath.read_bytes()
            except OSError:
                return self._json(404, {"error": "头像不存在"})
            return self._send(200, data, mime, cache="private, max-age=86400", extra=av_extra, etag=True, etag_val=tag)
        if path == "/api/ephemeral/colab":
            return self._json(200, EP.get_colab(who.name))
        if path == "/api/ephemeral/usage":
            qs = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            raw_days = (qs.get("days") or "7").strip()
            try:
                days = int(raw_days)
            except ValueError:
                return self._json(400, {"error": "days 只接受 7 或 30"})
            try:
                return self._json(200, EP.usage_summary(who, days=days))
            except EP.EphemeralError as x:
                return self._json(x.code, {"error": x.msg})
        if path == "/api/users":
            got = U.listing(directory=True)
            for u in got["users"]:                     # 各人填没填推送（#167；目标不给管理员看）
                self._client_tokens(u["tokens"])
                u["push"] = S.push_view(u["name"], include_quota=False).get("set", False)
            try:
                got["board"] = board_urls(server_conf(), lan_secure=self.board.secure)
            except ConfigError:
                got["board"] = {"lan": None, "public": None, "public_exact": False, "has_ca": False}
            return self._json(200, got)
        if path == "/api/pools/options":
            try:
                return self._json(200, PO.manage_data(snapshot(), who=who))
            except ConfigError as x:
                return self._json(409, {"error": str(x)})
        if path == "/api/admin/deploy":
            qs = parse_qs(urlsplit(self.path).query)
            out = DP.status()
            if (qs.get("diag") or [""])[0].strip() == "1":
                out = {**out, "diag": DP.diag()}
            return self._json(200, out)
        if path == "/api/agent/poll":
            if self.board.shutdown_ev.is_set():
                return self._json(503, {"error": "看板服务正在重启，请稍后重试", "shutting_down": True})
            try:
                self.connection.settimeout(None)       # 长轮询期间取消空闲连接读超时，防止误杀（#518）
            except OSError:
                pass
            qs = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            try:
                timeout = float(qs.get("timeout") or AG.POLL_MAX_S)
            except ValueError:
                timeout = float(AG.POLL_MAX_S)
            try:
                out = AG.poll(
                    who.host_id,
                    timeout=timeout,
                    since_put_sig=(qs.get("put_sig") or "").strip(),
                    stop_ev=self.board.shutdown_ev,
                    instance_id=who.instance_id,
                )
            except U.Denied as x:
                return self._json(x.code, {"error": x.msg})
            except ConfigError as x:
                return self._json(409, {"error": str(x), "standby": True})
            if out.get("shutting_down") or self.board.shutdown_ev.is_set():
                return self._json(503, {"error": "看板服务正在重启，请稍后重试", "shutting_down": True})
            return self._json(200, out)
        if path == "/api/agent/bundle":
            try:
                out = AG.bundle()
            except Exception as x:  # noqa: BLE001
                return self._json(503, {"error": f"打包 worker 代码失败：{x}"})
            return self._json(200, out)
        if path in ("/api/client/install.sh", "/api/client/ca.crt", "/api/client/wheel", "/api/client/ephemeral.py", "/api/client/agent.py"):
            return self._client(path.rsplit("/", 1)[-1])
        if path == "/api/hosts/external/candidates":
            return self._json(200, U.share_candidates())
        if path == "/api/hosts":
            qs = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            pid = (qs.get("project") or "").strip() or None
            if pid:
                try:
                    PJ.require(pid)
                    if who.role != "admin":
                        U.need_project(who, pid)
                except (U.Denied, PJ.Refused) as x:
                    return self._json(x.code, {"error": x.msg})
                if bad := A.unknown_project(pid, require=True):
                    return self._json(409, {"error": bad})
            got = A.hosts(who=who, project=pid)
            if who.role != "admin":                    # 普通用户只列开给他的主机与所属共有池（#167、#212）
                acc = U.access(who)
                ok = acc.allowed | PO.user_pool_hosts(who)
                my_pids = set(PO.user_pools(who))
                got["hosts"] = [dict(h, home_with=[x for x in h["home_with"] if x in ok]) for h in got["hosts"] if str(h.get("id")) in ok]
                got["pools"] = [p for p in got.get("pools") or [] if p.get("id") in my_pids]
            return self._json(200, got, cache="private, no-cache", etag=True)
        if path == "/api/disk":
            return self._json(200, A.my_disk(who, snapshot()))
        if path == "/api/disk/detail.json":
            f = state_dir() / "snapshot.json"
            snap_sig = file_sig(f)
            if snap_sig is None:
                return self._send(503, "{}", "application/json")
            lkey, ver = _vis_cache_parts(who, snap_sig)
            packed = _ver_cache_get(_DISK_DETAIL_CACHE, lkey, ver)
            if packed is None:
                snap = snapshot()
                data = {"disk": U.view_disk(who, snap, lite=False), "generated": (snap or {}).get("generated")}
                raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                packed = _pack_response(raw)
                if file_sig(f) == snap_sig:
                    _ver_cache_put(_DISK_DETAIL_CACHE, lkey, ver, packed, _DISK_DETAIL_CACHE_MAX)
            return self._send_packed(packed, "application/json", cache="private, no-cache")
        if path == "/api/overview/occ.json":
            f = state_dir() / "snapshot.json"
            snap_sig = file_sig(f)
            if snap_sig is None:
                return self._send(503, "{}", "application/json")
            q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            days: float = 7.0
            if "days" in q:
                try:
                    d = float(q["days"])
                    if math.isfinite(d):
                        days = max(1.0, min(7.0, d))
                except (ValueError, TypeError):
                    pass
            vis_lkey, ver = _vis_cache_parts(who, snap_sig)
            lkey = (vis_lkey, round(days, 3))
            packed = _ver_cache_get(_OVERVIEW_OCC_CACHE, lkey, ver)
            if packed is None:
                raw = json.dumps(U.view_occ(who, snapshot(), days=days), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                packed = _pack_response(raw)
                if file_sig(f) == snap_sig:
                    _ver_cache_put(_OVERVIEW_OCC_CACHE, lkey, ver, packed, _OVERVIEW_OCC_CACHE_MAX)
            return self._send_packed(packed, "application/json", cache="private, no-cache")
        hm = HOST_SERIES_PATH.fullmatch(path)
        if hm:
            f = state_dir() / "snapshot.json"
            snap_sig = file_sig(f)
            if snap_sig is None:
                return self._send(503, "{}", "application/json")
            hid = unquote(hm[1])
            vis_lkey, ver = _vis_cache_parts(who, snap_sig)
            lkey = (vis_lkey, hid)
            packed = _ver_cache_get(_HOST_SERIES_CACHE, lkey, ver)
            if packed is None:
                data = U.view_host_series(who, snapshot(), hid)
                if data is None:
                    return self._json(404, {"error": "没有这台主机或无权查看"})
                raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                packed = _pack_response(raw)
                if file_sig(f) == snap_sig:
                    _ver_cache_put(_HOST_SERIES_CACHE, lkey, ver, packed, _HOST_SERIES_CACHE_MAX)
            return self._send_packed(packed, "application/json", cache="private, no-cache")
        if path == "/api/queue/ls":
            qs = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            try:
                out = QCTL.ls_queues(
                    who, (qs.get("project") or "").strip(),
                    host=(qs.get("host") or "").strip() or None,
                    jobs=(qs.get("jobs") or "").strip() or None,
                    root=(qs.get("root") or "").strip() or None,
                    snap=snapshot(),
                )
            except QCTL.QueueError as x:
                return self._json(x.code, {"error": x.msg})
            return self._json(200, out)
        if path == "/api/queue/log":
            qs = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            raw_lines = (qs.get("lines") or "200").strip()
            try:
                lines_n = int(raw_lines)
            except ValueError:
                return self._json(400, {"error": "lines 必须是整数"})
            try:
                out = QCTL.read_job_log(
                    who, (qs.get("project") or "").strip(),
                    (qs.get("host") or "").strip(),
                    (qs.get("jobs") or "").strip(),
                    (qs.get("job") or "").strip(),
                    root=(qs.get("root") or "").strip() or None,
                    lines=lines_n,
                    snap=snapshot(),
                )
            except QCTL.QueueError as x:
                return self._json(x.code, {"error": x.msg})
            return self._json(200, out)
        m = PROJECT_CONFIG_PATH.fullmatch(path)
        if m:
            try:
                got = PJ.get_config(unquote(m[1]))
            except PJ.Refused as x:
                return self._json(x.code, {"error": x.msg})
            return self._send(200, json.dumps(got, ensure_ascii=False, separators=(",", ":")), "application/json", extra={"ETag": f'"{got["ver"]}"'})
        m = PROJECT_READ_PATH.fullmatch(path)
        if m:
            return self._project_read(unquote(m[1]), m[2], who)
        if path == "/api/admin/backup":                # 冷备（#163）：状态根与主机清单打一个包，不含秘密（backup.make）
            name, data = BK.make_bytes()
            log(f"备份由 {who.name} 取走：{name}，{len(data) // 1024} KiB")
            return self._send(200, data, "application/gzip", extra={"Content-Disposition": f'attachment; filename="{name}"'})
        if path == "/intro.html":
            packed = _intro_html_packed()
            if packed is None:
                return self._send(404, "not found", "text/plain; charset=utf-8")
            return self._send_packed(packed, "text/html; charset=utf-8", cache="private, no-cache")
        if path in ("/", "/index.html"):
            packed = _overview_packed(who)
            if packed is None or (packed[0] is not None and packed[0] in (b"{}", b"null", b"")):
                return self._send(503, "<meta charset=utf-8><meta http-equiv=refresh content=5><p>第一次采集还没完成，稍候自动刷新。")
            me_json, me_sig = self._me_packed(who)
            shell_sig = C.asset_sig()
            hkey = ("overview", str(state_dir()), str(hosts_file()), who.name, who.role, self.entry)
            hver = (packed[2], me_sig, shell_sig)
            hpacked = _ver_cache_get(_HTML_CACHE, hkey, hver)
            if hpacked is None:
                html = C.fill_raw(C.render_page_raw("overview.html", _packed_raw(packed).decode("utf-8"), asset_prefix="assets/"), "ME", me_json)
                hpacked = _pack_response(html.encode("utf-8"))
                _ver_cache_put(_HTML_CACHE, hkey, hver, hpacked, _HTML_CACHE_MAX)
            bust = self._is_ui_bust()
            return self._send_packed(hpacked, "text/html; charset=utf-8", cache="no-store" if bust else "private, no-cache", etag=not bust)
        if path == "/records.json":
            q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            try:
                n, before = min(int(q.get("limit") or 200), 1000), float(q["before"]) if q.get("before") else None
            except ValueError:
                return self._json(400, {"error": "limit、before 要写数字"})
            host_q, who_q, q_str, cat, has_cats = q.get("host") or None, q.get("who") or None, q.get("q") or None, q.get("cat") or None, "cats" in q
            to_q, ncat_q, nres_q = q.get("to") or None, q.get("ncat") or None, q.get("nres") or None
            rec_sig = records_sig()
            vis_lkey, vis_ver = _vis_cache_parts(who)
            rkey = (vis_lkey, n, before, host_q, who_q, q_str, cat, has_cats, to_q, ncat_q, nres_q)
            rver = (rec_sig, vis_ver)
            packed = _ver_cache_get(_RECORDS_CACHE, rkey, rver)
            if packed is None:
                f = dict(host=host_q, who=who_q, q=q_str, to=to_q, ncat=ncat_q, nres=nres_q, see=U.visible(who))
                cats = Counter() if has_cats else None
                rows = records(**f, cat=cat, before=before, limit=n + 1, out_cats=cats)
                ev_v = U.event_view(who)
                raw = json.dumps({"rows": [ev_v(e) for e in rows[:n]], "more": len(rows) > n, "cats": cats}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                packed = _pack_response(raw)
                if records_sig() == rec_sig:
                    _ver_cache_put(_RECORDS_CACHE, rkey, rver, packed, _RECORDS_CACHE_MAX)
            return self._send_packed(packed, "application/json", cache="private, no-cache")
        if path == "/overview.json":
            packed = _overview_packed(who)
            if packed is None:
                return self._send(503, "{}", "application/json")
            return self._send_packed(packed, "application/json", cache="private, no-cache")
        if path == "/fleet/op.json":
            return self._json(200, FO.view())
        if path == "/fleet/pools.json":
            return self._json(200, FO.pools_view())
        if path == "/fleet/plan.json":
            q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            try:
                cfg = F.conf()
                if not cfg:
                    return self._send(404, "{}", "application/json")
                out = FB.preview(cfg, q.get("kind", "open"), q.get("sid") or None, q.get("person"), q.get("pool"), account=who.name, spec=q.get("spec") or None)
            except (ConfigError, PF.PlatformError) as x:
                return self._json(409, {"error": str(x)})
            return self._json(200, out)
        if path.startswith("/fleet/person/") and path.endswith(".json"):
            name = unquote(path[len("/fleet/person/"):-len(".json")])
            if not PF.NAME_RE.match(name):
                return self._send(404, "{}", "application/json")
            return self._json(200, FV.person(name), cache="private, no-cache", etag=True)
        if path.startswith("/fleet/") and path.endswith(".json"):
            sid = unquote(path[len("/fleet/"):-len(".json")])
            try:
                ok = FV.known(sid, F.conf())
            except ConfigError:
                ok = False
            if not ok:
                return self._send(404, "{}", "application/json")
            return self._json(200, FV.detail(sid), cache="private, no-cache", etag=True)
        if proj is None:
            return self._send(404, f"<meta charset=utf-8><p>没有这个项目。<a href='{root_rel(path)}'>返回</a>")
        if not path.endswith("/") and rest == "":
            return self._redirect(path.rsplit("/", 1)[-1] + "/")        # /p/<id> → <id>/：相对地址，反代加了前缀也对（#165）
        if rest in ("", "index.html"):
            entry = _proj_snap_entry(proj)
            if entry is not None:                       # HTTP 服务模式复用 snapshot.json 字节渲染外链静态资源的轻量 HTML 壳并按逻辑键原地覆写缓存（#460/#524/#530）
                _, packed, snap_title, _ = entry
                title = snap_title or proj.cfg.get("title") or proj.id
                me_json, me_sig = self._me_packed(who)
                shell_sig = C.asset_sig()
                hkey = ("page", str(proj.out / "snapshot.json"), who.name, who.role, self.entry)
                hver = (packed[2], title, me_sig, shell_sig)
                hpacked = _ver_cache_get(_HTML_CACHE, hkey, hver)
                if hpacked is None:
                    html = C.fill_raw(C.render_page_raw("page.html", _packed_raw(packed).decode("utf-8"), title=title, asset_prefix="../../assets/"), "ME", me_json)
                    hpacked = _pack_response(html.encode("utf-8"))
                    _ver_cache_put(_HTML_CACHE, hkey, hver, hpacked, _HTML_CACHE_MAX)
                bust = self._is_ui_bust()
                return self._send_packed(hpacked, "text/html; charset=utf-8", cache="no-store" if bust else "private, no-cache", etag=not bust)
            if (f := proj.out / "index.html").exists():
                return self._page(f.read_bytes(), who)
            return self._send(503, "<meta charset=utf-8><meta http-equiv=refresh content=5><p>第一次采集还没完成，稍候自动刷新。")
        if rest == "snapshot.json":
            entry = _proj_snap_entry(proj)
            if entry is None:
                return self._send(503, "{}", "application/json")
            return self._send_packed(entry[1], "application/json", cache="private, no-cache")
        if rest == "events.json":
            q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
            days: int | float = 30
            if "days" in q:
                try:
                    d = float(q["days"])
                    if math.isfinite(d):
                        days = max(1, min(30, d))
                except (ValueError, TypeError):
                    pass
            entry = _proj_snap_entry(proj)
            ps_sig = entry[0] if entry is not None else None
            sd = state_dir()
            ov_sig = file_sig(sd / "snapshot.json")
            rec_sig = records_sig()
            us_sigs = usage_sig() if days > 7 else ()
            vis_lkey, vis_ver = _vis_cache_parts(who, ov_sig)
            ekey = (vis_lkey, proj.id, str(proj.out / "snapshot.json"), round(float(days), 3))
            ever = (ps_sig, rec_sig, us_sigs, vis_ver)
            packed = _ver_cache_get(_EVENTS_RESP_CACHE, ekey, ever)
            if packed is None:
                ev = proj_events(proj, days=days)
                is_admin = who.role == "admin"
                if is_admin:
                    snap_cur = snapshot()
                    own_projs, vis_hosts, _, _, _ = U._view_scope(who, snap_cur)
                    keep_occ: bool | set[str] = U._admin_detail_hosts(who, snap_cur, vis_hosts)
                    see = U.visible(who)
                else:
                    acc = U.access(who)
                    own_projs = acc.projects
                    keep_occ = False
                    see = U.visible(who, acc)
                out_occ = U.clean_occ(ev.get("occ"), own_projs, keep_others=keep_occ)
                ev_v = U.event_view(who)
                color_projs = set(own_projs)
                if is_admin:
                    for rows in out_occ.values():
                        if isinstance(rows, list):
                            for r in rows:
                                if isinstance(r, dict) and r.get("p"):
                                    color_projs.add(str(r["p"]))
                out_ev = {
                    "events": {h: [ev_v(e) for e in es if see(e)] for h, es in ev["events"].items()},
                    "occ": out_occ,
                    "colors": {k: v for k, v in (ev.get("colors") or {}).items() if k in color_projs},
                }
                raw = json.dumps(out_ev, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                packed = _pack_response(raw)
                us_now = usage_sig() if days > 7 else ()
                if records_sig() == rec_sig and us_now == us_sigs and file_sig(proj.out / "snapshot.json") == ps_sig and file_sig(sd / "snapshot.json") == ov_sig:
                    _ver_cache_put(_EVENTS_RESP_CACHE, ekey, ever, packed, _EVENTS_RESP_CACHE_MAX)
            return self._send_packed(packed, "application/json", cache="private, no-cache")
        return self._send(404, "not found", "text/plain; charset=utf-8")

    def _project_read(self, pid: str, what: str, who: U.Ident):
        """GET /api/project/<id>/(status|disk|records)（#52，api.status、api.disk、api.records）：回 {rc, out, err, data}；没登记 404。
        项目主人已由 _own 核过；status 的 CPU 取看的人能看的全局快照（users.view），records 按 users.visible 筛。"""
        try:
            PJ.require(pid)
        except PJ.Refused as x:
            return self._json(x.code, {"error": x.msg})
        if what == "status":
            return self._json(200, A.status(pid, U.view(who, snapshot()), viewer=who.name))
        if what == "disk":
            return self._json(200, A.disk(pid))
        q = {k: v[0] for k, v in parse_qs(urlsplit(self.path).query).items()}
        try:
            n = max(1, min(int(q.get("limit") or 30), 1000))
        except ValueError:
            return self._json(400, {"error": "limit 要写数字"})
        return self._json(200, A.records(pid, q.get("host") or None, q.get("cat") or None, q.get("q") or None, n, U.visible(who), who=who))

    def _standby(self, path: str) -> bool:
        """备用（#163）：写请求（POST、PUT）到主那台做，回 409；登录、账号、部署照收（standby_ok）。回了就是 True。
        命令行的接口（#162：wait、check、worker、pause 等，与读的 CLI_READS：主机列表、项目配置）同样过这道：client.toml 里几个地址时客户端认 standby 接着试下一个。"""
        if LS.primary() or standby_ok(path):
            return False
        self._json(409, {"error": LS.text() or "这台看板服务是备用：要动东西到主那台做", "standby": True})   # standby：命令行（client.call）接着试下一个地址
        return True

    def do_POST(self):
        if not self._gate():
            return
        path, proj, rest = self._route()
        who = self._allow(path)
        if who is False:
            return
        # 通过入口、权限与主备检查后统一读完 POST 请求体，避免关连接时截断响应（#206、#209）。
        if self._body() is None:
            return
        if path.startswith("/api/"):
            return self._api(path[len("/api/"):], who)
        if path.startswith("/renew/"):
            return self._renew(path)
        if path.startswith("/fleet/probe/"):
            return self._probe(path[len("/fleet/probe/"):])
        if path == "/fleet/pools/refresh":
            return self._fleet_pools_refresh(who)
        if path.startswith("/fleet/op/"):
            return self._fleet_op(path[len("/fleet/op/"):], who)
        if path.startswith("/sched/"):
            return self._sched(path[len("/sched/"):], who)
        if path.startswith("/project/"):
            return self._project(path[len("/project/"):], who)
        if path.startswith("/reg/"):
            return self._reg(path[len("/reg/"):], who)
        if path != "/collect" and (proj is None or rest != "collect"):
            return self._send(404, "{}", "application/json")
        try:
            self.connection.settimeout(None)           # 立即采集等待期间取消 15s 空闲读超时，避免写回时误杀（#518）
        except OSError:
            pass
        is_fresh = "fresh" in parse_qs(urlsplit(self.path).query, keep_blank_values=True)
        wait_s = COLLECT_FRESH_LAN_TIMEOUT if (is_fresh and self.entry == "lan") else COLLECT_HTTP_TIMEOUT
        if path == "/collect":
            done = self.board.overview.collect_now(timeout=wait_s, fresh=is_fresh)
            if not done:
                return self._json(504, {"error": "采集超时：后台仍在采集中，稍候自动刷新"})
            if done == "cached":                               # 离上一轮不到 MIN_GAP 秒：没采，回的是现有快照，页面据此提示
                snap = live_snapshot() or None
                if snap is None:
                    return self._json(504, {"error": "采集超时：后台仍在采集中，稍候自动刷新"})
                return self._json(200, {**U.view(who, snap, lite=True), "cached": True})
            packed = _overview_packed(who)
            if packed is None:
                return self._json(504, {"error": "采集超时：后台仍在采集中，稍候自动刷新"})
            use_gz = packed[1] is not None and _accepts_gzip(self.headers.get("Accept-Encoding"))
            return self._send(200, b"" if use_gz else _packed_raw(packed), "application/json", cache="no-store", gz_body=packed[1])
        done = proj.collect_now(timeout=wait_s, fresh=is_fresh)
        snap = proj.snapshot()
        if not done or snap is None:
            return self._json(504, {"error": "采集超时：后台仍在采集中，稍候自动刷新"})
        if done == "cached":                                   # 离上一轮不到 MIN_GAP 秒：没采，回的是现有快照，页面据此提示
            snap = {**snap, "cached": True}
        return self._json(200, snap)

    def _req_base_url(self) -> str | None:
        host = (self.headers.get("Host") or "").strip()
        if not host:
            return None
        scheme = "https" if (self.entry == "public" or self.server.secure) else "http"
        return f"{scheme}://{host}"

    def _edit_external_req(self, path: str, who: U.Ident) -> bool:
        """外部主机修改唯一入口（PUT / PATCH /api/hosts/external/<id> 共用，#481）。"""
        em = EXT_HOST_PATH.fullmatch(path)
        if not em:
            return False
        body = self._body()
        if body is None:
            return True
        hid = unquote(em[1])
        try:
            out = EH.edit_external(hid, body, who, base_url=self._req_base_url())
        except U.Denied as x:
            self._json(x.code, {"error": x.msg})
            return True
        except ConfigError as x:
            self._json(409, {"error": str(x)})
            return True
        self.board.overview.wake.set()
        log(f"外部主机：{who.name} 修改了 {hid}")
        self._json(200, out)
        return True

    def do_PATCH(self):
        """局部修改外部主机配置与共享成员（PATCH /api/hosts/external/<id>）。"""
        if not self._gate():
            return
        path = urlsplit(self.path).path
        who = self._allow(path)
        if who is False:
            return
        if self._edit_external_req(path, who):
            return
        return self._json(404, {"error": "没有这个接口"})

    def do_PUT(self):
        """推项目配置（PUT /api/project/<id>/config）与修改外部主机（PUT /api/hosts/external/<id>）。"""
        if not self._gate():
            return
        path = urlsplit(self.path).path
        who = self._allow(path)
        if who is False:
            return
        if self._edit_external_req(path, who):
            return
        m = PROJECT_CONFIG_PATH.fullmatch(path)
        if not m:
            return self._json(404, {"error": "没有这个接口"})
        body = self._body()
        if body is None:
            return
        pid, files = unquote(m[1]), body.get("files") or {}
        if not isinstance(body.get("text"), str) or not isinstance(files, dict):
            return self._json(400, {"error": "请求体要有 text（monitor.toml 的全文）与 files（{done_when 的路径: 内容或 null}）"})
        base = (self.headers.get("If-Match") or "").strip().strip('"') or None
        try:
            r = PJ.put_config(pid, body["text"], files, base, owner=who.name, by=f"经看板接口（{who.name}）",
                              ops=U.can_ops(who, self.entry), check_owner=self.guard)
        except U.Denied as x:
            return self._json(x.code, {"error": x.msg, **x.extra})
        except PJ.Refused as x:
            return self._json(x.code, {"error": x.msg, **({"ver": x.ver} if x.ver else {})})
        self.board.sync()
        p = self.board.projects.get(pid)
        if p and r["changed"]:
            p.wake.set()                                  # 下一轮就按新配置采（once 开头按修改时间重读）
        msg = (f"登记了项目 {pid}" if r["created"] else f"推上来了 {pid}：" + ("、".join(r["changed"]) or "没有改动"))
        if r["created"] or r["changed"]:
            log(f"项目：{msg}（{who.name}）")
        return self._send(200, json.dumps({**r, "msg": msg}, ensure_ascii=False, separators=(",", ":")), "application/json", extra={"ETag": f'"{r["ver"]}"'})

    def do_DELETE(self):
        """删除外部主机（DELETE /api/hosts/external/<id>）或清除本人自定义头像（DELETE /api/account/avatar）。"""
        if not self._gate():
            return
        path = urlsplit(self.path).path
        who = self._allow(path)
        if who is False:
            return
        if path == "/api/account/avatar":
            if self._body() is None:
                return
            try:
                out = U.clear_avatar(who.name)
            except U.Denied as x:
                return self._json(x.code, {"error": x.msg})
            except ConfigError as x:
                return self._json(409, {"error": str(x)})
            return self._json(200, out)
        em = EXT_HOST_PATH.fullmatch(path)
        if not em:
            return self._json(404, {"error": "没有这个接口"})
        body = self._body()
        if body is None:
            return
        hid = unquote(em[1])
        try:
            out = EH.remove_external(hid, who, force=bool(body.get("force")))
        except U.Denied as x:
            return self._json(x.code, {"error": x.msg, **x.extra})
        except ConfigError as x:
            return self._json(409, {"error": str(x)})
        self.board.overview.wake.set()
        log(f"外部主机：{who.name} 删除了 {hid}")
        return self._json(200, out)

    def _api(self, act: str, who: U.Ident | None):
        """账号（#160，users.py）：登录、用设置码设口令、退出不要登录；改口令、自己的令牌只认浏览器会话；/api/users/* 只给管理员（路由表定）。
        口令、设置码、令牌原文只在请求体与这一次回话里，不进日志。"""
        body = self._body()
        if body is None:
            return
        ua = (self.headers.get("User-Agent") or "")[:160]
        s = lambda k: str(body.get(k) or "")   # noqa: E731
        try:
            if act in ("login", "setup"):
                raw, name = (U.login(s("name"), s("password"), self.entry, ua) if act == "login" else
                             U.setup(s("name"), s("code"), s("password"), self.entry, ua))
                self.cookies.append(self._cookie(raw))
                return self._json(200, {"name": name, "msg": "口令设好了，已登录" if act == "setup" else "已登录"})
            if act == "logout":
                U.logout(self.headers)
                self.cookies.append(self._cookie(None))
                return self._json(200, {"msg": "已退出"})
            if act == "password":
                return self._json(200, {"msg": U.change_pw(who, s("old"), s("new"))})
            if act == "account/avatar":
                raw_data = body.get("data")
                if not isinstance(raw_data, str) or not raw_data.strip():
                    return self._json(400, {"error": "请提供头像图片数据"})
                b64 = raw_data.strip()
                if b64.startswith("data:"):
                    if "," not in b64:
                        return self._json(400, {"error": "头像数据格式无效"})
                    b64 = b64.split(",", 1)[1]
                try:
                    raw = base64.b64decode(b64, validate=True)
                except ValueError:
                    return self._json(400, {"error": "头像数据不是有效的 Base64 编码"})
                try:
                    return self._json(200, U.set_avatar(who.name, raw))
                except ConfigError as x:
                    return self._json(409, {"error": str(x)})
            if act == "tokens/add":
                raw, tok = U.token_add(who.name, s("name"), body.get("scopes") if isinstance(body.get("scopes"), list) else [])
                return self._json(200, {"token": raw, **tok, "commit": DP.RUNNING["commit"], "msg": f"建好了令牌「{tok['name']}」：原文只显示这一次，现在复制"})
            if act == "revoke":
                return self._json(200, {"msg": U.revoke(who.name, who.name, ids=[s("id")])})
            if act == "push":                          # 自己的推送（#167、#352）：{"push": "bark"|"ntfy"|null, "bark"|"ntfy": {...}, "mute": [...]}，null 是删掉；仅传 mute 保留原密钥
                msg = S.set_user_push(who.name, body)
                removed = not body or ("push" in body and body.get("push") in (None, ""))
                log(f"账号：{who.name} {'删了' if removed else '改了'}自己的推送")
                return self._json(200, {"msg": msg, "push": S.push_view(who.name, admin=who.role == "admin")})
            if act == "push/test":
                return self._json(200, {"msg": S.user_push_test(who.name)})
            if act == "users/add":
                role = "admin" if body.get("admin") else "user"
                person = body.get("person")
                ssh_setup = body.get("ssh_setup", False)
                code = U.add(s("name"), role, who.name, person=person, ssh_setup=ssh_setup)
                self.board.overview.wake.set()
                return self._json(200, {"code": code,
                                        "msg": f"加了 {s('name')}：把设置码交给这人，24 小时内在登录页「用设置码激活」设口令"})
            if act == "users/public-ops":
                return self._json(200, {"msg": U.set_public_ops(s("name"), body.get("enabled"), who.name)})
            if act == "users/ssh-setup":
                return self._json(200, {"msg": U.set_ssh_setup(s("name"), body.get("enabled"), who.name)})
            if act == "users/role":
                return self._json(200, {"msg": U.set_role(s("name"), "admin" if body.get("admin") else "user", who.name)})
            if act == "users/reset":
                return self._json(200, {"code": U.reset(s("name"), who.name),
                                        "msg": f"重置了 {s('name')} 的口令：这人已登录的浏览器都要重新登录，令牌一并吊销（命令行与实验会话要重新 labmon login）"})
            if act == "users/revoke":
                return self._json(200, {"msg": U.revoke(s("name"), who.name, ids=[s("id")] if body.get("id") else None)})
            if act == "users/remove":
                msg = U.remove(s("name"), who.name)
                self.board.overview.wake.set()
                return self._json(200, {"msg": msg})
            if act == "fleet/manage":                  # 组员名下服务器一键切换接入本人调度 / 仅监控（#224）
                out = F.set_member_manage(s("id"), body.get("on"), who.name)
                self.board.overview.wake.set()
                log(f"组内服务器：{out['msg']}（{who.name}）")
                return self._json(200, out)
            if act == "users/hosts":                   # 给普通用户开主机（#167）：改主机清单各主机项的 users
                a = U.account(s("name"))
                if not a:
                    return self._json(404, {"error": f"没有账号 {s('name')}"})
                if a["role"] == "admin":
                    return self._json(409, {"error": f"{a['name']} 是管理员：本来就能用全部主机"})
                msg = set_host_users(a["name"], _strings(body, "hosts"), who.name)
                self.board.overview.wake.set()
                log(f"账号：{msg}（{who.name}）")
                return self._json(200, {"msg": msg})
            if act == "pools/save":                    # 新建/编辑共有型算力池（#240）：仅内网管理员，严格 admin=True, lan=True
                LS.need("修改共有算力池配置")
                pid = s("id").strip()
                label = body.get("label")
                if label is not None and not isinstance(label, str):
                    raise U.Denied(400, "显示名称要是字符串")
                hosts_in = _strings(body, "hosts")
                members_in = _strings(body, "members")
                exclusive = body.get("exclusive", True)
                if not isinstance(exclusive, bool):
                    raise U.Denied(400, "exclusive 要是布尔值")
                create = body.get("create", False)
                if not isinstance(create, bool):
                    raise U.Denied(400, "create 要是布尔值")
                extra_kw = {}
                if "user_root_prefix" in body:
                    urp = body.get("user_root_prefix")
                    if urp is not None and not isinstance(urp, str):
                        raise U.Denied(400, "user_root_prefix 要是字符串")
                    extra_kw["user_root_prefix"] = urp
                if "member_weights" in body:
                    mw = body.get("member_weights")
                    if mw is not None and not isinstance(mw, dict):
                        raise U.Denied(400, "member_weights 要是对象映射")
                    extra_kw["member_weights"] = mw
                snap = snapshot()
                old_pm = {}
                if not create:
                    try:
                        old_pm = list_pools()
                    except ConfigError:
                        old_pm = {}
                out = save_pool(pid, label=label, hosts=hosts_in, members=members_in, exclusive=exclusive,
                                create=create, by=who.name, snap=snap, **extra_kw)
                if out.get("changed"):
                    PO.tell_saved(out["pool"], create=create, old_pool=old_pm.get(pid), old_pools=old_pm, snap=snap)
                self.board.overview.wake_dirty()
                log(f"算力池：{out['msg']}（{who.name}）")
                return self._json(200, out)
            if act == "pools/remove":                  # 删除共有型算力池（#240）：仅内网管理员，严格 admin=True, lan=True
                LS.need("删除共有算力池")
                pid = s("id").strip()
                force = body.get("force", False)
                if not isinstance(force, bool):
                    raise U.Denied(400, "force 要是布尔值")
                snap = snapshot()
                try:
                    old_pm = list_pools()
                except ConfigError:
                    old_pm = {}
                old_pool = old_pm.get(pid)
                msg = remove_pool(pid, force=force, by=who.name, snap=snap)
                if old_pool:
                    PO.tell_removed(old_pool, old_pools=old_pm)
                self.board.overview.wake_dirty()
                log(f"算力池：{msg}（{who.name}）")
                return self._json(200, {"msg": msg})
            if act == "fleet/promote":                 # 组内服务器一键登记为常驻主机（#434）：仅内网管理员，严格 admin=True, lan=True
                sid = s("id").strip()
                confirmed = body.get("confirmed", False)
                if not isinstance(confirmed, bool):
                    raise U.Denied(400, "confirmed 要是布尔值")
                out = PO.promote_fleet_server(sid, confirmed=confirmed, by=who.name, snap=snapshot())
                self.board.overview.wake_dirty()
                log(f"算力池：{out['msg']}（{who.name}）")
                return self._json(200, out)
            if act == "fleet/demote":                  # 撤回源自组内服务器的常驻主机登记（#434）：仅内网管理员，严格 admin=True, lan=True
                sid = s("id").strip()
                out = PO.demote_fleet_server(sid, by=who.name, snap=snapshot())
                self.board.overview.wake_dirty()
                log(f"算力池：{out['msg']}（{who.name}）")
                return self._json(200, out)
            if act == "agent/sync":
                res, wake_ov, wake_ps = AG.sync(
                    who.host_id,
                    body,
                    instance_id=who.instance_id,
                    token_hash=who.token_hash,
                )
                if wake_ov:
                    self.board.overview.wake.set()
                for pid in wake_ps:
                    if p := self.board.projects.get(pid):
                        p.wake.set()
                return self._json(200, res)
            if act == "agent/ack":
                res = AG.ack(who.host_id, body, instance_id=who.instance_id)
                return self._json(200, res)
            if act == "hosts/external":
                out = EH.add_external(body, who, base_url=self._req_base_url())
                self.board.overview.wake.set()
                log(f"外部主机：{who.name} 添加了 {out['host']['id']}")
                return self._json(201, out)
            em = re.fullmatch(r"hosts/external/([^/]+)/(test|key|token)", act)
            if em:
                hid, what = unquote(em[1]), em[2]
                if what == "test":
                    out = EH.test_external(hid, who)
                    return self._json(200, out)
                if what == "token":
                    out = EH.token_external(hid, who, rotate=bool(body.get("rotate")), base_url=self._req_base_url())
                    if out.get("rotated"):
                        log(f"外部主机：{who.name} 轮换了 {hid} 的 Agent 令牌")
                    return self._json(200, out)
                out = EH.key_external(hid, who, rotate=bool(body.get("rotate")))
                if body.get("rotate"):
                    log(f"外部主机：{who.name} 轮换了 {hid} 的专用密钥")
                return self._json(200, out)
            if act == "admin/deploy":
                out = DP.apply(body.get("bundle"))
                log(f"部署由 {who.name} 发起：{out['msg']}")
                return self._json(200, out)
            if act == "deploy/tell":
                commit = body.get("commit")
                if not isinstance(commit, str) or not commit.strip() or len(commit.strip()) > 64 or "\x00" in commit:
                    raise U.Denied(400, "commit 要是 1 到 64 字的非空字符串")
                commits = _strings(body, "commits")
                files = _strings(body, "files")
                restart = body.get("restart")
                worker = body.get("worker")
                if restart not in (None, False, True) or worker not in (None, False, True):
                    raise U.Denied(400, "restart 与 worker 要是布尔值")
                projects = None if body.get("projects") is None else _strings(body, "projects")
                out = DP.tell_sessions(commit.strip(), commits, files, restart=restart, worker=worker, projects=projects)
                if out["notified"]:
                    self.board.overview.wake.set()
                log(f"部署通知（{who.name}）：{out['msg']}")
                return self._json(200, out)
            if act == "ephemeral/push":
                res, wake = EP.push(body, who=who.name, who_role=who.role)
                pid = res.pop("project", None)
                if wake:
                    if pid and (p := self.board.projects.get(pid)):
                        p.wake.set()
                    self.board.overview.wake.set()
                return self._json(200, res)
            if act == "ephemeral/register":
                res, wake = EP.register_agent(body, who=who.name, who_role=who.role)
                pid = res.get("project")
                if wake:
                    if pid and (p := self.board.projects.get(pid)):
                        p.wake.set()
                    self.board.overview.wake.set()
                return self._json(200, res)
            if act == "ephemeral/colab":
                wake: list[str] = []
                colab = EP.save_colab(who.name, body, wake=wake)
                if wake:
                    for pid in dict.fromkeys(wake):
                        if p := self.board.projects.get(pid):
                            p.wake.set()
                    self.board.overview.wake.set()
                return self._json(200, {"ok": True, "colab": colab, "online_count": colab["online_count"]})
            if act == "ephemeral/cleanup":
                owned = U.admin_projects(who) if who.role == "admin" else U.access(who).projects
                res = EP.cleanup(
                    host_id=body.get("host_id"),
                    project=body.get("project"),
                    who=who.name,
                    who_role=who.role,
                    owned_projects=owned,
                )
                if res.get("removed"):
                    for pid in res.get("projects") or []:
                        if p := self.board.projects.get(pid):
                            p.wake.set()
                    self.board.overview.wake.set()
                    log(f"临时主机：{who.name} 清理已结束记录 {','.join(res['removed'])}")
                return self._json(200, res)
            esm = EPHEMERAL_STOP_PATH.fullmatch("/api/" + act)
            if esm:
                hid = unquote(esm[1])
                res = EP.request_stop(hid, who=who.name)
                pid = res.get("project")
                if pid and (p := self.board.projects.get(pid)):
                    p.wake.set()
                self.board.overview.wake.set()
                log(f"临时主机：{who.name} 下发远程停止 {hid}")
                return self._json(200, res)
            if act == "queue/add":
                lines = body.get("lines")
                if isinstance(body.get("line"), str) and lines is None:
                    lines = [body["line"]]
                res = QCTL.add_jobs(
                    who, s("project").strip(), s("host").strip(), s("jobs").strip(),
                    lines, root=s("root").strip() or None, before=s("before").strip() or None, snap=snapshot(),
                )
                self.board.overview.wake.set()
                log(f"队列 API（{who.name}）：add {s('project')} {s('host')}:{s('jobs')} +{len(res.get('added') or [])}")
                return self._json(200, res)
            if act == "queue/rm":
                jnames = body.get("jobs_names") if body.get("jobs_names") is not None else body.get("names")
                if jnames is None and body.get("job") is not None:
                    jnames = [body["job"]] if isinstance(body["job"], str) else body["job"]
                cascade_after = bool(body.get("cascade_after"))
                dry_run = bool(body.get("dry_run"))
                res = QCTL.rm_jobs(
                    who, s("project").strip(), s("host").strip(), s("jobs").strip(),
                    jnames, cascade_after=cascade_after, dry_run=dry_run,
                    root=s("root").strip() or None, snap=snapshot(),
                )
                if not dry_run:
                    self.board.overview.wake.set()
                tag = "rm(dry-run)" if dry_run else "rm"
                log(f"队列 API（{who.name}）：{tag} {s('project')} {s('host')}:{s('jobs')} -{len(res.get('removed') or [])}")
                return self._json(200, res)
            if act == "queue/move":
                jnames = body.get("jobs_names") if body.get("jobs_names") is not None else body.get("names")
                if jnames is None and body.get("job") is not None:
                    jnames = [body["job"]] if isinstance(body["job"], str) else body["job"]
                res = QCTL.move_jobs(
                    who, s("project").strip(),
                    s("from_host").strip(), s("from_jobs").strip(),
                    s("to_host").strip(), s("to_jobs").strip(),
                    jnames,
                    from_root=s("from_root").strip() or None,
                    to_root=s("to_root").strip() or None,
                    before=s("before").strip() or None,
                    snap=snapshot(),
                )
                self.board.overview.wake.set()
                log(f"队列 API（{who.name}）：move {s('project')} {s('from_host')}:{s('from_jobs')} -> {s('to_host')}:{s('to_jobs')} ({len(res.get('moved') or [])})")
                return self._json(200, res)
            if act == "queue/par":
                res = QCTL.set_par(
                    who, s("project").strip(), s("host").strip(), s("jobs").strip(),
                    body.get("par"), root=s("root").strip() or None, snap=snapshot(),
                )
                self.board.overview.wake.set()
                log(f"队列 API（{who.name}）：par {s('project')} {s('host')}:{s('jobs')} {res.get('old_par')}->{res.get('par')}")
                return self._json(200, res)
            if act == "queue/new":
                raw_par = body.get("par")
                res = QCTL.new_queue(
                    who, s("project").strip(), s("host").strip(), s("jobs").strip(),
                    root=s("root").strip() or None,
                    par=1 if raw_par is None else raw_par,
                    env_from=s("env_from").strip() or None,
                    stop=s("stop").strip() or None,
                    snap=snapshot(),
                )
                self.board.overview.wake.set()
                log(f"队列 API（{who.name}）：new {s('project')} {res.get('host')}:{res.get('jobs')} par={res.get('par')}")
                return self._json(200, res)
            if act == "queue/kill":
                res = QCTL.kill_job(
                    who, s("project").strip(), s("host").strip(), s("job").strip(),
                    requeue=bool(body.get("requeue")),
                    root=s("root").strip() or None,
                    snap=snapshot(),
                )
                self.board.overview.wake.set()
                log(f"队列 API（{who.name}）：kill {s('project')} {res.get('host')}:{res.get('job')} pid={res.get('pid')} requeue={bool(res.get('requeue'))}")
                return self._json(200, res)
            if act == "queue/retry":
                jnames = body.get("jobs_names") if body.get("jobs_names") is not None else body.get("names")
                if jnames is None and body.get("job") is not None:
                    jnames = [body["job"]] if isinstance(body["job"], str) else body["job"]
                res = QCTL.retry_jobs(
                    who, s("project").strip(), s("host").strip(), s("jobs").strip(),
                    jnames, all_failed=bool(body.get("all_failed")), force=body.get("force") is True,
                    root=s("root").strip() or None, snap=snapshot(),
                )
                self.board.overview.wake.set()
                log(f"队列 API（{who.name}）：retry {s('project')} {s('host')}:{s('jobs')} {len(res.get('retried') or [])} all_failed={bool(res.get('all_failed'))}"
                    + (f" force={len(res.get('forced') or [])}" if res.get("forced") else ""))
                return self._json(200, res)
            r = self._cli(act, body, who)
            if r is not None:
                return self._json(*r)
        except QCTL.QueueError as x:
            return self._json(x.code, {"error": x.msg})
        except EP.EphemeralError as x:
            return self._json(x.code, {"error": x.msg})
        except U.Denied as x:
            return self._json(x.code, {"error": x.msg, **x.extra})
        except PJ.Refused as x:
            return self._json(x.code, {"error": x.msg})
        except (DP.Refused, ConfigError) as x:
            return self._json(409, {"error": str(x)})
        return self._json(404, {"error": f"不认识的动作 {act}"})

    def _cli(self, act: str, body: dict, who: U.Ident):
        """命令行的接口（#162，api.py、waits.py）：返回 (状态码, 回话)，由 _api 发；回话是 {rc, out, err}（命令行原样打出、按 rc 退出）。
        改东西的记一行服务日志（谁、做了什么、退出码）。不认识的动作返回 None。"""
        s = lambda k: str(body.get(k) or "")   # noqa: E731
        num = lambda k: _number(body, k)   # noqa: E731
        if act == "notify/send":
            pid = _report_text(body, "project", "项目", 64, required=True)
            msg = _report_text(body, "message", "消息", 1000, required=True)
            title = _report_text(body, "title", "标题", 80)
            PJ.require(pid)
            try:
                res = S.send_session_push(who, pid, msg, title=title)
            except NotifyQuota as x:
                log(f"会话推送限流（{who.name} / {pid}）：{x}")
                raise U.Denied(429, str(x)) from x
            log(f"会话推送（{who.name} / {pid}）：code={res.get('code')} sent={res.get('sent')} suppressed={res.get('suppressed')}")
            return 200, res
        if act == "report":
            title = _report_text(body, "title", "现象", 200, required=True)
            evidence = _report_text(body, "evidence", "证据", 12000, required=True)
            pid = _report_text(body, "project", "项目", 128)
            hid = _report_text(body, "host", "主机", 128)
            rkind = body.get("kind")
            if rkind in (None, ""):
                rkind = None
            elif not isinstance(rkind, str) or rkind not in REPORT_KINDS:
                raise U.Denied(400, f"问题分类只能是 {'、'.join(REPORT_KINDS)}")
            occurred = body.get("occurred")
            if occurred is not None and (type(occurred) not in (int, float) or not 0 <= occurred <= time.time() + 300):
                raise U.Denied(400, "发生时刻要是已过去的时刻")
            try:
                rid = report(who.name, title, evidence, pid, hid, occurred, capped=who.role != "admin", report_kind=rkind)
            except ReportQuota as x:
                raise U.Denied(429, str(x)) from x
            return 201, {"rc": 0, "out": f"[labmon] 已提交问题报告 {rid}\n", "report_id": rid}
        if act == "report/triage":
            LS.need("标记问题报告处置状态")
            if body.get("report_ids") is not None:              # 一次标多份（#657：labmon report triage 给多个编号）
                rids = [x.strip() for x in _strings(body, "report_ids")]
                if not 1 <= len(rids) <= REPORT_BATCH or any(not x or len(x) > 80 for x in rids):
                    raise U.Denied(400, f"report_ids 要是 1 到 {REPORT_BATCH} 个报告编号")
            else:
                rids = [(_report_text(body, "report_id", "报告编号", 80, required=True) or "").strip()]
            status = body.get("status")
            if not isinstance(status, str) or status not in REPORT_TRIAGE_STATUSES:
                raise U.Denied(400, f"处置状态只能是 {'、'.join(REPORT_TRIAGE_STATUSES)}")
            raw_note = body.get("note")
            note = None if raw_note in (None, "") else _report_text(body, "note", "说明", 200)
            issue = body.get("issue")
            if issue is not None and (type(issue) is not int or not 1 <= issue <= 10**7):
                raise U.Denied(400, "关联单号要是正整数")
            try:
                tr = triage_report(rids, status, by=who.name, note=note, issue=issue)
            except LookupError as x:
                raise U.Denied(404, str(x)) from x
            rids = list(dict.fromkeys(rids))
            what = rids[0] if len(rids) == 1 else f"{len(rids)} 份"
            log(f"问题报告处置：{what} -> {status}（{who.name}）")
            return 200, {"rc": 0, "out": f"[labmon] 已更新问题报告 {what} 处置状态：{REPORT_TRIAGE_LABELS[status]}\n",
                         "report_id": rids[0], "report_ids": rids, "triage": tr}
        if act in ("report/fixed", "report/deployed"):
            # 回执自动推进（#657，records.advance_reports）：fixed 由总控等待按已关闭的公开单号调（reports 作用域），
            # deployed 由部署脚本核对通过后调（deploy 作用域、只在内网入口）；只回条数，不回报告编号
            to = act.split("/")[1]
            if to == "fixed":
                issues = body.get("issues")
                if (not isinstance(issues, list) or len(issues) > 20000
                        or any(type(n) is not int or not 1 <= n <= 10**7 for n in issues)):
                    raise U.Denied(400, "issues 要是正整数列表")
                res = advance_reports("fixed", by=who.name, issues=issues)
            else:
                before = body.get("before")
                if type(before) not in (int, float) or not 0 < before <= time.time() + 300:
                    raise U.Denied(400, "before 要是已过去的时刻（epoch 秒）")
                res = advance_reports("deployed", by=who.name, before=before)
            n = len(res["advanced"])
            if n:
                log(f"问题报告自动推进：{n} 份 -> {to}（{who.name}）")
            return 200, {"rc": 0, "advanced": n, "pending": res["pending"], "stale": res["stale"],
                         "out": f"[labmon] {n} 份问题报告推进为{REPORT_TRIAGE_LABELS[to]}\n"}
        if act == "wait":
            try:
                self.connection.settimeout(None)       # labmon wait 长轮询期间取消空闲读超时，防止误杀（#518）
            except OSError:
                pass
            try:
                jobs = _strings(body, "jobs")
                extra = body.get("extra")
                if extra is not None and not isinstance(extra, dict):
                    raise U.Denied(400, "extra 要是对象")
                rid = json.dumps([who.key, s("project"), jobs, s("rid")]) if s("rid") else None
                r = WT.wait(s("project"), jobs, body.get("watch") if isinstance(body.get("watch"), dict) else None,
                            num("hold") or 0, {str(k): str(v) for k, v in (extra or {}).items()}, rid,
                            account=None if who.role == "admin" else who.name,
                            session=s("session")[:64] or None, take=body.get("take") is True, who=who.name,
                            wid=s("wid")[:64] or None, stop_ev=self.board.shutdown_ev)
            except WT.AccountBusy as x:
                return 429, {"error": str(x)}
            except WT.Busy as x:
                return 503, {"error": str(x)}
            running = DP.RUNNING["commit"]
            cli = self.headers.get(CLIENT_HEADER)
            status = DI.client_status(cli, running, self.board.min_client_commit)
            extra_skill = {"skill_changes": changes} if (status in ("outdated", "below_minimum") and (changes := DI.skill_diff_commits(cli, running))) else {}
            b_urls = self._board_urls_info()
            pub_urls = {"lan": b_urls["lan"], "public": b_urls["public"], "public_exact": b_urls["public_exact"]}
            return 200, {**r, "commit": running, "client_status": status, "board_urls": pub_urls, **extra_skill}
        m = re.fullmatch(r"project/([^/]+)/check", act)
        if m:
            may = lambda hid: U.may_host(who, hid)
            running = DP.RUNNING["commit"]
            extra_skill = {"skill_changes": changes} if (changes := self._client_skill_changes(running)) else {}
            return 200, {**A.check(unquote(m[1]), s("text"), may, probe=bool(body.get("probe"))), "commit": running, **extra_skill}   # 在跑的提交：命令行与自己的不同时提示 labmon update（#167）
        if act.startswith("worker/"):
            sub = act[len("worker/"):]
            args = _worker_args(sub, body)
            if sub in ("start", "stop", "limit") and s("host"):
                U.need_host_manage(who, s("host"))
            may = lambda hid: U.may_host(who, hid)
            if sub == "reset-hist":
                all_tags = bool(body.get("all_tags"))
                r = A.reset_hist(s("host"), body.get("project") or None, body.get("tag") or None, body.get("name") or None,
                                 all_tags=all_tags, may=may, who=who)
                what = f"worker reset-hist {s('host')} project={s('project')} tag={s('tag')} name={s('name')} all_tags={all_tags}"
            else:
                r = A.worker(sub, s("host"), args, body.get("gpus") or None, project=body.get("project") or None,
                             stop=body.get("stop") or None, own=who.role != "admin", lst=bool(body.get("list")),
                             may=may, who=who, par=body.get("par"),
                             cache=bool(body.get("cache")), scratch=bool(body.get("scratch")),
                             dry_run=bool(body.get("dry_run")), yes=bool(body.get("yes")))
                what = f"worker {sub} {s('host')} {' '.join(args)}"
                if sub in ("add", "rm", "start", "stop", "limit") and r.get("rc") == 0:
                    self.board.overview.wake_dirty()
        elif act.startswith("override/"):
            verb = act[len("override/"):]
            now = body.get("now", False)
            if not isinstance(now, bool):
                raise U.Denied(400, "now 要是布尔值")
            hosts = _strings(body, "hosts")
            if verb in ("drain", "undrain") and s("target"):
                U.need_host_manage(who, s("target"))
            elif hosts:
                try:
                    exp_hosts = expand_pool_hosts(hosts, who=who)
                except ConfigError:
                    exp_hosts = None
                if exp_hosts is not None:
                    for h in exp_hosts:
                        U.need_host(who, h)
            allowed = None
            if who.role != "admin" and verb == "pause" and now and not hosts:
                allowed = [str(h["id"]) for h in A.controllable_hosts_for_project(who, s("target"))]
            r, what = A.override(verb, s("target"), hosts or None, num("until"), now, immediate_hosts=allowed,
                                 by=who.name, check=self.guard, own=who.role != "admin", who=who), f"{verb} {s('target')}"
        elif act == "project/init":
            name = body.get("name") or None
            if name is not None and (not isinstance(name, str) or "/" in name or name in (".", "..") or "\x00" in name):
                raise U.Denied(400, "项目目录名称要是单个目录名")
            r, what = A.project_init(s("host"), name, who=who), f"project init {s('host')} {s('name')}"
        elif act == "borrow":
            r, what = A.borrow(s("id"), num("until"), body.get("for") or None, body.get("from") or None, bool(body.get("away")), account=who.name), f"borrow {s('id')}"
        elif act.startswith("host/"):
            if s("id"):
                U.need_host_manage(who, s("id"))
            r, what = A.host(act[len("host/"):], s("id"), num("at"), bool(body.get("now")), who=who), f"host {act[len('host/'):]} {s('id')}"
        else:
            return None
        if act not in ("worker/status", "worker/fit"):
            log(f"命令行（{who.name}）：{what.strip()}：退出码 {r['rc']}")
        return 200, r

    def _client(self, what: str):
        """由看板发客户端（#167，dist.py）：install.sh?base=<看板根地址> 一个装好命令行的 sh 脚本（嵌着 wheel、填好地址的 client.toml、[server] ca_cert 的 CA），
        wheel 只要包（labmon update）。base 是页面自己的地址（含反代的路径前缀）：要是 http(s) 地址、主机在这个入口认的 Host 里，才写进 client.toml。"""
        try:
            if what == "ephemeral.py":
                src = (C.HERE / "labmon_ephemeral.py").read_text(encoding="utf-8")
                pure_z = base64.b64encode(zlib.compress((C.HERE / "worker" / "pure.py").read_bytes(), 9)).decode("ascii")
                marker = "_EMBEDDED_PURE_Z: Optional[str] = None"
                if marker not in src:
                    raise RuntimeError("labmon_ephemeral.py 缺少 _EMBEDDED_PURE_Z 注入点")
                data = src.replace(marker, "_EMBEDDED_PURE_Z: Optional[str] = {!r}".format(pure_z), 1).encode("utf-8")
                return self._send(200, data, "text/x-python; charset=utf-8", extra={"Content-Disposition": 'attachment; filename="labmon_ephemeral.py"'})
            if what == "agent.py":
                data = (C.HERE / "labmon_agent.py").read_bytes()
                return self._send(200, data, "text/x-python; charset=utf-8", extra={"Content-Disposition": 'attachment; filename="labmon_agent.py"'})
            if what == "ca.crt":
                ca = server_conf()["ca_cert"]
                if not ca:
                    return self._json(404, {"error": "看板未配置内网 CA 证书（[server] ca_cert）"})
                try:
                    with open(ca, "rb") as f:
                        pem = f.read()
                except OSError as e:
                    return self._json(503, {"error": f"主机清单 [server] ca_cert 读不了：{e}"})
                data = DI.ca_cert(pem)
                return self._send(200, data, "application/x-pem-file", extra={"Content-Disposition": 'attachment; filename="labmon-ca.crt"'})
            if what == "wheel":
                name, data, commit = DI.wheel(DP.RUNNING["commit"])
                return self._send(200, data, "application/zip", extra={"Content-Disposition": f'attachment; filename="{name}"', COMMIT_HEADER: commit})
            base = parse_qs(urlsplit(self.path).query).get("base", [""])[0].strip()
            m = DI.parse_base(base)
            scheme = "https" if self.server.secure else "http"
            if not m or m[0] != scheme or not host_ok(m[1], 443 if scheme == "https" else 80, self.server.hosts):
                return self._json(400, {"error": "base 要是这个看板的根地址（http(s)://主机[:端口]/前缀/，主机在这个入口认的 Host 里）"})
            conf = server_conf()
            b_urls = board_urls(conf, lan_secure=self.board.secure)
            peer_base = b_urls["public"] if self.entry == "lan" else b_urls["lan"]
            need_ca = (self.entry == "lan" and scheme == "https") or (
                self.entry == "public" and bool(peer_base) and peer_base.startswith("https://")
            )
            ca = conf["ca_cert"] if need_ca else None
            pem = None
            if ca:
                try:
                    with open(ca, "rb") as f:
                        pem = f.read()
                except OSError as e:
                    return self._json(503, {"error": f"主机清单 [server] ca_cert 读不了：{e}"})
            kw = {"peer_base": peer_base} if peer_base else {}
            name, sh = DI.install_sh(base, pem, self.entry == "public", DP.RUNNING["commit"], **kw)
        except (DI.Unavailable, ConfigError) as e:
            return self._json(503, {"error": f"发不了客户端：{e}"})
        return self._send(200, sh, "text/plain; charset=utf-8", extra={"Content-Disposition": f'attachment; filename="{name}"'})

    def _probe(self, sid: str):
        try:
            cfg = F.conf()
        except ConfigError as x:
            return self._json(409, {"error": str(x)})
        if not cfg or sid not in {s["id"] for s in cfg["servers"]}:
            return self._json(404, {"error": f"组内服务器里没有 {sid}"})
        if not L.check(force=True)["ok"]:
            return self._json(409, {"error": OFFLINE})
        self.board.fleet.tick(force=sid)
        snap = snapshot()
        return self._json(200, FV.view(snap.get("hosts") or [], cfg=cfg))

    def _fleet_pools_refresh(self, who: U.Ident):
        if self.entry != "lan" and not U.can_ops(who, self.entry):
            return self._json(403, {"error": "公网刷新平台资源池余量需开启账号的公网平台操作许可（命令行需 admin 令牌）"})
        if not L.check(force=True)["ok"]:
            return self._json(409, {"error": OFFLINE})
        try:
            out = FO.refresh_pools()
        except ConfigError as x:
            return self._json(409, {"error": str(x)})
        return self._json(200, out)

    def _fleet_op(self, act: str, who: U.Ident):
        body = self._body()
        if body is None:
            return
        try:
            if act == "auto_config":                       # 看板 GUI 配置自动续租与异常停机自动拉起（#323）
                LS.need("修改自动运维设置")
                try:
                    saved = set_fleet_auto(body, by=who.name)
                except ConfigError as x:
                    return self._json(400, {"error": str(x)})
                self.board.overview.wake.set()
                log(f"自动运维设置（{who.name}）：auto_renew={saved['auto_renew']}({saved['auto_renew_h']}h/{saved['force_warn_min']}m/{saved['force_renew_min']}m, ignore_mine_lw={saved['auto_renew_ignore_mine_lw']}), "
                    f"auto_recover={saved['auto_recover']}({saved['auto_recover_min']}m/{saved['auto_recover_cool_min']}m)")
                return self._json(200, {**FO.view(), "config": saved})
            cfg = F.conf()
            if not cfg:
                return self._json(404, {"error": "主机清单里没有 [fleet] 段"})
            if act in ("captcha", "login") or act in FO.KINDS:
                if not L.check(force=True)["ok"]:
                    return self._json(409, {"error": OFFLINE})
            if act == "captcha":
                return self._json(200, FO.captcha(cfg))
            if act == "login":                             # 首页一键纯补登（#319）：仅刷新平台令牌，不触发续租/关机
                return self._json(200, FO.login_only(cfg, str(body.get("code") or "").strip() or None,
                                                     tok=body.get("tok") or None, account=who.name))
            if act == "skip_renew":                        # 单台按期切换「本期不续」豁免（#319）
                return self._json(200, FO.set_skip_renew(str(body.get("id") or ""), bool(body.get("skip")),
                                                         cfg=cfg, account=who.name))
            if act == "skip_recover":                      # 单台切换「不自动拉起」豁免（#321）
                return self._json(200, FO.set_skip_recover(str(body.get("id") or ""), bool(body.get("skip")),
                                                           cfg=cfg, account=who.name))
            if act in FO.KINDS:
                kw = {}
                if act != "sync":
                    kw["ids"] = [str(x) for x in body.get("ids") or []]
                if act in ("renew", "off", "swap", "move"):  # 页面上确认过“会中断在跑的实验”的服务器
                    kw["ack"] = [str(x) for x in body.get("ack") or []]
                if act in ("swap", "open"):                # 新的使用人（镜像与启动命令按这人的设置）
                    kw["person"] = body.get("person")
                if act in ("swap", "move", "open"):        # 规格（物理节点）：换人、开机可省（沿用原规格），换节点必选
                    kw["spec"] = body.get("spec")
                if act == "open":
                    kw["pool"] = body.get("pool")
                FO.start(act, cfg, str(body.get("code") or "").strip() or None, tok=body.get("tok") or None, account=who.name, **kw)
            elif act == "person":
                FB.set_person(str(body.get("name") or ""), *(None if body.get(k) is None else str(body[k]) for k in ("image", "run_cmd", "note")),
                              remove=bool(body.get("remove")), cfg=cfg, create=bool(body.get("create")))
            elif act == "defaults":
                FB.set_defaults(str(body.get("image") or ""), str(body.get("run_cmd") or ""))
            elif act == "disk":                            # 共享盘：一级目录归给谁、某人的提醒线
                try:
                    if "dir" in body:
                        DK.set_owner(str(body["dir"]), body.get("owner"))
                    else:
                        DK.set_limit(str(body.get("name") or ""), body.get("limit"))
                except ValueError as x:
                    return self._json(409, {"error": str(x)})
            elif act == "guard":                           # 保活守护：一台的开关，或空闲多久开、开后盯多久
                F.set_guard(**({"sid": str(body["id"]), "on": bool(body.get("on"))} if body.get("id") else
                               {"idle_min": body.get("idle_min"), "watch_min": body.get("watch_min")}))
            elif act == "keepalive":                       # 把一组负载认作保活：它的脚本写进主机清单，页面随后再探一次
                F.mark_keepalive(str(body.get("id") or ""), int(body.get("pid") or 0))
            elif act in ("borrow", "borrow_return"):         # 借用：会 ssh 到这台（借来时拉起 worker、还时停 worker 开保活）
                sid = str(body.get("id") or "")
                srv = next((x for x in cfg["servers"] if x["id"] == sid), None)
                if srv and not L.check(force=True)["ok"]:
                    return self._json(409, {"error": OFFLINE})
                until = float(body["until"]) if body.get("until") else None
                if act == "borrow":
                    check_future(until, "约定时间")          # 已经过去的约定当场报回表单（借来用在后台跑，不等它报错）
                if act == "borrow_return" and body.get("cancel"):
                    msg = B.cancel_return(sid)
                elif act == "borrow_return":
                    snap = snapshot()
                    e = next((x for x in snap.get("hosts", []) if x["id"] == sid), {})
                    msg = B.request_return(sid, bool(body.get("now")), (e.get("status") or {}).get("running"))
                elif srv and not F.borrowed(srv):              # 借来用：后台跑，进度在 op.json（和别的组内操作一样）
                    if not body.get("ok"):
                        return self._json(409, {"error": f"先和 {srv['holder']} 说好再借"})
                    FO.start("borrow", cfg, None, ids=[sid], until=until, projects=body.get("for") or None, light=bool(body.get("light")),
                             away=bool(body.get("away")), account=who.name)
                    log(f"借用：开始借 {sid}")
                    return self._json(200, FO.view())
                elif srv:                                    # 改约定：只改主机清单、补指令，很快
                    msg = B.begin(sid, until, body.get("for") or None, away=bool(body.get("away")), account=who.name)
                else:
                    msg = B.set_swap(sid, until, body.get("from") or None)
                log(f"借用：{msg}")
                return self._json(200, {"msg": msg})
            elif act == "dismiss":
                FO.dismiss()
            elif act == "logout":
                FO.logout()
            else:
                return self._json(404, {"error": f"不认识的动作 {act}"})
        except U.Denied as x:
            return self._json(x.code, {"error": x.msg, **x.extra})
        except (ConfigError, PF.PlatformError) as x:
            return self._json(409, {"error": str(x)})
        what = body.get("ids") or [str(body[k]) for k in ("id", "name", "dir") if body.get(k)]
        log(f"组内服务器平台操作：{act}" + (f" {'、'.join(what)}" if what else ""))
        return self._json(200, FO.view())

    def _renew(self, path: str):
        parts = [x for x in path.split("/") if x]
        if len(parts) != 3:
            return self._json(404, {"error": "not found"})
        hid, act = parts[1], parts[2]
        h = next((x for x in active_hosts() if x["id"] == hid), None)
        if h is None:
            return self._json(404, {"error": f"没有主机 {hid}"})
        if not LK.ensure_lan(h, force=True)["ok"]:
            return self._json(409, {"error": OFFLINE})
        snap = snapshot()
        e = next((x for x in snap.get("hosts", []) if x["id"] == hid), {})
        try:
            if act == "reserve":
                msg = R.reserve(hid, e.get("lease_end"))
            elif act == "cancel":
                msg = R.cancel(hid, e.get("lease_end"))
            else:
                return self._json(404, {"error": f"不认识的动作 {act}"})
        except PF.PlatformError as x:
            return self._json(409, {"error": str(x)})
        log(f"续租 {hid} {act}：{msg}")
        return self._json(200, {"msg": msg})


    def _sched(self, act: str, who: U.Ident):
        """调度卡：改项目的权重（主机清单的 [sched.weight]）、加撤优先与暂停（[sched.focus]、[sched.pause]，所有主机，含之后加入的，#96）；
        都只改主机清单，看板下一轮随 sched.json 写给各 worker。权重只给管理员（路由表）；优先与暂停给项目主人和管理员（#535），暂停记谁下的，普通用户只动自己下的（users.need_pause，#16）。"""
        body = self._body()
        if body is None:
            return
        pid = str(body.get("project") or "")
        if not pid:
            return self._json(400, {"error": "没说是哪个项目"})
        try:
            with HOSTS_LOCK:
                adding = act in ("pause", "focus") or (act == "weight" and body.get("weight") not in (None, 1))
                if adding and (reason := A.unknown_project(pid, require=True)):
                    raise ConfigError(reason)
                if act == "weight":
                    msg = set_weight(pid, body.get("weight"))
                elif act in SCHED_ACTS:
                    kind, on = SCHED_ACTS[act]
                    until = _number(body, "until") if on else None
                    self.guard()                       # 暂停是不是他下的：在写主机清单的同一把锁里再核（_own 定，#16）
                    msg = set_sched_ovr(kind, pid, on, until, by=who.name)
                    if kind == "pause" and "本来就没有" not in msg:   # 暂停、恢复会让会话以为卡住或要接着加任务：告诉它（权重、优先只改排序，不叫醒）
                        tell(pid, act, f"{sched_ovr_text(kind, pid, until)}（所有主机）：不再放行它的新任务，正在跑的跑完，排着的等恢复" if on
                             else f"恢复 {pid}（所有主机）：照常放行它的任务")
                else:
                    return self._json(404, {"error": f"不认识的动作 {act}"})
        except U.Denied as x:
            return self._json(x.code, {"error": x.msg, **x.extra})
        except ConfigError as x:
            return self._json(409, {"error": str(x)})
        self.board.overview.wake_dirty()
        log(f"调度：{msg}")
        return self._json(200, {"msg": msg})


    def _project(self, act: str, who: U.Ident):
        """项目的归档与恢复（#97，projects.archive / restore，命令行 labmon project archive|restore 同一处）：做完当场对齐看板服务里的项目（Server.sync）。
        归档后 labmon wait 每次都报“已归档”（记着是页面上还是命令行归档的）；页面上恢复的告诉实验会话一次（records.tell，#121；命令行做的是会话自己，不用告诉）。
        config：改看板上这个项目的 monitor.toml（#122，projects.set_config），当场重读这个项目的配置、叫它的采集线程下一轮就采，告诉实验会话一次
        （它的 labmon wait 每轮把看板上改的拉回项目目录，#161）。"""
        body = self._body()
        if body is None:
            return
        pid = str(body.get("project") or "")
        if not pid:
            return self._json(400, {"error": "没说是哪个项目"})
        try:
            if act == "archive":
                p = self.board.projects.get(pid)
                if p is None:
                    return self._json(404, {"error": f"看板服务里没有项目 {pid}"})
                msg = PJ.archive(pid, p.snapshot(), snapshot(), p.interval, by="看板页面上" if who.via == "session" else f"经命令行（{who.name}）",
                                 check_owner=self.guard, own=who.role != "admin", who=who)
            elif act == "config":
                p = self.board.projects.get(pid)
                if p is None:
                    return self._json(404, {"error": f"看板服务里没有项目 {pid}"})
                if not isinstance(body.get("set"), dict):
                    return self._json(400, {"error": "没说要改什么"})
                said = PJ.set_config(pid, body["set"], check_owner=self.guard)
                if not said:
                    return self._json(200, {"msg": "没有改动"})
                p._reload()
                p.wake.set()                               # 项目页按新配置早点重画（不等，页面随后自己 POST /collect）
                msg = f"改了 {pid} 的 monitor.toml：" + "；".join(said)
                tell(pid, "config", f"{msg}。改的是看板上的那份；labmon wait 下一轮把它拉回项目目录（没挂 wait 的 labmon project pull），随项目一起提交，别当成误改回滚")
                log(f"项目：{msg}")
                return self._json(200, {"msg": msg})
            elif act == "owner":                       # 换项目主人（#167，只给管理员，路由表定）；owner 为空是归回管理员
                o = str(body.get("owner") or "")
                a = U.account(o) if o else None
                if o and not a:
                    return self._json(404, {"error": f"没有账号 {o}"})
                msg = PJ.set_owner(pid, a["name"] if a else None, who.name)
                self.board.overview.wake.set()
                if pid in self.board.projects:
                    self.board.projects[pid].wake.set()
            elif act == "compute":                     # 项目级可用算力范围（#357）：None 为不限，list[str] 为静态主机与 pool:<id>
                if "compute" not in body:
                    return self._json(400, {"error": "缺少 compute 字段（null 为不限，或主机/算力池 ID 列表）"})
                raw_c = body.get("compute")
                if raw_c is not None and (not isinstance(raw_c, list) or any(not isinstance(x, str) or "\x00" in x for x in raw_c)):
                    return self._json(400, {"error": "compute 要是 null 或主机/算力池 ID 字符串列表"})
                msg = PJ.set_compute(pid, raw_c, who.name, who=who, check_owner=self.guard)
                self.board.overview.wake.set()
                if pid in self.board.projects:
                    self.board.projects[pid].wake.set()
                log(f"项目：{msg}")
                return self._json(200, {"msg": msg, "compute": PJ.compute_view(pid, who=who)})
            elif act == "delete":
                revision = body.get("revision")
                if not isinstance(revision, str) or not revision:
                    return self._json(400, {"error": "请刷新归档列表并确认永久删除"})
                msg = self.board.delete_project(pid, revision, who.name)
            elif act == "restore":
                msg = PJ.restore(pid, check_owner=self.guard)
                if who.via == "session":
                    tell(pid, "restore", f"恢复了项目 {pid}：看板接着采集它；登记没恢复，要跑先 labmon worker add <主机> ROOT JOBS --project {pid}")
            else:
                return self._json(404, {"error": f"不认识的动作 {act}"})
        except (U.Denied, PJ.Refused) as x:
            return self._json(x.code, {"error": x.msg})
        except ConfigError as x:
            return self._json(409, {"error": str(x), **({"field": x.field} if x.field else {})})   # 改配置出错的那一项：页面标到那一行
        self.board.sync()
        if act == "restore" and pid not in self.board.projects:
            msg += "；看板上它的配置这次没加载上，看服务日志"
        log(f"项目：{msg}")
        return self._json(200, {"msg": msg})

    def _reg(self, act: str, who: U.Ident):
        """搬、移除队列登记（#95；#121 起页面上按主机成批）：搬是在目标主机上 worker add（把别的主机上同一条清单的登记删掉、写到这台），移除是 worker rm
        （已归还、主机清单里没有的主机经 worker_home 相同的在用主机代办）。每条记一条配置改动，按项目告诉实验会话一次（records.tell）；页面随后立即采集。"""
        body = self._body()
        if body is None:
            return
        if act not in ("move", "rm"):
            return self._json(404, {"error": f"不认识的动作 {act}"})
        if not L.check(force=True)["ok"]:
            return self._json(409, {"error": OFFLINE})
        try:
            items = _reg_items(body, move=act == "move")
            own = who.role != "admin"
            msg = reg_move(str(body.get("to") or ""), items, own=own, who=who) if act == "move" else \
                reg_rm(str(body.get("host") or ""), items, body.get("home") or None, body.get("project") or None, own=own, who=who)
        except U.Denied as x:
            return self._json(x.code, {"error": x.msg, **x.extra})
        except ConfigError as x:
            return self._json(409, {"error": str(x)})
        log(f"队列登记：{msg}")
        return self._json(200, {"msg": msg})


def _strings(body: dict, key: str) -> list[str]:
    xs = body.get(key)
    if xs is None:
        return []
    if not isinstance(xs, list) or any(not isinstance(x, str) or "\x00" in x for x in xs):
        raise U.Denied(400, f"{key} 要是字符串列表")
    return xs


def _report_text(body: dict, key: str, label: str, limit: int, *, required: bool = False) -> str | None:
    raw = body.get(key)
    if raw is None and not required:
        return None
    if (not isinstance(raw, str) or len(raw) > limit or not raw.strip()
            or any(ord(c) < 32 and (key != "evidence" or c not in "\n\t\r") for c in raw)
            or any(0xD800 <= ord(c) <= 0xDFFF for c in raw)):
        raise U.Denied(400, f"{label}要是 1 到 {limit} 字的文本")
    return raw.strip() if key in ("project", "host") else raw


def _number(body: dict, key: str) -> float | None:
    n = body.get(key)
    if n is None:
        return None
    try:
        n = float(n)
    except (TypeError, ValueError, OverflowError):
        n = math.nan
    if not math.isfinite(n):
        raise U.Denied(400, f"{key} 要是有限数字")
    return n


def _worker_args(sub: str, body: dict) -> list[str]:
    """授权与 worker 必须对同一组位置参数达成一致；命令行选项单独从 JSON 字段取。"""
    args = _strings(body, "args")
    if any(not x or x.startswith("-") for x in args):
        raise U.Denied(400, "args 只接受位置参数，选项请单独传")
    if body.get("list") not in (None, False, True) or (body.get("list") and (sub != "fit" or len(args) != 2 or not body.get("project"))):
        raise U.Denied(400, "list 只用于 worker fit：位置参数是 ROOT JOBS，要写 project")
    if (sub in ("add", "rm") and len(args) != 2) or (sub in ("start", "stop", "status", "clean", "reset-hist") and args) or (sub == "fit" and not args):
        raise U.Denied(400, f"worker {sub} 的位置参数数量不对")
    if sub == "clean":
        for flag in ("cache", "scratch", "dry_run", "yes"):
            if body.get(flag) not in (None, False, True):
                raise U.Denied(400, f"worker clean 的 {flag} 要是布尔值")
    if sub == "reset-hist":
        if body.get("all_tags") not in (None, False, True):
            raise U.Denied(400, "worker reset-hist 的 all_tags 要是布尔值")
        for key in ("project", "tag", "name"):
            v = body.get(key)
            if v is not None and (not isinstance(v, str) or "\x00" in v or v.strip().startswith("-")):
                raise U.Denied(400, f"worker reset-hist 的 {key} 要是有效的字符串")
        if not (body.get("project") or "").strip():
            raise U.Denied(400, "worker reset-hist 必须指定 project")
        all_tags = bool(body.get("all_tags"))
        has_scope = bool((body.get("tag") or "").strip() or (body.get("name") or "").strip())
        if all_tags and has_scope:
            raise U.Denied(400, "worker reset-hist 的 all_tags 与 tag / name 互斥")
        if not (all_tags or has_scope):
            raise U.Denied(400, "worker reset-hist 必须指定 tag、name 或 all_tags")
    for key in ("project", "gpus") if sub == "add" else ("project", "gpus", "stop"):
        if body.get(key) is not None and (not isinstance(body[key], str) or "\x00" in body[key] or body[key].startswith("-")):
            raise U.Denied(400, f"worker 的 {key} 要是有效的字符串")
    if body.get("gpus") and not re.fullmatch(r"\d+(?:,\d+)*", body["gpus"]):
        raise U.Denied(400, "gpus 要是用逗号分开的 GPU 序号")
    if sub == "add":
        _stop_method(body.get("stop"))
    return args


def _stop_method(stop: str | None) -> None:
    try:
        queue_stop_path(stop)
    except ValueError as e:
        raise U.Denied(400, str(e)) from e


def _reg_items(body: dict, move: bool) -> list[dict]:
    items = body.get("items")
    keys = ("root", "jobs", "project", "host") if move else ("root", "jobs")
    if not isinstance(items, list) or not items or any(
        not isinstance(it, dict) or any(not isinstance(it.get(k), str) or not it[k] or it[k].startswith("-") or "\x00" in it[k] for k in keys)
        for it in items
    ):
        raise U.Denied(400, "items 要列出每条登记的目录、清单" + ("、项目和原主机" if move else ""))
    if move:
        for it in items:
            _stop_method(it.get("stop"))
    return items


def _qname(root: str, jobs: str) -> str:
    return f"{root.rstrip('/')}/{jobs}"


def _running(hid: str, root: str, jobs: str) -> list[str]:
    """全局快照里这台主机上这条清单正在跑的任务名（移除登记前查：在跑的不让移除）。"""
    e = next((x for x in (snapshot().get("hosts") or []) if x["id"] == hid), {})
    same = lambda j: os.path.normpath(j.get("root") or "") == os.path.normpath(root) and j.get("queue") == jobs   # noqa: E731
    return [j.get("name") or "?" for j in ((e.get("status") or {}).get("running") or []) if same(j)]


def _qlist(qs: list[str]) -> str:
    return "、".join(qs[:3]) + (f" 等 {len(qs)} 条" if len(qs) > 3 else "")


def reg_move(to: str, items: list, own: bool = False, *, who: U.Ident | None = None) -> str:
    """把几条登记搬到在用主机 to（项目抽屉的「整台搬到…」、主机页的接上卡）：逐条 workerctl.run_out("add")，带登记的 project 与 stop，不带 --gpus（原主机的卡号）。
    原主机上的那份由 worker add 删掉（原主机手上在跑的跑完后 to 接着放；别处刚登记了更晚的退出码 2，原样报错）。一条失败就停，前面搬成的照样记；
    搬成的按项目各告诉一次实验会话（records.tell，中途失败也告诉已搬的）。返回给页面的一句话。
    to 是池入口（pool / pool:<id>）时登记进这个池的共享队列（#671 PR4a，worker add 写 hosts/<池>/shared）；to 是域 domain 时登记进各项目的域盘上的
    hosts/domain/shared（#671 B4，pool.domain_home）；不能搬往独占共有池内的单台常驻主机（exclusive=true，引导改用池入口）。"""
    if not to or not items:
        raise ConfigError("没说搬到哪台、搬哪几条")
    if to == DOMAIN:
        pass
    elif is_entry(to):
        pcfg = resolve_pool(str(to), who=who)
        if pcfg:
            to = pcfg["host_id"]
        else:
            if who is not None and who.role != "admin":
                raise ConfigError(f"你没有使用算力池 {to} 的权限或未配置该算力池")
            raise ConfigError(f"未配置算力池 {to}（先在 hosts.toml 里定义 [pools.<id>]）")
    else:
        if ep := PO.exclusive_pool(to):
            raise ConfigError(f"主机 {to} 属于独占共有算力池「{ep['label']}」（{ep['host_id']}），不能手动搬到单台；请改用 {ep['host_id']}")
    known = {str(h["id"]): h for h in all_hosts()}
    def _domain(hid: str, it: dict) -> tuple | None:
        if hid == DOMAIN:
            # 一个项目的域只在一块盘上（pool.domain_home）：搬进域的新登记落在那块盘，从域搬出的按登记所在的那块盘，不信请求里的 home
            dh = PO.domain_home(str(it.get("project") or ""), new=hid == to, root=str(it.get("root") or ""), jobs=str(it.get("jobs") or ""))
            return ("shared", dh.rstrip("/"))
        if is_pool_id(hid):
            ph = pool_home(hid)
            return ("shared", ph.rstrip("/")) if ph else None
        h = known.get(hid)
        return home_key(h) if h else None
    to_h = known.get(to)
    to_ma_allowed = None
    if to_h:
        if is_other_private_host(to_h, who):
            holder = to_h.get("member_holder") or host_owner(to_h) or "他人"
            raise ConfigError(f"{to} 是 {holder} 的个人私有主机，不能把他人项目的登记搬过去")
        if is_personal_host(to_h):
            to_ma_allowed = O._host_allowed_projects(to_h)
    done, moved = [], {}
    try:
        for it in items:
            root, jobs, pid, frm = str(it.get("root") or ""), str(it.get("jobs") or ""), str(it.get("project") or ""), str(it.get("host") or "")
            if not (root and jobs and pid):
                raise ConfigError("登记缺目录、清单或项目")
            if who is not None and frm and is_other_private_host(known.get(frm), who):
                raise ConfigError(f"{frm} 是他人的个人私有主机，不能操作其队列登记")
            if to_ma_allowed is not None and pid not in to_ma_allowed:
                raise ConfigError(f"{to} 仅限机主及已授权成员名下的项目使用，不能把项目 {pid} 搬过去")
            if err := PJ.check_compute_target(pid, to, who=who):
                raise ConfigError(err)
            try:                                       # 目录围栏（池的 user_root_prefix、公共与他人共享的独立主机；域按会领它的主机所在池，#671 B4）：搬过去同样要守
                QCTL.check_user_root_fence(who, root, QCTL.pool_for_target(to, who=who) if to != DOMAIN else None,
                                           host_cfg=to_h, hid=to, project=pid)
            except QCTL.QueueError as e:
                raise ConfigError(str(e)) from e
            to_dom = _domain(to, it)
            if frm and frm != to:
                frm_h = known.get(frm)
                frm_dom = _domain(frm, it)
                if (to_h and CP.host_caps(to_h).home[0] != "shared") or (frm_h and CP.host_caps(frm_h).home[0] != "shared"):
                    raise ConfigError(f"不能跨独立或临时主机搬登记（{frm} 与 {to} 不共享 worker 目录）")
                if frm_dom and to_dom and frm_dom != to_dom:
                    raise ConfigError(f"不能跨不同 worker 目录搬登记（{frm} 与 {to} 不在同一块共享盘）")
            non_owner_mv = bool(
                who is not None
                and (U.is_non_owner_personal(who, to_h) or (frm and U.is_non_owner_personal(who, known.get(frm))))
            )
            if non_owner_mv:
                U.need_host_project(who, to, pid, host_cfg=to_h if U.is_non_owner_personal(who, to_h) else known.get(frm))
            with PJ._reg_locked():
                if reason := A.unknown_project(pid, require=True):
                    raise ConfigError(reason)
                rc, out = W.run_out("add", to, [root, jobs], project=pid, stop=it.get("stop") or None,
                                    **({"home": to_dom[1]} if to == DOMAIN and to_dom else {}),
                                    **({"expect_project": pid} if (own or non_owner_mv) else {}))
            text = " ".join(out.strip().splitlines()[-2:])
            if rc != 0:
                raise ConfigError(f"{_qname(root, jobs)} 没搬到 {to}：{text}" + (f"（已搬 {len(done)} 条）" if done else ""))
            what = f"{_qname(root, jobs)}" + (f" 从 {frm}" if frm and frm != to else "") + f" 搬到 {to}"
            log_events([{"kind": "config", "hosts": sorted({to, frm} - {""}), "project": pid, "msg": f"看板把队列登记 {what}", "detail": text}])
            done.append(text)
            m = moved.setdefault(pid, {"from": [], "qs": []})
            if frm and frm != to and frm not in m["from"]:
                m["from"].append(frm)
            m["qs"].append(jobs)
    finally:
        for pid, m in moved.items():
            tell(pid, "move", f"把 {pid}" + (f" 在 {'、'.join(m['from'])} 上" if m["from"] else "") + f"的 {len(m['qs'])} 条清单登记搬到 {to}（{_qlist(m['qs'])}）："
                 f"之后由 {to} 放行，原主机上在跑的跑完为止；再登记新清单写 {to}（labmon worker add {to} ROOT JOBS --project {pid}）")
    return "；".join(done)


def reg_rm(hid: str, items: list, home: str | None = None, project: str | None = None, own: bool = False, *, who: U.Ident | None = None) -> str:
    """移除一台主机上的几条登记（项目抽屉的「从这台移除」：这个项目在这台的全部登记）：先查一遍，有一条在这台上有任务在跑就整批拒绝（先暂停或等跑完）；
    再逐条 workerctl.run_out("rm")（已不在用的主机经在用主机代办），一条失败就停、报已移除几条。移除成的告诉一次实验会话（records.tell）。"""
    qs = [(str(it.get("root") or ""), str(it.get("jobs") or "")) for it in items or []]
    if not hid or not qs or not all(r and j for r, j in qs):
        raise ConfigError("没说是哪台主机的哪几条登记")
    if hid == DOMAIN:   # 域没有主机配置可依（#671 B4）：一个项目的域只在一块盘上，在 pool.domain_home 定的那块盘代办，不信请求里的 home
        if not project:
            raise ConfigError(f"撤回{DOMAIN}的登记要说是哪个项目的")
        hs = {PO.domain_home(project, root=r, jobs=j) for r, j in qs}
        if len(hs) > 1:
            raise ConfigError(f"这几条清单分在几块共享盘上（{'、'.join(sorted(hs))}）：一次只撤一块盘上的")
        home = next(iter(hs))
    non_owner_rm = False
    if who is not None:
        th = next((h for h in all_hosts() if str(h.get("id")) == str(hid)), None)
        if is_other_private_host(th, who):
            raise ConfigError(f"{hid} 是他人的个人私有主机，不能操作其队列登记")
        non_owner_rm = U.is_non_owner_personal(who, th)
        if non_owner_rm:
            U.need_host_project(who, hid, str(project or ""), host_cfg=th)
            snap_cur = snapshot()
            for root, jobs in qs:
                ps = U.reg_projects(snap_cur, root, jobs, hid)
                if not ps or ps != {project}:
                    raise U.Denied(403, f"在他人共享的个人主机 {hid} 上只能移除你自己项目的真实登记")
    reg_row = next((x for x in (snapshot().get("regs") or []) if x.get("host") == hid), None)
    if reg_row and reg_row.get("standalone") and reg_row.get("state") != "active":
        raise ConfigError(f"{hid} 是独立主机且已不在用，没有共享盘代办主机：它的登记现在动不了")
    run = [n for r, j in qs for n in _running(hid, r, j)]
    if run:
        raise ConfigError(f"{hid} 上 {'、'.join(run)} 正在跑：先暂停或等跑完再移除")
    done = []
    try:
        for root, jobs in qs:
            rc, out = W.run_out("rm", hid, [root, jobs], home=home, **({"expect_project": project} if (own or non_owner_rm) else {}))
            text = " ".join(out.strip().splitlines()[-2:])
            if rc != 0 or "没登记过" in text:              # 已被别的页面、会话搬走或移除了：不记一条“移除了”
                raise ConfigError(f"{_qname(root, jobs)} 没从 {hid} 上移除：{text}" + (f"（已移除 {len(done)} 条）" if done else ""))
            log_events([{"kind": "config", "host": hid, "project": project, "msg": f"看板移除了 {hid} 上的队列登记 {_qname(root, jobs)}", "detail": text}])
            done.append(jobs)
    finally:
        if done and project:
            tell(project, "rm", f"移除了 {project} 在 {hid} 上的 {len(done)} 条清单登记（{_qlist(done)}）：worker 不再放行它们，清单文件与结果没动；"
                 f"要再跑先 labmon worker add <主机> ROOT JOBS --project {project}")
    return f"移除了 {hid} 上的 {len(done)} 条登记（{_qlist(done)}）"


LOCAL_NAMES = ("127.0.0.1", "localhost")
HANDSHAKE_S = 10                    # TLS 握手限时（秒）


def allowed_hosts(port: int, extra: list[str] | None, dport: int) -> set[tuple[str, int]]:
    """一个入口认的 Host（#158、#165）：127.0.0.1、localhost 加这个入口自己的端口，加上 [server] 里这个入口另认的（config.server 已校验过写法）；
    都换成 (主机, 端口)，没写端口的按 dport（有 TLS 的与公网入口 443，没 TLS 的 80）。"""
    return {(n, port) for n in LOCAL_NAMES} | {host_pair(x, dport) for x in extra or []}


def host_ok(h: str, dport: int, allowed: set[tuple[str, int]]) -> bool:
    """Host 头认不认（Handler._gate）：换成 (主机, 端口) 在 allowed 里；没写端口的按 dport（浏览器访问缺省端口时不带）。"""
    return host_pair(h, dport) in allowed


def _host_text(x: tuple[str, int], dport: int) -> str:
    return x[0] if x[1] == dport else f"{x[0]}:{x[1]}"


def tls_wrap(srv: ThreadingHTTPServer, cert: str | None, key: str | None) -> bool:
    """给入口的监听套上 TLS（#165，[server] 的 tls_cert、tls_key）：TLS 1.2 起；不在 accept 里握手（do_handshake_on_connect=False），
    由 Handler.setup 在处理线程里做。没配证书返回 False（明文）；证书读不了抛 OSError、ssl.SSLError，serve 报错退出，不退回明文。"""
    if not cert:
        return False
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(cert, key)
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True, do_handshake_on_connect=False)
    return True


def health(t: float | None = None) -> dict:
    """GET /healthz（不要登录，#165）：给 TX 的看门狗探活，只回这四项，不出主机、项目、人员。
    ok：服务在答；primary：是不是主（服务租约 lease.flag，#163：还没跑过租约的是 None，看门狗只把 False 当异常）；
    last_collect：工作台最后一次采集成功的时刻（全局快照文件的修改时刻，只有 overview.collect 写它：重启不清零，采集一直失败就一直变旧；只 stat、不读快照）；
    maint_until：计划维护到何时（maint.until，不在维护为 None）。"""
    try:
        last = round((state_dir() / "snapshot.json").stat().st_mtime)
    except OSError:
        last = None
    return {"ok": True, "primary": LS.flag(), "last_collect": last, "maint_until": MT.until(t)}


def live_snapshot() -> dict:
    """全局快照，备用时把 server 换成此刻的主备（lease.view）：备用不采集、快照停在当主时的那一轮，横幅要按此刻的说。
    主服务现填归档列表；不回写快照文件：/healthz 的 last_collect 是它的修改时刻（#163）。"""
    snap = snapshot()
    if snap and LS.primary():
        snap["archived"] = PJ.archived_rows()
    elif snap:
        snap["server"] = LS.view()
    return snap


# 备用时照收的写请求（#163）：登录与账号（只动本机的账号库）、部署（换代码、重启，主备都要能部署）。别的写请求回 409。
PROJECT_CONFIG_PATH = re.compile(r"/api/project/([^/]+)/config")
PROJECT_READ_PATH = re.compile(r"/api/project/([^/]+)/(status|disk|records)")   # 实验会话的只读命令（#52）：labmon status、disk、records
EXT_HOST_PATH = re.compile(r"/api/hosts/external/([^/]+)")                      # 外部主机改/删（#114）：PUT / DELETE
EXT_HOST_ACT = re.compile(r"/api/hosts/external/([^/]+)/(test|key|token)")      # 外部主机测试/密钥/Agent令牌（#114、#402）：POST
EPHEMERAL_STOP_PATH = re.compile(r"/api/ephemeral/([^/]+)/stop")                # 临时主机心跳单向远程安全停止（#288）：POST
AVATAR_PATH = re.compile(r"/api/avatar/([^/]+)")                                # 自定义头像读取（#458）：GET，必须已登录
HOST_SERIES_PATH = re.compile(r"/api/host/([^/]+)/series\.json")                # 单机 24h 资源曲线按需只读接口（#528）：GET，复用 users._view_scope 权限隔离
AVATAR_BODY_MAX_BYTES = 200 * 1024                                              # 头像上传 JSON 请求体上限（128 KiB 原图 Base64 约 171 KiB）
CLI_READS = re.compile(r"/api/(hosts|disk|queue/(ls|log)|project/[^/]+/(config|status|disk|records)|client/(wheel|agent\.py)|reports)")     # 命令行读的接口：备用上同样回 409 standby（_standby），命令行接着找主那台
STANDBY_OK = re.compile(r"/api/(login|setup|logout|password|tokens/add|revoke|users/.*|admin/deploy)")


def standby_ok(path: str) -> bool:
    return bool(STANDBY_OK.fullmatch(path))


class Route(NamedTuple):
    """路由表的一行：方法、路径（整段匹配）、要的作用域（users.SCOPES 里的一个，几个里有一个就行的元组；OPEN 不要登录）、
    只给管理员、只在内网入口（公网入口上回 404，视同没注册）、平台操作许可 ops、普通用户按什么核对象（own，#167，OWN 里的一个，由 Handler._own 核；
    普通用户走到没写 own 的写路由一律 403：新写路由忘了写时从严）。"""
    method: str
    path: re.Pattern
    scope: str | tuple
    admin: bool = False
    lan: bool = False
    own: str | None = None
    ops: bool = False


OPEN = ""
AGENT = "__agent__"   # 出站 HTTPS Agent 专用鉴权（#402）：走 agent.auth，绑定单台 host_id，与用户会话/令牌彻底隔离
# own（#167，Handler._own）：普通用户的这个请求按什么核。path 地址里的项目要是他的；new 同 path，还没登记的也放（第一次推就登记）；
# body 请求体的 project；worker、override、init、wait、reg 见 _own；self 只动自己的账号；fleet_srv 本人持有服务器的曲线（#211）；fleet_manage 切换本人服务器接入（#224）；ext_host 外部主机（#114）。
OWN = ("path", "new", "body", "report", "worker", "worker_ctrl", "drain", "override", "init", "wait", "reg", "self", "fleet_srv", "fleet_manage", "ext_host", "ephemeral_stop", "ephemeral_cleanup", "queue")
_R = lambda m, p, scope, admin=False, lan=False, own=None, ops=False: Route(m, re.compile(p), scope, admin, lan, own, ops)   # noqa: E731
# 看板服务的路由表（#160）：每条路由要什么权限只在这里写；Handler._allow 按它调 users.check。
# 没登记的路径 GET 按 read、POST 与 PUT 按管理员的 admin（新写路由忘了登记时从严）。平台操作由 ops 核对账号入口许可；部署等纯内网路由用 lan。
ROUTES = [
    _R("GET", r"/login|/favicon\.ico|/healthz", OPEN),                 # /healthz：TX 的看门狗探活，只回四项（health，#165）
    _R("POST", r"/api/(login|setup|logout)", OPEN),
    _R("GET", r"/api/me", "read"),
    _R("POST", r"/api/users/public-ops", "admin", admin=True, lan=True),
    _R("GET", r"/api/reports", "reports", admin=True),
    _R("POST", r"/api/report", "project", own="report"),
    _R("POST", r"/api/report/triage", "reports", admin=True),            # 问题报告分诊回执：管理员的 reports 作用域（admin 令牌与页面会话兼容，#782）
    _R("POST", r"/api/report/fixed", "reports", admin=True),             # 总控等待按已关闭的公开单号把回执推进为已修复（#657）
    _R("POST", r"/api/report/deployed", "deploy", admin=True, lan=True),   # 部署脚本核对通过后推进为已部署并告诉报告人（#657）
    _R("POST", r"/api/notify/send", "project", own="body"),             # 实验会话主动推送（#370）：project 作用域、核项目归属、仅主服务可发
    _R("POST", r"/api/ephemeral/push", "project", own="body"),          # 推模式临时主机心跳上报（#213，ephemeral.py）
    _R("POST", r"/api/ephemeral/register", ("project", U.ACCOUNT), own="body"),  # 临时 Agent 统一 worker 实例注册与受限令牌颁发（#690 C4 / #739）
    _R("GET", r"/api/ephemeral/colab", "read"),                         # 个人 Colab 额度摘要读取（#281，仅本人）
    _R("GET", r"/api/ephemeral/usage", "read"),                         # 临时主机近期用量汇总（#395，严格按项目权限过滤）
    _R("POST", r"/api/ephemeral/colab", ("project", U.ACCOUNT), own="self"),   # 个人 Colab 额度开关/到期日/CLI 上报（#281）
    _R("POST", r"/api/ephemeral/cleanup", ("project", U.ACCOUNT), own="ephemeral_cleanup"),  # 清理已结束临时主机记录（#366）
    _R("POST", EPHEMERAL_STOP_PATH.pattern, ("project", U.ACCOUNT), own="ephemeral_stop"),  # 临时主机单向远程停机（#288）
    _R("GET", r"/api/admin/deploy", "deploy", admin=True, lan=True),   # 部署与按需只读自诊（#164、#536）：只在内网入口
    _R("GET", r"/api/admin/backup", "backup", admin=True, lan=True),   # 冷备（#163）：笔记本每天经内网入口来取一份（backup pull），不含秘密；公网入口不给（#17）
    _R("POST", r"/api/admin/deploy", "deploy", admin=True, lan=True),  # 收 git bundle 快进、重启：等于在这台上跑新代码，只在内网入口
    _R("POST", r"/api/deploy/tell", "deploy", admin=True, lan=True),   # 部署验收通过后经 records.tell 通知活跃实验会话（#275）
    _R("POST", r"/api/worker/start", ("deploy", "project", U.ACCOUNT), own="worker_ctrl"),  # 拉起 worker（#483）：管理员限内网+deploy，普通用户限本人名下外部主机（不限入口）
    # 命令行（#162，api.py）：会改整台主机、借卡、改主机清单在用不在用的要 admin 令牌（实验会话的 project 令牌做不了，交给用户）；本人外部主机可自助启停限流（#483）
    _R("POST", r"/api/worker/(stop|limit)", ("admin", "project", U.ACCOUNT), own="worker_ctrl"),
    _R("POST", r"/api/worker/(add|rm|status|fit|clean|reset-hist)", "project", own="worker"),
    _R("POST", r"/api/agent/(sync|ack)", AGENT),                       # 出站 HTTPS Agent 周期同步与指令回执（#402，绑定单台 host_id）
    _R("GET", r"/api/agent/(poll|bundle)", AGENT),                     # 出站 HTTPS Agent 长轮询与 worker 代码包拉取（#402）
    _R("GET", r"/api/queue/(ls|log)", "read", own="queue"),            # 受控队列查询与受限任务日志读取（#304、#402）：普通用户仅看本人项目与可用主机/池
    _R("POST", r"/api/queue/(add|rm|move|par|new|kill|retry)", "project", own="queue"),   # 受控队列增删挪行、调并行度、新建登记、终止与重跑失败任务（#304、#336、#340、#409）：严格权限隔离、路径围栏与 flock 原子写
    _R("GET", r"/api/hosts/external/candidates", "read"),              # 外部主机共享/授权候选账号只读脱敏列表（#481，普通用户与管理员共用）
    _R("POST", r"/api/hosts/external", "project", own="ext_host"),     # 外部主机双入口（#114）：管理员走 can_ops，普通用户限本人私有（上限 3 台）
    _R("PUT", EXT_HOST_PATH.pattern, "project", own="ext_host"),
    _R("PATCH", EXT_HOST_PATH.pattern, "project", own="ext_host"),
    _R("DELETE", EXT_HOST_PATH.pattern, "project", own="ext_host"),
    _R("POST", EXT_HOST_ACT.pattern, "project", own="ext_host"),
    _R("POST", r"/api/override/(pause|resume|focus|unfocus)", "project", own="override"),   # 暂停与优先（#16、#535）：项目主人可操作自己项目（focus 仅同人名下排前）
    _R("POST", r"/api/override/(drain|undrain)", ("admin", "project", U.ACCOUNT), own="drain"),
    _R("POST", r"/api/(borrow|host/return|host/restore)", "admin", admin=True, ops=True),   # 借用与借来的还：会 ssh 到组内服务器
    _R("POST", r"/api/wait", "project", own="wait"),                   # labmon wait 的长轮询（waits.wait）
    _R("POST", r"/api/project/init", "project", own="init"),
    _R("POST", r"/api/project/[^/]+/check", "project", own="new"),
    _R("GET", r"/api/hosts", "read"),                                  # 普通用户只列他能用的（Handler.do_GET）
    _R("POST", r"/api/fleet/manage", "project", own="fleet_manage"),   # 组员服务器一键切换接入调度 / 仅监控（#224）
    _R("GET", r"/api/disk", "read"),                                   # 本人共享盘用量汇总与总盘余量（#211，api.my_disk）
    _R("GET", r"/api/disk/detail\.json", "read"),                      # 共享盘目录明细与 30 天趋势按需只读接口（#528，复走 users.view_disk）
    _R("GET", r"/api/overview/occ\.json", "read"),                     # 总览时间线 1..7 天占用按需只读接口（#528，复走 users.view_occ）
    _R("GET", HOST_SERIES_PATH.pattern, "read"),                       # 单机 24h 资源曲线按需只读接口（#528，复走 users.view_host_series）
    _R("GET", PROJECT_CONFIG_PATH.pattern, "read", own="new"),         # 取项目配置（#161、#819）：未登记新项目放行到 handler 回 404，他人已登记仍 403
    _R("GET", PROJECT_READ_PATH.pattern, "read", own="path"),         # labmon status|disk|records（#52）：只读，普通用户只看自己的项目
    _R("PUT", PROJECT_CONFIG_PATH.pattern, "project", own="new"),     # 推项目配置（#161）：第一次推的人是主人（#167）
    _R("POST", r"/api/(password|tokens/add|revoke|push|push/test|account/avatar)", U.ACCOUNT, own="self"),   # 自己的口令、令牌、推送、头像（#167、#458）：只认浏览器会话
    _R("DELETE", r"/api/account/avatar", U.ACCOUNT, own="self"),       # 清除本人自定义头像（#458）：只认浏览器会话
    _R("GET", AVATAR_PATH.pattern, "read"),                            # 读取自定义头像（#458、#487）：必须已登录，所有已登录用户共享，未设或不存在统一 404
    _R("GET", r"/api/client/(install\.sh|ca\.crt|wheel|ephemeral\.py|agent\.py)", "read"),   # 由看板发客户端（#167、#477，dist.py）、临时主机上报脚本（#213）与出站 Agent 客户端（#402）
    _R("GET", r"/api/users", "admin", admin=True, lan=True),          # 账号管理只在内网入口（#17）；自己的口令、令牌照常
    _R("POST", r"/api/users/(add|role|reset|revoke|remove|hosts|ssh-setup)", "admin", admin=True, lan=True),
    _R("GET", r"/api/pools/options", "admin", admin=True, lan=True),  # 共有算力池管理只在内网入口（#240），不随公网平台许可开放
    _R("POST", r"/api/pools/(save|remove)", "admin", admin=True, lan=True),
    _R("POST", r"/api/fleet/(promote|demote)", "admin", admin=True, lan=True),  # 组内服务器一键登记/撤回常驻主机（#434），仅内网管理员
    _R("GET", r"/assets/[A-Za-z0-9._-]+", "read"),                     # 带内容哈希的静态 JS/CSS 白名单资源（#460）：须登录，不匿名暴露
    _R("GET", r"/intro\.html", "read"),                                 # 按需图文版架构与算法介绍（#757，复用 docs/intro.html，须登录）
    _R("GET", r"/|/index\.html|/overview\.json|/records\.json", "read"),   # 普通用户只看到自己的（users.view、users.visible）
    _R("GET", r"/p/.*", "read", own="path"),                           # 项目页：普通用户只看自己的项目（#167）
    _R("GET", r"/fleet/(op|plan|pools)\.json", "read", admin=True),   # 平台操作进度、向导预览与资源池余量只给管理员
    _R("GET", r"/fleet/person/.*\.json", "read", admin=True),         # 人员详情只给管理员
    _R("GET", r"/fleet/[^/]+\.json", "read", own="fleet_srv"),        # 服务器曲线：管理员全看，普通用户只看本人持有（#211）
    _R("GET", r"/fleet/.*", "read", admin=True),                       # 兜底：其余组内路由只给管理员
    _R("POST", r"/fleet/pools/refresh", "read", admin=True),          # 只读刷新平台资源池余量（#328）：内网管理员含 read 令牌可调，公网另核 can_ops
    _R("POST", r"/(fleet/op|fleet/probe|renew)/.*", "admin", admin=True, ops=True),
    _R("POST", r"/sched/weight", "project", admin=True),   # 调度权重（#157 E 节的表）只给管理员；focus/unfocus/pause/resume 归 own="body"（#535）
    _R("POST", r"/project/(owner|delete)", "admin", admin=True),                # 换项目主人（#167）：只给管理员
    _R("POST", r"/(sched|project)/[^/]+", "project", own="body"),
    _R("POST", r"/reg/(move|rm)", "project", own="reg"),
    _R("POST", r"/p/[^/]+/collect", "project", own="path"),
    _R("POST", r"/collect", ("project", "deploy"), admin=True),         # 部署核对也要立即采集（tools/deploy.py 用 deploy 令牌）
]


def route_of(method: str, path: str) -> Route:
    r = next((r for r in ROUTES if r.method == method and r.path.fullmatch(path)), None)
    return r or Route(method, re.compile(re.escape(path)), "read" if method == "GET" else "admin", method != "GET")


PATH_PID = re.compile(r"/(?:p|api/project)/([^/]+)(?:/.*)?")      # own="path"、"new"：地址里的项目 id


def _NO_GUARD(host=None) -> None:
    """管理员、不用按对象核的请求：Handler.guard 什么都不核（#19）。"""


def root_rel(path: str) -> str:
    """从 path 回看板根的相对地址（../ 几层，在根下是 ./）：服务端写的跳转与链接都用它，反代在前面加了路径前缀也不用改（#165）。"""
    return "../" * max(0, path.count("/") - 1) or "./"


def login_url(path: str) -> str:
    """没登录时跳去的登录页：相对地址（root_rel；在根下省掉 ./），next 是相对看板根的原路径（浏览器跳转时带着 #/… 的视图）。"""
    return root_rel(path).removeprefix("./") + "login?next=" + quote(path.lstrip("/"), safe="/")


def safe_next(nxt: str) -> str:
    """登录后回哪：只认看板里的相对路径（不带协议、不以 / 开头、没有 ..），别的回看板根，不当跳转器用。"""
    return nxt if re.fullmatch(r"[A-Za-z0-9_.~%/-]*", nxt or "") and not nxt.startswith("/") and ".." not in nxt else ""


SCHED_ACTS = {"focus": ("focus", True), "unfocus": ("focus", False), "pause": ("pause", True), "resume": ("pause", False)}    # POST /sched/<动作>


def serve(port: int, interval: int | None = None, public_port: int | None = None, legacy: list[str] = ()) -> int:
    """起看板服务：内网入口绑 [server] 的 lan_bind（缺省 127.0.0.1）:port，配了证书就是 HTTPS；给了 public_port 另起公网入口，只绑 127.0.0.1（给隧道接）。
    两个端口都只由命令行给（labmon service 写进托管配置），哪台机器用哪个端口按那台的情况定（#165：dashboard-host 上 8765 被别的程序占着）。
    都要登录（users.py）。项目按登记加载（Server.sync，#161）。[server] 写错、证书读不了、端口占着：记一行日志、退出码 2，不退回明文、不只开一半。
    legacy：可删（#161 迁移）。部署时 launchctl kickstart -k 沿用 launchd 已加载的旧参数，服务带着以前的 -c 起来：没登记的先登记进来（projects.adopt），
    之后 labmon service install 去掉 -c；那次部署做完就删这个参数（连同 __main__ 里传它的那行）。"""
    try:
        conf = server_conf()
        DP.mark_start()
        minimum = conf["min_client_commit"]
        if minimum and minimum not in DI.history(DP.RUNNING["commit"] or ""):
            raise ConfigError("[server] min_client_commit 要是看板当前运行提交或其祖先")
    except (ConfigError, DI.Unavailable) as e:
        log(f"看板服务没起来：{e}")
        return 2
    for c in legacy:
        try:
            note = PJ.adopt(c)
        except Exception as e:  # noqa: BLE001 — 迁移出错只记下，别的项目照常
            note = f"以前用 -c 加的 {c} 没登记进来：{e!r}"
            log_events([{"kind": "project", "msg": note}])
        if note:
            log(note)
    try:                                              # 可删（#19 迁移，users.migrate_people）：部署后主与备用各启动过一次就删这几行
        for note in U.migrate_people():
            log(note)
    except Exception as e:  # noqa: BLE001 — 迁移出错只记下，服务照常起，下次启动再迁
        log(f"账号的人员对应这次没迁（#19，下次启动再迁）：{e!r}")
    try:
        srv = Server((conf["lan_bind"], port), interval=interval, conf=conf)
        pub = Listener(("127.0.0.1", public_port), srv, conf["public_hosts"]) if public_port else None
    except (OSError, ssl.SSLError) as e:
        log(f"看板服务没起来：内网入口 {conf['lan_bind']}:{port}{f' 或公网入口 127.0.0.1:{public_port}' if public_port else ''} 用不了（端口占着，或证书读不了）：{e}")
        return 2
    role = LS.tick()                                  # 先定一次主备再起各线程（#163）：本机标记是主、租约其实在别的看板服务手里时，不先动组内服务器与项目
    srv.sync()
    projects = list(srv.projects.values())
    srv.overview.start("overview")
    threading.Thread(target=srv.fleet.loop, name="fleet", daemon=True).start()
    if HC.enabled():                                  # 看板服务跑在 WSL 里：体检所在的 Windows 机（#166），计划维护期间不推（maint，#165）
        threading.Thread(target=HC.loop, name="hostcheck", daemon=True).start()
    if pub:
        threading.Thread(target=pub.serve_forever, name="public", daemon=True).start()
    rotate_log()
    stopping = threading.Event()

    def bye(signum, _frame):
        """停服务（systemd stop、launchd unload、kill）：等这一轮采集做完、释放服务租约，备用的那台下一轮就接管，不用等 ttl（#163）。
        不放在 ExecStop：那时服务还在采集，释放后这一轮又续上。"""
        if stopping.is_set():
            return
        stopping.set()
        srv.begin_shutdown()
        threading.Thread(target=srv.shutdown, daemon=True).start()
        if pub:
            threading.Thread(target=pub.shutdown, daemon=True).start()
        srv.overview.halt(LS.RELEASE_S)
        if LS.primary():
            LS.release()
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, bye)
    log(f"服务启动：内网入口 {'https' if srv.secure else 'http'}://{conf['lan_bind']}:{port}/" + (f"，公网入口 127.0.0.1:{public_port}（给隧道接）" if pub else "")
        + f" ；项目 {', '.join(p.id for p in projects)}；{'主' if role == 'primary' else '备用（' + LS.text() + '）'}" + ("" if U.any_user() else "；还没有账号：labmon user person <人员名>，再 labmon user add <账号> --person <人员名> --admin"))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        bye(signal.SIGINT, None)
    return 0

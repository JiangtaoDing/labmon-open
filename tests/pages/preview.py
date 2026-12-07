"""改页面时的离线预览：用页面测试的快照（snapshots.py）经 collect.write_page 渲染两页到临时目录（退出时删掉），起一个只读的静态服务看。

    python3.11 tests/pages/preview.py [--port 8799] [--kind normal|evil|sparse|dense|many|overdue|longq|moved|deps|ephemeral|ephemeral_par|scale|lite] [--as admin|public|user|empty] [--prefix /pfx]

不 ssh、不连平台、不发通知，不碰 8765 上的看板与 ~/.local/state/labmon（状态目录指到临时目录）。
目录布局照看板服务：/ 是工作台，/p/<项目>/ 是项目页，页面定时取的 /overview.json、/records.json、
/p/<项目>/snapshot.json、events.json 都放了同一份快照，取得到。没放的只有：
- 组内服务器详情 /fleet/<id>.json、/fleet/person/<名字>.json、/fleet/plan.json、/fleet/op.json：GET 返回 404，抽屉里的曲线与人员详情不出；
- 所有 POST（立即采集、续租、平台操作、改权重、登录、账号的操作）：返回 501，页面上提示“立即采集失败”之类。
浏览器控制台里只会有这几类 404 / 501，别的报错都是页面的问题。
看板账号（#160）：--as 定“我是谁”（admin 从内网入口来的管理员、public 从公网入口来的管理员、user 普通用户），在临时状态目录里建几个假账号、
会话与令牌，页面上的 ME、/api/me、/api/users（管理员）与普通用户看到的快照（users.view）都照看板服务的同一套函数出；/login 是登录页。
--prefix /pfx：照 TX 的 nginx 把整套挂在 /pfx/ 下（#165），看页面上的请求与链接是不是都留在前缀里（出了前缀的在控制台是 404）。
"""
from __future__ import annotations

import argparse
import functools
import json
import os
import shutil
import signal
import sys
import tempfile
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[2]
for p in (ROOT, ROOT / "tests"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

# 快照函数按名字取：labmon 要等 main 把 LABMON_STATE 指到临时目录后才导入（导入本模块不改环境、不建目录，测试也能直接调 build）
KINDS = {"normal": ("overview", "project", "records", "project_events"),
         "evil": ("overview_evil", "project_evil", "records_evil", "project_events_evil"),
         "sparse": ("overview_sparse", "project_sparse", "records", "project_events"),
         "dense": ("overview_dense", "project_dense", "records", "project_events"),
         "many": ("overview_dense", "project_many", "records", "project_events"),
         "overdue": ("overview", "project_overdue", "records", "project_events_overdue"),
         "longq": ("overview", "project_longq", "records", "project_events"),
         "moved": ("overview", "project_moved", "records", "project_events"),
         "deps": ("overview", "project_deps", "records", "project_events"),
         "par10": ("overview", "project_par10", "records", "project_events"),
         "shared": ("overview_shared", "project_shared", "records", "project_events"),
         "ephemeral": ("overview_ephemeral", "project_ephemeral", "records", "project_events"),
         "scale": ("overview_scale", "project_scale", "records", "project_events"),     # #650：时间线性能基准（40 台 × 8 卡约 2.4 万条占用、项目页 40 条车道）
         "lite": ("overview_lite", "project", "records", "project_events"),     # #603：/overview.json 的汇总形状（推演车道只带 end 与在跑的行、todo 只带 n）
         "profiles": ("overview_profiles", "project", "records", "project_events")}     # #690 U2+S5：10 类全档案主机快照（含 caps / tags）


AS = {"admin": ("boss", "lan"), "public": ("boss", "public"), "user": ("amy", "lan"), "empty": ("carol", "lan")}     # --as：用哪个假账号、从哪个入口来


def _demo_avatar_png(rgb: tuple[int, int, int], size: int = 32) -> bytes:
    """生成纯标准库合成的圆形渐变 PNG 头像，仅用于离线预览（#458）。"""
    import struct
    import zlib

    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xffffffff
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    r, g, b = rgb
    rows = bytearray()
    for y in range(size):
        rows.append(0)
        for x in range(size):
            f = 0.78 + 0.22 * (x + y) / max(1, 2 * size - 2)
            rows.extend((min(255, int(r * f)), min(255, int(g * f)), min(255, int(b * f))))
    ihdr = struct.pack(">IIBBBBB", size, size, 8, 2, 0, 0, 0)
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", zlib.compress(bytes(rows))) + chunk(b"IEND", b"")


def accounts(who: str):
    """在当前 LABMON_STATE（main 已指到临时目录）里建几个假账号、会话与令牌，返回 (who 的 Ident, 入口)。口令哈希的轮数调低，只为快。"""
    from labmon import users as U
    it, U.ITER = U.ITER, 1000
    try:
        return _accounts(U, who)
    finally:
        U.ITER = it


def _accounts(U, who: str):
    ua = {"mac": "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_5) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Safari/605.1.15",
          "phone": "Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1",
          "win": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0 Safari/537.36"}
    from labmon import fleetboot as FB
    raw = {}
    for name, role, pw in (("boss", "admin", True), ("amy", "user", True), ("bob", "user", True), ("carol", "user", who == "empty")):
        person = {"amy": "OWNER", "bob": "PERSON3"}.get(name, name)
        FB.set_person(person, create=True, roster_only=True)
        code = U.add(name, role, "本机命令行" if name == "boss" else "boss", person=person)
        if pw:
            raw[name] = U.setup(name, code, name + " 的假口令", "lan", ua["mac"])[0]
    raw["public"] = U.login("boss", "boss 的假口令", "public", ua["phone"])[0]
    U.login("amy", "amy 的假口令", "lan", ua["win"])
    U.token_add("boss", "部署脚本", ["deploy"])
    U.token_add("amy", "读数据的脚本", ["read"])
    for _ in range(U.FAIL_MAX):                      # bob 连着输错，锁着
        try:
            U.login("bob", "错的", "lan")
        except U.Denied:
            pass
    U.set_avatar("boss", _demo_avatar_png((55, 138, 221)))  # 合成预览头像（#458）
    if who == "user":
        U.set_avatar("amy", _demo_avatar_png((93, 202, 165)))
    from labmon import projects as PJ
    from labmon.state import save_json
    # 管理员日常只看本人与无主项目（users.admin_projects，#479），proj-b 归 boss，--as admin/public 才有项目页可看
    for pid, owner in (("proj-a", "amy"), ("proj-b", "boss"), ("proj-old", "amy")):
        f = PJ.cfg_file(pid)
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(f'[project]\nid = "{pid}"\n')
        save_json(f.parent / "meta.json", {"owner": owner})
    name, entry = AS[who]
    return U.ident({"Cookie": f"{U.COOKIE}={raw['public' if who == 'public' else name]}"}), entry


def build(out: Path, kind: str = "normal", who=None) -> list[str]:
    """渲染到 out，返回项目 id。who：(Ident, 入口)，给了就照看板服务填 ME、给普通用户换成 users.view 的快照，另写 /api/me、/api/users 与登录页。"""
    from labmon import collect as C
    from pages import snapshots as S
    ov, pj, rec, ev = (getattr(S, n) for n in KINDS[kind])
    snap = ov()
    out.mkdir(parents=True, exist_ok=True)
    me = None
    if who:
        from labmon import config as CF, fleet as F, users as U
        ident, entry = who
        from unittest.mock import patch
        hosts = [{"id": "srv-a", "label": "主机 A", "ssh": "root@192.0.2.1", "port": 15155, "worker_home": "/root/data1/labmon", "users": ["amy"]},
                 {"id": "srv-b", "label": "主机 B", "ssh": "root@192.0.2.2", "port": 15156, "worker_home": "/root/data1/labmon"},
                 {"id": "srv-old2", "label": "旧主机", "ssh": "root@192.0.2.3", "port": 15157, "returned": True}]
        snap_pools = (snap.get("pool") or {}).get("pools") or []
        pm_mock = {
            p["id"]: {
                "id": p["id"], "host_id": p["host_id"], "label": p["label"],
                "hosts": [h["id"] for h in p.get("hosts") or []],
                "active_hosts": [h["id"] for h in p.get("hosts") or [] if not h.get("returned")],
                "members": list(p.get("members") or []),
                "member_weights": dict(p.get("member_weights") or {}),
                "exclusive": bool(p.get("exclusive")),
                "worker_home": "/root/data1/labmon",
            }
            for p in snap_pools if isinstance(p, dict) and p.get("id")
        }
        with patch.object(U, "user_hosts", return_value=hosts), patch.object(CF, "pools", return_value=pm_mock):
            acc = U.access(ident, snap) if ident.role != "admin" else None
            snap, me = U.view(ident, snap, acc), U.me(ident, entry)
            listing = U.listing(directory=True) if ident.role == "admin" else None
            if listing is not None:
                listing["board"] = {"lan": "https://192.0.2.10:8443", "public": "https://board.example", "has_ca": True}
        from labmon import push as P
        cats = P.event_cats(admin=ident.role == "admin")
        if ident.name == "amy":
            sess = {"projects": ["proj-a"], "tz": "Asia/Shanghai", "cn_holidays": True,
                    "windows": [{"days": [1, 2, 3, 4, 5], "start": "00:00", "end": "09:00"},
                                {"days": [1, 2, 3, 4, 5], "start": "18:30", "end": "24:00"},
                                {"days": [6, 7], "start": "00:00", "end": "24:00"}]}
            st = P.allow_session({"push": "bark", "server": "https://api.day.app", "key": "abc", "mute": [], "session": sess}, None)
            push_obj = {"set": True, "kind": "bark", "target": "Bark · abc…xyz", "mute": [], "cats": cats,
                        "session": sess, "session_status": st}
        else:
            st = P.allow_session(None, None)
            push_obj = {"set": False, "mute": [], "cats": cats, "session": P.default_session(), "session_status": st}
        me.update(commit="a1b2c3d000000000000000000000000000000000", push=push_obj)
        if ident.role != "admin" and isinstance(snap.get("fleet"), dict):
            # 普通用户预览：为本人持有的服务器写假曲线，抽屉内图表可直接渲染不报 404（#211）
            fdir = out / "fleet"
            fdir.mkdir(exist_ok=True)
            for s in (snap["fleet"].get("servers") or []) + (snap["fleet"].get("mine") or []):
                (fdir / f"{s['id']}.json").write_text(json.dumps({"id": s["id"], "series": S._series(30, 61.0, 1)}, ensure_ascii=False))
        (out / "api").mkdir(exist_ok=True)
        (out / "api" / "me.json").write_text(json.dumps(me, ensure_ascii=False))
        # 外部主机候选人列表与示例独立主机元数据（#481、#775，供离线预览 #/hosts/custom、#/ext/new、#/ext/share/<id> 零 404 渲染）
        (out / "api" / "hosts" / "external").mkdir(parents=True, exist_ok=True)
        (out / "api" / "hosts" / "external" / "candidates.json").write_text(
            json.dumps(U.share_candidates(), ensure_ascii=False))
        ext_demo = [
            {"id": "pub-fixed", "label": "实验室公共 4090", "standalone": True, "transport": "agent",
             "platform_kind": "none", "share": "private", "owner": "", "host_kind": "public", "shared_count": 2,
             "users": ["amy", "bob"] if ident.role == "admin" else [],
             "user_activity": {"amy": {"running": 1, "queued": 2, "queues": 1}} if ident.role == "admin" else None,
             "data_root": "/data/labmon", "cpu_quota": 16, "mem_quota_gb": 64, "vram_quota_gb": 24},
            {"id": "amy-mac", "label": "Amy 的 Mac Studio", "standalone": True, "transport": "agent",
             "platform_kind": "none", "share": "private", "owner": "amy", "host_kind": "owner_shared", "shared_count": 1,
             "users": ["amy", "bob"] if ident.name == "amy" else [],
             "user_activity": {"bob": {"running": 1, "queued": 1, "queues": 1}} if ident.name == "amy" else None,
             "data_root": "~/.local/share/labmon/work", "cpu_quota": 10, "mps_vram_gb": 48},
            {"id": "boss-box", "label": "Boss 的私有机", "standalone": True, "transport": "ssh",
             "ssh": "boss@192.0.2.88", "platform_kind": "none", "share": "private", "owner": "boss",
             "host_kind": "personal", "shared_count": 0, "users": ["boss"] if ident.name == "boss" else [],
             "data_root": "~/.local/share/labmon/work", "ssh_key_mode": "managed", "ssh_key_fp": "SHA256:demo"},
        ]
        if ident.name == "amy":
            ext_demo = [x for x in ext_demo if x["id"] in ("pub-fixed", "amy-mac")]
        elif ident.name == "carol":
            ext_demo = []
        (out / "api" / "hosts.json").write_text(json.dumps({"hosts": ext_demo, "pools": [], "missing": False}, ensure_ascii=False))
        av_dir = out / "api" / "avatar"
        av_dir.mkdir(exist_ok=True)
        for av_name in set(((snap.get("avatars") or {}).get("users") or {})) | {"boss", "amy", "bob", "carol"}:
            got = U.read_avatar(av_name, viewer=ident)
            if got:
                (av_dir / f"{av_name}.png").write_bytes(got[0])
        (out / "api" / "ephemeral").mkdir(exist_ok=True)
        eph_usage = snap.get("ephemeral_usage") or {
            "days": 7, "since": int(snap["generated"] - 6 * 86400), "until": int(snap["generated"]),
            "total_gpu_hours": 0.0, "total_cu": 0.0, "unrated_hours": 0.0,
            "jobs_done": 0, "jobs_failed": 0, "jobs_running": 0, "total_hours": 0.0, "daily": [], "specs": [],
        }
        (out / "api" / "ephemeral" / "usage.json").write_text(json.dumps(eph_usage, ensure_ascii=False))
        if listing:
            people = (snap.get("fleet") or {}).get("ops", {}).get("people", {})
            registered = {**F.registered_people(), **people}
            with patch.object(F, "registered_people", return_value=registered):
                listing["person_choices"] = U.free_people({u["name"]: {"fleet_person": u["fleet_person"]} for u in listing["users"]})
                listing["people"] = sorted(registered)
            (out / "api" / "users.json").write_text(json.dumps(listing, ensure_ascii=False))
            if entry == "lan":
                # 仅内网管理员离线预览提供 /api/pools/options 假数据，验证新建/编辑抽屉交互且零 404（#240）
                p_list = (snap.get("pool") or {}).get("pools") or []
                pool_opts = {
                    "pools": [{"id": p["id"], "host_id": p["host_id"], "label": p["label"],
                               "hosts": [h["id"] for h in p.get("hosts") or []], "members": list(p.get("members") or []),
                               "member_weights": dict(p.get("member_weights") or {}),
                               "exclusive": bool(p.get("exclusive")), "worker_home": "/root/data1/labmon",
                               "user_root_prefix": "/root/data1/{user}",
                               "lists": (p.get("queue") or {}).get("lists", 0)} for p in p_list],
                    "hosts": [
                        {"id": "srv-a", "label": "srv-a（A6000）", "worker_home": "/root/data1/labmon", "gpus": 2, "returned": False,
                         "standalone": False, "borrow": False, "share_host": True, "eligible": True, "why": "",
                         "pool_id": p_list[0]["id"] if p_list else None, "pool_label": p_list[0]["label"] if p_list else None,
                         "from_fleet": False, "fleet_holder": "", "can_demote": False, "demote_why": ""},
                        {"id": "srv-c", "label": "srv-c（A6000 备用）", "worker_home": "/root/data1/labmon", "gpus": 4, "returned": False,
                         "standalone": False, "borrow": False, "share_host": True, "eligible": True, "why": "",
                         "pool_id": None, "pool_label": None,
                         "from_fleet": True, "fleet_holder": "OWNER", "can_demote": True, "demote_why": ""},
                        {"id": "srv-other", "label": "srv-other（异域集群）", "worker_home": "/data/other/labmon", "gpus": 4, "returned": False,
                         "standalone": False, "borrow": False, "share_host": True, "eligible": True, "why": "",
                         "pool_id": None, "pool_label": None,
                         "from_fleet": False, "fleet_holder": "", "can_demote": False, "demote_why": ""},
                        {"id": "srv-ext", "label": "ext-4090（独立机）", "worker_home": "~/.local/share/labmon/work/labmon", "gpus": 1, "returned": False,
                         "standalone": True, "borrow": False, "share_host": True, "eligible": False, "why": "独立主机不共享集群 worker_home，不可入池",
                         "pool_id": None, "pool_label": None,
                         "from_fleet": False, "fleet_holder": "", "can_demote": False, "demote_why": ""},
                    ],
                    "fleet_servers": [
                        {"id": "srv-d", "label": "srv-d", "holder": "OWNER", "pool": "pool-public",
                         "state": "monitor_only", "status": "仅监控",
                         "why": "仅监控，尚未登记为常驻主机（可点击右侧「登记为常驻」以加入算力池）", "can_manage": True, "can_promote": True},
                        {"id": "srv-e", "label": "srv-e", "holder": "PERSON2", "pool": "pool-public",
                         "state": "borrowed", "status": "借用中",
                         "why": "借用中，不可入池（共有算力池仅支持常驻主机，与借卡解耦）", "can_manage": False, "can_promote": False},
                    ],
                    "users": [{"name": u["name"], "fleet_person": u.get("fleet_person")} for u in listing["users"] if u.get("role") != "admin"],
                    "admins": [{"name": u["name"], "fleet_person": u.get("fleet_person")} for u in listing["users"] if u.get("role") == "admin"],
                    "error": None,
                }
                (out / "api" / "pools").mkdir(parents=True, exist_ok=True)
                (out / "api" / "pools" / "options.json").write_text(json.dumps(pool_opts, ensure_ascii=False))
        (out / "login.html").write_text(C.render_page("login.html", {"empty": False, "entry": entry, "entry_name": U.ENTRIES[entry], "next": "",
                                                                     "pw_min": U.PW_MIN, "lock_min": U.LOCK_S // 60, "fails": U.FAIL_MAX}))
    if not who or ident.role == "admin":
        from labmon import fleet as F, fleetview as FV
        from labmon.platform import NAME_RE
        fleet = snap.get("fleet") or {}
        people = set(fleet.get("ops", {}).get("people", {})) | {h["holder"] for h in fleet.get("holders", [])}
        if people:
            details = out / "fleet" / "person"
            details.mkdir(parents=True, exist_ok=True)
            for n in people:
                if NAME_RE.fullmatch(n):
                    (details / f"{n}.json").write_text(json.dumps(FV.person(n, t=snap["generated"]), ensure_ascii=False))
    fill = (lambda f: f.write_text(C.fill(f.read_text(), "ME", me))) if me else (lambda f: None)
    C.write_page("overview.html", snap, out / "index.html", title="调度总览")
    fill(out / "index.html")
    (out / "overview.json").write_text(json.dumps(snap, ensure_ascii=False))
    from labmon.records import cat_of
    rows = rec()                                    # 形状照 serve 的 /records.json：{rows, more, cats}（不按查询串筛，各分类的条数照实给）
    if who and (see := U.visible(ident, acc)):
        rows = [r for r in rows if see(r)]
    cats: dict = {}
    for r in rows:
        cats[cat_of(r.get("kind"))] = cats.get(cat_of(r.get("kind")), 0) + 1
    (out / "records.json").write_text(json.dumps({"rows": rows, "more": False, "cats": cats}, ensure_ascii=False))
    ids = []
    for p in snap.get("projects") or []:
        d = out / "p" / p["id"]
        d.mkdir(parents=True, exist_ok=True)
        ps = {**pj(), "id": p["id"], "title": p.get("title") or p["id"]}
        C.write_page("page.html", ps, d / "index.html", title=ps["title"])
        fill(d / "index.html")
        (d / "snapshot.json").write_text(json.dumps(ps, ensure_ascii=False))
        (d / "events.json").write_text(json.dumps(ev(), ensure_ascii=False))
        ids.append(p["id"])
    return ids


class Handler(SimpleHTTPRequestHandler):
    """静态目录，另把看板服务的几个无扩展名的路由对到文件上（/login、/api/me、/api/users）。"""
    ALIAS = {"/login": "/login.html", "/api/me": "/api/me.json", "/api/users": "/api/users.json",
             "/api/hosts": "/api/hosts.json",
             "/api/hosts/external/candidates": "/api/hosts/external/candidates.json",
             "/api/pools/options": "/api/pools/options.json", "/api/ephemeral/usage": "/api/ephemeral/usage.json"}
    prefix = ""                                     # --prefix：上面几条也挂在前缀下

    def do_GET(self):
        u = urlsplit(self.path)
        if u.path == self.prefix + "/records.json" and u.query:
            rec_path = Path(self.translate_path(self.prefix + "/records.json"))
            if rec_path.is_file():
                from labmon.records import cat_of, notify_category, notify_result
                data = json.loads(rec_path.read_text(encoding="utf-8"))
                q = {k: v[0] for k, v in parse_qs(u.query).items()}
                rows = data.get("rows") or []
                cat_q, host_q, who_q = q.get("cat") or None, q.get("host") or None, q.get("who") or None
                to_q, ncat_q, nres_q = (q.get("to") or "").strip().lower() or None, q.get("ncat") or None, q.get("nres") or None
                words = (q.get("q") or "").lower().split()
                lim = min(int(q.get("limit") or 200), 1000) if str(q.get("limit") or "200").isdigit() else 200
                out = []
                for e in rows:
                    if cat_q and cat_of(e.get("kind")) != cat_q:
                        continue
                    if host_q and host_q not in {e.get("host"), *(e.get("hosts") or [])}:
                        continue
                    if who_q and e.get("who") != who_q and who_q not in (e.get("msg") or ""):
                        continue
                    if to_q and str(e.get("to") or "").lower() != to_q:
                        continue
                    if ncat_q and notify_category(e) != ncat_q:
                        continue
                    if nres_q and notify_result(e) != nres_q:
                        continue
                    if words:
                        hay = f"{e.get('msg') or ''} {e.get('detail') or ''} {e.get('reason') or ''} {e.get('error') or ''} {e.get('to') or ''} {e.get('project') or ''}".lower()
                        if not all(w in hay for w in words):
                            continue
                    out.append(e)
                body = json.dumps({"rows": out[:lim], "more": len(out) > lim, "cats": data.get("cats") if "cats" in q else None},
                                  ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
        super().do_GET()

    def translate_path(self, path):
        p = urlsplit(path).path
        al = {self.prefix + k: self.prefix + v for k, v in self.ALIAS.items()}
        if p in al:
            return super().translate_path(al[p])
        av_pfx = self.prefix + "/api/avatar/"
        if p.startswith(av_pfx) and "." not in p[len(av_pfx):]:
            return super().translate_path(p + ".png")
        return super().translate_path(path)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--port", type=int, default=8799)
    ap.add_argument("--kind", choices=KINDS, default="normal", help="快照：正常、恶意字符串、字段大量缺省、高并行短任务、大量小规模并行（项目页的紧凑视图）、借来的主机过了约定时间、车道的清单名长、清单搬走后原主机在跑完一格、依赖多且跨两台主机、算力池开了共享队列（#581）、时间线性能基准（#650）")
    ap.add_argument("--as", dest="who", choices=AS, default="admin", help="我是谁：内网管理员、公网管理员、普通用户、刚加入的普通用户")
    ap.add_argument("--prefix", default="", help="照反代挂在这个路径前缀下（如 /pfx，#165）")
    a = ap.parse_args()
    pfx = "/" + a.prefix.strip("/") if a.prefix.strip("/") else ""
    if a.port == 8765:
        sys.exit("8765 是看板服务的端口，换一个")
    for s in (signal.SIGTERM, signal.SIGHUP):     # 被 kill、关掉终端也走 finally（kill -9 接不住）
        signal.signal(s, lambda *_: sys.exit(0))
    tmp = tempfile.mkdtemp(prefix="labmon-preview-")
    os.environ.update(LABMON_NO_NOTIFY="1", LABMON_NO_KEYCHAIN="1", LABMON_LAN="off",
                      LABMON_STATE=str(Path(tmp, "state")), LABMON_HOSTS=str(ROOT / "tests" / "_no_user_hosts.toml"))
    try:     # 退出（Ctrl-C、端口被占、渲染出错）都删掉临时目录
        top = Path(tmp, "site")
        out = top / pfx.lstrip("/") if pfx else top
        ids = build(out, a.kind, accounts(a.who))
        hosts = [h["id"] for h in json.loads((out / "overview.json").read_text()).get("hosts") or []]
        try:
            Handler.prefix = pfx
            srv = ThreadingHTTPServer(("127.0.0.1", a.port), functools.partial(Handler, directory=str(top)))
        except OSError as e:
            sys.exit(f"端口 {a.port} 用不了（{e.strerror or e}），换一个 --port")
        print(f"预览：http://127.0.0.1:{a.port}{pfx}/  （目录 {out}，退出时删除）")
        print(f"路由：#/  #/hosts  #/hosts/scm  #/hosts/custom  #/hosts/colab  #/disk  #/people  #/host/{hosts[0] if hosts else '<id>'}  {'  '.join('#/p/' + i for i in ids) or '（这身份没有可见项目）'}  #/me  /login（--as {a.who}）", flush=True)
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()

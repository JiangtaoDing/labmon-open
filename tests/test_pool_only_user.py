"""Issue #501 PR 1：纯算力池用户后端全链路与 CLI 集成测试。

覆盖：
1. config.resolve_pool(..., who=who) 按用户有权池解析，防多池泄露与越权枚举；
2. workerctl.project_init & POST /api/project/init 支持 pool / pool:<id>、目录围栏、{user_lower}/{disk_dir} 占位符与 SSH 255 回退；
3. disk.person_disk_dir 从 owners.json 与快照 disk.owners 解析个人一级目录与非法段过滤；
4. api.hosts & labmon host list 展示池 data_root 与 user_root；
5. 普通用户 pause --now 不再误扫全站无权机 403，pause/resume --host pool[:<id>] 经 expand_pool_hosts 展开与 need_pause 核对；
6. via_candidates(fallback_peers=True) / queuectl._run_remote 255 回退、new_queue --root 提示、parse_queue_target 漏文件名拦截、
   api.worker fit 仅 255 回退、pool.status_text 普通用户他人清单数字聚合；
7. disk._ours 收录 user_root_prefix 池项目、api.records 并入 compute_scope pool_host_ids、
   _resolve_hosts 拦截 [[hosts]] 写池 ID、put_config 403 提示、api.check 空登记提示与 users.listing() 返回 pools。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import add_account, board, make_token  # noqa: E402

from labmon import __main__ as CLI
from labmon import api as A
from labmon import config as CF
from labmon import disk as DK
from labmon import lease as LS
from labmon import pool as PO
from labmon import projects as PJ
from labmon import queuectl as QCTL
from labmon import records as RC
from labmon import state as ST
from labmon import users as U
from labmon import workerctl as W


def _req(base: str, method: str, path: str, tok: str, body: dict | None = None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Authorization": f"Bearer {tok}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    return urllib.request.Request(base + path, data=data, method=method, headers=headers)


class PoolOnlyUserBackendTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.st = self.d / "state"
        self.st.mkdir()
        self.hf = self.d / "hosts.toml"
        self.shared = self.d / "shared"
        (self.shared / "admin").mkdir(parents=True)
        (self.shared / "admin" / "envs" / "pt24").mkdir(parents=True)
        (self.shared / "admin" / "datasets" / "imagenet").mkdir(parents=True)
        (self.shared / "admin" / "README.md").write_text("KEEP_SHARED_README\n")
        self.env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(self.st),
            "LABMON_HOSTS": str(self.hf),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
            "LABMON_LAN": "on",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.addCleanup(self.tmp.cleanup)
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        self.write_hosts()
        self.boss = U.Ident("boss", "admin", U.ROLE_SCOPES["admin"], "token", "k_boss")
        self.alice = U.Ident("ALICE", "user", U.ROLE_SCOPES["user"], "token", "k_alice")
        self.bob = U.Ident("bob", "user", U.ROLE_SCOPES["user"], "token", "k_bob")
        self.dave = U.Ident("dave", "user", U.ROLE_SCOPES["user"], "token", "k_dave")

    def write_hosts(self, extra: str = ""):
        dr = str(self.shared / "admin")
        wh = str(self.shared / "labmon")
        u_root = str(self.shared) + "/{disk_dir}"
        self.hf.write_text(f"""
[[hosts]]
id = "h1"
ssh = "u@192.0.2.11"
port = 2222
data_root = "{dr}"
worker_home = "{wh}"
shared = ["{self.shared}"]

[[hosts]]
id = "h2"
ssh = "u@192.0.2.12"
data_root = "{dr}"
worker_home = "{wh}"
shared = ["{self.shared}"]

[[hosts]]
id = "h3"
ssh = "u@192.0.2.13"
data_root = "{dr}"
worker_home = "{wh}"
shared = ["{self.shared}"]

[[hosts]]
id = "h4"
ssh = "u@192.0.2.14"
data_root = "{dr}"
worker_home = "{wh}"
shared = ["{self.shared}"]

[[hosts]]
id = "h_off"
ssh = "u@192.0.2.15"
data_root = "{dr}"
worker_home = "{wh}"
returned = "2026-12-01 08:00"

[[hosts]]
id = "solo"
ssh = "u@203.0.113.10"
standalone = true
platform_kind = "none"
share = "pool"
data_root = "{self.d / 'solo_work'}"

[pools.a100]
label = "A100 共有池"
hosts = ["h1", "h2"]
members = ["ALICE"]
exclusive = true
user_root_prefix = "{u_root}"

[pools.h800]
label = "H800 共有池"
hosts = ["h3"]
members = ["ALICE", "bob"]
exclusive = true

[pools.secret]
label = "内部池"
hosts = ["h4"]
members = ["carol"]
exclusive = true

[pools.empty]
label = "空池"
hosts = ["h_off"]
members = ["bob"]
exclusive = true
{extra}
""")

    # ---------- 1. resolve_pool(..., who=who) 与权限不泄露 ----------
    def test_resolve_pool_scoped_by_user_and_no_leak(self):
        # bob 在全站 4 池中仅属 h800 与 empty；若把 empty 去掉则 bob 仅属 1 池 h800，裸 pool 自动解析为 h800
        self.hf.write_text(self.hf.read_text().split("[pools.empty]")[0])
        p_bob = CF.resolve_pool("pool", who=self.bob)
        self.assertIsNotNone(p_bob)
        self.assertEqual(p_bob["id"], "h800")
        self.assertTrue(U.may_host(self.bob, "pool"))
        self.assertTrue(U.may_host(self.bob, "pool:h800"))
        self.assertFalse(U.may_host(self.bob, "pool:secret"))
        self.assertIsNone(CF.resolve_pool("pool:secret", who=self.bob))

        # ALICE 属 a100 与 h800（2 池），裸 pool 报错仅列有权池，绝不泄露 pool:secret
        with self.assertRaises(CF.ConfigError) as cm:
            CF.resolve_pool("pool", who=self.alice)
        msg = str(cm.exception)
        self.assertIn("pool:a100", msg)
        self.assertIn("pool:h800", msg)
        self.assertNotIn("pool:secret", msg)

        # dave 属 0 池，裸 pool 返回 None
        self.assertIsNone(CF.resolve_pool("pool", who=self.dave))
        self.assertFalse(U.may_host(self.dave, "pool"))

        # 管理员看全站多池（含 pool:secret）
        with self.assertRaises(CF.ConfigError) as cm_adm:
            CF.resolve_pool("pool", who=self.boss)
        self.assertIn("pool:secret", str(cm_adm.exception))

    # ---------- 7. disk.person_disk_dir 与 {user_lower} / {disk_dir} 占位符 ----------
    def test_person_disk_dir_and_user_root_placeholders(self):
        # ① 无映射回退 user.lower()
        self.assertEqual(DK.person_disk_dir("ALICE", "Alice Zhang", snap={}), "alice")

        # ② owners.json 显式映射自定义目录名 + 过滤非法段
        ST.save_json(DK._f("owners.json"), {
            "owners": {
                "../evil": "ALICE",
                "bad/path": "ALICE",
                "alice_work": "ALICE",
                "pub": DK.PUBLIC,
            },
            "limits": {},
        })
        self.assertEqual(DK.person_disk_dir("ALICE", None, snap={}), "alice_work")

        # ③ 多目录时优先命中 user.lower()
        ST.save_json(DK._f("owners.json"), {
            "owners": {
                "alice_old": "Alice Zhang",
                "alice": "Alice Zhang",
            },
            "limits": {},
        })
        self.assertEqual(DK.person_disk_dir("ALICE", "Alice Zhang", snap={}), "alice")

        # ④ 仅快照 disk.owners 中登记（owners.json 为空）
        ST.save_json(DK._f("owners.json"), {"owners": {}, "limits": {}})
        snap = {"disk": {"owners": [
            {"name": "Bob Li", "public": False, "dirs": ["..", "bob_home"]},
        ]}}
        self.assertEqual(DK.person_disk_dir("BOB", "Bob Li", snap=snap), "bob_home")

        # ④b Codex P2 回归：owners.json 已将旧同名目录重新分配给他人或公共目录时，绝不采用尚未刷新的过期快照目录
        ST.save_json(DK._f("owners.json"), {
            "owners": {"alice": "Bob Li", "alice_pub": DK.PUBLIC, "alice_new": "Alice Zhang"},
            "limits": {},
        })
        stale_snap = {"disk": {"owners": [
            {"name": "Alice Zhang", "public": False, "dirs": ["alice", "alice_pub", "alice_new"]},
        ]}}
        self.assertEqual(DK.person_disk_dir("alice", "Alice Zhang", snap=stale_snap), "alice_new")

        # ⑤ _expand_user_prefix / user_root_prefix_for 支持 {user_lower} 与 {disk_dir}
        ST.save_json(DK._f("owners.json"), {"owners": {"alice_work": "ALICE"}, "limits": {}})
        pcfg_lower = {"id": "p1", "label": "P1", "user_root_prefix": "/data/{user_lower}"}
        pcfg_disk = {"id": "p2", "label": "P2", "user_root_prefix": "/data/{disk_dir}"}
        pcfg_plain = {"id": "p3", "label": "P3", "user_root_prefix": "/data/users"}
        self.assertEqual(QCTL.user_root_prefix_for(self.alice, pool_cfg=pcfg_lower)[0], "/data/alice")
        self.assertEqual(QCTL.user_root_prefix_for(self.alice, pool_cfg=pcfg_disk)[0], "/data/alice_work")
        self.assertEqual(QCTL.user_root_prefix_for(self.alice, pool_cfg=pcfg_plain)[0], "/data/users/ALICE")
        # 管理员不受限
        self.assertIsNone(QCTL.user_root_prefix_for(self.boss, pool_cfg=pcfg_disk)[0])

    # ---------- 2. project_init pool[:<id>] + 围栏 + SSH 255 回退 + HTTP 路由 ----------
    def test_project_init_pool_fence_fallback_and_http(self):
        ST.save_json(DK._f("owners.json"), {"owners": {"alice_work": "ALICE"}, "limits": {}})
        # 让 h1 离线、h2 在线健康，验证优先选 h2；以及 h2 返 255 时回退 h1
        ST.save_json(ST.state_dir() / "snapshot.json", {
            "hosts": [
                {"id": "h1", "worker_up": False, "error": "timeout"},
                {"id": "h2", "worker_up": True, "error": None},
                {"id": "h3", "worker_up": True, "error": None},
            ],
        })

        # 真实本地 bash 模拟 SSH 执行（去掉 h["ssh"] 走本机 bash，记录选中的主机顺序）
        real_ssh = W.ssh
        picked = []

        def fake_ssh(h, remote, stdin="", timeout=None):
            picked.append(h["id"])
            if len(picked) == 1 and h["id"] == "h2":
                # 第一次模拟 h2 SSH 255，验证回退到 h1
                return 255, "ssh: connect to host failed"
            h_local = {**h, "ssh": None}
            return real_ssh(h_local, remote, stdin=stdin, timeout=timeout)

        # 普通用户 ALICE 初始化 pool:a100 -> 应先试 h2（在线），255 后回退 h1，并建到 /shared/alice_work/projects/exp1，不覆写公共 README.md
        with mock.patch.object(W, "ssh", side_effect=fake_ssh):
            rc, out = W.project_init("pool:a100", "exp1", who=self.alice)
        self.assertEqual(rc, 0, out)
        self.assertEqual(picked, ["h2", "h1"])
        expected_dir = self.shared / "alice_work" / "projects" / "exp1"
        self.assertTrue(expected_dir.is_dir())
        self.assertEqual((self.shared / "admin" / "README.md").read_text(), "KEEP_SHARED_README\n")
        self.assertIn(str(expected_dir), out)
        self.assertIn("envs/：pt24", out)
        self.assertIn("共享盘同池各机互通", out)
        self.assertIn("本次经 h1 执行", out)

        # 传池内物理机 h2 同样命中围栏（经 host_pool 识别 pcfg）
        with mock.patch.object(W, "ssh", side_effect=lambda h, r, stdin="", timeout=None: real_ssh({**h, "ssh": None}, r, stdin=stdin)):
            rc_h, out_h = W.project_init("h2", "exp2", who=self.alice)
        self.assertEqual(rc_h, 0, out_h)
        self.assertTrue((self.shared / "alice_work" / "projects" / "exp2").is_dir())
        self.assertEqual((self.shared / "admin" / "README.md").read_text(), "KEEP_SHARED_README\n")

        # 管理员初始化 pool:a100 -> 不受围栏限制，建到 <data_root>/projects/adm_p 并更新 README.md
        with mock.patch.object(W, "ssh", side_effect=lambda h, r, stdin="", timeout=None: real_ssh({**h, "ssh": None}, r, stdin=stdin)):
            rc_a, out_a = W.project_init("pool:a100", "adm_p", who=self.boss)
        self.assertEqual(rc_a, 0, out_a)
        self.assertTrue((self.shared / "admin" / "projects" / "adm_p").is_dir())
        self.assertIn(f"{self.shared / 'admin'}/projects/adm_p/", out_a)
        self.assertIn("共享盘同池各机互通", out_a)

        # 端到端 HTTP POST /api/project/init：单池自动解析、多池 400、非池成员 403、空池 rc=3
        srv = board(self, scopes=("admin",), name="boss", role="admin")
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        tok_alice = make_token("ALICE", role="user", scopes=("read", "project"))
        tok_bob = make_token("bob", role="user", scopes=("read", "project"))

        # 非池成员 bob 访问 pool:secret -> 403
        with self.assertRaises(urllib.error.HTTPError) as e403:
            self.opener.open(_req(base, "POST", "/api/project/init", tok_bob, {"host": "pool:secret", "name": "p1"}))
        self.assertEqual(e403.exception.code, 403)

        # 多池用户 ALICE 传裸 pool -> 400 且仅列有权池
        with self.assertRaises(urllib.error.HTTPError) as e400:
            self.opener.open(_req(base, "POST", "/api/project/init", tok_alice, {"host": "pool", "name": "p1"}))
        self.assertEqual(e400.exception.code, 400)
        body400 = json.loads(e400.exception.read())["error"]
        self.assertIn("pool:a100", body400)
        self.assertIn("pool:h800", body400)
        self.assertNotIn("pool:secret", body400)

        # 空池 pool:empty -> rc=3 清晰提示
        with self.opener.open(_req(base, "POST", "/api/project/init", tok_bob, {"host": "pool:empty", "name": "p1"})) as resp:
            d_emp = json.loads(resp.read())
        self.assertEqual(d_emp["rc"], 3)
        self.assertIn("目前没有在用主机", d_emp["err"])

        # 去掉 empty 池后 bob 仅属 h800，传裸 pool 端到端 200 成功
        self.hf.write_text(self.hf.read_text().split("[pools.empty]")[0])
        with mock.patch.object(W, "ssh", side_effect=lambda h, r, stdin="", timeout=None: real_ssh({**h, "ssh": None}, r, stdin=stdin)):
            with self.opener.open(_req(base, "POST", "/api/project/init", tok_bob, {"host": "pool", "name": "bob_p"})) as resp:
                d_ok = json.loads(resp.read())
        self.assertEqual(d_ok["rc"], 0, d_ok)
        self.assertIn("bob_p", d_ok["out"])

    # ---------- 3. api.hosts & labmon host list 展示 data_root 与 user_root ----------
    def test_api_hosts_and_cli_host_list_show_pool_dirs(self):
        ST.save_json(DK._f("owners.json"), {"owners": {"alice_work": "ALICE"}, "limits": {}})
        srv = board(self, scopes=("admin",), name="boss", role="admin")
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        tok_alice = make_token("ALICE", role="user", scopes=("read", "project"))
        tok_boss = make_token("boss", role="admin", scopes=("admin",))

        with self.opener.open(_req(base, "GET", "/api/hosts", tok_alice)) as resp:
            r_alice = json.loads(resp.read())
        by_pid = {p["id"]: p for p in r_alice["pools"]}
        self.assertEqual(set(by_pid), {"a100", "h800"})
        self.assertEqual(by_pid["a100"]["data_root"], str(self.shared / "admin"))
        self.assertEqual(by_pid["a100"]["user_root"], str(self.shared / "alice_work"))
        self.assertIsNone(by_pid["h800"]["user_root"])
        self.assertEqual(by_pid["h800"]["data_root"], str(self.shared / "admin"))

        with self.opener.open(_req(base, "GET", "/api/hosts", tok_boss)) as resp:
            r_boss = json.loads(resp.read())
        adm_a100 = next(p for p in r_boss["pools"] if p["id"] == "a100")
        self.assertIsNone(adm_a100["user_root"])
        self.assertEqual(adm_a100["data_root"], str(self.shared / "admin"))

        # CLI labmon host list 输出包含「你的项目目录」与「共享盘目录」
        buf = io.StringIO()
        with mock.patch.object(CLI, "_call", return_value=r_alice), contextlib.redirect_stdout(buf):
            rc = CLI.cmd_host(["list"])
        self.assertEqual(rc, 0)
        cli_out = buf.getvalue()
        self.assertIn(f"你的项目目录：{self.shared / 'alice_work'}", cli_out)
        self.assertIn(f"共享盘目录：{self.shared / 'admin'}/projects/", cli_out)
        self.assertIn("上传代码可经池内任一在线主机或入口机 SSH 写入", cli_out)

    # ---------- 4. 普通用户 pause --now 与 --host pool[:<id>] ----------
    def test_pause_now_and_host_pool_expansion(self):
        self.hf.write_text(self.hf.read_text().split("[pools.empty]")[0])
        srv = board(self, scopes=("admin",), name="boss", role="admin")
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        tok_alice = make_token("ALICE", role="user", scopes=("read", "project"))
        tok_bob = make_token("bob", role="user", scopes=("read", "project"))
        tok_boss = make_token("boss", role="admin", scopes=("admin",))
        PJ.put_config("pa", 'id = "pa"\n', owner="ALICE")
        PJ.put_config("pb", 'id = "pb"\n', owner="bob")

        # 1. 普通用户 bob（仅属 h800->h3，对 h1/h2/h4/solo 均无权）执行 pause --now 不再 403，仅发给 h3
        seen_ovr = []

        def fake_ovr(action, kind, target, hosts, *a, **kw):
            seen_ovr.append((action, kind, target, list(hosts), kw))
            return [{"host": h, "rc": 0, "out": f"生效中：暂停 {target}，永久\n"} for h in hosts]

        with mock.patch.object(LS, "primary", return_value=True), \
                mock.patch.object(W, "override_each", side_effect=fake_ovr):
            with self.opener.open(_req(base, "POST", "/api/override/pause", tok_bob, {"target": "pb", "now": True})) as resp:
                r1 = json.loads(resp.read())
        self.assertEqual(r1["rc"], 0, r1)
        self.assertEqual(seen_ovr[-1][3], ["h3"])

        # 2. bob 传 --host pool（自动解析为 h800 -> h3）与 ALICE 传 --host pool:a100（展开为 h1, h2）
        with mock.patch.object(LS, "primary", return_value=True), \
                mock.patch.object(W, "override_each", side_effect=fake_ovr):
            with self.opener.open(_req(base, "POST", "/api/override/pause", tok_bob, {"target": "pb", "hosts": ["pool"]})) as resp:
                r2 = json.loads(resp.read())
            with self.opener.open(_req(base, "POST", "/api/override/pause", tok_alice, {"target": "pa", "hosts": ["pool:a100"]})) as resp:
                r3 = json.loads(resp.read())
            with self.opener.open(_req(base, "POST", "/api/override/pause", tok_boss, {"target": "pa", "hosts": ["pool:a100"]})) as resp:
                r4 = json.loads(resp.read())
        self.assertEqual(r2["rc"], 0)
        self.assertEqual(seen_ovr[-3][3], ["h3"])
        self.assertEqual(r3["rc"], 0)
        self.assertEqual(seen_ovr[-2][3], ["h1", "h2"])
        self.assertEqual(r4["rc"], 0)
        self.assertEqual(seen_ovr[-1][3], ["h1", "h2"])

        # 3. 管理员在 h1 下了单机暂停后，普通用户 ALICE 传 resume --host pool:a100 必须被 need_pause 拦 403
        ST.save_json(ST.state_dir() / "snapshot.json", {
            "hosts": [
                {"id": "h1", "status": {"overrides": [{"kind": "pause", "target": "pa", "by": "boss"}]}},
                {"id": "h2", "status": {"overrides": []}},
            ],
        })
        with self.assertRaises(urllib.error.HTTPError) as e_np:
            self.opener.open(_req(base, "POST", "/api/override/resume", tok_alice, {"target": "pa", "hosts": ["pool:a100"]}))
        self.assertEqual(e_np.exception.code, 403)

        # 4. 普通用户传无权池 --host pool:secret -> 403
        with self.assertRaises(urllib.error.HTTPError) as e_sec:
            self.opener.open(_req(base, "POST", "/api/override/pause", tok_bob, {"target": "pb", "hosts": ["pool:secret"]}))
        self.assertEqual(e_sec.exception.code, 403)

    # ---------- 5. 队列与 worker 健壮性 ----------
    def test_queue_and_worker_robustness(self):
        # 5a. via_candidates(fallback_peers=True)：共享盘主机首位为自己，其余同 worker_home 在线机排前；独立机不回退
        ST.save_json(ST.state_dir() / "snapshot.json", {
            "hosts": [
                {"id": "h1", "worker_up": False, "error": "down"},
                {"id": "h2", "worker_up": False, "error": "down"},
                {"id": "h3", "worker_up": True, "error": None},
                {"id": "h4", "worker_up": False, "error": "down"},
            ],
        })
        cands = W.via_candidates("h1", fallback_peers=True)
        self.assertEqual(cands[0]["id"], "h1")
        self.assertEqual(cands[1]["id"], "h3")
        self.assertEqual(set(c["id"] for c in cands), {"h1", "h2", "h3", "h4"})
        self.assertEqual([c["id"] for c in W.via_candidates("solo", fallback_peers=True)], ["solo"])

        # 5b. queuectl._run_remote 在池内物理机 h1 返回 255 时自动回退到同域在线机 h3
        tried = []

        def fake_remote_ssh(cand, cmd, stdin=""):
            tried.append(cand["id"])
            if cand["id"] == "h1":
                return 255, "Connection timed out"
            return 0, json.dumps({"ok": True, "items": []}) + "\n"

        res = QCTL._run_remote("h1", str(self.shared / "labmon"), "queue_ls", {"items": []}, ssh_fn=fake_remote_ssh)
        self.assertTrue(res["ok"])
        self.assertEqual(tried, ["h1", "h3"])

        # 5c. parse_queue_target 拦截漏写文件名的 pool:<id>
        self.assertEqual(QCTL.parse_queue_target("pool:jobs.txt"), ("pool", "jobs.txt"))
        self.assertEqual(QCTL.parse_queue_target("pool:a100:jobs.txt"), ("pool:a100", "jobs.txt"))
        with self.assertRaises(ValueError) as ve:
            QCTL.parse_queue_target("pool:a100")
        self.assertIn("pool:<id>:<清单文件名>", str(ve.exception))

        # 5d. new_queue 未传 --root 且无已有登记目录时：
        #     - 规范目录尚未初始化（远端 404）时转 400 并提示示例 --root 与 project init 命令；
        #     - 规范目录已存在且无歧义时自动推导 --root 直接创建并登记（#825）。
        #     同时校验真实上游 users.me() 附带 pool_info（含展开后的 user_root 围栏摘要）。
        PJ.put_config("pa", 'id = "pa"\n', owner="ALICE")
        ST.save_json(DK._f("owners.json"), {"owners": {"alice_work": "ALICE"}, "limits": {}})
        me_alice = U.me(self.alice, "lan")
        pinfo = {x["host_id"]: x for x in (me_alice.get("pool_info") or [])}
        self.assertIn("pool:a100", pinfo)
        self.assertEqual(pinfo["pool:a100"]["user_root"], f"{self.shared / 'alice_work'}")

        from labmon.worker import ops as WOPS
        import json as _json

        def _local_op_ssh(h, cmd, stdin=""):
            req = _json.loads(stdin)
            res = WOPS.run_op(req["op"], req["spec"])
            return (0, _json.dumps(res, ensure_ascii=False))

        with mock.patch.object(LS, "primary", return_value=True):
            with self.assertRaises(QCTL.QueueError) as qe:
                QCTL.new_queue(self.alice, "pa", "pool:a100", "q1.txt", snap={"regs": []}, ssh_fn=_local_op_ssh)
        self.assertEqual(qe.exception.code, 400)
        self.assertIn(f"--root {self.shared / 'alice_work'}/projects/pa", qe.exception.msg)
        self.assertIn("labmon project init pool:a100 pa", qe.exception.msg)

        # 规范目录由 project init 建好后，省略 --root 自动推导成功
        pa_dir = self.shared / "alice_work" / "projects" / "pa"
        pa_dir.mkdir(parents=True, exist_ok=True)
        w_calls = []
        with mock.patch.object(LS, "primary", return_value=True):
            r_auto = QCTL.new_queue(
                self.alice, "pa", "pool:a100", "q1.txt", snap={"regs": []},
                ssh_fn=_local_op_ssh,
                worker_fn=lambda *a, **k: w_calls.append(a) or {"rc": 0, "out": "added\n", "err": ""},
            )
        self.assertEqual(r_auto["root"], str(pa_dir))
        self.assertTrue((pa_dir / "q1.txt").is_file())
        self.assertTrue((pa_dir / "q1.env").is_file())
        self.assertEqual(len(w_calls), 1)

        # 5e. api.worker fit 仅在 rc == 255 时回退下一台，遇业务错（rc == 2）立即返回
        alice_root = f"{self.shared / 'alice_work'}/projects/pa"
        fit_calls = []
        with mock.patch.object(W, "run_out", side_effect=lambda *a, **k: fit_calls.append(a[1]) or (2, "清单不存在\n")):
            rf = A.worker("fit", "pool:a100", [alice_root, "q.txt"], project="pa", lst=True, who=self.alice)
        self.assertEqual(rf["rc"], 2)
        self.assertEqual(len(fit_calls), 1)

        fit_calls2 = []

        def fit_255_then_ok(sub, via, *a, **k):
            fit_calls2.append(via)
            return (255, "ssh fail") if len(fit_calls2) == 1 else (0, "ok\n")

        with mock.patch.object(W, "run_out", side_effect=fit_255_then_ok):
            rf2 = A.worker("fit", "pool:a100", [alice_root, "q.txt"], project="pa", lst=True, who=self.alice)
        self.assertEqual(rf2["rc"], 0)
        self.assertEqual(len(fit_calls2), 2)

        # 5f. pool.status_text 对普通用户也展示他人共享清单纯数字聚合，且不泄露他人项目名
        pcfg = CF.resolve_pool("pool:a100", who=self.alice)
        now = time.time()
        snap = {
            "hosts": [{"id": "h1", "worker_up": True, "status": {"info": {"gpus": [{"index": 0}]}, "running": []}}],
            "regs": [{"host": "pool:a100", "queues": [
                {"project": "pa", "root": "/r/pa", "jobs": "q.txt", "shared": "a100"},
                {"project": "secret_other", "root": "/r/other", "jobs": "q2.txt", "shared": "a100"},
            ]}],
        }
        txt_own = PO.status_text(pcfg, snap, own=True, projects={"pa"}, now=now)
        self.assertIn("共享清单（1 条）", txt_own)
        self.assertIn("另有 1 条他人清单", txt_own)
        self.assertNotIn("secret_other", txt_own)
        self.assertNotIn("/r/other", txt_own)
        # 本人没有清单、他人有
        txt_only_other = PO.status_text(pcfg, snap, own=True, projects={"p_none"}, now=now)
        self.assertIn("共享清单：2 条（他人）", txt_only_other)
        self.assertNotIn("secret_other", txt_only_other)

    # ---------- 6. disk._ours、records、config 校验、put_config、check、users.listing ----------
    def test_disk_ours_records_config_check_and_users_listing(self):
        # 6a. disk._ours 收录位于 user_root_prefix（非首台机 data_root）的池项目，并经 project_storage / users.view 端到端投影
        t = time.time()
        alice_proj = str(self.shared / "alice_work" / "projects" / "pa")
        unit_path = f"{alice_proj}/runs"
        ix = {
            "host": "h1", "t": t, "root": str(self.shared),
            "df": {"t": t, "total": 1000 * CF.GIB, "used": 200 * CF.GIB, "free": 800 * CF.GIB},
            "units": {
                unit_path: {"b": 5 * CF.GIB, "t": t, "n": 42, "m": t - 10, "top": [["ckpt.pt", 4 * CF.GIB]]},
                f"{self.shared}/admin/projects/adm_p/runs": {"b": 2 * CF.GIB, "t": t, "n": 10, "m": t - 10},
            },
        }
        ST.save_json(DK._f("index.json"), ix)
        hosts_entries = [{
            "id": "h1", "worker_up": True,
            "status": {"storage": {"projects": {alice_proj: "pa", f"{self.shared}/admin/projects/adm_p": "adm_p"}}},
        }]
        v, _ = DK.update(hosts_entries, t, {})
        self.assertIsNotNone(v)
        self.assertIn("pa", v["ours"]["projects"])
        self.assertEqual(v["ours"]["projects"]["pa"]["b"], 5 * CF.GIB)

        snap = {"generated": t, "disk": v, "hosts": hosts_entries, "projects": [], "regs": [], "pool": {"pools": [], "lists": {}}}
        ps = DK.project_storage("pa", snap)
        self.assertEqual(ps["b"], 5 * CF.GIB)
        self.assertEqual(len(ps["dirs"]), 1)
        self.assertEqual(ps["dirs"][0]["name"], "runs")

        PJ.put_config("pa", 'id = "pa"\n', owner="ALICE")
        add_account("boss", "admin")
        add_account("ALICE", "user")
        add_account("bob", "user")
        view_alice = U.view(self.alice, snap)
        self.assertEqual([d["p"] for d in view_alice["disk"]["ours"]["dirs"]], ["pa"])

        # 6b. api.records 将 compute_scope pool_host_ids 并入允许主机集合（快照只有池内物理机 h1 时仍支持 --host pool / pool:a100）
        self.hf.write_text(self.hf.read_text().split("[pools.empty]")[0])
        PJ.put_config("pb", 'id = "pb"\n', owner="bob")
        ST.save_json(PJ.out_dir("pb") / "snapshot.json", {"hosts": [{"id": "h3"}]})
        RC.log_events([
            {"kind": "queue_edit", "host": "pool:h800", "project": "pb", "msg": "bob 在 pool:h800 新建清单"},
            {"kind": "pool", "hosts": ["h3", "pool:h800"], "project": "pb", "msg": "撤回 h3 上的登记"},
        ], t=t)
        rec_all = A.records("pb", who=self.bob)
        self.assertEqual(rec_all["rc"], 0)
        self.assertEqual(len(rec_all["data"]), 2)
        rec_pool = A.records("pb", host="pool", who=self.bob)
        self.assertEqual(rec_pool["rc"], 0, rec_pool)
        self.assertEqual(len(rec_pool["data"]), 2)
        rec_named = A.records("pb", host="pool:h800", who=self.bob)
        self.assertEqual(rec_named["rc"], 0, rec_named)
        self.assertEqual(len(rec_named["data"]), 2)

        # 6c. config._resolve_hosts 拦截 monitor.toml 的 [[hosts]] 写 pool / pool:<id>
        for bad_id in ("pool", "pool:a100"):
            with self.assertRaises(CF.ConfigError) as ce:
                CF.load(self.d / "m.toml", f'id = "px"\n[[hosts]]\nid = "{bad_id}"\n')
            self.assertIn("不能写算力池入口", str(ce.exception))

        # 6d. projects.put_config 普通用户 403 提示删掉 [[hosts]] / [[queues]]
        with self.assertRaises(PJ.Refused) as pe:
            PJ.put_config("pnew", 'id = "pnew"\n[[hosts]]\nid = "h1"\n', ops=False)
        self.assertEqual(pe.exception.code, 403)
        self.assertIn("删除 [[hosts]] / [[queues]] 后重推即可", pe.exception.msg)

        # 6e. api.check 无主机无登记时输出友好引导而非“0 台主机”
        chk = A.check("pb", 'id = "pb"\n', may=lambda h: U.may_host(self.bob, h))
        self.assertEqual(chk["rc"], 0)
        self.assertIn("尚无已登记清单", chk["out"])
        self.assertNotIn("0 台主机", chk["out"])

        # 6f. users.listing() 返回每个账号所属 pools
        lst = U.listing()
        by_u = {u["name"]: u for u in lst["users"]}
        self.assertEqual(by_u["ALICE"]["pools"], ["a100", "h800"])
        self.assertEqual(by_u["bob"]["pools"], ["h800"])
        self.assertEqual(by_u["boss"]["pools"], ["a100", "h800", "secret"])

    # ---------- 7. Codex 审查回归：私有主机回退隔离 + 独立主机新占位符全链路 ----------
    def test_codex_regression_private_fallback_and_standalone_placeholders(self):
        import subprocess
        from labmon.worker import pure as WP

        # 7a. 同 worker_home 下存在他人 member_auto 私有服务器时，via_candidates 与 _run_remote 绝不回退到他人私有机或普通用户无权机
        wh = str(self.shared / "labmon")
        dr = str(self.shared / "admin")
        self.write_hosts(extra=f"""
[[hosts]]
id = "srv-carol"
ssh = "u@192.0.2.99"
data_root = "{dr}"
worker_home = "{wh}"
member_auto = true
users = ["carol"]
""")
        ST.save_json(ST.state_dir() / "snapshot.json", {
            "hosts": [
                {"id": "h1", "worker_up": False, "error": "down"},
                {"id": "h2", "worker_up": False, "error": "down"},
                {"id": "h3", "worker_up": False, "error": "down"},
                {"id": "h4", "worker_up": True, "error": None},
                {"id": "srv-carol", "worker_up": True, "error": None},
            ],
        })
        c_alice = [c["id"] for c in W.via_candidates("h1", fallback_peers=True, who=self.alice)]
        self.assertNotIn("srv-carol", c_alice)
        self.assertNotIn("h4", c_alice)
        self.assertEqual(set(c_alice), {"h1", "h2", "h3"})

        c_boss = [c["id"] for c in W.via_candidates("h1", fallback_peers=True, who=self.boss)]
        self.assertNotIn("srv-carol", c_boss)
        self.assertEqual(set(c_boss), {"h1", "h2", "h3", "h4"})

        # _run_remote 对普通用户 ALICE 在其有权机全 255 时直接 502，绝不触碰 srv-carol 或 h4
        touched = []
        with self.assertRaises(QCTL.QueueError) as qe_fb:
            QCTL._run_remote(
                "h1", wh, "queue_ls", {"items": []},
                ssh_fn=lambda cand, cmd, stdin="": touched.append(cand["id"]) or (255, "down"),
                who=self.alice,
            )
        self.assertEqual(qe_fb.exception.code, 502)
        self.assertNotIn("srv-carol", touched)
        self.assertNotIn("h4", touched)

        # 7b. 公共独立主机配置 {user_lower} / {disk_dir} 位于 data_root 之外时，pure / _check_standalone_root / _REMOTE_NEW 均一致放行
        team_dir = self.d / "ext_team" / "alice" / "projects" / "pa"
        team_dir.mkdir(parents=True)
        solo_dr = str(self.d / "solo_work")
        tmpl_lower = f"{self.d / 'ext_team'}/{{user_lower}}"
        tmpl_disk = f"{self.d / 'ext_team'}/{{disk_dir}}"
        self.assertTrue(WP.standalone_root_inside(str(team_dir), solo_dr, user_root_prefix=tmpl_lower, resolve=False))
        self.assertTrue(WP.standalone_root_inside(str(team_dir), solo_dr, user_root_prefix=tmpl_lower, resolve=True))
        self.assertTrue(WP.standalone_root_inside(str(team_dir), solo_dr, user_root_prefix=tmpl_disk, resolve=True))

        in_dr_root = f"{solo_dr}/team/alice/projects/pa/sub"
        in_dr_tmpl = f"{solo_dr}/team/{{user_lower}}"
        self.assertEqual(WP.standalone_project_root(in_dr_root, solo_dr, user_root_prefix=in_dr_tmpl), f"{solo_dr}/team/alice/projects/pa")

        h_sa = CF.host_defaults({
            "id": "pub-lower", "ssh": "u@203.0.113.20", "standalone": True,
            "platform_kind": "none", "share": "pool", "data_root": solo_dr,
            "user_root_prefix": tmpl_lower,
        })
        self.assertIsNone(W._check_standalone_root(h_sa, str(team_dir)))

        # 真实运行唯一实现 link.build_ssh_ops_invocation + worker.ops 验证 USER_PREFIX_PLACEHOLDERS 与 resolve=True 放行
        from labmon import link as LK
        cmd_new, stdin_new = LK.build_ssh_ops_invocation(
            {"id": "pub-lower", "python": sys.executable, "worker_home": ""},
            "queue_new",
            {
                "root": str(team_dir), "jobs": "q1.txt", "jobs_text": "", "env_text": "QUEUE_STATE=.s\nQUEUE_LOGS=.l\n",
                "data_root": solo_dr, "user_root_prefix": tmpl_lower,
                "user_fence": str(self.d / "ext_team" / "alice"), "user_fence_child": False,
            },
        )
        proc = subprocess.run(["bash", "-c", cmd_new], input=stdin_new, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertTrue(json.loads(proc.stdout.strip())["ok"])
        self.assertTrue((team_dir / "q1.txt").is_file())

    def test_person_storage_user_match_and_security(self):
        """#549：个人共享盘投影兼顾账号名匹配、双目录合并、防撞名越权，以及 users.view / view_disk / api.my_disk 真实上游集成。"""
        from labmon import api as API
        from labmon import disk as DK
        from labmon.config import GIB

        t0 = 1_780_000_000.0
        # 绑定 fleet_person 的账号与未绑人纯池账号（模拟真实账号库），Bob 作为组内服务器持有人进入 disk.names
        add_account("boss", "admin", "boss", person="Boss", t=t0)
        add_account("alicedev", "user", "boss", person="AliceP", t=t0)
        add_account("realdave", "user", "boss", person="Dave", t=t0)
        for uname in ("poolcarol", "dave", "bob", "erin", "nouser"):
            add_account(uname, "user", "boss", person=f"tmp_{uname}", t=t0)
        udata = U._read()
        for uname in ("poolcarol", "dave", "bob", "erin", "nouser"):
            udata["users"][uname]["fleet_person"] = None
        ST.save_json(U.path(), udata)

        # 用真实 disk.absorb + disk.update 构造共享盘视图（非手写简化 mock）
        ix = {
            "t": int(t0), "listed": int(t0), "host": "h1", "root": "/root/data1",
            "df": {"total": 1000 * GIB, "used": 400 * GIB, "free": 600 * GIB, "t": int(t0)},
            "units": {
                "/root/data1/poolcarol/exp1": {"t": int(t0), "b": 40 * GIB, "n": 120, "m": int(t0) - 3600, "age": [0, 0, 0, 5 * GIB]},
                "/root/data1/AliceP/proj1": {"t": int(t0), "b": 30 * GIB, "n": 80, "m": int(t0) - 7200, "age": [0, 0, 0, 2 * GIB]},
                "/root/data1/alicedev/proj2": {"t": int(t0), "b": 25 * GIB, "n": 50, "m": int(t0) - 1800, "age": [0, 0, 0, 3 * GIB]},
                "/root/data1/Bob/secret": {"t": int(t0), "b": 90 * GIB, "n": 300, "m": int(t0) - 600, "age": [0, 0, 0, 0]},
                "/root/data1/dave/private": {"t": int(t0), "b": 50 * GIB, "n": 90, "m": int(t0) - 600, "age": [0, 0, 0, 0]},
                "/root/data1/erin/shared": {"t": int(t0), "b": 20 * GIB, "n": 10, "m": int(t0) - 600, "age": [0, 0, 0, 0]},
                "/root/data1/datasets": {"t": int(t0), "b": 100 * GIB, "n": 1000, "m": int(t0) - 86400, "age": [0, 0, 0, 0]},
            },
        }
        DK.set_owner("datasets", DK.PUBLIC)
        DK.set_limit("poolcarol", 30)   # 触发 over:poolcarol
        DK.absorb(f"{int(t0)}\n{json.dumps(ix)}", t0)
        dk_view, _ = DK.update([], t=t0, cfg={"servers": [{"holder": "Bob"}]})
        self.assertIsNotNone(dk_view)
        snap = {"generated": t0, "lan": {"ok": True}, "hosts": [], "projects": [], "disk": dk_view}

        # 1. fleet_person=None 但账号名 poolcarol 命中本人目录：users.view / users.view_disk / api.my_disk 一致返回
        carol_id = U.Ident("poolcarol", "user", frozenset({"read"}), "session", "k")
        v_full = U.view(carol_id, snap, U.Access(set(), set(), set()), lite=False)
        v_det = U.view_disk(carol_id, snap, U.Access(set(), set(), set()), lite=False)
        res_cli = API.my_disk(carol_id, snap)
        for dv in (v_full["disk"], v_det, res_cli["data"]):
            self.assertEqual(dv["person"], "poolcarol")
            self.assertEqual(len(dv["owners"]), 1)
            self.assertEqual(dv["owners"][0]["name"], "poolcarol")
            self.assertEqual(dv["owners"][0]["b"], 40 * GIB)
            self.assertTrue(any(a["key"] == "over:poolcarol" for a in dv["alerts"]))
            self.assertNotIn("names", dv)
            self.assertNotIn("owners_set", dv)
        self.assertIn("本人（poolcarol）在共享盘上", res_cli["out"])
        self.assertIn("poolcarol/exp1", res_cli["out"])
        self.assertNotIn("尚未关联组内人员", res_cli["out"])
        self.assertNotIn("Bob", res_cli["out"])

        # 2. fleet_person 与账号名不同时（AliceP + alicedev）：合并为单条汇总，兼容 owners[0]
        alice_id = U.Ident("alicedev", "user", frozenset({"read"}), "session", "k")
        ad = U.view_disk(alice_id, snap, U.Access(set(), set(), set()), lite=False)
        self.assertEqual(len(ad["owners"]), 1)
        self.assertEqual(ad["owners"][0]["name"], "AliceP")
        self.assertEqual(ad["owners"][0]["dirs"], ["AliceP", "alicedev"])
        self.assertEqual(ad["owners"][0]["b"], 55 * GIB)
        self.assertEqual(ad["owners"][0]["n"], 130)
        self.assertEqual(len(ad["owners"][0]["units"]), 2)

        # 3. 安全边界 A：账号 bob（未绑人）不得通过账号名越权看到已登记人员 Bob 的目录
        bob_id = U.Ident("bob", "user", frozenset({"read"}), "session", "k")
        bd = U.view_disk(bob_id, snap, U.Access(set(), set(), set()), lite=False)
        self.assertEqual(bd["owners"], [])
        b_cli = API.my_disk(bob_id, snap)
        self.assertEqual(b_cli["data"]["owners"], [])
        self.assertNotIn("Bob/secret", b_cli["out"])

        # 4. 安全边界 B：账号 dave（未绑人）与账号 realdave 的 fleet_person="Dave" 撞名（即便未进 snap.disk.names），严格拦截
        dave_id = U.Ident("dave", "user", frozenset({"read"}), "session", "k")
        dd = U.view_disk(dave_id, snap, U.Access(set(), set(), set()), lite=False)
        self.assertEqual(dd["owners"], [])
        d_cli = API.my_disk(dave_id, snap)
        self.assertEqual(d_cli["data"]["owners"], [])

        # 5. 安全边界 C：快照刷新前管理员已将 erin 目录在 owners.json 显式改归给 Bob 或公共，严格拦截
        DK.set_owner("erin", "Bob")
        erin_id = U.Ident("erin", "user", frozenset({"read"}), "session", "k")
        ed = U.view_disk(erin_id, snap, U.Access(set(), set(), set()), lite=False)
        self.assertEqual(ed["owners"], [])
        DK.set_owner("erin", DK.PUBLIC)
        ed2 = U.view_disk(erin_id, snap, U.Access(set(), set(), set()), lite=False)
        self.assertEqual(ed2["owners"], [])

        # 6. 无目录且未绑人的用户：CLI 明确提示无匹配目录
        no_id = U.Ident("nouser", "user", frozenset({"read"}), "session", "k")
        n_cli = API.my_disk(no_id, snap)
        self.assertEqual(n_cli["data"]["owners"], [])
        self.assertIn("暂无与账号 nouser 匹配的目录", n_cli["out"])


if __name__ == "__main__":
    unittest.main()

"""出站 HTTPS Agent 主机接入通道测试（#402）：配置与权限模型、安全隔离、协议端到端闭环、混合多主机与资源上限。"""
from __future__ import annotations

import json
import os
import shutil
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from labmon import agent as AG
from labmon import api as A
from labmon import collect as C
from labmon import config as CF
from labmon import exthost as EH
from labmon import labmon_agent as LA
from labmon import lease as LS
from labmon import overview as O
from labmon import projects as PJ
from labmon import queuectl as QCTL
from labmon import serve as SV
from labmon import state as ST
from labmon import users as U
from labmon import workerctl as W
from labmon.worker.core import Worker
from tests import fixtures


def _isolated(case: unittest.TestCase) -> tuple[Path, Path]:
    """为单个用例创建独立临时状态目录与 hosts.toml，并隔离环境变量。"""
    tmp = fixtures.mkdtemp(case, prefix="labmon-agent-test-", procs=True)
    state = tmp / "state"
    state.mkdir(parents=True, exist_ok=True)
    hosts = tmp / "hosts.toml"
    hosts.write_text("", encoding="utf-8")
    env = mock.patch.dict(os.environ, {
        **fixtures.parent_guard_env(),
        "LABMON_STATE": str(state),
        "LABMON_HOSTS": str(hosts),
        "LABMON_NO_NOTIFY": "1",
        "LABMON_NO_KEYCHAIN": "1",
        "LABMON_LAN": "on",
    })
    env.start()
    case.addCleanup(env.stop)
    return tmp, hosts


class AgentConfigAndPermTest(unittest.TestCase):
    """配置字段、公共固定服务器 vs 私人个人机双形态权限隔离与 lease 仲裁排除。"""

    def setUp(self):
        self.tmp, self.hosts = _isolated(self)
        fixtures.add_account("boss", "admin", "cli", person="BOSS")
        fixtures.add_account("alice", "user", "boss", person="ALICE")
        fixtures.add_account("bob", "user", "boss", person="BOB")
        fixtures.add_account("carol", "user", "boss", person="CAROL")
        self.admin = U.Ident("boss", "admin", frozenset(U.SCOPES), "session", "k1")
        self.alice = U.Ident("alice", "user", frozenset({"read", "project"}), "session", "k2")
        self.bob = U.Ident("bob", "user", frozenset({"read", "project"}), "session", "k3")
        self.carol = U.Ident("carol", "user", frozenset({"read", "project"}), "session", "k4")

    def test_transport_defaults_and_validation(self):
        self.assertEqual(CF.host_transport({"id": "h1"}), "ssh")
        self.assertFalse(CF.is_agent({"id": "h1"}))
        self.assertEqual(CF.host_transport({"id": "h2", "transport": "agent"}), "agent")
        self.assertTrue(CF.is_agent({"id": "h2", "transport": "agent"}))
        self.assertTrue(CF.is_standalone({"id": "h2", "transport": "agent"}))
        self.assertTrue(CF.share_host({"id": "h2", "transport": "agent"}))
        self.assertFalse(CF.share_host({"id": "local", "ssh": ""}))
        with self.assertRaises(CF.ConfigError):
            CF.host_transport({"id": "bad", "transport": "grpc"})

    def test_public_fixed_server_vs_private_personal_agent(self):
        # 1. 公共固定服务器（管理员接入，owner 为空，users 授权给 alice、bob）
        pub_res = EH.add_external({
            "id": "lab-gpu-01",
            "label": "实验室固定机-1",
            "transport": "agent",
            "platform_kind": "none",
            "owner": "",
            "users": ["alice", "bob"],
            "cpu_quota": 12,
            "mem_quota_gb": 48,
            "vram_quota_gb": 20,
        }, self.admin)
        self.assertEqual(pub_res["host"]["transport"], "agent")
        self.assertTrue(pub_res["agent_token"].startswith(AG.TOKEN_PREFIX))
        self.assertIsNone(pub_res["pubkey"])
        self.assertTrue(U.may_host(self.alice, "lab-gpu-01"))
        self.assertTrue(U.may_host(self.bob, "lab-gpu-01"))
        self.assertFalse(U.may_host(self.carol, "lab-gpu-01"))

        # 管理员可在「人员」里经 set_host_users 额外把公共 Agent 固定机开给 carol
        msg = CF.set_host_users("carol", ["lab-gpu-01"], "boss")
        self.assertIn("lab-gpu-01", msg)
        self.assertTrue(U.may_host(self.carol, "lab-gpu-01"))

        # 项目可用算力范围（compute_scope）原生包含公共固定 Agent 机
        PJ.put_config("proj-a", 'id = "proj-a"\ntitle = "A"\n', {}, None, owner="alice")
        sc = PJ.compute_scope("proj-a", who=self.alice)
        self.assertIn("lab-gpu-01", sc["static_hosts"])

        # 2. 私人个人机（普通用户 alice 自助接入，免 SSH，严格私有）
        priv_res = EH.add_external({
            "id": "alice-mac",
            "label": "Alice 的 MacBook",
            "transport": "agent",
            "platform_kind": "none",
            "cpu_quota": 6,
            "mem_quota_gb": 16,
        }, self.alice)
        self.assertEqual(priv_res["host"]["owner"], "alice")
        self.assertEqual(priv_res["host"]["users"], ["alice"])
        self.assertTrue(U.may_host(self.alice, "alice-mac"))
        self.assertFalse(U.may_host(self.bob, "alice-mac"))
        with self.assertRaises(U.Denied) as ctx:
            EH.edit_external("alice-mac", {"label": "偷改"}, self.bob)
        self.assertEqual(ctx.exception.code, 403)

        # lease.homes() 排除所有 Agent 主机，不参与共享盘 SSH 租约仲裁
        self.assertEqual(LS.homes(), {})

        # 3. agent_tokens.json 仅存 SHA-256 哈希，0600 权限，绝不含明文
        tp = AG.token_path()
        self.assertTrue(tp.is_file())
        mode = stat.S_IMODE(tp.stat().st_mode)
        self.assertEqual(mode, 0o600)
        raw_txt = tp.read_text(encoding="utf-8")
        self.assertNotIn(pub_res["agent_token"], raw_txt)
        self.assertNotIn(priv_res["agent_token"], raw_txt)

        # 4. 删机立即吊销令牌
        rm_res = EH.remove_external("alice-mac", self.alice)
        self.assertTrue(rm_res["token_removed"])
        with self.assertRaises(U.Denied) as ctx2:
            AG.auth({"Authorization": f"Bearer {priv_res['agent_token']}"})
        self.assertEqual(ctx2.exception.code, 401)

    def test_worker_mem_and_vram_quota_cap(self):
        """主机软上限 mem_quota_gb / vram_quota_gb 经唯一 sched.py 生效于 mem_room 与 snapshot。"""
        wh = self.tmp / "wh"
        wm = fixtures.worker_module(wh)
        w = wm.Worker("pc1", str(wh), standalone=True)
        Path(w.p.sched).parent.mkdir(parents=True, exist_ok=True)
        Path(w.p.sched).write_text(json.dumps({
            "standalone": True,
            "cpu_quota": 4,
            "mem_quota_gb": 12.0,
            "vram_quota_gb": 8.0,
        }), encoding="utf-8")
        w.info = {
            "os": "linux", "nproc": 16,
            "mem": {"limit": 64.0, "used": 8.0, "anon": 4.0},
            "gpus": [{"i": 0, "uuid": "GPU-0", "name": "RTX 4090", "total": 24576.0, "used": 1024.0, "free": 23552.0, "util": 0}],
        }
        pol = w.policy()
        self.assertEqual(pol.get("mem_quota_gb"), 12.0)
        self.assertEqual(pol.get("vram_quota_gb"), 8.0)
        self.assertLessEqual(w.mem_room(), 12.0)
        snap = w.snapshot({"tags": {}})
        self.assertAlmostEqual(snap["cards"][0]["free"], 8.0 * 1024.0, places=1)
        # P2 回归：sim_snapshot 推演快照同样保留 vram_quota_gb 上限，不恢复成 24 GiB
        sim = wm.sim_snapshot(snap, cut=None)
        self.assertAlmostEqual(sim["cards"][0]["free"], 8.0 * 1024.0, places=1)
        self.assertLessEqual(sim["cards"][0]["total"], 8.0 * 1024.0 + 0.1)
        # 二次 sim_snapshot 幂等
        sim2 = wm.sim_snapshot(sim, cut=None)
        self.assertAlmostEqual(sim2["cards"][0]["free"], 8.0 * 1024.0, places=1)

        # P2 回归：64 GiB 物理机配 mem_quota_gb=8.0 时，不应被整机 8 GiB margin 吃光导致 1 GiB 任务放不下
        Path(w.p.sched).write_text(json.dumps({
            "standalone": True, "cpu_quota": 4, "mem_quota_gb": 8.0, "vram_quota_gb": 8.0,
        }), encoding="utf-8")
        w.policy()
        snap_small = w.snapshot({"tags": {}})
        self.assertAlmostEqual(snap_small["room"] - snap_small["margin"], 7.0, places=1)
        req_1g = {
            "key": "q1", "kind": "queue", "project": "p1", "name": "j1", "allowed": None,
            "ngpu": 0, "vram": 0.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值",
            "cpus": 1, "excl": None, "tag": None, "hold": False, "cards": 0.0, "dur": 10.0,
        }
        cs_ok, why_ok, _ = wm.place(req_1g, snap_small, time.time())
        self.assertIsNotNone(cs_ok, f"8 GiB 配额下 1 GiB 任务应放行，实际拒绝：{why_ok}")
        # 物理内存真紧缺时（64 GiB 物理机 anon=54 → 物理净可用 64-54-8=2 GiB），仍严守物理安全线
        w.info["mem"] = {"limit": 64.0, "used": 56.0, "anon": 54.0}
        snap_tight = w.snapshot({"tags": {}})
        self.assertAlmostEqual(snap_tight["room"] - snap_tight["margin"], 2.0, places=1)

        # P1 回归：24 GiB 物理卡配 vram_quota_gb=8，显式声明 vram=12 时，真实 place 与推演快照均判 nofit_vram（res=False，不成屏障）
        w.info["mem"] = {"limit": 64.0, "used": 8.0, "anon": 4.0}
        snap_vq = w.snapshot({"tags": {}})
        req_12g = {
            "key": "q_big", "kind": "queue", "project": "p1", "name": "big_vram", "allowed": None,
            "ngpu": 1, "vram": 12.0, "src": "提示值", "ram": 1.0, "ram_src": "提示值",
            "cpus": 1, "excl": None, "tag": None, "hold": False, "cards": 1.0, "dur": 10.0,
        }
        cs_real, why_real, res_real = wm.place(req_12g, snap_vq, time.time())
        self.assertIsNone(cs_real)
        self.assertFalse(res_real, f"超过 vram_quota_gb 的请求不应成屏障：{why_real}")
        self.assertIn("8", why_real)
        sim_vq = wm.sim_snapshot(snap_vq, cut=None)
        cs_sim, why_sim, res_sim = wm.place(req_12g, sim_vq, time.time())
        self.assertIsNone(cs_sim)
        self.assertFalse(res_sim)
        self.assertIn("放不下", why_sim)

    def test_check_standalone_root_treats_agent_as_remote(self):
        """P1 回归：Agent 主机默认 data_root 含 ~ 时按远端主机处理，不按看板本机 HOME 误拒目标机路径。"""
        h = CF.host_defaults({
            "id": "mac-agent",
            "transport": "agent",
            "data_root": "~/.local/share/labmon/work",
        })
        err = W._check_standalone_root(h, "/Users/remote_alice/.local/share/labmon/work/projects/demo")
        self.assertIsNone(err)


class AgentSecurityAndProtocolE2ETest(unittest.TestCase):
    """临时看板 + 真实 LabmonAgent 端到端闭环：鉴权隔离、白名单防注入、长轮询控制、队列/日志/同步。"""

    def setUp(self):
        self.tmp, self.hosts = _isolated(self)
        self.srv = fixtures.board(self, scopes=("admin", "project", "read"))
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.admin_tok = os.environ["LABMON_TOKEN"]
        self.work_dir = self.tmp / "agent_work"
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.wh_dir = self.work_dir / "labmon"

        # 添加一台 Agent 主机并取一次性令牌
        code, res = self._req("POST", "/api/hosts/external", {
            "id": "ag-node",
            "label": "Agent 节点",
            "transport": "agent",
            "platform_kind": "none",
            "data_root": str(self.work_dir),
            "cpu_quota": 4,
            "mem_quota_gb": 16,
        }, token=self.admin_tok)
        self.assertEqual(code, 201, res)
        self.agent_tok = res["agent_token"]
        self.assertTrue(self.agent_tok.startswith(AG.TOKEN_PREFIX))

        # 登记测试项目 proj-a
        code, res = self._req("PUT", "/api/project/proj-a/config", {
            "text": 'id = "proj-a"\ntitle = "测试项目"\n',
            "files": {},
        }, token=self.admin_tok)
        self.assertEqual(code, 200, res)

        self.agent = LA.LabmonAgent(
            [self.url], "ag-node", self.agent_tok,
            data_root=str(self.work_dir), worker_home=str(self.wh_dir), interval=5, poll_timeout=1,
        )
        self._poll_thread = None

    def tearDown(self):
        self.agent.stop()
        if self._poll_thread is not None:
            self._poll_thread.join(timeout=3)

    def _req(self, method: str, path: str, body=None, *, token: str):
        import urllib.error
        import urllib.request
        headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.url + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                raw = r.read().decode("utf-8", "replace")
                return r.status, (json.loads(raw) if raw.strip().startswith(("{", "[")) else raw)
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace") if e.fp else ""
            try:
                return e.code, json.loads(raw)
            except ValueError:
                return e.code, raw

    def _start_poll(self):
        self._poll_thread = threading.Thread(target=self.agent._poll_loop, daemon=True)
        self._poll_thread.start()
        # 等待长轮询挂起就绪
        for _ in range(30):
            if AG.is_online("ag-node"):
                return
            time.sleep(0.05)

    def test_token_isolation_and_standby_gate(self):
        # Agent 令牌绝不能访问普通看板接口
        code, _ = self._req("GET", "/api/me", token=self.agent_tok)
        self.assertEqual(code, 401)
        code, _ = self._req("GET", "/api/hosts", token=self.agent_tok)
        self.assertEqual(code, 401)

        # 管理员令牌也不能直接伪装成 Agent 调 sync/poll/ack
        code, _ = self._req("POST", "/api/agent/sync", {"clock": int(time.time())}, token=self.admin_tok)
        self.assertEqual(code, 401)
        code, _ = self._req("GET", "/api/agent/poll?timeout=1", token=self.admin_tok)
        self.assertEqual(code, 401)

        # 下载客户端脚本 /api/client/agent.py 正常（需用户 read 令牌）
        code, body = self._req("GET", "/api/client/agent.py", token=self.admin_tok)
        self.assertEqual(code, 200)
        self.assertIn("ALLOWED_OPS", body)

        # 备用看板对所有 /api/agent/* 返回 409 standby
        LS.set_marker(False, "test standby")
        try:
            code, res = self._req("POST", "/api/agent/sync", {"clock": int(time.time())}, token=self.agent_tok)
            self.assertEqual(code, 409)
            self.assertTrue(res.get("standby"))
            code, res = self._req("GET", "/api/agent/poll?timeout=1", token=self.agent_tok)
            self.assertEqual(code, 409)
            self.assertTrue(res.get("standby"))
        finally:
            LS.set_marker(True, "restore primary")

        # 轮换 Agent 令牌后旧令牌立即失效
        code, rot = self._req("POST", "/api/hosts/external/ag-node/token", {"rotate": True}, token=self.admin_tok)
        self.assertEqual(code, 200)
        self.assertTrue(rot["rotated"])
        new_tok = rot["agent_token"]
        self.assertNotEqual(new_tok, self.agent_tok)
        code, _ = self._req("POST", "/api/agent/sync", {"clock": int(time.time())}, token=self.agent_tok)
        self.assertEqual(code, 401)
        code, _ = self._req("POST", "/api/agent/sync", {"clock": int(time.time())}, token=new_tok)
        self.assertEqual(code, 200)

    def test_whitelist_rejects_shell_and_traversal(self):
        # 服务端拒绝非白名单 op
        with self.assertRaises(ValueError):
            AG.dispatch("ag-node", "exec_shell", {"cmd": "id"})
        # 客户端同样硬拒绝非白名单 op、非法 worker 子命令、日志路径穿越
        r1 = self.agent.execute_op("shell", {"cmd": "id"})
        self.assertFalse(r1["ok"])
        r2 = self.agent.execute_op("worker_cmd", {"sub": "run", "args": []})
        self.assertFalse(r2["ok"])
        r3 = self.agent.execute_op("job_log", {"root": str(self.work_dir), "jobs": "q.txt", "job": "../etc/passwd"})
        self.assertFalse(r3["ok"])

    def test_e2e_sync_overview_control_queue_and_log(self):
        now = time.time()
        hdir = self.wh_dir / "hosts" / "ag-node"
        hdir.mkdir(parents=True, exist_ok=True)
        proj_root = self.work_dir / "projects" / "proj-a" / "queues"
        proj_root.mkdir(parents=True, exist_ok=True)
        q_file = proj_root / "gpu.txt"
        q_file.write_text("exp1 | echo hi\n", encoding="utf-8")
        log_dir = proj_root / "results" / "_logs"
        log_dir.mkdir(parents=True, exist_ok=True)
        (log_dir / "exp1.log").write_text("line1\nPROGRESS 3/10\nline3\n", encoding="utf-8")

        st_doc = {
            "t": round(now), "pid": 12345,
            "info": {
                "os": "linux", "nproc": 8, "cpu_quota": 4.0, "cpu_used": 1.2, "started": round(now - 3600),
                "mem": {"used": 4.0, "limit": 16.0, "anon": 2.5},
                "gpus": [{"i": 0, "uuid": "GPU-AG-0", "name": "RTX 4090", "used": 1000, "total": 24576, "free": 23576, "util": 12}],
            },
            "queues": [{"root": str(proj_root), "jobs": "gpu.txt", "project": "proj-a", "stop": "boundary", "gpus": None, "added_t": round(now - 10), "empty": False, "sleeping": False}],
            "running": [], "external": [], "waiting": [], "overrides": [], "voided": [],
            "share": {"use": {"proj-a": 0.5}, "run": [], "weight": {"proj-a": 1}, "wait_cap_min": 30, "half_life_h": 24},
            "plan": {"lanes": []},
        }
        (hdir / "status.json").write_text(json.dumps(st_doc, ensure_ascii=False), encoding="utf-8")
        (hdir / "events.jsonl").write_text(json.dumps({"t": round(now), "kind": "start", "msg": "worker up"}) + "\n", encoding="utf-8")
        (hdir / "usage.jsonl").write_text(json.dumps({"t0": round(now - 60), "t1": round(now - 10), "name": "exp0", "project": "proj-a", "root": str(proj_root), "queue": "gpu.txt", "gpus": ["GPU-AG-0"], "rc": "0", "wait": 1.0}) + "\n", encoding="utf-8")
        (hdir / "worker.log").write_text("worker started\n", encoding="utf-8")

        # 启动长轮询线程 + 首次同步（跳过打包以防临时测试仓库无 git 依赖）
        with mock.patch.object(AG, "_bundle_sha", return_value=None):
            ok, code = self.agent.sync_once()
            self.assertTrue(ok and code == 200)
            self._start_poll()

            # 1. overview.collect 无需 SSH、离网照常采集并生成 sched.json 等 put 下发
            snap = O.collect([], use_ssh=False)
            self.assertIsNotNone(snap)
            he = next(x for x in snap["hosts"] if x["id"] == "ag-node")
            self.assertEqual(he["transport"], "agent")
            self.assertTrue(he["worker_up"])
            self.assertFalse(he["lan_off"])
            self.assertIsNone(he["error"])

            # 再次 sync 将 sched.json / eta.json / returned.json 落盘到 Agent 本地
            ok, _ = self.agent.sync_once()
            self.assertTrue(ok)
            self.assertTrue((hdir / "sched.json").is_file())
            sched_written = json.loads((hdir / "sched.json").read_text(encoding="utf-8"))
            self.assertEqual(sched_written.get("cpu_quota"), 4)
            self.assertEqual(sched_written.get("mem_quota_gb"), 16)

            # 2. 经长轮询实时测试连通（exthost.test_external）
            code, tr = self._req("POST", "/api/hosts/external/ag-node/test", {}, token=self.admin_tok)
            self.assertEqual(code, 200, tr)
            self.assertTrue(tr["ok"], tr)
            self.assertIn("连通正常", tr["msg"])

            # 3. 经长轮询执行 project_init
            rc, out = W.project_init("ag-node", "proj-b")
            self.assertEqual(rc, 0, out)
            self.assertTrue((self.work_dir / "projects" / "proj-b" / "queues").is_dir())

            # 4. 受控队列 API（ls / add / par / rm / kill / job_log）全部经 Agent 白名单通道闭环
            code, ls_r = self._req("GET", "/api/queue/ls?project=proj-a&host=ag-node&jobs=gpu.txt", token=self.admin_tok)
            self.assertEqual(code, 200, ls_r)
            self.assertEqual(ls_r["queues"][0]["rows"][0]["name"], "exp1")

            code, add_r = self._req("POST", "/api/queue/add", {
                "project": "proj-a", "host": "ag-node", "jobs": "gpu.txt",
                "lines": ["exp2 | echo step2 # after=exp1"],
            }, token=self.admin_tok)
            self.assertEqual(code, 200, add_r)
            self.assertEqual(add_r["added"], ["exp2"])

            # 成环依赖必须被 Agent 本地锁内拒绝
            code, bad_r = self._req("POST", "/api/queue/add", {
                "project": "proj-a", "host": "ag-node", "jobs": "gpu.txt",
                "lines": ["exp3 | echo loop # after=exp3"],
            }, token=self.admin_tok)
            self.assertEqual(code, 400, bad_r)

            code, par_r = self._req("POST", "/api/queue/par", {
                "project": "proj-a", "host": "ag-node", "jobs": "gpu.txt", "par": 2,
            }, token=self.admin_tok)
            self.assertEqual(code, 200, par_r)
            self.assertEqual(par_r["par"], 2)

            code, rm_r = self._req("POST", "/api/queue/rm", {
                "project": "proj-a", "host": "ag-node", "jobs": "gpu.txt", "names": ["exp2"],
            }, token=self.admin_tok)
            self.assertEqual(code, 200, rm_r)
            self.assertEqual(rm_r["removed"], ["exp2"])

            # 读取受限任务日志尾部
            code, log_r = self._req("GET", "/api/queue/log?project=proj-a&host=ag-node&jobs=gpu.txt&job=exp1&lines=2", token=self.admin_tok)
            self.assertEqual(code, 200, log_r)
            self.assertEqual(log_r["lines"], ["PROGRESS 3/10", "line3"])

            # reset_hist 经 Agent 写 hist_reset.json
            rs = W.reset_hist([CF.host_defaults({"id": "ag-node", "transport": "agent", "worker_home": str(self.wh_dir)})], "proj-a", tag="train")
            self.assertEqual(rs[0]["rc"], 0, rs)
            self.assertTrue((self.wh_dir / "hist_reset.json").is_file())

            # check_project_idle 经 project_worker_state 实时核验（此时无队列登记文件时应放行，有登记时阻断）
            qdir = hdir / "queues"
            qdir.mkdir(parents=True, exist_ok=True)
            (qdir / "q1.json").write_text(json.dumps({"project": "proj-a", "root": str(proj_root), "jobs": "gpu.txt"}), encoding="utf-8")
            with self.assertRaises(CF.ConfigError) as ctx:
                O.check_project_idle("proj-a", {"regs": []}, {"hosts": [{"id": "ag-node", "transport": "agent", "worker_home": str(self.wh_dir)}]}, {}, snap)
            self.assertIn("队列登记", str(ctx.exception))

            # 5. collect.collect 复用 Agent 探针数据产出项目快照（离网也不误过滤在线 Agent 机）
            probe_stub = {
                "t": now, "host": "ag-node", "errors": [],
                "gpu": [{"index": 0, "name": "RTX 4090", "util": 12.0, "mem_used": 1000.0, "mem_total": 24576.0, "temp": 45.0, "power": 50.0, "power_limit": 450.0}],
                "gpu_procs": [], "cgroup": {}, "loadavg": [0.5, 0.4, 0.3], "mounts": {}, "checks": [],
                "queues": {
                    f"queues/gpu.txt": {
                        "_key": f"{proj_root}|gpu.txt",
                        "jobs": [{"name": "exp1", "est_min": 10.0, "cmd": "echo hi"}],
                        "marks": {}, "state_dir": str(proj_root / "results/_queue"),
                        "logs_dir": str(log_dir), "worker": {"wait": None, "par": 2, "dur": {}, "plan": {}},
                        "lock_pid": None, "lock_alive": False, "paused": None, "activity": now,
                        "current": [], "log_tail": [],
                    }
                },
            }
            with mock.patch.object(self.agent, "_run_probe_spec", return_value=probe_stub):
                self.agent._probe_spec = {"host": "ag-node", "queues": [{"id": "queues/gpu.txt", "root": str(proj_root), "jobs": "gpu.txt"}]}
                ok, _ = self.agent.sync_once()
                self.assertTrue(ok)
                psnap = C.collect(PJ.load_cfg("proj-a"), PJ.out_dir("proj-a"), use_ssh=False)
                self.assertTrue(any(h["id"] == "ag-node" and h["ok"] for h in psnap["hosts"]))
                self.assertTrue(any(j["id"] == "exp1" for j in psnap["jobs"]))

    def test_token_rotate_bundle_update_worker_ops_and_offline(self):
        """验证令牌轮换吊销旧令牌、worker bundle 热更新、workerctl 控制指令以及掉线超时判定。"""
        # 1. 拉取 worker bundle 并校验写入客户端本地代码目录
        ok, _ = self.agent.sync_once()
        self.assertTrue(ok)
        self.assertTrue((self.wh_dir / "labmon_worker.py").is_file())
        self.assertTrue((self.wh_dir / "worker" / "core.py").is_file())
        self.assertTrue((self.wh_dir / "probe.py").is_file())

        # 2. 启动后台 poll 线程，验证 workerctl 各类控制指令走白名单闭环
        self._poll_thread = threading.Thread(target=self.agent._poll_loop, daemon=True)
        self._poll_thread.start()
        time.sleep(0.15)

        hcfg = next(h for h in CF.user_hosts() if h["id"] == "ag-node")
        # 写 override（临时指令）与清空 override
        res_ov = W.override_each("add", "pause", "proj-a", ["ag-node"], by="boss")
        self.assertEqual(len(res_ov), 1)
        self.assertEqual(res_ov[0]["rc"], 0, res_ov)
        ovr_file = self.wh_dir / "hosts" / "ag-node" / "overrides.json"
        self.assertTrue(ovr_file.is_file())
        self.assertTrue(any(o.get("kind") == "pause" and o.get("target") == "proj-a" for o in json.loads(ovr_file.read_text(encoding="utf-8"))))

        ok_clr, msg_clr = W.clear_overrides("ag-node", target=hcfg)
        self.assertTrue(ok_clr, msg_clr)
        self.assertFalse(ovr_file.exists())

        # 重置历史峰值水印（确认写入 hist_reset.json 且返回 rc=0）
        res_rst = W.reset_hist([hcfg], "proj-a", name="exp1")
        self.assertEqual(len(res_rst), 1)
        self.assertEqual(res_rst[0]["rc"], 0, res_rst)
        self.assertTrue((self.wh_dir / "hist_reset.json").is_file() or (self.wh_dir / "hosts" / "ag-node" / "hist_reset.json").is_file())

        # 3. 轮换令牌：只读查不返明文；rotate=True 后旧令牌立刻 401，新令牌有效
        c_peek, peek = self._req("POST", "/api/hosts/external/ag-node/token", {"rotate": False}, token=self.admin_tok)
        self.assertEqual(c_peek, 200, peek)
        self.assertNotIn("agent_token", peek)
        code, rot = self._req("POST", "/api/hosts/external/ag-node/token", {"rotate": True}, token=self.admin_tok)
        self.assertEqual(code, 200, rot)
        new_tok = rot["agent_token"]
        self.assertNotEqual(new_tok, self.agent_tok)
        c_old, _ = self._req("POST", "/api/agent/sync", {"status": {}}, token=self.agent_tok)
        self.assertEqual(c_old, 401)
        c_new, _ = self._req("POST", "/api/agent/sync", {"status": {}}, token=new_tok)
        self.assertEqual(c_new, 200)

        # 4. 超过离线门槛后 overview.collect 判定为心跳超时（离线）
        sf = AG._state_file("ag-node")
        st_data = json.loads(sf.read_text(encoding="utf-8"))
        st_data["last_sync"] = time.time() - (AG.AGENT_STALE_S + 30)
        sf.write_text(json.dumps(st_data), encoding="utf-8")
        snap = O.collect([], use_ssh=False)
        ag_h = next(h for h in snap["hosts"] if h["id"] == "ag-node")
        self.assertIsNotNone(ag_h.get("error"))
        self.assertIn("心跳超时", ag_h.get("error") or "")

    def test_public_agent_queue_access_control(self):
        """公共固定 Agent 机授权普通用户可操作队列与读日志，未授权用户被拒绝。"""
        fixtures.add_account("alice", "user", "boss", person="ALICE")
        fixtures.add_account("bob", "user", "boss", person="BOB")
        alice_tok = fixtures.make_token("alice", "user", ("read", "project"))
        bob_tok = fixtures.make_token("bob", "user", ("read", "project"))
        # 把 ag-node 设为公共固定机并只授权给 alice
        code, res = self._req("PUT", "/api/hosts/external/ag-node", {
            "owner": "", "users": ["alice"],
        }, token=self.admin_tok)
        self.assertEqual(code, 200, res)
        # alice 的项目，指向 ag-node 受控用户隔离目录（#423）
        proj_root = self.work_dir / "users" / "alice" / "projects" / "alice_proj"
        (proj_root / "queues").mkdir(parents=True, exist_ok=True)
        (proj_root / "queues" / "gpu.txt").write_text("a1|echo a1\n", encoding="utf-8")
        (proj_root / "results" / "_logs").mkdir(parents=True, exist_ok=True)
        (proj_root / "results" / "_logs" / "a1.log").write_text("alice log ok\n", encoding="utf-8")
        PJ.put_config("proj-alice", (
            'id = "proj-alice"\ntitle = "Alice"\n'
            '[[queues]]\nid = "queues/gpu.txt"\n'
            f'root = "{proj_root}"\njobs = "queues/gpu.txt"\n'
        ), {}, None, owner="alice")
        # 在 worker 本地登记该队列，让 ag-node 上报同步并写入看板快照，然后启动 poll
        qdir = self.wh_dir / "hosts" / "ag-node" / "queues"
        qdir.mkdir(parents=True, exist_ok=True)
        (qdir / "proj-alice__queues_gpu.txt.json").write_text(json.dumps({
            "project": "proj-alice", "root": str(proj_root), "jobs": "queues/gpu.txt",
        }), encoding="utf-8")
        ok, _ = self.agent.sync_once()
        self.assertTrue(ok)
        O.collect([], use_ssh=False)
        self._poll_thread = threading.Thread(target=self.agent._poll_loop, daemon=True)
        self._poll_thread.start()
        time.sleep(0.15)
        # alice 能经 /api/queue/log 读自己项目的日志，bob 被 403 拒绝
        c_ok, d_ok = self._req("GET", f"/api/queue/log?project=proj-alice&jobs=queues/gpu.txt&job=a1&host=ag-node&root={proj_root}", token=alice_tok)
        self.assertEqual(c_ok, 200, d_ok)
        self.assertIn("alice log ok", "\n".join(d_ok["lines"]))
        c_deny, _ = self._req("GET", f"/api/queue/log?project=proj-alice&jobs=queues/gpu.txt&job=a1&host=ag-node&root={proj_root}", token=bob_tok)
        self.assertEqual(c_deny, 403)

    def test_sync_failure_preserves_jsonl_offsets_until_200(self):
        """P1 回归：sync_once 遇到 503/断网失败时不推进 _ev_offset/_usage_offset，恢复后完整重发不丢数据。"""
        ok, _ = self.agent.sync_once()
        self.assertTrue(ok)
        hdir = self.wh_dir / "hosts" / "ag-node"
        hdir.mkdir(parents=True, exist_ok=True)
        now = int(time.time())
        (hdir / "usage.jsonl").write_text(json.dumps({"t0": now - 60, "t1": now, "name": "u1", "project": "proj-a"}) + "\n", encoding="utf-8")
        (hdir / "events.jsonl").write_text(json.dumps({"t": now, "kind": "start", "msg": "ev1"}) + "\n", encoding="utf-8")

        sent_batches = []
        orig_req = self.agent.http.request

        def fake_req(method, path, body=None, timeout=30.0):
            if path == "/api/agent/sync":
                sent_batches.append((len(body.get("usage") or []), len(body.get("events") or [])))
                if len(sent_batches) == 1:
                    return 503, {"error": "unavailable"}
            return orig_req(method, path, body=body, timeout=timeout)

        with mock.patch.object(self.agent.http, "request", side_effect=fake_req):
            ok1, c1 = self.agent.sync_once()
            self.assertFalse(ok1)
            self.assertEqual(c1, 503)
            ok2, c2 = self.agent.sync_once()
            self.assertTrue(ok2)
            self.assertEqual(c2, 200)
        # 第一次 503 发了 (1, 1)，第二次恢复 200 必须再次发送 (1, 1) 而非 (0, 0)
        self.assertEqual(sent_batches, [(1, 1), (1, 1)])

    def test_merged_probe_unique_queue_ids_across_projects(self):
        """P1 回归：同一 Agent 主机上两个项目有同名队列 id（如 train）但路径不同，合并探针不互覆盖、各项目精准回映。"""
        root_a = self.work_dir / "proj_a"
        root_b = self.work_dir / "proj_b"
        (root_a / "queues").mkdir(parents=True, exist_ok=True)
        (root_b / "queues").mkdir(parents=True, exist_ok=True)
        (root_a / "queues" / "train.txt").write_text("job_a|echo a\n", encoding="utf-8")
        (root_b / "queues" / "train.txt").write_text("job_b|echo b\n", encoding="utf-8")
        PJ.put_config("proj-m1", (
            'id = "proj-m1"\ntitle = "M1"\n'
            '[[hosts]]\nid = "ag-node"\n'
            '[[queues]]\nid = "train"\nhost = "ag-node"\n'
            f'root = "{root_a}"\njobs = "queues/train.txt"\n'
        ), {}, None, owner="boss")
        PJ.put_config("proj-m2", (
            'id = "proj-m2"\ntitle = "M2"\n'
            '[[hosts]]\nid = "ag-node"\n'
            '[[queues]]\nid = "train"\nhost = "ag-node"\n'
            f'root = "{root_b}"\njobs = "queues/train.txt"\n'
        ), {}, None, owner="boss")

        cfg_a = PJ.load_cfg("proj-m1")
        cfg_b = PJ.load_cfg("proj-m2")
        host_a = next(h for h in cfg_a["hosts"] if h["id"] == "ag-node")
        host_b = next(h for h in cfg_b["hosts"] if h["id"] == "ag-node")
        AG.register_probe_spec("ag-node", "proj-m1", C.probe_spec(cfg_a, host_a))
        AG.register_probe_spec("ag-node", "proj-m2", C.probe_spec(cfg_b, host_b))

        merged = AG._merged_probe_spec("ag-node", next(h for h in CF.active_hosts() if h["id"] == "ag-node"))
        qids = [q["id"] for q in merged["queues"]]
        self.assertEqual(len(qids), 2)
        self.assertEqual(len(set(qids)), 2)

        # 用真实的 probe.py 采集（通过 sync_once 拉取 bundle 后再跑一次同步）
        ok1, _ = self.agent.sync_once()
        self.assertTrue(ok1)
        ok2, _ = self.agent.sync_once()
        self.assertTrue(ok2)

        pa, ea = AG.probe_for_project(cfg_a, host_a)
        pb, eb = AG.probe_for_project(cfg_b, host_b)
        self.assertIsNone(ea)
        self.assertIsNone(eb)
        names_a = [j["name"] for j in pa["queues"]["train"]["jobs"]]
        names_b = [j["name"] for j in pb["queues"]["train"]["jobs"]]
        self.assertEqual(names_a, ["job_a"])
        self.assertEqual(names_b, ["job_b"])
        # 确认各项目拿到的探针 queues 只含本项目自己的队列，不混入其他项目
        self.assertEqual(set(pa["queues"].keys()), {"train"})
        self.assertEqual(set(pb["queues"].keys()), {"train"})

    def test_sliding_par_window_deadlock_matches_worker_pure(self):
        """P1 回归：par=2 任务顺序 a,b,c,d 且 b,c 都依赖 d（窗口滑动后死锁）必须被 Agent 与 worker.pure 一致拒绝。"""
        from labmon.worker import pure as WP
        txt = (
            "# labmon: par=2\n"
            "a|echo a\n"
            "b|echo b # after=d\n"
            "c|echo c # after=d\n"
            "d|echo d\n"
        )
        # 核对 worker.pure 确实判死锁
        blk = WP.par_window_blocks([("proj-a", ["a", "b", "c", "d"], {"b": [("proj-a", "d")], "c": [("proj-a", "d")]}, 2)],
                                   {("proj-a", n) for n in ("a", "b", "c", "d")})
        self.assertTrue(blk)
        # 核对唯一实现 worker.ops.check_cycle 与 Agent execute_op("queue_add") 一致拒绝
        from labmon.worker import ops as WOPS
        cyc = WOPS.check_cycle(txt, "proj-a", set(), set(), set())
        self.assertIsNotNone(cyc)
        self.assertIn("并行窗口 par=2 被占满", cyc)
        qroot = self.work_dir / "projects" / "proj-win"
        qroot.mkdir(parents=True, exist_ok=True)
        (qroot / "q.txt").write_text("# labmon: par=2\na|echo a\nb|echo b # after=d\nc|echo c # after=d\n", encoding="utf-8")
        r_add = self.agent.execute_op("queue_add", {
            "root": str(qroot), "jobs": "q.txt", "project": "proj-a",
            "items": [{"name": "d", "line": "d|echo d"}],
        })
        self.assertFalse(r_add["ok"])
        self.assertIn("并行窗口 par=2 被占满", (r_add.get("data") or {}).get("error", ""))

    def test_worker_home_change_invalidates_put_sig_and_syncs_sched(self):
        """P1 回归：外部机修改 data_root 切换 worker_home 后，必须使旧 _put_sig 失效并在新目录落盘 sched.json。"""
        # 给 ag-node 放一份 sched.json 下发数据
        AG.set_put("ag-node", {"sched.json": {"pause": {"proj-a": True}}})
        ok1, _ = self.agent.sync_once()
        self.assertTrue(ok1)
        old_sched = self.wh_dir / "hosts" / "ag-node" / "sched.json"
        self.assertTrue(old_sched.is_file())

        # 通过外部机编辑接口把 data_root 切到新目录（sched 内容不变）
        new_root = self.tmp / "agent_work_v2"
        new_root.mkdir(parents=True, exist_ok=True)
        code, res = self._req("PUT", "/api/hosts/external/ag-node", {
            "data_root": str(new_root),
        }, token=self.admin_tok)
        self.assertEqual(code, 200, res)

        # 下一轮 sync 必须把 sched.json 写进新的 worker_home，而非继续确认旧目录签名
        ok2, _ = self.agent.sync_once()
        self.assertTrue(ok2)
        new_sched = new_root / "labmon" / "hosts" / "ag-node" / "sched.json"
        self.assertTrue(new_sched.is_file(), f"新 worker_home 缺少 sched.json（当前 worker_home={self.agent.worker_home}）")
        self.assertTrue(json.loads(new_sched.read_text(encoding="utf-8")).get("pause", {}).get("proj-a"))

    def test_agent_reorder_enforces_cross_list_unfinished_dep_before_guard(self):
        """P1 回归：Agent 重排 --before 复用未完成依赖护栏，拦截跨清单未完成依赖插前并允许已完成依赖插前。"""
        proj_root = self.work_dir / "reorder_proj"
        (proj_root / "queues").mkdir(parents=True, exist_ok=True)
        (proj_root / "queues" / "q1.txt").write_text("c|echo c\na|echo a # after=b\n", encoding="utf-8")
        (proj_root / "queues" / "q2.txt").write_text("b|echo b # after=c\n", encoding="utf-8")
        # 两个队列都在 ag-node 上登记
        qdir = self.wh_dir / "hosts" / "ag-node" / "queues"
        qdir.mkdir(parents=True, exist_ok=True)
        (qdir / "proj-a__q1.json").write_text(json.dumps({
            "project": "proj-a", "root": str(proj_root), "jobs": "queues/q1.txt",
        }), encoding="utf-8")
        (qdir / "proj-a__q2.json").write_text(json.dumps({
            "project": "proj-a", "root": str(proj_root), "jobs": "queues/q2.txt",
        }), encoding="utf-8")
        ok, _ = self.agent.sync_once()
        self.assertTrue(ok)
        O.collect([], use_ssh=False)
        self._poll_thread = threading.Thread(target=self.agent._poll_loop, daemon=True)
        self._poll_thread.start()
        time.sleep(0.15)

        # b 尚未完成，将 a（after=b）插到 c 前面必须被 400 拒绝且不改盘
        code_blk, res_blk = self._req("POST", "/api/queue/move", {
            "project": "proj-a",
            "from_host": "ag-node", "from_root": str(proj_root), "from_jobs": "queues/q1.txt",
            "to_host": "ag-node", "to_root": str(proj_root), "to_jobs": "queues/q1.txt",
            "names": ["a"],
            "before": "c",
        }, token=self.admin_tok)
        self.assertEqual(code_blk, 400, res_blk)
        self.assertIn("未完成", res_blk.get("error") or "")
        self.assertEqual((proj_root / "queues" / "q1.txt").read_text(encoding="utf-8").splitlines()[0], "c|echo c")

        # 标记 q2 的 b 已完成（.done）后，再次 --before c 应放行
        st_q2 = proj_root / "results" / "_queue"
        st_q2.mkdir(parents=True, exist_ok=True)
        (st_q2 / "b.done").write_text("", encoding="utf-8")
        code_ok, res_ok = self._req("POST", "/api/queue/move", {
            "project": "proj-a",
            "from_host": "ag-node", "from_root": str(proj_root), "from_jobs": "queues/q1.txt",
            "to_host": "ag-node", "to_root": str(proj_root), "to_jobs": "queues/q1.txt",
            "names": ["a"],
            "before": "c",
        }, token=self.admin_tok)
        self.assertEqual(code_ok, 200, res_ok)
        self.assertTrue((proj_root / "queues" / "q1.txt").read_text(encoding="utf-8").splitlines()[0].startswith("a|"))

    def test_agent_probe_preserves_wildcard_discover_queues(self):
        """P2 回归：通配符自动发现队列在合并探针展开为 auto:q 后，probe_for_project 正确保留并隔离回映。"""
        root_w1 = self.work_dir / "wild1"
        root_w2 = self.work_dir / "wild2"
        (root_w1 / "queues").mkdir(parents=True, exist_ok=True)
        (root_w2 / "queues").mkdir(parents=True, exist_ok=True)
        (root_w1 / "queues" / "s1.txt").write_text("w1_job|echo 1\n", encoding="utf-8")
        (root_w2 / "queues" / "s1.txt").write_text("w2_job|echo 2\n", encoding="utf-8")
        (root_w1 / "results" / "_queue").mkdir(parents=True, exist_ok=True)
        (root_w2 / "results" / "_queue").mkdir(parents=True, exist_ok=True)
        (root_w1 / "results" / "_queue" / "queue.log").write_text("active\n", encoding="utf-8")
        (root_w2 / "results" / "_queue" / "queue.log").write_text("active\n", encoding="utf-8")
        PJ.put_config("proj-w1", (
            'id = "proj-w1"\ntitle = "W1"\n'
            '[[hosts]]\nid = "ag-node"\n'
            '[[queues]]\nid = "auto"\nhost = "ag-node"\n'
            f'root = "{root_w1}"\njobs = "queues/*.txt"\n'
        ), {}, None, owner="boss")
        PJ.put_config("proj-w2", (
            'id = "proj-w2"\ntitle = "W2"\n'
            '[[hosts]]\nid = "ag-node"\n'
            '[[queues]]\nid = "auto"\nhost = "ag-node"\n'
            f'root = "{root_w2}"\njobs = "queues/*.txt"\n'
        ), {}, None, owner="boss")
        cfg1, cfg2 = PJ.load_cfg("proj-w1"), PJ.load_cfg("proj-w2")
        h1 = next(h for h in cfg1["hosts"] if h["id"] == "ag-node")
        h2 = next(h for h in cfg2["hosts"] if h["id"] == "ag-node")
        AG.register_probe_spec("ag-node", "proj-w1", C.probe_spec(cfg1, h1))
        AG.register_probe_spec("ag-node", "proj-w2", C.probe_spec(cfg2, h2))
        ok1, _ = self.agent.sync_once()
        self.assertTrue(ok1)
        ok2, _ = self.agent.sync_once()
        self.assertTrue(ok2)
        p1, e1 = AG.probe_for_project(cfg1, h1)
        p2, e2 = AG.probe_for_project(cfg2, h2)
        self.assertIsNone(e1)
        self.assertIsNone(e2)
        self.assertIn("auto:s1", p1["queues"], p1["queues"])
        self.assertIn("auto:s1", p2["queues"], p2["queues"])
        self.assertEqual([j["name"] for j in p1["queues"]["auto:s1"]["jobs"]], ["w1_job"])
        self.assertEqual([j["name"] for j in p2["queues"]["auto:s1"]["jobs"]], ["w2_job"])
        self.assertEqual(p1["queues"]["auto:s1"]["discovered"]["from"], "auto")
        self.assertEqual(p2["queues"]["auto:s1"]["discovered"]["from"], "auto")

    def test_linux_install_restarts_systemd_and_http_reloads_token_file(self):
        """P2 回归：Linux 重新安装服务显式 restart 加载新令牌，且 _HttpClient 遇 401 自动从 token_file 重载。"""
        import argparse
        import subprocess
        calls = []

        def fake_run(argv, **kw):
            calls.append(list(argv))
            return subprocess.CompletedProcess(argv, 0, "", "")

        args = argparse.Namespace(
            url=self.url, host="ag-node", token=self.agent_tok, token_file=None,
            ca=None, data_root=str(self.work_dir), worker_home=str(self.wh_dir),
            python=None, interval=15,
        )
        fake_home = self.tmp / "linux_home"
        fake_home.mkdir(parents=True, exist_ok=True)
        with mock.patch.object(LA.sys, "platform", "linux"), \
                mock.patch.dict(os.environ, {"HOME": str(fake_home)}), \
                mock.patch.object(LA.subprocess, "run", side_effect=fake_run):
            rc = LA._install_service(args)
            self.assertEqual(rc, 0)
        self.assertTrue(
            any("restart" in c and "labmon-agent-ag-node.service" in c for c in calls),
            f"Linux 重新安装必须执行 systemctl --user restart 以加载新令牌，实际命令：{calls}",
        )

        # 同时验证运行中 _HttpClient 遇 401 时可从 token_file 热重载新令牌并成功
        code, rot = self._req("POST", "/api/hosts/external/ag-node/token", {"rotate": True}, token=self.admin_tok)
        self.assertEqual(code, 200, rot)
        new_tok = rot["agent_token"]
        tf = self.tmp / "live.token"
        tf.write_text(new_tok + "\n", encoding="utf-8")
        hc = LA._HttpClient([self.url], self.agent_tok, token_file=str(tf))
        c_ok, _ = hc.request("POST", "/api/agent/sync", body={"status": {}}, timeout=10.0)
        self.assertEqual(c_ok, 200)

    def test_linux_install_linger_enable_and_fallback(self):
        """#423：Linux Agent 安装自动检测/开启 loginctl linger，失败时打印温和提示且不阻断安装。"""
        import argparse
        import io
        import subprocess
        from contextlib import redirect_stdout

        args = argparse.Namespace(
            url=self.url, host="ag-node", token=self.agent_tok, token_file=None,
            ca=None, data_root=str(self.work_dir), worker_home=str(self.wh_dir),
            python=None, interval=15,
        )
        fake_home = self.tmp / "linux_linger_home"
        fake_home.mkdir(parents=True, exist_ok=True)

        # 场景 1：Linger=no 时自动调 loginctl enable-linger 成功，无提示
        calls1 = []

        def run_enable_ok(argv, **kw):
            calls1.append(list(argv))
            if argv[:2] == ["loginctl", "show-user"]:
                return subprocess.CompletedProcess(argv, 0, "Linger=no\n", "")
            return subprocess.CompletedProcess(argv, 0, "", "")

        buf1 = io.StringIO()
        with mock.patch.object(LA.sys, "platform", "linux"), \
                mock.patch.dict(os.environ, {"HOME": str(fake_home), "USER": "labuser"}), \
                mock.patch.object(LA.subprocess, "run", side_effect=run_enable_ok), \
                redirect_stdout(buf1):
            rc1 = LA._install_service(args)
        self.assertEqual(rc1, 0)
        self.assertIn(["loginctl", "enable-linger", "labuser"], calls1)
        self.assertNotIn("sudo loginctl enable-linger", buf1.getvalue())

        # 场景 2：loginctl enable-linger 失败或缺少命令时仍返回 0，并打印温和提示
        def run_linger_fail(argv, **kw):
            if argv[0] == "loginctl":
                raise FileNotFoundError("loginctl")
            return subprocess.CompletedProcess(argv, 0, "", "")

        buf2 = io.StringIO()
        with mock.patch.object(LA.sys, "platform", "linux"), \
                mock.patch.dict(os.environ, {"HOME": str(fake_home), "USER": "labuser"}), \
                mock.patch.object(LA.subprocess, "run", side_effect=run_linger_fail), \
                redirect_stdout(buf2):
            rc2 = LA._install_service(args)
        self.assertEqual(rc2, 0)
        self.assertIn("sudo loginctl enable-linger labuser", buf2.getvalue())

    def test_agent_public_standalone_project_init_and_queue_new(self):
        """#423：公共固定 Agent 主机上普通用户 project_init 自动建到 users/<账号>/projects/<项目>/，并允许在此新建清单。"""
        (self.work_dir / "envs" / "torch-cu12").mkdir(parents=True, exist_ok=True)
        res_u = self.agent._op_project_init({
            "data_root": str(self.work_dir),
            "standalone": True,
            "name": "exp-a",
            "proj_rel": "users/alice/projects",
            "readme": "# standalone\n",
        })
        self.assertTrue(res_u["ok"], res_u)
        self.assertIn("envs/：torch-cu12", res_u["out"])
        self.assertIn("users/alice/projects/exp-a/", res_u["out"])
        u_proj = self.work_dir / "users" / "alice" / "projects" / "exp-a"
        self.assertTrue((u_proj / "queues").is_dir())
        self.assertTrue((u_proj / "code").is_dir())
        self.assertTrue((u_proj / "runs").is_dir())

        # 在该受控用户项目目录下通过 execute_op("queue_new") 新建清单应放行
        qn = self.agent.execute_op("queue_new", {
            "root": str(u_proj),
            "jobs": "queues/train.txt",
            "jobs_text": "",
            "env_text": "QUEUE_STATE=results/_queue_train\nQUEUE_LOGS=results/_logs_train\n",
            "data_root": str(self.work_dir),
        })
        self.assertTrue(qn["ok"], qn)
        self.assertTrue((u_proj / "queues" / "train.txt").is_file())
        # 越界到 users/alice 根目录本身应被拦截
        qn_bad = self.agent.execute_op("queue_new", {
            "root": str(self.work_dir / "users" / "alice"),
            "jobs": "queues/bad.txt",
            "jobs_text": "",
            "env_text": "",
            "data_root": str(self.work_dir),
        })
        self.assertFalse(qn_bad["ok"])

        # 显式主机级 user_root_prefix 同步在 queue_new 中放行并拦截越界
        urp_tmpl = str(self.work_dir / "team" / "{user}")
        custom_proj = self.work_dir / "team" / "alice" / "projects" / "exp-c"
        custom_proj.mkdir(parents=True, exist_ok=True)
        qn_urp = self.agent.execute_op("queue_new", {
            "root": str(custom_proj),
            "jobs": "queues/run.txt",
            "jobs_text": "",
            "env_text": "QUEUE_STATE=results/_q\nQUEUE_LOGS=results/_l\n",
            "data_root": str(self.work_dir),
            "user_root_prefix": urp_tmpl,
        })
        self.assertTrue(qn_urp["ok"], qn_urp)
        other_dir = self.work_dir / "other" / "alice"
        other_dir.mkdir(parents=True, exist_ok=True)
        qn_urp_bad = self.agent.execute_op("queue_new", {
            "root": str(other_dir),
            "jobs": "queues/bad.txt",
            "jobs_text": "",
            "env_text": "",
            "data_root": str(self.work_dir),
            "user_root_prefix": urp_tmpl,
        })
        self.assertFalse(qn_urp_bad["ok"])

        # 跨用户符号链接逃逸（users/alice/projects/alias -> users/bob/projects/victim）必须被 403 拦截
        bob_victim = self.work_dir / "users" / "bob" / "projects" / "victim"
        bob_victim.mkdir(parents=True, exist_ok=True)
        alice_alias = self.work_dir / "users" / "alice" / "projects" / "alias"
        alice_alias.symlink_to(bob_victim)
        qn_sym = self.agent.execute_op("queue_new", {
            "root": str(alice_alias),
            "jobs": "queues/hijack.txt",
            "jobs_text": "",
            "env_text": "",
            "data_root": str(self.work_dir),
            "user_fence": str(self.work_dir / "users" / "alice" / "projects"),
            "user_fence_child": True,
        })
        self.assertFalse(qn_sym["ok"])
        self.assertEqual(qn_sym["data"]["code"], 403)
        self.assertFalse((bob_victim / "queues" / "hijack.txt").exists())

    def test_merged_probe_unique_check_ids_across_projects(self):
        """P2 回归：同一 Agent 主机上两个项目配置同名自定义检查（如 ready）但命令不同，互不覆盖并各自精准回映。"""
        PJ.put_config("proj-c1", (
            'id = "proj-c1"\ntitle = "C1"\n'
            '[[hosts]]\nid = "ag-node"\n'
            '[[hosts.checks]]\nid = "ready"\nlabel = "检查1"\ncmd = "true"\n'
        ), {}, None, owner="boss")
        PJ.put_config("proj-c2", (
            'id = "proj-c2"\ntitle = "C2"\n'
            '[[hosts]]\nid = "ag-node"\n'
            '[[hosts.checks]]\nid = "ready"\nlabel = "检查2"\ncmd = "false"\n'
        ), {}, None, owner="boss")
        cfg1, cfg2 = PJ.load_cfg("proj-c1"), PJ.load_cfg("proj-c2")
        h1 = next(h for h in cfg1["hosts"] if h["id"] == "ag-node")
        h2 = next(h for h in cfg2["hosts"] if h["id"] == "ag-node")
        AG.register_probe_spec("ag-node", "proj-c1", C.probe_spec(cfg1, h1))
        AG.register_probe_spec("ag-node", "proj-c2", C.probe_spec(cfg2, h2))

        merged = AG._merged_probe_spec("ag-node", next(h for h in CF.active_hosts() if h["id"] == "ag-node"))
        cids = [c["id"] for c in merged["checks"]]
        self.assertEqual(len(cids), 2)
        self.assertEqual(len(set(cids)), 2)

        ok1, _ = self.agent.sync_once()
        self.assertTrue(ok1)
        ok2, _ = self.agent.sync_once()
        self.assertTrue(ok2)

        p1, e1 = AG.probe_for_project(cfg1, h1)
        p2, e2 = AG.probe_for_project(cfg2, h2)
        self.assertIsNone(e1)
        self.assertIsNone(e2)
        c1_map = {x["id"]: x for x in p1["checks"]}
        c2_map = {x["id"]: x for x in p2["checks"]}
        self.assertEqual(set(c1_map.keys()), {"ready"})
        self.assertEqual(set(c2_map.keys()), {"ready"})
        self.assertEqual(c1_map["ready"]["state"], "ok", p1["checks"])
        self.assertEqual(c2_map["ready"]["state"], "fail", p2["checks"])

    def test_incremental_jsonl_batched_without_skipping_rows(self):
        """P2 回归：两次同步间新增超过 max_rows（如 121 条）usage 时，分批发送且游标只推到本批末尾，第 1 条永不丢失。"""
        ok, _ = self.agent.sync_once()
        self.assertTrue(ok)
        hdir = self.wh_dir / "hosts" / "ag-node"
        hdir.mkdir(parents=True, exist_ok=True)
        now = int(time.time())
        lines = [json.dumps({"t0": now - 10, "t1": now, "name": f"job_{i:03d}", "project": "proj-a"}) for i in range(125)]
        (hdir / "usage.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

        got_names = []
        orig_req = self.agent.http.request

        def spy_req(method, path, body=None, timeout=30.0, **kw):
            if path == "/api/agent/sync":
                got_names.extend([r["name"] for r in (body.get("usage") or [])])
            return orig_req(method, path, body=body, timeout=timeout, **kw)

        with mock.patch.object(self.agent.http, "request", side_effect=spy_req):
            ok1, _ = self.agent.sync_once()
            self.assertTrue(ok1)
            ok2, _ = self.agent.sync_once()
            self.assertTrue(ok2)
        # 第一批 120 条（job_000..job_119），第二批 5 条（job_120..job_124），全部 125 条按序无遗漏
        self.assertEqual(len(got_names), 125)
        self.assertEqual(got_names[0], "job_000")
        self.assertEqual(got_names[-1], "job_124")

    def test_poll_loop_does_not_tight_loop_while_put_pending_sync(self):
        """P2 回归：服务端有新 put 但 sync 线程尚未落盘时，长轮询记录已见 put_sig 并阻塞等待，不退化为紧密高频循环。"""
        AG.set_put("ag-node", {"sched.json": {"pause": {"proj-a": False}}})
        ok, _ = self.agent.sync_once()
        self.assertTrue(ok)
        # 服务端更新 put，但此时不跑 sync_once，只跑 _poll_loop
        AG.set_put("ag-node", {"sched.json": {"pause": {"proj-a": True}}})
        poll_calls = []
        orig_req = self.agent.http.request

        def spy_poll(method, path, body=None, timeout=30.0):
            if path.startswith("/api/agent/poll"):
                poll_calls.append(path)
            return orig_req(method, path, body=body, timeout=timeout)

        with mock.patch.object(self.agent.http, "request", side_effect=spy_poll):
            self._poll_thread = threading.Thread(target=self.agent._poll_loop, daemon=True)
            self._poll_thread.start()
            time.sleep(0.35)
            self.agent.stop()
            self._poll_thread.join(timeout=3)
            self._poll_thread = None
        # 首次立即收到 has_put=True 唤醒 sync，第二次携带已获知 put_sig 阻塞等待（poll_timeout=1s），0.35s 内最多 2 次请求
        self.assertLessEqual(len(poll_calls), 3, f"长轮询疑似退化为紧密循环：{len(poll_calls)} 次")
        self.assertTrue(self.agent._wake_sync.is_set())

    def test_job_log_rejects_cross_project_job_sharing_queue_logs_dir(self):
        """P1 回归：同 root 共用 QUEUE_LOGS 时，alice 持自己清单读 bob 项目的任务日志必须被 403 拒绝（Agent 与 SSH 同口径）。"""
        fixtures.add_account("alice", "user", "boss", person="ALICE")
        fixtures.add_account("bob", "user", "boss", person="BOB")
        alice_tok = fixtures.make_token("alice", "user", ("read", "project"))
        code, res = self._req("PUT", "/api/hosts/external/ag-node", {
            "owner": "", "users": ["alice", "bob"],
        }, token=self.admin_tok)
        self.assertEqual(code, 200, res)

        shared_root = self.work_dir / "users" / "alice" / "projects" / "shared_proj_root"
        (shared_root / "queues").mkdir(parents=True, exist_ok=True)
        (shared_root / "queues" / "alice.txt").write_text("a1|echo a1\n", encoding="utf-8")
        (shared_root / "queues" / "alice.env").write_text("QUEUE_STATE=state_a\nQUEUE_LOGS=results/_logs\n", encoding="utf-8")
        (shared_root / "queues" / "bob.txt").write_text("b1|echo b1\n", encoding="utf-8")
        (shared_root / "queues" / "bob.env").write_text("QUEUE_STATE=state_b\nQUEUE_LOGS=results/_logs\n", encoding="utf-8")
        (shared_root / "results" / "_logs").mkdir(parents=True, exist_ok=True)
        (shared_root / "results" / "_logs" / "a1.log").write_text("alice secret\n", encoding="utf-8")
        (shared_root / "results" / "_logs" / "b1.log").write_text("bob top secret\n", encoding="utf-8")

        PJ.put_config("proj-alice-log", 'id = "proj-alice-log"\ntitle = "A"\n', {}, None, owner="alice")
        PJ.put_config("proj-bob-log", 'id = "proj-bob-log"\ntitle = "B"\n', {}, None, owner="bob")
        qdir = self.wh_dir / "hosts" / "ag-node" / "queues"
        qdir.mkdir(parents=True, exist_ok=True)
        (qdir / "proj-alice-log__alice.json").write_text(json.dumps({
            "project": "proj-alice-log", "root": str(shared_root), "jobs": "queues/alice.txt",
        }), encoding="utf-8")
        (qdir / "proj-bob-log__bob.json").write_text(json.dumps({
            "project": "proj-bob-log", "root": str(shared_root), "jobs": "queues/bob.txt",
        }), encoding="utf-8")
        ok, _ = self.agent.sync_once()
        self.assertTrue(ok)
        O.collect([], use_ssh=False)
        self._poll_thread = threading.Thread(target=self.agent._poll_loop, daemon=True)
        self._poll_thread.start()
        time.sleep(0.15)

        # Agent 路径：alice 读自己清单的 a1 允许，读同目录 bob 的 b1 必须 403 拒绝
        c_ok, d_ok = self._req("GET", f"/api/queue/log?project=proj-alice-log&jobs=queues/alice.txt&job=a1&host=ag-node&root={shared_root}", token=alice_tok)
        self.assertEqual(c_ok, 200, d_ok)
        self.assertIn("alice secret", "\n".join(d_ok["lines"]))
        c_cross, d_cross = self._req("GET", f"/api/queue/log?project=proj-alice-log&jobs=queues/alice.txt&job=b1&host=ag-node&root={shared_root}", token=alice_tok)
        self.assertEqual(c_cross, 403, d_cross)

        # SSH 通道经唯一 link.build_ssh_ops_invocation + worker.ops 同口径校验：拒绝不属于该清单的 b1，放行 a1
        import subprocess, sys
        from labmon import link as LK
        h_ssh = {"id": "ssh-log", "python": sys.executable, "worker_home": ""}
        cmd_d, in_d = LK.build_ssh_ops_invocation(h_ssh, "job_log", {"root": str(shared_root), "jobs": "queues/alice.txt", "job": "b1"})
        p_deny = subprocess.run(["bash", "-c", cmd_d], input=in_d, capture_output=True, text=True)
        self.assertNotEqual(p_deny.returncode, 0)
        self.assertEqual(json.loads(p_deny.stdout.strip())["code"], 403)
        cmd_o, in_o = LK.build_ssh_ops_invocation(h_ssh, "job_log", {"root": str(shared_root), "jobs": "queues/alice.txt", "job": "a1"})
        p_ok = subprocess.run(["bash", "-c", cmd_o], input=in_o, capture_output=True, text=True)
        self.assertEqual(p_ok.returncode, 0, p_ok.stdout + p_ok.stderr)

    def test_first_sync_respects_byte_budget_and_shrinks_on_413(self):
        """P1 回归：大量历史 usage 首次同步按字节分批不超 2 MiB，且遇 413 自动缩批恢复不死循环。"""
        hdir = self.wh_dir / "hosts" / "ag-node"
        hdir.mkdir(parents=True, exist_ok=True)
        now = int(time.time())
        pad = "x" * 700
        # 写入 3000 条大体积 usage（总计 ~2.4 MiB，单次全发必超 2 MiB 触发 413）
        lines = [json.dumps({"t0": now - 10, "t1": now, "name": f"big_{i:04d}", "project": "proj-a", "cmd": pad}) for i in range(3000)]
        (hdir / "usage.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")

        # 全新 Agent 首次同步必须成功返回 200（不再一次性塞 3000 条炸 413）
        fresh = LA.LabmonAgent(
            [self.url], "ag-node", self.agent_tok,
            data_root=str(self.work_dir), worker_home=str(self.wh_dir), interval=5, poll_timeout=1,
        )
        ok, code = fresh.sync_once()
        self.assertTrue(ok, f"首次同步大历史应按字节分批成功，实际 HTTP {code}")
        self.assertEqual(code, 200)

        # 模拟服务端因超严上限首次回 413，第二次应自动缩批后恢复 200
        (hdir / "usage.jsonl").write_text("\n".join(lines[:400]) + "\n", encoding="utf-8")
        fresh2 = LA.LabmonAgent(
            [self.url], "ag-node", self.agent_tok,
            data_root=str(self.work_dir), worker_home=str(self.wh_dir), interval=5, poll_timeout=1,
        )
        orig_req = fresh2.http.request
        sizes = []

        def fake_413_once(method, path, body=None, timeout=30.0):
            if path == "/api/agent/sync":
                sizes.append(len(body.get("usage") or []))
                if len(sizes) == 1:
                    return 413, {"error": "too large"}
            return orig_req(method, path, body=body, timeout=timeout)

        with mock.patch.object(fresh2.http, "request", side_effect=fake_413_once):
            ok_fail, c_fail = fresh2.sync_once()
            self.assertFalse(ok_fail)
            self.assertEqual(c_fail, 413)
            ok_rec, c_rec = fresh2.sync_once()
            self.assertTrue(ok_rec)
            self.assertEqual(c_rec, 200)
        self.assertLess(sizes[1], sizes[0], f"收到 413 后下一轮必须缩小批次：{sizes}")

    def test_agent_hist_shared_cleared_when_history_expires(self):
        """P2 回归：Agent 已下发过 hist_shared.json 后历史全部过期，下轮必须下发空 rows 清空旧文件。"""
        now = time.time()
        sd = O.state_dir()
        # 模拟另一台主机 srv-other 上有 proj-a 的近期用量
        O._keep_usage(sd, "srv-other", [
            {"t0": round(now - 300), "t1": round(now - 100), "name": "hist_job", "project": "proj-a", "ram_peak": 8.0, "gpus": ["G0"], "rc": "0"},
        ], now, {"G0": 0})
        O.collect([{"id": "proj-a", "lanes": []}], use_ssh=False)
        ok1, _ = self.agent.sync_once()
        self.assertTrue(ok1)
        hf = self.wh_dir / "hosts" / "ag-node" / "hist_shared.json"
        self.assertTrue(hf.is_file())
        self.assertEqual(len(json.loads(hf.read_text(encoding="utf-8")).get("rows") or []), 1)

        # 清掉 srv-other 的全部历史（模拟全部过期），再次采集并同步
        from labmon import store as DB
        DB.drop_usage_rows("srv-other", {(round(now - 300), "hist_job", "", "")})
        O.collect([{"id": "proj-a", "lanes": []}], use_ssh=False)
        ok2, _ = self.agent.sync_once()
        self.assertTrue(ok2)
        self.assertEqual(json.loads(hf.read_text(encoding="utf-8")).get("rows"), [], "历史全部过期后必须下发空 rows 覆盖旧 hist_shared.json")

    def test_owner_transfer_rotates_agent_token_immediately(self):
        """P1 回归：管理员将公共/本人 Agent 主机转交给普通用户（boss -> bob）时必须立即吊销旧令牌并颁发新令牌，
        且转交为他人私有机后管理员再无权编辑或轮换令牌（#479）。"""
        fixtures.add_account("bob", "user", "boss", person="BOB")
        code, created = self._req("POST", "/api/hosts/external", {
            "id": "transfer-ag", "label": "可转交机", "transport": "agent",
            "platform_kind": "none", "owner": "boss", "users": ["boss"],
        }, token=self.admin_tok)
        self.assertEqual(code, 201, created)
        old_tok = created["agent_token"]

        # 管理员把自己名下的主机转交给 bob 并收窄 users 为仅 bob
        c_edit, edited = self._req("PUT", "/api/hosts/external/transfer-ag", {
            "owner": "bob", "users": ["bob"],
        }, token=self.admin_tok)
        self.assertEqual(c_edit, 200, edited)
        new_tok = edited.get("agent_token")
        self.assertTrue(new_tok and new_tok != old_tok, f"变更归属必须轮换并下发新令牌：{edited}")

        # 旧令牌立刻 401，新令牌 200 生效
        c_old, _ = self._req("POST", "/api/agent/sync", {"status": {}}, token=old_tok)
        self.assertEqual(c_old, 401)
        c_new, _ = self._req("POST", "/api/agent/sync", {"status": {}}, token=new_tok)
        self.assertEqual(c_new, 200)

        # #479：已成为 bob 个人私有主机后，管理员不得再编辑或轮换令牌
        c_again, _ = self._req("PUT", "/api/hosts/external/transfer-ag", {"label": "越权改"}, token=self.admin_tok)
        self.assertEqual(c_again, 403)
        c_rot, _ = self._req("POST", "/api/hosts/external/transfer-ag/token", {"rotate": True}, token=self.admin_tok)
        self.assertEqual(c_rot, 403)

    def test_archived_project_unregisters_agent_probe_spec(self):
        """P2 回归：项目归档后必须从 Agent 合并探针规格中注销，不再继续执行已归档项目的检查命令。"""
        PJ.put_config("proj-arch-ag", (
            'id = "proj-arch-ag"\ntitle = "Arch"\n'
            '[[hosts]]\nid = "ag-node"\n'
            '[[hosts.checks]]\nid = "arch_chk"\nlabel = "归档检查"\ncmd = "true"\n'
        ), {}, None, owner="boss")
        cfg = PJ.load_cfg("proj-arch-ag")
        h = next(x for x in cfg["hosts"] if x["id"] == "ag-node")
        AG.register_probe_spec("ag-node", "proj-arch-ag", C.probe_spec(cfg, h))
        self.srv.sync()
        self.assertIn("proj-arch-ag", self.srv.projects)

        # 归档项目并同步服务状态
        now = time.time()
        PJ.archive(
            "proj-arch-ag",
            {"generated": now, "lanes": [], "no_work_since": now - 60},
            {"generated": now, "hosts": [], "regs": []},
            by="boss",
        )
        self.srv.sync()
        self.assertNotIn("proj-arch-ag", self.srv.projects)

        merged = AG._merged_probe_spec("ag-node", next(x for x in CF.active_hosts() if x["id"] == "ag-node"))
        self.assertEqual(merged["checks"], [], f"已归档项目的检查不应继续出现在合并探针中：{merged['checks']}")

    def test_unregister_project_keeps_active_agent_host_specs(self):
        """P1 回归：unregister_project 解包 _HUBS 的 (state_root, hid) 元组键，保留 keep_hids 内的活跃主机规格。"""
        PJ.put_config("proj-keep-ag", (
            'id = "proj-keep-ag"\ntitle = "Keep"\n'
            '[[hosts]]\nid = "ag-node"\n'
            '[[hosts.checks]]\nid = "keep_chk"\nlabel = "保留检查"\ncmd = "true"\n'
        ), {}, None, owner="boss")
        cfg = PJ.load_cfg("proj-keep-ag")
        h = next(x for x in cfg["hosts"] if x["id"] == "ag-node")
        AG.register_probe_spec("ag-node", "proj-keep-ag", C.probe_spec(cfg, h))
        # 模拟 collect.collect() 每轮以字符串主机 ID 集合调用 unregister_project
        AG.unregister_project("proj-keep-ag", keep_hids={"ag-node"})
        merged = AG._merged_probe_spec("ag-node", h)
        self.assertEqual(len(merged["checks"]), 1, f"仍在采集的 ag-node 规格不应被误删：{merged}")
        # 项目移出 ag-node 后才应注销
        AG.unregister_project("proj-keep-ag", keep_hids=set())
        merged2 = AG._merged_probe_spec("ag-node", h)
        self.assertEqual(merged2["checks"], [])

    def test_overview_keep_usage_and_log_dedup_above_500_rows(self):
        """P1 回归：Agent 重放超过 500 条 usage 与 400 条 events 连续多轮采集时，去重覆盖完整窗口绝不重复追加。"""
        now = round(time.time())
        usage_rows = [
            {"t0": now - 2000 + i, "t1": now - 1000 + i, "name": f"job_{i}", "project": "p1",
             "root": "/tmp/r", "queue": "q.jobs", "rc": "0", "gpus": []}
            for i in range(600)
        ]
        ev_rows = [
            {"t": now - 2000 + i, "kind": "wait", "msg": f"ev_{i}"}
            for i in range(400)
        ]
        c_sync, _ = self._req("POST", "/api/agent/sync", {
            "status": {"t": now, "running": [], "waiting": [], "queues": [], "info": {"gpus": []}},
            "clock": now,
            "usage": usage_rows,
            "events": ev_rows,
        }, token=self.agent_tok)
        self.assertEqual(c_sync, 200)

        sd = O.state_dir()
        # 预先写入另外 150 条较晚事件使 hostlog 总数超 400，再连续 3 轮重放 400 条旧事件也不得重复追加
        O._keep_log(sd, "ag-node", [{"t": now - 500 + i, "kind": "wait", "msg": f"extra_{i}"} for i in range(150)], now)
        h = next(x for x in CF.active_hosts() if x["id"] == "ag-node")
        for _ in range(3):
            raw, err = AG.fetch_overview(h, t=now + 1)
            self.assertIsNone(err)
            O._host_entry(h, raw, err, False, None, sd, now + 1)

        from labmon import store as DB
        saved_usage = DB.query_usage(hosts=["ag-node"])
        self.assertEqual(len(saved_usage), 600, f"连续 3 轮采集后 usage 行数应严格等于 600，实际 {len(saved_usage)}")
        saved_events = [ev for _, hstem, ev in DB.iter_records_merged(host="ag-node", include_hostlog=True) if hstem is not None]
        self.assertEqual(len(saved_events), 550, f"连续 3 轮采集后 events 行数应严格等于 550，实际 {len(saved_events)}")

    def test_agent_strips_token_from_worker_and_probe_child_env(self):
        """P1 回归：Agent 启动 worker 与执行探针检查时必须彻底移除 LABMON_AGENT_TOKEN，防止凭据流入子进程或实验日志。"""
        import sys
        secret = "lma_synthetic_do_not_leak_999"
        old_env = os.environ.get("LABMON_AGENT_TOKEN")
        os.environ["LABMON_AGENT_TOKEN"] = secret
        try:
            agent = LA.LabmonAgent(
                [self.url], "ag-node", self.agent_tok,
                data_root=str(self.work_dir),
                worker_home=str(self.wh_dir),
                python_bin=sys.executable,
            )
            wenv = agent._build_worker_env(extra_env={"LABMON_AGENT_TOKEN": secret, "LABMON_TEST_FLAG": "1"})
            self.assertNotIn("LABMON_AGENT_TOKEN", wenv)
            self.assertEqual(wenv.get("LABMON_TEST_FLAG"), "1")

            # 真实拉取 probe.py 并运行自定义检查输出 LABMON_AGENT_TOKEN，核实子进程环境为空
            ok, msg = agent.ensure_bundle(force=True)
            self.assertTrue(ok, msg)
            out = agent._run_probe_spec({
                "mounts": [],
                "queues": [],
                "checks": [{"id": "leak_chk", "cmd": "printf '%s' \"${LABMON_AGENT_TOKEN:-CLEAN}\""}],
            })
            self.assertIsNotNone(out)
            chk = next((c for c in (out.get("checks") or []) if c.get("id") == "leak_chk"), None)
            self.assertIsNotNone(chk, out)
            self.assertEqual(chk.get("out"), "CLEAN")
            self.assertNotIn(secret, json.dumps(out))
        finally:
            if old_env is None:
                os.environ.pop("LABMON_AGENT_TOKEN", None)
            else:
                os.environ["LABMON_AGENT_TOKEN"] = old_env

    def test_agent_cli_compat_with_windows_task_flags(self):
        """兼容 #403 Windows 计划任务脚本的 --server / 省略 run 写法，并验证 main 解析后抹除 LABMON_AGENT_TOKEN。"""
        tf = self.work_dir / "tok.secret"
        tf.write_text(self.agent_tok + "\n", encoding="utf-8")
        # 1. --token-file + --server + 省略 run
        os.environ.pop("LABMON_AGENT_TOKEN", None)
        rc1 = LA.main([
            "--host", "ag-node",
            "--server", self.url,
            "--token-file", str(tf),
            "--data-root", str(self.work_dir),
            "--once",
        ])
        self.assertEqual(rc1, 0)
        # 2. 经环境变量传入令牌时，main() 解析后必须立即从 os.environ 抹除
        os.environ["LABMON_AGENT_TOKEN"] = self.agent_tok
        try:
            rc2 = LA.main([
                "run", "--host", "ag-node", "--url", self.url,
                "--data-root", str(self.work_dir), "--once",
            ])
            self.assertEqual(rc2, 0)
            self.assertNotIn("LABMON_AGENT_TOKEN", os.environ)
        finally:
            os.environ.pop("LABMON_AGENT_TOKEN", None)

    def test_probe_py_runs_without_posix_uname_statvfs_getloadavg(self):
        """P1 回归：原生 Windows 缺少 os.uname / os.statvfs / os.getloadavg 时，probe.py 正常采集挂载点、队列与检查。"""
        import base64
        import subprocess
        import sys
        qdir = self.work_dir / "win_proj"
        qdir.mkdir(parents=True, exist_ok=True)
        (qdir / "q.txt").write_text("j1|echo ok est_min=5\n", encoding="utf-8")
        spec = {
            "host": "win-node",
            "mounts": [str(self.work_dir)],
            "checks": [{"id": "c1", "cmd": "echo win_ok"}],
            "queues": [{"id": "q1", "type": "gpu_queue", "root": str(qdir), "jobs": "q.txt"}],
        }
        arg = base64.b64encode(json.dumps(spec).encode("utf-8")).decode("ascii")
        probe_path = Path(LA.__file__).resolve().parent / "probe.py"
        # 在隔离 Python 子进程中删去 POSIX 专属 API 并屏蔽 /proc/loadavg，模拟原生 Windows 执行 probe.py
        runner = (
            "import builtins, os, runpy, shutil, sys\n"
            "_real_open = builtins.open\n"
            "def _open(path, *a, **kw):\n"
            "    if str(path) == '/proc/loadavg': raise FileNotFoundError(path)\n"
            "    return _real_open(path, *a, **kw)\n"
            "builtins.open = _open\n"
            "_real_du = shutil.disk_usage(sys.argv[3])\n"
            "shutil.disk_usage = lambda _p: _real_du\n"
            "for attr in ('uname', 'statvfs', 'getloadavg'):\n"
            "    if hasattr(os, attr): delattr(os, attr)\n"
            "p = sys.argv[1]\n"
            "sys.argv = [p, sys.argv[2]]\n"
            "runpy.run_path(p, run_name='__main__')\n"
        )
        r = subprocess.run(
            [sys.executable, "-c", runner, str(probe_path), arg, str(self.work_dir)],
            capture_output=True, text=True, timeout=20, check=False,
        )
        self.assertEqual(r.returncode, 0, f"Windows 模拟下 probe.py 失败：stderr={r.stderr}")
        out = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertTrue(out.get("host"))
        self.assertEqual(out.get("loadavg"), [])
        self.assertIn(str(self.work_dir), out.get("mounts") or {})
        self.assertGreater(out["mounts"][str(self.work_dir)]["total"], 0)
        self.assertEqual([j["name"] for j in out["queues"]["q1"]["jobs"]], ["j1"])
        self.assertEqual(out["checks"][0]["state"], "ok")

    def test_agent_file_lock_reuses_worker_osutil_when_no_fcntl(self):
        """P1 回归：无 fcntl 时 _FileLock 必须复用唯一 worker.osutil.lock_file/unlock_file，与独立 worker 跨进程互斥。"""
        from unittest import mock
        # 先验证 _load_worker_osutil 能从仓库同级 worker/ 加载真实模块
        osutil = LA._load_worker_osutil(None)
        self.assertIsNotNone(osutil)
        self.assertTrue(callable(osutil.lock_file))
        self.assertTrue(callable(osutil.unlock_file))

        calls = []

        class _FakeOsUtil:
            @staticmethod
            def lock_file(fh):
                calls.append(("lock", fh.name, fh.mode))
                return ("win32_tok", fh.name)

            @staticmethod
            def unlock_file(tok):
                calls.append(("unlock", tok))

        lock_path = str(self.work_dir / "kills.json.lock")
        with mock.patch.object(LA, "fcntl", None), mock.patch.object(LA, "_load_worker_osutil", return_value=_FakeOsUtil):
            with LA._FileLock(lock_path, worker_home=str(self.wh_dir)):
                self.assertEqual(calls, [("lock", lock_path, "a+")])
        self.assertEqual(calls, [
            ("lock", lock_path, "a+"),
            ("unlock", ("win32_tok", lock_path)),
        ])

    def test_vram_quota_propagated_to_status_and_fit_snapshot(self):
        """P2 回归：vram_quota_gb 写入 status.json 的 room.vram_cap，fit_snapshot 还原后与真实 place 同口径。"""
        from labmon.worker import common as WC
        from labmon.worker import core as WK
        from labmon.worker import sched as WS
        from labmon.worker.fit import fit_snapshot
        old_home = WC.HOME
        WC.HOME = str(self.wh_dir)
        try:
            w = WK.Worker("ag-node", standalone=True)
            Path(w.p.status).parent.mkdir(parents=True, exist_ok=True)
            w.info = {
                "os": "linux",
                "mem": {"limit": 64.0, "used": 8.0, "anon": 4.0},
                "gpus": [{"i": 0, "uuid": "G0", "total": 24576.0, "free": 24000.0, "used": 576.0}],
                "cpus": 16,
                "cpu_quota": 16.0,
            }
            w._vram_quota_gb = 8.0

            now = time.time()
            w.write_status([], [], {"tags": {}}, {"cap": 3600, "hl": 3600, "w": {}}, {}, now)
            st = json.loads(Path(w.p.status).read_text(encoding="utf-8"))
            self.assertEqual((st.get("room") or {}).get("vram_cap"), {"G0": 8192})

            S_real = w.snapshot({"tags": {}})
            S_fit = fit_snapshot(st)
            self.assertEqual(S_fit["cards"][0].get("vram_cap"), 8192.0)

            # 1. 历史估计 12 GiB：在 8 GiB 配额下应按有效上限封顶为整卡放行，真实 place 与 fit_snapshot 一致放行
            req_hist = {
                "key": "q_hist", "kind": "queue", "project": "proj-a", "name": "hist_12g", "allowed": None,
                "ngpu": 1, "vram": 12.0, "src": "历史", "ram": 1.0, "ram_src": "提示值",
                "cpus": 1, "cpu_src": "提示值", "excl": None, "tag": None, "hold": False, "cards": 1.0, "dur": 10.0,
            }
            cs_real, why_real, _ = WS.place(req_hist, S_real, now)
            cs_fit, why_fit, _ = WS.place(req_hist, S_fit, now)
            self.assertIsNotNone(cs_real, why_real)
            self.assertIsNotNone(cs_fit, f"fit_snapshot 应与真实 place 一致放行历史估计任务：{why_fit}")

            # 2. 显式提示值 12 GiB：超过 8 GiB 配额，fit_snapshot 与真实 place 同样判 nofit_vram 且 res=False
            req_hint = dict(req_hist, key="q_hint", name="hint_12g", src="提示值")
            cs_h_real, why_h_real, res_h_real = WS.place(req_hint, S_real, now)
            cs_h_fit, why_h_fit, res_h_fit = WS.place(req_hint, S_fit, now)
            self.assertIsNone(cs_h_real)
            self.assertIsNone(cs_h_fit)
            self.assertFalse(res_h_real)
            self.assertFalse(res_h_fit)
        finally:
            WC.HOME = old_home

    def test_queuectl_accepts_windows_drive_paths_on_agent(self):
        """P2 回归：原生 Windows Agent 登记的盘符路径（C:/... 或 C:\\...）在 queuectl 与 workerctl 校验全链路通过。"""
        from labmon import queuectl as QC
        from labmon import workerctl as WCtl
        nr, nj = QC.check_queue_path(r"C:\Users\alice\work\projects\proj-a", r"jobs\q1.txt")
        self.assertEqual(nr, "C:/Users/alice/work/projects/proj-a")
        self.assertEqual(nj, "jobs/q1.txt")
        # 绝对 jobs 与 .. 穿越仍被 400 拒绝
        with self.assertRaises(QC.QueueError):
            QC.check_queue_path("C:/Users/alice/work", "C:/other/q.txt")
        with self.assertRaises(QC.QueueError):
            QC.check_queue_path("C:/Users/alice/work", r"..\escape.txt")
        # 独立主机边界校验兼容 Windows 盘符与大小写
        wh = CF.host_defaults({
            "id": "win-ag", "transport": "agent",
            "data_root": r"C:\Users\alice\work",
        })
        self.assertIsNone(WCtl._check_standalone_root(wh, "c:/users/alice/work/projects/proj-a"))
        self.assertIsNotNone(WCtl._check_standalone_root(wh, "C:/Users/alice/other/proj-a"))
        # _resolve_reg 匹配 Windows 盘符登记并放行
        snap = {"regs": [{
            "host": "ag-node", "home": None, "standalone": True,
            "queues": [{"root": "C:/Users/alice/work/projects/proj-a", "jobs": "jobs/q1.txt", "project": "proj-a"}],
        }]}
        reg = QC._resolve_reg(None, "proj-a", "ag-node", "jobs/q1.txt", snap=snap)
        self.assertEqual(reg["root"], "C:/Users/alice/work/projects/proj-a")
        self.assertEqual(reg["jobs"], "jobs/q1.txt")

    def test_worker_cmd_overrides_inherited_labmon_home_and_enforces_utf8(self):
        """P1 回归：父进程继承外部 LABMON_HOME 与非 UTF-8 PYTHONIOENCODING=cp1252 时，worker 子进程仍用 Agent 目录且 UTF-8 输出中文正常。"""
        other_home = self.tmp / "inherited_other_home"
        other_home.mkdir(parents=True, exist_ok=True)
        old_lh = os.environ.get("LABMON_HOME")
        old_io = os.environ.get("PYTHONIOENCODING")
        os.environ["LABMON_HOME"] = str(other_home)
        os.environ["PYTHONIOENCODING"] = "cp1252"
        try:
            ok, msg = self.agent.ensure_bundle(force=True)
            self.assertTrue(ok, msg)
            # 1. worker_cmd limit 必须把 limits.json 写入 Agent 自己的 worker_home，而不是继承来的 other_home
            r_lim = self.agent._op_worker_cmd({"sub": "limit", "args": ["tagA", "2"]})
            self.assertTrue(r_lim.get("ok"), r_lim)
            self.assertTrue((self.wh_dir / "hosts" / "ag-node" / "limits.json").is_file(), "limits.json 应写入 Agent 自己的 worker_home")
            self.assertFalse((other_home / "hosts" / "ag-node" / "limits.json").exists(), "不应写入外部继承的 LABMON_HOME")
            # 2. worker_cmd ls 输出中文，在父进程 PYTHONIOENCODING=cp1252 下也不得报 UnicodeEncodeError
            r_ls = self.agent._op_worker_cmd({"sub": "ls"})
            self.assertEqual(r_ls.get("rc"), 0, r_ls)
            self.assertIn("worker", r_ls.get("out") or "")
        finally:
            if old_lh is None:
                os.environ.pop("LABMON_HOME", None)
            else:
                os.environ["LABMON_HOME"] = old_lh
            if old_io is None:
                os.environ.pop("PYTHONIOENCODING", None)
            else:
                os.environ["PYTHONIOENCODING"] = old_io

    def test_agent_dotenv_reuses_worker_parse_dotenv_for_export_and_spaces(self):
        """P1 回归：.env 使用 export 与带空格引号路径时，Agent 复用 worker.osutil.parse_dotenv 正确识别已完成任务与日志目录。"""
        qroot = self.work_dir / "projects" / "proj-a"
        qroot.mkdir(parents=True, exist_ok=True)
        (qroot / "q.txt").write_text("donejob|echo 1\npendingjob|echo 2\n", encoding="utf-8")
        (qroot / "q.env").write_text(
            'export QUEUE_STATE="results/my queue"\n'
            'export QUEUE_LOGS="results/my logs"\n',
            encoding="utf-8",
        )
        st_dir = qroot / "results" / "my queue"
        lg_dir = qroot / "results" / "my logs"
        st_dir.mkdir(parents=True, exist_ok=True)
        lg_dir.mkdir(parents=True, exist_ok=True)
        (st_dir / "donejob.done").write_text("0\n", encoding="utf-8")
        (lg_dir / "donejob.log").write_text("line1\ndone_ok\n", encoding="utf-8")

        # 1. queue_extract 必须认出 donejob 已完成并拒绝迁移（不可误当成 pending）
        r_ext = self.agent.execute_op("queue_extract", {
            "root": str(qroot), "jobs": "q.txt", "names": ["donejob"],
        })
        self.assertFalse(r_ext.get("ok"), f"已完成任务 donejob 不应被误提取：{r_ext}")
        # 2. job_log 必须从带空格的 QUEUE_LOGS 目录正确读出日志
        r_log = self.agent.execute_op("job_log", {
            "root": str(qroot), "jobs": "q.txt", "job": "donejob", "lines": 20, "max_bytes": 4096,
        })
        self.assertTrue(r_log.get("ok"), r_log)
        self.assertIn("done_ok", (r_log.get("data") or {}).get("lines") or [])

    def test_agent_queue_move_ops_by_content(self):
        """#581：queue move 经 Agent 写目标、删源都按内容幂等：same_ok 整行一字不差已在的算写过、同名内容不同照拒；
        expect 只删一字不差的行、已不在的算删过、改过的不删；共享清单才用的剪行与写回不静默当成普通操作。"""
        qroot = self.work_dir / "projects" / "proj-mv"
        qroot.mkdir(parents=True, exist_ok=True)
        q = qroot / "q.txt"
        q.write_text("a|echo a\nb|echo b\n", encoding="utf-8")
        add = lambda items, **kw: self.agent.execute_op("queue_add", dict({"root": str(qroot), "jobs": "q.txt", "project": "proj-a", "items": items}, **kw))
        rm = lambda names, **kw: self.agent.execute_op("queue_rm", dict({"root": str(qroot), "jobs": "q.txt", "names": names}, **kw))
        r = add([{"name": "a", "line": "a|echo a"}, {"name": "c", "line": "c|echo c"}], same_ok=True)
        self.assertTrue(r.get("ok"), r)
        self.assertEqual((r["data"]["added"], r["data"]["already"]), (["c"], ["a"]))
        self.assertEqual(q.read_text(encoding="utf-8").count("a|echo a"), 1)
        r = add([{"name": "b", "line": "b|echo other"}], same_ok=True)
        self.assertEqual(r["data"]["code"], 409, r)
        r = add([{"name": "a", "line": "a|echo a"}])                              # 不带 same_ok：照旧按同名拒
        self.assertEqual(r["data"]["code"], 409, r)
        r = rm(["b"], expect={"b": "b|echo changed"})
        self.assertEqual(r["data"]["code"], 409, r)
        self.assertIn("b|echo b", q.read_text(encoding="utf-8"))
        r = rm(["b", "zz"], expect={"b": "b|echo b", "zz": "zz|echo z"})
        self.assertTrue(r.get("ok"), r)
        self.assertEqual((r["data"]["removed"], r["data"]["gone"]), (["b"], ["zz"]))
        r = self.agent.execute_op("queue_extract", {"root": str(qroot), "jobs": "q.txt", "names": ["a"], "cut": True})
        self.assertEqual(r["data"]["code"], 400, r)
        r = add([{"name": "d", "line": "d|echo d"}], restore=True)
        self.assertEqual(r["data"]["code"], 400, r)
        self.assertEqual(q.read_text(encoding="utf-8"), "a|echo a\nc|echo c\n")

    def test_sync_persists_all_backfill_events_and_usage_before_overview_consumes(self):
        """P2 回归：连续多批补传超过旧缓冲上限（3×200 条 events、4×900 条 usage）时，即使 overview 尚未消费也全部可靠落盘不丢一行。"""
        now = round(time.time())
        st = {"t": now, "running": [], "waiting": [], "queues": [], "info": {"gpus": [{"i": 0, "uuid": "G0"}]}}
        # 连续 3 批各 200 条 events = 600 条（超旧 400 上限）
        for batch in range(3):
            evs = [{"t": now - 1000 + batch * 200 + i, "kind": "wait", "msg": f"bf_ev_{batch}_{i}"} for i in range(200)]
            code, _ = self._req("POST", "/api/agent/sync", {"status": st, "clock": now, "events": evs}, token=self.agent_tok)
            self.assertEqual(code, 200)
        # 连续 4 批各 900 条 usage = 3600 条（超旧 3000 上限）
        for batch in range(4):
            us = [
                {"t0": now - 5000 + batch * 900 + i, "t1": now - 4900 + batch * 900 + i,
                 "name": f"bf_job_{batch}_{i}", "project": "proj-a", "root": "/tmp/r", "queue": "q.txt",
                 "rc": "0", "gpus": ["G0"]}
                for i in range(900)
            ]
            code, _ = self._req("POST", "/api/agent/sync", {"status": st, "clock": now, "usage": us}, token=self.agent_tok)
            self.assertEqual(code, 200)

        # 此时 overview.collect 一次都未运行，但 600 条 events 与 3600 条 usage 必须已完整落库
        from labmon import store as DB
        sd = O.state_dir()
        ev_lines = [ev for _, hstem, ev in DB.iter_records_merged(host="ag-node", include_hostlog=True) if hstem is not None]
        self.assertEqual(len(ev_lines), 600, f"未消费前应完整落库全部 600 条 events，实际 {len(ev_lines)}")
        us_rows = DB.query_usage(hosts=["ag-node"])
        self.assertEqual(len(us_rows), 3600, f"未消费前应完整落库全部 3600 条 usage，实际 {len(us_rows)}")

        # 随后 overview._host_entry 连续跑 2 轮，行数严格不变、零重复
        h = next(x for x in CF.active_hosts() if x["id"] == "ag-node")
        for _ in range(2):
            raw, err = AG.fetch_overview(h, t=now + 1)
            self.assertIsNone(err)
            O._host_entry(h, raw, err, False, None, sd, now + 1)
        self.assertEqual(len([ev for _, hstem, ev in DB.iter_records_merged(host="ag-node", include_hostlog=True) if hstem is not None]), 600)
        self.assertEqual(len(DB.query_usage(hosts=["ag-node"])), 3600)


class AgentMultiHostIsolationTest(unittest.TestCase):
    """混合多主机（集群 SSH + 公共 Agent + 普通用户私有 Agent）跨机历史裁剪与隐私隔离。"""

    def setUp(self):
        self.tmp, self.hosts = _isolated(self)
        fixtures.add_account("boss", "admin", "cli", person="BOSS")
        fixtures.add_account("alice", "user", "boss", person="ALICE")
        PJ.put_config("proj-boss", 'id = "proj-boss"\ntitle = "Boss"\n', {}, None, owner="boss")
        PJ.put_config("proj-alice", 'id = "proj-alice"\ntitle = "Alice"\n', {}, None, owner="alice")

    def test_hist_shared_privacy_between_public_and_private_agents(self):
        now = time.time()
        sd = O.state_dir()
        # 模拟集群 SSH 主机 srv-a 上有两个项目的历史用量
        O._keep_usage(sd, "srv-a", [
            {"t0": round(now - 300), "t1": round(now - 100), "name": "secret_job", "project": "proj-boss", "ram_peak": 10.0, "gpus": ["G0"], "rc": "0"},
            {"t0": round(now - 200), "t1": round(now - 50), "name": "alice_job", "project": "proj-alice", "ram_peak": 5.0, "gpus": ["G0"], "rc": "0"},
        ], now, {"G0": 0})
        projects = [{"id": "proj-boss", "lanes": []}, {"id": "proj-alice", "lanes": []}]

        priv_ag = CF.host_defaults({"id": "alice-pc", "transport": "agent", "owner": "alice", "users": ["alice"]})
        pub_ag = CF.host_defaults({"id": "lab-fixed", "transport": "agent", "users": ["alice"]})

        hp_priv = O._hist_payload(priv_ag, projects, now, {})
        self.assertIsNotNone(hp_priv)
        priv_projs = {r["project"] for r in hp_priv["rows"]}
        self.assertEqual(priv_projs, {"proj-alice"})
        self.assertNotIn("proj-boss", priv_projs)

        hp_pub = O._hist_payload(pub_ag, projects, now, {})
        self.assertIsNotNone(hp_pub)
        pub_projs = {r["project"] for r in hp_pub["rows"]}
        self.assertEqual(pub_projs, {"proj-boss", "proj-alice"})


class AgentWindowsPathValidationTest(unittest.TestCase):
    """Issue #413：出站 Agent 外部主机支持合法 Windows 盘符 data_root 与 python 路径，同时守住安全与 SSH 边界。"""

    def setUp(self):
        self.tmp, self.hosts = _isolated(self)
        fixtures.add_account("boss", "admin", "cli", person="BOSS")
        self.admin = U.Ident("boss", "admin", frozenset({"admin", "read", "project"}), "token", "k-boss")

    def test_agent_accepts_and_normalizes_windows_paths_and_roundtrips_hosts_toml(self):
        res = EH.add_external({
            "id": "win-pc",
            "label": "Windows 工作站",
            "transport": "agent",
            "platform_kind": "none",
            "data_root": r"c:\labmon-work\\",
            "python": r"c:\Python311\python.exe",
        }, self.admin)
        h = res["host"]
        self.assertEqual(h["data_root"], "C:/labmon-work")
        self.assertEqual(h["python"], "C:/Python311/python.exe")
        self.assertEqual(h["worker_home"], "C:/labmon-work/labmon")
        self.assertEqual(h["local_dir"], "C:/labmon-work/.tmp")

        # 盘符根目录保留 D:/ 且派生目录正常，支持 MSYS2 风格正斜杠 python 路径
        res2 = EH.edit_external("win-pc", {
            "data_root": "d:\\",
            "python": "C:/msys64/ucrt64/bin/python.exe",
        }, self.admin)
        h2 = res2["host"]
        self.assertEqual(h2["data_root"], "D:/")
        self.assertEqual(h2["python"], "C:/msys64/ucrt64/bin/python.exe")
        self.assertEqual(h2["worker_home"], "D:/labmon")
        self.assertEqual(h2["local_dir"], "D:/.tmp")

        # 重新从 hosts.toml 加载无拦截、字段一致
        loaded = next(x for x in CF.active_hosts() if x["id"] == "win-pc")
        self.assertEqual(loaded["data_root"], "D:/")
        self.assertEqual(loaded["python"], "C:/msys64/ucrt64/bin/python.exe")
        self.assertEqual(loaded["worker_home"], "D:/labmon")
        self.assertEqual(loaded["local_dir"], "D:/.tmp")

    def test_config_host_defaults_and_home_key_handle_windows_backslashes(self):
        h1 = CF.host_defaults({"id": "win-a", "transport": "agent", "standalone": True, "data_root": r"D:\labmon-work\\"})
        self.assertEqual(h1["worker_home"], "D:/labmon-work/labmon")
        self.assertEqual(h1["local_dir"], "D:/labmon-work/.tmp")
        h2 = CF.host_defaults({"id": "win-a", "transport": "agent", "standalone": True, "data_root": "d:/labmon-work"})
        self.assertEqual(CF.home_key(h1), CF.home_key(h2))
        h_root = CF.host_defaults({"id": "win-root", "transport": "agent", "standalone": True, "data_root": "D:\\"})
        self.assertEqual(h_root["worker_home"], "D:/labmon")
        self.assertEqual(h_root["local_dir"], "D:/.tmp")
        # 纯 POSIX 路径含符号链接/.. 时保持既有解析语义，不提前折叠
        h_posix = CF.host_defaults({"id": "posix-a", "ssh": "u@h", "data_root": "/mnt/alias/../work/"})
        self.assertEqual(h_posix["worker_home"], "/mnt/alias/../work/labmon")
        self.assertEqual(CF.home_key(h_posix), ("shared", "/mnt/alias/../work/labmon"))

    def test_agent_rejects_unsafe_windows_data_root_and_python(self):
        bad_roots = [
            "D:/labmon/../evil",
            r"C:\labmon\..\evil",
            "D:/labmon\nwork",
            "D:/labmon\x00work",
            "D:/lab<bad>",
            "D:/lab|bad",
            "D:/a:b",
            "C:relative",
            "C:",
            r"\\server\share\work",
        ]
        for dr in bad_roots:
            with self.subTest(data_root=dr):
                with self.assertRaises(U.Denied) as cm:
                    EH._norm_path(dr, "data_root", allow_win=True)
                self.assertEqual(cm.exception.code, 400)

        bad_pys = [
            r"C:\Python311\python.exe;calc",
            r"C:\Python311\python.exe && whoami",
            'C:\\Python311\\"python.exe"',
            "C:/Python311/'python.exe'",
            "C:/Python311/python.exe\nid",
            "C:/Python311/python.exe|cat",
            r"C:\Python311\\",
            "C:/",
            "C:python.exe",
            r"C:\a:b\python.exe",
            r"C:\Python311\..\evil.exe",
            r"\\server\share\python.exe",
        ]
        for py in bad_pys:
            with self.subTest(python=py):
                with self.assertRaises(U.Denied) as cm:
                    EH._norm_python(py, allow_win=True)
                self.assertEqual(cm.exception.code, 400)

    def test_ssh_host_keeps_posix_only_constraints(self):
        with self.assertRaises(U.Denied) as cm1:
            EH.add_external({
                "id": "ssh-box", "transport": "ssh", "ssh": "ubuntu@203.0.113.20",
                "data_root": "D:/labmon-work",
            }, self.admin)
        self.assertEqual(cm1.exception.code, 400)

        with self.assertRaises(U.Denied) as cm2:
            EH.add_external({
                "id": "ssh-box2", "transport": "ssh", "ssh": "ubuntu@203.0.113.21",
                "python": r"C:\Python311\python.exe",
            }, self.admin)
        self.assertEqual(cm2.exception.code, 400)

        # Agent 切回 SSH 时若未同步替换 Windows 路径也必须拦截
        EH.add_external({
            "id": "win-switch", "transport": "agent", "platform_kind": "none",
            "data_root": "D:/labmon-work", "python": "C:/Python311/python.exe",
        }, self.admin)
        with self.assertRaises(U.Denied) as cm3:
            EH.edit_external("win-switch", {
                "transport": "ssh", "ssh": "ubuntu@203.0.113.22",
            }, self.admin)
        self.assertEqual(cm3.exception.code, 400)
        ok = EH.edit_external("win-switch", {
            "transport": "ssh", "ssh": "ubuntu@203.0.113.22", "ssh_key": "system",
            "data_root": "~/.local/share/labmon/work", "python": "python3",
        }, self.admin)
        self.assertEqual(ok["host"]["transport"], "ssh")


class AgentTlsServerNameTest(unittest.TestCase):
    """Issue #416：Agent --tls-server-name / LABMON_TLS_SERVER_NAME 支持与严格 TLS 校验回归测试。"""

    def test_validate_tls_server_name(self):
        self.assertIsNone(LA._validate_tls_server_name(None))
        self.assertIsNone(LA._validate_tls_server_name("   "))
        self.assertEqual(LA._validate_tls_server_name("192.0.2.10"), "192.0.2.10")
        self.assertEqual(LA._validate_tls_server_name("board.example.test"), "board.example.test")
        self.assertEqual(LA._validate_tls_server_name("[::1]"), "::1")
        for bad in ("192.0.2.10\nfoo", "192.0.2.10\r", "host name", "a;b", "a[b]c", "[]"):
            with self.assertRaises(ValueError, msg=f"应拒绝非法 tls_server_name: {bad!r}"):
                LA._validate_tls_server_name(bad)

    def test_https_connection_overrides_server_hostname_without_weakening_tls(self):
        """验证 _HttpClient 使用 _ServerNameHTTPSHandler 透传 server_hostname 且严格保持 check_hostname=True。"""
        import ssl

        hc = LA._HttpClient(["https://127.0.0.1:8443"], "lma_dummy", tls_server_name="192.0.2.10")
        https_handlers = [h for h in hc._opener.handlers if isinstance(h, LA._ServerNameHTTPSHandler)]
        self.assertEqual(len(https_handlers), 1)
        h = https_handlers[0]
        self.assertEqual(h._tls_server_name, "192.0.2.10")
        self.assertTrue(h._context.check_hostname)
        self.assertEqual(h._context.verify_mode, ssl.CERT_REQUIRED)

        # 验证 connect() 将 server_hostname 传给 wrap_socket，且不修改上下文校验开关
        fake_sock = mock.Mock()
        fake_ctx = mock.Mock()
        fake_ctx.wrap_socket.return_value = "wrapped"
        conn = LA._ServerNameHTTPSConnection("127.0.0.1", 8443, context=fake_ctx, tls_server_name="192.0.2.10")
        with mock.patch.object(conn, "_create_connection", return_value=fake_sock):
            conn.connect()
        fake_ctx.wrap_socket.assert_called_once_with(fake_sock, server_hostname="192.0.2.10")
        self.assertEqual(conn.sock, "wrapped")

    def test_real_https_handshake_with_san_ip_override_and_strict_verify(self):
        """端到端真实 TLS 握手：监听 127.0.0.1、证书 SAN=192.0.2.10，仅当 --tls-server-name 匹配 SAN 且 CA 信任时通过。"""
        import http.server
        import shutil
        import ssl
        import subprocess
        import urllib.error

        openssl = shutil.which("openssl")
        if not openssl:
            self.skipTest("当前环境缺少 openssl，跳过真实 TLS 握手端到端测试")

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            ca_key = d / "ca.key"
            ca_crt = d / "ca.crt"
            srv_key = d / "srv.key"
            srv_csr = d / "srv.csr"
            srv_crt = d / "srv.crt"
            ext = d / "ext.cnf"
            ext.write_text(
                "basicConstraints=CA:FALSE\n"
                "keyUsage=digitalSignature,keyEncipherment\n"
                "extendedKeyUsage=serverAuth\n"
                "subjectAltName=IP:192.0.2.10\n",
                encoding="utf-8",
            )
            subprocess.run(
                [openssl, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                 "-keyout", str(ca_key), "-out", str(ca_crt), "-days", "1", "-subj", "/CN=labmon-test-ca"],
                check=True, capture_output=True,
            )
            subprocess.run(
                [openssl, "req", "-newkey", "rsa:2048", "-nodes",
                 "-keyout", str(srv_key), "-out", str(srv_csr), "-subj", "/CN=192.0.2.10"],
                check=True, capture_output=True,
            )
            subprocess.run(
                [openssl, "x509", "-req", "-in", str(srv_csr), "-CA", str(ca_crt), "-CAkey", str(ca_key),
                 "-CAcreateserial", "-out", str(srv_crt), "-days", "1", "-extfile", str(ext)],
                check=True, capture_output=True,
            )

            class _OkHandler(http.server.BaseHTTPRequestHandler):
                def do_GET(self):
                    body = b'{"ok": true}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *_args):
                    pass

            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _OkHandler)
            sctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            sctx.load_cert_chain(certfile=str(srv_crt), keyfile=str(srv_key))
            srv.socket = sctx.wrap_socket(srv.socket, server_side=True)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()
            try:
                base = f"https://127.0.0.1:{port}"
                # 1. 不指定 tls_server_name：按 127.0.0.1 校验必失败
                hc_plain = LA._HttpClient([base], "lma_test", ca_path=str(ca_crt))
                with self.assertRaises((urllib.error.URLError, ssl.SSLError)):
                    hc_plain.request("GET", "/ping", timeout=5.0)

                # 2. 指定匹配证书 SAN 的 tls_server_name：校验通过返回 200
                hc_ok = LA._HttpClient([base], "lma_test", ca_path=str(ca_crt), tls_server_name="192.0.2.10")
                code, data = hc_ok.request("GET", "/ping", timeout=5.0)
                self.assertEqual(code, 200)
                self.assertEqual(data, {"ok": True})

                # 3. 指定不匹配 SAN 的 tls_server_name：严格校验依然拒绝
                hc_bad = LA._HttpClient([base], "lma_test", ca_path=str(ca_crt), tls_server_name="192.0.2.99")
                with self.assertRaises((urllib.error.URLError, ssl.SSLError)):
                    hc_bad.request("GET", "/ping", timeout=5.0)
            finally:
                srv.shutdown()
                srv.server_close()

    def test_cli_env_and_install_forward_tls_server_name(self):
        """验证 CLI --tls-server-name / LABMON_TLS_SERVER_NAME 解析与 launchd/systemd 安装透传。"""
        import argparse
        import plistlib
        import subprocess

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            tf = d / "tok"
            tf.write_text("lma_demo\n", encoding="utf-8")

            # 1. CLI run：支持 --tls-server-name 与 LABMON_TLS_SERVER_NAME 环境变量
            captured = []

            def fake_agent_init(self_obj, urls, host_id, token, **kw):
                captured.append(kw)
                self_obj.sync_once = lambda: (True, 200)

            with mock.patch.object(LA.LabmonAgent, "__init__", fake_agent_init):
                rc1 = LA.main([
                    "run", "--url", "https://127.0.0.1:8443", "--host", "win-box",
                    "--token-file", str(tf), "--tls-server-name", "192.0.2.10", "--once",
                ])
                self.assertEqual(rc1, 0)
                with mock.patch.dict(os.environ, {"LABMON_TLS_SERVER_NAME": "192.0.2.20"}, clear=False):
                    rc2 = LA.main([
                        "run", "--url", "https://127.0.0.1:8443", "--host", "win-box",
                        "--token-file", str(tf), "--once",
                    ])
                self.assertEqual(rc2, 0)
            self.assertEqual(captured[0]["tls_server_name"], "192.0.2.10")
            self.assertEqual(captured[1]["tls_server_name"], "192.0.2.20")

            # 2. Linux systemd install 透传 --tls-server-name
            linux_home = d / "linux_home"
            linux_home.mkdir()
            args = argparse.Namespace(
                url="https://127.0.0.1:8443", host="ag-tls", token="lma_demo", token_file=None,
                ca=None, tls_server_name="192.0.2.10", data_root=str(d / "work"),
                worker_home=None, python=None, interval=15,
            )
            with mock.patch.object(LA.sys, "platform", "linux"), \
                    mock.patch.dict(os.environ, {"HOME": str(linux_home)}), \
                    mock.patch.object(LA.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")):
                self.assertEqual(LA._install_service(args), 0)
            unit_txt = (linux_home / ".config" / "systemd" / "user" / "labmon-agent-ag-tls.service").read_text(encoding="utf-8")
            self.assertIn('"--tls-server-name" "192.0.2.10"', unit_txt)

            # 3. macOS launchd install 透传 --tls-server-name
            mac_home = d / "mac_home"
            mac_home.mkdir()
            with mock.patch.object(LA.sys, "platform", "darwin"), \
                    mock.patch.dict(os.environ, {"HOME": str(mac_home)}), \
                    mock.patch.object(LA.os, "getuid", return_value=501, create=True), \
                    mock.patch.object(LA.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")):
                self.assertEqual(LA._install_service(args), 0)
            plist_path = mac_home / "Library" / "LaunchAgents" / "com.labmon.agent.ag-tls.plist"
            plist_obj = plistlib.loads(plist_path.read_bytes())
            prog_args = plist_obj["ProgramArguments"]
            self.assertIn("--tls-server-name", prog_args)
            self.assertEqual(prog_args[prog_args.index("--tls-server-name") + 1], "192.0.2.10")

    def test_agent_queue_new_external_runs_and_job_log_fence(self):
        """#422：Agent 端 _op_queue_new 严格复用 worker.pure.sensitive_root_reason（缺失时 fail-closed）、展开 external_runs，且 _op_job_log 严守项目+清单级外置围栏。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            dr = d / "work"
            dr.mkdir()
            repo = d / "repo"
            repo.mkdir()
            wh = dr / "labmon"
            ag = LA.LabmonAgent(["http://127.0.0.1:1"], "ag-mac", "lma_test", data_root=str(dr), worker_home=str(wh))
            ag.ensure_bundle = lambda *_a, **_kw: (True, "ok")

            # 0. 未同步 worker/ops.py（且独立运行无包可导入）时 fail-closed，不启用手写第二套黑名单
            with mock.patch.object(LA, "_load_worker_ops", return_value=None):
                r_nobundle = ag.execute_op("queue_new", {"root": str(repo), "jobs": "q.txt", "jobs_text": "", "env_text": ""})
            self.assertFalse(r_nobundle["ok"])
            self.assertEqual(r_nobundle["data"]["code"], 400)
            self.assertIn("worker.ops", r_nobundle["data"]["error"])

            # 安装真实的 worker/{pure,osutil,ops}.py 到 worker_home/worker/
            (wh / "worker").mkdir(parents=True, exist_ok=True)
            real_wdir = Path(LA.__file__).resolve().parent / "worker"
            for fn in ("pure.py", "osutil.py", "ops.py"):
                (wh / "worker" / fn).write_text((real_wdir / fn).read_text(encoding="utf-8"), encoding="utf-8")

            # 1. 敏感目录被唯一实现拦截
            r_bad = ag.execute_op("queue_new", {"root": "/etc", "jobs": "q.txt", "jobs_text": "", "env_text": ""})
            self.assertFalse(r_bad["ok"])
            self.assertEqual(r_bad["data"]["code"], 400)

            # 2. external_runs 展开写入绝对路径
            r_new = ag.execute_op("queue_new", {
                "root": str(repo),
                "jobs": "q.txt",
                "jobs_text": "j1 | echo ok\n",
                "env_text": "QUEUE_STATE=placeholder\nQUEUE_LOGS=placeholder\n",
                "external_runs": {
                    "data_root": str(dr),
                    "project": "pa",
                    "slug": "q_123456",
                    "fallback_env_text": "QUEUE_STATE=results/_queue_q\nQUEUE_LOGS=results/_logs_q\n",
                    "fallback_state": "results/_queue_q",
                    "fallback_logs": "results/_logs_q",
                },
            })
            self.assertTrue(r_new["ok"], r_new)
            exp_logs = str(dr / "runs" / "pa" / "q_123456" / "logs")
            self.assertEqual(r_new["data"]["queue_logs"], exp_logs)
            Path(exp_logs).mkdir(parents=True, exist_ok=True)
            (Path(exp_logs) / "j1.log").write_text("agent log ok\n", encoding="utf-8")

            # 3. job_log 仅在匹配 ext_run_rel 时放行本清单外置目录
            r_log = ag.execute_op("job_log", {"root": str(repo), "jobs": "q.txt", "job": "j1", "ext_run_rel": "runs/pa/q_123456"})
            self.assertTrue(r_log["ok"], r_log)
            self.assertEqual(r_log["data"]["lines"], ["agent log ok"])

            # 4. 跨项目越权：将空清单指向另一项目 runs/pb/other_999999，即使同在 data_root/runs/ 下也被 403 拒绝
            pb_st = dr / "runs" / "pb" / "other_999999" / "state"
            pb_lg = dr / "runs" / "pb" / "other_999999" / "logs"
            pb_st.mkdir(parents=True)
            pb_lg.mkdir(parents=True)
            (pb_st / "other_j.done").write_text("", encoding="utf-8")
            (pb_lg / "other_j.log").write_text("secret\n", encoding="utf-8")
            (repo / "q.txt").write_text("", encoding="utf-8")
            (repo / "q.env").write_text(f"QUEUE_STATE={pb_st}\nQUEUE_LOGS={pb_lg}\n", encoding="utf-8")
            r_cross = ag.execute_op("job_log", {"root": str(repo), "jobs": "q.txt", "job": "other_j", "ext_run_rel": "runs/pa/q_123456"})
            self.assertFalse(r_cross["ok"])
            self.assertEqual(r_cross["data"]["code"], 403)

            # 5. 篡改 QUEUE_LOGS 到 data_root/runs 之外时 403 拒绝
            (repo / "q.txt").write_text("j1 | echo ok\n", encoding="utf-8")
            evil = d / "evil"
            evil.mkdir()
            (evil / "j1.log").write_text("nope\n", encoding="utf-8")
            (repo / "q.env").write_text(f"QUEUE_STATE={dr}/runs/pa/q_123456/state\nQUEUE_LOGS={evil}\n", encoding="utf-8")
            r_deny = ag.execute_op("job_log", {"root": str(repo), "jobs": "q.txt", "job": "j1", "ext_run_rel": "runs/pa/q_123456"})
            self.assertFalse(r_deny["ok"])
            self.assertEqual(r_deny["data"]["code"], 403)

            # 6. Windows 含空格反斜杠路径经唯一 rewrite_queue_env 序列化为正斜杠，osutil.parse_dotenv 还原不触发 \r/\t 转义
            from labmon.worker import osutil as WOS, pure as WP
            win_st = r"C:\Users\Amy Smith\labmon-work\runs\pa\train_123456\state"
            win_lg = r"C:\Users\Amy Smith\labmon-work\runs\pa\train_123456\logs"
            env_txt, norm_st, norm_lg = WP.rewrite_queue_env("FOO=bar\nQUEUE_STATE=old\n", win_st, win_lg)
            self.assertEqual(norm_st, "C:/Users/Amy Smith/labmon-work/runs/pa/train_123456/state")
            self.assertEqual(norm_lg, "C:/Users/Amy Smith/labmon-work/runs/pa/train_123456/logs")
            parsed = WOS.parse_dotenv(env_txt)
            self.assertEqual(parsed["QUEUE_STATE"], norm_st)
            self.assertEqual(parsed["QUEUE_LOGS"], norm_lg)
            self.assertEqual(parsed["FOO"], "bar")


class AgentAutoRelaunchTest(unittest.TestCase):
    """出站 Agent 主机默认 worker=auto、重启后自动拉起 worker、冷却防抖与尊重 stopped/manual 标记（#445）。"""

    def setUp(self):
        self.tmp, self.hosts = _isolated(self)
        fixtures.add_account("boss", "admin", "cli", person="BOSS")
        self.admin = U.Ident("boss", "admin", frozenset(U.SCOPES), "session", "k1")

    def test_agent_defaults_to_auto_and_respects_manual(self):
        # 1. host_defaults 对未写 worker 的 Agent 主机默认补 auto，显式 manual 保留，SSH 主机不受影响
        self.assertEqual(CF.host_defaults({"id": "ag-old", "transport": "agent"}).get("worker"), "auto")
        self.assertEqual(CF.host_defaults({"id": "ag-man", "transport": "agent", "worker": "manual"}).get("worker"), "manual")
        self.assertIsNone(CF.host_defaults({"id": "ssh-1", "ssh": "u@host"}).get("worker"))

        # 2. exthost.add_external 添加 Agent 主机默认落盘 worker = "auto"
        EH.add_external({"id": "ag-new", "label": "Agent 新机", "transport": "agent"}, self.admin)
        raw_toml = self.hosts.read_text(encoding="utf-8")
        self.assertIn('worker = "auto"', raw_toml)

        # 3. 手动在 hosts.toml 改为 worker = "manual" 后，edit_external 修改其他字段不覆盖它
        self.hosts.write_text(raw_toml.replace('worker = "auto"', 'worker = "manual"'), encoding="utf-8")
        EH.edit_external("ag-new", {"label": "Agent 新机改名"}, self.admin)
        h_after = next(h for h in CF.active_hosts() if h["id"] == "ag-new")
        self.assertEqual(h_after.get("worker"), "manual")

    def test_reboot_relaunch_cooldown_and_stopped_or_manual_blocks(self):
        # 1. 老格式 Agent 主机（未显式写 worker）+ 显式 manual Agent 主机
        self.hosts.write_text(
            '[[hosts]]\nid = "ag-auto"\nlabel = "自动拉起机"\ntransport = "agent"\n'
            '[[hosts]]\nid = "ag-manual"\nlabel = "手动机"\ntransport = "agent"\nworker = "manual"\n',
            encoding="utf-8",
        )
        now = time.time()

        # 模拟宿主机重启后 Agent 自启上线：ag-auto 留有重启前已过期 status 且无 stopped；ag-manual 无 status 无 stopped
        AG.sync("ag-auto", {"clock": int(now), "status": {"t": int(now - CF.STALE_S - 60), "running": [], "external": [], "waiting": []}, "stopped": None}, t=now)
        AG.sync("ag-manual", {"clock": int(now), "status": None, "stopped": None}, t=now)

        snap = O.collect([])
        by_id = {h["id"]: h for h in snap["hosts"]}
        self.assertTrue(by_id["ag-auto"]["auto"])
        self.assertFalse(by_id["ag-auto"].get("worker_up"))
        self.assertTrue(CF.relaunch_state(by_id["ag-auto"])["can_relaunch"])
        self.assertFalse(by_id["ag-manual"]["auto"])
        self.assertEqual(CF.relaunch_state(by_id["ag-manual"])["code"], "not_auto")

        # 2. overview.relaunch 走 workerctl.run_out("start") -> AG.dispatch("worker_start")，仅拉起 ag-auto，不拉 ag-manual
        dispatched: list[tuple[str, str, dict]] = []

        def fake_dispatch(hid, op, payload=None, **kw):
            dispatched.append((hid, op, payload or {}))
            return {"ok": True, "rc": 0, "out": "worker：运行中 (pid 12345)\n"}

        with mock.patch.object(AG, "dispatch", side_effect=fake_dispatch), \
             mock.patch.object(AG, "_bundle_sha", return_value="sha-test"):
            msgs = O.relaunch(snap)
            self.assertEqual(len(msgs), 1)
            self.assertEqual([(d[0], d[1]) for d in dispatched], [("ag-auto", "worker_start")])
            # 冷却防抖：RELAUNCH_GAP 内再次巡检不重复触发
            msgs2 = O.relaunch(snap)
            self.assertEqual(msgs2, [])
            self.assertEqual(len(dispatched), 1)

        # 3. 写入 manual:* stopped 标记并清除冷却后，重启/巡检绝不误拉起
        O.clear_relaunch("ag-auto")
        t2 = time.time()
        AG.sync("ag-auto", {"clock": int(t2), "status": None, "stopped": "manual:2026-12-02 10:00:00"}, t=t2)
        snap_stop = O.collect([])
        h_stop = next(h for h in snap_stop["hosts"] if h["id"] == "ag-auto")
        self.assertTrue(h_stop["stopped_blocks"])
        self.assertEqual(CF.relaunch_state(h_stop)["code"], "manual_stopped")
        with mock.patch.object(AG, "dispatch", side_effect=fake_dispatch):
            self.assertEqual(O.relaunch(snap_stop), [])
            self.assertEqual(len(dispatched), 1)

    def test_slow_worker_alive_not_relaunched(self):
        # #599：Agent 主机 worker 活着、这一轮慢——Agent 状态过期时核实进程在（worker_alive），经 sync → overview.collect → relaunch 不派 worker_start；
        # 核实不在照旧派；旧版 Agent 不带字段（None）行为同改前
        self.hosts.write_text('[[hosts]]\nid = "ag-slow"\nlabel = "慢机"\ntransport = "agent"\n', encoding="utf-8")
        now = time.time()
        stale_st = {"t": int(now - CF.STALE_S - 120), "running": [], "external": [], "waiting": []}
        dispatched: list[str] = []

        def fake_dispatch(hid, op, payload=None, **kw):
            dispatched.append(op)
            return {"ok": True, "rc": 0, "out": "worker：运行中 (pid 12345)\n"}

        def snap_for(alive):
            body = {"clock": int(now), "status": stale_st, "stopped": None}
            if alive is not None:
                body["worker_alive"] = alive
            AG.sync("ag-slow", body, t=now)
            return next(h for h in O.collect([])["hosts"] if h["id"] == "ag-slow")

        e = snap_for(True)
        self.assertEqual((e["worker_up"], e["worker_alive"], e["worker_slow"]), (False, True, True))
        self.assertEqual(CF.relaunch_state(e)["code"], "slow")
        with mock.patch.object(AG, "dispatch", side_effect=fake_dispatch), mock.patch.object(AG, "_bundle_sha", return_value="sha-test"):
            msgs = O.relaunch({"hosts": [e]})
            self.assertEqual(dispatched, [])
            self.assertIn("worker 在但这一轮慢", msgs[0])
            for alive in (False, None):
                O.clear_relaunch("ag-slow")
                e = snap_for(alive)
                self.assertEqual((e["worker_alive"], e["worker_slow"]), (alive, False))
                O.relaunch({"hosts": [e]})
            self.assertEqual(dispatched, ["worker_start", "worker_start"])

    def test_agent_client_checks_alive_only_when_stale(self):
        # #599：Agent 客户端只在状态过了看板下发的 worker_stale 时才起 labmon_worker.py ls 核实，至多 ALIVE_CHECK_S 一次；状态新鲜、没收到探针规格不查
        ag = LA.LabmonAgent(["https://127.0.0.1:8765"], "ag-x", "lma_test", worker_home=str(self.tmp / "wh"))
        calls = []
        with mock.patch.object(ag, "_worker_running", side_effect=lambda: calls.append(1) or True):
            now = time.time()
            self.assertIsNone(ag._stale_alive({"t": now - 999}))                       # 还没收到探针规格
            ag._probe_spec = {"worker_stale": CF.STALE_S}
            self.assertIsNone(ag._stale_alive({"t": now - 10}))                        # 新鲜
            self.assertIsNone(ag._stale_alive(None))
            self.assertTrue(ag._stale_alive({"t": now - 999}))
            self.assertTrue(ag._stale_alive({"t": now - 999}))                         # 60 秒内沿用上次结果
            self.assertEqual(len(calls), 1)
            ag._alive_chk = (now - LA.ALIVE_CHECK_S - 1, True)
            ag._stale_alive({"t": now - 999})
            self.assertEqual(len(calls), 2)
        self.assertFalse(ag._worker_running())                                         # 没装 worker：不在

    def test_agent_op_worker_stop_writes_stopped_even_when_uninstalled(self):
        wh = self.tmp / "wh"
        wh.mkdir(parents=True, exist_ok=True)
        ag = LA.LabmonAgent(["https://127.0.0.1:8765"], "ag-stop", "lma_test", worker_home=str(wh))
        res = ag._op_worker_stop({"worker_home": str(wh)})
        self.assertTrue(res["ok"])
        sf = wh / "hosts" / "ag-stop" / "stopped"
        self.assertTrue(sf.is_file())
        self.assertTrue(sf.read_text(encoding="utf-8").strip().startswith("manual:"))


class AgentWindowsNoWindowTest(unittest.TestCase):
    """Issue #480：Agent Windows 静默子进程与 pythonw.exe 无 stderr 防护测试。"""

    def test_no_window_kwargs_and_log_without_stderr(self):
        with mock.patch.object(LA.os, "name", "nt"):
            self.assertEqual(LA._no_window_kwargs(), {"creationflags": 0x08000000})
        with mock.patch.object(LA.os, "name", "posix"):
            self.assertEqual(LA._no_window_kwargs(), {})

        # pythonw.exe 模式下 sys.stderr 可能为 None，_log 不得抛 AttributeError
        with mock.patch.object(LA.sys, "stderr", None):
            LA._log("silent test under pythonw")

        class _BrokenErr:
            def write(self, _s):
                raise OSError("bad fd")

            def flush(self):
                raise OSError("bad fd")

        with mock.patch.object(LA.sys, "stderr", _BrokenErr()):
            LA._log("broken stderr safe")

    def test_windows_runtime_subprocess_calls_pass_create_no_window(self):
        with tempfile.TemporaryDirectory() as td:
            wh = Path(td) / "wh"
            wh.mkdir(parents=True, exist_ok=True)
            (wh / "probe.py").write_text("print('{}')\n", encoding="utf-8")
            (wh / "labmon_worker.py").write_text("print('ok')\n", encoding="utf-8")
            ag = LA.LabmonAgent(["https://127.0.0.1:8765"], "win-ag", "lma_test", data_root=td, worker_home=str(wh))

            run_calls = []
            chk_calls = []

            def fake_run(cmd, **kw):
                run_calls.append((list(cmd), dict(kw)))
                r = mock.Mock()
                r.returncode = 0
                r.stderr = ""
                if len(cmd) >= 3 and str(cmd[1]).endswith("probe.py"):
                    r.stdout = '{"t": 1, "host": "win-ag"}\n'
                elif len(cmd) >= 3 and cmd[2] == "ls":
                    # 首次 if_missing 的 r_ls 返回未运行，后续 r_chk 返回运行中，覆盖 _op_worker_start 全部 3 处 subprocess.run
                    r.stdout = "" if len(run_calls) == 2 else "worker：运行中 (pid 1234)\n"
                else:
                    r.stdout = "ok\n"
                return r

            def fake_check_output(cmd, **kw):
                chk_calls.append((list(cmd), dict(kw)))
                return "RTX 4090, 24564 MiB\n"

            with mock.patch.object(LA.os, "name", "nt"), \
                 mock.patch.object(LA.subprocess, "run", side_effect=fake_run), \
                 mock.patch.object(LA.subprocess, "check_output", side_effect=fake_check_output), \
                 mock.patch.object(LA.shutil, "which", return_value=r"C:\Windows\System32\nvidia-smi.exe"), \
                 mock.patch.object(LA.time, "sleep", return_value=None):
                # 1) _run_probe_spec
                out = ag._run_probe_spec({"mounts": []})
                self.assertEqual(out, {"t": 1, "host": "win-ag"})
                # 2) _collect_meta (nvidia-smi check_output)
                meta = ag._collect_meta()
                self.assertEqual(meta["gpus"], ["RTX 4090, 24564 MiB"])
                # 3-5) _op_worker_start (if_missing: r_ls, run --daemon, r_chk)
                res_start = ag._op_worker_start({"deploy": "if_missing", "worker_home": str(wh)})
                self.assertTrue(res_start["ok"], res_start)
                # 6) _op_worker_stop
                res_stop = ag._op_worker_stop({"worker_home": str(wh)})
                self.assertTrue(res_stop["ok"], res_stop)
                # 7) _op_worker_cmd
                res_cmd = ag._op_worker_cmd({"sub": "ls", "worker_home": str(wh)})
                self.assertTrue(res_cmd["ok"], res_cmd)
                # 8) _op_override
                res_ovr = ag._op_override({"action": "add", "kind": "pause", "target": "p1", "worker_home": str(wh)})
                self.assertTrue(res_ovr["ok"], res_ovr)

            # 合计 7 处 subprocess.run + 1 处 subprocess.check_output = 8 处全部携带 CREATE_NO_WINDOW
            self.assertEqual(len(run_calls), 7)
            self.assertEqual(len(chk_calls), 1)
            for cmd, kw in run_calls + chk_calls:
                self.assertEqual(kw.get("creationflags"), 0x08000000, f"未传 CREATE_NO_WINDOW：{cmd}")


class AgentWorkerHandoffTest(unittest.TestCase):
    """#686：--replace 拉起时新 worker 等旧的做完这一轮、退出后才写 worker.pid；核对按 pid 文件换成新 PID 为准，与 workerctl 同一口径。"""

    def _start(self, td: str, handoff_after: int | None) -> tuple[dict, int]:
        """旧 worker PID 100 在跑；run 让旧的退出、删 pid 文件，第 handoff_after 次 sleep 时新 worker（PID 200）写 pid（None：一直不交接）。"""
        wh = Path(td) / "wh"
        hdir = wh / "hosts" / "win-ag"
        hdir.mkdir(parents=True)
        (wh / "labmon_worker.py").write_text("# worker\n", encoding="utf-8")
        pidf = hdir / "worker.pid"
        pidf.write_text("100", encoding="utf-8")
        ag = LA.LabmonAgent(["https://127.0.0.1:8765"], "win-ag", "lma_test", data_root=td, worker_home=str(wh))
        sleeps = []

        def fake_run(cmd, **kw):
            r = mock.Mock(returncode=0, stderr="")
            if cmd[2] == "ls":
                p = pidf.read_text(encoding="utf-8").strip() if pidf.exists() else ""
                r.stdout = f"worker：运行中 PID {p}（状态 12-04 10:00:00）\n" if p else "worker：未运行\n"
            else:
                if handoff_after is not None:
                    pidf.unlink()
                r.stdout = ""
            return r

        def fake_sleep(s):
            sleeps.append(s)
            if handoff_after is not None and len(sleeps) == handoff_after:
                pidf.write_text("200", encoding="utf-8")

        with mock.patch.object(ag, "ensure_bundle", return_value=(True, "")), \
                mock.patch.object(LA.subprocess, "run", side_effect=fake_run), \
                mock.patch.object(LA.time, "sleep", side_effect=fake_sleep):
            return ag._op_worker_start({"worker_home": str(wh)}), len(sleeps)

    def test_handoff_gap_waits_for_new_pid(self):
        with tempfile.TemporaryDirectory() as td:
            res, n = self._start(td, handoff_after=2)
        self.assertTrue(res["ok"], res)
        self.assertIn("PID 200", res["out"])

    def test_old_pid_still_running_is_failure(self):
        with tempfile.TemporaryDirectory() as td:
            res, n = self._start(td, handoff_after=None)
        self.assertFalse(res["ok"], res)
        self.assertEqual(res["rc"], 3)
        self.assertIn("旧 worker（PID 100）", res["error"])
        self.assertEqual(n, LA.START_WAIT_S + 1)        # 每秒看一次 pid 文件，等满后再隔 START_CHECK_S 看 ls


class AgentSyncWakePrecisionTest(unittest.TestCase):
    """Issue #542：Agent 周期 sync 仅在状态跃迁时精确唤醒 overview 与对应项目，例行心跳不触发全量唤醒。"""

    def setUp(self):
        self.tmp, self.hosts = _isolated(self)
        fixtures.add_account("boss", "admin", "cli", person="BOSS")
        self.admin = U.Ident("boss", "admin", frozenset(U.SCOPES), "session", "k1")
        EH.add_external({
            "id": "ag-wake",
            "label": "Agent 唤醒测试机",
            "transport": "agent",
            "platform_kind": "none",
            "data_root": str(self.tmp / "work"),
        }, self.admin)

        self.root_a = self.tmp / "work" / "proj_a"
        self.root_b = self.tmp / "work" / "proj_b"
        PJ.put_config("proj-a", (
            'id = "proj-a"\ntitle = "A"\n'
            '[[hosts]]\nid = "ag-wake"\n'
            '[[hosts.checks]]\nid = "ka"\nlabel = "保活"\ncmd = "echo ok-a"\n'
            '[[queues]]\nid = "q_main"\nhost = "ag-wake"\n'
            f'root = "{self.root_a}"\njobs = "queues/train.txt"\n'
            '[[queues]]\nid = "auto"\nhost = "ag-wake"\n'
            f'root = "{self.root_a}"\njobs = "queues/auto_*.txt"\n'
        ), {}, None, owner="boss")
        PJ.put_config("proj-b", (
            'id = "proj-b"\ntitle = "B"\n'
            '[[hosts]]\nid = "ag-wake"\n'
            '[[hosts.checks]]\nid = "ka"\nlabel = "保活"\ncmd = "echo ok-b"\n'
            '[[queues]]\nid = "q_main"\nhost = "ag-wake"\n'
            f'root = "{self.root_b}"\njobs = "queues/train.txt"\n'
        ), {}, None, owner="boss")

        self.cfg_a = PJ.load_cfg("proj-a")
        self.cfg_b = PJ.load_cfg("proj-b")
        host_a = next(h for h in self.cfg_a["hosts"] if h["id"] == "ag-wake")
        host_b = next(h for h in self.cfg_b["hosts"] if h["id"] == "ag-wake")
        self.spec_a = C.probe_spec(self.cfg_a, host_a)
        self.spec_b = C.probe_spec(self.cfg_b, host_b)
        AG.register_probe_spec("ag-wake", "proj-a", self.spec_a)
        AG.register_probe_spec("ag-wake", "proj-b", self.spec_b)

        self.qa_mid = AG._merged_queue_id(self.spec_a["queues"][0])
        self.qa_glob_mid = AG._merged_queue_id(self.spec_a["queues"][1])
        self.qb_mid = AG._merged_queue_id(self.spec_b["queues"][0])
        self.ca_mid = AG._merged_check_id(self.spec_a["checks"][0])
        self.cb_mid = AG._merged_check_id(self.spec_b["checks"][0])

    def _base_status(self, now: float, *, running=None, queues=None) -> dict:
        return {
            "t": round(now),
            "info": {"cpu_used": 1.5, "gpus": [{"i": 0, "uuid": "GPU-0", "util": 10}]},
            "running": running if running is not None else [
                {"project": "proj-a", "root": str(self.root_a), "queue": "queues/train.txt", "name": "job1", "t0": 1000},
            ],
            "queues": queues if queues is not None else [
                {"project": "proj-a", "root": str(self.root_a), "jobs": "queues/train.txt", "empty": False, "sleeping": False},
                {"project": "proj-b", "root": str(self.root_b), "jobs": "queues/train.txt", "empty": True, "sleeping": False},
            ],
            "external": [],
            "waiting": [],
        }

    def _base_probe(self, now: float, *, util: float = 20.0, log_line: str = "step 1", qa_patch: dict | None = None,
                    qb_patch: dict | None = None, glob_queues: dict | None = None,
                    ca_state: str = "ok", cb_state: str = "ok", cb_out: str = "running 1") -> dict:
        qa = {
            "_key": f"{self.root_a}|queues/train.txt",
            "jobs": [{"name": "job1", "est_min": 10.0, "cmd": "echo 1"}, {"name": "job2", "est_min": 10.0, "cmd": "echo 2"}],
            "marks": {"job0.done": now - 300},
            "current": [{"name": "job1", "alive": True, "stopped": False, "progress_line": f"PROGRESS 1/10 ({log_line})",
                         "last_line": log_line, "log_mtime": now}],
            "paused": None,
            "lock_alive": True,
            "sleeping": False,
            "activity": now,
            "log_tail": [f"line {log_line}"],
            "worker": {"wait": None, "held": None, "dep": None, "head": None, "stuck": None, "sleeping": False,
                       "plan": {"job2": {"t0": now + 10, "t1": now + 600}}, "dur": {"job2": {"min": 10}}},
        }
        if qa_patch:
            qa.update(qa_patch)
        qb = {
            "_key": f"{self.root_b}|queues/train.txt",
            "jobs": [{"name": "b1", "est_min": 5.0, "cmd": "echo b"}],
            "marks": {"b1.done": now - 500},
            "current": [],
            "paused": None,
            "lock_alive": False,
            "sleeping": False,
            "activity": now - 500,
            "log_tail": [],
            "worker": {"wait": None, "held": None, "dep": None, "head": None, "stuck": None, "sleeping": False},
        }
        if qb_patch:
            qb.update(qb_patch)
        qs = {self.qa_mid: qa, self.qb_mid: qb}
        if glob_queues:
            qs.update(glob_queues)
        return {
            "t": now,
            "host": "ag-wake",
            "gpu": [{"index": 0, "util": util, "mem_used": 1000 + util, "mem_total": 24576, "temp": 40 + util / 10}],
            "gpu_procs": [],
            "cgroup": {"cpu_usage_ns": int(now * 1e6), "cpu_quota": 4.0, "mem_rss": int(1e9 + util * 1024)},
            "loadavg": [util / 10, 0.5, 0.4],
            "mounts": {},
            "checks": [
                {"id": self.ca_mid, "state": ca_state, "out": "ok", "detail": [f"ts={now}"]},
                {"id": self.cb_mid, "state": cb_state, "out": cb_out, "detail": [f"ts={now}"]},
            ],
            "queues": qs,
        }

    def test_sync_routine_heartbeat_quiet_and_state_transitions_precise(self):
        t = 1700000000.0
        with mock.patch.object(AG, "_bundle_sha", return_value=None):
            # 1. 首次 sync（离线恢复，暂未携带 probe）：唤醒 overview 和所有已登记项目
            _, w_ov, w_ps = AG.sync("ag-wake", {"clock": int(t), "status": self._base_status(t), "probe": None}, t=t)
            self.assertTrue(w_ov)
            self.assertEqual(w_ps, {"proj-a", "proj-b"})

            # 2. 首次拿到 probe（prev_probe is None and probe is not None）：唤醒全部关联项目，status 未变不唤醒 overview
            t += 15
            _, w_ov, w_ps = AG.sync("ag-wake", {"clock": int(t), "status": self._base_status(t), "probe": self._base_probe(t)}, t=t)
            self.assertFalse(w_ov)
            self.assertEqual(w_ps, {"proj-a", "proj-b"})

            # 3. 连续例行 15s 心跳：GPU/显存/温度/cgroup/loadavg/进度行/日志行/plan/check.out 全都在变，但无离散状态跃迁
            for i in range(4):
                t += 15
                _, w_ov, w_ps = AG.sync("ag-wake", {
                    "clock": int(t),
                    "status": self._base_status(t),
                    "probe": self._base_probe(t, util=30.0 + i * 17.5, log_line=f"iter={i}", cb_out=f"hb {i}"),
                }, t=t)
                self.assertFalse(w_ov, f"例行心跳第 {i} 轮不应唤醒 overview")
                self.assertEqual(w_ps, set(), f"例行心跳第 {i} 轮不应唤醒任何项目：{w_ps}")

            # 4. 任务“一进一出”长度不变（running 长度仍为 1，但 job1 换成了 job2）：必须唤醒 overview 与 proj-a，不唤醒 proj-b
            t += 15
            st_swap = self._base_status(t, running=[
                {"project": "proj-a", "root": str(self.root_a), "queue": "queues/train.txt", "name": "job2", "t0": 1060},
            ])
            _, w_ov, w_ps = AG.sync("ag-wake", {
                "clock": int(t), "status": st_swap, "probe": self._base_probe(t),
            }, t=t)
            self.assertTrue(w_ov)
            self.assertEqual(w_ps, {"proj-a"})

            # 5. events / usage 增量仅唤醒对应项目；主机级无 project 事件只唤醒 overview
            t += 15
            _, w_ov, w_ps = AG.sync("ag-wake", {
                "clock": int(t), "status": st_swap, "probe": self._base_probe(t),
                "events": [{"t": int(t), "kind": "start", "msg": "host ping"}],
            }, t=t)
            self.assertTrue(w_ov)
            self.assertEqual(w_ps, set())

            t += 15
            _, w_ov, w_ps = AG.sync("ag-wake", {
                "clock": int(t), "status": st_swap, "probe": self._base_probe(t),
                "usage": [{"t0": int(t - 60), "t1": int(t), "name": "b1", "project": "proj-b"}],
            }, t=t)
            self.assertTrue(w_ov)
            self.assertEqual(w_ps, {"proj-b"})

            # 6. status.queues 长度不变但 proj-b 队列 paused 变化：唤醒 overview 与 proj-b
            t += 15
            st_qpause = self._base_status(t, running=st_swap["running"], queues=[
                {"project": "proj-a", "root": str(self.root_a), "jobs": "queues/train.txt", "empty": False, "sleeping": False},
                {"project": "proj-b", "root": str(self.root_b), "jobs": "queues/train.txt", "paused": "manual", "empty": True, "sleeping": False},
            ])
            _, w_ov, w_ps = AG.sync("ag-wake", {
                "clock": int(t), "status": st_qpause, "probe": self._base_probe(t),
            }, t=t)
            self.assertTrue(w_ov)
            self.assertEqual(w_ps, {"proj-b"})

            # 7. probe 中 proj-a 队列非指标状态跃迁（done 标记新增、paused、通配符新清单）均只唤醒 proj-a
            t += 15
            p_done = self._base_probe(t, qa_patch={"marks": {"job0.done": t - 300, "job1.done": t}})
            _, w_ov, w_ps = AG.sync("ag-wake", {"clock": int(t), "status": st_qpause, "probe": p_done}, t=t)
            self.assertFalse(w_ov)
            self.assertEqual(w_ps, {"proj-a"})

            t += 15
            p_glob = self._base_probe(t, qa_patch={"marks": {"job0.done": t - 300, "job1.done": t}}, glob_queues={
                f"{self.qa_glob_mid}:auto_1": {
                    "jobs": [{"name": "g1", "est_min": 5.0, "cmd": "echo g1"}],
                    "marks": {}, "current": [], "paused": None, "lock_alive": False, "sleeping": False,
                },
            })
            _, w_ov, w_ps = AG.sync("ag-wake", {"clock": int(t), "status": st_qpause, "probe": p_glob}, t=t)
            self.assertFalse(w_ov)
            self.assertEqual(w_ps, {"proj-a"})

            # 8. probe 中 proj-b 自定义检查 state 跃迁（ok -> fail）：只唤醒 proj-b
            t += 15
            p_chk = self._base_probe(t, qa_patch={"marks": {"job0.done": t - 300, "job1.done": t}}, glob_queues={
                f"{self.qa_glob_mid}:auto_1": {
                    "jobs": [{"name": "g1", "est_min": 5.0, "cmd": "echo g1"}],
                    "marks": {}, "current": [], "paused": None, "lock_alive": False, "sleeping": False,
                },
            }, cb_state="fail")
            _, w_ov, w_ps = AG.sync("ag-wake", {"clock": int(t), "status": st_qpause, "probe": p_chk}, t=t)
            self.assertFalse(w_ov)
            self.assertEqual(w_ps, {"proj-b"})

            # 9. 离线恢复（超过 AGENT_STALE_S 后再次 sync）：唤醒 overview 与全部项目
            t += AG.AGENT_STALE_S + 20
            _, w_ov, w_ps = AG.sync("ag-wake", {"clock": int(t), "status": st_qpause, "probe": p_chk}, t=t)
            self.assertTrue(w_ov)
            self.assertEqual(w_ps, {"proj-a", "proj-b"})


class AgentSyncPayloadAndGzipTest(unittest.TestCase):
    """Issue #571：放宽 sync 上限至 16 MiB、支持安全限额 gzip 解压、Agent 自动压缩与防永久 413 死锁。"""

    def setUp(self):
        self.tmp, self.hosts = _isolated(self)
        self.srv = fixtures.board(self, scopes=("admin", "project", "read"))
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

        self.work_dir = self.tmp / "ag_work"
        self.wh_dir = self.work_dir / "labmon"
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.wh_dir.mkdir(parents=True, exist_ok=True)
        admin = U.Ident("boss", "admin", frozenset({"admin", "read", "project"}), "token", "k-boss")
        res = EH.add_external({
            "id": "ag-big",
            "label": "大探针测试机",
            "transport": "agent",
            "platform_kind": "none",
            "data_root": str(self.work_dir),
        }, admin)
        self.agent_tok = res["agent_token"]

    def _raw_post(self, path: str, data: bytes, *, headers: dict | None = None):
        import urllib.error
        import urllib.request
        hdrs = {
            "Authorization": f"Bearer {self.agent_tok}",
            "Accept": "application/json",
            "Content-Type": "application/json",
        }
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(self.url + path, data=data, headers=hdrs, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                raw = r.read().decode("utf-8", "replace")
                return r.status, json.loads(raw)
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace") if e.fp else ""
            try:
                return e.code, json.loads(raw)
            except ValueError:
                return e.code, raw

    def test_plain_sync_over_2mib_returns_200(self):
        # 超过旧 2 MiB 上限（约 2.5 MiB）的明文 sync 必须正常返回 200，确保未升级旧 Agent 立刻恢复
        self.assertEqual(AG.SYNC_MAX_BYTES, 16 * 1024 * 1024)
        big_probe = {"queues": {"q1": {"blob": "x" * (2500 * 1024)}}}
        raw = json.dumps({"clock": int(time.time()), "status": {"t": int(time.time())}, "probe": big_probe}).encode("utf-8")
        self.assertGreater(len(raw), 2 * 1024 * 1024)
        code, resp = self._raw_post("/api/agent/sync", raw)
        self.assertEqual(code, 200, resp)
        self.assertTrue(resp.get("ok"))

    def test_gzip_sync_and_ack_valid_zip_bomb_corrupt_and_unsupported(self):
        import gzip as _gzip

        # 1. 合法 gzip（大小写不敏感且带空白）正常解压返回 200
        payload = {"clock": int(time.time()), "status": {"t": int(time.time())}, "probe": {"pad": "a" * (128 * 1024)}}
        gz = _gzip.compress(json.dumps(payload).encode("utf-8"), compresslevel=6)
        code, resp = self._raw_post("/api/agent/sync", gz, headers={"Content-Encoding": "  GZIP "})
        self.assertEqual(code, 200, resp)
        self.assertTrue(resp.get("ok"))

        # 2. /api/agent/ack 同样支持 gzip 解压
        ack_gz = _gzip.compress(json.dumps({"cmd_id": "missing-id", "ok": True, "rc": 0, "out": "ok"}).encode("utf-8"))
        code, resp = self._raw_post("/api/agent/ack", ack_gz, headers={"Content-Encoding": "gzip"})
        self.assertEqual(code, 200, resp)

        # 3. zip bomb：压缩体远小于限额，但解压后超过 limit，必须立即返回 413
        bomb_raw = json.dumps({"clock": int(time.time()), "pad": "0" * (256 * 1024)}).encode("utf-8")
        bomb_gz = _gzip.compress(bomb_raw, compresslevel=9)
        self.assertLess(len(bomb_gz), 16 * 1024)
        with mock.patch.object(AG, "SYNC_MAX_BYTES", 32 * 1024):
            code, resp = self._raw_post("/api/agent/sync", bomb_gz, headers={"Content-Encoding": "gzip"})
            self.assertEqual(code, 413, resp)

        # 4. 损坏 / 截断 / 空 gzip 必须返回 400
        for bad in (b"not-a-gzip-stream", gz[:12], b""):
            code, resp = self._raw_post("/api/agent/sync", bad, headers={"Content-Encoding": "gzip"})
            self.assertEqual(code, 400, f"bad={bad!r} -> {code} {resp}")

        # 5. 不支持的 Content-Encoding 返回 415
        code, resp = self._raw_post("/api/agent/sync", b"{}", headers={"Content-Encoding": "br"})
        self.assertEqual(code, 415, resp)

        # 6. 过多串联 gzip 成员（防 O(N^2) 成员拆分 DoS）返回 400
        many_members = b"".join(_gzip.compress(b" ") for _ in range(SV._GZIP_MAX_MEMBERS + 1))
        code, resp = self._raw_post("/api/agent/sync", many_members, headers={"Content-Encoding": "gzip"})
        self.assertEqual(code, 400, resp)

    def test_agent_client_auto_gzip_and_fallback_to_plain(self):
        import gzip as _gzip
        from http.server import BaseHTTPRequestHandler, HTTPServer

        # 1. 对新服务端：超过 64 KiB 自动发 gzip，小载荷明文发送
        seen_enc: list[str | None] = []
        orig_do_post = SV.Handler.do_POST

        def _spy_post(handler):
            if handler.path == "/api/agent/sync":
                seen_enc.append(handler.headers.get("Content-Encoding"))
            return orig_do_post(handler)

        hc = LA._HttpClient([self.url], self.agent_tok)
        with mock.patch.object(SV.Handler, "do_POST", _spy_post):
            c_small, _ = hc.request("POST", "/api/agent/sync", body={"clock": 1, "status": {}})
            self.assertEqual(c_small, 200)
            c_big, _ = hc.request(
                "POST", "/api/agent/sync", body={"clock": 2, "status": {}, "probe": {"pad": "z" * (96 * 1024)}},
            )
            self.assertEqual(c_big, 200)
        self.assertEqual(seen_enc, [None, "gzip"])

        # 2. 对不支持 gzip 的旧服务端（收到 gzip 回 400 或 415）：自动禁用 gzip 并明文重试成功
        for reject_code in (400, 415):
            calls: list[tuple[str | None, int]] = []

            class _LegacyHandler(BaseHTTPRequestHandler):
                def do_POST(self):
                    enc = self.headers.get("Content-Encoding")
                    n = int(self.headers.get("Content-Length") or 0)
                    raw = self.rfile.read(n)
                    calls.append((enc, len(raw)))
                    if enc:
                        out = json.dumps({"error": "unsupported"}).encode("utf-8")
                        self.send_response(reject_code)
                    else:
                        parsed = json.loads(raw)
                        out = json.dumps({"ok": True, "echo": parsed.get("clock")}).encode("utf-8")
                        self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(out)))
                    self.end_headers()
                    self.wfile.write(out)

                def log_message(self, fmt, *args):
                    pass

            leg = HTTPServer(("127.0.0.1", 0), _LegacyHandler)
            lt = threading.Thread(target=leg.serve_forever, daemon=True)
            lt.start()
            try:
                hc2 = LA._HttpClient([f"http://127.0.0.1:{leg.server_address[1]}"], self.agent_tok)
                c1, r1 = hc2.request("POST", "/api/agent/sync", body={"clock": 7, "pad": "k" * (80 * 1024)})
                self.assertEqual(c1, 200, r1)
                self.assertEqual(r1.get("echo"), 7)
                self.assertTrue(hc2._gzip_disabled)
                # 第一次带 gzip 被拒，紧接着自动明文重试成功
                self.assertEqual([x[0] for x in calls], ["gzip", None])
                # 后续大请求直接走明文，不再浪费一次 400/415 往返
                c2, r2 = hc2.request("POST", "/api/agent/sync", body={"clock": 8, "pad": "m" * (80 * 1024)})
                self.assertEqual(c2, 200, r2)
                self.assertEqual([x[0] for x in calls], ["gzip", None, None])
            finally:
                leg.shutdown()
                leg.server_close()
                lt.join(timeout=3)

    def test_agent_413_degrade_skip_probe_and_minimal_heartbeat(self):
        ag = LA.LabmonAgent(
            [self.url], "ag-big", self.agent_tok,
            data_root=str(self.work_dir), worker_home=str(self.wh_dir), interval=5, poll_timeout=1,
        )
        hdir = Path(ag._host_dir())
        hdir.mkdir(parents=True, exist_ok=True)
        # 写入一个含大 queues 字段的 status.json
        big_status = {
            "t": int(time.time()),
            "host": "ag-big",
            "pid": 12345,
            "gpus": [],
            "queues": [{"name": f"j{i}", "pad": "q" * 200} for i in range(100)],
        }
        (hdir / "status.json").write_text(json.dumps(big_status), encoding="utf-8")
        ag._probe_spec = {"queues": []}
        ag._batch_bytes = LA.SYNC_MIN_BATCH_BYTES  # 已缩到最小 16 KiB

        sent_bodies: list[dict] = []

        # 场景 1：带 probe 时返回 413，跳过 probe 后返回 200
        def _fake_req_probe_too_big(method, path, body=None, timeout=30.0):
            sent_bodies.append(body)
            if body.get("probe") is not None:
                return 413, {"error": "too large"}
            return 200, {"ok": True}

        with mock.patch.object(ag, "_run_probe_spec", return_value={"queues": {"q": "huge"}}), \
             mock.patch.object(ag.http, "request", side_effect=_fake_req_probe_too_big):
            ok1, c1 = ag.sync_once()
            self.assertFalse(ok1)
            self.assertEqual(c1, 413)
            self.assertTrue(ag._skip_probe_once)
            self.assertTrue(ag._wake_sync.is_set())

            ag._wake_sync.clear()
            ok2, c2 = ag.sync_once()
            self.assertTrue(ok2)
            self.assertEqual(c2, 200)
            self.assertIsNone(sent_bodies[-1]["probe"])
            self.assertIsNotNone(sent_bodies[-1]["status"])
            # 成功后立刻清除降级标志，恢复正常上报
            self.assertFalse(ag._skip_probe_once)
            self.assertFalse(ag._minimal_sync_once)

        # 场景 2：连完整 status 都超限时，再退化为精简心跳保在线
        sent_bodies.clear()

        def _fake_req_status_too_big(method, path, body=None, timeout=30.0):
            sent_bodies.append(body)
            if body.get("probe") is not None:
                return 413, {"error": "probe too large"}
            if isinstance(body.get("status"), dict) and len(body["status"].get("queues") or []) > 0:
                return 413, {"error": "status too large"}
            return 200, {"ok": True}

        with mock.patch.object(ag, "_run_probe_spec", return_value={"queues": {"q": "huge"}}), \
             mock.patch.object(ag.http, "request", side_effect=_fake_req_status_too_big):
            ok1, c1 = ag.sync_once()
            self.assertEqual((ok1, c1), (False, 413))
            self.assertTrue(ag._skip_probe_once)
            self.assertFalse(ag._minimal_sync_once)

            ok2, c2 = ag.sync_once()
            self.assertEqual((ok2, c2), (False, 413))
            self.assertTrue(ag._skip_probe_once)
            self.assertTrue(ag._minimal_sync_once)

            ok3, c3 = ag.sync_once()
            self.assertEqual((ok3, c3), (True, 200))
            min_st = sent_bodies[-1]["status"]
            self.assertIsNone(sent_bodies[-1]["probe"])
            self.assertEqual(min_st["pid"], 12345)
            self.assertEqual(min_st["queues"], [])
            for req_key in ("running", "external", "waiting", "queues", "todo", "plan", "voided"):
                self.assertIn(req_key, min_st)
            self.assertFalse(ag._skip_probe_once)
            self.assertFalse(ag._minimal_sync_once)

            # 下游真实集成断言：把精简心跳落盘后喂给 overview._host_entry 与 overview._annotate，绝不抛 KeyError
            now = time.time()
            AG.sync("ag-big", sent_bodies[-1], t=now)
            h = next(x for x in CF.active_hosts() if x["id"] == "ag-big")
            raw, err = AG.fetch_overview(h, t=now)
            self.assertIsNone(err)
            sd = O.state_dir()
            entry = O._host_entry(h, raw, err, False, None, sd, now)
            O._annotate(entry, h, [], {}, {}, now)
            self.assertTrue(entry["worker_up"])


class AgentSyncIncrementalHashTest(unittest.TestCase):
    """Issue #572：POST /api/agent/sync 两级哈希跳过、清单级增量合并、异常自愈回补与新旧双向兼容。"""

    def setUp(self):
        self.tmp, self.hosts = _isolated(self)
        self.srv = fixtures.board(self, scopes=("admin", "project", "read"))
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"
        self.admin_tok = os.environ["LABMON_TOKEN"]
        self.admin = U.Ident("boss", "admin", frozenset(U.SCOPES), "token", "k-boss")

        self.work_dir = self.tmp / "ag_inc_work"
        self.wh_dir = self.work_dir / "labmon"
        self.work_dir.mkdir(parents=True, exist_ok=True)
        self.wh_dir.mkdir(parents=True, exist_ok=True)

        res = EH.add_external({
            "id": "ag-inc",
            "label": "增量同步测试机",
            "transport": "agent",
            "platform_kind": "none",
            "data_root": self.work_dir.as_posix(),
            "worker_home": self.wh_dir.as_posix(),
        }, self.admin)
        self.agent_tok = res["agent_token"]

        self.root_a = (self.work_dir / "projects" / "proj-inc-a").resolve()
        self.root_b = (self.work_dir / "projects" / "proj-inc-b").resolve()
        self.root_a.mkdir(parents=True, exist_ok=True)
        self.root_b.mkdir(parents=True, exist_ok=True)
        PJ.put_config("proj-inc-a", (
            'id = "proj-inc-a"\ntitle = "增量A"\n'
            '[[hosts]]\nid = "ag-inc"\n'
            '[[queues]]\nid = "q1"\nhost = "ag-inc"\n'
            f'root = "{self.root_a.as_posix()}"\njobs = "queues/q1.txt"\n'
            '[[queues]]\nid = "q2"\nhost = "ag-inc"\n'
            f'root = "{self.root_a.as_posix()}"\njobs = "queues/q2.txt"\n'
        ), {}, None, owner="boss")
        PJ.put_config("proj-inc-b", (
            'id = "proj-inc-b"\ntitle = "增量B"\n'
            '[[hosts]]\nid = "ag-inc"\n'
            '[[queues]]\nid = "q3"\nhost = "ag-inc"\n'
            f'root = "{self.root_b.as_posix()}"\njobs = "queues/q3.txt"\n'
        ), {}, None, owner="boss")

        self.cfg_a = PJ.load_cfg("proj-inc-a")
        self.cfg_b = PJ.load_cfg("proj-inc-b")
        self.host_a = next(h for h in self.cfg_a["hosts"] if h["id"] == "ag-inc")
        self.host_b = next(h for h in self.cfg_b["hosts"] if h["id"] == "ag-inc")
        self.spec_a = C.probe_spec(self.cfg_a, self.host_a)
        self.spec_b = C.probe_spec(self.cfg_b, self.host_b)
        AG.register_probe_spec("ag-inc", "proj-inc-a", self.spec_a)
        AG.register_probe_spec("ag-inc", "proj-inc-b", self.spec_b)

        self.q1_mid = AG._merged_queue_id(self.spec_a["queues"][0])
        self.q2_mid = AG._merged_queue_id(self.spec_a["queues"][1])
        self.q3_mid = AG._merged_queue_id(self.spec_b["queues"][0])

        self.agent = LA.LabmonAgent(
            [self.url], "ag-inc", self.agent_tok,
            data_root=self.work_dir.as_posix(),
            worker_home=self.wh_dir.as_posix(),
            interval=5, poll_timeout=1,
        )
        self.hdir = self.wh_dir / "hosts" / "ag-inc"
        self.hdir.mkdir(parents=True, exist_ok=True)

    def _status_doc(self, ts: float, *, util: int = 10) -> dict:
        return {
            "t": round(ts),
            "host": "ag-inc",
            "pid": 23456,
            "info": {
                "os": "linux", "nproc": 8, "cpu_quota": 4.0, "cpu_used": 0.5, "started": round(ts - 1000),
                "mem": {"used": 3.0, "limit": 16.0, "anon": 2.0},
                "gpus": [{"i": 0, "uuid": "GPU-INC-0", "name": "RTX 4090", "used": 800, "total": 24576, "free": 23776, "util": util}],
            },
            "queues": [
                {"project": "proj-inc-a", "root": self.root_a.as_posix(), "jobs": "queues/q1.txt", "empty": False, "sleeping": False},
                {"project": "proj-inc-a", "root": self.root_a.as_posix(), "jobs": "queues/q2.txt", "empty": True, "sleeping": False},
                {"project": "proj-inc-b", "root": self.root_b.as_posix(), "jobs": "queues/q3.txt", "empty": True, "sleeping": False},
            ],
            "running": [], "external": [], "waiting": [], "overrides": [], "voided": [],
            "share": {"use": {}, "run": [], "weight": {}, "wait_cap_min": 30, "half_life_h": 24},
            "plan": {"lanes": []},
        }

    def _probe_doc(self, ts: float, *, util: float = 12.0, q1_done: bool = False,
                   include_q2: bool = True, include_q4: bool = False) -> dict:
        qs = {
            self.q1_mid: {
                "_key": f"{self.root_a.as_posix()}|queues/q1.txt",
                "jobs": [{"name": "a1", "est_min": 10.0, "cmd": "echo a1"}],
                "marks": {"a1.done": 1700000000.0} if q1_done else {},
                "current": [], "paused": None, "lock_alive": False, "sleeping": False,
                "activity": 1700000000.0, "log_tail": ["q1 line"], "worker": {"wait": None, "par": 1, "dur": {}, "plan": {}},
            },
            self.q3_mid: {
                "_key": f"{self.root_b.as_posix()}|queues/q3.txt",
                "jobs": [{"name": "b1", "est_min": 5.0, "cmd": "echo b1"}],
                "marks": {"b1.done": 1699999000.0},
                "current": [], "paused": None, "lock_alive": False, "sleeping": False,
                "activity": 1699999000.0, "log_tail": ["q3 line" * 100], "worker": {"wait": None, "par": 1, "dur": {}, "plan": {}},
            },
        }
        if include_q2:
            qs[self.q2_mid] = {
                "_key": f"{self.root_a.as_posix()}|queues/q2.txt",
                "jobs": [{"name": "a2", "est_min": 8.0, "cmd": "echo a2"}],
                "marks": {"a2.done": 1699998000.0},
                "current": [], "paused": None, "lock_alive": False, "sleeping": False,
                "activity": 1699998000.0, "log_tail": ["q2 line" * 100], "worker": {"wait": None, "par": 1, "dur": {}, "plan": {}},
            }
        if include_q4:
            qs["q:extra4"] = {
                "_key": f"{self.root_a.as_posix()}|queues/q4.txt",
                "jobs": [{"name": "a4", "est_min": 3.0, "cmd": "echo a4"}],
                "marks": {},
                "current": [], "paused": None, "lock_alive": False, "sleeping": False,
                "activity": 1700000100.0, "log_tail": ["q4 line"], "worker": {"wait": None, "par": 1, "dur": {}, "plan": {}},
            }
        return {
            "t": ts, "host": "ag-inc", "errors": [],
            "gpu": [{"index": 0, "name": "RTX 4090", "util": util, "mem_used": 800.0, "mem_total": 24576.0, "temp": 42.0, "power": 40.0, "power_limit": 450.0}],
            "gpu_procs": [], "cgroup": {}, "loadavg": [0.2, 0.2, 0.2], "mounts": {}, "checks": [],
            "queues": qs,
        }

    def test_e2e_level1_status_and_probe_unchanged_skip_and_persist_throttle(self):
        """端到端：整份 status/probe 哈希不变跳过正文、刷新 probe_t、纯心跳写盘节流与上游消费等价。"""
        now = time.time()
        st1 = self._status_doc(now)
        (self.hdir / "status.json").write_text(json.dumps(st1), encoding="utf-8")
        self.agent._probe_spec = {"host": "ag-inc", "queues": []}

        sent: list[dict] = []
        orig_req = self.agent.http.request

        def spy_req(method, path, body=None, timeout=30.0, **kw):
            if path == "/api/agent/sync":
                sent.append(dict(body or {}))
            return orig_req(method, path, body=body, timeout=timeout, **kw)

        p1 = self._probe_doc(now)
        p2 = self._probe_doc(now + 15.0)  # 仅顶层 t 递增，其余完全不变
        meta_fixed = {"os": "Linux", "arch": "x86_64", "data_root": self.work_dir.as_posix(), "free_gb": 50.0, "writable": True, "agent_ver": "1"}

        with mock.patch.object(AG, "_bundle_sha", return_value=None), \
             mock.patch.object(self.agent, "_collect_meta", return_value=meta_fixed), \
             mock.patch.object(self.agent.http, "request", side_effect=spy_req):
            # 第 1 轮：全量发送并建立确认哈希基线
            with mock.patch.object(self.agent, "_run_probe_spec", return_value=p1):
                ok1, c1 = self.agent.sync_once()
            self.assertEqual((ok1, c1), (True, 200))
            self.assertIn("status", sent[0])
            self.assertIn("probe", sent[0])
            self.assertNotIn("status_unchanged", sent[0])
            self.assertNotIn("probe_unchanged", sent[0])

            # 第 2 轮（15s 内）：status 不变 + probe 仅 t 变 -> 双双跳过正文且跳过重复写盘
            orig_save = AG.write_atomic
            save_calls = []

            def spy_save(path, data, *a, **kw):
                save_calls.append(Path(path).name)
                return orig_save(path, data, *a, **kw)

            with mock.patch.object(self.agent, "_run_probe_spec", return_value=p2), \
                 mock.patch.object(AG, "write_atomic", side_effect=spy_save):
                ok2, c2 = self.agent.sync_once()
            self.assertEqual((ok2, c2), (True, 200))
            self.assertTrue(sent[1].get("status_unchanged"))
            self.assertNotIn("status", sent[1])
            self.assertTrue(sent[1].get("probe_unchanged"))
            self.assertNotIn("probe", sent[1])
            self.assertEqual(sent[1].get("probe_t"), now + 15.0)
            self.assertEqual(save_calls, [], f"纯心跳零变化 45s 内不应重复写盘，实际写了：{save_calls}")

            # 真实上游消费集成断言：overview._host_entry 与 probe_for_project / collect.collect 拿到完整数据与最新 probe.t
            h = next(x for x in CF.active_hosts() if x["id"] == "ag-inc")
            raw, err = AG.fetch_overview(h, t=now + 16.0)
            self.assertIsNone(err)
            self.assertEqual(raw["status"]["pid"], 23456)
            self.assertAlmostEqual(raw["probe"]["t"], now + 15.0, places=2)
            entry = O._host_entry(h, raw, err, False, None, O.state_dir(), now + 16.0)
            O._annotate(entry, h, [], {}, {}, now + 16.0)
            self.assertTrue(entry["worker_up"])
            pa, ea = AG.probe_for_project(self.cfg_a, self.host_a, now=now + 16.0)
            self.assertIsNone(ea)
            self.assertEqual(set(pa["queues"].keys()), {"q1", "q2"})
            self.assertAlmostEqual(pa["t"], now + 15.0, places=2)

            # 外部改写磁盘 _state_file 后 file_sig 变化，进程内纯心跳叠加层必须立即失效（绝不掩盖磁盘更新）
            sf = AG._state_file("ag-inc")
            disk_saved = json.loads(sf.read_text(encoding="utf-8"))
            disk_saved["last_sync"] = now - (AG.AGENT_STALE_S + 20)
            sf.write_text(json.dumps(disk_saved), encoding="utf-8")
            self.assertFalse(AG.is_online("ag-inc", t=now + 16.0))
            # 恢复磁盘时间戳以继续测试节流刷盘
            disk_saved["last_sync"] = round(now, 3)
            sf.write_text(json.dumps(disk_saved), encoding="utf-8")
            with AG._chan("ag-inc").cond:
                AG._chan("ag-inc").hb_sig = None

            # 超过 HEARTBEAT_PERSIST_S（45s）后的纯心跳必刷盘一次，确保重启不离线
            save_calls.clear()
            t_flush = time.time() + AG.HEARTBEAT_PERSIST_S + 2.0
            with mock.patch.object(AG, "write_atomic", side_effect=spy_save):
                r_flush, w_ov, w_ps = AG.sync("ag-inc", {
                    "clock": round(t_flush),
                    "status_unchanged": True, "status_sha": sent[1]["status_sha"],
                    "probe_unchanged": True, "probe_sha": sent[1]["probe_sha"], "probe_t": t_flush,
                    "meta": meta_fixed,
                }, t=t_flush)
            self.assertFalse(r_flush["need_full_status"])
            self.assertFalse(r_flush["need_full_probe"])
            self.assertFalse(w_ov)
            self.assertEqual(w_ps, set())
            self.assertIn("ag-inc.json", save_calls, "超过 HEARTBEAT_PERSIST_S 必须刷盘更新磁盘 last_sync")

            # status.t 变化 1 秒 -> 必须重新全量发送 status（防止 STALE_S 假掉线）
            st2 = self._status_doc(now + 20.0)
            (self.hdir / "status.json").write_text(json.dumps(st2), encoding="utf-8")
            with mock.patch.object(self.agent, "_run_probe_spec", return_value=self._probe_doc(now + 20.0)):
                ok3, c3 = self.agent.sync_once()
            self.assertEqual((ok3, c3), (True, 200))
            self.assertIn("status", sent[2])
            self.assertNotIn("status_unchanged", sent[2])
            self.assertTrue(sent[2].get("probe_unchanged"))
            self.assertNotIn("probe", sent[2])

    def test_e2e_level2_probe_queue_delta_add_modify_delete_and_wake(self):
        """端到端：清单级增量上报（单清单变更、新增与删除清单、仅顶层指标变动）及精确项目唤醒。"""
        now = time.time()
        st = self._status_doc(now)
        (self.hdir / "status.json").write_text(json.dumps(st), encoding="utf-8")
        self.agent._probe_spec = {"host": "ag-inc", "queues": []}

        sent: list[dict] = []
        orig_req = self.agent.http.request

        def spy_req(method, path, body=None, timeout=30.0, **kw):
            if path == "/api/agent/sync":
                sent.append(dict(body or {}))
            return orig_req(method, path, body=body, timeout=timeout, **kw)

        with mock.patch.object(AG, "_bundle_sha", return_value=None), \
             mock.patch.object(self.agent.http, "request", side_effect=spy_req):
            # 第 1 轮：全量建立基线（含 q1, q2, q3）
            with mock.patch.object(self.agent, "_run_probe_spec", return_value=self._probe_doc(now)):
                ok1, _ = self.agent.sync_once()
            self.assertTrue(ok1)

            # 第 2 轮：q1 完成标记变化 + gpu.util 变化，q2/q3 不变 -> 仅传 q1，跳过 q2/q3 正文
            p_mod = self._probe_doc(now + 15.0, util=66.0, q1_done=True)
            with mock.patch.object(self.agent, "_run_probe_spec", return_value=p_mod):
                ok2, _ = self.agent.sync_once()
            self.assertTrue(ok2)
            b2 = sent[1]
            self.assertTrue(b2.get("probe_delta"))
            self.assertEqual(set(b2["probe"]["queues"].keys()), {self.q1_mid})
            self.assertEqual(set(b2["probe_unchanged_queues"].keys()), {self.q2_mid, self.q3_mid})
            # 服务端落盘完整还原且与 p_mod 等价
            saved2 = AG._load_state("ag-inc")["probe"]
            self.assertEqual(saved2, p_mod)

            # 第 3 轮：删除 q2 + 新增 q:extra4，q1/q3 不变 -> 仅传 q:extra4，合并后 q2 彻底删除
            p_add_del = self._probe_doc(now + 30.0, util=66.0, q1_done=True, include_q2=False, include_q4=True)
            with mock.patch.object(self.agent, "_run_probe_spec", return_value=p_add_del):
                ok3, _ = self.agent.sync_once()
            self.assertTrue(ok3)
            b3 = sent[2]
            self.assertTrue(b3.get("probe_delta"))
            self.assertEqual(set(b3["probe"]["queues"].keys()), {"q:extra4"})
            self.assertEqual(set(b3["probe_unchanged_queues"].keys()), {self.q1_mid, self.q3_mid})
            saved3 = AG._load_state("ag-inc")["probe"]
            self.assertEqual(saved3, p_add_del)
            self.assertNotIn(self.q2_mid, saved3["queues"])

            # 第 4 轮：仅顶层 gpu.util 变化，全部 3 条清单未变 -> queues 传空 dict，零清单正文传输
            p_top_only = self._probe_doc(now + 45.0, util=88.5, q1_done=True, include_q2=False, include_q4=True)
            with mock.patch.object(self.agent, "_run_probe_spec", return_value=p_top_only):
                ok4, _ = self.agent.sync_once()
            self.assertTrue(ok4)
            b4 = sent[3]
            self.assertTrue(b4.get("probe_delta"))
            self.assertEqual(b4["probe"]["queues"], {})
            self.assertEqual(set(b4["probe_unchanged_queues"].keys()), {self.q1_mid, self.q3_mid, "q:extra4"})
            self.assertEqual(AG._load_state("ag-inc")["probe"], p_top_only)

            # 验证增量合并后 sync_wakes 精确只唤醒变动清单所属项目
            p_wake = self._probe_doc(now + 60.0, util=88.5, q1_done=False, include_q2=False, include_q4=True)
            from labmon.worker import pure as WP
            d_wake, u_wake, is_d = WP.build_probe_delta(p_wake, AG._load_state("ag-inc")["probe_queue_shas"])
            self.assertTrue(is_d)
            r_w, w_ov, w_ps = AG.sync("ag-inc", {
                "clock": round(now + 60.0),
                "status_unchanged": True, "status_sha": AG._load_state("ag-inc")["status_sha"],
                "probe_delta": True, "probe": d_wake, "probe_unchanged_queues": u_wake,
                "probe_sha": WP.probe_hashes(p_wake)[0],
            }, t=now + 60.0)
            self.assertFalse(r_w["need_full_probe"])
            self.assertFalse(w_ov)
            self.assertEqual(w_ps, {"proj-inc-a"})

    def test_e2e_recovery_on_server_restart_missing_file_and_hash_mismatch(self):
        """端到端异常自愈：服务端重启、落盘缺失、哈希失配与清单基线缺失均要求下一轮全量补发且零漂移。"""
        now = time.time()
        st = self._status_doc(now)
        (self.hdir / "status.json").write_text(json.dumps(st), encoding="utf-8")
        self.agent._probe_spec = {"host": "ag-inc", "queues": []}
        p_cur = self._probe_doc(now)

        sent: list[dict] = []
        resps: list[dict] = []
        orig_req = self.agent.http.request

        def spy_req(method, path, body=None, timeout=30.0, **kw):
            code, resp = orig_req(method, path, body=body, timeout=timeout, **kw)
            if path == "/api/agent/sync":
                sent.append(dict(body or {}))
                resps.append(dict(resp or {}))
            return code, resp

        with mock.patch.object(AG, "_bundle_sha", return_value=None), \
             mock.patch.object(self.agent, "_run_probe_spec", return_value=p_cur), \
             mock.patch.object(self.agent.http, "request", side_effect=spy_req):
            # 基线建立
            ok0, _ = self.agent.sync_once()
            self.assertTrue(ok0)
            self.assertFalse(resps[-1]["need_full_status"])
            self.assertFalse(resps[-1]["need_full_probe"])

            # 场景 A：模拟服务端重启（清空 _HUBS，磁盘落盘仍在）
            with AG._HUB_LOCK:
                AG._HUBS.clear()
            AG.register_probe_spec("ag-inc", "proj-inc-a", self.spec_a)
            AG.register_probe_spec("ag-inc", "proj-inc-b", self.spec_b)

            self.agent._wake_sync.clear()
            ok_r1, _ = self.agent.sync_once()
            self.assertTrue(ok_r1)
            # 当轮客户端发 unchanged，服务端复用落盘不断档，但强制返回 need_full_* 触发立刻补发
            self.assertTrue(sent[-1].get("status_unchanged"))
            self.assertTrue(sent[-1].get("probe_unchanged"))
            self.assertTrue(resps[-1]["need_full_status"])
            self.assertTrue(resps[-1]["need_full_probe"])
            self.assertTrue(self.agent._wake_sync.is_set())
            self.assertIsNotNone(AG._load_state("ag-inc")["status"])

            # 下一轮客户端自动全量补发，服务端完成校准后恢复正常
            ok_r2, _ = self.agent.sync_once()
            self.assertTrue(ok_r2)
            self.assertIn("status", sent[-1])
            self.assertIn("probe", sent[-1])
            self.assertNotIn("status_unchanged", sent[-1])
            self.assertNotIn("probe_unchanged", sent[-1])
            self.assertFalse(resps[-1]["need_full_status"])
            self.assertFalse(resps[-1]["need_full_probe"])

            # 场景 B：模拟服务端落盘状态文件被删/缺失
            AG._state_file("ag-inc").unlink()
            self.agent._wake_sync.clear()
            ok_m1, _ = self.agent.sync_once()
            self.assertTrue(ok_m1)
            self.assertTrue(resps[-1]["need_full_status"])
            self.assertTrue(resps[-1]["need_full_probe"])
            self.assertTrue(self.agent._wake_sync.is_set())

            ok_m2, _ = self.agent.sync_once()
            self.assertTrue(ok_m2)
            self.assertIn("status", sent[-1])
            self.assertIn("probe", sent[-1])
            self.assertFalse(resps[-1]["need_full_status"])
            self.assertFalse(resps[-1]["need_full_probe"])
            self.assertEqual(AG._load_state("ag-inc")["probe"], p_cur)

            # 场景 C：模拟落盘被篡改/哈希失配 -> 服务端拒收增量并强制下一轮全量补发自愈
            sf = AG._state_file("ag-inc")
            tampered = json.loads(sf.read_text(encoding="utf-8"))
            tampered["status"]["pid"] = 99999
            tampered["status_sha"] = "0" * 64
            tampered["probe"]["queues"][self.q3_mid]["log_tail"] = ["corrupted"]
            tampered["probe_sha"] = "0" * 64
            tampered["probe_queue_shas"][self.q3_mid] = "0" * 64
            sf.write_text(json.dumps(tampered), encoding="utf-8")

            ok_t1, _ = self.agent.sync_once()
            self.assertTrue(ok_t1)
            self.assertTrue(resps[-1]["need_full_status"])
            self.assertTrue(resps[-1]["need_full_probe"])

            ok_t2, _ = self.agent.sync_once()
            self.assertTrue(ok_t2)
            self.assertFalse(resps[-1]["need_full_status"])
            self.assertFalse(resps[-1]["need_full_probe"])
            repaired = AG._load_state("ag-inc")
            self.assertEqual(repaired["status"]["pid"], 23456)
            self.assertEqual(repaired["probe"], p_cur)

            # 场景 D：probe_unchanged 与 probe_delta 同时为真返回 400
            with self.assertRaises(U.Denied) as ctx400:
                AG.sync("ag-inc", {"probe_unchanged": True, "probe_delta": True})
            self.assertEqual(ctx400.exception.code, 400)

    def test_backward_compat_legacy_agent_and_legacy_server(self):
        """双向兼容：旧 Agent 全量请求在新服务端完全正常；新 Agent 连旧服务端自动保持全量发送。"""
        from http.server import BaseHTTPRequestHandler, HTTPServer

        now = time.time()
        st = self._status_doc(now)
        pr = self._probe_doc(now)

        # 1. 旧 Agent 仅发全量字段（无任何 *_unchanged / *_sha / probe_delta）
        resp1, w_ov1, w_ps1 = AG.sync("ag-inc", {"clock": round(now), "status": st, "probe": pr}, t=now)
        self.assertTrue(resp1["ok"])
        self.assertFalse(resp1["need_full_status"])
        self.assertFalse(resp1["need_full_probe"])
        self.assertEqual(AG._load_state("ag-inc")["probe"], pr)
        self.assertTrue(w_ov1)
        self.assertEqual(w_ps1, {"proj-inc-a", "proj-inc-b"})

        # 2. 新 Agent 连旧服务端（响应 200 但不含 status_sha / probe_sha）-> 每轮保持全量发送
        seen_bodies: list[dict] = []

        class _OldSyncServer(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(n)
                seen_bodies.append(json.loads(raw.decode("utf-8")))
                out = json.dumps({"ok": True, "server_time": now, "sync_interval": 15}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, fmt, *args):
                pass

        leg = HTTPServer(("127.0.0.1", 0), _OldSyncServer)
        lt = threading.Thread(target=leg.serve_forever, daemon=True)
        lt.start()
        try:
            (self.hdir / "status.json").write_text(json.dumps(st), encoding="utf-8")
            ag_old = LA.LabmonAgent(
                [f"http://127.0.0.1:{leg.server_address[1]}"], "ag-inc", self.agent_tok,
                data_root=self.work_dir.as_posix(), worker_home=self.wh_dir.as_posix(), interval=5, poll_timeout=1,
            )
            ag_old._probe_spec = {"host": "ag-inc", "queues": []}
            with mock.patch.object(ag_old, "_run_probe_spec", return_value=pr):
                for _ in range(3):
                    ok, code = ag_old.sync_once()
                    self.assertEqual((ok, code), (True, 200))
            self.assertEqual(len(seen_bodies), 3)
            for b in seen_bodies:
                self.assertIn("status", b)
                self.assertIn("probe", b)
                self.assertNotIn("status_unchanged", b)
                self.assertNotIn("probe_unchanged", b)
                self.assertNotIn("probe_delta", b)
        finally:
            leg.shutdown()
            leg.server_close()
            lt.join(timeout=3)

    def test_p1_downstream_annotate_does_not_pollute_disk_status_or_usage_on_unchanged(self):
        """P1-1 回归：overview._host_entry/_annotate 原地写 link/prog 绝不得污染缓存或随 status_unchanged 反写落盘。"""
        from labmon.worker import pure as WP
        import copy

        now = time.time()
        st_orig = self._status_doc(now)
        st_orig["running"] = [{
            "project": "proj-inc-a",
            "root": self.root_a.as_posix(),
            "queue": "queues/q1.txt",
            "name": "a1",
            "gpus": [0],
            "t0": round(now - 60),
        }]
        st_clean_copy = copy.deepcopy(st_orig)
        usage_row = {
            "t0": round(now - 300), "t1": round(now - 100),
            "name": "a0", "project": "proj-inc-a",
            "root": self.root_a.as_posix(), "queue": "queues/q1.txt",
            "gpus": ["GPU-INC-0"], "rc": "0", "wait": 0.5,
        }
        r1, _, _ = AG.sync("ag-inc", {
            "clock": round(now),
            "status": st_orig,
            "usage": [usage_row],
        }, t=now)
        st_sha = r1["status_sha"]
        self.assertEqual(st_sha, WP.sync_content_hash(st_clean_copy))

        # 真实上游消费链路：fetch_overview -> overview._host_entry -> overview._annotate（原地写入 link/prog）
        h = next(x for x in CF.active_hosts() if x["id"] == "ag-inc")
        raw, err = AG.fetch_overview(h, t=now + 1)
        self.assertIsNone(err)
        entry = O._host_entry(h, raw, err, False, None, O.state_dir(), now + 1)
        projs = [{"id": "proj-inc-a"}]
        prog_map = {("proj-inc-a", "a1"): {"pct": 42, "cur": 42, "tot": 100}}
        O._annotate(entry, h, projs, prog_map, {}, now + 1)
        # 确认 _annotate 确实原地改动了返回的 entry 嵌套对象
        self.assertEqual(entry["status"]["running"][0].get("link"), "proj-inc-a")
        self.assertEqual((entry["status"]["running"][0].get("prog") or {}).get("pct"), 42)
        self.assertEqual(entry["done"][0].get("link"), "proj-inc-a")

        # 随后 Agent 报 status_unchanged 并带 1 条 event 迫使落盘
        r2, _, _ = AG.sync("ag-inc", {
            "clock": round(now + 15),
            "status_unchanged": True,
            "status_sha": st_sha,
            "events": [{"t": round(now + 15), "kind": "start", "msg": "flush"}],
        }, t=now + 15)
        self.assertFalse(r2["need_full_status"])

        # 核对磁盘真实落盘：status 逐字段等于 worker 原文，无 link/prog 污染，复算哈希严格一致，usage 行无 link
        disk = json.loads(AG._state_file("ag-inc").read_text(encoding="utf-8"))
        self.assertEqual(disk["status"], st_clean_copy)
        self.assertNotIn("link", disk["status"]["running"][0])
        self.assertNotIn("prog", disk["status"]["running"][0])
        self.assertEqual(WP.sync_content_hash(disk["status"]), disk["status_sha"])
        self.assertNotIn("link", disk["usage"][0])

    def test_p1_downstream_collect_build_does_not_pollute_disk_probe_or_break_delta(self):
        """P1-1 回归：probe_for_project + collect.build 消费后走 probe_unchanged 与 probe_delta，落盘哈希零漂移且不触发 need_full_probe 乒乓。"""
        from labmon.worker import pure as WP
        import copy

        now = time.time()
        st = self._status_doc(now)
        p1 = self._probe_doc(now)
        p1_copy = copy.deepcopy(p1)
        r1, _, _ = AG.sync("ag-inc", {"clock": round(now), "status": st, "probe": p1}, t=now)
        self.assertFalse(r1["need_full_probe"])

        # 真实上游消费：probe_for_project -> collect.build
        pa, ea = AG.probe_for_project(self.cfg_a, self.host_a, now=now + 1)
        self.assertIsNone(ea)
        snap_a = C.build(self.cfg_a, {"ag-inc": (pa, None)}, PJ.out_dir("proj-inc-a"))
        self.assertTrue(any(h["id"] == "ag-inc" and h["ok"] for h in snap_a["hosts"]))

        # 走一轮 probe_unchanged（附带 event 迫使落盘）
        r2, _, _ = AG.sync("ag-inc", {
            "clock": round(now + 15),
            "status_unchanged": True, "status_sha": r1["status_sha"],
            "probe_unchanged": True, "probe_sha": r1["probe_sha"], "probe_t": now + 15.0,
            "events": [{"t": round(now + 15), "kind": "start", "msg": "flush_probe"}],
        }, t=now + 15)
        self.assertFalse(r2["need_full_probe"])
        disk2 = json.loads(AG._state_file("ag-inc").read_text(encoding="utf-8"))
        self.assertEqual(WP.probe_hashes(disk2["probe"])[0], disk2["probe_sha"])
        self.assertEqual(disk2["probe"]["queues"], p1_copy["queues"])

        # 再走一轮 probe_delta（仅改 q1，复用 q2/q3），断言零漂移且绝不触发 need_full_probe
        p2 = self._probe_doc(now + 30.0, util=50.0, q1_done=True)
        delta, unchanged, is_delta = WP.build_probe_delta(p2, r2["probe_queue_shas"])
        self.assertTrue(is_delta)
        r3, _, _ = AG.sync("ag-inc", {
            "clock": round(now + 30),
            "status_unchanged": True, "status_sha": r2["status_sha"],
            "probe_delta": True, "probe": delta, "probe_unchanged_queues": unchanged,
            "probe_sha": WP.probe_hashes(p2)[0],
        }, t=now + 30)
        self.assertFalse(r3["need_full_probe"])
        disk3 = json.loads(AG._state_file("ag-inc").read_text(encoding="utf-8"))
        self.assertEqual(WP.probe_hashes(disk3["probe"])[0], disk3["probe_sha"])
        self.assertEqual(disk3["probe"], p2)

    def test_p3_standby_rotate_clears_ack_and_sends_full_to_fallback_server(self):
        """P3-1 回归：多看板入口发生 409 standby 轮转时，绝不把旧入口的增量包发给新入口（含旧版服务端），必须清基线改发全量。"""
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from labmon.worker import pure as WP

        now = time.time()
        st = self._status_doc(now)
        pr = self._probe_doc(now)
        (self.hdir / "status.json").write_text(json.dumps(st), encoding="utf-8")

        s1_calls: list[dict] = []
        s2_calls: list[dict] = []
        s1_standby = {"flag": False}

        class _PrimaryThenStandby(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8"))
                s1_calls.append(body)
                if s1_standby["flag"]:
                    out = json.dumps({"error": "standby", "standby": True}).encode("utf-8")
                    self.send_response(409)
                else:
                    out = json.dumps({
                        "ok": True, "server_time": now, "sync_interval": 15,
                        "status_sha": WP.sync_content_hash(st),
                        "probe_sha": WP.probe_hashes(pr)[0],
                        "probe_queue_shas": WP.probe_queue_hashes(pr),
                        "need_full_status": False, "need_full_probe": False,
                    }).encode("utf-8")
                    self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, fmt, *args):
                pass

        class _LegacyFallback(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(n).decode("utf-8"))
                s2_calls.append(body)
                # 模拟部署交接中的旧版服务端（不返回 status_sha/probe_sha）
                out = json.dumps({"ok": True, "server_time": now, "sync_interval": 15}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, fmt, *args):
                pass

        srv1 = HTTPServer(("127.0.0.1", 0), _PrimaryThenStandby)
        srv2 = HTTPServer(("127.0.0.1", 0), _LegacyFallback)
        t1 = threading.Thread(target=srv1.serve_forever, daemon=True)
        t2 = threading.Thread(target=srv2.serve_forever, daemon=True)
        t1.start()
        t2.start()
        try:
            u1 = f"http://127.0.0.1:{srv1.server_address[1]}"
            u2 = f"http://127.0.0.1:{srv2.server_address[1]}"
            ag = LA.LabmonAgent(
                [u1, u2], "ag-inc", self.agent_tok,
                data_root=self.work_dir.as_posix(), worker_home=self.wh_dir.as_posix(), interval=5, poll_timeout=1,
            )
            ag._probe_spec = {"host": "ag-inc", "queues": []}
            with mock.patch.object(ag, "_run_probe_spec", return_value=pr):
                # 第 1 轮在 u1 上建立确认基线
                ok1, c1 = ag.sync_once()
                self.assertEqual((ok1, c1), (True, 200))
                self.assertEqual(ag._ack_url, u1)
                self.assertEqual(len(s1_calls), 1)
                self.assertEqual(len(s2_calls), 0)

                # 第 2 轮 u1 切为 409 standby -> 轮转至旧版 u2 时必须改发完整全量 status 与 probe
                s1_standby["flag"] = True
                ok2, c2 = ag.sync_once()
                self.assertEqual((ok2, c2), (True, 200))
                self.assertEqual(len(s1_calls), 2)
                self.assertTrue(s1_calls[1].get("status_unchanged"))
                self.assertTrue(s1_calls[1].get("probe_unchanged"))
                self.assertEqual(len(s2_calls), 1)
                self.assertIn("status", s2_calls[0])
                self.assertIn("probe", s2_calls[0])
                self.assertEqual(s2_calls[0]["status"], st)
                self.assertEqual(s2_calls[0]["probe"], pr)
                self.assertNotIn("status_unchanged", s2_calls[0])
                self.assertNotIn("probe_unchanged", s2_calls[0])
                self.assertNotIn("probe_delta", s2_calls[0])
        finally:
            srv1.shutdown()
            srv1.server_close()
            srv2.shutdown()
            srv2.server_close()
            t1.join(timeout=3)
            t2.join(timeout=3)

    def test_inc_sync_rotates_and_falls_back_to_full_on_502_or_404(self):
        """#863 同模式回归：增量 sync 锁定 _ack_url 遇到 502/404 时立即轮转并清基线改发全量至健康备入口。"""
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from labmon.worker import pure as WP

        now = time.time()
        st = self._status_doc(now)
        pr = self._probe_doc(now)
        (self.hdir / "status.json").write_text(json.dumps(st), encoding="utf-8")

        s1_calls: list[dict] = []
        s2_calls: list[dict] = []
        s1_code = {"code": 200}

        class _S1(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                s1_calls.append(json.loads(self.rfile.read(n).decode("utf-8")))
                code = s1_code["code"]
                if code == 200:
                    out = json.dumps({
                        "ok": True, "server_time": now, "sync_interval": 15,
                        "status_sha": WP.sync_content_hash(st),
                        "probe_sha": WP.probe_hashes(pr)[0],
                        "probe_queue_shas": WP.probe_queue_hashes(pr),
                        "need_full_status": False, "need_full_probe": False,
                    }).encode("utf-8")
                else:
                    out = json.dumps({"error": f"HTTP {code}"}).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *_args):
                pass

        class _S2(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or 0)
                s2_calls.append(json.loads(self.rfile.read(n).decode("utf-8")))
                out = json.dumps({"ok": True, "server_time": now, "sync_interval": 15}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *_args):
                pass

        srv1 = HTTPServer(("127.0.0.1", 0), _S1)
        srv2 = HTTPServer(("127.0.0.1", 0), _S2)
        t1 = threading.Thread(target=srv1.serve_forever, daemon=True)
        t2 = threading.Thread(target=srv2.serve_forever, daemon=True)
        t1.start()
        t2.start()
        try:
            u1 = f"http://127.0.0.1:{srv1.server_address[1]}"
            u2 = f"http://127.0.0.1:{srv2.server_address[1]}"
            ag = LA.LabmonAgent(
                [u1, u2], "ag-rot", self.agent_tok,
                data_root=self.work_dir.as_posix(), worker_home=self.wh_dir.as_posix(), interval=5, poll_timeout=1,
            )
            ag._probe_spec = {"host": "ag-rot", "queues": []}
            with mock.patch.object(ag, "_run_probe_spec", return_value=pr):
                self.assertEqual(ag.sync_once(), (True, 200))
                self.assertEqual(ag._ack_url, u1)
                self.assertEqual((len(s1_calls), len(s2_calls)), (1, 0))

                # u1 变 502：增量 sync 失败后立即轮转，全量直接发往 u2（不再二次撞 u1）
                s1_code["code"] = 502
                self.assertEqual(ag.sync_once(), (True, 200))
                self.assertEqual(len(s1_calls), 2)
                self.assertEqual(len(s2_calls), 1)
                self.assertIn("status", s2_calls[0])
                self.assertIn("probe", s2_calls[0])
                self.assertEqual(ag.http.current_url(), u2)
        finally:
            srv1.shutdown()
            srv1.server_close()
            srv2.shutdown()
            srv2.server_close()
            t1.join(timeout=3)
            t2.join(timeout=3)

    @staticmethod
    def _hash_meter(*mods):
        """把这几个模块里的 sync_content_hash 换成计数版：累计被序列化求哈希的字节数（不依赖机器快慢）。"""
        from contextlib import ExitStack
        from labmon.worker import pure as WP
        real = WP.sync_content_hash
        box = [0]

        def wrap(obj, *, ignore_keys=()):
            box[0] += len(json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
            return real(obj, ignore_keys=ignore_keys)
        stack = ExitStack()
        for m in mods:
            stack.enter_context(mock.patch.object(m, "sync_content_hash", wrap))
        return stack, box

    def _bulky_probe(self, ts: float) -> dict:
        p = self._probe_doc(ts)
        for k in (self.q2_mid, self.q3_mid):
            p["queues"][k]["log_tail"] = ["%s step %d loss 0.1234 " % (k, i) + "x" * 160 for i in range(200)]
        return p

    def test_perf_server_hashes_each_queue_once_and_delta_only_changed(self):
        """#572 审查（第 17 维）：服务端全量同步每条清单只序列化求哈希一次；清单级增量只对变动清单求哈希，未变清单沿用已核对的哈希。"""
        import copy
        from labmon.worker import pure as WP
        now = time.time()
        st = self._status_doc(now)
        p1 = self._bulky_probe(now)
        nbytes = lambda o: len(json.dumps(o, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))  # noqa: E731

        stack, box = self._hash_meter(AG, WP)
        with stack:
            r1, _, _ = AG.sync("ag-inc", {"clock": round(now), "status": st, "probe": p1}, t=now)
        self.assertLess(box[0], 1.2 * (nbytes(p1) + nbytes(st)))   # 改前整份哈希与逐清单哈希各序列化一遍，约 2 倍

        p2 = copy.deepcopy(p1)
        p2["t"] = now + 15
        p2["queues"][self.q1_mid]["marks"] = {"a1.done": now}
        sha2, q2 = WP.probe_hashes(p2)
        delta, unch, is_delta = WP.build_probe_delta(p2, r1["probe_queue_shas"], q2)
        self.assertTrue(is_delta)
        st2 = self._status_doc(now + 15)
        stack, box = self._hash_meter(AG, WP)
        with stack:
            r2, _, _ = AG.sync("ag-inc", {"clock": round(now + 15), "status": st2, "probe_delta": True, "probe": delta,
                                          "probe_unchanged_queues": unch, "probe_sha": sha2}, t=now + 15)
        self.assertFalse(r2["need_full_probe"])
        self.assertEqual((r2["probe_sha"], r2["probe_queue_shas"]), (sha2, q2))
        self.assertEqual(AG._load_state("ag-inc")["probe"], p2)
        self.assertLess(box[0], 1.2 * (nbytes(delta) + nbytes(st2)))   # 改前合并后整份重算 3 遍，远超增量体本身
        self.assertLess(box[0], nbytes(p2) / 2)

    def test_perf_client_hashes_each_queue_once_per_round(self):
        """#572 审查（第 17 维）：Agent 每轮整份 probe 哈希与清单增量共用同一组清单哈希，每条清单只序列化一次。"""
        import copy
        now = time.time()
        st = self._status_doc(now)
        (self.hdir / "status.json").write_text(json.dumps(st), encoding="utf-8")
        self.agent._probe_spec = {"host": "ag-inc", "queues": []}
        p1 = self._bulky_probe(now)
        p2 = copy.deepcopy(p1)
        p2["t"] = now + 15
        p2["queues"][self.q1_mid]["marks"] = {"a1.done": now}
        wp = LA._load_worker_pure(self.agent.worker_home, require="probe_hashes")
        self.assertIsNotNone(wp)
        nbytes = lambda o: len(json.dumps(o, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))  # noqa: E731
        sent: list[dict] = []
        orig_req = self.agent.http.request

        def spy_req(method, path, body=None, timeout=30.0, **kw):
            if path == "/api/agent/sync":
                sent.append(dict(body or {}))
            return orig_req(method, path, body=body, timeout=timeout, **kw)

        with mock.patch.object(AG, "_bundle_sha", return_value=None), \
             mock.patch.object(self.agent, "_run_probe_spec", side_effect=[p1, p2]), \
             mock.patch.object(self.agent.http, "request", side_effect=spy_req):
            self.assertTrue(self.agent.sync_once()[0])
            stack, box = self._hash_meter(wp)
            with stack:
                self.assertTrue(self.agent.sync_once()[0])
        self.assertTrue(sent[-1].get("probe_delta"))
        self.assertTrue(sent[-1].get("status_unchanged"))
        self.assertLess(box[0], 1.2 * (nbytes(p2) + nbytes(st)))   # 改前整份哈希与逐清单哈希各序列化一遍，约 2 倍

    def test_worker_alive_change_persists_while_status_unchanged(self):
        """#599 × #572：worker 停着时 status 哈希不变走跳过，worker_alive 变了也要当轮落盘，不被纯心跳节流吞掉。"""
        now = time.time()
        st = self._status_doc(now - 600)
        r1, _, _ = AG.sync("ag-inc", {"clock": round(now), "status": st}, t=now)
        r2, _, _ = AG.sync("ag-inc", {"clock": round(now + 15), "status_unchanged": True, "status_sha": r1["status_sha"],
                                      "worker_alive": False}, t=now + 15)
        self.assertFalse(r2["need_full_status"])
        disk = json.loads(AG._state_file("ag-inc").read_text(encoding="utf-8"))
        self.assertIs(disk["worker_alive"], False)
        self.assertEqual(disk["status"], st)

    def test_unchanged_or_delta_without_sha_asks_for_full(self):
        """#572 审查：status_unchanged 不带 status_sha、probe_delta 不带 probe_sha 时不盲目复用，要求全量补发。"""
        now = time.time()
        st = self._status_doc(now)
        pr = self._probe_doc(now)
        r1, _, _ = AG.sync("ag-inc", {"clock": round(now), "status": st, "probe": pr}, t=now)
        from labmon.worker import pure as WP
        pr2 = dict(pr, t=now + 15)
        delta, unch, _ = WP.build_probe_delta(dict(pr2, queues=dict(pr2["queues"], **{"q:new": {"jobs": []}})), r1["probe_queue_shas"])
        r2, _, _ = AG.sync("ag-inc", {"clock": round(now + 15), "status_unchanged": True,
                                      "probe_delta": True, "probe": delta, "probe_unchanged_queues": unch}, t=now + 15)
        self.assertTrue(r2["need_full_status"])
        self.assertTrue(r2["need_full_probe"])
        disk = AG._load_state("ag-inc")
        self.assertEqual(disk["status"], st)
        self.assertEqual(disk["probe"]["queues"], pr["queues"])

    def test_ack_binds_to_responding_entry_when_poll_rotates_mid_request(self):
        """#572 审查：Sync 等入口 A 的响应时 Poll 线程把入口轮转到 B，确认基线仍记在 A；下一轮增量体只发 A，B（可能是旧版）收不到残缺增量。"""
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from labmon.worker import pure as WP

        now = time.time()
        st = self._status_doc(now)
        pr = self._probe_doc(now)
        (self.hdir / "status.json").write_text(json.dumps(st), encoding="utf-8")
        a_calls: list[dict] = []
        b_calls: list[dict] = []
        hook = {"rotate": None}

        def reply(handler, calls, with_sha):
            n = int(handler.headers.get("Content-Length") or 0)
            calls.append(json.loads(handler.rfile.read(n).decode("utf-8")))
            if hook["rotate"]:
                hook["rotate"]()                  # 模拟 Poll 线程在这一刻把共享入口轮转走
                hook["rotate"] = None
            resp = {"ok": True, "server_time": now, "sync_interval": 15}
            if with_sha:
                resp.update(status_sha=WP.sync_content_hash(st), probe_sha=WP.probe_hashes(pr)[0], probe_queue_shas=WP.probe_queue_hashes(pr),
                            need_full_status=False, need_full_probe=False)
            out = json.dumps(resp).encode("utf-8")
            handler.send_response(200)
            handler.send_header("Content-Type", "application/json")
            handler.send_header("Content-Length", str(len(out)))
            handler.end_headers()
            handler.wfile.write(out)

        class _A(BaseHTTPRequestHandler):
            def do_POST(self):
                reply(self, a_calls, True)

            def log_message(self, fmt, *args):
                pass

        class _B(BaseHTTPRequestHandler):
            def do_POST(self):
                reply(self, b_calls, False)       # 旧版：不认增量字段

            def log_message(self, fmt, *args):
                pass

        srv_a, srv_b = HTTPServer(("127.0.0.1", 0), _A), HTTPServer(("127.0.0.1", 0), _B)
        ths = [threading.Thread(target=s.serve_forever, daemon=True) for s in (srv_a, srv_b)]
        for th in ths:
            th.start()
        try:
            ua, ub = f"http://127.0.0.1:{srv_a.server_address[1]}", f"http://127.0.0.1:{srv_b.server_address[1]}"
            ag = LA.LabmonAgent([ua, ub], "ag-inc", self.agent_tok, data_root=self.work_dir.as_posix(),
                                worker_home=self.wh_dir.as_posix(), interval=5, poll_timeout=1)
            ag._probe_spec = {"host": "ag-inc", "queues": []}
            with mock.patch.object(ag, "_run_probe_spec", return_value=pr):
                hook["rotate"] = ag.http._rotate
                self.assertEqual(ag.sync_once(), (True, 200))
                self.assertEqual(ag.http.current_url(), ub)
                self.assertEqual(ag._ack_url, ua)
                self.assertEqual(ag.sync_once(), (True, 200))
            self.assertEqual(len(a_calls), 2)
            self.assertTrue(a_calls[1].get("status_unchanged"))
            self.assertTrue(a_calls[1].get("probe_unchanged"))
            self.assertEqual(b_calls, [])
        finally:
            for s in (srv_a, srv_b):
                s.shutdown()
                s.server_close()
            for th in ths:
                th.join(timeout=3)

    def test_externally_rewritten_state_is_reverified(self):
        """#572 审查：状态文件被外部改写（正文变了、摘要字段没变）后，不再信任落盘摘要，按正文重算后要求全量补发。"""
        from labmon.state import write_atomic
        now = time.time()
        st = self._status_doc(now)
        pr = self._probe_doc(now)
        r1, _, _ = AG.sync("ag-inc", {"clock": round(now), "status": st, "probe": pr}, t=now)
        sf = AG._state_file("ag-inc")
        disk = json.loads(sf.read_text(encoding="utf-8"))
        disk["status"]["pid"] = 1
        disk["probe"]["queues"][self.q3_mid]["marks"] = {"b1.done": 1.0, "fake.done": 2.0}
        write_atomic(sf, json.dumps(disk))
        r2, _, _ = AG.sync("ag-inc", {"clock": round(now + 15), "status_unchanged": True, "status_sha": r1["status_sha"],
                                      "probe_unchanged": True, "probe_sha": r1["probe_sha"], "probe_t": now + 15}, t=now + 15)
        self.assertTrue(r2["need_full_status"])
        self.assertTrue(r2["need_full_probe"])
        self.assertNotEqual(r2["status_sha"], r1["status_sha"])
        self.assertNotEqual(r2["probe_sha"], r1["probe_sha"])

    def test_merged_probe_total_size_is_bounded(self):
        """#572 审查：清单级增量逐轮只增不删时，合并后的 probe 也不能超过单次 sync 上限；超了拒收并要求全量（全量自身受请求体上限约束）。"""
        from labmon.worker import pure as WP
        now = time.time()
        pr = self._probe_doc(now)
        with mock.patch.object(AG, "SYNC_MAX_BYTES", 6000):
            r, _, _ = AG.sync("ag-inc", {"clock": round(now), "status": None, "probe": pr}, t=now)
            acked, base = r["probe_queue_shas"], pr
            for i in range(10):
                cur = dict(base, t=now + i, queues=dict(base["queues"], **{"q:grow%d" % i: {"log_tail": ["y" * 900]}}))
                sha, qs = WP.probe_hashes(cur)
                delta, unch, _ = WP.build_probe_delta(cur, acked, qs)
                r, _, _ = AG.sync("ag-inc", {"clock": round(now + i), "status": None, "probe_delta": True, "probe": delta,
                                             "probe_unchanged_queues": unch, "probe_sha": sha}, t=now + 1 + i)
                if r["need_full_probe"]:
                    break
                acked, base = r["probe_queue_shas"], cur
            self.assertTrue(r["need_full_probe"])
            stored = AG._load_state("ag-inc")["probe"]
            self.assertLessEqual(len(json.dumps(stored, ensure_ascii=False, separators=(",", ":")).encode("utf-8")), 6000)

    def test_agent_and_pure_standalone_import_py38_clean(self):
        """确保 labmon_agent.py 与 worker/pure.py 无 labmon 包依赖且仅用 Python 3.8 兼容语法。"""
        import subprocess
        import sys
        pkg_dir = Path(__file__).resolve().parent.parent / "labmon"
        code = (
            "import sys; "
            f"sys.path.insert(0, {str(pkg_dir)!r}); "
            "import labmon_agent, worker.pure as p; "
            "assert 'labmon' not in sys.modules; "
            "assert callable(p.probe_hashes) and callable(p.merge_probe_delta); "
            "assert labmon_agent._load_worker_pure(require='probe_hashes') is not None"
        )
        r = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)

    def test_agent_reset_hist_all_tags_and_validation(self):
        """#784：出站 Agent _op_reset_hist、agent.reset_hist 与 AgentLink.op 支持 all_tags 并校验互斥与空参。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            wh = d / "labmon"
            ag = LA.LabmonAgent(["http://127.0.0.1:1"], "ag-rh", "lma_test", data_root=str(d), worker_home=str(wh))
            ag.ensure_bundle = lambda *_a, **_kw: (True, "ok")

            # 1. 空参与互斥拒绝
            r_empty = ag.execute_op("reset_hist", {"worker_home": str(wh), "project": "pa"})
            self.assertFalse(r_empty["ok"])
            self.assertEqual(r_empty["rc"], 2)
            r_both = ag.execute_op("reset_hist", {"worker_home": str(wh), "project": "pa", "tag": "t1", "all_tags": True})
            self.assertFalse(r_both["ok"])
            self.assertEqual(r_both["rc"], 2)

            # 2. 先写普通 tag 规则，再写 all_tags=True 规则：共存落盘、格式与 normalize_hist_resets 一致
            r_tag = ag.execute_op("reset_hist", {"worker_home": str(wh), "project": "pa", "tag": "t1"})
            self.assertTrue(r_tag["ok"], r_tag)
            r_all = ag.execute_op("reset_hist", {"worker_home": str(wh), "project": "pa", "all_tags": True})
            self.assertTrue(r_all["ok"], r_all)
            self.assertTrue((r_all.get("data") or {}).get("all_tags"))
            rules = json.loads((wh / "hist_reset.json").read_text(encoding="utf-8"))["rules"]
            self.assertEqual(len(rules), 2)
            self.assertTrue(any(r["project"] == "pa" and r.get("tag") == "t1" and not r.get("all_tags") for r in rules))
            self.assertTrue(any(r["project"] == "pa" and r.get("tag") is None and r.get("name") is None and r.get("all_tags") is True for r in rules))

            # 3. agent.reset_hist 与 link.link_for(agent_host).op("reset_hist") 透传 all_tags=True
            from labmon import link as LK
            h_ag = CF.host_defaults({"id": "ag-rh", "transport": "agent", "worker_home": str(wh)})
            seen = []

            def fake_dispatch(hid, op, payload=None, **kw):
                seen.append((hid, op, dict(payload or {})))
                return ag.execute_op(op, payload or {})

            with mock.patch.object(AG, "dispatch", side_effect=fake_dispatch):
                res1 = AG.reset_hist(h_ag, "pa", all_tags=True)
                self.assertEqual(res1["rc"], 0, res1)
                res2 = LK.link_for(h_ag).op("reset_hist", {"worker_home": str(wh), "project": "pa", "all_tags": True})
                self.assertTrue(res2["ok"], res2)
            self.assertEqual(len(seen), 2)
            self.assertTrue(seen[0][2].get("all_tags"))
            self.assertTrue(seen[1][2].get("all_tags"))


class TestWindowsAgentInstallAndLog(unittest.TestCase):
    """Issue #828：原生 Windows Task Scheduler 无弹窗安装/卸载、跨 labmon update 稳定入口、全平台 --python/--worker-home 透传与 --log-file 轮转。"""

    def test_all_platforms_install_passes_python_and_worker_home(self):
        """全平台修复：macOS / Linux / Windows _install_service() 均透传 --worker-home 与 --python。"""
        import argparse
        import plistlib
        import subprocess
        import xml.etree.ElementTree as ET

        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            dr = d / "work"
            wh = d / "custom_wh"
            py_abs = d / "my_venv" / "bin" / "python"
            base_args = dict(
                url="https://board.example.com",
                host="dev-01",
                token="lma_secret_tok_828",
                token_file=None,
                ca=None,
                tls_server_name=None,
                data_root=str(dr),
                worker_home=str(wh),
                python=str(py_abs),
                interval=15,
            )

            # 1. macOS launchd
            mac_home = d / "mac_home"
            mac_home.mkdir()
            with mock.patch.object(LA.sys, "platform", "darwin"), \
                    mock.patch.dict(os.environ, {"HOME": str(mac_home)}), \
                    mock.patch.object(LA.os, "getuid", return_value=501, create=True), \
                    mock.patch.object(LA.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")):
                self.assertEqual(LA._install_service(argparse.Namespace(**base_args)), 0)
            plist = plistlib.loads((mac_home / "Library" / "LaunchAgents" / "com.labmon.agent.dev-01.plist").read_bytes())
            pa = plist["ProgramArguments"]
            self.assertIn("--worker-home", pa)
            self.assertEqual(pa[pa.index("--worker-home") + 1], str(wh))
            self.assertIn("--python", pa)
            self.assertEqual(pa[pa.index("--python") + 1], str(py_abs))
            self.assertNotIn("lma_secret_tok_828", " ".join(pa))

            # 2. Linux systemd（同时验证纯命令名 --python python3.11 原样保留不被错误拼接为当前目录路径）
            lin_home = d / "lin_home"
            lin_home.mkdir()
            lin_args = dict(base_args, python="python3.11")
            with mock.patch.object(LA.sys, "platform", "linux"), \
                    mock.patch.dict(os.environ, {"HOME": str(lin_home)}), \
                    mock.patch.object(LA.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")):
                self.assertEqual(LA._install_service(argparse.Namespace(**lin_args)), 0)
            unit_txt = (lin_home / ".config" / "systemd" / "user" / "labmon-agent-dev-01.service").read_text(encoding="utf-8")
            self.assertIn(f'"--worker-home" "{wh}"', unit_txt)
            self.assertIn('"--python" "python3.11"', unit_txt)
            self.assertNotIn("lma_secret_tok_828", unit_txt)

            # 3. Windows Task Scheduler
            win_home = d / "win_home"
            win_local = d / "win_local"
            win_home.mkdir()
            win_local.mkdir()
            captured_xml = []

            def fake_win_run(argv, **kw):
                if argv[:2] == ["whoami", "/user"]:
                    return subprocess.CompletedProcess(argv, 0, '"WINPC\\alice","S-1-5-21-1001"\n', "")
                if argv[:2] == ["schtasks", "/Create"]:
                    xml_p = argv[argv.index("/XML") + 1]
                    captured_xml.append(Path(xml_p).read_text(encoding="utf-16"))
                return subprocess.CompletedProcess(argv, 0, "", "")

            with mock.patch.object(LA.sys, "platform", "win32"), \
                    mock.patch.dict(os.environ, {"HOME": str(win_home), "USERPROFILE": str(win_home), "LOCALAPPDATA": str(win_local)}), \
                    mock.patch.object(LA.subprocess, "run", side_effect=fake_win_run):
                self.assertEqual(LA._install_service(argparse.Namespace(**base_args)), 0)
            self.assertEqual(len(captured_xml), 1)
            ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
            root = ET.fromstring(captured_xml[0])
            args_txt = root.findtext(".//t:Actions/t:Exec/t:Arguments", namespaces=ns) or ""
            self.assertIn("--worker-home", args_txt)
            self.assertIn(str(wh), args_txt)
            self.assertIn("--python", args_txt)
            self.assertIn(str(py_abs), args_txt)
            self.assertNotIn("lma_secret_tok_828", captured_xml[0])

            # 4. 非法 host_id 拒绝
            with self.assertRaises(ValueError):
                LA._install_service(argparse.Namespace(**dict(base_args, host="../bad host")))

    def test_log_file_when_stderr_none_and_rotation(self):
        """pythonw.exe 无窗启动（sys.stderr is None）通过 --log-file 完整落盘，超上限自动轮转到 .1。"""
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            lf = d / "logs" / "agent-win.log"
            prev_f, prev_m = LA._LOG_FILE, LA._LOG_MAX_BYTES
            try:
                LA._configure_log_file(str(lf), max_bytes=1024)
                with mock.patch.object(LA.sys, "stderr", None):
                    LA._log("首条无窗日志 hello")
                    self.assertTrue(lf.is_file())
                    self.assertIn("首条无窗日志 hello", lf.read_text(encoding="utf-8"))
                    # 写入超过 1024 字节触发单份轮转
                    for i in range(20):
                        LA._log("轮转测试载荷-%02d-" % i + "x" * 80)
                bak = Path(str(lf) + ".1")
                self.assertTrue(bak.is_file(), "超过 max_bytes 后应生成 .1 轮转备份")
                self.assertLessEqual(lf.stat().st_size, 1024)
                self.assertIn("轮转测试载荷-19-", lf.read_text(encoding="utf-8"))
            finally:
                LA._configure_log_file(prev_f, prev_m)

            # 验证 main(["run", ..., "--log-file", ...]) 在异常退出时同样落盘并恢复模块状态
            lf2 = d / "logs" / "main_err.log"
            with mock.patch.object(LA.sys, "stderr", None), \
                    mock.patch.dict(os.environ, {"HOME": str(d)}, clear=False):
                os.environ.pop("LABMON_AGENT_TOKEN", None)
                with self.assertRaises(RuntimeError):
                    LA.main(["run", "--url", "https://board.example.com", "--host", "win-no-tok", "--log-file", str(lf2)])
            self.assertTrue(lf2.is_file())
            self.assertIn("未找到 Agent 令牌", lf2.read_text(encoding="utf-8"))
            self.assertEqual(LA._LOG_FILE, prev_f)

    def test_win_install_at_logon_at_startup_icacls_xml_and_pythonw(self):
        """Windows install 默认免提权 AtLogOn、--at-startup S4U、icacls 收紧 ACL、pythonw.exe 优先与回退、XML 全部稳定性配置。"""
        import argparse
        import io
        import subprocess
        import xml.etree.ElementTree as ET
        from contextlib import redirect_stdout

        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            win_home = d / "home"
            win_local = d / "local"
            py_dir = d / "py311"
            win_home.mkdir()
            win_local.mkdir()
            py_dir.mkdir()
            py_exe = py_dir / "python.exe"
            pyw_exe = py_dir / "pythonw.exe"
            py_exe.write_text("", encoding="utf-8")
            pyw_exe.write_text("", encoding="utf-8")
            src_script = d / "Downloads" / "labmon_agent.py"
            src_script.parent.mkdir()
            src_script.write_text("# standalone agent copy\n", encoding="utf-8")

            calls = []
            xmls = []

            def fake_run(argv, **kw):
                calls.append(list(argv))
                if argv[:2] == ["whoami", "/user"]:
                    return subprocess.CompletedProcess(argv, 0, '"DESK\\bob","S-1-5-21-999"\n', "")
                if argv[:2] == ["schtasks", "/Create"]:
                    xml_p = argv[argv.index("/XML") + 1]
                    xmls.append(Path(xml_p).read_text(encoding="utf-16"))
                return subprocess.CompletedProcess(argv, 0, "", "")

            ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
            args = argparse.Namespace(
                url="https://board.example.com", host="win-pc", token="lma_win_secret_1",
                token_file=None, ca=None, tls_server_name=None,
                data_root=str(d / "work"), worker_home=None, python=None, interval=15,
                log_file=None, at_startup=False,
            )
            buf = io.StringIO()
            with mock.patch.object(LA.sys, "platform", "win32"), \
                    mock.patch.object(LA.sys, "executable", str(py_exe)), \
                    mock.patch.object(LA, "__file__", str(src_script)), \
                    mock.patch.dict(os.environ, {"HOME": str(win_home), "USERPROFILE": str(win_home), "LOCALAPPDATA": str(win_local)}), \
                    mock.patch.object(LA.subprocess, "run", side_effect=fake_run), \
                    redirect_stdout(buf):
                self.assertEqual(LA._install_service(args), 0)

            out_txt = buf.getvalue()
            self.assertIn("--at-startup", out_txt)
            # 独立单文件应落位稳定 ~/.local/share/labmon/labmon_agent.py
            stable_agent = win_home / ".local" / "share" / "labmon" / "labmon_agent.py"
            self.assertTrue(stable_agent.is_file())
            self.assertEqual(stable_agent.read_text(encoding="utf-8"), "# standalone agent copy\n")

            # icacls 收紧 token 文件权限
            tok_file = win_home / ".config" / "labmon" / "agent-win-pc.token"
            icacls_calls = [c for c in calls if c and c[0] == "icacls"]
            self.assertEqual(len(icacls_calls), 1)
            self.assertEqual(icacls_calls[0], ["icacls", str(tok_file), "/inheritance:r", "/grant:r", "*S-1-5-21-999:(F)"])

            # 校验默认 AtLogOn XML 字段
            root = ET.fromstring(xmls[-1])
            self.assertIsNotNone(root.find(".//t:Triggers/t:LogonTrigger", ns))
            self.assertIsNone(root.find(".//t:Triggers/t:BootTrigger", ns))
            self.assertEqual(root.findtext(".//t:Principals/t:Principal/t:LogonType", namespaces=ns), "InteractiveToken")
            self.assertEqual(root.findtext(".//t:Principals/t:Principal/t:RunLevel", namespaces=ns), "LeastPrivilege")
            self.assertEqual(root.findtext(".//t:Settings/t:ExecutionTimeLimit", namespaces=ns), "PT0S")
            self.assertEqual(root.findtext(".//t:Settings/t:RestartOnFailure/t:Count", namespaces=ns), "999")
            self.assertEqual(root.findtext(".//t:Settings/t:RestartOnFailure/t:Interval", namespaces=ns), "PT1M")
            self.assertEqual(root.findtext(".//t:Settings/t:DisallowStartIfOnBatteries", namespaces=ns), "false")
            self.assertEqual(root.findtext(".//t:Settings/t:StopIfGoingOnBatteries", namespaces=ns), "false")
            self.assertEqual(root.findtext(".//t:Settings/t:MultipleInstancesPolicy", namespaces=ns), "IgnoreNew")
            cmd_txt = root.findtext(".//t:Actions/t:Exec/t:Command", namespaces=ns) or ""
            arg_txt = root.findtext(".//t:Actions/t:Exec/t:Arguments", namespaces=ns) or ""
            self.assertEqual(cmd_txt, str(pyw_exe))
            self.assertNotIn(".vbs", cmd_txt.lower() + arg_txt.lower())
            self.assertNotIn("wscript", cmd_txt.lower() + arg_txt.lower())
            self.assertIn(str(stable_agent), arg_txt)
            self.assertIn("--log-file", arg_txt)
            self.assertNotIn("lma_win_secret_1", xmls[-1])
            self.assertIn(["schtasks", "/Run", "/TN", "labmon-agent-win-pc"], calls)
            # 临时 XML 已清理
            self.assertEqual(list((win_home / ".local" / "state" / "labmon").glob(".task-*.xml")), [])

            # 场景 2：--at-startup 模式（S4U + BootTrigger + HighestAvailable）且无 pythonw.exe 时回退 python.exe
            pyw_exe.unlink()
            args_boot = argparse.Namespace(**dict(vars(args), at_startup=True))
            buf2 = io.StringIO()
            with mock.patch.object(LA.sys, "platform", "win32"), \
                    mock.patch.object(LA.sys, "executable", str(py_exe)), \
                    mock.patch.object(LA, "__file__", str(src_script)), \
                    mock.patch.dict(os.environ, {"HOME": str(win_home), "USERPROFILE": str(win_home), "LOCALAPPDATA": str(win_local)}), \
                    mock.patch.object(LA.subprocess, "run", side_effect=fake_run), \
                    redirect_stdout(buf2):
                self.assertEqual(LA._install_service(args_boot), 0)
            root2 = ET.fromstring(xmls[-1])
            self.assertIsNotNone(root2.find(".//t:Triggers/t:BootTrigger", ns))
            self.assertIsNone(root2.find(".//t:Triggers/t:LogonTrigger", ns))
            self.assertEqual(root2.findtext(".//t:Principals/t:Principal/t:LogonType", namespaces=ns), "S4U")
            self.assertEqual(root2.findtext(".//t:Principals/t:Principal/t:RunLevel", namespaces=ns), "HighestAvailable")
            self.assertEqual(root2.findtext(".//t:Actions/t:Exec/t:Command", namespaces=ns), str(py_exe))
            self.assertNotIn("--at-startup", buf2.getvalue())

            # 场景 3：LabmonAgent 在 pythonw.exe 下未传 --python 时自动用同目录 python.exe 跑子进程
            pyw_exe.write_text("", encoding="utf-8")
            with mock.patch.object(LA.sys, "platform", "win32"), \
                    mock.patch.object(LA.sys, "executable", str(pyw_exe)), \
                    mock.patch.object(LA, "_HttpClient", return_value=mock.MagicMock()):
                self.assertEqual(LA._prefer_console_python(str(pyw_exe)), str(py_exe))
                ag_auto = LA.LabmonAgent(["https://board.example.com"], "win-pc", "lma_t", data_root=str(d / "work"))
                self.assertEqual(ag_auto.python_bin, str(py_exe))
                ag_explicit = LA.LabmonAgent(["https://board.example.com"], "win-pc", "lma_t", data_root=str(d / "work"), python_bin=str(pyw_exe))
                self.assertEqual(ag_explicit.python_bin, str(pyw_exe))

    def test_win_install_dist_launcher_survives_labmon_update_and_matches_dist_resolve_fixed(self):
        """真实上游集成断言：客户端 versions/<commit> 场景生成极薄稳定启动器，与 dist.resolve_fixed 同口径，跨 labmon update 删旧版后照常运行。"""
        import argparse
        import shutil
        import subprocess
        import sys
        import xml.etree.ElementTree as ET
        from labmon import dist as DS

        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            win_home = d / "home"
            win_local = d / "local"
            base_py_dir = d / "base_py311"
            win_home.mkdir()
            win_local.mkdir()
            base_py_dir.mkdir()
            base_pyw = base_py_dir / "pythonw.exe"
            base_pyw.write_text("", encoding="utf-8")

            dist_root = win_local / "labmon"
            v1_dir = dist_root / "versions" / "1111111"
            v2_dir = dist_root / "versions" / "2222222"
            v1_cmd = v1_dir / "Scripts" / "labmon.exe"
            v2_cmd = v2_dir / "Scripts" / "labmon.exe"
            v1_py = v1_dir / "Scripts" / "python.exe"
            v1_agent = v1_dir / "Lib" / "site-packages" / "labmon" / "labmon_agent.py"
            v2_agent = v2_dir / "Lib" / "site-packages" / "labmon" / "labmon_agent.py"
            for p in (v1_cmd, v2_cmd, v1_py, v1_agent, v2_agent):
                p.parent.mkdir(parents=True, exist_ok=True)
            v1_cmd.write_text("", encoding="utf-8")
            v2_cmd.write_text("", encoding="utf-8")
            v1_py.write_text("", encoding="utf-8")
            v1_agent.write_text('import sys; print("VER=v1 ARGS=" + " ".join(sys.argv[1:]))\n', encoding="utf-8")
            v2_agent.write_text('import sys; print("VER=v2 ARGS=" + " ".join(sys.argv[1:]))\n', encoding="utf-8")

            # 1. 按 #837 dist._install_win_entry 真实原生 .exe + .labmon-target 布局验证（兼容历史 .cmd）
            bin_dir = dist_root / "bin"
            bin_dir.mkdir(parents=True, exist_ok=True)
            fixed_exe = bin_dir / "labmon.exe"
            fixed_exe.write_text("", encoding="utf-8")
            target_mark = bin_dir / DS.WIN_TARGET_MARK
            target_mark.write_text(f"{v1_cmd}\n", encoding="utf-8")

            # 真实上游集成断言：dist.resolve_fixed 与 LA._resolve_agent_from_dist_bin 解析出同一版本目录
            self.assertEqual(DS.resolve_fixed(fixed_exe), v1_cmd.resolve())
            self.assertEqual(Path(LA._resolve_agent_from_dist_bin(str(bin_dir))).resolve(), v1_agent.resolve())

            captured_xml = []

            def fake_run(argv, **kw):
                if argv[:2] == ["whoami", "/user"]:
                    return subprocess.CompletedProcess(argv, 0, b'"DESK\\alice","S-1-5-21-555"\r\n', b"")
                if argv[:2] == ["schtasks", "/Create"]:
                    captured_xml.append(Path(argv[argv.index("/XML") + 1]).read_text(encoding="utf-16"))
                return subprocess.CompletedProcess(argv, 0, b"", b"")

            args = argparse.Namespace(
                url="https://board.example.com", host="win-upd", token="lma_upd_tok",
                token_file=None, ca=None, tls_server_name=None,
                data_root=str(d / "work"), worker_home=None, python=None, interval=15,
                log_file=None, at_startup=False,
            )
            with mock.patch.object(LA.sys, "platform", "win32"), \
                    mock.patch.object(LA.sys, "executable", str(v1_py)), \
                    mock.patch.object(LA.sys, "base_prefix", str(base_py_dir)), \
                    mock.patch.object(LA, "__file__", str(v1_agent)), \
                    mock.patch.dict(os.environ, {"HOME": str(win_home), "USERPROFILE": str(win_home), "LOCALAPPDATA": str(win_local)}), \
                    mock.patch.object(LA.subprocess, "run", side_effect=fake_run):
                self.assertEqual(LA._install_service(args), 0)

            launcher = dist_root / "agent-launcher-win-upd.py"
            self.assertTrue(launcher.is_file())
            ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
            root = ET.fromstring(captured_xml[0])
            # Command 指向稳定 base_prefix 的 pythonw.exe，绝不指向 versions/1111111；UserId 优先写纯 ASCII SID
            cmd_txt = root.findtext(".//t:Actions/t:Exec/t:Command", namespaces=ns) or ""
            arg_txt = root.findtext(".//t:Actions/t:Exec/t:Arguments", namespaces=ns) or ""
            self.assertEqual(cmd_txt, str(base_pyw))
            self.assertNotIn("1111111", cmd_txt + arg_txt)
            self.assertIn(str(launcher), arg_txt)
            self.assertEqual(root.findtext(".//t:Principals/t:Principal/t:UserId", namespaces=ns), "S-1-5-21-555")

            # 模拟 labmon update（原生 .exe + .labmon-target）：切换到 v2 并彻底删除 v1 目录
            target_mark.write_text(f"{v2_cmd}\n", encoding="utf-8")
            shutil.rmtree(v1_dir)
            self.assertEqual(DS.resolve_fixed(fixed_exe), v2_cmd.resolve())

            # 直接执行极薄稳定启动器：自动动态解析 .labmon-target 并运行 v2，且透传参数
            r_exec = subprocess.run(
                [sys.executable, str(launcher), "run", "--host", "win-upd"],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(r_exec.returncode, 0, r_exec.stderr)
            self.assertIn("VER=v2 ARGS=run --host win-upd", r_exec.stdout)

            # 2. 兼容历史/回退 bin/labmon.cmd：移除 .exe/.labmon-target 改为 labmon.cmd 仍能解析运行 v2
            fixed_exe.unlink()
            target_mark.unlink()
            fixed_cmd = bin_dir / "labmon.cmd"
            fixed_cmd.write_text(DS._win_cmd_content(v2_cmd), encoding="utf-8")
            self.assertEqual(DS.resolve_fixed(fixed_cmd), v2_cmd.resolve())
            self.assertEqual(Path(LA._resolve_agent_from_dist_bin(str(bin_dir))).resolve(), v2_agent.resolve())
            r_cmd = subprocess.run(
                [sys.executable, str(launcher), "run", "--host", "win-upd"],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(r_cmd.returncode, 0, r_cmd.stderr)
            self.assertIn("VER=v2 ARGS=run --host win-upd", r_cmd.stdout)

            # 3. 固定入口全部丢失时回退到稳定副本 ~/.local/share/labmon/labmon_agent.py
            fixed_cmd.unlink()
            fb = win_home / ".local" / "share" / "labmon" / "labmon_agent.py"
            fb.parent.mkdir(parents=True, exist_ok=True)
            fb.write_text('import sys; print("VER=fallback ARGS=" + " ".join(sys.argv[1:]))\n', encoding="utf-8")
            r_fb = subprocess.run(
                [sys.executable, str(launcher), "run", "--host", "win-upd"],
                capture_output=True, text=True, timeout=15,
            )
            self.assertEqual(r_fb.returncode, 0, r_fb.stderr)
            self.assertIn("VER=fallback ARGS=run --host win-upd", r_fb.stdout)

    def test_win_current_user_cp936_chinese_name_uses_ascii_sid_without_corruption(self):
        """P2 回归：非 UTF-8 代码页（CP936）含中文用户名时，_win_current_user 完整解码或安全丢弃损坏名，Task XML UserId 优先写纯 ASCII SID。"""
        import argparse
        import subprocess
        import xml.etree.ElementTree as ET

        # 合成 CP936 编码的中文用户名 + ASCII SID（在 UTF-8 环境下固定 UTF-8 解码会产出 \ufffd）
        cp936_out = '"DESK\\张三","S-1-5-21-8888-1001"\r\n'.encode("gbk")
        with mock.patch.object(LA.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, cp936_out, b"")):
            acct, sid = LA._win_current_user()
        self.assertEqual(sid, "S-1-5-21-8888-1001")
        self.assertEqual(acct, "DESK\\张三")

        # 若出现不可识别代码页导致解码出 \ufffd，绝不把含 \ufffd 的损坏用户名当作有效身份，改从 Unicode 环境变量回退且 SID 仍优先
        bad_bytes = b'"DESK\\\x80\x81","S-1-5-21-8888-1002"\r\n'
        with mock.patch.object(LA.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, bad_bytes, b"")), \
                mock.patch.dict(os.environ, {"USERDOMAIN": "DESK", "USERNAME": "张三"}, clear=False):
            acct2, sid2 = LA._win_current_user()
        self.assertEqual(sid2, "S-1-5-21-8888-1002")
        self.assertNotIn("\ufffd", acct2 or "")
        self.assertEqual(acct2, "DESK\\张三")

        # 端到端验证 Windows install 在 CP936 中文用户名下将纯 ASCII SID 写入 Task XML 的 LogonTrigger/Principal UserId
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            win_home, win_local = d / "home", d / "local"
            win_home.mkdir()
            win_local.mkdir()
            xmls = []

            def fake_win_run(argv, **kw):
                if argv[:2] == ["whoami", "/user"]:
                    return subprocess.CompletedProcess(argv, 0, cp936_out, b"")
                if argv[:2] == ["schtasks", "/Create"]:
                    xmls.append(Path(argv[argv.index("/XML") + 1]).read_text(encoding="utf-16"))
                return subprocess.CompletedProcess(argv, 0, b"", b"")

            args = argparse.Namespace(
                url="https://board.example.com", host="win-cn", token="lma_cn_tok",
                token_file=None, ca=None, tls_server_name=None,
                data_root=str(d / "work"), worker_home=None, python=None, interval=15,
                log_file=None, at_startup=False,
            )
            with mock.patch.object(LA.sys, "platform", "win32"), \
                    mock.patch.dict(os.environ, {"HOME": str(win_home), "USERPROFILE": str(win_home), "LOCALAPPDATA": str(win_local)}), \
                    mock.patch.object(LA.subprocess, "run", side_effect=fake_win_run):
                self.assertEqual(LA._install_service(args), 0)
            ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
            root = ET.fromstring(xmls[0])
            self.assertEqual(root.findtext(".//t:Triggers/t:LogonTrigger/t:UserId", namespaces=ns), "S-1-5-21-8888-1001")
            self.assertEqual(root.findtext(".//t:Principals/t:Principal/t:UserId", namespaces=ns), "S-1-5-21-8888-1001")
            self.assertNotIn("\ufffd", xmls[0])

    def test_win_uninstall_stops_process_before_delete_and_cleans_files(self):
        """Windows uninstall 先优雅停进程（.stop → schtasks /End → 仅按 PID 兜底 taskkill 无 /T），再注销任务并清理启动器/token，保留数据目录。"""
        import argparse
        import subprocess

        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            win_home = d / "home"
            win_local = d / "local"
            data_root = d / "work"
            (data_root / "projects" / "p1").mkdir(parents=True)
            (data_root / "projects" / "p1" / "keep.txt").write_text("ok", encoding="utf-8")
            win_home.mkdir()
            win_local.mkdir()

            st_dir = win_home / ".local" / "state" / "labmon"
            st_dir.mkdir(parents=True)
            pid_file = st_dir / "agent-win-rm.pid"
            rec_start = 1700000100
            pid_file.write_text(
                json.dumps({"pid": 43210, "host": "win-rm", "t": float(rec_start + 1), "proc_start": rec_start}),
                encoding="utf-8",
            )
            tok_file = win_home / ".config" / "labmon" / "agent-win-rm.token"
            tok_file.parent.mkdir(parents=True)
            tok_file.write_text("lma_old\n", encoding="utf-8")
            launcher = win_local / "labmon" / "agent-launcher-win-rm.py"
            launcher.parent.mkdir(parents=True)
            launcher.write_text("# launcher\n", encoding="utf-8")

            calls = []

            def fake_run(argv, **kw):
                calls.append(list(argv))
                return subprocess.CompletedProcess(argv, 0, "", "")

            # 模拟已核验属于该 Agent 的进程未在宽限期内自停，验证顺序：schtasks /End -> taskkill /PID (无 /T) -> schtasks /Delete
            orig_stop = LA._stop_win_agent
            with mock.patch.object(LA.sys, "platform", "win32"), \
                    mock.patch.dict(os.environ, {"HOME": str(win_home), "USERPROFILE": str(win_home), "LOCALAPPDATA": str(win_local)}), \
                    mock.patch.object(LA, "_pid_alive", return_value=True), \
                    mock.patch.object(LA, "_win_proc_start", return_value=rec_start), \
                    mock.patch.object(LA, "_win_proc_cmdline", return_value='C:\\Python311\\pythonw.exe C:\\Users\\u\\AppData\\Local\\labmon\\agent-launcher-win-rm.py run --host win-rm'), \
                    mock.patch.object(LA.time, "sleep", return_value=None), \
                    mock.patch.object(LA.subprocess, "run", side_effect=fake_run), \
                    mock.patch.object(LA, "_stop_win_agent", lambda hid, tn, **kw: orig_stop(hid, tn, wait_s=0.0, **kw)):
                rc = LA._uninstall_service(argparse.Namespace(host="win-rm"))
            self.assertEqual(rc, 0)
            self.assertEqual(
                calls,
                [
                    ["schtasks", "/End", "/TN", "labmon-agent-win-rm"],
                    ["taskkill", "/PID", "43210", "/F"],
                    ["schtasks", "/Delete", "/TN", "labmon-agent-win-rm", "/F"],
                ],
            )
            self.assertFalse(tok_file.exists())
            self.assertFalse(launcher.exists())
            self.assertFalse(pid_file.exists())
            self.assertTrue((data_root / "projects" / "p1" / "keep.txt").is_file(), "卸载绝不能删除实验数据目录")

        # 额外验证 run_forever 在收到匹配当前 PID 的 .stop 信号文件后优雅退出并清理 .pid/.stop
        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            ag = LA.LabmonAgent(["https://board.example.com"], "win-grace", "lma_t", data_root=str(d / "work"), interval=30)
            ag.sync_once = lambda: (True, 200)
            ag._poll_loop = lambda: None

            def trigger_stop():
                time.sleep(0.15)
                LA._write_atomic(LA._stop_file_path("win-grace"), json.dumps({"pid": os.getpid(), "t": time.time()}))

            with mock.patch.dict(os.environ, {"HOME": str(d), "USERPROFILE": str(d)}):
                t = threading.Thread(target=trigger_stop, daemon=True)
                t.start()
                rc = ag.run_forever()
                t.join(timeout=2.0)
                self.assertEqual(rc, 0)
                self.assertFalse(os.path.exists(LA._pid_file_path("win-grace")))
                self.assertFalse(os.path.exists(LA._stop_file_path("win-grace")))

    def test_win_stop_refuses_to_kill_reused_or_stale_pid(self):
        """P1 回归：强杀前必须核实进程创建时间与命令行身份；PID 复用、其他程序或陈旧无元数据记录绝不 taskkill，仅清理残留文件。"""
        import argparse
        import subprocess

        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            win_home = d / "home"
            win_local = d / "local"
            st_dir = win_home / ".local" / "state" / "labmon"
            st_dir.mkdir(parents=True)
            win_local.mkdir()
            pid_file = st_dir / "agent-win-safe.pid"
            rec_start = 1700000100

            cases = [
                # (名称, pid_file 内容, cur_start, cmdline)
                ("创建时间不匹配（PID 已复用给新训练进程）",
                 json.dumps({"pid": 54321, "host": "win-safe", "t": float(rec_start), "proc_start": rec_start}),
                 rec_start + 3600,
                 'C:\\Python311\\pythonw.exe agent-launcher-win-safe.py run --host win-safe'),
                ("命令行属于训练脚本而非 Agent（即使末尾带 python.exe）",
                 json.dumps({"pid": 54321, "host": "win-safe", "t": float(rec_start), "proc_start": rec_start}),
                 rec_start,
                 '"C:\\Python311\\python.exe" train.py --bin C:\\tools\\python.exe'),
                ("命令行属于另一台主机 Agent",
                 json.dumps({"pid": 54321, "host": "win-safe", "t": float(rec_start), "proc_start": rec_start}),
                 rec_start,
                 'C:\\Python311\\pythonw.exe labmon_agent.py run --host other-box'),
                ("旧版纯数字 PID 文件缺少创建时刻（fail-closed）",
                 "54321\n",
                 rec_start,
                 'C:\\Python311\\pythonw.exe labmon_agent.py run --host win-safe'),
                ("无法读取进程创建时刻（fail-closed）",
                 json.dumps({"pid": 54321, "host": "win-safe", "t": float(rec_start), "proc_start": rec_start}),
                 None,
                 'C:\\Python311\\pythonw.exe labmon_agent.py run --host win-safe'),
            ]
            orig_stop = LA._stop_win_agent
            for label, content, cur_start, cmdline in cases:
                with self.subTest(case=label):
                    pid_file.write_text(content, encoding="utf-8")
                    calls = []

                    def fake_run(argv, **kw):
                        calls.append(list(argv))
                        return subprocess.CompletedProcess(argv, 0, "", "")

                    with mock.patch.object(LA.sys, "platform", "win32"), \
                            mock.patch.dict(os.environ, {"HOME": str(win_home), "USERPROFILE": str(win_home), "LOCALAPPDATA": str(win_local)}), \
                            mock.patch.object(LA, "_pid_alive", return_value=True), \
                            mock.patch.object(LA, "_win_proc_start", return_value=cur_start), \
                            mock.patch.object(LA, "_win_proc_cmdline", return_value=cmdline), \
                            mock.patch.object(LA.subprocess, "run", side_effect=fake_run), \
                            mock.patch.object(LA, "_stop_win_agent", lambda hid, tn, **kw: orig_stop(hid, tn, wait_s=0.0, **kw)):
                        rc = LA._uninstall_service(argparse.Namespace(host="win-safe"))
                    self.assertEqual(rc, 0)
                    self.assertFalse(any(c and c[0] == "taskkill" for c in calls), f"{label} 不应触发 taskkill，实际：{calls}")
                    self.assertFalse(pid_file.exists(), f"{label} 应清理陈旧 pid 文件")

    def test_pid_helpers_reuse_worker_osutil_is_pid_alive(self):
        """P1 回归（真实上游集成断言）：存在 worker/osutil.py 时必须调用其导出的 is_pid_alive / win_proc_start / win_cmdline。"""
        osutil = LA._load_worker_osutil()
        self.assertIsNotNone(osutil, "仓库同目录应加载真实 worker/osutil.py")
        self.assertTrue(hasattr(osutil, "is_pid_alive"))
        self.assertTrue(hasattr(osutil, "win_proc_start"))
        self.assertTrue(hasattr(osutil, "win_cmdline"))
        with mock.patch.object(osutil, "is_pid_alive", return_value=True) as m_alive, \
                mock.patch.object(osutil, "win_proc_start", return_value=1700000123) as m_start, \
                mock.patch.object(osutil, "win_cmdline", return_value="pythonw.exe labmon_agent.py run --host h1") as m_cmd:
            self.assertTrue(LA._pid_alive(12345))
            self.assertEqual(LA._win_proc_start(12345), 1700000123)
            self.assertEqual(LA._win_proc_cmdline(12345), "pythonw.exe labmon_agent.py run --host h1")
            m_alive.assert_called_once_with(12345)
            m_start.assert_called_once_with(12345)
            m_cmd.assert_called_once_with(12345)

    def test_macos_install_creates_custom_log_file_parent_dir(self):
        """P2 回归：macOS 传入尚不存在目录的自定义 --log-file 时，install 必须先创建其父目录避免 launchd 启动失败。"""
        import argparse
        import plistlib
        import subprocess

        with tempfile.TemporaryDirectory() as td:
            d = Path(td).resolve()
            mac_home = d / "mac_home"
            mac_home.mkdir()
            custom_log = mac_home / "new-logs" / "nested" / "agent.log"
            self.assertFalse(custom_log.parent.exists())
            args = argparse.Namespace(
                url="https://board.example.com", host="mac-log", token="lma_mac_log",
                token_file=None, ca=None, tls_server_name=None,
                data_root=str(d / "work"), worker_home=None, python=None, interval=15,
                log_file=str(custom_log), at_startup=False,
            )
            with mock.patch.object(LA.sys, "platform", "darwin"), \
                    mock.patch.dict(os.environ, {"HOME": str(mac_home)}), \
                    mock.patch.object(LA.os, "getuid", return_value=501, create=True), \
                    mock.patch.object(LA.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")):
                self.assertEqual(LA._install_service(args), 0)
            self.assertTrue(custom_log.parent.is_dir(), "install 必须提前创建自定义 --log-file 的父目录")
            plist = plistlib.loads((mac_home / "Library" / "LaunchAgents" / "com.labmon.agent.mac-log.plist").read_bytes())
            self.assertEqual(plist["StandardOutPath"], str(custom_log))
            self.assertEqual(plist["StandardErrorPath"], str(custom_log))

    def test_start_guide_includes_windows_powershell_commands_and_quotes(self):
        """agent.start_guide 返回 POSIX 与原生 Windows PowerShell 双套命令，正确转义单引号且令牌不进命令行参数。"""
        g = AG.start_guide("win-4090", token="lma_a'b", base_url="https://board.example.com/")
        self.assertIn("export LABMON_AGENT_TOKEN='lma_a'\\''b'", g["install_cmd"])
        self.assertIn("python3 ~/.local/share/labmon/labmon_agent.py install", g["install_cmd"])
        self.assertIn("$env:LABMON_AGENT_TOKEN='lma_a''b'", g["win_install_cmd"])
        self.assertIn('python "$HOME\\.local\\share\\labmon\\labmon_agent.py" install', g["win_install_cmd"])
        self.assertIn("--url 'https://board.example.com' --host 'win-4090'", g["win_install_cmd"])
        self.assertIn("$env:LABMON_AGENT_TOKEN='lma_a''b'", g["win_run_cmd"])
        self.assertIn('python "$HOME\\.local\\share\\labmon\\labmon_agent.py" run', g["win_run_cmd"])
        # 令牌只进环境变量，不出现在命令行 --token 参数中
        self.assertNotIn("--token", g["win_install_cmd"])
        self.assertNotIn("--token", g["win_run_cmd"])

    def test_http_client_rotates_on_gateway_and_404_and_preserves_401_403(self):
        """#863：多入口遇 404/502/503/504 自动轮转自愈，不因瞬断切到失效副入口永久卡死；401/403 与单入口绝不误轮转或死循环。"""
        from http.server import BaseHTTPRequestHandler, HTTPServer

        def _start_srv(mode: dict):
            hits: list[str] = []

            class _H(BaseHTTPRequestHandler):
                def _handle(self):
                    hits.append(self.path)
                    st = mode["status"]
                    if st == "drop":
                        self.connection.close()
                        return
                    body = json.dumps({"ok": st == 200, "from": mode["tag"], "error": f"status {st}"}).encode("utf-8")
                    self.send_response(st)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                do_GET = _handle
                do_POST = _handle

                def log_message(self, *_args):
                    pass

            srv = HTTPServer(("127.0.0.1", 0), _H)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            return srv, th, f"http://127.0.0.1:{srv.server_address[1]}", hits

        m1 = {"status": 404, "tag": "s1"}
        m2 = {"status": 200, "tag": "s2"}
        s1, t1, u1, h1 = _start_srv(m1)
        s2, t2, u2, h2 = _start_srv(m2)
        try:
            # 1. 多入口主地址返回 404/502/503/504：单次调用即轮转至健康副入口返回 200
            for err_code in (404, 502, 503, 504):
                h1.clear()
                h2.clear()
                m1["status"] = err_code
                m2["status"] = 200
                hc = LA._HttpClient([u1, u2], "lma_test")
                code, resp = hc.request("POST", "/api/agent/sync", body={"clock": 1}, timeout=5.0)
                self.assertEqual(code, 200, f"HTTP {err_code} 未能轮转到健康入口")
                self.assertEqual(resp.get("from"), "s2")
                self.assertEqual(hc.current_url(), u2)
                self.assertEqual((len(h1), len(h2)), (1, 1))

            # 2. 复现 #863：主入口 u1 单次网络断开切到无前缀 404 副入口 u2；主入口恢复后下一轮立即可自愈回到 u1
            h1.clear()
            h2.clear()
            m1["status"] = "drop"
            m2["status"] = 404
            hc2 = LA._HttpClient([u1, u2], "lma_test")
            code1, _ = hc2.request("POST", "/api/agent/sync", body={"clock": 1}, timeout=5.0)
            self.assertEqual(code1, 404)
            self.assertEqual((len(h1), len(h2)), (1, 1))
            # 主入口恢复正常，下一轮立即恢复成功并留在 u1，绝不永久卡死在 404 副入口
            m1["status"] = 200
            code2, resp2 = hc2.request("POST", "/api/agent/sync", body={"clock": 2}, timeout=5.0)
            self.assertEqual(code2, 200)
            self.assertEqual(resp2.get("from"), "s1")
            self.assertEqual(hc2.current_url(), u1)

            # 3. 全入口均返回 503：各试一次即返回，绝不死循环
            h1.clear()
            h2.clear()
            m1["status"] = 503
            m2["status"] = 503
            hc_all_bad = LA._HttpClient([u1, u2], "lma_test")
            code_bad, _ = hc_all_bad.request("GET", "/api/agent/poll", timeout=5.0)
            self.assertEqual(code_bad, 503)
            self.assertEqual((len(h1), len(h2)), (1, 1))

            # 4. 单入口遇 404/502/503/504：只请求 1 次直接返回，绝不死循环
            for err_code in (404, 502, 503, 504):
                h1.clear()
                m1["status"] = err_code
                hc_one = LA._HttpClient([u1], "lma_test")
                code_one, _ = hc_one.request("GET", "/api/agent/poll", timeout=5.0)
                self.assertEqual(code_one, err_code)
                self.assertEqual(len(h1), 1)

            # 5. 真鉴权失败 401 / 403：绝不轮转到备用入口，也不误吞错误码
            for auth_code in (401, 403):
                h1.clear()
                h2.clear()
                m1["status"] = auth_code
                m2["status"] = 200
                hc_auth = LA._HttpClient([u1, u2], "lma_test")
                code_auth, _ = hc_auth.request("POST", "/api/agent/sync", body={"clock": 1}, timeout=5.0)
                self.assertEqual(code_auth, auth_code)
                self.assertEqual(len(h1), 1)
                self.assertEqual(len(h2), 0, f"HTTP {auth_code} 不应轮转到第二个入口")

            # 6. 显式锁定 base_url 时遇 502/404 不轮转
            h1.clear()
            h2.clear()
            m1["status"] = 502
            m2["status"] = 200
            hc_pin = LA._HttpClient([u1, u2], "lma_test")
            code_pin, _ = hc_pin.request("POST", "/api/agent/sync", body={"clock": 1}, timeout=5.0, base_url=u1)
            self.assertEqual(code_pin, 502)
            self.assertEqual((len(h1), len(h2)), (1, 0))
            self.assertEqual(hc_pin.current_url(), u1)

            # 7. Compare-And-Rotate：若指针已由另一线程切到健康入口 u2，旧线程以 failed_base=u1 调用 _rotate 绝不拨回坏入口 u1
            hc_cas = LA._HttpClient([u1, u2], "lma_test")
            hc_cas._rotate(u1)
            self.assertEqual(hc_cas.current_url(), u2)
            hc_cas._rotate(u1)
            self.assertEqual(hc_cas.current_url(), u2)
        finally:
            s1.shutdown()
            s1.server_close()
            s2.shutdown()
            s2.server_close()
            t1.join(timeout=3)
            t2.join(timeout=3)


if __name__ == "__main__":
    unittest.main()

"""Issue #716（#690 R1 / Q7）：公共固定机进组内「使用记录」，个人机严格隔离仅本人可见。

真实上游集成测试：
- 通过真实 hosts.toml + config.active_hosts() + overview._host_entry() + fleetboot.usage_hosts()
  + fleet.record_mine() + fleetview.view() / person() / known() + users.need_holder() / users.view()
  端到端核验：
  1. 公共固定 SSH 机与公共固定 Agent 机（tenancy == "public" 且 runner == "worker"）纳入组内使用记录，
     且绝不混入 fleetboot.mine() / slots()（不影响平台配额、换人、关机）；
  2. 单人与多人同时在公共固定机上跑 GPU 实验时，按实际项目所属组内人员计入 holders 与 person()，
     空闲/掉线不把时间误归管理员，也不误计为借用（borrowed/lent 为空）；
  3. 个人私有主机（personal）、个人共享主机（owner_shared）与 Colab 临时实例（ephemeral）
     在写入侧与读取侧（含历史残留 hours 文件）均严格隔离，不进组内公开使用记录与 known()；
  4. 权限校验：管理员可看公共固定机 /fleet/<id>.json 但不可看个人机（known=False）；
     普通用户（即使绑定名与 cfg["me"] 同名）经 need_holder 访问公共固定机或他人个人机一律 403，
     users.view() 对普通用户不暴露 fleet.holders。
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from labmon import caps as CP
from labmon import config as CF
from labmon import fleet as F
from labmon import fleetboot as FB
from labmon import fleetview as FV
from labmon import overview as OV
from labmon import projects as PJ
from labmon import users as U
from labmon.state import append_row, save_json, state_dir, state_root

T0 = 1764000000.0  # 整点附近（对齐小时桶）
H0 = int(T0 // 3600 * 3600)


def _worker_status(t: float, *, jobs: list[tuple[str, str]] = (), external_jobs: list[tuple[str, str]] = (), util: float = 80.0) -> dict:
    """构造真实 worker status.json 片段（对齐 Worker.job_view + gpu_owners：name 与 project 分开输出，
    gpu_procs 直接携带 project 字段）：jobs / external_jobs 为 [(project_id, job_short_name), ...]。"""
    running = []
    external = []
    gpu_procs = []
    for idx, (pid, jname) in enumerate(jobs):
        running.append({"name": jname, "project": pid, "root": f"/srv/work/{pid}", "t0": t - 120})
        gpu_procs.append({"owner": "job", "job": jname, "project": pid, "pid": 1000 + idx, "mb": 8192})
    for idx, (pid, jname) in enumerate(external_jobs):
        external.append({"name": jname, "project": pid, "root": f"/srv/work/{pid}", "t0": t - 60})
        gpu_procs.append({"owner": "job", "job": jname, "project": pid, "pid": 2000 + idx, "mb": 4096})
    has_work = bool(jobs or external_jobs)
    return {
        "t": t,
        "info": {
            "started": t - 3600,
            "nproc": 16,
            "cpu_used": 4.0 if has_work else 0.2,
            "cpu_quota": 16,
            "mem": {"used": 16.0 if has_work else 2.0, "anon": 12.0 if has_work else 1.5, "limit": 64.0},
            "gpus": [{"i": 0, "uuid": "GPU-PUB-0", "name": "RTX 4090", "used": 8192 if has_work else 0, "total": 24576, "util": util if has_work else 0.0}],
        },
        "running": running,
        "external": external,
        "gpu_procs": gpu_procs,
    }


class PublicFixedUsageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.state = self.root / "state"
        self.hosts_path = self.root / "hosts.toml"
        self.env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(self.state),
            "LABMON_HOSTS": str(self.hosts_path),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
            "LABMON_LAN": "on",
        })
        self.env.start()
        self._write_hosts()
        self._setup_users_and_projects()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def _write_hosts(self):
        self.hosts_path.write_text(
            """
[fleet]
me = "ADMIN"
interval = 600
private_pools = ["priv"]

[[fleet.servers]]
id = "srv-bob"
holder = "BOB"
job = "BOB"
pool = "pub"
ssh = "u@10.0.0.10"
port = 15151

[[hosts]]
id = "scm-self"
label = "自用机"
ssh = "u@10.0.0.1"
port = 15152
platform_kind = "scm"
platform_job = "ADMIN"
platform_pool = "pub"
platform_holder = "ADMIN"
data_root = "/data/labmon"

[[hosts]]
id = "pub-ssh"
label = "公共固定 SSH 4090"
ssh = "u@203.0.113.10"
standalone = true
platform_kind = "none"
share = "private"
users = ["alice", "bob"]
data_root = "/srv/labmon"

[[hosts]]
id = "pub-agent"
label = "公共固定 Agent 机"
transport = "agent"
standalone = true
platform_kind = "none"
share = "private"
users = ["*"]
data_root = "/srv/agent"

[[hosts]]
id = "priv-bob"
label = "Bob 个人私有 Mac"
transport = "agent"
standalone = true
platform_kind = "none"
share = "private"
owner = "bob"
users = ["bob"]
data_root = "/Users/bob/labmon"

[[hosts]]
id = "shared-bob"
label = "Bob 个人共享 Win"
transport = "agent"
standalone = true
platform_kind = "none"
share = "private"
owner = "bob"
users = ["bob", "alice"]
data_root = "D:/labmon"
""",
            encoding="utf-8",
        )

    def _setup_users_and_projects(self):
        F.state_dir().mkdir(parents=True, exist_ok=True)
        save_json(F.state_file("people.json"), {
            "ADMIN": {"src": "roster", "t": H0},
            "ALICE": {"src": "roster", "t": H0},
            "BOB": {"src": "roster", "t": H0},
        })
        save_json(state_root() / "users.json", {
            "users": {
                "admin": {"role": "admin", "fleet_person": "ADMIN"},
                "alice": {"role": "user", "fleet_person": "ALICE"},
                "bob": {"role": "user", "fleet_person": "BOB"},
                "impostor": {"role": "user", "fleet_person": "ADMIN"},
            },
        })
        for pid, owner in (("p-admin", "admin"), ("p-alice", "alice"), ("p-bob", "bob")):
            pdir = PJ.root() / pid
            pdir.mkdir(parents=True, exist_ok=True)
            save_json(pdir / "meta.json", {"owner": owner})

    def _make_upstream_entries(self, status_by_id: dict[str, dict], t: float) -> list[dict]:
        """用真实 overview._host_entry 构造快照主机条目（非手写简化 dict）。"""
        sd = state_dir()
        sd.mkdir(parents=True, exist_ok=True)
        entries = []
        for h in CF.active_hosts():
            hid = str(h["id"])
            st = status_by_id.get(hid)
            raw = {"status": st} if st is not None else None
            e = OV._host_entry(h, raw, None if st is not None else "offline", False, None, sd, t)
            e["worker_up"] = st is not None
            e["health"] = {"state": "ok" if st is not None else "down", "fails": 0 if st is not None else 3, "since": None if st is not None else t - 300, "why": None if st is not None else "连不上"}
            entries.append(e)
        # 再拼一台 Colab 临时实例条目，验证不会被纳入
        entries.append({
            "id": "colab-l4-1",
            "label": "Colab L4",
            "ephemeral": True,
            "project": "p-alice",
            "worker_up": True,
            "lan_off": False,
            "health": {"state": "ok"},
            "status": _worker_status(t, jobs=[("p-alice", "c1")]),
        })
        return entries

    def test_public_fixed_ssh_and_agent_recorded_while_personal_isolated(self):
        cfg = F.conf()
        self.assertIsNotNone(cfg)

        # 1. 核对 host_caps 与 FEATURE_NEEDS["fleet_usage"]
        by_id = {h["id"]: h for h in CF.active_hosts()}
        self.assertTrue(CP.supports(CP.host_caps(by_id["pub-ssh"]), "fleet_usage")[0])
        self.assertTrue(CP.supports(CP.host_caps(by_id["pub-agent"]), "fleet_usage")[0])
        self.assertEqual(CP.host_caps(by_id["pub-agent"]).tenancy, "public")
        self.assertFalse(CP.supports(CP.host_caps(by_id["priv-bob"]), "fleet_usage")[0])
        self.assertFalse(CP.supports(CP.host_caps(by_id["shared-bob"]), "fleet_usage")[0])

        # 2. 第 1 轮（H0 + 60）：pub-ssh 上 ALICE 与 BOB 同时跑同名短任务 "train"（真实 worker 格式，防同名覆盖）；
        #    pub-agent 上 BOB 仅通过 external 任务占卡；priv-bob / shared-bob 上 BOB 跑
        t1 = H0 + 60
        entries1 = self._make_upstream_entries({
            "scm-self": _worker_status(t1, jobs=[("p-admin", "train")]),
            "pub-ssh": _worker_status(t1, jobs=[("p-alice", "train"), ("p-bob", "train")]),
            "pub-agent": _worker_status(t1, external_jobs=[("p-bob", "eval")]),
            "priv-bob": _worker_status(t1, jobs=[("p-bob", "train")]),
            "shared-bob": _worker_status(t1, jobs=[("p-bob", "train")]),
        }, t1)

        # FB.mine 绝不混入无 platform_job 的公共固定机或个人机
        mine_ids = {x["id"] for x in FB.mine(cfg, entries1)}
        self.assertEqual(mine_ids, {"scm-self"})
        slot_ids = {x["id"] for x in FB.slots(cfg)}
        self.assertEqual(slot_ids, {"srv-bob", "scm-self"})

        # FB.usage_hosts 纳入 scm-self + pub-ssh + pub-agent，严格排除 priv-bob / shared-bob / colab
        usage_rows = FB.usage_hosts(cfg, entries1)
        self.assertEqual({x["id"] for x in usage_rows}, {"scm-self", "pub-ssh", "pub-agent"})
        pub_ssh_row = next(x for x in usage_rows if x["id"] == "pub-ssh")
        pub_ag_row = next(x for x in usage_rows if x["id"] == "pub-agent")
        self.assertIsNone(pub_ssh_row["holder"])
        self.assertEqual(pub_ssh_row["by"], ["ALICE", "BOB"])
        self.assertIsNone(pub_ag_row["holder"])
        self.assertEqual(pub_ag_row["by"], ["BOB"])

        F.record_mine(usage_rows, t1, cfg)

        # 3. 第 2 轮（H0 + 120）：pub-ssh 与 pub-agent 空闲（绝不应把空闲时间算给 ADMIN）
        t2 = H0 + 120
        entries2 = self._make_upstream_entries({
            "scm-self": _worker_status(t2, jobs=[]),
            "pub-ssh": _worker_status(t2, jobs=[]),
            "pub-agent": _worker_status(t2, jobs=[]),
            "priv-bob": _worker_status(t2, jobs=[("p-bob", "p2")]),
            "shared-bob": _worker_status(t2, jobs=[("p-bob", "s2")]),
        }, t2)
        F.record_mine(FB.usage_hosts(cfg, entries2), t2, cfg)

        # 4. 整点推进到下一小时（H0 + 3660）触发 hours/*.jsonl 落盘
        t3 = H0 + 3660
        entries3 = self._make_upstream_entries({
            "scm-self": _worker_status(t3, jobs=[]),
            "pub-ssh": _worker_status(t3, jobs=[]),
            "pub-agent": _worker_status(t3, jobs=[]),
        }, t3)
        F.record_mine(FB.usage_hosts(cfg, entries3), t3, cfg)

        # 写入侧隔离：个人机绝不生成 hours 或 series 文件
        self.assertTrue((F.state_dir() / "hours" / "pub-ssh.jsonl").exists())
        self.assertTrue((F.state_dir() / "hours" / "pub-agent.jsonl").exists())
        self.assertTrue((F.state_dir() / "series" / "pub-ssh.jsonl").exists())
        self.assertTrue((F.state_dir() / "series" / "pub-agent.jsonl").exists())
        self.assertFalse((F.state_dir() / "hours" / "priv-bob.jsonl").exists())
        self.assertFalse((F.state_dir() / "hours" / "shared-bob.jsonl").exists())
        self.assertFalse((F.state_dir() / "hours" / "colab-l4-1.jsonl").exists())

        # 5. 验证 fleetview.view() 与 fleetview.person() 聚合结果
        v = FV.view(entries3, t3, cfg)
        holders = {h["holder"]: h for h in v["holders"]}
        self.assertEqual(set(holders), {"ADMIN", "ALICE", "BOB"})

        # ALICE 仅在 pub-ssh 跑了 1/2 样本 = 0.5 小时，且不计入借用
        self.assertEqual(holders["ALICE"]["hours"], 0.5)
        self.assertEqual(holders["ALICE"]["borrowed"], [])
        self.assertEqual(holders["ALICE"]["lent"], [])
        self.assertIn("pub-ssh", holders["ALICE"]["servers"])

        # BOB 在 pub-ssh (0.5h) + pub-agent (0.5h) = 1.0 小时，且不计入借用
        self.assertEqual(holders["BOB"]["hours"], 1.0)
        self.assertEqual(holders["BOB"]["borrowed"], [])
        self.assertEqual(holders["BOB"]["lent"], [])
        self.assertEqual(set(holders["BOB"]["servers"]), {"srv-bob", "pub-ssh", "pub-agent"})

        # ADMIN 只有自己的 scm-self，没有被塞进 pub-ssh / pub-agent 的空闲时间
        p_admin = FV.person("ADMIN", days=30, t=t3)
        self.assertEqual({s["id"] for s in p_admin["servers"]}, {"scm-self"})

        p_bob = FV.person("BOB", days=30, t=t3)
        self.assertEqual({s["id"] for s in p_bob["servers"]}, {"pub-ssh", "pub-agent"})
        for row in p_bob["servers"]:
            self.assertNotIn("from", row)
            self.assertNotIn("lent", row)

    def test_read_side_isolation_and_role_permissions(self):
        cfg = F.conf()
        # 构造个人机历史残留 hours 文件，验证读取侧双保险也会严格过滤
        append_row(
            F.state_dir() / "hours" / "priv-bob.jsonl",
            {"h": H0, "holder": "BOB", "n": 10, "sh": 0, "uj": 800, "vj": 80000, "cr": 40, "mr": 100, "nr": 10, "c": {"job": 10}},
            365 * 86400,
            H0 + 3600,
        )
        append_row(
            F.state_dir() / "hours" / "shared-bob.jsonl",
            {"h": H0, "holder": None, "n": 10, "sh": 0, "uj": 800, "vj": 80000, "cr": 40, "mr": 100, "nr": 10, "c": {"job": 10},
             "bw": {"ALICE": {"n": 10, "sh": 0, "uj": 800, "vj": 80000, "cr": 40, "mr": 100, "nr": 10, "c": {"job": 10}}}},
            365 * 86400,
            H0 + 3600,
        )
        v = FV.view([], H0 + 3600, cfg)
        self.assertEqual(v["holders"], [])
        self.assertEqual(FV.person("BOB", days=30, t=H0 + 3600)["servers"], [])
        self.assertEqual(FV.person("ALICE", days=30, t=H0 + 3600)["servers"], [])

        # fleetview.known：认组内服务器、自用主机与公共固定机，严格不认个人机与临时实例
        self.assertTrue(FV.known("srv-bob", cfg))
        self.assertTrue(FV.known("scm-self", cfg))
        self.assertTrue(FV.known("pub-ssh", cfg))
        self.assertTrue(FV.known("pub-agent", cfg))
        self.assertFalse(FV.known("priv-bob", cfg))
        self.assertFalse(FV.known("shared-bob", cfg))
        self.assertFalse(FV.known("colab-l4-1", cfg))

        # 权限核对：普通用户（即使绑定了与 cfg["me"] 同名的 ADMIN）也不能经 need_holder 越权访问公共固定机或个人机
        impostor = U.Ident("impostor", "user", frozenset({"read"}), "token", "k-imp")
        bob = U.Ident("bob", "user", frozenset({"read"}), "token", "k-bob")
        self.assertEqual(U.need_holder(bob, "srv-bob", cfg)["id"], "srv-bob")
        for forbidden in ("pub-ssh", "pub-agent", "priv-bob", "shared-bob"):
            with self.assertRaises(U.Denied, msg=f"impostor 不应通过 need_holder 访问 {forbidden}"):
                U.need_holder(impostor, forbidden, cfg)
            with self.assertRaises(U.Denied, msg=f"bob 不应通过 need_holder 访问 {forbidden}"):
                U.need_holder(bob, forbidden, cfg)

        # users.view 对普通用户不暴露 fleet.holders
        snap = {
            "generated": H0 + 3600,
            "hosts": [],
            "projects": [],
            "fleet": {**v, "holders": [{"holder": "ALICE", "hours": 1.0}]},
        }
        uview = U.view(bob, snap)
        self.assertEqual((uview.get("fleet") or {}).get("holders", []), [])


if __name__ == "__main__":
    unittest.main()

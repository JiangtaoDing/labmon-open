"""#690 U8 + S3 / #715：告警键按事件彻底归并并删除旧键兼容的回归测试。

覆盖：
1. host_down（取代 ssh_fail / ephemeral_down）：SSH / 出站 Agent / 推模式临时实例均发统一 host_down，
   文案贴合 host_caps(h).link（Agent 不含“探针连续失败”或裸 ssh）；overview.health 同步按 caps.link 生成原因；
2. is_host_link_down 在 push_owner / proj_info.alert_msgs / _no_work / lan_off 中的精确边界：
   常驻主机 host_down（to="user"）跳过重复推送，推模式 host_down（to="both"）照推照留，
   lan_off 仅滤 SSH 主机 host_down 而保留 Agent / 推模式 host_down；
3. host_expiring（取代 borrow_due wake / ephemeral_ttl_warn / 外租提醒）：外租机 24h / 6h 两档与 no_work 过滤；
4. host_cut（取代 borrow_cut 并覆盖外租 caps.deadline）：外租机被 deadline 挡住发 host_cut，SCM 续租截止不发；
5. disk_low（并入 ephemeral_disk_low）：推模式云盘 / 独立机工作盘 / 共享盘按 caps 生成贴合处置；
6. 全仓静态防回退扫描：labmon/ 非注释代码行零残留旧告警键发射或双兼容分支。
"""
from __future__ import annotations

import re
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from labmon import collect as C  # noqa: E402
from labmon import ephemeral as EP  # noqa: E402
from labmon import overview as O  # noqa: E402
from labmon import serve as SV  # noqa: E402
from labmon.health import DOWN_S  # noqa: E402
from labmon.state import save_json, state_dir  # noqa: E402
from test_caps_ratchet import _py_code_lines, _strip_js_html_comments  # noqa: E402


class AlertKeysUnificationTest(unittest.TestCase):
    """U8 + S3 事件语义告警键归并、能力驱动文案与全链路边界回归测试。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name).resolve()
        self._env = mock.patch.dict("os.environ", {
            "LABMON_STATE": str(self.d / "state"),
            "LABMON_HOSTS": str(self.d / "hosts.toml"),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
        })
        self._env.start()
        (self.d / "hosts.toml").write_text("", encoding="utf-8")

    def tearDown(self):
        self._env.stop()
        self.tmp.cleanup()

    def _proj_cfg(self, hosts: list[dict], queues: list[dict] | None = None, pid: str = "p-u8") -> dict:
        return {
            "id": pid,
            "title": "U8 Test",
            "interval": 60,
            "refresh": 60,
            "history_hours": 24,
            "hide_done_hours": 24,
            "hosts": hosts,
            "queues": queues or [],
            "groups": [],
            "auto_groups": False,
            "markers": [],
            "alerts": {"stale_min": 5, "log_silent_min": 60, "gpu_idle_util": 5, "gpu_idle_min": 30},
        }

    def test_host_down_ssh_and_agent_wording_by_caps_link(self):
        """SSH 与出站 Agent 掉线均发统一 host_down:<主机>，Agent 文案绝不提探针连续失败或裸 ssh（S3 + U8）。"""
        out_dir = self.d / "out_down"
        t0 = 1_795_000_000.0
        hosts = [
            {"id": "h-ssh", "label": "集群机 S", "ssh": "u@192.0.2.1", "transport": "ssh", "returned": None,
             "mounts": [], "checks": [], "shared": [], "worker_home": "/data/labmon"},
            {"id": "h-ag", "label": "个人本机 A", "ssh": None, "transport": "agent", "standalone": True,
             "platform_kind": "none", "returned": None, "mounts": [], "checks": [], "shared": [], "worker_home": ""},
        ]
        cfg = self._proj_cfg(hosts)
        glob = {"hosts": [
            {"id": "h-ssh", "status": {"waiting": [{"project": "p-u8", "name": "j1"}]}},
            {"id": "h-ag", "status": {"waiting": [{"project": "p-u8", "name": "j2"}]}},
        ]}
        probes = {
            "h-ssh": (None, "ssh 超时"),
            "h-ag": (None, "Agent 心跳超时（180 秒未同步）"),
        }
        lan_ok = {"ok": True, "since": None}
        with mock.patch.object(C.time, "time", return_value=t0):
            C.build(cfg, probes, out_dir, lan_ok, glob)
        with mock.patch.object(C.time, "time", return_value=t0 + DOWN_S + 10):
            snap = C.build(cfg, probes, out_dir, lan_ok, glob)

        by_key = {a["key"]: a for a in snap["alerts"]}
        self.assertIn("host_down:h-ssh", by_key)
        self.assertIn("host_down:h-ag", by_key)
        self.assertFalse(any(k.startswith("ssh_fail:") for k in by_key))

        a_ssh = by_key["host_down:h-ssh"]
        self.assertEqual(a_ssh["to"], "user")
        self.assertIn("SSH 探针连续失败", a_ssh["msg"])
        self.assertIn("SSH 限流", a_ssh["msg"])

        a_ag = by_key["host_down:h-ag"]
        self.assertEqual(a_ag["to"], "user")
        self.assertIn("出站 Agent 心跳连续超时", a_ag["msg"])
        self.assertIn("labmon-agent", a_ag["msg"])
        self.assertNotIn("探针连续失败", a_ag["msg"])
        self.assertNotIn("裸 ssh", a_ag["msg"])

    def test_overview_health_agent_vs_ssh_down_reason(self):
        """overview.health 消费 host_caps(c).link 生成贴合连通方式的掉线原因与 host_down 事件正文。"""
        t0 = 1_795_010_000.0
        cfg_map = {
            "ag-mac": {"id": "ag-mac", "label": "Mac 本机", "transport": "agent", "standalone": True, "platform_kind": "none"},
            "ssh-ext": {"id": "ssh-ext", "label": "外接 SSH 机", "ssh": "u@192.0.2.5", "transport": "ssh", "standalone": True, "platform_kind": "none"},
        }
        entries = [
            {"id": "ag-mac", "label": "Mac 本机", "error": "Agent 心跳超时（180 秒未同步）", "lan_off": False},
            {"id": "ssh-ext", "label": "外接 SSH 机", "error": "ssh 超时", "lan_off": False},
        ]
        self.assertEqual(O.health(entries, cfg_map, t0, fleet_ids=set()), [])
        notices = O.health(entries, cfg_map, t0 + DOWN_S + 5, fleet_ids=set())
        self.assertEqual(len(notices), 2)
        ag_msg = next(m for m in notices if "Mac 本机" in m)
        ssh_msg = next(m for m in notices if "外接 SSH 机" in m)
        self.assertIn("未收到 Agent 心跳", ag_msg)
        self.assertIn("labmon-agent", ag_msg)
        self.assertNotIn("裸 ssh", ag_msg)
        self.assertIn("SSH 连接失败", ssh_msg)
        self.assertEqual(entries[0]["health"]["state"], "down")
        self.assertIn("出站 Agent 心跳超时", entries[0]["health"]["why"])
        self.assertIn("SSH 连接失败", entries[1]["health"]["why"])

    def test_host_down_distinguishes_permanent_vs_ephemeral_in_push_no_work_and_lan_off(self):
        """常驻 host_down(to='user') 与推模式 host_down(to='both') 在 push_owner / alert_msgs / _no_work / lan_off 中严格区分。"""
        # 1) is_host_link_down 唯一判定
        a_perm = C.alert("host_down:srv-1", "user", "srv-1 掉线")
        a_eph = C.alert("host_down:colab-1:inst-1", "both", "临时机失联续跑", "临时机失联")
        self.assertTrue(C.is_host_link_down(a_perm))
        self.assertFalse(C.is_host_link_down(a_eph))

        # 2) serve.Project.push_owner 与 Overview.proj_info：跳过常驻 host_down，推模式 host_down 照推照列
        from labmon import projects as PJ
        PJ.put_config("p-u8", 'id = "p-u8"\ntitle = "U8 项目"\n')
        p = SV.Project("p-u8")
        p.push_owner([], t=1000.0)
        with mock.patch.object(SV, "notify") as m_notify, \
                mock.patch.object(SV.U, "owner_of", return_value=None), \
                mock.patch.object(SV.U, "admins", return_value=["boss"]):
            pushed = p.push_owner([a_perm, a_eph], t=1060.0)
        self.assertEqual(pushed, ["临时机失联"])
        m_notify.assert_called_once()
        ov = SV.Overview([p])
        with mock.patch.object(p, "snapshot", return_value={"id": "p-u8", "title": "U8 项目", "alerts": [a_perm, a_eph]}), \
                mock.patch.object(SV.U, "owner_of", return_value=None), \
                mock.patch.object(ov, "cfg_info", return_value={}), \
                mock.patch.object(SV.PJ, "compute_view", return_value={}), \
                mock.patch.object(SV.PJ, "archive_block", return_value=None):
            info = ov.proj_info()[0]
        self.assertEqual(info["alerts"], 2)
        self.assertEqual(info["alert_msgs"], ["临时机失联"])

        # 3) _no_work：唯一运行中任务随临时实例失联转 failed 触发 no_work_since 时，推模式 host_down 不得被吞；常驻 host_down 须滤掉
        t0 = 1_795_020_000.0
        EP.push({
            "project": "p-u8", "host_id": "colab-lost", "instance_id": "i-lost",
            "label": "Colab T4", "ttl_s": 120, "client_t": t0, "closing": False,
            "jobs": [{"id": "j-only", "status": "running", "start_ts": t0 - 30, "artifact_dir": "/content/drive/MyDrive/runs/j-only"}],
        }, who="boss", t=t0)
        out_dir = self.d / "out_nowork"
        cfg = self._proj_cfg([
            {"id": "srv-ssh", "label": "SSH 机", "ssh": "u@192.0.2.2", "transport": "ssh", "returned": None,
             "mounts": [], "checks": [], "shared": [], "worker_home": "/data/labmon"},
        ])
        with mock.patch.object(C.time, "time", return_value=t0), \
                mock.patch.object(EP.time, "time", return_value=t0), \
                mock.patch.object(C.L, "gather", return_value=({"ok": True, "since": None}, {"srv-ssh": (None, "ssh 超时")})):
            C.collect(cfg, out_dir=out_dir, use_ssh=True, write_html=False)
        with mock.patch.object(C.time, "time", return_value=t0 + 200), \
                mock.patch.object(EP.time, "time", return_value=t0 + 200), \
                mock.patch.object(C.L, "gather", return_value=({"ok": True, "since": None}, {"srv-ssh": (None, "ssh 超时")})):
            snap_nw = C.collect(cfg, out_dir=out_dir, use_ssh=True, write_html=False)
        self.assertIsNotNone(snap_nw["no_work_since"])
        keys_nw = {a["key"] for a in snap_nw["alerts"]}
        self.assertIn("host_down:colab-lost:i-lost", keys_nw)
        self.assertNotIn("host_down:srv-ssh", keys_nw)

        # 4) lan_off：离开内网仅滤 SSH 主机 host_down，保留 Agent 与推模式 host_down
        out_lan = self.d / "out_lan"
        cfg_lan = self._proj_cfg([
            {"id": "h-ssh", "label": "SSH 机", "ssh": "u@192.0.2.3", "transport": "ssh", "returned": None,
             "mounts": [], "checks": [], "shared": [], "worker_home": "/data/labmon"},
            {"id": "h-ag", "label": "Agent 机", "ssh": None, "transport": "agent", "standalone": True,
             "platform_kind": "none", "returned": None, "mounts": [], "checks": [], "shared": [], "worker_home": ""},
        ])
        save_json(state_dir() / "snapshot.json", {"hosts": [
            {"id": "h-ssh", "status": {"waiting": [{"project": "p-u8", "name": "j1"}]}},
            {"id": "h-ag", "status": {"waiting": [{"project": "p-u8", "name": "j2"}]}},
        ]})
        with mock.patch.object(C.time, "time", return_value=t0), \
                mock.patch.object(EP.time, "time", return_value=t0), \
                mock.patch.object(C.L, "gather", return_value=({"ok": True, "since": None}, {"h-ssh": (None, "ssh 超时")})), \
                mock.patch.object(C.AG, "probe_for_project", return_value=(None, "Agent 心跳超时")):
            C.collect(cfg_lan, out_dir=out_lan, use_ssh=True, write_html=False)
        with mock.patch.object(C.time, "time", return_value=t0 + 200), \
                mock.patch.object(EP.time, "time", return_value=t0 + 200), \
                mock.patch.object(C.L, "gather", return_value=({"ok": True, "since": None}, {"h-ssh": (None, "ssh 超时")})), \
                mock.patch.object(C.AG, "probe_for_project", return_value=(None, "Agent 心跳超时")):
            snap_in = C.collect(cfg_lan, out_dir=out_lan, use_ssh=True, write_html=False)
        self.assertIn("host_down:h-ssh", {a["key"] for a in snap_in["alerts"]})
        self.assertIn("host_down:h-ag", {a["key"] for a in snap_in["alerts"]})

        # 本机离开内网后：SSH 主机 host_down 滤除，Agent 与推模式 host_down 照留
        with mock.patch.object(C.time, "time", return_value=t0 + 260), \
                mock.patch.object(EP.time, "time", return_value=t0 + 260), \
                mock.patch.object(C.L, "gather", return_value=({"ok": False, "since": t0 + 260}, {"h-ssh": (None, "本机不在内网")})), \
                mock.patch.object(C.AG, "probe_for_project", return_value=(None, "Agent 心跳超时")):
            snap_off = C.collect(cfg_lan, out_dir=out_lan, use_ssh=True, write_html=False)
        keys_off = {a["key"] for a in snap_off["alerts"]}
        self.assertNotIn("host_down:h-ssh", keys_off)
        self.assertIn("host_down:h-ag", keys_off)
        self.assertIn("host_down:colab-lost:i-lost", keys_off)

    def test_external_lease_host_expiring_and_host_cut(self):
        """外租短租主机（platform_kind='other' + lease_until）触发 host_expiring（24h/6h 两档）与 host_cut；SCM 主机不触发。"""
        out_dir = self.d / "out_ext"
        t0 = 1_795_100_000.0
        lease_24 = t0 + 12 * 3600
        lease_6 = t0 + 3 * 3600
        lease_far = t0 + 48 * 3600
        root = self.d / "proj"
        (root / "jobs").mkdir(parents=True)
        (root / "state").mkdir(parents=True)
        (root / "jobs" / "q.txt").write_text("job_long :: echo hi # est_min=600\n", encoding="utf-8")

        def run_case(lease_ts: float, platform_kind: str = "other", active: bool = True, held: str | None = None):
            h = {
                "id": "ext-1", "label": "外租 A100", "ssh": "u@192.0.2.8", "transport": "ssh",
                "standalone": platform_kind == "other", "platform_kind": platform_kind,
                "lease_until": time.strftime("%Y-%m-%d %H:%M", time.localtime(lease_ts)),
                "returned": None, "mounts": [], "checks": [], "shared": [], "worker_home": "",
            }
            q = {
                "id": "q1", "name": "车道 1", "host": "ext-1", "root": str(root), "jobs": "jobs/q.txt",
                "type": "gpu_queue", "discover": False, "reg": False, "hide_done_hours": 24,
            }
            cfg = self._proj_cfg([h], [q] if active else [])
            raw_q = {
                "jobs": [{"name": "job_long", "cmd": "echo hi", "est_min": 600}],
                "marks": {}, "log_tail": [], "lock_alive": False, "current": [], "activity": t0 - 10,
                "worker": {"wait": "租期截止前跑不完（估 600 分钟）", "held": held},
            }
            probe = ({"t": t0, "gpu": [], "gpu_procs": [], "checks": [], "queues": {"q1": raw_q} if active else {}}, None)
            glob = {"hosts": [{"id": "ext-1", "lease_end": lease_ts}]}
            with mock.patch.object(C.time, "time", return_value=t0):
                return C.build(cfg, {"ext-1": probe}, out_dir, {"ok": True, "since": None}, glob)

        # 距到期 > 24h：不报 host_expiring
        s_far = run_case(lease_far)
        self.assertFalse(any(a["key"].startswith("host_expiring:") for a in s_far["alerts"]))

        # 距到期 12h：报 24h 档 host_expiring（to="agent"）
        s_24 = run_case(lease_24)
        k24 = f"host_expiring:ext-1:24h:{round(lease_24)}"
        by24 = {a["key"]: a for a in s_24["alerts"]}
        self.assertIn(k24, by24)
        self.assertEqual(by24[k24]["to"], "agent")
        self.assertIn("回传本机或持久存储", by24[k24]["msg"])

        # 距到期 3h 且被 deadline 挡住：报 6h 档 host_expiring 与 host_cut（to="both"）
        s_6 = run_case(lease_6, held="deadline")
        by6 = {a["key"]: a for a in s_6["alerts"]}
        self.assertIn(f"host_expiring:ext-1:6h:{round(lease_6)}", by6)
        kcut = f"host_cut:q1:ext-1:{round(lease_6)}"
        self.assertIn(kcut, by6)
        self.assertEqual(by6[kcut]["to"], "both")
        self.assertIn("labmon host edit ext-1 --until", by6[kcut]["msg"])
        self.assertIn("外平台续租", by6[kcut]["page"])

        # SCM 集群主机（非外租）被预备续租 deadline 挡住：不报 host_cut，也不报外租 host_expiring
        s_scm = run_case(lease_6, platform_kind="scm", held="deadline")
        self.assertFalse(any(a["key"].startswith("host_cut:") for a in s_scm["alerts"]))
        self.assertFalse(any(a["key"].startswith("host_expiring:") for a in s_scm["alerts"]))

        # 项目无活（no_work_since）：外租 host_expiring（to="agent"）自动滤除
        s_idle = run_case(lease_6, active=False)
        self.assertIsNotNone(s_idle["no_work_since"])
        self.assertFalse(any(a["key"].startswith("host_expiring:") for a in s_idle["alerts"]))

    def test_disk_low_unifies_standalone_shared_and_ephemeral_wording(self):
        """disk_low:<主机>:<路径> 消费 host_caps 生成贴合盘类型的处置文案（无旧 ephemeral_disk_low）。"""
        out_dir = self.d / "out_disk"
        t0 = 1_795_200_000.0
        gib = 1024 ** 3
        hosts = [
            {"id": "st-1", "label": "独立机 1", "ssh": "u@192.0.2.10", "standalone": True, "platform_kind": "none",
             "returned": None, "mounts": [{"path": "/work", "label": "工作盘", "min_gb": 20}], "checks": [], "shared": [], "worker_home": ""},
            {"id": "cl-1", "label": "集群机 1", "ssh": "u@192.0.2.11", "standalone": False, "platform_kind": "scm",
             "returned": None, "mounts": [{"path": "/data", "label": "共享盘", "min_gb": 50}], "checks": [], "shared": [], "worker_home": "/data/labmon"},
        ]
        cfg = self._proj_cfg(hosts)
        glob = {"hosts": [
            {"id": "st-1", "status": {"waiting": [{"project": "p-u8", "name": "j1"}]}},
            {"id": "cl-1", "status": {"waiting": [{"project": "p-u8", "name": "j2"}]}},
        ]}
        probes = {
            "st-1": ({"t": t0, "gpu": [], "gpu_procs": [], "checks": [],
                      "mounts": {"/work": {"total": 100 * gib, "avail": 5 * gib, "used": 95 * gib}}}, None),
            "cl-1": ({"t": t0, "gpu": [], "gpu_procs": [], "checks": [],
                      "mounts": {"/data": {"total": 500 * gib, "avail": 10 * gib, "used": 490 * gib}}}, None),
        }
        with mock.patch.object(C.time, "time", return_value=t0):
            snap = C.build(cfg, probes, out_dir, {"ok": True, "since": None}, glob)
        by_key = {a["key"]: a for a in snap["alerts"]}
        self.assertIn("disk_low:st-1:/work", by_key)
        self.assertIn("labmon worker clean st-1", by_key["disk_low:st-1:/work"]["msg"])
        self.assertNotIn("组内服务器页", by_key["disk_low:st-1:/work"]["msg"])
        self.assertIn("disk_low:cl-1:/data", by_key)
        self.assertIn("组内服务器页「共享盘」", by_key["disk_low:cl-1:/data"]["msg"])

    def test_no_legacy_alert_keys_in_labmon_source(self):
        """静态防回退扫描：labmon/ 非注释代码行不得残留任何旧告警键发射或双兼容判断（Q12）。"""
        legacy_rx = re.compile(
            r"\b(?:ssh_fail|ephemeral_down|ephemeral_ttl_warn|ephemeral_disk_low|borrow_cut)\b|borrow_due:"
        )
        hits: list[str] = []
        for p in sorted((ROOT / "labmon").rglob("*")):
            if not p.is_file() or p.suffix not in (".py", ".js", ".html"):
                continue
            src = p.read_text(encoding="utf-8")
            lines = _py_code_lines(src) if p.suffix == ".py" else _strip_js_html_comments(src, is_html=(p.suffix == ".html")).splitlines()
            rel = p.relative_to(ROOT).as_posix()
            for ln in lines:
                if legacy_rx.search(ln):
                    hits.append(f"{rel}: {ln.strip()}")
        self.assertEqual(hits, [], "检测到残留旧告警键代码行（违反 #690 Q12 / #715）：\n  - " + "\n  - ".join(hits))


if __name__ == "__main__":
    unittest.main()

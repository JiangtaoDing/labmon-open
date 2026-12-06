"""#700：Colab 额度交给实验会话规划——labmon status 的「Colab 额度」段、colab_budget 告警、保活顺带同步与 Drive 额度。"""
from __future__ import annotations

import datetime
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import fixtures as FX  # noqa: E402

from labmon import __main__ as CLI  # noqa: E402
from labmon import agent as AG  # noqa: E402
from labmon import api as API  # noqa: E402
from labmon import client  # noqa: E402
from labmon import colab_launch as CL  # noqa: E402
from labmon import colab_relay as CR  # noqa: E402
from labmon import collect as C  # noqa: E402
from labmon import ephemeral as EP  # noqa: E402
from labmon import lease as LS  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon import store as DB  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon.config import GIB  # noqa: E402
from labmon.state import save_json  # noqa: E402

T0 = 1_793_900_000.0


def _register_agent_with_queue(
    hid: str,
    now: float,
    *,
    jobs_txt: str,
    running: list[dict],
    plan_jobs: list[dict],
    par: int = 1,
    cu_rate: float | None = 4.8,
    accel: str = "L4",
    project: str = "proj-a",
) -> None:
    """真实上游（#739/#740）：注册 C4 临时 Agent 并经 agent.sync 写入统一 worker 状态、探针与推演 plan。"""
    reg_body: dict = {
        "host_id": hid, "label": f"Colab {hid}", "instance_id": f"i-{hid}", "project": project,
        "ttl_s": 600, "client_t": now, "accel": accel,
        "gpus": [{"index": 0, "name": "NVIDIA L4", "mem_used": 6144.0, "mem_total": 23034.0, "util": 85.0}],
        "mem": {"used_gb": 4.0, "limit_gb": 50.0},
    }
    if cu_rate is not None:
        reg_body["cu_rate"] = cu_rate
    EP.register_agent(reg_body, who="alice", t=now)
    qroot = f"/tmp/labmon/{hid}/work"
    qname = "jobs.txt"
    qid = f"q-{hid}"
    status = {
        "t": now, "pid": 1001, "host": hid,
        "info": {
            "gpus": [{"i": 0, "uuid": f"GPU-{hid}-0", "name": "NVIDIA L4", "total": 23034.0, "used": 6144.0, "free": 16890.0, "util": 85.0}],
            "nproc": 8, "mem": {"used": 4.0, "limit": 50.0, "anon": 4.0}, "cpu_quota": 8.0, "cpu_used": 3.2,
        },
        "running": [
            {"name": r["id"], "project": project, "root": qroot, "queue": qname, "t0": r["start_ts"], "gpus": [f"GPU-{hid}-0"], "est_min": r.get("est_min")}
            for r in running
        ],
        "waiting": [], "external": [], "gpu_procs": [], "overrides": [],
        "queues": [{"root": qroot, "jobs": qname, "project": project, "par": par, "empty": False}],
        "plan": {"t": now, "lanes": [{"root": qroot, "queue": qname, "project": project, "jobs": plan_jobs}]},
    }
    from labmon.worker import pure as WP
    parsed_jobs = [{"name": n, "cmd": cmd, "est_min": WP.job_hints(cmd)["est_min"]} for n, cmd in WP.parse_jobs(jobs_txt)]
    plan_map = {
        p["name"]: {"t0": p["t0"], "t1": p["t1"], "gpus": list(p.get("gpus") or [0])}
        for p in plan_jobs if not p.get("run")
    }
    dur_map = {j["name"]: {"min": j["est_min"], "src": "est"} for j in parsed_jobs if j.get("est_min")}
    probe = {
        "t": now, "fs_skew": 0.0,
        "gpu": [{"index": 0, "uuid": f"GPU-{hid}-0", "name": "NVIDIA L4", "mem_used": 6144.0, "mem_total": 23034.0, "util": 85.0}],
        "gpu_procs": [], "cgroup": {"mem_rss": int(4.0 * GIB), "mem_used": int(4.0 * GIB), "mem_limit": int(50.0 * GIB)},
        "mounts": {}, "checks": [],
        "queues": {
            qid: {
                "root": qroot, "jobs": qname, "par": par, "jobs_txt": jobs_txt,
                "jobs": parsed_jobs,
                "current": [{"name": r["id"], "alive": True, "host": hid, "pid": 1001, "t0": r["start_ts"], "gpus": [0]} for r in running],
                "worker": {"par": par, "dur": dur_map, "plan": plan_map},
                "marks": {}, "log_tail": [],
            }
        },
    }
    AG.sync(hid, {
        "clock": int(now), "status": status, "probe": probe,
        "queues": {qid: probe["queues"][qid]},
        "ephemeral_meta": {"accel": accel, "cu_rate": cu_rate, "storage": [], "closing": False},
    }, t=now)


def _seed_default_colab_agent(hid: str, now: float, *, cu_rate: float | None = 4.8) -> None:
    """在跑一条（估时 2 小时、已跑 30 分钟，约 90 分钟后结束），排队两条：q1 估时 1 小时（推演排在 run1 后），q2 没估时（不在 plan）。"""
    _register_agent_with_queue(
        hid, now,
        jobs_txt="run1 | echo r  # est_min=120\nq1 | echo q1  # est_min=60\nq2 | echo q2\n",
        running=[{"id": "run1", "start_ts": now - 1800, "est_min": 120.0}],
        plan_jobs=[
            {"name": "run1", "t0": now - 1800, "t1": now + 5400, "gpus": [0], "run": True},
            {"name": "q1", "t0": now + 5400, "t1": now + 9000, "gpus": [0], "run": False},
        ],
        cu_rate=cu_rate,
    )


class ColabBudgetTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        (self.root / "hosts.toml").write_text("", encoding="utf-8")
        env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(self.root / "state"), "LABMON_HOSTS": str(self.root / "hosts.toml"),
            "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1", "LABMON_LAN": "off",
        })
        env.start()
        self.addCleanup(env.stop)
        LS.set_marker(True, "test")
        FX.make_token("alice", role="user", scopes=("read", "project"))
        FX.make_token("boss", role="admin", scopes=("read", "project", "admin"))
        for pid in ("proj-a", "proj-b"):
            PJ.put_config(pid, f'id = "{pid}"\ntitle = "{pid}"\ninterval = 60\nrefresh = 60\n', {}, None, owner="alice")
            (self.root / pid).mkdir()

    def _snap(self, pid: str, now: float) -> dict:
        """真实上游：project_hosts / _agent_host_cfg + AG.probe_for_project → collect.build；快照写到项目目录给 api.status 读。"""
        cfg = PJ.load_cfg(pid)
        probes: dict = {}
        glob_hosts: list[dict] = []
        for rec in EP.project_hosts(pid, now):
            hid = rec["host_id"]
            if EP._is_agent_rec(rec) and rec.get("state") == "online":
                hcfg = EP._agent_host_cfg(rec)
                cfg["hosts"].append(hcfg)
                qroot = f"/tmp/labmon/{hid}/work"
                cfg["queues"].append({
                    "id": f"q-{hid}", "host": hid, "read_via": None, "root": qroot, "jobs": "jobs.txt", "type": "gpu_queue",
                    "discover": False, "reg": True, "reg_live": True, "name": f"队列 · {hid}", "state_dir": None, "logs_dir": None,
                    "hide_done_hours": 24,
                })
                probes[hid] = AG.probe_for_project(cfg, hcfg, now)
                st = (AG._load_state(hid) or {}).get("status")
                glob_hosts.append({"id": hid, "ephemeral": True, "transport": "agent", "mode": "agent", "worker_up": True, "status": st})
            else:
                cfg["hosts"].append({"id": hid, "label": rec.get("label") or hid, "ephemeral": True, "ssh": None, "returned": None})
                cfg["queues"].append({
                    "id": f"ephemeral:{hid}", "host": hid, "read_via": None, "root": f"ephemeral/{hid}", "jobs": EP.EPHEMERAL_QUEUE, "type": "ephemeral",
                    "discover": False, "reg": True, "reg_live": True, "name": f"临时 · {hid}", "state_dir": None, "logs_dir": None,
                    "hide_done_hours": 24,
                })
                probes[hid] = EP.as_probe(hid, now)
        with mock.patch("labmon.collect.time.time", return_value=now):
            snap = C.build(cfg, probes, self.root / pid / "out", glob_snap={"hosts": glob_hosts, "projects": []})
        PJ.out_dir(pid).mkdir(parents=True, exist_ok=True)
        save_json(PJ.out_dir(pid) / "snapshot.json", snap)
        return snap

    def _budget_alerts(self, snap: dict) -> dict:
        return {a["key"]: a for a in snap["alerts"] if a["key"].startswith("colab_budget:")}

    def _status(self, pid: str, now: float, viewer: str | None) -> str:
        return API.status(pid, None, now, viewer=viewer)["out"]

    def test_runway_queue_estimate_low_alert_and_owner_only_status(self):
        _seed_default_colab_agent("colab-a1", T0)
        EP.save_colab("alice", {"balance": 10.0, "rate": 5.0}, t=T0)
        snap = self._snap("proj-a", T0 + 10)
        b = EP.colab_budget("proj-a", snap, T0 + 10)
        self.assertEqual((b["until"], b["waste"]), (T0 + 2 * 3600, 0.0))
        self.assertAlmostEqual(b["run_end"], T0 + 5400, delta=120)
        self.assertEqual((b["queued_n"], b["queued_cu"], b["queued_unknown"]), (2, 4.8, ["q2"]))
        self.assertFalse(b["short"], "续航 2 小时，在跑的约 1.5 小时后结束，撑得到")
        self.assertTrue(b["low"])
        al = self._budget_alerts(snap)
        self.assertEqual(list(al), ["colab_budget:alice:low"])
        self.assertEqual(al["colab_budget:alice:low"]["to"], "both")
        self.assertIn("余额低于 20 CU", al["colab_budget:alice:low"]["msg"])
        # 项目告警管理员也看得到：不带余额、速率这些个人数字
        for text in (al["colab_budget:alice:low"]["msg"], al["colab_budget:alice:low"].get("page") or ""):
            self.assertNotIn("剩 10 CU", text)
            self.assertNotIn("CU/hr", text)
        boss_out = self._status("proj-a", T0 + 10, "boss")
        self.assertNotIn("剩 10 CU", boss_out)
        self.assertNotIn("5 CU/hr", boss_out)
        out = self._status("proj-a", T0 + 10, "alice")
        self.assertIn("Colab 额度：剩 10 CU", out)
        self.assertIn("速率 5 CU/hr", out)
        self.assertIn("约还能撑 2.0 小时", out)
        self.assertIn("本项目排队的 Colab 任务 2 条，排得出的 1 条约要多花 4.8 CU（整台计费，并行不重复计）；1 条估不出", out)
        self.assertNotIn("Colab 额度：", self._status("proj-a", T0 + 10, "boss"), "管理员看别人的项目不显示个人额度段")
        self.assertNotIn("Colab 额度：", self._status("proj-a", T0 + 10, None))
        # 没用过 Colab 的项目（同一主人）不出这段
        self._snap("proj-b", T0 + 10)
        self.assertNotIn("Colab 额度：", self._status("proj-b", T0 + 10, "alice"))

    def test_short_when_runway_or_expiry_ends_before_running_job(self):
        _seed_default_colab_agent("colab-a1", T0)
        EP.save_colab("alice", {"balance": 50.0, "rate": 50.0}, t=T0)          # 1 小时用完，在跑的还要约 1.5 小时
        snap = self._snap("proj-a", T0 + 10)
        self.assertEqual(list(self._budget_alerts(snap)), ["colab_budget:alice:short"])
        self.assertIn("撑不到本项目在跑 Colab 任务的预计结束", self._status("proj-a", T0 + 10, "alice"))

    def test_pre_ledger_balance_expires_before_used(self):
        """开始记账时的余额是一批“记账前余额”，到期日用手填的；按速率到期前用不完的部分作废，续航截在到期那一刻。"""
        _seed_default_colab_agent("colab-a1", T0)
        today = time.strftime("%Y-%m-%d", time.localtime(T0))
        EP.save_colab("alice", {"balance": 500.0, "rate": 5.0, "expire_at": today}, t=T0)
        b = EP.colab_budget("proj-a", self._snap("proj-a", T0 + 30), T0 + 30)
        day_end = EP._day_end(today)
        self.assertEqual(b["until"], day_end)
        self.assertAlmostEqual(b["waste"], 500 - (day_end - T0) / 3600 * 5, delta=0.1)
        self.assertEqual(b["next_lot"], {"cu": 500.0, "exp": day_end, "exp_date": today, "pre": True})
        out = self._status("proj-a", T0 + 30, "alice")
        self.assertIn("来不及用就到期", out)
        self.assertIn(f"最近一批约 500 CU {today} 到期（手填）", out)

    def test_runway_counts_lot_that_expired_after_sync(self):
        """同步后才到期的那批在到期前照样撑着：续航按同步那一刻的各批推，不能先按此刻滤掉（Codex 意见）。
        同步时记账前 10 CU 5 分钟后到期、新发 100 CU，速率 60 CU/hr：同步后 5 分钟用掉 5 CU、作废 5 CU，再撑 100 分钟。"""
        today = time.strftime("%Y-%m-%d", time.localtime(T0))
        sync = EP._day_end(today) - 300
        _seed_default_colab_agent("colab-a1", sync)
        EP.save_colab("alice", {"balance": 10.0, "rate": 0.0, "expire_at": today}, t=sync - 60)
        EP.save_colab("alice", {"balance": 110.0, "rate": 60.0}, t=sync)
        for now in (sync + 60, sync + 600):                          # 记账前那批到期前后各看一次，结果一样
            b = EP.colab_budget("proj-a", self._snap("proj-a", now), now)
            self.assertAlmostEqual(b["until"], sync + 300 + 6000, delta=1, msg=now - sync)
            self.assertAlmostEqual(b["waste"], 5.0, delta=0.1, msg=now - sync)
        self.assertFalse(b["next_lot"]["pre"], "展示的最近一批按此刻滤：记账前那批已到期不再列")

    def test_no_alert_when_stale_rate_zero_or_offline(self):
        _seed_default_colab_agent("colab-a1", T0)
        EP.save_colab("alice", {"balance": 5.0, "rate": 0.0}, t=T0)             # 同步早于开机：速率 0 不报
        self.assertEqual(self._budget_alerts(self._snap("proj-a", T0 + 10)), {})
        EP.save_colab("alice", {"balance": 5.0, "rate": 5.0}, t=T0 - EP.COLAB_SYNC_STALE_S - 60)   # 满 30 分钟没同步：过时不报
        self.assertEqual(self._budget_alerts(self._snap("proj-a", T0 + 10)), {})
        self.assertIn("这份数字过时了", self._status("proj-a", T0 + 10, "alice"))

    def test_parallel_queue_charged_once_per_instance(self):
        """统一 worker 清单 par=2：两条各 60 分钟的排队任务被推演排成同时跑，整台计费只多花 1 小时，不按条累加。"""
        _register_agent_with_queue(
            "colab-a1", T0, par=2,
            jobs_txt="# labmon: par=2\nq1 | echo q1  # est_min=60\nq2 | echo q2  # est_min=60\n",
            running=[],
            plan_jobs=[
                {"name": "q1", "t0": T0 + 10, "t1": T0 + 3610, "gpus": [0], "run": False},
                {"name": "q2", "t0": T0 + 10, "t1": T0 + 3610, "gpus": [0], "run": False},
            ],
        )
        EP.save_colab("alice", {"balance": 80.0, "rate": 4.8}, t=T0)
        b = EP.colab_budget("proj-a", self._snap("proj-a", T0 + 10), T0 + 10)
        self.assertEqual((b["queued_n"], b["queued_unknown"]), (2, []))
        self.assertAlmostEqual(b["queued_cu"], 4.8, delta=0.1)

    def test_spec_rate_fallback_from_usage_history(self):
        _seed_default_colab_agent("colab-a1", T0, cu_rate=None)
        DB.keep_usage("colab-old", [
            {"p": "proj-a", "queue": EP.EPHEMERAL_QUEUE, "n": "o1", "accel": "L4", "mem_gb": 50.0, "cu_rate": 4.0, "s": T0 - 9000, "t": T0 - 8000},
            {"p": "proj-a", "queue": EP.EPHEMERAL_QUEUE, "n": "o2", "accel": "L4", "mem_gb": 50.0, "cu_rate": 6.0, "s": T0 - 7000, "t": T0 - 6000},
        ], keep_s=None, t=T0)
        EP.save_colab("alice", {"balance": 80.0, "rate": 6.0}, t=T0)
        b = EP.colab_budget("proj-a", self._snap("proj-a", T0 + 10), T0 + 10)
        self.assertEqual((b["queued_cu"], b["queued_unknown"]), (6.0, ["q2"]), "实例没报 cu_rate 时取同规格最近一条")
        b2 = EP.colab_budget("proj-a", self._snap("proj-a", T0 + 10), T0 + 10, rates=False)
        self.assertEqual(b2["queued_unknown"], ["q1", "q2"], "rates=False（采集热路径）不查用量历史")

    def test_drive_saved_and_shown(self):
        _seed_default_colab_agent("colab-a1", T0)
        EP.save_colab("alice", {"balance": 80.0, "rate": 5.0}, t=T0)
        res = EP.save_colab("alice", {"drive": {"remote": "gdrive", "total_gb": 100.0, "used_gb": 92.0, "trash_gb": 12.5, "free_gb": 8.0}}, t=T0 + 5)
        self.assertEqual(res["drive"]["at"], T0 + 5)
        self.assertEqual(res["updated"], T0, "只推 Drive 不动 CU 同步时刻")
        self._snap("proj-a", T0 + 10)
        out = self._status("proj-a", T0 + 10, "alice")
        self.assertIn("Drive（gdrive）：共 100.0 GiB，已用 92.0（其中回收站 12.5），剩 8.0 GiB", out)
        self.assertIn("快满了，回收站占 12.5 GiB（清空可腾出）", out)
        with self.assertRaises(EP.EphemeralError):
            EP.save_colab("alice", {"drive": {"total_gb": -1}}, t=T0 + 6)
        self.assertIsNone(EP.save_colab("alice", {"drive": None}, t=T0 + 7)["drive"])


class CuLedgerTest(unittest.TestCase):
    """CU 批次账（_ledger_apply / colab_lots）：余额上升记一批发放（发放 + 90 天到期），消耗先扣最早的一批。"""

    def test_grant_fifo_and_pre_ledger(self):
        led = EP._ledger_apply(None, 30.0, 0.0, None, T0)
        self.assertEqual(led["lots"], [{"t": None, "cu": 30.0, "pre": True}])
        # 跑了 2 小时、速率 5：余额 30 → 20，从记账前那批扣
        led = EP._ledger_apply(led, 20.0, 5.0, 5.0, T0 + 7200)
        self.assertEqual(led["lots"], [{"t": None, "cu": 20.0, "pre": True}])
        # 又过 2 小时余额到 115：升幅 95 + 期间消耗 10 = 发放 105，时刻取两次同步的中点；消耗先扣记账前那批
        led = EP._ledger_apply(led, 115.0, 5.0, 5.0, T0 + 14400)
        self.assertEqual(led["lots"], [{"t": None, "cu": 10.0, "pre": True}, {"t": round(T0 + 10800), "cu": 105.0, "pre": False, "gap": 7200}])
        # 读数误差内的小涨不算发放
        self.assertEqual(len(EP._ledger_apply(led, 115.5, 0.0, 5.0, T0 + 14500)["lots"]), 2)
        # 记账前那批用完后，手填到期日不再适用，最近到期的是推算的那批
        led = EP._ledger_apply(led, 100.0, 5.0, 5.0, T0 + 18000)
        d = {"ledger": led, "balance": 100.0, "expire_at": "2026-11-06"}
        lots = EP.colab_lots(d, T0 + 18000)
        self.assertEqual([(x["cu"], x["pre"]) for x in lots], [(100.0, False)])
        self.assertEqual(lots[0]["exp"], round(T0 + 10800) + EP.CU_LOT_TTL_S)
        # 过了 90 天这批不再列出
        self.assertEqual(EP.colab_lots(d, round(T0 + 10800) + EP.CU_LOT_TTL_S + 1), [])

    def test_save_colab_records_ledger_and_view(self):
        t0 = round(time.time()) - 7200                 # 视图按此刻判过期，这条用真实时钟
        later = time.strftime("%Y-%m-%d", time.localtime(t0 + 10 * 86400))
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {
                "LABMON_STATE": tmp, "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1", "LABMON_LAN": "off"}):
            LS.set_marker(True, "test")
            FX.make_token("alice", role="user", scopes=("read", "project"))
            v = EP.save_colab("alice", {"balance": 40.0, "rate": 0.0}, t=t0)
            self.assertTrue(v["pre_open"])
            self.assertIsNone(v["next_lot"], "记账前余额没填到期日")
            self.assertNotIn("ledger", v, "批次账原样不进视图")
            EP.save_colab("alice", {"expire_at": later}, t=t0 + 5)          # 只改到期日不记账
            v = EP.save_colab("alice", {"balance": 140.0, "rate": 0.0}, t=t0 + 3600)
            self.assertEqual([x["cu"] for x in v["lots"]], [40.0, 100.0])
            self.assertEqual(v["next_lot"]["exp_date"], later)
            v = EP.save_colab("alice", {"balance": 90.0, "rate": 0.0}, t=t0 + 7200)    # 用掉 50：记账前那批用完
            self.assertFalse(v["pre_open"])
            self.assertEqual(v["lots"][0]["cu"], 90.0)
            self.assertEqual(v["next_lot"]["exp"], t0 + 1800 + EP.CU_LOT_TTL_S)


class DriveQuotaTest(unittest.TestCase):
    """#700/#712：本机 rclone 只打桩（绝不连真 Drive），覆盖 trashed 键名、rclone-gdrive.env、方案 D 门控扫描、脱敏聚合、超时/规模降级与服务端走势点。"""

    def _run(self, remotes: str, about: dict | None, lsjson=None, *, labmon_lsjson=None):
        calls: list = []
        envs: list = []
        killed: list[str] = []

        class _FakePopen:
            def __init__(self, target: str, payload: bytes | None, *, rc: int = 0, block_until_kill: bool = False):
                self._target = target
                self.returncode = rc
                self._killed = False
                self._block = block_until_kill
                self._buf = io.BytesIO(payload or b"")
                self.stdout = self

            def read(self, n: int = -1) -> bytes:
                if self._block:
                    while not self._killed:
                        time.sleep(0.005)
                    return b""
                if self._killed:
                    return b""
                return self._buf.read(n)

            def close(self) -> None:
                self._buf.close()

            def kill(self) -> None:
                self._killed = True
                killed.append(self._target)
                self.returncode = -9

            def wait(self, timeout=None) -> int:
                return self.returncode

        def fake_run(argv, **kw):
            calls.append(argv[1:])
            envs.append(kw.get("env"))
            cmd = argv[1]
            if cmd == "listremotes":
                return subprocess.CompletedProcess(argv, 0, remotes, "")
            if cmd == "about":
                return subprocess.CompletedProcess(argv, 0 if about is not None else 1, json.dumps(about or {}), "")
            return subprocess.CompletedProcess(argv, 1, "", "")

        def fake_popen(argv, **kw):
            calls.append(argv[1:])
            envs.append(kw.get("env"))
            target = argv[-1]
            src = labmon_lsjson if target.endswith(":labmon") and labmon_lsjson is not None else lsjson
            if isinstance(src, subprocess.TimeoutExpired):
                return _FakePopen(target, None, rc=-9, block_until_kill=True)
            if isinstance(src, Exception):
                raise src
            if isinstance(src, (bytes, bytearray)):
                return _FakePopen(target, bytes(src), rc=0)
            if src is None:
                return _FakePopen(target, b"", rc=1)
            return _FakePopen(target, json.dumps(src).encode("utf-8"), rc=0)

        return calls, envs, fake_run, fake_popen, killed

    def _patch_rclone(self, fake_run, fake_popen):
        return (
            mock.patch.object(EP.shutil, "which", return_value="/usr/bin/rclone"),
            mock.patch.object(EP.subprocess, "run", side_effect=fake_run),
            mock.patch.object(EP.subprocess, "Popen", side_effect=fake_popen),
        )

    def test_single_remote_about_trashed_key_and_compat_trash(self):
        """#712：rclone about 优先读 trashed（实际字段），同时向后兼容旧 trash 键；首次无缓存触发一次 lsjson 并写入脱敏缓存。"""
        entries = [
            {"Path": "labmon/projects/proj-a/runs/j1/ckpt.pt", "Size": 2 * GIB, "IsDir": False},
            {"Path": "labmon/datasets/ds.tar", "Size": 3 * GIB, "IsDir": False},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            no_env = Path(tmp) / "missing.env"
            with mock.patch.dict(os.environ, {"LABMON_STATE": tmp, "LABMON_RCLONE_ENV": str(no_env)}):
                calls, _, fr, fp, _ = self._run(
                    "gdrive: drive\nstore: s3\n",
                    {"total": 100 * GIB, "used": 60 * GIB, "trashed": 5 * GIB, "free": 40 * GIB, "other": 0},
                    entries,
                )
                p1, p2, p3 = self._patch_rclone(fr, fp)
                with p1, p2, p3:
                    d = EP.read_drive_quota(now=T0)
                self.assertEqual(d["remote"], "gdrive")
                self.assertEqual(d["total_gb"], 100.0)
                self.assertEqual(d["used_gb"], 60.0)
                self.assertEqual(d["trash_gb"], 5.0)
                self.assertEqual(d["free_gb"], 40.0)
                self.assertEqual(d["scan"]["scope"], "full")
                self.assertEqual(d["scan"]["projects"], {"proj-a": 2.0})
                self.assertEqual(d["scan"]["shared"]["datasets"], 3.0)
                self.assertEqual(d["scan"]["trashed_gb"], 5.0)
                self.assertEqual(
                    calls,
                    [
                        ["listremotes", "--long"],
                        ["about", "gdrive:", "--json"],
                        ["lsjson", "-R", "--fast-list", "--no-modtime", "--no-mimetype", "gdrive:"],
                    ],
                )

                # 兼容旧 trash 键且已有缓存、live 未变时不重跑 lsjson
                calls2, _, fr2, fp2, _ = self._run(
                    "gdrive: drive\n",
                    {"total": 100 * GIB, "used": 60 * GIB, "trash": 5 * GIB, "free": 40 * GIB},
                    entries,
                )
                q1, q2, q3 = self._patch_rclone(fr2, fp2)
                with q1, q2, q3:
                    d2 = EP.read_drive_quota(now=T0 + 120)
                self.assertEqual(d2["trash_gb"], 5.0)
                self.assertEqual(calls2, [["listremotes", "--long"], ["about", "gdrive:", "--json"]])

    def test_rclone_env_file_discovery_and_secret_isolation(self):
        """#712：兼容 ~/.config/labmon/rclone-gdrive.env 发现远端并仅传入子进程 env，绝不污染 os.environ 或打印/落盘凭据。"""
        secret_tok = '{"access_token":"SECRET_ACCESS_TOKEN_XYZ","refresh_token":"SECRET_REFRESH_999"}'
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "rclone-gdrive.env"
            env_file.write_text(
                "# comment line\n"
                "export RCLONE_CONFIG_GDRIVE_TYPE=drive  # inline comment\n"
                'export RCLONE_CONFIG_GDRIVE_SCOPE="drive"\n'
                f"export RCLONE_CONFIG_GDRIVE_TOKEN='{secret_tok}'\n"
                "UNRELATED_SECRET=must_not_load\n",
                encoding="utf-8",
            )
            calls, envs, fr, fp, _ = self._run(
                "",
                {"total": 15 * GIB, "used": 4 * GIB, "trashed": 1 * GIB, "free": 11 * GIB},
                [],
            )
            base_env = {k: v for k, v in os.environ.items() if not k.startswith("RCLONE_CONFIG_")}
            base_env.update({"LABMON_STATE": tmp, "LABMON_RCLONE_ENV": str(env_file)})
            p1, p2, p3 = self._patch_rclone(fr, fp)
            with mock.patch.dict(os.environ, base_env, clear=True), p1, p2, p3, \
                    redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                d = EP.read_drive_quota(now=T0)
                self.assertNotIn("RCLONE_CONFIG_GDRIVE_TOKEN", os.environ, "绝不修改当前进程 os.environ")
            self.assertEqual(d["remote"], "gdrive")
            self.assertEqual(d["trash_gb"], 1.0)
            self.assertEqual(calls[0], ["listremotes", "--long"])
            self.assertEqual(calls[1], ["about", "gdrive:", "--json"])
            # 子进程收到 RCLONE_CONFIG_*，但不收无关键
            for sub_env in envs:
                self.assertEqual(sub_env["RCLONE_CONFIG_GDRIVE_TYPE"], "drive")
                self.assertEqual(sub_env["RCLONE_CONFIG_GDRIVE_TOKEN"], secret_tok)
                self.assertNotIn("UNRELATED_SECRET", sub_env)
            # stdout/stderr 与落盘缓存绝不含凭据原文
            cache_text = (Path(tmp) / "colab_drive_cache.json").read_text(encoding="utf-8")
            for blob in (out.getvalue(), err.getvalue(), cache_text, json.dumps(d)):
                self.assertNotIn("SECRET_ACCESS_TOKEN_XYZ", blob)
                self.assertNotIn("SECRET_REFRESH_999", blob)

            # listremotes 与 env 同名 gdrive 去重后仍算 1 个，不误报多远端
            calls_dup, _, fr_dup, fp_dup, _ = self._run("gdrive: drive\n", {"total": 15 * GIB, "used": 4 * GIB, "trashed": 1 * GIB, "free": 11 * GIB}, [])
            q1, q2, q3 = self._patch_rclone(fr_dup, fp_dup)
            with mock.patch.dict(os.environ, base_env, clear=True), q1, q2, q3:
                d_dup = EP.read_drive_quota(now=T0 + 10)
            self.assertEqual(d_dup["remote"], "gdrive")
            self.assertEqual(calls_dup, [["listremotes", "--long"], ["about", "gdrive:", "--json"]])

            # LABMON_NO_KEYCHAIN=1 且未设 LABMON_RCLONE_ENV 时绝不读取默认凭据文件（与 platform.py 同口径）
            nk_env = {k: v for k, v in base_env.items() if k != "LABMON_RCLONE_ENV"}
            nk_env["LABMON_NO_KEYCHAIN"] = "1"
            with mock.patch.dict(os.environ, nk_env, clear=True), mock.patch.object(EP, "_rclone_env_path", return_value=env_file):
                self.assertEqual(EP._load_rclone_env(), {})

    def test_gate_delta_64mib_cooldown_and_force_scan_drive(self):
        """#712：方案 D 门控——仅当 |live - last_live| >= 64 MiB 且满冷却（45m）或显式 --scan-drive 时触发 lsjson。"""
        mib = 1024 * 1024
        entries_v1 = [{"Path": "labmon/projects/proj-a/a.bin", "Size": 1 * GIB, "IsDir": False}]
        entries_v2 = [{"Path": "labmon/projects/proj-a/a.bin", "Size": 2 * GIB, "IsDir": False}]
        with tempfile.TemporaryDirectory() as tmp:
            no_env = Path(tmp) / "missing.env"
            with mock.patch.dict(os.environ, {"LABMON_STATE": tmp, "LABMON_RCLONE_ENV": str(no_env)}):
                # 1) 首次无缓存：触发扫描
                c1, _, fr1, fp1, _ = self._run("gdrive: drive\n", {"total": 100 * GIB, "used": 10 * GIB, "trashed": 1 * GIB, "free": 90 * GIB}, entries_v1)
                p1, p2, p3 = self._patch_rclone(fr1, fp1)
                with p1, p2, p3:
                    d1 = EP.read_drive_quota(now=T0)
                self.assertEqual(len(c1), 3)
                self.assertEqual(d1["scan"]["projects"]["proj-a"], 1.0)

                # 2) live 变动 100 MiB（>=64 MiB）但仅过 10 分钟（未满 45 分钟冷却）：不扫，沿用缓存
                c2, _, fr2, fp2, _ = self._run("gdrive: drive\n", {"total": 100 * GIB, "used": 10 * GIB + 100 * mib, "trashed": 1 * GIB, "free": 89 * GIB}, entries_v2)
                p1, p2, p3 = self._patch_rclone(fr2, fp2)
                with p1, p2, p3:
                    d2 = EP.read_drive_quota(now=T0 + 600)
                self.assertEqual(len(c2), 2, "未满冷却不触发 lsjson")
                self.assertEqual(d2["scan"]["projects"]["proj-a"], 1.0)

                # 3) 已满 45 分钟冷却但 live 变动仅 32 MiB（<64 MiB）：不扫
                c3, _, fr3, fp3, _ = self._run("gdrive: drive\n", {"total": 100 * GIB, "used": 10 * GIB + 32 * mib, "trashed": 1 * GIB, "free": 89 * GIB}, entries_v2)
                p1, p2, p3 = self._patch_rclone(fr3, fp3)
                with p1, p2, p3:
                    d3 = EP.read_drive_quota(now=T0 + EP.DRIVE_SCAN_COOL_S + 10)
                self.assertEqual(len(c3), 2, "变动不足 64 MiB 不触发 lsjson")
                self.assertEqual(d3["scan"]["projects"]["proj-a"], 1.0)

                # 4) 变动 >=64 MiB 且已满冷却：触发重扫
                c4, _, fr4, fp4, _ = self._run("gdrive: drive\n", {"total": 100 * GIB, "used": 10 * GIB + 64 * mib, "trashed": 1 * GIB, "free": 89 * GIB}, entries_v2)
                p1, p2, p3 = self._patch_rclone(fr4, fp4)
                with p1, p2, p3:
                    d4 = EP.read_drive_quota(now=T0 + EP.DRIVE_SCAN_COOL_S + 20)
                self.assertEqual(len(c4), 3, "变动 >=64 MiB 且满冷却应触发重扫")
                self.assertEqual(d4["scan"]["projects"]["proj-a"], 2.0)

                # 5) 显式 --scan-drive（scan=True）：无视冷却与变动门槛立即触发
                c5, _, fr5, fp5, _ = self._run("gdrive: drive\n", {"total": 100 * GIB, "used": 10 * GIB + 64 * mib, "trashed": 1 * GIB, "free": 89 * GIB}, entries_v1)
                p1, p2, p3 = self._patch_rclone(fr5, fp5)
                with p1, p2, p3:
                    d5 = EP.read_drive_quota(now=T0 + EP.DRIVE_SCAN_COOL_S + 25, scan=True)
                self.assertEqual(len(c5), 3, "--scan-drive 强制触发")
                self.assertEqual(d5["scan"]["projects"]["proj-a"], 1.0)

    def test_aggregate_sanitization_and_negative_size(self):
        """#712：脱敏聚合绝不泄露非 labmon 真实目录名/文件名，Size < 0（Google 原生文档）按 0 计。"""
        entries = [
            {"Path": "PrivateTax2026", "Size": -1, "IsDir": True},
            {"Path": "PrivateTax2026/secret_passport_scan.pdf", "Size": 2 * GIB, "IsDir": False},
            {"Path": "PersonalPhotos/family_trip.jpg", "Size": int(0.5 * GIB), "IsDir": False},
            {"Path": "MyDoc.gdoc", "Size": -1, "IsDir": False},
            {"Path": "labmon/projects/proj-a/runs/j1/ckpt.pt", "Size": 4 * GIB, "IsDir": False},
            {"Path": "labmon/projects/proj-a/runs/j2/notes.gdoc", "Size": -1, "IsDir": False},
            {"Path": "labmon/projects/proj-b/out.bin", "Size": 1 * GIB, "IsDir": False},
            {"Path": "labmon/projects/private_notes.txt", "Size": int(0.5 * GIB), "IsDir": False},
            {"Path": "labmon/datasets", "Size": int(0.5 * GIB), "IsDir": False},
            {"Path": "labmon/datasets/img.tar", "Size": 5 * GIB, "IsDir": False},
            {"Path": "labmon/weights/llama.safetensors", "Size": 3 * GIB, "IsDir": False},
            {"Path": "labmon/envs/wheels.tar", "Size": int(0.5 * GIB), "IsDir": False},
            {"Path": "labmon/cache/hf.bin", "Size": int(0.25 * GIB), "IsDir": False},
            {"Path": "labmon/tmp-transfer/batch1.tar", "Size": int(0.75 * GIB), "IsDir": False},
            {"Path": "labmon/unlisted_private_dir/secret.txt", "Size": int(0.5 * GIB), "IsDir": False},
        ]
        bd = EP.aggregate_drive_entries(entries, scope="full", at=T0, trashed_bytes=int(1.5 * GIB))
        self.assertEqual(bd["scope"], "full")
        self.assertEqual(bd["projects"], {"proj-a": 4.0, "proj-b": 1.0})
        self.assertEqual(bd["shared"], {"datasets": 5.0, "weights": 3.0, "envs": 0.5, "cache": 0.25, "tmp-transfer": 0.75})
        self.assertEqual(bd["other_drive_gb"], 4.0)     # 2.0 + 0.5 + 0.5 + 0.5(projects 直接文件) + 0.5(labmon/datasets 同名直接文件)
        self.assertEqual(bd["trashed_gb"], 1.5)
        dumped = json.dumps(bd, ensure_ascii=False)
        for secret in ("PrivateTax2026", "secret_passport_scan", "PersonalPhotos", "family_trip", "MyDoc", "unlisted_private_dir", "secret.txt", "ckpt.pt", "private_notes.txt"):
            self.assertNotIn(secret, dumped)

    def test_timeout_and_too_many_entries_degrade_to_labmon_only_and_cache_fallback(self):
        """#712：全盘超时或条目超限自动降级仅扫 labmon/ 并标 labmon_only；全失败静默沿用上次缓存。"""
        labmon_entries = [
            {"Path": "projects/proj-a/runs/j1/ckpt.pt", "Size": 4 * GIB, "IsDir": False},
            {"Path": "datasets/ds.tar", "Size": 6 * GIB, "IsDir": False},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            no_env = Path(tmp) / "missing.env"
            with mock.patch.dict(os.environ, {"LABMON_STATE": tmp, "LABMON_RCLONE_ENV": str(no_env)}):
                # 1) 全盘超时 -> 立即 kill 并降级扫 gdrive:labmon
                c1, _, fr1, fp1, k1 = self._run(
                    "gdrive: drive\n",
                    {"total": 100 * GIB, "used": 25 * GIB, "trashed": 5 * GIB, "free": 75 * GIB},
                    subprocess.TimeoutExpired(["rclone", "lsjson"], 0.05),
                    labmon_lsjson=labmon_entries,
                )
                p1, p2, p3 = self._patch_rclone(fr1, fp1)
                with p1, p2, p3:
                    d1 = EP.read_drive_quota(now=T0, scan_timeout=0.05)
                self.assertEqual(d1["scan"]["scope"], "labmon_only")
                self.assertEqual(d1["scan"]["projects"], {"proj-a": 4.0})
                self.assertEqual(d1["scan"]["shared"]["datasets"], 6.0)
                self.assertEqual(d1["scan"]["other_drive_gb"], 10.0, "live=20 GiB 减去 labmon 10 GiB = 10 GiB")
                self.assertEqual(c1[-1][-1], "gdrive:labmon")
                self.assertIn("gdrive:", k1, "超时应立即 kill 全盘子进程")

                # 2) 全盘流式输出超过 max_out_bytes -> 读满即 kill 不收全量并降级扫 gdrive:labmon
                huge_stream = b"[" + (b'{"Path":"a/b.bin","Size":1,"IsDir":false},' * 3000) + b"]"
                c_big, _, fr_big, fp_big, k_big = self._run(
                    "gdrive: drive\n",
                    {"total": 100 * GIB, "used": 25 * GIB, "trashed": 5 * GIB, "free": 75 * GIB},
                    huge_stream,
                    labmon_lsjson=labmon_entries,
                )
                p1, p2, p3 = self._patch_rclone(fr_big, fp_big)
                with p1, p2, p3:
                    d_big = EP.read_drive_quota(now=T0 + 5, scan=True, max_out_bytes=1024)
                self.assertEqual(d_big["scan"]["scope"], "labmon_only")
                self.assertIn("gdrive:", k_big, "输出超限时应在流式读取期间立即 kill 子进程")
                self.assertEqual(c_big[-1][-1], "gdrive:labmon")

                # 3) 全盘条目超过 max_entries -> 降级扫 gdrive:labmon
                too_many = [{"Path": f"f{i}.bin", "Size": 10, "IsDir": False} for i in range(6)]
                c2, _, fr2, fp2, _ = self._run(
                    "gdrive: drive\n",
                    {"total": 100 * GIB, "used": 25 * GIB, "trashed": 5 * GIB, "free": 75 * GIB},
                    too_many,
                    labmon_lsjson=labmon_entries,
                )
                p1, p2, p3 = self._patch_rclone(fr2, fp2)
                with p1, p2, p3:
                    d2 = EP.read_drive_quota(now=T0 + 10, scan=True, max_entries=5)
                self.assertEqual(d2["scan"]["scope"], "labmon_only")
                self.assertEqual(c2[-1][-1], "gdrive:labmon")

                # 4) 全盘与降级都超时 -> 静默沿用上次缓存，并同步最新 trashed_gb
                _, _, fr3, fp3, k3 = self._run(
                    "gdrive: drive\n",
                    {"total": 100 * GIB, "used": 30 * GIB, "trashed": 8 * GIB, "free": 70 * GIB},
                    subprocess.TimeoutExpired(["rclone", "lsjson"], 0.05),
                    labmon_lsjson=subprocess.TimeoutExpired(["rclone", "lsjson"], 0.05),
                )
                p1, p2, p3 = self._patch_rclone(fr3, fp3)
                with p1, p2, p3, redirect_stderr(io.StringIO()):
                    d3 = EP.read_drive_quota(now=T0 + 20, scan=True, scan_timeout=0.05)
                self.assertEqual(d3["used_gb"], 30.0)
                self.assertEqual(d3["trash_gb"], 8.0)
                self.assertEqual(d3["scan"]["projects"], {"proj-a": 4.0}, "失败沿用上次缓存")
                self.assertEqual(d3["scan"]["trashed_gb"], 8.0, "沿用缓存时同步最新回收站体积")
                self.assertEqual(k3, ["gdrive:", "gdrive:labmon"])

    def test_server_save_colab_scan_validation_carryover_history_and_view(self):
        """#712：服务端严格校验 scan 白名单、同远端沿用 scan、维护近 30 天走势点，并经 users.view 仅本人可见。"""
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {
                "LABMON_STATE": tmp, "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1", "LABMON_LAN": "off"}):
            LS.set_marker(True, "test")
            FX.make_token("alice", role="user", scopes=("read", "project"))
            FX.make_token("bob", role="user", scopes=("read", "project"))
            scan = {
                "at": T0,
                "scope": "full",
                "projects": {"proj-a": 4.5},
                "shared": {"datasets": 10.0, "weights": 2.0, "envs": 0.0, "cache": 0.0, "tmp-transfer": 0.0},
                "other_drive_gb": 3.5,
                "trashed_gb": 1.0,
            }
            # 拒绝非白名单 shared 键与非法项目名
            with self.assertRaises(EP.EphemeralError):
                EP.save_colab("alice", {"drive": {"remote": "gdrive", "total_gb": 100.0, "scan": dict(scan, shared={"private_dir": 1.0})}}, t=T0)
            with self.assertRaises(EP.EphemeralError):
                EP.save_colab("alice", {"drive": {"remote": "gdrive", "total_gb": 100.0, "scan": dict(scan, projects={"../etc": 1.0})}}, t=T0)

            # 首次带 scan 保存
            r1 = EP.save_colab("alice", {"balance": 50.0, "drive": {"remote": "gdrive", "total_gb": 100.0, "used_gb": 21.0, "trash_gb": 1.0, "free_gb": 79.0, "scan": scan}}, t=T0)
            self.assertEqual(r1["drive"]["scan"]["projects"], {"proj-a": 4.5})
            self.assertEqual(len(r1["drive"]["history"]), 1)

            # 2 小时后仅推 about（无 scan）：沿用上次 scan 且追加走势点
            r2 = EP.save_colab("alice", {"drive": {"remote": "gdrive", "total_gb": 100.0, "used_gb": 23.0, "trash_gb": 2.0, "free_gb": 77.0}}, t=T0 + 7200)
            self.assertEqual(r2["drive"]["scan"]["projects"], {"proj-a": 4.5}, "同远端未带 scan 时沿用旧 scan")
            self.assertEqual(len(r2["drive"]["history"]), 2)
            self.assertEqual(r2["drive"]["history"][-1]["used_gb"], 23.0)

            # 经 users.view 仅本人可见
            va = U.view(U.Ident("alice", "user", frozenset({"read"}), "session", "k1"), {"generated": T0 + 7200, "hosts": [], "projects": {}})
            vb = U.view(U.Ident("bob", "user", frozenset({"read"}), "session", "k2"), {"generated": T0 + 7200, "hosts": [], "projects": {}})
            self.assertEqual(va["my_colab"]["drive"]["scan"]["scope"], "full")
            self.assertEqual(len(va["my_colab"]["drive"]["history"]), 2)
            self.assertIsNone(vb.get("my_colab"))

            # 切换远端时重置 scan 与 history
            r3 = EP.save_colab("alice", {"drive": {"remote": "gdrive2", "total_gb": 15.0, "used_gb": 1.0, "trash_gb": 0.0, "free_gb": 14.0}}, t=T0 + 7300)
            self.assertNotIn("scan", r3["drive"])
            self.assertEqual(len(r3["drive"]["history"]), 1)

    def test_skip_without_rclone_and_with_ambiguous_remotes(self):
        with tempfile.TemporaryDirectory() as tmp:
            no_env = Path(tmp) / "missing.env"
            base_env = {k: v for k, v in os.environ.items() if not k.startswith("RCLONE_CONFIG_")}
            base_env.update({"LABMON_STATE": tmp, "LABMON_RCLONE_ENV": str(no_env)})
            with mock.patch.dict(os.environ, base_env, clear=True):
                with mock.patch.object(EP.shutil, "which", return_value=None), redirect_stderr(io.StringIO()) as e:
                    self.assertIsNone(EP.read_drive_quota())
                self.assertEqual(e.getvalue(), "", "没装 rclone 不报错")
                calls, _, fr, fp, _ = self._run("a: drive\nb: drive\n", {"total": 1})
                p1, p2, p3 = self._patch_rclone(fr, fp)
                with p1, p2, p3, redirect_stderr(io.StringIO()) as e:
                    self.assertIsNone(EP.read_drive_quota())
                self.assertIn("--drive-remote", e.getvalue())
                self.assertEqual(calls, [["listremotes", "--long"]], "多个远端不猜、不调 about")
                calls, _, fr, fp, _ = self._run("", {"total": 2 * GIB, "free": GIB})
                p1, p2, p3 = self._patch_rclone(fr, fp)
                with p1, p2, p3:
                    self.assertEqual(EP.read_drive_quota("b:")["remote"], "b")
                self.assertEqual(calls, [["about", "b:", "--json"]])

    def test_sync_pushes_drive_and_cli_scan_drive_flag(self):
        usage = subprocess.CompletedProcess(["colab", "usage"], 0, "Current balance: 42.5\nUsage rate: 4.8 CU/hr\nActive assignments: 1\n", "")
        drive = {"remote": "gdrive", "total_gb": 15.0, "used_gb": 3.0, "trash_gb": 0.0, "free_gb": 12.0}
        with mock.patch.object(EP, "find_colab_bin", return_value="colab"), mock.patch.object(EP.subprocess, "run", return_value=usage), \
                mock.patch.object(EP, "read_drive_quota", return_value=drive) as rq, \
                mock.patch.object(client, "call", return_value={"online_count": 1}) as call, redirect_stdout(io.StringIO()) as o:
            rc = EP.sync_colab_usage(drive_remote="gdrive")
        self.assertEqual(rc, 0)
        rq.assert_called_once_with("gdrive", quiet=False)
        self.assertEqual(call.call_args.args[2]["drive"], drive)
        self.assertIn("Drive 剩 12 GiB", o.getvalue())

        # CLI --scan-drive 透传 scan=True
        with mock.patch.object(EP, "find_colab_bin", return_value="colab"), mock.patch.object(EP.subprocess, "run", return_value=usage), \
                mock.patch.object(EP, "read_drive_quota", return_value=drive) as rq2, \
                mock.patch.object(client, "call", return_value={"online_count": 1}), redirect_stdout(io.StringIO()):
            rc2 = CLI.cmd_colab(["sync", "--drive-remote", "gdrive", "--scan-drive"])
        self.assertEqual(rc2, 0)
        rq2.assert_called_once_with("gdrive", quiet=False, scan=True)

    def test_drive_cleanup_env_precedence_and_sync(self):
        """#768：labmon colab drive-cleanup 复用 _rclone_subprocess_env()：终端变量(账号 A)严格优先于 rclone-gdrive.env(账号 B)，忽略无关键，成功后自动同步。"""
        tok_a = '{"access_token":"ACCOUNT_A_TERM"}'
        tok_b = '{"access_token":"ACCOUNT_B_FILE"}'
        with tempfile.TemporaryDirectory() as tmp:
            env_file = Path(tmp) / "rclone-gdrive.env"
            env_file.write_text(
                "export RCLONE_CONFIG_GDRIVE_TYPE=drive\n"
                f"export RCLONE_CONFIG_GDRIVE_TOKEN='{tok_b}'\n"
                "export RCLONE_CONFIG_GDRIVE_SCOPE=drive\n"
                "UNRELATED_KEY=must_ignore\n",
                encoding="utf-8",
            )
            calls: list[tuple[list[str], dict]] = []

            def fake_run(cmd, **kw):
                calls.append((list(cmd), dict(kw.get("env") or {})))
                if cmd[1] == "listremotes":
                    return mock.Mock(returncode=0, stdout="", stderr="")
                return mock.Mock(returncode=0, stdout="", stderr="")

            base_env = {k: v for k, v in os.environ.items() if not k.startswith("RCLONE_CONFIG_")}
            base_env.update({
                "LABMON_RCLONE_ENV": str(env_file),
                "RCLONE_CONFIG_GDRIVE_TOKEN": tok_a,
            })
            with mock.patch.dict(os.environ, base_env, clear=True), \
                    mock.patch.object(EP.shutil, "which", return_value="/usr/bin/rclone"), \
                    mock.patch.object(EP.subprocess, "run", side_effect=fake_run), \
                    mock.patch.object(EP, "sync_colab_usage", return_value=0) as sync_m, \
                    redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
                rc = CLI.cmd_colab(["drive-cleanup"])
                self.assertNotIn("RCLONE_CONFIG_GDRIVE_SCOPE", os.environ, "绝不修改当前进程 os.environ")
            self.assertEqual(rc, 0, err.getvalue())
            self.assertEqual(calls[0][0], ["/usr/bin/rclone", "listremotes", "--long"])
            self.assertEqual(calls[1][0], ["/usr/bin/rclone", "cleanup", "gdrive:"])
            sub_env = calls[1][1]
            self.assertEqual(sub_env["RCLONE_CONFIG_GDRIVE_TOKEN"], tok_a, "终端环境变量必须优先于 env 文件")
            self.assertEqual(sub_env["RCLONE_CONFIG_GDRIVE_TYPE"], "drive", "env 文件中未在终端设置的键应补齐")
            self.assertEqual(sub_env["RCLONE_CONFIG_GDRIVE_SCOPE"], "drive")
            self.assertNotIn("UNRELATED_KEY", sub_env, "非 RCLONE_CONFIG_* 键绝不加载")
            sync_m.assert_called_once_with(colab_bin=None, drive_remote="gdrive")
            self.assertIn("已清空 Google Drive 回收站（远端 gdrive:）", out.getvalue())

    def test_drive_cleanup_rejects_bad_remote_and_handles_failure(self):
        """#768：非法远端名、缺 rclone、多远端与 rclone cleanup 失败均返回非 0 且不误触发同步。"""
        with mock.patch.object(EP.shutil, "which", return_value="/usr/bin/rclone"), \
                mock.patch.object(EP, "sync_colab_usage") as sync_m:
            for bad in ("-rf", "--config=/tmp/x", "gdrive; rm -rf /", "a/b", "", "   "):
                with redirect_stderr(io.StringIO()) as err:
                    rc = EP.drive_cleanup_cli(drive_remote=bad)
                self.assertEqual(rc, 2, f"应拒绝非法远端名 {bad!r}")
                self.assertIn("不合法", err.getvalue())
            sync_m.assert_not_called()

        # 未安装 rclone
        with mock.patch.object(EP.shutil, "which", return_value=None), \
                mock.patch.object(EP, "sync_colab_usage") as sync_m, \
                redirect_stderr(io.StringIO()) as err:
            self.assertEqual(EP.drive_cleanup_cli(drive_remote="gdrive"), 3)
            self.assertIn("未找到 rclone", err.getvalue())
            sync_m.assert_not_called()

        # 多个 Drive 远端未指定 --drive-remote
        with mock.patch.object(EP.shutil, "which", return_value="/usr/bin/rclone"), \
                mock.patch.object(EP, "_drive_remotes", return_value=["gd1", "gd2"]), \
                mock.patch.object(EP, "sync_colab_usage") as sync_m, \
                redirect_stderr(io.StringIO()) as err:
            self.assertEqual(EP.drive_cleanup_cli(), 2)
            self.assertIn("--drive-remote", err.getvalue())
            sync_m.assert_not_called()

        # rclone cleanup 返回非 0：不误触发 sync
        with mock.patch.object(EP.shutil, "which", return_value="/usr/bin/rclone"), \
                mock.patch.object(EP.subprocess, "run", return_value=mock.Mock(returncode=1, stdout="", stderr="failed to cleanup")), \
                mock.patch.object(EP, "sync_colab_usage") as sync_m, \
                redirect_stderr(io.StringIO()) as err:
            self.assertEqual(CLI.cmd_colab(["drive-cleanup", "--drive-remote", "gdrive:"]), 3)
            self.assertIn("failed to cleanup", err.getvalue())
            sync_m.assert_not_called()


class PeriodicSyncTest(unittest.TestCase):
    """keepalive 与 relay 共用 EP.PeriodicSync：核对到远端还在时每 15 分钟顺带同步一次 CU 余额（relay 不跑 keepalive，同样要同步）。"""

    def test_keepalive_syncs_every_15_minutes(self):
        it = iter([{"alive": True, "starttime": 7}] * 7 + [{"alive": False}])
        now = [0.0]
        with mock.patch.object(EP, "find_colab_bin", return_value="colab"), \
                mock.patch.object(CR, "exec_remote", side_effect=lambda *a, **k: next(it)), \
                mock.patch.object(EP, "sync_colab_usage", return_value=0) as sync, redirect_stdout(io.StringIO()):
            rc = CL.keepalive_cli(pid=42, every=300, sleep=lambda s: now.__setitem__(0, now[0] + s), clock=lambda: now[0])
        self.assertEqual(rc, 0)
        self.assertEqual(sync.call_count, 2, "7 次核对（0、5、…、30 分钟）：第 15、30 分钟各同步一次")
        sync.assert_called_with(colab_bin="colab", quiet_drive=True)

    def test_relay_loop_ticks_after_each_probe(self):
        relay = CR.ColabRelay(colab_bin="colab", pid=42, interval=5.0)
        relay.sync = mock.Mock()
        tracker = mock.Mock(stop_requested=False, project="proj-a", job_id="j1", host_id="colab-r")
        tracker.heartbeat.return_value = (200, {})
        tracker._is_non_retryable_4xx.return_value = False
        with mock.patch.object(CR, "start", return_value=(tracker, mock.Mock(), {})), \
                mock.patch.object(relay, "_ingest", side_effect=[True, True, True, False]), \
                mock.patch.object(relay, "_wait"), mock.patch.object(relay, "probe", return_value={}), \
                mock.patch.object(CR.LE, "_finish_attached_exit", return_value=0), redirect_stderr(io.StringIO()):
            self.assertEqual(relay.run(), 0)
        self.assertEqual(relay.sync.tick.call_count, 3, "每轮探测成功后都问一次要不要同步")

    def test_periodic_sync_interval(self):
        now = [100.0]
        with mock.patch.object(EP, "sync_colab_usage", return_value=0) as sync:
            ps = EP.PeriodicSync("colab", clock=lambda: now[0])
            self.assertFalse(ps.tick(), "启动时不同步（launch 上线时已同步过）")
            now[0] += EP.COLAB_SYNC_EVERY_S
            self.assertTrue(ps.tick())
            now[0] += 60
            self.assertFalse(ps.tick())
        self.assertEqual(sync.call_count, 1)


class ColabSubscriptionExpiryTest(unittest.TestCase):
    """#742：按月度订阅周期与实时余额 FIFO 逆序精确推算 CU 到期日（含短月/闰年、90 天过期、超额买包兜底、校验与 CLI）。"""

    @staticmethod
    def _ts(date_s: str, hour: int = 12, minute: int = 0, second: int = 0) -> float:
        y, m, d = (int(x) for x in date_s.split("-"))
        return datetime.datetime(y, m, d, hour, minute, second).timestamp()

    def test_first_period_and_start_date_boundaries(self):
        sub = {"grant_day": 15, "monthly_cu": 100.0, "start_date": "2026-03-15"}
        # 早于首期订阅日：无有效订阅期，余额退回 expire_at/pre 兜底不丢数额
        d_before = {"subscription": sub, "balance": 60.0, "expire_at": "2026-04-30"}
        lots_before = EP.colab_lots(d_before, self._ts("2026-03-14"))
        self.assertEqual([(x["cu"], x["exp_date"], x["pre"]) for x in lots_before], [(60.0, "2026-04-30", True)])

        # 首期未满月（2026-03-20）：仅 3/15 一期，剩余 72.5 CU 于 3/15 + 90 天 = 2026-06-13 到期
        d_first = {"subscription": sub, "balance": 72.5}
        lots_first = EP.colab_lots(d_first, self._ts("2026-03-20"))
        self.assertEqual(len(lots_first), 1)
        self.assertEqual(lots_first[0]["cu"], 72.5)
        self.assertEqual(lots_first[0]["grant_date"], "2026-03-15")
        self.assertEqual(lots_first[0]["exp_date"], "2026-06-13")
        self.assertTrue(lots_first[0]["sub"])
        self.assertFalse(lots_first[0]["pre"])

    def test_multi_period_rollover_fifo_and_long_unsynced_recovery(self):
        # 多月未同步（无 ledger），一次同步余额 235 CU → 逆序分配到最新 3 期，按 FIFO 从旧到新返回
        sub = {"grant_day": 15, "monthly_cu": 100.0, "start_date": None}
        d = {"subscription": sub, "balance": 235.0}
        lots = EP.colab_lots(d, self._ts("2026-06-01"))
        self.assertEqual(
            [(x["grant_date"], x["cu"], x["exp_date"]) for x in lots],
            [
                ("2026-03-15", 35.0, "2026-06-13"),
                ("2026-04-15", 100.0, "2026-07-14"),
                ("2026-05-15", 100.0, "2026-08-13"),
            ],
        )
        # 2 期滚存：余额 140 CU → 4/15 剩 40、5/15 剩 100
        lots2 = EP.colab_lots({"subscription": sub, "balance": 140.0}, self._ts("2026-06-01"))
        self.assertEqual(
            [(x["grant_date"], x["cu"], x["exp_date"]) for x in lots2],
            [("2026-04-15", 40.0, "2026-07-14"), ("2026-05-15", 100.0, "2026-08-13")],
        )

    def test_month_end_and_leap_year_alignment(self):
        # 平年 2026 年 grant_day=31：2 月对齐 2/28，4 月对齐 4/30
        sub31 = {"grant_day": 31, "monthly_cu": 100.0, "start_date": None}
        lots_non_leap = EP.colab_lots({"subscription": sub31, "balance": 260.0}, self._ts("2026-05-10"))
        self.assertEqual(
            [(x["grant_date"], x["cu"], x["exp_date"]) for x in lots_non_leap],
            [
                ("2026-02-28", 60.0, "2026-05-29"),
                ("2026-03-31", 100.0, "2026-06-29"),
                ("2026-04-30", 100.0, "2026-07-29"),
            ],
        )
        # 闰年 2028 年 grant_day=29/31：2 月对齐 2/29
        sub29 = {"grant_day": 29, "monthly_cu": 100.0, "start_date": None}
        lots_leap = EP.colab_lots({"subscription": sub29, "balance": 180.0}, self._ts("2028-04-10"))
        self.assertEqual(
            [(x["grant_date"], x["cu"], x["exp_date"]) for x in lots_leap],
            [
                ("2028-02-29", 80.0, "2028-05-29"),
                ("2028-03-29", 100.0, "2028-06-27"),
            ],
        )

    def test_exact_90_day_expiry_window_and_short_feb_boundary(self):
        # 2026-01-31 + 90 天 = 2026-05-01：5/1 23:59:58 仍有效（含 4 期），5/2 00:00:00 自动过期
        sub31 = {"grant_day": 31, "monthly_cu": 100.0, "start_date": None}
        d = {"subscription": sub31, "balance": 350.0}
        lots_day90 = EP.colab_lots(d, self._ts("2026-05-01", 23, 59, 58))
        self.assertEqual(
            [(x["grant_date"], x["cu"], x["exp_date"]) for x in lots_day90],
            [
                ("2026-01-31", 50.0, "2026-05-01"),
                ("2026-02-28", 100.0, "2026-05-29"),
                ("2026-03-31", 100.0, "2026-06-29"),
                ("2026-04-30", 100.0, "2026-07-29"),
            ],
        )
        # 次日 00:00:00，1/31 那期过期，350 CU 超出剩余 3 期（300 CU）的 50 CU 走兜底不丢数额
        lots_day91 = EP.colab_lots({"subscription": sub31, "balance": 250.0}, self._ts("2026-05-02", 0, 0, 0))
        self.assertEqual(
            [(x["grant_date"], x["cu"], x["exp_date"]) for x in lots_day91],
            [
                ("2026-02-28", 50.0, "2026-05-29"),
                ("2026-03-31", 100.0, "2026-06-29"),
                ("2026-04-30", 100.0, "2026-07-29"),
            ],
        )

    def test_excess_balance_topup_fallback_preserves_total(self):
        # 首期 2026-05-15，5/20 时仅有 1 期（100 CU），实时余额 160 CU（另买了 60 CU 散包）
        sub = {"grant_day": 15, "monthly_cu": 100.0, "start_date": "2026-05-15"}
        t = self._ts("2026-05-20")
        d = {"subscription": sub, "balance": 160.0, "expire_at": "2026-07-01"}
        lots = EP.colab_lots(d, t)
        self.assertAlmostEqual(sum(x["cu"] for x in lots), 160.0, places=2)
        self.assertEqual([(x["cu"], x["exp_date"], x["pre"]) for x in lots], [
            (60.0, "2026-07-01", True),
            (100.0, "2026-08-13", False),
        ])
        # 未填 expire_at 时超额部分仍保留为 pre=True、exp=None，且 next_lot 仍可跳过它取到订阅批次
        d_no_exp = {"subscription": sub, "balance": 160.0, "expire_at": None}
        lots_no_exp = EP.colab_lots(d_no_exp, t)
        self.assertAlmostEqual(sum(x["cu"] for x in lots_no_exp), 160.0, places=2)
        self.assertTrue(lots_no_exp[0]["pre"])
        self.assertIsNone(lots_no_exp[0]["exp"])
        self.assertEqual(lots_no_exp[1]["exp_date"], "2026-08-13")

    def test_validation_save_view_budget_and_clear_fallback(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {
                "LABMON_STATE": tmp, "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1", "LABMON_LAN": "off"}):
            LS.set_marker(True, "test")
            FX.make_token("alice", role="user", scopes=("read", "project"))
            FX.make_token("bob", role="user", scopes=("read", "project"))

            for bad in (
                "bad",
                {"grant_day": 0, "monthly_cu": 100},
                {"grant_day": 32, "monthly_cu": 100},
                {"grant_day": True, "monthly_cu": 100},
                {"grant_day": 15.5, "monthly_cu": 100},
                {"grant_day": 15, "monthly_cu": 0},
                {"grant_day": 15, "monthly_cu": -10},
                {"grant_day": 15, "monthly_cu": float("inf")},
                {"grant_day": 15, "monthly_cu": 100001},
                {"grant_day": 15, "monthly_cu": 100, "start_date": "2026-02-30"},
                {"grant_day": 15, "monthly_cu": 100, "start_date": "2026/03/01"},
            ):
                with self.assertRaises(EP.EphemeralError):
                    EP.save_colab("alice", {"subscription": bad})

            # 仅配置订阅（无余额）：colab_view 不返回 None，pre_open 为 False，不影响他人 bob
            v0 = EP.save_colab("alice", {"subscription": {"grant_day": 10, "monthly_cu": 100, "start_date": None}})
            self.assertEqual(v0["subscription"], {"grant_day": 10, "monthly_cu": 100.0, "start_date": None})
            self.assertFalse(v0["pre_open"])
            self.assertIsNotNone(EP.colab_view("alice"))
            self.assertIsNone(EP.colab_view("bob"))

            # 同步余额后自动按订阅推算 lots、next_lot 与 colab_budget
            now = round(time.time())
            v1 = EP.save_colab("alice", {"balance": 135.0, "rate": 5.0}, t=now)
            self.assertEqual(len(v1["lots"]), 2)
            self.assertTrue(all(x.get("sub") for x in v1["lots"]))
            self.assertFalse(v1["pre_open"])
            self.assertIsNotNone(v1["next_lot"])

            # 清除订阅：回退原 ledger / expire_at 逻辑
            v2 = EP.save_colab("alice", {"subscription": None}, t=now + 10)
            self.assertIsNone(v2["subscription"])
            self.assertTrue(v2["pre_open"])
            self.assertTrue(all(not x.get("sub") for x in v2["lots"]))

    def test_snapshot_updated_time_prevents_stale_reallocation_across_grant_day(self):
        # 回归（PR #779 P2-1）：3/14 同步余额 80 CU，3/15 查询不把旧余额错误延后到 3/15 新一期；
        # 5/17 查询时 2/15 批次（5/16 到期）按查询时刻过滤过期。
        sub = {"grant_day": 15, "monthly_cu": 100.0, "start_date": None}
        upd = self._ts("2026-03-14", 12, 0, 0)
        d = {"subscription": sub, "balance": 80.0, "updated": upd}
        lots_on_grant = EP.colab_lots(d, self._ts("2026-03-15", 12, 0, 0))
        self.assertEqual(
            [(x["grant_date"], x["cu"], x["exp_date"]) for x in lots_on_grant],
            [("2026-02-15", 80.0, "2026-05-16")],
        )
        # 与 colab_budget 按 updated 计算的批次完全一致
        self.assertEqual(lots_on_grant, EP.colab_lots(d, upd))
        # 超过 5/16 后按查询时刻自动过期不列
        self.assertEqual(EP.colab_lots(d, self._ts("2026-05-17", 0, 0, 0)), [])

    def test_short_gap_topup_preserved_even_below_subscription_capacity(self):
        # 回归（PR #779 P2-2）：5/15 订阅 100 CU 用完后，5/20 额外买包 50 CU（短间隔同步 <= 2 天），
        # 即使总余额 50 <= 100 仍保留 5/20 买包批次（8/18 到期，不标 sub），不误归入 5/15 订阅期。
        sub = {"grant_day": 15, "monthly_cu": 100.0, "start_date": "2026-05-15"}
        t_zero = self._ts("2026-05-19", 18, 0, 0)
        t_topup = self._ts("2026-05-20", 12, 0, 0)
        led = EP._ledger_apply(None, 0.0, 0.0, None, t_zero)
        led = EP._ledger_apply(led, 50.0, 0.0, 0.0, t_topup)
        d = {"subscription": sub, "balance": 50.0, "updated": t_topup, "ledger": led}
        lots = EP.colab_lots(d, self._ts("2026-05-21", 12, 0, 0))
        self.assertEqual(len(lots), 1)
        self.assertEqual(lots[0]["cu"], 50.0)
        self.assertFalse(lots[0].get("sub", False))
        self.assertFalse(lots[0]["pre"])
        self.assertEqual(lots[0]["exp_date"], "2026-08-18")

        # 若 5/15 订阅还剩 70 + 5/20 买包 50 = 120 CU：先用 5/15（8/13 到期，订阅），后用 5/20（8/18 到期，买包）
        d_mix = {"subscription": sub, "balance": 120.0, "updated": t_topup, "ledger": led}
        lots_mix = EP.colab_lots(d_mix, self._ts("2026-05-21", 12, 0, 0))
        self.assertEqual(
            [(x["cu"], x["exp_date"], bool(x.get("sub"))) for x in lots_mix],
            [(70.0, "2026-08-13", True), (50.0, "2026-08-18", False)],
        )

        # 对照：长间隔未同步（如隔 40 天同步导致中点落在月中）不误判为额外买包，仍按月度订阅精确反推
        t_old = self._ts("2026-04-10", 12, 0, 0)
        led_long = EP._ledger_apply(None, 20.0, 0.0, None, t_old)
        led_long = EP._ledger_apply(led_long, 80.0, 0.0, 0.0, t_topup)
        d_long = {"subscription": sub, "balance": 80.0, "updated": t_topup, "ledger": led_long}
        lots_long = EP.colab_lots(d_long, self._ts("2026-05-21", 12, 0, 0))
        self.assertEqual(
            [(x["grant_date"], x["cu"], x["exp_date"], bool(x.get("sub"))) for x in lots_long],
            [("2026-05-15", 80.0, "2026-08-13", True)],
        )

    def test_cli_subscription_commands(self):
        calls: list[tuple] = []

        def fake_call(method, path, body=None):
            calls.append((method, path, body))
            if method == "POST" and body == {"subscription": None}:
                return {"ok": True, "colab": {"subscription": None, "lots": []}}
            return {
                "ok": True,
                "colab": {
                    "subscription": {"grant_day": 15, "monthly_cu": 100.0, "start_date": "2026-03-15"},
                    "lots": [{"cu": 80.0, "exp_date": "2026-06-13", "grant_date": "2026-03-15", "pre": False, "sub": True}],
                },
            }

        with mock.patch("labmon.client.call", side_effect=fake_call), redirect_stdout(io.StringIO()) as out:
            rc = EP.colab_subscription_cli(grant_day=15, monthly_cu=100.0, start_date="2026-03-15")
            self.assertEqual(rc, 0)
            self.assertIn("每月 15 日发放 100 CU", out.getvalue())
            self.assertIn("2026-06-13 到期", out.getvalue())
            self.assertEqual(EP.colab_subscription_cli(clear=True), 0)
        self.assertEqual(calls[0][0], "POST")
        self.assertEqual(calls[0][1], "/api/ephemeral/colab")
        self.assertEqual(calls[1][2], {"subscription": None})

        with redirect_stderr(io.StringIO()):
            self.assertEqual(EP.colab_subscription_cli(grant_day=15), 2)


if __name__ == "__main__":
    unittest.main()

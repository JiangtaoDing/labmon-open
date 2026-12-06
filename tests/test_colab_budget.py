"""#700：Colab 额度交给实验会话规划——labmon status 的「Colab 额度」段、colab_budget 告警、保活顺带同步与 Drive 额度。"""
from __future__ import annotations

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

from labmon import api as API  # noqa: E402
from labmon import client  # noqa: E402
from labmon import colab_launch as CL  # noqa: E402
from labmon import colab_relay as CR  # noqa: E402
from labmon import collect as C  # noqa: E402
from labmon import ephemeral as EP  # noqa: E402
from labmon import lease as LS  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon import store as DB  # noqa: E402
from labmon.config import GIB  # noqa: E402
from labmon.state import save_json  # noqa: E402

T0 = 1_793_900_000.0


def _payload(hid: str, now: float, *, jobs: list[dict], cu_rate: float | None = 4.8, accel: str = "L4", project: str = "proj-a") -> dict:
    body = {
        "host_id": hid, "label": f"Colab {hid}", "instance_id": f"i-{hid}", "project": project, "ttl_s": 600, "client_t": now,
        "accel": accel, "gpus": [{"index": 0, "name": "NVIDIA L4", "mem_used": 6144.0, "mem_total": 23034.0, "util": 85.0}],
        "cpu_pct": 40.0, "cpu_count": 8, "mem": {"used_gb": 4.0, "limit_gb": 50.0}, "storage": [], "jobs": jobs,
    }
    if cu_rate is not None:
        body["cu_rate"] = cu_rate
    return body


def _jobs(now: float) -> list[dict]:
    """在跑一条（估时 2 小时、已跑 30 分钟，约 90 分钟后结束），排队两条：一条估时 1 小时，一条没估时。"""
    return [
        {"id": "run1", "status": "running", "gpus": [0], "start_ts": now - 1800, "est_min": 120.0},
        {"id": "q1", "status": "queued", "est_min": 60.0},
        {"id": "q2", "status": "queued"},
    ]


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
        """真实上游：project_hosts / as_probe → collect.build，与 ephemeral_unmonitored 的测试同一接法；快照写到项目目录给 api.status 读。"""
        cfg = PJ.load_cfg(pid)
        for rec in EP.project_hosts(pid, now):
            hid = rec["host_id"]
            cfg["hosts"].append({"id": hid, "label": rec.get("label") or hid, "ephemeral": True, "ssh": None, "returned": None})
            cfg["queues"].append({
                "id": f"ephemeral:{hid}", "host": hid, "root": f"ephemeral/{hid}", "jobs": EP.EPHEMERAL_QUEUE, "type": "ephemeral",
                "discover": False, "reg": True, "reg_live": True, "name": f"临时 · {hid}", "state_dir": None, "logs_dir": None,
                "hide_done_hours": 24,
            })
        probes = {h["id"]: EP.as_probe(h["id"], now) for h in cfg["hosts"] if h.get("ephemeral")}
        with mock.patch("labmon.collect.time.time", return_value=now):
            snap = C.build(cfg, probes, self.root / pid / "out", glob_snap={"hosts": [], "projects": []})
        PJ.out_dir(pid).mkdir(parents=True, exist_ok=True)
        save_json(PJ.out_dir(pid) / "snapshot.json", snap)
        return snap

    def _budget_alerts(self, snap: dict) -> dict:
        return {a["key"]: a for a in snap["alerts"] if a["key"].startswith("colab_budget:")}

    def _status(self, pid: str, now: float, viewer: str | None) -> str:
        return API.status(pid, None, now, viewer=viewer)["out"]

    def test_runway_queue_estimate_low_alert_and_owner_only_status(self):
        EP.push(_payload("colab-a1", T0, jobs=_jobs(T0)), who="alice", t=T0)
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
        EP.push(_payload("colab-a1", T0, jobs=_jobs(T0)), who="alice", t=T0)
        EP.save_colab("alice", {"balance": 50.0, "rate": 50.0}, t=T0)          # 1 小时用完，在跑的还要约 1.5 小时
        snap = self._snap("proj-a", T0 + 10)
        self.assertEqual(list(self._budget_alerts(snap)), ["colab_budget:alice:short"])
        self.assertIn("撑不到本项目在跑 Colab 任务的预计结束", self._status("proj-a", T0 + 10, "alice"))

    def test_pre_ledger_balance_expires_before_used(self):
        """开始记账时的余额是一批“记账前余额”，到期日用手填的；按速率到期前用不完的部分作废，续航截在到期那一刻。"""
        EP.push(_payload("colab-a1", T0, jobs=_jobs(T0)), who="alice", t=T0)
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
        EP.push(_payload("colab-a1", sync, jobs=_jobs(sync)), who="alice", t=sync)
        EP.save_colab("alice", {"balance": 10.0, "rate": 0.0, "expire_at": today}, t=sync - 60)
        EP.save_colab("alice", {"balance": 110.0, "rate": 60.0}, t=sync)
        for now in (sync + 60, sync + 600):                          # 记账前那批到期前后各看一次，结果一样
            b = EP.colab_budget("proj-a", self._snap("proj-a", now), now)
            self.assertAlmostEqual(b["until"], sync + 300 + 6000, delta=1, msg=now - sync)
            self.assertAlmostEqual(b["waste"], 5.0, delta=0.1, msg=now - sync)
        self.assertFalse(b["next_lot"]["pre"], "展示的最近一批按此刻滤：记账前那批已到期不再列")

    def test_no_alert_when_stale_rate_zero_or_offline(self):
        EP.push(_payload("colab-a1", T0, jobs=_jobs(T0)), who="alice", t=T0)
        EP.save_colab("alice", {"balance": 5.0, "rate": 0.0}, t=T0)             # 同步早于开机：速率 0 不报
        self.assertEqual(self._budget_alerts(self._snap("proj-a", T0 + 10)), {})
        EP.save_colab("alice", {"balance": 5.0, "rate": 5.0}, t=T0 - EP.COLAB_SYNC_STALE_S - 60)   # 满 30 分钟没同步：过时不报
        self.assertEqual(self._budget_alerts(self._snap("proj-a", T0 + 10)), {})
        self.assertIn("这份数字过时了", self._status("proj-a", T0 + 10, "alice"))

    def test_parallel_queue_charged_once_per_instance(self):
        """batch --par 2：两条各 60 分钟的排队任务被推演排成同时跑，整台计费只多花 1 小时，不按条累加。"""
        body = _payload("colab-a1", T0, jobs=[{"id": "q1", "status": "queued", "est_min": 60.0},
                                              {"id": "q2", "status": "queued", "est_min": 60.0}])
        body["par"] = 2
        EP.push(body, who="alice", t=T0)
        EP.save_colab("alice", {"balance": 80.0, "rate": 4.8}, t=T0)
        b = EP.colab_budget("proj-a", self._snap("proj-a", T0 + 10), T0 + 10)
        self.assertEqual((b["queued_n"], b["queued_unknown"]), (2, []))
        self.assertAlmostEqual(b["queued_cu"], 4.8, delta=0.1)

    def test_spec_rate_fallback_from_usage_history(self):
        EP.push(_payload("colab-a1", T0, jobs=_jobs(T0), cu_rate=None), who="alice", t=T0)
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
        EP.push(_payload("colab-a1", T0, jobs=_jobs(T0)), who="alice", t=T0)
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
        self.assertEqual(led["lots"], [{"t": None, "cu": 10.0, "pre": True}, {"t": round(T0 + 10800), "cu": 105.0, "pre": False}])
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
    """本机 rclone 只打桩：listremotes 找唯一 drive 远端，about --json 一次读额度。"""

    def _run(self, remotes: str, about: dict | None):
        calls: list = []

        def fake(argv, **kw):
            calls.append(argv[1:])
            if argv[1] == "listremotes":
                return subprocess.CompletedProcess(argv, 0, remotes, "")
            return subprocess.CompletedProcess(argv, 0 if about else 1, json.dumps(about or {}), "")
        return calls, fake

    def test_single_remote_about(self):
        calls, fake = self._run("gdrive: drive\nstore: s3\n", {"total": 100 * GIB, "used": 60 * GIB, "trash": 5 * GIB, "free": 40 * GIB})
        with mock.patch.object(EP.shutil, "which", return_value="/usr/bin/rclone"), mock.patch.object(EP.subprocess, "run", side_effect=fake):
            d = EP.read_drive_quota()
        self.assertEqual(d, {"remote": "gdrive", "total_gb": 100.0, "used_gb": 60.0, "trash_gb": 5.0, "free_gb": 40.0})
        self.assertEqual(calls, [["listremotes", "--long"], ["about", "gdrive:", "--json"]])

    def test_skip_without_rclone_and_with_ambiguous_remotes(self):
        with mock.patch.object(EP.shutil, "which", return_value=None), redirect_stderr(io.StringIO()) as e:
            self.assertIsNone(EP.read_drive_quota())
        self.assertEqual(e.getvalue(), "", "没装 rclone 不报错")
        calls, fake = self._run("a: drive\nb: drive\n", {"total": 1})
        with mock.patch.object(EP.shutil, "which", return_value="/usr/bin/rclone"), mock.patch.object(EP.subprocess, "run", side_effect=fake), \
                redirect_stderr(io.StringIO()) as e:
            self.assertIsNone(EP.read_drive_quota())
        self.assertIn("--drive-remote", e.getvalue())
        self.assertEqual(calls, [["listremotes", "--long"]], "多个远端不猜、不调 about")
        calls, fake = self._run("", {"total": 2 * GIB, "free": GIB})
        with mock.patch.object(EP.shutil, "which", return_value="/usr/bin/rclone"), mock.patch.object(EP.subprocess, "run", side_effect=fake):
            self.assertEqual(EP.read_drive_quota("b:")["remote"], "b")
        self.assertEqual(calls, [["about", "b:", "--json"]])

    def test_sync_pushes_drive(self):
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


if __name__ == "__main__":
    unittest.main()

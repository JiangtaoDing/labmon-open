"""推模式临时主机（Google Colab 等）与云盘共享存储监控测试（#213）。"""
from __future__ import annotations

import argparse
import ast
import io
import json
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock
from urllib import error as urlerr
from urllib import request as urlreq

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import fixtures as FX  # noqa: E402

from labmon import api as API  # noqa: E402
from labmon import collect as C  # noqa: E402
from labmon import deploy as DP  # noqa: E402
from labmon import disk as DK  # noqa: E402
from labmon import ephemeral as EP  # noqa: E402
from labmon import labmon_ephemeral as LE  # noqa: E402
from labmon import lease as LS  # noqa: E402
from labmon import overview as O  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon import records as RC  # noqa: E402
from labmon import state as ST  # noqa: E402
from labmon import store as DB  # noqa: E402
from labmon import users as U  # noqa: E402
from labmon import waits as W  # noqa: E402


def _usage_rows(hid: str) -> list[dict]:
    return [r for _, r in DB.query_usage(hosts=[hid])]


def _reg_project(pid: str = "proj-a", owner: str = "boss", title: str = "测试项目") -> None:
    """在当前 LABMON_STATE 下登记一个无 SSH 主机的项目。"""
    toml = f'id = "{pid}"\ntitle = "{title}"\n'
    PJ.put_config(pid, toml, {}, None, owner=owner)


def _sample_payload(
    *,
    host_id: str = "colab-t4-01",
    label: str = "Colab T4 #1",
    instance_id: str = "inst-1",
    project: str = "proj-a",
    ttl_s: int = 180,
    client_t: float | None = None,
    closing: bool = False,
    jobs: list[dict] | None = None,
    storage: list[dict] | None = None,
) -> dict:
    return {
        "host_id": host_id,
        "label": label,
        "instance_id": instance_id,
        "project": project,
        "ttl_s": ttl_s,
        "client_t": client_t,
        "closing": closing,
        "gpus": [{"index": 0, "name": "Tesla T4", "mem_used": 6144.0, "mem_total": 15360.0, "util": 85.0}],
        "cpu_pct": 45.0,
        "cpu_count": 2,
        "mem": {"used_gb": 4.2, "limit_gb": 12.7},
        "storage": storage if storage is not None else [
            {"path": "/content/drive/MyDrive", "label": "Google Drive", "kind": "cloud", "total_gb": 15.0, "avail_gb": 10.5},
            {"path": "/content", "label": "Colab 本地盘", "kind": "local", "total_gb": 78.0, "avail_gb": 50.0},
        ],
        "jobs": jobs if jobs is not None else [
            {
                "id": "colab_s1",
                "status": "running",
                "gpus": [0],
                "start_ts": (client_t or time.time()) - 300,
                "est_min": 60.0,
                "progress": [10, 100],
                "last_line": "PROGRESS 10/100 loss=0.5",
                "artifact_dir": "/content/drive/MyDrive/labmon/proj-a/runs/colab_s1",
            }
        ],
    }


class EphemeralUnitTest(unittest.TestCase):
    """核心状态机、校验、TTL 结转、防撞、低余量告警与隔离。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hosts_file = Path(self.tmp.name) / "hosts.toml"
        self.hosts_file.write_text('[[hosts]]\nid = "srv-a"\nssh = "root@192.0.2.1"\n')
        env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(Path(self.tmp.name) / "state"),
            "LABMON_HOSTS": str(self.hosts_file),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
            "LABMON_LAN": "off",
        })
        env.start()
        self.addCleanup(env.stop)
        p_started = mock.patch.dict(DP.RUNNING, {"started": 0})
        p_started.start()
        self.addCleanup(p_started.stop)
        _reg_project("proj-a", "boss", "项目 A")
        _reg_project("proj-b", "bob", "项目 B")

    def test_push_validation_clamp_and_clock_calibration(self):
        t0 = 1_800_000_000.0
        # 客户端比服务端快 1 小时，服务端应自动校准时间戳并钳制 ttl_s
        body = _sample_payload(ttl_s=30, client_t=t0 + 3600.0)
        body["jobs"][0]["start_ts"] = t0 + 3600.0 - 120.0
        res, wake = EP.push(body, who="boss", t=t0)
        self.assertTrue(res["ok"])
        self.assertTrue(wake)
        self.assertEqual(res["warnings"], [])
        rec = ST.load_json(EP._file("colab-t4-01"), {})
        self.assertEqual(rec["ttl_s"], EP.TTL_MIN)            # 30 -> 钳制到 90
        self.assertAlmostEqual(rec["jobs"][0]["start_ts"], t0 - 120.0, places=1)

        # ttl_s 上限钳制 600
        res2, _ = EP.push(_sample_payload(ttl_s=9999, client_t=t0 + 10), who="boss", t=t0 + 10)
        self.assertTrue(res2["ok"])
        self.assertEqual(ST.load_json(EP._file("colab-t4-01"), {})["ttl_s"], EP.TTL_MAX)

        # storage 超过 4 项报错 400
        bad_sto = _sample_payload(storage=[{"path": f"/p{i}", "kind": "local", "total_gb": 10, "avail_gb": 5} for i in range(5)])
        with self.assertRaises(EP.EphemeralError) as cm:
            EP.push(bad_sto, who="boss", t=t0 + 20)
        self.assertEqual(cm.exception.code, 400)

        # artifact_dir 超过 256 字符报错 400
        bad_art = _sample_payload()
        bad_art["jobs"][0]["artifact_dir"] = "/" + "a" * 260
        with self.assertRaises(EP.EphemeralError) as cm:
            EP.push(bad_art, who="boss", t=t0 + 20)
        self.assertEqual(cm.exception.code, 400)

        # 与 hosts.toml 重名拒绝 409
        with self.assertRaises(EP.EphemeralError) as cm:
            EP.push(_sample_payload(host_id="srv-a"), who="boss", t=t0 + 20)
        self.assertEqual(cm.exception.code, 409)

        # 跨项目抢占在线 host_id 拒绝 409
        with self.assertRaises(EP.EphemeralError) as cm:
            EP.push(_sample_payload(host_id="colab-t4-01", project="proj-b"), who="boss", t=t0 + 20)
        self.assertEqual(cm.exception.code, 409)

        # 已归档项目拒绝 409
        ST.save_json(ST.state_dir() / "projects.json", {"archived": {"proj-b": {"id": "proj-b", "t": t0}}})
        with self.assertRaises(EP.EphemeralError) as cm:
            EP.push(_sample_payload(host_id="colab-b-01", project="proj-b"), who="boss", t=t0 + 20)
        self.assertEqual(cm.exception.code, 409)

    def test_rate_limit_and_active_quota(self):
        t0 = 1_800_000_000.0
        EP.push(_sample_payload(host_id="c1", instance_id="i1"), who="boss", t=t0)
        # 5 秒内再次发普通心跳应被 429 节流
        with self.assertRaises(EP.EphemeralError) as cm:
            EP.push(_sample_payload(host_id="c1", instance_id="i1"), who="boss", t=t0 + 2.0)
        self.assertEqual(cm.exception.code, 429)

        # 任务终态跃迁（running -> done）在 5 秒内也应放行
        done_body = _sample_payload(host_id="c1", instance_id="i1")
        done_body["jobs"][0].update(status="done", end_ts=t0 + 2.5, rc=0)
        res, wake = EP.push(done_body, who="boss", t=t0 + 2.5)
        self.assertTrue(res["ok"])
        self.assertTrue(wake)

        # closing=True 在 5 秒内同样放行
        close_body = _sample_payload(host_id="c1", instance_id="i1", closing=True, jobs=[])
        res_c, _ = EP.push(close_body, who="boss", t=t0 + 3.0)
        self.assertTrue(res_c["ok"])
        self.assertEqual(ST.load_json(EP._file("c1"), {})["state"], "down")

        # 单项目最多 5 台同时在线：开 5 台成功，第 6 台回 429
        for k in range(1, 6):
            EP.push(_sample_payload(host_id=f"q-{k}", instance_id=f"qi-{k}", jobs=[]), who="boss", t=t0 + 10)
        with self.assertRaises(EP.EphemeralError) as cm:
            EP.push(_sample_payload(host_id="q-6", instance_id="qi-6", jobs=[]), who="boss", t=t0 + 10)
        self.assertEqual(cm.exception.code, 429)

    def test_ttl_timeout_settle_grace_reconnect_and_purge(self):
        t0 = 1_800_000_000.0
        EP.push(_sample_payload(host_id="colab-1", instance_id="inst-a", ttl_s=180, client_t=t0), who="boss", t=t0)

        # 看板刚重启宽限期：即使距 last_seen 超过 180s，但距 started 不足 180s 不应误判 down
        with mock.patch.dict(DP.RUNNING, {"started": t0 + 150.0}):
            recs = EP.tick(t=t0 + 250.0)
            self.assertEqual(recs[0]["state"], "online")

        # 超过 TTL 无重启宽限：自动标 down、残留 running 结转 failed 并写入 SQLite usage 表
        recs = EP.tick(t=t0 + 200.0)
        self.assertEqual(recs[0]["state"], "down")
        self.assertEqual(recs[0]["jobs"][0]["status"], "failed")
        self.assertEqual(recs[0]["jobs"][0]["rc"], -1)
        self.assertEqual([x["id"] for x in recs[0]["lost_jobs"]], ["colab_s1"])
        usage = _usage_rows("colab-1")
        self.assertEqual(len(usage), 1)
        self.assertEqual(usage[0]["n"], "colab_s1")
        self.assertEqual(usage[0]["st"], "failed")

        # 同一 instance_id 重连：恢复 online，清 down_reason
        EP.push(_sample_payload(host_id="colab-1", instance_id="inst-a", client_t=t0 + 210.0), who="boss", t=t0 + 210.0)
        self.assertEqual(ST.load_json(EP._file("colab-1"), {})["state"], "online")

        # 同名 host_id 换新 instance_id：旧实例残留 running 被自动结转进 usage
        body_new = _sample_payload(host_id="colab-1", instance_id="inst-b", client_t=t0 + 230.0, jobs=[])
        EP.push(body_new, who="boss", t=t0 + 230.0)
        rec = ST.load_json(EP._file("colab-1"), {})
        self.assertEqual(rec["instance_id"], "inst-b")

        # 优雅退出后：离线超过 1 小时总览隐藏卡片；满 7 天清理状态与 series 但保留 usage
        EP.push(_sample_payload(host_id="colab-1", instance_id="inst-b", closing=True, jobs=[]), who="boss", t=t0 + 240.0)
        series_f = ST.state_dir() / "series" / "colab-1.jsonl"
        series_f.parent.mkdir(parents=True, exist_ok=True)
        series_f.write_text('{"t": 1}\n')
        self.assertEqual(EP.overview_hosts([], {}, {}, t=t0 + 240.0 + EP.OVERVIEW_HIDE_S + 10)[0], [])
        self.assertTrue(EP._file("colab-1").exists())
        EP.tick(t=t0 + 240.0 + EP.PURGE_S + 10)
        self.assertFalse(EP._file("colab-1").exists())
        self.assertFalse(series_f.exists())
        self.assertTrue(DB.has_usage("colab-1"))

    def test_new_instance_reusing_host_id_logs_host_up(self):
        """#466：旧实例心跳超时离线写 host_down 后，新 instance_id 复用同名 host_id 上线也应写 host_up 闭合掉线事件，且不误撤旧实例超时 usage。"""
        t0 = 1_800_000_000.0
        # 1) 旧实例超时离线 → 写 host_down 并结转 usage
        b_old = _sample_payload(host_id="colab-reuse", label="Colab 复用", instance_id="inst-old", ttl_s=180, client_t=t0)
        b_old["jobs"][0]["start_ts"] = t0 - 120.0
        EP.push(b_old, who="boss", t=t0)
        EP.tick(t=t0 + 200.0)
        evs1 = list(reversed(RC.records(host="colab-reuse")))
        self.assertEqual([r["kind"] for r in evs1], ["host_down"])
        self.assertEqual(len(_usage_rows("colab-reuse")), 1)

        # 2) closing=True 上报到已 down 的 host_id 不应误写 host_up
        EP.push(_sample_payload(host_id="colab-reuse", label="Colab 复用", instance_id="inst-close", closing=True, jobs=[]), who="boss", t=t0 + 210.0)
        evs_c = list(reversed(RC.records(host="colab-reuse")))
        self.assertEqual([r["kind"] for r in evs_c], ["host_down"])

        # 3) 新实例复用同名 host_id 上线 → 写 host_up（新实例上线）、wake=True，且保留旧实例超时 usage
        b_new = _sample_payload(host_id="colab-reuse", label="Colab 复用", instance_id="inst-new", ttl_s=180, client_t=t0 + 220.0, jobs=[])
        _, wake = EP.push(b_new, who="boss", t=t0 + 220.0)
        self.assertTrue(wake)
        evs2 = list(reversed(RC.records(host="colab-reuse")))
        self.assertEqual([r["kind"] for r in evs2], ["host_down", "host_up"])
        self.assertEqual(evs2[1]["project"], "proj-a")
        self.assertIn("inst-new", evs2[1]["msg"])
        self.assertIn("新实例上线", evs2[1]["msg"])
        self.assertEqual(len(_usage_rows("colab-reuse")), 1)

        # 4) 同一 instance_id 超时后重连 → 仍写「恢复心跳」并撤销该实例误结转的 usage
        b_same = _sample_payload(host_id="colab-same", label="Colab 重连", instance_id="inst-same", ttl_s=180, client_t=t0 + 300.0)
        b_same["jobs"][0]["start_ts"] = t0 + 250.0
        EP.push(b_same, who="boss", t=t0 + 300.0)
        EP.tick(t=t0 + 500.0)
        self.assertEqual(len(_usage_rows("colab-same")), 1)
        b_same_back = _sample_payload(host_id="colab-same", label="Colab 重连", instance_id="inst-same", ttl_s=180, client_t=t0 + 510.0)
        b_same_back["jobs"][0]["start_ts"] = t0 + 250.0
        _, wake_same = EP.push(b_same_back, who="boss", t=t0 + 510.0)
        self.assertTrue(wake_same)
        evs_same = list(reversed(RC.records(host="colab-same")))
        self.assertEqual([r["kind"] for r in evs_same], ["host_down", "host_up"])
        self.assertIn("恢复心跳", evs_same[1]["msg"])
        self.assertEqual(_usage_rows("colab-same"), [])

    def test_duplicate_job_drive_low_disk_isolation_and_collect_wait_status(self):
        t0 = time.time() - 200.0
        # 两台在线实例同时跑同一个 colab_s1，且第二台云盘剩 0.5 GiB（< 1 GiB）
        r1, _ = EP.push(_sample_payload(host_id="colab-1", instance_id="i1", client_t=t0), who="boss", t=t0)
        self.assertEqual(r1["warnings"], [])
        low_sto = [
            {"path": "/content/drive/MyDrive", "label": "Google Drive", "kind": "cloud", "total_gb": 15.0, "avail_gb": 0.5},
            {"path": "/content", "label": "Colab 本地盘", "kind": "local", "total_gb": 78.0, "avail_gb": 0.3},
        ]
        r2, _ = EP.push(_sample_payload(host_id="colab-2", label="Colab #2", instance_id="i2", client_t=t0, storage=low_sto), who="boss", t=t0)
        self.assertEqual(r2["warnings"], ["duplicate_job:colab_s1"])

        # 第三台心跳超时离线（带残留任务）
        lost_job = [{"id": "colab_lost", "status": "running", "gpus": [0], "start_ts": t0 - 600, "artifact_dir": "/content/drive/MyDrive/labmon/proj-a/runs/colab_lost"}]
        EP.push(_sample_payload(host_id="colab-3", label="Colab #3", instance_id="i3", ttl_s=180, client_t=t0 - 500, jobs=lost_job), who="boss", t=t0 - 500)
        EP.tick(t=t0)

        # 运行项目采集（显式将静态算力设为 []，仅保留临时主机，#417）
        PJ.set_compute("proj-a", [], "boss")
        cfg = PJ.load_cfg("proj-a")
        with mock.patch.object(C.time, "time", return_value=t0), mock.patch.object(EP.time, "time", return_value=t0):
            snap = C.collect(cfg)
        hids = {h["id"] for h in snap["hosts"]}
        self.assertEqual(hids, {"colab-1", "colab-2", "colab-3"})
        # 校验三类告警都准确生成且带正确受众
        by_key = {a["key"]: a for a in snap["alerts"]}
        self.assertIn("ephemeral_dup:proj-a:colab_s1", by_key)
        self.assertEqual(by_key["ephemeral_dup:proj-a:colab_s1"]["to"], "agent")
        self.assertIn("ephemeral_disk_low:colab-2:/content/drive/MyDrive", by_key)
        self.assertEqual(by_key["ephemeral_disk_low:colab-2:/content/drive/MyDrive"]["to"], "agent")
        # 本地盘低于 1 GiB 不应触发云盘告警
        self.assertNotIn("ephemeral_disk_low:colab-2:/content", by_key)
        self.assertIn("ephemeral_down:colab-3:i3", by_key)
        self.assertEqual(by_key["ephemeral_down:colab-3:i3"]["to"], "both")
        self.assertIn("/content/drive/MyDrive/labmon/proj-a/runs/colab_lost", by_key["ephemeral_down:colab-3:i3"]["msg"])

        # 再次推送进度更新，验证 collect._segment_eta 按进度算速度
        b1_next = _sample_payload(host_id="colab-1", instance_id="i1", client_t=t0 + 120)
        b1_next["jobs"][0]["progress"] = [30, 100]
        EP.push(b1_next, who="boss", t=t0 + 120)
        with mock.patch.object(C.time, "time", return_value=t0 + 120), mock.patch.object(EP.time, "time", return_value=t0 + 120):
            snap2 = C.collect(cfg)
        j1 = next(j for j in snap2["jobs"] if j["id"] == "colab_s1" and j["lane"] == "ephemeral:colab-1")
        self.assertEqual(j1["progress"], [30, 100])
        self.assertEqual(j1["artifact_dir"], "/content/drive/MyDrive/labmon/proj-a/runs/colab_s1")
        self.assertIsNotNone(j1.get("eta_ts"))

        # 验证 labmon/disk.py 完全不被临时主机污染
        ehs_chk = EP.overview_hosts([{"id": "proj-a"}], {}, {}, t=t0 + 120)[0]
        dk_res, dk_notes = DK.update(ehs_chk, t0 + 120)
        self.assertEqual(dk_notes, [])
        self.assertNotIn("colab-1", json.dumps(dk_res or {}, ensure_ascii=False))
        self.assertNotIn("Google Drive", json.dumps(dk_res or {}, ensure_ascii=False))
        ps_dk = DK.project_storage("proj-a", {"disk": dk_res, "hosts": ehs_chk})
        self.assertNotIn("colab-1", json.dumps(ps_dk or {}, ensure_ascii=False))
        self.assertNotIn("Google Drive", json.dumps(ps_dk or {}, ensure_ascii=False))

        # 验证 waits.JobWatch 对已离线临时主机上结转失败的任务不因 stale 卡住，且提示 artifact_dir 不提示 .failed
        res_lost = W.job_state(snap2, "colab_lost", [])
        self.assertEqual(res_lost["st"], "failed")
        self.assertIn("/content/drive/MyDrive/labmon/proj-a/runs/colab_lost", res_lost["text"])
        self.assertNotIn(".failed", res_lost["text"])
        jw = W.JobWatch(cfg, PJ.out_dir("proj-a"), ["colab_lost"])
        jw.t0 = t0 + 100
        chk = None
        for step in range(W.JOB_CONFIRM):
            with mock.patch.object(C.time, "time", return_value=t0 + 121 + step), mock.patch.object(EP.time, "time", return_value=t0 + 121 + step):
                C.collect(cfg)
            chk = jw.check()
        self.assertTrue(chk[("proj-a", "colab_lost")]["final"])
        self.assertEqual(chk[("proj-a", "colab_lost")]["st"], "failed")

        # 验证 api.status 与 api.disk 输出临时主机独立分区
        with mock.patch.object(EP.time, "time", return_value=t0 + 120):
            st_out = API.status("proj-a", now=t0 + 120)["out"]
            dk_out = API.disk("proj-a", snap2)["out"]
        self.assertIn("[临时]", st_out)
        self.assertIn("Google Drive 剩 0.5/15.0 GiB [余量低]", st_out)
        self.assertIn("产物：/content/drive/MyDrive/labmon/proj-a/runs/colab_s1", st_out)
        self.assertIn("临时主机存储（云盘与实例本地盘，不计入实验室共享盘）", dk_out)
        self.assertIn("Google Drive", dk_out)

        # 验证归档与删除闸门：有在线临时主机时不可归档、有在线 running 任务时不可删除
        with mock.patch.object(EP.time, "time", return_value=t0 + 120):
            self.assertIsNotNone(PJ.archive_block("proj-a", snap2, None))
            with self.assertRaises(Exception) as cm:
                O.check_project_idle("proj-a", {}, cfg, snap2, {})
            self.assertIn("临时主机", str(cm.exception))

        # 普通用户隔离：bob 看不到 proj-a 的临时主机，amy（proj-a 主人）能看到
        FX.make_token("bob", role="user", scopes=("project",))
        FX.make_token("amy", role="user", scopes=("project",))
        ehs = EP.overview_hosts([{"id": "proj-a"}, {"id": "proj-b"}], {}, {}, t=t0 + 120)[0]
        ov_snap = {"hosts": ehs, "projects": [{"id": "proj-a", "owner": "amy"}, {"id": "proj-b", "owner": "bob"}]}
        bob_ident = U.Ident("bob", "user", frozenset({"read", "project"}), "token", "k")
        bob_acc = U.access(bob_ident, ov_snap)
        self.assertNotIn("colab-1", bob_acc.hosts)
        amy_ident = U.Ident("amy", "user", frozenset({"read", "project"}), "token", "k")
        PJ.set_owner("proj-a", "amy", "boss")
        amy_acc = U.access(amy_ident, ov_snap)
        self.assertIn("colab-1", amy_acc.hosts)

        # 优雅退出全部在线临时主机后，归档、删除放行且 delete 清理离线状态文件
        for hid, iid in (("colab-1", "i1"), ("colab-2", "i2")):
            EP.push(_sample_payload(host_id=hid, instance_id=iid, closing=True, jobs=[]), who="boss", t=t0 + 130)
        with mock.patch.object(EP.time, "time", return_value=t0 + 130):
            self.assertIsNone(O.check_project_idle("proj-a", {}, cfg, snap2, {}))
        EP.remove_project("proj-a")
        self.assertFalse(EP._file("colab-1").exists())
        self.assertFalse(EP._file("colab-2").exists())
        self.assertFalse(EP._file("colab-3").exists())

    def test_multi_task_queued_get_times_for_timeline(self):
        """#674 真实链路 push → collect：同一实例同时跑几条，排队的接在最早结束的那条后面按估时依次排（时间线画得出、全部完成有值）；
        在跑的推演不出结束（准备阶段）时排队的不排。"""
        t0 = time.time() - 100.0
        jobs = [{"id": f"cj{i}", "status": "running", "gpus": [0], "start_ts": t0 - 600 * (i + 1), "est_min": 60.0, "progress": [10 * (i + 1), 100]}
                for i in range(3)]
        jobs += [{"id": "cj_q1", "status": "queued", "est_min": 30.0}, {"id": "cj_q2", "status": "queued", "est_min": 20.0},
                 {"id": "cj_q3", "status": "queued"}]
        EP.push(_sample_payload(host_id="colab-m", instance_id="im", client_t=t0, jobs=jobs), who="boss", t=t0)
        PJ.set_compute("proj-a", [], "boss")
        cfg = PJ.load_cfg("proj-a")
        with mock.patch.object(C.time, "time", return_value=t0), mock.patch.object(EP.time, "time", return_value=t0):
            snap = C.collect(cfg)
        by = {j["id"]: j for j in snap["jobs"] if j["lane"] == "ephemeral:colab-m"}
        first = min(by[f"cj{i}"]["eta_ts"] for i in range(3))
        self.assertAlmostEqual(by["cj_q1"]["plan_start_ts"], first, delta=1)
        self.assertAlmostEqual(by["cj_q1"]["eta_ts"], first + 30 * 60, delta=1)
        self.assertAlmostEqual(by["cj_q2"]["plan_start_ts"], by["cj_q1"]["eta_ts"], delta=1)
        self.assertAlmostEqual(by["cj_q2"]["eta_ts"], by["cj_q1"]["eta_ts"] + 20 * 60, delta=1)
        self.assertIsNone(by["cj_q3"].get("plan_start_ts"), "没估时的排队任务不排")
        self.assertIsNone(next(x for x in snap["lanes"] if x["id"] == "ephemeral:colab-m")["eta_ts"], "有一条排不出时整条车道的完成按未知算")
        # 都有估时时整条车道与项目的全部完成有值
        jobs2 = [dict(j, est_min=j.get("est_min") or 10.0) for j in jobs]
        EP.push(_sample_payload(host_id="colab-m", instance_id="im", client_t=t0 + 30, jobs=jobs2), who="boss", t=t0 + 30)
        with mock.patch.object(C.time, "time", return_value=t0 + 30), mock.patch.object(EP.time, "time", return_value=t0 + 30):
            snap = C.collect(cfg)
        ln = next(x for x in snap["lanes"] if x["id"] == "ephemeral:colab-m")
        q3 = next(j for j in snap["jobs"] if j["id"] == "cj_q3")
        self.assertAlmostEqual(ln["eta_ts"], q3["eta_ts"], delta=1)
        self.assertAlmostEqual(snap["all_done_ts"], q3["eta_ts"], delta=1)
        # 准备阶段：在跑的不推演结束，排队的也不排
        p = _sample_payload(host_id="colab-m", instance_id="im", client_t=t0 + 60, jobs=jobs2)
        p["phase"] = "staging"
        EP.push(p, who="boss", t=t0 + 60)
        with mock.patch.object(C.time, "time", return_value=t0 + 60), mock.patch.object(EP.time, "time", return_value=t0 + 60):
            snap = C.collect(cfg)
        self.assertTrue(all(j.get("plan_start_ts") is None for j in snap["jobs"] if j["status"] == "queued"))
        # 在跑的没估时也没进度（eta_source 为「无估时」，eta_ts 只是占位的现在）：排队的同样不排，全部完成按未知算
        jobs3 = [{"id": "cj_noest", "status": "running", "gpus": [0], "start_ts": t0 - 600}, {"id": "cj_q", "status": "queued", "est_min": 30.0}]
        EP.push(_sample_payload(host_id="colab-n", instance_id="in", client_t=t0 + 90, jobs=jobs3), who="boss", t=t0 + 90)
        with mock.patch.object(C.time, "time", return_value=t0 + 90), mock.patch.object(EP.time, "time", return_value=t0 + 90):
            snap = C.collect(cfg)
        q = next(j for j in snap["jobs"] if j["id"] == "cj_q")
        self.assertIsNone(q.get("plan_start_ts"), "前序在跑的结束未知时排队任务不该按现在开始排")
        self.assertIsNone(q.get("eta_ts"))

    def test_codex_review_regressions(self):
        """覆盖 PR #220 审查发现的 5 项服务端/采集边界（大小写冲突、重连修正 usage、终态重试幂等、乱序非 closing 忽略、离网保留临时日志告警）。"""
        t0 = time.time() - 600.0
        # 1) 大小写不敏感标识冲突：与 hosts.toml 重名（SRV-A）或与另一项目在线主机（Colab-A vs colab-a）均拒绝且不覆盖
        with self.assertRaises(EP.EphemeralError) as cm:
            EP.push(_sample_payload(host_id="SRV-A"), who="boss", t=t0)
        self.assertEqual(cm.exception.code, 409)
        EP.push(_sample_payload(host_id="Colab-A", instance_id="ia", project="proj-a", client_t=t0), who="boss", t=t0)
        with self.assertRaises(EP.EphemeralError) as cm:
            EP.push(_sample_payload(host_id="colab-a", instance_id="ib", project="proj-b", client_t=t0), who="bob", who_role="user", t=t0)
        self.assertEqual(cm.exception.code, 409)
        self.assertEqual(ST.load_json(EP._file("Colab-A"), {})["project"], "proj-a")

        # 2) TTL 超时写入 failed usage 后，同一 instance_id 重连并最终 done → usage 应被修正为唯一 done 行
        b_run = _sample_payload(host_id="colab-rec", instance_id="inst-r", ttl_s=180, client_t=t0)
        b_run["jobs"][0]["start_ts"] = t0 - 100.0
        EP.push(b_run, who="boss", t=t0)
        EP.tick(t=t0 + 200.0)
        u_after_timeout = _usage_rows("colab-rec")
        self.assertEqual(len(u_after_timeout), 1)
        self.assertEqual(u_after_timeout[0]["st"], "failed")
        # 重连继续运行：应撤销超时误记的 failed 行
        b_cont = _sample_payload(host_id="colab-rec", instance_id="inst-r", ttl_s=180, client_t=t0 + 210.0)
        b_cont["jobs"][0]["start_ts"] = t0 - 100.0
        EP.push(b_cont, who="boss", t=t0 + 210.0)
        self.assertEqual(_usage_rows("colab-rec"), [])
        # 最终成功完成：写入唯一 done 行
        b_done = _sample_payload(host_id="colab-rec", instance_id="inst-r", ttl_s=180, client_t=t0 + 250.0, closing=True)
        b_done["jobs"][0].update(status="done", start_ts=t0 - 100.0, end_ts=t0 + 250.0, rc=0)
        EP.push(b_done, who="boss", t=t0 + 250.0)
        u_final = _usage_rows("colab-rec")
        self.assertEqual(len(u_final), 1)
        self.assertEqual(u_final[0]["st"], "done")

        # 3) 终态 closing 重试（相同 payload 晚 2 秒重发）应保持时间戳稳定、不产生重复 usage 行
        EP.push(b_done, who="boss", t=t0 + 252.0)
        u_retry = _usage_rows("colab-rec")
        self.assertEqual(len(u_retry), 1)
        self.assertEqual(u_retry[0]["s"], u_final[0]["s"])
        self.assertEqual(u_retry[0]["t"], u_final[0]["t"])

        # 4) 已 closing=True 关闭的同实例收到乱序迟到的非 closing 心跳，不应被翻活为 online
        EP.push(b_cont, who="boss", t=t0 + 255.0)
        self.assertEqual(ST.load_json(EP._file("colab-rec"), {})["state"], "down")

        # 5) 离开实验室内网（lan["ok"]=False）时，仍保留在线临时主机的 log_silent 告警
        PJ.put_config("proj-off", 'id = "proj-off"\ntitle = "离网测试"\n[alerts]\nlog_silent_min = 1\n', {}, None, owner="boss")
        b_sil = _sample_payload(host_id="colab-sil", instance_id="is", project="proj-off", client_t=t0 + 300.0)
        b_sil["jobs"][0]["start_ts"] = t0 + 100.0
        b_sil["jobs"][0]["log_mtime"] = t0 + 120.0
        EP.push(b_sil, who="boss", t=t0 + 300.0)
        cfg_off = PJ.load_cfg("proj-off")
        with mock.patch.object(C.time, "time", return_value=t0 + 300.0), \
                mock.patch.object(EP.time, "time", return_value=t0 + 300.0), \
                mock.patch.object(C.L, "gather", return_value=({"ok": False, "since": t0, "checked": t0 + 300.0}, {"srv-a": (None, "本机不在内网")})):
            snap_off = C.collect(cfg_off)
        self.assertTrue(any(a["key"].startswith("log_silent:colab_s1") for a in snap_off["alerts"]), snap_off["alerts"])


class EphemeralServerApiTest(unittest.TestCase):
    """通过真实 HTTP 看板服务验证 POST /api/ephemeral/push 与 GET /api/client/ephemeral.py 的鉴权与限制。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hosts_file = Path(self.tmp.name) / "hosts.toml"
        self.hosts_file.write_text("")
        env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(Path(self.tmp.name) / "state"),
            "LABMON_HOSTS": str(self.hosts_file),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
            "LABMON_LAN": "off",
        })
        env.start()
        self.addCleanup(env.stop)
        self.srv = FX.board(self, scopes=("project",), name="boss", role="admin")
        self.base = f"http://127.0.0.1:{self.srv.server_port}"
        self.boss_tok = os.environ["LABMON_TOKEN"]
        # 再建一个普通用户 amy（有 proj-a）和只读令牌
        self.amy_tok = FX.make_token("amy", role="user", scopes=("project",))
        self.read_tok = FX.make_token("reader", role="user", scopes=("read",))
        _reg_project("proj-a", "amy", "Amy 项目")
        _reg_project("proj-b", "boss", "Boss 项目")
        self.srv.sync()

    def _req(self, path: str, body: dict | bytes | None = None, token: str | None = None, method: str = "POST"):
        headers = {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        data = None
        if method == "POST":
            headers["Content-Type"] = "application/json"
            data = body if isinstance(body, (bytes, bytearray)) else json.dumps(body or {}).encode("utf-8")
        req = urlreq.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urlreq.urlopen(req, timeout=5) as r:
                return r.status, r.read()
        except urlerr.HTTPError as e:
            return e.code, e.read()

    def test_auth_size_standby_and_client_download(self):
        body = _sample_payload(project="proj-a")
        # 未登录 401
        code, _ = self._req("/api/ephemeral/push", body, token=None)
        self.assertEqual(code, 401)
        # read 令牌 403
        code, _ = self._req("/api/ephemeral/push", body, token=self.read_tok)
        self.assertEqual(code, 403)
        # 普通用户 amy 向他人项目 proj-b 上报 403
        code, _ = self._req("/api/ephemeral/push", _sample_payload(project="proj-b"), token=self.amy_tok)
        self.assertEqual(code, 403)
        # 普通用户 amy 向自己项目 proj-a 上报 200
        code, raw = self._req("/api/ephemeral/push", body, token=self.amy_tok)
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(raw)["ok"])
        # 超过 128 KiB 拒绝 413
        big = b'{"pad":"' + b"x" * (130 * 1024) + b'"}'
        code, _ = self._req("/api/ephemeral/push", big, token=self.amy_tok)
        self.assertEqual(code, 413)
        # 备用看板拒绝 409 standby
        with mock.patch.object(LS, "primary", return_value=False), mock.patch.object(LS, "text", return_value="备用"):
            code, raw = self._req("/api/ephemeral/push", _sample_payload(host_id="colab-sb", project="proj-a"), token=self.amy_tok)
            self.assertEqual(code, 409)
            self.assertTrue(json.loads(raw).get("standby"))
        # GET /api/client/ephemeral.py：无令牌 401，read 令牌 200 返回客户端源码（自动内嵌同源 worker/pure.py，单文件可直接跑 batch --jobs）
        code, _ = self._req("/api/client/ephemeral.py", method="GET", token=None)
        self.assertEqual(code, 401)
        code, raw = self._req("/api/client/ephemeral.py", method="GET", token=self.read_tok)
        self.assertEqual(code, 200)
        self.assertIn(b"def track(", raw)
        with tempfile.TemporaryDirectory() as dl_dir:
            dl_py = Path(dl_dir) / "labmon_ephemeral.py"
            dl_py.write_bytes(raw)
            jf = Path(dl_dir) / "jobs.txt"
            jf.write_text("# labmon: par=2\ns0 | echo ok  # est_min=10\n", encoding="utf-8")
            check_code = (
                f"import sys; sys.path.insert(0, {dl_dir!r}); "
                "import labmon_ephemeral as LE; "
                f"tasks, par = LE.parse_batch_jobs({str(jf)!r}); "
                "assert 'labmon' not in sys.modules; "
                "assert par == 2 and len(tasks) == 1 and tasks[0]['id'] == 's0' and tasks[0]['est_min'] == 10.0"
            )
            r_dl = subprocess.run([sys.executable, "-I", "-c", check_code], capture_output=True, text=True)
            self.assertEqual(r_dl.returncode, 0, r_dl.stderr)

    def test_colab_http_api_auth_isolation_and_standby(self):
        """#281：GET/POST /api/ephemeral/colab 与 /api/me 用户隔离、只读拒写、8 KiB 上限与备用拒写。"""
        # 未登录 401
        code, _ = self._req("/api/ephemeral/colab", {"balance": 10.0}, token=None)
        self.assertEqual(code, 401)
        # read 令牌 403
        code, _ = self._req("/api/ephemeral/colab", {"balance": 10.0}, token=self.read_tok)
        self.assertEqual(code, 403)
        # 超 8 KiB 回 413
        code, _ = self._req("/api/ephemeral/colab", {"pad": "x" * 9000}, token=self.amy_tok)
        self.assertEqual(code, 413)
        # amy 上报余额与到期日（无需手动开关）
        code, raw = self._req(
            "/api/ephemeral/colab",
            {"balance": 42.5, "rate": 1.5, "active": 1, "expire_at": "2026-12-20"},
            token=self.amy_tok,
        )
        self.assertEqual(code, 200)
        self.assertEqual(json.loads(raw)["colab"]["balance"], 42.5)
        self.assertNotIn("enabled", json.loads(raw)["colab"])
        # GET /api/ephemeral/colab 与 /api/me 按用户严格隔离（管理员也看不到 amy 的个人 Colab 额度）
        code, raw_a = self._req("/api/ephemeral/colab", method="GET", token=self.amy_tok)
        self.assertEqual((code, json.loads(raw_a)["balance"]), (200, 42.5))
        code, raw_adm = self._req("/api/ephemeral/colab", method="GET", token=self.boss_tok)
        self.assertEqual((code, json.loads(raw_adm)["balance"]), (200, None))
        code, raw_me = self._req("/api/me", method="GET", token=self.boss_tok)
        self.assertEqual((code, json.loads(raw_me)["colab"]["balance"]), (200, None))
        # 备用看板拒绝写入
        with mock.patch.object(LS, "primary", return_value=False), mock.patch.object(LS, "text", return_value="备用"):
            code, raw_sb = self._req("/api/ephemeral/colab", {"balance": 10.0}, token=self.amy_tok)
            self.assertEqual(code, 409)
            self.assertTrue(json.loads(raw_sb).get("standby"))

    def test_colab_sync_auto_backfills_single_online_cu_rate(self):
        """#384：labmon colab sync（active==1 且 rate>0）自动回填本人唯一在线且无 cu_rate 的临时主机。"""
        bob_tok = FX.make_token("bob", role="user", scopes=("project",))
        _reg_project("proj-bob", "bob", "Bob 项目")
        self.srv.sync()

        # 1. amy 启动 1 台无 cu_rate 的在线实例
        code, _ = self._req(
            "/api/ephemeral/push",
            _sample_payload(host_id="colab-a1", instance_id="inst-a1", project="proj-a"),
            token=self.amy_tok,
        )
        self.assertEqual(code, 200)
        self.assertIsNone(ST.load_json(EP._file("colab-a1"), {}).get("cu_rate"))

        # 2. 跨用户（普通用户 bob 与管理员 boss）同步 active=1 & rate>0，绝不回填 amy 的实例
        code, _ = self._req("/api/ephemeral/colab", {"balance": 40.0, "rate": 9.9, "active": 1}, token=bob_tok)
        self.assertEqual(code, 200)
        code, _ = self._req("/api/ephemeral/colab", {"balance": 90.0, "rate": 11.77, "active": 1}, token=self.boss_tok)
        self.assertEqual(code, 200)
        self.assertIsNone(ST.load_json(EP._file("colab-a1"), {}).get("cu_rate"))

        # 3. active != 1 或 rate == 0 不回填
        code, _ = self._req("/api/ephemeral/colab", {"balance": 80.0, "rate": 1.96, "active": 2}, token=self.amy_tok)
        self.assertEqual(code, 200)
        self.assertIsNone(ST.load_json(EP._file("colab-a1"), {}).get("cu_rate"))
        code, _ = self._req("/api/ephemeral/colab", {"balance": 80.0, "rate": 0.0, "active": 1}, token=self.amy_tok)
        self.assertEqual(code, 200)
        self.assertIsNone(ST.load_json(EP._file("colab-a1"), {}).get("cu_rate"))

        # 4. amy 同步 active==1 且 rate>0：自动回填 colab-a1 的 cu_rate
        code, _ = self._req("/api/ephemeral/colab", {"balance": 79.5, "rate": 1.96, "active": 1}, token=self.amy_tok)
        self.assertEqual(code, 200)
        self.assertEqual(ST.load_json(EP._file("colab-a1"), {}).get("cu_rate"), 1.96)

        # 5. 已有 cu_rate 绝不覆盖（包括回填后再次同步，以及显式 --cu-rate 上报）
        code, _ = self._req("/api/ephemeral/colab", {"balance": 78.0, "rate": 3.45, "active": 1}, token=self.amy_tok)
        self.assertEqual(code, 200)
        self.assertEqual(ST.load_json(EP._file("colab-a1"), {}).get("cu_rate"), 1.96)

        # 6. 多台在线不误填：amy 再起一台无 cu_rate 的 colab-a2（此时共 2 台在线）
        code, _ = self._req(
            "/api/ephemeral/push",
            _sample_payload(host_id="colab-a2", instance_id="inst-a2", project="proj-a"),
            token=self.amy_tok,
        )
        self.assertEqual(code, 200)
        code, _ = self._req("/api/ephemeral/colab", {"balance": 75.0, "rate": 4.2, "active": 1}, token=self.amy_tok)
        self.assertEqual(code, 200)
        self.assertIsNone(ST.load_json(EP._file("colab-a2"), {}).get("cu_rate"))

        # 7. 释放 colab-a1 后仅剩 colab-a2 在线：仅修改 expire_at（未携带 rate/active）不借旧摘要回填
        rel = _sample_payload(host_id="colab-a1", instance_id="inst-a1", project="proj-a", closing=True, jobs=[])
        code, _ = self._req("/api/ephemeral/push", rel, token=self.amy_tok)
        self.assertEqual(code, 200)
        code, _ = self._req("/api/ephemeral/colab", {"expire_at": "2026-12-31"}, token=self.amy_tok)
        self.assertEqual(code, 200)
        self.assertIsNone(ST.load_json(EP._file("colab-a2"), {}).get("cu_rate"))

        # 再次同步带 active=1 & rate=2.15：旧机已释放不计入在线，回填唯一在线的 colab-a2
        code, _ = self._req("/api/ephemeral/colab", {"balance": 74.0, "rate": 2.15, "active": 1}, token=self.amy_tok)
        self.assertEqual(code, 200)
        self.assertEqual(ST.load_json(EP._file("colab-a2"), {}).get("cu_rate"), 2.15)

        # 8. 管理员 boss 在自己项目 proj-b 启动 1 台在线实例：即使 amy 有在线实例，boss 同步只计自己项目并正确回填
        code, _ = self._req(
            "/api/ephemeral/push",
            _sample_payload(host_id="colab-b1", instance_id="inst-b1", project="proj-b"),
            token=self.boss_tok,
        )
        self.assertEqual(code, 200)
        code, _ = self._req("/api/ephemeral/colab", {"balance": 88.0, "rate": 11.77, "active": 1}, token=self.boss_tok)
        self.assertEqual(code, 200)
        self.assertEqual(ST.load_json(EP._file("colab-b1"), {}).get("cu_rate"), 11.77)
        self.assertEqual(ST.load_json(EP._file("colab-a2"), {}).get("cu_rate"), 2.15)

        # 9. 已显式传 cu_rate 的单台在线实例不被覆盖
        p_exp = _sample_payload(host_id="colab-bob1", instance_id="inst-bob1", project="proj-bob")
        p_exp["cu_rate"] = 5.5
        code, _ = self._req("/api/ephemeral/push", p_exp, token=bob_tok)
        self.assertEqual(code, 200)
        code, _ = self._req("/api/ephemeral/colab", {"balance": 35.0, "rate": 2.0, "active": 1}, token=bob_tok)
        self.assertEqual(code, 200)
        self.assertEqual(ST.load_json(EP._file("colab-bob1"), {}).get("cu_rate"), 5.5)


class EphemeralClientTest(unittest.TestCase):
    """零依赖客户端 labmon_ephemeral.py 单元测试（挂载防呆、statvfs、run 包装与 track()）。"""

    def test_check_drive_mount_and_collect_storage(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "MyDrive")
            # 目录不存在报错
            with self.assertRaises(RuntimeError):
                LE.check_drive_mount(p)
            os.makedirs(p)
            # 未挂载（同级目录且非独立挂载点）报错
            with mock.patch.object(os.path, "ismount", return_value=False):
                with self.assertRaises(RuntimeError) as cm:
                    LE.check_drive_mount(p)
                self.assertIn("未检测到挂载点", str(cm.exception))
            # 是挂载点且与 / 不同文件系统时通过
            st_drive = mock.Mock(st_dev=200)
            st_local = mock.Mock(st_dev=100)
            with mock.patch.object(os.path, "ismount", return_value=True), \
                    mock.patch.object(os, "stat", side_effect=lambda x: st_drive if x == p else st_local):
                LE.check_drive_mount(p)

            # collect_storage 仅调用 os.statvfs，上限 4 项
            fake_vfs = mock.Mock(f_frsize=4096, f_blocks=10 * 1024 * 256, f_bavail=4 * 1024 * 256)
            sub_dirs = []
            for i in range(5):
                sd = os.path.join(d, f"loc{i}")
                os.makedirs(sd)
                sub_dirs.append(sd)
            with mock.patch.object(os, "statvfs", return_value=fake_vfs) as mv:
                items = LE.collect_storage(drive_root=p, extra_local=sub_dirs)
                self.assertEqual(len(items), 4)
                self.assertEqual(items[0]["kind"], "cloud")
                self.assertAlmostEqual(items[0]["total_gb"], 10.0, places=1)
                self.assertAlmostEqual(items[0]["avail_gb"], 4.0, places=1)
                self.assertGreaterEqual(mv.call_count, 1)

    def test_track_context_manager_ok_and_error(self):
        sent: list[dict] = []

        def fake_post(url, token, body, timeout=15.0):
            sent.append(json.loads(json.dumps(body)))
            return 200, {"ok": True, "warnings": []}

        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            with LE.track(
                project="proj-a", host_id="colab-nb", job="nb_s1",
                url="http://127.0.0.1:9", token="lm_test",
                artifact_dir="/drv/runs/nb_s1", interval=999, poster=fake_post,
            ) as run:
                run.progress(5, 10, line="loss=0.1")
            self.assertGreaterEqual(len(sent), 2)
            self.assertEqual(sent[0]["jobs"][0]["status"], "running")
            self.assertEqual(sent[-1]["jobs"][0]["status"], "done")
            self.assertTrue(sent[-1]["closing"])
            self.assertEqual(sent[-1]["jobs"][0]["artifact_dir"], "/drv/runs/nb_s1")

            sent.clear()
            with self.assertRaises(ValueError):
                with LE.track(project="proj-a", host_id="colab-nb", job="nb_s2",
                              url="http://127.0.0.1:9", token="lm_test", interval=999, poster=fake_post):
                    raise ValueError("boom")
            self.assertEqual(sent[-1]["jobs"][0]["status"], "failed")
            self.assertEqual(sent[-1]["jobs"][0]["rc"], 1)

    def test_run_command_wrapped_progress_and_sigterm(self):
        sent: list[dict] = []

        def fake_post(url, token, body, timeout=15.0):
            sent.append(json.loads(json.dumps(body)))
            return 200, {"ok": True, "warnings": []}

        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            tr = LE.EphemeralTracker(
                url="http://127.0.0.1:9", token="lm_test", project="proj-a",
                host_id="colab-cli", job="cli_s1", interval=999,
                artifact_dir="/drv/runs/cli_s1", poster=fake_post,
            )
            rc = LE.run_command_wrapped(
                [sys.executable, "-c", "print('PROGRESS 4/8', flush=True); print('done', flush=True)"],
                tr,
            )
            self.assertEqual(rc, 0)
            self.assertEqual(sent[-1]["jobs"][0]["status"], "done")
            self.assertEqual(sent[-1]["jobs"][0]["progress"], [4, 8])
            self.assertTrue(sent[-1]["closing"])

            # 1) 忽略 SIGTERM 且不关闭 stdout 的子进程：必须在 grace_s 到期时强杀退出并上报终态
            sent.clear()
            tr2 = LE.EphemeralTracker(
                url="http://127.0.0.1:9", token="lm_test", project="proj-a",
                host_id="colab-sig", job="sig_s1", interval=999, poster=fake_post,
            )
            t_start = time.monotonic()

            def _send_term():
                time.sleep(0.15)
                os.kill(os.getpid(), signal.SIGTERM)

            th = threading.Thread(target=_send_term, daemon=True)
            th.start()
            rc2 = LE.run_command_wrapped(
                [sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); print('ready', flush=True); time.sleep(30)"],
                tr2,
                grace_s=0.15,
            )
            elapsed = time.monotonic() - t_start
            self.assertLess(elapsed, 3.0, f"忽略 SIGTERM 的子进程未在宽限期被强杀：elapsed={elapsed:.2f}s")
            self.assertNotEqual(rc2, 0)
            self.assertTrue(sent[-1]["closing"])
            self.assertEqual(sent[-1]["jobs"][0]["status"], "failed")

    def test_finish_waits_for_inflight_heartbeat(self):
        """在途普通心跳尚未返回时调用 finish()，必须等其结束后再发送 closing=True，绝不并发乱序。"""
        order: list[tuple[bool, str]] = []
        entered = threading.Event()
        release = threading.Event()

        def slow_post(url, token, body, timeout=15.0):
            closing = bool(body.get("closing"))
            if not closing and len(order) == 1:
                entered.set()
                release.wait(timeout=2.0)
            order.append((closing, body["jobs"][0]["status"]))
            return 200, {"ok": True, "warnings": []}

        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            tr = LE.EphemeralTracker(
                url="http://127.0.0.1:9", token="lm_test", project="proj-a",
                host_id="colab-ser", job="ser_s1", interval=5.0, poster=slow_post,
            )
            tr.interval = 0.05
            tr.start()
            self.assertTrue(entered.wait(timeout=2.0), "后台普通心跳未进入在途状态")
            fin_done = threading.Event()

            def _do_finish():
                tr.finish(ok=True, rc=0)
                fin_done.set()

            ft = threading.Thread(target=_do_finish)
            ft.start()
            time.sleep(0.1)
            self.assertFalse(fin_done.is_set(), "在途普通心跳未返回前 finish() 不应抢发 closing=True")
            release.set()
            ft.join(timeout=2.0)
            self.assertTrue(fin_done.is_set())
            self.assertEqual(order[-1], (True, "done"))
            self.assertEqual(order[-2], (False, "running"))

    def test_ca_unassign_and_tpu_cpu_detection(self):
        """#281：--ca/LABMON_CA、--unassign 终态释放、TPU/CPU 规格识别与 started_at/accel/cu_rate 上报。"""
        with tempfile.TemporaryDirectory() as td:
            ca_file = Path(td) / "ca.pem"
            ca_file.write_text("dummy-ca")
            self.assertEqual(LE.resolve_ca(str(ca_file)), str(ca_file))
            with mock.patch.dict(os.environ, {"LABMON_CA": str(ca_file)}):
                self.assertEqual(LE.resolve_ca(None), str(ca_file))
            with self.assertRaises(RuntimeError):
                LE.resolve_ca(str(Path(td) / "missing.pem"))

            # post_push 带 ca 时创建带 cafile 的 SSL 上下文
            with mock.patch.object(LE.ssl, "create_default_context", return_value="CTX") as mk_ctx, \
                    mock.patch.object(LE.urllib.request, "urlopen") as uopen:
                resp = mock.MagicMock()
                resp.status = 200
                resp.read.return_value = b'{"ok": true}'
                uopen.return_value.__enter__.return_value = resp
                code, body = LE.post_push("https://board.example", "tok", {"a": 1}, ca=str(ca_file))
                self.assertEqual(code, 200)
                mk_ctx.assert_called_once_with(cafile=str(ca_file))
                self.assertEqual(uopen.call_args.kwargs.get("context"), "CTX")

        # TPU 与纯 CPU 规格识别
        self.assertEqual(LE.detect_accel([{"name": "NVIDIA A100-SXM4-40GB"}]), "A100")
        self.assertEqual(LE.detect_accel([{"name": "Tesla T4"}]), "T4")
        self.assertEqual(LE.detect_accel([], env={"TPU_ACCELERATOR_TYPE": "v6e-1"}), "TPU v6e-1")
        self.assertEqual(LE.detect_accel([], env={"COLAB_TPU_ADDR": "10.0.0.2:8470"}), "TPU")
        self.assertEqual(LE.detect_accel([], env={}), "CPU")
        hid_tpu = LE.default_host_id([], accel="TPU v6e-1")
        self.assertTrue(hid_tpu.startswith("colab-tpu-v6e-1-"))
        self.assertIn("TPU v6e-1", LE.default_label(hid_tpu, [], accel="TPU v6e-1"))
        hid_cpu = LE.default_host_id([], accel="CPU")
        self.assertTrue(hid_cpu.startswith("colab-cpu-"))

        # --unassign 在 finish() 发送终态心跳之后才调用 unassign_runtime()
        seq: list[str] = []

        def fake_post(url, token, body, timeout=15.0, ca=None):
            seq.append("push:" + ("close" if body.get("closing") else "open"))
            return 200, {"ok": True, "warnings": []}

        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: seq.append("unassign") or True):
            tr = LE.EphemeralTracker(
                url="http://127.0.0.1:9", token="lm_test", project="proj-a",
                job="tpu_job", interval=60.0, unassign=True,
                started_at=1700000000.0, accel="TPU v6e-1", cu_rate=2.4, poster=fake_post,
            )
            payload = tr.build_payload()
            self.assertEqual(payload["started_at"], 1700000000.0)
            self.assertEqual(payload["accel"], "TPU v6e-1")
            self.assertEqual(payload["cu_rate"], 2.4)
            tr.start()
            tr.finish(ok=True, rc=0)
            self.assertEqual(seq, ["push:open", "push:close", "unassign"])

    def test_unassign_delay_normal_failed_stop_cancel_and_validation(self):
        """#394：--unassign-delay 延迟释放、closing 先发、失败退出走宽限期、远程 stop 跳过延迟、中断取消与负数校验。"""
        # 1) 参数校验：API 与 CLI 均拒绝负数、NaN 与 inf
        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            for bad in (-1, -0.01, float("nan"), float("inf")):
                with self.assertRaises(ValueError):
                    LE.EphemeralTracker(
                        url="http://127.0.0.1:9", token="lm_test", project="proj-a",
                        job="bad_delay", unassign_delay=bad,
                    )
        err_buf = io.StringIO()
        with mock.patch("sys.stderr", err_buf):
            with self.assertRaises(SystemExit) as cm:
                LE.main([
                    "run", "--url", "http://127.0.0.1:9", "--token", "lm_test",
                    "--project", "proj-a", "--job", "cli_bad",
                    "--unassign-delay", "-5", "--", sys.executable, "-c", "print('x')",
                ])
        self.assertEqual(cm.exception.code, 2)

        # 2) 正常完成：仅传 unassign_delay>0 隐含启用自动释放，先发 closing=True（含秒数），等待宽限期后再 unassign
        events: list[tuple[str, float]] = []
        closed_bodies: list[dict] = []

        def fake_post(url, token, body, timeout=15.0, ca=None):
            if body.get("closing"):
                closed_bodies.append(json.loads(json.dumps(body)))
                events.append(("push:close", time.monotonic()))
            else:
                events.append(("push:open", time.monotonic()))
            return 200, {"ok": True, "warnings": []}

        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: events.append(("unassign", time.monotonic())) or True):
            with LE.track(
                project="proj-a", host_id="colab-d1", job="delay_ok",
                url="http://127.0.0.1:9", token="lm_test",
                interval=999, unassign_delay=0.15, poster=fake_post,
            ):
                pass
        self.assertEqual([e[0] for e in events], ["push:open", "push:close", "unassign"])
        self.assertGreaterEqual(events[2][1] - events[1][1], 0.12)
        self.assertTrue(closed_bodies[-1]["closing"])
        self.assertTrue(closed_bodies[-1]["released"])
        self.assertIn("0.15 秒后自动释放", closed_bodies[-1]["release_reason"])

        # 3) 失败退出（rc != 0）：同样先发 closing=True 并走宽限期等待，方便拉取失败日志与部分产物
        events.clear()
        closed_bodies.clear()
        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: events.append(("unassign", time.monotonic())) or True):
            tr_fail = LE.EphemeralTracker(
                url="http://127.0.0.1:9", token="lm_test", project="proj-a",
                host_id="colab-d2", job="delay_fail", interval=999,
                unassign_delay=0.15, poster=fake_post,
            )
            rc = LE.run_command_wrapped([sys.executable, "-c", "import sys; sys.exit(3)"], tr_fail)
        self.assertEqual(rc, 3)
        self.assertEqual([e[0] for e in events], ["push:open", "push:close", "unassign"])
        self.assertGreaterEqual(events[2][1] - events[1][1], 0.12)
        self.assertEqual(closed_bodies[-1]["jobs"][0]["status"], "failed")
        self.assertEqual(closed_bodies[-1]["jobs"][0]["rc"], 3)
        self.assertIn("0.15 秒后自动释放", closed_bodies[-1]["release_reason"])

        # 4) 看板远程 stop（stop_requested=True）：跳过宽限延迟立刻 unassign 止损
        events.clear()
        closed_bodies.clear()

        def stop_post(url, token, body, timeout=15.0, ca=None):
            if body.get("closing"):
                closed_bodies.append(json.loads(json.dumps(body)))
                events.append(("push:close", time.monotonic()))
                return 200, {"ok": True, "warnings": []}
            events.append(("push:open", time.monotonic()))
            return 200, {"ok": True, "warnings": [], "action": "stop"}

        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: events.append(("unassign", time.monotonic())) or True):
            tr_stop = LE.EphemeralTracker(
                url="http://127.0.0.1:9", token="lm_test", project="proj-a",
                host_id="colab-d3", job="delay_stop", interval=999,
                unassign_delay=30.0, poster=stop_post,
            )
            t0 = time.monotonic()
            rc_s = LE.run_command_wrapped(
                [sys.executable, "-c", "import time; time.sleep(10)"],
                tr_stop,
                grace_s=0.2,
            )
            elapsed = time.monotonic() - t0
        self.assertNotEqual(rc_s, 0)
        self.assertLess(elapsed, 3.0, f"远程 stop 未跳过 30s 延迟：elapsed={elapsed:.2f}s")
        self.assertEqual([e[0] for e in events], ["push:open", "push:close", "unassign"])
        self.assertLess(events[2][1] - events[1][1], 1.0)
        self.assertEqual(closed_bodies[-1]["release_reason"], "看板远程停止并释放")

        # 5) 宽限期可被中断取消：取消后立即退出且不调用 unassign_runtime()
        events.clear()
        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: events.append(("unassign", time.monotonic())) or True):
            tr_cancel = LE.EphemeralTracker(
                url="http://127.0.0.1:9", token="lm_test", project="proj-a",
                host_id="colab-d4", job="delay_cancel", interval=999,
                unassign_delay=30.0, poster=fake_post,
            )
            tr_cancel.start()
            tm = threading.Timer(0.08, tr_cancel.cancel_unassign_delay)
            tm.start()
            try:
                t0 = time.monotonic()
                tr_cancel.finish(ok=True, rc=0)
                elapsed = time.monotonic() - t0
            finally:
                tm.cancel()
        self.assertLess(elapsed, 2.0)
        self.assertEqual([e[0] for e in events], ["push:open", "push:close"])

        # 6) CLI --unassign-delay 端到端参数透传与整数秒文案格式
        events.clear()
        closed_bodies.clear()
        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "post_push", side_effect=fake_post), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: events.append(("unassign", time.monotonic())) or True):
            rc_cli = LE.main([
                "run", "--url", "http://127.0.0.1:9", "--token", "lm_test",
                "--project", "proj-a", "--host-id", "colab-d5", "--job", "cli_delay",
                "--unassign-delay", "0.1", "--", sys.executable, "-c", "print('ok')",
            ])
        self.assertEqual(rc_cli, 0)
        self.assertEqual([e[0] for e in events], ["push:open", "push:close", "unassign"])
        self.assertGreaterEqual(events[2][1] - events[1][1], 0.08)

    def test_resolve_urls_multi_and_cli_parsing(self):
        """#427：支持逗号分隔、多次 --url 与 LABMON_URL 多入口解析、去重与单 URL 向后兼容。"""
        self.assertEqual(
            LE.resolve_urls("https://edge.example.com/ , https://board.example.com/p/, https://edge.example.com"),
            ["https://edge.example.com", "https://board.example.com/p"],
        )
        self.assertEqual(
            LE.resolve_urls(["https://edge.example.com/", "https://b.example.com,https://c.example.com/"]),
            ["https://edge.example.com", "https://b.example.com", "https://c.example.com"],
        )
        self.assertEqual(LE.resolve_url("https://edge.example.com/,https://b.example.com"), "https://edge.example.com")
        with mock.patch.dict(os.environ, {"LABMON_URL": "https://env1.example.com/, https://env2.example.com"}):
            self.assertEqual(LE.resolve_urls(None), ["https://env1.example.com", "https://env2.example.com"])
            self.assertEqual(LE.resolve_urls([]), ["https://env1.example.com", "https://env2.example.com"])
        with self.assertRaises(RuntimeError):
            LE.resolve_urls("ftp://bad.example.com")
        with mock.patch.dict(os.environ, {"LABMON_URL": ""}, clear=False):
            with mock.patch.object(LE, "_colab_secret", return_value=None):
                with self.assertRaises(RuntimeError):
                    LE.resolve_urls(None)

        # CLI 多次 --url 传入与主备自动切换端到端验证
        seen_urls: list[str] = []

        def failover_post(url, token, body, timeout=15.0, ca=None):
            seen_urls.append(url)
            if url == "https://edge.example.com":
                return 0, {"error": "timed out"}
            return 200, {"ok": True, "warnings": []}

        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "post_push", side_effect=failover_post):
            rc = LE.main([
                "run",
                "--url", "https://edge.example.com/",
                "--url", "https://board.example.com/",
                "--token", "lm_test",
                "--project", "proj-a",
                "--host-id", "colab-multi",
                "--job", "multi_cli",
                "--", sys.executable, "-c", "print('ok')",
            ])
        self.assertEqual(rc, 0)
        # 首跳 edge 失败后切到 board，终态记住健康入口直接打 board
        self.assertEqual(seen_urls, [
            "https://edge.example.com",
            "https://board.example.com",
            "https://board.example.com",
        ])

    def test_multi_url_failover_sticky_and_4xx_no_retry(self):
        """#427：连接失败/5xx 自动切换并记住健康入口、故障再切回；非 429 的 4xx 不盲目切换。"""
        calls: list[str] = []
        status_map: dict[str, tuple[int, dict]] = {
            "https://edge.example.com": (0, {"error": "connection timed out"}),
            "https://main.example.com": (200, {"ok": True, "warnings": []}),
        }

        def fake_post(url, token, body, timeout=8.0):
            calls.append(url)
            return status_map[url]

        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            tr = LE.EphemeralTracker(
                url="https://edge.example.com,https://main.example.com",
                token="lm_test", project="proj-a", host_id="colab-fo", job="fo_1",
                interval=999, poster=fake_post,
            )
            # 1) edge 超时 -> 自动切 main 并记住 main
            code, _ = tr.push_once(closing=False)
            self.assertEqual(code, 200)
            self.assertEqual(tr.url, "https://main.example.com")
            self.assertEqual(calls, ["https://edge.example.com", "https://main.example.com"])

            # 2) 下次心跳优先直连已记住的 main
            calls.clear()
            code, _ = tr.push_once(closing=False)
            self.assertEqual(code, 200)
            self.assertEqual(calls, ["https://main.example.com"])

            # 3) main 报 502 且 edge 恢复 -> 自动切回 edge 并记住 edge
            calls.clear()
            status_map["https://main.example.com"] = (502, {"error": "bad gateway"})
            status_map["https://edge.example.com"] = (200, {"ok": True, "warnings": []})
            code, _ = tr.push_once(closing=False)
            self.assertEqual(code, 200)
            self.assertEqual(tr.url, "https://edge.example.com")
            self.assertEqual(calls, ["https://main.example.com", "https://edge.example.com"])

            # 4) 4xx（401/403/400/404/409/413）立即停止，绝不盲目尝试备选入口
            for err_code in (400, 401, 403, 404, 409, 413):
                calls.clear()
                status_map["https://edge.example.com"] = (err_code, {"error": "rejected"})
                code, _ = tr.push_once(closing=False)
                self.assertEqual(code, err_code)
                self.assertEqual(calls, ["https://edge.example.com"], f"HTTP {err_code} 不应切换备选入口")

    def test_start_nonblocking_on_slow_first_push(self):
        """#427：首跳跨境超时/挂起时 start() 受 start_wait 上限约束，绝不阻塞训练主进程启动。"""
        release = threading.Event()
        started_push = threading.Event()

        def slow_first_post(url, token, body, timeout=8.0):
            started_push.set()
            release.wait(timeout=3.0)
            return 0, {"error": "timed out"}

        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            tr = LE.EphemeralTracker(
                url="https://edge.example.com", token="lm_test", project="proj-a",
                host_id="colab-nb-start", job="nb_start", interval=999,
                start_wait=0.12, poster=slow_first_post,
            )
            t0 = time.monotonic()
            tr.start()
            elapsed = time.monotonic() - t0
            self.assertLess(elapsed, 0.8, f"start() 被慢首跳阻塞过久：elapsed={elapsed:.2f}s")
            self.assertTrue(started_push.wait(timeout=0.5))
            tr._stop.set()
            release.set()
            if tr._thread:
                tr._thread.join(timeout=1.0)

    def test_finish_budget_and_degraded_fast_fallback_for_unassign(self):
        """#427：断网/持续失联下 finish() 按预算快速降级不拖慢 --unassign；正常网络下可靠送达 closing=True。"""
        # 1) 持续失联后快速降级：只做 1 轮快速探测（timeout<=degraded_timeout），立刻调用 unassign_runtime()
        timeouts_seen: list[float] = []
        unassigned: list[float] = []

        def always_timeout(url, token, body, timeout=8.0):
            timeouts_seen.append(timeout)
            time.sleep(0.05)
            return 0, {"error": "timed out"}

        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: unassigned.append(time.monotonic()) or True):
            tr = LE.EphemeralTracker(
                url="https://edge.example.com,https://main.example.com",
                token="lm_test", project="proj-a", host_id="colab-deg", job="deg_1",
                interval=999, unassign=True,
                finish_timeout=4.0, finish_budget=10.0,
                degraded_timeout=0.4, degraded_budget=0.8, degraded_lock_wait=0.3,
                poster=always_timeout,
            )
            # 模拟运行期连续 2 次失败进入持续失联状态
            tr.push_once(closing=False)
            tr.push_once(closing=False)
            timeouts_seen.clear()
            t0 = time.monotonic()
            tr.finish(ok=True, rc=0)
            elapsed = time.monotonic() - t0
        self.assertEqual(len(unassigned), 1)
        self.assertLess(elapsed, 1.0, f"持续失联下 finish() 未快速降级：elapsed={elapsed:.2f}s")
        # 仅 1 轮（最多尝试 2 个入口，不重试第 2 轮），且单次超时受 degraded_timeout 约束
        self.assertLessEqual(len(timeouts_seen), 2)
        self.assertTrue(all(t <= 0.4 + 1e-6 for t in timeouts_seen), timeouts_seen)

        # 2) 后台心跳正卡死在慢网络中：finish() 等锁达到上限后安全降级，立即释放运行时
        hb_entered = threading.Event()
        hb_release = threading.Event()
        unassigned.clear()

        def stuck_hb_post(url, token, body, timeout=8.0):
            if not body.get("closing"):
                hb_entered.set()
                hb_release.wait(timeout=3.0)
                return 0, {"error": "timed out"}
            return 200, {"ok": True, "warnings": []}

        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: unassigned.append(time.monotonic()) or True):
            tr2 = LE.EphemeralTracker(
                url="https://edge.example.com", token="lm_test", project="proj-a",
                host_id="colab-lock", job="lock_1", interval=999, unassign=True,
                start_wait=0.05, finish_lock_wait=0.15, finish_budget=0.5,
                poster=stuck_hb_post,
            )
            tr2.start()
            self.assertTrue(hb_entered.wait(timeout=0.5))
            t0 = time.monotonic()
            tr2.finish(ok=True, rc=0)
            elapsed = time.monotonic() - t0
            hb_release.set()
            if tr2._thread:
                tr2._thread.join(timeout=1.0)
        self.assertEqual(len(unassigned), 1)
        self.assertLess(elapsed, 0.8, f"在途卡死心跳拖慢了 finish()+unassign：elapsed={elapsed:.2f}s")

        # 3) 正常网络下偶发主入口超时：终态自动切备选入口可靠送达 closing=True，随后再 unassign
        seq: list[str] = []

        def closing_failover(url, token, body, timeout=8.0):
            if body.get("closing"):
                if url == "https://edge.example.com":
                    seq.append("close:edge:fail")
                    return 0, {"error": "timed out"}
                seq.append("close:main:ok")
                return 200, {"ok": True, "warnings": []}
            seq.append("open:" + url)
            return 200, {"ok": True, "warnings": []}

        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: seq.append("unassign") or True):
            tr3 = LE.EphemeralTracker(
                url="https://edge.example.com,https://main.example.com",
                token="lm_test", project="proj-a", host_id="colab-ok", job="ok_1",
                interval=999, unassign=True, poster=closing_failover,
            )
            tr3.start()
            tr3.finish(ok=True, rc=0)
        self.assertEqual(seq, ["open:https://edge.example.com", "close:edge:fail", "close:main:ok", "unassign"])

    def test_failover_refreshes_client_t_and_closing_hard_deadline_on_drip_response(self):
        """#427 Codex P2 回归：切换备用入口前刷新 client_t；慢速流式响应下终态仍严格遵守总耗时上限。"""
        # 1) 入口 1 延迟超时后切入口 2：每次切换前都刷新 client_t，避免把等待时间误算成时钟偏差
        ts_by_url: list[tuple[str, float]] = []

        def delayed_failover(url, token, body, timeout=8.0):
            ts_by_url.append((url, float(body["client_t"])))
            if url == "https://edge.example.com":
                time.sleep(0.15)
                return 0, {"error": "timed out"}
            return 200, {"ok": True, "warnings": []}

        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            tr = LE.EphemeralTracker(
                url="https://edge.example.com,https://main.example.com",
                token="lm_test", project="proj-a", host_id="colab-ts", job="ts_1",
                interval=999, poster=delayed_failover,
            )
            code, _ = tr.push_once(closing=False)
        self.assertEqual(code, 200)
        self.assertEqual([u for u, _ in ts_by_url], ["https://edge.example.com", "https://main.example.com"])
        self.assertGreaterEqual(ts_by_url[1][1] - ts_by_url[0][1], 0.1, f"切换备用入口未刷新 client_t：{ts_by_url}")

        # 2) 本地真实 HTTP 服务慢速滴答响应（单次发送间隔 < socket timeout，但总时长远超 finish_budget）
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        stop_drip = threading.Event()

        class _DripHandler(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers.get("Content-Length") or "0")
                if n > 0:
                    self.rfile.read(n)
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                for ch in b'{"ok":true,"warnings":[]}':
                    if stop_drip.is_set():
                        break
                    try:
                        self.wfile.write(bytes([ch]))
                        self.wfile.flush()
                    except OSError:
                        break
                    time.sleep(0.05)

            def log_message(self, fmt, *args):
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _DripHandler)
        srv_th = threading.Thread(target=srv.serve_forever, daemon=True)
        srv_th.start()
        unassigned: list[float] = []
        try:
            url = f"http://127.0.0.1:{srv.server_port}"
            with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                    mock.patch.object(LE, "unassign_runtime", side_effect=lambda: unassigned.append(time.monotonic()) or True):
                tr_drip = LE.EphemeralTracker(
                    url=url, token="lm_test", project="proj-a", host_id="colab-drip", job="drip_1",
                    interval=999, unassign=True,
                    finish_timeout=0.15, finish_budget=0.25, finish_lock_wait=0.2,
                )
                t0 = time.monotonic()
                tr_drip.finish(ok=True, rc=0)
                elapsed = time.monotonic() - t0
        finally:
            stop_drip.set()
            srv.shutdown()
            srv.server_close()
            srv_th.join(timeout=1.0)
        self.assertEqual(len(unassigned), 1)
        self.assertLess(elapsed, 0.65, f"慢速滴答响应绕过了 finish_budget 上限：elapsed={elapsed:.2f}s")


class EphemeralColabV2Test(unittest.TestCase):
    """#281：个人 Colab 状态隔离存储、API 鉴权、started_at/accel/cu_rate 透传与删账号清理。"""

    def setUp(self):
        self.td = tempfile.TemporaryDirectory()
        self.root = Path(self.td.name)
        self.env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(self.root / "state"),
            "LABMON_HOSTS": str(self.root / "hosts.toml"),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
            "LABMON_LAN": "on",
        })
        self.env.start()
        (self.root / "hosts.toml").write_text("")
        LS.set_marker("primary", "test")

    def tearDown(self):
        self.env.stop()
        self.td.cleanup()

    def test_user_colab_storage_isolation_and_validation(self):
        # 从未用过 Colab：返回空字段且 colab_view 为 None（总览自动隐藏）
        self.assertEqual(EP.get_colab("alice"), {
            "balance": None, "rate": None, "active": None, "updated": None, "expire_at": None, "last_ended_at": None,
            "active_at": None, "over_since": None, "over_project": None, "drive": None, "sync_stale": None,
            "lots": [], "next_lot": None, "pre_open": True,
        })
        self.assertIsNone(EP.colab_view("alice"))

        # 增量保存：同步余额后无需手动开关，colab_view 立即自动返回个人摘要
        s1 = EP.save_colab("alice", {"balance": 88.5, "rate": 1.96, "active": 1}, t=1700001000.0)
        self.assertNotIn("enabled", s1)
        self.assertEqual(s1["balance"], 88.5)
        self.assertEqual(s1["updated"], 1700001000.0)
        self.assertIsNotNone(EP.colab_view("alice"))

        # 再设到期日（含旧客户端可能传入的 enabled 字段安全忽略，互不覆盖）
        s2 = EP.save_colab("alice", {"enabled": False, "expire_at": "2026-12-15"}, t=1700001050.0)
        self.assertNotIn("enabled", s2)
        self.assertEqual(s2["balance"], 88.5)
        self.assertEqual(s2["expire_at"], "2026-12-15")
        self.assertEqual(s2["updated"], 1700001000.0)
        self.assertIsNotNone(EP.colab_view("alice"))

        # 历史落盘 JSON 中残留的 enabled: false 读取时安全忽略，不阻止展示
        ST.save_json(EP._user_colab_file("alice"), {
            "enabled": False, "balance": 88.5, "rate": 1.96, "active": 1, "updated": 1700001000.0, "expire_at": "2026-12-15",
        })
        g_legacy = EP.get_colab("alice")
        self.assertNotIn("enabled", g_legacy)
        self.assertEqual(g_legacy["balance"], 88.5)
        self.assertIsNotNone(EP.colab_view("alice"))

        # 接受 Unix 时间戳作为 expire_at，拒绝非法日期
        s3 = EP.save_colab("alice", {"expire_at": 1796083200}, t=1700001100.0)
        self.assertRegex(s3["expire_at"], r"^\d{4}-\d{2}-\d{2}$")
        with self.assertRaises(EP.EphemeralError):
            EP.save_colab("alice", {"expire_at": "2026-02-31"})

        # 绝不写 hosts.toml
        self.assertEqual((self.root / "hosts.toml").read_text(), "")

        # 按用户严格隔离：users.view(alice) 见 alice；users.view(admin) 与 users.view(bob) 绝不见 alice 的 my_colab
        base_snap = {"generated": 1700001200.0, "lan": True, "hosts": [], "projects": [], "archived": [],
                     "colors": {}, "regs": [], "occ": {}, "event_kinds": {}}
        alice_id = U.Ident("alice", "user", frozenset({"read", "project"}), "session", "ka")
        bob_id = U.Ident("bob", "user", frozenset({"read", "project"}), "session", "kb")
        admin_id = U.Ident("admin", "admin", frozenset(U.SCOPES), "session", "kadm")

        va = U.view(alice_id, base_snap)
        vb = U.view(bob_id, base_snap)
        vadm = U.view(admin_id, base_snap)
        self.assertEqual(va["my_colab"]["balance"], 88.5)
        self.assertIsNone(vb.get("my_colab"))
        self.assertIsNone(vadm.get("my_colab"))
        self.assertNotIn("my_colab", base_snap, "users.view 不得原地修改共享 snap")

        # 删除账号同步清理个人 Colab 状态文件
        EP.remove_user_colab("alice")
        self.assertIsNone(EP.colab_view("alice"))
        self.assertIsNone(EP.get_colab("alice")["balance"])

        # 未同步过余额但存在归属该用户的 Colab 临时主机时，colab_view 也自动返回（仍按人严格隔离）
        FX.make_token("alice", role="user", scopes=("project",))
        FX.make_token("boss", role="admin", scopes=("read", "project", "admin"))
        PJ.put_config("proj-alice-colab", 'id = "proj-alice-colab"\ntitle = "Alice Colab"\n', by="alice")
        ST.save_json(PJ.cfg_file("proj-alice-colab").parent / "meta.json", {"owner": "alice"})
        EP.push(_sample_payload(host_id="colab-alice-1", instance_id="inst-a", project="proj-alice-colab"), who="alice", t=1700002000.0)
        self.assertIsNotNone(EP.colab_view("alice"))
        self.assertIsNone(EP.colab_view("boss"), "管理员绝不把普通用户的 Colab 主机计为自己的 my_colab")

        # 用量历史按 SQLite 索引（queue = EPHEMERAL_QUEUE）检索：普通服务器队列不触发管理员 my_colab；写入 Colab 用量后立即命中
        DB.keep_usage("srv-regular", [{"p": "proj-alice-colab", "queue": "gpu_0", "n": "j0", "s": 100, "t": 200}], keep_s=None, t=200)
        self.assertIsNone(EP.colab_view("boss"))
        PJ.put_config("proj-adm-colab", 'id = "proj-adm-colab"\ntitle = "Adm Colab"\n', by="boss")
        DB.keep_usage("colab-adm-hist", [{"p": "proj-adm-colab", "queue": EP.EPHEMERAL_QUEUE, "n": "c0", "accel": "T4", "s": 100, "t": 200}], keep_s=None, t=200)
        self.assertIsNotNone(EP.colab_view("boss"))

    def test_colab_last_ended_at_lifecycle_and_lock_free_read(self):
        """#520：释机/超时/隐去/清理后派生只读 last_ended_at、绝不覆写 rate/active、零 flock 读路径与 colab_sig 失效。"""
        FX.make_token("alice", role="user", scopes=("read", "project"))
        FX.make_token("bob", role="user", scopes=("read", "project"))
        FX.make_token("boss", role="admin", scopes=("read", "project", "admin"))
        PJ.put_config("proj-alice-520", 'id = "proj-alice-520"\ntitle = "Alice 520"\n', by="alice")
        ST.save_json(PJ.cfg_file("proj-alice-520").parent / "meta.json", {"owner": "alice"})

        t0 = 1_800_100_000.0
        # 1) 实例在线 + 同步正数 rate/active：此时无已结束实例，last_ended_at 为 None
        EP.push({**_sample_payload(host_id="colab-a-520", instance_id="inst-1", project="proj-alice-520"), "accel": "T4", "cu_rate": 1.96}, who="alice", t=t0)
        EP.save_colab("alice", {"balance": 92.5, "rate": 1.96, "active": 1}, t=t0 + 10.0)
        sig_online = EP.colab_sig("alice")
        c0 = EP.get_colab("alice")
        self.assertEqual(c0["rate"], 1.96)
        self.assertEqual(c0["active"], 1)
        self.assertIsNone(c0["last_ended_at"])

        # 2) 实例正常释机（closing=True）且未执行 labmon colab sync：
        # 落盘 rate/active 绝不归零，同时 get_colab / colab_view / users.view 均派生 last_ended_at == t_rel > updated
        t_rel = t0 + 120.0
        EP.push({
            "project": "proj-alice-520", "host_id": "colab-a-520", "instance_id": "inst-1",
            "label": "Colab T4", "accel": "T4", "closing": True, "released": True,
            "release_reason": "任务完成并释放（--unassign）",
            "gpus": [{"index": 0, "name": "Tesla T4", "mem_used": 0, "mem_total": 15360, "util": 0}],
            "jobs": [{"id": "j1", "status": "done", "gpus": [0], "start_ts": t0, "end_ts": t_rel, "rc": 0}],
        }, who="alice", t=t_rel)
        sig_rel = EP.colab_sig("alice")
        self.assertNotEqual(sig_online, sig_rel, "释机后 colab_sig 必须变化以触发 /overview.json 缓存失效")

        c_rel = EP.get_colab("alice")
        v_rel = EP.colab_view("alice")
        self.assertEqual(c_rel, v_rel)
        self.assertEqual(c_rel["rate"], 1.96, "释机绝不能覆写或归零落盘 rate")
        self.assertEqual(c_rel["active"], 1, "释机绝不能覆写或归零落盘 active")
        self.assertEqual(c_rel["last_ended_at"], t_rel)
        self.assertGreater(c_rel["last_ended_at"], c_rel["updated"])
        # 按账号隔离：bob 与 boss 绝不见 alice 的 last_ended_at
        self.assertIsNone(EP.get_colab("bob")["last_ended_at"])
        self.assertIsNone(EP.colab_view("bob"))
        self.assertIsNone(EP.get_colab("boss")["last_ended_at"])

        # 真实上游集成：users.view(alice) 透传 my_colab.last_ended_at
        base_snap = {"generated": t_rel + 30.0, "lan": True, "hosts": EP.overview_hosts([{"id": "proj-alice-520"}], {}, {}, t_rel + 30.0)[0],
                     "projects": [], "archived": [], "colors": {}, "regs": [], "occ": {}, "event_kinds": {}}
        alice_id = U.Ident("alice", "user", frozenset({"read", "project"}), "session", "ka")
        va = U.view(alice_id, base_snap)
        self.assertEqual(va["my_colab"]["last_ended_at"], t_rel)

        # 3) 离线超过 1 小时从 overview_hosts() 隐去后，get_colab / colab_view 依然保留 last_ended_at
        t_hidden = t_rel + EP.OVERVIEW_HIDE_S + 60.0
        self.assertEqual(EP.overview_hosts([{"id": "proj-alice-520"}], {}, {}, t_hidden)[0], [])
        self.assertEqual(EP.get_colab("alice")["last_ended_at"], t_rel)
        self.assertEqual(EP.colab_view("alice")["last_ended_at"], t_rel)

        # 4) 执行 cleanup() 删除状态文件后，get_colab / colab_view 依然保留 last_ended_at
        EP.cleanup(host_id="colab-a-520", who="alice", who_role="user", owned_projects={"proj-alice-520"}, t=t_hidden + 10.0)
        self.assertFalse(EP._file("colab-a-520").exists())
        self.assertEqual(EP.get_colab("alice")["last_ended_at"], t_rel)
        self.assertEqual(EP.colab_view("alice")["last_ended_at"], t_rel)

        # 5) 另一台实例心跳超时（_expire_unlocked）后，last_ended_at 单调推进到超时时刻
        t_up2 = t_hidden + 100.0
        EP.push({**_sample_payload(host_id="colab-b-520", instance_id="inst-2", project="proj-alice-520"), "accel": "L4", "ttl_s": 120}, who="alice", t=t_up2)
        t_exp = t_up2 + 200.0
        EP.tick(t_exp)
        self.assertEqual(EP.get_colab("alice")["last_ended_at"], t_exp)

        # 6) 重新执行 labmon colab sync 归零恢复：updated > last_ended_at 且 rate=0/active=0，不丢 last_ended_at
        t_sync = t_exp + 30.0
        saved = EP.save_colab("alice", {"balance": 88.0, "rate": 0.0, "active": 0}, t=t_sync)
        self.assertEqual(saved["balance"], 88.0)
        self.assertEqual(saved["rate"], 0.0)
        self.assertEqual(saved["active"], 0)
        self.assertEqual(saved["updated"], t_sync)
        self.assertEqual(saved["last_ended_at"], t_exp)
        self.assertGreater(saved["updated"], saved["last_ended_at"])

        # 7) 严守 #518 无 flock 读路径：get_colab / colab_view / colab_sig 全程不得获取 flock
        if EP.fcntl is not None:
            with mock.patch.object(EP.fcntl, "flock", side_effect=AssertionError("读路径不得获取 flock")):
                self.assertEqual(EP.get_colab("alice")["last_ended_at"], t_exp)
                self.assertEqual(EP.colab_view("alice")["last_ended_at"], t_exp)
                self.assertIsInstance(EP.colab_sig("alice"), tuple)

    def test_push_started_at_accel_cu_rate_passthrough(self):
        cfg_toml = 'id = "proj-v2"\ntitle = "V2"\n'
        PJ.put_config("proj-v2", cfg_toml, by="admin")
        t0 = 1793800000.0
        EP.push({
            "project": "proj-v2", "host_id": "colab-a100-01", "instance_id": "inst-a1",
            "label": "Colab A100", "started_at": t0 - 7200.0, "accel": "A100", "cu_rate": 11.77,
            "client_t": t0, "gpus": [{"index": 0, "name": "NVIDIA A100", "mem_used": 4096, "mem_total": 40960, "util": 60}],
            "jobs": [{"id": "j1", "status": "running", "gpus": [0]}],
        }, who="admin", t=t0)
        # 同 instance_id 第二次心跳不传 accel/cu_rate 时应保留已落盘值且锚定 started_at
        EP.push({
            "project": "proj-v2", "host_id": "colab-a100-01", "instance_id": "inst-a1",
            "started_at": t0 - 100.0, "client_t": t0 + 30.0,
            "gpus": [{"index": 0, "name": "NVIDIA A100", "mem_used": 4096, "mem_total": 40960, "util": 65}],
            "jobs": [{"id": "j1", "status": "running", "gpus": [0]}],
        }, who="admin", t=t0 + 30.0)
        ohs = EP.overview_hosts([{"id": "proj-v2"}], {}, {}, t0 + 35.0)[0]
        self.assertEqual(len(ohs), 1)
        self.assertEqual(ohs[0]["accel"], "A100")
        self.assertEqual(ohs[0]["cu_rate"], 11.77)
        self.assertAlmostEqual(ohs[0]["started_at"], t0 - 7200.0, delta=1.0)
        probe, err = EP.as_probe("colab-a100-01", t0 + 35.0)
        self.assertIsNone(err)
        self.assertEqual(probe["accel"], "A100")
        self.assertEqual(probe["cu_rate"], 11.77)
        self.assertAlmostEqual(probe["started_at"], t0 - 7200.0, delta=1.0)

    def test_save_colab_backfill_skips_expired_and_other_admin_unowned(self):
        """#384：超时失联实例不参与回填且不阻塞唯一在线实例；无主项目按 pushed_by 隔离不同管理员。"""
        FX.make_token("boss", role="admin", scopes=("project",))
        FX.make_token("boss2", role="admin", scopes=("project",))
        FX.make_token("alice", role="user", scopes=("project",))
        _reg_project("proj-alice", "alice", "Alice 项目")
        PJ.put_config("proj-unowned", 'id = "proj-unowned"\ntitle = "无主项目"\n', {}, None, owner=None)

        t0 = 1_800_000_000.0
        # alice 的旧实例在 t0 上报（ttl=180s），新实例在 t0+250 上报；在 t0+260 同步时旧实例已超时，仅回填新实例
        EP.push(_sample_payload(host_id="colab-old", instance_id="inst-old", project="proj-alice", ttl_s=180, client_t=t0), who="alice", t=t0)
        EP.push(_sample_payload(host_id="colab-new", instance_id="inst-new", project="proj-alice", ttl_s=180, client_t=t0 + 250.0), who="alice", t=t0 + 250.0)
        bf: list[str] = []
        EP.save_colab("alice", {"balance": 50.0, "rate": 2.34, "active": 1}, t=t0 + 260.0, wake=bf)
        self.assertEqual(bf, ["proj-alice"])
        self.assertIsNone(ST.load_json(EP._file("colab-old"), {}).get("cu_rate"))
        self.assertEqual(ST.load_json(EP._file("colab-old"), {}).get("state"), "down")
        self.assertEqual(ST.load_json(EP._file("colab-new"), {}).get("cu_rate"), 2.34)

        # 无主项目由 boss 上报：boss2 同步绝不回填，boss 同步正常回填
        EP.push(_sample_payload(host_id="colab-adm", instance_id="inst-adm", project="proj-unowned", ttl_s=180, client_t=t0 + 260.0), who="boss", t=t0 + 260.0)
        EP.save_colab("boss2", {"balance": 60.0, "rate": 8.88, "active": 1}, t=t0 + 270.0)
        self.assertIsNone(ST.load_json(EP._file("colab-adm"), {}).get("cu_rate"))
        EP.save_colab("boss", {"balance": 70.0, "rate": 5.25, "active": 1}, t=t0 + 275.0)
        self.assertEqual(ST.load_json(EP._file("colab-adm"), {}).get("cu_rate"), 5.25)


class EphemeralSelfService288Test(unittest.TestCase):
    """#288：POST /api/ephemeral/<host_id>/stop 权限与生命周期、labmon colab sync 与客户端远程停机止损。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hosts_file = Path(self.tmp.name) / "hosts.toml"
        self.hosts_file.write_text("")
        env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(Path(self.tmp.name) / "state"),
            "LABMON_HOSTS": str(self.hosts_file),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
            "LABMON_LAN": "off",
        })
        env.start()
        self.addCleanup(env.stop)
        self.srv = FX.board(self, scopes=("project",), name="boss", role="admin")
        self.base = f"http://127.0.0.1:{self.srv.server_port}"
        self.boss_tok = os.environ["LABMON_TOKEN"]
        self.amy_tok = FX.make_token("amy", role="user", scopes=("project",))
        self.bob_tok = FX.make_token("bob", role="user", scopes=("project",))
        self.read_tok = FX.make_token("reader", role="user", scopes=("read",))
        _reg_project("proj-a", "amy", "Amy 项目")
        _reg_project("proj-b", "bob", "Bob 项目")
        self.srv.sync()

    def _req(self, path: str, body: dict | None = None, token: str | None = None, method: str = "POST"):
        headers = {}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        data = None
        if method == "POST":
            headers["Content-Type"] = "application/json"
            data = json.dumps(body or {}).encode("utf-8")
        req = urlreq.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urlreq.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read().decode("utf-8") or "{}")
        except urlerr.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8") or "{}")

    def test_stop_endpoint_auth_and_want_stop_lifecycle(self):
        # 1. 不存在：未登录 401；只读令牌 403；普通用户统一 403（防枚举）；管理员仍返 404
        code, _ = self._req("/api/ephemeral/colab-missing/stop", {}, token=None)
        self.assertEqual(code, 401)
        code, _ = self._req("/api/ephemeral/colab-missing/stop", {}, token=self.read_tok)
        self.assertEqual(code, 403)
        code, _ = self._req("/api/ephemeral/colab-missing/stop", {}, token=self.amy_tok)
        self.assertEqual(code, 403)
        code, _ = self._req("/api/ephemeral/colab-missing/stop", {}, token=self.boss_tok)
        self.assertEqual(code, 404)

        # 2. amy 上报在线实例 colab-a1（属于 proj-a）
        p1 = _sample_payload(host_id="colab-a1", project="proj-a", instance_id="inst-1")
        code, res = self._req("/api/ephemeral/push", p1, token=self.amy_tok)
        self.assertEqual(code, 200)
        self.assertNotIn("action", res)

        # 3. 他人 bob 尝试停止 amy 的实例 → 严格 403
        code, _ = self._req("/api/ephemeral/colab-a1/stop", {}, token=self.bob_tok)
        self.assertEqual(code, 403)

        # 4. 备用看板拒绝 409 standby
        with mock.patch.object(LS, "primary", return_value=False), mock.patch.object(LS, "text", return_value="备用"):
            code, body = self._req("/api/ephemeral/colab-a1/stop", {}, token=self.amy_tok)
            self.assertEqual(code, 409)
            self.assertTrue(body.get("standby"))

        # 5. amy 停止自己的实例 → 200，落盘 want_stop，overview_hosts 透传，事件日志记录 1 条（重复下发幂等不重复刷日志）
        code, body = self._req("/api/ephemeral/colab-a1/stop", {}, token=self.amy_tok)
        self.assertEqual(code, 200)
        self.assertTrue(body["want_stop"])
        self.assertEqual(body["stop_by"], "amy")
        code2, _ = self._req("/api/ephemeral/colab-a1/stop", {}, token=self.boss_tok)
        self.assertEqual(code2, 200)
        ohs = EP.overview_hosts([{"id": "proj-a"}], {}, {}, time.time() + 1)[0]
        self.assertTrue(ohs[0]["want_stop"])
        self.assertEqual(ohs[0]["stop_by"], "amy")
        from labmon import records as RC
        stop_evs = [e for e in RC.records(host="colab-a1") if e.get("kind") == "stop"]
        self.assertEqual(len(stop_evs), 1)

        # 6. 同 instance_id 下次心跳返回 action: "stop"
        p1_hb = _sample_payload(host_id="colab-a1", project="proj-a", instance_id="inst-1")
        p1_hb["client_t"] = time.time() + 10
        with mock.patch.object(EP, "MIN_PUSH_GAP_S", 0.0):
            code, hb = self._req("/api/ephemeral/push", p1_hb, token=self.amy_tok)
        self.assertEqual(code, 200)
        self.assertEqual(hb.get("action"), "stop")

        # 7. 上报 closing=True 后清除 want_stop，且离线实例再调 stop 返 409
        p1_close = _sample_payload(host_id="colab-a1", project="proj-a", instance_id="inst-1", closing=True)
        p1_close["jobs"][0]["status"] = "done"
        code, close_res = self._req("/api/ephemeral/push", p1_close, token=self.amy_tok)
        self.assertEqual(code, 200)
        self.assertNotIn("action", close_res)
        code, _ = self._req("/api/ephemeral/colab-a1/stop", {}, token=self.amy_tok)
        self.assertEqual(code, 409)

        # 8. 同名 host_id 换新 instance_id 启动时，即使旧实例有残留 want_stop 也会自动清除、绝不误杀新实例
        p2 = _sample_payload(host_id="colab-a2", project="proj-a", instance_id="inst-old")
        self._req("/api/ephemeral/push", p2, token=self.amy_tok)
        self._req("/api/ephemeral/colab-a2/stop", {}, token=self.amy_tok)
        p2_new = _sample_payload(host_id="colab-a2", project="proj-a", instance_id="inst-new")
        code, new_res = self._req("/api/ephemeral/push", p2_new, token=self.amy_tok)
        self.assertEqual(code, 200)
        self.assertNotIn("action", new_res)
        ohs2 = [h for h in EP.overview_hosts([{"id": "proj-a"}], {}, {}, time.time() + 1)[0] if h["id"] == "colab-a2"]
        self.assertFalse(ohs2[0]["want_stop"])

    def test_push_conflict_hides_other_project_for_non_admin(self):
        """#444：非管理员上报临时主机重名/大小写冲突统一返回 409 模糊提示，不带出他人项目名或真实 host_id。"""
        from labmon import config as CF
        # 1. 与 hosts.toml 已有主机重名：非管理员不暴露 hosts.toml 详情
        CF.hosts_file().write_text('[[hosts]]\nid = "srv-priv"\nssh = "priv"\n', encoding="utf-8")
        code, err = self._req("/api/ephemeral/push", _sample_payload(host_id="SRV-PRIV", project="proj-b"), token=self.bob_tok)
        self.assertEqual(code, 409, err)
        self.assertNotIn("hosts.toml", err.get("error") or "")

        # 2. amy 上报在线主机 Colab-SecretA（属 proj-a）；bob 尝试同大小写/不同大小写重名 → 均 409 且不含 proj-a / Colab-SecretA
        p_sec = _sample_payload(host_id="Colab-SecretA", instance_id="inst-sec", project="proj-a")
        self.assertEqual(self._req("/api/ephemeral/push", p_sec, token=self.amy_tok)[0], 200)
        for bad_hid in ("Colab-SecretA", "colab-secreta"):
            code, err = self._req("/api/ephemeral/push", _sample_payload(host_id=bad_hid, instance_id="inst-b", project="proj-b"), token=self.bob_tok)
            self.assertEqual(code, 409, err)
            msg = err.get("error") or ""
            self.assertNotIn("proj-a", msg)
            if bad_hid != "Colab-SecretA":
                self.assertNotIn("Colab-SecretA", msg)

        # 管理员 boss 仍保留精确报错（含 proj-a）
        code, err = self._req("/api/ephemeral/push", _sample_payload(host_id="colab-secreta", instance_id="inst-admin", project="proj-b"), token=self.boss_tok)
        self.assertEqual(code, 409, err)
        self.assertIn("proj-a", err.get("error") or "")

        # 3. amy 释放后（离线），bob 尝试同大小写/不同大小写复用 → 仍统一 409 且不含 proj-a / Colab-SecretA（防在线/离线状态枚举）
        p_sec_close = _sample_payload(host_id="Colab-SecretA", instance_id="inst-sec", project="proj-a", closing=True)
        p_sec_close["jobs"][0]["status"] = "done"
        self.assertEqual(self._req("/api/ephemeral/push", p_sec_close, token=self.amy_tok)[0], 200)
        for bad_hid in ("Colab-SecretA", "colab-secreta"):
            code, err = self._req("/api/ephemeral/push", _sample_payload(host_id=bad_hid, instance_id="inst-b2", project="proj-b"), token=self.bob_tok)
            self.assertEqual(code, 409, err)
            msg = err.get("error") or ""
            self.assertNotIn("proj-a", msg)
            if bad_hid != "Colab-SecretA":
                self.assertNotIn("Colab-SecretA", msg)

    def test_colab_sync_parse_errors_dry_run_and_push(self):
        sample = (
            "Current balance: 85.50 compute units\n"
            "Usage rate: 1.96 compute units/hr\n"
            "Active assignments: 2\n"
        )
        self.assertEqual(EP.parse_colab_usage(sample), {"balance": 85.5, "rate": 1.96, "active": 2})
        self.assertEqual(EP.parse_colab_usage("unrecognized output"), {})

        # 找不到 colab 可执行文件 → 返回非零并打印中文安装指引
        err_buf = io.StringIO()
        with mock.patch.object(EP.shutil, "which", return_value=None), \
                mock.patch.object(Path, "is_file", return_value=False), \
                mock.patch("sys.stderr", err_buf):
            rc = EP.sync_colab_usage()
        self.assertNotEqual(rc, 0)
        self.assertIn("google-colab-cli", err_buf.getvalue())

        # 准备假 colab 脚本：分别模拟未登录、正常输出
        fake_auth_err = Path(self.tmp.name) / "colab_unauth"
        fake_auth_err.write_text("#!/bin/sh\necho 'Error: Not logged in. Please run colab login.' >&2\nexit 1\n")
        fake_auth_err.chmod(0o755)
        err_buf = io.StringIO()
        with mock.patch("sys.stderr", err_buf):
            rc = EP.sync_colab_usage(colab_bin=str(fake_auth_err))
        self.assertNotEqual(rc, 0)
        self.assertIn("colab login", err_buf.getvalue())

        fake_ok = Path(self.tmp.name) / "colab_ok"
        fake_ok.write_text(
            "#!/bin/sh\n"
            "echo 'Current balance: 72.25 compute units'\n"
            "echo 'Usage rate: 1.96 compute units/hr'\n"
            "echo 'Active assignments: 1'\n"
        )
        fake_ok.chmod(0o755)

        # --dry-run 只打印 JSON 不推看板
        out_buf = io.StringIO()
        with mock.patch("labmon.client.call") as mcall, mock.patch("sys.stdout", out_buf):
            rc = EP.sync_colab_usage(colab_bin=str(fake_ok), dry_run=True)
        self.assertEqual(rc, 0)
        mcall.assert_not_called()
        self.assertEqual(json.loads(out_buf.getvalue()), {"balance": 72.25, "rate": 1.96, "active": 1})

        # 走真实 CLI labmon colab sync 推送到测试看板：同步后自动可在总览展示（无需 --enable）
        from labmon import __main__ as MAIN
        client_toml = Path(self.tmp.name) / "client.toml"
        client_toml.write_text(f'[[servers]]\nurl = "{self.base}"\n')
        out_buf = io.StringIO()
        with mock.patch.dict(os.environ, {"LABMON_CLIENT": str(client_toml), "LABMON_TOKEN": self.amy_tok}), \
                mock.patch("sys.stdout", out_buf):
            rc = MAIN.main(["colab", "sync", "--colab-bin", str(fake_ok)])
        self.assertEqual(rc, 0)
        st = EP.get_colab("amy")
        self.assertEqual(st["balance"], 72.25)
        self.assertEqual(st["rate"], 1.96)
        self.assertEqual(st["active"], 1)
        self.assertNotIn("enabled", st)
        self.assertIsNotNone(EP.colab_view("amy"))
        self.assertNotIn("--enable", out_buf.getvalue())

    def test_parse_colab_usage_ansi_variants_and_missing_rate_hint(self):
        """#364：parse_colab_usage 先去 ANSI、放宽速率变体、防误匹配，且缺失 rate 时显式提示。"""
        ansi_out = (
            "\x1b[1mCurrent balance:\x1b[0m \x1b[32m85.50\x1b[0m compute units\n"
            "\x1b[1mUsage rate:\x1b[0m \x1b[33m1.96\x1b[0m compute units/hr\n"
            "\x1b[1mActive assignments:\x1b[0m \x1b[36m2\x1b[0m\n"
        )
        self.assertEqual(EP.parse_colab_usage(ansi_out), {"balance": 85.5, "rate": 1.96, "active": 2})
        self.assertEqual(
            EP.parse_colab_usage("Balance: 42.0 CU\nConsumption rate (CU/hr): ~2.5\nActive assignments: 1"),
            {"balance": 42.0, "rate": 2.5, "active": 1},
        )
        self.assertEqual(EP.parse_colab_usage("Current balance: 50 CU\nBurn rate: 1.8 CU/h"), {"balance": 50.0, "rate": 1.8})
        self.assertEqual(EP.parse_colab_usage("Current balance: 50 CU\nRate: 3.2"), {"balance": 50.0, "rate": 3.2})
        self.assertEqual(EP.parse_colab_usage("Current balance: 50 CU\nCurrent usage: 4.1 CU/hr"), {"balance": 50.0, "rate": 4.1})
        # 误匹配防护：rate limit 不应被当成消耗速率
        self.assertEqual(EP.parse_colab_usage("Current balance: 50 CU\nrate limit: 429"), {"balance": 50.0})

        # 缺失 rate 时，sync_colab_usage 向 stderr 输出显式提示，且 --dry-run stdout 保持合法 JSON
        fake_no_rate = Path(self.tmp.name) / "colab_no_rate"
        fake_no_rate.write_text(
            "#!/bin/sh\n"
            "printf '\\033[1mCurrent balance:\\033[0m 60.00 CU\\nActive assignments: 0\\n'\n"
        )
        fake_no_rate.chmod(0o755)
        out_buf, err_buf = io.StringIO(), io.StringIO()
        with mock.patch("sys.stdout", out_buf), mock.patch("sys.stderr", err_buf):
            rc = EP.sync_colab_usage(colab_bin=str(fake_no_rate), dry_run=True)
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out_buf.getvalue()), {"balance": 60.0, "active": 0})
        self.assertIn("CU/hr", err_buf.getvalue())
        self.assertIn("Current balance: 60.00 CU", err_buf.getvalue())

    def test_admin_primary_root_includes_my_colab_when_used(self):
        """#364、#468：主节点管理员用过 Colab 时，GET / 首屏即带 my_colab；从未用过则隐藏。"""
        base_snap = {
            "generated": time.time(), "lan": True, "hosts": [], "projects": [], "archived": [],
            "colors": {}, "regs": [], "occ": {}, "event_kinds": {},
        }
        ST.save_json(ST.state_dir() / "snapshot.json", base_snap)
        static_html = "<!doctype html><script>const DATA = {}; const ME = null;</script><!-- STATIC_INDEX_SENTINEL -->"
        (ST.state_dir() / "index.html").write_text(static_html, encoding="utf-8")

        def _get_root():
            req = urlreq.Request(self.base + "/", headers={"Authorization": f"Bearer {self.boss_tok}"}, method="GET")
            with urlreq.urlopen(req, timeout=5) as r:
                return r.status, r.read().decode("utf-8")

        # 从未用过 Colab 时现渲染外链轻量壳（不走离线静态 index.html，#460），且首屏不含 my_colab
        code, body = _get_root()
        self.assertEqual(code, 200)
        self.assertNotIn("STATIC_INDEX_SENTINEL", body)
        self.assertIn('src="assets/common.', body)
        self.assertNotIn('"my_colab"', body)

        # 同步个人 Colab 余额后（无需手动开关）首屏即带 my_colab
        EP.save_colab("boss", {"balance": 66.5, "rate": 1.96, "active": 1})
        code, body = _get_root()
        self.assertEqual(code, 200)
        self.assertNotIn("STATIC_INDEX_SENTINEL", body)
        self.assertIn('"my_colab"', body)
        self.assertIn("66.5", body)
        self.assertIn("1.96", body)

        # 清理个人 Colab 状态后首屏不再含 my_colab
        EP.remove_user_colab("boss")
        code, body = _get_root()
        self.assertEqual(code, 200)
        self.assertNotIn("STATIC_INDEX_SENTINEL", body)
        self.assertNotIn('"my_colab"', body)

    def test_client_remote_stop_terminates_child_and_unassigns(self):
        """客户端收到心跳响应 action='stop' 时向子进程发 SIGTERM、等待回写 checkpoint、上报终态并自动尝试 unassign_runtime()。"""
        ckpt = Path(self.tmp.name) / "ckpt.saved"
        ready_file = Path(self.tmp.name) / "ready.flag"
        child_script = Path(self.tmp.name) / "train_stub.py"
        child_script.write_text(
            "import signal, sys, time\n"
            f"ckpt = {str(ckpt)!r}\n"
            f"ready = {str(ready_file)!r}\n"
            "def on_term(s, f):\n"
            "    open(ckpt, 'w').write('saved')\n"
            "    print('PROGRESS 5/10 saved', flush=True)\n"
            "    sys.exit(0)\n"
            "signal.signal(signal.SIGTERM, on_term)\n"
            "open(ready, 'w').write('1')\n"
            "print('PROGRESS 1/10 start', flush=True)\n"
            "time.sleep(30)\n"
        )
        events: list[str] = []
        calls = [0]

        def fake_post(url, token, body, timeout=15.0, ca=None):
            calls[0] += 1
            if body.get("closing"):
                events.append("closing:" + str(body["jobs"][0].get("last_line") or ""))
                return 200, {"ok": True, "warnings": []}
            events.append(f"hb:{calls[0]}")
            if calls[0] == 1:
                return 200, {"ok": True, "warnings": []}
            return 200, {"ok": True, "warnings": [], "action": "stop"}

        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: events.append("unassign") or True):
            # 注意 unassign=False：收到远程停机仍必须自动尝试 unassign_runtime() 止损
            tr = LE.EphemeralTracker(
                url="http://127.0.0.1:9", token="lm_test", project="proj-a",
                job="remote_stop_job", interval=5.0, unassign=False, poster=fake_post,
            )
            tr.interval = 0.05  # 加速测试心跳循环，等子进程装好 SIGTERM handler 后触发第二次心跳
            def _wait_and_stop(orig_post=fake_post):
                def _wrapped(url, token, body, timeout=15.0, ca=None):
                    if not body.get("closing") and calls[0] >= 1:
                        deadline = time.time() + 5.0
                        while not ready_file.is_file() and time.time() < deadline:
                            time.sleep(0.02)
                    return orig_post(url, token, body, timeout=timeout, ca=ca)
                return _wrapped
            tr._poster = _wait_and_stop()
            rc = LE.run_command_wrapped([sys.executable, str(child_script)], tr, grace_s=5.0)
        self.assertEqual(rc, 0)
        self.assertTrue(tr.stop_requested)
        self.assertTrue(ckpt.is_file(), "子进程应收到 SIGTERM 并回写 checkpoint")
        self.assertEqual(events[-1], "unassign", "终态上报后应自动尝试 unassign_runtime()")
        self.assertTrue(any(e.startswith("closing:") for e in events))

        # track() 上下文管理器暴露 stop_requested 并在退出时自动尝试 unassign_runtime()
        unassigned = [False]
        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: unassigned.__setitem__(0, True) or True):
            with LE.track(
                url="http://127.0.0.1:9", token="lm_test", project="proj-a",
                job="nb_stop", interval=60.0, unassign=False,
                poster=lambda u, t, b, timeout=15.0, ca=None: (200, {"ok": True, "warnings": [], "action": "stop"}),
            ) as tr2:
                self.assertTrue(tr2.stop_requested)
        self.assertTrue(unassigned[0])

    def test_released_vs_offline_and_authorized_cleanup(self):
        """#366：区分正常释放（released=True）与心跳超时离线（released=False），验证受权清理接口、在线拦截、保留 usage.jsonl 与 CLI。"""
        from labmon import __main__ as MAIN

        t0 = time.time() - 600.0
        # 1. 客户端 finish(ok=True) 与 --unassign 上报 closing=True 时应带 released=True 与明确 release_reason
        sent_payloads: list[dict] = []
        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", return_value=True):
            tr = LE.EphemeralTracker(
                url="http://127.0.0.1:9", token="lm_test", project="proj-a",
                host_id="colab-rel-cli", job="j_rel", unassign=True,
                poster=lambda u, t, b, timeout=15.0, ca=None: (sent_payloads.append(b), (200, {"ok": True, "warnings": []}))[1],
            )
            tr.start()
            tr.finish(ok=True, rc=0)
        self.assertTrue(sent_payloads[-1]["closing"])
        self.assertTrue(sent_payloads[-1]["released"])
        self.assertIn("--unassign", sent_payloads[-1]["release_reason"])

        # 2. 服务端区分：colab-rel（正常释放）vs colab-lost（心跳超时失联）vs colab-live（在线）
        # 2a. colab-rel：先上线再正常释放（带 usage 历史）
        EP.push(_sample_payload(host_id="colab-rel", project="proj-a", instance_id="inst-rel", client_t=t0), who="amy", t=t0)
        rel_close = _sample_payload(
            host_id="colab-rel", project="proj-a", instance_id="inst-rel",
            client_t=t0 + 60, closing=True,
            jobs=[{"id": "colab_s1", "status": "done", "gpus": [0], "start_ts": t0 - 300, "end_ts": t0 + 60, "rc": 0}],
        )
        rel_close["released"] = True
        rel_close["release_reason"] = "任务完成并释放（--unassign）"
        EP.push(rel_close, who="amy", t=t0 + 60)

        # 2b. colab-lost：心跳超时失联（超过 TTL）
        EP.push(_sample_payload(host_id="colab-lost", project="proj-a", instance_id="inst-lost", ttl_s=90, client_t=t0), who="amy", t=t0)
        # 2c. colab-live：保持在线
        EP.push(_sample_payload(host_id="colab-live", project="proj-a", instance_id="inst-live", ttl_s=600, client_t=time.time()), who="amy", t=time.time())
        # 2d. colab-bob：属于 bob 的 proj-b，已释放
        bob_rel = _sample_payload(
            host_id="colab-bob", project="proj-b", instance_id="inst-bob",
            client_t=t0 + 30, closing=True, jobs=[],
        )
        bob_rel["released"] = True
        bob_rel["release_reason"] = "任务正常结束"
        EP.push(bob_rel, who="bob", t=t0 + 30)

        now = time.time()
        ov_live, ov_ended = EP.overview_hosts([{"id": "proj-a"}, {"id": "proj-b"}], {}, {}, now)
        self.assertEqual({h["id"] for h in ov_live}, {"colab-live"}, "只有在线实例是主机（#677）")
        ended = {e["id"]: e for e in ov_ended}
        self.assertTrue(ended["colab-rel"]["released"])
        self.assertIsNone(ended["colab-rel"]["error"])
        self.assertEqual(ended["colab-rel"]["release_reason"], "任务完成并释放（--unassign）")
        self.assertFalse(ended["colab-lost"]["released"])
        self.assertIn("心跳超时", ended["colab-lost"]["error"])
        self.assertEqual(ended["colab-lost"]["spec"], "T4")     # 没报 accel，取首卡型号 Tesla T4
        self.assertEqual([j["id"] for j in ended["colab-lost"]["lost_jobs"]], ["colab_s1"])

        # 项目采集与 api.status 区分「已释放」与「已离线」，且已释放不产生 ephemeral_down 告警
        cfg = PJ.load_cfg("proj-a")
        snap = C.collect(cfg)
        by_id = {h["id"]: h for h in snap["hosts"]}
        self.assertTrue(by_id["colab-rel"]["released"])
        self.assertIsNone(by_id["colab-rel"]["error"])
        self.assertFalse(by_id["colab-lost"]["released"])
        alert_keys = [a["key"] for a in snap["alerts"]]
        self.assertTrue(any(k.startswith("ephemeral_down:colab-lost:") for k in alert_keys))
        self.assertFalse(any(k.startswith("ephemeral_down:colab-rel:") for k in alert_keys))
        st_res = API.status("proj-a")
        self.assertIn("已结束的临时实例", st_res["out"])
        self.assertIn("已释放", st_res["out"])
        self.assertIn("意外离线", st_res["out"])

        # 确认 SQLite usage 已写入，且写一份 series 文件验证会被清理
        self.assertTrue(DB.has_usage("colab-rel"), "前置：应已写入 usage")
        series_p = ST.state_dir() / "series" / "colab-rel.jsonl"
        series_p.parent.mkdir(parents=True, exist_ok=True)
        series_p.write_text('{"t": 1}\n')

        # 3. 通过真实 HTTP 路由验证权限与拦截
        # 3a. 活跃在线实例不允许清理 -> 409
        code, body = self._req("/api/ephemeral/cleanup", {"host_id": "colab-live"}, token=self.amy_tok)
        self.assertEqual(code, 409)
        self.assertTrue(EP._file("colab-live").is_file())

        # 3b. amy 无权清理 bob 项目下的 colab-bob -> 403
        code, body = self._req("/api/ephemeral/cleanup", {"host_id": "colab-bob"}, token=self.amy_tok)
        self.assertEqual(code, 403)
        self.assertTrue(EP._file("colab-bob").is_file())

        # 3c. 不存在的 host_id -> 404；显式传入空串或纯空白选择器 -> 400（绝不扩大为全量清理）
        code, body = self._req("/api/ephemeral/cleanup", {"host_id": "colab-nope"}, token=self.amy_tok)
        self.assertEqual(code, 404)
        for bad_body in ({"host_id": ""}, {"host_id": "   "}, {"project": ""}, {"project": "   "}):
            code, _ = self._req("/api/ephemeral/cleanup", bad_body, token=self.boss_tok)
            self.assertEqual(code, 400, f"空选择器 {bad_body} 必须返回 400 而不是全量清理")
            self.assertTrue(EP._file("colab-rel").is_file())
            self.assertTrue(EP._file("colab-bob").is_file())

        # 3d. amy 清理自己名下已释放的 colab-rel -> 200，删状态与 series，保留 SQLite usage
        code, body = self._req("/api/ephemeral/cleanup", {"host_id": "colab-rel"}, token=self.amy_tok)
        self.assertEqual(code, 200)
        self.assertEqual(body["removed"], ["colab-rel"])
        self.assertFalse(EP._file("colab-rel").is_file())
        self.assertFalse(series_p.is_file())
        self.assertTrue(DB.has_usage("colab-rel"), "清理临时主机记录后必须保留 usage 历史")

        # 3e. 备用机租约拦截清理 -> 409
        with mock.patch.object(LS, "primary", return_value=False), mock.patch.object(LS, "text", return_value="备用"):
            code, body = self._req("/api/ephemeral/cleanup", {"host_id": "colab-lost"}, token=self.amy_tok)
            self.assertEqual(code, 409)
            self.assertTrue(body.get("standby"))
            self.assertTrue(EP._file("colab-lost").is_file())

        # 4. CLI `labmon colab cleanup` 复用同一接口
        client_toml = Path(self.tmp.name) / "client_cleanup.toml"
        client_toml.write_text(f'[[servers]]\nurl = "{self.base}"\n')
        # 无参返回 2
        err_buf = io.StringIO()
        with mock.patch("sys.stderr", err_buf):
            self.assertEqual(MAIN.main(["colab", "cleanup"]), 2)
        # --all 清理 amy 名下剩余已结束的 colab-lost（跳过在线 colab-live，不动 bob 的 colab-bob）
        out_buf = io.StringIO()
        with mock.patch.dict(os.environ, {"LABMON_CLIENT": str(client_toml), "LABMON_TOKEN": self.amy_tok}), \
                mock.patch("sys.stdout", out_buf):
            rc = MAIN.main(["colab", "cleanup", "--all"])
        self.assertEqual(rc, 0)
        self.assertFalse(EP._file("colab-lost").is_file())
        self.assertTrue(EP._file("colab-live").is_file(), "批量清理必须跳过在线实例")
        self.assertTrue(EP._file("colab-bob").is_file(), "普通用户批量清理不得影响他人项目")

        # #479：管理员工作台批量/单台清理均按 admin_projects 过滤，绝不误删他人项目（proj-b）的 colab-bob
        code, body = self._req("/api/ephemeral/cleanup", {"host_id": "colab-bob"}, token=self.boss_tok)
        self.assertEqual(code, 403)
        self.assertTrue(EP._file("colab-bob").is_file())
        code, body = self._req("/api/ephemeral/cleanup", {}, token=self.boss_tok)
        self.assertEqual(code, 200)
        self.assertEqual(body["removed"], [])
        self.assertTrue(EP._file("colab-bob").is_file(), "管理员批量清理绝不得误删他人 Colab 记录")
        # bob 本人可清理自己项目的 colab-bob
        code, body = self._req("/api/ephemeral/cleanup", {"host_id": "colab-bob"}, token=self.bob_tok)
        self.assertEqual(code, 200)
        self.assertFalse(EP._file("colab-bob").is_file())

        # 5. 超时误结转后中途被清理，同一任务随后恢复并正常结束：usage.jsonl 应修正为 rc="0"（不永久残留 rc="-1"）
        t_rec = time.time() - 500.0
        EP.push(
            _sample_payload(
                host_id="colab-reconn", project="proj-a", instance_id="inst-rc1",
                ttl_s=90, client_t=t_rec,
                jobs=[{"id": "j_rec", "status": "running", "gpus": [0], "start_ts": t_rec - 100.0}],
            ),
            who="amy", t=t_rec,
        )
        EP.tick(t_rec + 200.0)
        rows_before = _usage_rows("colab-reconn")
        self.assertEqual(len(rows_before), 1)
        self.assertEqual(rows_before[0]["rc"], "-1")
        code, _ = self._req("/api/ephemeral/cleanup", {"host_id": "colab-reconn"}, token=self.amy_tok)
        self.assertEqual(code, 200)
        self.assertFalse(EP._file("colab-reconn").is_file())
        # 5a. 不同项目或不同实例复用同名 host_id，绝不得误删 proj-a 保留的超时记录
        EP.push(
            _sample_payload(
                host_id="colab-reconn", project="proj-b", instance_id="inst-other",
                ttl_s=90, client_t=t_rec + 220.0, closing=True,
                jobs=[{"id": "j_rec", "status": "running", "gpus": [0], "start_ts": t_rec - 100.0}],
            ),
            who="bob", t=t_rec + 220.0,
        )
        self.assertEqual(self._req("/api/ephemeral/cleanup", {"host_id": "colab-reconn"}, token=self.bob_tok)[0], 200)
        rows_other = _usage_rows("colab-reconn")
        self.assertEqual(len(rows_other), 1)
        self.assertEqual(rows_other[0]["p"], "proj-a")
        self.assertEqual(rows_other[0]["rc"], "-1")
        # 5b. 同一项目同一实例恢复并完成上报，应精准撤销超时误结转行并记为 done/0
        t_done = t_rec + 260.0
        done_body = _sample_payload(
            host_id="colab-reconn", project="proj-a", instance_id="inst-rc1",
            ttl_s=90, client_t=t_done, closing=True,
            jobs=[{"id": "j_rec", "status": "done", "gpus": [0], "start_ts": t_rec - 100.0, "end_ts": t_done, "rc": 0}],
        )
        done_body["released"] = True
        EP.push(done_body, who="amy", t=t_done)
        rows_after = _usage_rows("colab-reconn")
        self.assertEqual(len(rows_after), 1)
        self.assertEqual(rows_after[0]["rc"], "0")


class EphemeralGpuMetricsTest(unittest.TestCase):
    """#365 临时主机 GPU 滑窗利用率、运行期均值/峰值、finish 冻结、离线只读曲线与 cgroup 限额回归测试。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hosts_file = Path(self.tmp.name) / "hosts.toml"
        self.hosts_file.write_text('[[hosts]]\nid = "srv-a"\nssh = "root@192.0.2.1"\n')
        env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(Path(self.tmp.name) / "state"),
            "LABMON_HOSTS": str(self.hosts_file),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
            "LABMON_LAN": "off",
        })
        env.start()
        self.addCleanup(env.stop)
        p_started = mock.patch.dict(DP.RUNNING, {"started": 0})
        p_started.start()
        self.addCleanup(p_started.stop)
        _reg_project("proj-a", "boss", "项目 A")

    def test_client_sliding_window_and_finish_freeze(self):
        """客户端 10s 滑窗计算真实 m10/h1/cov 与运行期均值/峰值；finish() 冻结退出前统计，绝不被退出后 0.0 覆盖。"""
        sent: list[dict] = []

        def fake_post(url, token, body, timeout=15.0, ca=None):
            sent.append(json.loads(json.dumps(body)))
            return 200, {"ok": True, "warnings": []}

        gpu_seq = [
            [{"index": 0, "uuid": "GPU-0", "name": "Tesla T4", "util": 70.0, "mem_used": 6000.0, "mem_total": 15360.0}],
            [{"index": 0, "uuid": "GPU-0", "name": "Tesla T4", "util": 70.0, "mem_used": 6000.0, "mem_total": 15360.0}],
            [{"index": 0, "uuid": "GPU-0", "name": "Tesla T4", "util": 80.0, "mem_used": 9000.0, "mem_total": 15360.0}],
            [{"index": 0, "uuid": "GPU-0", "name": "Tesla T4", "util": 90.0, "mem_used": 7500.0, "mem_total": 15360.0}],
        ]
        mem_seq = [
            {"used_gb": 3.0, "limit_gb": 12.7},
            {"used_gb": 5.2, "limit_gb": 12.7},
            {"used_gb": 4.5, "limit_gb": 12.7},
        ]
        g_idx = [0]
        m_idx = [0]

        def next_gpu():
            i = min(g_idx[0], len(gpu_seq) - 1)
            g_idx[0] += 1
            return [dict(x) for x in gpu_seq[i]]

        def next_mem():
            i = min(m_idx[0], len(mem_seq) - 1)
            m_idx[0] += 1
            return dict(mem_seq[i])

        t0 = 1_800_000_000.0
        with mock.patch.object(LE, "collect_gpus", side_effect=next_gpu), \
                mock.patch.object(LE, "collect_mem", side_effect=next_mem), \
                mock.patch.object(LE, "collect_storage", return_value=[]):
            tr = LE.EphemeralTracker(
                url="http://127.0.0.1:9", token="lm_test", project="proj-a",
                job="win_job", interval=30.0, sample_interval=10.0, poster=fake_post,
            )
            # 第 1 拍（不足 3 样本）：m10/h1 为 None，cov 为 0
            tr._sample_once(now=t0)
            with mock.patch.object(LE.time, "time", return_value=t0):
                p1 = tr.build_payload(closing=False)
            self.assertIsNone(p1["gpus"][0]["m10"])
            self.assertIsNone(p1["gpus"][0]["h1"])
            self.assertEqual(p1["gpus"][0]["cov"], 0)
            self.assertEqual(p1["jobs"][0]["util_mean"], 70.0)
            self.assertEqual(p1["jobs"][0]["vram_peak"], 6000.0)
            self.assertEqual(p1["jobs"][0]["ram_peak"], 3.0)

            # 第 2、3 拍（间隔各 10s）：满 3 样本后输出真实 m10=80.0, h1=80.0, cov=20，峰值保留 9000 / 5.2
            tr._sample_once(now=t0 + 10.0)
            tr._sample_once(now=t0 + 20.0)
            with mock.patch.object(LE.time, "time", return_value=t0 + 20.0):
                p3 = tr.build_payload(closing=False)
            self.assertEqual(p3["gpus"][0]["m10"], 80.0)
            self.assertEqual(p3["gpus"][0]["h1"], 80.0)
            self.assertEqual(p3["gpus"][0]["cov"], 20)
            self.assertEqual(p3["jobs"][0]["util_mean"], 85.0)
            self.assertEqual(p3["jobs"][0]["vram_peak"], 9000.0)
            self.assertEqual(p3["jobs"][0]["ram_peak"], 5.2)

        # 模拟子进程已退出，nvidia-smi 返回 0.0：finish() 必须冻结退出前统计，绝不重采覆盖为 0.0
        zero_gpu = mock.Mock(return_value=[{"index": 0, "uuid": "GPU-0", "name": "Tesla T4", "util": 0.0, "mem_used": 0.0, "mem_total": 15360.0}])
        with mock.patch.object(LE, "collect_gpus", zero_gpu), \
                mock.patch.object(LE, "collect_mem", return_value={"used_gb": 0.5, "limit_gb": 12.7}), \
                mock.patch.object(LE, "collect_storage", return_value=[]):
            tr.finish(ok=True, rc=0)
        zero_gpu.assert_not_called()
        self.assertEqual(len(sent), 1)
        fin = sent[0]
        self.assertTrue(fin["closing"])
        self.assertEqual(fin["jobs"][0]["util_mean"], 85.0)
        self.assertEqual(fin["jobs"][0]["vram_peak"], 9000.0)
        self.assertEqual(fin["jobs"][0]["ram_peak"], 5.2)
        self.assertEqual(fin["gpus"][0]["m10"], 80.0)
        self.assertEqual(fin["gpus"][0]["util"], 90.0)

    def test_server_metrics_old_client_compat_gpu_mine_collect_busy_and_offline_series(self):
        """服务端兼容旧客户端不伪造 m10、透传真实滑窗与峰值、gpu_mine 计入运行中/终态、collect 补 hd['busy']、离线保留只读 series。"""
        t0 = 1_800_000_000.0
        # 1. 旧客户端（无 m10/h1/cov/util_mean/peak）：m10/h1 必须为 None，绝不伪造 10 分钟均值
        old_body = _sample_payload(host_id="colab-old", instance_id="inst-old", client_t=t0)
        EP.push(old_body, who="boss", t=t0)
        ov_old = EP.overview_hosts([{"id": "proj-a"}], {}, {}, t0 + 5)[0]
        e_old = next(h for h in ov_old if h["id"] == "colab-old")
        g_uuid_old = e_old["status"]["info"]["gpus"][0]["uuid"]
        self.assertIsNone(e_old["status"]["gpu_busy"][g_uuid_old]["m10"])
        self.assertIsNone(e_old["status"]["gpu_busy"][g_uuid_old]["h1"])
        self.assertEqual(e_old["status"]["gpu_busy"][g_uuid_old]["cov"], 0)

        # 2. 新客户端：带真实滑窗 m10/h1/cov 与运行期 util_mean/vram_peak/ram_peak
        new_body = _sample_payload(host_id="colab-new", instance_id="inst-new", client_t=t0)
        new_body["gpus"][0].update(util=92.0, m10=86.5, h1=84.0, cov=1200, mem_used=6144.0)
        new_body["jobs"][0].update(util_mean=83.0, vram_peak=9216.0, ram_peak=6.8)
        EP.push(new_body, who="boss", t=t0)
        ov = EP.overview_hosts([{"id": "proj-a"}], {}, {}, t0 + 10)[0]
        e_new = next(h for h in ov if h["id"] == "colab-new")
        g_uuid = e_new["status"]["info"]["gpus"][0]["uuid"]
        self.assertEqual(e_new["status"]["gpu_busy"][g_uuid]["m10"], 86.5)
        self.assertEqual(e_new["status"]["gpu_busy"][g_uuid]["h1"], 84.0)
        self.assertEqual(e_new["status"]["gpu_busy"][g_uuid]["cov"], 1200)
        run_use = e_new["status"]["running"][0]["use"]
        self.assertEqual(run_use["util_mean"], 83.0)
        self.assertEqual(run_use["vram_peak"], 9216.0)
        self.assertEqual(run_use["ram_peak"], 6.8)
        self.assertTrue(e_new.get("series"))
        self.assertEqual(e_new["busy"][0]["m10"], 86.5)

        # 运行中：collect.gpu_mine 应计入运行中临时主机任务
        gm_run = C.gpu_mine("proj-a", ["colab-new"], {"hosts": ov}, t0 + 10)
        self.assertIsNotNone(gm_run)
        self.assertEqual(gm_run["util"], 83.0)
        self.assertEqual(gm_run["n"], 1)

        # 项目采集：collect.build 临时主机分支必须透传 hd["busy"]
        cfg = PJ.load_cfg("proj-a")
        cfg["hosts"].append({"id": "colab-new", "label": "Colab T4 #1", "ephemeral": True, "ssh": None, "returned": None})
        cfg["queues"].append({"id": "ephemeral:colab-new", "host": "colab-new", "root": "ephemeral/colab-new",
                              "jobs": EP.EPHEMERAL_QUEUE, "type": "ephemeral", "discover": False, "reg": True, "reg_live": True,
                              "name": "临时 · Colab T4 #1"})
        probes = {"colab-new": EP.as_probe("colab-new", t0 + 10)}
        with mock.patch.object(C.time, "time", return_value=t0 + 10):
            snap = C.build(cfg, probes, Path(self.tmp.name) / "out_proj_a", glob_snap={"hosts": ov})
        hd = next(h for h in snap["hosts"] if h["id"] == "colab-new")
        self.assertIn("busy", hd)
        self.assertEqual(hd["busy"][0]["m10"], 86.5)

        # 3. 结束上报（即使退出瞬间 util=0.0，usage.jsonl 的 u 仍必须记录运行期 util_mean=83.0）
        fin_body = _sample_payload(host_id="colab-new", instance_id="inst-new", client_t=t0 + 60, closing=True)
        fin_body["gpus"][0].update(util=0.0, m10=86.5, h1=84.0, cov=1260, mem_used=0.0)
        fin_body["jobs"][0].update(status="done", end_ts=t0 + 60, rc=0, util_mean=83.0, vram_peak=9216.0, ram_peak=6.8)
        EP.push(fin_body, who="boss", t=t0 + 60)
        urows = _usage_rows("colab-new")
        self.assertEqual(len(urows), 1)
        self.assertEqual(urows[0]["u"], 83.0)
        self.assertEqual(urows[0]["vram_peak"], 9216.0)
        self.assertEqual(urows[0]["ram_peak"], 6.8)

        # 完成后离线保留期：gpu_mine 仍为 83.0；已结束的实例不再是主机（#677），只留结束记录，series 不追加新点
        sf = ST.state_dir() / "series" / "colab-new.jsonl"
        before_n = len(ST.load_rows(sf))
        ov_down, ov_ended = EP.overview_hosts([{"id": "proj-a"}], {}, {}, t0 + 120)
        self.assertFalse(any(h["id"] == "colab-new" for h in ov_down))
        e_down = next(h for h in ov_ended if h["id"] == "colab-new")
        self.assertTrue(e_down["released"])
        self.assertNotIn("series", e_down)
        self.assertEqual(len(ST.load_rows(sf)), before_n, "离线保留期不得追加 series 新行")
        gm_done = C.gpu_mine("proj-a", ["colab-new"], {"hosts": ov_down}, t0 + 120)
        self.assertIsNotNone(gm_done)
        self.assertEqual(gm_done["util"], 83.0)

    def test_cpu_sampler_short_dt_and_cgroup_limits(self):
        """_CpuSampler 避开极短 dt 假值；CPU/内存优先读容器 cgroup v2/v1 限额并兼容小数核配额。"""
        # 1. cgroup v2 CPU 配额（1.5 核）+ CPU 用量差分 + 极短 dt 保护
        cg2 = Path(self.tmp.name) / "cg2"
        cg2.mkdir()
        (cg2 / "cpu.max").write_text("150000 100000\n")
        (cg2 / "cpu.stat").write_text("usage_usec 1000000\n")
        (cg2 / "memory.max").write_text(str(8 * (1 << 30)))
        (cg2 / "memory.current").write_text(str(5 * (1 << 30)))
        (cg2 / "memory.stat").write_text(f"inactive_file {1 << 30}\n")

        with mock.patch.object(LE.os, "cpu_count", return_value=8), \
                mock.patch.object(LE, "_proc_meminfo", return_value={"MemTotal": 64 * (1 << 30), "MemAvailable": 32 * (1 << 30)}):
            self.assertEqual(LE.collect_cpu_count(str(cg2)), 1.5)
            mem = LE.collect_mem(str(cg2))
            self.assertEqual(mem, {"used_gb": 4.0, "limit_gb": 8.0})

            with mock.patch.object(LE.time, "monotonic", return_value=100.0):
                sampler = LE._CpuSampler(cg_root=str(cg2))
            # 极短 dt（0.05s）：返回 None 且不覆写基准
            (cg2 / "cpu.stat").write_text("usage_usec 1050000\n")
            self.assertIsNone(sampler.sample(now_mono=100.05))
            # 间隔 2.0s，累计用时增加 1.5s，配额 1.5 核 => 50.0%
            (cg2 / "cpu.stat").write_text("usage_usec 2500000\n")
            self.assertEqual(sampler.sample(now_mono=102.0), 50.0)

        # 2. cgroup v1 CPU 配额（2 核）+ 内存限额（扣除 total_inactive_file）
        cg1 = Path(self.tmp.name) / "cg1"
        (cg1 / "cpu").mkdir(parents=True)
        (cg1 / "cpuacct").mkdir(parents=True)
        (cg1 / "memory").mkdir(parents=True)
        (cg1 / "cpu" / "cpu.cfs_quota_us").write_text("200000\n")
        (cg1 / "cpu" / "cpu.cfs_period_us").write_text("100000\n")
        (cg1 / "cpuacct" / "cpuacct.usage").write_text(str(1_000_000_000))
        (cg1 / "memory" / "memory.limit_in_bytes").write_text(str(12 * (1 << 30)))
        (cg1 / "memory" / "memory.usage_in_bytes").write_text(str(7 * (1 << 30)))
        (cg1 / "memory" / "memory.stat").write_text(f"total_inactive_file {2 * (1 << 30)}\n")

        with mock.patch.object(LE.os, "cpu_count", return_value=16), \
                mock.patch.object(LE, "_proc_meminfo", return_value={"MemTotal": 64 * (1 << 30), "MemAvailable": 32 * (1 << 30)}):
            self.assertEqual(LE.collect_cpu_count(str(cg1)), 2.0)
            self.assertEqual(LE.collect_mem(str(cg1)), {"used_gb": 5.0, "limit_gb": 12.0})
            with mock.patch.object(LE.time, "monotonic", return_value=200.0):
                s1 = LE._CpuSampler(cg_root=str(cg1))
            (cg1 / "cpuacct" / "cpuacct.usage").write_text(str(3_000_000_000))  # +2s over 4s with 2 cores = 25%
            self.assertEqual(s1.sample(now_mono=204.0), 25.0)

        # 3. 服务端接受小数与极小正数 cgroup cpu_count（如 1.5 与 0.05），拒绝 <= 0
        t0 = 1_800_000_000.0
        body = _sample_payload(host_id="colab-frac", instance_id="inst-frac", client_t=t0)
        body["cpu_count"] = 1.5
        res, _ = EP.push(body, who="boss", t=t0)
        self.assertTrue(res["ok"])
        self.assertEqual(ST.load_json(EP._file("colab-frac"), {})["cpu_count"], 1.5)

        (cg2 / "cpu.max").write_text("5000 100000\n")
        with mock.patch.object(LE.os, "cpu_count", return_value=8):
            small_c = LE.collect_cpu_count(str(cg2))
        self.assertEqual(small_c, 0.05)
        body_small = _sample_payload(host_id="colab-small", instance_id="inst-small", client_t=t0)
        body_small["cpu_count"] = small_c
        res_s, _ = EP.push(body_small, who="boss", t=t0)
        self.assertTrue(res_s["ok"])
        self.assertEqual(ST.load_json(EP._file("colab-small"), {})["cpu_count"], 0.05)

        body_zero = _sample_payload(host_id="colab-zero", instance_id="inst-zero", client_t=t0)
        body_zero["cpu_count"] = 0.0
        with self.assertRaises(EP.EphemeralError) as cm:
            EP.push(body_zero, who="boss", t=t0)
        self.assertEqual(cm.exception.code, 400)


class EphemeralUsageSummaryTest(unittest.TestCase):
    """#395：_record_usage 附记 accel/cu_rate、历史无速率行兼容、7/30 天聚合与严格跨用户权限隔离。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.hosts_file = Path(self.tmp.name) / "hosts.toml"
        self.hosts_file.write_text("")
        env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(Path(self.tmp.name) / "state"),
            "LABMON_HOSTS": str(self.hosts_file),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
            "LABMON_LAN": "off",
        })
        env.start()
        self.addCleanup(env.stop)
        p_started = mock.patch.dict(DP.RUNNING, {"started": 0})
        p_started.start()
        self.addCleanup(p_started.stop)
        self.srv = FX.board(self, scopes=("read", "project"), name="boss", role="admin")
        self.base = f"http://127.0.0.1:{self.srv.server_port}"
        self.boss_tok = os.environ["LABMON_TOKEN"]
        self.amy_tok = FX.make_token("amy", role="user", scopes=("read", "project"))
        self.bob_tok = FX.make_token("bob", role="user", scopes=("read",))
        _reg_project("proj-a", "amy", "Amy 项目")
        _reg_project("proj-b", "boss", "Boss 项目")
        self.srv.sync()

    def _get(self, path: str, token: str | None = None):
        headers = {"Authorization": f"Bearer {token}"} if token is not None else {}
        req = urlreq.Request(self.base + path, headers=headers, method="GET")
        try:
            with urlreq.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read().decode("utf-8"))
        except urlerr.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def test_record_usage_writes_accel_and_cu_rate_and_aggregates(self):
        now = time.time()
        # 1) 终态上报写入 accel 与 cu_rate（proj-a，2 小时，T4，1.96 CU/hr）
        body_a = _sample_payload(
            host_id="colab-t4-a", label="Colab T4 A", instance_id="inst-a",
            project="proj-a", client_t=now, closing=True,
            jobs=[{
                "id": "job_done_a", "status": "done", "gpus": [0],
                "start_ts": now - 7200, "end_ts": now, "rc": 0,
            }],
        )
        body_a["accel"] = "T4"
        body_a["cu_rate"] = 1.96
        EP.push(body_a, who="amy", t=now)
        rows = _usage_rows("colab-t4-a")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0].get("accel"), "T4")
        self.assertAlmostEqual(rows[0].get("cu_rate"), 1.96, places=2)

        # 2) 手工补一条历史无 accel/cu_rate 的记录（10 天前，proj-a，1 小时，failed）
        old_end = now - 10 * 86400
        old_row = {
            "t": round(old_end), "s": round(old_end - 3600), "n": "legacy_fail",
            "p": "proj-a", "root": "ephemeral/colab-legacy", "queue": EP.EPHEMERAL_QUEUE,
            "g": ["g0"], "gi": [0], "st": "failed", "wait": 0.0, "ngpu": 1,
        }
        DB.keep_usage("colab-legacy", [old_row], keep_s=O.USAGE_KEEP_S, t=now)

        # 3) 非 ephemeral 队列的历史行不应被统计
        normal_row = {
            "t": round(now - 600), "s": round(now - 4200), "n": "srv_job",
            "p": "proj-a", "root": "/root/proj-a", "queue": "gpu.list",
            "g": ["g0"], "gi": [0], "st": "done", "wait": 0.0, "ngpu": 1,
        }
        DB.keep_usage("srv-a", [normal_row], keep_s=O.USAGE_KEEP_S, t=now)

        # 4) 当前运行中的临时主机实时任务（proj-a，已跑 0.5 小时，A100，6.0 CU/hr）
        body_live = _sample_payload(
            host_id="colab-a100-a", label="Colab A100", instance_id="inst-live",
            project="proj-a", client_t=now,
            jobs=[{
                "id": "job_run_a", "status": "running", "gpus": [0],
                "start_ts": now - 1800,
            }],
        )
        body_live["accel"] = "A100"
        body_live["cu_rate"] = 6.0
        EP.push(body_live, who="amy", t=now)

        # 5) 他人项目（proj-b）的临时主机记录，不应泄露给 amy 或 bob
        body_b = _sample_payload(
            host_id="colab-l4-b", label="Boss L4", instance_id="inst-b",
            project="proj-b", client_t=now, closing=True,
            jobs=[{
                "id": "job_boss", "status": "done", "gpus": [0],
                "start_ts": now - 3600, "end_ts": now, "rc": 0,
            }],
        )
        body_b["accel"] = "L4"
        body_b["cu_rate"] = 4.82
        EP.push(body_b, who="boss", t=now)

        # 校验 HTTP 鉴权与参数
        code, _ = self._get("/api/ephemeral/usage", token=None)
        self.assertEqual(code, 401)
        code, _ = self._get("/api/ephemeral/usage?days=14", token=self.amy_tok)
        self.assertEqual(code, 400)
        code, _ = self._get("/api/ephemeral/usage?days=abc", token=self.amy_tok)
        self.assertEqual(code, 400)

        # amy 近 7 天：仅含 proj-a 的 2h(T4) + 0.5h(A100 running)，不含 10 天前与 proj-b
        code, d7 = self._get("/api/ephemeral/usage?days=7", token=self.amy_tok)
        self.assertEqual(code, 200)
        self.assertEqual(d7["days"], 7)
        self.assertEqual(len(d7["daily"]), 7)
        self.assertAlmostEqual(d7["total_gpu_hours"], 2.5, delta=0.05)
        self.assertAlmostEqual(d7["total_cu"], 2.0 * 1.96 + 0.5 * 6.0, delta=0.1)
        self.assertAlmostEqual(d7["unrated_hours"], 0.0, delta=0.01)
        self.assertEqual(d7["jobs_done"], 1)
        self.assertEqual(d7["jobs_failed"], 0)
        self.assertEqual(d7["jobs_running"], 1)
        # #677：明细按规格，不按实例名；每个规格写明哪个项目用了多久、多少 CU，以及此刻在线几台
        self.assertNotIn("instances", d7)
        by_spec = {x["spec"]: x for x in d7["specs"]}
        self.assertEqual(set(by_spec), {"T4", "A100"})
        self.assertAlmostEqual(by_spec["T4"]["hours"], 2.0, delta=0.05)
        self.assertAlmostEqual(by_spec["T4"]["cu"], 2.0 * 1.96, delta=0.1)
        self.assertEqual(by_spec["T4"]["online"], 0)
        self.assertEqual(by_spec["A100"]["online"], 1)
        self.assertEqual([(p["id"], p["jobs"]) for p in by_spec["T4"]["projects"]], [("proj-a", 1)])
        self.assertAlmostEqual(by_spec["T4"]["projects"][0]["cu"], 2.0 * 1.96, delta=0.1)
        self.assertEqual(d7["specs"][0]["spec"], "T4", "按 CU 从多到少排")

        # amy 近 30 天：包含 10 天前无速率的 legacy_fail（1h 计入 unrated_hours，不瞎估 CU）
        code, d30 = self._get("/api/ephemeral/usage?days=30", token=self.amy_tok)
        self.assertEqual(code, 200)
        self.assertEqual(d30["days"], 30)
        self.assertEqual(len(d30["daily"]), 30)
        self.assertAlmostEqual(d30["total_gpu_hours"], 3.5, delta=0.05)
        self.assertAlmostEqual(d30["total_cu"], 2.0 * 1.96 + 0.5 * 6.0, delta=0.1)
        self.assertAlmostEqual(d30["unrated_hours"], 1.0, delta=0.02)
        self.assertEqual(d30["jobs_done"], 1)
        self.assertEqual(d30["jobs_failed"], 1)
        self.assertEqual(d30["jobs_running"], 1)
        self.assertEqual({x["spec"] for x in d30["specs"]}, {"T4", "A100", EP.SPEC_UNKNOWN})

        # bob 无项目：严格为空，绝不泄露 proj-a / proj-b
        code, dbob = self._get("/api/ephemeral/usage?days=30", token=self.bob_tok)
        self.assertEqual(code, 200)
        self.assertEqual(dbob["total_gpu_hours"], 0.0)
        self.assertEqual(dbob["specs"], [])

        # #479：管理员 boss 的 Colab 用量统计仅汇总本人/无主项目（proj-b），绝不混入 amy 的 proj-a
        code, dboss = self._get("/api/ephemeral/usage?days=7", token=self.boss_tok)
        self.assertEqual(code, 200)
        self.assertAlmostEqual(dboss["total_gpu_hours"], 1.0, delta=0.05)
        self.assertEqual({x["spec"] for x in dboss["specs"]}, {"L4"})
        self.assertEqual([p["id"] for p in dboss["specs"][0]["projects"]], ["proj-b"])

    def test_cpu_only_zero_gpu_hours_concurrent_cu_union_and_dst_boundary(self):
        """Codex P2 回归：纯 CPU 保留 0 GPU 卡时、同实例并发任务按并集计 CU 不重复计费、跨夏令时自然日边界准确。"""
        now = time.time()
        # 1) 纯 CPU 任务（gpus=[]，运行时长 1 小时，速率 0.5 CU/hr）：任务数=1，GPU 卡时=0，CU=0.5
        body_cpu = _sample_payload(
            host_id="colab-cpu-1", label="Colab CPU", instance_id="inst-cpu",
            project="proj-a", client_t=now, closing=True,
            jobs=[{"id": "cpu_job", "status": "done", "gpus": [], "start_ts": now - 3600, "end_ts": now, "rc": 0}],
        )
        body_cpu["gpus"] = []
        body_cpu["accel"] = "CPU"
        body_cpu["cu_rate"] = 0.5
        EP.push(body_cpu, who="amy", t=now)

        # 2) 同实例两个时间重叠的 1 小时任务（速率 1.96 CU/hr）：CU 应按 1h 并集估算 1.96，而非 3.92
        body_ov = _sample_payload(
            host_id="colab-t4-ov", label="Colab T4 OV", instance_id="inst-ov",
            project="proj-a", client_t=now, closing=True,
            jobs=[
                {"id": "ov_1", "status": "done", "gpus": [0], "start_ts": now - 3600, "end_ts": now, "rc": 0},
                {"id": "ov_2", "status": "done", "gpus": [0], "start_ts": now - 3600, "end_ts": now, "rc": 0},
            ],
        )
        body_ov["accel"] = "T4"
        body_ov["cu_rate"] = 1.96
        EP.push(body_ov, who="amy", t=now)

        code, res = self._get("/api/ephemeral/usage?days=7", token=self.amy_tok)
        self.assertEqual(code, 200)
        by_spec = {x["spec"]: x for x in res["specs"]}
        self.assertEqual(by_spec["CPU"]["gpu_hours"], 0.0)
        self.assertAlmostEqual(by_spec["CPU"]["hours"], 1.0, delta=0.02, msg="纯 CPU 卡时为 0、时长照计")
        self.assertEqual(by_spec["CPU"]["jobs_done"], 1)
        self.assertAlmostEqual(by_spec["CPU"]["cu"], 0.5, delta=0.02)
        self.assertEqual(by_spec["T4"]["jobs_done"], 2)
        self.assertAlmostEqual(by_spec["T4"]["cu"], 1.96, delta=0.05)
        self.assertAlmostEqual(by_spec["T4"]["hours"], 1.0, delta=0.02, msg="同实例并发任务时长按并集")

        # 3) 跨夏令时切换（America/New_York 2026-11-01 回拨 1 小时）：10-31 当地 00:10–00:40 必须落在 2026-10-31
        old_tz = os.environ.get("TZ")
        try:
            os.environ["TZ"] = "America/New_York"
            if hasattr(time, "tzset"):
                time.tzset()
            import datetime as _dt
            t_now = _dt.datetime(2026, 11, 2, 12, 0, 0).timestamp()
            t_s = _dt.datetime(2026, 10, 31, 0, 10, 0).timestamp()
            t_e = _dt.datetime(2026, 10, 31, 0, 40, 0).timestamp()
            DB.keep_usage(
                "colab-dst",
                [{"t": round(t_e), "s": round(t_s), "n": "dst_job", "p": "proj-a",
                  "root": "ephemeral/colab-dst", "queue": EP.EPHEMERAL_QUEUE,
                  "g": ["g0"], "gi": [0], "st": "done", "wait": 0.0, "ngpu": 1, "accel": "T4", "cu_rate": 2.0}],
                keep_s=O.USAGE_KEEP_S, t=t_now,
            )
            ident = U.Ident(name="amy", role="user", scopes=("read",), via="token", key="k")
            dst_res = EP.usage_summary(ident, days=7, now=t_now)
            day_map = {d["date"]: d for d in dst_res["daily"]}
            self.assertAlmostEqual(day_map["2026-10-31"]["gpu_hours"], 0.5, delta=0.02)
            self.assertEqual(day_map["2026-10-30"]["gpu_hours"], 0.0)
        finally:
            if old_tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = old_tz
            if hasattr(time, "tzset"):
                time.tzset()

    def test_spec_grouping_high_ram_merge_and_projects_split_677(self):
        """#677：规格 = accel + 高内存后缀（唯一实现 spec_of）；用量行记 mem_gb；缺内存的旧行按同 accel 已知行归组；同规格多项目分开记。"""
        self.assertEqual(EP.spec_of("L4", 53.0), "L4 高内存")
        self.assertEqual(EP.spec_of(" A100 ", EP.HIGH_RAM_GB), "A100 高内存")
        self.assertEqual(EP.spec_of("L4", 22.5), "L4")
        self.assertEqual(EP.spec_of("T4"), "T4")
        self.assertEqual(EP.spec_of("", None), EP.SPEC_UNKNOWN)
        self.assertEqual(EP.rec_spec({"accel": "T4", "mem": {"limit_gb": 12.7}}), "T4")
        self.assertEqual(EP.rec_spec({"accel": "L4", "mem": {"limit_gb": 0}}), "L4")
        self.assertEqual(EP.spec_of("  TPU   v2 "), "TPU v2", "空白合一")
        self.assertEqual(EP.spec_of("NVIDIA A100-SXM4-40GB"), "A100-SXM4-40GB", "去掉厂商前缀")
        self.assertEqual(EP.rec_spec({"gpus": [{"name": "Tesla T4"}]}), "T4", "没报 accel 的旧客户端取首卡型号（#674 的口径收到后端）")
        self.assertEqual(EP.rec_spec({"accel": "", "gpus": []}), EP.SPEC_UNKNOWN)
        _reg_project("proj-c", "amy", "Amy 另一个项目")
        now = time.time()

        def push(hid, pid, accel, mem_gb, h, who="amy", closing=True, rate=4.82):
            jobs = [{"id": f"{hid}_job", "status": "done" if closing else "running", "gpus": [0], "start_ts": now - h * 3600,
                     **({"end_ts": now, "rc": 0} if closing else {})}]
            body = _sample_payload(host_id=hid, instance_id="i-" + hid, project=pid, client_t=now, closing=closing, jobs=jobs)
            body["accel"], body["cu_rate"] = accel, rate
            body["mem"] = {"used_gb": 3.0, "limit_gb": mem_gb}
            EP.push(body, who=who, t=now)

        push("colab-l4-x", "proj-a", "L4", 53.0, 1.0)
        push("colab-l4-y", "proj-c", "L4", 53.0, 2.0)
        self.assertEqual(_usage_rows("colab-l4-x")[0].get("mem_gb"), 53.0, "用量行要记实例内存上限，事后才分得出高内存")
        push("colab-a100-hi", "proj-a", "A100", 83.5, 1.0, rate=11.77)
        push("colab-a100-lo", "proj-a", "A100", 40.0 - 0.1, 1.0, rate=11.77)
        push("colab-l4-live", "proj-c", "L4", 53.0, 0.5, closing=False)
        # #677 前的旧用量行没有 mem_gb：L4 已知行全是高内存 → 并入「L4 高内存」；A100 有高有低 → 归不带后缀的「A100」
        for hid, accel in (("colab-l4-old", "L4"), ("colab-a100-old", "A100")):
            DB.keep_usage(hid, [{"t": round(now - 60), "s": round(now - 3660), "n": hid + "_job", "p": "proj-a",
                                 "root": "ephemeral/" + hid, "queue": EP.EPHEMERAL_QUEUE, "g": ["g0"], "gi": [0],
                                 "st": "done", "wait": 0.0, "ngpu": 1, "accel": accel, "cu_rate": 4.82}],
                          keep_s=O.USAGE_KEEP_S, t=now)

        amy = U.Ident(name="amy", role="user", scopes=("read",), via="token", key="k")
        res = EP.usage_summary(amy, days=7, now=now + 1)
        by = {x["spec"]: x for x in res["specs"]}
        self.assertEqual(set(by), {"L4 高内存", "A100 高内存", "A100"})
        l4 = by["L4 高内存"]
        self.assertEqual(l4["online"], 1, "在线台数按规格数")
        self.assertAlmostEqual(l4["hours"], 1.0 + 2.0 + 0.5 + 1.0, delta=0.05)
        projs = {p["id"]: p for p in l4["projects"]}
        self.assertEqual(set(projs), {"proj-a", "proj-c"}, "同一规格被两个项目用，分开记")
        self.assertAlmostEqual(projs["proj-a"]["hours"], 2.0, delta=0.05, msg="proj-a：新行 1h + 并入的旧行 1h")
        self.assertAlmostEqual(projs["proj-c"]["hours"], 2.5, delta=0.05)
        self.assertAlmostEqual(projs["proj-c"]["cu"], 2.5 * 4.82, delta=0.1)
        self.assertEqual(l4["projects"][0]["id"], "proj-c", "项目按 CU 从多到少")
        self.assertAlmostEqual(by["A100"]["hours"], 2.0, delta=0.05, msg="A100：低内存那台 + 缺内存的旧行")
        self.assertAlmostEqual(by["A100 高内存"]["hours"], 1.0, delta=0.05)
        self.assertAlmostEqual(res["total_hours"], sum(x["hours"] for x in res["specs"]), delta=0.02)

        # 在线主机条目与项目快照都带 spec（前端 ephemeralSpec 只读这个字段，不再按 GPU 名推）
        hosts, ended = EP.overview_hosts([{"id": "proj-a"}, {"id": "proj-c"}], {}, {}, now + 1)
        self.assertEqual({h["id"]: h["spec"] for h in hosts}, {"colab-l4-live": "L4 高内存"})
        self.assertEqual({e["id"]: e["spec"] for e in ended}["colab-a100-lo"], "A100")
        self.assertTrue(all(e["released"] and e["error"] is None for e in ended))

    def test_no_accel_client_groups_by_first_gpu_everywhere_677(self):
        """Codex P2（#682）：旧客户端只报 gpus[].name、不报 accel 时，在线台数、实时任务与终态用量行都按首卡型号归同一规格，不拆出「未知规格」。"""
        now = time.time()
        live = _sample_payload(host_id="colab-noacc-live", instance_id="i-live", project="proj-a", client_t=now,
                               jobs=[{"id": "na_run", "status": "running", "gpus": [0], "start_ts": now - 1800}])
        done = _sample_payload(host_id="colab-noacc-done", instance_id="i-done", project="proj-a", client_t=now, closing=True,
                               jobs=[{"id": "na_done", "status": "done", "gpus": [0], "start_ts": now - 3600, "end_ts": now, "rc": 0}])
        for b in (live, done):
            self.assertNotIn("accel", b)
            EP.push(b, who="amy", t=now)
        self.assertEqual(_usage_rows("colab-noacc-done")[0].get("accel"), "Tesla T4", "终态用量行保留首卡型号")
        amy = U.Ident(name="amy", role="user", scopes=("read",), via="token", key="k")
        res = EP.usage_summary(amy, days=7, now=now + 1)
        self.assertEqual([x["spec"] for x in res["specs"]], ["T4"])
        t4 = res["specs"][0]
        self.assertEqual(t4["online"], 1)
        self.assertAlmostEqual(t4["hours"], 1.5, delta=0.05, msg="在线实例的实时任务与已结束实例的用量都记在 T4 下")

    def test_view_filters_ended_records_by_project_677(self):
        """#677：快照 ephemeral_ended 按看的人可见项目投影——普通用户只见本人项目，管理员只见本人/无主项目。"""
        snap = {"generated": time.time(), "hosts": [], "projects": [],
                "ephemeral_ended": [{"id": "e-a", "project": "proj-a", "spec": "T4"}, {"id": "e-b", "project": "proj-b", "spec": "L4"},
                                    "坏记录", {"id": "e-x", "project": None}]}
        amy = U.Ident(name="amy", role="user", scopes=("read",), via="token", key="k")
        boss = U.Ident(name="boss", role="admin", scopes=("read", "admin"), via="token", key="k2")
        bob = U.Ident(name="bob", role="user", scopes=("read",), via="token", key="k3")
        self.assertEqual([e["id"] for e in U.view(amy, snap)["ephemeral_ended"]], ["e-a"])
        self.assertEqual([e["id"] for e in U.view(boss, snap)["ephemeral_ended"]], ["e-b"])
        self.assertEqual(U.view(bob, snap)["ephemeral_ended"], [])

    def test_colab_view_read_path_never_takes_flock_and_invalidates(self):
        """#518：ephemeral.colab_view() 与 colab_sig() 读路径彻底脱离 flock(LOCK_EX)，并随文件增删改实时失效。"""
        # 1) 未用过 Colab 的用户：mock fcntl.flock 抛错，验证 colab_view / colab_sig 全程零 flock
        with mock.patch.object(EP.fcntl, "flock", side_effect=AssertionError("读路径绝不可拿 flock")):
            self.assertIsNone(EP.colab_view("amy"))
            sig0 = EP.colab_sig("amy")
            self.assertIsInstance(sig0, tuple)

        # 2) 写路径（push）正常持锁写入一台归属 proj-a（amy）的 Colab 主机后，读路径无锁立即可见且 colab_sig 变化
        EP.push(_sample_payload(host_id="colab-amy-1", instance_id="inst-a1", project="proj-a"), who="amy", who_role="user", t=1700001000.0)
        with mock.patch.object(EP.fcntl, "flock", side_effect=AssertionError("读路径绝不可拿 flock")):
            sig1 = EP.colab_sig("amy")
            self.assertNotEqual(sig1, sig0)
            v = EP.colab_view("amy")
            self.assertIsNotNone(v)
            # 修改返回值不得污染 get_colab 缓存
            v["balance"] = 9999.0
            self.assertIsNone(EP.get_colab("amy")["balance"])

        # 3) save_colab 保存个人额度后，无锁读取立即可见且签名切换为 ("file", sig)
        EP.save_colab("amy", {"balance": 42.5, "rate": 1.25}, t=1700001010.0)
        with mock.patch.object(EP.fcntl, "flock", side_effect=AssertionError("读路径绝不可拿 flock")):
            sig2 = EP.colab_sig("amy")
            self.assertEqual(sig2[0], "file")
            self.assertEqual(EP.colab_view("amy")["balance"], 42.5)


class EphemeralAttachAndSyncHintTest(unittest.TestCase):
    """#533：labmon_ephemeral.py attach 子命令补挂在跑进程、/proc 防 PID 复用、日志追读与 labmon colab sync 只读提示。"""

    def test_attach_and_run_share_common_cli_args(self):
        """run 与 attach 复用唯一公共参数定义，且 attach 校验非法或不存在的 --pid 不发虚假心跳。"""
        ap = LE.build_parser()
        sub_actions = [a for a in ap._actions if getattr(a, "choices", None)]
        self.assertEqual(len(sub_actions), 1)
        choices = sub_actions[0].choices
        self.assertIn("run", choices)
        self.assertIn("attach", choices)

        def _opt_map(parser):
            out = {}
            for act in parser._actions:
                if act.dest == "help":
                    continue
                for opt in act.option_strings:
                    out[opt] = (act.dest, act.default, act.required)
            return out

        run_opts = _opt_map(choices["run"])
        att_opts = _opt_map(choices["attach"])
        self.assertIn("--log-file", run_opts)
        self.assertNotIn("--log-file", att_opts)
        self.assertIn("--fail-grace", run_opts)
        self.assertNotIn("--fail-grace", att_opts)
        self.assertIn("--pid", att_opts)
        self.assertIn("--log", att_opts)
        self.assertNotIn("--pid", run_opts)
        self.assertNotIn("--log", run_opts)

        run_common = {k: v for k, v in run_opts.items() if k not in ("--log-file", "--fail-grace")}
        att_common = {k: v for k, v in att_opts.items() if k not in ("--pid", "--log")}
        self.assertEqual(run_common, att_common)
        for required_common in (
            "--url", "--project", "--host-id", "--job", "--token", "--ca", "--est",
            "--cu-rate", "--drive-root", "--artifact-dir", "--unassign", "--unassign-delay", "--grace",
        ):
            self.assertIn(required_common, att_common)

        # attach 参数解析
        parsed = ap.parse_args([
            "attach",
            "--pid", "12345",
            "--log", "/tmp/demo.log",
            "--url", "https://edge.example.com",
            "--url", "https://main.example.com",
            "--project", "proj-a",
            "--host-id", "colab-l4-01",
            "--job", "exp1_s0",
            "--est", "90",
            "--cu-rate", "4.82",
            "--unassign-delay", "300",
            "--grace", "20",
        ])
        self.assertEqual(parsed.sub, "attach")
        self.assertEqual(parsed.pid, 12345)
        self.assertEqual(parsed.log, "/tmp/demo.log")
        self.assertEqual(parsed.url, ["https://edge.example.com", "https://main.example.com"])
        self.assertEqual(parsed.project, "proj-a")
        self.assertEqual(parsed.host_id, "colab-l4-01")
        self.assertEqual(parsed.job, "exp1_s0")
        self.assertEqual(parsed.est, 90.0)
        self.assertEqual(parsed.cu_rate, 4.82)
        self.assertEqual(parsed.unassign_delay, 300.0)
        self.assertEqual(parsed.grace, 20.0)

        # 非法 PID（0 / 负数）被 argparse 拦截退出码 2
        with mock.patch("sys.stderr", io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                LE.main(["attach", "--pid", "0", "--url", "http://127.0.0.1:9", "--token", "lm_t", "--project", "p", "--job", "j"])
            self.assertEqual(cm.exception.code, 2)

        # 不存在的 PID 启动即拒绝退出码 2，且绝不发任何心跳
        pushed: list[dict] = []
        with mock.patch.object(LE, "post_push", side_effect=lambda *a, **kw: (pushed.append(a[2]), (200, {"ok": True}))[1]), \
                mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "_pid_alive_kill", return_value=False), \
                mock.patch.object(LE, "_proc_root", return_value="/nonexistent-proc-for-test"), \
                mock.patch("sys.stderr", io.StringIO()) as err_buf:
            rc = LE.main([
                "attach", "--pid", "999999",
                "--url", "http://127.0.0.1:9", "--token", "lm_t",
                "--project", "proj-a", "--job", "exp1",
            ])
        self.assertEqual(rc, 2)
        self.assertEqual(pushed, [])
        self.assertIn("不存在或已退出", err_buf.getvalue())

    def test_proc_stat_parsing_zombie_and_pid_reuse_guard(self):
        """Linux /proc/<pid>/stat 解析（含空格与括号进程名）、僵尸态 Z 与 PID 复用防误判及防误杀。"""
        def _stat_line(pid: int, comm: str, state: str, starttime: int) -> str:
            # 字段 3..21 共 19 个字段，第 22 字段为 starttime
            mid = [state, "1", str(pid), str(pid), "0", "-1", "4194304",
                   "10", "0", "0", "0", "5", "2", "0", "0", "20", "0", "1", "0"]
            return f"{pid} ({comm}) " + " ".join(mid) + f" {starttime} 1024 10 0\n"

        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td) / "4321"
            pdir.mkdir()
            stat_f = pdir / "stat"
            # 1) 进程名含空格与嵌套括号
            stat_f.write_text(_stat_line(4321, "python3 (train) v1", "S", 987654), encoding="utf-8")
            self.assertEqual(LE._read_proc_stat(4321, proc_root=td), ("S", 987654))
            self.assertTrue(LE._is_target_alive(4321, 987654, proc_root=td))

            # 2) 僵尸态 Z 判定为已退出，且启动时拒绝补挂
            stat_f.write_text(_stat_line(4321, "python3 (train) v1", "Z", 987654), encoding="utf-8")
            self.assertFalse(LE._is_target_alive(4321, 987654, proc_root=td))
            with mock.patch.object(LE, "collect_gpus", return_value=[]):
                tr_z = LE.EphemeralTracker(
                    url="http://127.0.0.1:9", token="lm_t", project="proj-a",
                    host_id="colab-z", job="z_job", interval=999,
                    poster=lambda *a, **kw: (200, {"ok": True}),
                )
                with self.assertRaises(RuntimeError) as cm:
                    LE.attach_process(4321, tr_z, proc_root=td)
                self.assertIn("已退出", str(cm.exception))

            # 3) PID 复用（starttime 变化）：判定退出，且 _signal_attached 绝不向新进程发信号
            stat_f.write_text(_stat_line(4321, "new-proc", "R", 999999), encoding="utf-8")
            self.assertFalse(LE._is_target_alive(4321, 987654, proc_root=td))
            with mock.patch.object(os, "kill") as mk, mock.patch.object(os, "killpg") as mkg:
                self.assertFalse(LE._signal_attached(4321, signal.SIGTERM, 987654, proc_root=td))
                mk.assert_not_called()
                mkg.assert_not_called()

            # 4) 运行期发生 PID 复用：attach_process 立即识别原进程已结束并正常收尾上报
            stat_f.write_text(_stat_line(4321, "train.py", "R", 111222), encoding="utf-8")
            sent: list[dict] = []

            def fake_post(url, token, body, timeout=15.0):
                sent.append(json.loads(json.dumps(body)))
                return 200, {"ok": True, "warnings": []}

            def _reuse_soon():
                time.sleep(0.15)
                stat_f.write_text(_stat_line(4321, "other-proc", "R", 333444), encoding="utf-8")

            th = threading.Thread(target=_reuse_soon, daemon=True)
            th.start()
            with mock.patch.object(LE, "collect_gpus", return_value=[]), mock.patch("sys.stderr", io.StringIO()):
                tr_r = LE.EphemeralTracker(
                    url="http://127.0.0.1:9", token="lm_t", project="proj-a",
                    host_id="colab-reuse", job="reuse_job", interval=999, poster=fake_post,
                )
                rc = LE.attach_process(4321, tr_r, poll_interval=0.05, proc_root=td)
            th.join(timeout=2.0)
            self.assertEqual(rc, 0)
            self.assertTrue(sent[-1]["closing"])
            self.assertEqual(sent[-1]["jobs"][0]["status"], "done")

    def test_attach_real_process_log_tail_32k_incremental_truncate_and_rotate(self):
        """真实子进程补挂：启动预读末尾 32 KiB 恢复 PROGRESS、增量追读、截断与轮转回退及自然退出收尾。"""
        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / "train.log"
            rot_tmp = Path(td) / "train.log.new"
            # 构造 > 36 KiB 历史日志：超出 32 KiB 窗口的旧 PROGRESS 与窗口内的 PROGRESS 25/100
            prefix = "PROGRESS 1/100 too_old_ignored\n" + ("pad-line-0123456789\n" * 2000)
            self.assertGreater(len(prefix.encode("utf-8")), LE.ATTACH_LOG_TAIL_BYTES)
            log_path.write_text(prefix + "PROGRESS 25/100 recovered_before_attach\n", encoding="utf-8")

            # 启动独立会话的真实子进程：逐步追加、截断重写、原子轮转后自然退出
            script = (
                "import os, pathlib, time\n"
                f"p = pathlib.Path({str(log_path)!r})\n"
                f"t = pathlib.Path({str(rot_tmp)!r})\n"
                "time.sleep(0.18)\n"
                "with p.open('a', encoding='utf-8') as f:\n"
                "    f.write('PROGRESS 50/100 incremental_step\\n')\n"
                "    f.flush()\n"
                "time.sleep(0.18)\n"
                "with p.open('w', encoding='utf-8') as f:\n"
                "    f.write('PROGRESS 75/100 after_truncate\\n')\n"
                "    f.flush()\n"
                "time.sleep(0.18)\n"
                "t.write_text('PROGRESS 100/100 after_rotate\\n', encoding='utf-8')\n"
                "os.replace(t, p)\n"
                "time.sleep(0.12)\n"
            )
            proc = subprocess.Popen([sys.executable, "-c", script], start_new_session=True)
            reaper = threading.Thread(target=proc.wait, daemon=True)
            reaper.start()
            self.addCleanup(lambda: (proc.kill() if proc.poll() is None else None, reaper.join(timeout=2.0)))

            sent: list[dict] = []

            def fake_post(url, token, body, timeout=15.0):
                sent.append(json.loads(json.dumps(body)))
                return 200, {"ok": True, "warnings": []}

            err_buf = io.StringIO()
            with mock.patch.object(LE, "collect_gpus", return_value=[]), mock.patch("sys.stderr", err_buf):
                tr = LE.EphemeralTracker(
                    url="http://127.0.0.1:9", token="lm_t", project="proj-a",
                    host_id="colab-att", job="att_s1", interval=999,
                    artifact_dir="/content/work/runs/att_s1", poster=fake_post,
                )
                rc = LE.attach_process(proc.pid, tr, log_file=str(log_path), poll_interval=0.05)

            reaper.join(timeout=2.0)
            self.assertEqual(rc, 0)
            self.assertGreaterEqual(len(sent), 2)
            # 首跳心跳已携带预读 32 KiB 恢复的 [25, 100]（而非超窗旧值或 None）
            self.assertEqual(sent[0]["jobs"][0]["status"], "running")
            self.assertEqual(sent[0]["jobs"][0]["progress"], [25, 100])
            # 终态心跳反映轮转后最终进度与尾行，并注明非子进程无退出码边界
            last = sent[-1]
            self.assertTrue(last["closing"])
            self.assertTrue(last["released"])
            self.assertIn("非子进程无退出码", last.get("release_reason") or "")
            self.assertEqual(last["jobs"][0]["status"], "done")
            self.assertEqual(last["jobs"][0]["rc"], 0)
            self.assertEqual(last["jobs"][0]["progress"], [100, 100])
            self.assertEqual(last["jobs"][0]["last_line"], "PROGRESS 100/100 after_rotate")
            self.assertIn("无法获取非子进程的真实退出码", err_buf.getvalue())

            # 补充验证：无 --log 且启动时日志尚未创建随后创建的场景
            delayed_log = Path(td) / "delayed.log"
            script2 = (
                "import pathlib, time\n"
                f"p = pathlib.Path({str(delayed_log)!r})\n"
                "time.sleep(0.15)\n"
                "p.write_text('PROGRESS 3/3 created_later', encoding='utf-8')\n"
                "time.sleep(0.12)\n"
            )
            proc2 = subprocess.Popen([sys.executable, "-c", script2], start_new_session=True)
            reaper2 = threading.Thread(target=proc2.wait, daemon=True)
            reaper2.start()
            self.addCleanup(lambda: (proc2.kill() if proc2.poll() is None else None, reaper2.join(timeout=2.0)))
            sent.clear()
            with mock.patch.object(LE, "collect_gpus", return_value=[]), mock.patch("sys.stderr", io.StringIO()):
                tr2 = LE.EphemeralTracker(
                    url="http://127.0.0.1:9", token="lm_t", project="proj-a",
                    host_id="colab-att2", job="att_s2", interval=999, poster=fake_post,
                )
                rc2 = LE.attach_process(proc2.pid, tr2, log_file=str(delayed_log), poll_interval=0.05)
            reaper2.join(timeout=2.0)
            self.assertEqual(rc2, 0)
            self.assertEqual(sent[-1]["jobs"][0]["progress"], [3, 3])
            self.assertEqual(sent[-1]["jobs"][0]["last_line"], "PROGRESS 3/3 created_later")

    def test_attach_remote_stop_safe_signaling_grace_kill_and_unassign(self):
        """远程 stop：独立进程组首进程走 killpg、忽略 SIGTERM 经 grace 强杀并 unassign；非首进程/同组仅 kill(pid) 不误杀宿主。"""
        # 1) 信号安全护栏：非进程组首进程（宿主 Jupyter/shell 同组）绝不调用 os.killpg
        with mock.patch.object(LE, "_is_target_alive", return_value=True), \
                mock.patch.object(os, "getpgid", side_effect=lambda p: 1000 if p == 2000 else 1000), \
                mock.patch.object(os, "kill") as mk, \
                mock.patch.object(os, "killpg") as mkg:
            self.assertTrue(LE._signal_attached(2000, signal.SIGTERM, None))
            mk.assert_called_once_with(2000, signal.SIGTERM)
            mkg.assert_not_called()

        # 目标恰好是进程组首进程但与 attach 自身同组时，同样只 kill(pid) 不自杀
        with mock.patch.object(LE, "_is_target_alive", return_value=True), \
                mock.patch.object(os, "getpgid", side_effect=lambda p: 2000), \
                mock.patch.object(os, "kill") as mk, \
                mock.patch.object(os, "killpg") as mkg:
            self.assertTrue(LE._signal_attached(2000, signal.SIGTERM, None))
            mk.assert_called_once_with(2000, signal.SIGTERM)
            mkg.assert_not_called()

        # 目标是独立进程组首进程（pgid == pid != my_pgid）时，走 killpg 清理整棵训练子进程树
        with mock.patch.object(LE, "_is_target_alive", return_value=True), \
                mock.patch.object(os, "getpgid", side_effect=lambda p: 3000 if p == 3000 else 1000), \
                mock.patch.object(os, "kill") as mk, \
                mock.patch.object(os, "killpg") as mkg:
            self.assertTrue(LE._signal_attached(3000, signal.SIGTERM, None))
            mkg.assert_called_once_with(3000, signal.SIGTERM)
            mk.assert_not_called()

        # 2) 真实独立进程组首进程忽略 SIGTERM：收到远程 stop 后 grace 到期 SIGKILL，上报 failed 并 unassign
        proc = subprocess.Popen(
            [
                sys.executable, "-c",
                "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
                "print('ready', flush=True); time.sleep(30)",
            ],
            stdout=subprocess.PIPE,
            text=True,
            start_new_session=True,
        )
        assert proc.stdout is not None
        self.assertEqual(proc.stdout.readline().strip(), "ready")
        proc.stdout.close()
        reaper = threading.Thread(target=proc.wait, daemon=True)
        reaper.start()
        self.addCleanup(lambda: (proc.kill() if proc.poll() is None else None, reaper.join(timeout=2.0)))

        sent: list[dict] = []

        def stop_post(url, token, body, timeout=15.0):
            sent.append(json.loads(json.dumps(body)))
            if not body.get("closing"):
                return 200, {"ok": True, "action": "stop", "warnings": []}
            return 200, {"ok": True, "warnings": []}

        t0 = time.monotonic()
        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", return_value=True) as munassign, \
                mock.patch("sys.stderr", io.StringIO()):
            tr = LE.EphemeralTracker(
                url="http://127.0.0.1:9", token="lm_t", project="proj-a",
                host_id="colab-stop", job="stop_s1", interval=999,
                unassign_delay=60.0, poster=stop_post,
            )
            rc = LE.attach_process(proc.pid, tr, grace_s=0.15, poll_interval=0.05)
        elapsed = time.monotonic() - t0
        reaper.join(timeout=2.0)
        self.assertLess(elapsed, 3.0, f"忽略 SIGTERM 的补挂进程未在宽限期被强杀：elapsed={elapsed:.2f}s")
        self.assertEqual(rc, 137)
        self.assertTrue(sent[-1]["closing"])
        self.assertEqual(sent[-1]["jobs"][0]["status"], "failed")
        self.assertEqual(sent[-1]["jobs"][0]["rc"], 137)
        self.assertEqual(sent[-1].get("release_reason"), "看板远程停止并释放")
        # 远程 stop 跳过 unassign_delay 并立即调用 unassign_runtime
        munassign.assert_called_once()

        # 3) 本地 SIGINT 脱离监控：不杀目标外部进程、不触发 unassign
        proc_keep = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"], start_new_session=True)
        self.addCleanup(lambda: (proc_keep.kill() if proc_keep.poll() is None else None, proc_keep.wait()))
        sent.clear()

        def _send_int():
            time.sleep(0.15)
            os.kill(os.getpid(), signal.SIGINT)

        th_int = threading.Thread(target=_send_int, daemon=True)
        th_int.start()
        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", return_value=True) as munassign2, \
                mock.patch("sys.stderr", io.StringIO()) as err_buf:
            tr_det = LE.EphemeralTracker(
                url="http://127.0.0.1:9", token="lm_t", project="proj-a",
                host_id="colab-det", job="det_s1", interval=999, unassign=True,
                poster=lambda u, t, b, timeout=15.0: (sent.append(b), (200, {"ok": True, "warnings": []}))[1],
            )
            rc_det = LE.attach_process(proc_keep.pid, tr_det, poll_interval=0.05)
        th_int.join(timeout=2.0)
        self.assertEqual(rc_det, 128 + signal.SIGINT)
        self.assertIsNone(proc_keep.poll(), "本地中断 attach 绝不可误杀外部目标进程")
        munassign2.assert_not_called()
        self.assertIn("未终止目标进程", err_buf.getvalue())
        proc_keep.terminate()
        proc_keep.wait(timeout=2.0)

    def test_attach_remote_stop_waits_for_pgroup_children_and_kills_on_grace(self):
        """Codex P2-1 回归：独立进程组首进程提前退出时，必须继续等待组内子进程收尾，到期再 SIGKILL 清理后才 unassign。"""
        # 1) Linux 假 /proc 下 _is_pgroup_alive 识别同组活跃子进程，并过滤僵尸态与早于组长的进程
        def _stat_line(pid: int, comm: str, state: str, pgrp: int, starttime: int) -> str:
            mid = [state, "1", str(pgrp), str(pgrp), "0", "-1", "4194304",
                   "10", "0", "0", "0", "5", "2", "0", "0", "20", "0", "1", "0"]
            return f"{pid} ({comm}) " + " ".join(mid) + f" {starttime} 1024 10 0\n"

        with tempfile.TemporaryDirectory() as td:
            cdir = Path(td) / "4322"
            cdir.mkdir()
            # 僵尸子进程不计活跃
            (cdir / "stat").write_text(_stat_line(4322, "worker", "Z", 4321, 10050), encoding="utf-8")
            self.assertFalse(LE._is_pgroup_alive(4321, expected_starttime=10000, proc_root=td))
            # 早于组长启动时刻的不计活跃（防 PGID 异常碰撞）
            (cdir / "stat").write_text(_stat_line(4322, "old", "S", 4321, 9000), encoding="utf-8")
            self.assertFalse(LE._is_pgroup_alive(4321, expected_starttime=10000, proc_root=td))
            # 同组活跃子进程计为存活
            (cdir / "stat").write_text(_stat_line(4322, "worker", "S", 4321, 10050), encoding="utf-8")
            self.assertTrue(LE._is_pgroup_alive(4321, expected_starttime=10000, proc_root=td))

        # 2) 真实独立父进程启动忽略 SIGTERM 的子进程，父进程收到 SIGTERM 立刻退出：
        #    attach 必须等满 grace_s 再发 SIGKILL 杀掉子进程，返回 137 且之后才调 unassign
        with tempfile.TemporaryDirectory() as td:
            child_pid_file = Path(td) / "child.pid"
            parent_script = (
                "import os, pathlib, signal, subprocess, sys, time\n"
                "child = subprocess.Popen([\n"
                "    sys.executable, '-c',\n"
                "    'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); '\n"
                "    'print(\"child_ready\", flush=True); time.sleep(30)',\n"
                "], stdout=subprocess.PIPE, text=True)\n"
                "assert child.stdout.readline().strip() == 'child_ready'\n"
                "child.stdout.close()\n"
                f"pathlib.Path({str(child_pid_file)!r}).write_text(str(child.pid), encoding='utf-8')\n"
                "signal.signal(signal.SIGTERM, lambda s, f: os._exit(0))\n"
                "print('parent_ready', flush=True)\n"
                "time.sleep(30)\n"
            )
            parent = subprocess.Popen(
                [sys.executable, "-c", parent_script],
                stdout=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            assert parent.stdout is not None
            self.assertEqual(parent.stdout.readline().strip(), "parent_ready")
            parent.stdout.close()
            child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
            reaper = threading.Thread(target=parent.wait, daemon=True)
            reaper.start()

            def _cleanup_pg():
                try:
                    os.killpg(parent.pid, signal.SIGKILL)
                except OSError:
                    pass
                try:
                    os.kill(child_pid, signal.SIGKILL)
                except OSError:
                    pass
                reaper.join(timeout=2.0)

            self.addCleanup(_cleanup_pg)

            events: list[str] = []

            def stop_post(url, token, body, timeout=15.0):
                if not body.get("closing"):
                    return 200, {"ok": True, "action": "stop", "warnings": []}
                events.append("closing")
                return 200, {"ok": True, "warnings": []}

            def fake_unassign():
                # 调用 unassign 时子进程必须已被彻底清理
                events.append("unassign:" + ("alive" if LE._pid_alive_kill(child_pid) else "dead"))
                return True

            t0 = time.monotonic()
            with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                    mock.patch.object(LE, "unassign_runtime", side_effect=fake_unassign), \
                    mock.patch("sys.stderr", io.StringIO()):
                tr = LE.EphemeralTracker(
                    url="http://127.0.0.1:9", token="lm_t", project="proj-a",
                    host_id="colab-pgkill", job="pg_kill", interval=999, poster=stop_post,
                )
                rc = LE.attach_process(parent.pid, tr, grace_s=0.25, poll_interval=0.05)
            elapsed = time.monotonic() - t0
            reaper.join(timeout=2.0)
            self.assertGreaterEqual(elapsed, 0.2, f"未等待独立进程组子进程满 grace 即提前退出：elapsed={elapsed:.3f}s")
            self.assertLess(elapsed, 3.0)
            self.assertEqual(rc, 137)
            self.assertFalse(LE._pid_alive_kill(child_pid), "宽限期到期后独立进程组残留子进程仍存活")
            self.assertEqual(events, ["closing", "unassign:dead"])

        # 3) 真实独立父进程提前退出、子进程在 grace 内写完 checkpoint 优雅退出：等子进程写完才 unassign 并返回 143
        with tempfile.TemporaryDirectory() as td:
            ckpt_file = Path(td) / "ckpt.done"
            child_script = Path(td) / "child_ckpt.py"
            child_script.write_text(
                "import pathlib, signal, sys, time\n"
                "def h(s, f):\n"
                "    time.sleep(0.18)\n"
                f"    pathlib.Path({str(ckpt_file)!r}).write_text('saved', encoding='utf-8')\n"
                "    sys.exit(0)\n"
                "signal.signal(signal.SIGTERM, h)\n"
                "print('child_ready', flush=True)\n"
                "time.sleep(30)\n",
                encoding="utf-8",
            )
            parent_script2 = (
                "import os, signal, subprocess, sys, time\n"
                f"child = subprocess.Popen([sys.executable, {str(child_script)!r}], stdout=subprocess.PIPE, text=True)\n"
                "assert child.stdout.readline().strip() == 'child_ready'\n"
                "child.stdout.close()\n"
                "signal.signal(signal.SIGTERM, lambda s, f: os._exit(0))\n"
                "print('parent_ready', flush=True)\n"
                "time.sleep(30)\n"
            )
            parent2 = subprocess.Popen(
                [sys.executable, "-c", parent_script2],
                stdout=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            assert parent2.stdout is not None
            self.assertEqual(parent2.stdout.readline().strip(), "parent_ready")
            parent2.stdout.close()
            reaper2 = threading.Thread(target=parent2.wait, daemon=True)
            reaper2.start()

            def _cleanup_pg2():
                try:
                    os.killpg(parent2.pid, signal.SIGKILL)
                except OSError:
                    pass
                reaper2.join(timeout=2.0)

            self.addCleanup(_cleanup_pg2)

            ckpt_at_unassign: list[bool] = []

            def fake_unassign2():
                ckpt_at_unassign.append(ckpt_file.is_file())
                return True

            with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                    mock.patch.object(LE, "unassign_runtime", side_effect=fake_unassign2), \
                    mock.patch("sys.stderr", io.StringIO()):
                tr2 = LE.EphemeralTracker(
                    url="http://127.0.0.1:9", token="lm_t", project="proj-a",
                    host_id="colab-pgok", job="pg_ok", interval=999,
                    poster=lambda u, t, b, timeout=15.0: (
                        (200, {"ok": True, "action": "stop", "warnings": []})
                        if not b.get("closing")
                        else (200, {"ok": True, "warnings": []})
                    ),
                )
                rc2 = LE.attach_process(parent2.pid, tr2, grace_s=1.5, poll_interval=0.05)
            reaper2.join(timeout=2.0)
            self.assertEqual(rc2, 143)
            self.assertEqual(ckpt_at_unassign, [True], "子进程尚未写完 checkpoint 即提前触发 unassign")

    def test_attach_detach_disables_inflight_stop_callback(self):
        """Codex P2-2 回归：本地 SIGINT 脱离监控时，在途心跳随后返回 action='stop' 绝不可误杀目标进程。"""
        proc_keep = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(10)"], start_new_session=True)
        self.addCleanup(lambda: (proc_keep.kill() if proc_keep.poll() is None else None, proc_keep.wait()))

        post_entered = threading.Event()
        post_done = threading.Event()

        def slow_stop_post(url, token, body, timeout=15.0):
            post_entered.set()
            time.sleep(0.18)
            post_done.set()
            return 200, {"ok": True, "action": "stop", "warnings": []}

        def _send_int_while_inflight():
            self.assertTrue(post_entered.wait(timeout=2.0))
            time.sleep(0.03)
            os.kill(os.getpid(), signal.SIGINT)

        th_int = threading.Thread(target=_send_int_while_inflight, daemon=True)
        th_int.start()
        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", return_value=True) as munassign, \
                mock.patch("sys.stderr", io.StringIO()) as err_buf:
            tr = LE.EphemeralTracker(
                url="http://127.0.0.1:9", token="lm_t", project="proj-a",
                host_id="colab-det-race", job="det_race", interval=999,
                start_wait=0.0, unassign=True, poster=slow_stop_post,
            )
            rc = LE.attach_process(proc_keep.pid, tr, poll_interval=0.05)
        th_int.join(timeout=2.0)
        # 等在途心跳彻底返回并尝试触发回调，确认目标进程仍完好存活
        self.assertTrue(post_done.wait(timeout=2.0))
        time.sleep(0.08)
        self.assertEqual(rc, 128 + signal.SIGINT)
        self.assertIsNone(proc_keep.poll(), "本地脱离监控期间在途心跳返回 stop 误杀了目标进程")
        munassign.assert_not_called()
        self.assertIn("未终止目标进程", err_buf.getvalue())
        proc_keep.terminate()
        proc_keep.wait(timeout=2.0)

    def test_save_colab_online_count_and_sync_colab_usage_hint(self):
        """#533：save_colab / POST /api/ephemeral/colab 返回只读 online_count（不落盘），sync_colab_usage 按需提示 attach。"""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        hosts_file = root / "hosts.toml"
        hosts_file.write_text('[[hosts]]\nid = "srv-a"\nssh = "root@192.0.2.1"\n')
        env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(root / "state"),
            "LABMON_HOSTS": str(hosts_file),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
            "LABMON_LAN": "off",
        })
        env.start()
        self.addCleanup(env.stop)
        p_started = mock.patch.dict(DP.RUNNING, {"started": 0})
        p_started.start()
        self.addCleanup(p_started.stop)
        srv = FX.board(self, scopes=("read", "project"), name="boss", role="admin")
        base = f"http://127.0.0.1:{srv.server_port}"
        boss_tok = os.environ["LABMON_TOKEN"]
        amy_tok = FX.make_token("amy", role="user", scopes=("read", "project"))
        bob_tok = FX.make_token("bob", role="user", scopes=("read", "project"))
        _reg_project("proj-a", "amy", "Amy 项目")
        _reg_project("proj-b", "bob", "Bob 项目")
        srv.sync()

        def _post(path: str, body: dict, token: str):
            req = urlreq.Request(
                base + path,
                data=json.dumps(body).encode("utf-8"),
                headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                method="POST",
            )
            with urlreq.urlopen(req, timeout=5) as r:
                return r.status, json.loads(r.read().decode("utf-8"))

        # 1) bob 有 1 台在线实例，amy 无在线实例：amy 同步时 online_count 为 0（严格按用户隔离且不落盘）
        code, _ = _post("/api/ephemeral/push", _sample_payload(host_id="colab-bob-1", project="proj-b"), bob_tok)
        self.assertEqual(code, 200)
        saved_a = EP.save_colab("amy", {"balance": 80.0, "rate": 1.96, "active": 1})
        self.assertEqual(saved_a["online_count"], 0)
        # 零新增持久状态：落盘 JSON 与 get_colab() 均不含 online_count
        self.assertNotIn("online_count", ST.load_json(EP._user_colab_file("amy"), {}))
        self.assertNotIn("online_count", EP.get_colab("amy"))

        # HTTP 响应同样附带只读 online_count
        code, res_http = _post("/api/ephemeral/colab", {"balance": 79.0, "rate": 1.96, "active": 1}, amy_tok)
        self.assertEqual(code, 200)
        self.assertEqual(res_http["online_count"], 0)
        self.assertEqual(res_http["colab"]["online_count"], 0)
        # 管理员同步不计入普通用户 bob 的实例
        code, res_boss = _post("/api/ephemeral/colab", {"balance": 99.0, "rate": 0.0, "active": 0}, boss_tok)
        self.assertEqual(code, 200)
        self.assertEqual(res_boss["online_count"], 0)

        # 2) CLI sync_colab_usage：active=1 > online_count=0 -> 追加一行 attach 补挂提示
        client_toml = root / "client.toml"
        client_toml.write_text(f'[[servers]]\nurl = "{base}"\n')

        def _make_fake_colab(name: str, active: int, rate: float = 1.96) -> Path:
            p = root / name
            p.write_text(
                "#!/bin/sh\n"
                "echo 'Current balance: 75.50 compute units'\n"
                f"echo 'Usage rate: {rate} compute units/hr'\n"
                f"echo 'Active assignments: {active}'\n"
            )
            p.chmod(0o755)
            return p

        fake_a1 = _make_fake_colab("colab_a1", active=1)
        fake_a2 = _make_fake_colab("colab_a2", active=2)
        fake_a0 = _make_fake_colab("colab_a0", active=0, rate=0.0)

        with mock.patch.dict(os.environ, {"LABMON_CLIENT": str(client_toml), "LABMON_TOKEN": amy_tok}):
            out1 = io.StringIO()
            with mock.patch("sys.stdout", out1):
                rc1 = EP.sync_colab_usage(colab_bin=str(fake_a1))
            self.assertEqual(rc1, 0)
            lines1 = [ln for ln in out1.getvalue().splitlines() if ln.strip()]
            self.assertEqual(len(lines1), 2)
            self.assertIn("labmon colab launch [-s <会话>] attach --pid <PID> [--log <PATH>]", lines1[1])
            self.assertIn("1 台活跃 Colab 实例", lines1[1])
            self.assertIn("仅在线 0 台", lines1[1])

            # 3) amy 上线 1 台临时主机后：active=1 <= online_count=1 -> 不打印 attach 提示
            code, _ = _post("/api/ephemeral/push", _sample_payload(host_id="colab-amy-1", project="proj-a"), amy_tok)
            self.assertEqual(code, 200)
            out2 = io.StringIO()
            with mock.patch("sys.stdout", out2):
                rc2 = EP.sync_colab_usage(colab_bin=str(fake_a1))
            self.assertEqual(rc2, 0)
            lines2 = [ln for ln in out2.getvalue().splitlines() if ln.strip()]
            self.assertEqual(len(lines2), 1)
            self.assertNotIn("attach", out2.getvalue())

            # active=0 <= online_count=1 -> 同样不打印多余提示
            out3 = io.StringIO()
            with mock.patch("sys.stdout", out3):
                rc3 = EP.sync_colab_usage(colab_bin=str(fake_a0))
            self.assertEqual(rc3, 0)
            self.assertEqual(len([ln for ln in out3.getvalue().splitlines() if ln.strip()]), 1)
            self.assertNotIn("attach", out3.getvalue())

            # active=2 > online_count=1 -> 再次提示补挂
            out4 = io.StringIO()
            with mock.patch("sys.stdout", out4):
                rc4 = EP.sync_colab_usage(colab_bin=str(fake_a2))
            self.assertEqual(rc4, 0)
            lines4 = [ln for ln in out4.getvalue().splitlines() if ln.strip()]
            self.assertEqual(len(lines4), 2)
            self.assertIn("labmon colab launch [-s <会话>] attach --pid <PID> [--log <PATH>]", lines4[1])
            self.assertIn("2 台活跃 Colab 实例", lines4[1])
            self.assertIn("仅在线 1 台", lines4[1])


class TestEphemeralTtl561(unittest.TestCase):
    """#561：24h 参考上限统一计算、临期/越线预警告警（ephemeral_ttl_warn）与客户端 remaining_seconds 辅助。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state = self.root / "state"
        self.cfg_dir = self.root / "cfg"
        self.cfg_dir.mkdir()
        self.proj_dir = self.root / "proj-a"
        self.proj_dir.mkdir()
        (self.cfg_dir / "hosts.toml").write_text("", encoding="utf-8")
        (self.proj_dir / "monitor.toml").write_text(
            'id = "proj-a"\ntitle = "Colab TTL 测试"\ninterval = 60\nrefresh = 60\n',
            encoding="utf-8",
        )
        self._env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(self.state),
            "LABMON_HOSTS": str(self.cfg_dir / "hosts.toml"),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
            "LABMON_LAN": "off",
        })
        self._env.start()
        LS.set_marker(True, "test")
        PJ.put_config("proj-a", (self.proj_dir / "monitor.toml").read_text(encoding="utf-8"), {}, None, owner="alice")

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def test_ttl_end_and_client_remaining_seconds(self):
        self.assertEqual(EP.MAX_RUN_HOURS, 24.0)
        self.assertEqual(EP.MAX_RUN_S, 86400)
        self.assertEqual(LE.DEFAULT_MAX_HOURS, 24.0)
        s0 = 1_793_700_000.0
        self.assertEqual(EP.ttl_end(s0), s0 + 86400.0)
        self.assertEqual(EP.ttl_end(s0, max_hours=12.0), s0 + 12 * 3600.0)
        self.assertIsNone(EP.ttl_end(None))
        self.assertIsNone(EP.ttl_end(True))
        self.assertIsNone(EP.ttl_end(-1.0))
        self.assertIsNone(EP.ttl_end(float("nan")))
        self.assertIsNone(EP.ttl_end(s0, max_hours=-1.0))

        # 客户端模块级 remaining_seconds
        self.assertEqual(LE.remaining_seconds(started_at=s0, now=s0 + 10 * 3600.0), 14 * 3600.0)
        self.assertEqual(LE.remaining_seconds(started_at=s0, max_hours=12.0, now=s0 + 10 * 3600.0), 2 * 3600.0)
        self.assertEqual(LE.remaining_seconds(started_at=s0, now=s0 + 26 * 3600.0), 0.0)
        with mock.patch.object(LE, "detect_started_at", return_value=s0):
            self.assertEqual(LE.remaining_seconds(now=s0 + 22 * 3600.0), 2 * 3600.0)
        for bad in (-1.0, float("nan"), float("inf"), True, "bad"):
            with self.assertRaises(ValueError):
                LE.remaining_seconds(started_at=s0, max_hours=bad, now=s0 + 60.0)

        # EphemeralTracker.remaining_seconds 委托同一实现
        tr = LE.EphemeralTracker(
            url="https://board.example.com", token="tok", project="proj-a", job="j1",
            host_id="colab-rem-1", started_at=s0, poster=lambda *a, **k: (200, {"ok": True}),
        )
        self.assertEqual(tr.remaining_seconds(now=s0 + 23 * 3600.0), 3600.0)
        self.assertEqual(tr.remaining_seconds(max_hours=24.0, now=s0 + 25 * 3600.0), 0.0)

    def _collect_snap(self, now: float) -> dict:
        cfg = PJ.load_cfg("proj-a")
        recs = EP.project_hosts("proj-a", now)
        for rec in recs:
            hid = rec["host_id"]
            cfg["hosts"].append({"id": hid, "label": rec.get("label") or hid, "ephemeral": True, "ssh": None, "returned": None})
            cfg["queues"].append({
                "id": f"ephemeral:{hid}", "host": hid, "root": f"ephemeral/{hid}",
                "jobs": EP.EPHEMERAL_QUEUE, "type": "ephemeral", "discover": False, "reg": True, "reg_live": True,
                "name": f"临时 · {rec.get('label') or hid}", "state_dir": None, "logs_dir": None, "hide_done_hours": 24,
            })
        probes = {h["id"]: EP.as_probe(h["id"], now) for h in cfg["hosts"] if h.get("ephemeral")}
        with mock.patch("labmon.collect.time.time", return_value=now):
            return C.build(cfg, probes, self.proj_dir / "out", glob_snap={"hosts": [], "projects": []})

    def test_ttl_end_and_ttl_warn_integration(self):
        """真实上游集成断言：push() -> overview_hosts() / as_probe() -> collect.build() 全链路。"""
        now = 1_793_800_000.0

        def _mk(hid: str, iid: str, started_at: float, jobs: list[dict], **extra) -> dict:
            p = _sample_payload(host_id=hid, instance_id=iid, project="proj-a", jobs=jobs)
            p.update(client_t=now, started_at=started_at)
            p.update(extra)
            return p

        # 1) 正常在线（已跑 10h，任务预计还剩 2h，未满 22h 且不越线）：带 ttl_end，不报 ephemeral_ttl_warn
        EP.push(_mk(
            "colab-ok", "inst-ok", now - 10 * 3600,
            [{"id": "j_short", "status": "running", "gpus": [0], "start_ts": now - 600, "est_min": 130.0}],
        ), who="alice", t=now)

        # 2) 条件 A：已连续运行 22.5h（距 24h 仅剩 1.5h <= 2h），即使无在跑任务也触发 ephemeral_ttl_warn
        EP.push(_mk("colab-near", "inst-near", now - 22.5 * 3600, []), who="alice", t=now)

        # 3) 条件 B：已跑 20h（未满 22h），但在跑任务预计还要 6h，明显越过 24h 线（超出约 2h > 15m）
        EP.push(_mk(
            "colab-over", "inst-over", now - 20 * 3600,
            [{
                "id": "j_long", "status": "running", "gpus": [0],
                "start_ts": now - 1800, "est_min": 390.0,
                "artifact_dir": "/content/drive/MyDrive/labmon/proj-a/runs/j_long",
            }],
        ), who="alice", t=now)

        # 4) 无估时任务（已跑 18h，无 est_min 无 progress）：不触发条件 B 误报
        EP.push(_mk(
            "colab-noest", "inst-noest", now - 18 * 3600,
            [{"id": "j_noest", "status": "running", "gpus": [0], "start_ts": now - 600}],
        ), who="alice", t=now)

        # 5) 已超过 24h 仍在线（已跑 24.5h）：文案标明已达 24h 参考上限
        EP.push(_mk("colab-past", "inst-past", now - 24.5 * 3600, []), who="alice", t=now)

        # 验证 overview_hosts() 与 collect.build() 的 ttl_end 一致性
        ov_hosts = {h["id"]: h for h in EP.overview_hosts([{"id": "proj-a"}], {}, {}, now)[0]}
        self.assertEqual(ov_hosts["colab-ok"]["ttl_end"], now + 14 * 3600)
        self.assertEqual(ov_hosts["colab-near"]["ttl_end"], now + 1.5 * 3600)

        snap = self._collect_snap(now)
        hosts_by_id = {h["id"]: h for h in snap["hosts"]}
        self.assertEqual(hosts_by_id["colab-ok"]["ttl_end"], ov_hosts["colab-ok"]["ttl_end"])
        self.assertEqual(hosts_by_id["colab-near"]["ttl_end"], ov_hosts["colab-near"]["ttl_end"])

        alerts = {a["key"]: a for a in snap["alerts"]}
        self.assertNotIn("ephemeral_ttl_warn:colab-ok:inst-ok", alerts)
        self.assertNotIn("ephemeral_ttl_warn:colab-noest:inst-noest", alerts)

        a_near = alerts.get("ephemeral_ttl_warn:colab-near:inst-near")
        self.assertIsNotNone(a_near)
        self.assertEqual(a_near["to"], "both")
        self.assertIn("Google Drive", a_near["msg"])
        self.assertIn("Google Drive", a_near["page"])
        self.assertIn("仅剩", a_near["page"])

        a_over = alerts.get("ephemeral_ttl_warn:colab-over:inst-over")
        self.assertIsNotNone(a_over)
        self.assertEqual(a_over["to"], "both")
        self.assertIn("j_long", a_over["page"])
        self.assertIn("越过 24h 参考释放线", a_over["page"])
        self.assertIn("/content/drive/MyDrive/labmon/proj-a/runs/j_long", a_over["msg"])

        a_past = alerts.get("ephemeral_ttl_warn:colab-past:inst-past")
        self.assertIsNotNone(a_past)
        self.assertIn("已达 24h 参考上限", a_past["page"])

        # 6) 优雅释放（released=True）与心跳超时离线（ok=False）不再产生 ephemeral_ttl_warn 且 ttl_end=None
        EP.push(_mk(
            "colab-near", "inst-near", now - 22.5 * 3600, [],
            client_t=now + 10, closing=True, released=True, release_reason="主动换机释放",
        ), who="alice", t=now + 10)
        # 让 colab-over 心跳超时（> 180s）
        t_later = now + 240.0
        self.assertIsNone(EP.as_probe("colab-near", t_later)[0]["ttl_end"])
        self.assertIsNone(EP.as_probe("colab-over", t_later)[0]["ttl_end"])

        snap_later = self._collect_snap(t_later)
        hosts_later = {h["id"]: h for h in snap_later["hosts"]}
        self.assertIsNone(hosts_later["colab-near"]["ttl_end"])
        self.assertIsNone(hosts_later["colab-over"]["ttl_end"])
        later_keys = {a["key"] for a in snap_later["alerts"]}
        self.assertNotIn("ephemeral_ttl_warn:colab-near:inst-near", later_keys)
        self.assertNotIn("ephemeral_ttl_warn:colab-over:inst-over", later_keys)
        # 失联且有 running 任务的 colab-over 仍正常报 ephemeral_down
        self.assertIn("ephemeral_down:colab-over:inst-over", later_keys)


class TestEphemeralFailGrace(unittest.TestCase):
    """#570：失败热停保修窗口 --fail-grace 客户端行为矩阵、服务端 grace_until 与告警联动。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._env = {
            "LABMON_STATE": str(self.root / "state"),
            "LABMON_HOSTS": str(self.root / "hosts.toml"),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
            "LABMON_LAN": "off",
        }
        self._old_env = {k: os.environ.get(k) for k in self._env}
        os.environ.update(self._env)
        (self.root / "hosts.toml").write_text("", encoding="utf-8")
        LS.set_marker(True, "test")
        PJ.put_config(
            "proj-a",
            'id = "proj-a"\ntitle = "测试项目 A"\ninterval = 60\nrefresh = 60\n',
            {},
            None,
            owner="alice",
        )
        self._p_lease = mock.patch.object(LS, "need", return_value=None)
        self._p_lease.start()

    def tearDown(self):
        self._p_lease.stop()
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def _collect_snap(self, now: float) -> dict:
        cfg = PJ.load_cfg("proj-a")
        recs = EP.project_hosts("proj-a", now)
        for rec in recs:
            hid = rec["host_id"]
            cfg["hosts"].append({"id": hid, "label": rec.get("label") or hid, "ephemeral": True, "ssh": None, "returned": None})
            cfg["queues"].append({
                "id": f"ephemeral:{hid}", "host": hid, "root": f"ephemeral/{hid}",
                "jobs": EP.EPHEMERAL_QUEUE, "type": "ephemeral", "discover": False, "reg": True, "reg_live": True,
                "name": f"临时 · {rec.get('label') or hid}", "state_dir": None, "logs_dir": None, "hide_done_hours": 24,
            })
        probes = {h["id"]: EP.as_probe(h["id"], now) for h in cfg["hosts"] if h.get("ephemeral")}
        sd = self.root / "proj_out"
        sd.mkdir(parents=True, exist_ok=True)
        with mock.patch("labmon.collect.time.time", return_value=now):
            return C.build(cfg, probes, sd, glob_snap={"hosts": [], "projects": []})

    def test_fail_grace_validation_and_cli_parsing(self):
        """参数校验：API 与 CLI 均拒绝 bool/负数/NaN/inf，合法正数正确透传。"""
        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            for bad in (True, False, -1, -0.1, float("nan"), float("inf")):
                with self.assertRaises(ValueError):
                    LE.EphemeralTracker(
                        url="http://127.0.0.1:9", token="lm_test", project="proj-a",
                        job="bad_fg", fail_grace=bad,
                    )
        err_buf = io.StringIO()
        with mock.patch("sys.stderr", err_buf):
            with self.assertRaises(SystemExit) as cm:
                LE.main([
                    "run", "--url", "http://127.0.0.1:9", "--token", "lm_test",
                    "--project", "proj-a", "--job", "cli_bad_fg",
                    "--fail-grace", "-10", "--", sys.executable, "-c", "print('ok')",
                ])
        self.assertEqual(cm.exception.code, 2)

        ap = LE.build_parser()
        parsed = ap.parse_args([
            "run", "--project", "proj-a", "--job", "fg_ok",
            "--fail-grace", "900", "--unassign-delay", "300",
            "--", "python3", "train.py",
        ])
        self.assertEqual(parsed.fail_grace, 900.0)
        self.assertEqual(parsed.unassign_delay, 300.0)

    def test_rc0_ignores_fail_grace(self):
        """rc == 0 正常完成时完全忽略 fail_grace，按既有 unassign / unassign_delay 执行。"""
        events: list[str] = []
        payloads: list[dict] = []

        def fake_post(url, token, body, timeout=15.0, ca=None):
            payloads.append(json.loads(json.dumps(body)))
            events.append("close" if body.get("closing") else "open")
            return 200, {"ok": True, "warnings": []}

        # 1) 仅传 fail_grace=30、未传 unassign：正常退出不进入保修且不自动释放
        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: events.append("unassign") or True):
            t0 = time.monotonic()
            with LE.track(
                project="proj-a", host_id="colab-fg-ok1", job="ok_no_unassign",
                url="http://127.0.0.1:9", token="lm_test",
                interval=999, fail_grace=30.0, poster=fake_post,
            ):
                pass
            elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 2.0)
        self.assertEqual(events, ["open", "close"])
        self.assertNotIn("grace_until", payloads[-1])
        self.assertEqual(payloads[-1]["jobs"][0]["status"], "done")

        # 2) 同时传 unassign=True 与 fail_grace=30：正常退出立刻 unassign，忽略 fail_grace
        events.clear()
        payloads.clear()
        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: events.append("unassign") or True):
            t0 = time.monotonic()
            with LE.track(
                project="proj-a", host_id="colab-fg-ok2", job="ok_with_unassign",
                url="http://127.0.0.1:9", token="lm_test",
                interval=999, unassign=True, fail_grace=30.0, poster=fake_post,
            ):
                pass
            elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 2.0)
        self.assertEqual(events, ["open", "close", "unassign"])
        self.assertNotIn("grace_until", payloads[-1])

    def test_fail_grace_timeout_end_to_end_with_server_and_collect(self):
        """rc != 0 + --fail-grace：先在线上报 failed+grace_until 经真实 EP.push + collect 触发失败告警并保持在线，超时后报 closing=True 并自动 unassign。"""
        events: list[tuple[str, float]] = []
        sent: list[dict] = []
        mid_snap: list[dict] = []
        mid_ov: list[dict] = []
        base_t = [1793800000.0]

        def server_post(url, token, body, timeout=15.0, ca=None):
            b = json.loads(json.dumps(body))
            sent.append(b)
            # 模拟真实时间推进（保修期心跳可能间隔很短，跳过 5s 节流仅在状态变更时放行）
            cur_t = base_t[0]
            base_t[0] += 0.2
            resp, wake = EP.push(b, who="alice", t=cur_t)
            if not b.get("closing") and b["jobs"][0]["status"] == "failed" and not mid_snap:
                self.assertTrue(wake, "进入失败保修期必须触发采集唤醒")
                mid_snap.append(self._collect_snap(cur_t))
                mid_ov.append(EP.overview_hosts([{"id": "proj-a"}], {}, {}, cur_t)[0])
            tag = "close" if b.get("closing") else f"open:{b['jobs'][0]['status']}"
            events.append((tag, time.monotonic()))
            return 200, resp

        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: events.append(("unassign", time.monotonic())) or True):
            tr = LE.EphemeralTracker(
                url="http://127.0.0.1:9", token="lm_test", project="proj-a",
                host_id="colab-fg-tmo", job="train_bug", interval=999,
                fail_grace=0.18, unassign_delay=30.0, poster=server_post,
            )
            rc = LE.run_command_wrapped(
                [sys.executable, "-c", "import sys; print('AssertionError: bad shape'); sys.exit(2)"],
                tr,
            )

        self.assertEqual(rc, 2)
        tags = [e[0] for e in events]
        self.assertEqual(tags, ["open:running", "open:failed", "close", "unassign"])
        # 保修期至少等满 ~0.18s（且未走 unassign_delay=30s）
        self.assertGreaterEqual(events[2][1] - events[1][1], 0.14)
        self.assertLess(events[2][1] - events[1][1], 2.0)

        # 核对首次保修心跳载荷
        grace_body = sent[1]
        self.assertFalse(grace_body["closing"])
        self.assertEqual(grace_body["jobs"][0]["status"], "failed")
        self.assertEqual(grace_body["jobs"][0]["rc"], 2)
        self.assertIn("AssertionError: bad shape", grace_body["jobs"][0]["last_line"])
        self.assertIsNotNone(grace_body.get("grace_until"))

        # 核对真实服务端与采集快照：触发 failed:train_bug 告警，且实例保持在线并携带 grace_until
        self.assertEqual(len(mid_snap), 1)
        snap = mid_snap[0]
        alerts = {a["key"]: a for a in snap["alerts"]}
        self.assertIn("failed:train_bug", alerts)
        self.assertIn("失败保修窗", alerts["failed:train_bug"]["msg"])
        h_snap = next(h for h in snap["hosts"] if h["id"] == "colab-fg-tmo")
        self.assertTrue(h_snap["ok"])
        self.assertIsNotNone(h_snap["grace_until"])
        h_ov = next(h for h in mid_ov[0] if h["id"] == "colab-fg-tmo")
        self.assertTrue(h_ov["worker_up"])
        self.assertIsNotNone(h_ov["grace_until"])

        # 核对超时后终态载荷与服务端清空 grace_until
        close_body = sent[-1]
        self.assertTrue(close_body["closing"])
        self.assertTrue(close_body["released"])
        self.assertNotIn("grace_until", close_body)
        self.assertIn("失败保修期满自动释放", close_body["release_reason"])
        ov_live, ov_end = EP.overview_hosts([{"id": "proj-a"}], {}, {}, base_t[0])
        self.assertFalse(any(h["id"] == "colab-fg-tmo" for h in ov_live), "已结束的实例不再是主机（#677）")
        h_end = next(h for h in ov_end if h["id"] == "colab-fg-tmo")
        self.assertTrue(h_end["released"])
        self.assertIsNone(EP.as_probe("colab-fg-tmo", base_t[0])[0]["grace_until"])

    def test_fail_grace_remote_stop_aborts_immediately_and_unassigns(self):
        """保修期内收到看板远程 stop：立即提前退出保修循环、上报 closing=True 并 unassign。"""
        events: list[str] = []
        sent: list[dict] = []
        t_cur = [1793810000.0]

        def server_post(url, token, body, timeout=15.0, ca=None):
            b = json.loads(json.dumps(body))
            sent.append(b)
            t_cur[0] += 10.0  # 每次心跳间隔 10s 模拟正常节拍，不触 5s 节流
            resp, _ = EP.push(b, who="alice", t=t_cur[0])
            events.append("close" if b.get("closing") else f"open:{b['jobs'][0]['status']}")
            # 首次进入失败保修后，在服务端下发远程停止指令，下一拍心跳即收到 action="stop"
            if not b.get("closing") and b["jobs"][0]["status"] == "failed" and resp.get("action") != "stop":
                EP.request_stop("colab-fg-stop", who="alice", t=t_cur[0] + 1.0)
            return 200, resp

        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: events.append("unassign") or True):
            tr = LE.EphemeralTracker(
                url="http://127.0.0.1:9", token="lm_test", project="proj-a",
                host_id="colab-fg-stop", job="train_stop", interval=5.0,
                fail_grace=30.0, poster=server_post,
            )
            tr.interval = 0.05  # 加快保修期第二拍心跳
            tr.start()
            t0 = time.monotonic()
            tr.finish(ok=False, rc=1, note="OOM")
            elapsed = time.monotonic() - t0

        self.assertLess(elapsed, 3.0, f"远程 stop 未提前终止 30s 保修期：elapsed={elapsed:.2f}s")
        self.assertEqual(events, ["open:running", "open:failed", "open:failed", "close", "unassign"])
        self.assertTrue(sent[-1]["closing"])
        self.assertEqual(sent[-1]["release_reason"], "看板远程停止并释放")
        self.assertNotIn("grace_until", sent[-1])

    def test_fail_grace_cancel_or_sigint_skips_unassign(self):
        """保修期内收到 cancel_unassign_delay() 或本地 SIGINT：上报 closing=True（已接管保留实例）且跳过 unassign。"""
        for mode in ("cancel", "sigint"):
            events: list[str] = []
            sent: list[dict] = []

            def fake_post(url, token, body, timeout=15.0, ca=None):
                sent.append(json.loads(json.dumps(body)))
                events.append("close" if body.get("closing") else f"open:{body['jobs'][0]['status']}")
                return 200, {"ok": True, "warnings": []}

            with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                    mock.patch.object(LE, "unassign_runtime", side_effect=lambda: events.append("unassign") or True):
                tr = LE.EphemeralTracker(
                    url="http://127.0.0.1:9", token="lm_test", project="proj-a",
                    host_id=f"colab-fg-{mode}", job=f"train_{mode}", interval=999,
                    fail_grace=30.0, poster=fake_post,
                )
                tr.start()
                if mode == "cancel":
                    tm = threading.Timer(0.08, tr.cancel_unassign_delay)
                else:
                    tm = threading.Timer(0.08, lambda: os.kill(os.getpid(), signal.SIGINT))
                tm.start()
                try:
                    t0 = time.monotonic()
                    tr.finish(ok=False, rc=1, note="KeyError: lr")
                    elapsed = time.monotonic() - t0
                finally:
                    tm.cancel()

            self.assertLess(elapsed, 2.0, f"mode={mode} 未立即中断保修期")
            self.assertEqual(events, ["open:running", "open:failed", "close"])
            self.assertNotIn("unassign", events)
            self.assertTrue(sent[-1]["closing"])
            self.assertTrue(sent[-1]["released"])
            self.assertIn("已接管", sent[-1]["release_reason"])
            self.assertNotIn("grace_until", sent[-1])

    def test_server_grace_until_validation_and_clearing(self):
        """服务端 grace_until 校验：仅在在线且 failed（无 running）时生效，running/closing/超时自动清空。"""
        now = 1793820000.0
        # 1) 非法值（负数/bool/非有限）被拒 400
        for bad in (-1, True, "abc"):
            with self.assertRaises(EP.EphemeralError) as cm:
                EP.push({
                    "project": "proj-a", "host_id": "colab-fg-v", "instance_id": "inst-v",
                    "grace_until": bad, "jobs": [{"id": "j1", "status": "failed", "rc": 1}],
                }, who="alice", t=now)
            self.assertEqual(cm.exception.code, 400)

        # 2) running 态传 grace_until 自动忽略为 None
        EP.push({
            "project": "proj-a", "host_id": "colab-fg-v", "instance_id": "inst-v",
            "client_t": now, "grace_until": now + 900,
            "jobs": [{"id": "j1", "status": "running"}],
        }, who="alice", t=now)
        ov1 = {h["id"]: h for h in EP.overview_hosts([{"id": "proj-a"}], {}, {}, now)[0]}
        self.assertIsNone(ov1["colab-fg-v"]["grace_until"])

        # 3) 转 failed 且 closing=False 生效并按 client_t 偏移校准（客户端慢 60s）
        EP.push({
            "project": "proj-a", "host_id": "colab-fg-v", "instance_id": "inst-v",
            "client_t": now + 10 - 60, "grace_until": now + 10 - 60 + 900,
            "jobs": [{"id": "j1", "status": "failed", "rc": 1}],
        }, who="alice", t=now + 10)
        ov2 = {h["id"]: h for h in EP.overview_hosts([{"id": "proj-a"}], {}, {}, now + 10)[0]}
        self.assertEqual(ov2["colab-fg-v"]["grace_until"], now + 910.0)

        # 4) 超时转 down 自动清空 grace_until
        pr3 = EP.as_probe("colab-fg-v", now + 300)[0]
        self.assertFalse(pr3["online"])
        self.assertIsNone(pr3["grace_until"])

    def test_fail_grace_heartbeat_bounded_by_deadline_and_lock_timeout(self):
        """Codex P2-1 回归：保修期在线心跳严格受保修剩余预算与锁超时约束，慢响应或在途锁阻塞绝不拖延自动 unassign。"""
        # 1) 慢响应 poster（忽略 timeout 挂起 10 秒）不会阻塞保修到期自动释放
        unassigned: list[float] = []
        hang_ev = threading.Event()

        def hang_post(url, token, body, timeout=15.0, ca=None):
            if body.get("jobs", [{}])[0].get("status") == "running":
                return 200, {"ok": True, "warnings": []}
            if not body.get("closing"):
                hang_ev.wait(10.0)
                return 0, {"error": "hung"}
            return 200, {"ok": True, "warnings": []}

        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: unassigned.append(time.monotonic()) or True):
            tr = LE.EphemeralTracker(
                url="http://127.0.0.1:9", token="lm_test", project="proj-a",
                host_id="colab-fg-hang", job="train_hang", interval=999,
                fail_grace=0.2, finish_budget=0.5, degraded_budget=0.3,
                finish_lock_wait=0.2, degraded_lock_wait=0.2,
                poster=hang_post,
            )
            tr.start()
            t0 = time.monotonic()
            try:
                tr.finish(ok=False, rc=1, note="boom")
            finally:
                hang_ev.set()
            elapsed = time.monotonic() - t0
        self.assertEqual(len(unassigned), 1, "保修期心跳挂起后到期仍必须触发 unassign_runtime")
        self.assertLess(elapsed, 2.0, f"慢速保修心跳拖延了自动释放：elapsed={elapsed:.2f}s")

        # 2) 在途心跳占着 _push_lock 不放时，保修期心跳按剩余预算跳过锁等待而非永久死等
        unassigned.clear()
        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: unassigned.append(time.monotonic()) or True):
            tr2 = LE.EphemeralTracker(
                url="http://127.0.0.1:9", token="lm_test", project="proj-a",
                host_id="colab-fg-lock", job="train_lock", interval=999,
                fail_grace=0.18, finish_budget=0.3, degraded_budget=0.2,
                finish_lock_wait=0.1, degraded_lock_wait=0.1,
                poster=lambda *a, **k: (200, {"ok": True, "warnings": []}),
            )
            tr2._push_lock.acquire()
            try:
                t0 = time.monotonic()
                tr2.finish(ok=False, rc=1, note="boom")
                elapsed = time.monotonic() - t0
            finally:
                tr2._push_lock.release()
        self.assertEqual(len(unassigned), 1)
        self.assertLess(elapsed, 1.5, f"_push_lock 阻塞拖延了保修到期释放：elapsed={elapsed:.2f}s")

    def test_fail_grace_refreshes_live_host_metrics_while_freezing_job_stats(self):
        """Codex P2-2 回归：保修期继续刷新主机实时 GPU/内存指标，同时冻结已退出任务的 util_mean / vram_peak / ram_peak。"""
        phase = ["running"]
        sent: list[dict] = []

        def fake_gpus():
            if phase[0] == "running":
                return [{"index": 0, "uuid": "GPU-0", "name": "Tesla T4", "util": 95.0, "mem_used": 12000.0, "mem_total": 15360.0}]
            return [{"index": 0, "uuid": "GPU-0", "name": "Tesla T4", "util": 0.0, "mem_used": 0.0, "mem_total": 15360.0}]

        def fake_mem():
            return {"used_gb": 10.0, "limit_gb": 16.0} if phase[0] == "running" else {"used_gb": 2.0, "limit_gb": 16.0}

        def fake_post(url, token, body, timeout=15.0, ca=None):
            sent.append(json.loads(json.dumps(body)))
            return 200, {"ok": True, "warnings": []}

        with mock.patch.object(LE, "collect_gpus", side_effect=fake_gpus), \
                mock.patch.object(LE, "collect_mem", side_effect=fake_mem), \
                mock.patch.object(LE, "unassign_runtime", return_value=True):
            tr = LE.EphemeralTracker(
                url="http://127.0.0.1:9", token="lm_test", project="proj-a",
                host_id="colab-fg-metrics", job="train_metrics", interval=999,
                fail_grace=0.12, poster=fake_post,
            )
            tr.start()
            # 模拟任务退出后主机 GPU 显存与利用率归零、内存回落
            phase[0] = "grace"
            tr.finish(ok=False, rc=1, note="ValueError")

        grace_pushes = [b for b in sent if not b["closing"] and b["jobs"][0]["status"] == "failed"]
        self.assertGreaterEqual(len(grace_pushes), 1)
        gp = grace_pushes[0]
        # 主机实时硬件指标已刷新为退出后的真实空闲值
        self.assertEqual(gp["gpus"][0]["util"], 0.0)
        self.assertEqual(gp["gpus"][0]["mem_used"], 0.0)
        self.assertEqual(gp["mem"]["used_gb"], 2.0)
        # 已退出任务统计保持运行期冻结值，不被 0% 覆盖
        self.assertEqual(gp["jobs"][0]["util_mean"], 95.0)
        self.assertEqual(gp["jobs"][0]["vram_peak"], 12000.0)
        self.assertEqual(gp["jobs"][0]["ram_peak"], 10.0)


class TestEphemeralUnmonitored676(unittest.TestCase):
    """#676：Colab 活跃数连续两次同步都多于看板在线临时主机数时报 ephemeral_unmonitored；过时判定 colab_sync_stale 唯一在服务端。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        (self.root / "hosts.toml").write_text("", encoding="utf-8")
        self._env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(self.root / "state"),
            "LABMON_HOSTS": str(self.root / "hosts.toml"),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
            "LABMON_LAN": "off",
        })
        self._env.start()
        LS.set_marker(True, "test")
        FX.make_token("alice", role="user", scopes=("read", "project"))
        for pid in ("proj-a", "proj-b"):
            PJ.put_config(pid, f'id = "{pid}"\ntitle = "{pid}"\ninterval = 60\nrefresh = 60\n', {}, None, owner="alice")
            (self.root / pid).mkdir()

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    def _alerts(self, pid: str, now: float) -> dict:
        """真实上游：project_hosts / as_probe → collect.build（与 TestEphemeralTtl561._collect_snap 同一接法）。"""
        cfg = PJ.load_cfg(pid)
        for rec in EP.project_hosts(pid, now):
            hid = rec["host_id"]
            cfg["hosts"].append({"id": hid, "label": rec.get("label") or hid, "ephemeral": True, "ssh": None, "returned": None})
            cfg["queues"].append({
                "id": f"ephemeral:{hid}", "host": hid, "root": f"ephemeral/{hid}",
                "jobs": EP.EPHEMERAL_QUEUE, "type": "ephemeral", "discover": False, "reg": True, "reg_live": True,
                "name": f"临时 · {hid}", "state_dir": None, "logs_dir": None, "hide_done_hours": 24,
            })
        probes = {h["id"]: EP.as_probe(h["id"], now) for h in cfg["hosts"] if h.get("ephemeral")}
        with mock.patch("labmon.collect.time.time", return_value=now):
            snap = C.build(cfg, probes, self.root / pid / "out", glob_snap={"hosts": [], "projects": []})
        return {a["key"]: a for a in snap["alerts"] if a["key"].startswith("ephemeral_unmonitored:")}

    def _beat(self, hid: str, now: float, project: str = "proj-a") -> None:
        p = _sample_payload(host_id=hid, instance_id=f"i-{hid}", project=project, client_t=now, ttl_s=600)
        EP.push(p, who="alice", t=now)

    def test_colab_sync_stale_boundaries(self):
        t = 1_793_900_000.0
        base = {"balance": 85.5, "rate": 1.96, "active": 1, "updated": t - 300, "last_ended_at": t - 60}
        self.assertEqual(EP.colab_sync_stale(base, 0, t), {"reason": "ended", "age_s": 300})
        self.assertIsNone(EP.colab_sync_stale(base, 1, t), "仍有在线 Colab 实例且未满 30 分钟时不算过时")
        aged = dict(base, updated=t - EP.COLAB_SYNC_STALE_S, last_ended_at=None)
        self.assertEqual(EP.colab_sync_stale(aged, 1, t)["reason"], "age")
        zero = dict(base, rate=0.0, active=0, updated=t - 7200)
        self.assertIsNone(EP.colab_sync_stale(zero, 0, t), "已归零的静止快照不标过时")
        self.assertIsNone(EP.colab_sync_stale(dict(base, updated=None), 0, t))

    def test_unmonitored_alert_integration(self):
        t0 = 1_793_900_000.0
        key = f"ephemeral_unmonitored:alice:{round(t0)}"
        self._beat("colab-a1", t0)
        # 首次偏高：只记 over_since，不报
        res = EP.save_colab("alice", {"balance": 80.0, "rate": 3.9, "active": 2}, t=t0)
        self.assertEqual(res["online_count"], 1)
        self.assertEqual(res["over_since"], t0)
        self.assertEqual(self._alerts("proj-a", t0 + 10), {})
        # 隔不满 10 分钟的第二次同步不算
        self._beat("colab-a1", t0 + 300)
        EP.save_colab("alice", {"active": 2}, t=t0 + 300)
        self.assertEqual(self._alerts("proj-a", t0 + 310), {})
        # 隔满 10 分钟仍偏高：报在最近用 Colab 的 proj-a，两边都给；proj-b 不重复报
        self._beat("colab-a1", t0 + 700)
        EP.save_colab("alice", {"active": 2}, t=t0 + 700)
        # 网页只改到期日（不带 active）不动 over_since
        EP.save_colab("alice", {"expire_at": "2026-12-31"}, t=t0 + 710)
        self.assertEqual(EP.get_colab("alice")["over_since"], t0)
        al = self._alerts("proj-a", t0 + 720)
        self.assertEqual(list(al), [key])
        self.assertEqual(al[key]["to"], "both")
        self.assertIn("2 台实例在计费", al[key]["page"])
        self.assertIn("看板只在线 1 台", al[key]["page"])
        self.assertIn("labmon colab launch -s <会话> attach", al[key]["msg"])
        self.assertIn("labmon colab stop -s <会话>", al[key]["msg"])
        self.assertEqual(self._alerts("proj-b", t0 + 720), {})
        # 快照过时（满 30 分钟没再同步）不报
        t_old = t0 + 700 + EP.COLAB_SYNC_STALE_S
        self._beat("colab-a1", t_old)
        self.assertEqual(self._alerts("proj-a", t_old + 1), {})
        # 再同步仍偏高：同一段偏高 key 不变
        t1 = t_old + 60
        self._beat("colab-a1", t1)
        EP.save_colab("alice", {"active": 2}, t=t1)
        self.assertEqual(list(self._alerts("proj-a", t1 + 5)), [key])
        # 补挂上第二台：此刻在线数追上，立刻不报；下一次同步不再偏高就清掉 over_since
        self._beat("colab-a2", t1 + 10)
        self.assertEqual(self._alerts("proj-a", t1 + 20), {})
        EP.save_colab("alice", {"active": 2}, t=t1 + 30)
        self.assertIsNone(EP.get_colab("alice")["over_since"])

    def test_unmonitored_without_colab_records_goes_to_first_project(self):
        """从没有实例接上过看板（卡在接入前）时，挂在名下项目 id 最小的那个。"""
        t0 = 1_793_900_000.0
        key = f"ephemeral_unmonitored:alice:{round(t0)}"
        EP.save_colab("alice", {"balance": 80.0, "rate": 1.96, "active": 1}, t=t0)
        EP.save_colab("alice", {"active": 1}, t=t0 + 900)
        al = self._alerts("proj-a", t0 + 905)
        self.assertEqual(list(al), [key])
        self.assertIn("看板只在线 0 台", al[key]["page"])
        self.assertEqual(self._alerts("proj-b", t0 + 905), {})

    def test_partial_sync_is_not_a_second_observation(self):
        """审查意见：之后只同步余额、速率（不带 active）不算第二次偏高，也不让旧活跃数一直不过时。"""
        t0 = 1_793_900_000.0
        EP.save_colab("alice", {"balance": 80.0, "rate": 1.96, "active": 1}, t=t0)
        EP.save_colab("alice", {"balance": 79.0, "rate": 1.96}, t=t0 + 900)
        self.assertEqual(self._alerts("proj-a", t0 + 905), {})
        # 带 active 的第二次观测才算；只同步余额续不了活跃数的“新鲜”
        EP.save_colab("alice", {"active": 1}, t=t0 + 1000)
        self.assertEqual(len(self._alerts("proj-a", t0 + 1005)), 1)
        EP.save_colab("alice", {"balance": 78.0, "rate": 1.96}, t=t0 + 1000 + EP.COLAB_SYNC_STALE_S)
        self.assertEqual(self._alerts("proj-a", t0 + 1001 + EP.COLAB_SYNC_STALE_S), {})

    def test_home_project_given_away_is_rechosen(self):
        """审查意见：挂靠项目转给别人后，告警改挂原用户自己的另一个项目，不会两头都不报。"""
        FX.make_token("bob", role="user", scopes=("read", "project"))
        t0 = 1_793_900_000.0
        EP.save_colab("alice", {"active": 1}, t=t0)
        self.assertEqual(EP.get_colab("alice")["over_project"], "proj-a")
        PJ.set_owner("proj-a", "bob", "boss")
        self.assertEqual(self._alerts("proj-a", t0 + 5), {})
        EP.save_colab("alice", {"active": 1}, t=t0 + 900)
        self.assertEqual(EP.get_colab("alice")["over_project"], "proj-b")
        self.assertEqual(list(self._alerts("proj-b", t0 + 905)), [f"ephemeral_unmonitored:alice:{round(t0)}"])
        self.assertEqual(self._alerts("proj-a", t0 + 905), {})

    def test_two_admins_on_same_unowned_project_both_reported(self):
        """审查意见：两个管理员都挂到同一无主项目时各报一条，不互相遮蔽。"""
        FX.make_token("boss2", role="admin", scopes=("admin",))
        PJ.put_config("proj-0", 'id = "proj-0"\ntitle = "无主"\n', {}, None, owner=None)
        (self.root / "proj-0").mkdir()
        t0 = 1_793_900_000.0
        for name in ("boss", "boss2"):
            EP.save_colab(name, {"active": 1}, t=t0)
            EP.save_colab(name, {"active": 1}, t=t0 + 900)
        self.assertEqual(sorted(self._alerts("proj-0", t0 + 905)),
                         [f"ephemeral_unmonitored:boss2:{round(t0)}", f"ephemeral_unmonitored:boss:{round(t0)}"])

    def test_home_project_stays_put_and_sync_wakes_it(self):
        """审查意见：同一段偏高挂靠项目不随两个项目交替心跳来回换；带 active 的同步唤醒挂靠项目重采。"""
        t0 = 1_793_900_000.0
        self._beat("colab-a1", t0)
        self._beat("colab-b1", t0 + 5, project="proj-b")
        wake: list[str] = []
        EP.save_colab("alice", {"active": 3}, t=t0 + 10, wake=wake)
        self.assertEqual(wake, ["proj-b"])
        self._beat("colab-a1", t0 + 600)
        wake.clear()
        EP.save_colab("alice", {"active": 3}, t=t0 + 700, wake=wake)
        self.assertEqual(wake, ["proj-b"])
        for k in range(3):
            t = t0 + 720 + 20 * k
            self._beat("colab-a1" if k % 2 == 0 else "colab-b1", t, project="proj-a" if k % 2 == 0 else "proj-b")
            self.assertEqual(self._alerts("proj-a", t + 1), {})
            self.assertEqual(len(self._alerts("proj-b", t + 1)), 1)


class EphemeralPhaseTest(unittest.TestCase):
    """#576：临时主机心跳支持 phase 字段（provisioning/staging/running/grace），非 running 阶段暂停 noprogress 与 ETA 推演。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._env = {
            "LABMON_STATE": str(self.root / "state"),
            "LABMON_HOSTS": str(self.root / "hosts.toml"),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
            "LABMON_LAN": "off",
        }
        self._old_env = {k: os.environ.get(k) for k in self._env}
        os.environ.update(self._env)
        (self.root / "hosts.toml").write_text("", encoding="utf-8")
        LS.set_marker(True, "test")
        PJ.put_config(
            "proj-a",
            'id = "proj-a"\ntitle = "测试项目 A"\ninterval = 60\nrefresh = 60\n',
            {},
            None,
            owner="alice",
        )
        self._p_lease = mock.patch.object(LS, "need", return_value=None)
        self._p_lease.start()

    def tearDown(self):
        self._p_lease.stop()
        for k, v in self._old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def _collect_snap(self, now: float) -> dict:
        cfg = PJ.load_cfg("proj-a")
        recs = EP.project_hosts("proj-a", now)
        for rec in recs:
            hid = rec["host_id"]
            cfg["hosts"].append({"id": hid, "label": rec.get("label") or hid, "ephemeral": True, "ssh": None, "returned": None})
            cfg["queues"].append({
                "id": f"ephemeral:{hid}", "host": hid, "root": f"ephemeral/{hid}",
                "jobs": EP.EPHEMERAL_QUEUE, "type": "ephemeral", "discover": False, "reg": True, "reg_live": True,
                "name": f"临时 · {rec.get('label') or hid}", "state_dir": None, "logs_dir": None, "hide_done_hours": 24,
            })
        probes = {h["id"]: EP.as_probe(h["id"], now) for h in cfg["hosts"] if h.get("ephemeral")}
        sd = self.root / "proj_out"
        sd.mkdir(parents=True, exist_ok=True)
        with mock.patch("labmon.collect.time.time", return_value=now):
            return C.build(cfg, probes, sd, glob_snap={"hosts": [], "projects": []})

    def test_phase_validation_and_push_throttle_bypass(self):
        """唯一实现 normalize_phase / effective_phase / push 校验、向后兼容与阶段切换放行 5s 节流。"""
        t0 = 1793900000.0
        # 1) 非法 phase 返回 400
        for bad in ("unknown", 123, ["staging"], "prep"):
            with self.assertRaises(EP.EphemeralError) as cm:
                EP.push({
                    "project": "proj-a", "host_id": "colab-ph-bad", "instance_id": "inst-bad",
                    "phase": bad, "jobs": [],
                }, who="alice", t=t0)
            self.assertEqual(cm.exception.code, 400)

        # 2) 省略 phase 时向后兼容默认为 running
        resp, wake = EP.push({
            "project": "proj-a", "host_id": "colab-ph-def", "instance_id": "inst-def",
            "jobs": [{"id": "j0", "status": "running", "start_ts": t0}],
        }, who="alice", t=t0)
        self.assertTrue(resp["ok"] and wake)
        ov0 = EP.overview_hosts([{"id": "proj-a"}], {}, {}, t0)[0]
        h0 = next(x for x in ov0 if x["id"] == "colab-ph-def")
        self.assertEqual(h0["phase"], "running")

        # 3) 大小写不敏感规整 + 阶段切换在 5s 节流内也放行并触发 wake=True
        resp1, wake1 = EP.push({
            "project": "proj-a", "host_id": "colab-ph-1", "instance_id": "inst-1",
            "phase": "STAGING",
            "jobs": [{"id": "j1", "status": "running", "start_ts": t0, "est_min": 20.0}],
        }, who="alice", t=t0)
        self.assertTrue(resp1["ok"] and wake1)
        # 1 秒后同阶段再推仍受 5s 节流拦截
        with self.assertRaises(EP.EphemeralError) as cm429:
            EP.push({
                "project": "proj-a", "host_id": "colab-ph-1", "instance_id": "inst-1",
                "phase": "staging",
                "jobs": [{"id": "j1", "status": "running", "start_ts": t0, "est_min": 20.0}],
            }, who="alice", t=t0 + 1.0)
        self.assertEqual(cm429.exception.code, 429)
        # 1.5 秒后切换到 running 放行节流并立即 wake=True
        resp2, wake2 = EP.push({
            "project": "proj-a", "host_id": "colab-ph-1", "instance_id": "inst-1",
            "phase": "running",
            "jobs": [{"id": "j1", "status": "running", "start_ts": t0, "est_min": 20.0}],
        }, who="alice", t=t0 + 1.5)
        self.assertTrue(resp2["ok"] and wake2)

        # 4) closing=True 清空 phase
        EP.push({
            "project": "proj-a", "host_id": "colab-ph-1", "instance_id": "inst-1",
            "closing": True, "released": True,
            "jobs": [{"id": "j1", "status": "done", "start_ts": t0, "end_ts": t0 + 10.0}],
        }, who="alice", t=t0 + 10.0)
        ov1, ended1 = EP.overview_hosts([{"id": "proj-a"}], {}, {}, t0 + 10.0)
        self.assertFalse(any(x["id"] == "colab-ph-1" for x in ov1), "已结束的实例不再是主机（#677）")
        self.assertTrue(next(x for x in ended1 if x["id"] == "colab-ph-1")["released"])
        self.assertIsNone(EP.as_probe("colab-ph-1", t0 + 10.0)[0]["phase"])

        # 5) 未传 phase 但带有效 grace_until 自动归一化为 grace；无有效 grace_until 时直传裸 grace 安全归回 running
        EP.push({
            "project": "proj-a", "host_id": "colab-ph-gr", "instance_id": "inst-gr",
            "grace_until": t0 + 900.0,
            "jobs": [{"id": "j_fail", "status": "failed", "rc": 1, "start_ts": t0 - 60, "end_ts": t0}],
        }, who="alice", t=t0)
        ov_gr = EP.overview_hosts([{"id": "proj-a"}], {}, {}, t0)[0]
        h_gr = next(x for x in ov_gr if x["id"] == "colab-ph-gr")
        self.assertEqual(h_gr["phase"], "grace")

        EP.push({
            "project": "proj-a", "host_id": "colab-ph-bare-gr", "instance_id": "inst-bare-gr",
            "phase": "grace",
            "jobs": [{"id": "j_run_bare", "status": "running", "start_ts": t0}],
        }, who="alice", t=t0)
        ov_bare = EP.overview_hosts([{"id": "proj-a"}], {}, {}, t0)[0]
        h_bare = next(x for x in ov_bare if x["id"] == "colab-ph-bare-gr")
        self.assertEqual(h_bare["phase"], "running")

    def test_staging_pauses_noprogress_and_eta_then_resumes_in_running(self):
        """真实上游构造器集成断言（EP.push -> EP.as_probe -> collect.build -> api.status）：
        准备阶段持续 40 分钟超估时不误触 noprogress、不污染速度曲线与 ETA；进入 running 后扣除准备耗时并正常推演 ETA 与判定停滞。"""
        from labmon import api as API

        t0 = 1793910000.0
        # 阶段 1：00:00 启动，est_min=15 分钟，处于 staging（下载权重）
        EP.push({
            "project": "proj-a", "host_id": "colab-stage", "instance_id": "inst-stage",
            "label": "Colab A100 #1", "phase": "staging", "started_at": t0,
            "jobs": [{
                "id": "train_big", "status": "running", "start_ts": t0,
                "est_min": 15.0, "last_line": "downloading weights 20GB...", "log_mtime": t0,
            }],
        }, who="alice", t=t0 + 60)
        snap1 = self._collect_snap(t0 + 60)
        h1 = next(h for h in snap1["hosts"] if h["id"] == "colab-stage")
        j1 = next(j for j in snap1["jobs"] if j["id"] == "train_big")
        self.assertEqual(h1["phase"], "staging")
        self.assertEqual(j1["phase"], "staging")
        self.assertIsNone(j1["eta_ts"])
        self.assertIsNone(j1["remaining_min"])
        self.assertEqual(j1["speed"], [])
        self.assertFalse(C.eta_by_progress(j1["eta_source"]))
        self.assertIn("准备中", j1["eta_source"])

        # 验证 labmon status 文本输出包含阶段标签与暂不推演 ETA（真实写盘 snapshot.json 经 API.status 读取）
        ST.save_json(PJ.out_dir("proj-a") / "snapshot.json", snap1)
        st_res = API.status("proj-a", glob={"hosts": []}, now=t0 + 60)
        self.assertEqual(st_res["rc"], 0)
        self.assertIn("在线（准备中）", st_res["out"])
        self.assertIn("阶段：准备中（暂不推演 ETA）", st_res["out"])

        # 阶段 2：持续 staging 满 40 分钟（远超 est_min=15m 且超过 NOPROG_MIN_S=30m，且无进度行）
        t_stage_end = t0 + 40 * 60
        EP.push({
            "project": "proj-a", "host_id": "colab-stage", "instance_id": "inst-stage",
            "label": "Colab A100 #1", "phase": "staging", "started_at": t0,
            "jobs": [{
                "id": "train_big", "status": "running", "start_ts": t0,
                "est_min": 15.0, "last_line": "extracting dataset...", "log_mtime": t0,
            }],
        }, who="alice", t=t_stage_end)
        snap2 = self._collect_snap(t_stage_end)
        alerts2 = [a["key"] for a in snap2["alerts"]]
        self.assertFalse(any(k.startswith("noprogress:") for k in alerts2), f"staging 阶段不应误报 noprogress：{alerts2}")
        j2 = next(j for j in snap2["jobs"] if j["id"] == "train_big")
        self.assertIsNone(j2.get("overrun_min"))
        self.assertIsNone(j2["eta_ts"])
        self.assertEqual(j2["speed"], [])

        # 阶段 3：第 40 分钟切入 running，并连续上报 PROGRESS 10/100（+5m）与 20/100（+10m）
        t_run1 = t_stage_end + 5 * 60
        EP.push({
            "project": "proj-a", "host_id": "colab-stage", "instance_id": "inst-stage",
            "label": "Colab A100 #1", "phase": "running", "started_at": t0,
            "jobs": [{
                "id": "train_big", "status": "running", "start_ts": t0,
                "est_min": 15.0, "progress": [10, 100], "last_line": "PROGRESS 10/100", "log_mtime": t_run1,
            }],
        }, who="alice", t=t_run1)
        snap3 = self._collect_snap(t_run1)
        j3 = next(j for j in snap3["jobs"] if j["id"] == "train_big")
        # 40 分钟准备耗时已扣除，此时有效 elapsed_min 应约 5 分钟（绝不把 40 分钟准备算成已超估时）
        self.assertLess(j3["elapsed_min"], 8.0)
        self.assertIsNone(j3.get("overrun_min"))

        t_run2 = t_stage_end + 10 * 60
        EP.push({
            "project": "proj-a", "host_id": "colab-stage", "instance_id": "inst-stage",
            "label": "Colab A100 #1", "phase": "running", "started_at": t0,
            "jobs": [{
                "id": "train_big", "status": "running", "start_ts": t0,
                "est_min": 15.0, "progress": [20, 100], "last_line": "PROGRESS 20/100", "log_mtime": t_run2,
            }],
        }, who="alice", t=t_run2)
        snap4 = self._collect_snap(t_run2)
        j4 = next(j for j in snap4["jobs"] if j["id"] == "train_big")
        self.assertEqual(j4["phase"], "running")
        self.assertTrue(C.eta_by_progress(j4["eta_source"]))
        self.assertAlmostEqual(j4["rate_per_min"], 2.0, delta=0.1)
        # 剩余 80 步 / 2 步每分 = 40 分钟，不因前面 40 分钟 staging 扭曲
        self.assertAlmostEqual(j4["remaining_min"], 40.0, delta=1.0)
        self.assertIsNotNone(j4["eta_ts"])

        # 阶段 4：另起一个进入 running 后一直无进度且超估时满 35 分钟的任务，确认恢复正常触发 noprogress
        t_np0 = t0 + 10000.0
        EP.push({
            "project": "proj-a", "host_id": "colab-np", "instance_id": "inst-np",
            "phase": "provisioning", "started_at": t_np0,
            "jobs": [{"id": "stuck_job", "status": "running", "start_ts": t_np0, "est_min": 10.0, "log_mtime": t_np0}],
        }, who="alice", t=t_np0 + 300)
        self._collect_snap(t_np0 + 300)
        # 切到 running 后再跑 35 分钟无进度
        t_np_run = t_np0 + 300 + 35 * 60
        EP.push({
            "project": "proj-a", "host_id": "colab-np", "instance_id": "inst-np",
            "phase": "running", "started_at": t_np0,
            "jobs": [{"id": "stuck_job", "status": "running", "start_ts": t_np0, "est_min": 10.0, "log_mtime": t_np_run - 60}],
        }, who="alice", t=t_np_run)
        snap_np = self._collect_snap(t_np_run)
        self.assertTrue(
            any(a["key"].startswith("noprogress:stuck_job") for a in snap_np["alerts"]),
            f"进入 running 超估时满 30m 且无进度应恢复触发 noprogress：{snap_np['alerts']}",
        )

    def test_client_phase_cli_log_parser_and_tracker(self):
        """客户端 labmon_ephemeral.py：--phase 参数、行首严格 PHASE 日志行解析（含误匹配反例）、set_phase 与 --fail-grace 自动切 grace。"""
        # 1) parse_phase / normalize_phase（锚定行首且区分大小写，防止模型日志误切）
        self.assertEqual(LE.parse_phase("PHASE staging downloading model"), "staging")
        self.assertEqual(LE.parse_phase("PHASE running"), "running")
        self.assertIsNone(LE.parse_phase("[info] PHASE running step=0"))
        self.assertIsNone(LE.parse_phase("entering phase staging weights"))
        self.assertIsNone(LE.parse_phase("loss in phase grace = 0.2"))
        self.assertIsNone(LE.parse_phase("PHASE RUNNING"))
        self.assertIsNone(LE.parse_phase("PHASE invalid"))
        with self.assertRaises(ValueError):
            LE.normalize_phase("bad_phase")

        # 2) CLI --phase 校验（run 与 attach 共用）
        ap = LE.build_parser()
        p_run = ap.parse_args(["run", "--project", "proj-a", "--job", "j1", "--phase", "staging", "--", "echo", "hi"])
        self.assertEqual(p_run.phase, "staging")
        p_att = ap.parse_args(["attach", "--project", "proj-a", "--job", "j1", "--pid", "123", "--phase", "provisioning"])
        self.assertEqual(p_att.phase, "provisioning")

        # 3) Tracker 初始阶段、feed_line 切换、set_phase(push=True) 与 fail-grace 自动切 grace
        sent: list[dict] = []

        def fake_post(url, token, body, timeout=15.0, ca=None):
            sent.append(json.loads(json.dumps(body)))
            return 200, {"ok": True, "warnings": []}

        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", return_value=True):
            tr = LE.EphemeralTracker(
                url="http://127.0.0.1:9", token="lm_test", project="proj-a",
                host_id="colab-cli-ph", job="job_ph", interval=999,
                phase="staging", fail_grace=0.1, poster=fake_post,
            )
            self.assertEqual(tr.phase, "staging")
            p0 = tr.build_payload(closing=False)
            self.assertEqual(p0["phase"], "staging")

            tr.feed_line("PHASE running start training")
            self.assertEqual(tr.phase, "running")
            p1 = tr.build_payload(closing=False)
            self.assertEqual(p1["phase"], "running")

            tr.set_phase("provisioning", push=True)
            self.assertEqual(tr.phase, "provisioning")
            self.assertEqual(sent[-1]["phase"], "provisioning")

            # 非零退出进入 fail_grace 时在线保修心跳自动携带 phase="grace"
            tr.finish(ok=False, rc=1, note="boom")
        grace_pushes = [b for b in sent if not b["closing"] and b["jobs"][0]["status"] == "failed"]
        self.assertGreaterEqual(len(grace_pushes), 1)
        self.assertEqual(grace_pushes[0]["phase"], "grace")
        self.assertNotIn("phase", sent[-1])

    def test_mid_run_switch_preserves_elapsed_and_actual_min(self):
        """P2-1 回归：running 已跑 N 分钟（无进度）后动态切 staging 再切回，不丢失历史 elapsed_min，完成后 actual_min 只扣准备期。"""
        t0 = 1793920000.0
        # 1) 先在 running 跑 100 分钟（无 PROGRESS）
        EP.push({
            "project": "proj-a", "host_id": "colab-mid", "instance_id": "inst-mid",
            "phase": "running", "started_at": t0,
            "jobs": [{"id": "j_mid", "status": "running", "start_ts": t0, "est_min": 200.0, "log_mtime": t0 + 6000}],
        }, who="alice", t=t0 + 6000)
        snap_r1 = self._collect_snap(t0 + 6000)
        j_r1 = next(j for j in snap_r1["jobs"] if j["id"] == "j_mid")
        self.assertAlmostEqual(j_r1["elapsed_min"], 100.0, delta=0.5)

        # 2) 第 101 分钟动态切 staging，持续 10 分钟（+6060 -> +6660）
        EP.push({
            "project": "proj-a", "host_id": "colab-mid", "instance_id": "inst-mid",
            "phase": "staging", "started_at": t0,
            "jobs": [{"id": "j_mid", "status": "running", "start_ts": t0, "est_min": 200.0, "log_mtime": t0 + 6060}],
        }, who="alice", t=t0 + 6060)
        snap_s1 = self._collect_snap(t0 + 6060)
        j_s1 = next(j for j in snap_s1["jobs"] if j["id"] == "j_mid")
        # 绝不能把前面 100 分钟扣成 0（必须保留 ~101 分钟）
        self.assertGreater(j_s1["elapsed_min"], 99.0)

        EP.push({
            "project": "proj-a", "host_id": "colab-mid", "instance_id": "inst-mid",
            "phase": "staging", "started_at": t0,
            "jobs": [{"id": "j_mid", "status": "running", "start_ts": t0, "est_min": 200.0, "log_mtime": t0 + 6660}],
        }, who="alice", t=t0 + 6660)
        snap_s2 = self._collect_snap(t0 + 6660)
        j_s2 = next(j for j in snap_s2["jobs"] if j["id"] == "j_mid")
        # staging 持续 10 分钟被扣除，elapsed_min 维持在 ~101 分钟
        self.assertAlmostEqual(j_s2["elapsed_min"], 101.0, delta=0.5)

        # 3) 切回 running 再跑 20 分钟后完成（总墙钟 131 分钟，其中 staging 10 分钟 -> actual_min ≈ 121 分钟）
        EP.push({
            "project": "proj-a", "host_id": "colab-mid", "instance_id": "inst-mid",
            "phase": "running", "started_at": t0,
            "jobs": [{"id": "j_mid", "status": "running", "start_ts": t0, "est_min": 200.0, "log_mtime": t0 + 7860}],
        }, who="alice", t=t0 + 7860)
        snap_r2 = self._collect_snap(t0 + 7860)
        j_r2 = next(j for j in snap_r2["jobs"] if j["id"] == "j_mid")
        self.assertAlmostEqual(j_r2["elapsed_min"], 121.0, delta=0.5)

        EP.push({
            "project": "proj-a", "host_id": "colab-mid", "instance_id": "inst-mid",
            "closing": True, "released": True, "started_at": t0,
            "jobs": [{"id": "j_mid", "status": "done", "start_ts": t0, "end_ts": t0 + 7860, "rc": 0}],
        }, who="alice", t=t0 + 7860)
        snap_done = self._collect_snap(t0 + 7860)
        j_done = next(j for j in snap_done["jobs"] if j["id"] == "j_mid")
        self.assertAlmostEqual(j_done["actual_min"], 121.0, delta=0.5)

    def test_staging_preserves_log_silent_alert_while_pausing_noprogress(self):
        """P2-2 回归：staging 阶段暂停 noprogress，但日志静默超过 log_silent_min 仍正常触发 log_silent 与长静默阶梯告警。"""
        cur_ver = PJ.get_config("proj-a")["ver"]
        PJ.put_config(
            "proj-a",
            'id = "proj-a"\ntitle = "测试项目 A"\ninterval = 60\nrefresh = 60\n[alerts]\nlog_silent_min = 30\n',
            {},
            cur_ver,
            owner="alice",
        )
        t0 = 1793930000.0
        # 1) staging 下日志静默 45 分钟（超 est_min=15m、超 NOPROG_MIN_S=30m、超 log_silent_min=30m）
        t1 = t0 + 45 * 60
        EP.push({
            "project": "proj-a", "host_id": "colab-sil", "instance_id": "inst-sil",
            "phase": "staging", "started_at": t0,
            "jobs": [{"id": "dl_stuck", "status": "running", "start_ts": t0, "est_min": 15.0, "log_mtime": t0}],
        }, who="alice", t=t1)
        snap1 = self._collect_snap(t1)
        keys1 = [a["key"] for a in snap1["alerts"]]
        self.assertFalse(any(k.startswith("noprogress:") for k in keys1), f"staging 不应触发 noprogress：{keys1}")
        self.assertIn(f"log_silent:dl_stuck:{int(t0)}", keys1, f"staging 日志静默 45m 应触发 log_silent：{keys1}")

        # 2) 继续静默至 90 分钟：silent_s 未被准备期扣成 0，正常触发 1h 阶梯升级
        t2 = t0 + 90 * 60
        EP.push({
            "project": "proj-a", "host_id": "colab-sil", "instance_id": "inst-sil",
            "phase": "staging", "started_at": t0,
            "jobs": [{"id": "dl_stuck", "status": "running", "start_ts": t0, "est_min": 15.0, "log_mtime": t0}],
        }, who="alice", t=t2)
        snap2 = self._collect_snap(t2)
        keys2 = [a["key"] for a in snap2["alerts"]]
        self.assertFalse(any(k.startswith("noprogress:") for k in keys2), f"staging 不应触发 noprogress：{keys2}")
        self.assertIn(f"log_silent:dl_stuck:{int(t0)}:1h", keys2, f"staging 日志静默 90m 应触发 log_silent:1h 阶梯：{keys2}")

    def test_client_drops_prep_progress_when_switching_to_running(self):
        """审查回归：准备阶段打过的进度（如下载 PROGRESS 1/1）在切回 running 时丢掉，日志 PHASE 行与 set_phase 两个入口一致。"""
        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            for via_log in (True, False):
                tr = LE.EphemeralTracker(url="http://127.0.0.1:9", token="lm_test", project="proj-a", host_id="colab-pp",
                                         job="job_pp", interval=999, phase="staging", poster=lambda *a, **k: (200, {"ok": True}))
                tr.feed_line("PROGRESS 1/1 weights downloaded")
                self.assertEqual(tr.build_payload()["jobs"][0]["progress"], [1, 1])
                if via_log:
                    tr.feed_line("PHASE running")
                else:
                    tr.set_phase("running")
                self.assertIsNone(tr.build_payload()["jobs"][0]["progress"], via_log)
                tr.feed_line("PROGRESS 3/100")
                tr.set_phase("running")                      # 已在 running 再设一次不清
                self.assertEqual(tr.build_payload()["jobs"][0]["progress"], [3, 100])

    def test_client_phase_and_progress_on_same_line_keep_progress(self):
        """审查回归：准备期客户端收到同一行 `PHASE running PROGRESS 10/100` 时先切阶段再记进度，进度不丢；
        经 EP.push → collect.build 后看板有这次进度，不在随后无新进度时误报 noprogress。"""
        t0 = 1794010000.0
        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            tr = LE.EphemeralTracker(url="http://127.0.0.1:9", token="lm_test", project="proj-a", host_id="colab-same",
                                     job="job_same", interval=999, phase="staging", poster=lambda *a, **k: (200, {"ok": True}))
            tr.feed_line("PROGRESS 1/1 weights downloaded")
            tr.feed_line("PHASE running PROGRESS 10/100")
            body = tr.build_payload()
        self.assertEqual(body["phase"], "running")
        self.assertEqual(body["jobs"][0]["progress"], [10, 100])
        body["started_at"] = t0
        body["jobs"][0].update(start_ts=t0, est_min=5.0, log_mtime=t0 + 60)
        body.pop("client_t", None)
        EP.push(body, who="alice", t=t0 + 60)
        j = next(x for x in self._collect_snap(t0 + 60)["jobs"] if x["id"] == "job_same")
        self.assertEqual(j["progress"], [10, 100])

    def test_first_seen_in_staging_with_zero_progress_still_deducts_prep(self):
        """审查回归：第一次采到就在 staging 且带 0/N 进度，准备耗时照样扣掉，切回 running 不立刻超估时、不误报 noprogress。"""
        t0 = 1793950000.0
        t_stage = t0 + 40 * 60
        EP.push({"project": "proj-a", "host_id": "colab-zero", "instance_id": "inst-zero", "phase": "staging", "started_at": t0,
                 "jobs": [{"id": "j_zero", "status": "running", "start_ts": t0, "est_min": 5.0, "progress": [0, 100], "log_mtime": t_stage}]},
                who="alice", t=t_stage)
        self._collect_snap(t_stage)
        t_run = t_stage + 60
        EP.push({"project": "proj-a", "host_id": "colab-zero", "instance_id": "inst-zero", "phase": "running", "started_at": t0,
                 "jobs": [{"id": "j_zero", "status": "running", "start_ts": t0, "est_min": 5.0, "progress": [0, 100], "log_mtime": t_run}]},
                who="alice", t=t_run)
        snap = self._collect_snap(t_run)
        j = next(x for x in snap["jobs"] if x["id"] == "j_zero")
        self.assertLess(j["elapsed_min"], 3.0)
        self.assertIsNone(j.get("overrun_min"))
        self.assertFalse(any(a["key"].startswith("noprogress:") for a in snap["alerts"]), snap["alerts"])

    def test_mid_run_staging_does_not_stretch_progress_rate(self):
        """审查回归：running 已有进度采样后切 staging 一小时再切回，速度与剩余只按切回后的进度算，不把准备耗时摊进速度。"""
        t0 = 1793940000.0

        def push(t, phase, prog=None):
            job = {"id": "j_rate", "status": "running", "start_ts": t0, "est_min": 300.0, "log_mtime": t}
            if prog:
                job["progress"] = prog
            EP.push({"project": "proj-a", "host_id": "colab-rate", "instance_id": "inst-rate",
                     "phase": phase, "started_at": t0, "jobs": [job]}, who="alice", t=t)
            return next(j for j in self._collect_snap(t)["jobs"] if j["id"] == "j_rate")

        push(t0 + 5 * 60, "running", [10, 100])
        push(t0 + 10 * 60, "running", [20, 100])            # 2 步/分
        push(t0 + 11 * 60, "staging")
        t_back = t0 + 71 * 60
        push(t_back, "staging")                              # 准备了一小时
        j = push(t_back + 5 * 60, "running", [30, 100])      # 切回后 5 分钟 10 步，仍是 2 步/分
        self.assertTrue(C.eta_by_progress(j["eta_source"]), j["eta_source"])
        self.assertAlmostEqual(j["rate_per_min"], 2.0, delta=0.2)
        self.assertAlmostEqual(j["remaining_min"], 35.0, delta=3.0)

    def test_project_all_done_unknown_while_a_lane_is_preparing(self):
        """审查回归：一台临时主机还在 staging（估时 120 分钟）、另一台 running（估时 5 分钟）时，项目级“全部完成”保持未知，
        不能只取在跑那条的 5 分钟；准备那台切回 running 后恢复按各车道最晚算。"""
        t0 = 1793960000.0
        now = t0 + 10 * 60
        EP.push({"project": "proj-a", "host_id": "colab-prep", "instance_id": "inst-prep", "phase": "staging", "started_at": t0,
                 "jobs": [{"id": "j_prep", "status": "running", "start_ts": t0, "est_min": 120.0, "log_mtime": now}]},
                who="alice", t=now)
        EP.push({"project": "proj-a", "host_id": "colab-run", "instance_id": "inst-run", "phase": "running", "started_at": now - 60,
                 "jobs": [{"id": "j_run", "status": "running", "start_ts": now - 60, "est_min": 5.0, "log_mtime": now}]},
                who="alice", t=now)
        snap = self._collect_snap(now)
        lanes = {ln["host"]: ln for ln in snap["lanes"]}
        self.assertTrue(lanes["colab-prep"]["prep"])
        self.assertFalse(lanes["colab-run"]["prep"])
        self.assertIsNotNone(lanes["colab-run"]["eta_ts"])
        self.assertIsNone(snap["all_done_ts"])
        t1 = now + 60
        EP.push({"project": "proj-a", "host_id": "colab-prep", "instance_id": "inst-prep", "phase": "running", "started_at": t0,
                 "jobs": [{"id": "j_prep", "status": "running", "start_ts": t0, "est_min": 120.0, "log_mtime": t1}]},
                who="alice", t=t1)
        EP.push({"project": "proj-a", "host_id": "colab-run", "instance_id": "inst-run", "phase": "running", "started_at": now - 60,
                 "jobs": [{"id": "j_run", "status": "running", "start_ts": now - 60, "est_min": 5.0, "log_mtime": t1}]},
                who="alice", t=t1)
        snap = self._collect_snap(t1)
        lanes = {ln["host"]: ln for ln in snap["lanes"]}
        self.assertFalse(lanes["colab-prep"]["prep"])
        self.assertEqual(snap["all_done_ts"], max(lanes["colab-prep"]["eta_ts"], lanes["colab-run"]["eta_ts"]))
        self.assertGreater(snap["all_done_ts"], t1 + 60 * 60)

    def test_overview_plan_lane_marks_prep_through_lite_view(self):
        """审查回归：总览各处“全部跑完”只汇总推演车道；准备中的临时主机车道带 prep，经 lite 视图（_lite_plan_todo）照样带到页面，
        页面据此把完成汇总写未知，占用条仍有 t1 可画；切回 running 后 prep 去掉。"""
        t0 = 1793970000.0
        now = t0 + 40 * 60

        def lane_at(t, phase):
            EP.push({"project": "proj-a", "host_id": "colab-ov", "instance_id": "inst-ov", "phase": phase, "started_at": t0,
                     "jobs": [{"id": "j_ov", "status": "running", "start_ts": t0, "est_min": 120.0, "log_mtime": t}]},
                    who="alice", t=t)
            h = next(x for x in EP.overview_hosts([{"id": "proj-a"}], {}, {}, t)[0] if x["id"] == "colab-ov")
            nst = json.loads(json.dumps(h["status"]))
            U._lite_plan_todo(nst)
            return h["status"]["plan"]["lanes"][0], nst["plan"]["lanes"][0]

        full, lite = lane_at(now, "staging")
        self.assertTrue(full["prep"])
        self.assertTrue(lite["prep"])
        self.assertTrue(full["jobs"][0]["t1"])                 # 占用条照样有结束可画
        full, lite = lane_at(now + 60, "running")
        self.assertFalse(full["prep"])
        self.assertFalse(lite["prep"])

    def test_overview_timeline_prep_bar_ends_now_with_phase(self):
        """审查回归：准备中的任务在总览占用时间线上只画到现在、不外推估时结束，并带阶段（ph）给悬停；切回 running 后照常外推。"""
        t0 = 1794000000.0
        now = t0 + 40 * 60

        def occ_row(t, phase):
            EP.push({"project": "proj-a", "host_id": "colab-tl", "instance_id": "inst-tl", "phase": phase, "started_at": t0,
                     "gpus": [{"index": 0, "name": "T4", "mem_total": 15360, "mem_used": 1024, "util": 50}],
                     "jobs": [{"id": "j_tl", "status": "running", "start_ts": t0, "est_min": 120.0, "gpus": [0], "log_mtime": t}]},
                    who="alice", t=t)
            hs = EP.overview_hosts([{"id": "proj-a"}], {}, {}, t)[0]
            occ = O.occupancy(hs, [{"id": "proj-a"}], t - 86400)
            return next(r for r in occ.get("colab-tl") or [] if r["n"] == "j_tl")

        r = occ_row(now, "staging")
        self.assertLessEqual(r["t1"], now + 60, r)
        self.assertEqual(r.get("ph"), "staging")
        r = occ_row(now + 60, "running")
        self.assertGreater(r["t1"], now + 60 * 60, r)
        self.assertNotIn("ph", r)

    def test_first_seen_prep_backfill_keeps_log_silent_baseline(self):
        """审查回归：首次采到时已准备 40 分钟、末次日志在第 39 分钟，回填的准备耗时只有日志之后那 1 分钟算进静默扣除；
        切回 running 后再静默 64 分钟，log_silent 应升到 :1h 档，而不是把整段准备期都从静默里扣掉。"""
        cur_ver = PJ.get_config("proj-a")["ver"]
        PJ.put_config("proj-a", 'id = "proj-a"\ntitle = "测试项目 A"\ninterval = 60\nrefresh = 60\n[alerts]\nlog_silent_min = 30\n',
                      {}, cur_ver, owner="alice")
        t0 = 1793980000.0
        mt = t0 + 39 * 60

        def push(t, phase):
            EP.push({"project": "proj-a", "host_id": "colab-bl", "instance_id": "inst-bl", "phase": phase, "started_at": t0,
                     "jobs": [{"id": "j_bl", "status": "running", "start_ts": t0, "est_min": 600.0, "log_mtime": mt}]},
                    who="alice", t=t)
            return [a["key"] for a in self._collect_snap(t)["alerts"]]

        push(t0 + 40 * 60, "staging")
        push(t0 + 41 * 60, "running")                       # 切回运行态，没有新日志
        keys = push(t0 + 41 * 60 + 64 * 60, "running")      # 末次日志之后已静默 66 分钟，其中准备期只占 2 分钟
        self.assertIn(f"log_silent:j_bl:{int(t0)}:1h", keys, keys)


class TestEphemeralMultiTask578(unittest.TestCase):
    """Issue #578：单临时主机同 host_id 顺序复用多任务、交棒保活不误报掉线与统一释放。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._old_state = os.environ.get("LABMON_STATE")
        self._old_hosts = os.environ.get("LABMON_HOSTS")
        self._old_lan = os.environ.get("LABMON_LAN")
        os.environ["LABMON_STATE"] = self._tmp.name
        os.environ["LABMON_HOSTS"] = str(Path(self._tmp.name) / "hosts.toml")
        os.environ["LABMON_LAN"] = "off"
        DP.RUNNING["started"] = 0
        LS.set_marker(True, "test")
        _reg_project("proj-a", owner="alice", title="多任务测试项目")

    def tearDown(self):
        for k, v in (("LABMON_STATE", self._old_state), ("LABMON_HOSTS", self._old_hosts), ("LABMON_LAN", self._old_lan)):
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self._tmp.cleanup()

    def _build_project_snap(self, now: float) -> dict:
        cfg = PJ.load_cfg("proj-a")
        with mock.patch.object(C.time, "time", return_value=now):
            return C.collect(cfg, use_ssh=False, write_html=False)

    def test_server_merge_jobs_handover_deadline_and_timeout_release(self):
        """服务端：校验非法字段、交棒期保活不报 ephemeral_down、merge_jobs 保留历史终态、交棒超时自动 released=True、运行中超时仍报 ephemeral_down。"""
        now = 1793900000.0
        # 1) 非法字段回 400
        for bad_body in (
            {"merge_jobs": "yes"},
            {"handover_until": -10},
            {"handover_until": True},
            {"task_total": 0},
            {"task_total": True},
            {"task_total": EP.JOBS_MAX + 1},
        ):
            with self.assertRaises(EP.EphemeralError) as cm:
                EP.push({
                    "project": "proj-a", "host_id": "colab-m1", "instance_id": "inst-m1",
                    "jobs": [{"id": "j1", "status": "done", "rc": 0}],
                    **bad_body,
                }, who="alice", t=now)
            self.assertEqual(cm.exception.code, 400)

        # 2) 任务 1 开跑（task_total=3）
        _, wake1 = EP.push({
            "project": "proj-a", "host_id": "colab-m1", "instance_id": "inst-m1",
            "label": "Colab A100 复用", "ttl_s": 180, "client_t": now, "task_total": 3,
            "jobs": [{"id": "j1", "status": "running", "gpus": [0], "start_ts": now - 60}],
        }, who="alice", t=now)
        self.assertTrue(wake1)

        # 3) 1 秒后（< 5s 节流窗）任务 1 结束并进入 600s 交棒待命：放行节流，不报 429
        _, wake2 = EP.push({
            "project": "proj-a", "host_id": "colab-m1", "instance_id": "inst-m1",
            "label": "Colab A100 复用", "ttl_s": 180, "client_t": now + 1, "closing": False,
            "handover_until": now + 1 + 600, "merge_jobs": True,
            "jobs": [{"id": "j1", "status": "done", "gpus": [0], "start_ts": now - 60, "end_ts": now + 1, "rc": 0}],
        }, who="alice", t=now + 1)
        self.assertTrue(wake2)

        # 4) 推进时钟到 now+400（超过 ttl_s=180 但未超 handover_until=now+601）：仍在线，真实上游 collect.build 零 ephemeral_down
        #    且交棒态内 1 秒后再刷新 handover_until 受 5s 节流保护（防高频刷新绕过限流）
        with self.assertRaises(EP.EphemeralError) as cm_rate:
            EP.push({
                "project": "proj-a", "host_id": "colab-m1", "instance_id": "inst-m1",
                "label": "Colab A100 复用", "ttl_s": 180, "client_t": now + 2, "closing": False,
                "handover_until": now + 2 + 600, "merge_jobs": True,
                "jobs": [{"id": "j1", "status": "done", "gpus": [0], "start_ts": now - 60, "end_ts": now + 1, "rc": 0}],
            }, who="alice", t=now + 2)
        self.assertEqual(cm_rate.exception.code, 429)

        t_ho = now + 400
        snap_ho = self._build_project_snap(t_ho)
        hd_ho = next(h for h in snap_ho["hosts"] if h["id"] == "colab-m1")
        self.assertTrue(hd_ho["ok"])
        self.assertEqual(hd_ho["handover_until"], now + 601.0)
        self.assertEqual(hd_ho["task_progress"], {"done": 1, "failed": 0, "running": 0, "queued": 0, "total": 3, "current": None, "running_ids": [], "par": 1})
        self.assertFalse(any(a["key"].startswith("ephemeral_down:") for a in snap_ho["alerts"]))
        # API.status 真实上游集成断言（直接读取 C.collect 落盘快照，零 mock）
        st_res = API.status("proj-a", glob={}, now=t_ho)
        self.assertIn("待交棒", st_res["out"])
        self.assertIn("多任务 1/3 完成", st_res["out"])

        # 5) 2 秒内任务 2 经同 host_id + instance_id + merge_jobs=True 接入：保留 j1(done)、清空 handover_until、连续展示 1/3 与当前 j2
        _, wake3 = EP.push({
            "project": "proj-a", "host_id": "colab-m1", "instance_id": "inst-m1",
            "label": "Colab A100 复用", "ttl_s": 180, "client_t": t_ho + 1, "closing": False,
            "merge_jobs": True,
            "jobs": [{"id": "j2", "status": "running", "gpus": [0], "start_ts": t_ho + 1}],
        }, who="alice", t=t_ho + 1)
        self.assertTrue(wake3)
        ov_mid = {h["id"]: h for h in EP.overview_hosts([{"id": "proj-a"}], {}, {}, t_ho + 1)[0]}
        h_mid = ov_mid["colab-m1"]
        self.assertTrue(h_mid["worker_up"])
        self.assertIsNone(h_mid["handover_until"])
        self.assertEqual(h_mid["task_progress"], {"done": 1, "failed": 0, "running": 1, "queued": 0, "total": 3, "current": "j2", "running_ids": ["j2"], "par": 1})
        self.assertEqual([r["name"] for r in h_mid["done"]], ["j1"])
        self.assertEqual([r["name"] for r in h_mid["status"]["running"]], ["j2"])

        # 6) 若任务 2 运行中（即使错误带了 handover_until）发生心跳超时：仍严格按 ttl_s 判失联并触发 ephemeral_down
        t_lost = t_ho + 250
        snap_lost = self._build_project_snap(t_lost)
        hd_lost = next(h for h in snap_lost["hosts"] if h["id"] == "colab-m1")
        self.assertFalse(hd_lost["ok"])
        self.assertFalse(hd_lost["released"])
        self.assertTrue(any(a["key"] == "ephemeral_down:colab-m1:inst-m1" for a in snap_lost["alerts"]))

        # 7) 另起一台交棒等待超时的实例：无 running 任务超时自动标 released=True 且不触发 ephemeral_down
        EP.push({
            "project": "proj-a", "host_id": "colab-ho-to", "instance_id": "inst-ho-to",
            "ttl_s": 180, "client_t": now, "closing": False, "handover_until": now + 300, "task_total": 2,
            "jobs": [{"id": "s1", "status": "done", "rc": 0, "start_ts": now - 60, "end_ts": now}],
        }, who="alice", t=now)
        snap_to = self._build_project_snap(now + 350)
        hd_to = next(h for h in snap_to["hosts"] if h["id"] == "colab-ho-to")
        self.assertFalse(hd_to["ok"])
        self.assertTrue(hd_to["released"])
        self.assertIn("交棒等待超时", hd_to["release_reason"])
        self.assertFalse(any(a["key"].startswith("ephemeral_down:colab-ho-to") for a in snap_to["alerts"]))

    def test_server_same_instance_rerun_failed_job_resets_start_ts(self):
        """同 instance_id 原地重跑已失败同名任务时，重新记录新 start_ts 与峰值，不锁死上次失败时间。"""
        now = 1793910000.0
        EP.push({
            "project": "proj-a", "host_id": "colab-rr", "instance_id": "inst-rr",
            "client_t": now, "jobs": [{"id": "exp1", "status": "failed", "rc": 1, "start_ts": now - 500, "end_ts": now - 400, "vram_peak": 12000.0}],
        }, who="alice", t=now)
        EP.push({
            "project": "proj-a", "host_id": "colab-rr", "instance_id": "inst-rr",
            "client_t": now + 20, "jobs": [{"id": "exp1", "status": "running", "start_ts": now + 20, "vram_peak": 3000.0}],
        }, who="alice", t=now + 20)
        rec = EP.tick(now + 20)[0]
        self.assertEqual(rec["jobs"][0]["start_ts"], now + 20.0)
        self.assertEqual(rec["jobs"][0]["vram_peak"], 3000.0)

    def test_cli_keep_vm_cross_process_handover_and_release(self):
        """客户端 CLI 跨进程 run --keep-vm 自动接续同 instance_id + merge_jobs，会话文件零令牌，release 统一释放。"""
        sess_path = str(Path(self._tmp.name) / "sess_colab_kv.json")
        unassigned: list[bool] = []
        sent_bodies: list[dict] = []
        t_cur = [1793920000.0]

        def srv_post(url, token, body, timeout=15.0, ca=None):
            t_cur[0] += 1.0
            sent_bodies.append(json.loads(json.dumps(body)))
            resp, _ = EP.push(body, who="alice", t=t_cur[0])
            return 200, resp

        with mock.patch.object(LE, "post_push", side_effect=srv_post), \
                mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: unassigned.append(True) or True):
            # 1) 任务 1：--keep-vm --batch-total 2
            rc1 = LE.main([
                "run", "--url", "http://127.0.0.1:9", "--token", "lm_secret_tok",
                "--project", "proj-a", "--host-id", "colab-kv", "--job", "step1",
                "--keep-vm", "--handover-grace", "600", "--batch-total", "2",
                "--session-file", sess_path, "--unassign",
                "--", sys.executable, "-c", "print('PROGRESS 1/1')",
            ])
            self.assertEqual(rc1, 0)
            self.assertEqual(unassigned, [], "--keep-vm 任务完成不应释放实例")
            self.assertTrue(Path(sess_path).is_file())
            raw_sess = Path(sess_path).read_text(encoding="utf-8")
            self.assertNotIn("lm_secret_tok", raw_sess, "本地会话文件绝不得落盘令牌")
            sess_data = json.loads(raw_sess)
            self.assertEqual(sess_data["host_id"], "colab-kv")
            iid1 = sess_data["instance_id"]

            # 校验服务端仍在线待交棒、进度 1/2
            ov1 = {h["id"]: h for h in EP.overview_hosts([{"id": "proj-a"}], {}, {}, t_cur[0] + 10)[0]}
            self.assertTrue(ov1["colab-kv"]["worker_up"])
            self.assertIsNotNone(ov1["colab-kv"]["handover_until"])
            self.assertEqual(ov1["colab-kv"]["task_progress"]["done"], 1)
            self.assertEqual(ov1["colab-kv"]["task_progress"]["total"], 2)

            # 2) 任务 2：不传 --instance-id，自动接续同一 instance_id 且保留 step1 历史
            rc2 = LE.main([
                "run", "--url", "http://127.0.0.1:9", "--token", "lm_secret_tok",
                "--project", "proj-a", "--host-id", "colab-kv", "--job", "step2",
                "--keep-vm", "--session-file", sess_path,
                "--", sys.executable, "-c", "print('PROGRESS 2/2')",
            ])
            self.assertEqual(rc2, 0)
            self.assertEqual(unassigned, [])
            ov2 = {h["id"]: h for h in EP.overview_hosts([{"id": "proj-a"}], {}, {}, t_cur[0] + 10)[0]}
            self.assertEqual(ov2["colab-kv"]["instance_id"], iid1)
            self.assertEqual(ov2["colab-kv"]["task_progress"], {"done": 2, "failed": 0, "running": 0, "queued": 0, "total": 2, "current": None, "running_ids": [], "par": 1})

            # 3) 显式 release --unassign：合并保留 2 条已完成任务、标 released=True、清会话文件并释放 VM
            rc3 = LE.main([
                "release", "--url", "http://127.0.0.1:9", "--token", "lm_secret_tok",
                "--project", "proj-a", "--host-id", "colab-kv",
                "--session-file", sess_path, "--unassign",
            ])
            self.assertEqual(rc3, 0)
            self.assertEqual(len(unassigned), 1)
            self.assertFalse(Path(sess_path).exists(), "释放后应清理本地会话文件")
            ov3, ended3 = EP.overview_hosts([{"id": "proj-a"}], {}, {}, t_cur[0] + 10)
            self.assertFalse(any(h["id"] == "colab-kv" for h in ov3))
            e3 = next(e for e in ended3 if e["id"] == "colab-kv")
            self.assertTrue(e3["released"])
            self.assertEqual(len(e3["done"]), 2)
            self.assertEqual(EP.as_probe("colab-kv", t_cur[0] + 10)[0]["task_progress"]["done"], 2)

    def test_cli_batch_sequential_success_continue_and_remote_stop(self):
        """单进程 batch：顺序执行全量 queued→running→done 不断连、--continue-on-fail 与远程 stop 优先释放。"""
        unassigned: list[bool] = []
        sent: list[dict] = []
        t_cur = [1793930000.0]

        def srv_post(url, token, body, timeout=15.0, ca=None):
            t_cur[0] += 1.0
            sent.append(json.loads(json.dumps(body)))
            resp, _ = EP.push(body, who="alice", t=t_cur[0])
            return 200, resp

        py = sys.executable.replace("\\", "/")
        # 1) 全成功 3 条顺序任务：仅最后一次发送 closing=True + released=True + unassign
        tf_ok = Path(self._tmp.name) / "jobs_ok.txt"
        tf_ok.write_text(
            f"b1 | {py} -c \"print('PROGRESS 1/1')\"\n"
            f"b2 | {py} -c \"print('PROGRESS 1/1')\"\n"
            f"b3 | {py} -c \"print('PROGRESS 1/1')\"\n",
            encoding="utf-8",
        )
        with mock.patch.object(LE, "post_push", side_effect=srv_post), \
                mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: unassigned.append(True) or True):
            rc = LE.main([
                "batch", "--url", "http://127.0.0.1:9", "--token", "lm_tok",
                "--project", "proj-a", "--host-id", "colab-batch-ok", "--unassign",
                "--jobs", str(tf_ok),
            ])
        self.assertEqual(rc, 0)
        self.assertEqual(len(unassigned), 1)
        closing_pushes = [b for b in sent if b.get("closing")]
        self.assertEqual(len(closing_pushes), 1)
        self.assertTrue(closing_pushes[0]["released"])
        # 首跳即包含 b1(running) 与 b2/b3(queued)
        first_jobs = {j["id"]: j["status"] for j in sent[0]["jobs"]}
        self.assertEqual(first_jobs, {"b1": "running", "b2": "queued", "b3": "queued"})
        pr_ok = EP.as_probe("colab-batch-ok", t_cur[0] + 1)[0]
        self.assertTrue(pr_ok["released"])
        self.assertEqual(pr_ok["task_progress"], {"done": 3, "failed": 0, "running": 0, "queued": 0, "total": 3, "current": None, "running_ids": [], "par": 1})

        # 2) --continue-on-fail + --jobs worker 清单：中间失败仍跑完后续任务，返回首个非零退出码
        unassigned.clear()
        sent.clear()
        tf = Path(self._tmp.name) / "jobs_cf.txt"
        tf.write_text(
            f"c1 | {py} -c \"import sys; sys.exit(3)\"  # est_min=5\n"
            f"c2 | {py} -c \"print('ok')\"  # est_min=5\n",
            encoding="utf-8",
        )
        with mock.patch.object(LE, "post_push", side_effect=srv_post), \
                mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: unassigned.append(True) or True):
            rc2 = LE.main([
                "batch", "--url", "http://127.0.0.1:9", "--token", "lm_tok",
                "--project", "proj-a", "--host-id", "colab-batch-cf", "--continue-on-fail", "--unassign",
                "--jobs", str(tf),
            ])
        self.assertEqual(rc2, 3)
        self.assertEqual(len(unassigned), 1)
        self.assertEqual(EP.as_probe("colab-batch-cf", t_cur[0] + 1)[0]["task_progress"], {"done": 1, "failed": 1, "running": 0, "queued": 0, "total": 2, "current": None, "running_ids": [], "par": 1})

        # 3) 远程 stop 优先于 --keep-vm：立即中止当前任务并释放，绝不跑下一条任务
        unassigned.clear()
        sent.clear()
        marker = Path(self._tmp.name) / "ran_second.txt"
        tf_stop = Path(self._tmp.name) / "jobs_stop.txt"
        tf_stop.write_text(
            f"st1 | {py} -c \"import time; time.sleep(5)\"\n"
            f"st2 | {py} -c \"open({str(marker)!r}, 'w').write('1')\"\n",
            encoding="utf-8",
        )

        def stop_post(url, token, body, timeout=15.0, ca=None):
            sent.append(json.loads(json.dumps(body)))
            if not body.get("closing"):
                return 200, {"ok": True, "warnings": [], "action": "stop"}
            return 200, {"ok": True, "warnings": []}

        with mock.patch.object(LE, "post_push", side_effect=stop_post), \
                mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: unassigned.append(True) or True):
            rc3 = LE.main([
                "batch", "--url", "http://127.0.0.1:9", "--token", "lm_tok",
                "--project", "proj-a", "--host-id", "colab-batch-stop", "--keep-vm", "--grace", "0.5",
                "--jobs", str(tf_stop),
            ])
        self.assertNotEqual(rc3, 0)
        self.assertFalse(marker.exists(), "收到远程 stop 后不得启动后续排队任务")
        self.assertEqual(len(unassigned), 1, "收到远程 stop 应忽略 --keep-vm 立刻释放实例")
        self.assertTrue(sent[-1]["closing"])
        self.assertTrue(sent[-1]["released"])
        self.assertIn("远程停止", sent[-1]["release_reason"])

        # 4) 默认遇错中止 + --fail-grace 联动：保留前面已完成任务并进入唯一失败热停保修窗，超时自动释放
        unassigned.clear()
        sent.clear()
        tf_fg = Path(self._tmp.name) / "jobs_fg.txt"
        tf_fg.write_text(
            f"fg1 | {py} -c \"print('done1')\"\n"
            f"fg2 | {py} -c \"import sys; sys.exit(2)\"\n"
            f"fg3 | {py} -c \"open({str(marker)!r}, 'w').write('1')\"\n",
            encoding="utf-8",
        )
        with mock.patch.object(LE, "post_push", side_effect=srv_post), \
                mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: unassigned.append(True) or True):
            rc4 = LE.main([
                "batch", "--url", "http://127.0.0.1:9", "--token", "lm_tok",
                "--project", "proj-a", "--host-id", "colab-batch-fg", "--fail-grace", "0.15",
                "--jobs", str(tf_fg),
            ])
        self.assertEqual(rc4, 2)
        self.assertFalse(marker.exists(), "默认遇错中止不应执行 fg3")
        self.assertEqual(len(unassigned), 1, "fail-grace 期满应自动释放实例")
        self.assertTrue(any(b.get("grace_until") is not None and not b.get("closing") for b in sent), "应上报在线失败保修 grace_until")
        self.assertTrue(sent[-1]["closing"] and sent[-1]["released"])
        # 已释放实例中残留未跑的 queued 任务不得变成幽灵等待：它已不是主机（#677），只在已结束记录里，且记录不带等待列表
        hosts_fg, ended_fg = EP.overview_hosts([{"id": "proj-a"}], {}, {}, t_cur[0] + 1)
        self.assertNotIn("colab-batch-fg", {h["id"] for h in hosts_fg})
        e_fg = {e["id"]: e for e in ended_fg}["colab-batch-fg"]
        self.assertTrue(e_fg["released"])
        self.assertNotIn("status", e_fg)

    def test_notebook_session_context_manager(self):
        """Notebook session() 上下文管理器：多 job 顺序切换全程在线不关闭，退出 sess 才统一释放。"""
        sent: list[dict] = []
        unassigned: list[bool] = []

        def fake_post(url, token, body, timeout=15.0, ca=None):
            sent.append(json.loads(json.dumps(body)))
            return 200, {"ok": True, "warnings": []}

        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: unassigned.append(True) or True):
            with LE.session(
                url="http://127.0.0.1:9", token="lm_tok", project="proj-a",
                host_id="colab-nb-sess", task_total=2, unassign=True, poster=fake_post,
            ) as sess:
                with sess.job("nb1", est_min=10) as tr:
                    tr.progress(1, 2, "step1")
                self.assertEqual(unassigned, [], "首个 job 结束时不应释放实例")
                with sess.job("nb2", est_min=10) as tr:
                    tr.progress(2, 2, "step2")
        self.assertEqual(len(unassigned), 1)
        closing_rows = [b for b in sent if b.get("closing")]
        self.assertEqual(len(closing_rows), 1)
        self.assertTrue(closing_rows[0]["released"])
        final_ids = [(j["id"], j["status"]) for j in closing_rows[0]["jobs"]]
        self.assertEqual(final_ids, [("nb1", "done"), ("nb2", "done")])

    def test_labmon_ephemeral_py38_ast_compatible(self):
        """静态校验 labmon/labmon_ephemeral.py 保持 Python 3.8 语法兼容（对齐 CI worker-py38）。"""
        import ast
        src = (Path(__file__).resolve().parents[1] / "labmon" / "labmon_ephemeral.py").read_text(encoding="utf-8")
        tree = ast.parse(src, filename="labmon_ephemeral.py", feature_version=(3, 8))
        self.assertIsNotNone(tree)

    def test_p2_1_closing_and_timeouts_drop_queued_in_project_snapshot_and_waits(self):
        """P2-1 + P2-5 回归：closing、交棒超时与运行中超时转 down 时统一丢弃残留 queued，项目快照与 waits.job_state 零幽灵排队，交棒超时诚实提示空烧风险。"""
        now = 1793940000.0
        # 1) batch 中止 closing=True 携带残留 queued
        EP.push({
            "project": "proj-a", "host_id": "colab-q-close", "instance_id": "inst-qc",
            "client_t": now, "closing": True, "released": True, "task_total": 3,
            "jobs": [
                {"id": "a1", "status": "failed", "rc": 1, "start_ts": now - 60, "end_ts": now},
                {"id": "a2", "status": "queued"},
                {"id": "a3", "status": "queued"},
            ],
        }, who="alice", t=now)
        snap1 = self._build_project_snap(now + 1)
        self.assertFalse(any(j["status"] == "queued" for j in snap1["jobs"]))
        self.assertEqual(W.job_state(snap1, "a2", [])["st"], "missing")
        hd1 = next(h for h in snap1["hosts"] if h["id"] == "colab-q-close")
        self.assertEqual(hd1["task_progress"], {"done": 0, "failed": 1, "running": 0, "queued": 0, "total": 3, "current": None, "running_ids": [], "par": 1})

        # 2) 交棒超时（含 queued）：丢弃 queued、标 released=True 且文案诚实提示可能仍在计费
        EP.push({
            "project": "proj-a", "host_id": "colab-q-ho", "instance_id": "inst-qho",
            "ttl_s": 180, "client_t": now, "closing": False, "handover_until": now + 300, "task_total": 2,
            "jobs": [
                {"id": "b1", "status": "done", "rc": 0, "start_ts": now - 60, "end_ts": now},
                {"id": "b2", "status": "queued"},
            ],
        }, who="alice", t=now)
        snap2 = self._build_project_snap(now + 350)
        self.assertFalse(any(j["id"] == "b2" for j in snap2["jobs"]))
        self.assertEqual(W.job_state(snap2, "b2", [])["st"], "missing")
        hd2 = next(h for h in snap2["hosts"] if h["id"] == "colab-q-ho")
        self.assertTrue(hd2["released"])
        self.assertIn("可能仍在计费", hd2["release_reason"])
        self.assertIn("colab stop", hd2["release_reason"])

        # 3) 运行中失联超时（含 queued）：c1 结转 failed 并产 ephemeral_down，c2(queued) 被移除不成幽灵排队
        EP.push({
            "project": "proj-a", "host_id": "colab-q-lost", "instance_id": "inst-ql",
            "ttl_s": 180, "client_t": now, "closing": False, "task_total": 2,
            "jobs": [
                {"id": "c1", "status": "running", "start_ts": now - 30},
                {"id": "c2", "status": "queued"},
            ],
        }, who="alice", t=now)
        snap3 = self._build_project_snap(now + 240)
        self.assertFalse(any(j["id"] == "c2" for j in snap3["jobs"]))
        self.assertEqual(W.job_state(snap3, "c2", [])["st"], "missing")
        self.assertTrue(any(a["key"] == "ephemeral_down:colab-q-lost:inst-ql" for a in snap3["alerts"]))

    def test_p2_2_batch_local_signal_stops_continue_on_fail_and_inter_job_stop(self):
        """P2-2 + P3-③ 回归：--continue-on-fail 遇本地信号立即中止整批；交棒间隙遇 KeyboardInterrupt 或远程 stop 不启动下一条且上报终态。"""
        marker = Path(self._tmp.name) / "should_not_run.txt"
        tasks = [
            {"id": "s1", "cmd": [sys.executable, "-c", "print('s1')"]},
            {"id": "s2", "cmd": [sys.executable, "-c", f"open({str(marker)!r}, 'w').write('1')"]},
        ]

        # 1) --continue-on-fail 下第 1 条收到本地 SIGTERM，绝不启动 s2
        sent: list[dict] = []

        def fake_post(url, token, body, timeout=15.0, ca=None):
            sent.append(json.loads(json.dumps(body)))
            return 200, {"ok": True, "warnings": []}

        def fake_exec_sig(cmd, tracker, *, relay=None, log_file=None, grace_s=15, start_tracker=False):
            if start_tracker:
                tracker.start()
            relay.sig = signal.SIGTERM        # 子进程运行中收到本地 SIGTERM（经整批唯一的信号中转记下）
            return 143

        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "_exec_one_subproc", side_effect=fake_exec_sig):
            tr = LE.EphemeralTracker(
                url="http://127.0.0.1:9", token="lm_tok", project="proj-a",
                job="s1", host_id="colab-sig", queued_jobs=tasks[1:], poster=fake_post,
            )
            rc = LE.run_batch_wrapped(tasks, tr, continue_on_fail=True)
        self.assertEqual(rc, 143)
        self.assertFalse(marker.exists(), "本地 SIGTERM 后即使 --continue-on-fail 也不得启动下一条任务")
        self.assertTrue(sent[-1]["closing"])

        # 2) 两条任务交棒间隙收到 KeyboardInterrupt：兜底上报 closing=True 且不启动 s2
        sent.clear()
        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            tr2 = LE.EphemeralTracker(
                url="http://127.0.0.1:9", token="lm_tok", project="proj-a",
                job="s1", host_id="colab-kbi", queued_jobs=tasks[1:], poster=fake_post,
            )
            with mock.patch.object(tr2, "finish_job", side_effect=KeyboardInterrupt):
                rc2 = LE.run_batch_wrapped(tasks, tr2, continue_on_fail=True)
        self.assertEqual(rc2, 130)
        self.assertFalse(marker.exists())
        self.assertTrue(sent[-1]["closing"])

        # 3) P3-③：交棒间隙收到远程 stop，在 begin_next_job 前拦截，绝不启动第 2 条子进程
        sent.clear()
        exec_calls: list[str] = []

        def fake_exec_ok(cmd, tracker, *, relay=None, log_file=None, grace_s=15, start_tracker=False):
            exec_calls.append(tracker.job_id or "")
            if start_tracker:
                tracker.start()
            return 0

        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", return_value=True), \
                mock.patch.object(LE, "_exec_one_subproc", side_effect=fake_exec_ok):
            tr3 = LE.EphemeralTracker(
                url="http://127.0.0.1:9", token="lm_tok", project="proj-a",
                job="s1", host_id="colab-rstop-gap", queued_jobs=tasks[1:], poster=fake_post,
            )
            orig_fj = tr3.finish_job

            def fj_and_remote_stop(*a, **k):
                orig_fj(*a, **k)
                tr3._remote_stop.set()

            with mock.patch.object(tr3, "finish_job", side_effect=fj_and_remote_stop):
                rc3 = LE.run_batch_wrapped(tasks, tr3)
        self.assertEqual(rc3, 143)
        self.assertEqual(exec_calls, ["s1"], "交棒间隙收到远程 stop 后不得再启动第 2 条子进程")
        self.assertTrue(sent[-1]["closing"] and sent[-1]["released"])

    def test_p2_3_fail_grace_takeover_clears_session_file_so_rerun_is_visible(self):
        """P2-3 回归：j1 --keep-vm 存会话 → j2 非 keep-vm 触发 fail-grace 并被接管发 closing=True 后必须清会话文件，续跑 j3 在看板完全可见。"""
        sess_path = str(Path(self._tmp.name) / "sess_fg_takeover.json")
        t_cur = [1793950000.0]

        def srv_post(url, token, body, timeout=15.0, ca=None):
            t_cur[0] += 1.0
            resp, _ = EP.push(body, who="alice", t=t_cur[0])
            return 200, resp

        with mock.patch.object(LE, "post_push", side_effect=srv_post), \
                mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", return_value=True):
            # 1) j1 用 --keep-vm 跑完并写入 session_file
            rc1 = LE.main([
                "run", "--url", "http://127.0.0.1:9", "--token", "lm_tok",
                "--project", "proj-a", "--host-id", "colab-takeover", "--job", "j1",
                "--keep-vm", "--session-file", sess_path,
                "--", sys.executable, "-c", "print('j1 ok')",
            ])
            self.assertEqual(rc1, 0)
            self.assertTrue(Path(sess_path).is_file())
            iid1 = json.loads(Path(sess_path).read_text(encoding="utf-8"))["instance_id"]

            # 2) j2 不带 --keep-vm、带 --fail-grace 失败后被 cancel_unassign_delay 接管（发 closing=True，跳过 unassign）
            orig_build = LE._build_tracker_from_args

            def build_and_cancel(ap, args, **kw):
                tr = orig_build(ap, args, **kw)
                tm = threading.Timer(0.08, tr.cancel_unassign_delay)
                tm.daemon = True
                tm.start()
                return tr

            with mock.patch.object(LE, "_build_tracker_from_args", side_effect=build_and_cancel):
                rc2 = LE.main([
                    "run", "--url", "http://127.0.0.1:9", "--token", "lm_tok",
                    "--project", "proj-a", "--host-id", "colab-takeover", "--job", "j2",
                    "--fail-grace", "5", "--session-file", sess_path,
                    "--", sys.executable, "-c", "import sys; sys.exit(1)",
                ])
            self.assertEqual(rc2, 1)
            self.assertFalse(Path(sess_path).exists(), "fail-grace 接管发出 closing=True 后必须清理 session_file")

            # 3) 修完 bug 同 --host-id 重跑 j3：应生成新 instance_id 且看板完全可见 j3
            rc3 = LE.main([
                "run", "--url", "http://127.0.0.1:9", "--token", "lm_tok",
                "--project", "proj-a", "--host-id", "colab-takeover", "--job", "j3",
                "--keep-vm", "--session-file", sess_path,
                "--", sys.executable, "-c", "print('j3 ok')",
            ])
            self.assertEqual(rc3, 0)
            ov = {h["id"]: h for h in EP.overview_hosts([{"id": "proj-a"}], {}, {}, t_cur[0] + 1)[0]}
            self.assertTrue(ov["colab-takeover"]["worker_up"])
            self.assertNotEqual(ov["colab-takeover"]["instance_id"], iid1)
            self.assertIn("j3", [r["name"] for r in ov["colab-takeover"]["done"]])

    def test_p2_4_client_guards_jobs_max_128_and_128kib_payload_limit(self):
        """P2-4 回归：客户端启动前拦截 >128 条任务返回 exit 2 且 0 心跳；128 条满载且每条 200 字中文 last_line 仍 ≤128 KiB。"""
        posted: list[dict] = []
        tf129 = Path(self._tmp.name) / "jobs_129.txt"
        py = sys.executable.replace("\\", "/")
        tf129.write_text("".join(f"t{i} | {py} -c pass\n" for i in range(129)), encoding="utf-8")
        with mock.patch.object(LE, "post_push", side_effect=lambda *a, **k: posted.append(a[2]) or (200, {"ok": True})):
            rc_129 = LE.main([
                "batch", "--url", "http://127.0.0.1:9", "--token", "lm_tok",
                "--project", "proj-a", "--host-id", "colab-129",
                "--jobs", str(tf129),
            ])
            self.assertEqual(rc_129, 2)
            rc_bt = LE.main([
                "run", "--url", "http://127.0.0.1:9", "--token", "lm_tok",
                "--project", "proj-a", "--host-id", "colab-129", "--job", "j1",
                "--batch-total", "129",
                "--", sys.executable, "-c", "pass",
            ])
            self.assertEqual(rc_bt, 2)
        self.assertEqual(posted, [], "超过 128 条上限时客户端应直接 exit 2 且不发心跳")

        # 128 条满载 + 每条 200 字中文 last_line 逐条归档，最终载荷 <= PUSH_MAX_BYTES 且服务端接受
        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            tr = LE.EphemeralTracker(
                url="http://127.0.0.1:9", token="lm_tok", project="proj-a",
                job="j0", host_id="colab-128", task_total=128,
                artifact_dir="/content/drive/MyDrive/labmon/projects/proj-a/runs/long_dir_name_000",
                poster=lambda *a, **k: (200, {"ok": True}),
            )
            big_cn = "训" * 200
            for i in range(128):
                if i > 0:
                    tr.begin_next_job(f"j{i}", artifact_dir=f"/content/drive/MyDrive/labmon/projects/proj-a/runs/j{i}", push=False)
                tr.feed_line(big_cn)
                if i < 127:
                    tr.finish_job(ok=True, rc=0, push=False)
            payload = tr.build_payload(closing=False)
            raw_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.assertLessEqual(len(raw_bytes), EP.PUSH_MAX_BYTES)
            resp, _ = EP.push(payload, who="alice", t=1793960000.0)
            self.assertTrue(resp["ok"])

    def test_p3_release_requires_session_timeout_settled_no_rewrite_and_short_rerun(self):
        """P3 ①②④ 回归：release 无会话/无 instance_id 报错 exit 2；timeout_settled 历史不重复重写 usage；极短同终态重跑刷新 start_ts。"""
        # P3-①：无本地会话文件且未传 --instance-id 时直接返回 2 且不发心跳
        posted: list[dict] = []
        missing_sess = str(Path(self._tmp.name) / "nonexistent_sess.json")
        with mock.patch.object(LE, "post_push", side_effect=lambda *a, **k: posted.append(a[2]) or (200, {"ok": True})):
            rc = LE.main([
                "release", "--url", "http://127.0.0.1:9", "--token", "lm_tok",
                "--project", "proj-a", "--host-id", "colab-missing",
                "--session-file", missing_sess,
            ])
        self.assertEqual(rc, 2)
        self.assertEqual(posted, [])

        # P3-②：merge_jobs 保留历史 timeout_settled 任务，新任务持续心跳不再每轮调用 _drop_usage_rows
        now = 1793970000.0
        EP.push({
            "project": "proj-a", "host_id": "colab-ts", "instance_id": "inst-ts",
            "ttl_s": 180, "client_t": now, "jobs": [{"id": "old_lost", "status": "running", "start_ts": now - 10}],
        }, who="alice", t=now)
        EP.tick(now + 240)  # old_lost 被 timeout_settled=True 结转
        drop_calls: list = []
        orig_drop = EP._drop_usage_rows
        with mock.patch.object(EP, "_drop_usage_rows", side_effect=lambda *a, **k: drop_calls.append(a) or orig_drop(*a, **k)):
            # 后续新任务 j_new 经 merge_jobs=True 上报两次心跳，不涉及 old_lost，不得重复删改 usage 表
            EP.push({
                "project": "proj-a", "host_id": "colab-ts", "instance_id": "inst-ts",
                "client_t": now + 260, "merge_jobs": True,
                "jobs": [{"id": "j_new", "status": "running", "start_ts": now + 260}],
            }, who="alice", t=now + 260)
            EP.push({
                "project": "proj-a", "host_id": "colab-ts", "instance_id": "inst-ts",
                "client_t": now + 290, "merge_jobs": True,
                "jobs": [{"id": "j_new", "status": "running", "start_ts": now + 260}],
            }, who="alice", t=now + 290)
        self.assertEqual(drop_calls, [], "merge_jobs 保留的历史 timeout_settled 任务不应导致每轮心跳删改 usage 表")

        # P3-④：同终态幂等重试保持旧 start_ts/end_ts，而明显更晚 start_ts 的极短重跑刷新为新一轮
        EP.push({
            "project": "proj-a", "host_id": "colab-sr", "instance_id": "inst-sr",
            "client_t": now, "jobs": [{"id": "fast", "status": "done", "rc": 0, "start_ts": now - 20, "end_ts": now - 10}],
        }, who="alice", t=now)
        # 幂等重试（相同 start_ts）
        EP.push({
            "project": "proj-a", "host_id": "colab-sr", "instance_id": "inst-sr",
            "client_t": now + 10, "jobs": [{"id": "fast", "status": "done", "rc": 0, "start_ts": now - 20, "end_ts": now - 5}],
        }, who="alice", t=now + 10)
        rec_retry = next(r for r in EP.tick(now + 10) if r["host_id"] == "colab-sr")
        self.assertEqual(rec_retry["jobs"][0]["start_ts"], now - 20.0)
        self.assertEqual(rec_retry["jobs"][0]["end_ts"], now - 10.0)
        # 极短重跑（未报 running 直接以晚于上次 end_ts 的 start_ts 报 done）
        EP.push({
            "project": "proj-a", "host_id": "colab-sr", "instance_id": "inst-sr",
            "client_t": now + 500, "jobs": [{"id": "fast", "status": "done", "rc": 0, "start_ts": now + 498, "end_ts": now + 500}],
        }, who="alice", t=now + 500)
        rec_new = next(r for r in EP.tick(now + 500) if r["host_id"] == "colab-sr")
        self.assertEqual(rec_new["jobs"][0]["start_ts"], now + 498.0)
        self.assertEqual(rec_new["jobs"][0]["end_ts"], now + 500.0)

    def test_p2_6_archived_last_line_and_progress_preserved_and_end_ts_rerun(self):
        """P2-6 + P3 回归：归档保留 last_line/progress（session 异常、batch --continue-on-fail 真实 EP.push）、超限保护 failed 末行且 <=128 KiB、end_ts 重跑边界抗时钟偏移。"""
        # 1) session() 中 nb1 正常结束、nb2 抛异常：handover 与 closing 载荷都保留 last_line 与 progress
        sent: list[dict] = []

        def fake_post(url, token, body, timeout=15.0, ca=None):
            sent.append(json.loads(json.dumps(body)))
            return 200, {"ok": True, "warnings": []}

        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "collect_storage", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", return_value=True):
            with self.assertRaisesRegex(RuntimeError, "CUDA out of memory at step 3"):
                with LE.session(
                    url="http://127.0.0.1:9", token="lm_tok", project="proj-a",
                    host_id="colab-p26-sess", task_total=2, poster=fake_post,
                ) as sess:
                    with sess.job("nb1") as tr:
                        tr.progress(2, 2, "nb1 finished ok")
                    with sess.job("nb2") as tr:
                        tr.progress(3, 10, "step 3 forward")
                        raise RuntimeError("CUDA out of memory at step 3")

        handover_bodies = [b for b in sent if not b.get("closing") and any(j["id"] == "nb2" and j["status"] == "failed" for j in b["jobs"])]
        closing_bodies = [b for b in sent if b.get("closing")]
        self.assertTrue(handover_bodies, "nb2 异常后应发出含 failed 状态的交棒心跳")
        self.assertTrue(closing_bodies, "退出 session 后应发出 closing 心跳")
        for body in (handover_bodies[-1], closing_bodies[-1]):
            by_id = {j["id"]: j for j in body["jobs"]}
            self.assertEqual(by_id["nb1"]["last_line"], "PROGRESS 2/2 nb1 finished ok")
            self.assertEqual(by_id["nb1"]["progress"], [2, 2])
            self.assertIn("CUDA out of memory at step 3", by_id["nb2"]["last_line"] or "")
            self.assertEqual(by_id["nb2"]["progress"], [3, 10])

        # 2) batch --continue-on-fail：第 1 条失败末行在第 2 条运行期间与结束后走真实 EP.push 均不丢失
        t_cur = [1793980000.0]
        seen_mid_last_line: list[str | None] = []

        def srv_post(url, token, body, timeout=15.0, ca=None):
            t_cur[0] += 1.0
            resp, _ = EP.push(body, who="alice", t=t_cur[0])
            # 第 2 条任务运行期间核查服务端真实落盘记录中第 1 条的 last_line
            if any(j["id"] == "b2" and j["status"] == "running" for j in body.get("jobs") or []):
                rec_now = next(r for r in EP.tick(t_cur[0]) if r["host_id"] == "colab-p26-batch")
                b1 = next(j for j in rec_now["jobs"] if j["id"] == "b1")
                seen_mid_last_line.append(b1.get("last_line"))
            return 200, resp

        tf = Path(self._tmp.name) / "jobs_p26.txt"
        py = sys.executable.replace("\\", "/")
        tf.write_text(
            f"b1 | {py} -c \"import sys; print('FATAL: OOM on layer 12', flush=True); sys.exit(1)\"\n"
            f"b2 | {py} -c \"print('PROGRESS 1/1 b2 ok', flush=True)\"\n",
            encoding="utf-8",
        )
        with mock.patch.object(LE, "post_push", side_effect=srv_post), \
                mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "collect_storage", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", return_value=True):
            rc = LE.main([
                "batch", "--url", "http://127.0.0.1:9", "--token", "lm_tok",
                "--project", "proj-a", "--host-id", "colab-p26-batch",
                "--continue-on-fail", "--jobs", str(tf),
            ])
        self.assertEqual(rc, 1)
        self.assertTrue(seen_mid_last_line, "第 2 条运行期间应推送过心跳")
        self.assertTrue(all(x == "FATAL: OOM on layer 12" for x in seen_mid_last_line), f"b2 运行期间 b1 末行丢失: {seen_mid_last_line}")
        rec_fin = next(r for r in EP.tick(t_cur[0] + 1) if r["host_id"] == "colab-p26-batch")
        by_fin = {j["id"]: j for j in rec_fin["jobs"]}
        self.assertEqual(by_fin["b1"]["last_line"], "FATAL: OOM on layer 12")
        self.assertEqual(by_fin["b2"]["last_line"], "PROGRESS 1/1 b2 ok")

        # 3) 128 条满载、每条 200 字中文末行（含 1 条失败任务）：载荷 <=128 KiB 且优先保留失败任务末行；服务端亦不以 None 覆写已有末行
        with mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "collect_storage", return_value=[]):
            tr_big = LE.EphemeralTracker(
                url="http://127.0.0.1:9", token="lm_tok", project="proj-a",
                job="j0", host_id="colab-p26-128", task_total=128,
                poster=lambda *a, **k: (200, {"ok": True}),
            )
            big_cn = "训" * 200
            for i in range(128):
                if i > 0:
                    tr_big.begin_next_job(f"j{i}", push=False)
                if i == 5:
                    tr_big.feed_line("ERR_KEEP_ME: " + "错" * 80)
                    tr_big.finish_job(ok=False, rc=1, push=False)
                else:
                    tr_big.feed_line(big_cn)
                    if i < 127:
                        tr_big.finish_job(ok=True, rc=0, push=False)
            p_big = tr_big.build_payload(closing=False)
            raw_big = json.dumps(p_big, ensure_ascii=False).encode("utf-8")
            self.assertLessEqual(len(raw_big), EP.PUSH_MAX_BYTES)
            j5 = next(j for j in p_big["jobs"] if j["id"] == "j5")
            self.assertIn("ERR_KEEP_ME:", j5.get("last_line") or "", "超限裁剪应优先裁 done 历史项以保全 failed 末行")
            resp_big, _ = EP.push(p_big, who="alice", t=t_cur[0] + 10)
            self.assertTrue(resp_big["ok"])
            # 服务端双保险：同一次运行后续上报把 last_line 裁剪为 None 时，服务端仍保留原失败末行（即使心跳有 3s 网络延迟抖动）
            p_trim = json.loads(json.dumps(p_big))
            p_trim["client_t"] = float(p_big["client_t"]) + 7.0
            for item in p_trim["jobs"]:
                if item["id"] == "j5":
                    item["last_line"] = None
            EP.push(p_trim, who="alice", t=t_cur[0] + 20)
            rec_big = next(r for r in EP.tick(t_cur[0] + 20) if r["host_id"] == "colab-p26-128")
            j5_srv = next(j for j in rec_big["jobs"] if j["id"] == "j5")
            self.assertIn("ERR_KEEP_ME:", j5_srv.get("last_line") or "")

        # 4) P3：历史任务耗时 60s（start=now-80, end=now-20），后续心跳时钟偏移 +15s（raw_start=now-65 <= end）不误判为新一轮，不重复记 usage
        t_p3 = 1793990000.0
        EP.push({
            "project": "proj-a", "host_id": "colab-p3-drift", "instance_id": "inst-p3d",
            "client_t": t_p3, "jobs": [{"id": "long1", "status": "done", "rc": 0, "start_ts": t_p3 - 80, "end_ts": t_p3 - 20}],
        }, who="alice", t=t_p3)
        EP.push({
            "project": "proj-a", "host_id": "colab-p3-drift", "instance_id": "inst-p3d",
            "client_t": t_p3 + 30, "jobs": [{"id": "long1", "status": "done", "rc": 0, "start_ts": t_p3 - 65, "end_ts": t_p3 - 5}],
        }, who="alice", t=t_p3 + 30)
        rec_d = next(r for r in EP.tick(t_p3 + 30) if r["host_id"] == "colab-p3-drift")
        self.assertEqual(rec_d["jobs"][0]["start_ts"], t_p3 - 80.0, "未超过 prev.end_ts 的时钟漂移不应被误判为重跑")
        self.assertEqual(rec_d["jobs"][0]["end_ts"], t_p3 - 20.0)
        usage_rows = [r for _, r in DB.query_usage(host="colab-p3-drift")]
        self.assertEqual(len(usage_rows), 1, "抗时钟偏移幂等重试不得在 SQLite usage 表产生重复行")

    def test_merge_heartbeat_does_not_rewrite_history_usage(self):
        """适配 SQLite 用量表（#625）：merge_jobs 保留的历史终态任务每轮心跳不再整批交给 _keep_usage 开写事务，
        只写本轮新到终态的那几条；历史行在 usage 表里只有一份。"""
        now = 1793990000.0
        base = {"project": "proj-a", "host_id": "colab-hist", "instance_id": "inst-hist", "ttl_s": 180, "merge_jobs": True}
        done = [{"id": f"h{i}", "status": "done", "start_ts": now - 3600 + i * 60, "end_ts": now - 3600 + i * 60 + 50, "rc": 0} for i in range(20)]
        EP.push(dict(base, client_t=now, jobs=done), who="alice", t=now)
        self.assertEqual(len(list(DB.query_usage(host="colab-hist"))), 20)
        calls: list = []
        orig = O._keep_usage
        with mock.patch.object(O, "_keep_usage", side_effect=lambda *a, **k: calls.append(len(a[2])) or orig(*a, **k)):
            EP.push(dict(base, client_t=now + 10, jobs=[{"id": "n1", "status": "running", "start_ts": now + 5}]), who="alice", t=now + 10)
            self.assertEqual(calls, [], "只有历史终态、没有新终态的心跳不应写用量")
            EP.push(dict(base, client_t=now + 20, jobs=[{"id": "n1", "status": "done", "start_ts": now + 5, "end_ts": now + 19, "rc": 0}]),
                    who="alice", t=now + 20)
            self.assertEqual(calls, [1], "只写本轮新到终态的那一条")
        self.assertEqual(len(list(DB.query_usage(host="colab-hist"))), 21)

    def test_cli_keep_vm_remote_stop_on_final_handover_heartbeat_releases(self):
        """审查回归：run --keep-vm 收尾的交棒心跳才第一次带回远程 stop 时，照样转入关闭：补发 closing=True、released=True 并释放实例。"""
        sess_path = str(Path(self._tmp.name) / "sess_colab_kvstop.json")
        unassigned: list[bool] = []
        sent: list[dict] = []

        def post(url, token, body, timeout=15.0, ca=None):
            sent.append(json.loads(json.dumps(body)))
            if body.get("handover_until") and not body.get("closing"):
                return 200, {"ok": True, "warnings": [], "action": "stop"}
            return 200, {"ok": True, "warnings": []}

        with mock.patch.object(LE, "post_push", side_effect=post), \
                mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: unassigned.append(True) or True):
            LE.main([
                "run", "--url", "http://127.0.0.1:9", "--token", "lm_tok",
                "--project", "proj-a", "--host-id", "colab-kvstop", "--job", "k1",
                "--keep-vm", "--handover-grace", "600", "--session-file", sess_path,
                "--", sys.executable, "-c", "print('done')",
            ])
        self.assertTrue(any(b.get("handover_until") for b in sent), "应先发过交棒心跳")
        self.assertEqual(len(unassigned), 1, "交棒心跳带回远程 stop 应释放实例")
        self.assertTrue(sent[-1]["closing"])
        self.assertTrue(sent[-1]["released"])
        self.assertIn("远程停止", sent[-1]["release_reason"])
        self.assertFalse(Path(sess_path).exists(), "释放后应清掉会话文件")

    def test_running_phase_reset_progress_not_restored_from_prep(self):
        """审查回归：同一次运行里准备期上报过进度（PROGRESS 1/1），切到 running 时客户端清空进度，服务端不得把准备期进度回填回去；
        终态归档照旧保留末行与进度。"""
        t0 = 1794020000.0
        base = {"project": "proj-a", "host_id": "colab-rst", "instance_id": "inst-rst", "ttl_s": 180}
        EP.push(dict(base, phase="staging", jobs=[{"id": "r1", "status": "running", "start_ts": t0, "progress": [1, 1], "last_line": "PROGRESS 1/1"}]),
                who="alice", t=t0 + 60)
        EP.push(dict(base, phase="running", jobs=[{"id": "r1", "status": "running", "start_ts": t0}]), who="alice", t=t0 + 120)
        rec = next(r for r in EP.tick(t0 + 121) if r["host_id"] == "colab-rst")
        self.assertIsNone(rec["jobs"][0]["progress"], "切回 running 后准备期进度不应回填")
        EP.push(dict(base, phase="running", jobs=[{"id": "r1", "status": "running", "start_ts": t0, "progress": [5, 100], "last_line": "step 5"}]),
                who="alice", t=t0 + 180)
        EP.push(dict(base, phase="running", jobs=[{"id": "r1", "status": "done", "start_ts": t0, "end_ts": t0 + 200, "rc": 0}]),
                who="alice", t=t0 + 240)
        rec = next(r for r in EP.tick(t0 + 241) if r["host_id"] == "colab-rst")
        self.assertEqual(rec["jobs"][0]["progress"], [5, 100], "终态归档照旧保留最后进度")
        self.assertEqual(rec["jobs"][0]["last_line"], "step 5")

    def test_cli_batch_start_failure_goes_through_unified_finish(self):
        """审查回归：batch 第二条命令不存在时按任务失败（127）走统一收尾：带 --unassign 照样发 closing 并释放实例，不让异常跳过收尾空烧。"""
        unassigned: list[bool] = []
        sent: list[dict] = []
        tf = Path(self._tmp.name) / "jobs_badcmd.txt"
        py = sys.executable.replace("\\", "/")
        tf.write_text(
            f"ok1 | {py} -c \"print('ok')\"\n"
            f"bad2 | {str(Path(self._tmp.name) / 'no-such-binary')}\n",
            encoding="utf-8",
        )

        def post(url, token, body, timeout=15.0, ca=None):
            sent.append(json.loads(json.dumps(body)))
            return 200, {"ok": True, "warnings": []}

        with mock.patch.object(LE, "post_push", side_effect=post), \
                mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: unassigned.append(True) or True):
            rc = LE.main(["batch", "--url", "http://127.0.0.1:9", "--token", "lm_tok", "--project", "proj-a",
                          "--host-id", "colab-badcmd", "--unassign", "--jobs", str(tf)])
        self.assertEqual(rc, 127)
        self.assertTrue(sent[-1]["closing"])
        bad = next(j for j in sent[-1]["jobs"] if j["id"] == "bad2")
        self.assertEqual(bad["status"], "failed")
        self.assertEqual(len(unassigned), 1, "启动失败也应按 --unassign 释放实例")

    def test_cli_batch_first_task_gpu_override_keeps_instance_default(self):
        """审查回归：首条任务写 # gpus=0（CPU 准备）、后续任务没写且没有全局 --gpus 时，后续任务与排队声明用自动探测到的卡，不被首条的空列表带走。"""
        sent: list[dict] = []
        tf = Path(self._tmp.name) / "jobs_gpu.txt"
        py = sys.executable.replace("\\", "/")
        tf.write_text(
            f"prep | {py} -c \"print('prep')\"  # gpus=0\n"
            f"train | {py} -c \"print('train')\"\n",
            encoding="utf-8",
        )
        gpus = [{"index": 0, "uuid": "GPU-x", "name": "Tesla T4", "mem_total": 15360.0, "mem_used": 0.0, "util": 0.0}]

        def post(url, token, body, timeout=15.0, ca=None):
            sent.append(json.loads(json.dumps(body)))
            return 200, {"ok": True, "warnings": []}

        with mock.patch.object(LE, "post_push", side_effect=post), \
                mock.patch.object(LE, "collect_gpus", return_value=gpus), \
                mock.patch.object(LE, "unassign_runtime", return_value=True):
            rc = LE.main(["batch", "--url", "http://127.0.0.1:9", "--token", "lm_tok", "--project", "proj-a",
                          "--host-id", "colab-gpuov", "--jobs", str(tf)])
        self.assertEqual(rc, 0)
        first = sent[0]["jobs"]
        self.assertEqual(next(j for j in first if j["id"] == "prep")["gpus"], [])
        self.assertEqual(next(j for j in first if j["id"] == "train")["gpus"], [0], "排队声明应用实例默认卡")
        last_train = [next(j for j in b["jobs"] if j["id"] == "train") for b in sent if any(j["id"] == "train" and j["status"] != "queued" for j in b["jobs"])]
        self.assertTrue(last_train)
        self.assertEqual(last_train[-1]["gpus"], [0], "后续任务应用实例默认卡")

    def test_client_payload_drops_queued_when_still_over_limit(self):
        """审查回归：首跳 1 条在跑 + 127 条长名排队、没有终态可删时，从队尾删排队声明，载荷不超 128 KiB，在跑任务照报。"""
        long_dir = "/content/drive/MyDrive/" + "产" * 230
        queued = [{"id": "排队任务" * 20 + "{:03d}".format(i), "artifact_dir": long_dir, "est_min": 60.0} for i in range(127)]
        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            tr = LE.EphemeralTracker(url="http://127.0.0.1:9", token="lm_test", project="proj-a", host_id="colab-big",
                                     job="当前任务" * 20, interval=999, queued_jobs=queued, task_total=128, artifact_dir=long_dir,
                                     poster=lambda *a, **k: (200, {"ok": True}))
            body = tr.build_payload()
        self.assertLessEqual(len(json.dumps(body, ensure_ascii=False).encode("utf-8")), LE.PUSH_MAX_BYTES)
        self.assertEqual(body["jobs"][0]["status"], "running")
        self.assertEqual(body["task_total"], 128)

    def test_cli_batch_first_start_failure_still_starts_heartbeat_for_next(self):
        """审查回归：batch --continue-on-fail 首条命令启动失败时心跳还没起，第二条照样起心跳线程，不被当成失联。"""
        tf = Path(self._tmp.name) / "jobs_first_bad.txt"
        py = sys.executable.replace("\\", "/")
        tf.write_text(
            f"bad1 | {str(Path(self._tmp.name) / 'no-such-binary')}\n"
            f"ok2 | {py} -c \"print('ok')\"\n",
            encoding="utf-8",
        )
        started: list = []
        orig_start = LE.EphemeralTracker.start
        with mock.patch.object(LE, "post_push", return_value=(200, {"ok": True, "warnings": []})), \
                mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", return_value=True), \
                mock.patch.object(LE.EphemeralTracker, "start", autospec=True, side_effect=lambda self: started.append(1) or orig_start(self)):
            rc = LE.main(["batch", "--url", "http://127.0.0.1:9", "--token", "lm_tok", "--project", "proj-a",
                          "--host-id", "colab-firstbad", "--continue-on-fail", "--jobs", str(tf)])
        self.assertEqual(rc, 127)
        self.assertEqual(len(started), 1, "首条启动失败后应由第二条起心跳")

    @unittest.skipUnless(hasattr(signal, "SIGINT") and threading.current_thread() is threading.main_thread(), "需要主线程收信号")
    def test_cli_batch_unassign_delay_ctrl_c_skips_release(self):
        """审查回归：batch --unassign-delay 正常跑完进入产物拉取宽限期后，Ctrl+C 照提示中断并跳过释放。"""
        unassigned: list[bool] = []
        tf = Path(self._tmp.name) / "jobs_delay.txt"
        py = sys.executable.replace("\\", "/")
        tf.write_text(f"d1 | {py} -c \"print('ok')\"\n", encoding="utf-8")
        timer = threading.Timer(1.5, lambda: os.kill(os.getpid(), signal.SIGINT))
        with mock.patch.object(LE, "post_push", return_value=(200, {"ok": True, "warnings": []})), \
                mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: unassigned.append(True) or True):
            timer.start()
            try:
                LE.main(["batch", "--url", "http://127.0.0.1:9", "--token", "lm_tok", "--project", "proj-a",
                         "--host-id", "colab-delay", "--unassign", "--unassign-delay", "4", "--jobs", str(tf)])
            finally:
                timer.cancel()
        self.assertEqual(unassigned, [], "宽限期里 Ctrl+C 应跳过释放")

    # ---- 切换时刻的状态归属（#578 整体收口）：任务代次 + 终态已上报 ----

    def _srv_post(self, t0: float, sent: list, fail_next=None):
        t_cur = [t0]

        def post(url, token, body, timeout=15.0, ca=None):
            if fail_next is not None and fail_next(body):
                return 503, {"error": "模拟看板暂时不可达"}
            t_cur[0] += 10.0
            sent.append(json.loads(json.dumps(body)))
            resp, _ = EP.push(body, who="alice", t=t_cur[0])
            return 200, resp
        return post, t_cur

    def test_switch_trim_keeps_unacked_terminal_drops_queued_first(self):
        """载荷裁剪：刚结束、终态还没被看板确认的任务绝不裁；超限先删排队声明。沿真实 EP.push 核对终态与用量照常落下。"""
        long_dir = "/content/drive/MyDrive/" + "产" * 230
        j0 = "排队任务" * 20 + "000"
        queued = [{"id": "排队任务" * 20 + "{:03d}".format(i), "artifact_dir": long_dir, "est_min": 60.0} for i in range(1, 128)]
        sent: list = []
        post, _ = self._srv_post(1793990000.0, sent)
        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            tr = LE.EphemeralTracker(url="http://127.0.0.1:9", token="lm_test", project="proj-a", host_id="colab-trim",
                                     job=j0, interval=999, queued_jobs=queued, task_total=128, artifact_dir=long_dir,
                                     poster=post)
            tr.push_once()
            tr.finish_job(ok=True, rc=0, handover_grace=600)
        body = sent[-1]
        self.assertLessEqual(len(json.dumps(body, ensure_ascii=False).encode("utf-8")), LE.PUSH_MAX_BYTES)
        st = {j["id"]: j["status"] for j in body["jobs"]}
        self.assertEqual(st.get(j0), "done", "终态未确认前不得从载荷里裁掉")
        self.assertIn("queued", st.values(), "只删超出部分的排队声明")
        rows = [r for r in _usage_rows("colab-trim") if r.get("n") == j0]
        self.assertEqual([r["st"] for r in rows], ["done"])
        self.assertEqual(getattr(tr, "_unacked", None), {}, "看板确认后终态不再受保护")

    def test_switch_batch_rejects_worst_case_payload_before_start(self):
        """载荷裁剪：batch 启动前按最坏情况（全部终态 + 末行）估算载荷，超 128 KiB 直接拒绝（退出码 2、零心跳、不跑命令）。"""
        marker = Path(self._tmp.name) / "ran.txt"
        long_dir = "/content/drive/MyDrive/" + "产" * 230
        tf = Path(self._tmp.name) / "jobs_huge.txt"
        py = sys.executable.replace("\\", "/")
        tf.write_text(
            "".join(
                f"{'长任务名' * 30}{i:03d} | {py} -c \"open({str(marker)!r}, 'a').write('1')\"\n"
                for i in range(128)
            ),
            encoding="utf-8",
        )
        posts: list = []
        with mock.patch.object(LE, "post_push", side_effect=lambda *a, **k: posts.append(1) or (200, {"ok": True})), \
                mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", return_value=True):
            rc = LE.main(["batch", "--url", "http://127.0.0.1:9", "--token", "lm_tok", "--project", "proj-a",
                          "--host-id", "colab-huge", "--artifact-dir", long_dir, "--jobs", str(tf)])
        self.assertEqual(rc, 2)
        self.assertEqual(posts, [])
        self.assertFalse(marker.exists())

    def test_switch_sample_from_previous_job_not_counted_into_next(self):
        """后台采样归属：采样开始时还是上一条任务，回写时已切到下一条（任务代次变了），这份样本不计入下一条的均值与峰值。"""
        hot = [{"index": 0, "uuid": "GPU-a", "name": "A100", "util": 90.0, "mem_used": 24000.0, "mem_total": 40000.0}]
        holder: dict = {}

        def gpus_side():
            tr = holder.get("tr")
            if tr is not None and holder.pop("interleave", False):
                tr.finish_job(ok=True, rc=0, push=False)
                tr.begin_next_job("j2", push=False)
            return hot

        with mock.patch.object(LE, "collect_gpus", side_effect=gpus_side), \
                mock.patch.object(LE, "collect_mem", return_value={"used_gb": 20.0, "limit_gb": 80.0}):
            tr = LE.EphemeralTracker(url="http://127.0.0.1:9", token="lm_t", project="proj-a", host_id="colab-gen",
                                     job="j1", gpus=[0], interval=999, poster=lambda *a, **k: (200, {"ok": True}))
            holder["tr"] = tr
            holder["interleave"] = True
            tr._sample_once()
        snap = tr.active_jobs()[0].snapshot()
        self.assertEqual(snap["id"], "j2")
        self.assertIsNone(snap["util_mean"])
        self.assertIsNone(snap["vram_peak"])
        self.assertIsNone(snap["ram_peak"])

    def test_switch_resume_batch_keeps_planned_total(self):
        """续接时的计划总数：首批 --batch-total 5，续接批省略时保留会话里的 N；已开跑数 + 本批超过 N 时取大者。"""
        sess = str(Path(self._tmp.name) / "sess_total.json")
        sent: list = []
        post, t_cur = self._srv_post(1794000000.0, sent)
        base = ["batch", "--url", "http://127.0.0.1:9", "--token", "lm_tok", "--project", "proj-a",
                "--host-id", "colab-total", "--keep-vm", "--session-file", sess]
        ok = "{} -c pass".format(sys.executable.replace("\\", "/"))
        jf1 = Path(self._tmp.name) / "jobs_tot1.txt"
        jf2 = Path(self._tmp.name) / "jobs_tot2.txt"
        jf3 = Path(self._tmp.name) / "jobs_tot3.txt"
        jf1.write_text(f"a1 | {ok}\n", encoding="utf-8")
        jf2.write_text(f"a2 | {ok}\n", encoding="utf-8")
        jf3.write_text("".join(f"a{i} | {ok}\n" for i in range(3, 7)), encoding="utf-8")
        with mock.patch.object(LE, "post_push", side_effect=post), \
                mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", return_value=True):
            self.assertEqual(LE.main(base + ["--batch-total", "5", "--jobs", str(jf1)]), 0)
            self.assertEqual(LE.main(base + ["--jobs", str(jf2)]), 0)
            tp = {h["id"]: h for h in EP.overview_hosts([{"id": "proj-a"}], {}, {}, t_cur[0] + 1)[0]}["colab-total"]["task_progress"]
            self.assertEqual((tp["done"], tp["total"]), (2, 5))
            self.assertEqual(LE.main(base + ["--jobs", str(jf3)]), 0)
            tp = {h["id"]: h for h in EP.overview_hosts([{"id": "proj-a"}], {}, {}, t_cur[0] + 1)[0]}["colab-total"]["task_progress"]
            self.assertEqual((tp["done"], tp["total"]), (6, 6))

    def test_switch_resume_batch_over_instance_limit_rejected(self):
        """续接时的计划总数：本实例之前已开跑数 + 本批超过单实例上限 128 时启动前拒绝。"""
        sess = str(Path(self._tmp.name) / "sess_over.json")
        Path(sess).write_text(json.dumps({"project": "proj-a", "host_id": "colab-over", "instance_id": "run-over",
                                          "started_at": 1794000000.0, "job_ids": ["old{:03d}".format(i) for i in range(127)]}), encoding="utf-8")
        jf = Path(self._tmp.name) / "jobs_over.txt"
        jf.write_text("x1 | true\nx2 | true\n", encoding="utf-8")
        posts: list = []
        with mock.patch.object(LE, "post_push", side_effect=lambda *a, **k: posts.append(1) or (200, {"ok": True})), \
                mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", return_value=True):
            rc = LE.main(["batch", "--url", "http://127.0.0.1:9", "--token", "lm_tok", "--project", "proj-a",
                          "--host-id", "colab-over", "--keep-vm", "--session-file", sess,
                          "--jobs", str(jf)])
        self.assertEqual(rc, 2)
        self.assertEqual(posts, [])

    def test_switch_keep_vm_handover_heartbeat_retried_until_acked(self):
        """交棒：--keep-vm 收尾的交棒心跳带着本条终态，第一次没送到就在收尾预算内重发，直到看板确认，不让任务被当成失联。"""
        sent: list = []
        failed_once: list = []

        def fail_first_terminal(body):
            if not failed_once and any(j.get("status") == "done" for j in body.get("jobs") or []):
                failed_once.append(1)
                return True
            return False

        post, t_cur = self._srv_post(1794010000.0, sent, fail_next=fail_first_terminal)
        sess = str(Path(self._tmp.name) / "sess_ack.json")
        with mock.patch.object(LE, "post_push", side_effect=post), \
                mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", return_value=True):
            rc = LE.main(["run", "--url", "http://127.0.0.1:9", "--token", "lm_tok", "--project", "proj-a",
                          "--host-id", "colab-ack", "--job", "k1", "--keep-vm", "--session-file", sess,
                          "--", sys.executable, "-c", "print('ok')"])
        self.assertEqual(rc, 0)
        self.assertEqual(failed_once, [1])
        h = {x["id"]: x for x in EP.overview_hosts([{"id": "proj-a"}], {}, {}, t_cur[0] + 1)[0]}["colab-ack"]
        self.assertTrue(h["worker_up"])
        self.assertIsNotNone(h["handover_until"])
        self.assertEqual([r["name"] for r in h["done"]], ["k1"])

    @unittest.skipUnless(os.name == "posix" and threading.current_thread() is threading.main_thread(), "需要 POSIX 主线程收信号")
    def test_switch_batch_signal_during_heartbeat_start_forwarded(self):
        """信号转发：batch 首条子进程已起、心跳还在起步（首跳等待）时收到 SIGTERM，立刻转给子进程并中止整批，不等任务自然跑完。"""
        tf = Path(self._tmp.name) / "jobs_sig_start.txt"
        marker = Path(self._tmp.name) / "sig2.txt"
        py = sys.executable.replace("\\", "/")
        tf.write_text(
            f"long1 | {py} -c \"import time; time.sleep(12)\"\n"
            f"n2 | {py} -c \"open({str(marker)!r}, 'w').write('1')\"\n",
            encoding="utf-8",
        )
        orig_start = LE.EphemeralTracker.start
        sent: list = []

        def start_and_sig(self_):
            os.kill(os.getpid(), signal.SIGTERM)
            orig_start(self_)

        prev = signal.signal(signal.SIGTERM, lambda *_a: None)   # 兜底：别让默认处理器结束测试进程
        try:
            with mock.patch.object(LE, "post_push", side_effect=lambda u, t, b, **k: sent.append(b) or (200, {"ok": True})), \
                    mock.patch.object(LE, "collect_gpus", return_value=[]), \
                    mock.patch.object(LE, "unassign_runtime", return_value=True), \
                    mock.patch.object(LE.EphemeralTracker, "start", autospec=True, side_effect=start_and_sig):
                t0 = time.monotonic()
                rc = LE.main(["batch", "--url", "http://127.0.0.1:9", "--token", "lm_tok", "--project", "proj-a",
                              "--host-id", "colab-sigstart", "--grace", "2", "--continue-on-fail", "--jobs", str(tf)])
                elapsed = time.monotonic() - t0
        finally:
            signal.signal(signal.SIGTERM, prev)
        self.assertEqual(rc, 143)
        self.assertLess(elapsed, 8.0, "信号应立即转给在跑子进程")
        self.assertFalse(marker.exists())
        self.assertTrue(sent[-1]["closing"])

    @unittest.skipUnless(os.name == "posix" and threading.current_thread() is threading.main_thread(), "需要 POSIX 主线程收信号")
    def test_switch_run_sigint_during_heartbeat_start_forwarded(self):
        """信号转发：run 子进程已起、心跳还在起步时按 Ctrl+C，同样转给子进程并走统一收尾，不把异常抛出去丢下子进程。"""
        sent: list = []
        orig_start = LE.EphemeralTracker.start

        def start_and_int(self_):
            os.kill(os.getpid(), signal.SIGINT)
            orig_start(self_)

        with mock.patch.object(LE, "post_push", side_effect=lambda u, t, b, **k: sent.append(b) or (200, {"ok": True})), \
                mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", return_value=True), \
                mock.patch.object(LE.EphemeralTracker, "start", autospec=True, side_effect=start_and_int):
            t0 = time.monotonic()
            try:
                rc = LE.main(["run", "--url", "http://127.0.0.1:9", "--token", "lm_tok", "--project", "proj-a",
                              "--host-id", "colab-runint", "--job", "r1", "--grace", "2",
                              "--", sys.executable, "-c", "import time; time.sleep(12)"])
            except KeyboardInterrupt:
                rc = None
            elapsed = time.monotonic() - t0
        self.assertIsNotNone(rc, "Ctrl+C 不应越过统一收尾抛出")
        self.assertNotEqual(rc, 0)
        self.assertLess(elapsed, 8.0)
        self.assertTrue(sent[-1]["closing"])

    @unittest.skipUnless(os.name == "posix" and threading.current_thread() is threading.main_thread(), "需要 POSIX 主线程收信号")
    def test_switch_batch_signal_between_jobs_still_releases(self):
        """释放：两条任务之间收到的 SIGTERM 是“停下这批”，不是“宽限期里取消释放”；--unassign-delay 到点照常释放。"""
        unassigned: list = []
        tf = Path(self._tmp.name) / "jobs_gap_sig.txt"
        py = sys.executable.replace("\\", "/")
        tf.write_text(
            f"g1 | {py} -c \"print('g1')\"\n"
            f"g2 | {py} -c \"print('g2')\"\n",
            encoding="utf-8",
        )
        orig_fj = LE.EphemeralTracker.finish_job

        def fj_then_sig(self_, *a, **k):
            orig_fj(self_, *a, **k)
            os.kill(os.getpid(), signal.SIGTERM)

        prev = signal.signal(signal.SIGTERM, lambda *_a: None)
        try:
            with mock.patch.object(LE, "post_push", return_value=(200, {"ok": True})), \
                    mock.patch.object(LE, "collect_gpus", return_value=[]), \
                    mock.patch.object(LE, "unassign_runtime", side_effect=lambda: unassigned.append(True) or True), \
                    mock.patch.object(LE.EphemeralTracker, "finish_job", autospec=True, side_effect=fj_then_sig):
                rc = LE.main(["batch", "--url", "http://127.0.0.1:9", "--token", "lm_tok", "--project", "proj-a",
                              "--host-id", "colab-gapsig", "--unassign-delay", "0.5", "--jobs", str(tf)])
        finally:
            signal.signal(signal.SIGTERM, prev)
        self.assertEqual(rc, 143)
        self.assertEqual(unassigned, [True])

    def test_switch_batch_defaults_apply_to_every_job(self):
        """切换时刻的默认值：batch 的 --artifact-dir、--est 是整批默认，后续任务没写时照样带上，不在换下一条时被清空。"""
        sent: list = []
        post, _ = self._srv_post(1794020000.0, sent)
        ok = "{} -c pass".format(sys.executable.replace("\\", "/"))
        jf = Path(self._tmp.name) / "jobs_defaults.txt"
        jf.write_text(f"d1 | {ok}\nd2 | {ok}\n", encoding="utf-8")
        with mock.patch.object(LE, "post_push", side_effect=post), \
                mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", return_value=True):
            rc = LE.main(["batch", "--url", "http://127.0.0.1:9", "--token", "lm_tok", "--project", "proj-a",
                          "--host-id", "colab-defaults", "--artifact-dir", "/content/drive/MyDrive/runs/x", "--est", "17",
                          "--jobs", str(jf)])
        self.assertEqual(rc, 0)
        last = {j["id"]: j for j in sent[-1]["jobs"]}
        for jid in ("d1", "d2"):
            self.assertEqual(last[jid]["artifact_dir"], "/content/drive/MyDrive/runs/x", jid)
            self.assertEqual(last[jid]["est_min"], 17.0, jid)

    def test_switch_batch_log_dir_one_file_per_job(self):
        """切换时刻的日志归属：--log-dir 按任务各写一个文件，非 ASCII 或含 / 的 id 也不会撞到同一个文件。"""
        log_dir = Path(self._tmp.name) / "logs"
        jf = Path(self._tmp.name) / "jobs_logs.txt"
        py = sys.executable.replace("\\", "/")
        jf.write_text(
            f"实验一 | {py} -c \"print('one')\"\n"
            f"实验二 | {py} -c \"print('two')\"\n"
            f"a/b | {py} -c \"print('ab')\"\n",
            encoding="utf-8",
        )
        with mock.patch.object(LE, "post_push", return_value=(200, {"ok": True})), \
                mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", return_value=True):
            rc = LE.main(["batch", "--url", "http://127.0.0.1:9", "--token", "lm_tok", "--project", "proj-a",
                          "--host-id", "colab-logs", "--log-dir", str(log_dir),
                          "--jobs", str(jf)])
        self.assertEqual(rc, 0)
        files = sorted(log_dir.iterdir())
        self.assertEqual(len(files), 3)
        self.assertEqual(sorted(f.read_text(encoding="utf-8").strip() for f in files), ["ab", "one", "two"])

    def test_switch_session_rejects_job_over_instance_limit_before_body(self):
        """Notebook 会话：第 129 个不同任务在交出用户代码之前就拒绝，不让任务体在心跳被 400 拒收的状态下跑。"""
        ran: list = []
        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            with LE.session(project="proj-a", url="http://127.0.0.1:9", token="lm_t", host_id="colab-sess-cap",
                            interval=999, poster=lambda *a, **k: (200, {"ok": True})) as sess:
                for i in range(LE.JOBS_MAX):
                    with sess.job("t{:03d}".format(i)):
                        pass
                with self.assertRaises(ValueError):
                    with sess.job("t-over"):
                        ran.append(1)
        self.assertEqual(ran, [])

    def test_switch_session_trim_keeps_progress_on_board(self):
        """Notebook 会话：历史终态多到要裁载荷时，看板仍按同实例合并保留已确认的终态，k/N 不回退。"""
        long_dir = "/content/drive/MyDrive/" + "产" * 230
        sent: list = []
        post, t_cur = self._srv_post(1794030000.0, sent)
        n = 128
        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            with LE.session(project="proj-a", url="http://127.0.0.1:9", token="lm_t", host_id="colab-sess-trim",
                            interval=999, task_total=n, poster=post) as sess:
                for i in range(n):
                    with sess.job("会话任务" * 20 + "{:03d}".format(i), artifact_dir=long_dir):
                        pass
        self.assertTrue(any(len(json.dumps(b, ensure_ascii=False).encode("utf-8")) > 100 * 1024 for b in sent))
        h = EP.as_probe("colab-sess-trim", t_cur[0] + 1)[0]
        self.assertEqual(h["task_progress"]["done"], n)

    # ---- 同名重跑：客户端与服务端统一按任务 id 计 ----

    def test_same_id_rerun_flushes_previous_terminal_first(self):
        """同名重跑：上一次运行的终态第一次没送到，重跑前先重发到看板确认，失败那次与重跑那次各记一条用量。"""
        sent: list = []
        fails: list = []

        def fail_first_failed(body):
            if not fails and any(j.get("status") == "failed" for j in body.get("jobs") or []):
                fails.append(1)
                return True
            return False

        post, t_cur = self._srv_post(1794040000.0, sent, fail_next=fail_first_failed)
        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            with LE.session(project="proj-a", url="http://127.0.0.1:9", token="lm_t", host_id="colab-rerun",
                            interval=999, poster=post) as sess:
                with self.assertRaises(RuntimeError):
                    with sess.job("exp1"):
                        raise RuntimeError("第一次跑挂了")
                self.assertEqual(fails, [1])
                with sess.job("exp1"):
                    pass
        sts = [r["st"] for r in _usage_rows("colab-rerun") if r.get("n") == "exp1"]
        self.assertEqual(sorted(sts), ["done", "failed"], "失败那次的终态不得被同名重跑吞掉")

    def test_same_id_rerun_refused_when_previous_terminal_undelivered(self):
        """同名重跑：上一次运行的终态在收尾预算内始终送不到看板，就拒绝重跑并写清原因与处理办法，不进任务体。"""
        ran: list = []

        def post(url, token, body, timeout=15.0, ca=None):
            if any(j.get("status") in ("done", "failed") for j in body.get("jobs") or []):
                return 503, {"error": "模拟看板不可达"}
            return 200, {"ok": True}

        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            tr = LE.EphemeralTracker(url="http://127.0.0.1:9", token="lm_t", project="proj-a", host_id="colab-norerun",
                                     interval=999, finish_budget=1.5, poster=post)
            sess = LE.EphemeralSession(tr)
            with sess.job("exp1"):
                pass
            with self.assertRaises(RuntimeError) as cm:
                with sess.job("exp1"):
                    ran.append(1)
        self.assertEqual(ran, [])
        self.assertIn("exp1", str(cm.exception))
        self.assertIn("换一个任务 id", str(cm.exception))

    def test_resume_counts_distinct_job_ids_not_runs(self):
        """续接计数按不同任务 id：计划 exp1、exp2（N=2），exp1 失败后同名重试成功再跑 exp2，看板 2/2 而不是 2/3。"""
        sess_path = str(Path(self._tmp.name) / "sess_ids.json")
        sent: list = []
        post, t_cur = self._srv_post(1794050000.0, sent)
        base = ["run", "--url", "http://127.0.0.1:9", "--token", "lm_tok", "--project", "proj-a",
                "--host-id", "colab-ids", "--keep-vm", "--session-file", sess_path]
        with mock.patch.object(LE, "post_push", side_effect=post), \
                mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", return_value=True):
            self.assertEqual(LE.main(base + ["--job", "exp1", "--batch-total", "2", "--", sys.executable, "-c", "raise SystemExit(1)"]), 1)
            self.assertEqual(LE.main(base + ["--job", "exp1", "--", sys.executable, "-c", "pass"]), 0)
            self.assertEqual(LE.main(base + ["--job", "exp2", "--", sys.executable, "-c", "pass"]), 0)
        self.assertNotIn("lm_tok", Path(sess_path).read_text(encoding="utf-8"))
        tp = {h["id"]: h for h in EP.overview_hosts([{"id": "proj-a"}], {}, {}, t_cur[0] + 1)[0]}["colab-ids"]["task_progress"]
        self.assertEqual((tp["done"], tp["total"]), (2, 2))

    def test_session_failed_then_same_id_retry_ok_finishes_ok(self):
        """同名重跑：Notebook 会话里 exp1 失败后同名重试成功，整段会话按任务 id 的最终结果收尾为正常结束。"""
        sent: list = []
        post, _ = self._srv_post(1794060000.0, sent)
        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            with LE.session(project="proj-a", url="http://127.0.0.1:9", token="lm_t", host_id="colab-retry-ok",
                            interval=999, poster=post) as sess:
                try:
                    with sess.job("exp1"):
                        raise RuntimeError("第一次跑挂了")
                except RuntimeError:
                    pass
                with sess.job("exp1"):
                    pass
        self.assertTrue(sent[-1]["closing"])
        self.assertEqual(sent[-1]["release_reason"], "任务正常结束")

    def test_batch_continue_on_fail_last_ok_still_enters_fail_grace(self):
        """batch 收尾看整批结果：--continue-on-fail 下前序失败、末条成功，整批退出码非 0 就进失败保修期，不直接释放；末条照旧记完成。"""
        sent: list = []
        unassigned: list = []

        def post(url, token, body, timeout=15.0, ca=None):
            sent.append(json.loads(json.dumps(body)))
            return 200, {"ok": True, "warnings": []}

        jf = Path(self._tmp.name) / "jobs_grace.txt"
        py = sys.executable.replace("\\", "/")
        jf.write_text(
            f"f1 | {py} -c \"raise SystemExit(7)\"\n"
            f"ok2 | {py} -c pass\n",
            encoding="utf-8",
        )
        with mock.patch.object(LE, "post_push", side_effect=post), \
                mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", side_effect=lambda: unassigned.append(time.monotonic()) or True):
            t0 = time.monotonic()
            rc = LE.main(["batch", "--url", "http://127.0.0.1:9", "--token", "lm_tok", "--project", "proj-a",
                          "--host-id", "colab-batch-grace", "--continue-on-fail", "--fail-grace", "1.5", "--unassign",
                          "--jobs", str(jf)])
        self.assertEqual(rc, 7)
        self.assertTrue(any(b.get("grace_until") for b in sent), "整批有失败应先进失败保修期")
        self.assertEqual(len(unassigned), 1)
        self.assertGreaterEqual(unassigned[0] - t0, 1.4, "保修期满才释放")
        last = {j["id"]: j["status"] for j in sent[-1]["jobs"]}
        self.assertEqual(last, {"f1": "failed", "ok2": "done"})

    def test_same_id_rerun_within_same_second_waits_for_next_start_second(self):
        """同名重跑太快：离上次开跑不到 1 秒就等到下一秒再开跑，服务端用量去重键（任务 id + 起点秒）区分得开两次运行。"""
        sent: list = []

        def post(url, token, body, timeout=15.0, ca=None):
            sent.append(json.loads(json.dumps(body)))
            resp, _ = EP.push(body, who="alice", t=time.time())
            return 200, resp

        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            with LE.session(project="proj-a", url="http://127.0.0.1:9", token="lm_t", host_id="colab-fastrerun",
                            interval=999, poster=post) as sess:
                try:
                    with sess.job("exp1"):
                        raise RuntimeError("立刻失败")
                except RuntimeError:
                    pass
                with sess.job("exp1"):
                    pass
        starts = sorted({j["start_ts"] for b in sent for j in b["jobs"] if j["id"] == "exp1" and j.get("start_ts")})
        self.assertEqual(len(starts), 2)
        self.assertGreaterEqual(starts[1] - starts[0], 1.0)
        sts = sorted(r["st"] for r in _usage_rows("colab-fastrerun") if r.get("n") == "exp1")
        self.assertEqual(sts, ["done", "failed"])

    def test_same_id_rerun_lost_running_heartbeat_still_new_run(self):
        """同名重跑：新一次运行的 running 心跳没送到、以同样的终态结束时，服务端 10 秒容差不得把它当成上一次终态的重试吞掉。"""
        sent: list = []
        state = {"rerun": False, "dropped": False}

        def post(url, token, body, timeout=15.0, ca=None):
            if state["rerun"] and not state["dropped"] and any(j.get("status") == "running" for j in body.get("jobs") or []):
                state["dropped"] = True
                return 503, {"error": "模拟一次丢包"}
            sent.append(json.loads(json.dumps(body)))
            try:
                resp, _ = EP.push(body, who="alice", t=time.time())
            except EP.EphemeralError as e:
                return e.code, {"error": str(e)}
            return 200, resp

        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            with LE.session(project="proj-a", url="http://127.0.0.1:9", token="lm_t", host_id="colab-tolerance",
                            interval=999, poster=post) as sess:
                with sess.job("exp1"):
                    pass
                state["rerun"] = True
                with sess.job("exp1"):
                    pass
        self.assertTrue(state["dropped"])
        rows = [r for r in _usage_rows("colab-tolerance") if r.get("n") == "exp1"]
        self.assertEqual([r["st"] for r in rows], ["done", "done"], "第二次运行的用量不得丢失")

    def test_handover_heartbeat_between_jobs_is_time_bounded(self):
        """任务交接时的同步心跳有墙钟预算：看板慢响应时 finish_job / begin_next_job 不无限等，批次能回到停止检查。"""
        def slow(url, token, body, timeout=15.0, ca=None):
            time.sleep(4.0)
            return 200, {"ok": True}

        with mock.patch.object(LE, "collect_gpus", return_value=[]):
            tr = LE.EphemeralTracker(url="http://127.0.0.1:9", token="lm_t", project="proj-a", host_id="colab-slow",
                                     job="s1", interval=999, push_timeout=0.2, poster=slow)
            t0 = time.monotonic()
            tr.finish_job(ok=True, rc=0, handover_grace=600)
            t1 = time.monotonic()
            tr.begin_next_job("s2")
            t2 = time.monotonic()
        self.assertLess(t1 - t0, 2.0, "finish_job 的交接心跳应在预算内返回")
        self.assertLess(t2 - t1, 2.0, "begin_next_job 的交接心跳应在预算内返回")

    def test_c1_batch_jobs_reuses_worker_pure_and_drops_legacy_syntax(self):
        """#706（C1）：batch --jobs 彻底复用 worker/pure.py，删净 --task 与 --tasks-file 旧写法。"""
        # 1) 旧函数与旧参数彻底删除
        self.assertFalse(hasattr(LE, "parse_batch_tasks"), "不应再保留旧 parse_batch_tasks")
        ap = LE.build_parser()
        with mock.patch("sys.stderr"):
            for legacy in (
                ["batch", "--project", "proj-a", "--host-id", "colab-old", "--task", "a::true"],
                ["batch", "--project", "proj-a", "--host-id", "colab-old", "--tasks-file", "t.json"],
                ["batch", "--project", "proj-a", "--host-id", "colab-old"],
            ):
                with self.assertRaises(SystemExit):
                    ap.parse_args(legacy)

        # 2) 复用 worker/pure.py 解析：空行、# 注释、# labmon: par=N、行尾 est_min/gpus=0、shell 复合命令、依赖提示仅 stderr 提醒
        jf = Path(self._tmp.name) / "unified.txt"
        py = sys.executable.replace("\\", "/")
        jf.write_text(
            "# 常规 worker 清单写法\n"
            "# labmon: par=20\n"
            "\n"
            f"prep | {py} -c \"print('a')\" && {py} -c \"print('b')\"  # gpus=0 est_min=12.5\n"
            f"train | {py} -c \"print('t')\"  # est_min=45 vram=8 after=prep\n",
            encoding="utf-8",
        )
        err_buf = io.StringIO()
        with mock.patch("sys.stderr", err_buf):
            tasks, list_par = LE.parse_batch_jobs(str(jf))
        self.assertEqual(list_par, LE.PAR_MAX, "# labmon: par=20 应按 PAR_MAX=16 封顶")
        self.assertEqual([t["id"] for t in tasks], ["prep", "train"])
        self.assertEqual(tasks[0]["est_min"], 12.5)
        self.assertEqual(tasks[0]["gpus"], [])
        self.assertEqual(tasks[1]["est_min"], 45.0)
        self.assertNotIn("gpus", tasks[1])
        self.assertIn("after=/afterany=/gang=", err_buf.getvalue())
        # 命令正文不含行尾 # 提示，且 shell 复合命令可正常执行
        self.assertNotIn("est_min", tasks[0]["cmd"][-1])
        self.assertNotIn("after=prep", tasks[1]["cmd"][-1])
        r = subprocess.run(tasks[0]["cmd"], capture_output=True, text=True, check=False)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines(), ["a", "b"])

        # 3) 空清单、重复任务名、缺少命令均拒绝
        for name, content in (
            ("empty.txt", "# 仅注释\n\n"),
            ("dup.txt", "j1 | true\nj1 | true\n"),
            ("nocmd.txt", "j1 |   # est_min=10\n"),
            ("tsv_old.txt", "j1\ttrue\nj2::true\n"),
        ):
            p = Path(self._tmp.name) / name
            p.write_text(content, encoding="utf-8")
            with self.assertRaises(ValueError, msg=name):
                LE.parse_batch_jobs(str(p))

    def test_c1_ephemeral_fail_closed_without_worker_pure(self):
        """#706（C1）：单文件脱离 labmon 包且同级缺少 worker/pure.py 时 fail-closed 报错，不回退平行解析器。"""
        iso = Path(self._tmp.name) / "isolated"
        iso.mkdir()
        (iso / "labmon_ephemeral.py").write_bytes(Path(LE.__file__).read_bytes())
        jf = iso / "jobs.txt"
        jf.write_text("j1 | true\n", encoding="utf-8")
        code = (
            f"import sys; sys.path.insert(0, {str(iso)!r}); "
            "import labmon_ephemeral as LE; "
            f"LE.parse_batch_jobs({str(jf)!r})"
        )
        r = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("worker/pure.py", r.stderr)
        # 放回同级 worker/pure.py 后单文件立刻复用成功，且不导入 labmon 包
        (iso / "worker").mkdir()
        (iso / "worker" / "pure.py").write_bytes((Path(LE.__file__).resolve().parent / "worker" / "pure.py").read_bytes())
        ok_code = (
            f"import sys; sys.path.insert(0, {str(iso)!r}); "
            "import labmon_ephemeral as LE; "
            f"tasks, par = LE.parse_batch_jobs({str(jf)!r}); "
            "assert 'labmon' not in sys.modules; "
            "assert [t['id'] for t in tasks] == ['j1'] and par == 1"
        )
        r2 = subprocess.run([sys.executable, "-I", "-c", ok_code], capture_output=True, text=True)
        self.assertEqual(r2.returncode, 0, r2.stderr)

    def test_c1_ephemeral_executor_frozen_ast_guard(self):
        """#706（C1）：冻结 labmon_ephemeral.py 新增依赖/准入/推演等第二套调度执行器逻辑与平行清单解析。"""
        src = Path(LE.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src, filename="labmon_ephemeral.py", feature_version=(3, 8))
        fn_names = {n.name for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        assign_names = {
            t.id for n in ast.walk(tree) if isinstance(n, ast.Assign)
            for t in n.targets if isinstance(t, ast.Name)
        }
        forbidden_fns = {
            "parse_batch_tasks", "parse_jobs", "list_par", "job_hints", "job_body", "hints",
            "dep_block", "dep_state", "dep_waiting", "dep_met", "gang_sync", "gang_block",
            "place", "admit", "simulate", "forecast", "override_hit", "load_overrides",
        }
        self.assertEqual(fn_names & forbidden_fns, set(), "labmon_ephemeral.py 禁止平行清单解析或新增调度执行器函数")
        self.assertNotIn("PAR_RE", assign_names, "labmon_ephemeral.py 不得另写 PAR_RE，必须复用 worker/pure.py")
        # 冻结 CLI 参数：batch 不允许旧参数或新增调度参数
        ap = LE.build_parser()
        batch_opts = set()
        for act in ap._actions:
            if isinstance(act, argparse._SubParsersAction):
                bp = act.choices["batch"]
                for ba in bp._actions:
                    batch_opts.update(ba.option_strings)
        self.assertIn("--jobs", batch_opts)
        forbidden_opts = {"--task", "--tasks-file", "--after", "--afterany", "--gang", "--needs", "--pause", "--drain"}
        self.assertEqual(batch_opts & forbidden_opts, set(), "batch 不得保留旧参数或新增冻结的调度参数")

    @unittest.skipUnless(os.name == "posix", "需要 POSIX 进程组信号语义")
    def test_c1_shell_wrapped_batch_kills_pgroup_when_shell_exits_first(self):
        """#706 Codex P1 回归：bash -c 复合命令收到 SIGTERM 后 shell 先退、子进程忽略 SIGTERM 仍持管道时，宽限期满必须 SIGKILL 整个进程组。"""
        child_pid_file = Path(self._tmp.name) / "child.pid"
        jf = Path(self._tmp.name) / "jobs_ign.txt"
        py = sys.executable.replace("\\", "/")
        child_code = (
            "import os, pathlib, signal, time; "
            "signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            f"pathlib.Path({str(child_pid_file)!r}).write_text(str(os.getpid())); "
            "print('READY', flush=True); "
            "time.sleep(60)"
        )
        jf.write_text(f"ign | {py} -c \"{child_code}\" && echo done\n", encoding="utf-8")
        sent: list[dict] = []

        def stop_post(url, token, body, timeout=15.0, ca=None):
            sent.append(json.loads(json.dumps(body)))
            if not body.get("closing"):
                deadline = time.monotonic() + 5.0
                while not child_pid_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                return 200, {"ok": True, "warnings": [], "action": "stop"}
            return 200, {"ok": True, "warnings": []}

        with mock.patch.object(LE, "post_push", side_effect=stop_post), \
                mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", return_value=True):
            t0 = time.monotonic()
            rc = LE.main([
                "batch", "--url", "http://127.0.0.1:9", "--token", "lm_tok",
                "--project", "proj-a", "--host-id", "colab-ign", "--grace", "0.4",
                "--jobs", str(jf),
            ])
            elapsed = time.monotonic() - t0
        self.assertNotEqual(rc, 0)
        self.assertTrue(child_pid_file.exists(), "应已启动忽略 SIGTERM 的子进程")
        self.assertLess(elapsed, 8.0, "子进程忽略 SIGTERM 时应在 grace 后被 SIGKILL，不得卡死管道")
        self.assertTrue(sent[-1]["closing"])
        cpid = int(child_pid_file.read_text(encoding="utf-8").strip())
        time.sleep(0.1)
        alive = True
        try:
            os.kill(cpid, 0)
        except OSError:
            alive = False
        self.assertFalse(alive, "忽略 SIGTERM 的子进程应随进程组被 SIGKILL 清理")

    @unittest.skipUnless(os.name == "posix", "需要 POSIX 进程组信号语义")
    def test_c1_shell_wrapped_redirected_child_gets_full_grace_for_checkpoint(self):
        """#706 Codex 复审 P1 回归：输出重定向到文件的复合命令收到 SIGTERM 后 shell 先退，必须等子进程在 --grace 内保存完 checkpoint 退出，不得提前 SIGKILL。"""
        child_pid_file = Path(self._tmp.name) / "ckpt_child.pid"
        ckpt_file = Path(self._tmp.name) / "checkpoint.ok"
        red_log = Path(self._tmp.name) / "train.log"
        jf = Path(self._tmp.name) / "jobs_ckpt.txt"
        py = sys.executable.replace("\\", "/")
        child_code = (
            "import os, pathlib, signal, sys, time; "
            "got = [False]; "
            "signal.signal(signal.SIGTERM, lambda *a: got.__setitem__(0, True)); "
            f"pathlib.Path({str(child_pid_file)!r}).write_text(str(os.getpid())); "
            "t0 = time.monotonic(); "
            "\nwhile not got[0] and time.monotonic() - t0 < 30: time.sleep(0.02)\n"
            "time.sleep(0.35); "
            f"pathlib.Path({str(ckpt_file)!r}).write_text('saved'); "
            "sys.exit(0)"
        )
        # 写成单行 python -c（无换行）并用 >train.log 2>&1 重定向，使子进程不持有监控管道
        child_script = Path(self._tmp.name) / "train_ckpt.py"
        child_script.write_text(child_code, encoding="utf-8")
        jf.write_text(f"ckpt | {py} {str(child_script)} >{str(red_log)} 2>&1 && echo done\n", encoding="utf-8")

        def stop_post(url, token, body, timeout=15.0, ca=None):
            if not body.get("closing"):
                deadline = time.monotonic() + 5.0
                while not child_pid_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.05)
                return 200, {"ok": True, "warnings": [], "action": "stop"}
            return 200, {"ok": True, "warnings": []}

        with mock.patch.object(LE, "post_push", side_effect=stop_post), \
                mock.patch.object(LE, "collect_gpus", return_value=[]), \
                mock.patch.object(LE, "unassign_runtime", return_value=True):
            t0 = time.monotonic()
            rc = LE.main([
                "batch", "--url", "http://127.0.0.1:9", "--token", "lm_tok",
                "--project", "proj-a", "--host-id", "colab-ckpt", "--grace", "2.0",
                "--jobs", str(jf),
            ])
            elapsed = time.monotonic() - t0
        self.assertNotEqual(rc, 0)
        self.assertTrue(ckpt_file.exists(), "子进程应在 --grace 宽限期内写完 checkpoint，不得在 shell 退出后立刻 SIGKILL")
        self.assertEqual(ckpt_file.read_text(encoding="utf-8"), "saved")
        self.assertLess(elapsed, 1.8, "子进程写完退出后应立即结束等待，无需死等完整 --grace")


if __name__ == "__main__":
    unittest.main()

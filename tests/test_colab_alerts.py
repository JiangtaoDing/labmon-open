"""Colab 临时实例按 CU 速率收紧 gpu_idle 告警（S7）与产物落盘位置提示（S8）真实上游集成测试（#690 Q14 / #726）。"""
from __future__ import annotations

import contextlib
import io
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from labmon import api as API
from labmon import caps as CP
from labmon import colab_launch as CL
from labmon import collect as C
from labmon import config as CF
from labmon import ephemeral as EP
from labmon import projects as PJ
from labmon import state as ST
from labmon import waits as W

T0 = 1766000000.0


def _make_project(root: Path, pid: str = "proj-colab", *, gpu_idle_min: int = 15, gpu_idle_util: float = 5.0) -> tuple[dict, Path]:
    """用真实项目配置构造一个包含临时主机的项目配置与输出目录。"""
    pdir = root / "projects" / pid
    out_dir = pdir / "out"
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg_text = (
        f'id = "{pid}"\n'
        f'title = "Colab 测试项目"\n'
        f'interval = 60\n'
        f'hide_done_hours = 24\n\n'
        f'[alerts]\n'
        f'gpu_idle_util = {gpu_idle_util}\n'
        f'gpu_idle_min = {gpu_idle_min}\n'
    )
    cfg_path = pdir / "monitor.toml"
    cfg_path.write_text(cfg_text, encoding="utf-8")
    cfg = CF.load(cfg_path)
    return cfg, out_dir


def _push_colab(
    *,
    pid: str = "proj-colab",
    hid: str = "colab-a100-1",
    label: str = "Colab A100",
    accel: str = "A100",
    cu_rate: float | None = 11.8,
    gpu_util: float = 0.0,
    phase: str | None = "running",
    job_id: str = "exp1",
    job_status: str = "running",
    artifact_dir: str | None = "/content/work/runs/exp1",
    storage: list[dict] | None = None,
    gpus: list[dict] | None = None,
    cpu_pct: float | None = None,
    started_at: float = T0 - 3600,
    t: float = T0,
    closing: bool = False,
    released: bool | None = None,
    fail_reason: str | None = None,
) -> dict:
    """走真实 ephemeral.push 写入状态文件。"""
    if gpus is None:
        gpus = [{"index": 0, "name": f"NVIDIA {accel}", "util": gpu_util, "mem_used": 1024, "mem_total": 40960}]
    if storage is None:
        storage = [
            {"kind": "local", "label": "容器本地盘", "path": "/content", "total_gb": 100.0, "avail_gb": 80.0},
            {"kind": "cloud", "label": "Google Drive", "path": "/content/drive/MyDrive", "total_gb": 15.0, "avail_gb": 10.0},
        ]
    job = {
        "id": job_id,
        "status": job_status,
        "start_ts": started_at,
        "est_min": 60,
        "artifact_dir": artifact_dir,
    }
    if job_status in ("done", "failed"):
        job["end_ts"] = t
    if fail_reason:
        job["fail_reason"] = fail_reason
    body = {
        "project": pid,
        "host_id": hid,
        "instance_id": f"inst-{hid}",
        "label": label,
        "accel": accel,
        "started_at": started_at,
        "phase": phase,
        "gpus": gpus,
        "storage": storage,
        "jobs": [job],
        "closing": closing,
    }
    if cu_rate is not None:
        body["cu_rate"] = cu_rate
    if cpu_pct is not None:
        body["cpu_pct"] = cpu_pct
    if released is not None:
        body["released"] = released
    res, _ = EP.push(body, who="alice", who_role="admin", t=t)
    return res


def _build_with_ephemeral(cfg: dict, out_dir: Path, hid: str, *, t: float) -> dict:
    """走真实上游链路（ephemeral.as_probe → collect.build）产出项目快照。"""
    ephs = EP.project_hosts(cfg["id"], t, hide_s=cfg["hide_done_hours"] * 3600)
    ehs = list(cfg["hosts"])
    eqs = list(cfg["queues"])
    seen = {h["id"] for h in ehs}
    for rec in ephs:
        rh = rec["host_id"]
        if rh in seen:
            continue
        seen.add(rh)
        ehs.append({
            "id": rh, "label": rec.get("label") or rh, "ephemeral": True,
            "ssh": None, "returned": None, "mounts": [], "checks": [], "shared": [], "worker_home": "",
        })
        eqs.append({
            "id": f"ephemeral:{rh}", "host": rh, "root": f"ephemeral/{rh}",
            "jobs": EP.EPHEMERAL_QUEUE, "type": "ephemeral", "discover": False,
            "reg": True, "reg_live": True, "hide_done_hours": cfg["hide_done_hours"],
            "read_via": None, "label": "",
        })
    ecfg = dict(cfg, hosts=ehs, queues=eqs)
    probes = {h["id"]: EP.as_probe(h["id"], t) for h in ehs if CP.host_caps(h).link == "push"}
    with mock.patch("labmon.collect.time.time", return_value=t):
        return C.build(ecfg, probes, out_dir, {"ok": True, "since": None}, {"hosts": []})


class ColabAlertsTest(unittest.TestCase):
    """S7 + S8 真实上游构造器集成测试。"""

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self._env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(self.root / "state"),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
            "LABMON_LAN": "off",
        })
        self._env.start()
        # 登记测试项目供 ephemeral.push 校验
        pdir = PJ.root() / "proj-colab"
        pdir.mkdir(parents=True, exist_ok=True)
        (pdir / "monitor.toml").write_text('id = "proj-colab"\ntitle = "Colab"\n', encoding="utf-8")

    def tearDown(self):
        self._env.stop()
        self._tmp.cleanup()

    # ---------------- S7：按 CU 速率收紧 gpu_idle ----------------

    def test_gpu_idle_threshold_tiers_and_caps(self):
        """验证不同 CU 速率与型号的收紧分档，以及 base_min 更短时不放松。"""
        self.assertEqual(EP.gpu_idle_threshold({"cu_rate": 11.8, "accel": "A100"}, 15)[0], 5.0)
        self.assertEqual(EP.gpu_idle_threshold({"cu_rate": 4.8, "accel": "L4"}, 15)[0], 8.0)
        self.assertEqual(EP.gpu_idle_threshold({"cu_rate": 1.96, "accel": "T4"}, 15)[0], 10.0)
        # 未报 cu_rate 时优先读 spec_rates，再按型号兜底
        eff, rate, desc = EP.gpu_idle_threshold({"accel": "A100"}, 15, spec_rates={"A100": 12.5})
        self.assertEqual((eff, rate), (5.0, 12.5))
        self.assertIn("12.5 CU/hr", desc)
        self.assertEqual(EP.gpu_idle_threshold({"accel": "A100"}, 15)[0], 5.0)
        self.assertEqual(EP.gpu_idle_threshold({"accel": "L4"}, 15)[0], 8.0)
        self.assertEqual(EP.gpu_idle_threshold({"accel": "T4"}, 15)[0], 10.0)
        # 项目配置的 gpu_idle_min 比收紧档更短时，取更短值
        self.assertEqual(EP.gpu_idle_threshold({"cu_rate": 11.8, "accel": "A100"}, 3)[0], 3.0)
        # 能力声明核对
        c_eph = CP.host_caps(CP.CAP_PROFILES["colab_ephemeral"].cfg)
        self.assertTrue(CP.supports(c_eph, "gpu_idle_tight")[0])
        c_scm = CP.host_caps(CP.CAP_PROFILES["scm_self"].cfg)
        ok_scm, why_scm = CP.supports(c_scm, "gpu_idle_tight")
        self.assertFalse(ok_scm)
        self.assertIn("不按小时/CU 计费", why_scm)

    def test_s7_a100_triggers_at_5min_while_t4_waits_until_10min(self):
        """真实上游链路：A100（11.8 CU/hr）空转 5 分钟即报 gpu_idle，T4（1.96 CU/hr）5 分钟不报、10 分钟才报。"""
        cfg, out_dir = _make_project(self.root, gpu_idle_min=15, gpu_idle_util=5.0)
        t_start = T0
        # t=0 推入 A100 与 T4 两台在线临时实例，GPU 利用率均为 0%
        _push_colab(hid="colab-a100-1", label="Colab A100", accel="A100", cu_rate=11.8, gpu_util=0.0, t=t_start)
        _push_colab(hid="colab-t4-1", label="Colab T4", accel="T4", cu_rate=1.96, gpu_util=0.0, job_id="exp_t4", t=t_start)
        snap0 = _build_with_ephemeral(cfg, out_dir, "colab-a100-1", t=t_start)
        self.assertFalse(any(a["key"].startswith("gpu_idle:") for a in snap0["alerts"]), "单点采样不得立即触发 gpu_idle")

        # t + 5 分钟（300s）：A100 应触发 gpu_idle，T4 不得触发
        t5 = t_start + 300
        _push_colab(hid="colab-a100-1", label="Colab A100", accel="A100", cu_rate=11.8, gpu_util=0.0, t=t5)
        _push_colab(hid="colab-t4-1", label="Colab T4", accel="T4", cu_rate=1.96, gpu_util=0.0, job_id="exp_t4", t=t5)
        snap5 = _build_with_ephemeral(cfg, out_dir, "colab-a100-1", t=t5)
        a100_alerts = [a for a in snap5["alerts"] if a["key"].startswith("gpu_idle:colab-a100-1:")]
        t4_alerts_5 = [a for a in snap5["alerts"] if a["key"].startswith("gpu_idle:colab-t4-1:")]
        self.assertEqual(len(a100_alerts), 1, f"A100 空转 5 分钟应触发 gpu_idle，实际告警：{snap5['alerts']}")
        self.assertEqual(t4_alerts_5, [], "T4 空转 5 分钟未满 10 分钟不应触发 gpu_idle")
        a100_a = a100_alerts[0]
        self.assertEqual(a100_a["to"], "both")
        self.assertIn("11.8 CU/hr", a100_a["msg"])
        self.assertIn("5 分钟", a100_a["msg"])
        self.assertIn("labmon colab stop", a100_a["msg"])
        self.assertIn("停实例", a100_a["page"])

        # t + 10 分钟（600s）：T4 也应触发 gpu_idle
        t10 = t_start + 600
        _push_colab(hid="colab-a100-1", label="Colab A100", accel="A100", cu_rate=11.8, gpu_util=0.0, t=t10)
        _push_colab(hid="colab-t4-1", label="Colab T4", accel="T4", cu_rate=1.96, gpu_util=0.0, job_id="exp_t4", t=t10)
        snap10 = _build_with_ephemeral(cfg, out_dir, "colab-t4-1", t=t10)
        t4_alerts_10 = [a for a in snap10["alerts"] if a["key"].startswith("gpu_idle:colab-t4-1:")]
        self.assertEqual(len(t4_alerts_10), 1, f"T4 空转 10 分钟应触发 gpu_idle，实际告警：{snap10['alerts']}")
        self.assertIn("1.96 CU/hr", t4_alerts_10[0]["msg"])
        self.assertIn("10 分钟", t4_alerts_10[0]["msg"])

    def test_s7_exempt_staging_active_cpu_and_offline(self):
        """边界场景：staging 准备阶段、实时 GPU 活跃、纯 CPU 实例、离线/已释放实例均不得误报 gpu_idle。"""
        cfg, out_dir = _make_project(self.root, gpu_idle_min=15, gpu_idle_util=5.0)
        # 1. staging 阶段空转 10 分钟不报
        for dt in (0, 300, 600):
            _push_colab(hid="colab-stage", label="Colab Stage", accel="A100", cu_rate=11.8, gpu_util=0.0, phase="staging", t=T0 + dt)
            snap = _build_with_ephemeral(cfg, out_dir, "colab-stage", t=T0 + dt)
        self.assertFalse(any(a["key"].startswith("gpu_idle:colab-stage:") for a in snap["alerts"]))

        # 2. 纯 CPU 无 GPU 列表不报
        for dt in (0, 300, 600):
            _push_colab(hid="colab-cpu", label="Colab CPU", accel="CPU", cu_rate=0.5, gpus=[], t=T0 + dt)
            snap = _build_with_ephemeral(cfg, out_dir, "colab-cpu", t=T0 + dt)
        self.assertFalse(any(a["key"].startswith("gpu_idle:colab-cpu:") for a in snap["alerts"]))

        # 3. 实时 GPU 利用率突然拉起（now_active 守门）不报
        _push_colab(hid="colab-wake", label="Colab Wake", accel="A100", cu_rate=11.8, gpu_util=0.0, t=T0)
        _build_with_ephemeral(cfg, out_dir, "colab-wake", t=T0)
        _push_colab(hid="colab-wake", label="Colab Wake", accel="A100", cu_rate=11.8, gpu_util=85.0, t=T0 + 300)
        snap = _build_with_ephemeral(cfg, out_dir, "colab-wake", t=T0 + 300)
        self.assertFalse(any(a["key"].startswith("gpu_idle:colab-wake:") for a in snap["alerts"]))

        # 4. 离线后只报 host_down，不与 gpu_idle 撞车
        _push_colab(hid="colab-down", label="Colab Down", accel="A100", cu_rate=11.8, gpu_util=0.0, t=T0)
        _build_with_ephemeral(cfg, out_dir, "colab-down", t=T0)
        snap_down = _build_with_ephemeral(cfg, out_dir, "colab-down", t=T0 + 400)
        self.assertTrue(any(a["key"].startswith("host_down:colab-down:") for a in snap_down["alerts"]))
        self.assertFalse(any(a["key"].startswith("gpu_idle:colab-down:") for a in snap_down["alerts"]))

    # ---------------- S8：产物落盘位置提示 ----------------

    def test_artifact_vol_unique_classifier(self):
        """验证 artifact_vol 对挂载点最长前缀、路径边界、Drive、rclone 与本地盘的唯一判定。"""
        storage = [
            {"kind": "local", "path": "/content"},
            {"kind": "cloud", "path": "/content/drive/MyDrive"},
        ]
        v_drive = EP.artifact_vol("/content/drive/MyDrive/labmon/projects/p/runs/r1", storage)
        self.assertEqual(v_drive["vol"], "drive")
        self.assertTrue(v_drive["persistent"])
        self.assertIn("实例释放后保留", EP.artifact_vol_text("/content/drive/MyDrive/labmon/r1", storage))

        v_local = EP.artifact_vol("/content/work/runs/r1", storage)
        self.assertEqual(v_local["vol"], "local")
        self.assertFalse(v_local["persistent"])
        self.assertIn("实例销毁即丢失", EP.artifact_vol_text("/content/work/runs/r1", storage))

        # 路径边界：/content/drive2 不得被 /content/drive 误判为 Drive
        v_edge = EP.artifact_vol("/content/drive2/runs/r1")
        self.assertEqual(v_edge["vol"], "local")

        # rclone 远端前缀判为 Drive，Windows 盘符 C:\... 不得误判为 rclone
        self.assertEqual(EP.artifact_vol("gdrive:labmon/projects/p/runs/r1")["vol"], "drive")
        self.assertEqual(EP.artifact_vol("C:\\work\\runs\\r1")["vol"], "local")
        self.assertIsNone(EP.artifact_vol(None))
        self.assertIsNone(EP.artifact_vol("   "))

    def test_s8_waits_status_alerts_and_launch_hint(self):
        """真实上游链路：done/failed 通知、host_down/host_expiring 告警、labmon status 与 launch 输出均区分本地盘 vs Drive。"""
        cfg, out_dir = _make_project(self.root)
        # 1. 本地盘任务完成与 Drive 任务完成
        _push_colab(
            hid="colab-loc", label="Colab Local", accel="L4", cu_rate=4.8,
            job_id="job_local_done", job_status="done",
            artifact_dir="/content/work/runs/job_local_done", t=T0,
        )
        _push_colab(
            hid="colab-drv", label="Colab Drive", accel="L4", cu_rate=4.8,
            job_id="job_drive_done", job_status="done",
            artifact_dir="/content/drive/MyDrive/labmon/projects/proj-colab/runs/job_drive_done", t=T0,
        )
        snap = _build_with_ephemeral(cfg, out_dir, "colab-loc", t=T0)
        ST.save_json(PJ.out_dir("proj-colab") / "snapshot.json", snap)

        # waits.job_state：done 态应清晰区分本地盘 vs Drive
        st_loc = W.job_state(snap, "job_local_done", [])
        self.assertEqual(st_loc["st"], "done")
        self.assertIn("容器本地盘", st_loc["text"])
        self.assertIn("实例销毁即丢失", st_loc["text"])

        st_drv = W.job_state(snap, "job_drive_done", [])
        self.assertEqual(st_drv["st"], "done")
        self.assertIn("Google Drive", st_drv["text"])
        self.assertIn("实例释放后保留", st_drv["text"])

        # api.status：应展示临时实例已完成产物及落盘位置
        res_st = API.status("proj-colab", glob={"hosts": []}, now=T0)
        self.assertEqual(res_st["rc"], 0)
        self.assertIn("临时实例已完成产物", res_st["out"])
        self.assertIn("容器本地盘", res_st["out"])
        self.assertIn("Google Drive", res_st["out"])

        # 2. 本地盘任务失败与临期告警：不得误导去云盘续跑，应提醒本地盘易失
        _push_colab(
            hid="colab-fail-loc", label="Colab FailLocal", accel="A100", cu_rate=11.8,
            job_id="job_fail_loc", job_status="failed", fail_reason="OOM",
            artifact_dir="/content/work/runs/job_fail_loc", started_at=T0 - 23 * 3600, t=T0,
        )
        _push_colab(
            hid="colab-exp-loc", label="Colab ExpLocal", accel="A100", cu_rate=11.8,
            job_id="job_exp_loc", job_status="running",
            artifact_dir="/content/work/runs/job_exp_loc", started_at=T0 - 23 * 3600, t=T0,
        )
        snap2 = _build_with_ephemeral(cfg, out_dir, "colab-fail-loc", t=T0)
        fail_a = next(a for a in snap2["alerts"] if a["key"] == "failed:job_fail_loc")
        self.assertIn("容器本地盘", fail_a["msg"])
        self.assertNotIn("ckpt/latest.pt 续跑", fail_a["msg"])

        exp_a = next(a for a in snap2["alerts"] if a["key"].startswith("host_expiring:colab-exp-loc:"))
        self.assertIn("容器本地盘", exp_a["msg"])
        self.assertIn("实例销毁即丢失", exp_a["page"])

        st_fail_loc = W.job_state(snap2, "job_fail_loc", [])
        self.assertEqual(st_fail_loc["st"], "failed")
        self.assertIn("容器本地盘", st_fail_loc["text"])
        self.assertNotIn("ckpt/latest.pt 续跑", st_fail_loc["text"])

        # 3. labmon colab launch 输出产物落盘位置
        buf = io.StringIO()
        with mock.patch.object(EP, "find_colab_bin", return_value="colab"), \
             mock.patch.object(EP, "sync_colab_usage", return_value=0), \
             mock.patch.object(CL, "_remote_env", return_value=({"LABMON_URL": "https://x", "LABMON_TOKEN": "tok"}, None)), \
             mock.patch.object(CL.CR, "exec_remote", side_effect=[
                 {"pid": 1234, "starttime": 100, "log": "/tmp/l.log"},
                 {"alive": True, "online": True},
             ]), \
             contextlib.redirect_stdout(buf):
            rc = CL.launch_cli(
                ["attach", "--project", "proj-colab", "--host-id", "colab-loc-launch",
                 "--job", "j1", "--pid", "1234", "--artifact-dir", "/content/work/runs/j1"],
                sleep=lambda _s: None,
            )
        self.assertEqual(rc, 0)
        self.assertIn("产物落盘：/content/work/runs/j1（容器本地盘", buf.getvalue())

    # ---------------- Codex P2 回归用例（5 条全覆盖） ----------------

    def test_p2_explicit_no_gpu_job_on_gpu_instance_no_false_idle(self):
        """P2-1：有 GPU 的 A100 实例上只跑显式 gpus=[] 的 CPU 任务，空转 5 分钟不得误报 gpu_idle。"""
        cfg, out_dir = _make_project(self.root, gpu_idle_min=15, gpu_idle_util=5.0)
        for dt in (0, 300):
            EP.push({
                "project": "proj-colab",
                "host_id": "colab-nogpu-job",
                "instance_id": "inst-nogpu",
                "label": "Colab A100 CPUJob",
                "accel": "A100",
                "cu_rate": 11.8,
                "started_at": T0 - 600,
                "phase": "running",
                "gpus": [{"index": 0, "name": "NVIDIA A100", "util": 0.0, "mem_used": 0, "mem_total": 40960}],
                "jobs": [{"id": "cpu_only_task", "status": "running", "gpus": [], "start_ts": T0 - 600, "est_min": 60}],
            }, who="alice", who_role="admin", t=T0 + dt)
            snap = _build_with_ephemeral(cfg, out_dir, "colab-nogpu-job", t=T0 + dt)
        self.assertFalse(any(a["key"].startswith("gpu_idle:colab-nogpu-job:") for a in snap["alerts"]))

    def test_p2_local_parent_does_not_shadow_known_drive_subpath(self):
        """P2-2：客户端未传 --drive-root 仅上报 /content 本地盘时，/content/drive/MyDrive/... 仍须判为 Google Drive。"""
        only_local = [{"kind": "local", "label": "容器本地盘", "path": "/content", "total_gb": 100.0, "avail_gb": 80.0}]
        v = EP.artifact_vol("/content/drive/MyDrive/labmon/projects/proj-colab/runs/exp1", only_local)
        self.assertEqual(v["vol"], "drive")
        self.assertTrue(v["persistent"])
        self.assertIn("实例释放后保留", EP.artifact_vol_text("/content/drive/MyDrive/labmon/runs/exp1", only_local))
        # 本地目录仍判 local
        v_loc = EP.artifact_vol("/content/work/runs/exp1", only_local)
        self.assertEqual(v_loc["vol"], "local")

    def test_p2_par_mixed_staging_and_running_still_triggers_gpu_idle(self):
        """P2-3：同一实例多路并行一路 staging、另一路 running 且 GPU 0% 满 5 分钟，不得因车道 prep 汇总而误豁免。"""
        cfg, out_dir = _make_project(self.root, gpu_idle_min=15, gpu_idle_util=5.0)
        for dt in (0, 300):
            EP.push({
                "project": "proj-colab",
                "host_id": "colab-par-mix",
                "instance_id": "inst-par-mix",
                "label": "Colab A100 Par",
                "accel": "A100",
                "cu_rate": 11.8,
                "par": 2,
                "started_at": T0 - 600,
                "phase": "running",
                "gpus": [{"index": 0, "name": "NVIDIA A100", "util": 0.0, "mem_used": 1024, "mem_total": 40960}],
                "jobs": [
                    {"id": "lane_stage", "status": "running", "gpus": [0], "phase": "staging", "start_ts": T0 - 600, "est_min": 60},
                    {"id": "lane_run", "status": "running", "gpus": [0], "phase": "running", "start_ts": T0 - 600, "est_min": 60},
                ],
            }, who="alice", who_role="admin", t=T0 + dt)
            snap = _build_with_ephemeral(cfg, out_dir, "colab-par-mix", t=T0 + dt)
        self.assertTrue(any(a["key"].startswith("gpu_idle:colab-par-mix:") for a in snap["alerts"]), f"混排 running 路应触发 gpu_idle，实际：{snap['alerts']}")

    def test_p2_instance_replacement_resets_idle_stretch_and_key(self):
        """P2-4：同 host_id 释放旧实例后换新 instance_id 再次空转，须生成独立新告警键且不被旧历史提前触发。"""
        cfg, out_dir = _make_project(self.root, gpu_idle_min=15, gpu_idle_util=5.0)
        # 旧实例空转 5 分钟触发第一次告警
        for dt in (0, 300):
            EP.push({
                "project": "proj-colab",
                "host_id": "colab-reuse",
                "instance_id": "inst-old-1",
                "label": "Colab A100",
                "accel": "A100",
                "cu_rate": 11.8,
                "started_at": T0 - 600,
                "phase": "running",
                "gpus": [{"index": 0, "name": "NVIDIA A100", "util": 0.0, "mem_used": 512, "mem_total": 40960}],
                "jobs": [{"id": "j_old", "status": "running", "gpus": [0], "start_ts": T0 - 600, "est_min": 60}],
            }, who="alice", who_role="admin", t=T0 + dt)
            snap_old = _build_with_ephemeral(cfg, out_dir, "colab-reuse", t=T0 + dt)
        old_keys = [a["key"] for a in snap_old["alerts"] if a["key"].startswith("gpu_idle:colab-reuse:")]
        self.assertEqual(len(old_keys), 1)

        # 释放旧实例
        EP.push({
            "project": "proj-colab", "host_id": "colab-reuse", "instance_id": "inst-old-1",
            "label": "Colab A100", "accel": "A100", "cu_rate": 11.8,
            "closing": True, "released": True, "jobs": [{"id": "j_old", "status": "done", "gpus": [0]}],
        }, who="alice", who_role="admin", t=T0 + 360)
        _build_with_ephemeral(cfg, out_dir, "colab-reuse", t=T0 + 360)

        # 接入新实例 t=T0+400：单点不得被旧实例历史提前触发
        EP.push({
            "project": "proj-colab",
            "host_id": "colab-reuse",
            "instance_id": "inst-new-2",
            "label": "Colab A100",
            "accel": "A100",
            "cu_rate": 11.8,
            "started_at": T0 + 400,
            "phase": "running",
            "gpus": [{"index": 0, "name": "NVIDIA A100", "util": 0.0, "mem_used": 512, "mem_total": 40960}],
            "jobs": [{"id": "j_new", "status": "running", "gpus": [0], "start_ts": T0 + 400, "est_min": 60}],
        }, who="alice", who_role="admin", t=T0 + 400)
        snap_new0 = _build_with_ephemeral(cfg, out_dir, "colab-reuse", t=T0 + 400)
        self.assertFalse(any(a["key"].startswith("gpu_idle:colab-reuse:") for a in snap_new0["alerts"]))

        # 新实例空转满 5 分钟（t=T0+700）：应生成与旧实例不同的新告警键
        EP.push({
            "project": "proj-colab",
            "host_id": "colab-reuse",
            "instance_id": "inst-new-2",
            "label": "Colab A100",
            "accel": "A100",
            "cu_rate": 11.8,
            "started_at": T0 + 400,
            "phase": "running",
            "gpus": [{"index": 0, "name": "NVIDIA A100", "util": 0.0, "mem_used": 512, "mem_total": 40960}],
            "jobs": [{"id": "j_new", "status": "running", "gpus": [0], "start_ts": T0 + 400, "est_min": 60}],
        }, who="alice", who_role="admin", t=T0 + 700)
        snap_new5 = _build_with_ephemeral(cfg, out_dir, "colab-reuse", t=T0 + 700)
        new_keys = [a["key"] for a in snap_new5["alerts"] if a["key"].startswith("gpu_idle:colab-reuse:")]
        self.assertEqual(len(new_keys), 1)
        self.assertNotEqual(new_keys[0], old_keys[0], "新实例空转应生成独立告警键，避免被旧实例去重吞掉")

    def test_p2_multi_gpu_spec_prefix_fallback(self):
        """P2-5：无 cu_rate 时，2xA100 / 2xL4 等多卡前缀规格须命中对应高耗/中耗收紧档。"""
        self.assertEqual(EP.gpu_idle_threshold({"accel": "2xA100"}, 15)[0], 5.0)
        self.assertEqual(EP.gpu_idle_threshold({"accel": "4xH100"}, 15)[0], 5.0)
        self.assertEqual(EP.gpu_idle_threshold({"accel": "2xL4"}, 15)[0], 8.0)
        self.assertEqual(EP.gpu_idle_threshold({"accel": "2xT4"}, 15)[0], 10.0)

    def test_p2_real_overview_busy_m10_does_not_delay_tight_gpu_idle(self):
        """复审 P2-A：走真实 ephemeral.overview_hosts() 注入 m10（10 分钟均值）到全局快照，
        A100 从 90% 跌至 0% 满 5 分钟即应准时触发 gpu_idle，不得被残留 m10 拖延到第 16 分钟。"""
        cfg, out_dir = _make_project(self.root, gpu_idle_min=15, gpu_idle_util=5.0)

        def _build_with_real_glob(t: float) -> dict:
            ov_hosts, _ = EP.overview_hosts([{"id": "proj-colab", "title": "Colab"}], {}, {}, t)
            ephs = EP.project_hosts(cfg["id"], t, hide_s=cfg["hide_done_hours"] * 3600)
            ehs = list(cfg["hosts"])
            eqs = list(cfg["queues"])
            seen = {h["id"] for h in ehs}
            for rec in ephs:
                rh = rec["host_id"]
                if rh in seen:
                    continue
                seen.add(rh)
                ehs.append({
                    "id": rh, "label": rec.get("label") or rh, "ephemeral": True,
                    "ssh": None, "returned": None, "mounts": [], "checks": [], "shared": [], "worker_home": "",
                })
                eqs.append({
                    "id": f"ephemeral:{rh}", "host": rh, "root": f"ephemeral/{rh}",
                    "jobs": EP.EPHEMERAL_QUEUE, "type": "ephemeral", "discover": False,
                    "reg": True, "reg_live": True, "hide_done_hours": cfg["hide_done_hours"],
                    "read_via": None, "label": "",
                })
            ecfg = dict(cfg, hosts=ehs, queues=eqs)
            probes = {h["id"]: EP.as_probe(h["id"], t) for h in ehs if CP.host_caps(h).link == "push"}
            with mock.patch("labmon.collect.time.time", return_value=t):
                return C.build(ecfg, probes, out_dir, {"ok": True, "since": None}, {"hosts": ov_hosts})

        # t=-60：正常训练 90% 利用率（m10=90）
        EP.push({
            "project": "proj-colab", "host_id": "colab-m10", "instance_id": "inst-m10",
            "label": "Colab A100 M10", "accel": "A100", "cu_rate": 11.8, "started_at": T0 - 600, "phase": "running",
            "gpus": [{"index": 0, "name": "NVIDIA A100", "util": 90.0, "m10": 90.0, "mem_used": 20000, "mem_total": 40960}],
            "jobs": [{"id": "train_m10", "status": "running", "gpus": [0], "start_ts": T0 - 600, "est_min": 60}],
        }, who="alice", who_role="admin", t=T0 - 60)
        _build_with_real_glob(T0 - 60)

        # t=0 到 t=300（满 5 分钟）：瞬时 util 已跌为 0%，但 10 分钟滑窗 m10 仍残留 45%
        for dt, m10_val in ((0, 80.0), (150, 60.0), (300, 45.0)):
            EP.push({
                "project": "proj-colab", "host_id": "colab-m10", "instance_id": "inst-m10",
                "label": "Colab A100 M10", "accel": "A100", "cu_rate": 11.8, "started_at": T0 - 600, "phase": "running",
                "gpus": [{"index": 0, "name": "NVIDIA A100", "util": 0.0, "m10": m10_val, "mem_used": 20000, "mem_total": 40960}],
                "jobs": [{"id": "train_m10", "status": "running", "gpus": [0], "start_ts": T0 - 600, "est_min": 60}],
            }, who="alice", who_role="admin", t=T0 + dt)
            snap = _build_with_real_glob(T0 + dt)
        self.assertTrue(
            any(a["key"].startswith("gpu_idle:colab-m10:") for a in snap["alerts"]),
            f"A100 空转满 5 分钟即使 m10 仍残留也须触发 gpu_idle，实际：{snap['alerts']}",
        )

    def test_p2_host_down_local_requires_verify_old_instance_stopped(self):
        """复审 P2-B：本地盘实例心跳超时 host_down 须先要求核实旧实例停止并尝试拷回，不得直接建议盲目重跑。"""
        cfg, out_dir = _make_project(self.root)
        _push_colab(
            hid="colab-down-loc", label="Colab DownLocal", accel="L4", cu_rate=4.8,
            job_id="j_down_loc", job_status="running",
            artifact_dir="/content/work/runs/j_down_loc", t=T0,
        )
        _build_with_ephemeral(cfg, out_dir, "colab-down-loc", t=T0)
        snap_down = _build_with_ephemeral(cfg, out_dir, "colab-down-loc", t=T0 + 400)
        down_a = next(a for a in snap_down["alerts"] if a["key"].startswith("host_down:colab-down-loc:"))
        self.assertIn("核实旧实例及任务已停", down_a["msg"])
        self.assertIn("确认离线后再在新实例重跑", down_a["msg"])

    def test_p2_staging_gpu_job_with_cpu_job_keeps_staging_exemption(self):
        """复审 P2-1：运行 CPU 任务 + staging GPU 任务时，GPU 任务的准备期豁免不得被误取消。"""
        cfg, out_dir = _make_project(self.root, gpu_idle_min=15, gpu_idle_util=5.0)
        for dt in (0, 300):
            EP.push({
                "project": "proj-colab",
                "host_id": "colab-q-stage",
                "instance_id": "inst-q-stage",
                "label": "Colab A100 QStage",
                "accel": "A100",
                "cu_rate": 11.8,
                "started_at": T0 - 600,
                "phase": "running",
                "gpus": [{"index": 0, "name": "NVIDIA A100", "util": 0.0, "mem_used": 0, "mem_total": 40960}],
                "jobs": [
                    {"id": "cpu_lane", "status": "running", "gpus": [], "phase": "running", "start_ts": T0 - 600, "est_min": 60},
                    {"id": "gpu_staging", "status": "running", "gpus": [0], "phase": "staging", "start_ts": T0 - 600, "est_min": 60},
                ],
            }, who="alice", who_role="admin", t=T0 + dt)
            snap = _build_with_ephemeral(cfg, out_dir, "colab-q-stage", t=T0 + dt)
        self.assertFalse(any(a["key"].startswith("gpu_idle:colab-q-stage:") for a in snap["alerts"]))

    def test_p2_compact_history_preserves_raw_util_active_pulses_for_ephemeral(self):
        """复审 P2-2：历史压实须对临时实例按 raw_util=True 保留原始 util 活跃脉冲，避免被残留 m10 盖掉导致误报 gpu_idle。"""
        rows = [
            # 同一个 60s 桶内先有 util=90 活跃脉冲、后有 util=0，但 m10 仍高达 50
            {"t": T0 + 10, "host": "colab-cmp", "ok": True, "util": [90.0], "busy": [55.0]},
            {"t": T0 + 50, "host": "colab-cmp", "ok": True, "util": [0.0], "busy": [50.0]},
            {"t": T0 + 70, "host": "colab-cmp", "ok": True, "util": [0.0], "busy": [45.0]},
            {"t": T0 + 130, "host": "colab-cmp", "ok": True, "util": [0.0], "busy": [40.0]},
        ]
        slim = C._compact_history_rows(
            rows, T0 + 130, keep_s=3600, step=60, gpu_idle_util=5.0,
            raw_util_hosts=frozenset({"colab-cmp"}),
        )
        kept_ts = {r["t"] for r in slim}
        self.assertIn(T0 + 10, kept_ts, "压实后必须保留临时实例同桶内原始 util=90 的活跃脉冲")

    def test_p2_large_interval_still_triggers_tight_gpu_idle(self):
        """复审 P2-3：当项目 interval=180s 时，A100（收紧窗口 300s）连续空转满门槛后仍须正常触发 gpu_idle。"""
        pdir = self.root / "projects" / "proj-colab"
        out_dir = pdir / "out"
        out_dir.mkdir(parents=True, exist_ok=True)
        cfg_path = pdir / "monitor.toml"
        cfg_path.write_text(
            'id = "proj-colab"\ntitle = "Colab"\ninterval = 180\nhide_done_hours = 24\n\n'
            '[alerts]\ngpu_idle_util = 5.0\ngpu_idle_min = 15\n',
            encoding="utf-8",
        )
        cfg = CF.load(cfg_path)
        for dt in (0, 180, 360):
            _push_colab(
                hid="colab-iv180", label="Colab A100 180s", accel="A100", cu_rate=11.8,
                gpu_util=0.0, job_id="j_iv180", t=T0 + dt,
            )
            snap = _build_with_ephemeral(cfg, out_dir, "colab-iv180", t=T0 + dt)
        self.assertTrue(
            any(a["key"].startswith("gpu_idle:colab-iv180:") for a in snap["alerts"]),
            f"interval=180s 连续空转 6 分钟应触发 gpu_idle，实际：{snap['alerts']}",
        )

    def test_postprocess_exempts_within_hard_cap_and_alerts_after_cap(self):
        """#786：显式 postprocess 收尾阶段在 20 分钟硬上限内豁免 gpu_idle，超过 20 分钟当轮立即恢复 gpu_idle 告警并提示超时。"""
        cfg, out_dir = _make_project(self.root, gpu_idle_min=15, gpu_idle_util=5.0)

        # t=0：先正常训练 GPU 90%
        _push_colab(
            hid="colab-pp", label="Colab A100 PP", accel="A100", cu_rate=11.8,
            gpu_util=90.0, phase="running", job_id="j_pp", t=T0,
        )
        _build_with_ephemeral(cfg, out_dir, "colab-pp", t=T0)

        # t=60 ~ t=1140（收尾持续 18 分钟 < 20 分钟硬上限）：GPU 0% 绝不误报 gpu_idle，且暂停 noprogress
        for dt in (60, 360, 660, 960, 1140):
            _push_colab(
                hid="colab-pp", label="Colab A100 PP", accel="A100", cu_rate=11.8,
                gpu_util=0.0, phase="postprocess", job_id="j_pp", t=T0 + dt,
            )
            snap = _build_with_ephemeral(cfg, out_dir, "colab-pp", t=T0 + dt)
            self.assertFalse(
                any(a["key"].startswith("gpu_idle:colab-pp:") for a in snap["alerts"]),
                f"收尾期第 {(dt - 60) // 60} 分钟不应误报 gpu_idle：{snap['alerts']}",
            )
            self.assertFalse(any(a["key"].startswith("noprogress:") for a in snap["alerts"]))

        # t=1260（收尾满 20 分钟，1260 - 60 = 1200s >= POSTPROCESS_MAX_S）：当轮立即恢复常规 gpu_idle 告警
        _push_colab(
            hid="colab-pp", label="Colab A100 PP", accel="A100", cu_rate=11.8,
            gpu_util=0.0, phase="postprocess", job_id="j_pp", t=T0 + 1260,
        )
        snap_over = _build_with_ephemeral(cfg, out_dir, "colab-pp", t=T0 + 1260)
        gi = [a for a in snap_over["alerts"] if a["key"].startswith("gpu_idle:colab-pp:")]
        self.assertEqual(len(gi), 1, f"收尾超 20 分钟应立刻恢复 gpu_idle 告警：{snap_over['alerts']}")
        self.assertEqual(gi[0]["to"], "both")
        self.assertIn("收尾阶段（postprocess）已持续", gi[0]["msg"])
        self.assertIn("超过 20 分钟上限", gi[0]["msg"])

    def test_postprocess_return_to_running_resets_work_since_and_timer(self):
        """#786：从 postprocess 正常切回 running 时清零收尾计时并重置 work_since，不拿收尾期低利用率历史立刻误报。"""
        cfg, out_dir = _make_project(self.root, gpu_idle_min=15, gpu_idle_util=5.0)
        for dt in (0, 300, 600):
            _push_colab(
                hid="colab-ppr", label="Colab A100 PPR", accel="A100", cu_rate=11.8,
                gpu_util=0.0, phase="postprocess", job_id="j_ppr", t=T0 + dt,
            )
            _build_with_ephemeral(cfg, out_dir, "colab-ppr", t=T0 + dt)

        # t=660 切回 running（第 0 秒 GPU 仍在加载）：不应被收尾期的 0% 历史立刻顶锅
        _push_colab(
            hid="colab-ppr", label="Colab A100 PPR", accel="A100", cu_rate=11.8,
            gpu_util=0.0, phase="running", job_id="j_ppr", t=T0 + 660,
        )
        snap_back = _build_with_ephemeral(cfg, out_dir, "colab-ppr", t=T0 + 660)
        self.assertFalse(any(a["key"].startswith("gpu_idle:colab-ppr:") for a in snap_back["alerts"]))

        # 切回 running 后持续 0% 满 5 分钟（t=960）才正常触发 gpu_idle
        _push_colab(
            hid="colab-ppr", label="Colab A100 PPR", accel="A100", cu_rate=11.8,
            gpu_util=0.0, phase="running", job_id="j_ppr", t=T0 + 960,
        )
        snap_idle = _build_with_ephemeral(cfg, out_dir, "colab-ppr", t=T0 + 960)
        self.assertTrue(any(a["key"].startswith("gpu_idle:colab-ppr:") for a in snap_idle["alerts"]))

    def test_running_phase_high_cpu_and_progress_never_suppresses_gpu_idle(self):
        """#786 红线反例：普通 running 阶段即使 CPU 98% 且 PROGRESS 持续推进，GPU 0% 满门槛照常报 gpu_idle，绝不自动压制。"""
        cfg, out_dir = _make_project(self.root, gpu_idle_min=15, gpu_idle_util=5.0)
        for step, dt in enumerate((0, 150, 300), start=1):
            EP.push({
                "project": "proj-colab",
                "host_id": "colab-cpu-hot",
                "instance_id": "inst-cpu-hot",
                "label": "Colab A100 HotCPU",
                "accel": "A100",
                "cu_rate": 11.8,
                "started_at": T0 - 60,
                "phase": "running",
                "cpu_pct": 98.5,
                "gpus": [{"index": 0, "name": "NVIDIA A100", "util": 0.0, "mem_used": 2048, "mem_total": 40960}],
                "jobs": [{"id": "j_hot", "status": "running", "gpus": [0], "start_ts": T0 - 60, "est_min": 60,
                          "progress": [step * 10, 100]}],
            }, who="alice", who_role="admin", t=T0 + dt)
            snap = _build_with_ephemeral(cfg, out_dir, "colab-cpu-hot", t=T0 + dt)
        self.assertTrue(
            any(a["key"].startswith("gpu_idle:colab-cpu-hot:") for a in snap["alerts"]),
            f"running 阶段高 CPU + PROGRESS 推进不得压制 gpu_idle：{snap['alerts']}",
        )

    def test_phase_gpu_idle_mode_mixed_parallel_jobs(self):
        """#786：多路混排只要存在任意 running 要卡任务就绝不豁免；全非 running 且含 postprocess 走硬上限模式。"""
        self.assertEqual(EP.phase_gpu_idle_mode("running", [{"phase": "postprocess"}, {"phase": "running"}]), "running")
        self.assertEqual(EP.phase_gpu_idle_mode("postprocess", [{"phase": "postprocess"}, {"phase": None}]), "running")
        self.assertEqual(EP.phase_gpu_idle_mode("running", [{"phase": "postprocess"}, {"phase": "staging"}]), "postprocess")
        self.assertEqual(EP.phase_gpu_idle_mode("postprocess", []), "postprocess")
        self.assertEqual(EP.phase_gpu_idle_mode("staging", []), "prep")

    def test_postprocess_timer_per_job_not_reset_when_peer_job_ends_or_changes(self):
        """#786 审查回归（P2）：多路并行时任务 A 从 t=0 持续 postprocess，任务 B 处于 staging 并在第 19 分钟结束/换 C，
        不得重置 A 的收尾计时；第 20 分钟必须准时解除豁免恢复 gpu_idle 告警。"""
        cfg, out_dir = _make_project(self.root, gpu_idle_min=15, gpu_idle_util=5.0)
        hcfg = {
            "id": "colab-pp-par", "label": "Colab A100 Par", "ephemeral": True,
            "ssh": None, "returned": None, "mounts": [], "checks": [], "shared": [], "worker_home": "",
        }
        qcfg = {
            "id": "ephemeral:colab-pp-par", "host": "colab-pp-par", "root": "ephemeral/colab-pp-par",
            "jobs": EP.EPHEMERAL_QUEUE, "type": "ephemeral", "discover": False,
            "reg": True, "reg_live": True, "hide_done_hours": cfg["hide_done_hours"],
            "read_via": None, "label": "",
        }
        ecfg = dict(cfg, hosts=[*cfg["hosts"], hcfg], queues=[*cfg["queues"], qcfg])

        def _run_at(dt: int, jobs_list: list[dict]) -> dict:
            t = T0 + dt
            probe = {
                "t": t,
                "gpu": [{"index": 0, "name": "NVIDIA A100", "util": 0.0, "mem_used": 100, "mem_total": 40960}],
                "gpu_procs": [], "cgroup": {}, "mounts": {}, "checks": [],
                "ephemeral": True, "online": True, "instance_id": "inst-pp-par",
                "accel": "A100", "cu_rate": 11.8, "started_at": T0 - 60, "phase": "running",
                "queues": {
                    "ephemeral:colab-pp-par": {
                        "online": True, "instance_id": "inst-pp-par", "phase": "running",
                        "jobs": jobs_list,
                    }
                },
            }
            with mock.patch("labmon.collect.time.time", return_value=t):
                return C.build(ecfg, {"colab-pp-par": (probe, None)}, out_dir, {"ok": True, "since": None}, {"hosts": []})

        job_a = {"id": "job_a", "status": "running", "gpus": [0], "start_ts": T0 - 60, "est_min": 60, "phase": "postprocess"}
        job_b = {"id": "job_b", "status": "running", "gpus": [0], "start_ts": T0 - 30, "est_min": 60, "phase": "staging"}
        job_c = {"id": "job_c", "status": "running", "gpus": [0], "start_ts": T0 + 1140, "est_min": 60, "phase": "staging"}

        # t=0..960：A=postprocess 与 B=staging 并行，未满 20 分钟豁免
        for dt in (0, 300, 600, 960):
            s = _run_at(dt, [job_a, job_b])
            self.assertFalse(any(a["key"].startswith("gpu_idle:colab-pp-par:") for a in s["alerts"]))

        # t=1140（第 19 分钟）：B 结束、换 C=staging（或仅剩 A），仍未满 20 分钟，且绝不重置 A 的起点
        s19 = _run_at(1140, [job_a, job_c])
        self.assertFalse(any(a["key"].startswith("gpu_idle:colab-pp-par:") for a in s19["alerts"]))

        # t=1200（第 20 分钟）：A 已累计 postprocess 满 20 分钟，当轮立刻解除豁免报 gpu_idle
        s20 = _run_at(1200, [job_a])
        gi = [a for a in s20["alerts"] if a["key"].startswith("gpu_idle:colab-pp-par:")]
        self.assertEqual(len(gi), 1, f"B 结束不应重置 A 的 20 分钟硬上限：{s20['alerts']}")
        self.assertIn("超过 20 分钟上限", gi[0]["msg"])

    # ---------------- #848：临时实例 gpu_idle 告警附带 CPU 与显存摘要 ----------------

    def test_gpu_idle_res_summary_hang_vs_postprocess_via_real_upstream(self):
        """#848 真实上游集成：区分「CPU 0% + 显存占满」挂死与「CPU 活跃 + 显存已释放」收尾，且不改阈值与去重键。"""
        cfg, out_dir = _make_project(self.root, gpu_idle_min=15, gpu_idle_util=5.0)
        # 1) 挂死场景：CPU 0%，单卡 24 GiB 已用 18.0 GiB（18432 MiB / 24576 MiB）
        hang_gpus = [{"index": 0, "name": "NVIDIA L4", "util": 0.0, "mem_used": 18432.0, "mem_total": 24576.0}]
        # 2) 收尾场景：CPU 85%，单卡 40 GiB 已用 200 MiB（<0.5 GiB 且 <3%，视为显存已释放）
        wrap_gpus = [{"index": 0, "name": "NVIDIA A100", "util": 0.0, "mem_used": 200.0, "mem_total": 40960.0}]
        for dt in (0, 300, 480):
            _push_colab(hid="colab-hang", label="Colab Hang", accel="L4", cu_rate=4.8,
                        gpus=hang_gpus, cpu_pct=0.0, job_id="job_hang", t=T0 + dt)
            _push_colab(hid="colab-wrap", label="Colab Wrap", accel="A100", cu_rate=11.8,
                        gpus=wrap_gpus, cpu_pct=85.4, job_id="job_wrap", t=T0 + dt)
            snap = _build_with_ephemeral(cfg, out_dir, "colab-hang", t=T0 + dt)
        hang_a = [a for a in snap["alerts"] if a["key"].startswith("gpu_idle:colab-hang:")]
        wrap_a = [a for a in snap["alerts"] if a["key"].startswith("gpu_idle:colab-wrap:")]
        self.assertEqual(len(hang_a), 1, f"L4 空转 8 分钟应触发 gpu_idle：{snap['alerts']}")
        self.assertEqual(len(wrap_a), 1, f"A100 空转 8 分钟应触发 gpu_idle：{snap['alerts']}")
        # 挂死摘要：agent_msg 与 page_msg 均带 CPU 0%、显存 18.0/24 GiB
        self.assertIn("，CPU 0%、显存 18.0/24 GiB", hang_a[0]["msg"])
        self.assertIn("，CPU 0%、显存 18.0/24 GiB", hang_a[0]["page"])
        # 正常收尾摘要：CPU 85%、显存已释放
        self.assertIn("，CPU 85%、显存已释放", wrap_a[0]["msg"])
        self.assertIn("，CPU 85%、显存已释放", wrap_a[0]["page"])
        for a in (hang_a[0], wrap_a[0]):
            self.assertNotIn("None", a["msg"])
            self.assertNotIn("NaN", a["msg"])
            self.assertNotIn("None", a["page"])
            self.assertNotIn("NaN", a["page"])

    def test_gpu_idle_res_summary_multi_gpu_and_missing_fields(self):
        """#848 真实上游集成：多卡单卡占满不被平均稀释为已释放、多卡全释放合并展示，缺 cpu_pct 或缺有效显存优雅省略。"""
        cfg, out_dir = _make_project(self.root, gpu_idle_min=15, gpu_idle_util=5.0)
        # 多卡部分占满（卡 0 占 38 GiB，卡 1 占 0 GiB，总 38/80 GiB）：绝不可误判为「显存已释放」
        mgpu_busy = [
            {"index": 0, "name": "NVIDIA A100", "util": 0.0, "mem_used": 38912.0, "mem_total": 40960.0},
            {"index": 1, "name": "NVIDIA A100", "util": 0.0, "mem_used": 0.0, "mem_total": 40960.0},
        ]
        # 多卡均已释放（均 <0.5 GiB）
        mgpu_free = [
            {"index": 0, "name": "NVIDIA A100", "util": 0.0, "mem_used": 128.0, "mem_total": 40960.0},
            {"index": 1, "name": "NVIDIA A100", "util": 0.0, "mem_used": 256.0, "mem_total": 40960.0},
        ]
        # 无有效总显存（mem_total=0）
        gpu_notot = [{"index": 0, "name": "NVIDIA A100", "util": 0.0, "mem_used": 0.0, "mem_total": 0.0}]
        for dt in (0, 300):
            # 1) 多卡部分占满 + 有 CPU
            _push_colab(hid="colab-mgpu-busy", label="Colab 2xBusy", accel="2xA100", cu_rate=23.6,
                        gpus=mgpu_busy, cpu_pct=12.0, job_id="j1", t=T0 + dt)
            # 2) 多卡均释放 + 缺 cpu_pct
            _push_colab(hid="colab-mgpu-free", label="Colab 2xFree", accel="2xA100", cu_rate=23.6,
                        gpus=mgpu_free, cpu_pct=None, job_id="j2", t=T0 + dt)
            # 3) 仅 CPU、显存 mem_total=0
            _push_colab(hid="colab-only-cpu", label="Colab OnlyCPU", accel="A100", cu_rate=11.8,
                        gpus=gpu_notot, cpu_pct=64.0, job_id="j3", t=T0 + dt)
            # 4) cpu_pct 与有效显存全缺
            _push_colab(hid="colab-no-res", label="Colab NoRes", accel="A100", cu_rate=11.8,
                        gpus=gpu_notot, cpu_pct=None, job_id="j4", t=T0 + dt)
            snap = _build_with_ephemeral(cfg, out_dir, "colab-mgpu-busy", t=T0 + dt)

        def _one(hid: str) -> dict:
            xs = [a for a in snap["alerts"] if a["key"].startswith(f"gpu_idle:{hid}:")]
            self.assertEqual(len(xs), 1, f"{hid} 应触发 1 条 gpu_idle：{snap['alerts']}")
            return xs[0]

        a_busy = _one("colab-mgpu-busy")
        self.assertIn("CPU 12%、显存 38.0/80 GiB", a_busy["msg"])
        self.assertIn("CPU 12%、显存 38.0/80 GiB", a_busy["page"])
        self.assertNotIn("显存已释放", a_busy["msg"])

        a_free = _one("colab-mgpu-free")
        self.assertIn("，显存已释放", a_free["msg"])
        self.assertIn("，显存已释放（", a_free["page"])
        self.assertNotIn("CPU", a_free["msg"])
        self.assertNotIn("CPU", a_free["page"])

        a_cpu = _one("colab-only-cpu")
        self.assertIn("，CPU 64%", a_cpu["msg"])
        self.assertIn("，CPU 64%（", a_cpu["page"])
        self.assertNotIn("显存", a_cpu["msg"])
        self.assertNotIn("显存", a_cpu["page"])

        a_none = _one("colab-no-res")
        self.assertNotIn("CPU", a_none["msg"])
        self.assertNotIn("显存", a_none["msg"])
        self.assertNotIn("None", a_none["msg"])
        self.assertNotIn("NaN", a_none["page"])
        self.assertIn("低于 5%（剩 1 个任务", a_none["page"])

    def test_gpu_idle_res_summary_edge_nan_bool_and_small_vram(self):
        """#848 单元测试：NaN/inf/bool 等脏值静默跳过，小显存与 3% 边界格式准确。"""
        self.assertEqual(C._gpu_idle_res_summary({"cpu_pct": float("nan"), "gpus": []}), "")
        self.assertEqual(C._gpu_idle_res_summary({"cpu_pct": True, "gpus": [{"mem_used": float("inf"), "mem_total": 8192}]}), "")
        self.assertEqual(C._gpu_idle_res_summary({"cpu_pct": 120.0, "gpus": [{"mem_used": 4096, "mem_total": 8192}]}), "CPU 100%、显存 4.0/8 GiB")
        # 40 GiB 卡用 1024 MiB（2.5% < 3%）视为已释放
        self.assertEqual(C._gpu_idle_res_summary({"gpus": [{"mem_used": 1024, "mem_total": 40960}]}), "显存已释放")


if __name__ == "__main__":
    unittest.main()

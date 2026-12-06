"""Issue #695：临时实例每路任务的用量归属。

Colab 容器里 CPU、内存只读得到整台，显存只读得到整卡。batch --par N 几路同时跑时，每路的 use 曾直接填整台、整卡的值：
主机页 CPU、内存条按路叠成 N 份，终态用量行的 ram_peak / vram_peak 也按 N 路合计进了按任务的历史（经 _hist_pick 转送给各 worker 估资源）。
现在按运行区间判：独自在跑的照旧归这一路；和别的路重叠的那几项写进 use.whole（页面写整台、整卡），不进按任务的历史。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from labmon import api as API  # noqa: E402
from labmon import collect as C  # noqa: E402
from labmon import deploy as DP  # noqa: E402
from labmon import ephemeral as EP  # noqa: E402
from labmon import overview as O  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon import store as DB  # noqa: E402
from labmon import users as U  # noqa: E402

T0 = 1_800_000_000.0
HID = "colab-par"


def _rows() -> dict[str, dict]:
    return {r["n"]: r for _, r in DB.query_usage(hosts=[HID])}


class LaneUseTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        hosts = Path(self.tmp.name) / "hosts.toml"
        hosts.write_text("")
        env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(Path(self.tmp.name) / "state"), "LABMON_HOSTS": str(hosts),
            "LABMON_NO_NOTIFY": "1", "LABMON_NO_KEYCHAIN": "1", "LABMON_LAN": "off",
        })
        env.start()
        self.addCleanup(env.stop)
        p = mock.patch.dict(DP.RUNNING, {"started": 0})
        p.start()
        self.addCleanup(p.stop)
        PJ.put_config("proj-a", 'id = "proj-a"\ntitle = "项目 A"\n', {}, None, owner="boss")

    def _push(self, t, jobs, *, par=2, closing=False, gpus=None):
        body = {
            "host_id": HID, "label": "Colab T4", "instance_id": "inst-par", "project": "proj-a", "client_t": t,
            "closing": closing, "merge_jobs": True, "par": par, "accel": "T4",
            "gpus": gpus or [{"index": 0, "name": "Tesla T4", "mem_used": 337.0, "mem_total": 15360.0, "util": 0.0}],
            "cpu_pct": 0.5, "cpu_count": 2, "mem": {"used_gb": 3.0, "limit_gb": 12.7},
            "jobs": jobs,
        }
        return EP.push(body, who="boss", t=t)

    def _host(self, t):
        return next(h for h in EP.overview_hosts([{"id": "proj-a"}], {}, {}, t)[0] if h["id"] == HID)

    def test_lane_overlap_intervals_and_cards(self):
        jobs = [
            {"id": "a", "status": "done", "gpus": [0], "start_ts": 0.0, "end_ts": 100.0},
            {"id": "b", "status": "running", "gpus": [1], "start_ts": 50.0},
            {"id": "c", "status": "done", "gpus": [0], "start_ts": 100.0, "end_ts": 140.0},   # 接在 a 后面（顺序复用），不算重叠
            {"id": "d", "status": "queued", "gpus": [0]},
            {"id": "e", "status": "failed", "gpus": [0], "start_ts": 136.0, "end_ts": 160.0},  # 和 c 只叠了 4 秒（< 一个采样周期）
        ]
        ov = EP.lane_overlap(jobs, 200.0)
        self.assertEqual(ov["a"], (["b"], []))
        self.assertEqual(ov["b"], (["a", "c", "e"], []), "b 在 1 号卡，与 0 号卡上的几路只同机")
        self.assertEqual(ov["c"], (["b"], []))
        self.assertNotIn("d", ov, "排队的没开跑，不参与")
        self.assertEqual(ov["e"], (["b"], []))
        ov2 = EP.lane_overlap([dict(j, gpus=[0]) for j in jobs], 200.0)
        self.assertEqual(ov2["a"], (["b"], ["b"]))

    def test_par_lanes_split_live_use_and_keep_shared_peaks_out_of_history(self):
        # 两路同时在 0 号卡上跑（I/O 型：整卡 337 MiB、利用率接近 0）
        self._push(T0, [
            {"id": "a", "status": "running", "gpus": [0], "start_ts": T0 - 600, "util_mean": 0.2, "vram_peak": 337.0, "ram_peak": 3.1},
            {"id": "b", "status": "running", "gpus": [0], "start_ts": T0 - 590, "util_mean": 0.2, "vram_peak": 337.0, "ram_peak": 3.1},
        ])
        h = self._host(T0 + 1)
        run = {j["name"]: j for j in h["status"]["running"]}
        info = h["status"]["info"]
        for jid, other in (("a", "b"), ("b", "a")):
            u = run[jid]["use"]
            self.assertIsNone(u["cores"], "两路同时在跑：整台 CPU 分不开各路，不挂在某一路上")
            self.assertIsNone(u["ram"])
            self.assertIsNone(u["ram_peak"])
            self.assertIsNone(u["vram"], "同一张卡上两路：整卡显存分不开")
            self.assertIsNone(u["vram_peak"])
            self.assertIsNone(u["nproc"], "看不到进程数，不编 1")
            self.assertEqual(u["with_host"], [other])
            self.assertEqual(u["with_gpu"], [other])
            self.assertEqual(u["whole"], {"cores": info["cpu_used"], "ram": 3.0, "ram_peak": 3.1, "vram": 337.0, "vram_peak": 337.0})
            self.assertEqual(u["util_mean"], 0.2)
        # labmon status：分不开的核数写「整台 CPU」
        with mock.patch.object(C.time, "time", return_value=T0 + 1):
            C.collect(PJ.load_cfg("proj-a"), use_ssh=False, write_html=False)
            out = API.status("proj-a", glob={"hosts": [h]}, now=T0 + 1)["out"]
        self.assertIn("整台 CPU 0.0 核", out)
        # 不重复计算：各路能归属的核数、内存合计不超过整台
        self.assertLessEqual(sum(j["use"]["cores"] or 0 for j in run.values()), info["cpu_used"])
        self.assertLessEqual(sum(j["use"]["ram"] or 0 for j in run.values()), info["mem"]["used"])

        # a 先跑完；b 还在跑，此刻独自在跑 → 此刻的核数、内存、显存归 b，峰值仍是重叠期间的整台/整卡
        self._push(T0 + 60, [
            {"id": "a", "status": "done", "gpus": [0], "start_ts": T0 - 600, "end_ts": T0 + 50, "rc": 0, "util_mean": 0.2, "vram_peak": 337.0, "ram_peak": 3.1},
            {"id": "b", "status": "running", "gpus": [0], "start_ts": T0 - 590, "util_mean": 0.2, "vram_peak": 337.0, "ram_peak": 3.1},
        ])
        h = self._host(T0 + 61)
        ub = h["status"]["running"][0]["use"]
        self.assertEqual(ub["cores"], h["status"]["info"]["cpu_used"])
        self.assertEqual(ub["ram"], 3.0)
        self.assertEqual(ub["vram"], 337.0)
        self.assertIsNone(ub["ram_peak"])
        self.assertIsNone(ub["vram_peak"])
        self.assertEqual(ub["whole"], {"ram_peak": 3.1, "vram_peak": 337.0})
        self.assertEqual(ub["with_host"], ["a"])
        done = {r["name"]: r for r in h["done"]}
        self.assertEqual((done["a"]["with_host"], done["a"]["with_gpu"]), (["b"], ["b"]), "最近跑完的行写出同卡、同机")

        # b 跑完后，c 独自在同一实例上跑完（顺序接上）
        self._push(T0 + 120, [
            {"id": "a", "status": "done", "gpus": [0], "start_ts": T0 - 600, "end_ts": T0 + 50, "rc": 0},
            {"id": "b", "status": "done", "gpus": [0], "start_ts": T0 - 590, "end_ts": T0 + 110, "rc": 0, "util_mean": 0.2, "vram_peak": 337.0, "ram_peak": 3.1},
            {"id": "c", "status": "running", "gpus": [0], "start_ts": T0 + 110, "util_mean": 40.0, "vram_peak": 4096.0, "ram_peak": 5.5},
        ], par=1)
        uc = self._host(T0 + 121)["status"]["running"][0]["use"]
        self.assertEqual((uc["ram_peak"], uc["vram_peak"], uc["with_host"], uc["with_gpu"]), (5.5, 4096.0, [], []))
        self.assertNotIn("whole", uc, "独自在跑的一路照旧全归它")
        self._push(T0 + 200, [
            {"id": "c", "status": "done", "gpus": [0], "start_ts": T0 + 110, "end_ts": T0 + 200, "rc": 0, "util_mean": 40.0, "vram_peak": 4096.0, "ram_peak": 5.5},
        ], par=1, closing=True)

        rows = _rows()
        for jid in ("a", "b"):
            self.assertNotIn("ram_peak", rows[jid], f"{jid} 和别的路同时跑过：整台内存峰值不进按任务的历史")
            self.assertNotIn("vram_peak", rows[jid], f"{jid} 和别的路同卡过：整卡显存峰值不进按任务的历史")
            self.assertEqual(rows[jid]["u"], 0.2, "整卡利用率照记（与 worker 同卡任务同一口径）")
        self.assertEqual((rows["c"]["ram_peak"], rows["c"]["vram_peak"]), (5.5, 4096.0))

        # 真实上游：转送给独立机的同类历史（_hist_pick → hist_shared.json → worker 估资源）只带 c 的峰值
        picked = {r["n"]: r for _, r in O._hist_pick("srv-other", {"proj-a"}, T0 + 300)}
        self.assertEqual(picked["c"]["ram_peak"], 5.5)
        for jid in ("a", "b"):
            if jid in picked:
                self.assertIsNone(picked[jid].get("ram_peak"))
                self.assertIsNone(picked[jid].get("vram_peak"))

    def test_rerun_same_id_keeps_overlap_that_already_happened(self):
        """审查补的（#695）：a、b 在 0 号卡上同时跑过，a 跑完后同名改到 1 号卡重跑，b 还在 0 号卡上：
        a 的旧区间被新一轮盖掉，b 已经和旧 a 同卡过的事不能丢，b 的整卡峰值照样不进按任务的历史。"""
        gpus = [{"index": 0, "name": "L4", "mem_used": 2048.0, "mem_total": 23034.0, "util": 50.0},
                {"index": 1, "name": "L4", "mem_used": 1024.0, "mem_total": 23034.0, "util": 20.0}]
        self._push(T0, [
            {"id": "a", "status": "running", "gpus": [0], "start_ts": T0 - 600, "vram_peak": 2100.0, "ram_peak": 4.0},
            {"id": "b", "status": "running", "gpus": [0], "start_ts": T0 - 600, "vram_peak": 2100.0, "ram_peak": 4.0},
        ], gpus=gpus)
        self._push(T0 + 60, [
            {"id": "a", "status": "done", "gpus": [0], "start_ts": T0 - 600, "end_ts": T0 + 50, "rc": 0, "vram_peak": 2100.0, "ram_peak": 4.0},
            {"id": "b", "status": "running", "gpus": [0], "start_ts": T0 - 600, "vram_peak": 2100.0, "ram_peak": 4.0},
        ], gpus=gpus)
        self._push(T0 + 120, [
            {"id": "a", "status": "running", "gpus": [1], "start_ts": T0 + 100, "vram_peak": 1024.0, "ram_peak": 4.0},
            {"id": "b", "status": "running", "gpus": [0], "start_ts": T0 - 600, "vram_peak": 2100.0, "ram_peak": 4.0},
        ], gpus=gpus)
        ub = next(j for j in self._host(T0 + 121)["status"]["running"] if j["name"] == "b")["use"]
        self.assertEqual((ub["with_host"], ub["with_gpu"]), (["a"], ["a"]), "旧一轮 a 和 b 同卡过，重跑后照样记着")
        self.assertIsNone(ub["vram_peak"])
        self.assertEqual(ub["vram"], 2048.0, "此刻 0 号卡上只有 b：此刻的显存归 b")
        self.assertIsNone(ub["cores"], "此刻新一轮 a 还在同机跑")
        self._push(T0 + 200, [
            {"id": "a", "status": "done", "gpus": [1], "start_ts": T0 + 100, "end_ts": T0 + 190, "rc": 0, "vram_peak": 1024.0, "ram_peak": 4.0},
            {"id": "b", "status": "done", "gpus": [0], "start_ts": T0 - 600, "end_ts": T0 + 195, "rc": 0, "vram_peak": 2100.0, "ram_peak": 4.0},
        ], gpus=gpus, closing=True)
        rows = {(r["n"], r["s"]): r for _, r in DB.query_usage(hosts=[HID])}
        rb = rows[("b", round(T0 - 600))]
        self.assertNotIn("vram_peak", rb)
        self.assertNotIn("ram_peak", rb)
        ra2 = rows[("a", round(T0 + 100))]
        self.assertEqual(ra2.get("vram_peak"), 1024.0, "新一轮 a 在 1 号卡上独占，显存峰值归它")
        self.assertNotIn("ram_peak", ra2, "新一轮 a 和 b 同机跑过")

    def test_overlap_only_counts_what_was_observed(self):
        """审查补的（#695）：重叠只认看到过的那段，不把在跑的区间延到下一跳或超时结转的时刻。
        T 时 a、b 都在跑、b 从 T−2 开始；T+30 报 a 已在 T+3 结束：实际只重叠 5 秒，两路都不算同时跑过。"""
        self._push(T0, [
            {"id": "a", "status": "running", "gpus": [0], "start_ts": T0 - 600, "vram_peak": 2100.0, "ram_peak": 4.0},
            {"id": "b", "status": "running", "gpus": [0], "start_ts": T0 - 2, "vram_peak": 2100.0, "ram_peak": 4.0},
        ])
        self._push(T0 + 30, [
            {"id": "a", "status": "done", "gpus": [0], "start_ts": T0 - 600, "end_ts": T0 + 3, "rc": 0, "vram_peak": 2100.0, "ram_peak": 4.0},
            {"id": "b", "status": "running", "gpus": [0], "start_ts": T0 - 2, "vram_peak": 2100.0, "ram_peak": 4.0},
        ])
        ub = self._host(T0 + 31)["status"]["running"][0]["use"]
        self.assertEqual((ub["with_host"], ub["with_gpu"], ub["ram_peak"], ub["vram_peak"]), ([], [], 4.0, 2100.0))
        self.assertEqual(_rows()["a"].get("ram_peak"), 4.0)
        self.assertEqual(_rows()["a"].get("vram_peak"), 2100.0)

    def test_timeout_settle_does_not_stretch_overlap(self):
        """超时结转把两路的 end_ts 都写成结转时刻：重叠只算到最后一跳，b 最后一跳前 2 秒才开跑的不算同时跑过。"""
        self._push(T0, [
            {"id": "a", "status": "running", "gpus": [0], "start_ts": T0 - 600, "vram_peak": 2100.0, "ram_peak": 4.0},
            {"id": "b", "status": "running", "gpus": [0], "start_ts": T0 - 2, "vram_peak": 2100.0, "ram_peak": 4.0},
        ])
        EP.tick(T0 + 1000)
        rows = _rows()
        self.assertEqual((rows["a"].get("ram_peak"), rows["a"].get("vram_peak")), (4.0, 2100.0))
        self.assertEqual((rows["b"].get("ram_peak"), rows["b"].get("vram_peak")), (4.0, 2100.0))

    def test_lanes_on_different_cards_keep_own_vram(self):
        gpus = [{"index": 0, "name": "L4", "mem_used": 2048.0, "mem_total": 23034.0, "util": 50.0},
                {"index": 1, "name": "L4", "mem_used": 4096.0, "mem_total": 23034.0, "util": 70.0}]
        self._push(T0, [
            {"id": "a", "status": "running", "gpus": [0], "start_ts": T0 - 300, "vram_peak": 2100.0, "ram_peak": 4.0},
            {"id": "b", "status": "running", "gpus": [1], "start_ts": T0 - 300, "vram_peak": 4200.0, "ram_peak": 4.0},
        ], gpus=gpus)
        h = self._host(T0 + 1)
        run = {j["name"]: j["use"] for j in h["status"]["running"]}
        self.assertEqual((run["a"]["vram"], run["a"]["vram_peak"]), (2048.0, 2100.0), "卡上只有这一路：显存归它")
        self.assertEqual((run["b"]["vram"], run["b"]["vram_peak"]), (4096.0, 4200.0))
        self.assertIsNone(run["a"]["cores"])
        self.assertEqual(run["a"]["with_gpu"], [])
        self.assertEqual(run["a"]["with_host"], ["b"])

    def test_anon_view_keeps_whole_numbers(self):
        j = {"kind": "ephemeral", "project": "proj-a", "name": "a", "gpus": [], "use": {"cores": None, "whole": {"cores": 1.2}, "with_host": ["b"]}}
        self.assertEqual(U._anon_job(j)["use"]["whole"], {"cores": 1.2})


if __name__ == "__main__":
    unittest.main()

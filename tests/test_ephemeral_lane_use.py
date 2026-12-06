"""#740（C5）：收薄后的推模式临时实例单任务资源用量与峰值直记回归测试（已拆除旧 batch --par 多路重叠拆分）。"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

from labmon import deploy as DP  # noqa: E402
from labmon import ephemeral as EP  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon import store as DB  # noqa: E402

T0 = 1_800_000_000.0
HID = "colab-single"


def _rows() -> dict[str, dict]:
    return {r["n"]: r for _, r in DB.query_usage(hosts=[HID])}


class SingleJobUseTest(unittest.TestCase):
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

    def _push(self, t, jobs, *, closing=False, gpus=None):
        body = {
            "host_id": HID, "label": "Colab T4", "instance_id": "inst-single", "project": "proj-a", "client_t": t,
            "closing": closing, "accel": "T4",
            "gpus": gpus or [{"index": 0, "name": "Tesla T4", "mem_used": 4096.0, "mem_total": 15360.0, "util": 72.0}],
            "cpu_pct": 25.0, "cpu_count": 4, "mem": {"used_gb": 5.5, "limit_gb": 12.7},
            "jobs": jobs,
        }
        return EP.push(body, who="boss", t=t)

    def _host(self, t):
        return next(h for h in EP.overview_hosts([{"id": "proj-a"}], {}, {}, t)[0] if h["id"] == HID)

    def test_single_job_live_use_and_terminal_usage_peaks(self):
        self._push(T0, [
            {"id": "solo", "status": "running", "gpus": [0], "start_ts": T0 - 300, "util_mean": 72.0, "vram_peak": 5120.0, "ram_peak": 6.2},
        ])
        h = self._host(T0 + 1)
        run = h["status"]["running"][0]
        u = run["use"]
        self.assertEqual(u["cores"], 1.0)
        self.assertEqual(u["ram"], 5.5)
        self.assertEqual(u["ram_peak"], 6.2)
        self.assertEqual(u["vram"], 4096.0)
        self.assertEqual(u["vram_peak"], 5120.0)
        self.assertEqual(u["util_mean"], 72.0)
        self.assertIsNone(u["nproc"])
        self.assertNotIn("whole", u)

        # 终态直记 SQLite usage 峰值
        self._push(T0 + 60, [
            {"id": "solo", "status": "done", "gpus": [0], "start_ts": T0 - 300, "end_ts": T0 + 60, "rc": 0,
             "util_mean": 75.0, "vram_peak": 5120.0, "ram_peak": 6.2},
        ], closing=True)
        r = _rows()["solo"]
        self.assertEqual(r["vram_peak"], 5120.0)
        self.assertEqual(r["ram_peak"], 6.2)

    def test_cpu_only_single_job_zero_vram(self):
        self._push(T0, [
            {"id": "cpu_only", "status": "running", "gpus": [], "start_ts": T0 - 60, "ram_peak": 3.4},
        ])
        h = self._host(T0 + 1)
        u = h["status"]["running"][0]["use"]
        self.assertEqual(u["vram"], 0.0)
        self.assertEqual(u["vram_peak"], 0.0)
        self.assertEqual(u["ram_peak"], 5.5)


if __name__ == "__main__":
    unittest.main()

"""state.append_rows 与 collect.build() history.jsonl 增量追加及定期裁剪测试（#512）。"""
from __future__ import annotations

import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from fixtures import NO_HOSTS  # noqa: E402
from labmon import collect as C  # noqa: E402
from labmon import config as CF  # noqa: E402
from labmon import state as ST  # noqa: E402


def _make_probe(util: float, mem_used: float = 1024, cpu_ns: int = 1_000_000_000, ram: int = 512 * 1024 * 1024, t: float = 0.0) -> dict:
    return {
        "t": t,
        "gpu": [{"index": 0, "name": "GPU-0", "util": util, "mem_used": mem_used, "mem_total": 24576}],
        "gpu_procs": [],
        "cgroup": {"cpu_usage_ns": cpu_ns, "cpu_quota": 4.0, "mem_rss": ram},
        "loadavg": [0.5, 0.4, 0.3],
        "mounts": {},
        "checks": [],
        "queues": {},
    }


class AppendRowsTest(unittest.TestCase):
    def test_empty_rows_does_not_create_file(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "sub" / "history.jsonl"
            ST.append_rows(p, [], keep=3600, t=1000.0, slack=600)
            self.assertFalse(p.exists())
            self.assertFalse(p.parent.exists())

    def test_batch_append_keeps_inode_within_slack_and_handles_utf8(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "history.jsonl"
            t0 = 1700000000.0
            ST.append_rows(
                p,
                [
                    {"t": t0, "host": "h1", "note": "中文采样-甲"},
                    {"t": t0 + 10, "host": "h2", "note": "中文采样-乙"},
                ],
                keep=3600,
                t=t0 + 10,
                slack=600,
            )
            ino1 = p.stat().st_ino
            sz1 = p.stat().st_size

            # 未超过 keep + slack（t0 >= t - keep - slack），仅尾部追加，不替换 inode
            ST.append_rows(
                p,
                [{"t": t0 + 3000, "host": "h1", "note": "中文采样-丙"}],
                keep=3600,
                t=t0 + 3000,
                slack=600,
            )
            st2 = p.stat()
            self.assertEqual(st2.st_ino, ino1)
            self.assertGreater(st2.st_size, sz1)

            # append_row 委托 append_rows，行为一致且不换 inode
            ST.append_row(p, {"t": t0 + 4200, "host": "h2", "note": "中文采样-丁"}, keep=3600, t=t0 + 4200, slack=600)
            st3 = p.stat()
            self.assertEqual(st3.st_ino, ino1)
            self.assertGreater(st3.st_size, st2.st_size)

            rows = ST.load_rows(p)
            self.assertEqual(len(rows), 4)
            self.assertEqual([r["note"] for r in rows], ["中文采样-甲", "中文采样-乙", "中文采样-丙", "中文采样-丁"])

    def test_prune_triggered_past_keep_plus_slack(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "history.jsonl"
            t0 = 1700000000.0
            # 首行 t0，中间一条在保留窗口内，最新一条触发 t0 < t - keep - slack
            ST.append_rows(
                p,
                [
                    {"t": t0, "host": "h1", "tag": "old"},
                    {"t": t0 + 3500, "host": "h1", "tag": "mid"},
                ],
                keep=3600,
                t=t0 + 3500,
                slack=600,
            )
            # t = t0 + 4201 时 t - keep - slack = t0 + 1 > t0，触发裁剪；保留 >= t - keep = t0 + 601 的行
            ST.append_rows(
                p,
                [{"t": t0 + 4201, "host": "h1", "tag": "new"}],
                keep=3600,
                t=t0 + 4201,
                slack=600,
            )
            rows = ST.load_rows(p)
            self.assertEqual([r["tag"] for r in rows], ["mid", "new"])

    def test_prune_supports_hourly_h_key_and_keep_none(self):
        with tempfile.TemporaryDirectory() as td:
            p_h = Path(td) / "hours.jsonl"
            ST.append_rows(p_h, [{"h": 1000, "v": 1}, {"h": 4500, "v": 2}], keep=3600, t=4500, slack=600)
            ST.append_rows(p_h, [{"h": 5201, "v": 3}], keep=3600, t=5201, slack=600)
            self.assertEqual([r["v"] for r in ST.load_rows(p_h)], [2, 3])

            p_none = Path(td) / "noprune.jsonl"
            ST.append_rows(p_none, [{"t": 1, "v": "a"}], keep=None, t=999999, slack=0)
            ino = p_none.stat().st_ino
            ST.append_rows(p_none, [{"t": 999999, "v": "b"}], keep=None, t=999999, slack=0)
            self.assertEqual(p_none.stat().st_ino, ino)
            self.assertEqual([r["v"] for r in ST.load_rows(p_none)], ["a", "b"])

    def test_concurrent_append_rows_no_lost_writes(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "concurrent.jsonl"

            def worker(idx: int):
                for batch in range(10):
                    ST.append_rows(
                        p,
                        [{"t": 1000 + idx * 10 + batch, "w": idx, "b": batch, "k": k} for k in range(3)],
                        keep=5000,
                        t=1000 + idx * 10 + batch,
                        slack=0,
                    )

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
            for th in threads:
                th.start()
            for th in threads:
                th.join()
            self.assertEqual(len(ST.load_rows(p)), 6 * 10 * 3)


class CollectHistoryAppendIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.env = mock.patch.dict(
            os.environ,
            {
                "LABMON_STATE": str(self.d / "state"),
                "LABMON_HOSTS": NO_HOSTS,
                "LABMON_NO_NOTIFY": "1",
                "LABMON_NO_KEYCHAIN": "1",
                "LABMON_LAN": "off",
            },
        )
        self.env.start()

    def tearDown(self):
        self.env.stop()
        self.tmp.cleanup()

    def _load_cfg(self, history_hours: int = 2) -> dict:
        cfg_path = self.d / "monitor.toml"
        cfg_path.write_text(
            f"""
id = "demo-hist"
title = "历史追加测试"
interval = 30
history_hours = {history_hours}

[[hosts]]
id = "h1"
label = "主机一"

[[hosts]]
id = "h2"
label = "主机二"
""",
            encoding="utf-8",
        )
        cfg = CF.load(cfg_path)
        self.assertEqual(cfg["history_hours"], history_hours)
        return cfg

    def test_build_appends_without_inode_replace_and_prunes_past_window(self):
        cfg = self._load_cfg(history_hours=2)
        out_dir = self.d / "out"
        hist_path = out_dir / ".labmon" / "history.jsonl"
        t0 = 1700000000.0
        glob_snap = {
            "hosts": [
                {"id": "h1", "busy": [{"i": 0, "m10": 45.0}]},
                {"id": "h2", "busy": [{"i": 0, "m10": 65.0}]},
            ],
            "rebalance": {},
            "pool": {"lists": {}},
            "wake": [],
        }

        # 第 1 轮：写入 2 条（h1、h2 各 1 条）
        with mock.patch.object(C.time, "time", return_value=t0):
            snap1 = C.build(
                cfg,
                {"h1": (_make_probe(40.0, t=t0), None), "h2": (_make_probe(60.0, t=t0), None)},
                out_dir,
                glob_snap=glob_snap,
            )
        self.assertTrue(hist_path.exists())
        ino_initial = hist_path.stat().st_ino
        sz1 = hist_path.stat().st_size
        self.assertEqual(len(ST.load_rows(hist_path)), 2)
        self.assertEqual(len(snap1["history"]), 2)
        self.assertEqual(snap1["spans"], [[round(t0), round(t0)]])
        self.assertEqual(snap1["util_hourly"]["h1"][0][1], 45.0)
        self.assertEqual(snap1["util_hourly"]["h2"][0][1], 65.0)

        # 第 2、3 轮（窗口内）：inode 不变、文件大小与行数单调递增
        t1 = t0 + 300.0
        with mock.patch.object(C.time, "time", return_value=t1):
            snap2 = C.build(
                cfg,
                {"h1": (_make_probe(50.0, cpu_ns=2_000_000_000, t=t1), None), "h2": (_make_probe(70.0, cpu_ns=2_000_000_000, t=t1), None)},
                out_dir,
                glob_snap=glob_snap,
            )
        st2 = hist_path.stat()
        self.assertEqual(st2.st_ino, ino_initial)
        self.assertGreater(st2.st_size, sz1)
        self.assertEqual(len(ST.load_rows(hist_path)), 4)
        self.assertEqual(len(snap2["history"]), 4)
        self.assertEqual(snap2["spans"], [[round(t0), round(t1)]])

        t2 = t0 + 3600.0  # 1 小时后，仍在 history_hours(2h) + slack(1h) 内
        with mock.patch.object(C.time, "time", return_value=t2):
            snap3 = C.build(
                cfg,
                {"h1": (_make_probe(80.0, cpu_ns=3_000_000_000, t=t2), None), "h2": (_make_probe(20.0, cpu_ns=3_000_000_000, t=t2), None)},
                out_dir,
                glob_snap=glob_snap,
            )
        st3 = hist_path.stat()
        self.assertEqual(st3.st_ino, ino_initial)
        self.assertGreater(st3.st_size, st2.st_size)
        self.assertEqual(len(ST.load_rows(hist_path)), 6)
        self.assertEqual(len(snap3["history"]), 6)

        # 推进到超过 history_hours(7200s) + slack(3600s) = 10800s，触发一次裁剪
        t3 = t0 + 10860.0
        with mock.patch.object(C.time, "time", return_value=t3):
            snap4 = C.build(
                cfg,
                {"h1": (_make_probe(90.0, cpu_ns=4_000_000_000, t=t3), None), "h2": (_make_probe(10.0, cpu_ns=4_000_000_000, t=t3), None)},
                out_dir,
                glob_snap=glob_snap,
            )
        # 裁剪门槛 t3 - 7200 = t0 + 3660，早于该时刻的 t0/t1/t2 共 6 条被裁掉，仅保留本轮 t3 的 2 条
        disk_rows = ST.load_rows(hist_path)
        self.assertEqual(len(disk_rows), 2)
        self.assertEqual([r["t"] for r in disk_rows], [t3, t3])
        self.assertEqual(len(snap4["history"]), 2)
        self.assertEqual({r["host"] for r in snap4["history"]}, {"h1", "h2"})
        # _long_term 仍保留跨窗口的累计 spans 与 util_hourly
        self.assertEqual(snap4["spans"][0][0], round(t0))
        self.assertEqual(snap4["spans"][-1][1], round(t3))
        self.assertTrue(snap4["util_hourly"].get("h1"))
        self.assertTrue(snap4["util_hourly"].get("h2"))

    def test_build_with_no_new_samples_does_not_create_empty_history(self):
        cfg_path = self.d / "monitor_returned.toml"
        cfg_path.write_text(
            """
id = "demo-empty"
title = "无新采样测试"
interval = 30
history_hours = 2

[[hosts]]
id = "h-ret"
label = "已归还主机"
returned = "2026-11-01"
""",
            encoding="utf-8",
        )
        cfg = CF.load(cfg_path)
        out_dir = self.d / "out_empty"
        hist_path = out_dir / ".labmon" / "history.jsonl"
        t0 = 1700000000.0
        with mock.patch.object(C.time, "time", return_value=t0):
            snap = C.build(cfg, {"h-ret": (None, None)}, out_dir, glob_snap={"hosts": [], "rebalance": {}, "pool": {"lists": {}}, "wake": []})
        self.assertFalse(hist_path.exists())
        self.assertEqual(snap["history"], [])


if __name__ == "__main__":
    unittest.main()

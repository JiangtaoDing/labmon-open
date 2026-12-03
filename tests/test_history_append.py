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

    def test_build_history_debounce_preserves_memory_long_term_cpu_diff_and_ok_flip(self):
        """Issue #542：高频 build() 按最小间隔防抖落盘，ok 翻转立即落盘，内存 hist / _long_term / cpu_ns 差分均不受损。"""
        cfg_path = self.d / "monitor_debounce.toml"
        cfg_path.write_text(
            """
id = "demo-debounce"
title = "防抖测试"
interval = 120
history_hours = 24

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
        out_dir = self.d / "out_debounce"
        hist_path = out_dir / ".labmon" / "history.jsonl"
        glob_snap = {"hosts": [], "rebalance": {}, "pool": {"lists": {}}, "wake": []}
        t0 = 1700000000.0

        # 第 1 轮 t0：首次采样，两台均落盘
        with mock.patch.object(C.time, "time", return_value=t0):
            C.build(
                cfg,
                {
                    "h1": (_make_probe(40.0, cpu_ns=10_000_000_000, t=t0), None),
                    "h2": (_make_probe(50.0, cpu_ns=20_000_000_000, t=t0), None),
                },
                out_dir,
                glob_snap=glob_snap,
            )
        self.assertEqual(len(ST.load_rows(hist_path)), 2)
        ino0 = hist_path.stat().st_ino

        # 第 2 轮 t0+10（< 30s 且 ok 状态未变）：不追加写盘，但快照内存 hist、cpu 差分与 cpu_hourly 正常计算
        t1 = t0 + 10.0
        with mock.patch.object(C.time, "time", return_value=t1):
            snap1 = C.build(
                cfg,
                {
                    "h1": (_make_probe(45.0, cpu_ns=30_000_000_000, t=t1), None),  # 10s 增量 20s CPU -> 2.0 核 / 4 核 = 50%
                    "h2": (_make_probe(55.0, cpu_ns=30_000_000_000, t=t1), None),  # 10s 增量 10s CPU -> 1.0 核 / 4 核 = 25%
                },
                out_dir,
                glob_snap=glob_snap,
            )
        self.assertEqual(len(ST.load_rows(hist_path)), 2)
        self.assertEqual(hist_path.stat().st_ino, ino0)
        h1_s1 = next(x for x in snap1["hosts"] if x["id"] == "h1")
        self.assertAlmostEqual(h1_s1["cpu"]["used"], 2.0, places=2)
        self.assertAlmostEqual(h1_s1["cpu"]["pct"], 50.0, places=1)
        self.assertTrue(any(r["host"] == "h1" and r["t"] == t1 for r in snap1["history"]))
        self.assertTrue(snap1["cpu_hourly"].get("h1"))

        # 第 3 轮 t0+15（< 30s，但 h1 ok 翻转为 False）：h1 立即落盘，h2 仍防抖跳过
        t2 = t0 + 15.0
        with mock.patch.object(C.time, "time", return_value=t2):
            C.build(
                cfg,
                {
                    "h1": (None, "连接超时"),
                    "h2": (_make_probe(56.0, cpu_ns=35_000_000_000, t=t2), None),
                },
                out_dir,
                glob_snap=glob_snap,
            )
        rows2 = ST.load_rows(hist_path)
        self.assertEqual(len(rows2), 3)
        self.assertEqual((rows2[-1]["host"], rows2[-1]["ok"], rows2[-1]["t"]), ("h1", False, t2))

        # 第 4 轮 t0+35（h2 距上次落盘 t0 已满 35s >= 30s；h1 ok 翻转回 True）：两台均落盘且 h2 cpu_ns 差分以 t0 为基准
        t3 = t0 + 35.0
        with mock.patch.object(C.time, "time", return_value=t3):
            snap3 = C.build(
                cfg,
                {
                    "h1": (_make_probe(42.0, cpu_ns=45_000_000_000, t=t3), None),
                    "h2": (_make_probe(52.0, cpu_ns=55_000_000_000, t=t3), None),  # 35s 增量 35s CPU -> 1.0 核
                },
                out_dir,
                glob_snap=glob_snap,
            )
        rows3 = ST.load_rows(hist_path)
        self.assertEqual(len(rows3), 5)
        h2_s3 = next(x for x in snap3["hosts"] if x["id"] == "h2")
        self.assertAlmostEqual(h2_s3["cpu"]["used"], 1.0, places=2)

    def test_build_compacts_overdense_history_preserving_fidelity_gpu_idle_and_cpu_diff(self):
        """Issue #542：存量超密 history.jsonl（> 2 MiB）首轮采集自动保真压实，不破坏 24h 曲线、ok 翻转、gpu_idle 告警与 cpu_ns 差分，次轮零重写。"""
        import json as _json

        cfg_path = self.d / "monitor_compact.toml"
        cfg_path.write_text(
            """
id = "demo-compact"
title = "超密压实测试"
interval = 120
history_hours = 24

[[hosts]]
id = "h1"
label = "主机一"

[[hosts]]
id = "h2"
label = "主机二"

[[queues]]
id = "q2"
host = "h2"
root = "/tmp/demo"
jobs = "q.txt"
""",
            encoding="utf-8",
        )
        cfg = CF.load(cfg_path)
        out_dir = self.d / "out_compact"
        sd = out_dir / ".labmon"
        sd.mkdir(parents=True, exist_ok=True)
        hist_path = sd / "history.jsonl"

        t_now = 1700086400.0
        # 写入 24h 内高密采样（每 10 秒 1 条，共 2 * 8640 = 17280 行，> 2 MiB），含 ok 翻转点与完整 cpu_ns
        flip_t_down = t_now - 3600.0
        flip_t_up = t_now - 3540.0
        lines = []
        for idx in range(8640):
            ts = t_now - (8640 - idx) * 10.0
            h1_ok = not (flip_t_down <= ts < flip_t_up)
            r1 = {
                "t": ts, "host": "h1", "ok": h1_ok,
                "busy": [50.0], "util": [50.0], "mem": [4096],
                "cpu_ns": (idx + 1) * 10_000_000_000, "cpu_quota": 4.0, "cpu_pct": 25.0,
                "ram": 1024 * 1024 * 1024, "disk": {"/data": 120.5},
            }
            r2 = {
                "t": ts, "host": "h2", "ok": True,
                "busy": [1.0], "util": [1.0], "mem": [512],
                "cpu_ns": (idx + 1) * 5_000_000_000, "cpu_quota": 4.0, "cpu_pct": 12.5,
                "ram": 512 * 1024 * 1024, "disk": {"/data": 200.0},
            }
            lines.append(_json.dumps(r1, ensure_ascii=False) + "\n")
            lines.append(_json.dumps(r2, ensure_ascii=False) + "\n")
        hist_path.write_text("".join(lines), encoding="utf-8")
        size_before = hist_path.stat().st_size
        self.assertGreater(size_before, C.HISTORY_COMPACT_BYTES)

        # 准备本轮探针：h2 有一条未完成要卡任务且持续低利用率，验证压实后 gpu_idle 告警照常触发
        p_h1 = _make_probe(60.0, cpu_ns=8642 * 10_000_000_000, t=t_now)
        p_h2 = _make_probe(1.0, cpu_ns=8642 * 5_000_000_000, t=t_now)
        p_h2["queues"] = {
            "q2": {
                "jobs": [{"name": "j_idle", "est_min": 30.0, "cmd": "python train.py"}],
                "marks": {}, "current": [{"name": "j_idle", "alive": True, "t0": t_now - 3600}],
                "lock_alive": True, "paused": None, "activity": t_now,
                "worker": {"wait": None, "par": 1, "dur": {}, "plan": {}},
                "log_tail": [],
            }
        }
        glob_snap = {
            "hosts": [
                {"id": "h1", "busy": [{"i": 0, "m10": 60.0, "now": 60.0}]},
                {"id": "h2", "busy": [{"i": 0, "m10": 1.0, "now": 1.0}]},
            ],
            "rebalance": {}, "pool": {"lists": {}}, "wake": [],
        }

        with mock.patch.object(C.time, "time", return_value=t_now):
            snap1 = C.build(cfg, {"h1": (p_h1, None), "h2": (p_h2, None)}, out_dir, glob_snap=glob_snap)

        size_after = hist_path.stat().st_size
        rows_after = ST.load_rows(hist_path)
        self.assertLess(size_after, C.HISTORY_COMPACT_BYTES)
        self.assertLess(size_after, size_before * 0.3)
        h1_rows = [r for r in rows_after if r.get("host") == "h1"]
        h2_rows = [r for r in rows_after if r.get("host") == "h2"]
        # 24h / 60s ≈ 1440 桶，每台主机压实后在合理范围且保留 ok 翻转点与最新 2 条完整原始行
        self.assertLess(len(h1_rows), 1600)
        self.assertLess(len(h2_rows), 1600)
        self.assertTrue(any(r["t"] == flip_t_down and r["ok"] is False for r in h1_rows))
        self.assertTrue(any(r["t"] == flip_t_up and r["ok"] is True for r in h1_rows))
        self.assertEqual(h1_rows[-1]["t"], t_now)
        self.assertEqual(h1_rows[-2]["t"], t_now - 10.0)
        self.assertIsNotNone(h1_rows[-1].get("cpu_ns"))
        # _downsample_history 正常输出 24h 曲线与 history_step=240
        self.assertEqual(snap1.get("history_step"), 240)
        self.assertTrue(any(r["host"] == "h1" and r["t"] == t_now for r in snap1["history"]))
        # gpu_idle 告警在压实后照常触发
        self.assertTrue(any(a["key"].startswith("gpu_idle:h2:") for a in snap1["alerts"]), snap1["alerts"])

        # 次轮（t_now + 120s）不再触发压实重写（inode 保持不变），且 cpu_ns 差分准确
        ino_after = hist_path.stat().st_ino
        t_next = t_now + 120.0
        p_h1_n = _make_probe(65.0, cpu_ns=8642 * 10_000_000_000 + 240_000_000_000, t=t_next)  # 120s 增 240s -> 2.0 核
        p_h2_n = _make_probe(1.0, cpu_ns=8642 * 5_000_000_000 + 60_000_000_000, t=t_next)     # 120s 增 60s -> 0.5 核
        p_h2_n["queues"] = p_h2["queues"]
        with mock.patch.object(C.time, "time", return_value=t_next):
            snap2 = C.build(cfg, {"h1": (p_h1_n, None), "h2": (p_h2_n, None)}, out_dir, glob_snap=glob_snap)
        self.assertEqual(hist_path.stat().st_ino, ino_after)
        self.assertEqual(len(ST.load_rows(hist_path)), len(rows_after) + 2)
        h1_s2 = next(x for x in snap2["hosts"] if x["id"] == "h1")
        h2_s2 = next(x for x in snap2["hosts"] if x["id"] == "h2")
        self.assertAlmostEqual(h1_s2["cpu"]["used"], 2.0, places=2)
        self.assertAlmostEqual(h2_s2["cpu"]["used"], 0.5, places=2)

    def test_gpu_mine_and_attempts_share_cached_rows_incremental_cache(self):
        """Issue #542：gpu_mine() 与 _attempts() 复用 state.cached_rows()，同轮不重复扫盘，尾部追加走增量追读，且不污染缓存元组。"""
        with ST._ROWS_CACHE_LOCK:
            ST._ROWS_CACHE.clear()
        t_now = 1700086400.0
        uf = ST.usage_file("h1")
        ST.append_rows(uf, [
            {"s": t_now - 3600, "t": t_now - 3000, "n": "j1", "p": "proj-c", "root": "/r", "queue": "q.txt", "g": ["G0"], "st": "failed", "u": 40.0},
            {"s": t_now - 2400, "t": t_now - 1800, "n": "j1", "p": "proj-c", "root": "/r", "queue": "q.txt", "g": ["G0"], "st": "done", "u": 80.0},
        ])
        snap = {
            "lanes": [{"id": "l1", "host": "h1", "root": "/r", "queue": "q.txt"}],
            "jobs": [{"id": "j1", "lane": "l1", "status": "done"}],
        }

        read_calls: list[int] = []
        orig_read = ST._read_jsonl_from

        def spy_read(path, offset=0, expect_ino=None):
            if path == uf:
                read_calls.append(offset)
            return orig_read(path, offset=offset, expect_ino=expect_ino)

        with mock.patch.object(ST, "_read_jsonl_from", side_effect=spy_read):
            gm1 = C.gpu_mine("proj-c", ["h1"], {"hosts": []}, t_now)
            att1 = C._attempts(snap, "proj-c", t_now)
            # 同轮第二次调用与跨轮零改动调用均命中缓存，不产生额外读盘
            gm2 = C.gpu_mine("proj-c", ["h1"], {"hosts": []}, t_now)
            att2 = C._attempts(snap, "proj-c", t_now)

            self.assertEqual(read_calls, [0])
            self.assertEqual(gm1, gm2)
            self.assertAlmostEqual(gm1["util"], 60.0, places=1)
            self.assertEqual(gm1["n"], 2)
            self.assertEqual(len(att1), 1)
            self.assertEqual(att1[0]["name"], "j1")
            self.assertEqual(att1, att2)

            # 尾部追加 1 行：走 seek(offset > 0) 增量追读，而非从头全量扫盘
            ST.append_row(uf, {
                "s": t_now - 1200, "t": t_now - 600, "n": "j2", "p": "proj-c", "root": "/r", "queue": "q.txt", "g": ["G0"], "st": "failed", "u": 100.0,
            })
            gm3 = C.gpu_mine("proj-c", ["h1"], {"hosts": []}, t_now)
            att3 = C._attempts(snap, "proj-c", t_now)

        self.assertEqual(len(read_calls), 2)
        self.assertGreater(read_calls[1], 0)
        self.assertEqual(gm3["n"], 3)
        self.assertEqual(len(att3), 2)

    def test_debounce_and_compact_preserve_gpu_active_samples_preventing_false_gpu_idle(self):
        """PR #543 Codex P2-1 回归：防抖与压实均保留跨过 gpu_idle_util 阈值的活跃样本，不误报 gpu_idle。"""
        cfg_path = self.d / "monitor_idle_pulse.toml"
        cfg_path.write_text(
            """
id = "demo-idle-pulse"
title = "空转脉冲防误报测试"
interval = 120
history_hours = 24

[alerts]
gpu_idle_min = 15
gpu_idle_util = 10

[[hosts]]
id = "h1"
label = "主机一"

[[queues]]
id = "q1"
host = "h1"
root = "/tmp/demo"
jobs = "q.txt"
""",
            encoding="utf-8",
        )
        cfg = CF.load(cfg_path)
        out_dir = self.d / "out_idle_pulse"
        sd = out_dir / ".labmon"
        sd.mkdir(parents=True, exist_ok=True)
        hist_path = sd / "history.jsonl"

        t0 = 1700086400.0
        # 已有 15 分钟低利用率（0%）历史，最后落盘在 t0
        ST.append_rows(hist_path, [
            {"t": t0 - 15 * 60 + i * 60, "host": "h1", "ok": True, "util": [0.0], "mem": [512]}
            for i in range(16)
        ])
        glob_snap = {"hosts": [], "rebalance": {}, "pool": {"lists": {}}, "wake": []}

        def _probe_with_job(util: float, ts: float) -> dict:
            p = _make_probe(util, t=ts)
            p["queues"] = {
                "q1": {
                    "jobs": [{"name": "j1", "est_min": 30.0, "cmd": "python train.py"}],
                    "marks": {}, "current": [{"name": "j1", "alive": True, "t0": t0 - 1800}],
                    "lock_alive": True, "paused": None, "activity": ts,
                    "worker": {"wait": None, "par": 1, "dur": {}, "plan": {}},
                    "log_tail": [],
                }
            }
            return p

        # 第 1 轮（最后落盘后第 10s，不足 30s 防抖门槛）：采到 100% 利用率 -> 跨阈值必须落盘，且不报 gpu_idle
        t1 = t0 + 10.0
        with mock.patch.object(C.time, "time", return_value=t1):
            snap1 = C.build(cfg, {"h1": (_probe_with_job(100.0, t1), None)}, out_dir, glob_snap=glob_snap)
        self.assertFalse(any(a["key"].startswith("gpu_idle:") for a in snap1["alerts"]), snap1["alerts"])
        disk1 = ST.load_rows(hist_path)
        self.assertTrue(any(r["t"] == t1 and r.get("util") == [100.0] for r in disk1), "跨阈值活跃样本必须落盘")

        # 第 2 轮（第 20s）：采到 0% 利用率 -> 从盘重读 history.jsonl 仍可见 10s 前的 100% 活跃点，绝不误报 gpu_idle
        t2 = t0 + 20.0
        with mock.patch.object(C.time, "time", return_value=t2):
            snap2 = C.build(cfg, {"h1": (_probe_with_job(0.0, t2), None)}, out_dir, glob_snap=glob_snap)
        self.assertFalse(any(a["key"].startswith("gpu_idle:") for a in snap2["alerts"]), snap2["alerts"])

        # 同时验证 _compact_history_rows：同 60s 桶内先活跃（100%）后空转（0%），压实必须保留该桶的活跃样本
        bucket_base = 1700086020.0  # 60 的整数倍
        rows = [
            {"t": bucket_base + 5.0, "host": "h1", "ok": True, "util": [0.0]},
            {"t": bucket_base + 15.0, "host": "h1", "ok": True, "util": [100.0]},
            {"t": bucket_base + 25.0, "host": "h1", "ok": True, "util": [0.0]},
            {"t": bucket_base + 120.0, "host": "h1", "ok": True, "util": [0.0]},
            {"t": bucket_base + 180.0, "host": "h1", "ok": True, "util": [0.0]},
        ]
        compacted = C._compact_history_rows(rows, bucket_base + 180.0, keep_s=3600.0, step=60, gpu_idle_util=10.0)
        self.assertTrue(
            any(r["t"] == bucket_base + 15.0 and r["util"] == [100.0] for r in compacted),
            f"同桶活跃点不应被压没：{compacted}",
        )

    def test_iter_cached_rows_falls_back_to_streaming_over_budget_without_materializing(self):
        """PR #543 Codex P2-2 回归：超 _ROWS_CACHE_MAX_BYTES 大文件直接走 iter_rows 流式读取，不物化也不入缓存；小文件复用缓存。"""
        with ST._ROWS_CACHE_LOCK:
            ST._ROWS_CACHE.clear()
        t_now = 1700086400.0
        uf_small = ST.usage_file("h_small")
        uf_big = ST.usage_file("h_big")

        ST.append_rows(uf_small, [
            {"s": t_now - 600, "t": t_now - 300, "n": "s1", "p": "proj-s", "root": "/r", "queue": "q1.txt", "g": ["G0"], "st": "failed", "u": 75.0},
        ])
        # 造一个 > 4096 字节的大文件（包含大量其他项目行 + 2 条目标项目行）
        big_rows = [
            {"s": t_now - 5000 + i, "t": t_now - 4000 + i, "n": f"other_{i}", "p": "other-proj", "root": "/other", "queue": "o.txt", "g": ["G0"], "st": "done", "u": 50.0}
            for i in range(60)
        ]
        big_rows.append({"s": t_now - 600, "t": t_now - 300, "n": "b1", "p": "proj-b", "root": "/rb", "queue": "q1.txt", "g": ["G0"], "st": "failed", "u": 88.0})
        big_rows.append({"s": t_now - 500, "t": t_now - 200, "n": "b2", "p": "proj-b", "root": "/rb", "queue": "q2.txt", "g": ["G0"], "st": "failed", "u": 92.0})
        ST.append_rows(uf_big, big_rows)
        self.assertLess(uf_small.stat().st_size, 4096)
        self.assertGreater(uf_big.stat().st_size, 4096)

        snap_big = {
            "lanes": [
                {"id": "l1", "host": "h_big", "root": "/rb", "queue": "q1.txt"},
                {"id": "l2", "host": "h_big", "root": "/rb", "queue": "q2.txt"},
            ],
            "jobs": [],
        }

        read_big_calls: list[int] = []
        iter_big_calls: list[Path] = []
        orig_read = ST._read_jsonl_from
        orig_iter = ST.iter_rows

        def spy_read(path, offset=0, expect_ino=None):
            if path == uf_big:
                read_big_calls.append(offset)
            return orig_read(path, offset=offset, expect_ino=expect_ino)

        def spy_iter(path):
            if path == uf_big:
                iter_big_calls.append(path)
            return orig_iter(path)

        with mock.patch.object(ST, "_ROWS_CACHE_MAX_BYTES", 4096), \
             mock.patch.object(ST, "_read_jsonl_from", side_effect=spy_read), \
             mock.patch.object(ST, "iter_rows", side_effect=spy_iter):
            # 1. 小文件正常命中缓存复用
            gm_s = C.gpu_mine("proj-s", ["h_small"], {"hosts": []}, t_now)
            self.assertEqual(gm_s["n"], 1)
            with ST._ROWS_CACHE_LOCK:
                self.assertIn(str(uf_small), ST._ROWS_CACHE)

            # 2. 超预算大文件直接流式回退：绝不调用 _read_jsonl_from 全量物化，不进入 _ROWS_CACHE，且多车道只流式扫 1 次
            gm_b = C.gpu_mine("proj-b", ["h_big"], {"hosts": []}, t_now)
            att_b = C._attempts(snap_big, "proj-b", t_now)
            self.assertEqual(gm_b["n"], 2)
            self.assertAlmostEqual(gm_b["util"], 90.0, places=1)
            self.assertEqual(len(att_b), 2)
            self.assertEqual(read_big_calls, [], f"超预算文件不应调用 _read_jsonl_from 全量物化：{read_big_calls}")
            self.assertEqual(len(iter_big_calls), 2, "gpu_mine 与 _attempts（多车道复用本机过滤结果）应各流式扫描 1 次")
            with ST._ROWS_CACHE_LOCK:
                self.assertNotIn(str(uf_big), ST._ROWS_CACHE)


if __name__ == "__main__":
    unittest.main()

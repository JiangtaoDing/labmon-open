"""records.py 缓存与单遍项目事件分桶、collect._downsample_history() 保真降采样测试（#504）。"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.setdefault("LABMON_NO_NOTIFY", "1")
os.environ.setdefault("LABMON_NO_KEYCHAIN", "1")
os.environ.setdefault("LABMON_LAN", "off")
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from labmon import collect as C  # noqa: E402
from labmon import records as RC  # noqa: E402
from labmon import serve as S  # noqa: E402
from labmon import state as ST  # noqa: E402


def _write_jsonl(path: Path, rows: list[dict]) -> None:
    ST.write_atomic(path, "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows))


class RecordsCacheAndBucketTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_state = os.environ.get("LABMON_STATE")
        os.environ["LABMON_STATE"] = self.tmp.name
        with RC._ROWS_CACHE_LOCK:
            RC._ROWS_CACHE.clear()
            RC._EVENTS_TRIAGE_CACHE.clear()

    def tearDown(self):
        if self._old_state is None:
            os.environ.pop("LABMON_STATE", None)
        else:
            os.environ["LABMON_STATE"] = self._old_state
        self.tmp.cleanup()

    def test_cache_hit_invalidation_and_no_mutation_pollution(self):
        """文件未变时命中缓存；追加、原子替换、删除立即失效；修改返回 dict 不污染缓存。"""
        t0 = 1700000000
        ev_file = ST.state_dir() / "events.jsonl"
        hl_file = ST.state_dir() / "hostlog" / "h1.jsonl"
        _write_jsonl(ev_file, [
            {"t": t0, "kind": "report", "report_id": "R-1", "reporter": "amy", "msg": "R-1 · amy：慢"},
            {"t": t0 + 1, "kind": "report_triage", "report_id": "R-1", "reporter": "amy",
             "status": "accepted", "by": "boss", "issue": 504, "note": "已排期", "msg": "标为已采纳"},
            {"t": t0 + 2, "kind": "config", "hosts": ["h1", "h2"], "msg": "改配置"},
        ])
        _write_jsonl(hl_file, [{"t": t0 + 3, "kind": "start", "project": "p1", "msg": "开始"}])

        with mock.patch.object(RC, "load_rows", wraps=RC.load_rows) as spy:
            r1 = RC.records()
            self.assertEqual(spy.call_count, 2)  # events.jsonl + hostlog/h1.jsonl
            # 二次调用完全命中缓存
            r2 = RC.records()
            self.assertEqual(spy.call_count, 2)
            self.assertEqual(r1, r2)

            # 修改返回结果的顶层字段、嵌套 triage 字典和 hosts 列表，不应污染缓存
            for row in r1:
                row["msg"] = "POLLUTED"
                if isinstance(row.get("triage"), dict):
                    row["triage"]["status"] = "wontfix"
                if isinstance(row.get("hosts"), list):
                    row["hosts"].append("evil")
            r3 = RC.records()
            self.assertEqual(spy.call_count, 2)
            rep = next(x for x in r3 if x.get("kind") == "report")
            self.assertEqual(rep["msg"], "R-1 · amy：慢")
            self.assertEqual(rep["triage"]["status"], "accepted")
            cfg_ev = next(x for x in r3 if x.get("kind") == "config")
            self.assertEqual(cfg_ev["hosts"], ["h1", "h2"])

            # 追加写入后立即失效重读
            RC.log_events([{"kind": "lease", "host": "h1", "msg": "租期提醒"}], t=t0 + 10)
            r4 = RC.records(cat="lease")
            self.assertEqual(spy.call_count, 3)  # 仅 events.jsonl 重读
            self.assertEqual([x["msg"] for x in r4], ["租期提醒"])

            # 原子替换 hostlog 后立即失效重读
            _write_jsonl(hl_file, [
                {"t": t0 + 3, "kind": "start", "project": "p1", "msg": "开始"},
                {"t": t0 + 12, "kind": "done", "project": "p1", "msg": "完成"},
            ])
            r5 = RC.records(host="h1", cat="queue")
            self.assertEqual(spy.call_count, 4)  # 仅 hostlog/h1.jsonl 重读
            self.assertEqual([x["kind"] for x in r5], ["done", "start"])

            # 删除文件后清缓存并返回空
            ev_file.unlink()
            hl_file.unlink()
            self.assertEqual(RC.records(), [])

    def test_project_host_events_equivalence_and_skips_unrelated_hostlogs(self):
        """project_host_events 与旧 N+1 逻辑逐条等价（含 glob、多机、跨项目过滤与同秒顺序），且不读无关主机 hostlog。"""
        t0 = 1700001000
        ev_file = ST.state_dir() / "events.jsonl"
        _write_jsonl(ev_file, [
            # 早于 since 的应被过滤
            {"t": t0 - 100, "kind": "host_down", "host": "h1", "msg": "旧掉线"},
            # 全局暂停（目标为 p1 / p2）
            {"t": t0 + 10, "kind": "override", "okind": "pause", "target": "p1", "act": "add", "msg": "暂停 p1"},
            {"t": t0 + 10, "kind": "override", "okind": "pause", "target": "p2", "act": "add", "msg": "暂停 p2"},
            # 同秒（t0 + 10）主机事件与多机事件
            {"t": t0 + 10, "kind": "host_down", "host": "h1", "msg": "h1 掉线"},
            {"t": t0 + 10, "kind": "config", "hosts": ["h1", "h2"], "msg": "双机改配置"},
            # 属于其他项目的事件与问题报告应被 project_mine 过滤
            {"t": t0 + 11, "kind": "void", "host": "h1", "project": "p2", "msg": "p2 作废"},
            {"t": t0 + 12, "kind": "report", "host": "h1", "report_id": "R-9", "reporter": "amy", "msg": "问题报告"},
            # 单机定向暂停（带 host，不是 glob）
            {"t": t0 + 15, "kind": "override", "okind": "pause", "target": "p1", "host": "h2", "act": "add", "msg": "h2 暂停 p1"},
            {"t": t0 + 16, "kind": "override", "okind": "pause", "target": "p2", "host": "h2", "act": "add", "msg": "h2 暂停 p2"},
        ])
        _write_jsonl(ST.state_dir() / "hostlog" / "h1.jsonl", [
            {"t": t0 + 10, "kind": "start", "project": "p1", "msg": "h1 开跑 p1"},
            {"t": t0 + 10, "kind": "start", "project": "p2", "msg": "h1 开跑 p2"},
            {"t": t0 + 20, "kind": "done", "project": "p1", "msg": "h1 完成 p1"},
        ])
        _write_jsonl(ST.state_dir() / "hostlog" / "h2.jsonl", [
            {"t": t0 + 14, "kind": "wait", "project": "p1", "msg": "h2 等待 p1"},
        ])
        _write_jsonl(ST.state_dir() / "hostlog" / "unrelated.jsonl", [
            {"t": t0 + 10, "kind": "start", "project": "p1", "msg": "无关主机"},
        ])

        hosts = ["h1", "h2"]
        since = t0

        # 验证单遍分桶不触碰无关主机 hostlog/unrelated.jsonl
        read_paths: list[str] = []
        orig_load = RC.load_rows

        def tracking_load(p):
            read_paths.append(Path(p).name)
            return orig_load(p)

        with mock.patch.object(RC, "load_rows", side_effect=tracking_load):
            got = RC.project_host_events("p1", hosts, since)

        self.assertEqual(read_paths, ["events.jsonl", "h1.jsonl", "h2.jsonl"])
        self.assertNotIn("unrelated.jsonl", read_paths)

        # 与旧逻辑（N+1 遍 records()）逐条比对（含字段与同秒顺序）
        glob_old = [{**e, "glob": True} for e in RC.records(cat="queue", since=since)
                    if RC.schedule_project(e) == "p1" and not e.get("host") and not e.get("hosts")]
        expected = {
            h: sorted([e for e in RC.records(host=h, since=since)[::-1] if RC.project_mine(e, "p1")] + glob_old[::-1],
                      key=lambda e: e["t"])
            for h in hosts
        }
        self.assertEqual(got, expected)

        # 修改 h1 中的事件不影响 h2 的共享多机事件/glob 事件，也不污染缓存
        got["h1"][0]["msg"] = "MUTATED"
        got2 = RC.project_host_events("p1", hosts, since)
        self.assertEqual(got2, expected)

    def test_serve_proj_events_integration(self):
        """serve.proj_events() 真实调用 project_host_events() 并返回 events/occ/colors。"""
        now = time.time()
        RC.log_events([
            {"kind": "override", "okind": "pause", "target": "proj-a", "act": "add", "msg": "全局暂停"},
            {"kind": "host_down", "host": "h1", "msg": "掉线"},
        ], t=now - 60)

        class FakeProj:
            id = "proj-a"

            def snapshot(self):
                return {"hosts": [{"id": "h1"}]}

        res = S.proj_events(FakeProj(), days=1)
        self.assertIn("h1", res["events"])
        msgs = [e["msg"] for e in res["events"]["h1"]]
        self.assertEqual(msgs, ["掉线", "全局暂停"])
        self.assertTrue(res["events"]["h1"][1].get("glob"))


class HistoryDownsampleTest(unittest.TestCase):
    def test_under_limit_passthrough(self):
        """所有主机 24h 内点数 <= max_pts 时原样保留且 step=None。"""
        t_now = 1700086400
        rows = [
            {"t": t_now - 90000, "host": "h1", "ok": True, "util": [10], "extra": "drop"},  # 超出 24h 过滤
            {"t": t_now - 600, "host": "h1", "ok": True, "util": [50], "busy": [40], "cpu_pct": 12.3, "extra": "drop"},
            {"t": t_now - 300, "host": "h1", "ok": True, "util": [60], "busy": [55], "cpu_pct": 15.0},
        ]
        out, step = C._downsample_history(rows, t_now, max_pts=360)
        self.assertIsNone(step)
        self.assertEqual(len(out), 2)
        self.assertNotIn("extra", out[0])
        self.assertEqual(out[0]["util"], [50])

    def test_over_limit_downsample_means_gaps_and_latest_preserved(self):
        """超限时按步长保真降采样：点数受控、均值准确、全掉线桶保留 ok=False、每机最新 1 条原始点保留。"""
        # 24h 窗口、max_pts=360 → step=240s；base 对齐 240 边界
        base = (1700000000 // 240 + 1) * 240
        # 制造 30s 间隔共 500 个点（超过 360）：
        # 桶 0（[base, base+240)）：8 个正常点，验证 util/busy/mem/cpu_pct/ram/disk 均值
        # 桶 1（[base+240, base+480)）：全 ok=False，验证断档保留
        # 其余桶正常，并在最后 1 个点放特殊值验证最新原始采样精确保留
        rows: list[dict] = []
        for i in range(500):
            ts = base + i * 30
            if i < 8:
                rows.append({
                    "t": ts, "host": "h1", "ok": True,
                    "util": [10.0 + i * 2, 20.0 + i * 4],
                    "busy": [5.0 + i, 15.0 + i],
                    "mem": [1000 + i * 100, 2000 + i * 100],
                    "cpu_pct": 10.0 + i,
                    "ram": 100 + i * 10,
                    "disk": {"/tmp": 50.0 + i, "/data": 100.0 + i * 2},
                })
            elif i < 16:
                rows.append({"t": ts, "host": "h1", "ok": False})
            elif i == 499:
                rows.append({
                    "t": ts, "host": "h1", "ok": True,
                    "util": [99.9, 88.8], "busy": [77.7, 66.6], "mem": [40960, 30720],
                    "cpu_pct": 91.2, "ram": 12345, "disk": {"/tmp": 12.3},
                })
            else:
                rows.append({
                    "t": ts, "host": "h1", "ok": True,
                    "util": [50.0, 50.0], "busy": [40.0, 40.0], "mem": [10000, 10000],
                    "cpu_pct": 25.0, "ram": 4096, "disk": {"/tmp": 80.0},
                })
        # 再混入一台低频主机 h2（仅 5 个点），不应被降采样
        for j in range(5):
            rows.append({"t": base + j * 100, "host": "h2", "ok": True, "util": [33.0 + j]})

        t_now = base + 499 * 30
        out, step = C._downsample_history(rows, t_now, window_s=24 * 3600, max_pts=360)
        self.assertEqual(step, 240)

        h1_out = [x for x in out if x["host"] == "h1"]
        h2_out = [x for x in out if x["host"] == "h2"]
        self.assertEqual(len(h2_out), 5)  # 未超限主机原样保留
        self.assertLessEqual(len(h1_out), 362)

        # 验证桶 0 均值（base = 1700000000, 1700000000 % 240 == 80，前 5 个点落在桶 7083333，后 3 个点落在下一桶）
        # 挑一个完整落在单桶的区间核对：按实际桶键分组比对首个完整 ok 桶
        first_b = int(rows[0]["t"] // 240)
        b0_pts = [p for p in rows[:8] if int(p["t"] // 240) == first_b]
        agg0 = h1_out[0]
        self.assertEqual(agg0["t"], b0_pts[-1]["t"])
        self.assertTrue(agg0["ok"])
        self.assertEqual(agg0["util"], [
            round(sum(p["util"][0] for p in b0_pts) / len(b0_pts), 1),
            round(sum(p["util"][1] for p in b0_pts) / len(b0_pts), 1),
        ])
        self.assertEqual(agg0["cpu_pct"], round(sum(p["cpu_pct"] for p in b0_pts) / len(b0_pts), 1))
        self.assertEqual(agg0["ram"], int(round(sum(p["ram"] for p in b0_pts) / len(b0_pts))))
        self.assertEqual(agg0["disk"]["/tmp"], round(sum(p["disk"]["/tmp"] for p in b0_pts) / len(b0_pts), 1))

        # 验证全掉线桶保留了 ok=False 断档点
        down_pts = [x for x in h1_out if x.get("ok") is False]
        self.assertTrue(len(down_pts) >= 1)
        self.assertEqual(set(down_pts[0].keys()), {"t", "host", "ok"})

        # 验证最新 1 条原始采样精确保留在末尾
        self.assertEqual(h1_out[-1]["t"], t_now)
        self.assertEqual(h1_out[-1]["util"], [99.9, 88.8])
        self.assertEqual(h1_out[-1]["ram"], 12345)

    def test_history_keeps_raw_disk_file_and_writes_history_step(self):
        """_history() 保持 history.jsonl 原盘点数不变，同时在 snap 中写入降采样结果与 history_step。"""
        with tempfile.TemporaryDirectory() as td:
            hist_path = Path(td) / "history.jsonl"
            t_now = 1700086400
            hist = [{"t": t_now - (400 - i) * 30, "host": "h1", "ok": True, "busy": [50.0], "cpu_pct": 20.0}
                    for i in range(401)]
            snap: dict = {"hosts": [{"id": "h1"}]}
            state: dict = {}
            cfg = {"interval": 30, "history_hours": 24 * 30}
            C._history(cfg, snap, state, hist, hist_path, t_now)

            # 原盘 history.jsonl 保留全部 401 条
            raw_disk = ST.load_rows(hist_path)
            self.assertEqual(len(raw_disk), 401)
            # 快照 history 已降采样并带 history_step=240
            self.assertEqual(snap.get("history_step"), 240)
            self.assertLess(len(snap["history"]), 100)
            self.assertEqual(snap["history"][-1]["t"], t_now)


if __name__ == "__main__":
    unittest.main()

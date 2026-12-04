"""records.py 缓存与单遍项目事件分桶、collect._downsample_history() 保真降采样测试（#504）。"""
from collections import Counter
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
from labmon import config as CF  # noqa: E402
from labmon import projects as PJ  # noqa: E402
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
        with ST._ROWS_CACHE_LOCK:
            ST._ROWS_CACHE.clear()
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

        with mock.patch.object(ST, "_read_jsonl_from", wraps=ST._read_jsonl_from) as spy:
            r1 = RC.records()
            self.assertEqual(spy.call_count, 2)  # events.jsonl + hostlog/h1.jsonl
            self.assertTrue(all((c.args[1] if len(c.args) > 1 else c.kwargs.get("offset", 0)) == 0 for c in spy.call_args_list))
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

            # 追加写入后走增量 seek 追读（offset > 0），不重读前缀
            RC.log_events([{"kind": "lease", "host": "h1", "msg": "租期提醒"}], t=t0 + 10)
            r4 = RC.records(cat="lease")
            self.assertEqual(spy.call_count, 3)  # 仅 events.jsonl 增量追读
            inc_call = spy.call_args_list[-1]
            inc_off = inc_call.args[1] if len(inc_call.args) > 1 else inc_call.kwargs.get("offset", 0)
            self.assertGreater(inc_off, 0)
            self.assertEqual([x["msg"] for x in r4], ["租期提醒"])

            # 原子替换 hostlog（换 inode）后立即失效走全量重读（offset == 0）
            _write_jsonl(hl_file, [
                {"t": t0 + 3, "kind": "start", "project": "p1", "msg": "开始"},
                {"t": t0 + 12, "kind": "done", "project": "p1", "msg": "完成"},
            ])
            r5 = RC.records(host="h1", cat="queue")
            self.assertEqual(spy.call_count, 4)  # 仅 hostlog/h1.jsonl 全量重读
            rep_call = spy.call_args_list[-1]
            rep_off = rep_call.args[1] if len(rep_call.args) > 1 else rep_call.kwargs.get("offset", 0)
            self.assertEqual(rep_off, 0)
            self.assertEqual([x["kind"] for x in r5], ["done", "start"])

            # 删除文件后清缓存并返回空
            ev_file.unlink()
            hl_file.unlink()
            self.assertEqual(RC.records(), [])

    def test_incremental_seek_half_line_rewrite_truncate_and_triage(self):
        """#509：验证同 inode 尾部追加不重读前缀、半行保护、同大小改写失效、截断重读、换 inode 失效与 triage 增量更新。"""
        t0 = 1700000500
        ev_file = ST.state_dir() / "events.jsonl"
        line1 = json.dumps({"t": t0, "kind": "report", "report_id": "R-10", "reporter": "amy", "msg": "R-10 · amy：卡顿"}, ensure_ascii=False) + "\n"
        line2 = json.dumps({"t": t0 + 1, "kind": "lease", "host": "h1", "msg": "租期提示"}, ensure_ascii=False) + "\n"
        ev_file.parent.mkdir(parents=True, exist_ok=True)
        ev_file.write_bytes((line1 + line2).encode("utf-8"))
        init_size = ev_file.stat().st_size

        # 首次冷读：全量读取
        rows1 = ST.cached_rows(ev_file)
        self.assertEqual(len(rows1), 2)
        self.assertEqual(ST._ROWS_CACHE[str(ev_file)][1], init_size)

        # 1. 同 inode 尾部追加：验证确实从 init_size 起 seek，返回块长度仅等于新增字节
        line3 = json.dumps({"t": t0 + 2, "kind": "config", "host": "h1", "msg": "改配置"}, ensure_ascii=False) + "\n"
        line3_b = line3.encode("utf-8")
        with open(ev_file, "ab") as f:
            f.write(line3_b)

        seen_chunks: list[tuple[int, int]] = []
        orig_read = ST._read_jsonl_from

        def spy_read(path, offset=0, expect_ino=None):
            sig, chunk, stable = orig_read(path, offset, expect_ino)
            seen_chunks.append((offset, len(chunk) if chunk is not None else -1))
            return sig, chunk, stable

        with mock.patch.object(ST, "_read_jsonl_from", side_effect=spy_read):
            rows2 = ST.cached_rows(ev_file)
        self.assertEqual(len(rows2), 3)
        self.assertEqual(rows2[-1]["msg"], "改配置")
        self.assertEqual(seen_chunks, [(init_size, len(line3_b))])

        # 2. 半行保护：写入不带 \n 的半截 JSON，offset 必须停在最后一个 \n 处；补齐后完整解析且不重复
        size_before_half = ev_file.stat().st_size
        full_line4 = json.dumps({"t": t0 + 3, "kind": "lease", "host": "h2", "msg": "半行测试"}, ensure_ascii=False) + "\n"
        full_line4_b = full_line4.encode("utf-8")
        half1, half2 = full_line4_b[:18], full_line4_b[18:]
        with open(ev_file, "ab") as f:
            f.write(half1)
        rows_half = ST.cached_rows(ev_file)
        self.assertEqual(len(rows_half), 3)
        self.assertEqual(ST._ROWS_CACHE[str(ev_file)][1], size_before_half)  # offset 未越过半行

        with open(ev_file, "ab") as f:
            f.write(half2)
        rows_done = ST.cached_rows(ev_file)
        self.assertEqual(len(rows_done), 4)
        self.assertEqual(rows_done[-1]["msg"], "半行测试")
        self.assertEqual(ST._ROWS_CACHE[str(ev_file)][1], size_before_half + len(full_line4_b))

        # 2b. 末尾无 \n 但本身是合法 JSON：当轮可读到，补写 \n + 下一行后不重复不丢失
        size_before_nonl = ev_file.stat().st_size
        line5_no_nl = json.dumps({"t": t0 + 4, "kind": "lease", "host": "h3", "msg": "无换行合法行"}, ensure_ascii=False).encode("utf-8")
        with open(ev_file, "ab") as f:
            f.write(line5_no_nl)
        rows_nonl = ST.cached_rows(ev_file)
        self.assertEqual(len(rows_nonl), 5)
        self.assertEqual(rows_nonl[-1]["msg"], "无换行合法行")
        self.assertEqual(ST._ROWS_CACHE[str(ev_file)][1], size_before_nonl)
        line6 = (json.dumps({"t": t0 + 5, "kind": "lease", "host": "h4", "msg": "紧接下一行"}, ensure_ascii=False) + "\n").encode("utf-8")
        with open(ev_file, "ab") as f:
            f.write(b"\n" + line6)
        rows_after_nonl = ST.cached_rows(ev_file)
        self.assertEqual([r["msg"] for r in rows_after_nonl[-2:]], ["无换行合法行", "紧接下一行"])
        self.assertEqual(len(rows_after_nonl), 6)

        # 3. _EVENTS_TRIAGE_CACHE：追加普通事件不重调 _collect_triage；追加 report_triage 正确刷新
        ev0 = RC._cached_events()
        self.assertIsNone(next(e for e in ev0 if e.get("report_id") == "R-10").get("triage"))
        with mock.patch.object(RC, "_collect_triage", wraps=RC._collect_triage) as spy_tri:
            RC.log_events([{"kind": "lease", "host": "h5", "msg": "普通追加"}], t=t0 + 6)
            ev1 = RC._cached_events()
            self.assertEqual(spy_tri.call_count, 0)  # O(Δ) 复用 latest，不重扫全量
            self.assertEqual(ev1[-1]["msg"], "普通追加")

            RC.log_events([{
                "kind": "report_triage", "report_id": "R-10", "reporter": "amy",
                "status": "accepted", "by": "boss", "issue": 509, "note": "已修复", "msg": "标为已采纳",
            }], t=t0 + 7)
            ev2 = RC._cached_events()
            self.assertEqual(spy_tri.call_count, 1)  # 新增含 report_triage，触发刷新
            rep = next(e for e in ev2 if e.get("kind") == "report" and e.get("report_id") == "R-10")
            self.assertEqual(rep["triage"]["status"], "accepted")
            self.assertEqual(rep["triage"]["issue"], 509)

        # 4. 同大小原地改写（ino 不变、size 不变、mtime_ns 变化）→ 触发全量重读
        raw_bytes = ev_file.read_bytes()
        replaced = raw_bytes.replace("普通追加".encode("utf-8"), "原地改写".encode("utf-8"))
        self.assertEqual(len(replaced), len(raw_bytes))
        old_mtime = ev_file.stat().st_mtime_ns
        with open(ev_file, "r+b") as f:
            f.seek(0)
            f.write(replaced)
        os.utime(ev_file, ns=(old_mtime, old_mtime + 1_000_000))
        rows_rw = RC._cached_rows(ev_file)
        self.assertTrue(any(r.get("msg") == "原地改写" for r in rows_rw))
        self.assertFalse(any(r.get("msg") == "普通追加" for r in rows_rw))

        # 5. 文件截断（size < cached_size）→ 触发全量重读
        with open(ev_file, "r+b") as f:
            f.truncate(len(line1.encode("utf-8")))
        rows_tr = RC._cached_rows(ev_file)
        self.assertEqual(len(rows_tr), 1)
        self.assertEqual(rows_tr[0]["report_id"], "R-10")

    def test_unstable_read_not_cached_in_events_triage_cache(self):
        """#509：f.read() 后、二次 fstat() 前发生并发追加（stable=False）时，_cached_events 不得缓存不完整结果。"""
        t0 = 1700000900
        ev_file = ST.state_dir() / "events.jsonl"
        line1 = (json.dumps({"t": t0, "kind": "lease", "host": "h1", "msg": "第一条"}, ensure_ascii=False) + "\n").encode("utf-8")
        line2 = (json.dumps({"t": t0 + 1, "kind": "lease", "host": "h1", "msg": "并发第二条"}, ensure_ascii=False) + "\n").encode("utf-8")
        ev_file.parent.mkdir(parents=True, exist_ok=True)
        ev_file.write_bytes(line1)

        orig_read = ST._read_jsonl_from
        injected = {"done": False}

        def racy_read(path, offset=0, expect_ino=None):
            if not injected["done"] and path == ev_file:
                injected["done"] = True
                # 模拟 f.read() 已读完 line1，在二次 fstat() 前并发追加了 line2 → 返回新 sig 但 chunk 只有 line1、stable=False
                with open(path, "ab") as f:
                    f.write(line2)
                sig_new = ST.file_sig(path)
                return sig_new, line1, False
            return orig_read(path, offset, expect_ino)

        with mock.patch.object(ST, "_read_jsonl_from", side_effect=racy_read):
            ev_racy = RC._cached_events()
            self.assertEqual([e["msg"] for e in ev_racy], ["第一条"])
            self.assertNotIn(str(ev_file), RC._EVENTS_TRIAGE_CACHE)
            # 紧接着下一次正常读取必须读到完整两条，不被旧结果污染
            ev_next = RC._cached_events()
            self.assertEqual([e["msg"] for e in ev_next], ["第一条", "并发第二条"])
            self.assertIn(str(ev_file), RC._EVENTS_TRIAGE_CACHE)

    def test_project_host_events_carry_open_states_across_window(self):
        """#509：carry_since < since 时，保留窗口前仍未闭合/未过期的掉线与临时指令起点，丢弃已闭合/已过期/普通旧事件。"""
        now = 1700500000
        since = now - 2 * 86400
        carry_since = now - 30 * 86400
        ev_file = ST.state_dir() / "events.jsonl"
        _write_jsonl(ev_file, [
            # 5 天前的普通事件：不应被带入 2 天窗口
            {"t": now - 5 * 86400, "kind": "lease", "host": "h1", "msg": "旧租期"},
            # h1：6 天前掉线、4 天前恢复（已闭合）→ 不保留
            {"t": now - 6 * 86400, "kind": "host_down", "host": "h1", "msg": "h1 已恢复掉线"},
            {"t": now - 4 * 86400, "kind": "host_up", "host": "h1", "msg": "h1 恢复"},
            # h2：5 天前掉线至今未恢复（未闭合）→ 保留
            {"t": now - 5 * 86400, "kind": "host_down", "host": "h2", "msg": "h2 持续掉线"},
            # 全局暂停 p1：4 天前下达且无 until（持续生效）→ 保留
            {"t": now - 4 * 86400, "kind": "override", "okind": "pause", "target": "p1", "act": "add", "msg": "全局暂停 p1"},
            # h1：5 天前 drain 但在 3 天前已过期（until <= since）→ 不保留
            {"t": now - 5 * 86400, "kind": "override", "okind": "drain", "host": "h1", "act": "add", "until": now - 3 * 86400, "msg": "已过期 drain"},
            # h1：4 天前 drain 且 until 在未来（持续生效）→ 保留
            {"t": now - 4 * 86400, "kind": "override", "okind": "drain", "host": "h1", "act": "add", "until": now + 3600, "msg": "持续 drain"},
            # 窗口内正常事件
            {"t": now - 3600, "kind": "config", "host": "h1", "msg": "窗口内改配置"},
        ])
        got = RC.project_host_events("p1", ["h1", "h2"], since, carry_since=carry_since)
        self.assertEqual([e["msg"] for e in got["h1"]], ["持续 drain", "全局暂停 p1", "窗口内改配置"])
        self.assertEqual([e["msg"] for e in got["h2"]], ["h2 持续掉线", "全局暂停 p1"])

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
        orig_read = ST._read_jsonl_from

        def tracking_read(p, offset=0, expect_ino=None):
            read_paths.append(Path(p).name)
            return orig_read(p, offset, expect_ino)

        with mock.patch.object(ST, "_read_jsonl_from", side_effect=tracking_read):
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


class SinglePassRecordsAndLayerCachesTest(unittest.TestCase):
    """#518：单遍 records(out_cats=...) 等价性、top-K 排序稳定性与 state/config/projects 热文件缓存回归。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._old_state = os.environ.get("LABMON_STATE")
        self._old_hosts = os.environ.get("LABMON_HOSTS")
        os.environ["LABMON_STATE"] = self.tmp.name
        os.environ["LABMON_HOSTS"] = str(Path(self.tmp.name) / "hosts.toml")
        with ST._ROWS_CACHE_LOCK:
            ST._ROWS_CACHE.clear()
            RC._EVENTS_TRIAGE_CACHE.clear()

    def tearDown(self):
        if self._old_state is None:
            os.environ.pop("LABMON_STATE", None)
        else:
            os.environ["LABMON_STATE"] = self._old_state
        if self._old_hosts is None:
            os.environ.pop("LABMON_HOSTS", None)
        else:
            os.environ["LABMON_HOSTS"] = self._old_hosts
        self.tmp.cleanup()

    def test_records_single_pass_out_cats_and_topk_stability(self):
        t0 = 1700010000
        _write_jsonl(ST.state_dir() / "events.jsonl", [
            {"t": t0 + 1, "kind": "lease", "host": "h1", "msg": "租期1"},
            {"t": t0 + 5, "kind": "report", "report_id": "R-1", "reporter": "amy", "msg": "报告1"},
            {"t": t0 + 5, "kind": "config", "host": "h1", "msg": "配置同秒A"},
            {"t": t0 + 5, "kind": "config", "host": "h1", "msg": "配置同秒B"},
            {"t": t0 + 9, "kind": "host_down", "host": "h2", "msg": "掉线"},
        ])
        _write_jsonl(ST.state_dir() / "hostlog" / "h1.jsonl", [
            {"t": t0 + 2, "kind": "start", "project": "p1", "msg": "启动1"},
            {"t": t0 + 5, "kind": "done", "project": "p1", "msg": "完成同秒"},
            {"t": t0 + 8, "kind": "failed", "project": "p1", "msg": "失败"},
        ])
        # 1) out_cats 与独立全量扫描等价（含 cat="report" + before + limit 组合）
        cats = Counter()
        rows = RC.records(cat="report", before=t0 + 8, limit=5, out_cats=cats)
        ref_rows = RC.records(cat="report", before=t0 + 8, limit=5)
        ref_cats = Counter(RC.cat_of(e.get("kind")) for e in RC.records())
        self.assertEqual(rows, ref_rows)
        self.assertEqual(cats, ref_cats)
        self.assertEqual(cats["queue"], 3)  # cat="report" 时仍扫描 hostlog 以准确统计 out_cats

        # 2) top-K 最小堆严格保持同秒稳定顺序（与全量切片逐条一致）
        full = RC.records()
        for lim in (1, 2, 3, 4, 5, 6, 8):
            self.assertEqual(RC.records(limit=lim), full[:lim], f"limit={lim}")

    def test_snapshot_toml_projects_file_sig_cache_and_isolation(self):
        # 1) state.snapshot() 缓存命中、防顶层污染、写盘失效与切 LABMON_STATE 隔离
        snap_path = ST.state_dir() / "snapshot.json"
        ST.save_json(snap_path, {"generated": 100, "hosts": []})
        self.assertNotIn(": ", snap_path.read_text(encoding="utf-8"))  # 紧凑 JSON
        with mock.patch.object(ST, "load_json", wraps=ST.load_json) as spy_load:
            s1 = ST.snapshot()
            s2 = ST.snapshot()
            self.assertEqual(spy_load.call_count, 1)
            s1["archived"] = [{"id": "polluted"}]
            self.assertNotIn("archived", ST.snapshot())
            ST.save_json(snap_path, {"generated": 200, "hosts": []})
            self.assertEqual(ST.snapshot()["generated"], 200)
            self.assertEqual(spy_load.call_count, 2)

        # 2) config._read_toml() 与 pools() 缓存命中、深克隆防污染与更新失效
        hf = Path(os.environ["LABMON_HOSTS"])
        ST.write_atomic(hf, '[[hosts]]\nid = "h1"\nssh = "u@203.0.113.10"\nworker_home = "/data/labmon"\n'
                            '[pools.p1]\nhosts = ["h1"]\nmembers = ["alice"]\n')
        d1 = CF._read_toml(hf)
        d1["hosts"].append({"id": "evil"})
        d2 = CF._read_toml(hf)
        self.assertEqual([h["id"] for h in d2["hosts"]], ["h1"])
        p1 = CF.pools()
        p1["p1"]["members"].append("mallory")
        self.assertEqual(CF.pools()["p1"]["members"], ["alice"])
        ST.write_atomic(hf, '[[hosts]]\nid = "h1"\nssh = "u@203.0.113.10"\nworker_home = "/data/labmon"\n'
                            '[pools.p1]\nhosts = ["h1"]\nmembers = ["alice", "bob"]\n')
        self.assertEqual(CF.pools()["p1"]["members"], ["alice", "bob"])
        # #628：整份原子替换得到新 inode，改前改后大小相同、修改时刻也相同（同一时间戳粒度里连改）也立即生效
        pinned = hf.stat().st_mtime_ns
        for members in ('["carol", "dave"]', '["erin", "fred"]'):
            ST.write_atomic(hf, '[[hosts]]\nid = "h1"\nssh = "u@203.0.113.10"\nworker_home = "/data/labmon"\n'
                                f'[pools.p1]\nhosts = ["h1"]\nmembers = {members}\n')
            os.utime(hf, ns=(pinned, pinned))
            self.assertEqual(CF._read_toml(hf)["pools"]["p1"]["members"], json.loads(members))
            self.assertEqual(CF.pools()["p1"]["members"], json.loads(members))

        # 3) projects.registered() / meta() / archived() / archived_rows() 缓存命中、防污染与动态变更失效
        pdir = PJ.root() / "proj-a"
        ST.write_atomic(pdir / "monitor.toml", 'id = "proj-a"\n')
        ST.save_json(pdir / "meta.json", {"since": 100, "owner": "alice", "compute": ["h1"]})
        self.assertEqual(PJ.registered(), ["proj-a"])
        m1 = PJ.meta("proj-a")
        m1["compute"].append("evil")
        self.assertEqual(PJ.meta("proj-a")["compute"], ["h1"])
        # 新增项目与改 meta.json 均立即反映
        pdir2 = PJ.root() / "proj-b"
        ST.write_atomic(pdir2 / "monitor.toml", 'id = "proj-b"\n')
        ST.save_json(pdir2 / "meta.json", {"since": 50, "owner": "bob"})
        self.assertEqual(PJ.registered(), ["proj-b", "proj-a"])
        # archived() 与 archived_rows() 防原地修改
        ST.save_json(PJ._file(), {"archived": {"proj-a": {"id": "proj-a", "t": 100}}})
        a1 = PJ.archived()
        a1["injected"] = {"id": "injected", "t": 999}
        self.assertNotIn("injected", PJ.archived())
        rows = PJ.archived_rows()
        rows[0]["id"] = "mutated"
        self.assertEqual(PJ.archived_rows()[0]["id"], "proj-a")

    def test_records_sig_tracks_events_hostlog_and_state_dir(self):
        """#524：records_sig 跟踪 events.jsonl、hostlog/*.jsonl 变更，且跨 LABMON_STATE 路径隔离。"""
        s0 = RC.records_sig()
        self.assertEqual(s0, RC.records_sig())
        RC.log_events([{"kind": "config", "msg": "ev1"}], t=1700000100)
        s1 = RC.records_sig()
        self.assertNotEqual(s1, s0)
        hl_dir = ST.state_dir() / "hostlog"
        hl_dir.mkdir(parents=True, exist_ok=True)
        ST.append_row(hl_dir / "h1.jsonl", {"t": 1700000200, "kind": "start", "msg": "j1"}, RC.EVENT_KEEP_S, 1700000200)
        s2 = RC.records_sig()
        self.assertNotEqual(s2, s1)
        ST.append_row(hl_dir / "h2.jsonl", {"t": 1700000300, "kind": "done", "msg": "j2"}, RC.EVENT_KEEP_S, 1700000300)
        s3 = RC.records_sig()
        self.assertNotEqual(s3, s2)
        with tempfile.TemporaryDirectory() as other_td, mock.patch.dict(os.environ, {"LABMON_STATE": other_td}):
            self.assertNotEqual(RC.records_sig(), s3)


class StateCacheBudgetAndRecordsTriage530Test(unittest.TestCase):
    """#530：state.iter_rows / read_rows_since、_ROWS_CACHE 字节预算与 key intern、records 轻量 triage 增量等价性回归。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._env = mock.patch.dict(os.environ, {
            "LABMON_STATE": self.tmp.name,
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
            "LABMON_LAN": "off",
        })
        self._env.start()
        with ST._ROWS_CACHE_LOCK:
            ST._ROWS_CACHE.clear()
            RC._EVENTS_TRIAGE_CACHE.clear()

    def tearDown(self):
        with ST._ROWS_CACHE_LOCK:
            ST._ROWS_CACHE.clear()
            RC._EVENTS_TRIAGE_CACHE.clear()
        self._env.stop()
        self.tmp.cleanup()

    def test_iter_rows_and_read_rows_since_boundaries(self):
        """iter_rows 与 read_rows_since：空/缺失文件、小文件、跨 64 KiB 块与中文多字节 UTF-8、超长单行、半行、坏行、乱序缓冲与早停。"""
        base = Path(self.tmp.name)
        missing = base / "missing.jsonl"
        self.assertEqual(list(ST.iter_rows(missing)), [])
        self.assertEqual(ST.read_rows_since(missing, 0), [])

        empty = base / "empty.jsonl"
        empty.write_bytes(b"")
        self.assertEqual(list(ST.iter_rows(empty)), [])
        self.assertEqual(ST.read_rows_since(empty, 0), [])

        # 小文件（<= 64 KiB）：含坏行、末尾无换行、中文
        small = base / "small.jsonl"
        small.write_bytes(
            (json.dumps({"t": 100, "msg": "旧中文"}, ensure_ascii=False) + "\n"
             + "{bad json\n"
             + json.dumps({"t": 200, "msg": "新中文"}, ensure_ascii=False)).encode("utf-8")
        )
        self.assertEqual([r["t"] for r in ST.iter_rows(small)], [100, 200])
        self.assertEqual([r["msg"] for r in ST.read_rows_since(small, 150)], ["新中文"])

        # 大文件（> 200 KiB，跨越多个 64 KiB 块）：含多字节中文、中间坏行、乱序窗口与末尾半截坏行
        big = base / "big.jsonl"
        lines: list[bytes] = []
        t0 = 1_700_000_000
        # 前 2000 行（旧数据，超过 200 KiB）
        for i in range(2000):
            lines.append((json.dumps({"t": t0 + i * 10, "msg": f"历史记录-{i}-中文填充" + "测" * 20}, ensure_ascii=False) + "\n").encode("utf-8"))
        # 边界窗口与乱序测试：since = t0 + 20000，slack = 100
        # 19990 落在 [since - slack, since)，之后出现乱序 20020，再 19950，再 20050
        lines.append((json.dumps({"t": t0 + 19990, "msg": "边界前"}, ensure_ascii=False) + "\n").encode("utf-8"))
        lines.append(b"corrupted-mid-line\n")
        lines.append((json.dumps({"t": t0 + 20020, "msg": "乱序命中-中文字"}, ensure_ascii=False) + "\n").encode("utf-8"))
        lines.append((json.dumps({"t": t0 + 19950, "msg": "乱序窗口内早于since"}, ensure_ascii=False) + "\n").encode("utf-8"))
        lines.append((json.dumps({"t": t0 + 20050, "msg": "最新记录"}, ensure_ascii=False) + "\n").encode("utf-8"))
        # 末尾半截未闭合 JSON
        lines.append(b'{"t": 1700099999, "msg": "half')
        big.write_bytes(b"".join(lines))
        self.assertGreater(big.stat().st_size, 200 * 1024)

        got = ST.read_rows_since(big, t0 + 20000, ts_key="t", slack=100.0)
        self.assertEqual([r["t"] for r in got], [t0 + 20020, t0 + 20050])
        self.assertEqual([r["msg"] for r in got], ["乱序命中-中文字", "最新记录"])

        # 验证确实早停：只扫描末尾若干块，未读取到文件最开头（t0 + 0）
        # 放一条早于 cutoff 的正常数据，再在最前头放一条时间戳很大的伪数据，若早停生效则绝不会扫到文件头
        early_check = base / "early.jsonl"
        head_trap = (json.dumps({"t": t0 + 999999, "msg": "头陷阱"}) + "\n").encode("utf-8")
        mid_old = b"".join(
            (json.dumps({"t": t0 + i, "pad": "x" * 100}) + "\n").encode("utf-8")
            for i in range(1200)
        )
        tail_new = (json.dumps({"t": t0 + 20000, "msg": "尾部新行"}) + "\n").encode("utf-8")
        early_check.write_bytes(head_trap + mid_old + tail_new)
        got_early = ST.read_rows_since(early_check, t0 + 19000, ts_key="t", slack=300.0)
        self.assertEqual([r["msg"] for r in got_early], ["尾部新行"])

        # 自定义 ts_key="h" + 单行超 64 KiB 拼接
        long_line_file = base / "hours_long.jsonl"
        big_payload = "汉" * 30000  # 约 90 KiB 单行
        long_line_file.write_bytes(
            (json.dumps({"h": 1000, "v": "old"}) + "\n"
             + json.dumps({"h": 5000, "v": big_payload}, ensure_ascii=False) + "\n").encode("utf-8")
        )
        got_long = ST.read_rows_since(long_line_file, 4000, ts_key="h", slack=500.0)
        self.assertEqual(len(got_long), 1)
        self.assertEqual(got_long[0]["v"], big_payload)

    def test_rows_cache_byte_budget_eviction_and_key_intern(self):
        """#530：_ROWS_CACHE 严格受原始文件字节预算约束（单文件超预算不入缓存、多文件超总预算 LRU 淘汰），且顶层 key 经 sys.intern。"""
        import sys

        self.assertEqual(ST._SNAP_CACHE_MAX, 16)
        self.assertEqual(ST._ROWS_CACHE_MAX, 48)
        self.assertEqual(ST._ROWS_CACHE_MAX_BYTES, 16 * 1024 * 1024)

        base = Path(self.tmp.name)
        f1 = base / "f1.jsonl"
        f2 = base / "f2.jsonl"
        f3 = base / "f3.jsonl"
        f_big = base / "f_big.jsonl"
        row_text = json.dumps({"t": 1700000000, "kind": "lease", "msg": "x" * 200}) + "\n"
        f1.write_text(row_text * 6, encoding="utf-8")   # ~1.5 KiB
        f2.write_text(row_text * 6, encoding="utf-8")   # ~1.5 KiB
        f3.write_text(row_text * 6, encoding="utf-8")   # ~1.5 KiB
        f_big.write_text(row_text * 25, encoding="utf-8")  # ~6 KiB

        with mock.patch.object(ST, "_ROWS_CACHE_MAX_BYTES", 3500):
            r1 = ST.cached_rows(f1)
            self.assertEqual(len(r1), 6)
            # 顶层字典键均已 sys.intern
            for k in r1[0]:
                self.assertIs(k, sys.intern(k))
            ST.cached_rows(f2)
            with ST._ROWS_CACHE_LOCK:
                self.assertIn(str(f1), ST._ROWS_CACHE)
                self.assertIn(str(f2), ST._ROWS_CACHE)
                self.assertLessEqual(sum(v[0][2] for v in ST._ROWS_CACHE.values()), 3500)

            # 写入 f3 超过 3500 字节预算 → 最老的 f1 被 LRU 淘汰
            ST.cached_rows(f3)
            with ST._ROWS_CACHE_LOCK:
                self.assertNotIn(str(f1), ST._ROWS_CACHE)
                self.assertIn(str(f2), ST._ROWS_CACHE)
                self.assertIn(str(f3), ST._ROWS_CACHE)
                self.assertLessEqual(sum(v[0][2] for v in ST._ROWS_CACHE.values()), 3500)

            # 单文件超过 _ROWS_CACHE_MAX_BYTES：照常返回完整行，但不塞入 _ROWS_CACHE，且不驱逐已有热文件
            rbig = ST.cached_rows(f_big)
            self.assertEqual(len(rbig), 25)
            with ST._ROWS_CACHE_LOCK:
                self.assertNotIn(str(f_big), ST._ROWS_CACHE)
                self.assertIn(str(f3), ST._ROWS_CACHE)

    def test_events_triage_cache_lightweight_no_duplicate_copy_and_search(self):
        """#530：_EVENTS_TRIAGE_CACHE 仅缓存轻量 latest_triage 映射不复制整份 events.jsonl，且 records() 检索与挂载 triage 等价。"""
        t0 = 1700100000
        ev_file = ST.state_dir() / "events.jsonl"
        RC.log_events([
            {"kind": "report", "report_id": "R-530", "reporter": "amy", "msg": "R-530 · amy：内存上涨", "detail": "证据"},
            {"kind": "lease", "host": "h1", "msg": "普通事件1"},
        ], t=t0)

        rows0 = RC.records(cat="report")
        self.assertEqual(len(rows0), 1)
        self.assertIsNone(rows0[0].get("triage"))
        with ST._ROWS_CACHE_LOCK:
            entry = RC._EVENTS_TRIAGE_CACHE[str(ev_file)]
            # 缓存结构仅 4 元组 (sig, base_len, base_latest, all_latest)，不含整份事件元组副本
            self.assertEqual(len(entry), 4)
            self.assertIsInstance(entry[2], dict)
            self.assertIsInstance(entry[3], dict)

        # 追加普通事件：0 次调用 _collect_triage
        with mock.patch.object(RC, "_collect_triage", wraps=RC._collect_triage) as spy_tri:
            RC.log_events([{"kind": "lease", "host": "h2", "msg": "普通事件2"}], t=t0 + 10)
            self.assertEqual(len(RC.records()), 3)
            self.assertEqual(spy_tri.call_count, 0)

            # 追加 report_triage：增量 O(Δ) 仅传入新增片段给 _collect_triage
            seen_lens: list[int] = []
            orig_collect = RC._collect_triage

            def spy_len(evs):
                seen_lens.append(len(evs))
                return orig_collect(evs)

            with mock.patch.object(RC, "_collect_triage", side_effect=spy_len):
                RC.log_events([{
                    "kind": "report_triage", "report_id": "R-530", "reporter": "amy",
                    "status": "accepted", "by": "boss", "issue": 530, "note": "缓存预算修复", "msg": "已采纳",
                }], t=t0 + 20)
                hit_q = RC.records(q="缓存预算修复 #530")
            self.assertEqual(seen_lens, [1], f"增量 triage 应仅扫描新增 1 行，实际 {seen_lens}")
            self.assertEqual(len(hit_q), 1)
            self.assertEqual(hit_q[0]["report_id"], "R-530")
            self.assertEqual(hit_q[0]["triage"]["status"], "accepted")
            self.assertEqual(hit_q[0]["triage"]["issue"], 530)

            # 修改返回 dict 的 triage 不得污染缓存
            hit_q[0]["triage"]["note"] = "被污染"
            hit_q2 = RC.records(cat="report")
            self.assertEqual(hit_q2[0]["triage"]["note"], "缓存预算修复")


if __name__ == "__main__":
    unittest.main()

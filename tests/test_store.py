"""内置 SQLite（WAL）混合存储专项测试（#511）：
覆盖 Schema/WAL/复合索引查询计划、历史 JSONL 一次性无损迁移与崩溃幂等、
高并发读写与唯一键去重、流式 2 路归并/多用户双序防串缓存、
sqlite3.backup() 在线一致冷备与恢复（含坏库拦截与旧纯 JSONL 冷备自动迁移）、
Windows 句柄释放及 Python 3.8 worker 兼容红线。
"""
from __future__ import annotations

import ast
from collections import Counter
import io
import json
import os
import shutil
import sqlite3
import tarfile
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

import sys

_TESTS_DIR = str(Path(__file__).resolve().parent)
if _TESTS_DIR not in sys.path:
    sys.path.insert(0, _TESTS_DIR)
import fixtures  # noqa: E402

from labmon import backup as BK  # noqa: E402
from labmon import collect as C  # noqa: E402
from labmon import config as CF  # noqa: E402
from labmon import overview as O  # noqa: E402
from labmon import projects as PJ  # noqa: E402
from labmon import queuectl as Q  # noqa: E402
from labmon import records as RC  # noqa: E402
from labmon import serve as S  # noqa: E402
from labmon import state as ST  # noqa: E402
from labmon import store as DB  # noqa: E402
from labmon import users as U  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


def _write_jsonl(path: Path, rows: list[dict], *, trailing_garbage: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows) + trailing_garbage
    path.write_text(text, encoding="utf-8")


def _explain(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> str:
    rows = conn.execute(f"EXPLAIN QUERY PLAN {sql}", params).fetchall()
    return " | ".join(str(r[3]) for r in rows)


class _IsolatedStoreCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.d = Path(self.tmp.name)
        self.hosts_file = self.d / "hosts.toml"
        self.hosts_file.write_text(
            '[[hosts]]\nid = "h1"\nlabel = "主机一"\nssh = "u@203.0.113.10"\nworker_home = "/data/labmon"\n'
            '[[hosts]]\nid = "h2"\nlabel = "主机二"\nssh = "u@203.0.113.11"\nworker_home = "/data/labmon"\n',
            encoding="utf-8",
        )
        self._env = mock.patch.dict(os.environ, {
            "LABMON_STATE": str(self.d / "state"),
            "LABMON_HOSTS": str(self.hosts_file),
            "LABMON_NO_NOTIFY": "1",
            "LABMON_NO_KEYCHAIN": "1",
            "LABMON_LAN": "off",
        })
        self._env.start()

    def tearDown(self):
        DB.close_all()
        self._env.stop()
        # 严检 Windows 环境下 SQLite 连接已彻底关闭，零句柄残留可干净清理临时目录
        self.tmp.cleanup()


class StoreSchemaAndIndexPlanTest(_IsolatedStoreCase):
    """Schema、WAL 模式、复合索引命中（EXPLAIN QUERY PLAN）与空目录零建库。"""

    def test_empty_state_does_not_create_db_and_stats_clean(self):
        self.assertFalse(DB.db_path().exists())
        st = DB.stats()
        self.assertFalse(st["exists"])
        self.assertEqual(st["rows"], {"events": 0, "hostlog": 0, "usage": 0, "history": 0})
        self.assertEqual(RC.records(), [])
        self.assertEqual(DB.query_usage(), [])
        self.assertEqual(DB.read_history("proj-none"), [])
        self.assertFalse(DB.db_path().exists(), "只读空库不得凭空创建 labmon.db")

    def test_wal_mode_foreign_keys_and_composite_index_plans(self):
        now = 1_750_000_000.0
        RC.log_events([
            {"kind": "report", "report_id": "R-1", "reporter": "amy", "msg": "报告1"},
            {"kind": "report_triage", "report_id": "R-1", "status": "accepted", "by": "boss", "msg": "已采纳"},
            {"kind": "config", "hosts": ["h1", "h2"], "who": "boss", "msg": "改配置"},
            {"kind": "override", "okind": "pause", "target": "p1", "act": "add", "msg": "全局暂停"},
            {"kind": "session_notify", "to": "amy", "project": "p1", "sent": True, "msg": "已通知"},
        ], t=now)
        DB.keep_hostlog("h1", [{"t": now - 10, "kind": "wait", "project": "p1", "msg": "等卡"}], t=now, keep_s=86400)
        DB.keep_usage("h1", [
            {"s": now - 300, "t": now - 60, "n": "j1", "p": "p1", "root": "/r", "queue": "q.txt", "g": ["G0"], "gi": [0], "st": "done", "u": 85.0},
            {"s": now - 200, "t": now - 30, "n": "c1", "p": "p2", "root": "ephemeral/c1", "queue": "__ephemeral__", "g": ["G0"], "gi": [0], "st": "done"},
        ], keep_s=86400 * 30, t=now)
        DB.append_history("p1", [{"t": now - 120, "host": "h1", "ok": True, "util": [60.0]}], keep_s=86400, t=now)

        st = DB.stats()
        self.assertTrue(st["exists"])
        self.assertEqual(st["journal_mode"], "wal")
        self.assertEqual(st["rows"], {"events": 5, "hostlog": 1, "usage": 2, "history": 1})

        # 验证关键查询全部命中复合索引，无全表 SCAN；且 events / hostlog 不含固化派生列 cat
        conn = sqlite3.connect(str(DB.db_path()))
        try:
            self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "wal")
            ev_cols = {r[1] for r in conn.execute("PRAGMA table_info(events)").fetchall()}
            hl_cols = {r[1] for r in conn.execute("PRAGMA table_info(hostlog)").fetchall()}
            self.assertNotIn("cat", ev_cols, "events 表不得写入固化派生列 cat")
            self.assertNotIn("cat", hl_cols, "hostlog 表不得写入固化派生列 cat")
            checks = [
                ("SELECT payload FROM events WHERE t >= ? ORDER BY t DESC, id DESC LIMIT 10", (now - 3600,), "idx_events_t"),
                ("SELECT payload FROM events WHERE kind IN ('report') AND t >= ? ORDER BY t DESC, id DESC", (now - 3600,), "idx_events_kind_t"),
                ("SELECT payload FROM events WHERE kind = 'report' AND report_id = ? ORDER BY id DESC LIMIT 1", ("R-1",), "idx_events_report_id"),
                ("SELECT payload FROM events WHERE kind = 'session_notify' AND to_user = ? AND t >= ?", ("amy", now - 86400), "idx_events_to_user"),
                ("SELECT e.payload FROM event_hosts eh JOIN events e ON e.id = eh.event_id WHERE eh.host = ? AND eh.t >= ? ORDER BY eh.t DESC", ("h1", now - 3600), "idx_event_hosts_host_t"),
                ("SELECT payload FROM hostlog WHERE host = ? AND t >= ? ORDER BY t DESC, id DESC", ("h1", now - 3600), "idx_hostlog_host_t"),
                ("SELECT payload FROM hostlog WHERE kind IN ('wait') AND t >= ? ORDER BY t DESC, host DESC, id DESC", (now - 3600,), "idx_hostlog_kind_t"),
                ("SELECT host, payload FROM usage WHERE host = ? AND t >= ? ORDER BY t ASC", ("h1", now - 3600), "idx_usage_host_t"),
                ("SELECT host, payload FROM usage WHERE p = ? AND t >= ?", ("p1", now - 3600), "idx_usage_project_t"),
                ("SELECT DISTINCT p FROM usage WHERE queue = ? AND p IS NOT NULL", ("__ephemeral__",), "idx_usage_queue_t"),
                ("SELECT payload FROM history WHERE project = ? AND t >= ? ORDER BY t ASC, id ASC", ("p1", now - 3600), "idx_history_project_t"),
            ]
            for sql, params, expected_idx in checks:
                plan = _explain(conn, sql, params)
                self.assertIn(expected_idx, plan, f"查询未命中预期索引 {expected_idx}：{plan}\nSQL: {sql}")
        finally:
            conn.close()

    def test_dynamic_event_kinds_cat_filter_for_events_and_hostlog(self):
        """P2-1 回归：先写入未知 kind 到 events 与 hostlog，后续 EVENT_KINDS 新增映射归为 disk 时，
        cat='disk'（含与不含 out_cats）必须同时查出两条且与 out_cats 计数一致，cat='queue' 返回 0 条。"""
        now = 1_750_005_000.0
        RC.log_events([{"kind": "future_disk_ev", "host": "h1", "msg": "未来事件-events"}], t=now)
        DB.keep_hostlog("h1", [{"t": now - 5, "kind": "future_disk_ev", "msg": "未来事件-hostlog"}], t=now, keep_s=86400)

        # 未登记前：默认归入 queue
        self.assertEqual(len(RC.records(cat="queue")), 2)
        self.assertEqual(len(RC.records(cat="disk")), 0)

        # 后续版本 EVENT_KINDS 新增该 kind 映射为 disk
        with mock.patch.dict(RC.EVENT_KINDS, {"future_disk_ev": ("未来盘事件", "warn", "disk")}):
            cats: Counter = Counter()
            rows_with_cats = RC.records(cat="disk", out_cats=cats)
            rows_fast = RC.records(cat="disk")
            self.assertEqual(len(rows_with_cats), 2)
            self.assertEqual(cats["disk"], 2)
            self.assertEqual(len(rows_fast), 2, "不带 out_cats 的 SQLite 索引路径也必须命中动态新增的 disk 分类")
            self.assertEqual([r["msg"] for r in rows_fast], [r["msg"] for r in rows_with_cats])
            self.assertEqual(RC.records(cat="queue"), [], "重分类为 disk 后不得在 queue 分类残留")
            self.assertEqual(RC.records(cat="no_such_cat"), [])


class StoreMigrationTest(_IsolatedStoreCase):
    """一次性历史 JSONL 自动无损迁移、坏行容忍、崩溃幂等与 .migrated 回退副本。"""

    def test_migrate_all_four_tables_lossless_with_broken_lines_and_idempotency(self):
        now = 1_750_010_000.0
        ov = ST.state_dir()
        ev_file = ov / "events.jsonl"
        hl_h1 = ov / "hostlog" / "h1.jsonl"
        hl_h2 = ov / "hostlog" / "h2.jsonl"
        us_h1 = ov / "usage" / "h1.jsonl"
        hist_p1 = PJ.out_dir("p1") / ".labmon" / "history.jsonl"

        _write_jsonl(ev_file, [
            {"t": now - 100, "kind": "config", "hosts": ["h1", "h2"], "who": "boss", "msg": "双机改配置"},
            {"t": now - 90, "kind": "report", "report_id": "R-511", "reporter": "amy", "msg": "旧报告"},
            {"t": now - 80, "kind": "report_triage", "report_id": "R-511", "status": "accepted", "by": "boss", "msg": "已处理"},
        ], trailing_garbage='{"t": 1, "kind": "half_broken')
        _write_jsonl(hl_h1, [
            {"t": now - 70, "kind": "wait", "project": "p1", "msg": "h1等显存"},
            {"t": now - 70, "kind": "wait", "project": "p1", "msg": "h1等显存"},  # 重复行自动去重
        ], trailing_garbage="{bad json\n")
        _write_jsonl(hl_h2, [
            {"t": now - 60, "kind": "override", "project": "p2", "msg": "h2临时指令"},
        ])
        _write_jsonl(us_h1, [
            {"s": now - 500, "t": now - 400, "n": "j1", "p": "p1", "root": "/r", "queue": "q.txt", "g": ["G0"], "gi": [0], "st": "done", "u": 72.5},
            {"s": now - 300, "t": now - 200, "n": "slot1", "p": "p1", "root": None, "queue": None, "g": ["G0"], "gi": [0], "st": "done"},
            {"s": now - 300, "t": now - 200, "n": "slot1", "p": "p1", "root": None, "queue": None, "g": ["G0"], "gi": [0], "st": "done"},  # NULL 唯一键防重
        ], trailing_garbage='{"s": 1, "broken')
        _write_jsonl(hist_p1, [
            {"t": now - 180, "host": "__local__", "ok": True},
            {"t": now - 120, "host": "h1", "ok": True, "util": [55.0]},
            {"t": now - 60, "host": "h1", "ok": True, "util": [66.0]},
        ], trailing_garbage="{truncated")

        # 触发迁移：先测带 drop_host="__local__" 的 history 迁移，再测 migrate_all
        n_hist = DB.migrate_history("p1", legacy_path=hist_p1, drop_host="__local__")
        self.assertEqual(n_hist, 2)
        summary = DB.migrate_all()
        self.assertEqual(summary["events"], 3)
        self.assertEqual(summary["hostlog"], 2)  # h1 去重后 1 + h2 1
        self.assertEqual(summary["usage"], 2)    # j1 + slot1 去重后 1

        # 旧文件均已原地改名 *.migrated（保留回退备份）
        for p in (ev_file, hl_h1, hl_h2, us_h1, hist_p1):
            self.assertFalse(p.exists(), f"迁移后原文件应改名：{p}")
            self.assertTrue(Path(str(p) + ".migrated").is_file(), f"应保留 .migrated 回退副本：{p}")

        # 核对四表数据无损
        recs = RC.records()
        rep = next(e for e in recs if e.get("kind") == "report")
        self.assertEqual(rep["triage"]["status"], "accepted")
        self.assertEqual([e["msg"] for e in RC.records(host="h1")], ["h1等显存", "双机改配置"])
        us = DB.query_usage(hosts=["h1"])
        self.assertEqual([r["n"] for _, r in us], ["j1", "slot1"])
        self.assertEqual([r["host"] for r in DB.read_history("p1")], ["h1", "h1"])

        # 幂等复跑：再次调用返回 0
        self.assertEqual(DB.migrate_all(), {"events": 0, "hostlog": 0, "usage": 0, "history": 0})

        # 崩溃恢复幂等模拟：假设事务已 COMMIT 但进程在 rename 前崩溃（原文件仍留在原位、同 sig）
        mig_ev = Path(str(ev_file) + ".migrated")
        ev_file.write_bytes(mig_ev.read_bytes())
        # 复原相同 mtime_ns 与 size（模拟同一文件未被改名；即便 inode 变了，新 sig 仅在未写入 meta 时才迁移，先用真实同 stat 验证）
        st_m = mig_ev.stat()
        os.utime(ev_file, ns=(st_m.st_atime_ns, st_m.st_mtime_ns))
        # 直接模拟 meta 已记录当前 ev_file 的 sig（精确复现原文件未 rename 的崩溃现场）
        sig_cur = ST.file_sig(ev_file)
        with DB._write_tx(DB.db_path()) as conn:
            DB._save_migrated_meta(conn, "migrated:overview/events.jsonl", sig_cur, 3)
        self.assertEqual(DB.migrate_events(), 0)
        self.assertFalse(ev_file.exists(), "已记录 sig 的遗留文件应被补完成改名且绝不重复插入")
        self.assertEqual(DB.stats()["rows"]["events"], 3)


class StoreConcurrencyAndDedupTest(_IsolatedStoreCase):
    """WAL 多线程高并发读写无 SQLITE_BUSY、无丢写、唯一键防重与原子 replace_keys。"""

    def test_concurrent_wal_reads_and_writes_no_busy_no_loss(self):
        now = 1_750_020_000.0
        errors: list[Exception] = []
        stop_read = threading.Event()

        def writer(tid: int):
            try:
                for i in range(20):
                    ts = now + tid * 100 + i
                    RC.log_events([{"kind": "lease", "host": f"h{tid % 2 + 1}", "msg": f"w{tid}-{i}"}], t=ts)
                    DB.keep_hostlog(f"h{tid % 2 + 1}", [{"t": ts, "kind": "wait", "msg": f"hl{tid}-{i}"}], t=ts, keep_s=86400)
                    DB.keep_usage(f"h{tid % 2 + 1}", [
                        {"s": ts - 10, "t": ts, "n": f"job_{tid}_{i}", "p": f"p{tid % 2}", "root": "/r", "queue": "q.txt", "st": "done"},
                    ], keep_s=86400 * 30, t=ts)
                    DB.append_history(f"p{tid % 2}", [{"t": ts, "host": "h1", "ok": True, "util": [float(i)]}], keep_s=86400, t=ts)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        def reader():
            try:
                while not stop_read.is_set():
                    RC.records(limit=10)
                    DB.query_usage(since_t=now - 1000)
                    DB.read_history("p0", since=now - 1000)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        r_threads = [threading.Thread(target=reader) for _ in range(3)]
        w_threads = [threading.Thread(target=writer, args=(i,)) for i in range(6)]
        for th in r_threads + w_threads:
            th.start()
        for th in w_threads:
            th.join()
        stop_read.set()
        for th in r_threads:
            th.join()

        self.assertEqual(errors, [], f"WAL 并发读写出现异常：{errors}")
        st = DB.stats()["rows"]
        self.assertEqual(st["events"], 120)
        self.assertEqual(st["hostlog"], 120)
        self.assertEqual(st["usage"], 120)
        self.assertEqual(st["history"], 120)

    def test_usage_null_root_queue_dedup_and_atomic_replace_keys(self):
        now = 1_750_030_000.0
        # 1) 无 root / queue 的单元申请重复写入必须命中 UNIQUE(host, s, n, root, queue) 去重
        slot = {"s": now - 600, "t": now - 300, "n": "hold-1", "p": "p1", "root": None, "queue": None, "g": ["G0"], "st": "done"}
        DB.keep_usage("h1", [slot, dict(slot)], keep_s=86400, t=now)
        DB.keep_usage("h1", [dict(slot)], keep_s=86400, t=now)
        self.assertEqual(len(DB.query_usage(hosts=["h1"])), 1)

        # 2) 银行家舍入边界（.5 秒）：replace_keys 与 Python round(float(s)) 一致，原子替换 failed -> done
        s_half = 1_750_029_002.5
        DB.keep_usage("h1", [
            {"s": s_half, "t": now - 100, "n": "j_rec", "p": "p1", "root": "ephemeral/h1", "queue": "__ephemeral__", "st": "failed", "rc": "-1"},
        ], keep_s=86400, t=now)
        self.assertEqual(DB.query_usage(hosts=["h1"], project="p1")[-1][1]["rc"], "-1")
        DB.keep_usage(
            "h1",
            [{"s": s_half, "t": now, "n": "j_rec", "p": "p1", "root": "ephemeral/h1", "queue": "__ephemeral__", "st": "done", "rc": "0"}],
            keep_s=86400, t=now,
            replace_keys={(round(s_half), "j_rec", "ephemeral/h1", "__ephemeral__")},
        )
        rows = [r for _, r in DB.query_usage(hosts=["h1"], project="p1") if r["n"] == "j_rec"]
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["st"], rows[0]["rc"]), ("done", "0"))


class StoreQueryAndMultiUserCacheTest(_IsolatedStoreCase):
    """流式 2 路归并、occupancy 批量索引查询与多用户双序（admin->user / user->admin）防串缓存真实集成。"""

    def test_streaming_merge_tiebreak_and_early_stop(self):
        t0 = 1_750_040_000.0
        # 构造多条同秒 events 与 hostlog，验证同秒 hostlog(host DESC, id DESC) 优先于 events(id DESC)
        RC.log_events([
            {"kind": "config", "host": "h1", "msg": "ev-A"},
            {"kind": "config", "host": "h1", "msg": "ev-B"},
        ], t=t0)
        DB.keep_hostlog("h1", [
            {"t": t0, "kind": "wait", "msg": "h1-A"},
            {"t": t0, "kind": "wait", "msg": "h1-B"},
        ], t=t0, keep_s=86400)
        DB.keep_hostlog("h2", [
            {"t": t0, "kind": "wait", "msg": "h2-A"},
        ], t=t0, keep_s=86400)
        # 较早的 100 条垫底数据，检验 limit 早停结果与全量切片逐条一致
        RC.log_events([{"kind": "lease", "host": "h1", "msg": f"old-{i}"} for i in range(50)], t=t0 - 100)
        full = RC.records()
        self.assertEqual([e["msg"] for e in full[:5]], ["h2-A", "h1-B", "h1-A", "ev-B", "ev-A"])
        for lim in (1, 2, 3, 5, 10):
            self.assertEqual(RC.records(limit=lim), full[:lim], f"limit={lim} 排序必须与全量一致")

    def test_multi_user_records_and_events_cache_both_orders_no_leak(self):
        """真实经 HTTP 路由测试 /records.json 在先 admin 后 user 与先 user 后 admin 两种顺序下零串缓存。"""
        fixtures.add_account("boss", "admin", "test", t=1_750_000_000, person="BOSS")
        fixtures.add_account("amy", "user", "boss", t=1_750_000_000, person="AMY")
        tok_boss, _ = U.token_add("boss", "t", ["read", "project", "admin"])
        tok_amy, _ = U.token_add("amy", "t", ["read", "project"])
        PJ.put_config("proj-amy", 'id = "proj-amy"\ntitle = "Amy项目"\n[[hosts]]\nid = "h1"\n', owner="amy", by="amy")
        PJ.put_config("proj-secret", 'id = "proj-secret"\ntitle = "私密项目"\n[[hosts]]\nid = "h2"\n', owner="boss", by="boss")

        now = time.time()
        RC.log_events([
            {"kind": "project", "project": "proj-amy", "host": "h1", "msg": "AMY可见事件"},
            {"kind": "project", "project": "proj-secret", "host": "h2", "msg": "BOSS私密事件"},
        ], t=now - 30)
        ST.save_json(ST.state_dir() / "snapshot.json", {"generated": now, "hosts": [], "projects": []})

        srv = S.Server(("127.0.0.1", 0), [])
        th = threading.Thread(target=srv.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        th.start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"

        def get_json(path: str, tok: str) -> dict:
            req = urllib.request.Request(base + path, headers={"Authorization": f"Bearer {tok}", "Accept-Encoding": "identity"})
            with urllib.request.urlopen(req, timeout=10) as resp:
                return json.loads(resp.read().decode("utf-8"))

        try:
            # 顺序 1：先 boss 后 amy（互不串缓存、双向严格隐私隔离）
            with S._RESP_CACHE_LOCK:
                S._RECORDS_CACHE.clear()
            d_boss1 = get_json("/records.json?cats", tok_boss)
            d_amy1 = get_json("/records.json?cats", tok_amy)
            msgs_boss1 = [e["msg"] for e in d_boss1["rows"]]
            msgs_amy1 = [e["msg"] for e in d_amy1["rows"]]
            self.assertIn("BOSS私密事件", msgs_boss1)
            self.assertNotIn("AMY可见事件", msgs_boss1)
            self.assertIn("AMY可见事件", msgs_amy1)
            self.assertNotIn("BOSS私密事件", msgs_amy1, "先 admin 后 user 不得串缓存泄漏私密记录")

            # 顺序 2：清缓存后先 amy 后 boss
            with S._RESP_CACHE_LOCK:
                S._RECORDS_CACHE.clear()
            d_amy2 = get_json("/records.json?cats", tok_amy)
            d_boss2 = get_json("/records.json?cats", tok_boss)
            msgs_amy2 = [e["msg"] for e in d_amy2["rows"]]
            msgs_boss2 = [e["msg"] for e in d_boss2["rows"]]
            self.assertIn("AMY可见事件", msgs_amy2)
            self.assertNotIn("BOSS私密事件", msgs_amy2)
            self.assertIn("BOSS私密事件", msgs_boss2, "先 user 后 admin 不得把裁剪结果串给管理员")
            self.assertNotIn("AMY可见事件", msgs_boss2)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_queuectl_dep_status_context_reads_usage_p_n_and_allows_before_move(self):
        """P2-3 回归：queuectl._dep_status_context 正确读取 usage 短键 p/n（而非错读 project/name），
        支持按 projects 参数走 (p, t) 索引仅查相关项目，并在跨清单 move_jobs(--before) 中放行已完成依赖、拦截未完成依赖。"""
        now = 1_750_050_000.0
        PJ.put_config("pa", 'id = "pa"\ntitle = "项目A"\n[[hosts]]\nid = "h1"\n[[hosts]]\nid = "h2"\n', owner="boss", by="boss")
        DB.keep_usage("h1", [
            {"s": now - 400, "t": now - 100, "n": "dep_done", "p": "pa", "root": "/data/labmon/projects/pa", "queue": "jobs/q1.txt", "st": "done"},
            {"s": now - 350, "t": now - 90, "n": "other_done", "p": "pb", "root": "/data/labmon/projects/pb", "queue": "jobs/q9.txt", "st": "done"},
        ], keep_s=86400 * 30, t=now)

        src = {"host": "h1", "root": "/data/labmon/projects/pa", "jobs": "jobs/q1.txt", "home": "/data/labmon", "standalone": False}
        snap = {
            "hosts": [
                {"id": "h1", "status": {"running": [], "external": []}},
                {"id": "h2", "status": {"running": [], "external": []}},
            ],
            "regs": [
                {
                    "host": "h1", "state": "active", "home": "/data/labmon", "standalone": False,
                    "queues": [{"project": "pa", "root": "/data/labmon/projects/pa", "jobs": "jobs/q1.txt"}],
                },
                {
                    "host": "h2", "state": "active", "home": "/data/labmon", "standalone": False,
                    "queues": [{"project": "pa", "root": "/data/labmon/projects/pa", "jobs": "jobs/q2.txt"}],
                },
            ],
        }

        ctx_pa = Q._dep_status_context(src, snap, projects={"pa"})
        self.assertIn(["pa", "dep_done"], ctx_pa["board_done"])
        self.assertNotIn(["pb", "other_done"], ctx_pa["board_done"], "传入 projects 过滤时不得扫描无关项目")

        # 端到端走通跨清单 move_jobs(..., before="j_target")：已完成依赖放行，且仅按依赖项目精准查询 usage
        calls: list[str] = []

        def fake_remote(hid, home, script, spec, *, ssh_fn=None, op=None, who=None):
            calls.append(str(op))
            if op == "queue_extract":
                return {
                    "lines": ["j_child | python run.py # gpus=1 after=dep_done"],
                    "disk_done": [], "disk_failed": [], "disk_pending": [],
                }
            if op == "queue_ls":                 # 动源之前只读预检目标清单：插前锚点在
                return {"items": [{"rows": [{"name": "j_target", "line": "j_target | python t.py", "status": "pending"}]}]}
            return {"ok": True}

        with mock.patch.object(Q.LS, "need"), \
             mock.patch.object(Q, "_run_remote", side_effect=fake_remote), \
             mock.patch.object(DB, "query_usage", wraps=DB.query_usage) as spy_qu:
            res = Q.move_jobs(
                None, "pa", "h1", "jobs/q1.txt", "h2", "jobs/q2.txt", ["j_child"],
                before="j_target", snap=snap,
            )
            self.assertTrue(res["ok"])
            self.assertEqual([c for c in calls if c != "queue_ls"], ["queue_extract", "queue_add", "queue_rm"])
            spy_qu.assert_called_once()
            self.assertEqual(spy_qu.call_args.kwargs.get("projects"), ["pa"])

        # 未完成依赖必须仍被 --before 护栏 400 拦截
        def fake_remote_blocked(hid, home, script, spec, *, ssh_fn=None, op=None, who=None):
            if op == "queue_extract":
                return {
                    "lines": ["j_child | python run.py # gpus=1 after=dep_not_done"],
                    "disk_done": [], "disk_failed": [], "disk_pending": [],
                }
            raise AssertionError(f"依赖未满足不应执行 {op}")

        with mock.patch.object(Q.LS, "need"), \
             mock.patch.object(Q, "_run_remote", side_effect=fake_remote_blocked):
            with self.assertRaises(Q.QueueError) as cm:
                Q.move_jobs(
                    None, "pa", "h1", "jobs/q1.txt", "h2", "jobs/q2.txt", ["j_child"],
                    before="j_target", snap=snap,
                )
            self.assertEqual(cm.exception.code, 400)
            self.assertIn("未完成", cm.exception.msg)

    def test_gpu_mine_no_u_overrides_running_and_adopt_cleans_existing_local(self):
        """P3-1 与 P3-2 回归：
        1) gpu_mine 中无 u 字段的已落盘用量行仍须盖过同运行 running 项（恢复 #54 语义）；
        2) projects.adopt 在 SQLite 已有该项目 __local__ 行且存在旧 history.jsonl 时仍须彻底清除所有 __local__ 行。"""
        now = 1_750_055_000.0
        # P3-1：running 带 util_mean=90，但同一次运行已落盘无 u 字段的 usage 行
        glob_snap = {
            "hosts": [{
                "id": "h1",
                "worker_up": True,
                "status": {
                    "t": now,
                    "running": [{
                        "project": "p1", "name": "j_run", "root": "/r", "queue": "q.txt",
                        "t0": now - 120, "gpus": ["G0"], "use": {"util_mean": 90.0},
                    }],
                },
            }],
        }
        DB.keep_usage("h1", [{
            "s": now - 120, "t": now - 10, "n": "j_run", "p": "p1",
            "root": "/r", "queue": "q.txt", "g": ["G0"], "st": "done",
        }], keep_s=86400 * 30, t=now)
        self.assertIsNone(
            C.gpu_mine("p1", ["h1"], glob_snap, now),
            "无 u 字段的用量行应盖过同运行的 running 项而非被 require_util 漏掉导致重复计入 running",
        )

        # P3-2：库里已有 pa_adopt 的 __local__ 与 h1 行，同时旧 out_dir 也有含 __local__ 与 h2 的 history.jsonl
        DB.append_history("pa_adopt", [
            {"t": now - 300, "host": "__local__", "ok": True},
            {"t": now - 200, "host": "h1", "ok": True},
        ], keep_s=86400, t=now)
        proj_dir = self.d / "proj_adopt"
        old_out = proj_dir / "old_out"
        _write_jsonl(old_out / ".labmon" / "history.jsonl", [
            {"t": now - 250, "host": "__local__", "ok": True},
            {"t": now - 100, "host": "h2", "ok": True},
        ])
        cfg_p = proj_dir / "monitor.toml"
        cfg_p.write_text(
            f'id = "pa_adopt"\ntitle = "迁移项目"\nout_dir = "{old_out.as_posix()}"\n[[hosts]]\nid = "h1"\n',
            encoding="utf-8",
        )
        msg = PJ.adopt(str(cfg_p))
        self.assertIsNotNone(msg)
        hosts_left = [r["host"] for r in DB.read_history("pa_adopt")]
        self.assertEqual(hosts_left, ["h1", "h2"])

    def test_sqlite_min_version_check_and_restore_refuses_existing_target(self):
        """P3-3 与 P3-5 回归：SQLite < 3.24 明确报错；restore_from 拒绝覆盖已存在活库。"""
        with mock.patch.object(sqlite3, "sqlite_version_info", (3, 23, 0)):
            with self.assertRaisesRegex(RuntimeError, "3\\.24\\.0"):
                DB._require_sqlite_version()
            with self.assertRaisesRegex(RuntimeError, "3\\.24\\.0"):
                DB._ensure_db(self.d / "too_old.db")

        now = 1_750_058_000.0
        RC.log_events([{"kind": "config", "msg": "活库原数据"}], t=now)
        live_db = DB.db_path()
        snap_db = self.d / "snap.db"
        self.assertTrue(DB.backup_to(snap_db))
        with self.assertRaises(FileExistsError):
            DB.restore_from(snap_db, live_db)
        # 活库数据毫发无损
        self.assertEqual([e["msg"] for e in RC.records()], ["活库原数据"])


class StoreOnlineBackupRestoreTest(_IsolatedStoreCase):
    """sqlite3.backup() 在线一致性冷备、坏库拦截与旧版纯 JSONL 冷备恢复自动迁移。"""

    def test_online_backup_during_concurrent_wal_writes_and_restore(self):
        now = time.time() - 60.0
        # 写入初始四表数据并留一份 .migrated 遗留文件验证不进冷备包
        RC.log_events([{"kind": "config", "host": "h1", "msg": "初始事件"}], t=now - 100)
        DB.keep_hostlog("h1", [{"t": now - 90, "kind": "wait", "msg": "初始hostlog"}], t=now - 90, keep_s=86400)
        DB.keep_usage("h1", [{"s": now - 200, "t": now - 80, "n": "j0", "p": "p1", "root": "/r", "queue": "q.txt", "st": "done"}], keep_s=86400 * 30, t=now)
        DB.append_history("p1", [{"t": now - 70, "host": "h1", "ok": True, "util": [42.0]}], keep_s=86400, t=now)
        ST.state_dir().mkdir(parents=True, exist_ok=True)
        (ST.state_dir() / "events.jsonl.migrated").write_text('{"t": 1}\n', encoding="utf-8")

        # 后台线程持续 WAL 写入，同时前台并发打包在线冷备
        stop_w = threading.Event()
        write_errs: list[Exception] = []

        def spam_writer():
            i = 0
            try:
                while not stop_w.is_set():
                    RC.log_events([{"kind": "lease", "host": "h1", "msg": f"并发写-{i}"}], t=now + i)
                    i += 1
                    time.sleep(0.002)
            except Exception as exc:  # noqa: BLE001
                write_errs.append(exc)

        wt = threading.Thread(target=spam_writer)
        wt.start()
        try:
            time.sleep(0.02)
            arc = self.d / "online_backup.tar.gz"
            BK.make(arc)
        finally:
            stop_w.set()
            wt.join()
        self.assertEqual(write_errs, [])

        # 检查 tar 内容：含 state/labmon.db，绝不含 -wal/-shm/*.migrated；manifest 带 storage="sqlite-wal"
        with tarfile.open(arc, "r:gz") as tf:
            names = tf.getnames()
            self.assertIn("state/labmon.db", names)
            self.assertFalse(any(n.endswith(("-wal", "-shm", "-journal", ".migrated")) for n in names), names)
            mf = json.loads(tf.extractfile("manifest.json").read().decode("utf-8"))
            self.assertEqual(mf.get("storage"), "sqlite-wal")
            # 解出包内 db 验证单文件自包含且通过 integrity_check
            check_db = self.d / "extracted.db"
            check_db.write_bytes(tf.extractfile("state/labmon.db").read())
            DB.check_db_file(check_db)
            conn = sqlite3.connect(str(check_db))
            try:
                self.assertEqual(conn.execute("PRAGMA integrity_check").fetchone()[0], "ok")
                self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0].lower(), "delete")
            finally:
                conn.close()

        # 恢复到全新目录，验证四表完整恢复且恢复后为 WAL 模式
        with tempfile.TemporaryDirectory() as td2:
            d2 = Path(td2)
            with mock.patch.dict(os.environ, {"LABMON_STATE": str(d2 / "state"), "LABMON_HOSTS": str(d2 / "hosts.toml")}):
                try:
                    info = BK.restore(arc)
                    self.assertIn("恢复了", info)
                    self.assertTrue(DB.db_path().is_file())
                    self.assertEqual(DB.stats()["journal_mode"], "wal")
                    self.assertTrue(any(e["msg"] == "初始事件" for e in RC.records()))
                    self.assertTrue(any(e["msg"] == "初始hostlog" for e in RC.records(host="h1")))
                    self.assertEqual([r["n"] for _, r in DB.query_usage(hosts=["h1"])], ["j0"])
                    self.assertEqual(DB.read_history("p1")[0]["util"], [42.0])
                finally:
                    DB.close_all()

    def test_backup_overlapping_first_migration_keeps_one_copy(self):
        """升级后首次迁移与在线冷备撞在一起（别的线程在打包途中迁了旧 JSONL）：包里每份历史只有一种表示，恢复后不成双份（#625 Codex 意见）。"""
        now = time.time() - 60.0
        RC.log_events([{"kind": "config", "host": "h1", "msg": "库里原有"}], t=now - 100)
        ST.state_dir().mkdir(parents=True, exist_ok=True)
        (ST.state_dir() / "events.jsonl").write_text(json.dumps({"t": now - 50, "kind": "config", "host": "h1", "msg": "旧文件事件"}, ensure_ascii=False) + "\n", encoding="utf-8")
        hp = ST.state_root() / "projects" / "p1" / "out" / ".labmon" / "history.jsonl"
        hp.parent.mkdir(parents=True, exist_ok=True)
        hp.write_text(json.dumps({"t": now - 40, "host": "h1", "ok": True, "util": [7.0]}) + "\n", encoding="utf-8")
        real = DB.backup_to

        def migrate_then_backup(*a, **k):        # 打包途中别的线程读库，顺手把旧文件迁了
            DB.migrate_all()
            return real(*a, **k)
        arc = self.d / "overlap.tar.gz"
        with mock.patch.object(DB, "backup_to", migrate_then_backup):
            BK.make(arc)
        with tarfile.open(arc, "r:gz") as tf:
            names = tf.getnames()
        self.assertNotIn("state/overview/events.jsonl", names)
        self.assertNotIn("state/projects/p1/out/.labmon/history.jsonl", names)
        with tempfile.TemporaryDirectory() as td2:
            d2 = Path(td2)
            with mock.patch.dict(os.environ, {"LABMON_STATE": str(d2 / "state"), "LABMON_HOSTS": str(d2 / "hosts.toml")}):
                try:
                    BK.restore(arc)
                    self.assertEqual(sorted(e["msg"] for e in RC.records() if e.get("host") == "h1"), ["库里原有", "旧文件事件"])
                    self.assertEqual([r["util"] for r in DB.read_history("p1")], [[7.0]])
                finally:
                    DB.close_all()

    def test_restore_rejects_corrupt_db_without_touching_existing_state(self):
        now = 1_750_060_000.0
        RC.log_events([{"kind": "config", "msg": "原库完好数据"}], t=now)
        good_arc = self.d / "good.tar.gz"
        BK.make(good_arc)

        # 构造损坏的 state/labmon.db 冷备包
        bad_arc = self.d / "bad.tar.gz"
        with tarfile.open(good_arc, "r:gz") as src_tf, tarfile.open(bad_arc, "w:gz") as dst_tf:
            for m in src_tf.getmembers():
                if m.name == "state/labmon.db":
                    corrupt = b"not a valid sqlite database file at all" * 16
                    ti = tarfile.TarInfo("state/labmon.db")
                    ti.size = len(corrupt)
                    ti.mode = 0o600
                    dst_tf.addfile(ti, io.BytesIO(corrupt))
                elif m.isfile():
                    dst_tf.addfile(m, src_tf.extractfile(m))

        with self.assertRaisesRegex(CF.ConfigError, "损坏"):
            BK.restore(bad_arc)
        # 原状态目录与数据丝毫未动
        self.assertEqual([e["msg"] for e in RC.records()], ["原库完好数据"])

    def test_restore_legacy_jsonl_backup_auto_migrates_to_sqlite(self):
        """恢复升级前的纯 JSONL 冷备包（无 labmon.db）时，自动无损迁入 SQLite 并立即生效。"""
        now = time.time() - 60.0
        legacy_arc = self.d / "legacy.tar.gz"
        with tarfile.open(legacy_arc, "w:gz") as tf:
            items = {
                "manifest.json": json.dumps({"schema": 1, "created": now, "host": "old-srv", "files": []}).encode("utf-8"),
                "hosts.toml": b'[[hosts]]\nid = "h1"\nssh = "u@203.0.113.10"\n',
                "state/overview/events.jsonl": (json.dumps({"t": now, "kind": "config", "host": "h1", "msg": "旧冷备事件"}, ensure_ascii=False) + "\n").encode("utf-8"),
                "state/overview/hostlog/h1.jsonl": (json.dumps({"t": now - 10, "kind": "wait", "msg": "旧冷备hostlog"}, ensure_ascii=False) + "\n").encode("utf-8"),
                "state/overview/usage/h1.jsonl": (json.dumps({"s": now - 100, "t": now - 20, "n": "old_j", "p": "p1", "root": "/r", "queue": "q.txt", "st": "done"}) + "\n").encode("utf-8"),
            }
            for name, raw in items.items():
                ti = tarfile.TarInfo(name)
                ti.size = len(raw)
                ti.mode = 0o600
                tf.addfile(ti, io.BytesIO(raw))

        with tempfile.TemporaryDirectory() as td3:
            d3 = Path(td3)
            with mock.patch.dict(os.environ, {"LABMON_STATE": str(d3 / "state"), "LABMON_HOSTS": str(d3 / "hosts.toml")}):
                try:
                    BK.restore(legacy_arc)
                    self.assertTrue(DB.db_path().is_file())
                    msgs = [e["msg"] for e in RC.records()]
                    self.assertIn("旧冷备事件", msgs)
                    self.assertIn("旧冷备hostlog", msgs)
                    self.assertEqual([r["n"] for _, r in DB.query_usage(hosts=["h1"])], ["old_j"])
                finally:
                    DB.close_all()


class StorePoolPerf639Test(_IsolatedStoreCase):
    """#639：按库常驻连接（不再每次读写开关连接、最后一个连接关闭时 checkpoint + fsync），换库与 close_all 关净，多线程共用。"""

    def _wal(self) -> Path:
        return DB.db_path().with_name(DB.DB_NAME + "-wal")

    def test_connections_reused_across_reads_and_writes(self):
        RC.log_events([{"kind": "config", "msg": "建库"}])
        RC.records(limit=1)
        opened: list[bool] = []
        real = DB._open_conn

        def spy(path, *, readonly=False):
            opened.append(readonly)
            return real(path, readonly=readonly)
        now = time.time()
        with mock.patch.object(DB, "_open_conn", side_effect=spy):
            for i in range(20):
                RC.log_events([{"kind": "config", "msg": f"e{i}"}], t=now + i)
                DB.keep_hostlog("h1", [{"t": now + i, "kind": "wait", "msg": f"w{i}"}], t=now + i, keep_s=86400)
                DB.keep_usage("h1", [{"s": now + i - 10, "t": now + i, "n": f"j{i}", "p": "p1", "root": "/r", "queue": "q", "st": "done"}],
                              t=now + i, keep_s=86400)
                DB.append_history("p1", [{"t": now + i, "host": "h1", "ok": True}], keep_s=86400, t=now + i)
                RC.records(limit=5)
                DB.query_usage(host="h1")
                DB.read_history("p1")
        self.assertEqual(opened, [])                       # 写连接与只读连接一直开着，没有再开新连接
        self.assertEqual(len(RC.records(host="h1")), 20)

    def test_wal_kept_while_open_and_close_all_releases_handles(self):
        RC.log_events([{"kind": "config", "msg": "a"}])
        self.assertTrue(self._wal().exists())              # 提交只写 WAL，没有因关连接而 checkpoint、删 WAL
        DB.close_all()
        self.assertFalse(self._wal().exists())             # close_all 关掉最后一个连接：checkpoint 后删 WAL，句柄全放掉（Windows 能删临时目录）
        self.assertEqual([e["msg"] for e in RC.records()], ["a"])

    def test_switching_state_dir_closes_old_db_connections(self):
        RC.log_events([{"kind": "config", "msg": "A"}])
        wal_a = self._wal()
        self.assertTrue(wal_a.exists())
        with mock.patch.dict(os.environ, {"LABMON_STATE": str(self.d / "state2")}):
            RC.log_events([{"kind": "config", "msg": "B"}])
            self.assertFalse(wal_a.exists())               # 连接池只留当前这个库：旧库的连接都关了
            self.assertEqual([e["msg"] for e in RC.records()], ["B"])
        self.assertEqual([e["msg"] for e in RC.records()], ["A"])

    def test_replaced_db_file_reopens_new_inode(self):
        RC.log_events([{"kind": "config", "msg": "旧库"}])
        shutil.rmtree(ST.state_root())                    # 删库重建（恢复同理）：同一路径换了 inode
        RC.log_events([{"kind": "config", "msg": "新库"}])
        self.assertEqual([e["msg"] for e in RC.records()], ["新库"])

    def test_threads_share_pool_without_errors(self):
        now = time.time()
        errs: list[BaseException] = []

        def work(k: int):
            try:
                for i in range(25):
                    RC.log_events([{"kind": "config", "host": "h1", "msg": f"t{k}-{i}"}], t=now + i)
                    DB.keep_hostlog(f"h{k}", [{"t": now + i, "kind": "wait", "msg": f"w{i}"}], t=now + i, keep_s=86400)
                    RC.records(limit=3)
                    DB.query_usage(host="h1")
            except BaseException as e:                     # noqa: BLE001 — 收集给主线程断言
                errs.append(e)
        ths = [threading.Thread(target=work, args=(k,)) for k in range(8)]
        for th in ths:
            th.start()
        for th in ths:
            th.join()
        self.assertEqual(errs, [])
        self.assertEqual(len(RC.records(host="h1")), 8 * 25 + 25)
        self.assertEqual(DB.stats()["rows"]["hostlog"], 8 * 25)


class StoreRecentBatch639Test(_IsolatedStoreCase):
    """#639：worker 每轮带回的事件、用量绝大多数上一轮写过，跳过不再编码与插入，结果与每次都插一遍（INSERT OR IGNORE）相同。"""

    def test_repeat_hostlog_batch_encodes_only_new_events(self):
        now = time.time()
        evs = [{"t": now - 100 + i, "kind": "wait", "msg": f"m{i}"} for i in range(100)]
        DB.keep_hostlog("h1", evs, t=now, keep_s=30 * 86400)
        nxt = evs[1:] + [{"t": now + 1, "kind": "wait", "msg": "新的"}]
        with mock.patch.object(DB, "_hostlog_params", wraps=DB._hostlog_params) as spy:
            self.assertEqual(DB.keep_hostlog("h1", nxt, t=now + 60, keep_s=30 * 86400), 1)
        self.assertEqual(spy.call_count, 1)
        changed = [dict(e) for e in nxt]
        changed[5]["msg"] = "内容变了"                     # 同一时刻同一类、内容不同：照常算去重键并写入
        DB.keep_hostlog("h1", changed, t=now + 120, keep_s=30 * 86400)
        self.assertEqual(DB.stats()["rows"]["hostlog"], 102)

    def test_retention_deleted_rows_come_back_when_resent_inside_window(self):
        now = time.time()
        old = {"t": now - 10 * 86400, "kind": "wait", "msg": "十天前"}
        fresh = {"t": now, "kind": "wait", "msg": "刚才"}
        DB.keep_hostlog("h1", [old, fresh], t=now, keep_s=30 * 86400)
        DB.keep_hostlog("h1", [old, fresh], t=now, keep_s=5 * 86400)      # 保留期缩短：十天前那条删了
        self.assertEqual(DB.stats()["rows"]["hostlog"], 1)
        DB.keep_hostlog("h1", [old, fresh], t=now, keep_s=30 * 86400)     # 再放宽：它早于上一批那次的保留期界，不按备忘跳过，照常补回
        self.assertEqual(sorted(e["msg"] for e in RC.records(host="h1")), ["刚才", "十天前"])

    def test_usage_rows_dropped_by_key_are_rewritten(self):
        now = time.time()
        row = {"s": now - 100, "t": now - 10, "n": "j1", "p": "p1", "root": "/r", "queue": "q", "st": "done"}
        key = (round(row["s"]), "j1", "/r", "q")
        DB.keep_usage("h1", [row], t=now, keep_s=30 * 86400)
        DB.drop_usage_rows("h1", {key})
        self.assertEqual(DB.query_usage(host="h1"), [])
        DB.keep_usage("h1", [row], t=now, keep_s=30 * 86400)            # 按键删过：备忘作废，同一批再来要写回
        self.assertEqual([r["n"] for _, r in DB.query_usage(host="h1")], ["j1"])
        DB.keep_usage("h1", [{**row, "st": "failed"}], t=now, keep_s=30 * 86400, replace_keys={key})
        DB.keep_usage("h1", [row], t=now, keep_s=30 * 86400)            # 原子替换后仍按唯一键忽略旧内容
        self.assertEqual([r["st"] for _, r in DB.query_usage(host="h1")], ["failed"])
        with mock.patch.object(DB, "_usage_params", wraps=DB._usage_params) as spy:
            DB.keep_usage("h1", [row], t=now + 60, keep_s=30 * 86400)
        self.assertEqual(spy.call_count, 0)


class _Rec(dict):
    """记下筛选函数读了哪些字段；整个遍历（items、拷贝）记成 *。"""

    def __init__(self, *a, seen: set):
        super().__init__(*a)
        self.seen = seen

    def get(self, k, d=None):
        self.seen.add(k)
        return super().get(k, d)

    def __getitem__(self, k):
        self.seen.add(k)
        return super().__getitem__(k)

    def __contains__(self, k):
        self.seen.add(k)
        return super().__contains__(k)

    def __iter__(self):
        self.seen.add("*")
        return super().__iter__()

    def keys(self):
        self.seen.add("*")
        return super().keys()

    def items(self):
        self.seen.add("*")
        return super().items()

    def values(self):
        self.seen.add("*")
        return super().values()


class RecordCats639Test(_IsolatedStoreCase):
    """#639：记录页分类计数按投影增量累加，与逐行扫一遍逐类相同；只解析新行与行数变了的那几天。"""

    EVENTS = [
        {"kind": "host_down", "host": "h1", "msg": "h1 掉线"},
        {"kind": "config", "hosts": ["h1", "h2"], "msg": "改配置"},
        {"kind": "config", "who": "amy", "msg": "amy 改的"},
        {"kind": "config", "msg": "提到 amy 的老记录"},
        {"kind": "override", "okind": "pause", "target": "p1", "act": "add", "msg": "暂停 p1"},
        {"kind": "override", "okind": "guest", "target": "p1,p2", "host": "h2", "msg": "借给 p1、p2"},
        {"kind": "pool", "hosts": ["h1"], "project": "p2", "msg": "p2 搬到 h1"},
        {"kind": "report", "reporter": "amy", "report_id": "r1", "msg": "报告"},
        {"kind": "report_triage", "report_id": "r1", "msg": "处置"},
        {"kind": "fleet_down", "host": "s1", "msg": "s1 掉线"},
        {"kind": "account", "msg": "加人"},
        {"kind": "session_notify", "project": "p1", "projects": ["p1"], "msg": "推送"},
        {"kind": "renew", "host": "h2", "msg": "续租"},
    ]

    def _seed(self, now: float) -> None:
        RC.log_events([dict(e) for e in self.EVENTS], t=now - 3 * 86400)
        for i, h in enumerate(("h1", "h2", "h3")):
            DB.keep_hostlog(h, [{"t": now - d * 86400 - i, "kind": k, "project": p, "msg": f"{h} {k} {d}"}
                                for d in range(0, 20, 3) for k, p in (("wait", "p1"), ("drain", None), ("gate", "p2"))],
                            t=now, keep_s=30 * 86400)

    def _sees(self):
        if not U.path().is_file():
            fixtures.add_account("boss", "admin", "test", t=1700000000)
        amy = U.Ident("amy", "user", frozenset({"read"}), "session", "k")
        boss = U.Ident("boss", "admin", U.ROLE_SCOPES["admin"], "session", "k")
        return {"boss": U.visible(boss), "amy": U.visible(amy, U.Access({"p1"}, {"h1"}, {"h1"})), "all": None}

    def _assert_same(self, sees):
        for name, see in sees.items():
            for kw in ({}, {"host": "h1"}, {"who": "amy"}, {"host": "h2", "who": "amy"}):
                fast, slow = Counter(), Counter()
                RC.records(limit=3, out_cats=fast, see=see, **kw)
                RC.records(limit=3, out_cats=slow, see=(lambda e: True) if see is None else (lambda e, f=see: f(e)), **kw)   # 没声明字段：逐行老路
                self.assertEqual(fast, slow, (name, kw))

    def test_visible_reads_only_declared_fields(self):
        sees = self._sees()
        seen: set = set()
        for see in (sees["boss"], sees["amy"]):
            self.assertEqual(see.fields, U.SEE_FIELDS)
            for e in self.EVENTS + [{"kind": "wait", "host": "h1", "project": "p1", "msg": "x"}]:
                see(_Rec(e, seen=seen))
        self.assertLessEqual(seen, set(U.SEE_FIELDS))

    def test_incremental_counts_equal_full_scan(self):
        now = time.time()
        self._seed(now)
        sees = self._sees()
        self._assert_same(sees)                            # 冷
        self._assert_same(sees)                            # 热
        RC.log_events([{"kind": "config", "host": "h1", "who": "amy", "msg": "新的"}], t=now)
        DB.keep_hostlog("h1", [{"t": now + 1, "kind": "wait", "project": "p1", "msg": "新 hostlog"}], t=now + 1, keep_s=30 * 86400)
        self._assert_same(sees)                            # 有新行
        DB.keep_hostlog("h2", [{"t": now + 2, "kind": "wait", "project": "p1", "msg": "保留期前移"}], t=now + 2, keep_s=7 * 86400)
        self._assert_same(sees)                            # 保留期删了几天的旧行
        with mock.patch.dict(os.environ, {"LABMON_STATE": str(self.d / "state2")}):
            self._seed(now)
            self._assert_same(sees)                        # 换了库：行 id 从头算

    def test_warm_counts_parse_only_new_rows(self):
        now = time.time()
        self._seed(now)
        see = self._sees()["boss"]
        RC.records(limit=3, out_cats=Counter(), see=see)
        parsed: list[int] = []
        real = DB.record_rows

        def spy(*a, **k):
            got = real(*a, **k)
            parsed.append(len(got))
            return got
        with mock.patch.object(DB, "record_rows", side_effect=spy):
            RC.records(limit=3, out_cats=Counter(), see=see)
            self.assertEqual(parsed, [])                   # 什么都没变：一行都不解析
            DB.keep_hostlog("h3", [{"t": now + 5, "kind": "wait", "project": "p1", "msg": "一条新的"}], t=now + 5)
            RC.records(limit=3, out_cats=Counter(), see=see)
        self.assertEqual(sum(parsed), 1)                   # 只解析这一条新行


class ProjectEvents639Test(_IsolatedStoreCase):
    """#639：项目页事件在 SQL 里先筛掉别的项目与报告；窗口前只按 (kind, t) 索引取要带过来的几类。"""

    def test_hostlog_carry_and_prefilter(self):
        now = 1700500000
        since, carry = now - 2 * 86400, now - 30 * 86400
        DB.keep_hostlog("h1", [
            {"t": now - 5 * 86400, "kind": "host_down", "msg": "五天前掉线未恢复"},
            {"t": now - 5 * 86400, "kind": "wait", "project": "p1", "msg": "五天前普通事件"},
            {"t": now - 3600, "kind": "wait", "project": "p1", "msg": "本项目"},
            {"t": now - 3600, "kind": "wait", "project": "p2", "msg": "别的项目"},
            {"t": now - 3600, "kind": "drain", "msg": "无归属"},
            {"t": now - 3600, "kind": "report", "msg": "报告不算"},
        ], t=now)
        got = RC.project_host_events("p1", ["h1"], since, carry_since=carry)
        self.assertEqual([e["msg"] for e in got["h1"]], ["五天前掉线未恢复", "本项目", "无归属"])
        conn = sqlite3.connect(str(DB.db_path()))
        try:
            ks = sorted(RC._CARRY_KINDS)
            plan = _explain(conn, f"SELECT id FROM hostlog WHERE +host IN (?) AND t >= ? AND t < ? AND kind IN ({','.join('?' for _ in ks)}) "
                                  f"AND {DB._MINE_SQL.format(p='')}", ("h1", carry, since, *ks, "p1"))
            self.assertIn("idx_hostlog_kind_t", plan)
            plan = _explain(conn, f"SELECT id FROM hostlog WHERE host IN (?) AND t >= ? AND {DB._MINE_SQL.format(p='')}", ("h1", since, "p1"))
            self.assertIn("idx_hostlog_host_t", plan)
        finally:
            conn.close()


class StorePy38CompatTest(unittest.TestCase):
    """Python 3.8 兼容红线：worker-py38 编译目标与 state.py 零顶层依赖 store.py。"""

    def test_worker_py38_targets_parse_and_state_does_not_import_store(self):
        for rel in ("tools/issue_watch.py", "labmon/state.py", "labmon/worker/pure.py"):
            src = (ROOT / rel).read_text(encoding="utf-8")
            ast.parse(src, filename=rel, feature_version=(3, 8))
        state_src = (ROOT / "labmon" / "state.py").read_text(encoding="utf-8")
        tree = ast.parse(state_src, filename="labmon/state.py")
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                self.assertFalse(any(a.name.endswith("store") for a in node.names))
            elif isinstance(node, ast.ImportFrom):
                self.assertNotEqual(node.module, "store")
                self.assertFalse(any(a.name == "store" for a in node.names))


if __name__ == "__main__":
    unittest.main()
